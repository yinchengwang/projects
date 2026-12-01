# -*- coding: utf-8 -*-
"""R2R 机制清单（wiki 生产项目：SciPhi-AI/R2R）。

盘点范围：全仓 307 个源码文件、88,642 行
（`py/` 273 文件/79,692 行、`js/` 32 文件/8,806 行、`services/` 2 文件/144 行）。
`py/` 主要分区：`core/main/` 20,136 行/37 文件、`core/providers/` 18,393 行/55 文件、
`tests/` 15,481 行/39 文件、`sdk/` 约 7,600 行/25 文件、
`core/parsers/` 3,270 行/32 文件、`shared/abstractions/` 2,400 行/11 文件。
`py/migrations/`、`docs/`、`js/`、`py/tests/` 不建页。

R2R 是「生产级 RAG 平台」：**把 RAG 的每一层都做成一个可替换的 Provider**
（数据库/嵌入/LLM/摄取/编排/认证/文件/邮件/调度），
再由 `R2RProviderFactory` 统一装配，`R2RBuilder` 装配 Service 与 Router。

**独有机制面之一：摄取与检索双栈。** 摄取端是 `R2RIngestionProvider`
的解析器注册表 + 切分策略；检索端是 `PostgresChunksHandler` 的
「pgvector 语义检索 + tsvector 全文检索 + RRF 融合」，并且对 INT1 量化做
「二值粗排 20 倍候选 → 原始向量精排」两阶段。

**独有机制面之二：Hatchet 工作流编排。** 摄取、图构建都是 `@workflow` /
`@step` / `@failure` 装饰出来的 durable workflow，
`concurrency()` 按用户或集合 id 做 GROUP_ROUND_ROBIN 限流。

**独有机制面之三：CitationTracker 的流式引用去重。**
`extract_citations` 用 `[A-Za-z0-9]{7,8}` 抽短 ID，
`is_new_span` 同时「检查并标记」引用跨度，避免 SSE 分块重复发射。

源码锚点：`r2r@9c5a94d`（`.cache/repos/r2r`，完整 commit
`9c5a94d151f90876bd7eb860f300a8fd662dc481`）。
"""

GROUP_ORDER = [
    "A-装配与配置",
    "B-摄取与切分",
    "C-编排与存储检索",
    "D-检索策略与生成",
    "E-图与智能体",
]

MECHANISM_SPECS = [
    # ============ A-装配与配置 ============
    {
        "feature_group": "A-装配与配置",
        "feature": "provider-factory",
        "title": "提供者工厂与应用装配",
        "page_file": "a01-provider-factory.md",
        "boundary": "负责把配置翻译成 provider 实例并装配 Services/Routers；"
                    "不负责单个 provider 内部业务逻辑。",
        "refs": [
            {"path": "py/core/main/assembly/factory.py",
             "symbols": ["R2RProviderFactory", "create_providers", "create_ingestion_provider"]},
            {"path": "py/core/main/assembly/builder.py",
             "symbols": ["R2RBuilder", "_create_services"]},
        ],
    },
    {
        "feature_group": "A-装配与配置",
        "feature": "provider-config",
        "title": "配置基类与同步异步元编程",
        "page_file": "a02-provider-config.md",
        "boundary": "负责配置字段过滤/额外字段归集与同步方法自动生成；"
                    "不负责 provider 实例化。",
        "refs": [
            {"path": "py/core/base/providers/base.py",
             "symbols": ["Provider", "ProviderConfig", "InnerConfig", "supported_providers"]},
            {"path": "py/shared/abstractions/base.py",
             "symbols": ["R2RSerializable", "AsyncSyncMeta", "syncable"]},
        ],
    },

    # ============ B-摄取与切分 ============
    {
        "feature_group": "B-摄取与切分",
        "feature": "ingestion-parser",
        "title": "多格式解析器注册表",
        "page_file": "b01-ingestion-parser.md",
        "boundary": "负责按文档类型选择解析器并产出 DocumentChunk；"
                    "不负责工作流调度、不负责存储。",
        "refs": [
            {"path": "py/core/providers/ingestion/r2r/base.py",
             "symbols": ["R2RIngestionProvider", "DEFAULT_PARSERS", "EXTRA_PARSERS", "parse"]},
            {"path": "py/core/base/parsers/base_parser.py",
             "symbols": ["AsyncParser"]},
        ],
    },
    {
        "feature_group": "B-摄取与切分",
        "feature": "chunking-splitter",
        "title": "可覆盖的切分策略",
        "page_file": "b02-chunking-splitter.md",
        "boundary": "负责按策略构建 TextSplitter 并切分文本；"
                    "不负责解析文件、不负责生成 chunk ID 之外的元数据。",
        "refs": [
            {"path": "py/core/providers/ingestion/r2r/base.py",
             "symbols": ["R2RIngestionConfig", "_build_text_splitter", "chunk"]},
            {"path": "py/shared/abstractions/vector.py",
             "symbols": ["IndexMeasure", "VectorQuantizationSettings"]},
        ],
    },

    # ============ C-编排与存储检索 ============
    {
        "feature_group": "C-编排与存储检索",
        "feature": "orchestration-workflow",
        "title": "Hatchet 工作流编排",
        "page_file": "c01-orchestration-workflow.md",
        "boundary": "负责把摄取步骤声明成 durable workflow 并处理失败状态；"
                    "不负责单步业务实现之外的算法。",
        "refs": [
            {"path": "py/core/main/orchestration/hatchet/ingestion_workflow.py",
             "symbols": ["HatchetIngestFilesWorkflow", "hatchet_ingestion_factory", "on_failure"]},
            {"path": "py/core/providers/orchestration/hatchet.py",
             "symbols": ["HatchetOrchestrationProvider", "register_workflows"]},
        ],
    },
    {
        "feature_group": "C-编排与存储检索",
        "feature": "hybrid-search",
        "title": "混合检索与量化索引",
        "page_file": "c02-hybrid-search.md",
        "boundary": "负责在 PostgreSQL 上做语义+全文融合与索引维护；"
                    "不负责查询改写、不负责 LLM 生成。",
        "refs": [
            {"path": "py/core/providers/database/chunks.py",
             "symbols": ["PostgresChunksHandler", "hybrid_search", "HybridSearchIntermediateResult", "quantize_vector_to_binary", "create_index"]},
            {"path": "py/core/providers/database/base.py",
             "symbols": ["SemaphoreConnectionPool", "PostgresConnectionManager"]},
        ],
    },

    # ============ D-检索策略与生成 ============
    {
        "feature_group": "D-检索策略与生成",
        "feature": "search-strategy",
        "title": "三路检索策略与 RRF 融合",
        "page_file": "d01-search-strategy.md",
        "boundary": "负责按 search_strategy 分派 basic/hyde/rag_fusion 并融合结果；"
                    "不负责底层 SQL、不负责生成回答。",
        "refs": [
            {"path": "py/core/main/services/retrieval_service.py",
             "symbols": ["RetrievalService", "_basic_search", "_rag_fusion_search", "_reciprocal_rank_fusion_chunks"]},
            {"path": "py/shared/abstractions/search.py",
             "symbols": ["AggregateSearchResult", "ChunkSearchResult"]},
        ],
    },
    {
        "feature_group": "D-检索策略与生成",
        "feature": "rag-generation",
        "title": "引用感知的流式 RAG",
        "page_file": "d02-rag-generation.md",
        "boundary": "负责把检索结果组织成提示词并生成带引用的回答/SSE 流；"
                    "不负责检索策略、不负责向量存储。",
        "refs": [
            {"path": "py/core/main/services/retrieval_service.py",
             "symbols": ["rag", "SearchResultsCollector"]},
            {"path": "py/core/utils/__init__.py",
             "symbols": ["CitationTracker", "extract_citations", "find_new_citation_spans"]},
        ],
    },

    # ============ E-图与智能体 ============
    {
        "feature_group": "E-图与智能体",
        "feature": "graph-workflow",
        "title": "图谱抽取与社区构建工作流",
        "page_file": "e01-graph-workflow.md",
        "boundary": "负责把实体/关系/社区构建拆成可重试的工作流；"
                    "不负责图数据库存储实现、不负责检索。",
        "refs": [
            {"path": "py/core/main/orchestration/hatchet/graph_workflow.py",
             "symbols": ["GraphExtractionWorkflow", "GraphClusteringWorkflow", "GraphDeduplicationWorkflow"]},
            {"path": "py/shared/abstractions/graph.py",
             "symbols": ["GraphExtraction", "GraphCreationSettings"]},
        ],
    },
    {
        "feature_group": "E-图与智能体",
        "feature": "agent-tool-registry",
        "title": "Agent 工具注册与上下文注入",
        "page_file": "e02-agent-tool-registry.md",
        "boundary": "负责发现/实例化工具并在 RAG agent 中按 token 预算裁剪工具结果；"
                    "不负责工具自身的业务逻辑。",
        "refs": [
            {"path": "py/core/base/agent/tools/registry.py",
             "symbols": ["ToolRegistry", "create_tool_instance"]},
            {"path": "py/core/agent/rag.py",
             "symbols": ["RAGAgentMixin", "R2RRAGAgent", "format_search_results_for_llm"]},
        ],
    },
]
