---
project: opensearch
feature: translog-reader-recovery
title: TranslogReader 与恢复：从头部扫描到按类型重放
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/translog/TranslogReader.java
    symbols: [TranslogReader, open, readBytes, getMinSeqNo, getMaxSeqNo, closeIntoTrimmedReader]
  - path: server/src/main/java/org/opensearch/index/translog/BaseTranslogReader.java
    symbols: [getFirstOperationOffset, readSize, checksummedStream, read]
  - path: server/src/main/java/org/opensearch/index/translog/TranslogSnapshot.java
    symbols: [TranslogSnapshot, next, readOperation, skippedOperations]
  - path: server/src/main/java/org/opensearch/index/translog/MultiSnapshot.java
    symbols: [MultiSnapshot, next, overriddenOperations]
  - path: server/src/main/java/org/opensearch/index/translog/TranslogHeader.java
    symbols: [TranslogHeader, read, getPrimaryTerm, sizeInBytes]
  - path: server/src/main/java/org/opensearch/index/translog/Translog.java
    symbols: [newSnapshot, SeqNoFilterSnapshot, readOperation, rollGeneration]
  - path: server/src/main/java/org/opensearch/index/shard/IndexShard.java
    symbols: [runTranslogRecovery, applyTranslogOperation, recoverLocallyUpToGlobalCheckpoint]
  - path: server/src/main/java/org/opensearch/index/translog/InternalTranslogManager.java
    symbols: [recoverFromTranslog, pendingTranslogRecovery]
---

# TranslogReader 与恢复：从头部扫描到按类型重放

## 先讲个场景

一台节点重启，分片重新打开。Lucene 从最后一次提交点恢复出一份"稍旧"的索引——提交点之后那些已确认的写不在里面。接下来要做的事，就是打开这个分片的 translog，找到提交点之后的那些操作，重新执行一遍，把索引补到崩溃前的状态。这条路径上的主角不是写入时的 `TranslogWriter`，而是只读的 `TranslogReader`：它把一个已完成（或至少已封存）的 translog 代包装成可随机读取的对象，再由 `TranslogSnapshot` 从头到尾逐条扫出操作，最后交给 `IndexShard.runTranslogRecovery` 按类型重放。

理解这条路径要抓住一个关键区别：writer 负责"按到达顺序追加"，reader 负责"按磁盘上的帧顺序读出"。两者的顺序其实是一回事——因为 writer 用一把锁把偏移分配与帧拷贝绑在一起，磁盘上的物理顺序就等于写入顺序。但恢复不是简单地"从文件第 0 字节读到尾"，它要跨多个代、跳过已被裁剪的操作、校验 UUID 与校验和、过滤序号区间，再对每条操作做类型分派。这一页就把"从 translog 头扫到尾的轨迹"和"按记录类型分派重放"这两件事讲透。

<figure class="wiki-viz" data-viz="opensearch-tlog-reader-scan-trace" data-kind="trace-path" data-title="恢复时从 translog 头扫到尾的读取轨迹"></figure>

## 一句话职责

把封存的 translog 代包装成只读 reader，跨代串成快照按序读出操作，校验帧完整性后按类型分派重放到引擎，把未提交的写补回内存索引。

## 机制是什么

### Reader 是 immutable 的，Writer 才是可写的

`TranslogReader` 的类注释只有一句：an immutable translog file reader。它在构造时就把文件的有效长度锁死为 `checkpoint.offset`，把操作数锁死为 `checkpoint.numOps`——也就是说"这个代里有多少条可读的帧"在打开那一刻就定了，之后不会变。`TranslogWriter` 追加的新字节只发生在当前代，而 reader 服务于已经 roll 走的旧代或刚重启时刚打开的当前代。`rollGeneration()` 做的正是"关掉 writer、转成 reader、建新 writer"的接力——转移之后旧文件不再追加，reader 的 immutable 假设才成立。

### 头部的 UUID 与 primary term 是两道身份门

每个 `.tlog` 文件开头都有一段 `TranslogHeader`，它的 `CURRENT_VERSION` 是 3（`VERSION_PRIMARY_TERM`），字段包含 UUID 与当时的 primary term。`TranslogReader.open` 第一件事就是 `TranslogHeader.read(translogUUID, path, channel)`：先做校验和校验，再比对 UUID——注释写明"verify UUID only after checksum, to ensure that UUID is not corrupted"，不匹配就抛 `TranslogCorruptedException`，消息里点明"this translog file belongs to a different translog"。这道门防止把别的分片的日志重放到当前索引。`getPrimaryTerm()` 则让读侧知道这一代允许的最大主项，与写侧 `Translog.add` 的 term 闸门对称。头部大小 `sizeInBytes()` 由 codec 头、UUID 长度、primary term（8 字节）与校验和（4 字节）算出，它正好是第一条操作的起始偏移——`BaseTranslogReader.getFirstOperationOffset()` 直接返回 `header.sizeInBytes()`。

### 帧读取：长度前缀、校验流、类型分派

`TranslogSnapshot.readOperation()` 是单条读取的核心。`readSize(reusableBuffer, position)` 从当前位置读 4 字节整数，加 4 得到整帧长度，并检查范围——越界抛 `TranslogCorruptedException`，消息带上合法上界。`checksummedStream` 用这个长度建 `BufferedChecksumStreamInput`（缓冲够大就复用，否则重新分配），`read(inStream)` 调 `Translog.readOperation(inStream)`：`Operation.Type.fromId(input.readByte())` 读一个字节判类型，再分派给 `Index`、`Delete` 或 `NoOp` 的构造器反序列化。读完 `position += opSize`、`readOperations++`。校验和在读操作体时由 `BufferedChecksumStreamInput` 校验，损坏的帧在读的时候就会暴露，不会静默变成一条错误操作。

### 快照的三层结构

`Translog.newSnapshot(from, to)` 不是返回一个 reader，而是三层组合：对每个相关 reader（含当前 writer）调 `newSnapshot()` 得到 `TranslogSnapshot`；用 `MultiSnapshot` 把这些单代快照串成一条按代顺序的流；再套 `SeqNoFilterSnapshot` 做序号区间过滤。`MultiSnapshot` 内部有 `SeqNoSet seenSeqNo`，读到重复 seqNo 的操作会跳过并累加 `overriddenOperations`——因为同一序号的新操作会覆盖旧操作，重放时只该保留最新那一条。`SeqNoFilterSnapshot.next()` 循环取操作，只返回落在 `[fromSeqNo, toSeqNo]` 内的，区间外的累加 `filteredOpsCount`；若 `requiredFullRange` 为真而实际条数不等于区间长度，就抛 `MissingHistoryOperationsException`。这三层把"跨代连续读 + 去重 + 区间完整性"一次做完。

### 重放窗口为什么有上下界

`InternalTranslogManager.recoverFromTranslogInternal` 只在 `localCheckpoint < recoverUpToSeqNo` 时开快照，范围是 `(localCheckpoint, recoverUpToSeqNo]`。`localCheckpoint` 及之前的操作已经在 Lucene 提交点里或已处理过，不必重放；`recoverUpToSeqNo` 通常是 globalCheckpoint，意思是"只补到集群已确认的最大序号"。窗口非空时 `translogRecoveryRunner.run(snapshot)` 执行重放；相等则 `opsRecovered = 0`。恢复成功后才把 `pendingTranslogRecovery` 置 false、调 `onAfterTranslogRecovery()`，允许后续 flush。失败则 listener 的 `onFailure` 被调用，标志重新置 true——宁可不提交，也不带着半恢复状态继续。

<figure class="wiki-viz" data-viz="opensearch-tlog-reader-replay-branch" data-kind="flow-chart" data-title="按记录类型分派重放的分支与结果处理"></figure>

## 数据结构长什么样

### TranslogReader 的关键字段

| 字段 | 作用 |
|---|---|
| `length` | 文件有效长度，取 `checkpoint.offset`；footer 可能在其后，但读取不能越界 |
| `totalOperations` | 本代操作数，取 `checkpoint.numOps`，决定快照能读多少条 |
| `checkpoint` | 本代的同步快照，含 minSeqNo / maxSeqNo / trimmedAboveSeqNo |
| `translogChecksum` | 整文件校验和（writer 转 reader 时可知），远端上传校验 |
| `translogContentChecksum` | 内容校验和（header + operations），来自 `TranslogFooter` |
| `header` | 文件头，含 UUID 与 primary term |

### TranslogSnapshot 的游标状态

`TranslogSnapshot` 持有 `position`（初始为 `getFirstOperationOffset()`）、`readOperations`（已读条数）、`skippedOperations`（因裁剪线跳过的条数）、`reusableBuffer`（1024 字节）与可复用的 `BufferedChecksumStreamInput`。每读一条推进 `position += opSize`，到达 `totalOperations` 就返回 null。可复用缓冲让逐条扫描不用反复分配——恢复可能扫几十万条操作，这点很关键。

### 操作类型的四值枚举

`Operation.Type` 有四个值：`CREATE(1)`（已废弃，读取时与 INDEX 共用 `Index` 解析）、`INDEX(2)`、`DELETE(3)`、`NO_OP(4)`。`fromId(byte)` 把字节映射回枚举，未知字节抛 `IllegalArgumentException`。每条操作都实现 `seqNo()`、`primaryTerm()`、`opType()`、`estimateSize()`、`getSource()`。重放分派正是靠 `opType()` 这个枚举做的 switch——类型字节是"一条帧到底是什么"的唯一权威来源，不靠操作体里的其它字段猜测。

### Checkpoint 里与恢复直接相关的字段

`Checkpoint` 不止记 offset 与 numOps。`minSeqNo` / `maxSeqNo` 框定本代覆盖的序号区间——`Translog.newSnapshot` 用 `reader.getCheckpoint().minSeqNo <= toSeqNo && fromSeqNo <= reader.getCheckpoint().maxEffectiveSeqNo()` 判断某个 reader 是否与窗口相交，不相交的整代直接被排除，不用逐帧读。`trimmedAboveSeqNo` 是逻辑裁剪线，`globalCheckpoint` 记全局确认进度，`minTranslogGeneration` 记最早还被引用的代。这些字段共同决定"恢复要读哪些代、每代读多少、哪些帧要跳过"——reader 打开时把它们一次性拍进 `TranslogReader.checkpoint`，之后不再变化。可以说 checkpoint 就是恢复的目录：先读目录定范围，再按范围扫帧。

### Footer 与两类校验和

`TranslogReader` 除了 `translogChecksum`（整文件校验和，只有 writer 转 reader 时才知道），还有 `translogContentChecksum`——它来自 `TranslogFooter.readChecksum(channel, checkpoint.offset)`，覆盖 header + operations，不含 footer 本身。`TranslogFooter` 在当前代被 roll 关闭时追加，远端 translog 上传后用它核对代的内容；本地节点重新打开时也读它，让持有该代的节点无需重新下载就能确认内容一致。注意 footer 位于 `checkpoint.offset` 之后，而 `TranslogReader.readBytes` 明确禁止读到 offset 之外——所以恢复扫描与 footer 读取是两条互不干扰的路径：扫描只看操作区，footer 由 `TranslogFooter.readChecksum` 单独按 offset 定位读取。

### 重放前后索引状态

重放不改 translog 本身——reader 是只读的。它改变的是内存索引：`INDEX` 把文档重新写进 Lucene，`DELETE` 重新标记删除，`NO_OP` 在序号空间里占一个已处理的位置。重放期间 `origin` 是 `LOCAL_TRANSLOG_RECOVERY`，引擎据此跳过二次写 translog。三种操作叠加的结果，是把提交点之后的变更补进内存索引，使本地检查点追上 `recoverUpToSeqNo`。

## 怎么实现的

### 打开 reader：从 checkpoint 到校验头

恢复的第一步不是直接读文件，而是确定"从哪里恢复"。`Translog.recoverFromFiles(checkpoint)` 从最新 checkpoint 的 generation 开始，往回退到 `checkpoint.minTranslogGeneration`，对每个代读它的 checkpoint（当前代用全局 `translog.ckp`，旧代用各自的 `translog-<gen>.ckp`），再 `openReader(path, checkpoint)`。这个方法断言文件名解析出的代号与 checkpoint.generation 一致，然后 `TranslogReader.open(channel, path, checkpoint, translogUUID)`。Reader 在构造时把 `length = checkpoint.offset`、`totalOperations = checkpoint.numOps` 固定下来——这两个数字来自 writer 在 fsync 时写下的 checkpoint，所以"读多少"完全由持久化时的进度决定，不由文件实际的物理长度决定（文件末尾可能有 footer 或未同步字节）。`TranslogFooter.readChecksum(channel, checkpoint.offset)` 在 offset 之后读 footer 里的内容校验和，供远端 translog 元数据核对。

### 从头部到尾部的逐帧推进

`TranslogSnapshot` 把 reader 包装成游标。起点是 `reader.getFirstOperationOffset()`——即 header 的大小，也就是第一帧的长度前缀所在位置。`next()` 在 `readOperations < totalOperations` 时循环：`readSize` 读长度、`checksummedStream` 建校验流、`read` 反序列化、`position += opSize`。这条轨迹严格沿文件物理布局前进，每帧正好跳到下一帧的开头。`readBytes` 有三道边界检查：位置 ≥ length 抛 EOFException（"past EOF"），position + remaining > length 也抛 EOF（防止读到 footer 或未同步区），position < getFirstOperationOffset() 抛 IOException（防止读进头部）。三道检查合起来保证游标永远在"操作区"内移动，不会误读 header 或文件尾。

### trimmedAboveSeqNo：逻辑裁剪不搬字节

translog 的裁剪是"逻辑"的：不重写文件，只在 checkpoint 里记一条 `trimmedAboveSeqNo` 线。`TranslogSnapshot.next()` 读到一条操作后判断：若 `operation.seqNo() <= checkpoint.trimmedAboveSeqNo`，或者裁剪线本身是 `UNASSIGNED_SEQ_NO`（表示没裁剪），就返回这条；否则 `skippedOperations++` 跳过它继续读。`closeIntoTrimmedReader` 在真要裁剪时写一份新的 `translog-<gen>.ckp`，把新的裁剪线持久化，并据此构造一个新 reader——新的 `checkpoint` 里 `trimmedAboveSeqNo` 前移，旧操作对恢复就不可见了。这个设计的收益是裁剪不用搬动大文件，代价是物理文件里仍躺着已"删除"的字节，读恢复时要靠裁剪线跳过。

### 跨代串联：MultiSnapshot 的顺序与去重

一次恢复往往涉及多个代。`Translog.newSnapshot` 用 `Stream.concat(readers.stream(), Stream.of(current))` 把所有代按代号升序排列（readers 列表按代号有序），每个映射成 `TranslogSnapshot`，再交给 `MultiSnapshot`。后者用一个 `PrimitiveIterator.OfInt` 按序迭代这些快照：默认从最新往回（readForward 为 false 时 `map(i -> translogs.length - 1 - i)`），配合 `isTranslogReadForward` 设置可以改成从旧到新。每读到一条操作，`seenSeqNo.getAndSet(op.seqNo())` 判重：该序号第一次出现就返回，第二次及以后就 `overriddenOperations++` 跳过——因为同一序号的较新操作会覆盖较旧的。这意味着恢复读到的操作序列里，每个序号只保留最新一次写入，与索引里的最终状态一致。`MultiSnapshot.skippedOperations()` 把各单代快照的跳过数与覆盖数相加，供统计展示。

### 区间过滤与完整性校验

最外层的 `SeqNoFilterSnapshot` 做最后一道收口。`next()` 从 delegate 取操作，只有 `fromSeqNo <= op.seqNo() <= toSeqNo` 才计入 `opsCount` 并返回，否则 `filteredOpsCount++`。当 delegate 耗尽时，若 `requiredFullRange` 为真且 `(toSeqNo - fromSeqNo + 1) != opsCount`，就抛 `MissingHistoryOperationsException`——这告诉调用方"区间里有序号缺操作"，不能假装恢复完整。这个开关在 peer recovery 拉增量时特别重要：副本必须确认拿到了完整的一段历史，否则不能用它补齐本地。恢复路径 `recoverFromTranslog` 用的是不带 requiredFullRange 的 `newSnapshot(from, to)`（默认 false），因为本地恢复允许提交点之前的操作不在 translog 里；而复制路径 `newChangesSnapshot` 会显式传 true 要求完整。两处语义区别，决定了同一套 reader 在不同场景下的严格程度。

### 按类型分派：applyTranslogOperation 的 switch

`IndexShard.runTranslogRecovery` 拿到每条操作后调 `applyTranslogOperation(engine, operation, origin)`。这个方法按 `operation.opType()` 做 switch：`INDEX` 分支把 `Translog.Index` 转成 `applyIndexOperation`，传 `index.seqNo()`、`primaryTerm()`、`version()`、`getAutoGeneratedIdTimestamp()` 等参数，并把 `canHaveDuplicates` 设为 true——注释说明这样会关掉自动 ID 文档的去重优化，确保来自主节点的操作能正确更新；`DELETE` 分支调 `applyDeleteOperation`；`NO_OP` 分支调 `markSeqNoAsNoop`；其它类型抛 `IllegalStateException`。注意 versionType 的处理：如果 origin 是 `PRIMARY`（例如在副本提升为主节点的场景下重放），用 `VersionType.EXTERNAL`，否则用 null。分派完成后，结果类型若是 `FAILURE` 就抛异常，`MAPPING_UPDATE_REQUIRED` 也抛（"unexpected mapping update"），只有 `SUCCESS` 才 `opsRecovered++` 并触发 `onOperationRecovered` 回调更新恢复进度。

### 本地恢复的宽容分支与它的 TODO

`runTranslogRecovery` 的 catch 块有一条特殊分支：当 origin 是 `LOCAL_TRANSLOG_RECOVERY` 且异常状态是 `BAD_REQUEST`（例如 `MapperParsingException` 或 xcontent 解析失败）时，记一条 info 日志"ignoring recovery of a corrupt translog entry"，跳过这条继续恢复；其它异常则 `ExceptionsHelper.convertToRuntime(e)` 抛出。紧跟其上的 TODO 写着"Don't enable this leniency unless users explicitly opt-in"——也就是说这条宽容是历史遗留的默认行为，作者本人并不认为该默认开启。写这页时要如实记录这个边界：恢复默认对损坏条目有一定容忍，但作者明确标注它不该是无条件默认。对正确性而言，跳过一条写会让孩子索引与用户预期不一致，所以严格路径（非本地恢复）遇到 FAILURE 一律抛。

### 恢复完成后的交接

`recoverFromTranslogInternal` 在快照跑完后有几个收尾动作。第一，`pendingTranslogRecovery` 从 true 置 false——注释写"we are good - now we can commit"。第二，即便 `opsRecovered == 0`，如果还引用着更老的 translog 代，也要触发 flush：注释说那些老代要么是 corrupted 要么是 0 长度。第三，`translogEventListener.onAfterTranslogRecovery()` 通知监听器。第四，返回 `opsRecovered` 给调用方记入恢复状态。这几步合起来，把"恢复完"这个状态从内部标志扩散到监听器、提交闸门和统计。反过来，若恢复过程中抛异常，`recoverFromTranslog` 的 catch 会把 `pendingTranslogRecovery` 重新置 true 并调 `onFailure`，然后用 `TranslogException` 包起来抛出——分片启动失败，而不是带着半恢复状态继续。

### 定点读取：readOperation(Location) 的另一条路径

恢复是顺序扫描，但还有一条按坐标读取的路径。`Translog.readOperation(Location)` 在读锁里检查：若 location.generation 小于 `getMinFileGeneration()`，说明该代已被裁掉，返回 null；若等于当前代，调 `current.read(location)`（无需先 fsync，读操作自己会保证缓冲区字节写入磁盘）；否则从 readers 倒序找对应代调 `translogReader.read(location)`——注释说"read backwards - it's likely we need to read on that is recent"。`BaseTranslogReader.read` 用 `checksummedStream(buffer, location.translogLocation, location.size, null)` 直接定位到那一帧的偏移读出来。这条路径服务于 `ShardGetService`：读一个还没进段的文档时，按版本表里的 Location 直接回 translog 取 _source。它与顺序恢复共用同一套帧解析，只是入口不同——一个按序号扫全窗口，一个按偏移取单条。

### 头部校验与跨引擎误恢复的防线

`TranslogHeader.read` 的两道校验值得单独强调。第一道是 codec 头校验：`CodecUtil.checkHeader(..., TRANSLOG_CODEC, VERSION_CHECKSUMS, VERSION_PRIMARY_TERM)`，版本超范围抛 `IndexFormatTooOldException` / `IndexFormatTooNewException`，再包成 `TranslogCorruptedException`；`tryReportOldVersionError` 还会检查是不是 2.0 之前的旧格式。第二道是 UUID 比对：注释明确"verify UUID only after checksum, to ensure that UUID is not corrupted"——先确认字节没坏，再比对身份，否则一个损坏的 UUID 会被误判成"属于另一个 translog"，掩盖真正的损坏原因。两道校验都在 `TranslogReader.open` 里完成，所以任何进入恢复流程的 reader 都已经证明"文件没坏、身份匹配"。这是恢复正确性的第一块基石，之后的所有扫描都建立在它之上。

### 校验和在读取路径的贯穿

writer 侧 `writeOperationNoSize` 在写操作体前 `resetDigest()`，写完把 checksum 写进帧尾；读侧 `BufferedChecksumStreamInput` 在 `read` 时校验，读完一帧检查摘要。长度前缀不计入校验和——读侧 `readSize` 也是先读长度再 reset，两边严格对称。这意味着：如果一帧在磁盘上被截断或位翻转，恢复会在读这一帧时抛 `TranslogCorruptedException`（或 checksum 校验异常），而不是把错误数据重放进索引。`runTranslogRecovery` 对这个异常的处置取决于 origin：本地恢复的 BAD_REQUEST 宽容分支可能会跳过（如上），但复制路径一律抛。校验和是"恢复读到的是 writer 当年写的那一帧"的最终保证。

## 一次操作里数据怎么变

从崩溃到恢复完成，reader 侧的数据流是这样的：

1. **重启打开分片**：`IndexShard` 读提交点拿到 `translogUUID` 与 localCheckpoint；`InternalTranslogManager` 构造时打开 translog，`Translog.recoverFromFiles(checkpoint)` 从最新代往回建 `TranslogReader`，每个 reader 头部校验 UUID，锁定 length 与 numOps。
2. **确定窗口**：`recoverLocallyUpToGlobalCheckpoint` 取 `globalCheckpoint` 作上界，`localCheckpoint` 作下界；`recoverFromTranslog` 只在下界小于上界时开 `(localCheckpoint, globalCheckpoint]` 快照。
3. **建三层快照**：相关 reader 各自 `newSnapshot()` 成 `TranslogSnapshot`；`MultiSnapshot` 按代串起来并去重；`SeqNoFilterSnapshot` 过滤区间。此时还没有读任何一条操作——游标在头部等着。
4. **逐条读出**：`next()` 从 `getFirstOperationOffset()` 开始，`readSize` 取长度、`checksummedStream` 建校验流、`Translog.readOperation` 按类型字节反序列化一条 `INDEX` / `DELETE` / `NO_OP`。`position` 前移，`readOperations` 加一。被裁剪线跳过的条目只加 `skippedOperations`，不返回。
5. **按类型重放**：`applyTranslogOperation` 的 switch 把 `INDEX` 交给 `applyIndexOperation` 重进 Lucene，`DELETE` 交给 `applyDeleteOperation`，`NO_OP` 交给 `markSeqNoAsNoop`。每条成功后 `opsRecovered++`，`onOperationRecovered` 更新恢复进度。因为 origin 是 `LOCAL_TRANSLOG_RECOVERY`，引擎跳过二次写 translog。
6. **收尾交接**：快照耗尽，`pendingTranslogRecovery` 置 false 允许 flush；即使 opsRecovered 为 0 也按老代引用决定是否 flush；`onAfterTranslogRecovery` 通知监听器；恢复状态记下 recoveredOps。内存索引此时已补齐到上界，搜索（refresh 后）能看到崩溃前确认的写。

注意第 3 与第 4 步的区分：建快照是把"要读哪些文件、哪些区间"准备好，逐条读才是真正解析字节。这个分层让恢复可以按需跳过整代（reader 的 checkpoint 区间与窗口不相交时直接被 `newSnapshot` 的 filter 排除），不必为每个代都从头扫一遍。

把视角切到失败路径，会更清楚为什么这几层缺一不可。假设 gen4 的第二帧不是 NO_OP 而是一条内容损坏的 INDEX：游标走到它时，`BufferedChecksumStreamInput` 校验和不符，抛出的异常沿 `next()` 冒到 `runTranslogRecovery` 的 catch。若 origin 是本地恢复且异常状态为 `BAD_REQUEST`，历史行为是记一条 info 日志"ignoring recovery of a corrupt translog entry"后跳过继续——但源码紧跟着的 TODO 明确说不该默认启用这种宽容。若 origin 是复制路径（`PEER_RECOVERY` 等），异常会被 `ExceptionsHelper.convertToRuntime` 抛出，恢复整体失败。另一类失败来自完整性检查：`requiredFullRange` 下若丢了一条历史操作，`SeqNoFilterSnapshot.next()` 在 delegate 耗尽时抛 `MissingHistoryOperationsException`，明确告诉调用方"区间不完整，不能用它补齐本地"。两种失败都发生在"读出帧之后、写进索引之前"，这正是分层设计的好处——坏数据进不了引擎。

最后看恢复完成后的连锁反应。`pendingTranslogRecovery` 从 true 翻到 false 之后，原本被 `ensureCanFlush()` 挡住的 flush 才被放行；这一步紧接着会把内存里补齐的 101–105 写进一个新段并前移提交点。于是下一次崩溃时，Lucene 提交点直接从 seq100 跳到 seq105，translog 的 `(105, ...]` 窗口重新开始——恢复不只是"把索引补回去"，它同时重置了下一轮写入的未提交边界。`onAfterTranslogRecovery` 则把这个状态变化广播给监听器（例如更新统计与恢复状态），让外部能观察到"这个分片已经可以正常服务了"。

<figure class="wiki-viz" data-viz="opensearch-tlog-reader-state-diff" data-kind="state-diff" data-title="重放前后内存索引与检查点的状态差异"></figure>

## 关键取舍

### immutable reader vs. 可变 writer

reader 把 length 与 numOps 锁死在打开时刻，换来"读到的边界稳定可证明"；代价是它不能跟随追加，必须在 roll 之后才代表一个完整代。恢复只需要读已封存的历史，immutable 正合适。

### 逻辑裁剪 vs. 物理重写

`trimmedAboveSeqNo` 让裁剪只在 checkpoint 里画线，不搬字节。收益是裁剪是 O(1) 的元数据操作；代价是物理文件里仍有"已删"数据，恢复时要逐条判断裁剪线跳过。用空间换时间，且删除策略本就按代整体删文件，中间的"逻辑删"只是过渡态。

### 顺序扫描 vs. 按 Location 定点读

恢复走顺序扫描（覆盖整个窗口），GET 走 `readOperation(Location)` 定点读（按偏移取单条）。两者共用帧解析，但入口语义不同：一个要连续性与去重，一个要 O(1) 定位。让它们共享 `BaseTranslogReader` 的校验流，避免两套解析逻辑出现分歧。

### 严格 vs. 本地宽容

`requiredFullRange` 让复制路径要求区间完整，缺一条就抛；本地恢复默认不要求，因为提交点之前的操作本就不在 translog 里。本地恢复对 BAD_REQUEST 的宽容带 TODO，作者明确说不该默认开启——严格性是有意识的选择，不是疏忽。

### 去重放在跨代层

同一 seqNo 的新旧操作在 `MultiSnapshot` 层用 `seenSeqNo` 去掉，而不是在每个单代快照里做。因为"哪个更新"只有知道代的先后顺序才能判断——单代快照看不到全局顺序。把去重放在唯一知道顺序的那一层，是最自然的分层。

## 边界与常见误解

**误解一：恢复从文件第 0 字节开始读。** 实际从 `getFirstOperationOffset()`（header 大小）开始，且只读到 checkpoint.offset 为止，footer 与未同步区不读。

**误解二：reader 会从文件里读"当前有多少字节"。** 不。它读多少由 `checkpoint.numOps` 与 `checkpoint.offset` 决定，这两个数字是 fsync 时固定的。

**误解三：裁剪会重写 translog 文件。** 不会。`trimmedAboveSeqNo` 是逻辑线，恢复时 `next()` 跳过序号在线以上的操作，物理字节还在。

**误解四：跨代快照会把所有代的操作都读出来。** `MultiSnapshot` 用 `SeqNoSet` 去重，同序号只保留最新一条；被覆盖的旧操作计为 `overriddenOperations`。

**误解五：区间过滤只是性能优化。** 不只是。`requiredFullRange` 时缺操作会抛 `MissingHistoryOperationsException`，这是复制路径正确性的硬检查。

**误解六：UUID 不匹配只是警告。** `TranslogHeader.read` 会抛 `TranslogCorruptedException`，恢复直接失败——防止跨引擎误重放。

**误解七：恢复重放会把操作再次写进 translog。** origin 是 `LOCAL_TRANSLOG_RECOVERY`，`isFromTranslog()` 为真，引擎跳过 `translogManager.add`，避免无限递归。

**误解八：删除操作在重放时不需要特殊处理。** `DELETE` 走 `applyDeleteOperation` 分支，`NO_OP` 走 `markSeqNoAsNoop`，各有独立路径；未知类型直接抛 `IllegalStateException`。

**误解九：opsRecovered 为 0 就什么也不用做。** `recoverFromTranslogInternal` 还会按老代引用决定是否 flush，并把 `pendingTranslogRecovery` 置 false 放行提交。

**误解十：readOperation(Location) 与顺序恢复是两套解析。** 两者共用 `BaseTranslogReader.checksummedStream` 与帧格式，只是一个按偏移、一个按游标。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `index/translog/TranslogReader.java` | `open` / `readBytes` | 头部校验、边界检查、 immutable reader |
| `index/translog/BaseTranslogReader.java` | `getFirstOperationOffset` / `readSize` | 起始偏移与帧长度校验 |
| `index/translog/TranslogSnapshot.java` | `next` / `readOperation` | 逐帧扫描与游标推进 |
| `index/translog/MultiSnapshot.java` | `next` / `overriddenOperations` | 跨代串联与序号去重 |
| `index/translog/Translog.java` | `newSnapshot` / `SeqNoFilterSnapshot` | 三层快照与区间完整性 |
| `index/shard/IndexShard.java` | `runTranslogRecovery` / `applyTranslogOperation` | 类型分派与结果处理 |

## 参考

- [OpenSearch 官方仓库（TranslogReader）](https://github.com/opensearch-project/OpenSearch/blob/main/server/src/main/java/org/opensearch/index/translog/TranslogReader.java)：reader 打开、校验与边界检查的源码出处。
- [OpenSearch 官方仓库（Translog）](https://github.com/opensearch-project/OpenSearch/blob/main/server/src/main/java/org/opensearch/index/translog/Translog.java)：快照构建、区间过滤与定点读取的源码出处。
- [Lucene CodecUtil 头部校验说明](https://lucene.apache.org/core/9_12_0/core/org/apache/lucene/codecs/CodecUtil.html)：translog 头部版本与校验和校验的底层机制。

## 与主核 / AI 的关系

主核靠页面 WAL 顺序重放，OpenSearch 靠跨代 translog reader + 按类型分派。四条启示：

1. **把边界锁定在打开时刻**。`TranslogReader` 一打开就固定 length 与 numOps，让"要读多少"可证明、不随运行变化；agent 读取一段历史时也应先确定不可变边界再游标推进。
2. **去重放在知道顺序的那一层**。跨代顺序只有 `MultiSnapshot` 清楚，所以 seqNo 去重放那里；把决策放在唯一掌握上下文的层，而不是到处补判断。
3. **完整性要能显式要求**。`requiredFullRange` 让复制路径拒绝"缺一段历史"的恢复，把"我确定拿全了"变成可检查的断言，而不是乐观假设。
4. **校验贯穿读写两端**。头部 UUID、帧校验和、裁剪线三道关卡，保证恢复重放的是当年写下的那一帧；agent 重放事件流时同样需要端到端的完整性凭证。
