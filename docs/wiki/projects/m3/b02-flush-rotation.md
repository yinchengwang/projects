---
project: m3
feature: flush-rotation
title: flush 管理器的四段顺序与 block 轮转
page_type: feature
schema_version: 1
refs:
  - path: src/dbnode/storage/flush.go
    symbols: [flushManager, Flush, dataWarmFlush, dataSnapshot, indexFlush, namespaceFlushTimes]
  - path: src/dbnode/retention/times.go
    symbols: [FlushTimeStart, FlushTimeEnd]
  - path: src/dbnode/persist/fs/files.go
    symbols: [FileSetFile, ReadInfoFiles, DataFiles, FilesetPathFromTimeAndIndex]
  - path: src/dbnode/persist/fs/write.go
    symbols: [NewWriter, WriteAll, writeIndex, writeInfoFileContents, writeCheckpointFile]
  - path: src/dbnode/storage/series/buffer.go
    symbols: [dbBuffer, BufferBucketVersions, WarmFlush, writableBucketVersion, bucketVersionsAtCreate]
---
## 一句话职责

`flushManager` 是 M3DB 把「内存里的数据」变成「磁盘上的文件集」的总调度：一次 tick 里按**固定顺序**做完 warm flush、commitlog 轮转、snapshot、index flush，并用一个状态机挡住并发。它决定「哪些时间块该刷」（读 `retention.FlushTimeStart/End`）、「刷出来叫什么名字」（fileset 文件名由 blockStart + volumeIndex 拼出）、「什么算刷成功」（checkpoint 文件存在）。它不决定单条 series 的缓冲怎么合并（那是 `series/buffer.go` 的 `WarmFlush`），也不决定日志怎么写（那是 commitlog）。

## 机制是什么

**四段有严格先后，顺序本身就是语义。** `Flush` 的注释写得极明确：先对所有 namespace 做 warm flush，再轮转 commitlog，再 snapshot，最后 index flush。三条理由：① 分两轮循环是为了指标能打出干净的分段（所有 flush 一起、所有 snapshot 一起）；② flush 语义上优先于 snapshot；③ **同一个 `shard/blockStart` 必须先尝试 flush 再尝试 snapshot**，否则 snapshot 会把本来可 flush 的块之未刷数据也快照一遍（注释：`which would be wasteful if the block is already flushable`）。

**状态机四态，用来互斥。** `flushManagerIdle` → `flushManagerNotIdle`（占位，还没开始具体动作）→ `flushManagerFlushInProgress` / `flushManagerSnapshotInProgress` / `flushManagerIndexFlushInProgress`。`Flush` 入口先 `Lock`，若 `state != flushManagerIdle` 立即返回 `errFlushOperationsInProgress`；成功后 `defer m.setState(flushManagerIdle)`。`flushManagerNotIdle` 这个中间态存在的意义在注释里：`to protect the flush manager from concurrent use when we haven't begun either a flush or a snapshot`。

**时间区间由保留期参数算出，不靠遍历磁盘。** `namespaceFlushTimes` 先用 `flushRange` 得 `earliest, latest = retention.FlushTimeStart(rOpts, curr), retention.FlushTimeEnd(rOpts, curr)`，再 `timesInRange(earliest, latest, blockSize)` 得到候选块开始时间，最后用 `ns.NeedsFlush(t, t)` 过滤。`FlushTimeStart` 的实现就是 `t.Add(-retentionPeriod).Truncate(blockSize)`，`FlushTimeEnd` 是 `t.Add(FutureRetentionPeriod()).Add(-BufferPast())` 再交给 `FlushTimeEndForBlockSize` 减一个 blockSize 后 truncate——**即「不刷当前块」是硬编码在公式里的**。

**一个 block 对应一组 fileset 文件。** `fs.go` 里把后缀声明成常量：`InfoFileSuffix = "info"`、`DigestFileSuffix = "digest"`、`CheckpointFileSuffix = "checkpoint"`，以及 `index` / `summaries` / `bloomfilter` / `data` / `metadata`（这些是小写未导出的）。文件名模式是 `fileset-<数字>-<小写字母>.db`（`filesetFilePattern` 由 `filesetFilePrefix` + `separator` + `anyNumbersPattern` + `separator` + `anyLowerCaseCharsPattern` + `fileSuffix` 拼出），`FilesetPathFromTimeAndIndex` 按 `blockStart` 与 `volumeIndex` 生成路径。

**snapshot 与 flush 共用同一个 writer，但多一个快照身份。** `dataSnapshot` 先生成 `snapshotID := uuid.NewUUID()` 与 `pm.StartSnapshotPersist(snapshotID)`，把块写到 `snapshots/` 目录，结束时调 `snapshotPersist.DoneSnapshot(snapshotID, rotatedCommitlogID)`——**把「这份快照对应哪个 commitlog 文件」记下来**，这样重放时知道从哪个日志接续。

## 怎么实现的

**warm flush 的写入顺序是 data → 索引相关文件 → info → digest → checkpoint。** `writer.WriteAll` 把一条 series 的所有段写成连续的字节，并累积一条 `indexEntryWithMetadata`（含 `index` / `dataFileOffset` / `size` / `dataChecksum`）；`writer.Close` 里调 `close()` 写 index / summaries / bloomfilter / info / digest，最后**只有全程无错才写 checkpoint 文件**——注释原文：`only write out the checkpoint file if there are no errors encountered between calling writer.Open() and writer.Close()`。`writeCheckpointFile` 只做一件事：把 digest 的 `Sum32` 写进 `.checkpoint` 文件。**「checkpoint 存在」因此等价于「这个 fileset 完整」**，读取侧 `FileSetFile.HasCompleteCheckpointFile` 就靠它。

**index 与 summaries 是两级跳表。** `writeIndexWithEncodedTags` 把 `schema.IndexEntry{Index, ID, Size, Offset, DataChecksum, EncodedTags}` 逐条编码追加到 index 文件；`writeSummariesFileContents(summaryEvery)` 每隔 `summaryEvery` 条写一条 `schema.IndexSummary{Index, ID, IndexEntryOffset}`。这样按 ID 查数据有两条路：走 summaries 粗定位再在 index 里线性找，或走 bloomfilter 先排除。`writeInfoFileContents` 把 `BlockStart` / `VolumeIndex` / `SnapshotTime` / `SnapshotID` / `BlockSize` / `Entries` / `MajorVersion` 一次性写进 `.info`，供打开时免扫描。

**flush 与 snapshot 的块集合算法不同。** `namespaceFlushTimes` 用 `NeedsFlush` 严格过滤「真的需要刷的块」；`namespaceSnapshotTimes` 则**全部候选都返回**（`filterTimes` 的谓词直接 `return true`），注释解释：`Snapshot everything since to account for cold writes/blocks`。也就是说 snapshot 不挑块，它负责把冷写（落在已 flush 块上的迟到写入）也追上。

**每段各自开一个 persist 会话。** `dataWarmFlush` 调 `pm.StartFlushPersist()`、结尾 `flushPersist.DoneFlush()`；`dataSnapshot` 调 `StartSnapshotPersist(snapshotID)` + `DoneSnapshot`；`indexFlush` 调 `StartIndexPersist()`。**persist manager 通过这些成对的 Start/Done 在进程级记账**，保证同一时刻只有一类落盘在进行。

**单个 series 的 flush 是「合并成一条流再持久化」。** `dbBuffer.WarmFlush` 先 `bucketVersionsAt(blockStart)`，再 `buckets.mergeToStreams(ctx, streamsOptions{filterWriteType: true, writeType: WarmWrite})`——**只取 warm 写**，注释说明 cold 写要等压缩周期。绝大多数情况 `len(streams) == 1`；若有多个流（上一次 flush 中途失败留下的旧 version bucket），则 `mergeStreamsToEncoder` 合成一条再落盘。成功后 `bucket.version = 1`，注释：`WarmFlushes only happen once per block, so it makes sense to always set this to 1`。空段视为不存在（`FlushOutcomeBlockDoesNotExist`）。

**缓冲用「块开始时间 → 多版本桶」两层结构，并带一个 2 项 LRU。** `bucketsCacheSize = 2`、`writableBucketVersion = 0`、`optimizedTimesArraySize = 8`。`bucketVersionsAtCreate` 建桶后同时 `inOrderBlockStartsAdd` 维护有序时间轴；`putBucketVersionsInCache` / `removeBucketVersionsInCache` 维护那个 2 项数组——**只缓存最近两个块**，因为写入几乎总落在当前块与前一个块。

## 关键取舍

**源码事实：** `Flush` 里 `RotateLogs` 失败就不做 snapshot（`else` 分支只记错误），即**没有新日志文件就没有快照**；`namespaceSnapshotTimes` 的过滤谓词直接 `return true` 并附注 `NB(bodu): Snapshot everything since to account for cold writes/blocks`；`writer.Close` 的 checkpoint 写入被包在「w.err 为 nil」之后；`flushManagerMetrics` 里专门有一个 `maxBlocksSnapshottedByNamespace` 并注释 `This is a "debug" metric for making sure that the snapshotting process is not overly aggressive`；`FlushTimeEndForBlockSize` 是 `t.Add(-blockSize).Truncate(blockSize)`；`bucketsCacheSize = 2`。

**架构推论：**
- **「顺序」承担了正确性，不是性能优化。** 先 flush 再 snapshot 是为了避免重复写；先 snapshot 再 index flush 是因为索引 flush 要依赖已确定的块集合；commitlog 轮转夹在中间，是因为快照必须与某个日志文件配对。任何一处换序都会导致「刷了不该刷的」或「重放接不上」。
- **checkpoint 是「文件集完整性」的唯一判据，而不是校验和。** 校验和只能说明字节没坏，不能说明「index、bloomfilter、info 都写完了」。用一个独立的空文件做提交标记，是最省的原子性手法——代价是它只能表达「全有或全无」，不能表达进度。
- **snapshot 不挑块，是刻意的浪费。** 冷写可能落在任意历史块，若要精确挑块就得扫描每个块的版本状态；直接全刷一遍更简单，代价是 I/O 放大。那条 `maxBlocksSnapshottedByNamespace` 的 debug 指标正是为了盯住这个代价。
- **2 项 LRU 是对访问局部性的赌注。** 只缓存两个块意味着「写历史块」时会 miss 并重建桶。对时序库来说这笔赌注很划算，因为它假定绝大多数写落在当前块。

**而有一处主核明显更强：** 主核 `engine/db/` 的落盘是**页级、带 WAL 前置的**：`storage/pager.c` 的 `pager_frame` 管理固定大小的页，脏页在 `wal/wal_group.c` 的组提交之后才允许回写，回写由 checkpoint 推进 `wal_flushed_lsn`，崩溃恢复只需从该 LSN 之后重放。**「哪些数据已持久」由一个单调递增的 LSN 精确表达**。M3DB 这里没有 LSN：warm flush 的进度靠「块开始时间 + version bucket」，snapshot 的进度靠「uuid + 配对的 commitlog 文件」，索引的进度靠 `.info` 里的 `Entries` 计数。三者是**三套独立的进度表示**，任何一套对不上都要靠 `CleanupCorruptedFileSets` / `CleanupDuplicateFileSets` 这类修补逻辑兜底。主核若要回答「这个库恢复到哪了」，读一个 `wal_flushed_lsn` 即可；M3DB 要读 `.checkpoint` 存在性、`.info` 的 `BlockStart`、以及 `fs_merge_with_mem` 的比对结果三处。

## 源码落点

- `src/dbnode/storage/flush.go` —— `flushManager` 的字段（`database` / `commitlog` / `pm` / `state` / `lastSuccessfulSnapshotStartTime`）、四个状态常量与 `setState`、`Flush` 的四段编排与「先 flush 后 snapshot」注释、`dataWarmFlush` / `dataSnapshot` / `indexFlush` 三个段落各自成对的 `StartFlushPersist` / `DoneFlush` 与 `StartSnapshotPersist` / `DoneSnapshot`、`flushRange` / `namespaceFlushTimes` / `namespaceSnapshotTimes` / `flushNamespaceWithTimes`、`LastSuccessfulSnapshotStartTime`。
- `src/dbnode/retention/times.go` —— 只有四个函数：`FlushTimeStart`（转调 `FlushTimeStartForRetentionPeriod`，实现为 `t.Add(-retentionPeriod).Truncate(blockSize)`）、`FlushTimeStartForRetentionPeriod`、`FlushTimeEnd`（先加未来保留期、减 bufferPast，再交给 `FlushTimeEndForBlockSize`）、`FlushTimeEndForBlockSize`（`t.Add(-blockSize).Truncate(blockSize)`）。
- `src/dbnode/persist/fs/fs.go` —— 后缀常量集中处：`InfoFileSuffix = "info"`、`DigestFileSuffix = "digest"`、`CheckpointFileSuffix = "checkpoint"`，以及未导出的 `indexFileSuffix` / `summariesFileSuffix` / `bloomFilterFileSuffix` / `dataFileSuffix` / `metadataFileSuffix`、文件名模式 `filesetFilePattern` 与分隔符 `separator = "-"`。
- `src/dbnode/persist/fs/files.go` —— `FileSetFile` 结构（`ID` / `AbsoluteFilePaths` / `CachedSnapshotTime` / `CachedSnapshotID` / `CachedHasCompleteCheckpointFile`）、`HasCompleteCheckpointFile` 与 `evalHasCompleteCheckpointFile` 的三态 `LazyEvalBool`、`InfoFilePath` / `SnapshotFilepath`、`ReadInfoFiles`、`DataFiles` / `SnapshotFiles` / `IndexSnapshotFiles`、`FilesetPathFromTimeAndIndex`、目录常量 `dataDirName` / `indexDirName` / `snapshotDirName` / `commitLogsDirName`。
- `src/dbnode/persist/fs/write.go` —— `NewWriter`、`WriteAll` 累积 `indexEntryWithMetadata`、`writeIndex` / `writeIndexWithEncodedTags` 写 `schema.IndexEntry`、`writeSummariesFileContents` / `writeSummariesEntry` 的 `summaryEvery` 抽样、`writeBloomFilterFileContents`、`writeInfoFileContents` 的 `schema.IndexInfo`、`Close` 里 checkpoint 的「无错才写」、`writeCheckpointFile`。
- `src/dbnode/storage/series/buffer.go` —— `dbBuffer`、`BufferBucketVersions`、`WarmFlush` 的 `filterWriteType: WarmWrite`、`bucketVersionsAtCreate`、`putBucketVersionsInCache` / `removeBucketVersionsInCache` 的 2 项缓存、常量 `bucketsCacheSize = 2` / `writableBucketVersion = 0` / `optimizedTimesArraySize = 8`。

## 参考

- [M3DB 官方文档：存储架构](https://m3db.io/docs/architecture/storage/)
- [M3DB 官方文档：数据保留与块轮转](https://m3db.io/docs/operational_guide/retention/)
- [M3DB 官方文档：快照与恢复](https://m3db.io/docs/operational_guide/snapshot/)
- [m3db/m3 GitHub 仓库](https://github.com/m3db/m3)

## 与主核 / AI 的关系

主核 `engine/db/` 用 `pager.c` 的页级脏页 + `wal_flushed_lsn` 单调推进来表达持久化进度；M3DB 用「块时间 + version bucket + `.checkpoint` + `.info` 的 Entries」四套独立标记。对照两者，给 agent 五条工程启示：

1. **多步落盘必须有一个「提交标记文件」。** `writeCheckpointFile` 只做一件事：把 digest 的 `Sum32` 写进独立文件，且只在全程无错时才写。主核的 `pager_frame.c` 若做「整表导出」这类多文件产物，也应当用独立标记文件而不是「最后一个文件写完即成功」。
2. **顺序依赖要写进注释，而不是靠人记住。** `Flush` 里那三条理由（分段指标、flush 优先、避免浪费快照）是这段 60 行代码唯一可审查的形式化说明。主核 `heap_compact.c` 里的多阶段顺序（搬迁 → 更新目录 → 回收页）也应当有等价注释。
3. **时间区间从参数算，不要从磁盘扫。** `FlushTimeStart` / `FlushTimeEnd` 是纯函数，给定 `retentionPeriod` / `blockSize` / `bufferPast` 就能算出该刷哪些块。主核若要实现按时间分区的清理，同样应当先有纯函数再谈扫描，否则清理逻辑会与目录布局耦合。
4. **互斥状态要多一个「占位态」。** `flushManagerNotIdle` 的存在让「已进入但还没开始具体动作」这个窗口也被占住。主核的 `common/latch.h` 只有加锁/解锁，若在 `catalog_load.c` 这类初始化路径上需要「已开始但类型未定」的状态，就缺这一层。
5. **「完整性」与「正确性」要分开判。** checkpoint 判完整性，digest 判字节正确，`.info` 的 Entries 判条目数。主核的 `common/crc.c` 只解决字节正确；若要判断「一个导出产物是否完整」，还需要独立的完成标记。
