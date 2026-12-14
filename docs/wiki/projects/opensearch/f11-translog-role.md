---
project: opensearch
feature: translog-role
title: Translog 的作用：未提交操作的持久化与崩溃后重放
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/translog/Translog.java
    symbols: [TRANSLOG_UUID_KEY, add, newSnapshot, sync, rollGeneration, Location, Operation]
  - path: server/src/main/java/org/opensearch/index/translog/InternalTranslogManager.java
    symbols: [InternalTranslogManager, recoverFromTranslog, ensureCanFlush, pendingTranslogRecovery, syncTranslog]
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, indexIntoLucene, translogManager, commitIndexWriter, shouldPeriodicallyFlush]
  - path: server/src/main/java/org/opensearch/index/translog/TranslogWriter.java
    symbols: [TranslogWriter, totalOffset, syncUpTo, nonFsyncedSequenceNumbers, forceWriteThreshold]
  - path: server/src/main/java/org/opensearch/index/shard/IndexShard.java
    symbols: [IndexShard, runTranslogRecovery, applyTranslogOperation, recoverLocallyUpToGlobalCheckpoint]
  - path: server/src/main/java/org/opensearch/index/translog/TranslogSnapshot.java
    symbols: [TranslogSnapshot, next, readOperation, readSize]
---

# Translog 的作用：未提交操作的持久化与崩溃后重放

## 先讲个场景

你往 OpenSearch 索引里 PUT 了一篇文档，客户端收到 201，看起来写成功了。但此时这篇文档还待在 Lucene 的内存索引缓冲里——没有 refresh，搜索根本查不到它；更没有 flush，磁盘上的 `segments_N` 提交点里也没有它。就在这个瞬间机器掉电了。内存里的缓冲连同那篇文档一起蒸发，如果什么都不做，这条"已确认成功"的写就永久丢了。

OpenSearch 的处理方式是给每个分片配一本事务日志（translog）。那条写除了进内存缓冲，还会以一条 `Translog.Index` 操作追加到 translog 并在确认前同步到磁盘。重启时，Lucene 从最后一次提交点恢复出一个"稍旧"的索引状态，然后打开 translog，从提交点之后那条未持久化的序号开始扫描，把遗漏的操作一条条重放回去，补到与崩溃前一致。这就是 translog 的核心作用：**把"已确认但未进提交点"的写单独持久化，让崩溃恢复能把它补回来**。

理解这套机制要抓住一个关键词：未提交（non-committed）。translog 不负责保存全部数据——那是段文件的事；它只兜住从上次 Lucene 提交到现在这段窗口里的操作。窗口一旦通过 flush 关闭（数据写进新段、提交点前移），对应的 translog 代就可以被裁剪删除。所以 translog 是"提交间隙的保险"，不是"数据的第二份副本"。

<figure class="wiki-viz" data-viz="opensearch-translog-role-write-steps" data-kind="step-machine" data-title="一次写入在 Lucene 缓冲与 translog 之间推进的步骤"></figure>

## 一句话职责

以分片为单位，把尚未进入 Lucene 提交点的写操作按序号持久化到可重放的日志里，使节点崩溃后能从提交点之后重放这些操作，恢复已确认的写。

## 机制是什么

### 每个分片一个 translog，用 UUID 与索引绑定

`Translog` 的类注释说得很明确：一个 `InternalEngine` 对应一个 translog 实例，它"records all non-committed index operations in a durable manner"。引擎每次提交时都会把 `TRANSLOG_UUID_KEY`（值为字符串 `translog_uuid`）写进 Lucene 提交点的 userData。这个 UUID 是 Lucene 索引与 translog 文件之间的强绑定：恢复时如果 translog 头的 UUID 与提交点里的 UUID 对不上，就拒绝恢复，防止误把另一个引擎的日志重放到当前索引上。translog 不是孤立的文件，它是提交点元数据的一部分。

### 以代（generation）为单位滚动，checkpoint 记住同步进度

一个 translog 同一时刻只有一个写文件，用 generation ID 标识。当前代的文件名是 `translog-<gen>.tlog`，配套的 `translog.ckp` 被设计成能塞进单个磁盘块，因此它的写入是原子的。每次 fsync 时，checkpoint 记录：写了多少条操作（numOps）、当前文件代（generation）、已 fsynced 的字节偏移（offset），以及 minSeqNo、maxSeqNo、globalCheckpoint 等统计。换句话说，"哪些操作已经安全落盘"完全由这个 checkpoint 描述。

当当前文件达到代大小阈值，或主项（primary term）发生变化要划清新旧操作的界限时，`rollGeneration()` 把当前文件转成只读，创建一个新代继续写。任何只读旧代都会带一份 `translog-<gen>.ckp`——它是最后那份 `translog.ckp` 的 fsynced 拷贝，保证灾难恢复时旧的同步偏移与操作计数仍然可读。代的滚动让"能删哪段日志"变得可操作：删除策略按代裁剪，不必动正在写的那一代。

### 持久化的关键动作是 sync，而不是 append

把一条操作追加进 translog 时，它先落在 `TranslogWriter` 的内存缓冲（`buffer` / `bufferedBytes`）里，此时还没落盘。真正让它 durable 的是 `syncUpTo`：把缓冲里的操作写进文件通道，对通道 `force(false)` 做 fsync，再原子写 checkpoint，最后通过 `persistedSequenceNumberConsumer` 回调把"这些序号已持久化"通知给本地检查点追踪器。客户端收到成功响应前是否必经这一步，取决于索引的 durability 设置；但"崩溃后能重放"这件事，只对数到 checkpoint 偏移为止的操作成立。

### 恢复是一条有边界的扫描

重启恢复不是"把整个 translog 从头扫到尾"，而是有明确上下界。`InternalTranslogManager.recoverFromTranslog` 接收 `localCheckpoint`（已经处理到的本地检查点）与 `recoverUpToSeqNo`（恢复上界），内部只在 `localCheckpoint < recoverUpToSeqNo` 时构造 `translog.newSnapshot(localCheckpoint + 1, recoverUpToSeqNo)`，再交给 `translogRecoveryRunner.run(snapshot)` 重放。上界之外、下界之内的区间才是需要补的窗口，其余部分不碰。

## 数据结构长什么样

### 一条操作：Type 字节 + 操作体

每条 translog 记录由记录的字节长度前缀和操作本身组成。`Translog.Operation.Type` 是四个枚举值：`CREATE`（字节 1，已废弃）、`INDEX`（2）、`DELETE`（3）、`NO_OP`（4）。`Operation.readOperation` 读一个字节判类型，再分派给 `Index`、`Delete` 或 `NoOp` 的构造器反序列化；废弃的 `CREATE` 与 `INDEX` 共用 `Index` 的读取逻辑，因为两者序列化格式一致。每个操作至少携带 `seqNo()`、`primaryTerm()`、`opType()` 与 `estimateSize()`。

### 写出的帧：长度前缀 + 校验和

`Translog.add` 写出字节时先 `skip(Integer.BYTES)` 留出 4 字节，用 `BufferedChecksumStreamOutput` 写操作体，算完 `operationSize` 后回跳到起点写入这个整数，再跳回末尾。所以磁盘上一个操作是「4 字节长度 + 操作体 + 校验和」的帧，读端 `BaseTranslogReader.readSize` 读出整数再加 4 得到整帧长度，并校验它落在合法区间内，超出就抛 `TranslogCorruptedException`。长度前缀让读取端能跳过单条记录，校验和让损坏的操作在恢复时暴露而不是被静默吞掉。

### 位置三元组 Location

`Translog.Location` 有三个字段：`generation`（代号）、`translogLocation`（帧在文件内的字节偏移）、`size`（帧长度）。`compareTo` 先比代号、同代再比偏移，因此 Location 天然可按写入顺序排序。`InternalEngine` 把每次写的 Location 存进版本表（`IndexVersionValue`），读路径凭它就能回到 translog 精确读到那条操作——这是"从 translog 取回字段"能力的基础。

### TranslogWriter 的缓冲状态

| 字段 | 作用 |
|---|---|
| `totalOffset` | 当前文件写入的总偏移（含已进缓冲未落盘的部分） |
| `buffer` / `bufferedBytes` | 未刷盘的 `ReleasableBytesStreamOutput` 及其字节数 |
| `forceWriteThreshold` | 缓冲达到该阈值触发 `writeBufferedOps` 主动刷盘 |
| `nonFsyncedSequenceNumbers` | 已追加但尚未 fsync 的序号列表 |
| `operationCounter` | 本代累计写入的操作数 |
| `lastSyncedCheckpoint` | 最近一次成功同步的 checkpoint |
| `seenSequenceNumbers` | 断言开启时记录序号到操作体的映射，查重 |

### 恢复侧的三层快照

`Translog.newSnapshot(from, to)` 把范围在 `[fromSeqNo, toSeqNo]` 内的每个 reader（含当前 writer）映射成 `TranslogSnapshot`，再用 `MultiSnapshot` 按代顺序串起来，最后套一层 `SeqNoFilterSnapshot` 做范围过滤。`TranslogSnapshot` 自己持有 `position`（从 `getFirstOperationOffset()` 即头部大小开始）、`readOperations`、`skippedOperations` 与可复用的 `ByteBuffer` / `BufferedChecksumStreamInput`，逐条推进而不重复分配。

### 一个分片目录里的文件家族

translog 目录下并存几类文件，各司其职：`translog-<gen>.tlog` 是某代的操作数据；`translog.ckp` 始终指向当前写代的 checkpoint；每个只读旧代另有一份 `translog-<gen>.ckp`，是它最后同步状态的 fsynced 拷贝；`TranslogHeader` 写在每个 `.tlog` 文件开头，携带 translog UUID 与当时的 primary term；远端存储场景还会由 `TranslogFooter` 在代关闭时追加整代内容的校验和。`STRICT_TLOG_OR_CKP_PATTERN` 这个正则正是按 `translog-<数字>.(ckp|tlog)` 来识别并解析代号的。打开文件恢复时，`TranslogReader.open` 读头校验 UUID、`TranslogFooter.readChecksum` 读内容校验和，两边对得上才让这一代参与恢复。文件名既是标识也是协议的一部分——光看目录列表，就能知道哪些代还在、哪一代是活的。

### Checkpoint 记录的字段

checkpoint 不只是一对偏移。它至少包含 generation、offset、numOps、minSeqNo、maxSeqNo、globalCheckpoint、minTranslogGeneration 与 trimmedAboveSeqNo。`TranslogReader` 用 `checkpoint.offset` 作为文件有效长度（footer 可能在其后，但读操作绝不能越界），`totalOperations` 直接取 `checkpoint.numOps`，`getMinSeqNo` / `getMaxSeqNo` 也来自 checkpoint。`trimmedAboveSeqNo` 是裁剪线：`TranslogSnapshot.next()` 读到序号小于等于它的操作会跳过，让"逻辑上已删、物理上还在文件里"的操作对恢复不可见。`closeIntoTrimmedReader` 在裁剪时写一份新的 `translog-<gen>.ckp`，把新的 `trimmedAboveSeqNo` 持久化——注意这是写单独的提交拷贝，不碰当前 `translog.ckp`。

## 怎么实现的

### 一次 index 的真实顺序：先写 Lucene，再追加 translog

很多人以为 translog 是"写前日志"，一定是先记日志再改内存。源码里的顺序恰好相反：在 `InternalEngine` 的 `index()` 里，`indexingStrategyForOperation` 先决定这次操作是新增、更新还是忽略，随后 `indexIntoLucene(index, plan)` 把文档写进 Lucene `IndexWriter` 的内存索引缓冲；只有在这之后，代码才检查 `index.origin().isFromTranslog()`——如果不是来自 translog 的重放，才走 `translogManager.add(new Translog.Index(index, indexResult))` 追加一条日志。这个顺序在 `DataFormatAwareEngine` 里也一样。为什么能反过来？因为写入 Lucene 的内存缓冲并不等于持久化，它同样没落盘；两条记录都还在内存里，真正决定 durablity 的是后续的 sync 与 flush。"先改内存再记日志"在两边都没 fsync 的前提下不会造成不一致。

### 来自 translog 的操作不再二次记账

`index.origin().isFromTranslog()` 这道判断是防止恢复时"重放一条写、又把它记进 translog"的死循环。恢复路径用 `LOCAL_TRANSLOG_RECOVERY` 这个 `Origin` 重放操作，此时 `isFromTranslog()` 为真，`InternalEngine` 跳过 `translogManager.add`，只写 Lucene。源码里的断言把这个不变量写死了：`isFromTranslog() == false` 时才要求写成功必须有 `translogLocation`；反过来，来自 translog 的操作其 `getTranslogLocation()` 必须为空。读到这里就能理解 Origin 枚举为何存在——它是让同一套 `index()` 逻辑区分"新写"与"重放"的开关。

### Translog.add 的序列化与帧封装

`Translog.add(Operation)` 用一个 `ReleasableBytesStreamOutput` 做序列化：记下起点 `start`，跳过 4 字节，用 `BufferedChecksumStreamOutput` 调 `writeOperationNoSize` 写操作体，得到终点 `end`，算出 `operationSize = end - Integer.BYTES - start`，回跳 `seek(start)` 写入这个整数，再 `seek(end)` 复位。整个过程在不持有锁的情况下完成——序列化是线程本地的，只有真正追加时才需要同步。接着在读锁里 `ensureOpen()`，检查 `operation.primaryTerm() > current.getPrimaryTerm()` 就报错（操作的主项不能比写它的 translog 头还新），最后调 `current.add(bytes, operation.seqNo())`。任何 `AlreadyClosedException` 或 `IOException` 都会触发 `closeOnTragicEvent` 关闭整个 translog——日志一旦写坏，这个分片就不能再被信任。

### primary term 闸门：新代才接受更新的主项

`TranslogHeader` 在每次滚动新代时记录当时的主项。源码注释保证"主项增加时一定会滚新代"，因此当前 translog 的 `getPrimaryTerm()` 就是这一代允许的最大主项。`Translog.add` 在追加前用 `operation.primaryTerm() > current.getPrimaryTerm()` 拦截超限操作：一个带有更高主项的操作如果出现在旧代里，说明"代的滚动"与"主项的推进"两件事的先后被打乱了，这属于不变量破坏，宁可抛 `IllegalArgumentException` 也不能写进去。恢复侧 `TranslogReader.open` 会读头并校验 UUID，写侧这道闸门校验主项，两头合起来保证日志与分片身份始终匹配。

### TranslogWriter.add 的内存追加

`TranslogWriter.add(BytesReference data, long seqNo)` 先检查 `bufferedBytes` 是否已达 `forceWriteThreshold`，是则先 `writeBufferedOps` 把旧缓冲刷下去（超过阈值四倍时阻塞等已有的写线程）。随后进入 `synchronized(this)` 临界区：`ensureOpen()` 确认未关闭，惰性创建 `buffer`，用 `totalOffset` 作为本次写入位置并把 `totalOffset += data.length()`，`data.writeTo(buffer)` 把帧拷进缓冲，更新 `minSeqNo` / `maxSeqNo`，把 seqNo 加进 `nonFsyncedSequenceNumbers`，`operationCounter++`，最后返回 `new Translog.Location(generation, offset, data.length())`。整个过程对调用方来说很快——没有磁盘 IO，只是内存拷贝与计数。检验断言 `assertNoSeqNumberConflict` 会在断言开启时检查同一序号是否被写过不同内容。

### 批量追加：一次锁、一个缓冲、N 个 Location

OpenSearch 还在 `Translog` 与 `TranslogWriter` 两层各提供 `add(List<Operation>)` 批量接口。它把所有操作序列化进同一个 `ReleasableBytesStreamOutput`，记录每个操作在最终字节视图里的切片边界（因为缓冲扩容会重分配，切片必须等所有序列化完成后从 `out.bytes()` 上取），只拿一次读锁、只进一次 writer 的 monitor，返回值是与入参数组平行的 Location 数组。帧格式与单条 `add` 完全一致，因此磁盘字节和返回的 Location 都逐字节相同。批量接口是给 `TranslogBatchScope` 用的——一次请求里多条写共享临界区，把锁开销摊薄。

### syncUpTo 的三层锁顺序

`TranslogWriter.syncUpTo(offset)` 是持久化的核心。它用双重检查锁：先看 `lastSyncedCheckpoint.offset < offset && syncNeeded()`，不满足直接返回 false；满足才进 `synchronized(syncLock)`，在里面再检查一遍，防止并发的其它 sync 已经完成。进入后按注释写明的顺序加锁：`syncLock` → `writeLock.acquire()` → `synchronized(this)`。在写锁与对象锁下取 `getCheckpoint()`、`pollOpsToWrite()`（把 `buffer` 摘下来并清空计数）、交换出 `nonFsyncedSequenceNumbers`。然后释放对象锁，在写锁内 `writeAndReleaseOps` 把摘下的字节经 `DiskIoBufferPool` 分块写进通道；再释放写锁，在 `syncLock` 内 `channel.force(false)` 做 fsync、原子写 checkpoint。锁顺序是刻意的——反过来会死锁，源码注释专门写了这一点。

### checkpoint 的原子写与持久化回调

`writeCheckpoint` 把 `checkpointToSync` 写进 `checkpointPath`。因为 checkpoint 文件被设计成单磁盘块大小，这次写入要么整体生效、要么整体不生效，不会出现"偏移写了一半"的中间态——恢复时读到的永远是某个完整时刻的同步进度。fsync 与 checkpoint 都成功后，`flushedSequenceNumbers.forEach(persistedSequenceNumberConsumer::accept)` 把每个序号交给上层。在 `InternalTranslogManager` 构造 translog 时，这个 consumer 做的就是 `localCheckpointTracker.markSeqNoAsPersisted(seqNo)`：只有 translog 确认落盘，本地检查点才把序号标为"已持久化"，globalCheckpoint 才可能推进并向副本传播。持久化语义就从这条回调一路贯通到复制协议。

### 缓冲已满时的主动刷盘

`forceWriteThreshold` 来自 `TranslogConfig` 的缓冲大小。每次 `add` 之前发现 `bufferedBytes >= forceWriteThreshold` 就先 `writeBufferedOps(Long.MAX_VALUE, ...)`：第二个参数是"是否阻塞等已有写线程"，缓冲区达到阈值四倍时才用 `writeLock.acquire()` 阻塞等待，否则用 `tryAcquire()` 能拿就拿、拿不到就让本次追加继续进新缓冲。`writeAndReleaseOps` 用 `BytesRefIterator` 遍历缓冲的每一段，经 `DiskIoBufferPool` 的 `ioBuffer` 分块，每满一块 `writeToFile` 一次。这条路径只把字节写进通道，不 fsync、不写 checkpoint——它解决的是"缓冲别无限涨"，真正的持久化仍由 `syncUpTo` 负责。两者分离，让高吞吐写入不会因为每次追加都 fsync 而卡死。

### 代滚动与只读拷贝

`shouldRollGeneration()` 比较 `current.sizeInBytes()` 与 `IndexSettings` 的代阈值；`rollGeneration()` 在写锁里关掉当前 writer 转成只读 reader，创建新代，再把不再被引用的旧代按删除策略裁剪。滚动的第二个触发点是主项变化——源码注释保证主项提升时必滚新代，这样新旧 term 的操作不会混在同一代里，`TranslogHeader` 里的主项才有意义。只读代带 `translog-<gen>.ckp` 拷贝，让恢复时即便当前 `translog.ckp` 已经指向新代，仍能凭旧代的拷贝知道旧代到底同步到了哪里。

### pendingTranslogRecovery：恢复完成前禁止提交

`InternalTranslogManager` 构造完成后把 `pendingTranslogRecovery` 置为 true，注释写"don't allow commits until we are done with recovering"。`ensureCanFlush()` 检查这个标志，为真就抛"flushes are disabled - pending translog recovery"。为什么？因为 flush 会把 translog 代"提交"掉——如果恢复还没做完就允许 flush，提交点前移、旧 translog 被裁剪，而恢复恰恰要读那些操作，未恢复的写就彻底丢了。这是一个用状态机守卫的顺序不变量：先恢复、再允许提交，顺序错了就是数据丢失。恢复成功后才 `pendingTranslogRecovery.set(false)`，并调 `translogEventListener.onAfterTranslogRecovery()`。

### 恢复窗口的上下界

`recoverFromTranslogInternal` 只在 `localCheckpoint < recoverUpToSeqNo` 时开快照，范围是 `(localCheckpoint, recoverUpToSeqNo]`——闭区间上界、开区间下界，因为 `localCheckpoint` 及之前的操作已经处理过。若相等则 `opsRecovered = 0`，什么也不做。恢复后有一段注释值得注意：即便 `opsRecovered == 0`，如果还引用着更老的 translog 代，也要 flush——那些老代要么是损坏的、要么是零长度的。上界来自全局检查点（`IndexShard.recoverLocallyUpToGlobalCheckpoint` 传 `globalCheckpoint`），或在某些路径传 `Long.MAX_VALUE`，表示"能恢复多少恢复多少"。

### 逐条扫描：TranslogSnapshot.next 怎么推进

`TranslogSnapshot.next()` 在 `readOperations < totalOperations` 时循环：先 `readOperation()`——`readSize(reusableBuffer, position)` 从当前位置读 4 字节长度、加 4 得到整帧长度，越界抛 `TranslogCorruptedException`；`checksummedStream` 用复用缓冲建 `BufferedChecksumStreamInput`（缓冲不够才重新分配），`read()` 调 `Translog.readOperation(inStream)` 反序列化出一条操作，随即 `position += opSize`、`readOperations++`。读出的操作还要过 `trimmedAboveSeqNo` 这道裁剪线：序号小于等于裁剪线，或裁剪线本身是未赋值状态时返回这条操作，否则 `skippedOperations++` 跳到下一条。`MultiSnapshot.next()` 再按代顺序把多个快照串成一条连续的流。

### 按类型分派重放

`IndexShard.runTranslogRecovery(engine, snapshot, origin, onOperationRecovered)` 是重放的执行器：while 循环 `snapshot.next()` 取操作，调 `applyTranslogOperation` 按 `operation.opType()` 的 switch 分派——`INDEX` 走 `applyIndexOperation`（重放时 `canHaveDuplicates` 恒为 true，把自动 ID 文档的去重优化关掉，确保来自主节点的操作正确更新）、`DELETE` 走 `applyDeleteOperation`、`NO_OP` 走 `markSeqNoAsNoop`，其它类型抛 `IllegalStateException`。每条成功后 `opsRecovered++` 并触发 `onOperationRecovered` 回调更新恢复进度。结果类型若是 `FAILURE` 直接抛异常，`MAPPING_UPDATE_REQUIRED` 也抛（恢复期不应需要映射更新）。本地恢复路径对 `BAD_REQUEST` 级别的损坏操作有一条宽容分支，但注释标明"除非用户显式选择，否则不要启用"。

### 恢复失败时的 tragic 关闭

translog 一旦遭遇不可恢复的 IO 错误，整个分片都会被拉进 tragic 状态，而不是继续接受写入。`Translog.closeOnTragicEvent(ex)` 的注释点出一个容易死锁的细节：调用它时不能持有读锁，因为关闭会去拿写锁，同一线程上先读后写会自锁。所以 `Translog.add` 的 catch 块特意在释放读锁的作用域之后才调用它。写路径里 `TranslogWriter` 用 `TragicExceptionHolder` 保存第一现场异常，之后每个 `AlreadyClosedException` 都把这个异常带上——上层据此区分"正常关闭"与"写坏了被迫关闭"，决定是重启分片还是直接标失败。恢复侧的 `InternalTranslogManager.recoverFromTranslog` 也用同样的 listener 机制：先 `onBeginTranslogRecovery`，失败则 `onFailure("failed to recover from translog", e)` 并把 `pendingTranslogRecovery` 重新置 true，宁可不允许提交也不带着半恢复状态继续。

### 为什么"先恢复再提交"是一条硬顺序

把 translog 的生命周期画成一条线：打开 → 恢复未完成 → 恢复完成 → 允许 flush → 提交点前移 → 裁剪旧代。`pendingTranslogRecovery` 这个布尔量守着"恢复完成"到"允许 flush"之间的闸。如果顺序颠倒——比如引擎构造时就做了一次 flush——新提交点会指向一份还没重放完的 translog 状态，旧代随即被删除，那些尚未重放的写就永远消失了。源码注释把这件事说得极直白：如果 flush 成功而 translog 恢复随后失败，文档就丢了。这条不变量无法靠"事后检查"补救，只能靠状态机在事前挡住。`skipTranslogRecovery()` 是另一条受控出口——它同样要求 `pendingTranslogRecovery` 为真，用于那些明确不需要重放的场景（例如从快照恢复），调用后把闸门打开。

### 与 globalCheckpoint 的联动

translog 不只是单机恢复的日志，它还是副本复制进度的数据源。`translog.ckp` 里存着 globalCheckpoint，`InternalTranslogManager.getLastSyncedGlobalCheckpoint` 从最后一次同步的 checkpoint 读到它；`InternalEngine` 在刷新、同步等时机把这个值交给复制组，用来推进全局检查点。反过来说，恢复的上界 `recoverUpToSeqNo` 常常正是全局检查点——`IndexShard.recoverLocallyUpToGlobalCheckpoint` 用 `globalCheckpoint` 作为上界，意思是"只补到集群已确认的最大序号为止"，不补那些尚未被多数派确认的写。这解释了为什么恢复是有界的：无界重放会把未确认操作也写进去，破坏复制协议对"已确认"的定义。translog 因而同时服务两个目标——单机崩溃恢复，以及分布式确认进度的落盘载体。

<figure class="wiki-viz" data-viz="opensearch-translog-role-crash-diff" data-kind="state-diff" data-title="崩溃前后 Lucene 提交点与 translog 同步状态的差异"></figure>

## 一次操作里数据怎么变

一次 PUT 走完写入路径，几个状态依次改变。以一条新文档为例：

1. **写前**：Lucene 提交点停在 `segments_N`，`localCheckpoint` 是上次处理到的序号，`translog.ckp` 的 offset 指向当前写文件的某个位置。
2. **`indexIntoLucene`**：文档进入 `IndexWriter` 的内存缓冲，`localCheckpointTracker.markSeqNoAsProcessed` 把序号标为"已处理"，但此时既没 refresh（搜不到）也没 fsync。
3. **`translogManager.add`**：`Translog.add` 序列化出帧，`TranslogWriter.add` 把它拷进 `buffer`，`totalOffset` 前移，`nonFsyncedSequenceNumbers` 增加这个序号，返回 Location 存进版本表。
4. **`syncUpTo`**：缓冲里的帧写进文件，`channel.force(false)` 做 fsync，checkpoint 的 offset 前移，`persistedSequenceNumberConsumer` 调 `markSeqNoAsPersisted`，序号变成"已持久化"，globalCheckpoint 具备推进条件。
5. **崩溃**：假设在第 3 步之后、flush 之前掉电。Lucene 提交点仍是旧的（没这篇文档），但 `translog.ckp` 已记住第 4 步同步过的偏移。
6. **恢复**：`recoverFromTranslog` 开 `(localCheckpoint, recoverUpToSeqNo]` 快照，`runTranslogRecovery` 逐条 `applyTranslogOperation` 把文档重新写回 Lucene，`pendingTranslogRecovery` 置 false，允许后续 flush 提交新状态。

注意第 2 与第 3 步的顺序：Lucene 内存缓冲在前，translog 追加在后。两者都在内存时没有谁"领先"谁 durable 的问题；真正划出安全线的是第 4 步的 fsync。如果是 refresh 之后、flush 之前崩溃，文档曾短暂可搜，恢复后仍会从 translog 补回；如果是 flush 之后崩溃，文档已在 `segments_N` 里，`recoverFromTranslog` 的窗口为空，opsRecovered 为 0。

把一次操作的视角切换到序号维度，会看到三条线各自前移但并非同时。`markSeqNoAsProcessed` 在写进 Lucene 缓冲后就更新，`markSeqNoAsPersisted` 要等 translog sync 成功才由回调触发，globalCheckpoint 则要等副本也确认。恢复的上界通常取 globalCheckpoint——这意味着"已处理但未被多数派确认"的写即使在本地 translog 里，也不会在恢复时被无条件重放。换一个失败场景：如果第 3 步追加成功、第 4 步 fsync 前就崩溃，`translog.ckp` 的 offset 还没覆盖那条新帧，恢复扫描不会读到它——这条写从未被确认，丢掉是可接受的。translog 的边界正好划在"被 checkpoint 覆盖"与"还在缓冲里"之间，这也是为什么 checkpoint 的原子写如此关键。对运维而言，这条时间线解释了为什么 `GET` 可能在 recover 期间命中 translog：`ShardGetService.isFromTranslog()` 会触发从 `Location` 回读 translog 字段，把尚未进段的文档也返回给查询。

## 关键取舍

### 先写内存还是先写日志

源码选择先 `indexIntoLucene` 再 `translogManager.add`，而非教科书式的 WAL 先行。理由是两段写入都停留在内存、都不具备持久性，顺序在"未 fsync"这个前提下不影响恢复正确性；换来的是写入路径少一次同步点。代价是读代码时需要把"内存中的 Lucene 缓冲"与"磁盘上的提交点"分开理解，否则会误判为写前日志。

### 追加与同步分离

`TranslogWriter.add` 只做内存拷贝，`syncUpTo` 才做 fsync 与 checkpoint。分离让高吞吐写入不被每次 fsync 拖慢，代价是"ack 之后一定 durable"不再无条件成立——它取决于 durability 设置是否在响应前触发 sync。纯异步模式下，最新几条操作可能只进了内存缓冲，崩溃后会丢；这是吞吐换来的真实风险。

### checkpoint 单块原子写

checkpoint 被刻意设计成能塞进单磁盘块，使得覆盖写是原子的。代价是 checkpoint 字段数量受限——它只放恢复必需的那几个数字，统计信息靠别处算。收益是恢复时绝不会读到"写了一半"的偏移，避免用错误偏移去扫 translog。

### 代滚动 vs. 单文件一直写

按代滚动让删除策略能以代为单位裁剪，也把不同 term 的操作隔离开。代价是多出文件与 checkpoint 的管理复杂度、恢复时要串多个快照。单文件当然更简单，但没法高效回收空间，也没法用主项划界。

### 严格恢复 vs. 宽容跳过

`runTranslogRecovery` 默认遇到 `FAILURE` 直接抛，让恢复失败显性化——悄悄跳过一条写会让索引与用户预期不一致。本地恢复对 `BAD_REQUEST` 的宽容分支带着 TODO，明确标注不该默认启用。正确性优先于"尽量起来"。

<figure class="wiki-viz" data-viz="opensearch-translog-role-failure-branch" data-kind="flow-chart" data-title="translog 写入或恢复失败时的请求处理分支"></figure>

## 边界与常见误解

**误解一：translog 是写前日志，一定先记日志再改内存。** 源码里 `indexIntoLucene` 在 `translogManager.add` 之前；两者都在内存，持久化由后续 sync 决定。

**误解二：translog 保存全量数据。** 它只保存未提交（non-committed）的操作，flush 后对应代会被裁剪，全量数据在段文件里。

**误解三：追加进 translog 就等于落盘了。** `TranslogWriter.add` 只拷进 `buffer`；只有 `syncUpTo` 做完 fsync 与 checkpoint 才算 durable。

**误解四：恢复从头到尾扫整个 translog。** 实际窗口是 `(localCheckpoint, recoverUpToSeqNo]`，由 `newSnapshot(from, to)` 与 `SeqNoFilterSnapshot` 限定。

**误解五：checkpoint 写坏会导致恢复偏移错乱。** checkpoint 被设计成单磁盘块，写入是原子的，读到的永远是完整时刻的进度。

**误解六：来自 translog 的重放会再次记日志。** `isFromTranslog()` 为真时跳过 `translogManager.add`，避免恢复时自我复制。

**误解七：恢复期间可以 flush。** `pendingTranslogRecovery` 为真时 `ensureCanFlush()` 抛异常，防止提交点前移把待恢复的操作裁掉。

**误解八：UUID 只是个文件名装饰。** `TRANSLOG_UUID_KEY` 把 translog 与 Lucene 提交点强绑定，UUID 不匹配就拒绝恢复，防止跨引擎误重放。

**误解九：NoOp 是可有可无的占位。** `NO_OP` 是正式的 Type（字节 4），恢复时走 `markSeqNoAsNoop`，用来把跳过的序号显式落进日志。

**误解十：批量 add 与逐条 add 会产生不同的磁盘字节。** 批量接口复用同样的帧格式，源码注释保证字节与 Location 逐一相同。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `index/translog/Translog.java` | `TRANSLOG_UUID_KEY` / `add` / `newSnapshot` | UUID 绑定、帧封装、恢复快照入口 |
| `index/translog/InternalTranslogManager.java` | `recoverFromTranslog` / `ensureCanFlush` | 恢复调度与提交闸门 |
| `index/translog/TranslogWriter.java` | `syncUpTo` / `totalOffset` | 缓冲追加、fsync 与 checkpoint |
| `index/engine/InternalEngine.java` | `indexIntoLucene` / `translogManager` | 写入顺序与不二次记账 |
| `index/shard/IndexShard.java` | `runTranslogRecovery` / `applyTranslogOperation` | 按类型分派重放 |
| `index/translog/TranslogSnapshot.java` | `next` / `readSize` | 逐条扫描与帧长度校验 |

## 参考

- [OpenSearch 官方仓库](https://github.com/opensearch-project/OpenSearch)：`Translog`、`InternalTranslogManager`、`TranslogWriter` 的源码出处。
- [Lucene IndexWriter 与提交点说明](https://lucene.apache.org/core/9_12_0/core/org/apache/lucene/index/package-summary.html)：内存缓冲、refresh 与 commit 的语义。
- [OpenSearch translog 设置文档](https://opensearch.org/docs/latest/install-and-configure/configuring-opensearch/index-settings/)：代阈值、保留大小与 durability 配置入口。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）用 WAL 先行保证事务原子性，OpenSearch 用 translog 兜住提交间隙的写。五条对 agent 工程有用的启示：

1. **先分清"在内存"与"已持久化"**。源码里两段写入都在内存，顺序不决定 durability；把"写进缓冲"当"落盘"是最大的认知错误。做 agent 的状态机时，同样要把"已生成"与"已提交"分开建模。
2. **恢复要有明确上下界**。`(localCheckpoint, recoverUpToSeqNo]` 这种带边界的窗口，比"全量重放"更可控，也更容易证明正确性。agent 重试逻辑应借鉴这种"只补未确认区间"的思路。
3. **用状态机守卫顺序不变量**。`pendingTranslogRecovery` 让"恢复完成前不许提交"成为可检查的硬约束；任何有先后依赖的两阶段流程都该有这样的闸门。
4. **原子化的进度记录**。单磁盘块的 checkpoint 让"同步到哪"永远是可信的；agent 的断点续跑也应把进度写成不可拆分的最小单元。
5. **失败要显性化**。translog 写坏就关分片、恢复遇到 FAILURE 就抛，而不是静默跳过；能自解释失败的 agent 才可靠。
