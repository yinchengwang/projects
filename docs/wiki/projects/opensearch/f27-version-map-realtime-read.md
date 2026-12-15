---
project: opensearch
feature: version-map-realtime-read
title: VersionMap 与实时读：按 id 命中尚未 refresh 的文档
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/engine/LiveVersionMap.java
    symbols: [LiveVersionMap, VersionLookup, Maps, buildTransitionMap, invalidateOldMap, getUnderLock, putIndexUnderLock, putDeleteUnderLock, tombstones, pruneTombstones, enforceSafeAccess]
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, get, getVersionFromMap, getFromSearcher, refreshIfNeeded, versionMap]
  - path: server/src/main/java/org/opensearch/index/engine/VersionValue.java
    symbols: [VersionValue, isDelete, getLocation]
  - path: server/src/main/java/org/opensearch/index/engine/IndexVersionValue.java
    symbols: [IndexVersionValue, PendingLocation, getLocation]
  - path: server/src/main/java/org/opensearch/index/engine/DeleteVersionValue.java
    symbols: [DeleteVersionValue]
  - path: server/src/main/java/org/opensearch/index/engine/TranslogLeafReader.java
    symbols: [TranslogLeafReader]
  - path: server/src/main/java/org/opensearch/index/engine/Engine.java
    symbols: [Get, GetResult, fromTranslog]
---

# VersionMap 与实时读：按 id 命中尚未 refresh 的文档

## 先讲个场景

用户往 OpenSearch 写了一条文档，紧接着用 `_get` 按 id 把它读回来。按理说这条文档还在内存 buffer 里，没有经过 refresh，搜索看不到它——但 `_get` 却能读出来。这不是魔法，而是 OpenSearch 的"实时读"（realtime get）机制在起作用。写入时引擎除了把文档放进累加索引、把操作追加进 translog，还在一个内存版本表里记下"这个 id 的最新版本与位置"。读请求若带 `realtime=true`（默认值），`InternalEngine.get` 先查这张表：命中就直接从 translog 读出那条操作的字段返回；没命中才退回搜索器走常规路径。这一设计的意义在于：搜索是"一批文档可见"，而按 id 读是"一条文档可见"，后者完全可以用更轻量的内存索引实现，不必等 refresh 翻段。版本表就是这条捷径的索引——它按文档 id 映射到版本、序号、任期与 translog 位置，让"写完立刻读"不再依赖 refresh 的时机。

但版本表不是简单的 HashMap。refresh 期间 reader 在换、buffer 在清、新写入还在不停进来，版本表必须保证这段窗口里查既不丢也不脏。OpenSearch 的解法是 current + old 双表交接、按 id 的键锁、删除墓碑保留，以及针对自动 id 场景的 unsafe 优化。这一页把这些结构逐层拆开，看实时读如何做到"既不惊动 refresh，又能读到最新一条"。

<figure class="wiki-viz" data-viz="os-vermap-layout" data-kind="struct-layout" data-title="版本表按文档 id 映射版本与位置"></figure>

## 一句话职责

维护一份按文档 id 索引的内存版本表，让实时 get 能越过尚未 refresh 的搜索器，直接从 translog 读到该 id 的最新版本，同时用双表交接与键锁保证 refresh 窗口内的读写一致。

## 机制是什么

### 实时读的判定入口

`InternalEngine.get(Get get, ...)` 是入口。它先拿 `readLock`，`ensureOpen()` 后看 `get.realtime()`：为真走实时分支——在 `versionMap.acquireLock(get.uid().bytes())` 保护的键锁内调 `getVersionFromMap` 查版本表；为假则跳过，直接用 `SearcherScope.EXTERNAL` 走 `getFromSearcher`。实时分支命中后有四条判定：版本值是删除就返回 `GetResult.NOT_EXISTS`；`versionType.isVersionConflictForReads` 判版本冲突抛 `VersionConflictEngineException`；若请求带 `ifSeqNo` / `ifPrimaryTerm`，与版本值的 seqNo/term 比对抛冲突；若 `get.isReadFromTranslog()` 且版本值有 location，就 `translogManager.readOperation` 读出操作，用 `TranslogLeafReader` 包成一个只读 reader 返回 `GetResult`，并把 `fromTranslog` 标记为 true。若位置为 null（可能已因批量追加尚未落定），就设 `trackTranslogLocation` 让写入路径回填，最后 `refreshIfNeeded("realtime_get", seqNo)`——把这次读所需的最小 seqno 记给 refresh 决策。

### 版本表的位置

`LiveVersionMap` 是 `InternalEngine` 的 `protected final` 成员，构造期即 new 出来，并作为 listener 注册进 `internalReaderManager`（`internalReaderManager.addListener(versionMap)`）。这层注册是双表交接的起点：每次 refresh 前后，`beforeRefresh` / `afterRefresh` 会被 reader 管理器调用，版本表借此把当前表冻结成 old、建新 current，再在刷新完成后丢弃 old。版本表同时实现 `Accountable`，`ramBytesUsed()` 把 current 表的字节与墓碑字节加起来，纳入引擎的内存统计——所以它是被计量的一份真实内存开销，不是免费索引。

### 写入侧如何填表

索引操作在拿住 id 键锁后走 `versionMap.maybePutIndexUnderLock(uid, version)`；删除走 `putDeleteUnderLock`，它把 `DeleteVersionValue` 放进 `tombstones` 并从 current 表移除该 id。版本值类型有两 Branch：`IndexVersionValue` 携带 version / seqno / primaryTerm 与 `Translog.Location`（或尚未落定的 `PendingLocation`，`getLocation()` 会强制所在批次同步追加后才返回），`DeleteVersionValue` 额外带删除时间 `time` 用于墓碑清理。这两个类都继承 `VersionValue`，后者提供 `isDelete()` 与 `getLocation()` 的统一访问口，读路径不必区分具体类型。

### unsafe 优化：自动 id 场景跳过填表

源码有一段很长的注释解释"safe / unsafe"模式：像指标采集这类场景常用自动生成的 id，文档之间不可能重复，此时不必为每个 id 都往版本表里写一条记录，否则海量小文档会把内存压爆。若当前表处于 unsafe 模式，`maybePutIndexUnderLock` 只做一件事——摘掉该 id 的旧墓碑、把 current 标记为 unsafe，并把记录写进仅在断言开启时维护的 `unsafeKeysMap`，不进真正的版本表。一旦来了需要安全访问的写（例如显式版本冲突检查），`getVersionFromMap` 发现 `versionMap.isUnsafe()` 为真，就在 synchronized 块里 `refresh("unsafe_version_map", INTERNAL, true)` 并 `enforceSafeAccess()`，后续写才开始真正填表。这个优化用"按 id 串行化"的既有保证换来了大幅省内存，是这一页最值得记住的取舍。

### refresh 期间的读写不中断

`Maps` 内部有 current 与 old 两张 `VersionLookup`，还有一个 `needsSafeAccess` / `previousMapsNeededSafeAccess` 标志对。`beforeRefresh` 调 `buildTransitionMap()`：新建空 current，把旧 current 变成 old，并依 `shouldInheritSafeAccess()` 决定是否继承安全模式——若表还没见过任何操作且上一代需要安全访问，就维持它。刷新期间的新写进新 current，而 `getUnderLock` 先查 current、再查 old、最后查 tombstones，三处都不命中才返回 null。`afterRefresh` 调 `invalidateOldMap()` 把 old 置空——此时这些操作已经通过新打开的 reader 可见，不必再靠 old 表兜底。整个过程无需阻塞读，靠的正是"current 优先、old 兜底"的双表结构。

## 数据结构长什么样

### VersionLookup 与 Maps 的两层

`VersionLookup` 是一层薄包装，核心是 `Map<BytesRef, VersionValue> map`、`AtomicLong ramBytesUsed`、`boolean unsafe` 与 `AtomicLong minDeleteTimestamp`。`Maps` 则把两个 `VersionLookup` 配成一对：`current` 接收所有新写，`old` 只在 refresh 窗口里兜底读。`Maps()` 默认构造把 old 设为 `VersionLookup.EMPTY`——`old != EMPTY` 时才需要在删除时同步从 old 里也移除，避免读到陈旧值。这个"多数时候 old 是空表"的细节让常规删除路径省掉一次查表。

### 键锁的粒度与断言

`keyedLock` 是 `KeyedLock<BytesRef>`，粒度是单个文档 id 而非整张表。同一 id 的索引、删除、墓碑清理串行化，不同 id 之间可以并进并发——这是版本表能在高吞吐写入下成立的关键。`acquireLock(uid)` 返回一个 `Releasable`，调用方用 try-with-resources 持有；所有 `*UnderLock` 方法开头都 `assert assertKeyedLockHeldByCurrentThread(uid)`，开发期若发现调用方漏锁立刻暴露。`pruneTombstones` 用 `tryAcquire` 而非阻塞获取，是因为它可能在引擎锁内被调用，阻塞拿锁有死锁风险——拿不到就跳过，下次检查再试。这个"按 id 隔离 + 断言守护 + 尽力而为"的组合，让版本表在高并发下既安全又不成为全局瓶颈。

### 内存记账的常量

`BASE_BYTES_PER_BYTESREF` 由 `RamUsageEstimator.shallowSizeOfInstance(BytesRef.class)` + `NUM_BYTES_ARRAY_HEADER` + 3 字节（8 字节对齐下平均 3 字节浪费）算出；`BASE_BYTES_PER_CHM_ENTRY` 用与 Maps 相同的并发 Map 实现测一个 entry 的浅层大小，再加两个引用大小（假设 50% 装载率）。`Maps.put` 每次写入算 `BASE_BYTES_PER_CHM_ENTRY + version.ramBytesUsed() + uidRAMBytesUsed`，并扣掉被替换值的字节；`putTombstone` 对墓碑做类似记账到 `ramBytesUsedTombstones`。这套细粒度记账让 `ramBytesUsed()` 能准确反映"refresh 能释放多少"（`ramBytesUsedForRefresh()` 只返回 current 的字节，不含墓碑）。

### 墓碑的生命周期

删除不会简单地从内存里消失。`putDeleteUnderLock` 把 `DeleteVersionValue` 放进 `tombstones`，并更新 current 的 `minDeleteTimestamp` 为当前表活跃期间删除操作的最小时间戳。`canRemoveTombstone` 要三条同时成立：`time < maxTimestampToPrune`（够老）、`seqNo <= maxSeqNoToPrune`（seqno 足够安全）、`versionValue.time < maps.getMinDeleteTimestamp()`（不在当前表追踪范围内）。`pruneTombstones` 遍历墓碑，先用无锁的粗判筛掉不可清的，再 `keyedLock.tryAcquire(uid)` 拿键锁——用 tryAcquire 是因为这是尽力而为的清理，且可能在引擎锁内被调用，阻塞拿锁会死锁。拿到后重读墓碑再判一次，防止遍历期间被并发更新。墓碑与 gc_deletes 的关系由此落地：删除记录保留足够久，才能让晚到的读看到"已删除"而不是 resurrect 旧文档。

### 键锁与可见性保证

所有 `*UnderLock` 方法都要求调用方持有 `keyedLock.acquire(uid)`，源码用 `assert assertKeyedLockHeldByCurrentThread(uid)` 断言。注释解释：safe/unsafe 两个标志可以非 volatile，因为"每个 id 读到一个陈旧值是可接受的"——引擎按 id 串行化写操作，map 引用本身的 volatile 读提供了 happens-before 保证。这是一个很细的并发设计：用按 id 的锁换取标志位不必 volatile 的自由度，在高频写入路径上省下缓存一致性开销。

<figure class="wiki-viz" data-viz="os-vermap-read-flow" data-kind="flow-chart" data-title="实时读先查版本表的路径细节"></figure>

## 怎么实现的

### 一次实时 get 的完整判定顺序

`InternalEngine.get` 在实时分支里先拿键锁读版本表，然后在锁外依次处理四种结果。若版本值存在且非删除，先做版本冲突判定（`versionType.isVersionConflictForReads`），再做 `ifSeqNo` / `ifPrimaryTerm` 精确匹配。若 `isReadFromTranslog()` 为真且 location 非空，`translogManager.readOperation(location)` 读到 `Translog.Index`，构造 `TranslogLeafReader` 与 `Engine.Searcher`，返回一个 `GetResult`，其 `fromTranslog` 为 true——这正是客户端看到 `_get` 命中未 refresh 文档的那条路径。若 location 为 null（批量追加尚未定址），就设 `trackTranslogLocation = true`，让后续写操作把这个 id 的位置回填进版本值。最后无论哪种情况，都调 `refreshIfNeeded("realtime_get", versionValue.seqNo)`，把这次读看到的 seqno 登记给 refresh 决策，供后续是否需要 refresh 的判断使用。

### 版本查不到时的退回路径

若版本表三处（current / old / tombstones）都没命中，`versionValue` 为 null，实时分支不做任何特殊动作，直接设 `scope = SearcherScope.INTERNAL` 并调 `getFromSearcher`。非实时分支则设 `scope = SearcherScope.EXTERNAL`——两者差别在于 reader 的来源：INTERNAL 是引擎内部维护的 reader（可能已 refresh 但还没对外发布），EXTERNAL 是显式 refresh 后暴露的快照。也就是说，实时读即使版本表没命中，也比非实时读多一次"用内部 reader 找"的机会。这个细节常被忽略：实时读不是"查版本表"一条路，而是"先查表、再查内部 reader"两条路叠加。

### 从 unsafe 切到 safe 的强制刷新

`getVersionFromMap` 开头检查 `versionMap.isUnsafe()`：若为真，进入 synchronized，重查一次后 `refresh("unsafe_version_map", SearcherScope.INTERNAL, true)`（第三个参数 force=true），再 `enforceSafeAccess()` 把 current 的 `needsSafeAccess` 置 true。这次强制 refresh 的意义在于：此前被跳过的写已经刷进 reader，所以之后即使版本表没有它们的记录，也能从 reader 里查到；从此刻起所有写都开始填表。双重检查（synchronized 外一次、内一次）避免并发读者重复触发 refresh——只有一个线程会真正执行，其余等锁进来看到已是 safe 就直接返回。这是"惰性升级"的经典写法：默认走省内存的 unsafe 路，只有真的需要按 id 精确读时才付一次 refresh 的代价升级到 safe。

### unsafeKeysMap 的断言用途

`unsafeKeysMap` 是第二张 `Maps`，注释写明"只在断言开启时维护"，接收所有被主表跳过的 unsafe 写。`getVersionForAssert` 先查主表，没命中再查它，供引擎内部断言使用——例如在校验"实时读结果与版本表一致"的测试或开发期断言里，用这张影子表补全视野。生产环境断言关闭时它只是一张空表，不占内存。这个设计让 unsafe 优化在未开启断言时零成本，而在开发期仍可被验证——是"用测试专用影子结构保护激进优化"的样本。

### refresh 交接与读的一致性

`beforeRefresh` 在 reader 重开之前把新写导向新 current，old 承接之前的 current；读请求在键锁内按 current → old → tombstones 顺序查，所以 refresh 期间无论新写落到哪张表都能命中。`afterRefresh` 丢掉 old 的前提是"这些操作已通过新 reader 可见"——即便 `didRefresh=false`（Lucene 检测无变化没开新 reader），old 里的条目也只是已被上一次 reader 覆盖，丢掉依然安全。注释特别说明：他们在 Lucene 真正 flush 之前稍早地换表，因此并发写可能往 old 里塞进"其实已反映在旧 reader"的条目，但这不影响正确性。这套交接让实时读不需要暂停写或读，也没有"refresh 瞬间查不到刚写文档"的窗口。

## 一次操作里数据怎么变

跟踪一条显式 id 文档的实时读写。索引 `orders`，写入 `_doc/1`，版本 1，seqno=100，primaryTerm=2。

写入开始时，`InternalEngine.index` 拿 `versionMap.acquireLock(uid="1")`。版本表当前处于 safe 模式（因为之前有过一次按版本的更新检查），`maybePutIndexUnderLock` 把 `IndexVersionValue(version=1, seqNo=100, term=2)` 写进 current 表，并清掉该 id 可能存在的墓碑。文档同时进 `documentIndexWriter` 累加器，translog 追加一条 `Translog.Index`，拿到 `Location(gen=5, offset=1200)`，`IndexVersionValue.getLocation()` 把位置记进版本值。此刻尚未 refresh，搜索查不到这条文档。

紧接着客户端发 `GET /orders/_doc/1`（默认 realtime=true）。`InternalEngine.get` 拿读锁后走实时分支，`acquireLock("1")` 内 `getVersionFromMap` 查表：current 命中，拿到 `IndexVersionValue`。锁外判定：非删除；请求没带版本条件；`isReadFromTranslog()` 为真且 location 非空，于是 `translogManager.readOperation(Location(5,1200))` 取出 `Translog.Index`，包成 `TranslogLeafReader` 与 `Engine.Searcher`，返回 `GetResult(fromTranslog=true)`。客户端拿到文档字段，整个过程没有 refresh——这就是"写完就能读"。

现在假设同一分片是自动 id 写入（例如指标采集），当前表处于 unsafe 模式。一条新文档写进来，`maybePutIndexUnderLock` 不往 current 填记录，只把 current 标记 `unsafe` 并清墓碑。随后有个请求带 `ifSeqNo=100` 读这个 id：`getVersionFromMap` 发现 `isUnsafe()` 为真，synchronized 内 `refresh("unsafe_version_map", INTERNAL, true)` 强制刷一次，把此前跳过记录的文档刷进 reader；再 `enforceSafeAccess()`。之后这条读在版本表里查不到对应 id（因为它被跳过了），退回 `getFromSearcher` 用内部 reader 查——文档已在 reader 里，命中返回。从这一刻起，后续写都填表，下一次同样的按 id 读就能走版本表快路径。

再看删除。客户端 `DELETE /orders/_doc/1`，`putDeleteUnderLock` 把 `DeleteVersionValue(time=now, seqNo=101, term=2)` 放进 `tombstones`，并从 current 移除 id=1。此时实时 get：`getUnderLock` 先查 current（无）、old（无）、tombstones（命中删除值），`isDelete()` 为真，直接返回 `GetResult.NOT_EXISTS`——尽管那个文档还在段文件里、还没被合并清除。墓碑会一直留到 `gc_deletes` 窗口过期且 seqno 安全，才由 `pruneTombstones` 在键锁下清除；在那之前，晚到的读始终看到"已删除"，不会把段里的旧版本 resurrect 出来。

最后看 refresh 窗口。假设一次 refresh 正在进行：写入在 `beforeRefresh` 之后落到新 current，读请求在键锁内查新 current 命中；若写入发生在 `beforeRefresh` 之前，它落在 old 里，读请求查 current 不中、查 old 命中。`afterRefresh` 之后 old 被置空，但这批文档已经在新 reader 里可见，退回 `getFromSearcher` 也能查到。三个阶段都不存在"查不到刚写文档"的瞬间——双表交接的价值正在于此。

<figure class="wiki-viz" data-viz="os-vermap-read-diff" data-kind="state-diff" data-title="有无版本表时读到的数据变化"></figure>

## 关键取舍

第一组取舍是**按 id 精确读 vs 批量可见**。搜索要的是"一批文档在某个时刻整体可见"，靠 refresh 换 reader 实现，代价是延迟；实时 get 只要"某一条 id 的最新状态"，用内存版本表 + translog 定点读取实现，几乎零延迟。OpenSearch 没有让两者共用一条路径，而是承认这是两种不同的可见性语义——这正是实时读能绕开 refresh 的根本原因。

第二组取舍是**实时性 vs 内存开销**。safe 模式下每个 id 一条版本记录，加上墓碑与双表交接，内存成本不低（引擎的 `ramBytesUsed` 专门计量它）。unsafe 优化为自动 id 场景砍掉这份开销，代价是第一次需要安全访问时要强制 refresh 升级。这个取舍把"海量小文档灌库"与"按 id 精确读"两类负载分开对待，避免为前者支付后者的成本。

第三组取舍是**墓碑保留 vs 立即清理**。删除后保留墓碑到 gc_deletes 过期，让晚到的读看到删除状态，代价是内存与段内删除标记都要多留一段时间。`pruneTombstones` 的三条件判定和 tryAcquire 的尽力而为策略，把"不能误删"放在"及时回收"之前——正确性优先于空间效率。

第四组取舍是**双表交接 vs 加锁阻塞**。refresh 窗口不阻塞读写，靠 current + old 两张表叠加实现，代价是查询要查两处、内存里短暂存在两份。若改用读写锁，实现简单但 refresh 期间要么等读、要么读到不一致。OpenSearch 选了前者——在高 refresh 频率的集群里，不阻塞的收益远大于多查一次 Map 的成本。

## 边界与常见误解

- **以为实时读等于读内存 buffer**：不是。版本表只存版本与位置，文档内容从 translog 读（`TranslogLeafReader`），或从内部 reader 读。buffer 里的累加索引本身不直接服务 `_get`。

- **以为版本表命中就一定来自 translog**：不一定。若版本值没有 location（例如批量追加尚未定址），`trackTranslogLocation` 会被设置，读走 `getFromSearcher`；location 也可能因 translog 代已回收而 `readOperation` 返回 null。

- **以为 `realtime=true` 会触发 refresh**：通常不会。它只查版本表并用内部 reader；只有 unsafe 升级那条路径会 `refresh("unsafe_version_map", INTERNAL, true)` 强制刷一次，那是为了让跳过记录的文档可见。

- **以为删除后实时读还能从段里读到旧值**：不会。`tombstones` 里的 `DeleteVersionValue` 让 `getUnderLock` 命中后返回 `NOT_EXISTS`，直到墓碑被安全清理。

- **以为 refresh 瞬间会有"查不到刚写文档"的窗口**：不会。current → old → tombstones 三处顺序查，加上写入在键锁内填表，refresh 前后写的文档总有一处可查。

- **以为 unsafe 模式下所有写都不记版本**：删除是个例外。`putDeleteUnderLock` 始终写墓碑，因为若删除被跳过，之后读会 resurrect 旧文档。跳过只针对索引操作。

- **以为 `fromTranslog=true` 意味着文档没进段**：只意味着这次读的内容来自 translog 操作。文档可能既在段里也在 translog 里，实时读优先从 translog 拿最新那份。

## 源码落点

- `server/src/main/java/org/opensearch/index/engine/LiveVersionMap.java`：`Maps` 的 current/old 双表、`beforeRefresh` / `afterRefresh` 交接、`getUnderLock` 三处查、墓碑与 unsafe 优化。
- `server/src/main/java/org/opensearch/index/engine/InternalEngine.java`：`get()` 的实时分支、`getVersionFromMap` 的 unsafe 升级、`versionMap` 成员与 reader listener 注册。
- `server/src/main/java/org/opensearch/index/engine/VersionValue.java`：`isDelete()` / `getLocation()` 的统一访问口。
- `server/src/main/java/org/opensearch/index/engine/IndexVersionValue.java`：`PendingLocation` 与 `getLocation()` 的强制落定。
- `server/src/main/java/org/opensearch/index/engine/DeleteVersionValue.java`：删除版本值与删除时间。
- `server/src/main/java/org/opensearch/index/engine/TranslogLeafReader.java`：把 translog 操作包装成只读 reader。
- `server/src/main/java/org/opensearch/index/engine/Engine.java`：`Get` / `GetResult` 与 `fromTranslog` 标记。

## 参考

- [OpenSearch 官方文档：Get API 与实时性](https://docs.opensearch.org/latest/api-reference/document-apis/get-documents/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)
- [Apache Lucene：近实时搜索与 reader 管理](https://lucene.apache.org/core/)

## 与主核 / AI 的关系

VersionMap 与实时读体现的是"按 id 点查"与"批量搜索"两种可见性语义的分野，这在主核 `engine/db/` 里也有对应：主核的 MVCC 快照读对事务内所有记录给出一致视图，点查与范围查走同一套快照机制；OpenSearch 则为点查单独开了一条内存版本表 + translog 定点读取的捷径，因为它知道"按 id 读"只需要最新一条，不需要整体一致性。这种"按查询类型分路径"的做法在检索系统里很常见——搜索要的是 recall 与批量可见，点查要的是最新与低延迟，硬塞进一条路径只会让两边都别扭。

unsafe 优化尤其值得 agent 工程借鉴：它为"自动 id、文档不可能重复"这一可证明的前提，砍掉了整张版本表的内存开销，只在真的需要安全访问时用一次强制 refresh 升级。这与"先证明前提、再做激进优化"的思路一致——优化不是普适的，而是绑定场景假设的；当假设被打破（出现了需要版本冲突检查的写），系统能自动、惰性、一次性地升级到安全模式，而不是一开始就为最坏情况付费。对 AI 向量检索来说，版本表也解释了另一件事：向量写入后按 id 读能立刻拿到（走版本表 + translog），但 kNN 搜索查不到（段还没 refresh）——同一个文档"读得到却搜不到"，不是 bug，而是两条可见性路径的正常表现。
