# -*- coding: utf-8 -*-
"""Triton Inference Server 机制清单（阶段 2E 第七个项目）。

盘点范围：`src/` 下 C++ 约 1.85 万行（`http_server.cc` 5076、
`command_line_parser.cc` 2442、`tracer.cc` 1261、`sagemaker_server.cc` 1189、
`simple.cc` 1018、`multi_server.cc` 1012、`memory_alloc.cc` 980、
`shared_memory_manager.cc` 723、`main.cc` 588、`vertex_ai_server.cc` 376），
加上 `python/openai/openai_frontend/` 约 1.19 万行（`triton_engine.py` 1271、
`utils/triton.py` 736、`tool_call_parsers/` 876、`schemas/openai.py` 1015）。

Triton 与前六个项目的差别是这个项目的全部信息量所在：

- **vllm / sglang / lmdeploy 是「模型引擎」**——**自己实现推理**；
- **Triton 是「推理平台」**——**它不实现推理，而是把「推理后端」变成可插拔的模型**。

**Triton 的核心抽象是「model repository」**：**磁盘上一个目录，
每个子目录是一个模型，每个模型声明自己的后端（TensorRT / ONNX Runtime /
PyTorch / TensorFlow / Python 自定义 …）。** **Triton 自己只做四件事**：

1. **模型生命周期管理**（加载 / 卸载 / 按目录监听自动重载）；
2. **请求调度与批处理**（dynamic batcher、sequence batcher、model ensemble）；
3. **前后端协议**（HTTP / gRPC / OpenAI 兼容 Python 前端）；
4. **可观测性**（metrics、trace）。

**这与「引擎」是两种完全不同的抽象层次**——**引擎优化「一次前向多快」，
平台优化「多种模型怎么统一服务」**。

第二个独有面是 **C API 与 C++ 内部双层结构**：`src/` 只是薄壳，
真正的模型管理、调度、内存都在 `core` 库里（`TRITONSERVER_*` C API 那一套）。
**这与 llama.cpp 的「C API 边界」是同一形态**——**「核心用 C++ 写，
对外用稳定的 C ABI 暴露」**。

第三个独有面是 **OpenAI 兼容前端的完整实现**（`python/openai/`），
**包含按厂商拆分的工具调用解析器**（llama / mistral / 通用）——
**这与 TGI 的 `Heterogeneous*` 采样是同一类「方言差异要系统化处理」的问题**。

源码锚点：`triton-inference-server/server@5e29eea`（`.cache/repos/triton-server`）。
"""

GROUP_ORDER = [
    "A-服务启动与参数",
    "B-HTTP 与 gRPC 前端",
    "C-模型生命周期与调度",
    "D-内存与共享内存",
    "E-可观测性与 OpenAI 前端",
]

MECHANISM_SPECS = [
    # ============ A-服务启动与参数 ============
    {
        "feature_group": "A-服务启动与参数",
        "feature": "cli",
        "title": "启动参数",
        "page_file": "a01-cli.md",
        "boundary": "负责解析命令行与环境变量、构造服务器选项；"
                    "不负责请求处理、不负责模型加载细节。",
        "refs": [
            {"path": "src/command_line_parser.h",
             "symbols": ["TritonServerParameters", "TritonParser", "ParseException"]},
            {"path": "src/command_line_parser.cc",
             "symbols": ["TritonParser", "BuildTritonServerOptions", "CheckPortCollision"]},
        ],
    },
    {
        "feature_group": "A-服务启动与参数",
        "feature": "main",
        "title": "进程入口",
        "page_file": "a02-main.md",
        "boundary": "负责进程启动、信号处理、服务器实例的创建与运行；"
                    "不负责 HTTP 细节、不负责模型调度。",
        "refs": [
            {"path": "src/main.cc", "symbols": ["main", "TRITONSERVER_ServerNew"]},
            {"path": "src/simple.cc", "symbols": ["Create", "TRITONSERVER_ServerOptions"]},
        ],
    },

    # ============ B-HTTP 与 gRPC 前端 ============
    {
        "feature_group": "B-HTTP 与 gRPC 前端",
        "feature": "http",
        "title": "HTTP 前端",
        "page_file": "b01-http.md",
        "boundary": "负责 HTTP 端点的路由、请求解析与响应流式输出；"
                    "不负责模型内部执行、不负责批处理策略。",
        "refs": [
            {"path": "src/http_server.h",
             "symbols": ["HTTPServer", "HTTPAPIServer", "InferRequestClass", "AllocPayload",
                         "TritonOutput", "RequestReleasePayload"]},
            {"path": "src/http_server.cc", "symbols": ["HTTPAPIServer", "InferRequestClass"]},
        ],
    },
    {
        "feature_group": "B-HTTP 与 gRPC 前端",
        "feature": "grpc",
        "title": "gRPC 前端",
        "page_file": "b02-grpc.md",
        "boundary": "负责 gRPC 服务的接入、协议转换与共享内存区域管理；"
                    "不负责 HTTP、不负责模型内部。",
        "refs": [
            {"path": "src/grpc/grpc_server.h",
             "symbols": ["Server", "Create", "Options", "SslOptions", "KeepAliveOptions"]},
            {"path": "src/grpc/grpc_server.cc",
             "symbols": ["Server", "SharedMemoryManager", "TraceManager"]},
        ],
    },

    # ============ C-模型生命周期与调度 ============
    {
        "feature_group": "C-模型生命周期与调度",
        "feature": "simple-server",
        "title": "简单服务模式",
        "page_file": "c01-simple-server.md",
        "boundary": "负责单模型同步推理的服务装配；"
                    "不负责批处理、不负责前端协议。",
        "refs": [
            {"path": "src/simple.cc", "symbols": ["Create", "TRITONSERVER_ServerOptions"]},
            {"path": "src/multi_server.cc", "symbols": ["Create", "TRITONSERVER_ServerOptions"]},
        ],
    },
    {
        "feature_group": "C-模型生命周期与调度",
        "feature": "memory-alloc",
        "title": "内存分配",
        "page_file": "c02-memory-alloc.md",
        "boundary": "负责推理请求的缓冲区分配、复用与释放；"
                    "不负责共享内存区域、不负责模型权重。",
        "refs": [
            {"path": "src/memory_alloc.cc",
             "symbols": ["TRITONSERVER_ServerNew", "TRITONSERVER_ServerOptionsSetModelRepositoryPath"]},
        ],
    },

    # ============ D-内存与共享内存 ============
    {
        "feature_group": "D-内存与共享内存",
        "feature": "shared-memory",
        "title": "共享内存",
        "page_file": "d01-shared-memory.md",
        "boundary": "负责跨进程共享内存区域的创建、注册与状态管理；"
                    "不负责请求调度、不负责协议。",
        "refs": [
            {"path": "src/shared_memory_manager.h",
             "symbols": ["SharedMemoryManager", "SharedMemoryInfo", "CUDASharedMemoryInfo"]},
            {"path": "src/shared_memory_manager.cc", "symbols": ["SharedMemoryManager"]},
        ],
    },
    {
        "feature_group": "D-内存与共享内存",
        "feature": "common",
        "title": "公共定义",
        "page_file": "d02-common.md",
        "boundary": "汇集跨模块共用的类型、常量与辅助函数；"
                    "不实现具体机制。",
        "refs": [
            {"path": "src/common.h",
             "symbols": ["RETURN_IF_ERR", "RETURN_MSG_IF_ERR", "GOTO_IF_ERR", "FAIL",
                         "FAIL_IF_ERR", "THROW_IF_ERR", "IGNORE_ERR", "FAIL_IF_CUDA_ERR"]},
            {"path": "src/common.cc",
             "symbols": ["GetModelVersionFromString", "GetEnvironmentVariableOrDefault",
                         "ShapeToString", "GetElementCount", "DecodeBase64",
                         "ValidateSharedMemoryKey"]},
        ],
    },

    # ============ E-可观测性与 OpenAI 前端 ============
    {
        "feature_group": "E-可观测性与 OpenAI 前端",
        "feature": "tracer",
        "title": "链路追踪",
        "page_file": "e01-tracer.md",
        "boundary": "负责推理活动的埋点、采样与导出；"
                    "不负责请求处理、不负责指标统计。",
        "refs": [
            {"path": "src/tracer.h",
             "symbols": ["TraceManager", "TraceSetting", "TraceFile", "TraceStartOptions"]},
            {"path": "src/tracer.cc", "symbols": ["TraceSetting", "TraceFile"]},
        ],
    },
    {
        "feature_group": "E-可观测性与 OpenAI 前端",
        "feature": "openai-frontend",
        "title": "OpenAI 兼容前端",
        "page_file": "e02-openai-frontend.md",
        "boundary": "负责 OpenAI 兼容接口的请求转换、工具调用解析与流式返回；"
                    "不负责模型执行、不负责批处理。",
        "refs": [
            {"path": "python/openai/openai_frontend/engine/triton_engine.py",
             "symbols": ["TritonLLMEngine", "TritonAsyncResponseIterator",
                         "TritonModelMetadata"]},
            {"path": "python/openai/openai_frontend/engine/utils/tool_call_parsers/tool_call_parser.py",
             "symbols": ["ToolCallParser", "ToolParserManager"]},
            {"path": "python/openai/openai_frontend/engine/utils/tool_call_parsers/llama_tool_call_parser.py",
             "symbols": ["Llama3JsonToolParser"]},
        ],
    },
]
