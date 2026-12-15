---
project: elasticsearch
feature: translog-checkpoint
title: Translog 的检查点：记录已持久化位置，恢复时不必重扫全文件
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/translog/Checkpoint.java
    symbols: [Checkpoint, offset, numOps, generation, minSeqNo, maxSeqNo, globalCheckpoint, minTranslogGeneration, trimmedAboveSeqNo, maxEffectiveSeqNo, V4_FILE_SIZE, CURRENT_VERSION, read, write]
  - path: server/src/main/java/org/elasticsearch/index/translog/Translog.java
    symbols: [Translog, readCheckpoint, readGlobalCheckpoint, recoverFromFiles, copyCheckpointTo, getCommitCheckpointFileName, CHECKPOINT_FILE_NAME, minGenerationForSeqNo]
  - path: server/src/main/java/org/elasticsearch/index/translog/TranslogWriter.java
    symbols: [TranslogWriter, checkpointChannel, syncUpTo, getCheckpoint, emptyTranslogCheckpoint, lastSyncedCheckpoint]
  - path: server/src/main/java/org/elasticsearch/index/translog/TranslogDeletionPolicy.java
    symbols: [TranslogDeletionPolicy, localCheckpointOfSafeCommit, setLocalCheckpointOfSafeCommit, getLocalCheckpointOfSafeCommit]
---

# Translog 的检查点：记录已持久化位置，恢复时不必重扫全文件

## 先讲个场景

一个分片运行了几天，translog 代代轮转，当前代的文件可能已经累积到几百 MB。节点突然宕机，重启后要恢复内存索引状态：理论上可以把 translog 从头到尾读一遍，把每一条操作重放一次。但这样做有两个问题——第一，很多操作早已固化进 Lucene 提交点，重放它们是白费功夫；第二，文件尾部可能写着几条"写了一半"的记录，直接全部重放会读到损坏数据。

ES 的做法是在 translog 目录里维护一个几百字节的 `translog.ckp` 检查点文件。它记录"这个 translog 已经安全写到哪个字节偏移、覆盖哪些序号、global checkpoint 到哪、最早需要保留哪一代"。恢复时先读这个检查点，从记录的偏移开始读，就能跳过已持久化的部分，也能识别文件尾部的截断——因为检查点说的偏移之后的数据，本来就不保证完整。理解检查点，就理解了 ES 为什么能在几秒内定位到恢复起点，而不是扫描整个日志。

这里的难点是"检查点本身也可能损坏或落后"。检查点用什么格式写、怎么保证原子、损坏了怎么重建、写入顺序怎么与数据文件对齐——这些细节决定了恢复到底安不安全。这一页把这些细节逐一拆开。

## 一句话职责

Translog 检查点是一个固定尺寸、带校验和的小文件，记录当前 translog 已持久化的字节偏移、序号范围、global checkpoint 与最小保留代，让恢复能直接定位起点、避免重扫整个文件，并识别截断或损坏。

## 机制是什么

### 一个小文件代替全文件扫描

`Checkpoint` 是 translog 目录下的 `translog.ckp`（`CHECKPOINT_FILE_NAME`）。它不记每条操作，只记 8 个汇总字段：当前字节偏移 `offset`、操作数 `numOps`、当前代 `generation`、序号范围 `minSeqNo`/`maxSeqNo`、`globalCheckpoint`、最小保留代 `minTranslogGeneration`、裁剪上界 `trimmedAboveSeqNo`。恢复时读它就能知道：这个 translog 写到哪、覆盖哪个序号区间、哪些操作已全副本持久化。有了这些，恢复不需要先解析每条操作才能定位——偏移直接给出起点，序号范围直接给出该读哪几代。

### 固定尺寸 + 校验和 + 原子写

检查点被刻意做成可以一次写完整的小文件。`V4_FILE_SIZE` 由 `CodecUtil.headerLength` 加各字段宽度在编译期算出，源码断言它小于 512 字节（`assert indexOutput.getFilePointer() < 512`，注释写明"checkpoint files have to be smaller than 512 bytes for atomic writes"）。写的过程是：`CodecUtil.writeHeader` 写魔数与版本，`checkpoint.write` 按固定顺序写 8 个字段，`CodecUtil.writeFooter` 写校验和。读的时候反过来：`CodecUtil.checksumEntireFile(indexInput)` 先校验整个文件，`checkHeader` 验魔数与版本，损坏就抛 `TranslogCorruptedException`。固定尺寸保证'一次写在一个扇区内'，校验和保证'读到的一定是完整的'，二者合起来让这个小文件成为可信的持久化凭证。

### 双版本兼容

检查点有版本：老版 `VERSION_LUCENE_8 = 3`（int 按大端写），当前 `CURRENT_VERSION = 4`。`read` 先读版本再分派：V4 走 `readCheckpointV4`，V3 走 `readCheckpointV3`（经 `EndiannessReverserUtil.wrapDataInput` 翻转字节序后复用 V4 解析）。所有版本都共用 `V4_FILE_SIZE` 尺寸断言。这意味着升级时老检查点仍能被读取——恢复不因版本升级而失败。

### 每代还有一个提交检查点

除了当前代的 `translog.ckp`，每一代还有一个"提交检查点"文件 `translog-{gen}.ckp`（`getCommitCheckpointFileName`）。当某一代被关闭、成为历史代时，它的最终检查点被固化下来，供恢复时读取老代内容。`recoverFromFiles` 从当前代往老代遍历：当前代直接用传进来的检查点，老代用 `Checkpoint.read(location.resolve(getCommitCheckpointFileName(i)))`。这套"当前 + 每代"的双层检查点，让恢复能拼出完整的多代视图。

### 检查点随同步而推进

检查点不是静态的，它随每次 fsync 前进。`TranslogWriter.syncUpTo` 在把缓冲写进通道、执行 `channel.force(false)` 之后，调用 `Checkpoint.write(checkpointChannel, checkpointPath, checkpointToSync, fsync)` 把新检查点落盘——`checkpointToSync = getCheckpoint()` 正好是那批操作写完后的状态。`lastSyncedCheckpoint` 记录上次成功同步的检查点，`syncNeeded()` 比较当前偏移 / global checkpoint / 最小代是否领先于它。于是"数据落盘"与"检查点前进"总是一起发生，检查点永远不会指向尚未落盘的偏移。

### maxEffectiveSeqNo 与裁剪

`trimmedAboveSeqNo` 是一个特殊字段：所有序号大于它的操作都应被忽略、不从对应 translog 读取，`UNASSIGNED_SEQ_NO` 表示未裁剪。`maxEffectiveSeqNo()` 把它收敛成有效上界——未裁剪时返回 `maxSeqNo`，否则返回 `min(trimmedAboveSeqNo, maxSeqNo)`。当一次 peer recovery 或 resync 让某些老操作失效时，不必重写文件，只需推进裁剪上界并写新检查点；恢复与删除策略统一用 `maxEffectiveSeqNo()` 判断有效范围。

<figure class="wiki-viz" data-viz="es-ckp-file-layout" data-kind="struct-layout" data-title="检查点文件里偏移与 generation 字段"></figure>

## 数据结构长什么样

### 八个字段的分工

按写入顺序看：`offset`（long）是当前 translog 的字节偏移，恢复时从这里开始读；`numOps`（int）是本文件操作数；`generation`（long）是当前代号；`minSeqNo` / `maxSeqNo`（long）是操作序号的最小与最大边界；`globalCheckpoint`（long）是最近已知的全局检查点；`minTranslogGeneration`（long）是当前仍引用到的最小代，删除策略据此划下界；`trimmedAboveSeqNo`（long）是裁剪上界。构造器有一条断言 `minTranslogGeneration <= generation`，防止检查点自相矛盾。

### 空检查点的起点

`emptyTranslogCheckpoint(offset, generation, globalCheckpoint, minTranslogGeneration)` 创建一个新 translog 的初始检查点：`minSeqNo = maxSeqNo = NO_OPS_PERFORMED (-1)`，`trimmedAboveSeqNo = UNASSIGNED_SEQ_NO (-2)`，`numOps = 0`。`TranslogWriter.create` 在写文件时先写 header，再用 header 尺寸作为 offset 建空检查点，然后 `Checkpoint.write(checkpointChannel, checkpointFile, checkpoint, fsync)` 落盘。也就是说，一个刚创建的空 translog 也有一个合法检查点，指向 header 之后的位置——恢复时从这里读，正好什么都没有。

### 与删除策略共享的字段

`minTranslogGeneration` 被检查点与 `TranslogDeletionPolicy` 共用：检查点记录"当前仍需要的最小代"，删除策略的 `localCheckpointOfSafeCommit` 与 `setLocalCheckpointOfSafeCommit` 与之配合，决定哪些老代可回收。检查点先同步推进、后删文件（`recoverFromFiles` 专门留了兼容"检查点已写、文件还在"的中间态），两者顺序可以保证崩溃时不会引用已删文件。

### 检查点的两种文件角色

`translog.ckp`（`CHECKPOINT_FILE_NAME`）是"当前检查点"，随每次同步被覆盖更新；`translog-{gen}.ckp` 是"提交检查点"，某代定稿后固定下来。`copyCheckpointTo` 负责从当前检查点复制到目标提交检查点：先复制到同文件系统的临时文件、`IOUtils.fsync(tempFile, false)` 刷数据、`Files.move(tempFile, targetPath, ATOMIC_MOVE)` 原子替换、最后 `IOUtils.fsync(parent, true)` 刷目录。整个过程保证磁盘满也不会留下半个检查点。

### 校验和与版本头

读写都围绕 `CodecUtil`：`CHECKPOINT_CODEC = "ckp"` 是魔数，`writeHeader` / `checkHeader` 处理版本，`writeFooter` 写 CRC。`read` 里先 `checksumEntireFile` 再解析——这一步很关键，因为若先解析后校验，可能把损坏字段当成有效值。`readCheckpointV3` 与 `readCheckpointV4` 共用一套字段读取逻辑，只是 V3 需要字节序翻转。

### 字段之间的不变量

构造器对这 8 个字段施加了三条断言：`minSeqNo <= maxSeqNo` 保证序号区间不倒置，`trimmedAboveSeqNo <= maxSeqNo` 保证裁剪上界不越过已写范围，`minTranslogGeneration <= generation` 保证最小保留代不超前于当前代。这些断言不是装饰——它们是检查点自洽性的运行时证明：一个违反任一条件的检查点不可能由正常写入路径产生，若读到就是损坏或代码缺陷。加上固定尺寸与校验和，检查点从"格式合法"到"语义合法"有两层保护。

### 偏移与序号两套坐标

检查点里 `offset` 是字节坐标，`minSeqNo` / `maxSeqNo` / `globalCheckpoint` 是序号坐标，两套坐标必须靠 translog 记录两侧的对应关系才能互推。`minGenerationForSeqNo(seqNo, writer, readers)` 就是这座桥：它遍历各代的检查点，找第一个 `seqNo <= reader.getCheckpoint().maxEffectiveSeqNo()` 的代，把序号翻译成代号。删除策略用安全提交序号找可删的代，恢复用检查点偏移找读取起点——两套坐标各司其职，混用会把"位置"当成"文件号"。

### 空检查点的可恢复性

`emptyTranslogCheckpoint` 把 min/maxSeq 设为 `NO_OPS_PERFORMED (-1)`，trimmed 上界设为 `UNASSIGNED_SEQ_NO (-2)`，这两个哨兵值让"空"与"有操作但序号特殊"可区分。恢复读到这样的检查点，知道没有任何操作需要重放，但文件本身仍然合法——不会出现"空文件无法打开"的特殊分支。用哨兵值而非 0 表示空，是因为 0 本身是合法的序号。

<figure class="wiki-viz" data-viz="es-ckp-recovery-range" data-kind="state-diff" data-title="检查点推进前后的恢复范围"></figure>

## 怎么实现的

### 第一步：写入时同步更新检查点

每次 `syncUpTo` 成功后，`getCheckpoint()` 生成当前检查点——它的 `offset` 是刚写完的通道位置，`numOps` 是累计操作数，`minSeqNo`/`maxSeqNo` 是本文件序号范围，`globalCheckpoint` 与 `minTranslogGeneration` 来自 supplier。这个值经 `Checkpoint.write` 写进检查点通道，并成为新的 `lastSyncedCheckpoint`。顺序是硬性的：先 `writeAndReleaseOps` 把数据写进通道、`channel.force(false)` 刷盘，再写检查点。这样检查点指向的偏移之前的数据一定已经落盘。

### 第二步：轮转时固化提交检查点

当 translog 轮转到新代，老代的最终状态需要被固定。`copyCheckpointTo` 把当前 `translog.ckp` 原子复制成 `translog-{gen}.ckp`。临时文件、fsync、原子 move、目录 fsync 四步缺一不可：临时文件避免覆盖中途失败，数据 fsync 保证内容落盘，原子 move 保证目标文件要么完整要么不存在，目录 fsync 保证重命名本身持久化。

### 第三步：恢复时先读检查点

`Translog` 构造时先 `readCheckpoint(location)` 读出 `translog.ckp`，再 `recoverFromFiles(checkpoint)`。`readGlobalCheckpoint(location, expectedTranslogUUID)` 还提供只读 global checkpoint 的入口：它读检查点后，打开 `translog-{generation}.tlog` 的 header 校验 UUID——确保检查点与目标 translog 配套，防止读到别的索引的日志。

### 第四步：按检查点定位恢复范围

`recoverFromFiles` 用 `checkpoint.minTranslogGeneration` 作为最早需要恢复的代，从 `checkpoint.generation` 往下遍历到它。当前代用传入的检查点，老代读各自的 `translog-{gen}.ckp`。每代打开 reader 时，检查点里的 `offset` 决定读到哪，`trimmedAboveSeqNo` 决定哪些序号被跳过（`TranslogSnapshot` 里 `operation.seqNo() <= checkpoint.trimmedAboveSeqNo` 就 `skippedOperations++`）。遍历完 `Collections.reverse` 让 readers 按代号升序排列，供后续恢复按序重放。

### 第五步：检查点损坏时的处理

如果检查点文件损坏，`Checkpoint.read` 在 `checksumEntireFile` 或 `checkHeader` 阶段抛 `TranslogCorruptedException`，`readCheckpoint(location, expectedUuid)` 捕获后包装成带路径的异常。这个异常让分片加载失败，而不是"猜一个起点继续跑"——因为起点错了会导致数据丢失或重复，宁可显式失败让运维介入。文件缺失（`NoSuchFileException`）也转成 `TranslogCorruptedException`，信息写明"translog file doesn't exist with generation ... translog ids must be consecutive"。

### 第六步：一致性校验与中间态兼容

`recoverFromFiles` 还做两项校验：若 `translog-{gen}.ckp` 已存在，读出来与从 `translog.ckp` 得到的检查点逐字段比对（`checkpoint.equals(checkpointFromDisk)`），不一致就抛损坏异常；若不存在，则 `copyCheckpointTo` 补写一份。文件清理顺序是"先更新检查点的 `minTranslogGeneration` 再删文件"，若崩溃在两个动作之间，`recoverFromFiles` 会 `deleteFilesIgnoringExceptions` 删掉多出来的那个老代文件——这正是为"检查点领先于删除"的中间态留的兼容路径。

<figure class="wiki-viz" data-viz="es-ckp-corrupt-rebuild" data-kind="flow-chart" data-title="检查点损坏时的重建路径"></figure>

## 一次操作里数据怎么变

跟踪检查点如何随一次同步与一次恢复变化。

| 步 | 输入 | 检查点字段 | 关键不变量 |
|---|---|---|---|
| 0 | 新建 translog | offset=headerSize, min/maxSeq=-1 | 空检查点合法 |
| 1 | 追加操作 seq=42 | offset 增长, maxSeq=42 | 检查点尚未更新 |
| 2 | syncUpTo | offset 对齐偏移, globalCheckpoint 更新 | 先刷数据后写检查点 |
| 3 | 轮转 | 复制成 translog-{gen}.ckp | 原子 move + 目录 fsync |
| 4 | 恢复 | 读 ckp, 从 offset 定位起点 | 校验和 + UUID 校验 |
| 5 | 删除老代 | minTranslogGeneration 先推进 | 兼容"已写未删"中间态 |

### 为什么检查点能省掉全文件扫描

没有检查点时，恢复必须逐条解析 translog 记录才能知道哪些已被提交点覆盖、哪些序号已处理——这是 O(文件全部字节) 的解析。有了检查点，`offset` 直接给出"安全写到哪"，`maxEffectiveSeqNo()` 给出"有效序号上界"，`minTranslogGeneration` 给出"最早要读哪代"。恢复方可以直接 seek 到起点，跳过已固化部分，代价降到 O(未固化部分)。文件越大，节省越显著。

### 检查点推进的单调性

`lastSyncedCheckpoint` 只前进不后退——`syncUpTo` 的双重检查保证只有 `lastSyncedCheckpoint.offset < offset` 或 global checkpoint / 最小代落后时才写新检查点。构造 `Checkpoint` 时的断言（`minSeqNo <= maxSeqNo`、`minTranslogGeneration <= generation`）防止写出自相矛盾的值。单调性让检查点可以作为"已持久化前沿"的可信标记：一旦记录，就不会倒退到更早的位置。

### 检查点与删除策略的分工

检查点记"写到哪"，删除策略记"安全提交到哪、哪些代还被引用"。恢复时前者决定读取范围，后者决定哪些文件还留着。两者通过 `minTranslogGeneration` 联结：检查点记录它，删除策略更新它，恢复时用它划定遍历下界。这个字段是两套机制的接口点——只要它单调递增且先于删除写入，崩溃中间态就能被兼容。

### 版本升级时的兼容路径

`read` 同时接受 V3 与 V4，旧检查点升级后仍可读。V3 用大端写 int（注释 `VERSION_LUCENE_8 = 3 // int values written in BE format`），V4 改变了字节序；`readCheckpointV3` 用 `EndiannessReverserUtil` 翻转后再复用 V4 解析逻辑。这是一种"读取兼容、写入只用最新版"的升级策略——老数据能读，新数据按新格式写，不必一次性迁移所有文件。

## 关键取舍

### 汇总检查点 vs 逐条索引

检查点只存 8 个汇总字段，不为每条操作建索引。好处是文件极小（<512 字节）、可原子写、每次同步只写一次；代价是恢复时仍要从 offset 开始顺序读未固化部分，不能随机定位到某条操作。translog 的恢复本来就是顺序重放，这个代价可以接受。

### 显式失败 vs 猜测恢复

检查点损坏时选择抛 `TranslogCorruptedException` 让分片加载失败，而不是猜一个起点继续。好处是绝不带着错误的恢复起点跑，避免静默数据丢失；代价是运维必须介入。durability 路径上"宁可显式失败、不可静默出错"是一贯原则。

### 先写检查点后删文件 vs 先删后写

顺序是先推进检查点里的 `minTranslogGeneration`，再删文件。好处是崩溃时若检查点领先于删除，多出来的文件会被 `recoverFromFiles` 清理；反过来先删后写则可能留下检查点引用已删文件的不可恢复状态。用"多留一个文件"换"绝不错删"，代价可控。

### 每代单独检查点 vs 只有一个当前检查点

每代固化一个 `translog-{gen}.ckp`，而不是只维护当前检查点。好处是老代的状态不随当前代变化被覆盖，恢复老代时能读到它定稿时的准确边界；代价是多一些文件与轮转时的复制成本。轮转本就是低频操作，这个代价很小。

## 边界与常见误解

**误解一：以为检查点记录每条操作的位置。** 它只有 8 个汇总字段（偏移、操作数、代号、序号范围、global checkpoint、最小代、裁剪上界），不为单条操作建索引。

**误解二：以为 `offset` 是文件末尾。** 它是最近一次 fsync 对齐的偏移，尾部可能有尚未同步的字节，恢复时正是靠它区分"已落盘"与"可能截断"的部分。

**误解三：以为检查点损坏会尝试重建后继续恢复。** `Checkpoint.read` 校验和或版本头失败就抛 `TranslogCorruptedException`，分片加载失败，不做猜测性重建。

**误解四：以为只有 `translog.ckp` 一个检查点文件。** 当前代用 `translog.ckp`，每代还有一个固化的 `translog-{gen}.ckp`，由 `copyCheckpointTo` 通过原子 move 生成。

**误解五：以为检查点写入和数据写入可以颠倒。** 顺序是硬性的：先 `writeAndReleaseOps` + `channel.force(false)`，再 `Checkpoint.write`。反过来会让检查点指向尚未落盘的偏移。

**误解六：以为 `trimmedAboveSeqNo` 意味着数据被物理删除。** 它只是逻辑裁剪上界，操作仍在文件里；`maxEffectiveSeqNo()` 让恢复跳过高于它的序号，不必重写文件。

**误解七：以为检查点版本只有一种。** 有 `VERSION_LUCENE_8 = 3` 与 `CURRENT_VERSION = 4` 两版，V3 经字节序翻转后复用 V4 解析，保证升级兼容。

**误解八：以为删除文件后可以立刻 forget。** `minTranslogGeneration` 在检查点里先推进，文件后删；恢复时若发现多出的老代文件，`deleteFilesIgnoringExceptions` 会清理——这是为崩溃中间态留的兼容路径。

**误解九：以为检查点的 `globalCheckpoint` 与副本无关。** 它由复制层的 `ReplicationTracker` 算出后写进检查点，是所有 in-sync 副本持久化的最小边界，恢复时用它更新副本的 global checkpoint。

**误解十：以为检查点文件可以任意大。** 源码断言它小于 512 字节，因为大于一个扇区就无法保证原子写；`V4_FILE_SIZE` 在编译期算出并用于写缓冲尺寸。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/translog/Checkpoint.java` | `offset` / `globalCheckpoint` / `maxEffectiveSeqNo` / `read` / `write` | 八字段布局、版本兼容与校验和 |
| `server/src/main/java/org/elasticsearch/index/translog/Translog.java` | `readCheckpoint` / `recoverFromFiles` / `copyCheckpointTo` | 恢复定位与提交检查点固化 |
| `server/src/main/java/org/elasticsearch/index/translog/TranslogWriter.java` | `syncUpTo` / `lastSyncedCheckpoint` / `emptyTranslogCheckpoint` | 同步时推进检查点 |
| `server/src/main/java/org/elasticsearch/index/translog/TranslogDeletionPolicy.java` | `localCheckpointOfSafeCommit` / `minTranslogGeneration` | 删除与检查点的接口字段 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`Checkpoint`、`Translog.recoverFromFiles` 与 `TranslogWriter.syncUpTo` 的源码出处。
- [Elasticsearch translog 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-translog.html)：检查点与恢复语义的官方说明。
- [Lucene CodecUtil 文档](https://lucene.apache.org/core/guide/index.html)：检查点文件使用的 header / footer 校验和格式。

## 与主核 / AI 的关系

主核的 WAL 也有检查点，ES 的做法把"小文件 + 校验和 + 原子写 + 版本兼容"做得很完整。五条可迁移经验：

1. **用汇总检查点替代全量索引。** 8 个字段就能定位恢复起点，文件小到可原子写，代价只是顺序读未固化部分。
2. **校验在解析之前。** `checksumEntireFile` 先验证完整性，避免把损坏字段当有效值。
3. **写入顺序即安全契约。** 先刷数据再写检查点，先推进删除边界再删文件——顺序错了就没有恢复可言。
4. **原子替换 + 目录 fsync。** 临时文件、数据 fsync、原子 move、目录 fsync 四步保证检查点文件要么完整要么不存在。
5. **显式失败优于猜测恢复。** 检查点损坏让分片加载失败，比猜一个起点静默跑下去更安全。
