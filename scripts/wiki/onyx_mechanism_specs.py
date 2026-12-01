# -*- coding: utf-8 -*-
"""onyx 机制清单（开源 Gen-AI / 企业搜索平台，Python 后端）。

盘点范围：`backend/` 下 2117 个 py 文件、约 48.05 万行。主体分布：
`onyx/connectors/`（393 文件 / 11.58 万行）、`onyx/db/`（142 / 6.96 万）、
`ee/onyx/`（296 / 5.12 万）、`alembic/versions/`（553 / 4.30 万）、
`onyx/server/`（89 / 2.99 万）、`onyx/background/`（114 / 2.46 万）、
`onyx/chat/`（32 / 1.70 万）、`onyx/llm/`（43 / 1.27 万）、
`onyx/document_index/`（23 / 1.02 万）、`onyx/indexing/`（25 / 7.25 千）、
`onyx/context/`（11 / 3.66 千）、`onyx/tools/`（3 / 2.70 千）。

onyx 的定位是「把公司里的每个知识源都接进来，索引成 chunk，再用混合检索
（关键词 + 向量）找回来，最后让 LLM 带着可点击的引用回答」。技术骨架是四段：
`connectors/`（拉文档）→ `indexing/`（切块 + 嵌入）→
`context/search/` + `document_index/`（检索与索引抽象）→ `chat/`（流式回答 + 引用）。

**第一个独有面是「连接器能力分层」**：`BaseConnector` 之下按拉取形态拆成
`LoadConnector`（全量）、`PollConnector`（按时间增量）、`SlimConnector`（只拉 ID）、
`SlimConnectorWithPermSync`（ID + 权限）、`CheckpointedConnector`（可续跑），
再由 `ConnectorRunner` 抹平成一条「批次 + 检查点 + 失败」的消费流。

**第二个独有面是「能力混入组成的索引接口」**：`DocumentIndex` 是八个
`abc.ABC`（`SchemaVerifiable` / `Indexable` / `Updatable` / `Deletable` /
`HybridCapable` / `IdRetrievalCapable` / `RandomCapable` / `ContentMatchCapable`）
的组合，而不是一个臃肿大类——实现方按真实能力继承。

**第三个独有面是「流式引用改写」**：`DynamicCitationProcessor` 在 LLM token 流里
识别 `[1]` / `[1,2]` / `【1】`，按 `CitationMode` 三态（`HYPERLINK` /
`KEEP_MARKERS` / `REMOVE`）改写，并用 `CodeFenceTracker` 跳过代码块内的方括号，
保证「边流边改写」时分块方式不影响输出。

源码锚点：`onyx@2ef7da5`（`.cache/repos/onyx`）。
"""

GROUP_ORDER = [
    "A-连接与接入",
    "B-索引与切块",
    "C-索引抽象与访问控制",
    "D-检索管线",
    "E-对话与引用",
]

MECHANISM_SPECS = [
    # ============ A-连接与接入 ============
    {
        "feature_group": "A-连接与接入",
        "feature": "connector-interface",
        "title": "连接器能力分层",
        "page_file": "a01-connector-interface.md",
        "boundary": "负责定义从外部知识源拉文档的抽象能力分层与注入钩子；"
                    "不负责批处理编排、不负责切块与索引。",
        "refs": [
            {"path": "backend/onyx/connectors/interfaces.py",
             "symbols": ["BaseConnector", "LoadConnector", "PollConnector",
                         "SlimConnector", "SlimConnectorWithPermSync",
                         "CheckpointedConnector", "OAuthConnector",
                         "parse_metadata", "normalize_url",
                         "build_dummy_checkpoint", "source_api_limiter",
                         "run_scoped_cache_factory", "raw_file_callback"]},
        ],
    },
    {
        "feature_group": "A-连接与接入",
        "feature": "connector-runner",
        "title": "连接器批次编排",
        "page_file": "a02-connector-runner.md",
        "boundary": "负责把多种连接器形态抹平成统一的「批次 + 检查点 + 失败」输出流；"
                    "不负责具体抓取、不负责写入索引。",
        "refs": [
            {"path": "backend/onyx/connectors/connector_runner.py",
             "symbols": ["ConnectorRunner", "CheckpointOutputWrapper",
                         "batched_doc_ids", "include_permissions", "_separate_batch"]},
        ],
    },

    # ============ B-索引与切块 ============
    {
        "feature_group": "B-索引与切块",
        "feature": "indexing-pipeline",
        "title": "索引批次流水线",
        "page_file": "b01-indexing-pipeline.md",
        "boundary": "负责单个文档批次的端到端索引（过滤、准备、切块、嵌入、写索引）；"
                    "不负责拉取文档、不负责检索。",
        "refs": [
            {"path": "backend/onyx/indexing/indexing_pipeline.py",
             "symbols": ["index_doc_batch", "run_indexing_pipeline",
                         "index_doc_batch_prepare", "embed_and_stream",
                         "filter_documents", "add_contextual_summaries",
                         "get_docs_to_update", "IndexingPipelineResult"]},
        ],
    },
    {
        "feature_group": "B-索引与切块",
        "feature": "chunker",
        "title": "句子切块与大块合并",
        "page_file": "b02-chunker.md",
        "boundary": "负责把文档正文切成可嵌入的 chunk 并注入标题与元数据前后缀；"
                    "不负责嵌入、不负责写索引。",
        "refs": [
            {"path": "backend/onyx/indexing/chunker.py",
             "symbols": ["Chunker", "generate_large_chunks", "CHUNK_OVERLAP",
                         "get_metadata_suffix_for_document_index",
                         "chunk_token_limit", "MAX_METADATA_PERCENTAGE"]},
        ],
    },

    # ============ C-索引抽象与访问控制 ============
    {
        "feature_group": "C-索引抽象与访问控制",
        "feature": "document-index",
        "title": "文档索引能力混入",
        "page_file": "c01-document-index.md",
        "boundary": "负责用能力混入组合出可插拔的文档索引接口并给出默认实现工厂；"
                    "不负责切块、不负责检索打分策略。",
        "refs": [
            {"path": "backend/onyx/document_index/interfaces.py",
             "symbols": ["DocumentIndex", "HybridCapable", "IdRetrievalCapable",
                         "TenantState", "IndexingMetadata",
                         "ContentMatchCapable", "RandomCapable"]},
            {"path": "backend/onyx/document_index/factory.py",
             "symbols": ["get_default_document_index",
                         "build_opensearch_document_index", "_build_tenant_state"]},
        ],
    },
    {
        "feature_group": "C-索引抽象与访问控制",
        "feature": "access-filters",
        "title": "访问控制过滤与读时审查",
        "page_file": "c02-access-filters.md",
        "boundary": "负责把用户身份编译成索引侧 ACL 与 cc-pair 过滤器，并在读路径上做二次审查；"
                    "不负责写入 ACL、不负责身份认证。",
        "refs": [
            {"path": "backend/onyx/context/search/preprocessing/access_filters.py",
             "symbols": ["build_access_filters_for_user", "UserAccessFilters",
                         "CCPairAccessFilter"]},
            {"path": "backend/onyx/access/access.py",
             "symbols": ["censor_chunks_for_user", "get_acl_for_user",
                         "get_access_for_documents", "PUBLIC_DOC_PAT"]},
        ],
    },

    # ============ D-检索管线 ============
    {
        "feature_group": "D-检索管线",
        "feature": "search-pipeline",
        "title": "检索入口与过滤器合成",
        "page_file": "d01-search-pipeline.md",
        "boundary": "负责把一次检索请求合成最终索引过滤器并把 chunk 合并成 section；"
                    "不负责混合打分、不负责答案生成。",
        "refs": [
            {"path": "backend/onyx/context/search/pipeline.py",
             "symbols": ["search_pipeline", "_build_index_filters",
                         "merge_individual_chunks", "apply_search_start_floor"]},
            {"path": "backend/onyx/context/search/models.py",
             "symbols": ["IndexFilters", "BaseFilters", "ChunkSearchRequest",
                         "ChunkIndexRequest", "InferenceChunk"]},
        ],
    },
    {
        "feature_group": "D-检索管线",
        "feature": "hybrid-retrieval",
        "title": "混合检索与结果归并",
        "page_file": "d02-hybrid-retrieval.md",
        "boundary": "负责在索引上并发跑混合/纯关键词检索并把多路结果按分数归并；"
                    "不负责过滤器语义、不负责上下文扩展。",
        "refs": [
            {"path": "backend/onyx/context/search/retrieval/search_runner.py",
             "symbols": ["search_chunks", "combine_retrieval_results",
                         "_embed_and_hybrid_search", "_keyword_search"]},
        ],
    },

    # ============ E-对话与引用 ============
    {
        "feature_group": "E-对话与引用",
        "feature": "citation-processor",
        "title": "流式引用改写",
        "page_file": "e01-citation-processor.md",
        "boundary": "负责在 LLM token 流里识别引用标记并按模式改写为超链接或删除；"
                    "不负责检索、不负责提示词拼装。",
        "refs": [
            {"path": "backend/onyx/chat/citation_processor.py",
             "symbols": ["DynamicCitationProcessor", "CodeFenceTracker",
                         "cited_documents", "citation_pattern",
                         "update_citation_mapping", "process_token",
                         "_process_segment"]},
        ],
    },
    {
        "feature_group": "E-对话与引用",
        "feature": "chat-turn-execution",
        "title": "对话轮次执行",
        "page_file": "e02-chat-turn-execution.md",
        "boundary": "负责把一次对话轮次从准备、流式发布到后台执行解耦并可重放；"
                    "不负责具体检索与工具实现、不负责引用改写。",
        "refs": [
            {"path": "backend/onyx/chat/execution.py",
             "symbols": ["ChatTurnExecution", "start_chat_turn",
                         "host_agent_work", "construct_chat_tools",
                         "root_response_resumes"]},
            {"path": "backend/onyx/chat/process_message.py",
             "symbols": ["prepare_chat_turn", "run_chat_turn",
                         "process_chat_query"]},
        ],
    },
]
