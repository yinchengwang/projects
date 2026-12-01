---
project: agno
feature: session-memory
title: 会话状态与记忆
page_type: feature
schema_version: 1
refs:
  - path: libs/agno/agno/session/agent.py
    symbols: [AgentSession, upsert_run]
  - path: libs/agno/agno/memory/manager.py
    symbols: [MemoryManager, MemorySearchResponse]
---
## 一句话职责

`AgentSession` 以 run 为单元保存会话快照，`MemoryManager` 用 agentic 工具调用从对话里抽取用户记忆并支持语义检索。

## 机制是什么

**Agno 把「会话」与「记忆」分成两个不同生命周期的系统。** `session/agent.py`（297 行）的 `AgentSession` 是「stored in the database」的会话对象：字段含 `session_id`、`agent_id`、`team_id`、`user_id`、`workflow_id`、`session_data`、`agent_data`、`runs`（`List[Union[RunOutput, TeamRunOutput]]`）、`summary`、`created_at` / `updated_at`。**运行历史是 session 的一部分，而不是外挂日志**。

**`upsert_run` 是「按 run_id 幂等替换」。** 它遍历 `self.runs`，找到相同 `run_id` 就替换，否则 append；替换时保留 `queue_attempt` 粘性字段——注释写明「queue_attempt is sticky: the generation stamp lives on the stored row (written by the queue worker's fenced patch), and a whole-run save from execution — which never knows its attempt — must not erase it」。**这是分布式队列与执行器并发写入时的防护**。

**`get_run` 返回深拷贝。** docstring 解释：历史 run 对象在 session 多次读之间共享，而调用方会改（后台 continue 改 status、HITL 写 answers），直接返回共享对象会在没落盘前就把变更发布给其他读者——**所以每个调用者拿自己的副本**。

**`MemoryManager`（`memory/manager.py`，1595 行）是 agentic 的。** 它不是简单「读最后 N 条消息存进去」，而是把记忆操作包装成工具交给模型：`_get_db_tools` 生成 add/update/delete/clear 工具，`determine_tools_for_model` 决定本次开放哪些，`create_or_update_memories` 构造 system message + 现有记忆 + 对话消息，让模型调工具做增删改。

## 怎么实现的

**会话读取有精细的过滤。** `AgentSession.get_messages` 支持 `agent_id` / `team_id` / `last_n_runs` / `limit` / `skip_roles` / `skip_statuses` / `skip_history_messages`；默认跳过 `HISTORY_SKIP_STATUSES`，且过滤掉 `parent_run_id is not None` 的 run（注释「Skip any messages that might be part of members of teams (for session re-use)」）——**避免把团队成员的内部消息混入父会话上下文**。

**记忆抽取是「模型 + 工具循环」。** `create_or_update_memories` 用 `deepcopy(self.model)` 避免污染主模型，`model_copy.response(messages=messages_for_model, tools=_tools)` 跑工具循环；有 tool_calls 就置 `memories_updated = True`；最后 `accumulate_tool_loop_metrics(..., ModelType.MEMORY_MODEL, run_metrics)` 把记忆模型的开销单独记账。

**记忆更新走「读—改—回读」闭环。** `update_memory_task` 从 db 读现有记忆，转成 `[{"memory_id", "memory"}]` 传给 `run_memory_task`，模型改完后再次 `read_from_db` 刷新。若 db 是 `AsyncBaseDb` 而调用同步方法会直接 `ValueError`——**同步/异步边界用类型检查强制**。

**语义检索有结构化输出。** `MemorySearchResponse`（第 36 行）是 pydantic 模型，只含 `memory_ids` 字段——`search_user_memories` 让模型输出「哪些记忆 ID 最相关」，把检索决策变成结构化输出而非文本。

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
