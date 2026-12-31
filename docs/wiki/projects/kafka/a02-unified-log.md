---
project: kafka
feature: unified-log
title: UnifiedLog 的段管理与 LEO
page_type: feature
schema_version: 2
refs:
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/UnifiedLog.java
    symbols: [UnifiedLog, appendAsLeader, appendAsFollower, logEndOffset]
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/LogSegment.java
    symbols: [LogSegment, read, size]
---

<figure class="wiki-viz" data-viz="kafka-a02-unified-log" data-kind="flow-chart" data-title="Kafka UnifiedLog 段管理与 LEO：跳表、两套偏移与两个追加入口"></figure>

## 先讲个场景

### 场景一：段集合是跳表

ConcurrentSkipListMap 按 baseOffset 组织段 —— 范围查找天然支持。

### 场景二：两套偏移不能混

LEO 是「下一条写入位置」，localLogStartOffset 是「保留起点」，HW 在 Partition 里。

### 场景三：两个追加入口

leader 自己分配偏移，follower 校验连续性后按 leader 给的偏移落地。

### 场景四：HW 不在这层

UnifiedLog 只知道本地有多少数据，ISR 在 Partition 里。

### 场景五：段的数量在数千量级

每段 GB 级 —— log n 只有十几。

### 场景六：删除旧段是头删除

保留策略判断哪些段可删 → 从跳表头移除。

### 场景七：同一份存储代码服务两种部署

单机 Kafka 没有副本 —— Partition 里 HW 恒等于 LEO。

### 场景八：问题在写入侧暴露

follower 校验连续性，拒绝静默空洞。

### 场景九：段是物理切分单元

一个段对应一组文件 —— LogSegment。

### 场景十：偏移与物理位置两步

按偏移找段 → 段内定位 —— 两次。

### 场景十一：单机恒等

单机 Kafka 没有副本 —— HW 恒等于 LEO。

### 场景十二：不负责副本同步

ReplicaManager 与 Partition 才是。

### 场景十三：不负责元数据事务

门面只做段与偏移。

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

## 数据结构长什么样

### LocalLog 的跳表

key 是 baseOffset，value 是 LogSegment —— 一个有序映射。

### 三个偏移量

logEndOffset（LEO）、localLogStartOffset、highWatermark（HW，在 Partition）。

### UNKNOWN_OFFSET

public static final long UNKNOWN_OFFSET = LocalLog.UNKNOWN_OFFSET —— 显式哨兵。

### LogSegment

段对象，size 是 .log 文件字节数 —— 滚动的依据。

### 为什么是跳表不是数组

插入新段要移动元素、删除旧段更麻烦 —— 跳表天然有序 + O(log n) 增删。

### 为什么 LEO 是「下一条写入位置」

等于最后一个段的 baseOffset + size —— 一个约定。

### 为什么 logStartOffset 会推进

随保留策略删除旧段而推进 —— 一个游标。

### 为什么 HW 要在 Partition 里

「副本们各自追到哪」只有 Partition 知道 —— 分层。

### 为什么 UNKNOWN_OFFSET 是常量

-1 与 0 可能是合法偏移 —— 显式哨兵更好。

### 为什么 size 是 .log 字节数

条数无法预知每条多大 —— 按字节。

### 为什么 localLog 是 final 字段

段集合只换内容不换对象 —— 一个引用。

### 为什么 logEndOffset 是方法不是字段

从最后一个段算 —— 派生值。

### 为什么 localLogStartOffset 也是派生的

从第一个段算 —— 同构。

### 为什么段用 ConcurrentSkipListMap

并发安全 + 有序 —— 两个属性。

### 为什么 key 用 baseOffset 而非序号

按偏移查天然有序 —— 类型一致。

### 为什么读要返回下一个偏移

调用方连续拉 —— 一个游标。

### 为什么段对象是不可变的名字

文件名带 baseOffset —— 身份固定。

### 为什么用 floorEntry 而不是 ceiling

找不大于目标的段 —— 之前的段。

### 为什么起点偏移与终点都要

一个算可保留量，一个算下一条位置。

### 为什么高端要在另一层

ISR 推进需要集群信息 —— 不在本级。

### 为什么局部偏移叫 localLogStartOffset

本地视角 —— 名字里有 local。

### 为什么段滚动不是原地改

写满就换 —— 一个替换。

### 为什么 UNKNOWN_OFFSET 要跨类共享

UNKNOWN_OFFSET 在 LocalLog 与 UnifiedLog 都有 —— 同一哨兵。

### 为什么 appending 要返回 LEO

调用方要知道最新位置 —— 一个返回。

### 为什么 LocalLog 独立成类

段管理是一组范围操作 —— 一个集合。

### 为什么段用对象而非键值对

段有自己的方法（read、append、size）—— 类。

### 为什么读取要按段

记录存放在段内 —— 先定段。

### 为什么 HW 不在本地读路径

消费者读已提交 —— 一致性。

### 为什么 logStartOffset 要推进

删除旧段 —— 游标跟着走。

### 为什么 logEndOffset 要与段算

段是实际承载 —— 从段推导。

### 为什么 localLogStartOffset 同样派生

从第一个段 —— 对称。

### 为什么段集合不对外暴露

门面只给方法 —— 封装。

### 为什么段要有 baseOffset

相对偏移与文件名 —— 一个锚点。

## 一次操作里数据怎么变

### 一次 一次 leader 追加

校验 LEO 单调 → 容量不足滚动 → LogSegment.append → 更新 LEO。

### 一次 一次 follower 追加

校验第一条偏移等于本地 LEO → 不等拒绝 → 追加 → 更新 LEO。

### 一次 一次段滚动

生成新 LogSegment 替换 localLog 最后一个条目 —— 旧段不变。

### 一次 一次 read

floorEntry(offset) 找段 → 段内读批 → 返回记录与下一个偏移。

### 一次 一次滚动替换

localLog 最后一个条目换成新段 —— 跳表 key 是新 baseOffset。

### 一次 一次头删除

保留策略删旧段 → 移除头部条目 —— O(log n)。

### 一次 一次 read 找段

floorEntry(offset) → 不大于 offset 的最大 key —— 定位。

### 一次 一次越界读

offset 小于 logStartOffset → 立即返回偏移越界。

### 一次 一次下一起始偏移

read 返回「读到的记录 + 下一个偏移」—— 连续拉取。

### 一次 一次 LEO 校验

传入偏移小于当前 LEO → 拒绝或告警。

### 一次 一次追加后的 LEO

返回写入后的 LEO —— 一个返回值。

### 一次 一次滚动后的旧段

保持不变 —— 写满不再写。

### 一次 一次追加引发的索引更新

段内 append 顺带更新索引 —— a01 的机制。

### 一次 一次 LEO 单调约束

leader 与 follower 都要 —— 两个入口。

### 一次 一次 followers 校验

第一条偏移等于本地 LEO —— 否则拒绝。

### 一次 一次 leader 分配

当前 LEO 就是新偏移 —— 自增。

### 一次 一次 read 的越界检查

小于起始偏移 —— 直接返回越界。

### 一次 一次 read 的结果

记录 + 下一个偏移 —— 两样。

### 一次 一次查找段

floorEntry(offset) —— 一次跳表查询。

### 一次 一次两套偏移的关系

LEO 减起始偏移 —— 保留量。

### 一次 一次 HW 与 LEO 差

未确认的尾部 —— 差别。

### 一次 一次删除后

localLogStartOffset 推进 —— 新起点。

### 一次 一次删除前

旧段仍在 —— 可读。

### 一次 一次滚动后

新段接替最后一段 —— 链路连续。

### 一次 一次 follower 落后

本地 LEO 小于 leader —— 差距。

### 一次 一次 follower 超前

不可能 —— 有连续性校验。

### 一次 一次 leader 切换

LEO 不回头 —— 除非截断。

### 一次 一次 read 的结束

到最大字节数或段尾 —— 两种结束。

### 一次 一次 HW 推进

Partition 侧 —— 不在这一层。

## 边界与常见误解

- 不是 LEO 可以回退：只能增，截断是显式授权操作。
- 不是 follower 能自由分配偏移：必须信 leader 给的并校验连续。
- 不是 HW 在 UnifiedLog 里：在 Partition。
- 不是段对象可改：文件名带 baseOffset，身份固定。
- 不是段满了才滚动之外别的触发：size 是唯一依据。

- 不是段可修改：文件名带 baseOffset，身份固定。
- 不是 HW 在 UnifiedLog：在 Partition。
- 不是 -1 或 0 一定无效：可能是合法偏移。
- 不是条数决定滚动：字节数决定。
- 不是单机没有 HW：恒等于 LEO。

- 不是 leader 也要校验连续性：它自己分配，但也要单调。
- 不是段永远不删：保留策略会删旧段。
- 不是 LEO 能直接给消费者读：消费者读 HW。

- 不是段的数量很少：数千量级。
- 不是段名可改：改名会让身份丢失。
- 不是本地偏移能直接给消费者：要过 HW。
- 不是 UNKNOWN_OFFSET 是普通值：它是哨兵。

- 不是 LEO 在所有场景都能前进：截断时可以退但需授权。
- 不是段删除会改偏移：只改起点偏移。

- 不是 HW 与 LEO 永远相等：多副本时 HW 落后 LEO。
- 不是所有段都能读：起始偏移之前的数据已删。

- 不是偏移能任意跨段：每段只覆盖自己的区间。
