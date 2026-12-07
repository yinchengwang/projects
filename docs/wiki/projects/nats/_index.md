---
project: nats
page_type: overview
display_name: NATS
repo: https://github.com/nats-io/nats-server
license: Apache-2.0
language: Go
stars: 21113
stars_as_of: 2026-11-23
refs:
  - path: server/sublist.go
    symbols: [Sublist, Insert, Match]
  - path: server/parser.go
    symbols: [parseState, OP_START, MSG_PAYLOAD]
  - path: server/stream.go
    symbols: [stream, processInboundJetStreamMsg]
  - path: server/filestore.go
    symbols: [fileStore, StoreMsg, LoadMsg]
  - path: server/jetstream_cluster.go
    symbols: [jetStreamCluster, defaultMetaGroupName]
  - path: server/raft.go
    symbols: [raft, Propose, Apply]
  - path: server/accounts.go
    symbols: [Account, AddServiceExport]
---
## 一句话职责

NATS 是一个轻量的发布-订阅消息系统，后来通过 JetStream 扩展出持久化能力。它的核心是「主题路由」（一棵支持通配符的订阅树）与「极简的文本协议」，在此基础上叠了四层扩展：JetStream 持久化流、Raft 复制、三层集群拓扑、账户隔离。

## 机制是什么

NATS 的机制可以按五条主线切分，本目录的 10 篇机制页正好一一对应：

**A 主题路由与订阅树。** `Sublist` 把「谁订阅了哪些主题」组织成按 `.` 分段的前缀树，`pwc = '*'`（单层通配）与 `fwc = '>'`（多层通配）各有专用指针。匹配时逐段下降且**三条分支（字面/单通配/全通配）都要走** —— 这是通配符语义的必然结果。投递分两种语义：普通订阅广播、队列组每组选一个（随机无状态选择）。

**B 协议接入与客户端。** 文本协议用 **76 个状态的字符级状态机**解析，`CONNECT` 要经过 8 步逐字符识别。payload 按长度读而非扫描分隔符（二进制安全）。三条上限：`MAX_CONTROL_LINE_SIZE = 4096`、`MAX_PAYLOAD_SIZE = 1MB`、`MAX_PENDING_SIZE = 64MB`。每个连接两个 goroutine（读循环 + 写循环），慢消费者超限被断开。

**C JetStream 持久化。** `stream` 是持久化单元，有**四把锁**（`mu` / `isolateMu` / `writeMu` / `cfgMu`）服务不同一致性需求 —— `isolateMu` 保证「直接读不见半应用的批量提交」，且注释显式承认「其它读路径可能读到半批」。存储后端两个实现：`fileStore`（按块切分，块头 22 字节 + 校验 8 字节）与 `memStore`（哈希表）。

**D 集群与共识。** 整个集群的元数据放在一个专用 raft 组里，组名 `_meta_`，**且这个组本身就是一个 stream**（自举复用存储层）。每个副本化 stream 有自己的 raft 组，WAL 复用 `fileStore`。快照写入用**锁降级**（先拿 raft 锁再拿 `snapLock`，然后释放 raft 锁）。

**E 拓扑与运维。** 三层互联各有语义：`route` 全互联全量传播订阅（小集群高效），`leaf` 树形单向传播（边缘接入），`gateway` 按需传播兴趣（集群联邦）。账户是逻辑隔离单元，跨账户只能通过「导出 + 导入」双重同意打通，关系可来自 JWT。

**盘点范围**：仓库 600 个文件，Go 源码全部在 `server/` 与仓根 `main.go`。主要文件（KB）：`jetstream_cluster.go` 489、`filestore.go` 413、`stream.go` 310、`client.go` 217、`consumer.go` 215、`raft.go` 197、`server.go` 144、`accounts.go` 144、`leafnode.go` 128、`gateway.go` 101、`route.go` 100、`jetstream.go` 93、`memstore.go` 84、`sublist.go`、`parser.go`、`monitor.go`。

## 怎么实现的

10 篇机制页按 5 组组织，每组 2 篇：

- **A-主题路由与订阅树**：`a01-sublist-trie`（主题订阅树与通配符匹配）、`a02-queue-group-dispatch`（队列组分发与订阅者选择）
- **B-协议接入与客户端**：`b01-protocol-parser`（文本协议解析状态机）、`b02-client-lifecycle`（客户端连接生命周期与消息投递）
- **C-JetStream 持久化**：`c01-stream-store`（Stream 与消息存储抽象）、`c02-filestore-memstore`（文件存储与内存存储后端）
- **D-集群与共识**：`d01-jetstream-cluster`（JetStream 集群与元数据组）、`d02-raft-replication`（基于 Raft 的流复制）
- **E-拓扑与运维**：`e01-route-leaf-gateway`（三层拓扑）、`e02-monitoring-accounts`（账户隔离与可观测接口）

**读的顺序建议**：A 组是核心（不含 JetStream 时的全部功能），B 组是接入层；C 组往后都是 JetStream 的特性，D 组是集群，E 组是拓扑与运维。**若只关心核心 NATS，读 A + B 就够**；若要用 JetStream，C 组必读。

**为什么这 10 个机制最可验证**：每篇的 refs 都指向有明确函数名或常量名的 Go 文件，且符号在正文里被真实解释。`pwc = '*'` / `fwc = '>'` / `tsep = "."`、`slCacheMax = 1024`、76 个 `parserState`、`MAX_CONTROL_LINE_SIZE = 4096`、`msgHdrSize = 22` / `checksumSize = 8`、`defaultMetaGroupName = "_meta_"`、`syncAlways` / `syncOnFlush` / `logBacked` 三个 atomic 布尔 —— 全部可在源码中直接对照。

## 关键取舍

**源码事实：** `pwc = '*'` / `fwc = '>'` 是独立指针而非 map 键；`Match` 三条分支都走；`slCacheMax = 1024` 用 CAS 保证只有一个 goroutine 做缓存淘汰；`parseState` 有 76 个状态；`MAX_CONTROL_LINE_SIZE = 4096` / `MAX_PAYLOAD_SIZE = 1MB` / `MAX_PENDING_SIZE = 64MB`；`msgHdrSize = 22` + `checksumSize = 8` = 30 字节最小开销；`stream` 的四把锁且 `isolateMu` 注释承认「其它路径可能读到半批」；`defaultMetaGroupName = "_meta_"` 且元数据组本身是 stream；`raft.snapLock` 注释写明锁降级路径；`logBacked` 注释 `relaxes SyncAlways and allows async flush`。

**架构推论：**

- **NATS 的整个设计都在为「低延迟 + 简单协议」服务。** 文本协议（telnet 可测）、76 状态手写解析器（单遍扫描）、随机队列组选择（无状态）、订阅树三分支遍历 —— 每个选择都是为了「不引入额外延迟」。**代价是「功能表达力」受限**（如不支持消息回溯，那是 JetStream 补的）。
- **JetStream 是「在核心之上叠的一层」，不是重写。** 它复用 stream 存储（元数据组本身是 stream）、复用 raft 日志（WAL 是 fileStore）、复用请求-响应（sync subjects）作为节点间 RPC。**这种「复用」让实现量大幅减少，代价是「层次耦合」**。
- **四把锁是「不同一致性需求」的显式分层。** `isolateMu` 保严格（直接读不见半批）、`mu` 保普通、`writeMu` 保迁移、`cfgMu` 保配置。**合成一把锁会让「低频严格需求」拖累「高频普通需求」**。
- **「显式承认不一致窗口」比「假装强一致」诚实。** `isolateMu` 的注释直接说「其它读路径可能读到半批」。**这告诉使用方「不要依赖批量提交的原子可见性」**。
- **三层拓扑对应三种信息传播策略，不是性能层次。** 全量（route）、单向（leaf）、按需（gateway）。**「传播多少」直接决定「内存与带宽开销」**，也决定了可扩展的规模上限。
- **账户是逻辑隔离，强度依赖实现正确性。** 所有账户共享一个 `Sublist`，靠「主题 key 含账户维度」隔离。**一个越权 bug 就是数据泄露**，所以「双重同意」的导入导出是必要保护。
- **每个常量都对应具体的场景假设。** `MAX_PENDING_SIZE = 64MB`（慢消费者容忍度）、`slCacheMax = 1024`（缓存开销上限）、`msgHdrSize = 22`（消息固定成本）。**场景一变，全部需要重估**。

**而有一处主核明显更强：** 主核 `engine/db/` 是**单进程数据库内核**：数据落地由「页 + B+ 树 + WAL」保证，查询由「解析 + 计划 + 执行」完成，事务由 MVCC 判定可见性。NATS 把同一条「写入 → 持久 → 可读」的路径拆成：协议解析（76 状态）→ 主题匹配（三分支遍历）→ stream 入队（三个 ipQueue）→ 去重（四字段滑动窗口）→ 存储（块文件 + 三档刷盘策略）→ 复制（raft + 磁盘信号量）→ 消费者投递（位点 + ack 提案）。**同一个「这条数据写成功了吗」的问题，在主核里读一个 `txn/` 目录，在 NATS 里要跨七个模块取证**。这是「消息系统 + 可选持久化 + 可选集群」三重定位的必然代价 —— 它必须同时服务「不持久化只要低延迟」与「持久化 + 强一致」两种极端需求。**主核的定位单一，所以简单；NATS 的定位宽泛，所以复杂。**

## 源码落点

盘点与选择依据（路径均在 `.cache/repos/nats` 下）：

- `server/sublist.go` —— 订阅树。`Sublist` / `Insert` / `Remove` / `Match` / `matchLiteral` / `SublistResult` / `level` / `node` / `pwc` / `fwc` / `tsep` / `slCacheMax`。
- `server/parser.go` —— 协议解析。`parseState`（76 状态）/ `OP_START` / `MSG_PAYLOAD` / `scratch`。
- `server/client.go` —— 客户端。`client` / `readLoop` / `processPub` / `processSub` / `processConnect` / `queueOutbound` / `darray`。
- `server/server.go` —— 服务端。`Server` / `Start` / `createClient` / `AcceptLoop` / `mu` / `optsMu` / `reloadMu`。
- `server/const.go` —— 全局常量。`MAX_CONTROL_LINE_SIZE` / `MAX_PAYLOAD_SIZE` / `MAX_PENDING_SIZE`。
- `server/stream.go` —— stream。`stream`（四把锁）/ `processInboundJetStreamMsg` / `checkMsgId` / `storeUpdates` / `ddwin` / `ddmap` / `ddarr` / `pubAck` / `msgs` / `gets` / `ackq`。
- `server/jetstream.go` —— JetStream 全局。`jetStream`（六项配额）/ `EnableJetStream` / `jetStreamConfigured` / `setupMetaGroup`。
- `server/filestore.go` —— 文件存储。`fileStore` / `StoreMsg` / `StoreRawMsg` / `LoadMsg` / `Compact` / `deleteFirstMsg` / `msgBlock`（`rfseq`）/ 全部路径与格式常量 / `syncAlways` / `syncOnFlush` / `logBacked`。
- `server/memstore.go` —— 内存存储。`memStore` / `StoreMsg` / `LoadMsg`。
- `server/jetstream_cluster.go` —— 集群协调。`jetStreamCluster` / `createRaftGroup` / `monitorCluster` / `defaultMetaGroupName` / `inflightStreams` / `peerAssets` / `creatingRaftGroups` / `peerRemoveReply`。
- `server/raft.go` —— Raft。`raft` / `Propose` / `proposeLocked` / `ProposeMulti` / `ProposeAddPeer` / `ProposeRemovePeer` / `InstallSnapshot` / `snapLock` / `dios` / `RaftNode` / `RaftNodeCheckpoint`。
- `server/consumer.go` —— 消费者。`consumer` / `processAck` / `processNak` / `processTerm` / `setLeader`。
- `server/route.go` / `leafnode.go` / `gateway.go` —— 三层拓扑。
- `server/accounts.go` —— 账户。`Account` / `AddServiceExport` / `AddServiceExportWithResponse` / `IsExportService` / `AddServiceImportWithClaim`。
- `server/monitor.go` —— 监控。`Connz` / `ConnzOptions` / `ConnState` / `ConnInfo` / `newSubsList` / `redactBearerJWT`。

未建页但作为上下文引用的模块：`server/mqtt.go`（MQTT 协议适配，211KB）、`server/events.go`（系统事件）、`server/reload.go`（配置热重载）、`server/opts.go`（配置项定义）。

## 参考

- [NATS 官方文档](https://docs.nats.io/)
- [NATS 核心概念](https://docs.nats.io/nats-concepts/overview)
- [JetStream 概念](https://docs.nats.io/nats-concepts/jetstream)
- [NATS Server GitHub 仓库](https://github.com/nats-io/nats-server)
- [NATS 客户端协议](https://docs.nats.io/reference/reference-protocols/nats-protocol)

## 与主核 / AI 的关系

主核 `engine/db/` 与 NATS 代表两种截然不同的系统定位：**单机数据库内核**与**轻量消息系统**。对照两者，给 agent 五条工程启示：

1. **先确定「核心是什么，扩展叠在哪」。** NATS 的核心只是「主题路由 + 协议」，JetStream/raft/拓扑全部是叠加层。**这个分层让「不用 JetStream」的场景极度轻量**。主核若要做「可选能力」，同样应让核心保持最小。
2. **「复用」能大幅减少实现量，但会增加耦合。** NATS 的元数据组复用 stream 存储、raft WAL 复用 fileStore。**主核若要加新模态，优先考虑「复用现有存储」而非「新建一套」**。
3. **显式承认不一致窗口比假装强一致重要。** `isolateMu` 的注释直接说「其它路径可能读到半批」。**主核的隔离级别文档是同一性质** —— 告诉使用者能依赖什么。
4. **多把锁是不同一致性需求的必然结果。** 主核的 `latch`、buffer pool 的分区锁、catalog 锁也是同理，**合成一把会让低频严格需求拖累高频普通需求**。
5. **三层拓扑的选择取决于「信息传播范围」。** 全量传播简单但不可扩展，按需传播复杂但可扩展。**主核若做分布式扩展，同样要先回答「元数据要传播给谁」**。
