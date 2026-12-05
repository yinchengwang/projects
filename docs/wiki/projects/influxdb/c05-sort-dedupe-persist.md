---
project: influxdb
feature: sort-dedupe-persist
title: 缓冲落盘：排序去重与 buffer 到 Parquet 的单锁交接
page_type: feature
schema_version: 1
refs:
  - path: influxdb3_write/src/write_buffer/queryable_buffer.rs
    symbols: [QueryableBuffer, sort_dedupe_persist, SortDedupePersistSummary, notify_and_snapshot, get_table_chunks_and_parquet_files]
  - path: core/iox_query/src/frontend/reorg.rs
    symbols: [ReorgPlanner, compact_plan]
  - path: influxdb3_write/src/persister.rs
    symbols: [persist_parquet_file, TrackedMemoryArrowWriter, ROW_GROUP_WRITE_SIZE]
---
## 一句话职责

把一个快照窗口内的内存 chunk 变成对象存储上的一个 Parquet 文件，并在同一把锁里完成「新文件可查」与「旧缓冲可丢」的交接——InfluxDB 3 里「落盘」这件事的全部实现就是这一个函数加一次换手。

## 机制是什么

`sort_dedupe_persist` 是 `queryable_buffer.rs` 里唯一的落盘函数，它的第一行注释就说明了复用了什么：「Dedupe and sort using the COMPACT query built into iox_query」。也就是说 InfluxDB 3 没有自己写一个「合并排序去重器」，而是把内存 chunk 包装成一个 `QueryChunk`，交给 DataFusion 的 `ReorgPlanner::compact_plan` 生成一个**逻辑计划**，再走 `ctx.create_physical_plan` 与 `collect` 拿到已排序去重的批次流。

包装的具体做法是构造一个 `BufferChunk`：`batches: vec![persist_job.batch]`、`schema`、以及一把统计信息 `create_chunk_statistics(Some(row_count), &persist_job.schema, Some(persist_job.timestamp_min_max), &NoColumnRanges)`。注意 `partition_id` 用的是 `PartitionHashId::new(data_types::TableId::new(0), &PartitionKey::from(format!("{}", persist_job.chunk_time)))`——**表 id 填 0**，因为这一步只关心 chunk 内部排序，分组信息不重要；而 `chunk_order` 填 1、`sort_key` 来自表的定义（`table_def.sort_key`）。

`compact_plan` 的入参是 `(table_id, table_name, schema, chunks, sort_key)`，返回的 logical plan 语义是「按 sort_key 排序、对同主键保留最新」。这条语义正是 InfluxDB 的「同一时间戳的同一行键后写覆盖」——它由计划实现而不是由手写循环实现，好处是排序与去重共用一次比较器、一次内存分配，坏处是错误信息里多了一层 DataFusion 的包装（代码里 `context("failed to produce a logical plan to deduplicate and sort chunked data from the buffer")` 与 `context("failed to produce a physical plan ...")` 就是为此加的）。

落盘由 `Persister::persist_parquet_file(path, record_batch_stream)` 完成。它先 `serialize_to_parquet(record_batch)` 得到 `ParquetBytes { bytes, meta_data }`，然后 `put_adaptive` 到对象存储（`put_adaptive` 会在载荷超过单次 PUT 上限时切 multipart），最后把 `ParquetFileDataToCache::new(path, now, bytes, put_result)` 也一起返回——**同一份字节既落盘又能进缓存，不需要读回来**。注释里还写了一句负载画像：「Sizes vary wildly: tens to hundreds of MB under clustered workloads, 1-row "pebble" files under late-arriving workloads.」这解释了为什么字节量不能假设。

序列化器 `TrackedMemoryArrowWriter` 是一个薄包装：内层 `ArrowWriter<W>`，外层持有一个 DataFusion 的 `MemoryReservation`。构造时设 `WriterProperties` 为 `Compression::ZSTD(Default::default())` 且 `set_max_row_group_size(ROW_GROUP_WRITE_SIZE)`，其中 `ROW_GROUP_WRITE_SIZE = 100_000`。每写一个 batch，它调 `self.inner.write(&batch)` 后用 `self.inner.in_progress_size()` 拿到当前未刷出的字节量，再 `self.reservation.try_resize(in_progress_size)` 把这部分内存记到 DataFusion 的 `MemoryPool` 账上。**这就是「写 Parquet 的内存占用可被查询引擎看见」的实现方式**：写侧与查询侧共用一个内存池，OOM 判定统一。

`serialize_to_parquet` 结尾有一道硬校验：`if writer_meta.file_metadata().num_rows() == 0 { return Err(PersisterError::NoRows) }`。空文件不写，因为「一个零行 Parquet 文件」在读取时是纯粹的负担，而快照清单里多一条无意义记录还会让 compactor 的序列推进变成空转。

## 怎么实现的

完整流程在 `QueryableBuffer::buffer_wal_contents_and_persist_snapshotted_data` 里，分五段：

**第一段，写缓存与写缓冲。** 先 `write_wal_contents_to_caches(&write)`，把同一份 `WalContents` 交给 last cache 与 distinct cache 的提供者；然后在缓冲写锁内 `buffer.buffer_write_ops(&write.ops)`。注释强调顺序：「need to buffer first before snapshotting」——快照会把 chunk 从活跃结构移走，新数据必须先落地。

**第二段，挑出可落盘的 chunk。** 遍历 `buffer.db_to_table.iter_mut()`，对每个库先查 `catalog.database_deletion_status(*database_id)`，非 `None` 就跳过（注释「Skip buffering deleted databases.」）；对每张表查 `catalog.table_deletion_status(...)`，同样跳过。**软删的库与表在快照时直接跳过而不是报错**，这让删除操作的清理可以异步完成。然后对每张表调 `table_buffer.snapshot(table_def, snapshot_details.end_time_marker)`，拿到 `Vec<SnapshotChunk>`，逐 chunk 构造 `PersistJob`：路径由 `ParquetFilePath::new_with_chunk_ordinal(prefix, db_id, table_id, chunk_time, last_wal_sequence_number, chunk_ordinal)` 生成。

这里的注释值得整段读：「A chunk_time can yield multiple buffer chunks when a string/tag column crossed the Arrow varchar limit and the chunk split. Each chunk needs a distinct path: with a shared path the persist jobs race, the last PUT wins the object, and every job's size is recorded — stale records that fail reads with "Corrupt footer".」**共享路径会造成「最后一个 PUT 覆盖其他文件、但清单记了每个任务的大小」**，这个 bug 的观测现象是读文件时报 footer 损坏。

**第三段，并发跑作业。** 用 `Semaphore` 限 `parquet_snapshot_concurrency_limit`，每个作业先 `acquire_owned` 再 spawn 到 `JoinSet`，日志打 `total_spawned` / `available_permits` / `concurrency_limit`。

**第四段，单锁交接。** 每个任务在 `sort_dedupe_persist` 成功后构造 `ParquetFile { id, path, size_bytes, row_count, chunk_time, min_time, max_time }`，然后在**同一把缓冲写锁**里做两件事：先 `persisted_files.add_persisted_file(...)`，再 `table.remove_snapshotting_chunk(chunk_time, chunk_ordinal)`。代码注释：「Hand this chunk over from the buffer to its parquet file under one lock, so it is queryable from one of the two at every instant.」以及「a table-wide clear here would evict them before their own parquet files exist and make whole chunk_times briefly vanish from query results」。

**第五段，写快照清单。** `set.join_all().await` 之后**无论有没有文件都要写清单**。这段注释是全文件最长的一段，理由有两条：一是 `SnapshotTracker` 在计划期就已经把序号「花掉」并耐久写进了 WAL 文件，消费者按精确键推进（「the compactor point-GETs `marker + 1` and treats `NotFound` as "caught up"」），少写一个清单就会留下永久空洞、把 compactor 卡住；二是空快照是合法的——连续强制快照可能在下一个跑之前就把查询缓冲抽干。清单写入还带一个 `loop { match persister.persist_snapshot(...) }`，失败则 `sleep(Duration::from_secs(1))` 重试。

查询侧的对称函数是 `get_table_chunks_and_parquet_files`，它的注释说明了为什么必须一次读两个：「A persist job swaps the two under a single buffer write guard. Reading them separately can return the snapshotted rows twice.」**分开读会重复返回**——这正是「同一份数据在交接瞬间同时被缓冲与文件覆盖」的结果。

## 关键取舍

**源码事实：** `sort_dedupe_persist` 的「Dedupe and sort using the COMPACT query built into iox_query」；`BufferChunk` 构造时 `TableId::new(0)` 与 `chunk_order: ChunkOrder::new(1)`；`create_chunk_statistics` 用 `NoColumnRanges`；`persist_parquet_file` 的「tens to hundreds of MB under clustered workloads, 1-row "pebble" files under late-arriving workloads」；`TrackedMemoryArrowWriter` 的 `Compression::ZSTD` 与 `ROW_GROUP_WRITE_SIZE = 100_000`；`serialize_to_parquet` 的 `PersisterError::NoRows`；`buffer_wal_contents_and_persist_snapshotted_data` 的「Skip buffering deleted databases.」与两次 deletion status 检查；`new_with_chunk_ordinal` 的「with a shared path the persist jobs race, the last PUT wins the object」；单锁交接的「queryable from one of the two at every instant」与「a table-wide clear here would evict them」；「Always persist the snapshot manifest, even when it is empty」那段关于 `marker + 1` 与 `NotFound` 的推理；`get_table_chunks_and_parquet_files` 的「Reading them separately can return the snapshotted rows twice」。

**架构推论：**

- **借用查询引擎做排序去重**省掉了一整套合并逻辑，代价是落盘路径依赖 DataFusion 的计划与内存池；反过来说，ZSTD 压缩与 row group 大小也随之统一，不会出现「查询侧和写侧配置不一致」。
- **单锁交接是可见性的唯一保证**：任何「先加文件、后删缓冲」或反之的分步实现，都会在两步之间产生重复或缺失。
- **空清单必须写**是「序号在计划期就花掉」这个设计的必然补偿。如果序号改成「落盘成功后才分配」，就不需要这条规则，但那样 WAL 文件里就没有一个可对外承诺的进度标记。
- **内存记账挂在 writer 上**，让「写 Parquet 的峰值内存」进入和查询同一个池，OOM 保护不需要两套阈值。

**而有一处主核明显更强：** 主核 `engine/db/src/storage/heap_compact.c` 的整理是**可中断、可分批、可原地复用页**的：它按页扫描、把存活元组搬到新页、把空页退回 `freelist.c`，中途崩溃后靠 WAL 与页头状态继续。InfluxDB 3 的落盘是**整窗一次性写新文件 + 删旧缓冲**：没有「半个文件」这种状态，也没有原地复用。这个取舍带来两个直接后果：一是写放大极小（一个时间窗一个文件，写一次），二是无法在文件级别做增量整理——想在时间窗内部再压缩只能整窗重写。主核的页级整理可以只处理 5% 的脏区，InfluxDB 3 的最小整理粒度是「一整个 gen1 窗」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `influxdb3_write/src/write_buffer/queryable_buffer.rs` | `QueryableBuffer` | 缓冲 + 已落盘文件 + 缓存提供者的组合根 |
| `influxdb3_write/src/write_buffer/queryable_buffer.rs` | `sort_dedupe_persist` | 单 chunk 的排序去重与写 Parquet 作业 |
| `influxdb3_write/src/write_buffer/queryable_buffer.rs` | `SortDedupePersistSummary` | 作业结果摘要（字节数、行数、元数据） |
| `influxdb3_write/src/write_buffer/queryable_buffer.rs` | `notify_and_snapshot` | WAL 通知者的快照分支，触发全部落盘作业 |
| `influxdb3_write/src/write_buffer/queryable_buffer.rs` | `get_table_chunks_and_parquet_files` | 单锁读出缓冲与文件，避免重复返回 |
| `core/iox_query/src/frontend/reorg.rs` | `ReorgPlanner` | 生成 compact 逻辑计划的规划器 |
| `core/iox_query/src/frontend/reorg.rs` | `compact_plan` | 排序 + 按主键去重的计划构造函数 |
| `influxdb3_write/src/persister.rs` | `persist_parquet_file` | 序列化并一次 PUT，同时产出可进缓存的字节 |
| `influxdb3_write/src/persister.rs` | `TrackedMemoryArrowWriter` | 把 writer 的未刷出内存记进 DataFusion 内存池 |
| `influxdb3_write/src/persister.rs` | `ROW_GROUP_WRITE_SIZE` | row group 大小 100_000，与 ZSTD 压缩一起固定 |

## 参考

- [InfluxDB 3 Core 源码仓库](https://github.com/influxdata/influxdb)
- [Apache DataFusion 项目主页](https://datafusion.apache.org/)
- [Apache Parquet 的 row group 与编码文档](https://parquet.apache.org/docs/file-format/data-pages/row-groups/)
- [Zstandard 压缩算法官网](https://facebook.github.io/zstd/)
- [InfluxDB 3 Core 的存储与查询内部原理](https://docs.influxdata.com/influxdb3/core/reference/internals/)

## 与主核 / AI 的关系

主核 `engine/db/` 的 compaction 是**页级、增量、可续跑**的，InfluxDB 3 的 compaction 是**窗级、整块、一次成型**的——两者处理的是同一个问题（把分散的写合并成适合读的布局），但强制程度完全不同。

**其一，谁触发。** 主核由空间阈值与检查点水位触发，`engine/db/src/storage/freelist.c` 的压力是主信号；InfluxDB 3 由 WAL 的 `end_time_marker` 触发——**数据的时间决定了它什么时候被封口**，与空间无关。所以在 InfluxDB 3 里，落在旧时间窗的迟到数据会立刻被推到下一个快照窗口，而主核里它只会多占几个页。

**其二，能不能只整理一部分。** 主核可以在一个页里搬两个元组，InfluxDB 3 的最小单位是「一整个 gen1 窗」。这直接决定了写放大：主核的整理量与脏区成正比，InfluxDB 3 的整理量与窗大小成正比。

**其三，排序的副产品。** InfluxDB 3 借 `compact_plan` 同时得到「排序」与「去重」，而排序是 Parquet 高效读的前提（min/max 统计、谓词下推）；主核的页内整理不保证物理有序，需要靠索引。可以说 InfluxDB 3 把「索引」省掉，换成「每次落盘都排一次序」。

**其四，内存记账的归属。** `TrackedMemoryArrowWriter` 把写侧内存记进 DataFusion 的内存池，于是「写太多导致 OOM」与「查太多导致 OOM」共用一套预算；主核的 buffer pool 是固定页数的，写侧内存（排序缓冲）独立计账，两套阈值需要人工协调。

对 agent 工程的启示：**一，把「交接」做成一次原子换手**，先加新表示再删旧表示，且在同一把锁内完成——这是所有「双份表示共存」场景的通用范式。**二，序号一旦对外承诺就必须补齐**，「计划期花掉序号 → 落盘后写清单」这个顺序决定了「空清单也要写」的规则，规则不是保守而是必要的。**三，复用已有引擎能力时要把错误上下文补上**，两次 `context(...)` 让 DataFusion 的错误能定位到「逻辑计划」还是「物理计划」。**四，让写侧内存进同一个池**，是让 OOM 保护真正生效的前提。**五，把「不写空文件」当成硬规则**，`PersisterError::NoRows` 一行代码避免了下游一堆「零行文件」的特判。
