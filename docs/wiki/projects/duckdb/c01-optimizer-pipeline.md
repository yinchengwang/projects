---
project: duckdb
feature: optimizer-pipeline
title: 固定顺序的优化器规则管线
page_type: feature
schema_version: 2
refs:
  - path: src/include/duckdb/optimizer/optimizer.hpp
    symbols: [Optimizer, Optimize, RunBuiltInOptimizers, RunOptimizer]
  - path: src/optimizer/optimizer.cpp
    symbols: [Optimizer, OptimizeStatement, RunBuiltInOptimizers, RunOptimizer]
  - path: src/include/duckdb/planner/planner.hpp
    symbols: [Planner, CreatePlan, Optimize]
---
<figure class="wiki-viz" data-viz="duckdb-c01-optimizer-pipeline" data-kind="flow-chart" data-title="固定顺序的优化器规则管线：RunBuiltInOptimizers 与 RunOptimizer"></figure>

## 一句话职责


`Optimizer` 按固定顺序执行一串可单独禁用、计时和验证的逻辑计划改写规则。

DuckDB 的优化器不是全局最优搜索，而是一条写死顺序的规则管线：Optimizer::Optimize 通过 RunBuiltInOptimizers 依次执行 63 次 RunOptimizer(OptimizerType::…, callback)，每条规则是对逻辑计划树或表达式树的一次等价改写，可以按名字禁用、单独计时、执行后做逻辑计划验证，规则之间的先后关系本身构成一部分语义。

## 先讲个场景

你写下 `SELECT city, avg(amount) FROM orders WHERE amount > 100 GROUP BY city ORDER BY city`。Binder 先把它变成一棵逻辑计划树：扫描订单表、过滤 `amount > 100`、按城市分组求平均、排序。树是对的，但执行起来可能很慢：过滤条件本该在聚合之前就压到扫描里、`avg` 可以被改写成求和除以计数、如果上层并不需要这个排序，`ORDER BY` 就是白做；如果这里是一个大表和小表的连接，左表右表的位置和连接顺序也会决定代价。

DuckDB 的优化器不是「找一个全局最优解」的搜索器，而是一串**按固定顺序执行的改写规则**：表达式化简、各种模式改写（自连接变聚合、内连接变半连接）、过滤下压、连接顺序重排、build 侧选择、TopN 下推、列剪枝……每一条规则是一个对逻辑计划树的遍历改写，每一条都有名字、可以单独禁用、跑完会被验证。顺序里藏着一部分语义：某条模式改写必须发生在过滤下推之前，否则下推会把模式藏掉。这一页讲这条规则管线和它的这层「顺序即语义」。

## 数据结构长什么样


### `Optimizer` 的成员

`Optimizer`（`src/include/duckdb/optimizer/optimizer.hpp`）持有：`ClientContext &context`、`Binder &binder`、`ExpressionRewriter rewriter`、`unique_ptr<LogicalOperator> plan`（当前正在改写的计划），以及 private 的 `RunBuiltInOptimizers()`、`RunOptimizer(type, callback)`、`StartProfiler(type)`、`Verify(LogicalOperator &)`。构造时接收 `Binder &binder, ClientContext &context`。`optimizer.cpp` 顶部还有两个静态辅助：`ClearProjectionMaps`（`RemoveUnusedColumns` 会重编绑定号所以必须清掉旧的投影映射）与 `ContainsDataSource`。

### 计划树与规则怎么被遍历

逻辑计划是一棵 `LogicalOperator` 树：每个节点有 `type`（`LOGICAL_SCAN`、`LOGICAL_FILTER`、`LOGICAL_AGGREGATE_AND_GROUP_BY`、`LOGICAL_PROJECTION`、`LOGICAL_JOIN`、`LOGICAL_ORDER_BY`、`LOGICAL_LIMIT`…）、`children`（子节点指针）、`expressions`（本节点的表达式）与 `types`。改写规则大多继承 `LogicalOperatorVisitor` 或递归遍历这棵树，替换某个节点、把过滤拆开下推、交换连接的两个孩子。`LogicalPlanVerifier`（`Verify` 调用）会检查改写后的树是否仍满足不变量（类型一致、引用有定义、算子子节点个数合法等）。

### `OptimizerType` 与规则列表

`OptimizerType` 枚举（`include/duckdb/common/enums/optimizer_type.hpp`）给每条规则一个名字；`RunBuiltInOptimizers` 里按顺序调用 `RunOptimizer(OptimizerType::XXX, [&]() { ... })`。规则名的字符串表示用于 `SET disabled_optimizers` 与 profiling。`RunBuiltInOptimizers` 在本仓代码里包含 63 次 `RunOptimizer` 调用，其中 `MARK_JOIN_SIMPLIFIER`、`CTE_INLINING`、`JOIN_ELIMINATION`、`UNUSED_COLUMNS` 等出现多次。

### 计划节点上被改写规则读改的那些字段

逻辑计划树上的每个节点由几个字段构成：节点种类（决定它是扫描、过滤、连接、聚合还是只是往上传递列的投影），它的子节点数组（一元算子的一个孩子、连接的两个孩子），它自带的表达式数组（过滤条件、聚合的聚合函数与分组键、投影的输出列表达式），以及输出的列类型。改写规则做的就是改这几样东西：过滤下推把一个过滤节点从上移到它的孩子下面，必要时把条件拆开只压下能用的一侧；投影合并把上下相邻的两个投影连成一个，相应重写其中的列引用编号；列剪枝删除那些上层从不引用的投影列；连接顺序调整则交换连接节点两个孩子的先后。每条改写之后，验证器检查的正是这些不变量：每个表达式里引用的列编号在它的孩子输出里确实存在、类型相符、节点要求的子节点个数正确。

### 规则的名字与可选开关

每条规则在优化器类型枚举里有一个名字，这个名字既是代码里调用的标识，也是设置项里用来禁用某条规则的字符串（通常与名字小写对应），还是性能剖析器统计各规则耗时的分组键。因此一个优化器会话的可观测信息就是一张「规则名到耗时」的表；用户怀疑某条规则导致了不理想的计划时，可以在会话里按名字禁用它，再比较前后计划。这正是把优化器组织成「有名字的规则序列」而不是一整块函数的最直接收益。

## 机制是什么


DuckDB 的优化器是「规则管线」而不是「一次性遍历」。`Optimizer` 类暴露 `Optimize(unique_ptr<LogicalOperator> plan)`、`OptimizeStatement`、`RunBuiltInOptimizers`、`RunOptimizer(type, callback)`、`OptimizerDisabled(type)`、`StartProfiler(type)` 与 `Verify(op)`。这个 API 集合说明每条规则都是可寻址的：`OptimizerType` 枚举给出规则名，`RunOptimizer` 统一包裹执行与验证。

`optimizer.cpp` 的 `RunBuiltInOptimizers` 是一段很长的固定顺序调用序列，注释直接解释先后关系。例如「Rewrites AVG(x) -> SUM(x)/COUNT(x)」在聚合函数重写阶段；「remove ORDER BY operators whose order is discarded」在冗余排序阶段；过滤先 `FILTER_PULLUP` 再 `FILTER_PUSHDOWN`；连接顺序之前先 `JOIN_ELIMINATION`，并注明「removes the outer joins that can be removed before the join order is chosen」。**顺序本身就是优化器语义的一部分**，不是可随意打乱的规则包。

`Planner` 是上层入口：`CreatePlan(unique_ptr<SQLStatement>)` 把绑定后的语句变成逻辑计划，`Optimize()` 调用优化器，另有 `VerifyPlan` 与 `PrepareSQLStatement`。解析/绑定、逻辑计划、优化、物理计划在类边界上分开。

### 为什么是固定顺序的规则管线，而不是基于代价的重写搜索

基于代价的改写搜索要先枚等价计划、再估算代价，组合爆炸、难以预测、debug 困难；代价模型还依赖统计信息的质量。固定顺序的规则管线则每一条都是「如果有某种模式就改写」的局部、可验证变换，组合它们的收益来自规则的先后依赖（先暴露模式、再下推、再选择顺序），而整个过程确定性、可计时、可逐条禁用。DuckDB 的选择是：模式改写用规则管线，真正需要代价决策的地方（连接顺序、build 侧、TopN）在管线的特定位置调用专门的、带统计的优化器。

## 怎么实现的



`Optimizer::RunOptimizer`（`:102`）的流程：先 `context.InterruptCheck()`（长查询可中断），若 `OptimizerDisabled(type)` 直接返回；否则在 `{ auto optimizer_timer = StartProfiler(type); callback(); }` 作用域里执行并计时；若 `plan` 非空再 `Verify(*plan)`。`Verify` 调用 `LogicalPlanVerifier::Verify(context, op)`。因此每条规则之后都有结构校验，错误能定位到具体规则。

`OptimizeStatement`（`:145`）先检查 `EnableOptimizerSetting`，若存在远端 catalog 则额外跑 `RemotePushdownOptimizer`。这说明「优化」既包括本地计划改写，也包括跨 catalog 的远程下推。

`RunBuiltInOptimizers` 里的顺序值得逐条记忆（摘录）：`EXPRESSION_REWRITER` → `CTE_INLINING` → `SELF_JOIN_AGGREGATE` → `JOIN_TO_SEMI_JOIN` → `SCALAR_AGGREGATE_MERGE` → `AGGREGATE_FUNCTION_REWRITER` → `REDUNDANT_ORDER` → `FILTER_PULLUP` → `MARK_JOIN_SIMPLIFIER` → `FILTER_PUSHDOWN` → `DUPLICATE_ELIMINATED_DOMAIN` → `CTE_FILTER_PUSHER` → `REGEX_RANGE` → `IN_CLAUSE` → `DELIMINATOR` → `GROUPING_SETS` → `CTE_INLINING`（第二次）→ `EMPTY_RESULT_PULLUP` → `SET_OPERATION_AGGREGATE` → `WINDOW_SELF_JOIN` → `PROJECTION_PULLUP` → `JOIN_ELIMINATION` → `JOIN_ORDER` → `UNUSED_COLUMNS`。其中 `JOIN_ELIMINATION` 与 `UNUSED_COLUMNS` 在列裁剪后还会再跑一轮，注释说「a second run after UNUSED_COLUMNS removes the ones only column pruning exposes」——规则之间存在有意的反馈回路。

`ClearProjectionMaps`（`:124`）是顺序依赖的例子：`RemoveUnusedColumns` 会重新编号 binding，先清空 projection map，否则 `RemapProjectionMap` 可能把旧 binding 错配到新列。

### 三条代表性的实现形态

第一，表达式层面的改写由 `ExpressionRewriter` 完成：它递归遍历表达式，对每类节点调用注册的规则，并在子节点改完后回调一个 Finisher 让父节点根据子节点的结果再做化简（例如 `AND` 的左子变成常量假时直接折叠成假）。第二，结构改写（如 `FILTER_PUSHDOWN`、`JOIN_ORDER`）是独立的类或函数，接收计划节点并返回改写后的节点；它们通过 `LogicalOperatorVisitor` 或手写递归遍历整个计划树。第三，带代价的规则（`JOIN_ORDER` 用动态规划/DPHyp 枚举连接顺序，`BUILD_SIDE_PROBE_SIDE` 根据基数估计选 build 侧）先读取 `STATISTICS_PROPAGATION` 传下来的统计信息，再据此选择。三类规则都经由 `RunOptimizer` 的统一外壳执行：检查是否禁用、计时、执行、验证。

### 优化入口与「简单计划快速通道」

计划级优化的入口在优化器类里，它接收一棵已经绑定完成的逻辑计划，把它存到自己的计划成员里，调用内置优化器序列，最后返回这棵树。内置序列的开头先做一次判断：如果这棵计划属于简单且常见、不会被后续改写影响的情形，就直接跳过中间的大部分规则（注释里的说法是跳过那些不受改写影响的简单计划）。这种快速通道的做法说明规则序列并非每次都从头跑到尾；后面的「可选聚合配方」等规则也各自带有条件开关，由设置项决定是否启用。语句级的优化入口则在绑定之前对语句对象做一次前置改写，并检查优化器总开关。

## 一次操作里数据怎么变



### 一条 AVG 查询计划被改写的样子

初始计划（自上而下）：`ORDER_BY city` → `AGGREGATE avg(amount) GROUP BY city` → `FILTER amount > 100` → `SCAN orders`。

1. `EXPRESSION_REWRITER`：表达式树上 `amount > 100` 已是简单比较，可能被整理成 `100 < amount` 之类的规范形式；`avg(amount)` 这个聚合表达式可能被标记。
2. `AGGREGATE_FUNCTION_REWRITER`：`avg(amount)` 被改写成 `sum(amount) / count(amount)`；聚合节点现在计算的是 `sum` 与 `count` 两个原语，输出投影里再做一个除法。改写只发生在聚合函数与计划结构上，语义等价。
3. `FILTER_PULLUP` / `FILTER_PUSHDOWN`：`FILTER amount > 100` 被压到 `SCAN orders` 里，成为扫描的过滤条件；这样列扫描可以只取满足条件的行（甚至跳过不满足的列段）。
4. `REDUNDANT_ORDER`：若上层（例如一个吞掉排序的算子）并不需要排序，`ORDER_BY` 可能被删掉；本例中最终 `ORDER BY city` 是输出所要求的，保留。
5. `PROJECTION_PULLUP`、`UNUSED_COLUMNS`：只保留用到的列（`city`、`amount`），不再需要 `orders` 的全部列。
6. 这个过程中每条规则执行之后 `Verify(*plan)` 都会检查；任一步破坏了计划不变量都会在开发时立刻暴露。

### 一条过滤节点在三步里的位移

设想一个带连接的计划：连接节点之上有一个过滤 `a.x = 5 AND a.y > 10`。第一步过滤上拉把位于连接上方、可拆开的过滤条件拉到固定位置，让后续判断更容易；第二步过滤下推把它拆成两部分：只涉及 `a` 的两个条件下推到 `a` 的扫描上成为扫描谓词，涉及两表的条件留在连接上作为连接条件；第三步连接消除与连接顺序选择在此基础上工作——`a.x = 5` 已经是单表等值过滤，如果它是一个很小的选区，连接顺序枚举会倾向于把 `a` 放在先扫描的一侧。每一步之后都验证计划：列引用的编号仍是上层投影里的那些、类型没变、引用的孩子列确实存在。到列剪枝规则运行时，连接的另一侧若只用到 `b.z` 一列，扫描 `b` 处会只剩 `z` 一个输出列。

### 每执行一条规则前后，剖析记录怎么变

规则外壳在进入回调之前先开一个计时器，记下它对应的规则名；回调里对整棵计划树做的遍历与改写全部计入这条规则的耗时；回调返回后计时器析构，把这一段耗时加到剖析器里该规则名名下的总时长与调用次数上。因为序列中同一个规则名可能出现多次（例如标记连接的化简出现三次），统计是按规则名汇总的，而不是按出现位置，所以一处统计会覆盖这条规则被反复调用的全部时间。若在会话设置里禁用了某条规则，规则外壳在开头就返回，剖析器里则留下零耗时（或没有记录）。在解释分析的输出里，优化阶段便是按这张规则名到耗时的表列出各规则花在改写上的时间，帮助判断优化本身是否成了瓶颈。

## 边界与常见误解


1. **「优化器会为任意查询找全局最优计划」——不是。** 它是一串固定顺序的启发式/模式改写；连接顺序搜索是其中 `JOIN_ORDER` 一条规则的事，其他规则按序各做各的改写。
2. **「规则的顺序可以随意调换」——不行。** 多条规则有明确的先后约束：`SELF_JOIN_AGGREGATE` 与 `JOIN_TO_SEMI_JOIN` 必须在 `FILTER_PUSHDOWN` 前，`JOIN_ELIMINATION` 在 `JOIN_ORDER` 前，等等；顺序就是语义的一部分。
3. **「每条规则只执行一次」——不一定。** 同一个规则名可以在序列里出现多次（如 `MARK_JOIN_SIMPLIFIER`、`CTE_INLINING`），因为它是一种可重复调用的改写而非一次性阶段。
4. **「被禁用的规则会改变查询结果」——不会。** 规则都是等价变换；禁用某条只影响计划形状与性能，不改变语义（若改变则是规则 bug）。
5. **「表达式改写会改计划结构」——EXPRESSION_REWRITER 只改表达式树。** 注释明说它「does not change the logical plan structure, but only simplifies the expression trees」。
6. **「规则的名字是稳定的对外 API」——不是。** 规则列表随版本变化（本仓 63 次调用）；`OptimizerType` 主要用于开关、计时与调试。

7. **「规则序列是执行计划的一部分，会被序列化」——不会。** 规则序列只是优化过程中的一系列改写；最终交给执行引擎的是改写后的物理计划，规则名不会出现在执行计划里（它们只出现在剖析与禁用设置里）。
8. **「某条规则的改写对每种计划都有效」——不是。** 规则各自只匹配特定的计划模式，不匹配时什么也不做；这也是固定顺序可行、且可以放心让每条规则遍历整棵树的原因。

## 关键取舍


**源码事实：** `src/optimizer/optimizer.cpp` 的 `RunOptimizer` 依次执行 `context.InterruptCheck()`、`if (OptimizerDisabled(type)) return`、`StartProfiler(type)`、`callback()`、`Verify(*plan)`；`:145` 的 `OptimizeStatement` 先检查 `EnableOptimizerSetting`；`:367` 的注释写「then we perform the join ordering optimization / this also rewrites cross products + filters into joins and performs filter pushdowns」；`:414` 说 `JOIN_ELIMINATION` 会跑第二次，因为「columns that only that join read are pruned in turn」。`ClearProjectionMaps`（`:124`）的注释解释 `RemoveUnusedColumns` 重新编号 binding 后必须清空 projection map。

**架构推论：** 固定顺序把规则间依赖写成代码顺序，可读性强；`OptimizerType` + `RunOptimizer` 又让每条规则可单独禁用/计时，便于诊断。**每条规则后 Verify** 牺牲一些优化时间，换来「错误定位到具体规则」的能力。

**架构推论：** 第二次 `JOIN_ELIMINATION` 与 `UNUSED_COLUMNS` 形成反馈回路，说明 DuckDB 承认规则之间会互相创造机会，而不是假装一次遍历就够。

**而有一处主核明显更强：执行路径与 EXPLAIN 共用代价。** 主核 `exec_explain.c` 注释强调「如果 EXPLAIN 自己算一遍代价、执行时再算一遍，两份代码迟早分叉」，因此 `exec_cost_decide` 是共同来源；DuckDB 的优化规则虽可计时，但 `EXPLAIN` 展示的是优化后计划，规则本身的取舍理由并不结构化可查。

### 固定顺序的代价与收益

固定顺序把「规则之间的依赖」写死成代码里的调用次序，优点是确定、易调试、每条规则可单独禁用；代价是这种偏序并不总是完备：某条规则可能「错过」一个在它之后才由另一条规则创造出来的机会（所以要靠注释精心安排次序，甚至让某条规则出现两次）。另一方面，顺序是线性扫描整个计划树——每条规则都可能遍历一遍，规则数一多，优化本身的时间也不可忽略；DuckDB 用「提前跳过简单计划」等做法减轻这部分开销。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/optimizer/optimizer.hpp` | `Optimizer` | 规则管线入口 |
| `src/optimizer/optimizer.cpp` | `RunOptimizer` | 单条规则执行/计时/验证 |
| `src/optimizer/optimizer.cpp` | `RunBuiltInOptimizers` | 固定顺序规则序列 |
| `src/include/duckdb/planner/planner.hpp` | `Planner` | 绑定后计划与优化入口 |

### 符号与文件对应

- `src/include/duckdb/optimizer/optimizer.hpp`：`Optimizer` 类声明（`Optimize`、`OptimizeStatement`、`RunOptimizer`、`RunBuiltInOptimizers`、`OptimizerDisabled`、`StartProfiler`、`Verify`、`LowerMandatoryAggregateRewrites`）。
- `src/optimizer/optimizer.cpp`：`Optimizer::Optimize`、`OptimizeStatement`、`RunBuiltInOptimizers`（63 次 `RunOptimizer` 调用）、`RunOptimizer`、`Verify`。
- `src/include/duckdb/planner/planner.hpp`、`src/planner/planner.cpp`：`Planner::CreatePlan`、`Planner::Optimize` 调用优化器。
- `src/include/duckdb/optimizer/expression_rewriter.hpp`：`ExpressionRewriter` 与 Finisher 机制。
- `src/include/duckdb/planner/logical_plan_verifier.hpp`：`LogicalPlanVerifier::Verify`。

## 参考



- [DuckDB 源码：optimizer.cpp](https://github.com/duckdb/duckdb/blob/main/src/optimizer/optimizer.cpp)
- [DuckDB 源码：optimizer.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/optimizer/optimizer.hpp)
- [DuckDB 源码：planner.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/planner/planner.hpp)
- [DuckDB 官方博客：查询优化器](https://duckdb.org/why_duckdb)

- [DuckDB 源码 Qt 编译注释（优化器规则列表在 optimizer.cpp 中按注释说明顺序编排）](https://github.com/duckdb/duckdb)
- [DuckDB 博客：查询优化器概述](https://duckdb.org/2021/06/25/query-execution.html)
- [DuckDB 源码：optimizer.cpp](https://github.com/duckdb/duckdb/blob/main/src/optimizer/optimizer.cpp)

- [DuckDB 博客：查询执行与优化器概览](https://duckdb.org/2021/06/25/query-execution.html)
- [DuckDB 源码：optimizer.cpp 的规则序列](https://github.com/duckdb/duckdb/blob/main/src/optimizer/optimizer.cpp)
- [DuckDB 源码仓库](https://github.com/duckdb/duckdb)

## 与主核 / AI 的关系

DuckDB 的 `Optimizer` 与主核 `engine/db/` 的代价决策在「**决策要可解释**」这一点上同构，但实现深度不同。主核 `src/query/exec_cost.c` 的 `exec_cost_decide(nrows, sel, out)` 只做顺序扫与索引扫二选一，`exec_explain.c` 直接复用同一函数打印 `Cost: seq = ... idx = ...` 与 `Decision: seq scan (cost_idx >= cost_seq)`——**EXPLAIN 与执行共用代价来源**，注释明确说两份代码迟早分叉。DuckDB 的 `RunBuiltInOptimizers` 则把几十条规则串成固定序列，每条由 `RunOptimizer(OptimizerType::X, lambda)` 包裹并单独计时、禁用、验证；`EXPLAIN` 展示的是优化后的计划树，但「哪条规则把它改成这样」并不结构化可查。

PG 风格的可观测面在这里更值得对照：`pg_settings.source` 能查一个配置是默认、文件还是会话设置；DuckDB 的 `Settings::Get<EnableOptimizerSetting>` 能读开关却不暴露来源。主核虽然小，但 `src/common/config.h` 的常量与运行时设置分离，至少保留了类似 `pg_settings.source` 的语义空间。

对 agent 工程最直接的价值有五条。其一，**规则要可枚举、可禁用**：把 agent 规划步骤做成 `OptimizerType` 这样的枚举，出问题时能逐条关掉定位。其二，**规则顺序要注释前置条件**：DuckDB 在 `FILTER_PUSHDOWN` 前后安排 `MARK_JOIN_SIMPLIFIER` 并写明理由，agent 的 planning 阶段也应标注依赖。其三，**每条规则后做结构校验**：`Verify(*plan)` 让错误定位到具体规则，agent 每步产物都应有 schema 校验。其四，**决策理由要可查询**：主核 `EXPLAIN` 打印 `Decision:` 行是范例，agent 的路由/规划决策应留下结构化理由。其五，**优化与执行的计时必须分离**：`StartProfiler(OptimizerType)` 与 `Pipeline::GetProgress` 分开记录，agent trace 才能区分「规划慢」与「执行慢」。
