---
project: tantivy
feature: topdocs-topk-collector
title: TopDocs 的 Top-K 收集：只要前 10 条，为什么不必存下全部命中
page_type: feature
schema_version: 2
refs:
  - path: src/collector/top_score_collector.rs
    symbols: [TopDocs, TopNComputer, with_limit, and_offset, doc_range, push, append_doc, truncate_top_n, into_sorted_vec, ComparableDoc, compare_for_top_k]
  - path: src/collector/sort_key_top_collector.rs
    symbols: [TopBySortKeyCollector, merge_top_k, TopBySortKeySegmentCollector, collect]
  - path: src/collector/sort_key/sort_by_score.rs
    symbols: [SortBySimilarityScore, TopNHeap, collect_segment_top_k]
  - path: src/collector/mod.rs
    symbols: [Collector, collect_segment, merge_fruits, requires_scoring, SegmentCollector]
  - path: src/collector/count_collector.rs
    symbols: [Count, requires_scoring]
  - path: src/collector/facet_collector.rs
    symbols: [FacetCollector, requires_scoring]
  - path: src/collector/top_collector.rs
    symbols: [ComparableDoc]
---

# TopDocs 的 Top-K 收集：只要前 10 条，为什么不必存下全部命中

## 先讲个场景

你在电商站搜"蓝牙耳机"，索引里有几十万篇文档命中这个词。页面只显示前 10 条，并按相关性从高到低排列。最朴素的做法是把几十万个命中连同分数全部收集起来，排好序，再取前 10 条——但这要为每个查询分配几十万个元素的数组，高并发时内存会瞬间爆掉，排序本身也慢得无法接受。

Top-K 收集器换了一个思路：它心里始终只装着当前最好的 K 条，新命中来了先跟"当前第 K 名的门槛"比一比，比门槛低的直接丢掉，比门槛高的才挤进去、把垫底的那条挤出去。于是无论命中一百万条还是十条，它占用的内存都跟 K 成正比，跟命中总数无关。这就是本页要讲的核心：一个固定大小的容器，怎样在流式扫过所有命中时，稳定地留下最好的 K 条。

更微妙的是，这个"门槛"不是每来一条文档都重算的。tantivy 的实现维护一个大小约 2K 的缓冲区，攒满了才批量筛一次第 K 名，两次筛选之间门槛保持不变——这让常规排序路径的均摊成本接近线性。而打分排序是一条特殊路径：它需要精确的实时门槛来配合 Block-WAND 跳读，于是换成了真正的小顶堆。读懂这两条路径的分工，才算真正理解了 tantivy 的 Top-K。

<figure class="wiki-viz" data-viz="tantivy-topk-heap" data-kind="collection-state" data-title="TopDocs 保留 K 个最好文档的有界容器"></figure>

## 一句话职责

`TopDocs` 是一个收集器配置，只声明要多少条与跳过多少条；真正干活的是 `TopNComputer`（通用排序）与 `TopNHeap`（打分排序），它们用固定大小的有界容器留住当前最好的 K 条，并在跨段合并时再次复用同一套容器筛出全局前 K。

## 机制是什么

### 它解决什么

第一，它把内存从"命中数"降到"K"：容器容量只与请求的前 K 条相关，一百万命中的查询和一百命中的查询占用同样小的内存。第二，它提供稳定的顺序：分数相同时按文档地址升序排列，保证同样的查询每次返回顺序一致，分页与 diff 测试才可靠。第三，它让 Collector 接口保持统一：`TopDocs`、`Count`、`FacetCollector` 都实现同一个 `Collector` trait，搜索主流程不需要知道自己收集的是什么。

### 它不解决什么

**其一，它不决定哪些文档命中。** 那由查询的 scorer 负责，收集器只在命中的文档流上做筛选。

**其二，它不做全局排序的最后一公里之外的任何事。** 每段的收集器只产出该段的前 K，跨段的全局归并由 `merge_top_k` 再跑一次同样的容器完成；它本身不负责把结果按业务字段二次加工。

**其三，它不保证门槛每时每刻都精确。** 通用 `TopNComputer` 的门槛只在缓冲区攒满被截断时更新，两次之间是"过期的"；只有打分专用的 `TopNHeap` 才维持精确的第 K 名分数。这个差别直接影响 Block-WAND 能否有效剪枝。

**其四，它不允许多次分页调用共享状态。** `TopDocs` 的 limit 与 offset 在构造时固定，`with_limit(0)` 会直接 panic。

### 上下游是谁

上游是用户代码构造的 `TopDocs::with_limit(10)`，经 `Searcher::search` 进入搜索主流程。搜索主流程按段扇出，每个段调用收集器的 `for_segment` 造出段级收集器，再由 `default_collect_segment_impl` 把命中逐条推进 `collect`。下游是 `merge_fruits`：段级 Fruit 汇成一个全局结果。打分排序路径还会调用 `weight.for_each_pruning`，把实时门槛喂回 Block-WAND 让它跳过整块——这是收集器与查询执行器之间少有的"反向反馈"通道。

<figure class="wiki-viz" data-viz="tantivy-topk-step" data-kind="step-machine" data-title="一条命中进入 Top-K 容器的判定步骤"></figure>

## 数据结构长什么样

`TopDocs` 自身极薄，只有两个 `usize` 字段。复杂度都在它委托出去的 `TopNComputer` 与 `TopNHeap` 里。以下宽度按 64 位平台口径。

**`TopDocs` 配置结构：**

| 字段 | 类型 | 宽度 | 为什么是这个宽度 |
|---|---|---:|---|
| `limit` | `usize` | 8 字节 | 要保留的条数，`with_limit` 保证非 0 |
| `offset` | `usize` | 8 字节 | 跳过的条数，`and_offset` 设置，默认 0 |

**`TopNComputer` 核心字段：**

| 字段 | 类型 | 宽度 | 为什么 |
|---|---|---:|---|
| `buffer` | `Vec<ComparableDoc<T,D>>` | 24 字节 | 三词向量（指针/长度/容量）；容量固定为 `top_n.max(1)*2` |
| `top_n` | `usize` | 8 字节 | 目标 K，决定何时截断 |
| `threshold` | `Option<Score>` | 8 字节 | "第 K 名"门槛；`None` 表示还没攒满一轮，若类型是 f32 则用 niche 优化压进同一宽度 |
| `comparator` | `C` | 取决于 C | 比较器，如 `ReverseComparator` 是零大小，不占空间 |

**`ComparableDoc<T, D>` 元素：**

| 字段 | 类型 | 宽度 | 为什么 |
|---|---|---:|---|
| `sort_key` | `T` | 打分路径是 `f32`，4 字节 | 排序依据：分数或 fast field 值 |
| `doc` | `D` | 段内是 `u32` 的 `DocId`，4 字节 | 文档号，同时充当同分时的 tie-break |

于是一个段内打分元素占 8 字节，2K 容量的缓冲区固定占 16K 字节——**与索引规模、命中数完全无关**。这就是"常数内存"的具体含义：不是渐近意义上的大 O 常数，而是真的 K 乘一个固定字节数。反序列化时 `TopNComputerDeser::from` 还会把缓冲区容量校正回 `top_n.max(1)*2`，避免历史数据带来过大容量。

**打分专用 `TopNHeap`：**

| 组成 | 类型 | 宽度 | 为什么 |
|---|---|---:|---|
| `heap` | `BinaryHeap<Reverse<ScoreHeapEntry>>` | 24 字节 | 包一层向量；`Reverse` 把默认的大顶翻成小顶，堆顶恰是第 K 名 |
| `top_n` | `usize` | 8 字节 | 目标 K，也是堆的容量上限 |
| `threshold` | `Option<Score>` | 8 字节 | 精确的第 K 名分数，每次 push 后刷新 |

`ScoreHeapEntry` 有 `score: f32` 与 `doc: u32` 两个字段，`Ord` 实现先比分数、再按文档号**反向**比较，于是分数相同时文档号小的条目在 `Reverse` 堆里被视为"更大"，被保留下来——这正是同分时小 DocId 胜出的机制。

**两种容器的内存对照。** 通用路径的 `buffer` 固定分配 2K 个 `ComparableDoc<Score, DocId>`，每个元素 8 字节（4 字节 f32 分数 + 4 字节 u32 文档号），因此 K=10 时容器占 160 字节，K=1000 时占 16 KB——与索引有几千万文档无关。打分路径的 `heap` 是容量 K 的 `BinaryHeap<Reverse<ScoreHeapEntry>>`，`ScoreHeapEntry` 同样是 4+4 字节，K=10 时只占 80 字节，比通用路径省一半，但每条入堆文档要付 log K 次比较。这个对照说明"常数内存"不是口号：两条路径的容量都只由 K 决定，命中流再长也不会多分配一个元素。

**序列化视图为什么单独定义。** 源码为 `TopNComputer` 派生了 `Serialize`/`Deserialize`，但反序列走一个中间结构 `TopNComputerDeser`，字段与本体一一对应。它的 `From` 实现会把 `buffer` 的容量校正回 `top_n.max(1)*2`：若旧数据容量不足就 `reserve_exact` 补足，若过大就 `shrink_to` 收回。这解决的是"历史快照里 buffer 容量可能不是当前 K 的两倍"的问题——若不校正，后续 `push_assuming_capacity` 的容量断言与截断节奏都会被打破。

**`TopDocs` 为什么是零算法的配置对象。** 它只有 limit 与 offset 两个 `usize`，不含任何容器或比较器。真正的算法藏在 `TopBySortKeyCollector<TSortKeyComputer>` 这个泛型结构里，其字段包括策略 `sort_key_computer` 与 `doc_range`。这种拆分让同一套 top-K 机制服务于"按分数""按 u64 fast field""按字符串"等多种排序，而 `TopDocs` 只负责把用户的"要第几名到第几名"翻译成 `doc_range`。从内存角度看，配置对象本身只有 16 字节，可以随意克隆传给多个查询。

**段级收集器的附加字段。** `TopBySortKeySegmentCollector` 除 `topn_computer` 外还持有 `segment_ord: u32` 与 `segment_sort_key_computer`。前者在 `harvest()` 时把段号与段内 DocId 拼成 `DocAddress`，后者负责把段内 sort key 转换成可跨段比较的全局 sort key（比如字符串字段在段内是 ord，跨段要换成真实值）。这两个字段说明"段内 top-K"与"全局 top-K"之间还有一层类型适配，容器本身并不直接跨段共享。

<figure class="wiki-viz" data-viz="tantivy-topk-diff" data-kind="state-diff" data-title="收集前后容器内容与分数门槛的变化"></figure>

## 怎么实现的

### 入口：TopDocs 只是限数与偏移

`TopDocs::with_limit(limit)` 断言 `limit != 0`，然后构造 `TopDocs { limit, offset: 0 }`。`and_offset(offset)` 只改 offset 不动 limit。`for_doc_range(range)` 把 `start..end` 翻译成 `limit = end - start`（用 `saturating_sub` 防下溢）与 `offset = start`。这三组构造方式殊途同归，最后都落到 `TopBySortKeyCollector::new(sort_key_computer, doc_range)`。也就是说 TopDocs 本身不含算法，它是一张"我要第几名到第几名"的订单。

### 两条排序路径在此分叉

`order_by_score()` 返回一个 `TopBySortKeyCollector`，其内部电脑是 `SortBySimilarityScore`。`order_by_fast_field` / `order_by_u64_field` 则换用 `SortByStaticFastValue` 等实现了 `SortKeyComputer` 的类型。分叉发生在 `SortKeyComputer::collect_segment_top_k` 这个泛型方法：打分实现走 `TopNHeap`，其它实现走通用的 `TopNComputer`。这个设计让"排序键怎么算"与"怎么挑前 K"解耦——前者是策略，后者是容器。

### 通用路径：2K 容量的缓冲区

`TopNComputer::new_with_comparator(top_n, comparator)` 计算 `vec_cap = top_n.max(1) * 2`，用 `Vec::with_capacity(vec_cap)` 分配。为什么是 2K 而不是 K：如果只开 K 个槽，每来一条更优的文档就要淘汰一条并重新找第 K 名；开 2K 让缓冲区能攒两轮再一次性筛，把"找中位数"的成本摊销到 K 条文档上。源码注释给出理论复杂度 `O(N + K)`，正是基于这种"攒满 K×2 再按中位数截断、用 pattern-defeating quicksort"的做法。

### push：门槛之外的直接早退

`push(sort_key, doc)` 先看 `threshold`：若存在且 `comparator.compare(&sort_key, last_median) != Ordering::Greater`，立即 `return`。这句是整个收集器省内存又省时间的枢纽——命中数再多，低于门槛的文档连缓冲区都不进，只做一次比较就被丢弃。注意用的是严格大于，等于门槛的也被拒；配合"必须升序喂入 DocId"的约定，同分时天然保留更早（更小）的文档号。

### append_doc 与截断：select_nth_unstable_by

通过门槛检查后进入 `append_doc`。若 `buffer.len() == buffer.capacity()`，先调 `truncate_top_n()`：它用 `select_nth_unstable_by(self.top_n, ...)` 在 O(n) 时间内把第 top_n 个元素就位，克隆其 `sort_key` 作为新门槛，然后 `buffer.truncate(self.top_n)` 砍掉后一半。随后用 `push_assuming_capacity` 把新元素写入——这个函数用 `unsafe` 的 `ptr::write` 加 `set_len`，因为调用点已断言容量足够，避免了普通 push 的边界检查。截断与写入的次序很关键：必须先截断腾出空间，才能安全写入。

### 比较器与稳定 tie-break

`compare_for_top_k` 先算 `c.compare(lhs.sort_key, rhs.sort_key).reverse()`——反向是因为 comparator 描述的是"自然序"，而我们要的是"最优在前"；再 `.then_with(|| lhs.doc.cmp(&rhs.doc))` 用文档号升序打破平局。无论排序方向如何（升序或降序 fast field），同分文档永远按 DocId 升序排列。这就是源码承诺的"stable sorting in case of a tie"：稳定性不靠算法本身，而靠把 DocId 编进比较键。

### 为什么必须升序 DocId 喂入

文档注释明确警告："Items must be pushed in ascending DocId order"。原因是门槛 `threshold` 里不含 DocId，只含 sort_key。扫表时 DocId 天然升序，因此比门槛低的文档被拒时，即使它与门槛同分，也一定比已在容器里的同分文档号更大——直接拒掉恰好实现了"小 DocId 胜出"，不必额外比较。若调用方乱序喂入，同分时可能把更小号的错误丢掉，稳定性就被破坏了。

### 打分路径：TopNHeap 的精确门槛

`SortBySimilarityScore::collect_segment_top_k` 不用 `TopNComputer`，而是 `TopNHeap::new(k)`。源码注释解释得很直白：`TopNComputer` 每 K 条文档才更新一次门槛，给 Block-WAND 的是过期边界；而打分路径要的是**精确的当前第 K 名分数**，于是用 `BinaryHeap<Reverse<ScoreHeapEntry>>` 维持一个真小顶堆，堆顶就是门槛。`push` 在堆未满时直接压入、刚满时记下堆顶分数；之后只有 `score > threshold` 才用 `peek_mut` 原地替换堆顶——一次 sift-down，比 pop+push 两次调整更省。

### for_each_pruning 把门槛喂回 WAND

打分路径调 `weight.for_each_pruning(Score::MIN, reader, &mut |doc, score| { ... })`，闭包每处理一条命中就返回当前门槛（`top_n.threshold.unwrap_or(Score::MIN)`）。`Weight` 拿到这个门槛后，在遍历 posting 块时用块上界与门槛比较：上界低于门槛的整块直接跳过，块内文档连打分都不做。这就是收集器与查询执行的闭环——容器越早形成有效门槛，WAND 跳得越狠；反过来门槛过期（通用路径）就只能少跳。删除文档用 `alive_bitset.is_deleted(doc)` 检查，命中已删文档时闭包原样返回门槛，不进堆。

### 段级收集与 merge_top_k

`TopBySortKeyCollector::for_segment` 为每段造一个 `TopBySortKeySegmentCollector`，里面装着段级 `TopNComputer`、段号与 sort key 计算器。`collect(doc, score)` 把命中交给 `compute_sort_key_and_collect` 推进段内容器；`harvest()` 把段内结果转成 `(SortKey, DocAddress)` 列表——这里把段号与段内 DocId 封成全局地址。`merge_fruits` 调 `merge_top_k`，把所有段的水果扁平化成一个迭代器，再用一个全新的 `TopNComputer` 归并，最后 `skip(offset)` 跳过前面若干条。注意归并阶段的 `D` 是 `DocAddress` 而非 `DocId`，它同样实现了 `Ord`，所以 tie-break 依旧稳定。

### into_sorted_vec 与 into_vec 的分工

`into_vec` 只在必要时截断一次，不排序——用在段级 harvest 与 merge 中间态，因为后面还要再归并，排序是浪费。`into_sorted_vec` 在截断后再 `sort_unstable_by(compare_for_top_k)`，产出最终有序结果。两个方法共用同一套截断逻辑，保证中间态与最终态的筛选口径完全一致。

### offset 的落地位置

offset 不在段级处理——每个段照样保留自己的前 K。它只在 `merge_top_k` 的最终阶段 `skip(doc_range.start)` 生效。这样做的原因很实际：若段级就跳 offset，跨段归并时会丢掉本该进入全局前 K 的文档。offset 是全局概念，必须在全局归并之后应用。

## 一次操作里数据怎么变

以 K=3、分数序列依次到达 `5, 2, 8, 1, 7`（升序 DocId）为例，看通用容器（容量 6）每步只改一处：

| 步 | 动作 | buffer 内容 | threshold | 本步只改什么 |
|---|---|---|---|---|
| 1 | push(5) | [5] | None | 缓冲区加一条 |
| 2 | push(2) | [5, 2] | None | 缓冲区加一条 |
| 3 | push(8) | [5, 2, 8] | None | 缓冲区加一条 |
| 4 | push(1) | [5, 2, 8, 1] | None | 缓冲区加一条 |
| 5 | push(7) | [5, 2, 8, 1, 7] | None | 缓冲区加一条 |
| 6 | push(4) → 满 6，触发 truncate | [8, 7, 5] | Some(5) | 找第 3 名=5，砍掉后三条 |
| 7 | push(9) → 9>5 入堆 | [8, 7, 5, 9] | Some(5) | 缓冲区加一条，门槛不变 |
| 8 | into_sorted_vec → 再截断并排序 | [9, 8, 7] | Some(8) | 砍到 K 条并排序 |

为什么是这个顺序：门槛必须等缓冲区攒满第一轮才能产生，否则没有"第 K 名"可参考；一旦产生，低于它的文档（例外的 1、4）就被早退拒绝。反过来，若每来一条都重算门槛，每次都要 O(K) 找中位数，扫一百万条就是一百万次——攒满 K×2 才筛把这件事降到约 N/(2K) 次。

打分路径的差别在于门槛从第一步之后就精确：堆满 K 条后每来一条更高分都立刻替换堆顶、刷新门槛，所以 WAND 能马上用上新边界。这就是"通用路径门槛过期、打分路径门槛精确"在操作层面的全部区别。

再把跨段归并的这一步展开：假设有 3 个段，各产出段内前 3 名。第一步，`merge_fruits` 把三段 Fruit 扁平化成一个迭代器，此时元素类型已是 `(SortKey, DocAddress)`——段号在段级 `harvest()` 时就被编进了地址。第二步，新建一个全新的 `TopNComputer`，其 K 仍是 3，但缓冲区里装的是 `ComparableDoc<SortKey, DocAddress>`，DocAddress 的 `Ord` 先比段号再比段内号。第三步，逐个 push 九个候选，低于门槛的照常早退。第四步，`into_sorted_vec()` 后 `skip(offset)`——若用户请求第 4 到第 6 名（offset=3, limit=3），就在这里跳过前三。这一串操作里，段级容器和全局容器是**两个独立实例**，各自遵循同样的容量与门槛规则，这正是"同一套容器复用两次"的含义。

为什么 offset 只能放在最后：若在每个段里就跳过前 3 名，某段内排第 4 的文档可能其实是全局第 2（因为别的段分数普遍低），提前跳会把它永久丢失。只有在全局归并出完整前 6 名之后跳前 3，才能保证第 4-6 名是真正的全局第 4-6 名。这也是为什么 `for_doc_range` 把 offset 与 limit 一起塞进 `doc_range`，而不是拆给各段。

## 关键取舍

### 取舍1：为什么通用路径用 2K 缓冲区而不是真堆

2K 缓冲区的门槛更新频率低，均摊成本接近 O(N+K)，实现只有一个 Vec 加一次 `select_nth_unstable_by`。代价是门槛在两个截断之间过期，依赖精确门槛的 Block-WAND 会少跳一些块。换成真堆，门槛时时刻刻精确，但每次插入是 O(log K) 且要维护堆结构——对 fast field 排序这类没有块上界可跳的场景，这份开销是纯浪费。所以 tantivy 把真堆只留给打分路径。

### 取舍2：为什么打分路径宁愿付 O(log K) 也要真堆

因为打分路径有 `for_each_pruning` 这个反馈通道：门槛越精确，WAND 跳过的块越多，省下的是整块文档的打分与解码。代价是每条入堆文档付一次 sift-down（约 log K 次比较）。换成 2K 缓冲区的过期门槛，跳块会变保守，大块被误评为"可能超过门槛"而白算——在海量倒排上这笔账远大于 log K。取舍的方向由"有没有块上界可利用"决定。

### 取舍3：为什么同分用 DocId 而不是扫描顺序

用文档号做 tie-break 让结果稳定且可复现；用到达顺序则取决于段扫描顺序与线程调度，并行时每次可能不同。代价是要求调用方按升序 DocId 喂入，并在比较键里多一次 DocId 比较。换成到达顺序，分页与第二页 diff 会随机漂移——搜索服务无法接受。

### 取舍4：为什么 offset 只在全局归并时应用

在全局归并后 skip 保证跨段前 K 都参与竞争；代价是每个段都要保留自己的前 K，即使 offset 很大也不能少算。换成段级跳 offset，会错误丢掉段内排名靠后但全局靠前的文档（段间分数分布不均时尤其严重）。正确性优先于这点算力。

## 边界与常见误解

**误解1：以为 TopDocs 内部真的是一个大小恰好 K 的小顶堆。** 实际通用路径用的是容量 2K 的 `Vec` 缓冲区加定期 `select_nth_unstable_by` 截断，只有打分排序路径才用 `BinaryHeap` 真堆。图 1 展示的是有界容器"留下 K 个最好"的语义，具体容器因路径而异。

**误解2：以为门槛每来一条文档就更新一次。** 实际 `TopNComputer` 只在缓冲区攒满被截断时刷新 `threshold`，中间是过期值；只有 `TopNHeap` 才每次 push 后刷新。把两者混为一谈，会误判 Block-WAND 的剪枝效果。

**误解3：以为 `with_limit(0)` 会返回空结果。** 实际它在构造期就 `assert_ne!(limit, 0)` 直接 panic。要空结果得用 `for_doc_range(start..start)` 让 limit 为 0。

**误解4：以为 offset 是在每段收集时跳过的。** 实际 offset 只在 `merge_top_k` 的最后 `skip(doc_range.start)` 生效；段级收集器不知道 offset 的存在。

**误解5：以为并行搜索会让同分文档顺序不稳定。** 实际比较键里编入了 DocId，且跨段归并用 `DocAddress`（含段号）作 tie-break，段级 Fruit 按下标回填保证顺序确定，因此结果稳定。

**误解6：以为门槛是"第 K 名的分数"，因此任何时刻都能拿它当精确上界做剪枝。** 实际通用 `TopNComputer` 的门槛只在缓冲区攒满被截断时刷新，中间是过期值——如果拿它去驱动 Block-WAND，会漏掉本该跳过的块。tantivy 正是为此在打分路径换成每次 push 都刷新门槛的 `TopNHeap`，因为只有那条路径才有 `for_each_pruning` 的反馈通道。

**误解7：以为收集器会把所有命中的文档原文都取出来排序。** 实际收集阶段只持有 `(sort_key, DocAddress)` 这样的轻量元组——分数或 fast field 值加一个地址，原始文档正文要到结果确定后才从 store 回读。若收集器真去取正文，内存早就爆了；"常数内存"的前提正是只在容器里留排序键与地址。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/collector/top_score_collector.rs` | `TopNComputer` | 通用 2K 缓冲容器、门槛截断与稳定比较 |
| `src/collector/top_score_collector.rs` | `push` | 门槛早退判定 |
| `src/collector/sort_key/sort_by_score.rs` | `TopNHeap` | 打分专用真小顶堆与精确门槛 |
| `src/collector/sort_key/sort_by_score.rs` | `collect_segment_top_k` | 用 `for_each_pruning` 把门槛喂回 WAND |
| `src/collector/sort_key_top_collector.rs` | `merge_top_k` | 跨段归并并应用 offset |
| `src/collector/mod.rs` | `collect_segment` | Collector 默认段级收集流程 |
| `src/collector/count_collector.rs` | `Count` | 同一 Collector 接口的另一个实现（只计数） |

## 参考

- [tantivy 源码：top_score_collector.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/collector/top_score_collector.rs)
- [tantivy 源码：sort_by_score.rs 的 TopNHeap](https://github.com/quickwit-oss/tantivy/blob/main/src/collector/sort_key/sort_by_score.rs)
- [ tantivy 官方文档：Collector 与 TopDocs](https://docs.rs/tantivy/latest/tantivy/collector/index.html)
- [Wikipedia：Top-k 选择与选择算法](https://en.wikipedia.org/wiki/Selection_algorithm)

## 与主核 / AI 的关系

主核 `engine/db/` 的排序走的是完整 ORDER BY + LIMIT：先把候选集放进排序缓冲或外部归并，再取前 N。tantivy 把"只取前 K"做进收集器本身，用有界容器让内存与命中数脱钩，并用精确门槛反向驱动 WAND 跳读。两者的共同点是都把"限制结果数"当成一等公民优化，而不是排序后再切一刀。

对 agent 工程有三点启示：其一，**限制条件要尽量早地下推到执行层**——Top-K 的 K 从收集器一路传到 WAND 剪枝，比排序后再 LIMIT 省几个数量级；其二，**同一接口可以有多种质量/成本的实现**（2K 缓冲 vs 真堆），选择依据是下游有没有可利用的上界信息，这种"按上下文挑实现"值得借鉴；其三，**稳定性要用比较键显式保证**，把 DocId 编进 tie-break 让并行结果可复现，这对任何做分片聚合的 agent 管线都是硬要求。
