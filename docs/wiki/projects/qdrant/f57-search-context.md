---
project: qdrant
feature: search-context
title: 稀疏搜索上下文：SearchContext 按批次累分
page_type: feature
schema_version: 2
refs:
  - path: lib/sparse/src/index/search_context.rs
    symbols: [SearchContext, IndexedPostingListIterator, ADVANCE_BATCH_SIZE, advance_batch, process_last_posting_list, next_min_id, promote_longest_posting_lists_to_the_front, prune_longest_posting_list, plain_search, search]
  - path: lib/sparse/src/index/posting_list_common.rs
    symbols: [PostingListIter, for_each_till_id, skip_to]
  - path: lib/sparse/src/index/inverted_index/mod.rs
    symbols: [InvertedIndex, get_batch]
  - path: lib/common/common/src/top_k.rs
    symbols: [TopK, threshold, push]
  - path: lib/sparse/src/common/sparse_vector.rs
    symbols: [score_vectors]
---

# 稀疏搜索上下文：SearchContext 按批次累分

## 先讲个场景

稠密向量搜索是在一棵 HNSW 图上逐点比较距离，稀疏向量的搜索完全不同：查询是一串「词项→权重」，每个词项在倒排表里对应一篇小表，表里列着命中该词的点行号与权重。要回答「哪些点跟这个查询最相似」，就得把这几张表一起扫，把同一个点在多张表里的权重乘上查询权重加起来，得到这个点的总分，再取分最高的若干个返回。

难点在于：这些表各按自己的行号升序排列，长度可能相差几个数量级——热门词的表有上百万行，冷门词的表只有几行。如果一张表一张表地扫，同一点在两张表里各算一次分，还要额外合并；如果逐行扫，又要一次次在表之间比较行号谁小。qdrant 的做法是引入 `SearchContext`：它一次性持有所有命中词的表迭代器，把行号切成一个个连续的批次（`ADVANCE_BATCH_SIZE=10000`），一个批次里所有表一起推进，把分累加到同一块按行号下标的数组上。于是「同一点被多个词命中」这件事天然变成「同一数组下标被累加多次」，不需要额外的合并步骤。

这一页讲的是这套批次累分机制的完整链条：上下文怎么建、批次怎么切、分数怎么在同一数组上叠加、TopK 门槛怎么筛、什么时候只剩一张表走快路径、以及剪枝怎么跳过不可能的段。它与上一页的 PostingList 是同一条链的两半——上页讲一张表内部，本页讲多张表怎么被一台「扫描机」一起驱动。

<figure class="wiki-viz" data-viz="qdrant-search-context-batch-advance" data-kind="step-machine" data-title="逐批次扫倒排并累分进同一数组的推进"></figure>

## 一句话职责

把查询命中的多张倒排表迭代器绑在一起，按连续行号批次同时推进，把每条命中的 `weight × query_weight` 累加进同一块分数数组的对应下标，再用 TopK 门槛只收高于当前门槛的候选。

## 机制是什么

### 它解决什么

**第一，把「多表归并」变成「同数组累加」。** 稀疏点积的语义是：对每个查询词，若文档也有这个词，就把两边权重相乘累加。倒排表按词存，同一文档会出现在多张表里。`advance_batch` 为当前批次开一块长度等于批次跨度的分数数组，初始化为 0，然后遍历每张表的迭代器，把落到本批的行号映射成数组下标（`id - batch_start_id`），把 `weight × query_weight` 加进去。同一点被三个词命中，就在同一下标被加三次——归并无形中完成。

**第二，按批次推进而不是逐行推进。** 表迭代器的 `for_each_till_id(batch_last_id, ...)` 一次性吐出从当前位置到批次终点（含）的所有元素，底层对压缩表是整块解压、对普通表是顺序遍历。批次大小 `ADVANCE_BATCH_SIZE=10000` 是可调的：调大更快但占用更多池化内存（源码注释明确写了这个权衡）。批次边界由「所有表头的最小行号」到「`min(起点+10000, 全局最大行号)`」决定，保证不漏行、不越界。

**第三，用 TopK 门槛筛选，而不是全量排序。** 每批扫完，只有分数 `> top_results.threshold()` 的点才会被 `push` 进 TopK；非负数权重场景里，0 分被门槛直接排除。TopK 自身维护一个「当前还能留下来的最差分」作为门槛，随候选涌入不断抬高。这样整个搜索不维护所有点的分数，只维护前 K 个——内存与排序成本都压得很低。

### 它不解决什么

- **不重算稀疏点积的通用逻辑。** 只有 `plain_search` 这一条显式路径调用 `score_vectors` 做双指针打分；批量的 `advance_batch` 直接用 `weight × query_weight` 累加，因为逐维点积在倒排语义下就是逐词累加。
- **不管理倒排表本身。** 表的增删、有序性、`max_next_weight` 维护都在 `PostingList`（上一页）；这里只消费迭代器。
- **不做语料统计或 IDF。** 查询权重来自查询向量本身；Modifier 的词权变换在查询进入上下文之前完成。
- **不对所有场景剪枝。** 负查询权重、压缩表（上界不可靠）都会关闭剪枝；这是正确性约束，不是可优化项。
- **不在本层取消查询。** `is_stopped` 原子布尔由上层控制，`search` 每个批次开头检查一次——取消是批次粒度的，不是逐行的。

### 上下游是谁

- **建上下文**：`SearchContext::new` 拿 `query: RemappedSparseVector`（段内局部下标的查询向量）、`top`、`inverted_index`、`scratch`（提供分数缓冲区 `scores` 与 arena）、`is_stopped`、`vector_io_read_unit`，通过 `get_batch` 取命中词的表迭代器。
- **表迭代器**：`IndexedPostingListIterator` 把一张表的迭代器连同 `query_index`（查询的下标）与 `query_weight`（查询权重）绑在一起，供累分时取用。
- **TopK**：`lib/common/common/src/top_k.rs` 的 `TopK` 维护前 K 个候选与 `threshold()` 门槛，`SORTED_K=32` 以下用有序插入、以上用中位数算法。
- **消费方**：`lib/segment/src/index/sparse_index/sparse_vector_index.rs` 组织调用，把 `SearchContext` 结果接入段的稀疏搜索。

<figure class="wiki-viz" data-viz="qdrant-search-context-score-threshold-state" data-kind="collection-state" data-title="累分数组与 TopK 门槛此刻的状态"></figure>

## 数据结构长什么样

### SearchContext 的字段

`SearchContext<'a, T: PostingListIter>` 持有：`postings_iterators: Vec<IndexedPostingListIterator<T>>`（命中词的迭代器列表）、`query`（查询向量）、`top`（要返回的个数）、`is_stopped`（取消标志）、`top_results: TopK`（结果队列）、`min_record_id`（所有表头的最小行号）、`max_record_id`（所有表尾的最大行号）、`scores: &'a mut Vec<ScoreType>`（复用的分数缓冲区）、`use_pruning`（是否启用剪枝）。分数缓冲来自 `SearchScratch`，跨批次复用已分配的内存，避免每批重新分配。

### IndexedPostingListIterator：表迭代器加查询侧信息

这个结构只有三件事：一个 `posting_list_iterator: T`（表的迭代器）、一个 `query_index: DimId`（当前词项在查询里的下标）、一个 `query_weight: DimWeight`（当前词的查询权重）。把查询侧信息与表迭代器绑在一起，累分时直接用 `posting.query_weight`，不必回头查查询向量。它是泛型 `T`，既能装普通表迭代器 `PostingListIterator`，也能装压缩表迭代器 `CompressedPostingListIterator`——整个 SearchContext 因此对存储形态无感。

### ADVANCE_BATCH_SIZE 与批次范围

`const ADVANCE_BATCH_SIZE: usize = 10_000`。源码注释：调大让搜索更快但占更多池化内存。每批起点是 `min_record_id`（所有表头最小行号），终点是 `min(start + ADVANCE_BATCH_SIZE, max_record_id)`。批次数组长度 `batch_len = last - start + 1`，用 `scores.resize(batch_len, 0.0)` 复用缓冲。用 `saturating_add` 防止行号接近 u32 上限时溢出。

### scores 缓冲区的局部下标映射

累加时用 `local_id = (id - batch_start_id) as usize` 把全局行号映射成数组下标。源码用 `unsafe { scores.get_unchecked_mut(local_id) }` 省掉边界检查——安全性依赖两条不变量：倒排表按行号升序、且止于自己的 last id，所以 `id` 必然落在 `[batch_start_id, batch_last_id]` 内。对于来自快照的持久化压缩表，加载时会走 `CompressedPostingListView::validate` 校验有序性与末 id，正是为了让这个 unsafe 成立。

### min_record_id 与 max_record_id 的边界

`SearchContext::new` 在建迭代器时顺手收集所有非空表的首行号最小值与末行号最大值。前者作为第一次循环的批次起点，后者作为批次终点的上界钳制（`min(start + ADVANCE_BATCH_SIZE, max_record_id)`）。这两个值把「无限分散的行号空间」压缩成一个有限扫描区间：查询只关心命中词的表里真实出现的行号范围，区间之外的点一个候选都不可能是。每批结束 `next_min_id` 会重算前者，而 `max_record_id` 全程不变。

### 两类迭代器的统一契约

`IndexedPostingListIterator<T>` 的泛型 `T: PostingListIter` 让整个上下文对表形态无感。普通表迭代器 `PostingListIterator` 的 `peek`/`skip_to`/`for_each_till_id` 直接在 `Vec<PostingElementEx>` 上二分与顺序遍历；压缩表迭代器 `CompressedPostingListIterator` 则按块解压后吐出相同语义的元素。SearchContext 只调 trait 方法，不关心元素是从内存数组读出来的还是从位打包块解出来的。代价是 trait 里的 `reliable_max_next_weight()` 必须在剪枝前单独判断——不同实现对上界的可靠性不同。

### TopK 的门槛语义

`TopK::new(top)` 初始化门槛为负无穷。`push` 只在 `score > threshold` 时才插入。TopK 不满时门槛保持负无穷，所有正数都进；满了之后门槛抬到第 K 名分数，之后的点只有超过它才会替换。`into_vec` 在 K≥32 时排序并截取前 K。分数相等的点不会替换已有点（`>` 严格大于），这是稳定保留先到者的策略。

<figure class="wiki-viz" data-viz="qdrant-search-context-finish-fork" data-kind="flow-chart" data-title="批次扫完与只剩一张倒排的分叉判定图"></figure>

## 怎么实现的

### 第一步：new 阶段取表迭代器

`SearchContext::new` 遍历查询向量的下标（`query.indices.iter().copied().enumerate()`），把 `(offset, DimOffset)` 交给 `inverted_index.get_batch`。`get_batch` 的实现（以 `InvertedIndexRam` 为例）逐个 `get(id)` 取到 `&PostingList`，`.iter()` 包装成迭代器回调回来。回调里先 `it.set_vector_io_read_unit(vector_io_read_unit)` 设置硬件计量单位，再用 `it.peek()` 与 `it.last_id()` 判断表是否非空——两者都在才建 `IndexedPostingListIterator`，同时用首行号更新 `min_record_id`、用末行号更新 `max_record_id`。空表被跳过，不进上下文。若所有表都为空，`min_record_id` 保持 `u32::MAX` 初值，搜索会很快判定无候选。

### 第二步：判定是否启用剪枝

`use_pruning = T::reliable_max_next_weight() && query.values.iter().all(|v| *v >= 0.0)`。两个条件缺一不可：迭代器类型必须提供可靠的上界（普通表 `PostingListIterator` 返回 `true`，压缩表返回 `false`），且所有查询权重非负。负权重下「最大权重 × 查询权重」无法给出正确的上界——两个负数相乘的极值方向相反，剪枝会出错。这一步把正确性约束前置成一个布尔开关，后续所有剪枝都看它。

### 第三步：search 主循环的总骨架

`search(filter_condition)` 先做一次硬件计量：把每张表的剩余长度乘元素大小累加，作为「索引式稀疏搜索的总工作量」记入 CPU 指标。然后进入 `loop`：检查 `is_stopped`；取 `min_record_id`，为 `None` 就跳出；算批次终点；调 `advance_batch`；`retain` 掉耗尽的表；用 `next_min_id` 更新 `min_record_id`；若表全空跳出；若只剩一张表走 `process_last_posting_list` 后跳出；否则尝试剪枝。每一轮收尾都保证下一轮的起点是「所有存活表头的最小行号」。

### 第四步：next_min_id 取全局最小头

`next_min_id(to_inspect)` 遍历所有迭代器，对每个 `peek()` 出的元素取 `record_id`，维护全局最小。它是批次推进的「指南针」：既是本批起点，也是判断是否还有候选的依据。注意它不推进迭代器，只是 peek——真正的推进在各表的 `for_each_till_id` 里完成。剪枝后也会重算它，因为最长表被跳过一段后，它的头行号变了。

### 第五步：advance_batch 打开分数数组

批次开始时 `batch_len = batch_last_id - batch_start_id + 1`，`scores.clear()` 保留底层容量后 `scores.resize(batch_len, 0.0)`。这一步把复用缓冲清零到本批长度——不重新分配，只覆写。数组下标 0 对应 `batch_start_id`，下标 `batch_len-1` 对应 `batch_last_id`。整块数组在这一批里充当「按行号索引的累加器」，这就是同点多词天然合并的物理载体。

### 第六步：逐表累加 weight 乘 query_weight

对每张 `posting`，调 `posting.posting_list_iterator.for_each_till_id(batch_last_id, scores.as_mut_slice(), 回调)`。回调里 `element_score = weight * posting.query_weight`，`local_id = (id - batch_start_id) as usize`，然后 `scores[local_id] += element_score`。`for_each_till_id` 对每张表只吐出 <= `batch_last_id` 的元素并推进游标，所以跨批不会重复累加。多张表依次回调同一块数组，同一个 `local_id` 被多次 `+=`——稀疏点积的「同维相乘累加」在这里变成「同行号累加」。

### 第七步：TopK 门槛筛选

扫完所有表后，遍历 `scores` 的每个局部下标：若 `score > top_results.threshold()`，且（门槛非负时）`score != 0.0`，就算出真实行号 `real_id = batch_start_id + local_index`，先过 `filter_condition(real_id)`（payload 过滤条件），满足才 `push(ScoredPointOffset { score, idx: real_id })`。门槛检查放在过滤之前——过滤函数更贵，先让门槛挡掉绝大多数点。非零分数的检查也有讲究：源码注释说，非负门槛已经排除了 0 分，再对每格查 `score != 0.0` 是难以预测的分支，所以只在门槛可能允许 0 时才查。

### 第八步：retain 掉耗尽的表

每批结束 `postings_iterators.retain(|p| p.posting_list_iterator.len_to_end() != 0)`。长表留着继续扫，短表一旦吐完就从列表移除。这既减少下一批要遍历的表数，也让 `next_min_id` 只看存活表。`len_to_end` 对普通表是 `len - current_index`，对压缩表是总长减当前位置——两种迭代器都实现了同一 trait。

### 第九步：只剩一张表的快路径

当 `postings_iterators.len() == 1`，调 `process_last_posting_list`：不再维护分数数组，而是对这唯一一张表调 `for_each_till_id(PointOffsetType::MAX, ...)`，逐个算 `score = weight * query_weight`，若 `score > threshold` 且 `filter_condition(id)` 满足就直接 `push`。源码 `debug_assert_eq!(len, 1)` 保证这条路径的前提。为什么单独走快路径？因为只剩一张表时，不会有「同一点被多表累加」的情况了——分数不需要在数组里合并，逐条判定即可，省掉整块数组的重置与遍历。

### 第十步：剪枝的触发条件

若 `use_pruning && top_results.len() >= top`（TopK 已装满），取 `new_min_score = threshold()`；若它和 `best_min_score` 相同（上次剪枝以来门槛没提高）就 `continue` 跳过本轮剪枝，避免无意义的重复工作；否则更新 `best_min_score`。接着 `promote_longest_posting_lists_to_the_front()` 把剩余行数最多的表换到队首——剪枝只针对最长表，因为它的可跳段最长、收益最大。

### 第十一步：prune_longest_posting_list 的判断

看队首表当前元素：取其余表的下一最小行号 `next_min_id_in_others`。若它 <= 当前元素的行号（相等或更小），说明这点还要正经参与多表打分，不能剪。若它更大，说明队首表从当前行到那个行号之间只有自己命中——可以整段判断：算 `max_weight_from_list = max(element.weight, element.max_next_weight)`，乘查询权重得 `max_score_contribution`；若 `<= min_score`（当前门槛），就把队首迭代器 `skip_to(next_min_id)`，整段跳过。若没有其他表了（队首是唯一表），同样判断后直接 `skip_to_end`。剪枝后重算 `min_record_id`，下一批从新起点开始。

### 第十二步：plain_search 的另一条路

`plain_search(ids)` 是完全不同的路径：给定一批候选 id（例如来自过滤条件的点集），先把 id 排序，然后对每个 id 遍历所有表迭代器 `skip_to(id)`，收集命中的 `(query_index, element.weight)`，重建出一个稀疏向量，最后调 `score_vectors` 做双指针点积，`unwrap_or(DEFAULT_SCORE)` 把无重叠的 None 变成 0。这条路不按批次扫全表，而是「按给定 id 逐点查表」，适合候选集已经很小的场景（比如带强过滤的查询）。它同样检查 `is_stopped`，并按两边非零数之和记 CPU 指标。

### 第十三步：取消与收尾

整个搜索的取消是批次粒度的：`search` 每个批次开头 `load(Relaxed)` 检查 `is_stopped`，`plain_search` 每个 id 检查一次。取消时直接 break，返回当前 TopK 里已有的结果——这是个「返回部分结果」的语义，上层据此感知中断。收尾 `std::mem::take(&mut self.top_results)` 把队列取走，`into_vec()` 按 K 截取并排序返回。分数缓冲区 `scores` 随 `scratch` 留给下次查询复用。

### 第十四步：过滤条件的落点

`search` 与 `plain_search` 都接收 `filter_condition: &F`（`Fn(PointOffsetType) -> bool`），它是段侧把 payload 过滤条件编译成的闭包。`advance_batch` 里，门槛判定之后才调 `filter_condition(real_id)`：不过条件就 `continue`，分数不算无效但也不进 TopK。单表快路径里同样先比门槛再调过滤——源码注释说明「门槛先拒绝几乎所有元素，过滤只跑在少数可能入选者上」。注意过滤不改变累分：`advance_batch` 先对所有命中行号累加，过滤只影响「谁进结果队列」，不把被过滤点的分从数组里扣掉。因为每批数组独立、跨批不累积，这个设计不会污染后续批次的分数。

### 第十五步：CPU 与 IO 的计量口径

`search` 开头把每张表的 `len_to_end() × element_size()` 累加记入 `HwMetric::Cpu`，注释定义为「批量搜索遍历的倒排表总体积」。这衡量的是「扫了多少数据」而非「算了多少距离」——与稠密搜索按向量数计 CPU 不同，稀疏搜索的成本主要在倒排体积上。`plain_search` 则按 `query.indices.len() + values.len() * size_of::<DimWeight>()` 记 CPU，符合它「每个候选点重建一条稀疏向量再打分」的形态。`SearchContext::new` 把 `vector_io_read_unit` 透传给每张迭代器，压缩表据此缩放 `VectorIoRead` 计数——这套计量让优化器能按实际读取量做决策，而不是按点数的粗略估计。

### 第十六步：为什么负权重必须关剪枝

`use_pruning` 的第二个条件是所有查询权重非负。原因在 `prune_longest_posting_list`：它用 `max(weight, max_next_weight) × query_weight` 估计某张表余下元素的最大贡献，与 TopK 门槛比较。这个估计成立的前提是「查询权重非负，所以权重越大贡献越大」。若查询权重为负，最大权重对应的是最负（最小）的贡献，而真正可能进 TopK 的反而可能是小权重乘负查询权重得到的较大正数——用最大权重做上界会严重低估，错误跳过本该入选的点。源码注释把这个限制讲得很清楚，选择直接关剪枝而非试图推导负权重下的正确上界。

### 第十七步：TopK 未满时的门槛行为

`TopK::new(top)` 把门槛设为负无穷；`advance_batch` 的筛选条件是 `score > threshold && (threshold >= 0 || score != 0)`。TopK 未满时门槛是负无穷，第二个括号里 `threshold >= 0` 为 false，于是要求 `score != 0.0`——0 分点不入队。TopK 装满后门槛抬到非负（权重非负时），第一个括号已排除 0 分，就不必再做非零判断。这个细节解释了源码注释「非零检查在负门槛时才需要」的含义：它不是可有可无的装饰，而是覆盖「门槛尚未形成」的初始阶段。

### 第十八步：从 scratch 到结果的生命周期

`SearchContext` 的 `scores: &'a mut Vec<ScoreType>` 借用自 `SearchScratch`，生命周期 `'a` 与倒排索引、取消标志绑定。这意味着上下文不能活过 scratch——它只是一个借用视图，不拥有数据。一批内 `resize` 可能扩容缓冲，但容量只增不减，后续批次与后续查询共享这份增长。收尾时 `top_results` 被 `mem::take` 取走，上下文仍持有 `scores` 的借用，但 `search` 已返回，这个借用随之结束。整个设计把「大块可复用内存」放在调用方，把「游标与状态」放在上下文，边界清晰。

### 第十九步：ADVANCE_BATCH_SIZE 的调参含义

源码注释把权衡写得很直接：「调大让搜索更快，但用更多（池化的）内存」。调大的收益有两处：批次跨度更宽，`scores` 的 clear+resize 次数更少；单批内每张表的 `for_each_till_id` 一次吐出更多元素，回调与循环开销被摊薄。代价是分数数组长度正比于批次跨度——10000 宽就是 10000 个 f32（40 KB），并发查询多时这份池化内存会线性增长。它是「扫描粒度」旋钮，与返回个数 `top`、与表的元素总数都无关：小库即使行号跨度不足 10000，也只按实际 `max_record_id` 开数组，不会白白分配满额。

### 第二十步：plain_search 的 id 排序前提

`plain_search(ids)` 第一件事是 `sorted_ids.sort_unstable()`。原因写在注释里：「排序以充分利用 posting list iterator 的遍历」。表的迭代器只能向前推进，不能回头；若候选 id 乱序传入，每次 `skip_to(id)` 遇到更小的 id 都无法回退（压缩表迭代器会直接返回 None），导致漏算。排序后 id 单调不减，每张表的游标一路向前，每个 id 只需在各表上二分定位一次。这正是「按给定 id 逐点查表」路径的正确性前提——第一眼像可选优化，其实是迭代器单向语义的硬要求。

### 一批累分的完整走一遍

假设查询有两个词：词 A 权重 1.2（表头行号 5）、词 B 权重 0.8（表头行号 5），全局最大行号 20000。批次起点 5、终点 10005，开长度 10001 的零数组。词 A 的表吐出 `(5, 0.4)`、`(8, 0.5)`，数组下标 0 加 0.48、下标 3 加 0.6；词 B 的表吐出 `(5, 0.25)`，下标 0 再加 0.2。于是下标 0（行号 5）总分 0.68——两个词命中同一点被合并成一次。扫完遍历数组，行号 5 若超过门槛且过过滤，就进 TopK。下一批起点由两表新头部决定。若某批后词 B 的表耗尽，只剩词 A，就切到 `process_last_posting_list` 快路径逐条判门槛。

## 一次操作里数据怎么变

### 一次批次推进前后

推进前：两张表迭代器分别停在行号 5，`scores` 缓冲是上一批的旧值，`min_record_id=5`。推进后：`scores[0..batch_len]` 被重置为 0 再累加本批命中；两张迭代器各前进到本批之后的首个行号；`retain` 后仍两张；`next_min_id` 算出新起点（如 10001）；TopK 可能新收了几个过门槛的点，门槛随之抬高。

### 同一点被多词命中

点行号 42 在词 A 表权重 0.5、词 B 表权重 0.3、词 C 表权重 0.9，查询权重分别 2.0、1.0、0.5。三张表在同一批里回调：`scores[42-start] += 1.0`、再 `+= 0.3`、再 `+= 0.45`，最终该下标是 1.75。这就是稀疏点积在这一点的完整贡献，无需专门合并三张表的记录。

### 一张表耗尽

冷门词表只有 3 个元素，第一批就吐完，`len_to_end()` 变 0，被 `retain` 移除。后续的 `next_min_id` 不再看它，批次范围只由剩下的热门表决定。搜索的表数从 3 降到 2、再到 1，逐步收敛。

### 只剩一张表时

`postings_iterators.len()==1`，进入 `process_last_posting_list`。此时不再开数组：迭代器从当前位置一路 `for_each_till_id(MAX)`，每条算 `weight * query_weight`，过门槛且过过滤就进 TopK。走完直接 break，搜索结束。

### 一次剪枝跳过

TopK 门槛已升到 5.0，最长表队首元素行号 100、权重 0.4、`max_next_weight=3.0`，查询权重 2.0；其余表的下一最小行号是 500。行号 100..499 只有这张表命中，其最大贡献 `3.0 × 2.0 = 6.0`，仍可能超过 5.0——不剪，照常扫。若门槛升到 7.0，`6.0 <= 7.0`，迭代器 `skip_to(500)`，整段 400 行不打分，下一批从 500 开始。注意剪枝只在权重非负、迭代器上界可靠时启用。

### 一次负权重查询

查询某词权重为 -1.0：`use_pruning` 立刻变 false，哪怕表上界可靠也不剪。因为「最大权重 × 负查询权重」会低估负贡献，可能错误跳过本该进入 TopK 的点。搜索照常按批次累分，只是少一层加速——正确性优先。

### 一次取消

查询跑到第 5 批，上层把 `is_stopped` 置为 true。第 6 批开头 `load(Relaxed)` 读到，break，`into_vec()` 返回当前 TopK 里已有的候选——可能是少于 K 个的部分结果。调用方据此知道这是被中断的结果。

## 关键取舍

**批次累分 vs 逐表打分再合并。** 批次方案让同点多词在同一数组下标自然合并，省掉合并步骤；代价是要开一块 `ADVANCE_BATCH_SIZE` 长的数组并逐格遍历筛门槛。批次越大合并越充分、分配压力越小，但单批内存占用越高——`ADVANCE_BATCH_SIZE` 就是这个权衡的旋钮。

**复用 scores 缓冲 vs 每批新建。** `SearchScratch` 提供可复用的 `Vec`，每批 `clear + resize` 只覆写不分配。代价是缓冲跨查询共享，必须每批显式清零——源码用 `resize(batch_len, 0.0)` 保证长度与清零一次完成。

**门槛前置 vs 过滤前置。** 先查 `score > threshold` 再调 `filter_condition`，因为门槛几乎总能挡掉绝大多数候选，过滤函数更贵。非零分数检查也做了条件化，避免在门槛已排除 0 时做难以预测的分支判断。

**单表快路径 vs 统一批次。** 只剩一张表时没有合并需求，逐条判门槛比维护整块数组更省。代价是多一条代码路径，用 `debug_assert_eq!(len, 1)` 守住前提。

**剪枝加速 vs 正确性。** 上界剪枝能跳过长表的低价值段，但只在非负权重、可靠上界下成立。负权重与压缩表直接关闭剪枝——宁可少优化，不可错召回。

**TopK 门槛 vs 全排序。** 只维护前 K 个候选与一个门槛，把内存与排序成本压到 O(K)；代价是分数相等时不保留后来者，且返回顺序依赖 `into_vec` 的最终排序。

## 边界与常见误解

- **以为稀疏搜索会逐行扫每个候选点。** 批量路径不会；它按连续行号批次扫所有命中表的并集，在同一下标累加。逐点查表的是 `plain_search`，用于候选集已给定的场景。
- **以为同一个点在多张表里的分要事后合并。** 不用。批次数组按行号下标累加，同一点的分在同一下标相加，天然合并。
- **以为 `ADVANCE_BATCH_SIZE` 是「取前 10000 个结果」。** 不是。它是行号区间的宽度，控制一次推进覆盖多少连续行号，与返回个数 `top` 无关。
- **以为负查询权重也能剪枝。** 不能。`use_pruning` 要求所有查询权重非负，否则上界估计失效。
- **以为压缩表也能剪枝。** 不能。压缩迭代器的 `reliable_max_next_weight()` 为 false，上界不可靠，剪枝自动关闭。
- **以为 `scores` 数组存的是全局所有点的分。** 不是。它只存当前批次行号区间的分，用局部下标 `id - batch_start_id` 定位，跨批复用并清零。
- **以为 `skip_to(id)` 没找到就不动迭代器。** 不是。它会把游标推进到第一个大于 id 的位置再返回 None——这正是批次能跳过空洞的原因。
- **以为取消是即时的。** 不是。`search` 每批开头检查 `is_stopped`，取消是批次粒度；返回的是当时 TopK 已有的部分结果。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/sparse/src/index/search_context.rs` | `SearchContext` / `IndexedPostingListIterator` | 上下文结构与查询-表绑定 |
| `lib/sparse/src/index/search_context.rs` | `advance_batch` / `process_last_posting_list` / `prune_longest_posting_list` | 批次累分、单表快路径、剪枝 |
| `lib/sparse/src/index/search_context.rs` | `next_min_id` / `promote_longest_posting_lists_to_the_front` / `plain_search` | 批次起点、剪枝排序、逐点打分路径 |
| `lib/sparse/src/index/posting_list_common.rs` | `PostingListIter` / `for_each_till_id` / `skip_to` | 迭代器批量吐元素与跳转契约 |
| `lib/sparse/src/index/inverted_index/mod.rs` | `InvertedIndex` / `get_batch` | 按词项编号批量取表迭代器 |
| `lib/common/common/src/top_k.rs` | `TopK` / `threshold` / `push` | 前 K 候选与门槛维护 |
| `lib/sparse/src/common/sparse_vector.rs` | `score_vectors` | plain_search 的双指针点积 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`lib/sparse/src/index/search_context.rs` 的直接出处。
- [WAND 倒排检索加速](https://en.wikipedia.org/wiki/WAND)：用权重上界跳过倒排段的经典思路。
- [Qdrant 混合检索文档](https://qdrant.tech/documentation/concepts/hybrid-queries/)：稀疏与稠密两路召回的用户侧背景。

## 与主核 / AI 的关系

主核（`engine/db/`）若要为 agent 的词项检索实现稀疏打分，这一页给出四条可迁移经验。

1. **多倒排按行号切批次、在同一数组累加，是同点多词合并的关键。** 不要逐表打分再合并，那样既慢又容易重复计数。
2. **门槛前置、过滤后置。** 用 TopK 的最差分做闸门，先挡掉绝大多数候选，再对少数可能入选者跑昂贵的过滤判定。
3. **权重上界剪枝要守住正确性前提。** 负权重与上界不可靠的存储都关闭剪枝；加速可以以牺牲部分性能为代价，不能以牺牲召回为代价。
4. **缓冲区跨查询复用、取消按批次检查。** 用可复用的 scratch 缓冲压低分配成本，用原子标志做批次粒度的中断——这是在线检索服务的实用工程取舍。
