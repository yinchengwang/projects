---
project: opensearch
feature: translog-replication
title: Translog 与复制：主分片先落日志、副本各自落日志的写入链路
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/shard/IndexShard.java
    symbols: [applyIndexOperationOnPrimary, applyIndexOperationOnReplica, applyIndexOperation, sync, addRefreshListener]
  - path: server/src/main/java/org/opensearch/index/translog/Translog.java
    symbols: [add, Location, Operation, readLock, current]
  - path: server/src/main/java/org/opensearch/action/bulk/TransportShardBulkAction.java
    symbols: [dispatchedShardOperationOnReplica, performOnReplica, performOpOnReplica, beginTranslogBatch]
  - path: server/src/main/java/org/opensearch/action/support/replication/ReplicationOperation.java
    symbols: [execute, handlePrimaryResult, performOnReplicas, performOnReplica, updateCheckPoints, pendingActions]
  - path: server/src/main/java/org/opensearch/action/support/replication/TransportWriteAction.java
    symbols: [WritePrimaryResult, WriteReplicaResult, AsyncAfterWriteAction, locationToSync, syncOperationResultOrThrow]
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [indexIntoLucene, translogManager, markSeqNoAsSeen]
  - path: server/src/main/java/org/opensearch/action/bulk/BulkPrimaryExecutionContext.java
    symbols: [mergeLocationToSync, locationToSync, primaryResponses]
---

# Translog 与复制：主分片先落日志、副本各自落日志的写入链路

## 先讲个场景

一次写请求打到持有主分片的节点，用户只看到一条响应，但背后至少发生了两件彼此独立的事：主分片把操作写进自己的 translog，然后把同一个操作转发给每个副本；每个副本收到后，再各自把操作写进**自己的** translog。也就是说，translog 不是只有主分片有——它是每个分片副本各自持有一份的本地日志。主副两边都写同样的 seqno 与 primary term，但写盘动作发生在各自的节点上，互不共享文件。

这条链路的关键不在"写了几次"，而在"谁先谁后、失败怎么办"。主分片只有在自己的 translog 追加成功、拿到一个 `Translog.Location` 之后，才有东西可复制；副本的写由复制层并行下发，任何一份副本失败都不会让主分片自己的日志回退。响应也不是在主分片写完的瞬间就返回——复制层要等所有副本确认（或判定为 stale），还要按 refresh policy 决定是否等可见、按 durability 决定是否 fsync。把这条链路读懂，才算真正理解"写成功"这四个字在分布式索引里意味着什么。

这一页就从一次 bulk 写出发，沿着 `applyIndexOperationOnPrimary` → 主分片 translog 追加 → `ReplicationOperation` 广播 → 副本 `applyIndexOperationOnReplica` → 各自的 `AsyncAfterWriteAction` 这条路线，把主副分片写 translog 的时序、两侧日志的时间差，以及副本确认状态如何映射到写入结果讲清楚。

<figure class="wiki-viz" data-viz="os-tlog-repl-sequence" data-kind="sequence-diagram" data-title="主副分片写 translog 的时序"></figure>

## 一句话职责

主分片把操作落进本地 translog 后广播给副本，副本各自落日志并回确认，复制层汇总确认与 fsync/refresh 后才让写返回。

## 机制是什么

`IndexShard` 是分片级门面，同一份代码里区分主副角色的入口是两组方法。`applyIndexOperationOnPrimary` 传的是 `UNASSIGNED_SEQ_NO`、`getOperationPrimaryTerm()` 与 `Engine.Operation.Origin.PRIMARY`——序号尚未分配，由主分片在引擎里定；`applyIndexOperationOnReplica` 则带着复制请求里已经分配好的 `seqNo`、`opPrimaryTerm` 与 `Origin.REPLICA` 进来。两者最后都汇到私有的 `applyIndexOperation`，由 `indexer.prepareIndex` 准备操作、检查断言 `opPrimaryTerm <= getOperationPrimaryTerm()`，再送进引擎。这条断言就是 fencing：副本不会接受一个来自更高任期主分片的操作。

引擎侧 `InternalEngine` 对 Lucene 说话。主分片路径在 `indexIntoLucene` 前分配序号、调 `markSeqNoAsSeen` 把序号登记进 `LocalCheckpointTracker`；写进 Lucene 的文档还会 `updateSeqID(index.seqNo(), index.primaryTerm())`，把身份写进 Lucene 层的字段。紧接着 `translogManager.add(new Translog.Index(...))` 把同一条操作追加进 translog，返回的 `Location` 就是这次写在日志里的坐标。副本路径在 `applyIndexOperationOnReplica` 里带着原 seqno 走完全相同的"写 Lucene + 追加 translog"流程——两边日志内容一致，但文件各自独立。

`Translog.add` 是追加的唯一入口。它先用 `writeOperationNoSize` 把操作序列化成帧（长度前缀 + 类型字节 + 操作体 + 校验和），在 `readLock` 下检查 `operation.primaryTerm() > current.getPrimaryTerm()`（更高任期的操作不许写进旧文件），然后 `current.add(bytes, operation.seqNo())` 追加到当前代，返回一个 `Location(generation, translogLocation, size)`。`Location.compareTo` 先比代、再比代内偏移，所以"哪条写更靠后"有明确顺序——这个顺序在复制层被用来决定"只需 fsync 最大的那个 location 就能覆盖之前所有写"。

复制的编排在 `ReplicationOperation`。`execute()` 先让主分片 `perform(request, ...)`；主分片成功后 `handlePrimaryResult` 拿到 `replicaRequest`，在同一个回调里取 `globalCheckpoint`、`maxSeqNoOfUpdatesOrDeletes`、`getReplicationGroup()`，然后 `performOnReplicas` 对 replication group 里的每个目标构造 `ReplicationProxyRequest` 并 `performOnReplicaProxy` 下发。这段顺序在源码里有注释解释：复制组必须在主分片写成功**之后**取样，才能把"恢复期间的新写也发给恢复目标"这件事包含进来；global checkpoint 又必须在复制组之前取，否则可能把基于子集算出的 checkpoint 广播出去。

`TransportWriteAction` 把"写动作"与"写后动作"分开。`WritePrimaryResult` 与 `WriteReplicaResult` 都带一个 `Location`，两者的 `runPostReplicationActions` / `runPostReplicaActions` 都构造 `AsyncAfterWriteAction`。后者按 refresh policy 分三路：`IMMEDIATE` 当场 `indexShard.refresh`；`WAIT_UNTIL` 注册一个 refresh listener 等可见；`NONE` 什么都不做。它又按 durability 判断：若 `getTranslogDurability() == REQUEST` 且 location 非空，就 `indexShard.sync(location, ...)` 做 fsync。`pendingOps` 计数把"写后响应""refresh 回调""sync 回调"三件事汇总，最后一个回来才真正 respond。

<figure class="wiki-viz" data-viz="os-tlog-repl-gap" data-kind="timeline-gantt" data-title="主副分片两侧 translog 写入的时间差"></figure>

## 数据结构长什么样

### 主副两条写入口的对照

| 维度 | `applyIndexOperationOnPrimary` | `applyIndexOperationOnReplica` |
|---|---|---|
| seqno | `UNASSIGNED_SEQ_NO`，引擎分配 | 复制请求带已分配的 `seqNo` |
| primary term | `getOperationPrimaryTerm()` | 请求里的 `opPrimaryTerm` |
| Origin | `PRIMARY` | `REPLICA` |
| 断言 | 主分片操作必须预分配 seqno | `opPrimaryTerm <= getOperationPrimaryTerm()` |
| 落日志 | 引擎内 `translogManager.add` | 同样 `translogManager.add`，但用原 seqno |

两者最终调的都是私有 `applyIndexOperation`，共用 `prepareIndex`、mapping update 检查、`ensureWriteAllowed`。差别只在"谁来编号"和"用哪个 origin"——这正体现了"主分片决定、副本消费"的分工。

### Translog.Location：日志里的坐标

`Location` 有三个字段：`long generation`（日志代）、`long translogLocation`（代内偏移）、`int size`（帧长度）。`compareTo` 先比 generation，相等再比 translogLocation——`size` 不参与排序（源码注释专门指出 `compareTo` 不看 size，但 `equals` 看）。`TransportWriteAction.locationToSync` 利用这个顺序做了一件聪明事：一批写里只需保留最大的那个 location，fsync 它就能覆盖之前所有写，注释把 translog 比作一条 tape，跨文件时旧文件在 close 时按需 fsync。

### 复制编排里的几个容器

`ReplicationOperation` 持有 `pendingActions`、`successfulShards`、`totalShards` 三个 `AtomicInteger`。每次主分片协调 +1，每个副本下发 +1；每个成功回调 `successfulShards++` 并 `updateCheckPoints` 把该分片的 local/global checkpoint 回报给主分片，然后 `decPendingAndFinishIfNeeded`；归零时把 `ReplicationResponse.ShardInfo` 填进响应。`ReplicationGroup` 由 `getReplicationGroup()` 提供，其中的 `getReplicationTargets()` 是本次要下发的目标，`getUnavailableInSyncShards()` 是失联的 in-sync 副本——后者会被 `markUnavailableShardsAsStale` 经 `markShardCopyAsStaleIfNeeded` 标成 stale。

### 批量写的 location 归并

`BulkPrimaryExecutionContext` 持有 `locationToSync` 与 `primaryResponses[]`。`mergeLocationToSync(location)` 用 `location.compareTo(locationToSync) > 0` 保留批内最大的 location；每条主分片操作完成后 `mergeLocationToSync(result.getTranslogLocation())` 把它的日志坐标折进来；`setPrimaryResponses` 把每条的响应回填进 `BulkShardRequest`，副本执行时靠 `item.primaryResponse()` 拿到主分片分配好的 seqno/term。这个"响应里带身份"的设计让副本无需再向主分片查询——一次广播就够了。

### 写后动作的计数容器

`AsyncAfterWriteAction` 用几个原子变量把"三件并行的事"汇总成一个响应。`pendingOps` 是 `AtomicInteger`，初始为 1（代表写操作本身），WAIT_UNTIL 与 REQUEST durability 各再 +1，最多 3；`refreshed` 是 `AtomicBoolean`，记录是否触发过强制 refresh；`syncFailure` 是 `AtomicReference<Exception>`，只保留 fsync 的失败。每个回调走 `maybeFinish()` 减一，归零时若 `syncFailure` 非空就 `onFailure`，否则把 `refreshed` 交给 `onSuccess`。`WritePrimaryResult` 除了 location 还持有 `primary` 与 `finalFailure`：若主分片操作本身失败，`runPostReplicationActions` 直接 `listener.onFailure(finalFailure)`，不进写后动作。这些字段让"一次写到底成功没有"有单一裁决点，而不是散落在 refresh、sync、复制三处各自判断。

### location 在响应对象里的位置

`WritePrimaryResult` 与 `WriteReplicaResult` 都把 `Location` 作为 `public final` 字段暴露。主分片侧的断言 `location == null || operationFailure == null` 把"要么有日志坐标、要么有失败"钉死——不存在"既有 location 又有 failure"的中间态。副本侧 `WriteReplicaResult` 在 `runPostReplicaActions` 里同样构造 `AsyncAfterWriteAction`，但它的 `onSuccess` 不写 forcedRefresh（那是主分片响应的字段）。这个差异说明同一个 location 在两侧承担不同职责：主分片用它决定用户要不要等 fsync、要不要报 forced refresh；副本只用它完成自己的 fsync/refresh 后动作。

<figure class="wiki-viz" data-viz="os-tlog-repl-ack-matrix" data-kind="matrix-grid" data-title="副本确认状态与写入结果的对应矩阵"></figure>

## 怎么实现的

### 主分片写：从请求到本地 translog

`ReplicationOperation.execute()` 把请求交给 `primary.perform`。在 bulk 路径里，`TransportShardBulkAction` 用 `BulkPrimaryExecutionContext` 逐条驱动：`beginTranslogBatch()` 开一个批量窗口（segment replication 的远端引擎会用它延迟提交 translog 批，普通引擎返回 no-op），逐条 `executeBulkItemRequest` → `applyIndexOperationOnPrimary` → 引擎分配 seqno、写 Lucene、追加 translog。每条结果通过 `mergeLocationToSync` 折进上下文；全部完成后 `WritePrimaryResult` 带着归并后的 `location` 与逐条 `primaryResponses` 返回。主分片自己的 translog 在这一步已经追加完毕——这是后面一切复制的前提。

### 一次主分片写内部：序号、Lucene、translog 的顺序

`InternalEngine.index` 里，序号由 `indexingStrategyForOperation` 之前的 `getSeqNo` 流程分配，断言 `assertIncomingSequenceNumber(index.origin(), index.seqNo())` 确认主分片操作已经带号。`indexIntoLucene` 写 Lucene 文档并 `updateSeqID`，`markSeqNoAsSeen` 把 seqno 登记进 local checkpoint tracker。真正让操作可恢复的是紧随其后的 `translogManager.add(new Translog.Index(index, indexResult))`——它把"这条写的内容 + seqno + primary term + 结果版本号"序列化成一帧追加。`indexResult` 里带着 `getTranslogLocation()`，写后动作与复制都靠它定位这次写。顺序是"先写 Lucene 内存 buffer，再追加 translog"；Lucene buffer 此时还不可搜索（要等 refresh），translog 才是这次写此刻唯一持久化的证据。

### 广播：先取样复制组，再下发

`handlePrimaryResult` 在拿到主分片结果后，不在原地直接下发，而是先取三个快照：`primary.computedGlobalCheckpoint()`、`primary.maxSeqNoOfUpdatesOrDeletes()`、`primary.getReplicationGroup()`。源码注释把这三条的顺序讲得很清楚：复制组必须在主分片写后取，才能包含刚好在这期间开始的 peer recovery 目标；global checkpoint 必须在复制组前取，否则 checkpoint 可能基于复制组的子集算出来、比复制组允许的还要高，导致某些分片学到"global checkpoint 高于 local checkpoint"的非法状态。`markUnavailableShardsAsStale` 先把 in-sync 但失联的副本标 stale，再 `performOnReplicas` 给每个目标构造 `ReplicationProxyRequest` 下发。

### 副本写：带着主分片的身份各自落日志

副本侧的 `dispatchedShardOperationOnReplica` → `performOnReplica` 逐条处理 `request.items()`。对每条先看 `item.primaryResponse()`：失败的项若带 seqno 就调 `replica.markSeqNoAsNoop(...)` 补一条 no-op（让序号连续）；成功的项若 result 是 NOOP 就跳过；其余走 `performOpOnReplica` → `applyIndexOperationOnReplica(primaryResponse.getId(), primaryResponse.getSeqNo(), primaryResponse.getPrimaryTerm(), ...)`。副本用主分片分配好的 seqno 与 term 写自己的 translog——两侧日志帧内容一致，但一个是主分片节点上的文件，一个是副本节点上的文件。副本路径同样用 `syncOperationResultOrThrow` 把 location 归并，最后 `WriteReplicaResult` 带 location 返回。

### 两侧日志的时间差

主分片写 translog 发生在 `perform` 阶段，副本写 translog 发生在 `performOnReplicas` 阶段——两者由网络下发隔开，天然存在时间差。主分片不会等副本写完才追加自己的日志：它先追加、拿到 location，再广播。副本的 `AsyncAfterWriteAction` 也各自跑自己的 fsync/refresh，彼此不等待。复制层汇总的是**结果**而非**日志顺序**：`updateCheckPoints` 在每个副本响应回来时把 local/global checkpoint 回报给主分片，`pendingActions` 归零才算这次写整体完成。如果某个副本落后很多，它的 checkpoint 回报会滞后，但主分片的 translog 已经先写好了——这正是"两侧日志写入存在时间差但一致性由 seqno/checkpoint 兜底"的含义。

### 确认与结果的映射

副本确认有三种落点。成功且 `Engine.Result` 无 failure：`syncOperationResultOrThrow` 把 location 归并，`WriteReplicaResult` 正常返回，`successfulShards++`。失败且是 `MapperParsingException` 这类瞬态：`syncOperationResultOrThrow` 抛异常，`onFailure` 被复制层接住，走到标 stale / 让主分片失败的路径。副本在协调过程中被关：`onFailure` 里检测到 `PrimaryShardClosedException`，抛 `RetryOnPrimaryException`，让协调者重试而不是把不确定的写当成功。这些分支决定"一次写在用户眼里是成功、失败还是重试"，而不是由"某一份 translog 写没写进去"单独决定。

### 写后动作：fsync 与 refresh 的并行汇总

`AsyncAfterWriteAction` 构造时按 refresh policy 分支：`IMMEDIATE` 直接 `indexShard.refresh("refresh_flag_index")` 并置 `refreshed=true`；`WAIT_UNTIL` 且 location 非空时 `pendingOps++`，运行期 `addRefreshListener(location, ...)` 挂起；`NONE` 不做事。durability 为 `REQUEST` 时再 `pendingOps++`，`indexShard.sync(location, ...)` 异步 fsync。三件事并行：`run()` 里先 `afterWriteOperation()` 减一，再分别触发 refresh listener 与 sync；`maybeFinish` 每次减一，归零时若 syncFailure 非空就 `onFailure`，否则 `onSuccess(refreshed)`。`WritePrimaryResult` 把 forcedRefresh 写进响应——这个布尔值告诉用户"你的写是否触发了一次强制 refresh"。

### 批量写里的 translog batch 优化

普通引擎的 `beginTranslogBatch()` 返回 no-op，批量循环照常逐条追加；远端 segment replication 引擎用它把一批操作的 translog 追加延迟到批量末尾，由 `translogBatch.flush()` 一次性提交，再 `mergeLocationToSync` 归并。update/delete 这类需要保序的操作会先 flush 当前 chunk。这个优化让批量写在"能延迟刷"的引擎上少一些同步点，但语义不变：无论逐条还是批量，每条操作都在自己的 translog 帧里带 seqno 与 primary term，location 的归并规则也一样。

### 主分片切换时的 fencing

副本侧的断言 `opPrimaryTerm <= getOperationPrimaryTerm()` 与 `Translog.add` 里 `operation.primaryTerm() > current.getPrimaryTerm()` 的检查是两道对称的门。前者拦截"旧请求打到任期更新的副本"，后者拦截"任期更高的操作混进旧日志代"。主分片切换时，新主分片带着更高的 term 开始写，旧主分片若还活着，它写出的操作 term 低于当前 term——复制到副本时会被断言拦下，写进自己的旧 translog 时也会被 term 检查拦下。两道门一起保证"一份 translog 代只属于一个任期"。

### 从 translog location 到 checkpoint

`updateCheckPoints` 在每个分片响应回来时把 `localCheckpoint` 与 `globalCheckpoint` 回报给主分片：`primary.updateLocalCheckpointForShard(allocationId, ...)` 与 `updateGlobalCheckpointForShard`。这意味着"哪些操作已被所有 in-sync 副本持久化"由 checkpoint 表达，而不是由"每个副本的 translog 都 fsync 了"表达——fsync 是 durability 维度（REQUEST vs ASYNC），checkpoint 是复制进度维度。两者独立：ASYNC 模式下副本可能还没 fsync 就回确认，checkpoint 照常推进；REQUEST 模式下 fsync 完成的回调才让响应返回。

### 失败路径：stale 标记与重试

`markUnavailableShardsAsStale` 对 `getUnavailableInSyncShards()` 里的每个 allocation id 调 `replicasProxy.markShardCopyAsStaleIfNeeded`，把"曾经 in-sync 但现在联系不上"的副本从同步集合里摘掉。若主分片在复制中途被关，`performOnReplica.onFailure` 检测到 `PrimaryShardClosedException` 就抛 `RetryOnPrimaryException`；`onNoLongerPrimary` 也会在发现自己不再是主分片时让操作失败。这样"主分片已切、写落在哪边不确定"的情况不会被误报成功——协调者重试，新主分片用自己的 term 处理。

### 为什么主副两份日志不会"互相覆盖"

因为 translog 是每分片本地的、按 generation 递增追加的日志，主副之间没有任何共享写路径。主分片 `Translog.add` 只操作自己 `current` 指向的 writer；副本的 `Translog.add` 操作副本节点上的另一个 writer。它们通过 seqno 与 primary term 保持**内容一致**，但通过各自的 `Location(generation, offset, size)` 保持**物理独立**。一份日志的 roll、trim、fsync 不影响另一份——这正是"副本各自落日志"的工程含义，也是副本能独立做 peer recovery 的基础。

## 一次操作里数据怎么变

设想一个索引有 1 主 1 副，主分片当前 term=4，next seqno=200，durability=REQUEST，refresh policy=WAIT_UNTIL。客户端发一条 bulk，内含对 id=k1 的 index。

主分片侧：`BulkPrimaryExecutionContext` 逐条执行，`applyIndexOperationOnPrimary` 传 `UNASSIGNED_SEQ_NO`、`Origin.PRIMARY`；引擎分配 seqno=200，`markSeqNoAsSeen(200)`，`indexIntoLucene` 写文档并 `updateSeqID(200, 4)`，`translogManager.add(Index(seqNo=200, primaryTerm=4, ...))` 在当前代（比如第 12 代）追加一帧，返回 `Location(12, 4096, 96)`。`mergeLocationToSync` 把它折进 `locationToSync`，`primaryResponses[0]` 记下 seqno=200/term=4。`WritePrimaryResult` 带 location 与 responses 返回，`handlePrimaryResult` 取 global checkpoint、复制组，下发 `replicaRequest`。

副本侧：`performOnReplica` 读 `item.primaryResponse()` 拿到 seqno=200/term=4，`performOpOnReplica` → `applyIndexOperationOnReplica(id=k1, seqNo=200, opPrimaryTerm=4, ...)`。副本断言 `4 <= getOperationPrimaryTerm()`（副本当前 term 至少 4），引擎把同样的文档写进自己的 Lucene buffer，追加自己的 translog 帧——假设副本当前在第 9 代，返回 `Location(9, 2048, 96)`。**同一个 seqno，两份不同的 generation/offset**：主分片是 (12,4096)，副本是 (9,2048)，这就是两侧日志的时间差与物理独立。

写后动作：`WritePrimaryResult.runPostReplicationActions` 与 `WriteReplicaResult.runPostReplicaActions` 各自起 `AsyncAfterWriteAction`。两边都是 WAIT_UNTIL + REQUEST：各 `pendingOps=3`（初始 1 + waitUntil + sync）。`afterWriteOperation()` 减一；两边各自 `addRefreshListener(location, ...)` 挂起、`sync(location, ...)` 触发 fsync。`maybeFinish` 等三个回调都回来——refresh listener 被下一次 refresh 唤醒、sync 回调确认 fsync 完成——才 respond。`updateCheckPoints` 把副本回报的 checkpoint 更新到主分片，本地与全局 checkpoint 推进到 200。用户看到 `shardInfo.successful=2`，forcedRefresh 视是否触发强制 refresh 而定。

再看异常分支：若副本节点在广播后宕机，`performOnReplica.onFailure` 收到连接异常，复制层把它标 stale；`pendingActions` 在 stale 标记的回调里减一，`successfulShards` 只记主分片。主分片自己的 translog 已经写好，不会因副本失败而回退——一致性由 seqno + checkpoint 兜底，可用性由 stale 标记与后续 recovery 恢复。若副本的 translog 代还没来得及 fsync 就宕机，重启后靠 peer recovery 从主分片补齐：主分片用自己的 translog 快照把 seqno>local checkpoint 的操作发给副本——这又回到 translog 作为恢复基石的角色。

把这条时间线再往前推一步，就能看出"两侧日志独立"带来的运维含义。主分片第 12 代、副本第 9 代，意味着它们的 `rollGeneration` 各按自己的写入节奏触发，trim 与 retention 也各自判断——副本不会因为主分片 roll 了就跟着 roll。如果此时用户发一条 realtime GET，请求可能落在尚未 refresh 的副本上：Lucene buffer 里的文档还没可见，但 `InternalEngine.get` 会先查版本表，发现 seqno=200 的操作还在 translog 里、尚未提交，就按 `versionValue.getLocation()` 从 translog 读出这条操作返回。也就是说，"写进 translog"与"可搜索"之间还隔着一次 refresh，而 translog 恰好同时扮演着"崩溃恢复的日志"与"近实时读取的兜底来源"两个角色——这两条职责在两侧分片上都是本地成立的。

最后看 location 在这条链里的两次变化。主分片返回的是 `Location(12,4096,96)`，副本返回的是 `Location(9,2048,96)`，它们分别进入各自的 `AsyncAfterWriteAction`：主分片那一个被写进响应、可能触发 forced refresh 标记；副本那一个只在本地完成 sync 回调，不影响用户响应的 refresh 字段。`locationToSync` 在两侧各自归并批内最大值，谁都不拿对方的 location 去 fsync——这正是"各自落日志"落到代码里的样子。

## 关键取舍

第一组取舍是"主分片先写 vs 等副本一起写"。OpenSearch 选择主分片先追加 translog、拿 location、再广播，副本各自写自己的日志。好处是主分片不被副本的磁盘延迟拖住，坏处是同一时刻两份日志物理上不同步——靠 seqno 与 checkpoint 在逻辑层对齐，而不是在物理层强同步。这是分布式系统"异步复制 + 逻辑对齐"的典型选择。

第二组取舍是"每条 fsync vs 归并后 fsync"。`locationToSync` 只保留批内最大的 location，fsync 它覆盖之前所有写——吞吐更高，代价是依赖"translog 是一条 tape"的顺序假设（`Location.compareTo` 先比 generation 再比 offset）。这个假设由 `Translog.add` 的 `readLock` 与 `current.add` 的顺序保证。

第三组取舍是"同步等 refresh vs 挂 listener 异步等"。`WAIT_UNTIL` 不在写线程里 sleep 等 refresh，而是 `addRefreshListener` 挂起、由 refresh 完成后的 `afterRefresh` 唤醒。这让写线程不阻塞线程池，代价是引入 listener 队列、强制 refresh 兜底等复杂度——这些正是下一页 RefreshListeners 要展开的内容。

## 边界与常见误解

- **以为 translog 只有主分片有**：其实每个分片副本都有自己的 translog。`applyIndexOperationOnReplica` 带着主分片分配的 seqno 追加到副本本地的 `Translog`——两份日志内容一致、文件独立，`Location` 的 generation 可以完全不同。

- **以为主分片等副本写完才返回**：不是。主分片先 `add` 拿到 location，再广播；响应要等 `pendingActions` 归零（含副本确认、fsync、refresh 回调），但主分片自己的 translog 写入在广播前就完成了。

- **以为 fsync 与复制确认是一回事**：不是。`sync(location, ...)` 是 durability 维度（REQUEST 每请求 fsync / ASYNC 定时），`updateCheckPoints` 是复制进度维度。ASYNC 模式下副本可能没 fsync 就回确认，checkpoint 照常推进。

- **以为失败的请求不写 translog**：失败项若带 seqno，副本会 `markSeqNoAsNoop` 补 no-op，让序号连续；主分片侧也有对应的 no-op 路径。no-op 同样是一条 translog 操作，只是内容为空。

- **以为一次 bulk 为每个操作单独 fsync**：`locationToSync` 与 `BulkPrimaryExecutionContext.mergeLocationToSync` 只保留批内最大 location，一次 fsync 覆盖整批——前提是 location 单调递增，由 `Location.compareTo` 与 `Translog.add` 的顺序保证。

- **以为副本会跟着主分片一起 roll 日志**：不会。主副的 `Translog.add` 各操作自己 `current` 指向的 writer，`rollGeneration`、trim、fsync 都本地判断。两侧的 `Location.generation` 常常不同（例子里是 12 与 9），一致性靠 seqno 与 checkpoint 在逻辑层对齐，不靠物理文件同步。

- **以为写进 translog 就能搜到**：不能。translog 是恢复日志与近实时 GET 的兜底来源，搜索可见性要等 refresh 换 reader。`WAIT_UNTIL` 只是把响应挂到 refresh listener 上，并不让 translog 本身变得可搜索。

## 源码落点

- `server/src/main/java/org/opensearch/index/shard/IndexShard.java`：`applyIndexOperationOnPrimary` / `applyIndexOperationOnReplica` / 私有 `applyIndexOperation`、`sync`、`addRefreshListener`。
- `server/src/main/java/org/opensearch/index/translog/Translog.java`：`add` 的帧序列化与 term 检查、`Location` 的 `compareTo`。
- `server/src/main/java/org/opensearch/action/bulk/TransportShardBulkAction.java`：主副本 bulk 执行、`performOnReplica`、`beginTranslogBatch`。
- `server/src/main/java/org/opensearch/action/bulk/BulkPrimaryExecutionContext.java`：`mergeLocationToSync`、`primaryResponses`。
- `server/src/main/java/org/opensearch/action/support/replication/ReplicationOperation.java`：`execute` / `handlePrimaryResult` / `performOnReplicas` / `updateCheckPoints`。
- `server/src/main/java/org/opensearch/action/support/replication/TransportWriteAction.java`：`WritePrimaryResult` / `WriteReplicaResult` / `AsyncAfterWriteAction` / `locationToSync`。
- `server/src/main/java/org/opensearch/index/engine/InternalEngine.java`：`indexIntoLucene`、`translogManager`、`markSeqNoAsSeen`。

## 参考

- [OpenSearch 官方文档：索引与副本](https://opensearch.org/docs/latest/indexing/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)
- [Apache Lucene 官方文档](https://lucene.apache.org/core/)

## 与主核 / AI 的关系

Translog 与复制是分布式持久化的骨架，不直接参与查询与向量打分。对 AI 检索场景而言，它的意义在"批量向量写的一致性"：一次 bulk 写进多条向量，主分片给每条分配 seqno，副本带着同样的 seqno 各自落日志。向量字段本身不消费 translog location，但"向量数据不重不丢、主副顺序一致"由这条链路保障——尤其当向量可由源数据重建、副本落后需要 peer recovery 时，主副两份 translog 靠 seqno 对齐，副本补齐后状态才与主分片一致。换句话说，向量索引能不能"读到你刚写的向量"，先取决于这条写入链路是否把那份写复制并确认了，再取决于 refresh 是否把它变成可搜索 segment。
