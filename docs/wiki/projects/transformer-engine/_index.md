---
project: transformer-engine
page_type: overview
display_name: Transformer Engine
repo: https://github.com/NVIDIA/TransformerEngine
license: Apache-2.0
language: Python
stars: 3611
stars_as_of: 2026-11-22
refs:
  - path: transformer_engine/common/include/transformer_engine/recipe.h
    symbols: [nvte_delayed_scaling_recipe_amax_and_scale_update]
  - path: transformer_engine/common/include/transformer_engine/cast.h
    symbols: [nvte_quantize]
  - path: transformer_engine/common/include/transformer_engine/gemm.h
    symbols: [NVTEMatmulConfigAttribute]
  - path: transformer_engine/common/include/transformer_engine/fused_attn.h
    symbols: [NVTE_QKV_Layout]
---
## 一句话职责

把 Transformer 的矩阵乘和注意力用 FP8 / MXFP8 / NVFP4 算得又快又准，PyTorch 与 Jax 共享同一份 CUDA C++ 内核。

## 机制是什么

**前九个项目都在「算法层」**——ZeRO 切分、张量并行、路由、调度、检查点。**Transformer Engine 在「算子层」**——**它只做一件事：把 Transformer 里的矩阵乘与注意力用低精度算得又快又准**。

**这个差别决定了它的全部设计**：

1. **混合精度是主角**——`autocast` 上下文、`FP8GlobalStateManager` 全局状态、多种 `RecipeState`；
2. **`QuantizedTensor` 抽象**——量化数据 + 缩放因子 + 表示封成一类，接口与未量化版一致；
3. **`amax / scale` 历史管理**——从历史最大绝对值算缩放因子；
4. **`common/` 下 12 万行 CUDA C++**——Python 只是薄壳；
5. **多框架绑定**——`pytorch/` 与 `jax/` 两套实现共享 `common/` 内核。

**它对主核（多模态数据库内核）的直接价值**：**主核若做向量检索的量化加速（int8 / FP8 向量），TE 的「量化张量 = 数据 + scale + 表示」是现成的抽象模板**。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 量化状态与配方（2 篇）**、**B 量化张量与线性层（2 篇）**、**C 注意力与 Transformer 层（2 篇）**、**D 分布式与卸载（2 篇）**、**E 算子内核与图优化（2 篇）**。

**A 组讲「量化状态」。** 自动混合精度那一篇讲**`autocast` 是缩放因子的生命周期边界**，*`calibrating` 模式收集 scale 存推理就绪 checkpoint*，*「同一模块不能在区域内调用两次」的 amax 覆盖陷阱*，*形状要被 16 整除的硬件约束*，*以及弃用 API 的兼容转发*。FP8 全局状态那一篇讲**环形 amax 历史**（*`torch.roll` + 原地写回*），*`max` vs `most_recent` 两种算法*，*`_default_sf_compute` 的四种边界情况 + margin*，*全局缓冲键的构造与解析成对*，*能力探测返回 (bool, str)*。

**B 组讲「量化张量与线性层」。** 量化张量那一篇讲**代理类让量化张量表现得像普通张量**，*`_make_wrapper_subclass` + 假设连续张量 + 从 C++ 传 stride 避免回调 Python*，*缓存 dtype 避免 Pyobject 查找*，*以及量化器与量化张量分离*。量化线性层那一篇讲**可导参数与不可导缓存分离**（*weight_workspace 不算位置参数*），*工作区要在图捕获前预分配*，*明确要求 CUDA 不伪装能力*，*以及 layernorm_linear 等融合模块*。

**C 组讲「注意力与层」。** 注意力那一篇讲**八种注意力变体与算子融合**，*`FusedRoPEFunc` / `FusedQKVRoPEFunc`*，*位置插值处理超长序列*，*mask 只在特定类型下生效*，*GQA 的 kv_channels*。Transformer 层那一篇讲**固定结构换融合机会**（*与 Megatron 的规格拼装对比*），*一个 `num_gqa_groups` 参数统一 MHA/GQA/MQA*，*`_bias_dropout_add` 三合一融合*，*并行配置显式注入*。

**D 组讲「分布式与卸载」。** 分布式权重那一篇讲**`DistributedWeight` 用 `typing.Protocol` 让第三方接入**（*鸭子类型、状态全在实现者、运行时强制 Tensor 子类*），*四个协议方法与原地消费 wgrads + dummy 返回值*。CPU 卸载那一篇讲**三组张量 + 四态状态机 + 校验**，*独立流上的异步 D2H 与事件同步*，*pinned 内存换 DMA 速度*，*张量去重只搬一份*，*同步策略可插拔*。

**E 组讲「内核与图」。** C++ 算子内核那一篇讲**`NVTETensor` 不透明句柄 + `nvte_*` 函数的稳定 C API**，*13 个头文件 = 13 类算子*，*用空张量表示跳过某一步*，*行为由输出类型决定*，*显式 stream 与工作区*。图捕获那一篇讲**CUDA Graph 记地址而非张量**，*静态输入缓冲 + `copy_`*，*预热后再捕获*，*跨流同步与 reset 生命周期*。

**盘点范围**：`transformer_engine/` 下 606 个源文件、约 30.5 万行（*`common/` 12.15 万 CUDA C++、`pytorch/` 11.42 万、`jax/` 4.94 万、`debug/` 4020*）。*`tests/` 与 `benchmarks/` 不建页。*

## 关键取舍

**TE 最重要的取舍是「算子层而非算法层」。** 它不管怎么切分模型，只管「怎么把一次矩阵乘算得最快」，**与 Megatron / DeepSpeed 形成清晰分工**。

**第二个取舍是「量化精度与可复现性优先」。** 路由权重用 fp32、CPU 初始化、shape 要 pad 到 16——**都是用灵活性换精度与稳定**。

**第三个取舍是「固定结构换融合机会」。** TE 的 TransformerLayer 结构写死，**换来最激进的算子融合**；Megatron 的规格拼装则相反。

**第四个取舍是「核心无状态化」。** 分布式状态全在权重实现者那里，**TE 只认协议方法**。

**与主核（多模态数据库内核）的关系**：**两者在「稳定 C API 边界」「代理类让底层变化不影响接口」「有状态转换绑到显式作用域」「异步操作要有显式状态机」「固化执行要能被观测」五个问题上同构**，*但成熟度差距明显*。**PG 有 `EXPLAIN` 的代价模型、`pg_stat_statements` 的统计视图、`pg_proc.procost` 的函数代价估计，TE 都没有**——**「调用要有代价估计、统计要可查询」是主核该坚持的方向**。

**与 AI 工程的关系**：**TE 的六个机制对 agent 系统直接有用**。*其一，**「用协议/Protocol 而非继承做扩展」**——*agent 的工具接口用结构化类型*。*其二，**「代理类让实现变化不影响接口」**——*agent 的底层模型切换不改上层*。*其三，**「有状态转换绑到显式作用域」**——*agent 的模式切换用上下文管理器*。*其四，**「被调用要有代价估计」**——*agent 的工具选择要靠代价判断*。*其五，**「固化执行要有失效条件与观测」**——*agent 的批处理缓存要明确失效与统计*。*其六，**「不成熟功能要诚实标注」**——*agent 的实验特性要说明*。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `transformer_engine/pytorch/quantization.py` | `autocast` / `FP8GlobalStateManager` | 量化上下文与全局状态 |
| `transformer_engine/pytorch/quantized_tensor.py` | `QuantizedTensor` | 量化张量代理类 |
| `transformer_engine/pytorch/module/linear.py` | `Linear` | 量化线性层 |
| `transformer_engine/pytorch/attention/multi_head_attention.py` | `MultiheadAttention` | 多头注意力 |
| `transformer_engine/pytorch/transformer.py` | `TransformerLayer` | 标准 Transformer 层 |
| `transformer_engine/pytorch/distributed_weight.py` | `DistributedWeight` | 分布式权重协议 |
| `transformer_engine/pytorch/cpu_offload.py` | `OffloadableLayerState` | CPU 卸载状态机 |
| `transformer_engine/common/include/transformer_engine/gemm.h` | `nvte_cublas_gemm_scaled` | 量化 GEMM C API |
| `transformer_engine/pytorch/graph.py` | `make_graphed_autograd_function` | 图捕获 |

## 参考

- [Transformer Engine 源码仓库](https://github.com/NVIDIA/TransformerEngine)
- [Transformer Engine 用户指南](https://docs.nvidia.com/deeplearning/transformer-engine/user-guide/)
- [FP8 格式论文（arXiv:2209.05433）](https://arxiv.org/abs/2209.05433)
- [RoPE 论文（arXiv:2104.09864）](https://arxiv.org/abs/2104.09864)

## 与主核 / AI 的关系

TE 与主核（多模态数据库内核）在五个核心问题上给出同构的答案，但成熟度差距明显——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，稳定 C API 边界。** TE 的 `NVTETensor` 不透明句柄 + `nvte_*` 函数与 PG 的 `Datum` + `fmgr` 调用约定是同一思想——**用不透明句柄隔离实现，让 Python/Jax 与 C++ 内核解耦**。

**其二，代理类让底层变化不影响接口。** TE 的 `QuantizedTensor` 与 PG 的 TOAST 都是「底层表示变了、上层看到的接口不变」——**这是主核多模态存储最重要的设计纪律之一**。

**其三，有状态转换绑到显式作用域。** TE 的 `autocast` 与 PG 的事务都是「状态变化的边界」——**离开作用域状态就失效**。

**其四，异步操作要有显式状态机。** TE 的 CPU 卸载四态机（not_offloaded / offload_started / offload_finished / reload_started）与 PG 的 buffer pin 状态位是同一纪律——**异步路径尤其需要状态守卫**。

**其五，固化执行要能被观测。** TE 的 CUDA Graph 与 PG 的 prepared statement 都要「先预热/定制、再固化」，**但 PG 有 `pg_prepared_statements` 与 `auto_explain` 能看固化后的执行**，TE 没有——**这是主核该坚持的方向**。

**但有一处成熟度差距值得主核与 agent 特别警惕：「调用要有代价估计、统计要可查询」。** **PG 的 `pg_proc.procost` / `prorows` 给每个函数一个代价估计，`pg_stat_statements` 记录每次查询的耗时与命中，`EXPLAIN` 给出逐项代价**；**TE 的内核只说「怎么算」，不说「多贵」，量化状态是私有张量没有查询接口**。

**这对 agent 系统的启示极其直接**：**agent 的工具调用也需要代价估计（多久、多少钱、多少 token）与统计视图**——**否则 agent 无法在多个工具间做合理选择，也无法回答「为什么变慢了」**。

**另有一处差距在「核心无状态化」的边界上**：**TE 的 `DistributedWeight` 用 Protocol 让状态全在实现者那里，核心不持有**；**PG 的 FDW（外部数据包装器）是同一思路**——**但 PG 的扩展有 `CREATE EXTENSION` 时的完整契约校验，TE 只检查「是不是 Tensor 子类」**。**agent 的工具注册同样要有契约校验**。

**对 AI 工程，TE 的六个机制直接可用。** 其一，**「用 Protocol 而非继承做扩展」**：agent 的工具接口用结构化类型。其二，**「代理类让实现变化不影响接口」**：agent 的底层模型切换不改上层。其三，**「有状态转换绑到显式作用域」**：agent 的模式切换用上下文管理器。其四，**「被调用要有代价估计」**：agent 的工具选择要靠代价判断。其五，**「固化执行要有失效条件与观测」**：agent 的批处理缓存要明确失效与统计。其六，**「不成熟功能要诚实标注」**：agent 的实验特性要说明。**
