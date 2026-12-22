---
project: chroma
feature: local-compaction-manager
title: LocalCompactionManager 本地合拢：按消息回放日志到本地 HNSW 与 SQLite，再校验检查点后截断
page_type: feature
schema_version: 2
refs:
  - path: rust/log/src/local_compaction_manager.rs
    symbols: [LocalCompactionManager, LocalCompactionManagerConfig, LocalCompactionMetrics, BackfillMessage, PurgeLogsMessage, CompactionManagerError, UnsafeHnswCheckpoint, max_purge_seq_id, replay_attempts, checkpoint_inspections, queue_size, on_start]
  - path: rust/log/src/sqlite_log.rs
    symbols: [has_purge_work]
  - path: rust/frontend/src/executor/local.rs
    symbols: [try_backfill_collection]
---

# LocalCompactionManager 本地合拢：按消息回放日志到本地 HNSW 与 SQLite，再校验检查点后截断

## 先讲个场景

用 `PersistentClient` 或本地 Rust 绑定写数据时，写入先进本机 SQLite 的 `embeddings_queue`，查询要读的本地 HNSW 索引和元数据段则需要有人把这些队列记录“应用”进去，然后才能把日志条目删掉以免磁盘只增不减。集群模式下这件事由独立的 compaction 服务（`CompactionManager` + `CompactOrchestrator`，见 f79、f80）完成；本地单进程模式下并没有另起一个 compactor 服务进程，承担同一职责的是 `chroma_log::local_compaction_manager::LocalCompactionManager`，它把日志直接回放到本地 HNSW 与 SQLite 元数据段，再截断日志。

读源码前需要校准清单里的说法。清单写“在进程内定期合拢小段，不需要 compactor 服务进程”。照 `rust/log/src/local_compaction_manager.rs`（401 行）与发送方代码看，两点要修正：**其一**，这个结构体自己没有任何计时器、循环或 `on_start` 逻辑（`on_start` 是空函数体），它只实现两个消息处理器：`Handler<BackfillMessage>` 与 `Handler<PurgeLogsMessage>`；发出它们的是本地执行器的 `try_backfill_collection`（每次读写前按索引的 `replay_complete` 判断）与 SQLite 日志的 `push_logs`（提交后请求），不是定时调度；**其二**，“合拢”的粒度不是“小段”，而是“集合：把日志偏移超过元数据段与 HNSW 水位的记录应用进两者的现有索引与段”，它并不创建新段文件、不跑 `ApplyLogsOrchestrator`，也不会调用 `flush_index`。真正持久化的动作是：把日志应用到元数据（SQLite 事务）与 HNSW writer，然后推进水位；`PurgeLogsMessage` 再在检查点可用的前提下截断已应用的日志。

这一页要讲清：这个结构持有什么、两个消息各自按什么顺序做哪些判断、三个水位（元数据段、向量段持久水位、HNSW 已应用偏移）有什么关系、为什么先验检查点再截日志、以及它在本地系统里的位置。

## 一句话职责

`LocalCompactionManager` 是一个 `Component`，对每个集合响应 `BackfillMessage`（读出元数据段与向量段两处水位，取较小者之后的日志，按各自水位用可见性掩码分别追平 SQLite 元数据段事务与 HNSW writer，最后置 `replay_complete=true`）与 `PurgeLogsMessage`（取两段持久水位较小值，确认有可删行且 HNSW 检查点仍可用后执行 `log.purge_logs`），全过程由注入的 `Log`、`SqliteDb`、`LocalSegmentManager`、`SysDb` 与指标完成。

## 机制是什么

### 两个消息，两个 Handler

`BackfillMessage` 与 `PurgeLogsMessage` 都是只带 `collection_id: CollectionUuid` 的 `#[derive(Clone, Debug)]` 结构体。`impl Handler<BackfillMessage> for LocalCompactionManager` 的 `type Result = Result<(), CompactionManagerError>`；`PurgeLogsMessage` 同样返回该错误类型。也就是说调用方发什么消息、等什么结果，都在这两个 `async fn handle` 里。`CompactionManagerError` 枚举把各步错误分得很细：`PullLogsFailure`、`MetadataApplyLogsFailed`、`GetHnswWriterFailed`、`HnswApplyLogsError`、`GetCollectionWithSegmentsError`、`MetadataReaderError`、`HnswReaderError`、`HnswReaderConstructionError`、`PurgeLogsFailure`、`UnsafeHnswCheckpoint`、`SchemaReconcileError`。`ChromaError::code` 对 `UnsafeHnswCheckpoint` 返回 `FailedPrecondition`，其余多数是 `Internal` 或透传底层错误码。

### 构造：全靠 registry，配置为空

`LocalCompactionManagerConfig {}` 是空结构体。`impl Configurable<LocalCompactionManagerConfig>` 的 `try_from_config(_config, registry)` 忽略配置，只用 `registry.get::<Log>()`、`get::<SqliteDb>()`、`get::<LocalSegmentManager>()`、`get::<SysDb>()` 取四个已被注册的依赖，`metrics` 用 `registry.get::<LocalCompactionMetrics>().unwrap_or_default()`——测试可注入带自定义 meter 的指标实例，生产用默认全局 meter `chroma.local_compaction`。构造出的实例 `registry.register(res.clone())` 自我注册，返回。因为整个类型是 `#[derive(Clone)]`，持有的是句柄克隆。

### Backfill：按两段水位取最小值拉日志

流程按源码顺序如下。先把 `metrics.replay_attempts` 加一（`local_log_replay_attempts` 计数器，含义见注释“包括失败的尝试”），再 `self.sysdb.get_collection_with_segments(None, message.collection_id).await?` 拿回集合与段。如果 `collection.schema.is_none()`，用 `Schema::try_from(&collection.config)` 现造一个只放在本次集合副本上的 schema，并记下 `schema_previously_persisted=false`（失败为 `SchemaReconcileError`）。

若 `collection.dimension` 为 `None`（尚未被写入、未初始化），直接 `return Ok(())`——没有东西可回放。否则用 `hnsw_segment_manager.get_hnsw_reader(collection, vector_segment, dim as usize)` 取 HNSW 读器：若错误正是 `LocalHnswSegmentReaderError::UninitializedSegment`，当作没有 reader、`hnsw_max_seq_id = 0`；其它错误是 `HnswReaderConstructionError`。拿到 reader 时先 `reader.index.set_replay_complete(false).await`，再读 `applied_seq_id()` 得 `hnsw_max_seq_id`（读失败报 `GetHnswWriterFailed`）。紧接着 `SqliteMetadataReader::new(sqlite_db.clone()).current_max_seq_id(metadata_segment.id)` 得 `mt_max_seq_id`。源码注释特意说明先作废回放完成标志、再读元数据水位：如果后一步查询失败，后续读仍会看到待回放日志并能重试，不会因为之前读过一次“完成”而跳过。

然后 `self.log.read(tenant, dbname, collection_id, mt_max_seq_id.min(hnsw_max_seq_id) as i64, -1, None)` 拉取偏移之后的所有日志（`log_offset` 大于该值）。`Chunk::new(logs.into())` 包成 `data_chunk` 并克隆两份 `mt_data_chunk`、`hnsw_data_chunk`。两个长度与日志数相同的布尔数组 `mt_visibility`、`hnsw_visibility` 初始全真；对每条 `data`，若 `data.log_offset <= mt_max_seq_id` 则元数据掩码置假，若 `<= hnsw_max_seq_id` 则向量掩码置假，最后由 `set_visibility` 写回各自 Chunk。

### Backfill 的写：元数据事务，再 HNSW，再置完成

先 `SqliteMetadataWriter::new(sqlite_db.clone()).begin()` 开事务。`apply_logs(mt_data_chunk, metadata_segment.id, if schema_previously_persisted { collection.schema.clone() } else { None }, &mut *tx)` 在事务内应用元数据变更；若 schema 此前已持久化且 `apply_outcome.schema_update` 有值，则 `update_collection_schema(collection_id, &updated_schema, &mut *tx)`；之后 `tx.commit()`。任何一步失败都是 `MetadataApplyLogsFailed`。随后用 `get_hnsw_writer(collection, vector_segment, dim)` 拿写器，失败为 `GetHnswWriterFailed`；`apply_log_chunk(hnsw_data_chunk)` 失败为 `HnswApplyLogsError`；成功则 `hnsw_writer.index.set_replay_complete(true).await`，返回 `Ok(())`。注意这里对 HNSW **只调 `apply_log_chunk` 加设置完成标志，并没有调 `flush_index`**，所以回填不产生新的持久索引文件；它把增量写进 HNSW writer 的内存结构/状态。

### Purge：先判断有无活，再验检查点

`handle(PurgeLogsMessage)` 一进入就 `get_collection_with_segments`，然后调文件内自由函数 `max_purge_seq_id(&sqlite_db, metadata_segment.id, vector_segment.id)`，它返回 `current_max_seq_id(metadata).min(current_max_seq_id(vector))`——注释标题直白：“Never use the metadata watermark alone: vectors may still need replay.”。两段水位都持久化在 `max_seq_id` 表（每条 `(segment_id, seq_id)`），只有元数据行时结果是 0。若日志枚举是 `Log::Sqlite(log)`，再调 `log.has_purge_work(collection_id, max_seq_id)`，为假则直接 `return Ok(())`（关闭自动清理、没有更旧的行、已删或库重置等情形都不做截断）。`max_seq_id > 0` 时 `checkpoint_inspections` 加一（`local_purge_checkpoint_inspections`），再调 `hnsw_segment_manager.validate_persisted_checkpoint(&vector_segment.id, max_seq_id)`，失败变成 `UnsafeHnswCheckpoint`；通过后才 `log.purge_logs(collection_id, max_seq_id)`。

<figure class="wiki-viz" data-viz="chroma-lcm-trace" data-kind="trace-path" data-title="一次 Backfill 与 Purge 的访问轨迹：从两段水位到检查点校验"></figure>

## 数据结构长什么样

`LocalCompactionManager` 是 `#[derive(Clone)] pub struct`，五个字段全部是依赖句柄而非自有数据：`log: Log`（枚举，内部分派到内存、SQLite 或 gRPC 日志实现）、`sqlite_db: SqliteDb`（一个克隆费用低的句柄，被 `SqliteMetadataReader`/`Writer` 各自包一份使用）、`hnsw_segment_manager: LocalSegmentManager`（提供 `get_hnsw_reader`、`get_hnsw_writer`、`validate_persisted_checkpoint`）、`sysdb: SysDb`、`metrics: LocalCompactionMetrics`。没有缓存表、没有偏移游标、没有定时器状态——一切可变的偏移都落在 SQLite 的 `max_seq_id` 表、索引的 `applied_seq_id`/`replay_complete` 上。`LocalCompactionManagerConfig` 是空结构体 `{}`，`Debug` 手写为只打印名字（`f.debug_struct("LocalCompactionManager").finish()`），不输出字段值。`LocalCompactionMetrics` 两个 `Counter<u64>` 字段：`replay_attempts` 对应仪器 `local_log_replay_attempts`、`checkpoint_inspections` 对应 `local_purge_checkpoint_inspections`。`Component::queue_size` 返回字面量 1000（注释 TODO：Make this configurable），`on_start` 为空。`BackfillMessage` 与 `PurgeLogsMessage` 都只有 `collection_id` 一个字段，且不携带偏移——偏移全部由处理器现读。

### 三个水位各存在哪张表、哪个字段

第一张表是 SQLite 的 `max_seq_id(segment_id, seq_id)`，元数据段与向量段各占一行；它的读取入口是 `SqliteMetadataReader::current_max_seq_id(segment_id)`。单元测试 `purge_requires_both_durable_watermarks` 直接 `INSERT INTO max_seq_id (segment_id, seq_id) VALUES (?, ?)`：只给元数据段写 40 时代入 `max_purge_seq_id` 返回 0；再给向量段写 17 后返回 17——这直接说明两个方向都必须有行、结果永远是较小值。第二处是 HNSW index 对象上的 `applied_seq_id` 与 `replay_complete` 标志，经 `LocalHnswSegmentIndex`（`reader.index` / `writer.index`）读写：回填用它决定从哪条日志开始，`try_backfill_collection` 用 `replay_complete()` 决定要不要发 `BackfillMessage`。第三处是日志服务自己的游标，`Log::read` 的 `start_offset` 参数与 `Log::purge_logs` 的 `max_seq_id` 参数，SQLite 实现里查到的是 `embeddings_queue.seq_id` 行。数据结构上没有 `BackfillRequest` 或 job 描述，消息即全部输入。

### 错误枚举及其对调用方的含义

`CompactionManagerError` 把失败分成“拉不到日志”（`PullLogsFailure`，返回 `InvalidArgument`）、“元数据事务没落”（`MetadataApplyLogsFailed`，`Internal`）、“HNSW 读写失败”（`GetHnswWriterFailed` / `HnswApplyLogsError` / `HnswReaderError` / `HnswReaderConstructionError`，各自透传或 `Internal`）、“截断检查不通过”（`UnsafeHnswCheckpoint`，`FailedPrecondition`）、“清理失败”（`PurgeLogsFailure`，`Internal`）以及 schema 重建错误（`SchemaReconcileError`，透传 `SchemaError` 的码）。`ErrorCodes::FailedPrecondition` 让调用方能把“检查点不可用导致没删日志”与一般内部错误区分开；其余失败在调用方看来都只是 `BackfillError` 包装。所有这些错误都可以安全重试：回填失败时 `replay_complete` 仍是 false，下次读路径会再发消息；截断失败时日志行原封不动，下次写完或读时还会再试。

### 五层上的副本怎么读

<figure class="wiki-viz" data-viz="chroma-lcm-layers" data-kind="layer-graph" data-title="本地回放与截断在各层上的副本"></figure>

### 相反方向的边界：读侧的另一份数据

回填负责让“索引能回答查询”，但读请求返回的记录本身来自 `metadata_reader`，其类型是 `SqliteMetadataReader`。`LocalExecutor::get` 在调用 `try_backfill_collection` 之后才用计划 `plan` 去 `metadata_reader.get(plan)` 取记录，若计划要求返回向量，再从回填得到的 `hnsw_reader` 逐条把 `record.embedding` 补上。因此同一次回填同时追平了两样东西：元数据段供过滤与计数、HNSW 索引供近邻检索和向量取回；查询结果里两者的水位不会出现一条日志只到了一边的半态，因为回填先全部应用完才把完成标志置真，下一步的读所看到的是回填之后的状态（若读请求恰好与一次并发回填重叠，则由组件消息队列的顺序决定它看到的前后）。这也解释了为什么 HNSW 未初始化时 `hnsw_max_seq_id` 记 0：新索引要从日志头部重放，而已经写到 40 的元数据段不会重放。

<figure class="wiki-viz" data-viz="chroma-lcm-layout" data-kind="struct-layout" data-title="LocalCompactionManager 字段、它包住的类型和实现里的常量"></figure>

## 怎么实现的

### 为什么要取两个水位的较小值

`Log::read(tenant, dbname, collection_id, start_offset, limit, …)` 从 `mt_min_hnsw` 之后开始拉日志。看两个方向的偏差：若元数据水位（40）高于 HNSW 已应用偏移（37），从较小值 37 起拉才不会漏掉元数据已消费但向量未应用的 38..40；随后掩码表再确保元数据不会重放 38..40。若反过来 HNSW 已应用偏移更高（比如它直接从 writer 里消费了增量），元数据仍然从自己的水位之后应用，漏掉的那段由较小值起拉确保拿到，掩码把已应用的向量部分剔除。`offset <= 水位` 的记录都用 `set_visibility(false)` 从相应那份 Chunk 的可见集剔除，所以两条数据流互不干扰。

### 回填的可重入性与完成标记

先 `set_replay_complete(false)` 再读水位、再应用，是一个有意的顺序：只要还没执行到最后一行 `set_replay_complete(true)`，中途任何失败（拉日志失败、元数据事务失败、HNSW writer 应用失败）都会让下一次 Backfill 重新从头算两个水位。因为两次应用都按各自水位做了幂等裁剪，重复执行是安全的。`applied_seq_id` 读失败映射成 `GetHnswWriterFailed`（虽然步骤是读）；这是错误命名上的一处小不一致，读者按枚举变体核对即可。

### 元数据事务里的 schema 更新

`apply_logs` 的参数第三项是 `Option<Schema>`：只有 `schema_previously_persisted` 为真才把持久化的 schema 传进去（此时 `schema_update` 才会被处理并通过 `update_collection_schema` 写回集合记录）；若集合此前压根没持久化 schema，则传 `None` 且不更新——本地现构造的 Schema 只用于本次应用。四条元数据写入路径（`begin`、`apply_logs`、可选 `update_collection_schema`、`commit`）失败都折叠为同一个 `MetadataApplyLogsFailed`（`ErrorCodes::Internal`），所以从错误码上分不出是开事务失败还是提交失败，需要看被包装的 source error。

### 为什么拓扑断在 Purge 前

`max_purge_seq_id` 是只读的持久水位，不加载 HNSW。但源码注释提醒：水位在检查点后来变得不可用之后就不可信，因此当 `max_seq_id > 0` 时还要 `validate_persisted_checkpoint(vector_segment.id, max_seq_id)`，把“HNSW 持久化检查点是否真的有效可恢复”作为截断日志的前置条件；失败返回 `UnsafeHnswCheckpoint`（`ErrorCodes::FailedPrecondition`），`self.log.purge_logs` 不执行。`has_purge_work` 的 SQLite 实现还做了 `automatically_purge` 开关（关闭则直接 false）和 `EXISTS (SELECT 1 FROM embeddings_queue WHERE topic = ? AND seq_id < ?)` 检查，所以即使水位非零而日志已被删（或重置）也不会误截。

### 谁发这两个消息：本地执行器与 SQLite 日志，而非集群 CompactionManager

又是一处清单与源码的差异：定义 `BackfillMessage` / `PurgeLogsMessage` 的 `local_compaction_manager.rs` 并没有被集群 `rust/worker/src/compactor/` 引用。发消息的地方有两处，都在本地系统里：其一 `rust/frontend/src/executor/local.rs` 的 `LocalExecutor::try_backfill_collection`——每次本地 get/query 前先取该集合当前的 HNSW writer 包成 reader，若 `reader.index.replay_complete()` 为 false 就 `compactor_handle.request(BackfillMessage { collection_id })`，无论回填成功与否**随后总会**发一次 `PurgeLogsMessage`（注释：即使这个实例已回放完，也可能有一次失败的 purge 要重试；compactor 会先检查是否够格再验检查点），然后依次 `backfill_result?` 与 `purge_result?`；其二 `rust/log/src/sqlite_log.rs` 的 `push_logs` 在事务提交后若 `compactor_handle.get()` 有值（`init_compactor_handle` 设置），同样先请求回填再请求截断，且先记录 purge 的错误再 `backfill_result??`。句柄通过 registry 取得并在前端/Python 绑定的启动路径传入。注释还说明为什么用“每次现查索引是否回放完成”而不是集合级 backfilled 标志：索引可能被逐出内存，旧标志不能证明新实例已应用到日志尾部。因此本组件的准确画像是：**被本地读/写路径同步请求的日志回放与截断执行器**，没有自己的周期循环。

## 一次操作里数据怎么变

假设集合已初始化、维度 3、schema 已持久化，SQLite 的 `max_seq_id` 表中元数据段和向量段均为 40；本地 HNSW reader 的 `applied_seq_id = 37`；日志里 38..42 五条待追。用户执行一次本地 get，`try_backfill_collection` 取 HNSW writer 包成 reader，发现 `replay_complete()` 为假，于是 `compactor_handle.request(BackfillMessage { collection_id })`。

- 收到 `BackfillMessage`：`replay_attempts += 1`。SysDB 返回集合与段。reader 取到：`set_replay_complete(false)`，`hnsw_max_seq_id = 37`。`mt_max_seq_id = 40`。`log.read(..., min(40,37)=37)` 返回 38..42。`mt_visibility` 为 [假,假,假,真,真]，`hnsw_visibility` 全真。
- 元数据：按掩码只应用 41、42，事务提交后元数据段与 `max_seq_id[metadata]` 追到 42（假设 `apply_logs` 内部更新水位，从“元数据水位 40 且 > HNSW 37 的落后情形”可推）。HNSW writer 应用全部 38..42，`set_replay_complete(true)` 后 `applied_seq_id` 变为 42。
- 收到 `PurgeLogsMessage`：`max_purge_seq_id = min(42, 向量段持久水位)`；向量段水位此时若仍是 40（HNSW writer 的 `applied_seq_id` 不等于段持久水位，后者只在 flush 时推进），min 仍是 40，截断只到 40，41、42 仍留在日志里等下次。若向量段持久水位也已到 42，`has_purge_work` 返回真，`checkpoint_inspections += 1`，`validate_persisted_checkpoint(vector_id, 42)` 通过，`log.purge_logs(collection_id, 42)` 删掉偏移不超过 42 的已消费行。
- 调用方拿到两个结果：`try_backfill_collection` 保存 `backfill_result` 不立即 `?`，先发 purge，记录 purge 错误，再 `backfill_result?`、`purge_result?`；因此即使回填失败，也已经尝试过一次可做的截断，回填失败优先作为返回错误。
- 失败分支一：在元数据 `apply_logs` 阶段出错，事务不提交，错误 `MetadataApplyLogsFailed` 返回；下一次 Backfill 再次 `set_replay_complete(false)`、再读水位、再拉日志。
- 失败分支二：purge 时检查点文件不可用，`validate_persisted_checkpoint` 返回 IO 错误，包装为 `UnsafeHnswCheckpoint`，日志保持不动，等后续重新可恢复后再截断。
- 下一轮读路径：`try_backfill_collection` 再取 writer 包成 reader，先看 `replay_complete()`；若上一轮回填成功并置了 true、索引也还在内存里，就不再发 `BackfillMessage`，但仍会发一次 `PurgeLogsMessage`——把可能残留的 41、42 或先前失败的截断补做。写入路径 `push_logs` 则在提交事务后同样依次请求这两条消息，所以用户刚 add 完的一次查询，不需要等待任何后台循环即可看到已回放的数据。

### 一次操作的完整因果

在这个具体场景里，因果链可以压成一句：读请求发现 HNSW 实例的 `replay_complete` 是假 → 请求回填 → 处理器用两个水位中较小的那个起拉日志、用可见性掩码让元数据只补自己欠的三条而向量补齐自己欠的五条 → 元数据事务提交、向量 writer 追平、索引标记完成 → 读请求接着请求截断 → 处理器按持久水位与检查点状态决定只删到哪一行 → 返回数据给调用方。紧接着的下一次读让同一链路因完成标志已为真而跳过了回填、只保留截断步骤，直到索引被逐出内存或写入新日志再次使 `replay_complete` 失效。

## 关键取舍

**不设自有定时器、只做消息处理**。把“何时做”留给本地执行器与 SQLite 日志的调用点，管理器本身无状态、可重复执行。代价是它不能独立触发——脱离 `request(…, None)` 的调用方，它就只是两个可调用的 `handle`（测试中通过 `init_compactor_handle` 注入句柄后直接发消息）。

**以水位裁剪、按段可见性双写**。同一条日志可能同时需要进元数据与向量，也可能只进其中一个；用布尔掩码一张记录列表两个视图，避免复制记录体。代价是 `Chunk` 的可见性只对部分实现语义明确定义，依赖方要保证下游尊重掩码。

**不 flush、只推进内存状态**。本地回填追求快速追平，两边以内存 writer 状态 + 持久水位协作；真正刷盘由另一条路径（写路径的自动 flush 策略 `FLUSH_METHOD`、`max_buffer_size` 等）负责。代价是持久水位与实际索引状态可能短暂不一致，所以 purge 要同时看两个水位并校验检查点。

**错误粒度粗、错误常态可重试**。元数据阶段四种失败合成一个错误码，但 `replay_complete=false` 的标记保证了任何中途失败都会被下次 Backfill 重跑，语义上幂等。

## 边界与常见误解

- **误解：LocalCompactionManager 自己会定时调度。** 源码里 `on_start` 是空函数，组件没有计时器字段；`Handler<BackfillMessage>` 与 `Handler<PurgeLogsMessage>` 只是响应外部调用方发来的消息，本地模式下调用方是执行器 `try_backfill_collection`（读路径上按需要）与 SQLite 日志 `push_logs`（写完请求），不是集群 compactor 的定时器。
- **误解：它合拢“段”、会产生新的段文件。** 回填只对现有元数据段与 HNSW writer 应用日志并设置完成标记，没有 flush、没有新文件路径，也不调用 `ApplyLogsOrchestrator`。
- **误解：截断日志只看元数据水位就行。** `max_purge_seq_id` 取元数据与向量两段持久水位的较小值，并注释强调不能只看元数据；水位非零时还要 `validate_persisted_checkpoint`，无效即拒绝截断（`FailedPrecondition`）。
- **误解：HNSW 已应用偏移与向量段持久水位是同一个数。** 前者来自内存 HNSW index 的 `applied_seq_id()`，后者是 SQLite `max_seq_id` 表里向量段那一行；两者用途不同，日志读取用前者与元数据水位比较，purge 用后者与元数据持久水位比较。
- **误解：它需要一个独立 compactor 服务进程。** 它跑在本地 System 进程内，由本地执行器和 SQLite 日志在需要时同步请求，不需要另起服务进程；但组件本身不是没有外部驱动，也不能自己决定何时运行。

## 源码落点

| 关心什么 | 去哪看 |
|---|---|
| 类型、字段、Handler 入口 | `rust/log/src/local_compaction_manager.rs` 的 `LocalCompactionManager`、`BackfillMessage`、`PurgeLogsMessage` |
| 回填流程与双水位裁剪 | 同文件的 `impl Handler<BackfillMessage>` 中的 `handle` |
| 截断校验 | 同文件的 `impl Handler<PurgeLogsMessage>` 与 `max_purge_seq_id` |
| 错误码映射 | 同文件的 `CompactionManagerError` 与 `ChromaError::code` |
| 指标 | 同文件的 `LocalCompactionMetrics`、`replay_attempts`、`checkpoint_inspections` |
| 日志有活可干的判定 | `rust/log/src/sqlite_log.rs` 的 `has_purge_work` |

## 参考

- [Chroma 源码仓库：local_compaction_manager.rs](https://github.com/chroma-core/chroma/blob/main/rust/log/src/local_compaction_manager.rs)
- [Chroma 源码仓库：log crate](https://github.com/chroma-core/chroma/tree/main/rust/log/src)

## 与主核 / AI 的关系

本地嵌入模式下，用户写入后立刻查询能否看到数据、磁盘上日志会不会无限增长，都由这个组件的两个消息处理器决定一端。它展示了一个典型取舍：把“回放”做成幂等的、按水位驱动的短动作，把“截断”做成有检查点护栏的删除动作，从而在单机进程内用几条 SQLite 记录和内存完成与集群 compactor 等价的核心职责。理解它与 `CompactionManager` 的消息边界，就能明白为什么本地模式没有独立 compactor 进程却仍有完整的写入→索引→清理闭环。
