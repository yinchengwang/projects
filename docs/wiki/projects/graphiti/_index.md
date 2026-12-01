---
project: graphiti
page_type: overview
display_name: Graphiti
repo: https://github.com/getzep/graphiti
license: Apache-2.0
language: Python
stars: 33167
stars_as_of: 2026-11-29
refs:
  - path: graphiti_core/graphiti.py
    symbols: [Graphiti, add_episode, _resolve_request_scope, search_]
  - path: graphiti_core/edges.py
    symbols: [EntityEdge, valid_at, invalid_at, expired_at]
  - path: graphiti_core/utils/maintenance/dedup_helpers.py
    symbols: [DedupCandidateIndexes, _minhash_signature, _lsh_bands]
  - path: graphiti_core/search/search.py
    symbols: [search, edge_search, node_search]
  - path: graphiti_core/search/search_utils.py
    symbols: [rrf, maximal_marginal_relevance, node_bfs_search]
---
## 一句话职责

面向 AI agent 的时序知识图谱框架：把带时间戳的 episode 增量抽成实体与事实边，维护双时间，并用混合检索把相关事实喂回 agent。

## 机制是什么

**Graphiti 的核心主张是「知识图谱要随对话实时增量更新，而不是批量重算」。** 它没有把图当静态索引，而是把每次输入建模成一条 `EpisodicNode`（episode），带着 `reference_time` 进入 `Graphiti.add_episode`：先取回最近的 episode 作为上下文，再用 LLM 抽实体、抽关系、去重、解析、写图，全过程可以一条条 await，也可以走并发摄入路径。

**第一个独有面是双时间模型。** `EntityEdge` 同时带 `valid_at` / `invalid_at`（事实在现实中何时成立/失效）与 `created_at` / `expired_at`（系统在何时写入/标记失效）。`normalize_future_temporal_bounds` 对「will / plans to / promised to」这类未来断言，把 `valid_at` 钉回说话时刻而不是未来日期；`resolve_edge_contradictions` 用两个区间的比较判定新事实是否让旧事实失效。这让 agent 能回答「当时知道什么」和「现在什么还成立」。

**第二个独有面是实体解析的分级流水线。** `resolve_nodes_with_candidates` 依次跑 identity 属性精确匹配、规范化名称精确匹配、MinHash/LSH 模糊匹配（熵门槛 + Jaccard ≥ 0.9），都不中才把 unresolved 节点批量交给 LLM 仲裁；`_resolve_with_llm` 对 LLM 返回的下标做越界、重复、缺失的防御性校验，模型乱答也不会污染状态。

**第三个独有面是检索的可配置性。** `SearchConfig` 给边、点、episode、社区四种 scope 各自声明 `search_methods`（bm25 / cosine_similarity / bfs）与 `reranker`（rrf / mmr / cross_encoder / node_distance）；`search.py` 用 `semaphore_gather` 并行调度，每条 scope 各自融合排序，最后拼成 `SearchResults`。

## 怎么实现的

本文按 **5 组、10 篇机制页** 展开：**A 摄入与时间模型（2 篇）**、**B 抽取与实体解析（2 篇）**、**C 存储抽象与并发（2 篇）**、**D 检索与排序（2 篇）**、**E 社区与模型接入（2 篇）**。

**A 组讲「数据怎么进图」。** `a01` 讲 `Graphiti.add_episode` 的完整编排：`_resolve_request_scope` 为不同 `group_id` 克隆 driver 与 clients 避免并发串库，`retrieve_episodes` 取上下文，`extract_nodes` / `_extract_and_resolve_edges` 抽取，`_process_episode_data` 落库并接 saga；并发路径先把 episode 可见化（`admit_episode`）再分析提交。`a02` 讲双时间：`EntityEdge` 的四个时间字段、`apply_extracted_timestamps` 的 ISO 解析、`_FUTURE_ASSERTION_RE` / `_DEADLINE_RE` / `_ONGOING_STATE_END_RE` 三个正则如何区分「承诺」与「软截止」，以及 `_apply_temporal_invalidation` 与 `resolve_edge_contradictions` 的区间判定。

**B 组讲「从文本到结构」。** `b01` 讲 `extract_nodes` 如何构造带 `entity_type_id` 的上下文、多 episode 的 `[Episode 0]` 归属提示、`_collapse_exact_duplicate_extracted_nodes` 的保留更具体标签策略，以及 `extract_edges` 的类型签名强制（不匹配则丢弃或改名 `DEFAULT_EDGE_NAME`）。`b02` 讲 `DedupCandidateIndexes` 里 normalized 名称表、UUID 表、shingle 集、LSH 桶四套索引，`_resolve_with_similarity` 的精确优先+熵门槛+模糊回退，`_resolve_with_llm` 的 batch 仲裁与防御性校验，以及 `uuid_map` 如何传播给边。

**C 组讲「存在哪、怎么写」。** `c01` 讲 `GraphDriver` 抽象：`GraphProvider` 枚举 Neo4j/FalkorDB/Neptune/RELATE，`build_fulltext_query` / `get_vector_cosine_func_query` / `get_nodes_query` 的方言差异，`with_database` 的浅拷贝切库，`build_indices_and_constraints` 的范围索引与全文索引，以及 `SearchInterface` / `GraphOperationsInterface` 两套可选下推接口。`c02` 讲 `add_nodes_and_edges_bulk` 的分块写入、`dedupe_nodes_bulk` 的两遍策略（先对每条 episode 解析，再对批次并集重跑确定性启发式）、`compress_uuid_map` 的定向并查集，以及 `ConcurrentIngestor` 的 window 信号量 + admit 锁 + 租约心跳 + `ChangeSet` 串行提交。

**D 组讲「怎么查回来」。** `d01` 讲 `search()` 的四 scope 并行编排、空查询短路、向量按需生成（只在配置含 cosine 或 MMR 时 embed）、`SearchConfig` / 配方常量与 `SearchFilters` 的 Cypher 片段构造。`d02` 讲底层算子：`fulltext_query` 的 Lucene 清洗与 group 括号化、`node_bfs_search` 的 `*1..depth` 可变长路径、`rrf` 的 1/(i+rank_const) 累加、`maximal_marginal_relevance` 的多样性与相关性权衡、`node_distance_reranker` 的中心节点距离，以及 `search_results_to_context_string` 把结果拼成带时间区间的提示词上下文。

**E 组讲「群体摘要与模型层」。** `e01` 讲 `get_community_clusters` 用边数加权投影、`label_propagation` 的四步收敛、奇偶配对的归约式摘要、`determine_entity_community` 的多数邻居归属与 `update_community` 增量刷新。`e02` 讲 `LLMClient.generate_response` 的 schema 注入 / 属性抽取前导 / 输入清洗 / 缓存与重试（4 次指数退避）、`LLMCache` 的 MD5 键，以及 `PromptLibrary` 的版本包装与 `ChatPrompt` 覆盖机制。

**盘点范围**：`graphiti_core/` 下 182 个 py 文件、4.75 万行；测试与服务端目录不建页。`--src-prefix graphiti_core`，refs 门禁失败 0 条。

## 关键取舍

**Graphiti 最重要的取舍是「增量而非重算」。** 每条 episode 独立走抽取—解析—提交，代价是 LLM 调用频繁；收益是图始终反映最新事实，且旧事实靠 `invalid_at` 保留历史。

**第二个取舍是「确定性优先、LLM 兜底」。** 实体解析先用 identity/名称/MinHash 这些可复现规则，只有不确定才升级到 LLM；`_resolve_with_llm` 还对越界/重复 id 直接丢弃——**把模型输出当不可信输入**。

**第三个取舍是「时间语义放进领域模型」。** 双时间不是日志字段，而是 `EntityEdge` 的显式字段与矛盾消解算法的输入；这让「事实何时为真」与「系统何时知道」可以分别查询。

**第四个取舍是「抽象层厚、方言留在驱动」。** 所有 Cypher 差异收敛在 `GraphDriver` 与 `graph_queries.py`，搜索与摄入代码只面向接口；代价是新增后端要实现大量 operations 接口。

**与主核（多模态数据库内核）的关系**：两者在「双时间 vs MVCC 快照」「图遍历 vs graph 模态」「倒排/向量索引 vs index 层」「配置来源 vs 请求作用域」「写入排序 vs WAL/提交序」上同构，但主核在可观测性与事务语义上更成熟——PG 有 `pg_stat_activity.wait_event_type`、`pg_locks`、`EXPLAIN ANALYZE`、`VACUUM FULL`，Graphiti 主要靠 tracer span 与日志。**「状态、来源、执行路径要能查询」是主核值得坚持的方向。**

**与 AI 工程的关系**：其一，**agent 记忆要有时间维度**，不能只存最新事实。其二，**实体解析要分级**，确定性规则能省大量 LLM 调用。其三，**模型输出当不可信输入**，越界 id 必须丢弃。其四，**检索配置要可组合**，不同任务选不同 scope 与 reranker。其五，**并发写入要有序号与租约**，否则图会串数据。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `graphiti_core/graphiti.py` | `Graphiti` / `add_episode` | 摄入总编排 |
| `graphiti_core/edges.py` | `EntityEdge` | 双时间事实边 |
| `graphiti_core/utils/maintenance/temporal_edge_utils.py` | `normalize_future_temporal_bounds` | 未来断言归一化 |
| `graphiti_core/utils/maintenance/node_operations.py` | `extract_nodes` / `resolve_extracted_nodes` | 抽取与解析 |
| `graphiti_core/utils/maintenance/dedup_helpers.py` | `_minhash_signature` / `_lsh_bands` | 模糊去重索引 |
| `graphiti_core/driver/driver.py` | `GraphDriver` | 多后端抽象 |
| `graphiti_core/utils/bulk_utils.py` | `add_nodes_and_edges_bulk` | 批量写入 |
| `graphiti_core/search/search.py` | `search` / `edge_search` | 多作用域检索 |
| `graphiti_core/search/search_utils.py` | `rrf` / `node_bfs_search` | 融合与图遍历 |
| `graphiti_core/utils/maintenance/community_operations.py` | `label_propagation` | 社区检测 |
| `graphiti_core/llm_client/client.py` | `LLMClient` | 统一 LLM 调用 |

## 参考

- [Graphiti 源码仓库](https://github.com/getzep/graphiti)
- [Graphiti 文档](https://help.getzep.com/graphiti)
- [Zep: A Temporal Knowledge Graph Architecture for Agent Memory](https://arxiv.org/abs/2501.13956)
- [PostgreSQL MVCC 文档](https://www.postgresql.org/docs/current/mvcc.html)
- [Reciprocal Rank Fusion 论文](https://plg.uwaterloo.ca/~gvcormac/cormacksigir09-rrf.pdf)

## 与主核 / AI 的关系

Graphiti 与主核（多模态数据库内核 `engine/db/`）在五个核心问题上给出同构但成熟度不同的答案。

**其一，双时间 vs MVCC 快照。** `EntityEdge` 的 `valid_at` / `invalid_at` 是「现实世界时间」，`created_at` / `expired_at` 是「系统认知时间」，与 PostgreSQL 的 xmin/xmax 快照可见性同构——**主核用事务 ID 表达「何时可见」，Graphiti 用业务时间表达「何时为真」**。主核更强：MVCC 由事务系统统一维护，Graphiti 的区间靠调用方正确填入。

**其二，图遍历 vs graph 模态。** `node_bfs_search` 的 `[:RELATES_TO|MENTIONS*1..depth]` 对应主核 graph 模态的邻接遍历，但主核在 index 层有专门的邻域索引与事务隔离，Graphiti 把路径展开交给图数据库。

**其三，全文/向量索引 vs index 层。** `get_fulltext_indices` 与 `get_vector_cosine_func_query` 对应主核的 BM25 与向量索引；PG 有 `pg_index.indisvalid`、`EXPLAIN ANALYZE` 可以看索引是否被用，Graphiti 的索引创建只是 DDL，没有执行计划可观测。

**其四，请求作用域 vs 配置来源。** `_resolve_request_scope` 用克隆 driver 而非改共享 `self.driver`，与 PG 的 `pg_settings.source` / `SET LOCAL` 同构——**配置变更不能污染其他会话**。

**其五，提交序号 vs WAL。** `ConcurrentIngestor` 的 `seq` + `ChangeSet` 保证多 unit 按序提交，对应主核 WAL 的 LSN 提交序；主核有 `pg_stat_activity.wait_event_type` 能查等待原因，Graphiti 的串行提交等待只能靠 tracer span。

**有一处主核明显更强：可观测性与事务语义。** PG 有 `pg_locks`、`VACUUM FULL`、`pg_stat_activity`，Graphiti 没有「当前哪个 unit 持锁」「为什么等」的系统视图——这是 agent 系统上线后排查问题的硬需求。

**对 AI 工程，十条机制直接可用。** 其一，**agent 记忆要有时间维度**。其二，**实体解析要分级，能省 LLM 就省**。其三，**模型输出当不可信输入**。其四，**检索配置要可组合**。其五，**并发写入要有序号与租约**。其六，**事实矛盾要靠区间判定而非覆盖**。其七，**未来断言不能把虚构时间当有效时间**。其八，**图数据库方言要收敛在驱动层**。其九，**批量去重要两遍：先对历史，再对批内**。其十，**提示词库要可版本化与覆盖**。
