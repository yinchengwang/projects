---
project: nats
feature: raft-replication
title: 基于 Raft 的流复制
page_type: feature
schema_version: 1
refs:
  - path: server/raft.go
    symbols: [raft, Campaign, Apply, State, Propose]
  - path: server/consumer.go
    symbols: [consumer, processAck, setLeader]
---
## 一句话职责

`raft` 是每个副本化 stream（以及元数据组）的共识实现：它把消息写入包装成日志条目、复制到多数派、提交后再应用到本地存储。`consumer` 在此之上处理消费者的确认（ack），并随 raft 的 leader 变化切换自己的角色。它不理解消息的业务含义。

## 机制是什么

**raft 的 WAL 复用 stream 存储。** 结构里有 `wal WAL`、`wtype StorageType`，注释 `WAL store (filestore or memstore)`。**这意味着「raft 日志」与「消息存储」是同一套底层** —— 对 fileStore 而言，raft 日志和普通消息都写成块文件。**这是 d01 篇「元数据组是一个 stream」的对称设计**。

**`snapLock` 的注释说明了并发快照的约束。** 原文：`Serializes writing snapshot files, since async snapshots are written with the Raft lock released. MUST be acquired while already holding the Raft lock. But the Raft lock may then be released.` —— **锁序是「先拿 raft 锁，再拿 snapLock，然后可以释放 raft 锁」**。**这个「降级」设计让快照写入（慢）不阻塞 raft 主流程（快）**。

**`bytes uint64` 有明确的存在理由。** 注释：`Total amount of bytes stored in the WAL. (Saves us from needing to call wal.FastState very often)`。**这是「缓存统计值避免频繁查底层」的典型优化**。

**`werr error` 记录「最后一次写错误」。** 这是「错误延迟上报」模式 —— 写失败不立即 panic，记下来等下一个操作时报告。**避免「磁盘故障直接崩进程」**。

**`state atomic.Int32` 与 `leaderState atomic.Bool` 是两个不同的状态。** 前者是 `RaftState`（follower/candidate/leader），后者注释 `Is in (complete) leader state`。**「是 leader」与「已成为完整 leader」之间有窗口** —— 与 d01 篇 `stream.leader` 的区分同源。

**`leaderSince atomic.Pointer[time.Time]` 记录上任时间。** 用于「leader 稳定性判断」（如「上任不足 X 秒不参与再选举」）。

**`hh *highwayhash.Digest64` 是快照的哈希。** 注释 `Highwayhash, used for snapshots`。**用 HighwayHash 而非 SHA 是因为它更快**，快照校验不需要密码学强度。

**`dios *diskIOSemaphore` 是磁盘 IO 信号量。** **限制并发的磁盘操作数**，避免「多个 raft 组同时刷盘把磁盘打满」。**这是「多租户」场景的关键控制点** —— 一个 stream 的 heavy IO 不应影响其它 stream。

**`wg sync.WaitGroup` 等待 goroutine 退出。** 注释 `Wait for running goroutines to exit on shutdown`。**关闭时必须等全部 goroutine 结束**，否则会出现「用已释放的资源」。

**`csz int` 是集群大小（cluster size）。** **多数派计算依赖它**（`csz/2 + 1`）。**集群大小变更时要同步更新**。

**`Propose` 与 `proposeLocked` 是加锁与不加锁两版。** 与 a01 篇 `Sublist.Match` / `matchNoLock` 同一模式 —— **让已持锁的调用方用无锁版本，避免重复加锁**。

**`ProposeMulti` 是「一次提议多条」的批量接口。** **用于「一个操作产生多条日志」的场景**（如创建 stream 同时建 consumer）。**批量提议保证「要么全部复制要么全部失败」**。

**`ProposeAddPeer` / `ProposeRemovePeer` 是成员变更。** **raft 的成员变更需要「一次只变一个」**（否则可能选出两个 leader），这是 Raft 论文的经典约束。

**`InstallSnapshot` 与 `installSnapshot` 是快照安装。** 前者是「收到快照字节」的入口（含 `force` 参数），后者是「实际安装」。**`force` 用于「强制用外部快照覆盖本地」**，是运维恢复的手段。

## 怎么实现的

**写路径**：`Propose(term, data)` → 校验 term 与 leader 状态 → 追加到本地 WAL → 并发向其它节点发复制请求 → 收到多数派确认 → 标记提交 → `Apply(data)` 应用到上层（stream 或元数据）→ 通知等待者。

**`term` 校验防「过期 leader 写入」。** 若传入的 `term` 小于当前 term，说明「调用方以为是 leader 但实际已过期」，直接拒绝。**这是 Raft 安全性的核心保证之一**。

**快照路径是「异步 + 锁降级」。** 达到阈值时触发快照 → 持 raft 锁拿 `snapLock` → 释放 raft 锁 → 序列化状态写文件 → 完成后更新 `snapfile` 与 `hh`。**这样长时间的文件写入不持有 raft 锁**，其它操作不受影响。

**`snapfile` 与 `hh` 是快照的「文件名 + 内容哈希」。** 加载时先用 `hh` 校验内容完整性，再解析。**哈希不匹配说明文件损坏，需要回退到更早的快照或重放日志**。

**`consumer` 的 `processAck` 处理消费确认。** 它把 ack 转换成 raft 提案（因为「哪些消息被消费了」也是需要一致的状态）。**这意味着「消费进度」也是复制的** —— 若 leader 挂了，新 leader 知道哪些已确认。

**`consumer.setLeader(isLeader, term)` 在 raft 角色变化时调用。** 成为 leader 时要「接管投递」、失去 leader 时要「停止投递」。**这个切换必须与 raft 的状态变化同步**，否则会出现「两个节点都以为自己是 leader 并投递」。

**`RaftNode` 是接口而非具体类型。** `type RaftNode interface { ... }` —— **说明 raft 实现可替换**（测试时可以用模拟实现）。**这是「依赖倒置」在共识层的应用**。

**`RaftNodeCheckpoint` 是「快照检查点」的接口。** 它定义「如何序列化状态」，让上层（stream/consumer）自己决定「快照里存什么」。**raft 层只管「存字节」，不关心语义**。

**`dios` 信号量在所有磁盘操作前获取。** 读、写、快照都受限。**这防止「某个 stream 的大量写入拖慢整个节点的其它 stream」**。

**成员变更走「配置条目」而非「立即生效」。** `ProposeAddPeer` 生成一条「加入节点」的日志，等它被提交后新节点才开始参与投票。**这保证「任何时刻的多数派都是明确的」**。

## 关键取舍

**源码事实：** `snapLock` 注释写明「先持 raft 锁再拿 snapLock，然后可释放 raft 锁」的降级路径；`bytes` 注释 `Saves us from needing to call wal.FastState very often`；`werr` 记录最后写错误（延迟上报）；`state atomic.Int32` 与 `leaderState atomic.Bool` 语义不同（`Is in (complete) leader state`）；`leaderSince` 记录上任时间；`hh` 用 HighwayHash（注释 `used for snapshots`）；`dios *diskIOSemaphore` 限制并发磁盘 IO；`ProposeMulti` 批量提议；`ProposeAddPeer` / `ProposeRemovePeer` 成员变更；`InstallSnapshot(data, force)` 含 `force` 参数；`RaftNode` 与 `RaftNodeCheckpoint` 是接口。

**架构推论：**

- **raft 的 WAL 复用 stream 存储，是「一套存储两种用途」的极致。** 对 fileStore 而言，raft 日志就是消息块。**好处是「不必维护两套存储的一致性」**，代价是「raft 的写入模式（小条目频繁）与消息的写入模式（大消息批量）可能有性能冲突」。
- **快照的「锁降级」设计避免了「写快照阻塞共识」。** 快照可能几十 MB、写几秒；若持 raft 锁，这几秒内所有提案都卡住。**降级后只有「开始快照」这一瞬间持锁**。
- **`leaderState` 与 `state` 分开，暴露了「选举成功」与「准备好服务」的差异。** 选举成功只是「拿到了多数票」，还要「应用完未提交的日志」「初始化上层状态」才能服务。**这个窗口在所有共识实现里都存在**。
- **`dios` 信号量是多租户场景的必需品。** 若没有它，一个 stream 的快照写入能把磁盘打满，导致其它 stream 的写入全部超时。**主核的 `bgwriter` 限速、`checkpoint_completion_target` 是同一类控制**。
- **`werr` 的「延迟上报」避免了「磁盘故障立即崩」。** 但代价是「错误可能被掩盖一段时间」。**折中方案是「记录 + 在下次操作时检查」**，这与「立即 panic」相比给了「短暂故障自愈」的机会。
- **`ProposeMulti` 保证「多条日志的原子性」。** 若分两次 `Propose`，中间失败会导致「只写了一部分」。**这对「建 stream + 建 consumer」这类复合操作是必要的**。
- **成员变更「一次只变一个」是 Raft 的硬约束。** 若同时变两个，可能出现「两个不相交的多数派各选出一个 leader」。**这个约束在实现里必须强制**。
- **`RaftNode` 是接口，让测试可以用模拟实现。** 共识逻辑难以用真实集群测试，接口化让「单元测试用假 raft」成为可能。**这是所有共识实现的通用做法**。

**而有一处主核明显更强：** 主核 `engine/db/` 的持久化是**单机 WAL**：`wal_append_xid` 落盘即提交，不需要复制、不需要多数派、不需要快照。NATS 的 `raft` 要实现：日志复制、多数派确认、快照生成与安装、成员变更、磁盘 IO 限流、锁降级。**同一个「把一条记录持久化」的需求，在主核里是「写 WAL + fsync」，在 NATS 里是「追加本地日志 + 并发复制 + 等多数派 + 应用 + 可能触发快照」。** 主核之所以简单，是因为它假设「磁盘不会丢数据」；NATS 之所以复杂，是因为它要假设「节点会挂」—— 而「节点会挂」这个假设一旦引入，共识就无法避免。

## 源码落点

- `server/raft.go` —— raft 实现。`raft`（结构定义，含 `snapLock` / `wal` / `bytes` / `werr` / `state` / `leaderState` / `leaderSince` / `hh` / `dios` / `csz`）、`Propose` / `proposeLocked`（提议，加锁与无锁两版）、`ProposeMulti`（批量）、`ProposeAddPeer` / `ProposeRemovePeer`（成员变更）、`InstallSnapshot` / `installSnapshot`（快照安装）、`RaftNode` / `RaftNodeCheckpoint`（接口）。
- `server/consumer.go` —— 消费者与 raft 的交互。`consumer`（结构）、`processAck`（确认转提案）、`setLeader`（角色切换）。
- 上游：`server/jetstream_cluster.go` 的 `createRaftGroup`（见 d01 篇）。

## 参考

- [NATS 官方文档](https://docs.nats.io/)
- [JetStream 流式复制](https://docs.nats.io/running-a-nats-service/configuration/clustering/jetstream_clustering)
- [NATS Server GitHub 仓库](https://github.com/nats-io/nats-server)
- [Raft 共识算法](https://raft.github.io/)

## 与主核 / AI 的关系

主核 `engine/db/` 与 NATS 的 raft 代表两种「持久化承诺」。对照两者，给 agent 五条工程启示：

1. **先问「要防什么故障」。** 主核防「进程崩溃 + 掉电」（WAL + fsync），NATS 还要防「节点永久下线」（共识复制）。**故障模型决定了实现复杂度** —— 引入「节点会挂」就等于引入共识。
2. **快照要「锁降级」，不能持锁写文件。** 写几十 MB 要几秒，持锁会卡死共识。**主核的 checkpoint 同样不能在持有「全库锁」时进行**。
3. **磁盘 IO 信号量是多租户的必需品。** 一个租户的 heavy IO 不能拖垮其它租户。**主核的 `bgwriter` / `checkpointer` 限速是同一类控制**。
4. **「是 leader」与「已成为完整 leader」要分开。** 选举成功只是拿到了票，还要应用未提交日志才能服务。**这个窗口在任何共识实现里都必须显式建模**。
5. **共识层要做成接口，让测试能用模拟实现。** `RaftNode` 接口化让「不启动真实集群也能测上层逻辑」。**主核若有难以测试的「多阶段协议」，同样应抽出接口**。
