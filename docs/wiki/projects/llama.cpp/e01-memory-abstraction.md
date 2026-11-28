---
project: llama.cpp
feature: memory-abstraction
title: 统一记忆抽象
page_type: feature
schema_version: 1
refs:
  - path: include/llama.h
    symbols: [llama_memory_i, llama_memory_seq_add, llama_memory_seq_cp, llama_memory_seq_rm, llama_memory_seq_div, llama_memory_seq_keep, llama_memory_can_shift, llama_memory_clear]
---

# 统一记忆抽象

## 一句话职责

定义「模型记忆」的统一接口：不管底层是 KV cache 还是循环状态，都要能增、删、复制、移位、分叉、读写状态。

## 机制是什么

**llama.cpp 支持的模型不止一种「记忆形态」。**

- **标准 Transformer**：KV cache，**每个 token 一份 K 和 V**；
- **Mamba / RWKV 等循环模型**：**固定大小的状态**，**与 token 数无关**；
- **混合模型**（如 Jamba、Nemotron-H）：**一部分层是 KV cache，一部分是循环状态**；
- **带滑窗注意力的模型**：**KV cache 但只看最近 N 个**；
- **带跨注意力（encoder-decoder）的模型**：**两套 KV**。

**如果每种形态都有一套自己的 API，**上层（模型实现、推理循环、服务器）就要写五套分支**。

**llama.cpp 的解法是 `llama_memory_i`——一个统一的抽象接口**。

**这个接口要覆盖的操作其实很明确**。**推理过程中，对「记忆」的操作只有这几类**：

| 操作 | 语义 | 典型场景 |
|---|---|---|
| `seq_add` | 追加一段，并可整体移位 | 正常生成 |
| `seq_rm` | 删除一段 | 上下文超长时裁剪 |
| `seq_cp` | 复制一段到另一个序列 | **分支 / beam search / 多路采样** |
| `seq_div` | 把一段按倍数分叉 | **树状注意力（tree attention）** |
| `seq_keep` | 只保留某个序列 | 批处理里丢弃一个请求 |
| `clear` | 全部清空 | 会话结束 |

**这六个操作构成了「记忆」这个概念的完整操作集**。**而它们的实现难度在不同的记忆类型之间差异巨大**——**这正是需要抽象的原因**。

## 怎么实现的

**`llama_memory_i` 定义在 `src/llama-memory.h`**（**注意它不在公共头 `include/llama.h` 里**——**公共头只暴露 `typedef struct llama_memory_i * llama_memory_t`**）。

**接口分三段**：

**第一段是「准备」**：

```c
virtual llama_memory_context_ptr init_batch(
        llama_batch_allocr & balloc,
        uint32_t n_ubatch,
        bool embd_all) = 0;

virtual llama_memory_context_ptr init_full() = 0;

virtual llama_memory_context_ptr init_update(llama_context * lctx, bool optimize) = 0;
```

**`init_batch` 是「把输入批切成若干 ubatch，并验证它们能否装进缓存」**。注释写：

> split the input batch into a set of ubatches and verify that they can fit into the cache

**「ubatch」是「micro batch」**——**llama.cpp 允许一次前向被切成多个 ubatch 来处理**（因为上下文窗口可能装不下全部）。

**`embd_all` 参数的含义很微妙**：注释写「keep all the tokens of a sequence in one ubatch (all tokens are output, or the attention is non-causal)」。**「要么所有 token 都要输出，要么注意力是非因果的」——这两种情况下不能把一个序列拆到不同 ubatch 里**。**因为拆分会导致「后面的 token 看不到前面的」**。

**`init_full` 是「模拟满缓存」**——注释写「used for allocating worst-case compute buffers」。**「为了分配最坏情况的计算缓冲区，先模拟一次满的」**——**这是个很实用的技巧**：**先知道最大要多少，再分配**。

**`init_update` 是「准备待处理的更新（移位、复制等）」**——**返回 `LLAMA_MEMORY_STATUS_NO_UPDATE` 表示「没事要做」**。

**第二段是「状态查询」**：

```c
virtual bool get_can_shift() const = 0;
```

**只有这一个 getter**——**「能不能移位」是唯一需要外部知道的记忆属性**。

**这个属性的存在说明了一件事：不同记忆类型的移位能力不同。** **KV cache 可以移位**（把整个序列的位置偏移一个数）——**这对应「上下文滑动（context shift）」功能**；**但循环状态不能移位**——**因为 Mamba 的状态是「到目前为止的累积」，把位置挪动不改变状态的语义**。

**这就是 `llama_memory_can_shift` 存在的全部理由**：**上层要做「上下文滑动」这个优化，必须先问一句「你的记忆支持吗」**。

**第三段是「操作」**：

```c
virtual void clear(bool data) = 0;
virtual bool seq_rm  (llama_seq_id seq_id,         llama_pos p0, llama_pos p1) = 0;
virtual void seq_cp  (llama_seq_id seq_id_src, llama_seq_id seq_id_dst, llama_pos p0, llama_pos p1) = 0;
virtual void seq_keep(llama_seq_id seq_id) = 0;
virtual void seq_add (llama_seq_id seq_id,         llama_pos p0, llama_pos p1, llama_pos shift) = 0;
virtual void seq_div (llama_seq_id seq_id,         llama_pos p0, llama_pos p1, int d) = 0;
virtual llama_pos seq_pos_min(llama_seq_id seq_id) const = 0;
virtual llama_pos seq_pos_max(llama_seq_id seq_id) const = 0;
```

**几个细节**：

- **`clear(bool data)` 的 `data` 参数**——注释写「if data == true, the data buffers will also be cleared together with the metadata」。**「只清元数据不清数据」是一种「逻辑删除」**——**元数据说「这段没了」，但物理数据还在**。**这在「要重用这块空间但暂时不确定」时有用**；
- **`seq_rm` 返回 `bool`**（成功与否），**其它操作返回 `void`**——**因为只有删除会失败（范围非法、序列不存在）**；
- **`seq_add` 带 `shift` 参数**——**追加的同时可以移位**，**这让「滑动 + 追加」可以一次完成**；
- **`seq_div` 带 `int d`（分叉倍数）**——**「把一段变成 d 份」**。

**`seq_div` 是最有意思的一个**。**「分叉」不是「复制」**——**复制是 seq_cp（复制到另一个序列 ID），分叉是 seq_div（在一个序列内部产生 d 条并行分支）**。**树状注意力（tree attention）需要这个**——**多个候选共享同一段前缀，但之后各自走不同的路**。

**第四段是「状态读写」**：

```c
virtual void state_write(llama_io_write_i & io, llama_seq_id seq_id = -1, llama_state_seq_flags flags = 0) const = 0;
virtual void state_read (llama_io_read_i  & io, llama_seq_id seq_id = -1, llama_state_seq_flags flags = 0) = 0;
```

**「把记忆写到 IO / 从 IO 读回」**——**这是「会话续接」与「前缀缓存跨进程共享」的基础**。**`seq_id = -1` 表示「全部序列」**。

**`llama_memory_context_i` 是配套的「一次处理的上下文」接口**：

```c
struct llama_memory_context_i {
    virtual bool next() = 0;
    virtual bool apply() = 0;
    virtual const llama_ubatch & get_ubatch() const = 0;
    virtual llama_memory_status get_status() const = 0;
};
```

**注释里有一句关键的设计声明**：

> the only method that should mutate the memory and the memory context is llama_memory_i::apply()

**「唯一应该修改记忆与记忆上下文的方法是 `apply()`」**。

**这是一个极强的约束**。**它意味着「准备」与「提交」是分离的**——**`init_batch` / `init_update` 只算出「要做什么」，`apply()` 才真正改**。**这让「失败可以不改」「可以先算清楚再执行」「可以模拟」成为可能**。

**`llama_memory_status` 枚举有四个值**：

```c
enum llama_memory_status {
    LLAMA_MEMORY_STATUS_SUCCESS = 0,
    LLAMA_MEMORY_STATUS_NO_UPDATE,
    LLAMA_MEMORY_STATUS_FAILED_PREPARE,
    LLAMA_MEMORY_STATUS_FAILED_COMPUTE,
};
```

**「准备失败」与「计算失败」是分开的两类**——**前者是「还没改就失败了」，后者是「改到一半失败了」**。**分开是为了让上层知道「要不要回滚」**。

**`llama_memory_status_combine(s0, s1)` 是「合并两个记忆的状态」**——注释写「useful for implementing hybrid memory types (e.g. iSWA)」。**「混合记忆类型要把两个子记忆的状态合并」**。

**三个回调类型是这个接口最精巧的部分**：

```c
using layer_filter_cb = std::function<bool(int32_t il)>;
using layer_reuse_cb  = std::function<int32_t(int32_t il)>;
using layer_share_cb  = std::function<int32_t(int32_t il)>;
```

- **`layer_filter_cb`**：**「过滤掉不该进缓存的层」**——注释写「filter out layers that should not be included in the cache」。**典型场景：某些层的输出不需要缓存（因为下一层不读它）**；
- **`layer_reuse_cb`**：**「指定某层复用其他层的内存」**——注释写「return negative value to indicate that the layer il should not reuse memory」。**这是「层间共享 KV」的机制**——**如果两个层算的是同样的东西（权重共享的层），可以只算一次**；
- **`layer_share_cb`**：**同层的多个批次共享**。

**这三个回调把「层的哪些属性可以复用」变成了策略**，**而不是硬编码在 KV 缓存实现里**。

## 关键取舍

**源码事实：** `llama_memory_i` 定义在 `src/llama-memory.h`（公共头 `include/llama.h` 只暴露 `llama_memory_t`）；操作集含 `clear(bool data)` / `seq_rm` / `seq_cp` / `seq_keep` / `seq_add` / `seq_div` / `seq_pos_min` / `seq_pos_max` / `state_write` / `state_read`；getter 只有 `get_can_shift`。

**源码事实：** `llama_memory_i::init_batch` 的注释写「split the input batch into a set of ubatches and verify that they can fit into the cache」，参数 `embd_all` 的含义是「keep all the tokens of a sequence in one ubatch (all tokens are output, or the attention is non-causal)」；`init_full` 注释「simulate full cache, used for allocating worst-case compute buffers」；`init_update` 返回 `NO_UPDATE` 表示无事可做。

**源码事实：** `llama_memory_context_i` 注释「the only method that should mutate the memory and the memory context is llama_memory_i::apply()」；`llama_memory_status` 含 `SUCCESS` / `NO_UPDATE` / `FAILED_PREPARE` / `FAILED_COMPUTE`；`llama_memory_status_combine` 注释「useful for implementing hybrid memory types (e.g. iSWA)」。

**源码事实：** 三个回调 `layer_filter_cb` / `layer_reuse_cb` / `layer_share_cb`，注释分别为「filter out layers that should not be included in the cache」「return negative value to indicate that the layer il should not reuse memory」。

**架构推论：** 「六操作抽象」揭示了**「推理对记忆做的事其实很有限」**。**整个推理过程中，对 KV 的需求只有增删改复制移位这几种**。**把这几件事抽象清楚，剩下的实现就都是细节**。**这与数据库的「缓冲池接口只有 pin/unpin/read/write」是同一种收敛**。

**架构推论：** 「`apply()` 是唯一修改点」是**「准备与提交分离」**的典范。**这带来三个能力**：**「模拟」（`init_full` 算最坏情况）、「失败不改」、「先算清楚再执行」**。**主核的事务模型是同一原则的更严格版本**——**「prepare」与「commit」的分离是数据库一致性的根基**。

**架构推论：** 「`get_can_shift` 单独作为一个能力位」说明**「能力的差异被压缩成一个布尔」**。**KV cache 能移位、循环状态不能**——**这个差异如果不用能力位表达，就得在调用点写 `if (是KVcache)`**，**那就把实现细节泄漏到了上层**。**「用能力查询代替类型判断」是所有多态系统的必要手段**。

**架构推论：** 「`seq_div` 与 `seq_cp` 分开」说明**「分叉与复制是两种不同的语义」**。**复制产生新的序列 ID（独立的后续演化），分叉在同一序列内产生并行分支（共享前缀但共享位置空间）**。**树状注意力需要后者，普通 beam search 用前者**。**「语义相近的操作合并成一个会导致实现困难」**。

**架构推论：** 「层过滤 / 层复用回调」把**「层的缓存策略」变成可注入的策略**。**某些层不需要缓存、某些层可以共享**——**这些是模型结构决定的，不是 KV 实现应该写死的**。**主核的模态层也有同类问题**（「这个算子的中间结果要不要物化」），**「策略由模型决定、实现只提供机制」是同一原则**。

**架构推论：** 「`clear(bool data)` 的逻辑删除」是**「元数据与数据分离」**的体现。**主核的 buffer pool 里也有完全同构的机制**——**PostgreSQL 的 buffer 有 `content` 状态位（VALID / EMPTY / REMOVED），其中 `REMOVED` 表示「元数据已标记删除但内容还在」**。**这是「延迟真正释放」的经典做法**。

对 agent 工程最直接的价值有五条。其一，**「六操作抽象」**：agent 的会话上下文管理只需要这六种操作，**别的不必实现**。其二，**「准备与提交分离」**：agent 的上下文变更要先校验再提交，**失败不能留半成品**。其三，**「能力位代替类型判断」**：agent 的状态存储若要支持多种后端，**要用能力查询而不是类型分支**。其四，**「逻辑删除与物理删除分离」**：agent 的会话删除可以先标记、延后释放。其五，**「策略由模型决定」**：agent 的不同工具结果该缓存还是该丢弃，**不该由存储实现写死**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llama-memory.h` | `llama_memory_i` | 统一记忆接口 |
| `src/llama-memory.h` | `llama_memory_i::init_batch` | 切 ubatch 并验证能否装进缓存 |
| `src/llama-memory.h` | `llama_memory_i::init_full` | 模拟满缓存以分配最坏情况缓冲区 |
| `src/llama-memory.h` | `llama_memory_i::get_can_shift` | 是否支持移位（能力位） |
| `src/llama-memory.h` | `llama_memory_i::seq_add` | 追加一段并可移位 |
| `src/llama-memory.h` | `llama_memory_i::seq_rm` | 删除一段 |
| `src/llama-memory.h` | `llama_memory_i::seq_cp` | 复制一段到另一序列 |
| `src/llama-memory.h` | `llama_memory_i::seq_div` | 在序列内分叉 d 份 |
| `src/llama-memory.h` | `llama_memory_i::seq_keep` | 只保留一个序列 |
| `src/llama-memory.h` | `llama_memory_i::clear` | 清空（可只清元数据） |
| `src/llama-memory.h` | `llama_memory_i::state_write` / `state_read` | 记忆的序列化与恢复 |
| `src/llama-memory.h` | `llama_memory_context_i` | 单次处理上下文（`apply()` 是唯一修改点） |
| `src/llama-memory.h` | `llama_memory_status` | 记忆操作状态枚举 |
| `src/llama-memory.h` | `llama_memory_i::layer_filter_cb` / `layer_reuse_cb` | 层过滤与层复用策略回调 |

## 参考

- [llama.cpp 源码仓库](https://github.com/ggml-org/llama.cpp)
- [llama.cpp 源码：src/llama-memory.h](https://github.com/ggml-org/llama.cpp/blob/master/src/llama-memory.h)
- [llama.cpp 源码：include/llama.h](https://github.com/ggml-org/llama.cpp/blob/master/include/llama.h)
- [Mamba 论文（arXiv:2312.00752）](https://arxiv.org/abs/2312.00752)

## 与主核 / AI 的关系

llama.cpp 的统一记忆抽象与主核（多模态数据库内核）在「**同一套操作要能作用在不同形态的存储上**」这个问题上完全同构——**主核的主表与索引、临时表与物化视图、表空间与共享缓冲，形态差异比 KV cache 与循环状态更大**。

**「六操作抽象」对应主核的「缓冲池操作集」。** PostgreSQL 的 buffer manager 对外暴露的就是「读页、写页、钉住、释放」这四个操作，**而底下可能是 hash 表、顺序表、索引页、行存表、TOAST 页**。**llama.cpp 的 `seq_add` / `seq_rm` / `seq_cp` / `seq_div` / `seq_keep` / `clear` 与之完全同构**——**「操作集小而正交，实现可以任意不同」**。

**「准备与提交分离（`apply()` 是唯一修改点）」对应主核的事务模型，而且主核做得更彻底。** **PostgreSQL 的 WAL 是「准备」与「提交」的分离的极致**——**所有修改先写 WAL（prepare），事务提交时只写一个提交标记（commit）**。**llama.cpp 的 `init_batch` / `init_update` / `apply()` 是同一原则的轻量版**：**先算出「要做什么」，再一次性改**。

**「能力位代替类型判断」在主核里有非常成熟的对应：`RelationGetNumberOfBlocks` 之类的「能力探测函数」。** **PostgreSQL 的表访问方法（AM）接口里有一整套可选能力位**（`amcanparallel` / `amcaninclude` / `amkeytype` 等），**每个可选能力都是一个布尔位，而不是一个类型分支**。**llama.cpp 的 `get_can_shift` 是同一模式的最小形态**。

**「逻辑删除与物理删除分离」在主核里精确对应 buffer 的 `content` 状态位。** **PostgreSQL 的 `Buffer` 结构里 `content` 取值 `BM_NEW` / `BM_VALID` / `BM_EMPTY` / `BM_UNDEFINED`**，**其中 `BM_EMPTY` 表示「这个 buffer 空闲但内容未定义」**——**与 llama.cpp 的 `clear(false)` 完全对应：元数据说「这段没了」，数据可以还留着**。

**「层过滤 / 层复用回调」在主核里对应「索引与表的分层访问路径」。** **PostgreSQL 的一个表可以走顺序扫描、可以走不同的索引（btree / hash / gin / gist）**，**选择权在规划器（按代价）而不在实现**。**llama.cpp 的 `layer_reuse_cb` 是同一个思路：哪些层能共享内存，由模型（策略方）决定，KV 实现（机制方）只提供钩子**。

**「分叉（`seq_div`）与复制（`seq_cp`）分开」在主核里对应「物化视图与表复制」的区别。** **两者都是「把数据复制一份」，但物化视图有独立的刷新周期与存储，表复制则是一个独立对象**。**llama.cpp 的区分是「要不要独立的序列 ID」**——**这决定了后续的写入是互相可见还是完全隔离**。

**而有一处 llama.cpp 领先于主核：状态序列化（`state_write` / `state_read`）是接口的一部分。** **主核有 `pg_dump` / `pg_restore`，但那是「整个数据库的导出」；llama.cpp 的记忆状态序列化是「单个序列的 KV 状态存取」，粒度细得多**——**这正是「会话续接」与「前缀缓存跨进程共享」所需要的能力**。**主核若要做「跨进程复用一个查询的中间状态」，需要类似的机制**。

**「`init_full` 模拟满缓存以分配最坏情况缓冲区」在主核里对应「按最大行数预估表空间」。** **PostgreSQL 的 `CREATE TABLE` 会估一个初始表空间大小，Sequential scan 的缓冲区分配会按「表可能有多大」来算**——**「先按最坏情况分配，再按实际调整」是两边共同的策略**。

对 agent 工程最直接的价值有五条。其一，**「六操作抽象」**：agent 的会话上下文管理只需要这六种操作，别的不必实现。其二，**「准备与提交分离」**：agent 的上下文变更要先校验再提交，失败不能留半成品。其三，**「能力位代替类型判断」**：agent 的状态存储若要支持多种后端，要用能力查询而不是类型分支。其四，**「逻辑删除与物理删除分离」**：agent 的会话删除可以先标记、延后释放。其五，**「策略由模型决定」**：agent 的不同工具结果该缓存还是该丢弃，不该由存储实现写死。
