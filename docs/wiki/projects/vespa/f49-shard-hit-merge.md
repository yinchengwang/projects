---
project: vespa
feature: shard-hit-merge
title: 多节点命中归并：分片结果合并与截断
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/prelude/cluster/ClusterSearcher.java
    symbols: [ClusterSearcher, doSearch, searchMultipleDocumentTypes, perSchemaSearch, processResult, createQueries, resolveSchemas, mergeWith, asUnorderedHits, trim]
  - path: container-search/src/main/java/com/yahoo/search/dispatch/InterleavedSearchInvoker.java
    symbols: [InterleavedSearchInvoker, sendSearchRequest, topKOptimize, getSearchResult, mergeResult, appendRemainingIfNeeded, estimateHitsToFetch, insertNetworkErrors, deferConnectionFailure]
  - path: container-search/src/main/java/com/yahoo/search/dispatch/TopKEstimator.java
    symbols: [TopKEstimator, estimateK, estimateExactK, computeN, MIN_N]
  - path: container-search/src/main/java/com/yahoo/search/Result.java
    symbols: [Result, mergeWith, totalHitCount, deepHitCount]
  - path: container-search/src/main/java/com/yahoo/search/result/HitGroup.java
    symbols: [HitGroup, trim, ensureSorted, sort, sortableWithSortData, isAuxiliary]
  - path: container-search/src/main/java/com/yahoo/search/ranking/GlobalPhaseRanker.java
    symbols: [GlobalPhaseRanker, getRerankCount, rerankHits, validateNoSorting]
---

# 多节点命中归并：分片结果合并与截断

## 先讲个场景

你向一个 Vespa 集群发一条查询，请求 10 条命中。集群里有 12 个内容节点，文档按 bucket 散落在这些节点上；你查的源里还声明了 3 个 schema。直觉上会以为后端把 12 个节点的命中全部收回来，排个大序，再给你前 10 条。真实做法完全不同：每个内容节点先在本地按排序截断，只回传一个远小于全量的候选窗口；容器拿到这些"各自的最好一批"后，在内存里按分数归并，只保留全局最优的那一页。这里藏着一个反直觉的数学事实——全局 Top-10 可能全部来自同一个分片，其他 11 个分片一条都不贡献。所以每个分片绝不能只回自己最小的 10 条中"看起来够用"的一部分，它至少要回全局页大小那么多候选，容器才不会漏掉本该命中的结果。这一页拆开两层并行——schema 级的并发搜索与节点级的并发分发、本地截断用的 TopK 概率估算、容器里的双指针归并去重、元信息合并与最终的窗口切页。读懂之后你会明白，分布式检索的代价和正确性都压在"每个分片回多少"这一个数字上。

## 一句话职责

容器把各内容节点独立搜出的本地候选在内存里按分数归并成全局有序列表，再按 `offset`/`hits` 切出请求那一页；归并只保留全局最优窗口，少回一条就可能漏掉本该命中的结果。

## 机制是什么

### 两级并行：schema 级与节点级

归并发生在两个不同的层级，先分清它们才不会把机制混在一起。**schema 级**在 `ClusterSearcher.searchMultipleDocumentTypes`：一次查询若解析出多个 schema，容器给每个 schema 克隆一份 Query，起一个 `FutureTask` 并发跑 `perSchemaSearch`，最后把各 schema 的结果合并。**节点级**在 `InterleavedSearchInvoker`：一个 schema 的搜索打到一组内容节点，它把查询并发发给所有 invoker，再按到达顺序逐个回收结果、边收边并。两级都有"先并行发散、后内存归并"的同构形状，但责任不同：前者合并不同文档类型，后者合并同一文档类型散落在不同节点上的分片。

### 本地截断：分片只回一个窗口

`InterleavedSearchInvoker.sendSearchRequest` 在真正下发前先记住原始的 hits/offset，然后调 `topKOptimize`。后者算出 `neededHits = query.getHits() + query.getOffset()`，再用 `TopKEstimator.estimateK(neededHits, estimateNodes)` 估算每个节点取多少条就够——得到的 q 一般小于 neededHits。随后 `query.setHits(q); query.setOffset(0)`：把起点归零、把每节点取数压到 q。所有 invoker 收到的是同一份改写后的 Query；下发完毕再把原始 hits/offset 写回对象，让上层看到的窗口不受影响。内容节点因此只回 q 条候选，而不是全量命中。

### 为什么 q 可以小于全局页大小

`TopKEstimator` 用 StudentT 分布估算：要在 n 个分区里拿到全局 Top-k，每个分区平均只要取 k/n 条，加上一个由置信概率与偏斜因子决定的方差余量。`computeN` 把偏斜折进有效分区数，`estimateExactK` 算出 `k/n + t·sqrt(variance)`，`estimateK` 最后用 `Math.min(k, ceil(...))` 封顶——所以 q 绝不会超过 k，在最保守的情形下才等于 k。源码注释把这条优化叫作 top-k probability：它用概率换传输量，代价是有极小概率漏掉全局 Top-k。查询可以用 `Dispatcher.topKProbability` 属性覆盖默认置信度，把 q 调回更保守的值。

### 归并：双指针边收边并

`InterleavedSearchInvoker.getSearchResult` 维护一个 `merged` 的 `LeanHit` 列表。每收到一个 invoker 的结果，`mergeResult` 做三件事：调 `result.mergeWith(partialResult.getResult())` 合并元信息；把非 lean 的辅助命中（分组、错误信息）单独挑出来；然后用两个下标 `indexCurrent`/`indexPartial` 在"当前累积列表"和"本批候选"上做有序归并。两指针各自读出命中，用 `compareTo` 比分数，小的进 merged、对应指针前移；相等的视为重复命中，只放进一条、两指针同时前移。循环条件是 `merged.size() < needed`——needed 就是 `offset + hits`。收尾由 `appendRemainingIfNeeded` 把某一侧剩余命中补进来，直到凑满 needed 为止。源码里并没有"归并堆"，是这条按序双指针的合并把候选压到窗口大小。

### 元信息合并与覆盖度

`Result.mergeWith` 只合并元信息，不合并命中：`totalHitCount` 与 `deepHitCount` 累加、耗时 `timeAccountant.merge`、覆盖度 `Coverage.merge`。命中由调用方另行 `addAll`。这个分工很关键——命中要去重和按序合并，元信息只需要求和；把两者放在一个方法里反而会出错。`CoverageAggregator` 逐个累加每个节点的覆盖度，`adjustedDegradedCoverage` 在节点失败时按冗余度调低覆盖率，`insertNetworkErrors` 根据 `hasNoAnswers`/`hasParticipatingAnswers` 决定网络错误是作为错误返回还是仅写进 trace。

### 全局截断发生在容器

节点级归并最后把命中切到 `[offset, offset+hits)` 并 `setOffset(0)`——源码注释"Now we are all trimmed down"。schema 级合并则在 `searchMultipleDocumentTypes` 里统一做：多 schema 各自把 offset 归零、按 offset+hits 取数，合并后再 `mergedResult.hits().trim(query.getOffset(), query.getHits())`。若结果有排序器，还要先 `fill(mergedResult, SORTABLE_ATTRIBUTES_SUMMARY_CLASS)` 补齐排序属性，否则 trim 没有排序依据。全局相位开启时，`perSchemaSearch` 走的是"扩张窗口—跨节点重排—切页—复原"那条路径。

<figure class="wiki-viz" data-viz="vespa-shard-merge-window-state" data-kind="collection-state" data-title="各分片回传候选在容器归并窗口里的状态：每片只回 q 条，窗口只留全局最优的一页"></figure>

## 数据结构长什么样

### 两级容器里的命中形态

| 层 | 命中容器 | 存的形态 | 谁截断 |
|---|---|---|---|
| 内容节点 | 本地排序结果 | 按分数排好的候选 | 节点按 q 条截断 |
| 节点级归并 | `List<LeanHit> merged` | 精简命中，按分数有序 | 双指针压到 needed 条 |
| schema 级合并 | `HitGroup` | 完整 `Hit`，可含辅助命中 | `trim(offset, hits)` |
| 返回给调用方 | `Result.hits()` | 最终页 | 由上面两步共同决定 |

`LeanHit` 是节点级归并用的精简命中，只带排序与标识所需的数据，避免把完整文档摘要在网络上传输；需要时再用 fill 侧补摘要。`HitGroup` 是容器侧的命中数组，带排序状态与监听器，支持 `ensureSorted()` 与 `trim()`。两条路径最终汇到同一个 `Result`，但中途命中的形态不同——这也是为什么 `Result.mergeWith` 不负责命中合并。

### needed 与 q 的关系

| 量 | 计算处 | 含义 |
|---|---|---|
| `neededHits` | `topKOptimize` | `hits + offset`，全局要保留的窗口 |
| `estimateNodes` | `topKOptimize` | 均衡时是节点数；偏斜时用 `1/maxContentShare` 折算 |
| `q` | `TopKEstimator.estimateK` | 每节点实际请求数，`q ≤ neededHits` |
| `merged.size()` | `mergeResult` | 累积命中数，到达 needed 即停 |

`group.isBalanced()` 为真时 estimateNodes 等于 invoker 个数；数据偏斜时改用 `min(invokers.size(), (int)(1 / group.maxContentShare()))`，把内容最多的那个节点当作"每个节点都有那么多数据"来估算，保证 q 不至于太小。`group.isSparse()` 时跳过概率估算、直接 q = neededHits。每个 invoker 还按 `invokerContentShare` 拿到差异化的 contentShare，用于覆盖度换算。

### TopKEstimator 的三个参数

`TopKEstimator` 构造时接收 freedom（自由度）、defaultProbability（置信概率）与 skewFactor（偏斜因子），内部预计算 64 个默认累积概率值以便查表。`MIN_N = 2` 是启用估算的最小分区数——只有一个节点时 `estimateK` 直接返回 k，不做概率截断。`estimateK` 有两个重载：一个用默认置信度，一个接受查询属性传入的覆盖值；后者在 `needEstimate(p)` 为真（0 < p < 1）时才生效。把置信概率设成 1 就等于关闭优化、每节点取满 neededHits。

### Result 的元信息桶

`Result` 上参与归并的字段有 `totalHitCount`（全局命中总数累加）、`deepHitCount`（深层命中计数）、`timeAccountant`（耗时合并）与 `coverage`（覆盖度合并）。`mergeWith` 后再 `addAll(asUnorderedHits())` 才是完整合并——先元信息后命中，顺序可调但两步都不能省。`asUnorderedHits()` 取的是"潜在无序"的视图，调用方若后续要按序切页，必须先 `HitGroup.ensureSorted()`。

### 覆盖度与错误的携带方式

`CoverageAggregator` 记录 askedNodes、answeredNodes、failedNodes；`TimeoutHandler` 在 `minSearchCoverage < 100` 时换成 `AdaptiveTimeoutHandler`，按已回答节点数决定是否继续等。`connectionFailures` 列表暂存连接失败，等所有节点回答后再由 `insertNetworkErrors` 决定是否升级为错误——有其他节点成功时只标记为 partial 错误，避免一条查询因为个别节点失败而整体失败。覆盖度、部分错误与命中一起构成"这次归并是否可信"的完整画面。

<figure class="wiki-viz" data-viz="vespa-shard-merge-sequence" data-kind="sequence-diagram" data-title="分片回结果到容器归并的往返时序：先本地截断再回传，容器只做按序合并与切页"></figure>

## 怎么实现的

### 第一步：解析要搜哪些 schema

`ClusterSearcher.doSearch` 先看 `schema2Searcher.size()`。只有一个 schema 时直接 `perSchemaSearch`；多个时进入 `searchMultipleDocumentTypes`。`resolveSchemas` 按 restrict、sources、全部 schema 的优先级解析出集合；`resolveSourceSubset` 把 source 展开成 cluster 里的 schema，再过滤掉不在 `schema2Searcher` 里的项。解析结果是"这次查询实际要打哪些后端"。

### 第二步：给每个 schema 克隆查询

`createQueries` 先 `query.getModel().getQueryTree()` 解析一次查询树——克隆前先解析，避免每个副本各解析一遍。若只有一个 schema，直接复用原 Query；多个时对每个 schema `query.clone()`，然后 `q.setOffset(0)`、`q.setHits(query.getOffset() + query.getHits())`、`q.getModel().setRestrict(schema)`。每个副本都从第 0 条开始取，取满整个窗口——这样各 schema 的候选可以直接按分数比较，而不用带着各自的 offset 做复杂换算。

### 第三步：并发跑各 schema 的搜索

`searchMultipleDocumentTypes` 为每个 schema 建一个 `FutureTask<>(() -> perSchemaSearch(entry.getKey(), entry.getValue()))`，用 `OtelTracing.withCurrentContext(task)` 包一层，让异步线程继承 trace 上下文。executor 拒绝时退回 `task.run()` 在当前线程同步执行，保证不丢结果。所有任务提交后再逐个 `task.get()`。`perSchemaSearch` 内部先 transfer 各种 rank 计数与 match-phase 上限，再调 `schema2Searcher.get(schemaName).search(...)`，这条调用最终落到 `InterleavedSearchInvoker`。

### 第四步：估算每个节点取多少

`topKOptimize` 算 neededHits 与 estimateNodes，再 `estimateHitsToFetch` 委托给 `TopKEstimator.estimateK`。`estimateNodes` 在均衡时是 invoker 数，偏斜时用最大内容占比折算；稀疏组跳过估算。若 query properties 里设了 `Dispatcher.topKProbability`，`estimateHitsToFetch` 走带 p 的重载，否则走默认置信度。得到的 q 通过 `query.setHits(q); query.setOffset(0)` 写进下发用的 Query。`query.trace` 在 q < neededHits 时记一笔，便于事后核对优化是否生效。

### 第五步：并行下发并恢复窗口

`sendSearchRequest` 记住 originalHits/originalOffset，给每个 invoker 设 monitor 后循环调用 `invoker.sendSearchRequest(query, contentShare * invokerContentShare(...), context)`。context 在 invoker 间串联，供 rpc 层复用连接上下文。循环结束后 `query.setHits(originalHits); query.setOffset(originalOffset)`——改写只发生在下发期间，上层持有的 Query 不被污染。这是"临时改写—复原"的又一次实践，与 f48 里全局相式的窗口处理同构。

### 第六步：边收边并

`getSearchResult` 建一个容量 `query.getHits()` 的 `InvokerResult`，`merged = List.of()`。循环 `availableForProcessing.poll(nextTimeout, MILLISECONDS)` 取已响应的 invoker；取到就 `invoker.getSearchResult()`、`deferConnectionFailure` 暂存连接失败、`mergeResult` 合并，然后 `ejectInvoker` 把它移出集合。超时或队列空就退出循环。`nextTimeout` 由 `timeoutHandler.nextTimeoutMS(answeredNodes)` 动态给出——覆盖度不够就多等一会儿，够了就尽早返回。

### 第七步：双指针归并去重

`mergeResult` 的核心是一段按序合并：两个下标分别在 current 与 partial 上走，`currentHit.compareTo(incomingHit)` 小于零取 current、大于零取 partial、等于零视为重复只取一条。`appendRemainingIfNeeded` 把剩下的一侧补到 needed 为止。循环每次都检查 `merged.size() < needed`，所以累积列表永远不会超过窗口。分组命中作为辅助命中单独走 `GroupingResultAggregator.mergeWith`，最后 `toAggregatedHit()` 并回结果——它不占 top-k 的位置。

### 第八步：合并元信息与切页

收集结束后 `insertNetworkErrors` 处理错误，`adjustedDegradedCoverage` 调整覆盖度，然后把 `merged` 切到 `[offset, offset+hits)` 加进 `result.getLeanHits()`，最后 `query.setOffset(0)`。schema 级这一层则在 `processResult` 里做：`mergedResult.mergeWith(result)` 累加元信息、`mergedResult.hits().addAll(result.hits().asUnorderedHits())` 收集命中；全部收完后按 `query.getOffset()/getHits()` 判断是否需要 `trim`，有排序器就先 `fill` 补排序属性再切。两层切页共用 `HitGroup.trim`，它先 `ensureSorted()` 再按序号切片。

### 第九步：全局相式的特殊路径

若选中 rank profile 配了 global-phase，`getRerankCount` 返回正数，`perSchemaSearch` 走另一条路：`useHits = max(wantOffset + wantHits, rerankCount)`，`setOffset(0)`、`setHits(useHits)`，让节点回足够多的候选；`rerankHits` 跨节点重排后 `trim(wantOffset, wantHits)`，再把窗口复原。`validateNoSorting` 先检查：全局相位与显式排序互斥，有显式排序就返回错误。这条路径是"窗口扩张—重排—切页—复原"的完整闭环。

### 它不解决什么

它不做跨查询的全局排序索引——归并只在单次查询的内存里发生，每次都重新比较。它不做结果缓存——命中按分数比较后即丢弃多余候选。它不保证 100% 召回——top-k 概率估算天然允许一个小概率漏掉全局最优；要确定性召回就把置信度调到 1。它也不负责文档摘要的拉取——那是 fill 侧的事，归并阶段只传 lean hit。

### 上下游是谁

- **上游**：`ClusterSearcher` 解析 schema、克隆 Query，`GlobalPhaseRanker` 决定是否需要放大窗口。
- **下发**：`InterleavedSearchInvoker.topKOptimize` 估算 q，`sendSearchRequest` 并发分发到各节点。
- **回收**：`getSearchResult`/`mergeResult` 双指针归并，`CoverageAggregator` 累计覆盖度。
- **合并**：`processResult` 累加元信息、收集命中，`HitGroup.trim` 做最终切页。
- **下游**：调用方拿到全局有序的一页，`totalHitCount` 反映跨节点累加的命中总数。

<figure class="wiki-viz" data-viz="vespa-shard-merge-truncate-matrix" data-kind="matrix-grid" data-title="分片返回数与全局页大小的截断关系矩阵格：q 不超过 needed，少回就会漏掉全局命中"></figure>

## 一次操作里数据怎么变

看一次 `hits=10&offset=0` 的查询打到 3 个内容节点、2 个 schema 的集群，窗口数据怎么走完全程。

1. **解析 schema**：`resolveSchemas` 从 sources 展开出 2 个 schema，`createQueries` 解析查询树一次，克隆出两份 Query，各自 `setOffset(0)`、`setHits(10)`。
2. **并发搜索**：`searchMultipleDocumentTypes` 起两个 FutureTask，各跑一次 `perSchemaSearch`。每个 schema 的搜索进入自己的 `InterleavedSearchInvoker`，面向 3 个内容节点。
3. **估算 q**：`topKOptimize` 算 neededHits=10，均衡组 estimateNodes=3。`estimateK(10, 3)` 约算出 q=6（k/n≈3.3，加方差余量，封顶 10）。`query.setHits(6)`、`setOffset(0)`。
4. **并行下发**：3 个 invoker 各收到 `hits=6, offset=0` 的 Query，本地按分数取前 6 条回传。原始窗口 10/0 在下发后写回。
5. **边收边并**：第一个节点回 6 条，merged 就是这 6 条；第二个节点回 6 条，`mergeResult` 双指针归并，比较分数、去重，凑到 needed=10 就停；第三个节点再回时，已有 10 条，`mergeResult` 虽仍会比并去重，但累积列表不再增长。
6. **节点级切页**：offset=0，merged 的前 10 条就是最终页，`setOffset(0)` 保持不变。
7. **schema 级合并**：两个 FutureTask 完成，`processResult` 把两份结果 `mergeWith`——`totalHitCount` 累加两个 schema 的命中总数——再 `addAll(asUnorderedHits())` 收集命中。
8. **全局切页**：`query.getHits()=10`、`mergedResult.hits().size()` 可能大于 10（两个 schema 各贡献 10），`fill` 补排序属性后 `trim(0, 10)` 取全局最优 10 条。
9. **返回**：调用方拿到 10 条全局有序命中，`totalHitCount` 是两个 schema 累加后的总数。若开了 global-phase，第 5 步的 q 会换成 `max(10, rerankCount)`，重排后再切页。

整段旅程里有三个数字容易混淆：`neededHits=10` 是全局窗口，`q=6` 是每节点取数，`merged.size()` 是累积命中数。它们分别属于估算、下发、回收三个阶段，不能当成同一个"取数"。

### 分片只回自己最小的几条会怎样

假设全局 Top-10 恰好全在节点 A 上。节点 A 回 6 条、节点 B/C 各回 6 条，归并时 A 的 6 条分数都高于其他节点，把它们全收进来后还差 4 条——这 4 条本来应该也是 A 的第 7–10 名，但 A 只回了 6 条，于是被 B/C 的命中填上，全局 Top-10 出现错误。这正是"每节点至少回 q 条、q 按概率模型算"要防的事：q 越大，这种跨分片分数倾斜导致的漏召回概率越低。把 `topKProbability` 设成 1 时 q=neededHits，每个节点都回满 10 条，理论上不会漏，代价是传输量涨到 3×10。

### 失败节点如何影响结果

若 3 个节点中有 1 个连接失败，`deferConnectionFailure` 先把失败暂存，`insertNetworkErrors` 在循环结束后看 `coverageAggregator.hasParticipatingAnswers()`——有其他节点回答就把这条失败标成 partial error，不作为整体错误返回。`adjustedDegradedCoverage` 按冗余度调低覆盖率，调用方从 coverage 里能看到"这次只查了部分数据"。归并本身照常进行，只是命中数可能不足一页——返回短页而不是报错，这与 f48 的短页语义一致。

## 关键取舍

**每分片多取 vs 少取。** q 越大召回越稳、传输越贵；`TopKEstimator` 用 StudentT 分布把 q 压到 k/n 加一个方差余量，用极小概率的漏召回换显著的传输节省。把置信概率设成 1 可关掉这个优化。

**并行 vs 串行。** schema 级用 FutureTask 并发、节点级用 invoker 并行，代价是内存里要维护归并状态与 trace 上下文传递；收益是总延迟接近最慢的那个分片，而不是所有分片之和。"归并代价与分片数成正比"说的是 CPU 与传输量，不是墙钟时间。

**双指针 vs 堆。** 源码用按序双指针合并两条有序列表，复杂度 O(总命中数)、且天然去重；若用堆要在每次插入时维护堆性质，反而更慢，也解释不了"选题叫归并堆、源码却没有堆"的落差。

**偏斜估计 vs 均衡假设。** 均衡组按节点数估算，偏斜组用最大内容占比折算，避免某个热点节点数据远超平均时 q 被低估。代价是要维护 `maxContentShare` 这类统计。

**临时改写 vs 固定窗口。** 下发时把 offset 归零、hits 改成 q，收完再复原；上层看到的 Query 始终是原始窗口。代价是窗口在下发期间是"假"的，调试时要记住这个短暂的形状变化。

## 边界与常见误解

- **以为容器把所有节点的全部命中拉回来排序，其实每个节点先本地截断只回 q 条**：q 由 `TopKEstimator.estimateK` 算出，一般远小于全局命中数。
- **以为归并用的是一个全局大顶堆，其实 `mergeResult` 是两条有序列表上的双指针合并**：`compareTo` 相等时视为重复只取一条，`merged.size()` 到 needed 就停。
- **以为 q 一定等于全局 hits，其实 `estimateK` 用 `Math.min(k, ...)` 封顶**：k/n 加方差余量通常小于 k，只有最保守情形才等于 k。
- **以为 offset 在节点级归并里也要参与比较，其实下发前已 `setOffset(0)`**：各节点从第 0 条回候选，offset 只在最终 `trim` 时使用。
- **以为 `Result.mergeWith` 会合并命中，其实它只累加 totalHitCount/deepHitCount/耗时/覆盖度**：命中由 `addAll(asUnorderedHits())` 另行收集。
- **以为节点失败会让整条查询报错，其实有其他节点回答时只标 partial error**：`insertNetworkErrors` 按 `hasParticipatingAnswers` 决定错误级别。
- **以为 schema 级合并可以直接 trim，其实有排序器时要先 `fill` 补排序属性**：否则 `HitGroup.trim` 的 `ensureSorted()` 没有排序依据。
- **以为全局相位与排序能同时开，其实 `validateNoSorting` 会返回错误**：global-phase 靠跨节点重排，与显式排序互斥。
- **以为 top-k 概率估算保证 100% 召回，其实它明确允许小概率漏掉全局 Top-k**：要确定性召回得把置信概率调到 1。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `container-search/src/main/java/com/yahoo/prelude/cluster/ClusterSearcher.java` | `searchMultipleDocumentTypes` / `createQueries` / `processResult` | schema 级并发、克隆查询、元信息合并与切页 |
| `container-search/src/main/java/com/yahoo/search/dispatch/InterleavedSearchInvoker.java` | `topKOptimize` / `mergeResult` / `getSearchResult` | 节点级 q 估算、双指针归并、边收边并 |
| `container-search/src/main/java/com/yahoo/search/dispatch/TopKEstimator.java` | `estimateK` / `estimateExactK` | StudentT 概率模型算每节点取数 |
| `container-search/src/main/java/com/yahoo/search/Result.java` | `mergeWith` | 命中总数、深层计数、耗时与覆盖度累加 |
| `container-search/src/main/java/com/yahoo/search/result/HitGroup.java` | `trim` / `ensureSorted` | 最终按序号切页与短页返回 |
| `container-search/src/main/java/com/yahoo/search/ranking/GlobalPhaseRanker.java` | `getRerankCount` / `rerankHits` | 全局相位的窗口放大与跨节点重排 |

## 参考

- [Vespa 文档：Search API](https://docs.vespa.ai/en/search-api.html)：hits/offset 与多 schema 查询的返回形态。
- [Vespa 文档：Content clustering](https://docs.vespa.ai/en/content-clustering.html)：文档如何按 bucket 分布到内容节点与副本组。
- [Vespa 源码：InterleavedSearchInvoker.java](https://github.com/vespa-engine/vespa/blob/master/container-search/src/main/java/com/yahoo/search/dispatch/InterleavedSearchInvoker.java)：节点级并行分发与双指针归并实现。

## 与主核 / AI 的关系

归并链给"分布式结果怎么正确又便宜地收回"提供了五条可迁移的启示。

1. **本地截断要按全局窗口算。** 每节点回多少直接决定召回正确性，`TopKEstimator` 用概率模型在传输与召回之间取平衡。给 agent 设计分片检索时，别让分片只回自己看着够用的条数——要按全局 k 与分片数共同决定。
2. **临时改写必须成对复原。** 下发时 offset 归零、hits 改成 q，收完写回原值；全局相位也走"扩张—重排—复原"。给 agent 设计可改写请求时，把改写与复原做成成对操作，避免后续步骤读到污染状态。
3. **元信息与命中分开合并。** `Result.mergeWith` 只求和计数与覆盖度，命中按序去重另走一条路。给 agent 做结果聚合时，把"可加的数值"和"需要去重的条目"分两路处理，别塞进一个 reduce。
4. **失败要区分整体与局部。** 个别节点失败时标 partial error 而不是让整条查询失败，覆盖度如实反映查询范围。给 agent 设计容错聚合时，让部分成功以正常结果加标记的形式返回，把"是否可信"交给调用方判断。
5. **算法名要回源码核对。** 选题里的"归并堆"在源码里其实是双指针按序合并——写文档和画图前一定回源码确认机制形态，别让一个顺口的名字带偏实现叙述。
