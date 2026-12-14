---
project: typesense
feature: block-intersector-parallel
title: block_intersector 的并行交集：按块切窗、四 worker 独立推进、边界处合并
page_type: feature
schema_version: 2
refs:
  - path: include/posting.h
    symbols: [posting_t, block_intersector_t, intersect, parallelize_min_ids, expanded_plists, plists]
  - path: src/posting.cpp
    symbols: [split_lists, to_expanded_plists, num_blocks, block_of]
  - path: include/posting_list.h
    symbols: [posting_list_t, block_t, iterator_t, block_intersect, take_id, result_iter_state_t, advance_all, advance_non_largest]
  - path: src/posting_list.cpp
    symbols: [take_id, new_iterator, block_of, skip_to, advance_non_largest]
  - path: include/threadpool.h
    symbols: [ThreadPool, enqueue]
---

# block_intersector 的并行交集：按块切窗、四 worker 独立推进、边界处合并

## 先讲个场景

用户查询 `"quick brown fox"`，三个词各对应一条倒排列表，其中 `"quick"` 出现在 50 万个文档里、`"brown"` 出现在 30 万个、`"fox"` 只有 2000 个。要回答「哪些文档同时含这三个词」，最直接的做法是三条迭代器一起走：每次看三者当前 id 是否相等，相等就输出，否则把最小的推进到当前最大。这是单线程的 `block_intersect`，它在 `posting_list_t` 层已经很快——但 2000 个候选的分布可能横跨整个 id 空间，iterator 的 `skip_to` 要跳过大量块。

Typesense 的做法是把这 2000 个候选按 block 切成四段，每段交给一个 worker 独立求交，最后汇总。要点在于「切」不能随便按 id 数值等分——那样每段在不同列表里会落到不同的块边界，切点处可能漏掉或重复。正确做法是以最短列表（块数最少的那条）的块为基准：遍历它的块，每累计 `window_size = ceil(num_blocks / concurrency)` 块就切一个窗口，窗口末尾那个块的最后一个 id 作为切点，其他列表用 `block_of(id)` 找到包含该 id 的块，块区间在两侧重叠一个块以保证不漏。四个 worker 各拿一组迭代器，跑同一个 `block_intersect`，结果通过共享的 `func` 回调写出。

这一页把并行求交从构造、切窗、任务派发到结果聚合逐层拆开，并回答三个问题：为什么按块而不是按 id 切、为什么短列表排在最前、以及并发求交为什么不会重复计数。

## 一句话职责

`posting_t::block_intersector_t` 构造时把压缩/展开两种形态统一成 `posting_list_t*` 并按 `num_blocks()` 升序排序；`intersect(func, concurrency=4)` 在最小列表的 id 数超过 `parallelize_min_ids` 时用 `split_lists` 按块切成 N 个窗口、每个窗口投进 `ThreadPool` 独立跑 `block_intersect`，主线程等 `num_processed == num_non_empty` 后才返回。

## 机制是什么

### 两级求交：list 层与 block 层

求交逻辑分两层。底层 `posting_list_t::block_intersect` 接收一组 `iterator_t` 与一个 `func` 回调，按迭代器数量分三路：0 个直接返回，1 个遍历所有 id 逐个 `take_id` 后调 func，2 个与默认分支用 `equals`/`advance_non_largest` 的经典归并求交。顶层 `posting_t::block_intersector_t::intersect` 负责决定这组迭代器是整个跑还是切窗并行跑。两层共用同一个 `result_iter_state_t`，它携带排除 id 集、过滤 id 集与当前写入下标 `index`。

### 快速路径：小列表不切分

`intersect` 开头先看 `plists[0]->num_ids() < parallelize_min_ids`。`parallelize_min_ids` 默认 1，构造时可调。若最小列表的 id 数低于这个阈值，就不切窗——直接给每条列表 `new_iterator()` 组成一组，调一次 `block_intersect`，返回。切窗本身有开销（分配窗口数组、找块、投任务），列表很小时这个开销盖过并行收益。注意判断用的是「排序后第一条列表」的 id 数，也就是最短列表——求交的结果上限由最短列表决定，它小就没必要并行。

### 为什么按 num_blocks 排序

构造函数里 `std::sort(plists, [](a,b){ return a->num_blocks() < b->num_blocks(); })`。排序有两个作用：其一，`plists[0]` 成为最短列表，`intersect` 用它判断是否需要并行；其二，`split_lists` 以 `plists[0]` 的块为切窗基准——块数最少意味着窗口数最少，切出来的窗口不会比必要的更碎。若拿最长的列表切，窗口会很多，每个窗口其他列表要找的块区间也更宽，收益反而下降。

### split_lists 的切窗算法

`split_lists(concurrency, partial_its_vec)` 先用 `window_size = (num_blocks + concurrency - 1) / concurrency` 算出向上取整的窗口大小，保证窗口数不超过 concurrency。然后遍历 `plists[0]` 从 root_block 起的块链，用 `blocks_traversed` 计数；每当 `blocks_traversed % window_size == 0` 或走到最后一块，就结束一个窗口。窗口内对每个列表构造一个 iterator：

- 列表 0（基准）：`p_start_block = start_block`，`p_end_block = curr_block->next`。
- 其他列表：取 `start_block->ids.at(0)` 与 `curr_block->ids.last()` 作为 id 区间端点，用 `block_of(first_id)` 与 `block_of(end_id)` 找到包含它们的块；若两个块相同，`p_end_block = p_start_block->next`（保证窗口至少覆盖一块），否则 `p_end_block = last_block->next`。

这里的 `end_block` 都是排他上界，iterator 的 `valid()` 检查 `curr_block != end_block`，所以一个窗口恰好覆盖从 start 到 end 之前的块。相邻窗口共享边界块的做法保证切点处的 id 不会漏。

<figure class="wiki-viz" data-viz="typesense-block-intersector-split-matrix" data-kind="matrix-grid" data-title="按线程切分后的 posting_list 迭代器区间：split_lists 把列表切成 concurrency 份，各线程为什么能独立扫自己的区段"></figure>

### 四个 worker 的独立推进

`intersect` 为每个非空窗口构造一个 `result_iter_state_t` 副本 `iter_state_copy`，把 `index = i`（窗口编号）设进去，然后 `thread_pool->enqueue` 一个 lambda：调 `block_intersect(partial_its, iter_state_copy, func)`，完成后加锁 `num_processed++` 并 `cv_process.notify_one()`。主线程用 `cv_process.wait(lock, [&]{ return num_processed == num_non_empty; })` 等到所有非空窗口都完成才返回。`num_non_empty` 事先统计非空窗口数，避免空窗口永远不完成导致死锁。

### 为什么并发求交不重复计数

每个窗口的 iterator 有明确的 `[start_block, end_block)` 边界。相邻窗口在切点处共享一个块，但 `block_intersect` 的 `equals` 判定要求所有 iterator 当前 id 相等；同一个 id 若落在共享块里，可能被两个窗口都看到——但 `take_id` 只负责排除/过滤判定，不做全局去重。实际上切窗按「最短列表的块」进行，而最短列表在每个窗口的 `[start, end)` 是互斥的（end 排他），同一 id 只属于一个窗口的最短列表块区间。其他列表即使边界重叠，也必须等最短列表那个 id 出现才可能输出，因此不会重复。这是「按最短列表切窗」的深层原因，不只是为了少切几刀。

### take_id 的过滤语义

`posting_list_t::take_id(istate, id)` 做两件事：若 `excluded_result_ids_size != 0`，用 `std::binary_search` 判断 id 是否在排除集里，是则返回 false；若 `filter_ids_length != 0`，返回 id 是否在过滤集里（不在就 false）；否则返回 true。两个集合都假设有序，用二分查找。`result_iter_state_t.index` 由窗口写入，供 `func(id, its, index)` 知道当前结果来自哪个窗口——这是上层区分并行分支的钩子。

### 归并求交的核心：advance_non_largest

两个分支里 `equals2` 比较两条 iterator 的 id；不等时 `advance_non_largest2` 把较小的一条 `skip_to` 到较大的 id。默认分支 `advance_non_largest` 先找所有 iterator 的最大 id，再把其余都 `skip_to` 到它。`skip_to` 内部先用 `while (curr_block->ids.last() < id)` 跳过整块，再在块内推进索引——这让「追到最大值」的成本与跨块数相关，而不是逐 id 扫描。相等时 `advance_all` 把所有 iterator 都 next() 一次。

<figure class="wiki-viz" data-viz="typesense-block-intersector-merge-flow" data-kind="flow-chart" data-title="intersect 的边界切换与聚合分支：从快速路径到窗口聚合，局部结果写完后才进入汇总"></figure>

## 数据结构长什么样

### block_intersector_t 的字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `plists` | `vector<posting_list_t*>` | 统一形态后的倒排列表，按 num_blocks 升序 |
| `expanded_plists` | `vector<posting_list_t*>` | 从压缩形态临时展开的列表，析构时 delete |
| `iter_state` | `result_iter_state_t&` | 外部传入的过滤/排除状态与写入下标 |
| `thread_pool` | `ThreadPool*` | 任务线程池 |
| `parallelize_min_ids` | `size_t` | 并行阈值，默认 1 |

构造时先 `to_expanded_plists(raw_posting_lists, plists, expanded_plists)`，把压缩形态展开；列表数大于 1 时按 num_blocks 排序。析构只 delete expanded_plists——plists 里原本就是 posting_list_t 的指针不归它管。

### result_iter_state_t 的字段

`excluded_result_ids` 与 `excluded_result_ids_size`、`filter_ids` 与 `filter_ids_length` 是两对有序数组指针与长度；`excluded_result_ids_index`、`filter_ids_index`、`index` 是三个游标。`index` 在并行求交里被设为窗口编号，让回调知道结果来源。结构体提供默认构造与一个带排除/过滤数组的构造函数。

### 窗口的 iterator 组

`partial_its_vec` 是 `vector<vector<posting_list_t::iterator_t>>`，外层下标是窗口编号，内层是该窗口每条列表的迭代器。每个内层迭代器由 `(p_start_block, p_end_block)` 构造，`posting_list_t::new_iterator` 默认 start 为 root_block；iterator 构造时若 `curr_block != end_block` 就 uncompress 三个数组，否则保持空指针表示已结束。

### 同步变量

`num_processed`（已完成窗口数）、`num_non_empty`（非空窗口数）、`m_process`（互斥锁）、`cv_process`（条件变量）。lambda 捕获这些变量的引用，worker 完成后在锁内递增并 notify；主线程 wait 直到两者相等。这套同步保证 `intersect` 返回时所有窗口的结果都已写入。

这两把锁也与 `ThreadPool` 内部自己的 `queue_mutex` 分工不同：后者只保护任务队列的入队出队，前者只统计交集窗口的完成情况，两者互不干扰。

### 与 ids_t 并行交集的镜像关系

Typesense 仓里还有一份几乎同构的并行交集实现：`ids_t::block_intersector_t`（`include/ids_t.h`、`src/ids_t.cpp`）。它服务于纯 id 列表（数值范围索引、过滤结果集），而本文的 `posting_t::block_intersector_t` 服务于带词位置的倒排列表。两者的 `split_lists` 算法完全一致——同样的 `window_size = (num_blocks + concurrency - 1) / concurrency`、同样的 `block_of(id)` 定位、同样的条件变量等待——只是底层列表类型不同。这说明「按最短列表块切窗」是 Typesense 对并行交集的一个通用模式，而不是 posting list 的专属技巧。理解这一点，就能把本页的推理直接迁移到数值索引的求交路径。

### 回调的 index 参数如何被上层使用

`result_iter_state_t.index` 在并行分支里被设成窗口编号 i，`func(id, its, index)` 因此知道结果来自哪个窗口。上层 `collation_search`（在 `index.cpp` 里）用这个 index 把各窗口的结果写进独立槽位，避免并发写同一块内存。换句话说，框架不提供聚合，但提供了聚合所需的「分段标签」——调用方拿到 index 后可以选择按段合并、按段排序，或者干脆只关心某一段。这是「框架只做并行执行、不做结果合并」这一取舍能成立的前提。

<figure class="wiki-viz" data-viz="typesense-block-intersector-thread-timeline" data-kind="timeline-gantt" data-title="四个 worker 同时推进各自迭代器的时间轴：线程只在边界处需要合并，长列表求交为什么能接近线性加速"></figure>

## 怎么实现的

### 第一步：构造期统一形态与排序

`block_intersector_t` 的构造函数接收 `raw_posting_lists`（`vector<void*>`），先调 `to_expanded_plists`：压缩形态经 `COMPACT_POSTING_PTR` 取指针、`to_full_posting_list()` 展开并 push 到 expanded_plists；展开形态直接转 `posting_list_t*` 放入 plists。排序只在列表数大于 1 时做，比较器是 `a->num_blocks() < b->num_blocks()`。注意 `num_blocks()` 返回 `id_block_map.size()`，压缩形态展开后至少有一块。

### 第二步：快速路径的边界

`if (plists[0]->num_ids() < parallelize_min_ids)` 时走单线程。默认 `parallelize_min_ids = 1`，意味着只有最短列表至少 1 个 id 才并行；调用方可以传更大的值，让小规模求交也不切窗。快速路径构造的迭代器用 `new_iterator()` 默认从 root_block 到末尾，覆盖整条列表。

### 第三步：切窗的窗口大小

`window_size = (num_blocks + concurrency - 1) / concurrency` 是向上取整。若最短列表有 10 块、concurrency=4，window_size = 3，切点是第 3、6、9、10 块——最后一个窗口只有 1 块。这个取整保证窗口数不超过 4，但窗口大小不均。注释里的示例 `[1,2] [3,4] [5,6]` 与 `[3,5] [6]` 说明其他列表的块区间可能与基准列表不整齐对齐，所以要用 `block_of(id)` 按 id 找块而不是按块序号对应。

### 第四步：其他列表的块区间定位

对第 i 条列表（i>0），`start_block_first_id = start_block->ids.at(0)` 与 `end_block_last_id = curr_block->ids.last()` 给出基准窗口的 id 范围。`p_start_block = plists[i]->block_of(start_block_first_id)`，`last_block = plists[i]->block_of(end_block_last_id)`。`block_of` 用 `id_block_map.lower_bound(id)` 找「最后 id 至少为 id」的块——即使该 id 不存在于列表里，也会落到后续块，这个块包含「第一个不小于 id 的值」的候选位置。若 p_start_block == last_block，说明整个窗口落在同一块，上界设成它的 next（覆盖整块）；否则上界是 last_block->next。

### 第五步：任务派发与等待

每个非空窗口 `enqueue` 一个 lambda，捕获 `this, i, &func, &partial_its, &num_processed, &m_process, &cv_process`。lambda 里先复制 iter_state 并设 index=i，再调 `block_intersect`，完成后加锁递增 num_processed 并 notify。主线程在派发完所有任务后，用 `unique_lock` 与 `cv.wait(lock, pred)` 等待。注意 `num_non_empty` 是在派发循环里累计的，空窗口既不派发也不计入，避免等待条件永不成立。

### 第六步：底层 block_intersect 的三路分支

`block_intersect` 按 `its.size()` 分派：0 个直接返回；1 个遍历所有 id，`take_id` 通过就 `func(id, its, index)`；2 个与默认分支用 `at_end2`/`at_end` 判断终止，`equals2`/`equals` 判断相等，相等则 take_id + func + advance_all，不等则 advance_non_largest。两条分支返回 false 后 `intersect` 统一返回 true（表示执行成功，而非有结果）。

### 第七步：结果写入的并发安全

`func` 是调用方传入的回调，由各 worker 并发调用。上层需要保证 func 内部对共享结果结构的写入是安全的——Typesense 的做法是让 `result_iter_state_t.index` 区分窗口，上层按 index 写独立槽位，或用线程安全容器。`take_id` 本身只读 shared state，不修改，所以过滤判定可以并发。这块契约在 `block_intersector_t` 内部没有强制，属于调用方责任。

### 第八步：展开对象的生命周期

构造期从压缩形态展开的 posting_list_t 存在 expanded_plists 里，构造函数压入每个展开指针。析构时遍历 delete 它们。plists 里原本就是展开形态的指针不 delete——它们归上层索引所有。若构造时 `to_expanded_plists` 抛异常，已展开的对象可能泄漏，这是 C++ 手动生命周期管理的常见缝隙；正常路径下由析构闭环。

## 一次操作里数据怎么变

以三条列表求交、最短列表有 8 个块、concurrency=4 为例，只看五个量：

| 步 | 动作 | `num_blocks` | `window_size` | 窗口数 | 派发任务 |
|---|---|---|---|---|---|
| 0 | 构造展开与排序 | 8 / 40 / 60 | — | — | 无 |
| 1 | 快速路径判断 | 8 | — | — | 最短列表 id 数 >= min_ids，继续 |
| 2 | split_lists 切窗 | 8 | `ceil(8/4)=2` | 4 | 每窗覆盖最短列表 2 块 |
| 3 | 其他列表定位 | 40 / 60 | — | 4 | 用 block_of 找每窗的块区间 |
| 4 | 派发 worker | — | — | 4 | 每窗一个 enqueue |
| 5 | 等待与返回 | — | — | 4 | num_processed == 4 后返回 |

第 2 步是核心：窗口大小 2 让最短列表的 8 块被切成 4 段，每段 2 块。第 3 步其他列表的块数更多（40、60），但每窗只取包含该 id 范围的块，不扫全表。

### 一次求交的完整游标轨迹

把三条列表的当前 id 展开，能看清 `advance_non_largest` 如何收敛。假设某窗口内三个 iterator 的当前 id 分别是 10、10、3：

| 轮次 | A 当前 | B 当前 | C 当前 | 判定 | 动作 |
|---|---|---|---|---|---|
| 1 | 10 | 10 | 3 | 不相等 | 找最大 10，C 调用 skip_to(10) |
| 2 | 10 | 10 | 10 | 相等 | take_id 通过后 func 输出 10，三者 next() |
| 3 | 24 | 31 | 18 | 不相等 | 最大 31，A 与 C 都 skip_to(31) |
| 4 | 31 | 31 | 31 | 相等 | 输出 31，三者 next() |

第 1 轮里 A、B 已经是最大值 10，只有 C 落后，所以只推进 C——这就是 `advance_non_largest` 与「推进所有迭代器」的区别。它让落后的列表跳跃式追赶，而不是逐个 id 比对。第 3 轮有两个落后列表同时追赶，因为它们各自 skip_to 同一个最大值，仍不会漏掉中间的交集：任何小于 31 的 id 都不可能同时出现在三条列表里（否则最大的那条不会是 31）。

### 单线程与四线程的结果对照

| 维度 | 单线程 block_intersect | 四窗口并行 |
|---|---|---|
| 扫描范围 | 最短列表全量 | 每窗最短列表的 1/4 |
| 每条列表迭代器 | 1 组覆盖全表 | 4 组各覆盖一段 |
| id 相等判定 | 单一序列 | 每窗独立判定 |
| 结果顺序 | 按 id 升序 | 按窗口分段，段内升序 |
| 重复计数 | 不可能 | 切点不重复（最短列表块互斥） |

并行不改变交集语义，只改变路径与结果的分段方式。上层若依赖全局 id 升序，需要按 index 合并各窗口结果后再排序。

### 边界窗口的三种情况

| 情况 | 触发 | 处理 |
|---|---|---|
| 空窗口 | 某窗口 partial_its 为空 | 不派发、不计入 num_non_empty |
| 单窗口覆盖一块 | `p_start_block == last_block` | `p_end_block = p_start_block->next` |
| 末窗不足 window_size | `blocks_traversed == num_blocks` | 强制结束窗口 |

## 关键取舍

### 取舍一：按最短列表的块切窗 vs 按 id 等分

按 id 等分会让每段在不同列表里落到不同块边界，切点难对齐。按最短列表的块切，最短列表的区间天然互斥，其他列表用 `block_of` 找包含端点的块，块重叠只在边界且不会造成重复输出。代价是需要 shortest-list 概念，排序与定位多几步。

### 取舍二：窗口数是 concurrency 上限而非精确值

`window_size = ceil(num_blocks / concurrency)` 保证窗口数不超过 concurrency，但最后一个窗口可能只有一块。好处是任务数可控，不会因块数略大于阈值就多出一个小任务；代价是负载略不均，最后一块的 worker 早早完成。

### 取舍三：切窗阈值 parallelize_min_ids

默认 1 意味着只要最短列表非空就并行；调用方可调大以避免小结果集切窗。代价是默认值偏激进——两个各 10 个 id 的列表也会开 4 个任务，切窗开销可能盖过收益。选择默认 1 是因为上层通常在长列表场景才构造 intersector。

### 取舍四：func 并发写入交给调用方

Typesense 不在框架里做结果聚合，而是让每个 worker 直接调 func，通过 index 区分窗口。好处是框架不关心结果形态，灵活；代价是并发安全是隐式契约，调用方写错就会数据竞争。这是 C++ 库常见的「性能优先、安全靠文档」取舍。

### 取舍五：条件变量等待 vs future 收集

`enqueue` 返回 future，但代码没收集它们，而是用自定义计数器与条件变量等待。原因是 block_intersect 的回调可能抛异常，future 需要逐个 get 才能感知；计数器方案只统计「执行完」，不区分成功与异常。这让等待逻辑简单，但异常情形下 worker 仍会递增计数、主线程正常返回——异常被吞掉。

## 边界与常见误解

**误解一：以为并行求交按 id 数值等分。** 实际按最短列表的块切窗，`window_size = ceil(num_blocks / concurrency)`，其他列表用 `block_of(id)` 找包含端点的块。

**误解二：以为 plists[0] 是输入的第一条列表。** 构造函数按 `num_blocks()` 升序排序，plists[0] 是块数最少的列表；快速路径判断与切窗基准都用它。

**误解三：以为压缩列表直接参与并行求交。** 不；`to_expanded_plists` 先把压缩形态展开，展开对象由 expanded_plists 持有并在析构时 delete。

**误解四：以为每个窗口都派发任务。** 空窗口被跳过，也不计入 num_non_empty；等待条件是 `num_processed == num_non_empty`，不是窗口总数。

**误解五：以为相邻窗口共享边界块会导致重复结果。** 不会；最短列表的块区间互斥（end 排他），同一 id 只属于一个窗口的最短列表段，其他列表即使边界重叠也必须等该 id 出现才输出。

**误解六：以为 intersect 的返回值表示「有交集」。** 它返回 bool 但两条路径都返回 true（或 plists 为空时 true），表示执行完成；结果通过 func 回调写出，不在返回值里。

**误解七：以为 worker 异常会传播到主线程。** 代码没收集 enqueue 返回的 future，worker 异常会被 packaged_task 吞进 future，计数器照样递增，主线程正常返回。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/posting.h` | `block_intersector_t` | 构造展开与排序、intersect 与 split_lists 声明 |
| `include/posting.h` | `parallelize_min_ids` | 并行阈值，默认 1 |
| `src/posting.cpp` | `block_intersector_t::intersect` | 快速路径、窗口派发与条件变量等待 |
| `src/posting.cpp` | `split_lists` | 按最短列表块切窗、block_of 定位其他列表 |
| `include/posting_list.h` | `block_intersect` | 底层三路归并求交 |
| `src/posting_list.cpp` | `advance_non_largest` | 找最大 id 并把其余 skip_to 到它 |
| `src/posting_list.cpp` | `take_id` | 排除集与过滤集的二分判定 |
| `include/threadpool.h` | `ThreadPool` | enqueue 返回 future，worker 从队列取任务 |
| `include/posting_list.h` | `result_iter_state_t` | 携带排除/过滤数组与窗口 index |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`block_intersector_t`、`block_intersect` 全部符号出处。
- [Typesense DESIGN.md](https://github.com/typesense/typesense/blob/master/DESIGN.md)：并行检索与全内存索引的设计动机。
- [倒排索引交集算法](https://en.wikipedia.org/wiki/Inverted_index)：归并求交与 skip pointer 的经典背景。
- [C++ std::condition_variable](https://en.cppreference.com/w/cpp/thread/condition_variable)：等待谓词与 notify_one 的语义。
- [C++ std::future](https://en.cppreference.com/w/cpp/thread/future)：`packaged_task::get_future` 与异常传播，对应本文提到的 future 未收集问题。

## 与主核 / AI 的关系

主核（`engine/db/`）用显式事务与 xid 定义并发写入的边界；Typesense 把并行只用在读路径的求交，且把结果聚合的责任交给回调。五条工程启示：

1. **并行切分要找天然互斥的基准。** 按最短列表的块切，保证同一 id 只落一个窗口；给 agent 设计并行归并时，先找「哪个维度天然互斥」再切，而不是按数值等分。
2. **线程数上限优于精确均分。** `ceil(num_blocks/concurrency)` 让任务数有界，末窗可能偏小但可接受；并行框架应优先控制任务数，而非追求完美负载均衡。
3. **隐式并发契约要显式化。** func 并发写入的安全靠 index 区分窗口这一约定维持，框架不检查；给 agent 写并发代码时要把「回调必须无共享写冲突」写进接口文档或类型约束。
4. **异常传播不能靠计数器掩盖。** worker 异常被 future 吞掉、计数器照常递增，是静默失败；并发框架应当收集 future 或捕获异常并传播。
5. **展开对象的生命周期要在构造期就闭环。** expanded_plists 在构造时压入、析构时 delete，把临时资源的 owner 固定下来；这类配对思路值得复制到任何有形态转换的缓存层。
