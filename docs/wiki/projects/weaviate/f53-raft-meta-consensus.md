---
project: weaviate
feature: raft-meta-consensus
title: 集群元数据 Raft：Schema 与分片映射共识
page_type: feature
schema_version: 2
refs:
  - path: cluster/raft.go
    symbols: [Raft, NewRaft, Open, WaitForUpdate, IsLeader, FSMHasCaughtUp, Ready, SchemaReader, ForceSnapshot]
  - path: cluster/raft_apply_endpoints.go
    symbols: [Execute, leaderErr]
  - path: cluster/store_apply.go
    symbols: [Execute, Apply, Response]
  - path: cluster/store.go
    symbols: [WaitForAppliedIndex, Leader, LeaderWithID, raftConfig, IsLeader]
  - path: cluster/schema/manager.go
    symbols: [SchemaManager, AddClass, Restore]
  - path: cluster/schema/schema.go
    symbols: [schema, addClass, metaClass]
  - path: cluster/fsm/snapshot.go
    symbols: [Snapshot]
---

# 集群元数据 Raft：Schema 与分片映射共识

## 先讲个场景

一个三节点 Weaviate 集群，运维在 node-1 上建了一个 Collection，声明了属性模式与向量配置。几乎同一时刻，一条写请求打到了 node-3——它必须按刚刚建好的模式校验对象、按分片映射算出对象该去哪。如果 node-3 还不知道这个 Collection 的存在，写就会失败，或者更糟：用旧模式写进去。Weaviate 的答案是把模式（Class）与分片映射（ShardingState）都当成集群元数据，走 Raft 共识：`Raft.Execute` 把变更编码成 `ApplyRequest` 提交，`Store.Execute` 调 `raft.Apply` 等提交回来，只有提交成功才拿到一个单调递增的 `Version`；这条日志随后在每个节点的 FSM 里由 `Store.Apply` 重放，把模式与分片映射装进本地 schema。读侧用 `WaitForUpdate` / `WaitForAppliedIndex` 等到本地追上那个版本再读，于是"建完立即可写"在集群范围内成立。这一页讲清一条元数据从提议到多数派提交、再到各节点重放的整条链：版本号从哪来、FSM 应用了什么、提交点与可见点分别在哪一刻、以及 leader 宕机后怎么靠任期与重试收敛。

## 一句话职责

把 Class 模式与 ShardingState 映射统一编码成 `ApplyRequest`，经 `Raft.Execute` 路由到 leader、`Store.Execute` 走 `raft.Apply` 提交拿到日志索引作 `Version`，再由每个节点的 `Store.Apply` 在 FSM 中确定性重放写进本地 schema；读侧靠 `WaitForUpdate` 等到本地 applied index 不小于该版本，从而保证模式与分片映射在全集群一致生效。

## 机制是什么

### 它解决什么

**第一，给模式与分片映射一个全集群一致的版本线。** 模式与分片映射是所有读写的前置依赖：字段类型决定校验、分片映射决定路由、副本列表决定写发给谁。若各节点各存一份、各自更新，就会出现"node-1 认为有这个 Collection、node-3 认为没有"的裂脑。Raft 把这些变更变成一条有序日志，每条日志的索引即 `cmd.Version`——`Store.Apply` 里显式写 `cmd.Version = l.Index`。于是"模式版本"与"Raft 日志位置"是同一个数，谁新谁旧一比就知道，不需要另造版本号体系。

**第二，把提交点与生效点分开，并让读能等到生效。** leader 的 `Store.Execute` 在 `raft.Apply(...).Error()` 返回 nil 时拿到提交结果，此时只有 leader 本地 FSM 应用了这条日志；follower 可能还在追。`Raft.WaitForUpdate(ctx, schemaVersion)` 最终落到 `Store.WaitForAppliedIndex`，它循环检查本地 `lastAppliedIndex`，直到不小于目标版本才返回。写请求带回的版本号被后续读请求用作"我至少要看到这个版本"的屏障，这就是强一致读的实现方式——不是等全局瞬时同步，而是等本地追平指定版本。

**第三，把元数据变更收敛到一个确定性状态机。** `Store.Apply(l *raft.Log)` 是 hashicorp/raft 的 FSM `Apply` 回调：它把 `l.Data` 反序列化成 `ApplyRequest`，按类型分派到 `SchemaManager` 等子系统，把结果写进本地内存状态。因为每条日志在每个节点以相同顺序、相同内容重放，且 FSM 逻辑是确定性的（源码在多处强调 "FSM-determinism contract"，要求校验函数是纯函数），所有节点最终得到相同状态。快照 `Snapshot` 把 schema、alias、RBAC、分布式任务、复制操作等一起打包，供落后节点追赶与重启恢复。

### 它不解决什么

**不实现 Raft 选主与多数派复制算法本身。** 这由 `hashicorp/raft` 库完成；Weaviate 侧只配置 `raftConfig`（心跳、选举、租约超时与 `TimeoutsMultiplier`），并在 `Execute` 收到 `raft.ErrNotLeader` / `raft.ErrLeadershipLost` 时经 backoff 重试、重新跟随 leader。把"多数派落盘后才提交"理解成 Weaviate 自己写的计数代码是错的——那是库的内部保证，Weaviate 通过 `fut.Error()` 与 `resp.Version` 观察它。

**不把数据对象走 Raft。** Raft 只承载元数据（Class、ShardingState、租户、RBAC、复制操作等）；对象与向量走 LSMKV 与副本复制流程。这也是 `Store.Apply` 里 `schemaOnly` 存在的理由——重启重放元数据日志时故意不重建 DB 数据。

**不保证读请求总能看到最新提交。** 带版本的读需要显式 `WaitForUpdate`；不带版本或走本地 FSM 的读（如 `LocalDistributedTasks`）源码注释明说可能滞后于 leader。

### 上下游是谁

- **API 层**：`Raft.Execute`（`raft_apply_endpoints.go`）是统一入口，判断本机是否 leader 决定本地执行还是转发。
- **提交层**：`Store.Execute`（`store_apply.go`）做前置校验、串行锁、`WriteTenantNodes`、`PreApplyFilter`，最后 `raft.Apply`。
- **FSM 层**：`Store.Apply`（`store_apply.go`）在每个节点重放日志，`cmd.Version = l.Index`，更新 `lastAppliedIndex` 并按需 `reloadDBFromSchema`。
- **Schema 层**：`SchemaManager.AddClass` / `apply`（`manager.go`）与 `schema.addClass`（`schema.go`）把 Class 与 ShardingState 装进 `metaClass`。
- **读一致性层**：`Raft.WaitForUpdate`（`raft.go`）→ `Store.WaitForAppliedIndex`（`store.go`），`SchemaReader` 的带版本读包装。

<figure class="wiki-viz" data-viz="weaviate-raft-commit-sequence" data-kind="sequence-diagram" data-title="一条元数据经 Raft 多数派落盘的时序图"></figure>

## 数据结构长什么样

### ApplyRequest：元数据变更的统一载体

`cluster/proto/api` 里的 `ApplyRequest` 是全部元数据变更的载体，关键字段有 `Type`（命令类型，如 `TYPE_ADD_CLASS` / `TYPE_ADD_TENANT` / `TYPE_UPDATE_CLASS`）、`Class`（目标集合名）、`SubCommand`（具体请求的序列化字节，如 `AddClassRequest`）、`Version`（提交时填的日志索引）。`Raft.Execute` 在提交前先校验 `req.Type` 对应的枚举名存在，否则 `types.ErrUnknownCommand` 直接永久拒绝、不重试。`Store.Apply` 在 FSM 侧 `proto.Unmarshal(l.Data, &cmd)` 还原它，再按 `cmd.Type` 分派。一个类型字段加一段子命令字节，让所有模式变更走同一条提交管道。子命令的形态由具体实现决定：`AddClassRequest` 里装 Class 定义与 ShardingState，`AddTenantsRequest` 装租户列表，`UpdateClassRequest` 带 `FieldsToUpdate` 让 FSM 只合并列出的属性字段——源码注释说明老 leader 不带这个字段时会走"合并全部支持字段"的 legacy 分支。正因为每条命令都自描述类型与载荷，FSM 才能按序分派而不需要额外的元数据通道。`refuseUnknownFields` 在提交前还会实际 unmarshal 一遍子命令，拒绝当前二进制不认识的字段——一旦提交，旧版本节点就无法应用，这一步是前向兼容的护栏。

### Response：提交结果的最小返回

`store_apply.go` 里 `Response` 结构只有 `Version` 与 `Error` 两个字段，`Store.Execute` 在 `fut.Error()` 后读 `fut.Response()` 并断言成 `Response`，返回 `resp.Version, resp.Error`。`Store.Apply` 开头就 `ret := Response{Version: l.Index}`——也就是说每个节点重放后返回的默认版本号就是这条日志的索引。版本号的唯一来源是日志位置，不是计数器。

### metaClass：Class 与 ShardingState 绑在一起存

`cluster/schema/schema.go` 的 `addClass` 把一条元数据落成本地状态：`s.classes[cls.Class] = &metaClass{Class: *cls, Sharding: *ss, ClassVersion: v, ShardVersion: v}`。`metaClass` 同时持有 Class 定义、ShardingState、类版本与分片版本。关键点是 `ClassVersion` 与 `ShardVersion` 都取自同一个 `v`（即 `cmd.Version`）——模式与分片映射共享一条版本线，一起生效、一起被读侧比较。`metaClass.ShardFromUUID` 加读锁后直接 `m.Sharding.PhysicalShard(uuid), m.version()`，把版本和路由结果一起返回。

### Snapshot：多子系统的整体快照

`cluster/fsm/snapshot.go` 的 `Snapshot` 把元数据状态整体打包：`Schema`、`Aliases`、`RBAC`、`DistributedTasks`、`ReplicationOps`、`DbUsers`、`Namespaces`、`ClusterID`，外加 `NodeID` / `SnapshotID` 与兼容旧版的 `LegacySchema`。每个字段是一段序列化字节，由对应子系统自己解释。快照有两个用途：定期压缩日志，以及让落后节点或重启节点一次跳到较新的索引，而不必从头重放全部日志。`Store.ForceSnapshot` / `Raft.ForceSnapshot` 提供主动触发入口。

### raftConfig：超时与乘子

`Store.raftConfig` 基于 `raft.DefaultConfig()`，覆盖 `HeartbeatTimeout` / `ElectionTimeout` / `LeaderLeaseTimeout` / `SnapshotInterval` / `SnapshotThreshold` / `TrailingLogs`，并把它们统一乘上 `TimeoutsMultiplier`（默认 1，生产建议 5 以容忍网络延迟、避免频繁误触发选主）。`cfg.LocalID` 设为本节点 ID。这些参数决定 leader 心跳与选主的节奏——它们的存在正好说明选主算法在库里，Weaviate 只调参和应对结果。

## 怎么实现的

### 第 1 步：建集合请求进入 Raft.Execute

上层 usecases 想建一个 Collection 时，先在本地算出 ShardingState（物理片与虚拟环，见分片哈希页），把 Class 定义与该状态封进 `AddClassRequest`，再装进 `ApplyRequest{Type: TYPE_ADD_CLASS, SubCommand: ...}`，调用 `Raft.Execute(ctx, req)`。`Execute` 先起一个 `prometheus` 计时器记 `SchemaWrites`，然后在 `backoff.Retry` 里做事。第一道校验是 `cmd.ApplyRequest_Type_name[int32(req.Type.Number())]` 是否存在——不存在就 `backoff.Permanent(types.ErrUnknownCommand)`，这是个无效命令，重试也没用，立即拒绝。这一步把"未知命令"与"暂时失败"分开，是后面重试策略的前提。

### 第 2 步：leader 本地执行，follower 转发

`Execute` 的分岔口是 `s.store.IsLeader()`：本机是 leader 就直接 `schemaVersion, err = s.store.Execute(req)`；否则 `leader := s.store.Leader()` 取 leader 地址，空则 `s.leaderErr()`，非空则 `s.cl.Apply(ctx, leader, req)` 通过 gRPC 转发，把响应里的 `resp.Version` 作为版本。对 `raft.ErrNotLeader` 与 `raft.ErrLeadershipLost` 这两类错误，重试闭包返回 err 让 backoff 继续（说明 leadership 正在变化，等一下可能就好了）；对 `types.ErrFSMNotCaughtUp` 也重试；其余错误用 `backoff.Permanent` 直接失败。重试的退避上限传入 `s.store.raftConfig().ElectionTimeout`——用选举超时作为"多久可能选出新主"的经验值。这段逻辑就是 Weaviate 侧应对 leader 变更的全部：不自己选主，只识别错误、等待、跟随新 leader。

### 第 3 步：Store.Execute 的前置校验与串行锁

进到 `Store.Execute`，先是一串串行化措施：`TYPE_ADD_TENANT` 且配额启用时按 class 拿 `tenantAddLocks`；`TYPE_ADD_CLASS` 且集合配额启用时按 namespace 拿 `collectionAddLocks`；随后 `lockHomeNodes(req)` 锁住 PreApplyFilter 要读的 namespace；再根据命令类型拿 `taskMovementLocks` 的写锁或读锁。这些锁的目的写在注释里——让 pre-commit 的配额检查与增加计数的 apply 不会竞争，且都跨住整个 apply。接着 `waitLeaderFSMCaughtUp()` 确保刚上任的 leader 已把继承的 FSM 状态 drain 干净，否则读内存 FSM 做判断会不准。然后 `refuseUnknownFields(req)` 拒绝当前二进制不认识的字段——一旦提交，旧节点就无法应用，所以必须在追加前挡下。

### 第 4 步：准入、节点写入与预提交过滤

`admitPropose(req, collection, task)` 做命名空间准入（暂停的 namespace 直接回自己的状态），在 schema 形状过滤之前，这样暂停域能给出正确错误而不是抱怨实体。`schemaManager.WriteTenantNodes(req, st.storageCandidates)` 在 entry 编码前重写 req，为租户选定节点；若报 `ErrClassNotFound`，说明 follower 转发的请求对应的 class 本 leader 只 commit 未 apply，此时调 `st.raft.Load().Barrier(st.applyTimeout)` 等 FSM 追上再查一次，仍失败就返回 `types.ErrFSMNotCaughtUp`。随后 `proto.Marshal(req)` 编码成字节，`schemaManager.PreApplyFilter(req)` 在追加前再过滤一次，避免把不必要的更新提交进 FSM。这一系列检查全在 leader 侧、提交之前——它们不改变集群状态，只决定这条日志该不该追加。

### 第 5 步：raft.Apply 提交，future 等待

真正提交只有一行：`fut := st.raft.Load().Apply(cmdBytes, st.applyTimeout)`。hashicorp/raft 把这条命令复制给多数派并落盘后才让 future 就绪——这是"多数派落盘才算生效"的物理含义，由库保证，Weaviate 不做计数。紧接着 `if err := fut.Error(); err != nil { return 0, err }`，再 `futureResponse := fut.Response()` 断言成 `Response`，返回 `resp.Version, resp.Error`。源码特别注释"Always call Error first otherwise the response can't be read from the future"——顺序错了读不到结果。从调用方视角，这一刻是**提交点**：`Execute` 返回非零 version 表示这条元数据已被多数派接受；但 follower 的 FSM 可能还没应用它，所以返回的版本号同时是一个"读侧要等多久"的凭据。

### 第 6 步：每个节点的 FSM 重放

`Store.Apply(l *raft.Log) any` 是 raft 库在每个节点应用的回调。开头 `ret := Response{Version: l.Index}`；非 `raft.LogCommand` 的日志只打 warning 直接返回；`proto.Unmarshal(l.Data, &cmd)` 失败则 `panic("error proto un-marshalling log data")`——因为 FSM 必须确定性，反序列化失败不能悄悄跳过。然后按 wiped-joiner 状态加 `wipedJoinerApplyMu` 读锁。接下来算三个标志：`catchingUp := l.Index != 0 && l.Index <= st.lastAppliedIndexToDB.Load()`（正在重放旧日志）、`forceSchemaOnly`（清空加入的节点在 reload 前）、`schemaOnly := catchingUp || forceSchemaOnly || st.cfg.MetadataOnlyVoters`。这三个标志决定这条日志要不要动 DB——元数据的 FSM 重放与数据和解耦。

### 第 7 步：版本号就是日志索引

`cmd.Version = l.Index` 这一行把 Raft 日志位置写进命令，随后所有按类型分派的处理都看到同一个版本。这就是前面说的"模式版本与日志位置是同一个数"的落地点。FSM 重放时 `metaClass.ClassVersion` / `ShardVersion` 都填这个 `v`，读侧的 `WaitForUpdate(ctx, v)` 也拿这个 `v` 去比 `lastAppliedIndex`。一个数字同时承担三个角色：日志顺序、状态版本、读屏障目标，避免了多套版本号互相换算的混乱。理解这一点，才能明白为什么 `Version` 单调递增且不需要 CAS。

### 第 8 步：schemaOnly 与重启重放

`Store.Apply` 的 defer 里藏着重启语义：若 `lastAppliedIndexToDB != 0` 且当前 `l.Index >= lastAppliedIndexToDB` 且 DB 尚未加载，就 `reloadDBFromSchema()`——先重放元数据日志到 FSM，等追平数据库持久化的位置，再按最新 schema 重建本地 DB 结构。源码注释指出这防止"先 drop 再 add class"时误删数据：重放旧日志时若同步更新 DB，会把已存在的新 class 覆盖成旧状态。`schemaOnly` 让重放阶段只刷内存 schema 不动 DB，是元数据共识与数据生命周期解耦的关键开关，注释里还留了 TODO 说想去掉它（T-Nr: DB-306）。

### 第 9 步：SchemaManager.AddClass 落Class与分片映射

FSM 按命令类型分派到 `SchemaManager.AddClass(cmd, nodeID, schemaOnly, enableSchemaCallback)`。它先 `json.Unmarshal(cmd.SubCommand, &req)` 还原 `AddClassRequest`，`req.State == nil` 直接 `ErrBadRequest`；逐个校验引用属性指向的 class 存在（自引用放行），`s.parser.ParseClass(req.Class)` 解析类定义。`req.State.SetLocalName(nodeID)` 给分片状态填本节点名（这个字段不序列化，每个节点各自不同）。最关键的注释在这里：必须 `shardingStateCopy := req.State.DeepCopy()`，因为后续租户增删会改这份状态，不能让别的 goroutine 持有指针并发读写。然后返回一个 `applyOp`，其 `updateSchema` 闭包调 `s.schema.addClass(req.Class, &shardingStateCopy, cmd.Version)`，`updateStore` 闭包调 `s.db.AddClass(req)`。

### 第 10 步：schema.addClass 把两者装进 metaClass

`schema.addClass` 拿 `s.mu.Lock()`，先检查 class 已存在则 `ErrClassExists`，然后 `s.classes[cls.Class] = &metaClass{Class: *cls, Sharding: *ss, ClassVersion: v, ShardVersion: v}`——Class 定义与 ShardingState 以同一版本一起落地。随后更新 `collectionsCount`、`classCountByNamespace`、按每个 shard 的 `Status` 累加 `shardsCount`。这一行赋值就是"模式与分片映射共识"的最终落点：全局只有这一处把两者绑定成一份 `metaClass`，之后 `ShardFromUUID` / `ShardOwner` / `ShardReplicas` 都从它读。因为是 FSM 单线程按序 apply，这里不需要额外并发控制来防止半更新——锁只是为了保护读侧并发访问。

### 第 11 步：SchemaManager.apply 保证 schema 先于 store

`SchemaManager.apply(op)` 先 `op.validate()`，然后**先**执行 `op.updateSchema()`（注释："schema applied 1st to make sure any validation happen before applying it to db"），若失败按 `allowPartialSchemaErr` 决定返回还是继续；成功且 `enableSchemaCallback` 时触发 `s.db.TriggerSchemaUpdateCallbacks()`（并发执行，此刻 schema 已更新）；最后若非 `schemaOnly` 才 `op.updateStore()` 动 DB。整个函数用 `defer` 记录慢 apply：超过 `slowApplyThreshold` 就打 warning，因为 apply 循环被占用会延迟后面排队的命令。这个顺序保证"模式先可见、数据后落地"，是共识状态机确定性的组成部分——所有节点都按同一顺序做同样的事。

### 第 12 步：读侧 WaitForAppliedIndex 等到足够新

写请求拿到的 version 被后续读用做屏障。`Raft.WaitForUpdate(ctx, schemaVersion)` 转调 `s.store.WaitForAppliedIndex(ctx, 50ms, schemaVersion)`。后者先读 `st.lastAppliedIndex.Load()`，若已不小于 version 就立刻返回（outcome=immediate）；否则检查 `types.IsWithinApply(ctx)`——在 apply 循环内部等待会死锁，直接返回 `types.ErrWaitWithinApply`；正常请求则建一个带 `ConsistencyWaitTimeout` 的 context，用 ticker 每 50ms 复查，直到追上或超时。`SchemaReader.ShardFromUUIDWithVersion` / `ShardReplicasWithVersion` 等带版本读都先走这一步。于是 follower 上"刚建完就读"会先等本地 FSM 追到那条日志，而不是直接读旧状态。

### 第 13 步：快照与落后节点追赶

当日志积累到 `SnapshotThreshold` 或 `SnapshotInterval` 到期，FSM 生成 `Snapshot`，把 schema、alias、RBAC、任务、复制操作等各子系统的序列化字节打包。落后节点或重启节点安装快照后，FSM 状态一次跳到快照索引，再只重放其后的增量日志。`Store.FSMHasCaughtUp` / `waitLeaderFSMCaughtUp` 用来判断"启动时日志已回放完"，leader 上任后要先等到 caught up 才处理写（`Execute` 第 89 行）。`Raft.Ready()` 与 `cluster/service.go` 里 `IsLeader() && Ready() && FSMHasCaughtUp()` 的组合阈值，保证只有状态完整的节点才进入复制引擎。快照让追赶成本从"重放全部历史"降到"一份快照加少量增量"。

### 第 14 步：leader 宕机后的收敛

当 leader 宕机，剩余节点在 `ElectionTimeout`（乘了 `TimeoutsMultiplier`）后由 raft 库发起选举，新 leader 以新 term 上任。Weaviate 侧观察到的是：旧的 `fut.Error()` 返回 `raft.ErrNotLeader` / `raft.ErrLeadershipLost`，`Store.assertFuture` 把它映射成 `types.ErrNotLeader`；`Raft.Execute` 的重试闭包识别这两类错误继续 backoff 重试，`s.store.Leader()` 重新指向新 leader 后转发过去。RPC 层把非 leader 错误编码成 `NotLeaderRPCCode`（`codes.ResourceExhausted`），客户端据此跟随新 leader。旧 leader 若恢复，作为 follower 从新 leader 拉取自己缺失的日志（`WaitForAppliedIndex` 同样适用于它），追平后重新一致。容错的前提是多数派存活——少于多数节点时无法选出 leader，写请求会一直重试到超时。

### 第 15 步：一致性读也要路由到 leader

写收敛到 leader，读同样有 leader 路由的一层。`cluster/raft_query_endpoints.go` 里 `Query` 先 `s.store.Leader()` 找 leader，空则 `leaderErr()`，否则 `s.cl.Query(ctx, leader, req)` 把读请求发给 leader 执行——`SchemaFromLeader` / `ShardOwnerFromLeader` / `TenantsFromLeader` 这一族入口都为"强一致读"服务。这与本地 FSM 读形成对照：本地读（`LocalDistributedTasks` / `LocalTaskStatuses`）源码注释明说可能滞后于 leader，适合容忍陈旧的场景；需要"看到最新提交"的抉择则走 leader 路由。于是同一份元数据有两套读路径——快的本地读与准的 leader 读，调用方按一致性需求选。这也解释了 `VersionedSchemaReader` 为什么既能 `WaitForUpdate` 等本地追平，又能通过 leader 查询拿到权威值。

### 第 16 步：启动时 FSM 恢复与就绪阈值

`Store.Open` 构造 raft 节点时调 `raft.NewRaft(st.raftConfig(), st, st.logCache, st.logStore, st.snapshotStore, st.raftTransport)`，把 FSM（st 自身）、日志缓存、日志存储、快照存储与传输层交给库；若有旧状态（快照、日志、peers），库在构造期恢复。`cluster/service.go` 里把节点就绪定义为三个条件的合取：`IsLeader() && Ready() && FSMHasCaughtUp()`——`Ready()` 看本地 DB 是否已加载，`FSMHasCaughtUp()` 看"store 打开时持有的日志已回放完"。`onFSMCaughtUp` 循环等待元数据 FSM 追平，追平后才启动复制引擎（replication engine），源码日志明确写 "Metadata FSM reported caught up, starting replication engine"。这个阈值保证：只有元数据状态完整的节点才参与副本协调，避免一个还不知道最新分片映射的节点开始搬数据。至此，"Raft 元数据 → 本地 schema → 数据层"的启动顺序被严格串起来。

### 第 17 步：快照安装与 wiped-joiner 的特殊处理

日志增长到 `SnapshotThreshold` 或到达 `SnapshotInterval` 时产生快照，把 schema 等子系统状态打包。落后节点安装快照后 FSM 一次跳到快照索引，再重放增量。`Store.Apply` 里针对"清空后加入"（wiped joiner）有一组专门标志：`wipedJoinerCandidate` / `wipedJoinerReloaded` / `joinBarrier`，配合 `wipedJoinerApplyMu` 读锁与 `wipedJoinerBarrierReached`。这类节点加入时没有本地 DB（`lastAppliedIndexToDB == 0` 且无快照），`forceSchemaOnly` 让它重放期间只刷 schema、不物化空分片；等到应用索引追上 leader 在加入时给的提交屏障（`JoinPeerResponse.LeaderCommitIndex`），才 `finishWipedJoinerReload` 从最新 schema 重建本地 DB。这一整套机制说明：快照与日志重放不只是"加速追赶"，还要处理"一个没有任何本地数据的新节点如何安全地追上并重建"——这正是元数据共识与数据层解耦后必须补上的胶水。

### 第 18 步：为什么这条链值得读完

从 `Raft.Execute` 的一次提议，到 leader 的 `raft.Apply` 提交，再到每个节点 FSM 的确定性重放，最后到读侧的 `WaitForAppliedIndex` 屏障，整条链的共同目标是：让"模式与分片映射"这两份所有读写都依赖的元数据，在全集群范围内有同一个版本、同一份内容、同一个生效顺序。任何一个环节偷懒——比如 follower 不重放、版本号另起炉灶、FSM 里用本地随机数——都会让同一 UUID 在不同节点被算到不同分片、同一 Collection 在不同节点有不同字段，最终写进去的数据再也读不回来。理解这一点，就理解了为什么一个看似只是"同步配置"的功能要用 Raft 这么重的机制：它不是为了慢，而是为了让"配置一致"成为可以不假设、只验证的前提。

<figure class="wiki-viz" data-viz="weaviate-raft-fsm-replay" data-kind="graph-relate" data-title="Raft 日志条目到各节点状态机的复制关系图"></figure>

## 一次操作里数据怎么变

一次 `AddClass` 从提议到全集群可见的完整链条：

| 阶段 | 数据结构 / 调用 | 关键点 |
|---|---|---|
| 提议 | `Raft.Execute(ApplyRequest)` | 校验类型，leader 本地执行或转发 |
| 提交 | `Store.Execute` → `raft.Apply` | 前置锁、准入、过滤后追加日志 |
| 提交点 | `fut.Error()` / `resp.Version` | 多数派落盘后返回日志索引作版本 |
| 重放 | 各节点 `Store.Apply(l)` | `cmd.Version = l.Index`，按类型分派 |
| 落状态 | `AddClass` → `schema.addClass` | Class 与 ShardingState 同版本装入 metaClass |
| 读屏障 | `WaitForUpdate` → `WaitForAppliedIndex` | 本地 applied index 追上版本才读 |

### 提交点与生效点不是同一刻

`fut.Error()` 返回 nil 时，leader 本地已经应用这条日志，但 follower 未必。`Execute` 返回的 version 是提交点凭据；follower 的生效点是它自己的 `lastAppliedIndex` 追上这个 version 的那一刻。两者之间是一个短暂的不一致窗口——读侧用 `WaitForUpdate` 主动等待，把"提交成功"与"本地可见"对齐。这也是为什么 `getShardForWrite` 带 `schemaVersion` 参数：写入前先等模式追上，避免用旧模式写。

### 同一条日志在每个节点重放一次

`Store.Apply` 是纯函数式的状态转移：输入一条日志，输出更新后的 FSM 状态与 `Response`。因为每条日志内容相同、顺序相同、处理逻辑确定性（校验函数必须是纯函数），每个节点从相同初始状态出发会到达相同终态。这是"共识状态机为什么要确定性"的答案——任何一个依赖本地时钟、随机数或外部状态的判断，都会让不同节点算出不同结果，破坏一致性。源码里大量 `FSM-determinism contract` 注释正是在约束这一点。

### 版本号的三个角色

`l.Index` 同时是：日志在 Raft 序列中的位置、`metaClass.ClassVersion` / `ShardVersion` 的值、读侧 `WaitForUpdate` 的目标。一个数字贯穿提交、存储、读取三层，省掉版本号与日志位置之间的映射。代价是版本号依赖 Raft 全局日志——任何元数据变更都会推进它，所以不同 Collection 的版本号不连续，但比较新旧只需比大小。

### 建模式与建数据为什么分开

FSM apply 里 `schemaOnly` 为真时只更新内存 schema，不动本地 DB。`reloadDBFromSchema` 在追平后按最新 schema 重建本地结构。分开的原因是数据对象很大、走 LSMKV 与副本复制，不能塞进 Raft 日志；而模式很小、必须强一致。两者生命周期不同，用 `schemaOnly` 与 `applyOp.updateStore` 两个开关解耦。

<figure class="wiki-viz" data-viz="weaviate-raft-leader-failover" data-kind="flow-chart" data-title="领导节点宕机触发选主与追赶的分叉流程图"></figure>

## 关键取舍

**强一致读用等待换正确。** `WaitForAppliedIndex` 让读等到本地追上指定版本，换来"建完立即可见"，代价是 follower 落后时读会阻塞，超时返回 `ConsistencyWaitTimeout`。这是用延迟换一致性，不是放弃一致性。

**元数据走 Raft、数据走副本。** 模式与分片映射小而强一致，对象与向量大而最终一致，两条路径分开；代价是 FSM 要用 `schemaOnly` 与 `reloadDBFromSchema` 小心协调重启期，源码里为此留了 TODO。

**确定性 FSM 换可重放性。** 校验与状态转移都要求纯函数，任何节点重放同一日志得到同一结果；代价是 FSM 里不能用本地时钟或随机数做判断，必须把这些决策在 leader 提交前固化进命令（`WriteTenantNodes` 就是在提交前把节点选择写进 req）。

**超时乘子换网络容忍。** `TimeoutsMultiplier` 默认 1、生产建议 5，放大选举与心跳超时以避免网络抖动误触发选主；代价是真正宕机时故障转移变慢，需要在"别误选"与"快点切"之间权衡。

**快照换追赶成本。** Snapshot 把落后节点从"重放全部日志"降到"装一份快照加少量增量"；代价是快照本身是一致性断点，`NodeID` / `SnapshotID` / 兼容字段 `LegacySchema` 都要维护，且安装快照期间的 FSM 状态切换要小心（wiped-joiner 的一堆标志就是为此）。

## 边界与常见误解

**误解一：以为 Weaviate 自己实现了多数派计数与选主算法。** 不。那是 `hashicorp/raft` 库做的；Weaviate 只配 `raftConfig` 超时、调 `raft.Apply`、处理 `ErrNotLeader` / `ErrLeadershipLost`。把 quorum 计数写进 Weaviate 源码是查不到的。

**误解二：以为 `Execute` 返回时所有节点都已生效。** 不。返回 version 只表示 leader 侧提交成功；follower 的生效点是各自 `lastAppliedIndex` 追上该版本，读侧靠 `WaitForUpdate` 等待。

**误解三：以为模式版本是单独维护的计数器。** 不。`cmd.Version = l.Index`，版本号就是 Raft 日志索引，`ClassVersion` / `ShardVersion` 都取它。

**误解四：以为 FSM 重放会重建本地数据。** 不。`schemaOnly` 为重放旧日志与 metadata-only voter 时刻意只刷 schema 不动 DB；数据由 LSMKV 与副本复制负责，`reloadDBFromSchema` 在追平后单独处理。

**误解五：以为建集合时直接把传进来的 ShardingState 存进 schema。** 不。`AddClass` 先 `req.State.DeepCopy()`，避免后续租户变更与别的 goroutine 并发读写同一份状态。

**误解六：以为 apply 里 schema 与 store 同时更新。** 不。`SchemaManager.apply` 严格 schema 先、store 后，且 store 更新受 `schemaOnly` 门控——验证必须先于写 DB。

**误解七：以为在 apply 循环里可以等版本。** 不。`WaitForAppliedIndex` 检测到 `types.IsWithinApply(ctx)` 会直接报 `ErrWaitWithinApply`，因为在 apply 线程里等会阻塞循环直到超时。

**误解八：以为 `Leader()` 永远指向可用 leader。** 不。无 leader 时返回空串，`Execute` 会走 `leaderErr()` 并重试；选主期间 leadership 变化会让 `ErrNotLeader` / `ErrLeadershipLost` 短暂高频出现。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `cluster/raft.go` | `Raft` / `WaitForUpdate` / `IsLeader` / `FSMHasCaughtUp` | Raft 门面与读屏障入口 |
| `cluster/raft_apply_endpoints.go` | `Execute` | leader 判定、转发与 leadership 错误重试 |
| `cluster/store_apply.go` | `Store.Execute` / `Store.Apply` | 提交前置校验与 FSM 重放核心 |
| `cluster/store.go` | `WaitForAppliedIndex` / `raftConfig` / `Leader` | 版本等待、超时配置与 leader 查询 |
| `cluster/schema/manager.go` | `SchemaManager.AddClass` / `apply` | 模式与分片映射的落地与顺序保证 |
| `cluster/schema/schema.go` | `addClass` / `metaClass` | Class 与 ShardingState 同版本绑定 |
| `cluster/fsm/snapshot.go` | `Snapshot` | 多子系统整体快照 |

## 参考

- [Weaviate 文档：架构与高可用](https://docs.weaviate.io/weaviate/concepts/architecture)：集群元数据与副本的架构说明。
- [HashiCorp Raft 论文](https://raft.github.io/raft.pdf)：多数派提交与领导选举的算法基础。
- [Weaviate 源码：cluster/store_apply.go](https://github.com/weaviate/weaviate/blob/main/cluster/store_apply.go)：Execute 提交与 Apply 重放的权威实现。

## 与主核 / AI 的关系

Raft 元数据共识是"把配置一致性交给日志复制"的经典范例：用小体积的确定性日志承载模式与拓扑，读侧用版本屏障把提交与可见对齐。对 AI 工程有三条可迁移经验。其一，**配置与数据分道**——模式、路由、副本映射这类小而强一致的元数据该走共识日志，向量与对象这类大而可重建的数据该走独立的复制管线；混在一起会让 FSM 膨胀、恢复变慢。其二，**提交点与生效点要分离并可等待**——分布式系统里"写返回成功"不等于"所有副本可见"，像 `WaitForAppliedIndex` 这样提供显式版本屏障，让调用方按需要选择"等到多新"，比一刀切的全局同步更实用；LLM 服务的配置热更新、模型版本切换同样需要这种"版本号 + 等待"的读屏障。其三，**状态机必须确定性**——任何依赖本地时钟、随机数或外部状态的判断都不能放进 FSM，要在提交前由 leader 固化进命令；这是所有基于日志复制的一致性系统（包括 AI 任务调度、会话状态复制）的铁律，否则同一日志在不同节点会算出不同结果，一致性就无从谈起。
