---
project: solr
feature: searcher-refcount-and-warming
title: Searcher 引用计数与自动预热
page_type: feature
schema_version: 1
refs:
  - path: solr/core/src/java/org/apache/solr/core/SolrCore.java
    symbols: [SolrCore, getSearcher, openNewSearcher, registerSearcher, searcherLock]
  - path: solr/core/src/java/org/apache/solr/core/SolrConfig.java
    symbols: [SolrConfig, useColdSearcher, maxWarmingSearchers]
  - path: solr/core/src/java/org/apache/solr/search/SolrIndexSearcher.java
    symbols: [SolrIndexSearcher, warm, getProcessedFilter]
  - path: solr/core/src/java/org/apache/solr/update/CommitTracker.java
    symbols: [CommitTracker, addedDocument, scheduleCommitWithin, didCommit]
  - path: solr/core/src/java/org/apache/solr/update/CommitUpdateCommand.java
    symbols: [CommitUpdateCommand, openSearcher, waitSearcher, softCommit]
---
## 一句话职责

`SolrCore.getSearcher` 用两把锁与一个引用计数把「打开 / 注册 / 淘汰 IndexSearcher」做成一次原子换手，并在后台单线程上对新 searcher 做自动预热，让查询永远拿到一个稳定可用的快照。

## 机制是什么

`SolrCore` 里与 searcher 有关的状态是四个字段。`_searcher` 是当前在用的那个，注释写 "Don't access this directly!!!! use getSearcher() to get it (and it will increment the ref count at the same time)"；`_searchers` 与 `_realtimeSearchers` 是两个 `ArrayDeque<RefCounted<SolrIndexSearcher>>`，分别放已打开的历史快照与实时（RTG）快照；第四个 `searcherLock` 是同步对象，另一把 `openSearcherLock` 是公平的 `ReentrantLock(true)`，注释写 "used to serialize opens/reopens for absolute ordering"。

锁序是硬约定。源码注释写 "Lock ordering: one can acquire the openSearcherLock and then the searcherLock, but not vice-versa" —— 先开锁后短锁，反了就是死锁。

`onDeckSearchers` 是「正在准备中的 searcher 个数」。它有三个用法：新人进来可以先 `searcherLock.wait()` 等别人开完；超过上限 `maxWarmingSearchers` 时降回来再等；等于 2 时打一条性能告警 "PERFORMANCE WARNING: Overlapping onDeckSearchers="。

预热在 `searcherExecutor` 上跑。这是一个 `ExecutorUtil.newMDCAwareSingleLazyThreadExecutor`，注释写 "Single threaded pool, with a time-to-keep of 60 seconds" —— 单线程、空闲 60 秒回收。单线程的含义是：**同时只可能有一个预热在跑**，因此预热顺序与打开顺序一致，不会出现两份缓存内容互相覆盖。

对外还有两个便利入口。`getSearcher()` 无参版本等价于 `getSearcher(false, true, null)`；`withSearcher(IOFunction<SolrIndexSearcher, R>)` 用 `try/finally` 把 `incref` 与 `decref` 包起来，注释里给的例子是 `IndexReader reader = h.getCore().withSearcher(SolrIndexSearcher::getIndexReader);`，同时警告「although a lambda is concise, it may be inappropriate to simply return the IndexReader because it might be closed soon after this method returns」。也就是说这个包装解决的是「不泄漏引用」，不解决「返回值生命周期」。

另外两个查询入口说明了引用计数的使用面：`getRegisteredSearcher()` 直接对 `_searcher` `incref` 并返回（拿的就是当前在用的那个）；`getNewestSearcher(openNew)` 取 `_searchers.getLast()`，即队列里最新打开的（可能尚未注册为 `_searcher`）；`getRealtimeSearcher()` 取实时队列并额外持 `openSearcherLock`。三个入口服务三种语义：服务请求、看最新、看实时。

## 怎么实现的

第一段是入口自旋。`getSearcher(forceNew, returnSearcher, waitSearcher, updateHandlerReopens)` 先 `synchronized (searcherLock)` 进一个 `for(;;)` 循环：若 `_searcher != null && !forceNew` 就 `_searcher.incref()` 直接返回（不只是返回，**引用计数已经加一**）；否则若有人在开 searcher 且自己是冷启动，就 `wait()`。循环里再检查一次，仍不满足才 `onDeckSearchers++`，并在超过 `maxWarmingSearchers` 时回退计数、`wait()`、`continue` 重试。注释解释这个循环存在的理由："it may take some time to open an index.... we may need to make sure that two threads aren't trying to open one at the same time"。

第二段是真正开新快照。离开同步块后拿 `openSearcherLock`，调 `openNewSearcher(updateHandlerReopens, false)`；`returnSearcher` 为真时再 `incref()` 一次（一次给调用方、一次给将来的 `_searcher`）。`openNewSearcher` 里有三条省钱的分支，值得逐条看：它先判 `isClosed()` 抛 `CoreIsClosedException`；`updateHandlerReopens` 为假时还比较 `getDirectoryFactory().normalize(getIndexDir())` 与新目录是否同一个（注释写 "if it's not a normal near-realtime update, check that paths haven't changed."）；然后优先从 `realtimeSearcher` 出发调 `DirectoryReader.openIfChanged(currentReader, writer.get(), true)`（NRT 模式带 writer，否则 `openIfChanged(currentReader)`）。`newReader == null` 表示底层索引没变，此时有两种「直接复用」：realtime 请求就直接 `incref` 返回同一个；非 realtime 时若 `newestSearcher.get().isCachingEnabled() && newestSearcher.get().getSchema() == getLatestSchema()` 也复用（注释特意用身份比较，因为 schema「only ever replaced wholesale」），只打一条 "SolrIndexSearcher has not changed - not re-opening" 的 debug 日志。

随后回 `synchronized (searcherLock)`：若此刻还没有 `_searcher` 且 `solrConfig.useColdSearcher` 为真，就先把新 searcher `registerSearcher` 再预热（冷启动不等预热完，先能服务）；否则把当前 `_searcher` `incref()` 出来当预热基准。

第三段是预热与注册。只有 `newSearcher != currSearcher` 时才提交预热任务到 `searcherExecutor`；预热完成后回 `searcherLock` 里 `registerSearcher(newSearchHolder)`。`registerSearcher` 里先判 `if (_searcher == newSearcherHolder) return;`（幂等），再对旧 `_searcher` `decref()` 并把新指针赋上 —— **换指针与减旧引用在同一同步块内，读侧永远看到完整的一对**。

第四段是预热内容与引用计数回收。`SolrIndexSearcher.warm(old)` 的注释写 "Warm this searcher based on an old one (primarily for auto-cache warming)"，实现是一个 `for` 循环遍历 `cacheList`，逐项 `cacheList[i].warm(this, old.cacheList[i])`；循环里那行注释很关键：「Make sure this is first! filters can help queryResults execute!」——**缓存预热有顺序依赖，filterCache 先热，queryResultCache 才能顺带热起来**。每次预热还会 `SolrQueryRequest.wrapSearcher(...)` 造一个带 `warming=true` 参数的请求并设进 `SolrRequestInfo`，让预热期间的查询走「预热语义」而不是普通请求语义。

`newHolder` 用一个匿名 `RefCounted` 子类，release 时回 `searcherLock` 把 holder 从 `searcherList` 里摘掉；最后一个引用释放时才真正 close。`searcherLock.notifyAll()` 把等在 `getSearcher` 里的线程唤醒。这套设计的可见后果是**旧 searcher 在被所有在飞请求释放前不会关**，与 Lucene 的 reader 语义对齐。

## 关键取舍

**源码事实：** `getSearcher` 的循环里 `onDeckSearchers > maxWarmingSearchers` 分支会先把计数减回去再 `wait()`；`SolrConfig` 里 `maxWarmingSearchers = get("query").get("maxWarmingSearchers").intVal(1)`，`useColdSearcher = get("query").get("useColdSearcher").boolVal(false)`；`registerSearcher` 里有 `if (_searcher == newSearcherHolder) return;`；锁序注释写 "one can acquire the openSearcherLock and then the searcherLock, but not vice-versa"；`CommitTracker.run` 里设 `command.waitSearcher = WAIT_SEARCHER`（常量 `true`），于是自动提交默认等到新 searcher 注册完才返回。

**架构推论：** 预热有上限而不是无限制并行，等价于给「打开成本」加了一道背压——宁可让请求等，也不让一堆半热 searcher 同时吃掉内存与 IO。

**架构推论：** `useColdSearcher` 默认 false 意味着「先预热再上桌」，改 true 则「先上桌再预热」；这条开关把可用性与命中率的取舍交给运维，而不是写死在代码里。

**架构推论：** 引用计数 + 双端队列的组合让「换快照」变成 O(1) 的指针交换，代价是任何忘记 `decref()` 的调用点都会造成 searcher 泄漏，所以注释反复写「must be decremented」，还提供 `withSearcher` 这个 try/finally 包装当默认路径。

**架构推论：** `openNewSearcher` 用「reader 有没有变」来判断要不要新对象（`openIfChanged` 返回 null 就复用），等于把「索引真变了」这个判断交给 Lucene 而不是自己维护版本号；好处是不会因为无意义的提交反复重建 searcher，坏处是「有没有变」的语义完全由 Lucene 决定，schema 变化还得靠 `newestSearcher.get().getSchema() == getLatestSchema()` 这条身份比较补一刀。

**架构推论：** 预热顺序被写死成 `cacheList` 的顺序（filter 在前），因为「filters can help queryResults execute」；这是一条只有靠注释维持的隐式依赖——若将来有人调换了缓存注册顺序，预热会静默变慢而不报错，属于典型的「顺序即契约」风险点。

**架构推论：** `onDeckSearchers > 1` 就打一条 `PERFORMANCE WARNING` 而不是拒绝，说明这套设计把并发打开视为可容忍的异常而非错误；配合 `maxWarmingSearchers` 的上限，形成「允许少量重叠、但绝不允许无限重叠」的渐进式背压——既不因偶发并发而失败，也不会让打开风暴拖垮进程。

**而有一处主核明显更强：** 主核 `engine/db/` 的可见性由 MVCC 快照（`src/txn/mvcc.c`）保证，读事务持一个 xid 就能看到一致视图，不需要「引用计数 + 队列 + 预热线程」这套外部机制；Solr 的 searcher 生命周期完全靠人工 `incref/decref`，**没有「事务边界自动回收」这种结构性保证**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/core/SolrCore.java` | `SolrCore` | 持有 searcher 队列与两把锁的容器 |
| `solr/core/src/java/org/apache/solr/core/SolrCore.java` | `getSearcher` | 自旋等待 + 引用计数 + 触发打开的入口 |
| `solr/core/src/java/org/apache/solr/core/SolrCore.java` | `openNewSearcher` | 真正 new 一个 SolrIndexSearcher 并挂到队列 |
| `solr/core/src/java/org/apache/solr/core/SolrCore.java` | `registerSearcher` | 原子换指针并减旧引用 |
| `solr/core/src/java/org/apache/solr/core/SolrCore.java` | `searcherLock` | 保护 `_searcher` 与两个队列的同步对象 |
| `solr/core/src/java/org/apache/solr/core/SolrConfig.java` | `maxWarmingSearchers` | 同时在备的 searcher 上限，默认 1 |
| `solr/core/src/java/org/apache/solr/core/SolrConfig.java` | `useColdSearcher` | 冷启动是否先注册再预热，默认 false |
| `solr/core/src/java/org/apache/solr/search/SolrIndexSearcher.java` | `warm` | 按 cacheList 顺序把旧缓存内容搬进新快照 |
| `solr/core/src/java/org/apache/solr/update/CommitTracker.java` | `addedDocument` | 文档写入后按 maxDocs/maxTime/maxSize 三档排提交 |
| `solr/core/src/java/org/apache/solr/update/CommitTracker.java` | `scheduleCommitWithin` | 只保留最早的那个待提交，更早的来了就改期 |
| `solr/core/src/java/org/apache/solr/update/CommitUpdateCommand.java` | `openSearcher` | 提交是否顺带开新 searcher，默认 true |
| `solr/core/src/java/org/apache/solr/update/CommitUpdateCommand.java` | `waitSearcher` | 是否等新 searcher 注册完再返回，默认 true |

## 参考

- [Solr 近实时搜索与提交语义](https://solr.apache.org/guide/solr/latest/getting-started/solr-tutorial.html)
- [Solr 缓存与自动预热参考](https://solr.apache.org/guide/solr/latest/configuration-guide/caches.html)
- [Lucene IndexSearcher 文档](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/search/IndexSearcher.html)
- [Apache Solr 源码仓库](https://github.com/apache/solr)

## 与主核 / AI 的关系

对照主核 `engine/db/`：那边「读一致性」由 MVCC 快照与事务号保证，读者持一个 xid 即看到固定视图；这边「读一致性」由一个可替换的 searcher 指针保证。两者都在解决「写与读不互相阻塞」，但代价结构不同：主核靠版本可见性规则，Solr 靠对象生命周期管理。

**其一，热替换要原子。** `registerSearcher` 在同一同步块里既换指针又减旧引用，读侧看到的永远是成对状态。agent 换系统提示、换工具集时也应「换指针 + 释放旧版」一次完成，不要分两步。

**其二，背压要放在入口。** `onDeckSearchers` 超过 `maxWarmingSearchers` 就让新请求等待，而不是继续往下开。agent 的并行工具调用也该有一个「同时进行中的上限」，超了就排队而不是全放出去。

**其三，重活丢给单线程池。** 预热是单线程 `searcherExecutor`，因此顺序确定、内存可控。agent 的索引重建、摘要刷新这类脏活同样适合单线程串行，而不是并发乱跑。

**其四，给调用点一个不会忘记释放的包装。** `withSearcher(IOFunction)` 用 try/finally 包 `incref/decref`，是「正确用法比错误用法更省事」的范例。agent 的资源句柄也应提供类似的 with 形态，而不是只暴露裸的 acquire/release。

**其五，默认值就是策略。** `useColdSearcher` 默认 false（先预热）、`waitSearcher` 默认 true（等注册完），把「可用性 vs 命中率」的选择写进了默认值。agent 的默认参数同样应经过一次显式判断，而不是随手填。

**而有一处主核明显更强：** 主核的 MVCC 让「旧快照何时回收」由事务管理器统一裁决（`src/txn/vacuum.c` 清理死元组），不需要调用方记得减引用；Solr 的 searcher 一旦有人在飞就得一直开着，**没有统一的回收者，只有各自守规矩的调用点**。
