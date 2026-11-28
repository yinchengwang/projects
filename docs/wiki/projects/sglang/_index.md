---
project: sglang
page_type: overview
display_name: SGLang
repo: https://github.com/sgl-project/sglang
license: Apache-2.0
language: Python
stars: 38921
stars_as_of: 2026-11-29
refs:
  - path: python/sglang/srt/managers/scheduler.py
    symbols: [Scheduler]
  - path: python/sglang/srt/mem_cache/radix_cache.py
    symbols: [RadixCache]
  - path: python/sglang/srt/mem_cache/memory_pool.py
    symbols: [ReqToTokenPool, KVCache]
  - path: python/sglang/srt/managers/io_struct.py
    symbols: [BaseReq, BaseBatchReq]
---

# SGLang

## 一句话职责

GPU 上跑大模型的高吞吐推理引擎：它的特色是**把「文本 ↔ token」这一层也拆成独立进程**，并用**基数树前缀缓存 + 连续批 + PD 分离**三件套把吞吐拉到极致。

## 机制是什么

sglang 与 vllm 解决同一个问题——**「怎么让 GPU 每一毫秒都在算有用的 token」**——但选了不同的路径。**两者的差别不是细节，而是架构取向。**

**vllm 的取向是「薄前端 + 厚引擎」**：OpenAI 兼容层薄得像一层膜，核心是引擎进程里的调度循环、KV 块池、注意力后端。**sglang 的取向是「多进程 + 各自专职」**：tokenizer manager、detokenizer manager、scheduler 三个独立进程，各自的协议定义在 `io_struct.py` 一个文件里。

**这个多进程选择带来的不只是工程复杂度，而是能力。** 因为 tokenizer 是独立进程，**它可以在不重启 GPU 侧的前提下单独扩展**——多模态输入的预处理、prompt 模板渲染、tokenizer 插件，全都在这个进程里。**vllm 把这些都塞在引擎进程的前端，扩不动。**

**第二个特色是基数树前缀缓存**（见 [c01](c01-radix-cache.md)）。vllm v1 用的是「内容哈希 → 块」的映射表，**sglang 用的是一棵压缩路径的树**。这个差别不是实现细节——**它决定了淘汰必须是结构性的**（扔一个节点会连带失效整棵子树），从而催生了 sglang 那套把「结构优先级」排在「时间优先级」前面的多级淘汰策略（见 [c03](c03-evict-policy.md)）。

**第三个特色是 PD 分离**（prefill / decode disaggregation，见 [f03](f03-disaggregation.md)）：**prefill 机器与 decode 机器可以分开部署**，中间靠 KV 传输衔接。这解决的是一个很具体的部署问题——**prefill 是计算密集的（长 prompt），decode 是带宽密集的（逐 token），两者的最优硬件配比不同**。合在一个进程里就必须用同一套硬件伺候两种截然不同的负载。

**第四个特色是它的注意力后端注册表是「模块级常量字典」而不是类注册器**（见 [e01](e01-attn-backend-contract.md)）——这与 vllm 的 `AttentionBackend` 类层次形成鲜明对比。**sglang 选择了「数据驱动」而非「继承驱动」**。

**sglang 相对 vllm 的代价是：多进程带来的序列化开销、每个组件都要单独部署与监控、以及大量子系统（分层缓存、投机解码的十几种变体、分布式形态）带来的复杂度。**

## 怎么实现的

本文库按下列顺序组织 **7 个机制域、共 25 篇机制页**：

**A 进程与调度骨架**（4 篇）→ **B 调度策略与批构造**（3 篇）→ **C 前缀缓存与内存池**（4 篇）→ **D 模型执行与权重加载**（3 篇）→ **E 注意力与算子后端**（4 篇）→ **F 分布式与数据并行**（3 篇）→ **G 服务入口与 API**（4 篇）。

**A 组是 sglang 最特别的部分。** `Engine` 门面负责拉起子进程（`_launch_subprocesses` / `_launch_scheduler_processes` / `_launch_detokenizer_subprocesses`）；`Scheduler` 是调度器主循环；`TokenizerManager` 在独立进程里做分词与多模态广播；`DetokenizerManager` 在又一个进程里做增量解码。**「三层文本处理」是 sglang 与 vllm 最直观的结构差异。**

**B 组讲「先服务谁」与「批是什么」。** `SchedulePolicy` 有缓存感知与缓存无关两种策略；`ScheduleBatch` 是批对象本身；`io_struct.py` 是三个进程之间的全部消息契约。

**C 组是 sglang 的性能命脉。** [c01](c01-radix-cache.md) 基数树、[c02](c02-base-prefix-cache.md) 抽象契约、[c03](c03-evict-policy.md) 淘汰策略（含引用论文的 T-LRU 与成本感知的 StateCost）、[c04](c04-memory-pool.md) 物理内存池。

**D 组讲模型执行。** `ModelRunner` 与 `ForwardBatch` 把请求切成 GPU 能吃的张量；权重加载器家族有六种；**CUDA 图捕获**消掉每步几千次 kernel launch 的开销。

**E 组讲注意力与 MoE。** 后端契约与注册表、FlashInfer / FlashAttention 两个具体后端、MoE 的路由与分组 kernel。

**F 组讲分布式。** 张量并行 worker、数据并行控制器、**PD 分离**。

**G 组讲服务入口。** OpenAI 兼容 chat、**四十多个函数调用格式检测器**、可观测（指标与 trace）、采样。

**盘点范围**：`python/sglang/` 下约 9741 个 py 文件、195 万行（不含 `tests/`、`scripts/`）。另有 `python/sglang/kernels/`（387k 行，CUDA/Triton kernel）与 `python/sglang/multimodal_gen/`（391k 行，多模态生成模型）——**两块都是 kernel 与模型定义，不是 sglang 的机制**，故只作为 D/E 组的背景提及，不建页。

## 关键取舍

**sglang 最重要的取舍是「多进程换能力」。** 三个独立进程意味着更多的序列化、更复杂的部署与监控，但换来了**每个子系统可以独立扩展与独立重启**，以及**多模态预处理不受 GPU 侧牵制**。

**第二个取舍是「基数树换精确淘汰」。** 哈希表能精确扔掉任意块，基数树则让前缀复用零冗余，但代价是淘汰变成结构决策。**这个取舍在 sglang 上是划算的**——因为「同一系统提示词被所有会话共享」这个负载形态下，前缀复用的收益远大于精确淘汰的收益。

**第三个取舍是「数据驱动而非继承驱动的后端注册」。** `ATTENTION_BACKENDS` 是一个常量字典，加一个后端就是加一条数据；vllm 的 `AttentionBackend` 类层次加一个后端要继承一串方法。**前者更扁平，后者更类型安全**。

**第四个取舍是「功能广度」。** sglang 有分层缓存（HiCache）、十几种投机解码变体、PD 分离、多种分布式形态。**每一种都是真实的部署需求**，但也意味着维护成本与文档成本。

**与主核（多模态数据库内核）的关系**：两者在「有限的缓存空间装不下所有可缓存的东西」这个问题上同构，但答案差很远。**主核的 buffer pool 是平铺的页数组 + 页号映射，淘汰是逐页独立的 LRU；sglang 的前缀缓存是结构化的树，淘汰必须考虑分支**——所以 sglang 需要那套多级排序策略，而主核不需要。**当缓存从「平铺的资源」变成「有结构的状态」时，回收策略的复杂度会跳一个量级。**

**与 AI 工程的关系**：sglang 的四个机制对 agent 直接有用。其一，**基数树前缀缓存**——agent 的系统提示词 + 工具定义是巨大的公共前缀，缓存命中与否差着一个数量级的成本。其二，**「多进程各自专职」**——agent 的工具执行、模型调用、记忆检索本就该是独立进程，**模型侧的崩溃不该带崩工具链**。其三，**PD 分离的思路**——agent 的「上下文预处理」与「逐 token 生成」同样是两种截然不同的负载。其四，**「缓存是加速器不是正确性依赖」**——这条已编码进 `CacheRequestOutcome`（只有 SUCCESS 与 ABORT），记忆写失败不该让 agent 挂掉。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/entrypoints/engine.py` | `Engine` | 引擎门面与子进程拉起 |
| `python/sglang/srt/managers/scheduler.py` | `Scheduler` | 调度器主循环 |
| `python/sglang/srt/managers/tokenizer_manager.py` | `TokenizerManager` | 分词与请求状态 |
| `python/sglang/srt/managers/schedule_policy.py` | `SchedulePolicy` | 调度策略 |
| `python/sglang/srt/managers/schedule_batch.py` | `ScheduleBatch` | 批对象 |
| `python/sglang/srt/managers/io_struct.py` | `BaseReq` / `BaseBatchReq` | 进程间消息契约 |
| `python/sglang/srt/mem_cache/radix_cache.py` | `RadixCache` | 基数树前缀缓存 |
| `python/sglang/srt/mem_cache/base_prefix_cache.py` | `PrefixCacheTrait` | 前缀缓存能力契约 |
| `python/sglang/srt/mem_cache/evict_policy.py` | `EvictionStrategy` | 淘汰策略抽象 |
| `python/sglang/srt/mem_cache/memory_pool.py` | `ReqToTokenPool` / `KVCache` | 物理内存池 |
| `python/sglang/srt/model_executor/model_runner.py` | `ModelRunner` | 模型前向执行 |
| `python/sglang/srt/layers/attention/attention_registry.py` | `ATTENTION_BACKENDS` | 注意力后端注册表 |
| `python/sglang/srt/managers/data_parallel_controller.py` | `DataParallelController` | 数据并行控制 |
| `python/sglang/srt/disaggregation/decode.py` | `SchedulerDisaggregationDecodeMixin` | PD 分离的 decode 侧 |
| `python/sglang/srt/entrypoints/openai/serving_chat.py` | `OpenAIServingChat` | OpenAI 兼容 chat |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 文档：RadixAttention 与前缀缓存](https://docs.sglang.ai/advanced_features/radix_attention.html)
- [sglang 文档：服务端参数](https://docs.sglang.ai/advanced_features/server_arguments.html)
- [论文：SGLang / RadixAttention（SOSP'24）](https://arxiv.org/abs/2312.07104)

## 与主核 / AI 的关系

sglang 与主核的共同点是**都在做资源调度与缓存管理**，但两者的缓存里装的东西完全不同，而这个差别决定了它们几乎所有后续设计。

**「缓存内容的类型性」是根本差别。** 主核的 buffer pool 页是**数据库文件的内容**，任何事务读它都读得懂；sglang 的 KV 页是**特定模型在特定 tokenizer 下的键值向量**，只被「同模型 + 同 tokenizer + 同 attention 变体」的请求读懂。**这直接导致 sglang 的缓存接口需要 `_check_compatible` 这样的兼容性检查，而主核不需要**——**「缓存内容带类型」是 sglang 更复杂的一个根源**。

**「结构化 vs 平铺」决定淘汰复杂度。** 主核逐页独立淘汰，sglang 丢一个节点就失效一整条分支，**所以 sglang 的淘汰策略必须把「结构优先级」排在「时间优先级」之前**（LFU 把命中次数放前面、SLRU 分保护区、T-LRU 算分支预算）。**主核的 LRU 相对粗糙，这是它的优势不是缺陷**——因为它的缓存是平铺的。

**「页大小由硬件布局决定」两边一致。** 主核的页大小由存储介质与文件系统决定，sglang 的页大小由 KV 布局决定。**两边都只能在页边界上复用**——主核表现为「不能读半页」，sglang 表现为 `RadixKey.page_aligned`。**存储布局决定复用粒度，这条规律跨领域完全一致**。

**「失败代价」的方向相反。** 数据库缓存丢失 → 读盘；sglang 缓存丢失 → 重算 prefill，**TTFT 可能从 200ms 变成 10s**。**代价越高，越值得为缓存留空间**——这解释了为什么 sglang 的淘汰策略精细到「按下一轮预期用量留缓存」，而主核的 LRU 相对粗糙。

**「多进程」与「多进程」的差别。** sglang 把 tokenizer/detokenizer/scheduler 拆开是**为了能力**（各自独立扩展）；PostgreSQL 把后端进程拆开是**为了资源隔离与并行**（每个 backend 独占内存与 CPU）。**sglang 的进程间是消息传递的松耦合，PostgreSQL 的是共享内存的紧耦合**——前者序列化开销大但故障域独立，后者反之。

对 agent 工程最直接的价值有五条。其一，**基数树前缀缓存是 agent 成本结构里最大的单项优化**——系统提示词与工具定义是巨大的公共前缀。其二，**「多进程各自专职」**——agent 的模型侧崩溃不该带崩工具链。其三，**「缓存是加速器不是正确性依赖」**（已编码进 `CacheRequestOutcome`），记忆写失败不该让 agent 挂掉。其四，**PD 分离的思路**——agent 的「上下文预处理」与「逐 token 生成」同样是两种截然不同的负载。其五，**「淘汰是结构性的」**——agent 的会话树里根节点缓存价值远高于叶子，不能按 LRU 简单扔。
