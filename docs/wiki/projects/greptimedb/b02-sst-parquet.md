---
project: greptimedb
feature: sst-parquet
title: SST 与 Parquet 编码
page_type: feature
schema_version: 1
refs:
  - path: src/mito2/src/sst/parquet.rs
    symbols: [WriteOptions, SstInfo, DEFAULT_ROW_GROUP_SIZE]
  - path: src/mito2/src/sst/parquet/writer.rs
    symbols: [ParquetWriter]
  - path: src/mito2/src/sst/file.rs
    symbols: [FileMeta, Level, IndexType]
  - path: src/mito2/src/flush.rs
    symbols: [WriteBufferManager, FlushReason]
  - path: src/mito2/src/sst.rs
    symbols: [FormatType, DEFAULT_WRITE_BUFFER_SIZE]
---
## 一句话职责

SST 层负责把 memtable 里已经在内存中按主键聚合过的行，编码成一个**不可变的、列式的、带索引与统计的 Parquet 文件**，并把它登记进 region 的文件版本里；`WriteBufferManager` 则决定「什么时候必须做这件事」。它不管压缩策略（那是 `compaction/`）、不管查询语义（那是 `read/` 与 `query/`），也不管文件什么时候被物理删除（那是 `file_purger` 与 `gc`）。

## 机制是什么

**`FormatType` 是一个三选一的物理格式开关。** `PrimaryKey`（默认，带主键编码的 Parquet）、`Flat`（扁平 Parquet）、`Narthex`（Narthex samples + 可选 series 索引）。三种格式共享同一份 `WriteOptions` 与 `SstInfo`，差异在 schema 的组织方式上——`sst.rs` 里成组提供 `to_sst_arrow_schema` / `to_flat_sst_arrow_schema` / `flat_sst_arrow_schema_column_num`，说明扁平格式是「列数可数的」而主键编码格式不是。

**`WriteOptions` 是六个可调项的直白集合。** `write_buffer_size: ReadableSize`（异步 writer 的缓冲）、`row_group_size: usize`、`max_file_size: Option<usize>`（注释明确「这不是硬上限，因为只能在 ArrowWrite 写底层 writer 时观察文件大小」）、`float_field_encoding: FloatFieldEncoding`、`encode_parallelism: usize`（注释：「编码一个 row group 各列的阻塞任务上限，小于 2 就在写任务上编码」）、`encode_runtime: EncodeRuntime`。默认值来自 `DEFAULT_WRITE_BUFFER_SIZE`（`ReadableSize::mb(8)`，注释说明「必须大于 S3 最小分片 5MB」）与 `DEFAULT_ROW_GROUP_SIZE = 100 * 1024`（注释强调它与 `DEFAULT_READ_BATCH_SIZE` **刻意解耦**，这样调运行期扫描批大小不会改变已写 SST 的 row group 布局）。

**`SstInfo` 是写完之后的回执。** 它带 `file_id`、`time_range`、`file_size`、`max_row_group_uncompressed_size`、`max_row_group_decoded_size`、`num_rows`、`num_row_groups`、`file_metadata: Option<Arc<ParquetMetaData>>`、`index_metadata: IndexOutput`、`num_series`、`format: FileFormat`。两个 size 字段并存的原因写在 `FileMeta` 的注释里：字典编码会隐藏字符串的真实解码尺寸，所以需要 `max_row_group_decoded_size` 作为补充。

**`FileMeta` 是文件在 manifest 里的身份。** 关键字段：`region_id`（注释提醒「创建该文件的 region id 可能不是当前 region 的 id」）、`file_id`（注释：「与普通文件名不同，`FileId` 忽略扩展名」）、`time_range`、`level: Level`（带自定义 `deserialize_level`）、`file_size`、`max_row_group_uncompressed_size`、`max_row_group_decoded_size`、`available_indexes: IndexTypes`、`indexes: Vec<ColumnIndexMetadata>`、`index_file_size`、`index_version`（用于生成 `{file_id}.{index_version}.puffin` 文件名，默认 0 映射到 `{file_id}.puffin`）、`num_rows`。`available_indexes` 与 `indexes` 并存是**兼容层**：注释说明旧的 `FileMeta` 只有 `available_indexes`，无法从中推出列级索引信息，所以 `indexes` 反序列化时默认空列表。

**`IndexType` 有 7 个变体**：`InvertedIndex`、`FulltextIndex`、`BloomFilterIndex`、`VectorIndex`（注释：「保留给已移除的实验性向量索引所写的 manifest」）、`HllIndex`（HyperLogLog 去重计数）、`KllIndex`（KLL 分位估计）、`MgIndex`（Misra–Gries 频次估计）。后三个是**流式估算器**而不是查找索引，它们与倒排索引共用同一个 `IndexType` 枚举与同一个 Puffin 容器。

**`WriteBufferManager` 是四条语义组成的压力阀。** `should_flush_engine()`（要不要触发引擎级 flush）、`should_stall()`（要不要卡住写请求）、`reserve_mem(mem)` / `schedule_free_mem(mem)` / `free_mem(mem)` / `release_mem(mem)`（四种内存事件）、`memory_usage()`、`flush_limit()`。默认实现 `WriteBufferManagerImpl` 的注释直接承认出处：`Inspired by RocksDB's WriteBufferManager`，字段是 `global_write_buffer_size`、`mutable_limit`、`memory_used: AtomicUsize`、`memory_active: AtomicUsize`、`notifier: Option<watch::Sender<()>>`。

## 怎么实现的

**flush 的原因被枚举成 12 个值。** `FlushReason`：`EngineFull`、`RegionFull`、`WalPressure`、`Manual`、`Alter`（改表前）、`Periodically`、`Downgrading`、`EnterStaging`、`RegionMigration`、`Repartition`、`RemoteWalPrune`、`Closing`。每个变体都有注释，其中 `WalPressure` 是「为缓解滞留的 WAL 压力而 flush」、`RemoteWalPrune` 是「为远程 WAL 剪枝而 flush」。它实现了 `IntoStaticStr`，所以能直接当指标标签。`impl From<RegionFlushReason> for FlushReason` 让上层的 `RegionFlushReason` 能无损转进来。

**写文件走 `ParquetWriter` 与 `ObjectStoreWriter` 两层。** `writer.rs` 里 `ParquetWriter` 负责 Parquet 侧的编码与 row group 组织，`ObjectStoreWriter` / `ObjectStoreWriterFactory` 负责把它落到对象存储；`SstWriteGuard` 与 `WriterFactory` 是给测试与多后端留的两个 trait 缝。

**浮点列有专门的编码策略。** `apply_float_field_encoding` 在 `FloatFieldEncoding::ByteStreamSplit` 时，遍历全部 `SemanticType::Field` 且 `is_float()` 的列，对每列 `set_column_encoding(BYTE_STREAM_SPLIT)` 并 `set_column_dictionary_enabled(false)`。页面大小也有条件判断：注释说明「字典编码时 Parquet 按字典页预算分批，回退到 plain 编码后仍沿用该尺寸，所以数据页上限若低于字典页上限就会被忽略」——因此只有在 `page_size < DEFAULT_DICTIONARY_PAGE_SIZE_LIMIT` 时才设字典页上限。

**内存记账把「活跃」与「总量」拆开。** `memory_used` 是「可变 + 不可变 memtable 都在用的字节」，`memory_active` 是「还没被排上释放的字节」。`flush_limit()` 返回 `mutable_limit`（由 `get_mutable_limit(global_write_buffer_size)` 算出）。`reset()` 一侧在释放内存后 `notifier.send(())` 唤醒 worker。`release_mem` 的默认实现只是转调 `free_mem`，但它的文档说明「只有在写可能被全局上限卡住时才唤醒 worker，这样频繁的小释放不会唤醒每个 worker」。

**Puffin 容器统一装索引。** 索引文件命名为 `{file_id}.{index_version}.puffin`，`index_file_size`、`index_version`、`IndexOutput` 三个字段贯穿 `SstInfo` → `FileMeta` → manifest，倒排、全文、Bloom、HLL/KLL/MG 全部落在同一个容器里。

## 关键取舍

**源码事实：** `DEFAULT_ROW_GROUP_SIZE = 100 * 1024` 且注释明确「刻意与 `DEFAULT_READ_BATCH_SIZE` 解耦，以便调运行期扫描批大小而不改变新写 SST 的 row group 布局」；`DEFAULT_WRITE_BUFFER_SIZE` 是 `ReadableSize::mb(8)`，注释理由是「必须大于 S3 的最小分片 5MB」；`max_file_size` 注释承认「不是硬上限」；`FileMeta` 同时保留 `available_indexes` 与 `indexes` 两层索引描述；`IndexType::VectorIndex` 只作为「保留给已移除的实验特性」存在；`WriteBufferManagerImpl` 注释标注 `Inspired by RocksDB's WriteBufferManager` 并给了上游链接；`FlushReason` 有 12 个变体。

**架构推论：**
- **写侧的物理布局参数必须与读侧的批大小解耦。** `DEFAULT_ROW_GROUP_SIZE` 的注释是这条机制最重要的判断：如果两者绑在一起，调一个扫描参数就会让新老 SST 的 row group 不一样，压缩时无法按尺寸分组。**「参数的作用域」在这里被显式固化**。
- **8MB 写缓冲是被对象存储的最小分片倒推出来的。** 这不是一个「调优出来」的数字，而是一个「不能更小」的约束——小于 5MB 的分片在 S3 上无法高效上传。这类由外部系统反推的常量，比任何基准测试得到的数字都更稳定。
- **12 个 flush 原因是 12 条独立的正确性需求。** `Alter` 前必须 flush（否则元数据变更会与未落盘的行交错）、`RegionMigration` 前必须 flush（否则迁移只带走 SST 带不走 memtable）、`RemoteWalPrune` 前必须 flush（不落盘就无法剪 WAL）。把它们枚举出来，而不是用一个 bool `force`，才能让指标按原因分组、让每个原因的调用点自己解释清楚。
- **索引统一走 Puffin，是「一文件多索引」的容器化选择。** 倒排（查找型）与 HLL/KLL/MG（估算型）语义完全不同，却共用 `IndexType` 与同一个 `.puffin`。好处是「一个 SST 一个附属文件」，坏处是**估算索引会被查找索引的构建路径牵连**（同一条 `IndexBuildScheduler` 队列）。
- **`max_file_size` 只能是软上限**，因为 ArrowWrite 在写到下层 writer 前看不到真实字节数。这个承认很重要：任何「按大小切文件」的实现都是近似的。

**而有一处主核明显更强：** 主核 `engine/db/` 的存储单元是**固定大小页（pager 管）**，页的读写、脏页标记、刷盘顺序全在 `storage/pager.c` 与 buffer pool 里闭环，**「一次写入占多少字节」是可精确计算的**——因为页大小固定、写放大可预算。mito2 的 SST 是变长列式文件，`max_file_size` 只能是软上限、`max_row_group_decoded_size` 还要为字典编码补一个字段才能估准、`file_size` 与实际占用的对象存储字节数还可能因压缩而不一致。另一处差距是删除：主核删行是页内操作 + 空闲链表，mito2 删文件要走 `file_purger` 的引用计数（`sst/file_ref.rs` 的 `FileReferenceManager`），因为同一份 SST 可能被多个 region 共享（`LEVEL_SHARED`），这层引用计数是主核完全没有的复杂度。

## 源码落点

- `src/mito2/src/sst.rs` —— `FormatType` 三个变体与默认值、`DEFAULT_WRITE_BUFFER_SIZE` / `DEFAULT_WRITE_CONCURRENCY`、`with_field_id` 与 `PARQUET_FIELD_ID_KEY`。
- `src/mito2/src/sst/parquet.rs` —— `WriteOptions` 六字段与默认值、`SstInfo` 全字段、`DEFAULT_ROW_GROUP_SIZE` 与字典页上限判断、`apply_float_field_encoding`。
- `src/mito2/src/sst/parquet/writer.rs` —— `ParquetWriter`、`ObjectStoreWriter` / `ObjectStoreWriterFactory`、`SstWriteGuard` / `WriterFactory` 两个 trait。
- `src/mito2/src/sst/file.rs` —— `FileMeta` 全字段与兼容注释、`IndexType` 七个变体、`RegionFileId` / `RegionIndexId`、`Level` 与 `LEVEL_SHARED`、`delete_files` / `delete_indexes`。
- `src/mito2/src/flush.rs` —— `WriteBufferManager` trait、`WriteBufferManagerImpl` 与 `get_mutable_limit`、`FlushReason` 十二个变体、`merge_and_dedup` 与 `merge_and_dedup_with_batch_size`。

## 参考

- [GreptimeDB 官方文档：存储引擎 mito](https://docs.greptime.com/user-guide/concepts/storage-engine)
- [Apache Parquet 文件格式规范](https://parquet.apache.org/docs/file-format/)
- [RocksDB WriteBufferManager 头文件](https://github.com/facebook/rocksdb/blob/main/include/rocksdb/write_buffer_manager.h)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的页式存储与 `wal/`，这一页给出五条 agent 启示：

1. **把「外部系统约束」写进常量的注释里。** `DEFAULT_WRITE_BUFFER_SIZE` 的 8MB 是因为 S3 最小分片 5MB，`DEFAULT_ROW_GROUP_SIZE` 的 100K 行是因为要与扫描批解耦。主核里若有「页大小必须 ≥ 某值」的约束，也应该写在 `#define` 旁边的注释里，否则 agent 优化时会随手改小。
2. **枚举原因，不要用 bool 开关。** `FlushReason` 的 12 个变体让每条调用路径自己解释动机，也让指标能按原因切片。主核 `db_` 层里若有 `bool force` 参数，应该换成 `enum`。
3. **兼容字段要成对保留，不要原地改语义。** `FileMeta` 的 `available_indexes`（粗粒度）+ `indexes`（列级）是标准做法。主核改 catalog 结构时同理：加新字段、旧字段保留反序列化能力、新写只写新字段。
4. **软上限要明说，不要让调用方误以为是硬保证。** `max_file_size` 的注释写清了「只能观察 ArrowWrite 写出的字节数」。主核的 `db_` 接口若返回「大致影响行数」之类的估算，也必须在头文件写明是估算。
5. **内存阈值要有「卡住写」的能力，而不只是「触发 flush」。** `should_stall()` 与 `flush_limit()` 是一对：前者对写请求说「现在慢一点」，后者告诉 flush 「够了没有」。主核 buffer pool 满时若只会淘汰页、不会背压写请求，就会在写密集场景下退化成抖动。
