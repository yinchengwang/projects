---
project: elasticsearch
feature: version-map-realtime-get
title: VersionMap 与实时读：内存版本表让刚写入的文档立刻可读
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/engine/LiveVersionMap.java
    symbols: [LiveVersionMap, VersionLookup, Maps, tombstones, beforeRefresh, afterRefresh, getUnderLock, getForWriteUnderLock, maybePutIndexUnderLock, putIndexUnderLock, putDeleteUnderLock, pruneTombstones, acquireLock, enforceSafeAccess, isUnsafeForGets]
  - path: server/src/main/java/org/elasticsearch/index/engine/VersionValue.java
    symbols: [VersionValue, version, seqNo, term, isDelete, getOperationLocation]
  - path: server/src/main/java/org/elasticsearch/index/engine/IndexVersionValue.java
    symbols: [IndexVersionValue, operationLocation, getOperationLocation]
  - path: server/src/main/java/org/elasticsearch/index/engine/DeleteVersionValue.java
    symbols: [DeleteVersionValue]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [get, getVersionForRead, getVersionForWrite, realtimeGetUnderLock, isDocumentInLiveVersionMap, getFromSearcher, refreshIfNeeded, versionMap]
---

# VersionMap 与实时读：内存版本表让刚写入的文档立刻可读

## 先讲个场景

写一条文档到 Elasticsearch，返回成功，立刻用 GET 按 id 取回——明明还没有 refresh，文档却读得到。这件事看起来违反直觉：refresh 才把内存缓冲变成可搜索的段，没 refresh 之前搜索搜不到，为什么按 id 读却可以？答案就在 `InternalEngine.get` 的 realtime 分支里。它不先查搜索器，而是先拿 `versionMap` 查这个文档 id 的最新版本；查到版本就顺着版本里记的位置去 translog 把原文读回来，或者触发一次针对内部搜索器的读取。这张活在内存里的版本表 `LiveVersionMap` 把文档 id 映射到它最新的版本与位置，是"近实时"里"实时"那一半的真正支撑。搜索要等段，按 id 读不需要——因为版本表在写入的那一刻就同步更新了。理解这张表怎么组织、怎么在读的时候被锁保护、怎么跨 refresh 保持正确，就理解了 GET 为什么能在段还没落盘时把文档读回来，也理解了为什么一次"实时读"在某些条件下会反过来触发一次 refresh。

<figure class="wiki-viz" data-viz="es-vmap-struct" data-kind="struct-layout" data-title="LiveVersionMap 按文档 id 的版本映射布局"></figure>

## 一句话职责

VersionMap 的职责是：在内存中维护"文档 id → 最新版本与位置"的映射，让按 id 的实时读在段尚未可见时也能定位并取回文档，同时为写入的版本冲突判定提供最新版本依据。

## 机制是什么

### 一张映射两种用途

`LiveVersionMap` 的类注释只有一句："Maps a document id to the latest version of this document."它同时服务两条路径：写路径用最新版本做冲突判定（`getVersionForWrite`），读路径用最新版本定位文档（`getVersionForRead`）。两条路径拿到的 `VersionValue` 是同一种对象，但语义不同——写关心的是 version、seqNo、term 能否通过乐观并发检查，读关心的是这个 id 是否被删除、以及能不能从 translog 位置取回原文。同一张表两种读法，是本机制最核心的设计取舍。

### 版本值携带的三个维度

`VersionValue` 抽象基类持有三个 `final long` 字段：`version`（兼容旧版本的内部版本号）、`seqNo`（最后一次修改这个 uid 的操作序号）、`term`（该操作的主 term）。它还提供 `isDelete()` 默认返回 false、`getOperationLocation()` 默认返回 null 两个可覆写方法。两个子类分工明确：`IndexVersionValue` 携带一个 `Translog.OperationLocation` 并记录 `isDelete()` 为 false，`DeleteVersionValue` 在版本之上多记一个删除时间戳 `time` 用于墓碑过期。读路径正是靠 `getOperationLocation()` 拿到 translog 里的具体位置，才跳过了对段的等待。

### 按 id 加锁保证可见性

`LiveVersionMap` 持有一个 `KeyedLock<BytesRef>` 类型的 `keyedLock`。所有 `*UnderLock` 方法都要求调用方先 `acquireLock(uid)` 拿到该 id 的锁，代码里用 assert 强制校验。注释解释为什么 `VersionLookup.unsafe` 不是 volatile：对同一个 id 的读写都拿同一把 id 锁，写 unsafe 发生在释放锁之前，释放发生在下一次获取之前，于是不可能出现"做过不安全操作却看到 unsafe 为 false"；不同 id 之间互不影响正确性。这是用按 id 的细粒度锁换掉全局锁的典型做法。

### current 与 old 双表跨 refresh

`Maps` 把两张映射打包在一起：`current` 收最近写入，`old` 是 refresh 开始前 `current` 的一份快照。`beforeRefresh` 在 refresh 之前把 `current` 整体挪进 `old` 并建一个空的新 `current`，`afterRefresh` 再把 `old` 作废。这样在 refresh 进行中，读可以先查 `current`、再回退到 `old`——因为不知道 refresh 的精确截止点，把整张表提前挪走能确保 `old` 里的所有文档都已进入 refresh，refresh 后就可以安全丢弃。这套双表切换是"读拿到版本即可信"的前提。

### 墓碑单独存放

删除版本放在独立的 `tombstones` 映射里，而不是只放在 `current`。注释给出了原因：删除之后可能再收到一个 put（外部版本号，或副本收到乱序操作），要拒绝这个 put 就必须记住删除的版本；若删除只记在 `current`，一次 refresh 清空 `current` 后，put 就会错误地成功。`pruneTombstones` 用四个条件同时成立才清理墓碑：时间够老、seqNo 不高于可剪枝上界、不在 `current`/`old` 里、也不在 archive 里。它还用 `tryAcquire` 而不是阻塞拿锁，注释明确记录了 #28714 的死锁场景。

### 安全访问模式与 unsafe 标志

`VersionLookup` 有 `unsafe` 标志：在不需要版本的场景（例如只写日志、自动生成 id、不会重复文档）可以跳过记录版本，`maybePutIndexUnderLock` 在安全模式关闭时只删墓碑并 `markAsUnsafe()`。一旦出现需要版本的读或写，`getVersionForRead`/`getVersionForWrite` 会在 `synchronized (versionMap)` 里做一次内部 searcher 的 refresh，再 `enforceSafeAccess()` 把表切回安全模式。unsafe 因此在"省内存"与"读得准"之间动态切换。

<figure class="wiki-viz" data-viz="es-vmap-read-flow" data-kind="flow-chart" data-title="实时读先查版本表的分流路径"></figure>

## 数据结构长什么样

### VersionLookup：一张表与四个计数器

`VersionLookup` 内部是 `Map<BytesRef, VersionValue>`，`map` 的键是文档 uid。它另有四个伴随状态：`ramBytesUsed`（每次 put/remove 增删估算字节）、`unsafe`（是否跳过记录版本）、`minDeleteTimestamp`（已应用到这张表的最小删除时间戳）、`EMPTY` 静态空表。`put` 会先算新条目字节、减去旧条目字节再 `adjustRamUsage`；`merge` 用于把 unsafe 断言表并入。`mapEntryBytesUsed` 把 BytesRef 的固有开销、键字节数、映射条目开销与值对象开销加在一起，让版本表能作为 `Accountable` 被统计进节点内存。

### Maps：current 与 old 的两张 View

`Maps` 持有 `current`、`old`、`needsSafeAccess`、`previousMapsNeededSafeAccess` 四个字段。`isSafeAccessMode()` 在 `needsSafeAccess || previousMapsNeededSafeAccess` 时为真；`shouldInheritSafeAccess()` 在旧表需要安全访问且新表还没有任何操作时继承该标志。`buildTransitionMap()` 用当前表大小预分配新 current，把旧 current 变成 new old；`invalidateOldMap(archive)` 把 old 交给 archive 后换成空表。`Maps` 的字段刻意不写 volatile——注释说只要对 `maps` 引用的 volatile 读建立 happens-before 就够，不必跨 doc id 维持关系。

### VersionValue 与两个子类

`VersionValue` 是抽象类，三个 final 长整型字段加两个可覆写方法。`IndexVersionValue` 多一个 `final Translog.OperationLocation operationLocation`，`ramBytesUsed()` 把它和 location 里的位置对象一并计入；`getOperationLocation()` 返回它。`DeleteVersionValue` 多一个 `time` 字段，`isDelete()` 返回 true。三种对象在 `toString()` 里都把 version、seqNo、term 拼出来，诊断时一眼可见。

### tombstones 与 ramBytesUsedForTombstones

墓碑映射用 `newConcurrentMapWithAggressiveConcurrency()` 创建，配一个 `AtomicLong ramBytesUsedForTombstones` 单独记账；put/remove 墓碑时按估算字节增减。`clear()` 在分片关闭时清空表，但刻意不清零 `ramBytesUsedForTombstones`——注释说刷新线程可能同时在剪枝墓碑，清零会触发断言，分片反正要关了。

### 断言用的 unsafeKeysMap

除了正式的 `maps`，`LiveVersionMap` 还持有一个 `unsafeKeysMap`，只在开启断言时接收那些因 unsafe 而没写进正规表的版本。`getVersionForWriteForAssert` 先查正规表，查不到再回退到它。这让测试能验证"跳过记录版本"没有改变真正的最新版本判定，属于开发期防护。

### InternalEngine 侧的版本表引用

`InternalEngine` 持有 `private final LiveVersionMap versionMap` 与 `liveVersionMapArchive`，构造期用 `new LiveVersionMap(liveVersionMapArchive)` 建立。`isDocumentInLiveVersionMap(uid)` 拿 id 锁后调 `getVersionForRead`，返回是否非空——这是外部判断一个文档是否还在内存版本表里的入口。`acquireLastIndexCommit` 等路径用 flush 里预埋的 `preCommitSegmentGeneration` 保证 archive 记录的代数正确。

### 内存记账为何要拆成三份

版本表作为 `Accountable` 把占用拆成三块：`maps.ramBytesUsed()`（current 加 old）、`ramBytesUsedForTombstones`（墓碑）与 `ramBytesUsedForArchive()`（归档）。`ramBytesUsedForRefresh()` 只算 current、old 与 archive，代表一次 refresh 能释放多少；`reclaimableRefreshRamBytes()` 在有状态模式只算 current，在无状态模式还要加 archive 可回收部分。这种拆分让运维能分辨"刷新能回收的内存"与"必须 flush 才能回收的内存"——墓碑不随 refresh 清除，正符合它跨刷新保留的语义。

### 条目字节的估算口径

`BASE_BYTES_PER_BYTESREF` 把 BytesRef 对象浅尺寸、byte[] 数组头与平均 3 字节对齐损失加起来；`BASE_BYTES_PER_CHM_ENTRY` 在静态块里用一个真实 ConcurrentHashMap 条目的浅尺寸加两个对象引用估算，假设负载因子 50%。`mapEntryBytesUsed` 把这两者与值的 `ramBytesUsed()` 求和。这不是精确测量而是保守估计，但足以让版本表在节点内存统计里占有一席之地，也保证 put/remove 的增量记账不会变负。

<figure class="wiki-viz" data-viz="es-vmap-get-state" data-kind="state-diff" data-title="有无版本表时实时读的结果差异"></figure>

## 怎么实现的

### 第一步：realtime 标志决定走哪条路

`InternalEngine.get` 在 `get.realtime()` 为真时进入版本表路径，否则用 `acquireSearcher("get", SearcherScope.EXTERNAL, ...)` 从显式 refresh 后的外部快照读。也就是说"实时读"不是默认读法的加强版，而是一条专门的分支，仅在 GET 显式要求 realtime 时启用。

### 第二步：先按 id 拿锁再查版本

在 realtime 分支里，`try (Releasable ignore = versionMap.acquireLock(get.uid()))` 拿该 id 的锁，然后 `version = getVersionForRead(get.uid())`。锁的作用域只覆盖这一小段查表，不会罩住后面的 translog 读。拿锁是 `*UnderLock` 方法正确性的强制前提。

### 第三步：unsafe 时先补一次内部 refresh

`getVersionForRead` 先看 `versionMap.isUnsafeForGets()`。为真时进入 `synchronized (versionMap)`，二次检查后用 `safeGenerationForGets(lastCommittedSegmentInfos.getGeneration())` 判断所有不安全操作是否已在某个已提交代数里：若是，只需把该代数记入 `lastUnsafeSegmentGenerationForGets`；否则 `refreshInternalSearcher(REAL_TIME_GET_REFRESH_SOURCE, true)` 强制刷一次。退出同步块前 `enforceSafeAccess()` 把表切成安全模式。写路径 `getVersionForWrite` 同理，只是 refresh 的 source 换成 `UNSAFE_VERSION_MAP_REFRESH_SOURCE`。

### 第四步：current、old、tombstones 三层回退

`getUnderLock(uid)` 依次查 `getForWriteUnderLock` 返回的 `current`、`old`、`tombstones`，都查不到再回退到 `archive.get(uid)`。注释强调墓碑必须在 archive 之前查——因为 `putDeleteUnderLock` 只清 current 与 old，不清 archive，若先查 archive 就可能把已被删除的文档读成旧值。

### 第五步：删除与版本冲突即时判定

`realtimeGetUnderLock` 拿到版本后：`versionValue.isDelete()` 直接返回 `GetResult.NOT_EXISTS`；`get.versionType().isVersionConflictForReads(...)` 冲突则抛 `VersionConflictEngineException`；`getIfSeqNo`/`getIfPrimaryTerm` 与版本里的 seqNo/term 不符也抛同样的异常。这几步都在读文档正文之前完成，属于"先看版本再决定要不要读"的快速拒绝。

### 第六步：优先从 translog 位置取原文

若 `get.isReadFromTranslog()` 且版本里 `getOperationLocation()` 非空，`translog.readOperation(opLoc.location(), opLoc.rowIndex())` 按位置读一条操作，`getFromTranslog` 把 `Translog.Index` 转成 `GetResult`。`rowIndex >= 0` 解析批量记录中的单行、`-1` 读整条——这让批量写入的单行也能被精确定位。location 为空则把 `trackTranslogLocation` 置 true，下次写入开始记录位置。

### 第七步：回退到内部搜索器

版本表命中但 translog 取不到时，代码把 `getFromSearcherIfNotInTranslog` 置 true，注释列了两种原因：操作已被移出 translog、或当时没记录 translog 位置。这时 `refreshIfNeeded(refreshSource, versionValue.seqNo)` 按需刷新，再 `getFromSearcher(..., SearcherScope.INTERNAL, ...)` 从内部搜索器取。版本表因此不是"绕过 refresh"的捷径，而是"知道该不该 refresh、该去哪儿读"的路由表。

### 第八步：refresh 前后双表切换

`beforeRefresh` 在刷盘前把整张 current 挪成 old、建空 current；期间的新写入落进新 current。`afterRefresh` 把 old 交给 archive 后作废。读在 refresh 中先查 current 再查 old，两边都不丢；一旦 refresh 完成，old 里的文档已经对内部 reader 可见，可以安全丢弃。这套切换让"读到一个版本"与"文档在段里可见"之间没有真空期。

### 第九步：写路径同步更新版本表

`index` 操作通过 `maybePutIndexUnderLock`/`putIndexUnderLock` 在持有 id 锁时写版本、删墓碑；`delete` 通过 `putDeleteUnderLock` 写墓碑、从 current/old 移除版本。`getVersionForWrite` 在 unsafe 时也会补一次内部 refresh 并切安全模式，保证写冲突判定用的是完整版本信息。读写共用同一张表，是"写完立刻读"能成立的根因。

## 一次操作里数据怎么变

跟踪一条 `PUT /idx/_doc/1` 紧接一条 `GET /idx/_doc/1?realtime=true`。

| 步 | 写操作 | 实时读 |
|---|---|---|
| 0 | 解析 uid=1 | 进入 realtime 分支 |
| 1 | 拿 id 锁 | 拿 id 锁 |
| 2 | `putIndexUnderLock` 写入 IndexVersionValue | `getVersionForRead` 三层回退查版本 |
| 3 | 版本含 version/seqNo/term/location | 命中版本，删除检查通过 |
| 4 | 文档还在内存缓冲，段不可搜 | 先按 location 读 translog |
| 5 | 锁释放 | location 为空则 refresh + 内部搜索器 |
| 6 | refresh 时 current→old→作废 | 返回文档，不等待外部 refresh |

### 为什么搜索搜不到但 GET 读得到

搜索走的是外部 reader，只有 refresh 后才更新；GET realtime 走版本表加 translog，写入时版本表就同步了。可见性因此分裂成两个层次：搜索的"段可见"与 GET 的"版本可见"，后者先于前者发生。

### 为什么版本表命中还会触发 refresh

命中只说明"这个 id 最近被改过"，不保证值能从 translog 取回——操作可能已被移出，或当时没记录位置。此时 `refreshIfNeeded` 按 `versionValue.seqNo` 刷一次，让内部 reader 包含该文档，是兜底而非主路径。

### 删除为什么要留墓碑

删除后一次 refresh 清空 current，若不留墓碑，随后到来的旧版本 put 会因为查不到删除版本而成功，等于把已删文档复活。`tombstones` 独立于 current/old，正是为了挡住这条错路。

### unsafe 模式省的是什么

自动生成 id、只追加不更新的场景不需要版本冲突判定，跳过记录版本可省下大量内存；一旦有 GET realtime 或带版本的写进来，就补一次 refresh 并切回安全模式。代价是那一次 refresh，收益是平时的内存占用。

### 按 id 锁而不是全局锁

同一 id 的写与读必须串行，不同 id 可以并行。`KeyedLock<BytesRef>` 让锁粒度落在文档上，`*UnderLock` 方法用 assert 强制调用方持锁；`pruneTombstones` 用 tryAcquire 避免与 refresh 抢锁形成死锁。

### 三个读位置的优先级

一次实时读可能命中三个位置：translog、内部搜索器、外部搜索器。realtime GET 先按版本表的 location 读 translog，读不到走内部搜索器（`SearcherScope.INTERNAL`），非 realtime 的 GET 才用外部搜索器（`SearcherScope.EXTERNAL`）。优先级反映的是"谁更新"：translog 写入最早、内部 refresh 次之、外部 refresh 最晚。版本表把这次读路由到正确的那一层，避免不必要的 refresh。

### GET for update 的特殊性

`getForUpdate` 也走版本表，但用 `getVersionForWrite` 而非 `getVersionForRead`——因为它服务于更新操作，需要为写冲突判定拿到完整版本信息，必要时补一次内部 refresh 并切安全模式。`getFromTranslog` 则是另一条入口，它用 `getVersionForRead` 但把 `getFromSearcher` 参数设为 false，专门从 translog 读。三个入口共用版本表，却各自选择读版本的方式，体现"一张表多种语义"的设计。

## 关键取舍

本章把版本表设计里的三组权衡放在一起：内存与准确、细粒度锁与复杂度、实时读与搜索的可见性分层。它们共同解释了为什么 ES 用一张内存表而不是单纯依赖段。

### 内存占用 vs 读得准

安全模式记录每个 id 的版本，读一定准，但内存随文档数增长；unsafe 模式跳过记录，省内存，却需要一次 refresh 才能恢复准确。ES 把选择做成动态标志，让写多读少的索引默认走省内存路径，需要实时读时再付费。

### 细粒度锁 vs 实现复杂度

按 id 的 `KeyedLock` 提升并发，但要求每个 `*UnderLock` 方法都靠 assert 保证调用方持锁，还引入了 unsafe 标志不 volatile 这类微妙推理。换来的是不同文档互不影响的高并发读写。

### 实时读 vs 段可见

版本表让 GET 先于 refresh 读到文档，但代价是多一条 translog 回退路径与墓碑清理机制。搜索与 GET 的可见性层次不同，是"近实时"一词里"近"与"实时"并存的直接来源。

### 路由表而非缓存

版本表不缓存文档内容，只存版本与位置；正文仍在 translog 或段里。这让它体积小、更新快，也决定了实时读最终仍要去 translog/搜索器取真实数据。

## 边界与常见误解

**误解一：以为实时读等于从内存直接返回文档。** 不是。版本表只存版本与位置，正文要么从 translog 按位置读，要么回退到内部搜索器。

**误解二：以为版本表命中没有 refresh 就不会发生。** 命中后若 translog 取不到操作，会 `refreshIfNeeded` 再读内部搜索器，refresh 仍可能发生。

**误解三：以为删除随着 refresh 就从版本表里消失。** 删除以墓碑形式留在独立的 `tombstones` 映射里，跨 refresh 存在，直到 `pruneTombstones` 的四个条件同时满足才清理。

**误解四：以为 unsafe 表读到的一定是错数据。** 不是错数据，而是"表不完整"；`getVersionForRead` 会先补一次内部 refresh 并切安全模式，之后才查表。

**误解五：以为 `getUnderLock` 查完 current 就够。** 它还要查 old、tombstones，最后回退 archive；漏掉任何一层都可能读到旧值或把已删文档读成存活。

**误解六：以为所有实时读都从 translog 取。** 只有 `get.isReadFromTranslog()` 且版本带 operationLocation 才这样；否则直接走内部搜索器。

**误解七：以为版本表是全局单例。** 每个分片一个 `LiveVersionMap`，由 `InternalEngine` 持有，不同分片互不共享。

**误解八：以为 `isDelete()` 默认的 false 会被所有版本沿用。** `DeleteVersionValue` 覆写了它返回 true，读路径正是靠这个判断返回 NOT_EXISTS。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/engine/LiveVersionMap.java` | `LiveVersionMap` / `Maps` / `VersionLookup` | 按 id 的版本表、双表切换与按 id 锁 |
| `server/src/main/java/org/elasticsearch/index/engine/LiveVersionMap.java` | `getUnderLock` / `putIndexUnderLock` / `putDeleteUnderLock` / `pruneTombstones` | 三层回退读、写入更新与墓碑剪枝 |
| `server/src/main/java/org/elasticsearch/index/engine/VersionValue.java` | `version` / `seqNo` / `term` / `getOperationLocation` | 版本三维与可选 translog 位置 |
| `server/src/main/java/org/elasticsearch/index/engine/IndexVersionValue.java` | `IndexVersionValue` / `operationLocation` | 索引操作携带的 translog 位置 |
| `server/src/main/java/org/elasticsearch/index/engine/DeleteVersionValue.java` | `DeleteVersionValue` | 删除版本与墓碑时间戳 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `get` / `getVersionForRead` / `realtimeGetUnderLock` | 实时读分流、版本判定与 translog 回退 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`LiveVersionMap`、`VersionValue`、`InternalEngine` 的源码出处。
- [Elasticsearch GET API 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/docs-get.html)：realtime 参数的官方说明。
- [Lucene 官方文档](https://lucene.apache.org/core/10_0_0/index.html)：DirectoryReader 与近实时搜索的基础。

## 与主核 / AI 的关系

主核的 MVCC 用快照给每个事务一个一致的读视图，Elasticsearch 用内存版本表给每个文档一个最新版本——两者都在回答"读者看到哪一刻"，但粒度与手段不同。五条可迁移经验：

1. **把最新版本单独成表。** 版本与位置分开存，正文仍在日志/段里，更新快、体积小。
2. **锁粒度落在被改的实体上。** 按 id 加锁让不同文档互不阻塞。
3. **可见性分层要显式。** GET 的版本可见先于搜索的段可见，用路由表把两者连起来。
4. **删除要跨刷新留痕。** 墓碑独立于主表，避免旧版本写复活已删文档。
5. **性能开关要能动态回退。** unsafe 模式省内存，一旦需要准确性就补一次刷新切回安全模式。
