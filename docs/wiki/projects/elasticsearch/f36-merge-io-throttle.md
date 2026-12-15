---
project: elasticsearch
feature: merge-io-throttle
title: Merge 的 IO 限流：自适应速率、限速输出与写入侧节流
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/engine/ThreadPoolMergeExecutorService.java
    symbols: [MIN_IO_RATE, MAX_IO_RATE, START_IO_RATE, targetIORateBytesPerSec, newTargetIORateBytesPerSec, submitMergeTask, usingMaxTargetIORateBytesPerSec, getTargetIORateBytesPerSec, concurrentMergesFloorLimitForThrottling, concurrentMergesCeilLimitForThrottling]
  - path: server/src/main/java/org/elasticsearch/index/engine/ThreadPoolMergeScheduler.java
    symbols: [wrapForMerge, RateLimitedIndexOutput, MergeTask, setIORateLimit, newMergeTask, checkMergeTaskThrottling, enableIndexingThrottling, disableIndexingThrottling, shouldThrottleIncomingMerges, getNewSegmentSize]
  - path: server/src/main/java/org/elasticsearch/index/MergeSchedulerConfig.java
    symbols: [AUTO_THROTTLE_SETTING, isAutoThrottle, getMaxThreadCount, getMaxMergeCount, setMaxThreadAndMergeCount]
  - path: server/src/main/java/org/elasticsearch/index/engine/Engine.java
    symbols: [IndexThrottle, acquireThrottle, activate, deactivate, pauseWhenThrottled, suspendThrottle, pauseLockReference, isThrottled]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [activateThrottling, deactivateThrottling, EngineThreadPoolMergeScheduler, enableIndexingThrottling, disableIndexingThrottling, throttleRequestCount, acquireThrottle]
  - path: server/src/main/java/org/elasticsearch/index/engine/ElasticsearchConcurrentMergeScheduler.java
    symbols: [maybeStall, refreshConfig, enableAutoIOThrottle, getIORateLimitMBPerSec, doMerge]
---

# Merge 的 IO 限流：自适应速率、限速输出与写入侧节流

## 先讲个场景

一个分片在持续写入，后台不断产生小段，合并线程随时准备把这些小段重写成大段。合并是顺序读写磁盘的重活：它要把旧段里的文档重新读出来、重新编码写进新段，短时间内吞吐可能占满磁盘带宽。如果不加约束，一次大合并就会和在线查询、写入抢同一块磁盘，查询延迟飙升、写入排队，用户看到的是"集群突然变慢"。Elasticsearch 的解法不是把合并停掉，而是给合并的输出套一层可调节的速率闸门：合并可以跑，但写多快由系统按当前合并负载动态决定；合并积压到一定程度时，反过来让写入侧慢下来，给合并让路。这里有两层完全不同的限流：一层管"合并自己写多快"（IO 速率），一层管"别人别写太快"（索引节流）。很多人把这两件事混为一谈，实际上它们落在不同的类、不同的锁上。理解这一页的关键是看清两条反馈回路如何各自闭环、又在哪一点交汇。

<figure class="wiki-viz" data-viz="es-mergeiothrottle-rate-curve" data-kind="curve-plot" data-title="合并速率与查询延迟的关系"></figure>

## 一句话职责

Merge 的 IO 限流职责是：由节点级合并执行服务按当前合并任务数自适应计算一个 IO 写入速率，经限速输出流施加到每个合并任务上，并在合并积压超过上限时反向节流写入线程，从而在后台整理与在线流量之间动态分配磁盘预算。

## 机制是什么

### 两层限流，各管一头

第一层是**合并输出限速**：`ThreadPoolMergeScheduler.wrapForMerge` 把合并用的 `Directory` 包一层 `FilterDirectory`，它创建的 `IndexOutput` 是 `RateLimitedIndexOutput`，写入字节按 `MergeTask.rateLimiter` 的速率放行。第二层是**写入侧节流**：当活跃合并任务数超过 `max_merge_count`，调度器回调 `enableIndexingThrottling`，最终调用 `InternalEngine.activateThrottling`，让文档写入路径上的 `throttle.acquireThrottle()` 阻塞或排队。前者限制"合并吃多少磁盘"，后者限制"写入给合并添多少负担"。两者通过 `checkMergeTaskThrottling` 这一个判定串联起来，但作用对象、作用位置完全不同：一个在数据出口的字节流上，一个在文档写入的入口锁上。

### 默认走线程池调度器，旧调度器作退路

`ThreadPoolMergeScheduler.USE_THREAD_POOL_MERGE_SCHEDULER_SETTING` 默认 `true`，且已标记 `Deprecated`——注释写明预期只保留新实现，旧 `ElasticsearchConcurrentMergeScheduler` 仅在排障时通过设为 `false` 启用。`InternalEngine.createMergeScheduler` 按是否注入 `threadPoolMergeExecutorService` 二选一。因此本页主线讲线程池调度器，旧调度器的 `maybeStall` 恒 `return true`（把停写责任让给 `IndexThrottle`）作为对照。

### 自适应速率的三个常量

`ThreadPoolMergeExecutorService` 里 `MIN_IO_RATE = 5MB`、`MAX_IO_RATE = 10240MB`、`START_IO_RATE = 20MB`。`targetIORateBytesPerSec` 初值取 `START_IO_RATE`。这三个数界定了一个"单个合并任务"的速率区间；节点上同时跑多个合并时，注释指出节点总速率大致是 `thread_pool_size * merge_queue#targetMBPerSec`——每个线程各自套用同一个目标速率，更新是尽力而为、不必完全同步的。`auto_throttle` 是总开关：`MergeSchedulerConfig.AUTO_THROTTLE_SETTING` 默认 `true`，是动态、索引级设置，`isAutoThrottle()` 直接读它。

### 两级反馈的交汇点

两条回路不是各自独立运转，而是在 `checkMergeTaskThrottling` 处交汇。速率回路在每次任务提交后按任务数调整目标值、推送给运行中的任务；节流回路在同一时刻检查活跃数是否压不住、速率是否已经顶到上限。顺序是先调速率、后动写入：只有自适应速率无能为力（没开限流或已达 10240MB 上限）且积压仍在增长时，写入侧才会被限。这种"先动成本低的旋钮"的次序，是整个设计的核心取舍。

## 数据结构长什么样

### 三个速率常量与原子目标值

`ThreadPoolMergeExecutorService` 用包内可见的 `ByteSizeValue` 常量定义速率边界：`MIN_IO_RATE = ByteSizeValue.ofMb(5L)` 是地板，`MAX_IO_RATE = ByteSizeValue.ofMb(10240L)` 是天花板，`START_IO_RATE = ByteSizeValue.ofMb(20L)` 是初值。它们不是用户设置，而是写死在代码里的工程常量。真正的当前值放在 `targetIORateBytesPerSec`（`AtomicIORate`）里，初值 `START_IO_RATE.getBytes()`。`AtomicIORate` 提供带更新函数与回调的原子更新：在 `submitMergeTask` 里用 CAS 循环算出新值，若新旧不同则触发 `UpdateConsumer`，把新速率推给所有运行任务。

### 提交数与速率的计数

`ioThrottledMergeTasksCount` 是 `AtomicInteger`，统计所有支持 IO 限流、已提交但尚未运行或中止的任务（含正在跑的与被各自调度器积压的）。`concurrentMergesFloorLimitForThrottling` 在构造里固定为 2，`concurrentMergesCeilLimitForThrottling = maxConcurrentMerges * 2`，其中 `maxConcurrentMerges` 来自 `threadPool.info(ThreadPool.Names.MERGE).getMax()`。这两个门槛决定速率往哪个方向调：提交数低于 floor 降速，高于 ceil 升速。

### MergeTask 的结构

`ThreadPoolMergeScheduler.MergeTask` 实现 `Runnable`，关键字段有：`rateLimiter`（`MergeRateLimiter(merge.getMergeProgress())`，每任务一份）、`supportsIOThrottling`（布尔）、`mergeStartTimeNS`（`AtomicLong`，0 表示未启动）、`mergeSource`、`onGoingMerge`、`mergeMemoryEstimateBytes` 与 `owner`（用于 tragical event 后按引用中止）。`setIORateLimit` 在 `supportsIOThrottling=false` 时直接抛 `IllegalArgumentException`，避免把限速施加到不该限的合并上。`hasStartedRunning()` 用 `mergeStartTimeNS > 0` 判断，并断言未启动时 `totalBytesWritten == 0`。

### 调度器的两个计数与一个标志

`ThreadPoolMergeScheduler` 持有 `submittedMergeTaskCount`、`doneMergeTaskCount` 两个 `AtomicLong` 与 `shouldThrottleIncomingMerges`（`AtomicBoolean`）。活跃数由两者之差得出。运行中的任务放在 `runningMergeTasks`（`Map<OneMerge, MergeTask>`），积压的任务放在 `backloggedMergeTasks`（`PriorityQueue`，按 `estimatedRemainingMergeSize` 升序）。`schedule()` 依据 `runningMergeTasks.size() < getMaxThreadCount()` 决定 `RUN` 还是 `BACKLOG`。

### IndexThrottle 的三态锁

`Engine.IndexThrottle` 用三种锁对象表达三种状态：`NOOP_LOCK`（恒可获取，未限流）、`lockReference`（`ReleasableLock(new ReentrantLock())`，把写入限到每分片单线程）、`pauseLockReference` 配合 `pauseCondition`（完全暂停写入）。布尔 `pauseWhenThrottled` 来自节点级 `IndexingMemoryController.PAUSE_INDEXING_ON_THROTTLE`，决定激活时切到哪一种。`suspendThrottling` 是 `AtomicBoolean`，配合 `pauseCondition.signalAll()` 提供临时放行。`startOfThrottleNS` 与 `throttleTimeMillisMetric` 负责计时。

### MergeRateLimiter 的可观测量

`MergeTask.run()` 的 trace 日志一次打印五个量：`getTotalBytesWritten()`（已写字节）、`getTotalStoppedNS()`（被 rate limiter 主动停住的时长）、`getTotalPausedNS()`（因合并暂停而停的时长）、`getMBPerSec()`（当前速率）以及任务名。这些量都挂在 `MergeRateLimiter` 上，而它由 `merge.getMergeProgress()` 构造——限速器能看到合并自身的进度。`rateToString` 把 0 显示为 `stopped`、无穷显示为 `unlimited`、其余按 `%.1f MB/sec` 格式化。`estimatedRemainingMergeSize()` 用 `estimatedMergeBytes - rateLimiter.getTotalBytesWritten()` 估算剩余量，中止任务直接返回 0——积压队列正是按这个值排序，限流写得越慢，剩余量越大、优先级越低。

### AppliedCounts 记录与磁盘预算

`MergeSchedulerConfig` 用 `record AppliedCounts(int requestedMaxThreadCount, int maxThreadCount, int maxMergeCount)` 保存"请求值"与"实际应用值"的差别。`setMaxThreadAndMergeCount` 把 `maxThreadCount` 夹到不超过 `maxMergeCount`（注释说明这是为了让集群状态应用不会因节点本地默认值超过已发布设置而失败），`isMaxThreadCountClamped()` 据此决定 `warnIfMaxThreadCountClamped` 是否打警告。`ThreadPoolMergeExecutorService` 还持有一个 `MergeTaskPriorityBlockingQueue queuedMergeTasks`：它按估算剩余大小排序，并带一个由磁盘空闲空间周期监控器（`startDiskSpaceMonitoring`）驱动的预算。`isMergingBlockedDueToInsufficientDiskSpace()` 在队列头任务超出预算时为真——磁盘不够时连排队都会被挡住，这与 IO 速率限流是两道独立的保护。

### 三态锁的可观测字段

`IndexThrottle` 的字段把内部状态完整暴露给诊断：`lock` 是当前生效的 `ReleasableLock`（三态之一），`suspendThrottling` 表示暂停是否被临时挂起，`pauseWhenThrottled` 是节点级策略。`isThrottled()` 与 `isIndexingPaused()` 分别回答"是否被限"与"是否完全停"，`throttleLockIsHeldByCurrentThread()` 仅供断言与测试使用。`InternalEngine.getIndexThrottleTimeInMillis()` 与 `isThrottled()` 把这两个信号向上透到节点统计，使"这个分片此刻正在节流"成为可查询的事实，而不是藏在某把锁里的实现细节。

## 怎么实现的

### 第一步：选择调度器并读开关

`InternalEngine.createMergeScheduler` 是分叉点：`threadPoolMergeExecutorService != null` 造 `EngineThreadPoolMergeScheduler`，否则退回 `EngineConcurrentMergeScheduler`。前者继承 `ThreadPoolMergeScheduler`，把 `InternalEngine::estimateMergeBytes` 作为 `MergeMemoryEstimateProvider` 传进去。`isAutoThrottle()` 读的是索引级 `MergeSchedulerConfig.isAutoThrottle()`；`refreshConfig()` 在配置变更时先 `checkMergeTaskThrottling()`、再 `enqueueBackloggedTasks()`，让新配置即时生效——线程数变多时积压任务可能马上能跑，合并数上限变小时节流判定要重算。

### 第二步：一次合并的提交路径

`ThreadPoolMergeScheduler.merge(mergeSource, trigger)` 在 `closed || tragedy != null` 时直接返回，避免关闭后还从 merge source 拉任务。它通过 `mergeSource.getNextMerge()` 取出一个 `OneMerge`，包成 `PendingMerge(source, merge, trigger)`，再交给 `submitNewMergeTask`。这里有个微妙状态：从这一刻起 Lucene 认为这个 `OneMerge` 已在"运行"，但它还没进线程池队列。`submitNewMergeTask` 调 `newMergeTask` 估算内存、递增排队字节、回调 `mergeQueued`，然后 `threadPoolMergeExecutorService.submitMergeTask(mergeTask)`；无论是否成功入队，`finally` 都会调 `checkMergeTaskThrottling()`——这是节流判定的第一个触发点。

### 第三步：判定任务是否支持限速

`newMergeTask` 里的判定是：`boolean isAutoThrottle = mergeTrigger != MergeTrigger.CLOSING && merge.getStoreMergeInfo().mergeMaxNumSegments() == -1`。也就是说关分片触发的合并、以及指定了目标段数的强制合并都不限速。构造 `MergeTask` 时传入的 `supportsIOThrottling` 是 `isAutoThrottle && isAutoThrottle()`——第一个是任务级判定，第二个是调度器级 `isAutoThrottle()`，两者同时成立才真正限速。同一个方法里还创建 `new MergeRateLimiter(merge.getMergeProgress())`，并用递增的 `submittedMergeTaskCount` 给任务命名。注释明确：IO 限流开关不能对已存在的任务切换，只有新任务才会读到更新后的设置。

### 第四步：自适应速率怎么算

`ThreadPoolMergeExecutorService.submitMergeTask` 先 `enqueueMergeTaskExecution()`，失败就 `mergeTask.abort()` 返回 false。若任务支持限流，`ioThrottledMergeTasksCount.incrementAndGet()` 后用 `targetIORateBytesPerSec.update(...)` 调 `newTargetIORateBytesPerSec`：提交数低于 floor 且当前速率高于地板时，减 10%（`current - current/10`，`Math.max` 夹到 5MB）；提交数高于 ceil 且低于天花板时，加 20%（`current + current/5`，`Math.min` 夹到 10240MB）；否则保持不变。两条分支都打 debug 日志。降 10%、升 20% 的不对称是刻意的：降速慢避免一次抖动就把合并砍到地板、段数量永远收敛不了；升速快确保积压出现时能追上来。

### 第五步：新速率推送到运行任务

`targetIORateBytesPerSec.update` 的第二个参数是 `UpdateConsumer`：新旧值不同时，遍历 `runningMergeTasks`，对每个 `supportsIOThrottling()` 的任务调 `setIORateLimit(newTargetIORateBytesPerSec)`。注释特意说明这里不需要同步——即使不同任务短暂使用不同的目标速率也不影响正确性，只是性能上不是绝对整齐划一；同步所有任务的速率反而会拖慢提交路径。这是一个"best effort 更新"的取舍：把并发开销省下来，换来的是速率在任务之间可以有微小差异。`setIORateLimit` 内部把字节值转成 MB 分数后调用 `rateLimiter.setMBPerSec`。

### 第六步：限速输出流包住合并写

`wrapForMerge(merge, in)` 是 IO 限流真正落地的地方。它先检查 `merge.isAborted()`——中止的合并理论上任何时刻都可能发生，直接返回原 `Directory`。然后从 `runningMergeTasks.get(merge)` 取任务，取不到就抛 `IllegalStateException`。返回的 `FilterDirectory` 覆写 `createOutput` 与 `createTempOutput`，两者都返回 `new RateLimitedIndexOutput(mergeTask.rateLimiter, in.createOutput(...))`——连临时输出也过闸，保证合并过程中所有落盘字节都受速率约束。`createOutput` 还断言 `context.context() == IOContext.Context.MERGE`，若不是则说明 IOContext 传递有 bug。注释再次强调 rate limiter 是每线程一份，节点总速率约为 `thread_pool_size * targetMBPerSec`。

### 第七步：节流判定的三个条件

`checkMergeTaskThrottling` 先算 `activeMerges = submittedMergesCount - doneMergesCount`，把排队与运行任务都算进活跃数。`if` 分支要求同时满足三点才开启节流：活跃数大于 `configuredMaxMergeCount`；`isAutoThrottle() == false || threadPoolMergeExecutorService.usingMaxTargetIORateBytesPerSec()` 为真——即没开限流，或开了但速率已顶到 10240MB，说明自适应速率已经救不了积压；`shouldThrottleIncomingMerges.get() == false` 当前未在节流态。三个条件在 `synchronized (shouldThrottleIncomingMerges)` 块里用 `getAndSet(true)` 做去抖，只有第一个进来的线程会调 `enableIndexingThrottling`。`else if` 分支在活跃数回落到上限以内且处于节流态时对称关闭。用 `activeMerges <= configuredMaxMergeCount` 作为关闭条件带迟滞，不会在阈值附近反复开关。

### 第八步：计数式节流开关

`InternalEngine.EngineThreadPoolMergeScheduler.enableIndexingThrottling` 打一条 info 日志（含运行数、排队数、配置上限），然后调 `InternalEngine.activateThrottling()`。该方法用 `synchronized (throttleRequestCount)` 把计数加减做成原子：计数自增后若为 1 才 `throttle.activate()`；`deactivateThrottling` 自减后若为 0 才 `throttle.deactivate()`。计数设计让多个节流来源可以叠加而不互相踩——只有最后一个释放才真正解除。`disableIndexingThrottling` 是镜像路径。这套计数与 `shouldThrottleIncomingMerges` 的布尔去抖是两层：前者防多个来源的重复开关，后者防并发判定的重复回调。

### 第九步：IndexThrottle 的锁切换

`Engine.IndexThrottle.activate()` 断言当前是 `NOOP_LOCK`，记录 `startOfThrottleNS`，然后按 `pauseWhenThrottled` 选择：为 `true` 时把 `lock` 切到 `pauseLockReference`（完全暂停），为 `false` 时切到 `lockReference`（单线程串行）。`deactivate()` 断言当前不是 `NOOP_LOCK`，把 `lock` 切回 `NOOP_LOCK`；若处于暂停模式，还要在持有 `pauseLockReference` 的前提下 `pauseCondition.signalAll()` 唤醒所有等待线程。两处都用 `System.nanoTime()` 计算节流时长并累加到 `throttleTimeMillisMetric`，并对时钟回退产生的负值做防御——注释称这是"paranoia"，单调时钟理论上不会倒退，但绝不把负数计入指标。

### 第十步：写入路径在哪里被挡

文档写入 `InternalEngine.index(Index)` 里 `final boolean doThrottle = index.origin().isRecovery() == false`：恢复来的写入豁免。`try` 资源块里按序取 `versionMap.acquireLock(index.uid())` 与 `doThrottle ? throttle.acquireThrottle() : () -> {}`——节流锁在版本锁之后获取。`acquireThrottle()` 在非暂停模式下直接 `lockCopy.acquire()`（串行化到单线程）；在暂停模式下若 `lock == pauseLockReference` 且未挂起，则进入 `while` 循环 `pauseCondition.await()`，被中断时恢复中断标志并抛运行时异常。这意味着完全暂停模式下，普通写入线程会一直睡在条件变量上，直到 `deactivate()` 或 `suspendThrottle()` 唤醒。

### 第十一步：逃生口与计时

完全暂停写入有风险：分片重定位等场景需要一次拿到全部写入许可。因此 `suspendThrottle()` 在持有 `pauseLockReference` 时把 `suspendThrottling` 置为 `true` 并 `signalAll()`，让等待循环退出；`resumeThrottle()` 反向置回 `false`。`InternalEngine.suspendThrottling()` / `resumeThrottling()` 只是转发。`isThrottled()` 判断 `lock != NOOP_LOCK`，`isIndexingPaused()` 判断 `lock == pauseLockReference`——三者把未限流、限到单线程、完全暂停三态区分开。`getThrottleTimeInMillis()` 把历史累计值与当前进行中区间的时长相加，运维在节流期间查指标就能看到时长在增长。

### 第十二步：完成时的对称恢复

`MergeTask.run()` 在 `mergeStartTimeNS.compareAndSet(0L, now)` 成功后调 `mergeTracking.mergeStarted`、`mergeMetrics.moveQueuedMergeBytesToRunning`，再 `doMerge`。`doMerge` 吞掉 `MergeAbortedException`（与 Lucene 的 `ConcurrentMergeScheduler` 一致），其他异常走 `mergeMetrics.onFailure` 与 `handleMergeException`。`finally` 链依次：`markMergeMetrics` + `mergeTracking.mergeFinished`（成功路径）、`afterMerge`、`mergeTaskFinishedRunning`（从 `runningMergeTasks` 移除并 `enqueueBackloggedTasks`）、`mergeTaskDone`（`doneMergeTaskCount++`、`decrementRunningMergeBytes`、`checkMergeTaskThrottling`）、最后触发 `MergeTrigger.MERGE_FINISHED` 的后续合并。正是 `mergeTaskDone` 里的 `checkMergeTaskThrottling` 让活跃数回落时关节流。

### 第十三步：旧调度器的对照实现

`ElasticsearchConcurrentMergeScheduler` 继承 Lucene 的 `ConcurrentMergeScheduler`，`refreshConfig()` 用 `setMaxMergesAndThreads(config.getMaxMergeCount(), config.getMaxThreadCount())` 同步并发上限，并按 `config.isAutoThrottle()` 调 `enableAutoIOThrottle()` / `disableAutoIOThrottle()`，速率来源是 `getIORateLimitMBPerSec()`。`maybeStall` 恒 `return true`，注释指向 `InternalEngine.IndexThrottle`——这套实现把停写完全上移。对应的 `InternalEngine.EngineConcurrentMergeScheduler` 用 `numMergesInFlight` 计数，在 `beforeMerge` / `afterMerge` 里跨过 `maxNumMerges` 边界时调 `activateThrottling` / `deactivateThrottling`，配一个 `isThrottling` 的 `AtomicBoolean` 去抖。它不看磁盘速率、没有"速率封顶"这一判断——这正是被新实现取代的原因之一。

### 第十四步：线程池执行与磁盘预算排队

`ThreadPoolMergeExecutorService.submitMergeTask` 先调 `enqueueMergeTaskExecution()`：它向 `MERGE` 线程池提交一个 runnable，该 runnable 在一个循环里反复从 `PriorityBlockingQueueWithBudget<MergeTask>` 取"当前能跑的最小任务"。若线程池连这个 runnable 都容纳不下，`enqueueMergeTaskExecution()` 返回 false，任务被直接 abort——这是资源不足时的快速失败，而不是无限排队。队列本身带磁盘预算：`startDiskSpaceMonitoring` 周期监控数据路径的空闲空间，回调 `queuedMergeTasks.updateBudget(availableDiskSpaceByteSize.getBytes())`，`isMergingBlockedDueToInsufficientDiskSpace()` 在 `queueHeadIsOverTheAvailableBudget()` 时为真。这意味着即使 IO 速率允许，空闲磁盘不够时任务仍会被挡在队列头——IO 限流与磁盘容量保护是两道独立的闸门。

### 第十五步：Schedule 三态的判定

`schedule(MergeTask)` 是 `synchronized` 方法，返回 `Schedule.ABORT` / `RUN` / `BACKLOG` 三态之一。若调度器已关闭或设置了 `tragedy`，返回 ABORT；若 `shouldSkipMerge()` 为真，也返回 ABORT；若 `runningMergeTasks.size() < getMaxThreadCount()`，把任务登记进 `runningMergeTasks` 并返回 RUN；否则压入 `backloggedMergeTasks` 返回 BACKLOG。每次 `mergeTaskFinishedRunning` 都会调 `enqueueBackloggedTasks()`，把积压任务按空闲线程数放回执行队列。关闭时有个特意设计：`enqueueBackloggedTasks()` 的循环条件是 `closed || maxBackloggedTasksToEnqueue-- > 0`——即便正在关闭，也把所有积压任务放回队列，因为执行队列假定积压任务总会被重新入队，这样等待中的 `OneMerge` 才会被正常 abort 而不是挂在队列里。

### 第十六步： tragic event 时的中止链

`onTragicEvent(Throwable)` 用 `synchronized` 把 `tragedy` 记录设成一次性：`TragicEvent` 带一个 `CountDownLatch`，第一个发现悲剧的线程负责 `abortQueuedMergesAfterTragedy` 并 `countDown`，其他并发线程在 latch 上等待。`abortQueuedMergesAfterTragedy` 必须先中止两类任务——`backloggedMergeTasks` 里积压的，以及线程池执行队列里属于本调度器（`mergeTask.owner == this`）的——再动 `IndexWriter`。注释详细解释了原因：Lucene 把从 `getNextMerge` 取出的任务视为"运行中"，`IndexWriter#abortMerges` 会等它们完成；若这些任务永远不被线程执行（线程池只有 1 个核、或所有线程都在等自己的中止完成），就会死锁。因此用当前线程同步中止所有未执行的任务，确保 `IndexWriter#tragedy` 被设置前不会出现无人执行的运行中合并。

### 第十七步：run 与 abort 必须恰好一次

`MergeTask` 的契约是 `run()` 与 `abort()` 对每个任务恰好调用一次。`run()` 用 `mergeStartTimeNS.compareAndSet(0L, System.nanoTime())` 断言"还没启动"，成功后才 `mergeTracking.mergeStarted` 与 `mergeMetrics.moveQueuedMergeBytesToRunning`；`abort()` 则断言 `hasStartedRunning() == false` 且任务不在 `runningMergeTasks` 里，然后 `onGoingMerge.getMerge().setAborted()`，让 `IndexWriter` 在运行合并时检查中止标记自行退出。`abort()` 仍要调 `doMerge(mergeSource, ...)`——注释说明这是为了确保 `OneMerge#close` 被调用，因为 Lucene 认为任务一旦被拉取就是"运行中"的，不能只靠 `onMergeFinished` 收尾。两条路径最终都汇入 `mergeTaskDone`，让计数与节流判定对称收口。

### 第十八步：verification 日志里的三类时长

`MergeTask.run()` 的一段 trace 日志打印 `stopped=` 与 `paused=` 两个秒数，分别来自 `rateLimiter.getTotalStoppedNS()` 与 `getTotalPausedNS()`。两者含义不同：stopped 是 rate limiter 主动按速率节流而停的时间，paused 是因合并自身暂停（比如被 abort 流程或调度器暂停）而停的时间。配合 `getTotalBytesWritten()`、`getNewSegmentSize()` 与 `rateToString(getMBPerSec())`，一次合并的最终日志同时给出"写了多少、限时停了多久、暂停停了多久、最终速率多少"。`getNewSegmentSize` 只读 `SizeTrackingOneMerge.mergedSegmentSizeInBytes()`，注释强调不能在此时重新读段大小——新段已被 `IndexWriter` 可见、可能正被并发合并甚至文件已删除，因此必须用提交时捕获的值，缺失时回退到 `estimatedMergeBytes`。这些日志与指标让"限流有没有生效、生效多久"成为可诊断的事实。

### 第十九步：关闭时的闩锁

`ThreadPoolMergeScheduler.close()` 先在 `synchronized` 里把 `closed = true` 并 `enqueueBackloggedTasks()`，再 `maybeSignalAllMergesDoneAfterClose()`——若没有运行中的任务就 `closedWithNoRunningMerges.countDown()`。随后 `closedWithNoRunningMerges.await()` 阻塞，直到所有运行任务通过 `mergeTaskFinishedRunning` → `maybeSignalAllMergesDoneAfterClose` 把闩锁减到零。只有在 `finally` 里才 `super.close()`——注释明确："关闭一个可能被正在进行的合并使用的执行器，必须等所有运行合并结束之后"。这保证限流与调度状态在合并全部收尾前不会被拆掉。

### 第二十步：配置热更新的生效时机

`refreshConfig()` 是配置变更的汇合点：先 `checkMergeTaskThrottling()` 重算节流判定，再 `enqueueBackloggedTasks()` 让新增的线程额度立刻消化积压。`MergeSchedulerConfig` 的两个计数是动态、索引级设置，改 `max_thread_count` 后无需重启分片——调度器下次 `schedule()` 就用新的 `getMaxThreadCount()` 判定 RUN 还是 BACKLOG。`auto_throttle` 的变化则体现在新任务上：`newMergeTask` 重新读 `isAutoThrottle()` 决定 `supportsIOThrottling`，已存在的任务保持原状（注释明说"不能对已有任务切换"）。这种"新配置只对未来任务生效"的边界，避免了运行中任务的速率被中途改写导致的语义混乱。

<figure class="wiki-viz" data-viz="es-mergeiothrottle-wait-flow" data-kind="flow-chart" data-title="达到限流阈值时的等待"></figure>

## 一次操作里数据怎么变

跟踪一次合并从提交到限速写盘、再到写入侧被节流与恢复的过程。

| 步 | 对象 | 状态变化 |
|---|---|---|
| 0 | `MergeSchedulerConfig` | `auto_throttle=true`，`max_merge_count` 已定 |
| 1 | `ThreadPoolMergeScheduler.merge` | 从 `mergeSource.getNextMerge()` 取出 `PendingMerge` |
| 2 | `newMergeTask` | 非强制合并 → `supportsIOThrottling=true` |
| 3 | `submitMergeTask` | 计数加一，`newTargetIORateBytesPerSec` 可能调整速率 |
| 4 | `ThreadPoolMergeScheduler.schedule` | `RUN` / `BACKLOG` / `ABORT` 三选一 |
| 5 | `wrapForMerge` | 输出被 `RateLimitedIndexOutput` 包住，字节按速率放行 |
| 6 | `checkMergeTaskThrottling` | 活跃数超上限且速率已封顶 → 开节流 |
| 7 | `activateThrottling` | `throttleRequestCount` 0→1，`IndexThrottle.activate()` |
| 8 | `index()` | 普通写入在 `acquireThrottle()` 阻塞，恢复写入跳过 |
| 9 | `mergeTaskDone` | 完成计数递增，活跃数回落 → 关节流 |
| 10 | `deactivate()` | 计数 1→0，锁切回 `NOOP_LOCK`，写入恢复 |

### 速率不是一次设死的

`RateLimiter.setMBPerSec` 可以在任务运行中被调用：`submitMergeTask` 的回调对 `runningMergeTasks` 里所有支持限流的任务推送新速率。注释特意说明这种情况无需同步——即使不同任务短暂使用不同的目标速率也不影响正确性，只是性能上不是绝对整齐划一。

### 积压任务不立刻限速

`backloggedMergeTasks` 是 `PriorityQueue`，按 `estimatedRemainingMergeSize` 排序。它们在 `schedule()` 里因运行线程数达到 `getMaxThreadCount()` 而积压，等 `enqueueBackloggedTasks()` 再放回执行队列。积压任务尚未运行，因此也不会占用 `runningMergeTasks` 里的速率设置；但它们计入活跃数，会推动写入侧节流。

### 强制合并绕过限流

`newMergeTask` 里 `merge.getStoreMergeInfo().mergeMaxNumSegments() == -1` 才允许限速；`forceMerge` 指定了目标段数（非 -1），因此走 `supportsIOThrottling=false`。关分片触发的合并（`MergeTrigger.CLOSING`）同样不限速。这是刻意的：运维主动发起的合并与关停流程需要尽快完成，不该被自适应速率拖慢——正好与下一页 Force Merge 的语义呼应。

### 活跃数包含排队任务

节流判定用 `submitted - done`，把排队中的任务也算进来。这是保守选择：队列越长越早触发写入节流，避免"任务排着队但写入还在疯涨"导致积压永远消化不掉。关闭条件用 `activeMerges <= maxMergeCount`，带迟滞，不会在阈值附近反复开关。

### 上限封顶才限写入

`checkMergeTaskThrottling` 的第二个条件 `isAutoThrottle() == false || usingMaxTargetIORateBytesPerSec()` 含义微妙：没开自动限流时，合并本来就不限速、积压无解，只能限写入；开了自动限流但已达 10240MB 上限时，限速也救不回来，才限写入。换句话说，自适应速率先尽力，只有它无能为力时才动写入。

### 恢复写入豁免

`index()` 的 `doThrottle = index.origin().isRecovery() == false` 让副本恢复的写入不参与节流。如果恢复也被节流，副本追赶会更慢，反而拖住全局检查点、让软删除历史不能回收。这与上一页保留策略的考虑一脉相承。

### 暂停与限到单线程的区别

`pauseWhenThrottled=true` 时写入完全停在 `pauseCondition.await()`；`false` 时只是让所有写入线程串行通过 `lockReference`。前者更狠但可用 `suspendThrottle()` 临时放行，后者更温和但对磁盘压力减半——选择由节点级 `PAUSE_INDEXING_ON_THROTTLE` 决定，不是索引级设置。

### 计时统计含当前区间

`getThrottleTimeInMillis()` 不只返回历史累计，还把仍在进行的节流区间按当前时间补上。运维在节流期间查询指标就能看到时长在增长，不必等节流结束——这是可观测性上的一个刻意设计。

### 旧路径的计数边界

旧调度器的 `beforeMerge` / `afterMerge` 用 `numMergesInFlight.incrementAndGet() > maxNumMerges` 与 `decrementAndGet() <= maxNumMerges` 作为跨边界判定，配一个 `isThrottling` 的 `AtomicBoolean` 去抖。它不看磁盘速率、没有速率上限判断——这正是它被新实现取代的原因之一。

<figure class="wiki-viz" data-viz="es-mergeiothrottle-gantt" data-kind="timeline-gantt" data-title="限流前后的合并时长对比"></figure>

## 关键取舍

### 限速合并 vs 停掉合并

合并是段数量收敛的必经之路，停掉会让段无限增长、查询越来越慢。ES 选择让合并继续跑但限制其速率：后台整理与在线流量共享磁盘时，牺牲的是合并完成时间，换的是查询延迟稳定。

### 降 10% vs 升 20%

速率调整不对称：任务少时每次降 10%、任务多时每次升 20%。下降慢避免一次抖动就把速率砍到底导致合并停滞；上升快确保积压时能迅速追上。区间 5MB–10240MB 跨三个数量级，给自适应留足空间。

### 限到单线程 vs 完全暂停

`pauseWhenThrottled` 两种模式对应两种取舍：单线程仍允许写入继续（吞吐降但不中断），完全暂停则彻底让出磁盘但依赖 `suspendThrottle` 逃生口。节点级配置而非索引级，因为这是整机资源策略。

### 自适应优先 vs 直接限写入

先调速率、顶到上限才节流写入，顺序不能反。直接限写入会白白牺牲写入吞吐，而很多情况下只要把合并速率调低一点就能维持平衡。把写入节流作为最后手段，是"先动成本低的旋钮"原则的体现。

## 边界与常见误解

**误解一：以为 IO 限流是全局一把闸。** 不是。`wrapForMerge` 的注释明说 rate limiter 是每线程（每合并）一份，节点总速率近似为 `thread_pool_size * targetMBPerSec`。

**误解二：以为 `auto_throttle=false` 就没有节流。** 不对。它只关掉合并输出限速；写入侧节流仍会发生，而且因为没有速率上限兜底，反而更容易触发。

**误解三：以为强制合并也被限速。** 不。`forceMerge` 的 `mergeMaxNumSegments() != -1`，`MergeTrigger.CLOSING` 也被排除，`supportsIOThrottling=false`。

**误解四：以为排队中的合并不算负载。** 算。`checkMergeTaskThrottling` 用 `submitted - done`，排队任务计入活跃数，会推动节流。

**误解五：以为限流一开所有写入都卡死。** 取决于 `pauseWhenThrottled`。默认单线程模式只是串行化；完全暂停模式还有 `suspendThrottle()` 让重定位等任务临时拿到许可。

**误解六：以为恢复流量也会被节流。** 不会。`index()` 里 `doThrottle = origin.isRecovery() == false`，恢复写入显式豁免。

**误解七：以为旧 `ElasticsearchConcurrentMergeScheduler` 还在做 IO 限流。** 它已 `@Deprecated`，只作为排障退路；且 `maybeStall` 恒 `true`，自己不停写。

**误解八：以为速率上限是固定值不可调。** 5/10240/20MB 都是 `ThreadPoolMergeExecutorService` 的包内常量，不是用户设置；用户能调的只有 `index.merge.scheduler.auto_throttle` 与线程/合并数。

**误解九：以为 `max_thread_count` 与 `max_merge_count` 可以任意设。** 不行。`setMaxThreadAndMergeCount` 会把 `maxThreadCount` 夹到不超过 `maxMergeCount`，并在被夹时由 `warnIfMaxThreadCountClamped` 打警告——这是为了让节点本地默认值不会破坏集群状态的应用。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/engine/ThreadPoolMergeExecutorService.java` | `newTargetIORateBytesPerSec` / `submitMergeTask` / `targetIORateBytesPerSec` | 自适应速率计算与推送 |
| `server/src/main/java/org/elasticsearch/index/engine/ThreadPoolMergeScheduler.java` | `wrapForMerge` / `RateLimitedIndexOutput` / `checkMergeTaskThrottling` | 限速输出与节流判定 |
| `server/src/main/java/org/elasticsearch/index/MergeSchedulerConfig.java` | `AUTO_THROTTLE_SETTING` / `getMaxMergeCount` | 自动限流开关与并发上限 |
| `server/src/main/java/org/elasticsearch/index/engine/Engine.java` | `IndexThrottle` / `acquireThrottle` / `suspendThrottle` | 写入侧阻塞与安全逃生口 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `activateThrottling` / `EngineThreadPoolMergeScheduler` | 计数式节流开关与调度器接线 |
| `server/src/main/java/org/elasticsearch/index/engine/ElasticsearchConcurrentMergeScheduler.java` | `maybeStall` / `enableAutoIOThrottle` | 旧调度器的对照实现 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`ThreadPoolMergeExecutorService`、`ThreadPoolMergeScheduler`、`Engine.IndexThrottle` 的源码出处。
- [Lucene MergeRateLimiter 文档](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/MergeRateLimiter.html)：限速器原始契约（本仓未包含实现源码）。
- [Elasticsearch 索引模块设置](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-merge.html)：`merge.scheduler.auto_throttle` 等设置的官方说明。

## 与主核 / AI 的关系

这一页给出的核心经验是：**资源争抢不要靠单点开关，要靠"先调自己的速率、再让对方慢下来"的两级反馈。** 五点具体经验：

1. **限速施加在数据出口。** `RateLimitedIndexOutput` 只包合并输出，不侵入合并逻辑本身——限流与业务解耦。
2. **自适应用不对称步进。** 降 10% / 升 20% 让系统在两个方向上的响应默契匹配各自的风险。
3. **最后手段才影响上游。** 速率顶到上限才 `activateThrottling`，避免直接牺牲写入吞吐。
4. **逃生口要先设计。** `suspendThrottle()` 让重定位等任务能临时绕过暂停，说明任何"停"都必须配一条"放"。
5. **状态要能区分粒度。** 未限流 / 限到单线程 / 完全暂停三态用不同锁对象表达，比一个布尔更可观测。
