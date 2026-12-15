---
project: elasticsearch
feature: version-map-archive-realtime
title: VersionMap 与实时读（续）：归档表与跨分片实时读的代数屏障
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/engine/LiveVersionMap.java
    symbols: [LiveVersionMap, Maps, VersionLookup, buildTransitionMap, invalidateOldMap, getUnderLock, getForWriteUnderLock, isUnsafeForGets, safeGenerationForGets, pruneTombstones, tombstones, ramBytesUsedForRefresh, reclaimableRefreshRamBytes]
  - path: server/src/main/java/org/elasticsearch/index/engine/LiveVersionMapArchive.java
    symbols: [LiveVersionMapArchive, afterRefresh, NOOP_ARCHIVE, safeGenerationForGets, isUnsafe, get]
  - path: server/src/main/java/org/elasticsearch/index/engine/VersionValue.java
    symbols: [VersionValue, version, seqNo, term, isDelete, getOperationLocation]
  - path: server/src/main/java/org/elasticsearch/index/engine/IndexVersionValue.java
    symbols: [IndexVersionValue, operationLocation, getOperationLocation]
  - path: server/src/main/java/org/elasticsearch/index/engine/DeleteVersionValue.java
    symbols: [DeleteVersionValue]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [get, realtimeGetUnderLock, getVersionForRead, getVersionForWrite, refreshIfNeeded, trackTranslogLocation, getFromTranslog, isDocumentInLiveVersionMap]
  - path: server/src/main/java/org/elasticsearch/action/get/TransportGetFromTranslogAction.java
    symbols: [TransportGetFromTranslogAction, NAME, doExecute, segmentGeneration]
---

# VersionMap 与实时读（续）：归档表与跨分片实时读的代数屏障

## 先讲个场景

上一页讲了按 id 的实时读怎样从内存版本表定位文档，但还有一个更棘手的场景没有覆盖：写入落在可提升为主分片的索引分片上，读请求却可能被路由到另一个只承担搜索的分片。此时搜索分片自己的版本表可能是"不安全"的——它跳过了一部分版本记录，无法判断刚写入的文档是否已对自己可见。如果直接返回"找不到"，用户会看到写完立刻读不到；如果直接等本地 refresh，又可能永远等不到，因为那次写入根本不在这个分片的内存缓冲里。Elasticsearch 的做法是在版本表之外再挂一层归档接口 `LiveVersionMapArchive`：refresh 换下的 old 表不是直接丢弃，而是交给归档保存；当读路径发现版本表不安全时，先问归档"有没有一个已经提交的段代数覆盖了我没记录的操作"，有就把这个代数随响应返回，让搜索分片等到那个代数再本地读。这个"代数屏障"把跨分片的实时读从"靠运气"变成"靠可验证的提交点"。本页沿着这条支线走完：归档表如何接收 old 表、unsafe 标志如何跨 refresh 继承、读路径怎样算出安全代数、以及 translog 位置为何只在需要时才开始记录。

<figure class="wiki-viz" data-viz="es-vmaparc-layout" data-kind="struct-layout" data-title="LiveVersionMap 归档表与 current/old/tombstones 的布局"></figure>

## 一句话职责

归档层的职责是：在 refresh 换下 old 版本表时把它留存下来，让不安全的实时读能找到一个已提交的段代数作为等待屏障，同时让内存占用在确认可见后被回收。

## 机制是什么

### 归档接口把 old 表的生命周期延长

`LiveVersionMapArchive` 是一个很窄的接口：`afterRefresh(old)` 接收换下的 `VersionLookup`，`get(uid)` 按 id 回查，`getMinDeleteTimestamp()` 汇报最老的删除时间戳，另有三个默认方法 `isUnsafe()`、`safeGenerationForGets(lastCommittedGeneration)` 与三组内存记账方法。有状态模式下挂的是 `NOOP_ARCHIVE`，`afterRefresh` 空操作、`get` 永远返回 null，等于没有归档；只有需要跨分片实时读的部署才会给出真正的实现。接口用默认方法把"没有归档"的情形变成零成本，是本机制的第一层取舍。

### 双表切换是归档的数据来源

`LiveVersionMap` 的 `Maps` 把 `current` 与 `old` 打包：`buildTransitionMap()` 在 refresh 前把当前表整体挪成 old、建一个按旧容量预分配的新 current；`invalidateOldMap(archive)` 在 refresh 后先调 `archive.afterRefresh(old)`，再把 old 换成空表。注释解释了为什么必须在 refresh 之前就把整张表挪走：调用方看不到 refresh 的精确截止点，只有前后两个状态，提前挪走才能确保 old 里所有文档都被这次 refresh 覆盖；此后落进新 current 的写入即便也进了段，读回 current 依然正确。归档拿到的因此是"确定已进入本次 refresh 的那一批版本"，不是任意时刻的快照。

### unsafe 标志随表传递

`VersionLookup.unsafe` 表示这一批写入跳过了版本记录。它不是 volatile，而是靠"同一 id 的读写拿同一把 `KeyedLock<BytesRef>`"建立可见性：写 unsafe 发生在释放 id 锁之前，下一次获取发生在释放之后，所以对同一个 id 不可能看到过期值；不同 id 之间的可见性延迟不影响正确性。`Maps.shouldInheritSafeAccess()` 在新 current 还没任何操作时继承上一代Maps的 `previousMapsNeededSafeAccess`，`isSafeAccessMode()` 把本代与上一代标志取或。这样 refresh 前后的两段表拼起来是一条连续的安全状态链，不会出现"refresh 一下就把 unsafe 洗白"的漏洞。

### 安全代数如何回答"我能不能本地读"

`isUnsafeForGets()` 把 current、old 和 archive 三处的 unsafe 标志取或——与只看 current/old 的 `isUnsafe()` 不同，因为它服务于跨分片读。`safeGenerationForGets(lastCommittedGeneration)` 先检查 current/old：只要有一张还 unsafe 就返回 -1；否则把问题交给归档。归档若知道"我没记录的那些操作都已进入某个提交代数"，并且该代数不超过调用方传来的已提交代数上限，就返回这个代数；否则返回 -1。返回的代数不是"数据在哪"，而是"等到哪个提交代数之后才允许在本地读"，这正是屏障的含义。

### 墓碑先于归档查询

`getUnderLock(uid)` 先走 `getForWriteUnderLock`，它依次查 current、old、`tombstones`；三者都没有才回退到 `archive.get(uid)`。顺序不能颠倒：删除操作在 `putDeleteUnderLock` 里只清 current 与 old，不清归档，若先查归档就可能把一个已经删除的文档按旧版本读出来。墓碑单独存放也因为删除必须跨 refresh 留存——一次 refresh 清空 current 后若丢失删除版本，随后到来的旧版本 put 会错误地成功。`pruneTombstones` 要求时间够老、seqNo 不高于可剪枝上界、且既不在 current/old 也不在归档，四个条件同时成立才清理，并用 `tryAcquire` 避免与持 uid 锁触发 refresh 的线程形成死锁。

### 代数屏障与 translog 取值的分工

实时读有两条取值路径：按版本里记录的 translog 位置直接读，或回退到内部搜索器。归档层解决的是后者的"什么时候算可见"，不是前者。`IndexVersionValue.operationLocation` 携带 `Translog.OperationLocation`（位置加 batch 行号）时，`InternalEngine` 用 `translog.readOperation` 精确取回单条操作，此时不需要代数屏障；位置为空时才设置 `trackTranslogLocation`，让后续写入开始记录位置，并在必要时走内部搜索器。两条路径互为兜底，归档只服务于需要等待的那一条。

<figure class="wiki-viz" data-viz="es-vmaparc-route" data-kind="flow-chart" data-title="跨分片实时读中版本表与归档的分流路径"></figure>

## 数据结构长什么样

### LiveVersionMap 的字段全景

`LiveVersionMap` 自身只有几类字段：按 id 的 `keyedLock`、归档引用 `archive`、可变的 `maps`、`unsafeKeysMap`（仅断言期接收跳过记录的版本）、独立的 `tombstones` 映射及 `ramBytesUsedForTombstones` 记账。构造期 `new LiveVersionMap(liveVersionMapArchive)` 把归档注入，有状态引擎传入 `NOOP_ARCHIVE`。`maps` 是 volatile 而 `Maps` 内部字段不是——注释说只要对 `maps` 引用的 volatile 读建立 happens-before 就够，不必跨文档 id 维持关系。

### VersionLookup 的双表与四类状态

`VersionLookup` 内部是 `Map<BytesRef, VersionValue>`，键是文档 uid；伴随状态有 `ramBytesUsed`（put/remove 增量记账）、`unsafe`、`minDeleteTimestamp`（已应用到这张表的最小删除时间戳）与静态空表 `EMPTY`。`merge` 把另一张表并进来并按旧条目大小修正记账，`updateMinDeletedTimestamp` 用 `Math::min` 累积。`minDeleteTimestamp` 的作用是判断墓碑指向的版本是否已经在 Lucene 里生效——没生效的墓碑不能删，否则 Lucene 里还留着旧文档而版本信息已清空。

### Maps 的四字段与切换方法

`Maps` 持有 `current`、`old`、`needsSafeAccess`、`previousMapsNeededSafeAccess`。`buildTransitionMap()` 造新 current 时用 `current.size()` 预分配，避免 refresh 期间反复扩容；`invalidateOldMapForAssert()` 是断言表的专用版本，不通知归档；`put`/`remove` 都只写 current，`remove` 在 old 非空时额外清 old，保证 refresh 中不读到过期值。字段不 volatile 的理由与 unsafe 相同：跨 id 不需要 happens-before。

### 归档接口的默认实现

`LiveVersionMapArchive.NOOP_ARCHIVE` 是单例匿名实现：`afterRefresh` 空、`get` 返回 null、`getMinDeleteTimestamp` 返回 `Long.MAX_VALUE`；三个默认方法分别给出 false、-1、0。这个实现让有状态路径完全不感知归档开销——切换时调一次空方法，回查永远 miss，内存记账为零。真正需要跨分片读的实现才会在 `afterRefresh` 里保留 old 的内容，并在确认搜索分片已看到对应代数后释放。

### 版本值与操作位置

`VersionValue` 抽象基类持有三个 final long：`version`（兼容旧协议的内部版本）、`seqNo`、`term`，并提供默认返回 false 的 `isDelete()` 与默认返回 null 的 `getOperationLocation()`。`IndexVersionValue` 多一个 `Translog.OperationLocation operationLocation`，`DeleteVersionValue` 多一个删除时间戳 `time` 并覆写 `isDelete()`。归档里保存的是这些版本对象本身，因此读回时能直接拿到 seqNo 做代数比较，不需要重新解析文档。

### 内存的三份账本

`ramBytesUsed()` 把 `maps.ramBytesUsed()`（current+old）、`ramBytesUsedForTombstones` 与 `ramBytesUsedForArchive()` 相加；`ramBytesUsedForRefresh()` 只算 current/old 与归档，代表一次 refresh 能释放多少；`reclaimableRefreshRamBytes()` 在无归档时只算 current，有归档时还要加上归档中可回收部分。`getRefreshingBytes()` 在无归档时读 old 的字节数，有归档时读归档的 refreshing 部分。这几份账本让运维能区分"刷新能回收"与"必须 flush 加一次不可提升分片 refresh 才能回收"的内存，正对应归档生命周期的两段。

### 跨分片读取的响应载荷

`TransportGetFromTranslogAction.Response` 带三个字段：`getResult`、`primaryTerm`、`segmentGeneration`。响应注释说明，`segmentGeneration` 只在结果为 null 且有 unsafe→safe 切换时才是有效值；结果非空意味着写入分片直接给出了答案，搜索分片无需等待。请求动作名 `indices:data/read/get_from_translog` 走 GET 线程池，`doExecute` 里断言分片可提升为主、请求 realtime 为真，然后把结果或等待代数一起回给调用方。

<figure class="wiki-viz" data-viz="es-vmaparc-get-state" data-kind="state-diff" data-title="有归档屏障与无屏障时搜索分片读到的结果差异"></figure>

## 怎么实现的

### 第一步：写入切到安全模式

写路径 `index` 操作在持 id 锁时调 `maybePutIndexUnderLock`：若 `isSafeAccessMode()` 为真就正常写版本，否则只删墓碑、把 current 标 unsafe 并写断言表。一旦有带版本写或实时读进来，`getVersionForWrite` 发现 `isUnsafe()` 就进 synchronized 块，二次确认后 `refreshInternalSearcher(UNSAFE_VERSION_MAP_REFRESH_SOURCE, true)`，再 `enforceSafeAccess()`。跨分片读的链条从这里起步：不安全状态必须被显式收敛，不能靠后续 refresh 偶然洗掉。

### 第二步：refresh 把 old 交给归档

`beforeRefresh()` 调 `maps = maps.buildTransitionMap()`，整张 current 变成 old；`afterRefresh(didRefresh)` 调 `maps = maps.invalidateOldMap(archive)`。注意即使 `didRefresh` 为 false——Lucene 因无变化没有真的开新 reader——old 也可能非空，因为 current 是在 refresh 之前就新建的，期间的写入都记在新 current 里。归档在这种情况下仍会收到一张 old 表，由它自己决定保留还是丢弃。

### 第三步：实时读先判不安全

`getVersionForRead(id)` 先看 `versionMap.isUnsafeForGets()`。为真时进 synchronized 二次检查，调 `safeGenerationForGets(lastCommittedSegmentInfos.getGeneration())`：返回 -1 说明没有已提交代数能覆盖缺失的版本记录，只能 `refreshInternalSearcher(REAL_TIME_GET_REFRESH_SOURCE, true)` 强制刷一次；返回非 -1 则把该代数记入 `lastUnsafeSegmentGenerationForGets`。退出同步块前 `enforceSafeAccess()`，之后才 `versionMap.getUnderLock(id)`。

### 第四步：有提交代数就不必等本地刷新

源码注释强调：unsafe 操作已经包含在一个已提交代数里时，"什么都不用 refresh 或 flush，GET 只需等那个代数"。这一步是屏障的核心价值——它把"Refresh 一次以确保可见"替换成"确认可见的提交点并等待"，对搜索分片尤其重要，因为它手里根本没有那些写入，刷多少次本地 refresh 都无济于事。

### 第五步：写入分片优先从 translog 取值

`InternalEngine.get` 在 realtime 分支拿 id 锁调 `getVersionForRead`，再进 `realtimeGetUnderLock`。若版本非删除且没有版本冲突，且 `get.isReadFromTranslog()` 为真、版本带 `operationLocation`，就 `translog.readOperation(location, rowIndex)` 取一条操作，交给 `getFromTranslog` 用 `TranslogDirectoryReader` 包成内存 reader 做 GET。位置为空则设 `trackTranslogLocation`，让写入开始记录位置；这是"按需开启"的记录策略，避免平时为每条写入保存位置。

### 第六步：位置不可用时回退并按需刷新

注释列出两种必须回退的原因：操作已被移出 translog，或当时没记录位置。此时 `getFromSearcherIfNotInTranslog` 置 true，`refreshIfNeeded(refreshSource, versionValue.seqNo)` 按 seqNo 确保内部 reader 包含该文档，再 `getFromSearcher(..., SearcherScope.INTERNAL, ...)` 取值。归档与代数屏障并不替代这条兜底，而是让跨分片场景知道该等多久。

### 第七步：跨分片读把代数交给搜索分片

`TransportGetFromTranslogAction.doExecute` 在写入分片执行 realtime get。结果为 null 时取 `engine.getLastUnsafeSegmentGenerationForGets()` 填进响应的 `segmentGeneration`，搜索分片据此等待对应提交代数后再本地读；结果非空时该字段为 -1。响应同时带 `primaryTerm`，让调用方校验分片身份是否仍有效。`getResult == null` 的含义不是"文档不存在"，而是"请按代数等待后重试"。

### 第八步：内存回收与屏障解耦

归档表不会在 refresh 后立刻释放。`reclaimableRefreshRamBytes()` 在有归档时把归档中"需要一次不可提升分片 refresh 才能回收"的部分算进来；只有搜索分片确认看到对应代数，归档才会释放对应条目。这让"实时读的正确性"与"内存何时回收"由同一个代数事实驱动，不需要另设超时或猜测定时。

## 一次操作里数据怎么变

跟踪一次"写入分片收到 PUT、搜索分片收到 realtime GET"的往返。

| 步 | 写入分片 | 搜索分片 / 归档 |
|---|---|---|
| 0 | 文档写入内存缓冲与 translog | — |
| 1 | 版本表若为 unsafe，补一次内部 refresh 并切安全 | — |
| 2 | 版本值写入 current，携带 seqNo/term/位置 | — |
| 3 | refresh 把 current 挪成 old | 归档收到 old 表 |
| 4 | refresh 后 old 作废 | 归档记住这批 id 的版本 |
| 5 | GET 命中版本，按位置读 translog | — |
| 6 | 读不到时返回 null 与安全代数 | 等该代数后本地读 |
| 7 | 确认可见后归档释放对应条目 | 内存回落 |

### 为什么 old 表要提前换出

refresh 只能看到前后状态，不知道精确截止点。提前把整张 current 挪成 old，能保证 old 里的每个版本都在本次 refresh 里；此后落进新 current 的写入即便也进了段，仍按 current 读，不会丢。若等 refresh 完成再切，就无法判断哪些版本赶上了这次 refresh。

### 为什么 isUnsafeForGets 要包含归档

写路径只关心当前分片上的操作，所以 `isUnsafe()` 只看 current/old。读路径可能被路由到别的分片，归档里保存的旧表可能携带未确认的安全状态。漏掉归档会让跨分片读误以为已经安全，从而跳过等待。

### 为什么结果为空要带代数而不是报错

报错会打断正常的实时读语义；返回"等待代数"则把不确定性变成一个可验证的条件。搜索分片等到该提交代数后本地读，既不需要访问写入分片，也不会因等待过久影响吞吐。

### 为什么 translog 位置按需记录

保存每条操作的 translog 位置会增加版本值体积与写入开销，而大多数索引并不需要实时读。`trackTranslogLocation` 在第一次需要却取不到位置时打开，把成本推迟到真正需要的时刻。

### 为什么墓碑不能交给归档了事

归档只存版本的旧快照，删除必须由独立的 `tombstones` 映射跨 refresh 留存。回查顺序是 current→old→tombstones→archive，墓碑在前才能挡住归档里的旧值。`pruneTombstones` 的四个条件正是"这个删除已经安全到可以忘记"的形式化表达。

### 为什么有状态部署几乎不感知归档

`NOOP_ARCHIVE` 让 `afterRefresh` 与 `get` 都零成本，有状态分片上的实时读总能在本地版本表或 translog 里找到答案。归档是为跨分片拓扑准备的可插拔层，不是所有部署都要付的常态开销。

## 关键取舍

### 等待提交代数 vs 强制本地刷新

本地 refresh 对没有数据的分片无效，等待提交代数则直接对准"数据确实已落"的事实。代价是响应要多带一个字段，调用方要理解"空结果+代数"的语义。

### 归档保留 vs 立即释放

保留 old 表让跨分片读有据可依，但内存要等到代数确认后才回收。ES 用 `reclaimableRefreshRamBytes` 把这部分内存单独记账，让运维看得见代价。

### 按需记录位置 vs 全量记录

`trackTranslogLocation` 把位置记录从常态变成按需，省下内存与写入开销；代价是第一次实时读可能取不到位置而回退一次内部搜索器。

### 统一接口 vs 零成本路径

`LiveVersionMapArchive` 用默认方法与 `NOOP_ARCHIVE` 让无归档路径保持零开销；真正的跨分片实现才付出保留与回收成本。接口窄是为了让"有没有归档"成为部署形态选择，而不是代码分支。

## 边界与常见误解

**误解一：以为归档保存的是文档正文。** 不是。它保存的是 `VersionLookup` 里的版本值，正文仍在 translog 或段里。

**误解二：以为 old 表在 refresh 后立刻丢弃。** 有归档时会先交给 `archive.afterRefresh(old)`，确认可见后才释放。

**误解三：以为 `isUnsafe()` 和 `isUnsafeForGets()` 是一回事。** 前者只看 current/old，后者还包括 archive，专门服务跨分片读。

**误解四：以为 `safeGenerationForGets` 返回 -1 代表出错。** 它代表"目前没有已提交代数能覆盖缺失的版本"，需要走内部 refresh 或继续等待。

**误解五：以为响应为空代表文档不存在。** `TransportGetFromTranslogAction` 的空结果可能携带 `segmentGeneration`，含义是"等这个代数后本地重试"。

**误解六：以为 `didRefresh=false` 时 old 表一定为空。** 注释明确说明 current 在 refresh 前已换出，期间的写入会进 old，即使 Lucene 没开新 reader。

**误解七：以为归档里的版本可以覆盖墓碑。** 不能。回查顺序是 current→old→tombstones→archive，墓碑在前挡住旧值。

**误解八：以为 translog 位置一开始就记录。** 只有 `trackTranslogLocation` 被置位后才记录，首次实时读取不到位置是常态。

**误解九：以为分片关闭时墓碑的字节记账会归零。** `clear()` 只清空 maps 与墓碑表，刻意不清零 `ramBytesUsedForTombstones`——注释说刷新线程可能同时在剪枝墓碑，清零会触发断言；分片反正要关闭，记账残留无碍。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/engine/LiveVersionMap.java` | `buildTransitionMap` / `invalidateOldMap` / `Maps` | current→old 切换与归档交接 |
| `server/src/main/java/org/elasticsearch/index/engine/LiveVersionMap.java` | `isUnsafeForGets` / `safeGenerationForGets` / `getUnderLock` | 安全代数判定与四层回退 |
| `server/src/main/java/org/elasticsearch/index/engine/LiveVersionMapArchive.java` | `afterRefresh` / `NOOP_ARCHIVE` / `isUnsafe` | 归档接口与零成本实现 |
| `server/src/main/java/org/elasticsearch/index/engine/VersionValue.java` | `version` / `seqNo` / `term` / `getOperationLocation` | 版本值与可选 translog 位置 |
| `server/src/main/java/org/elasticsearch/index/engine/IndexVersionValue.java` | `operationLocation` | 索引版本携带的位置 |
| `server/src/main/java/org/elasticsearch/index/engine/DeleteVersionValue.java` | `DeleteVersionValue` | 删除版本与墓碑时间戳 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `getVersionForRead` / `realtimeGetUnderLock` / `trackTranslogLocation` | 实时读分流与按需定位 |
| `server/src/main/java/org/elasticsearch/action/get/TransportGetFromTranslogAction.java` | `doExecute` / `segmentGeneration` | 跨分片读的响应与等待代数 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`LiveVersionMapArchive`、`LiveVersionMap`、`TransportGetFromTranslogAction` 的源码出处。
- [Elasticsearch GET API 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/docs-get.html)：realtime 参数与跨分片实时读的官方说明。

## 与主核 / AI 的关系

归档层把"读是否可见"变成一个可携带的提交代数，这对任何分布式读路径都有借鉴意义。五条可迁移经验：

1. **把可见性变成可验证的代数。** 返回"等到第几代"比返回布尔值更适合跨节点协作。
2. **切换点要早于不确定的边界。** refresh 前换出整张表，确保交给下一层的数据已完整覆盖。
3. **安全状态要跨代继承。** unsafe 标志随 current/old 与归档传递，避免一次切换就洗白。
4. **零成本默认实现很重要。** `NOOP_ARCHIVE` 让绝大多数部署不为可插拔层付运行时开销。
5. **成本推迟到真正需要时。** translog 位置按需记录，避免为少数实时读给所有写入加负担。
