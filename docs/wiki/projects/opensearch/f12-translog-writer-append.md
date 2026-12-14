---
project: opensearch
feature: translog-writer-append
title: TranslogWriter 的写入：按序追加、序号记账与批量帧
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/translog/TranslogWriter.java
    symbols: [TranslogWriter, add, totalOffset, operationCounter, forceWriteThreshold, syncUpTo]
  - path: server/src/main/java/org/opensearch/index/translog/Translog.java
    symbols: [add, writeOperationNoSize, Location, Operation, rollGeneration]
  - path: server/src/main/java/org/opensearch/index/translog/Checkpoint.java
    symbols: [Checkpoint, offset, numOps, minSeqNo, maxSeqNo]
  - path: server/src/main/java/org/opensearch/index/translog/BaseTranslogReader.java
    symbols: [readSize, TranslogCorruptedException]
  - path: server/src/main/java/org/opensearch/index/engine/SeqNoGapFiller.java
    symbols: [fillGaps]
---

# TranslogWriter 的写入：按序追加、序号记账与批量帧

## 先讲个场景

一个主分片正承受每秒上万次写入，多条索引线程并发调用 `translogManager.add`。如果每条写都直接 `channel.write` 加 fsync，吞吐会被磁盘 IO 打到地板；如果完全不加锁，多个线程的字节会交错写进同一个文件，恢复时读出一堆烂帧。OpenSearch 的答案是给每个 translog 代配一个 `TranslogWriter`：它用一把对象锁把"追加到内存缓冲"串行化，用 `totalOffset` 给每次追加分配一个单调递增的文件内偏移，用 `operationCounter` 数操作数，用 `nonFsyncedSequenceNumbers` 记住哪些序号还没落盘。刷盘与 fsync 则被拆到另一条路径上，不占着追加的临界区。

读者最容易困惑的是"按序追加"到底指什么顺序。它不是按文档 id，也不是按请求到达的墙钟时间，而是按序号（seqNo）分配的位置——由 `Translog.add`  SeqNo 决定每条记录在文件里的偏移。`Translog.Location` 三元组（generation、translogLocation、size）把这次追加的位置交给调用方，恢复时能凭它精确读回操作。这一页就讲清楚这个 writer 怎么把一条条操作变成文件里连续、可校验、可按序读取的帧。

<figure class="wiki-viz" data-viz="os-tlog-writer-frame-layout" data-kind="struct-layout" data-title="translog 记录的帧布局与 writer 状态字段"></figure>

## 一句话职责

把序列化好的操作帧按到达顺序追加进内存缓冲、为每帧分配单调偏移与 Location、记录操作数和未同步序号，并在缓冲超阈值时把字节刷进文件通道。

## 机制是什么

### 帧格式：4 字节长度 + 操作体 + 4 字节校验和

写入的单位是一帧。`Translog.add` 先在 `ReleasableBytesStreamOutput` 上跳过 4 字节，用 `BufferedChecksumStreamOutput` 调 `writeOperationNoSize` 写操作体，算出 `operationSize` 后回跳把长度写进那 4 字节。操作体里第一个字节是类型 id（`Operation.Type`：`CREATE=1`、`INDEX=2`、`DELETE=3`、`NO_OP=4`），后面是具体操作的序列化字段。方法末尾 `out.writeInt((int) checksum)` 把校验和也写进流——注意 `writeOperationNoSize` 开头 `out.resetDigest()`，长度前缀不参与校验和计算，这点在读取侧也有对称的注释。于是磁盘上一帧的布局是：长度（4 字节，不含自己）→ 类型字节 + 操作体 → 校验和（4 字节）。总帧长 = 长度 + 8。

读端 `BaseTranslogReader.readSize` 读出长度后加 4（把长度字段本身算进去），并检查它在 `[0, sizeInBytes() - position]` 之间，越界抛 `TranslogCorruptedException`。`BufferedChecksumStreamInput` 在读操作体时校验和，损坏的帧会在恢复时显性失败，而不是被当成一条合法操作重放。这个格式是 `Translog.add` 与批量 `add(List)` 共用的——后者只是把多帧序列化进同一个缓冲再切片，字节完全一致。

### 追加路径：synchronized(this) 里的五件事

`TranslogWriter.add(BytesReference data, long seqNo)` 是单次追加的入口。进入 `synchronized(this)` 之前，先看 `bufferedBytes >= forceWriteThreshold`，是则先 `writeBufferedOps(Long.MAX_VALUE, bufferedBytes >= forceWriteThreshold * 4)` 把旧缓冲刷下去——这里的第二个参数决定是否阻塞等待已有写线程，缓冲涨到阈值四倍才阻塞。进入临界区后依次：`ensureOpen()`；惰性建 `buffer`（`ReleasableBytesStreamOutput`）；记 `offset = totalOffset` 并把 `totalOffset += data.length()`；`data.writeTo(buffer)` 把帧拷进缓冲；更新 `minSeqNo` / `maxSeqNo`；`nonFsyncedSequenceNumbers.add(seqNo)`；`operationCounter++`；最后返回 `new Translog.Location(generation, offset, data.length())`。这五件事在同一个对象锁下原子完成——偏移分配、缓冲追加、计数更新不会被并发写打断。

### 锁顺序：writeLock → synchronized(this)，syncLock 在最外

writer 里有三种同步原语，注释把锁顺序写死了。`writeLock`（`ReleasableLock` 包 `ReentrantLock`）保护"把缓冲写进通道"的动作；`synchronized(this)` 保护内存状态（`totalOffset`、`buffer`、计数）；`syncLock` 把整个 fsync + checkpoint 串起来、保证同一时刻最多一个线程在同步。三条合法顺序：追加是 `writeLock → synchronized(this)`（经 `writeBufferedOps`）；同步是 `synchronized(syncLock) → writeLock → synchronized(this)`（`syncUpTo`）；关闭也是 `syncLock → writeLock → synchronized(this)`。反过来会死锁——比如持 `this` 去拿 `writeLock`，与持 `writeLock` 等 `this` 的线程互相卡住。理解 writer 的并发行为，本质上就是理解这三层锁的嵌套关系。

### 序号记账与冲突断言

`nonFsyncedSequenceNumbers` 记录已追加但还没 fsync 的序号；`syncUpTo` 成功刷盘后把这整个列表交换出来，逐个交给 `persistedSequenceNumberConsumer`。断言开启时 `seenSequenceNumbers`（`Map<Long, Tuple<BytesReference, Exception>>`）还会记住每个序号对应的操作体，重复写同一序号会触发 `assertNoSeqNumberConflict`：若字节不同，反序列化出新旧两条操作，用 `translogOperationHelper.hasSameIndexOperation` 判 `Index`、用 id/term/version 判 `Delete`，确属不同内容就抛 `AssertionError`，并把第一次写时的栈异常作为 cause——方便定位是谁先写了这个序号。这道断言不是生产校验（靠 `Assertions.ENABLED` 开关），但它是开发期查"序号被写了两次"的利器。

### 批量追加：一次锁、N 帧、N 个 Location

`TranslogWriter.add(BytesReference[] data, long[] seqNos)` 是批量入口。它把阈值检查提到批次开头只做一次，进入一个 `synchronized(this)` 后循环每帧：分配 `offset`、`totalOffset += d.length()`、`d.writeTo(buffer)`、更新 min/maxSeqNo、加序号、`operationCounter++`、`assertNoSeqNumberConflict`，最后填 `locations[i] = new Translog.Location(generation, offset, d.length())`。与单条路径逐字同构，只是把对象锁的进入次数从 N 次压到 1 次。上层 `Translog.add(List<Operation>)` 还把序列化也合并了：一个 `ReleasableBytesStreamOutput` 装下所有帧，等全部序列化完再从最终 `out.bytes()` 上按记录的切片边界切出每帧——因为缓冲扩容会重分配，提前切片的引用会失效。源码注释明确说磁盘字节和 Location 与逐条 add 完全相同。

### 阈值刷盘：只写通道，不 fsync

`forceWriteThreshold` 来自 `TranslogConfig` 的缓冲大小（`ByteSizeValue`）。`writeBufferedOps(offset, blockOnExistingWriter)` 用 `writeLock.acquire()` 或 `tryAcquire()` 拿到写锁，若 `offset > getWrittenOffset()`（通道当前位置）才调 `writeAndReleaseOps(pollOpsToWrite())`。`pollOpsToWrite()` 在 `synchronized(this)` 里把 `buffer` 摘下来、清空 `bufferedBytes`，返回一个 `ReleasableBytesReference`；`writeAndReleaseOps` 用 `BytesRefIterator` 遍历每个 `BytesRef`，经 `DiskIoBufferPool.getIoBuffer()` 分块 `put`，满一块就 `writeToFile` 写进 `channel`。这条路径只负责"别让内存缓冲无限涨"，不 fsync、不写 checkpoint——真正的持久化只在 `syncUpTo` 成功时发生。把"刷字节"与"持久化"分开，是高吞吐的关键：一次 sync 可以覆盖之前多次阈值刷盘写下的所有字节。

### fsync 与 checkpoint：syncUpTo 的双检锁

`syncUpTo(offset)` 是持久化的核心。外层 `if (lastSyncedCheckpoint.offset < offset && syncNeeded())` 先快速判断，不满足直接返回 false；满足则进 `synchronized(syncLock)` 并再检查一遍（双重检查锁，防止别的线程已同步完）。内层按锁顺序拿 `writeLock`、`synchronized(this)`，取出 `checkpointToSync = getCheckpoint()`、`toWrite = pollOpsToWrite()`，并把 `nonFsyncedSequenceNumbers` 交换成新列表。先 `writeAndReleaseOps(toWrite)` 把摘下的字节写进通道；然后释放写锁，在 `syncLock` 内 `channel.force(false)` 做 fsync（远端 translog 跳过，因为上传才是持久化点），`writeCheckpoint` 原子写 checkpoint 文件。成功后 `flushedSequenceNumbers.forEach(persistedSequenceNumberConsumer::accept)` 逐个通知上层"这些序号已持久化"，最后更新 `lastSyncedCheckpoint`。任何异常都走 `closeWithTragicEvent`——日志写坏了，这个 writer 就不能再用。

## 数据结构长什么样

### 一条帧的字段表

| 段 | 大小 | 来源 | 作用 |
|---|---|---|---|
| 帧长度 | 4 字节 | `out.writeInt(operationSize)` | 读端定位下一条帧；本身不计入 checksum |
| 类型 id | 1 字节 | `Operation.Type.fromId` / `id()` | 分派到 Index / Delete / NoOp |
| 操作体 | 变长 | 各 `Operation.write` | 序号、主项、版本、id、source 等 |
| 校验和 | 4 字节 | `out.writeInt((int) checksum)` | 读端 `BufferedChecksumStreamInput` 校验 |

### Writer 的关键字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `totalOffset` | volatile long | 本文件已分配的总偏移（含缓冲中未落盘部分） |
| `buffer` | `ReleasableBytesStreamOutput` | 未刷盘的帧缓冲，惰性创建 |
| `bufferedBytes` | volatile long | 缓冲当前字节数，与阈值比较 |
| `operationCounter` | volatile int | 本代累计操作数 |
| `nonFsyncedSequenceNumbers` | `List<Long>` | 待 fsync 的序号列表 |
| `lastSyncedCheckpoint` | volatile Checkpoint | 最近一次成功同步的 checkpoint |
| `seenSequenceNumbers` | Map（断言开启） | 序号到操作体的映射，查重复写 |
| `forceWriteThreshold` | int | 缓冲刷盘阈值（字节） |

### Checkpoint 由谁写

checkpoint 文件（`translog.ckp`）被设计成单磁盘块，写入是原子的。它记录当前代 generation、已同步偏移 offset、操作数 numOps，以及 minSeqNo / maxSeqNo / globalCheckpoint 等。`TranslogWriter` 在 `getCheckpoint()` 里用当前 `totalOffset` 与 `operationCounter` 构造它；`syncUpTo` 成功后用这个 snapshot 覆盖 checkpoint 文件。恢复时 `TranslogReader` 用 checkpoint.offset 作为文件有效长度，numOps 作为要扫的操作数——writer 写进去的数字，直接决定恢复读多少。

### 偏移与序号是两套坐标

writer 同时维护两套"进度"，别混。一套是字节坐标：`totalOffset` 单调增长，给每帧分配文件内偏移，与帧的物理位置一一对应；`getWrittenOffset()` 读通道当前位置，两者差值就是"已分配但没写进通道"的字节。另一套是序号坐标：`minSeqNo` / `maxSeqNo` 记本代覆盖的序号区间，`nonFsyncedSequenceNumbers` 记还没 fsync 的序号。字节坐标服务于"读回这条记录"（`Location` 的三元组），序号坐标服务于"哪些写可以对外确认"（`persistedSequenceNumberConsumer`）。`checkpoint` 把两套坐标在同一时刻拍成快照——offset 是字节进度，min/maxSeqNo 是序号进度，两者必须在同一次 fsync 里一起落盘，否则恢复时会出现"字节读到了、序号却没算确认"的错位。

### 三类同步原语各管一层

| 原语 | 保护对象 | 典型持有者 |
|---|---|---|
| `synchronized(this)` | `totalOffset`、`buffer`、计数、序号列表 | `add`、`pollOpsToWrite` |
| `writeLock`（ReleasableLock） | "把字节写进通道"这个动作 | `writeBufferedOps`、`syncUpTo`、`close` |
| `syncLock` | 整个 fsync + checkpoint 序列，保证单一同步者 | `syncUpTo`、`close` |

三者的嵌套顺序是硬约束：`syncLock → writeLock → this`，反向拿锁会死锁。源码注释在 `close`、`syncUpTo`、`writeBufferedOps` 三处都重复写了这条顺序，说明它是这块代码最容易踩的坑。理解 writer 的并发行为，本质就是理解"哪些字段在哪把锁下改"。

### 代、文件与 checkpoint 的三位一体

一个 `TranslogWriter` 实例只服务一个代（generation），构造时记下 `generation` 与初始 checkpoint。文件路径由 `Translog` 用 `translog-<gen>.tlog` 拼出，checkpoint 路径是同目录的 `translog.ckp`。writer 在构造期读初始 checkpoint 的 offset，并断言它与通道当前位置一致；`totalOffset` 也从它起步。所以 writer 不是"往一个抽象流里写"，而是"把一个代的文件从第 offset 字节往后接着写"。当 `Translog.rollGeneration()` 关掉当前 writer 时，它会转成只读 `TranslogReader`，新代再建一个新 writer——旧的偏移与计数封存在旧 checkpoint 拷贝里，新的从 0 重新起算。这套"一代一 writer"的边界，是删除策略能按代裁剪、恢复能按代串快照的前提。

<figure class="wiki-viz" data-viz="os-tlog-writer-append-timeline" data-kind="timeline-gantt" data-title="并发追加与阈值刷盘、fsync 的时间轴"></figure>

## 怎么实现的

### 从一次 index 到一帧落盘

`InternalEngine.index()` 写进 Lucene 缓冲后，若 `origin().isFromTranslog()` 为假，就调 `translogManager.add(new Translog.Index(index, indexResult))`。`InternalTranslogManager.add` 直接委托给 `translog.add(operation)`。`Translog.add` 做序列化与帧封装，`current.add(bytes, operation.seqNo())` 进 writer。这条链上没有任何"先写磁盘再改内存"的反转，writer 做的只是内存追加。真正把它变 durable 的是稍后的 `syncTranslog()`——它由 refresh / flush / 批处理结束等时机触发，或由复制协议在响应前要求。

### 为什么帧长度前缀要回跳写入

`operationSize` 只有在操作体序列化完成后才知道，所以代码先在流里 `skip(Integer.BYTES)` 占位，写完再 `seek(start)` 回填、`seek(end)` 复位。这个"先占位后回填"的模式在 `Translog.add`、`add(List)` 与 `writeOperations` 三处重复出现，字节格式严格一致。读端靠这个长度跳过单条帧——`TranslogSnapshot.readOperation` 先 `readSize` 取整帧长度，再 `checksummedStream` 建校验流，读完 `position += opSize` 就指向下一帧。没有长度前缀，恢复就只能逐字节猜边界；有了它，任意一条帧都能随机访问（这也是 `readOperation(Location)` 能直接定位一条记录的基础）。

### 序号不连续时的填充

writer 按到达顺序追加，但序号空间可能因为"主节点分配了 seqNo 却没来得及持久化"而留下空洞。空洞不靠 writer 自己补，而由 `SeqNoGapFiller.fillGaps` 处理：它从 `localCheckpoint + 1` 到 `maxSeqNo` 逐个发 `Engine.NoOp`（reason 是 `"filling gaps"`），每写一条就通过 handler 进引擎与 translog，循环用"leap-frog"方式跳到当前 processed checkpoint 之后再取下一条，最后 `translogManager.syncTranslog()` 把补进去的 NoOp 一次 fsync 落盘。断言要求结束时 `getPersistedCheckpoint() == maxSeqNo`。所以在 translog 里看到连续的 NoOp，未必是用户写的——它们可能是主项切换或恢复后填洞的产物。这一分支对应选题中"序号不连续时的处理"：不是 writer 在追加时做校验，而是上层在恢复 / 主项提升时用 NoOp 把洞补平。

### 为什么 `isFromTranslog()` 的操作不追加

writer 的入口只有 `Translog.add` 一处，但调用方会被 `InternalEngine` 的 origin 判断过滤：来自 translog 的重放（`LOCAL_TRANSLOG_RECOVERY`）不二次追加。这不是 writer 的职责，却是理解"writer 什么时候被调用"的关键——否则会以为恢复时每条重放又写一遍日志，形成无限递归。批量路径同理，`TranslogBatchScope` 聚合普通写后才调 `add(List)`，重放不进 batch。

### add(List) 的序列化细节

`Translog.add(List<Operation>)` 把同一批操作的帧序列化进一个共享的 `ReleasableBytesStreamOutput`，但每帧的字节布局仍与单条 `add` 逐字节相同：跳过 4 字节、`writeOperationNoSize` 写类型 + 操作体 + 校验和、回填 operationSize。切片边界在全部序列化完成后才从最终 `out.bytes()` 上取——源码注释特意点出 backing buffer 可能在增长时重分配，所以不能提前持有切片的引用。每个切片的 `seqNos[i]` 与 `opBytes[i]` 平行，进 writer 的批量 `add` 后返回一对一的 Location 数组。`TranslogBatchScope` 正是用这个接口把"一次请求里的多条写"摊薄成一次读锁、一次 writer monitor，同时保持磁盘格式与逐条调用一致——恢复端不需要知道这批是批量写还是逐条写。

### 写失败怎么办

`Translog.add` 的 catch 区分两类：`AlreadyClosedException` / `IOException` 直接往上抛（并在 finally 释放 out），其它 `Exception` 包成 `TranslogException`；但在抛出前会调 `closeOnTragicEvent(ex)`。注意这个方法要求调用方不持读锁——关闭要拿写锁，同线程先读后写会自锁，所以 catch 块写在读锁的 try-with-resources 作用域之外。writer 侧的 `closeWithTragicEvent` 把异常存进 `TragicExceptionHolder`，之后所有 `AlreadyClosedException` 都带上它。结果是：一次 IO 错误让整个 translog 代进入 tragic 状态，分片必须重建，而不是"跳过坏帧继续写"。

<figure class="wiki-viz" data-viz="os-tlog-writer-seqno-branch" data-kind="flow-chart" data-title="序号异常与写入失败时的处理分支"></figure>

## 一次操作里数据怎么变

以两条并发写（seqNo=101、102）和一次后续 sync 为例：

1. **线程 A**：`Translog.add` 序列化 INDEX 帧，进读锁校验 term，`current.add(bytes, 101)`。writer 进入 `synchronized(this)`，`totalOffset` 从 0 → 帧长 L1，缓冲里追加第一帧，`operationCounter=1`，`nonFsyncedSequenceNumbers=[101]`，返回 `Location(gen, 0, L1)`。
2. **线程 B**：几乎同时，`current.add(bytes, 102)` 等 A 释放对象锁后进入，`totalOffset` 从 L1 → L1+L2，缓冲追加第二帧，`operationCounter=2`，序号列表变成 `[101, 102]`，返回 `Location(gen, L1, L2)`。两帧在文件里按偏移严格连续，与线程调度顺序一致。
3. **阈值触发**：若缓冲字节已达 `forceWriteThreshold`，下一次追加前 `writeBufferedOps` 拿 `writeLock`，`pollOpsToWrite()` 摘下缓冲，`writeAndReleaseOps` 把两帧写进通道。`totalOffset` 不变（它记的是总偏移，不是通道位置），`getWrittenOffset()` 追上它。
4. **sync**：`syncUpTo` 双重检查后进 `syncLock` → `writeLock` → `synchronized(this)`，取 checkpoint（offset=L1+L2，numOps=2），摘下残余缓冲（此时可能为空），交换出序号列表 `[101, 102]`；`channel.force(false)` fsync；`writeCheckpoint` 把 checkpoint 原子写进 `translog.ckp`；回调把 101、102 标为 persisted；`lastSyncedCheckpoint` 更新为该 checkpoint。
5. **如果这时崩溃**：checkpoint 已覆盖到 L1+L2，恢复时 `TranslogReader` 按 numOps=2 扫两帧，位置从头部开始，逐条读出 INDEX 101、102——writer 写下的偏移与计数，刚好就是恢复的边界。

还有一种边界情形值得单独看：假设线程 A 已分配偏移并拷进缓冲，但 fsync 还没发生就崩溃。此时字节在通道里可能已经写了一段（阈值刷盘），但 checkpoint 没更新，`nonFsyncedSequenceNumbers` 还在内存里丢失。恢复只信 checkpoint：它记录的 numOps 与 offset 决定扫多少字节，未同步的那帧即便字节已落盘也"不算数"——不会被读出来，更不会被重放。这就是"刷盘 ≠ 持久化"的直接后果：磁盘上可能躺着孤儿字节，但只有 checkpoint 覆盖的部分才进入恢复视野。反过来说，checkpoint 一旦原子写入成功，它涵盖的每一帧都保证已在通道中且 fsync 完成——顺序由 `syncUpTo` 里"先 writeAndReleaseOps、再 force、再写 checkpoint"三步严格保证。

再看偏移与位置的对应关系。第一帧的 `Location(gen, 0, L1)` 与第二帧的 `Location(gen, L1, L2)` 首尾相接，`compareTo` 先比 generation 再比 translogLocation，因此这两条 Location 排序后就是写入顺序。`InternalEngine` 把 Location 存进 `IndexVersionValue`，`ShardGetService` 在读尚未进段的文档时就凭这个 Location 调 `readOperation(Location)` 回 translog 取字段——writer 分配的偏移不只是"写在哪"，还是后续精确回读的地址。若偏移分配与帧拷贝不在同一把锁里，这个地址就可能指向另一条操作，`GET` 会返回错误文档。这正是 writer 用一把对象锁把两件事捆在一起的现实原因。

## 关键取舍

### 缓冲追加 vs. 直接落盘

writer 把帧先进内存缓冲，由阈值与显式 sync 决定何时落盘。收益是把 N 次并发追加压成少量大块写，代价是"ack 后立即 durable"取决于 sync 时机。高吞吐场景下这是必要的妥协——代价由复制协议与 durability 设置管理。

### 对象锁 vs. 无锁偏移分配

`totalOffset` 的分配放在 `synchronized(this)` 里，没有用 `AtomicLong.getAndAdd`。原因是偏移必须与"帧真正拷进缓冲"原子绑定：若用原子变量先分配偏移，某线程可能分到偏移后暂缓，导致缓冲里帧的顺序与偏移顺序不一致，恢复读出来的序号乱跳。一把对象锁把"分配偏移 + 拷字节 + 更新计数"捆成原子操作，简单且正确。

### 刷盘与 sync 分离

`writeBufferedOps` 只看阈值、只写通道；`syncUpTo` 才 fsync + checkpoint。分离让一次 sync 能覆盖多次刷盘的累计字节，代价是"缓冲里还有未同步帧"的状态需要 `nonFsyncedSequenceNumbers` 与 `lastSyncedCheckpoint` 两套记账来追踪。

### 断言查重 vs. 生产校验

`seenSequenceNumbers` 只在 `Assertions.ENABLED` 时记录，生产环境不付这个内存代价。换来的是开发/测试期能抓出"同一序号写了不同内容"的 bug，并附带第一次写时的栈。把校验放在断言里，是因为重复写在生产里本不该发生——真发生了就该由上层协议发现，而不是在热路径上付出查表成本。

## 边界与常见误解

**误解一：writer 每追加一帧就 fsync 一次。** 不是。`add` 只拷进缓冲，fsync 只在 `syncUpTo` 成功时发生；阈值刷盘也只写通道。

**误解二：`totalOffset` 是通道位置。** 它是"已分配的总偏移"，包含缓冲中尚未写进通道的字节；通道位置由 `getWrittenOffset()` 单独读。

**误解三：帧长度包含自己。** 不包含。`operationSize` 是操作体长度，`readSize` 读出来再加 4 得到整帧长度；校验和也不计入 digest。

**误解四：序号不连续是 writer 追加时的校验发现的。** 不是。writer 只记账与断言查重；空洞由 `SeqNoGapFiller.fillGaps` 在恢复 / 主项提升时用 NoOp 补平，补完再 sync。

**误解五：批量 add 的磁盘字节与逐条不同。** 源码保证完全一致：同样的长度前缀、操作体与校验和，Location 也逐条对应。

**误解六：`nonFsyncedSequenceNumbers` 在每次刷盘时清空。** 不。它在 `syncUpTo` 成功 fsync 后才交换清空；阈值刷盘不碰它——刷到通道不等于 fsync 成功。

**误解七：writer 关闭后还能继续追加。** `ensureOpen()` 在临界区里检查，closed 为真就抛 `AlreadyClosedException`，并带 tragic 异常（如果有）。

**误解八：校验和在长度前缀计算之前算。** 相反。`writeOperationNoSize` 开头 `resetDigest()`，校验和只覆盖类型字节与操作体，不含长度前缀；读端也先 reset 再读。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `index/translog/TranslogWriter.java` | `add` / `totalOffset` / `syncUpTo` | 按序追加、偏移分配、fsync 与 checkpoint |
| `index/translog/Translog.java` | `writeOperationNoSize` / `Location` | 帧封装与位置三元组 |
| `index/translog/BaseTranslogReader.java` | `readSize` | 帧长度校验与定位 |
| `index/translog/Checkpoint.java` | `offset` / `numOps` | 恢复边界的持久化字段 |
| `index/engine/SeqNoGapFiller.java` | `fillGaps` | 序号空洞的 NoOp 填充 |

## 参考

- [OpenSearch 官方仓库（TranslogWriter）](https://github.com/opensearch-project/OpenSearch/blob/main/server/src/main/java/org/opensearch/index/translog/TranslogWriter.java)：writer 追加、锁顺序与同步逻辑的源码出处。
- [OpenSearch 官方仓库（Translog）](https://github.com/opensearch-project/OpenSearch/blob/main/server/src/main/java/org/opensearch/index/translog/Translog.java)：帧格式与批量 add 的源码出处。
- [Lucene Checksum 流说明](https://lucene.apache.org/core/9_12_0/core/org/apache/lucene/internal/codecs/package-summary.html)：校验流与块校验的背景。

## 与主核 / AI 的关系

主核的 WAL 用页级追加与 latch，OpenSearch 的 translog writer 用帧级追加与对象锁。三条启示：

1. **把"分配位置"与"写内容"放进同一把锁**。原子变量分配偏移看似更快，却会让偏移顺序与内容顺序脱钩；一把锁把两件事捆成原子，才是恢复正确的前提。
2. **持久化与刷字节分层**。阈值刷盘解决"缓冲别涨爆"，fsync + checkpoint 解决"真正 durable"，两者独立触发；agent 写日志时也应区分"写进队列"与"确认落盘"。
3. **不变量用断言守护、昂贵校验留在开发期**。`seenSequenceNumbers` 只在断言开启时启用，生产热路径不为"本不该发生"的重复写付代价——但真发生时要有栈可查。
