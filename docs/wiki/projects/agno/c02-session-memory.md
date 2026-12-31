---
project: agno
feature: session-memory
title: 会话状态与记忆
page_type: feature
schema_version: 2
refs:
  - path: libs/agno/agno/session/agent.py
    symbols: [AgentSession, upsert_run]
  - path: libs/agno/agno/memory/manager.py
    symbols: [MemoryManager, MemorySearchResponse]
---

<figure class="wiki-viz" data-viz="agno-c02-session-memory" data-kind="flow-chart" data-title="Agno 会话状态与记忆：AgentSession、agentic 记忆与深拷贝读取"></figure>

## 一句话职责

`AgentSession` 以 run 为单元保存会话快照，`MemoryManager` 用 agentic 工具调用从对话里抽取用户记忆并支持语义检索。

## 机制是什么

**Agno 把「会话」与「记忆」分成两个不同生命周期的系统。** `session/agent.py`（297 行）的 `AgentSession` 是「stored in the database」的会话对象：字段含 `session_id`、`agent_id`、`team_id`、`user_id`、`workflow_id`、`session_data`、`agent_data`、`runs`（`List[Union[RunOutput, TeamRunOutput]]`）、`summary`、`created_at` / `updated_at`。**运行历史是 session 的一部分，而不是外挂日志**。

**`upsert_run` 是「按 run_id 幂等替换」。** 它遍历 `self.runs`，找到相同 `run_id` 就替换，否则 append；替换时保留 `queue_attempt` 粘性字段——注释写明「queue_attempt is sticky: the generation stamp lives on the stored row (written by the queue worker's fenced patch), and a whole-run save from execution — which never knows its attempt — must not erase it」。**这是分布式队列与执行器并发写入时的防护**。

**`get_run` 返回深拷贝。** docstring 解释：历史 run 对象在 session 多次读之间共享，而调用方会改（后台 continue 改 status、HITL 写 answers），直接返回共享对象会在没落盘前就把变更发布给其他读者——**所以每个调用者拿自己的副本**。

**`MemoryManager`（`memory/manager.py`，1595 行）是 agentic 的。** 它不是简单「读最后 N 条消息存进去」，而是把记忆操作包装成工具交给模型：`_get_db_tools` 生成 add/update/delete/clear 工具，`determine_tools_for_model` 决定本次开放哪些，`create_or_update_memories` 构造 system message + 现有记忆 + 对话消息，让模型调工具做增删改。

### 为什么记忆是 agentic 的

不是读最后 N 条消息存起来 —— 而是把增删改做成工具让模型调用。

### 为什么记忆操作要成工具

让模型决定增删改 —— 而不是框架硬编码。

### 为什么 run 是一等单元

历史、指标、HITL 状态都按 run 定位 —— 续跑也用。

### 为什么记忆模型要单独记账

它与主模型不同 —— 开销要能分清。

### 为什么深拷贝换隔离

共享对象会被调用方改 —— 副本安全。

### 为什么把工具交给模型

记忆是语义判断 —— 模型比规则合适。

### 为什么要有单独的记忆模型

记忆抽取与对话生成是两件事 —— 分开。

### 为什么 run 要深拷贝返回

多读者共享一个对象 —— 改一个会影响别的。

### 为什么用工具做记忆

增删改是语义操作 —— 模型来定。

### 为什么会话不直接存成 JSON

要能局部更新 —— 字段化。

## 怎么实现的

**会话读取有精细的过滤。** `AgentSession.get_messages` 支持 `agent_id` / `team_id` / `last_n_runs` / `limit` / `skip_roles` / `skip_statuses` / `skip_history_messages`；默认跳过 `HISTORY_SKIP_STATUSES`，且过滤掉 `parent_run_id is not None` 的 run（注释「Skip any messages that might be part of members of teams (for session re-use)」）——**避免把团队成员的内部消息混入父会话上下文**。

**记忆抽取是「模型 + 工具循环」。** `create_or_update_memories` 用 `deepcopy(self.model)` 避免污染主模型，`model_copy.response(messages=messages_for_model, tools=_tools)` 跑工具循环；有 tool_calls 就置 `memories_updated = True`；最后 `accumulate_tool_loop_metrics(..., ModelType.MEMORY_MODEL, run_metrics)` 把记忆模型的开销单独记账。

**记忆更新走「读—改—回读」闭环。** `update_memory_task` 从 db 读现有记忆，转成 `[{"memory_id", "memory"}]` 传给 `run_memory_task`，模型改完后再次 `read_from_db` 刷新。若 db 是 `AsyncBaseDb` 而调用同步方法会直接 `ValueError`——**同步/异步边界用类型检查强制**。

**语义检索有结构化输出。** `MemorySearchResponse`（第 36 行）是 pydantic 模型，只含 `memory_ids` 字段——`search_user_memories` 让模型输出「哪些记忆 ID 最相关」，把检索决策变成结构化输出而非文本。

### 为什么用深拷贝

历史对象在多次读取间共享 —— 直接返回会让变更在落盘前泄漏给别的读者。

### 为什么用 deepcopy 而不是引用

隔离 —— 每个调用者一份。

### 为什么用 pydantic 做检索输出

结构化就靠它 —— 字段可校验。

### 为什么 tool_calls 决定 memories_updated

有调用才说明改过 —— 一个标记。

### 为什么用 type check 强制异步

同步方法配异步库会出问题 —— 提前拒绝。

### 为什么用 read_from_db 再读

模型改完要确认落库 —— 回读。

### 为什么记忆单独一套 model

与主模型不同 —— 也单独记账。

## 关键取舍

**源码事实：** `session/agent.py`（297 行）`upsert_run` 第 111-117 行注释原文「queue_attempt is sticky: the generation stamp lives on the stored row (written by the queue worker's fenced patch), and a whole-run save from execution — which never knows its attempt — must not erase it」；`get_run` docstring 原文「each caller gets a run of its own」。`memory/manager.py`（1595 行）`create_or_update_memories`（第 1050 行）第 1073 行 `model_copy = deepcopy(self.model)`，第 1110 行 `accumulate_tool_loop_metrics(..., ModelType.MEMORY_MODEL, ...)`；`update_memory_task`（第 490 行）第 499-502 行对 async DB 抛 ValueError。

**架构推论：** 「run 是会话的一等单元」让历史、指标、HITL 状态都能按 run 定位与续跑。

**架构推论：** 「queue_attempt 粘性」体现并发写入下的**字段所有权**纪律：谁写的字段谁负责。

**架构推论：** 「get_run 深拷贝」用性能换隔离，避免隐式共享变更。

**架构推论：** 「记忆 agentic 化」把抽取正确性交给模型工具调用，但代价是额外模型开销（单独记账）。

**而有一处主核明显更强：** Agno 的会话持久化没有事务边界，`upsert_run` 与 memory 的 db 写入各自独立；主核 `txn/` + WAL 保证一组写要么全成要么全败。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/agno/agno/session/agent.py` | `AgentSession` | 会话快照对象 |
| `libs/agno/agno/session/agent.py` | `upsert_run` | 按 run_id 幂等替换 |
| `libs/agno/agno/session/agent.py` | `get_run` / `get_messages` | 深拷贝读取与消息过滤 |
| `libs/agno/agno/memory/manager.py` | `MemoryManager` | agentic 记忆管理器 |
| `libs/agno/agno/memory/manager.py` | `create_or_update_memories` | 模型 + 工具抽取 |
| `libs/agno/agno/memory/manager.py` | `MemorySearchResponse` | 语义检索结构化输出 |
| `libs/agno/agno/memory/manager.py` | `update_memory_task` | 读—改—回读闭环 |

## 参考

- [Agno 源码：session/agent.py](https://github.com/agno-agi/agno/blob/main/libs/agno/agno/session/agent.py)
- [Agno Memory 文档](https://docs.agno.com/memory/overview)
- [PostgreSQL MVCC 文档](https://www.postgresql.org/docs/current/mvcc.html)

## 与主核 / AI 的关系

会话与记忆系统在主核 `engine/db/` 面前，核心差距是「**并发隔离与事务边界**」。

**session runs ≈ 表行。** `AgentSession.runs` 是一组 run 记录，`upsert_run` 是幂等 upsert；主核的 heap 表行有 `xmin`/`xmax` 做 MVCC 可见性判断。**差距在于**：Agno 没有版本链，`get_run` 只能靠深拷贝避免共享变更。

**queue_attempt 粘性 ≈ 系统列所有权。** queue worker 写 generation stamp，执行器保存时不能擦掉——对应主核 `xmin`/`xmax` 由事务层独占管理，普通 UPDATE 不改系统列。

**记忆 agentic 工具 ≈ 存储过程。** `MemoryManager` 把增删改包装成工具让模型调用，类似主核把数据操作封装进 `spi/`——**上层只看到意图，下层保证执行**。

**而有一处主核明显更强：** 主核 `VACUUM` 能回收死元组、`pg_stat_activity` 能看当前活动；Agno 的会话与记忆没有可见的「正在改什么、改到哪一步」视图。

**对 agent 工程的五条启示。** 其一，**会话以运行为单元**，便于定位与续跑。其二，**并发写入要区分字段所有权**（粘性字段不能被另一方覆盖）。其三，**读历史返回副本**，避免隐式共享变更。其四，**记忆抽取可用工具循环**，但要单独记账模型开销。其五，**语义检索用结构化输出**，让「哪些相关」可机读。

## 先讲个场景

### 场景一：会话与记忆是两个系统

AgentSession 是数据库里的会话对象 —— MemoryManager 是 agentic 的记忆管理器，两套生命周期。

### 场景二：运行历史是会话的一部分

runs: List[Union[RunOutput, TeamRunOutput]] —— 历史留在 session 里，不是外挂日志。

### 场景三：upsert 幂等替换

按 run_id：找到就替换，否则 append —— 同一次运行不会重复。

### 场景四：读历史返回副本

get_run 返回深拷贝 —— 注释说每个调用者拿一份自己的。

### 场景五：记忆也要记账

accumulate_tool_loop_metrics(..., ModelType.MEMORY_MODEL, run_metrics) —— 单独记。

### 场景六：同步/异步边界用类型检查

AsyncBaseDb 与同步方法不相容 —— ValueError。

### 场景七：runs 列表里的 Agent 与 Team

Union[RunOutput, TeamRunOutput] —— 两种输出共用一个列表。

### 场景八：会话对象 297 行

AgentSession 的体量不大 —— 字段与两个方法。

### 场景九：记忆管理器 1595 行

MemoryManager 承担工具、搜索与循环 —— 比会话对象重得多。

### 场景十：run 是会话的单元

一条条 run 构成历史 —— 每条都可定位、移除、续跑。

### 场景十一：增量与粘性

run 可以被 upsert 替换 —— 但 queue_attempt 不能丢。

## 数据结构长什么样

### AgentSession 的字段

session_id、agent_id、team_id、user_id、workflow_id、session_data、agent_data、runs、summary、created_at / updated_at。

### runs 的类型

List[Union[RunOutput, TeamRunOutput]] —— Agent 与 Team 的运行输出都在同一列表里。

### MemoryManager 的工具集

_get_db_tools 生成 add / update / delete / clear 四种工具 —— 由 determine_tools_for_model 决定开放哪些。

### MemorySearchResponse

pydantic 模型，只含 memory_ids —— 语义检索的结构化输出。

### queue_attempt 粘性字段

注释：the generation stamp lives on the stored row —— 执行器保存时不能抹掉。

### get_messages 的参数

agent_id / team_id / last_n_runs / limit / skip_roles / skip_statuses / skip_history_messages。

### 为什么 session 有 team_id 与 workflow_id

会话可能属于 Team 或 Workflow —— 两个字段都带。

### session_data 与 agent_data 的区别

会话级数据与 agent 级数据 —— 两个字典。

### summary 的作用

会话摘要 —— 与 runs 并存。

### 为什么带 created_at 与 updated_at

排序与展示 —— 时间戳。

### 为什么 MemoryManager 有 1595 行

工具、搜索、循环、指标都在里面。

### 为什么 MemorySearchResponse 只要 id

检索只要哪些记忆相关 —— 内容由调用方再取。

### 为什么用 dict 存 session_data

键值灵活 —— 用户自定义。

### 为什么 runs 是 List 而不是 map

保持顺序 —— 历史按先后。

### 为什么 get_messages 有 skip_history_messages

历史消息可以不进上下文 —— 省 token。

### 为什么有 HISTORY_SKIP_STATUSES

某些状态的消息跳过 —— 默认集。

### 为什么 agent_data 单独一个字段

agent 级别的数据与会话分开 —— 两个作用域。

### 为什么 MemoryManager 持 model

deepcopy 它做记忆调用 —— 不污染主模型。

### 为什么用 dataclass 建会话

字段多 —— dataclass 最省。

### 为什么 summary 要与 runs 一起

摘要是历史的一种表示 —— 放同一对象。

### 为什么 created_at 单独一个字段

要回答什么时候开始 —— 时间。

### 为什么有 workflow_id

会话可能由 Workflow 驱动 —— 记录来源。

### 为什么 team_id 可为空

普通 Agent 会话没有 team —— 可为空。

### 为什么 agent_data 与 session_data 是两本账

一个跟 agent、一个跟会话 —— 作用域不同。

### 结构小结

会话一侧：session_id + runs + summary；记忆一侧：工具集 + 现有记忆 + 检索模型 —— 两半分。

### 为什么 run 的 status 被反复改

执行过程要反映 —— 后台 continue 与 HITL 都会写。

### 为什么 summary 可以没有

不是每个会话都生成摘要 —— 可选。

### 为什么 get_messages 要 skip_roles

某些角色不进上下文 —— 参数控制。

### 为什么 get_messages 有 last_n_runs

只取最近几条 —— 上下文有限。

### 为什么结构上要分两个文件

会话与记忆 - 各自独立演化。

### 为什么 memory 用工具列表而不是函数

工具能交给模型调用 —— 统一接口。

### 为什么 MemoryManager 持有 model 的副本

避免污染主模型 —— deepcopy。


### 为什么 MemoryManager 需要 db

增删改都落到数据库 —— memory 工具背后是 db 操作。

### 为什么有记忆缓存

模型每轮要看现有记忆 —— 缓存减少读库次数。

### 为什么检索与抽取分开

一个读、一个写 —— 两条不同的工具面。


### 为什么记忆要按用户隔离

不同用户的记忆不能混 —— 按 user_id 分开存。


### 为什么记忆带 id

每条记忆有唯一 id —— 模型按 id 增删改。

## 一次操作里数据怎么变

### 一次 upsert_run

遍历 self.runs 找 run_id —— 命中替换、否则追加；替换时保留 queue_attempt。

### 一次 get_run

返回深拷贝 —— 调用方随后改 status / answers 不影响别人。

### 一次 get_messages

默认跳过 HISTORY_SKIP_STATUSES，并过滤 parent_run_id is not None 的 run —— 成员内部消息不进父会话。

### 一次 create_or_update_memories

deepcopy(模型) → response(messages, tools) → 有 tool_calls 就置 memories_updated = True。

### 一次 update_memory_task

从 db 读现有记忆 → 转成 [{"memory_id","memory"}] → 模型改完 → 再 read_from_db 刷新。

### 一次 构造工具

_get_db_tools 生成四个工具 —— 增删改清。

### 一次 决定开放哪些

determine_tools_for_model —— 不是每次都全开。

### 一次 记忆模型调用

model_copy.response(messages, tools) —— 与主模型分开。

### 一次 有工具调用就标记

memories_updated = True —— 告诉调用方发生过修改。

### 一次 读现有记忆

从 db 读出 [memory_id, memory] —— 交给模型。

### 一次 回读刷新

read_from_db 再读一遍 —— 闭环。

### 一次 替换命中的 run

同 run_id 的旧输出被替换 —— 不累加。

### 一次 追加新 run

没命中就 append —— 历史增长。

### 一次 后台 continue 写 status

在深拷贝上改 —— 原对象不动。

### 一次 HITL 写 answers

同样在副本上写 —— 之后才落盘。

### 一次 跳过成员消息

parent_run_id 非空 —— 过滤掉。

### 一次 search_user_memories

模型输出 memory_ids —— 结构化检索。

### 一次 新 run 的到来

upsert_run 决定替换还是追加 —— 幂等。

### 一次 读副本上的修改

get_run 返回副本，调用方改副本 —— 原对象保持。

### 一次 组合输出

create_or_update_memories 组 system message + 现有记忆 + 对话。

### 一次 工具调用的记账

accumulate_tool_loop_metrics 在调用后累计。

### 一次 检索的输出

memory_ids 列表 —— 结构化。

### 一次 记忆任务的往返

update_memory_task 读完改完再读 —— 闭环。

### 一次 历史被读取但不变

get_messages 返回副本 —— 读不改变 session。

### 一次 记忆抽取的输入

现有记忆 + 对话 —— 两份都进 system message。

### 一次 工具返回内容

add 返回新建的 memory —— 模型继续。

### 一次 检索结果的回取

拿到 memory_ids 后再查记忆 —— 两次操作。

### 一次 记忆不更新

没有 tool_calls 就跳过 —— memories_updated 为假。

### 一次 记忆清单的结构

[{"memory_id", "memory"}] —— 模型按这个改。

### 一次 没有记忆

空清单 —— 第一次运行就可能。

### 一次 会话的 updated_at

每次 run 后更新 —— 时间戳。

### 一次 过滤后的消息列表

get_messages 返回经过过滤的 —— 供上下文用。

## 边界与常见误解

- 不是读完就能直接用：get_run 返回深拷贝，彼此隔离。
- 不是队列字段可覆盖：queue_attempt 是粘性的，执行器保存时不能擦。
- 不是异步库可同步调：update_memory_task 对 AsyncBaseDb 直接抛 ValueError。
- 不是团队成员消息进父上下文：parent_run_id 非空的 run 被过滤掉。

- 不是会话就是记忆：session 是快照，memory 是长期事实。
- 不是 run 可按 id 随意覆盖：替换要保留粘性字段。
- 不是所有消息都进上下文：skip_statuses 与 parent_run_id 过滤。
- 不是检索返回文本：返回结构化 memory_ids。

- 不是 get_messages 全部返回：默认跳过历史与团队成员消息。
- 不是记忆都从对话直接存：模型用工具决定。
- 不是 session 与 memory 同一存储：各自的生命周期。

- 不是 queue_attempt 是普通字段：它是粘性字段。

- 不是 memory 与 session 同权限：记忆工具只在该模型开放。
- 不是每个 run 都能被替换：只有 run_id 相同才替换。
- 不是异步 DB 也能 update_memory_task：会抛 ValueError。

- 不是 history 总是进上下文：skip_history_messages 可控制。

- 不是每次运行都产生记忆：只有模型决定调用工具。
- 不是会话读完就回写：读只是读。

- 不是每次检索都命中：memory_ids 可能为空。
- 不是记忆修改立刻可见：要 read_from_db 回读。

- 不是所有角色都进历史：skip_roles 可选。
