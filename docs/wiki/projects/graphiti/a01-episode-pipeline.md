---
project: graphiti
feature: episode-pipeline
title: Episode 增量摄入管线
page_type: feature
schema_version: 1
refs:
  - path: graphiti_core/graphiti.py
    symbols: [Graphiti, add_episode, retrieve_episodes, _process_episode_data, _resolve_request_scope, AddEpisodeResults]
  - path: graphiti_core/ingestion/phases.py
    symbols: [admit_episode, AdmittedUnit, CommitResult]
  - path: graphiti_core/nodes.py
    symbols: [EpisodicNode, EpisodeType]
---
## 一句话职责

把一条带 `reference_time` 的文本（消息、文档、JSON）增量写入图：抽取实体与事实、去重解析、落库并可选接 saga，返回这次摄入产生的全部图对象。

## 机制是什么

**Graphiti 把「知识更新」建模成一条条 episode 的追加，而不是批量重算图。** 入口是 `Graphiti.add_episode(name, episode_body, source_description, reference_time, source, group_id, ...)`：docstring 明确说「This method extracts information from the episode, creates nodes and edges, and updates the graph database accordingly」，并建议「run this method as a background process」且「each episode is added sequentially and awaited before adding the next one」。

**五个阶段串成一条流水线**：

1. **取上下文**：`retrieve_episodes(reference_time, last_n=RELEVANT_SCHEMA_LIMIT, group_ids=[group_id])` 找最近 3 条（默认 `EPISODE_WINDOW_LEN`）作为抽取上下文，也可用 `previous_episode_uuids` 显式指定；
2. **建 episode 节点**：`EpisodicNode` 带 `valid_at=reference_time`、`content=episode_body`、`source=EpisodeType.message`；
3. **抽实体与边**：`extract_nodes(...)` 得到 `extracted_nodes` 与 `node_episode_index_map`，再 `resolve_extracted_nodes` 得到 `nodes, uuid_map`，`_extract_and_resolve_edges` 返回 `resolved_edges, invalidated_edges, new_edges`；
4. **抽属性并落库**：`extract_attributes_from_nodes` 用 `new_edges` 做摘要避免重复既有事实，`_process_episode_data` 调 `add_nodes_and_edges_bulk` 一次写入 episode、episodic edge、node、entity edge；
5. **可选更新社区**：`update_communities=True` 时对每个节点跑 `update_community`。

**两个并发安全细节很关键。** 其一，`_resolve_request_scope(group_id)`：docstring 写明历史上 `add_episode` 会重赋值共享的 `self.driver`，导致不同 group_id 的并发调用中途切库（issue #1676）；现在改为返回「每次请求的 driver + clients 拷贝」，默认库则复用原对象不拷贝。其二，`_process_episode_data` 把 `clients` 显式向下传递，注释说「Callers pass a per-request bundle so concurrent calls for different group_ids target the correct database」。

## 怎么实现的

**串行路径用 `with self.tracer.start_span('add_episode')` 包住整个流程**，异常时 `span.set_status('error')` 与 `record_exception(e)` 后重抛。返回 `AddEpisodeResults(episode, episodic_edges, nodes, edges, communities, community_edges)`，并在 span 上记录 `episode.uuid`、`node.count`、`edge.invalidated_count`、`duration_ms` 等属性。

**`_process_episode_data` 的落库细节**：先 `build_episodic_edges(nodes, episode_uuids, now, node_episode_index_map)` 建立「episode → entity」的 MENTIONS 边；对每个 episode 设 `ep.entity_edges = [edge.uuid for edge in entity_edges]`；若 `store_raw_episode_content=False` 就把 `ep.content = ''`（原文不入库）；然后 `await add_nodes_and_edges_bulk(driver, episodes, episodic_edges, nodes, entity_edges, clients.embedder)`。

**saga 关联是可选的第二条时间线**：若传了 `saga`（字符串或 `SagaNode`），新 saga 的 `created_at` 取 `primary_episode.valid_at or now`——注释说明这是为了让 saga 的创建时间匹配「铸造它的 episode」而不是墙上时钟；随后创建 `NextEpisodeEdge(prev, new)` 与 `HasEpisodeEdge(saga, new)`，并更新 saga 的 `first_episode_uuid` / `last_episode_uuid`。

**并发路径走另一条支线**：`add_episode` 检查 `_concurrent_ingestion_enabled(group_id)`，若开启则拒绝 `update_communities=True`，并把调用转给 `_get_concurrent_ingestor().add_episode(...)`。这条支线先经过 `admit_episode`（`graphiti_core/ingestion/phases.py`）：它用 store 给的租约与 `seq` 把 episode 节点先写进图（`content` 可留空、`entity_edges=[]`），拿到 `AdmittedUnit` 后才进入分析/提交/富化三段。docstring 强调若 `unit_id` 已有活单元就抛 `UnitInProgressError`，「It then writes nothing, and it calls no store method that changes state」——**幂等与租约是这层的硬约束**。

**几个边界处理值得记下**：`entity_types` 先跑 `validate_entity_types` / `validate_identity_properties` / `validate_excluded_entity_types`；`identity_properties` 命中的节点会先 `extract_attributes_only_from_nodes`（`validate_shape=False`）；`previous_episode_uuids` 用 `EpisodicNode.get_by_uuids(..., require_all=True)` 强制全部存在；并发重试时 `admit_episode` 会把「自己」从 previous episodes 里剔除，注释「After a retry, the node of the unit is in the graph. It is not its own context」。

## 关键取舍

**源码事实：** `graphiti_core/graphiti.py`（2781 行）的 `class Graphiti` 在 `__init__` docstring 里用一整段解释 `max_coroutines` 是「per-`semaphore_gather` cap, not a global cap」；`add_episode` 的 docstring 明写「It's important that each episode is added sequentially and awaited before adding the next one」。`_resolve_request_scope` 的 docstring 记录了 issue #1676：并发调用曾因重赋值 `self.driver` 而「silently persist episodes under the wrong graph」。`graphiti_core/ingestion/phases.py`（1848 行）的 `admit_episode` docstring 写明拿 seq 后「writes the episode node with an empty `entity_edges` list」。`graphiti_core/nodes.py`（1223 行）`EpisodicNode` 的 `valid_at` 描述是「datetime of when the original document was created」。

**架构推论：** 「先可见后富化」是两阶段提交的应用层版本——读者能看到 episode，但要等提交后才看到它的边。

**架构推论：** 「请求作用域 driver」说明多租户安全不能靠改共享状态；拷贝成本远低于串库事故的代价。

**架构推论：** 「原文可选不入库」是隐私/成本与可审计性的折中；`store_raw_episode_content=False` 后只能靠 `source_description` 与实体摘要追溯。

**架构推论：** 「顺序 await」是 LLM 抽取非确定性的对冲：相邻 episode 的上下文必须稳定，否则实体解析会漂移。

**而有一处主核明显更强：事务边界与持久化顺序。** PG 有 WAL LSN、`COMMIT` 的原子性、`pg_stat_activity.wait_event_type` 可查等待原因；Graphiti 的「可见但无边的 episode」是一个会被读者看到的不完整状态，只能靠 change set 序号弥补。

对 agent 工程最直接的价值有五条。其一，**agent 记忆应当增量写入**。其二，**多租户要请求级作用域**。其三，**写入要分「先占位后补齐」两阶段**。其四，**相邻记忆要顺序处理以稳定上下文**。其五，**原文是否入库是隐私开关，默认要显式决策**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `graphiti_core/graphiti.py` | `Graphiti` | 摄入/检索总入口 |
| `graphiti_core/graphiti.py` | `add_episode` | 单 episode 摄入编排 |
| `graphiti_core/graphiti.py` | `_resolve_request_scope` | 请求级 driver/clients 拷贝 |
| `graphiti_core/graphiti.py` | `retrieve_episodes` | 取最近 episode 作上下文 |
| `graphiti_core/graphiti.py` | `_process_episode_data` | 落库与 saga 关联 |
| `graphiti_core/ingestion/phases.py` | `admit_episode` | 并发摄入的准入阶段 |
| `graphiti_core/ingestion/phases.py` | `AdmittedUnit` | 已准入单元 |
| `graphiti_core/ingestion/phases.py` | `CommitResult` | 提交结果 |
| `graphiti_core/nodes.py` | `EpisodicNode` | 原始 episode 节点 |
| `graphiti_core/nodes.py` | `EpisodeType` | 来源枚举 |

## 参考

- [Graphiti 源码仓库](https://github.com/getzep/graphiti)
- [Graphiti 源码：graphiti_core/graphiti.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/graphiti.py)
- [Graphiti 源码：graphiti_core/ingestion/phases.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/ingestion/phases.py)
- [Zep: A Temporal Knowledge Graph Architecture for Agent Memory](https://arxiv.org/abs/2501.13956)

## 与主核 / AI 的关系

`add_episode` 的「抽取 → 解析 → 落库 → 社区更新」与主核的「解析 → 计划 → 执行 → 提交」在结构上同构，但主核把事务边界做进了存储引擎，Graphiti 把边界放在应用编排里。

**「先写 episode 占位、后补 entity edges」对应主核的 WAL 与 MVCC。** PG 用 WAL 保证提交原子性，未提交事务的修改对别人不可见；`admit_episode` 却让 episode 节点先可见，只是 `entity_edges=[]`——**这是「读未完整」的应用层折中**，靠 `ChangeSet` 与 seq 顺序最终补齐。主核明显更强：MVCC 的可见性由事务系统保证，不靠调用方自律。

**`_resolve_request_scope` 对应 PG 的会话级 `SET LOCAL` 与 `pg_settings.source`。** PG 的 `SET LOCAL` 只影响当前事务，Graphiti 用 `self.driver.clone(database=group_id)` + `clients.model_copy(update={'driver': driver})` 得到请求级副本；两者都避免共享状态被并发改写。

**`retrieve_episodes` 的「最近 N 条」对应主核的 `pg_stat_activity` 式会话视图。** 都是「当前上下文里有什么」的查询入口，但 PG 能用 `pg_locks` / `wait_event_type` 查到锁与等待，Graphiti 只返回节点列表，无法回答「谁在等谁」。

**`tracer.start_span('add_episode')` 对应 PG 的 `EXPLAIN ANALYZE`。** 两者都记录执行路径与耗时；`EXPLAIN` 还能展示计划节点与行数估计，Graphiti 只有 span 属性（`node.count`、`edge.invalidated_count`、`duration_ms`），没有「为什么这么走」的解释。

**`store_raw_episode_content` 对应主核的 TOAST。** TOAST 决定大字段是否外挂存储，Graphiti 决定原文是否留在图里——都是「主记录 vs 大块内容」的取舍，但 PG 对 TOAST 有 `pg_column_size` 与存储策略可查，Graphiti 只有一个布尔开关。

**有一处主核明显更强：事务语义的完整性。** Graphiti 的并发摄入需要租约、心跳、fence 和 `ChangeSet` 才能在应用层逼近事务，而主核把这些下沉进引擎，业务代码不必自己实现 `is_stale_heartbeat` 这类判断。

对 agent 工程最直接的价值有五条。其一，**agent 记忆应当增量写入而非全量重算**。其二，**多租户要用请求级 driver 副本**。其三，**两阶段写入要先明确「中间态可见」是否可接受**。其四，**相邻记忆顺序处理能稳定抽取结果**。其五，**原文入库开关要在设计时就决定，而不是出事后补**。
