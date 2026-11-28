---
project: lmdeploy
feature: logits-process
title: 采样与 logits 处理
page_type: feature
schema_version: 1
refs:
  - path: lmdeploy/pytorch/engine/logits_process.py
    symbols: [FusedLogitsProcessor, SamplingInputs, SamplingInputsDelta]
  - path: lmdeploy/pytorch/engine/guided_process.py
    symbols: [GuidedDecodingManager]
---

# 采样与 logits 处理

## 一句话职责

把模型输出的「每个词的分数」变成「下一个 token」，同时施加温度、惩罚、top-k / top-p / min-p、坏词屏蔽、结构化约束等一系列约束。

## 机制是什么

**模型每一步输出的不是 token，而是一个「词表大小的分数向量」（logits）。** **从这个向量到 token 的转换叫采样。**

**但真实场景里，采样之前要先施加一堆约束。** 常见的有：

- **温度（temperature）**：调高更随机，调低更确定；
- **重复惩罚（repetition penalty）**：已经出现过的 token 降权；
- **top-k / top-p / min-p**：只从「足够可能」的 token 里挑；
- **坏词屏蔽（bad words）**：某些 token 直接置为负无穷；
- **结构化输出约束（guided decoding）**：JSON schema 约束。

**这些约束的顺序有讲究。** **先施加惩罚、再做截断、最后采样**——**顺序反了结果就不对**。**比如「先截断再惩罚」的话，被截断掉的 token 根本拿不到惩罚后的分数**。

**第二个难点是「批处理下的逐请求参数」。** **同一个批里，不同请求可能用不同的温度、不同的 top-k、不同的坏词表**。**所以所有约束的参数都是 `[batch_size, ...]` 形状的张量，而不是标量**。

**第三个难点是「约束的实现要快」。** **这些操作都是对 `[batch_size, vocab_size]` 的大张量做修改**——**词表动辄 15 万到 25 万，批大小几十，就是几百万个元素**。**每个约束都做一次完整的读写会很慢**。**所以需要「融合」**——**把所有 logits 处理器合成一个 kernel 一次算完**。

**第四个难点是「结构化约束不是数值操作」。** **JSON schema 约束要靠一个语法状态机**——**每生成一个 token，状态机就根据这个 token 推进一格，同时算出「哪些 token 是合法的」**。**这与数值约束是两种机制**，但要合并到同一条流水线上。

## 怎么实现的

**约束的实现全部是「就地修改（in-place）」**。看这段：

```python
def _filter_topk_sorted_(scores: torch.Tensor, topk: torch.LongTensor, filter_value: float = -float('inf')):
    """Filter topk on sorted scores."""
    filter_value = -float('inf')
    num_tokens = scores.size(1)
    token_idx = torch.arange(num_tokens, device=scores.device)
    mask = token_idx[None, :] >= topk[:, None]
    scores.masked_fill_(mask, filter_value)
    return scores
```

**三个要点**：

- **函数名带 `_sorted_` 后缀**——**它假设 scores 已经排过序**。**为什么？因为 `top-k` 只看前 k 个，如果没排序就得先排序，而排序很贵**。**「排序只做一次，后续约束都在有序数组上做」是这组优化的大头**；
- **用 `masked_fill_` 而不是布尔索引赋值**——**`masked_fill_` 是就地操作，不产生新的张量**。**这避免了反复分配 `[batch, vocab]` 大张量**；
- **`token_idx[None, :] >= topk[:, None]`**——**用广播构造 mask，不显式建 `[batch, vocab]` 的索引张量**。**「广播比较代替 gather」是 GPU 上的标准优化**。

**`_filter_topp_sorted_` 展示了 top-p 的正确实现**：

```python
softmax_scores = scores.softmax(-1)
cum_scores = softmax_scores.cumsum(1) - softmax_scores
mask = cum_scores > topp[:, None]
mask[:, 0] = False  # keep at least one
scores.masked_fill_(mask, filter_value)
```

**三个细节**：

- **`cumsum(1) - softmax_scores` 是「累积和减去自己」得到「前缀和（不含自己）」**——**这是计算「排在前面的累积概率」的技巧**；
- **「`mask[:, 0] = False` 保留至少一个」**——**这是一个保护**：**如果 top-p 很小（比如 0.01）而最高概率也只有 0.005，那么按累积概率 mask 会把所有 token 都屏蔽掉**，**导致 softmax 全是 -inf、结果是 NaN**。**「任何截断都必须保证至少留一个候选」是一条铁律**；
- **在 softmax 之后才比较**——**top-p 是概率域的概念，不是分数域**。

**`_filter_minp_sorted_` 是「相对阈值」的实现**：

```python
softmax_scores = scores.softmax(-1)
top_probs, _ = softmax_scores.max(dim=-1, keepdim=True)
scaled_min_p = minp.unsqueeze(dim=1) * top_probs
mask = softmax_scores < scaled_min_p
```

**「min-p 是相对于最高概率的比例」**——**保留概率 ≥ min_p × 最高概率的 token**。**它比 top-p 更有适应性**：**top-p 是绝对累积阈值，min-p 是相对阈值**。**「相对阈值在不同置信度的场景下表现一致」是 min-p 的设计动机**。

**`_process_repetition_penalty_` 处理重复惩罚**：

```python
score = torch.gather(scores, 1, input_ids)
penalty = penalty.to(score.dtype)
score = torch.where(score < 0, score * penalty[:, None], score / penalty[:, None])
scores.scatter_(1, input_ids, score)
```

**「负分数乘惩罚、正分数除惩罚」**——**这是 repetition penalty 的标准语义**：**「负 logits 变得更负、正 logits 变得更小」**。**两种符号用不同运算，是因为 logits 可以是负数**。

**注意 `gather` + `scatter_` 的组合**：**先取出已出现 token 的分数、算完再写回去**。**这是「原地修改一个子集」的标准做法**。

**坏词屏蔽的 docstring 极其详尽**，说明了掩码的语义：

```python
def _process_bad_words_(...):
    """...
        bad_words (torch.Tensor): A tensor of shape ``[batch_size, num_bad_words]``
            containing token indices that should be suppressed. **Invalid or masked
            positions may contain negative values; these entries are ignored and not
            used as indices into ``scores``.**
        mask (torch.Tensor): A boolean tensor with the same shape as ``bad_words``.
            Positions with ``True`` indicate that the corresponding entry in
            ``bad_words`` is a valid bad-word index that should be filtered.
            Positions with ``False`` are treated as invalid/masked and are not
            applied to ``scores``.
    """
    if is_ascend():
        from lmdeploy.pytorch.backends.ascend.logits import _process_bad_words_ as ascend_bad_words
        return ascend_bad_words(scores, bad_words, mask, filter_value)
    valid_bad_words = bad_words.where(mask, 0)
    filtered_scores = scores.gather(1, valid_bad_words)
    filtered_scores[mask] = filter_value
    scores.scatter_(1, valid_bad_words, filtered_scores)
    return scores
```

**三个要点**：

- **「无效位置可能含负值，这些条目被忽略，不作为索引」**——**因为负索引在 PyTorch 里是合法的（从尾部数）**，**如果直接 gather 会读到错误的 token**。**所以必须先用 `where(mask, 0)` 把无效位置替换成合法索引 0**，**再用 `filtered_scores[mask] = filter_value` 只改有效位置**。**「掩码必须同时用于索引与写入」是这个实现的核心技巧**；
- **「昇腾有专门的实现」**——**`is_ascend()` 分支导入 `ascend_bad_words`**。**这又是「后端专用 kernel」的模式**（见 [c01](c01-backend-spec.md)）；
- **原地修改并返回同一个张量**——**避免分配**。

**`SamplingInputs` 与 `SamplingInputsDelta` 这两个名字说明了一个重要设计**：

**「Delta」意味着「采样输入可以增量更新」。** **同一个会话在流式生成时，每一步的采样参数可能只变一点点**（比如只加了一条坏词、一个 logit bias 改了）。**「Delta」机制让调用方只传变化部分，而不是每步重传全部参数**。

**这在流式场景是巨大的优化**——**采样参数里可能有 bad_words 表（几十个 token）、logit_bias（几十项），每步全量重传是浪费**。

**`FusedLogitsProcessor` 是「融合处理器」**——**把所有 logits 处理合成一个操作**。**名字里的 Fused 说明这不是简单的「依次调用各个处理器」，而是真的融合成一个 kernel**。

**`GuidedDecodingManager` 是「结构化解码管理器」**——**它管理 JSON schema / 正则表达式 / 语法这些约束的状态机**。

## 关键取舍

**源码事实：** `_filter_topk_sorted_` / `_filter_topp_sorted_` / `_filter_minp_sorted_` 均以 `_sorted_` 结尾，假设分数已排序；用 `masked_fill_` 就地修改；`_filter_topp_sorted_` 有 `mask[:, 0] = False  # keep at least one`。

**源码事实：** `_process_repetition_penalty_` 用 `torch.where(score < 0, score * penalty, score / penalty)`，配合 `gather` + `scatter_`。

**源码事实：** `_process_bad_words_` 的 docstring 写「Invalid or masked positions may contain negative values; these entries are ignored and not used as indices into scores」；实现用 `bad_words.where(mask, 0)` + `filtered_scores[mask] = filter_value`；`is_ascend()` 时改走 `ascend_bad_words`。

**源码事实：** `logits_process.py` 定义 `SamplingInputs`、`SamplingInputsDelta` 与 `FusedLogitsProcessor`；`guided_process.py` 定义 `GuidedDecodingManager`。

**架构推论：** 「排序一次，后续都在有序数组上做」是这组实现的性能核心。**top-k、top-p、min-p 三个约束都需要顺序信息**——**如果各自排一次，词表 15 万的排序成本会淹没一切**。**「把公共的前置计算提出来复用」是所有流水线型优化的第一原则**。

**架构推论：** 「top-p 必须保留至少一个」是一条**正确性铁律**，不是优化。**「截断可能把候选集清空」**——**这在任何「按阈值筛选」的算法里都是陷阱**。**正确性铁律要写在代码里，不能指望调用方传一个合理的参数**。

**架构推论：** 「掩码同时用于索引与写入」是**「无效输入不得影响结果」**的通用写法。**如果只把无效位置的分数改掉而不改索引，就会写到 token 0 头上**——**token 0 通常是最高频的词，会造成难以察觉的输出污染**。**这类 bug 极难发现，因为它只在特定批次出现且不报错**。

**架构推论：** 「Delta 采样输入」体现了**「流式场景下状态是增量的」**这一事实。**「重复传全量参数」是流式接口最常见的性能陷阱**——**参数可能比输出还大**。**「参数也要增量」是流式 API 设计的通则**。

**架构推论：** 「结构化约束与数值约束分成两套机制但要汇入同一流水线」反映了**「约束的性质不同但最终都要改同一个张量」**。**数值约束是「无状态的、逐 token 独立的」；语法约束是「有状态的、跨 token 关联的」**。**两者的实现难度差一个量级，但输出侧是统一的**。

对 agent 工程最直接的价值有五条。其一，**「公共前置计算要复用」**：agent 的采样链若有多步过滤，**排序一次就够**。其二，**「截断必须保留至少一个候选」**：agent 的工具调用解析若按阈值筛候选，**清空会变成难查的 bug**。其三，**「无效输入不得影响结果」**：agent 的坏词表、掩码里常有无效项，**必须同时用于索引与写入**。其四，**「参数也要增量传」**：agent 的流式接口若每步重传全部采样参数，**开销可能超过输出本身**。其五，**「约束的顺序不可换」**：agent 若自定义采样链，**先惩罚后截断的顺序不能颠倒**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lmdeploy/pytorch/engine/logits_process.py` | `FusedLogitsProcessor` | 融合的 logits 处理链 |
| `lmdeploy/pytorch/engine/logits_process.py` | `SamplingInputs` | 采样输入参数 |
| `lmdeploy/pytorch/engine/logits_process.py` | `SamplingInputsDelta` | 采样输入的增量形式 |
| `lmdeploy/pytorch/engine/logits_process.py` | `_filter_topk_sorted_` | top-k 截断（要求已排序） |
| `lmdeploy/pytorch/engine/logits_process.py` | `_filter_topp_sorted_` | top-p 截断（保留至少一个） |
| `lmdeploy/pytorch/engine/logits_process.py` | `_filter_minp_sorted_` | min-p 相对阈值截断 |
| `lmdeploy/pytorch/engine/logits_process.py` | `_process_repetition_penalty_` | 重复惩罚（正负分数分别处理） |
| `lmdeploy/pytorch/engine/logits_process.py` | `_process_bad_words_` | 坏词屏蔽（掩码同时用于索引与写入） |
| `lmdeploy/pytorch/engine/guided_process.py` | `GuidedDecodingManager` | 结构化输出的约束状态机 |

## 参考

- [lmdeploy 源码仓库](https://github.com/InternLM/lmdeploy)
- [lmdeploy 源码：lmdeploy/pytorch/engine/logits_process.py](https://github.com/InternLM/lmdeploy/blob/main/lmdeploy/pytorch/engine/logits_process.py)
- [lmdeploy 源码：lmdeploy/pytorch/engine/guided_process.py](https://github.com/InternLM/lmdeploy/blob/main/lmdeploy/pytorch/engine/guided_process.py)
- [Hugging Face：min-p 采样（arXiv:2407.01082）](https://arxiv.org/abs/2407.01082)

## 与主核 / AI 的关系

lmdeploy 的采样与 logits 处理与主核（多模态数据库内核）在「**如何在结果上施加用户约束**」这个问题上同构，而两边的实现难度差异巨大——**这个差异本身就是最有价值的对照**。

**「在结果上施加约束」在数据库里是「查询改写 / 计划约束」。** PostgreSQL 的 `enable_seqscan`（禁用顺序扫描）、`constraint_exclusion`（按约束排除分区）、`pg_hint_plan`（提示优化器）——**都是在优化器已经算出候选结果之后，对「选哪个」施加约束**。**而 lmdeploy 是在「词表级分数」上施加约束**。

**约束的粒度差别巨大。** PostgreSQL 的约束作用于「表 / 分区 / 计划」这个粒度——**候选空间是几十个计划**；lmdeploy 的约束作用于「每个 token」——**候选空间是 15 万到 25 万个**。**「约束粒度决定了实现成本」**——**这也是为什么数据库的约束优化可以做成「排除表」（整数级别的代价），而采样约束必须做成「GPU 上的张量操作」**。

**「排序一次，后续都在有序数组上做」在数据库里有精确对应：索引扫描拿到有序结果后，后续算子的成本假设有序性。** PostgreSQL 的 `IndexScan` 产出有序元组，上游的 `MergeJoin` 就能省掉排序——**「避免重复排序」是查询优化的核心收益之一**。**两边的机制完全同构，只是词表比表大几个数量级**。

**「截断必须保留至少一个候选」在数据库里对应「优化器不能返回空计划」。** **一个查询无论多离谱，也必须给出一条能执行的计划**——**宁可慢，不可空**。lmdeploy 的 `mask[:, 0] = False` 是同一原则：**「任何过滤都不能把结果清空」**。**这在两边的后果都是一样的：清空会导致 NaN 或崩溃，而不是「没有结果」**。

**「掩码同时用于索引与写入」在数据库里对应「无效的元组标识不能进索引查找」。** 主核的向量索引里，若一个过滤后的元组 ID 是 -1（无效），**不能拿它去查索引**——**否则会命中某个真实的向量**。**主核的分层纪律里「xid 必须显式传参，不得藏进共享对象」是同一类严谨性要求**：**无效标识必须显式无效，不能靠运气**。

**「Delta 采样输入」在数据库里对应「增量维护的统计信息」**——**PostgreSQL 的 `ALTER TABLE` 后统计信息是增量更新的，不需要全量重算**。**「参数有变化时只传变化部分」是所有长期运行系统的通则**。

**「结构化约束与数值约束分成两套机制」在数据库里对应「语法分析与代价估算分开」。** PostgreSQL 把 SQL 的语法分析（parser）与优化（planner）分成两套完全独立的机制，**但它们通过同一个「分析树」数据结构衔接**。lmdeploy 的数值约束与语法约束也是两套机制，**通过「都改同一个 logits 张量」衔接**。**「异构机制通过统一接口衔接」是两种系统的共同结构**。

**但有一处根本不同值得点明：数据库的约束是「确定性的」，采样的约束是「统计性的」。** PostgreSQL 的 `enable_seqscan` 开启就一定不用顺序扫描；**而采样约束的效果依赖于模型的输出分布**——**同一个 top-p 在不同模型、不同温度下的实际效果差别很大**。**这意味着「采样参数的正确性无法像数据库那样通过『检查配置是否合法』来保证」**——**只能靠实测**。

对 agent 工程最直接的价值有五条。其一，**「公共前置计算要复用」**：agent 的采样链若有多步过滤，排序一次就够。其二，**「截断必须保留至少一个候选」**：agent 的工具调用解析若按阈值筛候选，清空会变成难查的 bug。其三，**「无效输入不得影响结果」**：agent 的坏词表、掩码里常有无效项，必须同时用于索引与写入。其四，**「参数也要增量传」**：agent 的流式接口若每步重传全部采样参数，开销可能超过输出本身。其五，**「约束的顺序不可换」**：agent 若自定义采样链，先惩罚后截断的顺序不能颠倒。
