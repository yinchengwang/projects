# -*- coding: utf-8 -*-
"""llama.cpp 机制清单（阶段 2E 第四个项目）。

盘点范围：`llama.cpp/` 下 877 个 C/C++ 文件、约 57 万行
（`ggml/src/` 44.1 万行、`src/` 7.3 万行、`common/` 3.7 万行）。

llama.cpp 与 vllm / sglang / lmdeploy 的差别是这个项目的全部信息量所在：

- **vllm、sglang、lmdeploy 都是「PyTorch 时代」的引擎**——它们用 Python 编排，
  用 PyTorch 张量表达中间结果，GPU kernel 多为自研或第三方；
- **llama.cpp 是「C/C++ 时代」的最后一个大型代表**——**整个计算栈从图构建到
  kernel 调度都在 C++ 里**，没有 Python 参与热路径。

这带来三组独有机制：

1. **GGML 张量库与计算图**（`ggml/`）——llama.cpp 的地基。**张量不是「有 shape 的
   数组」，而是「一块内存 + 一串维度 + 一个 op」**；**计算图是「手写的节点序列」，
   不是 autograd 追踪出来的**。
2. **多后端调度器**（`ggml_backend_sched`）——**同一个计算图要能在 CPU、CUDA、
   Metal、Vulkan、OpenCL 等后端上跑**，**调度器负责把图切成若干段，每段交给
   不同后端**，中间张量在设备间搬运。
3. **统一的内存抽象**（`llama_memory_i`）——**KV cache、循环状态（Mamba 等）、
   混合模型状态被统一成同一个接口**，**这是 2024 年 llama.cpp 最重要的架构演进**。

⚠️ llama.cpp 的 KV cache API 已从 `llama_kv_cache_seq_*` 统一改名为
`llama_memory_seq_*`（见 `include/llama.h`），机制页须以新名为准。

源码锚点：`llama.cpp@a43d06e`（`.cache/repos/llama.cpp`）。
"""

GROUP_ORDER = [
    "A-GGML 张量与计算图",
    "B-后端调度与内存分配",
    "C-模型装载与词表",
    "D-上下文与推理循环",
    "E-记忆抽象与 KV 缓存",
    "F-采样与对话模板",
]

MECHANISM_SPECS = [
    # ============ A-GGML 张量与计算图 ============
    {
        "feature_group": "A-GGML 张量与计算图",
        "feature": "tensor-graph",
        "title": "张量与计算图",
        "page_file": "a01-tensor-graph.md",
        "boundary": "负责 ggml 的张量表示与计算图结构（节点、依赖、任务划分）；"
                    "不负责后端调度（B 组）、不负责具体算子的设备实现。",
        "refs": [
            {"path": "ggml/src/ggml.c", "symbols": ["ggml_context", "ggml_tensor"]},
            {"path": "ggml/src/ggml-impl.h", "symbols": ["ggml_cgraph"]},
        ],
    },
    {
        "feature_group": "A-GGML 张量与计算图",
        "feature": "cpu-backend",
        "title": "CPU 后端与线程池",
        "page_file": "a02-cpu-backend.md",
        "boundary": "负责 CPU 后端的算子调度、线程划分与 SIMD 变体选择；"
                    "不负责跨后端调度（B 组）、不负责 CUDA kernel。",
        "refs": [
            {"path": "ggml/src/ggml-cpu/ggml-cpu.c", "symbols": ["ggml_graph_compute"]},
            {"path": "ggml/src/ggml-backend.cpp", "symbols": ["ggml_backend_sched"]},
        ],
    },

    # ============ B-后端调度与内存分配 ============
    {
        "feature_group": "B-后端调度与内存分配",
        "feature": "backend-sched",
        "title": "后端调度器",
        "page_file": "b01-backend-sched.md",
        "boundary": "负责把一个计算图切成若干段并分配给不同后端，处理设备间搬运；"
                    "不负责单个后端内部的算子实现、不负责内存池的具体算法。",
        "refs": [
            {"path": "ggml/src/ggml-backend.cpp",
             "symbols": ["ggml_backend_sched", "ggml_backend_sched_split",
                         "ggml_backend_sched_alloc_splits",
                         "ggml_backend_sched_compute_splits"]},
        ],
    },
    {
        "feature_group": "B-后端调度与内存分配",
        "feature": "alloc-pool",
        "title": "内存分配与回收",
        "page_file": "b02-alloc-pool.md",
        "boundary": "负责张量内存的分配、重用与回收（分配器、动态分配器、图分配器）；"
                    "不负责后端选择、不负责 KV 缓存的块管理。",
        "refs": [
            {"path": "ggml/src/ggml-alloc.c",
             "symbols": ["ggml_backend_alloc_ctx_tensors", "ggml_dyn_tallocr", "ggml_tallocr"]},
            {"path": "ggml/src/ggml-alloc.c", "symbols": ["ggml_gallocr_new"]},
        ],
    },

    # ============ C-模型装载与词表 ============
    {
        "feature_group": "C-模型装载与词表",
        "feature": "model-loader",
        "title": "模型装载",
        "page_file": "c01-model-loader.md",
        "boundary": "负责从 GGUF 文件读出权重、量化类型与元信息，并映射到计算图张量；"
                    "不负责词表分词、不负责上下文构建。",
        "refs": [
            {"path": "src/llama-model-loader.cpp", "symbols": ["llama_model_loader"]},
            {"path": "src/llama.cpp", "symbols": ["llama_model_load_from_file_impl",
                                                  "llama_numa_init"]},
        ],
    },
    {
        "feature_group": "C-模型装载与词表",
        "feature": "vocab-tokenizer",
        "title": "词表与分词器",
        "page_file": "c02-vocab-tokenizer.md",
        "boundary": "负责词表加载、BPE / SPM / UGM 分词与 token ↔ 文本转换；"
                    "不负责采样、不负责提示词模板。",
        "refs": [
            {"path": "src/llama-vocab.cpp",
             "symbols": ["llama_vocab", "llama_tokenize", "llama_token_to_piece"]},
        ],
    },

    # ============ D-上下文与推理循环 ============
    {
        "feature_group": "D-上下文与推理循环",
        "feature": "context-params",
        "title": "上下文与参数",
        "page_file": "d01-context-params.md",
        "boundary": "负责上下文参数（批大小、KV 数量、线程数、numa 策略）与上下文的创建销毁；"
                    "不负责 KV 块的分配算法、不负责采样。",
        "refs": [
            {"path": "src/llama-context.cpp",
             "symbols": ["llama_context_default_params", "llama_get_memory"]},
            {"path": "src/llama-cparams.h", "symbols": ["llama_cparams"]},
        ],
    },
    {
        "feature_group": "D-上下文与推理循环",
        "feature": "batch",
        "title": "批处理结构",
        "page_file": "d02-batch.md",
        "boundary": "负责 llama_batch 的构造与「一次前向要算哪些 token」的描述；"
                    "不负责调度决策、不负责 KV 块分配。",
        "refs": [
            {"path": "src/llama-batch.cpp",
             "symbols": ["llama_batch", "llama_batch_init", "llama_batch_free",
                         "llama_batch_get_one"]},
            {"path": "include/llama.h", "symbols": ["llama_batch_ext_add_token",
                                                   "llama_batch_ext_add_seq"]},
        ],
    },

    # ============ E-记忆抽象与 KV 缓存 ============
    {
        "feature_group": "E-记忆抽象与 KV 缓存",
        "feature": "memory-abstraction",
        "title": "统一记忆抽象",
        "page_file": "e01-memory-abstraction.md",
        "boundary": "负责 llama_memory_i 这一统一接口（序列增删复制移位与分叉）；"
                    "不负责具体 KV 缓存的块分配、不负责循环状态的具体布局。",
        "refs": [
            {"path": "include/llama.h",
             "symbols": ["llama_memory_i", "llama_memory_seq_add", "llama_memory_seq_cp",
                         "llama_memory_seq_rm", "llama_memory_seq_div",
                         "llama_memory_seq_keep", "llama_memory_can_shift",
                         "llama_memory_clear"]},
        ],
    },
    {
        "feature_group": "E-记忆抽象与 KV 缓存",
        "feature": "kv-cache",
        "title": "KV 缓存实现",
        "page_file": "e02-kv-cache.md",
        "boundary": "负责 KV 缓存的物理块分配、单元格查找与统一 / 非统一两种模式；"
                    "不负责记忆接口本身、不负责上下文参数。",
        "refs": [
            {"path": "src/llama-kv-cache.cpp", "symbols": ["llama_kv_cache"]},
        ],
    },
    {
        "feature_group": "E-记忆抽象与 KV 缓存",
        "feature": "recurrent-memory",
        "title": "循环状态记忆",
        "page_file": "e03-recurrent-memory.md",
        "boundary": "负责 Mamba / RWKV 这类循环模型的状态存储与序列复制移位；"
                    "不负责统一记忆接口、不负责 KV 缓存。",
        "refs": [
            {"path": "src/llama-memory-recurrent.cpp", "symbols": ["llama_memory_recurrent"]},
            {"path": "src/llama-memory-hybrid.cpp", "symbols": ["llama_memory_hybrid"]},
        ],
    },

    # ============ F-采样与对话模板 ============
    {
        "feature_group": "F-采样与对话模板",
        "feature": "sampler",
        "title": "采样器链",
        "page_file": "f01-sampler.md",
        "boundary": "负责把 logits 变成 token 的采样器链（链式组合、各类采样器、接受机制）；"
                    "不负责模板、不负责 KV 缓存。",
        "refs": [
            {"path": "src/llama-sampler.cpp",
             "symbols": ["llama_sampler_chain_init", "llama_sampler_sample",
                         "llama_sampler_accept", "llama_sampler_apply"]},
        ],
    },
    {
        "feature_group": "F-采样与对话模板",
        "feature": "chat-template",
        "title": "对话模板",
        "page_file": "f02-chat-template.md",
        "boundary": "负责 chat template 加载与消息到提示词的渲染；"
                    "不负责分词、不负责采样。",
        "refs": [
            {"path": "common/chat.cpp",
             "symbols": ["common_chat_templates_init", "common_chat_msgs_parse_oaicompat"]},
        ],
    },
]
