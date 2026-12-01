---
project: agno
feature: team
title: Team 多 Agent 协作
page_type: feature
schema_version: 1
refs:
  - path: libs/agno/agno/team/team.py
    symbols: [Team, respond_directly, determine_input_for_members]
  - path: libs/agno/agno/team/mode.py
    symbols: [TeamMode]
  - path: libs/agno/agno/team/task.py
    symbols: [TaskList, Task, TaskStatus]
---
## 一句话职责

`Team` 把多个 `Agent`（或嵌套 `Team`）组织成一个协作体，用四种调度模式与一份共享任务列表完成分工。

## 机制是什么

**Team 是「@dataclass(init=False) class Team」，与 Agent 同构但多了一层成员编排。** `team/team.py`（2121 行）字段 `members: Union[List[Union[Agent, "Team"]], Callable[..., List]]`——成员可以是 callable 工厂，运行时解析；`parent_team_id` / `workflow_id` 让它能嵌套进更大的 Team 或 Workflow。

**四种执行模式由 `TeamMode`（`team/mode.py`，26 行）显式定义。** 枚举值及 docstring 原文：

- `coordinate`（默认）：「Default supervisor pattern. Leader picks members, crafts tasks, synthesizes responses.」
- `route`：「Router pattern. Leader routes to a specialist and returns the member's response directly.」
- `broadcast`：「Leader delegates the same task to every member. `arun` runs the members concurrently; `run` runs them in sequence.」
- `tasks`：「Autonomous task-based execution. Leader decomposes goals into a shared task list, delegates tasks to members, and loops until all work is complete.」

**`respond_directly` 与 `determine_input_for_members` 是两个关键开关。** 前者让 leader 不处理成员响应、直接返回；后者（默认 True）表示 leader 会为成员重新构造输入，False 则把 run input 直接发给成员。`share_member_interactions` 决定当前 run 里成员间互动是否共享。

**`TaskList` 是 tasks 模式的核心数据结构**（`team/task.py`，260 行）。`Task` 字段含 `id`（uuid4 前 8 位）、`title`、`status`（`TaskStatus`：pending/in_progress/completed/failed/blocked）、`assignee`、`parent_id`、`dependencies`、`result`、`notes`。**这几乎就是一张带依赖图的任务表**。

## 怎么实现的

**任务依赖用「失败关闭」与失败传播。** `TaskList._is_blocked` 遍历 `task.dependencies`：依赖不存在返回 True（注释「Unknown dependency ID -- treat as blocked (fail-closed)」），依赖状态不在 `DEPENDENCY_SATISFIED_STATUSES`（只含 completed）也返回 True。`_update_blocked_statuses` 在每次 create/update 后重算：blocked 任务若 `_has_failed_dependency` 则标记为 failed 并写 result「Automatically failed: a dependency failed.」——docstring 明确这是为了「so that `all_terminal()` can detect completion and the loop does not deadlock」。

**任务列表存在 session_state 里。** `TASK_LIST_KEY = "_team_tasks"`，`load_task_list` / `save_task_list` 从 session_state 读写，`from_dict` 后会重新 `_update_blocked_statuses`——**反序列化也恢复依赖语义**，不只是数据。

**leader 给成员构造输入有专门的 helper。** `team/_tools.py`（699 行）里 `get_member_information` 提供成员信息、`_determine_team_member_interactions` 决定成员可见的互动、`_find_member_by_id` / `_find_member_route_by_id` 做成员路由。`team/_run.py`（10735 行）里 `_run_tasks` / `_arun_tasks` 是 tasks 模式的循环实现，还有大量 `_route_requirements_to_members` 处理成员 HITL 需求向上传播。

**对外仍保持 Agent 式接口。** `Team` 同样有 `run` / `arun` / `continue_run`、`get_tools` / `set_tools`、`get_session_state` 等，成员可经 `as_tool` 变成工具——**Team 既是编排器，也是可被上层调用的一个组件**。

## 关键取舍

**源码事实：** `team/mode.py`（26 行）四个枚举值的 docstring 原文分别含「supervisor pattern」「Router pattern」「Broadcast pattern」「Autonomous task-based execution」。`team/task.py`（260 行）`_is_blocked` 第 191 行注释「Unknown dependency ID -- treat as blocked (fail-closed)」；`_update_blocked_statuses` docstring「If a dependency has failed the dependent task is also marked failed so that `all_terminal()` can detect completion and the loop does not deadlock」。`task.py` 第 247 行 `TASK_LIST_KEY = "_team_tasks"`。`team/team.py`（2121 行）字段 `respond_directly` / `determine_input_for_members` / `share_member_interactions`。

**架构推论：** 「四模式显式枚举」让协作语义可枚举、可文档化，而非藏在布尔标志组合里。

**架构推论：** 「依赖失败传播」防止任务图死锁——这是任务编排系统的经典正确性要求。

**架构推论：** 「任务列表存 session_state」让长任务可续跑，但也意味着依赖图随会话持久化。

**架构推论：** 「Team 可 as_tool」让多 agent 与单 agent 在接口层统一，支持任意嵌套。

**而有一处主核明显更强：** Agno 的 `TaskList` 依赖图只做阻塞/失败传播，没有事务性：任务状态更新与 session_state 写入不在一个原子单元；主核 `txn/` 提供事务边界与 `pg_locks` 可见性。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/agno/agno/team/team.py` | `Team` | 多 Agent 协作体 |
| `libs/agno/agno/team/team.py` | `respond_directly` / `determine_input_for_members` | 响应与输入开关 |
| `libs/agno/agno/team/mode.py` | `TeamMode` | 四种执行模式枚举 |
| `libs/agno/agno/team/task.py` | `TaskList` / `Task` / `TaskStatus` | 共享任务图 |
| `libs/agno/agno/team/task.py` | `_update_blocked_statuses` | 依赖阻塞与失败传播 |
| `libs/agno/agno/team/task.py` | `load_task_list` / `save_task_list` | session_state 持久化 |
| `libs/agno/agno/team/_run.py` | `_run_tasks` / `_arun_tasks` | tasks 模式循环 |

## 参考

- [Agno 源码：team/task.py](https://github.com/agno-agi/agno/blob/main/libs/agno/agno/team/task.py)
- [Agno Team 文档](https://docs.agno.com/teams/overview)
- [PostgreSQL 事务隔离文档](https://www.postgresql.org/docs/current/transaction-iso.html)

## 与主核 / AI 的关系

Team 的任务编排与主核 `engine/db/` 的 `txn/` + `catalog/` 在「**共享状态与依赖管理**」上对照。

**TaskList ≈ 任务队列表。** `Task` 的 `dependencies` / `status` / `assignee` 近似一张 jobs 表；主核 `catalog/` 与 `txn/` 管理 schema 与事务状态。**差距在于**：Agno 的更新不是事务性的，主核的每一步状态变更在事务边界内并有 WAL 记录。

**失败传播 ≈ 级联约束。** `_update_blocked_statuses` 把依赖失败的 task 标记 failed，类似主核外键的级联行为——**都要防止「挂起态」永久停留**。

**四模式 ≈ 四种执行策略。** coordinate/route/broadcast/tasks 对应主核优化器在 nested loop / hash join / seq scan 之间的选择——**同一目标，多套策略，按场景切换**。

**而有一处主核明显更强：** 主核的 `pg_locks` 让锁等待可见、`VACUUM` 能回收死元组；Agno 的 TaskList 没有「死锁检测」或「孤儿任务回收」。

**对 agent 工程的五条启示。** 其一，**协作模式要显式枚举**，别用布尔组合堆出行为。其二，**任务依赖要失败关闭**，未知依赖当阻塞而非放行。其三，**依赖失败要向下传播**，防止任务图死锁。其四，**任务列表存 session_state** 才能让长任务续跑。其五，**Team 要可当工具用**，支持任意嵌套组合。
