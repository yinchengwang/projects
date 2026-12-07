---
project: kafka
feature: kraft-raft
title: KRaft 共识与日志复制
page_type: feature
schema_version: 1
refs:
  - path: raft/src/main/java/org/apache/kafka/raft/KafkaRaftClient.java
    symbols: [KafkaRaftClient, poll, handleFetchRequest]
---
## 一句话职责

`KafkaRaftClient` 是 KRaft controller quorum 的共识实现：它驱动投票选主、向 follower 复制日志、按多数派推进提交偏移，并在写满时打快照。它只负责「这些记录在 quorum 里达成一致」这件事，不理解记录里的元数据语义。

## 机制是什么

**它实现的是「Kafka 风格的 Raft」，不是教科书 Raft。** 类注释直接写明 `This class implements a Kafkaesque version of the Raft protocol` —— 差异在于：用 Kafka 自己的 RPC 格式（`Vote` / `BeginQuorumEpoch` / `EndQuorumEpoch` / `Fetch` / `FetchSnapshot` 五种），且区分 **voter 与 observer**（observer 只收日志不投票）。

**五种 RPC 各管一段语义，注释里逐个写清了。** `Vote` 是拉票（携带最后日志偏移供对方判断谁更「新」）；`BeginQuorumEpoch` 是「我赢得了这个 epoch，请认我」；`EndQuorumEpoch` 是「我要退位了，你们准备重选」；`Fetch` 是 follower 拉日志（同时捎带截断检测）；`FetchSnapshot` 是 follower 拉快照。

**`poll()` 是单线程驱动整个状态机。** 它处理「到期超时」「接收入站请求」「处理入站响应」三件事。**单线程驱动避免了 Raft 实现里最常见的锁问题** —— 状态机只有一条执行路径，不需要为状态转换加锁。

**入站请求按类型分派处理。** `handleRequest` 里 `case FETCH -> handleFetchRequest(...)`、`case VOTE -> handleVoteRequest(...)`、`case BEGIN_QUORUM_EPOCH -> handleBeginQuorumEpochRequest(...)`、`case END_QUORUM_EPOCH -> ...`、`case FETCH_SNAPSHOT -> ...`；入站响应走对称的 `handleResponse`。**请求与响应分开处理，是因为它们在状态机上的语义不同**（请求要回包、响应要推进本地状态）。

**`EndQuorumEpoch` 是 Kafka 相对标准 Raft 的增补。** 注释说明：标准 Raft 里 leader 不需要主动退位（follower 等超时即可），但 Kafka 用它来「快速转移 leadership」—— 主动退位比等超时快得多，对 controller 这种「希望快速恢复可用性」的场景很有价值。

**`Fetch` 捎带截断检测。** 注释写明 `Unlike partition replication, we also piggyback truncation detection on this API` —— 数据面的分区复制也有 fetch，但 controller quorum 的 fetch 额外承担「发现日志分叉并截断」的职责。

**`MAX_BATCH_SIZE_BYTES = 8 * 1024 * 1024` 是单批上限。** 配合 `MAX_NUMBER_OF_BATCHES = 10`，单次 fetch 最多取 10 批、每批最多 8MB。**两个上限分别控制「单批大小」与「单次请求量」**，避免一次 fetch 拉走过多内存。

**`MAX_FETCH_WAIT_MS = 500` 是 fetch 的挂起上限。** follower 请求没数据时最多等 500ms。**这个值决定了「写延迟」与「空转开销」的平衡**：太小则频繁轮询，太大则 follower 追得慢。

## 怎么实现的

**写路径**：`QuorumController` 调 `raftClient.append(...)` → leader 把记录追加到本地日志 → 主动向 followers 发 `Fetch` 响应（Raft 里叫「推」，虽然 API 名是 fetch）→ 收集多数派确认 → 推进 `commitIndex` → 回调通知调用方。

**读路径（follower 侧）**：follower 周期性发 `Fetch` 请求带自己的 `fetchOffset` → leader 校验该偏移是否在合法范围 → 返回记录 → follower 追加到本地日志 → 更新自己的 `logEndOffset`。

**截断检测在 fetch 响应里。** leader 会告知 follower「上一个 epoch 的 leader 是谁、从哪个偏移开始」。若 follower 发现自己在该偏移处的记录与 leader 不一致，就要截断到分叉点。**这个机制解决了「旧 leader 写入未提交记录」的问题** —— 那些记录必须被丢弃，否则会与新 leader 的记录冲突。

**选主靠 `Vote` 请求的「谁更新」比较。** `handleVoteRequest` 比较的是候选人的「最后日志偏移 + epoch」，规则是「epoch 大的赢，epoch 相同则偏移大的赢」。**这个比较保证了「新 leader 一定包含所有已提交记录」** —— 因为已提交记录一定在多数派上，而候选人要赢必须日志不落后于多数派。

**快照在日志写满时生成。** `FetchSnapshot` 让落后的 follower 可以「跳过日志直接拉快照」，避免「落后太多只能慢慢追日志」。**快照是「日志压缩」在 Raft 层的实现**。

**observer 不参与投票但收日志。** 这让「扩容」成为可能：新节点先以 observer 身份追日志，追上后再提升为 voter。**这个两阶段加入避免了「新节点加入立即影响 quorum 可用性」**。

**`poll()` 的超时处理是「谁到期谁处理」。** 选举超时、心跳超时、fetch 超时各有自己的计时器，`poll` 时检查哪些到期并触发相应动作。**没有独立的定时器线程，全靠 poll 驱动** —— 这让状态机完全在单线程内推进。

## 关键取舍

**源码事实：** `KafkaRaftClient` 注释自称 `a Kafkaesque version of the Raft protocol`；五种 RPC 是 `Vote` / `BeginQuorumEpoch` / `EndQuorumEpoch` / `Fetch` / `FetchSnapshot`；区分 voter 与 observer；`poll()` 单线程驱动，`handleRequest` 与 `handleResponse` 按 RPC 类型分派；`EndQuorumEpoch` 是主动退位（标准 Raft 无此机制）；`Fetch` 捎带截断检测（`Unlike partition replication`）；`MAX_BATCH_SIZE_BYTES = 8MB`、`MAX_NUMBER_OF_BATCHES = 10`、`MAX_FETCH_WAIT_MS = 500`。

**架构推论：**

- **单线程 poll 驱动是 Raft 实现的最佳实践。** 状态机只有一条执行路径，避免了「状态转换中的锁」这类最容易出 bug 的地方。**代价是吞吐受限于单核**，但共识层不需要高吞吐（元数据变更频率低）。
- **`EndQuorumEpoch` 的主动退位显著缩短了「不可用窗口」。** 标准 Raft 里 leader 崩溃后要等选举超时才有新 leader（通常 1-2 秒）；主动退位可以把这个窗口压到一次往返。**对 controller 这种「群体小、变更不频繁」的场景，这个优化收益明显**。
- **observer 角色让「扩容」不影响 quorum。** 新节点先追日志再提升为 voter，避免了「加入立即分担投票压力但日志还没追上」的危险状态。**这是 Raft 生产化的必备设计**。
- **`Fetch` 捎带截断检测，省了一个 RPC。** 若单独做「一致性检查」RPC，每次 follower 追数据都要多一次往返。**把截断信息放在 fetch 响应里，让「追数据」与「发现分叉」合成一个动作**。
- **三个常量分别控制三个维度：单批大小（8MB）、请求批数（10）、挂起时长（500ms）。** 它们共同决定「一次 fetch 的最坏资源占用」= 80MB。**这个上界必须与堆大小和期望的分区数匹配**。
- **快照让「落后太多」的 follower 有出路。** 若只有日志复制，一个停了一天的 follower 要重放一天的日志才能追上，期间几乎不可用。**快照让它可以「跳到最近的检查点」**。

**而有一处主核明显更强：** 主核 `engine/db/` 的 WAL 是**单机、无共识**的：`wal_append_xid` 落盘即提交，不需要等任何节点确认。KRaft 的每次元数据写入都要「多数派确认」才能提交，**这意味着 commit 延迟的下界是「一次网络往返 + 最慢的多数派成员」**。主核的 commit 延迟下界是「一次 fsync」。**同一个「提交一条记录」的操作，在主核里是本地磁盘操作，在 KRaft 里是分布式协商。** 主核不需要共识是因为它只有一个副本；一旦要做多副本，就必须接受这个延迟。Kafka 的 controller quorum 只有 3-5 个节点且变更频率低，所以这个延迟可以接受；但它的数据面分区复制用 ISR 而非 Raft，正是为了在高频写入场景避免共识开销。

## 源码落点

- `raft/src/main/java/org/apache/kafka/raft/KafkaRaftClient.java` —— Raft 实现主体。`KafkaRaftClient`（类本身）、`poll`（单线程驱动）、`handleFetchRequest`（follower 拉日志）、`handleResponse` / `handleRequest`（按 RPC 类型分派）、`handleVoteRequest`（选主比较）、`handleBeginQuorumEpochRequest` / `handleEndQuorumEpochRequest`（任期管理）、`handleFetchSnapshotRequest`（快照拉取）。
- 常量：`MAX_BATCH_SIZE_BYTES = 8 * 1024 * 1024`、`MAX_NUMBER_OF_BATCHES = 10`、`MAX_FETCH_WAIT_MS = 500`。
- 上游调用方：`metadata/src/main/java/org/apache/kafka/controller/QuorumController.java` 的 `appendRaftEvent`（见 c01 篇）。

## 参考

- [Apache Kafka 官方文档](https://kafka.apache.org/documentation/)
- [KRaft 与 Raft 协议](https://kafka.apache.org/documentation/#kraft)
- [Apache Kafka GitHub 仓库](https://github.com/apache/kafka)
- [KIP-595：Raft 协议实现](https://cwiki.apache.org/confluence/display/KAFKA/KIP-595%3A+A+Raft+Protocol+for+the+Metadata+Quorum)

## 与主核 / AI 的关系

主核 `engine/db/` 与 KRaft 的 Raft 实现代表两种「提交」语义。对照两者，给 agent 五条工程启示：

1. **先问「提交需要等谁」。** 主核等 fsync，KRaft 等多数派。**这决定了 commit 延迟的下界**：前者是磁盘延迟（毫秒级），后者是网络往返 + 最慢成员（十毫秒级）。**分布式共识的代价无法消除，只能通过减少参与节点或降低变更频率来摊薄**。
2. **单线程状态机是共识实现的最佳结构。** 所有状态转换在一条执行路径上，不需要锁。**主核若实现任何「多阶段协议」（两阶段提交、选主），同样应优先用单线程事件循环**。
3. **把「额外检查」捎带进已有 RPC，能显著减少往返。** KRaft 把截断检测放进 fetch。**主核的协议设计里，任何「每次都要做的检查」都应考虑合并进主路径**。
4. **observer 角色让「扩容」安全。** 新节点先追数据再获得投票权。**主核若支持动态加入节点，同样需要这个「预热期」**。
5. **常量要按「最坏资源占用」来定。** 8MB × 10 批 = 80MB 是一次 fetch 的上界，必须与堆匹配。**主核的缓冲区常量组合同样要算这个上界**。
