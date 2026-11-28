---
project: sglang
feature: radix-cache
title: 基数树前缀缓存
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/mem_cache/radix_cache.py
    symbols: [RadixCache, TreeNode, RadixKey]
---

# 基数树前缀缓存

## 一句话职责

把「已经算过的 token 前缀」组织成一棵基数树，让后来的请求能沿树往下走，**把公共前缀的 KV cache 直接复用**，而不必重算 prefill。

## 机制是什么

**前缀复用的理想模型是「任意两个请求的公共前缀都能共享」。** 但直接按「前缀字符串」存 KV 会立刻爆掉：1000 个请求各自的前缀长度不同，会产生 1000 份几乎完全相同的 KV。

**基数树（radix tree）解决的就是「避免前缀重复存储」**：它把 token 序列压成一条路径，**一条路径上的所有节点共享它之前的那段前缀**。于是：

- 两个请求的前缀相同 → 它们走同一条路径 → **同一个节点上的 KV**；
- 两个请求前缀不同但在某个位置分叉 → 从分叉点起各走各的。

**「压缩路径」是基数树与普通树的唯一区别，也是它的全部价值所在。** 普通树每个节点一个 token，那么 1000 个请求共享 100 token 的前缀就要存 100 个节点；基数树把「一整串连续且无分叉的 token」压成一个节点，**那 100 token 就是一个节点**。

**这带来一个关键后果：树的深度不是 token 数，而是「分叉次数」。** 典型情况下深度在几十量级而不是几千——查找代价因此可控。

**但基数树带来了一个 vllm 没有的难题：淘汰的粒度是「分支」而不是「块」。** vllm 的前缀缓存是「内容哈希 → 块的映射表」，可以精确扔掉任意一块；基数树里，扔掉一个中间节点意味着**它的整棵子树都失去意义**——那些 token 还在显存里，但路径断了，再也无法被命中。所以**「扔哪」不再是一个局部决策，而是一个结构决策**（详见 [c03 淘汰策略](c03-evict-policy.md)）。

**第二个难题是「部分命中」。** 进来的请求可能只与缓存里的某条路径前 k 个 token 相同、后面就分叉了。这时要「**劈开**」那个节点：把它拆成「公共部分」与「剩余部分」两个节点，公共部分保留缓存、剩余部分退化成新的空节点。

## 怎么实现的

`TreeNode` 是树的基本单位：

```python
class TreeNode:
    counter = 0

    def __init__(self, id: Optional[int] = None, priority: int = 0):
        self.children = defaultdict(TreeNode)
        self.parent: TreeNode = None
        self.key: RadixKey = None
        self.value: Optional[torch.Tensor] = None
        self.lock_ref = 0
        self.last_access_time = time.monotonic()
        self.creation_time = time.monotonic()
        self.hit_count = 0
        self.hash_value: Optional[List[str]] = None
        self.event_hash_value: Optional[List[str]] = None
        self.priority = priority
        self.id = TreeNode.counter if id is None else id
        TreeNode.counter += 1
```

**`children` 是 `defaultdict(TreeNode)`——取不存在的子节点时会自动创建一个。** 这是一个刻意的简化：**「新建子节点」和「取子节点」用同一段代码**，插入路径时不必反复判断「存在吗」。代价是**任何一次对不存在子节点的访问都会悄悄产生节点**，所以代码里必须小心不要把「查询」写成 `node.children[key]`——那会污染树。

**`value` 存的是 KV tensor，`None` 表示「这个节点没有缓存值」。** `evicted` 属性就是 `self.value is None`：

```python
@property
def evicted(self):
    return self.value is None
```

**「节点存在」与「节点有缓存」是两个不同的状态。** 被淘汰的节点不会被删除，而是保留在树上、只是 `value` 置空。**保留空节点是为了维持树形结构**——如果直接删掉，父节点的 children 字典要重建，兄弟节点也要重新挂接。**用「空壳节点」代替删除是缓存树的标准手法**。

**`lock_ref` 是引用计数，与 `value` 的存在性正交。** 一个节点可以「有 KV 但正在被别的请求使用中」（`lock_ref > 0`，不能淘汰），也可以「无 KV 且无人使用」（可淘汰）。**这两条正交轴让「谁在用」与「有没有值」互不干扰**——这是缓存池的标准双轴设计。

**`hash_value` 与 `event_hash_value` 是两套哈希，前者存「每个 page 的哈希」，后者注释写「Namespace-aware hashes used only for external KV events」。** 也就是说：**内部用一套哈希做树匹配，外部事件（KV 传输/观测）用另一套带命名空间的哈希**。分开的理由是**外部事件的哈希需要跨系统唯一**（多个 sglang 实例的哈希不能撞），而内部哈希只需要在本实例内唯一。

**`last_access_time` 与 `creation_time` 用 `time.monotonic()`** 而不是墙钟——**单调钟不受 NTP 校时影响**，用它做 LRU 排序不会因为系统时间跳变而错乱。`hit_count` 供 LFU / SLRU 策略使用；`priority` 供 `PriorityStrategy` 使用（业务层可以给节点打标）。

**`__lt__` 只比较 `last_access_time`**——这让节点可以直接放进 `heapq` 做优先队列，**淘汰器不需要知道排序方向**（这一点与 [c03](c03-evict-policy.md) 里 MRU 靠取负实现是配套的：策略负责把方向编码进数值，节点只提供「谁更老」）。

`RadixKey` 是路径上的一段 token 序列，它是自己的一等类型而非裸 list：

- `_raw_len()` 与 `raw_token_ids` 保留原始序列；
- `__len__` / `__iter__` / `__getitem__` 让它表现得像序列；
- **`page_aligned(page_size)` 返回按页对齐后的 key**——因为 KV cache 是按页（page）组织的，**只有页边界上的前缀才能直接复用**，这是与物理内存布局的耦合；
- **`maybe_to_bigram_view(...)` 支持 bigram（二元组）视图**——某些模型（尤其中文与代码模型）在 attention 上按 bigram 而非 unigram 计算，于是缓存的复用单位也要跟着变；
- **`_check_compatible(other)` 在比较前检查两个 key 是否兼容**——**不同模型、不同 tokenizer、不同 attention 变体的缓存不能混用**；
- **`match(other, page_size)` 返回公共前缀长度**，`match_at(other, offset, page_size)` 则从指定偏移开始比。**返回「匹配长度」而不是布尔值，是前缀缓存接口的本质**——部分命中要靠这个长度去劈开节点；
- **`child_key(page_size)` / `child_key_at(offset, page_size)` 生成子节点的 key**——**这就是「劈开」的算子**：从父节点 key 的第 offset 位起切出一段作为新子节点。

`RadixCache` 持有三样东西：`req_to_token_pool`（请求到 token 槽位的映射）、`token_to_kv_pool_allocator`（物理 KV 池）、以及 `eviction_policy`（策略名，`params.eviction_policy.lower()`——**强制小写，说明命令行传参大小写不敏感**）。

**`disable` 是一个「关掉的树」**，注释写得很清楚：

> A disabled tree holds nothing, so it reports no KV events and never evicts; its eviction policy config is not built or validated.

**「关掉」的树仍然存在、仍然能被调用，只是不存任何东西、也不上报事件、不做淘汰、连淘汰策略的配置都不校验。** 这是一个刻意的设计：**关闭功能不应该让启动失败**。如果关了缓存还要求淘汰策略参数合法，那用户关掉一个不用的功能反而会启动失败。

## 关键取舍

**源码事实：** `TreeNode.children` 是 `defaultdict(TreeNode)`，取不存在的子键会自动建节点。

**源码事实：** `TreeNode.value` 为 `None` 表示已被淘汰；`evicted` 属性即 `value is None`——**被淘汰的节点保留在树上而不是删除**。

**源码事实：** `TreeNode.lock_ref`（引用计数）与 `value`（有无缓存）正交；`last_access_time` / `creation_time` 用 `time.monotonic()`。

**源码事实：** `TreeNode` 同时维护 `hash_value` 与 `event_hash_value`，后者注释写「Namespace-aware hashes used only for external KV events」。

**源码事实：** `TreeNode.__lt__` 只比较 `last_access_time`，使节点可直接进 `heapq`。

**源码事实：** `RadixKey` 提供 `page_aligned(page_size)`、`maybe_to_bigram_view(...)`、`_check_compatible(other)`、`match(other, page_size)`、`match_at(other, offset, page_size)`、`child_key(page_size)`、`child_key_at(offset, page_size)`。

**源码事实：** `RadixCache` 的 `eviction_policy` 取 `params.eviction_policy.lower()`。

**源码事实：** 禁用时（`params.disable`）不构建也不校验淘汰策略配置，注释写「A disabled tree holds nothing, so it reports no KV events and never evicts; its eviction policy config is not built or validated.」。

**架构推论：** 基数树 vs 哈希表是 sglang 与 vllm 在前缀缓存上的根本分歧。哈希表的粒度是「块」，可以精确丢弃任意块；基数树的粒度是「分支」，丢弃中间节点会连带失效整棵子树。**基数树换来的是「查找天然按最长公共前缀走」与「存储无冗余」，代价是「淘汰必须是结构性的」**——这直接催生了 [c03](c03-evict-policy.md) 里那套多级排序策略。

**架构推论：** `defaultdict` 的取舍是「用『查询会污染树』的风险换『插入代码少一半』」。**在缓存树这种「读多写少、且写路径明确」的场合这是划算的**，但前提是所有「只读查询」都写成 `node.children.get(key)` 而不是 `node.children[key]`。**这是一条容易在后续维护中被破坏的约定**。

**架构推论：** 「空壳节点代替删除」用一点显存（节点的元数据）换掉了删除的复杂度与线程安全风险。**在有并发读写的缓存池里，「不删除」比「删除安全」容易保证得多**。

**架构推论：** `page_aligned` 把「KV cache 按页组织」这件物理事实暴露到了逻辑层——**只有页边界上的前缀才能复用**。这意味着**页大小直接决定了前缀复用的粒度**：页太大则短前缀无法复用，页太小则每页的管理开销膨胀。**这是一个由硬件布局决定的算法参数**，与 vllm 的块大小问题同源。

**架构推论：** `maybe_to_bigram_view` 说明**缓存的复用单位必须跟着 attention 的计算单位走**。中文与代码模型的 bigram attention 会让「同一个 token 序列的不同切分」产生不同的 KV，**此时按 unigram 切前缀就会算错**。

**架构推论：** 「禁用时不校验配置」把「功能开关」与「配置合法性」解耦。**很多系统在启动时无条件校验所有配置，于是「关掉不用的高级功能」也会阻止启动**——这在生产环境是真实的可用性损失。

对 agent 工程最直接的价值有五条。其一，**Agent 的系统提示词 + 工具定义 + 历史消息构成一条极长的公共前缀**，前缀缓存能让第二个会话省掉几乎全部 prefill——**这是 agent 成本结构里最大的单项优化**。其二，**「公共前缀」在多 Agent 系统里是层状的**：编排层的提示词被所有子 Agent 共享，基数树的天然结构正好对应这种层次。其三，**「只复用页边界上的前缀」提醒我们**：agent 的上下文拼接粒度要与缓存页对齐，否则省不下来。其四，**「淘汰是结构性的」**：agent 的会话树里，根节点缓存价值远高于叶子，**不能按 LRU 简单扔**。其五，**「禁用时不校验配置」**是 agent 配置系统的可借鉴之处——关掉的可选能力不该阻止启动。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/mem_cache/radix_cache.py` | `RadixCache` | 基数树前缀缓存主体 |
| `python/sglang/srt/mem_cache/radix_cache.py` | `TreeNode` | 压缩路径节点 |
| `python/sglang/srt/mem_cache/radix_cache.py` | `RadixKey` | 路径上的 token 序列 |
| `python/sglang/srt/mem_cache/radix_cache.py` | `TreeNode.lock_ref` | 引用计数（与有无缓存正交） |
| `python/sglang/srt/mem_cache/radix_cache.py` | `TreeNode.hash_value` | 内部匹配用哈希 |
| `python/sglang/srt/mem_cache/radix_cache.py` | `TreeNode.event_hash_value` | 外部 KV 事件用命名空间哈希 |
| `python/sglang/srt/mem_cache/radix_cache.py` | `TreeNode.evicted` | `value is None` 即已淘汰 |
| `python/sglang/srt/mem_cache/radix_cache.py` | `RadixKey.match` | 返回公共前缀长度 |
| `python/sglang/srt/mem_cache/radix_cache.py` | `RadixKey.page_aligned` | 按页对齐的 key |
| `python/sglang/srt/mem_cache/radix_cache.py` | `RadixKey.child_key_at` | 劈开节点的算子 |
| `python/sglang/srt/mem_cache/radix_cache.py` | `RadixCache.match_prefix` | 前缀匹配 |
| `python/sglang/srt/mem_cache/radix_cache.py` | `RadixCache.insert` | 插入并可能劈开节点 |
| `python/sglang/srt/mem_cache/radix_cache.py` | `RadixCache.touch_prefix` | 更新访问时间与命中计数 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/mem_cache/radix_cache.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/mem_cache/radix_cache.py)
- [sglang 文档：RadixAttention 与前缀缓存](https://docs.sglang.ai/advanced_features/radix_attention.html)
- [论文：SGLang / RadixAttention（SOSP'24）](https://arxiv.org/abs/2312.07104)

## 与主核 / AI 的关系

sglang 的基数树前缀缓存与主核（多模态数据库内核）的 buffer pool 在「有限的缓存空间装不下所有可缓存的东西」这个问题上同构，但两者的组织方式差得非常远，而这个差别直接决定了各自适合什么负载。

**缓存的组织单位不同。** 主核的 buffer pool 是一个**扁平的页数组 + 一张「页号 → 帧」的映射表**，页之间没有结构关系；sglang 的前缀缓存是**一棵有结构的树**，页之间有「前缀包含」关系。**这决定了它们能回答的查询不同**：主核只能回答「这一页在不在缓存里」，sglang 能回答「你这条序列的前 k 个 token 命中了哪一段」——**后者是前缀式查询，前者不是**。

**冗余的处理不同。** 数据库里两个事务读同一张表，会各自占用各自的 buffer 页（除非恰好读到同一页号）。**前缀缓存里两个请求的公共前缀只存一份**。**这就是「内容寻址」相对「位置寻址」的收益**——但代价是**寻址方式从 O(1) 的哈希查表变成了 O(深度) 的树遍历**，且**回收从「逐页独立」变成了「整条分支一起」**。

**淘汰的难度不同。** 主核的 LRU 逐页独立决策，谁冷扔谁；sglang 的淘汰必须考虑树形结构（扔中间节点会连带失效子树），所以才需要 [c03](c03-evict-policy.md) 里那套把「结构优先级」放在「时间优先级」前面的多级排序。**当缓存从「平铺的资源」变成「有结构的状态」时，回收策略的复杂度会跳一个量级**。

**「部分命中」对应数据库里的什么？** 数据库没有这个概念——要么整页命中要么整页不命中。sglang 的部分命中需要「劈开节点」，因为**前缀的公共部分是连续的一段，不是一个可独立寻址的实体**。**这正是「结构化缓存」比「平铺缓存」多出来的操作**。

**页对齐是两边共有的硬件耦合。** 主核的页大小由存储介质与文件系统决定，sglang 的页大小由 KV cache 的物理布局决定。**两边都有一个「只能按对齐边界复用」的限制**——主核里表现为「不能读半个页」，sglang 里表现为「`RadixKey.page_aligned` 把前缀裁到页边界」。**存储布局决定复用粒度**这条规律在两个领域完全一致。

**失败代价的方向相反。** 数据库缓存丢失 → 读盘，延迟增加但可恢复；sglang 缓存丢失 → 重算 prefill，**TTFT 可能从 200ms 变成 10s**。**代价越高，越值得为缓存留出空间**——这解释了为什么 sglang 的前缀缓存策略要精细到「T-LRU 按下一轮预期用量留缓存」的程度，而主核的 LRU 相对粗糙。

对 agent 工程最直接的价值有五条。其一，**Agent 的系统提示词 + 工具定义 + 历史消息构成一条极长的公共前缀**，前缀缓存能让后续会话省掉几乎全部 prefill——**这是 agent 成本结构里最大的单项优化**。其二，**「内容寻址而非位置寻址」**：agent 的同一套工具定义在所有会话里相同，按内容共享比按 ID 共享更彻底。其三，**「公共前缀在多 Agent 系统里是层状的」**：编排层提示词被所有子 Agent 共享，**基数树的天然结构正好对应这种层次**。其四，**「淘汰是结构性的」**：agent 的会话树里根节点缓存价值远高于叶子，**不能按 LRU 简单扔**。其五，**「页对齐约束」**：agent 拼接上下文的粒度要与缓存页对齐，否则省不下来——**这是常被忽略的隐性前提**。
