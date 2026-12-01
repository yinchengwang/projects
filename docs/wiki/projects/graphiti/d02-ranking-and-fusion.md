---
project: graphiti
feature: ranking-and-fusion
title: 混合检索算子与重排
page_type: feature
schema_version: 1
refs:
  - path: graphiti_core/search/search_utils.py
    symbols: [rrf, maximal_marginal_relevance, node_distance_reranker, node_bfs_search, edge_bfs_search, hybrid_node_search, fulltext_query, calculate_cosine_similarity]
  - path: graphiti_core/search/search_helpers.py
    symbols: [search_results_to_context_string, format_edge_date_range]
---
## 一句话职责

把全文（BM25）、向量余弦、图遍历（BFS）三类底层检索算子与 rrf / MMR / 距离等融合重排公式实现为可组合函数，并把结果转成带时间区间的 LLM 上下文。

## 机制是什么

**这一层是 Graphiti 检索的「算子和融合」层：上层的 `search.py` 只调度，真正的 Cypher 生成与排序公式都在这里。**

**全文检索的方言分支在 `fulltext_query`**：FalkorDB 走 `driver.build_fulltext_query(query, group_ids, MAX_QUERY_LENGTH)`；其他 provider 先 `lucene_sanitize(query)`，再把每个 group_id 变成 `driver.fulltext_syntax + f'group_id:"{g}"'`，用括号包住 OR 子句——注释解释「Lucene's classic parser binds AND to its neighbours, so `A OR B AND (q)` would only require the last group」。若清洗后词数超限就返回空串（不查）。

**向量余弦有两个层面的实现**：`calculate_cosine_similarity` 用 NumPy 手算 dot/(norm*norm)，零向量返回 0——这是 Neptune 的路径，因为 Neptune 的 embedding 以逗号分隔字符串存储，需要先 `split(...)` + `toFloat`。其他 provider 在 Cypher 里内联 `get_vector_cosine_func_query(vec1, vec2, provider)`：FalkorDB 用 `(2 - vec.cosineDistance(...))/2`，Neo4j 用 `vector.similarity.cosine(...)`。

**BFS 算子用可变长路径**：`node_bfs_search` 在 provider 不是 Neptune 时用 `MATCH (origin {uuid: origin_uuid})-[:RELATES_TO|MENTIONS*1..{bfs_max_depth}]->(n:Entity) WHERE n.group_id = origin.group_id`，即沿关系边与提及边混合跳 `*1..3`；Neptune 分支额外要求 `origin:Entity OR origin.Episode`。若 `bfs_origin_node_uuids` 为空或 `bfs_max_depth < 1` 直接返回空列表。

**融合公式有三套**：

- `rrf(results, rank_const=1, min_score=0)`：对每个结果列表按名次累加 `1/(i + rank_const)`，按总分降序返回——**经典 Reciprocal Rank Fusion**；
- `maximal_marginal_relevance(query_vector, candidates, mmr_lambda=0.5, min_score=-2.0)`：对每个候选做 L2 归一化，构建两两相似矩阵，`mmr = lambda * sim(query, cand) + (lambda - 1) * max_sim_to_selected`，先算全量分数再排序（不是迭代式贪心），目的是相关且多样；
- `node_distance_reranker`：中心节点距离为 0，一跳为 1，不连通给 `inf`，返回 `1/score` 作为分数；中心节点本身若出现在结果里给 0.1 优先级。

## 怎么实现的

**`hybrid_node_search` 是一次典型 mix**：用 `semaphore_gather` 并行跑 `node_fulltext_search` 与 `node_similarity_search`（每个 query/embedding 的 limit 都是 `2*limit`），把所有结果按 uuid 建 map，收集每个结果集的 uuid 列表，交给 `rrf` 得到 `ranked_uuids`——**全文与向量各出一路，rrf 融合**。

**`fulltext_query` 的防御细节**：`validate_group_ids(group_ids)` 先校验；Lucene 查询长度判据是 `len(lucene_query.split(' ')) + len(group_ids or '') >= MAX_QUERY_LENGTH`（注意加的是 group 数量而非字符串长度）；最终 query 是 `group_ids_filter + '(' + lucene_query + ')'`。

**`get_edge_invalidation_candidates` 与 `get_relevant_edges` 的结构**：Neptune 分支先查边拿 embedding 字符串，在 Python 里用 `calculate_cosine_similarity` 算分、过滤 `score > min_score`、再按 id 二次查询取回完整边；其他 provider 直接在 Cypher 里调用 `get_vector_cosine_func_query('e.fact_embedding', 'edge.fact_embedding', provider)` 并 `WHERE score > $min_score`。两条路径都 collect 每类边的结果并按 `search_edge_uuid` 分组返回——**相似逻辑因后端能力不同被写了两遍**。

**`node_distance_reranker` 与 `episode_mentions_reranker` 都先试 `driver.search_interface`**，捕获 `NotImplementedError` 后回退默认实现——与 `GraphDriver` 的下推模式一致。`search_interface` 命中时 FalkorDB 要把 `(header, row)` 用 `dict(zip(header, row, strict=True))` 转成 dict。

**`search_results_to_context_string` 是检索到提示词的桥**：把每条边压成 `{fact, valid_at, invalid_at}`，节点压成 `{entity_name, summary}`，episode 压成 `{source_description, content}`，社区压成 `{community_name, summary}`，用 `to_prompt_json` 序列化后放进 `<FACTS>` / `<ENTITIES>` / `<EPISODES>` / `<COMMUNITIES>` 四段。提示词明确写：「Facts are considered valid between their valid_at and invalid_at dates. Facts with an invalid_at date of 'Present' are considered valid」——**把双时间语义直接写进 LLM 上下文**。

**`format_edge_date_range` 只有一行**：`f'{edge.valid_at if edge.valid_at else "date unknown"} - {(edge.invalid_at if edge.invalid_at else "present")}'`，用于展示事实的时间区间。

## 关键取舍

**源码事实：** `graphiti_core/search/search_utils.py`（1823 行）`rrf` 的公式 `scores[uuid] += 1 / (i + rank_const)`；`maximal_marginal_relevance` 的公式 `mmr = mmr_lambda * np.dot(query_array, candidate_arrays[uuid]) + (mmr_lambda - 1) * max_sim`；`node_distance_reranker` 对不连通节点给 `float('inf')` 且返回 `1 / scores[uuid]`；`node_bfs_search` 的 Cypher 含 `[:RELATES_TO|MENTIONS*1..{bfs_max_depth}]`；`fulltext_query` 注释「Lucene's classic parser binds AND to its neighbours」。`graphiti_core/search/search_helpers.py`（72 行）`search_results_to_context_string` 的提示词含「Facts with an invalid_at date of 'Present' are considered valid」。

**架构推论：** 「rrf 只看名次不看分数」让不同量纲的全文/向量结果可比，代价是丢失相关度绝对值。

**架构推论：** 「MMR 一次性算全量相似矩阵」简单但 O(n²)，候选数由 `2*limit` 控制；这与迭代式 MMR 略有不同，注释没强调，属于实现简化。

**架构推论：** 「Neptune 在 Python 里算余弦」是因为其 embedding 存成字符串，无法在库内做向量运算——**存储格式决定算子位置**。

**架构推论：** 「把 valid_at/invalid_at 写进提示词」让 LLM 自己判断事实是否仍有效，把双时间的最终解释权交给模型。

**而有一处主核明显更强：算子的代价模型。** PG 的 `EXPLAIN ANALYZE` 能给出每个扫描/连接的实际行数与耗时，优化器据此选路；Graphiti 的 MMR/BFS 没有代价估算，只能靠 `2*limit` 和 `bfs_max_depth` 人为封顶。

对 agent 工程最直接的价值有五条。其一，**多路检索融合用 rrf 避开量纲问题**。其二，**MMR 能降冗余但要注意 O(n²)**。其三，**BFS 要限制最大深度**。其四，**后端能力差异要封装成同签名函数**。其五，**时间有效性要写进提示词上下文**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `graphiti_core/search/search_utils.py` | `rrf` | Reciprocal Rank Fusion |
| `graphiti_core/search/search_utils.py` | `maximal_marginal_relevance` | 多样性重排 |
| `graphiti_core/search/search_utils.py` | `node_distance_reranker` | 中心节点距离重排 |
| `graphiti_core/search/search_utils.py` | `node_bfs_search` / `edge_bfs_search` | 图遍历算子 |
| `graphiti_core/search/search_utils.py` | `hybrid_node_search` | 全文+向量混合 |
| `graphiti_core/search/search_utils.py` | `fulltext_query` | 全文查询方言与清洗 |
| `graphiti_core/search/search_utils.py` | `calculate_cosine_similarity` | NumPy 余弦（Neptune） |
| `graphiti_core/search/search_helpers.py` | `search_results_to_context_string` | 结果转提示词上下文 |
| `graphiti_core/search/search_helpers.py` | `format_edge_date_range` | 时间区间展示 |

## 参考

- [Graphiti 源码仓库](https://github.com/getzep/graphiti)
- [Graphiti 源码：graphiti_core/search/search_utils.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/search/search_utils.py)
- [Reciprocal Rank Fusion 论文](https://plg.uwaterloo.ca/~gvcormac/cormacksigir09-rrf.pdf)
- [Maximal Marginal Relevance 论文](https://www.cs.cmu.edu/~jcarbonell/papers/mmr.pdf)

## 与主核 / AI 的关系

Graphiti 的算子层与主核的 index/query 层都在做「候选生成 + 精排」，但主核的算子有代价模型与统计信息，Graphiti 的公式是固定实现。

**`rrf` 对应主核的多索引 BitmapAnd/BitmapOr。** 都是把多路候选合并；PG 有 `EXPLAIN ANALYZE` 展示每路的行数与耗时，Graphiti 的 rrf 只看名次，丢掉了分数分布信息。

**`maximal_marginal_relevance` 对应主核的向量索引 `ORDER BY embedding <=> $q LIMIT n`。** PG 的 pgvector 用 HNSW/IVF 索引近似最近邻并返回距离，Graphiti 的 MMR 在全量候选上算 O(n²) 相似矩阵——**主核有索引加速，Graphiti 靠候选上限控制规模**。

**`node_bfs_search` 对应主核 graph 模态的邻域遍历与递归 CTE。** 都沿边扩展，主核有邻接索引与事务隔离，Graphiti 的可变长路径交给图数据库，深度靠 `MAX_SEARCH_DEPTH = 3` 硬编码。

**`fulltext_query` 的 Lucene 清洗对应主核的 tsvector/to_tsquery。** PG 有 `to_tsvector` 配置与 `pg_ts_config` 可查分词器，Graphiti 的 `lucene_sanitize` 是手写正则 cleaning，没有可查询的配置面。

**`search_results_to_context_string` 在主核没有直接对应物。** 它把结构化结果转成 LLM 提示词，是 agent 特有的「检索→生成」桥；类比主核的 `COPY` 输出格式，但目的完全不同。

**有一处主核明显更强：统计与代价。** `pg_stats` / `pg_stat_user_indexes` 让主核知道数据分布与索引使用，Graphiti 没有「某路检索命中率如何、mmr 是否真的降冗余」的反馈闭环。

对 agent 工程最直接的价值有五条。其一，**融合用 rrf 而非直接加分数**。其二，**MMR 要控制候选规模**。其三，**图遍历要有深度上限**。其四，**后端差异要封装成同签名函数**。其五，**检索结果要把时间有效性显式传给模型**。
