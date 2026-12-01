# -*- coding: utf-8 -*-
"""Megatron-LM 机制清单（阶段 2F 第二个项目）。

盘点范围：`megatron/` 下 967 个 py 文件、约 39.6 万行
（`core/transformer/` 7.64 万、`core/inference/` 5.65 万、`bridge/models/` 3.05 万、
`core/models/` 2.67 万、`core/distributed/` 2.19 万、`training/` 2.14 万、
`core/ssm/` 1.97 万、`core/` 1.61 万、`core/optimizer/` 1.35 万、
`core/fusions/` 9145、`core/tensor_parallel/` 8855、`core/resharding/` 7876、
`core/datasets/` 7177、`core/dist_checkpointing/` 6795、
`core/pipeline_parallel/` 6158）。

Megatron-LM 与 DeepSpeed 的差别是这个项目的全部信息量所在：

- **DeepSpeed 是「框架」**——**它尽量不改用户的模型，用注入与包装把并行能力叠加上去**；
- **Megatron-LM 是「参考实现」**——**它自己定义模型结构（`TransformerLayer` /
  `TransformerBlock` / `GPTModel`），把并行切分直接写进每一层的定义里**。

**这个差别不是风格问题，而是两种根深蒂固的设计哲学**：

1. **DeepSpeed 赌「通用」**——任意 HuggingFace 模型都能用，代价是「注入的抽象层要
   覆盖所有形态，机制被埋在运行时替换里」；
2. **Megatron 赌「极致」**——每一层的切分、每一次通信、每一个融合算子都为最大规模
   训练手工优化过，代价是「换一个模型架构就要改代码」。

**它揭示的核心概念是「并行的四个维度」**：

- **张量并行（TP）**——把单个矩阵乘切成多份（`ColumnParallelLinear` /
  `RowParallelLinear`）；
- **流水并行（PP）**——把层切成多段（1F1B / interleaved）；
- **数据并行（DP）**——复制模型、切分数据（`DistributedDataParallel` +
  `ParamAndGradBuffer`）；
- **上下文并行（CP）**——把序列维度切开（`get_context_parallel_group`）。

**四者组合起来就是「4D 并行」**——`parallel_state.py` 的 `RankGenerator` 就是
「把 rank 编号映射到四个维度坐标」的那个组件。

第二个独有面是 **重分片（resharding）**：`core/resharding/` 能在「训练并行度」与
「推理并行度」之间直接搬权重，甚至不经过磁盘——这是 2025 年后大模型部署的关键能力。

源码锚点：`Megatron-LM@5f9dc81`（`.cache/repos/Megatron-LM`）。
"""

GROUP_ORDER = [
    "A-并行拓扑与张量并行",
    "B-流水并行与调度",
    "C-数据并行与优化器",
    "D-检查点与重分片",
    "E-Transformer 与 MoE",
]

MECHANISM_SPECS = [
    # ============ A-并行拓扑与张量并行 ============
    {
        "feature_group": "A-并行拓扑与张量并行",
        "feature": "parallel-state",
        "title": "并行拓扑",
        "page_file": "a01-parallel-state.md",
        "boundary": "负责把 rank 编号映射到四维并行坐标、建立各维度的通信组；"
                    "不负责具体切分算法、不负责通信原语。",
        "refs": [
            {"path": "megatron/core/parallel_state.py",
             "symbols": ["RankGenerator", "initialize_model_parallel",
                         "get_tensor_model_parallel_group",
                         "get_pipeline_model_parallel_group",
                         "get_context_parallel_group"]},
        ],
    },
    {
        "feature_group": "A-并行拓扑与张量并行",
        "feature": "tp-layers",
        "title": "张量并行层",
        "page_file": "a02-tp-layers.md",
        "boundary": "负责按列/按行切分的线性层与前后向的通信配对；"
                    "不负责 rank 编排、不负责流水线。",
        "refs": [
            {"path": "megatron/core/tensor_parallel/mappings.py",
             "symbols": ["copy_to_tensor_model_parallel_region",
                         "reduce_from_tensor_model_parallel_region",
                         "scatter_to_tensor_model_parallel_region",
                         "gather_from_tensor_model_parallel_region"]},
            {"path": "megatron/core/tensor_parallel/layers.py",
             "symbols": ["ColumnParallelLinear", "RowParallelLinear",
                         "VocabParallelEmbedding",
                         "linear_with_grad_accumulation_and_async_allreduce"]},
        ],
    },

    # ============ B-流水并行与调度 ============
    {
        "feature_group": "B-流水并行与调度",
        "feature": "pp-schedules",
        "title": "流水调度",
        "page_file": "b01-pp-schedules.md",
        "boundary": "负责微批的前向反向编排与气泡优化；"
                    "不负责 P2P 通信细节、不负责张量切分。",
        "refs": [
            {"path": "megatron/core/pipeline_parallel/schedules.py",
             "symbols": ["get_forward_backward_func",
                         "forward_backward_pipelining_without_interleaving",
                         "forward_backward_pipelining_with_interleaving",
                         "forward_step_calc_loss", "backward_step"]},
        ],
    },
    {
        "feature_group": "B-流水并行与调度",
        "feature": "p2p",
        "title": "流水线点对点通信",
        "page_file": "b02-p2p.md",
        "boundary": "负责相邻 stage 之间激活值与梯度的收发与重叠；"
                    "不负责调度策略、不负责检查点。",
        "refs": [
            {"path": "megatron/core/pipeline_parallel/p2p_communication.py",
             "symbols": ["send_forward_recv_backward", "recv_forward",
                         "send_forward"]},
        ],
    },

    # ============ C-数据并行与优化器 ============
    {
        "feature_group": "C-数据并行与优化器",
        "feature": "ddp-buffer",
        "title": "数据并行与梯度桶",
        "page_file": "c01-ddp-buffer.md",
        "boundary": "负责梯度归约的分桶、通信重叠与特殊参数的额外归约；"
                    "不负责优化器内部、不负责流水线。",
        "refs": [
            {"path": "megatron/core/distributed/distributed_data_parallel.py",
             "symbols": ["DistributedDataParallel", "_BucketParamReadyCallback"]},
            {"path": "megatron/core/distributed/param_and_grad_buffer.py",
             "symbols": ["BufferType", "_ParamAndGradBucket",
                         "_ParamAndGradBucketGroup", "_ParamAndGradBuffer"]},
            {"path": "megatron/core/distributed/finalize_model_grads.py",
             "symbols": ["_get_main_grad_attr", "_allreduce_word_embedding_grads",
                         "_allreduce_router_grads"]},
        ],
    },
    {
        "feature_group": "C-数据并行与优化器",
        "feature": "optimizer",
        "title": "优化器与分布式优化器",
        "page_file": "c02-optimizer.md",
        "boundary": "负责混合精度优化器的参数分桶与分布式优化器的分片；"
                    "不负责梯度归约、不负责检查点格式。",
        "refs": [
            {"path": "megatron/core/optimizer/optimizer.py",
             "symbols": ["MixedPrecisionOptimizer",
                         "Float16OptimizerWithFloat16Params", "FP32Optimizer",
                         "ChainedOptimizer"]},
            {"path": "megatron/core/optimizer/distrib_optimizer.py",
             "symbols": ["DistributedOptimizer", "Range", "_get_dtype_key"]},
        ],
    },

    # ============ D-检查点与重分片 ============
    {
        "feature_group": "D-检查点与重分片",
        "feature": "dist-ckpt",
        "title": "分布式检查点",
        "page_file": "d01-dist-ckpt.md",
        "boundary": "负责分片状态的分层保存与并行度无关的加载；"
                    "不负责重分片搬运、不负责优化器内部。",
        "refs": [
            {"path": "megatron/core/dist_checkpointing/serialization.py",
             "symbols": ["save", "load"]},
            {"path": "megatron/core/dist_checkpointing/mapping.py",
             "symbols": ["ShardedTensor", "ShardedObject", "ShardedTensorFactory",
                         "get_checkpoint_parameter_id"]},
            {"path": "megatron/core/dist_checkpointing/strategies/torch.py",
             "symbols": ["MCoreMetadata", "MCoreSavePlanner", "MCoreLoadPlanner",
                         "TorchDistSaveShardedStrategy",
                         "TorchDistLoadShardedStrategy"]},
        ],
    },
    {
        "feature_group": "D-检查点与重分片",
        "feature": "resharding",
        "title": "权重重分片",
        "page_file": "d02-resharding.md",
        "boundary": "负责在训练并行度与推理并行度之间直接搬运权重；"
                    "不负责磁盘格式、不负责采样。",
        "refs": [
            {"path": "megatron/core/resharding/planner.py",
             "symbols": ["_tp_block_layout", "_plan_tp",
                         "_iter_global_transfer_ops",
                         "_build_execution_batch_ids"]},
            {"path": "megatron/core/resharding/execution.py",
             "symbols": ["execute_reshard_plan", "_execute_batch",
                         "_prepare_refit_dtypes"]},
            {"path": "megatron/core/resharding/refit.py",
             "symbols": ["reshard_model_weights", "swap_model_weights",
                         "_ParallelConfig"]},
        ],
    },

    # ============ E-Transformer 与 MoE ============
    {
        "feature_group": "E-Transformer 与 MoE",
        "feature": "transformer-layer",
        "title": "Transformer 层与块",
        "page_file": "e01-transformer-layer.md",
        "boundary": "负责单层与整块的结构定义、子模块组织与流水线切分偏移；"
                    "不负责 MoE 路由、不负责采样。",
        "refs": [
            {"path": "megatron/core/transformer/transformer_layer.py",
             "symbols": ["TransformerLayerSubmodules", "BaseTransformerLayer",
                         "TransformerLayer", "MoETransformerLayer",
                         "get_transformer_layer_offset"]},
            {"path": "megatron/core/transformer/transformer_block.py",
             "symbols": ["TransformerBlock"]},
            {"path": "megatron/core/transformer/attention.py",
             "symbols": ["SelfAttention", "Attention"]},
        ],
    },
    {
        "feature_group": "E-Transformer 与 MoE",
        "feature": "moe",
        "title": "MoE 路由与分发",
        "page_file": "e02-moe.md",
        "boundary": "负责专家路由、负载均衡损失与 token 的分发聚合；"
                    "不负责 Transformer 层结构、不负责优化器。",
        "refs": [
            {"path": "megatron/core/transformer/moe/router.py",
             "symbols": ["Router", "TopKRouter", "InferenceTopKRouter",
                         "_AuxLossGroupConfig"]},
            {"path": "megatron/core/transformer/moe/token_dispatcher.py",
             "symbols": ["MoEAllGatherTokenDispatcher",
                         "MoEAlltoAllTokenDispatcher"]},
            {"path": "megatron/core/transformer/moe/moe_layer.py",
             "symbols": ["MoELayer"]},
        ],
    },
]
