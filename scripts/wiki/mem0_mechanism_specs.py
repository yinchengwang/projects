# -*- coding: utf-8 -*-
"""mem0 机制清单（源码锚点：7fabe9f74，mem0ai 2.2.1 OSS SDK）。

盘点范围：`mem0/` 包下 148 个 py 文件、约 3.27 万行；`mem0/memory/main.py`
3917 行是绝对主文件（Memory + AsyncMemory 两套镜像实现），其余分布为
`client/`（2314+945 行）、`vector_stores/`（约 1.3 万行/26 家后端配置）、
`llms/`（24 家）、`embeddings/`、`reranker/`、`configs/prompts.py`（1063 行）、
`utils/`（factory / scoring / entity_extraction）。

项目定位：Mem0 是「agent 长期记忆层」。OSS SDK 把一段对话压成一组可检索的事实：
`add()` 用 LLM 抽取事实、用 md5 去重、写入向量库并记录 SQLite 审计历史；
`search()` 把语义、BM25、实体链接三路信号加性融合；`entity_store` 是以向量库
的另一集合保存「实体 → 关联记忆 id」的内建实体链接层。

三个独有机制面：
1. **add 的 V3 分阶段批处理管线**（Phase 0-8，UUID 映射防幻觉，批量 embed /
   批量 insert / 批量 history / 批量 entity linking，失败降级与「只回报已确认落库记录」）；
2. **search 的多信号加性排序**（over-fetch `max(limit*4,60)`、BM25 sigmoid 归一化、
   实体 boost 带链接数惩罚、`score_and_rank` 先按语义阈值过滤再按动态分母归一）；
3. **图记忆已内建化为 entity_store**（源码中 Neo4j/`graph_memory.py` 已被删除，
   changelog 明确说明；实体存于独立集合，`linked_memory_ids` 形成二分图，
   0.95 语义阈值 + 归一化文本精确匹配做实体去重）。

注意：本仓 `pyproject.toml` 版本 2.2.1；`LLM.md` 中 `graph_store=GraphStoreConfig` /
Neo4j 的记述已过时，以源码与 `docs/changelog/sdk.mdx` 为准。

源码锚点：`mem0@7fabe9f74`（`.cache/repos/mem0`）。
"""

GROUP_ORDER = [
    "A-记忆主类与 CRUD",
    "B-事实抽取与去重",
    "C-检索与排序",
    "D-存储抽象与实体",
    "E-审计与工程护栏",
]

MECHANISM_SPECS = [
    # ============ A-记忆主类与 CRUD ============
    {
        "feature_group": "A-记忆主类与 CRUD",
        "feature": "memory-class",
        "title": "Memory 主类与生命周期",
        "page_file": "a01-memory-class.md",
        "boundary": "负责装配四大可插拔依赖并暴露 add/get/get_all/update/delete/search/history 统一门面；"
                    "不负责具体 LLM 抽取、不负责向量库实现。",
        "refs": [
            {"path": "mem0/memory/main.py",
             "symbols": ["Memory", "AsyncMemory", "MemoryBase", "from_config"]},
            {"path": "mem0/memory/base.py", "symbols": ["MemoryBase"]},
            {"path": "mem0/configs/base.py", "symbols": ["MemoryConfig", "MemoryItem"]},
        ],
    },
    {
        "feature_group": "A-记忆主类与 CRUD",
        "feature": "identity-scoping",
        "title": "身份作用域与查询边界",
        "page_file": "a02-identity-scoping.md",
        "boundary": "负责把 user_id/agent_id/run_id 从自由 metadata 中剥离并统一校验为租户边界；"
                    "不负责记忆内容抽取、不负责排序。",
        "refs": [
            {"path": "mem0/memory/main.py",
             "symbols": ["_IDENTITY_KEYS", "_strip_identity_keys", "_build_filters_and_metadata",
                         "_validate_and_trim_entity_id", "_build_session_scope"]},
        ],
    },

    # ============ B-事实抽取与去重 ============
    {
        "feature_group": "B-事实抽取与去重",
        "feature": "fact-extraction",
        "title": "LLM 驱动的事实抽取",
        "page_file": "b01-fact-extraction.md",
        "boundary": "负责用结构化 JSON 输出从对话中抽取自包含事实并处理解析失败；"
                    "不负责去重落库、不负责检索排序。",
        "refs": [
            {"path": "mem0/memory/main.py",
             "symbols": ["_should_use_agent_memory_extraction", "parse_messages", "remove_code_blocks",
                         "extract_json"]},
            {"path": "mem0/configs/prompts.py",
             "symbols": ["ADDITIVE_EXTRACTION_PROMPT", "generate_additive_extraction_prompt",
                         "AGENT_CONTEXT_SUFFIX"]},
            {"path": "mem0/memory/utils.py", "symbols": ["get_fact_retrieval_messages", "normalize_facts"]},
        ],
    },
    {
        "feature_group": "B-事实抽取与去重",
        "feature": "add-dedup",
        "title": "add 的去重与批量落库",
        "page_file": "b02-add-dedup.md",
        "boundary": "负责 V3 分阶段管线的哈希去重、UUID 映射、批量写入与失败降级；"
                    "不负责提示词内容、不负责搜索评分。",
        "refs": [
            {"path": "mem0/memory/main.py",
             "symbols": ["_add_to_vector_store", "lemmatize_for_bm25", "batch_add_history",
                         "extract_entities_batch"]},
            {"path": "mem0/memory/utils.py", "symbols": ["process_telemetry_filters"]},
        ],
    },

    # ============ C-检索与排序 ============
    {
        "feature_group": "C-检索与排序",
        "feature": "hybrid-search",
        "title": "多信号检索与融合排序",
        "page_file": "c01-hybrid-search.md",
        "boundary": "负责把语义检索、BM25、实体 boost 融合成统一分数并输出可解释细节；"
                    "不负责写路径、不负责向量库具体实现。",
        "refs": [
            {"path": "mem0/memory/main.py",
             "symbols": ["search", "_search_vector_store", "_compute_entity_boosts",
                         "_process_metadata_filters"]},
            {"path": "mem0/utils/scoring.py",
             "symbols": ["score_and_rank", "get_bm25_params", "normalize_bm25", "ENTITY_BOOST_WEIGHT"]},
        ],
    },
    {
        "feature_group": "C-检索与排序",
        "feature": "reranker",
        "title": "重排器与元数据过滤",
        "page_file": "c02-reranker.md",
        "boundary": "负责可选重排与高级过滤算子的规范化；"
                    "不负责召回候选集、不负责 LLM 事实抽取。",
        "refs": [
            {"path": "mem0/memory/main.py",
             "symbols": ["_has_advanced_operators", "RerankerFactory", "PERFORMANCE_SLOW_QUERY_THRESHOLD_SECONDS"]},
            {"path": "mem0/reranker/base.py", "symbols": ["BaseReranker"]},
            {"path": "mem0/reranker/llm_reranker.py", "symbols": ["LLMReranker", "_extract_score"]},
        ],
    },

    # ============ D-存储抽象与实体 ============
    {
        "feature_group": "D-存储抽象与实体",
        "feature": "vector-adapters",
        "title": "向量库与模型适配器",
        "page_file": "d01-vector-adapters.md",
        "boundary": "负责定义 provider 抽象并按配置字符串动态实例化后端；"
                    "不负责业务编排、不负责历史审计。",
        "refs": [
            {"path": "mem0/vector_stores/base.py",
             "symbols": ["VectorStoreBase", "keyword_search", "search_batch"]},
            {"path": "mem0/utils/factory.py",
             "symbols": ["LlmFactory", "EmbedderFactory", "VectorStoreFactory", "RerankerFactory", "load_class"]},
            {"path": "mem0/llms/base.py", "symbols": ["LLMBase"]},
        ],
    },
    {
        "feature_group": "D-存储抽象与实体",
        "feature": "entity-linking",
        "title": "内建实体链接（原图记忆）",
        "page_file": "d02-entity-linking.md",
        "boundary": "负责在独立集合中维护实体到记忆的二分链接并参与检索加权；"
                    "不负责外部图数据库、不负责事实抽取。",
        "refs": [
            {"path": "mem0/memory/main.py",
             "symbols": ["entity_store", "_upsert_entity", "_normalize_entity_text",
                         "_remove_memory_from_entity_store", "_link_entities_for_memory"]},
            {"path": "mem0/utils/entity_extraction.py",
             "symbols": ["extract_entities", "extract_entities_batch", "_EntityCandidate"]},
        ],
    },

    # ============ E-审计与工程护栏 ============
    {
        "feature_group": "E-审计与工程护栏",
        "feature": "history-audit",
        "title": "历史审计与消息滚动",
        "page_file": "e01-history-audit.md",
        "boundary": "负责用 SQLite 记录 ADD/UPDATE/DELETE 事件与会话最近消息；"
                    "不负责向量库、不负责评分。",
        "refs": [
            {"path": "mem0/memory/storage.py",
             "symbols": ["SQLiteManager", "add_history", "batch_add_history", "get_history", "save_messages"]},
            {"path": "mem0/memory/main.py", "symbols": ["history", "_update_memory", "_delete_memory"]},
        ],
    },
    {
        "feature_group": "E-审计与工程护栏",
        "feature": "notices-telemetry",
        "title": "用量提示与遥测护栏",
        "page_file": "e02-notices-telemetry.md",
        "boundary": "负责按配额采样展示首次/阈值/性能提示并做脱敏事件上报；"
                    "不负责记忆正确性、不负责排序。",
        "refs": [
            {"path": "mem0/memory/notices.py",
             "symbols": ["display_first_run_notice", "detect_scale_threshold_from_top_k",
                         "_evaluate_notice_flags"]},
            {"path": "mem0/memory/telemetry.py",
             "symbols": ["capture_event", "AnonymousTelemetry", "_sampling_before_send"]},
            {"path": "mem0/memory/main.py", "symbols": ["_SENSITIVE_FIELDS_EXACT", "_is_sensitive_field"]},
        ],
    },
]
