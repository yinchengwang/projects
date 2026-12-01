# -*- coding: utf-8 -*-
"""private-gpt 机制清单（wiki 机制页生产）。

盘点范围：`private_gpt/` 下 715 个 py 文件、104951 行
（`components/` 495 文件/68525 行、`server/` 89 文件/16280 行、
`events/` 23 文件/3502 行、`observability/` 10 文件/3125 行、
`settings/` 4 文件/2866 行、`chat/` 6 文件/2300 行）。

private-gpt 是一个「本地优先、可自托管的企业级 RAG/agent 平台」：所有模型
（LLM、embedding、reranker）都通过统一配置在本地或兼容端点上运行，且把整条
「文档 → 节点 → 向量索引 → 检索 → 引用生成 → 工具执行」链路都做成可替换的
组件并用 `injector` 单例装配。

**独有机制面之一：多 reader 链式回退 + 页面质量闸门。** `ParseComponent._try_readers`
按扩展名逐个尝试 reader（`_next_reader` 取下一个），`page_quality.py` 用 markdown
正则识别「被 Cut 成表格的正文 / 空单元格图表 / 粘连小数」等抽取失败特征——
「坏抽取要在进入索引前被检测」而不是把垃圾向量写进库。

**独有机制面之二：配置即运行时真相 + 多 profile 合并。** `settings_loader.py`
把 `settings.yaml` / `settings.override.yaml` / `PGPT_PROFILES` / 测试 profile
按顺序 deep_update，还支持从 `PGPT_MODELS_*` 环境变量发现模型、`PGPT_OBSERVABILITY_EXPORTERS_*`
发现导出器；`di.py` 把 injector 绑到 asyncio loop 而非简单全局，fork 后显式丢弃继承引用。

**独有机制面之三：引用是「原文 token + 短 ID + 流式增量解析」。**
`extract_citations_by_original_text` 用 `[SHORT_ID]` 原文标记解析引用，
`process_citations` 在 SSE 每个 TextDelta / ThinkingDelta 上增量抽取并去重——
「引用随流式输出同步生成」而非结束后再补。

**独有机制面之四：agent 工具的双调度器 + 只读技能挂载。** `ToolSchedulerFactory`
在 `LocalToolScheduler`（进程内）与 `CeleryToolScheduler`（任务队列）间切换；
`SkillLoader` 把技能版本解析成 `access="ro"` 的 `Mount` 并带 `UriSource.fetch_ref`
以便调度器 JSON 往返后仍能重新水合。

源码锚点：`private-gpt@16d9071`（`.cache/repos/private-gpt`）。
"""

GROUP_ORDER = [
    "A-摄取与切分",
    "B-索引与存储",
    "C-模型与配置",
    "D-引用与记忆",
    "E-工具与执行",
]

MECHANISM_SPECS = [
    # ============ A-摄取与切分 ============
    {
        "feature_group": "A-摄取与切分",
        "feature": "reader-fallback",
        "title": "多读取器链式回退",
        "page_file": "a01-reader-fallback.md",
        "boundary": "负责按扩展名尝试 reader 链并对抽取失败做质量闸门；"
                    "不负责切句、不负责向量化。",
        "refs": [
            {"path": "private_gpt/components/ingest/parse_component.py",
             "symbols": ["ParseComponent", "FileParseResult", "_try_readers",
                         "_next_reader", "_resolve_reader", "load_and_validate_file",
                         "file_to_nodes"]},
            {"path": "private_gpt/components/ingest/ingest_helper.py",
             "symbols": ["IngestionHelper", "validate_file_info", "_REJECTED_EXTENSIONS"]},
            {"path": "private_gpt/components/ingest/page_quality.py",
             "symbols": ["QualityFilter", "evaluate_document_quality",
                         "is_broken_table", "has_glued_numbers"]},
        ],
    },
    {
        "feature_group": "A-摄取与切分",
        "feature": "sentence-window",
        "title": "句子窗口与结构树切分",
        "page_file": "a02-sentence-window.md",
        "boundary": "负责把结构化文档树切成句子级 ChunkNode 并保留树关系；"
                    "不负责读取文件、不负责检索。",
        "refs": [
            {"path": "private_gpt/components/ingest/transformations/sentence_tree_node_parser.py",
             "symbols": ["SentenceTreeNodeParser", "TokenTextSplitterWithoutStripping",
                         "DEFAULT_WINDOW_SIZE", "DEFAULT_WINDOW_METADATA_KEY",
                         "DEFAULT_OG_TEXT_METADATA_KEY",
                         "split_by_sentence_tokenizer_internal", "contains_arabic",
                         "_parse_nodes"]},
            {"path": "private_gpt/components/ingest/transformations/markdown_to_tree_transform.py",
             "symbols": ["MarkdownTreeNodeParser", "_find_parent_for_level",
                         "_parse_table"]},
        ],
    },

    # ============ B-索引与存储 ============
    {
        "feature_group": "B-索引与存储",
        "feature": "vector-store-factory",
        "title": "向量存储工厂与多租户过滤",
        "page_file": "b01-vector-store-factory.md",
        "boundary": "负责把配置里的数据库名解析成向量存储工厂并合成元数据过滤；"
                    "不负责切分、不负责模型调用。",
        "refs": [
            {"path": "private_gpt/components/vector_store/factory.py",
             "symbols": ["VectorStoreFactory", "register_vector_store", "_PROVIDERS",
                         "warm_up"]},
            {"path": "private_gpt/components/vector_store/vector_store_component.py",
             "symbols": ["VectorStoreComponent", "DEFAULT_COLLECTION",
                         "logical_multitenancy", "get_filters", "get_retriever"]},
        ],
    },
    {
        "feature_group": "B-索引与存储",
        "feature": "node-store-dedup",
        "title": "节点存储与哈希去重",
        "page_file": "b02-node-store-dedup.md",
        "boundary": "负责按文件哈希复用已摄取节点并在入库前写入 artifact/collection；"
                    "不负责解析文件、不负责生成回答。",
        "refs": [
            {"path": "private_gpt/components/node_store/node_store_component.py",
             "symbols": ["NodeStoreComponent", "_simple_index_store",
                         "_postgres_index_store", "register_index_store", "get_nodes",
                         "filtered_nodes"]},
            {"path": "private_gpt/components/ingest/ingest_component.py",
             "symbols": ["IngestComponent", "retrieve_ingested_nodes",
                         "parse_file_into_nodes", "transform_file_into_nodes"]},
        ],
    },

    # ============ C-模型与配置 ============
    {
        "feature_group": "C-模型与配置",
        "feature": "llm-registry",
        "title": "LLM 别名注册表",
        "page_file": "c01-llm-registry.md",
        "boundary": "负责把模型注册到名字与别名并支持去重枚举；"
                    "不负责模型发现、不负责生成管线。",
        "refs": [
            {"path": "private_gpt/components/llm/registry.py",
             "symbols": ["LLMRegistry", "LLMInstance", "register", "get_aliases",
                         "unregister", "filter"]},
            {"path": "private_gpt/components/llm/llm_component.py",
             "symbols": ["LLMComponent", "_initialize_models", "LLMFactoryRegistry"]},
        ],
    },
    {
        "feature_group": "C-模型与配置",
        "feature": "settings-profiles",
        "title": "多 Profile 配置与环境发现",
        "page_file": "c02-settings-profiles.md",
        "boundary": "负责合并多层 profile 配置并从环境变量发现模型/导出器；"
                    "不负责模型实例化、不负责请求路由。",
        "refs": [
            {"path": "private_gpt/settings/settings_loader.py",
             "symbols": ["active_profiles", "load_active_settings",
                         "load_settings_from_profile", "merge_settings",
                         "discover_models_from_environment",
                         "discover_exporters_from_environment"]},
            {"path": "private_gpt/di.py",
             "symbols": ["create_application_injector", "create_loop_injector",
                         "get_injector", "clean_global_injector", "_INJECTOR_KEY"]},
        ],
    },

    # ============ D-引用与记忆 ============
    {
        "feature_group": "D-引用与记忆",
        "feature": "streaming-citations",
        "title": "流式增量引用抽取",
        "page_file": "d01-streaming-citations.md",
        "boundary": "负责在 SSE 增量事件上抽取并去重引用；"
                    "不负责检索节点、不负责生成文本。",
        "refs": [
            {"path": "private_gpt/components/chat/processors/events/citations/citations.py",
             "symbols": ["process_citations", "RawContentBlockDeltaEvent", "TextDelta",
                         "ThinkingDelta", "extract_citations_by_original_text",
                         "citation_indices"]},
            {"path": "private_gpt/components/engines/citations/utils.py",
             "symbols": ["ORIGINAL_START_TOKEN", "ORIGINAL_END_TOKEN",
                         "SHORTER_ID_LENGTH", "generate_shorter_id",
                         "extract_citations_by_original_text"]},
        ],
    },
    {
        "feature_group": "D-引用与记忆",
        "feature": "memory-condensation",
        "title": "会话记忆压缩与裁剪",
        "page_file": "d02-memory-condensation.md",
        "boundary": "负责在 token 超限时压缩或裁剪历史并保留 system 消息；"
                    "不负责引用抽取、不负责工具执行。",
        "refs": [
            {"path": "private_gpt/components/chat/processors/chat_history/memory/tldr_processor.py",
             "symbols": ["condense_chat_history", "CondenseResponse",
                         "CACHE_CONDENSE_STRATEGY", "_byte_upper_bound",
                         "trim_to_last_tldr"]},
            {"path": "private_gpt/components/memory/trimming_memory.py",
             "symbols": ["TrimmingMemory", "TrimStrategy",
                         "DEFAULT_TOKEN_LIMIT_RATIO", "validate_memory"]},
        ],
    },

    # ============ E-工具与执行 ============
    {
        "feature_group": "E-工具与执行",
        "feature": "tool-scheduler",
        "title": "工具处理器管线与双调度器",
        "page_file": "e01-tool-scheduler.md",
        "boundary": "负责把内置工具注入请求并在本地/Celery 调度器间切换；"
                    "不负责业务工具实现、不负责模型调用。",
        "refs": [
            {"path": "private_gpt/components/tools/tool_pipeline.py",
             "symbols": ["ToolPipeline", "contextualize_internal_tools",
                         "_processors"]},
            {"path": "private_gpt/components/tools/tool_scheduler.py",
             "symbols": ["BaseToolScheduler", "LocalToolScheduler",
                         "CeleryToolScheduler", "register_tool_scheduler",
                         "TOOL_TASK_NAME"]},
        ],
    },
    {
        "feature_group": "E-工具与执行",
        "feature": "skill-mount",
        "title": "只读技能挂载与执行沙箱",
        "page_file": "e02-skill-mount.md",
        "boundary": "负责把技能版本解析成只读挂载点并管理沙箱会话；"
                    "不负责工具调度、不负责检索。",
        "refs": [
            {"path": "private_gpt/components/skills/services/skill_loader.py",
             "symbols": ["SkillLoader", "skill_directory_fetch", "mounts_for_versions",
                         "UriSource", "MountFile"]},
            {"path": "private_gpt/components/sandbox/sandbox_component.py",
             "symbols": ["SandboxComponent", "create_session",
                         "SandboxProviderRegistry"]},
        ],
    },
]
