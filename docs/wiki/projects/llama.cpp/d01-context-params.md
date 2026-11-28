---
project: llama.cpp
feature: context-params
title: 上下文与参数
page_type: feature
schema_version: 1
refs:
  - path: src/llama-context.cpp
    symbols: [llama_context_default_params, llama_get_memory]
  - path: src/llama-cparams.h
    symbols: [llama_cparams]
---

# 上下文与参数

## 一句话职责

定义「这次推理用什么配置跑」：上下文长度、批大小、线程数、RoPE 缩放、哪些算子融合——以及上下文的创建与销毁。

## 机制是什么

**llama.cpp 的「上下文（context）」是 vllm / sglang 完全没有的概念**。

**在 vllm 里，引擎是全局的、长期存在的；请求是流过引擎的。** **在 llama.cpp 里，「上下文」是一次推理会话的全部状态**：**KV cache、计算图缓冲、线程池、backend buffer**。

**这个差别非常重要，它决定了 llama.cpp 的一切特性**：

- **llama.cpp 不能同时服务多个请求**（一个上下文一个会话）——**它是「单租户」模型**；
- **llama.cpp 的 KV cache 大小在创建时确定**——**不能按需增长**；
- **llama.cpp 的计算图缓冲也在创建时分配**——**这是它的显存占用主体**。

**但这个「限制」换来了极简的架构**：**没有连续批、没有请求队列、没有跨请求的缓存管理**。**llama.cpp 的 `llama-server` 是在这之上自己实现了一套调度**。

**参数的种类很杂，但可以分成四类**：

1. **容量类**：`n_ctx` / `n_ctx_seq` / `n_batch` / `n_ubatch` / `n_seq_max`；
2. **执行类**：`n_threads` / `n_threads_batch` / `flash_attn` / `fused_*` / `op_offload` / `kv_unified`；
3. **模型行为类**：`rope_freq_base` / `rope_freq_scale` / `yarn_*` / `causal_attn` / `pooling_type`；
4. **特殊用途类**：`embeddings` / `embeddings_nextn` / `training` / `moe_random_routing`。

## 怎么实现的

**`llama_cparams` 定义在 `src/llama-cparams.h`（只有 76 行）**——**它就是一张「参数清单」**。

**先看容量类**：

```c
uint32_t n_ctx;           // context size used during inference
uint32_t n_ctx_seq;       // context for a single sequence
uint32_t n_batch;
uint32_t n_ubatch;
uint32_t n_seq_max;
uint32_t n_rs_seq;        // number of recurrent-state snapshots per seq for rollback
bool     rs_replay;       // roll back by replaying kept tokens instead of keeping n_rs_seq snapshots
uint32_t n_outputs_max;   // max outputs supported by the context
uint32_t n_outputs_max_per_seq;
```

**「`n_ctx` 与 `n_ctx_seq` 分开」是 llama.cpp 支持「多个序列共享一个上下文」的关键**：

- **`n_ctx`**：**整个上下文的总容量**（KV cache 的总大小）；
- **`n_ctx_seq`**：**单个序列能用多少**。

**「一个上下文跑多个序列」在 llama.cpp 里不是批处理，而是「KV cache 里的多个 slot」**——**每个序列有独立的 seq_id**（见 [e02](e02-kv-cache.md)）。

**「`n_batch` 与 `n_ubatch` 分开」是另一个关键**：

- **`n_batch`**：**一次 `llama_decode` 调用最多接受多少 token**；
- **`n_ubatch`**：**实际切成多少个 micro batch 来执行**。

**「为什么要切 ubatch」？** **因为上下文可能装不下**——**一次要算 1000 个 token，但 KV cache 只剩 500 的空间**，**那就切成两个 ubatch**（见 [e01](e01-memory-abstraction.md) 的 `init_batch`）。

**「`n_rs_seq` 与 `rs_replay`」是循环模型特有的**：

- **`n_rs_seq`**：**每个序列保留多少个状态快照用于回滚**；
- **`rs_replay`**：**「通过重放保留的 token 来回滚，而不是保留 n_rs_seq 份快照」**。

**这个注释特别有意思**：**「保留快照」vs「重放」是回滚的两种策略**。

- **保留快照**：**内存开销 = 快照数 × 状态大小**，**回滚是 O(1)**；
- **重放**：**内存开销 = 保留的 token 数**，**回滚是 O(重算量)**。

**「`n_rs_seq` 是「每个序列」的数量」**——**因为不同序列的回滚需求不同**。

**「`n_outputs_max` 与 `n_outputs_max_per_seq`」是「要输出多少个 token」的配额**——**「一次调用最多返回这么多结果」**。

**执行类的参数里有一串 `fused_*`**：

```c
bool fused_dsv4_hc_pre;
bool fused_dsv4_hc_comb;
bool fused_dsv4_hc_post;
bool auto_fhc;
bool fused_top_k_mask;   // use fused top-k sparse attention mask
bool auto_ftkm;
bool fused_kv_rows;      // unified cache: attend to the cells of each sequence only (ggml_flash_attn_ext_rows)
bool auto_fkvr;
```

**「每个融合点一个开关」**——**`dsv4_hc` 是 DeepSeek-V4 的「混合压缩」相关的三段融合（pre / comb / post）**。**「为每个融合点单独设开关」意味着「用户可以精确控制融合到什么程度」**。

**注释写「unified cache: attend to the cells of each sequence only (ggml_flash_attn_ext_rows)」**——**这解释了一个重要差别**：

**llama.cpp 的 KV cache 默认是「统一的（unified）」——一个连续的池子，多个序列的 cell 混在一起**，**所以注意力要「只关注本序列的 cell」（`flash_attn_ext_rows`）**；**而 vllm / sglang 的 KV cache 是「每序列独立的块链」**，**天然不会串。

**`kv_unified` 这个开关就是在这两种模式之间切换**。

**「`auto_*` 前缀表示「自动决定」**——**`auto_fhc` / `auto_ftkm` / `auto_fkvr`**。

**模型行为类里，RoPE 缩放是最有意思的**：

```c
float rope_freq_base;
float rope_freq_scale;
uint32_t n_ctx_orig_yarn;
// These hyperparameters are not exposed in GGUF, because all
// existing YaRN models use the same values for them.
float yarn_ext_factor;
float yarn_attn_factor;
float yarn_beta_fast;
float yarn_beta_slow;
```

**「YaRN 的这些超参没有暴露在 GGUF 里，因为所有现有的 YaRN 模型都用同样的值」**——**这是一个务实的简化**：**不是所有参数都值得进文件格式**。

**YaRN 是什么？** **一种 RoPE 缩放方法**——**通过调整频率基与注意力因子，让模型能处理比训练时更长的上下文**。**四个参数分工明确**：

- **`yarn_ext_factor`**：**扩展因子**——**把波长按倍数拉长**；
- **`yarn_attn_factor`**：**注意力因子**——**注意力温度的缩放**；
- **`yarn_beta_fast` / `yarn_beta_slow`**：**快慢两个 beta**——**控制「哪些维度用 NTK 插值、哪些用线性插值」的过渡**。

**「`n_ctx_orig_yarn`」记录「原始上下文长度」**——**因为 YaRN 是「假装模型本来就能处理这么长」**。

**还有几个「特殊用途」的**：

```c
bool embeddings;
bool embeddings_nextn;        // also extract the hidden state before the final output norm
bool embeddings_nextn_masked; // extract for only rows where batch.logits != 0
std::vector<bool> embeddings_layer_inp; // [n_layer()] extract input embeddings for layer
bool embeddings_layer_inp_dev; // write enabled layer inputs to a device buffer instead of host
```

**「`embeddings_nextn` 是在最终输出归一化之前也提取隐状态」**——**这是给 MTP（多 token 预测）模型用的**：**MTP 头要的是最后一层的隐状态，而不是归一化后的输出**。

**「`embeddings_nextn_masked` 只提取 `batch.logits != 0` 的行」**——**批量推理时只有最后一行的 logits 是需要的**，**其他行提取了是浪费**。

**「`embeddings_layer_inp` 是一个 `vector<bool>`，按层标记」**——**「要提取哪些层的输入嵌入」**。**这是「按需提取」的表达能力**。

**「`*_dev` 后缀表示「写到设备缓冲而不是主机」**——**提取大量隐状态时，写到 GPU 上比回传到主机快得多**。

**`moe_random_routing` 的注释是「benchmark only: random expert ids in the MoE GEMMs」**——**「只用于基准测试」**。**「测试专用的开关要在名字里说清楚」是个好习惯**。

**`training` 的注释是「set by llama_opt_init()」**——**由优化器初始化时设置**。

**`llama_context_default_params` 在 `src/llama-context.cpp`（5179 行）**——**它给出所有参数的默认值**。**「默认值就是『最安全的通用配置』」**。

**`llama_get_memory` 在同一文件**——**「取上下文的记忆对象」**——**这是访问 [e01](e01-memory-abstraction.md) 那个统一接口的入口**。

## 关键取舍

**源码事实：** `llama_cparams` 定义在 `src/llama-cparams.h`（76 行）；字段含 `n_ctx` / `n_ctx_seq` / `n_batch` / `n_ubatch` / `n_seq_max` / `n_rs_seq` / `rs_replay` / `n_outputs_max` / `n_outputs_max_per_seq` / `n_threads` / `n_threads_batch` / `rope_freq_base` / `rope_freq_scale` / `n_ctx_orig_yarn` / `yarn_ext_factor` / `yarn_attn_factor` / `yarn_beta_fast` / `yarn_beta_slow` / `embeddings` / `embeddings_nextn` / `embeddings_nextn_masked` / `embeddings_layer_inp` / `embeddings_layer_inp_dev` / `embeddings_nextn_dev` / `causal_attn` / `offload_kqv` / `flash_attn` / `auto_fa` / `fused_dsv4_hc_pre` / `fused_dsv4_hc_comb` / `fused_dsv4_hc_post` / `auto_fhc` / `fused_top_k_mask` / `auto_ftkm` / `fused_kv_rows` / `auto_fkvr` / `no_perf` / `op_offload` / `kv_unified` / `pipeline_parallel` / `training` / `moe_random_routing` / `moe_cache_size` / `moe_cache_cpu_share` / `ctx_type` / `rope_scaling_type` / `pooling_type`。

**源码事实：** 注释含「number of recurrent-state snapshots per seq for rollback」「roll back by replaying kept tokens instead of keeping n_rs_seq snapshots」「unified cache: attend to the cells of each sequence only (ggml_flash_attn_ext_rows)」「These hyperparameters are not exposed in GGUF, because all existing YaRN models use the same values for them」「also extract the hidden state before the final output norm」「extract for only rows where batch.logits != 0」「benchmark only: random expert ids in the MoE GEMMs」「set by llama_opt_init()」。

**架构推论：** 「上下文 = 一次推理会话」是**「单租户模型」的架构选择**。**它换来了极简的推理循环与可预测的显存占用**，**代价是「不能服务多请求」**。**vllm / sglang 选了相反的一边**——**「引擎长期存在、请求流过」**。**两种模型的适用场景不同**：**llama.cpp 适合嵌入设备与单用户服务，vllm 适合多租户服务**。

**架构推论：** 「每个融合点一个开关」是**「把优化粒度交给用户」**。**融合能提速但会降低灵活性**（比如融合后就不能单独看某个中间结果）。**llama.cpp 的选择是「默认可能开着，但要能逐个关掉」**——**这与 vllm 的「一批环境变量」是不同风格**。

**架构推论：** 「快照 vs 重放的回滚策略二选一」是**「空间换时间 vs 时间换空间」的经典权衡**，而且**这个权衡在循环模型上尤其尖锐**（快照很大，因为要存整个状态）。**「有些场景下重算比存副本便宜」——这在推理引擎里被普遍低估**。

**架构推论：** 「YaRN 超参不进文件格式」体现**「不是所有参数都值得持久化」**。**如果所有模型都用同样的值，那把它写进每个文件就是浪费（每个文件几 KB × 几万个模型）**。**「格式要最小化」是文件格式设计的基本原则**。

**架构推论：** 「`embeddings_nextn_masked` 只提取需要的行」是**「批量场景下要按需产出」**。**在批处理里，「每一行都要结果」是浪费——只有最后一个位置需要**。**这与 lmdeploy 的 `_should_return_output_ids` 是同一类优化**。

**架构推论：** 「`kv_unified` 与 vllm 的分块链的对比」揭示了**「同一份 KV 的两种组织方式」**。**统一池子 + 「只关注本序列的 cell」** vs **每序列独立的块链**。**前者更灵活（能任意重排），后者更安全（不会串）**。**llama.cpp 默认选前者并提供 `fused_kv_rows` 来保证正确性**。

对 agent 工程最直接的价值有五条。其一，**「上下文 = 一次会话」**：agent 若要支持多用户并发，**必须在自己的层面加一层会话隔离**。其二，**「每个优化点单独设开关」**：agent 的优化策略应该能逐项关闭以便排障。其三，**「快照 vs 重放的回滚策略」**：agent 的状态回滚要按「重算 vs 存副本」的成本选。其四，**「不是所有参数都值得持久化」**：agent 的配置格式要最小化。其五，**「批量场景只产出需要的结果」**：agent 的批处理要按需产出而非全量。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llama-cparams.h` | `llama_cparams` | 上下文参数结构（76 行） |
| `src/llama-cparams.h` | `llama_cparams::n_ctx` / `n_ctx_seq` | 总容量与单序列容量 |
| `src/llama-cparams.h` | `llama_cparams::n_batch` / `n_ubatch` | 单次调用上限与实际微批数 |
| `src/llama-cparams.h` | `llama_cparams::n_rs_seq` / `rs_replay` | 循环状态回滚的两种策略 |
| `src/llama-cparams.h` | `llama_cparams::yarn_*` | YaRN 上下文扩展参数 |
| `src/llama-cparams.h` | `llama_cparams::kv_unified` | 统一 KV 池 vs 分块链 |
| `src/llama-cparams.h` | `llama_cparams::fused_kv_rows` | 统一池下只关注本序列 cell |
| `src/llama-cparams.h` | `llama_cparams::embeddings_nextn_masked` | 只提取需要 logits 的行 |
| `src/llama-context.cpp` | `llama_context_default_params` | 参数默认值 |
| `src/llama-context.cpp` | `llama_get_memory` | 取上下文的记忆对象 |

## 参考

- [llama.cpp 源码仓库](https://github.com/ggml-org/llama.cpp)
- [llama.cpp 源码：src/llama-cparams.h](https://github.com/ggml-org/llama.cpp/blob/master/src/llama-cparams.h)
- [llama.cpp 文档：上下文参数](https://github.com/ggml-org/llama.cpp/blob/master/include/llama.h)
- [YaRN 论文（arXiv:2309.00071）](https://arxiv.org/abs/2309.00071)

## 与主核 / AI 的关系

llama.cpp 的上下文参数与主核（多模态数据库内核）在「**一次查询要占多少资源、由谁分配**」这个问题上同构——**而两边的答案差异极大，这个差异本身就是两种系统形态的缩影**。

**「上下文 = 一次会话的资源集合」对应主核的「backend 进程」。** **PostgreSQL 的一个 backend 进程持有一个会话的全部资源**——**临时表、`SET` 参数、事务状态、锁**；**llama.cpp 的一个 context 持有一个推理会话的全部资源**——**KV cache、计算图缓冲、线程池**。**「会话即资源边界」是两边一致的认识**。

**但主核的会话资源是「动态申请」的，llama.cpp 的是「创建时一次性定好」的。** **PostgreSQL 的临时表是执行到 `CREATE TEMP TABLE` 才分配的**；**llama.cpp 的 KV cache 是 `llama_init_from_model` 时就按 `n_ctx` 分配好的**。**这个差别直接决定了「能不能动态扩缩」**。

**「`n_ctx` 与 `n_ctx_seq` 分开」在主核里有精确对应：「共享缓冲池的总量」与「单会话的配额」。** **PostgreSQL 的 `shared_buffers` 是全局的，而每个 backend 通过 `temp_buffers` 与 `work_mem` 有自己的局部配额**。**「全局池 + 局部配额」是资源管理的通用结构**。

**「`n_batch` 与 `n_ubatch` 分开」对应主核的「SQL 批与执行批」。** **PostgreSQL 有两个不同的概念**——**「一个查询返回多少行」（游标的 fetch size）与「一次执行处理多少行」（`cursor_tuple_fraction`）**。**llama.cpp 的 `n_batch` 是「一次调用接受多少 token」，`n_ubatch` 是「实际切成几段执行」**——**同一形态**。

**「快照 vs 重放的回滚策略」在主核里有非常成熟的对应：MVCC 与 undo。** **PostgreSQL 的回滚靠 undo 日志（旧版本），不靠重算**；**而某些场景（如批量 UPDATE 后发现算错了）PostgreSQL 确实只能重算**。**llama.cpp 在循环模型上把这两条路做成开关，是因为「状态快照」在循环模型上特别大**。

**「YaRN 超参不进文件格式」在主核里对应「PostgreSQL 的编译期常量不存进数据目录」。** **`BlockSize` / `SegmentSize` 这些在 `pg_config.h` 里编译期定死**，**不进系统表**——**「格式只存必须按数据而异的东西」是存储格式设计的通用原则**。

**「`embeddings_nextn_masked` 只提取需要的行」在主核里有精确对应：游标的 `FETCH` 与物化视图的增量刷新。** **PostgreSQL 的物化视图刷新也有「只算变化的部分」（`REFRESH CONCURRENTLY`）」。**「批量场景下只产出需要的结果」是两边共同的优化意识**。

**而有一处 llama.cpp 的选择比主核更保守：「上下文容量在创建时固定」。** **PostgreSQL 的表空间可以 `ALTER DATABASE SET` 调整、`temp_buffers` 可以会话级改**；**llama.cpp 的 `n_ctx` 定了就是定了**。**「固定容量的好处是「可预测」——用户知道会占多少显存、不会有「突然爆掉」的风险」**。

**这个取舍在 agent 服务场景里格外重要**：**agent 的上下文长度往往由用户的会话决定，而显存是固定的**。**「能动态扩缩的上下文」是 vllm / sglang 那边的能力**——**llama.cpp 要做到这一点，就得放弃「上下文即会话」这个简化**。

对 agent 工程最直接的价值有五条。其一，**「上下文 = 一次会话」**：agent 若要支持多用户并发，必须在自己的层面加一层会话隔离。其二，**「每个优化点单独设开关」**：agent 的优化策略应该能逐项关闭以便排障。其三，**「快照 vs 重放的回滚策略」**：agent 的状态回滚要按「重算 vs 存副本」的成本选。其四，**「不是所有参数都值得持久化」**：agent 的配置格式要最小化。其五，**「全局池 + 局部配额」**：agent 的共享资源池与单会话配额要分开设计。
