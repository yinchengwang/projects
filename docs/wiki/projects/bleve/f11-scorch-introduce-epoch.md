---
project: bleve
feature: scorch-introduce-epoch
title: Scorch 的段引入与 epoch：不可变段、单引入器与快照换根
page_type: feature
schema_version: 2
refs:
  - path: index/scorch/scorch.go
    symbols: [Scorch, Batch, prepareSegment, currentSnapshot, Reader, nextSnapshotEpoch, introductions]
  - path: index/scorch/introducer.go
    symbols: [introducerLoop, introduceSegment, segmentIntroduction, epochWatcher, introducePersist, introduceMerge]
  - path: index/scorch/snapshot_index.go
    symbols: [IndexSnapshot, AddRef, DecRef]
  - path: index/scorch/snapshot_segment.go
    symbols: [SegmentSnapshot, LiveSize, Deleted]
---

# Scorch 的段引入与 epoch：不可变段、单引入器与快照换根

## 先讲个场景

一个检索服务在持续接文档：一边有写入线程把新文档攒成批塞进索引，另一边有搜索线程不停发查询。如果新段在写入过程中就被搜索看到，查询会读到写了一半的倒排表；如果为了避开这一点给整棵索引加一把大锁，写入和搜索就互相阻塞，吞吐直接塌掉。Bleve 的 Scorch 后端给出的答案是：写线程先把一批文档构造成一个**不可变段**，这个段在构造期间谁也看不见；构造完成后把它交给一个**唯一的引入器**，由引入器串行走完「合并删除位图 → 组装新快照 → 换根 → 推进 epoch → 通知等待者」这一串动作；搜索线程从头到尾只读快照——它在开始时抓一份当前根快照的引用，之后不管根换成什么，它看到的都是抓到的那一份。

这个设计里最容易被忽略的一点是：**换根不需要锁住读者**。写侧在 `rootLock` 的写锁下只做一次指针替换（`s.root = newSnapshot`），读侧在 `rootLock` 的读锁下只做一次 `AddRef`。锁的持有时间都是纳秒级，不包含任何段构造、位图合并或 IO。查询因此完全不用加锁——它拿到的是一个引用计数保证不会被回收的不可变结构。理解这一点，才能明白「并发写、无锁读」在 Scorch 里不是靠乐观锁或 MVCC 日志，而是靠「不可变段 + 原子换根 + 引用计数」。

第三个角色是 epoch。每次换根都给新快照打上一个单调递增的 epoch（`newSnapshot.epoch = s.nextSnapshotEpoch; s.nextSnapshotEpoch++`）。持久化器和合并器用 `epochWatcher` 挂在引入器的通知通道上，等待「我关心的那个 epoch 已经被引入」这个信号。epoch 把「写已可见」这件事变成一个可以等待、可以传播的事件，让后台协程不必轮询、也不必拿锁去看根。

## 一句话职责

把一批文档构造成不可变段后交给唯一的引入器串行发布：引入器合并删除、组装新快照、原子换根并推进 epoch，读者通过引用计数快照无锁读到一致视图。

## 机制是什么

### 三段流水线：构造、引入、读

Scorch 的一次写入分成三个物理上分离的阶段。`Scorch.Batch` 负责第一阶段：它先把批里的文档送进分析队列，等所有分析结果回来，再调 `segPlugin.NewUsing(analysisResults, s.segmentConfig)` 把这些文档构造成一个全新的段。这个段在构造期间只是一块内存（或临时文件），没有任何读者能引用到它——它还没有被引入。构造完成后，`prepareSegment` 把它连同这批文档的 id、内部操作、回调一起封进一个 `segmentIntroduction`，投进 `s.introductions` 通道。

第二阶段是引入器。`introducerLoop` 是一个单独的 goroutine，它的 `select` 同时监听四条通道：`s.closeCh`（关闭）、`s.introducerNotifier`（epoch 观察者注册）、`s.merges`（合并结果）、`s.introductions`（新段引入）、`s.persists`（持久化结果）。因为所有会改变根快照的动作都在**同一个 goroutine**里被处理，它们天然串行化——不需要额外的写锁来协调「新段引入」和「合并结果引入」谁先谁后。这是整个机制的关键枢纽。

第三阶段是读。`Scorch.Reader()` 调用 `currentSnapshot()`，后者在读锁下取 `s.root` 并 `AddRef`，返回一个 `IndexSnapshot`。这个快照持有它那一刻的全部段列表、offsets、删除位图和 internal 字典，此后不再改变。查询在这个快照上跑，结束时 `Close()` 触发 `DecRef`；引用计数归零时快照才会释放它对段的引用，并把该 epoch 标记为可清理。

### epoch 是可见性的水位线

`Scorch` 里有两个字段描述「当前到哪了」：`root.epoch` 是已发布快照的纪元，`nextSnapshotEpoch` 是下一个要分配的纪元号（初始为 1）。`introduceSegment`、`introducePersist`、`introduceMerge` 三条路径在换根时都会给新快照打上 `nextSnapshotEpoch` 并自增，同时把新 epoch 写进统计 `CurRootEpoch`。所以 epoch 不是「段编号」——段编号是另一个字段 `nextSegmentID`——而是**快照版本号**：每次根发生变化就加一。

`epochWatcher` 只有两个字段：`epoch` 和 `notifyCh`。持久化器或合并器在某个 epoch 上注册一个 watcher，引入器每处理完一个通道事件，就检查所有 watcher：若 `w.epoch < epochCurr`，说明它等的 epoch 已经过去了，直接 `close(w.notifyCh)` 唤醒等待方；否则留到下一轮。这是一种「水位线通知」——观察者不关心中间经历了哪些快照，只关心水位有没有越过自己那条线。

<figure class="wiki-viz" data-viz="bleve-intro-queue-state" data-kind="collection-state" data-title="引入器的输入队列：新段、合并、持久化结果三路汇入，逐个产出新 epoch 的快照"></figure>

### 为什么查询不用加锁

读者拿到的是 `IndexSnapshot` 的引用，而不是直接读可变的全局结构。快照里的 `segment` 切片、`deleted` 位图、internal map 在构造完成后就不再写——`introduceSegment` 是在**新分配的** `newSnapshot` 上填这些字段，填完才换根。老快照的字段从被发布那一刻起就是只读的。因此多个查询可以同时遍历同一个快照而不需要互斥。唯一的共享可变状态是 `IndexSnapshot.refs`，它用快照自己的 `m sync.Mutex` 保护；`Scorch.root` 用 `rootLock` 保护。两把锁的临界区都极短，且不包含用户数据访问。

### 删除是位图合并，不是删数据

`segmentIntroduction.obsoletes` 是一张 `map[uint64]*roaring.Bitmap`：每个老段的 id 对应一个「这批要删哪些文档号」的位图。`prepareSegment` 在 `rootLock` 外乐观地预计算它——对每个老段调 `seg.segment.DocNumbers(ids)` 算出这批 id 在该段中的内部文档号。引入器拿到后，若老段已有删除位图，用 `roaring.Or` 把新 delta 并进去；若没有就直接采用 delta。这个「乐观预计算 + 引入时兜底重算」的组合是常见路径的加速：写入线程在等引入器空出来之前就把最贵的查找做完了，引入器只做合并。若 `obsoletes` 里没有对应项（说明预计算没覆盖），引入器会在锁内调 `DocNumbers` 重算。

## 数据结构长什么样

### segmentIntroduction：一次引入的载荷

`segmentIntroduction` 是写入侧与引入器之间的消息体，字段分三组。数据组是 `id`（段号）与 `data`（`segment.Segment` 接口，可为 nil 表示纯删除批）；删除组是 `ids`（这批文档的业务 id）与 `obsoletes`（乐观预计算的每段的删除位图）；内部状态组是 `internal`（要写进快照 internal map 的键值，`nil` 值表示删除该键）。最后三个是同步原语：`applied chan error`（引入完成后关闭或送错）、`persisted chan error`（非 unsafeBatch 模式下等待持久化）、`persistedCallback`（持久化完成回调）。写入侧在 `prepareSegment` 末尾阻塞在 `<-introduction.applied`，这就是 `Batch` 返回前「写入已可见」的确认点。

### IndexSnapshot：一个不可变的读视图

`IndexSnapshot` 的主要字段是 `segment []*SegmentSnapshot`（按全局文档号顺序排列的段）、`offsets []uint64`（每个段在全局文档号空间里的起始偏移）、`internal map[string][]byte`（快照内部的键值状态）、`epoch uint64`（快照版本）、`size`（内存估算）、`creator`（诊断用的创建者字符串，如 `introduceSegment` / `introducePersist` / `introduceMerge`）以及 `refs int64`。`offsets` 让「段内文档号 + 段起点 = 全局文档号」的换算成为一次加法，搜索结果排序与游标翻页都依赖这个单调映射。字段 `m`/`m2`/`m3` 三把额外 mutex 各自保护引用计数、回收的 term field reader 缓存和 BM25 统计，与段数据本身无关。

### SegmentSnapshot：段引用 + 删除位图

`SegmentSnapshot` 包住一个 `segment.Segment` 接口，并附加 `id`、`deleted *roaring.Bitmap`、`stats`、`cachedDocs`、`cachedMeta`、`mmaped` 标志。删除不写进段文件——段是不可变的——而是记在这个外层包装的 `deleted` 位图里。`LiveSize()` 用「段总数减去删除数」算出存活文档数；引入时只有 `LiveSize() > 0` 的段才保留进新快照，活文档清零的持久化段会被记入 `droppedSegmentFiles`，换根后通过 `unmarkIneligibleForRemoval` 放开清理。若段实现了 `NestedSegment`，引入器还会调 `AddNestedDocuments(deleted)` 把嵌套子文档一并标删。

### 三条通道，一个汇聚点

`introducerLoop` 的 `select` 把三种「会改根」的事件汇到一处：`s.introductions` 收新段（`introduceSegment`）、`s.merges` 收合并结果（`introduceMerge`）、`s.persists` 收持久化结果（`introducePersist`）。三者都构造一个新的 `IndexSnapshot`、复制旧段（对新段或替换段做 `AddRef`）、换根、`DecRef` 旧根。区别只在复制段时怎么处理：新段追加到末尾、合并结果替换掉被合并的段、持久化结果把内存段换成 mmap 的文件段（新快照里该段带 `mmaped: 1`）。因为它们都在同一个 goroutine 里，任意时刻只有一个换根在进行，根快照的演化是一条直线而不是分叉树。

### epoch 观察者的生命周期

`epochWatcher` 通过 `s.introducerNotifier`（容量 1 的通道）注册。观察者携带自己关心的 `epoch` 与一个 `notifyCh`；引入器在每轮 `select` 结束后统一扫描 watcher 列表，越过水位的就 `close(notifyCh)`，没越过的留在列表里等下一轮。这个设计让「等待某 epoch 被引入」变成一次 channel 阻塞，而不是持锁轮询。持久化器在准备写盘时会为当前根 epoch 注册 watcher，等引入器确认这个 epoch 已经稳定后才把它写进 bolt——写盘与换根因此不会交错。

## 怎么实现的

### 第一步：Batch 把批变成不可变段

`Scorch.Batch` 先做训练检查（`isTrained`），未训练直接返回 `index is not trained yet`。接着遍历 `batch.IndexOps`：非 nil 的文档调用 `AddIDField()` 补上业务 id 字段并计入 `numUpdates`，nil 的算删除并计入 `numDeletes`，所有 docID 收进 `ids` 切片。新增文档被送进 `s.analysisQueue`，分析完的文档从 `resultChan` 收回、按完成顺序填进 `analysisResults`——注意这里的顺序不是批里的原始顺序，而是分析完成顺序，段内部文档号就按这个顺序分配。这一步不涉及任何根快照，纯写侧准备工作。

### 第二步：segPlugin.NewUsing 构造段

若 `analysisResults` 非空，`s.segPlugin.NewUsing(analysisResults, s.segmentConfig)` 把分析后的文档构造成一个段。段插件是可替换的（见段插件注册机制），所以 Scorch 核心并不知道段内部是字典树还是别的布局。构造失败的段会在 `prepareSegment` 出错时被 `Close()` 掉，不会泄漏。若批里只有删除（`analysisResults` 为空），`newSegment` 为 nil，这一步记一笔 `TotBatchesEmpty`，后续仍会走引入流程——纯删除批也要通过引入器把删除位图并进根。

### 第三步：prepareSegment 打包并乐观预计算 obsoletes

`prepareSegment` 先分配段号 `atomic.AddUint64(&s.nextSegmentID, 1)`，把段、ids、internal、回调、两个 channel 封进 `segmentIntroduction`。若非 `unsafeBatch`，还会分配 `persisted` channel（容量 1）。然后在 `rootLock` 的读锁下抓当前根并 `AddRef`，在锁外遍历根的每个段，对每个段调 `seg.segment.DocNumbers(ids)` 算出这批 id 在该段内部的文档号位图，填进 `introduction.obsoletes[seg.id]`。这段计算完全在锁外完成——它可能涉及在段字典里查找每个 id，是最贵的一步——写入线程趁等引入器的空档先把活干了。

### 第四步：投递并等待 applied

`prepareSegment` 最后执行 `s.introductions <- introduction`，把载荷交给引入器，然后阻塞在 `<-introduction.applied`。这个阻塞是 `Batch` 的同步点：只有引入器完成换根并 `close(next.applied)`（或送错），`Batch` 才返回。非 unsafeBatch 模式下还会再等 `<-introduction.persisted`——也就是等这批文档真正落盘。所以 `unsafeBatch` 这个开关控制的是「返回时可见」还是「返回时已持久化」，是写入延迟与持久性保证之间的权衡。`TotBatchIntroTime` 统计从投进通道到等完的耗时。

### 第五步：introducerLoop 的单一 select

`introducerLoop` 是唯一的根修改者。它的循环体先记一笔 `TotIntroduceLoop`，然后 `select` 四个来源：关闭信号直接 `break OUTER`；`introducerNotifier` 来的 watcher 追加到本地 `epochWatchers`；`merges` 来的交给 `introduceMerge`；`introductions` 来的交给 `introduceSegment`（出错就 `continue OUTER`）；`persists` 来的交给 `introducePersist`。每处理完一个事件，它就取当前 `root.epoch`（若 root 非 nil）作为 `epochCurr`，扫一遍 watcher：过水位的 `close(notifyCh)`，没过的留下。这段扫描在锁外读 epoch——`rootLock.RLock` 包一下即可——因为 epoch 是单调递增的 uint64，读到旧值最多让唤醒晚一轮，不会错唤醒。

### 第六步：introduceSegment 组装新快照

`introduceSegment` 先在读锁下取 `root` 并 `AddRef`，`defer` 里 `DecRef`。它分配一个容量 `nsegs+1` 的 `newSnapshot`，`refs: 1`、`creator: "introduceSegment"`。然后遍历老段的 `root.segment`：对每个老段，从 `next.obsoletes[id]` 取预计算的删除位图（没有就调 `DocNumbers` 重算），构造新的 `SegmentSnapshot` 副本，把删除位图并进去（`roaring.Or`），若是 `NestedSegment` 再补上嵌套子文档删除。只有 `newss.LiveSize() > 0` 的段才追加进 `newSnapshot.segment`，并给段 `AddRef`、把 `running` 记进 `offsets` 后按段文档数累加。

### 第七步：追加新段与合并 internal

若 `next.data != nil`，构造一个 `SegmentSnapshot`（`id: next.id`、`segment: next.data`，注释明确「take ownership of next.data's ref-count」——新段的引用已由构造方转交给快照），追加到末尾并记 offset。若段实现了 `FieldStatsReporter`，调 `UpdateFieldStats` 收集字段统计。接着复制老 internal：先整体拷贝 `root.internal`，再应用 `next.internal`——值为 nil 的键执行 `delete`，非 nil 的键覆盖。这让一批操作能原子地修改索引内部的键值状态（比如训练完成标记）。

### 第八步：原子换根与推进 epoch

`newSnapshot.updateSize()` 算完内存估算后，进入 `s.rootLock.Lock()`：若 `next.persisted != nil` 就把 channel 追加进 `s.rootPersisted`，若有回调就追加进 `s.persistedCallbacks`；然后执行关键的三行——`newSnapshot.epoch = s.nextSnapshotEpoch`、`s.nextSnapshotEpoch++`、`rootPrev := s.root`、`s.root = newSnapshot`、`atomic.StoreUint64(&s.stats.CurRootEpoch, s.root.epoch)`——最后解锁。这几行在写锁下完成，但只做指针赋值与整数自增，没有任何数据访问。解锁后对旧根 `DecRef`；对被丢弃的持久化段文件名调 `unmarkIneligibleForRemoval` 放开清理；最后 `close(next.applied)` 唤醒等待的写入线程。

### 第九步：读者抓快照与引用计数

`Reader()` 走 `currentSnapshot()`：读锁下取 `s.root`，非 nil 则 `AddRef`，返回。查询结束后 `IndexSnapshot.Close()` 调 `DecRef`。`DecRef` 在快照自己的 `m` 锁下递减 `refs`；归零时对每个段调 `s.segment.DecRef()`，并在 `parent != nil` 时 `go i.parent.AddEligibleForRemoval(i.epoch)`——用新 goroutine 是因为已经在锁内，不能在这里做清理。这个「读者持引用、最后一个读者负责触发回收」的模式，让老快照能安全地为进行中的查询服务，即使根早已换成新快照。

### 第十步：persist 与 merge 也走同一条换根路径

`introducePersist` 在写锁下取根、`AddRef`、分配 `nextSnapshotEpoch` 并自增，构造新快照时把 `persist.persisted` 里被替换的段换成 mmap 的文件段（`mmaped: 1`），其余段原样 `AddRef` 保留，offsets 逐项照抄，换根后 `close(persist.applied)`。`introduceMerge` 更复杂：它用 `mergedSegHistory` 追踪「哪些老段被哪些新段替代」，把合并期间新发生的删除通过 `oldNewDocIDs` 映射转嫁到新段上，用 `newSegmentsDeleted` 位图过滤掉已经全删的新段（`Count() > GetCardinality()` 才保留），最后同样换根、推进 epoch、通过 `notifyCh` 回传 `mergeTaskIntroStatus`。三条路径共享「构造新快照 → 换根 → 推进 epoch → DecRef 旧根」的骨架，这正是单引入器能把它们串行化的原因。

### 第十一步：epoch 等待如何避免竞态

持久化器要写的是「已经稳定下来的根」。它用 `epochWatcher{epoch: 当前根 epoch, notifyCh: ...}` 通过 `s.introducerNotifier` 注册，引入器在越过该 epoch 后 close 通道。这里有个微妙点：若注册时当前 epoch 已经被越过，`introducerLoop` 的下一轮扫描会立刻 close；若还没越过，就留到越过那轮才 close。观察者醒来后再去读根，读到的一定是 epoch ≥ 它等待值的快照。因为 epoch 单调递增且换根只在引入器里发生，这个「等水位」的语义不会因并发而破。合并器在 `merge.go` 里也用同样机制（`case s.persisterNotifier <- ew`）等待持久化水位。

<figure class="wiki-viz" data-viz="bleve-intro-step-machine" data-kind="step-machine" data-title="从 Batch 构造段到引入器换根并推进 epoch 的七个步骤"></figure>

### 第十二步：为什么乐观预计算放在锁外

`prepareSegment` 刻意把 `obsoletes` 的计算放在 `rootLock` 外。原因是 `DocNumbers(ids)` 要在段的词项/字典结构里查找每个 id，对大批文档可能很慢。若放在锁内，整个写入期都会挡住读者取根（虽然读锁是共享的，但写锁换根会被拖住）。放在锁外后，写入线程用一份带 `AddRef` 的老根快照做计算，期间根即使换了也不影响——因为老快照被引用计数保活。引入器拿到结果后若发现某个段的 obsoletes 缺失（老根换成了含新段的根，预计算没覆盖），就在 `introduceSegment` 里兜底重算。这是典型的「乐观加速 + 悲观兜底」：快路径无锁，慢路径保证正确。

### 第十三步：引入器 panic 不会拖垮进程

`introducerLoop` 开头挂了一个 `defer recover()`：若处理某个 introduction 时发生 panic，它调 `s.fireAsyncError(NewScorchError(introducer, fmt.Sprintf("panic: %v, path: %s", r, s.path), ErrAsyncPanic))` 把故障转成异步错误事件，再由 `s.asyncTasks.Done()` 收尾。这条路径对「单引入器」设计很重要——所有换根都挤在一个 goroutine 里，如果一次 panic 直接终止进程，代价太大；转成异步错误后，应用可以用 `onAsyncError` 回调决定是告警、重建索引还是关停。代价是 panic 之后引入器不再处理后续事件，根停在上一个快照——服务进入「只读可用、写入卡住」的降级态，而不是「全部崩溃」。理解这一点，才能明白为什么 f13 里 `fireAsyncError` 与 `ErrPersist` 是同一套错误通道：三个后台协程（引入、持久化、合并）都把不可恢复故障往同一个回调上送。

### 第十四步：换根路径上的统计计数器

三条引入路径都在入口/出口成对更新统计。`introduceSegment` 用 `TotIntroduceSegmentBeg` / `TotIntroduceSegmentEnd` 记录进出，`TotIntroducedItems` 累加新段文档数、`TotIntroducedSegmentsBatch` 累加段数；`introducePersist` 用 `TotIntroducePersistBeg` / `TotIntroducePersistEnd` 与 `TotPersistedItems`、`TotPersistedSegments`；`introduceMerge` 用 `TotIntroduceMergeBeg` / `TotIntroduceMergeEnd`，并按文件合并还是内存合并分别累加 `TotFileMergeIntroductionsSkipped`、`TotMemMergeIntroductionsSkipped`、`TotFileMergeIntroductionsObsoleted`、`TotMemMergeIntroductionsObsoleted`。每次换根都把新 epoch 写进 `CurRootEpoch`，并更新 `TotItemsToPersist`、`TotMemorySegmentsAtRoot`、`TotFileSegmentsAtRoot` 这三个「当前根构成」指标。这些计数器不是装饰：`persisterLoop` 用磁盘文件数与 `PersisterNapUnderNumFiles` 决定要不要小憩，让内存段攒够再一次合并落盘——引入器统计与持久化调度通过 `Stats()` 暴露的 `StatsMap` 间接耦合。写入侧的 `TotBatchIntroTime` / `MaxBatchIntroTime` 则记录从投递到等完 applied（和 persisted）的延迟，是定位「写为什么慢」的第一手数据。

## 一次操作里数据怎么变

设想一批写：新增文档 `d1`、删除文档 `d0`。`Batch` 把 `d1` 分析后交给 `segPlugin.NewUsing` 造出段 `S_new`（只含 d1），ids 列表是 `[d0, d1]`，internal 为空。`prepareSegment` 分配段号并对当前根里的每个老段 `S_old` 调 `DocNumbers([d0, d1])`，得到「d0 在 S_old 中是内部文档号 7」的位图，存进 `obsoletes[S_old.id]`。载荷投进 `introductions`，写入线程阻塞。

引入器取出载荷，`introduceSegment` 以老根 `R_e`（epoch=e）为基础组装新快照：对 `S_old`，取出 obsoletes 位图 `{7}`，与老删除位图 `roaring.Or`，得到新删除位图 `{7}`；`S_old.LiveSize()` 从 10 降到 9，仍大于 0，保留进新快照并 `AddRef`。然后追加 `S_new`，offsets 记成 `[0, 9]`。换根时新快照拿到 epoch `e+1`，`s.root` 指向它，`CurRootEpoch` 更新，`close(applied)`——`Batch` 返回。此刻开始的新查询 `Reader()` 拿到 epoch `e+1` 的快照，能看到 d1、看不到 d0；在此之前已经抓到 epoch `e` 快照的查询继续看老视图，直到自己 `Close()`。

| 阶段 | 读者看到的根 | 段集合 | d0 | d1 |
|---|---|---|---|---|
| 构造段中 | 老快照 epoch=e | `S_old` | 可见 | 不存在 |
| 引入器组装中 | 老快照 epoch=e | `S_old`（尚未并删除） | 可见 | 不存在 |
| 换根后 | 新快照 epoch=e+1 | `S_old`+删除位图、`S_new` | 已删 | 可见 |
| 老查询结束前 | 仍持 epoch=e 引用 | 老段集合不变 | 仍可见 | 仍不存在 |

<figure class="wiki-viz" data-viz="bleve-epoch-notify-seq" data-kind="sequence-diagram" data-title="写入线程、引入器与读端的时序：通知后换快照，查询全程无锁"></figure>

### 纯删除批也要走引入器

若一批只有删除没有新增，`analysisResults` 为空、`newSegment` 为 nil，但 `prepareSegment` 仍然投递一个 `data == nil` 的 introduction。引入器在组装新快照时不追加新段，只把 obsoletes 并进老段的删除位图，同样换根、推进 epoch。这保证「删除也是一次有版本的可见性变更」，读者不会在某个中间态看到删除只生效了一半。

### 换根失败时读者不受影响

若 `introduceSegment` 在某老段 `DocNumbers` 报错，它会把错误送进 `next.applied` 并 `close`，同时 `newSnapshot.DecRef()` 丢弃半成品；根没有换，epoch 没有推进。老快照继续服务。`Batch` 收到错误原样返回，用户可以在更高层重试。这个失败路径再次体现「先建新快照、再换根」的好处：失败时老结构毫发无损。

### 两个 epoch 各自的用途

`root.epoch` 与 `nextSnapshotEpoch` 不是一回事。前者描述「现在与读者见面的是哪一版」，后者是分配器状态。`SegmentSnapshot` 还有独立的 `id`（来自 `nextSegmentID`），用于把段与快照中的删除位图对应起来。这三层编号——段号、快照 epoch、文档号偏移——各管一件事：段号标识物理段，epoch 标识逻辑版本，offsets 把段内文档号拼成全局文档号。

### 与持久化器、合并器的接力

引入器推进 epoch 后，等待中的持久化器醒来，把 epoch=e+1 的根写进 `root.bolt`（快照谱系）；写完后通过 `s.persists` 投递一个 `persistIntroduction`，引入器再走一次换根把内存段换成 mmap 段（epoch 再加一）。合并器则在后台挑段合并，合并完通过 `s.merges` 投递 `segmentMerge`，引入器又换一次根。于是一个完整生命周期里，同一批文档会经历多次 epoch：引入（可见）→ 持久化（落盘）→ 合并（物理压缩），每次换根都让老快照多一个引用持有者，直到所有读者退出才回收。

## 关键取舍

### 取舍一：单引入器串行化换根，换吞吐换确定性

三条改根路径全部挤进一个 goroutine 的 `select`。好处是根快照的演化是一条无分叉的直线，epoch 天然单调，不需要写写互斥；代价是所有换根都得排队，批量写多的时候 `introductions` 通道会成为串行瓶颈。Bleve 选择把复杂度集中在引入器这一个点，而不是分散到多条加锁路径——对于「读多写少」的检索场景，这个取舍很划算。

### 取舍二：不可变段 + 引用计数，换内存开销换无锁读

每个新快照都复制一遍段指针数组与 internal map，老快照要等最后一个读者退出才回收。这带来额外的内存与 GC 压力，但换来查询全程不拿数据锁。对搜索这种高并发、长尾延迟敏感的路径，无锁的价值远大于快照复制的成本。

### 取舍三：乐观预计算放锁外，换一次兜底重算换低锁竞争

`obsoletes` 在锁外算，快路径无锁；引入器发现缺失才重算。这让写线程最贵的字典查找不占着根锁，代价是偶尔重复计算。这是「把锁内工作挪到锁外」的经典模式，前提是能接受 stale 数据并用引用计数兜底正确性。

### 取舍四：unsafeBatch 把持久化从同步路径剥离

默认路径下 `Batch` 要等 `<-persisted` 才返回，保证返回即持久化；`unsafeBatch` 打开后跳过这一步，写入更快但返回时数据只保证可见、不保证落盘。这个开关把「可见性」与「持久性」解耦，让调用方按场景选——索引重建时可关掉追求速度，关键数据则保留默认。

## 边界与常见误解

**误解一：以为 epoch 是段编号。** 不是。epoch 是快照版本，段号来自 `nextSegmentID`，两者分别自增、互不相等。

**误解二：以为换根时读者会被锁住。** 不会。写锁只包住指针赋值与 epoch 自增，读者的 `AddRef` 在极短读锁内完成，数据访问全程无锁。

**误解三：以为删除会改写段文件。** 不会。段不可变，删除只写进 `SegmentSnapshot.deleted` 位图；全删的段在换根后才被标记可清理。

**误解四：以为纯删除批不产生新快照。** 会产生。`data == nil` 的 introduction 仍会换根、推进 epoch，删除因此也有版本号。

**误解五：以为 `Batch` 返回只意味着段已构造完。** 默认路径下它等的是 `<-applied` 再加 `<-persisted`；只有 `unsafeBatch` 才在 applied 后返回。

**误解六：以为 `obsoletes` 一定准确。** 它是锁外乐观预计算的结果，可能没覆盖换根后新出现的段；引入器会对缺失项调 `DocNumbers` 兜底重算。

**误解七：以为老快照换根后立刻被回收。** 不会。它要等最后一个读者 `Close()` 触发 `DecRef` 归零，才在 `AddEligibleForRemoval` 里放开文件清理。

**误解八：以为 merge 和 persist 各自加锁换根。** 它们都把结果投进通道，由同一个 `introducerLoop` 串行处理，没有独立写锁。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `index/scorch/scorch.go` | `Batch` / `prepareSegment` | 构造不可变段、打包 introduction、等待 applied |
| `index/scorch/scorch.go` | `currentSnapshot` / `Reader` | 读侧抓根快照并 AddRef，实现无锁读 |
| `index/scorch/introducer.go` | `introducerLoop` | 单一 select 串行处理四类事件 |
| `index/scorch/introducer.go` | `introduceSegment` | 组装新快照、并删除位图、换根推进 epoch |
| `index/scorch/introducer.go` | `epochWatcher` | 水位线通知，唤醒等待 epoch 的后台协程 |
| `index/scorch/snapshot_index.go` | `IndexSnapshot` / `DecRef` | 不可变读视图与引用计数回收 |
| `index/scorch/snapshot_segment.go` | `SegmentSnapshot` / `LiveSize` | 段包装、删除位图与存活文档数 |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`index/scorch/` 下引入器、快照与持久化器的全部符号出处。
- [Scorch 段格式子模块 zapx](https://github.com/blevesearch/zapx)：`segPlugin.NewUsing` 构造的不可变段的物理格式实现。
- [bleve_index_api 索引契约](https://github.com/blevesearch/bleve_index_api)：`IndexReader`、`Batch`、`BatchCallback` 的接口定义。
- [RoaringBitmap](https://github.com/RoaringBitmap/roaring)：删除位图 `roaring.Or` 与 `DocNumbers` 背后的位图实现。

## 与主核 / AI 的关系

主核（`engine/db/`）用 WAL 定义提交点：任何页修改先记日志，崩溃后按 LSN 重放，事务是明确的原子边界。Scorch 的做法不同——它的「提交点」是换根那一刻，持久化只是把已经可见的快照刷到 bolt，因此已确认写入在崩溃后可能丢失（见 f13）。两种模型对应两类需求：要求不丢数据就得自己拥有日志，要求高并发读就优先考虑不可变快照。

对 agent 记忆系统的三条启示：其一，**不可变快照 + 单写入点是做并发读最简单可靠的方案**——把状态收敛到一个 goroutine 串行发布，读者只抓引用，比到处加锁更好维护。其二，**版本号要做成可等待的水位线**——`epochWatcher` 这种「等水位而非轮询」的模式，适合协调后台持久化、压缩与前台写入。其三，**乐观预计算配悲观兜底**——把昂贵工作挪到锁外，用引用计数保活旧视图，再在关键点兜底重算，是兼顾吞吐与正确的通用手法。
