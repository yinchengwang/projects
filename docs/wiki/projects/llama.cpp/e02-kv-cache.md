---
project: llama.cpp
feature: kv-cache
title: KV 缓存实现
page_type: feature
schema_version: 1
refs:
  - path: src/llama-kv-cache.cpp
    symbols: [llama_kv_cache]
---

# KV 缓存实现

## 一句话职责

具体实现 KV cache：把「层 × 位置」映射到物理单元格，处理分页、复制、移位、旋转（RoPE）以及滑窗变体。

## 机制是什么

**KV cache 的物理结构看起来很简单，实际上要同时满足好几个互相冲突的要求。**

**要求一：变长。** **每个序列的长度不同，而且会变**。

**要求二：可复制。** **要能把一段 KV 复制到另一个序列**（分支、beam search、多路采样）。

**要求三：可移位。** **上下文滑窗功能要求把整个序列的位置往前挪**——**这意味着物理位置也要跟着挪，或者要有一个「偏移量」**。

**要求四：分层。** **每层有独立的 KV（因为每层的 K/V 维度不同、语义不同）**。

**要求五：可写可读，且能被 GPU kernel 高效访问。** **注意力 kernel 要能按「位置」索引到 K/V**。

**这五个要求的交汇点，就是「单元格（cell）」这个抽象**。

**llama.cpp 的核心思路是「**逻辑位置（位置 + 序列）→ 物理单元格**」的映射表**。

## 怎么实现的

**`llama_kv_cache` 结构定义在 `src/llama-kv-cache.h`（508 行）**，**实现在 `src/llama-kv-cache.cpp`（3254 行）**。

**从方法清单能看出它的能力边界**：

- **`init_batch` / `init_full` / `init_update` / `apply`**：**实现统一记忆接口**（见 [e01](e01-memory-abstraction.md)）；
- **`find_slot`**：**找位置**——**「给这个序列的这个位置分配一个单元格」**；
- **`cpy_k` / `cpy_v`**：**复制 K 或 V**——**注意分成两个函数**，**因为 K 和 V 的物理布局不同**（K 通常有 RoPE 旋转，V 没有）；
- **`get_k` / `get_v` / `get_k_rot` / `get_v_rot`**：**取 K/V 视图**——**`_rot` 版本是「未旋转的原始 K」**（RoPE 是在注意力里施加的，存储时是原始值）；
- **`get_k_scale` / `get_v_scale`**：**取量化 scale**；
- **`get_k_storage` / `get_cells`**：**取存储视图与单元格表**；
- **`build_graph_shift` / `build_input_k_idxs` / `build_input_v_idxs`**：**为计算图构造「移位输入」「K 索引」「V 索引」**；
- **`get_has_shift` / `get_can_shift`**：**能力查询**；
- **`is_contiguous`**：**「这段是不是连续的」**——**优化用的**；
- **`get_n_kv` / `get_n_kv_rows` / `get_n_kv_slices` / `get_n_seq_max` / `get_n_stream`**：**规模查询**。

**「K 与 V 分成两套函数」这条线贯穿整个实现**：**`cpy_k` / `cpy_v` / `get_k` / `get_v` / `get_k_rot` / `get_v_rot` / `get_k_scale` / `get_v_scale` / `build_input_k_idxs` / `build_input_v_idxs`**。

**为什么？** **因为 K 要施加 RoPE 而 V 不施加**。**「存储的原始值」与「计算时的值」不同**——**这与 sglang 的 `llm_graph_input_k_shift` 是同一类问题**。

**「单元格」的核心结构从方法名可以推断**：`pool_idxs_data` / `pool_mask_data` / `pool_pos_data` 是**三个平行的数组**——**分别是「池内下标」「掩码」「位置」**。

**这三个数组构成了一张「逻辑位置 → 物理槽位」的表**：

- **`pool_idxs_data[i]`**：第 i 个逻辑条目对应池里的哪个物理槽；
- **`pool_mask_data[i]`**：这个条目是否有效（被删除的置为无效）；
- **`pool_pos_data[i]`**：这个条目对应的逻辑位置。

**「三个数组分开存而不是一个结构体数组」是性能考虑**——**因为查询时通常只需要其中一个**（比如算位置只需要 `pool_pos_data`），**分开存能让 CPU 的 cache line 只装需要的数据**。

**「掩码与下标分开」是一个值得注意的设计**。**如果掩码是「下标为 -1 表示无效」，那每次查都要先判下标再判掩码**；**分开存则可以先用一个位图快速筛掉无效条目**。

**`llama_kv_cache_context` 是「单次处理的上下文」**——**它持有「这一批的映射快照」**。

**「快照」这个词很关键**：**`init_batch` 计算出映射后，把它存进 context，`apply()` 才真正提交**——**这正是 [e01](e01-memory-abstraction.md) 里「apply 是唯一修改点」的具体实现**。

**「`build_input_k_idxs` / `build_input_v_idxs` 把索引做成计算图的输入张量」**——**这是关键的一步**：**GPU kernel 需要一个「位置 → 物理槽」的索引张量**，**而这个张量是在 CPU 上算好的**。**「CPU 算索引、GPU 按索引用」是所有分页注意力实现的核心套路**。

**「`build_graph_shift`」是「为移位操作构造计算图」**——**移位不是 memcpy，而是「做一个 gather 操作」**：**新位置 i 的 K = 旧位置 i + shift 的 K**。**用计算图表达移位，比在 CPU 上真的搬数据快得多**——**因为 GPU 的 gather 是并行的**。

**`args_set_input_attn_mask` 与 `set_input_attn_mask_impl` 是「注意力掩码」**——**在滑窗 / 分段注意力里，某些位置要被屏蔽**。

**`ggml_gen_hadamard` 出现在文件里**——**Hadamard 变换是「把所有注意力头的结果合并」的技术**（用于 MLA 或 GQA 的某些变体）。

**`get_stream` 与 `n_stream` 说明「同一个 KV cache 可以有多个流」**——**「流」是 llama.cpp 里「一条独立的生成路径」的概念**（对应不同采样分支）。**这是 llama.cpp 与 PyTorch 引擎的一个显著差异**：**PyTorch 引擎里「多路采样」是批处理的维度，llama.cpp 里是「流」**。

## 关键取舍

**源码事实：** `llama_kv_cache` 定义在 `src/llama-kv-cache.h`（508 行），实现在 `src/llama-kv-cache.cpp`（3254 行）。

**源码事实：** 方法集含 `init_batch` / `init_full` / `init_update` / `apply` / `apply_ubatch` / `find_slot` / `cpy_k` / `cpy_v` / `get_k` / `get_v` / `get_k_rot` / `get_v_rot` / `get_k_scale` / `get_v_scale` / `get_k_storage` / `get_cells` / `build_graph_shift` / `build_input_k_idxs` / `build_input_v_idxs` / `get_can_shift` / `get_has_shift` / `is_contiguous` / `get_n_kv` / `get_n_kv_rows` / `get_n_kv_slices` / `get_n_seq_max` / `get_n_stream` / `get_stream` / `get_prev_tokens` / `get_layer_ids` / `get_size`。

**源码事实：** 实现文件内含 `pool_idxs_data` / `pool_mask_data` / `pool_pos_data` / `seq_pools` / `args_set_input_attn_mask` / `set_input_attn_mask_impl` / `llm_graph_input_k_shift` / `ggml_gen_hadamard` / `ggml_rope_ext_inplace` / `ggml_set_rows` / `ggml_view_4d` / `ggml_cpy`。

**架构推论：** 「三个平行数组」是**「为不同查询模式分离存储」**的经典手法。**「位置查询」「有效性查询」「物理寻址」是三种不同的访问模式**——**合成一个结构体会让每次访问都加载不需要的字段**。**主核的 buffer pool 用「页帧描述符数组 + 位图」也是同一思路**。

**架构推论：** 「掩码与下标分离」是为了**「能用位运算快速筛掉无效条目」**。**KV cache 里被删除的条目（`seq_rm` 之后）必须被跳过**——**如果只有下标，每次都要判 `-1`**。**「有效性单独用位图表示」是索引结构的标准优化**。

**架构推论：** 「移位用 gather 计算图表达」是**「用并行计算替代串行搬移」**的典范。**一次上下文滑窗可能要搬几 MB 的 KV**——**用 CPU 的 memcpy 是纯带宽受限；用 GPU 的 gather 是算力受限但快得多**。**「把数据搬移变成一次计算」是 GPU 时代的通用优化思路**。

**架构推论：** 「K 与 V 分成两套」源于**「RoPE 施加时机不同」**。**K 存原始值、在注意力里旋转；V 从不旋转**——**这意味着「存储层」与「计算层」对 K 的理解不同**。**这与 sglang 的「kv cache 存的是旋转前的 K」是同一约定**。

**架构推论：** 「索引张量由 CPU 算好再送进 GPU」是**「CPU 做控制、GPU 做数据」**的分工。**GPU 不擅长做「间接寻址的元数据运算」，CPU 擅长**——**所以元数据在 CPU 算，张量在 GPU 算**。**这与主核的「查询计划在 CPU 算、执行在存储引擎算」完全同构**。

**架构推论：** 「多流（`n_stream`）是独立于批的维度」揭示了**「llama.cpp 的批不是请求批」**。**PyTorch 引擎的批是「多个请求」，llama.cpp 的批是「一次前向要算的 token 集合」，而多流是「同一批 token 的多个采样分支」**。**这个概念差异是理解 llama.cpp 与 vllm 差异的关键**。

对 agent 工程最直接的价值有五条。其一，**「三个平行数组」**：agent 的索引表若查询模式多样，应按访问模式分离存储。其二，**「有效性用位图」**：agent 的失效条目筛选该用位运算而非判空。其三，**「移位用 gather 表达」**：agent 的上下文滑窗若在 GPU 上，应写成 gather 而非 memcpy。其四，**「CPU 算索引、GPU 算数据」**：agent 的自定义 kernel 索引都该在 CPU 侧准备好。其五，**「批的语义要分清」**：agent 若同时支持「多请求批」与「多分支采样」，**两者是不同的维度**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llama-kv-cache.h` | `llama_kv_cache` | KV 缓存主体结构 |
| `src/llama-kv-cache.h` | `llama_kv_cache_context` | 单次处理的映射快照 |
| `src/llama-kv-cache.cpp` | `llama_kv_cache::find_slot` | 为逻辑位置分配物理单元格 |
| `src/llama-kv-cache.cpp` | `llama_kv_cache::cpy_k` / `cpy_v` | 复制 K / V（两套，布局不同） |
| `src/llama-kv-cache.cpp` | `llama_kv_cache::get_k` / `get_v` | 取 K / V 视图 |
| `src/llama-kv-cache.cpp` | `llama_kv_cache::get_k_rot` / `get_v_rot` | 取未旋转的原始 K / V |
| `src/llama-kv-cache.cpp` | `llama_kv_cache::build_graph_shift` | 用计算图表达移位 |
| `src/llama-kv-cache.cpp` | `llama_kv_cache::build_input_k_idxs` / `build_input_v_idxs` | 构造 GPU 用的索引张量 |
| `src/llama-kv-cache.cpp` | `llama_kv_cache::pool_idxs_data` | 池内物理下标表 |
| `src/llama-kv-cache.cpp` | `llama_kv_cache::pool_mask_data` | 条目有效性掩码 |
| `src/llama-kv-cache.cpp` | `llama_kv_cache::pool_pos_data` | 条目对应的逻辑位置 |
| `src/llama-kv-cache.cpp` | `llama_kv_cache::get_can_shift` / `get_has_shift` | 移位能力查询 |
| `src/llama-kv-cache.cpp` | `set_input_attn_mask_impl` | 注意力掩码设置 |

## 参考

- [llama.cpp 源码仓库](https://github.com/ggml-org/llama.cpp)
- [llama.cpp 源码：src/llama-kv-cache.h](https://github.com/ggml-org/llama.cpp/blob/master/src/llama-kv-cache.h)
- [llama.cpp 源码：src/llama-kv-cache.cpp](https://github.com/ggml-org/llama.cpp/blob/master/src/llama-kv-cache.cpp)
- [vLLM 的 PagedAttention 论文（arXiv:2309.01180）](https://arxiv.org/abs/2309.01180)

## 与主核 / AI 的关系

llama.cpp 的 KV 缓存实现与主核（多模态数据库内核）在「**逻辑位置 → 物理槽位的映射**」这个问题上是同一件事，**而且两边面对的约束几乎一模一样**——**这也是本组最能说明「数据库与推理引擎共享同一批底层问题」的对照**。

**「逻辑位置 → 物理槽位」在主核里就是「页号 → 页帧号」。** **PostgreSQL 的 buffer manager 里有一张 `BufferTag`（文件号 + 块号）到 `Buffer`（页帧）的哈希表**；**llama.cpp 的 `pool_idxs_data` 是同一张表，只是用数组而非哈希表实现**。**「为什么用数组不用哈希表」是两边的一个共同决策**——**因为逻辑位置通常是密集有序的，数组的 O(1) 寻址比哈希表更快、缓存更友好**。

**「逻辑位置」这个概念在两边都带「序列 / 事务」维度。** **PostgreSQL 的块号是「文件内偏移」，而同一个块在不同事务的不同快照里内容不同**——**所以它的「逻辑位置」实际上是「快照 + 块号」**；**llama.cpp 的逻辑位置是「序列 ID + 位置」**。**两边都要回答「同一个逻辑位置在不同时刻可能是不同的物理内容」**。

**「掩码与下标分离」在主核里精确对应 PostgreSQL 的「页内行有效位（line pointer）」。** **PostgreSQL 的页里有一个 `ItemIdData` 数组，每个 4 字节，记录「这一行有没有用、是给谁用的、偏移在哪」**——**这与 llama.cpp 的「下标 + 掩码 + 位置」三数组是同一设计**。**「槽位表」是所有定长记录存储的通用结构**。

**「移位用 gather 表达」在主核里对应「页内行的物理搬移 vs 逻辑重编号」。** **PostgreSQL 的 `VACUUM FULL` 要重写整张表（物理搬移），而普通 `VACUUM` 只标记空槽位（逻辑重编号）**——**llama.cpp 的 `build_graph_shift` 是第三种：用并行 gather 搬移**。**三种做法的取舍是「搬移代价 vs 索引维护代价 vs 实现复杂度」**。

**「CPU 算索引、GPU 算数据」在主核里就是「查询计划在 CPU、执行在存储引擎」的分层。** **PostgreSQL 的执行器从索引拿到页号后，仍要通过 `ReadBuffer` 在 buffer pool 里翻译成页帧**——**这一步在 CPU 上**。**llama.cpp 的 `build_input_k_idxs` 是同一件事，只是它在 GPU 前置。** **两边都是「元数据运算交给 CPU」**。

**「多流是独立于批的维度」在主核里对应「一个查询可以有多条执行路径（并行 worker）」。** **但两者的差别很本质**：**PostgreSQL 的多个 worker 是「同一逻辑结果的不同分片」，llama.cpp 的多个流是「不同的候选答案」**。**「分片 vs 分支」是两种正交的多样性**——**主核若要做「并行探索多条计划」，那属于优化器范畴而非执行器范畴**。

**而有一处 llama.cpp 领先于数据库：**「KV 的复制（`cpy_k` / `cpy_v`）」在数据库里几乎没有直接对应**。**PostgreSQL 的页复制有 `pg_copy_file`（整文件级）与 `buf_copy`（页内行级），但没有「把一段页内容复制到另一个逻辑位置」的语义**——**因为数据库的数据是事实，不是「可分叉的中间状态」**。**推理的 KV 是「可分叉的中间状态」，这是 agent 场景（多候选并行评估）会大量用到的能力**。

对 agent 工程最直接的价值有五条。其一，**「逻辑位置到物理槽位的映射表」**：agent 的会话上下文存储必须有这个映射，否则无法回收与复用。其二，**「槽位表用数组而非哈希表」**：agent 的会话位置通常密集有序。其三，**「掩码与下标分离」**：agent 的失效条目筛选该用位运算。其四，**「移位用 gather 表达」**：agent 的上下文滑窗若在 GPU 上应写成 gather。其五，**「复制一段中间状态」**：agent 的多候选并行评估需要「复制前缀到多个分支」的能力，**这是数据库没有的能力**。
