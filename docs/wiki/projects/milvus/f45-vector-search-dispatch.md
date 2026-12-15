---
project: milvus
feature: vector-search-dispatch
title: 向量搜索分发：按段类型选暴力扫描还是索引搜索
page_type: feature
schema_version: 2
refs:
  - path: internal/querynodev2/segments/search.go
    symbols: [searchSegments, searchSegmentsWithRetry, searchSegmentsAttempt, SearchHistorical, SearchStreaming, searchResultsCleanup, waitSegmentReadGateRetry, DeleteSearchResults, ExistIndex]
  - path: internal/core/src/segcore/ChunkedSegmentSealedImpl.cpp
    symbols: [vector_search, CreateIndexReader, CapturePublishedState, index_ready_bitset, binlog_index_bitset, field_data_ready_bitset, SearchOnSealedIndex, SearchOnSealedColumn]
  - path: internal/core/src/query/SearchOnGrowing.cpp
    symbols: [SearchOnGrowing, PinGrowingIndex, CoveredRowEnd, SearchOnIndex, BruteForceSearch, CheckBruteForceSearchParam, FillEmptySearchResult]
  - path: internal/core/src/query/SearchOnSealed.cpp
    symbols: [SearchOnSealedIndex, SearchOnSealedColumn, BruteForceSearch, CachedSearchIterator, CheckBruteForceSearchParam]
  - path: internal/core/src/query/SearchOnIndex.cpp
    symbols: [SearchOnIndex, active_count, PinBitset, set_require_id_boundary, IVectorReader]
  - path: internal/querynodev2/segments/search_reduce.go
    symbols: [SearchReduce, SearchGroupByReduce, ReduceSearchResultData]
---

# 向量搜索分发：按段类型选暴力扫描还是索引搜索

## 先讲个场景

你对一个刚导入一半的集合发起 Top-10 相似搜索。集合里既有已经封存、建好 HNSW 索引的老段，也有正在写入、只有原始向量缓冲的增长段，还有几个刚 flush、索引还没建完的中间态段。客户端只发了一次 `Search`，你期望它返回全局最相似的十条。

如果引擎对每个段都用同一套办法——比如统统走索引——那么增长段根本没有索引可查，请求会直接失败；如果统统暴力扫描，几千万行的封存段会把 CPU 打满、延迟从毫秒涨到秒级。真实的做法必须**按段当时具备什么能力来选路径**：封存段有 ready 索引就走 `SearchOnSealedIndex`，只有原始列就走 `SearchOnSealedColumn` 逐块暴力；增长段的临时索引若覆盖了可见行边界就走 `SearchOnIndex`，否则退回 `BruteForceSearch` 扫 chunk。

这里有三个容易被低估的事实。第一，"按段类型选路径"不是一个全局开关，而是**每段各自判断**：同一个查询里，A 段走索引、B 段走暴力、C 段走临时 binlog 索引，三者同时发生。第二，选路径的关键不是"是不是 sealed/growing"，而是更细的三组位图——`index_ready_bitset`、`binlog_index_bitset`、`field_data_ready_bitset`——它们描述这个段这一刻**真正加载了什么**。第三，分发是**并行的**：Go 层用 `errgroup` 把同一份 `SearchRequest` 发给每个段，各段把局部 Top-k 先截断，再交给归并器合成全局结果。本页把这条从 `searchSegments` 一路拆到每段 `merge` 与顶层 reduce 的链路讲清楚。

## 一句话职责

`searchSegments` 把一次查询并发扇出到目标段的 `Segment.Search`，每个段在 C++ 侧按自身能力分派：封存段由 `vector_search` 依三组就绪位图在 `SearchOnSealedIndex`（索引）与 `SearchOnSealedColumn`（逐块暴力）之间选路，增长段由 `SearchOnGrowing` 依临时索引是否覆盖可见边界在 `SearchOnIndex` 与 `BruteForceSearch` 之间选路，各段只回局部 Top-k，最终由 `SearchReduce` 归并成全局答案。

## 机制是什么

### 分发发生在两个层次，别混成一个

向量搜索的"分发"实际有两层，名字相近但职责完全不同。

**第一层是 Go 层的跨段扇出。** `internal/querynodev2/segments/search.go` 里的 `searchSegments` 接收一个 `segments []Segment` 和 `segType`，它不关心段内部怎么算，只负责把请求送到每一段、收集每组结果。入口有两个：查历史（已封存）段的 `SearchHistorical` 用 `SegmentTypeSealed`，查流式（增长）段的 `SearchStreaming` 用 `SegmentTypeGrowing`。两者都先做段合法性校验（`validateOnHistorical` / `validateOnStream`），再进 `searchSegments`。

**第二层是 C++ 段的内部路径选择。** 每个 `Segment.Search` 落到 segcore 的 C++ 实现：封存段进 `ChunkedSegmentSealedImpl::vector_search`，增长段进 `SearchOnGrowing`。这一层才真正决定"用索引还是暴力"。把它和 Go 层混在一起，就会以为存在一个统一的"索引开关"——实际上没有，每段各自判断。

### 跨段扇出：并发、单段快路径与 publish gate 重试

`searchSegments` 只是薄封装，真正逻辑在 `searchSegmentsWithRetry` 与 `searchSegmentsAttempt`。`searchSegmentsAttempt` 先按 `segType` 选监控标签（sealed/growing），然后准备一个长度等于段数的 `searchResults` 切片——**每段结果按索引位写回**，所以输出顺序与输入段顺序一致，并发不会打乱对应关系。

并发策略有一处值得记的细节：当 `len(segments) == 1` 时走"单段快速路径"，直接 `executeSegment`，跳过 `errgroup`/goroutine 的开销；只有多段时才创建 `errgroup.WithContext(ctx)`，为每段起一个 goroutine，最后 `errGroup.Wait()`。这是个小优化，但说明设计者把 goroutine 创建也当成成本。

`executeSegment` 在调用 `searcher` 前先查 `ctx.Err()`，并用 `metricsutil.NewSearchSegmentAccessRecord` 记录这次段访问，`defer accessRecord.Finish(err)` 收口。`searcher` 里调 `s.Search(ctx, searchReq)`，把耗时记进 `QueryNodeSQSegmentLatency` 与 `QueryNodeSegmentSearchLatencyPerVector`——后者除以 `GetNumOfQuery()` 得到"每条查询向量的段搜索延迟"。

重试逻辑在 `searchSegmentsWithRetry`：一次 attempt 若报错，先把已成功的结果挑出来（非 nil）并 `cleanup`（默认 `DeleteSearchResults`，用于释放 C 侧结果内存）。然后只在一条件下重试——`segType == SegmentTypeSealed && segcoreutil.IsSegmentReadGateBusy(err)`，也就是**只有封存段撞上 publish gate 忙才重试**，用 `waitSegmentReadGateRetry` 做退避等待。增长段或其他错误一律直接返回。这个不对称来自 sealed 段的索引发布协议：索引在切换视图时短暂拒绝读，等一等就能过；增长段的暴力扫描没有这种窗口。

### 封存段的三分支：就绪位图才是真正的选择器

`ChunkedSegmentSealedImpl::vector_search` 是封存段选路的核心。它先 `CapturePublishedState()` 拿到一个不可变快照，从快照里取出字段元数据与三组位图，然后按下面的优先级分叉：

1. **`binlog_index_bitset` 命中**（临时 binlog 索引就绪）：从 `vec_binlog_config` 取配置拿 `GetSearchConf(search_info)`，用 `CreateIndexReader` 建 reader，动态转成 `IVectorReader`，走 `SearchOnSealedIndex`，并标记 `used_interim_index_ = true`。
2. **`index_ready_bitset` 命中**（正式索引就绪）：同样建 reader 走 `SearchOnSealedIndex`；若 `global_refine_enable_` 且 refine 开启，先用 `GetEffectiveSearchTopk` 放大 topk 供精排。
3. **都没命中**：断言 `field_data_ready_bitset` 为真、row_count 大于零，取出 `get_column` 的原始列，走 `SearchOnSealedColumn` 暴力扫描。

这个顺序很关键：**临时索引优先于正式索引**。原因是一段刚 flush 时先建 binlog 索引让查询尽快可用，正式索引随后才补上；查询必须优先用已经能在这一刻服务数据的那个。三条分支各有一条 `tracer::AddEvent`（`finish_searching_vector_temperate_binlog_index` / `finish_searching_vector_index` / `finish_searching_vector_data`），排障时按事件名就能知道走了哪条路。

### 增长段的索引覆盖判定：不是"有没有索引"，是"索引够不够新"

`SearchOnGrowing` 的分派比封存段更微妙。它先 `PinGrowingIndex(op_context, vecfield_id)` 拿到临时索引的 pin，然后算一个布尔 `index_covers_query = index_pin && index_pin.CoveredRowEnd() >= plan_bound && data_type != DataType::VECTOR_ARRAY`。三个条件缺一不可：索引存在、索引覆盖的行末端不小于查询的可见边界、字段不是向量数组。

`plan_bound` 来自 `info.active_count_`（若计划已冻结可见行前缀）或 `segment.get_active_count(timestamp)`（MVCC 时间戳下的可见行）。这是关键：**索引可能已经建到某一行，但查询只能看见更早的行**；反过来也可能索引落后于写入。只有索引覆盖末端 `>=` 可见边界，才敢用它。

条件满足时走 `SearchOnIndex`：把 `search_conf.metric_type_` 改成 reader 自己的 `Metric()`，把 `active_count_` 设成 `min(plan_bound, CoveredRowEnd())`，然后调用索引搜索，并标记 `used_interim_index_ = true`。条件不满足时退回原始 generation：拿 `vec_ptr->acquire_chunks()` 的 chunk 快照，逐块 `BruteForceSearch`。注释明确写了 pin 在判定之前完成，目的是让"能力检查与 chunk 遍历之间"不会发生回收导致的空读。

### 两条路径的公共骨架：局部 Top-k 与 merge

无论索引还是暴力，段内搜索的产物都是 `SearchResult`，其中 `seg_offsets_` 是段内行偏移、`distances_` 是对应距离。暴力路径用 `SubSearchResult final_qr(num_queries, topk, metric_type, round_decimal)` 收集每个 chunk 的候选，`sub_qr = BruteForceSearch(...)` 后 `final_qr.merge(sub_qr)`——**每段先截到 topk 再返回**，这正是全局 topk 不需要全量排序的原因。索引路径则由 reader 直接把结果写进 `SearchResult`。

到了 Go 层，`search_reduce.go` 的 `SearchReduce` / `SearchGroupByReduce` 把各段结果按 PK（或 PK+element）去重、按距离排序，截成最终的 topk。`ReduceSearchResultData` 是具体执行函数。所以"每段局部 topk → 全局归并"是贯穿 C++ 与 Go 的统一模式。

<figure class="wiki-viz" data-viz="milvus-search-path-fork" data-kind="flow-chart" data-title="封存段三分支与增长段两分支：一次搜索按段当时具备的能力选路"></figure>

## 数据结构长什么样

### 跨段分发的数据形态

`searchSegmentsAttempt` 里的 `searchResults := make([]*SearchResult, len(segments))` 是一组指针切片，每个元素对应一个段的局部结果。它和 `segments []Segment` 一一对应：**下标即段身份**，所以并发写回不会串位。`SearchRequest` 则是所有段共享的同一份查询描述——查询向量、topk、度量类型、搜索字段 ID（`SearchFieldID()`）、过滤表达式等。

`ExistIndex(searchReq.SearchFieldID())` 在 attempt 阶段被逐段调用：没有目标字段索引的段 ID 被收进 `segmentsWithoutIndex` 仅用于 debug 日志，它**不影响选路**——真正选路在 C++ 侧按就绪位图做。这说明 Go 层的 `ExistIndex` 只是可观测性信息，不是分发判据。

### 封存段的三组就绪位图

`vector_search` 从 `CapturePublishedState()` 的快照里读三个位图：

| 位图 | 含义 | 命中后走的路 |
|---|---|---|
| `binlog_index_bitset` | flush 后生成的临时 binlog 索引就绪 | `SearchOnSealedIndex` + `used_interim_index_ = true` |
| `index_ready_bitset` | 正式 ANN 索引就绪 | `SearchOnSealedIndex`，可能先放大 topk 做 refine |
| `field_data_ready_bitset` | 原始向量列已加载 | `SearchOnSealedColumn` 暴力扫描 |

三者是能力声明而非状态机：它们可以同时为真，此时按上面顺序取第一个。快照机制（`CapturePublishedState`）保证一次搜索读到的位图与字段元数据来自同一发布代际，避免读到"位图说索引好了、reader 对象却还没建"的撕裂状态。

### 增长段的可见边界量

`SearchOnGrowing` 围绕一组边界量做算术，理解它们才能读懂分岔：

- `plan_bound`：查询能看见的最大行号（`info.active_count_` 或 `segment.get_active_count(timestamp)`）。
- `CoveredRowEnd()`：临时索引已覆盖到的行末端。
- `logical_bound`：`bitset.empty()` 时取 `plan_bound`，否则 `min(bitset.size(), plan_bound)`；空的 bitset 表示"无过滤"而非"零行"，不能拿它的 size 去夹断边界。
- `active_count`：有 nullable offset mapping 时是 `offset_mapping.ValidCountBelow(logical_bound)`，否则就是 `logical_bound`；它是实际要扫的物理行数。

`active_count == 0` 时（全为 null）直接 `FillEmptySearchResult` 返回，不进任何搜索路径。

### SubSearchResult 与 SearchResult

`SubSearchResult`（`internal/core/src/query/SubSearchResult.cpp`）是暴力路径的临时容器，构造参数是 `(num_queries, topk, metric_type, round_decimal)`。它的 `merge` 把每个 chunk 的候选并进来并始终保持 topk 上限。`SearchResult`（`internal/core/src/common/QueryResult.h`）是最终产物，关键字段 `distances_`（`std::vector<float>`）、`seg_offsets_`（`std::vector<int64_t>`），还有 `used_interim_index_`、`element_level_`、`vector_iterators_` 等标志。段内搜索结束后，`final_qr.mutable_offsets()` 与 `final_qr.mutable_distances()` 被移进 `search_result`。

### SearchOnIndex 的位图准备

索引路径不是直接把 bitset 交给 knowhere 就完事。`SearchOnIndex` 要处理"可见前缀"：当 `active_count == 0` 时直接返回空结果；当 `active_count >= 0 && bitset.empty()` 时用 `PinBitset` 造一个长度为 `active_count` 的全 false 前缀位图（`TargetBitmap visible_prefix(count, false)`），因为 knowhere 把空 bitset 当作 `IDSelectorAll`，不显式给前缀就会扫到冻结边界之后的行。当 bitset 比 `active_count` 长时用 `subview(0, active_count)` 收窄。向量迭代器场景还会造一个 owned_filter 逐位拷贝 bitset 的内容。最后 `search_bitset.set_require_id_boundary(true)` 要求 knowhere 尊重 ID 边界，再调 `reader.Search(dataset, ProjectVectorSearchParams(search_conf), search_bitset, search_result)`。这一步把"查询可见性"翻译成 knowhere 能理解的位图约束，是 MVCC 边界与索引搜索之间的桥。

### 段搜索的统一产物

无论走哪条路径，段内搜索最终都落到 `SearchResult` 的 `seg_offsets_` 与 `distances_` 两个平行数组：前者是段内行偏移（或元素偏移），后者是对应距离，下标一一对应。`unity_topK_` 记录实际返回的 topk，`total_nq_` 记录查询向量数，这两个元数据让上层归并能正确解释结果。暴力路径还会设置 `element_level_` 标志，表示偏移是元素级而非行级——group by 场景据此选择去重键。这些字段的整齐划一是"路径差异被局部 topk 吸收"的物理基础：上层不需要知道结果来自索引还是暴力，只按这两个数组做归并。

<figure class="wiki-viz" data-viz="milvus-search-segment-links" data-kind="graph-relate" data-title="一次搜索请求到各段执行器的扇出指向与结果回流"></figure>

## 怎么实现的

### 第一步：入口按段状态分流到历史/流式两条链

`SearchHistorical` 与 `SearchStreaming` 是两个公开的扇出入口。前者先 `validateOnHistorical(ctx, manager, collID, partIDs, segIDs)` 拿到封存段列表，以 `SegmentTypeSealed` 调 `searchSegments`；后者用 `validateOnStream` 与 `SegmentTypeGrowing`。两者开头都查 `ctx.Err()`，已取消的请求直接返回。这个分层意味着"历史段"和"流式段"在 Go 层就是两次独立的扇出——调用方需要分别发起，再合并两次的结果。

### 第二步：searchSegmentsWithRetry 包住 attempt，处理 sealed 的 publish gate

`searchSegments` 一行转调 `searchSegmentsWithRetry(ctx, mgr, segments, segType, searchReq, DeleteSearchResults, waitSegmentReadGateRetry)`。`searchSegmentsWithRetry` 是一个无限 `for` 循环：调 `searchSegmentsAttempt`，成功就返回；失败则挑出非 nil 的结果做 `cleanup(validResults)` 释放资源，然后判断能否重试。判据是 `segType != SegmentTypeSealed || !IsSegmentReadGateBusy(err)` 时直接返回错误——换句话说只有"sealed 段 + publish gate 忙"两类条件同时成立才重试。`retryCount` 递增后调 `waitRetry(ctx, retryCount)` 等待；若等待函数返回错误（通常是 ctx 取消），循环结束。debug 日志记下 `retryCount`。这个设计的意图是：索引发布切换视图时有一小段读拒绝窗口，等一下就能恢复；其他失败重试无意义。

### 第三步：searchSegmentsAttempt 准备结果与标签

`searchSegmentsAttempt` 先按 `segType` 决定 `searchLabel`：`commonpb.SegmentState_Growing` 用 `metrics.GrowingSegmentLabel`，否则用 `metrics.SealedSegmentLabel`。取 `paramtable.GetStringNodeID()` 作为监控的节点维度。然后 `searchResults := make([]*SearchResult, len(segments))` 分配结果槽。接着有一段"无索引段"统计：遍历 `segments`，`if !seg.ExistIndex(searchReq.SearchFieldID())` 就把段 ID 追加到 `segmentsWithoutIndex`。这段统计**只影响最后的 debug 日志**，不参与选路。

### 第四步：单段快路径与多段 errgroup 并发

`executeSegment` 是每段实际执行的闭包。它先 `if ctx.Err() != nil { return ctx.Err() }`，再用 `metricsutil.NewSearchSegmentAccessRecord(getSegmentMetricLabel(seg))` 建访问记录并 `defer accessRecord.Finish(err)`——注意 `err` 是闭包外声明的变量，由 `searcher` 的返回赋值，这样 Finish 能看到最终错误。`searcher` 调 `s.Search(ctx, searchReq)` 得到 `searchResult`，写进 `searchResults[idx]`，然后用 `timerecord` 记耗时：绝对延迟记进 `QueryNodeSQSegmentLatency`，除以 `GetNumOfQuery()` 的每向量延迟记进 `QueryNodeSegmentSearchLatencyPerVector`，两者都带 nodeID 与 searchLabel 标签。

分发分两种：`len(segments) == 1` 时直接 `executeSegment(ctx, segments[0], 0)`；多段时创建 `errgroup.WithContext(ctx)`，对每段 `errGroup.Go(func() error { return executeSegment(groupCtx, seg, segIdx) })`，注意 `segIdx := i` 与 `seg := segment` 的局部变量捕获是 Go 并发循环的标准写法。最后 `errGroup.Wait()`。任一 goroutine 返回错误，整个 attempt 失败——这也解释了为什么有 cleanup：部分段已经写好了结果，失败时要统一释放。

### 第五步：封存段 vector_search 先取快照再分三路

C++ 侧 `ChunkedSegmentSealedImpl::vector_search` 一进来就拿 `std::shared_lock vector_state_lck(mutex_)` 与 `auto snapshot = CapturePublishedState()`。它断言 `snapshot->system_field_ready`，从 `snapshot->fields->operator[](field_id)` 取字段元数据并断言 `is_vector()`。然后读取三组就绪位图按优先级分叉。

**分支一（binlog 临时索引）**：`get_bit(snapshot->binlog_index_bitset, field_id)` 为真时，从 `runtime->vec_binlog_config.find(field_id)` 取配置，调 `config_it->second->GetSearchConf(search_info)` 生成一份适配临时索引的搜索配置（可能与原配置不同，比如 topk 或度量参数），`CreateIndexReader` 建 reader、转 `IVectorReader`、断言 reader 完整，调 `SearchOnSealedIndex`，最后把 reader 移进 `output.resource_pins_`（仅当产生 vector_iterators 时），标记 `used_interim_index_ = true`。

**分支二（正式索引）**：`get_bit(snapshot->index_ready_bitset, field_id)` 为真时，若 `search_info.global_refine_enable_` 且 `IsIndexRefineEnabledLocked` 为真，`search_info.topk_ = GetEffectiveSearchTopk(search_info)` 放大 topk 供后续精排截断。然后同样建 reader 走 `SearchOnSealedIndex`，事件名是 `finish_searching_vector_index`。

**分支三（暴力）**：前两个位图都没命中时，断言 `field_data_ready_bitset` 为真、`row_count > 0`，`get_column` 拿列指针并断言非空。若度量是 BM25 或 MHJACCARD 且 `index_meta` 有该字段，取 `GetFieldIndexMeta(field_id).GetIndexParams()` 填 `index_info`（暴力算 BM25/MinHash 时需要参数）。最后调 `SearchOnSealedColumn`，事件名 `finish_searching_vector_data`。

### 第六步：SearchOnSealedIndex 用 reader 搜并收口迭代器

`SearchOnSealedIndex`（在 `SearchOnSealed.cpp`）先断言 `reader.Metric() == search_info.metric_type_`——度量类型不匹配直接失败，这是"选度量即选索引"的强约束。它按 `query_offsets` 是否为 null 生成 knowhere dataset：null 时用 `GenDataSet(num_queries, dim, query_data)`；非 null 时（embedding list 场景）用 `query_offsets[num_queries]` 作为向量总数，并把 offsets、count、NQ 都 Set 进 dataset。然后处理 bitset：若有 `iterator_v2_info_` 走 `CachedSearchIterator`；否则 `PrepareVectorIteratorsFromIndex` 尝试建迭代器，若 `!use_iterator` 就直接 `reader.Search(dataset, ProjectVectorSearchParams(search_info), search_bitset, search_result)`。最后 `FinalizeVectorSearchOffsets` 处理元素级偏移映射，写回 `total_nq_` 与 `unity_topK_`。

### 第七步：SearchOnSealedColumn 逐块暴力并 merge

暴力路径 `SearchOnSealedColumn` 先 `CheckBruteForceSearchParam(field, search_info)` 校验参数。它处理 nullable 列的 offset mapping：`column->IsNullable()` 时需要 physical→logical 的 id 映射，调 `BuildValidRowIds`；元素级搜索且 element nullable 时调 `BuildElementPhysicalToLogicalIds`。若 `offset_mapping.GetValidCount() == 0`（全 null）直接 `FillEmptySearchResult` 返回。

然后建 `SubSearchResult final_qr`，`vector_chunks = column->GetAllChunks(op_context)`，`num_chunk = column->num_chunks()`，逐块循环：取 `pw->Data()` 与 `chunk_row_nums(i)`，包装成 `RawDataset{offset, dim, chunk_size, vec_data}`；若有 offset mapping 就 `GetPhysicalToLogicalIds` 并用 `AttachOffsetMappingIds` 把 bitset 换成物理 id 空间。每块二选一：有 `iterator_v2_info_` 走 `CachedSearchIterator`，`use_vector_iterator` 走 `PackBruteForceSearchIteratorsIntoSubResult`，否则 `sub_qr = BruteForceSearch(...)` 再 `final_qr.merge(sub_qr)`。循环结束把 `final_qr` 的 offsets/distances 移进 result。**每块只保留局部 topk，merge 时再合并**——这就是"局部截断 + 全局归并"的落地位置。

### 第八步：SearchOnGrowing 的索引覆盖判定与回退

`SearchOnGrowing` 开头注册 `vector_search_provider`（用于 strict group search 的二次过滤），然后取 schema、insert record、字段元数据，校验 `IsVectorDataType` 并 `CheckBruteForceSearchParam`。`plan_bound` 按 `info.active_count_` 或 `segment.get_active_count(timestamp)` 算出。`vec_ptr->acquire_chunks()` 拿到 chunk 快照，`index_pin = segment.PinGrowingIndex(op_context, vecfield_id)`。

`index_covers_query` 三条件成立时走索引：`dynamic_cast` 拿 `IVectorReader`，`is_sparse` 判定稀疏，构造 `SearchDataset`，`search_conf.metric_type_ = reader->Metric()`，`search_conf.active_count_ = min(plan_bound, CoveredRowEnd())`，调 `SearchOnIndex` 并标记 `used_interim_index_ = true`，`register_vector_search_provider()` 后返回。

否则走暴力回退：`chunks.empty()` 时若有 offset mapping 且 `ValidCountBelow(plan_bound) == 0`，或断言 `plan_bound == 0`，都 `FillEmptySearchResult` 返回。正常路径算 `logical_bound`、`active_count`，`active_count == 0` 直接返回空。`max_chunk = upper_div(active_count, vec_size_per_chunk)`，逐 chunk 循环：取 chunk data、算 row_begin/row_end、处理 offset mapping、组 `RawDataset`，然后 `sub_qr = BruteForceSearch(...)` + `final_qr.merge(sub_qr)`。收尾把 offsets/distances 移进 result，写 `unity_topK_`、`total_nq_`。

### 第九步：SearchOnIndex 的可见前缀与位图边界

`SearchOnIndex`（`internal/core/src/query/SearchOnIndex.cpp`）处理的正是"索引可能比可见数据新"的问题。注释写明：增长中的临时索引可能在计划冻结可见逻辑前缀之后继续推进，而 knowhere 把空 bitset 当 `IDSelectorAll`，所以无过滤快路径也必须带一个显式的 `active_count` 前缀，否则冻结边界之后追加的行会占据 ANN top-k。

实现上：`active_count == 0` 直接 `FillEmptySearchResult`；`active_count >= 0 && bitset.empty()` 时用 `pin_visible_prefix` 造一个长度 `active_count` 的全 false `TargetBitmap` 并 `PinBitset`；`active_count >= 0 && !bitset.empty()` 时若 bitset 比 active_count 长就 `subview(0, active_count)` 收窄。向量迭代器场景还会造一个 owned_filter 逐位拷贝。`if (active_count >= 0) search_bitset.set_require_id_boundary(true)` 要求 knowhere 尊重 ID 边界。最后 `PrepareVectorIteratorsFromIndex` / `iterator_v2` / `reader.Search` 三选一。

### 第十步：段内结果与跨段归并的分工

段内搜索只产出"这个段的局部 topk"，全局答案由 `search_reduce.go` 的 `SearchReduce` / `SearchGroupByReduce` 合成。`ReduceSearchResultData` 接收一组 `SearchResultData`，按距离归并、按主键去重（group by 场景用 (PK, element) 复合键），截成最终 topk。这个分工让搜索路径可以百花齐放（索引/暴力/迭代器/稀疏），而归并逻辑只有一份——**选路的差异被收敛在"局部 topk"这个统一接口上**。

<figure class="wiki-viz" data-viz="milvus-search-candidate-pool" data-kind="collection-state" data-title="各段先截局部 top-k 再归并：候选池如何随段结果收缩"></figure>

## 一次操作里数据怎么变

一次对三个封存段与两个增长段的 Top-10 查询，数据形态大致这样演变：

1. **入口分流**：调用方分别发起 `SearchHistorical`（三段）与 `SearchStreaming`（两段）。前者 `validateOnHistorical` 出三个段 ID，`SegmentTypeSealed`；后者 `validateOnStream` 出两个段 ID，`SegmentTypeGrowing`。
2. **跨段扇出**：每个 `searchSegmentsAttempt` 分配对应长度的结果切片，用 `errgroup` 起 goroutine，每段拿到同一份 `SearchRequest`。某段撞上 publish gate 忙时，attempt 失败、清理已出结果、`waitSegmentReadGateRetry` 后重试整批 attempt。
3. **段内选路**：封存段 A 的 `index_ready_bitset` 命中，建 reader 走 `SearchOnSealedIndex`；段 B 只有 `binlog_index_bitset`，走同一函数但用 `GetSearchConf` 生成的配置；段 C 只有原始列，走 `SearchOnSealedColumn` 逐块暴力。增长段 D 的临时索引 `CoveredRowEnd() >= plan_bound`，走 `SearchOnIndex`；段 E 索引落后，退回 `BruteForceSearch` 扫 chunk。
4. **局部截断**：每段把结果攒进 `SubSearchResult`，每块/每次 merge 都维持 topk=10 上限，最终每段只回 10 条 `(seg_offsets_, distances_)`。段 E 若 `active_count == 0`（可见行全 null），`FillEmptySearchResult` 回 10 条空位。
5. **跨段归并**：`SearchReduce` 收齐五组局部结果，按距离排序、按 PK 去重，截成全局 Top-10。`SearchGroupByReduce` 在分组场景按复合键去重。
6. **返回**：客户端拿到十条全局最近邻，完全不知道背后三段走了三种路径、两段走了两种路径，也不知道某个段重试过一次 publish gate。

再看一次"路径切换"对数据形态的直接影响。假设段 A 的正式索引在查询中途才就绪：第一次查询时它只有原始列，走 `SearchOnSealedColumn`，逐块暴力得到局部 topk；第二次查询时 `index_ready_bitset` 已置位，它改走 `SearchOnSealedIndex`，结果同样是一组 `(seg_offsets_, distances_)`。归并层看到的输入形态完全不变——变的只是段内耗时与 `used_interim_index_` 标记。这正是"统一接口吸收路径差异"的实际收益：能力升级不需要通知上层。反过来看段 E：如果写入快于临时索引推进，`CoveredRowEnd()` 落后于 `plan_bound`，它就一直走暴力路径，直到索引追上才切换；在这之前，它的延迟曲线会明显高于其他段，但结果正确性不受影响。

整个过程中最值得记的是**"路径差异被局部 topk 吸收"**：无论段内用索引还是暴力，交给归并层的都是同样形态的 `(offsets, distances)` 局部 topk。这让分发策略可以自由演化而不触动归并逻辑，代价是排障时必须依赖 tracer 事件与 `used_interim_index_` 才能知道某个结果到底是哪种路径算出来的。

## 关键取舍

**索引优先于暴力，但临时索引优先于正式索引。** `vector_search` 的三个分支按能力优先级排序，且 binlog 临时索引排在正式索引之前。这是为了让刚 flush 的数据尽快可查——宁可用临时索引先服务，也不等正式索引建完。代价是 `used_interim_index_` 标记要一路带到上层，让可观测性知道这次召回走的是临时结构。

**索引覆盖判定用"末端 >= 可见边界"而不是"有索引就用"。** `SearchOnGrowing` 的 `index_covers_query` 三条件把"索引新不新"变成算术比较。这避免了读到索引里尚未可见的行（MVCC 正确性），代价是临时索引稍微落后就整段退回暴力扫描——延迟会跳变，但正确性有保障。

**空 bitset 不当作"零行"。** `SearchOnIndex` 与 `SearchOnGrowing` 都专门注释了这一点：空 bitset 表示"无过滤"，若拿它的 `size()`（0）去夹断边界会把搜索结果清零。正确的边界是 `active_count`。这个坑很隐蔽，因为"空集合"在多数语境里确实意味着零。

**单段快路径 vs 并发。** `len(segments) == 1` 时不建 errgroup，省掉 goroutine 调度；多段才并发。这是把并发 overhead 当成真实成本的小优化，说明设计者不迷信"一律并发"。

**publish gate 只让 sealed 重试。** 增长段撞错不重试，sealed 段撞 publish gate 忙才退避重试。这是按两类段的更新协议差异做的非对称设计——索引切换视图是 sealed 特有的短暂窗口。

## 边界与常见误解

**误解一：以为"按段类型选路径"是一个全局开关。** 实际上封存段内部还有三分支、增长段内部还有两分支，`segType` 只决定 Go 层扇出哪一批段（历史/流式），不决定段内用索引还是暴力。

**误解二：以为 `ExistIndex` 决定某段是否走索引。** 它只在 `searchSegmentsAttempt` 里收集 `segmentsWithoutIndex` 用于 debug 日志，真正选路在 C++ 侧按 `index_ready_bitset` / `binlog_index_bitset` / `field_data_ready_bitset` 做。

**误解三：以为封存段有正式索引就一定走它。** `binlog_index_bitset` 的优先级更高，临时 binlog 索引存在时优先用它，正式索引被跳过。

**误解四：以为增长段有临时索引就一定用它。** 必须 `CoveredRowEnd() >= plan_bound` 且非 `VECTOR_ARRAY` 才用；索引落后于可见写入时退回暴力扫描。

**误解五：以为空 bitset 会把搜索结果清零。** 空 bitset 表示"无过滤"。`SearchOnIndex` 会显式构造长度为 `active_count` 的全 false 可见前缀位图，`SearchOnGrowing` 用 `plan_bound` 而非 bitset.size() 作边界，都专门防了这个坑。

**误解六：以为每段返回全部候选，由顶层排序。** 每段用 `SubSearchResult` 在本地就截到 topk，`merge` 时维持上限；`SearchReduce` 收的是各组局部 topk，不是全量候选。这正是"全局 topk 不需要全量排序"的由来。

**误解七：以为一次 `Search` 只扇出一次。** 历史段与流式段是两个独立入口（`SearchHistorical` / `SearchStreaming`），调用方要分别发起再合并；同一时刻一个查询可能触发两次跨段扇出。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/querynodev2/segments/search.go` | `searchSegments` / `searchSegmentsAttempt` | 跨段并发扇出、单段快路径、结果槽按段下标写回 |
| `internal/querynodev2/segments/search.go` | `searchSegmentsWithRetry` | sealed publish gate 忙时的退避重试 |
| `internal/core/src/segcore/ChunkedSegmentSealedImpl.cpp` | `vector_search` | 三组就绪位图的优先级分派 |
| `internal/core/src/query/SearchOnSealed.cpp` | `SearchOnSealedIndex` / `SearchOnSealedColumn` | 索引搜索与逐块暴力两条实现 |
| `internal/core/src/query/SearchOnGrowing.cpp` | `SearchOnGrowing` | 索引覆盖判定与暴力回退 |
| `internal/core/src/query/SearchOnIndex.cpp` | `SearchOnIndex` | 可见前缀位图与 ID 边界要求 |
| `internal/core/src/query/SubSearchResult.cpp` | `merge` | 局部 topk 的合并与截断 |
| `internal/querynodev2/segments/search_reduce.go` | `SearchReduce` / `ReduceSearchResultData` | 全局多路归并 |

## 参考

- [Milvus 源码仓库：query 层](https://github.com/milvus-io/milvus/tree/master/internal/core/src/query)：`SearchOnGrowing`、`SearchOnSealed`、`SearchOnIndex` 的选路与暴力搜索实现。
- [Milvus 架构：查询节点与段](https://milvus.io/docs/architecture_overview.md)：sealed/growing 段的加载与检索职责划分。
- [Milvus 索引说明文档](https://milvus.io/docs/index.md)：ANN 索引与暴力搜索的适用场景，以及度量类型与索引的绑定关系。
- [Knowhere 向量检索引擎](https://github.com/milvus-io/knowhere)：`IVectorReader`、`BitsetView`、`IDSelector` 的底层实现。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）的索引扫描与顺序扫描选择，和 Milvus 这一页的"按段能力选路"是同构问题，但粒度不同。主核在计划层按代价估计选 index scan 或 seq scan，一旦选定就对整个关系成立；Milvus 的选择下沉到**每一段、每一次搜索**，同一查询里可以同时跑四种路径。五条工程启示：

1. **能力判定要在最近的发布代际上做。** Milvus 用 `CapturePublishedState` 把位图与元数据绑在同一快照里，避免"位图说好了、reader 还没建"的撕裂。给 agent 设计多组件状态机时，能力探针必须读同一版本的一致性视图。
2. **"有没有"不等于"够不够新"。** `CoveredRowEnd() >= plan_bound` 把索引可用性变成可见性边界的算术比较。凡是缓存/索引可能领先于可见数据，都要显式比较边界而不是只看存在性。
3. **把策略差异收敛到统一接口。** 索引与暴力都输出 `(offsets, distances)` 局部 topk，归并层完全不感知路径。这让 agent 系统里的多实现策略可以独立演化。
4. **空集合语义要显式定义。** 空 bitset = 无过滤而非零行，代码里专门注释并显式构造前缀位图。协议里含糊的空值语义，迟早变成一次全量清零的事故。
5. **可观测性要能回答"走了哪条路"。** 三条 tracer 事件与 `used_interim_index_` 标记让排障能定位到具体路径。给 agent 的检索链路也应当记录每次决策的分支与理由，而不是只记最终结果。
