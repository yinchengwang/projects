---
project: opensearch
feature: flush-trigger-conditions
title: Flush 的触发条件：translog 大小、空闲、间隔与合并后的自动提交
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, shouldPeriodicallyFlush, shouldPeriodicallyFlushAfterBigMerge, shouldFlushOnUncommittedSegmentBytes, flush]
  - path: server/src/main/java/org/opensearch/index/translog/InternalTranslogManager.java
    symbols: [InternalTranslogManager, shouldPeriodicallyFlush, getMinGenerationForSeqNo, sizeInBytesByMinGen]
  - path: server/src/main/java/org/opensearch/index/IndexSettings.java
    symbols: [INDEX_TRANSLOG_FLUSH_THRESHOLD_SIZE_SETTING, INDEX_PERIODIC_FLUSH_INTERVAL_SETTING, INDEX_FLUSH_AFTER_MERGE_THRESHOLD_SIZE_SETTING, getFlushThresholdSize, getPeriodicFlushInterval, getFlushAfterMergeThresholdSize]
  - path: server/src/main/java/org/opensearch/index/shard/IndexShard.java
    symbols: [IndexShard, AsyncShardFlushTask, flushOnIdle, startPeriodicFlushTask, updatePeriodicFlushTask, periodicFlushMetric]
  - path: server/src/main/java/org/opensearch/indices/IndexingMemoryController.java
    symbols: [IndexingMemoryController, flushOnIdle]
  - path: server/src/main/java/org/opensearch/index/translog/Translog.java
    symbols: [Translog, shouldFlush, getMinUnreferencedSeqNoInSegments, getMinGenerationForSeqNo]
---

# Flush 的触发条件：translog 大小、空闲、间隔与合并后的自动提交

## 先讲个场景

一个持续写入的索引，没人手动调 flush，translog 却不会无限涨下去——文件到了一定大小、分片闲下来、或者隔了一段时间，系统自己就做一次 flush，把内存状态固化成提交点并回收旧日志。这些"自动挡"由几个独立的触发条件共同支撑，它们分布在不同组件里：写入引擎判断 translog 大小是否过阈值，内存控制器发现分片一段时间没写就触发空闲 flush，分片持有一个按间隔跑的周期任务，合并完成后引擎置一个标志让下一次操作顺手 flush。每个条件解决不同的问题——大小阈值控制恢复代价，空闲 flush 让低流量索引也能固化，周期间隔给拉取式写入一个提交偏移的兜底，合并后 flush 回收大段占用的临时磁盘。这一页把这些触发条件逐个拆开，看它们怎么判定、在哪触发、彼此如何配合。

<figure class="wiki-viz" data-viz="os-flush-trigger-decision" data-kind="flow-chart" data-title="两个触发条件的判定细节"></figure>

## 一句话职责

在没有应用显式 flush 的情况下，按 translog 大小、分片空闲、周期间隔与合并后标志等条件自动触发 flush，把恢复代价与磁盘占用维持在可控范围。

## 机制是什么

自动 flush 不是一个统一的调度器，而是几条独立的触发路径汇聚到同一个 `InternalEngine.flush()`。理解这一点很重要：它们各自在不同时机、由不同线程调用，共享的只是最终的 flush 实现与它内部的四条件判断。

第一条是**大小阈值**。`InternalEngine.shouldPeriodicallyFlush()` 从 `lastCommittedSegmentInfos` 的 userData 读出上次提交的 local checkpoint，再调 `translogManager.shouldPeriodicallyFlush(localCheckpointOfLastCommit, flushThreshold)`。后者先问 `translog.shouldFlush()`（基类默认 false，远端实现可覆写），再算"从上次提交 checkpoint+1 开始的最小未引用 seqno"，据此找到最小引用代 `minReferencedTranslogGeneration`，用 `sizeInBytesByMinGen` 累加从这一代起的文件大小。小于 `flushThreshold` 就返回 false；超过则再判断"新提交的代是否更靠后"或"checkpoint 已追上 maxSeqNo"——这是防止 flush 完立刻又满足阈值陷入死循环。阈值来自 `IndexSettings.INDEX_TRANSLOG_FLUSH_THRESHOLD_SIZE_SETTING`，默认 512MB，最小值是"空 translog 头大小 + 1 字节"（约 56 字节），注释解释空 translog 占 55 字节，阈值低于它 flush 线程会陷入无限循环。

第二条是**空闲触发**。`IndexingMemoryController` 定期检查分片，若距上次写超过 `inactiveTimeNS` 就调 `IndexShard.flushOnIdle(inactiveTimeNS)`。它比较 `System.nanoTime() - engineOrNull.getLastWriteNanos()`，超过阈值且分片此前处于 active，就把 active 置 false，扔到 FLUSH 线程池执行 `flush(new FlushRequest().waitIfOngoing(false).force(false))`，并给 `periodicFlushMetric` 加一。这是"有写入时不动，安静下来才固化"的策略，适合低流量索引。

第三条是**周期间隔**。`IndexShard` 持有一个 `AsyncShardFlushTask`，由 `startPeriodicFlushTask()` 在建引擎时启动，`updatePeriodicFlushTask(boolean)` 随设置变化动态增删。间隔来自 `INDEX_PERIODIC_FLUSH_INTERVAL_SETTING`，默认 `-1`（禁用），但拉取式写入索引默认 10 分钟——注释说明这是为了保证 offset 被定期提交。任务的 `runInternal()` 用 `flushOrRollRunning.compareAndSet(false, true)` 防并发，调 `flush(new FlushRequest())` 后复位标志。

第四条是**合并后触发**。`InternalEngine.afterMerge()` 在合并完成后，若没有待处理合并且配置了立即 flush，就调 `flush()`；若合并字节数达到 `getFlushAfterMergeThresholdSize()`（默认 512MB），就置 `shouldPeriodicallyFlushAfterBigMerge=true`，让下一次空闲或写操作触发的 flush 一并做掉。源码注释解释这是为了避免在合并线程里 fork 新线程，而是"搭便车"到外部事件。

这几条路径最后都汇进 `flush(force, waitIfOngoing)`，而 flush 内部自己又检查四个条件（未提交变更、强制、周期阈值、checkpoint 陈旧）。也就是说，"触发条件"有两层：外层决定"何时调用 flush"，内层决定"这次调用是否真的写提交点"。两层都成立才会真正固化。

## 数据结构长什么样

### 阈值设置的默认值与边界

`INDEX_TRANSLOG_FLUSH_THRESHOLD_SIZE_SETTING` 默认 512MB、动态可改、索引级。它的最小值是 `Translog.DEFAULT_HEADER_SIZE_IN_BYTES + 1` 字节，注释写明空 translog 占 55 字节（即 header 大小），阈值必须高于它，否则 flush 后 `shouldPeriodicallyFlush` 仍为真，flush 线程无限循环。这个看似苛刻的下界是"阈值型机制必须能自我失效"的具体体现——flush 完必须让条件变假，否则机制失控。

`INDEX_PERIODIC_FLUSH_INTERVAL_SETTING` 默认 `TimeValue.MINUS_ONE`（-1，禁用），最小值也是 -1，动态且索引级。它的默认值是函数：若索引配置了拉取式写入来源（`INGESTION_SOURCE_TYPE_SETTING` 非 NONE），默认 10 分钟，否则 -1。这体现了对"拉取式摄入 offset 需要定期提交"的特殊照顾。

`INDEX_FLUSH_AFTER_MERGE_THRESHOLD_SIZE_SETTING` 默认 512MB，下界 0（表示合并后总是 flush），上界 `Long.MAX_VALUE`（表示从不 flush）。三个取值语义清晰，运维可以按索引调。

### shouldPeriodicallyFlush 的两段判定

`InternalTranslogManager.shouldPeriodicallyFlush` 分两段。第一段：`translog.shouldFlush()` 让 translog 实现自己决定（基类返回 false，远端存储实现可覆写）。第二段是大小计算：从 `localCheckpointOfLastCommit + 1` 找最小未引用 seqno，找到对应最小代，累加该代起的文件字节数。超过阈值后不是直接返回 true，而是再判断 `minReferencedTranslogGeneration < translogGenerationOfNewCommit || processedCheckpoint == maxSeqNo`——前者表示新提交会指向更靠后的代（能腾出旧日志），后者表示已处理到最大 seqno（新提交必然指向新代）。这个二次判断是防止"flush 后 translog 仍超阈值"的死循环。

### 三个状态标志

引擎里有两个布尔开关配合触发：`shouldPeriodicallyFlushAfterBigMerge`（`AtomicBoolean`，大合并后置 true，提交后清零）与 `shouldFlushOnUncommittedSegmentBytes()`（远端存储场景按未提交段字节数判定）。前者让"合并后 flush"延迟到下一次自然事件，后者给远端分片按段大小而非 translog 大小触发 flush 的路径。分片侧还有 `flushOrRollRunning`（`AtomicBoolean`）保证周期任务不会与别的 flush/roll 并发。

### 周期任务的生命周期

`AsyncShardFlushTask` 继承 `AbstractAsyncTask`，构造时传 interval 并 `rescheduleIfNecessary()`。`mustReschedule()` 要求分片未 CLOSED、索引状态 OPEN、interval > 0——三者缺一就停。`runInternal()` 用 CAS 拿执行权，跑完复位。`updatePeriodicFlushTask(boolean engineAvailable)` 在 `periodicFlushMutex` 同步块里对账：interval ≤ 0 就关掉现有任务；interval > 0 且无任务就建（仅当引擎可用）；interval > 0 且 interval 变了就重排。设置是动态的，所以这段代码既在建引擎时跑，也在每次设置变更时跑。

### 防并发的两个标志

分片侧有 `flushOrRollRunning` 与 `periodicFlushTask` 两道护栏。前者是 `AtomicBoolean`，周期任务的 `runInternal()` 用它做 CAS，保证同一时刻只有一个 flush 或轮转在跑——因为大小阈值、空闲、周期、合并后四条路径可能同时想触发。后者是任务句柄，`updatePeriodicFlushTask` 在设置变更或分片关闭时把它 close 掉并置 null。两道护栏一个管"这一次要不要执行"，一个管"这个任务还该不该存在"，分工清晰。

### 周期计数的可观测性

`periodicFlushMetric` 是一个 `CounterMetric`，由空闲 flush、周期任务与部分合并路径在成功后 `inc()`。`flushStats()` 把它作为 `periodic` 字段暴露出来，与 `total`、`totalTimeInMillis` 一起进入节点统计与 `_cat`。运维能据此区分"主动 flush 了多少次"与"其中自动触发了多少次"——这是判断阈值设置是否合理的重要依据：若 periodic 计数异常高，说明 translog 频繁触达阈值，可能需要调大 `flush_threshold_size` 或检查写入模式。

<figure class="wiki-viz" data-viz="os-flush-trigger-size-curve" data-kind="curve-plot" data-title="日志大小随时间增长到阈值"></figure>

## 怎么实现的

### 大小阈值的完整判定链

写入引擎的 `shouldPeriodicallyFlush()` 先检查两个快捷条件：大合并标志为真、或远端未提交段字节超阈值，任一成立直接返回 true。否则读上次提交的 local checkpoint，把阈值 `getFlushThresholdSize().getBytes()` 一起传给 `translogManager.shouldPeriodicallyFlush`。后者先问 translog 自己（`translog.shouldFlush()`，基类默认 false），再走大小计算。这条链把"引擎层的特殊标志"与"translog 层的大小统计"串起来，让不同来源的触发理由汇入同一个布尔结果。

### 为什么按"最小引用代"算大小

`sizeInBytesByMinGen(minReferencedTranslogGeneration)` 不是算整个 translog 目录，而是从"仍被段引用的最小代"开始累加。因为比它更小的代理论上都能删，计入它们会夸大未提交量。这个起点由 `getMinUnreferencedSeqNoInSegments(localCheckpointOfLastCommit + 1)` 算出——上次提交 checkpoint 之后的最小未引用 seqno，再 `getMinGenerationForSeqNo` 找到对应代。这样统计的是"真正无法靠提交释放的那部分日志"，与恢复代价直接相关。

### 超过阈值后的二次确认

超过阈值不直接 flush，还要确认 `minReferencedTranslogGeneration < translogGenerationOfNewCommit || processedCheckpoint == maxSeqNo`。第一个条件判断新提交是否指向更靠后的代——若新提交仍指向旧代，flush 不会腾出任何日志，条件应继续保持；第二个条件处理边界：若 checkpoint 已追上 maxSeqNo，新提交必然指向新代。源码注释用大段解释：flushing 的目的是减小未提交 translog，但 flush 后未提交大小不一定真的降到阈值以下；只有"新提交指向更后代"这个变化才能保证条件翻转，否则会无限 flush。这是阈值型机制自我失效的精妙处理。

### 空闲触发的执行路径

`IndexingMemoryController` 是内存管理的总控，它定期检查各分片的活跃度。分片空闲超过阈值时 `flushOnIdle` 被调用：先看引擎的非空与上次写时间，再 `active.getAndSet(false)` 只在从 active 翻到 inactive 的那一次触发（避免重复 flush），然后把 flush 任务扔进 FLUSH 线程池。任务里 `waitIfOngoing(false).force(false)`——不等待正在进行的 flush、不强制，意味着若此刻有别的 flush 在跑，这次就跳过。这种"尽力而为"的语义适合空闲场景：没人等它，跳过也无妨。

### 周期间隔的动态调度

`AsyncShardFlushTask` 由 `updatePeriodicFlushTask` 管理。设置变更时，`IndexShard` 调这个方法，它在同步块里对账三种情况：关任务（interval ≤ 0）、建任务（interval > 0 且无任务）、重排（interval > 0 且值变了）。`mustReschedule()` 保证只在分片 OPEN 且引擎可用时跑。`runInternal()` 的 CAS 防并发，跑完 `periodicFlushMetric.inc()` 记数。这套生命周期让运维改 `index.periodic_flush_interval` 能立即生效，无需重启分片。

### 合并后 flush 的搭便车策略

`afterMerge` 里有两个分支。若 `getTotalBytesSize() == 0`（空合并）且没有待处理合并，直接在 FLUSH 线程池调 `flush()`。若合并字节数达到 `getFlushAfterMergeThresholdSize()`，只置 `shouldPeriodicallyFlushAfterBigMerge=true`，不做实际 flush——注释写明"我们可以 fork 线程立刻做，但尽量少 fork，搭便车到外部事件"。这个标志在 `InternalEngine.shouldPeriodicallyFlush()` 开头被检查（为真直接返回 true），并在 `commitIndexWriter` 提交后清零。于是下一次空闲 flush、周期 flush 或写操作触发的 flush 会顺手把大合并后的段提交掉，回收临时磁盘占用。

### 远端存储的特殊路径

`shouldFlushOnUncommittedSegmentBytes()` 服务远端存储分片。它读 `uncommittedSegmentBytes`（由远端段上传路径在 segments sync 后更新），比较 `current.bytes >= current.flushThresholdBytes`，并要求 `current.committedInfosGeneration == committedInfos.getGeneration()`——阈值与字节数都带提交代快照，若期间发生了提交，代不匹配就拒绝旧值，避免刚 flush 完立刻又被旧统计触发。`updateUncommittedSegmentBytes` 的注释解释：阈值也随值一起快照，这样引擎不需要对"索引设置与集群 fallback 如何解析"发表意见，设置变更从下一次成功的 segments sync 起生效。

### 触发条件的汇聚

四条路径最后都走 `flush()`，但方式不同：大小阈值通过写入后的 `afterWriteOperation()` 检查 `shouldPeriodicallyFlush()` 后触发；空闲与周期通过线程池任务调；合并后置标志等下一次自然事件。汇聚点的 `flush()` 内部还有自己的四条件判断（未提交变更、强制、周期阈值、checkpoint 陈旧），所以外层触发不等于内层一定写。比如周期任务跑了，但索引没有未提交变更、checkpoint 也不陈旧，内层判断全假，flush 空转返回。两层过滤让自动 flush 既及时又不过度。

<figure class="wiki-viz" data-viz="os-flush-trigger-timeline" data-kind="timeline-gantt" data-title="自动 flush 与写入的交错"></figure>

## 一次操作里数据怎么变

跟踪一个索引的自动 flush 生命周期。索引刚建，translog 在 translog-3，上次提交点是 `segments_5` 这样的提交点文件（名字里的数字是生成号，每次提交递增），checkpoint=800。

写入持续进行，translog-3 从 100MB 涨到 400MB。每次写后引擎会检查 `shouldPeriodicallyFlush()`：读上次提交 checkpoint=800，算最小未引用 seqno 与最小引用代，`sizeInBytesByMinGen` 得到 400MB，小于 512MB 阈值，返回 false。不 flush。

写入继续，translog 到 520MB。此时 `sizeInBytesByMinGen` 超过阈值，进入二次确认：`minReferencedTranslogGeneration` 是 3，`translogGenerationOfNewCommit` 用 `processedCheckpoint+1` 算出来是 4（因为写入已经轮转过一代），3 < 4 成立，返回 true。写入后的 `afterWriteOperation()` 据此触发 flush：`force=false`，轮转当前代、写新提交点（生成号递增）、回收旧日志。flush 完再检查 `shouldPeriodicallyFlush()`：最小引用代现在是 4，从 4 起的文件只有 20MB，远低于阈值，返回 false——条件成功翻转，没有陷入死循环。

后来写入停下来。假设索引配了空闲 flush，`IndexingMemoryController` 发现距上次写超过 inactiveTimeNS，调 `flushOnIdle`。分片的 active 从 true 翻到 false，扔一个 flush 任务到线程池。任务调 `flush(waitIfOngoing=false, force=false)`，内层判断：没有未提交变更、checkpoint 不陈旧、translog 只有 20MB——四条件全假，flush 空转返回。这是正常的：空闲触发只是"试着固化一次"，没必要就不写。

再看周期间隔。若这个索引是拉取式摄入，`INDEX_PERIODIC_FLUSH_INTERVAL_SETTING` 默认 10 分钟，`AsyncShardFlushTask` 每 10 分钟跑一次 `flush(new FlushRequest())`。它的 `runInternal()` 先 CAS `flushOrRollRunning`，拿到执行权才 flush。假设 10 分钟内 translog 又涨到 300MB（没到 512MB），周期任务这次调 flush 时内层判断：有未提交变更（300MB 的文档还没提交），第一个条件成立，于是真的写提交点——这正是周期间隔的价值：即使大小没到阈值，也保证 offset 定期被提交，不会无限延迟。

最后看合并后。一次大合并产生 600MB 的段，`afterMerge` 看到 `getTotalBytesSize() >= getFlushAfterMergeThresholdSize()`（512MB），置 `shouldPeriodicallyFlushAfterBigMerge=true`，不立即 flush。下一次写入触发 `shouldPeriodicallyFlush()` 时，开头这个标志为真，直接返回 true，flush 执行，`commitIndexWriter` 提交新段后把标志清零。合并产生的临时磁盘空间随之可回收——整个过程没有在合并线程里 fork 新线程，只是延迟到下一次自然事件。

作为收尾对照，看远端存储分片。假设它是拉取式摄入，未提交段字节被 `updateUncommittedSegmentBytes` 更新到 600MB，阈值也带提交代快照一起记为 512MB/gen-9。`shouldFlushOnUncommittedSegmentBytes()` 比较 600 ≥ 512 且快照代仍等于当前 `lastCommittedSegmentInfos.getGeneration()`（仍是 9），返回 true——`shouldPeriodicallyFlush()` 开头直接触发。若在统计与判断之间恰好有别的提交把代推到 10，代不匹配，这个统计值被拒绝，不会误触发。这条路径证明：同一套"带代快照、提交即失效"的手法既用在未提交字节统计上，也用在阈值判定上，避免刚 flush 完又被旧统计重复触发。

## 关键取舍

第一组取舍是"大小阈值 vs 周期间隔"。大小阈值按数据量触发，恢复代价可控但对低流量索引可能很久不触发；周期间隔按时间触发，保证有上限的延迟，但可能在没有多少数据时也写一次提交点。两者互补：大小阈值服务高吞吐索引，周期间隔（尤其拉取式索引的 10 分钟默认）服务需要定期提交 offset 的场景。

第二组取舍是"立即 flush vs 延迟搭便车"。合并后若字节数大，源码选择在下一个外部事件再 flush，而不是立刻 fork 线程。代价是临时磁盘多占一会儿，收益是少一次线程创建与调度，且避免在合并线程栈上触发可能被引擎捕获吞掉的异常。

第三组取舍是"严格阈值 vs 二次确认"。超过大小阈值不直接 flush，而是确认新提交是否指向更后代。多一次判断换来的关键是"flush 后条件必然翻转"，避免阈值型机制陷入无限循环。这与"空 translog 55 字节所以阈值必须 > 55"的下界是同一条设计原则的两面。

第四组取舍是"触发即执行 vs 两层过滤"。外层触发条件（大小、空闲、周期、合并）只决定"调不调 flush"，内层四条件才决定"写不写提交点"。这层间接性让空闲触发、周期触发这类"尽力而为"的路径不会制造无意义的提交点，同时保留强制路径的确定性。

## 边界与常见误解

- **以为自动 flush 只有一个调度器**：不是。大小阈值在写入路径、空闲在 `IndexingMemoryController`、周期在 `AsyncShardFlushTask`、合并后在 `afterMerge` 标志，四条独立路径汇聚到同一个 `flush()`。

- **以为周期 flush 默认开启**：默认关闭（-1）。只有拉取式摄入索引默认 10 分钟。普通索引要靠大小阈值或空闲/合并触发。

- **以为 translog 一到 512MB 就无条件 flush**：不是。超过阈值后还要二次确认新提交指向更后代或 checkpoint 追上 maxSeqNo，否则不触发，防止死循环。

- **以为空闲 flush 每次都会写提交点**：不会。`flushOnIdle` 只在 active 从 true 翻 false 那一次扔任务，且内层四条件不成立时空转返回。

- **以为合并后立刻 flush**：只有空合并（0 字节）且无待处理合并时才立刻调；大合并只置标志，等下一次自然事件。

- **以为周期任务改设置要重启分片**：不用。`INDEX_PERIODIC_FLUSH_INTERVAL_SETTING` 是动态的，`updatePeriodicFlushTask` 在建引擎和每次变更时都对账，立即生效。

- **以为远端分片按 translog 大小触发**：不全是。`shouldFlushOnUncommittedSegmentBytes()` 让远端分片按"未被提交点引用的本地段字节数"触发，且字节与阈值都带提交代快照——提交一代即失效，避免刚 flush 完重复触发。

## 源码落点

- `server/src/main/java/org/opensearch/index/engine/InternalEngine.java`：`shouldPeriodicallyFlush` 的两段判定、大合并标志、`shouldFlushOnUncommittedSegmentBytes`。
- `server/src/main/java/org/opensearch/index/translog/InternalTranslogManager.java`：`shouldPeriodicallyFlush` 的大小统计与二次确认。
- `server/src/main/java/org/opensearch/index/IndexSettings.java`：三个阈值设置及其默认值与边界。
- `server/src/main/java/org/opensearch/index/shard/IndexShard.java`：`AsyncShardFlushTask`、`flushOnIdle`、`updatePeriodicFlushTask` 的调度。
- `server/src/main/java/org/opensearch/indices/IndexingMemoryController.java`：空闲检测入口。
- `server/src/main/java/org/opensearch/index/translog/Translog.java`：`shouldFlush` 的可覆写钩子与最小引用代计算。

## 参考

- [OpenSearch 官方文档：Translog 与 flush 设置](https://docs.opensearch.org/latest/indexing/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)
- [Apache Lucene：IndexWriter 提交与合并](https://lucene.apache.org/core/)

## 与主核 / AI 的关系

自动 flush 的触发条件体现了"阈值型机制必须能自我失效"这条普适工程原则，与主核 `engine/db/` 的 WAL 检查点触发形成对照。主核按脏页比例与 WAL 段大小触发检查点，OpenSearch 按 translog 大小、空闲时间、周期间隔与合并后标志触发 flush——触发源更多，是因为它的"脏状态"分散在内存 buffer、translog、段文件与远端上传路径四处。`shouldPeriodicallyFlush` 的二次确认（新提交必须指向更后代）与"空 translog 55 字节所以阈值要更高"的下界，都是为了让"达到阈值就做"的机制做完之后条件变假——这在任何带阈值触发的系统里都值得借鉴。对 AI 向量检索来说，自动 flush 决定了向量段何时从内存与 translog 固化进可持久化快照：高吞吐灌库靠大小阈值控制恢复代价，低流量索引靠空闲 flush 兜底，拉取式向量摄入靠周期间隔保证 offset 提交。理解这几条路径，才能回答"为什么我的向量写进去了、重启后却要重新索引"——可能是阈值没到、空闲没触发、周期关闭，而数据仍在 translog 里等一次 flush。
