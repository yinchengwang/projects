---
project: duckdb
feature: join-order
title: DPHyp 连接顺序与过滤下推
page_type: feature
schema_version: 1
refs:
  - path: src/include/duckdb/optimizer/join_order/join_order_optimizer.hpp
    symbols: [JoinOrderOptimizer, Optimize]
  - path: src/optimizer/join_order/join_order_optimizer.cpp
    symbols: [JoinOrderOptimizer, Optimize, MAX_RECURSION_DEPTH]
  - path: src/optimizer/join_order/dphyp_enumerator.cpp
    symbols: [DPHypEnumerator, ResetAfterGraphChange, pairs]
  - path: src/include/duckdb/optimizer/filter_pushdown.hpp
    symbols: [FilterPushdown, Rewrite, PushdownFilter]
---
## 一句话职责

`JoinOrderOptimizer` 把可重排的连接建模成超图，在预算内用 DPHyp 搜索低成本连接顺序，并把过滤条件下推到扫描端。

## 机制是什么

连接顺序优化分三层：`QueryGraphManager.Build` 从逻辑计划里提取「关系节点 + 连接谓词边」，把不可重排的子树单独递归；`CostModel` + `CardinalityEstimator` 给候选连接打分；`PlanEnumerator` 枚举子集并保存最优计划，最后 `Reconstruct` 回逻辑算子树。

`JoinOrderOptimizer::Optimize` 开头有 `if (depth > MAX_RECURSION_DEPTH)`，注释说「Very deep plans will eventually consume quite some stack space / Returning the current plan is always a valid choice」——超过递归深度就放弃优化，返回原计划，保证不会栈溢出。接着 `source_stats` 缺失时创建 `JoinOrderSourceStats`，`query_graph_manager.Build(*this, op)` 返回 `reorderable`。只有 `reorderable` 或「多关系且统计完整」时才进入代价枚举；否则仅初始化 `CardinalityEstimator` 供其它规则使用。

## 怎么实现的

`Optimize`（`:33`）在全是 `INNER`/`CROSS_PRODUCT` 时调用 `cost_model.InitializeRecursiveMemory(context, relation_manager)`，构造 `CardinalityEstimator(query_graph_manager.set_manager, ...predicate_model)` 与 `CostModel(cardinality_estimator)`，再创建 `PlanEnumerator(query_graph_manager, cost_model, query_graph_manager.GetQueryGraphEdges())`。`plan_enumerator.InitLeafPlans()` 建立单关系叶子计划；`SolveJoinOrder()` 成功才把 `GetPlans()` 写回 `query_graph_manager.plans` 并 `Reconstruct(...)`。

`SolveJoinOrder`（`plan_enumerator.cpp`）先读 `ApproximateJoinOrderThresholdSetting`：关系数大于等于阈值就直接走 `SolveJoinOrderApproximately()`（线性化枚举）；否则先试精确 DPHyp（`DPHypEnumerator`）。精确枚举结束后检查 `HasCompletePlan(plans)`；若没找到覆盖全部关系的计划，会激活必要交叉乘积（`ActivateRequiredCrossProducts`）后再解一轮。

预算控制写得很直白（`dphyp_enumerator.cpp`）：`if (pairs >= 10000)` 时注释「when the amount of pairs gets too large we exit the dynamic programming and resort to a greedy algorithm / FIXME: simple heuristic currently」，直接返回 false 让上层切到近似。`ResetAfterGraphChange()` 把 `pairs = 0` 并清空 `neighbor_set_cache`，让激活交叉乘积后的第二轮重新计数。

`FilterPushdown`（`filter_pushdown.hpp`）是另一半：`Rewrite` 遍历计划，`PushdownFilter`、`PushdownJoin`、`PushdownAggregate`、`PushdownProjection` 等按节点类型拆开；`BarrierCanPassThrough`、`ComparesWindowPartitions`、`IsMarkFilter` 等静态判定决定谓词能否越过算子。连接顺序优化把交叉乘积+过滤改写成连接后，过滤下推保证每个谓词尽早作用到 `LogicalGet`。

## 关键取舍

**源码事实：** `src/optimizer/join_order/join_order_optimizer.cpp` 有 `if (depth > MAX_RECURSION_DEPTH)`，注释「Returning the current plan is always a valid choice」；`:72` 创建 `PlanEnumerator(query_graph_manager, cost_model, query_graph_manager.GetQueryGraphEdges())`；`:76` 调 `SolveJoinOrder()`。`src/optimizer/join_order/plan_enumerator.cpp` 在 `NumRelations() >= swap_to_approximate_threshold` 时改走近似；`src/optimizer/join_order/dphyp_enumerator.cpp` 的 `if (pairs >= 10000)` 注释写着「exit the dynamic programming and resort to a greedy algorithm / FIXME: simple heuristic currently」。

**架构推论：** DPHyp 在中小连接图上给出高质量顺序，10,000 pair 的硬预算保证大图不会把优化时间拖爆；关系数阈值则更早切到线性化枚举。**两道保险（深度预算、pair 预算）** 是嵌入式数据库必须做到的可预测性。

**架构推论：** 统计缺失时保留原顺序，宁可不优化也不基于猜测重排；这与主核 `CBO_SMALL_TABLE=64` 的启发式阈值形成对比——主核是小表走索引、大表走顺序扫，DuckDB 是完整代价模型。

**而有一处主核明显更强：决策可解释。** 主核 `exec_explain.c` 会打印 `Decision: seq scan (cost_idx >= cost_seq)` 与两个代价，agent 能直接看到「为什么」；DuckDB 的 `JoinOrderOptimizer` 虽然内部有 `CostModel`，但没有把「为什么选这条连接顺序」暴露成结构化诊断。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/optimizer/join_order/join_order_optimizer.hpp` | `JoinOrderOptimizer` | 连接顺序优化入口 |
| `src/optimizer/join_order/join_order_optimizer.cpp` | `Optimize` | 图构建与计划重建 |
| `src/optimizer/join_order/dphyp_enumerator.cpp` | `DPHypEnumerator` | 精确枚举与 pair 预算 |
| `src/include/duckdb/optimizer/filter_pushdown.hpp` | `FilterPushdown` | 谓词下推 |

## 参考

- [DuckDB 源码：join_order_optimizer.cpp](https://github.com/duckdb/duckdb/blob/main/src/optimizer/join_order/join_order_optimizer.cpp)
- [DuckDB 源码：dphyp_enumerator.cpp](https://github.com/duckdb/duckdb/blob/main/src/optimizer/join_order/dphyp_enumerator.cpp)
- [DuckDB 文档：查询优化](https://duckdb.org/docs/internals/optimizer)
- [DPhyp 论文（arXiv:1606.02817）](https://arxiv.org/abs/1606.02817)

## 与主核 / AI 的关系

主核 `engine/db/` 的连接与访问路径选择是 PG 风格的简化版：`src/index/btree.c` 提供 `btree_search`/`btree_scan`，`src/query/exec_cost.c` 用 `CBO_SMALL_TABLE 64` 与 `CBO_REL_FETCH 1.2` 做「小表走索引、大表走顺序扫」的启发式，`EXPLAIN` 打印两个代价与决策行。DuckDB 的 `JoinOrderOptimizer` 则把整个 FROM 子句转成超图，用 `CardinalityEstimator` + `CostModel` + DPHyp 搜索多表顺序，并在 `pairs >= 10000` 或关系数超阈值时切到贪心。**两者都承认「搜索必须有边界」，但 DuckDB 的边界是显式预算，主核的边界是硬编码阈值。**

PG 的 `pg_statistic` / `pg_stats` 让优化器统计可查；主核的统计主要挂在 `catalog` 元数据上，DuckDB 有 `JoinOrderSourceStats` 与 distinct-count 候选取样。DuckDB 在主核明显更强的一点之外也有短板：它没有把「为什么选这条连接顺序」暴露成 `EXPLAIN` 里的结构化理由，而主核至少打印 `Decision: seq scan (cost_idx >= cost_seq)` 让用户能追问。

对 agent 工程最直接的价值有五条。其一，**任何搜索都要有预算**：DPHyp 的 10,000 pair 与 `MAX_RECURSION_DEPTH` 是双重保险。其二，**超预算要有明确降级路径**：精确枚举失败就切贪心，agent 的 tool 规划也应从全局搜索退到局部贪心。其三，**统计缺失时保留原计划**：DuckDB 宁可不优化也不基于猜测重排。其四，**决策要留可查询理由**：主核 `EXPLAIN` 的 `Decision:` 行值得 agent 借鉴。其五，**多表规划别退化成贪心而不自知**：要有日志说明「这次是近似」，让 agent 能解释质量差异。
