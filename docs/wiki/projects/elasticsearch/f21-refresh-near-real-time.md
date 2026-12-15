---
project: elasticsearch
feature: refresh-near-real-time
title: Refresh 与近实时搜索：内存缓冲变可搜索段，写后多久能被搜到
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, refresh, SearcherScope, refreshIfNeeded, lastRefreshedCheckpoint, RefreshResult]
  - path: server/src/main/java/org/elasticsearch/index/shard/IndexShard.java
    symbols: [IndexShard, scheduledRefresh, refresh, externalRefresh, ensureShardSearchActive, pendingRefreshLocation, setRefreshPending, RefreshPendingLocationListener]
  - path: server/src/main/java/org/elasticsearch/index/shard/RefreshListeners.java
    symbols: [RefreshListeners, addOrNotify, beforeRefresh, afterRefresh, refreshNeeded]
  - path: server/src/main/java/org/elasticsearch/index/IndexSettings.java
    symbols: [IndexSettings, DEFAULT_REFRESH_INTERVAL, INDEX_REFRESH_INTERVAL_SETTING, isExplicitRefresh]
  - path: server/src/main/java/org/elasticsearch/index/engine/Engine.java
    symbols: [Engine, SearcherScope, refreshNeeded, allowSearchIdleOptimization]
  - path: server/src/main/java/org/elasticsearch/action/support/replication/PostWriteRefresh.java
    symbols: [PostWriteRefresh, refreshShard, immediate, waitUntil]
---

# Refresh 与近实时搜索：内存缓冲变可搜索段，写后多久能被搜到

## 先讲个场景

用户向 Elasticsearch 写一条文档，收到 `201 Created` 后立刻发一条查询，却发现搜不到刚写的文档。过一秒再搜，文档出现了。这不是 bug，而是 Elasticsearch 最核心的语义之一——**近实时（near real-time，NRT）搜索**。写入成功只意味着操作已经进了 translog 并在 engine 里可查（realtime get 能拿到），但搜索走的是另一条路径：它只读已经被 refresh 打开过的 Lucene 段。新写入在内存缓冲里攒着，直到一次 refresh 把它们变成一个新的、可被搜索的段，查询才看得见。

refresh 的频率因此成为写入延迟与搜索可见性之间的旋钮。默认 `index.refresh_interval` 是一秒——这就是"一秒后可搜"的来源。把它调大，写吞吐更高但可见性更慢；设成 `-1` 关掉自动 refresh，就得靠显式 `_refresh` 或查询触发。理解 refresh，就是理解 Elasticsearch 为什么把"耐久"和"可见"拆成两件事：translog 管 Crash 后不丢，refresh 管何时能被搜索看到，flush 管段落盘与日志回收。这一页把 refresh 的触发条件、内部与外部 reader 的分工、等待 refresh 的监听器机制，以及搜索空闲优化逐一拆开。下面的时间轴先把"写入—等待—可见"三段关系画出来，让读者一眼看到默认一秒的 NRT 延迟落在哪里。

<figure class="wiki-viz" data-viz="es-refresh-nrt-timeline" data-kind="timeline-gantt" data-title="写入、refresh 与搜索可见性的时间轴"></figure>

## 一句话职责

refresh 的职责是：把 engine 内存中尚未提交的写入（新文档、删除）通过 `DirectoryReader` 的新版本打开成可搜索的段，让之后的搜索能看见它们；它不改变 translog 的持久化状态，也不做 fsync。

## 机制是什么

### 写入先进内存缓冲与 translog，搜索看不到

一次 index 操作在 `InternalEngine` 里先写 translog，再把文档交给 Lucene 的 `IndexWriter`。Lucene 把文档攒在内存缓冲里（RAM buffer），并未立刻生成段文件。`IndexWriter` 只有在 flush 时才把缓冲写成段；而 refresh 调用的是 `DirectoryReader.openIfChanged`，把已经 flush 的段（哪怕是内存里刚写出的小段）包装成新的 reader 供搜索使用。所以在 refresh 之前，文档对实时 get 可见（走 translog/version map），对搜索不可见。这一步的分离正是 NRT 的本质。

### refresh 打开的是新 reader，不是搬数据

`InternalEngine.refresh(String source, SearcherScope scope, boolean block)` 的核心是 `referenceManager.maybeRefreshBlocking()`（阻塞版）或 `maybeRefresh()`（非阻塞版）。`ReferenceManager` 是 Lucene 的 reader 管理器：它检测 `IndexWriter` 是否产生了新提交点，若有就打开一个新的 `DirectoryReader` 并原子替换引用，搜索线程通过 `acquireSearcher` 拿到的是某个时刻的 reader 快照。refresh 本身不 fsync、不提交 translog——它只推进"搜索视角"。源码注释明确写"both refresh types will result in an internal refresh but only the external will also pass the new reader reference to the external reader manager"。

### 双 reader 管理：EXTERNAL 与 INTERNAL

`Engine.SearcherScope` 有两个值：`EXTERNAL` 与 `INTERNAL`。`InternalEngine` 维护两套 `ReferenceManager`：外部 manager 服务普通搜索，内部 manager 服务 realtime get、version map 查询等内部读。注释说明主意图：外部 refresh（用户 `_refresh`）同时刷新两套，避免"只刷外部不刷内部导致 version map 内存不被回收、产生过多小段"。特殊实现 `ExternalReaderManager` 在外部 refresh 时直接在内部 manager 上做一次阻塞 refresh 并"偷走"它的 reader，保持两者同步。这个双轨设计让"搜索可见性"与"内部读一致性"既能分别控制又能协同。

### 三种触发路径

refresh 的触发有三条。其一，**定时触发**：`IndexShard.scheduledRefresh` 被索引级调度器周期性调用，默认间隔 `DEFAULT_REFRESH_INTERVAL = 1s`（stateless 分配器下默认 5s，且非 fast-refresh 时不允许低于 5s）。其二，**写后等待触发**：`PostWriteRefresh.refreshShard` 对 `WAIT_UNTIL` 策略把请求挂到 `RefreshListeners` 上，等下一次 refresh 完成唤醒；对 `IMMEDIATE` 策略直接 `externalRefresh` 强制一次。其三，**内部触发**：realtime get 发现 version map 不安全时 `refreshIfNeeded`、索引缓冲写满时 `refresh("write indexing buffer", INTERNAL, false)`、force-merge 结束后等——这些都是为了推进内部视角或回收内存。三条路径共用 `InternalEngine.refresh` 这个入口，只是 source 与 scope 不同。

### 搜索空闲优化：没人在搜就跳过

`scheduledRefresh` 里有一段关键判断：若没有监听器在等、engine 的 `refreshNeeded()` 为 false、`allowSearchIdleOptimization()` 为真、分片处于 search-idle、且索引没有显式配置 refresh_interval，就可以跳过这次 refresh，只做 `maybePruneDeletes` 并 `setRefreshPending(engine)` 记下"待刷新的位置"。等到下一次搜索访问分片时，`ensureShardSearchActive` 发现 `pendingRefreshLocation` 非空，就注册监听器并主动触发一次 refresh。这个优化让空闲索引不必每秒产生一个空段——用"记位置 + 下次搜索补刷"代替空转。

### refresh 失败要让 engine 失败

`InternalEngine.refresh` 捕获异常后调用 `failEngine("refresh failed source[...]", e)` 并抛 `RefreshFailedEngineException`；捕获 `AlreadyClosedException` 走 `failOnTragicEvent`。refresh 不是无害操作——它要读目录、打开 reader、更新引用，失败意味着 engine 状态可能不一致，所以沿用"显式失败优于带病继续"的原则。

<figure class="wiki-viz" data-viz="es-refresh-visible-state" data-kind="state-diff" data-title="refresh 前后搜索可见状态的差别"></figure>

## 数据结构长什么样

### SearcherScope 两种视角

`Engine.SearcherScope` 是枚举：`EXTERNAL`（搜索用的外部视角）与 `INTERNAL`（realtime get、version map 等内部视角）。`getReferenceManager(scope)` 按 scope 返回对应的 reader 管理器。`refresh(source, scope, block)` 用 scope 决定刷哪套 manager，`acquireSearcher(source, scope)` 用 scope 决定读哪套。这一对枚举把"谁在看"变成显式参数，避免内部读误用外部快照。

### RefreshResult 三元组

`Engine.RefreshResult` 是 record：`refreshed`（这次是否真刷了）、`primaryTerm`、`generation`（刷后 segment 的代数）。`refresh()` 返回它给调用方——比如 `PostWriteRefresh` 的 `IMMEDIATE` 路径需要 `generation` 去给 unpromotable 分片发刷新请求。若没有发生刷新，`generation` 是 `UNKNOWN_GENERATION`。这个返回值让"refresh 有没有实际发生"成为可观测信息，而不是布尔副作用。

### RefreshListeners 的挂起列表

`RefreshListeners` 持有两个 `volatile List`：`locationRefreshListeners`（按 `Translog.Location` 等待）与 `checkpointRefreshListeners`（按 seqno checkpoint 等待），都是懒创建的 `ArrayList` 装在 `Tuple` 里，平时为 null。加上 `lastRefreshedLocation` 与 `lastRefreshedCheckpoint` 两个 volatile 水位，实现了"已刷过就同步回调，没刷过就挂起"的分流。列表容量上限由 `index.max_refresh_listeners`（默认 1000）控制——挂满就触发强制 refresh 或拒绝，防止无限堆积。

### Translog.Location 作为可见性水位

`lastRefreshedLocation` 用 `Translog.Location` 记录"上次 refresh 已经让哪个位置可见"。`addOrNotify` 开头比较：`lastRefreshedLocation.compareTo(location) >= 0` 就同步回调，因为要等的写入已经可见。`afterRefresh` 把 `currentRefreshLocation`（`beforeRefresh` 时采样的当前写位置）赋给 `lastRefreshedLocation`。用位置而非时间戳作水位，是因为 location 单调且跨轮转可比——与 translog 那一页讲的"一条磁带"语义一致。

### 待刷新位置 pendingRefreshLocation

`IndexShard` 的 `AtomicReference<Translog.Location> pendingRefreshLocation` 记录"search-idle 跳过 refresh 时攒下的最晚写位置"。`setRefreshPending` 用 `updateAndGet` 把它更新到 `max(curr, lastWriteLocation)`；`RefreshPendingLocationListener.afterRefresh` 在真正 refresh 后把它清空；`ensureShardSearchActive` 读它来决定要不要注册监听器强制补刷。这个引用是空闲优化与按需补刷之间的桥梁。

### refresh metric 与监听槽位

`IndexShard` 的 `externalRefreshMetric`（`MeanMetric`）记录每次 refresh 的耗时，`RefreshListeners.beforeRefresh` 记开始时间、`afterRefresh` 用 `refreshMetric.inc(now - start)` 累加。`IndexShard.refreshStats()` 把两个 metric 与 `refreshListeners.pendingCount()` 组装成 `org.elasticsearch.index.refresh.RefreshStats`，对外暴露 total / totalTime、externalTotal / externalTotalTime 与 listeners 五个数。槽位数 `getMaxRefreshListeners` 从 `IndexSettings.getMaxRefreshListeners()` 来（对应 `MAX_REFRESH_LISTENERS_PER_SHARD`，默认 1000）。指标与槽位上限一起，让"等待 refresh 的请求"这件事可被观测、可被限流。

### 内存回收也借道 refresh

`InternalEngine.writeIndexingBuffer` 比较 `versionMap.reclaimableRefreshRamBytes()` 与 `indexWriter.ramBytesUsed() - indexWriter.getFlushingBytes()`：若 version map 可回收的字节更大，就走一次完整 `refresh("write indexing buffer", SearcherScope.INTERNAL, false)` 清掉旧 version 值；否则让 Lucene 只写一个小段。这说明 refresh 不只是"给用户看新数据"，也是回收内部内存的手段——所以 `RefreshListeners` 与 version map 的 `beforeRefresh` 都挂在同一个刷新事件上。

### 内部 reader manager 与外部 reader manager

`InternalEngine` 里有两个 `ReferenceManager<ElasticsearchDirectoryReader>`：普通搜索用的外部 manager 与 realtime get 等内部读用的内部 manager。`ExternalReaderManager` 覆写 `refreshIfNeeded`，在内部 manager 上做一次阻塞 refresh 后"偷走"它的 reader（`acquire` 时不预热），避免外部 refresh 只刷一半。两个 manager 的引用关系由 `getReferenceManager(scope)` 按 `Engine.SearcherScope` 选择——数据结构层面就把"谁看哪份快照"固定下来，调用方无法混用。

### RefreshPendingLocationListener 的双字段

`RefreshPendingLocationListener` 除了 `pendingRefreshLocation` 外，还有 `beforeRefresh` 采样的 `lastWriteLocation`。刷新前它记录当时的最后写位置；`afterRefresh` 用这个位置去清 `pendingRefreshLocation`（只有已被本次刷新覆盖的位置才清）。这样即使刷新期间有新写入，`pendingRefreshLocation` 仍保留更新的位置，下一次搜索还能补刷——清位与写位之间用"刷新前采样"做分界，避免竞态把未刷位置误清。

<figure class="wiki-viz" data-viz="es-refresh-trigger-branches" data-kind="flow-chart" data-title="refresh 触发条件的分支"></figure>

## 怎么实现的

### 第一步：index 操作写引擎，进内存缓冲

`InternalEngine.indexIntoLucene` 把文档交给 Lucene `IndexWriter` 加到内存缓冲，并写 translog；此刻文档对 realtime get 可见（走 version map 与 translog），但搜索用的外部 reader 还没变。这是 NRT 的起点：写入与可见之间隔着一次 refresh。

### 第二步：定时调度器进入 scheduledRefresh

索引级调度器周期性调用 `IndexShard.scheduledRefresh(listener)`。它先 `verifyNotClosed()`，然后看两个条件：`refreshListeners.refreshNeeded()`（有没有监听器在等）与 `engine.refreshNeeded()`（engine 自己需不需要刷）。两者都为 false 就直接 `maybePruneDeletes` 返回——没有需要刷新的内容。

### 第三步：搜索空闲时跳过并记位置

若 `listenerNeedsRefresh == false`，且 `engine.allowSearchIdleOptimization()`、`isSearchIdle()`、`indexSettings.isExplicitRefresh() == false`、`active.get()` 同时成立，就跳过这次 refresh：记日志 `search-idle, skipping refresh`，`maybePruneDeletes()`，`setRefreshPending(engine)` 把当前最后写位置存进 `pendingRefreshLocation`，回调 false。注释解释：下一次 searcher 访问会注册 refresh listener，从而让下一次调度真正刷新。

### 第四步：需要刷新时调 engine.maybeRefresh

否则 `engine.maybeRefresh("schedule", listener.map(RefreshResult::refreshed))` 进入 `InternalEngine.refresh(source, EXTERNAL, false)`。它 `store.tryIncRef()` 防止刷新中 store 被关，取对应的 `ReferenceManager`，先拿 `engineConfig.getEngineResetLock().readLock()`——注释说明因为 refresh listener 有时会访问 engine 读锁，而读写锁偏向等写锁的线程，所以要先拿读锁再拿 refresh 锁，避免 listener 被卡住。非阻塞版用 `tryLock()`，拿不到就返回 refreshed=false。

### 第五步：ReferenceManager 打开新 reader

`referenceManager.maybeRefresh()`（或阻塞版 `maybeRefreshBlocking()`）检测 `IndexWriter` 是否有新提交点，有就打开新的 `DirectoryReader`，原子换掉旧引用。刷新完后 `segmentGenerationAfterRefresh` 算出新代数，`lastRefreshedCheckpointListener.updateRefreshedCheckpoint(localCheckpointBeforeRefresh)` 推进内部记录的刷新水位，`maybePruneDeletes()` 清理删除，`mergeScheduler.refreshConfig()` 更新合并调度配置，最后返回 `new RefreshResult(refreshed, primaryTerm, segmentGeneration)`。

### 第六步：监听器被唤醒

Lucene 的 `ReferenceManager` 在 refresh 前后调用挂在它上面的 `RefreshListener`。`RefreshListeners.beforeRefresh` 采样 `currentRefreshLocationSupplier` 与 `processedCheckpointSupplier`，记开始时间；`afterRefresh` 先更新 `lastRefreshedLocation` / `lastRefreshedCheckpoint`，再在 synchronized 块里把待处理列表取走并置 null，按位置/checkpoint 分成"该唤醒"与"还要保留"两组，保留组放回列表（关闭状态下则失败掉），最后 `fireListeners` / `fireCheckpointListeners` 逐个回调。回调带一个 `forced` 布尔：true 表示是因为槽位用尽被强制刷新的。

### 第七步：写后等待策略按策略分流

`AsyncAfterWriteAction.run()` 在写完调用 `PostWriteRefresh.refreshShard(policy, shard, location, listener, timeout)`。`WAIT_UNTIL` 走 `waitUntil` → `indexShard.addRefreshListener(location, ...)` → `RefreshListeners.addOrNotify`：若位置已可见就同步回调，否则挂起等下一次 refresh；挂满则 `forceRefresh.run()` 在当前线程强制刷并回调 true。`IMMEDIATE` 走 `immediate` → `indexShard.externalRefresh(FORCED_REFRESH_AFTER_INDEX, listener)`，直接强制一次外部刷新，不等调度器。`NONE` 直接回调 false。

### 第八步：失败路径展开

refresh 过程中任何异常（除 `AlreadyClosedException`）都会 `failEngine` 并抛 `RefreshFailedEngineException`；`AlreadyClosedException` 走 `failOnTragicEvent`。`RefreshListeners.close()` 时把残留的 location 监听器全部 fire、checkpoint 监听器以 `AlreadyClosedException` 失败——保证没有请求永久挂起。这三条失败路径合起来，把 refresh 从"后台无害刷新"变成"状态可解释的正式操作"。

## 一次操作里数据怎么变

跟踪一条写操作从写入到被搜索看到的完整状态变化。

| 步 | engine 内部 | 搜索视角 | 关键不变量 |
|---|---|---|---|
| 0 | index 写 translog + RAM buffer | 外部 reader 未变 | realtime get 可见、搜索不可见 |
| 1 | scheduledRefresh 检查 refreshNeeded | — | 无需求就跳过 |
| 2 | search-idle 跳过，记 pendingRefreshLocation | 仍不可见 | 位置单调取 max |
| 3 | 搜索访问触发 ensureShardSearchActive | 注册监听器 | 位置未刷就不算可见 |
| 4 | maybeRefresh 打开新 DirectoryReader | 新 reader 生效 | 原子替换引用 |
| 5 | afterRefresh 推进 lastRefreshedLocation | 监听器被唤醒 | 水位跨位置单调 |
| 6 | 下一次搜索 acquireSearcher 取新 reader | 文档可见 | 快照读一致 |

### 为什么写入成功不等于搜得到

写入响应只保证操作进了 translog（REQUEST durability 下还 fsync 到了 location），不保证 refresh 已经发生。搜索用的是外部 reader 的某个快照，只有 refresh 打开的新 reader 才包含新文档。这就是"写入成功但立刻搜不到"的全部原因——不是数据丢了，而是视角没切过去。

### 定时 refresh 与强制 refresh 的差别

`scheduledRefresh` 的 `engine.maybeRefresh` 用非阻塞 `tryLock`：若已有别的线程在刷或拿着读锁，就跳过，避免堆积。`IMMEDIATE` 走 `externalRefresh` 是阻塞路径，确保这次 refresh 真发生才回调。前者适合"尽量新"的后台节奏，后者适合"必须立刻可见"的用户显式请求。

### search-idle 优化为何安全

空闲索引没有搜索在读，跳过 refresh 不会有人看到过期结果。等搜索来了，`ensureShardSearchActive` 用 `pendingRefreshLocation` 判断"上次记下的位置还没刷"，就注册监听器并触发一次 refresh，等刷完再让搜索继续。代价是第一次搜索多等一次 refresh；收益是空闲期不产生成百上千个空段。

### 双 reader 如何保持一致

外部 refresh 通过 `ExternalReaderManager.refreshIfNeeded` 在内部 manager 上做阻塞 refresh 并"偷走"reader，让内部视角同步前进；内部 refresh（如 realtime get 触发）只刷内部 manager，不对外。源码注释强调"it is intentional that we never refresh both internal / external together"——这里的"never together"指的是不走同一个 manager 的双刷，而是明确分工：内部 refresh 不对外，外部 refresh 同步内部。

### lastRefreshedLocation 为什么是 volatile

`addOrNotify` 想在"位置已刷过"时零同步开销地直接回调，所以 `lastRefreshedLocation` 用 volatile 读而非加锁。注释坦言：这样保存了快路径，但代价是"检查是否推进"与"挂监听器"之间存在竞态——所以代码选择不做提前中止检查，把正确性交给 `afterRefresh` 里的统一分段处理。这是用一次冗余遍历换快路径的经典取舍。

### 为什么 refresh 失败要让 engine 失败

refresh 要打开目录、换 reader 引用、更新检查点。中途失败意味着 engine 可能处于"部分更新"状态——新 reader 已打开但检查点没推进，或反过来。与其留下这个状态继续服务，不如 `failEngine` 让分片退出并由集群恢复。这与 translog 损坏、副本写失败的处理是同一原则。

## 关键取舍

本章把前面机制里反复出现的三组权衡放在一起看：可见延迟与吞吐、确定性与排队、节省空转与首次延迟。它们共同解释为什么 ES 把 refresh 做成一个可配置、可分流的动作，而不是固定频率的后台任务。

### 一秒默认 vs 用户可控

`DEFAULT_REFRESH_INTERVAL = 1s` 是写入吞吐与可见延迟的折中。索引可调大（批量导入时设 30s）甚至关掉（`-1`），用 `WAIT_UNTIL` / `IMMEDIATE` 在需要的请求上单独拉低延迟。这个旋钮把全局策略与单次请求策略分开：批量导入把全局 rhythm 放慢，个别"写完必须能搜"的请求自己拉低延迟，互不干扰。

### 非阻塞调度 vs 阻塞强制

`scheduledRefresh` 用 `maybeRefresh`（tryLock），刷不上就跳过；`IMMEDIATE` 用阻塞路径保证刷成功。前者避免后台刷新互相排队，后者给用户显式请求确定性。两者共用 `InternalEngine.refresh` 但 `block` 参数不同——这是用同一个实现承载两种 SLA 的典型做法。

### 空闲跳过 vs 每次都刷

search-idle 时用 `pendingRefreshLocation` 记账、下次搜索补刷，省掉空段；代价是首次搜索延迟略高。这个优化只在"没有显式 refresh_interval、分片活跃、允许优化"时启用，条件全为真才跳过——任何一个条件不成立就走保守的按时刷新路径。

### 双 reader 分工 vs 单 reader

分开 EXTERNAL/INTERNAL 让内部读（version map、realtime get）能独立推进，不被搜索节奏绑住；代价是两套 manager 需要同步逻辑（`ExternalReaderManager` 偷 reader）。换来的是内存回收与搜索可见性可以分别控制——`writeIndexingBuffer` 的内部 refresh 不会无端产生外部可见的新段。

## 边界与常见误解

**误解一：以为 refresh 会 fsync 数据到磁盘。** 不会。refresh 只打开新 reader 让写入可见，fsync 是 translog sync / flush 的事。refresh 后宕机，未 fsync 的 translog 仍可能丢——除非 durability=REQUEST 已同步。

**误解二：以为写入成功就能立刻搜到。** 默认 `NONE` 策略下不会，搜索要等下一次 refresh（默认约 1 秒）。要立刻可见得用 `refresh=wait_for` 或 `refresh=true`。

**误解三：以为 refresh 把内存数据刷成磁盘段。** refresh 只是让 `IndexWriter` 已写出的段对 reader 可见，真正把 RAM buffer 写成段是 Lucene flush 的事；refresh 可以发生在 flush 之前也可以之后。

**误解四：以为 search-idle 跳过 refresh 是漏刷。** 跳过时 `setRefreshPending` 记下位置，下次搜索通过 `ensureShardSearchActive` 补刷，数据不会永久不可见。

**误解五：以为 `WAIT_UNTIL` 一定会挂起请求。** 若要等的位置已被 `lastRefreshedLocation` 覆盖，`addOrNotify` 同步回调；只有没覆盖才挂到监听器列表。

**误解六：以为监听器挂满只会报错。** location 监听器挂满（或处于 forceRefreshes）时会 `forceRefresh.run()` 在当前线程强制刷并同步回调 true；只有 checkpoint 监听器挂满才是拒绝。

**误解七：以为内外 reader 永不同步。** 外部 refresh 会通过 `ExternalReaderManager` 让内部 reader 同步前进；"never together"指的是不走同一 manager 的双刷，而非两者毫无关系。

**误解八：以为 refresh 无关紧要、失败可以忽略。** `InternalEngine.refresh` 会 `failEngine` 让分片退出，因为失败可能留下部分更新的状态。

**误解九：以为 `index.refresh_interval=-1` 就永远不可搜。** 关掉的是定时 refresh；显式 `_refresh`、`WAIT_UNTIL`/`IMMEDIATE` 写请求、以及内部触发的 refresh 仍可让数据可见。

**误解十：以为 refresh 与 translog 轮转耦合。** refresh 不碰 translog 轮转；轮转由大小阈值与主 term 触发，走 `afterWriteOperation` 的另一条路径。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `refresh` / `SearcherScope` / `RefreshResult` | refresh 核心流程、双 scope、结果与失败处理 |
| `server/src/main/java/org/elasticsearch/index/shard/IndexShard.java` | `scheduledRefresh` / `ensureShardSearchActive` / `pendingRefreshLocation` | 定时调度、空闲跳过与按需补刷 |
| `server/src/main/java/org/elasticsearch/index/shard/RefreshListeners.java` | `addOrNotify` / `beforeRefresh` / `afterRefresh` | 等待队列、水位比较与唤醒 |
| `server/src/main/java/org/elasticsearch/index/IndexSettings.java` | `DEFAULT_REFRESH_INTERVAL` / `INDEX_REFRESH_INTERVAL_SETTING` | 默认一秒与 stateless 下限校验 |
| `server/src/main/java/org/elasticsearch/index/engine/Engine.java` | `SearcherScope` / `refreshNeeded` / `allowSearchIdleOptimization` | 视角枚举、空闲优化开关 |
| `server/src/main/java/org/elasticsearch/action/support/replication/PostWriteRefresh.java` | `refreshShard` / `immediate` / `waitUntil` | 三种 refresh 策略的分流 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`InternalEngine.refresh`、`RefreshListeners`、`IndexShard.scheduledRefresh` 的源码出处。
- [Elasticsearch 近实时搜索文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/docs-refresh.html)：refresh 参数与可见性的官方说明。
- [Lucene ReferenceManager 文档](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/search/ReferenceManager.html)：reader 管理与 maybeRefresh 的机制说明。

## 与主核 / AI 的关系

主核没有"近实时搜索"这种可见性延迟——事务提交后数据立即对后续事务可见。Elasticsearch 的 refresh 给出一个不同的权衡样本，五条可迁移经验：

1. **可见性与耐久性分开。** ES 把"能否被搜到"（refresh）与"会不会丢"（translog sync）拆成两个独立旋钮，各自可测可调。
2. **快照读用 reader 替换实现。** 搜索拿的是某个时刻的 reader 引用，refresh 原子换引用——读者永远看到一致快照，不需要锁住写入。
3. **空闲期用记账替代空转。** `pendingRefreshLocation` 记下待刷位置、下次访问补刷，用少量元数据换掉大量无效工作。
4. **等待要能同步快路径与限流。** `lastRefreshedLocation` 让已满足的等待零开销返回，槽位上限防止无限堆积。
5. **失败要显式。** refresh 失败 `failEngine`，不留半更新状态——与主核 WAL/损坏处理同一原则。
