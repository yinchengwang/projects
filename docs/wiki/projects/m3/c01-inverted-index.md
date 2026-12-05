---
project: m3
feature: inverted-index
title: 倒排索引 block 状态机与可变段合并
page_type: feature
schema_version: 1
refs:
  - path: src/dbnode/storage/index.go
    symbols: [nsIndex, newNamespaceIndex, WriteBatch, BackgroundCompact, flushBlock]
  - path: src/dbnode/storage/index/block.go
    symbols: [NewBlock, Seal, EvictMutableSegments, QueryWithIter, NeedsMutableSegmentsEvicted]
  - path: src/dbnode/storage/index/mutable_segments.go
    symbols: [mutableSegments, backgroundCompactWithLock, foregroundCompactWithBuilder, NeedsEviction]
---
## 一句话职责

`nsIndex` 是 namespace 级的**倒排索引**：它按时间块（index block）把「标签 = 值」的倒排组织成内存可变段 + 已落盘 FST 段两层，回答两类查询——「满足这些标签匹配的 series ID 有哪些」与「这些 series 的标签值分布如何（聚合）」。这一篇讲三件事：block 的三态生命周期（open / sealed / closed）、可变段的**前台上写 + 后台上合并**双路径、以及冷写（落在已封块上的迟到写入）如何在块被封之后仍能进索引。它不负责 FST 文件的字节格式（那是 `m3ninx/index/segment/fst`），也不负责查询的语义解析。

## 机制是什么

**block 是一个三态状态机，写入权限随状态收窄。** `blockStateOpen` → `blockStateSealed` → `blockStateClosed`。`Seal()` 只允许从 open 进 sealed，否则返回格式化错误 `errUnableToSealBlockIllegalStateFmtString`；`WriteBatch` 在 sealed 时**不拒写**，而是把它路由到 `coldMutableSegments` 的最后一个段（注释：`ColdWrites get persisted to disk via the compaction cycle`）；到 closed 才真正拒写，错误由 `writeBatchErrorInvalidState` 分三支给出（closed / sealed / unknown，其中 unknown 分支还会 `instrument.EmitAndLogInvariantViolation` 报不变量违例）。

**两层段结构：可变段与 FST 段。** `mutableSegments` 内部并列 `foregroundSegments` 与 `backgroundSegments` 两个 `[]*readableSeg`，读路径 `AddReaders` 依次把两层都转成 `segment.Reader` 追加进结果；`Len()` 是两层之和；`NeedsEviction()` 只要任一段 `Size() > 0` 就返回真。**前台不可读、后台可读**——新的文档先写进 memory builder，必须压成 FST 段之后才能被查询看到，这一步由 `foregroundCompactWithBuilder` 完成。

**压缩是「规划 → 执行」两段，且有两个独立的 planner。** `backgroundCompactWithLock` 用 `compaction.NewPlan(segs, opts.BackgroundCompactionPlannerOptions())`，`foregroundCompactWithBuilder` 用 `ForegroundCompactionPlannerOptions()`。前者还有一条**前置的 GC 规划**：对每个后台段先判断 `segmentAnyInactiveSeries(seg.Segment())`（该段是否有已被淘汰的 series），只有真的有才建 GC 任务。

**合并会被「正在 GC」的段挡住。** `backgroundCompactWithLock` 建段列表时跳过 `seg.garbageCollecting` 的段，注释：`Do not try to compact something that we are background garbage collecting documents from (that have been phased out).`——即一个段同一时刻只能被一种清理动作处理。

## 怎么实现的

**一次写入必然伴随一次前台压缩。** `mutableSegments.WriteBatch` 的流程是：加锁 → 检查 `state == mutableSegmentsStateClosed` → 检查 `compactingForeground`（并发写同一 block 直接返回 `errUnableToWriteBlockConcurrent`）→ `allocLazyBuilderAndCompactorsWithLock(m.writeIndexingConcurrency)` 惰性分配 builder 与 compactors → 置 `compactingForeground = true` → **解锁** → 把 `inserts.PendingDocs()` 的每篇文档挂上 `OnIndexSeries`（为了日后 recall）→ `segmentBuilder.Reset()` 后 `InsertBatch(..., AllowPartialUpdates: true)` → 若 `len(builder.Docs()) == 0` 直接返回 → 调 `foregroundCompactWithBuilder(segmentBuilder)` → 成功后 `m.metrics.activeBlockIndexNew.Inc(int64(n))`。defer 里重新加锁清 `compactingForeground` 并 `cleanupForegroundCompactWithLock`。

**前台压缩强制「第一个任务必须包含 builder」。** `foregroundCompactWithBuilder` 先把 builder 包装成 `compaction.Segment{Age: 0, Type: segments.MutableType, Builder: builder}` 排在首位，再接上现有前台段（`Type: segments.FSTType`），然后校验两条：`len(plan.Tasks) == 0` → `errForegroundCompactorNoPlan`；`taskNumBuilders(plan.Tasks[0]) != 1` → `errForegroundCompactorBadPlanFirstTask`。注释解释了为什么：第一个任务不 reset builder，后续任务才能安全 reset。执行前还会 `maybeMoveForegroundSegmentsToBackgroundWithLock(plan.UnusedSegments)` 把没参与本次合并的前台段挪到后台。

**查询是一次迭代器遍历，不复制结果集。** `QueryWithIter` 走 `queryWithSpan`，结束后若 `iter.Done()` 则用 `iter.Counts()` 把命中的文档数与 series 数记进 `queryDocsMatched` / `querySeriesMatched` 两个直方图。**索引查询的出口是迭代器而不是切片**，这是它能处理「百万 series 匹配」而不爆内存的原因。

**落盘按「卷 + shard 范围」组织。** `flushBlock` 先 `IndexClaimsManager().ClaimNextIndexFileSetVolumeIndex(ns, blockStart)` 抢下一个卷号，再 `flush.PrepareIndex(persist.IndexPrepareOptions{... IndexVolumeType: idxpersist.DefaultIndexVolumeType, VolumeIndex: volumeIndex})`，然后 `flushBlockSegment` 用 `builder.Reset()` + 分批 `FetchBlocks`（`batchSize = defaultFlushDocsBatchSize`）把每个 shard 的文档重新装进 builder，最后 `preparedPersist.Close()` 返回不可变段。**索引落盘不是「把内存段拷出去」，而是「按 shard 重新读一遍文档再重建段」**，因此 flush 需要遍历数据块。

**冷写段是一组、不是一个。** `block.coldMutableSegments` 是切片，`WriteBatch` 写在 sealed 态时取 `coldMutableSegments[len-1]`；`EvictColdMutableSegments` / `NeedsColdMutableSegmentsEvicted` / `RotateColdMutableSegments` 三个方法成对存在，说明冷写段会被轮换（攒满一批再整体淘汰）。

**淘汰必须等块封住。** `EvictMutableSegments` 与 `EvictColdMutableSegments` 都以 `b.state != blockStateSealed` 为前置条件，否则返回格式化错误；`NeedsMutableSegmentsEvicted` 则只看「有没有非空的可变段」而不看状态。

## 关键取舍

**源码事实：** `defaultQueryDocsBatchSize = 256` 与 `defaultAggregateResultsEntryBatchSize = 256`；`compactDebugLogEvery = 1`（每次压缩都打 debug 日志）；`mmapIndexBlockName = "mmap.index.block"`；`WriteBatch` 在 sealed 态路由到冷写段而**不是拒绝**；`foregroundCompactWithBuilder` 对 plan 有两条强校验（非空、首任务恰好一个 builder）；`backgroundCompactWithLock` 跳过 `garbageCollecting` 的段；`EvictMutableSegments` 前置要求 `blockStateSealed`；`ErrUnableReportStatsBlockClosed` 用于 `Stats` 的状态检查。

**架构推论：**
- **「前台不可读」是一个刻意的可见性延迟。** 新文档写进 memory builder 后必须压成 FST 段才能查，因此存在「数据已写入、标签还查不到」的窗口。这与 `writeBatch` 里「集中补索引」的设计是同一条取向：**索引路径为吞吐让路，可见性允许微延迟**。
- **两套 planner 是因为两类段性质不同。** 前台段是「刚写入的热数据，数量少但增长快」，后台段是「历史 FST 段，数量多且要判活」。用同一个规划器必然要让参数同时迁就两种形态，拆开的代价是两套参数需要各自调优。
- **GC 与 compaction 互斥而不并行。** 跳过 `garbageCollecting` 段的原因很实在：一个段正被扫描淘汰文档时，若同时被合并进新段，新段会带上本该淘汰的文档。用「标记 + 跳过」代替锁。
- **索引落盘要重读数据块，这决定了索引 flush 的成本模型。** `flushBlockSegment` 里对每个 shard 分批 `FetchBlocks` 再 `InsertBatch`，意味着索引 flush 的 I/O 与数据块数量成正比，而不是与内存段规模成正比。这解释了为什么 `indexFlush` 在 `flushManager` 里排在最后——它最慢。

**而有一处主核明显更强：** 主核 `engine/db/` 的 B-tree 索引是**原地更新、页内分裂**的：`index/btree_insert.c` 在叶子页内插入或分裂，`index/btree_delete.c` 就地删除并合并，`index/index_key.c` 一处定义比较规则，MVCC 版本由 `txn/mvcc.c` 在元组头上打标记。**「删一条索引项」是一次就地写**，代价可预测。M3DB 这里的删除是「标记 series 为非活跃 + 后台 GC 时重建整个段」——`segmentAnyInactiveSeries` 判断就是为了这一步。同一个「删掉一个 series 的索引」，主核是 O(log n) 的一次页写，M3DB 是**异步重建一整个 FST 段**。此外主核的索引与数据在同一事务里可见性一致，M3DB 的索引有「内存 builder 未压成段则不可查」的窗口——这是两套系统对「索引是什么」的根本分歧：主核把索引当作数据的一部分，M3DB 把索引当作数据的**派生产物**。

## 源码落点

- `src/dbnode/storage/index.go` —— `nsIndex` 结构（`state` / `activeBlock` / `blocksByTime` / `insertQueue`）、`newNamespaceIndex` 系列构造函数、`WriteBatch` 与 `WritePending` 两条写入入口、`writeBatchForBlockStart` 的块路由、`BackgroundCompact` 遍历 `activeBlock` 与 `blocksByTime` 逐个转发、`flushableBlocks` 与 `canFlushBlockWithRLock` 的可刷判定、`flushBlock` / `flushBlockSegment` 的「抢卷号 → PrepareIndex → 按 shard 重读文档 → Close 返回不可变段」、`AssignShardSet` / `shardsFilterID`、`CleanupExpiredFileSets` / `CleanupCorruptedFileSets` / `CleanupDuplicateFileSets` 三条清理路径、`DebugMemorySegments`。
- `src/dbnode/storage/index/block.go` —— `blockState` 三态与 `String()`、`NewBlock`、`WriteBatch` 的 sealed → 冷写段路由、`writeBatchErrorInvalidState` 三分支、`Seal` 的单向状态迁移、`EvictMutableSegments` / `EvictColdMutableSegments` / `NeedsMutableSegmentsEvicted` / `NeedsColdMutableSegmentsEvicted` / `RotateColdMutableSegments`、`QueryWithIter` 与 `queryWithSpan` 的迭代器出口、常量 `defaultQueryDocsBatchSize = 256` / `compactDebugLogEvery = 1` / `mmapIndexBlockName`。
- `src/dbnode/storage/index/mutable_segments.go` —— `mutableSegments` 的 `foregroundSegments` / `backgroundSegments` 两层、`WriteBatch` 的 `compactingForeground` 互斥与 `allocLazyBuilderAndCompactorsWithLock`、`foregroundCompactWithBuilder` 的两条 plan 校验（`errForegroundCompactorNoPlan` / `errForegroundCompactorBadPlanFirstTask`）与 `taskNumBuilders`、`backgroundCompactWithLock` 的 GC 前置规划与跳过 `garbageCollecting`、`maybeMoveForegroundSegmentsToBackgroundWithLock`、`AddReaders`、`NeedsEviction`、`populateCachedSearches` 与 `populateCachedSearchesWorker`。

## 参考

- [M3DB 官方文档：索引架构](https://m3db.io/docs/architecture/index/)
- [M3DB 官方文档：标签与倒排索引](https://m3db.io/docs/architecture/tags/)
- [有限状态转换器 FST 介绍](https://blog.burntsushi.net/transducers/)
- [m3db/m3 GitHub 仓库](https://github.com/m3db/m3)

## 与主核 / AI 的关系

主核 `engine/db/` 的 B-tree 索引是「原地更新 + 页内分裂 + MVCC 元组标记」；M3DB 的倒排索引是「可变段 + FST 段 + 异步重建」。对照两者，给 agent 五条工程启示：

1. **状态机要让「不该发生的迁移」抛不变量违例，而不只是返回错误。** `writeBatchErrorInvalidState` 的 unknown 分支会走 `instrument.EmitAndLogInvariantViolation`。主核 `common/error.h` 里的 `E_UNKNOWN` 类错误也应当有「上报 + 继续」与「立即失败」的区分，否则不变量违例会被当成普通错误吞掉。
2. **「不可读的中间态」要显式建模，不要靠调用方小心。** memory builder 未压成 FST 段前查不到，这条约束靠 `foregroundCompactWithBuilder` 强制在一次写内完成。主核若引入任何延迟构建的结构（如延迟构建的索引页），也必须让「未完成构建就不可读」成为代码里的前置检查。
3. **GC 与合并互斥要用标记而不是锁。** `garbageCollecting` 标志让合并规划器跳过该段，比加一把覆盖全段的锁代价小得多。主核 `storage/freelist.c` 与 `heap_compact.c` 的并发若要做类似排除，也可以用段/页级标记。
4. **压缩规划器要按段类型分开，不要一个参数集打天下。** 前台段热而少、后台段冷而多，`BackgroundCompactionPlannerOptions` 与 `ForegroundCompactionPlannerOptions` 分开是唯一能做对的办法。主核若给 B-tree 加分裂策略，同样应当区分「刚写入的页」与「历史页」。
5. **落盘成本模型要写进设计而不是留给运维发现。** 索引 flush 需要重读数据块，因此它必然比数据 flush 慢。主核若实现「由数据页派生的辅助结构」，也应当先算清「派生成本与数据量成正比还是与内存结构成正比」，再决定它在 flush 序列里的位置。
