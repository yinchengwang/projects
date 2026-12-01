# -*- coding: utf-8 -*-
"""graphiti 机制清单（阶段 2D 协作项目）。

盘点范围：浅克隆 `getzep/graphiti@48e0c33`，全仓 337 个 py 文件、约 9.19 万行
（`graphiti_core/` 182 文件/4.75 万行，`tests/` 89 文件/3.09 万行，
`mcp_server/` 36 文件/0.88 万行，其余 `examples/`、`server/`、`.github/` 不建页）。

Graphiti 是「面向 agent 的时序知识图谱」框架：把对话/文档当作 episode 增量摄入，
用 LLM 抽取实体与事实边，维护双时间（valid_at / invalid_at 与 created_at / expired_at），
并提供 BM25 + 向量余弦 + 图 BFS 的混合检索。

三个独有机制面：
1. **双时间与矛盾消解**：`EntityEdge` 区分事实有效区间与系统失效区间，
   `normalize_future_temporal_bounds` 把「将要做」的 plan 的 valid_at 钉在话语时间，
   `resolve_edge_contradictions` 用区间比较让新事实 invalid_at 旧事实。
2. **实体解析的分级流水线**：identity 属性精确匹配 → 规范化名称精确匹配 →
   MinHash/LSH 模糊匹配（熵门槛 + Jaccard 阈值 0.9）→ LLM 兜底仲裁，
   且 LLM 返回值有严格防御性校验（越界/重复 id 直接丢弃）。
3. **检索管线与重排器可配置**：`SearchConfig` 按边/点/episode/社区四种 scope
   各自声明 search_methods 与 reranker（rrf / mmr / cross_encoder / node_distance），
   `search.py` 用 `semaphore_gather` 并行执行并按 scope 重排。

源码锚点：`graphiti@48e0c33`（`.cache/repos/graphiti`）。
"""

GROUP_ORDER = [
    "A-摄入与时间模型",
    "B-抽取与实体解析",
    "C-存储抽象与并发",
    "D-检索与排序",
    "E-社区与模型接入",
]

MECHANISM_SPECS = [
    {
        "feature_group": "A-摄入与时间模型",
        "feature": "episode-pipeline",
        "title": "Episode 增量摄入管线",
        "page_file": "a01-episode-pipeline.md",
        "boundary": "负责把一段带 reference_time 的文本变成图里的 episode、节点、边；"
                    "不负责 LLM 提示词细节，不负责双时间区间计算。",
        "refs": [
            {"path": "graphiti_core/graphiti.py",
             "symbols": ["Graphiti", "add_episode", "retrieve_episodes",
                         "_process_episode_data", "_resolve_request_scope", "AddEpisodeResults"]},
            {"path": "graphiti_core/ingestion/phases.py",
             "symbols": ["admit_episode", "AdmittedUnit", "CommitResult"]},
            {"path": "graphiti_core/nodes.py", "symbols": ["EpisodicNode", "EpisodeType"]},
        ],
    },
    {
        "feature_group": "A-摄入与时间模型",
        "feature": "bi-temporal",
        "title": "双时间模型与矛盾消解",
        "page_file": "a02-bi-temporal.md",
        "boundary": "负责事实有效时间与系统失效时间的写入和冲突判定；"
                    "不负责 episode 编排，不负责图遍历检索。",
        "refs": [
            {"path": "graphiti_core/edges.py",
             "symbols": ["EntityEdge", "valid_at", "invalid_at", "expired_at", "reference_time"]},
            {"path": "graphiti_core/utils/maintenance/temporal_edge_utils.py",
             "symbols": ["normalize_future_temporal_bounds", "apply_extracted_timestamps",
                         "_FUTURE_ASSERTION_RE", "_DEADLINE_RE"]},
            {"path": "graphiti_core/utils/maintenance/edge_operations.py",
             "symbols": ["_apply_temporal_invalidation", "resolve_edge_contradictions",
                         "_extract_edge_timestamps"]},
        ],
    },

    {
        "feature_group": "B-抽取与实体解析",
        "feature": "extraction",
        "title": "实体与关系抽取",
        "page_file": "b01-extraction.md",
        "boundary": "负责用 LLM 从 episode 抽实体、边、属性和类型签名校验；"
                    "不负责与已有图去重，不负责时间区间归一化。",
        "refs": [
            {"path": "graphiti_core/utils/maintenance/node_operations.py",
             "symbols": ["extract_nodes", "_build_entity_types_context", "_create_entity_nodes",
                         "_collapse_exact_duplicate_extracted_nodes"]},
            {"path": "graphiti_core/prompts/extract_nodes.py",
             "symbols": ["extract_message", "extract_text", "classify_nodes"]},
            {"path": "graphiti_core/prompts/extract_edges.py",
             "symbols": ["edge", "EdgeTimestamps"]},
            {"path": "graphiti_core/utils/maintenance/edge_operations.py",
             "symbols": ["extract_edges", "enforce_edge_type_signatures", "build_episodic_edges"]},
        ],
    },
    {
        "feature_group": "B-抽取与实体解析",
        "feature": "entity-resolution",
        "title": "实体去重与解析",
        "page_file": "b02-entity-resolution.md",
        "boundary": "负责把抽取出的实体/边对齐到已有节点并输出 uuid_map；"
                    "不负责从文本抽取，不负责写入数据库。",
        "refs": [
            {"path": "graphiti_core/utils/maintenance/dedup_helpers.py",
             "symbols": ["DedupCandidateIndexes", "DedupResolutionState", "_minhash_signature",
                         "_lsh_bands", "_jaccard_similarity", "_name_entropy",
                         "_resolve_with_similarity", "_resolve_with_identity_properties",
                         "_build_candidate_indexes", "_promote_resolved_node"]},
            {"path": "graphiti_core/utils/maintenance/node_operations.py",
             "symbols": ["resolve_extracted_nodes", "resolve_nodes_with_candidates",
                         "_resolve_with_llm", "_collect_candidate_nodes", "_semantic_candidate_search"]},
            {"path": "graphiti_core/prompts/dedupe_nodes.py",
             "symbols": ["nodes", "NodeDuplicate", "NodeResolutions"]},
        ],
    },

    {
        "feature_group": "C-存储抽象与并发",
        "feature": "driver-abstraction",
        "title": "图驱动抽象与索引管理",
        "page_file": "c01-driver-abstraction.md",
        "boundary": "负责屏蔽 Neo4j/FalkorDB/Neptune/RELATE 的 Cypher 与全文查询方言差异；"
                    "不负责业务抽取，不负责重排算法。",
        "refs": [
            {"path": "graphiti_core/driver/driver.py",
             "symbols": ["GraphDriver", "GraphDriverSession", "GraphProvider",
                         "build_fulltext_query", "with_database", "build_indices_and_constraints"]},
            {"path": "graphiti_core/driver/neo4j_driver.py",
             "symbols": ["Neo4jDriver", "build_indices_and_constraints", "_execute_index_query",
                         "health_check"]},
            {"path": "graphiti_core/driver/falkordb_driver.py",
             "symbols": ["FalkorDriver", "build_fulltext_query", "clone",
                         "convert_datetimes_to_strings"]},
            {"path": "graphiti_core/driver/neptune_driver.py",
             "symbols": ["NeptuneDriver", "run_aoss_query", "save_to_aoss"]},
            {"path": "graphiti_core/driver/search_interface/search_interface.py",
             "symbols": ["SearchInterface", "node_distance_reranker"]},
        ],
    },
    {
        "feature_group": "C-存储抽象与并发",
        "feature": "bulk-and-concurrent",
        "title": "批量写入与并发摄入调度",
        "page_file": "c02-bulk-and-concurrent.md",
        "boundary": "负责把多 episode 的写入批量化，并用租约/序号/change set 串行提交；"
                    "不负责图查询，不负责 LLM 调用。",
        "refs": [
            {"path": "graphiti_core/utils/bulk_utils.py",
             "symbols": ["RawEpisode", "add_nodes_and_edges_bulk", "dedupe_nodes_bulk",
                         "dedupe_edges_bulk", "compress_uuid_map", "resolve_edge_pointers"]},
            {"path": "graphiti_core/ingestion/scheduler.py",
             "symbols": ["ConcurrentIngestor", "_GroupState"]},
            {"path": "graphiti_core/ingestion/change_set.py",
             "symbols": ["ChangeSet", "ResolutionTrace", "PatchNode", "AddEpisodesToEdge", "EndEdge"]},
            {"path": "graphiti_core/ingestion/state_store.py",
             "symbols": ["IngestionStateStore", "Admission", "is_released", "is_stale_heartbeat"]},
            {"path": "graphiti_core/ingestion/config.py",
             "symbols": ["ConcurrentIngestionConfig"]},
        ],
    },

    {
        "feature_group": "D-检索与排序",
        "feature": "search-orchestration",
        "title": "多作用域检索编排",
        "page_file": "d01-search-orchestration.md",
        "boundary": "负责按配置并行调度边/点/episode/社区四路检索并汇总；"
                    "不负责具体 Cypher，不负责重排公式。",
        "refs": [
            {"path": "graphiti_core/search/search.py",
             "symbols": ["search", "edge_search", "node_search", "episode_search", "community_search"]},
            {"path": "graphiti_core/search/search_config.py",
             "symbols": ["SearchConfig", "SearchResults", "EdgeSearchMethod", "EdgeReranker",
                         "NodeSearchMethod", "CommunitySearchConfig"]},
            {"path": "graphiti_core/search/search_config_recipes.py",
             "symbols": ["COMBINED_HYBRID_SEARCH_RRF", "COMBINED_HYBRID_SEARCH_CROSS_ENCODER"]},
            {"path": "graphiti_core/search/search_filters.py",
             "symbols": ["SearchFilters", "DateFilter", "ComparisonOperator"]},
        ],
    },
    {
        "feature_group": "D-检索与排序",
        "feature": "ranking-and-fusion",
        "title": "混合检索算子与重排",
        "page_file": "d02-ranking-and-fusion.md",
        "boundary": "负责全文/向量/BFS 三类算子的 Cypher 生成与 rrf/mmr 融合；"
                    "不负责调度，不负责 LLM 提示词。",
        "refs": [
            {"path": "graphiti_core/search/search_utils.py",
             "symbols": ["rrf", "maximal_marginal_relevance", "node_distance_reranker",
                         "node_bfs_search", "edge_bfs_search", "hybrid_node_search",
                         "fulltext_query", "calculate_cosine_similarity"]},
            {"path": "graphiti_core/search/search_helpers.py",
             "symbols": ["search_results_to_context_string", "format_edge_date_range"]},
        ],
    },

    {
        "feature_group": "E-社区与模型接入",
        "feature": "community",
        "title": "社区检测与增量汇总",
        "page_file": "e01-community.md",
        "boundary": "负责标签传播聚类、社区摘要的归约式生成与增量更新；"
                    "不负责事实边抽取，不负责向量检索。",
        "refs": [
            {"path": "graphiti_core/utils/maintenance/community_operations.py",
             "symbols": ["get_community_clusters", "label_propagation", "build_community",
                         "build_communities", "update_community", "determine_entity_community",
                         "summarize_pair", "Neighbor"]},
            {"path": "graphiti_core/nodes.py", "symbols": ["CommunityNode"]},
            {"path": "graphiti_core/edges.py", "symbols": ["CommunityEdge"]},
        ],
    },
    {
        "feature_group": "E-社区与模型接入",
        "feature": "llm-prompts",
        "title": "LLM 客户端与提示词库",
        "page_file": "e02-llm-prompts.md",
        "boundary": "负责统一 LLM 调用（重试/缓存/schema 注入/提示词覆盖）；"
                    "不负责具体抽取逻辑，不负责数据库。",
        "refs": [
            {"path": "graphiti_core/llm_client/client.py",
             "symbols": ["LLMClient", "generate_response", "_clean_input",
                         "_apply_attribute_extraction_preamble"]},
            {"path": "graphiti_core/llm_client/config.py", "symbols": ["LLMConfig", "ModelSize"]},
            {"path": "graphiti_core/llm_client/cache.py", "symbols": ["LLMCache"]},
            {"path": "graphiti_core/prompts/lib.py",
             "symbols": ["PromptLibrary", "create_prompt_library", "_builtin_specs",
                         "PromptSpec", "validate_prompt_library"]},
            {"path": "graphiti_core/prompts/models.py",
             "symbols": ["ChatPrompt", "Message", "PromptSpec"]},
            {"path": "graphiti_core/prompts/summarize_nodes.py",
             "symbols": ["summarize_pair", "summaries"]},
        ],
    },
]
