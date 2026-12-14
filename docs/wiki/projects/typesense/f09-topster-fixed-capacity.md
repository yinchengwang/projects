---
project: typesense
feature: topster-fixed-capacity
title: Topster 固定容量收集与排序：小顶堆、重复键替换与分组两阶段
page_type: feature
schema_version: 2
refs:
  - path: include/topster.h
    symbols: [Topster, KV, MAX_SIZE, add, is_smaller, is_greater, sort, distinct, group_kv_map, kv_map, swapMe]
  - path: src/index.cpp
    symbols: [aggregate_topster, do_filtering, search_all_candidates, topster]
  - path: src/collection.cpp
    symbols: [populate_result_kvs, distinct, getKV, group_topster]
  - path: test/topster_test.cpp
    symbols: [MaxIntValues, StableSorting]
---

# Topster 固定容量收集与排序：小顶堆、重复键替换与分组两阶段

## 先讲个场景

一次搜索扫过几万个候选文档，每个候选都带一个综合分数。用户只要前 20 条。最直觉的做法是把所有候选塞进一个数组，扫完再用 `std::sort` 排一次取前 20——但几万个 `KV` 结构体每条都带 `scores[3]`、`query_indices` 指针，物化整份数组的内存和排序开销都不小；而并发搜索时每个线程都要一份，成本再乘上线程数。

Typesense 的做法是让收集阶段就只保留前 K 个：`Topster` 用一块预分配的 `KV data[capacity]` 加一组指针 `KV** kvs` 维护一个容量为 `MAX_SIZE` 的小顶堆，扫候选时每来一个新的就判断「能不能进前 K」——能进就替换堆顶并下沉，不能进直接丢掉。扫描结束时堆里恰好是最优的 K 个，最后再 `sort()` 一次得到有序结果。这就是「固定容量收集 + 末端排序」两阶段：收集阶段内存与候选总数无关，只与 K 有关；排序阶段只排这 K 个，代价极低。

这一页把 Topster 从结构体布局、`add` 的插入与淘汰、重复键处理、到 distinct 分组模式的两阶段归并逐层拆开，回答三个问题：为什么用指针数组而不是直接挪 `KV`、同一个文档多次命中时怎么去重、以及分组（`group_by`）为什么不能在流式阶段完成。

## 一句话职责

`Topster` 是一个固定容量的小顶堆收集器：构造时预分配 `MAX_SIZE` 个 `KV` 与等量的指针，`add` 把新候选按 `(scores[0], scores[1], scores[2], key)` 比较后决定是否替换堆顶，`kv_map` 处理同 key 去重，`group_kv_map` 在 distinct 模式下按 `distinct_key` 分桶，扫描结束后 `sort()` 把前 K 个排成有序结果。

## 机制是什么

### 为什么是「小顶堆 + 末端排序」

小顶堆的堆顶是当前 K 个里最差的那个。新候选进来时，先跟堆顶比：比堆顶还差（`is_smaller`）就直接丢弃；否则替换堆顶并下沉，重新维持「堆顶最差」的性质。这个判断让收集阶段不用碰任何比堆顶差的候选，内存始终固定在 `MAX_SIZE`。扫描完成后调 `sort()` 对 `kvs[0..size)` 做 `std::stable_sort`，得到从好到差的有序数组。收集阶段负责「筛出前 K」，排序阶段负责「给这 K 个定序」，职责分离。

### 数组与指针数组分工

`data = new KV[capacity]` 是一块连续内存，每个槽初始化好 `array_index = i`；`kvs = new KV*[capacity]`，`kvs[i] = &data[i]`。堆调整只交换 `kvs` 里的指针，不挪动 `KV` 实体。原因有两个：一是 `KV` 带 `query_indices` 指针和三个分数，拷贝成本高；二是别处持有 `KV*` 时希望它稳定（比如 `kv_map` 里存的就是 `KV*`）。`swapMe` 交换两个槽的指针后还互换两边的 `array_index`，保证每个 `KV` 里的 `array_index` 始终等于它在 `kvs` 里的位置——这是后面按 `array_index` 定位替换的基础。

### 去重靠 kv_map 而不是扫描

非 distinct 模式下，`kv_map` 是 `unordered_map<uint64_t, KV*>`，key 到当前堆内 `KV*` 的映射。新候选的 key 若已存在，说明同一个文档被多次命中：比较新旧分数，新的更差就丢弃；否则替换旧 `KV` 所在槽并下沉。这样同一文档只占一个堆槽，不会因命中多个词而重复出现。注意去重发生在收集阶段而非结果阶段，避免堆里塞满同一个文档的多个副本挤掉真正不同的候选。

### distinct 模式是分组而非流式

`distinct` 非 0 时，`add` 完全走另一条路：按 `kv->distinct_key` 在 `group_kv_map` 里找一个 `Topster*`，找到就把候选递给这个子 Topster 继续 `add`，找不到就新建一个容量为 `distinct` 的子 Topster。源码注释写得很直白——「Grouping cannot be a streaming operation」，必须先按组聚合。原因是要取每组最优的代表，必须等该组所有候选都到齐才能定；流式阶段只能把候选归堆，不能决定全局前 K 组。

## 数据结构长什么样

### KV 的字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `field_id` / `query_index` / `token_bits` | 元信息 | 命中的字段、查询词序号、token 位标记 |
| `key` / `distinct_key` | `uint64_t` | 文档去重键 / 分组键 |
| `array_index` | `uint16_t` | 该 KV 在 `kvs` 指针数组里的下标 |
| `scores[3]` | `int64_t` | 匹配分 + 两个自定义排序属性 |
| `match_score_index` | `uint8_t` | 指向 `scores` 里哪一项是当前匹配分 |
| `query_indices` | `uint64_t*` | 最终聚合阶段用的查询下标数组，析构时释放 |

`key` 是文档唯一标识，`distinct_key` 是分组键；两者可以不同。`scores` 定长三项，比较用 `std::tie(scores[0], scores[1], scores[2], key)` 做字典序，key 作为最后一级 tie-breaker 保证比较全序。

### Topster 的字段

| 字段 | 作用 |
|---|---|
| `MAX_SIZE` / `size` | 容量上限 / 当前堆内元素数 |
| `data` / `kvs` | 连续 KV 存储 / 指向 KV 的指针堆数组 |
| `kv_map` | 非 distinct 下 key → KV* 的去重表 |
| `group_kv_map` | distinct 下 distinct_key → 子 Topster* 的分桶表 |
| `distinct` | 每组保留的候选数，0 表示不分组 |

构造时循环把每个 `data[i].array_index = i`、`kvs[i] = &data[i]`；析构释放 `data`、`kvs` 与 `group_kv_map` 里每个子 Topster。`clear()` 只把 `size` 归零，不重新初始化槽——复用时靠 `add` 重新填槽。

<figure class="wiki-viz" data-viz="typesense-topster-array-layout" data-kind="struct-layout" data-title="Topster 的 KV 数组与 MAX_SIZE 字段：数组按容量预分配、size 只增到上限"></figure>

### 小顶堆的不变量

`kvs[0]` 永远是当前堆内最差的 KV（按比较函数），任意节点 `kvs[i]` 不比它的两个孩子 `kvs[2i+1]`、`kvs[2i+2]` 差。这个不变量让 `is_smaller(kv, kvs[0])` 一次比较就能决定丢弃，也让替换堆顶后只需沿一条路径下沉（`SIFT_DOWN`）。`swapMe` 交换指针并同步 `array_index`，保证下沉过程中 `kv_map` 里存的指针仍然指向正确的槽。注意「不比孩子差」是按 `is_greater` 定义的：`scores` 越大越好，所以堆顶是分数最小的那个，也就是当前 K 个里最差的。一旦 `add` 在替换或上浮后忘了维护这个性质，`is_smaller(kv, kvs[0])` 的剪枝就会把本该入堆的候选误丢，错误会一路带到最终结果而无法在排序阶段补救。

### 比较是全序：key 做最后一级 tie-breaker

`is_greater`/`is_smaller` 都用 `std::tie(scores[0], scores[1], scores[2], key)` 做四元组字典序。前三项是三个排序分数，`key` 作为最后一级保证任意两条 KV 都能分出高低——否则分数完全相同的候选只能靠插入顺序决定，`std::stable_sort` 的结果就会随扫描顺序漂移。`MaxIntValues` 测试专门喂了大量「同 key、不同分数」与「同分数、不同 key」的数据，断言 key=1 最终保留的是分数 12 那版而非先到的 11，证明重复键替换走的是「更好者留下」，而 key 参与了全序比较。

### 分组模式的双层结构

distinct 模式下外层 Topster 的 `group_kv_map` 每个值是一个子 Topster（容量 `distinct`），子 Topster 自己是普通非 distinct 收集器（`distinct=0`）。于是同一分组内的候选由子 Topster 用小顶堆去去重、保留该组前 `distinct` 个；外层不直接收集 KV，只维护分桶。最终 `populate_result_kvs` 再对每个子 Topster `sort()`，取各组头名放进一个临时 `gtopster`，排序后按组序输出——这是第三层排序，决定哪 K 个组先展示。

## 怎么实现的

### 第一步：构造期分配两块数组

`Topster(size_t capacity, size_t distinct)` 初始化列表里 `MAX_SIZE(capacity), size(0), distinct(distinct)`，然后 `data = new KV[capacity]`、`kvs = new KV*[capacity]`。循环里把每个 `data[i]` 的字段清零、`array_index = i`，并让 `kvs[i] = &data[i]`。两块数组分开的理由写在注释里：「we use separate kvs for easier pointer swaps」——堆调整只动指针数组，`KV` 实体留在原地。

### 第二步：add 的快速丢弃

`add(KV* kv)` 先算 `less_than_min_heap = (size >= MAX_SIZE) && is_smaller(kv, kvs[0])`。只有「堆已满且新候选比堆顶差」才成立。非 distinct 下如果成立就直接 `return false`——这是收集阶段最热的短路，绝大多数低分候选在这里被挡掉，连 `kv_map` 都不查。

### 第三步：distinct 分流

若 `distinct` 非 0，`add` 走 `group_kv_map.find(kv->distinct_key)`：找到就调用该子 Topster 的 `add(kv)`，没找到就 `new Topster(distinct, 0)` 并插入映射，再 `add`。无论哪种都 `return true`，外层根本不维护自己的堆。注意外层 Topster 的 `MAX_SIZE` 在分组模式下不用于收集，只在外层做组间选择时才会用到（见 `populate_result_kvs` 里的 `gtopster`）。

### 第四步：重复键判定

非 distinct 下先 `kv_map.find(kv->key)`。`is_duplicate_key` 为真时取 `existing_kv = found_it->second`，若 `is_smaller(kv, existing_kv)` 就丢弃；否则记 `SIFT_DOWN = true`，`heap_op_index = existing_kv->array_index`，并从 `kv_map` 里 `erase(kvs[heap_op_index]->key)`。这样同一个 key 永远只占一个槽，分数被更新为更好的那个。

### 第五步：未满则上浮，已满则替换下沉

新 key 且 `size < MAX_SIZE` 时：`SIFT_DOWN = false`，`heap_op_index = size`，`size++`——候选写到堆尾，随后沿父链上浮。堆已满时：`SIFT_DOWN = true`，`heap_op_index = 0`，先 `erase(kvs[0]->key)` 删掉即将被替换的堆顶键。两条路径最后都 `kv_map.emplace(kv->key, kvs[heap_op_index])` 登记新键，然后 `*kvs[heap_op_index] = *kv` 把内容写进槽。

### 第六步：上浮与下沉

`SIFT_DOWN` 时从 `heap_op_index` 往下走：取左右孩子中 `is_greater` 较小的那个（小顶堆要跟较小的孩子比），若当前节点比它差就 `swapMe` 交换并继续，否则 `break`。非 `SIFT_DOWN` 时沿父链 `(i-1)/2` 上浮：若父节点比当前差就交换。`swapMe` 在交换指针后互换两个 `KV` 的 `array_index`，保证 `kv_map` 里的指针与槽位编号一致。

### 第七步：sort 与取用

`sort()` 对 `kvs[0..size)` 做 `std::stable_sort(kvs, kvs+size, is_greater)`——只在非 distinct 分支排序；子 Topster 也都是非 distinct，所以各组自己的 `sort()` 有效。取用接口 `getKeyAt(index)`、`getDistinctKeyAt(index)`、`getKV(index)` 都直接访问 `kvs[index]`，不查找。注释提醒「topster must be sorted before iterated upon to remove dead array entries」——被淘汰的旧 `KV` 还留在 `data` 里，排序把活跃条目挪到前 `size` 个，后续只读这段。

<figure class="wiki-viz" data-viz="typesense-topster-add-sift" data-kind="step-machine" data-title="add 一个新候选时的插入与淘汰：比堆顶差就丢弃、更好才替换堆顶"></figure>

<figure class="wiki-viz" data-viz="typesense-topster-distinct-fork" data-kind="flow-chart" data-title="distinct 分组模式下的去重键判定：distinct_key 参与分桶决定 group_by 何时生效"></figure>

### 第八步：并发汇总

`Index` 的并发搜索给每个线程建一个 `Topster(topster->MAX_SIZE, topster->distinct)`，各线程独立收集；搜索完调 `aggregate_topster` 把每个线程 Topster 里的 `kv_map`（distinct 时遍历各子 Topster 的 `kv_map`）逐个 `add` 到全局 Topster。由于 `add` 本身有小顶堆剪枝，汇总仍然只保留全局前 K，不需要把所有线程结果物化再排序。

## 一次操作里数据怎么变

设 `MAX_SIZE = 3`，依次加入五个候选：A(key=1, score=5)、B(key=2, score=3)、C(key=3, score=9)、D(key=4, score=1)、E(key=5, score=7)。比较只看 `scores[0]`。

| 步骤 | 动作 | 堆内（差→好） | 说明 |
|---|---|---|---|
| 1 | add A(5) | [A5] | 未满，`array_index=0`，上浮无动作 |
| 2 | add B(3) | [B3, A5] | 未满，写到槽 1，B 比父 A 差？不，3<5，小顶堆堆顶应是最小分——B3 上浮到顶 |
| 3 | add C(9) | [B3, A5, C9] | 未满，写到槽 2，9 大于父 A，不上浮 |
| 4 | add D(1) | 不变 | 堆满且 1 < 堆顶 3，`is_smaller` 成立，直接丢弃 |
| 5 | add E(7) | [A5, E7, C9] | 7 > 堆顶 3，替换堆顶 B，下沉到正确位置 |
| 6 | sort() | [C9, E7, A5] | 稳定排序，得到前 3 的有序结果 |

第 4 步是固定容量收集的核心：D 连堆都没进就被挡掉。第 5 步替换后堆顶从 B3 变成 A5——注意「堆顶最差」在分数越大越好时用最小分做堆顶，这就是小顶堆的含义。

### 五步之外的并发路径

真实搜索通常在多个分片上并行跑，每个线程拿一个 `Topster(topster->MAX_SIZE, topster->distinct)` 收集自己那一片候选。汇总时 `Index::aggregate_topster` 遍历每个线程 Topster：非 distinct 走 `kv_map`，distinct 则遍历 `group_kv_map` 里每个子 Topster 的 `kv_map`，把里面的 `KV*` 逐个 `add` 到全局 Topster。由于 `add` 自带小顶堆剪枝，汇总过程依然是 O(线程数 × 每线程 K × log K)，不需要把所有线程的候选物化成一个大数组再排序。这也是为什么 `Topster` 要提供 `MAX_SIZE` 与 `distinct` 拷贝构造语义——每个线程的收集器必须和全局 collector 用同样的容量与分组配置，否则汇总时保留的 K 个会与配置不一致。

### distinct 的组间选择细节

组间选择由 `Collection::populate_result_kvs` 完成：它新建 `gtopster(topster->MAX_SIZE)`，遍历 `group_kv_map` 的每个子 Topster，先 `sort()` 再取 `getKV(0)`（该组头名）加入 `gtopster`；`gtopster.sort()` 后按组序把每组完整的 KV 列表 `emplace_back` 到 `result_kvs`。注意 `gtopster` 的 `distinct` 参数为 0——组间选择不需要再分组，只要从各组头名里挑前 K 组。这样最终输出是「先按组头分数定组序、组内按子 Topster 排序」的两层有序结构，正好对应 `group_by` 查询的展示需求。

### 重复键命中怎么走

若第 6 步之前又来一个 A'(key=1, score=8)：`kv_map` 命中 key=1，`existing` 是堆里的 A5；8 > 5，不丢弃，`heap_op_index = existing->array_index`，删旧键登记新键，把 A' 写进 A 的槽并下沉。堆变成 [E7, A8, C9]，A 只占一个槽，不会因重复命中多占位置。若来的是 A''(key=1, score=4)，4 < 5，`is_smaller` 成立，直接丢弃，堆不变。

### distinct 模式的两阶段

设 `distinct = 2`，`MAX_SIZE = 2`，候选是 (key=10,g=1,s=5)、(key=11,g=1,s=9)、(key=12,g=1,s=3)、(key=13,g=2,s=7)、(key=14,g=3,s=2)。外层 `add` 全部走 `group_kv_map`，不进外层堆：g=1 的子 Topster 收 10/11/12，保留 [11(9),10(5)]（12 的 3 被丢）；g=2 收 [13(7)]；g=3 收 [14(2)]。收集阶段结束才做组间选择：`populate_result_kvs` 对每个子 Topster `sort()`，取各组头（11(9)、13(7)、14(2)）放进 `gtopster(MAX_SIZE)`，排序取前两组 [g1,g2]，再按组把完整 KV 列表展开输出。这就是「先分组聚合、再组间排序」的两阶段，不能在流式阶段定生死。

## 关键取舍

### 取舍一：固定容量 vs 全量排序

固定容量把收集内存从 O(候选总数) 降到 O(K)，代价是只能得到前 K 而拿不到完整排名——搜索场景只要前几页，这个代价可以接受。`StableSorting` 测试还验证了不同容量（250/500/750/1000）下前 K 的相对顺序保持一致，说明小顶堆剪枝不会改变排序结果。

### 取舍二：指针堆 vs 挪 KV

交换指针比重排 KV 实体便宜，且 `kv_map` 里的指针稳定；代价是要额外维护 `array_index` 与指针的一致性，`swapMe` 必须同时更新两边，漏一处就会让后续替换写错槽。这是用复杂度换性能的典型。

### 取舍三：收集期去重 vs 结果期去重

`kv_map` 在收集期去重，避免同一个文档的多词命中挤掉别的候选；代价是每次 `add` 多一次哈希查找。若放到结果期去重，堆里会塞满重复 key，前 K 可能被单一文档占满——那显然不是用户要的结果。

### 取舍四：分组必须离线

distinct 模式放弃流式，先把候选按组收集齐再选组；代价是 `group_kv_map` 可能持有远多于 K 的分组（有多少组就有多少子 Topster）。换来的是「每组最优代表」语义正确——若流式地丢弃当前较差组的候选，后面的高分候选就再也进不来了。

## 边界与常见误解

**误解一：以为 Topster 收集阶段就输出有序结果。** 收集阶段只维护小顶堆，`kvs[0]` 是最差的那个；必须调 `sort()` 才得到从好到差的有序数组。`getKeyAt` 直接读 `kvs[index]`，排序前读到的不是按分数排列的。

**误解二：以为堆里放的是 KV 实体、交换也挪实体。** 实际交换的是 `kvs` 里的指针，`data` 里的 KV 不动；`swapMe` 同时互换两边的 `array_index` 来维持映射。若只交换指针不更新 `array_index`，`kv_map` 定位的槽就会错位。

**误解三：以为重复 key 会多占槽。** `kv_map` 保证同一 key 只有一个槽；新分数更好就替换、更差就丢弃。同一文档被多个查询词命中不会在结果里出现多次。

**误解四：以为 distinct 模式用外层堆决定哪 K 个组胜出。** 外层 `add` 只按 `distinct_key` 把候选分给子 Topster，不进外层堆；组间选择发生在 `populate_result_kvs` 里，它另建一个 `gtopster` 取各组头名排序。

**误解五：以为 clear() 会把堆清空重置。** `clear()` 只把 `size = 0`，不重新初始化 `data` 槽或清空 `kv_map`——复用时必须确认调用方重新初始化了这些状态，否则残留的映射会影响后续 `add` 的去重判定。

**误解六：以为分数比较只看匹配分。** `is_greater`/`is_smaller` 用 `std::tie(scores[0], scores[1], scores[2], key)` 四项字典序，`match_score_index` 指出 `scores` 里哪一项是当前的文本匹配分，可以让排序字段切换时复用同一套比较逻辑。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/topster.h` | `KV` | 候选条目字段与三项分数 |
| `include/topster.h` | `Topster`、`MAX_SIZE`、`size` | 固定容量收集器与两块数组 |
| `include/topster.h` | `add`、`is_smaller`、`is_greater` | 小顶堆的剪枝、替换与比较 |
| `include/topster.h` | `swapMe`、`array_index` | 指针交换时维持槽位映射 |
| `include/topster.h` | `kv_map`、`group_kv_map`、`distinct` | 去重与分组两条路径 |
| `include/topster.h` | `sort`、`getKV`、`getDistinctKeyAt` | 末端排序与结果取用 |
| `src/index.cpp` | `aggregate_topster` | 多线程 Topster 汇总到全局 |
| `src/collection.cpp` | `populate_result_kvs` | distinct 下按组选头名再展开 |
| `test/topster_test.cpp` | `MaxIntValues`、`StableSorting` | 去重/极值/不同容量顺序一致性测试 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`Topster`、`KV` 全部符号出处。
- [Top-K 选择与堆](https://en.wikipedia.org/wiki/Binary_heap)：小顶堆维护前 K 个元素的经典做法。
- [std::stable_sort](https://en.cppreference.com/w/cpp/algorithm/stable_sort)：末端稳定排序，对应 `StableSorting` 测试。
- [Typesense DESIGN.md](https://github.com/typesense/typesense/blob/master/DESIGN.md)：排序与分组设计背景。

## 与主核 / AI 的关系

主核（`engine/db/`）的 Top-K 通常靠全量打分后排序；Typesense 把收集与排序拆成两阶段，让收集阶段的内存与候选数解耦。五条工程启示：

1. **两阶段比一步到位更省。** 收集只保留前 K、末端才排序；给 agent 设计检索管线时，先问「用户要的是完整排名还是前几页」。
2. **指针堆与实体数组分离。** 交换指针成本低、外部持有指针稳定，代价是要维护槽位映射的一致性；这类「多索引指向同一实体」的结构要把不变量写进每个修改路径。
3. **去重要早于容量淘汰。** 若重复 key 占满堆，真正不同的候选会被挤掉；收集期哈希去重是必要的。
4. **分组不能流式剪枝。** 要让每组都有机会，必须先按组聚合再选组；把「先分组后排序」写成两阶段，别试图在流式里提前淘汰整组。
5. **用测试守住顺序不变量。** `StableSorting` 用不同容量验证前 K 顺序一致，说明剪枝不能改变最终排序——这类性质靠测试比靠代码阅读更可靠。
