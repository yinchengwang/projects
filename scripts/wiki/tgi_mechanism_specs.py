# -*- coding: utf-8 -*-
"""TGI（text-generation-inference）机制清单（阶段 2E 第六个项目）。

盘点范围：`server/text_generation_server/` 下 143 个 py 文件、约 5.4 万行
（另有 `backends/gaudi/` 3.8 万行、`backends/neuron/` 2.1 千行）。

TGI 与 vllm / sglang / lmdeploy / llama.cpp / ollama 的差别是这个项目的全部信息量所在：

- **后四个都是「持续演进的现代引擎」**——vllm 有 V1 引擎、sglang 有 radix cache、
  llama.cpp 有统一记忆抽象、ollama 有分层存储；
- **TGI 是「单进程服务 + 简单调度」的老架构**——**没有 router、没有连续批、
  没有分页 KV、没有多进程执行器**。

**但正因为它简单，它把「服务端推理的最小完备形态」展示得很清楚**：
**一次请求进来 → 拼批 → 前向 → 采样 → 流式吐出去 → 结束条件判定**，
**全部在一个进程里**。**这份「简洁」本身是极高的学习价值**——
**它让人看清「现代引擎多出来的那些机制」到底解决了什么问题。**

第二个独有面是「多硬件后端」：`backends/gaudi/`（Intel Gaudi）与
`backends/neuron/`（AWS Inferentia）是**完整的服务器副本**，
**说明 TGI 的抽象层次划在「server 层之下、算子层之上」**——
**上层协议与调度完全复用，只换算子实现**。

第三个独有面是「HuggingFace 生态的深度绑定」：`flash_causal_lm.py` 2478 行
直接以 HF 的 `PreTrainedModel` 为基类，**模型定义完全来自 Transformers 库**。

⚠️ 注意：TGI 的 `router/` 已在 v3 中移除，**不存在** scheduler/worker 那一层。
**机制页不得引用不存在的符号。**

源码锚点：`text-generation-inference@b4adbf2`（`.cache/repos/text-generation-inference`）。
"""

GROUP_ORDER = [
    "A-服务入口与协议",
    "B-模型装载与分片",
    "C-注意力与分页缓存",
    "D-采样与停止条件",
    "E-量化与投机解码",
]

MECHANISM_SPECS = [
    # ============ A-服务入口与协议 ============
    {
        "feature_group": "A-服务入口与协议",
        "feature": "server",
        "title": "服务入口",
        "page_file": "a01-server.md",
        "boundary": "负责 HTTP/GRPC 服务入口、请求校验与响应流式输出；"
                    "不负责模型装载、不负责采样细节。",
        "refs": [
            {"path": "server/text_generation_server/server.py",
             "symbols": ["TextGenerationService", "serve", "SignalHandler"]},
        ],
    },
    {
        "feature_group": "A-服务入口与协议",
        "feature": "cli",
        "title": "命令行与配置",
        "page_file": "a02-cli.md",
        "boundary": "负责解析命令行参数、准备权重与量化、再启动服务；"
                    "不负责请求处理。",
        "refs": [
            {"path": "server/text_generation_server/cli.py",
             "symbols": ["serve", "download_weights", "quantize", "Quantization", "Dtype"]},
        ],
    },

    # ============ B-模型装载与分片 ============
    {
        "feature_group": "B-模型装载与分片",
        "feature": "weights",
        "title": "权重装载",
        "page_file": "b01-weights.md",
        "boundary": "负责从 HF 仓库取权重、分片加载、映射到模型层；"
                    "不负责量化本身、不负责分布式切分。",
        "refs": [
            {"path": "server/text_generation_server/utils/weights.py",
             "symbols": ["WeightsLoader", "Weight", "UnquantizedWeight",
                         "DefaultWeightsLoader", "Weights"]},
            {"path": "server/text_generation_server/utils/hub.py",
             "symbols": ["weight_hub_files", "download_weights", "try_to_load_from_cache"]},
        ],
    },
    {
        "feature_group": "B-模型装载与分片",
        "feature": "dist",
        "title": "分布式并行",
        "page_file": "b02-dist.md",
        "boundary": "负责张量并行/流水线并行的进程组建立与通信；"
                    "不负责模型定义、不负责批调度。",
        "refs": [
            {"path": "server/text_generation_server/utils/dist.py",
             "symbols": ["FakeGroup", "FakeBarrier", "initialize_torch_distributed"]},
            {"path": "server/text_generation_server/utils/kernels.py", "symbols": ["load_kernel"]},
        ],
    },

    # ============ C-注意力与分页缓存 ============
    {
        "feature_group": "C-注意力与分页缓存",
        "feature": "attention",
        "title": "注意力后端",
        "page_file": "c01-attention.md",
        "boundary": "负责注意力 kernel 的选择与分页注意力实现；"
                    "不负责模型定义、不负责缓存分配策略。",
        "refs": [
            {"path": "server/text_generation_server/layers/attention/cuda.py",
             "symbols": ["FlashAttention", "PagedAttention", "flash_attn", "paged_attention"]},
        ],
    },
    {
        "feature_group": "C-注意力与分页缓存",
        "feature": "cache",
        "title": "KV 缓存",
        "page_file": "c02-cache.md",
        "boundary": "负责 KV cache 的分配、复用与回收；"
                    "不负责注意力 kernel、不负责采样。",
        "refs": [
            {"path": "server/text_generation_server/cache.py", "symbols": ["Cache"]},
        ],
    },

    # ============ D-采样与停止条件 ============
    {
        "feature_group": "D-采样与停止条件",
        "feature": "tokens",
        "title": "采样与停止",
        "page_file": "d01-tokens.md",
        "boundary": "负责停止序列判定、采样策略选择与异构批次处理；"
                    "不负责模型前向、不负责缓存。",
        "refs": [
            {"path": "server/text_generation_server/utils/tokens.py",
             "symbols": ["NextTokenChooser", "StopSequenceCriteria", "StoppingCriteria",
                         "Sampling", "Greedy", "HeterogeneousNextTokenChooser",
                         "HeterogeneousSampling", "create_n_gram_speculation"]},
        ],
    },
    {
        "feature_group": "D-采样与停止条件",
        "feature": "logits",
        "title": "Logits 处理",
        "page_file": "d02-logits.md",
        "boundary": "负责温度、惩罚、top-k/top-p 等对分数的改造；"
                    "不负责实际抽样、不负责停止判定。",
        "refs": [
            {"path": "server/text_generation_server/utils/logits_process.py",
             "symbols": ["LogitsProcessor", "LogitsWarper", "StaticWarper",
                         "HeterogeneousTemperatureLogitsWarper", "HeterogeneousTopKLogitsWarper",
                         "HeterogeneousTopPLogitsWarper", "HeterogeneousRepetitionPenaltyLogitsProcessor"]},
        ],
    },

    # ============ E-量化与投机解码 ============
    {
        "feature_group": "E-量化与投机解码",
        "feature": "quantization",
        "title": "量化",
        "page_file": "e01-quantization.md",
        "boundary": "负责量化配置的解析与量化器的加载；"
                    "不负责权重取回、不负责推理时反量化。",
        "refs": [
            {"path": "server/text_generation_server/utils/quantization.py",
             "symbols": ["_QuantizerConfig", "_FP8QuantizerConfig", "get_loader",
                         "_get_quantizer_config", "_get_config_json"]},
        ],
    },
    {
        "feature_group": "E-量化与投机解码",
        "feature": "speculate",
        "title": "投机解码",
        "page_file": "e02-speculate.md",
        "boundary": "负责 n-gram 投机与辅助模型的准备；"
                    "不负责采样、不负责模型前向。",
        "refs": [
            {"path": "server/text_generation_server/utils/speculate.py",
             "symbols": ["get_speculate", "set_speculate"]},
            {"path": "server/text_generation_server/utils/tokens.py",
             "symbols": ["create_n_gram_speculation"]},
        ],
    },
]
