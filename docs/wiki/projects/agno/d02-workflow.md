---
project: agno
feature: workflow
title: 工作流编排
page_type: feature
schema_version: 2
refs:
  - path: libs/agno/agno/workflow/workflow.py
    symbols: [Workflow, _execute]
  - path: libs/agno/agno/workflow/step.py
    symbols: [Step, execute]
---

<figure class="wiki-viz" data-viz="agno-d02-workflow" data-kind="flow-chart" data-title="Agno 工作流编排：Workflow、Step 包装与暂停续跑"></figure>

## 一句话职责

`Workflow` 把若干 `Step` 串成可暂停、可续跑、可持久化的流程，每步可包装 Agent、Team、函数甚至嵌套 Workflow。

## 机制是什么

**`Workflow`（`workflow/workflow.py`，12165 行）是「步骤链的拥有者」。** 字段 `steps` 可以是列表，也可以是一个 callable（`self.steps` 为 callable 时走自定义执行器）；`as_tool` 让整个工作流变成一个工具；`store_executor_outputs` / `session_state` / `media_storage` 控制执行细节。

**`_execute` 是同步执行器。** 它把 `workflow_run_response.status` 设为 `running`，然后分两条大路：

- `self.steps` 是 callable：检查 `iscoroutinefunction` / `isasyncgenfunction`，同步路径遇到异步函数直接 `ValueError("Cannot use async function with synchronous execution")`；生成器函数则逐块消费、拼 content。
- `self.steps` 是步骤列表：`for i, step in enumerate(self.steps)`，每步前 `raise_if_cancelled`，用 `_create_step_input` 构造带前序输出的 `StepInput`，检查 HITL（`step_pause_status`），必要时 `apply_pause_state` + `save_paused_session` 并 return。

**`Step`（`workflow/step.py`，3874 行）是单步的通用包装。** `_executor_type` 区分 `function` / `agent` / `team` / `workflow` 等；`Step.execute` 返回 `StepOutput`，并支持 `execute_stream` / `aexecute` / `aexecute_stream` 四种形态。

### 为什么每步浅拷贝 run_context

选项在本步解析的结果不该泄漏到下一步 —— 局部化。

### 为什么 step 要有续跑

长流程会中断 —— 暂停必须能恢复。

### 为什么错误策略要显式

静默完成很危险 —— 失败要报。

### 为什么暂停要保存索引

要从同一步继续 —— 索引是断点。

### 为什么跨步共享 session_state

步骤之间要传递数据 —— 有意共享。

### 为什么用 shared_* 列表

媒体要跨步骤传递 —— 共享一份。

### 为什么 execute 有准入检查

同步跑异步会出事 —— 先拒绝。

### 为什么流式要有单独路径

边界与事件流不同 —— 一条专线。

### 为什么用 on_error 显式配置

错误处理方式影响结果 —— 要决定。

### 为什么用 StepInput 包前序输出

下一步需要上一步的结果 —— 显式传递。

### 为什么暂停是协议而非异常

可恢复的暂停是流程的一部分 —— 不是错误。


### 为什么用一个 status 字段

状态就一个 —— paused 与否。

## 怎么实现的

**每步都浅拷贝 run_context，防止选项泄漏。** `Step.execute` 第 1244 行 `run_context = copy(run_context) if run_context is not None else None`，注释原文「Shallow-copy run_context so options resolved here don't leak into the next step」。session_state 则有意共享引用（注释「run_context.session_state is shared intentionally across steps in the same workflow」），但嵌套工作流的 `session_state` 参数用 `deepcopy`——**同一流程内共享、跨流程隔离**。

**错误策略按 `on_error` 处理。** `Workflow._execute` 的 `except Exception as step_error` 分支按 `_step_on_error` / `_check_failed_step` / `_record_failed_step`（文件顶部定义）处理；`UnresolvableCallableError` 单独重抛，注释解释「skipping would silently complete a run that could not do its work」。

**HITL 暂停点覆盖步骤与路由。** 对 `Router` 步骤，除普通 pause 检查外还调用 `step_pause_status(..., for_route_selection=True)` 检查路由选择确认。暂停时 `apply_pause_state` 记录当前步骤索引与已收集输出，`save_paused_session` 落盘，等待后续 `continue_run`。

**媒体流跨步骤传递有专门管理。** `_execute` 维护 `shared_images/videos/audio/files` 与 `output_*` 两组列表，`_record_input_media` 记录输入媒体；`Step.execute` 用 `_rehydrate_step_input_media` 与 `_resolve_media_storage` 处理媒体重载。

### 为什么嵌套工作流的 state 用 deepcopy

跨流程隔离 —— 同一个 state 在两个流程里互不影响。

### 为什么用 _rehydrate 处理媒体

媒体要重新加载 —— 不能只存引用。

### 为什么用 copy 而不是 deepcopy

浅拷贝省开销 —— 只隔离选项。

### 为什么用 _record_input_media

输入媒体要记录 —— 后续可用。

### 为什么 isasyncgenfunction 单独判断

生成器函数走逐块消费 —— 另一条路。

### 为什么暂停要保存索引

续跑要知道从哪来 —— 索引。

### 为什么 UnresolvableCallableError 单独重抛

跳过会静默完成一个做不了活的 run —— 不行。

### 为什么用 copy 保护 run_context

浅拷贝足够隔离选项 —— 便宜。

### 为什么嵌套时深拷贝

子流程改动不能回写父流程 —— 隔离。

### 为什么用 _rehydrate 重载媒体

媒体可能只存了引用 —— 要取回。

### 为什么 _record_input_media 要记录

输入媒体后续可能用到 —— 留档。

## 关键取舍

**源码事实：** `workflow/workflow.py`（12165 行）`_execute`（第 2956 行）docstring「Execute a specific pipeline by name synchronously」；第 2975 行同步遇异步 executor 抛 `ValueError("Cannot use async function with synchronous execution")`；第 3047-3058 行 HITL 检查与 `apply_pause_state` / `save_paused_session`。`workflow/step.py`（3874 行）`execute`（第 1223 行）第 1243-1255 行注释原文「Shallow-copy run_context so options resolved here don't leak into the next step」与「run_context.session_state is shared intentionally across steps in the same workflow... session_state parameter ... is deepcopied to prevent cross-workflow mutation」。

**架构推论：** 「步骤可包装任意执行器」让 Workflow 成为真正的编排层，Agent/Team/函数只是可插拔单元。

**架构推论：** 「浅拷贝 context + 深拷贝跨流程 state」精确划定隔离边界，避免全局深拷贝的性能损耗。

**架构推论：** 「暂停即落盘」让长流程抗中断，代价是每次暂停都写 session。

**架构推论：** 「sync/async 严格分离」避免事件循环里跑同步阻塞代码。

**而有一处主核明显更强：** Agno 的暂停续跑靠 session_state 快照，没有主核 `txn/` 的 ACID 保证；主核的事务回滚能让中途失败的步骤原子撤销，Agno 只能保留已完成步骤的输出。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/agno/agno/workflow/workflow.py` | `Workflow` | 工作流编排器 |
| `libs/agno/agno/workflow/workflow.py` | `_execute` / `_execute_stream` | 同步/流式执行器 |
| `libs/agno/agno/workflow/workflow.py` | `initialize_workflow` / `as_tool` | 初始化与工具化 |
| `libs/agno/agno/workflow/step.py` | `Step` | 通用步骤包装 |
| `libs/agno/agno/workflow/step.py` | `execute` / `aexecute` | 步骤执行入口 |
| `libs/agno/agno/workflow/step.py` | `_execute_nested_workflow` | 嵌套工作流 |
| `libs/agno/agno/workflow/step.py` | `_create_executor_step_requirement` | HITL 需求 |

## 参考

- [Agno 源码：workflow/workflow.py](https://github.com/agno-agi/agno/blob/main/libs/agno/agno/workflow/workflow.py)
- [Agno Workflow 文档](https://docs.agno.com/workflows/overview)
- [PostgreSQL 事务文档](https://www.postgresql.org/docs/current/tutorial-transactions.html)

## 与主核 / AI 的关系

工作流编排与主核 `engine/db/` 的事务/执行层在「**步骤边界与状态隔离**」上对照。

**步骤 ≈ 执行算子。** `Step` 包装 Agent/Team/函数，类似主核 `query/exec.c` 的算子 `next()`；`Workflow._execute` 逐步骤驱动，类似火山模型逐算子拉取。**都是「外层循环 + 内层单元」**。

**暂停即落盘 ≈ WAL 记录。** `save_paused_session` 把暂停点写入 session；主核用 WAL 记录事务状态以便恢复。**差距在于**：Agno 没有回滚能力，已完成步骤不可撤销。

**context 隔离 ≈ 作用域变量。** `Step.execute` 浅拷贝 run_context、深拷贝跨流程 state；主核用 `latch_lock` 配对保护共享状态、xid 显式传参——**都强调「什么共享、什么隔离」要显式**。

**而有一处主核明显更强：** 主核事务失败可整体回滚；Agno 的工作流失败只能保留已完成步骤，没有补偿事务机制。

**对 agent 工程的五条启示。** 其一，**步骤要能包装任意执行器**，编排层才通用。其二，**context 浅拷贝、跨流程 state 深拷贝**，精确控制隔离成本。其三，**暂停点必须落盘**，长流程才抗中断。其四，**sync/async 严格分离**，别在异步流程里跑同步阻塞。其五，**失败步骤要明确策略**（重试/跳过/中止），别静默完成。

## 先讲个场景

### 场景一：步骤链的拥有者

Workflow（workflow/workflow.py 12165 行）—— steps 可以是列表也可以是 callable。

### 场景二：两条执行大路

steps 是 callable 走自定义执行器；是列表就 for i, step 逐步骤执行。

### 场景三：每步前先检查取消

for i, step 里先 raise_if_cancelled —— 长流程能被打断。

### 场景四：暂停即落盘

apply_pause_state 记录当前步骤索引与已收集输出，save_paused_session 落盘 —— 等 continue_run。

### 场景五：Step 包装任意执行器

_actor_type 区分 function / agent / team / workflow —— 四种。

### 场景六：错误策略按 on_error

_step_on_error / _check_failed_step / _record_failed_step —— 三个函数。

### 场景七：Workflow 12165 行

workflow.py 很长 —— 编排、状态、HITL、媒体都在这。

### 场景八：Router 也是一种 step

路由步骤 —— 选走到哪一支。

### 场景九：嵌套 workflow

Workflow 里可以再有 Workflow —— 递归。

### 场景十：步骤链就是数据流

每步读前序输出、写后序输入 —— 一条流水线。

### 场景十一：状态在 session 里

session_state 跨运行保存 —— 续跑要它。

### 场景十二：Workflow 也能当工具

as_tool 让整个工作流变成一个工具 —— 被 Agent 调用。

### 场景十三：callable steps

steps 是 callable 时 —— 走自定义执行器。

### 场景十四：步骤之间有输出接力

_create_step_input 把前一步输出带进下一步 —— 数据流。

## 数据结构长什么样

### Workflow 的字段

steps、as_tool、store_executor_outputs、session_state、media_storage —— 控制执行细节。

### Step 的 _executor_type

function / agent / team / workflow —— 单步可包装的执行器类型。

### StepOutput

Step.execute 的返回值 —— 单步的结果载体。

### StepInput

_create_step_input 构造，带前序输出 —— 步骤的输入。

### 媒体两组列表

shared_images/videos/audio/files 与 output_* —— 输入媒体与输出媒体。

### apply_pause_state 的内容

当前步骤索引与已收集输出 —— 暂停点的记录。

### workflow_run_response.status

running / paused 等 —— 运行状态。

### 为什么 Step 有 3874 行

四种执行器 × 四种形态 —— 组合多。

### 为什么 StepOutput 是载体

execute 返回它 —— 单步结果。

### 为什么 run_context 可空

有些执行不需要上下文 —— 可为 None。

### 为什么 session_state 是字典

跨步骤共享状态 —— 键值。

### 为什么有 shared_images 等四个列表

媒体四种类型 —— 各自一列。

### 为什么有 output_* 列表

输出媒体也要记录 —— 与输入分开。

### 为什么 StepOutput 带状态

一步可能暂停 —— 状态进输出。

### 为什么 workflow 有 session_state

跨运行的状态 —— 存 session。

### 为什么 store_executor_outputs 开关

要不要存执行器输出 —— 配置。

### 为什么 media_storage 单独

媒体存哪 —— 一个存储。

### 为什么 as_tool 重要

工作流可以当工具 —— 被 Agent 调。

### 为什么 run_context 要 copy

选项不泄漏 —— 浅拷贝即可。

### 为什么 Router 要单独检查

选择也需要确认 —— for_route_selection。

### 为什么 Step 有四种形态

execute / execute_stream / aexecute / aexecute_stream —— 同步异步、批流。

### 为什么 Step 带 requirement

HITL 需求 —— 一个对象。

### 为什么有 _step_on_error

错误策略函数 —— 前三个之一。

### 为什么有 _check_failed_step

判断这一步是否失败 —— 二。

### 为什么有 _record_failed_step

把失败记下来 —— 三。

### 结构小结

Workflow 持 steps 与状态开关，Step 包装四种执行器，StepInput/StepOutput 是两端，媒体分 shared 与 output 两组。

### 为什么 run_response 带 status

要判断是否 paused —— 状态。

### 为什么有 step 索引

断点位置 —— 一个整数。

### 为什么有已收集输出

暂停前的输出要留着 —— 续跑接着。

### 为什么用 str 而不是 Enum 表示类型

_actor_type 是字符串 —— 简单。

### 为什么暂停记录要落盘

跨进程恢复 —— 必须存。

### 为什么有 workflow_id

Workflow 的身份 —— 嵌套时用。

### 为什么用 step 列表而不是图

顺序执行 —— 列表足够。

### 为什么步骤可以有多种类型

function / agent / team / workflow —— 统一接口。

### 为什么 state 用字典而不是对象

任意键 —— 灵活。

### 为什么 Step 的 _actor_type 有四种

可包装 Agent / Team / function / workflow —— 四种执行器。

### 为什么 Step 有 error 字段

失败时要带错误 —— 结构里。

### 为什么 StepOutput 要带 status

下一步不知道前一步是否暂停 —— 状态在结构里。

### 为什么 run_context 里有 session_state

共享的状态放上下文里 —— 一个来源。

### 为什么有 _executor_type 与 _actor_type

区分执行器类型 —— 决定怎么调用。

### 为什么 Step 有多份输出列表

媒体按类型分 —— 四列。

## 一次操作里数据怎么变

### 一次 _execute 同步执行

status=running → 逐步骤 → 每步 raise_if_cancelled → _create_step_input → 执行。

### 一次 同步遇异步函数

ValueError("Cannot use async function with synchronous execution") —— 直接拒绝。

### 一次 生成器函数

逐块消费、拼 content —— stream 路径。

### 一次 HITL 检查

step_pause_status 检查 → apply_pause_state + save_paused_session → return。

### 一次 Router 的额外检查

step_pause_status(..., for_route_selection=True) —— 路由选择确认。

### 一次 run_context 浅拷贝

copy(run_context) —— 选项不泄漏到下一步。

### 一次 步骤链顺序执行

for i, step in enumerate(self.steps) —— 逐步骤。

### 一次 前序输出进入下一步

_create_step_input 带前序输出 —— 数据接力。

### 一次 检查 step_pause_status

HITL —— 要不要等人工。

### 一次 暂停时写 session

save_paused_session —— 落盘。

### 一次 恢复执行

continue_run —— 从暂停点继续。

### 一次 _record_input_media

记录输入媒体 —— 供后续步骤。

### 一次 execute_stream

流式执行 —— 逐块产出。

### 一次 aexecute

异步执行 —— await 结果。

### 一次 暂停后 continue

从 save_paused_session 的点继续 —— 等用户。

### 一次 嵌套 workflow 的 state

深拷贝跑子流程 —— 隔离。

### 一次 失败步骤的记录

_record_failed_step —— 写进记录。

### 一次 媒体重载

_rehydrate_step_input_media —— 从存储取回。

### 一次 跑完一个 step

StepOutput 返回 —— 进下一步。

### 一次 循环里的 raise_if_cancelled

每步前查取消 —— 可中断。

### 一次 暂停分支

save_paused_session 后 return —— 不再往下走。

### 一次 续跑时恢复

continue_run 读暂停 session —— 接着来。

### 一次 流式输出

execute_stream 逐块 —— 流式。

### 一次 深拷贝 state 的时机

进入嵌套 workflow 时 —— 隔离。

### 一次 输出进 shared

输出媒体记录到 output_* —— 不丢。

### 一次 输入进 shared

输入媒体记进 shared_* —— 供后续步骤。

### 一次 恢复后的第一步

从暂停索引继续 —— 不重跑前面的。

### 一次 on_error=retry

失败了再试 —— 策略之一。

### 一次 on_error=skip

跳过该步 —— 继续下一个。

### 一次 on_error=abort

中止流程 —— 直接失败。

### 一次 步骤前检查

raise_if_cancelled 与 step_pause_status —— 两道。

### 一次 暂停后返回

不再继续下一步 —— 直接 return。

### 一次 Router 暂停

for_route_selection=True —— 路由确认。

### 一次 步骤输出对象

StepOutput 带着结果与状态 —— 传给下一步。

### 一次 流式块

execute_stream 逐块 yield —— 边跑边给。

### 一次 进入新步骤

选项重新解析 —— 上一步的泄漏被浅拷贝挡住。

### 一次 状态被共享

session_state 引用同一份 —— 步骤可读写。

### 一次 过一个子 workflow

state 深拷贝进子流程 —— 独立。

### 一次 媒体传下去

shared_* 供后续步骤使用。

## 边界与常见误解

- 不是 session_state 每步都拷贝：同流程内共享引用 —— 有意为之。
- 不是所有错误都能跳过：UnresolvableCallableError 单独重抛。
- 不是所有函数都能在同步路径跑：异步函数直接 ValueError。
- 不是 Router 只检查普通 pause：还要查路由选择确认。

- 不是所有 worklow 步骤都相同：_actor_type 决定怎么执行。
- 不是步骤失败都抛：_check_failed_step 按策略。
- 不是异步可混同步：同步路径遇异步函数直接报错。
- 不是媒体只在一步：跨步传递要用 shared_*。

- 不是所有暂停点都会落盘：只有需要 HITL 时。
- 不是每个 step 都共享 state：跨流程是深拷贝。
- 不是 on_error 只有一种：按策略处理。

- 不是所有异步都兼容同步：有 ValueError 拦截。

- 不是每个 step 都是函数：可以是 Agent、Team 或子 Workflow。
- 不是一步失败就全停：看 on_error 策略。
- 不是暂停可以跳过落盘：都要写 session。

- 不是同步路径能跑 async 函数：会被拒绝。

- 不是重试能救一切：有些错误不可恢复。
- 不是 resume 一律可用：要 session 里存了暂停点。
- 不是每个 step 都能跳过：skip 策略只对特定错误。

- 不是流式不能暂停：暂停是协议的一部分。

- 不是 Workflow 只能是 Agent 的编排：它也能被当工具。
- 不是步骤列表必须静态：steps 可以是 callable。
- 不是异步执行一定能用：同步路径拒绝异步函数。

- 不是 session_state 每步拷贝：有意共享引用。
