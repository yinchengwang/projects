---
project: qdrant
feature: plain-vector-index
title: PlainVectorIndex 精确扫描：小段回退路径
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/index/plain_vector_index/mod.rs
    symbols: [PlainVectorIndex, with_view]
  - path: lib/segment/src/index/plain_vector_index/read_view/mod.rs
    symbols: [PlainVectorIndexReadView, PlainVectorIndexReadViewEnum]
  - path: lib/segment/src/index/plain_vector_index/read_view/search.rs
    symbols: [is_small_enough_for_unindexed_search, search, estimate_cardinality, is_quantized_search, get_oversampled_top, postprocess_search_result]
  - path: lib/segment/src/index/hnsw_index/point_scorer.rs
    symbols: [BatchFilteredSearcher, peek_top_iter, peek_top_visible, ScorerFilters, score_chunk]
  - path: lib/segment/src/index/vector_index_search_common.rs
    symbols: [is_quantized_search, get_oversampled_top, postprocess_search_result]
  - path: lib/segment/src/id_tracker/id_tracker_base/point_mappings_ref.rs
    symbols: [visible_scan_masks]
  - path: lib/segment/src/index/plain_vector_index/read.rs
    symbols: [FilterChecks, indexed_vector_count, is_index]
  - path: lib/segment/src/vector_storage/common.rs
    symbols: [VECTOR_READ_BATCH_SIZE]
---

# PlainVectorIndex 精确扫描：小段回退路径

## 先讲个场景

不是每个段都建了 HNSW 图。刚写入的可追加段还在攒数据，段里只有几百条向量；或者某个段带严格过滤条件，估算下来只会命中十几个点。这两种情况下把图搜索搬出来是亏的——图要维护邻居表、入口点、访问标记，光是准备这些结构的功夫，已经够把这几百条向量从头到尾算一遍距离了。qdrant 对这种段走的是另一条路：`PlainVectorIndex`，一个不带图的精确扫描索引。它按可见掩码逐行划过向量存储，每个点老老实实算一次距离，用 TopK 容器留住最近的几个，结果精确无误。

这条路径看起来简单，代码里却有几个值得讲清楚的设计。无过滤时它不逐个 id 取点，而是用 `visible_scan_masks` 拿到删除位图与延迟水位线，交给 `peek_top_visible` 按 64 位字扫描；有过滤时它先让 `payload_index.query_points` 把满足条件的点集取出来，再交给 `peek_top_iter` 逐点算距。启用量化时还要先把 top 放大成 `oversampled_top`、扫完再 `postprocess_search_result` 用原始向量精排。这一页把这条"小段精确扫描"路径拆开，让你理解为什么它不建图反而更快，以及量化与过滤是怎么嵌进这条线性扫描里的。

## 一句话职责

`PlainVectorIndex` 在小段或未建图段上提供不带图的精确搜索：`is_small_enough_for_unindexed_search` 判定段是否够小，`search` 按有无过滤分派到 `peek_top_visible`（可见掩码字扫描）或 `peek_top_iter`（过滤点集迭代），启用量化时按 `oversampled_top` 多取再由 `postprocess_search_result` 精排截取 top。

## 机制是什么

### 什么时候走这条路径

段是否建图由规模决定，搜索时用 `is_small_enough_for_unindexed_search` 再做一次判定。它取 `size_of_available_vectors_in_bytes() / available_vector_count()` 得平均向量字节数，再乘 `search_optimized_threshold_kb * BYTES_IN_KB` 得字节阈值。无过滤时比较整个向量存储的字节数；有过滤时先调 `payload_index.estimate_cardinality` 拿命中上界 `cardinality.max`，用"上界条数 × 平均大小"与阈值比。段内没有向量（`available_vector_count == 0`）直接返回 true。这个判定既服务 `indexed_only` 请求的短路，也解释了一个反直觉现象：即使段很大，只要过滤条件极其稀疏、估算命中量很小，也可能被判定"够小"而走扫描。

### 两条扫描分支的由来

`search` 的核心是"我要扫哪些点"这个问题，答案有两种。带过滤时，过滤条件本身给出了候选集合：`payload_index.query_points(filter, &is_stopped)` 直接返回满足条件的内部 id 迭代器，交给 `peek_top_iter`。不带过滤时没有这种集合，只能扫全部可见点：它从 `id_tracker.point_mappings().visible_scan_masks()` 取出 `(cutoff, mapping_deleted, shadowed)` 三件东西，交给 `peek_top_visible` 按位图字扫描。两条分支共用同一个 `BatchFilteredSearcher`——它封装了打分器与过滤检查，区别只在喂给它的点是"过滤点集"还是"可见位图"。

### 为什么精确

`PlainVectorIndex` 不是近似索引。`VectorIndexRead::is_index()` 返回 `false`、`indexed_vector_count()` 返回 0，明确宣告"我不是图索引"。搜索对每个候选调用 `raw_scorer.score_points` 算真实距离，TopK 容器保留最近的 top 个。唯一的近似来源是量化：若段挂了量化副本且搜索启用了量化，初筛用的是量化打分器。但启用量化时会按 `oversampled_top` 多捞一批，再由 `postprocess_search_result` 用原始向量重打分纠正——所以最终结果的精度由重打分兜底，而不是量化本身的误差。

### 量化嵌进扫描的三个开关

`vector_index_search_common` 里的三个函数把量化的三个时刻分开。`is_quantized_search` 决定是否用量化打分：段有量化副本、请求没设 `quantization.ignore`、也没设 `exact` 时为 true。`get_oversampled_top` 在量化启用且 `oversampling > 1.0` 时把 top 放大成 `(oversampling * top) as usize`，否则保持 top。`postprocess_search_result` 在扫完后按 `rescore` 决定是否用 `FilteredScorer`（传 `None::<&Q>`，强制原始向量打分器）对候选重打分、排序、反转，最后 `truncate(top)`。三者组合起来就是"量化粗筛 + 原始精排"的标准配方。

### 取消响应与遥测

扫描循环里到处是 `check_process_stopped(is_stopped)`：`peek_top_iter` 每取一个点、每攒一批都查，`peek_top_visible` 每吐出一个字块也查。上层取消请求或超时时，`is_stopped` 置位，扫描立刻返回错误中断，而不是把整段扫完。遥测方面，`search` 用 `ScopeDurationMeasurer` 按有无过滤记到 `filtered_searches_telemetry` 或 `unfiltered_searches_telemetry`，`PlainVectorIndex::get_telemetry_data` 把它们上报成 `unfiltered_plain` 与 `filtered_plain` 两项——与 HNSW 的 `unfiltered_hnsw` 等指标并列，方便运维区分搜索走了哪条路。

<figure class="wiki-viz" data-viz="qdrant-plain-scan-array-segments" data-kind="array-segments" data-title="精确扫描逐行划过向量存储与三张可见掩码的段落布局"></figure>

## 数据结构长什么样

### PlainVectorIndex 持有的四份结构

`PlainVectorIndex` 结构体持有 `id_tracker`、`vector_storage`、`quantized_vectors`、`payload_index` 四个 `Arc<AtomicRefCell<...>>`，外加两个遥测聚合器。它自己不存任何向量或索引数据——它只是一层读视图，把四份底层结构借出来拼成 `PlainVectorIndexReadView`。`with_view` 依次 borrow 四份结构，再调 `payload_index.with_view` 拿到 payload 视图，组装出 read view 后交给闭包。这种"临时视图"设计让读路径不持有长期状态，也方便用只读后端替换 payload 视图。

### BatchFilteredSearcher 与 TopK

`BatchFilteredSearcher` 有两个字段：`scorer_batch: SmallVec<[BatchSearch; 1]>` 和 `filters: ScorerFilters`。每个查询向量对应一个 `BatchSearch`，里面装 `raw_scorer` 与 `top_k`（定长 TopK 容器）。`new` 时按是否传了 `quantized_vectors` 决定打分器来源：有量化用 `quantized_vectors.raw_scorer(query)`，没有用 `vectors.build_raw_scorer(query)`。`top_k` 的容量就是传进来的 top（量化时是放大后的 `oversampled_top`）。这支持一次请求里多个查询向量批量扫描——每个向量有自己的打分器与 TopK，共用同一批候选点。

### ScorerFilters 的两道检查

`ScorerFilters` 持有 `filter_context` 与 `deleted`（一个 `NotDeletedChecker`）。`peek_top_iter` 用 `check_vector(point_id)` 逐点检查，`score_chunk` 用 `check_batched(chunk, Select::Matches, Rest::Discard)` 批量检查。删除检查的来源 `point_deleted` 是 `query_context.deleted_points()`（跨段一致视图），取不到时退回本段的 `id_tracker.deleted_point_bitslice()`。这保证了删除点在扫描阶段就被挡掉，不进入打分。

### visible_scan_masks 的三元组

`visible_scan_masks` 返回 `(Option<PointOffsetType>, &BitSlice, &BitSlice)`：`cutoff` 是延迟点水位线（internal id 小于它才可见），`mapping_deleted` 是删除位图，`shadowed` 是被延迟写覆盖的活跃点位图。当存在 deferred 水位线时，shadowed 返回空位图、只用 cutoff 与 deleted；没有水位线时用 deleted 与 shadowed。调用方把三个位图 OR 进字级 liveness harvest——一个点可见当且仅当 id 低于 cutoff（若有）且三张位图对应位都未置位。

### BatchedBitmapScan 的字扫描

`peek_top_visible` 用 `BatchedBitmapScan` 按 64 位字从四张位图（`point_deleted`、`vec_deleted`、`mapping_deleted`、`shadowed`）里批量收获存活点。`next_chunk(&mut chunk)` 一次吐出一个 64 点块（常量断言 `VECTOR_READ_BATCH_SIZE >= 64`），`chunk` 与 `scores_buffer` 都是栈上定长数组 `[0; VECTOR_READ_BATCH_SIZE]` 与 `[0.0; VECTOR_READ_BATCH_SIZE]`，全程零堆分配。`score_chunk` 对批量收获的点应用 `filter_context.check_batched`，再对每个打分器算分、压进 TopK。注释明确说：字级收获正是无过滤全扫能跑赢逐 id 迭代路径的原因。

### VECTOR_READ_BATCH_SIZE

`lib/segment/src/vector_storage/common.rs` 定义 `pub const VECTOR_READ_BATCH_SIZE: usize = 64`。这个常量同时约束打分缓冲、向量读取分块与位图字块大小，让"收获—打分—入堆"三段共用同一批次宽度。定长数组在栈上复用，避免热路径分配——这是 qdrant 扫描路径的核心性能约定。

### 遥测字段的落点

`PlainVectorIndex::get_telemetry_data` 把两个聚合器上报成 `unfiltered_plain` 与 `filtered_plain`，同时把 hnsw、filtered_acorn 等其他路径的字段填空。这套字段与 `VectorIndexRead` 的遥测结构对齐，让上层能按项统计每条搜索路径各花了多少时间——运维看到 unfiltered_plain 占大头，就知道段还没建图、查询都在全扫。

<figure class="wiki-viz" data-viz="qdrant-plain-scan-cost-curve" data-kind="curve-plot" data-title="段规模增长时全扫耗时线性上涨与图搜索趋平的对比曲线"></figure>

## 怎么实现的

### search 入口的短路处理

`PlainVectorIndex::search` 只是 `with_view(|view| view.search(...))` 的薄包装，真正的逻辑在 `PlainVectorIndexReadView::search`。开头三道短路：其一，`params.indexed_only` 为真且段不够小时，返回与查询向量数等长的空结果向量——这是"只查已建索引"语义，小段没建图所以直接放弃。其二，`top == 0` 返回空。其三，准备 `is_stopped`、`deleted_points`、遥测计时器。这里 `deleted_points` 优先取 `query_context.deleted_points()`，取不到才用本段的删除位图——跨段查询时上层会给一份统一视图。

### 量化参数的准备

扫描前算好三个量。`quantization_enabled = is_quantized_search(self.quantized_vectors, params)`；`quantized_vectors` 在启用时取 `Some`、否则为 `None`；`oversampled_top = get_oversampled_top(self.quantized_vectors, params, top)`。注意 `get_oversampled_top` 内部会再算一次 `is_quantized_search`，所以传进去的是段的量化副本、不是刚才的布尔值。这三个值决定了后面 `BatchFilteredSearcher::new` 用哪个打分器、TopK 开多大。

### BatchFilteredSearcher 的构造

`BatchFilteredSearcher::new(query_vectors, vector_storage, quantized_vectors, None, oversampled_top, deleted_points)` 里第四个参数 `filter_context` 传的是 `None`——因为扫描路径的过滤在候选收集阶段就完成了（有过滤走 `query_points`、无过滤走可见掩码），打分阶段不需要再按条件筛。它为每个查询向量建一个 `BatchSearch { raw_scorer, top_k }`，用 `ScorerFilters::new(None, vectors.not_deleted_checker(point_deleted))` 装好删除检查。有量化副本时打分器来自量化存储，所以初筛算的是近似距。

### 有过滤分支：query_points 加 peek_top_iter

带过滤时，`payload_index.query_points(filter, &is_stopped)` 返回满足条件的内部 id 迭代器 `filtered_ids_vec`。`peek_top_iter(filtered_ids_vec.iter().copied(), &is_stopped)` 消费这个迭代器：每轮先 `check_process_stopped`，然后从迭代器里取点，用 `self.filters.check_vector(point_id)` 挡掉删除点，攒满一个 `VECTOR_READ_BATCH_SIZE` 的块才打分。打分时对每个 `BatchSearch` 调 `raw_scorer.score_points(&chunk[..chunk_size], ...)`，把分数连同 idx 压进各自的 `top_k`。`chunk` 与 `scores_buffer` 在循环外声明、循环内复用，避免重分配。迭代器耗尽且块为空时 break。

### 无过滤分支：visible_scan_masks 加 peek_top_visible

无过滤时，`visible_scan_masks()` 给出 cutoff、mapping_deleted、shadowed。`peek_top_visible` 先把 `point_count` 设为 `filters.deleted.point_deleted.len()`，若有 cutoff 则 `min(cutoff)`——这一步把延迟点排除在扫描范围外。然后构造 `BatchedBitmapScan::new(point_count, [point_deleted, vec_deleted, mapping_deleted, shadowed])`，循环 `scan.next_chunk(&mut chunk)` 拿 64 点块，块空则 break；每块先 `check_process_stopped`，再 `score_chunk(&filters, &mut scorer_batch, &mut chunk[..n], &mut scores_buffer)`。`score_chunk` 里因为没有 filter_context，直接用整块打分，把结果压进 TopK。

### 两条路径的结果一致性

源码里有一条测试 `peek_top_visible_matches_iter_reference`，专门验证字扫描路径与迭代路径在各种删除位图组合（含非字对齐长度、额外掩码、deferred cutoff）下结果完全一致。这是很重要的不变量：`peek_top_visible` 是性能优化，不是语义变更——它必须和逐个 id 走 `peek_top_iter` 得到同样的 TopK，否则"无过滤全扫"和"有过滤全扫"会在边界点给出不同答案。

### 量化的精排收尾

`search` 最后对每个查询结果调 `postprocess_search_result(search_result, deleted_points, vector_storage, quantized_vectors, query_vector, params, top)`。它先再判一次 `is_quantized_search`，取 `default_rescoring` 与请求的 `rescore` 决定要不要重打分。要重打分时建一个 `FilteredScorer::new(vector, vector_storage, None::<&Q>, None, point_deleted)`——传 `None::<&Q>` 是关键，它让打分器用原始向量而非量化副本。`score_points` 对候选重新算分，`sort_unstable` 再 `reverse` 排成降序，最后 `truncate(top)` 截到请求的条数。不重打分时只做 `truncate(top)`——这时结果就是量化粗筛的候选，精度由 `oversampling` 的大小决定。

### 停止信号与错误传播

两条扫描分支的每轮循环都调 `check_process_stopped(is_stopped)?`，用 `?` 把取消错误直接向上传播。`payload_index.query_points` 也传 `is_stopped`，让过滤阶段同样可中断。`estimate_cardinality` 在阈值判定时被调用，它可能返回错误，也用 `?` 传播。整条路径没有"吞掉错误继续扫"的地方——取消或底层错误一到就返回，调用方据此 abort 整个查询。

<figure class="wiki-viz" data-viz="qdrant-plain-scan-path-fork" data-kind="flow-chart" data-title="阈值与过滤状态共同决定扫描路径的分叉流程图谱"></figure>

## 一次操作里数据怎么变

跟踪一次带过滤的扫描：段内 1000 个点，过滤命中 80 个，量化启用、`oversampling=2`、`top=10`、无删除点。

| 阶段 | 状态 | 说明 |
|---|---|---|
| 阈值判定 | estimate_cardinality.max=80 | 80 × 平均字节 ≤ 阈值 → 够小 |
| 候选收集 | query_points 返回 80 个 id | 只有命中点进入扫描 |
| 量化放大 | oversampled_top=20 | 2 × top，多捞以便精排 |
| 批量打分 | 80 点分 2 块（64+16） | 每块算量化近似距压入 TopK(20) |
| 精排 | postprocess 用原始向量重打分 | 20 个候选重新排序 |
| 截断 | truncate(10) | 返回 10 个精确最近邻 |

关键点有三处。第一，阈值判定用的是估算上界 `cardinality.max`，不是实际命中数——估算是保守的，宁可多判为"大"走图，也不会漏掉该走扫描的小查询。第二，`oversampled_top=20` 只影响初筛 TopK 容量，最终 `truncate(10)` 把结果收回请求的条数；放大倍数决定精排能从多少候选里挑，直接影响量化召回。第三，`filter_context` 传 `None` 不是"不过滤"，而是因为过滤已经在 `query_points` 阶段完成，打分阶段只挡删除点——两道关各司其职。

### 无过滤路径的同一次扫描

若把过滤去掉，段内 1000 点全可见：走 `visible_scan_masks` 得到 `(None, deleted_bits, shadowed_bits)`，`peek_top_visible` 用 `BatchedBitmapScan` 按 64 点一块收获存活点，约 16 块扫完 1000 点。每块经 `score_chunk` 批量打分压入 TopK。因为无过滤且无量化时 `oversampled_top = top`，精排阶段只做 `truncate(top)`，不做重打分——结果就是纯精确扫描的 Top10。

### indexed_only 的边界行为

若请求设了 `indexed_only=true` 而段被判定"不够小"（估算命中量超过阈值），`search` 直接返回空结果。这是"我只接受已建索引段的结果"的语义：没建图的段即便能精确扫，也不满足这个标志的要求。反过来，`indexed_only=false` 时，再大的段只要走到了 `PlainVectorIndex`（说明它没建图），也会照常全扫——`is_small_enough_for_unindexed_search` 只在 indexed_only 时用作短路条件。

### 一次双查询向量的扫描

`BatchFilteredSearcher` 支持一次请求带多个查询向量。假设两个查询向量 q1、q2 一起扫同一批 80 个候选：`scorer_batch` 里有两个 `BatchSearch`，各有自己的 `raw_scorer` 与 `top_k`。`peek_top_iter` 攒出一个 64 点块后，外层循环遍历两个 BatchSearch，各算一遍 `score_points` 把分数压进自己的 TopK——候选点只从迭代器取一次、只过一次删除检查，却同时服务了两个查询。这就是"批量"的含义：候选收集与过滤的成本由多个查询分摊。

## 关键取舍

### 取舍一：不建图换精确与小段低延迟

`PlainVectorIndex` 完全不维护图结构，`is_index()` 返回 false、`indexed_vector_count()` 为 0。省掉的是建图时间与图内存，付出的是 O(n) 扫描。段小的时候线性扫描的常数因子极小，比图搜索的入口定位、邻居打分、访问标记全套流程还快——阈值就是这两条成本曲线的交点。

### 取舍二：字扫描换逐点扫描

无过滤时用 `BatchedBitmapScan` 按 64 位字收获存活点，而不是逐个 id 检查。`peek_top_visible_matches_iter_reference` 测试保证它与迭代路径语义一致。代价是位图与 cutoff 的对齐逻辑复杂，换来的是全扫时少掉逐点分支判断与堆分配。

### 取舍三：量化粗筛加重打分兜精度

启用量化时先按 `oversampled_top` 多捞，再 `postprocess_search_result` 用原始向量精排。这保留了量化的速度优势，同时把精度交还给原始向量。代价是精排阶段要对候选再算一次原始距、要维护两份存储——但候选已被放大倍数限制，重打分只算候选而非全段。

### 取舍四：过滤前置而非打分时筛

带过滤时先 `query_points` 拿候选集再扫，打分阶段的 `filter_context` 传 `None`。这避免在打分热路径上反复判过滤条件，代价是过滤阶段要单独物化点集。对高选择性过滤，物化点集远小于全段，这笔交换很划算。

## 边界与常见误解

**误解一：以为 `PlainVectorIndex` 是近似索引。** 不是。它对每个候选算真实距离、`is_index()` 返回 false，不带任何图。唯一的近似来源是量化，而量化又由 `postprocess_search_result` 用原始向量精排兜底。

**误解二：以为 `filter_context` 传 `None` 就是不过滤。** 不是。过滤在候选收集阶段由 `payload_index.query_points` 完成，打分阶段的 `None` 表示"候选已是过滤后的"，此时 `ScorerFilters` 只负责挡删除点。

**误解三：以为无过滤时逐个 id 扫描。** 不是。`peek_top_visible` 用 `BatchedBitmapScan` 把删除位图、vec 删除、映射删除、shadowed 四张位图按 64 位字收获存活点，比逐 id 迭代快。

**误解四：以为 `oversampled_top` 就是最终返回条数。** 不是。它只是初筛 TopK 的容量（量化启用且 oversampling>1 时为 `oversampling*top`）；最终由 `postprocess_search_result` 的 `truncate(top)` 截回请求条数。

**误解五：以为 `indexed_only` 会强制走图。** 相反。`indexed_only=true` 且段不够小时，它直接返回空——因为没建图的段不满足"只查索引"的要求。

**误解六：以为阈值判定用的是实际命中数。** 不是。`estimate_cardinality` 返回的是估算，`is_small_enough_for_unindexed_search` 用的是估算上界 `cardinality.max`，这是保守判定。

**误解七：以为重打分用的是量化打分器。** 不是。`postprocess_search_result` 建 `FilteredScorer` 时传 `None::<&Q>`，强制走原始向量打分器——这正是重打分能纠错的原因。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/index/plain_vector_index/read_view/search.rs` | `search` | 两条扫描分支的分派与收尾 |
| `lib/segment/src/index/plain_vector_index/read_view/search.rs` | `is_small_enough_for_unindexed_search` | 段是否够小的阈值判定 |
| `lib/segment/src/index/hnsw_index/point_scorer.rs` | `BatchFilteredSearcher` | 批量打分器与 TopK 封装 |
| `lib/segment/src/index/hnsw_index/point_scorer.rs` | `peek_top_visible` | 无过滤位图字扫描 |
| `lib/segment/src/index/hnsw_index/point_scorer.rs` | `peek_top_iter` | 有过滤点集迭代扫描 |
| `lib/segment/src/index/vector_index_search_common.rs` | `postprocess_search_result` | 量化粗筛后的原始精排 |
| `lib/segment/src/id_tracker/id_tracker_base/point_mappings_ref.rs` | `visible_scan_masks` | 可见点与延迟水位线掩码 |
| `lib/segment/src/index/plain_vector_index/read.rs` | `is_index` | 宣告非图索引 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`PlainVectorIndex`、`BatchFilteredSearcher`、`postprocess_search_result` 的直接出处。
- [Qdrant 向量索引文档](https://qdrant.tech/documentation/concepts/indexing/)：`indexed_only` 与小段全扫的产品说明。
- [Qdrant 量化文档](https://qdrant.tech/documentation/guides/quantization/)：`oversampling` 与 `rescore` 参数的行为描述。

## 与主核 / AI 的关系

主核（`engine/db/`）若要实现向量检索，这一页有四条可迁移的经验。

1. **索引与全扫要共存，用阈值切换。** qdrant 对小段不建图、直接全扫，用规模阈值决定走哪条路。给 agent 设计检索栈时，别假设所有数据都要建复杂索引——小数据集上线性扫描又快又准。

2. **字级位图扫描能显著降低全扫成本。** `BatchedBitmapScan` 一次收获 64 个点、栈上缓冲零分配，让全扫跑赢逐点迭代。给 agent 写过滤扫描时，把"哪些点可见"表示成位图再批量处理，比逐点分支判断快得多。

3. **量化粗筛必须配精排兜底。** `get_oversampled_top` 放大候选、`postprocess_search_result` 用原始向量重打分。给 agent 设计近似检索时，把"提速"和"纠错"分成两个阶段，用放大倍数控制精度上限。

4. **一致性要靠对照测试守住。** `peek_top_visible_matches_iter_reference` 保证性能优化路径与朴素路径结果一致。给 agent 写任何优化过的快速路径时，都该留一条朴素实现做参照，逐组合验证等价性。
