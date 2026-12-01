---
project: graphiti
feature: driver-abstraction
title: 图驱动抽象与索引管理
page_type: feature
schema_version: 1
refs:
  - path: graphiti_core/driver/driver.py
    symbols: [GraphDriver, GraphDriverSession, GraphProvider, build_fulltext_query, with_database, build_indices_and_constraints]
  - path: graphiti_core/driver/neo4j_driver.py
    symbols: [Neo4jDriver, build_indices_and_constraints, _execute_index_query, health_check]
  - path: graphiti_core/driver/falkordb_driver.py
    symbols: [FalkorDriver, build_fulltext_query, clone, convert_datetimes_to_strings]
  - path: graphiti_core/driver/neptune_driver.py
    symbols: [NeptuneDriver, run_aoss_query, save_to_aoss]
  - path: graphiti_core/driver/search_interface/search_interface.py
    symbols: [SearchInterface, node_distance_reranker]
---
## 一句话职责

用 `GraphDriver` 抽象屏蔽 Neo4j、FalkorDB、Neptune、RELATE 四类后端的 Cypher/全文/向量方言差异，上层抽取、检索、社区代码只面向统一接口。

## 机制是什么

**Graphiti 的存储层是一个「抽象基类 + 两套可选下推接口 + 四种实现」。** `GraphDriver`（`driver.py`，221 行）继承 `QueryExecutor`，声明 `execute_query` / `session` / `close` / `delete_all_indexes` / `build_indices_and_constraints` / `build_fulltext_query` 等抽象方法，并提供 `with_database()` 的浅拷贝切库与 `transaction()` 的默认 no-op 包装。

**`GraphProvider` 枚举四个后端**：`NEO4J`、`FALKORDB`、`NEPTUNE`、`RELATE`。每个 provider 的驱动初始化时实例化一整套 operations 对象（`Neo4jEntityNodeOperations`、`FalkorDB...` 等），共 11 类：entity/episode/community/saga node、entity/episodic/community edge、has_episode/next_episode edge、search、graph maintenance。这 11 个属性在基类里返回 `None`，具体驱动覆盖后才可用——**「能力探测」用 None 表达，不用特性开关**。

**两套可选下推接口是分层的关键。** `SearchInterface`（`driver/search_interface/search_interface.py`，352 行）允许后端自定义 `edge_fulltext_search` / `node_bfs_search` / `node_distance_reranker` 等；`GraphOperationsInterface`（941 行）允许下推 `node_save_bulk`、`retrieve_episodes`、`get_community_clusters`、`determine_entity_community` 等。上层调用统一用「先试接口，捕获 `NotImplementedError` 后回退到默认 Cypher」的模式，例如 `EntityEdge.save` 与 `node_distance_reranker`。

**索引管理是方言差异最集中的地方。** `graph_queries.py`（138 行）的 `get_range_indices(provider)`：Neo4j 生成 27 条 `CREATE INDEX ... IF NOT EXISTS`，FalkorDB 用 9 条多列 `CREATE INDEX FOR (n:Entity) ON (n.uuid, n.group_id, n.name, n.created_at)`；`get_fulltext_indices` 两边分别是 `db.index.fulltext.queryNodes` 风格与 `db.idx.fulltext.queryNodes` 风格，FalkorDB 还带 STOPWORDS 选项。`get_vector_cosine_func_query` 更是明显：FalkorDB 用 `(2 - vec.cosineDistance(...))/2`，Neo4j 用 `vector.similarity.cosine(...)`。

## 怎么实现的

**`with_database` 的浅拷贝很克制**：`cloned = copy.copy(self); cloned._database = database; return cloned`——注释明确「Reuses the same connection」。但 FalkorDB 覆盖了 `clone()`：目标与当前库相同就返回 self，目标是 `default_group_id` 就新建默认连接，否则 `FalkorDriver(falkor_db=self.client, database=database)`。

**`transaction()` 的默认实现**（`driver.py` 第 147 行）：用 `session()` + `_SessionTransaction` 包装，docstring 说明「Drivers with real transaction support (e.g., Neo4j) commit on clean exit and roll back on exception. Drivers without native transactions return a thin wrapper where queries execute immediately」——**事务语义按后端能力分级，接口统一**。Neo4jDriver 覆盖了它，用 `_Neo4jTransaction` 包装 `AsyncTransaction`。

**`build_indices_and_constraints` 的并发创建要处理竞态。** Neo4jDriver 的 `_execute_index_query` 专门捕获 `ClientError`，若含 `EquivalentSchemaRuleAlreadyExists` 就忽略——docstring 解释「Neo4j can raise EquivalentSchemaRuleAlreadyExists when concurrent CREATE INDEX IF NOT EXISTS queries race, even though the index exists. This is safe to ignore」。随后 `await semaphore_gather(*[self._execute_index_query(q) for q in index_queries])` 并行建索引。

**FalkorDB 的顺序约束写进了注释**：`index_queries = range_indices + fulltext_indices`，注释「Keep range indexes first; FalkorDB 6.x range lookups fail if fulltext indexes cover a property first」——**这是踩过坑后固化的方言知识**。它的 `delete_all_indexes` 还会解析 `record['types']`，按 RANGE/FULLTEXT 与 NODE/RELATIONSHIP 分别生成 `DROP INDEX` / `DROP FULLTEXT INDEX` 语句。

**Neptune 的 AOSS 旁路最特别**：`run_aoss_query(name, query_text, limit)` 与 `save_to_aoss(name, data)` 直接走 Amazon OpenSearch Serverless，注释说明 Neptune 用 AOSS 做全文/向量索引；`execute_query` 还带 `_sanitize_parameters` 处理参数形态差异。

**`build_fulltext_query` 在基类抛 `NotImplementedError`**，只有需要自定义全文语法的 provider 实现。FalkorDriver 的 `build_fulltext_query` 委托 `build_falkor_fulltext_query(query, group_ids, max_query_length)`（`driver/falkordb/fulltext.py`），`sanitize_falkor_fulltext_query` 处理特殊字符；全文查询入口 `fulltext_query` 则对 FalkorDB 走这条路径，对 Neo4j 用 `lucene_sanitize` + group 括号化。

## 关键取舍

**源码事实：** `graphiti_core/driver/driver.py`（221 行）`class GraphProvider` 含 `NEO4J / FALKORDB / NEPTUNE / RELATE`；`with_database` 的 docstring「Reuses the same connection (e.g. FalkorDB, Neo4j)」；`transaction()` 的 docstring「Drivers without native transactions return a thin wrapper where queries execute immediately」。`graphiti_core/driver/neo4j_driver.py`（244 行）`_execute_index_query` 捕获 `EquivalentSchemaRuleAlreadyExists` 并注释「concurrent CREATE INDEX IF NOT EXISTS queries race」。`graphiti_core/driver/falkordb_driver.py`（386 行）`build_indices_and_constraints` 的注释「Keep range indexes first; FalkorDB 6.x range lookups fail if fulltext indexes cover a property first」。`graphiti_core/driver/neptune_driver.py` 有 `run_aoss_query` 与 `save_to_aoss`。`graphiti_core/driver/search_interface/search_interface.py`（352 行）定义 `SearchInterface`。

**架构推论：** 「11 个 operations 属性 + 两套下推接口」让新后端可以按需实现，不必一次性覆盖所有能力，代价是驱动代码量大（四套目录、每套 11 个 ops 文件）。

**架构推论：** 「捕获 NotImplementedError 回退」把能力检测变成运行时行为，新增 provider 不必改上层调用点，但错误只在运行时暴露。

**架构推论：** 「索引创建容忍竞态」说明并发 DDL 在真实部署中会发生；把已知竞态固化为忽略逻辑比加锁更轻。

**架构推论：** 「方言知识写在注释里」是抽象层的现实：接口能统一形状，统一不了语义（FalkorDB 的 range/fulltext 顺序坑）。

**而有一处主核明显更强：查询计划与索引可观测性。** PG 有 `EXPLAIN ANALYZE`、`pg_index.indisvalid`、`pg_stat_user_indexes.idx_scan` 能回答「索引建了没、有没有被用、扫了多少行」；Graphiti 只有 DDL 创建与 `health_check`，没有索引使用统计。

对 agent 工程最直接的价值有五条。其一，**存储抽象要允许部分实现，用能力探测而非开关**。其二，**方言坑要写进注释并固化在驱动里**。其三，**事务语义要按后端能力分级**。其四，**并发 DDL 要容忍已知竞态**。其五，**切库要用请求级副本，别改共享 driver**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `graphiti_core/driver/driver.py` | `GraphDriver` | 统一驱动基类 |
| `graphiti_core/driver/driver.py` | `GraphDriverSession` | 会话抽象 |
| `graphiti_core/driver/driver.py` | `GraphProvider` | 后端枚举 |
| `graphiti_core/driver/driver.py` | `build_fulltext_query` / `with_database` | 方言与切库 |
| `graphiti_core/driver/driver.py` | `build_indices_and_constraints` | 索引 DDL 抽象 |
| `graphiti_core/driver/neo4j_driver.py` | `Neo4jDriver` | Neo4j 实现 |
| `graphiti_core/driver/neo4j_driver.py` | `_execute_index_query` / `health_check` | 竞态容忍与探活 |
| `graphiti_core/driver/falkordb_driver.py` | `FalkorDriver` | FalkorDB 实现 |
| `graphiti_core/driver/falkordb_driver.py` | `build_fulltext_query` / `clone` / `convert_datetimes_to_strings` | 方言与切库 |
| `graphiti_core/driver/neptune_driver.py` | `NeptuneDriver` | Neptune 实现 |
| `graphiti_core/driver/neptune_driver.py` | `run_aoss_query` / `save_to_aoss` | AOSS 旁路 |
| `graphiti_core/driver/search_interface/search_interface.py` | `SearchInterface` / `node_distance_reranker` | 可选检索下推 |

## 参考

- [Graphiti 源码仓库](https://github.com/getzep/graphiti)
- [Graphiti 源码：graphiti_core/driver/driver.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/driver/driver.py)
- [Graphiti 源码：graphiti_core/driver/neo4j_driver.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/driver/neo4j_driver.py)
- [Neo4j Cypher 手册](https://neo4j.com/docs/cypher-manual/current/)

## 与主核 / AI 的关系

Graphiti 的驱动抽象与主核的「catalog + index + 模态」分层都在把后端细节挡在业务代码之外，但主核把接口做在存储引擎内部，Graphiti 做在应用层客户端里。

**`GraphDriver` 对应主核的 SPI（存储过程接口）与 catalog 层。** 都提供统一的 save/load/query 入口；PG 有 `pg_proc` / `information_schema` 可枚举所有可用函数，Graphiti 的 11 个 operations 属性是 Python property，没有系统目录可查。

**`with_database` / `clone` 对应 PG 的 database/schema 切换与 `search_path`。** 都是「同一连接切命名空间」；PG 的 `pg_settings.source` 能查到 `search_path` 来自哪里，Graphiti 只保留 `_database` 字段，没有来源记录。

**`build_indices_and_constraints` 对应主核 index 层的 DDL 与 `pg_index`。** PG 能用 `pg_index.indisvalid`、`pg_stat_user_indexes.idx_scan` 查索引状态与使用次数；Graphiti 建完索引就没有可观测面，只有 `health_check` 跑一条 `MATCH (n) RETURN 1 LIMIT 1`。

**`transaction()` 的分级实现对应主核的 WAL 与 `pg_locks`。** 主核的事务日志、锁等待、提交序都有系统视图；Graphiti 的 `_SessionTransaction` 在没有原生事务的后端上只是「立即执行」的薄包装，调用方拿不到等待信息。

**`_execute_index_query` 容忍竞态对应主核 DDL 的锁机制。** PG 的 `CREATE INDEX CONCURRENTLY` 有明确的锁级别与失败状态（`pg_index.indisvalid=false`）；Graphiti 把 `EquivalentSchemaRuleAlreadyExists` 直接当成功，虽然实用，但掩盖了真实冲突。

**有一处主核明显更强：接口可观测性。** PG 的 `EXPLAIN ANALYZE` 能展示优化器选了哪个索引、为什么；Graphiti 的 Cypher 生成散落在 `search_utils.py` 的字符串拼接里，没有计划解释入口。

对 agent 工程最直接的价值有五条。其一，**抽象层要允许后端部分实现**。其二，**方言坑要写进注释而非口头传承**。其三，**切库要用浅拷贝而非改共享状态**。其四，**并发 DDL 要容忍已知竞态**。其五，**索引与查询计划的可观测性是上线后的硬需求**。
