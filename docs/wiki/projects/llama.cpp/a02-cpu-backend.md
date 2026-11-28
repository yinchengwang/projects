---
project: llama.cpp
feature: cpu-backend
title: CPU 后端与线程池
page_type: feature
schema_version: 1
refs:
  - path: ggml/src/ggml-cpu/ggml-cpu.c
    symbols: [ggml_graph_compute]
  - path: ggml/src/ggml-backend.cpp
    symbols: [ggml_backend_sched]
---

# CPU 后端与线程池

## 一句话职责

在 CPU 上执行计算图：探测可用的 SIMD 指令集、划分线程、把一个算子拆成若干块并行计算。

## 机制是什么

**CPU 后端是 llama.cpp 的「保底」——也是很多设备上的主力**。**树莓派、Mac 的部分场景、纯 CPU 服务器都在用它**。

**CPU 上跑矩阵乘的第一件事是「知道你的 CPU 支持什么指令集」**：

- **x86**：AVX / AVX2 / AVX512 / AVX512_BF16 / AVX512_VNNI / AVX-VNNI / F16C / FMA / SSE3 / SSSE3 / BMI2 / DOTPROD；
- **ARM**：NEON / ARM-FMA / SVE / SME / SME2 / FP16 加速；
- **RISC-V**：RVV（向量扩展）；
- **IBM**：VSX / VXE；
- **WASM**：SIMD；
- **其他**：llamafile（可执行的运行时格式）。

**「不同的指令集支持不同的数据类型与不同的量化格式」**——**AVX512_BF16 能加速 bf16，AVX512_VNNI 能加速 int8 矩阵乘，SVE 能加速 fp16**。**所以「探测能力」直接决定「用哪个 kernel」**。

**第二个问题是「线程怎么分」。** **一个 4096×4096 的矩阵乘在 16 核机器上怎么并行？**

**答案是「按行分块」**——**每个线程负责一批行**。**这是最简单的并行策略，也是最有效的**（因为矩阵乘的行之间完全独立）。

**第三个问题是「算子内部的粒度」**。**有些算子（如 softmax、norm）是在行内做的，只能按行分；有些算子（如大矩阵乘）还能在列方向再分**。

**第四个问题是「小算子不要起线程」**。**一个 10×10 的矩阵乘，起 16 个线程的开销比计算本身还大**。**所以要有「阈值」**——**小于某个尺寸就用单线程**。

## 怎么实现的

**`ggml_graph_compute` 是 CPU 后端的主入口**（在 `ggml/src/ggml-cpu/ggml-cpu.c`，共 4100 行）。

**核心抽象是 `ggml_cplan`**——**「计算计划」**：

```c
struct ggml_cplan {
    size_t    work_size;      // size of work buffer, calculated by `ggml_graph_plan()`
    uint8_t * work_data;      // work buffer, to be allocated by caller before calling to `ggml_graph_compute()`
    int       n_threads;      // number of threads
    struct ggml_threadpool * threadpool;
};
```

**注意 `work_size` 与 `work_data` 分离**——**计划只算「需要多少工作缓冲」，实际分配由调用方做**。**这是「计划与执行分离」在 ggml 里的体现**（与 [a01](a01-tensor-graph.md) 的「先建图后执行」一致）。

**`ggml_graph_plan` 负责算这个计划**——**它遍历整张图，累加每个节点的工作缓冲需求**。**「先算总量再分配」避免了一次次扩容**。

**线程池 `ggml_threadpool` 是自实现的**——**不是 OpenMP、不是 std::thread 池**，**而是手写的线程池**。**原因很实际：llama.cpp 要在 Windows、macOS、Linux、WASM 上都能编译，**而 OpenMP 在各平台的支持状况参差不齐**（尤其 WASM 与某些 macOS 工具链）。

**「手写线程池」的另一个原因是「要能精确控制线程亲和性」**——**在 NUMA 机器上，把线程绑到对应的 NUMA 节点能显著提升内存带宽利用率**。

**`ggml_numa_node` / `ggml_numa_nodes` 结构存在**——**NUMA 拓扑的表示**。**`ggml_numa_init` 在 `src/llama.cpp` 里被调用**（见 [c01](c01-model-loader.md)）。

**`ggml_barrier` 是自实现的同步屏障**——**OpenMP 的 `omp barrier` 在某些平台上不可用或行为不一致**。

**「能力探测」是一整套 `ggml_cpu_has_*` 函数**：

```c
ggml_cpu_has_avx / avx2 / avx512 / avx512_bf16 / avx512_vbmi / avx512_vnni
ggml_cpu_has_avx_vnni / avx512_vbmi
ggml_cpu_has_sse3 / ssse3 / fma / f16c / bmi2 / dotprod / matmul_int8
ggml_cpu_has_neon / arm_fma / sve / sme / sme2 / fp16_va
ggml_cpu_has_riscv_v / vsx / vxe / wasm_simd / llamafile
```

**这些函数的返回值是编译期常量**——**因为它们是通过 `#if defined(__AVX512BF16__)` 这样的预处理器判断的**。**「编译期常量而非运行时探测」是一个关键决策**：

- **好处**：**编译器能基于这些常量做特化、消除分支**；
- **代价**：**必须为每种指令集编译一份二进制**（这就是 ggml 的「多后端多份编译」策略）。

**「运行时探测」（如用 CPUID）会得到同样的信息，但没法用于编译期特化**。**llama.cpp 选了编译期**——**「因为 CPU 指令集在编译时就可以确定目标机器的情况」**。

**但有些探测确实是运行时的**：

```c
ggml_cpu_get_sve_cnt    // SVE 的向量长度是运行时才知道的
ggml_cpu_get_rvv_vlen   // RVV 的向量长度同理
```

**SVE 与 RVV 的向量长度是运行时属性**（SVE 支持 128 到 2048 位的可变长度向量）——**这必须运行时探测**。

**「类型转换函数」是一整套 `ggml_cpu_*_to_*`**：

```c
ggml_cpu_fp32_to_fp16 / fp16_to_fp32
ggml_cpu_fp32_to_bf16 / bf16_to_fp32
ggml_cpu_fp32_to_fp32 / fp32_to_i32
ggml_cpu_bf16_to_vec_dot_type
```

**「`ggml_cpu_bf16_to_vec_dot_type`」特别有意思**——**「把 bf16 转成「用于向量点积的类型」」**。**这说明「点积用哪种精度」是一个运行时决定的策略**——**AVX512_BF16 用 bf16 硬件指令，SVE 用 bf16 标量扩展，其他平台可能退回 fp32**。

**「数据访问辅助函数」`ggml_get_f32_1d` / `ggml_get_f32_nd` / `ggml_get_i32_1d` / `ggml_get_i32_nd`**——**「按维度索引取元素」的辅助**。**它们处理「张量可能是非连续的」**。

**`ggml_deinterleave_f32` 是「解交织」**——**把 `[a0, b0, a1, b1, ...]` 重排成 `[a0, a1, ..., b0, b1, ...]`**。**这是 SIMD 布局转换的标准操作**——**「多分量打包在一个数组里」是量化与向量化的通用手法**。

**「矩阵乘的实现分两层」**：

- **`ggml_compute_forward_mul_mat`**：**主入口**；
- **`ggml_compute_forward_mul_mat_one_chunk`**：**单块计算**；
- **`ggml_compute_forward_mul_mat_scale`**：**带 scale 的变体**；
- **`ggml_compute_forward_mul_mat_id`**：**「按索引取列」的变体**（MoE 用）；
- **`ggml_compute_forward_mul_mat_id_one_chunk`** / **`_scale`**：**同理**。

**「`mul_mat_id` 是 MoE 专用的矩阵乘」**——**它不是「乘一个矩阵」，而是「每个 token 乘不同的专家矩阵」**——**这正是 [sglang 的 e04](e04-moe-kernels.md) 讲的分组 GEMM 在 CPU 上的形态**。

**`mmid_row_mapping` 结构是 `mul_mat_id` 的映射表**——**「token → 专家 → 专家矩阵的行范围」**。

**`ggml_try_fuse_ops` 是「尝试融合算子」**——**把可以合并的节点合并，减少中间张量**。**这在 CPU 上尤其重要，因为 CPU 上内存带宽是主要瓶颈**。

**`ggml_compute_state` 是「计算状态」**——**保存线程本地的状态**。

## 关键取舍

**源码事实：** `ggml/src/ggml-cpu/ggml-cpu.c` 共 4100 行；主入口 `ggml_graph_compute`；核心结构 `ggml_cplan`（含 `work_size` / `work_data` / `n_threads` / `threadpool`）、`ggml_threadpool`、`ggml_compute_state`、`ggml_numa_node` / `ggml_numa_nodes`、`mmid_row_mapping`。

**源码事实：** 能力探测函数含 `ggml_cpu_has_avx` / `_avx2` / `_avx512` / `_avx512_bf16` / `_avx512_vbmi` / `_avx512_vnni` / `_avx_vnni` / `_sse3` / `_ssse3` / `_fma` / `_f16c` / `_bmi2` / `_dotprod` / `_matmul_int8` / `_neon` / `_arm_fma` / `_sve` / `_sme` / `_sme2` / `_fp16_va` / `_riscv_v` / `_vsx` / `_vxe` / `_wasm_simd` / `_llamafile`。

**源码事实：** 运行时探测含 `ggml_cpu_get_sve_cnt` / `ggml_cpu_get_rvv_vlen`；类型转换含 `ggml_cpu_fp32_to_fp16` / `_fp16_to_fp32` / `_fp32_to_bf16` / `_bf16_to_fp32` / `_fp32_to_i32` / `_bf16_to_vec_dot_type`；访问辅助 `ggml_get_f32_1d` / `_nd` / `ggml_get_i32_1d` / `_nd` / `ggml_deinterleave_f32`。

**源码事实：** 矩阵乘分 `ggml_compute_forward_mul_mat` / `_one_chunk` / `_scale`，MoE 变体 `ggml_compute_forward_mul_mat_id` / `_one_chunk` / `_scale`；另有 `ggml_try_fuse_ops` / `ggml_barrier`。

**架构推论：** 「能力探测是编译期常量」是**「为每种硬件编译一份专用二进制」**的必然结果。**这解释了 llama.cpp 的构建方式：CMake 会在检测到支持 AVX512 时额外编一份**。**「一份通用二进制 vs 多份专用二进制」的取舍，llama.cpp 选了后者**。

**架构推论：** 「自建线程池而非用 OpenMP」是**「可移植性优先」**的推论。**OpenMP 在 Windows 的 MSVC 上支持有限、在 WASM 上不可用、在某些交叉编译工具链上有问题**。**手写线程池是「在所有目标平台上都能编译」的唯一可靠办法**——**代价是失去 OpenMP 的自动负载均衡**。

**架构推论：** 「`work_size` 与 `work_data` 分离」是**「计划与执行分离」**的体现。**这让「同一个图可以用不同的线程数跑」成为可能**——**计划只算「要多少缓冲」，执行时才决定「用几个线程」**。

**架构推论：** 「小算子不起线程」是**「并行开销 vs 收益」的平衡**。**线程同步（barrier）的成本与算子大小无关**，**所以小算子并行反而更慢**。**主核的并行查询有完全相同的问题**——**PostgreSQL 的并行查询对小表会退化成串行**。

**架构推论：** 「`mul_mat_id` 是 MoE 专用矩阵乘」说明**「MoE 的分组 GEMM 在每个后端都要单独实现」**。**这是一个具体的、跨后端重复的工作**——**sglang 有 `fused_moe_triton`，lmdeploy 有 `FusedMoEImpl`，llama.cpp 有 `mul_mat_id`**。**「同一个算法在每个硬件后端都要重写一遍」是 GPU 时代的普遍成本**。

**架构推论：** 「`bf16_to_vec_dot_type` 说明点积精度是运行时策略」揭示了**「同一数据类型在不同硬件上的最优处理方式不同」**。**bf16 在 AVX512_BF16 上有硬件指令、在 SVE 上是标量扩展、在其他平台上可能要转 fp32**。

**架构推论：** 「`ggml_try_fuse_ops` 融合算子」在 CPU 上尤其重要，**因为 CPU 的瓶颈通常是内存带宽而不是算力**。**「减少中间张量」就是「减少内存往返」**。

对 agent 工程最直接的价值有五条。其一，**「能力探测编译期化」**：agent 若要针对不同 CPU 优化，要考虑多份构建产物。其二，**「自建线程池而非用标准库并行」**：agent 要能编译到 WASM / 嵌入式。其三，**「小算子不起线程」**：agent 的并行粒度要按算子大小自适应。其四，**「同一算法要按后端重写」**：agent 的 MoE 或特殊算子要在每个目标硬件上分别实现。其五，**「融合算子减少内存往返」**：agent 在 CPU 上跑时，**内存带宽往往才是真瓶颈**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ggml/src/ggml-cpu/ggml-cpu.c` | `ggml_graph_compute` | CPU 后端主入口 |
| `ggml/src/ggml-cpu/ggml-cpu.c` | `ggml_cplan` | 计算计划（工作缓冲大小 + 线程数） |
| `ggml/src/ggml-cpu/ggml-cpu.c` | `ggml_threadpool` | 自实现的线程池 |
| `ggml/src/ggml-cpu/ggml-cpu.c` | `ggml_compute_forward_mul_mat` | 矩阵乘主实现 |
| `ggml/src/ggml-cpu/ggml-cpu.c` | `ggml_compute_forward_mul_mat_id` | MoE 的按索引矩阵乘 |
| `ggml/src/ggml-cpu/ggml-cpu.c` | `mmid_row_mapping` | MoE 的 token → 专家 → 行范围映射 |
| `ggml/src/ggml-cpu/ggml-cpu.c` | `ggml_try_fuse_ops` | 算子融合尝试 |
| `ggml/src/ggml-cpu/ggml-cpu.c` | `ggml_barrier` | 自实现的同步屏障 |
| `ggml/src/ggml-cpu/ggml-cpu.c` | `ggml_cpu_has_avx512_bf16` 等 | 指令集能力探测（编译期） |
| `ggml/src/ggml-cpu/ggml-cpu.c` | `ggml_cpu_get_sve_cnt` / `ggml_cpu_get_rvv_vlen` | 向量长度运行时探测 |
| `ggml/src/ggml-cpu/ggml-cpu.c` | `ggml_cpu_bf16_to_vec_dot_type` | 点积精度的运行时策略 |
| `ggml/src/ggml-cpu/ggml-cpu.c` | `ggml_deinterleave_f32` | SIMD 布局的解交织 |
| `ggml/src/ggml-backend.cpp` | `ggml_backend_sched` | 调度器（CPU 段与 GPU 段的边界） |

## 参考

- [llama.cpp 源码仓库](https://github.com/ggml-org/llama.cpp)
- [llama.cpp 源码：ggml/src/ggml-cpu/ggml-cpu.c](https://github.com/ggml-org/llama.cpp/blob/master/ggml/src/ggml-cpu/ggml-cpu.c)
- [llama.cpp 文档：CPU 编译选项](https://github.com/ggml-org/llama.cpp/blob/master/docs/build.md)
- [GGML CPU 后端说明](https://github.com/ggml-org/ggml)

## 与主核 / AI 的关系

llama.cpp 的 CPU 后端与主核（多模态数据库内核）在「**在通用 CPU 上把计算跑快**」这个问题上同构，而且两边面临的是**同一组硬件约束**——**主核也是跑在 CPU 上的**。

**「能力探测决定用哪个 kernel」在主核里有精确对应。** **PostgreSQL 的 `pg_config` 报告编译时的能力**（`--with-lz4` / `--with-zstd` / `--with-jemalloc`），**运行时据此选择压缩算法与分配器**；**llama.cpp 的 `ggml_cpu_has_*` 决定用哪个 SIMD kernel**。**两边都是「编译期决定能力、运行时选择实现」**。

**「多份专用二进制」在主核里对应「不同的构建配置」。** **PostgreSQL 社区有针对不同 CPU 的二进制包**（`-march=x86-64-v2` 等），**Debian/Ubuntu 会针对不同的 CPU 微架构提供不同的 PostgreSQL 包**。**llama.cpp 的 CMake 也一样**——**「按目标 CPU 编译专用版本」是分发层的普遍做法**。

**「自建线程池而非用 OpenMP」在主核里有非常有意思的对照。** **PostgreSQL 有自己的并行实现**——**不是 OpenMP，而是「进程 + 共享内存 + latch」**——**理由与 llama.cpp 不同但结论相似**：

- **llama.cpp 不用 OpenMP**：**为了可移植性**（要编到 WASM、嵌入式、macOS）；
- **PostgreSQL 不用 OpenMP**：**因为它的并行模型需要「进程间共享状态 + 精细的唤醒协议」**，**而 OpenMP 的 fork-join 模型表达不了**。

**两者都得出「通用并行框架表达不了我的并行语义」的结论**——**但一个选择自建线程池，一个选择自建进程模型**。

**「小算子不起线程」在主核里对应 PostgreSQL 的「并行查询的最小表尺寸」。** **PG 的 `min_parallel_table_scan_size`（默认 8MB）**——**表小于这个尺寸就不并行扫描**，**因为并行的启动成本高于收益**。**llama.cpp 的算子尺寸阈值是同一逻辑的另一种表达**。

**「`mul_mat_id` 要在每个后端重写」在主核里有更强的对应：向量化算子要按 CPU 特性分别实现。** **PostgreSQL 的向量化执行有「不同 CPU 用不同指令集的实现」**（AVX2 / AVX512 / ARM NEON / SVE 各一套），**而且用运行时探测决定用哪套**。**llama.cpp 与主核在这个点上高度一致**——**「向量化实现的分发方式」是两边都踩过的坑**。

**「融合算子减少内存往返」在主核里对应 PostgreSQL 的「JIT 融合」与「向量化算子的内存驻留」。** **PG 的 JIT 编译器（LLVM）会做算子融合**——**理由与 llama.cpp 完全相同：CPU 上内存带宽是瓶颈，减少中间物化比减少算术更有价值**。

**「NUMA 感知」是主核比 llama.cpp 更成熟的地方。** **PostgreSQL 有 `numactl` 集成与 `shared_buffers` 的 NUMA 分配策略**；**llama.cpp 的 `ggml_numa_node` 是更基础的版本**——**主要服务于「把线程绑到 NUMA 节点」这一件事**。**「大内存机器上的 NUMA 优化」是数据库与推理引擎共同面对的问题**。

**而有一处主核领先：llama.cpp 的 CPU 路径没有「代价模型」。** **PostgreSQL 的优化器会根据「表多大、 selectivity 多高」决定要不要并行扫描**；**llama.cpp 的 CPU 路径只有「算子多大」这一个静态阈值**。**「按数据统计动态决策」是数据库优化器的独有能力**。

对 agent 工程最直接的价值有五条。其一，**「能力探测编译期化」**：agent 若要针对不同 CPU 优化，要考虑多份构建产物。其二，**「自建线程池而非用标准库并行」**：agent 要能编译到 WASM / 嵌入式。其三，**「小算子不起线程」**：agent 的并行粒度要按算子大小自适应。其四，**「同一算法要按后端重写」**：agent 的 MoE 或特殊算子要在每个目标硬件上分别实现。其五，**「融合算子减少内存往返」**：agent 在 CPU 上跑时，内存带宽往往才是真瓶颈。
