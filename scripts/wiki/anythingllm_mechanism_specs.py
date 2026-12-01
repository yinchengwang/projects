# -*- coding: utf-8 -*-
"""anythingllm 机制清单（服务端 Node.js 侧，10 篇）。

盘点范围：`.cache/repos/anythingllm` 全仓 1301 个 JS/TS 文件、约 30.5 万行
（frontend 644 文件/15.14 万行、server 577 文件/13.74 万行、collector 76 文件/1.56 万行）。
本次只建 `server/` 前缀下的页：`server/utils/` 391 文件/8.97 万行、
`server/endpoints/` 48 文件/1.45 万行、`server/models/` 35 文件/0.92 万行、
`server/jobs/` 11 文件/0.19 万行。前端与 collector 不建页。

anythingllm 是「自带 RAG 与多用户工作区的私有知识聊天应用」，服务端采用
Express + Prisma + 可插拔向量库Provider的 Node.js 架构。主要机制面：

- **文档摄取与检索**：`TextSplitter` 把元数据头注入每个切块、限制切块上限；
  `VectorDatabase` 基类统一 10+ 家向量库接口，`PGVector` 还做表结构校验与 JSONB 清洗。
- **聊天编排与路由**：`streamChatWithWorkspace` 串起快捷指令、agent 分流、
  向量检索、来源回填与流式输出；`ModelRouterService` 用双层缓存 + 粘性路由
  把消息路由到不同模型。
- **Agent / 工具 / 后台**：`AgentHandler` 判定是否走 agent 并装配插件，
  `MCPCompatibilityLayer` 把 MCP server 的工具转成 agent 可调用函数，
  `BackgroundService` 把 cron 与子进程执行解耦并用数据库去重。

源码锚点：`anythingllm@b014470`（`.cache/repos/anythingllm`，
commit b01447009150507ae0cfd1304e3492fcaf2a92d8）。所有 refs 符号均经脚本逐条验证。
"""

GROUP_ORDER = [
    "A-文档摄取与切分",
    "B-向量存储与检索",
    "C-聊天与模型编排",
    "D-智能体与工具",
    "E-运行时与多用户",
]

MECHANISM_SPECS = [
    # ============ A-文档摄取与切分 ============
    {
        "feature_group": "A-文档摄取与切分",
        "feature": "text-splitter",
        "title": "带元数据头的切块器",
        "page_file": "a01-text-splitter.md",
        "boundary": "负责把文档切成带来源头的检索块并夹逼切块长度；"
                    "不负责读取文件、不负责向量化、不负责检索。",
        "refs": [
            {"path": "server/utils/TextSplitter/index.js",
             "symbols": ["TextSplitter", "RecursiveSplitter", "determineMaxChunkSize",
                         "buildHeaderMeta", "stringifyHeader", "splitText", "PLUCK_MAP"]},
        ],
    },
    {
        "feature_group": "A-文档摄取与切分",
        "feature": "pinned-documents",
        "title": "固定文档的 token 预置",
        "page_file": "a02-pinned-documents.md",
        "boundary": "负责从工作区固定文档里按 token 上限预置上下文；"
                    "不负责切块、不负责向量检索、不负责生成。",
        "refs": [
            {"path": "server/utils/DocumentManager/index.js",
             "symbols": ["DocumentManager", "pinnedDocuments", "pinnedDocs", "isWithin",
                         "documentsPath", "maxTokens"]},
        ],
    },

    # ============ B-向量存储与检索 ============
    {
        "feature_group": "B-向量存储与检索",
        "feature": "vector-db-interface",
        "title": "向量库提供者接口",
        "page_file": "b01-vector-db-interface.md",
        "boundary": "负责定义所有向量库后端必须实现的统一契约；"
                    "不负责任何具体数据库实现、不负责切块与生成。",
        "refs": [
            {"path": "server/utils/vectorDbProviders/base.js",
             "symbols": ["VectorDatabase", "connect", "heartbeat", "totalVectors",
                         "namespaceCount", "addDocumentToNamespace",
                         "performSimilaritySearch", "similarityResponse", "curateSources"]},
        ],
    },
    {
        "feature_group": "B-向量存储与检索",
        "feature": "pgvector",
        "title": "PGVector 提供者",
        "page_file": "b02-pgvector.md",
        "boundary": "负责 PGVector 后端的建表、结构校验、JSONB 清洗与相似度检索；"
                    "不负责其他向量库、不负责聊天编排。",
        "refs": [
            {"path": "server/utils/vectorDbProviders/pgvector/index.js",
             "symbols": ["PGVector", "validateExistingEmbeddingTableSchema",
                         "sanitizeForJsonb", "createTableSql", "validateConnection",
                         "performSimilaritySearch", "sanitizedMetadata", "operator", "tableName"]},
        ],
    },

    # ============ C-聊天与模型编排 ============
    {
        "feature_group": "C-聊天与模型编排",
        "feature": "chat-stream",
        "title": "工作区流式聊天编排",
        "page_file": "c01-chat-stream.md",
        "boundary": "负责把指令、agent、检索、来源回填与流式回答串成一条主流程；"
                    "不负责具体 LLM Provider 实现、不负责 agent 内部循环。",
        "refs": [
            {"path": "server/utils/chats/stream.js",
             "symbols": ["streamChatWithWorkspace", "VALID_CHAT_MODE", "resolveLLMConnector",
                         "grepCommand", "grepAgents", "fillSourceWindow", "compressMessages",
                         "abortConnectorOnClientDisconnect", "writeResponseChunk"]},
        ],
    },
    {
        "feature_group": "C-聊天与模型编排",
        "feature": "model-router",
        "title": "粘性模型路由",
        "page_file": "c02-model-router.md",
        "boundary": "负责按规则把消息路由到不同模型并用缓存保持会话一致性；"
                    "不负责模型供应商实现、不负责规则编辑 UI。",
        "refs": [
            {"path": "server/utils/router/index.js",
             "symbols": ["ModelRouterService", "resolveRouterForWorkspace", "getStickyRoute",
                         "setStickyRoute", "getCachedLLMResult", "setCachedLLMResult",
                         "shouldNotify", "invalidateRouter", "DEFAULT_STICKY_MS",
                         "LLM_NO_MATCH_COOLDOWN_MS", "routeCacheKey"]},
        ],
    },

    # ============ D-智能体与工具 ============
    {
        "feature_group": "D-智能体与工具",
        "feature": "agent-handler",
        "title": "Agent 调用处理器",
        "page_file": "d01-agent-handler.md",
        "boundary": "负责判定 agent 调用并装配 provider/插件/历史；"
                    "不负责向量检索主流程、不负责 MCP server 生命周期。",
        "refs": [
            {"path": "server/utils/agents/index.js",
             "symbols": ["AgentHandler", "isAgentInvocation", "checkSetup",
                         "WorkspaceAgentInvocation", "parseAgents",
                         "supportsNativeToolCalling", "aibitat"]},
        ],
    },
    {
        "feature_group": "D-智能体与工具",
        "feature": "mcp-tools",
        "title": "MCP 工具兼容层",
        "page_file": "d02-mcp-tools.md",
        "boundary": "负责把 MCP server 的工具转成 agent 可调用的函数；"
                    "不负责 agent 推理循环、不负责向量检索。",
        "refs": [
            {"path": "server/utils/MCP/index.js",
             "symbols": ["MCPCompatibilityLayer", "convertServerToolsToPlugins",
                         "isMCPServerReachable", "listAllMCPTools",
                         "JSONRPC_METHOD_NOT_FOUND", "activeMCPServers"]},
            {"path": "server/utils/MCP/hypervisor/index.js",
             "symbols": ["MCPHypervisor", "mcpServerConfigs", "bootMCPServers",
                         "StdioClientTransport", "SSEClientTransport",
                         "StreamableHTTPClientTransport"]},
        ],
    },

    # ============ E-运行时与多用户 ============
    {
        "feature_group": "E-运行时与多用户",
        "feature": "background-workers",
        "title": "后台任务与定时执行",
        "page_file": "e01-background-workers.md",
        "boundary": "负责定时/并发/子进程执行与运行记录去重；"
                    "不负责聊天主流程、不负责文档内容生成。",
        "refs": [
            {"path": "server/utils/BackgroundWorkers/index.js",
             "symbols": ["BackgroundService", "boot", "jobs", "enqueueScheduledJob",
                         "addScheduledJob", "removeScheduledJob", "syncScheduledJob",
                         "spawnWorker"]},
        ],
    },
    {
        "feature_group": "E-运行时与多用户",
        "feature": "user-auth",
        "title": "多用户与 API Key 鉴权",
        "page_file": "e02-user-auth.md",
        "boundary": "负责用户账号校验、敏感字段过滤与 API Key 生成；"
                    "不负责会话中间件、不负责工作区内容读写。",
        "refs": [
            {"path": "server/models/user.js",
             "symbols": ["User", "validations", "create", "filterFields",
                         "checkPasswordComplexity", "loggedChanges", "usernameRegex", "writable"]},
            {"path": "server/models/apiKeys.js",
             "symbols": ["ApiKey", "makeSecret", "create", "whereWithUser", "uuidAPIKey"]},
        ],
    },
]
