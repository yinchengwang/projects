---
project: elasticsearch
feature: translog-checkpoint-eight-fields-trim
title: "检查点文件的八个字段：三条断言、一个「裁剪上界」与「先校验后解析」的读路径"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/translog/Checkpoint.java
    symbols: [Checkpoint, VERSION_LUCENE_8, CURRENT_VERSION, CHECKPOINT_CODEC, V4_FILE_SIZE, maxEffectiveSeqNo, emptyTranslogCheckpoint, readCheckpointV3, readCheckpointV4, read, write]
---

# 检查点文件的八个字段：三条断言、一个「裁剪上界」与「先校验后解析」的读路径

## 先讲个场景

translog 的检查点文件（`translog.ckp`）很小——整份文件只有几十个字节。它要回答的问题是「这份日志写到了哪、哪些序号还留着」。答案不是一个数，而是八个字段：偏移、操作数、代号、最小序号、最大序号、全局检查点、最小日志代号、以及一个不常被提起的**裁剪上界**。

小文件的直接好处是可以**整文件原子写**：一次 `write` 要么全成、要么全不成，不会留下半份检查点。这让它成为「崩溃后还能不能正确恢复」的关键锚点。


还有一条与「回收」有关的时序：检查点先前进、文件后删除。`minTranslogGeneration` 在检查点里记录「此刻还需要的最小代」，而真正删文件是另一步。若顺序反过来——先删文件再写检查点——崩溃可能让检查点引用一个已经不存在的代号，恢复时只能报损坏。这条顺序在字段层面看不出来，只能从「谁先谁后」的调用约定得知。
## 一句话职责

这两种「读到了」的差别也体现在谁在用它：恢复路径读的是检查点里的 `offset` 与 `numOps` 来决定从哪继续，而在线读路径关心的是 `maxEffectiveSeqNo` 这条上界。同一个文件服务两种读者，是它必须自带这么多字段的直接原因。

`Checkpoint` 是一个不可变记录：八个 `final` 字段，构造时做三条断言，`write` 把八个数按固定顺序序列化成一段字节并一次性写入通道（`force(true)` 连元数据一起刷）。`read` 先用 `CodecUtil.checksumEntireFile` 校验整份文件的 CRC，再 `checkHeader` 验 codec 名与版本区间，最后按版本分派到 V3 或 V4 的读取实现。

## 机制是什么

### 八个字段与三条断言

| 字段 | 类型 | 含义 |
|---|---|---|
| `offset` | `long` | 当前 translog 写到的位置 |
| `numOps` | `int` | 文件内操作数 |
| `generation` | `long` | 当前 translog 代号 |
| `minSeqNo` | `long` | 文件内最小序号 |
| `maxSeqNo` | `long` | 文件内最大序号 |
| `globalCheckpoint` | `long` | 最近一次已知的全局检查点 |
| `minTranslogGeneration` | `long` | 此刻仍被引用的最小代号 |
| `trimmedAboveSeqNo` | `long` | 高于它的操作一律忽略；用 `UNASSIGNED_SEQ_NO` 表示不裁剪 |

构造函数的三条 `assert` 各管一对字段的关系：`minSeqNo <= maxSeqNo`（区间非空）、`trimmedAboveSeqNo <= maxSeqNo`（裁剪上界不越过区间顶）、`minTranslogGeneration <= generation`（最小保留代号不超过当前代号）。

三条都是**方向不等式**，不是相等：区间可以很宽、裁剪上界可以远低于上界、最小保留代号可以是任何更早的代。断言只排除「自相矛盾」这几种形态，不额外约束取值。

注意 `trimmedAboveSeqNo` 的断言允许它取 `UNASSIGNED_SEQ_NO = -2`——因为 −2 小于任何 `maxSeqNo`，天然满足不等式。于是「不裁剪」这个取值不需要额外的分支去豁免断言。

<figure class="wiki-viz" data-viz="es-f44-checkpoint-eight-fields" data-kind="matrix-grid" data-title="八个字段与三条方向不等式"></figure>

### 裁剪上界有自己的派生量

`maxEffectiveSeqNo()` 是唯一从字段派生的值：若 `trimmedAboveSeqNo == UNASSIGNED_SEQ_NO` 就返回 `maxSeqNo`，否则返回 `Math.min(trimmedAboveSeqNo, maxSeqNo)`。

这条派生回答了「读日志时实际能读到哪」：原始 `maxSeqNo` 记的是文件里真实的最高序号，而裁剪之后对外可见的上界要取两者较小。源码注释写明了语义：「所有序号高于 `trimmedAboveSeqNo` 的操作都应被忽略、不从这个 translog 文件里读出」。

于是「文件里写了什么」与「允许读到什么」被分成两个字段。这条分离让裁剪成为一种**只改检查点**的操作——不必重写日志文件本身，只需把检查点里的裁剪上界往前推，读取侧就会自然跳过尾部。

<figure class="wiki-viz" data-viz="es-f44-checkpoint-trim-effective" data-kind="state-diff" data-title="三种裁剪状态：未裁剪、部分裁剪、裁剪到区间内"></figure>

## 数据结构长什么样

### 一个定长公式与两个版本常量

### 定长带来的一个可断言性质

这两个版本常量还隐含一条约束：`CURRENT_VERSION` 是写入时唯一使用的版本，`VERSION_LUCENE_8` 只用于读取。也就是说写侧没有「按配置选版本」的开关，读侧才有区间。这种单向演进让格式变化成为「写一次、永久兼容旧读」的关系。

因为 `V4_FILE_SIZE` 是从各字段宽度求和得到的常量，`read` 才能断言 `indexInput.length() == V4_FILE_SIZE`。这条断言把「文件偏移错位」与「文件被追加了多余字节」一起挡住——若有人在检查点文件尾部追加内容，长度断言会失败；若有人截短它，`checksumEntireFile` 会先失败。

两份保护分工明确：CRC 管字节内容，长度断言管字节数量。

`V4_FILE_SIZE` 不是一个硬编码数字，而是一段求和：`CodecUtil.headerLength("ckp")` + `Integer.BYTES`（操作数）+ 六个 `Long.BYTES`（偏移、代号、最小序号、最大序号、全局检查点、最小日志代号）+ 一个 `Long.BYTES`（裁剪上界）+ `CodecUtil.footerLength()`。

`VERSION_LUCENE_8 = 3` 与 `CURRENT_VERSION = 4` 两个常量说明格式至少演进过一次。`read` 用 `CodecUtil.checkHeader(indexInput, "ckp", 3, 4)` 声明可接受的版本区间——**同时能读两版**，但只写新版。

V4 比 V3 多出来的正是那个 `trimmedAboveSeqNo`。这条演进路径值得记：V3 的读取实现是 `readCheckpointV4(EndiannessReverserUtil.wrapDataInput(in))`——**把 V3 的字节流外面包一层端序反转器，再交给 V4 的读实现**。原来 V3 是大端写、V4 改为小端（或反之），于是兼容方式是「反转所有字段的字节序」而不是「逐字段判断版本」。

这种「包一层流处理器」的做法让 V4 的字段顺序成为唯一的解析逻辑，V3 只是输入形态不同。代价是 V3 的文件必须与 V4 字段数相同——**新增字段会破坏这条兼容路径**，所以裁剪上界只能是 V4 的增量起点。

<figure class="wiki-viz" data-viz="es-f44-checkpoint-version-rewrite" data-kind="layer-graph" data-title="V3 读路径：包一层端序反转后复用 V4 的字段顺序"></figure>


`Integer.BYTES` 只出现一次、`Long.BYTES` 出现六次再加一次——这个计数本身就是字段宽度的清单：操作数是唯一的 `int`，其余七项都是 `long`。若哪天要给初始化加一个 `int` 字段，这条求和就会多出一项 `Integer.BYTES`，而 `V4_FILE_SIZE` 的名字也就该改。

最后一层要提的是「谁持有这份检查点」。写侧有一份 `lastSyncedCheckpoint`，读侧每次 `read` 都造一个新的。两侧不是共享引用，而是各自持有快照；写侧那份用于判断「这次同步是否真的推进了」，读侧那份用于决定「从哪儿接着重放」。
## 怎么实现的

字段全部 `final` 这件事也值得单说：检查点是不可变的，任何「前进」都靠造一个新对象并整份重写文件。于是「检查点对象」与「磁盘上的检查点文件」之间只有两种关系——完全一致，或者后者是旧版本。不存在「就地把某个字段调大」这种操作。

这条不可变性让并发读变的便宜：拿到一个 `Checkpoint` 引用之后，它的八个字段在整个生命周期里都不会变，读者不需要复制也不需要加锁。

### 读路径的顺序：先校验整份、再验头、最后解析

`read(Path)` 的四步写得很紧：

第一步 `Files.readAllBytes` 把整份文件吞进内存（几十个字节，代价可忽略）。第二步 `CodecUtil.checksumEntireFile(indexInput)`——注释原句是「我们在解析之前就把整份文件校验一遍，若损坏就在这里直接倒下」。第三步 `checkHeader` 验 codec 名与版本，随后两条断言把版本与文件长度固定下来（`fileVersion == 3 || == 4`、`indexInput.length() == V4_FILE_SIZE`）。第四步按版本分派。

这个顺序的理由在别处被写得更清楚：若先解析后校验，一个损坏的长度字段可能被读成一个合法的大数，程序会按它去分配或读取。先校验 CRC 让「进入解析的字节一定是写下去的原样字节」，把损坏的破坏力限制在「抛异常」而不是「误判为合法值」。

所有可捕获的异常（`CorruptIndexException`、`NoSuchFileException`、`IndexFormatTooOldException`、`IndexFormatTooNewException`）都被统一包成 `TranslogCorruptedException`。**文件不存在也算损坏**——这条把「检查点没写出来」与「检查点写坏了」归入同一个失败类别。

<figure class="wiki-viz" data-viz="es-f44-checkpoint-read-order" data-kind="flow-chart" data-title="读路径的四步：整份校验、验头与长度断言、按版本分派、统一包装异常"></figure>

### 写路径：一段字节、一次写入、连元数据一起刷

`write` 先 `createCheckpointBytes` 把八个数序列化成一段字节（`write` 私有方法里 `writeLong`/`writeInt` 交替，顺序与字段声明一致），再用 `ChannelFactory` 打开通道、`Channels.writeToChannel(bytes, channel)` 一次性写入，最后 `channel.force(true)`。

`force(true)` 的参数是「连元数据一起刷」。注释给的理由是「我们在创建文件时用这个方法」。这条与「整份文件小于一个磁盘块、写入原子」的注释配套：一次写入 + 一次带元数据的 fsync，让检查点要么完整存在、要么根本不存在。



最后把「重建检查点」这一步的形状说清楚：它不是增量更新，而是用当时的 `totalOffset`、`operationCounter`、`minSeqNo`、`maxSeqNo` 与两个水位量重新构造一份完整对象，再整份写入。于是每次同步都写出了完整的八元组，而不是「只写变了的那几个」。代价是冗余，收益是无论读到哪一次写下的文件都是自洽的。
还有一个「序号区间为空」的读法：当 `minSeqNo` 与 `maxSeqNo` 都是 `-1` 时，两者相等，区间长度为 1 还是 0 取决于区间是否闭。代码没有额外字段表达「空」，而是靠「两个值都是 `NO_OPS_PERFORMED`」这条约定；读取侧必须认出这个组合才能正确解释「一条都没有」。

把上面几步收成一张对照：写入时并行推进的是 `offset` 与 `numOps`，串行推进的是 `maxSeqNo`，而 `minSeqNo` 只在最早那条被裁掉时才动。四个量的推进条件不同，正是它们被分成四个字段而非「一条区间」的原因。

还要说清楚一次「只看不裁」的读法：某个只读快照打开这份 translog 时，它拿到的是检查点里的 `offset`，于是从文件头读到最后一条记录之后的位置。裁剪上界对它**不起作用**——裁剪影响的是「哪些操作应被忽略」，而快照要读的是「文件里全部字节」。这两个视角的差别说明 `trimmedAboveSeqNo` 是一条**语义过滤**，不是物理边界。

与之相对，`offset` 才是物理边界：超过它的字节还没写进去。读者若把两者当成同一类「上界」，会在裁剪过的文件上读到本该忽略的尾部操作。
## 一次操作里数据怎么变

第三个场景是崩溃后的两种中间态。其一：日志已写到偏移 X、但检查点还停在更早的偏移——此时重启会从检查点位置往后重放，日志尾部的字节被当作「尚未确认」重读一遍，这是正常路径。其二：检查点已指向 X、但日志文件被外部截断到更短——`read` 校验 CRC 时会先发现检查点头部完好，随后使用它的调用方在比较 `offset` 与文件长度时发现不一致。**这两条不一致由不同层负责**，检查点文件本身不自洽地证明自己与日志文件匹配。

设一个新 roll 出来的 translog 第 3 代。`emptyTranslogCheckpoint(offset, 3, globalCheckpoint, 3)` 被调用：`minSeqNo` 与 `maxSeqNo` 都取 `NO_OPS_PERFORMED = -1`，`numOps = 0`，`trimmedAboveSeqNo` 取 `UNASSIGNED_SEQ_NO = -2`。`offset` 是文件头之后的位置——也就是说空 translog 也有一个合法的检查点，指向「什么都还没写」的地方。

三条断言此刻都成立：`-1 <= -1`、`-2 <= -1`、`3 <= 3`。

写入 5 条操作后，检查点被重建：`numOps = 5`，`offset` 前进到第 5 条末尾，`minSeqNo = 0`、`maxSeqNo = 4`。`trimmedAboveSeqNo` 仍是 `-2`，于是 `maxEffectiveSeqNo()` 直接返回 `maxSeqNo = 4`——对外可见的上界与文件内上界一致。

现在做一次裁剪：把 `trimmedAboveSeqNo` 设为 2。断言 `2 <= 4` 成立，检查点合法。此时 `maxEffectiveSeqNo()` 返回 `Math.min(2, 4) = 2`——序号 3 与 4 的操作仍在文件里，但读取侧不再把它们交出去。

再推进一步：把 `trimmedAboveSeqNo` 设为 4（等于 `maxSeqNo`）。断言仍成立，`maxEffectiveSeqNo()` 返回 4——上界未变，但语义已变成「4 及以下可见、5 以上不可见」，而文件里本就没有 5。

最后看一个非法组合：把 `trimmedAboveSeqNo` 设为 6。`6 <= 4` 不成立，断言在开启时失败。这条守住了「裁剪上界不能越过实际最大序号」——否则 `maxEffectiveSeqNo()` 会返回 6，让读取侧以为存在序号 5 和 6 的操作。

在这个例子里还能看到一个「断言与派生量各自负责一段」的分工：断言保证 `trimmedAboveSeqNo` 不超过 `maxSeqNo`，派生量在那个前提之下算出一个不超过两者的可见上界。换句话说，断言排除「上界倒挂」，派生处理「上界合法但仍需取小」。

## 关键取舍

再看一个与 `numOps` 有关的边界：裁剪不改变 `numOps`。裁剪只影响「能读到哪些」，不改变「文件里有多少条」。于是 `numOps` 与 `maxEffectiveSeqNo` 可能描述两个不同的事实——前者是物理计数、后者是逻辑上界。把二者当成同一件事的两种表达，会在裁剪之后算错「还剩多少条」。

- **八字段定长 + 整份 CRC。** 解析简单、损坏可全查；代价是每加一个字段就要走一次版本演进。
- **裁剪只改检查点，不改日志。** 尾部数据仍占空间但不再可见；代价是「文件大小」与「有效数据量」会分离。
- **V3 兼容靠包一层端序反转。** 复用同一套字段顺序；代价是字段数一变兼容路径就断，V3 文件必须与 V4 同构。
- **文件不存在归为损坏。** 失败类别统一；代价是「还没写」与「写坏了」在错误类型上不可区分。
- **`force(true)` 刷元数据。** 与「一次原子写」配套；代价是每次写检查点都要付元数据同步的开销。

## 边界与常见误解
- **检查点对象与文件是两份东西。** 内存里的 `Checkpoint` 前进之后，磁盘上的文件要等下一次 `write` 才更新；两者短暂的差异是正常状态。
- **`minSeqNo == maxSeqNo == NO_OPS_PERFORMED` 表示空，而不是「只有一条序号为 -1 的操作」。** 序号从 0 开始，−1 永远不是真实操作的序号。
- **版本区间是闭区间。** `checkHeader` 的第三、四参数是 `3` 与 `4`，两个版本都能读；写成 `(4,4)` 会让老文件打不开。
- **`trimmedAboveSeqNo` 与 `minSeqNo` 之间没有断言。** 裁剪上界可以低于最小序号（把整段都裁掉），这条组合是合法的。

- **`trimmedAboveSeqNo` 用负哨兵表示「不裁剪」。** 它不是 0、也不是 `Long.MAX_VALUE`；`UNASSIGNED_SEQ_NO = -2` 天然满足 `<= maxSeqNo` 的断言。
- **`maxSeqNo` 不等于「可见上界」。** 裁剪后要取 `maxEffectiveSeqNo()`；直接读 `maxSeqNo` 会以为尾部还该读出来。
- **三条断言只在开启断言时生效。** 生产构建下非法组合能构造出来，且不会有任何提示。
- **V3 与 V4 的差别只有字节序与一个字段。** 把 V3 当成「字段更少的旧格式」会误判兼容实现；实际是「同样的字段、不同的端序」。
- **`read` 不校验 `offset` 是否与文件长度一致。** 它只校验 CRC 与头；两者的一致由使用检查点的调用方负责。

## 源码落点
- **`numOps` 在裁剪后不变。** 它是文件里写了多少条，不是还剩多少条可见。
- **`emptyTranslogCheckpoint` 的 `numOps` 是 0 而两个序号是 `-1`。** 「零条操作」与「没有序号」用的是不同取值，不能用一个常量表达两者。

- [八字段与版本常量](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/translog/Checkpoint.java#L33-L62)：字段声明、`VERSION_LUCENE_8` 与 `CURRENT_VERSION`、`V4_FILE_SIZE` 的求和构成。
- [构造与三条断言](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/translog/Checkpoint.java#L64-L105)：`minSeqNo <= maxSeqNo`、`trimmedAboveSeqNo <= maxSeqNo`、`minTranslogGeneration <= generation`。
- [序列化顺序](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/translog/Checkpoint.java#L107-L118)：`writeLong`/`writeInt` 的交替与字段声明一致。
- [裁剪的派生量](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/translog/Checkpoint.java#L120-L131)：`maxEffectiveSeqNo` 的两支与 `Math.min`。
- [空检查点与两版读取](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/translog/Checkpoint.java#L133-L162)：`emptyTranslogCheckpoint` 的三个哨兵取值、`readCheckpointV3` 的端序反转包装、`readCheckpointV4` 的字段顺序。
- [读写的收口](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/translog/Checkpoint.java#L186-L238)：`read` 的四步与统一异常包装、`write` 的一次性写入与 `force(true)`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/index/translog/Checkpoint.java`，本页所有符号的出处。
- [Lucene 的 `CodecUtil` 校验工具](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/codecs/CodecUtil.html)：本页只用它确认「`checksumEntireFile` 在解析前校验整份文件、`checkHeader` 校验 codec 名与版本区间」这两件事。

## 与主核 / AI 的关系

检查点是「日志写到哪」的唯一权威记录，而它的八个字段把这件事拆成了位置、计数、区间、水位与裁剪五类信息。需要留意的是三处容易误读的地方：`maxSeqNo` 不等于可见上界（要用 `maxEffectiveSeqNo`）、「不裁剪」用的是负哨兵而不是大数、以及文件不存在被归为损坏而不是「空」。把这三条搞错，会在恢复与裁剪的交叉处得出「日志里还有数据但读不到」或「日志本应存在却报损坏」的困惑。
