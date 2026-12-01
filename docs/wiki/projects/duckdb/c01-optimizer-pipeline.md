---
project: duckdb
feature: optimizer-pipeline
title: 固定顺序的优化器规则管线
page_type: feature
schema_version: 1
refs:
  - path: src/include/duckdb/optimizer/optimizer.hpp
    symbols: [Optimizer, Optimize, RunBuiltInOptimizers, RunOptimizer]
  - path: src/optimizer/optimizer.cpp
    symbols: [Optimizer, OptimizeStatement, RunBuiltInOptimizers, RunOptimizer]
  - path: src/include/duckdb/planner/planner.hpp
    symbols: [Planner, CreatePlan, Optimize]
---
## 一句话职责

`Optimizer` 按固定顺序执行一串可单独禁用、计时和验证的逻辑计划改写规则。

## 机制是什么

DuckDB 的优化器是「规则管线」而不是「一次性遍历」。`Optimizer` 类暴露 `Optimize(unique_ptr<LogicalOperator> plan)`、`OptimizeStatement`、`RunBuiltInOptimizers`、`RunOptimizer(type, callback)`、`OptimizerDisabled(type)`、`StartProfiler(type)` 与 `Verify(op)`。这个 API 集合说明每条规则都是可寻址的：`OptimizerType` 枚举给出规则名，`RunOptimizer` 统一包裹执行与验证。

`optimizer.cpp` 的 `RunBuiltInOptimizers` 是一段很长的固定顺序调用序列，注释直接解释先后关系。例如「Rewrites AVG(x) -> SUM(x)/COUNT(x)」在聚合函数重写阶段；「remove ORDER BY operators whose order is discarded」在冗余排序阶段；过滤先 `FILTER_PULLUP` 再 `FILTER_PUSHDOWN`；连接顺序之前先 `JOIN_ELIMINATION`，并注明「removes the outer joins that can be removed before the join order is chosen」。**顺序本身就是优化器语义的一部分**，不是可随意打乱的规则包。

`Planner` 是上层入口：`CreatePlan(unique_ptr<SQLStatement>)` 把绑定后的语句变成逻辑计划，`Optimize()` 调用优化器，另有 `VerifyPlan` 与 `PrepareSQLStatement`。解析/绑定、逻辑计划、优化、物理计划在类边界上分开。

## 怎么实现的

`Optimizer::RunOptimizer`（`:102`）的流程：先 `context.InterruptCheck()`（长查询可中断），若 `OptimizerDisabled(type)` 直接返回；否则在 `{ auto optimizer_timer = StartProfiler(type); callback(); }` 作用域里执行并计时；若 `plan` 非空再 `Verify(*plan)`。`Verify` 调用 `LogicalPlanVerifier::Verify(context, op)`。因此每条规则之后都有结构校验，错误能定位到具体规则。

`OptimizeStatement`（`:145`）先检查 `EnableOptimizerSetting`，若存在远端 catalog 则额外跑 `RemotePushdownOptimizer`。这说明「优化」既包括本地计划改写，也包括跨 catalog 的远程下推。

`RunBuiltInOptimizers` 里的顺序值得逐条记忆（摘录）：`EXPRESSION_REWRITER` → `CTE_INLINING` → `SELF_JOIN_AGGREGATE` → `JOIN_TO_SEMI_JOIN` → `SCALAR_AGGREGATE_MERGE` → `AGGREGATE_FUNCTION_REWRITER` → `REDUNDANT_ORDER` → `FILTER_PULLUP` → `MARK_JOIN_SIMPLIFIER` → `FILTER_PUSHDOWN` → `DUPLICATE_ELIMINATED_DOMAIN` → `CTE_FILTER_PUSHER` → `REGEX_RANGE` → `IN_CLAUSE` → `DELIMINATOR` → `GROUPING_SETS` → `CTE_INLINING`（第二次）→ `EMPTY_RESULT_PULLUP` → `SET_OPERATION_AGGREGATE` → `WINDOW_SELF_JOIN` → `PROJECTION_PULLUP` → `JOIN_ELIMINATION` → `JOIN_ORDER` → `UNUSED_COLUMNS`。其中 `JOIN_ELIMINATION` 与 `UNUSED_COLUMNS` 在列裁剪后还会再跑一轮，注释说「a second run after UNUSED_COLUMNS removes the ones only column pruning exposes」——规则之间存在有意的反馈回路。

`ClearProjectionMaps`（`:124`）是顺序依赖的例子：`RemoveUnusedColumns` 会重新编号 binding，先清空 projection map，否则 `RemapProjectionMap` 可能把旧 binding 错配到新列。

## 关键取舍

**源码事实：** `src/optimizer/optimizer.cpp` 的 `RunOptimizer` 依次执行 `context.InterruptCheck()`、`if (OptimizerDisabled(type)) return`、`StartProfiler(type)`、`callback()`、`Verify(*plan)`；`:145` 的 `OptimizeStatement` 先检查 `EnableOptimizerSetting`；`:367` 的注释写「then we perform the join ordering optimization / this also rewrites cross products + filters into joins and performs filter pushdowns」；`:414` 说 `JOIN_ELIMINATION` 会跑第二次，因为「columns that only that join read are pruned in turn」。`ClearProjectionMaps`（`:124`）的注释解释 `RemoveUnusedColumns` 重新编号 binding 后必须清空 projection map。

**架构推论：** 固定顺序把规则间依赖写成代码顺序，可读性强；`OptimizerType` + `RunOptimizer` 又让每条规则可单独禁用/计时，便于诊断。**每条规则后 Verify** 牺牲一些优化时间，换来「错误定位到具体规则」的能力。

**架构推论：** 第二次 `JOIN_ELIMINATION` 与 `UNUSED_COLUMNS` 形成反馈回路，说明 DuckDB 承认规则之间会互相创造机会，而不是假装一次遍历就够。

**而有一处主核明显更强：执行路径与 EXPLAIN 共用代价。** 主核 `exec_explain.c` 注释强调「如果 EXPLAIN 自己算一遍代价、执行时再算一遍，两份代码迟早分叉」，因此 `exec_cost_decide` 是共同来源；DuckDB 的优化规则虽可计时，但 `EXPLAIN` 展示的是优化后计划，规则本身的取舍理由并不结构化可查。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/optimizer/optimizer.hpp` | `Optimizer` | 规则管线入口 |
| `src/optimizer/optimizer.cpp` | `RunOptimizer` | 单条规则执行/计时/验证 |
| `src/optimizer/optimizer.cpp` | `RunBuiltInOptimizers` | 固定顺序规则序列 |
| `src/include/duckdb/planner/planner.hpp` | `Planner` | 绑定后计划与优化入口 |

## 参考

- [DuckDB 源码：optimizer.cpp](https://github.com/duckdb/duckdb/blob/main/src/optimizer/optimizer.cpp)
- [DuckDB 源码：optimizer.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/optimizer/optimizer.hpp)
- [DuckDB 源码：planner.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/planner/planner.hpp)
- [DuckDB 官方博客：查询优化器](https://duckdb.org/why_duckdb)

## 与主核 / AI 的关系

DuckDB 的 `Optimizer` 与主核 `engine/db/` 的代价决策在「**决策要可解释**」这一点上同构，但实现深度不同。主核 `src/query/exec_cost.c` 的 `exec_cost_decide(nrows, sel, out)` 只做顺序扫与索引扫二选一，`exec_explain.c` 直接复用同一函数打印 `Cost: seq = ... idx = ...` 与 `Decision: seq scan (cost_idx >= cost_seq)`——**EXPLAIN 与执行共用代价来源**，注释明确说两份代码迟早分叉。DuckDB 的 `RunBuiltInOptimizers` 则把几十条规则串成固定序列，每条由 `RunOptimizer(OptimizerType::X, lambda)` 包裹并单独计时、禁用、验证；`EXPLAIN` 展示的是优化后的计划树，但「哪条规则把它改成这样」并不结构化可查。

PG 风格的可观测面在这里更值得对照：`pg_settings.source` 能查一个配置是默认、文件还是会话设置；DuckDB 的 `Settings::Get<EnableOptimizerSetting>` 能读开关却不暴露来源。主核虽然小，但 `src/common/config.h` 的常量与运行时设置分离，至少保留了类似 `pg_settings.source` 的语义空间。

对 agent 工程最直接的价值有五条。其一，**规则要可枚举、可禁用**：把 agent 规划步骤做成 `OptimizerType` 这样的枚举，出问题时能逐条关掉定位。其二，**规则顺序要注释前置条件**：DuckDB 在 `FILTER_PUSHDOWN` 前后安排 `MARK_JOIN_SIMPLIFIER` 并写明理由，agent 的 planning 阶段也应标注依赖。其三，**每条规则后做结构校验**：`Verify(*plan)` 让错误定位到具体规则，agent 每步产物都应有 schema 校验。其四，**决策理由要可查询**：主核 `EXPLAIN` 打印 `Decision:` 行是范例，agent 的路由/规划决策应留下结构化理由。其五，**优化与执行的计时必须分离**：`StartProfiler(OptimizerType)` 与 `Pipeline::GetProgress` 分开记录，agent trace 才能区分「规划慢」与「执行慢」。
