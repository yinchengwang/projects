---
project: greptimedb
page_type: overview
display_name: GreptimeDB
repo: https://github.com/GreptimeTeam/greptimedb
license: Apache-2.0
language: Rust
stars: 6824
stars_as_of: 2026-11-22
refs:
  - path: src/mito2/src/engine.rs
    symbols: [MitoEngine, MITO_ENGINE_NAME]
  - path: src/query/src/dist_plan/planner.rs
    symbols: [DistExtensionPlanner]
  - path: src/metric-engine/src/engine.rs
    symbols: [MetricEngine]
---
## 一句话职责

GreptimeDB 是一个用 Rust 写的、**共享对象存储的时序数据库**：它把数据按 region 分区存成 Parquet SST，用可插拔的 WAL 保崩溃一致性，查询交给 DataFusion，并额外做了一层时序专用优化（`MetricEngine` 把海量窄指标表折叠进少量物理 region）。

## 机制是什么

GreptimeDB 的机制可以按五条主线切分，本目录的 10 篇机制页正好一一对应：

**A 存储引擎与分区。** `MitoEngine` 是引擎对象，本体只有一个 `Arc<EngineInner>`，真正干活的是 `WorkerGroup`（一组 `RegionWorker` 加 flush / compaction / index / purge 四个独立作业池）。`MitoRegion` 是最小可读写单元，靠「只有属主 worker 线程能改元数据」这条纪律维持单写多读；`PartitionRule` 决定一行数据进哪个 region，主实现 `MultiDimPartitionRule` 对每一列分别求值。

**B 写入与持久化。** `Wal` 是引擎级共享的日志门面（所有 region 共用一个 log store），`DurabilityBarrier` 把「日志是否真持久」变成可等待的对象。`Memtable` 的默认实现 `TimeSeriesMemtable` 按主键把行聚成 `Series`。SST 侧把内存数据写成 Parquet，`WriteBufferManager` 决定何时触发 flush，`FlushReason` 枚举了 12 种触发原因。

**C 整理与索引。** `Picker` 只做规划（`PickerOutput` 甚至可序列化成 `SerializedPickerOutput` 下发到远端），`Compactor` 只做合并与记账，两者之间用 `MergeOutput` 这个纯数据解耦。索引侧把倒排（FST + bitmap）、全文（Tantivy 或 Bloom）、以及 HLL/KLL/MG 三类估算器统一装进 Puffin 容器，由 `IndexBuildScheduler` 按 4 档优先级后台构建。

**D 查询与分层。** `DfContextProviderAdapter` 把 GreptimeDB 的 catalog 与自定义算子注入 DataFusion；`DistExtensionPlanner` 把 `MergeScanLogicalPlan` 规划成 `MergeScanExec`（它刻意让 `inputs()` 返回空，防止通用优化器改写已做的下推）；`ConstraintPruner` 在规划期裁掉不可能命中的 region。frontend 的 `Instance` 与 datanode 的 `RegionServer` 分工是「谁建计划」与「谁读数据」。

**E 元数据与时序专用。** `CatalogManager` 管表级信息，`RegionManifestManager` 管 region 级的「文件清单 + delta + checkpoint」，文件名即版本（零填充 20 位让字典序等于数值序）。`MetricEngine` 用「逻辑 region 虚拟、物理 region 组真存」的方式把窄表折叠，靠 `__tsid` 与 `__table_id` 两个内部列区分。

**盘点范围**：`src/` 下 2345 个 `.rs` 文件、约 134.5 万行、37 个 crate。体量分布：mito2 29.7 万、common 21.8 万、promql 13.8 万、query 11.0 万、servers 9.6 万、meta-srv 7.0 万、operator 4.7 万、datatypes 4.4 万、frontend 3.2 万、flow 2.8 万、log-store 2.8 万、sql 2.7 万、datanode 2.0 万、metric-engine 1.8 万、catalog 1.7 万、partition 0.9 万、index 1.1 万。`servers/`（协议接入）、`meta-srv/`（元数据服务）、`operator/`（K8s operator）、`flow/`（流计算）、`promql/`（PromQL 实现）不单独建页，只在相关页面里作为上下文出现。

## 怎么实现的

`src/` 下 10 篇机制页按 5 组组织，每组 2 篇：

- **A-存储引擎与分区**：`a01-mito-engine`（mito2 存储引擎）、`a02-region-partition`（Region 与多维分区）
- **B-写入与持久化**：`b01-wal-memtable`（预写日志与写缓冲）、`b02-sst-parquet`（SST 与 Parquet 编码）
- **C-整理与索引**：`c01-compaction`（分层压缩与时间窗口）、`c02-inverted-fulltext-index`（倒排与全文索引）
- **D-查询与分层**：`d01-datafusion-plan`（DataFusion 集成与分布式计划）、`d02-frontend-datanode`（Frontend 与 Datanode 分层）
- **E-元数据与时序专用**：`e01-catalog-manifest`（Catalog 与 Region Manifest）、`e02-metric-engine`（Metric Engine 逻辑表折叠）

**读的顺序建议**：先读 A 组建立「region 是工作单元」的直觉，再读 B 组看数据怎么从 WAL 走到 Parquet；C 组解释「文件为什么会变多又变少」；D 组与 E 组是横向切面，分别回答「查询怎么落到 region」与「元数据怎么记住这些文件」。

**为什么这 10 个机制最可验证**：每篇的 refs 都指向有明确 `pub` 符号的文件，且符号都在页面正文里被真实解释（不是只出现一次凑数）。例如 `DEFAULT_MAX_INPUT_FILES = 16`、`DEFAULT_ROW_GROUP_SIZE = 100 * 1024`、`DEFAULT_ENTRY_RECEIVER_BUFFER_SIZE = 2048` 这些常量都是在源码里能一眼核对的；`FlushReason` 的 12 个变体、`RegionLeaderState` 的 9 个变体、`IndexType` 的 7 个变体也都是可数的。

## 关键取舍

**源码事实：** `MitoEngine` 本体只有一个字段 `inner: Arc<EngineInner>`，而 `EngineInner` 把线程模型与资源管理都塞进了 `WorkerGroup`；`WriteBufferManagerImpl` 的注释直接标注 `Inspired by RocksDB's WriteBufferManager` 并给了上游链接；`PickerOutput` 与 `SerializedPickerOutput` 成对存在；`MergeScanLogicalPlan::inputs()` 返回空 vec 且注释是 `Prevent further optimization.`；manifest 文件名零填充 20 位；`MetricEngine` 的文档给了一张「物理 region 与逻辑 region 操作权限不同」的表。

**架构推论：**
- **GreptimeDB 是「LSM 思路 + 对象存储 + 通用查询引擎」的组合，而不是自研全栈。** WAL 借鉴 RocksDB 的写缓冲管理，查询交给 DataFusion，列式格式用 Parquet，索引容器用 Puffin（Iceberg 生态），全文用 Tantivy。**它把「存储引擎的写路径」自研、「查询引擎的优化」外包**，这个切分让它能用别人的成熟优化器，同时把时序特有的部分（TTL 压缩、指标折叠、region 分区）牢牢握在手里。
- **共享对象存储让「元数据即文件」成为必然。** 因为没有本地磁盘、没有本地原子计数器，region 的文件清单只能落成「checkpoint + delta」形式的文件，版本号只能靠文件名零填充来排序。这带来了 `conditional_publication`（两个写者抢同一版本）这类只有共享存储才需要的机制。
- **region 是贯穿全系统的唯一工作单元。** 分区决定 region、WAL 按 region 分发、SST 归属 region、manifest 是 per-region、查询裁剪按 region、副本与迁移也是 region 粒度。**「一张表」在物理上从不存在**——它只是若干 region 的逻辑集合。这也解释了为什么 `MetricEngine` 要用「逻辑 region」这个概念：不这样就没法把多张表折叠进少量 region。
- **时序专用的两处核心优化是 TTL 压缩与指标折叠。** TWCS 按时间窗口分组，让过期数据成片删除；`MetricEngine` 把窄表折叠，让文件数不随表数增长。其余部分（WAL、SST、索引、查询）与通用 LSM 数据库并无本质差异。
- **每一条「禁止」都有对应机制而不是文档约定。** 物理 region 不支持写（操作表）、多 range 不能建迭代器（`ensure!`）、索引内存超限要 spill（`#[must_use]`）、非 Ready 的 region 不能查（`ensure!(Ready)`）。

**而有一处主核明显更强：** 主核 `engine/db/` 是**单进程、单套锁、单套 WAL、单套事务**的数据库内核：`latch_lock()/latch_unlock()` 成对、xid 显式传参、catalog 与数据页在同一个 pager 下、MVCC 可见性集中在 `txn/` 一处。这让「一次读写从锁到返回」可以在一个函数栈里读完，任何一致性问题的排查都只需要看一个仓库。GreptimeDB 把这条路径拆成了：frontend 建计划 → Arrow Flight 传输 → datanode 的 `RegionServer` 路由 → 引擎的 `WorkerGroup` channel → region worker → `VersionControl` 快照 → SST/memtable 扫描；元数据又拆成 `CatalogManager`（KV 后端）与 `RegionManifestManager`（对象存储文件）两处。**同一个「这条数据可不可见」的问题，在主核里读 `txn/` 一个文件，在 GreptimeDB 里要读 `region/version.rs`、`flush.rs`、`read/dedup.rs`、`manifest/action.rs` 四处。** 这是分布式共享存储的固有代价，但对 agent 意味着更高的读码成本与更高的改错概率。

## 源码落点

盘点与选择依据（路径均在 `.cache/repos/greptimedb` 下）：

- `src/mito2/src/` —— 29.7 万行，存储引擎主体。入口 `engine.rs`（`MitoEngine` / `MitoEngineBuilder` / `EngineInner` / `WorkerGroup` 装配）、`region.rs`（`MitoRegion` 与角色状态机）、`wal.rs` + `wal/`、`memtable/`、`sst/`（含 `parquet/`、`index.rs`）、`compaction/`（`picker.rs` / `twcs.rs` / `compactor.rs` / `window.rs` / `last_non_null.rs`）、`manifest/`（`manager.rs` / `action.rs` / `storage.rs` / `checkpointer.rs`）、`flush.rs`、`read/`、`gc.rs`。
- `src/partition/src/` —— 0.9 万行，`partition.rs`（`PartitionRule` / `PartitionBound` / `RegionMask`）、`multi_dim.rs`、`expr.rs`（`RestrictedOp`）、`splitter.rs`、`collider.rs`、`overlap.rs`、`checker.rs`。
- `src/query/src/` —— 11.0 万行，`datafusion/planner.rs`（`DfContextProviderAdapter`）、`dist_plan/`（`planner.rs` / `merge_scan.rs` / `region_pruner.rs` / `predicate_extractor.rs` / `analyzer.rs`）、`query_engine/state.rs`。
- `src/frontend/src/instance.rs` 与 `src/datanode/src/` —— 3.2 万 + 2.0 万行，`Instance` 与 `RegionServer` / `Datanode` / `DatanodeBuilder`。
- `src/catalog/src/lib.rs` 与 `src/common/catalog/src/lib.rs` —— 1.7 万行，`CatalogManager` trait 与表名格式函数。
- `src/metric-engine/src/` —— 1.8 万行，`engine.rs` / `metadata_region.rs` / `data_region.rs` / `row_modifier.rs` / `batch_modifier.rs`。
- `src/index/src/` —— 1.1 万行，`inverted_index/`（`create/` 外部排序、`format/` reader/writer、`search/` fst_apply）、`fulltext_index/`（`create/tantivy.rs`、`tokenizer.rs`）、`bitmap.rs`、`target.rs`。
- `src/store-api/src/` —— 契约层：`region_engine.rs`（`RegionEngine` trait）、`logstore.rs`（`LogStore`）、`metric_engine_consts.rs`（region group 与内部列常量）。

未建页但作为上下文引用的目录：`src/promql/`（13.8 万行，PromQL 实现）、`src/meta-srv/`（7.0 万行，元数据服务）、`src/servers/`（9.6 万行，协议接入）、`src/flow/`（2.8 万行，流计算）、`src/operator/`（4.7 万行，K8s operator）、`src/log-store/` 与 `src/log-query/`。

## 参考

- [GreptimeDB 官方文档](https://docs.greptime.com/)
- [GreptimeDB 架构概览](https://docs.greptime.com/developer-guide/architecture/overview)
- [GreptimeDB GitHub 仓库](https://github.com/GreptimeTeam/greptimedb)
- [Apache DataFusion 官网](https://datafusion.apache.org/)
- [Apache Parquet 文件格式规范](https://parquet.apache.org/docs/file-format/)

## 与主核 / AI 的关系

主核 `engine/db/` 与 GreptimeDB 代表两种截然不同的数据库实现策略：**单进程事务内核** 与 **共享存储的分布式列式引擎**。对照两者，给 agent 五条工程启示：

1. **先确定「工作单元」，再谈其它一切。** 主核的工作单元是「页 + 事务」，GreptimeDB 的工作单元是「region」。定了工作单元，分区、WAL、文件归属、查询裁剪、副本迁移全都跟着定。agent 接手陌生代码库时，第一件该问的就是「这里的工作单元是什么」——而不是先看入口函数。
2. **能用别人的优化器就用，但要把自己的优化层切成「不透明节点」。** `MergeScanLogicalPlan::inputs()` 返回空是这条的物理形态。主核若引入第三方优化器，同样需要「冻结子树」的能力，否则已做的下推会被推翻。
3. **分布式带来的每一条「新失败模式」都要有显式类型。** `RegionEngineWithStatus::Registering/Deregistering/Ready`、`RegionNotReady`、`ConcurrentQueryLimiterTimeout`、`IndexBuildOutcome::Aborted` —— 这些类型的共同点是「在单进程内核里不存在」。agent 写分布式代码时，如果错误枚举里没有出现这类状态，说明还没想清楚。
4. **把「允许非确定」与「允许部分成功」写进注释。** `RegionManifest.removed_files` 承认恢复结果可能不同；`Indexer::discarded` 承认可能少建索引。主核若要引入任何依赖时间、调度顺序或内存预算的字段，必须同样显式声明。
5. **常量的理由比常量的值更重要。** `DEFAULT_WRITE_BUFFER_SIZE = 8MB` 是因为 S3 最小分片 5MB、`DEFAULT_ROW_GROUP_SIZE = 100K` 是因为要与扫描批解耦、`DEFAULT_ENTRY_RECEIVER_BUFFER_SIZE = 2048` 是重放缓冲。主核的 `#define` 若有调优来源，注释里必须留证据——否则下一个人（或下一个 agent）会随手改掉。
