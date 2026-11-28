---
project: sglang
feature: flashattention-backend
title: FlashAttention 后端
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/layers/attention/flashattention_backend.py
    symbols: [FlashAttentionBackend, FlashAttentionMetadata]
  - path: python/sglang/srt/layers/attention/flashattention_backend.py
    symbols: [FlashAttentionMultiStepBackend]
---

# FlashAttention 后端

## 一句话职责

用 FlashAttention 的 kernel 算注意力：把分页 KV cache 的页表翻译成 FlashAttention 认识的变长布局元数据，并支持滑窗、多模态、编码器与多步投机解码这些变体。

## 机制是什么

FlashAttention 是 sglang 支持的后端里最「标准」的一个——**它的算法假设 KV 是连续的**，所以它不像 FlashInfer 那样直接支持分页。

**但 FlashAttention 有自己的分页能力**：它接受一个 **page table**（页索引表）作为参数，**内部自己做间接寻址**。所以 sglang 用它并不需要拼接 KV。

**真正的困难在于「元数据的准备」。** FlashAttention 的接口不是「给我 Q、K、V 三个张量」，而是「给我**变长序列的描述信息**」——因为一批请求的长度各不相同，FlashAttention 用「累积长度数组」（`cu_seqlens`）来表达「每条序列的起止位置」。

**这带来一个关键的结构性决策：元数据是「每次前向准备一次、所有层复用」还是「每层各准备一份」？**

答案很明显——**准备一次，所有层复用**。因为每层的元数据完全相同（**序列长度、页表这些与层无关**），而准备元数据本身有 CPU 侧开销。**这与 CUDA 图的「图外准备」契约完全吻合**（见 [e01](e01-attn-backend-contract.md)）。

**FlashAttention 后端要处理的变体比 FlashInfer 更多**，因为 FlashAttention 支持的模型形态更广：纯文本、滑窗注意力、多模态（Gemma 系有图像 token）、编码器-解码器（encoder-decoder）、多步投机解码。**每种变体都要有自己的元数据字段**。

## 怎么实现的

**`FlashAttentionMetadata` 的 docstring 点明了核心设计**：

```python
class FlashAttentionMetadata:
    """Metadata to be init once in the model forward pass,
    each layer's forward pass can reuse the metadata.

    For each init metadata function, we will try set up them in below order
    """
```

**「每次模型前向初始化一次，每层的前向可以复用」**——这就是「元数据准备是全模型级而非层级」的机制。**注意最后一行的注释「we will try set up them in below order」**——**字段的声明顺序就是初始化顺序**，这是一个用「类的属性声明顺序」表达「初始化依赖顺序」的轻量手法。

**基础字段是变长序列的标准三件套**：

```python
cache_seqlens_int32: torch.Tensor = None
max_seq_len_q: int = 1
max_seq_len_k: int = 0
cu_seqlens_q: torch.Tensor = None
cu_seqlens_k: torch.Tensor = None
```

**`cu_seqlens`（cumulative sequence lengths）是 FlashAttention 表达「变长批」的核心**：一个长度 B+1 的数组，第 i 个元素是第 i 条序列的起始偏移。**「用累积长度数组表达变长」比「padding 到同一长度」高效得多**——**padding 会浪费算力，累积长度只浪费一点点索引空间**。

**但 `max_seq_len_q` 与 `max_seq_len_k` 仍然要传**——**因为 kernel 要按最大长度分配工作空间**。**这是「变长批」的代价**：kernel 内部仍按最大长度分配，只是跳过无效的部分。

**`page_table` 是分页 KV 的翻译结果**：

```python
page_table: torch.Tensor = None
swa_page_table: torch.Tensor = None
pa_swa_page_table: torch.Tensor = None
```

**「普通页表」与「滑窗页表」分开**——因为滑窗注意力只看最近 N 个 token，**它的页表是「滑动窗口视角」的页索引**，与全量页表不同。**`pa_swa_page_table` 与 `pa_swa_cache_seqlens` 则是「分页注意力（PA）」版本的滑窗**——**「分页注意力 + 滑窗」的组合要单独一套**。

**`swa_out_cache_loc` 的注释很精确**：

```python
# full->SWA translated out_cache_loc (SWA KV-store write target)
swa_out_cache_loc: torch.Tensor = None
```

**「从全量翻译到滑窗的输出位置」**——**滑窗的 KV 存在一个独立的存储里**（因为它只需要保留最近的），**所以全量计算算出的 KV 要被翻译到滑窗存储的位置**。**这是「两套 KV 存储之间的坐标变换」**，一个纯索引操作，但**搞错就会写到别人的槽位**。

**`fa_skip_cu_seqlens_q` 与 `fa_skip_max_seqlen_q` 揭示了一个特殊路径**：

```python
# Dummy-tail varlen metadata for the fa_skip_kv_cache path under a piecewise
# CUDA graph (built once per forward, reused across layers). See forward_extend.
fa_skip_cu_seqlens_q: torch.Tensor = None
fa_skip_max_seqlen_q: int = None
```

**「skip_kv_cache」是一条「跳过某些请求的 KV cache」的路径**（比如草稿模型验证时，某些请求不需要读 KV）。**「dummy-tail varlen metadata」意味着这条路径用「一条假的短序列」把真实的序列「藏」在后面**——**用变长批的机制实现「部分请求无效」的语义**。**这是一个很巧妙的技巧：在变长批里，追加一个长度极短的「尾巴」序列，就等于告诉 kernel「这一段没有内容」。**

**`scheduler_metadata` 与 `rel_bias_prep_cache` 是性能优化**：

```python
# Precomputed FA3 scheduler metadata (avoids per-layer prepare_varlen_num_blocks)
scheduler_metadata: torch.Tensor = None

# Per-forward-pass cache for the FA4 sheared-bias block schedule.
# Created lazily by the first rel_bias layer; lives as long as this metadata
# object, which for CUDA-graph captures keeps the buffers owned by the graph.
rel_bias_prep_cache: Optional[dict] = None
```

**第一条注释直说了收益：「避免每层都做 prepare_varlen_num_blocks」**——**这是把「每层 O(N) 的准备」降到「每前向 O(1)」的经典优化**。

**第二条注释揭示了一个与 CUDA 图的微妙交互**：「lives as long as this metadata object, **which for CUDA-graph captures keeps the buffers owned by the graph**」——**「由图持有的缓冲区」意味着这些缓存不能在图外被释放或复用**。**这解释了为什么它是「per-forward-pass cache」而不是全局缓存**。

**多模态字段是特化的**：

```python
# Packed absolute image ranges for Gemma4 prefill; None for text/decode.
image_token_ranges: torch.Tensor = None
```

**「Gemma4 prefill 的打包图像范围」**——**图像 token 在序列里的位置需要单独告诉 kernel**，因为注意力要能在图像 token 之间做额外的处理。**「text/decode 时为 None」说明这个字段是按需填的**。

**编码器字段成组出现**：

```python
encoder_cu_seqlens_k: torch.Tensor = None
encoder_max_seqlen_k: int = 0
encoder_lens_int32: torch.Tensor = None
encoder_page_table: torch.Tensor = None
```

**编码器-decoder 架构的注意力要读两套 KV**（自注意力的 + 交叉注意力的），**所以要两套完整的元数据**。

**`local_attn_metadata` 与 `swa_spec_metadata` 是两个「嵌套的元数据」**：

```python
local_attn_metadata: Optional[LocalAttentionMetadata] = None
# For sliding window attention topk>1 spec decoding
swa_spec_metadata: Optional[FlashAttentionMetadata] = None
```

**`swa_spec_metadata` 的类型是 `Optional[FlashAttentionMetadata]`——「自己的同类」**！**这意味着「滑窗 + topk>1 投机解码」这个场景需要一套完整的、独立的元数据**（因为这个组合下 q 长度与 kv 长度的关系完全不同）。**「元数据可以嵌套元数据」是一个递归的结构设计**。

**`FlashAttentionMultiStepBackend` 处理多步投机解码**——**「multi-step」指 draft 模型一次生成多个 token**。

## 关键取舍

**源码事实：** `FlashAttentionMetadata` 的 docstring 写「Metadata to be init once in the model forward pass, each layer's forward pass can reuse the metadata」，并注明「we will try set up them in below order」（字段声明顺序即初始化顺序）。

**源码事实：** 基础字段含 `cache_seqlens_int32` / `max_seq_len_q` / `max_seq_len_k` / `cu_seqlens_q` / `cu_seqlens_k` / `page_table` / `window_size`。

**源码事实：** 滑窗相关字段含 `swa_page_table` / `pa_swa_page_table` / `pa_swa_cache_seqlens` / `swa_out_cache_loc`（注释「full->SWA translated out_cache_loc (SWA KV-store write target)」）。

**源码事实：** `fa_skip_cu_seqlens_q` / `fa_skip_max_seqlen_q` 的注释写「Dummy-tail varlen metadata for the fa_skip_kv_cache path under a piecewise CUDA graph (built once per forward, reused across layers)」。

**源码事实：** `scheduler_metadata` 注释「Precomputed FA3 scheduler metadata (avoids per-layer prepare_varlen_num_blocks)」；`rel_bias_prep_cache` 注释写它是 per-forward-pass 缓存，「for CUDA-graph captures keeps the buffers owned by the graph」。

**源码事实：** `image_token_ranges` 注释「Packed absolute image ranges for Gemma4 prefill; None for text/decode」；编码器字段 `encoder_cu_seqlens_k` / `encoder_max_seqlen_k` / `encoder_lens_int32` / `encoder_page_table`。

**源码事实：** `local_attn_metadata: Optional[LocalAttentionMetadata]`；`swa_spec_metadata: Optional[FlashAttentionMetadata]`（自身类型，注释「For sliding window attention topk>1 spec decoding」）；另有 `FlashAttentionMultiStepBackend`。

**架构推论：** 「变长批用累积长度表达，而不是 padding」是 GPU 推理的核心效率来源。**padding 到最长会让短请求浪费算力**——一个 10 token 的请求与一个 10000 token 的请求放在同一批里，padding 方案要算 10000 个位置。**累积长度方案只算 10 个**。**这是 GPU 推理与 CPU 批处理最本质的差别之一**——CPU 上 padding 代价低，GPU 上 padding 意味着浪费最贵的资源。

**架构推论：** 「元数据每前向准备一次、所有层复用」是**摊销优化的典范**。**每层的元数据完全相同（序列长度、页表与层无关）**，所以准备一次的边际成本被几十层分摊。**「元数据里有层无关的部分与层相关的部分」这个划分，决定了哪些能被复用**——**层相关的（如 rel_bias）就必须每层算，但可以缓存复用**。

**架构推论：** 「dummy-tail 变长元数据」是**用现有机制表达新语义的精彩例子**。**「跳过某些请求的 KV」本可以加一个 mask，但 mask 要参与 softmax 计算；用「追加一条长度极短的假序列」则完全复用变长机制，零额外计算**。**这是「在既有抽象里找表达空间」的典范**——**新语义不需要新机制**。

**架构推论：** 「滑窗的 KV 存在独立存储、输出位置要翻译」说明**「不同的注意力模式有不同的 KV 生命周期」**。全量 KV 要留到整个请求结束，滑窗 KV 只需要留最近 N 个。**存储分开是必然的**——**而「坐标变换」就成了两个存储之间的必要胶水**。**这类「同一份逻辑数据的不同物化形式」是系统里的常见复杂度来源**。

**架构推论：** 「元数据可以嵌套自己」说明**「场景组合会产生组合爆炸」**。滑窗 × 投机解码 × topk>1 三者组合，就需要一个「滑窗变体」的完整元数据。**如果每种组合都写一套，代码会爆炸；**用「嵌套一个同类对象」复用结构，是一个务实的折中**。

对 agent 工程最直接的价值有五条。其一，**「变长批优于 padding」**：agent 的并发会话长度差异极大，**定长批会让短会话白算**。其二，**「元数据每前向一次、层间复用」**：agent 若有多层模型或多次调用，**同样的摊销思路适用**。其三，**「用既有机制表达新语义」**：agent 若需要「跳过某些请求」，**先找现有抽象能不能表达，别急着加 mask**。其四，**「不同物化形式需要坐标变换」**：agent 若同时维护「完整历史」与「最近窗口」两份状态，**两者之间的同步是必要成本**。其五，**「图持有的缓冲区不能随意释放」**：agent 若做图捕获，**资源的生命周期会与图绑定**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/layers/attention/flashattention_backend.py` | `FlashAttentionBackend` | FlashAttention 后端主体 |
| `python/sglang/srt/layers/attention/flashattention_backend.py` | `FlashAttentionMetadata` | 每前向准备一次、各层复用的元数据 |
| `python/sglang/srt/layers/attention/flashattention_backend.py` | `FlashAttentionMultiStepBackend` | 多步投机解码后端 |
| `python/sglang/srt/layers/attention/flashattention_backend.py` | `cu_seqlens_q` / `cu_seqlens_k` | 变长批的累积长度数组 |
| `python/sglang/srt/layers/attention/flashattention_backend.py` | `page_table` / `swa_page_table` | 分页 KV 的页表（全量 / 滑窗） |
| `python/sglang/srt/layers/attention/flashattention_backend.py` | `swa_out_cache_loc` | 全量 → 滑窗的输出位置翻译 |
| `python/sglang/srt/layers/attention/flashattention_backend.py` | `fa_skip_cu_seqlens_q` | dummy-tail 变长元数据（跳过 KV 路径） |
| `python/sglang/srt/layers/attention/flashattention_backend.py` | `scheduler_metadata` | 预计算的 FA3 调度元数据 |
| `python/sglang/srt/layers/attention/flashattention_backend.py` | `rel_bias_prep_cache` | 图持有生命周期的 FA4 偏置缓存 |
| `python/sglang/srt/layers/attention/flashattention_backend.py` | `image_token_ranges` | 多模态图像 token 范围 |
| `python/sglang/srt/layers/attention/flashattention_backend.py` | `encoder_page_table` | 编码器 KV 的页表 |
| `python/sglang/srt/layers/attention/flashattention_backend.py` | `swa_spec_metadata` | 滑窗 + topk>1 投机解码的嵌套元数据 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/layers/attention/flashattention_backend.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/layers/attention/flashattention_backend.py)
- [FlashAttention 论文（arXiv:2205.14135）](https://arxiv.org/abs/2205.14135)
- [FlashAttention 变长批（varlen）接口说明](https://github.com/Dao-AILab/flash-attention)

## 与主核 / AI 的关系

sglang 的 FlashAttention 后端与主核（多模态数据库内核）在「**变长数据的批处理**」这个核心问题上给出了一对非常有意思的对照——**两边都面对「一批记录长度不同」，但答案完全相反**。

**「累积长度 vs padding」是两边最尖锐的分歧。** FlashAttention 用 `cu_seqlens` 表达变长，**短序列只算自己的长度**；主核的行访问用「页 + 页内偏移」表达，**一条 100 字节的行与一条 10 KB 的行，在同一个页数组里的代价差别很小**（因为页是定长的，访问成本由页数决定而不是行长度）。**为什么会不同？因为 GPU 与 CPU 的成本结构不同**：

- **GPU 上，浪费的是「并行槽位」**——一个 warp 里 32 个线程处理 32 条序列，若其中 20 条是填充的，就浪费了 20 个槽位的算力。**变长表达是必须的**。
- **CPU 上，浪费的是「指令与 cache」**——变长循环带来的分支预测失败、cache 失效，代价远小于「多算 20 条无用记录」。**而分页存储带来的间接寻址，是 CPU 能承受的**。

**这就是「同一种问题，不同硬件给出不同答案」的典型**。**主核若要跑在 GPU 上加速向量查询，就得引入变长表达；而 sglang 若要跑在 CPU 上，padding 反而更简单**。

**「元数据准备与层无关」对应数据库的「执行计划与算子无关」。** 主核的执行计划描述「要扫哪些页、按什么顺序」，**这些与具体的算子实现无关**；FlashAttention 的元数据描述「每条序列的起止、页表」，**与层无关**。**两边都把「与执行单元无关的部分」提前算好共享**。**「计划层 vs 执行层」的分离是所有执行引擎的通用结构**。

**「同一份逻辑数据的不同物化形式」在主核里更突出。** 主核的同一个表可能同时存在于：buffer pool 里的热页、磁盘上的数据文件、WAL 里未 checkpoint 的变更、逻辑复制槽里的副本。**每次访问都要先判断「该读哪个物化形式」**。sglang 的滑窗 KV 与全量 KV 是同样的结构——**「同一份逻辑状态的不同副本，各自有生命周期与坐标系统」**。

**「dummy-tail 表达『这条请求无效』」在数据库里有一个精确的对应：NULL 与空值的区分。** SQL 里 `WHERE x IS NOT NULL` 与 `WHERE x IS NOT DISTINCT FROM NULL` 是不同的语义——**「有一个值是 NULL」与「有一个值不存在」不是一回事**。sglang 的 dummy-tail 是「用一条长度极短的假序列表达『这一段没有内容』」，**与「真的有一条极短的序列」在语义上无法区分**——**这既是它的巧妙之处，也是它的隐患**（若真的来了一条长度 0 的请求，两者就混了）。

**「图持有缓冲区」对应数据库的「WAL 段在 checkpoint 前不能释放」。** PostgreSQL 里正在被 checkpoint 使用的 WAL 段不能回收；sglang 里被 CUDA 图持有的元数据缓冲区不能复用。**「某些资源在被某个长期对象引用期间不能动」是存储系统的共同纪律**。

对 agent 工程最直接的价值有五条。其一，**「变长批优于 padding」**：agent 的并发会话长度差异极大，定长批会让短会话白算。其二，**「元数据每前向一次、层间复用」**：agent 若有多层模型或多次调用，同样的摊销思路适用。其三，**「用既有机制表达新语义」**：agent 若需要「跳过某些请求」，**先找现有抽象能不能表达，别急着加 mask**。其四，**「不同物化形式需要坐标变换」**：agent 若同时维护「完整历史」与「最近窗口」两份状态，同步是必要成本。其五，**「图持有的缓冲区不能随意释放」**：agent 若做图捕获，资源的生命周期会与图绑定。
