---
project: opensearch
feature: scroll-and-pit
title: scroll 游标与 PIT 检索上下文
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/opensearch/search/internal/ScrollContext.java
    symbols: [ScrollContext, lastEmittedDoc, totalHits]
  - path: server/src/main/java/org/opensearch/search/Scroll.java
    symbols: [Scroll, keepAlive]
  - path: server/src/main/java/org/opensearch/action/search/SearchScrollQueryThenFetchAsyncAction.java
    symbols: [SearchScrollQueryThenFetchAsyncAction]
  - path: server/src/main/java/org/opensearch/search/query/QueryPhase.java
    symbols: [QueryPhase, canEarlyTerminate, DEFAULT_QUERY_PHASE_SEARCHER]
  - path: server/src/main/java/org/opensearch/action/search/TransportCreatePitAction.java
    symbols: [TransportCreatePitAction, CreateReaderContextRequest, CreateReaderContextResponse]
  - path: server/src/main/java/org/opensearch/action/search/CreatePitController.java
    symbols: [CreatePitController, executeCreatePit]
  - path: server/src/main/java/org/opensearch/action/search/PitSearchContextIdForNode.java
    symbols: [PitSearchContextIdForNode]
  - path: server/src/main/java/org/opensearch/action/search/PitService.java
    symbols: [PitService, deletePitContexts]
---
## 一句话职责

提供「一次查询、多次取页」的两种载体：scroll（在搜索上下文里记住上次读到哪）与 PIT（把 reader 视图固定住，用一组搜索上下文 id 代表它）。

## 机制是什么

**scroll 的全部状态只有四个字段。** `ScrollContext`：`totalHits`、`maxScore`、`lastEmittedDoc`、`scroll`。`Scroll` 本身更小，只有一个 `keepAlive`（注释：「will control how long to keep the scrolling resources open」）。也就是说「翻页」这件事被压缩成「记住上一页最后一个 ScoreDoc」+ 「记住总命中数」+ 「记住还活多久」。

**scroll 的优化靠「排序是索引排序的前缀」。** `QueryPhase.executeInternal` 里对第二轮及以后的 scroll 请求做了判断：如果 `canEarlyTerminate(reader, searchContext.sort())` 为真，就把查询改写成 `BooleanQuery(query MUST, SearchAfterSortedDocQuery FILTER)`，注释：「since the search sort is a prefix of the index sort, we can directly skip to the desired doc」。这是 scroll 深翻页不退化到 O(N) 的关键。

**scroll 的收集器是 `ScrollingTopDocsCollectorContext`。** 它继承 `SimpleTopDocsCollectorContext`，多带 `scrollContext` 与 `numberOfShards` 两个字段，`reduceWith` 里在首轮把 `topDocs.totalHits` 与 `maxScore` 记进 `scrollContext` —— 因为后续轮次的 reduce 需要复用首轮的总数，而不是每轮重算。

**PIT 是「两阶段创建」。** `CreatePitController.executeCreatePit` 的注释直接写了两段：Phase 1 走一次特殊搜索（action 名 `TransportCreatePitAction.CREATE_PIT_ACTION = "create_pit"`），在**每个分片**上建 reader context 并拿回一个搜索上下文 id；Phase 2 `executeUpdatePitId` 把这些 id 与 pitId 绑起来。`CreatePitController.PIT_INIT_KEEP_ALIVE` 默认 30 秒，是 Phase 1 用的临时租期。

**PIT 的 id 是一张「节点 → 上下文」的映射表，不是一个字符串。** `PitSearchContextIdForNode` 只有两个字段：`pitId` 与 `searchContextIdForNode`（后者带节点与 `ShardSearchContextId`）。所以「续租」「删除」「按 PIT 搜索」都是按节点分发：`PitService.deletePitContexts` 里先按 `nodeToContextsMap` 分组，逐节点 `searchTransportService.sendFreePITContexts`。

**PIT 与 scroll 的差别在「谁持有 reader」。** scroll 把 `lastEmittedDoc` 存在搜索上下文里，reader 跟着上下文走；PIT 只固定 reader 视图（`SearchContextIdForNode` 指向某个 reader 上下文），查询本身每次重新下发，因此可以换 sort、换 query、换 size。

**跨集群也要能用。** `executeCreatePit` 里显式 `searchRequest.setCcsMinimizeRoundtrips(false)`，注释：「This is needed for cross cluster functionality to work with PITs and current ccsMinimizeRoundTrips is not supported for point in time」。

## 怎么实现的

`QueryPhase.canEarlyTerminate(IndexReader reader, Sort sort)` 的判据是对**每个 leaf** 检查：`ctx.reader().getMetaData().sort()` 非空且 `Lucene.canEarlyTerminate(sort, indexSort)` 为真。任一 leaf 不满足就整体返回 false —— 因为「部分段能跳」比「全都不能跳」更危险（会漏结果）。

`QueryPhase.executeInternal` 里还有一段对 scroll 首轮的特别处理：`scrollContext.totalHits == null` 时不加任何优化，注释坦白「there is not much that we can optimize here since we want to collect all documents in order to get the total number of hits」。首轮必须全扫，这正是 scroll 首轮慢的根源。

`ScrollingTopDocsCollectorContext.reduceWith` 里 `scrollContext.totalHits == null` 时（首轮）把 `topDocsAndMaxScore.topDocs.totalHits` 与 `maxScore` 记进 `scrollContext`，注释就一句「first round」；之后各轮读到非空即跳过这段，直接复用首轮的总数。这让「总命中数」成为一次性的成本。

`CreatePitController.executeCreatePit(request, task, createPitListener, updatePitIdListener)` 的签名暴露了两阶段：`StepListener<SearchResponse> createPitListener` 是 Phase 1 的结果，`ActionListener<CreatePitResponse> updatePitIdListener` 是 Phase 2 的。Phase 1 内部用 `transportSearchAction.executeRequest(task, searchRequest, CREATE_PIT_ACTION, true, new SinglePhaseSearchAction() {...})`——一个只有单阶段的搜索，`executeOnShardTarget` 里对每个目标分片 `searchTransportService.createPitContext(connection, new CreateReaderContextRequest(target.getShardId(), PIT_INIT_KEEP_ALIVE.get(...)), ...)`。

`TransportCreatePitAction` 只做转发与解析：`doExecute` 把活交给 `createPitController.executeCreatePit`，`resolveIndices` 交给 `createPitController.resolveIndices`；内嵌的 `CreateReaderContextRequest` 只带 `ShardId` + `keepAlive` 两个字段，`CreateReaderContextResponse` 只带一个 `contextId`。**请求与响应都被压到最小**，因为这是每个分片一次的高频调用。

`ScrollContext` 还有一个容易被忽略的字段：`sequentialReaderCache`（`Map<Object, StoredFieldsReader>`）。注释解释了并发语义：「Scroll requests are serialized (client waits for response before sending next request), so while different threads may use this cache, they won't access it concurrently」，但底层 `StoredFieldsReader` 有可变状态（`BlockState`），所以只保证「顺序单线程访问」。`close()` 里逐个关闭这些 reader。

`SearchScrollQueryThenFetchAsyncAction` 是 scroll 的执行壳：按 query-then-fetch 两段异步跑，第一段拿 `ScrollQuerySearchResult`，第二段按 id 取 `_source`。与普通搜索的差别在于「把 `ScrollContext` 里的 `lastEmittedDoc` 传进 `ScrollingTopDocsCollectorContext`」。

`PitService.deletePitContexts` 的错误处理值得抄：节点找不到就打 error 日志并对每个上下文返回 `new DeletePitInfo(false, pitId)`，而不是整体失败。注释没写理由，但从返回结构（每个 PIT id 一条 `DeletePitInfo`）能看出设计意图：**批量删除要能逐条报告结果**。

## 关键取舍

**源码事实：** `ScrollContext` 只有 `totalHits` / `maxScore` / `lastEmittedDoc` / `scroll` 四个字段；`QueryPhase` 的 `canEarlyTerminate` + `SearchAfterSortedDocQuery` 改写与注释「since the search sort is a prefix of the index sort」；`ScrollingTopDocsCollectorContext` 与 `numberOfShards`；`CreatePitController.PIT_INIT_KEEP_ALIVE` 默认 30 秒；`TransportCreatePitAction.CREATE_PIT_ACTION = "create_pit"`；`setCcsMinimizeRoundtrips(false)` 的注释；`ScrollContext` 的 `sequentialReaderCache` 并发注释；`PitSearchContextIdForNode` 的两个字段。

**架构推论：** scroll 与 PIT 解决的是两个不同问题：scroll 解决「深翻页」，PIT 解决「一致性快照 + 可重复查询」。前者把状态压在上下文里（简单但只能顺序翻），后者把 reader 固定住（灵活但要按节点管一堆上下文 id）。OpenSearch 同时保留两者，是因为「导出全量」与「多次不同查询看同一份数据」都是真实需求。

**架构推论：** 首轮 scroll 必须全扫拿 total hits，这是 `total_hits` 语义的直接代价。若业务不需要精确总数，用 `track_total_hits` 降级或直接换 PIT + `search_after`，成本会低一个量级。

**架构推论：** PIT 的 id 被设计成「一组节点上下文」而不是「一个服务端快照」，意味着服务端不必维护全局映射，但也意味着**PIT 的存活依赖每个持有节点的内存**：任一节点重启，那部分上下文就没了，PIT 会部分失效。这是分布式实现的必然代价。

**而有一处主核明显更强：** 主核 `engine/db/` 的游标是**事务快照 + 页级位置**：一个游标可以跨语句、跨页稳定，且由 MVCC 保证「同一快照内重复读结果一致」，位置信息与事务 id 绑定，节点重启后从 WAL/catalog 恢复即可继续。OpenSearch 的 scroll/PIT 是**内存上下文**：keep_alive 到期即回收，节点重启即丢失，PIT 还要靠 id 里的节点列表逐个续租。主核的游标语义更强（快照隔离），OpenSearch 的游标更脆（有 TTL、怕重启）。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `search/internal/ScrollContext.java` | `ScrollContext` | 四个字段承载全部翻页状态 |
| `search/Scroll.java` | `keepAlive` | 资源存活时长 |
| `search/query/QueryPhase.java` | `canEarlyTerminate` | 深翻页的跳过优化判据 |
| `search/query/TopDocsCollectorContext.java` | `ScrollingTopDocsCollectorContext` | 首轮记 totalHits、后续复用 |
| `action/search/CreatePitController.java` | `executeCreatePit` | PIT 两阶段创建 |
| `action/search/TransportCreatePitAction.java` | `CreateReaderContextRequest` | 每分片一次的极简请求 |
| `action/search/PitSearchContextIdForNode.java` | `PitSearchContextIdForNode` | pitId + 节点上下文 id |
| `action/search/PitService.java` | `deletePitContexts` | 按节点分发释放 |
| `action/search/SearchScrollQueryThenFetchAsyncAction.java` | `SearchScrollQueryThenFetchAsyncAction` | scroll 的 query-then-fetch 执行壳 |

## 参考

- [OpenSearch 官方文档：Scroll](https://docs.opensearch.org/latest/api-reference/search-apis/scroll/)
- [OpenSearch 官方文档：Point in time](https://docs.opensearch.org/latest/api-reference/point-in-time-api/)
- [OpenSearch 官方文档：Paginate results](https://docs.opensearch.org/latest/search-plugins/searching-data/paginate/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)

## 与主核 / AI 的关系

对照主核 `engine/db/`：主核的游标建立在 MVCC 快照之上，`db_stmt.c` 持有语句状态，可见性由事务 id 决定，重复读语义由存储层保证；OpenSearch 的 scroll/PIT 建立在「内存里的搜索上下文」之上，可见性由「哪次 refresh 的 reader」决定，语义靠 keep_alive 续租维持。主核的游标是「数据结构的产物」，OpenSearch 的游标是「服务端资源」。

对 agent 工程的启示：其一，**把翻页状态压到最小**（四个字段就够，agent 恢复现场时只需要这几个值，不必重放整个请求）；其二，**深翻页必须能跳过**（`canEarlyTerminate` + `SearchAfterSortedDocQuery` 把 O(N) 变成 O(log N)，任何分页接口都该问「我能不能跳」）；其三，**首轮的代价要显式承认**（scroll 首轮全扫拿 total hits，代码里那句「we want to collect all documents」就是承认，agent 估算超时时必须算进去）；其四，**分布式资源要有 TTL 与逐条回收**（PIT 的 keep_alive 与 `deletePitContexts` 逐条 `DeletePitInfo`，否则 agent 无法判断「哪几个上下文泄漏了」）；其五，**两阶段创建要留中间态**（PIT 先拿临时 30 秒租期再绑 id，中间失败不会留下永久泄漏）。
