---
project: weaviate
feature: cluster-store-local-broadcast
title: 集群 Store：本地状态与远程广播同步
page_type: feature
schema_version: 2
refs:
  - path: cluster/store.go
    symbols: [Store, Open, lastIndex, Ready, FSMHasCaughtUp, reloadDBFromSchema, lastAppliedIndexToDB, lastAppliedIndex, ClusterID]
  - path: cluster/store_apply.go
    symbols: [Execute, Apply, Response, catchingUp, schemaOnly, waitLeaderFSMCaughtUp]
  - path: cluster/store_snapshot.go
    symbols: [Snapshot, Persist, Restore, fsmSnapshot, lastSnapshotIndex]
  - path: cluster/raft.go
    symbols: [Raft, Open, Ready, WaitForUpdate, ForceSnapshot]
  - path: cluster/replication/manager.go
    symbols: [Manager, broadcastNodeReachedState, SetNodeReachedStateSubmitter, NodeReachedState]
  - path: cluster/service.go
    symbols: [Service, New, Open]
---

# 集群 Store：本地状态与远程广播同步

## 先讲个场景

三节点 Weaviate 集群已经跑了一段时间，node-2 因为维护被重启。它磁盘上有一份早先的 Raft 日志与本地快照，但停机期间集群又建了两个 Collection、改了一次分片映射。node-2 启动后要回答两个问题：本地旧状态能不能直接拿来服务？落后于集群的那一段变更怎么补回来？Weaviate 的做法不是让 node-2 重新从零拉取全部数据，而是把"本地状态"与"远程同步"绑在同一条 Raft 日志上：`Store.Open` 先从稳定存储量出本地水位 `lastIndex()`，把 `lastAppliedIndexToDB` 定在这个位置，先打开本地 DB，再构造 raft 节点；构造期间 raft 库会调用 `Store.Restore` 安装本地快照并逐条 `Store.Apply` 重放日志。重放阶段用 `schemaOnly` 只刷内存 schema，不碰本地 DB，直到 `lastAppliedIndex` 追上 `lastAppliedIndexToDB` 才 `reloadDBFromSchema` 重建本地结构；追不上就一直等。另一条线上，`Store.Execute` 把新的模式变更交给 `raft.Apply`，多数派落盘后才返回版本号；复制流程的到达状态则经 `Manager.broadcastNodeReachedState` 以命令形式提交，让每个节点的 `PerNodeState` 都能被本地消费者等到。这一页讲清这条"本地落盘—远程广播—重启追平"的闭环：水位从哪里量、快照装了什么、版本号怎样追平、以及广播为什么也走日志而不是另开通道。

## 一句话职责

`Store` 既是 Raft 的状态机（`Apply` / `Snapshot` / `Restore`），又是本地模式的持有者：写侧把变更编码后经 `raft.Apply` 提交并拿到日志索引作版本，读侧用 `WaitForUpdate` 等本地 `lastAppliedIndex` 追上该版本；重启时先从本地日志与快照量出 `lastAppliedIndexToDB`，再以 `schemaOnly` 重放增量、追平后 `reloadDBFromSchema`，复制到达状态则经 `broadcastNodeReachedState` 提交进同一条日志供各节点对账。

## 机制是什么

### 它解决什么

**第一，让本地状态有一个可度量的起点。** 节点重启时，"我现在是什么状态"不能用内存里的旧值回答，必须从稳定存储反推。`Store.lastIndex()` 在 raft 节点还没构造时读 `LastAppliedCommand()`，取它与 `lastSnapshotIndex` 的较大者；构造之后则直接读 `rn.AppliedIndex()`。`Open` 把这个值存进 `lastAppliedIndexToDB`，等于给本次启动钉了一根"本地 DB 已经持久化到哪"的标尺。后面的所有重放都拿这根标尺判断自己是在"补历史"还是"吃增量"。

**第二，让变更的广播有同一条有序通道。** 模式、租户、命名空间、复制操作等变更都封成 `ApplyRequest`，由 `Store.Execute` 调 `raft.Apply` 提交。Raft 库把命令复制到多数派并落盘后 future 才就绪，返回的 `Response.Version` 就是这条日志的索引。也就是说，"先落盘、再通知其他节点"不是两段各自实现的代码，而是同一次 `raft.Apply` 的两个侧面：日志在本地 raft.db 与多数派上同时变持久，follower 随后各自 `Apply` 重放。集群里没有第二个自造的 gossip 通道在传模式。

**第三，让复制进度也能被跨节点对账。** 副本搬移的状态跃迁会触发 `Manager.broadcastNodeReachedState`：它异步提交一条 `ReplicationNodeReachedStateRequest`，带上本地节点 ID 与到达状态，各节点 `Apply` 时调 `NodeReachedState` 写进 `PerNodeState`；消费者用 `AllPeersAtLeast` 判断所有 peer 是否都到达目标状态。这条广播刻意走 Raft 而不是直接点对点：命令有界重试三十秒、按 peer 单调取更高状态，天然幂等，日志重放也不会把旧广播倒退成低状态。

### 它不解决什么

**不实现 Raft 的复制与选主算法。** 那是 hashicorp/raft 的职责；`Store` 只提供 FSM 回调（`Apply` / `Snapshot` / `Restore`）、配置 `raftConfig` 超时、并通过 `raft.Apply` 的 future 观察提交结果。把"多数派计数"写成 Weaviate 自己的代码是查不到的。

**不把对象与向量数据塞进状态机。** FSM 里存的是 schema、别名、RBAC、动态用户、命名空间、分布式任务、复制操作与 ClusterID；对象走 LSMKV 桶，向量走各自的索引。快照也是这份元数据的整体打包，不包含对象字节。

**不保证重启后本地 DB 与 schema 立刻一致。** `Open` 明确先开 DB 再构造 raft，重放期间 `schemaOnly` 为真时只改内存 schema；一致性是在追平那一刻由 `reloadDBFromSchema` 建立的，之前节点并不可读。

### 上下游是谁

- **入口层**：`Raft.Open` 只是 `store.SetDB(db)` 加 `store.Open(ctx)`；`Raft.Ready` / `Raft.WaitForUpdate` / `Raft.ForceSnapshot` 都是对 `Store` 的薄包装。
- **提交层**：`Store.Execute` 负责锁、准入、过滤与 `raft.Apply`；`cluster/service.go` 的 `New` 把 `raft.SubmitNodeReachedState` 注入复制管理器，构成广播回路。
- **状态机层**：`Store.Apply` 计算 `schemaOnly`、按命令类型分派、在 defer 里推进 `lastAppliedIndex` 并决定是否 reload DB；`Store.Snapshot` / `Store.Restore` 负责快照的冻结与安装。
- **读侧**：`Raft.WaitForUpdate` 转调 `WaitForAppliedIndex(ctx, 50ms, version)`，把写拿到的版本号变成读屏障。

<figure class="wiki-viz" data-viz="weaviate-clusterstore-broadcast-sequence" data-kind="sequence-diagram" data-title="本地变更落盘后广播全集群的往返时序图"></figure>

## 数据结构长什么样

### Store：状态机与本地模式的合体

`cluster/store.go` 的 `Store` 同时持有 Raft 句柄、schema 管理器、各子系统 FSM、Bolt 日志存储与文件快照存储。`var _ raft.FSM = &Store{}` 这行断言说明它直接实现 Raft 的状态机接口：`Apply` 处理日志、`Snapshot` 冻结状态、`Restore` 安装快照。它又是本地模式的权威副本：`schemaManager` 的每个 Class 都带着 `ClassVersion` 与 `ShardVersion`，这两个值来自日志索引。把两件事放在同一个对象上，好处是"应用到哪儿"与"本地模式是什么版本"天然对齐，不需要跨对象同步两个计数器。

### 两个索引与一条标尺

`lastAppliedIndexToDB` 的注释写得最清楚：它代表 store 打开时最后一个已应用到 DB 的命令索引；`lastAppliedIndex` 则是 store 最新的更新位置。`Open` 里 `st.lastAppliedIndexToDB.Store(li)` 与构造后 `st.lastAppliedIndex.Store(rn.AppliedIndex())` 分别初始化它们。`Apply` 里 `catchingUp := l.Index != 0 && l.Index <= st.lastAppliedIndexToDB.Load()` 判断当前日志是否属于"本地 DB 已经吃过的历史"；defer 里无论成功失败都 `st.lastAppliedIndex.Store(l.Index)`，但只有成功才刷新指标。`FSMHasCaughtUp()` 就是 `lastAppliedIndex >= lastAppliedIndexToDB`，一个比较代替了复杂的追赶协议。

### Response 与广播请求

`store_apply.go` 的 `Response` 只有 `Error` 与 `Version` 两个字段，`Execute` 从 future 里读出它并把 `Version` 返回给上层。`cluster/replication/manager.go` 的 `broadcastNodeReachedState` 提交的 `ReplicationNodeReachedStateRequest` 则带 `Id`（操作号）、`NodeId`（本地节点）、`State`（到达状态）与 `Version`（命令版本），`NodeReachedState` 按 `StateRank` 只升不降地写进 `PerNodeState`。一个返回版本、一个携带进度，都借同一条日志排序。

### fsmSnapshot：一次整体快照

`cluster/store_snapshot.go` 的 `fsmSnapshot` 包着一个 `fsm.Snapshot`，字段有 `NodeID`、`Schema`、`Aliases`、`RBAC`、`DbUsers`、`Namespaces`、`DistributedTasks`、`ReplicationOps`、`ClusterID`，外加兼容旧格式的 `LegacySchema`。`Persist` 用 json 编码器把它写进 sink，并设 `SnapshotID`；注释强调捕获必须发生在 `Snapshot` 里、与 `Apply` 同一线程，否则各子 FSM 会在不同时刻被读，产生"比快照索引还新"的撕裂快照，恢复后不同节点会算出不同的 apply 判定。`Restore` 的装回顺序也有讲究：schema 先于分布式任务，因为两者拿不同的锁，中间会回答读；顺序反了会让 FINISHED 任务配上仍读 false 的索引标志。

### 本地持久层：Bolt 日志存储与文件快照

`init()` 里 `raftbolt.NewBoltStore(filepath.Join(WorkDir, raftDBName))` 打开名为 `raft.db` 的 Bolt 数据库作为 Raft 日志存储，所有命令与配置变更都先写进它才谈得上提交；`raft.NewLogCache(logCacheCapacity, logStore)` 在前面套一层最多 512 条的内存缓存，减少最近已提交条目的磁盘 IO；`raft.NewFileSnapshotStore(WorkDir, nRetainedSnapShots, log.Out)` 则管理文件快照，最多保留 3 份。这三者加上 TCP transport 一起交给 `raft.NewRaft`。`lastIndex()` 之所以能在没有 raft 句柄时反推出水位，正是因为它去问这两个存储：`LastAppliedCommand()` 读日志末尾，`lastSnapshotIndex` 读快照目录，取较大者才是"本机确实持久化到哪"——单看日志会漏掉已被快照压缩掉的历史，单看快照又会漏掉快照之后的新日志。

### Ready 与 ClusterID 的语义

`Store.Ready()` 是三个条件的合取：`open.Load() && dbLoaded.Load() && Leader() != ""`。空节点在 `Open` 里直接把 `dbLoaded` 置真，就绪不被推迟；有旧状态的节点要等 `reloadDBFromSchema` 之后才置真。`ClusterID()` 返回集群稳定身份，随快照一起持久化，重启后不会变——它是"我还是原来那个集群"的凭据。

## 怎么实现的

### 第 1 步：Open 量本地水位

`Store.Open` 先检查 `open.Load()` 幂等返回，然后 `init()` 建工作目录、打开 `raft.db` 作为 Bolt 日志存储、建 `raft.NewLogCache` 与 `raft.NewFileSnapshotStore`、解析 TCP 传输地址。`li := st.lastIndex()` 在 raft 句柄为空时走 `LastAppliedCommand()` 与 `lastSnapshotIndex` 取最大值，非空时读 `rn.AppliedIndex()`；这个值一存进 `lastAppliedIndexToDB`，本次启动的追赶基线就固定了。`startedWithoutRaftState.Store(li == 0)` 记录这是不是全新节点。

### 第 2 步：先开本地 DB，再构造 Raft

源码注释明确："we have to open the DB before constructing new raft in case of restore calls"。原因是 `raft.NewRaft` 在构造期就可能回调 `Restore` 安装快照，而 `Restore` 末尾会 `reloadDBFromSchema`；如果此时本地 DB 还没打开，重建结构无从谈起。`openDatabase(ctx)` 因此排在 `raft.NewRaft(...)` 之前。构造完成后 `st.raft.Store(rn)` 把句柄放进去，之后 `lastAppliedIndex.Store(rn.AppliedIndex())` 让两个索引处在同一时刻的观测上。

### 第 3 步：构造期恢复快照并重放日志

hashicorp/raft 构造时若发现快照与日志会自行驱动 `Store.Restore` 与 `Store.Apply`。`Restore` 逐个子系统装回状态：`schemaManager.Restore`、`RestoreAliases`、`authZManager.Restore`、`distributedTasksManager.Restore`、`replicationManager.Restore`、`dynUserManager.Restore`、`namespaceManager.Restore`，最后 `setClusterID`。它用 `lastSnapshotIndex` 取快照索引，并在 defer 里只在该索引大于当前 `lastAppliedIndex` 时才推进——注释指出只有 `Apply` 会推进这个索引，否则针对已恢复 class 的版本等待会一直挂到下一个日志条目。若 `lastAppliedIndexToDB <= snapIndex`，说明本地 DB 落后于快照，装完 schema 就 `reloadDBFromSchema`。

### 第 4 步：Execute 的提交前闸门

`Store.Execute` 在真正提交前排了一串措施：按 class 或 namespace 拿 `tenantAddLocks` / `collectionAddLocks`，`lockHomeNodes` 锁住预提交过滤要读的命名空间，按命令类型拿 `taskMovementLocks` 读锁或写锁。`waitLeaderFSMCaughtUp()` 让新上任的 leader 先用 `rn.Barrier` 把继承的 FSM 状态 drain 干净，否则读内存做判断会不准；`refuseUnknownFields` 拒绝当前二进制不认识的字段；`admitPropose` 做命名空间准入；`WriteTenantNodes` 在编码前把选好的节点写进请求；`PreApplyFilter` 再过滤一次，避免把无用更新提交进 FSM。这些步骤全在提交之前，不改变集群状态。

### 第 5 步：raft.Apply 是唯一的提交点

真正的提交只有 `fut := st.raft.Load().Apply(cmdBytes, st.applyTimeout)`。源码特别提醒 "Always call Error first otherwise the response can't be read from the future"：先 `fut.Error()` 判错，再 `fut.Response()` 断言成 `Response`，返回 `resp.Version`。从调用方看，这一刻是提交点——多数派已接受这条日志；但 follower 的 FSM 未必已经应用，所以这个版本号同时是"读侧要等多久"的凭据。

### 第 6 步：Apply 重放与 schemaOnly 开关

`Store.Apply` 开头 `ret := Response{Version: l.Index}`，非 `LogCommand` 只告警返回，反序列化失败直接 panic——FSM 必须确定性，不能悄悄跳过。然后算 `catchingUp`（索引不高于本地 DB 水位）、`forceSchemaOnly`（wiped joiner 尚未 reload）与 `schemaOnly := catchingUp || forceSchemaOnly || MetadataOnlyVoters`；`cmd.Version = l.Index` 把日志位置写进命令。注释点出 `schemaOnly` 的必要性：重启重放旧日志时若同步更新 DB，"先 drop 再 add class"会把已存在的新 class 覆盖成旧状态，造成数据丢失。

### 第 7 步：追平那一刻才重建本地 DB

`Apply` 的 defer 里判断 `dbReloadRequired := lastAppliedIndexToDB != 0 && !dbLoaded`，且当前 `l.Index >= lastAppliedIndexToDB` 时打日志 "reloading local DB as RAFT and local DB are now caught up" 并调 `reloadDBFromSchema()`。`reloadDBFromSchema` 让 schema 管理器按最新 schema 重建本地结构，置 `dbLoaded` 为真；若 raft 句柄已存在则直接返回，不再改 `lastAppliedIndexToDB`（那个字段只由 restore 路径更新）。wiped joiner 还有 `finishWipedJoinerReload` 的加入屏障分支，确保新节点不在命名空间未激活时物化空分片。

### 第 8 步：版本等待把提交与可见对齐

写请求拿到的 `Version` 被后续读当屏障。`Raft.WaitForUpdate` 转调 `WaitForAppliedIndex(ctx, 50ms, version)`：本地 `lastAppliedIndex` 已不小于目标就立即返回，否则每 50ms 复查直到追上或 `ConsistencyWaitTimeout` 超时；若在 apply 循环内部检测到 `IsWithinApply` 则直接报错，避免自锁。于是 follower 上"刚建完就读"会先等本地追平那条日志，而不是读到旧模式。

### 第 9 步：复制到达状态经日志广播

`cluster/service.go` 的 `New` 里，`SetNodeReachedStateSubmitter(cfg.NodeID, raft.SubmitNodeReachedState)` 把广播出口接到 Raft。状态跃迁时 `broadcastNodeReachedState` 起一个 goroutine，必要时先 `drainInflight`，再以有界指数退避（最长三十秒）提交 `ReplicationNodeReachedStateRequest`；各节点 `Apply` 时 `NodeReachedState` 按 `StateRank` 单调更新 `PerNodeState`。`ReplicationAllPeersAtLeast` 从 Raft 配置取全部 peer ID，交给 `AllPeersAtLeast` 判断。异步提交让 FSM apply 不被网络阻塞，幂等让日志重放安全。

### 第 10 步：快照压缩与主动触发

日志积累到 `SnapshotThreshold` 或 `SnapshotInterval` 到期时，`Store.Snapshot` 在同一线程冻结各子系统状态，`Persist` 把它编码进 sink；`nRetainedSnapShots` 限制保留份数。`ForceSnapshot` 提供主动入口。落后节点安装快照后 FSM 一次跳到快照索引，再只重放增量——这正是"先读本地快照、再拉增量追平"两段式的来源：快照省掉全量重放，增量补齐快照之后的变更。

<figure class="wiki-viz" data-viz="weaviate-clusterstore-restart-machine" data-kind="step-machine" data-title="节点重启从快照追赶最新状态的推进过程图"></figure>

## 一次操作里数据怎么变

一次"重启 node-2 后读到刚建的 Collection"的完整链条：

| 阶段 | 数据结构 / 调用 | 关键点 |
|---|---|---|
| 量水位 | `Store.Open` → `lastIndex()` | 取快照与日志的较大者作 `lastAppliedIndexToDB` |
| 开本地库 | `openDatabase(ctx)` | 必须在构造 Raft 之前，供可能的 Restore 使用 |
| 装快照 | `Store.Restore` | 按 schema、别名、RBAC、任务、复制、用户、命名空间、ClusterID 顺序装回 |
| 重放 | `Store.Apply` | `schemaOnly` 为真时只刷内存 schema |
| 追平 | `FSMHasCaughtUp()` | `lastAppliedIndex >= lastAppliedIndexToDB` |
| 重建 | `reloadDBFromSchema()` | 置 `dbLoaded`，节点进入就绪候选 |
| 读屏障 | `WaitForUpdate` | 本地 applied index 追上写返回的版本才读 |

### 本地标尺与远程版本不是一回事

`lastAppliedIndexToDB` 是"本机启动时已经持久化到哪"的本地标尺，取值来自本机磁盘；写请求返回的 `Version` 是"这条元数据在全局日志里的位置"，来自多数派提交。前者用于判断重放阶段，后者用于读屏障。把两者混成一个数会让重启节点误以为自己已经拥有集群最新状态。举例说，node-2 停机时本地水位是 160，而集群已经推进到 199：160 决定它重放阶段把哪些日志当"历史"只刷 schema，199 则是它追平之后读请求要等的目标版本；两者相差的这一段正是需要补齐的增量。

### 广播只带进度，不带对象

`broadcastNodeReachedState` 提交的是操作号与到达状态，不是分片数据。副本搬移的文件流走 `ReplicaCopier` 那条路径；广播的作用是让每个节点在本地 FSM 里都能查到"谁到了哪一步"，消费端据此决定能否切流。把广播理解成数据同步通道会看错源码。它还在提交前先 `drainInflight`，确保报告 INTEGRATING 时没有在途协调写，否则 consumer 会在写未落地时就封住源端日志。

### 追平是一个比较，不是一个协议

`FSMHasCaughtUp` 只有一行比较。它之所以够用，是因为所有更新都由单线程 apply 循环按日志顺序推进 `lastAppliedIndex`，没有乱序完成的可能；快照安装也在 defer 里把索引抬到快照位置。一致性判断因此退化成两个 uint64 的大小比较。这个设计把复杂的一致性协议收敛进 Raft 库，Weaviate 侧只负责在正确时机读这两个数：重放期看它们判断阶段，就绪期看它们决定是否能服务，读侧拿它们当等待屏障。

<figure class="wiki-viz" data-viz="weaviate-clusterstore-version-converge-diff" data-kind="state-diff" data-title="广播中与广播后各节点模式版本号的差异图"></figure>

## 关键取舍

**快照换重放时长，代价是一致性断点。** 快照让重启从"重放全部历史"降到"一份快照加少量增量"，但 `fsmSnapshot.Persist` 的注释列出了一整类撕裂风险：捕获必须和 apply 同线程，否则各子系统读到的时刻不同，恢复后的判定会分叉。

**schemaOnly 换数据安全，代价是启动期不可读。** 重放阶段刻意不更新 DB，避免"drop 后 add"被旧日志覆盖；但节点在追平前不能服务读，`reloadDBFromSchema` 之前 `dbLoaded` 一直为假。用短暂不可用换不丢数据，是这里的主选择。

**广播走日志换幂等与可重放，代价是异步延迟。** 到达状态作为命令提交，重试与重放都安全，但广播不是即时的；消费端必须用 `AllPeersAtLeast` 等待，而不是假设消息已经送达。

**版本即日志索引换简单比较，代价是版本不按 Collection 连续。** 任何元数据变更都推进全局日志，所以同一 Collection 的两次变更之间可能夹着别的命令；比较新旧只看大小，不靠连续性。

## 边界与常见误解

**误解一：以为 ClusterStore 自己实现了一套本地快照加 gossip 广播。** 不。本地持久化是 Raft 的 Bolt 日志存储与文件快照存储，`Snapshot` / `Restore` 是 FSM 回调；广播是 Raft 日志复制，复制进度广播也以命令形式提交。没有独立的 gossip 状态通道。

**误解二：以为 `Apply` 返回时所有节点都已生效。** 不。leader 的 `Execute` 返回版本只表示多数派提交；follower 的生效点是各自 `lastAppliedIndex` 追到该版本，读侧靠 `WaitForUpdate` 显式等待。

**误解三：以为重启后先把 DB 开起来就能直接读。** 不。`openDatabase` 先于 Raft 构造只是为了给 Restore 提供落点；真正服务前还要走完重放与 `reloadDBFromSchema`，`Ready()` 也要求 `dbLoaded` 为真。

**误解四：以为 `sessionOnly` 或某个"仅会话"开关控制重放。** 不。源码里的开关叫 `schemaOnly`，由 `catchingUp`、`forceSchemaOnly` 与 `MetadataOnlyVoters` 三者取或得到；不要凭印象造名字。

**误解五：以为快照里装着对象与向量。** 不。`fsm.Snapshot` 只装元数据的序列化字节；对象在 LSMKV 桶里，向量在各自索引里，两者走独立生命周期。

**误解六：以为 `PerNodeState` 由点对点心跳直接写。** 不。它由 `NodeReachedState` 在 FSM apply 时写入，`StateRank` 保证单调；`broadcastNodeReachedState` 只是异步提交这条命令。

**误解七：以为空节点启动也要等追赶。** 不。`Open` 在 `lastAppliedIndexToDB == 0 && snapIndex == 0` 时直接置 `dbLoaded = true`，注释写明 "readiness is NOT deferred"。

**误解八：以为 `lastAppliedIndex` 在 apply 失败时不推进。** 不。defer 里无条件 `Store(l.Index)`，注释说 "we update no matter the error status"；只是失败时不刷新指标，指标才是 applied index 的可观测真值。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `cluster/store.go` | `Store` / `Open` / `lastIndex` / `Ready` / `FSMHasCaughtUp` | 启动水位、就绪判定与追赶比较 |
| `cluster/store_apply.go` | `Execute` / `Apply` / `Response` / `schemaOnly` | 提交、重放与 schemaOnly 门控 |
| `cluster/store_snapshot.go` | `Snapshot` / `Persist` / `Restore` / `fsmSnapshot` | 快照冻结与整体装回 |
| `cluster/raft.go` | `Raft` / `Open` / `WaitForUpdate` / `ForceSnapshot` | 对 Store 的薄包装与读屏障 |
| `cluster/replication/manager.go` | `broadcastNodeReachedState` / `NodeReachedState` | 到达状态的异步广播与单调写入 |
| `cluster/service.go` | `New` / `Open` | 把广播出口接到 Raft 并组装服务 |

## 参考

- [Weaviate 文档：架构与高可用](https://docs.weaviate.io/weaviate/concepts/architecture)：集群元数据与副本协同的总体说明。
- [HashiCorp Raft 文档：FSM 与快照](https://developer.hashicorp.com/raft/tutorials):状态机应用、快照与日志压缩的官方资料。
- [Weaviate 源码：cluster/store.go](https://github.com/weaviate/weaviate/blob/main/cluster/store.go)：Store 启动水位与就绪判定的权威实现。

## 与主核 / AI 的关系

这套机制给出一条可迁移的工程经验：**本地状态与远程一致不是两套系统，而是一条日志的两个视角**。Raft 日志既是持久记录，又是广播载体；重启恢复从日志与快照反推水位，追赶只需比较两个索引，读侧把版本号当屏障。对 AI 工程尤其适用——模型版本、索引配置、任务调度这类小而关键的元数据，可以照此用有序日志承载，让"配置生效"成为可验证而不是靠等待猜测的状态；而大体积的对象、嵌入向量仍走独立数据通道，避免把 FSM 撑大。另一个可迁移点是**重放与物化分离**：`schemaOnly` 让历史日志只重建元数据，追平后再一次性物化本地结构，这个模式可以直接搬到"配置回放 + 索引重建"的恢复流程里。代价是启动窗口内不可读，必须用明确的就绪信号告诉调用方何时可以放心使用。
