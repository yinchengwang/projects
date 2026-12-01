---
project: qanything
feature: insert-worker
title: 异步入库状态机与任务分片
page_type: feature
schema_version: 1
refs:
  - path: qanything_kernel/dependent_server/insert_files_serve/insert_files_server.py
    symbols: [process_data, check_and_process, setup_workers]
  - path: qanything_kernel/core/retriever/docstrore.py
    symbols: [MysqlStore, mset, mget]
---
## 一句话职责

用 MySQL `File.status` 的 gray/yellow/green/red 状态机驱动文件异步入库，按 worker 编号对任务 id 取模分片领取，并把父文档写进作为 docstore 的 MySQL 表。

## 机制是什么

上传与入库被刻意解耦：API 层收到文件后只写一条 `status='gray'` 的 File 记录，**真正的解析/向量化由独立的 `insert_files_server` 进程异步完成**。这是一个典型的「任务表 + 后台 worker」模式。

状态机四态：
- **gray**：待处理，由 worker 领取；
- **yellow**：已领取，处理中（防止两个 worker 重复领）；
- **green**：处理成功（源码 `status = 'green'` 初始，成功保持）；
- **red**：失败（解析超时、内容过大/为空、Milvus 超时/异常）。

**分片策略很特别**：每个 worker 从 `SANIC_WORKER_NAME` 里解析出 `worker_id`，再用当前时间的分钟数算出 `dynamic_worker_id = (worker_id + minutes) % INSERT_WORKERS`。查询用 `WHERE status = 'gray' AND MOD(id, %s) = %s AND deleted = 0 ORDER BY timestamp ASC LIMIT 1`——**按 id 取模静态分片，但分片归属随时间轮转**。后者让某个 worker 挂掉时，任务在下一分钟会被别的 worker 接走，是一种朴素的故障转移。

**`MysqlStore` 是 LangChain `InMemoryStore` 的持久化替身**：把父文档以 JSON 形式写进 MySQL `Documents` 表（`mset`），回查时重建 `Document`（`mget`），并顺带把 JSON 写到本地文件做缓存。

## 怎么实现的

**`setup_workers` 的启动配置：** `before_server_start` 监听器里 `aiomysql.create_pool(..., minsize=1, maxsize=16, autocommit=False, init_command='SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED')`——**显式把隔离级别设为 READ COMMITTED**，然后 `app.add_task(check_and_process(app.ctx.pool))` 启动后台循环。`WorkerManager.THRESHOLD = 6000` 是 Sanic 的 worker 管理阈值。

**领取任务的原子性：** `SELECT ... WHERE status='gray' AND MOD(id, %s) = %s ... LIMIT 1`，拿到后 `UPDATE File SET status='yellow' WHERE id=%s` 并 `conn.commit()`——**用状态变更做乐观锁**，两条语句在同一连接里，但中间没有 `SELECT ... FOR UPDATE`，理论上存在竞态（不过取模分片让不同 worker 一般不碰同一 id）。

**`process_data` 的两段超时保护：** `asyncio.wait_for(asyncio.to_thread(local_file.split_file_to_docs), timeout=300)` 解析超时，`asyncio.wait_for(retriever.insert_documents(...), timeout=300)` 向量化超时。解析后检查 `content_length > MAX_CHARS` 或 `== 0` 都置 red；向量化超时则 `milvus_kb.delete_expr(f'file_id == "{local_file.file_id}"')` **回滚已写入的向量**——这是重要的补偿逻辑。

**进度更新是随机百分比：** `mysql_client.update_file_msg(file_id, f'Processing:{random.randint(1, 5)}%')`、`randint(5,75)`、`randint(75,100)`——**假进度**，纯粹为了让前端有反馈。

**异常兜底把 yellow 改回 red：** 外层 except 里 `UPDATE File SET status='red' WHERE id=%s AND status='yellow'`，避免任务卡在 yellow 永远不被重拾。

**`MysqlStore.mget` 的本地缓存细节：** 从 MySQL 取到 doc_json 后读 metadata 里的 user_id/file_id/kb_id，`validate_filename(file_name)`、`safe_join` 重建本地路径 `file_name.rsplit('.', 1)[0] + '_' + doc_idx + '.json'`；若文件不存在就写一份 JSON 到本地。FAQ 文档会把 page_content 换成 `question：answer` 形式。

## 关键取舍

**源码事实：** `qanything_kernel/dependent_server/insert_files_serve/insert_files_server.py`（243 行）中 `check_and_process` 用 `dynamic_worker_id = (worker_id + minutes) % INSERT_WORKERS`，SQL 用 `MOD(id, %s) = %s ... ORDER BY timestamp ASC LIMIT 1`；`process_data` 两段 `asyncio.wait_for(..., timeout=300)`；向量化超时后 `milvus_kb.delete_expr(...)` 回滚；进度用 `random.randint(5, 75)`；`setup_workers` 用 `init_command='SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED'`。`MysqlStore.mget`（docstrore.py 85 行）在 `validate_filename` 后用 `safe_join` 写本地 JSON 缓存。

**架构推论：** 状态机 + 轮询是简单可靠的任务队列，但没有优先级、没有重试次数上限，red 任务不会被自动重跑。

**架构推论：** 按分钟轮转 worker_id 提供了朴素故障转移，但也会让正在处理的 worker 与轮转后的 worker 短暂共享分片视角——领取时的 yellow 更新是唯一防线。

**架构推论：** 随机百分比进度是「用户体验补丁」，与真实处理阶段脱节，无法据此估算剩余时间。

**架构推论：** 超时后的 Milvus 删除是正确补偿，但如果删除本身失败，会留下孤儿向量——没有二次校验。

**而有一处主核明显更强：「事务状态要由系统保证而非手工 UPDATE」。** PG 的 `SELECT ... FOR UPDATE SKIP LOCKED` 是任务领取的标准答案——原子、无竞态、无需中间状态；QAnything 的 gray→yellow 手工更新依赖取模分片避免冲突，**是「用架构规避竞态」而非「用事务消除竞态」**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `qanything_kernel/dependent_server/insert_files_serve/insert_files_server.py` | `process_data` | 解析+入库两段超时保护与失败补偿 |
| `qanything_kernel/dependent_server/insert_files_serve/insert_files_server.py` | `check_and_process` | 状态机轮询 + 分片领取 |
| `qanything_kernel/dependent_server/insert_files_serve/insert_files_server.py` | `setup_workers` | 连接池与 READ COMMITTED |
| `qanything_kernel/core/retriever/docstrore.py` | `MysqlStore` | LangChain docstore 的 MySQL 实现 |
| `qanything_kernel/core/retriever/docstrore.py` | `mset` / `mget` | 父文档写入与回查 |

## 参考

- [QAnything 源码仓库](https://github.com/netease-youdao/QAnything)
- [QAnything 源码：insert_files_server.py](https://github.com/netease-youdao/QAnything/blob/master/qanything_kernel/dependent_server/insert_files_serve/insert_files_server.py)
- [PostgreSQL SELECT FOR UPDATE SKIP LOCKED 文档](https://www.postgresql.org/docs/current/sql-select.html)
- [MySQL 事务隔离级别文档](https://dev.mysql.com/doc/refman/8.0/en/innodb-transaction-isolation-levels.html)

## 与主核 / AI 的关系

异步入库状态机与主核在「**任务领取的原子性与失败恢复**」这个问题上直接对照——而 PG 的 `FOR UPDATE SKIP LOCKED` 是经典答案。

**「gray→yellow 手工更新」对应 PG 的 `SELECT ... FOR UPDATE SKIP LOCKED`。** PG 用行锁原子地领取任务并自动跳过被锁行，无需中间状态；QAnything 用取模分片 + 状态字段规避竞态，**是「用分区规避并发」而非「用锁解决并发」**，在 worker 数变化时可能重分配不一致。

**「按分钟轮转 worker_id」对应 PG 的 `pg_locks` 与死锁检测。** PG 能查询当前谁持锁、谁在等待；QAnything 的轮转是时间驱动的盲切，**没有「谁在处理哪个任务」的运行时视图**。

**「两段 wait_for 超时 + Milvus 删除回滚」对应 PG 的事务与 `pg_stat_activity`。** PG 的回滚由事务保证原子性；QAnything 的补偿是手工的，`delete_expr` 失败会留孤儿向量，且没有事务边界把「MySQL 状态」与「Milvus 向量」绑在一起。

**「READ COMMITTED 显式设置」对应 PG 的 `default_transaction_isolation` 与 `pg_settings.source`。** 两者都显式选择隔离级别，但 PG 的设置在系统视图里可查，QAnything 硬编码在 `init_command` 里。

**而有一处主核明显更强：「跨存储的一致性要由事务或可查询状态保证」。** PG 的 MVCC 让读看到一致快照，`pg_locks` 能追踪冲突；QAnything 的 MySQL 状态与 Milvus 向量是两个系统，**没有分布式事务，只靠手工补偿**——失败窗口里状态与向量可能不一致。

对 agent 工程最直接的价值有五条。其一，**「上传与处理解耦」**：agent 的重任务要异步队列化。其二，**「任务领取要原子」**：优先用数据库的 `FOR UPDATE SKIP LOCKED` 而非手工状态。其三，**「超时要有补偿」**：写入一半要能回滚。其四，**「进度要真实」**：随机百分比只骗得过用户一时。其五，**「跨系统状态要可核对」**：MySQL 状态与向量库内容要有对账机制。
