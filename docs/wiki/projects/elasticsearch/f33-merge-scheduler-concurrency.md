---
project: elasticsearch
feature: merge-scheduler-concurrency
title: MergeScheduler 并发：两级调度、排队与写入节流的三重闸门
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/engine/ThreadPoolMergeScheduler.java
    symbols: [ThreadPoolMergeScheduler, USE_THREAD_POOL_MERGE_SCHEDULER_SETTING, merge, submitNewMergeTask, newMergeTask, checkMergeTaskThrottling, schedule, Schedule, backloggedMergeTasks, runningMergeTasks, shouldThrottleIncomingMerges, refreshConfig, mergeTaskFinishedRunning, enqueueBackloggedTasks, onTragicEvent, doMerge, wrapForMerge, MergeTask, estimatedRemainingMergeSize, PendingMerge, getMaxThreadCount, getMaxMergeCount]
  - path: server/src/main/java/org/elasticsearch/index/MergeSchedulerConfig.java
    symbols: [MAX_THREAD_COUNT_SETTING, MAX_MERGE_COUNT_SETTING, AUTO_THROTTLE_SETTING, AppliedCounts, setMaxThreadAndMergeCount, warnIfMaxThreadCountClamped, isAutoThrottle]
  - path: server/src/main/java/org/elasticsearch/index/engine/ThreadPoolMergeExecutorService.java
    symbols: [maxConcurrentMerges, submitMergeTask, enqueueMergeTaskExecution, MergeTaskPriorityBlockingQueue, newTargetIORateBytesPerSec, concurrentMergesFloorLimitForThrottling, concurrentMergesCeilLimitForThrottling, usingMaxTargetIORateBytesPerSec, INDICES_MERGE_THREAD_POOL_MAX_SIZE_FACTOR_SETTING, INDICES_MERGE_DISK_HIGH_WATERMARK_SETTING, availableDiskSpacePeriodicMonitor]
  - path: server/src/main/java/org/elasticsearch/index/engine/ElasticsearchMergeScheduler.java
    symbols: [ElasticsearchMergeScheduler, refreshConfig, getMergeScheduler]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [EngineThreadPoolMergeScheduler, EngineConcurrentMergeScheduler, activateThrottling, deactivateThrottling, maybeFlushAfterMerge, estimateMergeBytes]
  - path: server/src/main/java/org/elasticsearch/index/engine/MergeTracking.java
    symbols: [MergeTracking, mergeStarted, mergeFinished, onGoingMerges, stats]
---

# MergeScheduler 并发：两级调度、排队与写入节流的三重闸门

## 先讲个场景

一台数据节点上往往同时承载着几十个分片。每个分片都在不停写入，各自攒出一批小段，各自都有合并需求。如果让每个分片自己开线程、想并多少就并多少，几十个分片的合并线程加起来会瞬间占满节点的 CPU，合并写入会吃光磁盘带宽，前台的搜索请求排不到 IO，查询延迟立刻飙升。真实的合并调度因此不是"一个分片一个调度器各自为政"，而是收敛成两级结构：每个分片持有一个轻量的 `ThreadPoolMergeScheduler`，它只负责把合并请求包装成任务、判断本分片是否已经跑满；所有任务最终汇入节点级唯一的 `ThreadPoolMergeExecutorService`，由它用 merge 线程池的固定容量给全节点的并发合并封顶。三层独立的刹车——每分片线程数、每分片活跃合并数、节点并发合并数——分别拦在不同位置。理解这一页的关键是认清"调度"与"执行"的分离：分片的调度器决定该不该跑，节点的服务决定能不能跑、什么时候跑。

<figure class="wiki-viz" data-viz="es-msched-concurrent-gantt" data-kind="timeline-gantt" data-title="多个合并任务并发的时间轴"></figure>

## 一句话职责

MergeScheduler 并发机制的职责是：用两级调度把全节点同时运行的合并数限制在线程池容量之内，超出的任务进入优先队列排队，并在合并积压时反向压低写入速率，使合并既不耗尽线程与磁盘，又能跟上写入节奏。

## 机制是什么

### 两级调度：提案者与执行者

`ThreadPoolMergeScheduler` 的注释把它定义为"把合并执行委托给共享的、节点级 `ThreadPoolMergeExecutorService` 线程池的 Lucene MergeScheduler"，并且明说它是 Elasticsearch 的默认调度器。每个分片持有一个实例，但它本身几乎不执行合并——它的 `merge(MergeSource, MergeTrigger)` 只做一件事：从 `MergeSource` 拉出下一个 `OneMerge`，包成 `PendingMerge`，交给 `submitNewMergeTask`。真正跑合并的 `doMerge` 虽然定义在调度器里，却是由节点服务的线程池回调进来的。这种"分片提案、节点执行"的分离，让并发上限只需在一个地方控制。

### 新旧两套实现的切换开关

`USE_THREAD_POOL_MERGE_SCHEDULER_SETTING`（键 `indices.merge.scheduler.use_thread_pool`）是 bool 设置，默认 true，带 `NodeScope` 与 `Deprecated` 两个属性。注释写明它是有意 undocumented 的：期望从今往后只用新的 `ThreadPoolMergeScheduler`，只有遇到新问题才把它设为 false 退回旧的 `ElasticsearchConcurrentMergeScheduler`，而这个逃生舱本身就是为了最终连同旧实现一起删除。两套实现都实现 `ElasticsearchMergeScheduler` 接口，该接口只要求 `refreshConfig`、`getMergeScheduler`、`onGoingMerges`、`stats` 四个方法——接口之薄说明切换的成本被刻意压到最低。

### 三个并发上限各管一层

`MergeSchedulerConfig` 暴露两个索引级动态设置：`MAX_THREAD_COUNT_SETTING`（`index.merge.scheduler.max_thread_count`，默认 `max(1, availableProcessors/2)`）管每个分片可同时跑合并的线程数；`MAX_MERGE_COUNT_SETTING`（默认线程数加 5）管每个分片可接受的活跃合并数（含排队）；`AUTO_THROTTLE_SETTING`（默认 true）决定是否自适应限速。第三个上限在节点服务里：`maxConcurrentMerges` 直接取 merge 线程池的 max 值，注释写明"全节点跨所有分片并行运行的合并数由它约束"。三个数分别落在分片线程、分片活跃任务、节点全局三个层级，互不替代。

### 排队与节流是两种不同刹车

活跃合并数超过上限时，调度器并不拒绝合并，而是把它放进 `backloggedMergeTasks` 优先队列等待；只有合并积压到某个程度且 IO 未被限速时，才触发 `enableIndexingThrottling` 反向压低写入。前者是"合并自己排队"，后者是"让写入慢下来给合并让路"。把两者分开，是为了让轻度积压只影响合并完成时间，重度积压才波及写入延迟。

## 数据结构长什么样

### MergeSchedulerConfig 的 AppliedCounts 快照

`MergeSchedulerConfig` 用 `record AppliedCounts(int requestedMaxThreadCount, int maxThreadCount, int maxMergeCount)` 保存最近一次生效的计数。`setMaxThreadAndMergeCount` 先校验两个入参都至少为 1，再写入 `new AppliedCounts(maxThreadCount, Math.min(maxThreadCount, maxMergeCount), maxMergeCount)`——`maxThreadCount` 被 `maxMergeCount` 夹住，注释解释这是为了让节点本地默认值超过已发布设置时，集群状态应用不会失败。`isMaxThreadCountClamped()` 判断实际线程数是否小于请求值，`warnIfMaxThreadCountClamped` 据此打警告日志，提醒运维线程数被悄悄压低了。

### ThreadPoolMergeScheduler 的核心字段

调度器内部类字段可分三组：任务账本 `backloggedMergeTasks`（`PriorityQueue<MergeTask>`，按 `MergeTask::estimatedRemainingMergeSize` 排序，剩余量小的优先）与 `runningMergeTasks`（`Map<OneMerge, MergeTask>`）；计数 `submittedMergeTaskCount`、`doneMergeTaskCount` 两个 `AtomicLong`，用于算活跃任务数；状态 `shouldThrottleIncomingMerges`（`AtomicBoolean`）、`closed`、`tragedy`。`mergeTracking` 负责在途合并集合与统计，`mergeMetrics` 负责指标。所有需要跨线程一致修改的字段都放进 `synchronized` 方法或原子类里。

### Schedule 三态与 PendingMerge

`enum Schedule { ABORT, RUN, BACKLOG }` 是调度判定结果：直接跑、排队、放弃。`record PendingMerge(MergeSource source, MergePolicy.OneMerge merge, MergeTrigger trigger)` 保存"已从 Lucene 拉出但还没提交进线程池"的合并——注释强调这个窗口里 Lucene 已经把 `OneMerge` 视为 running，但任务其实还没进执行队列，这是故障处理必须特殊照顾的一段。

### MergeTask 的负载

`class MergeTask implements Runnable` 持有 `mergeSource`、`onGoingMerge`、`rateLimiter`（`MergeRateLimiter`，基于 `merge.getMergeProgress()`）、`supportsIOThrottling`、`mergeMemoryEstimateBytes` 与 `owner`（用于故障时按 owner 精确中止）。`estimatedRemainingMergeSize()` 用 `estimatedMergeBytes - rateLimiter.getTotalBytesWritten()` 估算剩余写入量，排队任务的优先级就靠它——越接近完成的任务越先被挑出来跑，能更快腾出并发名额。

### 节点服务的执行队列

`ThreadPoolMergeExecutorService` 的 `queuedMergeTasks` 是 `MergeTaskPriorityBlockingQueue`，继承 `PriorityBlockingQueueWithBudget`——它除了按优先级取任务，还带"磁盘预算"闸门：注释写明当节点逼近 `INDICES_MERGE_DISK_HIGH_WATERMARK_SETTING` 时会阻塞新合并。`availableDiskSpacePeriodicMonitor` 周期性检查可用磁盘并 `updateBudget`。`INDICES_MERGE_THREAD_POOL_MAX_SIZE_FACTOR_SETTING` 是节点级非动态设置，默认 1.0，用线程池最大尺寸的系数下调并发合并数，专门给合并大 HNSW 向量图时容易 OOM 的节点当缓解旋钮。

### 速率与计数的几个字段

节点服务把 `concurrentMergesFloorLimitForThrottling` 固定为 2，`concurrentMergesCeilLimitForThrottling` 设为 `maxConcurrentMerges * 2`，构造函数里有一条 `assert floor <= ceil`，保证线程池容量至少为 1 时上下限不倒置。`ioThrottledMergeTasksCount` 统计支持节流的任务数，`targetIORateBytesPerSec` 是一个 `AtomicIORate`，`update(current -> new, (prev, new) -> ...)` 的两参数形式同时完成"算新值"与"把新值推给在跑任务"。这个布局把自适应速率的状态集中在一处，而不是散在每个任务的限速器里。

### 关闭与悲剧事件的两个门闩

`closedWithNoRunningMerges` 是一个初始值为 1 的 `CountDownLatch`，`close()` 里先把 `closed` 置 true、把积压任务重新入队，再 `await()` 等所有在跑合并结束，最后才调 `super.close()`——注释强调关闭一个可能被在跑合并使用的执行器必须等到所有合并完成。`TragicEvent` 记录致命 `Throwable` 与自己的 latch，`tragedy` 字段一旦置位就不再覆盖，后续进来的线程在自己的 latch 上等待第一次处理完成。两个门闩一个管正常关闭、一个管故障收口，让"任务全部收尾"成为可等待的确定状态。

<figure class="wiki-viz" data-viz="es-msched-queue-flow" data-kind="flow-chart" data-title="任务超过上限时的排队分叉"></figure>

## 怎么实现的

### 第一步：受理合并并拉出 OneMerge

`merge(MergeSource mergeSource, MergeTrigger trigger)` 是 Lucene 回调的入口。它先检查 `closed || tragedy != null`，为真就直接返回——关闭或故障时不再从 `MergeSource` 拉取新合并。随后在 try 块里调 `mergeSource.getNextMerge()`；若抛 `IllegalStateException`（注释解释为索引写入器可能已失败），只在 verbose 模式记一句并吞掉。拉到非空合并时构造 `PendingMerge` 并在 try 块外调用 `submitNewMergeTask`。把拉取放在 try 外提交，是为了让异常路径与提交路径清晰分离。

### 第二步：把合并包装成 MergeTask

`newMergeTask` 先判定这条合并是否允许 IO 节流：`mergeTrigger != MergeTrigger.CLOSING && merge.getStoreMergeInfo().mergeMaxNumSegments() == -1`，即强制合并（指定了最大段数）与分片关闭时的合并不限速，普通后台合并才限速。随后向 `mergeMemoryEstimateProvider` 估算内存字节数，构造 `MergeTask`，名字形如 `"Lucene Merge Task #N for shard ..."`。注释特别指出：IO 节流开关不能对已存在的任务切换，只有新任务才会读取更新后的设置——这是"设置生效时机"的一条硬边界。

### 第三步：提交时登记、入队与兜底

`submitNewMergeTask` 调 `newMergeTask` 后，先在 `tragedy == null` 时累加排队字节指标、回调 `mergeQueued`，再调 `threadPoolMergeExecutorService.submitMergeTask`；若 tragedy 已置位则直接 `mergeTask.abort()`。`finally` 块里做两件事：如果提交期间恰好撞上悲剧事件（竞态），补一次 `abortQueuedMergesAfterTragedy`；无论成败都调 `checkMergeTaskThrottling` 重算节流状态。这里的竞态处理很讲究：提交与悲剧事件并发时，用"提交成功但 tragedy 非空"作为补偿信号，避免漏掉已入队却没被中止的任务。

### 第四步：线程池接收并安排执行器

节点服务的 `submitMergeTask` 第一步不是把任务塞进队列，而是 `enqueueMergeTaskExecution()`——先向 merge 线程池提交一个"执行器 runnable"。这个 runnable 里有一个 `while(true)` 循环：反复从 `queuedMergeTasks.take()` 取"当前可运行的最小任务"，取到后调任务的 `schedule()` 请调度器裁决。`take()` 会在两种情况阻塞：队列里全是被本分片 BACKLOG 的任务，或磁盘预算不足。取出的任务若判定为 RUN 就 `runMergeTask` 并跳出循环；ABORT 就 `abortMergeTask` 后跳出；BACKLOG 则继续取下一条。每个执行器只跑一个合并，注释说这对队列统计很关键——线程池队列长度就等于当前合并数。

### 第五步：schedule() 的三分支裁决

`ThreadPoolMergeScheduler.schedule(MergeTask)` 是 synchronized 的，保证 `closed`、`runningMergeTasks`、`backloggedMergeTasks` 原子修改。顺序是：若 `closed || tragedy != null` 返回 ABORT；若 `shouldSkipMerge()` 为真也返回 ABORT；若 `runningMergeTasks.size() < getMaxThreadCount()`，把任务放进 `runningMergeTasks`（用 `assert added` 断言没重复注册）并返回 RUN；否则塞进 `backloggedMergeTasks` 返回 BACKLOG。这条链把"每分片线程数"上限落实为 running map 的容量比较，排队任务按剩余大小在优先队列里排序。

### 第六步：两层并发上限如何衔接

分片侧的 `getMaxThreadCount()` 来自 `MergeSchedulerConfig.appliedCounts.maxThreadCount()`，节点侧的 `maxConcurrentMerges` 来自线程池 max。两者并不冗余：节点服务把全节点任务汇入一个队列，但取任务时仍会回调每个任务自己调度器的 `schedule()`，因此一个分片即使队列里有 20 个任务，也只会被放行到它自己的线程数上限；而全节点同时运行的任务总数又被线程池的线程数天然封顶。一个"分片公平性"约束，一个"节点总容量"约束，叠加后才既不让某个分片独占合并线程，也不让总并发失控。

### 第七步：排队任务如何被重新放行

一个合并任务完成后，`mergeTaskFinishedRunning` 从 `runningMergeTasks` 移除它并立刻调 `enqueueBackloggedTasks()`。后者算出 `maxBackloggedTasksToEnqueue = getMaxThreadCount() - runningMergeTasks.size()`，循环从 `backloggedMergeTasks.poll()` 取出同样数量的任务，调 `threadPoolMergeExecutorService.reEnqueueBackloggedMergeTask` 重新入队。注意 `while (closed || maxBackloggedTasksToEnqueue-- > 0)` 这个写法：关闭状态下把全部积压任务都重新入队（因为队列约定任务最终都要回到执行器，才能被正确中止）。空闲名额与待排队任务一一对应，避免一次性放行过多。

### 第八步：节流判据的活跃任务计数

`checkMergeTaskThrottling` 用 `submittedMergeTaskCount - doneMergeTaskCount` 算 `activeMerges`——注释明确"正在跑的和已入队但未跑的都算活跃"。当 `activeMerges > getMaxMergeCount()`，并且（`isAutoThrottle() == false || usingMaxTargetIORateBytesPerSec()`）且当前未在节流时，进入 synchronized 块用 `shouldThrottleIncomingMerges.getAndSet(true)` 做幂等切换，第一次切换才调 `enableIndexingThrottling`。括号里的条件是第二道保险：只有 IO 未被自适应限速（或压根没开自动限速）且已经用满目标速率时，才认为合并确实跟不上、需要压写入。反向用 `activeMerges <= getMaxMergeCount()` 判定解除，同样做幂等。

### 第九步：写侧刹车怎么落下

`enableIndexingThrottling` / `disableIndexingThrottling` 在基类里是空钩子，真正的实现在 `InternalEngine.EngineThreadPoolMergeScheduler`：前者打一条 `now throttling indexing` 的 info 日志并调 `activateThrottling()`，后者打 `stop throttling indexing` 并调 `deactivateThrottling()`。`activateThrottling` 用 `throttleRequestCount` 计数器保证多次激活/解除配对，最终把引擎的写入节流开关打开。旧的 `EngineConcurrentMergeScheduler` 走另一条路：在 `beforeMerge` 里 `numMergesInFlight.incrementAndGet() > maxNumMerges` 时激活，在 `afterMerge` 里减回去后解除。两套实现的节流触发点不同，但落点都是同一对 `activateThrottling` / `deactivateThrottling`。

### 第十步：动态配置如何刷新

`refreshConfig()` 只做两件事：`checkMergeTaskThrottling()` 与 `enqueueBackloggedTasks()`。注释写明前者处理"maxMergeCount 变了可能需要切换节流"，后者处理"maxThreadCount 变了可能有排队任务现在能跑了"。`IndexSettings` 的 update consumer 在合并相关设置变化时调它。这里没有重建调度器、没有重排所有队列——只重算节流状态与尝试放行积压，把配置变更的影响压到最小。

### 第十一步：自适应 IO 速率的调整公式

节点服务在每次提交支持节流的任务时，用 `targetIORateBytesPerSec.update` 计算新速率，核心是 `newTargetIORateBytesPerSec(current, taskCount, floor, ceil)`：任务数小于下限 2 且当前速率高于最小值时，速率减 10%（`current - current/10`，用 `Math.max(MIN_IO_RATE, ...)` 兜底）；任务数大于上限 `maxConcurrentMerges * 2` 且低于最大值时，加 20%（`current + current/5`，用 `Math.min(MAX_IO_RATE, ...)` 兜底）；区间内保持不变。回调里把所有支持节流的在跑任务的 `rateLimiter.setMBPerSec` 统一更新，注释坦言并发更新不必完全一致——"best effort"即可。这就是 `MergeSchedulerConfig` 注释里"低写入率突然来个大合并会被激进限速、高写入率会抬高限速让合并跟上"的实现。

<figure class="wiki-viz" data-viz="es-msched-rate-scale" data-kind="space-scale" data-title="并发数与磁盘带宽的关系"></figure>

### 第十二步：限速目录如何套到合并写入上

`wrapForMerge(MergePolicy.OneMerge merge, Directory in)` 返回包了 `RateLimitedIndexOutput` 的 `FilterDirectory`。它先从 `runningMergeTasks` 取出对应任务，找不到就抛 `IllegalStateException`；已中止的合并直接返回原目录。覆写的 `createOutput` 与 `createTempOutput` 都用 `mergeTask.rateLimiter` 包住底层输出，并断言 `IOContext.Context.MERGE`——注释说这个目录只用于合并，出现别的 context 就是 bug。类注释给出全节点速率的近似公式：`thread_pool_size * targetMBPerSec`，因为限速器是每任务一份，而速率上限会被 best-effort 同步给所有在跑任务。

### 第十三步：故障、中止与关闭

`onTragicEvent` 是致命事件入口：它用 synchronized 保证只有一个线程把 `tragedy` 设成新的 `TragicEvent`（携带一个 `CountDownLatch`），随后 `abortQueuedMergesAfterTragedy` 中止积压任务并请求线程池中止属于本 owner 的排队任务，再 countDown 让并发进来的线程醒来。注释详细解释了为什么要当前线程亲自中止：线程池可能只有 1 个核心线程、或所有线程都在忙别的分片，无法保证排队任务会被执行，而 Lucene 会把从 `MergeSource` 拉出的任务视为 running 并等待其完成——不主动中止就会死锁。`abort()` 通过 `onGoingMerge.getMerge().setAborted()` 让 IndexWriter 在执行中检查中止标记，被中止的段重新开放给后续合并。

### 第十四步：跟踪与指标

在途合并集合由 `MergeTracking` 维护：`mergeStarted` 把 `OnGoingMerge` 加入 `onGoingMerges`，`mergeFinished` 移除；`onGoingMerges()` 返回不可修改视图。`MergeMetrics` 的 `incrementQueuedMergeBytes`、`moveQueuedMergeBytesToRunning`、`decrementRunningMergeBytes` 分别维护排队/在跑字节数，`markMergeMetrics` 累加合并字节、新段大小、文档数与耗时，`onFailure` 与 `onAborted` 分别记失败与中止。`MergeEventListener` 的四个回调 `onMergeQueued`、`onMergeStarted`、`onMergeCompleted`、`onMergeAborted` 把生命周期事件往外抛。任务完成时 `MergeTask.run` 还会以 `MergeTrigger.MERGE_FINISHED` 再调一次 `merge()`，让合并产生的新段可以触发后续合并。

<figure class="wiki-viz" data-viz="es-msched-rate-scale" data-kind="space-scale" data-title="并发数与磁盘带宽的关系"></figure>

## 一次操作里数据怎么变

跟踪一个普通后台合并从被拉出到完成，观察每步只改一处状态。

| 步 | 动作 | 状态变化 |
|---|---|---|
| 0 | Lucene 回调 `merge(source, MERGE_TRIGGER)` | 检查 `closed`/`tragedy`，准备拉取 |
| 1 | `getNextMerge()` | 得到 `OneMerge`，Lucene 视为 running |
| 2 | `newMergeTask` | 包成 `MergeTask`，算内存估算与节流开关 |
| 3 | `submitMergeTask` | 累加排队字节，回调 `mergeQueued` |
| 4 | 线程池执行器 `take()` | 按剩余大小取最小任务 |
| 5 | `schedule()` | running 未满 → RUN，入 `runningMergeTasks` |
| 6 | `MergeTask.run()` | `mergeStarted`，字节从排队移到在跑 |
| 7 | `doMerge` → `wrapForMerge` | 用 `RateLimitedIndexOutput` 限速写新段 |
| 8 | `mergeFinished` + `markMergeMetrics` | 记指标，移除在途合并 |
| 9 | `mergeTaskFinishedRunning` | 从 running 移除，放行一个积压任务 |
| 10 | `merge(MERGE_FINISHED)` | 递归检查后续合并 |

### 名额如何腾挪

一个任务从 `backloggedMergeTasks` 被重新入队，必须等某个 running 任务结束。`mergeTaskFinishedRunning` 先移除再放行，保证任何时刻 `runningMergeTasks.size()` 不超过 `getMaxThreadCount()`。计数 `submitted - done` 则贯穿排队与运行，是节流的唯一判据。`doneMergeTaskCount` 只在 `mergeTaskDone` 里递增，无论任务是正常跑完还是被中止都会走到这里——所以"完成"的语义包含异常收尾，不会让活跃计数卡在某个失败任务上。

### 优先级为何按剩余大小

`estimatedRemainingMergeSize()` 用总估算减去已写字节。已写越多、剩余越少，越排在队列前面。这样接近完成的任务优先跑完，能最快释放并发名额与磁盘预算，减少尾部延迟。反过来，一个刚入队、剩余量很大的合并会排在队尾，直到前面的任务陆续完成、名额腾出才轮到它——这是一种"短作业优先"的排队策略，避免大合并长期霸占有限的线程名额。

### 节流状态如何翻转

`shouldThrottleIncomingMerges` 用 `getAndSet` 做单次翻转，避免并发回调重复打日志、重复激活写入节流。从活跃数越过上限到落 `activateThrottling`，中间只有一次切换，日志里能看到一对 `now throttling` / `stop throttling`。触发条件里还有一道 `isAutoThrottle() == false || usingMaxTargetIORateBytesPerSec()` 的判断：只有 IO 没被自适应限速（或压根没开自动限速）且已达目标速率时，才认为合并确实跟不上、需要动用写入节流这道最后手段。

### 中止后段如何复归

`abort()` 调 `OneMerge.setAborted()`，Lucene 在执行中识别这个标记后把涉及的段重新开放给后续合并。被中止的合并不会占住段，也不会污染段集合——这是"放弃合并"能安全回退的前提。`doMerge` 里也吞掉 `MergeAbortedException`（和 Lucene 原生 `ConcurrentMergeScheduler` 一致），但会在非中止异常时调 `oneMerge.setAborted()` 并 `handleMergeException`，把失败分级上报给引擎的 `mergeException`。

## 关键取舍

### 分片公平 vs 节点吞吐

每分片线程上限保证一个繁忙分片不会独占全部合并线程，代价是节点汇总后并发度受限于"分片数 × 分片上限"与线程池容量中较小者。用线程池容量做硬顶，牺牲了一点理论吞吐，换来可预测的 CPU 与磁盘占用。

### 排队 vs 拒绝

超限任务选择排队而非拒绝。好处是合并需求不会丢失、段数最终能收敛；代价是极端写入下积压会增长，一旦活跃数越过 `maxMergeCount` 就要动用写入节流，把压力传导给前台。

### 自适应限速 vs 固定上限

`AUTO_THROTTLE_SETTING` 默认 true，速率随任务数在 10%/20% 步长内自适应调整。好处是低写入时不浪费带宽、高写入时合并跟得上；代价是速率是 best-effort 同步的，各任务瞬时值可能不同，排障时不能假定所有线程被限在同一速率。

### 新实现默认开 vs 旧实现逃生舱

`USE_THREAD_POOL_MERGE_SCHEDULER_SETTING` 默认 true 且 deprecated：把新路径设为默认以获得统一的节点级并发控制，同时保留一个 undocumented 的开关应对未知问题。代价是两套实现长期并存，节流触发逻辑不同，读代码时必须先确认当前走哪条路径。

## 边界与常见误解

**误解一：以为每个分片自己开线程跑合并。** 不是。分片调度器只提案与判定，真正的执行收敛到节点级 `ThreadPoolMergeExecutorService`，全节点合并数由线程池容量封顶。

**误解二：以为 `max_thread_count` 是节点总并发。** 它是每分片可同时跑合并的线程数；节点总并发取 merge 线程池 max，两者是不同层级。

**误解三：以为 `max_merge_count` 只数正在跑的。** 不是。`checkMergeTaskThrottling` 用 `submitted - done`，排队未跑的任务也算活跃。

**误解四：以为超限的合并会被丢弃。** 不会。它进 `backloggedMergeTasks` 排队，等 running 任务结束后按剩余大小被重新放行。

**误解五：以为 `auto_throttle` 是固定 MB/s 上限。** 它是自适应值，随 IO 节流任务数在最小/最大速率间按 10%/20% 步长调整，且各任务瞬时值可能不同。

**误解六：以为强制合并也被限速。** 不。`newMergeTask` 里 `mergeMaxNumSegments() == -1` 才限速，强制合并与关闭分片的合并都不限速。

**误解七：以为设置改了立即对在跑任务生效。** 不是。IO 节流开关只有新任务读取；动态线程数变更靠 `refreshConfig()` 重算节流与放行积压，不重排已在跑的任务。

**误解八：以为 `thread_pool.merge.max` 可以动态改。** 不能。`INDICES_MERGE_THREAD_POOL_MAX_SIZE_FACTOR_SETTING` 是 NodeScope 非动态设置，节点启动时定容，改了要重启。

**误解九：以为磁盘高水位线只影响分片分配。** 在合并路径上它也生效：`MergeTaskPriorityBlockingQueue` 在逼近 `INDICES_MERGE_DISK_HIGH_WATERMARK_SETTING` 时阻塞新合并，由 `availableDiskSpacePeriodicMonitor` 更新预算。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/engine/ThreadPoolMergeScheduler.java` | `merge` / `submitNewMergeTask` / `newMergeTask` | 合并受理、任务包装与提交 |
| `server/src/main/java/org/elasticsearch/index/engine/ThreadPoolMergeScheduler.java` | `schedule` / `Schedule` / `backloggedMergeTasks` | 三态裁决与优先排队 |
| `server/src/main/java/org/elasticsearch/index/engine/ThreadPoolMergeScheduler.java` | `checkMergeTaskThrottling` / `onTragicEvent` / `wrapForMerge` | 节流计数、故障中止与限速目录 |
| `server/src/main/java/org/elasticsearch/index/MergeSchedulerConfig.java` | `AppliedCounts` / `setMaxThreadAndMergeCount` / `AUTO_THROTTLE_SETTING` | 每分片并发上限与自动限速开关 |
| `server/src/main/java/org/elasticsearch/index/engine/ThreadPoolMergeExecutorService.java` | `maxConcurrentMerges` / `enqueueMergeTaskExecution` / `newTargetIORateBytesPerSec` | 节点并发封顶、执行器与自适应速率 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `activateThrottling` / `EngineThreadPoolMergeScheduler` | 写侧刹车的实际落点 |
| `server/src/main/java/org/elasticsearch/index/engine/MergeTracking.java` | `mergeStarted` / `onGoingMerges` | 在途合并集合与统计 |
| `server/src/main/java/org/elasticsearch/index/engine/ElasticsearchMergeScheduler.java` | `refreshConfig` | 动态配置刷新接口 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`ThreadPoolMergeScheduler`、`ThreadPoolMergeExecutorService` 的源码出处。
- [Lucene MergeScheduler 文档](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/MergeScheduler.html)：`MergeSource`、`OneMerge` 与 `MergeTrigger` 的原始契约（本仓未包含 Lucene 实现源码）。
- [Elasticsearch 索引合并设置](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-merge.html)：`index.merge.scheduler.*` 各设置的官方说明。

## 与主核 / AI 的关系

这一页给出的核心经验是：**共享资源池的并发控制要分层，每层用不同的闸。** 五点具体经验：

1. **提案与执行分离。** 分片调度器只判定与排队，节点服务统一执行，并发上限只需在一处维护。
2. **多层上限互不替代。** 分片线程数管公平性、分片活跃数管节流触发、节点线程池管总容量，三者在不同位置生效。
3. **排队优于拒绝。** 超限任务进优先队列，按剩余大小排序，兼顾收敛与尾部延迟。
4. **压力反向传导。** 合并积压到阈值时压低写入速率，把"后台跟不上"变成"前台慢一点"，而不是让后台无限堆积。
5. **故障路径要主动收口。** 线程池无法保证排队任务会被执行，`onTragicEvent` 必须由当前线程亲自中止所有未跑任务，才能避免等待死锁。
