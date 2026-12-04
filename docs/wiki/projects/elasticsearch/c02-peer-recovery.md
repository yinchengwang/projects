---
project: elasticsearch
feature: peer-recovery
title: 副本恢复的三段式
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/elasticsearch/indices/recovery/RecoverySourceHandler.java
    symbols: [RecoverySourceHandler, recoverToTarget, acquireSafeCommit, sendShardRecoveryPlanFileInfo]
  - path: server/src/main/java/org/elasticsearch/indices/recovery/RecoveryTarget.java
    symbols: [RecoveryTarget]
  - path: server/src/main/java/org/elasticsearch/cluster/routing/RecoverySource.java
    symbols: [RecoverySource, PeerRecoverySource, ExistingStoreRecoverySource]
  - path: server/src/main/java/org/elasticsearch/index/shard/StoreRecovery.java
    symbols: [StoreRecovery]
  - path: server/src/main/java/org/elasticsearch/index/seqno/ReplicationTracker.java
    symbols: [ReplicationTracker, RetentionLease]
---
## 一句话职责

`RecoverySourceHandler` 在主分片侧把段文件与 translog 操作分三段推给副本，`RecoveryTarget` 在副本侧接收并重放，两端用 seqno 与 retention lease 对齐「从哪条开始」。

## 机制是什么

`RecoverySourceHandler` 的类注释先划边界：「handles the three phases of shard recovery, which is everything relating to copying the segment files as well as sending translog operations across the wire once the segments have been copied.」

三段的第一段定义在 `phase1` 的方法注释里：「Phase1 examines the segment files on the target node and copies over the segments that are missing. Only segments that have the same size and checksum can be reused.」——**段是否复用不看文件名，看大小 + 校验和**。这是「同步一半断了再续传」能省带宽的根本原因。

第二段是 translog 操作重放，从 `startingSeqNo` 到 `endingSeqNo`。`recoverToTarget` 里的顺序很讲究：先删掉目标上可能存在的旧 retention lease（注释：「If the target previously had a copy of this shard then a file-based recovery might move its global checkpoint backwards」），再 `phase1` 传文件，再 `prepareTargetForTranslog` 打开引擎，再 `initiateTracking` 把副本加入复制组，**然后才采样 `shard.getMaxSeqNo()` 作为 `endingSeqNo`**。注释解释了为什么必须在这个点采样：「make sure to do this before sampling the max sequence number in the next step, to ensure that we send all documents up to maxSeqNo in phase2」——先入组再采样，采样之后的写入既走复制也走 translog，两条路不会漏。

第三段是 finalize：`finalizeRecovery(targetLocalCheckpoint, trimAboveSeqNo, listener)`，把两端的本地检查点对齐、把多余的历史裁掉。

`RecoveryState.Stage` 把这条流水线暴露成可观测的阶段枚举。`CREATED`（id 6）对应「has been created but recovery has not started yet. It is possibly still queued on the data node」，注释还专门说明「The recovery timer is not running at this stage, so a queued recovery reports zero timings rather than counting the time it spends queued as recovery time」——**排队时间不算恢复时间**，这是让 `_recovery` 指标可信的前提。之后是 `INIT`、`INDEX`（「recovery of lucene files, either reusing local ones are copying new ones」）、`VERIFY_INDEX`（「potentially running check index」）、`TRANSLOG`（「starting up the engine, replaying the translog」）、`FINALIZE`（「performing final task after all translog ops have been done」）、`DONE`。`CREATED` 的 id 是 6 而不是 -1，注释给了原因：「stage ids are append-only for wire compatibility, so this stage's id is out of declaration order」——**枚举字面量一旦上线就冻结，新阶段只能拿新 id 往后加**。

`RecoverySource` 枚举了六种来源：「EmptyStoreRecoverySource recovery from an empty store」「ExistingStoreRecoverySource recovery from an existing store」「PeerRecoverySource recovery from a primary on another node」「SnapshotRecoverySource recovery from a snapshot」「LocalShardsRecoverySource recovery from other shards of another index on the same node」「ReshardSplitRecoverySource recovery of a shard that is created as a result of a resharding split」。六种来源共享同一套 `RecoveryTarget` 协议，但只有 `PeerRecoverySource` 需要走 `RecoverySourceHandler` 这条网络路径——**同一套状态机、不同数据来源**是这里最重要的抽象。

`ReplicationTracker` 的类注释定义了全局检查点：「The global checkpoint is the highest sequence number for which all lower (or equal) sequence number have been processed on all shards that are currently active.」并补一条容易忽略的规则：「Since shards count as "active" when the master starts them, and before this primary shard has been notified of this fact, we also include shards that have completed recovery.」——**恢复完成但主节点还不知道的副本也要计入**，否则全局检查点会短暂回退。它有两种模式：「primary: this shard is in charge of collecting local checkpoint information from all shard copies and computing the global checkpoint」「replica: this shard receives global checkpoint information from the primary」，注释还列出三种切到 primary 的场景（初始主分片变 active、副本被提升为主、主分片搬迁的 handoff）。

`RetentionLease` 的类注释解释了 lease 到底保什么：「a marker containing a retaining sequence number such that all operations with sequence number at least that retaining sequence number will be retained during merge operations (which could otherwise merge away operations that have been soft deleted)」。括号里那句是关键——**合并会把软删除的操作合并掉，lease 就是阻止合并越过某条线的凭证**。副本还在恢复时主分片不必停合并，只需报一条保留序号下限。

## 怎么实现的

主分片侧。`recoverToTarget(listener)` 是一个异步编排，钩子先挂：`cancellableThreads.setOnCancel(...)` 在取消时区分「分片已关闭」与「恢复被取消」两种异常；`releaseResources = () -> IOUtils.close(resources)` 保证任一路径退出都能收尾。真正的第一步是 `runUnderPrimaryPermit(...)`——在持有主分片操作许可的前提下查 `routingTable.getByAllocationId(request.targetAllocationId())`，查不到就抛 `DelayRecoveryException("source node does not have the shard listed in its state as allocated on the node")`，查到则断言它处于 `initializing()`，并把对应副本的 `RetentionLease` 交给回调。**「在许可下检查」是这套代码反复出现的纪律**：`ensureNotRelocatedPrimary` 的注释写明「This needs to be checked under operation permit to prevent races, as IndexShard will switch its authority only when it holds all operation permits」。

拿到 lease 后进入 `recoverToTarget(lease, onFailure)`：`deleteRetentionLease` → `phase1(safeCommitRef.getIndexCommit(), startingSeqNo, () -> estimateNumOps, sendFileStep)`。`acquireSafeCommit` 只是 `shard.acquireSafeIndexCommit()` 外面套一层「关闭时走 generic 线程池」的包装，注释解释为什么不能就地关：「Releasing a safe commit can access some commit files. It's better not to use CancellableThreads to interact with the file systems due to interrupt」。

`phase1` 内部先拿 `store.getMetadata(snapshot)` 与 `SnapshotShardsService.getShardStateId(shard, snapshot)`，后者的用途是让对端能判断「是不是同一份数据」，避免重放不兼容的历史。然后遍历 `snapshot.getFileNames()` 逐个校验在 metadata 里存在，缺失直接抛 `CorruptIndexException("Snapshot differs from actual index ...")`——**先验清单再传文件**，而不是边传边发现。

传文件走 `sendFiles`，三个细节都在代码里：`ArrayUtil.timSort(files, Comparator.comparingLong(StoreFileMetadata::length))` 并注「send smallest first」（小文件先到，对端能尽早开始校验）；`bufferSize` 取 `Math.min(chunkSizeInBytes, files[files.length - 1].length())`（只有小文件时不必开大缓冲）；`onNewResource` 里 `md.hashEqualsContents()` 为真就 `currentInput = null` 并注「we already have the file contents on heap no need to open the file again」。整个多文件传输用一个 `MultiChunkTransfer` 包起来，并发上限 `maxConcurrentFileChunks`。

文件清单先过一遍对端：`sendShardRecoveryPlanFileInfo` 把 `getFilesToRecoverNames()`、`getFilesToRecoverSizes()`、`getFilesPresentInTargetNames()`、`getFilesPresentInTargetSizes()`、`getTranslogOps()` 一次性发给 `recoveryTarget.receiveFileInfo(...)`。**「哪些要传、哪些已有、要重放多少条」在传第一个字节之前就告诉对端**，于是对端能提前算进度、能提前判断空间够不够。

`phase2` 的签名把需要的输入全摆出来：`startingSeqNo`、`endingSeqNo`、`snapshot`、`maxSeenAutoIdTimestamp`、`maxSeqNoOfUpdatesOrDeletes`、`retentionLeases`。后三个是「把主分片的内存态也搬过去」：注释写「we have to capture the max_seen_auto_id_timestamp and the max_seq_no_of_updates to make sure that these values are at least as high as the corresponding values on the primary when any of these operations were executed on it」。**恢复的不只是数据，还有去重与版本判断所依赖的高水位**。

副本侧。`RecoveryTarget` 的类注释说明了它的生命周期位置：「Represents a recovery where the current node is the target node of the recovery. To track recoveries in a central place, instances of this class are created through RecoveriesCollection.」——**所有恢复都注册进一个集合**，于是取消、统计、限流（`ThrottlingRecoveryService`）都有统一入口，而不是每个恢复自己管自己。

内存与文件的生命周期也在这一层收口。`acquireStore` 的做法是 `store.incRef()` 加 `Releasables.releaseOnce(() -> closeOnGenericThreadPool(store::decRef))`，注释强调「We must never release the store using an interruptible thread as we can risk invalidating the node lock」；`closeOnGenericThreadPool` 则把关闭动作扔到 generic 线程池并断言 `threadPool.generic().isShutdown() == false`。这套写法把「不能在可中断线程里做文件系统操作」这条 Lucene 约束落成了可复用的工具方法。

## 关键取舍

**源码事实：** `RecoverySourceHandler` 类注释写「handles the three phases of shard recovery, which is everything relating to copying the segment files as well as sending translog operations across the wire once the segments are copied」，并写明「There is always one source handler per recovery that handles all the file and translog transfer. This handler is completely isolated from other recoveries while the RateLimiter passed via RecoverySettings is shared across recoveries originating from this nodes to throttle the number bytes send during file transfer. The transaction log phase bypasses the rate limiter entirely.」`phase1` 注释写「Only segments that have the same size and checksum can be reused」。`sendFiles` 里 `ArrayUtil.timSort(files, Comparator.comparingLong(StoreFileMetadata::length))` 带注释「send smallest first」。`RecoveryState.Stage.CREATED` 的注释写「stage ids are append-only for wire compatibility」。`ReplicationTracker` 注释写全局检查点计入「shards that have completed recovery」。`RetentionLease` 注释写 lease 阻止「merge operations (which could otherwise merge away operations that have been soft deleted)」。

**架构推论：** 段复用判据是「大小 + 校验和」而不是文件名或版本号，让恢复可以跨任意一次崩溃继续——**内容指纹优于生成标识**。

**架构推论：** translog 阶段完全绕过限流器，而文件阶段受限流。理由是文件阶段是**带宽**密集、可以慢慢传；translog 阶段是**延迟**敏感，副本必须尽快追平才能参与搜索。**同类资源可以有不同优先级，限流要按阶段分别配**。

**架构推论：** 先入组再采样 `endingSeqNo`，是把「可能重复」换成「绝不漏」。重复由 seqno 去重兜住，漏了就没法补——**宁可重复，不可遗漏**。

**架构推论：** `CREATED` 用 id 6 而不改其他 id，是「协议枚举冻结」的具体兑现。反映到工程上：**任何会出现在网络协议或持久化格式里的枚举，都不许重排**。

**而有一处主核明显更强：** 主核的恢复是 `src/wal/recovery.c` 重放 WAL 并对未提交事务做 undo——**它能把「做了一半的事务」退回去**。Elasticsearch 的 peer recovery 只做前滚：段文件复用 + translog 重放，没有前像，所以遇到「主分片自己写坏了」只能靠另有副本，否则只能 `failShard` 后重新分配。**在「撤销」这个维度上，主核的 WAL 设计明显更强。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/indices/recovery/RecoverySourceHandler.java` | `RecoverySourceHandler` | 主分片侧的恢复编排器 |
| `server/src/main/java/org/elasticsearch/indices/recovery/RecoverySourceHandler.java` | `recoverToTarget` | 删旧 lease → phase1 → 入组 → phase2 → finalize |
| `server/src/main/java/org/elasticsearch/indices/recovery/RecoverySourceHandler.java` | `acquireSafeCommit` | 取安全提交点并在 generic 线程池关闭 |
| `server/src/main/java/org/elasticsearch/indices/recovery/RecoverySourceHandler.java` | `sendShardRecoveryPlanFileInfo` | 传文件前先同步「要传什么、已有多少」 |
| `server/src/main/java/org/elasticsearch/indices/recovery/RecoveryTarget.java` | `RecoveryTarget` | 副本侧接收端，由 RecoveriesCollection 统一管理 |
| `server/src/main/java/org/elasticsearch/cluster/routing/RecoverySource.java` | `RecoverySource` / `PeerRecoverySource` / `ExistingStoreRecoverySource` | 六种恢复来源的分类 |
| `server/src/main/java/org/elasticsearch/index/shard/StoreRecovery.java` | `StoreRecovery` | 从本地或快照恢复分片数据 |
| `server/src/main/java/org/elasticsearch/index/seqno/ReplicationTracker.java` | `ReplicationTracker` / `RetentionLease` | 全局检查点与历史保留租约 |

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)
- [索引恢复与分片分配](https://www.elastic.co/guide/en/elasticsearch/reference/current/indices-recovery.html)
- [序列号与检查点](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-history-retention.html)
- [Recovery 索引设置](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-recovery.html)

## 与主核 / AI 的关系

主核 `engine/db/` 里最近似的机制是 `src/wal/recovery.c` + `src/db_ckpt.c`：从检查点开始重放，未提交事务回滚。Elasticsearch 的 peer recovery 是「段文件增量同步 + translog 前滚」。

**其一，内容指纹优于生成标识。** 段复用看大小 + 校验和，主核 `common/crc.c` 与页头校验也是同一思路。**agent 的缓存与产物复用要按内容哈希判等**，而不是按「第几次运行」。

**其二，先报清单再搬数据。** `sendShardRecoveryPlanFileInfo` 在第一个字节之前就把「要传什么、对端有什么、要重放多少」讲清。**agent 的大任务开工前应先出清单**，对端才能算资源、报进度。

**其三，入组顺序决定不漏。** 先 `initiateTracking` 再采样 `maxSeqNo`，漏一条就永远补不上。**agent 的事件订阅要先建立再取快照**，反过来必丢事件。

**其四，租约优于锁。** `RetentionLease` 只声明「这条 seqno 之前不许合并」，不阻塞任何写入。**agent 的资源保护也该用「声明下界」而不是「加锁」**，声明可以有很多份、可以独立过期。

**而有一处主核明显更强：** 主核 WAL 有前像，能在恢复期 undo；Elasticsearch 没有任何撤销路径。**agent 的工具调用若需要「回滚一次误操作」，就必须自己留前像**，否则恢复只能前滚到错误状态。
