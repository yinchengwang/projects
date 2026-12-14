---
project: typesense
feature: posting-list-block-compression
title: 倒排 posting_list 的 block 分段与压缩：追加只动尾块，冷数据压成一条 id_offsets
page_type: feature
schema_version: 2
refs:
  - path: include/posting_list.h
    symbols: [posting_list_t, block_t, iterator_t, BLOCK_MAX_ELEMENTS, id_block_map, last_id_t, split_block, merge_adjacent_blocks, contains_atleast_one]
  - path: src/posting_list.cpp
    symbols: [upsert, split_block, insert_and_shift_offset_index, remove_and_shift_offset_index, new_iterator, block_of]
  - path: include/posting.h
    symbols: [compact_posting_list_t, posting_t, COMPACT_LIST_THRESHOLD_LENGTH, MAX_BLOCK_ELEMENTS, IS_COMPACT_POSTING, id_offsets]
  - path: src/posting.cpp
    symbols: [create, to_full_posting_list, to_expanded_plists, upsert, destroy_list, contains_atleast_one]
  - path: include/sorted_array.h
    symbols: [sorted_array, lower_bound_search]
  - path: include/array.h
    symbols: [array]
---

# 倒排 posting_list 的 block 分段与压缩：追加只动尾块，冷数据压成一条 id_offsets

## 先讲个场景

一个词在百万文档里出现十万次，你要在不断写入的场景下维护它的文档编号列表。如果这块倒排是一整条连续数组，每次来一个新文档 id 就往中间插入，平均要搬动五万个 u32——插入成本随列表长度线性增长。更糟的是，大部分词其实很稀疏，只有几十个 id，为每个词都维护一整套块结构、偏移表、压缩数组，内存开销比数据本身还大。

Typesense 用两级表示解决这两个极端：`posting_list_t` 把 id 列表切成固定容量的 block（默认最多 256 个元素），新 id 通常只追加到尾块，中间插入也只影响所在块；`compact_posting_list_t` 则把稀疏列表压成一条 `uint32_t id_offsets[]`，用指针最低位做标记区分压缩/展开两种形态。一个词从稀疏变稠密时，会在 `COMPACT_LIST_THRESHOLD_LENGTH = 64` 这条线附近从压缩形态升级成分块形态；稠密列表里每次 upsert 只动一个块，块满了就一分为二，块太稀疏就跟相邻块合并。

这一页把这套表示从内存布局、upsert 的三种分支、块的分裂与合并、压缩格式、两种形态的判定，一路拆到查询侧为什么两条路径都能判交。

## 一句话职责

`posting_list_t` 用 `block_t{ids, offset_index, offsets, next}` 链表存文档的 id 与词位置，`id_block_map` 记录每块最后一个 id 以支持按 id 定位块；`posting_t` 在稀疏时用 `compact_posting_list_t` 把 `num_offsets, offset…, id` 序列塞进一条柔性数组，并用指针最低位打标；`posting_t::to_expanded_plists` 把两种形态统一成 `posting_list_t` 供查询使用。

## 机制是什么

### 两级表示应对两个极端

`posting_list_t` 面向「大列表」：id 被切成多个块，每块内部有三个并行数组。`compact_posting_list_t` 面向「小列表」：整条列表压进一块 malloc 出来的连续内存，头部三个字段 `length`、`ids_length`、`capacity` 加一条柔性数组 `id_offsets[]`。两者由 `posting.h` 里的四个宏区分：`IS_COMPACT_POSTING(x)` 取指针最低位，`SET_COMPACT_POSTING(x)` 把最低位置 1，`RAW_POSTING_PTR(x)` 与 `COMPACT_POSTING_PTR(x)` 清低位还原指针。指针能被这样打标，是因为分配出来的对象至少 4 字节对齐，最低位必为 0。

### block 内部的三数组布局

`block_t` 的注释写得很清楚：`Layout of *data: [ids...mappings..offsets]`。`ids` 是 `sorted_array`，装递增的文档 id；`offset_index` 也是 `sorted_array`，装每个 id 在 offsets 数组里的起始下标；`offsets` 是普通 `array`，装词的原始位置序列。ids 与 offset_index 有序，offsets 无序（它是位置序列，不按大小排）。`next` 指向下一块。

比如文档 id=3 的词位置是 [1,4]、id=9 的位置是 [2]，那么 ids=[3,9]、offsets=[1,4,2]、offset_index=[0,2]。要取 id=9 的位置，就查 offset_index[1]=2 到 offset_index[2]（对最后一块是 offsets.getLength()）=3，取出 offsets[2..3]=[2]。这个设计把「id → 位置区间」的映射压成一个与 ids 等长的下标数组。

### 为什么追加只动尾块

`block_t::upsert` 的第一个分支：若 `id > ids.last()` 或 ids 为空，直接 `ids.append(id)`，把当前 offsets 长度记进 offset_index，再把 positions 逐个 append 到 offsets。这是 O(positions) 的纯追加，不搬动任何已有元素。`posting_list_t::upsert` 在调用块 upsert 前先用 `id_block_map.lower_bound(id)` 定位块：若 id 大于所有块的最后 id，就落到 `rbegin()->second`（尾块）；若列表为空，用 root_block。所以单调递增的文档 id（最常见的写入模式）永远走追加路径。

### 中间插入只影响一个块

若 id 落在某块中间且不存在，`block_t::upsert` 走第二个分支：`ids.append(id)` 把 id 追加到块尾（注意此刻 ids 暂时不再有序，但因为块随后会被 split，最终两半各自有序），记录 `existing_offset_index = offset_index.at(inserted_index)`，调 `insert_and_shift_offset_index(inserted_index, positions.size())` 把 offset_index 里 inserted_index 之后的所有值都加上 positions.size()，再把 positions 插进 offsets 的 existing_offset_index 位置。搬动范围限于一个块内。

<figure class="wiki-viz" data-viz="typesense-posting-block-layout" data-kind="array-segments" data-title="block_t 的文档 ID 数组与 offset 索引：三数组如何对应，追加新 ID 为什么只动尾部块"></figure>

### 块的分裂与 id_block_map 的维护

`posting_list_t::upsert` 在块已满（`size() >= BLOCK_MAX_ELEMENTS`）时走 else 分支：若当前块是尾块且新 id 更大，直接新建块追加；否则先在当前块 upsert，再 `split_block(upsert_block, new_block)` 把元素按中点均分。`split_block` 把 ids、offset_index、offsets 三数组各切成两半，第二半的 offset_index 减去 `base_index_diff` 变成从 0 起算，offsets 两半各自重算 min/max。分裂后两块都挂进链表，`id_block_map` 用 `erase(before_upsert_last_id)` 加 `emplace(after_upsert_last_id, …)` 更新最后 id 的索引，新块也 emplace 自己的最后 id。`id_block_map` 必须是「有序且每块最后一个 id 作键」——注释明确 MUST be ordered，这样 `lower_bound` 能定位「id 所属的块」。

### 删除后的块合并

`posting_list_t::erase` 先 `lower_bound` 定位块，删掉 id 后按三种情况处理：块空了就删块（root_block 特殊处理，从下一块搬一半过来避免 root 为空）；块还剩至少半满就只更新 id_block_map 的最后 id；块不足半满且有后继块，就尝试与后继合并——若两块合起来不超过 BLOCK_MAX_ELEMENTS 则整块合并并删除后继，否则只搬 `BLOCK_MAX_ELEMENTS/2` 个元素过来，注释说这是为了避免相邻两块「翻转」（1,5 变成 5,1）。`merge_adjacent_blocks` 同时搬 ids、offset_index、offsets 三个数组，并对 offset_index 的第二部分加上 `base_offset_len` 做基址偏移，再重算两个块的 min/max。

### 压缩形态的字节格式

`compact_posting_list_t` 的格式注释是 `num_offsets, offset1,..,offsetn, id1 | num_offsets, offset1,..,offsetn, id2`。每个 id 占一段：`id_offsets[i]` 是位置个数 n，接下来 n 个是位置，再接下来一个是 id。`create(num_ids, ids, offset_index, num_offsets, offsets)` 先算 `length_required = num_offsets + 2 * num_ids`，malloc 出头部加柔性数组，然后逐个 `upsert`。头部特意排成 `uint8_t length`、`uint8_t ids_length`、`uint16_t capacity`，注释说是为了让 `id_offsets` 得到 4 字节对齐——柔性数组是 uint32_t，必须与 4 字节边界对齐。

### 压缩 upsert 的三种分支

`compact_posting_list_t::upsert` 也有三种情况：空列表或 `id > last_id` 时追加；找到同 id 时按新位置数增减调整——需要更多空间就把 [i, length) 整体右移，需要更少就左移，然后覆盖位置段并更新 id；遇到第一个 `existing_id > id` 时把后面整体右移腾出空间再插入。所有分支都检查 `length + extra_length_needed > capacity`，超了就返回「还需要多少容量」的正数，由上游决定是否升级成 posting_list_t。注意 `extra_length_needed` 可以为负，`length += extra_length_needed` 那行注释说「负数也没关系」。

### 压缩与展开的切换点

`posting.cpp` 里两处关键判断：`art.cpp` 插入词时若 `(2 + document->offsets.size()) <= COMPACT_LIST_THRESHOLD_LENGTH` 就保持压缩；`posting.cpp` 的 upsert 路径里若 `list->capacity + extra_capacity_required > COMPACT_LIST_THRESHOLD_LENGTH` 就转成展开列表。反过来，`to_full_posting_list` 后若 `num_blocks() == 1 && (2 * size() + offsets长度) <= 阈值` 又能压回去。阈值 64 是按「位置数 + 每 id 两个 u32 的固定开销」估算的，超过它，分块结构带来的插入收益才抵得上额外开销。

### 两条路径共用查询接口

`posting_t::to_expanded_plists(raw_posting_lists, plists, expanded_plists)` 遍历原始指针：压缩形态打标的就 `to_full_posting_list()` 展开并记进 expanded_plists（供调用后 delete），展开形态直接用原指针。`block_intersector_t` 构造函数调它把两种形态统一成 `posting_list_t*`，然后按 `num_blocks()` 排序——这是并行求交的准备工作。`contains_atleast_one` 则在 `posting_t` 层分叉：压缩形态调 `compact_posting_list_t::contains_atleast_one`，展开形态调 `posting_list_t::contains_atleast_one`，两条路径都返回「列表里是否至少有一个目标 id」。

<figure class="wiki-viz" data-viz="typesense-posting-compact-format" data-kind="state-diff" data-title="compact_posting_list_t 与展开 posting_list_t 的字节对照：压缩格式丢掉块元数据、只留 ID 与偏移"></figure>

## 数据结构长什么样

### block_t 的三个数组

| 字段 | 类型 | 内容 | 有序性 |
|---|---|---|---|
| `ids` | `sorted_array` | 文档 id，升序 | 是 |
| `offset_index` | `sorted_array` | 每个 id 的位置起始下标 | 是 |
| `offsets` | `array` | 词在文档中的位置序列 | 否 |
| `next` | `block_t*` | 下一块指针 | — |

`size()` 返回 `ids.getLength()`，即块内 id 数。`BLOCK_MAX_ELEMENTS` 在 `posting_list_t` 构造时传入，`posting_t::MAX_BLOCK_ELEMENTS = 256`，构造时若 `max_block_elements <= 1` 抛 `invalid_argument`。

### posting_list_t 的字段

`BLOCK_MAX_ELEMENTS`（const uint16_t）、`ids_length`（总 id 数）、`root_block`（首块，直接内嵌不是指针）、`id_block_map`（`std::map<last_id_t, block_t*>`）。root_block 内嵌意味着空列表也有一块，不需要为第一个 id 分配堆块；`num_blocks()` 返回 `id_block_map.size()`，即非空块数。

### compact_posting_list_t 的头部

| 字段 | 宽度 | 含义 |
|---|---|---|
| `length` | 1 B | `id_offsets[]` 已用个数 |
| `ids_length` | 1 B | id 个数 |
| `capacity` | 2 B | `id_offsets[]` 总容量 |
| `id_offsets[]` | 4 B × n | 柔性数组，格式见上 |

1+1+2=4 字节，正好让柔性数组 4 字节对齐。整个对象由 malloc 分配，`destroy_list` 必须用 `free` 而不是 `delete`，这是打标指针的另一层含义——两种形态的释放方式不同。

### iterator_t 的缓存

`iterator_t` 内部持有 `curr_block`、`curr_index`、`end_block`、`field_id`，同时把当前块的三个数组 `uncompress()` 成裸指针 `ids`、`offset_index`、`offsets` 缓存起来。`next()` 在跨块时 delete 旧数组、uncompress 新块；`skip_to(id)` 先用 `while (curr_block->ids.last() < id)` 跳过整块，再在块内 `curr_index++` 推进。这让顺序扫描与跳查都不必反复解压。

### 阈值与常量

`COMPACT_LIST_THRESHOLD_LENGTH = 64`，`MAX_BLOCK_ELEMENTS = 256`。两个常量的关系：小列表压成一条，大列表每块最多 256 个 id；阈值 64 远小于 256，说明「压缩」只用于很稀疏的词，一旦词位置数接近 64 就升级成分块形态。

### 两形态在内存中的实际 footprint

理解这两种表示的区别，最直观的方式是算一笔账。假设某个词出现在十个文档里、每个文档各出现两次，那么一共十个 id 与二十个位置。压缩形态需要的空间是：四字节头部，加上「每个 id 一个位置数加一个 id、每个位置一个 u32」共十加二十加十等于四十个 u32，也就是一百六十字节，总计一百六十四字节。展开形态需要：一个 block_t 对象、一个 ids 数组十个 u32、一个 offset_index 数组十个 u32、一个 offsets 数组二十个 u32，外加 id_block_map 里的一个红黑树节点与 sorted_array 自身的容量字段。后者的固定开销明显更大，这就是稀疏词选择压缩形态的经济理由。反过来，当同一个词出现在十万个文档里，压缩形态的线性扫描 upsert 会退化成每次插入都搬动几十万个 u32，而展开形态的 id_block_map 能直接定位到某一块、只在那一个块里搬移不超过二百五十六个元素。两种表示的切换不是审美问题，而是由数据规模决定的成本问题。

### 指针打标的具体编码

`posting.h` 用四个宏把形态差异编码进指针的最低位：`IS_COMPACT_POSTING(x)` 判断 `(uintptr_t)x & 1` 是否为真，`SET_COMPACT_POSTING(x)` 把最低位置一，`RAW_POSTING_PTR(x)` 与 `COMPACT_POSTING_PTR(x)` 用 `& ~1` 清掉标记还原真实地址。这套技巧成立的前提是对象按四字节对齐——压缩对象由 malloc 分配、柔性数组是 uint32_t，天然满足对齐，最低位必定为零，才有空位留给标记。代价是任何一次解引用之前都必须先清标记，任何一次释放都必须先看标记：压缩对象走 free，展开对象走 delete。把这两件事搞反会造成堆损坏，而且往往在很久以后才暴露。

### 迭代器为什么缓存裸指针

`iterator_t` 不持有 block_t 的引用反复去读，而是在构造与跨块时用 `uncompress()` 把三个数组解成裸指针 `ids`、`offset_index`、`offsets` 存进自己字段。原因是 sorted_array 内部可能用压缩格式存储（比如 Frame-of-Reference 或位打包），每次访问都解压会慢；一次性解压到裸指针后，顺序扫描 `id()` 就是一次数组下标访问。跨块时才 delete 旧指针、uncompress 新块。`clone()` 方法复制迭代器时把 auto_destroy 设为假，避免两个迭代器释放同一块裸数组——这是移动语义之外的一处手动所有权管理。

<figure class="wiki-viz" data-viz="typesense-posting-upsert-block-steps" data-kind="step-machine" data-title="upsert 一个文档 ID 及其词偏移时的块内搬移：insert_and_shift_offset_index 同时挪 ID 与 offset"></figure>

## 怎么实现的

### 第一步：定位块的 lower_bound 逻辑

`posting_list_t::upsert` 先看 `id_block_map` 是否为空。空则用 root_block，`before_upsert_last_id = UINT32_MAX`；非空则 `lower_bound(id)`——若返回 end 说明 id 大于所有块的最后 id，取 `rbegin()->second`（尾块）；否则取 `it->second`，`before_upsert_last_id = upsert_block->ids.last()`。这个 before 值在后面用于判断块的最后 id 是否变化，变化时要更新 map 的键。

### 第二步：块未满时的 happy path

若 `upsert_block->size() < BLOCK_MAX_ELEMENTS`，直接调 `upsert_block->upsert(id, offsets)`，`ids_length += num_inserted`。`num_inserted` 为 1 表示新 id，0 表示更新已有 id 的位置。然后比较 before/after 最后 id：变了就 `erase(before)` 再 `emplace(after, block)`，维持 map 的键与块末 id 一致。

### 第三步：块满时的两条分支

块满时先看「是尾块且新 id 更大」——若是，新建块直接追加，无需分裂；否则在当前块 upsert 后 `split_block`。分裂把 ids/offset_index/offsets 各切两半，第二半的 offset_index 减去 base_index_diff 归零，offsets 两半各自算 min/max。新块的 next 接原块的 next，原块 next 指向新块。注意 `split_block` 在 `src_block->size() <= 1` 时直接返回，避免把 1 个元素切成 0+1。

### 第四步：块内 upsert 的三种情况

`block_t::upsert` 的 `id > ids.last()` 分支是纯追加。`id_index == ids.getLength()` 分支是「中间不存在的新 id」：`ids.append(id)` 后，`offset_index.at(inserted_index)` 取到原本该位置的 offset 起点，`insert_and_shift_offset_index` 把 inserted_index 之后的 offset_index 全部加 positions.size()，然后 `offsets.insert(existing_offset_index, positions)`。`id_index` 有效分支是「已存在 id」：计算 start/end offset_index，若位置数相同就原地覆盖并重算 min/max，若不同就新建 offsets 数组、memmove 前后两段、重算 min/max、并 `current_offset_index[i] += size_diff` 更新后续下标。

### 第五步：insert_and_shift_offset_index 为什么同时挪两样

`posting.h` 里的三张图都指向这个函数：先 `memmove(&curr_array[index+1], &curr_array[index], ...)` 给新 id 的 offset_index 腾位置，把 `curr_array[index]` 设成 existing_offset_index，然后把 index 之后的所有 offset_index 值都加上 num_offsets。原因是 offset_index 存的是「位置数组中的起始下标」，在中间插入 num_offsets 个位置后，后面每个 id 的起点都要顺延。少了这一步，后续 id 的位置就会错位到前一个 id 的区间里。

### 第六步：remove_and_shift_offset_index 的对称操作

删除时 `remove_and_shift_offset_index(indices_sorted, num_indices)` 遍历 offset_index，遇到要删的 index 就跳过并用 `diff = offset_index.at(curr) - offset_index.at(curr-1)` 累加 shift_value，其余项写入 `curr_array[curr_index] - shift_value`。这样删除一个 id 后，后续 id 的起点都减去它被删掉的位置数。再 `offsets.remove_index(start_offset, end_offset)` 与 `ids.remove_value(id)` 完成删除。

### 第七步：压缩格式的 upsert 搬移

`compact_posting_list_t::upsert` 的搬移在柔性数组上手工做：找到 id 后，若新增位置数大于 0，从尾部倒着把 [i, length) 整体右移 extra_length_needed 格；若小于 0，把后面的整体左移。然后写 `id_offsets[i] = num_offsets`、逐个写位置、写 id。遇到第一个 existing_id > id 时类似地右移整段再插入。每段都检查 capacity，超了返回正值让上游升级形态。

### 第八步：压缩与展开的互转

`to_full_posting_list()` 遍历 `id_offsets[]`：读 num_existing_offsets，收集后面的位置，读 existing_id，调 `pl->upsert(existing_id, offsets)`，用 `posting_t::MAX_BLOCK_ELEMENTS` 新建 posting_list_t。反向的压缩发生在 `posting.cpp` 的 upsert 路径：当 `num_blocks()==1` 且 `2*size()+offsets长度 <= 阈值` 时，分配新的 compact 对象、把 ids 与 offsets 拷进去、`SET_COMPACT_POSTING` 打标替换原指针。两种转换都保持 id 有序与位置对应。

### 第九步：contains_atleast_one 的双指针判定

`posting_list_t::contains_atleast_one(target_ids, target_ids_size)` 用两个游标：一个遍历 posting list 的 iterator，一个遍历有序的 target_ids。相等就返回 true；posting id 大于 target 时推进 target 游标跳过更小的 target；posting id 小于 target 时 `it.skip_to(target_ids[index])` 跳到目标附近。两游标单向推进，整体是 O(n+m)。压缩形态的 `compact_posting_list_t::contains_atleast_one` 类似但直接线性扫 id_offsets[]，因为小列表没必要用 iterator。

### 第十步：kill switch 与对象生命周期

`destroy_list(void*& obj)` 根据打标决定 `free`（压缩，malloc 分配）还是 `delete`（展开，new 分配），最后把 obj 置 nullptr。`to_expanded_plists` 里展开出来的 posting_list_t 被收进 expanded_plists，调用方在结束时逐个 delete——这些是临时对象，不写回原索引。这套生命周期纪律保证压缩列表在查询期间不会被永久展开，只在内存里短暂存在。

### 第十一步：为什么查询接口要统一

`block_intersector_t`、`get_exact_matches`、`get_phrase_matches`、`get_matching_array_indices` 全部先调 `to_expanded_plists`，把压缩与展开统一成 `posting_list_t*`，然后用同一套 iterator 逻辑。代价是每次查询压缩词都要付一次展开成本，换来的是查询代码只需维护一套。对压缩列表而言展开的是小列表，成本可控；对大列表而言本来就是展开形态，零成本。

## 一次操作里数据怎么变

以「词 hello 的倒排列表原本是压缩形态，含 id 3（位置 [1,4]）与 id 9（位置 [2]），现在 upsert id 5（位置 [3,7]）」为例：

| 步 | 形态 | 数据 | 说明 |
|---|---|---|---|
| 0 | 压缩 | `[2,1,4,3, 1,2,9]` | 格式：位置数、位置、id |
| 1 | 判定 | 3 个 id，5 个位置 | `2 + 5 = 7 < 64`，保持压缩 |
| 2 | upsert id=5 | 找到 existing_id=9 > 5 | 在 id=9 段前插入 |
| 3 | 搬移 | 右移 4 格（2+位置数2） | 腾出 `num_offsets=2` 的空间 |
| 4 | 写入 | `[2,1,4,3, 2,3,7,5, 1,2,9]` | 新段插在中间，id 有序 |
| 5 | 查询展开 | ids=[3,5,9], offsets=[1,4,3,7,2] | offset_index=[0,2,4] |

若继续插入直到位置数超过 64，列表升级成 `posting_list_t`：root_block 装下所有 id 与位置，超过 256 个 id 时 split 成两块。整个升级过程不改词的 key，只改 value 的内存表示。这也是「压缩/展开」对查询透明的原因——ART 叶子挂的 `void*` 通过最低位标记告诉调用方当前是哪种形态，上层一律先经 `to_expanded_plists` 再操作。

### 删除触发的收缩路径

与升级对称的是收缩：当展开列表经过一系列 erase 后只剩一个块、且 `2 * size() + offsets长度` 回落到阈值以内，`posting.cpp` 会分配一个压缩对象、拷回 ids 与 offsets，再把叶子的指针打上压缩标记。`erase` 本身的块合并逻辑（不足半满就向相邻块借元素）为收缩创造了前提——只有块数降到 1 才可能压回去。升级与收缩两个方向都由同一个阈值控制，不存在迟滞区间，所以恰好在阈值附近反复 upsert/erase 的词可能来回转换形态；每次转换都要 malloc/free 一块内存，这是阈值设计的一个潜在抖动点。

### 三种 upsert 分支的代价对照

| 场景 | 触发条件 | 搬动范围 | 复杂度 |
|---|---|---|---|
| 追加 | `id > ids.last()` 或空 | 无搬动，纯 append | O(位置数) |
| 中间插入 | id 不存在且在范围内 | 块内 offset_index 与 offsets 右移 | O(块大小) |
| 更新已有 id | id 已存在 | 位置数相同则原地覆盖，不同则块内 memmove | O(块大小) |

块大小上限 256 让最坏情况的搬动量有界——这是分块相对单数组的核心收益。

### 查询路径上的两种展开

| 查询 | 入口 | 压缩形态处理 | 展开形态处理 |
|---|---|---|---|
| 交集 | `block_intersector_t` | `to_expanded_plists` 展开后统一 block_intersect | 直接用 |
| 判交 | `contains_atleast_one` | 压缩版线性扫 | iterator 双指针 |
| 短语匹配 | `get_phrase_matches` | 展开后用 iterator 取 offsets | 直接用 |

## 关键取舍

### 取舍一：分块 vs 单数组

分块的追加是 O(1)（尾块纯 append），中间插入 O(256)，代价是块链表与 id_block_map 的额外内存，以及跨块的 iterator 要在块边界 delete/uncompress。单数组追加快但中间插入 O(n)。Typesense 选分块，因为文档 id 写入虽常单调递增，更新同一文档的词位置却可能落到中间。

### 取舍二：压缩形态 vs 统一用 posting_list_t

压缩把稀疏词的固定开销从「三个数组 + map 项」降到「4 字节头 + 紧凑柔性数组」，代价是 upsert 要在柔性数组上手工搬移、查询要先展开。阈值 64 是这两者之间的经验平衡点：`2 + 位置数` 小于 64 时压缩更省，否则分块的插入收益更大。

### 取舍三：指针打标 vs 联合体/虚基类

用最低位打标让同一个 `void*` 能表示两种形态，零额外字节；代价是 `destroy_list` 必须记得 `free` 与 `delete` 分开，且任何解引用前都要 `COMPACT_POSTING_PTR` 清位。这是典型的 C 风格技巧，换来内存但把正确性交给调用纪律。

### 取舍四：查询时展开 vs 两套查询实现

统一展开让查询代码只有一套，代价是压缩词每次查询都要分配临时 posting_list_t。考虑到压缩词本身很小，这个成本可接受；若要避免，就得为每种查询写两份逻辑，维护成本更高。

### 取舍五：id_block_map 用 std::map vs 二分数组

`std::map` 让定位块是 O(log 块数) 且插入删除方便，代价是每块一个红黑树节点。对块数不多的列表，这个开销可控；换成数组二分需要自己处理块的增删位移。

## 边界与常见误解

**误解一：以为 block 的三个数组都是有序的。** `ids` 与 `offset_index` 有序，`offsets` 是位置序列、无序；注释专门写明「IDs and Mappings are sorted integers, while offsets are not sorted」。

**误解二：以为 upsert 中间插入会搬动整条列表。** 它只搬动所在块内的 offset_index 与 offsets；块满时靠 split 把元素分到两块，不会触及兄弟块。

**误解三：以为 `id_block_map` 的键是块内任意 id。** 它只记录每块的最后一个 id，注释明确 MUST be ordered，这样 lower_bound 才能定位 id 所属块。

**误解四：以为压缩列表能直接参与 block_intersect。** 不能；`to_expanded_plists` 会先 `to_full_posting_list` 展开成 posting_list_t，展开出的临时对象由 expanded_plists 负责 delete。

**误解五：以为 `compact_posting_list_t` 用 delete 释放。** 它由 malloc 分配，`destroy_list` 必须用 free；用 delete 是未定义行为。

**误解六：以为 `insert_and_shift_offset_index` 只挪 offset_index。** 它先 memmove 给新 id 腾位置，再把后面所有 offset_index 值加上 num_offsets——两件事必须一起做，否则后续 id 的位置区间会错位。

**误解七：以为阈值 64 是 id 数上限。** 它估算的是 `2 × id 数 + 位置数`，`COMPACT_LIST_THRESHOLD_LENGTH` 判断的是整条压缩表示的字节规模，不是 id 个数。

**误解八：以为升级与收缩之间有时间迟滞。** 两个方向都由同一个阈值 64 控制；在阈值附近反复 upsert/erase 的词会来回转换形态，每次都要重新分配与释放内存。

**误解九：以为 id 在块内插入后立刻保持有序。** `block_t::upsert` 的中间插入分支先 `ids.append(id)`，此刻 ids 暂时无序；只有随后 `posting_list_t::upsert` 调用 `split_block` 把元素按中点均分后，两半各自才恢复有序。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/posting_list.h` | `block_t` | ids/offset_index/offsets 三数组与 next |
| `include/posting_list.h` | `id_block_map` | 每块最后 id 到块指针的有序映射 |
| `src/posting_list.cpp` | `upsert` | 定位块、happy path、块满分裂 |
| `src/posting_list.cpp` | `insert_and_shift_offset_index` | 中间插入时同时挪 id 与 offset |
| `src/posting_list.cpp` | `split_block` | 块满时三数组各切两半 |
| `src/posting_list.cpp` | `contains_atleast_one` | iterator 与目标 id 的双指针判定 |
| `include/posting.h` | `compact_posting_list_t` | 压缩格式头部与柔性数组 |
| `include/posting.h` | `IS_COMPACT_POSTING` | 指针最低位打标 |
| `src/posting.cpp` | `create` | 压缩列表的分配与逐 id 写入 |
| `src/posting.cpp` | `to_full_posting_list` | 压缩到展开的还原 |
| `src/posting.cpp` | `to_expanded_plists` | 两种形态统一成 posting_list_t |
| `src/posting.cpp` | `destroy_list` | free 与 delete 的分流 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`posting_list_t`、`compact_posting_list_t` 全部符号出处。
- [Typesense DESIGN.md](https://github.com/typesense/typesense/blob/master/DESIGN.md)：倒排索引整体设计与内存布局的背景。
- [RocksDB 与倒排索引设计](https://github.com/facebook/rocksdb/wiki)：LSM 存储与倒排列表追加模式的对照。
- [Pointer tagging 技术](https://en.wikipedia.org/wiki/Pointer_tagging)：指针最低位打标的通用原理，对应 `IS_COMPACT_POSTING` 系列宏。
- [C 柔性数组成员](https://en.cppreference.com/w/c/language/struct.html)：`uint32_t id_offsets[]` 的分配与对齐约定。

## 与主核 / AI 的关系

主核（`engine/db/`）把倒排写进段文件、段头显式记录 dict/post 边界；Typesense 把倒排放内存里，用小列表压缩与大列表分块在内存效率与更新成本之间取平衡。五条工程启示：

1. **为不同规模准备不同表示。** 同一个逻辑结构在稀疏时用紧凑数组、稠密时分块，比一种表示走到底更省；但要明确切换阈值与互转路径，否则两种表示会漂移。
2. **固定上限换有界更新成本。** BLOCK_MAX_ELEMENTS=256 让最坏插入搬移有界，这是「把 O(n) 变成 O(块大小)」的标准手法。
3. **打标指针要配生命周期纪律。** 最低位打标零成本，但释放时必须分流 free/delete；给 agent 写这类代码时要把「分配方式与释放方式成对」写进约定。
4. **查询接口统一比实现统一更重要。** to_expanded_plists 让上层只写一套查询逻辑，临时展开的成本由小列表承担，是「用局部开销换全局简洁」的好例子。
5. **搬移函数要把不变量写进注释。** insert_and_shift_offset_index 同时挪 id 与 offset，少一步就静默错位；这类核心不变量应当在代码审查清单里单独列出。
