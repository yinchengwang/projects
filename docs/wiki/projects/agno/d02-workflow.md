---
project: agno
feature: workflow
title: 工作流编排
page_type: feature
schema_version: 1
refs:
  - path: libs/agno/agno/workflow/workflow.py
    symbols: [Workflow, _execute]
  - path: libs/agno/agno/workflow/step.py
    symbols: [Step, execute]
---
## 一句话职责

`Workflow` 把若干 `Step` 串成可暂停、可续跑、可持久化的流程，每步可包装 Agent、Team、函数甚至嵌套 Workflow。

## 机制是什么

**`Workflow`（`workflow/workflow.py`，12165 行）是「步骤链的拥有者」。** 字段 `steps` 可以是列表，也可以是一个 callable（`self.steps` 为 callable 时走自定义执行器）；`as_tool` 让整个工作流变成一个工具；`store_executor_outputs` / `session_state` / `media_storage` 控制执行细节。

**`_execute` 是同步执行器。** 它把 `workflow_run_response.status` 设为 `running`，然后分两条大路：

- `self.steps` 是 callable：检查 `iscoroutinefunction` / `isasyncgenfunction`，同步路径遇到异步函数直接 `ValueError("Cannot use async function with synchronous execution")`；生成器函数则逐块消费、拼 content。
- `self.steps` 是步骤列表：`for i, step in enumerate(self.steps)`，每步前 `raise_if_cancelled`，用 `_create_step_input` 构造带前序输出的 `StepInput`，检查 HITL（`step_pause_status`），必要时 `apply_pause_state` + `save_paused_session` 并 return。

**`Step`（`workflow/step.py`，3874 行）是单步的通用包装。** `_executor_type` 区分 `function` / `agent` / `team` / `workflow` 等；`Step.execute` 返回 `StepOutput`，并支持 `execute_stream` / `aexecute` / `aexecute_stream` 四种形态。

## 怎么实现的

**每步都浅拷贝 run_context，防止选项泄漏。** `Step.execute` 第 1244 行 `run_context = copy(run_context) if run_context is not None else None`，注释原文「Shallow-copy run_context so options resolved here don't leak into the next step」。session_state 则有意共享引用（注释「run_context.session_state is shared intentionally across steps in the same workflow」），但嵌套工作流的 `session_state` 参数用 `deepcopy`——**同一流程内共享、跨流程隔离**。

**错误策略按 `on_error` 处理。** `Workflow._execute` 的 `except Exception as step_error` 分支按 `_step_on_error` / `_check_failed_step` / `_record_failed_step`（文件顶部定义）处理；`UnresolvableCallableError` 单独重抛，注释解释「skipping would silently complete a run that could not do its work」。

**HITL 暂停点覆盖步骤与路由。** 对 `Router` 步骤，除普通 pause 检查外还调用 `step_pause_status(..., for_route_selection=True)` 检查路由选择确认。暂停时 `apply_pause_state` 记录当前步骤索引与已收集输出，`save_paused_session` 落盘，等待后续 `continue_run`。

**媒体流跨步骤传递有专门管理。** `_execute` 维护 `shared_images/videos/audio/files` 与 `output_*` 两组列表，`_record_input_media` 记录输入媒体；`Step.execute` 用 `_rehydrate_step_input_media` 与 `_resolve_media_storage` 处理媒体重载。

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
