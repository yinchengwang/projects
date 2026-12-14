---
project: weaviate
feature: wal-commitlog-recovery
title: WAL 提交日志：预写顺序、记录格式与崩溃重放
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/lsmkv/commitlogger.go
    symbols: [memtableCommitLogger, lazyCommitLogger, mayInitCommitLogger, walPath, commitLogger, CommitType, CommitTypeReplace, CommitTypeCollection, CommitTypeRoaringSet, CommitTypeRoaringSetList, CurrentCommitLogVersion, writeEntry, newCommitLogger]
  - path: adapters/repos/db/lsmkv/memtable.go
    symbols: [put, writeWAL, commitlogSize, commitlogWalPath]
  - path: adapters/repos/db/lsmkv/bucket_recover_from_wal.go
    symbols: [mayRecoverFromCommitLogs, walTooShortForRecord, recoverFromWAL, logReplayProblems, writeOutReplay, adoptAsActiveMemtable, walReplayMaxMemtableSize]
  - path: adapters/repos/db/lsmkv/commitlogger_parser.go
    symbols: [commitloggerParser, doRecord, Do, ErrInvalidChecksum, chunkedReplay, chunkIsFull]
  - path: adapters/repos/db/lsmkv/commitlogger_parser_replace.go
    symbols: [doReplace, replaceCache, doReplaceOnce, parseReplaceNode, storeReplaceCache]
  - path: adapters/repos/db/lsmkv/memtable_flush.go
    symbols: [flush, flushWAL]
---

# WAL 提交日志：预写顺序、记录格式与崩溃重放

## 先讲个场景

一次批量导入跑到一半，机器掉电。重启后你发现：前一半对象查得到，后一半查不到，但没有一个对象的二进制是半个的——要么完整，要么不存在。你本来以为会看到「写坏的对象」或者「整批全丢」，实际两者都没有。

另一个现象更值得琢磨：写入答应的延迟很低，可每条对象并没有触发一次磁盘 fsync。如果是「每写一条就落盘」，延迟根本压不下来；如果是「只在内存里」，掉电就该全丢。答案在两者之间——每条写先追加一条定长头 + 变长载荷的日志记录到 `.wal` 文件，写进内存的树反而是第二步；一批写共享一次缓冲冲刷，但「返回成功」之前保证日志已经写出去。崩溃后重启，`mayRecoverFromCommitLogs` 扫目录里所有 `.wal`，逐条解析、校验 CRC32，把未刷盘的写灌回内存表。

这里有三个卡点。第一，预写顺序为什么是「日志先、内存后」，反过来会怎样。第二，日志文件里每条记录怎么切出边界——定长头里到底存了什么，校验和是每条一条还是整文件一条。第三，恢复时若日志尾部正好写到一半（半条记录），系统怎么处理——是整表丢弃、还是跳过残缺部分保留前面完整的。这一页把 `commitlogger.go` 的写入侧与 `bucket_recover_from_wal.go` 的恢复侧对齐讲清楚，顺带拆掉「WAL 让批量原子化」这个流传很广的误解。

<figure class="wiki-viz" data-viz="weaviate-wal-write-sequence" data-kind="sequence-diagram" data-title="一次写入先记 WAL 再进内存表的时序：返回成功保证点在哪一刻"></figure>

## 一句话职责

`memtableCommitLogger` 是每张 memtable 的预写日志接口：`Memtable.put`/`append`/`add` 先把节点按策略编码成一条带类型、版本、长度与 CRC32 的记录写进 `.wal`（`writeEntry`），再改内存树；`writeWAL` 把缓冲冲刷出去保证「返回成功即持久」。桶启动时 `mayRecoverFromCommitLogs` 按文件名时间序逐个 `recoverFromWAL`，用 `commitloggerParser` 逐条解析并校验，完整重放的最后一个日志被 `adoptAsActiveMemtable` 接管为 active，其余写成段，从而在不丢已确认写的前提下重建崩溃前的内存状态。

## 机制是什么

### WAL 在 LSM 栈里的位置

一个 LSM 桶的写路径有四层：写方法（`Bucket.Put` 等）→ active memtable（内存树 + 账本）→ commitlog（`.wal` 文件）→ 刷盘段（`.db`）。常规认知里 WAL 是「内存的备份」，但在 Weaviate 的实现里顺序被明确钉死：每次写节点，先 `m.commitlog.put(node)` 把节点编码成记录写进日志，再 `m.key.insert(...)` 改内存树。这个顺序在 `Memtable.put`、`setTombstone`、`setTombstoneWith` 里一字不差地重复，注释也点明「write into commit log」的错误包装。

为什么这个顺序是硬约束：崩溃发生在「日志写完、内存没改」之间，恢复时重放日志把内存补回来，数据不丢；若反过来，崩溃发生在「内存改了、日志没写」之间，那份写就永远丢了——内存随进程消失，日志里没有它。WAL 的全部意义就在这一前一后的次序里，其它都是工程细节。

### 一张 memtable 一个日志，懒创建

`lazyCommitLogger` 持有一个 `path`、一个 `strategy` 与一个可能为 nil 的 `*commitLogger`。`mayInitCommitLogger` 在第一次真正写入（`writeEntry`/`put`/`append`/`add`）时才调 `newCommitLogger` 创建真实日志文件。`newLazyCommitLogger` 只造壳不碰文件系统。注释写得很直白：「optional to avoid syscalls」——很多桶被创建却不写（只读查询路径、冷启动、空桶），懒创建省掉一次 `os.OpenFile`。文件路径由 `walPath(path)` 给出，规则就是 `path + ".wal"`。

`commitLogger` 本体持有 `*os.File`、`*bufio.Writer`、`n atomic.Int64`（已写字节数）、`checksumWriter`、`bufNode` 与两个 scratch 缓冲。它还有两个布尔状态：`paused`（恢复期写日志时会跳过实际写入）、`closed`（让 close 可重入——刷盘先关日志，失败重试不能永远报「文件已关闭」）。这两个状态是恢复与失败刷盘路径能正确交织的关键。

### 一条记录的二进制格式

`commitlogger.go` 的注释给出了两版格式。`version == 0`：`| version (1byte) | record (dynamic length) |`——最老的格式，无类型、无长度、无校验。`version == 1`（当前 `CurrentCommitLogVersion = 1`）：

```
| version (1byte) | type (1byte) | node length (4bytes) |
| node (dynamic length) | checksum (crc32 4bytes) |
```

`writeEntry(commitType, nodeBytes)` 的编码顺序：`rw.WriteByte(byte(commitType))`、`rw.WriteByte(CurrentCommitLogVersion)`、`rw.WriteUint32(uint32(len(nodeBytes)))`——注意先写类型再写版本，与注释里「version, type」的排布顺序相反，但解析侧 `doReplaceOnce` 也是先 `binary.Read(&commitType)` 再 `binary.Read(&version)`，两侧一致。头 6 字节与载荷都喂给 `checksumWriter`，最后把 CRC32 直接写进底层 writer。总字节数按 `1+1+4+len(nodeBytes)+checksumSize` 累加到 `n`。

### 四种提交类型对应四种载荷

`CommitType` 是一个 `uint8` 枚举，取值由 `iota` 生成：`CommitTypeReplace`（replace 策略单节点）、`CommitTypeCollection`（集合/映射/倒排策略——更新与删除都只是追加）、`CommitTypeRoaringSet`（老位图记录）、`CommitTypeRoaringSetList`（新位图记录，存 uint64 列表而非位图）。`put` 写 `CommitTypeReplace`、`append` 写 `CommitTypeCollection`、`add` 写 `CommitTypeRoaringSetList`。这意味着同一个 `.wal` 文件按策略承载不同形态的记录，解析侧要先读类型、按策略分派到对应的 parser（`Do()` 里的 `doReplace`/`doCollection`/`doRoaringSet`/`doRoaringSetRange`）。

`CommitType.String()` 给每种类型返回小写字符串，`Is()` 做相等比较——解析时 `doReplaceOnce` 用 `CommitTypeReplace.Is(commitType)` 检查「replace 桶里读到了非 replace 记录」并报错。这是策略与日志类型之间的一道一致性校验：桶的策略在构造期固定，日志文件不该混入别的策略记录。

### 校验和链：从文件尾读种子接续

`newCommitLogger(path, strategy, fileSize)` 打开文件用 `os.O_APPEND|os.O_CREATE|os.O_RDWR`。关键在 `n == 0` 与 `n > 0` 两条分支：新文件用 `integrity.NewCRC32Writer` 从零开始；已有内容（恢复场景，fileSize 传的是 WAL 大小）则 `Seek(-crc32.Size, io.SeekEnd)` 读最后 4 字节当种子，用 `NewCRC32WriterWithSeed` 接续校验链。为什么接续？因为整个日志是**一条链**：每条记录的 checksum 覆盖「从上次记录的校验状态到本条结束」的增量，恢复时 parser 的 `checksumReader` 也按同样方式逐条推进，种子一致才能从头校验到尾。若每次打开都重置种子，恢复期的校验会全盘失败。

### `paused` 与 `closed` 两个状态位

`put`/`append`/`add` 开头都有 `if cl.paused { return nil }`——恢复时解析旧日志、把记录灌进新 memtable，这个新 memtable 持有的 `cl` 指向正在被读的同一个日志文件；若写回去就等于边读边追加，污染正在恢复的日志。`recoverFromWAL` 里 `cl.pause()` / `defer cl.unpause()` 正是在恢复期间挡住这类回写，恢复成功后才 unpause。`closed` 则让 `close()` 可重入：`Memtable.flush()` 先 `commitlog.close()`（同时 fsync），若后续写段失败，重试路径 `flushAfterFailedFlush` 再调 close 不该报「已关闭」。两个布尔字面上不起眼，却是恢复与失败重试两条异常路径正确性的支点。

### 写缓冲：`writeWAL` 保证返回即持久，不保证批量原子

`commitLogger.writer` 是 `*bufio.Writer`，记录先进缓冲，攒满或显式 `flushBuffers()` 才落到文件。`Memtable.writeWAL()` 只做一件事——`m.commitlog.flushBuffers()`（在 `m.Lock()` 下）。注释写得很精确：缓冲「allows to save unnecessary disk writes in larger operations, such as batches. It is sufficient to call write on the WAL just once. **This does not make a batch atomic**, but it guarantees that the WAL is written before a successful response is returned to the user.」

拆开这句话：批量里每条记录各自 `writeEntry` 进缓冲，最后统一 flush 一次——省掉多次小 fsync。若崩溃在批量中途，恢复出的可能是批次前缀（缓冲里已经写出去的部分），不会是整批。这就是「返回成功即持久」的下界保证：调用方收到成功响应时，WAL 一定已经落盘；但没收到成功的批次不承诺原子回滚。这是 WAL 最常见的误读，必须在页里纠正。

### 刷盘成功才删 WAL

`Memtable.flush()` 的顺序是先 `commitlog.close()`（强制 fsync，失败就不往下走），写临时段 `.db.tmp`、索引、校验和、fsync、改名，最后 `commitlog.delete()`。空表分支也要删 WAL，否则下次启动会从残留的空日志白跑恢复。这个顺序与「WAL 先写」构成一进一出的对称性：进入时日志先于内存，退出时段先于日志删除——两端都保证「数据至少存在于一层持久介质里」，崩溃窗口里不会出现「两边都没有」。

<figure class="wiki-viz" data-viz="weaviate-wal-replay-machine" data-kind="step-machine" data-title="崩溃后按 WAL 文件名时间序逐条重放、决定接管 active 还是写成段的推进过程"></figure>

## 数据结构长什么样

### `memtableCommitLogger` 接口

接口方法分成四组：写入形态 `writeEntry(commitType, nodeBytes)`、`put(node segmentReplaceNode)`、`append(node segmentCollectionNode)`、`add(node *roaringset.SegmentNodeList)`；路径 `walPath() string`、`size() int64`；生命周期 `flushBuffers()`、`close()`、`delete()`、`sync()`。`lazyCommitLogger` 与 `commitLogger` 都实现了它（文件顶部两条 `var _ memtableCommitLogger = ...` 断言）。接口把「写什么形态」与「写到哪个文件」解耦：memtable 只调 `put`/`append`/`add`，不知道底下是懒壳还是真实日志。

### WAL 文件名的语义

恢复侧 `mayRecoverFromCommitLogs` 的注释点明文件名格式是 `segment-<unix-nano>.wal`，定长所以字典序等于时间序。恢复前 `sort.Strings(walFileNames)` 排序，然后 `for i, fname := range walFileNames` 逐个恢复，`walForActiveMemtable := i == len(walFileNames)-1 && !sidecarHasOps`——只有最后一个（最新的）日志才可能被接管成 active。文件名不只是标识，它编码了写入的时间顺序，这是「按原始顺序重放」能从文件名推导出来的前提。

### 太短的 WAL 直接删除

`walTooShortForRecord(size int64) bool { return size < crc32.Size }`——小于 4 字节的日志文件连一条校验和都放不下，`newCommitLogger` 读种子会失败。`mayRecoverFromCommitLogs` 遍历目录时对这类文件：size>0 打 warning（"too short to hold a record"），然后 `os.Remove(path)` 删除，跳过。这是恢复侧对半写文件的第一道裁剪：完全放不下一个校验和的文件不是「数据」，只是崩溃瞬间的空壳。

### `commitloggerParser` 的状态

parser 持有 `strategy`、`reader`、`checksumReader`（CRC32 读）、`bufNode`（当前记录的载荷缓冲）、`memtable`（重放目标）、`chunking *chunkedReplay`、`chunkStart int64`、以及三个错误字段：`chunkWriteErr`（写段失败）、`memtableRejectErr`（第一条被 memtable 拒绝的记录）、`refusedEntries`（拒绝计数）。三个错误字段让「部分恢复」可被观测：恢复不因为一条坏记录就整体失败，但会把它记下来。

### `chunkedReplay` 的切分判据

`chunkedReplay` 持有 `memtableThreshold uint64`、`walThreshold int64`、`readWALBytes func() int64`、`writeChunk func(full *Memtable) (*Memtable, error)`。`chunkIsFull(heldBytes)` 用两个条件取或：`heldBytes >= p.chunking.memtableThreshold || p.chunking.readWALBytes()-p.chunkStart >= p.chunking.walThreshold`。注意它接收 `heldBytes` 参数而不是自己读 memtable——replace 策略把已读记录放在 `replaceCache` 去重缓存里，增长的是缓存而不是 memtable。`cutChunkIfFull` 只能在记录之间调用——注释强调「A record split across two segments cannot be read back」。

### `replaceCache`：只在块内去重

### `CommitType` 的字符串映射与版本兼容

`CommitType.String()` 把四种枚举映射成小写字符串——`replace`、`collection`、`roaringset`、`roaringsetlist`，未知值返回 `"unknown"`。`Is(checkedCommitType)` 只做相等比较，解析侧用它做「桶策略与日志类型是否匹配」的守卫：`doReplaceOnce` 一旦读到 `!CommitTypeReplace.Is(commitType)`，就报「found a <type> commit on a replace bucket」。这个小函数让「策略固定的桶里不该混进别的策略记录」在解析第一步就被拦下，而不是等到解码载荷时才发现格式对不上。

版本字段另有兼容职责：`doReplaceOnce` 读到的 `version` 只接受 0 或 1，其他一律 `unsupported commit version` 报错。版本 0 是「只有版本字节 + 裸记录」的老格式，没有类型、长度与校验和，由 `doReplaceRecordV0` 直接把剩余 reader 交给 `parseReplaceNode`；版本 1 才走带 6 字节头与 CRC32 的 `doRecord`。一条日志里允许同时存在两个版本的记录（老数据写一半升级），解析器按每条记录自己的版本字段分派，而不是按整个文件定版本——这是滚动升级能不中断写的关键。

## 怎么实现的

### 第一步：`put` 里的预写顺序

`Memtable.put` 在 `m.Lock()` 之后的第一件事就是 `m.commitlog.put(node)`，错误包装成 "write into commit log"；成功才 `m.key.insert(...)`。这一行次序是整个崩溃恢复机制的基石：日志是「意图」的持久记录，内存树是「已应用」的易失状态。写日志失败直接返回错误、不碰内存——上层拿到失败，不会误以为写成功。反过来若内存先改、日志失败，就会出现「用户看到失败但内存里有这条」的不一致。源码把顺序放在锁内，保证同一张 memtable 的写串行化，日志顺序与内存应用顺序一致。

### 第二步：`commitLogger.put` 如何编码

`commitLogger.put(node)` 先 `cl.bufNode.Reset()`，调 `node.KeyIndexAndWriteTo(cl.bufNode)` 把节点序列化进缓冲，校验序列化长度与 `KeyIndex.ValueEnd-ValueStart` 一致（不一致返回 "unexpected error, node size mismatch"），最后 `writeEntry(CommitTypeReplace, cl.bufNode.Bytes())`。`append` 用 `KeyIndexAndWriteToRedux`、`add` 用 roaringset 的 `KeyIndexAndWriteTo`——三种策略各有序列化函数，但都汇入同一个 `writeEntry`，由它统一加类型、版本、长度、校验和。这就是「壳统一、载荷多态」在写入侧的具体形态。

### 第三步：`writeEntry` 的四字节长度与链式校验

`writeEntry` 把 6 字节头（类型 1 + 版本 1 + 长度 4）写进 `checksumWriter`，载荷也写进 `checksumWriter`，然后把 `checksumWriter.Hash()` 的结果直接写进底层 `writer`（不经过 checksumWriter，否则校验和会算进自己）。`checksumWriter` 是链式的：每次 Write 更新内部 CRC 状态，Hash() 返回当前状态。下一条记录写进去时状态继续累加，所以每条记录的校验和覆盖「从日志起点到本条结束」的全部字节——不是各自独立的局部校验。恢复侧 `doRecord` 用 `bytes.Equal(checksum[:], p.checksumReader.Hash())` 验证，链式一致才能通过。

### 第四步：缓冲与 `writeWAL` 的返回保证

每条 `writeEntry` 只是把记录写进 `bufio.Writer` 缓冲；`flushBuffers()` 才真正落到文件（`*bufio.Writer.Flush()`）。批量路径里 `Memtable.writeWAL` 在所有记录写完后统一调一次 `flushBuffers`，省掉逐条 fsync 的开销。这里要强调注释里的两个词："does not make a batch atomic" 与 "guarantees WAL is written before a successful response"。前者说崩溃时可能只恢复出前缀，后者说只要响应成功，WAL 必已落盘。把这两个结论写进接口注释，是为了让上层不要把「批量写」误当事务用。

### 第五步：崩溃后扫描目录与文件名排序

`mayRecoverFromCommitLogs(ctx, sg, files)` 遍历桶目录的 `files`（文件名→大小映射）：非 `.wal` 跳过；`walTooShortForRecord(size)` 为真则删空壳；其余收进 `walFileNames`，排序。排序依赖文件名的定长时间戳——注释用整段解释「字典序等于时间序」，以及「最后一个 WAL 成为 active，但只在它被完整重放时」。排序后逐个 `recoverFromWAL`，并把 `walForActiveMemtable := i == len(walFileNames)-1 && !sidecarHasOps` 传下去。这一步把「按原始顺序恢复」从一堆乱序文件里还原出来。

### 第六步：`recoverFromWAL` 打开旧日志并接续校验种子

`recoverFromWAL(sg, fname, walSize, forActiveMemtable, memtableThreshold, coverRecovered)` 用 `newCommitLogger(path, b.strategy, walSize)` 打开已有日志——`fileSize` 传入正是为了从上一个记录的校验和读种子接续校验链（见第三步）。`cl.pause()` 挡住恢复期回写，`newMemtableAt(cl, path)` 造出恢复目标 memtable，`cl.file.Seek(0, io.SeekStart)` 回到文件头，`b.newWALParser(...)` 装配 parser 与 chunkedReplay。注意 defer 里 `ownsCommitLog` 标志：日志要么被 active 接管（ownsCommitLog=false），要么在恢复分支里 close+delete，两条路径都释放资源，不重复。

### 第七步：parser 逐条解析与分派

`parser.Do()` 按策略分派到 `doReplace`/`doCollection`/`doRoaringSet`/`doRoaringSetRange`。`doReplace()` 建一个 `replaceCache`，循环调 `doReplaceOnce(cache)`：读 `CommitType`（`binary.Read(&commitType)`，EOF 表示正常结束）、校验 `CommitTypeReplace.Is`、读 `version`（0 或 1，其他报 "unsupported commit version"）、按版本走 `doReplaceRecordV0`/`doReplaceRecordV1`。V1 分支调 `doRecord()` 读 Node。`parseReplaceNode` 把节点写进 cache（同键去重、tombstone 优先），不直接写 memtable——块满时 `storeReplaceCache` 才落 memtable 并切块。

### 第八步：每条记录的 CRC32 校验

`doRecord()` 是校验的核心：`binary.Read(p.checksumReader, binary.LittleEndian, &nodeLen)` 读 4 字节长度；`io.CopyN(p.bufNode, p.checksumReader, int64(nodeLen))` 读载荷；`io.ReadFull(p.reader, checksum[:])` 直接从底层 reader（不经 checksumReader）读 4 字节校验和；`bytes.Equal(checksum[:], p.checksumReader.Hash())` 比对。若不等，返回 `errors.Wrap(ErrInvalidChecksum, "read commit entry")`——这就是「半写记录」被识别的时刻。校验失败后 `errRecovery` 被记下，`recoverFromWAL` 继续走（不 fail open），`logReplayProblems` 把它记成 "write-ahead-log ended abruptly, some elements may not have been recovered"。前面的完整记录照常恢复，尾部残缺被跳过。

### 第九步：分块写出时记录不跨段

`chunkIsFull(heldBytes)` 一旦为真，`doReplace` 先 `storeReplaceCache(cache)`、建新 cache、`cutChunk()`。`cutChunk` 调 `chunking.writeChunk(p.memtable)` 把当前 memtable 写成一段，换上 `newMemtableAt(&noopMemtableCommitLogger{}, mt.path)` 造的新表，`chunkStart` 重置为当前 WAL 读取字节数。注释「may only be called between entries」是硬约束：切块只在两条记录之间发生，绝不在读一条记录的中途——否则记录被劈成两半写到两个段里，两个段单独读都读不出来。这是「按记录边界切分」的实现保障。

### 第十步：三条路径决定恢复结局

`recoverFromWAL` 末尾用 `replayIsFaithful := len(run.stagedPaths) == 0 && errRecovery == nil && parser.memtableRejectErr == nil` 判断「这条日志是否被完整、忠实地重放」。若 `forActiveMemtable && replayIsFaithful`：调 `adoptAsActiveMemtable(sg, cl, parser.memtable)`，把 commitlog 与重放出的 memtable 直接交给桶当 active，日志保留（新写继续追加到这条已有日志）。否则走 `writeOutReplay`：把 memtable（含尾部）阶段化成段、`coverRecovered` 覆盖、`cl.close()`、`cl.delete()` 删日志、`run.mount()` 挂载段。三条路径——接管 active、写成段、残缺日志记日志后跳过——覆盖了完整恢复、超大 WAL 分块、半写尾部三种结局。

### 第十一步：为什么只有最后一个日志能当 active

`mayRecoverFromCommitLogs` 传 `walForActiveMemtable` 时加了两个条件：必须是排序后最后一个（最新的）日志，且 `sidecarHasOps` 为 false。原因在注释里很详细：edit-ops sidecar 记录了正在进行的向量丢弃操作，若把最后一个 WAL 的 memtable 直接当 active，里面可能藏着 sidecar 已经标记为「已剥离」的字节——这些字节在活跃 memtable 里绕过了待处理段的记账，drop 完成后它们会「复活」。有 ops 时所有 WAL 都写成段并先 `PendForAllOps` 覆盖再删日志，保证丢弃进度不被绕过。这是一处把「恢复正确性」与「并发 drop 语义」耦合起来的细节：日志重放不是孤立动作，要看编辑操作的旁车状态。

### 第十二步：删日志是唯一的提交点

`writeOutReplay` 的注释：unlinking the WAL 是它产出的所有段的单一提交点，只在全部段落盘后才发生；挂载段不算提交的一部分。`cl.delete()` 放在 `cl.close()` 之后、`run.mount()` 之前——删早了会在段已落盘但尚未挂载的窗口里让日志与段都不在可见集合里；删晚了（挂载后）则窗口里日志与段并存，只是重复覆盖无害。源码选择在删日志前完成覆盖记录（`coverRecovered`），因为一旦日志没了，崩溃重启就看不到这段恢复的来路。

### 第十三步：一次完整恢复的时间线

把流程串起来：启动 → `mayRecoverFromCommitLogs` 扫目录、删太短日志、按文件名排序 → 对每个 WAL 调 `recoverFromWAL` → 打开日志接续校验种子、pause、建 memtable、seek 0 → `parser.Do()` 逐条读类型/版本/长度/载荷/校验 → 分块时写段、换表 → 校验失败只记日志、跳过残尾 → 判 `replayIsFaithful` 与 `forActiveMemtable` → 忠实则接管 active（日志留着继续写），否则写成段 + 覆盖 + 关日志 + 删日志 + 挂载 → 全部完成后段组重排序。每一步都有 owning 函数与明确的提交点，崩溃在任一步重来都能收敛到同一状态。

<figure class="wiki-viz" data-viz="weaviate-wal-corrupt-flow" data-kind="flow-chart" data-title="WAL 太短、尾部残缺、忠实重放三条分叉：日志删除与 active 接管的判定"></figure>

## 一次操作里数据怎么变

以 Replace 桶一次写 `put(k, v)` 再崩溃恢复为例，只看 `bufio` 缓冲、`wal` 字节数、`Memtable.key`、校验链状态：

| 步 | 动作 | WAL 缓冲 | WAL 文件字节 | 内存树 | 校验链 |
|---|---|---|---|---|---|
| 0 | 桶启动，空 active | 空 | 0（lazy 未建） | 空 | 未初始化 |
| 1 | `put(k,v)`：`commitlog.put` | 6+len(node)+4 字节 | 0（未 flush） | 空 | 累加一条 |
| 2 | `key.insert` | 同上 | 0 | k→v | 不变 |
| 3 | `writeWAL()`：`flushBuffers` | 清空 | 6+len(node)+4 | k→v | 不变 |
| 4 | 崩溃重启 | — | 完整一条 | 空（进程没了） | 从文件尾种子续 |
| 5 | `recoverFromWAL`：parser | — | 原样 | cache→memtable | 逐条校验通过 |
| 6 | `adoptAsActiveMemtable` | 空 | 原样，继续追加 | k→v | 接续写新记录 |

第 1、2 步之间的窗口是关键：日志缓冲里有这条记录但还没 flush，内存树已经改了。若此时崩溃（还没 `writeWAL`），缓冲丢失、内存丢失——但这条写也还没返回成功给用户，所以不违反「返回成功即持久」。反过来，若第 3 步之后崩溃，日志已落盘，恢复能补回内存。

### 三种崩溃点各自的结局

崩溃在第 1 步之后（缓冲未 flush）：WAL 文件可能是空的或只有之前批次的内容，这条写不在持久层；用户没收到成功响应，符合契约。崩溃在第 3 步之后、刷段之前：日志完整，恢复 `replayIsFaithful` 为真；若这是最后一个 WAL 且无 sidecar ops，直接接管为 active，日志继续被新写追加。崩溃在刷段写临时文件期间：段还没改名、日志还在，重放照常成功；临时 `.db.tmp` 下次启动会被忽略。三个点的共同点是「日志先于内存、段先于日志删除」这两条次序保证了任一时点数据至少在一层持久介质里。

### 半写尾部的处理

若崩溃正好发生在 `writeEntry` 写校验和的瞬间，WAL 尾部可能留下一条「头 + 部分载荷、无校验和」的残记录。恢复时 parser 读到这条：`doRecord` 的 `io.ReadFull(p.reader, checksum[:])` 返回 EOF 或校验比对失败 → `ErrInvalidChecksum` → `errRecovery != nil`。`logReplayProblems` 记 "ended abruptly"，前面完整记录已灌进 memtable，`replayIsFaithful` 因 `errRecovery != nil` 为 false → 走 `writeOutReplay` 把恢复出的前缀写成段、删掉原日志。结果：前 N-1 条完整写恢复，半写那条丢弃——这正是「宁可丢半条也不恢复出错数据」的取舍。

### 校验链种子的接续

重放时 `newCommitLogger(path, strategy, walSize)` 从文件尾 4 字节读种子。这个种子是最后一条记录校验和的状态；parser 的 `checksumReader` 从文件头开始逐条推进，每条记录的 Hash() 与该条尾部的校验和比对。因为写入侧是链式的（后条的校验和包含前条的状态），读取侧也必须链式推进，否则第一条之后的校验全会失败。这个细节解释了为什么恢复不能「随机读一条校验一条」，只能从头顺序扫——顺序重放不只是为了语义（后写覆盖前写），也是为了校验链本身。

## 关键取舍

### 取舍一：日志先于内存，而非先内存后补日志

先写日志让「已确认的写」总在持久层有凭据，代价是每条写多一次日志编码与缓冲写入。反过来虽能省一次写，但崩溃窗口里会丢已确认数据。这里选了正确性而非极致吞吐——所有 WAL 系统的共同根基。

### 取舍二：缓冲 + 一次 flush，而非逐条 fsync

`writeWAL` 让一批写共享一次 `flushBuffers`，把多次小 IO 合成一次，代价是批量不具备原子性（崩溃只恢复前缀）。注释把这两点都写明，避免上层把批量当事务。**用「前缀持久」换掉了「全有全无」**——对导入吞吐敏感、对批次原子不敏感的向量库场景是合适的。

### 取舍三：尾部残缺跳过，而非整日志丢弃

CRC32 校验失败只记日志、`errRecovery` 让 `replayIsFaithful` 为 false，但前面完整记录照常写成段恢复。好处是一条半写记录不拖累整批数据；代价是恢复出的状态与 WAL 原文不完全一致，需要 `logReplayProblems` 把差异记下来供运维发现。**用「部分恢复 + 显式告警」换掉了「全丢弃的安全性」**——数据与可观测性各取所需。

### 取舍四：最后一个日志接管 active，其余写成段

只有 `forActiveMemtable && replayIsFaithful` 才接管，好处是常见场景（单日志完整恢复）零额外写段、日志续用；代价是多日志与有 sidecar ops 的场景要走完整的写段 + 覆盖 + 删日志路径，且逻辑分支多。**用「快路径 + 保守兜底」换掉了「单一路径的简洁」**——恢复是低频高险操作，值得为它写分支。

## 边界与常见误解

**误解一：以为 `writeWAL` 让批量写入原子化。** 注释明写 "This does not make a batch atomic"——它只保证成功响应返回前 WAL 已落盘。崩溃在批量中途会恢复出批次前缀，不是整批回滚或整批提交。

**误解二：以为每条记录自带独立 CRC32。** 事实是链式校验：`checksumWriter` 的状态跨记录累加，后条的校验和包含前条状态；恢复侧从文件尾读种子接续，**必须从头顺序重放**才能逐条校验。

**误解三：以为校验失败会让整个桶启动失败。** 不会。`doRecord` 返回 `ErrInvalidChecksum` 后，`recoverFromWAL` 记下 `errRecovery` 继续走，`logReplayProblems` 记日志但不 fail open——前面完整记录照常恢复，只有残尾被跳过。

**误解四：以为所有 WAL 都能直接当 active。** 只有按文件名排序后最后一个、且 `replayIsFaithful` 为真、且没有 edit-ops sidecar 的日志才 `adoptAsActiveMemtable`；其余写成段。最后一个日志之所以特殊，是因为文件名编码了时间序。

**误解五：以为恢复时会往正在读的 WAL 里写。** 不会。`recoverFromWAL` 调 `cl.pause()`，`put`/`append`/`add` 开头检查 `paused` 直接返回 nil——否则边读边追加会污染正在恢复的日志。

**误解六：以为刷段失败后 close 再调会报错。** 不会。`closed` 字段让 `close()` 可重入；`flushAfterFailedFlush` 重试时能安全再关一次。

**误解七：以为太短的 WAL 会尝试恢复。** `walTooShortForRecord(size)` 判 `size < crc32.Size`（4 字节），这类文件连校验和都放不下，恢复侧直接 `os.Remove` 删除；size>0 时打 warning。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/lsmkv/commitlogger.go` | `memtableCommitLogger` / `lazyCommitLogger` | 日志接口与首次写才创建的懒壳 |
| `adapters/repos/db/lsmkv/commitlogger.go` | `writeEntry` / `CurrentCommitLogVersion` | 类型+版本+长度+载荷+CRC32 的记录编码 |
| `adapters/repos/db/lsmkv/commitlogger.go` | `newCommitLogger` | 从文件尾读种子接续校验链 |
| `adapters/repos/db/lsmkv/commitlogger.go` | `CommitType` 四种枚举 | 策略与设计载荷类型的对应 |
| `adapters/repos/db/lsmkv/memtable.go` | `put` / `writeWAL` | 先日志后内存；返回即持久不原子 |
| `adapters/repos/db/lsmkv/bucket_recover_from_wal.go` | `mayRecoverFromCommitLogs` | 扫目录、删空壳、按文件名排序 |
| `adapters/repos/db/lsmkv/bucket_recover_from_wal.go` | `recoverFromWAL` | 打开日志、pause、重放、三路结局 |
| `adapters/repos/db/lsmkv/bucket_recover_from_wal.go` | `adoptAsActiveMemtable` | 忠实重放的日志接管为 active |
| `adapters/repos/db/lsmkv/commitlogger_parser.go` | `doRecord` / `ErrInvalidChecksum` | 逐条校验 CRC32，识别半写记录 |
| `adapters/repos/db/lsmkv/commitlogger_parser_replace.go` | `doReplace` / `replaceCache` | 块内去重与分批落 memtable |
| `adapters/repos/db/lsmkv/memtable_flush.go` | `flush` | 段落盘后才删 WAL 的收尾顺序 |

## 参考

- [Weaviate 官方仓库：lsmkv 实现](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/lsmkv)：`commitlogger.go`、`bucket_recover_from_wal.go` 与全部 parser 的源码。
- [Weaviate 文档：存储架构](https://docs.weaviate.io/weaviate/architecture/storage)：WAL 与段文件分层的对外说明。
- [SQLite WAL 模式说明](https://www.sqlite.org/wal.html)：预写日志「先日志后数据」的通用原理对照。
- [CRC32 校验和原理](https://en.wikipedia.org/wiki/Cyclic_redundancy_check)：链式校验和与残缺记录检测的数学基础。

## 与主核 / AI 的关系

主核 `engine/db/` 的 WAL 按 LSN 推进、有可查询的恢复进度视图，Weaviate 的 WAL 用「文件名时间序 + 链式 CRC32 + 忠实重放判定」实现同类保证。对照这一页，五条工程启示：

1. **预写顺序是正确性的根基。** 日志先于内存、段先于日志删除——两处次序把崩溃窗口里的「数据至少在一层持久介质里」变成不变量。任何带恢复的系统都该先钉死这两个次序。
2. **把保证的边界写进注释。** "does not make a batch atomic" 这类诚实声明，比让调用方误以为有事务重要得多。给 agent 设计批量接口时，要明确「成功返回」到底承诺了什么。
3. **部分恢复要配显式告警。** 尾部残缺跳过但 `logReplayProblems` 留下痕迹——恢复的「不完整」若不能被发现，下次写就把错状态当真相继承了。
4. **校验链决定恢复只能顺序扫。** 链式 CRC32 让随机读取校验失效，也顺带保证了「后写覆盖前写」的语义顺序——设计与语义在这里是同一件事。
5. **恢复要看旁车状态。** edit-ops sidecar 改变「能否接管 active」的判定——恢复不是孤立动作，与并发的 drop/迁移操作共享状态时要显式协调，否则已删数据会在恢复里复活。
