---
project: ag2
feature: tool-execution
title: 工具执行器与代码执行沙箱
page_type: feature
schema_version: 2
refs:
  - path: ag2/tools/executor.py
    symbols: [ToolExecutor, execute_tools, ToolCallsEvent, ToolResultEvent, ClientToolCallEvent]
  - path: ag2/tools/sandbox/local.py
    symbols: [LocalSandbox, SandboxBase, exec]
  - path: ag2/tools/builtin/code_execution.py
    symbols: [CodeExecutionTool, CodeExecutionToolSchema]
---

<figure class="wiki-viz" data-viz="ag2-b02-tool-execution" data-kind="flow-chart" data-title="AG2 工具执行器与代码执行沙箱：dbc 事件结算、gather 与 LocalSandbox"></figure>

## 一句话职责

`ToolExecutor` 把模型返回的一批工具调用并行执行成事件结算，`LocalSandbox` 把代码执行收敛到子进程与受限工作目录，`CodeExecutionTool` 用供应商中立的 schema 把「代码执行」声明成能力。

## 机制是什么

**执行不是回调，是事件结算。** `ToolExecutor.register` 在回合作用域里订阅 `context.stream.where(ToolCallsEvent)`，处理器是 `EventHandler(self.execute_tools)`；每个工具各自注册自己的 `ToolCallEvent`，最后由一个兜底订阅者 `_tool_not_found(known_tools)` 保证「未知工具名」也能产事件。**「谁响应哪个事件」完全由事件类型与条件决定，没有中心化的分发表。**

**`execute_tools` 的核心是并发与归并。** 它对 `event.calls` 逐个 `asyncio.ensure_future(_execute_call(...))` 再 `asyncio.gather`——一批工具调用并行跑。归并时按结果类型分三支：`ClientToolCallEvent` 收集到 `client_calls`，`ToolErrorEvent` 收进 results，`ToolResultEvent` 若 `result.final` 为真则整回合提前收尾。`_execute_call` 本身是「发一个 `ToolCallEvent`，再 `context.stream.get(...)` 等待匹配 `parent_id` 的三类结果事件之一」——**工具执行是事件往返，不是函数返回**。

**`LocalSandbox` 是真正落地代码执行的沙箱。** `_resolve_workdir_path` 的 docstring 明确：绝对路径被拒绝，写入被限制在 `host_workdir`，符号链接逃逸通过 resolve 与 `is_relative_to` 检查阻断；`_kill` 在 POSIX 上 `os.killpg(process.pid, signal.SIGKILL)` 杀掉整个进程组；`_run_subprocess` 接受 `timeout` 与 `max_output`，被取消时通过 `_ExecCancelledError` 通知工作线程。

**`CodeExecutionTool` 是能力声明而非执行器。** 它的 docstring 一句点明："Provider-neutral code execution capability. Each LLM client's mapper is responsible for converting this schema into the correct provider-specific API format."——**「声明」与「执行」在不同层：工具只声明，真正跑代码是供应商侧或沙箱侧**。

### 为什么用事件往返

工具执行与回合推进解耦 —— 代价是多一次事件往返。

### 为什么用事件往返而不是直接调用

执行与回合推进解耦 —— 可观测、可拦截。

### 为什么承认边界

诚实声明：不保证副作用停下，只保证没有欠的结果。

### 为什么先取消再结算

gather 只传播第一个 —— 兄弟任务要显式处理。

### 为什么要 results 收 error

失败也要能回去 —— 不是抛。

### 为什么把声明放工具层

供应商中立的 schema —— 各端映射。

### 为什么把沙箱约束在目录里

写入必须限制在允许范围 —— 安全。

### 为什么工具执行要事件化

与流总线一致 —— 可拦截。

### 为什么并发再归并

批内独立 —— 并发，边界同步。

### 为什么用 gather 而不是逐个 await

一批并行 —— 更快。

### 为什么错误要进 results

与成功结果统一 —— 一起归还。

## 怎么实现的

`execute_tools` 的异常分支是最能体现成熟度的地方：`except (HumanInputError, asyncio.CancelledError)` 后先 `for task in tasks: task.cancel()` 再 `await asyncio.gather(*tasks, return_exceptions=True)` 把整批结算掉，然后 `raise`。注释逐条解释理由——`gather` 只传播第一个失败，其余兄弟任务会带着副作用继续跑；同一批兄弟工具的取消是普通 `CancelledError`（不是 `Exception`），下游不会把它变成 `ToolErrorEvent`。**并且明确承认边界**："A *sync* tool is the limit of this: it runs in a worker thread via `sync_to_thread`, and a thread cannot be cancelled… Do not read the settling below as a guarantee that every side effect was stopped; it guarantees that none of them is still owed a result."

`final` 分支的处理同样精确：`if result.final:` 要求 `len(result.parts) != 1` 就抛 `ValueError("ToolResult with final=True must have exactly one part")`；把整批结果先 `history.append` 再 `context.send(ModelResponse(..., response_force=True))`，注释解释："Record the whole batch before its final reply, so a later turn replays every call with its result. Publishing the `ToolResultsEvent` would trigger another model call."——**「final 工具结束回合」要求不触发新一轮模型调用**。

`client_calls` 分支把模型原始调用的 provider 字段与中间件批准的 name/arguments 合并（`_client_call_for_response` 复制 `call` 再覆写 name/arguments 并清空 `_serialized_arguments` 缓存）——**「客户端工具由前端执行」时不能丢供应商字段**。

### 为什么整批结算

gather 只传播第一个失败 —— 兄弟任务要显式取消再结算。

### 为什么用 _ExecCancelledError

通知工作线程被取消 —— 一个异常。

### 为什么用 is_relative_to

判断是否在 host_workdir 内 —— 阻断逃逸。

### 为什么用 ensure_future

并行调度 —— 一批任务。

### 为什么用 return_exceptions

把取消当结果收 —— 不等它抛。

### 为什么用 asyncio.ensure_future

把协程调度成任务 —— 可取消。

### 为什么用 _client_call_for_response

provider 字段不能丢 —— 复制再覆写。

### 为什么用 get 等结果

按 parent_id 匹配 —— 一对一等。

### 为什么用 cancel 再 gather

一次性把整批结算完 —— 不留孤儿。

### 为什么用 ensure_future 而非 create_task

为了可取消 —— 包装。

### 为什么用 killpg

杀进程组 —— 连带子进程。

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

## 先讲个场景

### 场景一：执行是事件结算

ToolExecutor.register 在回合作用域里订阅 where(ToolCallsEvent) —— 处理器是 execute_tools。

### 场景二：一张并发批次

对 event.calls 逐个 ensure_future 再 gather —— 一批调用并行跑。

### 场景三：异常时整批取消

task.cancel() 后 gather(return_exceptions=True) —— 结算掉所有兄弟任务。

### 场景四：final 结果结束回合

result.final 为真 → 先 history.append 再 send —— 不再触发模型调用。

### 场景五：每个工具注册自己的事件

每个工具各自注册 ToolCallEvent —— 分散在工具侧。

### 场景六：client_calls 交前端

ClientToolCallEvent 收集到 client_calls —— 前端执行。

### 场景七：整批结果先入历史

Record the whole batch before its final reply —— 回放能看到每个调用。

### 场景八：ToolExecutor 206 行

executor.py —— 不长，但并发与取消都在里面。

### 场景九：两道订阅一个处理器

ToolCallsEvent 一批一个处理器 —— execute_tools。

### 场景十：代码执行能力声明

CodeExecutionTool —— 只声明不执行。

### 场景十一：整批结算不留悬空

一份调用失败，其余也结算 —— 不欠结果。

### 场景十二：final 工具结束本回合

final 结果不触发下一轮模型调用 —— 直接收尾。

## 数据结构长什么样

### ToolExecutor 的订阅

register → context.stream.where(ToolCallsEvent).sub_scope(EventHandler(self.execute_tools))。

### 三类结果事件

ClientToolCallEvent、ToolErrorEvent、ToolResultEvent —— 归并的三支。

### ToolExecutor 的 206 行

ag2/tools/executor.py —— 执行器文件不大。

### known_tools 与 _tool_not_found

兜底订阅者 —— 未知工具名也有结果事件。

### result.parts

ToolResultEvent 的内容 —— final 时要求恰好一个。

### LocalSandbox 的字段

host_workdir、timeout、max_output —— 沙箱的约束。

### 为什么 ToolCallsEvent 是批量

一批调用 —— event.calls。

### 为什么有 parent_id

结果事件与调用配对 —— 一个 id。

### 为什么 ToolResultEvent 带 final

标记是否结束回合 —— 布尔。

### 为什么还有 _serialized_arguments

缓存的序列化参数 —— 复写时清掉。

### 为什么 SandboxBase 是基类

沙箱抽象 —— LocalSandbox 继承。

### 为什么有 exec 入口

受限执行 —— 一个函数。

### 为什么有 results 聚合

失败与成功都要收 —— 一个列表。

### 为什么有 History 与 stream.send

历史与事件流是两条道 —— 各走各的。

### 为什么有 HumanInputError

人工输入错误 —— 要 re-raise。

### 为什么有 ToolCallsEvent

一批调用的事件 —— event.calls。

### 为什么有 ClientToolCallEvent

客户端执行的调用 —— 一种结果。

### 为什么有 ToolErrorEvent

失败结果 —— 也进 results。

### 为什么 executor 只有 206 行

事件机制让执行器变薄 —— 不是大循环。

### 为什么有 _serialized_arguments

序列化缓存 —— 复用。

### 为什么有 response_force

强制发响应 —— 一个参数。

### 为什么有 final 标记

工具结果结束回合 —— 布尔。

### 为什么有 ClientToolCallEvent 字段

provider 字段要保留 —— 不丢。

### 为什么有 _ExecCancelledError

取消通知 —— 内部异常。

### 为什么 ResultEvent 三支要分开

成功的、失败的、客户端的 —— 三类。

### 为什么有 tool_not_found 兜底

未知工具名 —— 也要报。

### 为什么有 cancel 处理

被取消是常态 —— 要处理。

### 为什么有 results 与 client_calls 两个收集器

两类结果 —— 各收各的。

### 为什么有 parts 的概念

结果是多 part 的 —— final 时只能一个。

### 结构小结

executor 的订阅（ToolCallsEvent 一处理器）、三类结果事件、results 与 client_calls 收集器、沙箱的 host_workdir 约束 —— 执行结构就这些。

### 为什么事件带 parent_id

结果与调用配对 —— 链。

### 为什么有 ToolExecutor 的 register

挂处理器 —— 作用域。

### 为什么有 EventHandler

处理器包装 —— 依赖注入。

### 为什么有 sub_scope

作用域绑定 —— 退出解绑。

### 为什么有 ToolExecutor 的 known_tools

兜底判定 —— 集合。

### 为什么有 handler 分发

按事件类型 —— 由 where 定。

### 为什么有 all_settled 的结果

结算保证 —— 没有悬空。

### 为什么结果要按 parent 分组

配对 —— 一类一个。

### 为什么有 host_workdir

沙箱的唯一可写根 —— 路径。


### 为什么 ToolResultsEvent 发不得

publishing ToolResultsEvent 会触发另一轮模型调用 —— final 路径不发它。

### 为什么要有客户端调用这一支

有些工具由前端执行 —— 必须把 provider 字段一并交出去。

### 为什么结果事件要携带 parts

结果是多 part 的 —— final 要求恰好一个。

### 为什么同步工具要 sync_to_thread

不阻塞事件循环 —— 但代价是不可取消。

## 一次操作里数据怎么变

### 一次 _execute_call

发 ToolCallEvent → stream.get(...) 等 parent_id 匹配的三类结果事件之一。

### 一次 _settle_for_final_turn

final 结果结束回合前，先把 client calls 也结算掉 —— 否则没东西回答它们。

### 一次 HumanInputError

必须 re-raise —— an approval that was never asked for must not read as one。

### 一次 _tool_not_found

Build via from_call so the event always carries a populated result。

### 一次 _kill

POSIX 上 os.killpg(process.pid, signal.SIGKILL) —— 杀整个进程组。

### 一次 被取消

_ExecCancelledError 通知工作线程 —— 被取消的路径。

### 一次 并行执行一批

ensure_future + gather —— 并行。

### 一次 兄弟任务被取消

CancelledError 不是 Exception —— 下游不会变 ToolErrorEvent。

### 一次 一次失败传播

gather 只传播第一个 —— 所以要整批结算。

### 一次 results 的归并

ToolErrorEvent 收进 results —— 一起返回。

### 一次 ModelResponse 发送

response_force=True —— 强制。

### 一次 沙箱 kill

进程组被杀 —— POSIX。

### 一次 一个工具的调用

发 ToolCallEvent → get 等 —— 往返。

### 一次 一次 client call 的合并

_client_call_for_response —— 覆写 name 与 arguments。

### 一次 一个未知工具

_tool_not_found 兜底 —— 有结果。

### 一次 一次 settle

整批结算 —— 不欠结果。

### 一次 一次 response_force

response_force=True —— 强制发响应。

### 一次 一次进程组 kill

os.killpg —— POSIX 杀进程组。

### 一次 一次调用结束

结果事件被 gather 归并 —— 三支。

### 一次 一次 stdio 读取

timeout 与 max_output —— 沙箱约束。

### 一次 一次相对路径

resolve 后 is_relative_to —— 检查。

### 一次 一次绝对路径

被拒绝 —— 报错。

### 一次 一次符号链接

resolve 后检查 —— 逃逸被阻断。

### 一次 一次客户端的调用

ClientToolCallEvent 收进 client_calls —— 交给前端。

### 一次 一次 sync 工具调用

在线程里跑 —— 不可取消。

### 一次 一次异步工具调用

协程可被取消 —— CancelledError。

### 一次 一次错误

ToolErrorEvent 进 results —— 不抛。

### 一次 一次 final 的 history 写入

整批结果先入历史 —— 再回复。

### 一次 一次结果发布

publishing ToolResultsEvent 会触发模型调用 —— 所以不发。

### 一次 一次沙箱超时

timeout 到 —— 杀进程组。

### 一次 一次结果收集

results.append —— 只一次。

### 一次 一次错误收集

ToolErrorEvent 也进 results。

### 一次 一次客户端调用收集

client_calls 分开收。

### 一次 一次取消的传播

CancelledError 传播 —— 要 re-raise。

### 一次 一次 workdir 的 resolve

_path 检查 —— 绝对路径拒。

### 一次 一次 max_output

输出截断 —— 沙箱参数。

### 一次 一次结果给前端

client_calls 交给 frontend —— 执行。

### 一次 一次 _execute_call 的等待

工具事件往返 —— 等结果。

### 一次 一次某任务失败

取消兄弟 —— 再结算。

### 一次 一次同步函数的线程

sync_to_thread —— 线程。

### 一次 一次子进程超时

killpg —— 杀组。

## 边界与常见误解

- 不是每个工具调用都直接返回：工具执行是事件往返，不是函数返回。
- 不是 final 能带多个 part：len(result.parts) != 1 抛 ValueError。
- 不是取消能停掉同步工具：线程不可取消，只保证不欠结果。
- 不是 CodeExecutionTool 自己执行代码：它只是能力声明，执行在供应商或沙箱侧。

- 不是每次调用都靠中心分发表：谁响应由事件类型与条件决定。
- 不是取消后所有副作用都没了：同步线程停不了。
- 不是 final 后面还能等客户端调用：没东西会回答它们。
- 不是 CodeExecutionTool 会执行：它只声明能力。

- 不是所有工具调用都能取消：同步工具线程不可中断。
- 不是 final 就万事大吉：客户端调用没东西回答。
- 不是未知工具会静默：兜底订阅者会发结果事件。

- 不是沙箱能防所有逃逸：它靠 resolve 与 is_relative_to。

- 不是每个 event 都从中心分发：工具自己注册。
- 不是整批失败要抛：错误也收进 results。
- 不是 catch 之后什么都不做：先 cancel 再 gather。

- 不是没结果也可以结束：final 也会有结局。

- 不是每次调用都能取消：同步工具不行。
- 不是 final 之后还要发 ToolResultsEvent：会再触发模型。
- 不是客户端调用会等结果：交出去就完了。

- 不是沙箱能绝对安全：它只管路径与进程组。

- 不是每次调用都是独立执行：一批并行。
- 不是所有结果都要等：final 提前结束。
- 不是客户端调用有结果：交出去就结束。

- 不是错误能吞：HumanInputError 要抛。
