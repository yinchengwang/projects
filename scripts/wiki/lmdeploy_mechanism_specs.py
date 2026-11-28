# -*- coding: utf-8 -*-
"""lmdeploy 机制清单（阶段 2E 第三个项目）。

盘点范围：`lmdeploy/` 下 845 个 py 文件、约 19.3 万行。
`tests/`、`autotest/`、`benchmark/`、`docs/`、`eval/` 不建页。

lmdeploy 与 vllm / sglang 的差别是这个项目的全部信息量所在：

- **vllm 与 sglang 都是「一个引擎、一套后端」**——vllm 全是 PyTorch + 自研 kernel，
  sglang 也基本如此；
- **lmdeploy 是「两个引擎、一套 API」**：`turbomind/` 是自研的 C++/CUDA 引擎，
  `pytorch/` 是基于 PyTorch 的引擎，两套实现共用 `serve/` 的 API 层与模型定义。

这个「双引擎」设计是 lmdeploy 独有的：
**用 turbomind 拿生产性能，用 pytorch 拿开发灵活性与算子生态**，
而且**两边的模型权重、配置、请求语义完全一致**，所以可以按场景切换。

第二个特色是 lmdeploy 的**分层非常清晰**：
`engine/`（引擎与请求循环）、`backends/`（算子后端）、`paging/`（分页与调度）、
`kv_connector/`（KV 跨实例传输）、`spec_decode/`（投机解码）、
`serve/`（OpenAI 兼容 API 与响应解析）。

⚠️ lmdeploy 的后端体系用的是 **BuildSpec / Impl 二元结构**
（`AttentionBuildSpec` + `AttentionImpl`、`OpsBackend` + `BuildSpec`），
与 vllm 的「类继承」和 sglang 的「模块级常量字典」都不同。

源码锚点：`lmdeploy@d8273ae0`（`.cache/repos/lmdeploy`）。
"""

GROUP_ORDER = [
    "A-引擎与请求循环",
    "B-分页调度与状态",
    "C-算子后端",
    "D-KV 连接器与跨实例",
    "E-投机解码",
    "F-服务入口与响应解析",
]

MECHANISM_SPECS = [
    # ============ A-引擎与请求循环 ============
    {
        "feature_group": "A-引擎与请求循环",
        "feature": "engine",
        "title": "引擎门面",
        "page_file": "a01-engine.md",
        "boundary": "负责 Engine 门面：接收请求、驱动引擎循环、产出推理结果；"
                    "不负责单实例的资源管理（B 组）、不负责算子（C 组）。",
        "refs": [
            {"path": "lmdeploy/pytorch/engine/engine.py", "symbols": ["Engine", "InferOutput"]},
        ],
    },
    {
        "feature_group": "A-引擎与请求循环",
        "feature": "engine-loop",
        "title": "引擎循环",
        "page_file": "a02-engine-loop.md",
        "boundary": "负责引擎的批处理循环（收请求、排批、跑批、发结果）；"
                    "不负责分页策略（B 组）、不负责算子实现（C 组）。",
        "refs": [
            {"path": "lmdeploy/pytorch/engine/engine_loop.py",
             "symbols": ["EngineLoop", "EngineLoopConfig", "RunableEventAsync"]},
            {"path": "lmdeploy/pytorch/engine/engine_instance.py",
             "symbols": ["EngineInstance", "SharedStore"]},
        ],
    },
    {
        "feature_group": "A-引擎与请求循环",
        "feature": "input-process",
        "title": "输入预处理",
        "page_file": "a03-input-process.md",
        "boundary": "负责把原始请求变成模型可吃的输入（tokenize、模板、批处理）；"
                    "不负责采样（A 组其他页）、不负责 logits 处理。",
        "refs": [
            {"path": "lmdeploy/pytorch/engine/input_process.py",
             "symbols": ["BaseModelInputProcessor", "DefaultModelInputProcessor",
                         "PreprocessInputResult"]},
        ],
    },
    {
        "feature_group": "A-引擎与请求循环",
        "feature": "inputs-maker",
        "title": "前向输入构造",
        "page_file": "a04-inputs-maker.md",
        "boundary": "负责构造前向所需的一切张量与元数据（含长上下文分块）；"
                    "不负责批调度（A 组其他页）、不负责后端算子（C 组）。",
        "refs": [
            {"path": "lmdeploy/pytorch/engine/inputs_maker.py",
             "symbols": ["InputsMakerAsync", "LongContextChunker", "InputsMakerConfig"]},
        ],
    },
    {
        "feature_group": "A-引擎与请求循环",
        "feature": "logits-process",
        "title": "采样与 logits 处理",
        "page_file": "a05-logits-process.md",
        "boundary": "负责从 logits 到 token 的全过程（采样、惩罚、约束）；"
                    "不负责批调度、不负责后端采样算子。",
        "refs": [
            {"path": "lmdeploy/pytorch/engine/logits_process.py",
             "symbols": ["FusedLogitsProcessor", "SamplingInputs", "SamplingInputsDelta"]},
            {"path": "lmdeploy/pytorch/engine/guided_process.py",
             "symbols": ["GuidedDecodingManager"]},
        ],
    },

    # ============ B-分页调度与状态 ============
    {
        "feature_group": "B-分页调度与状态",
        "feature": "paging-scheduler",
        "title": "分页调度器",
        "page_file": "b01-paging-scheduler.md",
        "boundary": "负责分页的分配与回收（哪些 token 序列占哪些物理块）；"
                    "不负责批调度（A 组）、不负责 KV 跨实例传输（D 组）。",
        "refs": [
            {"path": "lmdeploy/pytorch/paging/scheduler.py",
             "symbols": ["Scheduler", "SchedulerOutput"]},
        ],
    },
    {
        "feature_group": "B-分页调度与状态",
        "feature": "state-manager",
        "title": "状态分配",
        "page_file": "b02-state-manager.md",
        "boundary": "负责请求状态（如 Mamba 类模型的状态槽位）的分配与回收；"
                    "不负责 KV 页分配、不负责跨实例传输。",
        "refs": [
            {"path": "lmdeploy/pytorch/paging/state_manager.py",
             "symbols": ["StateManager", "StateAllocator", "build_state_manager"]},
        ],
    },

    # ============ C-算子后端 ============
    {
        "feature_group": "C-算子后端",
        "feature": "backend-spec",
        "title": "后端规格与实现",
        "page_file": "c01-backend-spec.md",
        "boundary": "负责「BuildSpec（规格）+ Impl（实现）」这套后端抽象本身；"
                    "不负责具体算子（C 组其他页）、不负责引擎循环。",
        "refs": [
            {"path": "lmdeploy/pytorch/backends/base.py", "symbols": ["OpsBackend", "BuildSpec"]},
            {"path": "lmdeploy/pytorch/backends/selector.py",
             "symbols": ["get_backend", "init_backend"]},
        ],
    },
    {
        "feature_group": "C-算子后端",
        "feature": "attention-backend",
        "title": "注意力后端",
        "page_file": "c02-attention-backend.md",
        "boundary": "负责注意力这一层的规格与实现（含 v4 与分页两种形态）；"
                    "不负责后端抽象本身、���负责 MoE 与其他算子。",
        "refs": [
            {"path": "lmdeploy/pytorch/backends/attention.py",
             "symbols": ["AttentionMetadata", "AttentionImpl", "PagedAttentionBuildSpec"]},
            {"path": "lmdeploy/pytorch/backends/attention.py",
             "symbols": ["V4AttentionImpl", "V4AttentionBuildSpec", "V4AttentionMetadata"]},
        ],
    },
    {
        "feature_group": "C-算子后端",
        "feature": "graph-runner",
        "title": "CUDA 图运行器",
        "page_file": "c03-graph-runner.md",
        "boundary": "负责用 CUDA graph 消除前向的启动开销；"
                    "不负责注意力算子本身、不负责批调度。",
        "refs": [
            {"path": "lmdeploy/pytorch/backends/graph_runner.py",
             "symbols": ["GraphRunner", "GraphRunnerMeta"]},
        ],
    },

    # ============ D-KV 连接器与跨实例 ============
    {
        "feature_group": "D-KV 连接器与跨实例",
        "feature": "kv-connector",
        "title": "KV 连接器",
        "page_file": "d01-kv-connector.md",
        "boundary": "负责 KV cache 的跨实例保存与加载（把 KV 存到外部存储、按需取回）；"
                    "不负责本地分页（B 组）、不负责服务协议（F 组）。",
        "refs": [
            {"path": "lmdeploy/pytorch/kv_connector/base.py",
             "symbols": ["KVConnectorRole", "KVConnectorStepInput", "KVSaveBlockLease",
                         "KVConnectorOutput"]},
            {"path": "lmdeploy/pytorch/kv_connector/base.py",
             "symbols": ["KVCachePool", "KVLoadResult", "KVConnectorMetadata"]},
            {"path": "lmdeploy/pytorch/kv_connector/factory.py",
             "symbols": ["build_kv_connector", "prepare_kv_connector_config"]},
        ],
    },

    # ============ E-投机解码 ============
    {
        "feature_group": "E-投机解码",
        "feature": "spec-agent",
        "title": "投机解码代理",
        "page_file": "e01-spec-agent.md",
        "boundary": "负责草稿模型的调用与验证（生成 draft、比对、接受或拒绝）；"
                    "不负责采样参数（A 组）、不负责分页分配（B 组）。",
        "refs": [
            {"path": "lmdeploy/pytorch/spec_decode/spec_agent.py",
             "symbols": ["SpecModelAgent"]},
            {"path": "lmdeploy/pytorch/spec_decode/reject_sampler.py",
             "symbols": ["RejectionSampler"]},
        ],
    },

    # ============ F-服务入口与响应解析 ============
    {
        "feature_group": "F-服务入口与响应解析",
        "feature": "api-server",
        "title": "API 服务",
        "page_file": "f01-api-server.md",
        "boundary": "负责 HTTP 层（路由、并发限制、追踪中间件）；"
                    "不负责响应解析（F 组其他页）、不负责引擎循环。",
        "refs": [
            {"path": "lmdeploy/serve/openai/api_server.py",
             "symbols": ["APIServer", "ServerContext", "ConcurrencyLimitMiddleware"]},
        ],
    },
    {
        "feature_group": "F-服务入口与响应解析",
        "feature": "response-parser",
        "title": "响应解析器",
        "page_file": "f02-response-parser.md",
        "boundary": "负责把模型输出流解析成协议要求的结构（工具调用、推理内容、思维标签）；"
                    "不负责 API 路由、不负责引擎。",
        "refs": [
            {"path": "lmdeploy/serve/parsers/response_parser.py",
             "symbols": ["ResponseParser", "BaseResponseParser"]},
            {"path": "lmdeploy/serve/parsers/response_parser.py",
             "symbols": ["validate_parser_names", "normalize_chat_request"]},
        ],
    },
]
