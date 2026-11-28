---
project: llama.cpp
page_type: overview
display_name: llama.cpp
repo: https://github.com/ggml-org/llama.cpp
license: MIT
language: C++
stars: 135971
stars_as_of: 2026-11-29
refs:
  - path: ggml/src/ggml.c
    symbols: [ggml_context]
  - path: ggml/src/ggml-backend.cpp
    symbols: [ggml_backend_sched]
  - path: src/llama-memory.h
    symbols: [llama_memory_i]
---

# llama.cpp

## 一句话职责

在任意设备上跑大模型：把 GGUF 权重装进显存、构造计算图、在 CPU 或 GPU 上执行、采样出 token——**一个二进制，零依赖，到处可编译**。

## 机制是什么

llama.cpp 与本库所有 AI 类项目的差别是**它不属于「Python 时代」**。**vllm、sglang、lmdeploy 都是 PyTorch 时代的产物**——**用 Python 编排、用 PyTorch 张量表达中间结果、GPU kernel 多为自研或第三方**。

**llama.cpp 是「C/C++ 时代」的最后一个大型代表**：*整个计算栈从图构建到 kernel 调度都在 C++ 里，没有 Python 参与热路径。* **GGML 张量库（44 万行）不是 llama.cpp 的附属品，而是它的地基**。

**这个定位带来三组独有机制**：

1. **手写的计算图**。*张量是「一块内存 + 一串维度 + 一串字节步长 + 一个 op」；图是手写的节点序列，不是 autograd 追踪出来的。* **代价是没有反向传播；收益是完全可预测——图的形状在构造期就定了。**
2. **跨后端的图分割**。*同一个计算图要能在 CPU、CUDA、Metal、Vulkan、OpenCL 上跑，调度器把图切成若干段，每段交给一个后端，段间搬运数据。*
3. **统一的记忆抽象**。*KV cache、Mamba 的循环状态、混合模型的状态被统一成 `llama_memory_i` 这一个接口，六个操作（增、删、复制、移位、分叉、只保留）覆盖全部需求。* **这是 2024 年 llama.cpp 最重要的架构演进。**

**还有一点必须先说清：llama.cpp 的「上下文」是「一次推理会话」，不是「引擎」。** *vllm 的引擎长期存在、请求流过；llama.cpp 的 context 持有 KV cache、计算图缓冲、线程池、backend buffer。* **所以它天然是单租户的**——**多请求调度是 `llama-server` 在这之上自己实现的**。

## 怎么实现的

本文按下列顺序组织 **6 个机制域、共 13 篇机制页**：

**A GGML 张量与计算图（2 篇）**、**B 后端调度与内存分配（2 篇）**、**C 模型装载与词表（2 篇）**、**D 上下文与推理循环（2 篇）**、**E 记忆抽象与 KV 缓存（3 篇）**、**F 采样与对话模板（2 篇）**。

*这个顺序不是随意的：A 决定「数据怎么摆」，B 决定「放在哪个设备上」，C 决定「权重从哪来」，D 决定「一次算哪些 token」，E 决定「历史存在哪」，F 是最外面两层壳。*

**A 组讲「计算图」。** `ggml_tensor` 的核心是 **`ne[]`（元素数）与 `nb[]`（字节步长）分开存**，*注释里的公式 `nb[1] = nb[0] * (ne[0] / ggml_blck_size(type)) + padding` 说明量化按块、行首对齐两件事同时成立。* **CPU 后端**那一篇讲**三十多个 `ggml_cpu_has_*` 能力探测函数**（多为编译期常量，因为要为每种指令集编一份专用二进制）、**手写线程池**（不用 OpenMP 是为了能编到 WASM 与嵌入式）、以及 **MoE 专用的 `mul_mat_id`**。

**B 组讲「多设备」。** `ggml_backend_sched` 的状态里有一整套「每个张量在每个后端的副本」与「上一轮分配的备份」，*`op_offload` 兜底、`prefetch_events` 把设备间拷贝与计算重叠、`cur_copy` / `next_copy` 是流水线双缓冲。* **内存分配**那一篇讲**三个分配器**——*静态、动态、图分配*——**图分配器的洞察是「中间张量的生命周期是栈式的，算完就还」**，*而空闲块按地址排序是为了加速相邻块合并。*

**C 组讲「模型从哪来」。** `llama_model_loader` 的七个 `TENSOR_*` 标志承担了全部特殊逻辑（*不必需 / 重复 / 跳过 / 虚拟 / 允许变形 / 惰性读取 / 无 scale*），*边界校验防的是「文件损坏或不完整」，权重按层序排序是为改善 IO 局部性。* **词表**那一篇讲**六种分词算法**（SPM / BPE / WPM / UGM / RWKV / PLaMo），*`llm_bigram_spm` 的同分 tiebreak 保证分词确定性（否则前缀缓存的键会不稳定），`llm_symbol` 用双向链表 + 指向原文本的指针实现零拷贝，SPM 因为合并决策依赖当前文本所以要有 session 而 BPE 不需要。*

**D 组讲「上下文」。** `llama_cparams` 是 76 行的纯参数清单，*`n_ctx` 与 `n_ctx_seq` 分开让一个上下文能跑多个序列，`n_batch` 与 `n_ubatch` 分开让一次调用能切成多段执行，`n_rs_seq` 与 `rs_replay` 是循环模型回滚的两种策略（存快照 vs 重算）。* **批结构**那一篇讲**llama.cpp 的批是「token 集合」而不是「请求集合」**，*`llama_ubatch` 用 SoA 布局（所有 token 的位置放一起）便于送进 GPU，`pos` 是 `[n_tokens * n_pos]` 以支持 M-RoPE 的多轴位置（序列位、图像 y、图像 x）。*

**E 组讲「记忆」。** **`llama_memory_i` 是本组最有价值的抽象**：*六个操作覆盖了推理对记忆的全部需求，`get_can_shift` 这个能力位回答了「KV cache 能移位而循环状态不能」，`apply()` 是唯一允许修改记忆的方法（准备与提交分离）。* KV 缓存实现里 **`pool_idxs_data` / `pool_mask_data` / `pool_pos_data` 三个平行数组**分别是「物理下标 / 有效性 / 逻辑位置」，*移位用 gather 计算图表达而不是 memcpy。* 循环状态那篇讲**「累积语义不可撤销」**与**混合模型里「整体能力是各部分的合取」**。

**F 组讲「输出」。** **采样器链**把二十多种采样器（*greedy / temp / top-k / top-p / min-p / typical / mirostat / penalties / grammar / dry / xtc / infill …*）串成一条链，*每种采样器都有 CPU 遍历与 GPU 计算图两条路径，还有 `llama_sampler_backend_probe_graph` 之类的探测函数。* **对话模板**那一篇讲*Jinja 与 legacy 双路径、自建的 Jinja 引擎（`common/jinja/`，不用 Minja）、以及用 PEG 解析器替代正则来解析模型输出。*

**盘点范围**：`llama.cpp/` 下 877 个 C/C++ 文件、约 57 万行（*`ggml/src/` 44.1 万行、`src/` 7.3 万行、`common/` 3.7 万行*）。*`tests/`、`examples/`、`tools/`、`media/`、`docs/` 不建页。*

## 关键取舍

**llama.cpp 最重要的取舍是「纯 C/C++ + 零依赖」。** *依赖 Minja 或 OpenMP 都会让「一个二进制、任何编译器、任何设备」这个定位打折。* **自建 Jinja 引擎（7000 行）、自建线程池、自建 ggml**——*代价是维护成本，收益是「Mac 上 `brew install llama.cpp` 就能跑，树莓派上 `./build.sh` 就能跑」。*

**第二个取舍是「手写前向而非 autograd」。** *PyTorch 的 autograd 是为训练设计的，推理时它的大部分能力是纯开销。* **llama.cpp 直接不要它**——*代价是「不能训练、不能自动微分」，收益是「图完全可预测、可以任意切分到多设备」。*

**第三个取舍是「先建图后执行」。** *这让「算子融合、图分割、跨设备搬运」成为可能，代价是「所有中间张量的内存必须同时存在」*——**所以必须有图分配器来复用。**

**第四个取舍是「上下文即会话」。** *这换来了极简的推理循环与可预测的显存占用，代价是「不能服务多请求」*——**多租户是 `llama-server` 的事，不是核心的事**。

**与主核（多模态数据库内核）的关系**：**两者在「逻辑位置到物理槽位的映射」「记忆的六种操作」「准备与提交分离」「能力位代替类型判断」四个问题上给出同构的答案**，*但代价结构完全不同。* **数据库的批是「元组集合」且逐行流过算子；llama.cpp 的批是「token 集合」且所有中间张量同时驻留**——*这决定了数据库不需要图分配器而 llama.cpp 必须要。* **数据库的固定大小共享内存池与 llama.cpp 的按需增长是两种哲学**——*前者适合负载稳定的 OLTP，后者适合波动大的推理。*

**与 AI 工程的关系**：**llama.cpp 的六个机制对 agent 系统直接有用**。*其一，**统一记忆抽象**——*agent 的会话上下文管理只需要这六种操作，别的不必实现。* 其二，**「能力位代替类型判断」**——*agent 的状态存储若要支持多种后端，要用能力查询而不是类型分支。* 其三，**「准备与提交分离」**——*agent 的上下文变更要先校验再提交，失败不能留半成品。* 其四，**「分词必须确定性」**——*agent 的前缀缓存依赖 token 序列稳定，同分合并的 tiebreak 不能省。* 其五，**「采样器链」**——*agent 的结构化输出应该作为采样链上的一环（语法约束就是改分数），而不是生成后再校验再重试。*

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ggml/src/ggml.c` | `ggml_context` | 张量分配与生命周期 |
| `ggml/src/ggml-impl.h` | `ggml_cgraph` | 计算图结构 |
| `ggml/src/ggml-backend.cpp` | `ggml_backend_sched` | 跨后端调度与图分割 |
| `ggml/src/ggml-alloc.c` | `ggml_gallocr_new` | 图分配器（中间张量复用） |
| `src/llama-model-loader.h` | `llama_model_loader` | 模型装载与权重标志 |
| `src/llama-vocab.cpp` | `llama_vocab` | 词表与六种分词器 |
| `src/llama-cparams.h` | `llama_cparams` | 上下文参数 |
| `src/llama-batch.h` | `llama_ubatch` | 实际执行单元 |
| `src/llama-memory.h` | `llama_memory_i` | 统一记忆接口 |
| `src/llama-kv-cache.cpp` | `llama_kv_cache` | KV 缓存实现 |
| `src/llama-sampler.cpp` | `llama_sampler_chain_init` | 采样器链 |
| `common/chat.cpp` | `common_chat_templates_init` | 对话模板 |

## 参考

- [llama.cpp 源码仓库](https://github.com/ggml-org/llama.cpp)
- [llama.cpp 文档](https://github.com/ggml-org/llama.cpp/blob/master/README.md)
- [GGML 项目](https://github.com/ggml-org/ggml)
- [llama.cpp 论文（arXiv:2306.00802）](https://arxiv.org/abs/2306.00802)
---
project: llama.cpp
page_type: overview
display_name: llama.cpp
repo: https://github.com/ggml-org/llama.cpp
license: MIT
language: C++
stars: 135971
stars_as_of: 2026-11-29
refs:
  - path: ggml/src/ggml.c
    symbols: [ggml_context]
  - path: ggml/src/ggml-backend.cpp
    symbols: [ggml_backend_sched]
  - path: src/llama-memory.h
    symbols: [llama_memory_i]
---

# llama.cpp

## 与主核 / AI 的关系

llama.cpp 与主核（多模态数据库内核）在四个核心问题上给出同构的答案，但代价结构完全不同——**这四个同构点恰好是本组 13 篇机制页的骨架**。

**其一，逻辑位置到物理槽位的映射。** 数据库是「页号 → 页帧号」（buffer mapping），llama.cpp 是「序列位置 → 池内单元格」（`pool_idxs_data`）。**两边都是「密集有序 → 用数组而非哈希表」**，也都用独立的有效性位来筛掉已删除的条目。

**其二，记忆的六种操作。** 数据库的缓冲池接口是「读页、写页、钉住、释放」；llama.cpp 的 `llama_memory_i` 是「增、删、复制、移位、分叉、只保留」。**两边都是「操作集小而正交，实现可以任意不同」**——*数据库底下是堆表、索引、TOAST；llama.cpp 底下是 KV cache、循环状态、混合状态。*

**其三，准备与提交分离。** 数据库靠 WAL（先写日志、提交时写标记）；llama.cpp 靠 `apply()`（`init_batch` 只算「要做什么」，`apply` 才真正改）。**这让「失败不改」与「先算清楚再执行」成为可能**——llama.cpp 的 `init_full` 甚至用这个机制模拟满缓存来分配最坏情况的缓冲区。

**其四，能力位代替类型判断。** 数据库的 `amcanparallel` / `amcaninclude` 是能力位；llama.cpp 的 `get_can_shift` 是能力位。**「能不能做某件事由实现回答，不由调用方猜」**。

**但有一处代价结构的差别值得点明：中间数据的驻留方式。** **PostgreSQL 的算子逐行流过，中间结果是一个元组；llama.cpp 的每个节点是一个完整张量，所有中间张量同时驻留**——**这决定了数据库不需要「图分配器」，而 llama.cpp 必须有**（见 [b02](b02-alloc-pool.md)）。

**另有一处差别在内存哲学：数据库用固定大小的共享内存池，llama.cpp 用按需增长的分配器。** **前者适合负载稳定的 OLTP（可预测的运维），后者适合波动大的推理（可控的峰值）**。

**对 AI 工程，llama.cpp 的六个机制直接可用。** 其一，**统一记忆抽象**——agent 的会话上下文管理只需要六种操作。其二，**「能力位代替类型判断」**——agent 的状态存储要用能力查询而不是类型分支。其三，**「准备与提交分离」**——agent 的上下文变更要先校验再提交。其四，**「分词必须确定性」**——agent 的前缀缓存依赖 token 序列稳定。其五，**「采样器链」**——agent 的结构化输出应作为采样链上的一环，而非生成后校验重试。其六，**「SoA 布局」**——agent 的张量数据布局要按访问模式组织。
