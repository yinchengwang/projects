# -*- coding: utf-8 -*-
"""ollama 机制清单（阶段 2E 第五个项目）。

盘点范围：`ollama/` 下 1179 个 Go 文件、约 40.7 万行
（`mlxrunner/` 约 9 万行、`cmd/launch/` 约 5 万行、`server/` 4.3 万行、
`model/parsers/` 2.3 万行、`model/renderers/` 2.2 万行）。

ollama 与 vllm / sglang / lmdeploy / llama.cpp 的差别是这个项目的全部信息量所在：

- **前四个都是「引擎」**——llama.cpp 是 C++ 的，vllm / sglang / lmdeploy 是 Python 的；
- **ollama 是「产品化的模型分发与运行平台」**——**它的核心不是「怎么算」，
  而是「怎么把模型跑起来并且让人用起来方便」**。

这个定位带来四组独有机制：

1. **llama-server 作为外部进程**（`llm/llama_server.go`）——**ollama 不自己实现推理，
   而是把 llama.cpp 编译成一个独立的 `llama-server` 进程来跑**。
   **调度器（`server/sched.go`）通过 HTTP 与之通信**。**这是「进程隔离 + HTTP 边界」
   的架构，与 sglang 的多进程 + IPC 呼应但边界画在 HTTP 上**。
2. **模型与层（blob）的分离存储**（`server/images.go`）——**模型是「manifest + 分层 blob」，
   相同层在多个模型间共享**。**这让「拉一个模型只下载差异部分」成为可能**。
3. **渲染器与解析器的分离**（`model/renderers/` 33 个 + `model/parsers/` 25 个）——
   **渲染器把请求变成提示词、解析器把输出变成结构**。**这是 llama.cpp
   那套「对话模板」的工业化版本，而且按厂商拆分得更细**。
4. **自包含的模型创建**（`server/create.go`）——**`ollama create` 可以从 GGUF、
   safetensors 甚至一张 Modelfile 里造出模型**。

源码锚点：`ollama@d227b7e2`（`.cache/repos/ollama`）。
"""

GROUP_ORDER = [
    "A-服务入口与请求路由",
    "B-调度与并发模型",
    "C-模型注册表与分层存储",
    "D-llama-server 进程与协议",
    "E-渲染器与解析器",
]

MECHANISM_SPECS = [
    # ============ A-服务入口与请求路由 ============
    {
        "feature_group": "A-服务入口与请求路由",
        "feature": "routes",
        "title": "HTTP 路由",
        "page_file": "a01-routes.md",
        "boundary": "负责 OpenAI 兼容与原生接口的路由、请求校验与响应封装；"
                    "不负责调度（B 组）、不负责提示词渲染（E 组）。",
        "refs": [
            {"path": "server/routes.go",
             "symbols": ["GenerateHandler", "ChatHandler", "EmbeddingsHandler", "runnerRef"]},
            {"path": "server/routes.go", "symbols": ["Scheduler", "modelCaches"]},
        ],
    },
    {
        "feature_group": "A-服务入口与请求路由",
        "feature": "prompt",
        "title": "提示词与分词",
        "page_file": "a02-prompt.md",
        "boundary": "负责提示词的分词、模板应用与 token 计数；"
                    "不负责生成、不负责模型调度。",
        "refs": [
            {"path": "server/prompt.go", "symbols": ["tokenizeFunc"]},
            {"path": "server/model_thinking.go", "symbols": ["modelCaches"]},
        ],
    },

    # ============ B-调度与并发模型 ============
    {
        "feature_group": "B-调度与并发模型",
        "feature": "scheduler",
        "title": "调度器",
        "page_file": "b01-scheduler.md",
        "boundary": "负责请求排队、并发 runner 的启停与负载分发；"
                    "不负责 HTTP 协议（A 组）、不负责模型存储（C 组）。",
        "refs": [
            {"path": "server/sched.go",
             "symbols": ["Scheduler", "LlmRequest", "runnerRef", "ByDurationAndName",
                         "loadedModel"]},
        ],
    },
    {
        "feature_group": "B-调度与并发模型",
        "feature": "runner",
        "title": "Runner 生命周期",
        "page_file": "b02-runner.md",
        "boundary": "负责单个推理进程的拉起、超时、退出与资源回收；"
                    "不负责请求排队策略、不负责 HTTP 层。",
        "refs": [
            {"path": "llm/llama_server.go",
             "symbols": ["llamaServerRunner", "llamaServerLaunchConfig", "ServerStatus"]},
            {"path": "llm/server.go", "symbols": ["LlamaServer", "LlamaServerConfig", "NewLlamaServer"]},
        ],
    },

    # ============ C-模型注册表与分层存储 ============
    {
        "feature_group": "C-模型注册表与分层存储",
        "feature": "images",
        "title": "模型注册表与分层",
        "page_file": "c01-images.md",
        "boundary": "负责模型清单（manifest）、层（blob）的组织与共享、模型解析；"
                    "不负责下载实现、不负责调度。",
        "refs": [
            {"path": "server/images.go", "symbols": ["GetModel", "Manifest", "registryOptions"]},
            {"path": "server/images.go", "symbols": ["templateCapabilitySource"]},
            {"path": "server/model_caches.go", "symbols": ["modelCaches"]},
        ],
    },
    {
        "feature_group": "C-模型注册表与分层存储",
        "feature": "create",
        "title": "模型创建",
        "page_file": "c02-create.md",
        "boundary": "负责从 GGUF / safetensors / Modelfile 造出可运行的模型清单；"
                    "不负责下载、不负责运行时调度。",
        "refs": [
            {"path": "server/create.go", "symbols": ["CreateHandler", "manifestListRequestError"]},
            {"path": "server/create_split_gguf.go", "symbols": ["modelLayer"]},
        ],
    },

    # ============ D-llama-server 进程与协议 ============
    {
        "feature_group": "D-llama-server 进程与协议",
        "feature": "llama-server",
        "title": "llama-server 协议",
        "page_file": "d01-llama-server.md",
        "boundary": "负责与外部 llama-server 进程之间的请求/响应转换与状态管理；"
                    "不负责模型存储、不负责多进程调度。",
        "refs": [
            {"path": "llm/llama_server.go",
             "symbols": ["llamaServerCompletionRequest", "llamaServerCompletionResponse",
                         "llamaServerChatRequest", "llamaServerChatResponse"]},
            {"path": "llm/llama_server.go",
             "symbols": ["llamaServerToolCallAccumulator", "llamaServerTimings",
                         "llamaServerApplyTemplateResponse", "Grammar"]},
        ],
    },
    {
        "feature_group": "D-llama-server 进程与协议",
        "feature": "binary-and-gbnf",
        "title": "二进制定位与 GBNF",
        "page_file": "d02-binary-and-gbnf.md",
        "boundary": "负责定位 llama.cpp 可执行文件与准备 GBNF 语法约束；"
                    "不负责请求协议、不负责调度。",
        "refs": [
            {"path": "llm/llama_binary.go", "symbols": ["llamaCppBinarySearch"]},
            {"path": "llm/gbnf.go", "symbols": ["closingAutomaton"]},
        ],
    },

    # ============ E-渲染器与解析器 ============
    {
        "feature_group": "E-渲染器与解析器",
        "feature": "renderers",
        "title": "提示词渲染器",
        "page_file": "e01-renderers.md",
        "boundary": "负责把结构化请求渲染成模型能吃的提示词（含图像标签、音频、多模态）；"
                    "不负责输出解析、不负责调度。",
        "refs": [
            {"path": "model/renderers/renderer.go",
             "symbols": ["Renderer", "Register", "RenderWithRenderer", "LeadingBOSForRenderer"]},
            {"path": "model/renderers/image_tags.go", "symbols": ["renderContentWithImageTags"]},
        ],
    },
    {
        "feature_group": "E-渲染器与解析器",
        "feature": "parsers",
        "title": "输出解析器",
        "page_file": "e02-parsers.md",
        "boundary": "负责把模型输出流解析成工具调用、推理内容等结构；"
                    "不负责提示词渲染、不负责调度。",
        "refs": [
            {"path": "model/parsers/parsers.go",
             "symbols": ["Parser", "ParserRegistry", "ParserConstructor", "PassthroughParser"]},
            {"path": "model/parsers/deepseek3.go",
             "symbols": ["DeepSeek3Parser", "DeepSeek3ParserState", "parseEvents"]},
        ],
    },
]
