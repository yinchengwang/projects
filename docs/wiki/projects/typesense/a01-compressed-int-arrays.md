---
project: typesense
feature: compressed-int-arrays
title: 位压缩整数数组与有序集合
page_type: feature
schema_version: 1
refs:
  - path: include/array_base.h
    symbols: [array_base, required_bits, METADATA_OVERHEAD, FOR_GROWTH_FACTOR, uncompress]
  - path: include/array.h
    symbols: [array, unsorted_append_size_required, append, insert, remove_index]
  - path: include/sorted_array.h
    symbols: [sorted_array, sorted_append_size_required, binary_search_indices, numFoundOf, remove_values, lower_bound_search_bits]
  - path: src/sorted_array.cpp
    symbols: [append, indexOf, numFoundOf, lower_bound_search]
---
## 一句话职责

把「一串文档号」和「一串词位置」压成尽量少的字节，同时保住三种访问方式：按序号取值、按值查序号、按值域做归并交集 —— 这是 Typesense 全部倒排表的物理底座。

## 机制是什么

Typesense 的内存索引里最小、最频繁的对象不是树也不是哈希表，而是「有序的非负 32 位整数序列」。每个词项对应一个文档号序列，每个文档号又对应一个词位置序列，facet 与过滤同样落在整数集合上。这类序列的特点是**值域窄、长度不一、几乎不做随机写**，所以 Typesense 没有用 `std::vector<uint32_t>`，而是外包给 libfor（`cmake/For.cmake` 固定 commit `49611808d08d4e47116aa2a3ddcabeb418f405f7`，从 `cruppstahl/libfor` 下载源码就地 `make`），自己做三层封装：

**`array_base` 是布局与元数据的持有者。** 它只存 `uint8_t* in`、`size_bytes`（已分配）、`length_bytes`（实际占用）、`length`、`min`、`max`。头文件里三个常量定死了全部尺寸算术：`METADATA_OVERHEAD = 5` 是头部开销（4 字节基数 + 1 字节位宽），`FOR_ELE_SIZE = sizeof(uint32_t)` 是增长时预留下的落点余量，`FOR_GROWTH_FACTOR = 1.3` 是唯一的扩容倍率。`required_bits(v)` 用 `32 - __builtin_clz(v)` 算出一个值需要多少位；构造函数按 `METADATA_OVERHEAD + n * 4` 预分配并清零，也就是「先按不压缩的上界要内存，写的时候再按实际值域压」。

**`array` 是无序数组。** 语义上它是「追加型」：`append` 只往尾部压，`indexOf` 走 `for_linear_search` 线性扫，`at` 走 `for_select` 按位取值。它不维护有序性，也不为查找做任何加速 —— 它的用途是存「同一个文档里某个词出现的所有位置」，这类序列极短（个位数到几十），线性扫描比维护有序更划算。

**`sorted_array` 是有序集合。** 文档号必须递增，因为倒排表的交集是「多路归并推进」：每个迭代器停在某个文档号上，比较大小后推进最小的那个。`sorted_array` 因此提供 `lower_bound_search`（返回第一个不小于目标的下标）、`indexOf`、`contains`、`numFoundOf`、`remove_values`，以及一个按「两个数组」做递归二分的 `binary_search_indices` —— 当要在一批已排序的查询值里找各自下标时，用一次分治把整批查完，而不是对每个值各做一次二分。

**压缩的代价被显式建模。** 两个子类各有一个 `*_append_size_required` 函数：`array::unsorted_append_size_required` 与 `sorted_array::sorted_append_size_required`。它们都先把 `min`/`max` 与待插入值合并出新的值域，算出新的位宽 `bnew = required_bits(M - m)`，再用 `for_compressed_size_bits(new_length, bnew)` 问 libfor「这么长、这么宽，压缩后要多少字节」，最后加上 `METADATA_OVERHEAD + 4`。也就是说**每次追加前都能准确知道会不会溢出、要扩到多大**，扩容是一次 `realloc`，不是反复试探。

**值域是全局量。** `min` / `max` 属于整个数组而不是某个元素。这一条推论很强：只要插入一个落在 `[min,max]` 之外的值，整个序列的位宽就得变，所有元素都得重新编码。Typesense 的应对是把「会破坏值域」的操作与「不会破坏」的操作分开两条路径，这也是两个子类实现差异的根源。

## 怎么实现的

**无序路径是纯追加。** `array::append` 先算 `unsorted_append_size_required(value, length+1)`；若 `size_required + FOR_ELE_SIZE > size_bytes` 就按 `size_required * FOR_GROWTH_FACTOR` 扩容，失败直接 `abort()`（这里没有错误返回通道 —— 内存不足被当成不可恢复）。随后 `for_append_unsorted` 就地追加，返回新的 `length_bytes`，`0` 也视为失败并 `abort()`，最后更新 `min`/`max` 与 `length`。整条路径没有解压、没有重排。

**有序路径按「是否破坏值域」分流。** `sorted_array::append` 的判据是 `value < max`：成立说明新值落在值域内部，位宽不变但顺序被打乱，只能走慢路径 —— `uncompress(length+1)` 全量解压、`for_lower_bound_search` 找插入点、把尾部元素整体后移一位、再 `load()` 重新压缩。不成立说明新值是当前最大值（或更大），直接 `for_append_sorted` 追加，`min`/`max` 就地更新，返回 `length-1`。这里有个容易忽略的细节：**返回值是元素在新序列里的下标**，因为调用方（倒排块的 `offset_index`）需要知道「刚追加的文档号排第几位」才能回填偏移。

**`load()` 是重构入口。** 两个子类的 `load` 都做同一件事：丢掉旧缓冲，按 `required_bits(max-min)` 与目标长度算出上界并 `malloc`，再调 `for_compress_sorted` / `for_compress_unsorted` 一次性编码。`sorted_array::load` 先把 `min` 取首元素、`max` 取末元素（长度大于 1 时），这让「排序后重新装载」不需要额外传值域。删除、插入、块分裂全都汇总到这两条 `load` 上，所以「压缩格式」这件事在类外只有 libfor 知道。

**随机访问靠头部两个字段。** `at()` 是 `for_select(in, index)`，libfor 需要知道基数与位宽才能定位到第 index 个元素的比特位置。`sorted_array` 自己解头部的代码把布局写明了：`base = *(uint32_t *)(in + 0)`、`bits = *(in + 4)`，真正的数据从 `in + METADATA_OVERHEAD` 开始。所以 `METADATA_OVERHEAD = 5` 不是随手取的值，它就是 `sizeof(uint32_t) + sizeof(uint8_t)`。批量查找 `indexOf(values, values_len, indices)` 先对第一个查询值二分定位 `low_index`，再逐步收紧上下界把整批查完 —— 前提是查询值本身已排序。

**删除是重编码。** 没有「墓碑」这一层：`array::remove_index(start,end)` 解压、跳过区间复制其余元素、重算 `min`/`max`（先重置为 `UINT32_MAX` 与 `UINT32_MIN` 再扫一遍）、重新压缩；`sorted_array::remove_values` 同理。这在「倒排块里删一个文档号」时是可以接受的成本，因为块只有 256 个元素；但如果一个块里要删一半，反复重编码就退化了 —— 这也是为什么块层要做相邻块合并而不是原地删。

**空序列的边界被单独处理。** `sorted_array::contains` 与 `indexOf` 在 `length == 0` 时立即返回，`load` 在长度为 0 时把 `min` 置 0；`uncompress` 允许调用方传一个比实际长度更大的 `len`，取两者较大值分配 —— 这样「先解压再追加」不必自己算容量。

## 关键取舍

**源码事实：** 压缩参数由 `METADATA_OVERHEAD`、`FOR_GROWTH_FACTOR = 1.3`、`FOR_ELE_SIZE = sizeof(uint32_t)` 三个宏定死，没有任何按数据分布的动态选择；扩容只发生在 `append` 路径，且失败时 `abort()` 而不是返回错误。**源码事实：** `array::insert` 的下标检查是 `if(index >= length) return false;`，即只能插在已存在元素之间，无法用 `insert` 追加到尾部（追加必须走 `append`）。**源码事实：** `sorted_array::append` 用 `value < max` 判断走慢路径，等值情况（`value == max`）走快路径，所以重复值会以「追加在 max 之后」的方式进入序列，`max` 保持不变。**源码事实：** 删除不做墓碑，`remove_index` / `remove_values` 都整段重编码，且会重扫一遍重算 `min`/`max`。**源码事实：** `binary_search_indices` 是递归形态，两路递归都传 `low_vindex, pivot_vindex-1` 与 `pivot_vindex+1, high_vindex`，不满足条件就整枝返回，靠「区间不交」剪枝。

**架构推论：** 把「整数序列」做成独立的三层（元数据 / 无序 / 有序）而不是一律用 `vector`，换来的是倒排表内存占用与块内线性扫描的双重收益 —— 一个 256 元素的块，若文档号密集，压缩后可能只占原本的四分之一。代价是任何跨值域的写都变成 O(n) 重编码，因此**写入模式必须是「追加为主、删除成批」**。这条约束往上一路传导：块必须是定长的、更新必须走「加新号 + 删旧号」、删除必须能攒着一起做。

**架构推论：** 压缩位宽取的是 `max - min`，而不是每个元素各自的实际位宽。这对「文档号全局递增」的场景几乎无损（新文档号总是最大，值域单调扩张，位宽缓慢增长），但对「位置偏移」这类局部密集、跨文档又很分散的序列会浪费位数。Typesense 的绕法是把 position 按文档分段存在每个块的 `offsets` 里，块间互不影响。

**架构推论：** `abort()` 是这层的错误策略。倒排写入发生在后台线程与线程池里，若把「分配失败」当成可返回错误，一路上每一层都得处理；Typesense 直接选择「内存不足即进程死亡」，由外部重启 + 从 RocksDB 重放恢复。这是一条**把可用性让位给实现简洁性**的明确取舍。

**而有一处主核明显更强：页级的空间回收与变长记录的原地整理。** 主核 `engine/db/` 的 heap 表以页为单位管理记录，删除后由 `heap_compact` 做页内整理、由 freelist（`storage/freelist.c`）回收整页，空间能真正回到池子里且不要求「只追加」；而这里的压缩数组删除即整段重编码，既没有页级回收，也没有把「空隙」与「活跃数据」分开表达，长期高频更新的集合只能靠外部重建索引来压回体积。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/array_base.h` | `array_base` | 压缩序列的公共基类：缓冲、长度、字节数、值域上下界 |
| `include/array_base.h` | `METADATA_OVERHEAD` | 头部固定 5 字节 = 4 字节基数 + 1 字节位宽 |
| `include/array_base.h` | `FOR_GROWTH_FACTOR` | 唯一扩容倍率 1.3 |
| `include/array_base.h` | `required_bits` | `32 - __builtin_clz(v)`，算值域需要多少位 |
| `include/array_base.h` | `uncompress` | 解压到调用方可指定长度的新数组 |
| `include/array.h` | `array` | 无序序列：追加型，查找走线性扫描 |
| `include/array.h` | `unsorted_append_size_required` | 追加前的容量预判（合并新旧值域后问 libfor） |
| `include/array.h` | `insert` / `remove_index` | 中间插入（需 `index < length`）/ 区间删除后整段重编码 |
| `include/sorted_array.h` | `sorted_array` | 有序集合：倒排文档号与偏移索引的载体 |
| `include/sorted_array.h` | `sorted_append_size_required` | 有序追加的容量预判，与无序版只差压缩函数 |
| `include/sorted_array.h` | `lower_bound_search_bits` | 直接在压缩域上二分，不解压 |
| `include/sorted_array.h` | `binary_search_indices` | 一次分治批量定位多个查询值的下标 |
| `include/sorted_array.h` | `numFoundOf` / `remove_values` | 批量计数与批量删除，均按有序前提做归并 |
| `src/sorted_array.cpp` | `append` | `value < max` 走全量重编码，否则就地追加并返回新下标 |
| `src/sorted_array.cpp` | `indexOf` / `lower_bound_search` | 单个值与整批值的下标定位 |
| `src/sorted_array.cpp` | `load` | 首元素作 `min`、末元素作 `max`，一次性 `for_compress_sorted` |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)
- [libfor：Frame Of Reference 压缩库](https://github.com/cruppstahl/libfor)
- [ART 原始论文：The Adaptive Radix Tree](https://db.in.tum.de/~leis/papers/ART.pdf)
- [Lemire 的 SIMD 压缩与交集实现](https://github.com/lemire/SIMDCompressionAndIntersection)
- [Typesense 设计说明](https://github.com/typesense/typesense/blob/master/DESIGN.md)

## 与主核 / AI 的关系

主核 `engine/db/` 处理「一串整数」时走的是 B-tree 与 heap 页，整数是记录字段、由页面内的 slot 目录定位；Typesense 把整数序列本身当成一等存储对象，为它单独设计了压缩格式。两者对同一个问题给出了不同答案，这个差异对 agent 的记忆层设计很有参考价值。

**其一，值域单调性决定写放大。** 这里的压缩位宽取自 `max - min`，因此只有「新值总是最大值」的追加才便宜；一旦中间插入，就整段重编码。对照主核的 B-tree：页分裂与页合并同样重排数据，但键值对之外的页结构不变，且分裂只影响一页。对 agent 的启示：**记忆写入若按时间单调追加，就用「追加友好」的紧凑格式；若需要乱序更新，必须换结构而不是硬压**。

**其二，删除的三种表达方式。** 这里用「整段重编码」，主核的 heap 用「页内 compact + freelist 回收整页」，主核的 MVCC 用「版本可见性」把删除推迟到 vacuum。三种方式的成本曲线完全不同：重编码随长度线性涨、compact 随页内空槽涨、推迟删除随事务年龄涨。对 agent 的启示：**不要只问「怎么删」，要问「删除后空间什么时候真正可用」**。

**其三，错误策略要与执行位置匹配。** `append` 分配失败直接 `abort()`，因为它在后台索引线程里、没有可用的错误通道；主核的 pager 在写页失败时返回 `E_NOSPACE`，因为它在事务上下文里、必须能回滚。对 agent 的启示：**同一类故障在不同执行位置需要不同策略，先确定「谁有能力处理」再决定返回还是终止**。

**其四，头部的显式布局省掉一层抽象。** `base = *(uint32_t *)(in + 0)`、`bits = *(in + 4)`、数据从 `in + 5` 开始 —— 三个常量就能让随机访问不解压。对 agent 的启示：**给持久化结构写一个「固定头部」是最便宜的元数据方案**，它让「读元信息」不需要完整反序列化。

**其五，把外部库固定到一个 commit。** `cmake/For.cmake` 里 `FOR_VERSION` 是一个完整 40 位 SHA，不是版本号或 `main` 分支。对 agent 的启示：**凡是被写进持久化格式的第三方编码器，其版本必须钉死并可追溯**，否则一次依赖升级就能让磁盘上的旧数据读不出来。
