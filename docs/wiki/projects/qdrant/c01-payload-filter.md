---
project: qdrant
feature: payload-filter
title: Payload 索引与过滤计划
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/index/struct_payload_index/mod.rs
    symbols: [StructPayloadIndex]
  - path: lib/segment/src/index/query_optimization/optimized_filter.rs
    symbols: [OptimizedFilter, CHECK_BATCH_SIZE, ordered_by_estimations]
  - path: lib/segment/src/index/query_optimization/clause_order.rs
    symbols: [ClauseOrder, by_rejection]
---

<figure class="wiki-viz" data-viz="qdrant-c01-payload-filter" data-kind="flow-chart" data-title="Qdrant Payload 索引与过滤计划：基数估计、拒绝率排名与批量预取"></figure>

## 一句话职责

把 payload 过滤条件按基数估计排好顺序，并在冷索引场景下批量预取匹配点，避免逐点随机 IO。

## 机制是什么

qdrant 的 payload 过滤有「建索引」与「查索引」两层。`StructPayloadIndex`（`struct_payload_index/mod.rs`，427 行）是 segment 上的结构索引：持有 `payload`（`PayloadStorageEnum`）、`id_tracker`（用于 `has_id` 与基数估计）、`vector_storages`（用于 `has_vector`）、`field_indexes: IndexesMap`，以及 `PayloadConfig` 与持久化 `path`。字段索引的具体形态由 `IndexSelector` 按 schema 选（bool / map / numeric / geo / full-text 等），appendable 与 immutable segment 用不同的 `StorageType`（`Appendable` / `NonAppendable`）。

另一层是查询优化。`OptimizedFilter`（`optimized_filter.rs`，540 行）把一个 Filter 拆成四组：`should`（至少一个匹配）、`min_should`（至少 N 个匹配）、`must`（全部匹配）、`must_not`（全部不匹配）。它不做「先算全量交集」的朴素做法，而是：

- **`ordered_by_estimations`**：用各 clause 的 `CardinalityEstimation.exp`（估计命中数）与 `total` 算命中率，交给 `ClauseOrder::by_rejection` 决定先查哪一侧；
- **`into_matches`**：若 `reads_cold_index()` 为真（有条件读冷磁盘索引），**先批量收集全部匹配**，按 `CHECK_BATCH_SIZE = 1024` 一组调用 `check_batched` 让索引预取；否则逐点惰性过滤；
- **`resolve_filter`**（`resolve_filter.rs`）：把 filter 预先解析成 `ResolvedPoints`（bitset 或排序列表），让多个搜索共享——docstring 说这是为了「several searches check a point with a bit test or a binary search instead of the filter itself」。

**核心取舍是「代价模型」**：`resolve_for_query_vectors` 用 `materialization_cost` 与 `worth_sharing` 比较，只有当物化比「每个查询向量重复检查」更便宜时才物化；已经有 `ResolvedPoints` 的 filter 永不二次物化（注释说明代价模型把所有检查算成同价，看不到 resolved 已很便宜）。

### 为什么用拒绝率而不是命中率

你关心的是「哪些点该被踢掉」—— 拒绝率高的条件先查，能最快缩小候选。

### 为什么代价模型把所有检查算成同价

算不出每条件真实代价 —— 只能按数量估。

### 为什么条件顺序会影响成本

短路求值：先查的条件决定后面还做不做 —— 顺序就是成本。

### 为什么是「每拒绝一个点的成本」

每个点都要付前面条件的成本 —— 用拒绝率摊薄它。

### 为什么算乘法而不是全扫

物化代价与重复检查数比较 —— 只有当摊薄后 cheaper 才物化。

### 为什么需要 PointSetContext

不同搜索的计数上下文不同 —— 由它归一。

### 为什么 read 与 write 分路径

冷索引读要预取、热索引不需要 —— 按 reads_cold_index 分叉。

### 为什么代价是 f64

条件数与通过率相乘 —— 用浮点算比例。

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

### 为什么解析成 ResolvedPoints

多个搜索共享：位测试或二分查找替代 filter 本身 —— 更便宜。

### 为什么缓存 ResolvedPoints

解析一次供多次搜索 —— 位测试比跑 filter 便宜。

### 为什么 check_batched 用切片

&mut ids[..n] 原地裁剪 —— 少分配。

### 为什么提供 first

调用方只要前几条命中 —— 不必收集全部。

### 为什么估计是近似

基数估计本来就是近似 —— 顺序错了只是慢些。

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

## 先讲个场景

### 场景一：先查哪一侧

一个必须条件通过 1%、两个可选条件各通过 75% —— 先查拒绝率高的那侧，平均每次拒绝要的条件检查更少。

### 场景二：冷索引批量预取

reads_cold_index 为真时先批量收集全部匹配 —— 1024 一组调用 check_batched，避免逐点随机 IO。

### 场景三：物化还是逐点检查

materialization_cost 与 worth_sharing 比较 —— 只有当物化比每个查询向量重复检查更便宜时才物化。

### 场景四：有序条件

ordered_by_estimations 用 CardinalityEstimation.exp 与 total 算命中率 —— 交给 by_rejection 决定顺序。

### 场景五：读冷磁盘索引

reads_cold_index 为真说明有条件读冷磁盘索引 —— 先收集再预取；否则逐点惰性过滤。

### 场景六：多个搜索共享物化结果

resolve_filter 把 filter 预先解析成 ResolvedPoints —— 多个搜索共用一个位图或排序列表。

### 场景七：by_rejection 的例子

两个 should 各通过 2% 对一个 must 通过 90% → ShouldFirst；一个 must 通过 1% 对两个 should 各通过 75% → MustFirst。

### 场景八：冷索引与热索引

热索引走惰性过滤就够；冷索引条件读盘，才值得先批量收集。

## 数据结构长什么样

### StructPayloadIndex 的字段

payload（PayloadStorageEnum）、id_tracker（用于 has_id 与基数估计）、vector_storages（用于 has_vector）、field_indexes: IndexesMap、PayloadConfig、持久化 path。

### OptimizedFilter 的四组条件

should（至少一个匹配）、min_should（至少 N 个匹配）、must（全部匹配）、must_not（全部不匹配）—— 与 Filter 的结构一致。

### Side：成本与通过率

conditions（条件数，代表成本）、passing（估计通过比例）—— by_rejection 的两个输入。

### CHECK_BATCH_SIZE

常量 1024 —— 批量预取时每组的 id 数。

### ResolvedPoints 的两种形态

bitset 或排序列表 —— 由 PointSetContext::by_density 按命中密度决定：高密用位图（位测试 O(1)），低密用列表（二分查找）。

### 字段索引的形态

由 IndexSelector 按 schema 选：bool、map、numeric、geo、full-text —— appendable 与 immutable segment 用不同的 StorageType（Appendable / NonAppendable）。

### Filter 的四组条件

should、min_should、must、must_not —— OptimizedFilter 与 Filter 同样四组。

### CardinalityEstimation

exp 是估计命中数、total 是总数 —— 两者之比就是命中率。

### IndexesMap 的键

field index 按字段名索引 —— field_indexes 是 IndexesMap。

### ResolvedPoints 的 PointSetContext

by_density 按命中密度选形态 —— 位图或列表。

### StorageType 的取值

Appendable 与 NonAppendable —— 与段的类型对应。

### Select / Rest 枚举

Select::Matches 与 Rest::Discard —— check_batched 的两个选择参数。

### payload 的存储枚举

PayloadStorageEnum —— 载荷的存储后端（内存或 mmap 等）。

### 基数估计的来源

id_tracker 持有各条件可估计的命中总数 —— 条件估计就来自它。

### must_not 的位置

must_not 是「全部不匹配」—— 与 must 相反，同样出现在四组里。

### Filter 与 OptimizedFilter 的关系

OptimizedFilter 是 Filter 的可执行版本 —— 带排好序的条件与估计。

### 字段索引的形态

IndexSelector 按 schema 选：bool、map、numeric、geo、full-text —— 每种字段有对应的索引。

### 三种估计

CardinalityEstimation.exp、total 与 passing —— 命中率由前两者算。

### Side 的构造

Side 只有两个字段 —— 通过率被 clamp 到 0 到 1。

### 三种搜索共享的东西

ResolvedPoints 可以给多个搜索共享 —— 位图或列表。

### Filter 在库里是什么形状

四组条件数组 —— OptimizedFilter 把每组按顺序排好。

### StructPayloadIndex 的行数

427 行 —— 段上的结构索引。OptimizedFilter 540 行、by_rejection 的 clause_order.rs 66 行。

### 字段索引的类型

bool、map、numeric、geo、full-text —— 名字对应不同类型。

### ResolvedPoints 的两个变体

位图与排序列表 —— 由 by_density 决定，高密用位图、低密用列表。

### check 的两条路

check_infallible 与 check —— 一个不会失败、一个可能。

### must_not 的裁剪

全部不匹配的条件与 must 相反 —— 同样在四组里。

### 两种要读的索引

热的（内存）与冷的（磁盘）—— reads_cold_index 判断。

### 为什么 Side 用 f64

rank 用 f64 算 —— passing 是估计比例。

### 代价模型的两种检查价

代码里把所有检查算成同价 —— 这是模型简化。

### 列表的排序键

排序列表按什么排 —— 通常是点编号升序。


### 结构小结

段上的结构索引与过滤计划的中间表示 —— 数据结构就围着「条件怎么排序、候选怎么存」转。


### 为什么 ResolvedPoints 不是必须的

只在物化划算时出现 —— 默认是逐点惰性过滤。

## 一次操作里数据怎么变

### 一次 by_rejection 的排名

rank = conditions / (1.0 - passing.clamp(0.0, 1.0))，conditions 为 0 时返回 0.0；rank(should) < rank(must) 选 ShouldFirst，否则 MustFirst —— 测试 selectives_side_first 有例子。

### 一次 check 的顺序

ShouldFirst 时先 check_should_side 再 check_must_side，用 && 短路 —— should 已拒绝就不做 must。

### 一次 check_batched

对 Select::Matches 用 select_must_side 与 select_should_side 顺序裁剪 ids 切片（&mut ids[..n]），把已淘汰的点从后续阶段移除。

### 一次 collect_matches

每次取 1024 个 id 调 check_batched(..., Select::Matches, Rest::Discard) 返回命中数，把命中段 &batch[..matched_in_batch] 追加到结果；first 参数让收集到上限就停。

### 一次 resolve_for_query_vectors

比较 materialization_cost 与 worth_sharing：物化更便宜才做 —— 已有 ResolvedPoints 的 filter 永不二次物化。

### 一次 resolve_filter

把 filter 预先解析成 ResolvedPoints —— docstring 说这样做是为了 several searches check a point with a bit test or a binary search instead of the filter itself。

### 一次 select_must_side

用 must 侧的条件裁剪 ids 切片 —— 已淘汰的点从后续阶段移除。

### 一次 select_should_side

接着用 should 侧的条件继续裁剪 —— 两侧顺序由 by_rejection 定。

### 一次 first 参数

collect_matches 的 first 让收集到上限就停 —— 不必收全部。

### 一次 matched_in_batch

check_batched 返回命中数，取 &batch[..matched_in_batch] 追加 —— 命中都在前缀。

### 一次 check 的短路

&& 短路：should 被拒就不调 must —— 与批量版的裁剪等价。

### 一次 read_cold_index 的评估

读它一次，决定走批量还是惰性 —— 路径在 into_matches 里分叉。

### 一次 select 的结果

裁剪后的 ids 切片 —— 后续阶段只看剩下的点。

### 一次 by_density 的阈值

高低密度各走一套：位图或列表 —— 由命中密度决定。

### 一次 check_batched 的 Select 参数

Select::Matches 表示只返回匹配点 —— Rest::Discard 表示剩下的丢弃。

### 一次 collect 的批次

每批 1024 个 id，配合 check_batched —— 批量预取的粒度。

### 一次 上限

first 参数让收集到上限就停 —— 不必处理全部。

### 一次热点

热路径里按条件顺序裁剪 —— 每裁剪一步候选就少一点。

### 一次复用

同一个 ResolvedPoints 给多个查询向量 —— 物化结果的共享。

### 一次 order 的传递

by_rejection 的结果被 check 与 check_batched 共用 —— 顺序一致。

### 一次 sort 后的估算

ordered_by_estimations 对每组条件排序 —— 按 exp 与 total 算。

### 一次画面

resolve_filter 把 filter 解析成 ResolvedPoints —— 一次解析、多次复用。

### 一次命中的输出

collect_matches 返回命中的 id 列表 —— 顺序不保证。

### 一次池化

by_density 的阈值决定位图还是列表 —— 一个参数。

### 一次短路

&& 短路让被拒的 should 省掉整个 must 侧 —— 与批量版裁剪等价。

### 一次夹紧

passing.clamp(0.0, 1.0) —— 保证拒绝率非负。

### 一次排序后的条件

条件按「每拒绝一个点的成本」从小到大 —— 这就是 by_rejection。

## 边界与常见误解

- 「先算全量交集」：不，按拒绝率排顺序、按需批量或惰性，不做朴素交集。
- 「rank 与条件数成正比就行」：不对，还有拒绝率：conditions / (1 - passing) 才是每拒绝一个点的成本。
- 「批量路径保持输入顺序」：docstring：Within a batch, matches can come out in a different order than the input —— 不要依赖顺序。
- 「物化总是划算」：只在物化比每个查询向量重复检查便宜时才物化，还要看 worth_sharing。
- 「已有 ResolvedPoints 会再物化」：永不 —— 代价模型把所有检查算成同价，看不到 resolved 已很便宜。
- 「by_density 只是装饰」：它决定 bitset 还是排序列表 —— 高密位图、低密列表。
- 「冷索引与热索引同路径」：冷索引先批量收集匹配（预取），否则逐点惰性过滤。
- 「StorageType 对 appendable 与 immutable 一样」：用不同 StorageType：Appendable 与 NonAppendable。
- 「CHECK_BATCH_SIZE 可随便改」：1024 是预取粒度 —— 改小预取不够、改大内存压力大。

- 为什么批量会乱序：预取与并行导致命中顺序与输入不同 —— docstring 已声明。
- 为什么先裁剪再检查：把已淘汰的点从后续阶段移除 —— 少做条件检查。

- 为什么是 by_rejection 而不是 by_selectivity：两者是一体两面 —— 拒绝率高就是选择性好。
- 估计不准怎么办：估计只是启发式 —— 顺序错了也只是多几次条件检查。
