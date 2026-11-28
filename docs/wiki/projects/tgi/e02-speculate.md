---
project: tgi
feature: speculate
title: 投机解码
page_type: feature
schema_version: 1
refs:
  - path: server/text_generation_server/utils/speculate.py
    symbols: [get_speculate, set_speculate]
  - path: server/text_generation_server/utils/tokens.py
    symbols: [create_n_gram_speculation]
---
## 一句话职责

用一个「便宜的猜测」一次猜好几个 token，再用一次昂贵的前向把猜测批量验证掉。

## 机制是什么

**投机解码（Speculative Decoding）的核心洞察是「解码阶段是访存瓶颈，不是算力瓶颈」**。

**为什么？** **生成时每步只算一个 token**——**但要把整个模型的权重从显存读一遍**。**算力用了一点点，访存用满了**。**GPU 的算力是空的，但带宽被榨干了**。

**投机解码的解法**：

1. **「草稿」**：**用一个便宜的方法（小型模型、n-gram 查表）猜 K 个 token**；
2. **「验证」**：**用大模型**一次性**并行验证这 K 个 token**——**这一步是算力密集的，但正好把访存瓶颈掩盖了**；
3. **「接受」**：**验证通过的部分接受，只对第一个不匹配的位置重新采样**。

**关键性质：「接受长度期望大于 1 时，加速比大于 1」**——**而且输出分布与不用投机时完全一致**（**这是投机解码最重要的理论保证**）。

**TGI 实现的是「n-gram 投机」**——**也叫 prompt lookup decoding**：

**原理是「如果之前出现过同样的 token 序列，后面很可能继续出现同样的 token」**。**这在代码补全、文档问答、表格续写等场景下命中率极高**。

**它的极端形态是「自投机」**——**用大模型自己之前生成的内容当草稿**。

## 怎么实现的

**`speculate.py` 只有 11 行**——**因为它只做一件事：存一个全局的投机长度**：

```python
SPECULATE = None


def get_speculate() -> int:
    global SPECULATE
    return SPECULATE


def set_speculate(speculate: int):
    global SPECULATE
    SPECULATE = speculate
```

**「一个模块级全局变量 + 两个存取函数」**——**这是最简单的「全局配置」写法**。**与 ollama 的 `RenderImgTags` 是同一形态**（**「进程级、初始化后不变」的配置用全局变量是合理的**）。

**注意 `get_speculate` 的返回类型标注是 `int`，但初值是 `None`**——**类型标注与实际不符**。**这是 Python 里常见的宽松**。

**`create_n_gram_speculation` 是「n-gram 猜测」的实现**：

```python
def create_n_gram_speculation(
    input_ids: torch.Tensor,
    next_ids: torch.Tensor,
    accepted_ids: torch.Tensor,
    speculate: int,
    verbose: bool,
):
    # Very trivial approach, find first match in the string.
    # This is much less refined than actual n-gram but seems to work
    # relatively OK in grounded mode and is by far much faster with
    # much less worst case complexity as everything happens on device.
    B = accepted_ids.shape[0]
    device = input_ids.device
    seeds = next_ids[accepted_ids.cumsum(dim=-1) - 1]
    indices = (input_ids == seeds.unsqueeze(-1)).max(dim=1).indices + 1
    all_indices = indices.unsqueeze(-1).expand(B, speculate) + torch.arange(
        speculate, device=device
    )
    all_indices = torch.clamp(all_indices, max=input_ids.shape[1] - 1)

    speculative_ids = input_ids.gather(dim=-1, index=all_indices)
    return speculative_ids
```

**源码注释非常坦诚**：

> Very trivial approach, find first match in the string. This is much less refined than actual n-gram but seems to work relatively OK in grounded mode and is **by far much faster with much less worst case complexity as everything happens on device**.

**「这不是真正的 n-gram，是个极其简单的实现」**——**它只找「第一个匹配」，不做完整的 n-gram 匹配**。

**算法的四步**：

1. **`seeds = next_ids[accepted_ids.cumsum(dim=-1) - 1]`**——**找出每个序列「上一次被接受的 token」**（**`cumsum` 累加已接受数，`-1` 取最后一个已接受位置的下标**）；
2. **`indices = (input_ids == seeds.unsqueeze(-1)).max(dim=1).indices + 1`**——**在历史里找第一个等于 seed 的位置**（**`max` 对布尔张量取「最大值的下标」，即第一个 True**）；
3. **`all_indices = indices.unsqueeze(-1).expand(B, speculate) + torch.arange(speculate)`**——**从匹配位置往后取 `speculate` 个下标**；
4. **`input_ids.gather(dim=-1, index=all_indices)`**——**把这些位置的 token 取出来当草稿**。

**「全程在 GPU 上用张量算」**——**这是这个实现最重要的性质**。**如果用 Python 循环去找匹配点，**每一步都要把张量搬回主机，**开销会吃掉全部收益**。

**`torch.clamp(all_indices, max=input_ids.shape[1] - 1)`**——**防止越界**（**匹配位置加上 speculate 可能超出历史长度**）。

**「`+ 1` 的偏移」值得注意**——**匹配到的是 seed 本身的位置，**草稿要从**下一个**位置开始**。

**「`max(dim=1).indices` 取第一个 True」这个技巧很巧妙但也有隐患**：**如果整行都没有匹配，`.max()` 返回全 False 的第一个下标 0**，**结果是错的但不会报错**。**「静默的错误结果比崩溃更难发现」**。

**`HeterogeneousNextTokenChooser` 的构造函数接受 `speculate` 之外的很多 per-sequence 参数**（`watermark` / `temperature` / `repetition_penalty` / `frequency_penalty` / `top_k` / `top_p` / `typical_p` / `do_sample` / `seeds` / `grammars` / `grammar_types` / `fsm_grammar_states`）——**这些全是 `List`**，**即 per-sequence 的列表**。

**「`grammars` 与 `grammar_types` 是 per-sequence 的」**——**这意味着每个请求可以用不同的语法约束**（见 [d02](d02-logits.md)）。

## 关键取舍

**源码事实：** `server/text_generation_server/utils/speculate.py`（11 行）定义模块级 `SPECULATE = None` 与 `get_speculate()` / `set_speculate(speculate: int)`。

**源码事实：** `server/text_generation_server/utils/tokens.py` 的 `create_n_gram_speculation(input_ids, next_ids, accepted_ids, speculate, verbose)` 注释写「Very trivial approach, find first match in the string. This is much less refined than actual n-gram but seems to work relatively OK in grounded mode and is by far much faster with much less worst case complexity as everything happens on device.」；用 `accepted_ids.cumsum(dim=-1) - 1` 取种子、`(input_ids == seeds.unsqueeze(-1)).max(dim=1).indices + 1` 找首个匹配、`torch.clamp(..., max=input_ids.shape[1] - 1)` 防越界、`gather` 取草稿。

**架构推论：** 「全在 GPU 上用张量算」是**「投机解码的收益完全取决于草稿生成的开销」**这条规律的直接体现。**Python 循环版 n-gram 的开销可能超过省下的访存时间**。**「优化必须发生在数据所在的地方」**。

**架构推论：** 「只找第一个匹配而不是完整 n-gram」是**「近似换速度」**的取舍。**完整的 n-gram 匹配（找出最长的历史匹配）命中率更高，但复杂度也高**。**注释诚实地写明了「这只是个平凡的实现，但在有上下文的场景下效果还行」**。

**架构推论：** 「`max(dim=1).indices` 在无匹配时静默返回错误结果」是**「批量张量运算的隐蔽失败模式」**。**在张量里，「全 False」不是异常，只是一个合法的布尔张量**。**这与主核的「并行扫描时某个分片无匹配却不能报错」是同一类**。

**架构推论：** 「一个模块级全局变量存投机长度」是**「进程级、初始化后不变的配置」的合适载体**。**它不需要任何抽象**。

**架构推论：** 「per-sequence 的语法约束」是**「异构批的上限」**——**每个请求可以用不同的 GBNF**。**这让「一个服务同时服务多种工具调用格式」成为可能**。

**而有一处 TGI 明显更受限：「只有 n-gram 投机，没有草稿模型」。** **真正的投机解码常用一个小模型当草稿**（**如 1B 模型给 70B 模型当草稿**），**TGI 只实现了 n-gram 这一种**。**这让它的加速场景受限**——**但也让它零成本、无需额外显存**。

对 agent 工程最直接的价值有五条。其一，**「解码是访存瓶颈不是算力瓶颈」**：agent 的推理优化要抓访存而非算力。其二，**「优化必须发生在数据所在的地方」**：agent 的匹配与统计要在张量/紧凑结构里做。其三，**「近似换速度是合法取舍，但要写清」**：agent 的近似实现要注明局限。其四，**「批量张量的隐蔽失败模式」**：agent 的批量匹配要显式处理「无匹配」。其五，**「per-request 的约束要能异构」**：agent 的每个请求该能用不同的输出格式约束。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/text_generation_server/utils/speculate.py` | `SPECULATE` | 进程级投机长度配置 |
| `server/text_generation_server/utils/speculate.py` | `get_speculate` / `set_speculate` | 存取投机长度 |
| `server/text_generation_server/utils/tokens.py` | `create_n_gram_speculation` | n-gram 草稿生成（全张量实现） |
| `server/text_generation_server/utils/tokens.py` | `create_n_gram_speculation` 的 `gather` | 取出匹配位置后的 K 个 token |
| `server/text_generation_server/utils/tokens.py` | `HeterogeneousNextTokenChooser.__init__` | per-sequence 的采样与语法参数列表 |

## 参考

- [TGI 源码仓库](https://github.com/huggingface/text-generation-inference)
- [TGI 源码：server/text_generation_server/utils/speculate.py](https://github.com/huggingface/text-generation-inference/blob/main/server/text_generation_server/utils/speculate.py)
- [投机解码论文（arXiv:2211.17192）](https://arxiv.org/abs/2211.17192)
- [Prompt Lookup Decoding（arXiv:2311.04902）](https://arxiv.org/abs/2311.04902)

## 与主核 / AI 的关系

TGI 的投机解码与主核（多模态数据库内核）在「**怎么把一次昂贵的操作摊薄**」这个问题上同构——**而投机解码给出的答案是数据库早就用过的答案：预计算 + 缓存**。

**「解码是访存瓶颈不是算力瓶颈」在主核里有精确对应：PostgreSQL 的索引扫描 vs 顺序扫描。** **「把 1000 行读出来」是访存密集的，**而**「用索引找到那 10 行」是算力密集但访存极少的**。**投机解码的思路完全一样**——**「不用每次都重新算，用更便宜的方式得到同样的结果」**。

**「草稿 + 批量验证」在主核里有非常有趣的对应：PostgreSQL 的物化视图（Materialized View）。** **MV 的思路是「先算一次存起来，后续直接查」**——**「用一个便宜的中间结果替代重复的昂贵计算」**。**投机解码的「草稿」就是「一个廉价的中间结果」**。

**更贴近的对照是「查询改写成缓存友好的形状」**：**PG 的 `Memoize` 节点缓存「参数值 → 结果」**，**而 n-gram 投机缓存的是「历史 token 序列 → 后续 token」**。

**「只找第一个匹配」在主核里有精确对应：PostgreSQL 的 `LIKE 'abc%'` 的前缀匹配。** **PG 的 B-tree 在 `text_pattern_ops` 排序规则下，把「前缀相同」的串排在一起**——**这样「找第一个匹配」就变成了「找连续区间的起点」**。**「只要第一个匹配」在有索引时是 O(log n)，没索引时是 O(n) 扫描**。

**这提示了一个主核可以借鉴的方向：** **如果 agent 的「历史 token → 后续 token」查询频繁，**「建一个前缀索引」比「每次扫」好得多**。

**「全在 GPU 上用张量算」在主核里有精确对应：PostgreSQL 的向量化执行（vectorized execution）。** **PG 的 `nodeIter` 机制一次处理一批元组（`TILE_SIZE`）**，**而不是一次一个**——**「批量处理是数据库与 GPU 的共同语言」**。

**「批量张量的隐蔽失败模式」在主核里有非常具体的对应：PostgreSQL 的并行扫描中某个分片无匹配。** **在并行 Hash Join 里，**某个 worker 分到 0 行是合法的**，**但如果代码假设「至少有一行」就会出错**。**「批量操作中『空结果』是合法状态，必须显式处理」**。

**「一个进程级全局变量存配置」在主核里有精确对应：PostgreSQL 的 `postmaster` 的启动参数。** **PG 的启动参数在 `postmaster` 启动时确定**，**运行期基本不变**（**要用 `ALTER SYSTEM` + 重载**）。**「进程级、初始化后不变的配置用全局是合理的」**。

**而有一处主核明显更成熟：「投机要保证结果等价」。** **投机解码有一个重要理论性质：接受后的输出分布与不用投机完全一致**——**这意味着加速不改变语义**。**主核的类比机制是「缓存不能改变查询结果」**——**PG 的 buffer pool 缓存页、索引缓存、plan cache 都必须保证「结果与不缓存时一致」**。

**TGI 的 n-gram 投机同样满足这个性质**——**猜错了只是被拒绝并重采样，不影响最终分布**。

**「只有 n-gram 一种投机方式」在主核里没有直接对应**——**但主核的「预计算」策略有多样**（**物化视图、索引、统计信息、缓存**），**每种适合不同的查询模式**。**「投机策略的多样性」是主核给 agent 的启示**——**agent 的记忆检索也可以有多种「预计算」加速手段**。

对 agent 工程最直接的价值有五条。其一，**「访存瓶颈优先于算力瓶颈」**：agent 的推理与检索优化要抓访存。其二，**「预计算 + 缓存替代重复计算」**：agent 的记忆检索该建前缀索引而不是每次扫。其三，**「优化必须发生在数据所在的地方」**：agent 的匹配与统计要在紧凑结构里做。其四，**「批量操作中『空结果』是合法状态」**：agent 的批量匹配要显式处理「无匹配」。其五，**「加速不能改变语义」**：agent 的缓存与投机必须保证结果等价。
