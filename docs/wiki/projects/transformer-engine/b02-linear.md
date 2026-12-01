---
project: transformer-engine
feature: linear
title: 量化线性层
page_type: feature
schema_version: 1
refs:
  - path: transformer_engine/pytorch/module/linear.py
    symbols: [Linear, LinearFwdArgs, LinearBwdArgs, _Linear]
  - path: transformer_engine/pytorch/module/base.py
    symbols: [TransformerEngineBaseModule, UserBufferQuantizationMode]
---
## 一句话职责

把 `torch.nn.Linear` 换成 FP8 版本：前向把输入与权重量化后做 GEMM，反向同样量化梯度，并且把工作区预分配好以支持 CUDA Graph。

## 机制是什么

**量化线性层是 TE 的「主入口」**——**用户只要把 `torch.nn.Linear` 换成 `te.Linear`，再套上 `autocast`，就得到了 FP8 训练**。

**核心的难点是「autograd 与量化状态要同时正确」**：

- **前向**：**量化的输入 × 量化的权重 → 高精度输出**；
- **反向**：**量化的上游梯度 × 量化的权重 → 输入梯度与权重梯度**；
- **每一步都要更新 amax、维护 scale**；
- **权重梯度要拆成「主梯度缓冲区」供优化器用**。

**第二个要点是「`LinearFwdArgs` / `LinearBwdArgs` 两个参数包」**——**把前向与反向的参数各自打包**，**让内部函数只需一个参数**。

**第三个要点是「工作区预分配」**——**`_prealloc_cublas_workspace` 的 docstring 揭示了一个 CUDA Graph 的坑**：

> under torch.compile it can run inside a cudagraph pool, and a workspace first allocated there would not survive across graph generations.

**「在 cudagraph pool 里第一次分配的工作区，在下一代图里不存在」**——**所以要在第一次 GEMM 之前就分配好进程级的工作区**。

**这是「图捕获与内存分配交互」的经典陷阱**——**与主核的「共享内存在 postmaster 启动时分配，之后不能换位置」是同一类约束**。

## 怎么实现的

**`TransformerEngineBaseModule` 是「所有 TE 模块的基类」**：

```python
class TransformerEngineBaseModule(torch.nn.Module, ABC):
    """Base TE module."""

    def __init__(self, name: Optional[str] = None) -> None:
        super().__init__()
        if not torch.cuda.is_available():
            raise RuntimeError("TransformerEngine needs CUDA.")
        self.name = name
        self.fp8_initialized = False
        self.fp8 = False
        self.fp8_calibration = False
        self.fp8_meta = {}
        self.fp8_meta["fp8_checkpoint"] = False
        self.fp8_meta["fp8_group"] = None
        self.fp8_meta_tensors_initialized = False
        self.quantizers = {"scaling_fwd": [], "scaling_bwd": []}
        self.tp_group = None
        self.tp_size = 1
        self.sequence_parallel = False
        ...
        self._fp8_workspaces: Dict[str, QuantizedTensor] = {}
        self.activation_dtype: Optional[torch.dtype] = None
        self.wgrad_accumulation_and_reduce_hooks = []
```

**几个关键点**：

1. **`if not torch.cuda.is_available(): raise RuntimeError("TransformerEngine needs CUDA.")`**——**明确要求 CUDA**，**不伪装成 CPU 也能跑**；
2. **`fp8_meta` 字典**——**量化元信息的容器**，**`scaling_fwd` / `scaling_bwd` 两组量化器**；
3. **`tp_group` / `sequence_parallel`**——**模块自己知道自己在什么并行配置里**；
4. **`_fp8_workspaces`**——**量化工作区缓存**（**复用避免重分配**）；
5. **`wgrad_accumulation_and_reduce_hooks`**——**权重梯度累积与归约的钩子**；
6. **`fast_setattr`**——**「fast version of Module's set attribute function…should be used for regular attributes, but not properties nor parameters/buffers」**——**常规属性走快速路径，跳过 PyTorch 的功效检查**。

**`Linear.forward` 的注释解释了 autograd 的设计**：

```python
def forward(ctx, weight, inp, bias, fwd_args: LinearFwdArgs):
    """Forward pass: compute linear output and set up autograd context.

    ``weight``, ``inp`` and ``bias`` are positional Tensor arguments so
    autograd tracks them; they are immediately re-attached to ``fwd_args``
    so every downstream helper can be invoked with a single argument.

    ``weight_workspace`` is intentionally NOT a positional input: it is a
    non-differentiable cached tensor passed in via
    ``fwd_args.weight_workspace`` and the freshly produced workspace is
    returned as a separate output so the module can refresh its cache.
    """
```

**三个设计点**：

1. **`weight` / `inp` / `bias` 是位置参数**——**必须让 autograd 追踪**；
2. **`weight_workspace` 故意不是位置参数**——**它是「不可导的缓存张量」**，**放在 `fwd_args` 里**——**「可导的输入」与「不可导的缓存」要分开**；
3. **新工作区作为单独输出返回**——**让模块能刷新缓存**。

**「把可导与不可导的参数分开）」是一个极重要的 autograd 设计**——**如果缓存张量也变成位置参数，**autograd 会把它当成需要求导的输入**。

**`_prealloc_cublas_workspace` 的三步**：

```python
from torch._guards import detect_fake_mode
from torch._subclasses.fake_tensor import is_fake

weight = getattr(self, self.weight_names[0], None)
if weight is None or weight.device.type != te_device_type():
    return
if is_fake(weight) or detect_fake_mode():
    return
get_cublas_workspace(weight.device.index, False, False)
```

**三种「跳过」情形**：**没有权重 / 不在正确设备上 / 处于 fake 模式**（**torch.compile 的追踪阶段**）。**只在真实 GPU 上预分配**。

**`UserBufferQuantizationMode` 是量化模式的枚举**——**UserBuffer 是 TE 的「用户提供的输出缓冲区」机制**，**让输出直接写进用户给的内存**（**零拷贝**）。

**`grouped_linear.py` / `layernorm_linear.py` / `layernorm_mlp.py` 是融合模块**——**把 LayerNorm + Linear、Linear + MLP 融成一个算子**，**减少 kernel 启动与中间结果**。

## 关键取舍

**源码事实：** `transformer_engine/pytorch/module/base.py`（2235 行）定义 `class TransformerEngineBaseModule(torch.nn.Module, ABC)`（构造中 `if not torch.cuda.is_available(): raise RuntimeError("TransformerEngine needs CUDA.")`，字段 `fp8_meta` / `quantizers = {"scaling_fwd": [], "scaling_bwd": []}` / `tp_group` / `sequence_parallel` / `_fp8_workspaces: Dict[str, QuantizedTensor]` / `wgrad_accumulation_and_reduce_hooks` / `_output_quantizer_role` / `_grad_input_quantizer_role`，方法 `fast_setattr`（「Fast version of the Module's set attribute function…not properties nor parameters/buffers」））、`class UserBufferQuantizationMode`。

**源码事实：** `transformer_engine/pytorch/module/linear.py`（2812 行）定义 `class Linear` / `class _Linear` / `LinearFwdArgs` / `LinearBwdArgs`；`forward(ctx, weight, inp, bias, fwd_args)` 注释「weight, inp and bias are positional Tensor arguments so autograd tracks them; they are immediately re-attached to fwd_args…weight_workspace is intentionally NOT a positional input: it is a non-differentiable cached tensor passed in via fwd_args.weight_workspace…returned as a separate output so the module can refresh its cache」；`_prealloc_cublas_workspace` docstring「Allocate the process-global cuBLAS workspaces before the first GEMM: under torch.compile it can run inside a cudagraph pool, and a workspace first allocated there would not survive across graph generations」，跳过 `is_fake(weight)` 与 `detect_fake_mode()`。

**架构推论：** 「可导参数与不可导缓存分开」是**「autograd 边界要明确」**。**这与主核的「哪些参数进 WAL、哪些只是临时状态」是同一纪律**。

**架构推论：** 「工作区在图捕获前预分配」是**「内存分配是图捕获的隐式边界」**。**这与 PG 的「共享内存在 postmaster 启动时分配」是同一类约束**。

**架构推论：** 「明确要求 CUDA」是**「不伪装能力」**。**TE 就是为 NVIDIA GPU 设计的，**在 CPU 上优雅降级只会掩盖用户的配置错误**。**这与主核的「不支持的模态明确报错」一致**。

**架构推论：** 「`fast_setattr` 快速路径」是**「框架的属性系统有开销，hot path 要绕过」**。**这与前面的「缓存 dtype」是同一类微优化**。

**架构推论：** 「融合模块（layernorm_linear 等）」是**「把多次 kernel 启动合成一次」**。**这与 Megatron 的「梯度桶合并通信」是同一思想的不同层次**。

**而有一处主核明显更强：「工作区与缓冲区要有统一的可观测性」。** **TE 的 `_fp8_workspaces` 是模块的私有字典，**没有对外的大小查询**；**PG 有 `pg_backend_memory_contexts` 能看每个 backend 各内存上下文占了多少**。

对 agent 工程最直接的价值有五条。其一，**「可导与不可导参数分开」**：agent 的缓存状态不能混进待处理参数。其二，**「图捕获前要预分配资源」**：agent 的批量执行要提前准备资源。其三，**「不伪装能力」**：agent 的不支持场景要明确报错。其四，**「框架开销的 hot path 要绕过」**：agent 的高频属性访问要缓存。其五，**「融合相邻操作减少往返」**：agent 的多次工具调用能合并就合并。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `transformer_engine/pytorch/module/base.py` | `TransformerEngineBaseModule` | TE 模块基类（fp8_meta、量化器、TP 组） |
| `transformer_engine/pytorch/module/base.py` | `fast_setattr` | 常规属性的快速设置路径 |
| `transformer_engine/pytorch/module/base.py` | `UserBufferQuantizationMode` | 用户缓冲区的量化模式 |
| `transformer_engine/pytorch/module/linear.py` | `Linear` / `_Linear` | 量化线性层 |
| `transformer_engine/pytorch/module/linear.py` | `LinearFwdArgs` / `LinearBwdArgs` | 前后向参数包 |
| `transformer_engine/pytorch/module/linear.py` | `Linear.forward` | 可导参数与不可导缓存分离 |
| `transformer_engine/pytorch/module/linear.py` | `_prealloc_cublas_workspace` | 图捕获前预分配工作区 |
| `transformer_engine/pytorch/module/grouped_linear.py` | 分组线性层 | MoE 专家的批量线性层 |
| `transformer_engine/pytorch/module/layernorm_linear.py` | 融合层 | LayerNorm + Linear 融合 |

## 参考

- [Transformer Engine 源码仓库](https://github.com/NVIDIA/TransformerEngine)
- [Transformer Engine 源码：transformer_engine/pytorch/module/linear.py](https://github.com/NVIDIA/TransformerEngine/blob/main/transformer_engine/pytorch/module/linear.py)
- [PyTorch autograd.Function 文档](https://pytorch.org/docs/stable/notes/extending.html)
- [CUDA Graph 文档](https://docs.nvidia.com/cuda/cuda-runtime-api/group__CUDART__GRAPH.html)

## 与主核 / AI 的关系

Transformer Engine 的量化线性层与主核（多模态数据库内核）在「**哪些状态该被追踪、哪些只是临时缓存**」这个问题上同构——**这也是数据库内核设计里最本质的问题之一**。

**「可导参数与不可导缓存分开」在主核里有极其精确的对应：PostgreSQL 的 `Relation` 里「持久状态」与「缓存状态」的分离。**

**PG 的 `Relation` 结构里**：

- **持久状态**：**`rd_rel`（pg_class 的行）、`rd_indexlist`（索引列表）**——**这些来自 catalog，是「事实」**；
- **缓存状态**：**`rd_smgr`（存储管理器句柄）、`rd_bufmgr`（缓冲管理器）**——**这些是「加速访问的临时句柄」**。

**「事实」与「加速用的临时状态」必须分开**，**否则缓存失效时无法区分该清什么**。**TE 把 `weight`（可导）与 `weight_workspace`（不可导缓存）分开是同一纪律**。

**「工作区在图捕获前预分配」在主核里有极其精确的对应：PostgreSQL 的共享内存布局在启动时定死。**

**PG 的 `shared_buffers` / `clog` / `procarray` 等所有共享结构**，**在 `CreateSharedMemoryAndSemaphores()` 里一次性算好总大小、一次性分配**。**运行时不能再改布局**——**因为所有 backend 都按固定偏移访问**。

**TE 的 cuBLAS 工作区要在 cudagraph 捕获前分配**，**因为捕获后的图只认当时的内存地址**。**「捕获/挂载决定了内存布局不可变」是两边共同的约束**。

**「明确要求 CUDA」在主核里有精确对应：PostgreSQL 的编译期平台选项。** **PG 的 `USE_LARGE_PAGES` / `USE_SPINLOCKS` 等是编译期决定的**，**运行时不能「优雅降级」**——**TE 的 CUDA 要求也是一样的诚实**。

**「`fast_setattr` 绕过框架属性系统」在主核里有精确对应：PG 的 `ItemPointer` 与直接使用结构体字段。** **PG 的核心数据结构大量用宏直接访问字段**（**`HeapTupleHeaderGetNatts(tup)`**），**绕过函数调用开销**——**「hot path 上绕过通用机制」是两边一致的**。

**「融合模块（layernorm_linear）」在主核里有非常有意思的对照：PostgreSQL 的 `ExecScan` 的 projection 融合。** **PG 有「expression compaction」与「投影下推」**，**把多个表达式的计算合到一个 tuple 里完成**，**减少 tuple 的构造次数**——**「把多个小操作合成一个」**。

**而有一处主核明显更强：「工作区与缓冲区要有统一的可观测性」。** **PG 的 `pg_backend_memory_contexts` 能看每个内存上下文占了多少内存**；**TE 的 `_fp8_workspaces` 是私有字典**，**外部查不到**。

**这对 agent 系统的启示很具体**：**agent 的「工作区」（上下文缓冲、检索结果暂存、模型输出缓存）**也该有统一的大小查询与超限告警**，**否则「为什么这个 agent 占了几 GB 内存」无从回答**。

对 agent 工程最直接的价值有五条。其一，**「事实与缓存状态分开」**：agent 的持久状态与临时缓存要分离。其二，**「捕获前预分配资源」**：agent 的批量执行要提前准备资源。其三，**「不伪装能力」**：agent 的不支持场景要明确报错。其四，**「框架开销的 hot path 要绕过」**：agent 的高频路径要绕过通用机制。其五，**「工作区要有统一可观测性」**：agent 的各类缓存要能查询大小。
