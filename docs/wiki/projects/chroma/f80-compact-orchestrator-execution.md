---
project: chroma
feature: compact-orchestrator-execution
title: CompactOrchestrator 执行编排：取日志、物化应用、刷段、注册，以及多条旁路
page_type: feature
schema_version: 2
refs:
  - path: rust/worker/src/execution/orchestration/compact.rs
    symbols: [CompactionContext, CompactionMetrics, CompactionError, ExecutionState, CollectionCompactInfo, CompactWriters, CompactionResponse, compact, run_compaction, run_get_logs, run_apply_logs, run_register, run_regular_compaction_workflow, run_attached_function_workflow, run_backfill_attached_function_workflow, stale_attached_function_ids, needs_sync_function_backfill]
  - path: rust/worker/src/execution/orchestration/log_fetch_orchestrator.rs
    symbols: [LogFetchOrchestrator, LogFetchOrchestratorResponse, RequireCompactionOffsetRepair, RequireFunctionBackfill, materialize_log]
  - path: rust/worker/src/execution/orchestration/apply_logs_orchestrator.rs
    symbols: [ApplyLogsOrchestrator, ApplyLogsOrchestratorResponse, initial_tasks, finish_materialized_output]
  - path: rust/worker/src/execution/orchestration/register_orchestrator.rs
    symbols: [RegisterOrchestrator, CollectionRegisterInfo, initial_tasks]
  - path: rust/worker/src/execution/operators/register.rs
    symbols: [RegisterOperator, RegisterInput, flush_compaction, update_collection_log_offset]
  - path: rust/worker/src/execution/operators/materialize_logs.rs
    symbols: [MaterializeLogOperator, materialize_logs]
  - path: rust/worker/src/execution/operators/partition_log.rs
    symbols: [PartitionOperator, chunk_grouping_key]
  - path: rust/worker/src/execution/operators/flush_segment_writer.rs
    symbols: [FlushSegmentWriterOperator, SegmentFlushInfo]
  - path: rust/worker/src/compactor/config.rs
    symbols: [CompactorConfig, default_max_compaction_size, default_max_partition_size]
  - path: rust/worker/src/compactor/compaction_manager.rs
    symbols: [process_completions, require_repair, drain_collections_requiring_repair]
---

# CompactOrchestrator 执行编排：取日志、物化应用、刷段、注册，以及多条旁路

## 先讲个场景

调度器挑出一个集合，放进了 `job_queue`，下一步就是真正干活。一个集合里既有已落盘并在查询侧被读的段（记录段、元数据段、向量段），也有持续追加的日志流。合拢要做的就是：把“水位之后”的日志读出来，按记录原貌算出插入与删除的净效果，写进各段的新状态，刷成新文件，最后告诉目录服务（SysDB）“这个集合现在版本 v+1，用这些新文件”，并推进日志服务里的位点。

在源码里，这整条链路叫 `compact()`，入口是 `rust/worker/src/execution/orchestration/compact.rs` 里的自由函数，文件在仓库里约 5300 行，其中真正干活的代码到 1165 行左右就结束了，后面 4000 多行是测试。文件里并没有一个叫 `CompactOrchestrator` 的 struct；与这个名字对应的是一组类型与函数：`CompactionContext` 持有本次合拢的全部上下文并实现 `run_compaction` 等流程方法；`CompactionResponse` 是返回枚举；`ExecutionState` 是状态枚举；分阶段的编排各由独立的结构承担——`LogFetchOrchestrator`、`ApplyLogsOrchestrator`、`RegisterOrchestrator`、`AttachedFunctionOrchestrator`。选题清单说“CompactOrchestrator 管着全流程”大体对，但读者要按源码的名字去找：找入口就找 `compact` 与 `CompactionContext`。

还有一个必须提前说清的误解：合拢过程**并不是把旧段整段读出来再合并成一个大段**。记录段、元数据段、向量段作为 writer 原地累加新写入，`ApplyLogToSegmentWriterOperator` 把物化好的日志交给仍指向旧文件路径的 writer，由 writer 在前缀上追写；`flush()` 写的是新文件并返回路径，SysDB 里换成新路径后旧文件由垃圾回收器处理。因此合拢期间查询侧读到的始终是 SysDB 当前版本指向的那组文件，直到注册那一步才切换。

这一页分四图：执行路径上的分叉、两个规模旋钮的定性取舍、写侧三个 writer 的节点树、跨组件时序。每一部分都尽量落到具体函数与字段。

## 一句话职责

`compact()` 用 `CompactionContext` 串起四个阶段的编排：`run_get_logs` 取回增量日志并物化，`run_apply_logs` 把物化的分片分区写入三个段 writer 并 commit、flush 出 `SegmentFlushInfo`，`run_register` 调用 `sysdb.flush_compaction` 再更新日志位点，`CompactionResponse` 把成功或需修复偏移这两类结果交回 `CompactionManager`；同一框架还托管重建、附加函数回填与函数消费者等旁路。

## 机制是什么

### 入口只有两个函数：自由函数 compact 与方法 run_compaction

`pub async fn compact(…)` 接收 `system`、`collection_id`、`database_name`、`rebuild_info`、`fetch_log_batch_size`、`fetch_log_concurrency`、`max_compaction_size`、`max_partition_size`、`log`、`sysdb`、`blockfile_provider`、`hnsw_index_provider`、`spann_provider`、`dispatcher`、`is_function_disabled`、`fragment_fetcher`、`bloom_filter_manager`、`shard_size`、`work_queue_client` 以及测试用的 `poison_offset`。它 `CompactionContext::new(…)` 固定 `is_fn_consumer=false`，用 `Box::pin(compaction_context.run_compaction(collection_id, database_name, system)).await` 执行，再 `Box::pin(compaction_context.cleanup()).await`（`cleanup` 方法体为空）。

`run_compaction` 是一张流程图：先 `run_get_logs`，按返回的三种枚举分别处理，然后进入左右并行的函数侧与普通侧，汇合后 `run_register`，最后返回 `CompactionResponse::Success { job_id: collection_id.into() }`。另有函数消费者入口通过 `CompactionContext::new_with_log_offset` 设置 `log_start_offset`（`start_offset` 字段在 `new` 里为 `None`），并用 `is_fn_consumer=true` 构造上下文。

### 取日志阶段的三类结果

`run_get_logs` 先把 `self.collection_info` 重置为 `OnceCell::new()`，构造 `LogFetchOrchestrator`（`is_getting_compacted_logs=true` 时临时把 `rebuild_info` 设成空段集，这在函数回填里用来读整段状态而不受 `max_compaction_size` 窗口限制），`run(system)` 后 match：

- `Success(success)`：把 `materialized`、`collection_info`、`resolved_attached_functions` 重新包成 `Success` 返回，并把 `collection_info` 写进 `OnceCell`。
- `RequireCompactionOffsetRepair(repair)`：原样转成同名返回，携带 `job_id`、`database_name`、`witnessed_offset_in_sysdb`。触发点在 `LogFetchOrchestrator` 处理 `FetchLogOutput`：拉回的 `output` 为空时打 warn“log compaction offset is behind the sysdb. Repairing.”并返回该枚举。`CompactionManager::process_completions` 收到后会 `require_repair` 并 `succeed_job`，稍后 `repair_log_offsets` 调 `RepairLogOffsets` 算子回写。
- `RequireFunctionBackfill(backfill)`：同样写 `collection_info`，返回该枚举。

### 偏移修复与函数回填是“正常返回”，不是错误

`run_compaction` 里 `RequireCompactionOffsetRepair` 直接 `return Ok(… )`。这不是错误路径：调度层不把它记作失败，也不会重试这个 job，而是清掉进行中占位、等独立的修复流程纠正偏移，下一轮这个集合会因为 `sysdb` 读回的偏移已对齐而重新被调度。

`RequireFunctionBackfill` 在 `is_function_disabled` 为真时直接采用 `backfill.materialized` 与 `collection_info` 继续普通流程；否则调用 `run_backfill_attached_function_workflow`。它先 `stale_attached_function_ids`：`GetAttachedFunctionOperator` 查集合挂的附加函数，若任意函数的 `completion_offset` 大于 `log_position.max(0)` 则报 `InvariantViolation("Log position is less than completion offset")`；`needs_sync_function_backfill` 判断 `completion_offset < compaction_offset.max(0) as u64` 既“落后又还没完成”的函数，收集成 `stale_function_ids`。非空时用 `is_getting_compacted_logs=true` 再取一次日志，把 `FunctionInputCollectionData { collection_info, materialized_log_data, resolved_attached_functions: Vec::new() }` 对每个 stale 函数依次 `run_attached_function_workflow(…, is_backfill=true, Some(id))`，产出注册信息就立刻 `run_register`。若至少补了一个函数返回 `BackfillCompleted`，`run_compaction` 收到这个分支就返回 `Success` 结束本次 job；若 `NoBackfillRequired` 则复用已取到的日志继续。

### 主体并行：普通合拢与附加函数共用一次取日志

进入主体前先把 `log_fetch_records` 克隆出两份：一份进 `FunctionInputCollectionData`（连同 `collection_info`、空的 `resolved_attached_functions`），一份留给 `run_regular_compaction_workflow`。随后克隆 `self` 为 `self_clone_fn` 与 `self_clone_compact`（以及 `system`），各自 Box::pin 成 future 以免大状态机撑爆栈。

`is_fn_consumer` 为真时只 `await fn_future`；为假时 `tokio::try_join!(fn_future, compact_future)`。`fn_future` 内部在 `is_function_disabled` 为真时直接 `Ok(None)`；否则 `run_attached_function_workflow` 调 `run_attached_function`（`AttachedFunctionOrchestrator::run`，用 `clone_for_new_collection` 的上下文），把结果里的 `output_collection_info` 写进 `self.collection_info`（覆盖为输出集合），再 `run_apply_logs(materialized_output, …)` 把函数产出写进输出集合，返回 `Some((function_context, collection_register_info))`。`regular_compaction_workflow` 对输入集合 `run_apply_logs` 后构造 `CollectionRegisterInfo`。

### 汇合与不变量检查

两路结果收集进 `results: Vec<CollectionRegisterInfo>`：函数侧有 `Some` 时记录 `function_context` 并 push；普通侧 push 前检查一条不变量——若 `flush_results.is_empty()` 则 `collection_logical_size_bytes` 必须等于原有的 `size_bytes_post_compaction`，否则 `InvariantViolation("Collection logical size bytes should be equal to whatever it started with")`。`run_register(results.clone(), function_context, …)` 的返回值被丢弃（`let _ = …?`），只要 `?` 通过就返回 `Success`。注意 `run_register` 里 `collection_register_infos.is_empty() || len > 2` 会直接 `InvariantViolation`，所以函数侧与普通侧最多各一条，且至少要有一条。

### 注册分支：三种算子对应三种来源

`RegisterOrchestrator::initial_tasks` 把 `collection_register_infos` 逐个 `CollectionFlushInfo::try_from` 转换（失败即 `Invalid database name in collection flush info`）。有 `function_context` 时：同步函数要求 `input_progress.len()==1`，派发 `FinishAttachedFunctionOperator`，输入含 `collection_flush_infos`、函数 ID、首个进度的 `updated_completion_offset`、`sysdb` 与 `log`；异步且 `is_fn_consumer` 时要求有 `work_queue_client`，派 `FinishAsyncWorkOperator`，把每个进度映射成 `FinishAsyncWorkItem { input_collection_id, completion_offset }`。无函数上下文时取第一条 `CollectionRegisterInfo`，把 `pulled_log_offset`、`collection.version`、`flush_results` 转成的 `Arc<[SegmentFlushInfo]>`、`total_records_post_compaction`、`collection_logical_size_bytes`、`schema` 一起塞进 `RegisterInput`。任务结果回来，`RegisterOrchestrator` 用 `terminate_with_result` 结束自己，成功时产出 `RegisterOrchestratorResponse::new(collection_id.into())`。

<figure class="wiki-viz" data-viz="chroma-co-flow" data-kind="flow-chart" data-title="compact() 途中的六处分叉：偏移修复、函数回填与函数门控、并行 join、注册分支"></figure>

## 数据结构长什么样

### CompactionContext 的字段分组

`CompactionContext` 的字段可按职责分五组。状态槽：`collection_info: OnceCell<CollectionCompactInfo>`，在 `CompactionContext` 的 `new` 里尚未填写，由日志阶段写入，后续通过 `get_collection_info`/`get_collection_info_mut` 取用，未设置则 `InvariantViolation("Collection info should have been set")`。依赖句柄：`log: Log`、`sysdb: SysDb`、`blockfile_provider: BlockfileProvider`、`hnsw_provider: HnswIndexProvider`、`spann_provider: SpannProvider`、`dispatcher: ComponentHandle<Dispatcher>`、`orchestrator_context: OrchestratorContext`。模式开关：`rebuild_info: Option<RebuildInfo>`、`is_function_disabled: bool`、`is_fn_consumer: bool`、`shard_size: Option<u64>`。规模旋钮：`fetch_log_batch_size: u32`、`fetch_log_concurrency: usize`、`max_compaction_size: usize`、`max_partition_size: usize`。可选设施：`fragment_fetcher: Option<Arc<FragmentFetcher>>`、`bloom_filter_manager: Option<BloomFilterManager>`、`work_queue_client: Option<WorkQueueClient>`、`log_start_offset: Option<i64>`，以及仅测试编译的 `poison_offset`。`Clone` 实现里 `orchestrator_context` 每次 `OrchestratorContext::new(self.dispatcher.clone())` 新造，其余克隆句柄或复制标量——因此每个并行分支有自己的编排器标识与取消令牌。

### CollectionCompactInfo 与 CompactWriters

`CollectionCompactInfo` 是每个集合这一轮合拢的可变状态：`collection_id: CollectionUuid`、`collection: Collection`（整条目录记录，包含 `log_position`、`version`、`total_records_post_compaction`、`size_bytes_post_compaction`、`schema` 等），`writers: Option<CompactWriters>`（日志阶段填好），`pulled_log_offset: i64`，`hnsw_index_uuid: Option<IndexUuid>`，`schema: Option<Schema>`，以及 `original_segment_flush_infos: Vec<SegmentFlushInfo>`——注释说明这是重建清路径之前从 SysDB 拿到的原始段刷写信息，选择性重建时用来让未重建的段继续出现在版本文件里。

`CompactWriters` 四个字段：`record_reader: Option<RecordSegmentReader<'static>>`、`metadata_writer: MetadataSegmentWriter<'static>`、`record_writer: RecordSegmentWriter`、`vector_writer: VectorSegmentWriter`。它的 `create_new_shard(collection, blockfile_provider, bloom_filter_manager, spann_provider)` 依次让 record 建新分片、metadata 建新分片、vector 基于新 record shard 建索引分片，供 `SealOperator` 在活跃分片超 `shard_size` 时调用。

### 请求与响应的枚举

`CompactionResponse` 两个变体：`Success { job_id: JobId }` 与 `RequireCompactionOffsetRepair { job_id, database_name: DatabaseName, witnessed_offset_in_sysdb: i64 }`。`require_repair` 的结果不在 `run_register` 后出现，它只来自取日志阶段。

`CompactionMetrics` 只含一个 `total_logs_applied_flushed: Counter<u64>`（仪器 `total_logs_applied_flushed`，meter 名 `chroma.compactor`），在 `ApplyLogsOrchestrator::finish_materialized_output` 里加上 `num_materialized_logs`。`ExecutionState` 四个值 `Pending`、`Partition`、`MaterializeApplyCommitFlush`、`Register` 是编排器流转的显式标注（在 `log_fetch_orchestrator.rs` 与 `apply_logs_orchestrator.rs` 里的 `state` 字段上使用）。错误枚举 `CompactionError` 覆盖 `CompactionContextError`、`ApplyLogs`、`Register`、`AttachedFunction` 等来源并有 `should_trace_error` 决定是否打日志。

### ApplyLogsOrchestratorResponse 与 RegisterInput

`ApplyLogsOrchestratorResponse` 五个字段：`job_id: JobId`、`total_records_post_compaction: u64`、`flush_results: Vec<SegmentFlushInfo>`、`collection_logical_size_bytes: u64`、`schema: Option<Schema>`。空日志快路径 `new_with_empty_results` 拿原集合的统计与 schema 填这四个。`RegisterInput` 则是这组值加上 `tenant: String`、`database_name: DatabaseName`、`collection_id: CollectionUuid`、`log_position: i64`、`collection_version: i32`（注释：flush 成功后版本加一，SysDB 现有版本不等于它则失败）、`segment_flush_info: Arc<[SegmentFlushInfo]>`、`sysdb: SysDb`、`log: Log`、`schema`；输出 `RegisterOutput` 仅包住 `FlushCompactionResponse`。

### CompactionError 与执行状态

`CompactionError` 把各阶段错误归并成一个枚举：`CompactionContextError`（`InvariantViolation` 等上下文不变量破坏）、日志取回与物化错误、`ApplyLogs` 阶段错误、`Register` 阶段错误、附加函数错误等，并实现 `ChromaError::code` 与 `should_trace_error`（某些“取消”类错误不刷错误日志）。`Visible` 层面，调用方只看 `Result<CompactionResponse, CompactionError>`。`ExecutionState` 的四个变体 `Pending`、`Partition`、`MaterializeApplyCommitFlush`、`Register` 是写在编排器字段上的显式阶段标记：`LogFetchOrchestrator` 从 `Pending` 起，进入分区与物化时置为 `MaterializeApplyCommitFlush`；`ApplyLogsOrchestrator` 构造时也置于该值、finish 时改成 `Register`。它是编排器内部的进度提示，不是跨进程持久化的状态机。

### 三个算子输入/输出结构

`MaterializeLogInput` 四个字段：`logs: Chunk<LogRecord>`、`record_reader: Option<RecordSegmentReader<'static>>`、`offset_ids: Vec<Arc<AtomicU32>>`（每分片一个，初值为该分片最大 offset id 加一）、`plan: RecordSegmentReaderOptions`（目前只有 `use_bloom_filter: bool`）。输出 `MaterializeLogOutput { result: PartitionedMaterializeLogsResult, collection_logical_size_delta: i64 }`，前者是 `Vec` 套每个分片的记录列表。`FlushSegmentWriterInput` 只有一个字段 `segment_flusher: Mutex<Option<ChromaSegmentFlusher>>`——用 `Option` 保证 flusher 只能被 `take` 一次，输出 `FlushSegmentWriterOutput { flush_info: SegmentFlushInfo }`。`ApplyLogToSegmentWriterInput` 持有一个 `ChromaSegmentWriter<'static>` 枚举（Metadata / Record / Vector）加上物化输出、可选的旧 `RecordSegmentReader`、可选的 schema（仅元数据用）和测试用 poison offset；输出带 `segment_id`、`segment_type`、可选 `schema_update`。`RebuildInfo` 只有两个字段：`segment_scopes: HashSet<SegmentScope>` 与 `shard_index: Option<u32>`，前者空集等同“全选”，后者定位重建的分片编号；`FunctionInputCollectionData` 则把输入集合信息、物化日志与解析出的附加函数列表打包成一个结构交给函数编排器。`CollectionRegisterInfo` 是三个阶段之间流转的最终产物：集合信息（含版本、日志位置、记录数、schema）、本次 flush 的段信息列表与逻辑大小三项，缺一不可。

<figure class="wiki-viz" data-viz="chroma-co-params" data-kind="curve-plot" data-title="max_compaction_size 与 max_partition_size 的定性取舍曲线与工作量估算"></figure>

## 怎么实现的

### 日志取回：从哪个位点取、取多少

`LogFetchOrchestrator` 收到 `GetCollectionAndSegmentsOutput` 后设置 `pulled_log_offset = collection.log_position`。基准路径 `FetchLogOperator` 的 `start_log_offset_id` 取 `collection.log_position + 1`（除非上下文设了 `log_start_offset`，则取它加一，见 `u64::try_from(offset + 1).unwrap_or_default()`），`batch_size = fetch_log_batch_size`、`maximum_fetch_count = Some(max_compaction_size as u32)`、`fetch_log_concurrency` 原样带进算子；`log_upper_bound_offset` 在普通路径为 `None`。异步函数消费者会走另一条：`should_resolve_async_fn_boundary` 为真时先用 `GetAsyncFnFetchBoundaries` 规划上界，设置 `log_upper_bound_offset`。每收到一个 `FetchLogOutput`，用最后一条记录的 `log_offset` 改写 `collection_info.pulled_log_offset`；若输出为空则转入前面说的偏移修复。

### 段 writer 的准备与 schema/路径校验

拿到集合后先按 `record_segment` 构造 `RecordSegmentReader`（供物化读旧状态与分片）。若 `collection.dimension` 为 `None`（尚未初始化），则不建 writer，直接把日志任务派出去，后续空物化会走空快路径。已初始化时检查 `vector_segment`、`metadata_segment`、`record_segment` 的 `matches_schema(schema)`，任一不匹配就打日志“Schema/file_path mismatch — blocking incremental compaction. Run rebuild to migrate.”并返回 `LogFetchOrchestratorError::SchemaMismatch`；仅当 `is_rebuild()` 时放行，多分片（`num_shards() > 1`）还会返回 `MultiShardMigrationNotSupported`。重建会把活跃 scope 内的段的文件路径清空（`clear_shard_file_paths(shard_index)`），然后构造 `record_writer = RecordSegmentWriter::from_segment(…cmek…)`、`metadata_writer = MetadataSegmentWriter::from_segment(…)`、`vector_writer = VectorSegmentWriter::from_segment(…dimension, hnsw_provider, spann_provider…)`；重建时 `record_reader` 置 `None`。最后装成 `CompactWriters` 写进 `collection_info.writers`。`original_segment_flush_infos` 就在这一步之前保存了三个段的 `id` 与 `file_path` 克隆，供选择性重建时补全。

### 物化：把日志变成每个分片的净变记录

日志响应处理完后，`LogFetchOrchestrator` 的 `partition` 把已取日志按 `max_compaction_size` 与 `max_partition_size` 整理后送入 `materialize_log`。后者把 `state` 设为 `MaterializeApplyCommitFlush`，取 `record_reader` 的 `get_max_offset_ids()` 各加一构造 `next_max_offset_ids: Vec<Arc<AtomicU32>>`（无 reader 时是单元素 1），读一遍 reader 的 `count()` 写入 `collection_info.collection.total_records_post_compaction`，再按是否配了 bloom 且总日志数不小于 `storage_fetch_threshold()` 决定 `RecordSegmentReaderOptions { use_bloom_filter }`。每个分区派发一个 `MaterializeLogOperator`，`num_uncompleted_materialization_tasks = partitions.len()`。`MaterializeLogOperator::run` 若拿得到 `record_reader` 就先 `partition_logs(logs, plan)` 按分片切开，否则整块算一片；对每一片取对应 shard reader 与 offset_id，调 chroma_segment 的 `materialize_logs(shard_reader, logs, offset_id, plan)` 得到该片结果，并逐条 `hydrate` 后累加 `compute_logical_size_delta_bytes()`。输出 `MaterializeLogOutput { result: PartitionedMaterializeLogsResult { shards }, collection_logical_size_delta }`。

### 分区是软上限，分组键决定并行粒度

`PartitionOperator` 的文档写明：它按 key 把操作分进分区，同一 key 的操作必须在同一分区，因此 `max_partition_size` 是软上限——某个 key 的操作数超过它，分区只能被撑破而不是拆开同一 key。key 默认是精确 id；当集合元数据打开 `CHROMA_GROUP_CHUNK_SIBLINGS_KEY`（`MetadataValue::Bool(true)`）时，形如 `{base}-{digits}` 的 id 会被 `chunk_grouping_key` 折叠到 `base`，让同一文档的多个分块落进同一分区，保证下游能按顺序看到它们（注释举了 `mydoc-0`、`mydoc-12` 的例子，同时说明不开启时 `report-2024` 这类合法 id 仍各自为政）。这是分块集合的显式开关，不是全局默认行为。

### 写侧三段：apply、commit、flush

`ApplyLogsOrchestrator::initial_tasks` 有三种首步。若 `context.shard_size` 是 `Some(n)` 且 `n != 0` 且非重建，只派一个 `SealOperator`，输入含 `writers`、物化输出列表、`shard_size`、`collection`、三个 provider、bloom、`poison_offset`；否则对每个 `materialized_output` 校验非空、在非重建时累加 `collection_logical_size_delta`，然后为每个物化结果调 `create_apply_log_to_segment_writer_tasks`。该函数 `num_materialized_logs += materialized_logs.len()`，按 `scope_is_active` 对 RECORD、METADATA、VECTOR 各建一个 `ApplyLogToSegmentWriterOperator` 任务：

- Record 输入：`writers.record_writer`、物化日志、`writers.record_reader`。
- Metadata 输入：`writers.metadata_writer`、物化日志、`record_reader`、当前 `collection.schema` 克隆。
- Vector 输入：`writers.vector_writer`、物化日志、`writers.record_reader`（会 move，因为它是最后一项）。

每个段的未完成任务计数在 `num_uncompleted_tasks_by_segment: HashMap<SegmentUuid, i32>` 里置 1。任务回来的处理中，Metadata 段若带 `schema_update` 就把 `collection_info.schema.take()` 后 `existing.merge(&update)`，合并失败报 `Schema(err)`，原值 `None` 报 `InvalidSchema("schema not found")`。随后计数减一；归零且 `num_uncompleted_materialization_tasks == 0` 时 `get_segment_writer_by_id` 取对应 writer 派 `CommitSegmentWriterOperator`。

`CommitSegmentWriterOutput` 回来若是 record 段的 flusher，就把它 `count()` 写入 `total_records_post_compaction`，再派 `FlushSegmentWriterOperator`。它的 `run` 从 `FlushSegmentWriterInput { segment_flusher: Mutex<Option<ChromaSegmentFlusher>> }` 中 `take()` 取出 flusher（重复使用会 `SegmentFlusherMissing`），调 `flusher.flush()` 得 `file_paths`，返回 `SegmentFlushInfo { file_paths, segment_id }`。`ApplyLogsOrchestrator` 收 `FlushSegmentWriterOutput` 时移除该段的 span、把 `flush_info` 放进 `flush_results`、从待完成表删掉这个段，表空时进入 `finish_materialized_output`。

### finish 与选择性重建的补全

`finish_materialized_output` 把 `num_materialized_logs` 加进 `total_logs_applied_flushed`，`state = ExecutionState::Register`。若 `rebuild_info` 存在且 `segment_scopes` 非空，则只重建被选中的 scope，没动的段没有经过 apply/commit/flush，于是把 `original_segment_flush_infos` 中不在已 flush 集合里的段原样 push 回来，保证“版本文件里三段齐全”。最后 `collection_logical_size_bytes = collection.size_bytes_post_compaction.saturating_add_signed(self.collection_logical_size_delta_bytes)`，用 `ApplyLogsOrchestratorResponse::new(job_id, total_records_post_compaction, flush_results, size, schema)` 终止编排器。

### RegisterOperator 的顺序保证与版本校验

`RegisterOperator` 的注释点明顺序的原因：“We must make sure that the log position in sysdb is always greater than or equal to the log position in the log service”，否则可能丢合拢数据。所以先 `sysdb.flush_compaction(tenant, database_name, collection_id, log_position, collection_version, segment_flush_info, total_records_post_compaction, collection_logical_size_bytes, schema)`，文档说明它按 `collection_version` 做乐观校验并在成功后加一；该步失败直接返回 `RegisterError::FlushCompaction`，不会去更新日志位点。成功后才 `log.update_collection_log_offset(&tenant, database_name, collection_id, log_position)`，失败返回 `RegisterError::UpdateLogOffset`。两步都 Ok 才构造 `RegisterOutput`。SQLite 日志实现里 `update_collection_log_offset` 会对该集合所有段 `INSERT OR REPLACE INTO max_seq_id`（本地模式）。因此“目录切换”的精确含义是：SysDB 的集合记录与段文件路径在一次带版本校验的注册中整体换成新文件描述，日志位点紧随其后更新；查询侧不会看到半套文件。

### 重建与选择性重建路径

`RebuildInfo { segment_scopes: HashSet<SegmentScope>, shard_index: Option<u32> }` 放入上下文时，`scope_is_active` 对空集合返回真（向后兼容=全部活跃），否则看 `contains`。`is_full_rebuild` 再要求 RECORD 在活跃 scope 内；`is_rebuild` 只判断 `rebuild_info.is_some()`。重建时日志阶段会清空活跃段的路径、不建 `record_reader`，物化不读旧状态而直接从日志重建记录；`ApplyLogsOrchestrator` 在重建下既不累加逻辑大小差、也不走 seal；`finish` 把未重建段的原始 flush_info 补回。测试里 `test_metadata_rebuild_fts`、`test_rebuild_vector_only`、`test_rebuild_empty_filepath`、`test_some_empty_partitions`、`test_seal_with_sharding`、`test_rebuild_vector_segment_only_with_sharding` 等等覆盖这些分支，文件名与测试名能在该文件后半段对到。

### 附加函数的同步与异步边数

`AttachedFunctionOrchestrator` 输出 `Success { job_id, output_collection_info, materialized_output, function_context }`。`FunctionContext` 里 `is_async` 与 `input_progress` 决定注册算子：同步函数只允许一条进度且走 `FinishAttachedFunctionOperator`（带 `collection_flush_infos`、函数 ID、`updated_completion_offset`、`sysdb`、`log`）；异步函数注册时若 `is_fn_consumer` 则用 `FinishAsyncWorkOperator` 调 work queue 标记完成，非消费者侧不会走这条分支（走的是 `FinishAttachedFunctionOperator`，此时 `input_progress.len() > 1` 被显式拒绝：“Only async attached functions may register batched input progress”）。`async_function_boundary.rs` 另有一条检查：当异步函数消费者计算出的下一合拢边界窗口超过 `max_compaction_size` 时返回错误。`CompactionContext::clone_for_new_collection` 给输出集合的编排器准备一个独立上下文，避免与输入侧共享 `OnceCell`。

<figure class="wiki-viz" data-viz="chroma-co-tree" data-kind="tree-ops" data-title="ApplyLogsOrchestrator 写侧的节点树：三种 writer 的 Apply → Commit → Flush"></figure>

## 一次操作里数据怎么变

设定一个已初始化的集合 C：维度 3，`version = 7`，`log_position = 100`，现有记录数 50，现有逻辑大小 4096。SysDB 里三个段各带旧文件路径。此时日志流里偏移 101、102、103 三条记录：101 是新增 id=x，102 是 upsert id=x 改文档，103 是删除 id=y。

第一步，`start_compaction_batch` 调 `context.compact(C, db, tenant, None)`。`compact()` 构造 `CompactionContext`（`collection_info` 空、`rebuild_info = None`、`is_function_disabled` 按配置、`is_fn_consumer=false`），进 `run_compaction`。

第二步，`run_get_logs` 清 `OnceCell`，`LogFetchOrchestrator` 的 `GetCollectionAndSegments` 取回集合与三段。读回 `collection.log_position = 100`，`pulled_log_offset` 初值 100。`RecordSegmentReader` 构造成功；`matches_schema` 对三段都通过。三个 writer 从各自段的旧路径构造，记录在 `CompactWriters`，`collection_info.writers = Some(…)`。`original_segment_flush_infos` 记下三段的旧路径。`FetchLogOperator` 以 `start_log_offset_id = 101`、`maximum_fetch_count = Some(max_compaction_size)` 拉取，返回三条记录；`pulled_log_offset` 改为 103。

第三步，分区与物化。三条日志按分区规则（默认按 id）分块：若 `max_partition_size` 足够，`x` 的两条同属一组，`y` 单独一组。`MaterializeLogOperator` 对每组调 `materialize_logs`：读旧状态，算出 id=x 的净效果为“存在且为最后一次 upsert 的文档”，id=y 为“不存在（墓碑）”，并计算 `collection_logical_size_delta`（假设为 +120 字节）。`MaterializeLogOutput` 的交集结果记为 `[group_x, group_y]`。

第四步，`run_compaction` 判定 `LogFetchOrchestratorResponse::Success`，把集合信息写入 `OnceCell`。`shard_size` 若配置为 `None`，直接逐组建 apply 任务；假设普通模式且 `is_function_disabled = true`，函数侧 `Ok(None)`，只等普通侧。`ApplyLogsOrchestrator` 对 `group_x` 为 RECORD/METADATA/VECTOR 各建一个 apply 任务，`group_y` 同样，共 6 个；物化条数的计数把它加到 `num_materialized_logs`。每个段的待完成计数在派发 commit 前一直是活跃的。

第五步，apply 回包：Metadata 段若带回 schema 更新，就把它 merge 进 `collection_info.schema`。每个段的任务计数归零后派 commit；commit 返回 flusher，Record 的 flusher `count()` 写入 `total_records_post_compaction`（假设 50 + 1 = 51，因为 x 已存在，y 被删时不存在）。三个段分别 flush，各得 `SegmentFlushInfo { file_paths, segment_id }`，加入 `flush_results`。最后一个 flush 回包让待完成表清空，`finish_materialized_output` 执行：`collection_logical_size_bytes = 4096 + 120 = 4216`，`schema` 取合并后的值，返回 `ApplyLogsOrchestratorResponse`。`run_apply_logs` 把 `total_records_post_compaction` 与 `schema` 写回 `collection_info`，`run_regular_compaction_workflow` 把结果包装成 `CollectionRegisterInfo`。

第六步，`results = [compact_result]`，`run_register` 构造 `RegisterInput`（`log_position = pulled_log_offset = 103`、`collection_version = 7`、`flush_info` 为新路径、记录数 51、逻辑大小 4216、schema）。`RegisterOperator` 先 `sysdb.flush_compaction`：版本匹配则登记成功、SysDB 里版本变 8、三段路径更新为新 flush 的文件；再 `log.update_collection_log_offset(C, db, tenant, 103)`。两步成功，`RegisterOrchestrator` 返回；`run_compaction` 返回 `CompactionResponse::Success { job_id: C.into() }`（调度器收到后 `succeed_job`，把集合从 `in_progress_jobs` 清掉）。在此之后、注册之前的所有时刻，查询侧从 SysDB 读到的仍是版本 7 与旧文件路径，读到的数据是完整一致的旧版本。

再补两个分支的数据变化。若第二步时 `max_compaction_size = 2`，`FetchLogOperator` 只拉回 101、102，`pulled_log_offset = 102`，第三步线索只含这两条，注册后 `log_position = 102`；103 会在下一个 tick 被拉到。若第二步拉回空（例如 `collection.log_position` 已等于日志服务末位却没有新增），`LogFetchOrchestrator` 返回 `RequireCompactionOffsetRepair`，没有任何段写入；`run_compaction` 立刻 `Ok(Require…)`；`CompactionManager::process_completions` 调用 `require_repair(C, db, witnessed_offset_in_sysdb)` 并 `succeed_job(C)`，集合被移出进行中、稍后由 `repair_log_offsets` → `RepairLogOffsetsOperator` 修正位点。

<figure class="wiki-viz" data-viz="chroma-co-sequence" data-kind="sequence-diagram" data-title="从调度器调 compact() 到 SysDB 收到 flush_compaction：七个往返"></figure>

## 关键取舍

**按阶段拆成多个编排器而非单个大状态机**。`LogFetchOrchestrator`、`ApplyLogsOrchestrator`、`RegisterOrchestrator`、`AttachedFunctionOrchestrator` 各自实现 `Orchestrator` trait，内部用 `Handler<TaskResult<…>>` 收算子回包，靠 `num_uncompleted_tasks_by_segment` 之类的计数汇总完成。好处是每阶段可以独立测试（该文件后 4000 行测试直接构造这些编排器）；代价是一次合拢的失败可能发生在四个不同的状态里，排障要跟着阶段看。

**“先目录后日志”的顺序与版本校验**。注册先 `flush_compaction` 再更新日志位点，并以 `collection_version` 做乐观并发校验；代价是并发修改集合元数据时合拢会因版本不匹配失败，进入调度器的失败计数，直到重试成功。

**结果分流用返回枚举而非错误**。`RequireCompactionOffsetRepair` 与 `RequireFunctionBackfill` 是正常返回，调度器不会把它当成失败；这让“需要另一个流程”与“任务失败”在类型层面分开；代价是 `CompactionResponse` 只有两种成功变体，消费方必须穷尽匹配。

**软上限的分区**。`max_partition_size` 分组优先于大小上限，保证同一 key 有序但允许某些分区超出上限；对一个热点 id 写入极多时，单块物化可能比配置大得多。

**并行两侧共享一份取日志**。附加函数与普通合拢各持一份物化日志克隆并行推进；`try_join!` 要么都成功要么整体失败，失败时已经写入的新文件不被 SysDB 指向，留在存储里等 GC。

## 边界与常见误解

- **误解：源码里有一个 `CompactOrchestrator` 结构体掌管一切。** `compact.rs` 中与其对应的是 `CompactionContext` 的方法 `run_compaction`、自由函数 `compact`，以及分阶段编排器类型；`CompactOrchestrator` 这个标识符在本文件不存在。
- **误解：合拢就是把旧段读出来整体重写新段。** 常规合拢通过 `CompactWriters` 打开旧段对应的 writer，apply 追加新写入，commit、flush 写出新文件，再由 `RegisterOperator` 更新 SysDB；查询侧在注册前仍按旧版本路径读，注册后一次性看到完整新路径。整段读取只会出现在重建设定或物化需要读旧记录状态时。
- **误解：`max_compaction_size` 决定合拢后的段有多大。** 它传给 `FetchLogOperator` 作为 `maximum_fetch_count`，是“一次最多拉多少条日志”的窗口；`max_partition_size` 是物化分区软上限。
- **误解：`RequireCompactionOffsetRepair` 意味着合拢失败。** 它作为 `Ok` 返回，`CompactionManager` 将其当作“标记需修复并视为该 job 结束”，不累加失败数。
- **误解：函数回填完会继续做普通合拢。** `BackfillCompleted` 分支直接 `return Ok(CompactionResponse::Success { job_id: collection_id.into() })`，注释里还有个 TODO 说是否应继续跑剩余流程。
- **误解：注册失败后日志位点已推进。** `RegisterOperator` 的 `flush_compaction` 失败时直接返回错误，`update_collection_log_offset` 不会执行。
- **误解：每次合拢都会先读旧段。** 增量合拢在物化阶段只依赖 `RecordSegmentReader` 读取被触及记录的状态来判断插入覆盖还是删除，写入侧并不把旧段作为输入；只有在重建或显式设置 `RebuildInfo` 时才会进入清空路径、读取整段日志的重建分支。
- **误解：合拢只处理普通集合，附加函数与此无关。** `run_compaction` 会在同一个 `tokio::try_join!` 中并行执行 `run_attached_function_workflow`，除非 `is_function_disabled` 为真或上下文是 `is_fn_consumer`；函数产出会作为独立集合的 `CollectionRegisterInfo` 一起注册，所以 `run_register` 允许一至两条注册信息。

## 源码落点

| 关心什么 | 去哪看 |
|---|---|
| 入口 `compact`、`CompactionContext` 构造与克隆 | `rust/worker/src/execution/orchestration/compact.rs` 的 `compact`、`CompactionContext::new`、`Clone for CompactionContext` |
| 主流程、分流与函数回填 | 同文件的 `run_compaction`、`run_backfill_attached_function_workflow`、`stale_attached_function_ids` |
| 取日志/物化/分区与异步函数边界 | `rust/worker/src/execution/orchestration/log_fetch_orchestrator.rs` 的 `materialize_log`、`LogFetchOrchestratorResponse` |
| 物化算子与分区键 | `rust/worker/src/execution/operators/materialize_logs.rs`、`partition_log.rs` 的 `PartitionOperator` |
| apply/commit/flush 的回调状态 | `rust/worker/src/execution/orchestration/apply_logs_orchestrator.rs` 的 `initial_tasks`、`finish_materialized_output` |
| 刷段算子 | `rust/worker/src/execution/operators/flush_segment_writer.rs` 的 `FlushSegmentWriterOperator` |
| 注册顺序与版本校验 | `rust/worker/src/execution/operators/register.rs` 的 `RegisterOperator`、`rust/worker/src/execution/orchestration/register_orchestrator.rs` 的 `initial_tasks` |
| 规模旋钮默认值 | `rust/worker/src/compactor/config.rs` 的 `CompactorConfig` |

## 参考

- [Chroma 源码仓库：execution/orchestration](https://github.com/chroma-core/chroma/tree/main/rust/worker/src/execution/orchestration)
- [Chroma 源码仓库：execution/operators](https://github.com/chroma-core/chroma/tree/main/rust/worker/src/execution/operators)
- [Chroma 源码仓库：compactor 配置](https://github.com/chroma-core/chroma/blob/main/rust/worker/src/compactor/config.rs)

## 与主核 / AI 的关系

对写路径而言，这一页把“日志是被如何变成可查询索引状态”的每一步摊开：物化读旧状态并算净效果，三个段 writer 并行追写、各自 commit 与 flush，注册先目录后日志位点并带版本校验。对向量检索系统，关键含义有两条：其一，增量写入与后台合拢通过“查询读 SysDB 版本、合拢写新文件后注册切换”解耦，合拢期间不阻塞读；其二，全量重建（如 schema 或路径迁移，见 `SchemaMismatch` 的提示）是唯一清空段文件路径从零写的路径，代价是读整段日志并承担一轮完整注册。与调度器的交界只有两个类型：`CompactionJob` 进、`CompactionResponse` 出。
