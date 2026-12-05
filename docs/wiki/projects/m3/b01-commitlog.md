---
project: m3
feature: commitlog
title: 提交日志的写等待策略与 chunk 校验
page_type: feature
schema_version: 1
refs:
  - path: src/dbnode/persist/fs/commitlog/types.go
    symbols: [CommitLog, Strategy, FailureStrategy, LogEntry]
  - path: src/dbnode/persist/fs/commitlog/commit_log.go
    symbols: [commitLog, NewCommitLog, WriteBatch, RotateLogs, flushEvery, ErrCommitLogQueueFull]
  - path: src/dbnode/persist/fs/commitlog/writer.go
    symbols: [writer, chunkHeaderLen, fsChunkWriter, Write, Flush]
  - path: src/dbnode/persist/fs/commitlog/options.go
    symbols: [defaultStrategy, defaultFlushSize, defaultBlockSize, MaximumQueueSizeQueueChannelSizeRatio]
  - path: src/dbnode/persist/fs/commitlog/reader.go
    symbols: [NewReader, readLogEntry, readInfo]
---
## 一句话职责

commitlog 是 M3DB 的**崩溃恢复日志**（不是普通的 WAL 队列）：它把每次写以 msgpack 编码的 `LogEntry` 追加到一个带 chunk 头的文件里，重启时按块重放回内存缓冲。这一篇讲三件事：写入语义（**写等待**还是**写后端**）、队列上限与满了怎么办、以及每个 chunk 的 12 字节头（长度 + 两个 CRC32）如何让重放能判断损坏边界。它不负责决定何时轮转文件（那是 `flushManager`），也不负责重建之后的块文件（那是 `persist/fs` 的写路径）。

## 机制是什么

**两个正交的策略轴。** `Strategy` 只有两个值：`StrategyWriteWait`（注释：等这条写所在的缓冲 chunk 真正刷下去，才向调用方确认）与 `StrategyWriteBehind`（不等，立即返回）。`FailureStrategy` 有三个值：`FailureStrategyPanic`（I/O 出错直接 panic，注释写「This provides the only correct behavior for M3DB nodes」）、`FailureStrategyCallback`（交给回调决定 panic 还是忽略）、`FailureStrategyIgnore`（吞掉 I/O 错误）。**默认组合是 `defaultStrategy = StrategyWriteBehind` + `defaultFailureStrategy = FailureStrategyPanic`**——即「不等待」+「出错就崩」，这两个默认值合起来的含义是：正常路径极快，一旦持久化出问题立即停机而不是带着坏日志继续跑。

**队列是 channel + 原子计数，满了直接拒。** `commitLog` 内部有 `writes chan commitLogWrite`、`numWritesInQueue int64` 与 `maxQueueSize int64`。`writeWait` / `writeBehind` 都先 `atomic.AddInt64(&l.numWritesInQueue, numToEnqueue)`，若超过上限就**回滚计数**并返回 `ErrCommitLogQueueFull`；批对象在退货前必须 `Finalize()` 让它能回池。

**chunk 定长头 12 字节 = 4 + 4 + 4。** 三个常量名字就是布局：`chunkHeaderSizeLen`（载荷长度）、`chunkHeaderChecksumSizeLen`（长度字段的校验和）、`chunkHeaderChecksumDataLen`（载荷的校验和），`chunkHeaderLen` 是三者之和。字节序固定 `binary.LittleEndian`。`writer.write` 还有一条优化：如果当前缓冲里已有内容且剩下空间装不下这次的「长度前缀 + 载荷」，**先 flush 再递归重试**，注释写「Avoid writing across the checksum boundary if we can avoid it」——即不让一个逻辑条目跨两个 chunk。

**元数据不是每条都写。** `writer` 有一个 bitset `seen`（`defaultBitSetLength = 65536`），按 series 的 `UniqueIndex` 置位；只有第一次见到某个 series 时，才把 `schema.LogMetadata`（ID / Namespace / Shard / EncodedTags）用 `msgpack.EncodeLogMetadataFast` 编码进 `logEntry.Metadata`。这样同一 commitlog 文件里成千上万条数据点只带一次标签。

## 怎么实现的

**写入是三级流水。** ① `commitLog.WriteBatch` 把批包成 `writeOrWriteBatch` 交给 `writeFn`（即 `writeWait` 或 `writeBehind`）；② 写者 goroutine 从 `l.writes` channel 取出 `commitLogWrite`，调底层 `writer.Write` 逐条编码；③ `flushEvery(interval)` 定时器按 `defaultFlushInterval`（1 秒）把缓冲刷出去，超过 `defaultFlushSize`（64 KB）也触发刷。刷完后通过 `asyncResettableWriter.onFlush` 回调通知 `commitLog.onFlush`，那里再按策略决定是否唤醒等待中的 `writeWait`。

**写等待靠 WaitGroup + 回调，不靠轮询。** `writeWait` 建一个 `wg` 与一个 `completion func(callbackResult)`，把它塞进 `commitLogWrite.callbackFn` 后入队，最后 `wg.Wait()`。写者侧在 chunk 落盘（必要时含 fsync）后调用 `callbackFn`，把 `result.err` 写回并 `wg.Done()`。**回调只传一个错误值**，没有超时——若 chunk 永远不刷，这个写就永远挂着，这是「写等待」的固有代价。

**fsync 由策略决定。** `openWriters` 里有一行 `shouldFsync := opts.Strategy() == StrategyWriteWait`，`fsChunkWriter` 结构体里也有独立的 `fsync bool` 字段；只有写等待策略下才在每次 chunk 写完后 `fd.Sync()`。写后端策略省掉了这次系统调用，代价是「返回成功不代表落盘」。

**轮转是显式的、由外部触发。** `RotateLogs()` 关掉当前 writer、`NextFile` 拿新文件名、开新 writer，并把旧文件的 `persist.CommitLogFile`（含路径）返回给调用方——`flushManager` 拿这个返回值去配对 snapshot。`ActiveLogs()` 则返回当前活跃文件列表，用于重放。文件名里带时间与索引，`files.go` 的 `SortedCommitLogFiles` 保证按 `commitlogsByTimeAndIndexAscending` 排序，重放顺序确定。

**读取侧逐 chunk 校验。** `reader.Open` 先 `readInfo` 读 `schema.LogInfo`（含 blockSize 等），`Read` 循环调 `readLogEntry`：先读长度，再用存下来的两个校验和验证长度字段与载荷，任一不符即判损坏。`resizeBufferOrGrowIfNeeded` 按需扩缓冲，避免每个条目都分配。

**每个文件开一个 chunk writer 而不是共享。** `fsChunkWriter` 持有自己的 `buff []byte`（长度 `chunkHeaderLen`）与 `fd`，`Write` 里用 `append(w.buff[:chunkHeaderLen], p...)` 把头和载荷拼成一次 `fd.Write`——注释写「Combine buffers to reduce to a single syscall」。

## 关键取舍

**源码事实：** `defaultStrategy = StrategyWriteBehind`、`defaultFailureStrategy = FailureStrategyPanic`；`MaximumQueueSizeQueueChannelSizeRatio = 8.0`，`defaultBacklogQueueSize = 1024 * runtime.GOMAXPROCS(0)`，`defaultBacklogQueueChannelSize` 由前者除以后者得到；`FailureStrategyPanic` 的注释明确写「the only correct behavior for M3DB nodes」；`chunkHeaderLen` 由三个 4 字节字段相加；`writer.write` 在空间不足时先 flush 再递归；`defaultReadConcurrency = 4`。

**架构推论：**
- **默认「不等待」是一个明确的性能押注。** 写后端策略下 `commitLog.WriteBatch` 返回 nil 只代表「入队成功」，真正的持久化在 1 秒或 64 KB 之后。这意味着进程被 kill -9 时最多丢一个 chunk；而 `FailureStrategyPanic` 保证「宁可停机也不带坏日志跑」，两者配对形成「丢少量数据但绝不产生不一致」的可用性取向。
- **队列上限用「积压条数」而不是「字节数」。** `defaultBacklogQueueSize` 是 `1024 × GOMAXPROCS`，即按核数线性放大。按条数而非字节计量，让上限在不同大小的数据点下语义一致，但也意味着大 annotation 的写能撑爆内存而不触发限流。
- **两个校验和是分工明确的。** 校验长度字段是为了在载荷损坏时还能知道「该跳过多少字节」；校验载荷是为了在长度可信时判断内容完整性。只做一个的话，一种损坏模式会导致重放无法继续。
- **元数据去重用 bitset 而不是 map。** `seen` 是定长 bitset，`defaultBitSetLength = 65536`；超出这个范围的 `UniqueIndex` 会被截断语义处理。这换来了零分配与 O(1) 判断，代价是「超过 65536 个 series 的文件里元数据会被重复写」。

**而有一处主核明显更强：** 主核 `engine/db/` 的 WAL 是**带 LSN 与组提交的**：`wal/wal_hdr.h` 定义帧头，`wal/wal_group.c` 把多个事务的帧攒成一次 `write + fsync` 再统一唤醒等待者，`wal/recovery.c` 按 LSN 顺序重放并在末尾做截断校验。**「返回即持久」是主核的默认语义，不需要配置**。M3DB 的 commitlog 把这件事变成了策略选项，默认还是「不等」；而它的组提交只是「1 秒或 64 KB 攒一批」，没有 LSN 概念，因此重放只能靠「文件按时间与索引排序 + 逐 chunk 顺序读」，无法表达「某条写已提交但后续未提交」这种粒度。主核的 `recovery.c` 能精确到「最后一条完整帧」，M3DB 只能精确到「最后一个完整 chunk」。

## 源码落点

- `src/dbnode/persist/fs/commitlog/types.go` —— `Strategy`（`StrategyWriteWait` / `StrategyWriteBehind`）与 `FailureStrategy`（`FailureStrategyPanic` / `FailureStrategyCallback` / `FailureStrategyIgnore`）两组枚举的完整注释、`CommitLog` 接口、`LogEntry` 与 `LogEntryMetadata` 结构、`Iterator` / `IteratorOpts`、`FileFilterPredicate`。
- `src/dbnode/persist/fs/commitlog/commit_log.go` —— `commitLog` 结构（`writes` channel / `numWritesInQueue` / `maxQueueSize` / `flushState` / `writerState`）、`NewCommitLog` 的装配、`WriteBatch` → `writeFn`、`writeWait` 与 `writeBehind` 的队列上限判定与 `ErrCommitLogQueueFull`、`flushEvery` 定时刷、`RotateLogs` / `ActiveLogs`、`onFlush` 与 `flushState.setLastFlushAt`。
- `src/dbnode/persist/fs/commitlog/writer.go` —— `chunkHeaderSizeLen` / `chunkHeaderChecksumSizeLen` / `chunkHeaderChecksumDataLen` / `chunkHeaderLen` 四个常量、`defaultBitSetLength = 65536`、`defaultEncoderBuffSize = 16384`、`writer.Write` 的 `seen` bitset 元数据去重、`writer.write` 的跨 chunk 规避、`fsChunkWriter.Write` 的 `append(w.buff[:chunkHeaderLen], p...)` 单次系统调用与 `w.fsync` 分支。
- `src/dbnode/persist/fs/commitlog/options.go` —— `defaultStrategy`、`defaultFailureStrategy`、`defaultFlushInterval`、`defaultFlushSize`、`defaultBlockSize`、`defaultReadConcurrency`、`MaximumQueueSizeQueueChannelSizeRatio = 8.0`、`defaultBacklogQueueSize = 1024 * runtime.GOMAXPROCS(0)`。
- `src/dbnode/persist/fs/commitlog/reader.go` —— `NewReader`、`reader.Open` 读 `schema.LogInfo`、`readLogEntry` 的长度 + 双校验和验证、`namespaceIDReused` 的 ID 复用、`resizeBufferOrGrowIfNeeded`。
- `src/dbnode/persist/fs/commitlog/files.go` —— `NextFile`、`ReadLogInfo`、`Files` 与 `SortedCommitLogFiles` 的排序保证。

## 参考

- [M3DB 官方文档：提交日志](https://m3db.io/docs/architecture/commitlog/)
- [M3DB 官方文档：故障恢复](https://m3db.io/docs/operational_guide/recovery/)
- [msgpack 序列化规范](https://github.com/msgpack/msgpack/blob/master/spec.md)
- [m3db/m3 GitHub 仓库](https://github.com/m3db/m3)

## 与主核 / AI 的关系

主核 `engine/db/` 的 WAL 有 `wal_hdr.h` 的 32 字节文件头（五个字段逐一校验）、`wal_group.c` 的分组 fsync、`wal_flushed_lsn` / `wal_last_lsn` 的显式 LSN 记账，以及 `recovery.c` 的按 xid 扫描重放；M3DB 的 commitlog 用「长度 + 双校验和的 12 字节 chunk 头 + 1 秒/64 KB 刷缓冲」回答同类问题。对照两者，给 agent 五条工程启示：

1. **「返回成功」的语义必须显式可选，且默认值要写进注释。** M3DB 把「等刷盘」与「不等」做成 `Strategy` 两个值，默认 `StrategyWriteBehind`。主核的 `wal_fsync` 若将来加异步模式，必须同样把默认语义与实际保证并列写清，并在文档里标出「返回 nil 不代表持久」。
2. **校验通道要能区分「长度坏了」与「内容坏了」。** `chunkHeaderChecksumSizeLen` 与 `chunkHeaderChecksumDataLen` 各管一段，才能在载荷损坏时仍知道边界。主核 `wal_hdr.c` 的五字段校验面对的是文件头，而记录级的这层区分目前只有单层 CRC——若要在截断恢复上做得更细，需要长度与内容两个独立校验。
3. **队列上限按「条数 × 核数」而不是固定值。** `defaultBacklogQueueSize = 1024 * GOMAXPROCS(0)` 让上限随机器规模放大，同时用 `MaximumQueueSizeQueueChannelSizeRatio = 8.0` 保持 channel 容量与上限的比例。主核若给 `wal_group` 加积压上限，也应当有一个「上限与 channel 容量的比例常量」，否则两个数字会各自漂移。
4. **失败策略要枚举化，不要散在 `if err != nil` 里。** `FailureStrategyPanic` / `Callback` / `Ignore` 三档加一条「M3DB 节点只有 Panic 是正确的」的注释，是这类决定的正确记录方式。主核 `common/error.h` 里若有「致命 / 可重试 / 可忽略」的语义分层，应当与其 `E_*` 码表一一对应。
5. **重复元数据要用定长结构去重，并写明上限。** `seen` 是 `defaultBitSetLength = 65536` 的 bitset，超出就会重复写元数据。主核若做「同一事务多次写同页只记一次」的优化，同样需要把去重结构的容量上限写进注释，否则超过上限后行为会静默变化。
