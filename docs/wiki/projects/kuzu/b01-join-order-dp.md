---
project: kuzu
feature: join-order-dp
title: 因子分解感知的连接顺序动态规划
page_type: feature
schema_version: 1
refs:
  - path: src/include/planner/subplans_table.h
    symbols: [SubgraphPlans, MAX_LEVEL_TO_PLAN_EXACTLY, encodePlan, MAX_NUM_PLANS]
  - path: src/include/planner/join_order/cardinality_estimator.h
    symbols: [CardinalityEstimator, estimateHashJoin, getExtensionRate]
  - path: src/include/planner/join_order/cost_model.h
    symbols: [CostModel, computeExtendCost, computeHashJoinCost]
  - path: src/include/planner/join_order/join_plan_solver.h
    symbols: [JoinPlanSolver, solve, solveMultiwayJoinTreeNode]
---
## 一句话职责

在因子分解感知的动态规划里枚举子图连接顺序，为每个子图保留多套不同输出结构的候选计划并按代价选优。

## 机制是什么

Kùzu 的连接顺序不是一条贪心路径，而是一张按子图层级展开的 DP 表。`SubPlansTable` 里的 `MAX_LEVEL_TO_PLAN_EXACTLY = 7` 给出精确枚举的阈值；`SubgraphPlans` 为每个子图保留最多 `MAX_NUM_PLANS = 10` 套计划，而不是传统 DP 只留一套最优方案。

头文件注释用三角形加一条出边的例子解释了原因：`MATCH (a)->(b)->(c), (a)->(c), (c)->(d)`，在层级 3 对子图 `abc`，若忽略因子分解结构，三种相交于 a/b/c 的计划会被当作同质方案只留一个；但到了层级 4 对 `abcd`，相交于 c 的计划因为还要继续 flatten 并 extend 到 d 会更差。**所以「最优子结构」在因子分解世界里不成立，必须按结构保留多套。**

`SubgraphPlans::encodePlan` 用bitset 只编码当前子图涉及节点的 flat 信息，以此平衡计算时间；`encodedPlan2PlanIdx` 把编码映射到计划下标，`maxCost` 与 `plans` 一起维护。

估价侧：`CardinalityEstimator::estimateHashJoin` / `estimateCrossProduct` / `estimateFlatten` / `estimateFilter` 给各类算子估基数，`getExtensionRate(rel, boundNode, transaction)` 从 `TableStats` 取边表统计算扩展率；`CostModel` 用 `computeExtendCost`、`computeHashJoinCost`、`computeIntersectCost` 把基数变成代价数。

## 怎么实现的

DP 的表驱动在 `JoinOrderEnumeratorContext::init`（`src/planner/join_order_enumerator_context.cpp`）：清空 `subPlansTable`，令 `maxLevel = 节点数 + 关系数 + 1`，`subPlansTable->resize(maxLevel)`，并把 `currentLevel` 重置为 1——注释说「Restart from level 1 for new query part so that we get hashJoin based plans that uses subplans coming from previous query part」，这正是跨查询部分复用子计划的入口。

子图的表示来自 binder 阶段的 `SubqueryGraph`（两个 `bitset<64>`）。DP 每上升一层，就从 `getNbrSubgraphs(size)` 取邻接子图集合，把当前子图与邻接子图做并集，形成更大的子图；每个新子图由 `SubgraphPlans::addPlan` 累积候选。

`JoinPlanSolver::solve` 接手最优连接树：`JoinTree` 的根节点是 `JoinTreeNode`，类型有 `NODE_SCAN`、`REL_SCAN`、`BINARY_JOIN`、`MULTIWAY_JOIN` 四种。`solveTreeNode` 按节点类型分派到 `solveNodeScanTreeNode`、`solveRelScanTreeNode`、`solveBinaryJoinTreeNode`、`solveMultiwayJoinTreeNode`——**逻辑算子在这里才真正生成**，DP 只决定树形与代价。

`CardinalityEstimator` 的 `nodeIDName2dom` 注释写着「The domain of nodeID is defined as the number of unique value of nodeID, i.e. num nodes」，即以节点数作为 ID 域；`rectifyCardinality` 允许在 plan 生成后用实际基数修正估计。

## 关键取舍

**源码事实：** `MAX_LEVEL_TO_PLAN_EXACTLY` 是 7，`MAX_NUM_PLANS` 是 10；`SubgraphPlans` 的注释完整写出三角形加出边的例子，说明为何要按因子分解结构保留多套计划；`encodePlan` 只编码 flat 节点信息以平衡计算时间。

**架构推论：** 广度优先的层级 DP 让子计划可跨查询部分复用，代价是必须为每个子图维护一张表；在 64 变量上限内，位集操作足够便宜。

**架构推论：** 保留 10 套候选而非一套，是典型「以计划空间换全局最优」——对图查询尤其重要，因为因子分解结构会沿连接链放大差异。

**架构推论：** 估价与计划的职责分离（Estimator/CostModel 给数，Solver 造算子）让替换代价模型不必改枚举逻辑；但 `CostModel` 的静态函数也意味着没有可插拔的策略对象。

**而有一处主核明显更强：`engine/db/` 的 `exec_cost_decide` 配合 `EXPLAIN` 把代价决策暴露成可查询面，agent 能追问「为什么选这条路径」；Kùzu 的 DP 表与候选计划只存在于 C++ 对象里，优化过程不可观测。** Kùzu 的增益是按因子分解保留多套计划，主核的增益是决策可解释。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/planner/subplans_table.h` | `SubgraphPlans` | 按因子分解保留候选计划 |
| `src/planner/join_order_enumerator_context.cpp` | `init` | DP 表层级初始化 |
| `src/include/planner/join_order/cardinality_estimator.h` | `CardinalityEstimator` | 基数估计 |
| `src/include/planner/join_order/cost_model.h` | `CostModel` | 代价计算 |
| `src/include/planner/join_order/join_plan_solver.h` | `JoinPlanSolver` | 连接树解算 |

## 参考

- [Kùzu 源码：subplans_table.h](https://github.com/kuzudb/kuzu/blob/master/src/include/planner/subplans_table.h)
- [Kùzu 图数据库论文](https://arxiv.org/abs/2202.01296)
- [DPsize 连接顺序枚举](https://dl.acm.org/doi/10.1145/1541880.1541883)

## 与主核 / AI 的关系

对照 `engine/db/`：主核用 `exec_cost_decide` 配 `EXPLAIN` 把代价决策做成可查询面；Kùzu 的 `SubgraphPlans` 为每个子图保留至多 10 套不同因子分解结构的候选，按位集层级 DP 选优。主核有一处明显更强：**决策可解释**——agent 能从 `EXPLAIN` 读出代价与选择理由；Kùzu 的候选计划与代价只存在于内存对象里，无法事后追问。

对 agent 工程的启示有五条。其一，**别只留一个局部最优**：保留多套结构不同的候选，全局选择才不被早停误导。其二，**用紧凑键表示状态**：位集让子图相等与并集接近常数时间。其三，**层级 DP 支持跨阶段复用**：子计划可沿用前一查询部分。其四，**估价与求解解耦**：换代价模型不动枚举逻辑。其五，**把决策理由留痕**：主核的 `EXPLAIN` 优势提醒我们，agent 的规划过程必须可回溯、可解释。
