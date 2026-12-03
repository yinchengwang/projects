---
project: nebula
feature: optimizer-group
title: 基于等价组的计划探索与成本选择
page_type: feature
schema_version: 1
refs:
  - path: src/graph/optimizer/Optimizer.cpp
    symbols: [Optimizer, findBestPlan, doExploration, checkPlanDepth, convertToGroup]
  - path: src/graph/optimizer/OptGroup.cpp
    symbols: [OptGroup, explore, makeGroupNode, findMinCostGroupNode, getCost]
  - path: src/graph/optimizer/OptRule.cpp
    symbols: [OptRule, DefaultRules, QueryRules, RuleSet, checkDataFlow]
---

## 一句话职责

把初始计划树转换成等价组结构，在深度上限内反复应用优化规则探索等价计划，并按成本选出最优计划返回执行。

## 机制是什么

**NebulaGraph 的优化器是 Volcano/Cascades 风格的等价组优化器**。`src/graph/optimizer/` 目录里有 `Optimizer`、`OptGroup`、`OptGroupNode`、`OptRule`、`OptContext` 与 `rule/` 子目录（几十条改写规则）。与「遍历树、就地替换节点」的启发式优化不同，等价组把「逻辑上等价的一组表达式」放在一起，规则在组内生成新候选，最后按成本选一个物理计划。**这让它能系统性探索多种访问路径与连接顺序**。

**入口是 `Optimizer::findBestPlan`**。`src/graph/optimizer/Optimizer.cpp` 中它先 `prepare` 上下文，再 `convertToGroup` 把 `PlanNode` 树转成组结构，`doExploration` 反复应用规则直到收敛或达到轮数上限，最后用 `findMinCostGroupNode` 选最低成本根节点并 `postprocess` 还原成 `PlanNode` 树。`checkPlanDepth` 用 `FLAGS_max_plan_depth`（默认 512）检查规划树深度，超限直接报错——**防止规则循环展开把计划树撑爆**。

**`OptGroup` 是等价类的容器**。`src/graph/optimizer/OptGroup.cpp` 中每个 `OptGroup` 持有若干 `OptGroupNode` 候选，`makeGroupNode` 把一个计划节点加入组，`explore` 对组内候选应用规则并生成新候选，`exploreUntilMaxRound` 限制探索轮数，`findMinCostGroupNode` 通过 `getCost` 比较成本。`setUnexplored` / `validateSubPlan` 管理探索状态与子计划合法性，`deleteRefGroupNode` 清理无效引用。**「组 + 候选节点 + 探索状态」三件套就是 Cascades 的最小实现**。

**规则以 `OptRule` 为基类**。`src/graph/optimizer/OptRule.cpp` 定义规则的匹配条件（`match`）、变换（`transform`）和数据流校验（`checkDataFlow` / `checkDataflowDeps`）。`RuleSet` 把规则打包：`DefaultRules()`、`QueryRules0()`、`QueryRules()` 三组由 `QueryEngine::init` 装配进 `Optimizer`。`rule/` 目录的具体规则包括 `CombineFilterRule`、`CollapseProjectRule`、`EliminateFilterRule`、`GetEdgesTransformRule`、`EdgeIndexFullScanRule`、`GeoPredicateTagIndexScanRule`、`PushLimitDownFulltextIndexScanRule` 等。**规则名本身就是优化动作的文档**。

**成本模型藏在 `getCost` 里**。等价组不直接产生最优计划，而是给每个候选打分；`OptGroupNode::getCost` 汇总子节点成本与自身代价（如扫描行数估计、是否走索引）。优化器在 `postprocess` 阶段把选中的候选树还原成可执行的 `PlanNode`。**规则只负责「有哪些可能」，成本负责「选哪一个」**。

## 怎么实现的

**转换阶段**：`convertToGroup` 递归遍历初始计划树，为每个 `PlanNode` 创建 `OptGroup` 与对应的 `OptGroupNode`，并把孩子节点的引用改成组引用。这样规则匹配的是「组模式」而不是具体节点，一个规则可以匹配任意等价表达式。

**探索阶段**：`doExploration` 对所有未探索的组调用 `explore`；`explore` 遍历组内节点，对每条适用规则检查 `match`，通过后调用 `transform` 生成新节点并 `makeGroupNode` 加入组。新候选若又触发规则，继续探索直到无新候选或达到 `exploreUntilMaxRound` 上限。`checkPlanDepth` 在每轮后检查树深度，超限时中止。**终止条件是「收敛」与「上限」双保险**。

**规则匹配的数据流约束**：`OptRule::checkDataFlow` 与 `checkDataflowDeps` 确保变换不会改变变量定义-使用关系——例如不能把 `Filter` 移到它所依赖的列产生之前。`collectPatternLeaves` 收集模式中的叶子节点，帮助规则快速判断匹配范围。`rewriteArgumentInputVarInternal` 处理 argument 变量的重写，避免跨分支引用错误。

**规则集合的层次**：`DefaultRules` 是通用改写（filter/project 合并与消除），`QueryRules0` 与 `QueryRules` 是查询相关的访问路径与下推规则。`QueryEngine` 把三组规则一起传给 `Optimizer` 构造函数。**分组让规则可以按查询类型启用，而不是全部无差别应用**。

## 关键取舍

**源码事实：** `src/graph/optimizer/Optimizer.cpp` 定义 `FLAGS_enable_optimizer_property_pruner_rule`、`FLAGS_max_plan_depth`（512），入口 `findBestPlan` 调用 `prepare`、`convertToGroup`、`doExploration`、`checkPlanDepth` 与 `postprocess`；`OptGroup.cpp` 有 `makeGroupNode`、`explore`、`exploreUntilMaxRound`、`findMinCostGroupNode`、`getCost`、`setUnexplored`；`OptRule.cpp` 有 `DefaultRules`、`QueryRules0`、`QueryRules`、`RuleSet`、`checkDataFlow` 与 `checkDataflowDeps`。

**架构推论：** 「等价组 + 成本选择」比纯启发式规则更强，能探索连接顺序与访问路径的组合；代价是规则实现复杂、调试困难，一个错误的数据流约束就可能产出错误计划。

**架构推论：** 「深度上限 + 探索轮数上限」是因果推理系统的必备护栏——没有上限，规则循环会让优化器本身成为拒绝服务入口。

**架构推论：** 「规则分组」让默认规则与查询规则分层启用，便于按语句类型裁剪规则集，减少无效探索。

**架构推论：** 「成本藏在执行器估计里」意味着统计信息质量决定优化效果；没有准确基数估计，再完整的等价组也选不出好计划。

**而有一处主核明显更强：** 主核 `engine/db/` 的 B-tree 与 graph modality 共享 catalog 中的统计信息，成本估计来自同一进程内的真实索引元数据；NebulaGraph 的等价组要跨 graphd/storaged 获取统计，成本模型只能基于元数据服务的近似信息。对 agent 工程而言，**「探索空间」与「评分信号」必须匹配：没有可信评分，复杂探索只会放大噪声**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/graph/optimizer/Optimizer.cpp` | `Optimizer` / `findBestPlan` | 优化入口与阶段编排 |
| `src/graph/optimizer/Optimizer.cpp` | `doExploration` / `checkPlanDepth` | 规则探索与深度护栏 |
| `src/graph/optimizer/OptGroup.cpp` | `OptGroup` / `explore` / `findMinCostGroupNode` | 等价组与成本选择 |
| `src/graph/optimizer/OptRule.cpp` | `OptRule` / `RuleSet` / `checkDataFlow` | 规则抽象与数据流约束 |

## 参考

- [NebulaGraph 官方仓库](https://github.com/vesoft-inc/nebula)
- [NebulaGraph 优化器源码目录](https://github.com/vesoft-inc/nebula/tree/master/src/graph/optimizer)
- [Cascades 优化器论文项目](https://www.cascadesproject.com/)

## 与主核 / AI 的关系

主核 `engine/db/` 用基于统计的规则优化，NebulaGraph 用等价组做系统性探索；两者都在回答「同一语义，哪种执行更快」。

**第一，等价组是 agent 规划的好隐喻。** `OptGroup` 把「多种做法」放在一起，最后按成本选一个；agent 面对多工具路径时也应显式保留候选，而不是贪心选第一条。

**第二，上限护栏不可省。** `checkPlanDepth` 与探索轮数上限防止规则循环；agent 的反思/重试循环同样需要深度与轮数上限，否则会无限自我改写。

**第三，数据流约束对应 agent 的依赖检查。** `checkDataFlow` 保证改写不破坏变量依赖；agent 重排工具调用时也必须检查前置条件，避免把依赖步骤移到输入产生之前。

**第四，成本模型比规则数量更关键。** 主核的统计与索引元数据一致，NebulaGraph 要跨组件获取；agent 若没有可信的工具耗时/成功率估计，再多候选路径也无法正确选择。

**第五，主核的优势在评分信号质量。** 主核 catalog 是单一真源，成本估计可靠；NebulaGraph 的分布式元数据终究是近似。agent 系统若把工具描述与代价放在同一可信存储里，规划质量会更稳定。
