---
project: ag2
feature: tool-execution
title: 工具执行器与代码执行沙箱
page_type: feature
schema_version: 1
refs:
  - path: ag2/tools/executor.py
    symbols: [ToolExecutor, execute_tools, ToolCallsEvent, ToolResultEvent, ClientToolCallEvent]
  - path: ag2/tools/sandbox/local.py
    symbols: [LocalSandbox, SandboxBase, exec]
  - path: ag2/tools/builtin/code_execution.py
    symbols: [CodeExecutionTool, CodeExecutionToolSchema]
---
## 一句话职责

`ToolExecutor` 把模型返回的一批工具调用并行执行成事件结算，`LocalSandbox` 把代码执行收敛到子进程与受限工作目录，`CodeExecutionTool` 用供应商中立的 schema 把「代码执行」声明成能力。

## 机制是什么

**执行不是回调，是事件结算。** `ToolExecutor.register` 在回合作用域里订阅 `context.stream.where(ToolCallsEvent)`，处理器是 `EventHandler(self.execute_tools)`；每个工具各自注册自己的 `ToolCallEvent`，最后由一个兜底订阅者 `_tool_not_found(known_tools)` 保证「未知工具名」也能产事件。**「谁响应哪个事件」完全由事件类型与条件决定，没有中心化的分发表。**

**`execute_tools` 的核心是并发与归并。** 它对 `event.calls` 逐个 `asyncio.ensure_future(_execute_call(...))` 再 `asyncio.gather`——一批工具调用并行跑。归并时按结果类型分三支：`ClientToolCallEvent` 收集到 `client_calls`，`ToolErrorEvent` 收进 results，`ToolResultEvent` 若 `result.final` 为真则整回合提前收尾。`_execute_call` 本身是「发一个 `ToolCallEvent`，再 `context.stream.get(...)` 等待匹配 `parent_id` 的三类结果事件之一」——**工具执行是事件往返，不是函数返回**。

**`LocalSandbox` 是真正落地代码执行的沙箱。** `_resolve_workdir_path` 的 docstring 明确：绝对路径被拒绝，写入被限制在 `host_workdir`，符号链接逃逸通过 resolve 与 `is_relative_to` 检查阻断；`_kill` 在 POSIX 上 `os.killpg(process.pid, signal.SIGKILL)` 杀掉整个进程组；`_run_subprocess` 接受 `timeout` 与 `max_output`，被取消时通过 `_ExecCancelledError` 通知工作线程。

**`CodeExecutionTool` 是能力声明而非执行器。** 它的 docstring 一句点明："Provider-neutral code execution capability. Each LLM client's mapper is responsible for converting this schema into the correct provider-specific API format."——**「声明」与「执行」在不同层：工具只声明，真正跑代码是供应商侧或沙箱侧**。

## 怎么实现的

`execute_tools` 的异常分支是最能体现成熟度的地方：`except (HumanInputError, asyncio.CancelledError)` 后先 `for task in tasks: task.cancel()` 再 `await asyncio.gather(*tasks, return_exceptions=True)` 把整批结算掉，然后 `raise`。注释逐条解释理由——`gather` 只传播第一个失败，其余兄弟任务会带着副作用继续跑；同一批兄弟工具的取消是普通 `CancelledError`（不是 `Exception`），下游不会把它变成 `ToolErrorEvent`。**并且明确承认边界**："A *sync* tool is the limit of this: it runs in a worker thread via `sync_to_thread`, and a thread cannot be cancelled… Do not read the settling below as a guarantee that every side effect was stopped; it guarantees that none of them is still owed a result."

`final` 分支的处理同样精确：`if result.final:` 要求 `len(result.parts) != 1` 就抛 `ValueError("ToolResult with final=True must have exactly one part")`；把整批结果先 `history.append` 再 `context.send(ModelResponse(..., response_force=True))`，注释解释："Record the whole batch before its final reply, so a later turn replays every call with its result. Publishing the `ToolResultsEvent` would trigger another model call."——**「final 工具结束回合」要求不触发新一轮模型调用**。

`client_calls` 分支把模型原始调用的 provider 字段与中间件批准的 name/arguments 合并（`_client_call_for_response` 复制 `call` 再覆写 name/arguments 并清空 `_serialized_arguments` 缓存）——**「客户端工具由前端执行」时不能丢供应商字段**。

## 关键取舍

**源码事实：** `ag2/tools/executor.py`（206 行）定义 `class ToolExecutor`（`register` 用 `context.stream.where(ToolCallsEvent).sub_scope(EventHandler(self.execute_tools))`；`execute_tools` docstring-less 但注释逐条解释 gather 与取消的语义边界："Do not read the settling below as a guarantee that every side effect was stopped"）、`_settle_for_final_turn`（"A final result ends the turn before client calls are handed to the client, so nothing will ever answer them"）、`_execute_call`（`HumanInputError` 必须 re-raise："an approval that was never asked for must not read as one"）、`_tool_not_found`（"Build via from_call so the event always carries a populated `result`"）；`ag2/tools/sandbox/local.py` 定义 `_resolve_workdir_path`（"Absolute paths are rejected…Symlink escapes are guarded"）、`_kill`（`os.killpg`）、`class LocalSandbox(SandboxBase)`；`ag2/tools/builtin/code_execution.py` 定义 `class CodeExecutionTool(Tool)`（docstring "Provider-neutral code execution capability"）与 `class CodeExecutionToolSchema(ToolSchema)`。

**架构推论：** 「事件结算而非直接回调」让工具执行与回合推进解耦，代价是每次调用多一次事件往返与 `get` future。

**架构推论：** 「并行 gather + 整批结算」在部分失败时保证不留悬空结果，但承认同步工具的副作用无法中止——这是诚实的边界声明。

**架构推论：** 「声明/执行分层」让同一个 `CodeExecutionTool` 能被不同供应商映射成各自的沙箱，也允许本地 `LocalSandbox` 承担执行。

**而有一处主核明显更强：**「执行计划与执行统计要可查询」。PG 有 `EXPLAIN ANALYZE` 的每算子耗时、`pg_stat_statements` 的工具级统计；ag2 的工具批次没有耗时、重试与失败率的可查询面。

对 agent 工程的四条启示：其一，工具执行用事件往返，便于观测与拦截。其二，并行批次的失败要整批结算，不能留孤儿。其三，承认同步工具的取消边界，别宣称副作用可中止。其四，工具声明与供应商映射分层。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ag2/tools/executor.py` | `ToolExecutor` | 工具执行器 |
| `ag2/tools/executor.py` | `execute_tools` | 并行执行一批工具调用 |
| `ag2/tools/executor.py` | `ToolCallsEvent` / `ToolResultEvent` | 调用与结果事件 |
| `ag2/tools/executor.py` | `ClientToolCallEvent` | 交客户端执行的调用 |
| `ag2/tools/executor.py` | `_execute_call` | 单次调用的事件往返 |
| `ag2/tools/sandbox/local.py` | `LocalSandbox` | 本地子进程沙箱 |
| `ag2/tools/sandbox/local.py` | `SandboxBase` | 沙箱抽象基类 |
| `ag2/tools/sandbox/local.py` | `exec` | 受限执行入口 |
| `ag2/tools/builtin/code_execution.py` | `CodeExecutionTool` | 代码执行能力声明 |
| `ag2/tools/builtin/code_execution.py` | `CodeExecutionToolSchema` | 供应商中立 schema |

## 参考

- [AG2 源码：ag2/tools/executor.py](https://github.com/ag2ai/ag2/blob/main/ag2/tools/executor.py)
- [AG2 源码：ag2/tools/sandbox/local.py](https://github.com/ag2ai/ag2/blob/main/ag2/tools/sandbox/local.py)
- [Python asyncio.gather 文档](https://docs.python.org/3/library/asyncio-task.html#asyncio.gather)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

`ToolExecutor` 与代码执行沙箱与主核（多模态数据库内核）在「**一批操作怎么被执行、失败怎么收敛、副作用边界在哪**」这个问题上同构。

**其一，并行 gather 对应并行 Hash Join。** `execute_tools` 对一批工具调用并发执行再统一归并，与主核并行 Hash Join 的分区并行 + 结果归并同构——**独立单元并发、边界处同步**。

**其二，整批结算对应事务原子性。** 一个调用失败就取消整批并 settle 掉所有兄弟任务，与主核事务回滚同构——**批次内不留悬空结果**。但代码明确承认同步工具线程不可取消，这与主核 `VACUUM FULL` 不可中断的边界一样是诚实声明。

**其三，`final` 早停对应查询提前结束。** `final` 工具结果直接结束回合、不触发新一轮模型调用，与主核 `LIMIT` 触发执行器提前终止同构——**满足条件就不再继续**。

**其四，沙箱工作目录约束对应表空间与权限。** `_resolve_workdir_path` 拒绝绝对路径、阻断 symlink 逃逸，与主核的表空间目录约束与权限检查同构——**写入必须被限制在允许范围内**。

**而有一处主核明显更强：「每个算子的耗时与失败率要可查询」。** PG 有 `EXPLAIN ANALYZE`、`pg_stat_statements`、`pg_locks`，ag2 的工具批次没有耗时统计与重试记录——**跑了什么、跑了多久、失败过几次，必须能回答**。

对 agent 工程的四条启示：其一，工具执行用事件往返，便于观测与拦截。其二，并行批次失败要整批结算，不能留孤儿。其三，承认同步工具的取消边界。其四，沙箱必须约束路径与进程树。
