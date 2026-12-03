---
project: typedb
feature: query-planner
page_type: feature
schema_version: 1
refs:
  - path: compiler/executable/match_/planner/plan.rs
    symbols: [plan_conjunction, beam_search_plan, MAX_BEAM_WIDTH, PartialCostPlan, ConjunctionPlanBuilder]
---
## 一句话职责

`plan_conjunction` 把一段合取的模式约束图交给 `beam_search_plan`，用带代价的束搜索挑出约束访问顺序、方向以及可合并的连接步骤；它不读取实例数据，也不生成最终机器指令。

## 机制是什么

规划器把变量与约束都视为图的顶点：`VariableVertexId` 与 `PatternVertexId` 包装 usize 下标，`VertexId` 是两者的枚举；边表示「某约束包含某变量」。源码注释明确给出新方法的目标：一个 plan 是模式与变量顶点的顺序，多个模式可在同一变量上连接时放进同一步，每一步可产出若干变量，并记录每个模式用哪个前缀索引检索。换言之，规划器同时决定 join 顺序与索引方向。

`ConjunctionPlanBuilder` 持有 `required_inputs`、`checked_isset_variables`、`graph: Graph`、`local_annotations: &TypeAnnotations`、`statistics: &Statistics` 与 `planner_statistics`。`plan_conjunction` 先把 negation/optional/disjunction 各自递归建成子计划，再注册变量、约束、表达式、函数调用成本提供者，然后调用 `.plan()`。`make_builder` 对 disjunction 的每个分支递归调用自身，对 negation/optional 则把 `required_inputs` 设为输入并单独 plan，因此嵌套模式不会污染外层束搜索的候选集。

常量定义了搜索空间：`MAX_BEAM_WIDTH = 96`、`MIN_BEAM_WIDTH = 1`、`AVERAGE_QUERY_OUTPUT_SIZE = 1.0`、`AVERAGE_STEP_COST = 1.0`、`VARIABLE_PRODUCTION_ADVANTAGE = 0.05`。注释坦承后两者仍是待替换的启发式，说明代价模型并非精确基数估计。

## 怎么实现的

`beam_search_plan` 一开始用 `num_patterns * 2` 夹在 `[2, 96]` 得到 `beam_width`，`extension_width = num_patterns / 2 + 5`。源码注释特意要求 extension_width 大于 `num_patterns / 2`，因为一个连接变量可能让同一模式作为 extension 出现两次。初始候选是一个 `PartialCostPlan`，携带全部待搜模式与输入变量。

主循环对 `0..num_patterns` 每轮做三件事：先按 `BEAM_REDUCTION_CYCLE = 2` 与 `EXTENSION_REDUCTION_CYCLE = 2` 逐步收窄束宽，让大查询尾部逐步退化为贪心；再对每个当前 partial plan 调用 `extensions_iter`，把候选 extension 压入复用的 `BinaryHeap`（用 `Reverse` 取最小代价），遇到 trivial extension 立刻清空堆并只保留它；最后把排序后的前 `extension_width` 个 extension 用 `plan.extend_with` 生成新计划，压入 `new_plans_heap`。去重通过 `plan.hash()` 放进 `HashSet`，再按 `beam_width` 截断为下一轮的 `best_partial_plans`。若某个模式没有任何可规划顺序，最终 `min()` 返回 `ExpectedPlannableConjunction` 错误，源码把它标为 bug。

## 关键取舍

**源码事实：** 束宽夹在 2 到 96 之间并按周期减 1；extension 宽度初始为模式数一半加 5；代价常量注释标明是占位启发式；trivial extension 会独占堆；计划以 hash 去重；无解时报 `ExpectedPlannableConjunction`。

**架构推论：**

- 束搜索用有界内存换取比贪心更好的全局顺序，96 的上限保证大查询不会指数爆炸。
- 逐步收窄束宽让大查询前段保留探索能力、后段快速收敛，属于时间/质量的可调折中。
- 以统计信息驱动方向选择，意味着统计过小或过期时计划质量会退化；这与缓存失效条件是同一枚硬币的两面。

**而有一处主核明显更强：** `engine/db/` 的 `btree_search.c` 与 `btree_insert.c` 用固定索引结构直接定位，代价主要来自 B-tree 高度而非搜索算法本身；TypeDB 的规划器要在连接图上做启发式搜索，且平均步长仍是常量。主核在「访问路径的可预测性」上更强，TypeDB 换来的是对任意模式组合的自动优化能力。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `compiler/executable/match_/planner/plan.rs` | `plan_conjunction` | 合取规划总入口 |
| `compiler/executable/match_/planner/plan.rs` | `beam_search_plan` | 束搜索主循环 |
| `compiler/executable/match_/planner/plan.rs` | `MAX_BEAM_WIDTH` | 束宽上限 96 |
| `compiler/executable/match_/planner/plan.rs` | `PartialCostPlan` | 部分计划的代价与扩展 |
| `compiler/executable/match_/planner/plan.rs` | `ConjunctionPlanBuilder` | 变量/约束/嵌套模式注册 |

## 参考

- [TypeDB 文档：查询优化与推理](https://typedb.com/docs/typedb/concepts/type-system)
- [TypeDB 官方仓库：执行计划搜索](https://github.com/typedb/typedb/blob/master/compiler/executable/match_/planner/plan.rs)

## 与主核 / AI 的关系

对 agent 工程有五点启示：把规划问题显式建模为图（顶点+边+方向），比散落在规则里的 if-else 更容易调试；有界束搜索能让未知规模的任务保持可控内存；逐步收窄搜索宽度是「早期探索、后期收敛」的实用策略；计划去重能避免同构路径重复占用搜索预算；代价常量若仍是启发式，必须在代码里标明待替换，避免被误当成精确模型。对照 `engine/db/` 的 B-tree 固定路径，TypeDB 的代价模型明显更不确定；agent 若采用类似规划器，应把统计新鲜度和搜索预算一起暴露给调用方，而不是隐藏在常量里。
