---
project: ag2
feature: workflow-delegation
title: TransitionGraph 编排与子智能体委派
page_type: feature
schema_version: 1
refs:
  - path: ag2/network/transitions.py
    symbols: [TransitionGraph, Transition, RoundRobinTarget, TerminateTarget, ToolCalled, TransitionRegistry]
  - path: ag2/network/adapters/workflow.py
    symbols: [WorkflowAdapter, fold, WorkflowState]
  - path: ag2/tools/subagents/run_task.py
    symbols: [run_task, TaskResult, Forwarder]
---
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

## 怎么实现的

**`fold` 的顺序是被设计过的，每一步都有注释。** 先是 `EV_CONTEXT_SET` 的旁路（"Context-variable mutations don't advance turn bookkeeping — they're auxiliary metadata, applied before the substantive gate so the new value is visible to the next fold."）；然后 `_is_substantive` 过滤；接着**在 `select_next` 之前先应用包里的 `context_updates`**（注释 "Approve context mutations carried on the packet BEFORE ``select_next`` so a ``ContextEquals`` rule can match values the same packet just set (atomic state-update + speaker-advance)."）；再构造「记账已推进」的新状态（`last_speaker_id = envelope.sender_id`、`turn_count + 1`），**让转移规则看到包含本包的回合数**；最后三段路由：
1. `routing.kind == "finish"` → `expected_next_speaker = None`、`pending_close_reason = reason`（"a tool that returned ``Finish`` is the most explicit intent the agent can express"）；
2. `routing.kind == "handoff"` 且带 `routing.target` → 直接信任工具的选择（"from a typed ``Handoff`` return trusts the tool's pick directly"）；
3. 否则 `self._select(graph, new_state, envelope)` 走静态规则。

**`RoundRobinTarget.resolve` 有防御分支**：`order` 为空返回 `TransitionDecision(next_speaker=None, close_reason="no_participants")`；锚点 `state.last_speaker_id or envelope.sender_id` 不在 `order` 里时 `next_idx = 0`——**锚点丢失时从头开始，而不是抛异常**。

**`TransitionRegistry` 是「类级懒单例 + 实例隔离」的双层设计。** docstring："Constructed pre-populated with the built-ins…Tests / multi-tenant callers that need isolation construct their own and pass to ``TransitionGraph.loads(data, registry=)``."，`default()` 用 `_DEFAULT` class 变量懒初始化。**「全局默认 + 可注入实例」是避免测试互相污染的常见做法。**

**`run_task` 的异常处理三层分别有明确语义。** `CancelledError`：先 `forwarder.reject(exc)`，取 `origin.reason` 与 `PARENT_CANCELLED` 兜底，`usage` 照取，然后判断「是否只是父上下文被 halt 而非真正取消」——`if origin is None or not origin.halted or cancelling is not None and cancelling(): raise`，否则返回 `TaskResult(..., cancelled=True)`；一般异常：`HumanInputError` 必须 re-raise（人类输入问题不能吞成子任务失败），其他包成 `TaskResult(error=exc)`；成功：返回 `reply.body` 与 `usage`。`finally` 里 `forwarder.close()` 与 `registry.unregister(task_id)`——**注册与反注册必须配对**。

`_inherited_dependencies` 的 docstring 交代继承语义："Values the caller supplied for the request (``ask(dependencies=...)`` or set at runtime) override the worker's own. The parent's configuration (its constructor dependencies and plugin defaults) only fills keys the worker does not configure itself, and stays marked as configuration downstream."——**请求级依赖覆盖、配置级依赖只补缺**。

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
