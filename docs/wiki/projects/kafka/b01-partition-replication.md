---
project: kafka
feature: partition-replication
title: 分区状态机与高水位推进
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/scala/kafka/cluster/Partition.scala
    symbols: [Partition, PartitionState, highWatermark]
  - path: core/src/main/scala/kafka/server/ReplicaManager.scala
    symbols: [ReplicaManager, appendRecords, fetchMessages, appendToLocalLog]
---
## 一句话职责

`Partition` 是单个分区在本 broker 上的副本控制器：它维护「我是 leader 还是 follower」、ISR 集合、高水位（HW）以及 leader epoch。它决定一次写入该走 leader 路径还是 follower 路径，并在 ISR 变化时更新 HW。它不负责跨分区的均衡，也不负责元数据提交。

## 机制是什么

**`PartitionState` 是一个不可变的状态快照。** 它把「leader 是谁、ISR 有哪些、leader epoch 是多少、partition epoch 是多少」打包成一个对象，每次变更生成新实例。**不可变 + 整体替换，让读路径不需要加锁**（读到一个一致的快照即可）。

**ISR 是「跟得上的副本集合」，不是「全部副本」。** 默认 `replica.lag.time.max.ms` 内的 follower 才算在 ISR 里。**HW 的定义是「ISR 中所有副本都已复制的偏移」** —— 注意是 ISR 而非全部副本，这意味着一个慢副本被踢出 ISR 后，HW 可以继续前进。**这是可用性与一致性的关键折中**：宁可少一个副本认可，也不让整个分区卡住。

**ISR 变更走 `AlterPartitionListener` 回调。** `Partition.scala` 里实现了 `isrChangeListener`，覆写 `markIsrExpand()` / `markIsrShrink()` / `markFailed()` 三个方法，分别记录 `isrExpandRate` / `isrShrinkRate` / `failedIsrUpdatesRate` 三个指标。**扩容与缩容分开计数，是因为它们的运维含义完全不同** —— 频繁缩容说明有副本持续落后。

**ISR 的修改要经过 controller 批准。** 在 KRaft 模式下，broker 发现 follower 落后想踢出 ISR，必须发 `AlterPartition` 请求给 controller，controller 提交元数据变更后才生效。**这个往返是必要的**：ISR 是集群级事实，不能由单个 broker 单方面决定，否则不同 broker 会有不同的 ISR 视图，HW 就无法一致。

**HW 的推进在两个时机：写入完成时与 fetch 完成时。** leader 每次追加记录后重算 HW（可能因自己的 LEO 前进而前进）；每次 follower fetch 后也重算（可能因 follower 追上而前进）。**重算的逻辑是「取 ISR 中所有副本 LEO 的最小值」**。

**`ReplicaManager` 是分区的容器与调度器。** 它持有全部分区（`allPartitions`），`appendRecords` 与 `fetchMessages` 是两个总入口，内部按分区委派。`appendToLocalLog` 是真正写本地日志的那一步。

**`HighWatermarkFilename = "replication-offset-checkpoint"` 是 HW 的持久化文件。** 它定期把每个分区的 HW 落盘，重启后从这里恢复 —— **否则重启时 HW 会退回 0，导致消费者重复消费**。

## 怎么实现的

**写入路径**：`ReplicaManager.appendRecords` → 按分区找 `Partition` → 若是 leader 则调本地的 `appendRecordsToLeader` → `appendToLocalLog` 写 `UnifiedLog` → 更新 LEO → 尝试推进 HW。

**HW 推进的实现是「取 ISR 最小 LEO」。** 伪代码是：遍历 ISR 里的每个副本，取各自 LEO，求最小值，若大于当前 HW 则更新。**这个计算在每次写入和每次 fetch 后都做一次**，因为两个动作都可能改变某个副本的 LEO。

**follower 的 fetch 会带回「我追到哪了」。** leader 收到 fetch 请求后，从请求里读到 follower 的 LEO，更新自己记录的「该 follower 的进度」，然后重算 HW。**这就是 follower 追逐进度如何被 leader 知晓的机制** —— 不需要额外的心跳。

**ISR 缩容的触发是「超时」。** leader 周期性检查每个 follower 的「最后一次 fetch 时间」，超过 `replica.lag.time.max.ms` 就认为它落后了。**用「最后 fetch 时间」而非「LEO 差值」，是因为后者无法区分「落后但正在追」与「卡死」**。

**`PartitionState` 的替换是原子的。** 每次 ISR 或 leader 变化，生成新的 `PartitionState` 并整体替换引用。**读方拿到的是某个时刻的快照，不会看到「ISR 改了一半」**。

**leader epoch 与 partition epoch 是两套版本号。** `leaderEpoch` 在每次选主时递增，用于「follower 判断自己的日志是否与当前 leader 一致」（避免 HW 截断的经典问题，见 KIP-101）；`partitionEpoch` 在每次分区元数据变更时递增，用于 controller 侧的乐观并发。**两者分开是因为它们服务的对象不同**：前者服务数据面复制，后者服务控制面元数据。

**`AlterPartitionManager` 是 ISR 变更的客户端。** `Partition` 构造时传入 `alterIsrManager = replicaManager.alterPartitionManager`，**它封装了「发 AlterPartition 请求给 controller」的全部细节**，让 `Partition` 只需表达意图。

## 关键取舍

**源码事实：** `PartitionState` 是不可变快照，每次变更整体替换；ISR 是「跟得上的副本」，HW 是「ISR 中最小 LEO」；ISR 变更走 `AlterPartitionListener` 的 `markIsrExpand` / `markIsrShrink` / `markFailed` 三个回调并各自计数；ISR 修改要通过 controller 批准（KRaft 模式下走 `AlterPartitionManager`）；`HighWatermarkFilename = "replication-offset-checkpoint"` 持久化 HW；`leaderEpoch` 与 `partitionEpoch` 是两套独立版本号。

**架构推论：**

- **HW 定义为「ISR 最小值而非全部副本最小值」，是可用性的核心让步。** 若用全部副本，一个永久挂掉的 follower 会让分区永远不可读。**踢出 ISR 让 HW 能继续前进**，代价是「被踢出的副本恢复后需要先截断再接上」。
- **ISR 变更必须经 controller，这是「单一事实源」的要求。** 若各 broker 自行决定 ISR，不同节点会有不同视图，HW 就不一致，消费者可能读到自己以为已提交但别的副本没有的数据。**代价是每次 ISR 变化都要一次网络往返**。
- **用「最后 fetch 时间」判落后比「LEO 差值」更鲁棒。** 差值无法区分「落后但正在快速追赶」与「完全卡住」。**时间维度天然表达「活性」**，这是所有心跳类机制的共同思路。
- **HW 必须持久化，否则重启会导致重复消费。** 若重启后 HW 退回，消费者会从更早的位置重读。**这个文件的写入频率与一致性要求需要权衡**：太频繁拖慢写，太久则崩溃丢更多进度。
- **`leaderEpoch` 解决的是「HW 截断丢数据」这个经典 bug。** 旧方案里 follower 重启后按自己的 HW 截断，若 HW 本身偏大就会丢掉已提交数据。**KIP-101 用 epoch 替代 HW 做截断依据**，这是分布式日志系统的重要一课。
- **`Partition` 同时管数据面（HW）与控制面（ISR 提交），职责偏重。** 它既要处理高频的 fetch/append，又要处理低频但必须一致的 ISR 变更。**这两条路径的锁需求不同**，实际实现里用「状态快照 + 原子替换」缓解，但仍是这个类复杂度的主要来源。

**而有一处主核明显更强：** 主核 `engine/db/` 的 MVCC 可见性判定是**纯本地的**：`mvcc_visible(xid, snapshot)` 只看事务状态表与快照，不需要网络、不需要等任何其它节点。Kafka 的 HW 推进本质上是「分布式可见性」——一条记录写成功后，要等 ISR 里所有副本都追上才能对消费者可见，**这个等待涉及网络往返与超时判定**。**同一个「这条数据现在能不能读」的问题，在主核里是一次内存判断，在 Kafka 里是一个依赖集群状态的动态值。** 主核因此可以有「读己之写」（同一事务内立即可见）这类强语义，而 Kafka 只能保证「HW 之前的都可见」。这是「单机事务」与「分布式日志」在语义能力上的根本差距，不是实现优劣问题。

## 源码落点

- `core/src/main/scala/kafka/cluster/Partition.scala` —— 分区状态机。`Partition`（类本身）、`PartitionState`（不可变状态快照）、`highWatermark`（HW）、`isrChangeListener`（`AlterPartitionListener` 实现，含三个 mark 方法）。
- `core/src/main/scala/kafka/server/ReplicaManager.scala` —— 分区容器与调度。`appendRecords`（写入总入口）、`fetchMessages`（拉取总入口）、`appendToLocalLog`（写本地日志）、`HighWatermarkFilename`（HW 持久化文件名）、`alterPartitionManager`（ISR 变更客户端）。
- 下游存储：`storage/src/main/java/org/apache/kafka/storage/internals/log/UnifiedLog.java` 的 `appendAsLeader` / `appendAsFollower`（见 a02 篇）。
- 状态定义：`org.apache.kafka.server.partition` 包下的 `PartitionState`、`PendingExpandIsr`、`PendingShrinkIsr`、`SimpleAssignmentState` 等（`Partition.scala` 顶部 import）。

## 参考

- [Apache Kafka 官方文档](https://kafka.apache.org/documentation/)
- [Kafka 复制机制：ISR 与 HW](https://kafka.apache.org/documentation/#replication)
- [Apache Kafka GitHub 仓库](https://github.com/apache/kafka)
- [KIP-101：用 leader epoch 替代 HW 做截断](https://cwiki.apache.org/confluence/display/KAFKA/KIP-101+-+Alter+Replication+Protocol+to+use+Leader+Epoch+rather+than+High+Watermark+for+Log+Truncation)

## 与主核 / AI 的关系

主核 `engine/db/` 与 Kafka 的 `Partition` 代表两种「可见性判定」的实现。对照两者，给 agent 五条工程启示：

1. **先问「可见性是本地判断还是分布式判断」。** 主核靠 MVCC 一次内存判断，Kafka 靠 HW 这个「等所有 ISR 确认」的动态值。**后者必须处理超时、ISR 变化、重启恢复三类边界**，复杂度高一个量级。
2. **「多数派一致」与「ISR 一致」是两条不同的路。** Kafka 用 ISR（动态成员集）而非固定多数派，好处是「副本数变化时不用重新配置」，坏处是「ISR 缩到 1 时退化为单副本」。**选哪条取决于「是否容忍脑裂」**。
3. **用时间判活比用进度差更可靠。** 「最后 fetch 时间」能区分「慢」与「死」，`LEO` 差值不能。**主核若有心跳/租约机制，同样应基于时间而非状态差**。
4. **必须持久化的「进度类元数据」要想清楚写入频率。** Kafka 的 `replication-offset-checkpoint` 定期落盘，用「崩溃后重复消费」换「写性能」。**主核的 checkpoint、事务状态表同理**。
5. **版本号要按用途分开。** `leaderEpoch` 服务数据面复制，`partitionEpoch` 服务控制面并发。**混用一个版本号会导致「元数据变更让数据面误判」**。主核若有 catalog 版本与数据版本，也应分开。
