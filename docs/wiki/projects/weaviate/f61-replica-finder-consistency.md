---
project: weaviate
feature: replica-finder-consistency
title: 副本 Finder：一致性级别如何决定读写等待
page_type: feature
schema_version: 2
refs:
  - path: usecases/replica/finder.go
    symbols: [Finder, NewFinder, GetOne, FindUUIDs, CheckConsistency, Exists, NodeObject, CountObjects, senderReply, findOneReply, existReply]
  - path: usecases/replica/coordinator.go
    symbols: [coordinator, NewReadCoordinator, NewWriteCoordinator, broadcast, commitAll, read, Push, Pull, pull, replicaCannotServe, hostRetry, prepareAbortError, limitAbort]
  - path: usecases/replica/replicator.go
    symbols: [Replicator, NewReplicator, PutObject, MergeObject, DeleteObject, PutObjects, DeleteObjects, AddReferences, simpleCommit, readSimpleResponse, flattenErrors]
  - path: usecases/replica/finder_stream.go
    symbols: [finderStream, readOne, readExistence, readBatchPart, tuple, Vote, BatchReply]
  - path: usecases/replica/transport.go
    symbols: [Client, WClient, RClient, SimpleResponse, RequestKey, SchemaVersionKey]
  - path: cluster/router/types/consistency_level.go
    symbols: [ConsistencyLevel, ConsistencyLevelOne, ConsistencyLevelQuorum, ConsistencyLevelAll, ToInt]
  - path: cluster/router/types/replicaset.go
    symbols: [validateReplicaSetConsistency, ReadReplicaSet, WriteReplicaSet]
  - path: cluster/router/router.go
    symbols: [buildReplicas, preferredNode, buildReadRoutingPlan, buildWriteRoutingPlan]
  - path: adapters/repos/db/index.go
    symbols: [shardHasMultipleReplicasWrite, anyShardHasMultipleReplicasRead, defaultConsistency, IncomingPutObject]
---

# 副本 Finder：一致性级别如何决定读写等待

## 先讲个场景

一个 Collection 的复制因子设为 3，一份对象的三个副本散在三台节点上。客户端用 `QUORUM` 写进一条新对象，再立刻用 `QUORUM` 按 UUID 读回来，读到的却还是旧值；换成 `ONE` 之后时新时旧。用户以为把级别调高就能“保证读到最新”。源码给出的画面完全不同：Finder 的计划里根本没有“跨节点串行锁住新写入”的步骤，它做的事是按级别去询问若干副本，对同一对象的多个回复投票；票不够或者票不一致时，把问题交给 repairer。理解 Finder 的关键不在于背 Consistency 枚举，而在于分清三件事：读回执在等什么，写回执在等什么，以及谁在什么情况下把答案改成返回错误。

这一页沿着 `usecases/replica` 包里的 Finder、Replicator、coordinator 与 finderStream 四个角色，讲清从 `GetOne` / `PutObject` 一次调用到副本回执的内部结构、级别到数字的换算、广播与投票的具体实现、常被误解的多数派保证，以及它们的边界。

<figure class="wiki-viz" data-viz="weaviate-finder-majority-write-sequence" data-kind="sequence-diagram" data-title="多数派写确认：三副本的准备、提交与回执"></figure>

## 一句话职责

Finder 负责按一致性级别向路由选出的副本读取对象、存在性、计数与差异摘要；Replicator 在 Finder 之上做多副本写入的协调；两者共用 `coordinator.go` 的两阶段 Push 与 Pull 拉取，以及 `finderStream` 里的投票裁决。

## 机制是什么

### 它解决什么

**第一，把逻辑一致性映射为可计数的副本回执。** 用户写 `ONE`、`QUORUM`、`ALL`，协调者只需要知道要等几个成功的远程调用。`types.ConsistencyLevel.ToInt(n)` 把级别换算成数字，路由计划里的 `IntConsistencyLevel` 就是这个数字。协调者 `coordinator.read` 拿到回复就按 hook 决定是否减一，减到零就立刻返回、不再等剩余节点。级别并不改变数据本身，只改变要凑够多少份回答。

**第二，并行发出请求并按需回退到备用副本。** `coordinator.pull` 不会一上来就问全部副本：先只给 level 个 worker 分配初始节点，其余节点放在 `hostRetryQueue` 里作为后备；某个 worker 失败时从队列取下一个节点重试。这既让 ONE 级别的读只碰一台，也让主节点超时时可以换副本而不是原地空等。`preferredNode` 把 `DirectCandidateNode` 或本机排在副本列表首位，worker 0 的 FullRead 因此优先落到这个节点。

**第三，在回程增加一层投票而不是直接返回第一份回复。** `finderStream.readOne` 维护一组 `votes`，每来一条回复就与已有投票比较 `UpdateTime`；`ack` 达到 level 的票胜出，若票上 `Deleted` 为真就直接返回不存在。检索路径拿到对象后，若 `anyShardHasMultipleReplicasRead` 为真就调 `CheckConsistency` 与已有对象比对；`checkShardConsistency` 把本地对象的时间戳直接包装成 `DigestData`，以 `IsCallerCopy=true` 让 worker 0 不再远程拉摘要，其余副本走 `DigestReads` 补票。它不做一致性比对：`readOne` 直接数 `UpdateTime` 相同的票，以多数定胜者；`repairOne` 则挑 `lastUTime` 最大的副本作获胜者，并拿它的全文向时间戳更旧的票发 `Overwrite`。若获胜者票上为删且策略是 `DeleteOnConflict`，用这次删除的时间向落后的票写墓碑；既为删又不是 `TimeBasedResolution` 时，返回 `ErrConflictExistOrDeleted`，上层 GetOne 把这种错误转成对已删对象的脏读错误。候选回复出错会立刻向 `resultCh` 送 `ReadError`，不继续凑票。票不齐时由 repairer 选出最新更新时间的获胜者，而不是挑票数最多的一台。

### 它不解决什么

Finder 与 Replicator 的协调不是 Raft 或 ZAB 式的共识日志，没有 leader、任期与复制日志。写协调者是“广发准备、收集到门槛后提交、提交回执再计数”；读协调者是“按门槛拉取、投票、必要时修复”。它只对返回路径和调用方可见的延迟负责，不维护单对象线性化读，在途请求等待收尾，而记述投票与修复的规则可以让另一台节点重放更正。**写入确认不等于已经查明所有副本都相同，也不等于此刻所有读取都能看到同一版本。**

### 上下游是谁

- 配置与路由：`cluster/router/router.go` 的 `buildWriteRoutingPlan` 与 `buildReadRoutingPlan` 从 `FilterOneShardReplicasRead` / `Write` 过滤出副本集合；`buildReplicas` 逐个解析节点主机地址。
- 调用判断：`adapters/repos/db/index.go` 的 `shardHasMultipleReplicasWrite` 决定走 `replicator.PutObject` 还是直接写本地分片；`anyShardHasMultipleReplicasRead` 决定检索与批量读后是否调 `CheckConsistency`。
- 协调器：`usecases/replica/coordinator.go` 泛型 `coordinator[T, R]`，同时被 `NewWriteCoordinator` 与 `NewReadCoordinator` 实例化。
- 流与修复：`finder_stream.go` 的 `readOne`、`readExistence`、`readBatchPart`；`repairer.go` 的 `repairOne`、`repairExist`、`repairBatchPart`。
- 总线：`transport.go` 的 `Client` 接口，RPC 的请求标识 `RequestKey`、`SchemaVersionKey`。

## 数据结构长什么样

### 枚举、路由计划与副本集合

`ConsistencyLevel` 名义上是三个字符串常量 `ONE`、`QUORUM`、`ALL`；`ToInt` 用 `n/2 + 1` 算多数派，`ALL` 返回 `n`，其余走 `default` 返回 1。它不是可随意扩展的开放枚举：路由校验里 `QUORUM` 与 `ALL` 要求至少原始副本数的多数可达，其余级别只要求 1；`validateReplicaSetConsistency` 对 `QUORUM` 还要把解析值换成原本 `replicaCounts` 里的 n。结果进 `ReadRoutingPlan` 或 `WriteRoutingPlan` 的 `IntConsistencyLevel` 供协调者使用。

### 协调器与请求归属

`coordinator[T, R]` 内嵌 `Client`、持有 `Router`、`metrics`、`log`、`Class`、`Shard`、`TxID`、`deletionStrategy`、两个 Pull 退避时长，以及 `skipReachabilityCheck`（只有 `CountObjects` 设置）。`TxID` 是生成请求 ID 的锚点：两阶段里发往同一副本的 Prepare 与 Commit 都带它，副本才能在 Incoming 那边把第一批操作先挂起、等 Commit 再落盘或 Abort 丢弃。副本状态机本身由 `usecases/cluster` 侧的接收入口驱动，Finder 只负责凑够回执。

### 回复与投票

`senderReply[T]` 有 `sender` 主机、`Version`、`Data`、`UpdateTime` 与 `DigestRead` 五个字段；`findOneReply` 即 `senderReply[Replica]`，`existReply` 则是 `Sender` 加 `types.RepairResponse`。`finderStream.readOne` 内部用 `ObjTuple`（`Sender`、`UTime`、`O`、`ack`、`err`）保存每份回复的投票计数。批量规则更细：`BatchReply` 里 `DigestData` 是每条请求对应的 `RepairResponse` 数组，`Vote` 带 `Count []int` 每个对象独立的票数；`IsLocal` 标出发起方已经持有的本地副本，`contentIdx` 指向它，供修复时复用已取到的内容。

### 投票条目与批量统计的字段差异

单对象读的投票类型 `ObjTuple` 在 `finder_stream.go` 里由泛型 `tuple[Replica]` 实例化，含发送者 `Sender`、更新时间 `UTime`、对象 `O`、票数 `ack` 与 `err` 五个成员；`ObjResult` 是 `Result[*storobj.Object]`，即 `Value` 为可空对象、`Err` 为错误的返回容器。存在性检查的 `BoolTuple` 来自 `tuple[types.RepairResponse]`，因此 `O` 实际是带 `ID`、`Version`、`UpdateTime`、`Deleted` 的摘要结构而非对象。批量版本完全改用切片：`Vote.Count[i]` 只给第 i 个请求对象计数，`BatchReply.UpdateTimeAt(idx)` 从 `DigestData[idx]` 取时间；`readBatchPart` 在全部对象都已一致时把 `IsConsistent` 设在候选对象数组里，并不把新版本的数据就地回写；摘要里的版本与更新时间只供判断和修复使用。`coordinator` 的回执格式也不同：写路径用 `Result[T]` 包装 `Value` 和 `Err`，准备阶段的值是副本地址字符串，提交阶段是 `SimpleResponse` 或批量响应；读路径值是上游的 `findOneReply` 或 `existReply`。一份摘要与一份全文的区别不在 `Replica` 能装下多少字段，而在取回它的调用：摘要来自 `DigestReads` 只给 ID、删除标记、版本与更新时间；全文来自 `FullRead` 带对象载荷与所需投影属性。`GetOne` 的 op 在 `fullRead=false` 时用 `DigestReads` 返回的 `RepairResponse` 构造 `Replica{ID, Deleted, LastUpdateTimeUnixMilli}`，`senderReply.Version` 与 `UpdateTime` 另取摘要的 `x.Version` 与 `x.UpdateTime`，并标 `DigestRead=true`；全文分支调用 `FullRead` 后从 `r.UpdateTime()` 取更新时刻，`Version` 字段留零。投票只按回复外层的 `UTime` 判断相同与否，既不解析载荷，也不因删除标记而跳过摘要的不同版本；`Deleted` 到该票凑满门槛时才参与判定。`CheckConsistency` 的批量输入同样如此构造：`createBatch` 先给候选数组编索引，`clusterObjectByShard` 按分片聚合，避免不同分片混合投票；`ShardPart` 里的 `DigestData` 重用原对象的版本与更新时间，后续修补用 `batch.Node` 的首选地址把 worker 0 定位到持有原对象的副本。

<figure class="wiki-viz" data-viz="weaviate-finder-consistency-quorum-branch" data-kind="flow-chart" data-title="ONE / QUORUM / ALL 到 IntConsistencyLevel 的分支"></figure>

## 怎么实现的

### 写入口：Replicator 与多副本分流

`NewReplicator` 内部创建一个 `Finder` 并内嵌在 `Replicator` 里，另配 `inflight` 与请求计数器。`PutObject` 计算 `requestID(opPutObject)`，注册在途写后 defer 注销，再 `NewWriteCoordinator` 构造协调器。`isReady` 调 `client.PutObject`，成功后看 `FirstError`。同一套骨架被 `MergeObject`、`DeleteObject`、`PutObjects`、`DeleteObjects` 与 `AddReferences` 复用，差别在 op、回执形状和结果扁平化器：单个写用 `readSimpleResponse` 与 `flattenErrors`；批量删除用 `readDeleteBatchResponse` 与 `flattenDeletions`。`Index` 只有在 `shardHasMultipleReplicasWrite` 为真时进入这条路，否则单副本直接本地写或远程写，不经过协调器。

### 两阶段写：broadcast、commitAll 与 read

`coordinator.Push` 先 `BuildWriteRoutingPlan` 取 `IntConsistencyLevel` 并记录日志，随后把 `broadcast` 的结果连到 `commitAll`，交给 `c.read`。`broadcast` 先向所有人并发调 `readyOp`，用带缓冲 `len(replicas)` 的通道收准备结果；成功的回执在 `actives` 里缓存直到够数，达到门槛后连同样本逐条把结果送给 `commitAll`。`commitAll` 对每条成功准备起一个 goroutine 调 `commitOp`，成功的提交计入 `successful`，所有回应写进 `replyCh`；结束回调 `callback(successful, abortErr)` 按成功数是全部、部分还是零记录不同的写成功计数并观察写耗时。`c.read` 对每个结果调 `onResult`，`shouldDecreaseLevel` 为真才减门槛；一旦为 0 返回 `onFlatten`。

### 写失败的分支与专门的 Abort

准备失败、配额拒绝与超时各有不同处理。`broadcast` 对失败回执追加 `annotateReplicaErr` 带出副本名，配额拒绝进 `refusals`，`logLimitRefusals` 以节流器记录；如果凑不够 level，就发 `prepareAbortError`，当拒绝数超过容错数且错误全为配额拒绝时 `limitOnly` 为真，可供上层返回配额错误而不仅是够不够副本。代价是未凑齐多数时 `broadcast` 对全部目标节点发 Abort 并返回错误，准备数据需要回滚；超时慢并不等于已提交。`replicator.PutObject` 若 `firstError(rs)` 是配额拒绝会改返回 `limitAbort` 对应的 `LimitExceededError`。错误包装见 `coordinator.go` 的 `prepareAbortError` 与 `limitAbort`；回滚 RPC 是 `Client.Abort`。

### 读入口：Finder 的四种角色

`NewFinder` 构造一个 `Finder`，它只持 router、nodeResolver、nodeName 与内嵌 `finderStream`（其中含一个 repairer 和 log）。`GetOne` 建 ReadCoordinator，op 按 `fullRead` 决定走 `FullRead` 还是 `DigestReads` 构造 `findOneReply`，`Pull` 拿到回复流与 level，`readOne` 出来的结果再经 `Replica errors.MsgCLevel` 包装。`Exists`、`CountObjects` 与 `FindUUIDs` 各有专用 op：`Exists` 只发 `DigestReads`，`FindUUIDs` 收集全部 UUID 去重再截 limit。`FindUUIDs` 在达到 level 后只读已放入通道的回复，未成功的副本不进结果，至少一个成功才返回，否则返回聚合错误；它不是去重前按级别投票单对象。

### Pull 的 worker：初选、队列与背压结束

`Pull` 用 `BuildRoutingPlanOptions(shard, shard, cl, directCandidate)`，置 `AllowTenantActivation=true`，再 `BuildReadRoutingPlan`、`pull`。后者的 `replyCh` 缓冲长度等于 level，而不是总副本数；通道只有容量允许的门槛份回执进入。`pull` 只启 level 个 worker，前 level 个 host 给它们，后列 host 只作后备。worker 0 的第一个调用 `fullRead=true`，其余及后备调用返回 `DigestReads` 的摘要。成功 worker 向 `replyCh` 写入并调 `hostSettled`。失败若是 `replicaCannotServe`（节点未就绪、本地索引未就绪、维护中、分片恢复中）该 host 被丢弃不再重试，避免等待一个已知不可能就绪的服务；其它失败送回队列等待。`candidates` 计数到零调用 `noCandidatesLeft`，避免所有候选都跑完还有 worker 永久阻塞在空队列上。

### 投票裁决的细节

`readOne` 对每条回复把 `ack` 加到与它 `UpdateTime` 相同的已有投票上；一个回复可能与该条旧票相同但不等于别的票，代码只给时间戳相等的票计数。票达标时，若 `Deleted` 为真返回 `(nil, nil)`，否则只有该票是 `contentIdx` 的全文才直接返回；否则等到通道关闭交 `repairOne` 裁决并修补。`readExistence` 同样按 `UpdateTime` 计票，判定为 `!Deleted && UpdateTime != 0`；票不齐时调用 `repairExist`，由它取 `lastUTime` 最大的获胜副本的全文，向落后的票发 `Overwrite`。单次 `readOne` 或 `readExistence` 中任一回复有错误会立刻把 `ReadError` 送进结果通道，而不是把它视为一张坏票继续等；而批量 `readBatchPart` 的错误会把 `isConsistent` 的核对交到 repairer 并计入未确认的票，最终可见标记由是否拿到足够一致的答案决定。

### 批量读的逐对象投票与不回填规则

`readBatchPart` 在每批里给每个对象维护 `Count`，累计每个 `UpdateTime` 出现的次数；只有达到 level 且本地内容恰好是胜出版本的对象数 `M` 等于批量对象数 `N` 才可善终。否则进 `repairBatchPart`，再由累计的票数检查每个对象是否达到了 `len(votes)*len(votes)` 这个基数并通过 `resolved`，两者都满足才标 `IsConsistent`。注释明确：调用方持有的对象不会被修补版本替换，因为更新的对象可能已经不满足最初检索的过滤条件；修补只是把新版本传播给落后的副本。

### 校验、共享信号量与时序边界

`finderStream` 的读取超时由 caller 传入：`GetOne` 与 `Exists` 是 20 秒，`FindUUIDs` 是 30 秒；Pull 内部每个 worker 用 `WithTimeout(candidatesCtx, timeout)` 约束单次。Push 的准备上下文注释写明它刻意不随父取消，而由 20 秒超时负责；提交阶段用 `context.Background()` 独立发起，以避免前置阶段结束后取消已发出的提交。可观测性到 `coordinator` 回调：成功所有副本、部分副本、失败分别自增；读在 Pull 结束时按成功数记对应计数，并 `ObserveReadDuration`。对象数据如何写入分片、向量与倒排属性怎样更新，由更下方的分片写入路径完成，不在本页的 Finder 调用层。

<figure class="wiki-viz" data-viz="weaviate-finder-readone-votes" data-kind="collection-state" data-title="readOne 的摘要票与内容票集合状态"></figure>

## 一次操作里数据怎么变

以三副本 QUORUM 写后读为主线。写调用进入 `PutObject` 后产生请求 ID 并登记在途；Push 得到 level 为 2，广播先发准备，节点 A、B、C 各自的 Incoming 写入只在本地暂存待提交，准备成功不等于对象已经可读。若 A、B 已成功而 C 超时，门槛已够，进入 commitAll 的只有 A、B 两条回执；commitAll 给这两台发 Commit，read 收到两份成功提交回执时降为零，`PutObject` 返回成功。客户端随后发 QUORUM 读，router 重新给副本排序，Pull 只起两个 worker，worker0 从首选拿全文，worker1 拿摘要；若两个 `UpdateTime` 都等于新写的 U，票数到 2 就直接返回。若只有一个拿到 U，另一个拿到旧版本，票都只有 1，通道结束后 `repairOne` 判定并返回较新内容；返回的对象本身已是修补裁决后的答案。再下一次读，参与过修复的副本可能已更新，未参与的第三个副本可能仍落后，故障治理要靠后续 Repairer 流程而不是指望读一次顺带改完全部。换作批量检索路径，检索在每个分片内先返回若干候选对象，`Index` 汇总后截断 limit，由 `anyShardHasMultipleReplicasRead` 为该集合构造 `CheckConsistency`；`clusterObjectByShard` 按分片分组后并发调用 `checkShardConsistency`，批里每个对象把本地的 `UpdateTime` 与 `Version` 当作一枚摘要票，`IsLocal` 标记的副本直接作为 `contentIdx`，其它节点才走摘要 RPC。票不齐时 `repairBatchPart` 从最新副本取内容，按每个对象修正落后副本；代码不让新版本覆盖调用方手上的检索结果，只依据最终是否全部回答且经 `resolved` 来判断并设置 `IsConsistent`，避免一条不再满足过滤条件的记录混入当前结果。写路径中的 `PutObjects` 与单写同用两阶段回执，区别在于 `flattenErrors` 按批中每个对象的槽位生成错误列表，`Push` 的 `batchSize` 为对象数；整批共用一个协调器实例与同一组副本确认，回执按响应中的每项错误被展平，不是每个对象独立构造两阶段流程。

## 关键取舍

- **等待数量对延迟。** ONE 只起一个 worker，不查询其余节点，慢节点落到哪台就慢由哪台决定；QUORUM 在 N=3 需要等两份，通常接受一份慢或失败；ALL 任一失败即凑不够，可用性最低但已知的副本都已被请求。
- **广播全量准备对仅查够数。** 写准备的广播会发给全部写副本，门槛只控制提交阶段的放行与等待数量，并不是给所有副本都保证最终提交成功；这样多数派可以推进，而不因落后副本阻塞前台。
- **摘要预取对全文换取。** only worker 0 拉全文，其它摘要是便宜的；一致性满足时读只需一份载荷。代价是不一致时必须再跑 repair，增加一跳在第一读返回之前。
- **不覆写调用方结果为优先。** 批量检索刻意保留调用方对象、只标记一致性，防止新版本改变过滤命中集合；需要最新真相时由上层重新发起查询。

## 边界与常见误解

- **误区：QUORUM 写成功后立刻 QUORUM 读必然看到新值。** 源码只等待多数提交回执，并不把“已经提交”的消息同步送到尚未参与本次提交的节点；这些节点仍保留旧时间戳，若被拉入下一次读会让票数不足而进入修补。修补会读取时间戳最新的副本，但只对参与本次读取的落后票发覆写，未参与的那台要等后续读取或修复流程再追平。因此提高级别只提高参与确认的副本数量，不把写后的第一次读变成全局强一致。
- **误区：票数门槛只按副本数一半向上取整。** `ToInt` 的 QUORUM 是 `n/2+1` 按原始副本数计算，路由校验会先用原始 n 的多数判断可达性；`validateReplicaSetConsistency` 对可达数少于多数的请求在计划阶段直接拒绝，不会悄悄退化为向更少节点问 ONE。
- **误区：读回执值取版本号最大的那个。** `readOne` 按相同 `UpdateTime` 的数量凑门槛；票不齐时进入 `repairOne` 取 `UTime` 最大的投票，拿该副本的全文向落后的投票发覆写。真正的版本与时间裁决、删除冲突策略都在 repairer 内，不在 `readOne` 里做 max。
- **误区：写协调器等于复制到全部副本后才成功。** `commitAll` 收到的只是进入通道的副本，`broadcast` 可能已对未多数副本发 Abort；写成功表示达到门槛若干回执成功，不是全部副本都已落盘。
- **误区：每个读都会同时问全部副本。** `pull` 初选只起 level 个 worker，其余节点留队列做后备；后者仅当某个工作节点报错并重试时才会被查询。

## 源码落点

- `usecases/replica/finder.go`：`Finder`、`NewFinder`、`GetOne`、`Exists`、`FindUUIDs`、`CheckConsistency`、`CountObjects`。
- `usecases/replica/coordinator.go`：`coordinator`、`broadcast`、`commitAll`、`Push`、`Pull`、`pull`、`read`。
- `usecases/replica/replicator.go`：`Replicator`、`PutObject`、批量写与回执扁平化。
- `usecases/replica/finder_stream.go`：`readOne`、`readExistence`、`readBatchPart`、`Vote`、`BatchReply`。
- `cluster/router/types/consistency_level.go` 与 `replicaset.go`：一致性级别到数量的映射与路由校验。
- `adapters/repos/db/index.go`：何时进入副本路径以及多副本检索后的一致性检查。

## 参考

- Weaviate 源码 [usecases/replica/finder.go](https://github.com/weaviate/weaviate/blob/main/usecases/replica/finder.go)
- Weaviate 源码 [usecases/replica/coordinator.go](https://github.com/weaviate/weaviate/blob/main/usecases/replica/coordinator.go)
- Weaviate 源码 [usecases/replica/finder_stream.go](https://github.com/weaviate/weaviate/blob/main/usecases/replica/finder_stream.go)

## 与主核 / AI 的关系

对承载会话记忆或检索索引的系统，Finder 提供了一组值得照搬的观测边界：一致性级别是可数的回执门槛，回复摘要与全文分开传输，冲突可委托给修复并在结果上标出是否一致。主核若要增加多副本查询，可以借用“路由计划内给出期望数量、协调者只按需发起、批量投票单列每个对象的票”的结构；同时需要意识到 Weaviate 的多数派回执不是线性化保证，agent 在检索到关键记忆后应立即读回并校验版本，而不是把 ONE 或 QUORUM 当成跨节点强一致的承诺。
