---
project: duckdb
feature: expression-executor
title: 表达式批量求值与选择向量
page_type: feature
schema_version: 1
refs:
  - path: src/include/duckdb/execution/expression_executor.hpp
    symbols: [ExpressionExecutor, Execute, ExecuteExpression, SelectExpression, InitializeState]
  - path: src/execution/expression_executor.cpp
    symbols: [ExpressionExecutor, Execute, ExecuteExpression, SelectExpression, EvaluateScalar]
---
## 一句话职责

`ExpressionExecutor` 把一棵绑定后的表达式树按整个 `DataChunk` 求值到 `Vector`，并把布尔表达式转成选择向量。

## 机制是什么

表达式执行器是向量化模型的「计算侧」。它持有三个关键字段：`vector<const Expression *> expressions`（待求值表达式）、`DataChunk *chunk`（当前物理算子的输入块，用来解析列引用并决定输出基数）和 `vector<unique_ptr<ExpressionExecutorState>> states`（每个表达式的中间状态）。类注释直接说明它的职责是「executing a set of expressions and storing the result in a data chunk」。

`ExpressionExecutor` 提供两类输出：一是 `Execute`/`ExecuteExpression` 写入 `Vector` 或整张 `DataChunk`；二是 `SelectExpression` 把布尔结果转成 `SelectionVector`，并且区分 `true_sel` 与 `false_sel` 两路。后者是过滤算子（`PhysicalFilter`）的基础——它只产生行索引，不物化布尔列。

`EvaluateScalar` 是同一执行器的特例：构造一个只含单个表达式的执行器，执行到 `Vector result`，断言结果是 `CONSTANT_VECTOR`，再 `result.GetValue(0)` 折叠成常量。这让常量折叠与批量求值共用一条代码路径，而不是两套实现。

## 怎么实现的

`ExpressionExecutor::Execute`（`:115`）先 `SetChunk(input)`，断言 `expressions.size() == result.ColumnCount()`，逐列 `ExecuteExpression(i, result.data[i])`，最后 `result.SetChildCardinality(input ? input->size() : 1)` 并 `result.Verify(...)`。注意没有输入时基数取 1——这是常量表达式路径。

`ExecuteExpression(idx_t expr_idx, Vector &result)`（`:166`）断言结果类型 id 与表达式返回类型一致，然后调用私有重载 `Execute(*expressions[expr_idx], states[expr_idx]->root_state.get(), nullptr, chunk ? chunk->size() : 1, result)`。这里 `sel == nullptr` 表示「处理全部行」，`count` 来自输入 chunk 的 size。带 `sel`/`count` 的重载（`:172`）则把计算限制在选定行上——过滤后的投影因此不必重算未选中的行。

`SelectExpression`（`:150`）断言只有一个表达式、`current_count <= input.size()`，然后调用 `Select(*expressions[0], states[0]->root_state.get(), current_sel.get(), current_count, true_sel.get(), false_sel.get())`。返回的是选中的元组数；`current_sel` 允许在一个已有选择集上二次过滤。

状态初始化走 `InitializeState` 的重载族：`BoundReferenceExpression`、`BoundCaseExpression`、`BoundConjunctionExpression`、`BoundConstantExpression`、`BoundFunctionExpression` 等各有专用 `ExpressionState`。`Execute(...)` 也有对应重载，因此短路求值（`AND`/`OR`）、CASE 分支、函数调用都能复用同一批输入而不重复分配。

`EvaluateScalar`（`:181`）里有 `D_ASSERT(allow_unfoldable || expr.IsFoldable())` 与 `D_ASSERT(allow_unfoldable || result.GetVectorType() == VectorType::CONSTANT_VECTOR)`；`TryEvaluateScalar` 捕获除 `InternalException` 外的所有异常并返回 false。这把「优化期常量折叠失败」变成可恢复的探测，而不是查询失败。

## 关键取舍

**源码事实：** `src/include/duckdb/execution/expression_executor.hpp` 的类注释是「ExpressionExecutor is responsible for executing a set of expressions and storing the result in a data chunk」；头文件里 `Execute(DataChunk *input, DataChunk &result)` 有多个重载，`SelectExpression` 接受 `true_sel`/`false_sel` 与 `current_sel`；`src/execution/expression_executor.cpp` 的 `Execute` 在末尾调用 `result.SetChildCardinality(input ? input->size() : 1)` 与 `result.Verify(context.GetDatabase())`；`:200` 的 `TryEvaluateScalar` 捕获除 `InternalException` 外的所有异常。

**架构推论：** 一个执行器同时服务「批量求值」与「常量折叠」，避免了两种路径的行为分叉——`EvaluateScalar` 断言结果为 `CONSTANT_VECTOR` 就把二者统一。**双选择向量（true/false）**让分区/CASE 类算子一次求值分流，不必跑两遍表达式。

**架构推论：** 每表达式一个 `ExpressionExecutorState` 增加内存开销，但换来短路求值与 lambda 捕获所需的持久状态；`ClearExpressions` 一次清空所有状态，生命周期简单。

**架构推论：** `ExecuteErrorCapture` 把 TRY/HAS_ERROR 的逐行失败语义纳入同一框架，说明错误也是向量化数据（validity + error_flags），而不是控制流异常。

**而有一处主核明显更强：执行可观测面。** 主核 `exec_explain.c` 虽只输出 cost_seq/cost_idx，但至少让「为什么选这条路径」可查；DuckDB 的执行器本身没有把每表达式的耗时/行数写进可查询视图，agent 要做细粒度 trace 只能靠外部插桩。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/execution/expression_executor.hpp` | `ExpressionExecutor` | 批量表达式求值器 |
| `src/include/duckdb/execution/expression_executor.hpp` | `states` / `chunk` | 每表达式状态与输入块 |
| `src/execution/expression_executor.cpp` | `Execute` | 整批逐列求值 |
| `src/execution/expression_executor.cpp` | `ExecuteExpression` | 带 selection 的子集求值 |
| `src/execution/expression_executor.cpp` | `SelectExpression` | 布尔结果转选择向量 |
| `src/execution/expression_executor.cpp` | `EvaluateScalar` | 常量折叠特例 |

## 参考

- [DuckDB 源码：expression_executor.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/execution/expression_executor.hpp)
- [DuckDB 源码：expression_executor.cpp](https://github.com/duckdb/duckdb/blob/main/src/execution/expression_executor.cpp)
- [DuckDB 文档：SQL 执行](https://duckdb.org/docs/sql/introduction)

## 与主核 / AI 的关系

主核 `engine/db/` 的 `src/query/exec_eval.c` 提供 `eval_where(e, bc, cols, ncols, ...)`，在 `BatchCtx` 上按列求 WHERE，并用 `bc->marks + depth * VEC_BATCH` 的多层标记栈处理嵌套布尔表达式。这与 `ExpressionExecutor::SelectExpression` 的 `true_sel`/`false_sel` 双路选择向量在语义上同构：**都是把谓词求值结果压缩成行索引，而不是物化布尔列**。主核的 SPI（`src/spi/pushdown.h`）还允许访问方法声明 `AM_CAP_BATCH_SCAN`/`AM_CAP_BATCH_DECODE`，把过滤下推到模态层——DuckDB 的 `compression_filter_t` 回调是同一角色。

差距也很清楚。DuckDB 的 `ExpressionExecutor` 用 `InitializeState` 重载族为 `BoundCaseExpression`、`BoundConjunctionExpression`、`BoundFunctionExpression` 等分别建状态，短路求值与 lambda 捕获都有专门入口；主核 `exec_eval.c` 是 C 语言的手写递归，没有「每节点一个状态对象」的模型。DuckDB 的 `ExecuteErrorCapture` 支持 TRY/HAS_ERROR 逐行捕获错误；主核没有等价的容错求值。可观测性方面，PostgreSQL 有 `EXPLAIN ANALYZE` 的 per-node rows/loops，主核 `exec_explain.c` 只打印路径与两个代价（`Cost: seq = ... idx = ...`），DuckDB 则通过 `StartProfiler(OptimizerType)` 与 `Pipeline::GetProgress` 把优化和执行的耗时/进度分开记录。

对 agent 工程的启示有五条。其一，**谓词求值输出稀疏集**：agent 过滤文档/工具结果时用 ID 列表而非布尔副本。其二，**为每个表达式节点建可复用状态**：agent 的多步 plan 节点应持有自己的游标与缓存。其三，**短路与错误捕获同路**：agent 的 fallback 链要能在不中断整体的情况下跳过错眠节点。其四，**常量折叠复用批量路径**：避免「单条走一套、批量走另一套」的分叉。其五，**把优化与执行的耗时分开记**：agent 的 trace 里应能区分「规划花了多久」和「执行花了多久」。
