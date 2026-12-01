# -*- coding: utf-8 -*-
"""Transformer Engine 机制清单（阶段 2F 第四个项目）。

盘点范围：`transformer_engine/` 下 606 个源文件、约 30.5 万行
（`common/` 12.15 万/CUDA C++、`pytorch/` 11.42 万、`jax/` 4.94 万、
`debug/` 4020、`benchmarks/` 若干）。

Transformer Engine 与前九个项目的差别是这个项目的全部信息量所在：

- **前九个都在「算法层」**——ZeRO 切分、张量并行、路由、调度、检查点；
- **Transformer Engine 在「算子层」**——**它只做一件事：把 Transformer 里的
  矩阵乘和注意力用低精度（FP8 / MXFP8 / NVFP4）算得又快又准**。

**这个差别决定了它的全部设计**：

1. **混合精度是主角**——`autocast` 上下文管理器、`FP8GlobalStateManager`
   全局状态、多种 `RecipeState`（DelayedScaling / CurrentScaling / MXFP8 /
   NVFP4 BlockScaling）；
2. **`QuantizedTensor` 抽象**——量化张量把「数据 + 缩放因子 + 底层表示」
   封成一类，让量化版 Linear 与未量化版接口一致；
3. **`amax / scale` 的历史管理**——FP8 的缩放因子要从历史最大值算出来，
   TE 提供 `_update_amax_history` / `_compute_scaling_factor` 等一整套机制；
4. **`common/` 下的 CUDA C++ 算子**——gemm / fused_attn / cast_transpose /
   normalization / rope / dropout，共 12 万行——**Python 只是薄壳**；
5. **多框架绑定**——`pytorch/` 与 `jax/` 两套实现，**共享 `common/` 内核**。

**它对主核（多模态数据库内核）的直接价值**：**主核若要做向量检索的量化加速
（int8 / FP8 向量），TE 的「量化张量 = 数据 + scale + 表示」是现成的抽象模板**。

源码锚点：`TransformerEngine@37be77c`（`.cache/repos/TransformerEngine`）。
"""

GROUP_ORDER = [
    "A-量化状态与配方",
    "B-量化张量与线性层",
    "C-注意力与 Transformer 层",
    "D-分布式与卸载",
    "E-算子内核与图优化",
]

MECHANISM_SPECS = [
    # ============ A-量化状态与配方 ============
    {
        "feature_group": "A-量化状态与配方",
        "feature": "autocast",
        "title": "自动混合精度上下文",
        "page_file": "a01-autocast.md",
        "boundary": "负责量化上下文的进入退出、amax 归约与 recipe 选择；"
                    "不负责具体矩阵乘、不负责通信拓扑。",
        "refs": [
            {"path": "transformer_engine/pytorch/quantization.py",
             "symbols": ["autocast", "FP8GlobalStateManager", "fp8_autocast",
                         "DelayedScalingRecipeState", "NVFP4BlockScalingRecipeState"]},
            {"path": "transformer_engine/pytorch/fp8.py",
             "symbols": ["fp8_model_init", "get_default_fp8_recipe"]},
        ],
    },
    {
        "feature_group": "A-量化状态与配方",
        "feature": "fp8-state",
        "title": "FP8 全局状态",
        "page_file": "a02-fp8-state.md",
        "boundary": "负责 amax 历史与缩放因子的计算、跨进程同步；"
                    "不负责上下文管理、不负责具体算子。",
        "refs": [
            {"path": "transformer_engine/pytorch/quantization.py",
             "symbols": ["_update_amax_history", "_compute_scaling_factor",
                         "_amax_and_scale_update", "get_meta_tensor_key",
                         "is_fp8_available", "is_nvfp4_available"]},
        ],
    },

    # ============ B-量化张量与线性层 ============
    {
        "feature_group": "B-量化张量与线性层",
        "feature": "quantized-tensor",
        "title": "量化张量",
        "page_file": "b01-quantized-tensor.md",
        "boundary": "负责把量化数据、缩放因子与底层表示封装成统一张量类型；"
                    "不负责 GEMM、不负责状态管理。",
        "refs": [
            {"path": "transformer_engine/pytorch/quantized_tensor.py",
             "symbols": ["QuantizedTensor", "QuantizedTensorStorage",
                         "Quantizer", "InnerTensor"]},
            {"path": "transformer_engine/pytorch/tensor/__init__.py",
             "symbols": ["tensor_cast_func", "module_cast_func"]},
        ],
    },
    {
        "feature_group": "B-量化张量与线性层",
        "feature": "linear",
        "title": "量化线性层",
        "page_file": "b02-linear.md",
        "boundary": "负责量化版矩阵乘的前后向、权重切分与 cublas 工作区；"
                    "不负责注意力、不负责量化状态。",
        "refs": [
            {"path": "transformer_engine/pytorch/module/linear.py",
             "symbols": ["Linear", "LinearFwdArgs", "LinearBwdArgs", "_Linear"]},
            {"path": "transformer_engine/pytorch/module/base.py",
             "symbols": ["TransformerEngineBaseModule", "UserBufferQuantizationMode"]},
        ],
    },

    # ============ C-注意力与 Transformer 层 ============
    {
        "feature_group": "C-注意力与 Transformer 层",
        "feature": "attention",
        "title": "注意力与旋转位置编码",
        "page_file": "c01-attention.md",
        "boundary": "负责多头注意力与 RoPE 的融合算子；"
                    "不负责线性层的量化、不负责分布式。",
        "refs": [
            {"path": "transformer_engine/pytorch/attention/multi_head_attention.py",
             "symbols": ["MultiheadAttention"]},
            {"path": "transformer_engine/pytorch/attention/rope.py",
             "symbols": ["RotaryPositionEmbedding", "FusedRoPEFunc",
                         "FusedQKVRoPEFunc"]},
        ],
    },
    {
        "feature_group": "C-注意力与 Transformer 层",
        "feature": "transformer-layer",
        "title": "Transformer 层",
        "page_file": "c02-transformer-layer.md",
        "boundary": "负责组装注意力、MLP、LayerNorm 与量化；"
                    "不负责底层 GEMM、不负责通信。",
        "refs": [
            {"path": "transformer_engine/pytorch/transformer.py",
             "symbols": ["TransformerLayer", "DropPath"]},
        ],
    },

    # ============ D-分布式与卸载 ============
    {
        "feature_group": "D-分布式与卸载",
        "feature": "distributed-weight",
        "title": "分布式权重",
        "page_file": "d01-distributed-weight.md",
        "boundary": "负责跨进程分片的权重在前反向的物化与梯度归并；"
                    "不负责优化器、不负责量化状态。",
        "refs": [
            {"path": "transformer_engine/pytorch/distributed_weight.py",
             "symbols": ["DistributedWeight", "is_distributed_weight",
                         "materialize_weight_for_forward"]},
            {"path": "transformer_engine/pytorch/distributed.py",
             "symbols": ["FullyShardedDataParallel", "_AsyncHandle"]},
        ],
    },
    {
        "feature_group": "D-分布式与卸载",
        "feature": "cpu-offload",
        "title": "CPU 卸载",
        "page_file": "d02-cpu-offload.md",
        "boundary": "负责把张量分组搬到 CPU 并在反向时按需取回；"
                    "不负责量化、不负责通信。",
        "refs": [
            {"path": "transformer_engine/pytorch/cpu_offload.py",
             "symbols": ["OffloadableLayerState", "OffloadSynchronizer",
                         "DefaultOffloadSynchronizer", "ManualOffloadSynchronizer",
                         "TensorGroupProcessor"]},
        ],
    },

    # ============ E-算子内核与图优化 ============
    {
        "feature_group": "E-算子内核与图优化",
        "feature": "cpp-kernels",
        "title": "C++ 算子内核",
        "page_file": "e01-cpp-kernels.md",
        "boundary": "负责 gemm / fused_attn / cast_transpose 等 CUDA 算子的统一 C API；"
                    "不负责 Python 层调度、不负责量化状态。",
        "refs": [
            {"path": "transformer_engine/common/include/transformer_engine/gemm.h",
             "symbols": ["nvte_cublas_gemm_scaled", "nvte_cublas_gemm_v2",
                         "nvte_cublas_gemm_strided_batched_mxfp8", "nvte_grouped_gemm"]},
            {"path": "transformer_engine/common/include/transformer_engine/cast.h",
             "symbols": ["nvte_quantize", "nvte_dequantize", "nvte_quantize_dbias",
                         "nvte_multi_tensor_quantize"]},
        ],
    },
    {
        "feature_group": "E-算子内核与图优化",
        "feature": "graph-capture",
        "title": "图捕获",
        "page_file": "e02-graph-capture.md",
        "boundary": "负责把前反向捕获成 CUDA Graph 以减少启动开销；"
                    "不负责算子实现、不负责量化状态。",
        "refs": [
            {"path": "transformer_engine/pytorch/graph.py",
             "symbols": ["make_graphed_autograd_function",
                         "_capture_backward_dw", "_run_warmup_forward"]},
        ],
    },
]
