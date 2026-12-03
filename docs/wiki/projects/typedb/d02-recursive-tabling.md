---
project: typedb
feature: recursive-tabling
page_type: feature
schema_version: 1
refs:
  - path: compiler/executable/function/recursion_analyser.rs
    symbols: [determine_compilation_order_and_tabling_types, determine_post_order_and_cycle_breakers, assign_scc, FunctionTablingType, StronglyConnectedComponentID]
  - path: executor/read/tabled_functions.rs
    symbols: [TabledFunctions, CallKey, TabledFunctionState, TabledFunctionPatternExecutorState, FunctionTablingType]
  - path: executor/read/tabled_call_executor.rs
    symbols: [TabledCallExecutor, TabledCallResult, TabledCallExecutorState]
---
## 一句话职责

编译期 `determine_compilation_order_and_tabling_types` 找出函数依赖环并按强连通分量决定哪些函数需要 tabling；运行期 `TabledFunctions` 以 `(函数 ID, 实参)` 为键缓存答案表，配合挂起/恢复机制求值递归函数。本版本没有经典规则引擎，递归函数就是它的推导载体。

## 机制是什么

TypeDB 允许在查询 preamble 里定义函数，函数体本身由阶段与 return 操作构成，可再次调用其他函数，因此调用图可能成环。`recursion_analyser.rs` 先 `collect_dependencies` 从每个函数的 `FunctionCallBinding` 里抽出被调用函数 ID，构造正向依赖图；`determine_post_order_and_cycle_breakers` 用 DFS 的 open/closed 集合找出回边上的节点作为 `cycle_breakers`；再用 Kosaraju 在反向图上 `assign_scc` 给每个函数打上 `StronglyConnectedComponentID`。最终 `FunctionTablingType` 只有两种：`Tabled(scc)` 给断点函数，`Untabled` 给其他函数。

运行期 `TabledFunctions` 持有 `HashMap<CallKey, Arc<TabledFunctionState>>`，`CallKey` 由 `function_id` 与实参行组成。`get_or_create_function_state` 首次遇到某个 key 时，从 registry 取函数、用 `create_executors_for_function` 构造 `PatternExecutor`，按返回形态（Stream/Single/Check/Reduce）算出宽度，再以该函数的 `scc_id` 创建 `TabledFunctionState::build_and_prepare`。`TabledFunctionState` 内含 `RwLock<AnswerTable>` 与 `Mutex<TabledFunctionPatternExecutorState>`，后者保存 `suspensions`、`pattern_executor` 与参数注册表。

`TabledCallExecutor` 是调用点的执行器：`prepare` 把实参从输入行抽出来形成 `CallKey` 并记录 `next_table_row = 0`；`restore_from_suspension` 则从中断处继续。`TabledCallResult` 三态——`RetrievedFromTable`、`MustExecutePattern`、`Suspend`——精确表达了「已有答案/首次执行/递归挂起」三种路径。

## 怎么实现的

编译期排序与 tabling 决策发生在 `annotate_and_compile_query` 之前：先得到 `(post_order, tabling_types)`，确保被依赖的函数先编译，同时把环上函数标成 tabled。这样运行期遇到 `FunctionTablingType::Tabled(scc)` 才进入 `get_or_create_function_state`，非 tabled 函数直接按普通调用执行。

运行期遇到递归时，若目标 key 的答案表尚未完成，执行器返回 `Suspend`，把当前 `PatternSuspension`/`TabledCallSuspension` 记进 `QueryPatternSuspensions`。`may_prepare_to_retry_suspended` 遍历所有 tabled state，对能拿到锁且控制栈已空的执行器调用 `prepare_to_retry_suspended`：它先 `reset()` 再让 suspensions 准备从挂起点恢复，把 `pattern_executor` 设为从 0 恢复。注意它用 `try_lock` 跳过仍在其他栈上活跃的函数，避免重置正在执行的递归分支。`total_table_size()` 把各答案表行数累加，供诊断与资源观察。

## 关键取舍

**源码事实：** 断点函数由 DFS 回边确定；SCC 用 Kosaraju；`TabledFunctionState` 用 `RwLock` 保护答案表、`Mutex` 保护执行状态；重试前用 `try_lock` 跳过活跃分支；调用结果分三态。

**架构推论：**

- 编译期只标断点函数而非给 SCC 内全部函数 table，可以减少缓存表数量。
- `(函数 ID, 实参)` 作为 key 让同一函数在不同实参下独立 memoize，天然支持递归中的多实例。
- 挂起/恢复而非阻塞等待，使递归求值能与流水线的批次迭代共存。

**而有一处主核明显更强：** `engine/db/` 的图模态提供 `db_graph_walk`/`db_graph_hop` 这类显式多跳遍历 API，深度与方向是调用方参数，行为可预测；TypeDB 的递归求值依赖 SCC 分析、答案表与挂起恢复三层机制，正确路径更多。主核在「图遍历的可控性」上更强，TypeDB 换来了声明式递归与自动 memoize。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `compiler/executable/function/recursion_analyser.rs` | `determine_compilation_order_and_tabling_types` | 编译顺序与 tabling 决策 |
| `compiler/executable/function/recursion_analyser.rs` | `determine_post_order_and_cycle_breakers` | DFS 找循环断点 |
| `compiler/executable/function/recursion_analyser.rs` | `assign_scc` | Kosaraju 强连通分量 |
| `compiler/executable/function/recursion_analyser.rs` | `FunctionTablingType` | Tabled/Untabled 二态 |
| `compiler/executable/function/recursion_analyser.rs` | `StronglyConnectedComponentID` | SCC 标识 |
| `executor/read/tabled_functions.rs` | `TabledFunctions` | 按 CallKey 管理答案表 |
| `executor/read/tabled_functions.rs` | `CallKey` | 函数 ID + 实参的键 |
| `executor/read/tabled_functions.rs` | `TabledFunctionState` | 答案表与执行状态 |
| `executor/read/tabled_functions.rs` | `TabledFunctionPatternExecutorState` | 挂起与恢复容器 |
| `executor/read/tabled_call_executor.rs` | `TabledCallExecutor` | 调用点执行器 |
| `executor/read/tabled_call_executor.rs` | `TabledCallResult` | 命中/执行/挂起三态 |
| `executor/read/tabled_call_executor.rs` | `TabledCallExecutorState` | 活跃调用状态 |

## 参考

- [TypeDB 文档：函数与递归查询](https://typedb.com/docs/typeql/query/function)
- [TypeDB 官方仓库：函数表化机制](https://github.com/typedb/typedb/blob/master/executor/read/tabled_functions.rs)

## 与主核 / AI 的关系

对 agent 工程有五点启示：递归任务应在编译/规划期识别环并只标断点，而不是运行期无差别 memoize；以「函数 ID + 实参」为缓存键能自然支持多实例递归；答案表与执行状态分离并用不同锁保护，能让读命中与状态重置并发；`try_lock` 跳过活跃分支可避免递归自锁；挂起/恢复三态让长递归与流式执行共存。对照 `engine/db/` 的 `db_graph_walk` 显式深度参数，TypeDB 的递归更声明式但机制链更长。agent 若实现推理或工作流递归，应按需取用「断点识别 + 表化 + 挂起恢复」这套组合，并在文档中说明它并非通用规则引擎。
