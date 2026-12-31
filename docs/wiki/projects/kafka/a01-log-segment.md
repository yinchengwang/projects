---
project: kafka
feature: log-segment
title: 日志段与偏移/时间双索引
page_type: feature
schema_version: 2
refs:
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/LogSegment.java
    symbols: [LogSegment, append, recover, baseOffset]
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/OffsetIndex.java
    symbols: [OffsetIndex, append, lookup, entrySize]
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/TimeIndex.java
    symbols: [TimeIndex, maybeAppend, lookup, lastEntry]
  - path: storage/src/main/java/org/apache/kafka/storage/internals/log/LogFileUtils.java
    symbols: [LogFileUtils]
---

<figure class="wiki-viz" data-viz="kafka-a01-log-segment" data-kind="flow-chart" data-title="Kafka 日志段与偏移/时间双索引：8 字节与 12 字节的取舍"></figure>

## 先讲个场景

### 场景一：一个段是三份并列文件

.log 是正文、.index 是偏移目录、.timeindex 是时间目录 —— 三者同名不同后缀，删段时一起删。

### 场景二：索引每行 8 字节与 12 字节

OffsetIndex 8 字节（4 字节相对偏移 + 4 字节物理位置）、TimeIndex 12 字节（8 字节时间戳 + 4 字节偏移）。

### 场景三：索引稀疏，靠间隔控制

bytesSinceLastIndexEntry 累加，超过 indexIntervalBytes 才写一行索引。

### 场景四：崩溃后要截断半截记录

recover 扫段尾找到最后一条完整记录的位置 —— 追加写加崩溃的必备步骤。

### 场景五：索引是稀疏的

不是每条记录都记一条索引 —— 隔 indexIntervalBytes 才写一行，索引文件只有数据文件的几十分之一。

### 场景六：查找是粗定位加顺序扫

二分到最后一个不大于目标的条目拿物理位置，再从那里顺序读直到命中 —— 稀疏索引的代价就是这一步。

### 场景七：乱序时间戳进不了时间索引

maybeAppend 只在时间戳单调递增时才追加 —— 乱序数据只能靠偏移索引或全扫。

### 场景八：预分配加内存映射

索引预分配到固定最大条目数 —— 查找零系统调用，代价是磁盘上始终占满。

## 一句话职责

`LogSegment` 是分区日志的物理切分单元：一个段对应一组文件（`.log` 数据文件、`.index` 偏移索引、`.timeindex` 时间索引），负责往段里追加记录、按偏移或时间戳定位物理位置、以及从段里读出记录。它不负责跨段管理（那是 `UnifiedLog`），也不负责副本同步。

### 一句话职责

LogSegment 负责段内追加、按偏移或时间定位、以及崩溃恢复；跨段管理归 UnifiedLog，副本同步不在它这里。

## 机制是什么

**一个段是三个文件，不是一份。** `.log` 存原始 record batch 字节，`.index` 存「相对偏移 → 文件物理位置」的稀疏映射，`.timeindex` 存「时间戳 → 偏移」的稀疏映射。`LogFileUtils` 提供了这三个文件名与后缀的构造规则，保证命名一致。

**两套索引的条目大小不同，因为要存的东西不同。** `OffsetIndex` 的 `ENTRY_SIZE` 是 **8 字节**：4 字节相对偏移（相对段基偏移 `baseOffset`）+ 4 字节文件物理位置。`TimeIndex` 的 `ENTRY_SIZE` 是 **12 字节**：8 字节时间戳 + 4 字节偏移。**用相对偏移而不是绝对偏移，是索引能塞进 8 字节的原因** —— 一个段内的偏移跨度有限，4 字节足够。

**索引是稀疏的，不是每条记录都记。** `LogSegment.append` 里有 `bytesSinceLastIndexEntry` 累加器：每追加一条记录累加字节数，超过 `indexIntervalBytes` 才写一条索引并清零。**默认间隔意味着大约每若干 KB 才有一个索引条目**，索引文件因此只有数据文件的几十分之一大小。

**查找是「索引粗定位 + 文件内顺序扫」。** `OffsetIndex.lookup(targetOffset)` 用二分找到「不大于目标偏移的最后一个索引条目」，拿到物理位置，然后从那个位置开始顺序读数据文件直到命中。**稀疏索引的代价就是这一步顺序扫**，但因为索引间隔不大，扫的量有限。

**索引文件是预分配 + 内存映射的。** `OffsetIndex` 的类注释写明：索引文件预分配到固定的最大条目数，查找通过内存映射 + 二分完成。**预分配避免了文件增长时的扩容开销，内存映射让查找不经过系统调用**。代价是索引文件在磁盘上始终占满最大尺寸。

**时间索引支撑「按时间找偏移」。** `TimeIndex.lookup(targetTimestamp)` 返回一个 `TimestampOffset`（时间戳 + 偏移），语义是「第一条时间戳不小于目标的位置」。`lastEntry` 字段缓存最后一条索引条目，用于「查当前最新时间」的快路径。

**段的 `recover` 方法处理崩溃后的半截写入。** 进程在追加中途崩溃时，`.log` 文件末尾可能有半条记录。`recover` 扫描段的尾部，找到最后一条完整记录的位置并截断。**这是「追加写 + 崩溃」场景的必备步骤**，不做的话后续读取会解析出错。

## 怎么实现的

**追加路径**：`append(largestOffset, largestTimestamp, ...)` 把 record batch 字节写进 `.log` → `bytesSinceLastIndexEntry += sizeInBytes` → 若超过 `indexIntervalBytes` 则调 `offsetIndex.append` 与 `timeIndex.maybeAppend` 写索引并清零累加器。

**索引条目的写入是「先写数据再写索引」。** 数据先落 `.log`、拿到物理位置，索引条目才带上这个位置写进 `.index`。**顺序不能反** —— 索引指向一个还不存在的物理位置，读的时候会读到无效数据。

**`timeIndex.maybeAppend` 的 maybe 是有含义的。** 时间索引只在「新时间戳严格大于等于上一条索引的时间戳」时才追加，因为时间索引要求单调递增。**乱序写入的数据（时间戳更小）不会进时间索引**，这类数据只能靠偏移索引或全扫定位。

**`OffsetIndex.append` 在超过最大条目数时会触发 resize。** `LogSegment` 里的 `offsetIndex.resize(offsetIndex.maxIndexSize())` 就是这样被调用的。**resize 意味着索引文件重新预分配**，这个动作发生在追加路径上，因此频繁 resize 会拖慢写入 —— 这也是 `maxIndexSize` 需要配足的原因。

**`recover` 与正常读取共用同一套解析逻辑。** 它从段的起始位置开始逐条解析 record batch 的长度头，直到解析失败或到达文件尾，把有效位置作为段的真实结束。**这条路径是启动时的高频操作**（每个段都要扫尾部），所以实现上要尽量避免全文件扫描 —— 实际做法是从文件尾往前找到一个可解析的位置。

**`baseOffset` 是段的身份。** 段的文件名里带基偏移（`LogFileUtils` 负责构造），加载时通过文件名就能知道这个段覆盖的偏移范围，不必打开文件。**这让「按偏移找段」变成一次文件名比较而不是一次文件读**。

**`.log` 的读取按「批」为单位。** 一个 record batch 内部可能包含多条消息（生产者批处理的结果），读取时把整批字节返回给上层，由上层解析出单条。**批是存储与传输的共同单位**，这决定了 Kafka 的读写放大是「按批」而不是「按条」。

## 关键取舍

**源码事实：** `OffsetIndex.ENTRY_SIZE = 8`（4 字节相对偏移 + 4 字节物理位置），`TimeIndex.ENTRY_SIZE = 12`（8 字节时间戳 + 4 字节偏移）；`LogSegment` 用 `bytesSinceLastIndexEntry` 与 `indexIntervalBytes` 控制索引稀疏度；`OffsetIndex.lookup` 是二分查找；索引文件预分配到固定最大条目数并内存映射；`TimeIndex.maybeAppend` 只在时间戳单调时才追加；`LogSegment.recover` 处理崩溃后的半截写入；`LogFileUtils` 构造三个文件的路径。

**架构推论：**

- **稀疏索引是「索引大小」与「读放大」的直接权衡。** 每条记录都建索引会让索引文件与数据文件同量级（写放大翻倍）；完全不建索引则每次查找都要全扫段。**`indexIntervalBytes` 就是那个旋钮**，Kafka 选的是「索引远小于数据，读时多扫几 KB」。
- **用相对偏移而非绝对偏移，是 8 字节条目能成立的前提。** 若用 8 字节绝对偏移 + 4 字节位置就是 12 字节，索引大一倍。**代价是索引条目必须知道所属段的 `baseOffset`**，跨段查找要先定位段再算相对值 —— 这正好符合「先找段再找记录」的访问模式。
- **时间索引要求单调，这让乱序数据只有偏移索引可用。** Kafka 的写入通常按时间递增（生产者按序发送），所以这个假设成立。**但如果业务时间戳来自上游且乱序严重，按时间查找就会退化** —— 这是「用数据假设换索引紧凑」的典型。
- **追加写 + 分段，让「删除旧数据」变成「删整个段文件」。** 不需要逐条删除、不需要空洞管理，只要按保留策略删掉最旧的段文件即可。**这是日志型存储相对 B+ 树的巨大优势**，代价是「不能就地更新」（更新靠追加新版本 + 压缩）。
- **预分配 + 内存映射让查找零系统调用，但索引文件永远占满。** 一个有 100MB 索引配额的段，即使实际只有 1MB 条目也占 100MB。**对高密度小分区的集群，这个浪费会累积** —— 所以 `maxIndexSize` 要按分区规模调。
- **`recover` 是崩溃恢复的第一道关，必须在加载段时就做。** 若跳过，后续任何读取都可能遇到半条记录并抛异常。**这类「启动时修补」的逻辑必须幂等**（重复执行结果相同），否则重启两次会截断不同长度。

**而有一处主核明显更强：** 主核 `engine/db/` 的存储是**页 + B+ 树**：一条记录的物理位置由 B+ 树的叶子节点唯一确定，「按主键查」是一次树的下降（O(log n)），不需要「索引粗定位 + 顺序扫」。Kafka 的段内查找是「二分索引 + 顺序扫到命中」，最坏情况要扫 `indexIntervalBytes` 那么大的区间。**同一个「按 key 找 value」的操作，在主核里是确定的对数级，在 Kafka 里是「对数 + 线性残差」。** 但主核的 B+ 树写入需要页分裂与随机 IO，Kafka 的追加写是纯顺序 IO。**这是「读优化索引」与「写优化日志」的根本分野** —— Kafka 从设计上就放弃了随机读性能，换来的是磁盘顺序写吞吐能跑满网卡。

## 源码落点

- `storage/src/main/java/org/apache/kafka/storage/internals/log/LogSegment.java` —— 段主体。`append`（追加记录并可能写索引）、`recover`（崩溃后截断半截记录）、`baseOffset`（段基偏移）、`bytesSinceLastIndexEntry`（索引稀疏度累加器）。
- `storage/src/main/java/org/apache/kafka/storage/internals/log/OffsetIndex.java` —— 偏移索引。`ENTRY_SIZE = 8`、`append`（写一条索引）、`lookup`（二分查找 + 返回物理位置）、`entries`（当前条目数）。
- `storage/src/main/java/org/apache/kafka/storage/internals/log/TimeIndex.java` —— 时间索引。`ENTRY_SIZE = 12`、`maybeAppend`（单调时追加）、`lookup`（按时间戳查偏移）、`lastEntry`（最后一条条目缓存）。
- `storage/src/main/java/org/apache/kafka/storage/internals/log/LogFileUtils.java` —— 文件命名。三个文件的路径与后缀构造规则。
- 上游调用方：`storage/src/main/java/org/apache/kafka/storage/internals/log/UnifiedLog.java` 的 `appendAsLeader` / `appendAsFollower`（见 a02 篇）。

## 参考

- [Apache Kafka 官方文档](https://kafka.apache.org/documentation/)
- [Kafka 存储设计：日志段与索引](https://kafka.apache.org/documentation/#log)
- [Apache Kafka GitHub 仓库](https://github.com/apache/kafka)
- [Kafka 内部原理：Log 与 Index](https://kafka.apache.org/40/documentation.html)

## 与主核 / AI 的关系

主核 `engine/db/` 与 Kafka 的日志段代表两种「数据定位」方式。对照两者，给 agent 五条工程启示：

1. **先问「读是靠索引精确定位还是有残差扫」。** 主核是 B+ 树精确到页，Kafka 是索引 + 顺序扫。**残差扫意味着读延迟有下界（要扫完一个索引间隔）**，这个下界由 `indexIntervalBytes` 决定，必须与延迟目标对齐。
2. **稀疏索引的密度是可调旋钮，没有最优值。** 索引密 → 读快写慢，索引疏 → 读慢写快。**主核若加任何二级索引，同样要暴露这个密度参数**，而不是硬编码。
3. **相对偏移省空间，但要求「先定位容器再算相对值」。** 主核的页内槽位（line pointer）用的也是相对偏移，同一个思路。**相对编码的通用前提是「容器边界先确定」**。
4. **预分配 + 内存映射的代价是磁盘占用恒定。** 对大量小分区会显著浪费。主核的 `BLCKSZ` 固定意味着每个页都占满，同理 —— **固定尺寸的设计要评估「对象数量 × 尺寸」的总量**。
5. **启动时的修补逻辑必须幂等。** `recover` 截断半截记录，重复执行应得同一结果。主核的 WAL 重放、页校验修复同样如此 —— **不幂等的修复在「重启两次」时会二次破坏**。

## 数据结构长什么样

### 一个段的三份文件

.log 存 record batch 字节、.index 存相对偏移到物理位置、.timeindex 存时间戳到偏移。

### OffsetIndex 的条目

4 字节相对偏移 + 4 字节物理位置 —— ENTRY_SIZE = 8。

### TimeIndex 的条目

8 字节时间戳 + 4 字节偏移 —— ENTRY_SIZE = 12。

### baseOffset

段的基偏移写在文件名里 —— 相对偏移的基准。

### 为什么是相对偏移

绝对 offset 是 long（8 字节），加 4 字节位置就 12 字节，索引胖 50% —— 段内跨度 4 字节够。

### 为什么条目大小两套

OffsetIndex 8 字节（相对偏移 + 位置）、TimeIndex 12 字节（时间戳 + 偏移）—— 要存的东西不同。

### 为什么有 bytesSinceLastIndexEntry

累加器 —— 控制索引稀疏度的状态字段。

### 为什么有 baseOffset

相对偏移的基准 —— 文件名里带基偏移。

### 为什么 lastEntry 要缓存

TimeIndex 用 lastEntry 查最新时间的快路径 —— 省一次查找。

### 为什么 ENTRY_SIZE 是常量

8 与 12 是写死的 —— 条目定长的索引。

### 为什么索引是预分配的

固定最大条目数 —— 避免追加时扩容。

### 为什么用内存映射读

查找不经过系统调用 —— 一个映射。

### 为什么 recover 从尾部看

半截记录在尾部 —— 扫尾不用全文件。

### 为什么 record batch 是读取单位

批内可能多条消息 —— 存储与传输的共同单位。

### 为什么 baseOffset 在文件名里

加载时不必打开文件就能比较 —— 按偏移找段变成文件名比较。

### 为什么偏移与位置都要存

一个定位、一个长度 —— 两个都缺不了。

### 为什么时间与偏移成对

时间索引指向偏移 —— 两次跳转。

### 为什么要用 long 的偏移

Kafka 的 offset 类型是 int64 —— 全局不溢出。

### 为什么位置是 int32

段内文件位置 —— 4 字节够。

### 为什么索引要固定最大条目

预分配 —— 尺寸已知。

### 为什么 recover 不改文件大小之外的元数据

只需截断 —— 最少的写。


### 为什么索引文件永远占满

预分配到固定最大条目数 —— 高密度小分区会累积浪费。

### 为什么 TimeIndex 与 OffsetIndex 分开

一个按偏移找、一个按时间找 —— 两套查询。

### 为什么 record batch 带长度头

recover 与读取共用同一套解析 —— 长度头决定边界。

### 为什么 baseOffset 只存进文件名

按偏移找段先定位段，再算相对值 —— 访问模式如此。

### 为什么没有逐条索引

索引会与数据同量级 —— 写放大翻倍。


### 为什么索引只记到字节粒度

定位到物理位置而非记录 —— 一个映射。

## 一次操作里数据怎么变

### 一次 一次追加记录

写 .log → bytesSinceLastIndexEntry += sizeInBytes → 超阈值才写索引并清零。

### 一次 一次按偏移查

lookup 二分找最后一个不大于目标偏移的条目 → 拿到物理位置 → 顺序扫。

### 一次 一次按时间查

TimeIndex.lookup 返回 TimestampOffset —— 第一条时间戳不小于目标的位置。

### 一次 一次崩溃恢复

recover 逐条解析长度头直到失败 → 把有效位置作为段的真实结束并截断。

### 一次 一次 recover 的扫描

从段起始逐条解析 record batch 长度头 —— 到失败或文件尾就停。

### 一次 一次索引写入的物理位置

数据先落 .log 拿到位置，索引条目才带这个位置 —— 顺序不能反。

### 一次 一次 resize

超过 maxIndexSize 就 resize 重新预分配 —— 写在追加路径上。

### 一次 一次乱序时间戳

maybeAppend 拒绝 —— 不进时间索引。

### 一次 一次按批读取

一个 record batch 可能含多条消息 —— 整批返回给上层。

### 一次 一次超出索引阈值

bytesSinceLastIndexEntry 超 indexIntervalBytes → 写索引并清零。

### 一次 一次 lookup 返回

二分结果 → 最后一个不大于目标偏移的条目。

### 一次 一次 TimestampOffset

TimeIndex.lookup 的返回 —— 时间戳与偏移成对。

### 一次 一次 index.resize

触发重新预分配 —— maxIndexSize 为上限。

### 一次 一次 recover 完成

有效位置成为段真实结束 —— 截断半截。

### 一次 一次 baseOffset 读取

格式化文件名 → 基偏移 —— 不读文件。

### 一次 一次 append 的两个步骤

写数据 → 视阈值写索引 —— 两步。

### 一次 一次顺序扫描的边界

到命中或到段尾 —— 两种结束。

### 一次 一次 recover 起点

段起始 —— 从头解析。

### 一次 一次时间查找的返回

第一条不小于目标的条目 —— 一个约定。

### 一次 一次 lastEntry 的使用

最新时间快路径 —— 一次命中。


### 一次 一次阈值判断

每追加一条累加字节 —— 超过才写。

### 一次 一次二分定位

最后一个不大于目标偏移的条目 —— 起点。

### 一次 一次范围校验

目标超出段区间 —— 找不到。

### 一次 一次截断

回到最后一条完整记录的位置 —— 恢复结束。

## 边界与常见误解

- 不是只删 .log 也行：三份文件必须一起删，否则段进入不一致状态。
- 不是索引每条记录都建：稀疏索引，靠 indexIntervalBytes 控制间隔。
- 不是时间索引永远能追加：maybeAppend 只在时间戳单调时才写。
- 不是 recover 可以省：不截断半截记录，后续读取会解析出错。
- 不是绝对偏移也能塞进 8 字节：那要 12 字节，索引胖 50%。

- 不是索引每条记录都有：靠 indexIntervalBytes 决定间隔。
- 不是时间索引能覆盖乱序数据：只收单调递增的时间戳。
- 不是索引不占空间：预分配到最大尺寸。
- 不是 recover 可以跳过：不截断半截记录，后续解析会出错。
- 不是绝对偏移能塞进 8 字节：那要 12 字节。

- 不是索引精确到每条记录：精确到 indexIntervalBytes 粒度。
- 不是三份文件可以各自处理：一起删一起移。
- 不是时间索引覆盖所有数据：只收单调递增。
- 不是索引文件小就不占空间：预分配后占满。
- 不是批与条同单位：批是共同单位。

- 不是绝对偏移也能用相对偏移的算法。
- 不是索引常驻内存：是内存映射，按页调入。

- 不是查找一次就到位：粗定位后还要扫。
- 不是写索引与写数据可交换：交换会读到无效位置。
