---
project: bleve
feature: segment-merge-doc-renumber
title: 段合并与文档重编号：多段拼一段，删除真正丢弃，DocId 重新连续
page_type: feature
schema_version: 2
refs:
  - path: index/scorch/merge.go
    symbols: [mergeBatch, planMergeAtSnapshot, MergeUsing, mergedSegmentHistory, newDocNums, nextSegmentID]
  - path: index/scorch/introducer.go
    symbols: [introduceMerge, oldNewDocIDs, newSegmentsDeleted, droppedSegmentFiles]
  - path: index/scorch/snapshot_segment.go
    symbols: [SegmentSnapshot, DocNumbersLive, Count, Deleted, FullSize]
  - path: index/scorch/scorch.go
    symbols: [markIneligibleForRemoval, unmarkIneligibleForRemoval, AddEligibleForRemoval]
---

# 段合并与文档重编号：多段拼一段，删除真正丢弃，DocId 重新连续

## 先讲个场景

一篇文档被删除时，Scorch 不会去段文件里把那几个字节抠掉——段是不可变的，改一个字节就得重写整个文件。删除只是给该段挂一张位图（`deleted *roaring.Bitmap`），把被删文档的本地编号记进去。查询时 `SegmentSnapshot.Count()` 用段总数减去位图的基数，`DocNumbersLive()` 从全集中 `AndNot` 掉删除位，被删文档就这样在读取侧被过滤掉。但字节还躺在磁盘上，空间没回收。

真正回收空间发生在合并。后台合并器挑出几个段，把它们的存活文档重新写进一个新段：删除的文档不再写出，于是新段比旧段之和小。这里有个绕不开的问题——每个段的文档编号都是**从 0 开始的本地编号**。段 A 的文档 3 和段 B 的文档 3 是两个不同文档。把它们拼成一个新段时，新段没有「段 A 的 3」这种概念，所有文档必须重新拿到一个从 0 开始、连续递增的新编号。段插件的 `MergeUsing` 因此除了写出新段，还要回传一张映射表：旧段里每个本地 DocId 对应新段里的哪个 DocId。

这张映射表是整个机制的关键。合并期间可能又有新删除发生，引入器要拿这张表把「合并开始后新删的文档」翻译成新段编号，写进新段的删除位图——否则那些文档会在新段里复活。当一切就绪，新段一次性换进根快照，读者要么看到旧根（一堆旧段），要么看到新根（一个新段），永远看不到中间态。这篇就讲这条从「多段 + 删除位图」到「单段 + 连续 DocId + 合并删除位图」的完整链路。

<figure class="wiki-viz" data-viz="bleve-merge-machine" data-kind="step-machine" data-title="合并器逐段读存活文档写进新段：新段 DocId 从零开始重新连续分配"></figure>

## 一句话职责

把多个不可变段的存活文档重写成一个新段，丢弃逻辑删除的文档，回传旧段到本地新段的 DocId 映射，并借这张映射把合并期间的新删除带入新段，最后一次性换根。

## 机制是什么

### 合并是「重写」不是「拼接」

段合并不是一个追加操作。`segPlugin.MergeUsing(segments, drops, path, ...)` 接收多个源段和它们各自的删除位图，在一个新路径上从头构建一个段：逐个遍历源段的存活文档，写出倒排、stored 字段与字典，返回一个全新的段文件。被删除的文档根本不会被遍历到，因此不占新段的任何空间。新段写好后用 `segPlugin.OpenUsing(path, ...)` 打开，得到一个可读的段对象，赋给 `batch.new`。

因为是从头构建，新段的文档编号天然就是 0、1、2……连续递增的——它是写入顺序的产物，不是从旧段照搬的。这正是「旧段 DocId 不能照搬」的根本原因：两个旧段里都有编号 3，新段里只能有一个 3，谁保留、谁挪走必须由构建过程决定并把决定记录下来。

### 一张二维表记下编号映射

`mergeBatch.newDocNums` 的类型是 `[][]uint64`：外层按源段下标索引，内层是一个数组，第 `i` 项是新段编号。构建时它被填成「旧段 j 的本地 DocId d → 新段 DocId `newDocNums[j][d]`」。这张表随后被包装进 `mergedSegmentHistory`：`oldNewDocIDs: batch.newDocNums[j]`、`oldSegment: ss`（旧段快照）、`batchID`，以旧段 id 为键存进 `mergedSegHistory` 映射。

映射表存在的唯一理由是处理**并发删除**。合并是一个耗时过程，从计划到引入之间，读者可能又删了一些文档。这些新删除记在根快照里对应旧段的 `deleted` 位图上。引入器拿到新段时，必须把这些「合并开始后新删的旧 DocId」通过映射表翻译成「新段 DocId」，再加进新段的删除位图。少了这一步，用户在合并期间删掉的文档会在新段里重新出现。

### 引入器用映射对账

`introduceMerge` 先遍历当前根的每段。若某段 id 命中 `mergedSegHistory`，说明它正被合并替换：取 `root.segment[i].deleted`（当前最新删除位图），减去 `history.oldSegment.deleted`（合并开始时已知的删除），差值就是「这段时间新增的删除」。对每个新增的旧 DocId，`newDocNum := history.oldNewDocIDs[oldDocNum]` 翻译成新编号，加进 `newSegmentsDeleted[history.batchID]`。同时对没在根里出现的映射项（旧段已被移除），用 `ss.oldSegment.DocNumbersLive()` 取存活编号，同样经映射表加入新段删除位。这样新段继承了两份删除：合并前已知的（构建时不写出）与合并期间新增的（写进删除位图）。

### 一次性换根，读者看不到中间态

引入器构造一个新 `IndexSnapshot`：保留未参与合并的段，把新合并段追加到末尾，累加 `offsets`，设置 `mmaped` 与删除位图。然后 `newSnapshot.epoch = s.nextSnapshotEpoch; s.nextSnapshotEpoch++`，在 `rootLock` 下把 `s.root` 换成新快照，`DecRef` 旧根。整个过程由单一引入器串行完成，不存在两个换根并发。读者持有的老快照引用继续有效，新查询从换根后才看到新段——没有「半个合并」的中间态，也不需要给搜索加写锁。

### 被替换段文件的回收

合并成功引入后，旧的被合并段不再属于任何根。`introduceMerge` 把它们的文件名收进 `droppedSegmentFiles`，换根完成后逐个 `unmarkIneligibleForRemoval(filename)` 解除删除保护。此前 `markIneligibleForRemoval` 已把新段文件名保护起来，防止它没引入完就被清理器删掉。引入器的注释明确说明：多个合并段在一次 channel 推送里引入，必须检查文件数不会爆炸。文件实际删除由持久化器/清理器在确认无引用后执行——合并负责「让旧段失去资格」，不负责物理删除。

`<figure class="wiki-viz" data-viz="bleve-merge-docnum-matrix" data-kind="matrix-grid" data-title="旧段 DocId 到新段 DocId 的映射：存活文档映射到新槽，删除文档不映射"></figure>`

## 数据结构长什么样

### mergeBatch：一次合并的中间账本

`mergeBatch` 是 `planMergeAtSnapshot` 为每个 `MergeTask` 建的结构，字段包括 `snapshots []*SegmentSnapshot`（源段快照）、`filenames []string`（源文件相对路径）、`segments []segment.Segment`（源段对象）、`drops []*roaring.Bitmap`（各源段删除位图）、`new segment.Segment`（新段）、`newID uint64`、`newDocNums [][]uint64`（编号映射）、`newFilename string`、`newTime uint64`。它把「输入是什么、输出是什么、映射在哪」全装在一个对象里，一个任务一份，便于失败时整体清理。

### newDocNums 的二维布局

`newDocNums[j][d]` 表示「第 j 个源段的第 d 个本地 DocId 映射到新段的哪个编号」。内层数组长度等于源段的 `Count()`（含删除前的总文档数，因为本地 DocId 空间覆盖全部槽位）。被删除的文档在那一项里通常填一个无效值或哨兵——关键点是它不会被新段引用，也不会出现在存活文档集合里。这个数组是 `MergeUsing` 的返回产物，段插件在写新段时按遍历顺序自然生成。

### mergedSegmentHistory：映射表的持有者

```go
type mergedSegmentHistory struct {
    batchID      int
    oldNewDocIDs []uint64
    oldSegment   *SegmentSnapshot
}
```

以旧段 id 为键存进 `map[uint64]*mergedSegmentHistory`。`batchID` 指明新段在 `newSegments` 切片里的位置（一次可能合多批），`oldNewDocIDs` 是映射表，`oldSegment` 是合并开始时的旧段快照（带着当时的删除位图，用于对账差值）。引入器每处理一个旧段就从映射里 `delete(nextMerge.mergedSegHistory, segmentID)`——处理过的段从账本移除，剩下的就是「已经不在当前根里」的陈旧映射，走另一条清理路径。

### SegmentSnapshot 的删除视图

`SegmentSnapshot` 的关键字段：`id uint64`、`segment segment.Segment`（不可变段本体）、`deleted *roaring.Bitmap`（逻辑删除位图）、`stats`、`offsets` 由快照维护。`Count()` 返回 `segment.Count() - deleted.GetCardinality()`，即存活文档数；`FullSize()` 返回段的完整文档数；`DocNumbersLive()` 构造一个 `[0, Count)` 的位图再 `AndNot(deleted)`，得到存活 DocId 集合。合并前后对比看的就是 `LiveSize`（=`Count()`）与 `FullSize` 的差：合并把这个差从「分散在多段里」变成「零」。

### IndexSnapshot 的 offsets

新快照的 `offsets` 数组记录每个段在全局 DocId 空间里的起始偏移。合并替换段后，引入器累加 `running += segment.Count()` 重建 offsets：未参与合并的段保持相对顺序，新合并段追加到末尾。全局 DocId = 段起始偏移 + 段内本地 DocId。因为新段的本地 DocId 从 0 连续，offsets 加本地编号就得到唯一全局编号——这是「重编号」能正确并入检索结果的前提。

### 删除保护的三处入口

`markIneligibleForRemoval(newFilename)` 在合并开始前保护新段文件；成功引入后 `unmarkIneligibleForRemoval(filename)` 解除旧段文件的保护；`AddEligibleForRemoval(epoch)` 由快照引用归零时触发，标记整个 epoch 可清理。三者配合保证：正在写的新段不被删、已替换的旧段可以删、无人引用的老 epoch 可以回收。合并页只动前两个，epoch 级的清理属于持久化页的范畴。

`<figure class="wiki-viz" data-viz="bleve-merge-intro-sequence" data-kind="sequence-diagram" data-title="合并器读多段、写新段并替换快照的时序：新段构建完成后一次性换根"></figure>`

## 怎么实现的

### 第一步：从计划到批次

`planMergeAtSnapshot` 收到 `mergeplan.MergePlan` 后，为每个 `MergeTask` 建一个 `mergeBatch`。它用 `atomic.AddUint64(&s.nextSegmentID, 1)` 分配新段 id，`newFilename: zapFileName(newSegmentID)` 生成 `.zap` 文件名。随后遍历任务的 `task.Segments`，只接纳 `*SegmentSnapshot` 且底层实现了 `segment.PersistedSegment` 的段：把存活段（`LiveSize() > 0`）的快照、段对象、删除位图分别 append 进批次的 `snapshots`、`segments`、`drops`；`LiveSize() == 0` 的全删段不写进新段，但其文件路径仍记进 `filenames` 以便后续解除保护。`nextSegmentID` 是全局自增的，保证新段文件名永不与历史文件重名。

### 第二步：调用段插件真正合并

`batch.newDocNums, _, err = s.segPlugin.MergeUsing(batch.segments, batch.drops, path, cw.cancelCh, s, s.segmentConfig)` 是核心调用。它把源段与删除位图交给段插件，插件在新路径上写段，返回新旧 DocId 映射。第二个返回值是写入字节数（此处用 `_` 丢弃，实际由 `ReportBytesWritten` 统计）。`cw.cancelCh` 负责取消：`closeChWrapper` 同时监听索引关闭、外部 ctx 取消和内部关闭三个信号，任一触发就关闭 cancelCh，让耗时合并能中途退出。合并耗时记进 `batch.newTime` 与一系列原子统计（`TotFileMergeZapBeg/End/Time`、`MaxFileMergeZapTime`）。

### 第三步：打开新段并校正字节统计

合并出的文件用 `s.segPlugin.OpenUsing(path, s.segmentConfig)` 打开成可读段，赋给 `batch.new`。`totalBytesRead := batch.new.BytesRead() + prevBytesReadTotal` 把新段的读取字节与源段已读字节相加，`batch.new.ResetBytesRead(totalBytesRead)` 把总 IO 记到新段上——这样统计口径覆盖整条合并链，而不是只记新段的一项。若 `MergeUsing` 或 `OpenUsing` 任一失败，记 `TotFileMergePlanTasksErr` 并 `return err`，`defer` 会清理本批次。

### 第四步：累积映射历史

所有批次处理完，代码遍历 `mergeBatches`，把每批的 `newID`、`new` 收进 `newSegmentIDs`、`newSegments` 两个平行切片；再对每个源段快照 `ss`，写一条 `mergedSegHistory[ss.id] = &mergedSegmentHistory{batchID: batchID, oldNewDocIDs: batch.newDocNums[j], oldSegment: ss}`。注意这里是按源段快照的 `id` 建键——一个段只属于一个批次（计划器保证），所以键唯一。这张映射表随后被塞进 `segmentMerge` 结构，连同新段列表、notifyCh、mmaped、fileMerge 标记一起投进 `s.merges` channel。

### 第五步：构造 segmentMerge 并投给引入器

`segmentMerge` 是合并器与引入器之间的契约对象：`newSegmentIDs []uint64`、`newSegments []segment.Segment`、`mergedSegHistory map[uint64]*mergedSegmentHistory`、`notifyCh chan *mergeTaskIntroStatus`、`mmaped uint32`、`fileMerge bool`。`fileMerge=true` 表示这是磁盘段合并（区别于持久化路径上的内存段合并 `mergeAndPersistInMemorySegments`）。合并器用 `select` 把它投进 `s.merges`，同时监听 `s.closeCh`；投递成功后阻塞等 `<-sm.notifyCh`——注释说明这是安全的，因为引入器绑定处理这个 channel。等回执期间统计引入耗时。

### 第六步：引入器对账新增删除

`introduceMerge` 的核心是「用最新删除位图修正待引入的新段」。它先构造 `newSegmentsDeleted`——长度等于新段数，每项一个空位图。遍历当前根每段：若段 id 命中 `mergedSegHistory`，说明这个旧段正被合掉，检查它当前的 `deleted` 位图：`deletedSince := root.segment[i].deleted`，若合并开始时已知删除 `history.oldSegment.deleted != nil`，则 `deletedSince = roaring.AndNot(当前, 已知)` 得到差值。对每个 `deletedSince` 里的旧 DocId，`newDocNum := history.oldNewDocIDs[oldDocNum]` 翻译，加进 `newSegmentsDeleted[history.batchID]`。这一步把「合并期间的新删除」精准投影到新段编号空间。

### 第七步：对账已移除段的存活集合

遍历根之后，`mergedSegHistory` 里还留着一些没被处理过的项——它们对应的旧段已经不在当前根里（可能上一轮就换了）。对这些 `ss`，用 `ss.oldSegment.DocNumbersLive()` 取存活 DocId，逐个经 `ss.oldNewDocIDs[oldDocNum]` 映射加进新段删除位。逻辑是：既然旧段已不在根里，它本不该贡献存活文档到新段；把它原本的存活集合全部标成新段的删除，保证语义等价。两段对账合起来，新段继承的删除位图 = 合并期间新增删除 ∪ 已移除段的存活集合翻译。

### 第八步：判断是否保留新段

对每个新段 `newMergedSegment`：若为 nil（合并失败被跳过），记 skipped 计数；否则检查 `newMergedSegment.Count() > newSegmentsDeleted[i].GetCardinality()`——新段文档数必须大于被标记为删除的数量，否则这个段全被删空，没有保留价值。满足时构造 `SegmentSnapshot`：id 是新分配的 `newSegmentIDs[i]`，segment 是新段（注释「take ownership」表示引用计数转移），deleted 是对账后的位图，stats 由 `UpdateFieldStats` 计算，`mmaped` 取自 `nextMerge.mmaped`。否则 `skipped[i] = true`，记 obsoleted 统计。这个判断防止「合完发现全删光」的段进入根快照。

### 第九步：保留未参与合并的段

引入器遍历根时，对未命中 `mergedSegHistory` 且 `LiveSize() > 0` 的段，原样 append 进新快照（复用段对象、`AddRef`、保留删除位图与统计），累加 `offsets`。对 `LiveSize() == 0` 的全删段，若它是持久化段，把文件名收进 `droppedSegmentFiles`。这样新快照 = 所有存活的未合并段 + 保留的新合并段，被合掉的旧段与全删段都被剔除。段集合的缩减就是在这个循环里完成的。

### 第十步：换根与 epoch 推进

新快照构造完，`newSnapshot.updateSize()` 汇总统计，然后 `newSnapshot.epoch = s.nextSnapshotEpoch; s.nextSnapshotEpoch++`，在 `rootLock` 下 `s.root = newSnapshot`，`atomic.StoreUint64(&s.stats.CurRootEpoch, ...)`，解锁后 `rootPrev.DecRef()`。因为引入器是单线程串行的，epoch 天然单调；读者持有的旧快照因 AddRef 仍有效，老查询继续用老段集合。换根是一个指针赋值级别的原子动作——搜索侧无需加锁即可获得一致视图。

### 第十一步：解除删除保护并通知

换根后遍历 `droppedSegmentFiles`，`s.unmarkIneligibleForRemoval(filename)` 解除旧段文件的删除保护，让清理器后续可回收。最后 `newSnapshot.AddRef()`（为 notify 回执保留一份引用），发 `EventKindMergeTaskIntroduction` 事件，`nextMerge.notifyCh <- &mergeTaskIntroStatus{indexSnapshot: newSnapshot, skipped: skipped}`，关闭 channel。合并器收到回执后 `DecRef`，并对每个 `skipped` 的批次关掉新段、解除新段文件保护（`unmarkIneligibleForRemoval(batch.newFilename)`）——失败或全删空的批次不留残片。

### 第十二步：失败路径的整体清理

`planMergeAtSnapshot` 用 `defer` 包住整个批次生命周期：成功时删掉所有 `batch.filenames` 的删除保护；失败时对每个已建的新段 `batch.new.Close()`，并 `unmarkIneligibleForRemoval(batch.newFilename)`。若 `MergeUsing` 中途因 `segment.ErrClosed` 失败（索引关闭/取消），合并器区分取消与关闭：用户取消则关 doneCh 继续循环，索引关闭则跳出。`ForceMerge` 等调用方通过 doneCh 感知完成，通过 started/completed 计数避免并发强合。

### 第十三步：DocId 重编号的正确性闭环

重编号的正确性依赖三件事同时成立：其一，`MergeUsing` 返回准确的 `newDocNums`，让每个存活旧 DocId 都能定位到新段槽位；其二，引入器用这张表把合并期间的新删除翻译到新编号，避免删除复活；其三，新快照的 `offsets` 按新段的连续本地编号重建，让全局 DocId 唯一。三者缺一就会出现「删了的文档又出现」或「两篇文档抢同一个全局编号」。源码把映射表一路从 `newDocNums` → `oldNewDocIDs` → `newSegmentsDeleted` 传递，就是为了闭合这个环。

### 第十四步：与内存段合并的区别

`mergeAndPersistInMemorySegments` 走另一条路：它把持久化路径上攒的.flushable 内存段用 `sem chan struct{}` 限流、`sync.WaitGroup` 并发合并，每批也建 `mergeBatch`、分配 `newSegmentID`、调 `MergeUsing` 得到映射。但它最后检查 `len(introducedSegmentIDs) != numBatches`——只要有一个批次没被引入，就 `DecRef` 整个快照并返回 nil，因为「不能持久化一个包含部分合并段的快照」。这是内存合并特有的原子性约束：它要与持久化快照一起落地，不能只落一半。

## 一次操作里数据怎么变

假设三个段：S1 有文档本地号 0、1、2，其中 1 被删（deleted={1}）；S2 有 0、1，无删除；S3 有 0、1、2、3，其中 0、2 被删（deleted={0,2}）。合并 S1+S2+S3。

`MergeUsing` 遍历存活文档：S1 的 0、2 → 新段 0、1；S2 的 0、1 → 新段 2、3；S3 的 1、3 → 新段 4、5。映射表 `newDocNums`：S1=[0,∅,1]、S2=[2,3]、S3=[∅,4,∅,5]。新段共 6 篇存活文档，旧段共 9 篇，3 篇删除文档未写出，空间可回收。

| 阶段 | 段集合 | 全局可见文档 | 删除位图 |
|---|---|---|---|
| 合并前 | S1+S2+S3 | S1:{0,2} S2:{0,1} S3:{1,3} | 分散在三段的 deleted |
| 新段写出 | +N(未引入) | 读者仍看旧三段 | N 的删除待对账 |
| 换根后 | N | N:{0,1,2,3,4,5} | N.deleted 继承已知删除 |

为什么顺序必须是「先写新段、再对账、最后换根」？如果先换根再对账，读者在新根上会短暂看到那篇已被删除的文档；如果先对账再写新段，新段编号还不存在，映射表无从建立。反过来若把映射表丢掉，新段就会把三段里所有本地编号直接拼接，导致全局 DocId 冲突；若换根不是一次性指针赋值，读者会看到新旧段并存的中间状态。每一步只改一处状态：写新段只产生新文件与映射表，对账只往新段删除位图里加编号，换根只替换根指针并推进 epoch，三步各自可失败、可回滚，失败时新段文件被关闭并解除保护，旧根原封不动。

现在加入并发：合并写出 N 之后、引入之前，用户又删了 S2 的文档 0（本地号）。当前根里 S2.deleted={0}。引入器发现合并开始时 S2.deleted 为空，于是 `deletedSince={0}`，`newDocNum = newDocNums[S2][0] = 2`，把 2 加进 `newSegmentsDeleted`。新段 N 的删除位图变成 {2}，N 可见文档变为 {0,1,3,4,5}——S2 的那篇在合并期间被删的文档没有复活。若少了这张映射表，N 会显示 6 篇，用户会看到一篇「已删除」的文档。

换根瞬间：读者 A 持有旧根引用，继续查 S1/S2/S3，看到 6 篇；读者 B 在换根后发起查询，看到 N 的 5 篇。两者都一致，没有中间态。旧段文件解除删除保护后，清理器在无读者引用时删除它们，磁盘占用从三段之和降为一段。

## 关键取舍

### 取舍一：重写换空间回收与一致性，换写放大

合并把存活文档重写一遍换来空间回收与段数下降，代价是 IO 写放大——同一篇文档在生命周期里可能被合并重写多次。这是不可变段索引的固有代价，用 `MergePlanOptions` 的预算调节频率，在线与离线场景取不同档位。

### 取舍二：映射表换并发删除正确性，换内存开销

`newDocNums` 为每段存一个与文档数等长的 uint64 数组，大段合并时这张表本身占内存。换来的是合并期间新删除能被准确翻译，避免删除复活。这是用空间换正确性的典型：没有它，合并与删除无法并发。

### 取舍三：单引入器串行换一致性，换并发度

所有换根走一个 `introducerLoop`，合并、持久化、新段引入三条路汇入同一个 channel，epoch 单调、读者无锁。代价是换根被串行化——但换根本身只是构造快照 + 指针赋值，耗时极短，串行成本可忽略。把耗时操作（合并、写盘）放在换根之外，是这个取舍成立的关键。

### 取舍四：合并只改资格不删文件，换引入快，换空间延后回收

合并成功后只 `unmarkIneligibleForRemoval`，旧段文件的物理删除交给清理器。好处是换根路径不做磁盘 IO，延迟低；代价是空间不会立刻释放，磁盘占用在合并后一段时间才下降。把「逻辑替换」与「物理回收」解耦，两者可以按各自节奏执行。

## 边界与常见误解

**误解一：以为合并是在旧段文件上追加。** 不是。它是用 `MergeUsing` 从头写一个新的段文件，旧段不动，写入期间读者继续用旧段。

**误解二：以为删除的文档会在合并时被「抠掉」。** 不会原地抠。合并遍历存活文档，删除的根本不写进新段——这是重写而非打补丁。

**误解三：以为旧段 DocId 可以直接照搬到新段。** 不行。每个旧段本地 DocId 都从 0 开始，照搬会冲突。`MergeUsing` 必须回传映射表重新编号。

**误解四：以为合并期间不会发生删除。** 会。映射表 `oldNewDocIDs` 的核心用途就是把合并期间的新删除翻译到新段编号，防止删除复活。

**误解五：以为引入新段要暂停搜索。** 不需要。换根是单引入器下的指针赋值，读者持有的旧快照仍有效；新查询换根后才看到新段。

**误解六：以为 `skipped` 的批次只是没引入。** 它还会在合并器侧关掉新段、解除新段文件保护，不留半成品。判断依据是 `newMergedSegment.Count() > 删除基数`。

**误解七：以为合并完旧段文件立刻被删。** 不会。合并只解除删除保护，物理删除由清理器在无引用后做。

**误解八：以为内存段合并和磁盘段合并走同一条引入路径。** 都投进 `s.merges` 由引入器处理，但内存合并要求所有批次全部引入成功才能持久化，否则整个快照作废——磁盘段合并没有这个原子性约束。

**误解九：以为 `newDocNums` 只记存活文档。** 它按源段全部本地槽位建数组，删除槽位有对应项但不映射到新段的存活集合。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `index/scorch/merge.go` | `mergeBatch` / `newDocNums` | 一次合并的账本与 DocId 映射表 |
| `index/scorch/merge.go` | `planMergeAtSnapshot` | 建批次、调 MergeUsing、累积 mergedSegHistory |
| `index/scorch/introducer.go` | `introduceMerge` | 用映射对账新增删除、构造新快照、一次性换根 |
| `index/scorch/snapshot_segment.go` | `DocNumbersLive` / `Count` | 存活集合与存活文档数的读取视图 |
| `index/scorch/scorch.go` | `unmarkIneligibleForRemoval` | 换根后解除旧段文件删除保护 |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`index/scorch/merge.go` 与 `introducer.go` 的全部符号出处。
- [scorch_segment_api 的 MergeUsing 契约](https://github.com/blevesearch/scorch_segment_api)：段插件执行合并、回传 DocId 映射的接口定义。
- [RoaringBitmap 文档](https://github.com/RoaringBitmap/roaring)：删除位图的集合运算（`AndNot`、`GetCardinality`）语义。

## 与主核 / AI 的关系

主核（`engine/db/`）的页级压缩同样要处理「重写时并发修改」的问题，通常靠锁或 MVCC 保证一致。Scorch 用不可变段 + 单引入器 + DocId 映射表做到无锁一致：合并慢操作在锁外做，只有换根这一瞬间需要串行，而并发删除通过映射表翻译而非阻塞。这给出一条通用经验：**高并发的一致性不一定靠锁，可以靠「把慢操作移出临界区 + 用映射记录期间的变化 + 一次性提交」三件套实现。**

对 agent 记忆系统有三条启示。其一，**可变状态的删除用位图标记、重写时才物理丢弃**，能让删除极快且读路径无锁——适合频繁增删的记忆条目。其二，**任何「批量重写 + 期间有新变更」的场景都要一张映射表**，把变更翻译到新空间，否则变更会丢失或复活；这在索引重建、向量重聚类、缓存重建里都适用。其三，**把「逻辑替换」与「物理回收」解耦**：先原子换根让新状态可见，再异步回收旧资源，能让关键路径延迟与清理成本各自独立优化。
