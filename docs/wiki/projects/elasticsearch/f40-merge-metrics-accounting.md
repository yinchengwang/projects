---
project: elasticsearch
feature: merge-metrics-accounting
title: Merge 的统计指标：任务账本、遥测计数与统计拍的读法
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/engine/MergeTracking.java
    symbols: [MergeTracking, mergeStarted, mergeFinished, stats, onGoingMerges, totalMergesSizeInBytes, currentMergesSizeInBytes]
  - path: server/src/main/java/org/elasticsearch/index/engine/MergeMetrics.java
    symbols: [MergeMetrics, markMergeMetrics, incrementQueuedMergeBytes, moveQueuedMergeBytesToRunning, decrementRunningMergeBytes, onFailure, onAborted, registerLongAsyncGauge]
  - path: server/src/main/java/org/elasticsearch/index/engine/ThreadPoolMergeScheduler.java
    symbols: [MergeTask, run, getNewSegmentSize, doMerge, mergeTaskDone, mergeTaskFinishedRunning]
  - path: server/src/main/java/org/elasticsearch/index/merge/MergeStats.java
    symbols: [MergeStats, add, addTotals, getTotalSizeInBytes, getTotalNumDocs, getTotalStoppedTimeInMillis]
  - path: server/src/main/java/org/elasticsearch/node/NodeConstruction.java
    symbols: [new MergeMetrics]
  - path: server/src/main/java/org/elasticsearch/indices/IndicesService.java
    symbols: [stats, statsByShard, OldShardsStats, beforeIndexShardClosed]
  - path: server/src/main/java/org/elasticsearch/indices/NodeIndicesStats.java
    symbols: [NodeIndicesStats, stats, statsByIndex]
---

# Merge 的统计指标：任务账本、遥测计数与统计拍的读法

## 先讲个场景

写入持续进行，refresh 与 flush 不断产生小段，后台把文档搬进较大的段。只看索引文件总量，很难判断业务写入为何让磁盘持续繁忙：每次合并既要重新编码输入段，也要写出一个结果段，新增文档并不等于全部改写工作。运维要看这段时间完成的任务数、输入与产出字节以及停顿时间，同时能按分片或节点取得统计。Elasticsearch 在合并生命周期内向相应计数器上报，查询时再读出数值。要读懂它，先分清调度账本、遥测输出和请求聚合出来的视图，再核对各自统计了哪些字节。

一天下午，运维合并指标里的新段输出进度一直不动，磁盘却又在持续繁忙。这可能是任务已经写出字节却还没到成功埋点，也可能是入队正在发生，或输出计数用于另一分片。只看一个数得不到结论，要把输入和输出、当前和累计、节点与分片放在一起比较，并用采样时间确定窗口。计数也不说明哪份段需要抢救，但它能帮助解释哪些工作已经清楚入账。

<figure class="wiki-viz" data-viz="es-mm-pipeline-relate" data-kind="graph-relate" data-title="从合并任务到三类读取结果"></figure>

## 一句话职责

Merge 指标记录把后台合并的工作量转成任务、文档、字节和耗时累计，并在入队、运行、结束或失败时更新观测值，帮助运维识别写放大与合并延迟。

## 机制是什么

### 同一进程中的两套账

`MergeTracking` 挂在每个合并调度器上，保存当前任务、累计任务次数和总耗时，也保存文档与输入字节两类计数。`stats()` 把这些值装进 `MergeStats`，再汇总到节点、索引或分片的统计响应。它由调度器创建，随调度器存在，不按每次查询新建计数器。

`MergeMetrics` 是另一套基于 `MeterRegistry` 的计量器。节点构造时只创建一个实例并注入索引服务、引擎和调度器，用 counter、histogram 或由 `AtomicLong` 提供当前值的异步 gauge 输出。在请求中看到的指标与某次 HTTP 的响应大小无关；在 `stats()` 中看到的是调度器当时的快照，两个视图语义接近却不等于同一种接口。

### 输入与产出提供不同的读法

`MergeMetrics.markMergeMetrics` 记录两种逻辑尺寸：`currentMerge.totalBytesSize()` 是本次输入段的总大小，`mergedSegmentSize` 是从合并结果取得的输出段大小。两者相差明显时，足以提示输入重复读取或写放大调查。业务写量、flush 写出、正在合并的段字节，以及最终索引占盘不是同一个指标，其比值也不是物理设备放大倍数。

`totalBytesSize` 在 `MergeTracking.mergeStarted` 时用于累加输入段大小，文档数也同时累加；`mergeFinished` 再把这份输入从 current 移到累计区。它统计参与合并的输入，不是这段时间所有被重复写的中间副本，也不是处理器时间估算。同时有多个合并，current 是各任务的项相加。

### 埋点在生命周期上而不是在日志解析上

调度器把 `mergeMetrics` 注入合并任务对象。排队时由调度器累加候选段字节，运行迁移时扣对应的排队估算内存、增加运行 gauge；任务结束时在 `finally` 中清当前字节并触发下一次检查。成功埋点在结束内层 `finally`，异常和显式中止另有分支。因此指标是否有新累计取决于实际收集位置，而不是磁盘上出现了一个合并文件。硬崩溃后的调度任务也不会由另一节点的 gauge 代表。

## 数据结构长什么样

### MergeTracking：累计、当前和在途集合

`MergeTracking` 的字段按生命周期分三组。`MeanMetric totalMerges` 同时保留累计任务次数与总耗时；`totalMergesNumDocs`、`totalMergesSizeInBytes` 是累计工作量。`currentMerges`、`currentMergesNumDocs`、`currentMergesSizeInBytes` 表示正在进行的对应值。`totalMergeStoppedTime` 和 `totalMergeThrottledTime` 分离两种等待。`onGoingMerges` 是可并发访问的集合，`readOnlyOnGoingMerges` 给调用者不可变视图，避免外部直接改集合。

开始和结束都对应同一个 `OnGoingMerge`。调度账本包括当前文档数、停止与暂停时间，以及速率来源；方法的 `stats()` 把各值写成响应对象。两个对象走同一条生命周期，分别适应统计响应与时间序列存储。

### MergeMetrics：仪器类型与持有者

`LongCounter` 用于累计总量，例如 `es.merge.segments.size` 和 `es.merge.segments.merged.size`，单位注明为 bytes。`es.merge.time` 注册为 `LongHistogram`，由 `MergeMetrics` 持有，录入时间以秒为单位。`es.merge.docs.total` 是文档累计 counter。failure、abort 与 blobstore 暂态故障各自使用独立 counter。

`queuedMergeSizeInBytes`、`runningMergeSizeInBytes`、`queuedEstimatedMergeMemoryInBytes` 是 `AtomicLong`。注册的 `registerLongAsyncGauge` 接收它们的方法引用，采集方取值时得到当前值；后者由估算器提供，是 memory，不是同名合计数。读与写作用于同一余额，但 gauge 会随加减回落，不能当成历史累计。

### MergeStats：快照不是滚动窗口

`MergeStats` 的 total、totalTimeInMillis、totalNumDocs、totalSizeInBytes 与 current 同名前缀的会累加；停止和节流时间以毫秒累计，`totalBytesPerSecAutoThrottle` 另存速率和，最后序列化为 `merges` 对象。`add(...)` 把传进来的值累加到累计区，并把每秒 MB 乘以 1024 × 1024 转成字节速率；`addTotals(...)` 只合计累计区而不把当前值重复相加。`add(MergeStats)` 则按层级承接 current 和 totals。关闭过程因此可为历史留账，而不把在途状态当已经完成的作业。

### 读方的层级与标签粒度

`IndicesService.stats` 在对应 Flag 下先放入关闭分片保存的 `OldShardsStats`，再创建 `NodeIndicesStats` 并遍历当前分片；`statsByIndex`、`statsByShard` 持有中间结果，最终响应可选层级。普通字节 counter 没有在 `markMergeMetrics` 的累加处传索引标签；错误累加有 `ES_INDEX_MODE` 与 `ERROR_TYPE`，中止有索引模式，不能再想象它们自动附带未传入的索引名。

### 遥测单位与可求和条件

数值要有可解释的尺度：任务数是次，文档数是文档，输入与输出为字节，运行时间录入为秒，聚合响应保留毫秒字段。SUCCESS COUNT 和单个任务的成功状态是不同对象；`MergeStats` 的数字可以在某次响应由调度账本聚合，却不替代调度器自己的在途集合。把相同类型的节点层数值求和前，还须知道请求是否包含分片子视图，不能同时把总项和分项相加当成两份工作。各项 label 也不能靠对象名字猜测，要回初始化与上报处找出传入的模式、异常类型等归因信息。

## 怎么实现的

### 一、节点级实例与分片挂接

`NodeConstruction` 由 telemetry provider 取得 registry 后 `new MergeMetrics(...)`，构造 `IndicesService` 时作为组件注入，引擎配置再把实例传进调度器。多个分片共同发布到该节点计量器，并非每分片一个独立 registry 进程。由调度器回调更新的原子余额同样接收来自不同分片的变更，读出的节点量不等价于某个调度器的在跑数。

### 二、合并入队先记入队列

`ThreadPoolMergeScheduler.newMergeTask` 返回一个合并任务后，`incrementQueuedMergeBytes` 加输入的 `getTotalBytesSize()` 与估算内存，不是加输出段预估值。运行前再经 `moveQueuedMergeBytesToRunning` 扣回对应排队两项，并将这份输入加到 running。提交可能立即返回失败并中止，因此 gauge 尚有余额并不证明成功。若调度器已记录悲剧事件，内部 `tragedy` 非空，则跳过新任务的入队累加，走中止路径。

### 三、任务启动和结束使用同一个余额

`MergeTask.run` 的开始段调 `moveQueuedMergeBytesToRunning`。成功完成时，`getNewSegmentSize` 取得结果段大小：正式统计由 `SizeTrackingOneMerge.mergeFinished` 捕获，在提交回调里以 `OptionalLong` 保存，无值时退回估算。`markMergeMetrics` 同时上调输入、输出和文档 counter，并记录 `tookMillis / 1000` 的秒数。失败和显式中止没有走这条成功埋点，不能从刚才的排队值推断它已成功写出。

### 四、运行末尾收尾的计数

`mergeTaskDone` 最终调用 `decrementRunningMergeBytes`，只减 `getTotalBytesSize()`，因为 running gauge 添加的就是段总字节。估算内存在向运行迁移时已经扣掉；调度器完成后会重新检查节流和后续任务。`getQueuedMergeSizeInBytes`、`getRunningMergeSizeInBytes` 是普通 getter，只能读到不同瞬间的变化。一个分片入队、另一个分片同时转跑时，先后两个读数未必构成同一时刻的守恒关系。

### 五、延迟与字节一起被登记

`MergeTracking.mergeFinished` 把 `OnGoingMerge` 从集合移除，从当前计数递减任务输入量，再加进累计，`totalMerges.inc(tookMS)` 记耗时，暂停时长从 `OneMergeProgress` 读出。传入耗时来自 `System.nanoTime()` 差值的换算，是整个任务经过的时间，不是 CPU 时间。成功和正常错误收尾都有这层跟踪，但只有成功路径同时写输出和成功工作量 counter，这一点要与 tracker 是否清当前数分开。

### 六、统计响应按累加域合并

`MergeStats.add` 把调度器读出的累计和当前任务放进相应区，`addTotals` 供节点级或旧分片追加历史但不加 current。时间字段在不同层级累计，速率累加前处理饱和：输入之一等于 `Long.MAX_VALUE` 就取饱和值而非回绕。`stats()` 从 `meanMetric.count()` 取次数、`sum()` 取耗时。关闭回调里的 `beforeIndexShardClosed` 把分片最后一次累计结果收入 `OldShardsStats`，给同一节点上的统计保账，丢弃分片对象不会扣走曾经发生的历史。

### 七、失败和 blobstore 的单独标注

`ThreadPoolMergeScheduler.doMerge` 处理 `MergeAbortedException` 与失败。非中止异常走 `onFailure(indexMode, t)`，失败计数增一，并比对异常本身、因果链和被抑制异常；若归因到 blob store 客户端，额外增一个 transient 计数。异常收口在 `handleMergeException(t)` 后的提前返回前设置 `oneMerge.setAborted()`；返回点是成功还是捕获异常决定是否执行 `isAborted()` 检查，没有捕获异常的执行路径才可能走这一检查。`onFailure` 不把自己设置的标志再必然记成 abort。

### 八、计数与错误原因的粒度不同

失败 metric 的单次累计在 `onFailure` 调用处完成，附索引模式与错误类型，错误分类依赖异常因果链。`MergeTracking` 没有这两项属性，不能用当前任务和累计总量之差还原失败次数，因为还在运行也会造成差。读故障断点应看 telemetry 的 failure、abort 和错误属性，不能用请求成功率替它。

### 九、聚集的请求在哪里读

`IndicesService.stats` 先按请求的 `Flag` 合并旧分片账，再走 `statsByShard`。它枚举索引服务和活跃 shard 生成 `IndexShardStats`，`NodeIndicesStats` 再遍历构造节点和集合视图。这里不是全盘文件加总，最终是否带分片视图也受参数影响。要按时间序列查询成功合并累计输入应读 `es.merge.segments.size`，不能把请求统计里的 `total_size` 直接当它的别名。

### 十、统计要怎样用于判断写放大

把新增文档量作为参照，可在同一窗口比较 flush 写出、成功合并输入和结果。只看输入大不能断言异常：合并同时会压缩编码并去掉被删除文档。若两项写量持续偏高而业务量固定，再结合合并策略、更新删除、重复参与合并的段与缓存等调查。累计是节点进程内的值，递增后的总量不是瞬时速率；比较变化应对相同的累计取窗内差分，不能跨两个不同进程实例直接求速率。

### 十一、聚合数的口径要由单位核对

`markMergeMetrics` 把 `tookMillis / 1000` 的整数除法结果传给 `LongHistogram`，不足一秒的任务录成零秒，不是精确毫秒的浮点直方图。`MergeStats` 的 `total_time_in_millis` 保留毫秒域，`total_stopped_time_in_millis` 来自跟踪器另算的暂停时间。两者可按同一合并核对，但不该预期字段和精度一致。

<figure class="wiki-viz" data-viz="es-mm-metrics-layout" data-kind="struct-layout" data-title="MergeTracking 与 MergeMetrics 的字段分区"></figure>

## 一次操作里数据怎么变

假设三小段成功合并，期间没有其他合并。表内 I 是输入字节总和，O 是结果段字节，M 是估算内存，均是教学小例，不是代码常量。

| 步骤 | 排队段字节和内存 | 运行段字节 | 累计成功工作 | 读到的结果 |
|---|---|---|---|---|
| 尚未排队 | 0，0 | 0 | 前值保留 | 当前值不变 |
| 已入队，未运行 | 加 I，加估算内存 M | 0 | 不变 | 排队 gauge 上升 |
| 真正开始运行 | 减 I、M | 加 I | 不变 | 运行 gauge 上升 |
| 新段写到这里但尚未完成 | 不随字节进度变化 | I | 不变 | current 跟踪仍只计一次输入 |
| 成功收尾 | 不变 | 减 I | 加次数 1、输入 I、输出 O、文档增量 | 各项累计分别提升 |
| 状态可采得 | 已减 M | 0 | 前次成功已入账 | 当前和累计分开看 |

<figure class="wiki-viz" data-viz="es-mm-bytes-curve" data-kind="curve-plot" data-title="累计字节的阶梯与差分窗口"></figure>

图中阶梯是累计量变化的示意，连接采样点的斜线不代表事件前一直线性增长。写文件时可能已经有字节落盘，但逻辑输入与输出累计要到成功埋点才增，当前输入余额则在开始运行时增加。忙窗口能否看出增量取决于采样是否跨过这些事件；前后两点相减得到的是窗内成功增量，而非物理写入量。

### 窗口的判定与统计的交换代价

比如窗口开始时已有合并运行，结束时它仍未结束。排队数减、运行数增，但成功累计未增长，不能说工作没有推进；如果最早和最后的采样都还没到启动点，连 gauge 也没变。要看一个周期内完成多少，应在成功计数上做差，并用窗口长度和任务数解释均值。当前值反映采样时还有哪些任务，成功的输入和输出只在实际记录时增长。异常收尾和显式中止走单独的报告路径，不能靠总数台阶与在途数硬猜。

另外，读取 `MergeStats` 是当时一种视图，聚合后的累计总量并不随程序重开从磁盘接续；直接遥测和这一响应的精度、单位也可能不同。它们共同服务于理解工作，而不是生成一份可恢复的精确事务审计。若两个视图不一致，先对照每种计数的底层方法、发布点与观测时间，再判断其中哪个系统少收了一次样本。让观测层保留定义，比强行使两组显示值看似一致更有用。

## 关键取舍

### 任务账本与遥测 registry 分开

任务账本处理当前数、停顿与请求聚合，遥测侧处理输出、直方图和错误属性。两者分别演化，稍有相似的字段也要回源码比较。代价是有重复的口径与单位转换，收益是统计响应能按分片或节点取得，时间序列系统也能用原始 counter 计算速率。

### 输入字节和输出字节并行记录

只记新段大小会隐藏重读旧内容的开销，只记输入又看不到压缩和清理对结果的影响。并行记录便于观察代价与收益，但这两个数是逻辑规模，不是物理 IO 的精确计量，也不能单独用于预测磁盘容量。

### 异步 gauge 读当前而非复制一致帧

原子 gauge 方便采集到最新值，但各项之间没有冻结拍。`MergeStats` 给出带层级的当次快照，适合交叉核对。若比率要求多个字段严格一致，应定义相同的统计范围与观察方式，不能硬凑两个异步值，宣称它们必定同刻和为零。

### 累计可解释历史，但重开清零

内存计数器不是永久磁盘审计账。它降低查询和持久化代价，而节点重启前后的累计失去连续性。运维按节点实例及窗口差分使用这些值，不把请求响应当成永久保存的合并历史。

## 边界与常见误解

**“`total_size` 就是这段时间所有磁盘写字节？”** 不是。它是 `MergeTracking` 录的参与输入段字节。合并确实造成物理复制，但文件压缩、写缓存、预分配、失败重试和中间文件不属于同一加总关系；也不能直接和系统调用字节互换。

**“`es.merge.failure.total` 和成功次数相加就是入队数？”** 不是。失败计数只覆盖起点后出现异常的路径，显式中止另有 counter；入队后还可能排队或成功但计数阶段不同。没有读取 synchronous snapshot 就无法计算结果确实零余额。

**“每秒 MB 的那一行和原始字节 counter 应永远相等？”** 每组用途和单位不同。公开 stats 里 `total_auto_throttle` 把单位换算成字节速率并沿聚合层级累加；它不是同时间窗里每台机器实际吞吐的物理和。注册的字节累计值也不能靠名字认定独有 `index` 标签。

**“失败率只需累计除以总数？”** 需确定相同索引和时间窗，并分清失败、暂态 blobstore 与 abort 的计数定义；聚合一条指标时取 rate，不能把最终值除以任务运行全部时间当作瞬时概率。

**“只有节点离线才有统计被读坏？”** 并非。多任务并发开始和结束、排队的上下变化已就让不同 gauge 非同一刻。数据每天有异常迹象，应先确认时间窗和 unit 语义，再用 `MergeStats` 的请求快照辅助，必要时查看日志中真实耗时，避免将不同分辨率的两个数字拼成结论。

## 源码落点

| 源码路径 | 符号或字段 | 读取意图 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/engine/MergeTracking.java` | `mergeStarted`、`mergeFinished`、`stats` | 在当前集合、累计输入、停顿与完成任务之间转移 |
| `server/src/main/java/org/elasticsearch/index/engine/MergeMetrics.java` | `markMergeMetrics`、`registerLongAsyncGauge`、`onFailure` | 遥测累计、动态值和失败属性 |
| `server/src/main/java/org/elasticsearch/index/engine/ThreadPoolMergeScheduler.java` | `run`、`getNewSegmentSize`、`mergeTaskDone` | 开始、结束和失败路径对账 |
| `server/src/main/java/org/elasticsearch/index/merge/MergeStats.java` | `add`、`addTotals`、`toXContent` | 请求层聚合计法与字段名 |
| `server/src/main/java/org/elasticsearch/indices/IndicesService.java` | `stats`、`OldShardsStats` | 节点响应把活跃分片和旧分片相加 |
| `server/src/main/java/org/elasticsearch/node/NodeConstruction.java` | `new MergeMetrics` | 每节点实例与传递入口 |

## 参考

- [Elasticsearch 源码](https://github.com/elastic/elasticsearch)：`MergeTracking`、`MergeMetrics` 和 `MergeStats` 是本页事实依据。
- [Lucene IndexWriter](https://lucene.apache.org/core/10_4_0/core/org/apache/lucene/index/IndexWriter.html)：合并临时占用、文件差异与持久化是外部依赖的边界。

## 与主核 / AI 的关系

主核把逻辑工作量和物理 IO 分开记，避免把合并改写当成异常持久化写。监控也不该把 worker、current、累计和分片字段混成同一个数。AI 排障先定时间窗，检查输入、输出和工作增长关系，再查错误分支与策略；从日志解释成功后台工作时要对照 `MergeMetrics` 的单位与标签，不从估算值补造吞吐。计数器归属明确的阶段，跨层字段选一种定义，观测目标是解释工作，而不是伪造依赖库没有提供的精度。
