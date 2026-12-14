---
project: elasticsearch
feature: translog-writer-append
title: TranslogWriter 的写入：并发追加与按序落盘
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/translog/TranslogWriter.java
    symbols: [TranslogWriter, addRecord, writeLock, syncLock, seenSequenceNumbers, syncUpTo]
  - path: server/src/main/java/org/elasticsearch/index/translog/Translog.java
    symbols: [Translog, add, Serialized, Location, Record, readRecordBody]
  - path: server/src/main/java/org/elasticsearch/index/translog/TranslogHeaderWriter.java
    symbols: [TranslogHeaderWriter, FIXED_INDEX_HEADER_SIZE, writeIndexHeader, OPERATION_TYPE_OFFSET]
  - path: server/src/main/java/org/elasticsearch/index/translog/TranslogConfig.java
    symbols: [TranslogConfig, DEFAULT_BUFFER_SIZE, fsync]
  - path: server/src/main/java/org/elasticsearch/index/translog/BaseTranslogReader.java
    symbols: [BaseTranslogReader, getFirstOperationOffset, readRecord]
  - path: server/src/main/java/org/elasticsearch/index/seqno/SequenceNumbers.java
    symbols: [SequenceNumbers, min, max, UNASSIGNED_SEQ_NO]
---

# TranslogWriter 的写入：并发追加与按序落盘

## 先讲个场景

一个分片在同一瞬间可能收到几十个写请求：bulk 里的一批文档、主分片转发的副本写、定时产生的 no-op，它们都要往同一个 translog 文件里追加记录。这个文件只能顺序写——磁盘就一个 `FileChannel`，偏移是单调递增的 `totalOffset`。如果每个线程各写各的，两条记录会互相覆盖；如果每条都立刻 fsync，吞吐又会被磁盘拖垮。更微妙的是，ES 要保证每条记录的序号与主任期被正确记录，还要在断言开启时检查同一个序号没有被写过两次不同内容。

`TranslogWriter` 就是解决这件事的组件。它是 `Translog` 当前唯一可写文件的持有者，同时又是 `BaseTranslogReader` 的子类——既负责追加，也能按位置读回自己写过的字节。它用一套精心设计的锁序（`syncLock` → `writeLock` → `synchronized(this)`）、一个可 recycler 复用的内存缓冲、一个 `forceWriteThreshold` 阈值、一个 `seenSequenceNumbers` 断言表，把"高并发追加 + 按需刷盘 + 序号一致性"三件事收在一个类里。理解它，就理解了 ES 写入路径的性能与正确性边界。

<figure class="wiki-viz" data-viz="es-tlw-header-layout" data-kind="struct-layout" data-title="translog 记录头与操作体的字段布局"></figure>

## 一句话职责

`TranslogWriter` 负责把序列化后的操作按字节追加到当前 translog 文件的内存缓冲，记录每条操作的偏移与序号，并在同步时把缓冲刷入 `FileChannel`、fsync 落盘、写出检查点，同时用锁序与断言表保证并发追加的互斥与序号唯一。

## 机制是什么

### add 只是追加到缓冲

`Translog.add(Operation)` 负责序列化与校验，随后调用 `current.add(serialized, seqNo)`；`TranslogWriter.add` 只是薄封装，直接转到 `addRecord(operation, new long[] { seqNo }, null)`。批写入口 `addBatch` 则传入 `batch.getSeqNos()` 与 batch 记录本身，共用同一套逻辑。`addRecord` 里最关键的几行都在 `synchronized(this)` 块内：`offset = totalOffset` 记下起点，`totalOffset += operation.length()` 推进偏移，`operation.writeToTranslogBuffer(buffer)` 把字节写进 `RecyclerBytesStreamOutput`。返回的 `Location(generation, offset, operation.length())` 精确描述了这条记录落在文件的哪个位置、占多少字节。注意此时数据还在内存缓冲里，没有落到 `FileChannel`。

### 三把锁与严格的锁序

`TranslogWriter` 里有三把锁，源码注释写明了它们的获取顺序：第一把是 `writeLock`（一个 `ReleasableLock` 包着 `ReentrantLock`），第二把是 `syncLock`（一个普通 `Object`），第三把是 `synchronized(this)` 的隐式监视器。注释给出的顺序是 `synchronized(syncLock) → try(ReleasableLock lock = writeLock.acquire()) → synchronized(this)`。这个顺序不是随便定的——`closeIntoReader` 也按同样顺序加锁，注释明确说这么做是为了"preventing dead locks with threads calling syncUpTo / threads writing"。任何新方法若要同时拿这三者，都必须遵守这个偏序，否则会与现有路径形成环。

### 缓冲阈值与强制刷写

`forceWriteThreshold` 在构造器里由 `bufferSize.getBytes()` 转成 int，默认来自 `TranslogConfig.DEFAULT_BUFFER_SIZE = 1MB`。`addRecord` 一进来先看 `bufferedBytesBeforeAdd >= forceWriteThreshold`，若已超过就先 `writeBufferedOps`，把旧缓冲刷出去再追加新记录。当积压达到阈值的四倍（`bufferedBytesBeforeAdd >= forceWriteThreshold * 4`）时，调用 `writeBufferedOps` 的 `blockOnExistingWriter = true`，即必须拿到 `writeLock` 才刷；否则用 `tryAcquire` 尝试拿锁，拿不到就跳过——不阻塞写入路径。这种"背压但不完全停顿"的策略，让极端写入压力下内存有上界，同时尽量不把延迟尖峰传给前台请求。

<figure class="wiki-viz" data-viz="es-tlw-concurrent-append" data-kind="timeline-gantt" data-title="并发写入按序号追加的时间轴"></figure>

## 数据结构长什么样

### 记录的字段布局

每条记录由三部分组成：4 字节长度前缀、类型字节 + 变长头 + source、4 字节 CRC32 校验和。`TranslogHeaderWriter` 用三个常量定义固定头大小：`FIXED_INDEX_HEADER_SIZE = 39`、`FIXED_DELETE_HEADER_SIZE = 30`、`FIXED_NO_OP_HEADER_SIZE = 21`，并给出字段偏移：`OPERATION_TYPE_OFFSET = 4`（长度前缀之后第一字节是类型）、`SERIALIZATION_FORMAT_OFFSET = 5`、`VERSION_OFFSET = 6`、`SEQ_NO_OFFSET = 14`、`PRIMARY_TERM_OFFSET = 22`，Index 特有 `INDEX_AUTO_GENERATED_ID_TIMESTAMP_OFFSET = 30`、`INDEX_UID_LENGTH_OFFSET = 38`。fast path 用 `tryGetPageForWrite` 尝试在 recycler 页里拿到连续空间，一次写入所有定长字段；拿不到才走 slow path 用 `skip` + `seek` 回填长度。类型字节的取值来自 `Translog.Record.Type`：`CREATE(1)`、`INDEX(2)`、`DELETE(3)`、`NO_OP(4)`、`BATCH(5)`。

### writer 维护的可变状态

`TranslogWriter` 的状态可以分为三组。位置组：`totalOffset`（含缓冲的总偏移）、`operationCounter`（操作数）、`buffer`（当前 `RecyclerBytesStreamOutput`）、`bufferedBytes`。序号组：`minSeqNo`、`maxSeqNo`、`nonFsyncedSequenceNumbers`（`LongArrayList`，待刷盘序号）。同步组：`lastSyncedCheckpoint`、`syncLock`、`writeLock`、`tragedy`（`TragicExceptionHolder`）。此外还有一个断言专用的 `seenSequenceNumbers`（`Map<Long, Tuple<BytesReference, Exception>>`），只在 `Assertions.ENABLED` 时实例化。这些字段大多声明为 volatile，因为写线程与 sync 线程会在不同锁下观察它们。

### 序号冲突的断言机制

`assertNoSeqNumberConflict(long seqNo, Serialized serialized)` 在断言开启时运行：把 `serialized.toBytesReference()` 与 `seenSequenceNumbers` 里同序号的旧记录比对，字节相同则通过；不同则把两条都反序列化成 `Translog.Operation`，对 Index 用 `operationAsserter.assertSameIndexOperation(o1, o2)` 判断是否为"同一逻辑操作"（忽略 source 的无关差异），对 Delete 用 `equals`，其余类型直接判不同。若判定为不同，抛出一个带 `AssertionError` 的断言，信息里带 prvOp、newOp、source 与当初捕获的"previous op 栈"异常——这个栈是在第一次记录该序号时 `new RuntimeException("stack capture previous op")` 抓的，用来定位是谁先写了这条序号。批记录走 `assertNoSeqNumberConflict(batch)`：先 `batch.explode()` 成一条条 Operation，再逐条转给单条版本。

### 检查点的快照生成

`getCheckpoint()` 在 `synchronized(this)` 下构造一个 `Checkpoint(totalOffset, operationCounter, generation, minSeqNo, maxSeqNo, globalCheckpointSupplier.getAsLong(), minTranslogGenerationSupplier.getAsLong(), UNASSIGNED_SEQ_NO)`。注意最后一项 `trimmedAboveSeqNo = UNASSIGNED_SEQ_NO`——当前写文件从不做裁剪，裁剪只发生在已关闭的只读 reader 上（`closeIntoTrimmedReader`）。`lastSyncedCheckpoint` 保存的是上次同步成功的检查点，`syncNeeded()` 比较当前缓冲与上次同步点，决定要不要 fsync。

### 序号边界与特殊值

`SequenceNumbers` 定义了两个特殊值：`UNASSIGNED_SEQ_NO = -2`、`NO_OPS_PERFORMED = -1`。writer 构造时断言初始检查点的 min/max 都是 `NO_OPS_PERFORMED`；`addRecord` 里用 `SequenceNumbers.min(minSeqNo, seqNo)` 与 `max(maxSeqNo, seqNo)` 更新范围，这两个静态方法的注释专门解释了如何处理 NO_OPS_PERFORMED 与 UNASSIGNED_SEQ_NO 作为初值的情况。`assertNoSeqNumberConflict` 对 `UNASSIGNED_SEQ_NO` 直接跳过——没有序号的操作不参与冲突检测。

### 只读 reader 与 writer 的对照

`TranslogReader` 与 `TranslogWriter` 虽然都继承 `BaseTranslogReader`，但角色完全相反。reader 是不可变的：构造时从检查点拿 `length = checkpoint.offset` 与 `totalOperations = checkpoint.numOps`，之后既不追加也不改；`closeIntoTrimmedReader` 要"改"裁剪上界时，其实是关掉旧 reader、用新 `Checkpoint` 造一个新的，而不是就地修改。writer 则持续追加，`getCheckpoint()` 每次都根据当前 `totalOffset` 与 `operationCounter` 现算一份。这个"只读快照 vs. 可变写入"的分工，让 `Translog` 能用一个同构的 reader 列表统一管理所有已滚代文件——恢复期扫快照、删除期回收文件，都不需要区分谁曾是 writer。`closeIntoReader()` 就是两者之间的桥：先 sync 到 `totalOffset == lastSyncedCheckpoint.offset`，再交出同一个 channel 构造只读 reader，字节一份不丢。

<figure class="wiki-viz" data-viz="es-tlw-seq-conflict" data-kind="flow-chart" data-title="序号不连续与冲突时的处理分支"></figure>

## 怎么实现的

### 第一步：序列化在锁外完成

`Translog.add` 先在 `RecyclerBytesStreamOutput` 上调用 `writeHeaderWithSize`，把类型字节与各字段按 fast / slow path 写进可回收的页，再 `Serialized.create(header, source, new CRC32())` 算出完整记录的校验和。整个过程在拿 `readLock` 之前完成——序列化、算 CRC、分配内存都是线程本地计算，不需要锁保护。这样做缩短临界区：锁内只做偏移分配与缓冲追加，避免把慢操作放进锁里。

### 第二步：读锁下的任期校验

拿到 `readLock` 后，`Translog.add` 先 `ensureOpen()`，再检查 `operation.primaryTerm() > current.getPrimaryTerm()`。任期倒灌意味着这条操作来自未来的主任期，违反"任期增大必先滚代"的外部保证，于是 `assert false` 加 `IllegalArgumentException`。校验通过后调 `current.add(serialized, operation.seqNo())`。读锁保护的是 `current` 引用不被滚代替换——滚代走 `writeLock`，与读锁互斥。

### 第三步：writer 的缓冲追加

`addRecord` 的 `synchronized(this)` 块里，先把记录挂到 `offset = totalOffset`，推进 `totalOffset`，把字节写进 `buffer`（首次使用时懒创建 `RecyclerBytesStreamOutput`）。接着对每个序号更新 min/max、加入 `nonFsyncedSequenceNumbers`，`operationCounter += seqNos.length`。随后做序号冲突断言，返回 `Location` 并回调 `operationListener.recordAdded(operation, seqNos, location)`。这里对 batch 的处理有个细节：`seqNos` 是 `batch.getSeqNos()`，因此一个 batch 记录虽然只占一个物理 `Location`，却在 `operationCounter` 里贡献了多行——`TranslogSnapshot.next()` 读它时会 `explode()` 成多条 Operation 逐条吐出。

### 第四步：刷盘的双检查锁

`syncUpTo(offset, globalCheckpointToPersist)` 用标准的双重检查锁模式：外层先判断 `lastSyncedCheckpoint.offset < offset || lastSyncedCheckpoint.globalCheckpoint < globalCheckpointToPersist` 且 `syncNeeded()`；进入 `synchronized(syncLock)` 后再检查同样条件，避免并发调用重复 fsync。在 `syncLock` 内按锁序拿 `writeLock` 与 `synchronized(this)`：`getCheckpoint()` 生成目标检查点，`pollOpsToWrite()` 把当前 buffer 摘下来并把 `bufferedBytes` 归零，`nonFsyncedSequenceNumbers` 换成新列表。摘缓冲是 `synchronized(this)` 里做的，保证摘取瞬间没有写线程往里追加。

### 第五步：写通道与 fsync 分离

摘下来的字节由 `writeAndReleaseOps` 写入 `FileChannel`：若有 direct IO buffer（来自 `DiskIoBufferPool`），就用池化的 `ByteBuffer` 分块拷入再 `writeToFile`；否则直接遍历 `BytesRefIterator` 用 `Channels.writeToChannel` 写。写完后断言 `channel.position() == checkpointToSync.offset`。随后释放 writeLock，在锁外执行 `channel.force(false)`——注释明确说这是为了让写线程能继续往缓冲里追加。fsync 之后 `Checkpoint.write(checkpointChannel, checkpointPath, checkpointToSync, fsync)` 把检查点落盘，最后把这批序号交给 `persistedSequenceNumbersConsumer`，更新 `lastSyncedCheckpoint`。`TranslogConfig.fsync()` 默认为 true；测试里可传 false 关掉。

### 第六步：读操作触发的隐式刷写

`TranslogWriter` 继承了 `BaseTranslogReader.readBytes`，它的覆写版本有个按需刷写逻辑：若 `position + targetBuffer.remaining() > getWrittenOffset()`，先 `writeBufferedOps(..., true)` 把缓冲刷出去再读。注释写明"we only flush here if it's really really needed - try to minimize the impact of the read operation"。这让"读自己刚写但还在缓冲里的记录"成为可能，而不必等定时同步。读路径不会做 fsync——它只保证字节进了 channel，durability 仍由后续 sync 负责。

### 第七步：滚代时的锁序与检查点复制

`closeIntoReader()` 把当前 writer 变成只读 reader：它按 `syncLock → writeLock → synchronized(this)` 的顺序加锁，先 `sync()` 把缓冲全部刷出并 fsync，断言 `buffer == null`、`totalOffset == lastSyncedCheckpoint.offset`，再关 `checkpointChannel`，用 `getLastSyncedCheckpoint()` 与同一个 channel 构造 `TranslogReader` 返回。`Translog.rollGeneration` 拿到这个 reader 后加进 `readers`，把 `translog.ckp` 复制成 `translog-{gen}.ckp`，再 `createWriter(gen + 1)` 开新一代。整个滚代过程被 `writeLock`（Translog 层）保护，与 `add` 的读锁互斥。

### 第八步：悲剧异常的传播

`closeWithTragicEvent(ex)` 是 writer 处理不可恢复错误的统一入口：先把异常存进 `tragedy`（`TragicExceptionHolder`），再关闭 writer，之后所有 `AlreadyClosedException` 都会把最初的根因带上。`writeBufferedOps`、`syncUpTo`、`readBytes` 的 catch 都调它。这样设计的原因是：一旦底层写失败，writer 状态已不可信，继续接受写入只会产生更混乱的数据；把根因附在后续每次失败上，让诊断信息始终指向第一次真正的错误。

## 一次操作里数据怎么变

跟踪一条记录从 `add` 到 fsync 的字节与偏移变化。

| 步 | 动作 | offset / 缓冲 | 锁 |
|---|---|---|---|
| 0 | 序列化完成 | `Serialized` 含 header + source + checksum | 无锁 |
| 1 | 进入 `addRecord` | `offset = totalOffset`，`totalOffset += length` | `synchronized(this)` |
| 2 | 追加后 | `buffer` 增大，`bufferedBytes` 更新 | `synchronized(this)` |
| 3 | 摘缓冲 | `buffer = null`，`bufferedBytes = 0` | `syncLock` + `writeLock` + `synchronized(this)` |
| 4 | 写 channel | `channel.position() == checkpointToSync.offset` | `writeLock` |
| 5 | fsync + 检查点 | `lastSyncedCheckpoint` 前进 | 锁外 fsync，`syncLock` 更新 |

### 偏移是怎么算出来的

一条记录的长度在 `Translog.Serialized.create` 里就算好了：`length = header.length() + (source == null ? 0 : source.length()) + 4`，其中 4 是尾部 CRC。`TranslogWriter.addRecord` 拿这个 length 既作为 `Location.size`，也用来推进 `totalOffset`。所以 `Location(generation, offset, size)` 三元组可以精确对应到文件里的一段字节——恢复期 `BaseTranslogReader.read(Location, rowIndex)` 就是靠它随机定位单条记录的。

### 缓冲摘取为何要放在锁内

`pollOpsToWrite()` 在 `synchronized(this)` 里把 `buffer` 引用交给局部变量、把字段置 null、`bufferedBytes` 归零。这一步必须在锁内做，因为写线程随时可能往 `buffer` 里追加字节；如果摘取与追加交错，摘走的对象会继续被写，写出去的字节数就会与 `getCheckpoint()` 记录的 `totalOffset` 不一致。摘完之后，写线程下次追加会懒创建一个新 buffer，两边互不干扰——这就是"摘取而非清空"的价值。

### 记录长度与 Location 的精确对应

`Translog.Serialized.create` 算出的 `length = header.length() + (source == null ? 0 : source.length()) + 4`，其中 4 是尾部 CRC。这个长度既是 `Location.size`，也是 `totalOffset` 的步进量。因此 `Location(generation, offset, size)` 是文件里一段字节的精确坐标——后续 `BaseTranslogReader.read(Location, rowIndex)` 就靠它随机定位单条操作，不必从头扫。对 batch 来说，一个物理记录虽然占一个 Location，但 `batch.getSeqNos()` 里可能有多个序号，`operationCounter` 按序号个数增加；恢复时 `TranslogSnapshot.nextOperation()` 遇到 batch 会 `explode()` 成多条 Operation 放进 `pendingExploded` 队列逐条吐出。物理记录数与逻辑操作数在这里第一次分离，但两者都通过同一个 offset 坐标系对齐。

### 序号不连续时的处理

写入路径本身不要求序号连续——副本可能因为网络重传而重复写同一序号，断言表会检查重复内容是否一致；主分片给失败文档补 `NoOp` 是为了避免恢复时出现空洞。真正"按序"体现在读路径：`TranslogSnapshot.next()` 从 `getFirstOperationOffset()`（即 header 大小）开始顺序扫，每条记录用 `readSize` 读长度、`checksummedStream` 做校验、`readRecord` 解出 `Record`，再通过 `seqNo <= trimmedAboveSeqNo` 判断是否跳过。扫到尾或达到 `totalOperations` 就结束。所以"按序号追加"不是要求物理顺序与序号顺序完全一致，而是靠每条记录自带 seqNo 让重放能对齐检查点。

## 关键取舍

### synchronized(this) + 可重入锁 vs. 单一大锁

writer 同时用 `synchronized(this)` 与 `ReleasableLock(writeLock)` 两把锁，而不是一把大锁包住所有操作。好处是写追加（`synchronized(this)`）与 fsync 准备（`writeLock` + `synchronized(this)`）可以分层：纯追加不需要阻塞在 `syncLock` 上。代价是锁序必须被所有路径严格遵守，漏一处就可能死锁——`closeIntoReader` 里那段长注释就是为了把这条纪律写进源码。

### 内存缓冲 vs. 直写 channel

用 `RecyclerBytesStreamOutput` 缓冲再批量刷盘，避免每条记录一次系统调用；缓冲池复用页，减少 GC 压力。代价是 `add` 成功不等于数据落盘，必须靠后续的 `ensureSynced` / `sync` 来兑现 durability，也让代码多了一条"按需刷写"的读路径。

### 断言表 vs. 无状态写入

`seenSequenceNumbers` 用内存换正确性验证：开发期抓出"同序号写不同内容"的严重 bug，并保留第一次写入的栈便于定位。代价是它只在断言开启时存在，生产环境不付这个成本——也就是说，重复序号的生产检测依赖上层的序号分配逻辑，writer 在生产里并不做冲突校验。

## 边界与常见误解

**误解一：以为 `TranslogWriter.add` 就把数据写进文件了。** 它只追加到内存 `buffer` 并推进 `totalOffset`，真正落盘在 `syncUpTo` 的 `writeAndReleaseOps` + `channel.force`。

**误解二：以为 batch 记录只算一条操作。** 它占一个物理 `Location`，但 `operationCounter` 按 `batch.getSeqNos().length` 增加，快照读取时用 `explode()` 还原成多行。

**误解三：以为关闭 writer 时可以先关 channel 再 sync。** `closeIntoReader` 严格按 `syncLock → writeLock → synchronized(this)` 加锁，先 `sync()` 刷完再关，否则会与并发 sync 死锁或丢数据。

**误解四：以为序号必须物理连续。** 写入不要求连续；重复序号靠断言表检查一致性，空洞靠 `NoOp` 填补，恢复靠每条记录自带的 seqNo 对齐。

**误解五：以为 `trimmedAboveSeqNo` 会出现在当前写文件里。** `getCheckpoint()` 恒设为 `UNASSIGNED_SEQ_NO`，裁剪只发生在只读 reader 的 `closeIntoTrimmedReader`。

**误解六：以为 fsync 在锁内做。** `channel.force(false)` 刻意放在同步块之外，让写线程能继续往新缓冲追加，只有检查点更新仍在 `syncLock` 内。

**误解七：以为 `operationListener.recordAdded` 在锁外回调。** 它在 `synchronized(this)` 块内、返回 Location 之前被调用，监听器的实现必须是非阻塞的，否则会拖慢整个写入临界区。

**误解八：以为 writer 的 `getCheckpoint()` 带裁剪上界。** 它恒把 `trimmedAboveSeqNo` 设为 `UNASSIGNED_SEQ_NO`；裁剪是把旧 reader 换成新 reader 时写入 `translog-{gen}.ckp` 的，与在线 writer 无关。

**误解九：以为 fast path 总能用上。** `writeIndexHeader` 先 `tryGetPageForWrite(FIXED_INDEX_HEADER_SIZE + uidLen + uidVIntLen)`，拿不到连续页就退回 slow path；fast path 还断言 `SERIALIZATION_FORMAT <= 127`，超过就得改成两字节 vInt。

**误解十：以为 `totalOffset` 只算已落盘字节。** 它包含内存缓冲里的字节——`sizeInBytes()` 返回 `totalOffset`，这正是 `getLastWriteLocation` 用 `current.sizeInBytes() - 1` 定位最后写入位置的原因。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/translog/TranslogWriter.java` | `addRecord` / `syncUpTo` / `seenSequenceNumbers` | 缓冲追加、双重检查同步、序号冲突断言 |
| `server/src/main/java/org/elasticsearch/index/translog/Translog.java` | `Serialized` / `Location` | 记录封装与偏移坐标 |
| `server/src/main/java/org/elasticsearch/index/translog/TranslogHeaderWriter.java` | `writeIndexHeader` / `FIXED_INDEX_HEADER_SIZE` | 定长头 fast path 与字段偏移 |
| `server/src/main/java/org/elasticsearch/index/translog/TranslogConfig.java` | `DEFAULT_BUFFER_SIZE` / `fsync` | 缓冲阈值与同步开关 |
| `server/src/main/java/org/elasticsearch/index/translog/BaseTranslogReader.java` | `getFirstOperationOffset` / `readRecord` | 快照读取的起点与记录解码 |
| `server/src/main/java/org/elasticsearch/index/seqno/SequenceNumbers.java` | `min` / `max` / `UNASSIGNED_SEQ_NO` | 序号范围更新与特殊值 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`TranslogWriter`、`TranslogHeaderWriter` 的源码出处。
- [Elasticsearch translog 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-translog.html)：缓冲、fsync 与 durability 说明。
- [Java ReentrantLock 文档](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/locks/ReentrantLock.html)：可重入锁与条件队列语义。

## 与主核 / AI 的关系

主核的 WAL 按 lsn 顺序追加、每条带 crc32，并用 `before` + `after` 双镜像支持撤销；ES 的 translog writer 用 `synchronized(this)` + 双重检查锁实现并发追加，用断言表替代生产期的冲突校验。五条工程启示：

1. **锁序写进注释。** 三把锁的偏序必须被所有路径遵守，`closeIntoReader` 的长注释就是活文档。
2. **昂贵操作移出临界区。** `channel.force` 放在同步块外，让后续写入不被 fsync 阻塞。
3. **摘取而非清空。** `pollOpsToWrite` 把 buffer 引用换成新的，读写两路互不干扰。
4. **断言只在开发期付费。** `seenSequenceNumbers` 抓重复序号 bug，生产环境不承载这份成本。
5. **每条记录自带坐标。** `Location(generation, offset, size)` 让随机读与顺序扫共用同一套布局。
