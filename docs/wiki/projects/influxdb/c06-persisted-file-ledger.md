---
project: influxdb
feature: persisted-file-ledger
title: 对象存储路径编码、快照清单与保留期回收
page_type: feature
schema_version: 1
refs:
  - path: influxdb3_write/src/paths.rs
    symbols: [ParquetFilePath, SnapshotInfoFilePath, SnapshotCheckpointPath, object_store_file_stem, PARQUET_FILE_EXTENSION]
  - path: influxdb3_write/src/write_buffer/persisted_files.rs
    symbols: [PersistedFiles, sort_by_min_time_desc, ObjectDeleter]
  - path: influxdb3_write/src/write_buffer/checkpoint.rs
    symbols: [build_file_index, add_snapshot_files, group_snapshots_by_month, process_removed_files]
  - path: influxdb3_write/src/retention_period_handler.rs
    symbols: [RetentionPeriodHandler, enforce_retention_for_table]
---
## 一句话职责

给每个 Parquet 文件与每份清单编出一个**可反解**的对象存储路径，把已落盘的文件记成内存索引与按月 checkpoint，并按保留期把过期文件真的从桶里删掉——InfluxDB 3 的「文件系统」就是这套命名规则加三张索引。

## 机制是什么

`paths.rs` 里所有路径类型都是 `ObjPath` 的单字段 newtype，各自带一个 `new` 与一个 `from_path`/`parse_*`，构成 **编码-解码严格对称** 的一组规则。

**Parquet 文件路径。** `ParquetFilePath::new_with_chunk_ordinal` 生成的路径形如 `{host_prefix}/dbs/{db_id}/{table_id}/{YYYY-MM-DD}/{HH-MM}/{wal_seq:010}{ordinal_suffix}.parquet`。时间部分来自把 `chunk_time`（纳秒）转成 UTC 时刻后格式化成 `%Y-%m-%d/%H-%M`——**两级目录**，日期一级、小时分钟一级，键为 10 位左补零的 WAL 序号。`ordinal_suffix` 在 `chunk_ordinal == 0` 时为空串，否则 `-{n}`，注释解释了理由：「Ordinal 0 produces the historical filename exactly, so single-chunk persists (the overwhelmingly common case) and all files written before this change are unaffected.」

**快照清单路径。** `SnapshotInfoFilePath` 是 `{host_prefix}/snapshots/{inverted_seq:020}.info.json`，其中 `inverted_seq` 由 `object_store_file_stem(n) = u64::MAX - n` 算出，即**序号取反**。取反的效果是：对象存储按字典序列举时，最新序号排最前。`parse_sequence_number` 反向做一次 `u64::MAX - inverted` 还原，注释直接写「Undo the object_store_file_stem inversion」。同一个函数被 checkpoint 路径复用，于是「列举最新」在三个路径类型里是同一个技巧。

**Checkpoint 路径。** `SnapshotCheckpointPath` 是 `{host_prefix}/snapshot-checkpoints/{YYYY-MM}/{inverted_seq:020}.checkpoint.json`，注释说明按月分目录的目的：「Checkpoints are organized by month to enable efficient loading of only the latest checkpoint per month during server startup.」文件名里嵌 `last_snapshot_sequence_number`，注释说这让「按序号过滤」不需要读内容——**文件名即索引**的第二个例子。

三个路径类型都配了 `LazyLock<Regex>` 做反解校验，例如快照清单的 `^.*/snapshots/(\d{20})\.info\.json$`、checkpoint 的 `^.*/snapshot-checkpoints/(\d{4}-\d{2})/(\d{20})\.checkpoint\.json$`。正则不是用来「宽松匹配」，而是用来**拒绝不认识的路径**：`from_path` 匹配失败就返回 `PathError::InvalidFormat { expected, actual }`。

**内存索引 `PersistedFiles`。** 结构是 `inner: RwLock<Inner>` 加一个可选的 `table_index_cache`，`Inner` 里的类型别名说明了形状：`DatabaseToTables = HashMap<DbId, TableToFiles>`、`TableToFiles = HashMap<TableId, Vec<ParquetFile>>`。同一文件列表还有一个排序约定：`sort_by_min_time_desc` 的注释写「Put parquet files in the descending min_time order the query path expects」——**降序**，因为查询通常最新数据命中率最高，先扫最近的文件能让剪枝更快收敛。

`PersistedFiles` 同时实现 `ObjectDeleter`。`delete_database` 做两件事：在内存里 `inner.deleted_data.insert(db_id, DeletedTables::All)`，然后（若配了 `table_index_cache`）`purge_db(&db_id)` 去对象存储真删。它的注释是全文件最有信息量的一段：「in theory we could just leave actual purging of tables to individual `delete_table` calls, but that would potentially removing data for tables that are already removed from the catalog and PersistedFiles but not yet removed from the object store」——**按库显式清是唯一能覆盖「三处状态不同步」的手段**。`DeletedTables` 有 `All` 与 `List(HashSet<TableId>)` 两档，对应「整库删」与「逐表删」。

**Checkpoint 的三件工具。** `checkpoint.rs` 的模块注释定了它的职责：「Checkpoints aggregate multiple snapshots into a single file per month, reducing the number of files to load during server startup.」`FileIndex` 是 `HashMap<ParquetFileId, (DbId, TableId)>`，`build_file_index` 从 `SerdeVecMap<DbId, DatabaseTables>` 建它，目的是「Used for efficient file lookup during checkpoint updates」；`add_snapshot_files` 把新快照的文件并进 checkpoint 并更新统计；`process_removed_files` 处理删除；`group_snapshots_by_month` 按 `year_month_from_timestamp_ms(timestamp_ms)` 分组。`year_month_from_timestamp_ms` 里有一句注释解释它为什么能放心用 UTC：「UTC does not observe seasonal time changes and so should always return a single, unambiguous time」。

**保留期回收 `RetentionPeriodHandler`。** 它持 `table_index_cache`、`catalog`、`time_provider`、`check_interval`、`node_id`，`background_task` 是标准的 `tokio::select!` 循环：`time_provider.sleep_until(next_check_time)` 到点就 `check_and_enforce_retention()`，`shutdown_token.wait_for_shutdown()` 到来就退出。`check_and_enforce_retention` 从 `catalog.get_retention_period_cutoff_map()` 拿 `(db_id, table_id) → cutoff_time` 的映射，空则直接返回（注释「No retention policies configured」），否则逐表调 `enforce_retention_for_table(db_id, table_id, cutoff_time.timestamp_nanos())`。后者只有一步：`table_index_cache.purge_expired(node_id, db_id, table_id, cutoff_time_ns)`，成功打 info、失败打 error，**不重试也不抛出**——保留期清理是尽力而为的后台任务。

## 怎么实现的

从「写文件」到「删文件」的完整链路：

1. `persist_parquet_file` 用 `ParquetFilePath` 算出路径并 `put_adaptive`；
2. 落盘成功后 `persisted_files.add_persisted_file(&db, &table, &parquet_file)` 进内存索引（在缓冲写锁内，见上一页）；
3. 同一快照的所有文件汇总成 `PersistedSnapshot`，`persister.persist_snapshot` 写到 `SnapshotInfoFilePath`；
4. `persist_snapshot` 内部做两件额外的事，doc comment 写明：「1. Update the cached checkpoint incrementally (if checkpointing enabled) 2. Persist the checkpoint if the checkpoint interval has elapsed」——**内存 checkpoint 增量更新 + 按间隔落盘**；
5. 启动时 `Persister::load_snapshots` 只加载最近 `N_SNAPSHOTS_TO_LOAD_ON_START = 1_000` 个清单，再用 `list_latest_checkpoints_per_month` + `load_checkpoints` 把每月的 checkpoint 读进来，用 `build_and_persist_checkpoints_from_snapshots` 补齐缺失的 checkpoint；
6. 删除走两套：软删时 `catalog.soft_delete_database/table` 在目录里记账，`DeleteManager` 到点调 `ObjectDeleter`；过期回收时 `RetentionPeriodHandler` 按 cutoff 调 `purge_expired`。

第 3 步有一处防御值得单独说：`persist_snapshot` 里定义了 `LARGE_SNAPSHOT_MANIFEST_BYTES = 1024 * 1024 * 1024`（1 GiB），超过就打 warn 并输出分解——`db_table_and_file_count`、`removed_db_table_and_file_count`、`parquet_size_bytes`、`row_count`、`distinct_chunk_time_count`、`largest_table_by_file_count`。注释说「The breakdown is only computed above the threshold to keep the common path cheap」，**只在异常路径上付代价**。同时清单写入用 `put_adaptive` 而不是 `put`，注释给出理由：「with very large numbers of files they can exceed the object store's single-PUT limit (e.g. Azure's 5 GiB cap), which fails the snapshot and stalls the WAL」。

第 5 步的 `N_SNAPSHOTS_TO_LOAD_ON_START` 在 `write_buffer/mod.rs` 里定义为 `NonZeroU64::new(1_000).unwrap()`。限制加载数量的作用是把启动时间与「历史快照总数」解耦——checkpoint 正是为此存在，两者配合成「少量清单 + 每月一个 checkpoint」。

第 6 步的删除有一个容易忽略的语义：`DeleteManager` 的 `Task` 队列里，同一个对象会被 push 两次——`hard_delete_time` 时 `NotifyDeleteDatabase`（通知 `ObjectDeleter`），`hard_delete_time + delete_grace_period` 时 `DeleteDatabase`（从目录真删）。注释写「The grace period after the hard delete time that the object will be removed permanently from the catalog」——**通知与摘除之间隔一个宽限期**，给仍在读的查询留余量。

## 关键取舍

**源码事实：** `ParquetFilePath` 的 `{host_prefix}/dbs/{db_id}/{table_id}/{YYYY-MM-DD}/{HH-MM}/{wal_seq:010}{ordinal}.parquet` 与 `new_with_chunk_ordinal` 的「Ordinal 0 produces the historical filename exactly」；`object_store_file_stem(n) = u64::MAX - n` 与 `parse_sequence_number` 的「Undo the object_store_file_stem inversion」；`SnapshotCheckpointPath` 的注释「efficient loading of only the latest checkpoint per month」与「enabling efficient filtering by sequence during startup without loading checkpoint content」；三处 `LazyLock<Regex>` 的严格反解；`sort_by_min_time_desc` 的「the descending min_time order the query path expects」；`delete_database` 里 NOTE(wayne) 那段关于「三处状态不同步」的推理；`checkpoint.rs` 的「reducing the number of files to load during server startup」；`year_month_from_timestamp_ms` 的「UTC does not observe seasonal time changes」；`persist_snapshot` 的 `LARGE_SNAPSHOT_MANIFEST_BYTES` 与「Azure's 5 GiB cap」；`N_SNAPSHOTS_TO_LOAD_ON_START = 1_000`；`DeleteManagerArgs.delete_grace_period` 的语义；`enforce_retention_for_table` 的不重试。

**架构推论：**

- **路径取反是一个纯粹的「列举友好」设计**：对象存储没有「按 key 倒序取前 N」的能力，把序号取反后，一次前缀列举的前 N 项就是最新的 N 项。代价是所有人读文件名都要记得反转一次，所以 `parse_sequence_number` 必须与 `object_store_file_stem` 成对存在。
- **三级分目录（库/表/日期/小时）让「按表按时间范围」的清理变成前缀删除**，而不用先读清单。代价是「文件属于哪个时间窗」这个信息在路径里被编码了两次（目录 + 文件名序号）。
- **清单 + checkpoint 是两级索引**：清单记录增量（新增与删除），checkpoint 记录每月的最新全量。启动只需「少量清单 + 每月一个 checkpoint」，把启动时间与历史长度解耦。
- **宽限期是删除的唯一缓冲**，没有宽限期就会「通知即摘除」，正在做的查询可能刚拿到文件名就发现它已被删。

**而有一处主核明显更强：** 主核 `engine/db/src/storage/freelist.c` 与 `pager.c` 的空间管理是**强一致、可回收、可复用**的：删除一个 heap 区就把页退回 freelist，后续插入能立刻复用；`db_ckpt.c` 的检查点与 WAL 水位绑定，保证「回滚到某点」与「空间回收」不会互相踩踏。InfluxDB 3 的删除是**两级异步**：软删只记目录状态，硬删要等 `delete_grace_period`，物理删除还要等 `TableIndexCache::purge_*` 真的跑完；中间任何时刻对象存储里都有「已不可见但还占空间」的文件。好处是删除永远不会阻塞写入、也不会有「删到一半崩溃」的半个对象；坏处是存储成本回收的延迟不可预测——在保留期很短的场景里，峰值用量可以远高于稳态。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `influxdb3_write/src/paths.rs` | `ParquetFilePath` | `dbs/{db}/{table}/{日期}/{时分}/{序号}.parquet` 的编解码 |
| `influxdb3_write/src/paths.rs` | `SnapshotInfoFilePath` | `snapshots/{取反序号}.info.json`，取反让最新排最前 |
| `influxdb3_write/src/paths.rs` | `SnapshotCheckpointPath` | `snapshot-checkpoints/{年月}/{取反序号}.checkpoint.json` |
| `influxdb3_write/src/paths.rs` | `object_store_file_stem` | `u64::MAX - n` 的反转函数，三处路径共用 |
| `influxdb3_write/src/paths.rs` | `PARQUET_FILE_EXTENSION` | `parquet` 扩展名常量 |
| `influxdb3_write/src/write_buffer/persisted_files.rs` | `PersistedFiles` | 库→表→文件的二级内存索引 |
| `influxdb3_write/src/write_buffer/persisted_files.rs` | `sort_by_min_time_desc` | 查询路径期望的降序约定 |
| `influxdb3_write/src/write_buffer/persisted_files.rs` | `ObjectDeleter` | 库级/表级删除的回调接口 |
| `influxdb3_write/src/write_buffer/checkpoint.rs` | `build_file_index` | 文件 id 到 (库, 表) 的反查表 |
| `influxdb3_write/src/write_buffer/checkpoint.rs` | `add_snapshot_files` | 增量把新快照文件并入 checkpoint |
| `influxdb3_write/src/write_buffer/checkpoint.rs` | `group_snapshots_by_month` | 按年月分组，决定 checkpoint 落在哪个目录 |
| `influxdb3_write/src/write_buffer/checkpoint.rs` | `process_removed_files` | 从 checkpoint 里摘掉已删文件 |
| `influxdb3_write/src/retention_period_handler.rs` | `RetentionPeriodHandler` | 保留期后台任务与截止时间映射 |
| `influxdb3_write/src/retention_period_handler.rs` | `enforce_retention_for_table` | 单表按 cutoff 调 `purge_expired` |

## 参考

- [InfluxDB 3 Core 源码仓库](https://github.com/influxdata/influxdb)
- [InfluxDB 3 Core 的数据保留策略文档](https://docs.influxdata.com/influxdb3/core/admin/manage-data/)
- [Amazon S3 的 ListObjectsV2 排序行为文档](https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListObjectsV2.html)
- [object_store 的 path 模块文档](https://docs.rs/object_store/latest/object_store/path/index.html)
- [InfluxDB 3 Core 的磁盘与对象存储布局说明](https://docs.influxdata.com/influxdb3/core/reference/internals/)

## 与主核 / AI 的关系

主核 `engine/db/` 的地址空间是**页号**，InfluxDB 3 的地址空间是**字符串路径**。这个差别决定了两者在删除、回收与启动三件事上的实现深度。

**其一，地址由谁分配。** 主核的页号由 `freelist.c` 分配并可复用，一个页释放后下次插入还能拿到同号；InfluxDB 3 的路径由内容决定（库、表、时间、WAL 序号），**天然不重复也不可复用**。好处是不需要分配器，坏处是无法「覆盖写同一位置」——要改内容只能写新路径。

**其二，删除的语义。** 主核删元组是标版本 + 后续整理回收，删表是退回整棵 B 树的页；InfluxDB 3 删库删表是「目录软删 → 宽限期 → 目录真删 + 按前缀物理删」。前者同步，后者异步。异步的代价是存储成本延迟回收，收益是删除不阻塞写入、也不会有半删状态。

**其三，启动的成本模型。** 主核启动要打开数据文件、校验页头、从 WAL 回放；InfluxDB 3 启动要列举并读取最近 N 个清单与每月一个 checkpoint。前者与数据量成正比，后者与历史长度弱相关——这正是 checkpoint 按月分目录的设计目的。

**其四，枚举的代价。** 对象存储只能按 key 字典序列举，所以 InfluxDB 3 必须把序号取反才能「取最新 N 个」；主核遍历页不需要任何排序技巧。这是「把数据库建在对象存储上」必须付的一笔税，且这笔税渗进了命名规则。

对 agent 工程的启示：**一，让路径承载语义**，「库/表/日期」三级分目录让「按表按时间清理」变成前缀操作，省掉一次索引查询。**二，命名规则必须有成对的解析函数**，`object_store_file_stem` 与 `parse_sequence_number` 只要有一处不同步，就会读不出自己的文件。**三，把「列举友好」当成第一类设计目标**，取反序号这种小技巧在对象存储上是硬需求而不是风格偏好。**四，异常路径的统计要按需计算**，1 GiB 阈值那段的「breakdown only computed above the threshold」是性能与可观测性的正确取舍。**五，删除要留宽限期**，`delete_grace_period` 是「已不可见」与「已不存在」之间的唯一缓冲。
