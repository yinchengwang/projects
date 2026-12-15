---
project: elasticsearch
feature: merge-execution-process
title: Merge 的执行过程：从读旧段、包装裁剪到新段提交与失败清理
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/engine/ThreadPoolMergeScheduler.java
    symbols: [doMerge, wrapForMerge, MergeTask, run, abort, handleMergeException, mergeTaskFinishedRunning, mergeTaskDone, RateLimitedIndexOutput, mergeSource]
  - path: server/src/main/java/org/elasticsearch/index/engine/SizeTrackingOneMerge.java
    symbols: [SizeTrackingOneMerge, mergeFinished, mergedSegmentSizeInBytes, wrapForMerge, getMergeInfo, segmentDropped]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [getIndexWriterConfig, wrapMergePolicy, maybeFlushAfterMerge, PruningMergePolicy, SoftDeletesRetentionMergePolicy, PrunePostingsMergePolicy, ShuffleForcedMergePolicy, setSoftDeletesField, setMergedSegmentWarmer, setReaderPooling]
  - path: server/src/main/java/org/elasticsearch/index/engine/PruningMergePolicy.java
    symbols: [PruningMergePolicy, wrapReader, PruningFilterCodecReader, PruningDocValuesProducer, PruningStoredFieldsReader, recoverySourceToKeep]
  - path: server/src/main/java/org/elasticsearch/index/engine/PrunePostingsMergePolicy.java
    symbols: [PrunePostingsMergePolicy, OnlyLiveDocsPostingsEnum, fullyDeletedSegment, liveDocs, wrapReader]
  - path: server/src/main/java/org/elasticsearch/index/engine/MergeTracking.java
    symbols: [MergeTracking, mergeStarted, mergeFinished, onGoingMerges, stats]
  - path: server/src/main/java/org/elasticsearch/index/engine/MergeMetrics.java
    symbols: [MergeMetrics, markMergeMetrics, onAborted, onFailure]
---

# Merge 的执行过程：从读旧段、包装裁剪到新段提交与失败清理

## 先讲个场景

向一个持续写入的索引灌入几万条文档后，`_cat/segments` 里会出现一批小段：每次 refresh 生成一段，段里埋着被更新或删除文档留下的旧版本。查询时要打开所有这些段的 reader，段越多、打开文件与遍历 postings 的成本越高。这时后台合并会挑出若干段，把它们的存活文档读出来、写进一个新段，新段完成后一次性替换掉旧段集合，旧文件随后被回收。从使用者视角，合并前后能搜到的文档一条不少，但 `_cat/segments` 从"十几个小段"变成"一两个大段"，查询延迟随之下降。这一过程横跨多个层次：Lucene 的 IndexWriter 真正执行段的读取与写入，ES 这一侧在它外面套上裁剪、限速、大小跟踪与失败上报等一层层包装。理解这一页，关键是看清 ES 在合并的哪个时刻做了什么、哪些环节属于依赖库而不在本仓——把 ES 侧的钩子讲透，比隔空推测 Lucene 内部写文件的过程更有价值。

<figure class="wiki-viz" data-viz="es-mergeexec-steps" data-kind="step-machine" data-title="一次合并从读旧段到写新段的步骤"></figure>

## 一句话职责

Merge 执行过程的职责是：在合并线程里把多个旧段的存活文档读出、经过软删除裁剪与限速写入聚成一个新段，在提交点捕获新段大小并原子替换段集合，任何中途失败都显式中止并上报，保证段集合始终处于一致状态。

## 机制是什么

### 合并的执行者与边界

`ThreadPoolMergeScheduler.MergeTask.run()` 是一次合并的 ES 侧入口。它先调 `beforeMerge(onGoingMerge)`，把合并时间起点用 `mergeStartTimeNS.compareAndSet(0L, System.nanoTime())` 原子写入，接着 `mergeTracking.mergeStarted` 登记在途合并、`mergeMetrics.moveQueuedMergeBytesToRunning` 把字节从排队移到在跑，然后才进入 `doMerge(mergeSource, onGoingMerge.getMerge())`。`doMerge` 本身极薄：一句 `mergeSource.merge(oneMerge)` 把执行委托给 Lucene，外面只包了一层异常分级。真正"读旧段、写新段"的循环在 Lucene 依赖里，本仓子树没有它的源码——这一点必须在开始读代码前就认清，否则会找不到并不存在的实现。

### 三层 reader 包装决定写进新段的是什么

`InternalEngine.getIndexWriterConfig()` 在把策略交给 IndexWriter 之前套了三层：`PruningMergePolicy` 裁掉不再需要的 `_recovery_source`、`_seq_no`、`_id` stored field 与 doc values；`SoftDeletesRetentionMergePolicy` 按保留查询判断哪些软删除文档可以清掉；`PrunePostingsMergePolicy` 把已删除文档的 `_id` postings 丢掉。三者都继承 `OneMergeWrappingMergePolicy`，通过覆写 `wrapForMerge(CodecReader)` 在合并读取前换掉 reader。也就是说，合并"读旧段"读到的并不是原始段，而是被裁剪过的视图——写进新段的内容在读取这一刻就已经被筛选。

### 限速写入如何叠加在合并 IO 上

`ThreadPoolMergeScheduler.wrapForMerge(merge, in)` 返回一个 `FilterDirectory`，其 `createOutput` 与 `createTempOutput` 都用 `new RateLimitedIndexOutput(mergeTask.rateLimiter, ...)` 包住底层输出。两层 wrapForMerge 串在一起：ES 的策略包装先裁剪 reader，调度器的目录包装再限制写出速率。类注释给出全节点近似速率 `thread_pool_size * targetMBPerSec`，因为限速器是每任务一份。合并写入不是"想写多快写多快"，而是被自适应速率阀控制着，避免拖垮在线查询。

### 提交点是唯一安全的大小采样时刻

`SizeTrackingOneMerge` 的类注释解释了为什么大小必须在 `mergeFinished` 里读：`SegmentCommitInfo.sizeInBytes()` 的缓存没有同步，段代际前进（删除或 doc values 更新写入）时会重置；合并提交后新段对 IndexWriter 可见，它在自己的锁下修改这个段，合并线程事后再读会看到 `-1`、陈旧值或不完整的文件集。`mergeFinished` 在持有 IndexWriter 锁、且其他线程还碰不到新段的窗口里调用，是唯一安全的读点。读到的值被存进 `volatile OptionalLong mergedSegmentSizeInBytes`，`ThreadPoolMergeScheduler.MergeTask.getNewSegmentSize` 从它取值，读不到时回退到 `estimatedMergeBytes`。

### 成功与失败的分叉

`doMerge` 吞掉 `MergePolicy.MergeAbortedException`，其他异常则记 `mergeMetrics.onFailure(indexMode, t)`、调 `oneMerge.setAborted()` 再 `handleMergeException(t)` 抛成 `MergeException`。`MergeTask.abort()` 是另一条路径：它调 `OneMerge.setAborted()` 让 IndexWriter 在执行中检查标记，被中止的段重新开放给后续合并。两条路径都保证"失败的合并不会留下半新段"。任务结束时无论成败都会走到 `mergeTaskFinishedRunning` 与 `mergeTaskDone`，后者递增 `doneMergeTaskCount`、减掉在跑字节并回调 `mergeExecutedOrAborted`。

## 数据结构长什么样

### OneMerge 与它携带的诊断

`MergePolicy.OneMerge` 是 Lucene 提供的合并单元，ES 侧通过 `SizeTrackingOneMerge` 包装它：`构造时 super(wrapped)` 并保存 `wrapped`，覆写 `wrapForMerge` 把 reader 包装透传给内层。合并完成后 `mergeFinished(boolean success, boolean segmentDropped)` 分三种情况写大小：成功且段被丢弃（全删）记 0；成功且有 `getMergeInfo()` 读 `mergeInfo.sizeInBytes()`；读失败只记 debug 日志、不失败合并。`OptionalLong` 的空值刻意区别于 0——注释写明失败与中止的合并返回 empty，这样"0"就能无歧义地表示"这个合并没产出字节"。

### 裁剪包装的 reader 视图

`PruningMergePolicy.wrapReader` 先用 `retainSourceQuerySupplier.get()` 造一个 `IndexSearcher` 的 weight，算出需要保留 `_recovery_source` 的文档 BitSet（名为 `recoverySourceToKeep`）。若这个 bitset 的 cardinality 等于 `reader.maxDoc()`，说明全部要保留，直接返回原 reader 不做裁剪——注释说算 cardinality 比跳过整批合并便宜。否则构造 `PruningFilterCodecReader`，它的 `getDocValuesReader()` 返回 `PruningDocValuesProducer`、`getFieldsReader()` 返回 `PruningStoredFieldsReader`，分别按 bitset 过滤 `_recovery_source`/`_seq_no` 数值域与 stored field。`PrunePostingsMergePolicy` 则用 `OnlyLiveDocsPostingsEnum` 在 `nextDoc()` 里循环跳过 `liveDocs.get(docId) == false` 的文档，把删除文档的 `_id` 从倒排表里抹掉。

### 在途合并的统计容器

`MergeTracking` 用 `ConcurrentCollections.newConcurrentSet()` 存 `onGoingMerges`，对外只暴露 `Collections.unmodifiableSet` 视图。`mergeStarted` 累加 `currentMerges`、`currentMergesNumDocs`、`currentMergesSizeInBytes`，`mergeFinished` 反向减掉并累加 `totalMergesNumDocs`、`totalMergesSizeInBytes`、`totalMerges`，还从 `merge.getMergeProgress().getPauseTimes()` 取出 STOPPED 与 PAUSED 的纳秒数记入停止/节流时间。`stats()` 把这些计数器汇总成 `MergeStats`，其中 `mbPerSecAutoThrottle` 直接读调度器传进来的自适应速率 supplier。

### 合并产生的指标

`MergeMetrics.markMergeMetrics(merge, mergedSegmentSize, tookMillis)` 累加 `mergeSizeInBytes`（读入字节）、`mergeMergedSegmentSizeInBytes`（新段实际大小）、`mergeNumDocs` 与 `mergeTimeInSeconds`。`onFailure` 按索引模式与错误类型增加失败计数，还会识别 blob store 客户端失败单独记 transient 指标；`onAborted` 记中止数。`MergeEventListener` 的 `onMergeQueued`、`onMergeStarted`、`onMergeCompleted`、`onMergeAborted` 四个回调把生命周期事件抛给监听方。

### 目录包装的两处覆写

`wrapForMerge` 返回的匿名 `FilterDirectory` 覆写了两个方法，而不是只包 `createOutput`。`createTempOutput` 也用 `RateLimitedIndexOutput` 包住底层输出，注释写明"临时输出也限速，以便检查中止的合并"——合并过程中写出的中间文件同样计入 IO 预算，且中止标记可以在这些调用里被触发检查。两个覆写都先 `ensureOpen()`，保证包装目录在关闭后不再接受新输出。

### 进度对象承担中止与限速两端

`MergePolicy.OneMerge.getMergeProgress()` 返回的 `OneMergeProgress` 同时被两处使用：限速器 `MergeRateLimiter` 基于它把 STOPPED 与 PAUSED 的暂停时长累计出来；`MergeTracking.mergeFinished` 从它的 `getPauseTimes()` 里取出这两个暂停原因的纳秒数，换算成毫秒记入 `totalMergeStoppedTime` 与 `totalMergeThrottledTime`。同一个进度对象既服务于"写入时该停多久"，又服务于"事后统计停了多久"，解释了为什么限速与统计能对齐到同一份数据。

### 段集合的可见性字段

`InternalEngine.lastCommittedSegmentInfos` 是 `volatile SegmentInfos`，合并本身不直接写它；`refreshLastCommittedSegmentInfos()` 在提交或 refresh 后重新 `store.readLastCommittedSegmentsInfo()` 赋值。与之配合的是 `preCommitSegmentGeneration` 与 `lastUnsafeSegmentGenerationForGets` 两个 `AtomicLong`，分别记录提交代际与实时读可见的段代际。合并产生新段后，读侧能否看到它取决于这些代际怎么推进——这解释了为什么合并完成后还要靠 refresh 与 flush 才能把进度暴露给查询。

<figure class="wiki-viz" data-viz="es-mergeexec-state-diff" data-kind="state-diff" data-title="合并前后段集合与文档总数"></figure>

## 怎么实现的

### 第一步：从队列取出任务并登记开始

线程池执行器 `enqueueMergeTaskExecution` 的 runnable 循环从 `queuedMergeTasks.take()` 取最小任务，调 `smallestMergeTask.schedule()` 得到 RUN/ABORT/BACKLOG。判为 RUN 后 `runMergeTask` 触发 `MergeTask.run()`。它先断言 `hasStartedRunning() == false`，再断言 `runningMergeTasks.containsKey(onGoingMerge.getMerge())`——注释强调 `runNowOrBacklog` 必须在实际运行前被调用。然后调 `beforeMerge` 钩子，`mergeStartTimeNS.compareAndSet(0L, System.nanoTime())` 原子落开始时间。

### 第二步：登记在途与字节搬迁

`mergeTracking.mergeStarted(onGoingMerge)` 把合并加入集合并累计当前合并数/文档数/字节数；`mergeMetrics.moveQueuedMergeBytesToRunning(onGoingMerge, mergeMemoryEstimateBytes)` 把估算内存从排队减到在跑。verbose 模式下打一行 `merge task ... start`。这两步在 `try` 里，保证即使后续异常也能进入 finally 的收尾链。

### 第三步：doMerge 委托真正执行

`doMerge(mergeSource, oneMerge)` 一句 `mergeSource.merge(oneMerge)` 触发 Lucene 的合并循环：打开参与段的 reader、通过 `wrapForMerge` 拿裁剪包装、逐文档读出存活内容、写入新段文件。ES 不插手这个循环，只在它外面做异常分级：捕获 `Throwable` 后，若是 `MergeAbortedException` 就吞掉（与 Lucene 原生 `ConcurrentMergeScheduler` 一致），否则 `mergeMetrics.onFailure(indexMode, t)`、`oneMerge.setAborted()`、`handleMergeException(t)`。注意当前合并被中止后"当前这次合并算完成但不算成功"，`success` 由 `onGoingMerge.getMerge().isAborted() == false` 决定。

### 第四步：reader 裁剪在读取前生效

策略包装链在 `getIndexWriterConfig` 里组装：基础策略 → `PruningMergePolicy`（带 `_recovery_source` 字段名、保留查询 supplier、TSDB 判断、是否裁 seqno）→ 内层 `SoftDeletesRetentionMergePolicy`（软删除字段与保留查询）→ `PrunePostingsMergePolicy`（`_id` 字段，且必须套在软删除策略之前，否则只有本来就要删的文档才会被裁 postings）→ `SHUFFLE_FORCE_MERGE` 为真时套 `ShuffleForcedMergePolicy` → 最外层 `wrapMergePolicy` 套 `SizeTrackingOneMerge`。每层都实现同一个 `MergePolicy` 接口，IndexWriter 只见最外层。合并读取时每层 `wrapForMerge` 依次把自己那层 reader 包上去。

### 第五步：限速目录在写入前生效

`ThreadPoolMergeScheduler.wrapForMerge(merge, in)` 在合并真正开始前由 IndexWriter 调用。它先检查 `merge.isAborted()`，为真返回原目录；否则从 `runningMergeTasks` 取任务，取不到抛 `IllegalStateException("associated merge task for executing merge not found")`——这条断言把"能跑的合并必然对应一个在跑任务"固化成运行时不变量。返回的 `FilterDirectory` 覆写 `createOutput`/`createTempOutput`，都包上 `RateLimitedIndexOutput`，并断言 context 是 `IOContext.Context.MERGE`。临时输出也限速，注释解释为"顺便检查中止的合并"。

### 第六步：提交时捕获新段大小

Lucene 提交合并时调 `OneMerge.mergeFinished(success, segmentDropped)`，被 `SizeTrackingOneMerge` 覆写。它先 `super.mergeFinished`，再按三种情况写 `mergedSegmentSizeInBytes`。关键信息是这个调用发生在持有 IndexWriter 锁、且新段还没被其他线程触碰的窗口——类注释用整段解释为什么不能事后读：缓存无同步、代际前进会重置、并发修改下可能读到 -1 或半成品。`ThreadPoolMergeScheduler.MergeTask.getNewSegmentSize` 在指标上报时才读这个值，读不到回退到估算值，并断言合并必须是 `SizeTrackingOneMerge` 实例，否则报 "merges must be wrapped in a SizeTrackingOneMerge"。

### 第七步：成功收尾的指标与跟踪

`MergeTask.run` 的 `finally` 链按层展开：内层 finally 里 `mergeTracking.mergeFinished(merge, onGoingMerge, tookMS)` 移除在途合并、累加总量与停止/节流时间；`afterMerge(onGoingMerge)` 钩子被调，`InternalEngine.EngineThreadPoolMergeScheduler` 在这一步做 `maybeFlushAfterMerge(merge)`——合并完成后可能触发一次 flush，把合并进度写回提交点。外层 finally 里 `mergeTaskFinishedRunning(this)` 从 running map 移除任务并 `enqueueBackloggedTasks()` 放行积压；`mergeTaskDone` 递增 done 计数、减在跑字节、回调 `mergeExecutedOrAborted` 并重算节流状态。最后以 `MergeTrigger.MERGE_FINISHED` 再调一次 `merge()`，让新段触发后续合并检查。

### 第八步：强制合并的老新段交织

若 `SHUFFLE_FORCE_MERGE` 为真（系统属性 `es.shuffle_forced_merge`，默认 true），`ShuffleForcedMergePolicy` 只覆写 `findForcedMerges` 与 `findForcedDeletesMerges`，用 `interleaveList` 把段按名字排序后双指针从两端交替取、每对把较小段放前。这样一次强制合并同时吞新老段，时间序列索引合并后仍能高效查近期数据。它不改变普通后台合并的选择顺序——这是把打散代价限制在用户显式请求路径上的取舍。

### 第九步：中止路径的清理

`abort()` 要求 `hasStartedRunning() == false` 且任务不在 running map 里，然后 `OneMerge.setAborted()`、`moveQueuedMergeBytesToRunning`（字节移到在跑，因为任务会短暂运行）、CAS 写开始时间，最后 `doMerge` 让 IndexWriter 有机会执行 `OneMerge.close`。注释解释：Lucene 把从 `MergeSource.getNextMerge` 拉出的合并视为 running，会等它完成；只调 `onMergeFinished` 不够，必须真正跑一次 doMerge 才能满足这个约定。被中止段的 `isAborted()` 为真时，`wrapForMerge` 直接返回原目录，不再包装限速输出。

### 第十步：新的段集合如何可见

新段写完后由 Lucene 在 `IndexWriter` 内部把新 `SegmentCommitInfo` 加入段集合，并移除被合并的旧段——这个"原子切换"发生在依赖库里，本仓子树不提供源码。ES 侧能观测到的接口是 `InternalEngine.lastCommittedSegmentInfos`（一个 `volatile SegmentInfos`）与 `refreshLastCommittedSegmentInfos()`：提交或 refresh 后重新读取提交点，让后续查询看到新的段集合。合并本身不直接改这个字段；它通过 `maybeFlushAfterMerge` 与后续 refresh/commit 间接影响可见性。把这条边界写清楚，能避免误把 Lucene 的段切换当成 ES 代码。

### 第十一步：合并后段的复合文件决策

`MergePolicyConfig.CompoundFileThreshold` 在两家策略上设置 CFS 参数：比率模式设 `noCFSRatio`，字节模式设 `noCFSSize`。Lucene 提交合并时按"新段是否小于阈值"决定打包成复合文件。新段越大越可能保持裸文件，文件句柄数随之变化——这是合并执行结果影响物理文件形态的又一处耦合。ES 通过同一份 `index.compound_format` 设置控制两家策略，不为每种策略单开配置。

## 一次操作里数据怎么变

跟踪一次普通后台合并，观察每步只改一处状态。

| 步 | 对象 | 状态变化 |
|---|---|---|
| 0 | MergeTask 队列 | 任务被 `take()` 取出，`schedule()` 判 RUN |
| 1 | running map | 任务从排队移至 running，字节从排队移到在跑 |
| 2 | OnGoingMerge | `mergeStarted` 加入在途集合，计数累加 |
| 3 | CodecReader | 三层 `wrapForMerge` 套上裁剪视图 |
| 4 | Directory | `wrapForMerge` 套上限速输出目录 |
| 5 | 新段文件 | Lucene 逐文档写出，被中止标记可随时打断 |
| 6 | SizeTrackingOneMerge | `mergeFinished` 捕获 `mergeInfo.sizeInBytes()` |
| 7 | 段集合（Lucene） | 新段加入、旧段移除，原子切换（依赖库内） |
| 8 | MergeTracking / MergeMetrics | 移除在途、累加总量与耗时 |
| 9 | running map | `mergeTaskFinishedRunning` 放行一个积压任务 |
| 10 | IndexWriter | `maybeFlushAfterMerge` 把进度写回提交点 |

### 读到的不是原始段

`wrapForMerge` 的三层包装让合并线程看到的 reader 已经被裁剪：软删除中不该保留的文档被过滤，`_id` postings 只留存活文档，`_recovery_source`/`_seq_no` 在已完全复制的文档上被剔除。写进新段的是这个视图，因此合并同时完成了"压缩"与"清理"两件事。`PrunePostingsMergePolicy` 的注释强调它必须套在 `SoftDeletesRetentionMergePolicy` 之前：顺序反了，就只有本来就要删的文档才会被裁 postings，白做一场。

### 提交前后的大小为什么不同

合并前 `estimatedMergeBytes` 是估算值，用于排队优先级与内存预算；提交时 `mergeInfo.sizeInBytes()` 是确切值，被 `SizeTrackingOneMerge` 捕获用于指标。事后读取不可靠，所以采样点必须卡在持有锁的 `mergeFinished` 窗口。这个设计把"统计准确"与"线程安全"绑定在同一个时刻。

### 失败时段集合如何处理

被中止的合并不会把半成品段加入段集合：`setAborted()` 让 IndexWriter 在执行中停下，涉及的段重新开放给后续合并。异常路径还会 `handleMergeException` 抛成 `MergeException`，由引擎的 `mergeException` 决定要不要把分片标红。段集合因此始终是"要么旧段完整、要么新段完整"的两种一致状态之一。

### 成功后的下一步

<figure class="wiki-viz" data-viz="es-mergeexec-failure-flow" data-kind="flow-chart" data-title="中途失败的清理分支"></figure>

`merge(MergeTrigger.MERGE_FINISHED)` 递归检查：新段与剩余段可能满足新的合并条件，于是产生下一批合并任务。`maybeFlushAfterMerge` 可能触发 flush，让合并进度落到提交点。段数就此逐步收敛，而不是一次合并后停止。

## 关键取舍

### 包装链 vs 直接改 Lucene

ES 选择在 `OneMergeWrappingMergePolicy` 上叠加裁剪与跟踪，而不是修改 Lucene 的合并循环。收益是升级 Lucene 时改动面小、横切关注点彼此独立；代价是同一份"读到的段"被多层 reader 包装，排查"为什么某个字段没写进新段"必须顺着包装链逐层看。

### 提交时采样 vs 事后采样

在 `mergeFinished` 里读大小能保证一致与准确，代价是必须在那个窗口里同步读取，且失败时只能回退估算值。`OptionalLong` 的空值设计让"没读到"与"产出 0 字节"可区分，避免把失败伪装成小段。

### 中止 vs 重试

合并失败选择显式中止并上报，而不是在 ES 层重试。好处是失败原因不会被掩盖、段集合保持一致；代价是运维看到的是"合并失败"指标而非自动恢复——恢复靠后续合并重新挑段，不保证立即发生。

### 强制合并打散 vs 时间局部性

`ShuffleForcedMergePolicy` 牺牲了严格的时间局部性，换来新老段混合后近期查询效率。它只对强制合并生效，普通后台合并保持原顺序——把取舍限制在用户显式请求的路径上。

## 边界与常见误解

**误解一：以为合并的段读写循环实现在本仓。** 不在。本仓子树只有 ES 侧的包装、调度、跟踪与异常分级，`mergeSource.merge(oneMerge)` 才是触发点，真正的读写循环在 Lucene 依赖里。

**误解二：以为合并读的是原始段文件。** 不是。`wrapForMerge` 叠加了软删除保留、`_id` postings 裁剪与 `_recovery_source`/`_seq_no` 裁剪，写进新段的是裁剪后的视图。

**误解三：以为新段大小可以在合并后随便读。** 不行。`sizeInBytes()` 缓存无同步，合并后 IndexWriter 会并发修改段，只有持锁的 `mergeFinished` 窗口是安全点。

**误解四：以为 `OptionalLong.empty()` 表示 0 字节。** 不。0 用 `OptionalLong.of(0L)` 表示"全删后没产出"；empty 表示失败或中止，两者刻意区分。

**误解五：以为合并失败会写半个段进段集合。** 不会。`setAborted()` 让 IndexWriter 停下，涉及的段重新开放给后续合并，段集合保持一致。

**误解六：以为 `ShuffleForcedMergePolicy` 对每次合并都打散。** 不。它只覆写强制合并的两个方法，普通后台合并走内层策略原样返回。

**误解七：以为合并完成后新段立刻可搜。** 不一定。合并本身不直接改 `lastCommittedSegmentInfos`；新段可见要等 refresh 或 commit 重新读提交点。

**误解八：以为 `maybeFlushAfterMerge` 是合并的一部分。** 它是 `afterMerge` 钩子里的 ES 侧动作，目的是把合并进度写回提交点，不属于 Lucene 的段读写循环。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/engine/ThreadPoolMergeScheduler.java` | `doMerge` / `wrapForMerge` / `MergeTask.run` | 执行委托、限速目录与生命周期 |
| `server/src/main/java/org/elasticsearch/index/engine/SizeTrackingOneMerge.java` | `mergeFinished` / `mergedSegmentSizeInBytes` | 提交时捕获新段大小 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `getIndexWriterConfig` / `maybeFlushAfterMerge` | 包装链组装与合并后 flush |
| `server/src/main/java/org/elasticsearch/index/engine/PruningMergePolicy.java` | `wrapReader` / `PruningFilterCodecReader` | `_recovery_source` 与 `_seq_no` 裁剪 |
| `server/src/main/java/org/elasticsearch/index/engine/PrunePostingsMergePolicy.java` | `OnlyLiveDocsPostingsEnum` | 删除文档的 `_id` postings 裁剪 |
| `server/src/main/java/org/elasticsearch/index/engine/MergeTracking.java` | `mergeStarted` / `mergeFinished` | 在途集合与合并统计 |
| `server/src/main/java/org/elasticsearch/index/engine/MergeMetrics.java` | `markMergeMetrics` / `onFailure` / `onAborted` | 合并指标与失败计数 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`ThreadPoolMergeScheduler`、`SizeTrackingOneMerge` 的源码出处。
- [Lucene MergePolicy.OneMerge 文档](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/MergePolicy.OneMerge.html)：`mergeFinished`、`wrapForMerge` 与 `MergeSource.merge` 的原始契约（本仓未包含实现源码）。
- [Elasticsearch 强制合并 API](https://www.elastic.co/guide/en/elasticsearch/reference/current/indices-forcemerge.html)：`_forcemerge` 与打散行为的官方说明。

## 与主核 / AI 的关系

这一页给出的核心经验是：**当核心循环属于外部依赖时，把钩子与边界讲清楚比描述循环更有价值。** 五点具体经验：

1. **包装链即语义。** 合并读到什么由 `wrapForMerge` 的叠加顺序决定，改语义先改包装顺序，而不是去改依赖库。
2. **采样点必须和锁绑定。** 统计值只有在不变量成立的窗口里才可信，`mergeFinished` 持锁读大小是典型范例。
3. **空值与零要区分。** `OptionalLong.empty()` 与 `0` 表达不同事实，让"没读到"不会被误读成"产出为空"。
4. **失败要显式收口。** `setAborted()` + `handleMergeException` 把失败变成可观测事件，段集合始终保持两种一致状态之一。
5. **区分"依赖库的动作"与"本侧的动作"。** 段切换发生在 Lucene，flush 是 `afterMerge` 钩子里的 ES 动作——把边界写清楚，读者才不会在错误的子树里找源码。
