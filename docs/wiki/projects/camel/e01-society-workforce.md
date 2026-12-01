---
project: camel
feature: society-workforce
title: 多智能体协作与 Workforce
page_type: feature
schema_version: 1
refs:
  - path: camel/societies/workforce/workforce.py
    symbols: [Workforce, process_task, pipeline_build, add_single_agent_worker, add_role_playing_worker]
  - path: camel/societies/workforce/task_channel.py
    symbols: [TaskChannel, Packet, PacketStatus]
  - path: camel/societies/workforce/single_agent_worker.py
    symbols: [SingleAgentWorker, AgentPool]
---
## 一句话职责

`Workforce` 是 CAMEL 的多智能体调度中枢：它持有一个内部任务通道（`TaskChannel`）、一组 worker（`SingleAgentWorker` / `RolePlayingWorker`），按 `WorkforceMode` 决定「自动拆解任务」还是「跑预定义流水线」，并用 `WorkforceState` 支持暂停/恢复的人类介入。

## 机制是什么

`camel/societies/workforce/` 有 17 个 py 文件、13423 行，是整个 `camel/` 包第三大的子系统（仅次于 toolkits 与 models）。`workforce.py` 单文件 6314 行，是这套机制的骨架。

设计上有三层结构，源码里的类定义顺序就体现了它：

1. **状态与模式枚举**：`class WorkforceState(Enum)` 只有 `IDLE` / `RUNNING` / `PAUSED` / `STOPPED` 四态，docstring 写「Workforce execution state for human intervention support」——**状态机是为“人类介入”服务的**；`class WorkforceMode(Enum)` 只有 `AUTO_DECOMPOSE`（「Automatic task decomposition mode」）与 `PIPELINE`（「Predefined pipeline mode」）两模式。
2. **快照对象**：`class WorkforceSnapshot` 保存 `main_task`、`pending_tasks`（deque）、`completed_tasks`、`task_dependencies`、`assignees`、`current_task_index`、`description` 与 `timestamp`，构造函数里每个容器都做了 `.copy()`——**快照必须是隔离副本，否则恢复时会与在跑的任务共享状态**。
3. **调度主体**：`class Workforce(BaseNode)`，承担任务拆解、worker 管理、流水线构建与结果汇总。

`TaskChannel` 是内部消息总线，docstring 说明它「uses a hybrid data structure approach: Hash map (_task_dict) for O(1) task lookup by ID / Status-based index (_task_by_status) for efficient filtering by status / Assignee/publisher queues for ordered task processing」——**一个字典 + 三个索引**，这是典型的多视图索引设计。`Packet` 包住 `task` 加 `publisher_id`、`assignee_id`、`status`；`PacketStatus` 四态 `SENT` / `PROCESSING` / `RETURNED` / `ARCHIVED`，`ARCHIVED` 的 docstring 写「the content of the task inside will not be changed. The task is considered as a dependency.」——**归档态专供依赖消费**。

## 怎么实现的

`_decompose_task(task, stream_callback=None)` 的第一步是**模式判断**：`if self.mode == WorkforceMode.PIPELINE: return []`——流水线模式下不拆解，直接用预定义任务。否则用 `TASK_DECOMPOSE_PROMPT.format(content=task.content, child_nodes_info=self._get_child_nodes_info(), additional_info=task.additional_info)` 组成 prompt，`self.task_agent.reset()` 后调 `task.decompose(self.task_agent, decompose_prompt, stream_callback=...)`。返回值可能是 `List[Task]` 也可能是 `Generator`：流式分支里包一层生成器，每批新任务到达就 `all_subtasks.extend(new_tasks)` 并 `_update_dependencies_for_decomposition(task, all_subtasks)`——**依赖关系随流式批次增量维护**，而不是等全部到齐再算。

`pipeline_build()` 的语义是「把 builder 里的结构性描述固化成一串带依赖的 Task」：`tasks = self._pipeline_builder.build()` → `self.set_pipeline_tasks(tasks)`，`_pipeline_builder` 为空则 `raise ValueError("No pipeline tasks defined")`。`set_pipeline_tasks` 里有两处硬约束：`if not tasks: raise ValueError("Cannot set empty task list for pipeline")`；以及**自动切模式** `if self.mode != WorkforceMode.PIPELINE: self.mode = WorkforceMode.PIPELINE`，并在切模式前 `self._pending_tasks.clear()` / `self._task_dependencies.clear()`——**换模式等于清空旧账**。`pipeline_add` / `pipeline_fork` / `pipeline_join` / `add_parallel_pipeline_tasks` / `add_sync_pipeline_task` 都是链式返回 `self` 的构建器方法。

`process_task(task)` 是同步外壳：内部先探测 `asyncio.get_running_loop()`，再交给 `_process_task_with_intervention(task)`，后者自己创建/复用事件循环（`asyncio.get_event_loop()` 若已关闭就 `asyncio.new_event_loop()`），`run_until_complete(self._process_task_with_snapshot(task))`；`finally` 里的清理有明显区分：`if self._state == WorkforceState.PAUSED` 就**保留 loop**（注释「Keep alive to support resume()」），否则关闭并确保异步生成器收尾。**这是「暂停要能续跑」倒逼出的资源管理设计**。

`add_single_agent_worker(worker: SingleAgentWorker)` / `add_role_playing_worker(...)` 把 worker 挂进树：`BaseNode` 的父子关系限制里明确写了「`elif isinstance(child, Workforce):`」用于处理嵌套 workforce 的场景（`Workforce instances do not participate in memory sharing`，见 docstring）。`SingleAgentWorker` 内部有一个 `AgentPool`：`initial_size=1`、`max_size=10`、`auto_scale=True`、`idle_timeout=180.0`、`cleanup_interval=60.0`，用 `deque` 存可用 agent、`set` 存在用 agent、`dict` 存最后使用时间，并用 `asyncio.Lock` + `asyncio.Condition` 做并发控制，另有 `_total_borrows` / `_pool_hits` / `_agents_cleaned` 等计数——**这是把数据库的「连接池」思想搬到了 agent 上**。

`TaskChannel.get_assigned_task_by_assignee` 的实现注释点出了核心难点：「Atomically get and claim a task from the channel that has been assigned to the assignee. This prevents race conditions where multiple concurrent calls might retrieve the same task.」——**取与认领必须原子**，否则两个 worker 会抢同一任务。

## 关键取舍

**源码事实：** `camel/societies/workforce/workforce.py`（6314 行）里 `WorkforceState` 四态、`WorkforceMode` 两模式、`WorkforceSnapshot` 全字段 `.copy()`；`_decompose_task` 首行 `if self.mode == WorkforceMode.PIPELINE: return []`；`pipeline_build` 在 `_pipeline_builder is None` 时抛 `ValueError("No pipeline tasks defined")`；`_process_task_with_intervention` 的 `finally` 里 `if self._state == WorkforceState.PAUSED:` 保留 loop；`task_channel.py` 的 `PacketStatus.ARCHIVED` docstring「The task is considered as a dependency.」；`single_agent_worker.py` 的 `AgentPool` 默认 `max_size=10, idle_timeout=180.0`。

**架构推论：** 「状态机 + 快照 + 事件循环常驻」是**为人类介入让路的架构**——暂停不是终止，所以资源不能立刻释放。

**架构推论：** 「一个字典 + 三个索引」让按 id / 按状态 / 按属主三类查询都不必全扫，**是典型的读多写少优化**，代价是每次状态变更要同步维护所有索引（源码里的 `_cleanup_task_from_indexes` 就是这个代价）。

**架构推论：** 「拆解流式 + 依赖增量更新」让调度能早就绪、早开工，但**依赖图在生成过程中处于中间态**，一旦流式中断可能留下半张图。

**架构推论：** 「AgentPool 借用/归还 + 空闲回收」把 agent 当稀缺资源管理，**避免每次任务都重建上下文**，代价是 agent 状态可能在任务间泄漏（所以要有 `reset`）。

而有一处主核明显更强：**「任务状态与依赖图的持久可查询」**。`WorkforceSnapshot` 只在内存里保存、`TaskChannel` 的状态也只活在进程内；对照 `engine/db/src/catalog/catalog.c` 与 `pg_locks`——**主核把对象状态、锁持有者、等待队列都做成系统表里的行**，崩溃重启后仍可读（还有 WAL 保证）。CAMEL 的 workforce 一旦进程退出，`RUNNING` 中的任务与依赖关系就丢了。**「调度状态应当是持久数据而非内存对象」是这里最该补的一课**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `camel/societies/workforce/workforce.py` | `Workforce` | 多 worker 调度主体（6314 行） |
| `camel/societies/workforce/workforce.py` | `process_task` | 同步入口，内部驱动事件循环 |
| `camel/societies/workforce/workforce.py` | `pipeline_build` | 把 builder 固化成带依赖的任务序列 |
| `camel/societies/workforce/workforce.py` | `add_single_agent_worker` / `add_role_playing_worker` | worker 挂载 |
| `camel/societies/workforce/task_channel.py` | `TaskChannel` / `Packet` / `PacketStatus` | 任务总线（字典 + 三索引） |
| `camel/societies/workforce/single_agent_worker.py` | `SingleAgentWorker` / `AgentPool` | 单 agent worker 与 agent 连接池 |

## 参考

- [CAMEL 源码：workforce.py](https://github.com/camel-ai/camel/blob/master/camel/societies/workforce/workforce.py)
- [CAMEL 文档：Workforce](https://docs.camel-ai.org/key_modules/workforce.html)
- [PostgreSQL pg_locks 文档](https://www.postgresql.org/docs/current/view-pg-locks.html)

## 与主核 / AI 的关系

Workforce 做的是「多执行单元 + 共享任务队列 + 状态机」，主核 `engine/db/` 做的是「多事务 + 共享页 + 锁与等待队列」——**两者是同构的调度问题**。

**对照一：`TaskChannel` 的三索引与 `pg_locks` 的多维视图。** CAMEL 为「按 id / 按状态 / 按属主」各建一个索引；PG 的 `pg_locks` 允许按 `locktype`、`relation`、`pid`、`granted` 多维查询，且不需要为每种维度单独建数据结构。**启示：查询维度应当做成可组合的视图，而不是每个维度一份冗余索引**——后者维护成本随维度线性增长。

**对照二：`PacketStatus.ARCHIVED` 与 MVCC 的旧版本。** 归档态「内容不再改变、只作依赖使用」，对应 `engine/db/src/txn/mvcc.c` 里被 `xmax` 标记的老版本——**它们仍可能被老快照读到，所以不能立刻回收**。**启示：调度系统也需要“只读的历史态”**，否则重复依赖会被反复重算。

**对照三：`WorkforceState.PAUSED` 保留事件循环与事务的 `PREPARED` 状态。** 暂停时资源不释放、loop 常驻，等价于事务的二阶段提交准备态——**已占用的资源必须持有到恢复或放弃**。**启示：状态机里凡是“可恢复”的态，都要明确“持有什么、持有多久”**。

**对照四：`AgentPool` 与 buffer pool。** `AgentPool` 用 `deque` 存空闲、`set` 存在用、`idle_timeout=180.0` 回收，与 `engine/db/src/storage/pager.c` 的 Clock 替换在策略上高度相似（保留热对象、清理冷对象）。**区别：主核有 pin_count 保证正在使用的帧不被换出，CAMEL 用 `_in_use_agents` 集合做同类保护**。**启示：池化必须区分“在用”与“空闲”，且在用集合的移除必须成对出现**。

**对照五：`WorkforceSnapshot` 只在内存与 WAL + catalog 的持久化。** 快照、状态、依赖图全在进程内；主核把目录、锁、事务状态写进页并先写 WAL，崩溃后可恢复。**启示：调度状态必须持久化**——这是本页指出的最主要差距，也是 `DESIGN.md` 里「一条 SQL 从文本走到结果，并且崩溃后不丢不重」的同一纪律。

对 agent 工程最直接的价值有五条。其一，**状态机为人类介入而设计**，暂停/恢复是一等能力。其二，**快照容器一律深拷贝**，避免恢复时共享可变状态。其三，**取任务与认领必须原子**，否则多 worker 抢同一任务。其四，**把 agent 当池化资源管理**，带空闲回收与命中统计。其五，**「调度状态持久化、查询维度可组合、可恢复态要声明持有资源」**——这三条是主核领先、多 agent 编排最该对标的纪律。
