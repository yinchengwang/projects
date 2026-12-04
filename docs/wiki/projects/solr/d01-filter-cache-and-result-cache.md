---
project: solr
feature: filter-cache-and-result-cache
title: 过滤器缓存与结果缓存分档
page_type: feature
schema_version: 1
refs:
  - path: solr/core/src/java/org/apache/solr/search/SolrIndexSearcher.java
    symbols: [SolrIndexSearcher, filterCache, queryResultCache, getAndCacheDocSet]
  - path: solr/core/src/java/org/apache/solr/search/SolrCache.java
    symbols: [SolrCache, State, computeIfAbsent, SIZE_PARAM]
  - path: solr/core/src/java/org/apache/solr/search/CaffeineCache.java
    symbols: [CaffeineCache, init, computeIfAbsent, warm]
  - path: solr/core/src/java/org/apache/solr/search/CacheConfig.java
    symbols: [CacheConfig, getConfig, newInstance]
  - path: solr/core/src/java/org/apache/solr/search/QueryResultKey.java
    symbols: [QueryResultKey, hashCode, equals]
  - path: solr/core/src/java/org/apache/solr/search/SolrCacheBase.java
    symbols: [SolrCacheBase]
---
## 一句话职责

Solr 的查询缓存分两档：`filterCache` 存「Query → DocSet」（只要文档 id 集合），`queryResultCache` 存「QueryResultKey → DocList」（带排序的完整结果），两者都由 `SolrIndexSearcher` 持有、随 searcher 换代做预热迁移。

## 机制是什么

`SolrIndexSearcher` 上这两个字段的类型就说明了分工：`private final SolrCache<Query, DocSet> filterCache;` 与 `private final SolrCache<QueryResultKey, DocList> queryResultCache;`。前者键是 Lucene `Query` 本身，值是位图形式的文档集合；后者键是复合键 `QueryResultKey`，值是有序结果切片。

`QueryResultKey` 的字段揭示了「什么算同一个查询」：`query`、`sort`、`sfields`、`filters`、`nc_flags`、`minExactCount`、`distribStatsDisabled`。注释写 "A hash key encapsulating a query, a list of filters, and a sort"。两个实现细节很关键：过滤器的哈希是 `h += filt.hashCode()`，注释说 "simple summation used here so keys with the same filters but in different orders get the same hashCode"；而 `nc_flags` 的注释是 "non-comparable flags... ignored by hashCode and equals"，即某些执行标志不参与键相等。

`SolrCache` 接口规定了缓存的行为面：`get`、`put`、`computeIfAbsent(K, IOFunction)`、`clear`、`setState` / `getState`。`State` 枚举有 `CREATED`、`STATICWARMING`、`AUTOWARMING`、`LIVE` 四值，注释坦承 ":TODO: only state that seems to ever be set is LIVE ?"。`SIZE_PARAM` 的字面量是 `"size"`。

`CaffeineCache` 是默认实现（`extends SolrCacheBase implements SolrCache<K,V>, Accountable, RemovalListener<K,V>`）。类注释讲 Window TinyLFU 的自适应策略，并说 "This policy performed particularly well in search workloads"。它的 `init` 里默认值明确：`size` 缺省 1024，`initialSize` 缺省 1024 且被 `Math.min(..., maxSize)` 夹住，`maxRamMB` 缺省 -1 表示 `Long.MAX_VALUE`（即不按内存限），`async` 缺省 `"true"`。`async` 为真时 `executor = Runnable::run`（注释：「We record futures in the map to decrease bucket-lock contention, but need computation handled in same thread」），也就是说**异步指的是占位而不是换线程执行**。

`CacheConfig` 是配置到实例之间的桥。它的 `getConfig` 三级重载最终落到五参数版本：先复制 XML 属性成 `args`，再把 `solrConfig.getOverlay().getEditableSubProperties(xpath)` 的可编辑覆盖项盖上去（**说明缓存参数能在运行期被 config API 改**）；`class` 缺省 `"solr.CaffeineCache"`，`regenerator` 缺省为空。`newInstance()` 用一次反射造实例再 `cache.init(args, persistence[0], regenerator)`，异常时只 `log.error("Error instantiating cache")` 并返回 null —— 注释反问「we can carry on without a cache... but should we?」，最终选择「继续跑」。

预热靠 `CacheRegenerator` 补。`SolrIndexSearcher.initRegenerators` 会给 filterCache 与 queryResultCache 各装一个默认再生器：前者对每个旧条目调 `newSearcher.cacheDocSet((Query) oldKey, null, false)`；后者把旧 key 拆开、只请求 1 个文档，「let caching round up to the next window size」——**用一次最小查询触发整窗缓存重建**，注释还留着 TODO 「make more configurable later」。

## 怎么实现的

装载点一在 `getAndCacheDocSet(query)`。它先断言「query 已解包」「调用方已确认缓存可用」，然后对 `MatchAllDocsQuery` 直接返回 `getLiveDocSet()` —— 注释写 "bypass the filterCache for MatchAllDocsQuery"，因为全集缓存没有意义。接着分两条路：若当前有查询限制（`queryLimits.isLimitsEnabled()`），就先 `filterCache.get(query)`，未命中则算完再 `put`，注释解释了为什么不 `computeIfAbsent`：「if we time out before it does then we won't even have partial results to provide」；否则才用 `computeIfAbsent(query, q -> getDocSetNC(q, null))`。

装载点二在 `getDocSet(DocsEnumState deState)`。它先 `int largestPossible = deState.termsEnum.docFreq();`，然后 `boolean useCache = filterCache != null && largestPossible >= deState.minSetSizeCached;` —— **只缓存规模超过阈值的结果**，太小的集合现算更划算。

装载点三在 `getDocListC(cmd)`，这是 queryResultCache 的主战场。先算 `maxDocRequested = cmd.getOffset() + cmd.getLen()` 并对 `maxDoc()` 做夹取（含溢出保护 `if (maxDocRequested < 0)`）。若查询带 `ExtendedQuery` 且 `getCache()` 为假，就置 `NO_CHECK_QCACHE | NO_SET_QCACHE | NO_CHECK_FILTERCACHE` 三个标志（一次关掉三处缓存）。然后造 `QueryResultKey(q, cmd.getFilterList(), cmd.getSort(), flags, cmd.getMinExactCount(), cmd.isDistribStatsDisabled())` 并查表；命中后还要校验「要分数就得缓存里有分数」（`(flags & GET_SCORES) == 0 || superset.hasScores()`），再 `superset.subset(offset, len)` 切出请求窗口。未命中时按 `queryResultWindowSize` 把请求窗口**向上取整**到窗口倍数（`((maxDocRequested - 1) / queryResultWindowSize + 1) * queryResultWindowSize`），这样相邻的翻页请求能复用同一份超集。

Caffeine 侧的并发控制值得单说。`computeAsync` 先造一个空 `CompletableFuture` 并 `asyncCache.asMap().putIfAbsent(key, future)`：**返回非空说明别人已经在算**，于是 `result.join()` 等它；若等到的异常是 `QueryCancelledException`（注释写 "The reserved slot that we were waiting for got cancelled, so we will compute directly"），就自己直接算而不回队列等——注释解释了理由："If we go back to waiting for a new cache result then that can lead to thread starvation"。抢占成功者算完后 `future.complete(value)`，失败则 `future.completeExceptionally(e)`（注释说这会把 future 从缓存里移除）。

淘汰与配额在 `buildCache`：`maxIdleTimeSec > 0` 时 `expireAfterAccess`；`maxRamBytes != Long.MAX_VALUE` 时用 `maximumWeight` + 自定义 `weigher`（`RamUsageEstimator.sizeOfObject(k) + sizeOfObject(v)`），否则用 `maximumSize(maxSize)`。`ramBytes` 是一把独立的 `LongAdder`，在 `onRemoval` 里递减、在写入时递增，因此 `ramBytesUsed()` 是「基础 + 初值 + 增量」而不是遍历统计。

## 关键取舍

**源码事实：** `QueryResultKey` 对过滤器哈希用 `h += filt.hashCode()` 且注释说明是为了「不同顺序得同一哈希」；`nc_flags` 注释写 "ignored by hashCode and equals"；`getAndCacheDocSet` 对 `MatchAllDocsQuery` 有显式 bypass；有查询限制时用 `get` + `put` 而非 `computeIfAbsent`，注释给出「超时就拿不到部分结果」的理由；`getDocSet` 的门槛判断是 `largestPossible >= deState.minSetSizeCached`；`getDocListC` 把窗口向上取整到 `queryResultWindowSize`；`CaffeineCache.init` 里 `size` 缺省 1024、`async` 缺省 `"true"`；`computeAsync` 遇到 `QueryCancelledException` 时直接本地计算。

**架构推论：** 过滤器哈希用求和而非序列哈希，等于把「顺序无关」写进哈希函数，代价是哈希碰撞率略升、`equals` 必须再做一次无序比较（`unorderedCompare`）——**用更弱的哈希换更强的去重**。

**架构推论：** 有超时限制时不走 `computeIfAbsent`，是为了避免「等别人算」把自己也等死；这条取舍把「部分结果可用」优先于「缓存填满」。

**架构推论：** 窗口向上取整让翻页的后续请求命中同一份超集，是用一点额外计算换一串命中；但窗口太大又会让单条缓存项过重，所以 `queryResultWindowSize` 默认是 1（即不做放大），要显式调大才生效。

**架构推论：** 缓存实例化失败只记日志并返回 null，调用方一律按「缓存不存在」判空处理（`filterCache != null` 遍布全文）。这种「缓存是可选加速器」的立场让缓存故障不会升级成查询故障，代价是缓存挂掉时性能会无声退化而没人报警。

**架构推论：** 再生器只请求 1 个文档再让窗口放大，是一种「用最便宜的探针重建最贵的缓存」的手法；它依赖「缓存实现会按窗口向上取整」这个隐含契约，两处实现耦合在一起而接口上没有写明。

**架构推论：** `QueryResultKey` 把 `nc_flags` 排除在哈希与相等之外，意味着「执行标志不同但结果相同」的请求可以共用缓存项；这个判断只有在「那些 flag 确实不影响结果」时才安全，是一条靠调用点纪律维持的假设——任何新增 flag 若影响了输出却忘了加进比较，就会产生脏命中。

**架构推论：** `getDocListC` 里对 `ExtendedQuery` 的 `getCache()` 一次置三个 `NO_CHECK_*` 标志位，把「这条查询是否可缓存」的决定权交给查询对象自己；这让 `{!cache=false}` 这类局部参数能一次性关掉整条缓存链，代价是缓存的启用条件散落在「查询对象的标志」与「searcher 的配置」两处，读代码要同时看。

**而有一处主核明显更强：** 主核 `engine/db/` 的 page cache 在 `src/storage/pager_frame.c` 里按帧管理、带脏页与 pin 计数，淘汰由 buffer pool 统一裁决；Solr 的缓存是「每个 searcher 一套、靠 Caffeine 自己淘汰、换代时手工 `warm` 迁移」，**没有跨代统一的容量预算**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/search/SolrIndexSearcher.java` | `SolrIndexSearcher` | 两个缓存的持有者 |
| `solr/core/src/java/org/apache/solr/search/SolrIndexSearcher.java` | `filterCache` | Query 到 DocSet 的位图缓存 |
| `solr/core/src/java/org/apache/solr/search/SolrIndexSearcher.java` | `queryResultCache` | QueryResultKey 到 DocList 的结果缓存 |
| `solr/core/src/java/org/apache/solr/search/SolrIndexSearcher.java` | `getAndCacheDocSet` | 过滤器缓存的装载点，含 MatchAll 旁路 |
| `solr/core/src/java/org/apache/solr/search/SolrCache.java` | `SolrCache` | 缓存的行为契约 |
| `solr/core/src/java/org/apache/solr/search/SolrCache.java` | `State` | 四个生命周期状态，实际只用到 LIVE |
| `solr/core/src/java/org/apache/solr/search/SolrCache.java` | `SIZE_PARAM` | 条目数上限的参数名，字面量 size |
| `solr/core/src/java/org/apache/solr/search/CaffeineCache.java` | `CaffeineCache` | 默认缓存实现，基于 Caffeine |
| `solr/core/src/java/org/apache/solr/search/CaffeineCache.java` | `init` | 解析 size / initialSize / maxRamMB / async |
| `solr/core/src/java/org/apache/solr/search/CaffeineCache.java` | `computeIfAbsent` | 异步占位与并发去重 |
| `solr/core/src/java/org/apache/solr/search/CaffeineCache.java` | `warm` | 换代时把旧缓存条目搬进新实例 |
| `solr/core/src/java/org/apache/solr/search/CacheConfig.java` | `newInstance` | 按配置反射造缓存实例 |
| `solr/core/src/java/org/apache/solr/search/QueryResultKey.java` | `QueryResultKey` | 复合键：query + filters + sort + flags |
| `solr/core/src/java/org/apache/solr/search/QueryResultKey.java` | `hashCode` / `equals` | 缓存的哈希与无序过滤比较 |
| `solr/core/src/java/org/apache/solr/search/SolrCacheBase.java` | `SolrCacheBase` | 自动预热计数的公共基类 |

## 参考

- [Solr 缓存配置参考](https://solr.apache.org/guide/solr/latest/configuration-guide/caches.html)
- [Caffeine 缓存库](https://github.com/ben-manes/caffeine)
- [W-TinyLFU 论文](https://arxiv.org/abs/1512.00727)
- [Apache Solr 源码仓库](https://github.com/apache/solr)

## 与主核 / AI 的关系

对照主核 `engine/db/`：那边缓存的是页（`src/storage/pager_frame.c` 的帧），由 buffer pool 统一管理；这边缓存的是「查询结果」，按 searcher 代际分家。两者都在回答「什么值得留在内存里」，主核按页热度，Solr 按查询重复率。

**其一，键设计决定命中率。** `QueryResultKey` 显式把 sort、filters、minExactCount 放进键，避免了「不同排序共用一份结果」的脏命中。agent 的缓存键同理要包含所有影响输出的参数，而不是只取输入文本。

**其二，顺序无关要写进哈希。** 过滤器哈希用求和，让同集合不同顺序命中同一项。agent 的集合型参数（标签、工具集）在生成缓存键时也该做规范化排序或顺序无关哈希。

**其三，小结果不值得缓存。** `largestPossible >= minSetSizeCached` 的门槛让现算优先。agent 的昂贵中间结果同理，先估规模再决定要不要落缓存。

**其四，超时优先于填缓存。** 有查询限制时走 `get` + `put` 而不是 `computeIfAbsent`，避免排队等死。agent 的并发缓存也该有「等不到就自己算」的降级分支。

**其五，换代要能搬运。** `warm(searcher, old)` 让新 searcher 继承旧缓存的热点。agent 换模型 / 换提示词后，也应把上一代仍然有效的语义缓存迁过去，而不是从零冷启动。

**而有一处主核明显更强：** 主核的 buffer pool 有全局容量预算与脏页回写策略（`src/storage/pager.c` 与 `pager_free.c`），各页竞争同一池子；Solr 的 `filterCache` / `queryResultCache` / `documentCache` / `fieldValueCache` 各自独立配容量，**互相之间没有统一的预算，容易出现「一个缓存挤爆堆」而另一个几乎空转**。
