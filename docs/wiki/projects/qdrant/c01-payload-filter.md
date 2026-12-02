---
project: qdrant
feature: payload-filter
title: Payload 索引与过滤计划
page_type: feature
schema_version: 1
refs:
  - path: lib/segment/src/index/struct_payload_index/mod.rs
    symbols: [StructPayloadIndex]
  - path: lib/segment/src/index/query_optimization/optimized_filter.rs
    symbols: [OptimizedFilter, CHECK_BATCH_SIZE, ordered_by_estimations]
  - path: lib/segment/src/index/query_optimization/clause_order.rs
    symbols: [ClauseOrder, by_rejection]
---
## 一句话职责

把 payload 过滤条件按基数估计排好顺序，并在冷索引场景下批量预取匹配点，避免逐点随机 IO。

## 机制是什么

qdrant 的 payload 过滤有「建索引」与「查索引」两层。`StructPayloadIndex`（`struct_payload_index/mod.rs`，427 行）是 segment 上的结构索引：持有 `payload`（`PayloadStorageEnum`）、`id_tracker`（用于 `has_id` 与基数估计）、`vector_storages`（用于 `has_vector`）、`field_indexes: IndexesMap`，以及 `PayloadConfig` 与持久化 `path`。字段索引的具体形态由 `IndexSelector` 按 schema 选（bool / map / numeric / geo / full-text 等），appendable 与 immutable segment 用不同的 `StorageType`（`Appendable` / `NonAppendable`）。

另一层是查询优化。`OptimizedFilter`（`optimized_filter.rs`，540 行）把一个 Filter 拆成四组：`should`（至少一个匹配）、`min_should`（至少 N 个匹配）、`must`（全部匹配）、`must_not`（全部不匹配）。它不做「先算全量交集」的朴素做法，而是：

- **`ordered_by_estimations`**：用各 clause 的 `CardinalityEstimation.exp`（估计命中数）与 `total` 算命中率，交给 `ClauseOrder::by_rejection` 决定先查哪一侧；
- **`into_matches`**：若 `reads_cold_index()` 为真（有条件读冷磁盘索引），**先批量收集全部匹配**，按 `CHECK_BATCH_SIZE = 1024` 一组调用 `check_batched` 让索引预取；否则逐点惰性过滤；
- **`resolve_filter`**（`resolve_filter.rs`）：把 filter 预先解析成 `ResolvedPoints`（bitset 或排序列表），让多个搜索共享——docstring 说这是为了「several searches check a point with a bit test or a binary search instead of the filter itself」。

**核心取舍是「代价模型」**：`resolve_for_query_vectors` 用 `materialization_cost` 与 `worth_sharing` 比较，只有当物化比「每个查询向量重复检查」更便宜时才物化；已经有 `ResolvedPoints` 的 filter 永不二次物化（注释说明代价模型把所有检查算成同价，看不到 resolved 已很便宜）。

## 怎么实现的

**`ClauseOrder::by_rejection` 的公式**（`clause_order.rs`，66 行）是整页最精巧的 15 行：

```rust
let rank = |side: Side| {
    if side.conditions == 0 { return 0.0; }
    side.conditions as f64 / (1.0 - side.passing.clamp(0.0, 1.0))
};
if rank(should) < rank(must) { ShouldFirst } else { MustFirst }
```

`Side` 有两个字段：`conditions`（条件数，代表成本）与 `passing`（估计通过比例）。rank = 成本 / 拒绝率，即「每拒绝一个点要花多少条件检查」——选 rank 小的一侧先查。注释说「For independent sides, this order checks the fewest conditions per point」。测试 `selective_side_first` 给了三组例子：1 个 must 通过 1% vs 2 个 should 通过 75% → MustFirst；2 个 should 通过 2% vs 1 个 must 通过 90% → ShouldFirst。

**`check_infallible` / `check` 的顺序**：`ShouldFirst` 时先 `check_should_side` 再 `check_must_side`，用 `&&` 短路——若 should 已拒绝就不做 must。批量版 `check_batched` 对 `Select::Matches` 用 `select_must_side` 与 `select_should_side` 顺序裁剪 `ids` 切片（`&mut ids[..n]`），把已淘汰的点从后续阶段移除。

**`collect_matches`** 每次取 1024 个 id，`check_batched(..., Select::Matches, Rest::Discard)` 返回命中数，把命中段 `&batch[..matched_in_batch]` 追加到结果；`first` 参数让收集达到上限就停。docstring 明确「Within a batch, matches can come out in a different order than the input」——批量路径不保序，调用方不能依赖顺序。

**`ResolveFilter::PointSetContext::by_density`** 按命中密度决定用 bitset 还是排序列表：高密用位图（位测试 O(1)），低密用列表（二分查找）。

## 关键取舍

**源码事实：** `lib/segment/src/index/query_optimization/clause_order.rs`（66 行）的 `by_rejection` 用 `conditions / (1 - passing)` 排名，注释「For independent sides, this order checks the fewest conditions per point」；`optimized_filter.rs`（540 行）的 `CHECK_BATCH_SIZE = 1024`，docstring 解释「Large enough for on-disk indexes to overlap the reads of one batch」，且「Within a batch, matches can come out in a different order than the input」；`resolve_filter.rs` 的 docstring 说预解析的目的是「a bit test or a binary search instead of the filter itself」，`resolve_for_query_vectors` 用 `materialization_cost` 与 `worth_sharing` 做成本比较。

**架构推论：** 「按拒绝率排序」是**代价模型驱动的过滤规划**，等价于数据库 optimizer 的 selectivity 估算——**先做最有选择性的条件**。

**架构推论：** 「冷索引批量预取」把**随机 IO 变成批量 IO**：1024 个 id 一组让磁盘索引预读，是以「不保序」换吞吐。

**架构推论：** 「物化共享」是**一次计算多次使用**：批量查询里同一个 filter 在多个段/查询向量间复用 bitset，摊薄成本。

**架构推论：** 「resolved 不再二次物化」说明**代价模型要能识别自己产生的数据结构**，否则会对廉价结构重复付费。

**而有一处主核明显更强：「执行计划要能被解释」。** PG 有 `EXPLAIN ANALYZE` 展示 filter 的顺序、估计行数与实际行数；qdrant 的 `ClauseOrder` / `CardinalityEstimation` 是内部决策，没有对外展示——**「为什么先查这个条件、估计准不准」在主核里可查，在 qdrant 里只能读代码推断。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/segment/src/index/struct_payload_index/mod.rs` | `StructPayloadIndex` | 字段索引容器（427 行） |
| `lib/segment/src/index/query_optimization/optimized_filter.rs` | `OptimizedFilter` | 四组条件与批量检查 |
| `lib/segment/src/index/query_optimization/optimized_filter.rs` | `CHECK_BATCH_SIZE` | 冷索引批量大小 1024 |
| `lib/segment/src/index/query_optimization/clause_order.rs` | `ClauseOrder` / `by_rejection` | 按拒绝率排序 |
| `lib/segment/src/index/query_optimization/resolve_filter.rs` | `resolve_filter` | filter 物化为 bitset/列表 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [Qdrant 文档：过滤](https://qdrant.tech/documentation/concepts/filtering/)
- [PostgreSQL `EXPLAIN ANALYZE` 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

Payload 过滤对应主核的**查询规划器与谓词下推**。

**`CardinalityEstimation` + `by_rejection`** 精确对应 PG planner 的 selectivity 估算与 join order 选择：`conditions / (1 - passing)` 就是「每过滤掉一行的成本」，与 PG 按 selectivity 排 join 顺序同理。

**`CHECK_BATCH_SIZE = 1024` 的批量预取**对应 PG 的 `Bitmap Heap Scan`：先用 bitmap index scan 收集所有匹配 TID，再按块顺序回表——两者都把随机 IO 转成批量顺序 IO。

**`resolve_filter` 物化为 bitset / 列表**对应 PG 的 `Bitmapset` 与 `TIDBitmap`——**用位图表示匹配集合，供上层复用**。

**`reads_cold_index()` 分支**对应 PG 的 `EXPLAIN (BUFFERS)` 里 shared/local/temp hit/read 的区分：planner 知道数据冷热，选择不同执行策略。

**「执行计划不可观测」的差距**对应 PG 的 `EXPLAIN ANALYZE` 估计 vs 实际行数——**「规划器的选择是否正确」在主核里可验证，在 qdrant 里不可见。**

对 agent 工程最直接的价值有五条。其一，**「代价模型驱动顺序」**——agent 的多条件过滤要按选择性排序，别按书写顺序。其二，**「冷数据批量化」**——agent 访问慢速存储要批量预取，接受不保序换吞吐。其三，**「物化共享」**——agent 的重复过滤要缓存匹配集合。其四，**「代价模型要认识自己的产物」**——agent 已优化的结构别再次优化。其五，**「规划决策要可解释」**——agent 的过滤/检索顺序要能输出「为什么」。
