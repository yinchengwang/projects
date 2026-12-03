---
project: memgraph
feature: cost-extraction
title: Pareto 前沿代价抽取
page_type: feature
schema_version: 1
refs:
  - path: src/query/plan_v2/cost/cost_model.hpp
    symbols: [CostFrontier, CostCtx, kDefaultListSize, ExtractOutputOwnSyms]
  - path: src/query/plan_v2/cost/cost_model.cpp
    symbols: [kArithmetic, kUnwindPerRowOverhead, kOnceLeaf]
---
## 一句话职责

给 e-graph 里的每个等价类计算「代价 / 基数 / 所需符号 / 引入符号」四维前沿，再从 Pareto 前沿里抽出最低代价的物理计划。

## 机制是什么

`src/query/plan_v2/cost/cost_model.hpp` 的 `CostFrontier` 不是一个简单的 double，而是继承 `planner::core::extract::CostResultBase<Alternative, AlternativeDim_Cost, AlternativeDim_Cardinality, AlternativeDim_Required, AlternativeDim_Introduces>`。也就是说候选方案的比较同时看四个维度：代价、行数估计、需要的符号、引入的符号。`CostCtx` 是只读评分上下文，持有 `SymbolContext const &syms`，其 `operator()` 接收当前 e-node、e-node ID 和子结果数组，返回一个 `CostFrontier`。

头文件里最诚实的注释是 `kDefaultListSize = 12.0`：对长度静态未知的列表，假设它是「短」的，以免主导 `Unwind` 从列表推导出的行数；注释明确说这个值「not empirically tuned」，只是等待统计数据的占位符。这类注释在 `cost_model.cpp` 里更多：`kArithmetic`、`kComparison`、`kBoolean`、`kUnary`、`kIdentifier` 全部是 1.0，`kUnwindPerRowOverhead`、`kOnceLeaf`、`kSymbolLeaf`、`kLiteralLeaf`、`kParamLookupLeaf` 也都是 1.0。作者解释「今天每个值都是 1.0——没有实测数据就区分，只会把猜测固化进 planner」。

`ExtractOutputOwnSyms(output_enode, egraph, idx)` 负责从 `Output` 节点的每个 `NamedOutput` 子节点收集 LHS 符号，翻译成 `VariableSet` 的位位置。这个函数是「所需/引入符号」维度的数据来源：一个候选方案要能声明自己产出哪些命名列，抽取器才能判断它是否满足上层需求。

## 怎么实现的

`cost_model.cpp` 开头的大段注释把代价模型的设计哲学讲清楚了：表达式算子的代价类别成员关系住在 `op_ast_lists.hpp` 的 `EGRAPH_*_OPS` 子列表里，每个 per-class 分支展开一个子列表；如果未来基准测试显示某一类应该偏向另一种布局，只需在一处调常量，而不是跨 N 个 switch case 改。这是典型的「把变化点收敛到单点」的做法。

`CostFrontier` 继承的 `CostResultBase` 提供 `resolve/min_cost` 的抽取契约（注释直接这么写），所以代价模型不自己实现搜索：它只负责给候选打分，Pareto 前沿的合并与最小代价选择由 `src/planner/extract` 里的通用基础设施完成。`CostCtx::operator()` 的签名带 `std::span<CostResult const *const> children`，意味着评分是自底向上的：子等价类的前沿先算好，再组合成父节点的候选集。

四个维度里带「符号」而非只用代价，是因为计划不仅要便宜，还要满足列绑定契约：`Required` 表示这个计划要求输入已经有哪些符号，`Introduces` 表示它产出哪些符号。抽取器据此过滤「便宜但没产出需要的列」的候选。`kDefaultListSize` 与所有 1.0 常量则说明当前实现是「结构先行、调参后补」的状态。

## 关键取舍

**源码事实：** `CostFrontier` 继承四维 `CostResultBase`；所有代价常量当前均为 1.0；`kDefaultListSize = 12.0` 明确标注未经验证。

**架构推论：**

- 多维度比单一代价更安全：便宜但符号契约不满足的计划会被前沿过滤掉。
- 常量全设 1.0 是诚实的技术债表述——先把结构与接口立住，再用实测数据调参。
- 与 `src/planner/extract` 分层后，代价模型只负责打分，抽取算法可独立演进。
- `ExtractOutputOwnSyms` 把「命名输出」变成位集，符号匹配从字符串比较降为位运算。
- Pareto 前沿保留非支配解，避免一个维度的最优遮蔽另一个维度的可行解。

**而有一处主核明显更强：** `engine/db/` 的代价模型直接基于 B-tree 层数与缓冲池命中做估算，虽然维度少但与存储结构紧密挂钩；Memgraph 的四维前沿更灵活，却因常量未标定而在真实数据上区分度有限——agent 引用「代价最低」时应注明当前模型尚未实测校准。

## 源码落点

- `src/query/plan_v2/cost/cost_model.hpp`：`CostFrontier`、`CostCtx`、`kDefaultListSize`、`ExtractOutputOwnSyms` 及四维继承模板实参。
- `src/query/plan_v2/cost/cost_model.cpp`：全部 1.0 代价常量与设计动机注释。
- `src/query/plan_v2/egraph/op_ast_lists.hpp`：算子类别子列表，代价分类的成员表。
- `src/planner/extract/`：通用 `CostResultBase` 与 Pareto 前沿抽取实现。

## 参考

- [数据库查询代价估计综述](https://dl.acm.org/doi/10.1145/503565.503580)
- [Pareto 前沿概念说明](https://en.wikipedia.org/wiki/Pareto_front)

## 与主核 / AI 的关系

1. **多维评分优于单分**：`CostFrontier` 同时看代价、基数、所需/引入符号；agent 给候选方案打分时也该拆成成本、风险、前置条件等多维，而不是一个总分掩盖约束。
2. **未标定的常量要写明**：`kDefaultListSize = 12.0` 的注释坦承未经验证；agent 输出估算时应标注「占位假设」，避免下游把猜测当事实。
3. **评分与搜索分层**：代价模型只打分，抽取在 `src/planner/extract`；agent 系统里「评估器」与「选择器」也应分离，便于替换选择策略。
4. **符号契约先行**：`Required` / `Introduces` 让「便宜但不可用」的候选被过滤；agent 调用工具前应显式检查前置条件是否已满足。
5. **对照 `engine/db/`**：主核把估算与 B-tree/缓冲池结构绑定，Memgraph 先建通用四维框架；两者说明 agent 可先用结构化框架落地，再用实测数据替换占位常量。
