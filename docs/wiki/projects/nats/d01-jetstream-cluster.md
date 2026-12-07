---
project: nats
feature: jetstream-cluster
title: JetStream 集群与元数据组
page_type: feature
schema_version: 1
refs:
  - path: server/jetstream_cluster.go
    symbols: [jetStreamCluster, createRaftGroup, monitorCluster, defaultMetaGroupName]
---
## 一句话职责

`jetStreamCluster` 是 JetStream 的集群协调层：它维护「哪个 stream 的副本分布在哪几个节点」这张全局表，通过一个专用的 raft 组（`_meta_`）来达成一致，并把 stream/consumer 的创建、迁移、删除提案化。它不负责单节点的消息存储（那是 `fileStore`），也不负责客户端协议。

## 机制是什么

**整个集群的元数据放在一个专用 raft 组里，组名是 `_meta_`。** 常量 `defaultMetaGroupName = "_meta_"`，注释写 `raftGroups are controlled by the metagroup controller`。**所有 stream 的分配信息都记在这个组的日志里**，通过 raft 达成一致后各节点才有相同的视图。

**元数据组本身就是一个 stream。** `setupMetaGroup` 里 `StreamConfig{Name: defaultMetaGroupName, Storage: FileStorage}` —— **它用 stream 的存储机制来存 raft 日志**，路径是 `filepath.Join(js.config.StoreDir, sysAcc.Name, defaultStoreDirName, defaultMetaGroupName)`。**这个「自举」设计省掉了一套专门的元数据存储**。

**`streams` 是三级嵌套 map。** 注释写明结构：`ACCOUNT -> STREAM -> Stream Assignment -> Consumers`。**第一级账户、第二级 stream 名、第三级是分配信息（含副本所在节点与消费者）**。这张表在正常状态下**所有节点相同**（注释：`All servers will have this be the same`）。

**`inflightStreams` / `inflightConsumers` 是「在途提案」的登记。** 注释解释了为什么需要它们：`These are inflight proposals and used to apply limits when there are concurrent requests that would otherwise be accepted`。**意思是「并发请求若不登记在途，都会通过限额检查然后一起超额」**。

**注释进一步说明了「同组同 peers」的约束**：`if we have concurrent requests for same account and stream/consumer we need to let it process to get a response but they need to be same group, peers etc. and sync subjects`。**即「并发的两个创建请求必须得到一致的副本分布」**，否则会创建出两个不同的 stream。

**`peerAssets` 只存在于 meta leader 上。** 注释：`Number of streams and HA (R>1) assets per peer, only kept on the meta leader and updated with every proposal`。**这是「负载均衡决策」的依据** —— 新建 stream 时选「资产少的节点」。**只 leader 维护是因为只有 leader 做分配决策**。

**`creatingRaftGroups` 是「正在启动的组」的去重表。** 注释写得很到位：`Tracks raft groups currently being started by createRaftGroup, so that concurrent callers for the same group can wait without holding js.mu across the disk I/O performed during startup`。**关键是「不持锁做磁盘 IO」** —— 若持 `js.mu` 做磁盘初始化，整个集群的元数据操作都会被阻塞。

**`peerRemoveReply` 是「等 quorum 才回复」的机制。** 注释：`Holds a map of a peer ID to the reply subject, to only respond after gaining quorum on the peer-remove action`。**移除节点是危险操作，必须先确认多数派同意才回复客户端**。

**`term` 是「本轮任期」。** 注释：`Raft term, used to determine if we are still the leader for the current term`。**用于「我是否还是 leader」的快速判断**。

**`streamsCheck` 是一个 signal 标志。** 注释：`Signals meta-leader should check the stream assignments`。**用于「有变动时触发一次全局检查」**（比如发现某个 stream 的副本不足）。

**`meta RaftNode` 是元数据组的句柄。** 类型是接口 `RaftNode`，说明「raft 实现是可替换的」—— 与 d02 篇的 `raft` 结构对应。

## 怎么实现的

**集群启动路径**：`setupMetaGroup` 初始化元数据组的 WAL 与 stream → 各节点参与 raft 选举 → 选出 meta leader → leader 从 `streams` 表恢复已有分配 → 启动 `monitorCluster` 后台循环（周期性检查分配健康度）。

**创建 stream 的提案路径**：客户端发 `$JS.API.STREAM.CREATE` → 非 leader 节点转发给 meta leader → leader 检查限额（含 `inflightStreams`）→ 选副本节点（依据 `peerAssets`）→ 生成 `streamAssignment` → 提议写入 `_meta_` raft 日志 → 多数派确认 → 各节点收到日志并更新本地 `streams` 表 → 为每个副本调 `createRaftGroup` 启动 stream 层的 raft 组 → 回复客户端。

**`createRaftGroup` 的并发去重是关键。** 若两个节点同时需要启动同一个 stream 的 raft 组，`creatingRaftGroups` 会「让第二个调用方等待第一个完成」而非「两个都启动」。**这避免了「同一个组被初始化两次」的灾难**。

**`monitorCluster` 是周期性健康检查。** 它检查：stream 的副本是否齐全、raft 组是否正常、meta leader 是否在位。**发现问题时触发修复**（如副本缺失则重新分配）。

**`_meta_` 组自己也是一个 stream，所以它也受限额与副本规则约束。** 但它通常配置为「全节点副本」（`R3` 或 `R5`），因为元数据一致性最重要。**这个「自举」设计让元数据的持久化复用存储层，不必单独实现**。

**移除节点是两阶段操作。** 先提议「移除」→ 等 quorum → 各节点更新 `streams` 表（把该节点上的副本标记为待迁移）→ 后台迁移副本 → 完成后回复。**`peerRemoveReply` 就是「等 quorum 再回复」的实现**。

**sync subjects（`$SYS.REQ...`）用于跨节点通信。** 注释里提到 `sync subjects`，指向 `client` 层的内部订阅。**这复用了核心 NATS 的请求-响应能力**，不必额外实现 RPC 通道。

## 关键取舍

**源码事实：** `defaultMetaGroupName = "_meta_"` 且注释 `raftGroups are controlled by the metagroup controller`；元数据组本身是一个 `StreamConfig{Name: defaultMetaGroupName, Storage: FileStorage}` 的 stream；`streams` 是 `ACCOUNT -> STREAM -> Assignment -> Consumers` 三级嵌套且注释说 `All servers will have this be the same`；`inflightStreams` / `inflightConsumers` 用于「并发请求的限额与一致性」；`peerAssets` 只在 meta leader 上维护；`creatingRaftGroups` 注释明确「避免持有 js.mu 做磁盘 IO」；`peerRemoveReply` 注释「gain quorum 后才回复」；`term` 用于判断是否仍是 leader。

**架构推论：**

- **「元数据组是一个 stream」的自举设计，是这套系统最优雅的地方。** 它复用了 `fileStore` 的持久化、raft 的复制、限额的计量，不必为元数据单独实现一套。**代价是「元数据的读也要走 stream 的读路径」**（可能比专用存储慢），但元数据变更频率低，可接受。
- **`inflightStreams` 的存在说明「并发创建」是个真实痛点。** 没有它，两个并发请求都会「看到还有额度」然后一起创建，导致超额或副本冲突。**这是「检查-然后-执行」竞态的经典解法：先登记再检查**。
- **`creatingRaftGroups` 的「不持锁做 IO」是性能关键。** raft 组初始化要读 WAL 文件（磁盘 IO，可能几十毫秒）。若持 `js.mu`，这期间整个集群的元数据操作全阻塞。**用「去重表 + channel 等待」替代「持锁」，是这个问题的标准解**。
- **`peerAssets` 只 leader 维护，是「单一决策者」的必然。** 若各节点都维护，会出现「不同节点算出不同的分配方案」。**只 leader 算，其余节点接受结果**。
- **`peerRemoveReply` 的两阶段回复，说明「危险操作要确认」的原则。** 移除节点可能导致数据不可用，必须等多数派确认后才回复成功。**若立即回复，客户端可能在 quorum 失败后仍以为成功了**。
- **`sync subjects` 复用核心 NATS 的请求-响应，省掉一套 RPC。** 这让「节点间通信」与「客户端通信」共用同一套协议与路由。**代价是「内部流量与外部流量混在一起」**，需要靠账户隔离区分。

**而有一处主核明显更强：** 主核 `engine/db/` 的元数据（catalog）是**单节点的、事务内的一部分**：`catalog_create_table` 与数据变更在同一个 xid 下，没有「元数据组」「副本分配」「在途提案」这些概念。NATS 的 `jetStreamCluster` 要维护：三级嵌套的分配表、在途提案登记、每节点资产统计、正在启动的 raft 组去重、待回复的移除请求。**同一个「这个 stream 存在吗、副本在哪」的问题，在主核里查一次 catalog，在 NATS 里要查 meta leader 的 `streams` 表并理解它如何从 raft 日志收敛。** 主核之所以简单，是因为它没有「节点」概念；NATS 之所以复杂，是因为它要回答「数据在哪台机器上」—— 而这个答案本身必须是全局一致的，所以必须有共识。

## 源码落点

- `server/jetstream_cluster.go` —— 集群协调全部实现。`jetStreamCluster`（结构定义，含 `meta` / `streams` / `inflightStreams` / `inflightConsumers` / `peerAssets` / `creatingRaftGroups` / `peerRemoveReply` / `term` / `streamsCheck`）、`createRaftGroup`（启动 stream 的 raft 组，带去重）、`monitorCluster`（健康检查循环）、`defaultMetaGroupName`（元数据组名常量）。
- `server/jetstream.go` —— `setupMetaGroup`（元数据组初始化，复用 `StreamConfig`）。
- 下游：`server/raft.go`（每个 stream 的 raft 组实现，见 d02 篇）。

## 参考

- [NATS 官方文档](https://docs.nats.io/)
- [JetStream 集群](https://docs.nats.io/running-a-nats-service/configuration/clustering/jetstream_clustering)
- [NATS Server GitHub 仓库](https://github.com/nats-io/nats-server)
- [JetStream 副本与流式复制](https://docs.nats.io/nats-concepts/jetstream/streams)

## 与主核 / AI 的关系

主核 `engine/db/` 与 NATS 的 `jetStreamCluster` 代表两种「元数据权威」的组织。对照两者，给 agent 五条工程启示：

1. **先问「元数据是否跨节点」。** 主核不跨（单节点 catalog），NATS 跨（meta raft 组）。**跨节点意味着「元数据的读也要走共识」，或者「靠本地副本 + 异步收敛」**。
2. **「元数据组本身是一个 stream」的自举设计值得学习。** 复用了存储层的全部能力（持久化、复制、限额），省掉一套专用实现。**主核若要做「分布式 catalog」，同样可以考虑「用现有的表机制存元数据」**。
3. **并发创建必须有「在途登记」。** 只有「检查限额」没有「登记在途」的路径，在并发下必然超额。**这是「check-then-act」的通用解法**。
4. **不要持全局锁做磁盘 IO。** `creatingRaftGroups` 用「去重表 + channel 等待」替代持锁。**主核若有「初始化某对象需要读磁盘」的路径，同样应避免持大锁**。
5. **危险操作的回复要等确认。** 「移除节点」必须等 quorum 才回复。**主核的 DDL 若涉及跨对象影响，同样应「确认后回复」而非「提议后立即回复」**。
