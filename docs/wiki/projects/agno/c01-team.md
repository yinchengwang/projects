---
project: agno
feature: team
title: Team 多 Agent 协作
page_type: feature
schema_version: 2
refs:
  - path: libs/agno/agno/team/team.py
    symbols: [Team, respond_directly, determine_input_for_members]
  - path: libs/agno/agno/team/mode.py
    symbols: [TeamMode]
  - path: libs/agno/agno/team/task.py
    symbols: [TaskList, Task, TaskStatus]
---

<figure class="wiki-viz" data-viz="agno-c01-team" data-kind="flow-chart" data-title="Agno Team 多 Agent 协作：四种调度模式与任务依赖图"></figure>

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

### 为什么要有 TaskList

tasks 模式要一份共享清单 —— 多个成员对着同一张表工作。

### 为什么 all_terminal 重要

循环的出口条件 —— 不然后台循环永不结束。

### 为什么任务表要重算阻塞

依赖状态会变 —— 缓存会过时。

### 为什么失败要向下传播

否则下游任务永远等不到 —— 循环死锁。

### 为什么四种模式能共用同一套成员

模式只决定调度 —— 成员列表复用。

### 为什么用 TeamMode 覆盖布尔

两个布尔组合容易冲突 —— 枚举更安全。

### 为什么失败传播要写 result

免得只看到 failed 不知原因 —— 原因写进任务表。

### 为什么 Team 要能嵌套

一个 Team 可以当另一个 Team 的成员 —— 大团队里再分小团队。


### 为什么 Team 模式不止一个布尔

respond_directly、delegate_to_all_members、determine_input_for_members 三个布尔组合出多种行为 —— 加 TeamMode 后显式表达。

## 怎么实现的

**任务依赖用「失败关闭」与失败传播。** `TaskList._is_blocked` 遍历 `task.dependencies`：依赖不存在返回 True（注释「Unknown dependency ID -- treat as blocked (fail-closed)」），依赖状态不在 `DEPENDENCY_SATISFIED_STATUSES`（只含 completed）也返回 True。`_update_blocked_statuses` 在每次 create/update 后重算：blocked 任务若 `_has_failed_dependency` 则标记为 failed 并写 result「Automatically failed: a dependency failed.」——docstring 明确这是为了「so that `all_terminal()` can detect completion and the loop does not deadlock」。

**任务列表存在 session_state 里。** `TASK_LIST_KEY = "_team_tasks"`，`load_task_list` / `save_task_list` 从 session_state 读写，`from_dict` 后会重新 `_update_blocked_statuses`——**反序列化也恢复依赖语义**，不只是数据。

**leader 给成员构造输入有专门的 helper。** `team/_tools.py`（699 行）里 `get_member_information` 提供成员信息、`_determine_team_member_interactions` 决定成员可见的互动、`_find_member_by_id` / `_find_member_route_by_id` 做成员路由。`team/_run.py`（10735 行）里 `_run_tasks` / `_arun_tasks` 是 tasks 模式的循环实现，还有大量 `_route_requirements_to_members` 处理成员 HITL 需求向上传播。

**对外仍保持 Agent 式接口。** `Team` 同样有 `run` / `arun` / `continue_run`、`get_tools` / `set_tools`、`get_session_state` 等，成员可经 `as_tool` 变成工具——**Team 既是编排器，也是可被上层调用的一个组件**。

### 为什么 get_member_information 是 helper

成员描述要加进 leader 的上下文 —— 多个模式共用。

### 为什么用 uuid4 前 8 位

短 —— 够用即可。

### 为什么保存时重算

save 前保证状态一致。

### 为什么用 dataclass 而非 pydantic

Task 是内部结构 —— 不需要校验。


### 为什么任务表用 uuid4 前 8 位

短 —— 显示友好，也够区分。


### 为什么共享成员互动要显式开关

成员间互动可能很长 —— 共享与否影响上下文大小，所以做成开关。


### 为什么任务表按会话隔离

一个会话一个任务表 —— 不同会话的协作互不干扰，续跑也只恢复自己那份。


### 为什么任务结果与失败原因都进表

result 与 notes 都在任务表里 —— 成员不必回头翻对话就知道上一步发生了什么。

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

## 先讲个场景

### 场景一：四个模式命名明确

coordinate 是默认的 supervisor 模式，route 是路由，broadcast 是广播，tasks 是自主任务循环 —— 名字即语义。

### 场景二：成员可以是工厂函数

members 既可以是 Agent 列表，也可以是 callable —— 运行时才解析成员。

### 场景三：依赖失败要传播

blocked 任务有失败依赖会被标成 failed —— docstring 说这是为了让 all_terminal() 能检测完成。

### 场景四：任务表是 session_state 的一部分

TASK_LIST_KEY = _team_tasks，load/save 都在 session_state 里 —— 长任务能续跑。

### 场景五：leader 是成员之一

leader 是 Team 自己的模型 —— 它选成员、分任务、整合响应。

### 场景六：任务循环到全部终止

all_terminal() 为真才退出 —— 所以失败必须被传播成终态。

### 场景七：broadcast 的两种执行

arun 并发成员、run 串行成员 —— 同一模式，速度与顺序不同。

### 场景八：team 也能当工具

Team 可给别的 Team 调用 —— 任意嵌套组合。

### 场景九：四种模式不是并列的

coordinate 是默认 —— route 与 broadcast 是它的特化。

### 场景十：input 是谁的

determine_input_for_members 为 True 时 leader 为成员重写输入 —— 不然直接把 run input 发过去。

### 场景十一：模型就是 leader

传给 Team 的模型就是 leader —— 它决定怎么分派。

## 数据结构长什么样

### Team 的成员与嵌套字段

members（Agent 或 Team 或 callable）、parent_team_id、workflow_id —— 递归组合。

### TeamMode 的四个值

coordinate、route、broadcast、tasks —— 各有一段 docstring 说明。

### Task 的八个字段

id（uuid4 前 8 位）、title、status、assignee、parent_id、dependencies、result、notes —— 一张带依赖图的任务表。

### TaskStatus 五个值

pending、in_progress、completed、failed、blocked —— 状态机。

### respond_directly 与 determine_input_for_members

前者让 leader 不处理成员响应；后者默认 True，让 leader 为成员重新构造输入。

### delegate_to_all_members

把任务发给所有成员 —— 不该与 respond_directly 并用。

### Team 的嵌套身份

parent_team_id 与 workflow_id —— 嵌套时自动设置。

### 为什么 Task.id 取 uuid4 前 8 位

短 id 便于读，也够唯一 —— 显示在任务列表里。

### assignee 指向谁

负责该任务的成员 id —— 由 leader 指派。

### parent_id 的作用

任务可以有父任务 —— 形成树。

### dependencies 的形状

一组依赖任务 id —— 决定该任务何时 unblocked。

### result 与 notes 的分工

result 存结果、notes 存备注 —— 都进任务表。

### DEPENDENCY_SATISFIED_STATUSES

只含 completed —— 依赖满足的判定标准。

### TeamMode 是 str 枚举

class TeamMode(str, Enum) —— 可以直接当字符串比较。

### 为什么模式用枚举

四种行为差异很大 —— 枚举能在类型层面表达。

### 为什么默认 coordinate

大多数团队是 leader 汇总成员 —— supervisor 是默认。

### broadcast 的两个 run

arun 并发、run 串行 —— 同一模式两种执行。

### max_iterations

mode=tasks 时自主循环最多迭代几次 —— 默认 10。

### 为什么 respond_directly 与 delegate 不能并用

一个不处理响应，一个发给所有人 —— 语义冲突。

### 为什么 members 是 Union 三种

列表、可调用、或者单个 —— 允许延迟解析。

### 为什么 Task 是 dataclass

字段多、要序列化 —— dataclass 最省。

### 为什么有 parent_id

任务有父子关系 —— 大目标拆成子任务。

### 为什么有 notes

任务备注不断累积 —— 与 result 分开。

### 为什么 dependencies 是列表

一个任务可能依赖多个 —— 全部满足才算。

### 为什么 assignee 存在 Task 上

每个任务有自己的负责人 —— 不藏在 Team。

### 结构小结

一个成员列表、一个模式枚举、一张带依赖的任务表、一个存在 session 的任务键 —— Team 的数据结构就这四样。

### 为什么 task 有 id 与 parent_id

两个都有 —— 一个是身份，一个是归属。

### 为什么用 TaskStatus 而不是布尔

五种状态 —— 布尔表达不了。

### 为什么 TaskList 有 from_dict

任务表要能从 session 恢复 —— 序列化往返。

### 为什么成员有 role 字段

Team 里角色说明 —— 在嵌套时有用。

### 为什么 TeamMode 有 docstring

每种模式的原文说明都在 —— 本身就是文档。

### 为什么 respond_directly 在字段里

一个布尔切换响应是否被 leader 处理 —— 简单直观。

### 为什么有 max_iterations

自主循环不能无限跑 —— 上限约束。

### 为什么有 parent_team_id

嵌套 Team 要知道父是谁 —— 自动设置。

### 为什么 Team 也有 workflow_id

Team 可以进 workflow —— 记录归属。

## 一次操作里数据怎么变

### 一次 create_task

新任务写进 TaskList，然后 _update_blocked_statuses 重算 —— 阻塞状态立刻更新。

### 一次 依赖判定

_is_blocked 遍历 dependencies：不存在 → True，状态不是 completed → True。

### 一次 失败传播

有失败依赖的 blocked 任务标 failed，result 写 Automatically failed: a dependency failed.

### 一次 from_dict

反序列化后重新 _update_blocked_statuses —— 语义也恢复了。

### 一次 leader 构造成员输入

team/_tools.py 的 get_member_information helper 拼出成员描述 —— determine_input_for_members 决定用不用它。

### 一次 新建任务

TaskList.create 写进列表 —— 再重算阻塞。

### 一次 更新状态

update 之后同样重算 —— 状态变了阻塞会变。

### 一次 检测失败依赖

_has_failed_dependency 在 _update_blocked_statuses 里调用。

### 一次 自动失败写 result

Automatically failed: a dependency failed. —— 写明原因。

### 一次 从 session_state 读

load_task_list 读 TASK_LIST_KEY —— 没有就是空的。

### 一次 写回 session_state

save_task_list 把最新列表写回 —— 供下次读。

### 一次 阻塞状态的重算

_update_blocked_statuses 每次 create/update 后跑 —— 全表扫。

### 一次 依赖被满足

只含 completed —— 严格。

### 一次 任务被标记失败

_has_failed_dependency 决定是否标 failed。

### 一次 循环退出

all_terminal() 检测完成 —— 不再继续。

### 一次 成员互动的共享

share_member_interactions 决定把互动放进上下文。

### 一次 输入的直接发送

determine_input_for_members=False → run input 直接发成员。

### 一次 添加任务的依赖

create 时带 dependencies —— 立刻参与阻塞判定。

### 一次 读不到任务表

load_task_list 返回空列表 —— 第一次进入 tasks 模式。

### 一次 任务完成

completed 让依赖者 unblocked —— 下一轮重算。

### 一次 父任务与子任务

parent_id 建立树 —— 循环按列表顺序跑。

### 一次 成员的响应

leader 拿到成员响应 —— 决定整合还是直接返回。

### 一次 构造 Team

members 列表翻译成成员对象 —— callable 此时才调用。

### 一次 模式选择

mode 设了就用它 —— 否则看布尔开关。

### 一次 leader 的下一轮

根据结果决定再分还是收尾 —— tasks 模式循环。

### 一次 依赖的更新

新的依赖写进 dependencies —— 已阻塞的重算。

### 一次 子任务

带 parent_id 的创建 —— 树结构。

### 一次 成员被选中

coordinate 模式下 leader 选成员 —— 然后 craft task。

### 一次 广播的重复

broadcast 把同一任务发给每个成员 —— 每个都跑一次。

### 一次 响应直接返回

respond_directly 为真时成员响应不再加工。

### 一次 leader 整合响应

supervisor 模式把成员结果拼起来 —— 作为最终输出。

### 一次 任务表的保存

save_task_list 在每次变更后 —— 状态不丢。

### 一次 从 session 恢复

from_dict 重建 TaskList —— 然后 _update_blocked_statuses。

## 边界与常见误解

- 不是所有成员都在一个列表里：members 可以是 callable，运行时才解析。
- 不是依赖满足就自动跑：DEPENDENCY_SATISFIED_STATUSES 只含 completed。
- 不是 blocked 会永久停留：失败依赖会向下传播并把任务标 failed。
- 不是响应默认由 leader 整合：respond_directly 为真时直接返回成员的。

- 不是所有模式能叠加：TeamMode 是单选，设了 mode 就覆盖布尔开关。
- 不是所有任务都会执行：dependencies 未满足的任务被阻塞。
- 不是 delegate 给所有成员就并行：run 串行，arun 并发。
- 不是任务表只有一份作用域：它在 session 里，按 session 隔离。

- 不是所有依赖都算数：只认 DEPENDENCY_SATISFIED_STATUSES 里的状态。
- 不是任务永远能 unblock：依赖失败会把任务标 failed。
- 不是 mode 与布尔开关并存：设了 mode 就覆盖。
- 不是 Team 只能有一层：Team 可以嵌套 Team。

- 不是所有成员都在一个列表里：members 可以是 callable，运行时才解析。
- 不是依赖满足就自动跑：DEPENDENCY_SATISFIED_STATUSES 只含 completed。
- 不是 blocked 会永久停留：失败依赖会向下传播并把任务标 failed。

- 不是 all_terminal 只看 completed：failed 也算终态。
- 不是有依赖就一定被阻塞：依赖满足就不阻塞。
- 不是协作模式只有 leader 一个角色：成员也能当子 Team 的 leader。
- 不是 Task 永远存活：会话结束任务表还在 session_state 里。

- 不是所有任务都挂在一棵树上：parent_id 可以为空。
- 不是 notes 会自动清理：它会一直累积。
