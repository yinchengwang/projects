---
project: weaviate
feature: shard-move-replication
title: 分片在线搬移：COPY/MOVE 的状态机、变更捕获与切换
page_type: feature
schema_version: 2
refs:
  - path: cluster/proto/api/shard_requests.go
    symbols: [ShardReplicationState, ShardReplicationTransferType, ReplicationReplicateShardRequest, StateRank, ReplicationUpdateOpStateRequest, ReplicationNodeReachedStateRequest, COPY, MOVE, SELF_RECOVERY, REGISTERED, HYDRATING, FINALIZING, INTEGRATING, DEHYDRATING, READY, CANCELLED]
  - path: cluster/replication/shard_replication_fqdn.go
    symbols: [shardFQDN, newShardFQDN]
  - path: cluster/replication/shard_replication_fsm.go
    symbols: [ShardReplicationOp, ShardReplicationFSM, FilterOneShardReplicasRead, FilterOneShardReplicasWrite, readWriteReplicas, filterOneReplicaReadWrite, filterOneReplicaAsSourceReadWrite, AllPeersAtLeast]
  - path: cluster/replication/shard_replication_apply.go
    symbols: [Replicate, validateReplicationAdmission, checkNoConflictingOp, checkSourceNotInFlightAsTarget, UpdateReplicationOpStatus, NodeReachedState, CancelReplication]
  - path: cluster/replication/shard_replication_op_state.go
    symbols: [ShardReplicationOpStatus, MaxErrors, AddError, ChangeState, TriggerCancellation, UnCancellable, PerNodeState]
  - path: cluster/replication/consumer.go
    symbols: [CopyOpConsumer, OpConsumer, Consume, dispatchReplicationOp, processStateAndTransition, processRegisteredOp, processHydratingOp, processFinalizingOp, processIntegratingOp, processDehydratingOp, cancelOp, dropCancelledOpTargetShard, waitForAllNodesAtLeast, finalizeAndTail, nextStateAfterIntegrating]
  - path: cluster/replication/copier/copier.go
    symbols: [Copier, CopyReplicaFilesToLocalShard, CopyReplicaFiles, prepareLocalFolder, validateLocalFolder, LoadLocalShard, DropLocalShard, metadataWorker, downloadWorker]
  - path: cluster/replication/copier/copier_changelog.go
    symbols: [StartChangeCapture, TailAndApply, SnapshotChangeLogLSN, FinalizeChangeLog, StopChangeCapture, ReleaseReplicaSnapshot]
  - path: cluster/replication/changelog/log.go
    symbols: [ChangeLog, Open, AppendPut, AppendDelete, append, Finalize, Deactivate, LSN]
  - path: cluster/replication/changelog/tailer.go
    symbols: [Tailer, NewTailer, NewTailerWithCap, Next, Close]
  - path: adapters/repos/db/shard_changelog.go
    symbols: [ActivateChangeLog, AppendChangeLogPut, AppendChangeLogDelete, FinalizeChangeLog, SnapshotChangeLogLSN, StopChangeCapture]
  - path: adapters/repos/db/replication.go
    symbols: [IncomingStartChangeCapture, IncomingGetChangeLog, IncomingSnapshotChangeLogLSN, IncomingFinalizeChangeLog, IncomingStopChangeCapture, OverwriteObjectsFromChangeLog, shardChangeLogger, withShardForChangeLog]
  - path: cluster/replication/validate.go
    symbols: [ValidateReplicationReplicateShard]
  - path: cluster/replication/shard_replication_engine.go
    symbols: [ShardReplicationEngine, NewShardReplicationEngine]
---

# 分片在线搬移：COPY/MOVE 的状态机、变更捕获与切换

## 先讲个场景

集群里某台节点磁盘快满了，上面躺着一个承载大流量的分片。你想把它挪到另一台节点——但业务不能停：读写照常进来，对象还在变，搜索引擎还不能返回旧数据。Weaviate 的做法不是"停写、拷目录、再开写"，而是把搬移做成一个由 Raft 登记、由目标节点驱动的多阶段操作：先在源节点上开一份"变更捕获日志"（`ChangeLog`，源码里简称 CCL），再把分片文件快照整份拉过去，然后盯着目标节点的消费进度，从日志里把这段时间发生的新写入一条条重放到目标，最后把目标节点写进分片映射（sharding state）、把源节点摘掉。

这一页讲的就是这条链：操作的五种转移类型与七个状态、谁决定每一步能走多远、什么时候目标节点才被算作"可路由的副本"、源节点的数据什么时候才真正不再被写、以及取消一个搬移时哪些东西被清理、哪些绝不能清理。

<figure class="wiki-viz" data-viz="weaviate-shard-move-states" data-kind="step-machine" data-title="分片搬移状态机：MOVE 走七步，COPY 少两步"></figure>

<figure class="wiki-viz" data-viz="weaviate-shard-move-sequence" data-kind="sequence-diagram" data-title="一次 MOVE 的跨节点时序：快照、变更日志与封口"></figure>

<figure class="wiki-viz" data-viz="weaviate-shard-move-failpath" data-kind="flow-chart" data-title="迁移失败或取消时的分叉：重试、取消清理与保留"></figure>

## 一句话职责

`CopyOpConsumer` 在目标节点上把一条 `ShardReplicationOp` 从 `REGISTERED` 推到终态：经 `HYDRATING` 启动变更捕获并整份拷贝文件、`FINALIZING` 加载目标分片并把日志追到一个 LSN 快照、`INTEGRATING` 等全集群看到该状态后做封口重放；COPY 至此到 `READY`，MOVE 还要过 `DEHYDRATING` 把源副本从分片映射里删掉。`ShardReplicationFSM` 则在所有节点维护这份操作表，并让 `FilterOneShardReplicasRead`/`FilterOneShardReplicasWrite` 按状态决定哪些副本可以收发请求。

## 机制是什么

### 三个名字：COPY、MOVE、SELF_RECOVERY

`ShardReplicationTransferType` 只有三个取值：`COPY`、`MOVE`、`SELF_RECOVERY`。同一个请求 `ReplicationReplicateShardRequest` 带上 `SourceNode`、`SourceCollection`、`SourceShard`、`TargetNode` 与 `TransferType`，FSM 里就多出一条 `ShardReplicationOp`。三者在 `consumer.go` 里走的是同一套状态机，但结局不同：

- `COPY`：把一片复制到目标节点，源节点保留。目标节点走完 `INTEGRATING` 直接进 `READY`。
- `MOVE`：复制完还要把源节点从分片映射里删掉。`nextStateAfterIntegrating` 对 `MOVE` 返回 `DEHYDRATING`，只有 DEHYDRATING 收敛之后才 `DeleteReplicaFromShard`，然后才是 `READY`。
- `SELF_RECOVERY`：目标节点**本来就是**该分片的副本，只是数据要重建。校验函数 `ValidateReplicationReplicateShard` 专门放行这种情况（普通 COPY/MOVE 要求目标节点不在副本列表里）；拷贝落地到 `<shard>.recovering/` 目录，`processFinalizingOp` 走 `PromoteRecoveryFolder` 与 `PromoteRecoveredShard` 而不是 `LoadLocalShard`，并额外等一个"不可取消点"（`awaitPointOfNoReturn`）才提升。

### 状态与它们的排序

`ShardReplicationState` 的取值与 `StateRank` 的排序一致：`REGISTERED`(1) → `HYDRATING`(2) → `FINALIZING`(3) → `INTEGRATING`(4) → `DEHYDRATING`(5) → `READY`(6)，另有 `CANCELLED` 排 0——它永远排在不满足任何收敛检查的位置。每个节点把自己已经应用到的状态广播给 leader，记进操作状态的 `PerNodeState` 映射（`NodeReachedState` 只允许单调前进：`StateRank(c.State) > StateRank(status.PerNodeState[c.NodeId])` 才覆盖）。消费循环用 `waitForAllNodesAtLeast(ctx, opID, target)` 轮询 `ReplicationAllPeersAtLeast`，直到所有节点都报告至少到达某个状态才继续。

### 谁在驱动状态机

操作状态由 `ShardReplicationFSM` 持有（在 Raft 状态机内，可做快照），真正的动作由目标节点上的 `ShardReplicationEngine` 执行：它的 producer 从 leader 拉取"以本节点为目标"的操作，送进有界通道 `opsChan`，consumer 用一组 worker 取走并派发到各状态处理函数。消费者对每个操作只跑一个 worker（`ongoingOps.LoadOrStore` 防重入），每次启动前还向 leader 复核一次当前状态，避免处理过期快照。`ShardReplicationEngine` 的注释写得很直白：它只处理以本节点为目标的搬移操作，pull 模式，通道满就形成背压。

### 路由过滤：状态怎样变成"能不能读写"

`FilterOneShardReplicasRead` 与 `FilterOneShardReplicasWrite` 是 FSM 暴露给路由器的两个过滤函数：路由器拿到 schema 里的副本列表后，逐节点问"这个节点此刻能不能读/写"。`filterOneReplicaReadWrite` 的判断：

- 目标侧：操作处于 `READY`、`DEHYDRATING`、`INTEGRATING` 时，目标节点算作"可计数的读写副本"（`targetOk = true`）；处于其它状态（含 `REGISTERED`、`HYDRATING`、`FINALIZING`）则标记 `sawLive = true`，代表还在搬。若目标还有在飞的搬移且未到位，返回 `false, false`。
- 源侧：`filterOneReplicaAsSourceReadWrite` 只在一种情况下把源节点的读写都关掉——操作状态为 `DEHYDRATING`。注释解释了这个设计的动机：如果源节点自己正在被搬走（DEHYDRATING），一致性级别 ONE 的写入若落到这里会随分片一起丢掉，所以必须让路由跳过它。两种判断最后是"与"的关系，一个节点同时拥有目标记录与源记录时，两边都得放行。

### 持久化的东西

操作表与状态不是内存临时物：`ShardReplicationFSM.Snapshot` / `Restore`、以及 `ShardReplicationOpStatus`（含 `Current`、`History`、`PerNodeState`、`SchemaVersion`、`ShouldCancel`、`ShouldDelete`、`UnCancellable`）随着 Raft 一起落盘。错误也有预算：`MaxErrors = 50`，`AddError` 累计到上限后返回 `ErrMaxErrorsReached`。每次状态切换经 `UpdateReplicationOpStatus` 把旧状态推入 `History`、新建当前状态并清零错误列表。

## 数据结构长什么样

### 操作、FQDN 与状态

```
type ShardReplicationOp struct {
    ID uint64
    UUID strfmt.UUID          // 面向用户的 UUID ↔ Raft log index
    SourceShard shardFQDN     // (nodeId, collectionId, shardId)
    TargetShard shardFQDN
    TransferType api.ShardReplicationTransferType  // COPY | MOVE | SELF_RECOVERY
    StartTimeUnixMs int64
}

type ShardReplicationOpStatus struct {
    SchemaVersion uint64
    PerNodeState  map[string]api.ShardReplicationState  // 每个节点已应用到的最高状态
    Current State                                          // {State, Errors, StartTimeUnixMs}
    ShouldCancel  bool
    ShouldDelete  bool
    UnCancellable bool
    History []State                                        // 每次 ChangeState 追加
}
```

`ShardReplicationFSM` 用它建了一组二级索引：`opsById`、`opsByTargetFQDN`、`opsBySourceFQDN`、`opsByCollectionAndShard`、`idsByUuid`、`statusById`。FQDN 索引是路由过滤的关键——判断一个节点能不能读写，只需查它有没有作为源或目标的在飞搬移，不必扫整张表。`StateRank` 提供"至少到某状态"的排序语义。

### 变更捕获日志的帧格式

`changelog.Entry` 是单条变更：`Version`、`LSN`（自增）、`IsDelete`、`UpdateTimeMillis`、`UUID`（16 字节）、`Payload`（PUT 的对象二进制）。文件里的帧格式在 `entry.go` 注释里写明：

```
[1B version 当前为 0][8B LSN 大端][1B flags bit0=isDelete][8B updateTimeMillis 小端]
[16B UUID][4B payloadLen 小端][N payload][4B CRC32(IEEE) 小端，覆盖前面所有字节]
```

`DecodeFrame` 遇到半截帧（torn tail）或无更多数据时返回 `io.EOF`，语义是"到此为止，之前都有效"；CRC 不匹配则是 `ErrCRCMismatch`。`Open` 用 `O_CREATE|O_EXCL|O_WRONLY`，每个 `opID` 一个全新的 `.log` 文件，路径是分片目录下的 `changelog/<opID>.log`。日志是 bufio 缓冲、每帧刷出但不每帧 fsync——源码注释明说 V1 不承诺崩溃后仍保留已捕获的日志。`LSN` 在 `append` 里与文件写入一起分配，出错时 LSN 与 `flushedSize` 保持不变。

### 变更条目如何进日志

写入路径上的埋点是 `AppendChangeLogPut` 与 `AppendChangeLogDelete`：`shard_write_put.go` 在对象数据落进 LSM 桶之后、建哈希树之前调用前者（注释："Tee before hashtree: the bucket is the SSOT for movement catchup"）；删除与合并同样把 uuid、`updateTimeMillis`、二进制对象传给捕获日志。`Shard.changeLogs` 是一个 `atomic.Pointer[changelog.Set]`，没有在飞搬移时是 nil，此时追加是零分配的 fast path。

### 把这些结构对齐起来看

| 结构 | 关键字段 | 谁在写 | 谁在读 | 生命周期 |
|---|---|---|---|---|
| `ShardReplicationOp` | `ID`、`UUID`、`SourceShard`/`TargetShard`（FQDN）、`TransferType`、`StartTimeUnixMs` | 注册时由 `Replicate` 写入 FSM | 引擎 producer 拉取、路由过滤按源/目标 FQDN 查 | 随操作状态一起快照，直到操作被删除 |
| `ShardReplicationOpStatus` | `Current`、`History`、`Errors`、`PerNodeState`、`SchemaVersion`、`ShouldCancel`/`ShouldDelete`/`UnCancellable` | 状态迁移、错误登记、各节点上报、取消请求 | 管理员查询、消费循环的收敛等待 | 与操作同寿 |
| `changelog.Entry` | `Version`、`LSN`、`IsDelete`、`UpdateTimeMS`、`UUID`、`Payload` | 源分片在每次对象落桶后追加 | 源侧 tailer、目标侧 `OverwriteObjectsFromChangeLog` | 每次搬移一个 `.log`，封口并 Stop 后删除 |
| `ChangeLogReplayEntry` | 解码后的 LSN、UUID、时间戳、二进制载荷或删除标记 | `Drain` 解码 | 目标 `Index.OverwriteObjectsFromChangeLog` | 单批重放临时值 |

字段之间的对应关系是理解整条链的关键：操作有两条“身份”——面向用户的 `UUID`（用来查进度、取消）和内部 `ID`（Raft 日志下标，用来定位状态）。`SourceShard` 与 `TargetShard` 都是 `shardFQDN`，携带节点、集合、分片三名；同一片在两个节点上各有一个 FQDN，所以“源侧”与“目标侧”的过滤是两个独立查询。日志用 `UUID` 作对象身份、用自增 LSN 作顺序，两者都不依赖 docID：换节点后 docID 会重排，而 UUID 与 LSN 在整个搬移期间保持稳定。局部的 `PerNodeState` 则给每个节点一个单调的进度坐标，使“全集群都看到同一个阶段”成为一个可以轮询的谓词，而不是需要协调的约定。

## 怎么实现的

### 第 1 步：注册与准入校验

一次搬移从 `ReplicationReplicateShardRequest` 开始。`ValidateReplicationReplicateShard` 检查：UUID 非空；源与目标节点不同；集合存在；源节点确实是该分片的副本；目标节点不得已在副本列表中（`SELF_RECOVERY` 除外，此时反过来要求目标已经是副本）。通过之后 `ShardReplicationFSM.Replicate` 构造 `ShardReplicationOp` 并做**冲突准入** `validateReplicationAdmission`：

- `checkNoConflictingOp` 对 target 和 source 两个范围各查一遍：`CANCELLED` 的旧操作忽略；`READY` 且类型是 `COPY`/`SELF_RECOVERY` 的忽略（已经落定，不影响再搬运）；`SELF_RECOVERY` 若目标上已有任何在飞操作直接拒绝；共享某个副本的 `MOVE` 与任何在飞操作互斥；新来的 `MOVE` 也拒绝已有 `COPY` 在飞。理由写在注释里：第二个在飞操作写同一个目标目录会毁掉拷贝。
- `checkSourceNotInFlightAsTarget`：如果一个副本正作为别人的目标在飞（不是 `READY`/`CANCELLED`），不能把它当源再搬。

准入通过后插入索引、状态 `REGISTERED`。

### 第 2 步：REGISTERED → HYDRATING，先开日志再拷文件

`processRegisteredOp` 只是把状态推进到 `HYDRATING`。真正的工作在 `processHydratingOp`：

1. 多租户集合时先把租户设为 `HOT`（`UpdateTenants`），把返回的 schema 版本存进操作状态并等本节点追平（`WaitForUpdate`）。这是为了让搬移前目标节点能正确加载该租户分片。
2. **先**调 `StartChangeCapture`（源码注释强调 "Must precede CopyReplicaFiles: every write after this point lands in the log"）：它经 gRPC 调到源节点的 `IncomingStartChangeCapture`，最终在分片上 `ActivateChangeLog(ctx, opID)`——清扫孤儿日志、`O_EXCL` 新建 `.log`、登记进 `changelog.Set`。
3. **然后**才 `CopyReplicaFiles`：`Copier` 向源节点 `CreateReplicaSnapshot` 拿到本次快照的文件名清单，`prepareLocalFolder` 删掉本地残留的不在清单里的文件与空目录，再用两组 gRPC 长连接并发 worker——`metadataWorker` 取元数据、`downloadWorker` 下载文件，填满本地目标分片目录。`validateLocalFolder` 逐文件核对，最后 `AdoptArrivedMigrationRecordsInDir` 让拷过来的迁移记录改归本节点名下。
4. 若第 2、3 步任一步失败，defer 调 `StopChangeCapture` 把源日志停掉，让下一次重试从干净状态开始（不这样做，重试会在旧日志上继续追加，快照与日志的边界就乱了）。

拷贝工作造成的 目录清理与并发下载意味着这一步可能持续很久——在此期间源节点照常服务，新写入既进对象桶也进 CCL。

### 第 3 步：FINALIZING，加载分片、追到快照点、登记为目标

`processFinalizingOp` 做三件事，全都严格有序：

```go
c.leaderClient.WaitForUpdate(ctx, op.Status.SchemaVersion)     // 本地 schema 已追平
c.replicaCopier.LoadLocalShard(...)                             // 把目标分片加载起来（从拷贝好的文件）
c.replicaCopier.SnapshotChangeLogLSN(...)                      // 源日志当前 LSN 作为追平点
c.replicaCopier.TailAndApply(ctx, ..., snap)                   // 重放直到 snap
c.leaderClient.ReplicationAddReplicaToShard(...)               // 把目标节点登记进分片映射
return api.INTEGRATING, nil
```

`TailAndApply` 通过 `GetChangeLog` 开一条 gRPC 流，服务端用 `log.NewTailerWithCap(0, untilLSN)` 从 LSN=0 开始读到 `snap` 为止；消费端 `changelogdrain.Drain` 把每帧解码成 `ChangeLogReplayEntry` 交给 `Index.OverwriteObjectsFromChangeLog`，最后在目标分片上调用 `PutObjectBatch` 与 `DeleteObject` 落实。`overwrite` 的含义是不比时间戳、不比删除策略，纯按 LSN 顺序覆盖；连续 PUT 合并成一个批，遇到 DELETE 先刷待写 buffer 保证顺序。

注意把目标加进分片映射（`ReplicationAddReplicaToShard`）是在**追到快照点之后**才做的：注释解释"RAFT-add only after the target is caught up to snap"，否则刚加入路由的目标节点会读到比 FINALIZING 边界更旧的状态。若 `schemaReader.ShardReplicas` 显示目标已在副本列表里（上一次失败重试时已经加过），就跳过这次 add，走幂等路径。

### 第 4 步：INTEGRATING，等全集群看见目标，然后封口

`INTEGRATING` 是 COPY 与 MOVE 共用的"封口 + 收尾"阶段，`processIntegratingOp` 的注释写得很准确：**等到 INTEGRATING 在所有节点收敛——此刻目标在任何地方都是被计数的写副本——再做有上限的排空并封住源 CCL**。

1. `waitForAllNodesAtLeast(ctx, opID, api.INTEGRATING)`：所有节点的 `PerNodeState` 至少到 INTEGRATING。在这之前，新写入按路由可能还没落到目标。
2. `SnapshotChangeLogLSN` 取当前 LSN，再 `TailAndApply(..., snap)` 做一次有上限的追平，缩小缝隙。
3. `finalizeAndTail`：起一个**无上限**的 tailer（`untilLSN = math.MaxUint64`），同时调 `FinalizeChangeLog` 让源分片把日志封住。源侧 `Shard.FinalizeChangeLog` 先等该分片上 `replicationMap` 里"封口时刻之前已进入的 PREPARE"全部提交或中止，再调用 `log.Finalize()` 返回 `finalLSN`；tailer 读到最后并收到 EOF 后，`finalizeAndTail` 等它结束，然后 `StopChangeCapture`（失败仅告警）。重试时若 RPC 返回"日志已不存在"（`isCCLAlreadyGone` 匹配两种错误文本），视为已完成。
4. `nextStateAfterIntegrating`：MOVE 返回 `DEHYDRATING`，其它返回 `READY`。

还有一个耐人寻味的细节：封口后到达的写入不需要写屏障——源侧注释说，到 INTEGRATING 之后每条写入要么已经被路由到目标，要么对源日志的追加丢弃是无害的，所以日志追加与封口的先后不重要。

### 第 5 步：DEHYDRATING，把源摘掉

只有 MOVE 走 `processDehydratingOp`：先 `WaitForUpdate` 等 schema 追平；再读当前分片副本列表，如果源节点还在里面，就 `waitForAllNodesAtLeast(ctx, opID, api.DEHYDRATING)`，等所有节点的路由过滤器都把源节点关掉（见前文 `filterOneReplicaAsSourceReadWrite`），然后才调用 `leaderClient.DeleteReplicaFromShard(ctx, coll, shard, src)`。删除成功后返回 `READY`。源码注释说明这个顺序：**先让源侧栅栏在所有节点生效，再摘除源副本**——否则仍被路由到源的一致性 ONE 写入会在源分片消失时丢失。重试时若源已不在副本列表，直接 `READY`，所以这条路径幂等。

### 第 6 步：调度、重试与错误预算

状态处理函数由 `processStateAndTransition` 包裹：它用 `backoff.RetryWithData` 反复调用同一个处理器，直到成功或上下文结束；失败时（非取消、非可逆拒绝）把错误 `ReplicationRegisterError` 记进操作状态的当前错误列表，达到 `MaxErrors` 后由 FSM 处理。成功后调用 `ReplicationUpdateReplicaOpStatus` 让 leader 把状态推进到 `nextState`，再递归 `dispatchReplicationOp` 处理下一状态。有两类错误不打错误预算：操作被取消（`errOpCancelled`），以及 `IsReversibleRefusal` 判定的"可撤销拒绝"（例如另一端暂时不能接受），它们只让外层 worker 等下一次轮询再派发——源码注释说这是为了让一次暂时 refusal 不至于把整条搬移自动取消掉。

每个操作在启动时有 `opTimeout` 的超时上下文，超时后 worker 记失败、释放令牌；`Consume` 里用 `tokens` 通道限制同时活跃的 worker 数（`maxWorkers`），通道满就是背压。worker 在真正开始前会向 leader 复核当前状态，状态已变就跳过——因为 producer 送来的状态快照可能已经过时。

### 第 7 步：取消与清理

取消不在状态机里新增中间态，而是 `cancelOp` 在状态机之外处理：给 20 秒清理上下文，依次 `StopChangeCapture`（源日志）、`ReleaseReplicaSnapshot`（源快照）、`dropCancelledOpTargetShard`（删目标分片残留）。后者有三道守卫：目标必须是自己；操作确实处于取消/删除；重新读 `ShardReplicas` 确认**本节点此刻不是该分片的副本**——若已有更新操作重新拿到该分片，删除会抹掉一个活的副本，因此拒绝。若只是取消就通知 `ReplicationCancellationComplete`；若还要求删除就 `ReplicationRemoveReplicaOp`。

哪些时点不能取消？`UnCancellable` 在 `SELF_RECOVERY` 进入 `FINALIZING` 时被 `UpdateReplicationOpStatus` 置真；`CancelReplication` 看到它为真就返回 `ErrCancellationImpossible`。注释解释了原因：FINALIZING 会把 `.recovering` 内容提升覆盖到活目录，此后取消会让一个没有追平的副本重新回到路由里。

## 一次操作里数据怎么变

以一次 MOVE 为例，按时间线列出每一步之后**谁持有数据、谁被路由**：

1. 操作注册为 `REGISTERED`。分片映射尚未改变：源节点是唯一副本，写入都到源节点。目标节点什么也没有。
2. `HYDRATING` 开始：源分片 `ActivateChangeLog(opID)` 新建一份 `.log`；之后源上的每次 PUT/DELETE 在落进 LSM 桶之后被 `AppendChangeLogPut/Delete` 追加一帧（带 LSN、UUID、时间戳）。同时目标节点按快照文件清单逐个下载到自己的分片目录——下载的数据只到快照那一刻。
3. 快照拷贝完成、`validateLocalFolder` 通过。目标分片目录里是"某一时刻的源"，源上发起捕获之后的写入只存在于 `.log` 中。
4. `FINALIZING`：目标分片被 `LoadLocalShard` 加载（桶与索引从文件重建）；`SnapshotChangeLogLSN` 取当前 LSN `S1`；`TailAndApply(0..S1)` 把日志重放到目标，每条 PUT 变成 `PutObjectBatch`、每条 DELETE 变成 `DeleteObject`。随后 `ReplicationAddReplicaToShard`：**分片映射里出现目标节点**，FSM 状态转 `INTEGRATING`。
5. `INTEGRATING`：此时路由过滤认为目标节点可以读写（`targetOk` 来自 INTEGRATING），而源节点也仍可读写。等所有节点看到 INTEGRATING 后，再取一次 LSN `S2` 追平，然后 `FinalizeChangeLog`：源侧等 PREPARE 清空、封住日志、返回 `finalLSN`；无上限 tailer 把到封口为止的所有帧重放完，`StopChangeCapture` 停日志删文件。状态转 `DEHYDRATING`。
6. `DEHYDRATING`：所有节点的 `filterOneReplicaAsSourceReadWrite` 对源节点返回 `(false, false)`——路由此时只把写入（以及读取）发给目标。等这一状态在全集群收敛后，`DeleteReplicaFromShard` 把源节点从分片映射里删除。状态 `READY`。若在 `DeleteReplicaFromShard` 之前整个流程被打断，重启后重试：日志已被封口/删除时视为排空完成，源还在副本列表里就再摘一次。
7. 操作到达 `READY` 后不再驱动任何动作。源节点目录里的分片文件如何处理不在这条链的职责范围里（状态机的终点是路由与映射的收敛）；只有取消路径才会显式调用 `DropLocalShard`。

再把崩溃与重试这条时间线单独走一遍，因为它决定"数据不丢"这条承诺到底靠什么兜底。若崩溃发生在第 4 步的重放中途（日志追到 S1 一半），重启后 `FINALIZING` 的处理器会重新执行：`WaitForUpdate` 先确保本节点 schema 追平，`LoadLocalShard` 是幂等的（已加载的分片会被识别），重新 `SnapshotChangeLogLSN` 取到的 S1 只会更大，`TailAndApply(0..S1)` 又把日志从头重放一遍。覆盖写语义让"重放两次"与"重放一次"结果相同，所以崩溃点在日志的哪里都不影响最终一致——只要日志本身还在。若崩溃发生在 `FinalizeChangeLog` 封口之后，日志文件里已没有新帧可追加，但 `isCCLAlreadyGone` 把"日志已不存在"当成"已排空"，于是重试不会再等任何新写入，直接跳到 `ReplicationAddReplicaToShard` 的幂等检查（`schemaReader.ShardReplicas` 若已含目标就跳过）。若崩溃发生在 `DEHYDRATING` 摘源之前，源节点仍被路由过滤关着，重试重新读一遍副本列表，发现源还在就再 `waitForAllNodesAtLeast(DEHYDRATING)` 再摘一次。这四条路径合起来解释了为什么状态机里的每个动作要么幂等、要么可以用"读当前映射再决定"重新推导。

还有一层与搬移并行的保护：`shard_replication.go` 里 `preparePutObject` / `preparePutObjects` 在提交前会做配额检查 `checkReplicaObjectCap`，而它对"本节点正作为目标在飞搬移该分片"的情况**放行**。注释的理由是：一致性级别 ONE 的写入如果被配额拒掉，可能只提交在源上，而 MOVE 随后会删掉源。也就是说搬移期间目标节点承担接收写入的职责，容量检查让位于不丢写。这与路由过滤器对 `INTEGRATING` 目标的放行是同一个思路的两处落地。

## 关键取舍

**"先开日志再拷贝"。** 快照和日志之间必须有一个先后次序，否则边界处的写入会既不在快照里、也不在日志里。Weaviate 选的是：开日志在前，快照在后。于是快照可能已包含日志前几帧对应的一些写入，重放到目标时是覆盖式写，幂等无害；反过来则会漏数据。消费端的 `tailer` 从 LSN 0 读到 `untilLSN`，不试图跳过"快照可能已包含"的部分，也是因为覆盖写不要求去重。

**"等全集群收敛再封口，而不是本节点一完成就切"。** `waitForAllNodesAtLeast` 依赖 `PerNodeState`——每个节点通过 Raft 广播自己已应用到的最高状态，单调累加。若不等收敛，某个节点可能仍按旧路由往源发写、或者仍按旧映射读源；封口和摘源都可能丢掉这些请求。代价是这条链的多轮 100ms 轮询 `ReplicationAllPeersAtLeast`，以及一个节点落后时整条搬移被它拖住。

**"源侧在 DEHYDRATING 才不可路由，而不是一进入 MOVE 就不可路由"。** 如果一开始就关闭源节点，正在进行的拷贝期间读写的副本数就会少一个，等于拿可用性换一致性。只有在目标已纳入副本集、封口完成、所有节点都看到 DEHYDRATING 之后，才把源从副本集里删掉，中间任何时刻可用副本数都不减少。`INTEGRATING` 即可路由目标、`DEHYDRATING` 才停止源，这中间的窗口里两个副本都在服务，是多一份冗余换切换无空窗。

**"错误预算 50 次，但可逆拒绝不计入"。** 一个状态处理器反复失败会耗尽错误预算，最终可能触发自动取消；`IsReversibleRefusal` 判定的暂时性拒绝（比如租户还没激活）被排除在预算之外，只做退避重试。取消则是另一条路：`cancelOp` 清理资源，但 `dropCancelledOpTargetShard` 用重新读映射的守卫来确保不会删掉一个已经转正的副本。

**"变更日志不 fsync"。** `changelog/log.go` 的注释直接承认 V1 不承诺崩溃存活：bufio 每帧 flush 但不逐帧 fsync。这意味着节点崩溃后已捕获的日志可能丢一部分，搬移不会因此在静默里完成——错误与重试路径会处理；但这不是一份可以做"崩溃后从任意 LSN 恢复"的持久日志，而是一份围绕在飞搬移生命周期的临时数据。

## 边界与常见误解

**误解一：以为搬移期间源节点一直可以读写。** `MOVE` 进入 `DEHYDRATING` 后，源节点的读与写都会被 `filterOneReplicaAsSourceReadWrite` 关掉，等全集群收敛后才摘除。所以"在线"指的是整个拷贝与追平阶段不停服务不减少副本，而不是每一步都保持源节点可写。

**误解二：以为全量拷贝完成后就可以立刻切流。** 切流发生在 `INTEGRATING` 后半段：先等所有节点看见 INTEGRATING，再取 LSN 快照、追平、封口日志、排空 tailer，然后才进入 DEHYDRATING 并摘源。这中间的目标是"日志里每一帧都落在目标上、源侧封口前的 PREPARE 都已了结"。

**误解三：以为检查点或校验和对账决定能否切流。** 这条链路里没有"比较源与目标的数据再决定"的步骤；保证一致靠的是日志以 LSN 有序重放与封口语义，路由与映射切换靠 Raft 的一致性。`SELF_RECOVERY` 的 promote 也只需等 FSM 的不可取消点，而不是哈希比对。

**误解四：以为取消总能成功。** `UnCancellable` 后拒绝取消，通常是 `SELF_RECOVERY` 已进入 `FINALIZING` 之后；取消的清理也有边界：`dropCancelledOpTargetShard` 读到"本节点已是副本"时会拒绝删除目标分片。

**误解五：以为 `PerNodeState` 是 leader 去查每个节点。** 它由各节点在状态应用后通过 `UpdateReplicaOpStatus` / `ReplicationUpdateOpStateRequest` 上报，经 Raft 复制到每个节点的 FSM；`NodeReachedState` 只接受排名更高的值，所以重放的旧广播不会回退它。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `cluster/proto/api/shard_requests.go` | `ShardReplicationState` / `StateRank` / `ReplicationReplicateShardRequest` | 状态枚举、排序语义、注册请求形状 |
| `cluster/replication/shard_replication_fsm.go` | `ShardReplicationFSM` / `FilterOneShardReplicasRead` / `FilterOneShardReplicasWrite` | 操作索引与按状态过滤读写副本 |
| `cluster/replication/shard_replication_apply.go` | `Replicate` / `validateReplicationAdmission` / `UpdateReplicationOpStatus` | 准入冲突检查与状态推进 |
| `cluster/replication/shard_replication_op_state.go` | `ShardReplicationOpStatus` / `MaxErrors` / `AddError` / `ChangeState` | 操作状态、历史、错误预算 |
| `cluster/replication/consumer.go` | `processHydratingOp` / `processFinalizingOp` / `processIntegratingOp` / `processDehydratingOp` / `finalizeAndTail` / `cancelOp` | 状态机各阶段动作与取消清理 |
| `cluster/replication/validate.go` | `ValidateReplicationReplicateShard` | 源在、目标不在（SELF_RECOVERY 反之）等准入 |
| `cluster/replication/copier/copier.go` | `CopyReplicaFilesToLocalShard` / `prepareLocalFolder` / `validateLocalFolder` | 快照清单拉取、并发下载、本地清理与校验 |
| `cluster/replication/copier/copier_changelog.go` | `StartChangeCapture` / `TailAndApply` / `FinalizeChangeLog` / `SnapshotChangeLogLSN` | 日志控制与追平 |
| `cluster/replication/changelog/log.go` | `ChangeLog` / `append` / `Finalize` / `NewTailerWithCap` | 每操作一份追加日志、LSN、封口 |
| `adapters/repos/db/replication.go` | `IncomingStartChangeCapture` / `OverwriteObjectsFromChangeLog` | 服务端 jobs 与目标重放实现 |
| `adapters/repos/db/shard_changelog.go` | `ActivateChangeLog` / `AppendChangeLogPut` / `AppendChangeLogDelete` | 分片上日志的创建与写入埋点 |

## 参考

- [Weaviate 文档：复制与节点故障](https://docs.weaviate.io/weaviate/concepts/replication-architecture)：副本与分片搬移的用户视角说明。
- [Weaviate 源码：cluster/replication/consumer.go](https://github.com/weaviate/weaviate/blob/main/cluster/replication/consumer.go)：状态机消费者与各阶段动作。
- [Weaviate 源码：cluster/replication/copier](https://github.com/weaviate/weaviate/tree/main/cluster/replication/copier)：文件快照拷贝与变更日志追平。
- [Weaviate 源码：adapters/repos/db/shard_changelog.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/shard_changelog.go)：源分片侧的变更捕获。

## 与主核 / AI 的关系

分片搬移是"用副本集冗余把一次数据迁移做成无感切换"的教科书式实现，对任何需要在线迁移分片或索引的系统有三条可迁移经验。其一，**先写审计日志再拷贝快照**——全量拷贝与增量追平的分界必须由一份"从某个时刻起、按序编号的变更流"来定义，否则边界处的写入必然落在缝隙里；日志有 LSN、记录有序重放、封口动作幂等（日志已不存在视为已排空），这些细节让重试变得安全。其二，**用"状态位不是布尔值"表达路由可用性**——`INTEGRATING` 已让目标可路由、`DEHYDRATING` 才让源不可路由，中间的冗余窗口是可用性的来源；把路由判断做成对状态排序的函数（`StateRank`、`waitForAllNodesAtLeast`）而不是"迁移中/非迁移中"两态，才能让每个节点独立、单调、可重放地做出一致判断。其三，**清理与取消要有反向守卫**——`dropCancelledOpTargetShard` 在删除前重读映射确认自己不是副本，这种"取消的清理操作也要先验证自己仍有资格做"的模式，在向量库里做重平衡、合并、分区迁移时同样必须：一个过期的取消不能删掉刚转正的数据。
