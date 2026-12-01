---
project: mem0
feature: history-audit
title: 历史审计与消息滚动
page_type: feature
schema_version: 1
refs:
  - path: mem0/memory/storage.py
    symbols: [SQLiteManager, add_history, batch_add_history, get_history, save_messages]
  - path: mem0/memory/main.py
    symbols: [history, _update_memory, _delete_memory]
---
## 一句话职责

用本地 SQLite 维护两张表：`history` 记录每条记忆的 ADD/UPDATE/DELETE 事件链，`messages` 只保留每个会话最近 10 条原始消息供抽取时消解指代。

## 机制是什么

**历史库与向量库分离**：向量库存当前事实，SQLite 库存变更流水与短期上下文。`MemoryConfig.history_db_path` 默认 `~/.mem0/history.db`。

**`history` 表有 10 列**（`storage.py` 102–126 行）：`id`(UUID PK) / `memory_id` / `old_memory` / `new_memory` / `event` / `created_at` / `updated_at` / `is_deleted` / `actor_id` / `role`。**每次变更都写一行，不是覆盖更新**——所以 `history(memory_id)` 能返回完整时间线。

**事件语义**：ADD（`old_memory=None`）、UPDATE（`old_memory=prev`、`new_memory=data`）、DELETE（`new_memory=None`、`is_deleted=1`）。`main.py` 的 `_create_memory` / `_update_memory` / `_delete_memory` 分别调用 `add_history`，`_add_to_vector_store` 用 `batch_add_history` 批量写 ADD 事件。

**`messages` 表有 6 列**（128–148 行）：`id` / `session_scope` / `role` / `content` / `name` / `created_at`。`save_messages` 的注释解释保留策略：

> Evict old messages beyond the most recent 10 for this scope. Wrapped in a derived table to force SQLite to materialize the ORDER BY before the outer NOT IN evaluates it.

**滚动裁剪是「每个 scope 只留 10 条」**，避免历史消息无限增长。

## 怎么实现的

**迁移逻辑很完整**（`_migrate_history_table`，20–100 行）：启动时检查 `history` 表是否存在、列集合是否等于 `expected_cols`；不等则 `ALTER TABLE history RENAME TO history_old`，建新表，只拷贝交集列，再 drop 旧表。全程 `BEGIN`/`COMMIT`，异常 `ROLLBACK`。注释说明动机是「pre-existing history table had the old group-chat columns」——**schema 演进有就地迁移路径**。

**线程安全靠 `threading.Lock`**：`SQLiteManager.__init__` 用 `sqlite3.connect(db_path, check_same_thread=False)` 跨线程共享连接，所有读写方法都 `with self._lock`。**锁粒度是整表级，不是行级**。

**`get_history` 排序有讲究**（227–255 行）：`ORDER BY created_at ASC, DATETIME(updated_at) ASC`——文本时间先按字符串排，再用 `DATETIME()` 兜底解析。

**`get_last_messages` 用双层查询**（298–324 行）：内层 `ORDER BY created_at DESC LIMIT ?` 取最新 N 条，外层 `ORDER BY created_at ASC` 重排成正序给调用方——**取最新、按正序返回**，正好符合 LLM 提示词的时序习惯。

**写入路径的失败隔离**：`_update_memory`（2052–2114 行）先 `vector_store.get` 取旧值，再 `vector_store.update`，最后 `db.add_history`；**向量库先于历史库**。若历史写失败，向量库已改但无审计记录——源码没有补偿事务。

**`delete_all` 有防重复批次机制**（1932–1949 行）：每批 `list(top_k=1000)`，用 `seen_batches` 记录排序后的 id 元组，重复就停——**防止某些向量库分页失效导致死循环**。

## 关键取舍

**源码事实：** `mem0/memory/storage.py`（348 行）11 行 `sqlite3.connect(..., check_same_thread=False)` + `threading.Lock()`；20–100 行 `_migrate_history_table` 用 `ALTER TABLE history RENAME TO history_old` + 交集列拷贝 + drop；102–126 行 history 表 10 列；257–296 行 `save_messages` 的 DELETE ... NOT IN (SELECT ... ORDER BY created_at DESC LIMIT 10) 裁剪逻辑，注释说明派生表是为了「force SQLite to materialize the ORDER BY」；298–324 行 `get_last_messages` 内层 DESC LIMIT、外层 ASC 重排。`mem0/memory/main.py` 2096–2105 行 `add_history(..., "UPDATE", ...)`；1932–1949 行 `delete_all` 用 `seen_batches` 防重复。

**架构推论：** 「向量库存当前值、SQLite 存历史事件」是事件溯源的最小实现，**审计与查询职责分离**。

**架构推论：** 「schema 迁移就地拷贝交集列」容忍旧版本升级，**比要求用户删库重建友好**。

**架构推论：** 「消息只留最近 10 条」把上下文窗口限制在短期记忆，**长期事实靠向量库**。

**架构推论：** 「整表锁 + 跨线程共享连接」简单但会成为并发瓶颈，**SQLite 在这里定位是本地审计，不是主存储**。

**而有一处主核明显更强：** 主核 WAL（`wal_group.c`、`recovery.c`）保证数据页与日志的原子提交与崩溃恢复；mem0 的向量库写入与 SQLite 历史写入**没有事务边界**，中间失败会留下「事实已改、审计缺失」的不一致窗口。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `mem0/memory/storage.py` | `SQLiteManager` | 双表本地库（11 行） |
| `mem0/memory/storage.py` | `_migrate_history_table` | 就地 schema 迁移（20 行） |
| `mem0/memory/storage.py` | `get_last_messages` | 最近 10 条滚动（298 行） |
| `mem0/memory/main.py` | `history` / `_update_memory` | 审计入口与事件写入 |

## 参考

- [Mem0 源码：mem0/memory/storage.py](https://github.com/mem0ai/mem0/blob/main/mem0/memory/storage.py)
- [SQLite 文档](https://www.sqlite.org/docs.html)
- [PostgreSQL WAL 文档](https://www.postgresql.org/docs/current/wal-intro.html)

## 与主核 / AI 的关系

历史审计与主核的 WAL/MVCC 在「变更怎么留痕」这一问题上是同一个问题的两种规模。

**其一，事件链 vs WAL。** `history` 表每次变更写一行，对应主核 WAL 的顺序日志——**事件溯源是 WAL 的应用层版本**。

**其二，就地迁移。** `_migrate_history_table` 的 rename-copy-drop 对应主核 catalog 加载校验——**schema 演进要有兼容路径**。

**其三，滚动裁剪。** `messages` 只留最近 10 条对应主核 `VACUUM` 的空间回收——**保留窗口要有上限**。

**其四，锁粒度。** `threading.Lock` 整表锁对应主核 latch_lock 的成对约束——**并发访问必须显式同步**。

**其五，事务边界差距。** 主核 WAL + recovery 保证跨页原子提交；mem0 向量写与历史写分离，中间失败无补偿——**审计与数据的一致性是最大缺口**。

**而有一处主核明显更强：** 主核 `recovery.c` 有分析/重放/回滚三阶段，崩溃后能恢复到一致点；mem0 的 SQLite 历史只能记录「发生了什么」，**不能参与跨存储恢复**——agent 记忆系统需要的正是这种原子性。

对 agent 工程的五条启示。其一，**每次变更留一行事件**：便于审计与回溯。其二，**schema 迁移要就地兼容**。其三，**短期上下文有窗口上限**。其四，**跨存储写入要有一致性方案**。其五，**审计写入失败要告警**：不能静默丢事件。
