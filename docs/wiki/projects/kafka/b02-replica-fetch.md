---
project: kafka
feature: replica-fetch
title: 副本拉取与 leader/follower 角色
page_type: feature
schema_version: 2
refs:
  - path: core/src/main/scala/kafka/server/ReplicaManager.scala
    symbols: [ReplicaManager, fetchMessages]
  - path: core/src/main/scala/kafka/cluster/Partition.scala
    symbols: [Partition, PartitionState]
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/UnifiedLog.java
    symbols: [UnifiedLog, appendAsFollower]
---

<figure class="wiki-viz" data-viz="kafka-b02-replica-fetch" data-kind="flow-chart" data-title="Kafka 副本拉取与 leader/follower 角色：拉模型、purgatory 与 assignOffsets"></figure>

## 先讲个场景

### 场景一：拉不是推

follower 主动 fetch，leader 只响应 —— 整个架构跟着这个选择走。

### 场景二：复用同一入口

消费者与副本 fetch 共用一个 fetchMessages，靠 FetchParams.replicaId 区分。

### 场景三：没数据就挂起

delayedFetchPurgatory 等数据或超时 —— 不空转。

### 场景四：follower 不分配偏移

assignOffsets = false —— 只校验传入偏移合法。

### 场景五：先试后等

readFromLog 先试立即满足，不满足才入 purgatory —— 两步。

### 场景六：leader 侧校验偏移

fetchOffset 不能小于 logStartOffset，不能大于 LEO。

### 场景七：分层存储同一入口

remoteFetchInfos 收集需要从 tiered storage 读的分区。

### 场景八：只信任不验证

VerificationGuard.SENTINEL —— follower 不校验事务。

### 场景九：fetch.min.bytes 缓解延迟

让请求挂起等数据 —— 一个配置。

### 场景十：副本复制必须从 leader 读

读写分离只对消费者 —— 一个限制。

### 场景十一：读路径只有一个实现

消费者与副本共用一个 fetchMessages —— 省代码。

### 场景十二：param 爆炸

两种语义塞一个 FetchParams —— 复用代价。

### 场景十三：反压靠慢拉

follower 慢就拉得少 —— 无需队列。

### 场景十四：不负责选主

选主不是它的事 —— 一个边界。

## 一句话职责

副本拉取是 follower 主动向 leader 要数据的机制：follower 周期性发 fetch 请求，leader 按 follower 当前的 LEO 返回之后的记录，同时更新自己记录的「该 follower 追到哪」。它不负责消费者拉取（虽然复用同一个协议），也不负责选主。

## 机制是什么

**复制是「拉」不是「推」，这个选择决定了整个架构。** follower 主动 fetch，leader 只响应。**好处是 leader 不需要维护每个 follower 的连接状态与重试队列**，也不怕 follower 慢（慢就拉得少）。**代价是延迟**：leader 有数据后不能立即送达，要等 follower 下一次 fetch。

**`fetchMessages` 是同一个入口服务两拨调用方。** 消费者 fetch 与副本 fetch 都走 `ReplicaManager.fetchMessages`，靠 `FetchParams` 里的 `replicaId` 区分（-1 表示消费者）。**复用同一入口的收益是读取路径只有一份实现**，代价是 `FetchParams` 要携带两种场景的所有参数。

**`DelayedFetch` 的 purgatory 让「没数据」不空转。** 若 fetch 请求到达时没有可读数据，请求不进立即返回，而是放进 `delayedFetchPurgatory` 挂起，等数据到达或超时再响应。**这是 Kafka 高吞吐的关键之一**：follower 不必高频轮询，一个挂起的请求会被数据到达事件唤醒。

**`readFromLog` 把「读」与「等」分开。** `fetchMessages` 先调 `readFromLog` 尝试立即满足（`readFromPurgatory = false`），只有不满足时才放入 purgatory。**先试后等，避免把「本来有数据」的请求也走延迟路径**。

**follower 追加走 `appendAsFollower(records, leaderEpoch)`。** 它内部调 `append(records, AppendOrigin.REPLICATION, false, leaderEpoch, ...)`，第二个布尔参数 `assignOffsets = false` 是关键 —— **表示「不要重新分配偏移，只校验传入的偏移合法」**。这与 leader 的 `assignOffsets = true` 形成对称。

**`AppendOrigin.REPLICATION` 决定了配额与校验的差异。** 复制写入不受生产者配额限制（否则副本同步会被节流），且要校验 leader epoch 一致性（`leaderEpoch` 参数）。

**`PartitionState` 在拉取路径上被读取以判断角色。** 若本机不是 leader，收到副本 fetch 请求应拒绝；若本机是 leader，则按 `PartitionState` 里的 ISR 与 LEO 决定返回多少数据。**状态快照让这个判断不需要加锁**。

**远程存储的拉取也是同一个入口。** `remoteFetchInfos` 收集「需要从 tiered storage 读」的分区，交给 `DelayedRemoteFetch` 异步处理。**这体现了「本地日志」与「远程分层」在读取路径上的统一**：调用方不必知道数据在哪一层。

## 怎么实现的

**follower 侧循环**：`replicaFetcherManager` 周期性对每个 leader 发 `FetchRequest` → 请求里带「我的 LEO」与「我的 leader epoch」→ 收到 `FetchResponse` → 调 `Partition.appendRecordsToFollower` → 内部走 `UnifiedLog.appendAsFollower` → 更新本地 LEO → 触发 HW 重算。

**leader 侧响应**：`ReplicaManager.fetchMessages` → 对每个分区调 `Partition.fetchRecords` → 校验请求里的 `fetchOffset` 是否在合法范围（不能小于 logStartOffset，不能大于 LEO）→ 从 `UnifiedLog.read` 读出一批 → 更新该 follower 的进度 → 重算 HW → 构造 `FetchPartitionData` 返回。

**`hasDivergingEpoch` 是 KIP-101 的落地。** 若 follower 的 leader epoch 与本机记录的不一致，说明 follower 的日志可能与当前 leader 分叉，leader 要在响应里标记「分歧点」，follower 据此截断。**这个机制替代了旧的「按 HW 截断」**，避免了 HW 偏大导致丢数据。

**`hasPreferredReadReplica` 支持从 follower 读。** 消费者可以从 follower 读数据（减少 leader 压力），响应里告知「首选副本是哪个」。**这是「读写分离」在 Kafka 里的实现**，但只对消费者生效，副本复制必须从 leader 读。

**`DelayedFetch` 的唤醒时机有两个：数据到达与超时。** 数据到达时由 `Partition` 主动调 `purgatory.checkAndComplete`；超时则由 purgatory 的时间轮触发。**两条路径都要处理，否则「一直没数据」的请求会永久挂起**。

**配额限制在 `quota` 参数上。** `fetchMessages(params, fetchInfos, quota, callback)` 的 `quota` 是 `ReplicaQuota`，用于限制「某些副本的拉取带宽」。**副本复制默认不计配额，但可以配置**，这是「优先保证同步」与「防止同步打满网络」的折中。

**`appendAsFollower` 不检查 `VerificationGuard`。** 它的调用里传 `VerificationGuard.SENTINEL`，意思是「跳过事务校验」—— 因为 follower 只是忠实复制 leader 的决定，不需要自己判断事务是否已提交。**这个「信任上游」的选择简化了 follower 的职责**。

## 关键取舍

**源码事实：** `fetchMessages` 同时服务消费者与副本（靠 `FetchParams.replicaId` 区分，-1 为消费者）；`readFromLog` 先尝试立即满足，不满足才进 `delayedFetchPurgatory`；`UnifiedLog.appendAsFollower(records, leaderEpoch)` 内部传 `assignOffsets = false` 与 `AppendOrigin.REPLICATION`、`VerificationGuard.SENTINEL`；`hasDivergingEpoch` 与 `hasPreferredReadReplica` 是响应里的两个标记；`remoteFetchInfos` 收集需要从分层存储读的分区。

**架构推论：**

- **拉模型让 leader 无状态，这是可扩展性的关键。** leader 不需要记「哪个 follower 我还没推给它」，只需响应请求。**代价是延迟不可控**（follower 的 fetch 间隔决定最坏延迟），缓解手段是 `fetch.min.bytes` + purgatory 让请求挂起等待。
- **purgatory 是「把轮询变成事件驱动」的核心机制。** 没有它，follower 必须高频轮询（浪费 CPU）或低频轮询（延迟大）。**有了它，请求可以挂起等事件**。这是 Kafka 能做到「高吞吐 + 低延迟」的关键设计之一。
- **复用同一入口服务消费者与副本，省了代码但增加了参数复杂度。** `FetchParams` 要同时表达「消费者从哪读、读多大、隔离级别」与「副本从哪读、epoch 是多少」。**这种复用在小系统里是收益，在大系统里可能成为「参数爆炸」的来源**。
- **`assignOffsets = false` 是 follower 与 leader 的本质分界。** leader 有权分配偏移（它是权威），follower 只能接受。**这个布尔参数是「谁有权定义顺序」的显式编码**。
- **`VerificationGuard.SENTINEL` 表示「信任上游」，简化了 follower。** 若 follower 也要校验事务，就要复制 leader 的事务状态机，复杂度大增。**「只信任、不验证」的前提是「leader 一定正确」**，而这一点由选主机制保证。
- **从 follower 读（`preferredReadReplica`）是读写分离，但与副本复制冲突。** 消费者从 follower 读会占用 follower 的带宽，可能拖慢它追赶 leader 的速度。**所以默认关闭，只在「follower 富余」时才启用**。

**而有一处主核明显更强：** 主核 `engine/db/` 的读取路径是**单点、同步、无协商**：调用方给出 key 或范围，返回数据，中间没有「等数据到达」「等副本追上」「协商从谁读」这些环节。Kafka 的 `fetchMessages` 要处理：请求可能挂起（purgatory）、可能从远程存储读（tiered）、可能返回分歧标记（diverging epoch）、可能被配额节流、可能被建议去别的副本读（preferred replica）。**同一个「读一批数据」的操作，在主核里是一个函数调用，在 Kafka 里是一个可能跨越多个异步阶段的状态机。** 这是「分布式复制」与「单机存储」的本质差异 —— 主核不需要回答「数据在哪台机器上」「副本追上了没」，因为它假设数据只有一份且就在本地。

## 源码落点

- `core/src/main/scala/kafka/server/ReplicaManager.scala` —— 拉取入口。`fetchMessages`（同时服务消费者与副本）、`readFromLog`（先试立即满足）、`delayedFetchPurgatory`（挂起等待）、`remoteFetchInfos`（分层存储读取）、`HighWatermarkFilename`。
- `core/src/main/scala/kafka/cluster/Partition.scala` —— 角色判断与数据读取。`Partition`、`PartitionState`（用于判断本机是否为 leader 及 ISR 状态）。
- `storage/src/main/java/org/apache/kafka/storage/internals/log/UnifiedLog.java` —— `appendAsFollower`（follower 落地，`assignOffsets = false`、`AppendOrigin.REPLICATION`、`VerificationGuard.SENTINEL`）。
- 相关 purgatory 类型（`ReplicaManager.scala` 顶部 import）：`DelayedFetch`、`DelayedRemoteFetch`、`DelayedProduce`、`DelayedOperationPurgatory`。

## 参考

- [Apache Kafka 官方文档](https://kafka.apache.org/documentation/)
- [Kafka 复制协议](https://kafka.apache.org/documentation/#replication)
- [Apache Kafka GitHub 仓库](https://github.com/apache/kafka)
- [KIP-392：允许消费者从最近的副本读取](https://cwiki.apache.org/confluence/display/KAFKA/KIP-392-Allow+Consumers+to+Fetch+from+Closest+Replica)

## 与主核 / AI 的关系

主核 `engine/db/` 与 Kafka 的副本拉取代表两种「读取」语义。对照两者，给 agent 五条工程启示：

1. **先问「读是单点同步还是可能异步挂起」。** 主核是同步返回，Kafka 的读可能进 purgatory 等数据。**异步读取要求调用方处理「请求在途」状态**，这会影响上层 API 的形状。
2. **拉模型让服务端无状态，推模型让客户端省心。** Kafka 选拉（leader 不记 follower 状态），代价是延迟要靠 purgatory 补偿。**主核若有「通知」机制，选推还是拉要看「服务端是否有状态约束」**。
3. **「谁有权分配偏移」是复制的根本分界。** leader 有权、follower 只能接受，这个不对称是复制正确性的基础。**主核若做复制，同样要明确「谁定序」**。
4. **信任上游能大幅简化下游。** follower 不校验事务（`VerificationGuard.SENTINEL`），因为它信任 leader。**这种信任的前提是有可靠的选主机制**；没有这个前提就不能省。
5. **复用入口要警惕参数爆炸。** 消费者与副本共用一个 `fetchMessages`，省了代码但让 `FetchParams` 承载两种语义。**主核若合并相似路径，要评估参数字段数的增长**。

## 数据结构长什么样

### FetchParams

携带两种场景的全部参数 —— 靠 replicaId 区分（-1 是消费者）。

### 四个 purgatory 相关类型

DelayedFetch、DelayedRemoteFetch、DelayedProduce、DelayedOperationPurgatory。

### 响应里的两个标记

hasDivergingEpoch（分歧点）与 hasPreferredReadReplica（首选副本）。

### FetchPartitionData

leader 侧的返回结构 —— 一批数据加进度。

### AppendOrigin.REPLICATION

副本写入的来源 —— 与配额、校验相关。

### 为什么 replicaId 区分两拨调用方

-1 是消费者 —— 一个哨兵。

### 为什么 FetchParams 参数多

要携带两种场景 —— 一种代价。

### 为什么 DelayedFetch 是挂起而非立即

没数据要等 —— 一个挂起。

### 为什么有时间轮

超时唤醒 —— 一个机制。

### 为什么 hasDivergingEpoch 是标记

分歧点由 leader 告知 —— 一个布尔。

### 为什么 preferredReadReplica 要告知

消费者去读哪台 —— 一个建议。

### 为什么 FetchRequest 要带 leader epoch

校验一致性 —— 一个字段。

### 为什么 PartitionState 要在拉取路径被读

判角色、看 ISR —— 一个判断。

### 为什么分区的 fetchOffset 要被校验

范围非法就拒 —— 一个检查。

### 为什么有 hasDivergingEpoch

告知分歧 —— 一个标记。

### 为什么 remoteFetchInfos 是集合

收集需要远程读的分区 —— 一个集合。

### 为什么 ReplicaQuota 是可选

默认不节流副本 —— 一个参数。

### 为什么 fetch 要有两个布尔参数

readFromPurgatory 是其一 —— 一个开关。

### 为什么 leader 要记录 follower 进度

更新 HW —— 一个表。

### 为什么要把 Progress 存下来

算最小值要用 —— 一个状态。

### 为什么分支用 leader epoch 判断

一致性 —— 一个版本。

### 为什么消息本身不带 epoch

由请求带 —— 一个约定。

### 为什么它不在 UnifiedLog 里

UnifiedLog 不知道 ISR —— 分层。

### 为什么数据在 FetchPartitionData 里

一批数据 + 进度 —— 一次返回。

### 为什么还要返回 HW

让 follower 更新自己的 HW —— 一个字段。

### 为什么高水位不在这个类里算

是 Partition 的事 —— 一层。

### 为什么有 partition 列表

一次 fetch 可含多个分区 —— 一个集合。

### 为什么响应能带错误码

每分区一个结果 —— 一个字段。

### 为什么错误是逐分区的

不同分区可不同 —— 一条错误。

### 为什么 fetch 要带上 partition 集合

一次拉多个 —— 一个集合。

### 为什么 fetchOffset 单独给

每个分区单独 —— 一个数值。

### 为什么 maxBytes 有限制

防一次读太大 —— 一个上限。

### 为什么 minBytes 也要

等够再返 —— 一个下限。

### 为什么有 session 类字段

消费组用 —— 一个字段。

### 为什么 epoch 分请求与分区两处

各有各的一致性 —— 两个。


### 为什么取数要分开读与等

readFromLog 与 purgatory 两段 —— 各自的路径。


### 为什么拉取要分批次

一次读一批，避免一次读全部。

## 一次操作里数据怎么变

### 一次 一次 follower fetch

带 LEO 与 leader epoch → FetchResponse → appendRecordsToFollower → 更新 LEO → HW 重算。

### 一次 一次 leader 响应

校验 fetchOffset 范围 → UnifiedLog.read → 更新进度 → 重算 HW → 构造 FetchPartitionData。

### 一次 一次 purgatory 挂起

readFromLog 不满足 → 入 purgatory → 数据到达 checkAndComplete。

### 一次 一次超时返回

时间轮触发 —— 空响应。

### 一次 一次 follower 更新 LEO

appendAsFollower 落地后 —— 一个值。

### 一次 一次 HW 重算

在 leader 侧 —— 一算。

### 一次 一次分歧截断

按 leader epoch 截 —— KIP-101。

### 一次 一次配额检查

quota 参数 —— 一个限制。

### 一次 一次数据到达唤醒

checkAndComplete —— 一个调用。

### 一次 一次远程读

DelayedRemoteFetch —— 异步。

### 一次 一次请求到达

fetchMessages —— 总入口。

### 一次 一次立即读

readFromLog（readFromPurgatory=false）—— 第一步。

### 一次 一次挂起

delayedFetchPurgatory —— 第二步。

### 一次 一次超时

时间轮 —— 响应为空。

### 一次 一次数据到

checkAndComplete —— 唤醒。

### 一次 一次结果构造

FetchPartitionData —— 返回。

### 一次 一次 follower 请求

带自己的 LEO —— 一个值。

### 一次 一次 leader 校验

检查范围 —— 一个范围。

### 一次 一次读取

UnifiedLog.read —— 一批。

### 一次 一次响应

FetchPartitionData —— 一次返回。

### 一次 一次分歧

标记 diverging epoch —— 告知。

### 一次 一次跳过事务校验

SENTINEL —— 信任。

### 一次 一次返回里的高水位

leader 带回 HW —— 一次更新。

### 一次 一次返回里的 logStart

起始偏移也给 —— 一个字段。

### 一次 一次返回里的 aborted

事务被中止 —— 一个字段。

### 一次 一次返回里的 preferred

首选副本 —— 一个字段。

### 一次 一次超时结果

空数据 + 无错误 —— 一次。

### 一次 一次读后更新

进度更新 —— 一次。

### 一次 一次更新后重算

HW —— 一算。

### 一次 一次超时处理

时间轮 —— 一次。

### 一次 一次分组唤醒

checkAndComplete —— 一次。

### 一次 一次重建响应

构造 —— 一次。

### 一次 一次配额判定

quota —— 一个判断。


### 一次 一次结果回给 follower

FetchPartitionData 或空响应。


### 一次 一次把批次读出来

从 UnifiedLog.read 拿一批。


### 一次 一次请求分派到分区

fetchMessages 按分区列表分派。

### 一次 一次分区校验通过

进入 read。

### 一次 一次读后包装

包装成 FetchPartitionData。

### 一次 一次回给请求方

一次 fetch 结束。


### 一次 一次更新进度

记录 follower 的 LEO 位置。

## 边界与常见误解

- 不是 leader 推数据：是 follower 拉。
- 不是消费者与副本走不同入口：同一个 fetchMessages。
- 不是 fetch 总立即返回：没数据会挂起。
- 不是 follower 能分配偏移：assignOffsets=false。
- 不是副本复制受生产者配额：默认不受。
- 不是消费者从 follower 读是默认：默认关闭，看 preferredReadReplica。

- 不是 fetch 立即返回：可能挂起。
- 不是 follower 能改偏移：只能接受。
- 不是所有副本拉取都受配额：默认不受。
- 不是消费者必须从 leader 读：可以读 follower。
- 不是 purgatory 只等数据：也等超时。

- 不是 leader 会给推 —- 只能拉。
- 不是所有请求都进 purgatory：先试立即读。
- 不是副本 fetch 是另一套协议：共用。
- 不是消费者读 follower 默认开：默认关。
- 不是 VerificationGuard 可随便省：仅 follower。

- 不是 HW 由此层算：是 Partition/Broker 层。
- 不是 fetch 请求省配额：可配。
- 不是 permission 只在请求侧：响应也带 prefer。
- 不是异常都重试：由客户端。
- 不是读数据只有本地：可远程分层。

- 不是首选项一定存在：可能没有。
- 不是事务信息由 follower 判：由 leader。
- 不是所有分区都成功：逐分区错误。
- 不是高水位总是新：可能不变。

- 不是每次读都即时：可挂起。
- 不是返回单一分区：可多个。
- 不是错误只有一条：逐分区。
