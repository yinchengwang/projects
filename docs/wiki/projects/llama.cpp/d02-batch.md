---
project: llama.cpp
feature: batch
title: 批处理结构
page_type: feature
schema_version: 1
refs:
  - path: src/llama-batch.cpp
    symbols: [llama_batch, llama_batch_init, llama_batch_free, llama_batch_get_one]
  - path: include/llama.h
    symbols: [llama_batch_ext_add_token, llama_batch_ext_add_seq]
---

# 批处理结构

## 一句话职责

描述「一次前向要算哪些 token、它们属于哪个序列、位置是多少、要不要输出」——以及把大输入切成一个一个 ubatch。

## 机制是什么

**llama.cpp 的「批」与 vllm / sglang 的「批」是完全不同的概念。**

**vllm 的批是「一批请求」**——**每个请求有自己的 prompt、自己的生成长度、自己的采样参数**。

**llama.cpp 的批是「一次前向要计算的 token 集合」**——**它可以是同一个序列的 1000 个 token（prefill），也可以是 8 个序列各 1 个 token（并行解码），也可以是任意组合**。

**这个区别是理解 llama.cpp 的关键**：

- **vllm 的批在引擎内部构造**（用户只提交请求）；
- **llama.cpp 的批由用户构造**（用户自己决定「这次要算什么」）。

**所以 llama.cpp 的批要表达的东西多得多**：

1. **哪些 token**（token id 或者 embedding）；
2. **每个 token 属于哪个序列**（seq_id）；
3. **每个 token 的位置**（pos）——**而且位置可以是多维的**；
4. **每个 token 要不要输出 logits**（logits 标志）；
5. **每个 token 有没有 attention mask**（padding 时用）。

**第四点特别重要**：**在一批 token 里，通常只有最后一个需要输出 logits**（因为前面的是 prompt）。**「哪些要输出」必须显式指定**，**否则计算机会给全部 token 算 logits——浪费一个数量级的计算**（词表 15 万 × batch 大小）。

**第五点是「多维位置」。** **M-RoPE（多轴 RoPE）模型需要每个 token 有多个位置坐标**：**「序列位置、图像的 y 坐标、图像的 x 坐标」**。**这是多模态模型必须支持的**。

## 怎么实现的

**`llama_ubatch` 是「实际的执行单元」**——定义在 `src/llama-batch.h`：

```c
struct llama_ubatch {
    bool equal_seqs() const { return b_equal_seqs != 0; }
    // typical for M-RoPE cases:
    //   0 - sequential position of the tokens/embeddings in the sequence
    //   1 - y position in the image
    //   2 - x position in the image
    //   3 - other
    bool is_pos_2d() const { return n_pos >= 3; }
    // mixed: type picks token or embd per row, pos has n_pos sections for all rows
    bool is_mixed() const { return type != nullptr; }

    uint32_t b_equal_seqs; // note: this is a boolean, but we use an int32_t for alignment
                           //       otherwise address sanitizer complains
    uint32_t n_tokens;     // total tokens (n_seq_tokens * n_seqs)
    uint32_t n_seq_tokens; // tokens per sequence set
    uint32_t n_seqs;       // sequence sets in the ubatch
    uint32_t n_seqs_unq;   // unique sequence ids in the ubatch
    uint32_t n_pos;        // number of position inputs for each token/embedding
```

**「`b_equal_seqs` 用 int32_t 而不是 bool」的理由写在注释里**：

> note: this is a boolean, but we use an int32_t for alignment otherwise address sanitizer complains

**「为了对齐而用一个更大的类型」**——**这是一个纯粹的工程妥协**。**结构体的字段布局会影响对齐与缓存行占用**；**用 int32_t 替代 bool 能避免后续字段错位**。**「address sanitizer complains」说明这是被工具检查出来的问题**。

**「`n_seqs` 与 `n_seqs_unq` 分开」揭示了一个重要区别**：

- **`n_seqs`**：**「序列组（sequence set）」的数量**——**「每组有相同数量的 token」**；
- **`n_seqs_unq`**：**「不重复的 seq_id 的数量」**。

**「sequence set」是 llama.cpp 的一个特殊概念**——**它是为了让「变长序列」在批里保持规整而引入的**。**一组内的序列有相同长度，不同组可以不同长**。

**数据布局是「面向列」的结构数组**：

```c
    //                          // size                     | idx | val
    llama_token  *  token;      // [n_tokens]               | i   | id, token
    float        *  embd;       // [n_embd, n_tokens]       | i   | embd
    float        *  embd_state; // [n_embd_state, n_tokens] | i   | hidden state carried over from a previous stage (e.g. MTP)
    int32_t      *  embd_row;   // [n_tokens]               | i   | embd is this row of ctx_other's layer input device buffer
    llama_pos    *  pos;        // [n_tokens*n_pos]         | i   | pos
    int32_t      *  n_seq_id;   // [n_tokens]         |
```

**每一行都是「SoA（结构数组）」布局**——**「所有 token 的 token id 放一起、所有 token 的位置放一起」**。**这个布局对 GPU 极其友好**——**计算注意力时要「所有 token 的位置」，那就是一段连续的数组**；**如果是 AoS（数组结构），就要跨步访问**。

**「`embd_state` 携带「上一阶段的隐状态（如 MTP）」」**——**这是流水线并行与 MTP 的接口**。

**「`embd_row` 指向「ctx_other 的层输入设备缓冲的某一行」**——**这是「跨 context 传递输入」的机制**（配合 `llama_cparams` 里的 `ctx_other` / `ctx_state_src`）。

**「`pos` 是 `[n_tokens * n_pos]`」**——**多维位置在内存里是「按 token 连续、按维度分段」**。**注释里 `is_pos_2d()` 的说明揭示了布局**：

> 0 - sequential position of the tokens/embeddings in the sequence
> 1 - y position in the image
> 2 - x position in the image

**所以 `pos[0*n_pos + i]` 是第 i 个 token 的序列位置、`pos[1*n_pos + i]` 是它的图像 y、`pos[2*n_pos + i]` 是图像 x**。

**「`is_mixed()` 判断「是否混了 token 与 embedding」」**——注释写「mixed: type picks token or embd per row」。**所以还有一个 `type` 数组**——**逐行指示「这一行是 token 还是 embedding」**。

**`llama_batch` 是「用户面对的批」**（在 `include/llama.h`）——**它是 `llama_ubatch` 的「多序列版本」**，**额外有 `n_seq_id` 与 `seq_id` 数组**。

**`llama_batch_get_one` 在 `src/llama-batch.cpp`**——**「取出一个序列的批」**。**这是 llama.cpp 里「单序列推理」的实现方式**：**把多序列的批拆成一个序列的批**。

**`llama_batch_init` / `llama_batch_free` 是 C API 的构造与释放**——**注意 `llama_batch` 是栈上结构还是堆上的**。

**`llama_batch_ext_*` 是一组「扩展操作」**（从 llama.h 看）：

```c
llama_batch_ext_add_token
llama_batch_ext_add_embd
llama_batch_ext_add_embd_row
llama_batch_ext_add_seq
llama_batch_ext_clear
llama_batch_ext_free
llama_batch_ext_init
llama_batch_ext_set_embd_state
llama_batch_ext_set_embd_state_row
llama_batch_ext_set_embd_token
llama_batch_ext_set_output_embd
llama_batch_ext_set_output_logits
llama_batch_ext_set_pos
```

**这套 API 的设计很清晰**：

- **`add_token` / `add_embd` / `add_embd_row` / `add_seq`**：**四种添加方式**——**加 token、加 embedding、加「来自别的 context 某行的 embedding」、加一个空序列**；
- **`set_output_logits` / `set_output_embd`**：**标记哪些行要输出**；
- **`set_pos`**：**设置位置**；
- **`set_embd_state` / `set_embd_state_row`**：**设置携带的隐状态**。

**「`add_seq` 加一个空序列」这个操作说明「序列可以是空的」**——**一个序列可以先占位、稍后再填**。**这在「先分配 slot 再填内容」的场景有用**。

**「`set_pos` 单独存在」意味着位置可以在加完之后再改**——**这对 M-RoPE 很重要**：**多模态的位置要在知道图像位置之后才能确定**。

## 关键取舍

**源码事实：** `llama_ubatch` 定义在 `src/llama-batch.h`，含 `equal_seqs()` / `is_pos_2d()` / `is_mixed()`；字段 `b_equal_seqs`（注释「note: this is a boolean, but we use an int32_t for alignment otherwise address sanitizer complains」）/ `n_tokens` / `n_seq_tokens` / `n_seqs` / `n_seqs_unq` / `n_pos`。

**源码事实：** `llama_ubatch` 的数据为面向列布局：`token` / `embd` / `embd_state`（注释「hidden state carried over from a previous stage (e.g. MTP)」）/ `embd_row` / `pos`（`[n_tokens*n_pos]`）/ `n_seq_id`。

**源码事实：** `is_pos_2d()` 注释说明 M-RoPE 的位置分段「0 - sequential position / 1 - y position in the image / 2 - x position in the image / 3 - other」；`is_mixed()` 判断「type picks token or embd per row」。

**源码事实：** `src/llama-batch.cpp`（1629 行）定义 `llama_batch` / `llama_batch_init` / `llama_batch_free` / `llama_batch_get_one`；`include/llama.h` 暴露 `llama_batch_ext_add_token` / `_add_embd` / `_add_embd_row` / `_add_seq` / `_clear` / `_set_pos` / `_set_output_logits` / `_set_embd_state` 等。

**架构推论：** 「批是『token 集合』而非『请求集合』」是**「把推理原语暴露给上层」**的设计。**llama.cpp 不管「请求」是什么——它只管「算这些 token」**。**这让 llama.cpp 能被用在极 peculiar 的场景**（比如「续写一段文本」「对比两个序列」）。**代价是「多请求调度要自己实现」**——llama-server 就是干这个的。

**架构推论：** 「SoA 布局」是**「为 GPU 的访问模式优化数据结构」**。**「所有 token 的位置放一起」意味着「位置数组是一段连续的内存，可以直接送进 kernel」**。**主核的多模态存储如果要做向量化扫描，数据布局也该照此设计**。

**架构推论：** 「`n_seqs` 与 `n_seqs_unq` 分开」揭示了**「规整性与唯一性是两个维度」**。**「sequence set」是「按长度分组的批次」**——**这让变长序列在批里保持规整**，**代价是「要维护分组逻辑」**。

**架构推论：** 「多维位置」是**「多模态模型对位置编码的额外要求」**。**一维位置不够用了——图像有 y/x 坐标**。**这与主核的多模态「同一段内容在不同模态有不同坐标系」是同一类问题**。

**架构推论：** 「`b_equal_seqs` 用 int32_t 保对齐」是**「数据布局的取舍常常由工具链而非逻辑决定」**的例子。**「逻辑上是 bool，物理上是 int32」**——**这类妥协在系统代码里到处都是，**而且**注释要写清楚为什么**。

**架构推论：** 「`set_pos` 与添加分离」说明**「位置是可以在事后确定的二阶信息」**。**多模态的图像位置要等图像尺寸与切分方式定了才知道**。

对 agent 工程最直接的价值有五条。其一，**「批是 token 集合而非请求集合」**：agent 若自研推理层，**这个抽象比「请求批」更通用**。其二，**「SoA 布局为 GPU 优化」**：agent 的张量数据布局要按访问模式组织。其三，**「只给需要的行输出 logits」**：agent 的批处理必须避免全量算 logits。其四，**「多维位置」**：agent 的图像输入要有独立的坐标轴。其五，**「能力与实体分离」**：agent 的接口要先加内容、后定位置。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llama-batch.h` | `llama_ubatch` | 实际执行单元的结构 |
| `src/llama-batch.h` | `llama_ubatch::is_pos_2d` | 是否多轴位置（M-RoPE） |
| `src/llama-batch.h` | `llama_ubatch::is_mixed` | 是否混用 token 与 embedding |
| `src/llama-batch.h` | `llama_ubatch::b_equal_seqs` | 各序列长度是否相同（int32 保对齐） |
| `src/llama-batch.h` | `llama_ubatch::embd_state` | 携带的上一阶段隐状态（MTP） |
| `src/llama-batch.h` | `llama_ubatch::pos` | 多维位置数组 |
| `src/llama-batch.cpp` | `llama_batch` | 用户面对的批结构 |
| `src/llama-batch.cpp` | `llama_batch_init` / `llama_batch_free` | 批的构造与释放 |
| `src/llama-batch.cpp` | `llama_batch_get_one` | 取出单序列的批 |
| `include/llama.h` | `llama_batch_ext_add_token` / `_add_embd` / `_add_embd_row` / `_add_seq` | 四种添加方式 |
| `include/llama.h` | `llama_batch_ext_set_output_logits` | 标记哪些行要输出 |
| `include/llama.h` | `llama_batch_ext_set_pos` | 设置位置（可事后补） |

## 参考

- [llama.cpp 源码仓库](https://github.com/ggml-org/llama.cpp)
- [llama.cpp 源码：src/llama-batch.h](https://github.com/ggml-org/llama.cpp/blob/master/src/llama-batch.h)
- [llama.cpp 源码：src/llama-batch.cpp](https://github.com/ggml-org/llama.cpp/blob/master/src/llama-batch.cpp)
- [Qwen2-VL 的 M-RoPE（arXiv:2409.12191）](https://arxiv.org/abs/2409.12191)

## 与主核 / AI 的关系

llama.cpp 的批处理结构与主核（多模态数据库内核）在「**一批异构数据要表达成引擎能消费的形态**」这个问题上同构——**主核的「一批记录」要表达成「每行的各模态字段」，llama.cpp 的「一批 token」要表达成「每 token 的位置与输出标志」**。

**「批是 token 集合而非请求集合」对应主核的「批是元组集合而非查询集合」。** **PostgreSQL 的执行器处理的是「一批元组」，不是「一批查询」**——**查询被规划成算子树，算子树从表里取元组逐个流过**。**llama.cpp 的批是「一批 token」，同理不是「一批请求」**。**两边的执行单元都比用户的输入更细粒度**。

**「SoA 布局为 GPU 优化」对应主核的「列存（columnar）」。** **PostgreSQL 传统上是行存，但向量扩展与列式索引（如 `BRIN`、列式扫描）都走了 SoA 的路**——**「把同类数据放一起，让访问模式变成连续扫描」**。**llama.cpp 的 `token[]` / `embd[]` / `pos[]` 就是列存的思路**。

**「只给需要的行输出 logits」对应主核的「只有被选中的行才进入后续算子」。** **PostgreSQL 的投影下推（projection pushdown）会把只被投影引用的列读出来，其余列不读**——**同一个优化意图：不要为不需要的结果付出计算**。**llama.cpp 的 `set_output_logits` 是这个原则在推理侧的体现**。

**「多维位置」在主核里有一个更复杂的对应：「同一内容在不同坐标系下的位置」。** **主核的一条多模态记录，文本在「字符偏移」上定位、图像在「像素坐标 + 切分块索引」上定位、音频在「采样点索引」上定位**——**这正是「多维位置」的通用形态**。**llama.cpp 用 `n_pos` 统一表达，而主核大概率需要按模态分开**。

**「能力与实体分离（先加内容、后定位置）」对应主核的「先插入、后更新元数据」。** **PostgreSQL 里 `INSERT` 后可以 `UPDATE` 改某列**；**llama.cpp 里 `add_token` 后可以 `set_pos` 改位置**。**「二阶信息可以事后补」是数据装载的通用需要**。

**「`embd_state` 携带上一阶段隐状态」在主核里有精确对应：物化视图的增量刷新输入。** **PostgreSQL 的 `REFRESH MATERIALIZED VIEW` 会读旧视图的值与新数据一起算出新视图**——**「上一阶段的产物作为下一阶段的输入」是增量计算的通用形态**。

**而有一处 llama.cpp 明显更简单：「一个 batch 里没有『请求』这个概念」。** **PostgreSQL 的批处理要处理「每个查询有自己的快照、自己的临时表、自己的排序规则」**——**llama.cpp 的 ubatch 里只有「token、位置、序列归属、输出标志」**。**这个简单性是 llama.cpp 能在嵌入式设备上跑的根本原因**。

**「序列组（sequence set）」这个概念在主核里没有直接对应，但有一个精神相似的：PostgreSQL 的「分区扫描」把一张表按范围切成若干「段」，每段内部是连续的。** **llama.cpp 的「sequence set」也是「按长度分组以保持规整」**——**两者的共同目的都是「让批内的形状规整，从而能用统一的 kernel」**。

对 agent 工程最直接的价值有五条。其一，**「批是 token 集合而非请求集合」**：agent 若自研推理层，这个抽象比「请求批」更通用。其二，**「SoA 布局为 GPU 优化」**：agent 的张量数据布局要按访问模式组织。其三，**「只给需要的行输出 logits」**：agent 的批处理必须避免全量算 logits。其四，**「多维位置」**：agent 的图像输入要有独立的坐标轴。其五，**「同一内容在不同坐标系下的位置」**：agent 的多模态检索要把「位置」表达成多轴而非单轴。
