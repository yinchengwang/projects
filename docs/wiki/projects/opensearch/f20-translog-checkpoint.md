---
project: opensearch
feature: translog-checkpoint
title: Translog 的检查点：把「已安全持久化的位置」压缩进一个原子写入的小文件
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/translog/Checkpoint.java
    symbols: [Checkpoint, offset, numOps, generation, minSeqNo, maxSeqNo, globalCheckpoint, minTranslogGeneration, trimmedAboveSeqNo, maxEffectiveSeqNo, read, write]
  - path: server/src/main/java/org/opensearch/index/translog/Translog.java
    symbols: [recoverFromFiles, getCommitCheckpointFileName, copyCheckpointTo, getMinGenerationForSeqNo, readCheckpoint, CHECKPOINT_FILE_NAME]
  - path: server/src/main/java/org/opensearch/index/translog/TranslogWriter.java
    symbols: [lastSyncedCheckpoint, syncNeeded, getCheckpoint, syncUpTo, writeCheckpoint]
  - path: server/src/main/java/org/opensearch/index/translog/LocalTranslog.java
    symbols: [readCheckpoint, recoverFromFiles, createWriter]
  - path: server/src/main/java/org/opensearch/index/translog/TranslogDeletionPolicy.java
    symbols: [setLocalCheckpointOfSafeCommit, getMinTranslogGenRequiredByLocks]
---

# Translog 的检查点：把「已安全持久化的位置」压缩进一个原子写入的小文件

## 先讲个场景

一台分片节点在写入过程中突然断电。重启后它要回答两个问题：Lucene 提交点之后还有哪些操作需要重放？重放的时候该从每个 translog 文件的哪个字节开始读？如果答案是"从文件头把整个 translog 扫一遍"，恢复时间就会随着未 flush 的数据量线性增长——一个积累了几十万条写的分片，重启可能要花很久才能重新提供服务。OpenSearch 的做法是把答案写进一个独立的小文件：`translog.ckp`。这个文件记录"最近一次 fsync 已经推进到哪个偏移、哪个日志代、哪些序号"，恢复时先读它，再按它给出的边界直接定位到需要重放的区间，不必从头扫每一个字节。

这个检查点文件还有第二个身份：它是"哪些写已经真正落盘"的凭据。写入时每条操作先进内存缓冲，只有 `syncUpTo` 把缓冲刷进文件通道并 `channel.force(false)` 之后，才有资格把新的检查点写出去。因此检查点不是"当前写到了哪里"，而是"已经安全持久化到哪里"——这个区别决定了 `durability=REQUEST` 时客户端收到 ACK 的含义。理解这一页，就理解了为什么一个几百字节的文件能同时撑起"快速恢复"与"写入持久化确认"两件事。

这一页从检查点文件的字段布局讲起，接着看它在推进前后的恢复范围如何变化，最后看文件损坏时重建路径怎么兜底。三张图分别对应"字段长什么样""推进带来什么差别""损坏时走哪条分支"。

<figure class="wiki-viz" data-viz="os-tlog-ckp-field-layout" data-kind="struct-layout" data-title="检查点文件里偏移与 generation 等字段的布局"></figure>

## 一句话职责

用一份可原子写入的小文件记录 translog 已 fsync 的偏移、日志代与序号边界，让恢复从已知位置开始，而不是重扫整个日志。

## 机制是什么

`Checkpoint` 是检查点的内存表示，也是磁盘格式的定义者。它有八个字段：`offset` 是当前 translog 文件中已经安全持久化的字节偏移；`numOps` 是这个代里的操作条数；`generation` 是当前 translog 文件代号；`minSeqNo` 与 `maxSeqNo` 是本代操作序号的上下界；`globalCheckpoint` 是最近一次读到的全局检查点；`minTranslogGeneration` 是当前被 translog 引用的最小代；`trimmedAboveSeqNo` 标记"高于这个序号的操作应当被忽略"。最后一个字段是 `maxEffectiveSeqNo()` 的依据：若 `trimmedAboveSeqNo` 等于未分配值，有效上界就是 `maxSeqNo`，否则取两者的较小值——这让恢复时能跳过已经被裁剪掉的高序号操作。

磁盘格式由 `createCheckpointBytes` 决定。它先 `CodecUtil.writeHeader` 写 `ckp` 这个 codec 的头上（当前版本 `CURRENT_VERSION = 4`，同时兼容 `VERSION_LUCENE_BIG_ENDIAN = 3`），再按顺序写八个字段，最后 `writeFooter`。字段的写序是固定的：`offset`（long）、`numOps`（int）、`generation`（long）、`minSeqNo`、`maxSeqNo`、`globalCheckpoint`、`minTranslogGeneration`、`trimmedAboveSeqNo`（都是 long）。`V4_FILE_SIZE` 把这个长度算出来，并有一条断言要求整个文件小于 512 字节——这不是随手定的限制，而是为了让它能落进单个磁盘块，一次写入即为原子操作。恢复时不会出现"写了一半的检查点"。

读取路径刻意把校验放在解析之前。`Checkpoint.read` 打开一个 `NIOFSDirectory`，先用 `CodecUtil.checksumEntireFile` 校验整个文件的校验和，再做 `checkHeader` 检查版本，最后才按版本分派到 `readCheckpointV4` 或 `readCheckpointV3`。任何 `CorruptIndexException`、`NoSuchFileException`、`IndexFormatTooOldException`、`IndexFormatTooNewException` 都被包装成 `TranslogCorruptedException` 抛出。这个顺序很关键：若先解析再校验，损坏的字节可能先被当成合法数值参与判断，错误就会以更难追踪的形式扩散。

检查点的更新由 `TranslogWriter` 负责。它持有 `volatile Checkpoint lastSyncedCheckpoint`，表示"上一次真正 fsync 过的状态"。`syncNeeded()` 比较三个量：当前总偏移与上次同步偏移是否不同、当前全局检查点是否变化、当前最小 translog 代是否变化——三者任一不同就说明需要写新检查点。`syncUpTo(long offset)` 用 `syncLock` 做双重检查，避免多线程重复 fsync：锁定后取 `getCheckpoint()` 快照、把未 fsync 的序号列表换出、`channel.force(false)` 刷数据、`writeCheckpoint` 写检查点文件，最后把 `lastSyncedCheckpoint` 指向新快照。注意 fsync 数据在前、写检查点在后——顺序反了就会出现"检查点声称已持久化、数据其实还没落盘"的致命错误。

检查点有两种文件形态。所有代共用一份 `translog.ckp`（常量 `CHECKPOINT_FILE_NAME`），它总是指向当前写代；每个转为只读的旧代还有一份 `translog-${gen}.ckp`（由 `getCommitCheckpointFileName` 生成），它是该代最后一次检查点的冻结副本。前者是"当前进度"，后者是"历史档案"——恢复旧代时靠后者还原每段自己的边界，而不是拿当前检查点去套所有文件。

<figure class="wiki-viz" data-viz="os-tlog-ckp-recovery-range" data-kind="state-diff" data-title="检查点推进前后的恢复范围差别"></figure>

## 数据结构长什么样

### 八个字段的分工

| 字段 | 类型 | 作用 |
|---|---|---|
| `offset` | long | 已 fsync 的字节偏移，决定从文件哪个位置开始重放 |
| `numOps` | int | 本代操作数，用于快照边界与统计 |
| `generation` | long | 当前 translog 文件代号，恢复时定位文件 |
| `minSeqNo` / `maxSeqNo` | long | 本代操作序号范围 |
| `globalCheckpoint` | long | 上次同步的全局检查点 |
| `minTranslogGeneration` | long | 当前被引用的最小代，决定恢复下界 |
| `trimmedAboveSeqNo` | long | 高于此序号的操作视为已裁剪，不参与恢复 |

这张表说明检查点并非单一坐标，而是"位置 + 范围 + 身份"的组合。`offset` 与 `generation` 回答"从哪读"，`minSeqNo`/`maxSeqNo`/`trimmedAboveSeqNo` 回答"读哪些"，`globalCheckpoint` 与 `minTranslogGeneration` 回答"全局进度到哪、哪些旧文件还不能删"。把这些信息压进一个小于 512 字节的文件，正是它既能快速读、又能原子写的原因。

### 有效序号上界的两条路

`maxEffectiveSeqNo()` 是一个小方法，却承载了裁剪语义。若 `trimmedAboveSeqNo` 是 `UNASSIGNED_SEQ_NO`，说明没有裁剪，有效上界就是 `maxSeqNo`；否则取 `min(trimmedAboveSeqNo, maxSeqNo)`。恢复时 `Translog.minGenerationForSeqNo` 用 `seqNo <= reader.getCheckpoint().maxEffectiveSeqNo()` 判断某个序号是否可能落在某个 reader 里——被裁剪的高序号因此不会被误认为还在旧文件中，从而避免把已经不需要的代纳入恢复范围。

### 当前检查点与提交检查点

`translog.ckp` 与 `translog-${gen}.ckp` 的内容可能完全相同，但生命周期不同。前者在每次 fsync 时被覆写，是"活"的；后者在代轮转时由 `copyCheckpointTo` 从前者复制过去，之后不再改动，是"冻"的。`LocalTranslog` 构造时先 `readCheckpoint(location)` 读前者拿到当前代，再从当前代往下遍历，每个旧代都用 `Checkpoint.read(getCommitCheckpointFileName(i))` 读自己的冻结副本。若没有这套副本，旧代只能用当前检查点的 offset 去读——而当前 offset 属于另一个文件，数值毫无意义。

### 原子复制的实现

`copyCheckpointTo` 不是简单 `Files.copy`。它先在同目录建临时文件，把 `translog.ckp` 复制过去，`IOUtils.fsync(tempFile, false)` 刷数据，`Files.move(tempFile, target, ATOMIC_MOVE)` 原子替换目标，最后 `IOUtils.fsync(targetPath.getParent(), true)` 刷目录项。注释写明这么做的原因：若在复制途中磁盘写满，原目标文件仍然完好——检查点是恢复的入口，绝不能因为一次备份失败而被写坏。临时文件必须在同一文件系统，否则原子移动无法成立。

### 空检查点的初始值

`Checkpoint.emptyTranslogCheckpoint` 新建一个空代的检查点：`numOps=0`，`minSeqNo` 与 `maxSeqNo` 都是 `NO_OPS_PERFORMED`，`trimmedAboveSeqNo=UNASSIGNED_SEQ_NO`，`globalCheckpoint` 与 `minTranslogGeneration` 由调用方传入。`createEmptyTranslog` 用 `Checkpoint.write(channelFactory, ..., CREATE_NEW)` 把它写盘——注意这里 `force(true)` 带元数据，因为文件是新建的，目录项也需要落盘。后续覆写走 `write(FileChannel, ..., fsync)` 路径，文件长度不变，只 `force(false)` 刷数据即可。

### 检查点与删除策略的关系

`TranslogDeletionPolicy.setLocalCheckpointOfSafeCommit` 记录"安全提交点的 local checkpoint"，`getMinTranslogGenRequiredByLocks` 再结合 retention lease 算出最小必须保留的代。这个最小代会被写进检查点的 `minTranslogGeneration` 字段。也就是说，检查点不仅告诉恢复"从哪开始读"，还告诉清理流程"哪些文件还不能删"——恢复下界与删除上界用的是同一个字段，两边不会各算各的。

<figure class="wiki-viz" data-viz="os-tlog-ckp-rebuild-path" data-kind="flow-chart" data-title="检查点损坏或不一致时的重建路径"></figure>

## 怎么实现的

### 恢复入口：LocalTranslog 的构造顺序

`LocalTranslog` 构造函数在父类初始化之后做第一件事：`final Checkpoint checkpoint = readCheckpoint(location)`。从这里取出当前代号，算出"下一代"文件路径与"当前代的提交检查点"路径，然后处理一个历史遗留的边界情况——若提交检查点已存在而下一代文件也已被创建（说明上次在写下一代时崩了，还没来得及把代号烘进检查点），就删掉那个未提交的下一代文件并告警。这段清理必须在 `recoverFromFiles` 之前完成，否则恢复会看到一个孤立的、没有检查点支撑的文件。

接着 `this.readers.addAll(recoverFromFiles(checkpoint))`。要求至少恢复出一个 reader，否则抛 `IllegalStateException("at least one reader must be recovered")`——一个没有日志可恢复的分片是不可信的。最后 `createWriter(checkpoint.generation + 1, getMinFileGeneration(), checkpoint.globalCheckpoint, ...)` 创建新的可写代，把恢复出来的 reader 留在只读列表里。注意新 writer 的起点是"检查点代号 + 1"，而 `getMinFileGeneration()` 返回的是包括旧 reader 在内的最小文件代——前者决定往哪写，后者决定清理边界。

### 反向遍历与连续性校验

`Translog.recoverFromFiles` 在 `writeLock` 下从 `checkpoint.generation` 往 `minGenerationToRecoverFrom`（即 `checkpoint.minTranslogGeneration`）反向遍历。每一步先检查 `translog-${i}.tlog` 是否存在，缺失就抛 `TranslogCorruptedException`，消息里写明"translog ids must be consecutive"——代号必须连续，中间缺一个就说明文件丢了或检查点与文件不匹配。

每个代的检查点来源不同：当前代直接用传入的 `checkpoint`，其余代用 `Checkpoint.read(getCommitCheckpointFileName(i))`。拿到检查点后 `openReader(committedTranslogFile, readerCheckpoint)` 打开只读 reader，并断言 `reader.getPrimaryTerm() <= primaryTermSupplier.getAsLong()`——日志代的任期不能倒退。遍历完成后 `Collections.reverse(foundTranslogs)` 把列表调整成代号递增顺序。

### 收尾清理与提交检查点对齐

反向遍历结束后，恢复流程会 `IOUtils.deleteFilesIgnoringExceptions` 删掉 `minGenerationToRecoverFrom - 1` 的 tlog 与 ckp 文件。这是为"先更新检查点的 minReferencedTranslog、再删文件"这个顺序留的补偿：若在两步之间崩溃，就会遗留一个已经不被引用但未删除的文件，重启时在这里顺手清掉。

然后处理当前代的提交检查点：若 `translog-${gen}.ckp` 已存在，就读出来与传入的检查点做 `equals` 比较，不一致就抛 `TranslogCorruptedException`（消息写明 expected 与 but got）；不存在则 `copyCheckpointTo(commitCheckpoint)` 复制一份。这个比较是一道一致性门——同一个代的"活检查点"与"冻结副本"若不一致，说明有一次写入只完成了一半，不能假装没事继续恢复。

### fsync 与检查点的先后顺序

`TranslogWriter.syncUpTo(offset)` 的关键在于顺序。双重检查（`lastSyncedCheckpoint.offset < offset && syncNeeded()`）在锁外与锁内各做一次，避免无谓 fsync。锁内先 `getCheckpoint()` 取快照，同时把 `nonFsyncedSequenceNumbers` 换成一个新列表——这批序号即将被刷盘；然后退出同步块，在 `syncLock` 保护下 `channel.force(false)` 把数据真正落到磁盘。只有 fsync 成功之后才 `writeCheckpoint(checkpointChannel, checkpointPath, checkpointToSync, ...)` 写检查点，最后更新 `lastSyncedCheckpoint`。任何一步抛异常都会走 tragic 路径关闭 writer。这个顺序是持久化语义的根基：检查点永远不领先于数据。

`writeCheckpoint` 最终调用 `Checkpoint.write(FileChannel, path, checkpoint, fsync)`，后者 `createCheckpointBytes` 生成字节、`Channels.writeToChannel(bytes, fileChannel, 0)` 从位置 0 覆写。因为是定长文件、从头覆盖，不需要截断，也不会留下旧字节尾部——这正是"文件小于 512 字节、单次写入"设计带来的便利。

### 检查点推进如何缩短恢复

推进前，`translog.ckp` 里的 `offset` 停在上一次 fsync 的位置，假设是第 5 代的字节 4096，而文件已经写到 9000；恢复若只信检查点，就会从 4096 开始重放 4096~9000 这段——但这段其实已经落盘，只是检查点没更新（例如 durability=ASYNC 时的窗口）。推进后检查点 offset 变成 9000，恢复直接从 9000 开始，只重放真正未持久化的尾巴。同理 `generation` 推进决定从哪个文件开始，`minTranslogGeneration` 推进决定到哪个文件结束——三者一起把"扫全部文件"压缩成"扫一个文件大小范围内的尾部"。

### 写入侧的同步判定

`getCheckpoint()` 在同步块里构造新快照，字段来自 writer 的实时状态：`totalOffset`、`totalOperations()`、`generation`、`minSeqNo`、`maxSeqNo`、`globalCheckpointSupplier.getAsLong()`、`minTranslogGenerationSupplier.getAsLong()` 与 `trimmedAboveSeqNo`。这个值被 `syncUpTo` 用，也是 `lastSyncedCheckpoint` 更新后的新值。`syncNeeded()` 的比较因此 Very cheap——不碰磁盘、不加锁，只是几个 long 的相等判断，让高频写入路径能快速跳过不必要的 fsync。

### 全局检查点的镜像

检查点里的 `globalCheckpoint` 字段来自 `globalCheckpointSupplier`，实际由 `IndexShard` 安装成复制跟踪器的全局检查点读取器。`getLastSyncedGlobalCheckpoint()` 直接返回 `getLastSyncedCheckpoint().globalCheckpoint`——也就是说，"上次 fsync 时记录的全局检查点"是系统对外报告的持久化进度。它可能与当前的全局检查点不同（后者推进得更勤），这个差值正是 `syncNeeded()` 触发写检查点的原因之一。恢复时用这个镜像值初始化新的 translog，避免把还没持久化的全局进度带到新代。

### 检查点与截断的关系

`trimmedAboveSeqNo` 由 `Translog.trimOperations` 推进（源码注释说它"effectively moves max visible seqNo"，见 `Translog` 里对 `Checkpoint#trimmedAboveSeqNo` 的引用）。一旦设置，`TranslogSnapshot` 会跳过高于该序号的操作，`maxEffectiveSeqNo()` 也随之收缩。这意味着检查点不仅"往前写偏移"，还能"往回裁可见范围"——恢复时 high seqno 被裁掉的操作不会被重放，哪怕它们物理上还留在文件里。这是一个容易被忽略的细节：恢复边界不只由 offset 决定，还由这个裁剪字段决定。

### 写入失败时的检查点状态

若 `channel.force(false)` 失败，writer 会进入 tragic 状态并关闭，`lastSyncedCheckpoint` 保持旧值——磁盘上的 `translog.ckp` 也保持旧内容。下次恢复读到的仍是上一次成功的检查点，会从更早的 offset 重放；那些"写了但没 fsync"的字节可能被重放覆盖，但不会被当成已确认的持久化数据。相反，若 fsync 成功而写检查点失败，磁盘数据比检查点新——恢复会多读一段，同样安全。两种失败方向都偏向"多恢复"而不是"少恢复",这是检查点协议最重要的安全性质。

## 一次操作里数据怎么变

设想一个分片的 translog 当前在第 5 代，`translog.ckp` 的内容是 `offset=4096, numOps=120, generation=5, minSeqNo=100, maxSeqNo=219, globalCheckpoint=198, minTranslogGeneration=3, trimmedAboveSeqNo=UNASSIGNED`。写入线程追加三条操作，每条 32 字节，实际文件增长到 4192；由于 durability 是 ASYNC，暂时没有 fsync，磁盘上的检查点仍是旧的。

后台 fsync 任务触发 `sync()` → `syncUpTo(Long.MAX_VALUE)`。`syncNeeded()` 发现 `totalOffset=4192 != lastSyncedCheckpoint.offset=4096`，于是进入同步路径：`getCheckpoint()` 生成新快照 `offset=4192, numOps=123, generation=5, minSeqNo=100, maxSeqNo=222, globalCheckpoint=201, minTranslogGeneration=3`，把三条序号放进 `nonFsyncedSequenceNumbers` 的交换列表；`channel.force(false)` 把 96 字节刷进 tlog 文件；`writeCheckpoint` 把新检查点写到 `translog.ckp`，`lastSyncedCheckpoint` 指向它。此刻磁盘上"数据"与"检查点"一致。

之后 Logan 达到阈值触发轮转，`rollGeneration()` 先 `syncBeforeRollGeneration()` 再 `current.closeIntoReader()`。关闭 writer 时会把最后同步检查点写成该代的 footer，并把 `translog.ckp` 通过 `copyCheckpointTo` 复制成 `translog-5.ckp`——一份冻结副本。新 writer 创建在第 6 代，`translog.ckp` 被覆写为 `generation=6, offset=headerSize, numOps=0`，而 `translog-5.ckp` 永远留在第 5 代的边界上。

现在假设节点崩溃并重启。`LocalTranslog` 读 `translog.ckp` 得到 `generation=6, minTranslogGeneration=3`。`recoverFromFiles` 从第 6 代往下遍历到第 3 代：第 6 代用活检查点（offset 仅覆盖文件头，基本没有操作），第 5 代读 `translog-5.ckp` 拿到冻结的 offset=4192，第 4 代读 `translog-4.ckp`，依此类推。每一代只读到自己的检查点偏移为止，后面的字节要么是未持久化尾巴、要么不存在。列表反转后得到 [3,4,5,6] 的 reader 序列，`createWriter(7, ...)` 开启新的可写代。

再看损坏分支。假设 `translog-4.ckp` 的校验和被破坏，`Checkpoint.read` 在 `checksumEntireFile` 阶段就抛 `TranslogCorruptedException`，`recoverFromFiles` 向上抛，`LocalTranslog` 构造失败，分片无法加载——这正是"宁可拒绝加载也不静默丢数据"的设计。若损坏的是 `translog-5.ckp` 且内容与活检查点不一致，`recoverFromFiles` 在比对 `checkpoint.equals(checkpointFromDisk)` 时抛异常，同样拦下恢复。只有检查点完整且与文件一致，分片才会带着这批 reader 进入 POST_RECOVERY 状态。

最后看检查点推进带来的恢复差异。若上面那次 fsync 从未发生，磁盘上的 `translog.ckp` 仍是 offset=4096；恢复第 5 代时会从 4096 开始重放那 96 字节——它们其实已经在文件里（因为写入成功），但由于没 fsync 过，系统按"未确认持久化"处理，重新走一遍重放逻辑，结果与写时一致。这正是 ASYNC durability 的语义：最多丢最近一个 sync_interval 窗口的确认，但不会丢已经写进文件的内容；检查点决定的是"哪些被认为已经安全落盘"，而不是"哪些字节存在于文件里"。

## 关键取舍

第一组取舍是"大文件扫全量 vs 小文件记边界"。维护一份独立的检查点文件要多一次写盘（每次 fsync 都写），但换来恢复时不必扫描整个 translog。对一个每秒写入上万条的索引，检查点写入的开销远小于恢复时重放几十万条的成本。把文件压到 512 字节以内保证单次原子写，是为了让这个"额外写"本身不成为新的不一致来源。

第二组取舍是"检查点领先数据 vs 落后数据"。OpenSearch 选择严格让检查点落后或对齐于 fsync 数据：先 `channel.force(false)`，再写检查点。这样任何时刻崩溃，恢复都只会"多做一点重放"，不会"少做恢复而丢数据"。代价是检查点反映的进度略滞后于实际文件长度——但这正是 durability 语义想要的"已确认"边界。

第三组取舍是"复用当前检查点读所有代 vs 每代一份冻结副本"。每代一份 `translog-${gen}.ckp` 增加了一点磁盘写入和文件数量，但让每个旧代拥有自洽的恢复边界。若复用当前检查点，旧代的 offset 就无从谈起——不同文件的字节偏移没有意义。这个取舍本质上是"用空间换恢复的正确性"。

## 边界与常见误解

- **以为检查点是"当前写到了哪里"**：不是。它记录的是"已经 fsync 到哪里"。`offset` 来自 `lastSyncedCheckpoint`，未 fsync 的写不会反映进去，这正是 durability=ASYNC 时可能丢数据窗口的由来。

- **以为 `translog.ckp` 只有一份就够了**：不够。每个转为只读的旧代还要有 `translog-${gen}.ckp` 冻结副本，否则恢复旧代时拿当前代的 offset 去读毫无意义。

- **以为恢复从头扫 translog 最安全**：不是最安全而是最慢。检查点把恢复范围压缩到"每代已持久化边界之后"，而且代号连续性校验与检查点一致性比对称双重兜底，既不慢也不放松校验。

- **以为检查点损坏可以跳过继续恢复**：不会。`Checkpoint.read` 用 `checksumEntireFile` 先全文件校验，任何损坏都抛 `TranslogCorruptedException`，分片拒绝加载——宁可不可用也不静默丢数据。

- **以为 `trimmedAboveSeqNo` 只是统计字段**：不是。它直接改变 `maxEffectiveSeqNo()`，让 `TranslogSnapshot` 与 `minGenerationForSeqNo` 跳过高序号操作，是恢复范围的一部分。

- **以为 `globalCheckpoint` 总是最新的**：不是。检查点里的值是上次 fsync 时的镜像，`syncNeeded()` 会因为当前全局检查点变化而触发新的检查点写入——它天然滞后于复制层实时推进的全局检查点。

- **以为写检查点失败会污染数据**：不会。检查点写入在 fsync 之后；写失败时数据已落盘但检查点仍是旧的，恢复只会多读一段 trailer，方向上是安全的。

## 源码落点

- `server/src/main/java/org/opensearch/index/translog/Checkpoint.java`：八个字段、`maxEffectiveSeqNo()`、`read`（先校验再解析）、`write` / `createCheckpointBytes`（小于 512 字节的原子写）。
- `server/src/main/java/org/opensearch/index/translog/Translog.java`：`recoverFromFiles`（反向遍历与一致性比对）、`copyCheckpointTo`（临时文件 + 原子移动）、`getCommitCheckpointFileName`、`readCheckpoint`。
- `server/src/main/java/org/opensearch/index/translog/TranslogWriter.java`：`lastSyncedCheckpoint`、`syncNeeded`、`getCheckpoint`、`syncUpTo`、`writeCheckpoint` 的先后顺序。
- `server/src/main/java/org/opensearch/index/translog/LocalTranslog.java`：构造时 `readCheckpoint` → 清理未提交下一代 → `recoverFromFiles` → `createWriter(generation+1)`。
- `server/src/main/java/org/opensearch/index/translog/TranslogDeletionPolicy.java`：`setLocalCheckpointOfSafeCommit` 与 `getMinTranslogGenRequiredByLocks` 如何决定 `minTranslogGeneration`。

## 参考

- [OpenSearch 官方文档：translog 与 durability](https://opensearch.org/docs/latest/indexing/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)
- [Apache Lucene 官方文档：CodecUtil 与校验和](https://lucene.apache.org/core/)

## 与主核 / AI 的关系

检查点本身不参与查询或向量打分，但它决定"节点重启后多久能把分片重新打开"——对 AI 检索集群而言，这是数据可用的前置条件。向量段与文本段一样，未 flush 的写只能靠 translog 恢复；检查点让恢复从已知边界开始，而不是重放所有未提交操作，直接影响大批量向量导入后节点重启的恢复时长。另一方面，带 `refresh=wait_for` 的向量写依赖 translog location 判定可见性，而 location 的持久性边界正由这里的检查点表达——检查点推进意味着"这批向量写已经安全落盘"，之后的恢复与近实时读取才能共享同一套坐标。理解这条边界，才能解释"为什么 WAIT_UNTIL 写返回后，即便节点立刻重启，向量也不会丢"——不是因为搜索已经可见，而是因为检查点已经把它记进了已持久化范围。
