---
project: sglang
feature: memory-pool
title: KV 内存池与分配
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/mem_cache/memory_pool.py
    symbols: [ReqToTokenPool, KVCache, MambaPool]
  - path: python/sglang/srt/mem_cache/memory_pool.py
    symbols: [HybridReqToTokenPool, KVWriteLoc, KvBufferDesc]
---

# KV 内存池与分配

## 一句话职责

真正持有 KV cache 显存的那一层：把显存切成可分配的槽位、维护「请求 → 槽位」的映射、把 KV 写进与读出物理缓冲区。

## 机制是什么

前缀缓存（[c01](c01-radix-cache.md)、[c02](c02-base-prefix-cache.md)）讲的是**逻辑结构**——「哪些 token 前缀可以复用」。但真正的问题在物理层：

- **KV cache 是一块巨大的连续显存**，不能按需增长（增长要重新分配、要拷贝）；
- **每个请求的 KV 长度是变的**（生成多少 token 就占多少）；
- **多个请求的 KV 要交错放在同一块显存里**（否则 GPU 的访存效率会崩）。

**「定长切分」是唯一可行的解法。** 把显存切成固定大小的「页」（page），每个请求占若干页。**这与操作系统的虚拟内存页、数据库的 buffer pool 页是同一个思路**——**把变长的逻辑对象映射到定长的物理槽位**。

但「定长」立刻带来两个新问题：

**问题一：碎片。** 一个请求要 3.7 页，怎么办？**要么给 4 页（浪费 7%），要么用「末页不满」的写法（页内有效长度单独记）。** sglang 选了后者——这正是 `page_size` 与 `logical_page_size` 两个字段存在的原因。

**问题二：请求到槽位的映射。** 一个请求的 token 是连续生成的，但它的 KV 页可能是分散的（因为中间有别的请求插进来）。**所以需要一张表：「请求 x 的第 k 个 token 的 KV 在哪个槽位」。** 这就是 `ReqToTokenPool`。

**这第三张表是理解 sglang 内存模型的关键**：`ReqToTokenPool` 存的是 **token → 槽位编号**的映射，而真正的 KV 数据存在 `KVCache` 的连续 buffer 里。**两者分离**：映射表是小的 int32 数组（可以放 CPU、可以放 GPU、可以很小），KV 数据是大块连续 buffer（必须在 GPU 上）。

## 怎么实现的

**`ReqToTokenPool` 的构造里有一个很讲究的细节**：

```python
self.size = size
# +1 padding row at index 0: cuda-graph padded batches default
# req_pool_indices to 0, so dummy reads/writes land here harmlessly.
self._alloc_size = size + 1
self.device = device
with memory_saver_adapter.region(GPU_MEMORY_TYPE_KV_CACHE):
    self.req_to_token = torch.zeros(
        (self._alloc_size, row_width), dtype=torch.int32, device=device
    )
self.free_slots = list(range(1, self._alloc_size))
self.req_generation = torch.zeros(self._alloc_size, dtype=torch.int64)
```

**第 0 行是专门留出来的「padding row」。** 注释解释得很清楚：**CUDA graph 捕获的批会把 `req_pool_indices` 默认填成 0**，于是「哑读哑写」（dummy read/write）全部落在这一行上——**而不是落在某个真实的请求头上**。

**这个细节值得展开**：CUDA graph 捕获的是**固定形状**的 kernel 序列，所以批的大小是固定的。实际运行时批可能更小，**多出来的槽位必须指向无害的位置**。**如果指向 0 就是真实的第一个请求，那这个请求的 KV 会被 dummy 写覆盖**——一个极隐蔽的、会随机出现的数据损坏 bug。**「专门留一行给 dummy」是 GPU 编程里非常典型的防御手法。**

**`free_slots` 从 1 开始**（`list(range(1, self._alloc_size))`），因为 0 行被 padding 占了。**这个「0 号是保留行」的约定贯穿整个分配逻辑**——`alloc` 分配的永远是 ≥ 1 的行号。

**`req_generation` 是每行的「世代计数」**（int64）。**它是用来检测「槽位被复用后旧数据是否还有效」的**。一个请求结束后，它的行被释放；下一个请求拿到同一行时，generation 加一。**如果某个地方还持有着旧行的引用，它能通过对比 generation 发现「这一行已经被别人接管了」**。这比「比较请求 ID」更可靠——**因为请求 ID 可能被复用**。

**`row_width` 是一个 property 而不是字段**，注释解释了原因：

> The KV positions a row holds; the builders size it to the model context plus room for over-allocation and drafts. A speculative step can read past the model context, so attention tables indexed by KV position are sized to this width.

**行宽 = 模型上下文长度 + 超分空间 + draft 空间。** 关键在最后一句：**投机解码的一步可能读到超出模型上下文的位置**，所以按 KV 位置索引的注意力表必须按这个更宽的尺寸分配。**「宽度由最宽的用途决定」是一个容易被忽略的耦合**——投机解码的需求会传导到注意力表的显存布局。

**`MambaPool` 与 `State` 是给有状态模型（SSM）准备的。** Mamba 这类模型的「历史」不是 KV cache 那样的一串 token KV，而是**一个固定大小的状态向量**。所以它的池不是「页」而是「槽位」，每个槽位存一份状态。`State` 是基础类，`SpeculativeState(State)` 是投机场景的变体。

**`HybridReqToTokenPool(ReqToTokenPool)` 处理「同时有 KV 又有状态」的混合模型。** 注释里 `holds_state_slots` 字段写「Whether a row names its request's state slot (the hybrid tables)」——**混合表里，一行同时指向 KV 位置与状态槽位**。

**`KVCache` 是抽象基类**，下面的具体实现有一大堆，且**按模型结构与精度分化**：

| 实现 | 特点 |
|---|---|
| `MHATokenToKVPool` | 标准多头注意力（2289 行的巨型实现） |
| `MHATokenToKVPoolFP4` | FP4 量化 |
| `MHATokenToKVPoolMXFP8` | MXFP8 量化 |
| `PageMajorMHATokenToKVPool` | 页主序布局 |
| `NoOpMHATokenToKVPool` | 空实现（不需要 KV 时） |
| `MLATokenToKVPool` | DeepSeek 式 MLA |
| `MLATokenToKVPoolFP4` | MLA 的 FP4 版 |
| `DSATokenToKVPool` | DeepSeek Sparse Attention |
| `MHATokenToKOnlyPool` | 只要 K（不需要 V 的场景） |
| `MiniMaxSparseKVPool` | 稀疏注意力 |
| `HybridLinearKVPool` | 线性注意力混合 |

**「K only」这个实现很有信息量**：有些场景（比如不需要 attention 输出、只需要被别的注意力读）**只存 K 不存 V**，省一半显存。**这是「按需分配缓存内容」的典型例子**——缓存的粒度不一定是「一个请求的全部 KV」。

**`KVWriteLoc` 与 `KvBufferDesc` 是「写入位置」的描述结构**。**KV 写入不是「给一个请求一个连续区域」，而是「给一批 (层, 位置) 的组合」**——因为不同层的 KV 在不同 buffer、不同层可能有不同的页大小、MLA 的布局又不一样。**「一次写入涉及哪些 (层, 页内位置)」必须显式表达**，这就是 `KVWriteLoc` 的存在理由。

**`TorchMemorySaverAdapter` 与 `memory_saver_adapter.region(GPU_MEMORY_TYPE_KV_CACHE)` 是一个很有意思的机制。** **它让 CUDA 缓存分配可以在运行时被「暂停」**——推理服务在显存紧张时，可以把暂时不用的 CUDA 缓存释放掉，之后再恢复。**「显存不够时回收 CUDA 的分配器缓存」在推理服务里是真实需求**（多模型共卡、模型热切换）。

## 关键取舍

**源码事实：** `ReqToTokenPool` 分配 `size + 1` 行，**第 0 行是 padding row**，注释写「cuda-graph padded batches default req_pool_indices to 0, so dummy reads/writes land here harmlessly」；`free_slots` 从 1 开始。

**源码事实：** `req_generation` 是 int64 的每行世代计数；`row_width` 是 property 而非字段，注释说明它按「模型上下文 + 超分 + draft」定尺寸，因为投机步骤可能读到超出模型上下文的位置。

**源码事实：** `KVCache` 是抽象基类，具体实现按结构与精度分化：`MHATokenToKVPool` / `MHATokenToKVPoolFP4` / `MHATokenToKVPoolMXFP8` / `PageMajorMHATokenToKVPool` / `NoOpMHATokenToKVPool` / `MLATokenToKVPool` / `MLATokenToKVPoolFP4` / `DSATokenToKVPool` / `MHATokenToKOnlyPool` / `MiniMaxSparseKVPool` / `HybridLinearKVPool`。

**源码事实：** `MambaPool` / `State` / `SpeculativeState(State)` 面向有状态模型；`HybridReqToTokenPool(ReqToTokenPool)` 面向混合模型，字段 `holds_state_slots` 注释写「Whether a row names its request's state slot」。

**源码事实：** `KVWriteLoc` 与 `KvBufferDesc` 描述写入位置与 buffer 布局。

**源码事实：** 分配发生在 `memory_saver_adapter.region(GPU_MEMORY_TYPE_KV_CACHE)` 上下文中，适配器由 `TorchMemorySaverAdapter.create(enable=enable_memory_saver)` 构造。

**架构推论：** 「0 号保留行给 dummy」是**「把隐式不变式编码进数据结构」**的典型：CUDA graph 假设「批是定长的，多余槽位无害」，这个假设如果只写在文档里，迟早有人会把 0 号行分给真实请求。**用「物理上多分配一行且永不出租」把不变式固化**，比加断言更可靠。

**架构推论：** 「映射表与 KV 数据分离」是这个设计最有价值的部分。映射表小（int32 × 行数 × 行宽），可以放 GPU 也可以放 CPU；KV 数据大且必须连续。**分离之后，「映射」可以被裁剪或重建而不动 KV**——这正是 `ReqToTokenPool` 与 `KVCache` 分成两个类的价值。

**架构推论：** `req_generation` 解决的是**「槽位复用」带来的悬垂引用问题**。**用世代计数而非对象引用或请求 ID**，是因为前两者都无法区分「同一个请求的两次分配」与「不同请求先后占用同一槽位」。**这是一个「逻辑身份 vs 物理位置」的经典问题**——与数据库里「事务 ID 与页帧号分离」同源。

**架构推论：** 「K only 池」说明**缓存的内容粒度可以比「一个请求的全部 KV」更细**。这在多模态场景里很常见——某些中间结果只需要被注意力的 Q 读到，不需要 V。**代价是实现类数量爆炸**（11 个具体实现类），每个都是一份需要维护的代码。

**架构推论：** `TorchMemorySaverAdapter` 把「释放 CUDA 缓存」变成一等能力。**在推理服务里，显存是共享资源**——多模型共卡、模型热切换、突发流量都需要临时让出显存。**但这类能力有明确代价**：释放后重新分配会有延迟，且可能打散已有分配、影响访存局部性。

**架构推论：** 投机解码把「行宽要超出模型上下文」这个需求**传导到了整个内存布局**。**这是一个跨层的耦合**：上层的一个可选特性（投机解码），会改变下层注意力表的分配尺寸。**这类耦合在系统里很难避免，但必须在设计时明确意识到**。

对 agent 工程最直接的价值有五条。其一，**「映射表与数据分离」**：agent 的会话状态（消息列表）与实际存储（文件 / 向量 / KV）应该分离，**前者可重建、后者昂贵**。其二，**「定长切分 + 末页不满」**：agent 的上下文分块存储同理。其三，**「世代计数检测悬垂引用」**：agent 的并发会话里，槽位复用后旧引用必须能被识别。其四，**「0 号保留行」**：agent 的批处理里，如果用 CUDA graph 或定长批，dummy 槽位必须无害。其五，**「显存是可共享资源，需要时能临时让出」**：多 Agent 共享一个模型服务时，需要这个能力。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/mem_cache/memory_pool.py` | `ReqToTokenPool` | 请求到 token 槽位的映射表 |
| `python/sglang/srt/mem_cache/memory_pool.py` | `KVCache` | KV 缓冲区抽象基类 |
| `python/sglang/srt/mem_cache/memory_pool.py` | `MambaPool` | 有状态模型的状态槽位池 |
| `python/sglang/srt/mem_cache/memory_pool.py` | `HybridReqToTokenPool` | 混合模型（KV + 状态）映射表 |
| `python/sglang/srt/mem_cache/memory_pool.py` | `KVWriteLoc` | 一次 KV 写入的位置描述 |
| `python/sglang/srt/mem_cache/memory_pool.py` | `KvBufferDesc` | KV buffer 布局描述 |
| `python/sglang/srt/mem_cache/memory_pool.py` | `MHATokenToKVPool` | 标准多头注意力 KV 池 |
| `python/sglang/srt/mem_cache/memory_pool.py` | `MLATokenToKVPool` | DeepSeek 式 MLA 的 KV 池 |
| `python/sglang/srt/mem_cache/memory_pool.py` | `MHATokenToKOnlyPool` | 只存 K 不存 V 的池 |
| `python/sglang/srt/mem_cache/memory_pool.py` | `NoOpMHATokenToKVPool` | 不需要 KV 时的空实现 |
| `python/sglang/srt/mem_cache/memory_pool.py` | `PageMajorMHATokenToKVPool` | 页主序布局的池 |
| `python/sglang/srt/mem_cache/memory_pool.py` | `State` | 有状态模型的状态结构 |
| `python/sglang/srt/mem_cache/memory_pool.py` | `SpeculativeState` | 投机场景的状态变体 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/mem_cache/memory_pool.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/mem_cache/memory_pool.py)
- [sglang 文档：服务端参数（内存相关）](https://docs.sglang.ai/advanced_features/server_arguments.html)
- [PyTorch 文档：torch.cuda.memory](https://docs.pytorch.org/docs/stable/cuda.html#torch.cuda.memory)

## 与主核 / AI 的关系

sglang 的 KV 内存池与主核（多模态数据库内核）的 buffer pool 是**同一种机制在两个领域里的两副面孔**——**把变长的逻辑对象映射到定长的物理槽位**。但两者的槽位里装的东西差别巨大，而那个差别决定了几乎所有后续设计。

**槽位里装的东西不同。** 主核的页里装的是**数据页**（一段数据库文件的内容）；sglang 的页里装的是**KV 向量**（某个 token 在每一层的 key 与 value）。**关键区别是「页里的东西能不能被另一方读懂」**：数据页被任何事务读懂；**KV 向量只被「同一个模型、同一个 tokenizer、同一种 attention 变体」的请求读懂**。**这正是 [c02](c02-base-prefix-cache.md) 里 `_check_compatible` 存在的原因**——**缓存内容有「类型」的概念，而 buffer pool 的页没有**。

**碎片策略不同。** 数据库的页分配有经典的「碎片问题」：一个 3.7 行的表要占 4 页，最后一页 30% 浪费；或者用「链式页」让末页不满。**sglang 面对同样的问题，但它的碎片更细碎**——因为每个请求每生成一个 token 就要多占一点空间，**页的消耗是持续的**。**主核的页消耗是「按表/行」，sglang 是「按 token × 层」**，所以 sglang 的页大小选择对显存效率的影响比数据库大得多。

**「定长槽位」在两边都是为了让「分配是 O(1) 且不移动」。** 主核的页一旦分配就固定位置（除非做页整理/VACUUM，那要重写）；sglang 的 KV 槽位一旦分配也不移动——**但这带来一个关键约束：请求的 KV 页是分散的**（因为中间插入了别的请求）。**分散的访存模式对 GPU 不友好**，所以有 `PageMajorMHATokenToKVPool` 这种「页主序」布局——**把同一页的各层数据放在一起，让一次注意力计算访问的内存是连续的**。**这与数据库的「聚簇索引」是同一个思路：物理布局要匹配查询模式。**

**「世代计数」两边都需要，但原因略有不同。** 主核里，页帧被回收后需要防止「旧事务还持有这个页帧的引用」导致读到别人的数据——**PostgreSQL 的 buffer 在分配时清零 + 用 page LSN 判断可见性**，是这个问题的一种解法。sglang 的 `req_generation` 是更轻的版本：**只判断「这一行还是不是那个请求的」**。**主核需要更强的机制（因为事务要隔离、要回滚），sglang 只需要一个世代号（因为请求之间本来就该互相不可见，串了也只是缓存失效）。**

**「0 号保留行」在数据库里有个精确的对应物：PostgreSQL 的 page 0 保留给元数据**。**两个系统都用「牺牲第一个槽位」来固化一条不变式**——主核是「page 0 存元数据，不存用户数据」，sglang 是「row 0 给 dummy 写，不出租」。**这种「用空间换正确性」的做法在存储系统里是通用的**。

**「内存可临时让出」是 sglang 特有的运维需求。** 主核的内存由操作系统管理，数据库不自己管「释放 page cache」。**sglang 必须自己管**——因为 GPU 显存被多个进程/多个模型共享，且 CUDA 的分配器缓存会「占着不用也不还」。**`TorchMemorySaverAdapter` 让「主动归还显存」成为可能，这是服务化推理的必备能力**。

对 agent 工程最直接的价值有五条。其一，**「映射表与数据分离」**：agent 的会话状态（消息列表）与实际存储（文件 / 向量 / KV）应分离——**前者可重建、后者昂贵**。其二，**「定长切分 + 末页不满」**：agent 的上下文分块存储同理，且**页大小对存储效率的影响与 sglang 一样大**。其三，**「世代计数检测悬垂引用」**：agent 并发会话里槽位复用后旧引用必须能被识别。其四，**「物理布局要匹配查询模式」**：agent 的上下文读取也有局部性，**页主序布局的思路可直接借用**。其五，**「显存是可共享资源，需要时能临时让出」**：多 Agent 共享一个模型服务时，这是刚需。
