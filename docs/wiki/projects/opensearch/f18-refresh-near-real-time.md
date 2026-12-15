---
project: opensearch
feature: refresh-near-real-time
title: Refresh 与近实时搜索：把内存 buffer 换成可搜索 segment 的那一下
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [refresh, maybeRefresh, refreshNeeded, lastRefreshedCheckpointListener, ExternalReaderManager, SearcherScope]
  - path: server/src/main/java/org/opensearch/index/shard/IndexShard.java
    symbols: [scheduledRefresh, refresh, RefreshListeners, isSearchIdle, isSearchIdleSupported]
  - path: server/src/main/java/org/opensearch/index/IndexSettings.java
    symbols: [INDEX_REFRESH_INTERVAL_SETTING, DEFAULT_REFRESH_INTERVAL, MINIMUM_REFRESH_INTERVAL, getRefreshInterval, isExplicitRefresh]
  - path: server/src/main/java/org/opensearch/index/IndexService.java
    symbols: [AsyncRefreshTask, maybeRefreshEngine, getRefreshInterval]
  - path: server/src/main/java/org/opensearch/index/engine/Engine.java
    symbols: [SearcherScope, acquireSearcherSupplier, acquireSearcher, SearcherSupplier]
  - path: server/src/main/java/org/opensearch/index/engine/NRTReplicationEngine.java
    symbols: [NRTReplicationEngine, updateSegments, commitSegmentInfos]
  - path: server/src/main/java/org/opensearch/index/engine/NRTReplicationReaderManager.java
    symbols: [NRTReplicationReaderManager, updateSegments, currentInfos]
---

# Refresh 与近实时搜索：把内存 buffer 换成可搜索 segment 的那一下

## 先讲个场景

一条文档写进分片后，translog 立刻有了它的记录，但此时 `search` 却搜不到它——这不是 bug，而是 OpenSearch 有意设计的"近实时"（near real-time，NRT）：写入先进内存 buffer 与 translog，只有 refresh 把内存里的文档刷成一个 Lucene segment、并换上新的 reader 之后，这条文档才对搜索可见。默认每秒一次 refresh，所以用户说"写完立刻搜"通常要等最多一秒。这个"写成功但还没可见"的窗口，正是 refresh 机制存在的原因：它用短暂的时间差换取更高的写入吞吐——不必每写一条就生成一个 segment。

理解这页要抓住三个动作：`refresh` 把内存 buffer 变成可搜索 segment（不写盘，只换 reader）；`maybeRefresh` 只在"有新内容"时才换；`flush` 才做 Lucene commit 并把 translog 交出去。三者常被混为一谈，但在代码里分层清晰：`InternalEngine.refresh` 走 `ReferenceManager` 换 reader，`flush` 走 `commitIndexWriter` 写提交点。这一页沿着"定时触发 → 判定要不要刷 → 换 reader → 搜索侧看到新 segment"的主线，把近实时搜索的每一环拆开讲；最后再交代段复制（segment replication）路径下副本如何靠 `updateSegments` 而不是自己 refresh 来拿到新 segment。

<figure class="wiki-viz" data-viz="os-refresh-nrt-timeline" data-kind="timeline-gantt" data-title="refresh 周期与搜索可见性的时间轴"></figure>

## 一句话职责

把内存里的写入定期变成可搜索 segment 并换上新的 reader，让写入在约一秒后可见，同时不必每次写都落盘成提交点。

## 机制是什么

`IndexSettings.INDEX_REFRESH_INTERVAL_SETTING` 定义 `index.refresh_interval`，默认 `DEFAULT_REFRESH_INTERVAL = 1s`，最小值 `MINIMUM_REFRESH_INTERVAL = -1ms`（负值表示禁用定期 refresh）。`IndexService` 为每个索引持有一个 `AsyncRefreshTask`，它的周期正来自 `getRefreshInterval()`；任务在 `REFRESH` 线程池里跑 `runInternal()`，调用 `indexService.maybeRefreshEngine(false)`。`maybeRefreshEngine` 只有在 `refreshInterval.millis() > 0 || force` 时才遍历所有 shard 调 `shard.scheduledRefresh()`——所以把 interval 设为 -1 就彻底关掉了定时刷新，写入只能靠显式 refresh 或 search idle 唤醒。

`IndexShard.scheduledRefresh` 是分片级的判定层。它先问两件事：`refreshListeners.refreshNeeded()`（有没有 WAIT_UNTIL 写请求挂在这里等）与 `getIndexer().refreshNeeded()`（引擎有没有新内容）。两者都为假就直接返回。若有 listener 需要 refresh，必须强制刷；否则还会看 search idle：若索引支持且处于 search idle、未显式设置 refresh interval、分片仍 active，就跳过这次 refresh，仅 `maybePruneDeletes()` 并标记 refresh pending——下次有搜索进来会注册 listener，触发下一轮 refresh。这一层把"要不要刷"与"谁来触发"分开：定时器只是节拍，实际判定在分片。

真正动手的是 `InternalEngine.refresh(source, scope, block)`。它先 `flushActiveTranslogBatches()`（远端段复制批的延迟 translog 在此排空），记录 `localCheckpointBeforeRefresh`，然后在 `store.tryIncRef()` 保护下拿对应 scope 的 `ReferenceManager`：阻塞式 `maybeRefreshBlocking()`（block=true 或 context-aware）或非阻塞 `maybeRefresh()`。刷成功后 `lastRefreshedCheckpointListener.updateRefreshedCheckpoint(localCheckpointBeforeRefresh)` 把"可见性进度"记下来。源码里那句注释很关键："it is intentional that we never refresh both internal / external together"——两个 reader 管理器分工：internal 给引擎内部读（如 realtime get、版本表恢复），external 给搜索。

换 reader 的核心是 `ExternalReaderManager.refreshIfNeeded`：它对 `internalReaderManager` 做一次 blocking refresh，然后 `acquire()` 拿到新 reader；若 reader 真的换了（`newReader != referenceToRefresh`，用引用相等判断），就通知 `refreshListener`（即 `RefreshListeners.afterRefresh`）唤醒等待者，并把新 reader "偷"过来作为 external 的当前引用；若两个管理器共享同一个 reader 实例，就释放新引用、返回 null 表示无需换。整个过程用引用计数保证 reader 在搜索期间不会被回收。

段复制路径下，副本的可见性不走自己的 refresh：`NRTReplicationEngine.updateSegments(SegmentInfos)` 由主分片推送新段过来，内部 `readerManager.updateSegments(infos)` 换 reader；若 `incomingGeneration != lastReceivedPrimaryGen`，还会 `flush(false, true)`、`setLocalCheckpointOfSafeCommit(maxSeqNo)`、`rollTranslogGeneration()`，最后 `localCheckpointTracker.fastForwardProcessedSeqNo(maxSeqNo)`。也就是说，NRT 副本的"新文档可见"发生在收到主分片 segment 的那一刻，而不是本地定时器——这是理解 refresh 在两种复制模式下差异的关键。

<figure class="wiki-viz" data-viz="os-refresh-visibility-diff" data-kind="state-diff" data-title="refresh 前后搜索结果的差别"></figure>

## 数据结构长什么样

### 三个"刷新"概念的分工

| 动作 | 入口 | 做了什么 | 不做什么 |
|---|---|---|---|
| `refresh` | `InternalEngine.refresh` | 生成新 segment、换 reader、可见性推进 | 不写 commit 点、不 fsync translog |
| `maybeRefresh` | `InternalEngine.maybeRefresh` | 仅当有新内容时换 reader | 不强制 |
| `flush` | `InternalEngine.flush` | Lucene commit + translog 代际推进 | 不改变"是否已经可搜索" |

三者的边界常被误解：refresh 之后文档可搜但还没落提交点（崩溃后靠 translog 恢复）；flush 之后有了提交点，translog 可以被 trim，但如果期间发生过 refresh，文档早就可搜了。

### index.refresh_interval 的设置形态

`INDEX_REFRESH_INTERVAL_SETTING = Setting.timeSetting("index.refresh_interval", DEFAULT_REFRESH_INTERVAL(1s), MINIMUM_REFRESH_INTERVAL(-1ms), Property.Dynamic, Property.IndexScope)`。它是动态的：运行时可改成 -1 关掉定时刷新，或调大减少 segment 数量。`isExplicitRefresh()` 判断用户是否显式设置过这个值——search idle 判定依赖它：只有"没显式设过 interval"的索引才允许因 idle 跳过 refresh，因为用户显式设了就表明他想要那个节拍。

### ReferenceManager 的双层 reader

`InternalEngine` 持有 `internalReaderManager`（`OpenSearchReaderManager`）与 `externalReaderManager`（`ExternalReaderManager`）。两者初始共享同一个 reader 实例，external 是"偷"internal 的引用。搜索侧通过 `Engine.acquireSearcherSupplier(wrapper, SearcherScope.EXTERNAL)` 从 external 拿 `SearcherSupplier`——它先 `store.tryIncRef()`，再 `referenceManager.acquire()`，包成一个 `SearcherSupplier`；关闭时 `release` reader 并 `store.decRef()`。获取顺序"先 store 后 manager"有注释：保证拿 reader 时 store 还没被关。

### lastRefreshedCheckpointListener

`InternalEngine` 构造时把 `LastRefreshedCheckpointListener(localCheckpointTracker)` 注册到 internal reader manager。每次 internal refresh 成功后它记录 `localCheckpointBeforeRefresh`——即刷之前已经处理到的连续 checkpoint。这个数值有两个用途：一是 realtime get 判断 `lastRefreshedCheckpoint() < requestingSeqNo` 时才触发 `refreshIfNeeded`（内部 refresh）；二是给外部展示"可见性已推进到哪"。它把"哪些 seqno 已经对搜索可见"与"哪些 seqno 已经写进 translog"分开表达。

### 搜索可见性的判定链

一次搜索能否看到某条写，取决于：(1) 写是否已经 refresh 成 segment（external reader 是否换了）；(2) 搜索持有的 `SearcherSupplier` 是在 refresh 之前还是之后 acquire 的。由于 reader 是引用计数的 point-in-time 快照，搜索一旦 acquire 就固定在当时的 reader 上——即使搜索期间发生 refresh，这次搜索也看不到新 segment。这解释了"写后用同一个 searcher 搜不到、重新搜才有"的现象，也是 NRT 语义的精确边界。

### 可见性进度的两个坐标

`lastRefreshedCheckpointListener` 记的是"已刷进 segment 的连续 checkpoint"，而 `Translog.Location` 记的是"最后一次写的位置"。两者都是进度，但方向不同：前者按 seqno 连续性推进（有空洞就卡住），后者按 generation + 偏移单调推进（每条写都有坐标）。`RefreshListeners.afterRefresh` 用后者判定"这条写是否已经可见"——`location.compareTo(currentRefreshLocation) <= 0` 就唤醒。为什么不用前者？因为前者是保守的连续值，一次写了 seqno 200 但 199 还没到时，checkpoint 停在 198，用它会把已经刷进 segment 的 200 误判为不可见。translog location 恰好能精确表达"这次刷新包含了哪些写"，即使序号有空洞。这组双坐标贯穿 refresh 与 WAIT_UNTIL 写：checkpoint 对外报告全局进度，location 对内判定单次可见。

### 定时器与显式刷新的入口对照

| 触发方式 | 入口 | block | scope |
|---|---|---|---|
| 定时 1s | `AsyncRefreshTask` → `maybeRefreshEngine` → `scheduledRefresh` | false | EXTERNAL |
| `?refresh=true`（IMMEDIATE） | `TransportWriteAction` → `indexShard.refresh` | true | EXTERNAL |
| `WAIT_UNTIL` 写 | `AsyncAfterWriteAction` → `addRefreshListener`，由下次 refresh 唤醒 | 取决于触发者 | EXTERNAL |
| realtime GET | `InternalEngine.refreshIfNeeded` | true | INTERNAL |
| 段复制副本 | 主分片推 `SegmentInfos` → `updateSegments` | 不走本地 refresh | — |

五种入口都汇到"换 reader"这一个结果，但触发者、是否阻塞、scope 各不相同。INTERNAL scope 只给引擎内部读用，不会唤醒 WAIT_UNTIL 等待者——这正是 realtime GET 能实时看到写、却不会替搜索完成可见性推进的原因。

<figure class="wiki-viz" data-viz="os-refresh-trigger-flow" data-kind="flow-chart" data-title="refresh 触发条件的分支"></figure>

## 怎么实现的

### 定时器发条：AsyncRefreshTask 与 maybeRefreshEngine

`IndexService` 在构造时记录 `refreshInterval = getRefreshInterval()`；`rescheduleRefreshTasks()` 在设置变更时重建任务。`AsyncRefreshTask` 继承 `BaseAsyncTask`，周期由 `indexService.getRefreshInterval()` 与 `fixedRefreshIntervalSchedulingEnabled` 决定，线程池是 `REFRESH`，`runInternal()` 调 `maybeRefreshEngine(false)`。这个 false 参数表示"非强制"：`maybeRefreshEngine` 只在 `refreshInterval.millis() > 0` 时才遍历 shard。于是把 interval 设为 -1，任务仍在但每轮空转——这就是"禁用 refresh"的实现：不是注销任务，而是让 `maybeRefreshEngine` 的判据永远为假。设置成 -1 后，`onRefreshIntervalChange` 会在 REFRESH 线程池再强制跑一次 `maybeRefreshEngine(true)`，源码注释写明"无论从 -1 切走还是切到 -1，都要让文档立刻可见，并清空所有挂起的等待请求"。

### 分片级判定：scheduledRefresh 的四道门

`IndexShard.scheduledRefresh` 的判定分四层。第一层 `verifyNotClosed()` 挡掉已关分片。第二层 `listenerNeedsRefresh = refreshListeners.refreshNeeded()` 与 `getIndexer().refreshNeeded()` 都假则返回——没有等待者、引擎也没新内容，刷新没有意义。第三层是 search idle 的短路：若 `listenerNeedsRefresh == false`、`isSearchIdleSupported()` 且 `isSearchIdle()`、`isExplicitRefresh() == false`、`active.get()` 为真，就跳过 refresh，只 `maybePruneDeletes()` 并 `setRefreshPending(engine)`；注释写明"下次 searcher 访问会注册 refreshListener，促使下一轮 schedule 去刷"。第四层才真正调 `getIndexer().maybeRefresh("schedule")`。这几道门的顺序很重要：有 listener 等的时候绝不能因 idle 跳过——那是 WAIT_UNTIL 写请求的可见性承诺。

### search idle 的支持条件

`isSearchIdleSupported()` 不只是"允许优化"的开关，它把几类必须持续刷新的场景排除在外：remote translog 开启、分片被分配到 remote node、context-aware 开启、pull-based ingestion（用 ingestion source）都不支持 idle 跳过；段复制索引只有在没有副本时才支持——因为主分片要 refresh 才能把新 segment 推给副本，跳过就等于让副本永远看不到新数据。这些条件在代码里逐条列出，背后是同一个原则：只要别的机制依赖 refresh 节拍推进，就不能让 idle 短路它。

### 引擎级刷新：InternalEngine.refresh 的主流程

`refresh(source, scope, block)` 进 try 后第一件事是 `flushActiveTranslogBatches()`——远端段复制批量写会延迟 translog 追加，refresh 前必须排空，否则 checkpoint 算不准。接着 `localCheckpointBeforeRefresh = localCheckpointTracker.getProcessedCheckpoint()` 记录刷前进度。`store.tryIncRef()` 成功才进核心：拿 `getReferenceManager(scope)`，block 或 context-aware 用 `maybeRefreshBlocking()`，否则用非阻塞 `maybeRefresh()`。刷成功后若 `refreshed` 为真，调 `lastRefreshedCheckpointListener.updateRefreshedCheckpoint(localCheckpointBeforeRefresh)`。最后还有两个收尾：`maybePruneDeletes()`（顺便清理积累的删除，注释说 delete burst 之后可能长期没删除请求，靠这里兜底）与 `mergeScheduler.refreshConfig()`。

### 阻塞与非阻塞两条路

`maybeRefresh()` 允许在另一个线程正在刷时直接返回 false——调用者（如 GET 前的可见性检查）可以接受"这次没刷成、但读到的旧 reader 仍然一致"。`refresh()` 则用 `maybeRefreshBlocking()` 强制等到这次刷新完成。这两条路对应 `block` 参数：公开 `refresh(String source)` 固定走 `EXTERNAL` scope + block=true；`maybeRefresh(String source)` 走 `EXTERNAL` + block=false。引擎内部读（realtime get）用 `refreshIfNeeded(source, seqNo)` 走 `INTERNAL` scope + block=true——只在请求的 seqno 大于 `lastRefreshedCheckpoint()` 时才刷，避免每次 GET 都刷一次 reader。

### 两个 reader manager 的不对称

`InternalEngine` 构造 internal 与 external 两个 manager 是刻意的：注释明确"we never refresh both internal / external together"。`ExternalReaderManager.refreshIfNeeded` 的实现是：对 internal 做 blocking refresh → acquire 新 reader → 如果 reader 实例真的变了，调 `refreshListener.accept(newReader, isWarmedUp ? referenceToRefresh : null)` 通知等待者 → 把新 reader 作为 external 的当前引用（"steal the reference"）。若两个 manager 共享同一 reader 实例（引用相等），就 `release` 并 return null——没必要换。第一次刷新时 `isWarmedUp=false`，listener 收到 old reader 为 null，表示"这是第一次热起来"。这套不对称结构让 internal 成为真正的刷新执行者，external 只是"偷"结果的搜索视图。

### refresh listener 的唤醒路径

当 external reader 真的换了，`refreshListener.accept` 触发 `RefreshListeners.afterRefresh`（下一页详展开）。`beforeRefresh` 在刷新开始时快照 `currentRefreshLocation = currentRefreshLocationSupplier.get()`——这个 supplier 由 `IndexShard` 安装为 `newEngine.translogManager()::getTranslogLastWriteLocation`，即"最后一次写的位置"。`afterRefresh` 比较每个等待 listener 的 translog location 与本次刷新的 location：`location.compareTo(currentRefreshLocation) <= 0` 的才唤醒。这把"可见性"精确定义为"我这次写已经进了本次刷新的 segment"——不是简单的时间先后，而是 translog 坐标的偏序。

### 从搜索侧看：acquireSearcherSupplier

搜索请求拿 reader 的入口是 `Engine.acquireSearcherSupplier(wrapper, scope)`。它先 `store.tryIncRef()`（拿不到就抛 AlreadyClosedException），再 `referenceManager.acquire()` 得到当前 reader，包成 `SearcherSupplier`；`acquireSearcherInternal` 用这个 reader + similarity + query cache 构造 `Searcher`。关闭时 `referenceManager.release` 再 `store.decRef`。由于 acquire 的是当时那个 reader 的引用计数，一次搜索从头到尾看到的是同一份 segment 集合——refresh 换的是 manager 的"当前指针"，不会影响已经 acquire 的搜索。这正是"近实时"而非"实时"的精确含义：可见性以"下一次 acquire"为界。

### realtime get 的读者路径

`InternalEngine.get(Get, searcherFactory)` 是"写完立刻读"的另一条路。它先按 id 查版本表 `getVersionFromMap`，若发现 seqno 对应的操作还在 translog 里（`versionValue.getLocation() != null`）、尚未 refresh 进 segment，就 `translogManager.readOperation(location)` 读出来返回——不必等 refresh。若版本表显示已处理但 `lastRefreshedCheckpoint() < requestingSeqNo`，就调 `refreshIfNeeded("realtime_get", seqNo)` 做一次 internal refresh 再读 Lucene。这条路径让 GET 能绕过 refresh 延迟看到最新写，但搜索不能——搜索必须走 segment，GET 可以走 translog。这一差异常被误传为"GET 是实时的、搜索是近实时的"，根源就在两条不同的读取路径。

### 段复制路径：updateSegments 取代本地 refresh

段复制开启时，副本用 `NRTReplicationEngine`（继承 `Engine` 而非 `InternalEngine`），它不自己写 Lucene，也不跑本地 refresh 定时器生成 segment。主分片 refresh 后通过复制通道把 `SegmentInfos` 推过来，副本 `updateSegments(infos)`：在 writeLock 下先 `ensureOpen()`，读 `infos.userData` 里的 `MAX_SEQ_NO`，`readerManager.updateSegments(infos)` 换 reader；若 `incomingGeneration != lastReceivedPrimaryGen`，说明主分片做了新 commit，副本就 `flush(false, true)`、`setLocalCheckpointOfSafeCommit(maxSeqNo)`、`rollTranslogGeneration()`；最后 `localCheckpointTracker.fastForwardProcessedSeqNo(maxSeqNo)`。`NRTReplicationReaderManager.updateSegments` 用传入的 SegmentInfos 重建/`replace` reader，`currentInfos` 指向最新。于是副本的"可见性节拍"完全由主分片 refresh 驱动，而不是本地 `index.refresh_interval`。

### refresh 与 flush 的交界

refresh 生成 segment 但不写 commit 点——这个 segment 存在于内存里，崩溃后靠 translog 重放。flush 才把 `SegmentInfos` 提交成 `segments_N` 文件、把 translog 的旧代交给 deletion policy。两者的交界在 `shouldPeriodicallyFlush`：引擎在 refresh 时检查 translog 大小/代际，满足条件才触发 flush。这解释了为什么"refresh 每秒一次但 translog 不会无限增长"——周期性 flush 与 deletion policy 会把老的 translog 代清掉。理解这条交界，才能明白"近实时"与"持久化"是两条独立但协作的进度线：refresh 推进可见性，flush 推进持久性边界。

### refresh 失败的兜底

`InternalEngine.refresh` 的 catch 分两类：`AlreadyClosedException` 走 `failOnTragicEvent(e)` 后重抛；其他异常走 `failEngine("refresh failed source[...]", e)`，若 failEngine 自己失败就把内层异常作为 suppressed 加上，最后抛 `RefreshFailedEngineException`。引擎一旦 tragic，后续 refresh 都会被 `ensureOpen` 挡住。这意味着 refresh 不是"失败就跳过"的无害操作——它是引擎健康的一部分，刷新失败会让分片失效。源码里这个严格性与"写失败只影响单条"形成对比：写失败可以 retry，refresh 失败意味着 reader 状态不可信。

### refresh_interval 为 -1 时的可见性

把 `index.refresh_interval` 设为 -1 后，定时 refresh 停了，但搜索并非永远看不到新文档。`RefreshListeners` 提供兜底：WAIT_UNTIL 写请求会挂 listener，下次 `scheduledRefresh` 因 `listenerNeedsRefresh` 为真而强制刷；显式 `?refresh=true`（IMMEDIATE）直接调 `indexShard.refresh`；realtime GET 走 translog。段复制副本甚至不受这个设置影响——它靠主分片推送 segment。所以 -1 的正确理解是"关掉自动节拍，但保留事件驱动的可见性"，而不是"禁止可见"。这一层补充对理解 search idle 与 listener 的交互很关键。

### refresh 失败与引擎健康

`InternalEngine.refresh` 的 catch 分两类。`AlreadyClosedException` 走 `failOnTragicEvent(e)` 后重抛——它可能是引擎 tragic 的结果而非原因；其他异常走 `failEngine("refresh failed source[" + source + "]", e)`，若 failEngine 自己也失败，就把内层异常 `addSuppressed` 加上，最后抛 `RefreshFailedEngineException(shardId, e)`。断言 `refreshed == false || lastRefreshedCheckpoint() >= localCheckpointBeforeRefresh` 把"刷成功却没推进 checkpoint"判为错误。这说明 refresh 不是"失败就跳过"的无害操作：它是引擎健康的一部分，刷失败意味着 reader 状态不可信，分片必须失效。与"单条写失败可 retry"相比，这是系统级与请求级错误的分界。

### 收尾动作：prune 与合并调度

`refresh` 成功路径末尾还有两件看似无关的事。`maybePruneDeletes()` 清理积累的 tombstone 版本——注释指出删除请求里虽会检查 prune，但"一波删除之后可能长期没有更多删除"，所以借 refresh 这个周期入口兜底。`mergeScheduler.refreshConfig()` 把最新的合并配置推给调度器——合并阈值是动态设置，refresh 周期是让新配置生效的自然时机。两者都不改变可见性，却借用了 refresh 的节拍。这解释了为什么"关掉 refresh_interval"除了可见性还会影响删除版本回收的及时性——`scheduledRefresh` 在 idle 跳过分支里也专门调了 `maybePruneDeletes()` 来补偿。

### context-aware 与阻塞分支

`refresh(source, scope, block)` 里 `block || isContextAwareEnabled` 决定走 `maybeRefreshBlocking()` 还是非阻塞 `maybeRefresh()`。context-aware 索引的父子 `IndexWriter` 需要周期性同步，源码注释明确"when context aware is enabled, we are always doing a blocking refresh"——这类索引不能接受"这次没刷成"的模糊状态。同样 `isSearchIdleSupported()` 也把 context-aware 排除在 idle 跳过之外。两处一致：只要架构依赖 refresh 作为同步点，就必须强制且不能跳过。这是"可选优化"让位于"正确性依赖"的又一个例证。

### store 引用计数与 reader 生命周期

进 refresh 核心前 `store.tryIncRef()`，失败就直接 `refreshed=false` 返回；成功则在 finally 里 `decRef()`。注释说明它只需保证"refresh 期间 store 不被关闭"，所以不拿 readLock——`ReferenceManager` 自己能处理引擎在刷新中被关的情况。搜索侧的 `acquireSearcherSupplier` 用同样的"先 store 后 manager"顺序， reasons 相同：拿 reader 引用时 store 必须还活着。reader 本身是引用计数的：refresh 换的是 manager 的当前指针，旧搜索手里的 reader 由 refcount 保活到它 `release`。整套可见性切换因此不需要全局锁——这正是 NRT 能在高查询量下每秒换 reader 的基础。

### search idle 的唤醒闭环

`IndexShard` 持有 `lastSearcherAccess` 原子长整型，`acquireSearcher` 时 `markSearcherAccessed()` 用 `lazySet` 更新，`isSearchIdle()` 用它和 `indexSettings.getSearchIdleAfter()` 比较。idle 跳过分支调 `setRefreshPending(engine)`，配合 `refreshPendingLocationListener`——下次 searcher 访问注册 listener 后，下一轮 `scheduledRefresh` 因 `listenerNeedsRefresh` 为真强制刷。这条闭环让"低频搜索的索引"既省下空转 refresh，又不会让首条新搜索永远读到旧数据。注意 search idle 与 WAIT_UNTIL listener 的优先级：后者一旦出现，`listenerNeedsRefresh=true` 直接绕过所有 idle 短路——用户显式要求的可见性永远高于省 CPU 的优化。

### 段复制 reader 的版本判定

`NRTReplicationReaderManager.refreshIfNeeded` 的第一道门是 `unwrapStandardReader(referenceToRefresh).getSegmentInfos().version == currentInfos.version`——版本没变就 return null，不做任何 reader 重建。这比 internal manager 的"引用相等"判定更精确：它比较的是 SegmentInfos 的 Lucene version。真要换时，它收集旧 reader 的 `LeafReaderContext` 作为 subs，用 `currentInfos.files(false)` 与 `StandardDirectoryReader.open` 造一个新 reader，再包 `SoftDeletesDirectoryReaderWrapper`，回调 `onNewReader` 通知文件追踪。注释特意说明这里忽略 `Segment_n`——segment 文件要么已在旧提交点落盘、要么还没提交，不归这段逻辑管。这段细节说明"segment replication 的可见性"不是简单赋值指针，而是按 Lucene 版本重建 reader 并维护文件引用。

### refreshNeeded 的三重来源

`InternalEngine.refreshNeeded()` 返回三个 OR 条件中的任一个：`documentIndexWriter.hasNewIndexingOrUpdates()`（buffer 有新写或更新）、`lastRefreshedCheckpoint() < localCheckpointTracker.getProcessedCheckpoint()`（有已处理但还没刷进 segment 的 seqno）、`super.refreshNeeded()`（引擎基类层面的需要）。这三条分别覆盖"新文档写入""已有文档的更新/删除""经 translog 重放或其他路径带来的进度变化"——单看第一条会漏掉"没有新写但 checkpoint 前进了"的情形（例如 peer recovery 后），单看第二条会漏掉"有写入但 checkpoint 还没推进"的情形。`IndexShard.scheduledRefresh` 的第二道门正是靠这个复合判定决定要不要刷：只有三者全假，才说明"确实没有可见性变化可做"。这也解释了为什么 `maybeRefresh` 能快速返回——它把"有没有活可干"压缩成一次布尔判断，不必真的去碰 ReferenceManager。

## 一次操作里数据怎么变

假设索引 refresh_interval=1s，当前 external reader 指向 segment 集合 S0（含 100 个文档）。客户端 PUT 一条 id=k1 的文档，主分片分配 seqno=200，`indexIntoLucene` 把文档写进内存 buffer，`translogManager.add` 追加一条 `Index(seqNo=200)`。此刻：translog 有这条记录，Lucene buffer 有这个文档，但 external reader 仍是 S0——`search` 用 `acquireSearcherSupplier(EXTERNAL)` 拿到 S0 的 reader，搜不到 k1。

1 秒后 `AsyncRefreshTask.runInternal()` → `maybeRefreshEngine(false)` → `IndexShard.scheduledRefresh()`。它看到 `refreshListeners.refreshNeeded()` 为假、`getIndexer().refreshNeeded()` 为真（有新 buffer），且不在 search idle，于是 `getIndexer().maybeRefresh("schedule")` → `InternalEngine.maybeRefresh("schedule")` → `refresh(..., EXTERNAL, false)`。`flushActiveTranslogBatches()` 排空延迟批，记录 `localCheckpointBeforeRefresh`，`externalReaderManager.maybeRefresh()` 内部触发 `ExternalReaderManager.refreshIfNeeded`：对 internal manager 做 blocking refresh——Lucene 把 buffer 写成新 segment S1，internal reader 从 S0 换成 S1；external acquire 到 S1，发现与自己的当前引用不同，调 `refreshListener.accept(S1, S0)` 唤醒等待者，把 S1 "偷"成自己的当前 reader。

现在新的 `search` 调 `acquireSearcherSupplier(EXTERNAL)` 拿到 S1，k1 可见。`lastRefreshedCheckpointListener` 记下刷前的 processed checkpoint（比如 199）——表示"seqno ≤199 已可见"，200 这条虽然在 S1 里，但 checkpoint 记录滞后一位，这是刻意的保守。若此时一个 WAIT_UNTIL 写在 `addRefreshListener(location_of_200)` 上等待，`afterRefresh` 比较 location：如果 200 的 translog location ≤ 本次刷新的 last write location，listener 被唤醒，写请求返回。

再看 flush 的岔路：refresh 之后 translog 仍是当前代，segment S1 还未落成 `segments_N`。若此时节点崩溃，重启后 Lucene 提交点仍是 S0（因为没 flush），translog 重放 seqno 200 把 k1 补回来——可见性与持久性走的是两条路。若期间 `shouldPeriodicallyFlush` 判定 translog 太大触发 flush，`commitIndexWriter` 把 S1 写成新提交点，translog 旧代被 trim——此时 S1 既可见又持久。

最后看 segment replication 副本：同一条写 refresh 后，主分片把 SegmentInfos（含 S1）推给副本，副本 `NRTReplicationEngine.updateSegments(infos)`：`readerManager.updateSegments` 换 reader，若 generation 变了就 `flush` + `rollTranslogGeneration` + `fastForwardProcessedSeqNo(200)`。副本搜索立刻能看到 k1——不是因为本地 1 秒定时器，而是因为主分片的 segment 到了。这解释了为什么段复制模式下"refresh 节拍"实际上由主分片统一控制。

再看一次"refresh 前后 acquire 时机不同"的细节。搜索 A 在 refresh 之前调 `acquireSearcherSupplier(EXTERNAL)` 拿到 S0 的 reader 引用，搜索耗时 2 秒；期间 refresh 把 external 指针换成 S1。A 全程读的是 S0 的倒排表——k1 不在其中，即使 A 在刷新之后才执行到查询 k1 的那一步。搜索 B 在 refresh 之后 acquire，拿到 S1，立刻看到 k1。两次搜索在同一个物理时刻查询结果不同，差别不在数据而在 acquire 时机。这是 point-in-time reader 的必然结果，也不是索引不一致——`ReferenceManager` 用引用计数保证 A 手里的 S0 即使不再是"当前"也不会被回收，直到 A 关闭 searcher 并 `release`。

把这个窗口和 WAIT_UNTIL 写连起来：客户端写 k1 时带 `?refresh=wait_for`，写后动作 `AsyncAfterWriteAction` 注册 `addRefreshListener(location_of_k1)`，响应挂起。下一轮 refresh 把 k1 刷进 S1，`afterRefresh` 比较 location 后唤醒 listener。此时客户端再发搜索， acquire 到的必定是 S1（或更新），一定能看到 k1——"写后立刻搜"之所以成立，不是因为搜索变成了实时，而是因为写请求主动等到了那次 refresh 完成。若客户端不带 refresh 参数，同样时刻的搜索可能落在 S0 上，这就是 NRT 的默认语义。

## 关键取舍

第一组取舍是"每秒 refresh vs 每写 refresh"。频繁 refresh 让写入立即可见但产生大量小 segment（后续合并成本高）；低频 refresh 减少 segment 数量但拉长不可见窗口。默认 1 秒是折中，动态调整 `index.refresh_interval` 让用户按场景选择——日志场景可调到 30s 减少 segment，交互场景可调到 100ms 加快可见。

第二组取舍是"搜索走 segment vs GET 走 translog"。搜索必须走不可变 segment 才能高效使用倒排表与缓存；GET 可以走 translog 换取实时性。两份路径共存让 NRT 系统同时提供"高效搜索"与"写完立刻读"，代价是两套读取逻辑与 translog 的额外读职责。

第三组取舍是"search idle 跳过 vs 严格定时"。跳过 idle 期间的 refresh 省 CPU 与 segment，代价是"写后第一次搜索"可能稍慢（要等 listener 触发的下一轮 refresh）。`isSearchIdleSupported` 列出所有不能跳过的场景——当别的机制依赖 refresh 节拍时，正确性优先于省 CPU。这是"优化必须有边界"的工程范例。

## 边界与常见误解

- **以为 refresh 会 fsync 磁盘**：不会。refresh 只生成内存里的新 segment 并换 reader，不写 commit 点、不 fsync translog。崩溃后未 flush 的 segment 靠 translog 重放恢复。

- **以为 refresh_interval=-1 就永远搜不到新文档**：不是。`RefreshListeners` 的 WAIT_UNTIL 写、`?refresh=true` 显式刷新、realtime GET 的 translog 读取都能让新写可见；-1 只关掉定时节拍。

- **以为一次搜索能看到搜索期间刷新出来的文档**：不能。`acquireSearcherSupplier` 拿的是 point-in-time reader 引用，搜索全程固定在 acquire 时的 segment 集合；refresh 换的是 manager 的当前指针。

- **以为段复制副本也有自己的 refresh 定时器**：不是。副本用 `NRTReplicationEngine.updateSegments` 接收主分片推送的 SegmentInfos 换 reader，可见性由主分片 refresh 驱动，本地 refresh_interval 对它不直接生效。

- **以为 internal 和 external reader 各自独立刷新**：源码注释明确"it is intentional that we never refresh both internal / external together"。external 的 `refreshIfNeeded` 对 internal 做 blocking refresh 后"偷"走新 reader——internal 是执行者，external 是搜索视图。

- **以为 `maybeRefresh` 保证刷成**：不保证。非阻塞版本在别的线程正在刷时返回 false；只有 `refresh`（block=true）才等到刷完。GET 路径用 `refreshIfNeeded` 只在必要时做 internal blocking refresh。

- **以为 checkpoint 能判断单次写是否可见**：不能。`lastRefreshedCheckpointListener` 记的是连续 checkpoint（有空洞会卡住），判定单次写可见性用 `Translog.Location` 的偏序——即使 seqno 不连续，location 也能精确表达"这次刷新包含哪些写"。

- **以为 refresh 前后 acquire 的搜索结果一样**：不一样。搜索 acquire 的是 point-in-time reader 快照，refresh 只换 manager 的当前指针；已 acquire 的搜索读旧快照，refresh 之后 acquire 的才读新快照。同一时刻两个搜索因 acquire 时机不同可见性不同。

## 源码落点

- `server/src/main/java/org/opensearch/index/engine/InternalEngine.java`：`refresh` / `maybeRefresh` / `refreshNeeded` / `ExternalReaderManager.refreshIfNeeded` / `lastRefreshedCheckpointListener` / `refreshIfNeeded`。
- `server/src/main/java/org/opensearch/index/shard/IndexShard.java`：`scheduledRefresh`、`refresh`、`isSearchIdle`、`isSearchIdleSupported`。
- `server/src/main/java/org/opensearch/index/IndexSettings.java`：`INDEX_REFRESH_INTERVAL_SETTING`、`DEFAULT_REFRESH_INTERVAL`、`MINIMUM_REFRESH_INTERVAL`、`isExplicitRefresh`。
- `server/src/main/java/org/opensearch/index/IndexService.java`：`AsyncRefreshTask`、`maybeRefreshEngine`。
- `server/src/main/java/org/opensearch/index/engine/Engine.java`：`SearcherScope`、`acquireSearcherSupplier`、`SearcherSupplier`。
- `server/src/main/java/org/opensearch/index/engine/NRTReplicationEngine.java`：`updateSegments`、`commitSegmentInfos`。
- `server/src/main/java/org/opensearch/index/engine/NRTReplicationReaderManager.java`：`updateSegments`、`currentInfos`。

## 参考

- [OpenSearch 官方文档：近实时搜索](https://opensearch.org/docs/latest/search-plugins/searching-data/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)
- [Apache Lucene 官方文档：IndexWriter 与近实时搜索](https://lucene.apache.org/core/)

## 与主核 / AI 的关系

Refresh 是"写入何时对查询可见"的开关，不参与打分本身，但决定了 AI 检索能否读到刚写的向量。向量段与文本段一样，只有 refresh 生成新 segment 并换 reader 后才进入搜索视图——一次 bulk 写进的向量，在默认 1 秒后才可被 kNN 查询命中。对"写完立刻查"的 RAG 场景，用户要么用 WAIT_UNTIL 写（把响应挂到 refresh listener 上），要么调低 refresh_interval，要么显式 `?refresh=true`；段复制集群里则要等主分片 refresh 并把 segment 推到副本。理解 refresh 与 flush 的分离，才能解释"向量已写但搜不到"这一最常见的落地困惑——它不是向量索引的缺陷，而是近实时架构里可见性与持久性两条独立进度线的必然结果。
