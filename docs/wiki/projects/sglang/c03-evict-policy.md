---
project: sglang
feature: evict-policy
title: 淘汰策略
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/mem_cache/evict_policy.py
    symbols: [EvictionStrategy, LRUStrategy, LFUStrategy]
  - path: python/sglang/srt/mem_cache/evict_policy.py
    symbols: [FIFOStrategy, MRUStrategy, FILOStrategy]
---

# 淘汰策略

## 一句话职责

在显存装不下的时候，决定**哪些缓存节点该被扔掉**——用一组可插拔的排序策略给每个节点算一个「优先级」，值越小越先被淘汰。

## 机制是什么

前缀缓存的本质是**用显存换算力**：缓存住一段前缀，下次的 prefill 就能跳过这段。但显存是有限的，所以迟早要扔东西。

**「扔什么」这个问题之所以不平凡，是因为缓存的价值有两个互相冲突的维度**：

- **时间维度**：多久没被用到（LRU 的思路）；
- **结构维度**：这个节点在缓存树里有多重要。

第二点是关键。**前缀缓存是一棵树，扔掉一个中间节点，意味着它的整棵子树都失去意义**——那些 token 还在显存里，但再也无法被命中，因为路径断了。所以「淘汰一个节点」实际上是「淘汰一整条分支」。

这带来一个反直觉的推论：**一个从未被命中过的新节点，可能比一个老节点更该被保留**。因为老节点可能是一棵大树的根，扔了它连带扔掉一大片；新节点可能只是一片孤立的叶子，扔了没损失。**「按访问时间排序」在树形结构上是错的排序。**

另一个推论是：**光看单个节点无法判断该扔什么，要看它所在的分支**。这就是 sglang 的淘汰策略都返回元组（而不是标量）的原因——**元组的第一项表达「结构性优先级」，第二项表达「时间优先级」**，元组比较天然实现了「先按结构分级，级内再按时间」。

**这就是本文页的核心机制：淘汰不是「比一个数」，而是「比一个结构化的序」。**

## 怎么实现的

抽象基类极简，只要求实现一个方法：

```python
class EvictionStrategy(ABC):
    @abstractmethod
    def get_priority(self, node: TreeNode) -> Union[float, Tuple]:
        pass
```

**`Union[float, Tuple]` 这个类型标注本身就是信息**——标量策略与元组策略并存，而下游的淘汰驱动必须能同时处理两者。**用「返回值的形状」来编码「排序的层级数」**，是一个省掉一整个配置体系的技巧：不需要 `EvictionConfig` 里写「用几级排序」，策略自己决定。

六种基础策略各自返回什么：

| 策略 | 返回 | 语义 |
|---|---|---|
| `LRUStrategy` | `node.last_access_time` | 最近最少使用 |
| `LFUStrategy` | `(node.hit_count, node.last_access_time)` | 命中次数优先，其次时间 |
| `FIFOStrategy` | `node.creation_time` | 先进先出 |
| `MRUStrategy` | `-node.last_access_time` | 最近最多使用（负号取反） |
| `FILOStrategy` | `-node.creation_time` | 后进先出（负号取反） |

**MRU 与 FILO 的实现方式很值得注意：它们不是「反过来遍历」，而是把时间戳取负。** 因为排序方向由驱动统一决定（小的先淘汰），取负就把「新的先淘汰」表达成了「数值小的先淘汰」。**这比在驱动里加 `reverse=True` 更好**——驱动不需要知道自己面对的是正向还是反向策略。

**LFU 返回元组 `(hit_count, last_access_time)`，这体现了「结构优先、时间次之」的排序。** 命中次数多的节点先保留（它所在分支更有价值），命中次数相同时再看时间。**注意这个顺序与直觉相反的常见 LFU 实现不同**——多数 LFU 是「命中少但最近用过就保留」，这里是把命中次数放在绝对优先级。

**`SLRUStrategy`（Segmented LRU）把 LRU 切成两段**：

```python
is_protected = 1 if node.hit_count >= self.protected_threshold else 0
return (is_protected, node.last_access_time)
```

**「试炼段（probationary）」与「保护区（protected）」**——命中次数不到阈值的节点先进试炼段，被优先淘汰；够了次数才进保护区。**这是操作系统里 TCP 缓存与数据库 buffer pool 都用过的老把戏**：新来的东西先在小池子里待着，证明自己有用才进大池子。**代价是新节点要多经历一次淘汰风险才能被保护起来。**

**`PriorityStrategy` 更直接**——注释写「lower priority values evicted first, then LRU within same priority」，返回 `(node.priority, node.last_access_time)`。这让「节点自身携带一个外部指定的优先级」成为可能：**业务层可以给某些节点打标（比如「这个会话更重要」），淘汰器尊重它**。

**`TLRUStrategy` 是本组里最有意思的一个**，它引用了论文（Zhang et al., arXiv:2510.15152）：

> A conversation with history length L whose next prompt is expected to add Q_hat tokens only has to keep L + Q_hat - threshold tokens cached to hold its next prefill under the TTFT budget; tokens past that budget cannot improve tail latency and are "TEL-safe", i.e. free to evict.

翻译成机制语言：**对话历史长度是 L，下一轮预期新增 Q_hat 个 token，为了让下一轮 prefill 满足 TTFT 预算，只需要缓存 L + Q_hat - threshold 个 token。多出来的部分对尾延迟没有任何帮助，是「TEL-safe」的，可以随便扔。**

实现上：

```python
budget = max(node._tlru_history_len + self.next_prompt_estimate - self.threshold, 0)
cached_without_this_node = node._tlru_cached_prefix_len - len(node.key)
tel_safe = cached_without_this_node >= budget
return (-1 if tel_safe else 0, node.last_access_time)
```

**返回 `-1` 表示「最优先淘汰」**——TEL-safe 的节点优先级是 -1（比任何正常节点都小），所以会被优先清掉。**论文说的两阶段被实现成「一个更小的数」**——不需要驱动知道 T-LRU 的存在。

**注释里有一处精妙的论证**：

> node._tlru_history_len is the branch's high-water depth, i.e. the paper's L, and deliberately does not shrink when the tail is trimmed. Deriving L from what is still resident instead would leave the shortened conversation over budget on the next pass too, and T-LRU would walk it down to nothing rather than stopping after (threshold - Q_hat) tokens.

**L 用「分支的历史最高水位」而不是「当前还剩多少」**。因为对话被裁剪后，历史长度 L 不会变短——**用户确实说过那么多话**，只是缓存里存不下了。如果用「当前驻留长度」当 L，裁剪后的对话下次仍然超预算，T-LRU 会一路把缓存削到零，而正确的行为是「停在还剩 threshold - Q_hat 个 token 的位置」。**这是一个「度量必须记历史事实、不能记当前状态」的典型例子**——和数据库里「统计信息记的是历史事实而非当前快照」同源。

**`StateCostStrategy` 引入了「重建成本」这个全新维度**，注释说明它受 FlashStates 论文启发：

> A checkpoint's priority is its stamp, the eviction watermark at its last use, plus the prefill it costs to rebuild from the nearest shallower checkpoint. Full KV is not ranked here: it stays in recency order, which is why get_priority matches LRUStrategy.

**它的 `get_priority` 返回 `node.last_access_time`（与 LRU 相同），但多了一个 `restore_cost(start, end)` 方法**：

```python
def restore_cost(self, start: int, end: int) -> float:
    """Seconds of full-model prefill over tokens [start, end)."""
    return self.d * (end - start) + self.e * (end**2 - start**2) / 2e5
```

**这个二次项很有意思**：重建成本对 token 数是超线性的（`d` 线性项 + `e` 二次项），因为重建一段长前缀的 prefill 成本随长度增长得比线性更快。**代价越高，越不该扔。**

**构造函数对参数做了校验**：

```python
if not (math.isfinite(d) and math.isfinite(e)) or min(d, e) < 0 or d == e == 0:
    raise ValueError("--radix-eviction-policy state_cost requires finite, non-negative "
                     f"'d' and 'e' with at least one positive, got d={d}, e={e}.")
```

**明确拒绝「两个都为零」**——那会让所有节点的重建成本都是 0，排序完全退化成 LRU 而用户以为启用了成本感知。**这是「静默退化比报错更危险」的典型**。

**参数默认值来自论文**（GLM-5.3-Flash 的 prefill 时间拟合），注释还说明「只有 d/e 的比值影响顺序，其他模型可能需要自己的值」——**这意味着这两个数是可迁移的，因为它们编码的是「prefill 成本随长度的形状」而非某个模型的绝对速度**。

## 关键取舍

**源码事实：** 抽象基类 `EvictionStrategy` 只要求实现 `get_priority(node) -> Union[float, Tuple]`；返回值的形状（标量 / 元组）编码了排序的层级数。

**源码事实：** `MRUStrategy` / `FILOStrategy` 通过给时间戳取负实现反向排序，而不是让驱动知道排序方向。

**源码事实：** `LFUStrategy` 返回 `(hit_count, last_access_time)`，**命中次数在时间之前**——结构优先级高于时间优先级。

**源码事实：** `SLRUStrategy` 用 `hit_count >= protected_threshold` 把节点分入试炼段与保护区，返回 `(is_protected, last_access_time)`，**保护区整体优先于试炼段**。

**源码事实：** `PriorityStrategy` 返回 `(node.priority, node.last_access_time)`，注释写「lower priority values evicted first, then LRU within same priority」。

**源码事实：** `TLRUStrategy` 引用论文 arXiv:2510.15152，预算为 `max(_tlru_history_len + next_prompt_estimate - threshold, 0)`；TEL-safe 节点返回优先级 `-1`。

**源码事实：** `TLRUStrategy` 的 `L` 取自 `node._tlru_history_len`（分支历史最高水位），**裁剪尾部时故意不缩小**；注释论证了用「当前驻留长度」会导致 T-LRU 把缓存削到零。

**源码事实：** `StateCostStrategy` 的 `get_priority` 与 LRU 相同（注释说明「Full KV is not ranked here: it stays in recency order」），但额外提供 `restore_cost(start, end)`，公式为 `d*(end-start) + e*(end²-start²)/2e5`。

**源码事实：** `StateCostStrategy` 构造时校验 `d`、`e` 有限、非负且至少一个为正，否则抛 `ValueError`；默认值来自 FlashStates 论文的 GLM-5.3-Flash prefill 时间拟合，注释说明只有 d/e 比值影响顺序。

**架构推论：** 「返回元组表达多级排序」是一个**用数据结构替代配置**的优雅做法。如果淘汰器有 `EvictionConfig.mode` 字段和 `if mode == ...` 分支，那么新增一种三级排序策略就要改配置结构、改驱动、加分支；现在新增策略只是多一个类，**驱动的代码完全不变**。**代价是「排序有几级」这件事在类型层面不可见**，读代码的人必须逐个策略去看。

**架构推论：** 淘汰策略只对 `TreeNode` 操作，说明**淘汰的粒度是树节点**（也就是一整条分支），而不是单个 token 或单个块。这与 vllm 的块级淘汰形成对比：**vllm 扔的是「块」，sglang 扔的是「分支」**。分支粒度更粗、更符合「前缀要么整段可用要么整段不可用」的语义，但也更浪费——一条分支里的冷 token 会跟着热 token 一起被保留或一起被扔。

**架构推论：** T-LRU 的「L 用历史最高水位」体现了一个通用原则：**用于容量决策的度量必须是历史事实，不能是当前状态**。当前状态会被自己的决策改变（削掉了，L 变小，再削，又变小），形成正反馈；而历史事实不受决策影响。**这与数据库里「统计信息不能因为自己的操作而失真」是同一条原则。**

**架构推论：** `StateCostStrategy` 把「重建成本」引入排序，意味着**缓存的价值 = 命中率 × 节省的计算 − 占用的显存 − 重建成本**，而不仅是命中率。**但它的实现是「半」的**：`get_priority` 仍是 LRU，成本只体现在额外的 `restore_cost` 方法上，由驱动另行组合。**这是渐进式引入新维度而非一次性重构的典型做法**——代价是排序与成本分居两处，读者需要同时看两个方法才能理解完整语义。

对 agent 工程最直接的价值有五条。其一，**多 Agent 会话的前缀缓存淘汰策略直接决定成本**——系统提示词相同、工具定义相同，缓存命中与否差别巨大。其二，**「结构优先级高于时间优先级」对 agent 特别重要**：agent 的会话树（子 Agent 分支）里，根节点的提示词缓存价值远高于某个叶子。其三，**T-LRU 的「按下一轮预期用量留缓存」可以直接搬**——agent 知道下一轮大概会带多少上下文。其四，**「L 用历史事实不用当前状态」**对 agent 的上下文裁剪同样成立。其五，**「重建成本」维度**提醒我们：agent 的上下文重建成本很高（要重放工具调用），所以不该轻易丢弃。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/mem_cache/evict_policy.py` | `EvictionStrategy` | 淘汰策略抽象基类 |
| `python/sglang/srt/mem_cache/evict_policy.py` | `LRUStrategy` | 最近最少使用 |
| `python/sglang/srt/mem_cache/evict_policy.py` | `LFUStrategy` | 命中次数优先的排序 |
| `python/sglang/srt/mem_cache/evict_policy.py` | `FIFOStrategy` | 先进先出 |
| `python/sglang/srt/mem_cache/evict_policy.py` | `MRUStrategy` | 最近最多使用（取负实现） |
| `python/sglang/srt/mem_cache/evict_policy.py` | `FILOStrategy` | 后进先出（取负实现） |
| `python/sglang/srt/mem_cache/evict_policy.py` | `SLRUStrategy` | 分段 LRU（试炼段 / 保护区） |
| `python/sglang/srt/mem_cache/evict_policy.py` | `PriorityStrategy` | 外部指定优先级 |
| `python/sglang/srt/mem_cache/evict_policy.py` | `TLRUStrategy` | 尾延迟优化 LRU（论文 arXiv:2510.15152） |
| `python/sglang/srt/mem_cache/evict_policy.py` | `StateCostStrategy` | 按重建成本排序（FlashStates 启发） |
| `python/sglang/srt/mem_cache/evict_policy.py` | `restore_cost` | 重建一段前缀的 prefill 秒数 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/mem_cache/evict_policy.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/mem_cache/evict_policy.py)
- [Tail-Optimized LRU（Zhang et al., arXiv:2510.15152）](https://arxiv.org/abs/2510.15152)
- [FlashStates：状态检查点的成本感知回收](https://flashstates.ai)

## 与主核 / AI 的关系

sglang 的淘汰策略与主核（多模态数据库内核）的 buffer pool 淘汰在问题形式上完全同构：**有限的缓存空间装不下所有可缓存的东西，要决定扔谁**。但两者的答案差得很远，而这个差别恰好说明了「缓存的价值到底是什么」。

**淘汰的粒度不同。** 主核的 buffer pool 淘汰的是**页**——一个页独立有用，扔了它只影响持有它的那个事务（脏页还得先写回）。sglang 的淘汰策略作用在 `TreeNode` 上，**扔一个节点意味着整条分支失效**。所以 sglang 的排序必须把「节点在树里的位置」考虑进去（LFU 把命中次数放在时间之前、SLRU 分保护区、T-LRU 算分支预算），而主核的 LRU 只需要「这一页最近用过吗」。

**缓存的价值维度不同。** 主核的页缓存价值是**确定的**——命中就省一次磁盘 IO，代价是固定的页大小。sglang 的前缀缓存价值是**分层的**：命中一段长前缀省掉的是一大段 prefill，命中一段短前缀省不了多少。**所以 sglang 必须考虑「重建成本」**（`StateCostStrategy.restore_cost` 的二次项），而主核不需要——**读一页和读十页的 IO 成本是线性的，重建 10 token 和 100 token 的 prefill 成本不是**。

**「未来需求」是否可知不同。** 主核的 buffer pool 无法预知未来，「按访问时间淘汰」是能做的最好的事。sglang **能预知**：T-LRU 知道「下一轮预期新增 Q_hat 个 token」，因此可以精确算出「为了满足 TTFT 预算，必须留住多少」。**这是「可预测未来」带来的算法空间**——主核若想效仿，需要业务层显式告知「这个会话下一轮会用多少上下文」。

**「度量用历史事实不用当前状态」这条原则两边都该守。** 主核的统计信息（行数、distinct 值数）必须记历史而不能因为自己的操作失真，否则优化器会基于错误的基数选错索引。sglang 的 T-LRU 用「分支历史最高水位」当 L，理由完全一样：**当前状态会被自己的决策改变，只有历史事实是稳定输入**。

**失败代价不同，所以取舍方向相反。** 主核的缓存丢失 → 下次读盘，代价是延迟；sglang 的缓存丢失 → 下次重算 prefill，代价可能是**秒级 TTFT**。**代价越高，越应该「宁可多留一点」**——这正是 T-LRU「threshold」参数存在的意义：它是一个「我愿意为保 TTFT 牺牲多少显存」的旋钮。

对 agent 工程最直接的价值有五条。其一，**Agent 的系统提示词 + 工具定义是巨大的公共前缀**，前缀缓存的淘汰策略直接决定每次会话的 prefill 成本——这是 agent 成本结构里最大的单项。其二，**「结构优先级高于时间优先级」对 Agent 树状会话尤其重要**：根 Agent 的提示词缓存价值远高于某个子分支的叶子。其三，**T-LRU 的「按下一轮预期用量留缓存」可以直接搬**——agent 明确知道下一轮会带多少上下文。其四，**「L 用历史事实不用当前状态」**对 agent 的上下文裁剪同样成立。其五，**「重建成本」维度**提醒我们：agent 的上下文重建成本很高（要重放工具调用、可能带副作用），**所以不该轻易丢弃缓存**——这与「缓存可随意清」的直觉相反。
