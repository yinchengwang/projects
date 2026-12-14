---
project: elasticsearch
feature: translog-role
title: Translog 的作用：所有写先记日志再进内存，崩溃后重放
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/translog/Translog.java
    symbols: [Translog, add, Durability, sync, syncNeeded, ensureSynced, TRANSLOG_UUID_KEY, readRecordBody]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [indexIntoLucene, innerNoOp, asyncEnsureTranslogSynced, recoverFromTranslogInternal, flushHoldingLock]
  - path: server/src/main/java/org/elasticsearch/index/translog/TranslogWriter.java
    symbols: [TranslogWriter, add, syncUpTo]
  - path: server/src/main/java/org/elasticsearch/index/translog/TranslogConfig.java
    symbols: [TranslogConfig, DEFAULT_BUFFER_SIZE, fsync, NOOP_OPERATION_LISTENER]
  - path: server/src/main/java/org/elasticsearch/index/IndexSettings.java
    symbols: [INDEX_TRANSLOG_DURABILITY_SETTING, INDEX_TRANSLOG_GENERATION_THRESHOLD_SIZE_SETTING]
  - path: server/src/main/java/org/elasticsearch/index/translog/Checkpoint.java
    symbols: [Checkpoint, maxEffectiveSeqNo, emptyTranslogCheckpoint]
---

# Translog 的作用：所有写先记日志再进内存，崩溃后重放

## 先讲个场景

用户向一个分片写入一条文档，`PUT /index/_doc/1` 返回 201，用户以为数据已经安全。但此刻这条文档很可能还躺在 IndexWriter 的内存 buffer 里，既没被 refresh 变成可搜索的段，也没被 flush 成一个 Lucene 提交点。如果机器在这一瞬间断电，内存 buffer 全部丢失，Lucene 的提交点还是上一次 flush 时的旧状态——那条刚返回成功的文档就凭空消失了。这对一个号称"写入确认后不丢"的搜索数据库是不可接受的。

Elasticsearch 的答案是：在把文档交给 IndexWriter 之前，先把这次操作以一条记录的形式追加到一个只能顺序写、落在磁盘上的事务日志里，也就是 translog。类注释把这件事说得很直白——`Translog` 是一个 per-shard 组件，"records all non-committed index operations in a durable manner"，每个 `InternalEngine` 恰好有一个实例。所谓"所有写先记日志再进内存"，指的就是 `InternalEngine.index` 里那条 `if (index.origin().isFromTranslog() == false)` 判断：只要这次写不是从 translog 恢复出来的，就一定要先 `translog.add(new Translog.Index(...))`，拿到 Location 之后才谈得上把结果交付给上层。

关键在于"顺序"和" durable"两个词。顺序写让追加几乎是纯 IO，不需要改索引结构；durable 则靠一组精心安排的机制保证——`translog_uuid` 把日志与 Lucene 索引绑定，`translog.ckp` 检查点被设计成小于一个磁盘块从而使写入原子，`fsync` 把缓冲的字节真正刷到盘上，序号与 primaryTerm 让重放时能识别同一条操作。理解 translog 的作用，本质上就是理解 ES 如何用一份追加日志，在没有 MVCC、没有前像回滚的前提下，提供"确认写入不丢"这一 durability 承诺。

<figure class="wiki-viz" data-viz="es-translog-role-write-steps" data-kind="step-machine" data-title="一次写入先记日志再进内存的步骤"></figure>

## 一句话职责

Translog 是每个分片一份的追加式事务日志：把尚未提交到 Lucene 的全部写操作以 durable 的方式先落盘，接受 `sync` 刷盘，并在分片重启后供恢复流程按序重放未提交的操作，从而在 refresh / flush 的间隙兜住"已返回成功但不能丢"的数据。

## 机制是什么

### 它处在写入路径的哪一环

一次普通索引请求穿过 shard 层到达 `InternalEngine.index`。引擎会先做版本检查、分配序号、决定这次写要不要进入 Lucene（`IndexingStrategy` 的 `indexIntoLucene`）；真要写时，先把文档交给 `indexIntoLucene` 进入 IndexWriter 的内存缓冲，紧跟着在 `origin().isFromTranslog() == false` 分支里调用 `translog.add`。所以严格说，translog 记录的是"这次操作的结果"——成功时记一条 `Translog.Index`，失败但已分配序号时退化成一条 `Translog.NoOp`，用 `innerNoOp` 把那个序号填进日志，避免重放时出现序号空洞。恢复来的操作（`isFromTranslog() == true`）不再记日志，否则会无限重放自己。

### 为什么是追加日志而不是直接改提交点

Lucene 的提交点是不可变段集合的一次快照，按 segment 组织；每次提交要写新的段文件、更新 `segments_N`、fsync 目录，代价高且不能频繁做。ES 把"可见"和"耐久"拆开：refresh 让内存里的文档变成可搜索段（快，不落提交点），flush 才把段固化成提交点（慢），而 translog 填补 refresh 与 flush 之间的耐久缺口——即便段还没提交，操作已经在日志里落盘，崩溃后能从日志重放。这一层分工让高频写不必每次都付提交的代价。

###  durability 的两档语义

`Translog.Durability` 枚举只有两个值：`REQUEST` 表示每个高层请求（bulk / index / delete）都触发一次 translog 同步，`ASYNC` 表示按时间间隔批量同步。索引级设置 `INDEX_TRANSLOG_DURABILITY_SETTING` 决定用哪一档。默认值偏向 REQUEST——它对应"请求返回即不丢"的强承诺；ASYNC 则牺牲一点 durability 换取更低的每次写延迟。`Translog.sync()`、`syncNeeded()` 和 `ensureSynced(Location, globalCheckpoint)` 是上层驱动这三件事的入口，最终落到 writer 的 `syncUpTo`。

<figure class="wiki-viz" data-viz="es-translog-role-crash-state" data-kind="state-diff" data-title="崩溃前后 translog 与索引的同步状态"></figure>

## 数据结构长什么样

### 一条记录的字段

`Translog.Operation` 是一个 sealed 抽象类，只有三个子类：`Index`、`Delete`、`NoOp`。所有操作都带两个公共字段——`seqNo`（序号）和 `primaryTerm`（主任期）；`opType()` 返回记录类型。类型字节定义在 `Record.Type` 枚举里：`CREATE(1)`（已废弃）、`INDEX(2)`、`DELETE(3)`、`NO_OP(4)`、`BATCH(5)`。`Operation.Type` 是为兼容保留的旧枚举，注释写明"Eventually remove and migrate all usages to Record Type"，两者的 1–4 字节值在静态块里用 assert 校验一致。

`readRecordBody` 按这个字节分派：`CREATE` 和 `INDEX` 都读成 `Index.readFrom`（因为 create 的反序列化与 index 相同），`DELETE` 读成 `Delete.readFrom`，`NO_OP` 直接 `new NoOp(input)`，`BATCH` 读成 `IndexOperationBatch.TranslogRecord.readFrom`。这种"一个字节标签 + 变长体"的布局，让日志既能顺序扫，也能随机定位单条记录。

### 落盘的帧结构与校验

每条记录前面有一个 4 字节的长度前缀，后面跟一个 4 字节的 CRC32 校验和。`TranslogHeaderWriter` 专门为三种操作写了 fast path：`FIXED_INDEX_HEADER_SIZE = 39`、`FIXED_DELETE_HEADER_SIZE = 30`、`FIXED_NO_OP_HEADER_SIZE = 21`，并定义了各字段在页内的偏移——`OPERATION_TYPE_OFFSET = 4`、`VERSION_OFFSET = 6`、`SEQ_NO_OFFSET = 14`、`PRIMARY_TERM_OFFSET = 22`、`INDEX_UID_LENGTH_OFFSET = 38`。fast path 通过 `tryGetPageForWrite` 一次拿到连续页，把所有字段直接写进字节数组，只做一次边界检查；拿不到连续页时退回 slow path 用 `skip(Integer.BYTES)` 占位再回填长度。Index 的头之后还带一段变长部分：routing 字符串、source 长度 vInt，最后才是 source 本体。这个"头固定、体变长、尾部校验"的结构，是后面能高效顺序读的基础。

### 检查点的八个字段

`Checkpoint` 是一条定长元数据，`V4_FILE_SIZE` 由 CodecUtil 头 + 各字段 + footer 组成。它记录 `offset`（已写偏移）、`numOps`（操作条数）、`generation`（当前代）、`minSeqNo`、`maxSeqNo`、`globalCheckpoint`、`minTranslogGeneration` 和 `trimmedAboveSeqNo`。注释明确 `translog.ckp` "is designed to fit in a single disk block such that a write of the file is atomic"——把八个字段塞进一个磁盘块，是为了让检查点写入本身是原子的，不存在写一半的坏检查点。`maxEffectiveSeqNo()` 把 trimmed 上界与 maxSeqNo 取最小，供快照跳过被裁剪的操作；`emptyTranslogCheckpoint` 用 `NO_OPS_PERFORMED` 初始化新文件的空检查点。

### 分代文件的组织

磁盘上同时存在多个 `translog-{gen}.tlog` 与对应的 `translog-{gen}.ckp`。只有一个 generation 是可写的（字段 `current`，类型 `TranslogWriter`），其余是只读的 `TranslogReader`，按 generation 顺序放在 `readers` 列表里。当前写的检查点叫 `translog.ckp`，每次 writer 滚代时会把它复制成 `translog-{gen}.ckp`，作为那个只读文件的"最终快照"。达到 `INDEX_TRANSLOG_GENERATION_THRESHOLD_SIZE_SETTING` 或主任期变化时，`rollGeneration` 把当前 writer `closeIntoReader()` 变成只读 reader，再 `createWriter(generation + 1)` 开新文件。### 写入器的可变状态与快照视角

`TranslogWriter` 本身也是 `BaseTranslogReader` 的子类，这意味着它既能追加也能按位置读取自己写过的字节。它用几个 volatile 字段维护状态：`totalOffset` 是含缓冲在内的总偏移，`operationCounter` 是本文件累计操作数，`minSeqNo` / `maxSeqNo` 是本代覆盖的序号范围，`lastSyncedCheckpoint` 是上一次同步后的检查点快照。这些字段被放进 volatile，是因为写线程与 sync 线程会在不同锁下读它们。读取路径 `readBytes` 有个细节：若请求的偏移超过 `getWrittenOffset()`，会先 `writeBufferedOps` 把缓冲刷出去再读——也就是说读自己刚写、还没落盘的数据时，会主动触发一次刷写。这种"写读同体、按需刷写"的设计让恢复期读快照与在线写不必开两个通道。

分代让旧文件不再被写，可以独立地被删除策略回收。

<figure class="wiki-viz" data-viz="es-translog-role-write-fail" data-kind="flow-chart" data-title="translog 写入失败时的请求处理"></figure>

## 怎么实现的

### 第一步：序列化先于任何锁

`Translog.add(Operation)` 一进来，先在 `RecyclerBytesStreamOutput` 上调用 `writeHeaderWithSize(out, operation)`，得到一个只含头的 `BytesReference`，再用 `Serialized.create(header, source, new CRC32())` 把头、source 与校验和打包成一个不可变记录。注意这一步发生在拿 `readLock` 之前——序列化分配内存、算 CRC 都是纯本地计算，不该占用读锁。对 `Index` 操作，source 用 `ReleasableBytesReference.unwrap(index.source())` 取出，作为 payload 单独携带；对 Delete / NoOp，payload 为 null。这个"头与体分离、体不拷贝"的做法与 batch 写入一致，都是为了避免为 source 做一次额外复制。

### 第二步：拿读锁并校验主任期

序列化完成后才 `readLock.lock()`，在锁内先 `ensureOpen()` 确认 translog 没关，再做一道关键校验：若 `operation.primaryTerm() > current.getPrimaryTerm()`，说明这条操作来自一个比当前更新的主任期，这是不可能的（重启时保证任期增大必先滚代），于是先 `assert false` 再抛 `IllegalArgumentException`。校验通过后调用 `current.add(serialized, operation.seqNo())`，把记录交给当前 writer，返回的 `Location` 一路回传到 `IndexResult.setTranslogLocation`。读锁在这里保护的是"current writer 引用不被滚代换掉"——滚代用的是 `writeLock`，两者互斥。

### 第三步：writer 的追加与缓冲

`TranslogWriter.add` 只是薄封装，真正逻辑在 `addRecord`：`bufferedBytesBeforeAdd >= forceWriteThreshold` 时先 `writeBufferedOps`，把已有缓冲刷到文件，避免单次追加让内存无界增长。`forceWriteThreshold` 来自 `TranslogConfig.DEFAULT_BUFFER_SIZE`（默认 1MB）。接着在 `synchronized(this)` 里记录 `offset = totalOffset`，`totalOffset += operation.length()`，把记录写进 `RecyclerBytesStreamOutput` 类型的 buffer；对每个序号更新 minSeqNo / maxSeqNo 并加入 `nonFsyncedSequenceNumbers`，`operationCounter += seqNos.length`。最后返回 `new Translog.Location(generation, offset, operation.length())` 并回调 `operationListener.recordAdded`。也就是说，`add` 成功只是进了内存缓冲，还没落到盘上。

### 第四步：从缓冲到磁盘的刷写

真正的落盘由 `syncUpTo(offset, globalCheckpointToPersist)` 完成。它用双重检查锁：先判断 `lastSyncedCheckpoint.offset < offset` 或 globalCheckpoint 落后，且 `syncNeeded()` 为真，才进入 `synchronized(syncLock)`；在 syncLock 内再检查一次，避免高并发下重复 fsync。随后按顺序拿 `writeLock` 与 `synchronized(this)`，取 `getCheckpoint()`、把缓冲 `pollOpsToWrite()` 摘下来、把累积的 `nonFsyncedSequenceNumbers` 换成一个新列表。这些都在锁内完成，然后释放锁。

### 第五步：fsync 与检查点写入

写操作 `writeAndReleaseOps` 在 writeLock 内把摘下来的字节写进 `FileChannel`（有 direct IO buffer 时用池化 buffer 分块写），写完断言 `channel.position() == checkpointToSync.offset`。真正的 `channel.force(false)` 被刻意放在同步块之外——注释写明"now do the actual fsync outside of the synchronized block such that we can continue writing to the buffer"，因为 fsync 很慢，不能阻塞后来者往缓冲里写。force 之后 `Checkpoint.write` 把检查点写进 `checkpointChannel`。最后把这批序号交给 `persistedSequenceNumbersConsumer`，更新 `lastSyncedCheckpoint = checkpointToSync`。`TranslogConfig.fsync()` 默认为 true，测试里可关。

### 第六步： durability 如何驱动同步

上层有两条驱动路径。`REQUEST` 档由 `InternalEngine.asyncEnsureTranslogSynced` 把一个 `(globalCheckpoint, Location)` 元组丢进 `AsyncIOProcessor`；批处理线程把它汇聚成"最大的 location 与最大的 globalCheckpoint"，一次 `translog.ensureSynced(location, gcp)` 覆盖一批请求，既保证每个请求都在返回前被同步，又避免一次一 fsync。`ASYNC` 档则由 `Translog` 内部一个定时 `sync()` 任务周期性驱动。`Translog.sync()` 自身只做 `readLock` 内 `current.sync()`，`syncNeeded()` 透传到 writer——判断"自上次同步后有没有新字节或新检查点"。两档共享同一套底层同步逻辑，差别只在触发频率。

### 第七步：主任期与序号如何防重放错乱

translog 不只是一个字节流，它还携带足够的状态让重放安全。`primaryTermSupplier` 在每次滚代时把最新任期写进 header；构造器注释写明"guaranteed from outside that a new generation is rolled when the term is increased"，正因如此 `Translog.add` 才能用 `operation.primaryTerm() > current.getPrimaryTerm()` 这条断言挡住任期倒灌。`seqNo` 让重放能对齐本地检查点：`localCheckpointTracker.markSeqNoAsProcessed` 与 `markSeqNoAsPersisted` 在写入路径上分别标记"处理过"和"持久化过"，恢复时 `newTranslogSnapshot(localCheckpoint + 1, recoverUpToSeqNo)` 从本地检查点下一条开始重放。`seenSequenceNumbers` 在断言开启时还会记录同序号是否写过不同内容，重复且内容不同就直接断言失败。

### 第八步：失败时的悲剧异常传播

写入路径上的异常分两类处理。`Translog.add` 的 catch 里，`AlreadyClosedException` 与 `IOException` 直接 `closeOnTragicEvent(ex)` 后原样重抛；其他 `Exception` 则关闭后包成 `TranslogException("Failed to write operation [...]")`。`TranslogWriter` 侧有一个 `TragicExceptionHolder tragedy`，任何不可恢复的 IO 错误都先记进去，之后所有 `AlreadyClosedException` 都把这个原因带上——这就是"tragic exception"语义：一旦底层写坏，translog 进入不可逆的关闭态，后续所有操作都带着最初的病因而非泛泛的"已关闭"。`closeOnTragicEvent` 特别注明调用者不能持有 readLock，因为它要拿 writeLock 去关闭，否则自死锁。

### 第九步：与 Lucene 提交点的绑定

`TRANSLOG_UUID_KEY = "translog_uuid"` 在每次 commit 时写进 Lucene 的 userData，把索引与日志绑成一对。构造 translog 时，`InternalEngine.openTranslog` 从 `store.readLastCommittedSegmentsInfo().getUserData()` 里取出这个 UUID，作为 `new Translog(...)` 的参数；`TranslogHeader.read` 会校验文件头里的 UUID 与传入值一致。这样一来，一个分片的 translog 文件绝不会被误用到另一个引擎上——即便目录被错误拷贝，UUID 不匹配也会在打开阶段失败，而不是在恢复时悄悄重放出错误数据。这是用数据结构（一个绑定字符串）代替运行时判空的典型手法。

### 第十步：恢复如何接上重放

分片重启时，`Translog` 构造器先 `readCheckpoint(location)`，从检查点拿到 generation，`recoverFromFiles(checkpoint)` 按 `minTranslogGeneration` 打开所有未提交代，构造一批只读 `TranslogReader`；然后 `createWriter(checkpoint.generation + 1, ...)` 开新代接后续写。上层 `InternalEngine.recoverFromTranslogInternal` 拿到 `localCheckpoint`，若它小于 `recoverUpToSeqNo`，就打开一个 `Translog.Snapshot` 交给 `translogRecoveryRunner.run(this, snapshot)` 逐条重放；重放完成后 `flush(false, true, ...)` 把恢复出来的文档固化成提交点，再 `trimUnreferencedReaders()` 回收不再引用的旧代。translog 的"写时先记"与"重启后重放"在这里闭合为一个完整回路。

## 一次操作里数据怎么变

跟踪一条文档从写入请求到落盘、再到崩溃恢复的完整轨迹，看 translog 与 IndexWriter 各自处于什么状态。

| 步 | 动作 | translog 侧 | Lucene / 内存侧 |
|---|---|---|---|
| 0 | 请求到达 | 未涉及 | 分配 seqNo，决定 `indexIntoLucene` |
| 1 | 记日志 | `add` 序列化 + 校验后追加到 buffer，返回 Location | 文档进入 IndexWriter 内存 buffer |
| 2 | 同步 | `syncUpTo` 把 buffer 写入 channel 并 fsync，写检查点 | 尚未 refresh，文档不可搜索 |
| 3 | 返回成功 | Location 已 durable（REQUEST 档） | 文档仍在内存 buffer |
| 4 | 崩溃重启 | 从 `translog.ckp` 恢复 generation 与检查点 | 未提交段丢失，回到旧提交点 |
| 5 | 重放 | 快照从 `localCheckpoint + 1` 扫到尾 | 文档重新进入内存，flush 固化成段 |

### 第 1 步：日志与内存谁先谁后

在 `InternalEngine.index` 里，`indexIntoLucene` 与 `translog.add` 是前后脚执行的——先把文档交给 IndexWriter，再记日志。表面看顺序是"先内存后日志"，但从 durability 角度，只要请求返回前完成了第 2 步的 sync，语义上就是"先日志后提交"。真正不能颠倒的是：不能在没有 translog 记录的情况下让请求返回成功。`IndexResult.setTranslogLocation(location)` 把这条记录的位置挂到结果上，后续 `asyncEnsureTranslogSynced` 正是靠这个 Location 等待同步完成。

### 第 3 步：Location 是同步的等待凭据

`IndexResult` 上挂着的 `Translog.Location` 不只是一个"写在哪"的坐标，它是上层等待 durability 的凭据。REQUEST 档下，`asyncEnsureTranslogSynced` 把这个 Location 连同 globalCheckpoint 一起丢进 `AsyncIOProcessor`，请求线程并不会自己阻塞在 fsync 上，而是等这个异步处理器汇聚一批位置、做一次 `ensureSynced`，再回调完成监听器。换句话说，"返回成功前已同步"这个承诺，是靠 Location 在请求与批处理线程之间传递实现的。Location 里带着 generation、offset 与 size 三个量，正是 writer 判断"要刷到哪个偏移"所需的最小信息。

### 第 4–5 步：崩溃抹掉了什么、又补回了什么

崩溃抹掉的是 IndexWriter 的内存 buffer 和所有未提交的段——这些只存在于内存。没被抹掉的是已经 fsync 的 translog 文件和检查点。重启后 Lucene 从最后一个提交点恢复，那个提交点可能落后于最后一批写；translog 则带着从提交点之后的所有操作。恢复流程用 `localCheckpoint` 做锚点，只重放"提交点之后、globalCheckpoint 之前"的操作，既不漏也不重。重放完成后立即 flush，让内存状态追平 translog，形成新的提交点。这一进一出，正是 translog"兜住 refresh 与 flush 间隙"的全部含义。

## 关键取舍

### 追加日志 vs. 每次提交

选择追加日志而不是每次写都提交 Lucene，是用"一次顺序追加 + 周期性 fsync"换掉"每次重建提交点"的随机写代价。收益是写入吞吐和延迟；代价是恢复路径变复杂——必须维护序号、任期、检查点、分代、裁剪上界这一整套状态，才能让重放与提交点严丝合缝。

### REQUEST vs. ASYNC

`Durability.REQUEST` 把同步绑到每个请求，最坏情况下一次一 fsync， durability 最强但延迟高；`ASYNC` 按时间批量同步，用一个时间窗口的 durability 换吞吐。`AsyncIOProcessor` 的批量汇聚又进一步在 REQUEST 档内摊薄了 fsync 成本——多请求的 Location 被合并成一次 `ensureSynced`。

### 原子检查点 vs. 大记录

把检查点压进单个磁盘块（`translog.ckp`）换取原子写入，代价是它只能存定长的元数据摘要，存不下可变长的信息（比如完整的序号集合）。因此恢复时不能只信检查点，还得扫日志文件本身；检查点只是"从哪里开始、到哪里结束"的路标，不是全部真相。

## 边界与常见误解

**误解一：以为 `translog.add` 成功就等于数据已落盘。** 它只把记录追加到内存 buffer 并返回 Location；真正的 fsync 在 `syncUpTo` 里，由 `sync` / `ensureSynced` 驱动。

**误解二：以为 refresh 会把 translog 清空。** refresh 只把内存 buffer 变成可搜索段，不触碰 translog；只有 flush 形成提交点之后，对应的旧代才会被删除策略回收。

**误解三：以为所有写都会记 translog。** `InternalEngine.index` 里 `origin().isFromTranslog() == true` 的操作（恢复重放）不再记日志，否则会无限自我复制。

**误解四：以为失败的操作就不记日志。** 有序号但结果失败时，`innerNoOp` 会写一条 `NoOp` 填住那个序号，避免恢复时出现空洞。

**误解五：以为检查点里存着全部恢复信息。** 它只存 offset / numOps / generation / 各序号上界等定长摘要，真正的操作要扫 `.tlog` 文件读出来。

**误解六：以为 `Durability.ASYNC` 就不 fsync。** 它只是由定时器而非请求驱动；底层仍然是同一套 `syncUpTo` + `channel.force` 逻辑。

**误解七：以为 translog 能撤销已成功的写。** 它只记录前滚操作，没有 `before` 镜像；一条写被确认后要"撤销"，只能再写一条反向操作，不能像 WAL 那样用前像回滚。

**误解八：以为所有副本都各自记 translog 后才返回。** 主副本写本地 translog 并同步，副本通过 replication 拿到操作再写自己的 translog；globalCheckpoint 正是用来追踪所有副本都持久化的进度。

**误解九：以为 `fsync=false` 是生产配置。** `TranslogConfig` 的构造器允许传入 false，但那只是给测试用的开关——生产路径里 `fsync()` 恒为 true，保证 durability 承诺不被绕过。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/translog/Translog.java` | `add` / `Durability` / `ensureSynced` | 写入入口、 durability 分档与同步驱动 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `indexIntoLucene` / `recoverFromTranslogInternal` | 写前记日志与重启重放 |
| `server/src/main/java/org/elasticsearch/index/translog/TranslogWriter.java` | `addRecord` / `syncUpTo` | 缓冲追加与 fsync 落盘 |
| `server/src/main/java/org/elasticsearch/index/translog/TranslogConfig.java` | `DEFAULT_BUFFER_SIZE` / `fsync` | 缓冲阈值与同步开关 |
| `server/src/main/java/org/elasticsearch/index/IndexSettings.java` | `INDEX_TRANSLOG_DURABILITY_SETTING` | durability 索引设置 |
| `server/src/main/java/org/elasticsearch/index/translog/Checkpoint.java` | `maxEffectiveSeqNo` | 检查点摘要与裁剪上界 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`Translog`、`TranslogWriter`、`InternalEngine` 的源码出处。
- [Elasticsearch 索引模块 translog 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-translog.html)：durability 设置与 flush / translog 关系。
- [Lucene IndexWriter 文档](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/IndexWriter.html)：内存 buffer 与提交点语义。

## 与主核 / AI 的关系

主核的 WAL 为每条记录保存 `before` + `after` 双镜像并显式区分 `WAL_ABORT` 与 `WAL_ABORT_DONE`，因此能撤销；ES 的 translog 只有前滚操作，靠"重放未提交操作"提供 durability，不具备撤销能力。五条工程启示：

1. **可见与耐久分离。** refresh 管可见、flush 管耐久，translog 填中间的缺口——把两个不同频率的目标拆开，各自用最合适的机制实现。
2. **原子性靠结构保证。** 检查点小到一个磁盘块，写入天然原子——能用数据结构消掉的问题，不写判空与重试。
3. **批量摊薄昂贵操作。** `AsyncIOProcessor` 把多请求的 Location 合成一次 `ensureSynced`——强承诺不等于一次一刷盘。
4. **用绑定标识防误用。** `translog_uuid` 把日志与索引绑死——跨文件误用在打开阶段就失败，而非恢复时悄悄出错。
5. **失败要有明确产物。** 有序号的失败写退化成 `NoOp`，而非留一个空洞——恢复路径只需处理一种规整的输入。
