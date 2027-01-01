---
project: postgres
feature: tidstore
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/common/tidstore.c
    symbols: [TidStoreCreateLocal, TidStoreCreateShared]
---

# TID 集合存储

<figure class="wiki-viz" data-viz="postgres-c09-tidstore" data-kind="flow-chart" data-title="TID 集合存储（TidStore）：按块分组的稀疏集合"></figure>

## 一句话职责


`TidStore` 把按堆块分组的 tuple offset 暂存为可查找、可迭代的 TID 集合，并提供本地或并行共享的存储形态。

`tidstore` 是一个以块号为键的基数树集合：每个块号对应一个保存页内偏移集合的变长条目（少量偏移内联，多则用位图）；提供整块写入、成员查询、按块迭代，并支持把树放在共享内存里供并行 VACUUM 共用。

## 先讲个场景


清理一张大表时，VACUUM 会逐页扫描，发现哪些行已经死了。但这些行还不止是堆页里的事：如果表上有索引，每个索引里都有一条指向这个行位置的条目，索引里的条目也要删掉，否则索引扫描会不断碰到一个已经不存在的行。删索引不像删堆页那么简单：不能在某次索引扫描的途中悄悄改它，而批量删除又比逐条删除便宜得多。
于是 VACUUM 的做法是先把「要删哪些行」记下来，等攒到一定量，再把这些位置交给每个索引，让索引一次删掉一批。要记的东西就是一堆 TID —— 每个 TID 是一个块号加一个页内偏移。它可能多达成千上万，全部存在内存里，因此需要一个紧凑的表示：不能每个 TID 一个独立的哈希节点，因为那太占内存也太慢。
`tidstore` 就是为这个用途设计的集合：以块号为键的基数树，同一个块号下的所有偏移收在一个变长的条目里 —— 少的时候直接存在条目的头里，多的时候换成位图。它只支持「按块整批写入」「查某个 TID 是否在」「按块迭代取出偏移」这几个动作，不支持逐项增删。它还能放在共享内存里：`VACUUM (PARALLEL)` 的多个工作进程共同往同一个集合里加死项的 TID。这一页讲它的数据结构、两种内存形态、写入与迭代接口，以及共享与内存预算的约定。它不负责判断一行是否已死，也不负责真的去删索引。

## 数据结构长什么样


### 三条宏与一个条目

`BlocktableEntry` 描述「一个块上被选中的偏移集合」。头部是一个小结构：`uint8 flags`、`int8 nwords`（有符号字节：为 0 表示用内联数组），以及 `OffsetNumber full_offsets[NUM_FULL_OFFSETS]`；头部之后是柔性数组 `bitmapword words[]`。`NUM_FULL_OFFSETS` 由 `(sizeof(uintptr_t) - sizeof(uint8) - sizeof(int8)) / sizeof(OffsetNumber)` 算出：64 位机器上是一个指针的 8 字节减去两个标志字节，再除以 2 字节的偏移类型，得 3 个。注释说明头部的字段顺序按大小端调整，因为基数树会把最低位用作「值内嵌在指针里」的标记，头部放在指针里时不能占用那一位。`nwords` 为 0：偏移在 `full_offsets` 里，后面没有位图，读到第一个 `InvalidOffsetNumber`（零）为止；`nwords > 0`：偏移在 `words[]` 位图里，`words[k]` 的第 b 位表示偏移 `k * BITS_PER_BITMAPWORD + b` 是成员，而 `nwords` 是有效字的个数（只存到包含最大偏移的那个字，不会为页尾空位置分配字）。`MAX_OFFSET_IN_BITMAP` 是 `nwords` 这个有符号字节能表达的最大字数的位上限与 `MaxOffsetNumber` 的较小者 —— 实际上几乎等于页能容纳的最大偏移数。条目是变长的：大小 = `offsetof(BlocktableEntry, words)` 加 `nwords` 个字。

### 基数树的两份实例

`tidstore.c` 不自己写树，而是两次 `#include "lib/radixtree.h"`，通过宏把同一份模板实例化成两份代码：`RT_PREFIX = local_ts` 的本地版，和带 `RT_SHMEM` 的 `shared_ts` 共享版。两者都设 `RT_VALUE_TYPE = BlocktableEntry`、`RT_VARLEN_VALUE_SIZE(page)` 根据 `nwords` 算条目大小、以及 `RT_RUNTIME_EMBEDDABLE_VALUE` 允许把小的值直接嵌进树指针里省一次分配。共享版的树分配在动态共享内存区（DSA）中，指针是 DSA 里的偏移量而不是虚拟地址；它的控制块里有一把 LWLock 用于并发保护。

### `TidStore` 外壳与迭代器

`TidStore` 是每个进程手里的小外壳：`MemoryContext rt_context`（本地树的上下文，共享时为空）、一个联合 `tree`（`local_ts_radix_tree *` 或 `shared_ts_radix_tree *`）、以及 `dsa_area *area`（共享时的 DSA 区，空表示这是本地实例）。`TidStoreIsShared(ts)` 就是看 `area` 是否为空。`TidStoreIter` 包含指向 `TidStore` 的指针、一个本地或共享的树迭代器、以及给调用者的输出结构 `TidStoreIterResult output`。`TidStoreIterResult` 只有两项：`BlockNumber blkno` 与 `void *internal_page` —— 后者指向树里那个条目的实际位置。

### 为什么要关心「条目被放在指针里」

基数树模板支持把值直接写进指针里（启用 `RT_RUNTIME_EMBEDDABLE_VALUE` 之后，当值很小、头部能塞进一个指针的剩余位时，树节点里就不另分配值的内存）。这带来一个对结构布局的硬约束：模板需要一个位来标记「这个指针是内嵌的值」，通常是地址的最低位；而小的条目整个头部可能正放在那个指针里，所以头部里若有一个字节被当成标记位，字段就会被破坏。这就是 `BlocktableEntry` 的 `#ifndef WORDS_BIGENDIAN` 条件编译把 `flags` 与 `nwords` 放在最前面的原因 —— 小端机器上指针最低位对应的是放在最前的那个字节的低位，而这两个字段都不需要占用它；大端机器上对应的字节在另一头，所以把这两个字段放到了头部后面。读这段代码时若不注意这条注释，会误以为端序分支只是风格。

## 机制是什么


`tidstore.c` 用基数树以块号为键，每个 `BlocktableEntry` 保存该块的 offset 集合：少量 offset 内联放在 `full_offsets`，较多时转为 `words[]` 位图，`nwords` 标记有效位图长度。VACUUM 的 dead-item 收集是核心用途；消费端能按 TID 查询，或按块迭代并取回 offset 列表。

本页只讲集合的表示、内存形态和迭代，不负责判定 tuple 是否死亡、扫描堆页或删除索引项。串行 lazy VACUUM 用本地实例；并行 VACUUM 通过 DSA 中的共享基数树让 leader/worker 访问同一集合。`max_bytes` 用于限制分配块/段尺寸并供调用方监控，不是结构自身强制的硬上限。

它是一个「按块分组」的稀疏集合：把 TID 拆成块号与偏移后，块号做树的键、偏移做值的位集合。这样设计的直接原因是使用它的场景本来就是按块批量产生、按块批量消费的 —— 扫一页堆页得到那一页的死项，随后对一个索引来说也是「这些块上的这些偏移」一批删除。按块组织让两者都不需要逐条 TID 的独立节点；而用基数树而不是哈希，是因为块号是稀疏的整数，树既省空间又能按序迭代（迭代出的块号是递增的）。

## 怎么实现的



1. `TidStoreCreateLocal` 在当前 memory context 中分配外层 `TidStore`，另建子 context 承载本地 radix tree；`insert_only` 选择 bump 或 alloc-set context。`max_bytes` 缩小 context 的最大分配块尺寸，但不会拒绝超过该值的累积数据。
2. `TidStoreCreateShared` 建立 DSA area，在其中创建共享 radix tree；树的 handle 与 DSA handle 可交给 worker。`TidStoreAttach` 为进程创建本地外壳并附着到已存在的树，树控制块中的 LWLock 由 radix tree 提供。
3. `TidStoreSetBlockOffsets` 要求 offset 严格递增；它替换指定块原有条目，不执行增量添加/删除。数量不超过 `NUM_FULL_OFFSETS` 时写入 `full_offsets`，否则按 `BITS_PER_BITMAPWORD` 打包位图，非法 offset 触发 ERROR。
4. 对共享实例的访问由调用方明确围住共享锁：`TidStoreLockExclusive`、`TidStoreLockShare` 和 `TidStoreUnlock` 转到 radix tree 锁；本地实例这些包装不做锁操作。迭代期间调用方必须持锁直到 `TidStoreEndIterate`，避免内部页被并发改写或释放。
5. `TidStoreBeginIterate` 按本地/共享类型建立树迭代器；`TidStoreIterateNext` 返回可复制结果，其中包含块号及内部页引用；`TidStoreGetBlockOffsets` 把该块 offsets 展开到调用者数组。容量不足时会返回所需数量，调用方可据此准备更大的数组。
6. 释放时区分所有权：共享 owner 用 `TidStoreDestroy` 释放树与 DSA；其他 backend 先 `TidStoreDetach`，只拆除本地附着资源。owner 必须保证不再有进程访问后才能销毁。

补充关于 `BlocktableEntry` 头部那两个字节为什么是 `uint8 flags` 与 `int8 nwords`（以及按端序排列）：基数树支持「值直接嵌在指针里」的优化，用指针的最低位做标记。当条目很小、整个头部能装进一个指针时，树的实现会把头部的若干字节放在指针的剩余位里；这时若标记位与某个字段重叠就出错了。注释说明：在小端机器上，把保留给标记的那个字节放在最前面（`flags` 在最前、随后 `nwords`），整个 `header` 里那些内容就落在指针高位，不碰最低位；大端机器上则把 `nwords` 与 `flags` 放到后面。这就是源码里那段 `#ifndef WORDS_BIGENDIAN` 的条件编译的实际原因。还有一点是 `MAX_OFFSET_IN_BITMAP` 的存在：`nwords` 是有符号字节，最多 127 个字，每字若干位，所以位图能表示的最大偏移要取它与 `MaxOffsetNumber` 的较小值 —— 这个上限在实际的页容量的约束下一般就是页内的最大偏移。

补充关于 `BlocktableEntry` 头部那两个字节为什么是 `uint8 flags` 与 `int8 nwords`（以及按端序排列）：基数树支持「值直接嵌在指针里」的优化，用指针的最低位做标记。当条目很小、整个头部能装进一个指针时，树的实现会把头部的若干字节放在指针的剩余位里；这时若标记位与某个字段重叠就出错了。注释说明：在小端机器上，把保留给标记的那个字节放在最前面（`flags` 在最前、随后 `nwords`），整个 `header` 里那些内容就落在指针高位，不碰最低位；大端机器上则把 `nwords` 与 `flags` 放到后面。这就是源码里那段 `#ifndef WORDS_BIGENDIAN` 的条件编译的实际原因。还有一点是 `MAX_OFFSET_IN_BITMAP` 的存在：`nwords` 是有符号字节，最多 127 个字，每字若干位，所以位图能表示的最大偏移要取它与 `MaxOffsetNumber` 的较小值 —— 这个上限在实际的页容量的约束下一般就是页内的最大偏移。

## 一次操作里数据怎么变


### 创建与附着

`TidStoreCreateLocal(max_bytes, insert_only)`：在 `CurrentMemoryContext` 分配外壳；建一个子内存上下文 `rt_context` 装树；按 `insert_only` 选择树的分配方式：只插入的场景可以用更简单的 bump 分配，否则用支持回收的分配集。`max_bytes` 有一个容易误读的语义：它**不是**容量上限，而是把内存上下文的最大分配块尺寸限制在这个范围，以减少为之分配超过实际需要的大块的浪费；是否「用超了」由调用方自己拿 `TidStoreMemoryUsage` 去比。然后初始化本地树。

`TidStoreCreateShared(max_bytes, tranche_id)`：建一个 DSA 区；在其中创建共享树的控制块；外壳里 `area` 记下它。拿到 `TidStoreGetHandle`（树的句柄）与 `TidStoreGetDSA`（区的句柄）之后，其他进程可调 `TidStoreAttach(area_handle, tree_handle)` 建自己的外壳并附着到同一棵树。释放时：附着者调 `TidStoreDetach` 只拆自己的本地资源；拥有者调 `TidStoreDestroy` 释放树与整个区域 —— 前提是它能保证已经没有别人在访问。

### 写入一个块

`TidStoreSetBlockOffsets(ts, blkno, offsets, num_offsets)`：先用断言要求 `num_offsets > 0`，且 `offsets` 严格递增（`offsets[i] > offsets[i-1]`）。在栈上开一个联合体缓冲，大小是 `MaxBlocktableEntrySize`，同时提供块条目类型以保证对齐。把头部到 `words` 之前清零。若个数不超过 `NUM_FULL_OFFSETS`：逐个检查每个偏移既不是 `InvalidOffsetNumber` 也不超过 `MAX_OFFSET_IN_BITMAP`（非法则 `elog(ERROR, "tuple offset out of range")`），写入 `full_offsets[i]`，`nwords = 0`。否则：从第 0 个字开始，`next_word_threshold` 每次加 `BITS_PER_BITMAPWORD`，在阈值之前取所有偏移把相应位或进去，写出这个字；直到覆盖到最大偏移所在的字为止，末尾把 `nwords` 设为字数，并断言它等于 `WORDS_PER_PAGE(offsets[num_offsets - 1])`。最后按实例类型调 `local_ts_set` 或 `shared_ts_set`，以块号为键存入整个条目 —— 注释说明若该块号已存在，会**替换**原有的条目，没有往已有条目里增删偏移的接口，这与 VACUUM 按块整批收集的用法相合。

### 查询与迭代

`TidStoreIsMember(ts, tid)`：用 `tid` 的块号在树里找条目，再按偏移检查（`nwords == 0` 时在完整偏移数组里找，否则查位图的对应位）。`TidStoreBeginIterate(ts)` 在调用者的内存上下文分配迭代器，按本地或共享建树的迭代器。`TidStoreIterateNext(iter)`：调树的「下一个」得到条目与键，若为空返回空；否则填 `output.blkno = key`、`output.internal_page = page` 并返回它的地址。调用者随后调 `TidStoreGetBlockOffsets(result, offsets, max_offsets)`：若 `nwords == 0`，遍历 `full_offsets` 收集所有有效项；否则逐字遍历位图，对每个为 1 的位把偏移填入数组。函数返回偏移的总数：当数组够大时它就是填入的个数；不够大时它仍返回所需总数（只填了前 `max_offsets` 个），调用者据此可以准备更大的缓冲重试。迭代器用 `TidStoreEndIterate` 释放，之后 `internal_page` 这个指针就不再有效。

### 加锁协议与内存预算

对共享实例的访问不由各个 API 自己加锁，而由调用方用 `TidStoreLockExclusive`、`TidStoreLockShare`、`TidStoreUnlock` 包住一整段操作；本地实例的这些函数是空操作。源码注释特别强调迭代必须一直持锁到 `TidStoreEndIterate` —— 因为 `TidStoreIterateNext` 返回的内部页指针没有复制条目内容，期间如果别人改了树，指针就可能悬空或内容变了。这种「把锁的责任留给调用者」的选择换来了接口的灵活与低开销，代价是误用不会被直接发现。内存预算也是调用方的责任：VACUUM 在每收集一段之后调 `TidStoreMemoryUsage` 看树的用量，超过阈值就把它交给一批索引删除与堆回收，然后把集合清空（或重建）继续扫。

## 边界与常见误解


- 以为 `max_bytes` 是容量上限：不是。它只影响内存上下文的最大分配块尺寸，集合照样可以长出超过它的数据；判断是否超限是调用方的事。
- 以为可以往一个块号下逐个增删偏移：不能。`TidStoreSetBlockOffsets` 是整条替换；没有单项增删的接口。
- 以为偏移可以乱序传：不行，要求严格递增（有断言检查，否则在调试构建下失败）。
- 以为非法偏移会被忽略：不会。`InvalidOffsetNumber` 或超过上限的偏移会直接报错。
- 以为共享实例的 API 自己会加锁：不会。调用方必须显式加锁，而且要在整个迭代期间持锁。
- 以为迭代得到的 `internal_page` 可以长期保存：不能，它是树内部的指针，只在迭代器有效且持锁期间有意义。
- 以为 `TidStoreGetBlockOffsets` 在缓冲不够时只返回能放下的个数：它返回的是所需的总数，只是填入的少了。
- 以为小条目也占一整张页的位图空间：不会，少于等于 3 个偏移时直接放在头部，不分配位图。
- 以为位图的字数固定：不是，`nwords` 只到最大偏移所在的那个字，页尾之外不用分配。
- 以为所有者可以在别的进程还附着时销毁共享实例：不能。`TidStoreDestroy` 需要拥有者保证再没有其他进程在访问。
- 以为内嵌值是单独分配的对象：不一定 —— 基数树允许把小的值直接放在指针里，所以不要假定值总有独立的地址。

## 关键取舍


- **每块保存稀疏 offset 或稠密位图，而非所有 TID 一条独立记录。** 源码事实：小集合内联进 header，较大集合才分配 `words[]`；`TidStoreSetBlockOffsets` 依赖排序输入并整块替换。放弃的是任意逐项插入/删除的便利，换取 VACUUM 按块批量写入、展开和紧凑存储；若统一用每 TID 节点，稀疏情形下树节点与分配器开销会更高。
- **共享锁责任放在 caller，不把每个 API 包装成自动加锁。** 源码事实：迭代文档明确要求调用方在整个迭代期间持锁，`vacuumparallel.c` 的 worker 将共享 TidStore 附着后参与 dead-item 处理。代价是调用协议更容易误用；自动逐调用加锁不能保证 `IterateNext` 返回的内部页引用在后续 `GetBlockOffsets` 使用时仍然稳定。此处属于基于接口生命周期的架构解释。
- **`max_bytes` 是分配粒度提示与统计界限配合，而非强制容量。** `vacuumlazy.c` 在收集后查看 `TidStoreMemoryUsage` 并批次处理/重置；如果树本身硬拒绝插入，VACUUM 就必须另行处理部分页 offset 的失败与恢复。

- **按块分组、块内用条目（内联或位图）**：比每个 TID 一个节点省得多；代价是接口只支持按块整体操作。
- **小集合内联在头部**：稀疏时不必分配位图；代价是读取要区分 `nwords` 为 0 与不为 0 两种情况。
- **位图只到最大偏移所在字**：页内稀疏时也省；代价是遍历时要按实际字数。
- **不自动加锁**：调用方在一个操作（尤其迭代）期间一次性持锁，效率高；代价是协议更松散，误用难以自查。
- **`max_bytes` 只作粒度提示**：结构简单，不必处理「插入失败」；代价是内存监管落在调用方身上。
- **同一份基数树模板按宏实例化两次**：本地与共享实现一致；代价是两种情形下指针语义不同，代码要分支。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/common/tidstore.c` | `TidStoreCreateLocal` | 创建以 memory context 为所有者的本地树，并按 insert-only 选择内存分配器 |
| `src/backend/access/common/tidstore.c` | `TidStoreCreateShared` | 在 DSA 中创建供并行 backend 共享的树，并据 max_bytes 调整 segment 尺寸 |
| `src/backend/access/heap/vacuumlazy.c` | `dead_items_add`、`lazy_vacuum_heap_rel` | 将每页收集的 dead offsets 批量写入 TidStore，再按块迭代执行 heap 清理 |
| `src/backend/commands/vacuumparallel.c` | `parallel_vacuum_reset_dead_items` | 回收并重建共享 TidStore，同时更新供 worker attach 的 DSA/tree handles |

- `src/include/access/tidstore.h`：对外接口与 `TidStoreIterResult`。
- `src/include/lib/radixtree.h`：被实例化的基数树模板，`RT_PREFIX`、`RT_SHMEM`、`RT_VARLEN_VALUE_SIZE` 等宏的用法。
- `src/backend/access/heap/vacuumlazy.c` 与 `src/backend/access/heap/vacuumparallel.c`：TID 集合的主要使用者与共享用法。

## 与主核 / AI 的关系


暂无直接对应。主核实现可借鉴“按块组织、稀疏/稠密表示切换”的临时集合设计；但 TidStore 保存的是 VACUUM 生命周期内的 TID 工作集，不是持久索引、事务可见性结论或数据页本身。

TID 集合是一种「分组稀疏集合」：不存单个元素，而把元素按某个维度（块号）分组，组内再用适合的形状（内联小数组或位图）表示。它同时演示了两个工程上的惯用法：同一份模板代码通过宏实例化成不同用途的版本；以及把一个容器设计成「只支持使用者真正需要的几个操作」，从而让每个操作都简单而高效。

## 参考


- [PostgreSQL 官方源码：TidStore 实现](https://github.com/postgres/postgres/blob/master/src/backend/access/common/tidstore.c) —— 支撑 radix tree、块内 offset 表示与本地/共享生命周期
- [PostgreSQL 官方源码：lazy VACUUM](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/vacuumlazy.c) —— 支撑 dead-item 工作集的写入、内存监测、迭代和重置

- [PostgreSQL 源码：tidstore.h](https://github.com/postgres/postgres/blob/master/src/include/access/tidstore.h)
- [PostgreSQL 源码：tidstore.c](https://github.com/postgres/postgres/blob/master/src/backend/access/common/tidstore.c)
- [PostgreSQL 源码：radixtree.h](https://github.com/postgres/postgres/blob/master/src/include/lib/radixtree.h)
- [PostgreSQL 官方文档：VACUUM 与并行清理](https://www.postgresql.org/docs/current/sql-vacuum.html)

