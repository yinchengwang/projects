---
project: typesense
feature: id-list-segment-filter
title: 过滤用的 id_list_t 分段：轻量块链、非最大推进与 compact/full 互补
page_type: feature
schema_version: 2
refs:
  - path: include/id_list.h
    symbols: [id_list_t, block_t, iterator_t, result_iter_state_t, advance_non_largest, block_intersect, take_id, at_end]
  - path: src/id_list.cpp
    symbols: [advance_non_largest, advance_non_largest2, skip_to, split_block, upsert, erase, intersect, take_id]
  - path: include/ids_t.h
    symbols: [ids_t, compact_id_list_t, IS_COMPACT_IDS, COMPACT_LIST_THRESHOLD_LENGTH, MAX_BLOCK_ELEMENTS, block_intersector_t]
  - path: src/ids_t.cpp
    symbols: [upsert, erase, to_full_ids_list, to_expanded_id_lists, destroy_list]
  - path: include/posting_list.h
    symbols: [posting_list_t, block_t, offset_index, offsets]
  - path: src/index.cpp
    symbols: [do_filtering, seq_ids]
---

# 过滤用的 id_list_t 分段：轻量块链、非最大推进与 compact/full 互补

## 先讲个场景

用户搜「手机 并且 价格 > 3000 并且 品牌 = Apple」。带文本的倒排列表里，每个词除了文档 id 还要存词在字段里的位置偏移，用来算邻近度和高亮。但过滤条件不一样：`price > 3000` 只关心哪些文档 id 满足，压根不需要「价格出现在第几个字符」这种位置信息。如果过滤也套用倒排列表那套带偏移的结构，每条数值等于一个值的文档集合都要多存一份用不上的偏移数组，百万文档下这是实打实的浪费。

Typesense 为此准备了两套同构但轻重不同的分段列表：带词偏移的 `posting_list_t` 服务文本检索，不带偏移的 `id_list_t` 服务过滤与全序 id 集合。两者都是「块链 + 每块有序 id 数组 + 按末 id 建索引」的形状，所以求交、求并的归并原语可以共用；但 `id_list_t` 的块只留一个 `sorted_array ids`，比倒排块少了一整套 `offset_index` 与 `offsets`。更进一步的优化是 `compact_id_list_t`：当文档 id 很少（不超过阈值 64）时，连块链都不建，直接一段连续的 `uint32_t ids[]` 搞定。

这一页把这层「过滤专用」的 ID 列表从结构、分段增长、compact/full 互转、到求交里的非最大推进逐层拆开，回答三个问题：为什么过滤列表比倒排列表轻、块是怎么随写入分裂与合并的、以及三个过滤条件求交时迭代器究竟怎么走。

## 一句话职责

`id_list_t` 是一个只存有序文档 id 的分段块链：每块用 `sorted_array ids` 存 id、`next` 串成链，`id_block_map` 按每块末 id 支持按值定位；它提供 `advance_non_largest` 等归并原语和 `block_intersect` 模板，让多个过滤条件的 id 集合能按「推进非最大者」的方式收敛求交。小规模集合则由 `compact_id_list_t` 用一段连续数组表示，超过阈值才升级为块链。

## 机制是什么

### 过滤集合只要 id，不要位置

`posting_list_t::block_t` 里有三个数组：`ids`（文档 id）、`offset_index`（id 到偏移段的映射）、`offsets`（词出现位置），布局是 `[ids...mappings..offsets]`。`id_list_t::block_t` 只有一个 `sorted_array ids` 加一个 `next` 指针。这个差别不是省略，而是语义决定的：邻近度打分要问「两个词在文档里挨得多近」，必须知道位置；而 `price > 3000` 的答案是「哪些文档符合」，位置毫无意义。少存两份数组，过滤索引的内存占用直接降一个量级。

### 分段的理由是追加与随机定位

一个过滤值可能对应几万个 id，全放进一个大数组，每次新文档写入都要整体搬移；全用链式单节点，又没法按 id 快速跳到大致位置。`id_list_t` 的折中是固定容量块：`BLOCK_MAX_ELEMENTS` 是构造参数，块满就分裂成两半，块空了就从相邻块搬运补齐。`id_block_map` 是一张 `std::map<last_id_t, block_t*>`，键是每块的末 id，值是指向块的指针——它必须有序，于是 `lower_bound(id)` 能直接定位「这个 id 应该落在哪一块」。

### 两种表示按规模切换

`ids_t` 把一个 void 指针的最低位当标记：`IS_COMPACT_IDS` 测最低位，`SET_COMPACT_IDS` 置位，`RAW_IDS_PTR` 清位。低位为 1 表示这是 `compact_id_list_t`（连续数组），为 0 表示是展开的 `id_list_t`（块链）。这个指针打标技巧让上层不必额外带一个类型字段。`COMPACT_LIST_THRESHOLD_LENGTH = 64` 是切换门槛：短列表用连续数组省掉块对象开销，长列表用块链保证追加不搬移。

### 求交靠推进非最大者

多路有序集合求交的经典做法：看各迭代器当前 id 是否相等，相等就输出并全部推进；不等就把「不是最大的那几个」跳到当前最大值。`id_list_t` 把这个动作写成 `advance_non_largest`——先扫一遍找 `greatest_value`，再把所有 `id() != greatest_value` 的迭代器 `skip_to(greatest_value)`。每条列表内部有序，跳跃就跳过不可能相等的小 id；哪条先耗尽，`at_end` 就判终止。这套逻辑与 `posting_list_t` 的同名原语一致，只是元素更轻。

<figure class="wiki-viz" data-viz="typesense-id-list-block-layout" data-kind="struct-layout" data-title="id_list_t::block_t 与 posting_list block 的字段差异：过滤列表不带词偏移，为什么更轻"></figure>

## 数据结构长什么样

### block_t 的字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `ids` | `sorted_array` | 块内有序文档 id，位压缩存储 |
| `next` | `block_t*` | 指向下一块， nullptr 表示链尾 |

`size()` 直接返回 `ids.getLength()`。对比 `posting_list_t::block_t` 的 `ids`/`offset_index`/`offsets` 三数组，`id_list_t` 的块只有一份 id 数据——这就是「过滤专用轻结构」的全部体现。块容量 `BLOCK_MAX_ELEMENTS` 存在 `id_list_t` 实例上而不是块上，构造时传入且必须大于 1，否则抛异常。倒排块要存位置是因为邻近度打分要问「两个词在文档里挨得多近」；过滤列表只回答「哪些文档符合」，那两个数组在这里是纯粹的浪费，省掉它们就是这套结构存在的理由。

### iterator_t 的字段

| 字段 | 作用 |
|---|---|
| `curr_block` / `end_block` | 当前块与终止块（半开区间） |
| `curr_index` | 块内游标 |
| `ids` | `curr_block->ids.uncompress()` 得到的裸数组 |

迭代器持有解压后的裸数组 `ids`，`id()` 就是 `ids[curr_index]`，O(1)。`next()` 到块尾时切到 `next` 块、释放旧数组、重新 uncompress。`skip_to(id)` 先按 `curr_block->ids.last()` 判断能否跳整块，再在块内推进 `curr_index`——这就是非最大推进能高效跳跃的原因。构造时只有 `curr_block != end_block` 才 uncompress；析构函数 `delete [] ids` 释放裸数组；move 构造把 rhs 的指针置空，避免双重释放。半开区间 `[start, end)` 的设计让并行切窗能对每段迭代器独立构造，不必互相通知边界。

### id_block_map 与 last_id_t

`last_id_t` 是 `uint32_t` 的别名。`id_block_map` 是一张 `std::map<last_id_t, block_t*>`，记录每块末 id 到块指针的映射，键有序，所以 `lower_bound(id)` 能直接定位「这个 id 应该落在哪一块」；块链长度就等于它的 size。写入或删除改变某块末 id 时，必须 `erase(before_last_id)` 再 `emplace(after_last_id, block)` 同步这张表——漏了这一步，`lower_bound` 就会指到过期块。这张索引是整个分段结构能做随机定位的关键：没有它，按 id 找块只能从头扫链。

### compact_id_list_t 的布局

`compact_id_list_t` 用 `uint8_t length`、`uint16_t capacity` 加柔性数组 `uint32_t ids[]`。特意让 length 是 1 字节、capacity 是 2 字节，使后面的 `ids` 落在 4 字节对齐位置。`create` 用 malloc 一次分配「结构头 + num_ids 个 uint32_t」，逐条 upsert 保持有序。`contains`/`erase` 都从下标 0 线性扫，遇到 `ids[i] > id` 就提前返回——对不超过 64 个 id 的集合，线性扫描比建块索引更划算。它提供 `contains`、`upsert`、`erase`、`to_full_ids_list` 等与块链对等的接口，让上层用 `IS_COMPACT_IDS` 分流后逻辑一致。

### result_iter_state_t

`block_intersect` 用到的迭代状态带两个外部数组：`excluded_result_ids`（排除集）与 `filter_ids`（过滤集），外加三个游标 `excluded_result_ids_index`、`filter_ids_index`、`index`。`take_id` 先用 `binary_search` 查排除集，命中就返回 false；再用 `binary_search` 查过滤集，返回是否在集内；两集都空则直接 true。注意过滤集这里参与的是「当前 id 该不该输出」，不改变迭代器的推进节奏——被过滤掉的 id 仍会被推进越过，否则归并会卡住。

<figure class="wiki-viz" data-viz="typesense-id-list-advance-non-largest" data-kind="step-machine" data-title="advance_non_largest 推进多个过滤迭代器：每次只推进不是最大的那个 ID"></figure>

## 怎么实现的

### 块的 upsert：定位、追加或分裂

`id_list_t::upsert(id)` 先用 `id_block_map.lower_bound(id)` 定位块：表空就落 `root_block`；否则取 `lower_bound` 指向的块，若已到末尾就取 `rbegin()->second`（最后一块）。块没满就直接 `upsert_block->upsert(id)`，块内 `sorted_array::append` 保持有序，并更新末 id 映射。块满了分两条：若这是最后一块且新 id 大于当前末 id，直接新建一块挂到尾部；否则先往当前块插入再 `split_block`，把元素均分到两块，同时更新两块的末 id 映射。

### split_block 的均分

`split_block` 取 `src_block->ids.uncompress()`，算前半长度 `size()/2`、后半是剩余，分别 `load` 回源块与目标块，最后释放裸数组。均分而非「塞满前块」，是为了让两半容量均衡，后续插入不会因为某块过满频繁再分裂。

### erase 的收缩与回填

`id_list_t::erase(id)` 同样用 `lower_bound` 定位，再 `erase_block->erase(id)`。块变空时：非根块直接从链里摘除并 delete；根块不能空（否则链头断），若后面还有块就从下一块搬一半过来（`merge_adjacent_blocks`）。块剩余量低于 `BLOCK_MAX_ELEMENTS/2` 且有后继时，若两块合起来不超过容量就整块合并、删掉后继；否则只搬 `BLOCK_MAX_ELEMENTS/2` 个 id，保证不出现相邻块大小「翻转」。每改完末 id 都要同步 `id_block_map`。

### compact 的升级路径

`ids_t::upsert(obj, id)` 处理指针的低位标记。若当前是 compact：先让 `compact_id_list_t::upsert` 尝试插入，它返回「还差多少容量」。差值为 0 就结束；否则若「现容量 + 差值」超过 `COMPACT_LIST_THRESHOLD_LENGTH`，就 `to_full_ids_list()` 转成块链、free 旧内存、obj 指向块链；否则按 1.3 倍扩容（封顶 64）、realloc 后重插一次。这块逻辑保证短列表尽量待在连续数组里，长列表才付块链成本。

### compact 的降级路径

`ids_t::erase` 反向操作：compact 列表长度跌破 `capacity/2` 就 realloc 缩容；full 列表若退化到「只剩一块且该块 size 不超过 64」，就 uncompress 后 `compact_id_list_t::create` 转回 compact，delete 掉块链。因此同一个数值的文档集合会在增删之间自动在两种表示间来回切换，上层无感。

### 迭代器的推进原语

`advance_all` 对所有迭代器 `next()`；`advance_all2` 是两条的特化。`skip_to(id)` 先按块末 id 跳块、再在块内推 `curr_index`。`at_end` 只要有一条迭代器无效就返回 true（交集终止），`at_end2` 是两条版本。`equals` 检查所有相邻迭代器 id 相同，`equals2` 只比两条。这些原语同时被 `intersect`（物化结果）和 `block_intersect`（回调式）复用。

### advance_non_largest 的两阶段

先扫所有迭代器找 `greatest_value`，再把每个 `id() != greatest_value` 的迭代器 `skip_to(greatest_value)`。两条特化 `advance_non_largest2` 直接比较两条、把小的那条跳到大的 id。求交循环里：相等就输出当前 id 并 `advance_all`，不等就 `advance_non_largest` 追赶。这样每个小 id 都被批量跳过，不用逐个比较。

### block_intersect 的回调与短路

`id_list_t::block_intersect` 是按迭代器数量分派的模板：0 条直接结束，1 条遍历每条并 `take_id` 过滤后回调 `func`，2 条用 `at_end2`/`equals2`/`advance_all2`/`advance_non_largest2`，其余用通用版。它也是 `ids_t::block_intersector_t::intersect` 的底层——后者按块数切窗、把窗口分给线程池并行跑，每个窗口内仍走这套回调。上层 `do_filtering` 则会把各条件结果 uncompress 成 `uint32_t*`，用 `ArrayUtils::and_scalar` 逐条件求交，得到最终的 `filter_ids` 数组。

## 一次操作里数据怎么变

以三个过滤条件求交为例：条件 A 命中 id `[3, 9, 12]`，B 命中 `[5, 9, 20]`，C 命中 `[9, 12, 20]`。三条列表各自的迭代器当前 id 是 A=3、B=5、C=9。求交由 `index.cpp` 的 `do_filtering` 先把每个条件求值成一段 `uint32_t*`，再用 `ArrayUtils::and_scalar` 逐条件求交得到最终 `filter_ids` 数组；底层若走块链路径，`id_list_t::intersect` 就用下面这套非最大推进把各条件的 id 集合收敛。两种消费者共享「推进非最大者」的语义，只是一个输出数组、一个回调。

| 轮次 | A | B | C | 判定 | 动作 |
|---|---|---|---|---|---|
| 1 | 3 | 5 | 9 | 不全等，最大是 9 | A、B 都 `skip_to(9)`，A→9、B→9 |
| 2 | 9 | 9 | 9 | 全等 | 输出 9，`advance_all` 三者都 next |
| 3 | 12 | 20 | 12 | 不全等，最大是 20 | A、C `skip_to(20)`，A→20、C→20 |
| 4 | 20 | 20 | 20 | 全等 | 输出 20，`advance_all` |
| 5 | 尾 | 尾 | 尾 | `at_end` 成立 | 停止 |

最终交集是 `[9, 20]`。注意第 1 轮 A=3、B=5 都被跳到 9——它们原本就不可能是交集成员，跳过无需逐个比对。这就是「推进非最大者」比「两两比较」省的地方。换句话说，求交每轮只做三件事：判全等、找最大、把非最大者跳到最大；重复的 id 因为跳过的动作被天然消掉，不需要结果集里再排序去重。

### 三条件里 `filter_ids` 与 `excluded_result_ids` 的作用

上面演示的是裸集合求交；真实查询里 `do_filtering` 还会把 `excluded_result_ids`（如 pinned 之后要排除的 id）与 `filter_ids` 交给 `result_iter_state_t`。`take_id` 在每次输出前用二分查这两张表：命中排除集就丢掉，存在过滤集就要求必须在集内。关键在于它只影响「是否输出当前 id」，不碰迭代器游标——即使一个 id 被过滤掉，它仍会被 `advance_all` 推进。若把过滤做成「推进到下一个通过过滤的 id」，求交的相等判定就会被过滤状态污染，语义会错。回调式 `block_intersect` 与物化式 `intersect` 的区别也在此：前者把通过 `take_id` 的 id 交给 `func` 就地打分，后者把 id 收进 `result_ids` 数组给上层继续处理。

### 写入一个 id 时块怎么变

假设块容量是 4，`[10, 20, 30, 40]` 已满。插入 25：`lower_bound(25)` 定位到这块，块满且 25 小于末 id 40，于是先插入成 `[10, 20, 25, 30, 40]`，再 `split_block` 均分成 `[10, 20, 25]` 与 `[30, 40]`，新块挂到链尾，`id_block_map` 里原键 40 改成 25、新增键 40。若插入的是 50（大于末 id 且是最后一块），则直接新建块放 `[50]`，两块都不均分——因为尾部追加不需要给后续块留空间。反过来若删掉 20，块变成 `[10,25,30,40]` 仍超过半满就只更新映射；若容量降到低于半满且有后继块，就从后继搬一半过来甚至整块合并，避免链上出现大量稀疏块拖慢迭代。

### compact 与 full 的来回

新建的数值集合先是一个 compact 数组。插入到第 65 个 id 时，`capacity + 1 > 64`，转成 `id_list_t` 块链：新建 `id_list_t(MAX_BLOCK_ELEMENTS=256)`，把 compact 里的 id 逐条 upsert 进去，再 free 原内存。随后删除到只剩 30 个 id、且全在一块里，`num_blocks()==1 && size()<=64` 成立，又 uncompress 后 `compact_id_list_t::create` 转回 compact。两种表示对上层 `num_tree_t` 是透明的——它只调 `ids_t::upsert`/`ids_t::erase`，不关心底下是哪种。`num_tree_t::insert` 甚至保证「同一 value 不重复挂 id」，先 `ids_t::contains` 再决定是否 upsert，这与块内 `sorted_array::contains` 的有序去重配合，守住「列表内无重复」这个求交前提。

<figure class="wiki-viz" data-viz="typesense-id-list-intersect-trace" data-kind="trace-path" data-title="三个过滤条件求交时各迭代器的推进轨迹：最短列表先耗尽就提前结束"></figure>

## 关键取舍

### 取舍一：只存 id vs 复用倒排列表

单独做一套不带偏移的 `id_list_t`，代价是多维护一份结构定义与一组近似原语；换来的是过滤集合内存大幅下降。对于可能占文档总量很大比例的数值等值集合，这笔交换很划算。查询层要做的只是把过滤结果 uncompress 成数组，和倒排候选求交。

### 取舍二：块链 vs 单数组

块链让追加只动尾部块、删除只局部搬运，代价是迭代器要跨块、每块都要 uncompress/释放裸数组。单数组访问快但每次插入搬移整条。`id_list_t` 选块链，因为过滤集合随导入持续增长，追加频率远高于随机访问。

### 取舍三：compact 阈值定在 64

阈值太小，大量中等集合付块对象开销；太大，连续数组插入搬移成本上升。64 配合 1.3 倍扩容与半量缩容，让短集合基本待在连续区，长集合才升级。低位指针打标省掉一个显式类型字段，但要求所有访问都经过 `ids_t` 的封装函数，不能裸解引用。

### 取舍四：advance_non_largest vs 逐个比较

追赶最大值而不是逐个 id 比较，减少比较次数；代价是依赖每条列表内部有序且无重复，且 `skip_to` 本身要按块末 id 跳块。在有序前提下跳跃总比逐条扫快。

## 边界与常见误解

**误解一：以为 `id_list_t` 也存词位置。** 它的块只有 `ids`，没有 `offset_index`/`offsets`；需要位置的是 `posting_list_t`。两者不能互换。

**误解二：以为 `take_id` 会推进迭代器。** 它只决定当前 id 是否输出（查排除集与过滤集），推进由 `advance_all`/`advance_non_largest` 负责。被过滤掉的 id 仍会被推进越过。

**误解三：以为 compact 与 full 是两套无关结构。** 它们由 `IS_COMPACT_IDS` 指针低位统一编址，`ids_t::upsert`/`erase` 会按阈值自动互转，上层看到的接口一致。

**误解四：以为 `advance_non_largest` 推进最大的那条。** 恰恰相反——推进的是「不是最大的」那些，把它们跳到最大值；最大的那条原地不动，等下一轮全等时一起推进。

**误解五：以为 `at_end` 要等所有迭代器都结束。** 求交里 `at_end` 是「任一条无效就停」，因为交集只要有一方没了就不可能再有公共 id；这与并集的「全部结束才停」相反。

**误解六：以为删除文档只是从大数组里抠一个洞。** `erase` 会维护 `id_block_map`、空块摘除、半满块从后继搬运，最后可能触发 compact 降级——一步都不能省，否则 `lower_bound` 会失效。具体说，`lower_bound` 是靠每块末 id 有序才成立的；末 id 映射过期后，定位会落到错误的块，`contains` 与 `upsert` 随之给出错误答案。分段结构把索引一致性分散在每次写操作里，这是它相比单数组的主要正确性负担。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/id_list.h` | `id_list_t`、`block_t`、`iterator_t` | 只存 id 的块链与迭代器字段 |
| `include/id_list.h` | `result_iter_state_t`、`block_intersect`、`take_id` | 回调式求交与过滤判定 |
| `src/id_list.cpp` | `upsert`、`split_block`、`erase` | 块的分裂、合并与末 id 映射维护 |
| `src/id_list.cpp` | `advance_non_largest`、`skip_to`、`intersect` | 非最大推进与物化求交 |
| `include/ids_t.h` | `compact_id_list_t`、`IS_COMPACT_IDS` | 短列表连续数组表示与指针打标 |
| `src/ids_t.cpp` | `ids_t::upsert`、`ids_t::erase`、`to_full_ids_list` | compact/full 按阈值互转 |
| `include/posting_list.h` | `posting_list_t::block_t` | 对照：带偏移的倒排块 |
| `src/index.cpp` | `do_filtering`、`seq_ids` | 上层过滤消费者与全序 id 集合 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`id_list_t`、`ids_t`、`posting_list_t` 全部符号出处。
- [Typesense DESIGN.md](https://github.com/typesense/typesense/blob/master/DESIGN.md)：索引结构与过滤设计背景。
- [Sorted array / 位压缩整数数组](https://en.wikipedia.org/wiki/Succinct_data_structure)：有序 id 位压缩存储的理论背景。
- [k-way merge 与集合求交](https://en.wikipedia.org/wiki/K-way_merge_algorithm)：多路有序集合归并求交的经典算法。

## 与主核 / AI 的关系

主核（`engine/db/`）里过滤通常走条件求值后与候选集做位图与；Typesense 把过滤集合做成与倒排同构但更轻的分段列表，让归并原语能复用。五条工程启示：

1. **按语义裁剪数据结构。** 过滤只要 id 就不要位置，少存两份数组换来可观的内存节省；给 agent 设计索引时先问「这个查询到底需要哪些字段」。
2. **表示随规模切换要封装在门面后。** compact/full 用指针低位打标、由 `ids_t` 统一互转，上层无感；这种「同一抽象两种表示」的模式适合做自适应存储。
3. **归并原语复用比重写更安全。** 求交、求并共享 `advance_all`/`skip_to`/`at_end`，只是终止条件不同；把原语抽出来能减少实现分歧。
4. **推进非最大者是求交的高效范式。** 跳过不可能相等的小 id，比两两比较省；前提是列表有序无重复，这个不变量必须在写入侧守住。
5. **元数据与数据要同步更新。** `id_block_map` 的末 id 映射在每次 upsert/erase 后都要重挂，漏一次就会让 `lower_bound` 定位到过期块——这是分段结构的典型正确性陷阱。
