---
project: agno
feature: agent-loop
title: Agent 主循环与运行器
page_type: feature
schema_version: 2
refs:
  - path: libs/agno/agno/agent/_run.py
    symbols: [_run, run_dispatch, _arun, register_run, checkpoint_run]
  - path: libs/agno/agno/run/base.py
    symbols: [RunContext, RunStatus]
---

<figure class="wiki-viz" data-viz="agno-a01-agent-loop" data-kind="flow-chart" data-title="Agno Agent 主循环与运行器：十六步清单、取消注册表与检查点"></figure>

## 一句话职责

`Agent._run` 把一次 agent 运行拆成十六个显式阶段，并统一处理取消、重试、检查点与持久化。

## 机制是什么

**Agno 没有把「跑一次 agent」藏进一个黑箱生成器里，而是把流程写成一份可阅读的清单。** `agent/_run.py` 中 `_run` 的 docstring 原文列出 16 步：

1. Read or create session；
2. Update metadata and session state；
3. Resolve dependencies；
4. Execute pre-hooks；
5. Determine tools for model；
6. Prepare run messages；
7. Start memory creation in background thread；
8. Reason about the task if reasoning is enabled；
9. Generate a response from the Model (includes running function calls)；
10. Update the RunOutput with the model response；
11. Store media if enabled；
12. Convert the response to the structured format if needed；
13. Execute post-hooks；
14. Wait for background memory creation；
15. Create session summary；
16. Cleanup and store the run response and session。

**这份清单不是装饰——它就是函数体的真实骨架。** 函数体先 `register_run(run_context.run_id)` 把本次运行登记进全局取消表，然后进入 `for attempt in range(agent.retries + 1)` 的重试循环，每个阶段之间穿插 `raise_if_cancelled(run_response.run_id)`。

**运行器层做了「同步/异步/流式/后台」四种形态的分发。** `run_dispatch` 与 `arun_dispatch` 是根据 `stream`、`background` 等参数选择具体执行路径的入口；底层对应 `_run` / `_run_stream` / `_arun` / `_arun_stream`。`RunContext`（`run/base.py` 18 行）携带 `run_id`、`session_id`、`output_schema`、`dependencies`、`authorization` 以及运行时解析出的 `tools` / `knowledge` / `members`——**它是整条运行链上唯一贯穿的上下文对象**。

### 为什么把流程写成清单

16 步让主循环可读、可插桩、可对照 —— 流程本身就是文档。

### 为什么检查点要限 tool-batch

每消息写一次太贵 —— 按工具批次折中。

### 为什么后台任务用 future

记忆与学习不阻塞模型调用 —— 第 14 步才等。

### 为什么 event 类型要放行

没有放行，取消处理器自己的事件也会被取消检查拦下。

### 为什么 run_id 先生成

取消追踪要在运行开始前就能找到它。

### 为什么十六步里先是 session

没有 session 就没有地方记消息与状态 —— 它是一切的前提。

### 为什么先解析选项再建上下文

依赖、过滤器、输出 schema 都是上下文的一部分 —— 外面先定。

### 为什么检查点只写位置

last_checkpoint_at_message_index 是索引 —— 恢复时从这重放。

### 为什么遥测要隔离失败

监控不能改变运行结果 —— 异常被吞。

### 为什么清单能当文档

读者从 docstring 就理解顺序 —— 不用先读实现。

## 怎么实现的

**取消是「全局注册表 + 多点检查」。** `_run` 开头 `register_run(run_context.run_id)`，收尾 `cleanup_and_store`；在每个阶段前调用 `raise_if_cancelled`。异常分支 `except RunCancelledException` 会调 `_handle_run_cancellation` 生成取消事件，再尽力 `cleanup_and_store`，**连失败都写回存储**。`_CANCEL_BYPASS_EVENT_TYPES` 只允许 `RunCancelledEvent` 与 `RunCompletedEvent` 绕过逐事件取消检查，让运行自己的取消处理器能把终止事件吐给流。

**重试靠外层循环，内层模型调用另有 provider 级重试。** Agent 层 `num_attempts = agent.retries + 1`；异常时用 `agent.exponential_backoff` 决定延迟是否 `delay_between_retries * (2**attempt)`。模型层另有 `_invoke_with_retry`（见 b01），两层职责不同。

**检查点是「显式、幂等、可关」。** `checkpoint_run` 的 docstring 写明只在 `agent.checkpoint == "tool-batch"` 生效（`"tools"` 在 2.x 是为 3.0 保留的、会抛 `NotImplementedError`），设置 `RunStatus.running` 与 `last_checkpoint_at_message_index`，再 `persist_run_in_session`。docstring 明确「Idempotent — calling twice in a row writes the same state twice」。调用方需保证 `run_response.messages` 与 `tools` 已经同步（`_sync_run_response_with_model_response`）。

**后台任务用 future 并行、收尾合并指标。** 第 7 步 `start_memory_future` 与 `start_learning_future` 在模型调用前启动；第 14 步 `wait_for_open_threads` 等待，`merge_background_metrics(collect_background_metrics(...))` 把后台耗时并回主指标。

### 为什么取消用注册表而不是异常

异常传播会与业务异常混在一起 —— 注册表加多点检查能区分 KeyboardInterrupt 与外部取消。

### 为什么 async db 没有同步路径

同步调用阻塞线程 —— 异步库只能配异步。

### 为什么加装饰器包装 RunContext

字段多 —— dataclass 生成构造器。

### 为什么用 dataclass 建 RunContext

很多字段 —— dataclass 省样板。

### 为什么用 future 而不是线程句柄

future 能等、能合并指标 —— 线程只是执行体。

### 为什么把工具解析放中间

第 5 步才知道哪些工具可用 —— 模型调用要带着它。

### 为什么加 asyncio 分支

同步与异步是两套执行体 —— 各写一条路。

## 关键取舍

**源码事实：** `agent/_run.py`（6726 行）`_run` 的 docstring 原文列 16 步，函数体第 418 行 `register_run(run_context.run_id)`，第 428 行 `for attempt in range(num_attempts)`，第 465/544/550/580/643 行多次 `raise_if_cancelled`，第 669 行 `cleanup_and_store(...)`，第 674 行 `log_agent_telemetry(...)`。`checkpoint_run`（第 6420 行）docstring 含「No-op when checkpointing is not \"tool-batch\"」与「Idempotent」。`run/base.py`（484 行）`RunContext` 字段含 `authorization`（注释「Never reconstructed from persisted run metadata」）与 `messages`（注释「Hooks receive a shallow copy」）。

**架构推论：** 「16 步显式清单」让主循环可读、可插桩、可对照——**流程本身就是文档**。

**架构推论：** 「取消注册表 + 多点检查」比异常传播更可控，能区分 `KeyboardInterrupt` 与外部取消。

**架构推论：** 「检查点只在 tool-batch 生效」是**成本与恢复粒度的折中**：每次工具批次写一次，而非每消息写一次。

**架构推论：** 「遥测放在收尾且失败隔离」体现**可观测性不能反噬业务**的纪律。

**而有一处主核明显更强：** Agno 的检查点是「当前状态快照」，没有 WAL 的顺序追加与 LSN 回放；`engine/db/` 的 `wal/` 能重建中间过程并做崩溃恢复，Agno 只能回到最近一次快照。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/agno/agno/agent/_run.py` | `_run` | 十六步主循环主体 |
| `libs/agno/agno/agent/_run.py` | `run_dispatch` / `arun_dispatch` | 同步/异步分发 |
| `libs/agno/agno/agent/_run.py` | `_arun` / `_arun_stream` | 异步与流式路径 |
| `libs/agno/agno/agent/_run.py` | `register_run` | 取消注册表登记 |
| `libs/agno/agno/agent/_run.py` | `checkpoint_run` / `acheckpoint_run` | tool-batch 检查点 |
| `libs/agno/agno/agent/_run.py` | `cleanup_and_store` | 收尾持久化 |
| `libs/agno/agno/run/base.py` | `RunContext` | 贯穿运行的上下文对象 |
| `libs/agno/agno/run/base.py` | `RunStatus` | 运行状态枚举 |

## 参考

- [Agno 源码：agent/_run.py](https://github.com/agno-agi/agno/blob/main/libs/agno/agno/agent/_run.py)
- [Agno 文档：Agent](https://docs.agno.com/agents/overview)
- [PostgreSQL WAL 内部](https://www.postgresql.org/docs/current/wal-internals.html)

## 与主核 / AI 的关系

Agent 主循环与主核 `engine/db/` 的执行层在「**阶段化、可取消、可恢复**」三个问题上同构。

**阶段化：** `_run` 的 16 步对应主核 SQL 执行的 10 阶段（文本 → 词法 → 语法 → 语义 → 逻辑计划 → 物理计划 → 执行 → 定位 → 取行 → 换页）。**两者都把复杂流程拆成可阅读的固定序列**，便于插桩和排查。

**可取消：** `register_run` + `raise_if_cancelled` 对应主核 `pg_stat_activity` 的查询取消（`pg_cancel_backend`）与 `wait_event_type`。**都需要「外部能打断长任务」**。

**可恢复：** `checkpoint_run` 对应主核的 WAL + `wal_append` + LSN 回放。**差距在于**：Agno 的快照是「状态拷贝」，主核的 WAL 是「操作序列」——后者能重建中间过程并做崩溃一致性恢复。

**而有一处主核明显更强：** 主核的 `checkpoint` 与 WAL 有严格的刷盘顺序与持久性纪律；Agno 的 `checkpoint_run` 是普通写 session，没有 fsync 语义，进程崩在两次检查点之间就只能回到上一快照。

**对 agent 工程的五条启示。** 其一，**长任务必须有显式阶段清单**，才能定位卡在哪一步。其二，**取消要全局可触发、多点检查**，而不是靠异常碰运气。其三，**检查点要幂等且可关**，避免默认开销。其四，**后台任务（记忆/学习）要与主流程并行并在收尾合并指标**，否则延迟叠加。其五，**遥测放最后且失败隔离**，监控永远不能改变运行结果。

## 先讲个场景

### 场景一：十六步是一份可读清单

_read 的 docstring 原文列出 16 步 —— 从读 session 到 cleanup_and_store，每一步都有名字。

### 场景二：四种形态一个入口

run_dispatch 与 arun_dispatch 按 stream、background 选路径 —— 底层是 _run / _run_stream / _arun / _arun_stream。

### 场景三：取消要有注册表

_run 开头 register_run(run_context.run_id) —— 全局取消表里登记本次运行。

### 场景四：后台记忆与学习并行

第 7 步启动 start_memory_future 与 start_learning_future —— 第 14 步才等待。

### 场景五：重试在循环里

for attempt in range(num_attempts) —— 每次失败都再试，最多 retries + 1 次。

### 场景六：模型调用也有重试

模型层的 _invoke_with_retry —— provider 级重试，与 Agent 层分开。

### 场景七：流式有单独路径

stream 为真时走 _run_stream —— 逐事件吐给调用方。

### 场景八：同步跑遇异步库被拒

has_async_db(agent) 为真时 run 抛 RuntimeError —— 换 arun。

### 场景九：异步媒体存储也拒绝同步

isinstance(agent.media_storage, AsyncMediaStorage) —— 直接 ValueError。

### 场景十：一次运行要过几道门

输入校验、hook 归一化、session 初始化、取消检查 —— 每道门都单独一步。

### 场景十一：模型层的一行注解

Generate a response from the Model (includes running function calls) —— 工具调用就在这一步里发生。

### 场景十二：失败也要留痕

取消走了 except 分支，仍然 cleanup_and_store —— 失败在存储里也看得见。

## 数据结构长什么样

### RunContext 的字段

run_id、session_id、output_schema、dependencies、authorization，以及运行时解析出的 tools / knowledge / members —— 贯穿运行链的唯一上下文对象。

### RunStatus 枚举

running 与 completed 等 —— 运行状态。

### RunResponse 的消息列表

run_response.messages 与 tools 要同步 —— 检查点依赖它们。

### num_attempts

agent.retries + 1 —— 外层重试的次数。

### _CANCEL_BYPASS_EVENT_TYPES

RunCancelledEvent 与 RunCompletedEvent —— 允许绕过逐事件取消检查的两个类型。

### last_checkpoint_at_message_index

检查点记录的进度位置 —— 写到 RunResponse 上。

### 十六步各自的产物

每步都产东西：消息、工具、模型响应、RunOutput —— 清单可按步对照。

### 为什么把步骤写进 docstring

清单本身就是文档 —— 读者先看清单再读实现。

### RunInput 的角色

原始用户输入被 RunInput 包住 —— images、videos、audios、files 也带。

### resolve_run_options 的输出

一个 opts 对象 —— stream、dependencies、knowledge_filters 都在。

### 为什么选项统一解析

run_dispatch 只解析一次 —— 后面的阶段直接用。

### session 元数据的优先级

agent < session < call-site —— 快照后再 update_metadata。

### 为什么用 options 对象

run 的选项很多 —— 集中解析一次。

### 为什么 stdlib 能做模型适配

provider 层被单独抽象 —— 见 b01。

### 为什么 retries 是整数

它就是次数 —— num_attempts 再加一。

### 为什么 session 是必给的

会话是运行的容器 —— session_id 由 agent 生成或传参。

### 为什么 metadata 分三层

agent、session、call-site —— 后覆盖前。

### 两个后台 future

start_memory_future 与 start_learning_future —— 各一个线程。

### 为什么要先读 session 再解析选项

read_or_create_session 之后才 resolve_run_options —— 因为 session_metadata 参与解析。

### 为什么把 session_metadata 深拷贝

update_metadata 会把 agent.metadata 合进 session —— 合之前要留下 session 自己的值。

### 为什么 input 要校验两次

input_schema 由用户提供 —— 先 validate_input 再存进 RunInput。

### 为什么模型可能是 None

Agent 允许先建后绑 —— 解析选项时才 cast 成 Model。

### 为什么 run_context 可以是参数

外部传入就沿用它 —— 不复用调用方的上下文。

### 为什么 stream_events 单独一个开关

事件流与结果流不是一回事 —— 可以只要结果。

### 结构小结

一份清单十六步、一个 RunContext 贯穿、两类枚举（状态与事件）、两个后台 future —— 主循环的数据结构就是这些。

### 为什么 RunContext 带 authorization

注释：Never reconstructed from persisted run metadata —— 授权不落盘重建。

### 为什么 messages 是浅拷贝

注释：Hooks receive a shallow copy —— 钩子动不了原件。

### 为什么存储与模型是两个依赖

模型产出响应、存储保存响应 —— 两条管。

### 为什么用 RunStatus 枚举而不是字符串

状态要比较 —— 枚举更严。

### 为什么 run_response 带 messages

检查点与重新生成都从它取 —— 消息是状态载体。

### 为什么把 run_id 放在上下文里

取消追踪、日志、落库都要它 —— 一个 id 串全链。

### 为什么清单里的 fifteen 留到最后

Create session summary 是第 15 步 —— 摘要要等模型响应出来才写。

## 一次操作里数据怎么变

### 一次 run_dispatch

校验输入 → 初始化 session → 解析 run 选项 → 建 RunContext → 进 _run。

### 一次 register_run

把 run_id 放进全局取消表 —— 外部随后能取消它。

### 一次 raise_if_cancelled

每个阶段前调用一次 —— 被取消就抛 RunCancelledException。

### 一次 处理取消

except RunCancelledException → _handle_run_cancellation 生成取消事件 → 尽力 cleanup_and_store。

### 一次 检查点写入

设 RunStatus.running 与 last_checkpoint_at_message_index，再 persist_run_in_session。

### 一次 输入校验

validate_input(input, agent.input_schema) —— 先验输入再进 session。

### 一次 hook 归一化

hooks_normalised 为假时把 pre_hooks / post_hooks 归一化 —— 只做一次。

### 一次 读或建 session

read_or_create_session(agent, session_id, user_id) —— 没有就新建。

### 一次 重试延迟

exponential_backoff 决定延迟是否 delay_between_retries * (2**attempt) —— 指数退避。

### 一次 后台指标合并

merge_background_metrics(collect_background_metrics(...)) —— 把后台耗时并回主指标。

### 一次 遥测收尾

log_agent_telemetry 在 cleanup_and_store 之后调用 —— 遥测失败不影响结果。

### 一次 会话不存在

read_or_create_session 新建一个 —— 第一次运行就落库。

### 一次 步骤出错

重试循环捕获后按指数退避再试 —— 到次数就失败。

### 一次 取消事件发出

_handle_run_cancellation 产出 RunCancelledEvent —— 流里能收到。

### 一次 事件绕过检查

_CANCEL_BYPASS_EVENT_TYPES 让终止事件能吐出去。

### 一次 检查点幂等

连续调用两次写同一状态 —— Idempotent。

### 一次 媒体落盘

Store media if enabled —— 第 11 步。

### 一次 解析选项后的 opts

stream、stream_events、yield_run_output、dependencies 与 knowledge_filters 全在这。

### 一次 构建 RunContext

run_id、session_id、user_id、session_state、dependencies、knowledge_filters —— 都由 opts 来。

### 一次 调用链的落点

run_dispatch → _run → 十六步 —— 中间不跳步。

### 一次 异常分支

except RunCancelledException 外还有一般异常 —— 重试与收尾各自走。

### 一次 流式路径的事件

_run_stream 逐事件——它有单独的取消检查逻辑。

### 一次 背景任务的开始

start_memory_future 在模型调用前 —— 第 7 步。

### 一次 十六步的输入输出

每一步的产物都被下一阶段读取 —— 清单贴身。

### 一次 收尾的一步

cleanup_and_store 写 run response 与 session —— 第 16 步。

### 一次 日志点

log_agent_telemetry 在收尾后 —— 遥测与清理分开。

### 一次 重试之间的等待

backoff 决定每次睡多久 —— 期间可被取消打断。

### 一次 输出结构化

Convert the response to the structured format —— 第 12 步按 output_schema 转。

### 一次 后钩子

Execute post-hooks —— 第 13 步，在记忆等待之前。

### 一次 会话摘要

Create session summary —— 第 15 步。

### 一次 收尾写回

Cleanup and store the run response and session —— 第 16 步。

### 一次 选项的顺序

先 session 后选项 —— session 的 metadata 是选项的输入。

## 边界与常见误解

- 不是所有模型库都能同步跑：has_async_db 的 agent 调用 run 会直接抛 RuntimeError。
- 不是 checkpoint 默认开启：只在 agent.checkpoint == tool-batch 时生效。
- 不是 tools 检查点能用：2.x 的 tools 是给 3.0 保留的，会抛 NotImplementedError。
- 不是重试只有一层：Agent 层按 retries 循环，模型层另有 _invoke_with_retry。

- 不是所有输入都是字符串：input 可以是 str、List、Dict、Message、BaseModel —— 先 validate_input。
- 不是 async db 也能同步：run 会直接拒绝，必须用 arun。
- 不是 retry 与 backoff 是一回事：一个决定次数，一个决定间隔。

- 不是所有存储都能当检查点：checkpoint 设成别的值就是 no-op。
- 不是后台任务总会完成：wait_for_open_threads 要等，指标才合并得准。
- 不是遥测失败会冒泡：它被隔离在收尾。

- 不是 session_state 总带着：add_session_state_to_context 默认是 False。
- 不是依赖总进上下文：add_dependencies_to_context 也是开关。
- 不是 history 自动可见：没有 db 时只是 log_warning。
- 不是 stream 与 results 二选一：stream_events 是独立的开关。

- 不是 retries 越大越好：每多一次就多一次模型调用。
- 不是所有阶段都能取消：只有检查了 raise_if_cancelled 的位置才响应。
- 不是 _run 独占超时：超时由模型与 provider 层决定。

- 不是 run 与 arun 等价的：一个同步一个异步，各自只支持自己的存储。
- 不是 everything 都写回：cleanup_and_store 才落库。
- 不是每步都会执行：被取消后会跳到取消处理分支。
