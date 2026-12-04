---
project: typesense
feature: posting-list-blocks
title: 分块倒排表与批量交集
page_type: feature
schema_version: 1
refs:
  - path: include/posting_list.h
    symbols: [posting_list_t, block_t, iterator_t, BLOCK_MAX_ELEMENTS, split_block, merge_adjacent_blocks, get_offsets, get_exact_matches, block_intersect, at_end2, id_block_map]
  - path: src/posting_list.cpp
    symbols: [split_block, merge_adjacent_blocks, block_of, new_iterator, get_exact_matches, upsert]
  - path: include/posting.h
    symbols: [posting_t, compact_posting_list_t, MAX_BLOCK_ELEMENTS, COMPACT_LIST_THRESHOLD_LENGTH, block_intersector_t, to_expanded_plists]
  - path: include/array_utils.h
    symbols: [ArrayUtils, and_scalar, or_scalar, exclude_scalar]
---
## 一句话职责

把「一个词项命中的文档号及其词位置」组织成可增量更新、可分片并行求交的块链，并给出两套实现：够小时的紧凑单块与长大后的标准块链。

## 机制是什么

`posting_list_t` 是 Typesense 倒排表的实体。它的最小存储单位是 `block_t`：三件压缩容器平铺在一起 —— `sorted_array ids`（本块的文档号，递增）、`sorted_array offset_index`（每个文档号的偏移在 `offsets` 里的起点）、`array offsets`（所有词位置，按文档顺序拼成一串），外加 `block_t* next` 组成单链表。头注释把这条布局写得很直白：`[ids...mappings..offsets]`，IDs 与 Mappings 有序、offsets 无序。

**块大小由常量定死。** `posting_list_t` 有个 `const uint16_t BLOCK_MAX_ELEMENTS`（构造时传入，调用点统一用 `posting_t::MAX_BLOCK_ELEMENTS = 256`）。选择 256 的理由藏在注释里：块要能被快速解压到栈上/堆上做二分，又要足够大以摊薄每块的元数据开销。

**块链之外还有一张索引。** `std::map<last_id_t, block_t*> id_block_map` 记「每块最后一个文档号 → 该块」，注释直接写明用途：「用于部分随机访问，例如 0..[9], 10..[19], 20..[29]」。查找某个文档号落在哪个块，就是这个 map 的 `lower_bound` —— 因为块按文档号升序且不重叠，第一个「末号 ≥ 目标」的块就是它该在的块。

**短倒排走另一条实现。** `include/posting.h` 里的 `compact_posting_list_t` 把「文档号 + 位置」压成单个柔性数组 `uint32_t id_offsets[]`，布局是 `num_offsets, offset1..offsetn, id` 重复。头 4 字节拆成 `length`（已用的 uint32 个数）、`ids_length`（文档数）、`capacity`（容量）。它不建块、不建 map，靠线性扫完成 `contains`。判据是 `COMPACT_LIST_THRESHOLD_LENGTH = 64`：**这条倒排的 uint32 总数不超过 64 就继续用紧凑格式**，超过才升级成块链。

**两种形态靠指针 tag 区分。** 和 ART 的叶子同一套手法：`IS_COMPACT_POSTING(x) = (uintptr_t)x & 1`、`SET_COMPACT_POSTING` / `RAW_POSTING_PTR` / `COMPACT_POSTING_PTR` 是配套的四个宏。所以 `art_leaf::values` 这一个 `void*` 字段能同时表示两种倒排。

**交集不是两两做，而是 N 路同时推进。** `posting_list_t` 提供了一组静态函数成对出现（普通版与「2 元素特化版」）：`at_end` / `at_end2`、`equals` / `equals2`、`advance_all` / `advance_all2`、`advance_non_largest` / `advance_non_largest2`、`advance_smallest` / `advance_smallest2`。`block_intersect` 按迭代器数量分三支：1 个就直接遍历、2 个走 `*2` 特化、3 个以上走通用循环 —— 通用循环每轮比较所有迭代器是否同号（`equals`），是就 `advance_all`，否则 `advance_non_largest`（把除最大者以外的全部 `skip_to` 到最大值）。这是标准的 leapfrog 求交，但因为「不等时一次跳到最大」而不是逐格走，稀疏倒排上的收益非常明显。

**迭代器自身会解压整块。** `iterator_t` 里 `ids` / `offset_index` / `offsets` 三个裸指针是「当前块的解压结果」，构造时一次性 `uncompress()` 出来，`next()` 跨块时才释放旧的、解压新的。**这意味着一次求交的内存开销 = 活跃迭代器数 × 块大小**，也是 `block_intersector_t` 要把列表切片并行的原因 —— 并行度受内存约束，不是越多越好。

## 怎么实现的

**追加是快路径。** `posting_list_t::upsert` 先用 `id_block_map.lower_bound(id)` 定位目标块；若该块 `size() < BLOCK_MAX_ELEMENTS` 就 `block_t::upsert` 直接进，块不满是绝大多数情况。`block_t::upsert` 再分两支：`id > ids.last()`（或块为空）就 `ids.append(id)`、`offset_index.append(offsets.getLength())`、逐个 `offsets.append(position)`；否则先 `ids.indexOf(id)` —— 找不到就 `ids.append` 拿到插入下标、`insert_and_shift_offset_index` 把后续偏移整体后移、再把新位置插进 `offsets`；找到了就只替换该文档的位置区间（末尾文档可省一次 `offset_index` 回填）。

**块满则分裂。** 满块时先看是不是「追加在最后一块的末尾」（`upsert_block->next == nullptr && ids.last() < id`）—— 是就让新块只装这一个文档，不动旧块；不是就先 `upsert` 进旧块再 `split_block`。`split_block` 把三件容器各按「前半 / 后半」重新 `load()`，关键细节是**后半的 `offset_index` 要减去前半的 `offsets` 长度变成从 0 起算**（`base_index_diff = raw_offset_indices[offset_indices_first_half_length]` 然后整体减去），并且 `offsets` 两半各自重算 `min`/`max` 再 `load`。分裂完更新 `id_block_map`（删旧末号、插两个新末号）并接上 `next` 指针。

**删除比插入复杂，因为它要维持块不退化。** `posting_list_t::erase` 先 `lower_bound` 定位块、`block_t::erase` 删掉、减 `ids_length`。若块变空：非根块就直接把前驱的 `next` 置空并 `delete` 该块；根块变空则从下一块搬一半过来（`merge_adjacent_blocks`），因为「根块不允许空」这条不变量在块大小极小时（比如测试里构造的 2 元素块）会被打破，源码注释专门点了这一情形。若块还在但**低于半满**（`new_ids_length >= BLOCK_MAX_ELEMENTS/2` 为假）且还有下一块：如果两块合起来装得下就整块并进去并删除下一块，装不下就搬一半。空块、半满、半满且相邻块能装下 —— 三个判据构成了这套「删除后自动重整」的全部逻辑。

**迭代器有三条推进路径。** `next()` 是逐格；`skip_to(id)` 先用 `while(curr_block->ids.last() < id)` 整块跳过（一路 `uncompress` 下一块），再在块内 `curr_index++` 直到 `id()` 不小于目标；`set_index` 是块内直接定位。`skip_to` 里那个「整块跳过」的循环是求交性能的关键：稀疏倒排上，跳过整块比逐格走快一个量级。

**四种值域操作各有一条专用路径。** `contains` 走 `id_block_map.lower_bound` + 块内 `contains`；`contains_atleast_one` 用迭代器与目标数组双指针推进；`get_offsets` 把每个迭代器当前位置的 `offsets` 区间解出来还原成 `token_positions_t`（位置 0 表示「这是文档里最后一个词」，重复位置表示数组字段的边界）；`get_exact_matches` 在给定候选 ID 上复用 `skip_to` 逐个校验偏移模式，判「整串命中」。

**紧凑倒排的升级是自主的。** `posting_t::upsert` 对紧凑格式先 `compact_posting_list_t::upsert`，返回需要的额外容量；为 0 说明装得下就直接返回。否则看 `capacity + extra > COMPACT_LIST_THRESHOLD_LENGTH` —— 超了 `to_full_posting_list()` 转标准块链并 `free` 旧内存，没超就按 `(capacity + extra) * 1.3` 增长（上限仍是 64）后 `realloc`。`to_expanded_plists` 是所有读写入口的统一前置：把紧凑格式临时展开成标准块链，用完由调用方删掉，这种「按需展开 + 用完即弃」让两种格式的接口差异不外泄。

**`ArrayUtils` 是最后一道归并。** 过滤、分面、排除都落在「有序 uint32 数组的与/或/差」上，`and_scalar` / `or_scalar` / `exclude_scalar` 三个函数来自 Lemire 的 SIMD 交集实现（头注释给了出处），都是纯标量版双指针；`or_scalar` 会去重并在收尾做 shrink-fit 重新分配；`exclude_scalar` 在 `A == nullptr` 时直接返回空而不是抛错。

## 关键取舍

**源码事实：** 块长常量是 `posting_t::MAX_BLOCK_ELEMENTS = 256`，但 `posting_list_t` 的构造参数是 `uint16_t`，测试里用 `2`（见 `or_iterator_test.cpp` 的 `new posting_list_t(2)`），所以「256」是调用约定而不是类型约束。**源码事实：** `compact_posting_list_t` 的容量是 `uint16_t`，`length` 与 `ids_length` 是 `uint8_t`（最大 255），升级阈值 64 远小于它们的上限 —— 也就是说紧凑格式永远不会溢出入这两个字段。**源码事实：** `block_t::upsert` 的快路径条件是 `id > ids.last() || ids.getLength() == 0`，等值情况（`id == last`）走慢路径做原地替换。**源码事实：** 删除后的重整判据是 `new_ids_length >= BLOCK_MAX_ELEMENTS/2`（半满）与 `erase_block->size() + next_block->size() <= BLOCK_MAX_ELEMENTS`（能整并），两条都不满足时才搬一半。**源码事实：** `iterator_t` 每个实例持有三份解压副本，`skip_to` 每跨一块就 `delete []` 旧的三份再 `uncompress` 新的 —— 迭代器不是零成本视图，它是有内存的游标。

**架构推论：** 「短倒排用紧凑数组、长倒排用块链」这条双形态设计，本质是**把两种更新成本曲线按规模分段**：小列表的重分配代价低（`realloc` 64 个 uint32），大列表才值得建筑物化的块索引。代价是每个读写入口都得先判 tag，任何新操作都必须同时实现两遍 —— `posting_t` 这一层静态函数就是为此存在的适配层。

**架构推论：** 迭代器解压整块这件事，把「求交的内存占用」与「并行度」直接绑在一起：`block_intersector_t::intersect` 先把块数最少的列表按块窗口切成 N 片、再找其他列表里「与窗口重叠」的块，本质是在**用块边界做任务分区**。这套设计的隐含前提是「块边界稳定」—— 而块边界会随写入变化，所以查询期与写入期必须有并发保护。

**架构推论：** 每次删除都做「空块删除 / 半满合并 / 搬一半」三选一，意味着块链维持在一个区间内而不是严格定长。这是有意的：严格定长会让每次删一个号都触发一次搬迁；允许区间则把搬迁摊到「确实失衡」时才做。代价是**块数不确定，随机访问 `lower_bound` 的 log 因子带一点抖动**。

**而有一处主核明显更强：MVCC 与删除的可见性语义。** 主核 `engine/db/` 的删除不在索引结构里做搬迁，而是在记录头写 xmin/xmax 版本号（`txn/mvcc.c`），由 vacuum（`txn/vacuum.c`）在无人可见时才真正回收；因此「删除」对并发读者是原子的、可回滚的。这里的 `erase` 是物理删除且当场重整块链，删与读必须靠外部锁互斥，删除也无法回滚。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/posting_list.h` | `posting_list_t` | 块链主体：`root_block` + `id_block_map` + `ids_length` |
| `include/posting_list.h` | `block_t` | 一块的三件容器 `ids` / `offset_index` / `offsets` 与 `next` |
| `include/posting_list.h` | `BLOCK_MAX_ELEMENTS` | 每块元素上限，调用点传 256 |
| `include/posting_list.h` | `iterator_t` | 有内存的游标：持有当前块的三份解压副本 |
| `include/posting_list.h` | `id_block_map` | 末号 → 块的映射，块定位的唯一入口 |
| `include/posting_list.h` | `split_block` / `merge_adjacent_blocks` | 满块二分；相邻块按需整并或搬一半 |
| `include/posting_list.h` | `block_intersect` | N 路 leapfrog 求交，按迭代器数三支特化 |
| `include/posting_list.h` | `at_end2` | 2 迭代器特化的终止判据 |
| `include/posting_list.h` | `get_offsets` | 把当前位置区间还原成 `token_positions_t` |
| `include/posting_list.h` | `get_exact_matches` | 在候选 ID 上校验「整串命中」 |
| `src/posting_list.cpp` | `upsert` | 定位块 → 块内追加/替换 → 满则分裂 |
| `src/posting_list.cpp` | `erase` | 删除 + 空块/半满/整并三条重整路径 |
| `src/posting_list.cpp` | `block_of` / `new_iterator` | 按文档号取块 / 建游标 |
| `src/posting_list.cpp` | `get_exact_matches` | 逐 token 校验结尾偏移与重复词 |
| `include/posting.h` | `compact_posting_list_t` | 短倒排的紧凑柔性数组格式 |
| `include/posting.h` | `MAX_BLOCK_ELEMENTS` / `COMPACT_LIST_THRESHOLD_LENGTH` | 256 与 64 两个定规模的常量 |
| `include/posting.h` | `block_intersector_t` | 按块数排序列、切窗口做并行求交 |
| `include/posting.h` | `to_expanded_plists` | 紧凑格式按需展开成块链 |
| `include/array_utils.h` | `ArrayUtils` | 有序 uint32 的与/或/差三件套 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)
- [Lemire：SIMD 压缩与交集实现](https://github.com/lemire/SIMDCompressionAndIntersection)
- [ART 论文（叶子挂 posting list 的出处）](https://db.in.tum.de/~leis/papers/ART.pdf)
- [timsort 参考实现](https://github.com/swenson/sort)
- [Typesense 设计说明](https://github.com/typesense/typesense/blob/master/DESIGN.md)

## 与主核 / AI 的关系

主核 `engine/db/` 的「一串行」由 B-tree 的叶子页承载，删除靠版本号延后回收；Typesense 的「一串文档号」由自建块链承载，删除当场重整。两者都在解决「有序集合的增删查」，但一个把复杂度放在事务层，一个放在结构调整层。

**其一，迭代器的内存成本必须是显式的。** 这里每个 `iterator_t` 都持有整块解压副本，`skip_to` 跨块时还要重新分配 —— 所以并行求交不能无限切分。主核的 B-tree 游标持有的是页锁与页内下标，成本模型完全不同。对 agent 的启示：**设计检索游标时先算「一个游标占多少内存」，再决定并行度上限**，否则并行度一调高就是 OOM。

**其二，两种形态 + 阈值转换。** 短倒排用紧凑数组、长倒排用块链，靠 64 这个阈值自动升级。对 agent 的启示：**热路径上的小对象值得单独一种表示**，但必须把「升级条件」写成常量并有测试覆盖边界值，否则同一份数据在两次写入后行为不同。

**其三，删除后的结构重整是必须显式设计的。** 空块删除、半满合并、能整并就整并 —— 三条路径对应三种失衡。主核用 vacuum 把这件事从写路径挪到了后台。对 agent 的启示：**删除的代价要么付在写路径上（简单、可预测），要么付在后台任务上（写快、但要处理并发可见性）**，没有第三条路。

**其四，N 路求交要有特化。** `block_intersect` 对 1、2、N 三种情况分别写循环，`at_end2`/`equals2`/`advance_all2` 都是 2 元素特化。对 agent 的启示：**两路与多路是不同算法**（前者可以直接双指针、后者要每轮求最大再跳），把它们混在一个通用循环里会同时损失两者。

**其五，紧凑格式的读写适配层。** `to_expanded_plists` 让所有入口只面对块链，两种格式的差异集中在一处。对 agent 的启示：**多表示的存储应配一个「统一展开」入口**，别让每种表示的分支散在业务代码里 —— 这是把「表示」与「语义」分开的最省事做法。
