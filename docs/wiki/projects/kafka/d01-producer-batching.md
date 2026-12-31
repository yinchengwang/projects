---
project: kafka
feature: producer-batching
title: 生产者累加器与批发送
page_type: feature
schema_version: 2
refs:
  - path: clients/src/main/java/org/apache/kafka/clients/producer/internals/RecordAccumulator.java
    symbols: [RecordAccumulator, append, ready]
  - path: clients/src/main/java/org/apache/kafka/clients/producer/internals/ProducerBatch.java
    symbols: [ProducerBatch, tryAppend]
  - path: clients/src/main/java/org/apache/kafka/clients/producer/internals/Sender.java
    symbols: [Sender, runOnce]
---

<figure class="wiki-viz" data-viz="kafka-d01-producer-batching" data-kind="flow-chart" data-title="Kafka 生产者累加器与批发送：batchSize/lingerMs、BufferPool 与在途批"></figure>

## 先讲个场景

### 场景一：按分区分队列

每个 TopicPartition 一个双端队列 —— 新批尾加、发送头取。

### 场景二：两个触发条件

batchSize 满 或 lingerMs 等够 —— 任一满足即发。

### 场景三：内存池不是每次 malloc

BufferPool free.allocate(size, maxTimeToBlock) —— 池化。

### 场景四：Sender 一次循环

ready → 转请求 → 交给 NetworkClient。

### 场景五：一队多批

尾部在填、头部待发 —— 不冲突。

### 场景六：lingerMs 是显式旋钮

设 0 有就发，设 10-100ms 攒一攒 —— 按 SLA 调。

### 场景七：内存耗尽就等

max.block.ms —— 应用线程阻塞。

### 场景八：两层批处理

同分区合成批、同 broker 合成请求。

### 场景九：异步语义

send 只保证入队 —— 一个事实。

### 场景十：批与请求两层

两层批处理是吞吐根基 —— 一个结论。

### 场景十一：没有最优 lingerMs

按业务 SLA 调 —— 一个调参点。

### 场景十二：池大小要调

内存池大小 —— 一个参数。

### 场景十三：背压是天然机制

速率受池限制 —— 一现象。

### 场景十四：批与请求都合起来

两层次 —— 一层不够。

## 一句话职责

生产者侧的批处理分三块：`RecordAccumulator` 把应用 `send()` 的消息按分区分队列攒进批，`ProducerBatch` 负责「这条消息能不能塞进这个批」，`Sender` 负责「哪些批已经可以发了」并把它们交给网络层。三者不涉及 broker 存储与事务语义。

## 机制是什么

**按分区分队列。** `RecordAccumulator.append` 里 `Deque<ProducerBatch> dq = topicInfo.batches.computeIfAbsent(tp, k -> new ArrayDeque<>())` —— 每个 `TopicPartition` 一个双端队列，队列里是若干 `ProducerBatch`。**为什么用双端队列**：新批从尾部加，发送时从头部取，天然是 FIFO。

**一队多批而非一批到底。** 队列里通常只有 1 个「正在填」的批（尾部），其余都是「已满或已超时、等发送」的批。**这个结构让「正在填」与「待发送」不冲突** —— 应用线程往尾部批里塞，网络线程从头部取，两者操作不同元素。

**`batchSize` 与 `lingerMs` 是两个触发条件。** 前者的注释是 `The size to use when allocating MemoryRecords instances`，后者是 `An artificial delay time to add before declaring a records instance that isn't full ready for sending`。**「满」或「等够时间」任一满足就可以发** —— 这是「吞吐」与「延迟」的直接权衡旋钮。

**`lingerMs` 的注释自己就写明了代价。** 原文是 `Setting a non-zero lingerMs will trade off some`（后面接延迟），**源码里承认这个折中，而不是把它藏起来**。

**内存来自 `BufferPool`，不是每次 malloc。** `RecordAccumulator` 持有 `private final BufferPool free`，`append` 里 `buffer = free.allocate(size, maxTimeToBlock)`。**池化避免了「每条消息一次分配」的开销，且能显式表达「内存耗尽时的阻塞时间」**（`maxTimeToBlock`）。

**批的内存一旦被批占用，就不能归还池。** `append` 里有一行注释写得很直白：`Set buffer to null, so that deallocate doesn't return it back to free pool, since it's used in the batch` —— **这行的意思是「批持有了这块内存，池的 deallocate 不能回收它」**。这是内存所有权转移的关键一步，写错就是 use-after-free。

**`ProducerBatch.tryAppend` 是「能不能塞进去」的判定。** 它检查剩余空间、记录大小上限，塞得进就追加并返回 true，塞不进返回 false（此时累加器会关掉这个批、建新批）。**try 前缀说明它可能失败，调用方必须处理失败分支**。

**`Sender.runOnce` 是网络线程的一次循环。** 它做三件事：从累加器要「哪些批可以发」（`ready`）、把可发的批转成请求、把请求交给 `NetworkClient`。**`inFlightBatches` 记录「已发出但未收到响应」的批**，用于超时检测与重试。

**`ReadyCheckResult` 是「可发批」的检查结果。** 它包含可发的分区集合、是否还有未满的批（用于决定下次检查时机）、以及「最早什么时候会有批到期」。**第三个信息让网络线程能精确设置下次唤醒时间**，而不是固定轮询。

## 怎么实现的

**应用发送路径**：`KafkaProducer.send` → `RecordAccumulator.append(topic, partition, ...)` → 取该分区的队列 → 尝试 `dq.peekLast().tryAppend(...)` → 成功则返回「已加入」→ 失败则从池里分配新 buffer、建新 `ProducerBatch`、加入队尾 → 唤醒网络线程。

**内存压力下的行为是「阻塞等待」。** `free.allocate(size, maxTimeToBlock)` 在池里没有可用内存时会等，最多等 `max.block.ms`。**这个阻塞发生在应用线程上**，意味着「发送速率被内存池反压」—— 这是 Kafka 生产者的天然背压机制。

**`ready` 的判定逻辑**：遍历所有分区队列 → 对每个队列看头部批是否「已满」或「已等够 linger」→ 是则加入可发列表 → 同时判断「若还有未满的批，最早什么时候到期」。**遍历全部队列是 O(分区数)**，分区多时这是 `Sender` 循环的主要开销。

**发送时按「目的地 broker」聚合。** 同一个 broker 上的多个分区的批会被打包成一个 `ProduceRequest`。**这是第二层批处理**：不仅「同分区的消息合成批」，还「同 broker 的多个批合成请求」。**两层批处理是 Kafka 高吞吐的核心**。

**`inFlightBatches` 与 `max.in.flight.requests.per.connection` 共同控制并发。** 前者记录在途批，后者限制「每个连接上最多几个未响应的请求」。**这两个限制决定了「重试时可能出现乱序」的风险**：若允许 5 个在途请求且其中一个失败重试，后面的成功批可能先落盘，导致乱序。**`enable.idempotence=true` 时这个值被强制为 ≤5 且 broker 侧做去重**，正是为了解决这个问题。

**`getExpiredInflightBatches(now)` 做超时检测。** 每个在途批有过期时间，`Sender` 每次循环检查并处理超时的（重试或失败回调）。**超时重试是「至少一次」语义的来源**。

**`maybeRemoveFromInflightBatches(batch)` 在响应到达时清理。** 成功与失败都走这里，**保证 `inFlightBatches` 与实际在途数量一致** —— 漏清理会导致「以为还有在途，实际没有」从而卡住。

## 关键取舍

**源码事实：** `RecordAccumulator.append` 用 `topicInfo.batches.computeIfAbsent(tp, k -> new ArrayDeque<>())` 按分区分双端队列；`batchSize` 与 `lingerMs` 是两个发送触发条件，后者注释明写 `will trade off some` 延迟；内存来自 `BufferPool free`，`free.deallocate(buffer)` 前把 buffer 置 null 以转移所有权；`ProducerBatch.tryAppend` 可能失败；`Sender.runOnce` 调 `accumulator.ready` 取可发批；`inFlightBatches` 记录在途批；`ReadyCheckResult` 含「最早到期时间」用于精确唤醒。

**架构推论：**

- **两层批处理（同分区合成批、同 broker 合成请求）是 Kafka 吞吐的根基。** 单层批处理只能减少「每条消息的协议开销」；双层还能减少「请求数与网络往返」。**代价是延迟增加**：消息要等同分区的批满、还要等同 broker 的其它分区有批可发。
- **`lingerMs` 是「用延迟换吞吐」的显式旋钮，且源码承认这一点。** 设 0 表示「有就发」（低延迟低吞吐），设 10-100ms 表示「攒一攒再发」（高吞吐高延迟）。**这个参数没有最优值，必须按业务 SLA 调**。
- **内存池 + 阻塞分配构成了生产者的天然背压。** 应用线程在池耗尽时阻塞，发送速率自动降到 broker 能接受的水平。**这比「无界队列 + OOM」健康得多**，代价是「池大小」成为需要调的参数。
- **内存所有权转移（buffer 置 null）是这类池化设计最容易出错的地方。** 若忘记置 null，池会在批还在用时回收这块内存，导致数据被覆盖。**主核的 buffer pool pin/unpin 是同一问题的另一种解法**（显式引用计数而非所有权转移）。
- **在途批限制与重试的组合会产生乱序。** 这是分布式系统的经典问题：重试打破了「先发先到」的假设。**`enable.idempotence` 用「生产者 id + 序列号」在 broker 侧去重并保序**，代价是额外的状态与协议字段。
- **`ReadyCheckResult` 携带「最早到期时间」是性能细节但很重要。** 没有它，网络线程只能固定间隔轮询（如每 1ms），CPU 空转。**有了它，可以精确睡到「下一个批到期」的时刻**。

**而有一处主核明显更强：** 主核 `engine/db/` 的写入路径是**单条、同步、有明确结果**：`db_insert` 返回成功或失败，调用方立即知道结果。Kafka 生产者的 `send` 是**异步、批处理、结果延后**：消息进了累加器就返回（拿到一个 `Future`），实际发送与落盘在后台，失败要重试、可能乱序、可能重复。**同一个「写入一条数据」，在主核里是一次函数调用，在 Kafka 里是「入队 + 等待批满 + 发送 + 等响应 + 可能重试」的状态机。** 这换来了吞吐（批量摊薄开销）与解耦（应用不被网络阻塞），代价是**语义复杂**：调用方必须理解「`send` 返回不代表成功」「重试可能重复」「需要幂等才能保序」。主核因为同步，语义简单到不需要文档解释。

## 源码落点

- `clients/src/main/java/org/apache/kafka/clients/producer/internals/RecordAccumulator.java` —— 累加器。`append`（按分区分队列、分配缓冲、tryAppend）、`ready`（返回 `ReadyCheckResult`）、`batchSize` / `lingerMs`（两个触发条件）、`free`（`BufferPool`）。
- `clients/src/main/java/org/apache/kafka/clients/producer/internals/ProducerBatch.java` —— 批。`tryAppend`（尝试追加，可能失败）、`recordsBuilder`（底层 `MemoryRecordsBuilder`）、`maxRecordSize`（单条上限）。
- `clients/src/main/java/org/apache/kafka/clients/producer/internals/Sender.java` —— 网络线程。`runOnce`（一次循环）、`inFlightBatches`（在途批）、`getExpiredInflightBatches`（超时检测）、`maybeRemoveFromInflightBatches`（清理）。
- 相关类型：`BufferPool`（内存池）、`ReadyCheckResult`（可发批检查结果）、`RecordAppendResult`（追加结果）。

## 参考

- [Apache Kafka 官方文档](https://kafka.apache.org/documentation/)
- [Kafka 生产者配置：batch.size 与 linger.ms](https://kafka.apache.org/documentation/#producerconfigs)
- [Apache Kafka GitHub 仓库](https://github.com/apache/kafka)
- [KIP-98：幂等生产者与事务](https://cwiki.apache.org/confluence/display/KAFKA/KIP-98+-+Exactly+Once+Delivery+and+Transactional+Messaging)

## 与主核 / AI 的关系

主核 `engine/db/` 与 Kafka 生产者代表两种「写入」语义。对照两者，给 agent 五条工程启示：

1. **先问「写是同步确认还是异步延后」。** 主核同步返回结果，Kafka 的 `send` 只保证入队。**异步写入要求调用方处理「结果未知」状态**，这会影响整个上层 API 的设计（回调、Future、错误传播）。
2. **批处理是吞吐的根本来源，代价是延迟。** 两层批处理（分区批 + broker 请求）能摊薄协议与网络开销。**主核若做批量导入，同样应做「按目标分组」的两层批**。
3. **内存池 + 阻塞分配 = 天然背压。** 比无界队列健康得多。**主核的写入缓冲若也用池，必须明确「池耗尽时是阻塞还是报错」**。
4. **内存所有权转移要写注释。** `Set buffer to null, so that deallocate doesn't return it back to free pool` 这一行注释避免了多少 use-after-free。**主核里任何「所有权转移」的地方都应有同等注释**。
5. **重试与并发的组合会产生乱序，必须显式解决。** 幂等生产者用「id + 序列号」在 broker 侧去重保序。**主核若做「异步写入 + 重试」，同样需要这个机制**，否则「先写后到」会覆盖正确数据。

## 数据结构长什么样

### RecordAccumulator

持有 BufferPool free、topicInfo.batches（按 tp 的 Deque<ProducerBatch>）。

### ProducerBatch

tryAppend 判断能否塞进；recordsBuilder、maxRecordSize。

### Sender 与 inFlightBatches

在途批表 —— 超时检测与重试。

### ReadyCheckResult

可发分区集合、是否还有未满批、最早到期时间。

### 为什么用 ArrayDeque

双端队列 —— 尾进头出。

### 为什么有 topicInfo

按 topic 分组 —— 一结构。

### 为什么有 buffer

一块可复用内存 —— 一对象。

### 为什么有 recordsBuilder

构 MemoryRecords —— 一 builder。

### 为什么有 maxRecordSize

单条上限 —— 一值。

### 为什么有 inFlightBatches

在途跟踪 —— 一表。

### 为什么 await 的是 Future

结果延后 —— 一对象。

### 为什么有 RecordAppendResult

追加结果 —— 一结构。

### 为什么 buffer 置 null

所有权转移 —— 一个动作。

### 为什么有 maxTimeToBlock

阻塞时间 —— 一值。

### 为什么有 batchSize

批阈值 —— 一值。

### 为什么有 max.block.ms

应用等待上限 —— 一值。

### 为什么有 metadata

主题路由 —— 一对象。

### 为什么有 partition

分区 —— 一值。

### 为什么有 compression

压缩 —— 一选项。

### 为什么有 acks

确认级别 —— 一值。

### 为什么有 retries

重试 —— 一值。

### 为什么有 dq.peekLast

填尾部 —— 一调用。

### 为什么有 dq.poll

发送头 —— 一调用。

### 为什么 computeIfAbsent

懒建队列 —— 一方法。

### 为什么用 Map

按 tp —— 一映射。

### 为什么需要线程安全

多线程 —— 一约束。

### 为什么有 sender 实例

网络线程 —— 一对象。

### 为什么有 batch 对象而非字节

要追踪元数据 —— 一对象。

### 为什么有 attempt

重试次数 —— 一值。

### 为什么有 retry 记录

知重试 —— 一状态。

### 为什么有 done

完成标记 —— 一值。

### 为什么有 nodes

递归节点 —— 一参数。

### 为什么有 route

路由到 leader —— 一信息。

### 为什么有 ProduceRequest

按 broker 聚合 —— 一请求。

### 为什么有 TopicPartition

分区键 —— 一对象。

### 为什么有 records

记录集合 —— 一列表。

### 为什么有 serializedSize

序列化大小 —— 一值。

### 为什么有 creationTime

创建时间 —— 一值。

### 为什么有 expired

过期 —— 一判断。

### 为什么有 leaderEpoch

一致性 —— 一值。


### 为什么 batch 要能自检

tryAppend 判断 —— 一个方法。

### 为什么 ready 要返回最早到期

精确唤醒 —— 一个时间。

### 为什么有 credits

流控 —— 一个值。

### 为什么有 max_record_size

限制 —— 一个值。

### 为什么有 append 的返回值

成功与否 —— 一个结果。


### 为什么有 ProducerBatch 级别的记录

一个批含多条 —— 一批记录。

### 为什么 MemoryRecords 要 builder

逐步构造 —— 一 builder。

### 为什么批有 baseOffset

定位 —— 一个值。

### 为什么批有 partition

归属 —— 一个值。

### 为什么批有 topic

归属 —— 一个值。

### 为什么批有 epoch

写序 —— 一值。

### 为什么批有 onComplete

回调 —— 一函数。


### 为什么批的完成要广播

allComplete —— 一状态。

### 为什么批大小会增长

累积 —— 一动作。

### 为什么批有序列

追踪 —— 一个值。

## 一次操作里数据怎么变

### 一次 一次 send

KafkaProducer.send → append → peekLast().tryAppend → 失败则从池分配 buffer 建新批入队尾。

### 一次 一次 ready

遍历分区队列判头部批满或等够 —— 加入可发列表并算最早到期。

### 一次 一次发送聚合

同 broker 多分区批打包成一个 ProduceRequest —— 第二层批。

### 一次 一次响应清理

maybeRemoveFromInflightBatches —— 成功失败都走。

### 一次 一次 tryAppend

塞得进 true、塞不进 false —— 两分支。

### 一次 一次建新批

从池分配 buffer、建 ProducerBatch、入队尾 —— 一链。

### 一次 一次唤醒网络线程

发送通知 —— 一次。

### 一次 一次超时检测

getExpiredInflightBatches(now) —— 一次。

### 一次 一次重试

重试或回调失败 —— 一两路。

### 一次 一次幂等模式

在途 ≤5 —— 一个约束。

### 一次 一次分配失败

池满等 max.block.ms —— 一极限。

### 一次 一次得到结果

回调 —— 一对象。

### 一次 一次 order 保证

幂等保序 —— 一机制。

### 一次 一次失败回调

通知应用 —— 一步。

### 一次 一次响应到达

清理在途 —— 一步。

### 一次 一次循环 runOnce

三次调用 —— 一顺序。

### 一次 一次 ready 返回

ReadyCheckResult —— 一对象。

### 一次 一次转请求

按 broker 聚合 —— 一动作。

### 一次 一次交给网络

NetworkClient —— 一调用。

### 一次 一次等响应

inFlight —— 一状态。

### 一次 一次超时

重试或失败 —— 一分支。

### 一次 一次批满触发

batchSize 满 —— 标记可发。

### 一次 一次时间到

lingerMs 到 —— 标记可发。

### 一次 一次两者都到

任一即可 —— 一个二选一。

### 一次 一次发送失败

重试或回调 —— 一分支。

### 一次 一次全部完成

异步通知 —— 一事件。

### 一次 一次内存归还

批完成后归还 —— 一动作。

### 一次 一次聚合到 broker

按 broker 分组 —— 一步。

### 一次 一次发送到 leader

route 到分区 leader —— 一步。

### 一次 一次等待回执

inFlight 跟踪 —— 一状态。

### 一次 一次可能截断

请求大小受限制 —— 一约束。

### 一次 一次响应归一

成功失败 —— 一分支。

### 一次 一次清理完成

移出 inFlight —— 一步。


### 一次 一次算出到期时间

下一批何时到期 —— 一个值。

### 一次 一次挂起等唤醒

等这个时间 —— 一动作。

### 一次 一次到期就发

不再等 —— 一分支。

### 一次 一次全部就绪

一次发多个 —— 一动作。

## 边界与常见误解

- 不是 send 返回即成功：只是入队。
- 不是 lingerMs 为 0 就没有延迟：仍有批与网络开销。
- 不是 lingerMs 固定最优：按 SLA 调。
- 不是队列只有一个批：一队多批，尾部在填、头部待发。
- 不是 buffer 不置 null 没事：会 use-after-free。
- 不是幂等是可选增益：它强制在途 ≤5。

- 不是队列里的批都一样：有在填有已满。
- 不是 tryAppend 永远成功：可能失败。
- 不是池不够就报错：会阻塞等。
- 不是 inFlight 漏清理没事：会卡住。
- 不是重试保序：可能乱序。

- 不是每个 send 只有一个回调。
- 不是池会自动扩容：固定上限。
- 不是 ready 一次就够：循环判。
- 不是超时就不重试：可重试。
- 不是幂等默认开：可配。

- 不是 runOnce 只做一件事：三件。
- 不是批必满才发：等够也发。
- 不是 ready 免费：遍历分区数。
- 不是响应必然成功：错误也走清理。

- 不是批内存能直接还给池：要先完成。
- 不是再分配一定成功：可能超时。
- 不是发送立刻拿响应：异步。
- 不是最大批数固定：看配置。

- 不是分区 leader 永远在：会变。
- 不是响应必来：可能超时。
- 不是批能无限攒：有上限。
- 不是每个批都成功：失败要处理。
- 不是内存足够大最好：溢出风险。
