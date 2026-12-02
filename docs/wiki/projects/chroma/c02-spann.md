---
project: chroma
feature: spann
title: SPANN 分区索引与回收上下文
page_type: feature
schema_version: 1
refs:
  - path: rust/index/src/spann/types.rs
    symbols: [GarbageCollectionContext, SpannMetrics, VersionsMapInner, HnswGarbageCollectionContext]
  - path: rust/segment/src/spann_provider.rs
    symbols: [SpannProvider, HnswIndexProvider, BlockfileProvider, SpannProviderConfig]
---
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
