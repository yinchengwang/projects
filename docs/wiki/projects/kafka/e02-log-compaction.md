---
project: kafka
feature: log-compaction
title: 日志压缩与 Cleaner
page_type: feature
schema_version: 2
refs:
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/LogCleaner.java
    symbols: [LogCleaner]
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/Cleaner.java
    symbols: [Cleaner, clean]
  - path: clients/src/main/java/org/apache/kafka/common/record/internal/DefaultRecordBatch.java
    symbols: [DefaultRecordBatch, RECORDS_OFFSET, LENGTH_OFFSET]
---

<figure class="wiki-viz" data-viz="kafka-e02-log-compaction" data-kind="flow-chart" data-title="Kafka 日志压缩与 Cleaner：稀疏哈希表、两遍扫描与墓碑宽限期"></figure>

## 先讲个场景

### 场景一：按 key 去重

只保留每个 key 的最新值以及墓碑 —— 这是压缩。

### 场景二：稀疏哈希表

存 key 的哈希加最新偏移 —— 内存可控。

### 场景三：两遍扫描

第一遍建表、第二遍重写 —— 必须知道最终状态。

### 场景四：墓碑带宽限期

让消费者看到「这个 key 被删了」—— 一个宽限。

### 场景五：哈希碰撞是正确性风险

误以为最新 —— 保留旧值。

### 场景六：numThreads 有隐性代价

增大线程数减小哈希表 —— 一陷阱。

### 场景七：保持原偏移

消费者位点仍有效 —— 一约束。

### 场景八：增量压缩

代价与变更量成正比 —— 一水位。

### 场景九：不负责 retention

那是删除 —— 一分工。

### 场景十：不负责复制

副本另一回事 —— 一分工。

### 场景十一：读自稀疏段

有空洞 —— 一情况。

### 场景十二：后台整理

不断运行 —— 一动作。

### 场景十三：删除标记保留宽限

一段时间 —— 一期限。

### 场景十四：压缩与 VACUUM 不同

VACUUM 回收空间 —— 不同。

## 一句话职责

日志压缩针对 `cleanup.policy=compact` 的分区：按 key 去重，只保留每个 key 的最新值（以及墓碑记录一段时间），把重写后的段替换掉旧段。它不负责按时间/大小的删除（那是 retention），也不负责副本复制。

## 机制是什么

**压缩的判定依据是一个「稀疏哈希表」`SkimpyOffsetMap`。** 它不是「存所有 key」，而是「存 key 的哈希 + 它最新对应的偏移」。`SkimpyOffsetMap` 的 Javadoc 写明每个条目占 `the number of bytes in the hash plus an 8 byte offset`。**用哈希而非原文，是为了让内存占用可控** —— 存原文的话，一个 1KB 的 key 就要 1KB 内存。

**哈希表是「稀疏」的，意味着可能碰撞。** `SkimpyOffsetMap` 接受 `hashAlgorithm` 参数（MD2/MD5/SHA-1/SHA-256/SHA-384/SHA-512，注释里列全了）。**碰撞的后果是「误以为某条记录是最新的」**，即保留了旧值删了某个新值 —— 这是压缩的正确性风险，只能靠「表足够大 + 好哈希」降低概率。

**压缩分两遍扫描。** 第一遍 `buildOffsetMap` 扫「脏区间」全量记录，把每个 key 的最新偏移填进 `SkimpyOffsetMap`；第二遍 `cleanSegments` 再扫一遍，用 `shouldRetainRecord(map, ...)` 判断「这条记录是否该保留」。**两遍扫描是因为「必须知道某个 key 的最终偏移才能决定早期副本是否该删」**，一遍扫不出来。

**`shouldRetainRecord` 有三个条件。** 一是「`map.get(key)` 等于这条记录的偏移」（即它就是最新那条）；二是「这条记录是墓碑（delete marker）且在 `deleteHorizonMs` 之内」；三是「它是事务标记」。**三个条件是或的关系，任一满足即保留**。

**墓碑记录有「宽限期」。** 代码里 `shouldRetainDeletes = batch.deleteHorizonMs().isEmpty() || currentTime < batch.deleteHorizonMs().getAsLong()` —— **意思是「若批没设删除期限，或者当前时间还没到期限，就保留删除标记」**。这个宽限期让消费者有机会看到「这个 key 被删了」，否则消费者会一直以为这个 key 还有值。

**段按大小分组后再压缩。** `groupSegmentsBySize(...)` 把相邻的段合成一组，保证「一组的源数据不超过 `Integer.MAX_VALUE`」（代码注释明确提到这点）。**分组的意义是「一次压缩的输入不超过内存/地址空间限制」**。

**缓冲区大小由 `dedupeBufferSize` 决定。** `new SkimpyOffsetMap((int) Math.min(config.dedupeBufferSize / config.numThreads, Integer.MAX_VALUE), config.hashAlgorithm())` —— **注意除的是 `numThreads`**：总缓冲被平均分给每个清理线程。**所以「增大线程数」会「减小每个线程的哈希表」，碰撞概率上升**。

**`ioBufferSize / config.numThreads / 2` 是每个线程的 IO 缓冲。** 再除 2 是因为「读缓冲 + 写缓冲」各占一半。**这个除法链说明所有资源都是「总量 / 线程数」的分配模式**。

**`maxMessageSize` 限制单条记录大小。** 超过这个大小的记录无法被压缩（因为读不进缓冲）。**这是一条隐式的「最大消息尺寸」约束**。

## 怎么实现的

**压缩循环**：`LogCleaner` 后台线程周期性检查哪些分区「可压缩」（脏数据比例超过 `min.cleanable.dirty.ratio`）→ 对每个分区调 `Cleaner.clean` → `buildOffsetMap` 扫脏区间建表 → `groupSegmentsBySize` 分组 → 对每组 `cleanSegments` 重写 → 用新段替换旧段。

**`buildOffsetMap(log, cleanable.firstDirtyOffset(), upperBoundOffset, offsetMap, stats)` 是第一遍。** 从「第一个脏偏移」扫到「上界偏移」，把每条记录 key 的偏移写进表（后写覆盖先写，因此最终留下的是最新偏移）。

**`cleanSegments(log, group, offsetMap, currentTime, stats, transactionMetadata, legacyDeleteHorizonMs)` 是第二遍。** 逐条读，`shouldRetainRecord` 返回 true 的写进新段，false 的跳过。**写新段时保持原偏移**（不重新编号），这样消费者的位点仍然有效。

**新段替换旧段走「原子提交」。** 与合并一样，产出新段后用一次编辑把「删旧段 + 加新段」打包提交。**中途失败则新段是孤儿，旧段仍是权威**。

**`shouldRetainRecord` 的实现细节在 `Cleaner` 内部类里。** 代码里有 `return Cleaner.this.shouldRetainRecord(map, retainLegacyDeletesAndTxnMarkers, batch, record, stats, currentTime)` —— **`retainLegacyDeletesAndTxnMarkers` 是个开关**，控制「是否保留旧式删除标记与事务标记」，用于兼容老版本。

**`DefaultRecordBatch` 的偏移常量说明「批的头部结构」是压缩必须理解的东西。** `LENGTH_OFFSET` 是批长度字段的位置，`RECORDS_OFFSET = RECORDS_COUNT_OFFSET + RECORDS_COUNT_LENGTH` 是记录开始的位置。**压缩时要能定位「批里每条记录的 key 与 offset」，因此必须知道批的二进制布局**。

**压缩不改变偏移，这是关键约束。** 重写后的记录保持原偏移，只是「中间的一些被跳过了」。**因此压缩后的段在偏移上是「稀疏」的** —— 读的时候要处理「这个偏移不存在」的情况。

**脏区间是「增量压缩」的基础。** `firstDirtyOffset` 是上次压缩的水位，只有它之后的才需要重扫。**这让重复压缩的代价与「新增脏数据量」成正比，而不是与「总数据量」成正比**。

## 关键取舍

**源码事实：** `SkimpyOffsetMap` 每条目占「哈希字节数 + 8 字节偏移」，接受 `hashAlgorithm` 参数（MD2/MD5/SHA-1/SHA-256/SHA-384/SHA-512）；压缩分两遍（`buildOffsetMap` 建表 + `cleanSegments` 重写）；`shouldRetainRecord` 三条件（最新偏移 / 墓碑在宽限期内 / 事务标记）；`shouldRetainDeletes = batch.deleteHorizonMs().isEmpty() || currentTime < batch.deleteHorizonMs().getAsLong()`；`dedupeBufferSize / config.numThreads` 是每线程哈希表大小；`ioBufferSize / config.numThreads / 2` 是每线程 IO 缓冲；`groupSegmentsBySize` 保证一组源数据不超 `Integer.MAX_VALUE`；`retainLegacyDeletesAndTxnMarkers` 是兼容开关。

**架构推论：**

- **用哈希而非原文，是内存与正确性的直接交换。** 存原文能 100% 准确但内存爆炸；用哈希内存可控但可能碰撞（误删新值）。**`hashAlgorithm` 参数让用户能在「碰撞概率」与「CPU 开销」之间选**，这是把权衡暴露给使用者的做法。
- **线程数与哈希表大小是耦合的，这是容易被忽略的隐性陷阱。** 增大 `numThreads` 会减小每线程的 `SkimpyOffsetMap`，碰撞概率上升。**用户在调线程数优化 CPU 时，可能无意中降低了压缩正确性**。这类「参数耦合」必须在文档里说明。
- **两遍扫描是「必须知道最终状态才能决定早期副本」的必然结果。** 单遍无法解决 —— 看到第一条时不知道后面还有没有同 key 的。**代价是 IO 翻倍**，但压缩是后台任务，可以接受。
- **保持原偏移不变，让消费者位点仍然有效。** 若压缩后重新编号，所有消费者的位点都会错位。**这个约束让压缩「对上层透明」**，代价是压缩后的段在偏移上稀疏，读时要处理空洞。
- **墓碑的宽限期是「删除语义」的必要设计。** 若立刻删掉墓碑，消费者永远不知道这个 key 被删了（它只看到 key 消失）。**宽限期让消费者有机会读到墓碑并清理自己的状态**。
- **`groupSegmentsBySize` 的 `Integer.MAX_VALUE` 上限是 Java 数组/缓冲的限制。** 一组源数据超过 2GB 就没法一次性读入。**这个上限决定了「压缩的批大小」**，也解释了为什么要分组。
- **增量压缩（脏区间）让代价与「变更量」成正比。** 全量重扫的代价会随数据增长而增长，增量让它是常数级。**这是所有「后台整理」任务的通用模式**（主核的 `VACUUM` 也是增量）。

**而有一处主核明显更强：** 主核 `engine/db/` 的「压缩」语义完全不同 —— `VACUUM` 回收的是「已删除行占用的空间」，**不改变行的身份（ctid 可能变但主键与数据不变）**，且不需要维护「每个 key 的最新版本」这种映射。Kafka 的压缩是「按 key 去重」，本质上是**把日志这种「追加型结构」模拟成「KV 存储」** —— 这需要 `SkimpyOffsetMap` 这种额外的数据结构来回答「哪个版本是最新」。**同一个「清理冗余数据」的需求，在主核里是「标记 + 回收空间」，在 Kafka 里是「哈希表 + 两遍扫描 + 重写段」。** 主核之所以简单，是因为它有「当前位置」这个概念（行的最新版本就在原地）；Kafka 的日志只有「追加」，没有「当前位置」，所以必须靠压缩显式收敛。这是「不可变日志」与「可变表」的根本差异。

## 源码落点

- `storage/src/main/java/org/apache/kafka/storage/internals/log/LogCleaner.java` —— 清理器门面。`LogCleaner`（类本身）、`dedupeBufferSize / numThreads` 的分配、`SkimpyOffsetMap` 的构造、`ioBufferSize / numThreads / 2` 的 IO 缓冲分配。
- `storage/src/main/java/org/apache/kafka/storage/internals/log/Cleaner.java` —— 压缩核心。`clean`（入口）、`buildOffsetMap`（第一遍建表）、`cleanSegments`（第二遍重写）、`shouldRetainRecord`（保留判定）、`groupSegmentsBySize`（按大小分组）、`retainLegacyDeletesAndTxnMarkers`（兼容开关）。
- `storage/src/main/java/org/apache/kafka/storage/internals/log/SkimpyOffsetMap.java` —— 稀疏哈希表。`SkimpyOffsetMap`（类本身）、`bytesPerEntry`（每条目字节数）、`slots`、`put` / `get`。
- `clients/src/main/java/org/apache/kafka/common/record/internal/DefaultRecordBatch.java` —— 批布局。`DefaultRecordBatch`、`LENGTH_OFFSET`、`RECORDS_OFFSET`、`RECORD_BATCH_OVERHEAD`。
- 配置来源：`CleanerConfig` 的 `LOG_CLEANER_DEDUPE_BUFFER_SIZE_PROP`、`LOG_CLEANER_DEDUPE_BUFFER_LOAD_FACTOR_PROP`。

## 参考

- [Apache Kafka 官方文档](https://kafka.apache.org/documentation/)
- [Kafka 日志压缩](https://kafka.apache.org/documentation/#compaction)
- [Apache Kafka GitHub 仓库](https://github.com/apache/kafka)
- [KIP-354：增加最大日志压缩延迟](https://cwiki.apache.org/confluence/display/KAFKA/KIP-354%3A+Increase+the+maximum+log+compaction+delay)

## 与主核 / AI 的关系

主核 `engine/db/` 与 Kafka 日志压缩代表两种「清理冗余」的方式。对照两者，给 agent 五条工程启示：

1. **先问「有没有『当前位置』这个概念」。** 主核有（行的最新版本在原地），Kafka 没有（只有追加日志）。**没有当前位置就必须靠额外结构（这里是哈希表）来收敛多版本**。设计时若选了「只追加」，就要准备好这套结构。
2. **哈希替代原文是内存与正确性的交换，要暴露给使用者。** `hashAlgorithm` 参数就是这种暴露。**主核若有类似的「近似结构」（如布隆过滤器），同样应让用户选精度参数**。
3. **参数之间的隐性耦合必须文档化。** `numThreads` 增大会减小每线程哈希表 → 碰撞概率上升。**这类耦合在主核里也存在（如 `shared_buffers` 与 `work_mem` 的竞争），必须在文档里点明**。
4. **后台整理任务要用「增量水位」控制代价。** `firstDirtyOffset` 让压缩代价与变更量成正比。**主核的 `VACUUM` 用 `relfrozenxid` 等水位同理**。
5. **保持标识不变让整理对上层透明。** 压缩后偏移不变，消费者位点仍有效。**主核的 `VACUUM FULL` 会改变 ctid，这正是它「不透明」的原因** —— 设计整理机制时要明确「哪些标识必须稳定」。

## 数据结构长什么样

### SkimpyOffsetMap

每个条目 = 哈希字节数 + 8 字节偏移；hashAlgorithm 六种。

### shouldRetainRecord 三条件

最新偏移 / 墓碑在宽限期内 / 事务标记 —— 或的关系。

### shouldRetainDeletes

batch.deleteHorizonMs().isEmpty() || currentTime < deleteHorizonMs。

### 资源分配链

dedupeBufferSize / numThreads 与 ioBufferSize / numThreads / 2。

### 为什么用哈希不用原文

内存可控 —— 一取舍。

### 为什么有 8 字节偏移

最新位置 —— 一值。

### 为什么有 load factor

负载 —— 一值。

### 为什么有 slots

槽位 —— 一数。

### 为什么有 bytesPerEntry

每条目字节 —— 一数。

### 为什么有 group

一组段 —— 一列表。

### 为什么有 hashAlgorithm

选择 —— 一参数。

### 为什么有 numThreads

并发 —— 一值。

### 为什么有 ioBufferSize

读写缓冲 —— 一值。

### 为什么有 maxMessageSize

上限 —— 一值。

### 为什么有 transactionMetadata

事务 —— 一对象。

### 为什么有 deleteHorizon

删除期限 —— 一值。

### 为什么有 OffsetMap

偏移映射 —— 一结构。

### 为什么有 Cleaner 类

核心 —— 一对象。

### 为什么有 LogCleaner

门面 —— 一对象。

### 为什么有 CleanerConfig

配置 —— 一对象。

### 为什么有 hash 的大小

条目 —— 一数。

### 为什么有 map.get

查询 —— 一调用。

### 为什么有 put

写入 —— 一调用。

### 为什么有 clear

清空 —— 一调用。

### 为什么有 load factor

负载阈值 —— 一值。

### 为什么有水位

脏区间 —— 一值。

### 为什么有 RECORDS_OFFSET

批内记录起点 —— 一常量。

### 为什么有 LENGTH_OFFSET

长度字段 —— 一常量。

### 为什么有 batch 布局知识

压缩要定位 —— 一要求。

### 为什么有 Overhead

批开销 —— 一值。

### 为什么有 offset map 容量

上限 —— 一值。

### 为什么有 thread 分配

均分 —— 一动作。

### 为什么用 8 字节偏移

Kafka 偏移 64 位 —— 一类型。

### 为什么有哈希算法可选

精度与 CPU —— 一选项。

### 为什么有删除期限

保留墓碑 —— 一值。

### 为什么有事务元数据

事务标记 —— 一对象。

### 为什么有 cleaner 组

分组重写 —— 一单位。

### 为什么有水位

增量 —— 一值。


### 为什么有 map 的容量

决定碰撞 —— 一值。

### 为什么有 entries

数量 —— 一值。

### 为什么有 hash 字节

哈希 —— 一值。

### 为什么有 position

位置 —— 一值。

### 为什么有 batch

批 —— 一对象。

### 为什么有 records

记录 —— 一列表。

### 为什么有 offset

偏移 —— 一值。

### 为什么有 key

键 —— 一值。

### 为什么有 value

值 —— 一值。


### 为什么有 group 的源数据上限

Integer.MAX_VALUE 是 Java 数组/缓冲的限制 —— 一组源数据超过 2GB 就没法一次读入。

### 为什么 maxMessageSize 是隐式约束

读不进缓冲的记录无法被压缩。

### 为什么有 per-thread 内存

总量除线程数 —— 一分配模式。

### 为什么有 dedupeBufferSize

总去重缓冲 —— 一配置。

### 为什么有 ioBufferSize

总 IO 缓冲 —— 一配置。

### 为什么有 numThreads

线程数 —— 一配置。


### 为什么有 load 因子

哈希表负载 —— 一个配置。

## 一次操作里数据怎么变

### 一次 一次压缩循环

LogCleaner 周期检查可压缩分区 → Cleaner.clean → buildOffsetMap → groupSegmentsBySize → cleanSegments 重写。

### 一次 一次脏区间

firstDirtyOffset 是上次水位 —— 之后的才重扫。

### 一次 一次替换

新段用原子提交替换旧段 —— 失败则新段是孤儿。

### 一次 一次读空洞

压缩后偏移稀疏 —— 要处理不存在。

### 一次 一次脏比率

min.cleanable.dirty.ratio —— 一阈值。

### 一次 一次建表

后写覆盖先写 —— 最终最新。

### 一次 一次判保留

三条件任一 —— 一判断。

### 一次 一次写新段

保持偏移 —— 一步。

### 一次 一次替换

原子 —— 一动作。

### 一次 一次失败

旧段权威 —— 一结果。

### 一次 一次清理线程

后台线程 —— 一角色。

### 一次 一次选中分区

可压 —— 一选择。

### 一次 一次读脏

逐条 —— 一动作。

### 一次 一次入表

最新 —— 一覆盖。

### 一次 一次第二遍

判 —— 一动作。

### 一次 一次写出

保留 —— 一步。

### 一次 一次循环

周期 —— 一循环。

### 一次 一次判断

可压 —— 一判断。

### 一次 一次清理

执行 —— 一动作。

### 一次 一次完成后

替换 —— 一动作。

### 一次 一次水位推进

推进 —— 一值。

### 一次 一次下一轮

继续 —— 一循环。

### 一次 一次保留事务标记

条件三 —— 一或。

### 一次 一次跳过旧值

不保留 —— 一动作。

### 一次 一次跳过墓碑

过期 —— 一动作。

### 一次 一次写成功

新段 —— 一对象。

### 一次 一次提交

原子 —— 一动作。

### 一次 一次清理完成

推进 —— 一值。

### 一次 一次选择组

groupSegmentsBySize —— 一调用。

### 一次 一次重写组

cleanSegments —— 一调用。

### 一次 一次写临时

新段 —— 一对象。

### 一次 一次改名

提交 —— 一动作。

### 一次 一次更新水位

推进 —— 一值。

### 一次 一次下轮

继续 —— 一循环。


### 一次 一次 scan 表

读 —— 一动作。

### 一次 一次判最新

判 —— 一动作。

### 一次 一次写记录

写 —— 一动作。

### 一次 一次跳过

跳 —— 一动作。

### 一次 一次提交

提 —— 一动作。

### 一次 一次失败

失败 —— 一状态。

### 一次 一次恢复

恢复 —— 一动作。

## 边界与常见误解

- 不是压缩改偏移：保持原偏移，读时要处理空洞。
- 不是单遍能压：必须两遍。
- 不是墓碑立刻删：有 deleteHorizonMs 宽限期。
- 不是线程越多越快：每线程哈希表变小、碰撞概率上升。
- 不是所有记录能压：超过 maxMessageSize 读不进。
- 不是全量重扫：is 脏区间增量。

- 不是压缩改数据：数据变新值。
- 不是每次都可压：要脏比率。
- 不是表越大越好：内存。
- 不是单条都能压：有上限。
- 不是偏移重排：保持。

- 不是删除与压缩一回事：policy 不同。
- 不是压缩要停服务：后台。
- 不是哈希表必然准确：会碰撞。
- 不是保留全部历史：只最新。
- 不是宽限期无限：会到期。

- 不是所有段都能压：按组。
- 不是每组都大：有上限。
- 不是每轮都全量：增量。
- 不是压缩后段格式变：同格式。
- 不是哈希表永不溢出：会满。

- 不是事务标记可删：要保留。
- 不是宽限期不设也行：不设会有问题。
- 不是批布局无关：要解析。
- 不是组固定：按大小。
- 不是偏移空间连续：有空洞。

- 不是重写就原地改：生成新段。
- 不是失败回滚：旧段保留。
- 不是每线程同样内存：均分。
- 不是所有分区都要压：compact 才。
- 不是压缩影响 append：追加不变。
