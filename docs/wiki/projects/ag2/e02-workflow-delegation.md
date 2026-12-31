---
project: ag2
feature: workflow-delegation
title: TransitionGraph 编排与子智能体委派
page_type: feature
schema_version: 2
refs:
  - path: ag2/network/transitions.py
    symbols: [TransitionGraph, Transition, RoundRobinTarget, TerminateTarget, ToolCalled, TransitionRegistry]
  - path: ag2/network/adapters/workflow.py
    symbols: [WorkflowAdapter, fold, WorkflowState]
  - path: ag2/tools/subagents/run_task.py
    symbols: [run_task, TaskResult, Forwarder]
---

<figure class="wiki-viz" data-viz="ag2-e02-workflow-delegation" data-kind="flow-chart" data-title="AG2 TransitionGraph 编排与子智能体委派：可序列化转移图与独立流委派"></figure>

## 一句话职责

`TransitionGraph` 用「初始发言者 + 有序转移规则 + 兜底目标 + 回合上限」把「下一个谁说话」写成可序列化的数据，`WorkflowAdapter.fold` 在每次收包时按这份数据折叠出新状态，`run_task` 则负责 agent 之间的子任务委派与事件上溯。

## 机制是什么

**先说与经典 AutoGen 的差别：`GroupChat` / `GroupChatManager` 在本仓不存在，`SpeakerSelectionMethod`（`round_robin` / `auto` / `manual` / `random`）也不存在。** v1 的发言选择是**可序列化的转移图**：`TransitionGraph` 有四个字段——`initial_speaker`（起手）、`transitions: list[Transition]`（有序规则）、`default_target`（兜底，默认 `TerminateTarget()`）、`max_turns`（可选上限）。`Transition` 是 `when` + `then` + `priority` 三元组，注释 "Lower ``priority`` checks first; ties resolve in list order."。

**两侧都做成 Protocol，而不是枚举。**
- `TransitionTarget`："Where the next turn goes. Pure resolver — no I/O, no awaitables."，内置五种：`AgentTarget`（指定 agent）、`RoundRobinTarget`（按 `participant_order` 轮转）、`StayTarget`（同一人继续）、`RevertToInitiatorTarget`（回到频道创建者）、`TerminateTarget`（结束并带 `reason`）；
- `TransitionCondition`："When a transition fires. Pure predicate — no I/O."，内置四种：`Always`、`FromSpeaker`（刚被接受的信封由某人发出）、`ToolCalled`（包里的 `routing.tool` 匹配）、`ContextEquals`（频道上下文变量等于某值）。

**`TransitionGraph` 是数据、可往返。** `to_dict()` / `dumps()` / `loads()` 经命名注册表（`TransitionRegistry`）做反序列化，所以它能存进 `ChannelMetadata.knobs["graph"]` 并在 `Hub.hydrate()` 后存活。模块 docstring 明说："The graph is data…persists in ``ChannelMetadata.knobs["graph"]`` and survives ``Hub.hydrate()``. Custom targets / conditions plug in by registering under a unique ``name``."

**`resolve` / `evaluate` 只接 `(state, envelope)`，不接 metadata。** docstring 解释："``WorkflowState`` carries ``participant_order`` and ``creator_id`` so transitions can be evaluated inside ``WorkflowAdapter.fold``, which has no metadata."——**让纯函数能跑，就得把需要的上下文先搬进状态**。

**委派（subagent）是另一条轴：`run_task`。** 它给 worker 开一个独立 `MemoryStream`（`stream or MemoryStream(storage=parent_context.stream.history.storage)`，共享存储但独立流），构造 `Forwarder` 注册进 `DelegationRegistry`，用 `_inherited_dependencies` 继承父依赖，再 `await agent.ask(prompt, stream=task_stream, dependencies=..., variables=derive_child_variables(...))`，最后返回 `TaskResult`。

### 为什么编排是数据不是代码

可序列化、可恢复、可跨进程 —— 代价是自定义规则要注册命名类。

### 为什么纯函数要上下文先进状态

fold 没有 metadata —— 只能从 state 里拿。

### 为什么条件与目标分离

when 与 then 两个 Protocol —— 各自扩展。

### 为什么同包更新先于规则

否则选人不准 —— 顺序即原子性。

### 为什么 round_robin 等工厂存在

常用配置 —— 两个工厂。

### 为什么类级懒单例

_DEFAULT 变量 —— 默认表。

### 为什么用 Protocol 不用枚举

扩展点 —— 可注册自定义类。

### 为什么 registry 要按名字注册

反序列化按 name —— 命名表。

### 为什么 graph 放 knobs

可持久化 —— 一个字典。

### 为什么编排可恢复

存进 knobs —— hydrate 后还在。

### 为什么纯函数 resolver 好测

无 I/O —— 可单测。

### 为什么 registry 有 default

全局默认表 —— 懒初始化。

## 怎么实现的

**`fold` 的顺序是被设计过的，每一步都有注释。** 先是 `EV_CONTEXT_SET` 的旁路（"Context-variable mutations don't advance turn bookkeeping — they're auxiliary metadata, applied before the substantive gate so the new value is visible to the next fold."）；然后 `_is_substantive` 过滤；接着**在 `select_next` 之前先应用包里的 `context_updates`**（注释 "Approve context mutations carried on the packet BEFORE ``select_next`` so a ``ContextEquals`` rule can match values the same packet just set (atomic state-update + speaker-advance)."）；再构造「记账已推进」的新状态（`last_speaker_id = envelope.sender_id`、`turn_count + 1`），**让转移规则看到包含本包的回合数**；最后三段路由：
1. `routing.kind == "finish"` → `expected_next_speaker = None`、`pending_close_reason = reason`（"a tool that returned ``Finish`` is the most explicit intent the agent can express"）；
2. `routing.kind == "handoff"` 且带 `routing.target` → 直接信任工具的选择（"from a typed ``Handoff`` return trusts the tool's pick directly"）；
3. 否则 `self._select(graph, new_state, envelope)` 走静态规则。

**`RoundRobinTarget.resolve` 有防御分支**：`order` 为空返回 `TransitionDecision(next_speaker=None, close_reason="no_participants")`；锚点 `state.last_speaker_id or envelope.sender_id` 不在 `order` 里时 `next_idx = 0`——**锚点丢失时从头开始，而不是抛异常**。

**`TransitionRegistry` 是「类级懒单例 + 实例隔离」的双层设计。** docstring："Constructed pre-populated with the built-ins…Tests / multi-tenant callers that need isolation construct their own and pass to ``TransitionGraph.loads(data, registry=)``."，`default()` 用 `_DEFAULT` class 变量懒初始化。**「全局默认 + 可注入实例」是避免测试互相污染的常见做法。**

**`run_task` 的异常处理三层分别有明确语义。** `CancelledError`：先 `forwarder.reject(exc)`，取 `origin.reason` 与 `PARENT_CANCELLED` 兜底，`usage` 照取，然后判断「是否只是父上下文被 halt 而非真正取消」——`if origin is None or not origin.halted or cancelling is not None and cancelling(): raise`，否则返回 `TaskResult(..., cancelled=True)`；一般异常：`HumanInputError` 必须 re-raise（人类输入问题不能吞成子任务失败），其他包成 `TaskResult(error=exc)`；成功：返回 `reply.body` 与 `usage`。`finally` 里 `forwarder.close()` 与 `registry.unregister(task_id)`——**注册与反注册必须配对**。

`_inherited_dependencies` 的 docstring 交代继承语义："Values the caller supplied for the request (``ask(dependencies=...)`` or set at runtime) override the worker's own. The parent's configuration (its constructor dependencies and plugin defaults) only fills keys the worker does not configure itself, and stays marked as configuration downstream."——**请求级依赖覆盖、配置级依赖只补缺**。

### 为什么 finally 里要配对反注册

forwarder.close() 与 registry.unregister(task_id) —— 开了就要关。

### 为什么用 MemoryStream 共享 storage

子流共享数据底座 —— 隔离可见范围。

### 为什么 usage 照取

取消也要算账 —— 统计。

### 为什么 HumanInputError 重抛

人类输入问题不能吞 —— 语义。

### 为什么 PARENT_CANCELLED 兜底

取 origin.reason —— 有则用。

### 为什么 _inherited_dependencies 要标记

配置级依赖下游知道 —— 一个标记。

### 为什么 derive_child_variables

子变量由父派生 —— 一个函数。

### 为什么 adapter 无状态

每回 fold 反序列化图 —— 便宜。

### 为什么 usage 也读

取消不丢账 —— 成本。

## 关键取舍

**源码事实：** `ag2/network/transitions.py` 定义 `class TransitionTarget(Protocol)`（"Pure resolver — no I/O, no awaitables"）、`class TransitionCondition(Protocol)`（"Pure predicate — no I/O"）、`class Transition`（"Lower ``priority`` checks first; ties resolve in list order"）、`class AgentTarget` / `RoundRobinTarget` / `StayTarget` / `RevertToInitiatorTarget` / `TerminateTarget`、`class Always` / `FromSpeaker` / `ToolCalled`（"reads ``event_data['routing']['tool']``"）/ `ContextEquals`（"Missing keys compare as ``None``"）、`class TransitionRegistry`（"Per-(process, instance) registry"）、`class TransitionGraph`（`round_robin` / `sequence` 工厂）；`ag2/network/adapters/workflow.py` 定义 `class WorkflowState`（docstring "``fold`` deserialises it on each call (cheap; the graph is small) so the adapter stays stateless across channels."）、`class WorkflowAdapter`（`fold` 三段路由逐条注释）、`_select`；`ag2/tools/subagents/run_task.py` 定义 `class TaskResult`（`"Cumulative stream snapshot for inspection, never an additive record."`）、`run_task`、`_inherited_dependencies`。

**架构推论：** 「编排是数据不是代码」让频道配置可序列化、可恢复、可跨进程，代价是自定义规则要注册命名类。

**架构推论：** 「先改上下文再选发言者」保证同包内的 `ContextEquals` 能命中刚设的值——**原子性靠顺序，不靠事务**。

**架构推论：** 「��计与选择用同一份状态」避免了「规则看到旧回合数」这类经典 off-by-one。

**而有一处主核明显更强：**「执行计划要能被解释」。PG 的 `EXPLAIN` 能打印出每一步怎么走、代价几何；`TransitionGraph` 只存 `to_dict()`，没有「解释这次为什么选了这个人」的可解释输出——**能选择，但不能解释选择**。

对 agent 工程的四条启示：其一，编排规则做成可序列化数据，别写死在管理器里。其二，纯函数 resolver 要求上下文先进状态。其三，同包内的状态更新要在规则求值之前生效。其四，委派的依赖继承要区分请求级与配置级。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ag2/network/transitions.py` | `TransitionGraph` | 可序列化编排图 |
| `ag2/network/transitions.py` | `Transition` | when/then/priority 规则 |
| `ag2/network/transitions.py` | `RoundRobinTarget` | 轮转选人 |
| `ag2/network/transitions.py` | `TerminateTarget` | 结束并带原因 |
| `ag2/network/transitions.py` | `ToolCalled` | 按路由工具触发 |
| `ag2/network/transitions.py` | `TransitionRegistry` | 命名注册表 |
| `ag2/network/adapters/workflow.py` | `WorkflowAdapter` | 频道适配器 |
| `ag2/network/adapters/workflow.py` | `fold` | 状态折叠与选人 |
| `ag2/network/adapters/workflow.py` | `WorkflowState` | 折叠后的频道状态 |
| `ag2/tools/subagents/run_task.py` | `run_task` | 子智能体执行 |
| `ag2/tools/subagents/run_task.py` | `TaskResult` | 委派结果快照 |
| `ag2/tools/subagents/run_task.py` | `Forwarder` | 事件上溯转发器 |

## 参考

- [AG2 源码：ag2/network/transitions.py](https://github.com/ag2ai/ag2/blob/main/ag2/network/transitions.py)
- [AG2 源码：ag2/network/adapters/workflow.py](https://github.com/ag2ai/ag2/blob/main/ag2/network/adapters/workflow.py)
- [AG2 团队编排迁移指南](https://docs.ag2.ai/docs/user-guide/network/migration_from_group_chat/)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

`TransitionGraph` 编排与主核（多模态数据库内核）在「**下一步做什么由谁决定、这个决定怎么被记录与解释**」这个问题上同构。

**其一，转移图对应查询计划。** `TransitionGraph` 的 `initial_speaker` + 有序 `transitions` + `default_target` + `max_turns`，与主核的查询计划（入口、有序算子、兜底、上限）同构——**执行路径是数据，可以序列化与重放**。

**其二，`priority` + 顺序对应计划器规则排序。** "Lower ``priority`` checks first; ties resolve in list order." 与主核里代价规则按优先级求值同构——**规则冲突要有确定的裁决顺序**。

**其三，`fold` 的顺序保证对应事务内的可见性。** 先应用 `context_updates` 再 `select_next`，让 `ContextEquals` 能看到同包刚设的值，与主核同一条语句内先写后读的可见性同构——**同一原子单元内的修改必须立即可见**。

**其四，`run_task` 的独立流对应子事务隔离。** 子智能体跑独立 `MemoryStream`、共享父存储，与主核子事务共享存储但隔离状态同构——**隔离的是可见范围，不是数据底座**。

**而有一处主核明显更强：「计划要能被解释、代价要能被估算」。** PG 的 `EXPLAIN (ANALYZE, BUFFERS)` 能说清「为什么走这条路径、每一步多少行多少字节」；`TransitionGraph` 只有 `to_dict()`，**没有任何「这次为什么选了这个人」的解释输出，也没有「这条规则历史上触发过几次」的统计**。

对 agent 工程的四条启示：其一，编排规则做成可序列化数据。其二，纯函数 resolver 要求上下文先进状态。其三，同包内的状态更新要在规则求值前生效。其四，委派的依赖继承区分请求级与配置级。

## 先讲个场景

### 场景一：发言选择是一张可序列化的图

四字段 initial_speaker / transitions / default_target / max_turns —— 数据不是代码。

### 场景二：条件与目标都是 Protocol

五种目标、四种条件 —— 内置之外可注册。

### 场景三：图能存进频道元数据

填进 ChannelMetadata.knobs["graph"] —— 重启后还在。

### 场景四：委派是另一条轴

run_task 开独立流 —— 共享存储独立流。

### 场景五：没有 SpeakerSelectionMethod

round_robin / auto / manual / random —— 都不存在，换成图。

### 场景六：Transition 有 priority

低值先查 —— 顺序确定。

### 场景七：RoundRobinTarget 轮转

按 participant_order 走 —— 一个目标。

### 场景八：TerminateTarget 带 reason

结束要有说法 —— 一个字段。

### 场景九：图能往返序列化

to_dict / dumps / loads —— 三件套。

### 场景十：跳过 metadata 的 resolve

只接 (state, envelope) —— 两个参数。

### 场景十一：委派只有一条轴

run_task —— 另一个机制。

### 场景十二：fold 是纯函数式

收到包就折出状态 —— 一步一步。

### 场景十三：四种内置条件

Always、FromSpeaker、ToolCalled、ContextEquals —— 够了。

### 场景十四：五种目标覆盖常见编排

选人、轮转、停留、回初始、结束 —— 五类。

### 场景十五：finish 是显式意图

tool 返回 Finish —— 最明确。

### 场景十六：子任务用完就关

finally 里反注册 —— 干净。

## 数据结构长什么样

### TransitionGraph 四字段

initial_speaker、transitions（有序规则）、default_target（兜底 TerminateTarget）、max_turns。

### Transition 三元组

when + then + priority —— 低优先级先查，同优先级按列表顺序。

### 五种目标

AgentTarget、RoundRobinTarget、StayTarget、RevertToInitiatorTarget、TerminateTarget。

### 四种条件

Always、FromSpeaker、ToolCalled、ContextEquals。

### 为什么五目标都纯 resolver

不 I/O 不 await —— 只能查状态。

### 为什么 FromSpeaker 看 sender

刚被接受的信封由某人发出 —— 一个条件。

### 为什么 ContextEquals 缺键当 None

缺键看 None —— 明确。

### 为什么 to_dict 与 dumps 两个

字典与字符串 —— 两种形式。

### 为什么 loads 要 registry

按名字还原类 —— 注册表。

### 为什么 registry 可注入

测试隔离 —— 自己的实例。

### 为什么 WorkflowState 装 participant_order

选人要用 —— 上下文进状态。

### 为什么 resolve 要 envelope

FromSpeaker 看 sender、ToolCalled 看 routing.tool —— 两个条件。

### 为什么 TransitionDecision 有 close_reason

结束要有原因 —— 一个字段。

### 为什么 expected_next_speaker 可为 None

finish 时说没人接 —— 哨兵。

### 为什么 pending_close_reason 存在

要关了 —— 一个原因文本。

### 为什么 last_speaker_id 在 state 里

轮转锚点 —— 一个字段。

### 为什么 turn_count 在 state 里

上限检查 —— 一个计数。

### 为什么 creator_id 也在 state

RevertToInitiator 要用 —— 一个字段。

### 结构小结

TransitionGraph 四字段、Transition 三元组、五目标四条件、WorkflowState 记账字段 —— 编排结构。

### 为什么 ToolCalled 读 event_data 里的 routing.tool

包内路由 —— 一个键。

### 为什么 RoundRobinTarget 取 participant_order

轮转顺序 —— 一个列表。

### 为什么 StayTarget 存在

同一人继续 —— 一个目标。

### 为什么 RevertToInitiatorTarget 存在

回到创建者 —— 一个目标。

### 为什么 Always 是条件

无条件触发 —— 一个条件。

### 为什么 max_turns 可空

不设就不封顶 —— 可选。

### 为什么 graph 是 dataclass 而非 dict

类型化字段 —— 强约束。

### 为什么 default_target 默认 TerminateTarget

兜底就结束 —— 安全默认。

### 为什么 Transition 带 when 与 then

条件与目标成对 —— 一条规则。

### 为什么 ToolCalled 是新条件

工具选择也能驱动转移 —— 一个扩展。

### 为什么 Condition 要能被序列化

注册表按 name —— 名字是键。

### 为什么漂移要防

序列化往返 —— 字段齐全。

### 为什么 graph 是 dict knobs 里的值

一个键 —— 隔离。

### 为什么序列化要能往返

存进 knobs 再读出 —— 一致。

### 为什么条件与目标各自命名

注册表按 name 找 —— 唯一名。

### 为什么图可以有多个工厂

round_robin / sequence —— 常用预置。

### 为什么 transition 是有序列表

顺序参与裁决 —— 一个列表。

### 为什么 default_target 可换

不只终止 —— 其他目标。

### 为什么 max_turns 是可选整数

不设不封顶 —— Optional。


### 为什么 TransitionGraph 是 dataclass

字段有类型 —— 结构即文档。


### 为什么条件与目标都要能被注册表找到

按 name 反序列化 —— 名字唯一。


### 为什么状态字段要精简

只留选人需要的 —— participant_order、creator_id、last_speaker_id、turn_count。


### 为什么折叠只依赖 state 与信封

无 metadata —— 纯。

## 一次操作里数据怎么变

### 一次 一次收包 fold

context_updates 先应用 → _is_substantive → 记账推进 → 三段路由。

### 一次 一次 finish 路由

routing.kind == finish → expected_next_speaker=None、pending_close_reason=reason。

### 一次 一次 handoff 路由

带 routing.target → 直接信任工具的选择。

### 一次 一次委派 run_task

建 task_stream、Forwarder、注册 → ask → 返回 TaskResult。

### 一次 一次 EV_CONTEXT_SET 旁路

不推进回合记账 —— 辅助元数据。

### 一次 一次 _is_substantive

非实质过滤 —— 不算回合。

### 一次 一次记账推进

last_speaker_id 与 turn_count + 1 —— 新状态。

### 一次 一次 _select 静态规则

按 priority 求值 —— 三条路由的兜底。

### 一次 一次 RoundRobin 空序

next_speaker=None、close_reason=no_participants。

### 一次 一次内存流创建

MemoryStream(storage=parent_context.stream.history.storage) —— 共享存储。

### 一次 一次 Forwarder 注册

DelegationRegistry —— 上溯。

### 一次 一次上下文变量置新值

EV_CONTEXT_SET 事件 —— 旁路处理。

### 一次 一次包带 context_updates

set 与 delete —— 先应用。

### 一次 一次选择上下文依赖规则

ContextEquals 命中刚设的值 —— 成立。

### 一次 一次回合数加一

新状态里 turn_count + 1 —— 计数。

### 一次 一次 _select 求值

按 priority 与顺序 —— 裁决。

### 一次 一次父 halt 判断

父上下文 halt 不是真取消 —— 返回 cancelled。

### 一次 一次取 usage

取消也计费 —— 记。

### 一次 一次 fold 读 state

旧状态 → 新状态 —— 纯函数。

### 一次 一次 选人结果写回

state.expected_next_speaker 更新 —— 一个字段。

### 一次 一次关闭原因写回

pending_close_reason —— 一个字段。

### 一次 一次 run_task 启动

建 task_stream 与 forwarder —— 两个对象。

### 一次 一次 ask 调用

await agent.ask(prompt, stream=task_stream, ...)—— 执行。

### 一次 一次子任务成功

reply.body 与 usage 进 TaskResult —— 返回。

### 一次 一次子任务失败

TaskResult(error=exc) —— 不抛。

### 一次 一次事件不实质

过滤掉 —— 不推进。

### 一次 一次回合上限到达

max_turns —— 结束。

### 一次 一次返回 none

no_participants —— 结束。

### 一次 一次委派结束清理

close 与 unregister —— 配对。

### 一次 一次变量派生

斜体子变量 derive_child_variables —— 子环境。

### 一次 一次父依赖继承

只补缺 —— 不覆盖。

### 一次 一次任务完成返回

TaskResult —— 最终交付。

### 一次 一次 close_reason 写入

pending_close_reason —— 原因。

### 一次 一次 expected_next_speaker 写入

下一个是谁 —— 一个字段。

### 一次 一次子流建好

task_stream —— 一个新流。

### 一次 一次 forwarder 建好

一个转发器 —— 事件上溯。

### 一次 一次 ask 返回 reply

body 与 usage —— 两个取。

### 一次 一次成功回填

TaskResult(body, usage) —— 完成。


### 一次 一次 fold 的结果被写下

新状态替换旧状态。

## 边界与常见误解

- 不是 GroupChat 存在：本仓没有 GroupChatManager，也没有 SpeakerSelectionMethod。
- 不是 resolver 能读 metadata：只接 (state, envelope)，上下文要先进状态。
- 不是 context_updates 在选人之后应用：先应用，否则 ContextEquals 命中不了。
- 不是锚点丢失会抛异常：next_idx = 0 从头开始。
- 不是子任务共享流对象：独立 MemoryStream 但共享 storage。
- 不是 HumanInputError 能被吞成子任务失败：必须 re-raise。

- 不是图能运行时任意改：序列化话路数据在 knobs 里。
- 不是 fold 有状态：每次反序列化图，跨频道无状态。
- 不是 priority 相同无序：按列表顺序。

- 不是 max_turns 必填：可选上限。

- 不是 expected_next_speaker 总有值：finish 时为 None。
- 不是 pending_close_reason 永远有：只在关闭时。
- 不是 turn_count 不封顶：max_turns 可选上限。

- 不是 delegation 一定成功：异常包成 TaskResult。

- 不是 target 是枚举：是 Protocol。
- 不是 condition 是字符串：是 Protocol。
- 不是 priority 越小越晚：越低越先查。

- 不是异常都包成 TaskResult：HumanInputError 除外。
- 不是取消都返回 cancelled：父 halt 时返回。

- 不是永远能回初始者：要 creator_id 在 state。
- 不是轮转永远有下一人：空序或锚点缺失有兜底。
- 不是 turn_count 只是计数：它也参与上限判断。

- 不是图存 knobs 就自动迁移：要 hydrate。
- 不是 finish 由规则产生：来自 routing.kind。

- 不是规则越多越好：priority 决定先查谁。
- 不是 reduce 一定回到初始：要 creator_id。
- 不是所有目标都在五种里：可注册自定义。
