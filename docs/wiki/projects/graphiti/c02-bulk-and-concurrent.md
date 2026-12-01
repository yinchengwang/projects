---
project: graphiti
feature: bulk-and-concurrent
title: 批量写入与并发摄入调度
page_type: feature
schema_version: 1
refs:
  - path: graphiti_core/utils/bulk_utils.py
    symbols: [RawEpisode, add_nodes_and_edges_bulk, dedupe_nodes_bulk, dedupe_edges_bulk, compress_uuid_map, resolve_edge_pointers]
  - path: graphiti_core/ingestion/scheduler.py
    symbols: [ConcurrentIngestor, _GroupState]
  - path: graphiti_core/ingestion/change_set.py
    symbols: [ChangeSet, ResolutionTrace, PatchNode, AddEpisodesToEdge, EndEdge]
  - path: graphiti_core/ingestion/state_store.py
    symbols: [IngestionStateStore, Admission, is_released, is_stale_heartbeat]
  - path: graphiti_core/ingestion/config.py
    symbols: [ConcurrentIngestionConfig]
---
## 一句话职责

把多 episode 的写入合并成一次批量事务，并在并发摄入时用租约、序号与压缩过的 `ChangeSet` 保证「分析并行、提交按序」，避免并发写互相踩踏。

## 机制是什么

**Graphiti 有两条写入路径：串行路径的 `add_nodes_and_edges_bulk` 与并发路径的 `ConcurrentIngestor`。** 前者把 episode、episodic edge、entity node、entity edge 四类记录放进同一个 session 的 `execute_write`，并提供可选 `write_timeout`。后者把一次 `add_episode` 拆成 Admit / Analyze / Commit / Enrich 四阶段，用 `IngestionStateStore` 协调。

**批量写入的「一次 session」是硬约束。** `add_nodes_and_edges_bulk` 的 docstring 是「Write the records in one session」；它构造 `session = driver.session()`，`await session.execute_write(add_nodes_and_edges_bulk_tx, ...)`，在 `finally` 里关闭。`write_timeout` 走 `execute_write_with_timeout`：Neo4j 用 `unit_of_work(timeout=timeout)` 把超时交给服务端；其他 provider 用 `asyncio.wait_for` 客户端取消，docstring 明确警告「The database can then complete a write that it already started」——**取消客户端不等于回滚服务端**。

**`dedupe_nodes_bulk` 是两遍策略**（docstring 原文）：第一遍对每条 episode 并行跑 `resolve_extracted_nodes`，让每个批次项「just like the non-batch flow」对活图解析；第二遍对解析后节点的并集重跑确定性相似度启发式，抓出「only co-occur inside this batch」的重复。代码注释诚实承认第二遍是 O(n²)：「this loop is O(n^2) in the number of nodes inside the batch because we rebuild the MinHash index for the accumulated canonical pool each time」。

**`compress_uuid_map` 把别名链压成规范 UUID**。`UnionFind` 的 `union(a, b)` 让字典序较小的根胜出（「attach the lexicographically larger root under the smaller」），`compress_uuid_map` 返回每个 UUID → 字典序最小根。`resolve_edge_pointers` 用这个 map 改写边端点，并**丢弃因解析而塌缩成自环的边**——docstring 特别说明原本就是自环的边保留，只有「two endpoints were distinct before remapping and resolve to the same node」才丢。

**`ChangeSet` 是并发提交的核心数据结构**（`change_set.py`，326 行）：docstring 说「A change set contains no copy of a stored node or of a stored edge. A reference to a stored record is its UUID」。它带 `seq` / `snapshot_seq` / `analysis_started_at`，以及 `create_nodes` / `create_edges` / `operations`（`PatchNode`、`EndEdge`、`AddEpisodesToEdge`、`SetEdgeAttributes` 的判别联合）、`uuid_map`、`saga_links`。`to_bytes()` 用 zlib 压缩 `model_dump_json()`——**change set 以字节形式存进 state store，便于原子持久化**。

## 怎么实现的

**`ConcurrentIngestor` 用四层机制保证顺序**：`_GroupState` 每图一个 `asyncio.Semaphore(window)` + `admit_lock` + `changed` Event；`_GroupState.notify()` 用「set 后换一个新 Event」唤醒所有等待者；`_run_unit` 在 `lease.heartbeat()` 后依次跑 analyze → commit → enrich；`_heartbeat` 按 `lease_seconds / 3` 定时续租，捕获 `UnitExpiredError` / `StaleCommitError` 就停。

**state store 的状态机很细**。`Admission` 带 `seq` / `existing` / `previous_seq`；`is_released(status, deadline, now)` 判定失败态或超时的单元是否释放 `unit_id`；`is_stale_heartbeat(status, unit_fence, fence)` 用 fence 值拒绝过期心跳——fence 不同就说明「另一个 attempt 已经拿到这一轮」。这些 helper 是纯函数，便于单测。`IngestionStateStore` 的 docstring 强调「Each method is atomic. A store for more than one host must compare deadlines with the clock of the store」。

**批量写入的实际记录构造**：`_entity_node_record` 在 `name_embedding` 为空时调 `generate_name_embedding`，labels 用 `list(set(node.labels + ['Entity']))` 去重；`_entity_edge_record` 类似地为 fact 生成 embedding；用户的 `attributes` 用「不覆盖已有键」的方式并入 `entity_data`。`dedupe_edges_bulk` 与 `dedupe_nodes_bulk` 对称，输出边的 uuid_map。

**`execute_write_with_timeout` 的三分支**：Neo4j 用 `unit_of_work(timeout=timeout)`；若 session 有 `query_timeout_ms` 属性就设 `max(1, int(timeout*1000))`；最后统一 `await asyncio.wait_for(..., timeout)`。注释特意区分「服务端超时」与「客户端取消」，避免调用方误判数据状态。

## 关键取舍

**源码事实：** `graphiti_core/utils/bulk_utils.py`（831 行）`add_nodes_and_edges_bulk` 的 docstring「Write the records in one session」；`execute_write_with_timeout` 的 docstring「On each provider other than Neo4j, the call is also cancelled at the limit. The database can then complete a write that it already started」；`dedupe_nodes_bulk` 的注释承认第二遍「O(n^2) in the number of nodes inside the batch」；`resolve_edge_pointers` 只丢「endpoints were distinct before remapping and resolve to the same node」的边。`graphiti_core/ingestion/change_set.py`（326 行）`ChangeSet` docstring「contains no copy of a stored node or of a stored edge」「to_bytes → zlib.compress(model_dump_json())」。`graphiti_core/ingestion/state_store.py`（485 行）`is_stale_heartbeat` 用 fence 判定过期心跳。

**架构推论：** 「一次 session 写四类记录」把跨类型一致性交给图数据库的事务，而不是应用代码。

**架构推论：** 「客户端超时不等于服务端回滚」是必须写进注释的坑，否则调用方会误以为超时后数据没写。

**架构推论：** 「两遍去重」用 O(n²) 换取批内重复的发现——`CHUNK_SIZE = 10` 让这个代价可控，属于用固定批大小换正确性。

**架构推论：** 「change set 只存 UUID 引用」让提交可以重放而不受节点内容漂移影响，代价是 apply 时要重新读记录校验 `base_attributes`。

**而有一处主核明显更强：原子ity 与超时语义。** PG 的 `SET LOCAL statement_timeout` 在服务端中止语句并回滚事务，`VACUUM FULL` / `COPY` 都有明确的事务语义；Graphiti 的非 Neo4j 后端只能客户端 `asyncio.wait_for`，服务端可能继续写完——**这是「以为取消其实没取消」的经典陷阱**。

对 agent 工程最直接的价值有五条。其一，**写入要尽量批量并放在同一 session**。其二，**超时要区分客户端取消与服务端中止**。其三，**批内去重要两遍：先对历史再对批内**。其四，**节点合并后的边要改写并丢弃塌缩自环**。其五，**并发提交要租约 + fence + 按序提交**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `graphiti_core/utils/bulk_utils.py` | `RawEpisode` | 批量输入模型 |
| `graphiti_core/utils/bulk_utils.py` | `add_nodes_and_edges_bulk` | 单 session 批量写入 |
| `graphiti_core/utils/bulk_utils.py` | `dedupe_nodes_bulk` | 两遍批内去重 |
| `graphiti_core/utils/bulk_utils.py` | `dedupe_edges_bulk` | 批量边去重 |
| `graphiti_core/utils/bulk_utils.py` | `compress_uuid_map` / `resolve_edge_pointers` | UUID 压缩与边改写 |
| `graphiti_core/ingestion/scheduler.py` | `ConcurrentIngestor` | 并发摄入调度器 |
| `graphiti_core/ingestion/scheduler.py` | `_GroupState` | 每图窗口/锁/事件 |
| `graphiti_core/ingestion/change_set.py` | `ChangeSet` | 压缩变更集 |
| `graphiti_core/ingestion/change_set.py` | `ResolutionTrace` | 解析追踪 |
| `graphiti_core/ingestion/change_set.py` | `PatchNode` / `AddEpisodesToEdge` / `EndEdge` | 存储记录操作 |
| `graphiti_core/ingestion/state_store.py` | `IngestionStateStore` | 状态存储抽象 |
| `graphiti_core/ingestion/state_store.py` | `Admission` / `is_released` / `is_stale_heartbeat` | 租约与过期判定 |
| `graphiti_core/ingestion/config.py` | `ConcurrentIngestionConfig` | 并发参数 |

## 参考

- [Graphiti 源码仓库](https://github.com/getzep/graphiti)
- [Graphiti 源码：graphiti_core/utils/bulk_utils.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/utils/bulk_utils.py)
- [Graphiti 源码：graphiti_core/ingestion/scheduler.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/ingestion/scheduler.py)
- [PostgreSQL 事务隔离文档](https://www.postgresql.org/docs/current/transaction-iso.html)

## 与主核 / AI 的关系

Graphiti 的批量写入与并发调度是在应用层重新发明了一部分事务机制；主核把这些做进了存储引擎，语义更强、可观测性更好。

**`add_nodes_and_edges_bulk` 的「one session」对应主核的 `COPY` + 事务。** PG 的 `COPY` 在一个事务里原子导入，失败可回滚；Graphiti 依赖图驱动的 `session.execute_write`，但超时路径上 Neo4j 与其他 provider 语义不一致。

**`execute_write_with_timeout` 对应 PG 的 `statement_timeout` / `SET LOCAL`。** PG 在服务端中止语句并回滚事务，Graphiti 在非 Neo4j 后端只 `asyncio.wait_for` 客户端取消——**docstring 明说数据库可能已经完成写入**，这是语义差距而非实现细节。

**`ChangeSet` + seq 对应主核的 WAL LSN 与提交序。** 两者都让「按顺序重放」成为可能；PG 有 `pg_wal` / `pg_stat_replication` 可观察复制进度，Graphiti 的 change set 只存在 state store 里，没有系统视图。

**`is_stale_heartbeat` 的 fence 对应主核的 `pg_locks` 与 `xid`。** 都是判断「谁还持有这一轮的写权」；PG 的锁等待有 `pg_stat_activity.wait_event_type` 可查，Graphiti 的 fence 比较是纯函数，没有等待成因的可观测面。

**`compress_uuid_map` 的并查集对应主核的 `ON UPDATE CASCADE`。** 都是把别名收敛到规范值；PG 在外键层原子完成，Graphiti 在应用层事后压缩，边改写要人工保证不漏。

**有一处主核明显更强：超时与取消的语义一致性。** Graphiti 自己承认「数据库可以继续完成已开始的写」，而 PG 的 `statement_timeout` 是服务端行为，调用方能可靠推断结果——**对 agent 的自动重试来说，「不确定是否已提交」比「慢」危险得多**。

对 agent 工程最直接的价值有五条。其一，**批量写入要同 session**。其二，**超时语义要在文档里写清**。其三，**批内去重需要第二遍**。其四，**UUID 压缩后要改写所有引用**。其五，**并发提交要租约、fence 与按序**。
