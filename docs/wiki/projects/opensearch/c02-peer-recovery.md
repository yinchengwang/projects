---
project: opensearch
feature: peer-recovery
title: 主副本间的分片恢复
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/opensearch/indices/recovery/RecoverySourceHandler.java
    symbols: [RecoverySourceHandler, recoverToTarget, waitForAssignmentPropagate, PEER_RECOVERY_NAME]
  - path: server/src/main/java/org/opensearch/indices/recovery/LocalStorePeerRecoverySourceHandler.java
    symbols: [LocalStorePeerRecoverySourceHandler, innerRecoveryToTarget, isSequenceNumberBasedRecovery]
  - path: server/src/main/java/org/opensearch/indices/recovery/PeerRecoveryTargetService.java
    symbols: [PeerRecoveryTargetService, Actions, FILES_INFO, PREPARE_TRANSLOG]
  - path: server/src/main/java/org/opensearch/indices/recovery/RecoveryTarget.java
    symbols: [RecoveryTarget]
  - path: server/src/main/java/org/opensearch/indices/recovery/RecoveryState.java
    symbols: [RecoveryState, Stage, VERIFY_INDEX]
  - path: server/src/main/java/org/opensearch/cluster/routing/RecoverySource.java
    symbols: [RecoverySource, PeerRecoverySource]
  - path: server/src/main/java/org/opensearch/index/engine/Engine.java
    symbols: [acquireHistoryRetentionLock, newChangesSnapshot, getMinRetainedSeqNo]
  - path: server/src/main/java/org/opensearch/indices/recovery/RecoverySettings.java
    symbols: [RecoverySettings, INDICES_RECOVERY_MAX_BYTES_PER_SEC_SETTING]
  - path: server/src/main/java/org/opensearch/indices/recovery/MultiChunkTransfer.java
    symbols: [MultiChunkTransfer]
  - path: server/src/main/java/org/opensearch/index/engine/LuceneChangesSnapshot.java
    symbols: [LuceneChangesSnapshot]
---
## 一句话职责

把一个主分片「补齐」到目标副本：要么只补差异操作（sequence-number based），要么搬段文件再补 translog，最后把副本标记为 in-sync。

## 机制是什么

**恢复的第一件事是「选路线」，而路线由能否只补操作决定。** `LocalStorePeerRecoverySourceHandler.innerRecoveryToTarget` 里的 `isSequenceNumberBasedRecovery` 四个与条件写得很直白：`request.startingSeqNo() != UNASSIGNED_SEQ_NO`（目标带来了它已有的最大 seqno）、`isTargetSameHistory()`（history UUID 相同）、`shard.hasCompleteHistoryOperations(PEER_RECOVERY_NAME, startingSeqNo)`（这些操作还没被 prune 掉）、以及 retention lease 与 `useRetentionLeasesInPeerRecovery` 的组合判断。四条全真，就只发 translog；任一不真，走文件级恢复。

**文件级恢复是「先拿安全提交点快照，再决定从哪个 seqno 开始补」。** 非操作级路线调用 `acquireSafeCatalogSnapshot(shard)`，注释点出一个细节：「acquireSafeCatalogSnapshot reads segments_N eagerly (unlike the old IndexCommit path)」，所以段文件损坏会在这一步抛出，代码随后用 `Lucene.isCorruptionException(e)` 判断并 `shard.failShard("recovery", e)` —— **让集群变红而不是无限重试**。

**恢复有明确的阶段枚举，且阶段是持久到状态的。** `RecoveryState.Stage` 六个值：`INIT(0)`、`INDEX(1)`（搬或复用 Lucene 文件）、`VERIFY_INDEX(2)`（可能跑 checkindex）、`TRANSLOG(3)`（重放）、`FINALIZE(4)`、`DONE(5)`。`PeerRecoveryTargetService.startRecovery` 里甚至有断言把「有 startingSeqNo」与「阶段已是 TRANSLOG」绑在一起。

**传输是「最多 N 个在飞块」的流水线，靠 LocalCheckpointTracker 记账。** `MultiChunkTransfer` 的类注释把机制讲全了：发送端最多发 `maxConcurrentFileChunks` 个块不等响应；接收端可能乱序，所以要在内存缓冲、无空洞才落盘；为了让缓冲不超上限，给每个块请求分配一个 seqno，收到响应才标记 processed，而「最后一个已落盘块」的 seqno 等于 local checkpoint。

**七个内部 action 构成恢复协议。** `PeerRecoveryTargetService.Actions` 里：`FILES_INFO`、`FILE_CHUNK`、`CLEAN_FILES`、`TRANSLOG_OPS`、`PREPARE_TRANSLOG`、`FINALIZE`、`HANDOFF_PRIMARY_CONTEXT`。前三个是文件搬运，中间两个是 translog，最后两个是收尾与（主分片迁移时的）上下文交接。

**恢复不是无限快的，它有明确的限速开关。** `RecoverySettings.INDICES_RECOVERY_MAX_BYTES_PER_SEC_SETTING` 默认 40MB，描述写明「Limits the total inbound and outbound recovery traffic for each node, for peer and snapshot recoveries」——**是每节点的双向总量**，不是每分片。同文件里还有 `INDICES_REPLICATION_MAX_BYTES_PER_SEC_SETTING`（默认 -1B，即复用 recovery 的值）与 merged segment warmer 的三个 setting，是 OpenSearch 为段复制加的分支。

## 怎么实现的

`RecoverySourceHandler.recoverToTarget` 是模板方法：注册取消回调（分片已 CLOSED 就抛 `IndexShardClosedException`，否则 `ExecutionCancelledException`），准备 `onFailure`（关闭所有 resource 并 `future.onFailure`），然后调抽象方法 `innerRecoveryToTarget`。子类只有两个：`LocalStorePeerRecoverySourceHandler`（本地存储 / 副本 / 迁移主）与 `RemoteStorePeerRecoverySourceHandler`（远端存储）。

`waitForAssignmentPropagate` 是一个「等集群状态传播」的自旋：用 1 秒起、指数退避 5 次的 `BackoffPolicy`，在 `RunUnderPrimaryPermit` 里反复检查目标 allocation id 是否已出现在路由表且状态是 `initializing`。注释直说原因：「delaying recovery of ... as it is not listed as assigned to target node」。**恢复快不等于对：目标还没被集群认领就发文件，会得到一个孤儿副本。**

`innerRecoveryToTarget` 的编排顺序值得抄成 checklist：等分配传播 → `shard.acquireHistoryRetentionLock()` → 判 `isSequenceNumberBasedRecovery` → 操作级则（必要时）`createRetentionLease`，文件级则取安全快照 → `phase1(...)` 发文件 → `prepareTargetForTranslog(countNumberOfHistoryOperations(startingSeqNo), ...)` → 在 `RunUnderPrimaryPermit` 里 `shard.initiateTracking(targetAllocationId)` → 取 `endingSeqNo = shard.seqNoStats().getMaxSeqNo()` → `shard.newChangesSnapshot(PEER_RECOVERY_NAME, startingSeqNo, Long.MAX_VALUE, false, true)` 做 translog 快照 → 关掉 retention lock → `phase2(...)` 发送操作 → `finalizeStepAndCompleteFuture`。

`initiateTracking` 的注释解释了位置：「add shard to replication group ... now that engine is open. This means that any document indexed into the primary after this will be replicated to this replica as well. make sure to do this before sampling the max sequence number in the next step」。**顺序错了就会漏掉一段写。**

`finalizeRecovery` 里 `RunUnderPrimaryPermit.run(() -> shard.markAllocationIdAsInSync(...))` 的注释把并发语义讲清楚了：拿操作许可在「标记 in-sync」与「分片迁移交接」之间立了一道屏障，如果交接先拿到了全部许可，等它放出来后本地状态已是 relocated，这次恢复会失败而不会把老状态写回去。

`prepareEngineStep` 完成后的 `phase2` 传了七个参数：`maxSeenAutoIdTimestamp`、`maxSeqNoOfUpdatesOrDeletes`、`retentionLeases`、`mappingVersionOnPrimary`，加 `startingSeqNo` / `endingSeqNo` / 快照。**这四样东西是「副本不能自己算」的**：自动 id 时间戳影响 `_id` 去重，max_seqno_of_updates 影响更新语义，retention leases 影响后续恢复能力，mapping 版本影响「副本是不是落后于主」。

`PeerRecoveryTargetService.startRecovery` 只做两件事：`onGoingRecoveries.start(new RecoveryTarget(...), activityTimeout)` 拿一个 recoveryId，然后 `threadPool.generic().execute(new RecoveryRunner(recoveryId))` 异步跑。注释解释了为什么必须 fork：「this is called from the cluster state applier thread too and that can cause assertions to trip if we executed it on the same thread」。`retryRecovery` 用 `onGoingRecoveries.reset(recoveryId, activityTimeout)` 换一个新 target 再调度，**recoveryId 不变** —— 所以「同一次恢复」可以跨多次重试，状态能累加。

## 关键取舍

**源码事实：** `LocalStorePeerRecoverySourceHandler` 的 `isSequenceNumberBasedRecovery` 四条件与那段「NB check hasCompleteHistoryOperations ... even if there is a retention lease」的注释；`acquireSafeCatalogSnapshot` 的「reads segments_N eagerly (unlike the old IndexCommit path)」与 `Lucene.isCorruptionException` → `shard.failShard` 分支；`MultiChunkTransfer` 类注释里「the recover target never buffers more than maxConcurrentFileChunks」与用 local checkpoint tracker 记账的做法；`RecoverySettings` 的 40MB 默认值与「total inbound and outbound ... for each node」；`PeerRecoveryTargetService.Actions` 的七个 action 名；`finalizeRecovery` 关于「barrier between marking a shard as in-sync and relocating a shard」的注释；`startRecovery` 里「fork off to the generic threadpool」的理由。

**架构推论：** 「先判能否只补操作」是这条链的性能关键。操作级恢复只传 translog 增量，文件级要搬整个段的字节；副本短暂离线再回来时前者可能只传几 MB。但四条件很严（history UUID 必须一致），说明 OpenSearch 宁可多搬文件也不冒「补错历史」的风险。

**架构推论：** 「乱序接收 + 无空洞才落盘 + 用 local checkpoint 记账」组合，是流控与正确性的同一套机制：checkpoint 既是「已落盘到哪」的证明，也是「还能再发几个」的预算。一个数据结构干两件事，省掉了一套独立窗口协议。

**架构推论：** 段文件损坏时选择 `failShard` 而不是重试，是把「可恢复的错误」与「不可恢复的错误」分开：重试只会让集群长期黄着，而 fail 后分配器会把副本换到别处，人能看见红。这个取舍牺牲了「自愈」换「可见性」。

**而有一处主核明显更强：** 主核 `engine/db/` 的崩溃恢复是**单机、幂等、可重放**的：`wal.c` + `recovery.c` 从检查点重放，重放到哪一条由 LSN 决定，重复重放同一条不会出错。OpenSearch 的恢复是**跨节点、一次性、状态机驱动**的：`RecoveryTarget` 在内存里维护进度，一旦源节点挂了就得 `reestablishRecovery`，且 `retentionLock` 必须活着否则操作被 prune 掉、只能退回文件级。主核的恢复代价与数据量基本无关（增量重放），OpenSearch 的最坏情况与分片大小线性相关。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `indices/recovery/RecoverySourceHandler.java` | `recoverToTarget` | 模板方法 + 取消 / 失败处理 |
| `indices/recovery/RecoverySourceHandler.java` | `finalizeRecovery` | in-sync 标记与迁移屏障 |
| `indices/recovery/LocalStorePeerRecoverySourceHandler.java` | `isSequenceNumberBasedRecovery` | 操作级 / 文件级的分岔判据 |
| `indices/recovery/PeerRecoveryTargetService.java` | `Actions` | 七个恢复内部 action |
| `indices/recovery/MultiChunkTransfer.java` | `MultiChunkTransfer` | 最多 N 块的流水线传输 |
| `indices/recovery/RecoveryState.java` | `Stage` | 六阶段状态机 |
| `cluster/routing/RecoverySource.java` | `PeerRecoverySource` | 恢复来源的一种（另有 snapshot / empty / existing） |
| `index/engine/Engine.java` | `acquireHistoryRetentionLock` | 恢复期间不让历史被 prune |
| `indices/recovery/RecoverySettings.java` | `INDICES_RECOVERY_MAX_BYTES_PER_SEC_SETTING` | 每节点双向限速 40MB |

## 参考

- [OpenSearch 官方文档：Index recovery](https://docs.opensearch.org/latest/api-reference/index-apis/recovery/)
- [OpenSearch 官方文档：Recovery 设置（indices.recovery）](https://docs.opensearch.org/latest/install-and-configure/configuring-opensearch/index-settings/)
- [OpenSearch 官方文档：Segment replication](https://docs.opensearch.org/latest/tuning-your-cluster/replication-plugin/getting-started/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)

## 与主核 / AI 的关系

对照主核 `engine/db/`：主核的恢复以「检查点 + WAL 重放」为主轴（`db_ckpt.c` / `recovery.c` / `wal_group.c`），副本概念不存在，所以恢复是「本地文件的自我一致化」；OpenSearch 的恢复是「两个节点之间的状态对齐」，因此必须处理分配传播、租约、历史裁剪、并发写等一堆分布式问题。主核的幂等重放设计更简单也更稳，OpenSearch 的一次性状态机更快但更脆。

对 agent 工程的启示：其一，**先分路线再干活**（四条件判据让 90% 的恢复只传增量，agent 写优化时应先找这种「廉价的判定」而不是优化传输本身）；其二，**不可恢复错误要 fail fast 而不是重试**（`isCorruptionException` → `failShard` 让问题可见，重试只会掩盖）；其三，**「等集群状态传播」是可观测性的一部分**（`waitForAssignmentPropagate` 的退避自旋与日志，让 agent 能从日志判断「卡在等分配」还是「卡在传文件」）；其四，**顺序是有语义的**（先 `initiateTracking` 再采样 max seqno，否则漏写；这类顺序必须写进注释而不是靠记性）；其五，**限速要按节点总量设计**（40MB 是双向总量，agent 估算恢复时间时必须先算「同一节点上有几个并发恢复」）。
