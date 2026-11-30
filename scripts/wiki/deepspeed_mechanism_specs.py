# -*- coding: utf-8 -*-
"""DeepSpeed 机制清单（阶段 2F 第一个项目）。

盘点范围：`deepspeed/` 下 803 个 py 文件、约 16.1 万行
（`runtime/zero/` 1.51 万、`runtime/` 1.42 万、`inference/v2/` 1.36 万、
`module_inject/` 1.18 万、`checkpoint/` 8313、`utils/` 5392、
`ops/transformer/` 5108、`sequence/` 5046、`moe/` 4066、`compile/` 4061、
`runtime/pipe/` 3662、`runtime/data_pipeline/` 3153、`comm/` 2511、
`autotuning/` 2298）。

DeepSpeed 与前七个项目的差别是这个项目的全部信息量所在：

- **前七个都是「推理侧」**——vllm / sglang / lmdeploy / llama.cpp / ollama /
  tgi / triton-server 全部服务于「怎么把模型跑起来」；
- **DeepSpeed 是「训练侧」**——**它服务于「怎么把训练跑得动」**。

**训练与推理的差别不是「同一件事的两面」，而是两件不同的事**：

- **推理的瓶颈是访存与调度**（decode 每步只算一个 token，**权重读一遍**）；
- **训练���瓶颈是显存与通信**（每个参数都要梯度、梯度要归约、参数要更新，
  **三者都会爆显存**）。

**DeepSpeed 的全部技术都围绕「怎么省显存」**：

1. **ZeRO（零冗余优化器）**——把「优化器状态、梯度、参数」按数据并行组切开，
   **每个 GPU 只存 1/N**；
2. **梯度累积与 offload**——把激活值或优化器状态挪到 CPU；
3. **流水并行**——把模型层切开，**不同 GPU 算不同的层**；
4. **模块注入**——不改模型代码，**在 forward 里插入通信**；
5. **自动调优**——**根据显存与通信实测选配置**。

**它与 sglang / vllm 的横向对照极有价值**：**sglang 用「radix tree」做前缀复用，
DeepSpeed 用「分片 + offload」做显存压缩**——**两者都在解决「装不下」，
但一个解决推理侧、一个解决训练侧**。

⚠️ 注意：`deepspeed/inference/v2/` 是新的推理路径（与 `deepspeed/inference/engine.py`
的旧路径并存），**机制页聚焦训练侧主线**，推理侧只做一页概览。

源码锚点：`DeepSpeed@38f70c6`（0.20.2 版本之后）（`.cache/repos/DeepSpeed`）。
"""

GROUP_ORDER = [
    "A-引擎与配置",
    "B-ZeRO 分片与显存优化",
    "C-通信与拓扑",
    "D-流水并行与调度",
    "E-注入、检查点与自动调优",
]

MECHANISM_SPECS = [
    # ============ A-引擎与配置 ============
    {
        "feature_group": "A-引擎与配置",
        "feature": "engine",
        "title": "训练引擎",
        "page_file": "a01-engine.md",
        "boundary": "负责训练循环的编排：初始化、前反向、step、检查点、计时；"
                    "不负责具体优化策略、不负责通信拓扑。",
        "refs": [
            {"path": "deepspeed/runtime/engine.py",
             "symbols": ["DeepSpeedEngine", "EngineTimers",
                         "_EngineBackwardGraphState", "_EngineBackwardGraphTracker",
                         "_configure_tensor_parallel", "_apply_autotp_partitioning"]},
        ],
    },
    {
        "feature_group": "A-引擎与配置",
        "feature": "config",
        "title": "配置体系",
        "page_file": "a02-config.md",
        "boundary": "负责把 JSON 配置解析成各子系统的配置对象；"
                    "不负责训练执行、不负责具体算子。",
        "refs": [
            {"path": "deepspeed/runtime/config.py",
             "symbols": ["DeepSpeedConfig", "DeepSpeedConfigError", "DtypeEnum",
                         "DeepSpeedConfigWriter", "HybridEngineConfig",
                         "load_config", "write_config", "print_user_config"]},
            {"path": "deepspeed/runtime/zero/config.py",
             "symbols": ["DeepSpeedZeroConfig", "ZeroStageEnum"]},
        ],
    },

    # ============ B-ZeRO 分片与显存优化 ============
    {
        "feature_group": "B-ZeRO 分片与显存优化",
        "feature": "zero-stage12",
        "title": "ZeRO 一二阶段",
        "page_file": "b01-zero-stage12.md",
        "boundary": "负责优化器状态与梯度的分片与归约；"
                    "不负责参数分片、不负责流水线。",
        "refs": [
            {"path": "deepspeed/runtime/zero/stage_1_and_2.py",
             "symbols": ["DeepSpeedZeroOptimizer", "IPGBucket", "GradPartitionBufferGroup"]},
        ],
    },
    {
        "feature_group": "B-ZeRO 分片与显存优化",
        "feature": "zero-stage3",
        "title": "ZeRO 三阶段",
        "page_file": "b02-zero-stage3.md",
        "boundary": "负责参数本身的分片、按需聚合与释放；"
                    "不负责优化器状态分片、不负责通信拓扑。",
        "refs": [
            {"path": "deepspeed/runtime/zero/stage3.py",
             "symbols": ["DeepSpeedZeroOptimizer_Stage3", "IPGBucketZ3",
                         "_get_parameter_partitions", "_configure_offloading",
                         "_create_fp16_partitions_with_defragmentation",
                         "_split_by_partition_dtype"]},
            {"path": "deepspeed/runtime/zero/utils.py", "symbols": ["ZeRORuntimeException"]},
        ],
    },

    # ============ C-通信与拓扑 ============
    {
        "feature_group": "C-通信与拓扑",
        "feature": "comm",
        "title": "通信抽象",
        "page_file": "c01-comm.md",
        "boundary": "负责集合通信的封装与通信组的建立；"
                    "不负责优化器、不负责流水线调度。",
        "refs": [
            {"path": "deepspeed/comm/torch.py",
             "symbols": ["TorchBackend", "Noop", "StagedWork"]},
            {"path": "deepspeed/comm/comm.py", "symbols": ["ProcessGroup", "P2POp"]},
        ],
    },
    {
        "feature_group": "C-通信与拓扑",
        "feature": "moe",
        "title": "MoE 专家并行",
        "page_file": "c02-moe.md",
        "boundary": "负责专家的放置、路由与专家并行通信；"
                    "不负责优化器分片、不负责模块注入。",
        "refs": [
            {"path": "deepspeed/moe/sharded_moe.py",
             "symbols": ["MOELayer", "TopKGate", "_AllToAll"]},
            {"path": "deepspeed/moe/ep_experts.py",
             "symbols": ["GroupedExperts", "ExpertActivation", "_ZeroEmptyExpertGrad"]},
            {"path": "deepspeed/moe/ep_router.py", "symbols": ["TokenChoiceTopKRouter"]},
        ],
    },

    # ============ D-流水并行与调度 ============
    {
        "feature_group": "D-流水并行与调度",
        "feature": "pipe-engine",
        "title": "流水引擎",
        "page_file": "d01-pipe-engine.md",
        "boundary": "负责流水线的前向反向编排与微批调度；"
                    "不负责 ZeRO、不负责检查点。",
        "refs": [
            {"path": "deepspeed/runtime/pipe/engine.py",
             "symbols": ["PipelineEngine", "_exec_schedule", "_exec_forward_pass",
                         "_exec_backward_pass", "_exec_send_activations",
                         "_exec_recv_activations", "_exec_reduce_grads"]},
        ],
    },
    {
        "feature_group": "D-流水并行与调度",
        "feature": "pipe-schedule",
        "title": "流水调度",
        "page_file": "d02-pipe-schedule.md",
        "boundary": "负责每一步该做什么（1F1B / GPipe / DualPipe）的指令序列；"
                    "不负责执行、不负责通信拓扑。",
        "refs": [
            {"path": "deepspeed/runtime/pipe/schedule.py",
             "symbols": ["PipeSchedule", "TrainSchedule", "InferenceSchedule",
                         "DataParallelSchedule", "DualPipeVSchedule", "PipeInstruction"]},
        ],
    },

    # ============ E-注入、检查点与自动调优 ============
    {
        "feature_group": "E-注入、检查点与自动调优",
        "feature": "injection",
        "title": "模块注入",
        "page_file": "e01-injection.md",
        "boundary": "负责把通信/分片逻辑插进模型层而不改模型源码；"
                    "不负责优化器、不负责流水线。",
        "refs": [
            {"path": "deepspeed/module_inject/__init__.py", "symbols": ["replace_module"]},
            {"path": "deepspeed/module_inject/auto_tp.py",
             "symbols": ["AutoTP", "ReplaceWithTensorSlicing", "Loading",
                         "_replace_module", "set_tensor_parallel_config"]},
            {"path": "deepspeed/module_inject/layers.py",
             "symbols": ["LinearAllreduce", "LinearLayer", "EmbeddingLayer", "Normalize"]},
        ],
    },
    {
        "feature_group": "E-注入、检查点与自动调优",
        "feature": "autotuning",
        "title": "自动调优",
        "page_file": "e02-autotuning.md",
        "boundary": "负责根据显存与通信实测选择 ZeRO 配置；"
                    "不负责训练执行、不负责检查点。",
        "refs": [
            {"path": "deepspeed/autotuning/autotuner.py",
             "symbols": ["Autotuner", "run_tuning_micro_batch_sizes",
                         "run_ds_config", "write_optimal_config", "run_after_tuning"]},
            {"path": "deepspeed/autotuning/config.py",
             "symbols": ["DeepSpeedAutotuningConfig", "get_model_info_config"]},
        ],
    },
]
