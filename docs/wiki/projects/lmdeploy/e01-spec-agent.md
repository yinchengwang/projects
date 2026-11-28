---
project: lmdeploy
feature: spec-agent
title: 投机解码代理
page_type: feature
schema_version: 1
refs:
  - path: lmdeploy/pytorch/spec_decode/spec_agent.py
    symbols: [SpecModelAgent]
  - path: lmdeploy/pytorch/spec_decode/reject_sampler.py
    symbols: [RejectionSampler]
---

# 投机解码代理

## 一句话职责

用一个小的 draft 模型先猜几个 token，再让大模型一次性验证——并保证「猜中就白赚，猜错也不影响正确性」。

## 机制是什么

**投机解码解决的是一个具体的性能矛盾：**

- **decode 阶段每步只生成 1 个 token**，**但这一步要把整个模型的权重读一遍**；
- **所以 decode 是「带宽受限」的**——**GPU 算力用不满，瓶颈在把权重搬上来**。

**「能不能一次验证多个 token？」**——**这是投机解码的出发点**。

**做法是：**

1. **draft 模型（小、快）连续生成 K 个候选 token**；
2. **大模型把这 K 个 token 与上一个 token 一起做一次前向**——**这一次前向算出 K+1 个位置的分布**；
3. **逐个比对：如果第 i 个 token 与大模型的 argmax 一致，就「接受」；否则拒绝，从那里截断**。

**关键在于「一次前向算 K+1 个位置」是可行的**——**因为注意力是因果的，第 i 个位置的计算本来就需要前 i-1 个位置的 KV**，**而这些 KV 在 draft 阶段已经算好了**。

**所以如果 draft 猜得准，就用一次大模型前向换来了 K+1 个 token**——**「用带宽换算力」**。

**「猜错也不影响正确性」是投机解码的数学保证**——**这来自「拒绝采样」的严格论证**：**接受概率不是「argmax 匹配就 100% 接受」，而是一个与目标分布匹配的修正过程**。**这是投机解码能商用几十年的数学基础**。

**实现上的难点在于「批内的展开」**：**draft 阶段是「批大小 B、每步 1 个 token」，验证阶段是「批大小 B、每步 K+1 个 token」**——**采样参数（温度、top-p、坏词表）要按 token 展开**。

## 怎么实现的

**`SpecModelAgent` 继承 `BaseSpecModelAgent`**——**基类在 `base.py`**，**这是「投机解码有多种实现（EAGLE、MTP、n-gram 等）」的体现**。

**依赖的 `ProposalMethod` 与 `build_specdecode_proposer` 说明「提案方法是可插拔的」**：

```python
from .proposers.base import (
    ProposalContext,
    ProposalMethod,
    build_specdecode_proposer,
)
```

**「提案方法」是一个抽象概念**——**EAGLE、MTP、n-gram 猜测都是不同的提案方法**。**把它们抽象成同一个接口，意味着「验证与接受」的逻辑可以复用**。

**`ProposalContext` 是「提案的上下文」**——**draft 模型要知道自己要预测什么**（当前序列、已生成的 token、可能的树结构）。

**`RejectionSampler` 是「拒绝采样器」**——**实现那个「猜中就接受、猜错按修正概率接受」的数学过程**。

**`_expand_sampling_inputs` 是本组最精细的一段代码**，它把「按批的采样参数」展开成「按 token 的采样参数」：

```python
def _expand_sampling_inputs(sampling_inputs: SamplingInputs, num_tokens: int) -> SamplingInputs:
    """Expand per-batch SamplingInputs to per-token by repeating each batch
    element num_tokens times via repeat_interleave."""
    if num_tokens == 1:
        return sampling_inputs

    from dataclasses import fields
    out_dict = {}
    for f in fields(sampling_inputs):
        k = f.name
        v = getattr(sampling_inputs, k)
        if isinstance(v, torch.Tensor):
            v = v.repeat_interleave(num_tokens, dim=0)
            if k == 'random_offsets':
                # Each token position needs a different offset for
                # reproducible but distinct random sampling
                arange = torch.arange(num_tokens, device=v.device)
                v = v + arange.repeat(sampling_inputs.batch_size)
        elif k in _SCALAR_FIELDS or k in _GLOBAL_FIELDS:
            pass
        elif isinstance(v, np.ndarray) and v.ndim >= 1 and v.shape[0] == sampling_inputs.batch_size:
            v = np.repeat(v, num_tokens, axis=0)
        elif isinstance(v, (list, tuple)) and len(v) == sampling_inputs.batch_size:
            v = type(v)(_item for elem in v for _item in [elem] * num_tokens)
    out_dict[k] = v

    out_dict['batch_size'] = sampling_inputs.batch_size * num_tokens
    return SamplingInputs(**out_dict)
```

**「按字段类型分类处理」是这段代码的核心**。**四种情况**：

- **张量**：`repeat_interleave(num_tokens, dim=0)`——**「每个批次元素重复 num_tokens 次」而不是「整个张量重复 num_tokens 次」**。**这个区别至关重要**：`repeat_interleave` 产生的是 `[b0, b0, b1, b1, ...]`（元素级重复），而 `repeat` 产生的是 `[b0, b1, ..., b0, b1, ...]`（整块重复）。**前者才对**——**因为展开后的批是「批内连续的 K 个 token」**；
- **标量字段 / 全局字段**（`_SCALAR_FIELDS` / `_GLOBAL_FIELDS`）：**`pass`——原样保留，不重复**；
- **numpy 数组**：按 `np.repeat(v, num_tokens, axis=0)` 展开；
- **列表 / 元组**：用推导式把每个元素重复 num_tokens 次。

**「标量字段与全局字段要区别对待」是这个设计里最容易被忽略但最重要的细节**：

```python
# Fields that hold a single scalar value shared across the expanded batch.
_SCALAR_FIELDS = frozenset({
    'max_top_k', 'has_greedy', 'min_top_p', 'max_num_logprobs',
    'max_repetition_ngram_size',
})
# Fields that are global (not per-batch-element) and should not be
# repeated when expanding sampling inputs.
_GLOBAL_FIELDS = frozenset({
    'session_to_cleanup',
})
```

**两类字段都不该被展开，但原因不同**：

- **`_SCALAR_FIELDS`（`max_top_k`、`has_greedy`、`min_top_p`、`max_num_logprobs`、`max_repetition_ngram_size`）**：**「它们本来就是单个标量，在整个扩展批里共享」**——**`max_top_k` 是「top-k 的上限」，不管这个批里有几个 token，它就是一个值**；
- **`_GLOBAL_FIELDS`（`session_to_cleanup`）**：**「它是全局的（不是按批元素的），不应该被重复」**——**`session_to_cleanup` 是一个「要清理的会话列表」**，**如果按 batch_size 重复它，就会把同一个会话列表复制 N 份**——**而这个列表是要在生成结束后执行的**，**重复执行会导致重复清理**。

**「标量」与「全局」的区分很精细**：**前者是「值本身是一个标量」，后者是「值的语义是全局的，即使它是个集合」**。**如果只按类型判断（集合就展开），`session_to_cleanup` 会被错误展开**。**这说明「字段的语义不能从类型推断」**。

**`random_offsets` 的特殊处理是另一个精细点**：

```python
if k == 'random_offsets':
    # Each token position needs a different offset for
    # reproducible but distinct random sampling
    arange = torch.arange(num_tokens, device=v.device)
    v = v + arange.repeat(sampling_inputs.batch_size)
```

**「每个 token 位置需要不同的偏移，才能既可复现又互不相同地随机采样」**。

**背景是「随机种子与位置绑定」的常见做法**（见 sglang 的 `_SAMPLE_SEED_STRIDE` 黄金比例散开）：**如果所有 token 位置用同一个偏移，随机数序列会相关**——**采样出的 token 可能出现规律性**。**加上位置索引让每个位置的随机流不同**。

**「`arange.repeat(sampling_inputs.batch_size)`」**——**注意是 `repeat` 而不是 `repeat_interleave`**——**因为这里要的是「位置索引序列 0..K-1 重复 batch_size 次」，与前面的元素级重复刚好相反**。**这是一个容易写错的地方**。

**`if num_tokens == 1: return sampling_inputs` 是快速路径**——**投机解码的 K 可能是 1（等于不用投机），这时不需要任何展开**。

**「用 `dataclasses.fields` 反射遍历字段」而不是手写每个字段的展开逻辑**——**这意味着「新增一个采样参数时，展开逻辑自动生效」**。**代价是「类型判断覆盖不全的类型时会静默不展开」**——**比如新增一个 `dict` 类型的字段，就会被跳过**。**「反射式通用处理」换来了可扩展性，换来了对少见类型的漏处理**。

## 关键取舍

**源码事实：** `_expand_sampling_inputs(sampling_inputs, num_tokens)` 用 `dataclasses.fields` 反射遍历；张量走 `repeat_interleave(num_tokens, dim=0)`；`_SCALAR_FIELDS` 与 `_GLOBAL_FIELDS` 走 `pass`（不展开）；numpy 数组走 `np.repeat(v, num_tokens, axis=0)`；列表/元组走推导式重复。

**源码事实：** `_SCALAR_FIELDS = frozenset({'max_top_k', 'has_greedy', 'min_top_p', 'max_num_logprobs', 'max_repetition_ngram_size'})`，注释「Fields that hold a single scalar value shared across the expanded batch.」

**源码事实：** `_GLOBAL_FIELDS = frozenset({'session_to_cleanup'})`，注释「Fields that are global (not per-batch-element) and should not be repeated when expanding sampling inputs.」

**源码事实：** `random_offsets` 特殊处理：`v = v + arange.repeat(sampling_inputs.batch_size)`，注释「Each token position needs a different offset for reproducible but distinct random sampling」。

**源码事实：** `num_tokens == 1` 时直接返回原对象；最后 `out_dict['batch_size'] = sampling_inputs.batch_size * num_tokens`。

**源码事实：** `spec_agent.py` 依赖 `ProposalContext` / `ProposalMethod` / `build_specdecode_proposer`（来自 `.proposers.base`）、`RejectionSampler`（来自 `.reject_sampler`）、`GuidedSpecHelper`；`SpecModelAgent` 继承 `BaseSpecModelAgent`。

**架构推论：** 「`repeat_interleave` 而不是 `repeat`」是**「元素级重复 vs 整块重复」**的区分。**这一个词的差别，如果写反了，整个验证阶段的采样参数就会错位到别的请求上**——**而这种 bug 表现为「输出偶尔很怪」，极难定位**。**「批量操作的方向性必须逐例验证」是张量代码的基本纪律**。

**架构推论：** 「标量 vs 全局的区分」揭示了**「类型不能表达语义」**这一普遍困难。**`session_to_cleanup` 是一个列表，但它在语义上是全局的**。**如果只用「按类型判断是否展开」的通用规则，它会被错误展开**——**而后果是「会话被重复清理」**，**这在生产环境里表现为「某个会话的状态莫名丢失」**。**「有例外就要显式列出」是必要之恶**。

**架构推论：** 「反射式遍历字段 + 显式例外表」的组合是**「通用规则 + 语义例外」**的典型折中。**纯通用规则（按类型判断）覆盖不了语义例外；纯手写（逐字段列举）维护成本高且易漏**。**`frozenset` 的例外表是「把语义判断显式化」**——**读代码的人一眼能看出哪些字段有特殊语义**。

**架构推论：** 「随机偏移加位置索引」是对**「可复现性」与「多样性」这对矛盾**的处理。**「可复现」要求相同输入得相同输出；「多样」要求同一批里的不同位置不要相关**。**用「基础偏移 + 位置索引」同时满足两者**。**这与 sglang 的「种子乘黄金比例散开」是同一思路**。

**架构推论：** 「提案方法可插拔」是**「投机解码的算法在快速演进」**的反映。**EAGLE 用一个额外的网络预测下一层的隐状态，MTP 直接复用主模型的多 token 预测头，n-gram 则完全不用模型**——**三者的验证与接受逻辑完全相同，差别只在「怎么猜」**。**「把变化的部分与不变的部分分开」是可插拔架构的收益**。

对 agent 工程最直接的价值有五条。其一，**「元素级重复 vs 整块重复」**：agent 若把批参数展开到 token 维度，**方向写反会导致参数错位到别的请求**。其二，**「类型不能表达语义」**：agent 的扩展参数表里要显式列出「语义上是全局的」字段。其三，**「可复现 + 多样并存」**：agent 的工具调用若要可复现又要多样，**可用「基础种子 + 位置索引」**。其四，**「把变化的部分与不变的部分分开」**：agent 的多种策略实现应共用验证逻辑。其五，**「反射式通用处理 + 显式例外表」**：agent 的参数扩展表新增字段时要确认类型被覆盖。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lmdeploy/pytorch/spec_decode/spec_agent.py` | `SpecModelAgent` | 投机解码代理主体 |
| `lmdeploy/pytorch/spec_decode/spec_agent.py` | `_expand_sampling_inputs` | 采样参数按 token 展开 |
| `lmdeploy/pytorch/spec_decode/spec_agent.py` | `_SCALAR_FIELDS` | 跨扩展批共享的标量字段 |
| `lmdeploy/pytorch/spec_decode/spec_agent.py` | `_GLOBAL_FIELDS` | 语义全局、不该被重复的字段 |
| `lmdeploy/pytorch/spec_decode/reject_sampler.py` | `RejectionSampler` | 拒绝采样（接受 / 修正） |

## 参考

- [lmdeploy 源码仓库](https://github.com/InternLM/lmdeploy)
- [lmdeploy 源码：lmdeploy/pytorch/spec_decode/spec_agent.py](https://github.com/InternLM/lmdeploy/blob/main/lmdeploy/pytorch/spec_decode/spec_agent.py)
- [投机解码论文（ICLR'24）](https://arxiv.org/abs/2211.17192)
- [EAGLE 论文（arXiv:2401.15077）](https://arxiv.org/abs/2401.15077)

## 与主核 / AI 的关系

lmdeploy 的投机解码代理与主核（多模态数据库内核）在「**先猜后验、以低代价换取高吞吐**」这个问题上同构，而两者的数学基础都是**「拒绝采样保证结果分布不变」**——**这个共同点在数据库里有精确的对应：视图物化与查询重写**。

**「先猜后验」在数据库里的形态是「物化视图」与「索引」**：**数据库不实时算，而是提前算好（或索引好）再取**。**投机解码的 draft 模型扮演的就是「物化的近似结果」**。

**但两者的正确性论证完全不同，这是最值得说清的地方。**

- **物化视图的正确性靠「失效条件」**：**数据变了就要重建（REFRESH）**，**重建之前可能读到旧数据**——**但那是「陈旧」不是「错误」**；
- **投机解码的正确性靠「拒绝采样」**：**它保证输出的分布与「直接用大模型采样」完全一致**——**不是近似，是分布意义上的等价**。

**主核里也有「分布等价」的机制**：**PostgreSQL 的并行查询不会改变结果**（只是快一点）；**查询优化器的等价变换（谓词下推、子查询改写）也不改变结果**。**这些机制都遵守「优化不能改变语义」的铁律**。**投机解码是同一条铁律在推理领域的体现**——**「加速手段不能改变输出分布」**。

**「draft 模型扮演物化视图」这个类比还能继续推。** **物化视图的成本问题是「刷新代价」**——**数据变了要重算**；**投机解码的成本问题是「验证代价」**——**猜错了要回退**。**PostgreSQL 的物化视图在并发刷新时用「旧版本 + 新版本并存」保证读的一致性**；**投机解码在猜错时用「拒绝并从分歧点截断」保证分布的正确性**。**两者的共同点是「不追求『全对』，而是追求『结果等价』」**。

**「`_SCALAR_FIELDS` 与 `_GLOBAL_FIELDS` 的语义区分」在主核里有精确对应：PostgreSQL 的 GUC 参数作用域。** **PG 的 `SET` 有三种作用域**——**会话级（`SET`）、数据库级（`ALTER DATABASE SET`）、全局级（`ALTER SYSTEM`）**。**「`max_top_k` 是会话级、`session_to_cleanup` 是引擎全局级」**——**这正是 lmdeploy 区分「标量」与「全局」的根据**。**「参数的��用域不能从值的形式推断」是两边共同的教训**。

**「随机偏移加位置索引」在主核里有更古老的对应：PostgreSQL 的 `random()` 与 `setseed()`。** **PG 的 `random()` 在同一查询的不同行上给出不同值，而 `setseed()` 让结果可复现**——**这与「基础偏移 + 位置索引」是同一个设计**。**PG 的实现是「会话级种子 + 每个 `random()` 调用推进序列」**，**lmdeploy 是「基础偏移 + 位置索引」**——**目标相同（可复现 + 多样），机制不同**。

**「提案方法可插拔」在主核里有精确对应：PostgreSQL 的访问方法（AM）框架。** **PG 的索引有 `am`（access method）抽象**——B-tree、GiST、GIN、BRIN 各一个实现，**而扫描、排序、连接的逻辑对所有索引类型通用**。**lmdeploy 的「提案方法」与「验证接受逻辑」的分离是同构的**——**「把『怎么产生候选』与『怎么验证候选』分开」**。

**但有一处主核领先：PG 的索引是「持久化的」，投机解码的 draft 模型是「临时的」。** **PG 的物化视图可以离线刷新、可以只读副本、可以在多台机器上共享**；**而投机解码的 draft 输出只能在这一次前向里用**。**这决定了「复用」的空间**：**投机解码的复用只在单次请求内**。

对 agent 工程最直接的价值有五条。其一，**「加速手段不能改变输出分布」**：agent 的任何加速（缓存、预取、批处理）都要保证结果等价。其二，**「先猜后验要有明确的正确性论证」**：agent 若用「先检索再验证」加速，**必须说清检索错了会怎样**。其三，**「元素级重复 vs 整块重复」**：agent 若把批参数展开到 token 维度，方向写反会导致参数错位。其四，**「参数作用域不能从值的形式推断」**：agent 的参数要区分会话级与全局级。其五，**「可复现 + 多样并存」**：agent 的工具调用若要可复现又要多样，可用「基础种子 + 位置索引」。
