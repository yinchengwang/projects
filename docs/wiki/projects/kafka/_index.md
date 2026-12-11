---
project: kafka
page_type: overview
display_name: Apache Kafka
repo: https://github.com/apache/kafka
license: Apache-2.0
language: Java
stars: 34252
stars_as_of: 2026-11-23
refs:
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/LogSegment.java
    symbols: [LogSegment, append]
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/UnifiedLog.java
    symbols: [UnifiedLog, appendAsLeader]
  - path: core/src/main/scala/kafka/cluster/Partition.scala
    symbols: [Partition, PartitionState, highWatermark]
  - path: raft/src/main/java/org/apache/kafka/raft/KafkaRaftClient.java
    symbols: [KafkaRaftClient, poll]
  - path: clients/src/main/java/org/apache/kafka/clients/producer/internals/RecordAccumulator.java
    symbols: [RecordAccumulator, append, ready]
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/Cleaner.java
    symbols: [Cleaner, clean]
---
## 一句话职责

Apache Kafka 是分布式提交日志：它把「消息」按 topic-partition 组织成只能追加的日志，用多副本 + ISR 保证持久性，用消费组协议让多个消费者分担读取。它不存「当前值」（那是数据库的事），存的是「变更序列」—— 这正是它能同时服务「消息队列」与「流处理」两种场景的原因。

## 机制是什么

Kafka 的机制可以按五条主线切分，本目录的 11 篇机制页正好一一对应：

**A 日志存储与索引。** 一个分区日志被切成若干段（`LogSegment`），每段有三份文件：`.log` 存 record batch 字节、`.index` 存偏移索引、`.timeindex` 存时间索引。两套索引都是稀疏的（`indexIntervalBytes` 控制密度），条目大小分别是 8 字节与 12 字节。`UnifiedLog` 是段集合的门面，用 `ConcurrentSkipListMap` 按 `baseOffset` 组织，维护 LEO 与 `localLogStartOffset`。

**B 副本复制与高水位。** `Partition` 维护本机副本的角色、ISR 集合与高水位（HW = ISR 中最小 LEO）。复制是「拉」模型：follower 主动 fetch，leader 响应并更新进度。ISR 变更必须经 controller 批准，因为 ISR 是集群级事实。`leaderEpoch` 用于截断判定（KIP-101），替代了旧的「按 HW 截断」。

**C KRaft 元数据。** `QuorumController` 把每个元数据变更包装成 `ControllerWriteEvent` 串行执行，用 `OffsetControl` 管三个偏移（`nextWriteOffset` / `lastCommittedOffset` / `lastStableOffset`），维护不可变的 `MetadataImage` 镜像。`KafkaRaftClient` 实现「Kafka 风格的 Raft」—— 五种 RPC、voter/observer 区分、`EndQuorumEpoch` 主动退位。

**D 客户端批处理与拉取。** 生产者侧 `RecordAccumulator` 按分区分双端队列攒批，`batchSize` 与 `lingerMs` 两个触发条件，内存来自 `BufferPool`。`Sender` 从累加器取可发批并「按 broker 聚合请求」。消费者侧 `Fetcher` 分三层（请求/缓冲/解析），`ConsumerSubscriptionState` 管三级状态（主题订阅/分区分配/位点）。

**E 协调者与日志压缩。** `GroupMetadataManager` 管四类组（classic / consumer / share / streams），rebalance 由客户端 leader 计算分配。`LogCleaner` 对 compact 分区做两遍扫描（`buildOffsetMap` 建稀疏哈希表 + `cleanSegments` 重写），只保留每个 key 的最新值与宽限期内的墓碑。

**盘点范围**：仓库 7703 个文件。核心源码分布：`clients/src/main/java` 1357 文件 / 178616 行、`core/src/main/scala` 51 / 23027、`storage/src/main/java` 123 / 24926、`metadata/src/main/java` 179 / 27570、`group-coordinator/src/main/java` 114 / 46658、`raft/src/main/java` 91 / 18588。本目录 11 篇覆盖这六处的核心路径；`connect/`（连接器）、`streams/`（流处理库）、`shell/`（命令行）、`tools/` 不单独建页。

## 怎么实现的

11 篇机制页按 5 组组织，前四组各 2 篇、A 组 3 篇：

- **A-日志存储与索引**：`a01-log-segment`（日志段总览）、`a02-unified-log`（UnifiedLog 的段管理与 LEO）、`a03-offset-time-index`（偏移索引与时间索引的 8/12 字节取舍）
- **B-副本复制与高水位**：`b01-partition-replication`（分区状态机与高水位推进）、`b02-replica-fetch`（副本拉取与 leader/follower 角色）
- **C-KRaft 元数据**：`c01-quorum-controller`（QuorumController 的元数据事件写入）、`c02-kraft-raft`（KRaft 共识与日志复制）
- **D-客户端批处理与拉取**：`d01-producer-batching`（生产者累加器与批发送）、`d02-consumer-fetch`（消费者拉取与位点管理）
- **E-协调者与日志压缩**：`e01-group-coordinator`（消费组协调者与 rebalance）、`e02-log-compaction`（日志压缩与 Cleaner）

**读的顺序建议**：先读 A 组理解「数据存在哪、怎么定位」，再读 B 组看「多副本怎么保持一致」；C 组是元数据面（另一套共识），D 组是客户端侧（批处理与拉取），E 组是两个后台任务。**B 组是全局骨架**（写入的持久性承诺），其余各组都要靠它做上下文。

**为什么这 10 个机制最可验证**：每篇的 refs 都指向有明确类名与方法的文件，且符号在正文里被真实解释。`OffsetIndex.ENTRY_SIZE = 8` 与 `TimeIndex.ENTRY_SIZE = 12`、`HighWatermarkFilename = "replication-offset-checkpoint"`、`MAX_BATCH_SIZE_BYTES = 8 * 1024 * 1024`、`MAX_NUMBER_OF_BATCHES = 10`、`MAX_FETCH_WAIT_MS = 500`、`MetadataImage.EMPTY`、`SkimpyOffsetMap` 的条目构成 —— 全部可在源码中直接对照。

## 关键取舍

**源码事实：** 段的偏移索引 8 字节 / 时间索引 12 字节且均为稀疏（`bytesSinceLastIndexEntry` 与 `indexIntervalBytes` 控制密度）；`TimeIndex.maybeAppend` 只在时间戳单调时追加；`UnifiedLog` 用 `ConcurrentSkipListMap` 组织段，`appendAsLeader` 自分配偏移、`appendAsFollower` 校验连续性；HW = ISR 最小 LEO 且 ISR 变更要经 controller；`OffsetControl` 三个偏移；`KafkaRaftClient` 自称 `a Kafkaesque version of the Raft protocol`；生产者两层批处理（分区批 + broker 请求）；压缩两遍扫描且保持原偏移不变。

**架构推论：**

- **Kafka 的整个设计都在为「顺序 IO + 不可变日志」这一个选择服务。** 追加写、段切分、稀疏索引、HW 复制、日志压缩 —— 每一个都是为了「不随机改写磁盘」。**代价是「更新」必须变成「追加新版本 + 后台压缩」**，读路径要处理多版本。
- **「拉模型」贯穿读写两侧。** follower 拉日志、消费者拉消息，服务端从不主动推。**这让服务端无状态可扩展**，代价是延迟要靠 purgatory 挂起请求来补偿。
- **HW 与 LEO 的分离、`lastCommittedOffset` 与 `lastStableOffset` 的分离，本质是「已写入」与「可安全读」的分离。** 这个区分在分布式系统里反复出现（Raft 的 `lastLogIndex` vs `commitIndex`）。
- **批处理是吞吐的根本，出现在三处：生产者的 `ProducerBatch`、broker 的 `ProduceRequest` 聚合、消费者的 `CompletedFetch`。** 三层批处理各自摊薄不同环节的开销。
- **参数之间存在隐性耦合。** `LogCleaner` 的 `numThreads` 增大会减小每线程哈希表，碰撞概率上升；`dedupeBufferSize / numThreads` 的除法关系让「调线程数」意外影响正确性。**这类耦合是最容易在调优时踩的坑**。
- **每个常量都对应具体的场景假设。** `indexIntervalBytes`（读放大 vs 索引大小）、`lingerMs`（延迟 vs 吞吐）、`replica.lag.time.max.ms`（可用性 vs 一致性）、`max.in.flight`（吞吐 vs 乱序风险）—— 场景一变，全部失效。

**而有一处主核明显更强：** 主核 `engine/db/` 是**单进程、单套 latch、单套 WAL、单套 MVCC 事务**的数据库内核：`latch_lock()/latch_unlock()` 成对、xid 显式传参、catalog 与数据页在同一个 pager 下、可见性判断集中在 `txn/` 一处，**一条写入从拿到 latch 到返回可以在一个函数栈里读完**。Kafka 把同一条路径拆成「生产者攒批 → Sender 发请求 → leader 追加 → follower 拉取 → HW 推进 → 消费者拉取 → 位点提交流程」七个阶段，跨三个进程（生产者、broker、消费者）、两层共识（KRaft 管元数据、ISR 管数据）。**同一个「这条消息写成功了吗、能读到了吗」的问题，在主核里读一个 `txn/` 目录，在 Kafka 里要跨七个阶段取证。** 这是「分布式 + 不可变日志」的必然代价 —— 但它换来的是主核给不了的东西：跨机器容错、水平扩展、订阅式消费。**选 Kafka 的前提是你需要这些，否则它的复杂度全是净负担。**

## 源码落点

盘点与选择依据（路径均在 `.cache/repos/kafka` 下）：

- `storage/src/main/java/org/apache/kafka/storage/internals/log/` —— 日志存储。`LogSegment.java`（段与双索引）、`OffsetIndex.java` / `TimeIndex.java`（两套索引）、`UnifiedLog.java`（段集合门面）、`LocalLog.java`（跳表组织）、`Cleaner.java` / `LogCleaner.java`（压缩）、`SkimpyOffsetMap.java`（稀疏哈希表）、`LogFileUtils.java`（文件命名）。
- `core/src/main/scala/kafka/` —— 服务端核心。`cluster/Partition.scala`（分区状态机）、`server/ReplicaManager.scala`（副本调度与拉取）。
- `metadata/src/main/java/org/apache/kafka/` —— KRaft 元数据。`controller/QuorumController.java`（事件队列与偏移控制）、`image/MetadataImage.java`（不可变镜像）。
- `raft/src/main/java/org/apache/kafka/raft/KafkaRaftClient.java` —— Raft 共识。
- `clients/src/main/java/org/apache/kafka/clients/` —— 客户端。`producer/internals/RecordAccumulator.java` / `ProducerBatch.java` / `Sender.java`（生产者批处理）、`consumer/internals/Fetcher.java` / `ConsumerSubscriptionState.java` / `FetchBuffer.java` / `FetchCollector.java`（消费者拉取）。
- `group-coordinator/src/main/java/org/apache/kafka/coordinator/group/` —— 组协调。`GroupCoordinatorService.java`（RPC 入口）、`GroupMetadataManager.java`（四类组元数据）。
- `clients/src/main/java/org/apache/kafka/common/record/internal/DefaultRecordBatch.java` —— record batch 二进制布局。

未建页但作为上下文引用的模块：`connect/`（Kafka Connect 连接器框架）、`streams/`（Kafka Streams 流处理库）、`shell/`（交互式命令行）、`tools/`（管理工具）、`mirror-maker` / `mirror-coordinator`（跨集群复制）。

## 参考

- [Apache Kafka 官方文档](https://kafka.apache.org/documentation/)
- [Kafka 设计与实现](https://kafka.apache.org/documentation/#design)
- [Kafka 复制与 ISR](https://kafka.apache.org/documentation/#replication)
- [Apache Kafka GitHub 仓库](https://github.com/apache/kafka)

## 与主核 / AI 的关系

主核 `engine/db/` 与 Kafka 代表两种截然不同的系统定位：**单机事务内核**与**分布式提交日志**。对照两者，给 agent 五条工程启示：

1. **先确定「存的是当前值还是变更序列」。** 主核存当前值（可更新），Kafka 存变更序列（只追加）。**这个选择决定了整个系统的读写特征**：前者读简单写复杂（页分裂），后者写简单读复杂（多版本归并）。
2. **「已写入」与「可安全读」必须分开成两个游标。** LEO vs HW、`lastCommittedOffset` vs `lastStableOffset`、Raft 的 `lastLogIndex` vs `commitIndex` —— 同一个模式反复出现。**主核若做复制，同样必须区分**。
3. **拉模型让服务端无状态，代价是延迟靠挂起补偿。** purgatory 是 Kafka 的关键设计。**主核若做任何「等待型」操作，也应考虑「挂起 + 事件唤醒」而非轮询**。
4. **批处理在不同层次重复出现，每层摊薄不同开销。** 生产者批摊薄每消息开销，broker 聚合摊薄网络往返，消费者缓冲摊薄解析。**主核若做批量导入，同样应分层设计**。
5. **参数耦合是最隐蔽的调优陷阱。** `numThreads` 影响哈希表大小、`lingerMs` 影响延迟、`max.in.flight` 影响乱序风险。**主核的 `shared_buffers` / `work_mem` / `maintenance_work_mem` 之间同样存在竞争关系**，必须在文档里说清。
