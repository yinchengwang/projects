---
project: graphiti
feature: search-orchestration
title: 多作用域检索编排
page_type: feature
schema_version: 1
refs:
  - path: graphiti_core/search/search.py
    symbols: [search, edge_search, node_search, episode_search, community_search]
  - path: graphiti_core/search/search_config.py
    symbols: [SearchConfig, SearchResults, EdgeSearchMethod, EdgeReranker, NodeSearchMethod, CommunitySearchConfig]
  - path: graphiti_core/search/search_config_recipes.py
    symbols: [COMBINED_HYBRID_SEARCH_RRF, COMBINED_HYBRID_SEARCH_CROSS_ENCODER]
  - path: graphiti_core/search/search_filters.py
    symbols: [SearchFilters, DateFilter, ComparisonOperator]
---
## 一句话职责

把一次查询按边、点、episode、社区四个作用域并行分派到各自的检索方法，按配置融合排序后汇总成 `SearchResults`，供 agent 直接转成上下文。

## 机制是什么

**Graphiti 的检索入口是「一个查询、四路并行、各自排序」。** `search(clients, query, group_ids, config, search_filter, center_node_uuid, bfs_origin_node_uuids, ...)` 先 `validate_group_ids`，空查询直接返回空 `SearchResults`；若配置里任何 scope 用了 cosine 或 MMR，就生成一次查询向量（可由 `query_vector` 外部传入），否则用 `[0.0] * EMBEDDING_DIM` 占位——**向量只在需要时计算**。

**`SearchConfig` 把策略变成数据。** 它给 `edge_config` / `node_config` / `episode_config` / `community_config` 各自一个 `*SearchConfig`，后者声明 `search_methods`（`bm25` / `cosine_similarity` / `bfs`）与 `reranker`（`rrf` / `mmr` / `cross_encoder` / `node_distance` / `episode_mentions`），外加 `sim_min_score`、`mmr_lambda`、`bfs_max_depth`。`search_config_recipes.py` 提供预置配方：`COMBINED_HYBRID_SEARCH_RRF` 对边/点/社区用 bm25+cosine、episode 只用 bm25；`COMBINED_HYBRID_SEARCH_CROSS_ENCODER` 用 cross encoder 重排。

**四路 scope 由 `semaphore_gather` 并行执行。** `edge_search` / `node_search` / `episode_search` / `community_search` 分别返回 `(结果列表, 分数列表)`；最外层 span `search.execute_scopes` 记录 `group_id.count`、各 scope 是否启用、limit，完成后记录 `result.edges/nodes/episodes/communities`。

**BFS 有个两阶段技巧。** 若配置含 `bfs` 而调用方没给 `bfs_origin_node_uuids`，先跑非 BFS 方法拿到结果，再从这些结果里提取起点（`source_node_uuid` 或 `node.uuid`）**追加一次** `edge_bfs_search` / `node_bfs_search`；这样就变成「先找种子、再沿图扩展」，而不是从全图盲扩。相关 span 名为 `search.edge_search.expand_bfs` 与 `search.node_search.expand_bfs`。

**`SearchFilters` 把过滤下沉到 Cypher。** 它支持 `node_labels`、`edge_types`、`valid_at`/`invalid_at`/`created_at`/`expired_at` 四种时间过滤（每种是 `list[list[DateFilter]]`，支持 OR-of-AND）、`edge_uuids`、端点 UUID、`property_filters`；`node_search_filter_query_constructor` 生成 `n:Label1|Label2` 形式的 Cypher 片段，注释说明对 `model_construct()` 绕过校验的情况做了 defense-in-depth 二次校验。

## 怎么实现的

**`edge_search` 的方法调度**（`search.py`，891 行）：按 `EdgeSearchMethod.bm25 / cosine_similarity / bfs` 往 `search_tasks` 追加 coroutine，每个方法的候选 limit 都是 `2 * limit`（过采样一倍再融合）；`semaphore_gather(*search_tasks)` 并行执行后，若有 BFS 且无显式起点，再追加一轮 BFS。

**重排分支很完整**：`rrf` / `episode_mentions` 走 `rrf(search_result_uuids, min_score=...)`；`mmr` 先 `get_embeddings_for_edges` 加载向量再 `maximal_marginal_relevance(query_vector, pairs, mmr_lambda, min_score)`；`cross_encoder` 先用 rrf 缩到 `2*limit`，再把 `edge.fact` 映射回 uuid 交给 `cross_encoder.rank(query, facts)`；`node_distance` 要求 `center_node_uuid` 非空，否则抛 `SearchRerankerError('No center node provided for Node Distance reranker')`，先 seed rrf 再按距离排。

**`_trace_phase` 是可观测性的统一入口**：每个阶段用 `search_tracer.start_span(name)`，写入 attributes，正常结束 `set_status('ok')`，异常 `set_status('error')` + `record_exception` 后重抛。`_resolve_tracer` 用 `NoOpTracer()` 兜底，所以不配置 tracer 时零成本。

**`Graphiti.search` 是便捷包装**：选 `EDGE_HYBRID_SEARCH_RRF`（无 center）或 `EDGE_HYBRID_SEARCH_NODE_DISTANCE`（有 center），把 `config.limit = num_results` 后只返回 edges；docstring 直说「This is our basic out-of-the-box search, for more robust results we recommend using our more advanced search method graphiti.search_()」。`search_` 带 `@handle_multiple_group_ids` 装饰器，默认配置是 `COMBINED_HYBRID_SEARCH_CROSS_ENCODER`。

**`SearchResults.merge` 是简单的列表拼接**：把多个 `SearchResults` 的 edges/scores/nodes/... 顺序 extend，用于多 group_id 场景。`search_results_to_context_string`（`d02` 会讲）负责把结果转成带 `<FACTS>` / `<ENTITIES>` / `<EPISODES>` / `<COMMUNITIES>` 标签的提示词上下文。

## 关键取舍

**源码事实：** `graphiti_core/search/search.py`（891 行）`search()` 里只有配置含 cosine 或 MMR 才 embed，否则 `search_vector = [0.0] * EMBEDDING_DIM`；每个方法的候选 limit 写死为 `2 * limit`；`edge_search` 的 node_distance 分支在无 center 时抛 `SearchRerankerError`。`graphiti_core/search/search_config.py`（160 行）`EdgeSearchMethod` 含 `bm25 / cosine_similarity / bfs`，`EdgeReranker` 含五种，`DEFAULT_SEARCH_LIMIT = 10`、`MAX_SEARCH_DEPTH = 3`、`DEFAULT_MIN_SCORE = 0.6`、`DEFAULT_MMR_LAMBDA = 0.5`。`graphiti_core/search/search_config_recipes.py`（224 行）定义 `COMBINED_HYBRID_SEARCH_RRF` 与 `COMBINED_HYBRID_SEARCH_CROSS_ENCODER`。`graphiti_core/search/search_filters.py`（280 行）`SearchFilters` 有四种时间过滤且每个是 `list[list[DateFilter]]`。

**架构推论：** 「向量按需生成」省掉大量无意义 embed 调用，代价是配置判断逻辑要覆盖所有需要向量的 reranker（MMR）分支。

**架构推论：** 「候选过采样 2 倍」给融合算法留余地，避免某一路方法结果太少导致 rrf 失效。

**架构推论：** 「BFS 两阶段」让图扩展从「随机游走」变成「相关种子扩展」，显著提升 precision。

**架构推论：** 「配置即配方」让不同任务（精确事实 vs 宽泛上下文）切换策略不用改代码，但配方常量是模块级对象，`Graphiti.search` 里直接改 `search_config.limit` 会有共享可变状态风险。

**而有一处主核明显更强：执行计划可解释。** PG 的 `EXPLAIN ANALYZE` 能展示每个算子的行数与耗时，`pg_stat_user_indexes` 能查索引使用；Graphiti 虽有 `_trace_phase` span，但只能回答「跑了哪些阶段」，无法回答「优化器为什么选这条路径」。

对 agent 工程最直接的价值有五条。其一，**检索要分作用域，别把所有东西塞一个索引**。其二，**向量计算要按需**。其三，**多路检索要过采样再融合**。其四，**图扩展要先找种子**。其五，**过滤条件要能下发到存储层**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `graphiti_core/search/search.py` | `search` | 四 scope 并行检索入口 |
| `graphiti_core/search/search.py` | `edge_search` | 边检索与重排 |
| `graphiti_core/search/search.py` | `node_search` | 点检索与重排 |
| `graphiti_core/search/search.py` | `episode_search` / `community_search` | 原始episode与社区检索 |
| `graphiti_core/search/search_config.py` | `SearchConfig` / `SearchResults` | 配置与结果 |
| `graphiti_core/search/search_config.py` | `EdgeSearchMethod` / `EdgeReranker` / `NodeSearchMethod` / `CommunitySearchConfig` | 方法与重排枚举 |
| `graphiti_core/search/search_config_recipes.py` | `COMBINED_HYBRID_SEARCH_RRF` | 预置混合配方 |
| `graphiti_core/search/search_config_recipes.py` | `COMBINED_HYBRID_SEARCH_CROSS_ENCODER` | cross encoder 配方 |
| `graphiti_core/search/search_filters.py` | `SearchFilters` / `DateFilter` / `ComparisonOperator` | 结构化过滤 |

## 参考

- [Graphiti 源码仓库](https://github.com/getzep/graphiti)
- [Graphiti 源码：graphiti_core/search/search.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/search/search.py)
- [Graphiti 源码：graphiti_core/search/search_config.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/search/search_config.py)
- [Hybrid search 综述](https://arxiv.org/abs/2106.09672)

## 与主核 / AI 的关系

Graphiti 的四 scope 检索编排与主核的「查询层 + 多模态索引」在结构上相近，但主核把算子选择做成执行计划，Graphiti 把算子选择做成 Python 配置对象。

**`SearchConfig` 对应主核的 planner 与 `EXPLAIN`。** PG 的 planner 根据统计信息自动选索引与连接方式，`EXPLAIN ANALYZE` 能展示计划；Graphiti 的 `search_methods` / `reranker` 由调用方显式配置，没有自动优化，也没有计划解释——**灵活性换来的是调参负担**。

**四 scope 并行对应主核的并行 Hash Join / 并行扫描。** 都用并行缩短延迟；PG 的 `max_parallel_workers_per_gather` 与 `pg_stat_activity` 可观察并行度与等待，Graphiti 的 `semaphore_gather` 只有 span 属性。

**`SearchFilters` 对应主核的 `WHERE` 下推与 partition pruning。** 两者都把过滤尽量靠近存储；PG 有 `EXPLAIN` 能确认过滤是否下推，Graphiti 的 `node_search_filter_query_constructor` 生成 Cypher 片段但无法验证是否被数据库实际使用。

**BFS 两阶段对应主核 graph 模态的多跳查询。** 都是「先选种子再扩展」；PG 的递归 CTE 有明确的代价估算，Graphiti 的 `*1..depth` 可变长路径由图数据库自己执行，没有计划可见性。

**`_trace_phase` 对应 PG 的 `pg_stat_statements`。** 都记录执行统计；`pg_stat_statements` 有 calls / total_time / rows 并能聚合历史，Graphiti 的 span 是一次性的，没有跨请求聚合。

**有一处主核明显更强：自动优化与历史统计。** Graphiti 要人工选 recipe 与 reranker，主核有统计信息与 planner；上线后 `pg_stat_statements` 能回答「哪类查询慢」，Graphiti 只能靠日志采样。

对 agent 工程最直接的价值有五条。其一，**检索要按对象类型分 scope**。其二，**昂贵计算（embed）要按需**。其三，**多路候选要过采样**。其四，**图遍历要先找种子**。其五，**过滤要下推到存储层并尽量可解释**。
