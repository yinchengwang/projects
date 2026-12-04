---
project: elasticsearch
feature: scroll-search-after
title: 游标与 search_after 分页
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/elasticsearch/search/internal/ScrollContext.java
    symbols: [ScrollContext, lastEmittedDoc, totalHits]
  - path: server/src/main/java/org/elasticsearch/search/searchafter/SearchAfterBuilder.java
    symbols: [SearchAfterBuilder, buildFieldDoc, setSortValues, SEARCH_AFTER]
  - path: server/src/main/java/org/elasticsearch/search/internal/ShardSearchContextId.java
    symbols: [ShardSearchContextId]
  - path: server/src/main/java/org/elasticsearch/search/SearchService.java
    symbols: [SearchService, openReaderContext, createContext]
  - path: server/src/main/java/org/elasticsearch/search/fetch/FetchPhase.java
    symbols: [FetchPhase, execute]
---
## 一句话职责

`SearchService` 用 `ShardSearchContextId` 把分片上的 reader 与查询上下文保活起来给 scroll 用，`SearchAfterBuilder` 则完全不保状态、只靠上一页最后一条的排序值做游标。

## 机制是什么

分页有两条路，代价完全不同。

**scroll 是服务端保状态**。`ScrollContext` 的全部字段只有四个：

```java
public TotalHits totalHits = null;
public float maxScore = Float.NaN;
public ScoreDoc lastEmittedDoc;
public TimeValue scroll;
```

类注释也一句话：「Wrapper around information that needs to stay around when scrolling.」这就是 scroll 在分片侧需要记住的全部——加一个「最后发出的那条」`lastEmittedDoc`，下一页从它之后接着取。真正的重量不在这个类里，而在于**它依附的那个 search context 一直没被关闭**：reader 不释放、段的引用不释放、内存不释放。

保活靠 `keepAlive`。`SearchService` 里有三个相关设置：`DEFAULT_KEEPALIVE_SETTING`（`search.default_keep_alive`，默认 5 分钟，注释「we can have 5 minutes here, since we make sure to clean with search requests and when shard/index closes」）、`MAX_KEEPALIVE_SETTING`（`search.max_keep_alive`，默认 24 小时）、`KEEPALIVE_INTERVAL_SETTING`（`search.keep_alive_interval`，默认 1 分钟）。还有 `MAX_OPEN_SCROLL_CONTEXT`（`search.max_open_scroll_context`，默认 500）——**开了几个 scroll 是硬上限**，因为每个都占着一个 reader。

`openReaderContext` 的 javadoc 把这个契约说得很直白：「The newly opened reader context is expected to be explicitly closed by the caller (which may ultimately be an external REST client) but we also impose a `keepAlive` timeout to defend against client crashes, network failures which prevent delivering the context ID to the caller, and caller bugs.」——**显式关闭为前提，超时只为兜底三种事故**。

`ShardSearchContextId` 是这条路的句柄，只有三个字段：`sessionId`、`id`、`searcherId`。`isRetryable()` 就是 `searcherId != null`，`sameSearcherIdsAs(other)` 就是「可重试且 searcherId 相等」——**重试安全性由 searcherId 是否存在判定**，而不是靠调用方自己猜。

**search_after 是无状态**。`SearchAfterBuilder.SEARCH_AFTER` 只是一个 `ParseField("search_after")`，`sortValues` 是 `Object[]`。`setSortValues` 先做类型白名单校验：`String`、`Text`、`Long`、`Integer`、`Short`、`Byte`、`Double`、`Float`、`Boolean`、`BigInteger` 放过，其余抛 `IllegalArgumentException("Can't handle search_after field value of type [...]")`。`buildFieldDoc` 则把值转成 Lucene 的 `FieldDoc`，逐个 sort 字段校验类型与个数。

这两条路的差别一句话说完：**scroll 拿服务端内存换「翻页便宜」，search_after 拿「每页都要重算」换「服务端不占资源」**。scroll 适合导出/全量遍历，search_after 适合深分页的常规读。

## 怎么实现的

scroll 的服务端。`openReaderContext(shardId, keepAlive, task, splitShardCountSummary, listener)` 进来先 `checkKeepAliveLimit(keepAlive.millis())`，再 `indicesService.indexServiceSafe(shardId.getIndex())` 取索引服务、`indexService.getShard(shardId.id())` 取分片，然后 `shard.ensureShardSearchActive(threadPool.executor(Names.SEARCH), ...)` 确保分片可搜。里面依次建 `Engine.SearcherSupplier`、`ReaderContext`、`SearchOperationListener`，最后 `putReaderContext` 登记并把 `ShardSearchContextId` 交给调用方。上下文关闭时会回调 `searchOperationListener.onFreeReaderContext(...)`，所以「开/关」是可观测的成对事件。

`createContext(readerContext, request, task, ResultsType.QUERY, false)` 把 reader 包成 `SearchContext`，`request` 里的 `scroll` 参数决定它是否带 `ScrollContext`。`Arrow`：`QueryPhase.getTimeoutCheck` 里有一句 `searchContext.scrollContext() == null`——**scroll 请求不参与查询超时**，因为它按页慢走，本来就该跨多个请求周期。

PIT（point in time）走同一条 reader context 通道，只是语义不同：PIT 要求「这一份 reader 在指定时间范围内不许变」，scroll 只要求「别提前关」。`PitReaderContext` 的类名与 `putRelocatedReaderContext` 的存在说明 PIT 还支持**搬迁**——上下文可以跟着分片搬到别的节点，靠 `generateRelocationMapping` 在 `activeReaders` 里建映射。这段代码里有一句值得单列：

```java
final Long previous = activeReaders.generateRelocationMapping(contextId, newKey);
if (previous != null) {
    ReaderContext removed = removeReaderContext(new ShardSearchContextId(sessionId, newKey));
    removed.close();
    readerContext = null;
    final ReaderContext existing = activeReaders.get(contextId);
    if (existing != null) { ensureReaderContextMatchesShard(contextId, existing, shard.shardId()); }
    return existing;
}
```

**并发搬迁同一个上下文时，后来者主动关掉自己刚建的那份、复用已有的那份**，而不是让两份同时存在。`ensureReaderContextMatchesShard` 再补一道校验防串分片。

search_after 的客户端侧。`setSortValues` 的白名单校验其实是一条隐含契约：**排序值必须能被序列化成 JSON 标量**，所以复合类型一律不许。`buildFieldDoc(sort, values, collapseField, isUnmappedField)` 做四件事：`sort` 为空或长度为 0 抛 `IllegalArgumentException("Sort must contain at least one field.")`；`sortFields.length != values.length` 抛「search_after has N value(s) but sort has M.」；`collapseField != null` 且排序字段不止一个或不等于 collapse 字段时抛「Cannot use [collapse] in conjunction with [search_after] unless the search is sorted on the same field. Multiple sort fields are not allowed.」；最后逐个四元组 `(sortField, value, format)` 做类型转换，其中 `isUnmappedField.test(sortField.getField())` 决定「一个数字型 missing value 能不能当空值解释」——注释写「Only then can a numeric missing value in a STRING sort stand for "no value": on a mapped keyword field, values such as "Infinity" are real values and must be kept as they are.」**同一个字面量在映射与未映射字段上语义不同**，这条区分不做就会把 `"Infinity"` 当成缺失值。

fetch 阶段。`FetchPhase` 的类注释说明了它的位置：「used to fetch the actual top matching documents to be returned to the client, identified after reducing all the matches returned by the query phase」，并写「Supports both traditional mode (all results in memory) and streaming mode (results sent in chunks)」。它有三个独立的内存断路器标签：`HIT_FIELDS_BREAKER_LABEL`（`_source` 之外的字段）、`SOURCE_BREAKER_LABEL`（「charged separately from HIT_FIELDS_BREAKER_LABEL」）、`INNER_HITS_BREAKER_LABEL`（「bytes transferred onto this context from a nested fetch」）。**一次 fetch 的三种内存来源分开记账**，超限时能说清是哪一种。构造函数最后一行 `this.fetchSubPhases[fetchSubPhases.size()] = new InnerHitsPhase(this)` —— `InnerHitsPhase` 是被追加进去的，**嵌套命中不是特例分支，而是一个普通子阶段**。

## 关键取舍

**源码事实：** `ScrollContext` 只有 `totalHits`、`maxScore`、`lastEmittedDoc`、`scroll` 四个字段，类注释「Wrapper around information that needs to stay around when scrolling.」`SearchService` 的 `DEFAULT_KEEPALIVE_SETTING` 默认 5 分钟、`MAX_KEEPALIVE_SETTING` 默认 24 小时、`MAX_OPEN_SCROLL_CONTEXT` 默认 500。`openReaderContext` 的 javadoc 写「we also impose a keepAlive timeout to defend against client crashes, network failures which prevent delivering the context ID to the caller, and caller bugs」。`ShardSearchContextId.isRetryable()` 是 `searcherId != null`。`SearchAfterBuilder.SEARCH_AFTER` 是 `new ParseField("search_after")`，`setSortValues` 用十项类型白名单并抛 `IllegalArgumentException("Can't handle ... field value of type ...")`。`buildFieldDoc` 有三条前置校验（无排序字段、个数不等、collapse 冲突）。`FetchPhase` 有三个独立 breaker 标签并在构造器末尾追加 `InnerHitsPhase`。

**架构推论：** scroll 把「翻页代价」前移成「打开时的资源占用」，所以必须有硬上限（500）与两级超时（默认 5 分钟 / 最大 24 小时）。**任何保状态的协议都要有「数量上限 + 时间上限」双保险**。

**架构推论：** `lastEmittedDoc` 只需要一个 `ScoreDoc` 就能续页，因为 Lucene 的 `searchAfter(FieldDoc)` 就是按排序值定位。**续页锚点取「上一页最后一条」，而不是偏移量**——偏移量在并发写入下会漂移，锚点不会。

**架构推论：** search_after 的类型白名单本质是「排序值必须可 JSON 序列化」。**对外传输的值，其类型集合应当由序列化格式倒推**，而不是由内部实现决定。

**架构推论：** fetch 三种内存来源分开记账，使「断路器触发时说什么」变得可能。**资源计费要按来源分账**，一个大池子只能告诉你「超了」。

**而有一处主核明显更强：** 主核的游标是 `src/index/btree_cursor.c` 与 `src/storage/gstore_cursor.c`——游标持有的是页号与 slot 位置，且 `src/storage/pager.h` 的 `pin_count` 让「正被游标引用的页不许逐出」。相比之下 scroll 的保活是**整份 reader 都不许动**，粒度粗、代价高。**主核的游标粒度是页，Elasticsearch 的保活粒度是整个索引视图。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/search/internal/ScrollContext.java` | `ScrollContext` / `lastEmittedDoc` / `totalHits` | 分片侧唯一需要记住的 scroll 状态 |
| `server/src/main/java/org/elasticsearch/search/searchafter/SearchAfterBuilder.java` | `SearchAfterBuilder` / `SEARCH_AFTER` | 无状态游标的参数载体 |
| `server/src/main/java/org/elasticsearch/search/searchafter/SearchAfterBuilder.java` | `setSortValues` / `buildFieldDoc` | 类型白名单与 FieldDoc 构造 |
| `server/src/main/java/org/elasticsearch/search/internal/ShardSearchContextId.java` | `ShardSearchContextId` | sessionId + id + searcherId 的上下文句柄 |
| `server/src/main/java/org/elasticsearch/search/SearchService.java` | `SearchService` / `openReaderContext` | 打开并保活 reader context |
| `server/src/main/java/org/elasticsearch/search/SearchService.java` | `createContext` | reader context 到 SearchContext 的装配 |
| `server/src/main/java/org/elasticsearch/search/fetch/FetchPhase.java` | `FetchPhase` / `execute` | 取回命中文档与三类内存分账 |

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)
- [Scroll API 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/paginate-search-results.html)
- [Point in time API](https://www.elastic.co/guide/en/elasticsearch/reference/current/point-in-time-api.html)
- [search_after 与深分页](https://www.elastic.co/guide/en/elasticsearch/reference/current/paginate-search-results.html#search-after)

## 与主核 / AI 的关系

主核 `engine/db/` 的分页靠 `src/index/btree_cursor.c`、`src/storage/gstore_cursor.c` 这类游标对象，配 `src/storage/pager.h` 的 `pin_count` 保页不被逐出。Elasticsearch 的分页是两条：scroll 保整份 reader，search_after 完全不保。

**其一，续页锚点取最后一条而不是偏移量。** `lastEmittedDoc` 一行字段就够，而 `from + size` 在深翻页时会退化成 O(from)。**agent 的日志/消息翻页应统一用「上一批最后一条的键」**，偏移量只在不可变集合上安全。

**其二，保状态必须有双上限。** `MAX_OPEN_SCROLL_CONTEXT` 500 + keepAlive 5 分钟/24 小时。**agent 的会话缓存也要有「最多几个 + 多久过期」两条硬线**，缺一条就会泄漏。

**其三，拒绝无法序列化的类型。** `setSortValues` 的十项白名单来自「排序值要进 JSON」。**agent 的对外参数应当在入口按序列化格式收窄类型**，别等序列化时才炸。

**其四，内存按来源分账。** `FetchPhase` 的三标签让断路器报错能指名道姓。**agent 的上下文预算也该分「历史对话 / 检索结果 / 工具输出」三账**，否则只会看到「超长」。

**而有一处主核明显更强：** 主核游标只 pin 住它正在读的那一页，其余页照常可被逐出；scroll 要求整份 reader 不动。**agent 的长任务应尽量把「我需要的」缩小到可 pin 的最小单元**，而不是把整个数据集锁住。
