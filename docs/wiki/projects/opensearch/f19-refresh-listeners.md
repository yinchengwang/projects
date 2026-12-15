---
project: opensearch
feature: refresh-listeners
title: RefreshListeners：等可见的请求挂起、唤醒与强制刷新兜底
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/shard/RefreshListeners.java
    symbols: [RefreshListeners, addOrNotify, beforeRefresh, afterRefresh, fireListeners, refreshNeeded, pendingCount, forceRefreshes, refreshListeners, lastRefreshedLocation]
  - path: server/src/main/java/org/opensearch/index/shard/IndexShard.java
    symbols: [addRefreshListener, buildRefreshListeners, refresh, isReadAllowed, isSegmentReplicationAllowed]
  - path: server/src/main/java/org/opensearch/action/support/replication/TransportWriteAction.java
    symbols: [AsyncAfterWriteAction, waitUntilRefresh, addRefreshListener, pendingOps]
  - path: server/src/main/java/org/opensearch/index/IndexSettings.java
    symbols: [MAX_REFRESH_LISTENERS_PER_SHARD, getMaxRefreshListeners]
  - path: server/src/main/java/org/opensearch/common/util/concurrent/ThreadContext.java
    symbols: [StoredContext, stashContext, restore]
  - path: server/src/main/java/org/opensearch/index/translog/Translog.java
    symbols: [Location, compareTo]
---

# RefreshListeners：等可见的请求挂起、唤醒与强制刷新兜底

## 先讲个场景

用户发一条带 `?refresh=wait_for` 的写请求，期望"响应返回时，我这条写已经能被搜到"。但 refresh 是每秒一次的异步节拍，写请求不能干等一秒占着线程，也不能简单 sleep 后碰运气——它需要一个精确的机制：把自己的写入位置登记下来，等下一次 refresh 真的把那个位置之前的写刷进 segment，再被唤醒返回。这个机制就是 `RefreshListeners`：每个分片持有一个等待队列，写请求把 listener 挂进去，refresh 完成后统一唤醒那些"位置已经可见"的 listener。

这页要讲清三件事。第一，listener 挂进去时不是无条件等待：若写入位置已经可见就当场返回，若队列满了就强制刷新一次当场返回，只有"还没可见且有空位"才真正挂起。第二，refresh 完成时不是简单把队列全唤醒：它按 translog location 逐个比较，只唤醒位置已覆盖的，未到位置的保留到下一轮。第三，listener 携带的上下文要在唤醒时复原——写请求所在的线程上下文（鉴权、trace 等）不能丢。这三点合起来，才让"写完立刻读"既正确又不拖垮线程池。

<figure class="wiki-viz" data-viz="os-refresh-listeners-collection" data-kind="collection-state" data-title="等待队列里挂起的 listener 状态"></figure>

## 一句话职责

为 WAIT_UNTIL 写请求登记"等哪个 translog 位置可见"，在 refresh 完成后按位置唤醒，队列满或已可见时走内联返回。

## 机制是什么

`RefreshListeners` 实现 `ReferenceManager.RefreshListener` 与 `Closeable`，被 `IndexShard` 持有（`buildRefreshListeners()` 构造它，注入 `indexSettings::getMaxRefreshListeners`、强制刷新动作 `() -> refresh("too_many_listeners")`、logger、threadContext、externalRefreshMetric）。它同时扮演两个角色：对写入侧提供 `addOrNotify(location, listener)` 登记等待，对 refresh 侧作为 listener 接收 `beforeRefresh()` / `afterRefresh(didRefresh)` 回调。这种"双向接口"让等待与唤醒都由同一个对象协调。

等待队列是 `volatile List<Tuple<Translog.Location, Consumer<Boolean>>> refreshListeners`，默认是 null——源码注释说得很清楚：大多数 refresh 周期根本不需要它，所以按需构建。每个元素是 `(写入位置, 回调)` 的二元组。另一个字段 `lastRefreshedLocation` 记着"最近一次 refresh 已经可见到哪个位置"——它是快路径的关键：若新来 listener 的位置已经 ≤ 这个值，就无需挂队列，当场 `listener.accept(false)` 返回。字段的读写都在 `synchronized(this)` 里或 volatile 读，注释专门解释了为什么不把 `lastRefreshedLocation` 的赋值挪进锁内：那样会让"已经过去的 refresh"也要走同步，而快路径只需要一次 volatile 读。

`addOrNotify` 有三条出口。快路径：`lastRefreshedLocation != null && lastRefreshedLocation.compareTo(location) >= 0` → 位置已可见，`accept(false)`，返回 true（表示"已调用 listener"）。登记路径：在同步块里检查 `closed`（抛 `IllegalStateException("can't wait for refresh on a closed index")`）与容量（`refreshForcers == 0 && maxRefreshes > 0 && (listeners == null || listeners.size() < maxRefreshes)`），满足就把 listener 包一层上下文保持器后 add 进队列，返回 false（表示"挂起了"）。强制路径：没有空位时跳出同步块，`forceRefresh.run()` 强制刷一次，再 `listener.accept(true)` 当场返回——布尔 true 告诉调用方"这次是你的请求逼出了一次 refresh"。

上下文保持器是 `addOrNotify` 里一个容易漏掉的细节。登记时它用 `threadContext.newStoredContext(true)` 捕获当前上下文，包成一个 listener：`try (StoredContext ignore = threadContext.stashContext()) { storedContext.restore(); listener.accept(forced); }`。这样唤醒时即使 refresh 线程带着完全不同的上下文，回调也会先清空再复原成写请求当时的上下文。没有这层，WAIT_UNTIL 写在后台线程唤醒后会丢失鉴权与 trace 信息——这是"异步唤醒"最容易踩的坑。

`beforeRefresh()` 在 refresh 开始时被调用：它把 `currentRefreshLocation = currentRefreshLocationSupplier.get()` 快照下来，同时 `currentRefreshStartTime = System.nanoTime()` 记时间（用于 metrics）。这个 supplier 由 `IndexShard` 安装成 `newEngine.translogManager()::getTranslogLastWriteLocation`——"最后一次写的位置"。注意快照发生在 refresh **之前**：refresh 期间可能又有新写进来，那些写的位置高于快照，本轮不会把它们算作可见——这是刻意的保守，避免把"碰巧混进 segment"的写提前宣告可见。

<figure class="wiki-viz" data-viz="os-refresh-listeners-wakeup" data-kind="sequence-diagram" data-title="refresh 完成唤醒 listener 的时序"></figure>

## 数据结构长什么样

### 一个 listener 元素的结构

队列元素是 `Tuple<Translog.Location, Consumer<Boolean>>`。`v1()` 是写入位置，`v2()` 是回调。回调的布尔参数表示"是否因为队列满而强制刷新"：`false` 是正常等到 refresh，`true` 是被强制刷新路径当场调用。`AsyncAfterWriteAction` 据此设置 `refreshed` 标记并在日志里 warn（`block until refresh ran out of slots and forced a refresh`）——运维能从日志看出等待队列是否曾被打满。

### 三个状态字段

| 字段 | 类型 | 含义 |
|---|---|---|
| `refreshListeners` | `volatile List<Tuple<...>>` | 待唤醒队列，null 表示当前没有等待者 |
| `lastRefreshedLocation` | `volatile Translog.Location` | 最近一次 refresh 已可见的位置，快路径判据 |
| `refreshForcers` | `int`（同步访问） | 强制刷新计数，>0 时新 listener 一律走强制路径 |

`refreshForcers` 由 `forceRefreshes()` 增减：分片重定位等场景要"新来的 listener 立刻强制刷、不排队"，就持有 `Releasable` 期间把它加一。`addOrNotify` 的登记条件里有 `refreshForcers == 0`——计数非零时即使队列有空位也不登记，直接走强制刷新，防止分片迁移期间请求被挂住。

### 唤醒时的两组分流

`afterRefresh` 把候选队列拆成两组：`listenersToFire`（`location.compareTo(currentRefreshLocation) <= 0`，位置已覆盖）与 `preservedListeners`（位置更靠后，留给下一轮）。未到位置的不能唤醒——否则写请求会在自己的写还没可见时返回，破坏 WAIT_UNTIL 的承诺。分流后 preserved 要在同步块里塞回队列：若队列已是 null 且未 closed 就直接赋值，否则 addAll；若已 closed 则连 preserved 一起 fire——关闭时不再有下一轮 refresh，不能让 listener 永远挂着。

### 关闭语义

`close()` 在同步块里取出旧队列、置 null、设 `closed = true`，然后在锁外 `fireListeners(oldListeners)`。注释解释：关闭后不再接受 listener，并把已有的全部 flush（以 false 调用）。`refreshNeeded()` 是 `refreshListeners != null && false == closed`——closed 后即使队列还有元素也不再要求 refresh。`pendingCount()` 只是对 volatile 引用做一次读，返回 size 或 0，用于 `refreshStats()` 展示当前挂起数。

### 三个经常混淆的"位置"

这一页反复出现三个看起来都是"位置"的量，必须分清。`lastRefreshedLocation` 是"最近一次 refresh 已经可见到哪"，用来在 `addOrNotify` 开头做快路径判定；`currentRefreshLocation` 是"本次 refresh 开始时快照到的最后写位置"，用来在 `afterRefresh` 里决定唤醒谁；队列元素的 `location` 是"这个写请求自己的写落在哪"。三者都实现 `Translog.Location.compareTo`（先比 generation 再比偏移），但语义完全不同：前者是已完成的历史，中间是被快照的本轮边界，最后是等待者的诉求。唤醒判据是"等待者的 location ≤ 本轮快照"——只有本轮快照覆盖到它，才说明它的写已经刷进 segment。

### 回调包装层的取舍

登记进队列的不是用户原始 listener，而是 `contextPreservingListener`。它在回调执行时先 `threadContext.stashContext()` 清空当前线程（refresh 线程）的上下文，再 `storedContext.restore()` 复原写请求当时的上下文，最后才调用真正的 listener。这个包装让 WAIT_UNTIL 写跨线程唤醒后仍带着自己的鉴权身份、trace 与 response headers——否则后台 refresh 线程的上下文会串进用户请求。`newStoredContext(true)` 的参数表示保留响应头，进一步说明设计者连"回调里写入的响应头要回到原请求"都考虑到了。

<figure class="wiki-viz" data-viz="os-refresh-listeners-branches" data-kind="flow-chart" data-title="addOrNotify 的四条退出分支"></figure>

## 怎么实现的

### 快路径：位置已可见就内联返回

`addOrNotify` 第一行先 `requireNonNull(listener)` 与 `requireNonNull(location)`，然后检查 `lastRefreshedLocation != null && lastRefreshedLocation.compareTo(location) >= 0`。`Location.compareTo` 先比 generation 再比偏移——所以"上次刷新的位置 >= 这次写的位置"精确表示"这条写已经进了某个已刷进 segment 的操作"。此时 `listener.accept(false)` 并 return true。快路径不进同步块、不碰队列，代价只有一次 volatile 读。它让"写完过了一会儿再发 wait_for 写"这种常见情况零等待。

### 登记路径：上下文捕获与容量判定

进同步块后先看 `closed`，closed 就抛 `IllegalStateException("can't wait for refresh on a closed index")`——这是唯一抛异常的出口，因为关闭后挂起等于永远不唤醒。然后读 `getMaxRefreshListeners.getAsInt()`（来自 `index.max_refresh_listeners`，默认 1000）与当前队列大小，条件 `refreshForcers == 0 && maxRefreshes > 0 && size < max` 成立才登记。登记时用 `threadContext.newStoredContext(true)` 捕获上下文，包成 contextPreservingListener，new 一个 ArrayList（若还没有），add 后写回 volatile 字段，return false。返回 false 的语义是"我替你挂起了，你先别返回"。

### 强制路径：队列满时当场刷

若上面的条件不成立——队列已满、maxRefreshes 被设为 0、或 refreshForcers 非零——代码跳出同步块，直接 `forceRefresh.run()`，然后 `listener.accept(true)`，return true。强制刷新动作来自 `IndexShard.buildRefreshListeners()` 里的 `() -> refresh("too_many_listeners")`：它是对 `IndexShard.refresh(source)` 的同步调用，最终走 `InternalEngine.refresh(EXTERNAL, block=true)`。也就是说，第 1001 个 WAIT_UNTIL 写不会排队，而是自己触发一次 refresh 并当场返回——这也是"max_refresh_listeners 设为 0 等价于禁用排队、每次都强刷"的原因。

### beforeRefresh：刷新前快照位置

`beforeRefresh()` 由 `ReferenceManager` 在 refresh 真正开始前回调。它做两件事：`currentRefreshLocation = currentRefreshLocationSupplier.get()` 快照 translog 最后写位置；`currentRefreshStartTime = System.nanoTime()` 给 metric 计时。快照时机很关键——若在 refresh 之后取，refresh 期间新进的写会被误算进本轮可见范围，导致 listener 提前返回而搜索却看不到那条写。这个 supplier 是 `IndexShard` 在引擎切换时安装的 `translogManager::getTranslogLastWriteLocation`。

### afterRefresh：按位置唤醒、保留未到位置的

`afterRefresh(boolean didRefresh)` 第一件事是 `refreshMetric.inc(System.nanoTime() - currentRefreshStartTime)` 记录本轮耗时。它**故意忽略 didRefresh**——源码注释解释：我们的时机有偏差，快照取在 refresh 之前，可能有写"偷偷"混进了 refresh 而我们不知道，所以 didRefresh 这个标志不可靠。接着若 `currentRefreshLocation == null`（refresh 开始时 translog 最后写位置为空，通常发生在恢复期），直接 return——这一轮无法唤醒任何人，下一轮再处理。

`lastRefreshedLocation = currentRefreshLocation` 更新快路径判据。然后在同步块里把队列取出、字段置 null——这样 refresh 期间新来的 listener 不会进入正在遍历的列表（它们大概率也会因 lastRefreshedLocation 更新而走快路径）。遍历候选：`location.compareTo(currentRefreshLocation) <= 0` 的进 listenersToFire，其余进 preservedListeners。preserved 在同步块里塞回队列（closed 则并入 fire 列表），最后 `fireListeners(listenersToFire)`。

### fireListeners：异常隔离

`fireListeners` 遍历待唤醒列表，逐个 `listener.v2().accept(false)`，每个都包在 try-catch 里：某个 listener 抛异常只 `logger.warn("error firing refresh listener", e)`，不影响后面的 listener。这个隔离很重要——一个用户回调抛异常不能让整批 WAIT_UNTIL 写永远挂着。注意唤醒时传的布尔恒为 false（正常刷新），强制路径的 true 只在 `addOrNotify` 里直接调用时产生。

### forceRefreshes：分片重定位期间的强制模式

`forceRefreshes()` 把 `refreshForcers` 加一，返回一个 `Releasable` 在关闭时减一。若调用时 `refreshNeeded()` 为真（队列里有等待者），它立刻 `forceRefresh.run()` 并在异常时回滚计数。源码注释说明用途：防止分片重定位（relocation）期间请求被挂在 listener 上——迁移要尽快完成，不能等下一轮 refresh。`forceRefreshes` 返回的断言 `assert refreshListeners == null` 表明强刷后队列应该已清空。

### 与 IndexShard.addRefreshListener 的配合

写入侧不直接调 `RefreshListeners.addOrNotify`，而是走 `IndexShard.addRefreshListener(location, listener)`。它先判断 `isReadAllowed()`；若不允许读，就在 `postRecoveryMutex` 上再检查一次——这是为了建立 happens-before 关系：确保不会在 refresh 真正发生之前就回应 listener（否则写请求以为可见、实际 searcher 还没换）。若 `readAllowed && isSegmentReplicationAllowed() == false`，才调 `refreshListeners.addOrNotify`；NRT 副本不接受 refresh listener（段由主分片推送，等待逻辑不适用），直接 `listener.accept(false)` 让请求不挂起。

### 与 AsyncAfterWriteAction 的闭环

WAIT_UNTIL 写在 `AsyncAfterWriteAction` 构造时把 `waitUntilRefresh = true`、`pendingOps++`；`run()` 里 `indexShard.addRefreshListener(location, forcedRefresh -> { ...; maybeFinish(); })`。listener 被唤醒（或被强制路径当场调用）后减 pendingOps。与 fsync、写后响应三个计数一起归零才 `respond.onSuccess(refreshed)`。这样"refresh 可见"与"translog 落盘"两件事并行等待，谁慢等谁——响应返回时既可见又（按 durability 要求）已持久化。

### refreshNeeded 与定时刷新的联动

`IndexShard.scheduledRefresh` 每次都先问 `refreshListeners.refreshNeeded()`——队列非空时才允许 refresh。这形成一条闭环：WAIT_UNTIL 写挂起 → `refreshNeeded()` 为真 → 下一轮 `scheduledRefresh` 强制刷新（即使 search idle 也不跳过）→ `afterRefresh` 唤醒 listener。若 interval 设为 -1（定时刷新关掉），队列里的 listener 只能靠"下一个显式 refresh"或"队列满触发强刷"来唤醒——这也是文档提醒 -1 场景下要谨慎使用 wait_for 的原因。

### 队列满的日志线索

当 WAIT_UNTIL 写触发强制刷新时，`AsyncAfterWriteAction` 的回调里 `logger.warn("block until refresh ran out of slots and forced a refresh: [{}]", request)`，并把 `refreshed` 设为 true 让响应里的 `forced_refresh` 字段为 true。用户看到 `forced_refresh=true` 就知道"这次写因为等待队列满了而逼出了一次 refresh"——这是从响应反推 listener 队列压力的最小可观测面。运维可以据此调大 `index.max_refresh_listeners`。

## 一次操作里数据怎么变

假设分片 `max_refresh_listeners=1000`，`lastRefreshedLocation = L0`，队列当前有 3 个等待者。

第一条 WAIT_UNTIL 写完成，位置 L1 > L0。快路径检查 `L0.compareTo(L1) >= 0` 为假，进同步块：`closed=false`，队列 size=3 < 1000，登记 `(L1, listener1)`，返回 false——写请求挂起，`pendingOps` 保持 2（写后 + listener）。接着 L2、L3 两条写同样挂进去，队列变成 6 个。

下一轮 `scheduledRefresh` 看到 `refreshNeeded()` 为真，走 `maybeRefresh("schedule")`。refresh 开始前 `beforeRefresh()` 把 `currentRefreshLocation` 快照为 L5（假设此刻最后一次写的位置已是 L5）。refresh 把 L1~L5 对应的 buffer 刷成新 segment、换 external reader。`afterRefresh` 被调用：`refreshMetric` 记耗时，`lastRefreshedLocation` 更新为 L5，取走 6 个候选并把队列置 null。逐个比较：L1、L2、L3 都 ≤ L5，进 listenersToFire；若期间又有人挂了 L6（> L5），它进 preservedListeners，在同步块里塞回队列。最后 `fireListeners` 依次以 false 调用 L1~L3 的回调——写请求的 `maybeFinish()` 减到零，`respond.onSuccess(false)` 返回，此时它们能立刻搜到自己的写。L6 的写请求仍在挂起，等下一轮 refresh。

再看队列满的分支：假设队列已 1000 个，第 1001 条写位置 L7 还没可见。`addOrNotify` 快路径不命中，同步块里 size=1000 不满足 `< max`，跳出块，`forceRefresh.run()` → `refresh("too_many_listeners")` 同步刷一次。刷完后 `listener.accept(true)` 当场返回——这条写没进队列，而是自己逼出了一次 refresh。响应里 `forced_refresh=true`，日志有一条 warn。这种方式保证队列不会无限增长，代价是第 1001 个请求自己承担了一次 refresh 的延迟。

最后是关闭分支：分片关闭时 `close()` 在同步块里取出队列（比如还剩 2 个 listener）、置 null、设 `closed=true`，然后锁外 `fireListeners` 以 false 唤醒它们。它们能返回（不会永远挂着），但 `refreshed=false`——分片关了，无法保证可见性。这条分支让关闭不会遗留挂死的请求。

再补一条容易忽略的时序：`afterRefresh` 更新 `lastRefreshedLocation` 发生在取走队列之前。也就是说，在 refresh 遍历候选、逐个唤醒的这段时间里，若有新的 WAIT_UNTIL 写进来，它的 `addOrNotify` 快路径会读到已更新的 `lastRefreshedLocation=L5`——只要它的写位置 ≤ L5 就当场返回，根本不进那个已被置 null 的队列。即使它的位置 > L5，它进的也是 refresh 在同步块里新置的队列（或 null 后新建），不会混进正在遍历的旧候选列表。这个"先更新快路径判据、再取走队列"的顺序，是 listener 不丢失、不重复唤醒的关键。

把三条分支的布尔语义连起来看：`addOrNotify` 返回 true 表示"listener 已被调用"（快路径或强刷路径），返回 false 表示"已挂起、等下一轮"；回调参数 `forced` 为 true 只在队列满强刷时由 `addOrNotify` 直接传入，其余唤醒路径恒为 false。`AsyncAfterWriteAction` 把回调的 forced 值写进响应的 `forced_refresh` 字段——用户能从这个字段反推"我的写是正常等到 refresh，还是因为队列满而逼出了一次 refresh"。一个布尔值，把队列压力从内核传到了用户可观测面。

## 关键取舍

第一组取舍是"排队等 vs 强制刷"。有空位就挂起等下一轮 refresh（省 refresh 次数、吞吐高）；队列满就当场强刷（保证请求不无限挂起、有界延迟）。1000 这个默认值把"最多积攒多少个等待者"变成可调参数——调大降低强刷频率但增加等待者内存与延迟，调小则相反。

第二组取舍是"精确唤醒 vs 全量唤醒"。按 location 逐个比较精确唤醒，只让真正可见的写返回；全量唤醒实现简单但会让早于本轮刷新位置的写被误放行。OpenSearch 选择精确——这正是 WAIT_UNTIL 语义正确性的基础。代价是每轮 refresh 要遍历整个队列做 compareTo，但队列通常很短（大多数写不带 wait_for）。

第三组取舍是"内联快路径 vs 统一排队"。已可见的位置直接 `accept(false)` 返回，避免为常见情况引入同步开销；代价是快路径与排队路径的布尔语义不同（调用方需要理解 true/false 的含义）。这个布尔被 `AsyncAfterWriteAction` 用来设置 `forced_refresh` 响应字段——一个小小的语义差异，最终变成了用户可观测的反馈。

## 边界与常见误解

- **以为 refresh listener 一定会挂起等待**：不一定。位置已可见走内联快路径当场返回；队列满/refreshForcers 非零走强制刷新当场返回。只有"未可见且有空位"才真正挂起。

- **以为 refresh 完成就把所有 listener 都唤醒**：不是。`afterRefresh` 逐条比较 location，只唤醒 `location <= currentRefreshLocation` 的，位置更靠后的 preserved 到下一轮。这保证写请求不会在写未可见时返回。

- **以为 WAIT_UNTIL 写挂起会丢线程上下文**：不会。`addOrNotify` 用 `threadContext.newStoredContext(true)` 捕获上下文，唤醒时 `stashContext()` + `restore()` 复原——鉴权与 trace 信息不会因跨线程唤醒而丢。

- **以为关闭分片会让 listener 永远挂着**：不会。`close()` 设 closed 后 `fireListeners` 把队列里的全部以 false 唤醒——虽然不保证可见，但至少让请求返回。之后新 listener 会抛 `IllegalStateException`。

- **以为段复制副本也能挂 refresh listener**：不能。`IndexShard.addRefreshListener` 在 `isSegmentReplicationAllowed()` 为真时直接 `listener.accept(false)`——副本 segment 由主分片推送，等待逻辑不适用。

- **以为 didRefresh=false 就能跳过唤醒**：源码明确忽略 didRefresh。因为 `currentRefreshLocation` 在 refresh 前快照，可能有写"偷渡"进本轮 refresh，标志不可靠——宁可按 location 精确比较，也不依赖 didRefresh。

- **以为 `lastRefreshedLocation`、`currentRefreshLocation`、队列元素的 location 是一回事**：不是。前者是已完成刷新的历史边界（快路径判据），中间是本次 refresh 开始时的快照（唤醒判据），最后是等待者自己的写位置（诉求）。唤醒条件是"队列元素 ≤ 本轮快照"，三者都靠 `Location.compareTo` 比较但语义不同。

- **以为唤醒期间新来的 listener 会丢或重复**：不会。`afterRefresh` 先更新 `lastRefreshedLocation`，再在同步块里取走并置 null 队列；新 listener 要么走快路径当场返回，要么进新队列，不会混进正在遍历的旧候选。

## 源码落点

- `server/src/main/java/org/opensearch/index/shard/RefreshListeners.java`：`addOrNotify` 三出口、`beforeRefresh` / `afterRefresh` 唤醒、`fireListeners`、`forceRefreshes`、`close`。
- `server/src/main/java/org/opensearch/index/shard/IndexShard.java`：`addRefreshListener`、`buildRefreshListeners`、`isSegmentReplicationAllowed` 的短路径。
- `server/src/main/java/org/opensearch/action/support/replication/TransportWriteAction.java`：`AsyncAfterWriteAction` 如何挂 listener 并计入 pendingOps。
- `server/src/main/java/org/opensearch/index/IndexSettings.java`：`MAX_REFRESH_LISTENERS_PER_SHARD`、`getMaxRefreshListeners`。
- `server/src/main/java/org/opensearch/common/util/concurrent/ThreadContext.java`：`StoredContext`、`stashContext`、`restore` 的上下文保持。
- `server/src/main/java/org/opensearch/index/translog/Translog.java`：`Location.compareTo` 的偏序判据。

## 参考

- [OpenSearch 官方文档：refresh 与 wait_for](https://opensearch.org/docs/latest/indexing/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)
- [Apache Lucene 官方文档：ReferenceManager](https://lucene.apache.org/core/)

## 与主核 / AI 的关系

RefreshListeners 是"写完立刻读"承诺的最后一道接线，不参与打分本身，但决定 RAG 场景能否拿到刚写入的向量。带 `refresh=wait_for` 的向量写入会挂 listener，等主分片把向量刷进 segment 才返回——下一次 kNN 查询必定能命中这条向量。若写入并发很高、队列被打满，第 1001 条写会触发 `too_many_listeners` 强刷，响应带回 `forced_refresh=true`：这个信号对 agent 编排很有用——它意味着写入路径正在为可见性付出额外 refresh 代价，可以据此调大 `index.max_refresh_listeners` 或放宽可见性要求。理解 listener 的精确唤醒（按 translog location 而非时间）与上下文保持，才能解释"为什么 wait_for 写返回后必定搜得到、且不会丢鉴权"——这两件事都不是巧合，而是这页讲的机制在兜底。
