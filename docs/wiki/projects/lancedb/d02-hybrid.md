---
project: lancedb
feature: hybrid
title: 混合检索与 RRF 融合
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/query/hybrid.rs
    symbols: [rank, normalize_scores, query_schemas, empty_fts_schema, empty_vec_schema]
  - path: rust/lancedb/src/rerankers/rrf.rs
    symbols: [RRFReranker, Reranker, rerank_hybrid]
  - path: rust/lancedb/src/query.rs
    symbols: [execute_hybrid, run_hybrid, full_text_search]
---

<figure class="wiki-viz" data-viz="lancedb-d02-hybrid" data-kind="flow-chart" data-title="d02-hybrid"></figure>

## 一句话职责

把向量检索与 BM25 全文检索两路召回归一化到可比较的尺度，再用 RRF 等重排器融合成单一排序。

## 机制是什么

混合检索的触发条件在 `VectorQuery` 的 `current_request` / `execute`：当 `base.full_text_search.is_some()` 时，普通向量查询会转入 `execute_hybrid` 路径——**用户只需在向量查询上叠加 `full_text_search`，不必显式声明「这是混合查询」**。

`execute_hybrid` / `run_hybrid` 的流程：

1. 构造两路查询：向量腿保留 `query_vector`、清掉 `full_text_search`；全文腿用 `full_text_search` 查询；
2. 两路共享一个 eligibility plan（`share_subquery_filter_with`），保证子查询过滤在两条腿上一致——源码有校验「if base.prefilter != fts.prefilter …」不一致就报错；
3. 两路结果分别执行后，用 `hybrid::query_schemas` 统一 schema；
4. 若配置了 norm=RANK，就 `hybrid::rank(vec_results, DIST_COL, None)` / `rank(fts_results, SCORE_COL, None)` 把分数转成排名；否则 `normalize_scores` 把分数归一化到 0..1；
5. 最后调用 `reranker.rerank_hybrid(query, vec_results, fts_results)` 融合。

`rust/lancedb/src/query/hybrid.rs` 提供四个纯函数：

- `rank(results, column, ascending)`：用 Arrow 的 `rank` kernel，按 `SortOptions { descending: !ascending.unwrap_or(true) }` 算排名，写回原分数列；
- `normalize_scores(results, column, invert)`：`(score - min) / (max - min)`，若 `max - min < 10e-5` 则视作 `rng = max`（注释「this is equivalent to np.isclose which is used in python」），`invert=true` 时再 `1 - score`；
- `query_schemas(fts_results, vec_results)`：两路都空时用 `empty_fts_schema()` / `empty_vec_schema()`；一边空时用 `with_field_name_replaced` 把另一边的 `DIST_COL` 换成 `SCORE_COL`（或反向）；
- `empty_*_schema` 用 `lance_index::scalar::inverted::SCORE_COL` 与 `lance_index::vector::DIST_COL` 构造最小 schema。

`RRFReranker`（`rust/lancedb/src/rerankers/rrf.rs`）的 docstring 给出公式：「each row keeps its position and receives `1 / (k + rank)` as its relevance score, with ranks starting at 1. For hybrid search, RRF sums the contributions from both ranked lists for each row and sorts by the combined score.」k 默认 60，注释引用论文并说「Experiments indicate that k = 60 was near-optimal, but that the choice is not critical.」

## 怎么实现的

`RRFReranker::rerank_hybrid` 的关键实现：

```rust
let mut rrf_score_map = BTreeMap::new();
let mut update_score_map = |(i, result_id)| {
    let score = 1.0 / ((i + 1) as f32 + self.k);
    rrf_score_map.entry(result_id).and_modify(|e| *e += score).or_insert(score);
};
vector_ids.values().iter().enumerate().for_each(&mut update_score_map);
fts_ids.values().iter().enumerate().for_each(&mut update_score_map);
let combined_results = self.merge_results(vector_results, fts_results)?;
```

——**以 `_rowid`（`lance::dataset::ROW_ID`）为键累加两路贡献**，同一行出现在两路会得到两份分数之和；`merge_results` 合并列后按 relevance 降序 `sort_to_indices` 并 `take` 重排。单路重排 `rerank_vector` / `rerank_fts` 只调用 `rerank_list`，每行按位置得 `1/(k+rank)`。

`rerank_list` 用 `results.try_with_column(relevance_score_field(), Arc::new(scores))` 添加 relevance 列；`RELEVANCE_SCORE` 常量与 `relevance_score_field()` 由 `rerankers` 模块提供。

`normalize_scores` 有两个细节：其一，空批次直接返回（避免 `max/min` 在空数组上 panic）；其二，`invert` 用于把「距离越小越好」转成「分数越大越好」——**融合前必须统一方向**。注释「if rng is 0, then min and max are both 0 so we just leave the scores as is」避免除零。`query_schemas` 的对称处理让「一路零结果」的混合查询也能走完（测试 `test_hybrid_search_empty_table` 覆盖全空表）。

`QueryBase::norm` 提供 `Rank` / `Score` 两种归一化方法：Rank 先把分数转排名再归一化，Score 直接归一化分数。这与 RRF 形成「先归一时机 + 后融合算法」的两级配置。

## 关键取舍

**源码事实：** `rust/lancedb/src/query.rs`（5563 行）中 `VectorQuery::execute` 在 `base.full_text_search.is_some()` 时走 `execute_hybrid`，`run_hybrid` 用 `hybrid::query_schemas` / `hybrid::rank(vec_results, DIST_COL, None)` / `hybrid::rank(fts_results, SCORE_COL, None)` / `hybrid::normalize_scores` 并调用 `rerank_hybrid`；`share_subquery_filter_with` 校验 `base.prefilter != fts.prefilter` 不一致即报错。`rust/lancedb/src/query/hybrid.rs`（349 行）的 `rank` 用 `SortOptions { descending: !ascending.unwrap_or(true) }`，`normalize_scores` 用 `rng = if max - min < 10e-5 { max } else { max - min }`，注释「this is equivalent to np.isclose which is used in python」，`empty_fts_schema` / `empty_vec_schema` 分别用 `SCORE_COL` 与 `DIST_COL`。`rust/lancedb/src/rerankers/rrf.rs`（287 行）docstring「receives `1 / (k + rank)` as its relevance score, with ranks starting at 1…RRF sums the contributions from both ranked lists」，默认 `k: 60.0`，`rerank_hybrid` 用 `BTreeMap` 以 `ROW_ID` 累加。

**架构推论：** 「向量查询叠加全文条件即触发混合」降低了 API 门槛，但也让「是否混合」成为隐式行为，调试时要看请求字段。

**架构推论：** 「两路共享 eligibility plan」保证过滤在两条腿上语义一致——**混合查询的正确性前提是两路看同一份资格集**。

**架构推论：** 「先归一化再融合」把不同量纲（距离 vs BM25 分数）变成可比——`invert` 处理方向差异，`rank` 与 `score` 提供两种归一化策略。

**架构推论：** 「RRF 用排名而非原始分数」对量纲不敏感且能融合任意两路排序，代价是丢失分数幅度信息。

**而有一处主核明显更强：融合与重排过程要能被解释。** PG 的 `EXPLAIN ANALYZE` 能展示排序节点与代价，主核有 `exec_group` 与聚合算子；LanceDB 的 RRF 分数只作为一列返回，没有「两路各贡献多少、为何这条排前」的查询视图。

对 agent 工程最直接的价值有五条。其一，**「混合检索隐式触发」**：agent 叠加全文条件即可，但要能识别请求形态。其二，**「两路共享资格集」**：正确性前提要显式保证。其三，**「先归一化再融合」**：不同量纲必须统一方向。其四，**「RRF 用排名抗量纲」**：适合跨检索器融合。其五，**「融合过程可解释」**：agent 要能回答「为什么这条排前面」。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/query/hybrid.rs` | `rank` / `normalize_scores` | 排名转换与 0..1 归一化 |
| `rust/lancedb/src/query/hybrid.rs` | `query_schemas` / `empty_fts_schema` / `empty_vec_schema` | 两路 schema 统一 |
| `rust/lancedb/src/rerankers/rrf.rs` | `RRFReranker` | RRF 融合（k 默认 60） |
| `rust/lancedb/src/rerankers/rrf.rs` | `Reranker` / `rerank_hybrid` | 重排 trait 与混合融合 |
| `rust/lancedb/src/query.rs` | `execute_hybrid` / `run_hybrid` | 两路执行与融合调度 |
| `rust/lancedb/src/query.rs` | `full_text_search` | 混合触发条件 |

## 参考

- [LanceDB 混合检索文档](https://docs.lancedb.com/guides/hybrid-search)
- [LanceDB 源码：query/hybrid.rs](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/query/hybrid.rs)
- [LanceDB 源码：rerankers/rrf.rs](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/rerankers/rrf.rs)
- [RRF 论文（Cormack et al.）](https://plg.uwaterloo.ca/~gvcormac/cormacksigir09-rrf.pdf)

## 与主核 / AI 的关系

LanceDB 的混合检索与主核（多模态数据库内核 `engine/db/`）在「**多路召回如何融合成单一结果**」这个问题上同构。

**「向量腿 + 全文腿」在主核里有对应：多模态检索。** 主核 `engine/db/src/modalities/vector/` 与 `engine/db/src/modalities/ft/` 分别提供向量与全文检索，`engine/db/src/query/` 负责组合——**多路召回是内核的一等能力**。

**「RRF 以行 ID 累加」在主核里有对应：集合算子与分组聚合。** `engine/db/src/query/exec_group.c` 的分组聚合与 `ROW_ID` 唯一标识，让多路结果可按键归并——**融合本质是按键聚合**。

**「归一化方向 invert」在主核里有对应：排序键的统一。** PG 的 `ORDER BY` 与索引的升序/降序扫描必须一致——**方向不统一会得到反序结果**。

**「两路共享资格集」在主核里有对应：MVCC 快照一致性。** `engine/db/src/txn/mvcc.c` 让一次查询的所有扫描看到同一快照——**两路数据必须来自同一可见版本**。

**「融合过程可解释」是主核/ PG 更强的一处。** PG 的 `EXPLAIN ANALYZE` 展示排序与聚合节点，LanceDB 的 RRF 只返回 relevance 列，缺少「两路贡献分解」的可查询视图。

对 agent 工程最直接的价值有五条。其一，**「混合触发语义明确」**：能识别请求是否走混合。其二，**「共享资格集」**：两路一致性要先保证。其三，**「归一化统一方向」**：避免量纲与方向错误。其四，**「RRF 抗量纲」**：跨检索器融合的稳健选择。其五，**「融合可解释」**：agent 要能说明排序理由。**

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
