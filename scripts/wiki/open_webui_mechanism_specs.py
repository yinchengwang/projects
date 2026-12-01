# -*- coding: utf-8 -*-
"""open-webui 机制清单（后端 Python 侧）。

盘点范围：`backend/open_webui/` 下 340 个 py 文件、约 12.39 万行
（`migrations/versions/` 76 文件、`utils/` 63 文件、`routers/` 38 文件、
`models/` 37 文件、`retrieval/web/` 34 文件、`retrieval/vector/dbs/` 15 文件）。
纯前端 `src/`（Svelte）不在机制页范围——真实机制集中在 Python 后端。

open-webui 是一个自托管的 LLM WebUI / 多用户 AI 网关。后端有三个独有机制面：

- **会话令牌的「服务端失效快照」**：JWT 里带 `session_stamp`，`is_valid_token`
  每次请求都把它和数据库里的 `auth.session_stamp` 对比，密码修改 / MFA 重置
  通过 `revoke_user_tokens` 改数据库即可让全部旧令牌立即失效，无需等待 exp；
- **Router Model 的三级路由**：`resolve_router_model` 先正则 pattern（永远赢），
  再 Decisions 语义打分（阈值 + 5 秒超时），最后按 strategy 选默认路由；
- **工具调用协议层净化**：`utils/tool_calling.py` 用 `parse_arguments` /
  `normalize_arguments` 把模型产出的「JSON/Python 字面量/双重编码」归一化成
  严格的 JSON 对象，`tool_repetition_error` 在两次同参失败后强制模型收尾。

源码锚点：`open-webui@926f826eaef6179c092a936eede6c7363e425975`（`.cache/repos/open-webui`）。
"""

GROUP_ORDER = [
    "A-认证与会话",
    "B-模型与路由",
    "C-检索与向量",
    "D-工具调用",
    "E-基础设施",
]

MECHANISM_SPECS = [
    # ============ A-认证与会话 ============
    {
        "feature_group": "A-认证与会话",
        "feature": "auth-session",
        "title": "JWT 会话与撤销",
        "page_file": "a01-auth-session.md",
        "boundary": "负责签发 JWT、按数据库快照校验会话、执行用户级撤销；"
                    "不负责密码学原语、不负责 MFA 挑战流程。",
        "refs": [
            {"path": "backend/open_webui/utils/auth.py",
             "symbols": ["get_current_user", "create_token", "is_valid_token", "get_current_user_by_api_key",
                         "revoke_user_tokens", "create_session_response"]},
        ],
    },
    {
        "feature_group": "A-认证与会话",
        "feature": "mfa",
        "title": "MFA 挑战链",
        "page_file": "a02-mfa.md",
        "boundary": "负责 TOTP 校验、挑战令牌与恢复码、登录前的 MFA 关卡；"
                    "不负责 JWT 签发、不负责 OAuth 提供方对接。",
        "refs": [
            {"path": "backend/open_webui/utils/mfa.py",
             "symbols": ["is_mfa_required", "matching_step", "verify_mfa_challenge",
                         "start_mfa_login", "cipher", "recovery_codes"]},
        ],
    },

    # ============ B-模型与路由 ============
    {
        "feature_group": "B-模型与路由",
        "feature": "model-registry",
        "title": "模型注册表聚合",
        "page_file": "b01-model-registry.md",
        "boundary": "负责把 Ollama/OpenAI/函数模型聚合成统一列表并应用访问控制；"
                    "不负责具体供应商 HTTP 调用、不负责聊天补全生成。",
        "refs": [
            {"path": "backend/open_webui/utils/models.py",
             "symbols": ["get_all_models", "get_all_base_models", "check_model_access",
                         "get_filtered_models", "publish_model_availability_events"]},
        ],
    },
    {
        "feature_group": "B-模型与路由",
        "feature": "router-model",
        "title": "路由模型决策",
        "page_file": "b02-router-model.md",
        "boundary": "负责把逻辑模型按 pattern/condition/default 解析成真实模型；"
                    "不负责供应商调用、不负责模型元数据聚合。",
        "refs": [
            {"path": "backend/open_webui/utils/router_models.py",
             "symbols": ["resolve_router_model", "score_routes_with_decisions",
                         "heal_router_models", "to_router_model", "match_route_with_pattern"]},
        ],
    },

    # ============ C-检索与向量 ============
    {
        "feature_group": "C-检索与向量",
        "feature": "vector-backend",
        "title": "向量库后端抽象",
        "page_file": "c01-vector-backend.md",
        "boundary": "负责定义向量库抽象接口与工厂选择（含 pgvector/多租户分支）；"
                    "不负责文档切分、不负责嵌入模型调用。",
        "refs": [
            {"path": "backend/open_webui/retrieval/vector/main.py",
             "symbols": ["VectorDBBase", "VectorItem", "SearchResult", "hybrid_search"]},
            {"path": "backend/open_webui/retrieval/vector/factory.py",
             "symbols": ["Vector", "get_vector_db_client", "VECTOR_DB_CLIENT"]},
        ],
    },
    {
        "feature_group": "C-检索与向量",
        "feature": "hybrid-ranking",
        "title": "混合检索融合",
        "page_file": "c02-hybrid-ranking.md",
        "boundary": "负责 RRF 风格融合向量与全文候选并规范化元数据过滤；"
                    "不负责向量库选择、不负责文档索引写入。",
        "refs": [
            {"path": "backend/open_webui/retrieval/vector/utils.py",
             "symbols": ["merge_hybrid_search_results", "process_metadata",
                         "metadata_matches_filter", "KEYS_TO_EXCLUDE"]},
        ],
    },

    # ============ D-工具调用 ============
    {
        "feature_group": "D-工具调用",
        "feature": "tool-calling",
        "title": "工具调用协议净化",
        "page_file": "d01-tool-calling.md",
        "boundary": "负责解析并归一化模型产出的工具参数、检测重复失败；"
                    "不负责工具执行、不负责工具权限审批。",
        "refs": [
            {"path": "backend/open_webui/utils/tool_calling.py",
             "symbols": ["parse_arguments", "normalize_arguments", "prepare_tool_call",
                         "tool_repetition_error", "recover_tool_calls", "add_tool_call_metadata"]},
        ],
    },
    {
        "feature_group": "D-工具调用",
        "feature": "tool-search",
        "title": "延迟工具发现",
        "page_file": "d02-tool-search.md",
        "boundary": "负责在大工具集下延迟加载工具定义并提供三种检索引擎；"
                    "不负责工具执行、不负责工具权限审批。",
        "refs": [
            {"path": "backend/open_webui/utils/tool_search.py",
             "symbols": ["apply_tool_search", "rank_deferred_tools", "select_deferred_tools",
                         "search_tools_with_decisions", "search_tools_with_embeddings"]},
        ],
    },

    # ============ E-基础设施 ============
    {
        "feature_group": "E-基础设施",
        "feature": "async-db",
        "title": "双引擎数据库层",
        "page_file": "e01-async-db.md",
        "boundary": "负责同步/异步双 SQLAlchemy 引擎、JSON 编解码与会话管理；"
                    "不负责业务表模型、不负责向量库。",
        "refs": [
            {"path": "backend/open_webui/internal/db.py",
             "symbols": ["get_async_db", "get_async_db_context", "JSONField",
                         "dumps_json_for_db", "_make_async_url", "RDSIAMTokenAuth"]},
        ],
    },
    {
        "feature_group": "E-基础设施",
        "feature": "storage-provider",
        "title": "文件存储提供者",
        "page_file": "e02-storage-provider.md",
        "boundary": "负责本地/S3/GCS/Azure 四种文件存储的统一接口；"
                    "不负责文件元数据业务、不负责上传权限。",
        "refs": [
            {"path": "backend/open_webui/storage/provider.py",
             "symbols": ["StorageProvider", "LocalStorageProvider", "S3StorageProvider",
                         "get_storage_provider", "GCSStorageProvider", "AzureStorageProvider"]},
        ],
    },
]
