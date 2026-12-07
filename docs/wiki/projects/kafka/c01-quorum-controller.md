---
project: kafka
feature: quorum-controller
title: QuorumController 的元数据事件写入
page_type: feature
schema_version: 1
refs:
  - path: metadata/src/main/java/org/apache/kafka/controller/QuorumController.java
    symbols: [QuorumController, appendWriteEvent]
  - path: metadata/src/main/java/org/apache/kafka/image/MetadataImage.java
    symbols: [MetadataImage]
---
## 一句话职责

`QuorumController` 是 KRaft 模式下唯一的元数据权威：它把每个元数据变更（建 topic、改配置、迁分区）包装成一个 `ControllerWriteEvent`，串行地送进 Raft 日志，等提交后再应用到内存镜像。它不负责 Raft 共识本身（那是 `KafkaRaftClient`），也不碰数据面的分区读写。

## 机制是什么

**所有事件串行执行，靠的是「单线程事件队列」。** `QuorumController` 内部有一个 `ControllerEventManager`，所有写事件排队执行。**这是 KRaft 相对 ZooKeeper 的核心改进之一**：ZooKeeper 的 controller 是「选出来的一个 broker」，负载随时可能被数据面挤占；KRaft 的 controller 是专用进程，事件队列只有元数据操作。

**每个写事件是一个 `ControllerWriteEvent`。** 它携带操作名、真正执行的 `ControllerOp`、以及标志位。`appendWriteEvent(name, deadlineNs, op, flags)` 是统一入口，内部 `new ControllerWriteEvent<>(name, op, flags)` 后入队。

**事件的执行是「先写日志、后改内存」两段。** 事件开始执行时先算出「这次操作会写多少个 Raft 记录」，把它们追加到日志；等 Raft 提交后，再应用操作到内存状态。**这个顺序保证「内存状态一定对应已提交的日志」** —— 若反过来，崩溃后会丢失内存里已应用但未落日志的变更。

**`OffsetControl` 管三个偏移，比数据面多一个。** `nextWriteOffset` 是「下一条要写的记录偏移」，`lastCommittedOffset` 是「Raft 已提交到的偏移」，`lastStableOffset` 是「所有未完成事件都能安全读到的偏移」。**第三个偏移存在的原因是「事件可能包含多次写入」**：一个建 topic 操作可能写 3 条记录，只有 3 条都提交才能读。

**`MetadataImage` 是不可变的内存镜像。** 它把全部元数据（`FeaturesImage`、`ClusterImage`、`TopicsImage`、`ConfigurationsImage`、`ClientQuotasImage`、`ProducerIdsImage`…）打包成一个对象，变更时生成新实例。**读方拿到的是某个偏移对应的一致快照**，不需要加锁。

**`EMPTY` 是镜像的初始值。** `public static final MetadataImage EMPTY = new MetadataImage(MetadataProvenance.EMPTY, FeaturesImage.EMPTY, ...)` —— 每个子镜像也有自己的 `EMPTY`。**这让「从零开始」不需要特殊分支**，初始状态就是一份空镜像。

**`deferredEventQueue.completeUpTo(offsetControl.lastStableOffset())` 是「延迟事件」的放行条件。** 某些事件（如「等所有 broker 都收到元数据更新」）不能立即完成，要等镜像推进到某个偏移。**这个队列把「事件完成」与「镜像推进」解耦**。

**新 leader 上任要 `claim`。** `claim(epoch, newNextWriteOffset)` 里调 `offsetControl.activate(newNextWriteOffset)`，把写偏移对齐到 Raft 的 `logEndOffset()`。**这一步是必要的**：旧 leader 可能写了未被提交的记录，新 leader 要从自己的日志末端重新开始，而不是从旧 leader 的位置。

## 怎么实现的

**写路径全貌**：客户端/broker 发 `CreateTopics` 等 RPC → `QuorumController` 转成 `ControllerOp` → `appendWriteEvent` 包装成 `ControllerWriteEvent` 入队 → 事件管理器取出执行 → 算记录数并 `appendRaftEvent` → Raft 提交后回调 → 应用操作生成新 `MetadataImage` → `offsetControl.lastCommittedOffset()` 推进 → 延迟事件放行 → 响应客户端。

**`appendRaftEvent(name, runnable)` 是「把一次变更写进 Raft」的低层入口。** 它把变更序列化成记录列表，调 `raftClient.append`，并在回调里推进偏移。**`appendWriteEvent` 与 `appendRaftEvent` 是两层抽象**：前者面向「业务操作」，后者面向「Raft 记录」。

**`op.processBatchEndOffset(offsetControl.nextWriteOffset() - 1)` 记录这次操作的结束偏移。** 每个 `ControllerOp` 知道自己写了多少条，这个调用让操作能对外报告「我的变更落在哪个偏移范围」。**这让「等某个变更生效」变成「等镜像推进到那个偏移」**。

**`isActiveController()` 是前置检查。** 每个写事件在执行前要确认「我还是 leader」，否则丢弃。**这是防止「旧 leader 继续接受写入」的兜底** —— 虽然 Raft 层面会拒绝，但在应用层先拦一道更安全。

**`deactivate()` 在失去 leadership 时调用。** 它清空事件队列、重置偏移、丢弃未提交的操作。**这个「下台清理」必须彻底**，否则残留状态会污染新任期。

**`MetadataImage` 的生成是「旧镜像 + 变更」的纯函数。** 每个 `*Image` 有自己的 `withXxx` 方法返回新实例。**纯函数风格让「回放日志重建镜像」与「实时应用变更」走同一份代码** —— 这正是崩溃恢复的实现方式。

**`MetadataProvenance` 记录镜像的来源（哪个偏移、哪个 epoch）。** 它让调用方能判断「我看到的是不是最新的」，也是 `MetadataImage.EMPTY` 的第一个参数。**镜像带出处，才能安全地跨节点比较**。

## 关键取舍

**源码事实：** 所有元数据变更包装成 `ControllerWriteEvent` 在单线程队列串行执行；`appendWriteEvent` 与更底层的 `appendRaftEvent` 是两层入口；`OffsetControl` 管 `nextWriteOffset` / `lastCommittedOffset` / `lastStableOffset` 三个偏移；`MetadataImage` 是不可变镜像，每个子镜像有 `EMPTY` 初始值；`claim(epoch, newNextWriteOffset)` 里调 `offsetControl.activate` 对齐到 `raftClient.logEndOffset()`；`deferredEventQueue.completeUpTo(lastStableOffset)` 放行延迟事件；`isActiveController()` 是每个写事件的前置检查。

**架构推论：**

- **「单线程事件队列」是元数据一致性的最简单保证。** 所有变更串行化后，不需要考虑「两个操作并发修改同一 topic」这类竞态。**代价是吞吐上限 = 单核处理速度**，但元数据变更频率远低于数据面（每秒数百 vs 每秒百万），所以这是划算的。
- **三个偏移中 `lastStableOffset` 最容易被忽略但最关键。** 「已提交」不等于「可安全读」：一个操作写了 3 条记录，前 2 条提交时镜像只应用了一半，此时读到的是中间态。**`lastStableOffset` 表达的是「这个偏移之前的镜像都是完整的」**。
- **不可变镜像让「读」完全无锁。** 读方只需持有一个 `MetadataImage` 引用，不必关心并发写。**这与主核的 MVCC 快照思路完全一致** —— 都是「写时复制，读拿快照」。
- **纯函数式镜像生成让「回放」与「实时应用」共用代码。** `withXxx` 返回新实例，输入是旧镜像 + 变更。**崩溃恢复时按日志顺序重复这个纯函数即可重建状态**，不需要单独的恢复逻辑。
- **`claim` 对齐到 `logEndOffset` 而非上次提交偏移，是因为可能有过期写入。** 旧 leader 写到偏移 100 但只提交到 95，新 leader 从 100 开始写，95-100 的日志会被覆盖。**这个「以本地日志末端为准」的选择要求「新 leader 的日志一定包含所有已提交记录」**，而这由 Raft 选举保证。
- **`deferredEventQueue` 表达「等条件满足再完成」，避免了轮询。** 「等所有 broker 收到新元数据」这类事件不能立即返回，用队列挂起 + 偏移推进时批量放行，比定时轮询高效。

**而有一处主核明显更强：** 主核 `engine/db/` 的 catalog 变更是**事务内的一部分**：`catalog_create_table` 与同事务的数据插入在同一个 xid 下，提交时一起生效，回滚时一起撤销。`QuorumController` 的元数据变更与数据面写入**完全分离**：建 topic 走 Raft 日志，写数据走分区日志，两者没有共同的提交点。**这意味着「topic 已建好」与「能往 topic 写数据」之间存在窗口** —— 元数据镜像已推进但分区 leader 还没就绪。主核因为 catalog 与数据共享事务边界，`CREATE TABLE` 后立刻 `INSERT` 在同一事务里是原子的。这是「元数据与数据分属不同共识组」的必然代价，KRaft 用「controller 与 broker 分离」换来了元数据面的独立扩展性。

## 源码落点

- `metadata/src/main/java/org/apache/kafka/controller/QuorumController.java` —— controller 主体。`QuorumController`（类本身）、`appendWriteEvent`（写事件统一入口）、`appendRaftEvent`（Raft 记录写入）、`ControllerWriteEvent`（内部事件类）、`OffsetControl`（三偏移管理）、`claim` / `deactivate`（任期切换）、`isActiveController`（前置检查）。
- `metadata/src/main/java/org/apache/kafka/image/MetadataImage.java` —— 元数据镜像。`MetadataImage`（类本身）、`EMPTY`（初始镜像）、各子镜像引用（`FeaturesImage`、`ClusterImage`、`TopicsImage`、`ConfigurationsImage`、`ClientQuotasImage`、`ProducerIdsImage`）。
- 相关类型：`MetadataProvenance`（镜像出处）、`ControllerOp`（操作接口）、`DeferredEventQueue`（延迟事件队列）。

## 参考

- [Apache Kafka 官方文档](https://kafka.apache.org/documentation/)
- [KRaft 模式说明](https://kafka.apache.org/documentation/#kraft)
- [Apache Kafka GitHub 仓库](https://github.com/apache/kafka)
- [KIP-500：用 Raft 替代 ZooKeeper](https://cwiki.apache.org/confluence/display/KAFKA/KIP-500%3A+Replace+ZooKeeper+with+a+Self-Managed+Metadata+Quorum)

## 与主核 / AI 的关系

主核 `engine/db/` 与 Kafka 的 `QuorumController` 代表两种「元数据权威」的组织。对照两者，给 agent 五条工程启示：

1. **先问「元数据与数据是否共享提交点」。** 主核共享（catalog 与数据同事务），KRaft 不共享（controller 与 broker 分离）。**不共享意味着「元数据已可见但数据面未就绪」的窗口必然存在**，客户端必须能处理这类临时错误。
2. **单线程串行化是元数据一致性的最简方案。** 前提是「变更频率远低于数据面」。**主核若把 catalog 变更也串行化，需要评估是否成为瓶颈** —— 但通常元数据变更确实远少于数据变更。
3. **「已提交」与「可安全读」要分开成两个偏移。** `lastCommittedOffset` 与 `lastStableOffset` 的区分，本质上与主核的「xid 已提交」与「快照可见」是同构的。
4. **不可变镜像 + 纯函数变更 = 回放与实时共用代码。** 这个模式让崩溃恢复不需要额外逻辑。**主核的 catalog 缓存若也做成不可变快照，同样能简化恢复**。
5. **任期切换时要「对齐到本地日志末端」而非「上次提交位置」。** 这要求「新 leader 日志包含全部已提交记录」，而这是选主算法的保证。**主核若做选主，必须明确这个前提**。
