# -*- coding: utf-8 -*-
"""FastGPT 机制清单（wiki 生产项目）。

盘点范围：`.cache/repos/fastgpt` 整仓约 4296 个 ts/tsx/js 文件、72.3 万行；
聚焦服务端 `packages/service/core/`（540 文件 / 10.03 万行）、
`packages/service/common/`（224 文件 / 3.31 万行）与 `packages/dal/db/`（98 文件 / 1.23 万行）。
`projects/app/test`、`packages/service/test` 等测试目录与纯前端 UI 不建页。

FastGPT 是「知识库 + 可视化工作流 + Agent」的 AI 应用构建平台。它的价值不在单点
算法，而在**把 LLM、知识库、工具装配成可编排、可回滚、可计费的服务端运行时**：

- **第一个独有面是「有环 DAG 工作流队列」**：`WorkflowQueue` 用回调驱动、并发闸与
  Tarjan SCC + DFS 边分类识别循环，`dispatchWorkFlow` 用 `AsyncLocalStorage` 承载每层
  独立的运行控制，子工作流深度>20 直接熔断。
- **第二个独有面是「多后端向量库 + RRF 多路融合检索」**：`searchDatasetData` 把文本
  向量、全文、图片 caption、图片向量分路召回再按权重融合，rerank 只作用于文本侧；
  `vectorDB/controller` 在 pg/mongo/milvus/oceanbase/opengauss/seekdb 六后端间切换。
- **第三个独有面是「Agent Loop 与 DAL 双引擎」**：`runAgentLoopApplication` 做工具
  事件的可见性策略与内部目录过滤，`packages/dal` 用 `defineRepoToken` / `injectRepo`
  的惰性 Proxy 在 Mongo 与 OceanBase 之间做双引擎仓储解析。

源码锚点：`FastGPT@b19d7d6`（部分 git clone 的 HEAD；tarball 回退后
`.cache/repos/fastgpt` 实际 HEAD 为 `baaa28aeb`）。refs path 以 `packages/` 为前缀。
"""

GROUP_ORDER = [
    "A-工作流编排",
    "B-模型与推理",
    "C-知识与检索",
    "D-会话与智能体",
    "E-平台基础",
]

MECHANISM_SPECS = [
    # ============ A-工作流编排 ============
    {
        "feature_group": "A-工作流编排",
        "feature": "workflow-dispatch",
        "title": "工作流调度与分层上下文",
        "page_file": "a01-workflow-dispatch.md",
        "boundary": "负责工作流入口编排、停止信号、变量/文件上下文初始化与分层运行控制；"
                    "不负责具体节点执行与边的分组。",
        "refs": [
            {"path": "packages/service/core/workflow/dispatch/index.ts",
             "symbols": ["dispatchWorkFlow", "runWorkflow"]},
            {"path": "packages/service/core/workflow/dispatch/context/index.ts",
             "symbols": ["WorkflowContext", "runWithContext", "getWorkflowContext"]},
        ],
    },
    {
        "feature_group": "A-工作流编排",
        "feature": "dag-queue",
        "title": "有环 DAG 队列与循环识别",
        "page_file": "a02-dag-queue.md",
        "boundary": "负责节点并发调度、跳过传播与回边/环检测；"
                    "不负责入口初始化与模型调用。",
        "refs": [
            {"path": "packages/service/core/workflow/dispatch/queue.ts",
             "symbols": ["WorkflowQueue", "buildEdgeIndex", "checkNodeCanRun"]},
            {"path": "packages/service/core/workflow/utils/tarjan.ts",
             "symbols": ["findSCCs", "classifyEdgesByDFS", "isNodeInCycle", "getEdgeType"]},
        ],
    },

    # ============ B-模型与推理 ============
    {
        "feature_group": "B-模型与推理",
        "feature": "llm-request",
        "title": "LLM 统一请求与流式解析",
        "page_file": "b01-llm-request.md",
        "boundary": "负责内部 body 归一化、继续生成循环、流式/tool call 解析与请求详情落库；"
                    "不负责 provider 元数据与模型目录管理。",
        "refs": [
            {"path": "packages/service/core/ai/llm/request/createLLMResponse.ts",
             "symbols": ["createLLMResponse"]},
            {"path": "packages/service/core/ai/llm/request/response/stream.ts",
             "symbols": ["createStreamResponse"]},
        ],
    },
    {
        "feature_group": "B-模型与推理",
        "feature": "model-provider",
        "title": "模型目录与 Provider 路由",
        "page_file": "b02-model-provider.md",
        "boundary": "负责模型文档到运行时模型的转换与 provider 元数据缓存；"
                    "不负责单次请求发起与向量化。",
        "refs": [
            {"path": "packages/service/core/ai/model/runtime.ts",
             "symbols": ["formatDbModelToRuntimeModel"]},
            {"path": "packages/service/core/ai/model/provider/controller.ts",
             "symbols": ["preloadModelProviders", "getModelProvider"]},
        ],
    },

    # ============ C-知识与检索 ============
    {
        "feature_group": "C-知识与检索",
        "feature": "dataset-search",
        "title": "知识库多路召回与融合精排",
        "page_file": "c01-dataset-search.md",
        "boundary": "负责 query 扩展、文本/图片多召回、加权融合、rerank 与预算裁剪；"
                    "不负责向量库的物理存储与 embedding 请求。",
        "refs": [
            {"path": "packages/service/core/dataset/search/index.ts",
             "symbols": ["defaultSearchDatasetData"]},
            {"path": "packages/service/core/dataset/search/defaultRecall/index.ts",
             "symbols": ["searchDatasetData"]},
        ],
    },
    {
        "feature_group": "C-知识与检索",
        "feature": "vector-store",
        "title": "多后端向量库适配",
        "page_file": "c02-vector-store.md",
        "boundary": "负责六种向量后端的统一 CRUD、并发额度与计数缓存；"
                    "不负责召回结果的融合排序与训练编排。",
        "refs": [
            {"path": "packages/service/common/vectorDB/controller.ts",
             "symbols": ["getVectorObj", "recallFromVectorStore", "insertDatasetDataVector"]},
            {"path": "packages/service/core/ai/embedding/index.ts",
             "symbols": ["getVectors"]},
        ],
    },

    # ============ D-会话与智能体 ============
    {
        "feature_group": "D-会话与智能体",
        "feature": "chat-context",
        "title": "会话历史与上下文裁剪",
        "page_file": "d01-chat-context.md",
        "boundary": "负责 Mongo 历史分页/恢复、内部字段脱敏与发给 LLM 的消息裁剪；"
                    "不负责向量检索与工具执行。",
        "refs": [
            {"path": "packages/service/core/chat/controller.ts",
             "symbols": ["getChatItems"]},
            {"path": "packages/service/core/workflow/dispatch/ai/chat/chatMessages.ts",
             "symbols": ["getChatMessages"]},
            {"path": "packages/service/core/workflow/dispatch/ai/chat/dispatchChatCompletion.ts",
             "symbols": ["dispatchChatCompletion"]},
        ],
    },
    {
        "feature_group": "D-会话与智能体",
        "feature": "agent-loop",
        "title": "Agent 循环与工具可见性",
        "page_file": "d02-agent-loop.md",
        "boundary": "负责 Agent 循环的事件流、内部工具目录过滤与工具/MCP 节点展开；"
                    "不负责工作流队列调度与模型连接管理。",
        "refs": [
            {"path": "packages/service/core/ai/llm/agentLoop/application/run.ts",
             "symbols": ["runAgentLoopApplication"]},
            {"path": "packages/service/core/workflow/dispatch/ai/agentLoopCore/application/run.ts",
             "symbols": ["runAgentLoopCore"]},
            {"path": "packages/service/core/workflow/dispatch/utils/index.ts",
             "symbols": ["rewriteRuntimeWorkFlow", "getInlineMcpToolSetRuntimeNodes"]},
        ],
    },

    # ============ E-平台基础 ============
    {
        "feature_group": "E-平台基础",
        "feature": "dal-repository",
        "title": "双引擎 DAL 仓储与索引同步",
        "page_file": "e01-dal-repository.md",
        "boundary": "负责 Mongo/OceanBase 仓储惰性注入、集合声明约束与启动期索引同步；"
                    "不负责业务 ACL 计算与向量召回。",
        "refs": [
            {"path": "packages/dal/db/container.ts",
             "symbols": ["defineRepoToken", "injectRepo"]},
            {"path": "packages/dal/db/mongo/collection.ts",
             "symbols": ["defineMongoCollection"]},
            {"path": "packages/dal/db/mongo/indexSync.ts",
             "symbols": ["syncMongoCollectionIndexes"]},
        ],
    },
    {
        "feature_group": "E-平台基础",
        "feature": "permission",
        "title": "资源 ACL 与继承传播",
        "page_file": "e02-permission.md",
        "boundary": "负责团队/资源协作者权限的创建、继承合并与树形传播；"
                    "不负责登录鉴权与 DAL 仓储解析。",
        "refs": [
            {"path": "packages/service/support/permission/resourcePermissionService.ts",
             "symbols": ["syncResourceTreePermissions", "createResourcePermissions"]},
            {"path": "packages/service/support/permission/resourcePermissionPolicy.ts",
             "symbols": ["calculateInheritedResourceCollaborators", "mergeResourceCollaborators"]},
        ],
    },
]
