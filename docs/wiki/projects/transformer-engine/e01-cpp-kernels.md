---
project: transformer-engine
feature: cpp-kernels
title: C++ 算子内核
page_type: feature
schema_version: 1
refs:
  - path: transformer_engine/common/include/transformer_engine/gemm.h
    symbols: [nvte_cublas_gemm_scaled, nvte_cublas_gemm_v2, nvte_cublas_gemm_strided_batched_mxfp8, nvte_grouped_gemm]
  - path: transformer_engine/common/include/transformer_engine/cast.h
    symbols: [nvte_quantize, nvte_dequantize, nvte_quantize_dbias, nvte_multi_tensor_quantize]
---
## 一句话职责

用一套稳定的 C API 把 12 万行 CUDA C++ 算子封装起来，让 Python 层与 Jax 层共享同一份高性能内核。

## 机制是什么

**TE 的 Python 层看起来很复杂，但它只是「薄壳」**——**真正的计算在 `common/` 下的 12 万行 C++/CUDA 里**。

**所有算子都通过一个「C API 边界」暴露**：**`NVTETensor` 是不透明句柄**，**每个算子是一个 `nvte_*` 函数**，**接受张量句柄 + 一个 `cudaStream_t`**。

**这个设计的价值**：

1. **语言无关**：**Python 与 Jax 两套绑定共享同一份内核**；
2. **ABI 稳定**：**Python 层改了不用重编 C++**；
3. **显式流**：**每个算子都要传 stream**，**让调用方控制异步执行与重叠**。

**第二个要点是「13 个头文件 = 13 类算子」**——**gemm / fused_attn / cast / normalization / fused_rope / dropout / softmax / topk / permutation / hadamard / newton_schulz …**。**这是「算子库」的完整目录**。

**第三个要点是「融合语义写进 kernel」**——**`nvte_cublas_gemm_scaled` 的文档明确写了三种行为**：**`D=AB` / `D=AB+bias` / `D=GELU(AB+bias)`**，**取决于 bias 与 pre_gelu_out 是否为空张量**。

**一个 GEMM 函数覆盖了「矩阵乘 + bias + 激活」三种操作**——**这就是算子融合在 C API 层的体现**。

## 怎么实现的

**`nvte_cublas_gemm_scaled` 的签名**：

```c
nvte_cublas_gemm_scaled(const NVTETensor A, const NVTETensor B, NVTETensor D,
                        const NVTETensor bias, NVTETensor pre_gelu_out,
                        bool transa, bool transb, bool grad,
                        NVTETensor workspace, float alpha, float beta,
                        bool use_split_accumulator, int math_sm_count,
                        cudaStream_t stream);
```

**十四个参数里，五个揭示了核心设计**：

- **`bias` / `pre_gelu_out`**：**融合的 bias 与 GELU**——**空张量表示「不要这一步」**；
- **`grad`**：**「这个操作是不是梯度计算的一部分」**——**kernel 据此选择不同的配置**；
- **`workspace`**：**显式传入工作区**——**调用方负责分配**（**见 [b02](b02-linear.md) 的预分配讨论**）；
- **`use_split_accumulator`**：**FP8 GEMM 的拆分累加**——**用更多临时空间换精度**；
- **`math_sm_count`**：**用多少 SM**（**默认 0 = 让 cuBLAS 判断**）——**允许把 GPU 分片给不同任务**。

**「用空张量表示『不做这一步』」是本组最值得学的一个技巧**——**它保持了函数签名稳定**，**不需要为每种组合写一个函数**。

**这与主核的「NULL 表示缺省参数」是同一手法**。

**`nvte_quantize` 的签名极简**：

```c
void nvte_quantize(const NVTETensor input, NVTETensor output, cudaStream_t stream);
```

**「量化类型由输出张量的 scaling mode 决定」**——**docstring 明确**：

> The type of quantized tensor in the output depends on the scaling mode of the output tensor.

**「行为由输出的属性决定而非函数参数」**——**这是「类型驱动的行为分派」**，**减少了函数数量**。

**grouped 算子的对齐约束**：

> For grouped tensors with a varying last dimension, the last dimension must be a multiple of 128. NVFP4 output requires row scaling, BF16 input, and dimensions that are multiples of 128.

**「128 的倍数」是硬件对齐要求**——**与主核的 `BLCKSZ=8192` 与 TE autocast 的「16 的倍数」是同一类约束**。

**`nvte_cublas_gemm_scaled` 中 `precision` 相关参数与 `nvte_cublas_atomic_gemm` 的 warning**：

> Cublas atomic gemm uses a beta API and is not tested for all use cases.

**「beta API、未覆盖所有场景」的明确警告**——**「不成熟的功能要诚实标注」**。

**13 个头文件**：

- **`gemm.h`**：矩阵乘（含 grouped / batched / MXFP8 / NVFP4）；
- **`cast.h`**：量化与反量化（含 grouped 与 dbias 融合）；
- **`fused_attn.h`**：融合注意力；
- **`fused_rope.h`**：融合 RoPE；
- **`fused_router.h`**：融合路由；
- **`normalization.h`**：LayerNorm / RMSNorm；
- **`dropout.h`** / **`softmax.h`** / **`topk.h`** / **`activation.h`**：基础算子；
- **`comm_gemm.h` / `comm_gemm_overlap.h` / `comm_window.h`**：通信与 GEMM 重叠；
- **`multi_tensor.h` / `multi_stream.h`** / `permutation.h` / `transpose.h` / `padding.h` / `swizzle.h`：辅助算子；
- **`recipe.h`**：量化配方的 C 表示。

**「通信与 GEMM 重叠有专门的头文件」说明「通信计算重叠」是内核级能力**——**不只是 Python 层的事**。

## 关键取舍

**源码事实：** `transformer_engine/common/include/transformer_engine/gemm.h`（745 行）定义 `nvte_cublas_gemm_scaled(A, B, D, bias, pre_gelu_out, transa, transb, grad, workspace, alpha, beta, use_split_accumulator, math_sm_count, stream)`（文档三种行为「D=AB」「D=AB+bias」「D=GELU(AB+bias)」取决于 bias/pre_gelu_out 是否为空；`use_split_accumulator`、`math_sm_count` 默认 0 交给 cuBLAS heuristics；`nvte_cublas_atomic_gemm` 的 warning「uses a beta API and is not tested for all use cases」），以及 `nvte_cublas_gemm_v2` / `nvte_cublas_gemm_strided_batched_mxfp8` / `nvte_grouped_gemm` 等。

**源码事实：** `transformer_engine/common/include/transformer_engine/cast.h`（498 行）定义 `nvte_quantize(input, output, stream)`（文档「The type of quantized tensor in the output depends on the scaling mode of the output tensor」）、`nvte_dequantize` / `nvte_quantize_dbias` / `nvte_multi_tensor_quantize` / `nvte_group_quantize`（「last dimension must be a multiple of 128. NVFP4 output requires row scaling, BF16 input, and dimensions that are multiples of 128」）。

**架构推论：** 「用空张量表示跳过某一步」是**「稳定签名 + 可选语义」**。**与主核的「NULL 参数」是同一手法**，**比「为每种组合生成一个函数」可维护得多**。

**架构推论：** 「行为由输出类型决定」是**「类型驱动分派」**。**减少了函数数量**，**但把语义藏在了类型里**——**要求类型系统足够表达**。

**架构推论：** 「工作区由调用方分配」是**「资源所有权在边界上明确」**。**与 Megatron 的「梯度桶由框架统一管理」相反**——**TE 选择把分配权交给上层以支持图捕获**。

**架构推论：** 「显式 stream 参数」是**「异步执行由调用方控制」**。**这让上层能把多个算子排在同一流上或分到不同流**——**是重叠优化的基础**。

**架构推论：** 「gamma API 明确警告不成熟」是**「不要假装稳定」**。**这与主核的「坑用 M<层>-<序号> 编号」是同一纪律**。

**而有一处主核明显更强：「算子的代价要能被查询」。** **TE 的 C API 只暴露「怎么算」，**不暴露「大概多贵」**；**PG 的 `pg_proc` 有 `procost` / `prorows` 估计**，**planner 据此选代价最低的路径**。

对 agent 工程最直接的价值有五条。其一，**「用空参数表示跳过某一步」**：agent 的可选步骤用统一签名。其二，**「行为由类型决定」**：agent 的分派优先用类型而非 if。其三，**「资源所有权在边界上明确」**：agent 的跨组件资源要写清谁分配。其四，**「异步执行由调用方控制」**：agent 的并发调用要能指定执行上下文。其五，**「不成熟的功能要诚实标注」**：agent 的实验特性要明确说明。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `transformer_engine/common/include/transformer_engine/gemm.h` | `nvte_cublas_gemm_scaled` | 量化 GEMM（bias 与 GELU 融合） |
| `transformer_engine/common/include/transformer_engine/gemm.h` | `use_split_accumulator` / `math_sm_count` | 精度与 SM 分片控制 |
| `transformer_engine/common/include/transformer_engine/gemm.h` | `nvte_cublas_gemm_strided_batched_mxfp8` / `nvte_grouped_gemm` | MXFP8 / 分组 GEMM |
| `transformer_engine/common/include/transformer_engine/cast.h` | `nvte_quantize` / `nvte_dequantize` | 量化与反量化 |
| `transformer_engine/common/include/transformer_engine/cast.h` | `nvte_quantize_dbias` / `nvte_multi_tensor_quantize` | 融合量化与多张量量化 |
| `transformer_engine/common/include/transformer_engine/fused_attn.h` | 融合注意力 | cuDNN 注意力封装 |
| `transformer_engine/common/include/transformer_engine/fused_rope.h` | 融合 RoPE | 位置编码内核 |
| `transformer_engine/common/include/transformer_engine/comm_gemm_overlap.h` | 通信与 GEMM 重叠 | 内核级重叠 |

## 参考

- [Transformer Engine 源码仓库](https://github.com/NVIDIA/TransformerEngine)
- [Transformer Engine 源码：transformer_engine/common/include/transformer_engine/gemm.h](https://github.com/NVIDIA/TransformerEngine/blob/main/transformer_engine/common/include/transformer_engine/gemm.h)
- [NVIDIA cuBLAS 文档](https://docs.nvidia.com/cuda/cublas/index.html)
- [PostgreSQL `pg_proc.procost` 文档](https://www.postgresql.org/docs/current/catalog-pg-proc.html)

## 与主核 / AI 的关系

TE 的 C++ 算子内核与主核（多模态数据库内核）在「**稳定的 C API 边界怎么封装大量底层实现**」这个问题上同构——**而 PG 是这个领域最经典的范本**。

**「NVTETensor 不透明句柄 + nvte_* 函数」在主核里有极其精确的对应：PostgreSQL 的 `Datum` 与 `fmgr` 函数调用约定。** **PG 的所有 SQL 函数都通过 `fmgr`（function manager）调用**，**参数是 `Datum`（不透明值）**，**函数签名稳定**——**「用不透明句柄隔离实现」**。

**「Python 与 Jax 共享一份 C API」在主核里有精确对应：PG 的同一套执行器服务多种客户端协议。** **libpq / JDBC / ODBC 都是 PG 的「绑定」**，**共享同一个后端核心**。

**「用空张量表示跳过某一步」在主核里有精确对应：PG 的 NULL 参数与 `STRICT` 函数。** **PG 的 `STRICT` 函数遇到 NULL 参数直接返回 NULL**，**不进入函数体**——**「用特殊值表示跳过」**。

**「行为由输出类型决定」在主核里有精确对应：PG 的 `pg_cast` 与类型分派。** **PG 的 `coerce_to_target_type` 根据源类型与目标类型查 `pg_cast` 决定怎么转换**——**「类型驱动分派」**。

**「工作区由调用方分配」在主核里有精确对应：PG 的 `palloc` 与 `MemoryContext`。** **PG 的执行器在算子初始化时分配所需内存**，**算子执行时不再分配**——**「分配权在调用方」让内存生命周期可控**。

**「显式 stream 参数」在主核里有精确对应：PG 的 `ResourceOwner` 与显式传递的执行上下文。** **PG 的每个资源（锁、buffer pin、文件句柄）都注册到 ResourceOwner**，**出错时统一释放**——**「执行上下文显式传递」**。

**而有一处主核明显更强：「算子的代价要能被查询」。** **PG 的 `pg_proc.procost` / `prorows` 让 planner 能给每个函数估计代价**，**从而选最低代价的执行路径**；**TE 的 C API 只说「怎么算」，不说「多贵」**。

**这个差距对 agent 系统极其关键**：**agent 的工具调用也需要「代价估计」**——**「调这个工具大概要多久、多少钱、多少 token」**——**否则 agent 无法在多个工具之间做合理选择**。

对 agent 工程最直接的价值有五条。其一，**「用不透明句柄隔离实现」**：agent 的组件边界用句柄而非内部对象。其二，**「多绑定共享一份核心」**：agent 的多种前端要共享核心逻辑。其三，**「用特殊值表示跳过」**：agent 的可选步骤用统一签名 + 空值。其四，**「执行上下文显式传递」**：agent 的并发调用要能指定执行上下文。其五，**「调用要有代价估计」**：agent 的工具选择要靠代价判断。**
