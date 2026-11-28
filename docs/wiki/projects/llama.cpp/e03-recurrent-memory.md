---
project: llama.cpp
feature: recurrent-memory
title: 循环状态记忆
page_type: feature
schema_version: 1
refs:
  - path: src/llama-memory-recurrent.cpp
    symbols: [llama_memory_recurrent]
  - path: src/llama-memory-hybrid.cpp
    symbols: [llama_memory_hybrid]
---

# 循环状态记忆

## 一句话职责

为 Mamba / RWKV 这类循环模型实现「固定大小状态」的记忆，并把「循环状态 + 注意力 KV」两种记忆混用的模型也管起来。

## 机制是什么

**循环模型（Mamba、RWKV、RetNet 等）的记忆形态与 Transformer 完全不同。**

**Transformer 的 KV cache 是「每个 token 一份 K/V」**——**token 越多，KV 越大**。

**循环模型的记忆是「固定大小的状态向量」**——**不管序列多长，状态就那么大**。**状态是「到目前为止所有输入的累积摘要」**。

**这带来一个根本性的差异：状态的语义不是「按位置索引的」，而是「整体的」。**

**具体地说，KV cache 的六个操作里，好几个对循环状态是没有意义的**：

- **`seq_rm`（删除一段）**：**循环状态是累积的，删掉中间的一段意味着「要重算」**——**无法原地撤销**；
- **`seq_add`（追加并移位）**：**移位对循环状态没有意义**——**状态里没有位置信息**；
- **`seq_cp`（复制一段）**：**可以复制整个状态，但不能复制「一段」**——**因为状态不是按位置切分的**。

**所以循环状态记忆的实现与 KV cache 完全不同**——**这是 [e01](e01-memory-abstraction.md) 那个抽象必须存在的根本原因**。

**第二个问题是「混合模型」**。**现在的模型（如 Jamba、Nemotron-H、Zamba）一部分层是注意力、一部分是循环结构**——**同一个序列要同时维护两套记忆**。

## 怎么实现的

**`llama_memory_recurrent` 定义在 `src/llama-memory-recurrent.h`（225 行）**，**实现在 `src/llama-memory-recurrent.cpp`（1539 行）**。

**方法清单里的关键符号**：

- **`get_s_l` / `get_r_l` / `get_z_l` / `get_rs_z`**：**取状态张量**——**`s` / `r` / `z` 是三个不同的状态分量**（**Mamba 的 selective SSM 有这几个分支**），**`l` 后缀是「层」**；
- **`get_rs_in_place` / `get_rs_rep` / `get_rs_replay` / `get_rs_snapshots`**：**取 recurrent state 的不同视图**——**「in_place」是原地、「rep」是重复展开、「replay」是重放、「snapshots」是快照**；
- **`get_spgb_l` / `get_spk_l` / `get_spv_l`**：**取「卷积门控 / key 投影 / value 投影」的分量**——**这些是 Mamba 的卷积分支**；
- **`get_n_rs`**：**取 recurrent state 的数量**；
- **`get_head`**：**取头维度信息**；
- **`get_p_l`**：**取位置相关的信息**；
- **`s_copy`**：**复制状态**；
- **`prepare`**：**准备**（对应统一接口的 prepare/commit 分离）；
- **`has_seq_id`**：**「这个序列有没有状态」**。

**「状态不是一个张量而是一组张量」是这里最重要的现实**。**Mamba 的状态包含 SSM 状态、卷积状态、门控状态**——**它们形状不同、作用不同**。**所以 `get_s_l` / `get_r_l` / `get_z_l` 分开取**。

**「`get_rs_in_place` / `get_rs_rep` / `get_rs_replay` / `get_rs_snapshots`」四个视图说明「同一个状态有多种用途」**：

- **`in_place`**：**原地视图**——**直接指向存储，用于写入**；
- **`rep`**：**重复视图**——**把状态复制多份**（对应「多流」）；
- **`replay`**：**重放视图**——**用于把状态喂给下一步计算**；
- **`snapshots`**：**快照集合**——**用于状态保存与恢复**。

**「replay」这个词很有意思**——**在循环模型里，「重放」是一个真实的需求**：**当要恢复一个保存的状态继续生成时，需要把状态「重放」进计算图**。

**`llama_memory_recurrent_context` 是「单次处理上下文」**——**它持有「这一批要写到哪些状态槽位」的快照**。

**混合记忆的实现更简单**——**`llama_memory_hybrid` 在 `src/llama-memory-hybrid.h`（141 行）**，**实现在 `src/llama-memory-hybrid.cpp`（286 行）**。

**它的方法集几乎是统一接口的直接转写**：

```c
llama_memory_hybrid_context next
llama_memory_hybrid_context get_ubatch
llama_memory_status get_status
init_batch / init_full / init_update / apply
seq_add / seq_cp / seq_div / seq_keep / seq_rm
seq_pos_min / seq_pos_max
state_read / state_write
```

**外加三个访问器**：

- **`get_attn` / `get_mem_attn`**：**取注意力那部分的记忆**；
- **`get_recr` / `get_mem_recr`**：**取循环那部分的记忆**；
- **`get_can_shift`**：**「整体能不能移位」**。

**「`get_can_shift` 在混合记忆里必然返回 false」**——**因为循环状态不能移位**。**所以「整体能力」是「各部分能力的合取」**。

**这暴露了一个设计上的必然张力**：**混合模型里，注意力部分支持移位（能滑动上下文），循环部分不支持**。**所以「上下文滑动」这个功能在混合模型上要么整体不可用，要么只能滑动注意力部分（那会破坏循环状态的语义）**。

**`llama_memory_hybrid` 里「两个子记忆 + 一个协调者」的结构，与主核的「模态分层」是同一形态**——**但这里的组合是「同一个序列的两部分」，不是「不同的数据种类」**。

## 关键取舍

**源码事实：** `llama_memory_recurrent` 与 `llama_memory_recurrent_context` 定义在 `src/llama-memory-recurrent.h`（225 行），实现在 `src/llama-memory-recurrent.cpp`（1539 行）。

**源码事实：** `llama_memory_recurrent` 的方法含 `get_s_l` / `get_r_l` / `get_z_l` / `get_rs_z` / `get_rs_in_place` / `get_rs_rep` / `get_rs_replay` / `get_rs_snapshots` / `get_spgb_l` / `get_spk_l` / `get_spv_l` / `get_n_rs` / `get_head` / `get_p_l` / `s_copy` / `prepare` / `has_seq_id` / `get_can_shift`。

**源码事实：** `llama_memory_hybrid` 与 `llama_memory_hybrid_context` 定义在 `src/llama-memory-hybrid.h`（141 行），实现在 `src/llama-memory-hybrid.cpp`（286 行）；方法含 `get_attn` / `get_mem_attn` / `get_recr` / `get_mem_recr` / `get_can_shift` 及全套 seq 操作与 `state_read` / `state_write`。

**架构推论：** 「循环状态无法原地删除」是**「累积语义」的根本约束**。**KV cache 是「历史记录」，删一段就是删一段；循环状态是「当前结论」，要撤销就必须重算**。**这与数据库的「日志与物化状态」是同一类不可逆性**——**PostgreSQL 的 MVCC 靠保留旧版本解决，循环模型没有旧版本可留**。

**架构推论：** 「移位对循环状态无意义」揭示了**「位置是 KV 的内在属性、不是循环状态的属性」**。**KV 的每个位置有 RoPE 编码，所以位置变了 KV 就得跟着变；循环状态里没有位置**。**「哪些数据带位置信息」决定了它能不能被重排**。

**架构推论：** 「四个状态视图（in_place / rep / replay / snapshots）」说明**「同一份状态在不同阶段扮演不同角色」**——**写入时是 in_place、多分支时是 rep、恢复时是 replay、持久化时是 snapshots**。**「一份数据、多种视图」比「复制多份数据」省内存**。

**架构推论：** 「混合记忆的整体能力是各部分的合取」揭示了**「组合会削弱能力」**这一普遍规律。**两个都能移位的部件组合起来不一定能移位**——**因为移位要求各部分协调一致**。**这与主核的「多模态记录里所有模态都要能对齐才能整体重排」是同一类约束**。

**架构推论：** 「混合记忆的协调者很薄」说明**「组合的实现成本主要在协调语义，不在转发调用」**。**两个子记忆各自实现完整的 `llama_memory_i`，协调者只需决定「这次更新要下发到谁」**。**这是组合优于继承的又一次体现**。

**架构推论：** 「`get_can_shift` 在混合里必然为 false」意味着**「上下文滑动这个优化在混合模型上不可用」**——**而上下文滑动是长上下文推理的重要手段**。**这是「新架构带来的功能退化」，是推理引擎支持新模型时的常态代价**。

对 agent 工程最直接的价值有五条。其一，**「累积语义不可撤销」**：agent 的记忆一旦累积就不能局部删除，**要改就得重算**。其二，**「位置是内在属性还是外部属性」**：agent 的会话状态若带位置（如「这是第几轮」），就不能随便重排。其三，**「一份数据多种视图」**：agent 的状态写入、多分支、重放、持久化应该共用存储。其四，**「组合会削弱能力」**：agent 的混合能力组合要注意「整体能力是各部分的合取」。其五，**「支持新架构会带来功能退化」**：agent 引入新模型类型时，要预先想清楚哪些优化会失效。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llama-memory-recurrent.h` | `llama_memory_recurrent` | 循环状态记忆主体 |
| `src/llama-memory-recurrent.h` | `llama_memory_recurrent_context` | 单次处理的状态槽位快照 |
| `src/llama-memory-recurrent.cpp` | `llama_memory_recurrent::get_s_l` / `get_r_l` / `get_z_l` | 取状态的不同分量 |
| `src/llama-memory-recurrent.cpp` | `llama_memory_recurrent::get_rs_in_place` | 原地状态视图（写入用） |
| `src/llama-memory-recurrent.cpp` | `llama_memory_recurrent::get_rs_rep` | 重复展开视图（多流用） |
| `src/llama-memory-recurrent.cpp` | `llama_memory_recurrent::get_rs_replay` | 重放视图（恢复用） |
| `src/llama-memory-recurrent.cpp` | `llama_memory_recurrent::get_rs_snapshots` | 状态快照集合 |
| `src/llama-memory-recurrent.cpp` | `llama_memory_recurrent::s_copy` | 状态复制 |
| `src/llama-memory-recurrent.cpp` | `llama_memory_recurrent::has_seq_id` | 序列是否已有状态 |
| `src/llama-memory-hybrid.h` | `llama_memory_hybrid` | 混合记忆（注意力 + 循环） |
| `src/llama-memory-hybrid.cpp` | `llama_memory_hybrid::get_attn` / `get_recr` | 取两部分的子记忆 |
| `src/llama-memory-hybrid.cpp` | `llama_memory_hybrid::get_can_shift` | 整体移位能力（合取） |

## 参考

- [llama.cpp 源码仓库](https://github.com/ggml-org/llama.cpp)
- [llama.cpp 源码：src/llama-memory-recurrent.h](https://github.com/ggml-org/llama.cpp/blob/master/src/llama-memory-recurrent.h)
- [llama.cpp 源码：src/llama-memory-hybrid.h](https://github.com/ggml-org/llama.cpp/blob/master/src/llama-memory-hybrid.h)
- [Mamba 论文（arXiv:2312.00752）](https://arxiv.org/abs/2312.00752)

## 与主核 / AI 的关系

llama.cpp 的循环状态记忆与主核（多模态数据库内核）在「**有些数据是累积的、有的是历史的**」这个区分上有精确的对应——**而主核的 MVCC 恰好就是「历史 vs 累积」的经典解法**。

**「累积语义不可撤销」对应主核的「物化状态无法局部撤销」。** **PostgreSQL 的物化视图一旦刷新就整体替换，MySQL 的触发器维护的汇总表一旦累加就删不掉**——**要纠正只能重算**。**循环模型的状态完全一样**。

**但主核给了这个难题一个更精细的答案：「MVCC 的版本链」。** **PostgreSQL 的每行都有版本，每个旧版本都保留着直到没人需要**——**所以「撤销」在数据库里是可实现的（虽然代价高）**。**循环模型没有版本链**，**因为状态是「重新计算出来的结果」，不是「逐次修改的记录」**。

**这个差别揭示了一个根本区分：「状态是派生的还是原生的」。** **循环模型的状态是「原生的」（它就是模型要用的东西），而数据库的汇总表是「派生的」（它是从原生日志算出来的）**。**派生的东西可以重算，原生的东西不能**。

**「位置是内在属性还是外部属性」在主核里对应「行标识（ctid）与逻辑主键」。** **PostgreSQL 的 `ctid`（物理位置）会因为 VACUUM 改变，而主键（逻辑标识）不变**——**这正是「位置是内在属性还是外部属性」的分界**。**KV cache 的位置是内在的（RoPE 编码在位置里），循环状态没有位置**。

**「四个状态视图」在主核里对应「同一行的多个访问路径」**——**PostgreSQL 的同一行可以通过顺序扫描、索引扫描、物化视图读到**，**但底层是同一份数据**。**llama.cpp 的 in_place / rep / replay / snapshots 是同一份状态在不同阶段的四种角色**。

**「混合记忆的协调者很薄」在主核里对应「模态分层的组合者」。** **主核的 L4 modalities/ 层里每个模态独立实现，但有一个统一的 SPI 层把它们组合起来**。**llama.cpp 的混合记忆同理**——**「组合逻辑薄、各部分实现厚」是所有可插拔系统的共同形态**。

**「组合会削弱能力」在主核里有一个更严重的对应：多模态记录的「整体重排」。** **主核的一条记录同时含文本、图像、音频**——**要重排这条记录（比如移动到另一个页），三个模态的偏移都要更新**；**只要有一个模态不支持重排，整条记录就不能重排**。**这与「混合模型里循环状态不能移位，所以整个 KV cache 不能移位」是同一逻辑**。

**「支持新架构带来功能退化」在主核里对应「多模态表里某些模态不支持索引，就导致整表不能用索引」。** **PostgreSQL 支持表达式索引、GiST 索引覆盖几何、部分索引**——**但不是所有列都能进任何索引**。**「新能力引入后，某些老优化会失效」是所有演进中的系统的常态**。

对 agent 工程最直接的价值有五条。其一，**「累积语义不可撤销」**：agent 的记忆一旦累积就不能局部删除，要改就得重算。其二，**「位置是内在属性还是外部属性」**：agent 的会话状态若带位置，就不能随便重排。其三，**「一份数据多种视图」**：agent 的状态写入、多分支、重放、持久化应该共用存储。其四，**「组合会削弱能力」**：agent 的混合能力组合要注意「整体能力是各部分的合取」。其五，**「支持新架构会带来功能退化」**：agent 引入新模型类型时，要预先想清楚哪些优化会失效。
