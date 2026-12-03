---
project: kuzu
feature: optimizer-rules
title: 规则式优化器、过滤下推和因子分解重排
page_type: feature
schema_version: 1
refs:
  - path: src/optimizer/optimizer.cpp
    symbols: [Optimizer, optimize, HashJoinSIPOptimizer, FilterPushDownOptimizer, FactorizationRewriter, CardinalityUpdater]
  - path: src/include/optimizer/filter_push_down_optimizer.h
    symbols: [FilterPushDownOptimizer, PredicateSet, popNodePKEqualityComparison, visitExtendReplace]
  - path: src/include/optimizer/acc_hash_join_optimizer.h
    symbols: [HashJoinSIPOptimizer, visitHashJoin, visitIntersect]
---
## 一句话职责

按固定顺序把逻辑计划改写成可执行形态：去因子化、解相关子查询、下推谓词/投影/LIMIT、加半连接裁剪，再重排回因子分解结构。

## 机制是什么

Kùzu 的优化器只有 16 个文件、约 1962 行，却包含 14 个规则类。`Optimizer::optimize`（`src/optimizer/optimizer.cpp`）是一段**完全固定的顺序**：

```
RemoveFactorizationRewriter
CorrelatedSubqueryUnnestSolver
RemoveUnnecessaryJoinOptimizer
FilterPushDownOptimizer
ProjectionPushDownOptimizer
LimitPushDownOptimizer
HashJoinSIPOptimizer（受 enableSemiMask 控制）
TopKOptimizer
FactorizationRewriter
AggKeyDependencyOptimizer
```

注释明确写着「Factorization structure should be removed before further optimization can be applied」——因子分解是计划的一种紧凑表示，但大多数规则无法直接处理它，所以先 `RemoveFactorizationRewriter` 展平，最后 `FactorizationRewriter` 再装回去。`AggKeyDependencyOptimizer` 因为不改因子分解结构，被特意放在 `FactorizationRewriter` 之后。

关闭优化器时并不是什么都不做：仍跑 `SchemaPopulator` 为每个算子计算 schema，因为「we still need to compute the schema for each operator even if we have optimizations disabled」。

`LogicalOperatorVisitor` 提供 visit/visitReplace 两套虚接口，上面多数规则都继承它；`visitOperatorSwitch` / `visitOperatorReplaceSwitch` 是按算子类型分派的入口。

## 怎么实现的

`FilterPushDownOptimizer` 是规则里最「懂图」的一个。它维护 `PredicateSet`，把谓词分成 `equalityPredicates` 与 `nonEqualityPredicates`；`popNodePKEqualityComparison(nodeID)` 把主键等值比较摘出来供索引扫描使用。`rewrite` 在计划树上遍历时按算子调用不同替换：

- `visitFilterReplace` 收集谓词；
- `visitCrossProductReplace` 把 `Filter(a.ID = b.ID)` + `CrossProduct` 改写成 `HashJoin`，头文件注释里直接画出改写前后图；
- `visitScanNodeTableReplace` 把过滤下推到扫描，主键查找变成 `INDEX_SCAN`；
- `visitExtendReplace` 把过滤下推到边扩展；
- `finishPushDown` 把剩余谓词合成一个 filter，并启发式地把等值谓词放在前面。

`HashJoinSIPOptimizer`（文件名 acc_hash_join_optimizer.cpp）实现论文中的 Accumulated hash join / Semi-Join 思路，只覆写 `visitHashJoin`、`visitIntersect`、`visitPathPropertyProbe` 三处；注释强调它必须放在其他操作 hash join 的优化器之后。

`CardinalityUpdater` 只在 `EXPLAIN LOGICAL` 时执行——代码注释写着「we don't need to do this otherwise as we don't use the cardinalities after planning」，这也解释了为什么 DP 阶段估的基数不需要全程维护。

## 关键取舍

**源码事实：** `Optimizer::optimize` 的固定序列里注释写明「HashJoinSIPOptimizer should be applied after optimizers that manipulate hash join」；关闭优化器时仍执行 `SchemaPopulator`；`FilterPushDownOptimizer` 头文件用图画出 CrossProduct→HashJoin 的改写。

**架构推论：** 固定规则顺序比规则依赖图好调试，代价是新增规则必须人工找到正确插入点；注释里的顺序约束正是这种工程经验的沉淀。

**架构推论：** 因子分解的安装/拆除成对出现，说明它是「优化期不可见、执行期有用」的内部表示；`AggKeyDependencyOptimizer` 被特意放在重排之后，进一步印证这个边界。

**架构推论：** 把谓词分成 equality/non-equality 并优先下推等值，是为索引查找服务的实用启发式——不是代价模型，而是图查询的常见模式。

**而有一处主核明显更强：`engine/db/` 的 `EXPLAIN` 把优化前后计划与代价一起暴露，调用方能逐条核对规则效果；Kùzu 的 `enablePlanOptimizer` 是布尔开关，规则序列硬编码且不可逐条开关，agent 无法做「只关掉 SIP 看看差异」的对照实验。** Kùzu 的增益是规则序列短小、图专用下推到位，主核的增益是逐条可观测与可做实验。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/optimizer/optimizer.cpp` | `Optimizer::optimize` | 固定规则序列 |
| `src/include/optimizer/filter_push_down_optimizer.h` | `FilterPushDownOptimizer` | 谓词下推与索引扫描 |
| `src/include/optimizer/acc_hash_join_optimizer.h` | `HashJoinSIPOptimizer` | 半连接裁剪 |
| `src/include/optimizer/factorization_rewriter.h` | `FactorizationRewriter` | 因子分解重排 |
| `src/include/optimizer/cardinality_updater.h` | `CardinalityUpdater` | EXPLAIN 基数刷新 |

## 参考

- [Kùzu 源码：optimizer.cpp](https://github.com/kuzudb/kuzu/blob/master/src/optimizer/optimizer.cpp)
- [Kùzu 官方文档：查询优化](https://docs.kuzudb.com/)
- [SIGMOD 图查询优化综述](https://dl.acm.org/doi/10.1145/3318464.3389779)

## 与主核 / AI 的关系

对照 `engine/db/`：主核的 `EXPLAIN` 把优化前后计划与代价一起暴露，可逐条核对规则；Kùzu 用固定序列的 14 个规则做改写，`enablePlanOptimizer` 只是总开关，无法逐条关闭。主核有一处明显更强：**优化可实验性**——agent 能关掉某条规则做 A/B 对照；Kùzu 的规则顺序硬编码，只能整体开启或关闭。

对 agent 工程的启示有五条。其一，**成对操作要成对命名**：`RemoveFactorizationRewriter` 与 `FactorizationRewriter` 让内部表示边界一目了然。其二，**顺序约束写在注释里**：「SIP 必须在其他改 hash join 的规则之后」是宝贵经验。其三，**把改写前后的结构画出来**：CrossProduct→HashJoin 的图示比文字更好懂。其四，**谓词分类服务下推**：等值优先是图查询的高收益启发式。其五，**规则要可逐条实验**：主核的 `EXPLAIN` 优势提醒我们，agent 的流水线优化也需要开关与对照组，而不是一个总开关。
