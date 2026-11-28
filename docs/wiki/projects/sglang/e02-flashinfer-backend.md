---
project: sglang
feature: flashinfer-backend
title: FlashInfer 后端
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/layers/attention/flashinfer_backend.py
    symbols: [FlashInferAttnBackend, FlashInferIndicesUpdaterDecode]
  - path: python/sglang/srt/layers/attention/flashinfer_backend.py
    symbols: [PrefillMetadata, DecodeMetadata, WrapperDispatch]
---

# FlashInfer 后端

## 一句话职责

用 FlashInfer 这套专门为推理优化的注意力实现来算注意力：把「分页 KV cache 的布局」翻译成 FlashInfer 认识的形式，并处理它特有的计划（plan）与索引更新。

## 机制是什么

FlashInfer 与 FlashAttention 的关键区别在于**它是「分页 KV cache 友好」的**。

FlashAttention 的原始形态假设 KV 是**连续的**（一整块 `[seq_len, num_heads, head_dim]` 的张量）。但推理引擎的 KV 是**分页的**——请求的 KV 页散落在显存各处（见 [c04](c04-memory-pool.md)）。**所以用 FlashAttention 就必须把分页的 KV「拼」成连续的**，而拼接意味着拷贝——**这是纯浪费**。

FlashInfer 直接支持「paged KV」：**它的 kernel 接受「页索引数组」，自己去间接寻址**。**省掉拷贝就是 FlashInfer 在推理场景下相对 FlashAttention 的核心优势。**

**但代价是 FlashInfer 有自己的一套「计划」机制。** FlashInfer 的注意力 kernel 需要预先知道形状与布局，以便做内部优化（选择 tile 大小、决定是否用 split-k）。**这个「预先知道」的过程叫 plan**，而 plan 的结果**依赖形状**。

**于是出现了一个矛盾**：CUDA 图要求形状固定，plan 也依赖形状。**两者必须对齐**——**这正是本组最核心的机制**。

**第二个问题是「prefill 与 decode 的形状空间完全不同」。** prefill 是「一次算一整段 prompt」（q 长度大），decode 是「每步算 1 个 token」（q 长度为 1，但 kv 长度在增长）。**两者的 plan 不能混用**，所以要有两个独立的 metadata 与索引更新器。

**第三个问题是「滑窗与交叉注意力要包一层」。** 滑窗注意力（只看最近 N 个 token）与交叉注意力（Q 来自一路、K/V 来自另一路）的参数布局不同，**FlashInfer 的直接调用方式不适用**，需要一个包装层来转换。

## 怎么实现的

**`WrapperDispatch` 枚举只有两个值**：

```python
class WrapperDispatch(Enum):
    SLIDING_WINDOW = auto()
    CROSS_ATTENTION = auto()
```

**「包装层只在两种情况下介入」**——这是很克制的设计。**绝大多数情况下 FlashInfer 后端是直接调用的**，只有滑窗与交叉注意力需要转换参数布局。

**`MultiItemScoringParams` 解决的是一个很具体的模型问题**：

```python
@dataclass
class MultiItemScoringParams:
    """Parameters for multi-item scoring in attention computation.

    Used when processing sequences with multiple items separated by delimiters,
    where each item needs specific attention patterns that respect item boundaries.

    Attributes:
        prefix_len_ptr: A uint32 1D tensor indicating the prefix length of each prompt.
        token_pos_in_items_ptr: A uint16 1D tensor indicating the token position of each item
                               starting from 0 (delimiter) for each item. For batch size > 1,
                               sequences are concatenated with zero padding to ensure same length.
        token_pos_in_items_len: Zero padding length for token_pos_in_items_ptr to handle
                               batch_size > 1 case. Defines the padded length for each sequence.
        max_item_len_ptr: A uint16 tensor containing the max token length of all items
                         for each prompt in the batch.
```

**「一条序列里用分隔符隔开多个 item，每个 item 要有自己的注意力模式」**——这是**推荐系统 / 多候选打分**场景的典型形态：一次请求里塞了 N 个候选（item），要每个候选只关注自己 item 内的 token。

**三个张量的设计很讲究**：

- **`prefix_len_ptr`（uint32，批大小）**：每个 prompt 的前缀长度——**「前缀之外的部分不参与打分」**；
- **`token_pos_in_items_ptr`（uint16）**：每个 item 内 token 的位置，**从 0（分隔符）开始数**——**这意味着分隔符本身被算作 item 的第 0 个 token**；
- **`token_pos_in_items_len`**：**零填充的长度**——**批大于 1 时各序列长度不同，要补齐到同一长度**。

**「批大于 1 时序列拼接并零填充」是 GPU 的普遍手法**——**因为 kernel 要求定长**。**但零填充必须被 attention 逻辑忽略**，否则填充位置的 token 会参与 softmax 分母、改变结果。**这个「填充位置必须无害」的要求与图捕获的 padding 是同一个原则**。

**`max_item_len_ptr`（uint16）给出每个 prompt 里最长 item 的长度**——**这是给 kernel 的一个上界**，让它能分配工作空间。**「每个 item 的位置从 0 开始」这个设计有个重要后果**：**同一个 item 内的 token 位置是相对 item 的，不是相对序列的**——**所以 item 之间的 token 天然互不可见**，这正是「每个 item 只关注自己」的实现方式。

**`_verify_plan_uniform_q_len` 是本组最值得看的函数**，因为它把「图捕获」与「投机解码」两个正交特性连了起来：

```python
def _verify_plan_uniform_q_len(spec_info) -> Optional[int]:
    """EAGLE verify gives every request exactly num_tokens_per_req query rows.
    Every plan through a captured verify wrapper must carry the same
    per-request q length: capture fixes the kernel's query tile from it.
    None keeps plan() unchanged."""
    if spec_info is None or spec_info.spec_input_type != SpecInputType.EAGLE_VERIFY:
        return None
    # SpecInput defaults num_tokens_per_req to -1 ("not set"). EagleVerifyInput
    # sets it to draft_token_num (>= 1), so real verify batches never return here.
    if spec_info.num_tokens_per_req <= 0:
        return None
    return int(spec_info.num_tokens_per_req)
```

**「EAGLE verify 给每个请求恰好 `num_tokens_per_req` 行 query」**——投机解码的验证阶段，每个请求要同时验证 draft 的若干个 token。

**「每个通过捕获的 verify wrapper 的 plan 必须带相同的 per-request q 长度：捕获时要从它固定 kernel 的 query tile」**——**这句话点明了因果**：**CUDA 图捕获时，kernel 的 query tile 尺寸被固定了**（因为图形是静态的），**所以每个请求的 query 行数必须一致**，否则重放时形状对不上。

**而 `spec_info.num_tokens_per_req <= 0` 这个守卫说明「不是设置过的值」与「设置为 0」要分开**——注释写「SpecInput defaults num_tokens_per_req to -1 ("not set")」。**这是一个典型的哨兵值设计**：用 -1 表示「未设置」，用 0 表示「设置成 0」虽然不合理但语义上不同。

**`fast_prefill_plan` 是一层「快速路径」**——预取形状信息、跳过某些检查，**换取更低的 CPU 侧开销**。

**`FlashInferAttnBackend` 与两个索引更新器分工明确**：

| 类 | 职责 |
|---|---|
| `FlashInferAttnBackend` | 后端主体，plan 与执行 |
| `FlashInferIndicesUpdaterDecode` | decode 阶段的 KV 索引更新 |
| `FlashInferIndicesUpdaterPrefill` | prefill 阶段的 KV 索引更新 |
| `FlashInferMultiStepDraftBackend` | 多步（multi-step）草稿的后端 |

**「decode 与 prefill 各一个索引更新器」**——因为两者的 KV 增长方式不同：decode 每步只加 1 个 token，prefill 一次加一整段。**索引更新逻辑不同，就必须分开写**。

**`FlashInferMultiStepDraftBackend` 存在说明「multi-step 投机解码」被支持**——**draft 模型连续生成多个 token 而不是一个**。

**`should_use_tensor_core` 是一个能力判断**——**FlashInfer 有些路径走 tensor core、有些不走**（比如 fp8 或小 batch 时）。

## 关键取舍

**源码事实：** `WrapperDispatch` 枚举只有 `SLIDING_WINDOW` 与 `CROSS_ATTENTION` 两值——包装层只在这两种情况下介入。

**源码事实：** `MultiItemScoringParams` 含 `prefix_len_ptr`（uint32，批大小）、`token_pos_in_items_ptr`（uint16，item 内位置从 0 即分隔符起算）、`token_pos_in_items_len`（零填充长度）、`max_item_len_ptr`（每 prompt 最长 item 长度）；注释写「For batch size > 1, sequences are concatenated with zero padding to ensure same length」。

**源码事实：** `_verify_plan_uniform_q_len` 仅在 `spec_info.spec_input_type == SpecInputType.EAGLE_VERIFY` 且 `num_tokens_per_req > 0` 时返回值；docstring 写「capture fixes the kernel's query tile from it」；注释写「SpecInput defaults num_tokens_per_req to -1 ("not set")」。

**源码事实：** 存在 `FlashInferIndicesUpdaterDecode` 与 `FlashInferIndicesUpdaterPrefill` 两个索引更新器，以及 `FlashInferMultiStepDraftBackend` 与 `should_use_tensor_core`。

**架构推论：** 「FlashInfer 支持分页 KV」是它在推理场景压过 FlashAttention 的根本原因。**FlashAttention 要用分页 KV 就得先拼接，拼接就是拷贝**——**在 KV 有几十 MB 的长上下文场景，拷贝的代价远超计算本身**。**「避免数据搬运」在 GPU 时代比「算得更快」更重要**，因为显存带宽常常是真正的瓶颈。

**架构推论：** 「plan 依赖形状」与「图要求形状固定」这两个约束叠在一起，产生了「**捕获时必须固定 q tile**」这个硬性推论。**这解释了为什么投机解码的 verify 阶段特别难做图捕获**——**每个请求的 query 行数由 draft token 数决定，而 draft token 数每步都在变**。`_verify_plan_uniform_q_len` 的存在说明 sglang 选择**只捕获「每请求 q 行数固定」的那类 verify**。

**架构推论：** 「多物品打分」的「item 内位置从 0 开始」是一个精妙的设计选择。**它让 item 之间的隔离变成「位置编码天然不同」**——不需要额外的 mask、不需要额外的索引。**「用位置语义实现隔离」比「用 mask 实现隔离」便宜得多**，因为 mask 要参与 softmax 计算。

**架构推论：** 「批大于 1 时零填充」与「padding 必须无害」是同一个原则在两个层面的体现。**GPU 要求定长，所以任何变长数据都要补齐；补齐的数据必须被下游逻辑忽略**。**这类约定横跨多个模块（内存池的 dummy 行、图捕获的补齐、multi-item 的零填充），一旦某个模块忘了忽略，就会产生静默的数值错误**。

**架构推论：** 「哨兵值 -1 表示未设置」是一个**把「无」与「零」区分开**的经典做法。**如果用 0 表示「未设置」，那「设置为 0」就无法表达**——虽然实践中不会有人把 query 行数设成 0，但**哨兵值的正确性来自「这个值域内没有合法值恰好等于哨兵」**。

对 agent 工程最直接的价值有五条。其一，**「避免数据搬运比算得更快更重要」**：agent 的长上下文场景下，**任何一次 KV 拼接都是巨大浪费**。其二，**「形状约束会传导」**：agent 若做投机解码或图捕获，**必须理解「每请求行数固定」这类硬性前提**。其三，**「用位置语义实现隔离」**：agent 的多候选并行打分（一个请求里塞多个候选）可以照此设计，**比用 mask 便宜**。其四，**「padding 必须无害」**：agent 的定长批处理里，补齐的位置不能影响结果。其五，**「哨兵值要选在合法值域之外」**：agent 的协议字段用 -1 表示「未设置」时同理。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/layers/attention/flashinfer_backend.py` | `FlashInferAttnBackend` | FlashInfer 后端主体 |
| `python/sglang/srt/layers/attention/flashinfer_backend.py` | `FlashInferIndicesUpdaterDecode` | decode 阶段的 KV 索引更新 |
| `python/sglang/srt/layers/attention/flashinfer_backend.py` | `FlashInferIndicesUpdaterPrefill` | prefill 阶段的 KV 索引更新 |
| `python/sglang/srt/layers/attention/flashinfer_backend.py` | `PrefillMetadata` | prefill 阶段的元数据 |
| `python/sglang/srt/layers/attention/flashinfer_backend.py` | `DecodeMetadata` | decode 阶段的元数据 |
| `python/sglang/srt/layers/attention/flashinfer_backend.py` | `WrapperDispatch` | 包装层分派（滑窗 / 交叉注意力） |
| `python/sglang/srt/layers/attention/flashinfer_backend.py` | `MultiItemScoringParams` | 多物品打分的注意力参数 |
| `python/sglang/srt/layers/attention/flashinfer_backend.py` | `_verify_plan_uniform_q_len` | 捕获时固定 query tile 的约束 |
| `python/sglang/srt/layers/attention/flashinfer_backend.py` | `fast_prefill_plan` | prefill plan 的快速路径 |
| `python/sglang/srt/layers/attention/flashinfer_backend.py` | `FlashInferMultiStepDraftBackend` | 多步草稿的后端 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/layers/attention/flashinfer_backend.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/layers/attention/flashinfer_backend.py)
- [FlashInfer 项目](https://github.com/flashinfer-ai/flashinfer)
- [FlashInfer 文档：paged KV cache 布局](https://docs.flashinfer.ai/)

## 与主核 / AI 的关系

sglang 的 FlashInfer 后端与主核（多模态数据库内核）在「**间接寻址**」这个机制上有精确的对应，但两者的间接层数与代价结构完全不同。

**「索引代替地址」是同一个原理。** FlashInfer 的 paged KV 用「页索引数组」间接寻址；主核的 buffer pool 用「页号 → 帧号」的映射表间接寻址。**主核甚至还有第二层间接**——「临时文件 → 缓冲页 → 帧」。**层数越多，间接的开销越大，但换来的灵活性也越多**。

**但代价结构完全相反。** 主核的间接层是为了**支持变长逻辑对象映射到定长物理槽位**，代价是一次内存查找 + 一次可能的页面错误；**FlashInfer 的间接层是为了「不复制 KV」**，代价是**每次 kernel 访问都要多一次间接寻址**——**而 kernel 内部是循环，每个元素都要间接一次**。**「避免一次大拷贝」与「每次访问多一次寻址」之间的取舍，在带宽远大于算力的场景下前者必胜**。

**「分页 KV 省掉拼接」对应主核的「避免行拼接」。** 主核的行如果跨页，在做向量化扫描时需要拼接；PostgreSQL 的 TOAST 与行外存储也有类似问题。**「变长记录不要放在定长槽里」是两边共同的诉求，但主核的记录通常不大（几百字节到几 KB），FlashInfer 的 KV 片段是几十 MB**——**量级决定了取舍的方向**。

**「plan 依赖形状」对应主核的「执行计划依赖参数估计」。** 主核的 plan cache 键包含表、索引、参数；FlashInfer 的 plan 依赖 q 长度、kv 长度、页布局。**两者的共同点是「计划复用的前提是形状/参数匹配」**。**但主核的计划错了只是「慢」（会重算），FlashInfer 的 plan 错了可能是「错」（形状不匹配直接崩，或数值不对）**。

**「捕获时固定 query tile」对应主核的「计划里固定了并行度」。** PostgreSQL 的并行查询计划一旦选定，**并行 worker 数就固定了**，改变它需要重新规划。**这是同一个结构**：**执行策略的某些维度在「计划生成时」就被固化，之后不能改**。**「计划里的固化选择」是查询优化的本质困难**——数据库里是「要不要走索引」，推理里是「query tile 多大」。

**「多物品打分」在主核里有精确对应。** 主核的多表 JOIN、或者推荐系统的「一次请求算 N 个候选」——**都要求「每个候选只看到自己的内容」**。数据库用 JOIN 条件 + hash join 的分区实现，**FlashInfer 用「item 内位置从 0 起算」实现**。**「逻辑隔离用位置语义而非显式 mask」在两边都是更省的做法**。

对 agent 工程最直接的价值有五条。其一，**「避免数据搬运比算得更快更重要」**：agent 的长上下文场景下，任何一次 KV 拼接都是巨大浪费。其二，**「形状约束会传导」**：agent 若做投机解码或图捕获，必须理解「每请求行数固定」这类硬性前提。其三，**「用位置语义实现隔离」**：agent 的多候选并行打分可以照此设计，比用 mask 便宜。其四，**「padding 必须无害」**：agent 的定长批处理里，补齐的位置不能影响结果。其五，**「计划里的固化选择难以更改」**：agent 若缓存「某个提示词的编译计划」，**形状一变就得重来**。
