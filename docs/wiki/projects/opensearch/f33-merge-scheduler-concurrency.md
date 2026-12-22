---
project: opensearch
feature: merge-scheduler-concurrency
title: MergeScheduler 并发：线程槽、在途合并与自适应减速
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/MergeSchedulerConfig.java
    symbols: [MergeSchedulerConfig, MAX_THREAD_COUNT_SETTING, MAX_MERGE_COUNT_SETTING, AUTO_THROTTLE_SETTING, DEFAULT_AUTO_THROTTLE, validateMaxThreadAndMergeCount, setDefaultMaxThreadAndMergeCount, setDefaultAutoThrottleEnabled, MAX_FORCE_MERGE_MB_PER_SEC_SETTING, CLUSTER_MAX_FORCE_MERGE_MB_PER_SEC_SETTING, updateMaxForceMergeMBPerSec]
  - path: server/src/main/java/org/opensearch/indices/ClusterMergeSchedulerConfig.java
    symbols: [ClusterMergeSchedulerConfig, getClusterMaxThreadCountDefault, getClusterMaxMergeCountDefault, setClusterMaxThreadAndMergeCount]
  - path: server/src/main/java/org/opensearch/index/engine/OpenSearchConcurrentMergeScheduler.java
    symbols: [OpenSearchConcurrentMergeScheduler, doMerge, onGoingMerges, beforeMerge, afterMerge, maybeStall, refreshConfig, applyMergeRateLimit, stats]
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, createWriter, EngineMergeScheduler, beforeMerge, afterMerge, handleMergeException, activateThrottling, deactivateThrottling, onSettingsChanged, getActiveMergeCount, throttleRequestCount]
  - path: server/src/main/java/org/opensearch/index/engine/IndexingThrottler.java
    symbols: [IndexingThrottler, acquireThrottle, activate, deactivate]
  - path: server/src/main/java/org/opensearch/index/engine/dataformat/merge/MergeScheduler.java
    symbols: [MergeScheduler, refreshConfig, executeMerge, submitMergeTask, decrementAndFireDrainListeners, forceMerge, freeze, unfreeze]
  - path: server/src/main/java/org/opensearch/index/engine/dataformat/merge/MergeHandler.java
    symbols: [MergeHandler, hasPendingMerges]
  - path: server/src/main/java/org/opensearch/index/merge/MergeStatsTracker.java
    symbols: [MergeStatsTracker, toMergeStats]
---

# MergeScheduler 并发：线程槽、在途合并与自适应减速

## 先讲个场景

你刚把索引从旧节点迁进来，历史段和大量实时新段都挤在同一分片。选段策略给出几批合并建议，每一批都要扫描、过滤并写许多兆字节。一次接受十份合并，如果十份都开线程满速写，它们会同时抢机械盘寻道，还有机会把前台写入与查询的 I/O 挤进排队。把线程数设成 1 固然可以压低并发，却可能在高峰使新段累积，写请求渐渐被堵住。所以真正要审的是：**谁决定一批，谁决定同时在跑几批，谁在等，等通过什么方式反馈给前台写入。**

普通段合并继承 Lucene `ConcurrentMergeScheduler`，线程名额和 I/O 反馈不是直接把全部合并塞入一个无界线程队列。本页讨论提交到执行之间怎样分配名额、在途计数何时升降以及如何适度让路。哪些段值得合由策略决定，受保护的输入输出与异常恢复则要沿执行器看下去；用户发起的强制合并也成为同一资源故事的一部分。

## 一句话职责

`OpenSearchConcurrentMergeScheduler` 让 Lucene 调度普通合并，自己记录在途工作、线程身份和运行指标，并把有效配置同步给执行器；`InternalEngine.EngineMergeScheduler` 再把超过压力阈值的在途量变成前台写入的限流信号。新数据格式引擎的 `dataformat.merge.MergeScheduler` 用线程池和有界派发实现相近职责，是不能与前一条实现混名的另一分支。

## 机制是什么

### 线程限制和合并压力是两个数

`max_thread_count` 是同时参与合并的专用线程上限；`max_merge_count` 是 Lucene 并发调度中的更宽压力阈值。普通实现里，专用线程不足时，部分合并请求可由调用者协作处理，直到另一个上限起作用。有效设置满足 `max_thread_count <= max_merge_count`，修改时也检查这一段关系。线程数小会较少并行 I/O，但也使新段更难及时吸收；合并数大只是允许更多由调用者协助的工作，执行者最终花费的 CPU 时间仍受实际计算和等待约束。

### 选段、入队、开始和完成是不同状态

策略返回 `MergeSpecification` 只是给出建议。Writer 接到它之后，部分工作可以在调度器或引擎执行链中挂起，部分已被提交给新数据格式的共享线程池却还没有获得 CPU 执行，另一些才在专用合并线程里真正调用 `doMerge`。`OnGoingMerge` 记录最后这一类已经进入执行回调的工作，不能叫全节点排队清单。已选中或被接受的合并可能尚未在它实际开始前完成另一步绑定，因此读取累计数与当前数要按观察时点理解。

### 线程名额外给够，为什么不就放开写盘

并发让多份合并同时消耗 CPU、磁盘缓存页和后端写带宽。何为安全并发取决于处理器、盘型及前台写查询的形态。OpenSearch 通过默认线程上限加自适应普通合并限速、索引写入口背压和可限的强制合并吞吐控制这种代价。三者并不互替：直接打开快速强制合并的限额不会关闭自动限速；增加线程上限不会关闭高并发时的前台限流触发。`maybeStall` 在 OpenSearch 调度器里直接返回 true，并说明不在父类这个钩子做索引限流，而由引擎自己的 `IndexingThrottler` 在合并赶不上时承担压力。这处覆盖的意义是看得到正确的反馈入口，不凭空说全部写入都在某个线程池阻塞。

### 越过是什么口径

Engine 回调在吞吐接近并发上限时启用写入限流，不是到了一定等待时间必然报错。`beforeMerge` 的计数在严格大于上限时才开闸，`afterMerge` 在严格小于上限才尝试关闭。例如阈值五，进入第六份会在回调后触发压力，退到五仍处于压力区，到四才过退出线。触发表示多份合并共同占用执行资源，缓解时需要回到退出一侧，不能把等号线作为独立开关。

### 资源开销与写响应相互拉扯

拒绝新任务或把马上开始的合并改为等待，可以让磁盘稍缓一口气，却增加待处理段与写端等待的后果。对普通写入拿锁的背压与降低每个合并自身写速率是两层独立的工具：一种等待前台请求，一种让后台合并少抢带宽。普通合并与用户发起的大整理对资源的影响有所不同。并发主要在时段上决定同时消耗多少，而自适应限速会看连续写入和合并需求后调整后续速率。读一个数值就能断言具体磁盘效果的信心不足，更应当看任务是否在等待、前台是否仍有进展，以及实际文件产出。

## 数据结构长什么样

### 对象分层与状态归属

```text
OpenSearchConcurrentMergeScheduler
  logger、shardId、indexSettings
  config : MergeSchedulerConfig
  mergeStatsTracker : MergeStatsTracker
  onGoingMerges : concurrent set / read-only 视图
  mergedSegmentTransferTracker : 段转移统计

InternalEngine
  mergeScheduler : EngineMergeScheduler
    numMergesInFlight : AtomicInteger
    isThrottling : AtomicBoolean
  throttle : IndexingThrottler
    lock : 可从无操作锁切换到真实锁的引用
    throttleTimeMillisMetric
  throttleRequestCount : 激活者引用计数

新数据格式 MergeScheduler
  mergeHandler、applyMergeChanges、onMergeFailureCleanup
  threadPool、maxConcurrentMerges、maxMergeCount
  activeMerges、frozen、isShutdown、onDrainedListeners
  forceMergeLock
```

父类持有 Lucene 的线程、pending 与 I/O 调节逻辑；`run` 路径和状态由 `ConcurrentMergeScheduler` 决定，OpenSearch 这个类主要叠加业务统计和设置刷新。`onGoingMerges` 不在策略对象内，也不代表所有副本总量。外部得到 `getActiveMergeCount()` 时是由 `mergeScheduler.onGoingMerges().size()` 读出，异常统计和快照都有独立更新时点，非一把锁保护的一体状态机。

普通并发路径与写入背压的对象分开存放，因而观察时也要分开：已经登记为运行中的对象和被阻塞在锁上的请求，有完全不同的生命周期。一个前台线程可能不增加任何 `OnGoingMerge`，却在 `IndexingThrottler` 中等待；一个记录刚写入 tracker 的合并，也未必占着专用合并线程名额。活跃集合的大小、尚未启动的数量和待提交的输出量，对于调度压力的意义并不相同。经典调度父类及子类共享真实 Writer，新的数据派发分支也有独立的前驱计数，这张结构不表示存在一个统一的任务图可对所有路径做全局计数。各对象的释放入口还各不相同：回调 finally、派发异常清理、冻结排空和强合并自己的 finally，不能在阅读时合并成同一个方法。

### 调度配置、生效参数和输出要分开

`MergeSchedulerConfig` 保存索引可见声明，有效配置从索引、集群缓存和计算默认值选出。`OpenSearchConcurrentMergeScheduler.refreshConfig` 随后把变化推给父类线程与合并名额，也为自动与强制限速做调整。`MergeStatsTracker` 在开始与完成后维持 `currentMerges` 和累计字段；`getMaxMergeCount()` 是执行时的压力值，和当前在途量的语义不同。`MergeSchedulerConfig.DEFAULT_AUTO_THROTTLE` 是默认真值，`MAX_FORCE_MERGE_MB_PER_SEC_SETTING` 的默认单独是正无穷。调度器的配置并非只要改一个整数字段就会立即迁走所有执行。

### 哪些数值是真实默认

| 设置常量与实际键 | 默认值或边界 | 行为 |
|---|---|---|
| `MAX_THREAD_COUNT_SETTING`：`index.merge.scheduler.max_thread_count` | `max(1, min(4, allocatedProcessors / 2))`，解析至少 1 | 专用普通合并线程上限 |
| `MAX_MERGE_COUNT_SETTING`：`index.merge.scheduler.max_merge_count` | 普通自动推导在默认线程值上加五；另有集群缓存回退，不能脱开另一设置判断全部组合 | 更宽的并发与压力阈值，校验须不小于线程上限 |
| `AUTO_THROTTLE_SETTING`：`index.merge.scheduler.auto_throttle` | `DEFAULT_AUTO_THROTTLE` 为真 | 决定父类自动 I/O 限速用启用或关闭入口 |
| `MAX_FORCE_MERGE_MB_PER_SEC_SETTING`：`index.merge.scheduler.max_force_merge_mb_per_sec` | 正无穷；数字范围允许零 | 索引覆盖节点的专用强制限速 |
| `CLUSTER_MAX_FORCE_MERGE_MB_PER_SEC_SETTING`：`cluster.merge.scheduler.max_force_merge_mb_per_sec` | 正无穷；节点作用域 | 索引无覆盖时作为回退 |

`ClusterMergeSchedulerConfig` 还有线程数、合并数及自动限速的集群默认，其缓存名与专用强合并设置不同。配置表里的五个数不能直接作为进程资源配额相加，全局实际线程和磁盘能力还要看节点、分片及外部调度。源码和一部分图例里会写 `IndexThrottle`：当前引擎实际保留的字段是 `IndexingThrottler`，`Engine.IndexThrottle` 仍标为弃用；讨论旧的 `maybeStall` 注释时别把旧词当现行字段。

## 怎么实现的

### 01｜引擎先造调度器，再把它给 Writer

`InternalEngine` 的构造器先 `new EngineMergeScheduler`，将真实索引与分片及转移追踪器交给它，再纳入 Writer 的建立过程。`createWriter` 在 `IndexWriterConfig` 上明确调用 `.mergeScheduler(mergeScheduler)`。这样实际发生合并的 writer 正是计量的对象，而 `OpenSearchConcurrentMergeScheduler.doMerge` 可以围绕父类调用记录运行时间与批次。其 `clone()` 直接返回 `this`，因此 Lucene 为内部 writer 克隆配置时，仍围绕同一调度统计实例，而不是复制一批孤立的对象。

调度器构造器调用 `refreshConfig`，后续在引擎刷新末尾及 `onSettingsChanged` 再调用。`IndexShard.onSettingsChanged` 把当前索引的设置变化送进引擎；`IndexSettings` 的更新钩子将新线程及合并值写进配置对象。读链是索引设置 → 有效配置 → 调度器推给父类，而不是靠定时器轮询某个配置文件立即生效。

### 02｜CPU 推导上限，是保守模板而非速度测量

默认最大线程数由 `ClusterMergeSchedulerConfig.getClusterMaxThreadCountDefault` 调 `OpenSearchExecutors.allocatedProcessors`，将可用处理器除以二后再夹到至少一、最多四。例如四核得二、八核得四，少核得至少一。这个配置很小，意在多个分片并存时避免进程中积累大量合并线程，上限并非声称 SSD 只支持固定写速度。类注释推荐机械盘降到一个；顺序扫大文件与分散小读的混合工作会在低并行盘上迫使寻道竞争，因此硬件预算是起点。

`getClusterMaxMergeCountDefault` 由集群线程设置再取加五，`MergeSchedulerConfig.getDefaultMergeCount` 也有一条读取显式线程再加五的推导。另一个方向，`getDefaultMaxThreadCount` 仅在存在线程覆盖或集群默认尚未就绪时取计算默认，否则用已推导的集群线程值；静态初始化中的置空前守卫对应 Java 类初始化顺序。读某键就显得支持任意组合的 `max_merge_count` 算式很容易错，尤其是把另一设置显式覆盖后还要看校验规则。

### 03｜集群默认更新，不是覆盖所有显式索引设置

`ClusterMergeSchedulerConfig` 是带 `ExperimentalApi` 标记的配置管理器，保存集群默认缓存，并向 `ClusterSettings` 注册动态更新消费者。`setClusterMaxThreadAndMergeCount` 更新两项集群值后遍历 `IndicesService`，让各 `IndexService` 收到新默认；`IndexSettings.setDefaultMaxThreadAndMergeCount` 只在索引级两项线程与合并设置都不存在时允许实际值使用新的默认。`MergeSchedulerConfig.setDefaultMaxThreadAndMergeCount` 的布尔参数说明要先更新缓存、仅允许时才改运行值。自动限速有自己的 `overrideExistingConfigs`，由索引上 `AUTO_THROTTLE_SETTING` 显式覆盖决定，不能被线程项的覆盖条件混用。

初始化时 `initMergeConfigs` 会同时判断两项线程设置是否显式存在；两者均无且缓存都被设置时，才直接沿缓存取两项。存在一项显式、另一项缺省时，应走具体 `Setting` 默认值计算与另一路径的隔离。`validateMaxThreadAndMergeCount` 检查三个条件：线程至少一、合并至少一、线程不大于合并数；使用显式线程而不合适的合并值可能在修改或初始化时失败，配置层不会暗中给你加上另一个。

<figure class="wiki-viz" data-viz="os-merge-scheduler-directed-flow" data-kind="flow-chart" data-title="合并并发有界：线程、协助、写背压与配置分派"></figure>

### 04｜运行计数挂在回调上，跟踪对象有独立时点

`OpenSearchConcurrentMergeScheduler.doMerge`（下文简称 `doMerge`）先通过 `merge.totalNumDocs()` 与 `merge.totalBytesSize()` 记原始工作规模，并用纳秒时间点开始计时，再让 `mergeStatsTracker.beforeMerge` 增当前量并创建 `OnGoingMerge`，加入 `onGoingMerges`。这个时机在真正执行前，仍然晚于策略返回；监控里“有规格”不意味着已计入这一集合。同一个后台任务在内部继续重试并不自动给每个外层的暂缓阶段分开算一次完成，直到实际进入这次的 doMerge 回调。

执行的 try 中先调 `beforeMerge(onGoingMerge)`，随后交给父类 `super.doMerge(mergeSource, merge)`。finally 无论正常或异常都移除 `onGoingMerges` 条目、调 `afterMerge(onGoingMerge)` 并减少统计当前计数。跟踪器还会在合并进度中读 `PauseReason.STOPPED` 与 `PauseReason.PAUSED` 的累计计时并增加停止与限速时长；二者并不代表写入失败，它们是合并本身被调度暂停的累计时长。超过 20 秒的合并有 DEBUG 日志，否则仅在 trace 时输出常用信息；日志时间戳不代替进度暂停累计。

`stats()` 使用 `mergeStatsTracker.toMergeStats`，并附上 `mergedSegmentTransferTracker.stats()`。传出的普通限速值在 `config.isAutoThrottle()` 为真时取 `getIORateLimitMBPerSec()`，否则对此导出取正无穷。这个规则是展开统计读值的选择，不能用来反推关闭自动开关之后一切速率控制机制都消失。

### 05｜进入与退出有时刻差，背压有引用计数

`EngineMergeScheduler.beforeMerge` 是 synchronized 方法，将 `numMergesInFlight` 原子自增后与 `mergeScheduler.getMaxMergeCount()` 比较。大于阈值且上次不是限流态时，`isThrottling.getAndSet(true)` 确保状态一次性切换，输出日志并 `activateThrottling()`。所以设阈值为五，第六个进入时触发，恰好五个不触发。`afterMerge` 先减，再到严格小于阈值的计数才反向切换并调用 `deactivateThrottling()`；恰好复位到五尚不触发解除。这个迟滞与引用计数共同防并发收尾误关其他人的刹车。

`InternalEngine.activateThrottling` 增 `throttleRequestCount`，由零到一时才把 `throttle` 切实激活；`deactivateThrottling` 减引用，只有归零时才解除。`InternalEngine.index` 的常规写路径取得索引读锁和版本锁之后，对于非恢复来源，会用 `throttle.acquireThrottle()` 取可关闭句柄，而恢复操作不加入这个等待。持有这个句柄覆盖索引体处理的区间，所以背压不是日志出现就一秒钟放一个请求，而是并发写入在激活期间到底层锁上等待。

`IndexingThrottler` 初始与停用 field 引用 `NOOP_LOCK`，激活时切到真实的 `ReentrantLock`；等待者释放句柄后算完成。在 `System.nanoTime()` 下累计激活区间，如果期间重新更新状态，不保证每条排队写入都会独立得到与后台合并相同的时间比例。它把压力反馈到请求门而不是直接把写入判失败，也不改变已分配序号。`isThrottled` 与累计限流时间用于观测，恢复类操作绕过这条拿锁线是代码明确写出的作用范围与限制。

<figure class="wiki-viz" data-viz="os-merge-scheduler-gantt" data-kind="timeline-gantt" data-title="四份普通合并的时间轴：专用线程、调用者协助与写法背压"></figure>

### 06｜线程与合并名额由父类统一接收，OpenSearch 不重复造一项

继承的核心是 `OpenSearchConcurrentMergeScheduler extends ConcurrentMergeScheduler`。当前 `doMerge` 在统计之际调用父类；`getMergeThread` 先取父线程再设置名称。两者仍使用同一执行机制，不是分开的两套线程名额池。父类按 `maxThreadCount` 和 `maxMergeCount` 管理普通合并：专用线程额度全占时允许调用者协助，达到另一界限再让交叉请求等候。OpenSearch 源码的该覆盖点到父类即结束，本仓子树不见其内部队列和条件变量的全部实现；读执行合作逻辑应看版本对应 Lucene。

专用线程名称借 `super.getMergeThread` 得到再前置索引与分片信息。`onGoingMerges` 与 `MergeStatsTracker` 是这一层的观测壳，计时数量与父类自己的合并线程不是两个独立执行批次。在 `beforeMerge` 拿到的回调之后内部仍可能出现协作或等待，所以一次“占有额”不是一条巨型合并所独占的 CPU 时间。线程上栈可以看出合并函数在哪条执行线程，索引写路径又在哪条请求上等待，二者不同。

### 07｜省掉父类此处 stall，不代表写作端永远可以推进

`maybeStall` 覆写返回 true，紧接着注释说明不在这做 stall，因为引擎在 `InternalEngine.IndexThrottle` 当合并无法赶上时做了自己的限制。上面的 `beforeMerge`/afterMerge 与 `IndexingThrottler` 说明新的引擎层实际入口。把这里简写成“没有写入限流”或“与父类自动限速是同一件事”都不对：在当前位置退出父类钩子，换了一处由 OpenSearch 自己掌握的锁等待，且它更宽地改变可观测的请求时延。

`AUTO_THROTTLE_SETTING` 对应普通合并的自适应 I/O 写限速。`MergeSchedulerConfig` 的类说明指出，低索引负载下偶发的大合并会承受较强限速，高持续索引速率时放行更多以赶上段产生。此机制阅读的是合并需求和持续写背景，并非把 `auto_throttle` 打开等同于开固定并行。`OpenSearchConcurrentMergeScheduler.refreshConfig` 调度器读 `getIORateLimitMBPerSec` 是否为非正无穷数值，按设置调 enable/disable，并继续同步另一类强制限速。程序改的开关和父类计算的即时速率是这么多层，不宜靠一个指标就推导所有磁盘行为。

### 08｜专用 force merge 限额，索引优先于节点回退

`MergeSchedulerConfig.updateMaxForceMergeMBPerSec` 查看索引的 `MAX_FORCE_MERGE_MB_PER_SEC_SETTING` 是否存在：有则读索引，无则读节点的 `CLUSTER_MAX_FORCE_MERGE_MB_PER_SEC_SETTING`。索引配置被移除而刷新时能回退到当前节点值。两者默认都是正无穷，域范围从 0 到正无穷；动态影响通过 `IndexSettings` 注册，`refreshConfig` 读取有效值并检查 `config.getMaxForceMergeMBPerSec()` 与超类 `getForceMergeMBPerSec()`，不同才记录并 `setForceMergeMBPerSec`。

这是特殊忙碌任务的一条有限吞吐选项，不是普通合并总速率的唯一来源，不是对普通 `max_thread_count` 的换算，更不是保证正有限设置得到对应实际生效字节率。自动限流对请求情况反应，专用强合并可以按运维意图设置；删掉索引覆盖不会永远把机器全局的速率写在索引级，节点的有效设置仍起作用。日志把 `super.getForceMergeMBPerSec()` 作为旧值，而比较前的有效值已经在配置对象上；刷新前旧值可能与新有效值不同，这是需要同步两者的原因。

### 09｜合并完成后的另一项动作：flushing 会让出盘面与锁

`EngineMergeScheduler.afterMerge` 在计数之外，还检查 `documentIndexWriter.hasPendingMerges() == false` 与距离 `lastWriteNanos` 是否达到 `flushMergesAfter`。条件满足时会向线程池的 FLUSH executor 提交 `flush()`，而非直接在结束的合并线程上做。源码注释明确说明这么做避免获取阻塞性锁；若同时有 writer.rollback，可能和引擎关闭形成等待链。合并的 finally 完成记录、异步 flush 进入排队和最终释放临时磁盘各有时间点，不能把本页的线程上限当成“合并刚结束就已经清理了输出”。

另一个途径是合并原始 `merge.getTotalBytesSize()` 达到 `flush_after_merge_threshold_size` 对应的门槛，安排 `shouldPeriodicallyFlushAfterBigMerge=true`，由下一次符合资格写回或空闲判断顺带触发。这个标志在 `commitIndexWriter` 成功提交后清掉。大输出值得更早落持久提交，但这是对写放大后续 I/O 的影响，不是并发限流的一环；同时已写线程完成并不会立刻让所有查询看到新段，另有 refresh 可见性边界。

### 10｜异常不是正常一次退出，单独的失败上报也重要

doMerge 的 finally 清掉 OnGoingMerge 记录，异常再交给父类调度和上层处理。`EngineMergeScheduler.handleMergeException` 把动作交给线程池的 generic executor，再执行 `failEngine(MERGE_FAILED, new MergePolicy.MergeException(exc))`。源码注释说明换线程是为了沿原 merge 栈的 catch 不再把需要抛出的错误吞掉；这是一种让分片故障成立的设计，避免某些层以普通 IOException 把故障掩盖成只是这次合并不成功。

若只看 finally 计数的减少，会误以为正常恢复，实际分片可能进入失败；不能以重新排队解决全部合并异常。`getActiveMergeCount` 的读值并不是解除背压的 API，计数本身下降也不证明此刻磁盘空或已经提交结果。恢复路径里对 `AlreadyClosedException`、rollback、以及引擎关闭的保护与语法路径不同，调度只能给出资源上限，健康性由实际数据写入和引擎状态一起决定。

<figure class="wiki-viz" data-viz="os-merge-scheduler-backpressure-scale" data-kind="space-scale" data-title="显式并发与可获得的合并吞吐：机械盘寻道、页缓存和写入锁"></figure>

### 11｜新数据格式引擎按 active 数派发，可冻结新的注册

`dataformat.merge.MergeScheduler` 是另一实现，读取同样的 `MergeSchedulerConfig`，但用 `maxConcurrentMerges` 与 `maxMergeCount` 两个实际字段维护自己的值，由 synchronized `refreshConfig` 在新值不同时直接记录。派发路径使用 `threadPool.executor(ThreadPool.Names.MERGE)`。`triggerMerges` 在已 shutdown 时写 warn 返回；未 frozen 时才 `mergeHandler.findAndRegisterMerges()`，最后无论当前能否提新，都会 `executeMerge()` 以排空已经积压的工作。

`executeMerge` 条件是 active 数小于 `maxConcurrentMerges` 且 `mergeHandler.hasPendingMerges()`。在循环中拿 `getNextMerge`、提交任务，派发前的 `activeMerges.incrementAndGet` 包含已经排队尚未在 CPU 上的任务，而不只计算实际执行 loops；这种保护前提比回调式计数更强，可防止高速派发时只看已启动数而超配。没有新任务不应因空队列反复 sleep 轮询；冻结工具不应丢失已待命的当前队列。onDrained 直接回调与后注册双检应对的是排空和注册的边界，监听器必须幂等以适配可能重复发生的窄竞态。

### 12｜线程池自己空闲时在前驱里再派发，失败和强合并各有出口

`submitMergeTask` 将 `runMerge` 放到 MERGE线程，其 finally `decrementAndFireDrainListeners` 后再次 `executeMerge`，让刚完成的一槽有空时，最后由完成的任务拉下一份。如果 executor 创建任务时就抛异常，catch 调用 `mergeHandler.onMergeFailure(oneMerge)` 和失败清理，防止该份计数留在 active 状态。已经提交的任务在体内看到 isShutdown 会跳过；finally 仍减计数，不能把被中止任务命中的队列项永久计入占用。

`decrementAndFireDrainListeners` 递减 active，在 frozen、没有 active 与 pending、有监听者时，复制后清空并逐个执行回调，捕获单个异常但不能把计数处理丢失。`onDrained` 的现状是 active 与 pending 都为空来决定立刻回调或登记，注释明确在窄竞态下可能出现两回。`freeze` 阻止新的注册而不是立刻杀掉执行中的。`isFrozen` 还看索引层迁级状态，所以自己没调用 freeze 也可被层级迁移逻辑阻断。`forceMerge` 对线程名含 FORCE_MERGE 断言并按分片 `forceMergeLock` 串行，手动在 finally 减 active 和释放锁；`runMerge` 每条对正常采纳或失败清理有统一代码路径。

## 一次操作里数据怎么变

取一个只有普通合并的抽象单分片样本：假设 `max_thread_count=2`、`max_merge_count=5`。新段先由策略挑组，下面观察入口、状态和前台影响；量级只是用来解释相对关系，未宣称每个并发请求都能取得等的执行时间。

| 时点 | 状态的改动 | 前台或结果的关系 |
|---|---|---|
| T0 建议成立 | 合并在待安排视图，OnGoingMerge 与引擎回调计数尚无凭此自动增加 | 被选中不是已开始，访问者仍读旧生效段 |
| T1 前两份进入 doMerge | tracker 的当前数、onGoingMerges 与引擎回调数增至 2 | 未超过 5，不会仅由此触发普通写入限流 |
| T2 调度器允许更多份 | 超过专用线程的数量转给调用者协助或等候，达到执行回调的量继续升 | 不增加一个“第六线程”；需要合作约束，真实完成还可能受前序影响 |
| T3 第六份进入回调 | 大于 5，isThrottling 置真并 activateThrottling | 已经取到锁的普通写不会被取消，新的写申请锁可能等待；恢复入口按已写分支处理 |
| T4 一份退出 | afterMerge 减到 5 并检查上限，不小于，状态不撤销；同时完成自身统计清理 | 新写仍可能等候；快照可能暂时失配，不能强求集合、metrics、回调同时复位 |
| T5 退到四 | afterMerge 减到 4，触发撤销，请求计数归零才停写压 | 请求可以前进，还需父类按负载重估普通合并的遗留值，未承诺立即空线程 |
| T6 无 pending、满足 flush 余量 | 在 FLUSH executor 通道上安排 flush；否则别的大批可能只置标志等待提交 | 这一步骤发生在统计清理后，不代表在位任务立刻释放盘或立刻刷新 reader |

换到新数据格式调度器，T1 先增加的是 `activeMerges`，包括已经 submit 却尚未开始执行的项。最大活动数达到可派发边界时，`executeMerge` 不再递送，只有完成 finally 释放后再次调用；不清空既有 pending 就能冻结新注册。若把 max 临时改低，已有 active 比新 max 高是可能的，这时不是撤回所有正在跑的任务，而是等其自然退出后再按新边界补槽。这种按完成推进的做法与普通开关改变时待命中未完成的工作并存。

如果前后两者状态不同，要查哪条触发路径消费了释放信号。新引擎调度器在任务的 finally 里减少计数，在冻结且没有任何活跃或待处理任务后通知回调。父类正常完成能在协作请求之间唤醒等待，新引擎随后向前驱取下一项并在排空确认后通知监听者。判断库实现时，只需将每次回调的所属对象定清楚，不把二者两套数量混合读数。普通写入在 `EngineMergeScheduler` 的阈值下可能停在索引门，恢复路径有不同条件；因此诊断“请求慢”与“后台不产出”是两个可以交叉却不能相互替代的检查方向。前者的等待不是数据没到，后者的进度暂停也不是查询未换 reader，更不是提交点多出来一份。这样的观察边界面，对排查只看到合并数或只看到延迟时尤其重要。

## 关键取舍

**并发要有界，但并发额度不必然等于线程数。** 小线程池减少同时争 I/O 的大片数量和线程开销，超出部分让调用者协同有助于保持吞吐并形成等待。代价是更多请求可能带着合并作业协作或等待；严格约束的全局吞吐调整需要匹配磁盘能力和业务请求流。

**让压力传回索引，比失败一组合并更有用处。** 背压向写端施加等待，能为开中存在的大规模整理换空间；代价是调度不符时用户可见的写入延迟会随资源上升。引用计数与退出一侧低于阈值，保证解除不反向扰动，而通用、恢复、强制路径不能被简单视为全部同等接受写限流。

**普通的自动速率和手工强合并速率是两把尺子。** 前者根据触发频率和持续写入调节，保护常态；后者能按索引或集群给用户发起的昂贵操作指定速度，在低峰让长任务受控。两套独立的接入换来更精确控制，也需要更多诊断字段；`POSITIVE_INFINITY` 是配置表示而非测得的无穷吞吐。

## 边界与常见误解

- **并发到了线程上限不等于不能继续合并。** 普通 Lucene 调度允许调用者协同到另一个限额，专用线程数不等于总并发数。新引擎实现用 `activeMerges` 数派发，也包含提交后尚未开始的任务，两种跟踪口径要区分。
- **多次合并不是并发名额乘以一大块合并。** 一个 `MergeSpecification` 可能有多条请求，是否全被接纳要逐份看待；只算每组一条或拿策略名单的长度当实际执行量都不足。当前 active 记录扣着父类的完整调度账户，而非整批共用一个整数。
- **把压力阈值当突发停顿阈值是错的。** in-flight 超过 maxMergeCount，才调引擎背压；降到同值不释放，到低于才释放。对非恢复索引写操作是锁等待，不是无条件丢弃、改 seqNo 或把状态判失败；可被抓到的计量不能直接当每条写的额外等待时间。
- **打开 auto_throttle 不表示限流永不改变，关闭也不是所有最小流控消失。** 它控制父类普通合并的自适应写限速；独立强制速率、前台压力与统计读出各是另一处。并发升高、降低或刷新设置不会自动终止旧 I/O 和旧线程已发放的工作。
- **统计数对不上不等于有任务泄漏。** `onGoingMerges` 与 tracker 更新有独立先后时间，排空回调也会在竞争下被文档明确允许重入。更要看 finally 清理、是否 shutdown/关闭以及 drain 回调的幂等保护，而不能对一次瞬时差值预设事故。

## 源码落点

| 文件和符号 | 看什么 |
|---|---|
| `server/src/main/java/org/opensearch/index/MergeSchedulerConfig.java#validateMaxThreadAndMergeCount` | 两项并发关系，以及索引 / 节点强制限额选择 |
| `server/src/main/java/org/opensearch/indices/ClusterMergeSchedulerConfig.java#getClusterMaxThreadCountDefault` | 集群默认缓存和分发入口 |
| `server/src/main/java/org/opensearch/index/engine/OpenSearchConcurrentMergeScheduler.java#refreshConfig` | 统计与父类配置同步 |
| `server/src/main/java/org/opensearch/index/engine/InternalEngine.java#EngineMergeScheduler` | 在途计数、前台限流的触发与解除、后置 flush |
| `server/src/main/java/org/opensearch/index/engine/IndexingThrottler.java#acquireThrottle` | 写入等待所用锁 |
| `server/src/main/java/org/opensearch/index/engine/dataformat/merge/MergeScheduler.java#executeMerge` | 新数据格式子树中的有界派发、冻结排空和回调 |
| `server/src/main/java/org/opensearch/index/merge/MergeStatsTracker.java#toMergeStats` | 当前量、累计与暂停统计到导出结构 |

## 参考

- [Lucene `ConcurrentMergeScheduler` Java API](https://lucene.apache.org/core/core/org/apache/lucene/index/ConcurrentMergeScheduler.html)：与 OpenSearch 装配父类相关，按部署的 Lucene 版本来核对。
- [OpenSearch 索引设置](https://docs.opensearch.org/latest/install-and-configure/configuring-opensearch/index-settings/)：线程、合并数量、自动限速条目。
- [OpenSearch 仓库的 `InternalEngine`](https://github.com/opensearch-project/OpenSearch/blob/main/server/src/main/java/org/opensearch/index/engine/InternalEngine.java)：在途回调与写入压力如何组合。
- [Apache Lucene `ConcurrentMergeScheduler` 源码](https://github.com/apache/lucene/tree/main/lucene/core/src/java/org/apache/lucene/index)：可选读本版本父类的名额和自适应策略，避免将其与其它实现混同。

## 与主核 / AI 的关系

后台整理不该悄悄耗尽负责事务持久化和线上检索的资源。在主核里同样可只让一个限额 A 限制实际 worker，用另一量 B 表示启动之后压力和让路，再把紧张的请求推迟到写端并明确计数和释放条件。给 AI 的监测面板应该能区分选中、等执行、执行中、受节流等待和进入故障态，而不是只报告有多少合并历史。这样它才能定位拥堵来源，不把所有症状简化为“后台任务多、增加线程数”。
