---
project: influxdb
page_type: overview
display_name: InfluxDB
repo: https://github.com/influxdata/influxdb
license: Apache-2.0
language: Rust
stars: 31833
stars_as_of: 2026-11-23
refs:
  - path: influxdb3_wal/src/lib.rs
    symbols: [Wal, WalFileNotifier, WalContents, WalOp, Gen1Duration]
  - path: influxdb3_write/src/write_buffer/table_buffer.rs
    symbols: [TableBuffer, MutableTableChunk]
  - path: influxdb3_write/src/write_buffer/queryable_buffer.rs
    symbols: [QueryableBuffer, sort_dedupe_persist]
  - path: influxdb3_catalog/src/catalog/versions/v3/catalog.rs
    symbols: [Catalog, commit_transaction]
  - path: influxdb3_query_executor/src/lib.rs
    symbols: [QueryExecutorImpl, QueryTable]
  - path: influxdb3_cache/src/last_cache/provider.rs
    symbols: [LastCacheProvider, write_wal_contents_to_cache]
  - path: influxdb3_authz/src/lib.rs
    symbols: [AuthProvider, AccessRequest]
---
## 一句话职责

以对象存储为唯一真实存储的列式时序数据库：写入先进 WAL 帧文件、再进内存列式缓冲、按时间窗排序去重压成 Parquet、用快照清单记账，元数据另走一套可重放的二进制目录日志。

## 机制是什么

InfluxDB 3（3.x，Rust 重写）与 1.x/2.x 的 TSM 引擎没有继承关系。它的存储模型可以一句话概括：**没有可原地更新的 B 树页，只有「一串一次性写成的不可变文件 + 三张记录这些文件的清单」**。

数据侧有四个层次。第一层是 **WAL**：`influxdb3_wal` 先在内存里攒批，再一次 PUT 成一个带 `idb3.001` 魔术串与 CRC32 的帧文件（模块注释：「this works a little differently than a traditional WAL that appends」）。第二层是**内存列式缓冲**：`TableBuffer` 以 `chunk_time`（gen1 时间窗）为键，把行装进 Arrow 构建器，并用行键哈希（tag 列排序 + 定长编码 + `SipHasher13`）把覆盖写折叠成「旧行标作废、新行继承缺字段」。第三层是 **Parquet 落盘**：`sort_dedupe_persist` 借 DataFusion 的 `ReorgPlanner::compact_plan` 做排序去重，再用 `TrackedMemoryArrowWriter`（ZSTD + `ROW_GROUP_WRITE_SIZE = 100_000`）序列化，对象存储上一次 PUT。第四层是**清单**：每次快照写一份 `{取反序号:020}.info.json`，按月聚合成 `checkpoint.json`，启动时只加载最近 `N_SNAPSHOTS_TO_LOAD_ON_START = 1_000` 个清单加每月一个 checkpoint。

元数据侧是并行的另一套。`influxdb3_catalog` 用「乐观并发事务 + 增量二进制日志 + 周期快照」：日志文件是 `{sequence:020}.catalog`，64 字节 `Header`（魔术串 `IDB3` + 版本 + 头 CRC + UUID + 序号 + 记录数 + 载荷长度/CRC）加 16 字节 `Record` 头；版本演进靠文件头 10 字节的 `idb3.001.l` / `idb3.001.s` 标识做 v1→v2→v3 转换链。提交时只比对一次 `sequence_at_begin`，不等就返回 `Prompt::Retry` 让调用方重做整个事务。

查询侧几乎没有自研代码。`QueryExecutorImpl` 把表注册成 DataFusion 的 `TableProvider`，`Planner` 在独立线程池上把 SQL（`SqlQueryPlanner`）与 InfluxQL（`InfluxQLQueryPlanner` + `SchemaExec` 补元数据）翻成物理计划；剪枝在 `core/iox_query/src/pruning.rs`，粒度是 **chunk**（一个时间窗一个文件），依据是 min/max 统计。`supports_filters_pushdown` 全部返回 `Inexact`——「我能排除但不能保证」是这个系统对过滤器的标准态度。

两个加速器和一个门禁。`influxdb3_cache` 提供 last cache（按 key 列分层的树，叶子里每值列一个环形缓冲 + 时间戳队列 + TTL）、distinct cache（只收字符串列的 `Utf8View` 去重集合）与 parquet cache（`CacheRequest` 的 Immediate/Eventual/Evict 三档），前两者注册成 `last_cache(...)` / `distinct_cache(...)` 表函数。`influxdb3_authz` 把 token 做 SHA-512 哈希后查目录，权限压成 `u16` 位图（`DatabaseActions` 七个位常量），判定是两级哈希查表加一次与运算。

## 怎么实现的

本文按 5 个机制域、共 10 篇机制页组织：**A WAL 与快照调度（2 篇）**、**B 写入路径与内存表（2 篇）**、**C 落盘与文件记账（2 篇）**、**D 目录与查询执行（2 篇）**、**E 缓存与鉴权（2 篇）**。

**A 组讲「写入怎么变耐久」。** 帧格式篇讲 `idb3.001` + CRC32 + bitcode 的三段结构、`is_durable_wal_corruption` 为什么把 `Bitcode` 错误排除在「持久损坏」之外（CRC 校验在解码之前）、`wal_path` 的 `{:011}` 补零与 `TryFrom<&Path>` 的三段约束、`SelfVerifyingCreate::with_nonce` 在重试循环外生成 nonce、以及「撞名即停」的 `AlreadyExists` 处理。追踪篇讲 `number_of_periods_to_snapshot_after` 的 1.5 倍阈值、3 倍兜底与「留下 300 个期间」的注释、`snapshot_in_order_wal_periods` 以「最后一个期间的时间窗下界」为水位、`unsnapshotted_since` 这个墙钟年龄触发器为什么存在、以及 `snapshotted_wal_files_to_keep` 让删除留出回滚余量。

**B 组讲「行怎么变列」。** 校验篇讲 `WriteValidator<State>` 的三状态（`Initialized` / `LinesParsed` / `CatalogChangesCommitted`）如何用类型系统强制顺序、`check_batch_against_committed` 的「catch-up-then-recheck」如何区分「有并发对手」与「本事务不合法」、以及 `accept_partial` 让部分成功在目录提交前定稿。内存表篇讲 `ChunkTimeBuffer` 为什么要把覆盖写索引挂在窗级而不是 chunk 级（重放时切分点会变）、`CarrySource` 的 Local/Foreign 两种继承、`materialize` 的单趟过滤「no consumer sees two versions of one point」、以及 `var_col_max_bytes` 触发的切分与 `chunk_ordinal` 的双重用途。

**C 组讲「缓冲怎么变文件」。** 落盘篇讲 `compact_plan` 如何把排序去重委托给查询引擎、单锁交接「queryable from one of the two at every instant」、以及「Always persist the snapshot manifest, even when it is empty」那段关于 `marker + 1` 与 `NotFound` 的推理。记账篇讲 `object_store_file_stem(n) = u64::MAX - n` 的取反策略（让最新排最前）、`dbs/{db}/{table}/{日期}/{时分}/{序号}.parquet` 的四级命名、清单与按月 checkpoint 的两级索引、`delete_grace_period` 的宽限期、以及 `RetentionPeriodHandler` 的「尽力而为、不重试」。

**D 组讲「元数据与查询」。** 目录篇讲 `commit_transaction` 的序列号比对、那段承认「leaves the catalog wedged」的 TODO、`CheckpointPolicy` 的 100 条 / 3600 秒双阈值、`force_checkpoint` 的三条约束（跳过节流、header 与 body 同锁、必须持有 slot），以及 `CATALOG_SUBSCRIPTION_BUFFER_SIZE = 1` 的依据。查询篇讲 `Inexact` 过滤下推、保留期被抬成查询时间下界、`prune_chunks` 的 `Vec<bool>` 语义、`NotPrunedReason` 三因与「剪枝失败不报错」的容错边界。

**E 组讲「加速与门禁」。** 缓存篇讲 last cache 的树形下降与 `assert_eq!` 顺序断言、`len()` 用 TTL 过滤现算、`create_cache_from_definition` 的「缺层即跳过」、以及 `CACHE_REQUEST_BUFFER_SIZE: usize = 1_000_000` 上挂着的 `TODO(trevor)`。鉴权篇讲 `Option<bool>` 为什么比 `bool` 多一份信息、`TokenPermissionResourceIdentifier` 把 `db:db1,db2` 拆成两条的设计、`add_action` 的 `|=` 幂等、以及「temporarily gated to admins only」这条写进注释的临时策略。

**盘点范围**：`.cache/repos/influxdb` 共 1845 个文件；`.rs` 源文件 1023 个、约 40.5 万行，分布为仓根 `influxdb3_*` crate 加 `core/` 下 60 个 iox 期 crate。主力规模：`core` 527 文件 / 21.57 万行、`influxdb3_catalog` 203 / 7.60 万、`influxdb3` 42 / 2.60 万、`influxdb3_write` 34 / 2.38 万、`influxdb3_processing_engine` 21 / 1.00 万、`influxdb3_cache` 17 / 0.82 万、`influxdb3_server` 11 / 0.67 万、`influxdb3_wal` 9 / 0.36 万、`influxdb3_authz` 12 / 0.38 万、`influxdb3_query_executor` 3 / 0.17 万。`core/` 是 InfluxDB 3 从 IOx 继承的那一层（`iox_query`、`parquet_file`、`data_types`、`mutable_batch`、`schema` 等），`influxdb3_*` 是围绕它重写的时序层。

## 关键取舍

**源码事实：** `influxdb3_wal/src/serialize.rs` 的「WAL is buffered in memory before writing it in a single PUT operation to object store, this works a little differently than a traditional WAL that appends」，以及 `is_durable_wal_corruption` 把 `Bitcode` 排除在持久损坏之外的理由「CRC validation runs before bitcode decoding」；`snapshot_tracker.rs` 的 `number_of_periods_to_snapshot_after` 返回 1.5 倍与 `wal_periods.len() >= 3 * snapshot_size` 的兜底，注释「it leaves behind 300 wal periods」；`table_buffer.rs` 的「hoisting the index here keeps overwrite collapsing working across the split — including on WAL replay, where batch boundaries (and therefore split points) can differ from the original ingest」；`queryable_buffer.rs` 的「queryable from one of the two at every instant」与「Always persist the snapshot manifest, even when it is empty」；`paths.rs` 的 `object_store_file_stem(n) = u64::MAX - n`；`catalog.rs` 的 `if *permit != sequence_at_begin { return Ok(Prompt::Retry(())) }` 与那段承认「leaves the catalog wedged」的 TODO；`CheckpointPolicy` 的 100 / 3600 秒双阈值；`pruning.rs` 的「pruning is optional and _only_ improves performance but its lack does not affect correctness」；`permissions.rs` 的 `ActionsBitmap = u16` 与「Only CREATE/DESCRIBE/READ/WRITE/DELETE are supported at the moment. All others are just ignored」。

**架构推论：** 「不可变文件 + 整块重写」是全局主线。因为一个 Parquet 文件写成后永不修改，所以它可以被任意缓存、任意并行读、按路径前缀列举，段内并发控制几乎全部消失；代价是任何内容变更（合并、删除、schema 演进）都只能写新文件。

**架构推论：** 「时间窗是唯一的分片维度」是第二条主线。`gen1_duration` 同时决定了内存缓冲的键、Parquet 文件的颗粒、快照的水位、路径的目录层级、以及查询剪枝的最小单位——一个参数串起五个机制。

**架构推论：** 「四张清单」把对象存储变成有状态系统：`{取反序号}.info.json` 记增量、按月 `checkpoint.json` 记全量、路径名里的 `{:011}` 与 `{:020}` 记序号、`idb3.001` 与 `IDB3` 记格式代际。没有中心化的元数据库，所有状态都编码在文件与路径里。

**架构推论：** 「借用而非自研」贯穿查询侧：排序去重借 DataFusion 的 `compact_plan`，执行借 `Executor`，剪枝借 `PruningStatistics`，SQL/InfluxQL 解析借 `SqlQueryPlanner` / `InfluxQLQueryPlanner`。自研代码只占「表提供者 + 谓词抽取 + 缓存 + 鉴权」这四块。

**架构推论：** 多处显式的「不做」构成设计边界：不做原地更新、不做二级索引、不做跨窗合并、不做 deny 规则、不做目录 MVCC、不做剪枝失败报错——每一条都在代码或注释里留下痕迹而非只写在文档。

**而有一处主核明显更强：** 一处明显的强项是可变存储的事务性与可中断恢复。主核 `engine/db/` 以 WAL 帧 + MVCC + buffer pool + B 树为核心：删除是写新版本、目录变更带 latch 两阶段提交、`heap_compact.c` 的整理可中断可分批、`wal/recovery.c` 能精确回放到某个 LSN。InfluxDB 3 的快照是整窗原子的、目录只有单一当前视图、落盘没有「半个文件」状态、WAL 一个文件坏了只能整体跳过。换来的是 InfluxDB 3 能在对象存储上做到「存储成本与数据量线性、写入无随机写放大、启动时间与历史长度弱相关」——用一致性强度与恢复粒度换了水平扩展与存储经济性。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `influxdb3_wal/src/lib.rs` | `Wal` | 刷缓冲、强制快照、清理三个动作的接口 |
| `influxdb3_wal/src/lib.rs` | `WalFileNotifier` | 帧落盘后通知缓冲与缓存的回调 |
| `influxdb3_wal/src/lib.rs` | `WalContents` | 一个 WAL 文件承载的信封：序号、时间跨度、操作、可选快照指令 |
| `influxdb3_wal/src/lib.rs` | `WalOp` | `Write(WriteBatch)` 与 `Noop(NoopDetails)` 两档 |
| `influxdb3_wal/src/lib.rs` | `Gen1Duration` | 列式输出时间窗，只允许 60 / 300 / 600 秒 |
| `influxdb3_wal/src/snapshot_tracker.rs` | `SnapshotTracker` | 期间队列与快照触发、切段的唯一决策点 |
| `influxdb3_write/src/write_buffer/validator.rs` | `WriteValidator` | 行协议校验的三状态类型机 |
| `influxdb3_write/src/write_buffer/table_buffer.rs` | `TableBuffer` | 时间窗到列式 chunk 的有序映射 |
| `influxdb3_write/src/write_buffer/table_buffer.rs` | `MutableTableChunk` | 列式构建器 + 存活位图 + 变长列计数 |
| `influxdb3_write/src/write_buffer/queryable_buffer.rs` | `QueryableBuffer` | 缓冲、已落盘文件、缓存的组合根 |
| `influxdb3_write/src/write_buffer/queryable_buffer.rs` | `sort_dedupe_persist` | 排序去重并写 Parquet 的单作业 |
| `influxdb3_write/src/persister.rs` | `Persister` | 快照清单与 checkpoint 的读写 |
| `influxdb3_write/src/persister.rs` | `TrackedMemoryArrowWriter` | 写侧内存进 DataFusion 内存池 |
| `influxdb3_write/src/paths.rs` | `ParquetFilePath` | 四级目录 + 取反序号之外的文件命名 |
| `influxdb3_write/src/paths.rs` | `SnapshotInfoFilePath` | 取反序号让最新清单排最前 |
| `influxdb3_write/src/deleter.rs` | `ObjectDeleter` | 宽限期到点后的物理删除回调 |
| `influxdb3_catalog/src/catalog/versions/v3/catalog.rs` | `Catalog` | 内存目录 + 写许可 + 对象存储 + 订阅者 |
| `influxdb3_catalog/src/catalog/versions/v3/catalog.rs` | `commit_transaction` | 序列号比对、落日志、应用、广播 |
| `influxdb3_catalog/src/format/header.rs` | `Header` | 64 字节文件头，魔术串 `IDB3` + 双 CRC |
| `influxdb3_catalog/src/format/record.rs` | `Record` | 16 字节记录头 + 变长载荷 |
| `influxdb3_query_executor/src/lib.rs` | `QueryExecutorImpl` | 目录 + 缓冲 + DataFusion 执行器 + 并发闸门 |
| `influxdb3_query_executor/src/lib.rs` | `QueryTable` | 把一张表注册成 `TableProvider` |
| `core/iox_query/src/pruning.rs` | `prune_chunks` | chunk 级统计剪枝的统一入口 |
| `influxdb3_cache/src/last_cache/provider.rs` | `LastCacheProvider` | 按 WAL 内容同步维护最近值缓存 |
| `influxdb3_cache/src/parquet_cache/mod.rs` | `ParquetCacheOracle` | 对象缓存的注册与驱逐接口 |
| `influxdb3_authz/src/lib.rs` | `AuthProvider` | 认证 + 授权两方法 |
| `influxdb3_authz/src/permissions.rs` | `TokenPermissions` | token → 资源 → `u16` 位图 的两级表 |

## 参考

- [InfluxDB 源码仓库](https://github.com/influxdata/influxdb)
- [InfluxDB 3 Core 官方文档](https://docs.influxdata.com/influxdb3/core/)
- [InfluxDB 3 Core 内部原理参考](https://docs.influxdata.com/influxdb3/core/reference/internals/)
- [InfluxDB 行协议参考](https://docs.influxdata.com/influxdb3/core/reference/syntax/line-protocol/)
- [Apache DataFusion 项目主页](https://datafusion.apache.org/)
- [Apache Parquet 文件格式规范](https://parquet.apache.org/docs/file-format/)
- [Apache Arrow 列式内存格式规范](https://arrow.apache.org/docs/format/Columnar.html)
- [object_store 的 Rust 文档](https://docs.rs/object_store/latest/object_store/)
- [InfluxQL 语言参考](https://docs.influxdata.com/influxdb3/core/reference/influxql/)

## 与主核 / AI 的关系

InfluxDB 3 与主核（多模态数据库内核 `engine/db/`）在「持久化、元数据、去重、删除、缓存、权限」六个问题上同构，但取向相反：主核以可变存储（页 + MVCC + buffer pool + B 树）为核心，InfluxDB 3 以不可变文件（Parquet + 清单 + 窗口重写）为核心。

**其一，存储单元的粒度。** 主核的单元是页，可原地更新、可回收复用；InfluxDB 3 的单元是「一个时间窗一个 Parquet 文件」，写一次不再改。前者的最小整理粒度是页内元组，后者是整个时间窗。

**其二，元数据的事务性。** 主核的目录是系统表里的行，与 DML 共享事务与 MVCC 可见性；InfluxDB 3 的目录有独立的二进制日志、独立的快照、独立的乐观并发序列号，且只有单一当前视图。

**其三，去重与可见性。** 主核用元组版本头 + 读时可见性判定；InfluxDB 3 用行键哈希 + 写时折叠 + 存活位图。前者支持长事务与时间点查询，后者只保证「最新值」。

**其四，删除与空间回收。** 主核删页退回 freelist、可立即复用；InfluxDB 3 软删 → 宽限期 → 目录真删 → 按前缀物理删，四级延迟，存储成本回收时间不可预测。

**其五，缓存与权限。** 主核是通用页缓存 + 对象级 ACL + 角色继承；InfluxDB 3 是三个领域缓存（last / distinct / parquet）+ 平面位图权限。前者表达力强，后者判定成本恒定。

对 agent 工程的 5 条启示：其一，**把「不可变」做成架构级假设**，能让上层省下大量并发控制与校验，代价是把演化成本推给「整块重写」——是否值得，取决于更新频率与查询频率之比。其二，**一个参数可以串起五个机制**，`gen1_duration` 同时决定缓冲键、文件颗粒、快照水位、路径层级与剪枝单位，找到这样的「主干参数」比加十个配置项更有价值。其三，**每个「不做」都要落在枚举或常量里**，`NotPrunedReason` 三因、`RecordFlags::NONE` 的 feature-gated 默认、`DatabaseActions` 的「All others are just ignored」，都是可评审、可测试的边界。其四，**把「交接」做成一次原子换手**，先加新表示再删旧表示并在同一把锁内完成，是所有「双份表示共存」场景的通用范式。其五，**在注释里写「为什么不是另一种做法」**，`is_durable_wal_corruption` 为什么排除 `Bitcode`、`force_checkpoint` 为什么必须持 slot、`temporarily gated` 为什么是临时的——这些理由是代码里最贵的信息。
