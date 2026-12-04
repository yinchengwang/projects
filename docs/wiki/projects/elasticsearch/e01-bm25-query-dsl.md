---
project: elasticsearch
feature: bm25-query-dsl
title: BM25 打分与查询改写
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/elasticsearch/index/similarity/SimilarityService.java
    symbols: [SimilarityService, DEFAULT_SIMILARITY, getDefaultSimilarity]
  - path: server/src/main/java/org/elasticsearch/index/similarity/SimilarityProviders.java
    symbols: [SimilarityProviders, createBM25Similarity, DISCOUNT_OVERLAPS]
  - path: server/src/main/java/org/elasticsearch/lucene/similarity/LegacyBM25Similarity.java
    symbols: [LegacyBM25Similarity, scorer, getK1, computeNorm]
  - path: server/src/main/java/org/elasticsearch/index/query/AbstractQueryBuilder.java
    symbols: [AbstractQueryBuilder, doToQuery, doRewrite, rewrite]
  - path: server/src/main/java/org/elasticsearch/index/query/QueryRewriteContext.java
    symbols: [QueryRewriteContext, getIndexAnalyzers]
  - path: server/src/main/java/org/elasticsearch/search/query/QueryPhase.java
    symbols: [QueryPhase, execute, canEarlyTerminate]
---
## 一句话职责

`SimilarityService` 定默认相似度并用 `LegacyBM25Similarity` 把 BM25 的分子乘上 k1+1，`AbstractQueryBuilder` 把 JSON 查询多轮改写成 Lucene Query，`QueryPhase` 在分片上收集命中并决定能否提前终止。

## 机制是什么

打分这一侧的默认值是硬编码的：`SimilarityService.DEFAULT_SIMILARITY = "BM25"`。`DEFAULTS` 与 `BUILT_IN` 两张表登记了可用相似度（BM25、boolean、DFR、IB、LMDirichlet、LMJelinekMercer 等），`getSimilarity(name)` 从表里取，取不到返回 null。真正重要的是 `similarity(fieldTypeLookup)` 的两个分支：有字段查找函数就返回 `PerFieldSimilarity`（逐字段分派），没有就 `new NonZeroNormSimilarity(defaultSimilarity)`——**两条分支都套了零范数护栏**。

`LegacyBM25Similarity` 的名字与注释把它的存在理由讲完了：「Similarity that behaves like `BM25Similarity` while also applying the k1+1 factor to the numerator of the scoring formula」。做法只有一行：

```java
public SimScorer scorer(float boost, CollectionStatistics collectionStats, TermStatistics... termStats) {
    return bm25Similarity.scorer(boost * (1 + bm25Similarity.getK1()), collectionStats, termStats);
}
```

**把 k1+1 折进 boost**，于是上层看到的公式与原版 BM25 数值一致。`computeNorm` 直接转发，不做任何改动。参数默认值在 `SimilarityProviders.createBM25Similarity`：`k1 = 1.2f`、`b = 0.75f`、`discountOverlaps = true`，且只允许 `k1`、`b`、`DISCOUNT_OVERLAPS` 三个键（`assertSettingsIsSubsetOf`）。

`NonZeroNormSimilarity` 是这套代码里最有意思的一段。它的类注释完整叙述了一条**会损坏分片**的故障链：Lucene 用 norm `0` 表示「字段不存在」；任何相似度若对一个至少有一个 token 的字段返回 0，`IndexingChain.PerField#finish` 会抛 `IllegalStateException`；这个异常从 `processDocument` 的 finally 块里逃出，`StoredFieldsConsumer.finishDocument` 就不会跑，于是 stored-fields 的那一帧一直开着、writer 的 doc count 失步；段 flush 时报 `"Wrote N docs, finish called with numDocs=M"`，分片损坏。护栏的做法是把 0 「clamp 到 1」——「the smallest valid norm encoding (equivalent to the shortest possible field length)」，于是文档被接受、flush 正常完成。并且它带限流日志：`WARN_INTERVAL_NANOS` 一分钟，`AtomicLong lastWarnNanos` 初值设成「一整秒前」（注释：「Seeded a full interval in the past so that the first zero norm always warns without a sentinel branch」），`shouldWarn()` 用一次 CAS 决定谁来记这条日志——「Exactly one racing thread wins the CAS and logs; the losers fall through silently」。

查询这一侧。`AbstractQueryBuilder.rewrite` 是最终入口（`final`，子类只能实现 `doRewrite`），流程是：先看 `queryRewriteContext.getQueryRewriteInterceptor()`，非空就先 `interceptAndRewrite`，返回不同对象就包成 `InterceptedQueryBuilderWrapper`；然后 `doRewrite(queryRewriteContext)`；若改写结果不同对象，**把 queryName 与 boost 继承过去**——`if (queryName() != null && rewritten.queryName() == null)` 与 `if (boost() != DEFAULT_BOOST && rewritten.boost() == DEFAULT_BOOST)`。**改写不能悄悄丢掉用户写的 boost 与查询名**，这两个是 explain 与排障的锚点。

改写是**多轮**的，不是一次。`QueryRewriteContext` 提供 `doCoordinatorRewrite`、`doSearchRewrite`、`doIndexMetadataRewrite`、`doInnerHitsRewrite` 四个阶段的钩子，配套 `convertToSearchExecutionContext`、`convertToCoordinatorRewriteContext`、`convertToIndexMetadataContext`、`convertToInnerHitsRewriteContext`、`convertToDataRewriteContext` 五个上下文转换方法。**同一个 QueryBuilder 在不同阶段看到的信息不同**：协调节点阶段拿不到分片上的 mapping，所以只能做与数据无关的化简；到了分片阶段才能看 `getIndexAnalyzers()`、`getMappingLookup()`、`getFieldType()`，做「把这个模糊查询展开成词项查询」这类重活。

`QueryPhase` 的职责在类注释里：「used to run the query and get back from each shard information about the matching documents (document ids and score or sort criteria) so that matches can be reduced on the coordinating node」。它不管 fetch，只产 `QuerySearchResult`。

## 怎么实现的

打分链路。`SimilarityService` 在索引创建时算 `defaultSimilarity`，之后每个查询执行时通过 `similarity(fieldTypeLookup)` 取到一个 `Similarity`。逐字段版本 `PerFieldSimilarity.get(name)` 的动作是：`MappedFieldType fieldType = fieldTypeLookup.apply(name)`，若 `fieldType.getTextSearchInfo().similarity() != null` 就用字段自己的，否则用 `defaultSimilarity`，最后**在字段级别再包一层** `NonZeroNormSimilarity`。注释交代了为什么包在字段级而不是外层：「Wrap at the per-field level so that the outer PerFieldSimilarity class name is preserved in Lucene's explain API (TermQuery uses getClass().getSimpleName())」——**explain 输出里出现的类名是 `PerFieldSimilarity` 而不是 `NonZeroNormSimilarity`**，护栏对用户不可见。

`computeNorm` 的转发也在这一层：`LegacyBM25Similarity.computeNorm(state)` 直接 `return bm25Similarity.computeNorm(state)`。norm 里编的是字段长度（带 `discountOverlaps` 的重叠折减），BM25 的长度归一 `b` 就吃这个值。所以「BM25 的 b 参数」在物理上落在 norm 里、在逻辑上落在 `scorer` 里——**一个公式被拆到两个阶段**：写入期压 `(1-b+b*dl/avgdl)` 所需的信息进 norm，查询期才乘系数。

`QueryPhase.execute` 的第一步是分流：

```java
if (searchContext.queryPhaseRankShardContext() == null) {
    if (searchContext.request().source() != null && searchContext.request().source().rankBuilder() != null) {
        searchContext.size(searchContext.request().source().rankBuilder().rankWindowSize());
        searchContext.from(0);
    }
    executeQuery(searchContext);
} else {
    executeRank(searchContext);
}
```

带 `rankBuilder` 的请求**先把 size 撑到 `rankWindowSize()` 并把 from 置 0**，注释解释「if we have a RankBuilder provided, we want to fetch all rankWindowSize results and rerank the documents as per the RankBuilder's instructions. Pagination will take place later once they're all (re)ranked.」——**重排必须看到完整窗口，分页得等到重排之后**。这是「先取全再截断」在分布式检索里的具体落法。

`canEarlyTerminate(reader, sortAndFormats)` 是提前终止的判据，逻辑极短但要求极严：

```java
for (LeafReaderContext ctx : reader.leaves()) {
    Sort indexSort = ctx.reader().getMetaData().sort();
    if (indexSort == null || Lucene.canEarlyTerminate(sort, indexSort) == false) {
        return false;
    }
}
return true;
```

**必须每个叶子都满足**，只要有一个段没按兼容的顺序索引，就整体不许提前终止。原因是提前终止依赖「段的物理顺序与请求的排序一致」，凑不齐就只能扫完。

超时处理是另一处细节。`getTimeoutCheck` 在 `scrollContext != null` 时**根本不设超时**（`timeoutSet` 的 `scrollContext() == null` 前置条件），所以 scroll 请求不会被查询超时打断。超了怎么办？`finalizeAsTimedOutResult` 不抛异常，而是「Marks the current search as timed out and finalizes the QuerySearchResult with a well-formed empty response」，注释进一步解释「the empty result has to be shaped like the one this query would have produced, otherwise the coordinating node cannot merge it with the results of the shards that did not time out」。于是 `QueryPhaseCollectorManager.emptyQueryPhaseResult(searchContext)` 造一个形状正确的空结果、`topDocs` 与 `sortValueFormats` 都填上，聚合设成 `InternalAggregations.EMPTY`。**部分成功是一条正式路径，不是异常路径**。

改写链路。`QueryRewriteContext` 是一个很重的上下文对象（925 行），它把「改写时能看到的全部东西」收进一个类：`getIndexAnalyzers()`、`getMappingLookup()`、`getIndexSettings()`、`getFieldType()` / `fieldType()`、`isMappedField`、`getAllFields`、`nowInMillis()`、`allowExpensiveQueries`、`getCancellationCheck()`、`registerAsyncAction` / `hasAsyncActions` / `executeAsyncActions`。最后三个说明**改写可以是异步的**——某些改写需要等远程信息（比如跨集群字段解析），于是改写期允许挂异步动作，主流程在 `executeAsyncActions` 处等。

改写结果不收敛时靠什么兜底？`ContextIndexSearcher.rewrite` 有 `REWRITE_TIMEOUT`，`QueryPhase` 侧靠 `MaxClauseCountQueryVisitor`（在 `search/internal`）限制子句数，`verifyQueryLimit` 负责检查。**收敛性由超时与上限双重保证**，不假设改写一定终止。

## 关键取舍

**源码事实：** `SimilarityService.DEFAULT_SIMILARITY = "BM25"`，`getDefaultSimilarity()` 直接返回 `defaultSimilarity`；`similarity(fieldTypeLookup)` 的两条分支最终都套 `NonZeroNormSimilarity`。`LegacyBM25Similarity.scorer` 是 `bm25Similarity.scorer(boost * (1 + bm25Similarity.getK1()), collectionStats, termStats)`，类注释写「behaves like BM25Similarity while also applying the k1+1 factor to the numerator」。`SimilarityProviders.createBM25Similarity` 的默认值是 `1.2f` / `0.75f` / `true`。`NonZeroNormSimilarity` 类注释完整叙述了「norm 为 0 → IllegalStateException → stored-fields 帧不关 → `"Wrote N docs, finish called with numDocs=M"` → 分片损坏」这条链，并把 0 clamp 到 1。`AbstractQueryBuilder.rewrite` 是 final，改写后补回 `queryName()` 与 `boost()`。`QueryPhase.execute` 在带 `rankBuilder` 时把 `size` 撑到 `rankWindowSize()` 并 `from(0)`。`canEarlyTerminate` 要求每个叶子都满足。`finalizeAsTimedOutResult` 造空结果而不是抛异常，注释写「the empty result has to be shaped like the one this query would have produced」。

**架构推论：** k1+1 折进 boost 而不是改公式本体，是因为 `BM25Similarity` 是 Lucene 的类、公式在它内部。**想改一个外来实现的行为，优先在调用点乘系数，而不是继承重写**。

**架构推论：** 零范数护栏包在字段级而不是外层，是为了让 explain 的类名保持 `PerFieldSimilarity`。**可观测输出是接口的一部分，护栏不该污染它**。

**架构推论：** 改写分四个阶段，是因为「协调节点看不到分片 mapping」是物理约束。**阶段划分应当由「信息可得性」决定，而不是由代码组织决定**。

**架构推论：** 超时返回形状正确的空结果，让「部分成功」不需要单独协议。**降级路径必须产出与正常路径同构的产物**，否则每一处合并逻辑都要写两个分支。

**而有一处主核明显更强：** 主核 `engine/db/src/modalities/ft/bm25.c` 的 `ft_bm25_score` 把公式写在一处：`idf * (tf * (k1 + 1.0)) / (tf + k1 * (1 - b + b * dl / avgdl))`，且对 `avgdl == 0` 做了显式防护（注释「坑 M4-9」，说明不防会算出 NaN 污染排序）。Elasticsearch 的同一公式被拆到 norm 编码、`scorer` 的 boost 乘法与 Lucene 内部三处，**要读懂它必须同时看三个文件**——主核这里明显更直白。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/similarity/SimilarityService.java` | `SimilarityService` / `DEFAULT_SIMILARITY` / `getDefaultSimilarity` | 默认相似度与逐字段分派 |
| `server/src/main/java/org/elasticsearch/index/similarity/SimilarityProviders.java` | `SimilarityProviders` / `createBM25Similarity` / `DISCOUNT_OVERLAPS` | BM25 参数解析与默认值 |
| `server/src/main/java/org/elasticsearch/lucene/similarity/LegacyBM25Similarity.java` | `LegacyBM25Similarity` / `scorer` / `getK1` / `computeNorm` | k1+1 折进 boost 的包装 |
| `server/src/main/java/org/elasticsearch/index/query/AbstractQueryBuilder.java` | `AbstractQueryBuilder` / `rewrite` / `doRewrite` / `doToQuery` | 改写入口与 boost/queryName 继承 |
| `server/src/main/java/org/elasticsearch/index/query/QueryRewriteContext.java` | `QueryRewriteContext` / `getIndexAnalyzers` | 四阶段改写的上下文 |
| `server/src/main/java/org/elasticsearch/search/query/QueryPhase.java` | `QueryPhase` / `execute` / `canEarlyTerminate` | 分片收集、提前终止与超时降级 |

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)
- [相似度模块文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-similarity.html)
- [Query DSL 参考](https://www.elastic.co/guide/en/elasticsearch/reference/current/query-dsl.html)
- [Lucene BM25Similarity](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/search/similarities/BM25Similarity.html)

## 与主核 / AI 的关系

主核 `engine/db/src/modalities/ft/bm25.c` 的 `ft_bm25_score(cs, df, tf, doc_len)` 是这套机制在另一条技术路线上的同题答案，而且它把公式与坑都写在一处。

**其一，外来实现的行为要在调用点改。** Elasticsearch 用 `boost * (1 + k1)` 拿到 `k1+1` 因子，主核自己实现公式所以不存在这个问题。**agent 用第三方库时要先想「能不能用参数拼出我要的行为」**，改库的成本远高于改调用。

**其二，公式要能被单点读完。** 主核的 BM25 一个函数 30 行讲完，Elasticsearch 拆到 norm / scorer / Lucene 三处。**agent 的关键算法应当在仓库里有一个「全在这儿」的实现**，否则排障时只能说「大概是这样」。

**其三，数值退化要显式防。** 主核注释「坑 M4-9」防 `avgdl == 0` 的 NaN；Elasticsearch 防 norm 为 0 导致的分片损坏。**agent 的评分函数要对空集、零长度、除零各给一条明确处理**，NaN 会静默污染排序。

**其四，降级产物要与正常产物同构。** `finalizeAsTimedOutResult` 的注释就是这个意思。**agent 的工具超时返回也应当是「结构完整、内容为空」**，让上游合并逻辑只有一条路径。

**而有一处主核明显更强：** 主核的 `ft_tfidf_score` 与 `ft_bm25_score` 并排放，切公式只需换函数名；Elasticsearch 换相似度要动 `BUILT_IN` 表、字段 mapping、以及 `NonZeroNormSimilarity` 的包装层。**主核在「可替换性」上更干净**。
