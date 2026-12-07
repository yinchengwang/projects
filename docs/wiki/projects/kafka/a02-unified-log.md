---
project: kafka
feature: unified-log
title: UnifiedLog 的段管理与 LEO
page_type: feature
schema_version: 1
refs:
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/UnifiedLog.java
    symbols: [UnifiedLog, appendAsLeader, appendAsFollower, logEndOffset]
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/LogSegment.java
    symbols: [LogSegment, read, size]
---
## 一句话职责

`UnifiedLog` 是一个分区日志的门面：它管理「当前有哪些段」、维护日志末端偏移（LEO）与日志起始偏移（logStartOffset），并提供「按偏移读到记录」与「追加记录」两个入口。它不负责副本同步（那是 `ReplicaManager` 与 `Partition`），也不负责元数据事务。

## 机制是什么

**段集合被封在 `LocalLog` 里，`UnifiedLog` 只持有它。** `UnifiedLog` 的字段 `private final LocalLog localLog` 就是全部段；`LocalLog` 用跳表（`ConcurrentSkipListMap`）按 `baseOffset` 有序组织段。**跳表而非数组，是因为「按偏移找段」要做「找不大于目标的最大键」这类范围查找**，跳表天然支持。

**两套偏移各有含义，不能混。** `logEndOffset`（LEO）是「下一条记录将写入的偏移」，等于最后一个段的 `baseOffset + size`；`localLogStartOffset` 是「日志的起始偏移」，随保留策略删除旧段而推进。**两者之差是「当前保留的数据量」**，但注意还有第三个数 `highWatermark`（HW，在 `Partition` 里），它是「已复制到所有 ISR 的偏移」，消费者只能读到 HW。

**`appendAsLeader` 与 `appendAsFollower` 是两个不同的入口。** 前者是「本机是 leader，接受生产者写入」，它要分配偏移、可能触发段滚动、更新 LEO，并且**要论证「这条记录能否立刻被认为已提交」**（单副本时 LEO 即 HW；多副本时 HW 要等 follower 追上）。后者是「本机是 follower，接收 leader 复制过来的数据」，**偏移由 leader 决定，本地只做「校验连续性 + 追加」**。

**段滚动的触发条件是「当前段满了」。** 达到 `segment.bytes` 配置的大小就切一个新段。**滚动是生成新 `LogSegment` 对象并替换 `localLog` 的最后一个条目**，不是修改现有段 —— 因为段一旦开始写就不再改名（文件名带 `baseOffset`）。

**`read` 是「定位段 + 读批」的组合。** 给定起始偏移与最大字节数，先找「包含该偏移的段」，再从段内读出一批 record batch。**返回值是「读到的记录 + 下一个偏移」**，让调用方能连续拉取。

**`UNKNOWN_OFFSET` 是个显式的哨兵值。** `UnifiedLog` 里 `public static final long UNKNOWN_OFFSET = LocalLog.UNKNOWN_OFFSET` —— 用它表示「这个位置的偏移未知」（比如空段的 LEO）。**显式哨兵比用 -1 或 0 好**，因为这些值可能是合法偏移。

**LEO 的推进有严格的单调性要求。** 无论 leader 还是 follower，LEO 只能增不能减。**若发现外部传入的偏移小于当前 LEO，实现必须拒绝或告警** —— 因为「日志末端往回退」意味着数据丢失，通常只发生在「截断」（truncation）这个需要显式授权的操作里。

## 怎么实现的

**追加路径（leader）**：`appendAsLeader(records, origin, ...)` → 校验 LEO 单调 → 若当前段容量不足则滚动 → 调 `LogSegment.append` 写入并更新 LEO → 返回「写入后的 LEO」。

**追加路径（follower）**：`appendAsFollower(records, leaderEpoch)` → 校验第一条记录的偏移是否等于本地 LEO → 不等于则拒绝（说明本地有空洞或重复）→ 调 `LogSegment.append` → 更新 LEO。

**两者的关键差别在「偏移由谁定」。** Leader 自己分配（当前 LEO 就是新偏移），follower 必须信任 leader 给的偏移并验证连续。**这个不对称是复制的本质**：leader 是权威，follower 只做「按序落地」。

**段滚动时 `localLog` 的最后一个条目被替换成新段。** 跳表的 key 是新段的 `baseOffset`，插入后「按偏移找段」会自动落到新段。**旧段保持不变**（它已经写满，不再有写入），只是不再是「最后一个」。

**删除旧段走的是「移除 `localLog` 的头部条目」。** 保留策略（按时间或按大小）判断哪些段可以删，然后从跳表头移除。**跳表的头删除是 O(log n)**，不需要移动数组。**这就是「日志型存储删除旧数据很便宜」的具体实现**。

**`read` 的「找段」是一次跳表查找。** `localLog.floorEntry(offset)` 拿到「不大于 offset 的最大 key 对应段」，然后在该段内定位。**若 offset 小于 `localLogStartOffset`，说明数据已被删除**，读取应立即返回「偏移越界」而不是继续找。

**`size` 是段的大小，用于判断是否需要滚动。** `LogSegment.size` 返回 `.log` 文件的字节数，**这是滚动的唯一依据**（按字节而非按条数，因为条数无法预知每条多大）。

**HW 的推进在 `Partition` 里，不在 `UnifiedLog` 里。** `UnifiedLog` 只知道「本地有多少数据」，`Partition` 才知道「副本们各自追到哪」。**这个分层让 `UnifiedLog` 可以被单机场景（无副本）直接使用**，不必关心 ISR。

## 关键取舍

**源码事实：** `UnifiedLog` 持有 `private final LocalLog localLog`，用 `ConcurrentSkipListMap` 按 `baseOffset` 组织段；`logEndOffset` 是「下一条写入位置」，`localLogStartOffset` 是「保留起点」；`appendAsLeader` 自己分配偏移，`appendAsFollower` 校验连续性后按 leader 给的偏移落地；`UNKNOWN_OFFSET` 是显式哨兵；`LogSegment.size` 是滚动的依据；段滚动是「替换 `localLog` 最后一个条目」。

**架构推论：**

- **LEO 与 HW 分开是「本地已知」与「全局已确认」的分离。** LEO 是本机事实（我写了多少），HW 是集群事实（多少人确认了）。**若只有一个游标，就无法表达「写入成功但暂不可读」这个状态** —— 而这正是多副本一致性的核心。
- **跳表而非有序数组，让「按偏移找段」是 O(log n)。** 段的数量在数千量级（每段 GB 级），log n 只有十几。用数组的话「插入新段」要移动元素，而删除旧段更麻烦。**跳表的天然有序 + O(log n) 增删是这里的最优选择**。
- **段滚动「替换最后一个条目」而非「修改段对象」，是因为段的文件名包含 `baseOffset`。** 一旦文件创建，它的身份就固定了。**不可变的命名让「按文件名找段」无需打开文件**，这是启动时快速加载的关键。
- **`appendAsFollower` 校验连续性，是防止「静默空洞」的唯一防线。** 若允许任意偏移写入，中间缺一段就不会被发现，直到消费者读到空洞报错。**提前拒绝让问题在写入侧暴露**，比在读侧暴露好得多。
- **`UNKNOWN_OFFSET` 这类显式哨兵优于隐式的 -1/0。** 因为在某些场景（空段、刚开始写）-1 和 0 都可能是合法值。**主核的页号、事务 id 也应有显式的「无效值」常量**，而不是靠「约定 0 无效」。
- **`UnifiedLog` 不知道 ISR，让它可以被单机模式复用。** 单机 Kafka 没有副本，`Partition` 里 HW 恒等于 LEO。**这种「按能力分层」的设计让同一份存储代码服务两种部署形态**，代价是「谁负责推进 HW」这件事需要在两层之间明确约定。

**而有一处主核明显更强：** 主核 `engine/db/` 的存储结构是**B+ 树 + 页 + 单一位置**：一条记录只有一个「家」（某个页的某个槽位），更新是就地改写（或写新版本由 MVCC 判定），删除是标记。Kafka 的 `UnifiedLog` 是「只能追加」的 —— 更新一条消息意味着追加一条新记录（同 key），旧的那条要等日志压缩才消失。**同一个「修改一条数据」的操作，在主核里是一次页写，在 Kafka 里是「再写一条 + 等待后台压缩」。** 这让 Kafka 的读取路径必须处理「同一个 key 有多条记录，取最后一条」的逻辑，而主核的读取天然只有一份。但主核的 B+ 树写入要做页分裂与随机 IO，Kafka 的追加永远是顺序写 —— **这是「读简单」与「写便宜」的交换**，Kafka 选后者是因为它的负载是「一次写入、多次不同消费者读取」，顺序写的收益远大于读路径的复杂度。

## 源码落点

- `storage/src/main/java/org/apache/kafka/storage/internals/log/UnifiedLog.java` —— 分区日志门面。`UnifiedLog`（类本身）、`appendAsLeader`（leader 写入）、`appendAsFollower`（follower 写入）、`logEndOffset`（LEO）、`localLog`（段集合）、`localLogStartOffset`（起始偏移）、`UNKNOWN_OFFSET`（哨兵）。
- `storage/src/main/java/org/apache/kafka/storage/internals/log/LogSegment.java` —— 段。`read`（按偏移读批）、`size`（字节数，滚动的依据）。
- 段集合实现：`storage/src/main/java/org/apache/kafka/storage/internals/log/LocalLog.java`（`ConcurrentSkipListMap` 组织的段集合）。
- 上游调用方：`core/src/main/scala/kafka/cluster/Partition.scala`（决定何时调 leader/follower 两个入口，见 b01 篇）、`core/src/main/scala/kafka/server/ReplicaManager.scala` 的 `appendToLocalLog`。

## 参考

- [Apache Kafka 官方文档](https://kafka.apache.org/documentation/)
- [Kafka 复制协议与 HW/LEO](https://kafka.apache.org/documentation/#replication)
- [Apache Kafka GitHub 仓库](https://github.com/apache/kafka)
- [KIP-101：基于 leader epoch 的截断](https://cwiki.apache.org/confluence/display/KAFKA/KIP-101+-+Alter+Replication+Protocol+to+use+Leader+Epoch+rather+than+High+Watermark+for+Log+Truncation)

## 与主核 / AI 的关系

主核 `engine/db/` 与 Kafka 的 `UnifiedLog` 代表两种「数据可修改性」的设计。对照两者，给 agent 五条工程启示：

1. **先问「数据是可更新还是只追加」。** 主核可更新（就地或新版本），Kafka 只追加。**只追加意味着「同一个逻辑对象的多个版本共存」**，读路径必须自己解决「取最新」，写路径则获得纯顺序 IO。**这个选择决定了整个系统的读写特征**。
2. **LEO 与 HW 的分离是「本地事实」与「集群事实」的分层。** 任何分布式存储都需要这一对游标（Raft 的 `lastLogIndex` 与 `commitIndex`、Paxos 的「已接受」与「已选定」）。**主核若做复制，同样必须区分**。
3. **不可变的名字让定位无需打开文件。** Kafka 的段文件名带 `baseOffset`，`UnifiedLog` 靠文件名就能找段。**主核的物理文件名（含 oid/relfilenode）同理** —— 命名即索引。
4. **显式哨兵值优于隐式约定。** `UNKNOWN_OFFSET` 比「0 表示无效」清楚。**主核若有类似的「无效值」语义，应定义常量而非散落魔数**。
5. **按能力分层让同一份代码服务多种部署。** `UnifiedLog` 不知道 ISR，所以单机与集群共用。**主核若要做「单机/分布式」两态，应把「决策层」与「存储层」切开**，让存储层对拓扑无感。
