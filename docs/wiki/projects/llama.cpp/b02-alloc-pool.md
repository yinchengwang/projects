---
project: llama.cpp
feature: alloc-pool
title: 内存分配与回收
page_type: feature
schema_version: 1
refs:
  - path: ggml/src/ggml-alloc.c
    symbols: [ggml_backend_alloc_ctx_tensors, ggml_dyn_tallocr, ggml_tallocr]
  - path: ggml/src/ggml-alloc.c
    symbols: [ggml_gallocr_new]
---

# 内存分配与回收

## 一句话职责

给计算图里的张量分配内存：静态分配、动态分配、图分配三种策略，以及「算完就还回去」的复用机制。

## 机制是什么

**因为 ggml 是「先建图后执行」，所有中间张量的内存必须同时存在**——**这让内存管理成了 ggml 的核心问题**。

**但内存需求是变化的**：

- **图的结构变了**（prompt 长度不同 → 批大小不同 → 中间张量大小不同）；
- **图的形状变了**（`n_kv` 变了 → 某些张量要重新分配）；
- **同一个图反复执行**（每次 decode 的图形状相同，但每次都要一份中间缓冲）。

**三种分配策略对应三种需求**。

**第一种是「静态分配」**——**在图构造时一次性分配所有张量**。**优点是简单、地址固定；缺点是「图的形状一变就全废」**。

**第二种是「动态分配」**——**在运行时按需分配、释放**。**优点是灵活；缺点是每次分配都有开销、且碎片化**。

**第三种是「图分配」**——**专门为「同一个图反复执行」设计的**。**它的核心洞察是**：

> **一次前向里，中间张量的生命周期是明确的——「算完就可以扔」。**
> **所以完全可以复用同一块内存。**

**这就像「栈」**——**后进先出，天然适合「逐层计算、逐层丢弃」的模式**。

## 怎么实现的

**`ggml_tallocr` 是「张量分配器」**——**最基础的那个，「在指定的 buffer 里给张量分配空间」**。

**`ggml_dyn_tallocr` 是「动态分配器」**——**它管的是「多个 buffer（chunk）」**：

```c
struct ggml_dyn_tallocr {
    size_t alignment;
    size_t max_chunk_size;
    struct tallocr_chunk * chunks[GGML_VBUFFER_MAX_CHUNKS];
    int n_chunks;

#ifdef GGML_ALLOCATOR_DEBUG
    struct {
        const struct ggml_tensor * tensor;
        struct buffer_address addr;
    } allocated_tensors[1024];
#endif
};
```

**几个设计点**：

- **`chunks[]` 是一个固定大小的数组**（`GGML_VBUFFER_MAX_CHUNKS`）——**「分配器本身不动态增长」**；
- **`max_chunk_size`**：**单个 chunk 的上限**——**超过就新开一个 chunk**；
- **`GGML_ALLOCATOR_DEBUG` 下的 `allocated_tensors[1024]`**——**调试模式记录所有分配**。**「调试模式用编译期开关而不是运行时标志」——因为它有内存开销**。

**「空闲块的管理」是最值得看的部分**：

```c
static void ggml_dyn_tallocr_insert_block(struct tallocr_chunk * chunk, size_t offset, size_t size) {
    GGML_ASSERT(chunk->n_free_blocks < MAX_FREE_BLOCKS && "out of free blocks");
    // insert the new block in the correct position to keep the array sorted by address (to make merging blocks faster)
    int insert_pos = 0;
    while (insert_pos < chunk->n_free_blocks && chunk->free_blocks[insert_pos].offset < offset) {
        insert_pos++;
    }
    ...
}
```

**注释写得很清楚：「按地址排序插入，这样合并相邻空闲块更快」**。

**「空闲块按地址排序」是内存分配器的经典设计**——**因为「相邻的两个空闲块可以合并」**（当中间的块被释放后，两侧的空闲区应该连成一片）。**如果空闲块乱序，合并就要两两检查；有序则只需检查邻居**。

**插入是「找位置后逐个后移」**——**O(n) 的插入**。**这在自由块数量不多时是划算的**（一个 chunk 里的块数通常不多）。

**`ggml_dyn_tallocr_remove_block` 是「删除并后移」**——**同样是 O(n)**。

**「`free_blocks` 是一个定长数组（`MAX_FREE_BLOCKS`）」**——**而且插入时用 `GGML_ASSERT` 检查满了**。**「定长数组 + 断言」而不是动态数组**——**避免分配器自己要分配内存（递归问题）**。**这是所有内存分配器必须回避的递归**。

**`ggml_backend_alloc_ctx_tensors` 是「给一个 ggml_context 里的所有张量分配内存」**——**这是「静态分配」的入口**。

**`ggml_gallocr_new` 是「图分配器」的构造**——**它对应 `ggml_gallocr_t` 类型**。

**图分配器的工作方式**：

1. **第一次遇到某个张量时，为它分配空间**；
2. **记录「这个空间是为谁分配的」**；
3. **当这个张量的生命周期结束时（计算图推进到它之后），空间被回收**；
4. **下一个需要空间的张量复用它**。

**关键在于「生命周期结束」的判定**——**在 ggml 里，图是「拓扑有序」的**，**一个节点的输入全部算完后，它的输出就没人要了**。

**这与主核的 buffer pool 有本质区别**——**PostgreSQL 的 buffer 是「长期驻留、按需换出」的；ggml 的图分配器是「用完立刻还」的**。**「临时缓冲」与「常驻缓冲」的分离，是主核该向 ggml 学的**。

**「`ggml_gallocr` 有「`ggml_dyn_tallocr` 的多个实例」——**因为图的不同部分可能在不同的设备上（见 [b01](b01-backend-sched.md) 的多后端切分）**，**每个后端一个分配器**。

## 关键取舍

**源码事实：** `ggml/src/ggml-alloc.c` 共 1171 行；`ggml_tallocr` 与 `ggml_dyn_tallocr` 为核心分配器；`ggml_dyn_tallocr` 含 `alignment` / `max_chunk_size` / `chunks[GGML_VBUFFER_MAX_CHUNKS]` / `n_chunks`，以及 `GGML_ALLOCATOR_DEBUG` 下的 `allocated_tensors[1024]`。

**源码事实：** `ggml_dyn_tallocr_insert_block` 的注释写「insert the new block in the correct position to keep the array sorted by address (to make merging blocks faster)」，插入为 O(n) 后移，容量检查用 `GGML_ASSERT(chunk->n_free_blocks < MAX_FREE_BLOCKS)`；`ggml_dyn_tallocr_remove_block` 为 O(n) 左移。

**源码事实：** 公共入口含 `ggml_backend_alloc_ctx_tensors`（静态分配）与 `ggml_gallocr_new`（图分配器构造）。

**架构推论：** 「空闲块按地址排序以加速合并」是**「数据结构布局服务于高频操作」**的经典优化。**合并相邻空闲块是「减少碎片」的主要手段**，**而合并的效率取决于「相邻块能否快速找到」**。**主核的 buffer pool 也需要处理同样的问题**——**PostgreSQL 的 buffer 是固定槽位所以不需要合并，但它的 hash 表删除与合并有类似的开销**。

**架构推论：** 「定长空闲块数组 + 断言」回避了**「分配器自己需要分配内存」的递归问题**。**这是一个所有分配器都必须面对的约束**——**主核的 buffer pool 也要处理（它有独立的元数据段）**。

**架构推论：** 「图分配器 = 栈式复用」是**「中间结果的生命周期天然适合后进先出」**的利用。**Transformer 的计算是逐层的，每层算完上一层的输出就没用了**——**这正是栈的形状**。**主核的向量化执行也有同样的机会**——**「中间物化的向量块能不能立刻复用」是向量化执行器的关键优化点**。

**架构推论：** 「调试用编译期开关」是**「诊断开销应该可完全消除」**的思路。**PostgreSQL 也有同类开关**（`CLOBBER` / `VERBOSITY`），**但那些是运行时可调的**。**ggml 的选择是「调试时多编译一份」**——**编译期开关让运行时代码路径完全没有额外分支**。

**架构推论：** 「多后端各一个分配器」说明**「内存布局与设备绑定」**。**CPU 上的张量不能放在 GPU 的显存里**——**所以每个后端有自己的 chunk 序列**。

**架构推论：** 「图分配器是「按需分配」而非「预留」」是一个**「峰值内存优化」**的关键。**如果一次性按最坏情况预留，峰值内存会很高**；**按需分配则「实际用多少占多少」**。**这与 PostgreSQL 的 `shared_buffers` 固定大小 + `huge_pages` 策略是两种哲学**——**数据库要稳定的内存基线，推理要灵活的峰值控制**。

对 agent 工程最直接的价值有五条。其一，**「空闲块按地址排序以加速合并」**：agent 的内存池该按地址组织空闲块。其二，**「定长数组 + 断言回避递归」**：agent 的分配器不能自己分配内存。其三，**「图分配器 = 栈式复用」**：agent 的分层计算该用「算完即还」的复用。其四，**「按需分配而非预留」**：agent 的显存峰值要可控。其五，**「调试用编译期开关」**：agent 的诊断开关不该留在生产路径上。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ggml/src/ggml-alloc.c` | `ggml_tallocr` | 基础张量分配器 |
| `ggml/src/ggml-alloc.c` | `ggml_dyn_tallocr` | 动态分配器（管多个 chunk） |
| `ggml/src/ggml-alloc.c` | `ggml_dyn_tallocr_insert_block` | 空闲块按地址有序插入 |
| `ggml/src/ggml-alloc.c` | `ggml_dyn_tallocr_remove_block` | 空闲块删除 |
| `ggml/src/ggml-alloc.c` | `ggml_dyn_tallocr_new_chunk` | 新建内存块 |
| `ggml/src/ggml-alloc.c` | `ggml_backend_alloc_ctx_tensors` | 静态分配：给 context 里所有张量分配 |
| `ggml/src/ggml-alloc.c` | `ggml_gallocr_new` | 图分配器构造 |
| `ggml/src/ggml-alloc.c` | `tallocr_chunk` / `free_block` / `buffer_address` | 块、空闲块与地址结构 |

## 参考

- [llama.cpp 源码仓库](https://github.com/ggml-org/llama.cpp)
- [llama.cpp 源码：ggml/src/ggml-alloc.c](https://github.com/ggml-org/llama.cpp/blob/master/ggml/src/ggml-alloc.c)
- [llama.cpp 源码：ggml/include/ggml-alloc.h](https://github.com/ggml-org/llama.cpp/blob/master/ggml/include/ggml-alloc.h)
- [GGML 内存分配说明](https://github.com/ggml-org/ggml)

## 与主核 / AI 的关系

llama.cpp 的内存分配与主核（多模态数据库内核）在「**一块有限的内存要怎么分给长短不一的请求**」这个问题上完全同构——**而两边的答案截然不同，这个对比恰恰说明了「两种系统的心智模型」。**

**「图分配器（栈式复用）」对应主核的「临时物化缓冲」。** **PostgreSQL 的 `EXPLAIN ANALYZE` 会记录中间结果；`sort` / `hash` 算子会在工作内存里物化中间数据**——**这些缓冲在算子结束时就可以还回去**。**主核的 `work_mem` 就是这类缓冲的总量限制**。**llama.cpp 的图分配器是同一思想的极致版本——「每个中间张量的缓冲，算完立刻给下一个用」**。

**「按需分配而非预留」在主核里有非常不同的答案：PostgreSQL 是「固定大小的共享内存池」。** **PG 的 `shared_buffers` 启动时就分配好（通常 128MB 到数 GB），之后所有 backend 都从这块固定内存里取页**。**这与 ggml 的「按需增长」形成鲜明对照**。

**「固定池 vs 按需池」这个差异的根源是「工作负载的可预测性」**：

- **数据库的工作负载相对稳定**（同样的查询模式，同样的页访问分布），**固定池能提供稳定的性能与可预测的运维**；
- **推理的工作负载波动大**（batch 大小、prompt 长度、模型大小都在变），**固定池要么浪费要么不够**。

**「空闲块按地址排序以加速合并」在主核里有精确对应。** **PostgreSQL 的 `bufmgr.c` 里有一个 `BufferTag` 的哈希表**，**删除一个 buffer 时要从哈希表里摘掉它**；**而「相邻页能否合并」在数据库里不重要**（**因为页是固定大小、槽位固定的**）。

**这个差别揭示了一个本质区分：「固定槽位」与「变长块」。** **llama.cpp 的中间张量是变长的**（不同算子的输出大小不同），**所以需要空闲块管理**；**数据库的页是定长的**，**所以不需要**。**「要不要做空闲块管理，取决于分配单元是否变长」**——**主核的多模态大字段是变长的，那一层可能需要**。

**「定长数组 + 断言回避递归」在主核里有直接对应。** **PostgreSQL 的共享内存段是启动时一次分配好的**——**它的元数据（buffer 描述符数组、哈希表）都在那块共享内存里，运行时绝不 malloc**。**这是同一个约束的两种解**。

**「编译期调试开关」在主核里是运行时可调的 `CLOBBER` / `VERBOSITY`。** **但主核的 `engine/db/` 也有编译期断言（`-Werror`）与独立的门禁脚本**——**「诊断能力应该分层：编译期的诊断不进生产二进制，运行时的诊断可调但有开销」**。

**「多后端各一个分配器」对应主核的「每种存储引擎有自己的页布局」。** **PostgreSQL 里不同访问方法（AM）有不同的页内布局**（btree 的页有元数据、gist 的页有压缩结构、heap 的页有行指针）——**每种都要按自己的对齐要求分配**。

**而有一处 ggml 领先于传统数据库：「图分配器的自动复用」。** **PostgreSQL 的排序与哈希算子会物化中间结果到临时文件或工作内存，**但没有「按生命周期自动复用同一块缓冲」的通用机制**——**每个算子自己管自己的临时缓冲**。**ggml 的图分配器把这个能力下沉到了框架层**——**「任何算子都自动获得缓冲复用」**。

对 agent 工程最直接的价值有五条。其一，**「空闲块按地址排序以加速合并」**：agent 的内存池该按地址组织空闲块。其二，**「定长数组 + 断言回避递归」**：agent 的分配器不能自己分配内存。其三，**「图分配器 = 栈式复用」**：agent 的分层计算该用「算完即还」的复用。其四，**「按需分配而非预留」**：agent 的显存峰值要可控。其五，**「固定池 vs 按需池取决于负载可预测性」**：agent 的服务要按「负载波动大」来设计内存策略。
