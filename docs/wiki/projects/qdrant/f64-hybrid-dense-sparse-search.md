---
project: qdrant
feature: hybrid-dense-sparse-search
title: 稠密加稀疏同查：双路召回混合查询
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/collection_manager/segments_searcher/search.rs
    symbols: [SegmentsSearcher, search, execute_searches, process_search_result_step1, BatchResultAggregator]
  - path: lib/collection/src/collection_manager/segments_searcher/segment_search.rs
    symbols: [search_in_segment, group_search_batches, execute_batch_search]
  - path: lib/shard/src/search.rs
    symbols: [CoreSearchRequestBatch, SearchBatchGroup, group_search_batches, BatchSearchParams]
  - path: lib/segment/src/segment/read_view/search.rs
    symbols: [search_batch, process_search_result]
  - path: lib/segment/src/index/sparse_index/sparse_vector_index/read_view/search.rs
    symbols: [search, search_query, search_sparse]
  - path: lib/collection/src/shards/local_shard/query.rs
    symbols: [do_planned_query, PrefetchResults, fusion_rescore]
  - path: lib/collection/src/collection/query.rs
    symbols: [intermediates_to_final_list, rrf_scoring, score_fusion]
---

# 稠密加稀疏同查：双路召回混合查询

## 先讲个场景

你要在一个集合里同时做两种检索：一路按语义相似度找——把查询句编码成稠密向量，在 HNSW 图上找语义相近但用词完全不同的段落；另一路按关键词精确匹配找——把查询切成词元，在稀疏倒排表里找那些罕见术语命中的文档。单独用任一路都有明显盲区：稠密向量对"XYZ-9000 型号"这种精确标识符不敏感，会把语义相近的普通型号排上来；稀疏倒排对"怎么让程序跑得更快"这种没有原词命中的 paraphrase 无能为力。

直觉做法是把两路结果简单拼起来，但两者的分数根本不在同一量纲上：余弦相似度落在固定的小区间，BM25 或稀疏权重却是无上界的累加值，直接按分排序会让稀疏路永远压过稠密路。qdrant 的做法是把两路当成两个独立的 prefetch 子查询，各自用自己的向量名、自己的索引、自己的参数检索，返回两组候选，再在集合层用 RRF 倒数秩或 DBSF 分布融合成一份结果。稠密路走的是命名向量对应的 HNSW 图，稀疏路走的是另一个命名向量对应的倒排索引，两者同住一个段、共用一套批处理调度，但索引结构互不干扰。

理解这一页要抓住四件事：两路子查询在请求里怎么并存、段内调度怎么让两路各走各的索引而不互相污染、分段结果怎么汇总、以及融合为什么被放到集合层而不是段内。这四件事合起来，就是"混合查询是组合而不是新索引"这句话的完整含义。

## 一句话职责

让一次查询携带稠密与稀疏两路 prefetch，两路各自按命名向量走 HNSW 图或稀疏倒排独立召回，由 SegmentsSearcher 分段并行执行并汇总，最终在集合层用 RRF 或 DBSF 把两组候选融合成一份去重的排序结果。

## 机制是什么

### 混合查询不是第三种索引

最容易产生的误解是以为"混合查询"意味着库里存在一种同时存稠密与稀疏的复合索引。源码里没有任何这样的结构。它的真实形态是：用户的查询请求里带多个 prefetch，每个 prefetch 指向一个向量名和一个查询向量；向量名决定了段内走哪一套 `vector_index`。稠密向量名指向 HNSW 索引（或未建图时的精确扫描），稀疏向量名指向 `SparseVectorIndex`，后者内部是词项到倒排表的映射。两者共处同一个 `Segment`，但通过 `vector_data` 这张按名索引的表分开存放，互不干扰。

这意味着混合查询的全部_cost_都落在"两路各查一次再融合"上，不需要为它额外维护数据结构。增删一路只是多一个 prefetch、多一个向量名，索引侧零改动。这也是为什么用户可以自由组合：稠密加稠密（两个不同距离度量）、稠密加稀疏、稀疏加稀疏、甚至加一路全文 BM25——全文查询走的是另一条 `texts` 通道，和向量搜索一起被并发调度。

### prefetch 与融合的分工边界

两路 prefetch 是叶子搜索，`root` 查询是融合器。源码的查询计划把每路 prefetch 压成一个叶子搜索请求塞进 `searches` 列表，最终合并成一个 `CoreSearchRequestBatch` 下推给段。融合不在这批请求里做——`FusionInternal::Rrf` 与 `FusionInternal::Dbsf` 的 rescoring 发生在 `fusion_rescore`（分片级）与 `intermediates_to_final_list`（集合级）两处。分工的依据仍然是"分数是否与点相互独立"：融合需要看到每一路的完整名次或分布，必须等所有路的候选都到位，因此属于集合层的工作。

### 段内按参数分组，而不是按向量混合

段收到一批 `CoreSearchRequest` 后，第一件事不是逐条查，而是调用 `group_search_batches` 分组。判断能否并进同一组的依据是 `BatchSearchParams`：搜索类型、向量名、过滤、with_payload、with_vector、top、搜索参数全部相同，只有查询向量不同的请求才能合成一组，用一次 `search_batch` 调用完成。稠密路与稀疏路的向量名不同，因此天然落进不同组——这正是"两路互不干扰"在调度层的体现：它们不会把各自的查询向量塞给对方的索引。分组只合并连续请求，保证结果拼回去后顺序与输入一致。

<figure class="wiki-viz" data-viz="qdrant-hybrid-dual-layers" data-kind="arch-layers" data-title="稠密图与稀疏倒排在同一段内分层并行的架构图"></figure>

## 数据结构长什么样

### CoreSearchRequestBatch 与分组结构

`CoreSearchRequestBatch` 只是 `searches: Vec<CoreSearchRequest>` 的一层包装。`CoreSearchRequest` 带着查询（含向量名）、过滤、参数、limit、offset、with_payload、with_vector 与 score_threshold。注意 `score_threshold` 在转换成 `BatchSearchParams` 时被显式忽略，注释写明它"applied to the merged result, not by the segment"——阈值是融合后统一裁的，不是每路各自裁的。这个细节决定了混合查询里阈值语义是全局的。

`SearchBatchGroup` 是分组产物：一个 `BatchSearchParams` 加一组 `query_vectors`。同一组共享一份参数，只把查询向量换成批里的多个。这既省去重解析向量索引与构造过滤上下文，也把"哪些请求能共用一次段调用"变成了可判定的结构比较。`SearchType` 枚举把查询分成 Nearest、RecommendBestScore、RecommendSumScores、Discover、Context、FeedbackNaive 六类，不同类型不能同组——一次段调用只能用一种打分实现。

### 段内结果的三层形状

`SegmentsSearcher` 内部用类型别名把结果的嵌套层次写得清楚：`SegmentBatchSearchResult` 是"一批请求里的一个请求"的结果，`BatchSearchResult` 是"段 × 批 × 点"的三维形状。`execute_searches` 返回 `(BatchSearchResult, Vec<Vec<bool>>)`，第二个矩阵记录每个段是否还有更多点可搜——这是概率采样要不要补搜的依据，不是融合的输入。`process_search_result_step1` 把这些结果喂进 `BatchResultAggregator`，按 batch id 分别归并。

对混合查询而言，同一批里既有稠密路请求也有稀疏路请求，`BatchResultAggregator` 会为每个请求独立维护 TopK；它们不会在段层被融合，而是各自作为一路候选往上送。融合要等 `PrefetchResults` 把 `search_results`、`scroll_results`、`text_results` 三份都收齐后才开始。

### 稀疏路的内部读视图

稀疏索引的 `SparseVectorIndexReadView` 在 `search` 里接收一批查询向量，先判断是否需要 IDF 再加权，然后逐个调用 `search_query`。`search_query` 按查询类型分派：Nearest 走 `search_nearest_query`，其余（Recommend/Discover/Context 等）走 `search_scored` 精确打分路径；再往下 `search_sparse` 用倒排表累分、`search_plain` 在稠密存储上逐点扫。这意味着稀疏路不需要 HNSW 图——它靠词项倒排与权重累加直接定位候选，和稠密路的图游走是完全不同的计算路径。稠密路则在 `vector_data.vector_index().search` 里按命名向量找到自己的索引实现，两者通过同一个 `search_batch` 入口汇合，却在入口之后彻底分开。

### 两路配置在集合参数里分层声明

稠密路与稀疏路的配置从建集合起就是分开的两张表：稠密向量走 `VectorParams` 声明维度与距离度量，稀疏向量走稀疏参数声明修饰器与索引选项。它们按向量名登记进同一份集合配置，因此一个集合可以同时持有若干稠密命名向量与若干稀疏命名向量，混合查询只是从中各挑一路。这个分层还解释了为什么两路的 `limit` 可以各自设定、互不影响——每一路的候选规模是它自己请求里的字段，不存在一个统一的"混合查询 limit"。真正需要统一处理的只有融合之后的 `offset` 与 `score_threshold`，这两项属于 `ShardQueryRequest` 的根层级，作用于所有路合并之后的那份结果，而不是分派给任何单路。理解这一层配置分离，就不会把稠密的距离度量误套到稀疏路上，也不会以为给稠密路设的过滤会悄悄改变稀疏路的候选集。

<figure class="wiki-viz" data-viz="qdrant-hybrid-coverage-diff" data-kind="state-diff" data-title="只稠密只稀疏与双路召回的结果覆盖差异"></figure>

## 怎么实现的

### 请求到计划：两路 prefetch 如何并存

用户侧的 REST 请求经转换后成为 `ShardQueryRequest`，`prefetches` 是子查询数组，`query` 是融合器。转换入口在集合层完成：每一路 prefetch 的查询向量按向量名解析成内部的 `ScoringQuery`，两路的 `using` 向量名保留在各自的请求里。计划器递归压平后，每个叶子 prefetch 变成一条 `CoreSearchRequest`，连同可能的 scroll 与 text 请求分别进 `searches`、`scrolls`、`texts` 三个列表；root 的融合类型记进 `RootPlan` 的 rescore 阶段。

### 段间并行，段内分组顺序执行

`SegmentsSearcher::search` 先拿 segment holder 的读锁，收集所有非追加段与追加段，然后为每个段 spawn 一个 blocking 任务，任务里调用 `search_in_segment`。这些任务被 `AbortOnDropHandle` 包住并丢进 `FuturesUnordered`——`execute_searches` 按完成顺序收集结果，再用请求下标回填到正确位置。这就是段间并行： shard 的数据被切成多个段，每段独立跑自己的那批请求。

段内则不同：`search_in_segment` 里 `for (group, shared_filter) in groups` 是顺序循环，每个组调一次 `execute_batch_search`。因此稠密组与稀疏组在同一段里是依次执行的，不是同时跑。这一点对延迟账很关键——混合查询的延迟不是"两路完全并行取最小值"，而是"段间并行、段内两路按组顺序累加"，总时长由最慢段的分组批次决定。把段数调多能让段间并行度上升，但段内两路的总和降不下来。

### 概率采样与补搜

当段数大于一且可用点数非零时，`search` 会打开概率采样：`sampling_limit` 按段点数与全局点数的比例算出每段该取多少，避免十个段各取 limit 导致取回十倍候选再丢九倍。采样后若某段结果的最差分仍高于全局最差分、且该段确实还有更多点，就记进 `searches_to_rerun`，第二轮对该段关闭采样重搜。这段逻辑对两路一视同仁——稠密与稀疏都走同一套采样判定，因为采样发生在结果聚合层，与索引类型无关。

### 融合在哪里发生

融合分两级。分片级 `fusion_rescore` 把本片各路的 `Vec<Vec<ScoredPoint>>` 交给 `rrf_scoring` 或 `score_fusion(ScoreFusion::dbsf_weighted(...))`，再按阈值与 limit 截断。集合级 `intermediates_to_final_list` 在所有分片结果聚齐后，对 root 是 Fusion 的情况再做一次同样的融合，并统一处理 offset 与 score_threshold——因为跨分片融合必须看到全局名次，单看一片的倒数秩是错的。RRF 逐路按名次累加倒数、天然不需要量纲对齐；DBSF 先对每路分数做分布归一化再加权，适合分数本身有区分度的场景。两者都在这里把两路候选合成一份去重结果。

<figure class="wiki-viz" data-viz="qdrant-hybrid-dual-timeline" data-kind="timeline-gantt" data-title="稠密与稀疏两路召回到融合收尾的时间轴"></figure>

## 一次操作里数据怎么变

### 用户发一次混合查询

请求带两个 prefetch：一路稠密 nearest，向量名 `text-dense`，limit=50，hnsw_ef=128；一路稀疏 nearest，向量名 `text-sparse`，limit=50；root 是 RRF 融合，limit=10。此刻两路还没有任何检索发生，只是请求里的两组配置。向量名是区分两路的关键——它决定了后续段内走 HNSW 图还是稀疏倒排。

### 计划器压平并下推

计划器把两路 prefetch 各生成一个 `CoreSearchRequest`，塞进同一个 `CoreSearchRequestBatch`；root 的 RRF 记入 rescore 阶段。`do_planned_query` 把这批请求交给 `SegmentsSearcher::search`，同时并发跑 scroll 与 text 请求（这里没有则为空），`tokio::try_join!` 等三者都返回。此刻数据形态从"带融合的查询树"变成"一批待执行叶子搜索 + 一棵合并计划"。

### 段执行：两路各走各的索引

每个段拿到这批请求，`group_search_batches` 发现两条请求的向量名不同，分成两组。第一组走 `vector_data` 里 `text-dense` 的 HNSW 索引，图上游走捞出 50 个点；第二组走 `text-sparse` 的 `SparseVectorIndexReadView::search`，`search_sparse` 扫词项倒排累加权重，也捞出 50 个点。两组的中间结果分别进 `BatchResultAggregator` 的不同 batch 槽。段间这些任务并行跑，`execute_searches` 按完成顺序收集后回填。

### 汇总与融合

`BatchResultAggregator.into_topk()` 产出每路在全局段的 TopK，装进 `PrefetchResults`。分片级 `fusion_rescore` 先对本片两路做 RRF：每路内部按名次给倒数分，同一个点若在两路都出现则分数相加，排序后取前若干。集合级 `intermediates_to_final_list` 聚齐所有分片后对融合结果再做一次 RRF、统一按 offset 与 limit 截成 10 条。用户拿到的是一份已经去重、由两路共同贡献的排序列表——只稠密时召回不到的精确术语文档、只稀疏时召回不到的语义相近文档，现在都可能出现在结果里。若换成 DBSF 融合，流程里唯一变化的是融合函数：每路先按自己的分数分布做归一化，再按配置的权重相加，因此那些在单路上分数特别高的点能被保留下来，代价是要为每路准备合适的权重。

### 两路带过滤时的额外处理

若两路各自带不同的过滤条件，`group_search_batches` 会把它们分进不同组，段内为每组单独解析过滤上下文；若两路共享同一个过滤，`share_group_filters` 会把同一个过滤在该段上只解析一次，供两组共用。这一步纯粹是性能优化，不改变两路召回的语义——过滤在段内进入候选集之前就生效，和"先过滤后融合"的语义等价。要留意 score_threshold 不在这里生效：它是根层级字段，等两路融合完成、统一排序后才按阈值裁剪，所以不要把"每路阈值"和"全局阈值"混为一谈。

## 关键取舍

**组合而非新索引。** 混合查询复用已有的稠密索引与稀疏索引，代价是两路各查一次、融合多一步；收益是不用维护任何复合结构，增删一路零成本。这换来极大的组合自由度，但也意味着调优要分别调两路的参数（hnsw_ef、稀疏权重或 IDF）再加融合参数（RRF 的 k、DBSF 的权重）。

**RRF 免量纲对齐 vs DBSF 更精细。** RRF 只看名次，不关心稠密余弦与 BM25 分数尺度差异，开箱即用但对分数分布信息视而不见；DBSF 先做分布归一化再加权，能利用分数强弱，却对每路的分数分布敏感。选哪个本质是"要不要相信分数绝对值"的取舍。

**段间并行 vs 段内顺序。** 段越多，段间并行度越高，但段内稠密组与稀疏组仍顺序执行、延迟相加。想降低混合查询延迟，调段数比调并行度更直接；这不是 bug，而是批分组机制的结构性约束。

**融合放在集合层。** 倒数秩与分布归一化都依赖完整候选集，放在分片级会算出错误的全局名次。代价是集合层要等所有分片返回，串行点在融合这一步——这是保证正确性必须付的通信代价。

## 边界与常见误解

- **误解：混合查询需要建一种复合索引。** 不需要。源码里没有复合索引结构，两路各自用命名向量对应的索引，稠密走图、稀疏走倒排，"混合"只发生在查询与融合层。
- **误解：两路在同一段里完全并行。** 不是。`search_in_segment` 按 `group_search_batches` 分组后顺序执行各组；并行发生在段与段之间（`FuturesUnordered`），段内两路是依次跑的。
- **误解：每路各自的 score_threshold 会在段内生效。** 不会。`BatchSearchParams::from` 显式忽略 `score_threshold`，注释写明它作用在合并结果上；阈值是融合后统一裁的。
- **误解：两路分数可以直接相加排序。** 不能。稠密与稀疏分数不同量纲，RRF 用倒数秩绕开量纲，DBSF 用分布归一化对齐后才加权。直接相加会让无上界的一路压过另一路。
- **边界：融合必须有 prefetch。** root 是 Fusion 却没有 prefetch 会在校验阶段被拒（"cannot apply Fusion without prefetches"），因为没有输入源就无法融合。
- **边界：全文 BM25 走的是另一条通道。** 它进 `texts` 列表而非 `searches`，与向量 prefetch 并发执行、结果一起进 `PrefetchResults`，融合时才汇合；不要以为它也走稀疏倒排索引。
- **边界：不同查询类型不能同组。** `SearchType` 六类互不相同，稠密路与稀疏路即使向量名巧合相同、查询类型不同也会被拆成两组，无法共用一次段调用。

## 源码落点

| 职责 | 路径 | 关键符号 |
|---|---|---|
| 分段并行搜索与结果汇总 | `lib/collection/src/collection_manager/segments_searcher/search.rs` | `SegmentsSearcher`、`execute_searches`、`process_search_result_step1`、`BatchResultAggregator` |
| 段内分组与批搜索 | `lib/collection/src/collection_manager/segments_searcher/segment_search.rs` | `search_in_segment`、`group_search_batches`、`execute_batch_search` |
| 批请求与分组结构 | `lib/shard/src/search.rs` | `CoreSearchRequestBatch`、`SearchBatchGroup`、`BatchSearchParams` |
| 段内搜索入口 | `lib/segment/src/segment/read_view/search.rs` | `search_batch`、`process_search_result` |
| 稀疏倒排读路径 | `lib/segment/src/index/sparse_index/sparse_vector_index/read_view/search.rs` | `search`、`search_query`、`search_sparse` |
| 分片级融合调度 | `lib/collection/src/shards/local_shard/query.rs` | `do_planned_query`、`PrefetchResults`、`fusion_rescore` |
| 集合级融合收尾 | `lib/collection/src/collection/query.rs` | `intermediates_to_final_list`、`rrf_scoring`、`score_fusion` |

## 参考

- [Qdrant 官方文档：混合查询](https://qdrant.tech/documentation/concepts/hybrid-queries/)
- [Qdrant 官方文档：查询 API 与 Prefetch](https://qdrant.tech/documentation/concepts/querying/)
- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)

## 与主核 / AI 的关系

这一页对应主核里"多执行源归并"的思路：把不同类型的检索压成同构的叶子请求批次，用统一的批调度与聚合器跑完，再把语义相关的融合留到上层。对 AI 工程而言，混合查询是 RAG 检索层的标准配方——向量召回负责语义泛化，关键词或稀疏召回负责精确术语与标识符，两者用 RRF 融合能在不调权重的情况下同时补上彼此的盲区。要记住两个实践要点：一是两路向量名要分开声明，稠密与稀疏各有自己的命名向量配置；二是融合的延迟由最慢段与段内两路之和决定，调 `hnsw_ef` 或稀疏 limit 时不只看召回，也要看它对整条批链路时长的贡献。
