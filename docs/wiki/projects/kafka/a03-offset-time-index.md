---
project: kafka
feature: offset-time-index
title: 偏移索引与时间索引：8 字节与 12 字节的取舍
page_type: feature
schema_version: 2
refs:
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/OffsetIndex.java
    symbols: [OffsetIndex, ENTRY_SIZE, lookup, entrySize]
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/TimeIndex.java
    symbols: [TimeIndex, ENTRY_SIZE, maybeAppend, lookup]
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/LogSegment.java
    symbols: [LogSegment, bytesSinceLastIndexEntry, indexIntervalBytes, append]
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/AbstractIndex.java
    symbols: [AbstractIndex, maxIndexSize]
---

# 偏移索引与时间索引：8 字节与 12 字节的取舍

## 先讲个场景

一本厚字典，正文有一千页。如果你想找「第 7342 个字」，总不能从第一页翻起——那要翻一千页。

于是字典末尾加了一份目录：不是每个字都列，而是每十页列一行「第 7340 个字在第 731 页」。找第 7342 个字时，先看目录定位到第 731 页，再从那里翻两页就到了。

这份目录很薄，只有正文字数的十分之一。**代价是那「翻两页」**——你不可能直接落到那一格，总要从最近的一个目录条目往后走几步。

Kafka 的分区索引就是这么一份目录。`.log` 文件是正文，`.index` 是「偏移 → 物理位置」的目录，`.timeindex` 是「时间戳 → 偏移」的第二份目录。这一页要讲的是：**这两份目录的每一行分别占几个字节、为什么不一样、以及追加记录时到底隔多久才肯写一行**。

顺带说清一件常被搞混的事：这三份文件不是「正文 + 一份目录」，而是**同一个段的三份并列文件**，文件名前缀相同、只后缀不同（`00000000000000000000.log`、`.index`、`.timeindex`）。删段时三个一起删，移动段时三个一起移——**任何一次「只处理 .log」的操作都会让段进入不一致状态**。这也是运维 Kafka 时最容易犯的错：手动清理大文件时只删了 `.log`，留下孤立的索引，broker 启动后发现索引指向不存在的字节，整个段被标记为损坏。

## 一句话职责

`.index` 用每条 8 字节的稀疏映射把「offset」换成「文件字节位置」，`.timeindex` 用每条 12 字节的稀疏映射把「时间戳」换成「offset」——两者都不精确到记录，只精确到 `indexIntervalBytes` 的粒度。

## 机制是什么

### 它解决什么

两个查找方向：

1. **按 offset 找记录**：消费者说「我要从 offset 1000000 开始读」，怎么不扫整个段？
2. **按时间找 offset**：运维说「查昨天 14:00 之后的数据」，怎么把时间换成 offset 再查？

### 它不解决什么

三条边界，很容易想当然：

- **不精确到字节**。索引只保证「从这里往后扫一定能找到」，不保证「这个位置就是目标」。**稀疏是设计，不是缺陷。**
- **不做跨段合并**。一个段一份索引，段与段之间互不知道。跨段查找由 `UnifiedLog` 遍历段的基准偏移决定。
- **不索引消息内容**。它只存位置，不存 key、value、header。要按内容找，那是消费端或外部索引的事。

### 上下游是谁

- **上游**：`LogSegment.append` 在写入记录后累加字节数，越过阈值就调 `offsetIndex().append(...)` 和 `timeIndex().maybeAppend(...)`。
- **下游**：`OffsetIndex.lookup(targetOffset)` 返回 `OffsetPosition`（offset + 物理位置），`TimeIndex.lookup(targetTimestamp)` 返回 `TimestampOffset`。调用方拿到位置后自己顺序扫 `.log`。
- **邻居**：`AbstractIndex` 是两个索引的公共基类，统一处理文件预分配、内存映射、条目计数。

## 数据结构长什么样

### `.index`：每条 8 字节

```java
// OffsetIndex.java
private static final int ENTRY_SIZE = 8;
```

8 字节拆成两个 4 字节 int：

| 字段 | 类型 | 宽度 | 偏移 | 含义 |
|---|---|---:|---:|---|
| `relativeOffset` | int32 | 4 | 0 | 该条目的 offset 减去段的 `baseOffset` |
| `position` | int32 | 4 | 4 | 该 offset 在 `.log` 文件里的物理字节位置 |

<figure class="wiki-viz" data-viz="index-entry-struct" data-kind="struct-layout" data-title="OffsetIndex 与 TimeIndex 的条目物理布局"></figure>

**为什么是相对偏移而不是绝对 offset？** 因为绝对 offset 是 `long`（Kafka 的 offset 类型是 int64），8 字节；加上 4 字节位置就是 12 字节，索引直接胖 50%。而**段内的偏移跨度有限**——一个段默认 1 GB 数据，按每条消息几十字节算也就千万量级，4 字节 int（21 亿）绰绰有余。

代价是：查索引时必须先知道段的 `baseOffset`，把相对值加回去。这正是「先找段、再找记录」的访问模式，本来就要先定位段，所以这个代价是零。

### `.timeindex`：每条 12 字节

```java
// TimeIndex.java
private static final int ENTRY_SIZE = 12;
```

| 字段 | 类型 | 宽度 | 偏移 | 含义 |
|---|---|---:|---:|---|
| `timestamp` | int64 | 8 | 0 | 记录的时间戳（毫秒） |
| `offset` | int32 | 4 | 8 | 该时间戳对应的 offset |

**为什么时间戳必须是 8 字节？** 毫秒级 Unix 时间戳在 2026 年已经约 1.79×10¹²，远超 int32 上限 2.15×10⁹。用 int 会立刻溢出——这不是「未来某天」的问题，是现在就不能用。

**为什么 offset 这里是 4 字节 int 而不是相对偏移？** 因为 `TimeIndex` 的整体语义是「给一个时间戳，返回一个 offset」，它返回的 offset 要和 `baseOffset` 相加后使用，存 4 字节 int 足够表示段内偏移。**注意这里存的不叫 `relativeOffset`，代码里就是普通 int**——同样是 4 字节，语义却是「段内偏移量」。

### 索引文件是预分配 + 内存映射

`AbstractIndex` 的构造函数里做了 `raf.setLength(roundDownToExactMultiple(maxIndexSize, entrySize()))`——**文件在创建时就被拉到最大尺寸**，然后把整个文件 map 进内存。

**好处**：追加时不需要检查文件够不够长、不需要扩容；查找走的是内存访问，不经过系统调用。

**代价**：索引文件在磁盘上始终占满 `maxIndexSize`。一个有 10 MB 索引配额的段，即使实际只写了 1 MB 条目也占 10 MB。**对高密度小分区的集群，这个浪费会累积**——所以 `log.index.size.max.bytes` 要按分区规模调。

**为什么用 `roundDownToExactMultiple` 而不是直接 `setLength(maxIndexSize)`？** 因为条目是固定长度的记录数组，文件长度必须是 `ENTRY_SIZE` 的整数倍，否则按 `position / ENTRY_SIZE` 算出的条目数会出现小数。**向下取整而不是向上**：宁可少一格，也不要留半格——半格会让 `entries()` 与实际能读到的条目数不一致，二分查找在最后一格会越界。

**内存映射的位置指针就是条目数。** `entries()` 的实现是 `mmap().position() / ENTRY_SIZE`——**没有独立的计数器字段**。这让「追加条目」与「更新计数」变成同一个动作（`putInt` + `putInt` 自动推进 position），省掉了一个需要持久化的字段，也省掉了「计数与实际不一致」这种 bug 的可能。代价是：**如果写入中途崩溃，position 与文件内容会一起停在半条**，所以 `OffsetIndex` 在打开时会检查 `entries() * ENTRY_SIZE != mmap().position()` 并报 `CorruptIndexException`。

<figure class="wiki-viz" data-viz="index-sparse-steps" data-kind="step-machine" data-title="追加记录时，什么时候才写一条索引"></figure>

## 怎么实现的

### 追加路径：先检查、后累加

`LogSegment.append` 的核心循环（真实代码结构）：

```java
for (RecordBatch batch : records.batches()) {
    if (bytesSinceLastIndexEntry > indexIntervalBytes) {
        offsetIndex().append(batchLastOffset, physicalPosition);
        timeIndex().maybeAppend(maxTimestampSoFar(), shallowOffsetOfMaxTimestampSoFar());
        bytesSinceLastIndexEntry = 0;
    }
    var sizeInBytes = batch.sizeInBytes();
    physicalPosition += sizeInBytes;
    bytesSinceLastIndexEntry += sizeInBytes;
}
```

三处容易读错的地方：

1. **检查在累加之前**。所以判据用的是「上一批之后攒了多少」，而不是「包含这一批之后攒了多少」。
2. **判据是严格大于**，不是大于等于。累加器正好等于 `indexIntervalBytes` 时不触发，要再多一条才触发。
3. **写入的 `physicalPosition` 是这一批开始处的位置**，还没加上 `sizeInBytes`。所以索引条目指向的是「这一批的起点」，而不是「这一批的终点」。

第 3 点很重要：索引条目的语义是「offset X 所在的批，从这个位置开始」。查找时从这个位置顺序读，第一批就会命中。

### 查找路径：二分 + 顺序扫

`OffsetIndex.lookup(targetOffset)` 做的是：

1. 二分查找索引条目，找到「不大于 targetOffset 的最后一个」。
2. 返回 `OffsetPosition(baseOffset + relativeOffset, physicalPosition)`。
3. 调用方从 `physicalPosition` 开始顺序读 `.log`，逐批解析直到命中目标 offset。

**第一步是对数级，第二步是线性但范围有限**——最多扫 `indexIntervalBytes` 那么多字节。这两步合起来就是「稀疏索引的完整代价」。

### 时间索引的单调约束

`TimeIndex.maybeAppend(timestamp, offset)` 里的 `maybe` 有实际含义：**只在「新时间戳 ≥ 上一条索引的时间戳」时才追加**。

为什么？因为时间索引要求条目按时间单调递增——否则二分查找就失效了。

**后果**：乱序写入的数据（时间戳更小的）不会进时间索引。这类数据只能靠偏移索引或全扫定位。Kafka 的写入通常按时间递增（生产者按序发送、消息带创建时间），所以这个假设成立——**但如果业务时间戳来自上游且乱序严重，按时间查找就会退化**。

### 段的恢复

`LogSegment.recover` 处理崩溃后的半截写入：进程在追加中途崩溃时 `.log` 末尾可能有半条记录，`recover` 扫描段尾找到最后一条完整记录的位置并截断。

**这一步必须在加载段时做，且必须幂等**——不然重启两次会截断不同长度。

## 一次操作里数据怎么变

设 `indexIntervalBytes = 4096`、每批 1024 字节，从空段开始追加：

| 追加 offset | 进循环时累加器 | 判据 5120>4096? | 写索引 | 累加后 |
|---:|---:|:---:|:---:|---:|
| 0 | 0 | ✗ | 否 | 1024 |
| 1 | 1024 | ✗ | 否 | 2048 |
| 2 | 2048 | ✗ | 否 | 3072 |
| 3 | 3072 | ✗ | 否 | 4096 |
| 4 | 4096 | ✗（等于不触发） | 否 | 5120 |
| 5 | 5120 | ✓ | **是** | 0 |
| 6 | 0 | ✗ | 否 | 1024 |

**注意 offset 4 那一行**：累加器正好 4096，`4096 > 4096` 不成立，所以不写。真正触发的是 offset 5。如果判据写成 `>=`，offset 4 就会多写一条——索引比设计值稍密，读更快、占更大。**这个 off-by-one 是理解这段代码最容易错的地方**。

7 条记录、1 条新索引（不含段首强制那条）。索引是数据的 1/7 密度——稀疏得名副其实。

### 一次查找的数据流

查 offset 3：

1. 二分索引，找到「不大于 3 的最后一个」→ offset 0 那条（假设段首），拿到物理位置 0。
2. 从位置 0 开始顺序读，依次解析 offset 0、1、2、3，命中。
3. 如果查 offset 100，二分找到 offset 5 那条索引，从它的位置开始扫 100−5=95 批。

**最坏情况扫 95 批**——这就是索引间隔带来的残差。

### 写入时 mmap 指针与逻辑偏移的配合

追加一条索引条目的完整动作是两次 `putInt`：

```java
mmap().putInt(relativeOffset(offset));   // 写前 4 字节
mmap().putInt(position);                  // 写后 4 字节
incrementEntries();
```

`mmap()` 是一个 `ByteBuffer`（`MappedByteBuffer`）视图，`putInt` 会自动把 position 前进 4 字节。所以**写完两次数，position 前进 8，正好等于 `ENTRY_SIZE`**——`entries()` 自动加一，不需要显式维护计数器。

这个设计的一个直接好处是**崩溃时的自洽**：如果进程在写第一个 `putInt` 之后、第二个之前挂掉，position 停在 +4 的奇数位置，`entries() * ENTRY_SIZE != mmap().position()` 立刻成立，打开时就会报 `CorruptIndexException` 而不是静默读出错位数据。**「用一个可以自校验的物理指针当计数器」比「另存一个 int 计数器」更安全**——后者在崩溃时可能与实际数据不一致，而且没人会发现。

同一个道理适用于 `physicalPosition`：`LogSegment.append` 里它是**本地变量**，从段的起始位置一路累加，不落盘。它和 mmap position 是两个独立坐标系——**一个是「在 .log 里走了多远」，一个是「在 .index 里写了多少」**，混用会让索引指向错误位置。

**为什么 `physicalPosition` 必须是本地变量、而不能从 `log.sizeInBytes()` 现算？** 因为一个段可能被并发追加（不同分区的段各自单线程，但同一段上的 append 与 truncate 可能交错），从文件长度现算的话，中途被截断会拿到错值。**本地累加器在单次 append 调用内是自洽的**，而跨调用的一致性由「段级写锁」保证。这也解释了为什么 `LogSegment` 上的 `bytesSinceLastIndexEntry` 是字段（要跨调用累积）而 `physicalPosition` 是局部变量（单次调用内用完即弃）——**两者生命周期不同，放错位置会引入竞态**。

## 关键取舍

### 取舍一：为什么用相对偏移

存绝对 offset 要 8 字节 long，条目变 12 字节，索引胖 50%。

**换成绝对偏移会怎样**：索引文件更大、内存映射占更多页缓存、二分比较用 long 反而略慢。好处是不需要 `baseOffset` 参与运算——**但「先用 baseOffset 定位段」本来就是访问路径的第一步**，所以这个好处是空的。

### 取舍二：为什么稀疏而不是全覆盖

全覆盖 = 每条记录一个条目，索引与数据同量级。8 KB 索引能覆盖 1024 条；若每批 1 KB，则 1024 KB 数据要用 8 KB 索引，索引占 0.8%。这个比例看着不高——**但它是纯写放大**：每追加一条记录都要多写 8 字节并更新 mmap 位置。

**完全不建索引会怎样**：每次按 offset 查找都要从段首扫，段 1 GB 时最坏要读 1 GB。这不可接受。

Kafka 选的中间点：索引约为数据的 0.01%–0.1%，读时最多扫 `indexIntervalBytes`（默认 4 KB）那么大的残差。**这个 4 KB 就是「一次 IO 的量级」**——所以残差扫的代价被压在「多读一个页」以内。

### 取舍三：为什么预分配 + mmap

预分配的代价是磁盘占用恒定。mmap 的代价是页缓存与文件尺寸绑定。

**换成按需增长会怎样**：每次追加都可能触发 `ftruncate` 与重新 map，这条路径上会出现不可预测的延迟尖刺。**Kafka 的设计目标是「顺序写要能跑满网卡」**，任何在追加路径上引入系统调用的做法都要被排除。

### 取舍四：为什么时间索引不强制单调却又不接受乱序

它其实**接受**乱序到达的批（`.log` 照样写），只是**不把乱序的时间戳记进时间索引**。

**换成「强制单调、乱序就报错」会怎样**：生产者异步发送、时钟漂移、跨机房时间不同步，都会让合法业务被拒。**Kafka 选择的是「降级索引」而不是「拒绝写入」**——数据还在，只是按时间查不到它，可以靠偏移索引兜底。

## 边界与常见误解

**误解一：以为索引能直接定位到那条记录。**
不能。索引只给「一批的起点」，剩下要顺序扫。**`OffsetIndex.lookup` 返回的是 `OffsetPosition`，不是记录本身**——这个命名区分很重要。

**误解二：以为索引里存的是绝对 offset。**
存的是相对段基偏移的 int32。拿到值必须 `baseOffset + relativeOffset` 才是真实 offset。**跨段时如果不加 baseOffset，会跳到同一个段内的错误位置。**

**误解三：以为索引条目数等于记录数。**
稀疏索引的条目数取决于「累计字节 / `indexIntervalBytes`」，与记录条数无关。**同样的记录数，消息越大，索引条目越少**。

**误解四：以为索引文件大小等于实际条目数 × 条目长度。**
文件是预分配到 `maxIndexSize` 的，实际条目只占前面一段。**`ls -l` 看到的尺寸是配额，不是用量**；真实条目数要看 `entries()`（即 mmap position / ENTRY_SIZE）。

**误解五：以为时间索引能查「任意时间点」。**
它给的是「第一条时间戳不小于目标的位置」，落到具体记录还要顺序扫。而且乱序时间戳根本不在索引里——**按时间查可能查不到实际存在的数据**。

**误解六：以为索引文件损坏只会影响性能。**
`ENTRY_SIZE` 与 position 的不一致会让 `entries()` 算出错的条目数，二分查找直接落在半条数据上，读出来的 `relativeOffset` 与 `position` 是两个无关的 int 拼成的垃圾值——**按它去读 `.log` 会读到完全不相干的位置，且不会报「索引坏了」，只会报「记录解析失败」**。真正该看的是 `CorruptIndexException` 与 `entries() * ENTRY_SIZE` 这个不变量。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `storage/src/main/java/org/apache/kafka/storage/internals/log/OffsetIndex.java` | `OffsetIndex` | 偏移索引主体，8 字节条目 |
| `storage/src/main/java/org/apache/kafka/storage/internals/log/OffsetIndex.java` | `ENTRY_SIZE` | 常量 8，决定一条索引占几字节 |
| `storage/src/main/java/org/apache/kafka/storage/internals/log/OffsetIndex.java` | `lookup` | 二分 + 返回 `OffsetPosition` |
| `storage/src/main/java/org/apache/kafka/storage/internals/log/TimeIndex.java` | `TimeIndex` | 时间索引主体，12 字节条目 |
| `storage/src/main/java/org/apache/kafka/storage/internals/log/TimeIndex.java` | `maybeAppend` | 仅在时间戳单调时追加 |
| `storage/src/main/java/org/apache/kafka/storage/internals/log/LogSegment.java` | `bytesSinceLastIndexEntry` | 索引稀疏度累加器 |
| `storage/src/main/java/org/apache/kafka/storage/internals/log/LogSegment.java` | `indexIntervalBytes` | 索引密度旋钮 |
| `storage/src/main/java/org/apache/kafka/storage/internals/log/AbstractIndex.java` | `maxIndexSize` | 索引文件预分配尺寸 |

## 参考

- [Kafka 文档：日志与索引](https://kafka.apache.org/documentation/#log)
- [Kafka 文档：log.index.interval.bytes 配置](https://kafka.apache.org/documentation/#brokerconfigs_log.index.interval.bytes)
- [Kafka 源码：OffsetIndex](https://github.com/apache/kafka/blob/trunk/storage/src/main/java/org/apache/kafka/storage/internals/log/OffsetIndex.java)
- [Kafka 设计文档：日志压缩与索引](https://kafka.apache.org/documentation/#compaction)

## 与主核 / AI 的关系

主核 `engine/db/` 的 B+ 树索引与 Kafka 的稀疏索引代表两种「数据定位」方式。对照这页，给 agent 五条工程启示：

1. **先问「读是靠索引精确定位，还是有残差扫」。** 主核 B+ 树精确到页，Kafka 是「二分 + 顺序扫」。**残差扫意味着读延迟有下界**，这个下界由 `indexIntervalBytes` 决定，必须与延迟目标对齐。
2. **稀疏密度是可调旋钮，没有最优值。** 索引密 → 读快写慢；索引疏 → 读慢写快。**主核若加任何二级索引，同样要暴露这个密度参数**，而不是硬编码。
3. **相对编码省空间，但要求「先定位容器再算相对值」。** 主核的页内槽位用相对偏移，同一个思路。**相对编码的通用前提是「容器边界先确定」**。
4. **预分配 + mmap 的代价是磁盘占用恒定。** 对大量小分区会显著浪费。主核的 `BLCKSZ` 固定意味着每页都占满，同理——**固定尺寸的设计要评估「对象数量 × 尺寸」的总量**。
5. **降级索引优于拒绝写入。** Kafka 对乱序时间戳是「不进索引」而不是「报错」。**存储引擎遇到无法索引的数据时，优先保证写入成功、显式记录「这部分查不到」**，而不是让上层失败重试。
