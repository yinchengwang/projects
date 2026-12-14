---
project: elasticsearch
feature: translog-recovery
title: TranslogReader 与恢复：重启后按序重放未提交操作
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/translog/TranslogSnapshot.java
    symbols: [TranslogSnapshot, next, nextOperation, readSize, checksummedStream, pendingExploded]
  - path: server/src/main/java/org/elasticsearch/index/translog/Translog.java
    symbols: [Translog, recoverFromFiles, readRecord, readRecordBody, newSnapshot, trimUnreferencedReaders]
  - path: server/src/main/java/org/elasticsearch/index/translog/MultiSnapshot.java
    symbols: [MultiSnapshot, SeqNoSet, getAndSet, overriddenOperations]
  - path: server/src/main/java/org/elasticsearch/index/translog/BaseTranslogReader.java
    symbols: [BaseTranslogReader, getFirstOperationOffset, readRecord]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [recoverFromTranslogInternal, newTranslogSnapshot, flushHoldingLock]
  - path: server/src/main/java/org/elasticsearch/index/shard/IndexShard.java
    symbols: [IndexShard, recoverFromTranslog, runTranslogRecovery]
---

# TranslogReader 与恢复：重启后按序重放未提交操作

## 先讲个场景

一个节点被 `kill -9` 强杀，机器重启后分片要重新加载。它打开的 Lucene 提交点还停留在上一次 flush 的时刻，而崩溃前最后一批写只存在于 translog 里——这些文档必须被找回来。恢复流程要做三件事：从磁盘上把散落的 `translog-{gen}.tlog` 文件按代找齐，从每个文件的头开始顺序读出操作，把这些操作重新喂回 engine，让内存状态追平崩溃前的那一刻，最后 flush 成一个新的提交点。

难点不在于"读文件"，而在于读出来的东西必须刚好是"提交点之后、且每个序号只保留最新一条"的那个集合。translog 是分代的，旧代里可能留有已被后来操作覆盖的序号；同一个序号可能在副本重传时写了多次；一批操作可能被打包成一条物理记录。如果不做去重、不跳过已提交部分、不展开 batch，重放就会要么漏数据、要么把旧值盖掉新值。`TranslogReader` / `TranslogSnapshot` / `MultiSnapshot` 这一组类，就是为"按序读、按类型分派、按序号去重"而设计的。理解它们，就理解了 ES 如何在崩溃后把分散的日志收敛成一份干净的重放序列。

<figure class="wiki-viz" data-viz="es-tlr-recovery-trace" data-kind="trace-path" data-title="恢复时从 translog 头扫到尾的轨迹"></figure>

## 一句话职责

`TranslogReader` 是不可变的单代日志读取器，`TranslogSnapshot` 从文件头顺序扫出操作，`MultiSnapshot` 跨多代按序号去重，恢复流程把它们交给 `TranslogRecoveryRunner` 重放未提交操作，并在完成后 flush 固化成新提交点。

## 机制是什么

### reader、snapshot、multi-snapshot 的三层分工

三层读取抽象各管一件事。`TranslogReader` 代表一个已关闭、不可变的 translog 文件：构造时从检查点固定 `length` 与 `totalOperations`，之后只读不改。`TranslogSnapshot` 是对单个 reader 的一次遍历：它持有 `position`、`readOperations`、`skippedOperations` 这些游标状态，调用 `next()` 顺序吐出操作。`MultiSnapshot` 把多个 `TranslogSnapshot` 组合起来，从最新代往最老代扫，用 `SeqNoSet` 保证同一序号只吐第一次遇到的那条（也就是最新代里的那条）。三层叠加，才把"一堆文件"收敛成"一条去重后的操作流"。

### 为什么要从新代往老代扫

`MultiSnapshot` 的构造器把 `index` 设成 `translogs.length - 1`，`next()` 里 `for (; index >= 0; index--)` 从最后一个数组元素往前遍历。结合 `Translog` 里 reader 列表"按 generation 顺序"排列的约定，这意味着先读最新代。为什么？因为同一序号在旧代和新代都可能出现（滚代前写了、滚代后因为重传又写了一次），先遇到新代的值就先把 `SeqNoSet` 的位标上，之后旧代的同序号就会被识别为"已被覆盖"而跳过（`overriddenOperations++`）。`TODO: Read translog forward in 9.0+` 的注释说明这是一个待优化点，当前实现刻意倒序以保证"最新值优先"。

### 校验和是读取的第一道门

`Translog.readRecord` 在读一条记录时，先 `readInt()` 拿长度，`opSize < 4` 直接抛 `TranslogCorruptedException`（长度至少要容下 4 字节 CRC）；然后 `resetDigest()`——注释强调"size is not part of the checksum"，长度前缀不参与校验。若输入流 `markSupported()`，先 `mark(opSize)`、`skip(opSize - 4)`、`verifyChecksum(in)`、`reset()`，即**在读记录体之前就先验尾部 CRC**，验不过立刻失败；不支持 mark 时（例如开启 LZ4 压缩跨网络发送 translog 的场景）只能读完再验。读记录体调用 `readRecordBody`，读完再 `verifyChecksum` 一次。EOF 被转成 `TruncatedTranslogException`——"reached premature end of file, translog is truncated"，把截断这种崩溃常见形态单独归类。

<figure class="wiki-viz" data-viz="es-tlr-replay-dispatch" data-kind="flow-chart" data-title="按记录类型分派重放的分支"></figure>

## 数据结构长什么样

### TranslogSnapshot 的游标字段

`TranslogSnapshot` 继承 `BaseTranslogReader`，自己维护：`totalOperations`（从 reader 固定下来的操作数）、`checkpoint`、`length`、`position`（当前读取偏移）、`skippedOperations`、`readOperations`、一个 1024 字节的 `reusableBuffer`、一个可复用的 `BufferedChecksumStreamInput reuse`，以及一个 `Deque<Translog.Operation> pendingExploded`（缓存 batch 展开出的操作）。构造器把 `position` 设为 `reader.getFirstOperationOffset()`——这个值就是 `header.sizeInBytes()`，即跳过文件头、从第一条记录开始。`reusableBuffer` 复用避免每条记录分配新 buffer，`reuse` 复用校验流，`pendingExploded` 让 batch 的展开结果跨多次 `next()` 调用逐条吐出。

### 五种记录类型的分派

`Translog.Record.Type` 定义了五种字节标签：`CREATE(1)`（废弃）、`INDEX(2)`、`DELETE(3)`、`NO_OP(4)`、`BATCH(5)`。`readRecordBody` 读一个类型字节后 switch：`CREATE` 与 `INDEX` 都读成 `Index.readFrom`（create 的反序列化与 index 一致），`DELETE` 读成 `Delete.readFrom`，`NO_OP` 直接 `new NoOp(input)`，`BATCH` 读成 `IndexOperationBatch.TranslogRecord.readFrom`。这些类型在重放路径上最终都会变成 `Engine.Index` / `Engine.Delete` / `Engine.NoOp` 操作，由 `runTranslogRecovery` 以 `LOCAL_TRANSLOG_RECOVERY` origin 喂给 engine。

### MultiSnapshot 的 SeqNoSet 去重结构

`SeqNoSet` 内部是一个 `Map<Long, CountedBitSet>`，把序号按 `value / 1024` 分桶（`BIT_SET_SIZE = 1024`），每桶一个 `CountedBitSet`。`getAndSet(value)` 先算 key，取或建 bitset，用 `value % 1024` 作位下标，返回设置前的 `wasOn`——"返回 true 表示以前见过"。`MultiSnapshot.next()` 里，若 `op.seqNo() == UNASSIGNED_SEQ_NO` 或 `seenSeqNo.getAndSet(...) == false`（首次出现），就返回这条；否则 `overriddenOperations++` 并继续。`skippedOperations()` 把各 snapshot 跳过数加上 `overriddenOperations`，让恢复进度统计同时反映"裁剪跳过"与"被覆盖跳过"两种来源。

### 检查点里的裁剪上界

`Checkpoint` 有八个字段，其中 `trimmedAboveSeqNo` 是关键：所有序号大于它的操作都应被忽略。`TranslogSnapshot.next()` 的判断是 `operation.seqNo() <= checkpoint.trimmedAboveSeqNo || checkpoint.trimmedAboveSeqNo == UNASSIGNED_SEQ_NO` 才返回，否则 `skippedOperations++`。`UNASSIGNED_SEQ_NO = -2` 表示不裁剪。`closeIntoTrimmedReader` 会把一个旧 reader 换成带新 `trimmedAboveSeqNo` 的新 reader，把"裁剪"表达成不可变对象的替换，而不是就地修改。

### 读取基类的三个保护

`BaseTranslogReader` 提供了扫描路径共用的三个方法，每一个都带一层保护。`readSize(reusableBuffer, position)` 先 `readBytes` 读 4 字节长度，再加回 4（长度整数本身不计入记录的 size），得到 `size`；随后用 `maxSize = sizeInBytes() - position` 做上界校验——若 `size < 0 || size > maxSize`，抛 `TranslogCorruptedException("operation size is corrupted must be [0..maxSize] but was: size")`。这一句把"长度字段被写坏"的情况在读第一条时就挡住，后续不会按错误偏移继续扫。`checksummedStream` 则负责 buffer 复用：若 1024 字节的 `reusableBuffer` 容得下 `opSize` 就直接用它，否则临时 `ByteBuffer.allocate(opSize)`，再把 `reuse` 传进 `BufferedChecksumStreamInput` 复用校验流对象。`readRecord` 在 `Translog.readRecord` 解出记录后又补了一道任期校验——若 `record.primaryTerm() > getPrimaryTerm()` 且文件头任期不是 `UNASSIGNED_PRIMARY_TERM`，抛 `TranslogCorruptedException("operation's term is newer than translog header term")`。这三道保护让"长度损坏、内存膨胀、任期倒灌"三类问题都在读取基类里被集中拦截。

### SeqNoFilterSnapshot 的外层窗口过滤

`Translog.newSnapshot(fromSeqNo, toSeqNo)` 并不把窗口下推到每一代 reader 的扫描循环里，而是先在 `readLock` 下挑出与窗口相交的 reader（`reader.getCheckpoint().minSeqNo <= toSeqNo && fromSeqNo <= reader.getCheckpoint().maxEffectiveSeqNo()`），用 `BaseTranslogReader::newSnapshot` 各开一个 snapshot，交给 `MultiSnapshot` 去重，最后整个包进 `SeqNoFilterSnapshot`。后者是一个装饰器：`next()` 从 delegate 取操作，只有 `fromSeqNo <= op.seqNo() && op.seqNo() <= toSeqNo` 才返回，否则 `filteredOpsCount++`；`skippedOperations()` 把 `filteredOpsCount` 与 delegate 的跳过数相加。也就是说，"恢复窗口"是套在去重之后的一层独立过滤——去重先保证每个序号只剩最新值，窗口再裁掉 `[lc+1, gcp]` 之外的部分。这样分层的好处是：范围过滤与去重互不耦合，`newSnapshot()` 无参版本直接给 `(0, Long.MAX_VALUE)` 就退化为全量快照。

### 恢复起点：本地检查点

`InternalEngine.recoverFromTranslogInternal` 先取 `localCheckpoint = getProcessedLocalCheckpoint()`，只有 `localCheckpoint < recoverUpToSeqNo` 才开快照；`newTranslogSnapshot(localCheckpoint + 1, recoverUpToSeqNo)`——从本地检查点下一条开始。为什么要 +1？因为序号 ≤ localCheckpoint 的操作已经在提交点里了，重放它们只会重复。恢复上界 `recoverUpToSeqNo` 通常是 globalCheckpoint，保证只重放到所有副本都确认的进度。这个"下界 +1、上界 globalCheckpoint"的窗口，是恢复既不漏也不重的核心。

<figure class="wiki-viz" data-viz="es-tlr-replay-state" data-kind="state-diff" data-title="重放前后内存索引的状态"></figure>

## 怎么实现的

### 第一步：构造 Translog 时先恢复文件列表

`Translog` 的构造器不是从零建空日志，而是先看磁盘。`readCheckpoint(location)` 读出当前检查点，拿到 generation；`recoverFromFiles(checkpoint)` 在 `writeLock` 下从 `checkpoint.generation` 倒序走到 `minTranslogGeneration`，逐代打开 reader。倒序的注释写明是为了"validate the translog uuid before we start traversing the translog based on the generation id we found in the lucene commit"，这样如果找错了 translog，错误信息更清楚。每一代的检查点来源不同：当前代用内存里的 checkpoint，旧代用 `Checkpoint.read(translog-{gen}.ckp)` 这个已 fsync 的副本。

### 第二步：逐代校验 UUID、任期与连续性

`openReader` 内部走 `TranslogReader.open`，它先 `TranslogHeader.read(translogUUID, path, channel)` 校验文件头里的 UUID 与传入值一致——这就是 `TRANSLOG_UUID_KEY` 绑定机制的落地，防止把别的分片的日志误读进来。若文件不存在，抛 `TranslogCorruptedException`，信息里带"translog ids must be consecutive"，强调代号必须连续。构造时还断言 `reader.getPrimaryTerm() <= primaryTermSupplier.getAsLong()`，注释"Primary terms go backwards"——若旧文件头的任期比当前还大，说明状态错乱。读完倒序列表后 `Collections.reverse(foundTranslogs)` 把它转正（老代在前、新代在后），再清掉 `minGenerationToRecoverFrom - 1` 那个可能残留的孤立文件。

### 第三步：构造新 writer 接后续写

文件列表恢复完后，`current = createWriter(checkpoint.generation + 1, ...)` 开一个比检查点大一的全新代来接后续写。这里有个精心处理的异常分支：构造器先检查 `translog-{gen+1}.tlog` 是否已存在、`translog-{gen}.ckp` 是否已复制——若存在，说明上次在"建了新 writer 但没来得及把新代写进检查点"的瞬间崩了，此时那个新文件只含 header，删掉它并打警告，注释还贴心地链到当年的 discuss 帖子。构造器还用 `success` 标志保证：若创建 writer 失败，把所有已打开的 reader 一起 `closeWhileHandlingException`，否则会泄漏一堆文件句柄。

### 第四步：单个 snapshot 的顺序扫描

`TranslogSnapshot.next()` 的主体是一个 `while (readOperations < totalOperations)` 循环，每次调 `nextOperation()`。`nextOperation()` 先从 `pendingExploded` 队列取一个待吐的 batch 展开操作（若有就 `readOperations++` 直接返回）；否则用 `readSize(reusableBuffer, position)` 读长度、`checksummedStream(...)` 建校验流、`readRecord(reuse)` 解出 Record，然后 `position += opSize`。若 Record 是普通 Operation，`readOperations++` 返回；若是 batch，`batch.explode()` 展开成多条塞进 `pendingExploded`，本次返回 null，下一轮循环再逐条吐出。`readOperations` 因此统计的是**逻辑操作数**——一个 batch 虽占一个物理位置，却贡献多行，这也和 writer 侧 `operationCounter += seqNos.length` 对得上。

### 第五步：裁剪判定与跳过计数

`next()` 拿到 operation 后并不直接返回，而是先看它的 seqNo 是否越过 `trimmedAboveSeqNo`。若 `trimmedAboveSeqNo == UNASSIGNED_SEQ_NO`（不裁剪）或 `seqNo <= trimmedAboveSeqNo`，返回这条；否则 `skippedOperations++` 继续循环。这层过滤让"被裁剪操作"在读路径上被静默丢弃，而不是抛错——那些操作往往是因为派主切换、旧任期数据不再需要而被 `trimOperations` 标注的。循环结束时 `reuse = null` 释放那块可能很大的校验流 buffer，注释说明"it may be large and is no longer needed"。

### 第六步：跨代去重收敛成唯一序列

`MultiSnapshot.next()` 的循环从最新代往老代走。对每代，内层 `while ((op = current.next()) != null)` 逐条取：若 `op.seqNo()` 是 `UNASSIGNED_SEQ_NO`，或 `seenSeqNo.getAndSet(op.seqNo()) == false`（首次见），返回这条；否则 `overriddenOperations++`。这里体现了两个设计点：一是无序号的操作永远放行（它们不参与去重）；二是"先到先得"——因为从新代往老代扫，先到的就是最新值，旧代里的同序号被视为被覆盖。`SeqNoSet` 用 `CountedBitSet` 分桶，用位运算代替 HashSet，在空间上更紧凑——恢复期可能面对百万级序号，这种细节能省下可观内存。

### 第七步：engine 侧的恢复窗口与重放执行

`InternalEngine.recoverFromTranslogInternal` 用 `localCheckpoint` 与 `recoverUpToSeqNo` 框定窗口，`newTranslogSnapshot(localCheckpoint + 1, recoverUpToSeqNo)` 打开快照，`translogRecoveryRunner.run(this, snapshot)` 逐条重放。上层 `IndexShard` 传入的 runner 用 `Engine.Operation.Origin.LOCAL_TRANSLOG_RECOVERY` 作为 origin 调 `runTranslogRecovery`，并在 `recoveryState.getTranslog()` 上累计 `totalLocal` 与 `incrementRecoveredOperations` 更新进度。关键点：重放操作的 origin 带 `isFromTranslog() == true`，于是 `InternalEngine.index` 里 `if (origin().isFromTranslog() == false)` 的分支不再成立——重放不会再次写 translog，避免无限自我复制。这是恢复路径与正常写路径共用一个 engine 却不打架的根本原因。

### 第八步：重放完成后 flush 固化提交点

重放结束并不等于恢复结束。`recoverFromTranslogInternal` 接着 `pendingTranslogRecovery.set(false)`（注释"we are good - now we can commit"），然后 `flush(false, true, flushListener)`——第二个参数 true 表示 waitIfOngoing。flush 完成后回调里 `translog.trimUnreferencedReaders()` 回收不再被引用（已被新提交点覆盖）的旧 reader。为什么要 flush？因为重放出来的文档还在 IndexWriter 内存里，只有 flush 才把它们固化成 Lucene 提交点，让这份恢复状态在下次崩溃后依然存在。代码还特意用 `SubscribableListener` 处理 flush 可能异步完成的情况——若异步，要 fork 回 generic 线程继续恢复，避免监听器在错误线程上执行。若 `opsRecovered == 0` 但仍有旧 translog，注释指出这通常意味着那些文件损坏或长度为 0，但仍旧走 flush 路径以统一处理。

### 第九步：peer recovery 复用同一套重放

恢复不只在本地启动时发生。peer recovery（副本从主分片补齐）也用 `IndexShard` 里另一个 `translogRecoveryRunner`，以 `Long.MAX_VALUE` 为上界调 `recoverFromTranslog`——因为副本要追平到主分片的最新状态，不受 globalCheckpoint 限制。两段恢复逻辑共用 `newTranslogSnapshot` 与 `TranslogSnapshot` 的扫描骨架，差别只在窗口上界与 origin。这种"同一读取骨架、不同驱动参数"的设计，让本地崩溃恢复与副本追平共享一套经过验证的读取路径，而不是维护两份实现。

### 第十步：截断与损坏的失败语义

读路径上有两类失败需要区分。`Translog.readRecord` 把 EOF 转成 `TruncatedTranslogException`——这是崩溃时最后一条记录写了一半的典型结果，语义是"日志尾部被截断"，通常可以接受（那条未完成的写本来就不该被确认）。而 `verifyChecksum` 失败抛 `TranslogCorruptedException`——校验和不匹配意味着中间某条记录坏了，比尾部截断严重得多，通常要人工介入。`TranslogReader.readBytes` 里位置越过 `length` 或早于首条记录偏移，分别抛 `EOFException` 与 `IOException`；`TranslogSnapshot.readBytes` 则把 `EOFException` 包成 `TranslogCorruptedException("translog truncated")`。这种分级让恢复逻辑能对不同损坏采取不同策略。

## 一次操作里数据怎么变

跟踪一次本地恢复，看操作集合从磁盘文件到内存索引的收敛过程。

| 步 | 输入 | 输出 | 关键不变量 |
|---|---|---|---|
| 0 | 磁盘上的多代 `.tlog` | 按代排序的 reader 列表 | UUID 一致、代号连续 |
| 1 | 检查点 + localCheckpoint | 快照窗口 `(lc+1, gcp]` | 不重放已提交的操作 |
| 2 | 多代快照 | 去重后的操作流 | 同序号只留最新值 |
| 3 | 操作流 | engine 内文档状态 | 重放不写回 translog |
| 4 | 内存状态 | 新 Lucene 提交点 | flush 后状态持久化 |

### 操作集合的三次收敛

第一次收敛在"文件 → reader 列表"：从散落的、可能含孤立文件的目录，收敛成一组 UUID 一致、代号连续的不可变 reader。第二次收敛在"reader 列表 → 去重操作流"：从每代各自的全量记录，`MultiSnapshot` 按序号去重、`TranslogSnapshot` 按裁剪上界过滤，收敛成一条每个序号只出现一次、且是最新值的流。第三次收敛在"操作流 → 提交点"：engine 把每条操作重放到内存，flush 把这份状态固化。每一步都把"大而有冗余"的输入变成"小而精确"的输出，这正是恢复能既快又准的原因。

### 重放为什么不写回日志

重放操作的 origin 是 `LOCAL_TRANSLOG_RECOVERY`，`isFromTranslog()` 返回 true。正常写路径里 `if (index.origin().isFromTranslog() == false) { translog.add(...) }` 这个条件因此不成立，重放只改 engine 内存与版本表，不会再往 translog 追加。试想若没有这道判断：每条重放又被写进新代，下次恢复又读到它们，系统会陷入无限重放。这道 origin 判断是"读取"与"写入"两条路径能共用一个 engine 的枢纽。

### globalCheckpoint 作为恢复上界

为什么恢复上界是 globalCheckpoint 而不是最新序号？因为 globalCheckpoint 表示"所有 in-sync 副本都已持久化的最大序号"，序号大于它的操作可能只存在于主分片、尚未在副本落地。本地恢复只承诺把已确认的状态恢复出来，追平到 gcp 即可；更靠后的操作由后续的 peer recovery 或主分片重发补齐。上界用 `Long.MAX_VALUE` 的 peer recovery 场景，则是因为那里要无条件追平主分片——两种场景的差别，正好映出"本地恢复"与"副本追平"的不同承诺。

## 关键取舍

### 倒序扫描 + 位图去重 vs. 正序 + 覆盖

`MultiSnapshot` 选择从新代往老代倒序扫、用 `SeqNoSet` 记录已见序号，换取"先到即最新"的去重语义，无需二次比较版本。代价是读取顺序与物理写入顺序相反，且 `TODO: Read translog forward in 9.0+` 表明这是已知的、等待重构的点。位图分桶（`CountedBitSet` + 1024 分桶）在空间上比通用 HashSet 更省，但只支持非负序号，故 `UNASSIGNED_SEQ_NO` 要单独放行。

### 校验先验 vs. 读完再验

能 mark 的流先 `mark → skip → verifyChecksum → reset`，在读记录体之前先验尾部 CRC，坏记录不会被反序列化，错误信息更干净。代价是要求流支持 mark；跨网络 LZ4 压缩传输时不支持，只能退化成读完再验。代码用 `markSupported()` 把两种路径统一在一处，而不是分成两套 API。

### 截断可容忍 vs. 损坏需介入

把 EOF 单独归类为 `TruncatedTranslogException`，把校验和不匹配归类为 `TranslogCorruptedException`，是对"崩溃常见尾部截断"与"中间数据损坏"的区分。前者往往可以安全忽略尾部半条记录，后者则意味着日志不可信。这种分级让运维与自动化处理能各取所需。

## 边界与常见误解

**误解一：以为恢复从文件第一条记录开始重放。** 实际从 `localCheckpoint + 1` 开始，序号 ≤ localCheckpoint 的操作已在提交点里，跳过了。

**误解二：以为 reader 是可变的。** `TranslogReader` 不可变；`closeIntoTrimmedReader` 是关掉旧 reader、用新 `Checkpoint` 造一个新的，不是就地改字段。

**误解三：以为多代快照按代号升序扫。** `MultiSnapshot` 从最新代往老代倒序扫，先遇到的同序号是最新值，旧代的被 `overriddenOperations` 跳过。

**误解四：以为 batch 记录只贡献一条操作数。** 一条 batch 物理记录占一个 Location，但 `explode()` 展开成多条，`totalOperations` / `readOperations` 按逻辑行数计。

**误解五：以为重放会把操作再写一遍 translog。** origin 是 `LOCAL_TRANSLOG_RECOVERY`，`isFromTranslog() == true`，写回分支被跳过，避免无限自我复制。

**误解六：以为重放完就恢复结束。** 还必须 flush 把内存状态固化成新提交点，否则下次崩溃又得重放一遍；`trimUnreferencedReaders` 随后回收旧代。

**误解七：以为校验和包含长度前缀。** `readRecord` 显式 `resetDigest()`，注释写明"size is not part of the checksum"。

**误解八：以为截断和损坏是同一种错误。** EOF → `TruncatedTranslogException`（可容忍尾部半条），校验失败 → `TranslogCorruptedException`（数据不可信）。

**误解九：以为 peer recovery 也用 globalCheckpoint 当上界。** 它用 `Long.MAX_VALUE` 无条件追平主分片，与本地恢复的窗口不同。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/translog/TranslogSnapshot.java` | `next` / `nextOperation` / `pendingExploded` | 单代顺序扫描、batch 展开与裁剪过滤 |
| `server/src/main/java/org/elasticsearch/index/translog/Translog.java` | `recoverFromFiles` / `readRecord` | 多代文件恢复与校验和验证 |
| `server/src/main/java/org/elasticsearch/index/translog/MultiSnapshot.java` | `SeqNoSet` / `getAndSet` | 跨代按序号去重 |
| `server/src/main/java/org/elasticsearch/index/translog/BaseTranslogReader.java` | `getFirstOperationOffset` | 扫描起点（跳过文件头） |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `recoverFromTranslogInternal` | 恢复窗口、重放驱动与收尾 flush |
| `server/src/main/java/org/elasticsearch/index/shard/IndexShard.java` | `runTranslogRecovery` | 重放 origin 与进度统计 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`TranslogReader`、`TranslogSnapshot`、`MultiSnapshot` 的源码出处。
- [Elasticsearch 索引模块 translog 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-translog.html)：恢复与 durability 语义。
- [Elasticsearch 分片恢复文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/recovery.html)：本地恢复与 peer recovery 流程。

## 与主核 / AI 的关系

主核的 WAL 恢复用 `before` / `after` 双镜像做前滚 + 回滚，并按 xid 显式区分 `WAL_ABORT` 与 `WAL_ABORT_DONE`；ES 的 translog 恢复只做前滚，靠 origin 标记防止自我重放、靠序号去重收敛重复。五条工程启示：

1. **不可变快照 + 游标。** reader 一旦构造就不变，遍历状态放在 snapshot 的游标里——同一份数据可并行开多个快照互不干扰。
2. **去重先到先得。** 从最新代往老代扫、位图记录已见序号——无需版本二次比较就能保证"最新值优先"。
3. **校验先验、错误分级。** 验 CRC 先于反序列化，截断与损坏分开归类——让不同损坏有不同处理策略。
4. **同一骨架、不同参数。** 本地恢复与 peer recovery 共用读取路径，只换窗口上界——减少重复实现带来的分叉。
5. **读路径要标明来源。** origin 标记让"重放"与"新写"共用 engine 却不互相污染——可追溯的来源是幂等的前提。
