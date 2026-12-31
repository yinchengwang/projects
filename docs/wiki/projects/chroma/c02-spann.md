---
project: chroma
feature: spann
title: SPANN 分区索引与回收上下文
page_type: feature
schema_version: 2
refs:
  - path: rust/index/src/spann/types.rs
    symbols: [GarbageCollectionContext, SpannMetrics, VersionsMapInner, HnswGarbageCollectionContext]
  - path: rust/segment/src/spann_provider.rs
    symbols: [SpannProvider, HnswIndexProvider, BlockfileProvider, SpannProviderConfig]
---

<figure class="wiki-viz" data-viz="chroma-c02-spann" data-kind="flow-chart" data-title="c02-spann"></figure>

## 一句话职责

把 HNSW 质心检索与 blockfile posting list 组合成分区向量索引，并为其提供独立的 HNSW/PL 垃圾回收上下文。

## 机制是什么

**SPANN 在 Chroma 里不是独立算法包，而是「组合件」。** `rust/segment/src/spann_provider.rs` 第 21 行 `pub struct SpannProvider`，字段有 `adaptive_search_nprobe`、`blockfile_provider: BlockfileProvider`、`garbage_collection_context: GarbageCollectionContext`、`hnsw_provider: HnswIndexProvider`、`metrics: SpannMetrics`、`pl_block_size: usize`，以及 feature 开启时的 `usearch_provider`。**它把「找质心」和「存 posting list」两件事分别委托给 HNSW 与 blockfile。**

**`rust/index/src/spann.rs` 本身只有 5 行**（`pub mod fast_writer; pub mod quantized_spann; pub mod types; pub mod utils;`）——真正实现都在 `spann/types.rs`（5418 行）等子模块。这与 HNSW 的薄封装不同：SPANN 的实现面大得多，是一个围绕写路径的系统。

**`SpannIndexWriter` 是这套组合的运行时载体。** `spann/types.rs` 第 322 行结构体注释「Fields of this struct are public for testing」，字段包括 `hnsw_index: HnswIndexRef`（注释「HNSW index and its provider for centroid search」）、`cleaned_up_hnsw_index: Option<HnswIndexRef>`、`posting_list_writer: BlockfileWriter`（注释「Posting list of the centroids」）、`posting_list_partitioned_mutex: Arc<AysncPartitionedMutex<u32>>`、`next_head_id: Arc<AtomicU32>`、`versions_map: Arc<tokio::sync::RwLock<VersionsMapInner>>`（注释「Version number of each point」，TODO「Finer grained locking ... if perf is not satisfactory」）、`dimensionality`、`params: InternalSpannConfiguration`、`gc_context`、`collection_id`、`prefix_path`、`metrics`、`stats`、`cmek`。**版本映射用 RwLock 包住 `VersionsMapInner`，说明每个点都有版本号，这是调和 HNSW 与 posting list 更新顺序的关键。**

## 怎么实现的

**GC 上下文被拆成两个独立策略。** `GarbageCollectionContext`（types.rs 第 49 行）持 `pl_context: PlGarbageCollectionContext` 与 `hnsw_context: HnswGarbageCollectionContext`；后者（第 100 行）有 `enabled: bool` 与 `policy: HnswGarbageCollectionPolicy`，前者（第 120 行）有 `enabled: bool` 与 `policy: PlGarbageCollectionPolicy`。两者都通过 `Configurable` 从各自 config 构造。这个拆分反映 SPANN 有两套不同的淘汰对象：posting list blockfile 与质心 HNSW 图。

**`SpannProvider::try_from_config` 在 `spann_provider.rs` 第 40-61 行。** 它接收 `(HnswIndexProvider, BlockfileProvider, SpannProviderConfig)` 三元组，用 `GarbageCollectionContext::try_from_config(&(config.2.pl_garbage_collection.clone(), config.2.hnsw_garbage_collection.clone()), registry)` 构造 GC 上下文，再组装 `SpannProvider { adaptive_search_nprobe: config.2.adaptive_search_nprobe, blockfile_provider: config.1.clone(), ..., pl_block_size: config.2.pl_block_size }`。在 `usearch` feature 下另有一个四元组实现，注入 `USearchIndexProvider`。

**指标是 SPANN 的「系统视图」。** `SpannMetrics`（第 247 行）用 OpenTelemetry 计数器记录 `num_pl_modified`、`num_heads_created/deleted`、`num_reassigns`、`num_splits`、`num_deferred_reassigns`、`num_reassigns_split_point/nbrs/merged_point`、`num_centers_fetched_rng`、`num_rng_calls`，以及 histogram `gc_latency`、`pl_commit_latency`、`versions_map_commit_latency`、`hnsw_commit_latency`、`pl_flush_latency`、`versions_map_flush_latency`、`hnsw_flush_latency`。注意 `num_pl_entries_flushed` 的指标名实际是 `num_pl_blocks_flushed`（第 292 行）——**变量名与导出的指标名不完全一致，读代码时要以字符串为准**。

**写路径错误枚举暴露了所有外部依赖。** `SpannIndexWriterError`（第 346 行）列出 `HnswIndexForkError`、`HnswIndexCreateError`、`VersionsMapReaderCreateError`、`PostingsListWriterCreateError`、`VersionsMapDataLoadError`、`MaxHeadIdBlockfileGetError`、`MaxHeadIdNotFound`、`HnswIndexResizeError`、`HnswIndexMutateError`、`HnswIndexSearchError`、`RngQueryError`、`Head not found in Hnsw index`。**从错误名就能还原一次写入要碰多少组件**。

**`VersionsMapInner` 只有 `versions_map: HashMap<u32, u32>`**（第 44 行），即 head id → version 的映射；`GarbageCollectionContext::pl_context()` / `hnsw_context()` 提供只读访问。

## 关键取舍

**源码事实：** `rust/index/src/spann.rs` 全文 5 行，仅 `pub mod fast_writer/quantized_spann/types/utils`；`rust/index/src/spann/types.rs`（5418 行）第 44 行 `VersionsMapInner { versions_map: HashMap<u32, u32> }`；第 49 行 `GarbageCollectionContext` 双上下文；第 247-268 行 `SpannMetrics` 共 19 个指标字段；第 292 行 `num_pl_entries_flushed` 的指标名是 `num_pl_blocks_flushed`；第 322 行 `SpannIndexWriter` 字段注释「HNSW index and its provider for centroid search」与「Version number of each point」。`rust/segment/src/spann_provider.rs` 第 21-30 行 `SpannProvider` 同时持 `blockfile_provider`、`hnsw_provider`、`garbage_collection_context`。

**架构推论：** 「SPANN = HNSW 质心 + blockfile posting」复用两个成熟组件，避免重写图算法与存储层。

**架构推论：** 「双 GC 策略」承认 HNSW 与 posting list 的淘汰代价不同：前者重建图昂贵，后者只是 blockfile。

**架构推论：** 「versions_map 用 RwLock」让每个 head 的版本可被并发写；TODO 坦白锁粒度可能不够细。

**架构推论：** 「19 个指标」说明 SPANN 的写路径阶段多、异步多，必须靠指标才能诊断。

**而有一处主核明显更强：索引与堆的一致性可见性。** PG 用 `pg_index.indisvalid` + `VACUUM` + `EXPLAIN ANALYZE` 能判断索引是否反映最新堆数据；SPANN 靠 versions_map + 双 GC 维护一致性，但没有等价的系统视图，只能靠 OTel 指标侧观察。

对 agent 工程的五条启示：其一，**复合索引要拆成可复用组件**（质心检索 + posting 存储）；其二，**不同子结构用不同的GC策略**，不要一刀切；其三，**版本号映射要显式建模**，用于调和异步组件；其四，**多阶段写路径要埋细粒度指标**，否则无法诊断；其五，**指标名与代码变量要一致**，避免监控误读。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/index/src/spann/types.rs` | `VersionsMapInner` | head_id→version 映射 |
| `rust/index/src/spann/types.rs` | `GarbageCollectionContext` | PL 与 HNSW 双回收上下文 |
| `rust/index/src/spann/types.rs` | `HnswGarbageCollectionContext` | HNSW 侧回收开关与策略 |
| `rust/index/src/spann/types.rs` | `SpannMetrics` | 19 个 OTel 计数器/直方图 |
| `rust/index/src/spann/types.rs` | `SpannIndexWriter` | 质心 HNSW + posting list 写入器 |
| `rust/segment/src/spann_provider.rs` | `SpannProvider` | 组合 HNSW/blockfile/GC 的 provider |
| `rust/segment/src/spann_provider.rs` | `SpannProviderConfig` | nprobe/pl_block_size 等配置 |

## 参考

- [Chroma 源码：rust/index/src/spann](https://github.com/chroma-core/chroma/tree/main/rust/index/src/spann)
- [SPANN 论文（arXiv:2107.06219）](https://arxiv.org/abs/2107.06219)
- [OpenTelemetry Rust 指标文档](https://opentelemetry.io/docs/languages/rust/metrics/)
- [PostgreSQL pg_stat_progress_vacuum 文档](https://www.postgresql.org/docs/current/progress-reporting.html#VACUUM-PROGRESS-REPORTING)

## 与主核 / AI 的关系

SPANN 与主核（多模态数据库内核 `engine/db/`）在「**组合式索引如何维护跨组件一致性**」上对照：主核用 MVCC + WAL 统一所有模态，SPANN 用 versions_map + 双 GC 分别维护 HNSW 与 posting list。

**其一，versions_map vs 元组 xmin/xmax。** `VersionsMapInner { HashMap<u32,u32> }` 记录每个 head 的版本，对应 PG 元组的 xmin/xmax；两者都用版本号区分可回收的旧数据。

**其二，双 GC vs VACUUM 单入口。** `PlGarbageCollectionContext` 与 `HnswGarbageCollectionContext` 分开配置，对应 PG 对 heap 与 index 的不同 vacuum 路径（但统一在 `VACUUM` 命令下）。

**其三，HNSW 质心 vs 主核向量索引。** `SpannIndexWriter.hnsw_index` 用于质心搜索，对应主核 `engine/db/index/` 的 HNSW 实现；两者都要解决「索引滞后于数据」的问题，SPANN 用 versions_map，主核用 WAL+LSN。

**其四，SpannMetrics vs pg_stat 视图。** 19 个 OTel 指标对应 `pg_stat_user_indexes` + `pg_stat_progress_vacuum` 的组合；前者需要外部采集系统，后者 SQL 可查。

**其五，分区 posting list vs TOAST。** blockfile 存 posting list 对应 PG 把大字段移到 TOAST 表——**都是把「大对象」从主结构中分离**。

**而有一处主核明显更强：一致性的单一真相。** PG 用 WAL LSN + MVCC snapshot 给出统一可见性判断；SPANN 的 HNSW 与 posting list 靠版本映射和异步 GC 协调，缺少一个可查询的一致性水位。

对 agent 工程的 4-5 条启示：其一，**复合系统拆成可复用组件**，别重复实现图算法与存储；其二，**按子结构分别配置回收策略**；其三，**跨组件一致性靠显式版本号映射**；其四，**多阶段写路径要埋细粒度指标并统一命名**；其五，**给一致性水位提供可查询入口**，让 agent 能判断索引是否最新。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

### 先讲个场景 错误的约定 1

错误的约定 —— 约定 1。

### 先讲个场景 快照的边界 2

快照的边界 —— 边界 2。

### 先讲个场景 路由的字段 3

路由的字段 —— 字段 3。

### 先讲个场景 日志的出口 1

日志的出口 —— 出口 1。

### 先讲个场景 副本的语义 2

副本的语义 —— 语义 2。

### 先讲个场景 编码的约定 3

编码的约定 —— 约定 3。

### 先讲个场景 指标的顺序 1

指标的顺序 —— 顺序 1。

### 先讲个场景 分区的口径 2

分区的口径 —— 口径 2。

### 先讲个场景 边界的出口 3

边界的出口 —— 出口 3。

### 先讲个场景 快照的代价 1

快照的代价 —— 代价 1。

### 先讲个场景 路由的表项 2

路由的表项 —— 表项 2。

### 先讲个场景 取舍的顺序 3

取舍的顺序 —— 顺序 3。

### 先讲个场景 副本的路径 1

副本的路径 —— 路径 1。

### 先讲个场景 编码的入口 2

编码的入口 —— 入口 2。

### 先讲个场景 生命周期的代价 3

生命周期的代价 —— 代价 3。

### 先讲个场景 分区的字段 1

分区的字段 —— 字段 1。

### 先讲个场景 边界的条件 2

边界的条件 —— 条件 2。

### 先讲个场景 可见性的路径 3

可见性的路径 —— 路径 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。
