---
project: flink
feature: result-partition-type
title: ResultPartitionType 的批流分区语义
page_type: feature
schema_version: 2
refs:
  - path: flink-runtime/src/main/java/org/apache/flink/runtime/io/network/partition/ResultPartitionType.java
    symbols: [BLOCKING, BLOCKING_PERSISTENT, PIPELINED, PIPELINED_BOUNDED, PIPELINED_APPROXIMATE, HYBRID_FULL, HYBRID_SELECTIVE, mustBePipelinedConsumed, canBePipelinedConsumed, isReleaseByScheduler, isReleaseByUpstream, isReconsumable, isBounded, isPersistent, supportCompression]
  - path: flink-runtime/src/main/java/org/apache/flink/streaming/api/graph/StreamingJobGraphGenerator.java
    symbols: [getResultPartitionType, determineUndefinedResultPartitionType, checkBufferTimeout, isPersistentIntermediateDataset, isPartitionTypeCanBeReuse, allHybridOrSameReconsumablePartitionType]
  - path: flink-runtime/src/main/java/org/apache/flink/runtime/io/network/partition/ResultPartitionFactory.java
    symbols: [create, isOverdraftBufferNeeded]
  - path: flink-runtime/src/main/java/org/apache/flink/runtime/executiongraph/IntermediateResultPartition.java
    symbols: [markFinished, resetForNewExecution, hasDataAllProduced, getResultType]
  - path: flink-runtime/src/main/java/org/apache/flink/runtime/executiongraph/failover/SchedulingPipelinedRegionComputeUtil.java
    symbols: [getMustBePipelinedConsumedResults, mustBePipelinedConsumed]
  - path: flink-runtime/src/main/java/org/apache/flink/runtime/io/network/partition/JobMasterPartitionTrackerImpl.java
    symbols: [startTrackingPartition, isReleaseByScheduler]
---

# ResultPartitionType 的批流分区语义

## 先讲个场景

同一段逻辑，换一种输入形态，Flink 的调度方式会完全变样。

你写了个作业，从文件里读一批数据，算完写回另一个文件。无界版本的同类作业则从消息队列里源源不断地读，算完往下游推，永远不说结束。你在 Web 界面上看任务的部署图，会发现两者长得不一样：批作业的任务像接力赛，上游这一棒跑完、把结果落盘，下游才上场；流作业的任务则像流水线，上游还在推数，下游已经在算。

再往细处问，问题会变成三个：

第一，下游到底什么时候能开始读？是必须等上游全部写完，还是上游写一点它就能读一点？如果上游中途失败重启，已写下的那部分结果还能不能被下游重新读一遍，还是必须连上游一起重跑？

第二，这个中间结果归谁管？什么时候释放？是上游消费完了自己顺手清掉，还是要等调度器统一回收？如果先不管，下游改了主意不读了，这份数据会不会永远占着磁盘？

第三，同样号称「流水线」，有的类型缓冲有上限，有的没有上限，差在哪？为什么批作业里还留着一种「写完了还能重复读」的混合类型？它和纯批的阻塞类型到底差在哪一条上？

这一页只回答一件事：`ResultPartitionType` 这个枚举里的七个值，各自在「能不能边产边消」「能不能重复消费」「缓冲有没有上限」「最后由谁释放」这四个维度上是什么取向。答案全部写在一个构造函数的五个参数里，读懂那一行初始化代码，这一页剩下的内容就只是把每条取向落到具体的判定点上：谁在编译期选类型、谁在工厂里按类型造实现、谁在调度期按类型划区、谁在运行期按类型收尾。

## 一句话职责

`ResultPartitionType` 是 Flink 中间结果分区（跨算子链的 `ResultPartition`）的类型契约，七个枚举值 `BLOCKING`、`BLOCKING_PERSISTENT`、`PIPELINED`、`PIPELINED_BOUNDED`、`PIPELINED_APPROXIMATE`、`HYBRID_FULL`、`HYBRID_SELECTIVE` 共用一个五参数构造函数，参数是可重消费标记、缓冲有界标记、持久标记、消费约束枚举与释放方枚举，类型逻辑则全部收敛为无状态的布尔谓词 group：`mustBePipelinedConsumed` 与 `canBePipelinedConsumed` 回答消费时机，`isReleaseByScheduler` 与 `isReleaseByUpstream` 回答释放方，`isReconsumable`、`isBounded`、`isPersistent` 回答复用与持久，`supportCompression` 回答编码层能力，所有调度与运行逻辑都不直接比较枚举值、而是调用这组谓词，于是批与流的差别被压进类型表本身，编译期 `getResultPartitionType` 按交换模式查表、工厂按类型造实现类、调度按消费约束划「流水线区」、跟踪与释放按释放方分工。

## 机制是什么

### 它解决什么

一个问题：**两个跨链算子之间，那份中间结果以什么节奏被生产、被消费、被释放。**

先看不选型的代价。跨链意味着两个算子分属不同任务，中间必然要落一次网络缓冲或落盘。如果所有边都用同一种分区类型，系统必须为全部边选同一个节奏：要么全都边产边消——批作业上游还没写完，下游已经启动，白占资源；要么全都写完再消——流作业被改成一波一波的批，下游饿死。更麻烦的是失败恢复：边产边消的一份结果如果只能读一次，上游任务失败就必须连下游一起回滚重算；而写完后可重复读的结果则可以只重启下游。

所以 `ResultPartitionType` 的设计是把这四件事拆开取值，让七个类型去覆盖生产里真实出现的组合，而不是用一个「流/批」二分开关硬套全部场景。

### 它不解决什么

四条边界：

- **不决定这条边选哪个类型。** 选型在编译期由 `StreamingJobGraphGenerator.getResultPartitionType` 按 `StreamEdge` 的交换模式决定，`UNDEFINED` 交换模式由 `determineUndefinedResultPartitionType` 二次判定。枚举本身只是类型表，不含选择算法。
- **不决定数据怎么放。** 是 `PipelinedSubpartition`、`PipelinedApproximateSubpartition`、排序合并实现还是分层存储实现，由 `ResultPartitionFactory.create` 按类型分发，枚举只提供类型标签。
- **不负责记账。** 谁跟踪已注册的分区、谁在失败时发释放通知，那是调度侧跟踪器和执行侧清理代码的事，它们只是用 `isReleaseByScheduler` 或 `isReleaseByUpstream` 来做布尔过滤。
- **不记运行时状态。** 「数据是否全部产完」是 `IntermediateResultPartition` 的 `dataAllProduced` 字段在管，类型枚举只是被它在 `markFinished` 等方法开头查一次，用于拒绝非法调用。

### 上下游是谁

- **上游是编译期选型。** `StreamingJobGraphGenerator` 在把非链边包成 `NonChainedOutput` 时，为每条边算出一个 `ResultPartitionType` 存进输出对象，后续 `connect` 里还要用它做 `checkBufferTimeout` 校验。
- **下游是工厂与调度。** 任务部署到运行时，`ResultPartitionFactory.create` 收到类型后挑实现类；调度器划流水线区时用 `mustBePipelinedConsumed` 把「必须同时在线」的边两端并进同一区；跟踪器用 `isReleaseByScheduler` 决定要不要登记。

<figure class="wiki-viz" data-viz="flink-partition-matrix" data-kind="matrix-grid" data-title="七个分区类型在五个维度上的取值：可重消费、有界缓冲、持久、消费约束与释放方，逐格标对错"></figure>

## 数据结构长什么样

### 七个枚举值与五个字段

`ResultPartitionType` 只有五个字段，构造参数与字段一一对应，声明顺序就是注释顺序：

| 字段 | 类型 | 含义 |
|---|---|---|
| `isReconsumable` | `boolean` | 能否被多个下游重复消费 |
| `isBounded` | `boolean` | 是否用受限的本地缓冲池 |
| `isPersistent` | `boolean` | 消费后是否不自动释放 |
| `consumingConstraint` | `ConsumingConstraint` | 消费时机：必须等、可以边产边消、必须边产边消 |
| `releaseBy` | `ReleaseBy` | 释放方：调度器或上游 |

七行初始化把每个类型的取向钉死，读这一张表就等于读完整个枚举的全部信息量：

| 类型 | 可重消费 | 有界缓冲 | 持久 | 消费约束 | 释放方 |
|---|---|---|---|---|---|
| `BLOCKING` | 真 | 假 | 假 | `BLOCKING` | `SCHEDULER` |
| `BLOCKING_PERSISTENT` | 真 | 假 | 真 | `BLOCKING` | `SCHEDULER` |
| `PIPELINED` | 假 | 假 | 假 | `MUST_BE_PIPELINED` | `UPSTREAM` |
| `PIPELINED_BOUNDED` | 假 | 真 | 假 | `MUST_BE_PIPELINED` | `UPSTREAM` |
| `PIPELINED_APPROXIMATE` | 假 | 真 | 假 | `CAN_BE_PIPELINED` | `UPSTREAM` |
| `HYBRID_FULL` | 真 | 假 | 假 | `CAN_BE_PIPELINED` | `SCHEDULER` |
| `HYBRID_SELECTIVE` | 假 | 假 | 假 | `CAN_BE_PIPELINED` | `SCHEDULER` |

`ConsumingConstraint` 只有三个值，源码注释写得很短：`BLOCKING` 表示上游先完成再消费，`CAN_BE_PIPELINED` 表示下游可在上游运行时消费，`MUST_BE_PIPELINED` 表示下游必须在上游运行时消费。注意「可以」与「必须」的区别：前者是许可，后者是强制。`ReleaseBy` 只有 `UPSTREAM` 与 `SCHEDULER` 两个值，注释里坦承这是过渡方案，等到统一释放逻辑的工单关闭就移除，所以读代码时不要把这个枚举当成永久架构。

还有一条容易看漏：所有谓词都是纯函数，没有一个读运行时字段。`mustBePipelinedConsumed` 只看约束枚举，`isReconsumable` 只返回布尔字段。枚举实例没有可变状态，所以同一个类型值在编译期的选型代码、在工厂的分发代码、在调度器的划区代码里被读了无数次，答案永远一致。

### 消费约束与释放方是两组独立枚举

把上表按列拆开看，会发现消费约束与释放方完全独立组合，这正是这份类型表能用七个值覆盖场景的原因。

按释放方分两组：`SCHEDULER` 组是 `BLOCKING`、`BLOCKING_PERSISTENT`、`HYBRID_FULL`、`HYBRID_SELECTIVE`，四者的共同点是产完之后结果还要活一段时间——短则等下游读完，长则等调度器决定不再需要——所以释放的决定权在调度器手里，上游任务自己不删。`UPSTREAM` 组是三个流水线类型，产消同生同死，消费完即弃，释放跟随上游自己的生命周期。

按消费约束分三组：约束为 `BLOCKING` 的只有两个阻塞类型；约束为 `CAN_BE_PIPELINED` 的是近似流水线类型和两个混合类型，它们允许下游在上游运行时就开始读，但不要求同生共死；约束为 `MUST_BE_PIPELINED` 的是标准流水线与有界流水线，下游必须在上游运行时就开始消费，慢一步这份结果就过期了。

两个维度的交叉点上没有特殊值：比如没有任何类型是「必须流水线消费但由调度器释放」。这种空缺不是遗漏，而是因为「必须同时在线」时调度器根本没有时间介入释放，两个任务同进同出，上游顺手释放即可。

<figure class="wiki-viz" data-viz="flink-pipelined-bounded-diff" data-kind="state-diff" data-title="PIPELINED 与 PIPELINED_BOUNDED 的字段差异：只有有界标记不同，其余四项逐项相同"></figure>

## 怎么实现的

### 编译期选型：`getResultPartitionType` 的五路分发

选型的入口是 `StreamingJobGraphGenerator.getResultPartitionType`，它是一个五路开关，按 `StreamEdge.getExchangeMode` 返回类型：交换模式为流水线时返回 `PIPELINED_BOUNDED`，为批量时返回 `BLOCKING`，为混合全量时返回 `HYBRID_FULL`，为混合选择时返回 `HYBRID_SELECTIVE`，为未定义时转入 `determineUndefinedResultPartitionType` 二次判定，不认识的模式直接抛 `UnsupportedOperationException`。

这里有个细节值得点名：显式流水线交换模式落到的是有界变体，而不是裸的 `PIPELINED`。裸流水线类型在枚举注释里被描述为「可以保留任意多在途数据」，而选型路径统一给它加了本地缓冲上限。也就是说正常编译出来的流水线边永远是有界的；裸的 `PIPELINED` 值主要靠其他调用方和测试直接指定。把这个默认收紧的意图写进代码，比让每个用户自己在配置里选更稳妥：无界缓冲在长作业里会吃掉堆外缓冲池并拖慢检查点屏障的推进。

选型结果随 `NonChainedOutput` 一起被保存，`connect` 在连边时把类型写进 `JobEdge`，至此编译期选型结束。注意 `connect` 在连边之前先调用 `checkBufferTimeout`，缓冲超时只在 `canBePipelinedConsumed` 为真时才允许，阻塞类型若带了非禁用的缓冲超时会直接抛 `UnsupportedOperationException`——阻塞边根本不存在「攒多久再发」的语义，攒批的开关不该挂在它上面。

### 未定义交换模式的二次判定

`determineUndefinedResultPartitionType` 是选型里最长的一段。它先查上游节点的属性：如果 `isNoOutputUntilEndOfInput` 为真，说明这个算子在输入结束前不产出任何东西，边产边消在语义上不成立，于是直接返回 `BLOCKING`，并把缓冲超时拨到禁用的哨兵值。这条前置判断排在全局开关之前，意思是「算子行为」优先于「全局偏好」——全局说全走流水线也改不了这个算子必须等输入结束的事实。

前置判断没命中，就按全局交换模式的七个分支查表：全阻塞返回 `BLOCKING`；转发边流水线时，转发分区器返回 `PIPELINED_BOUNDED`、其他分区器返回 `BLOCKING`；点对点边流水线时，`isPointwise` 为真返回 `PIPELINED_BOUNDED`、否则 `BLOCKING`；全流水线返回 `PIPELINED_BOUNDED`；全近似流水线返回 `PIPELINED_APPROXIMATE`；全混合全量与全混合选择分别返回两个混合类型；默认分支抛 `RuntimeException`。

这一段把「转发」「点对点」这类拓扑信息也用上了：转发边上游第几号产的就该给下游第几号，边产边消不改变位置映射，所以可以流水线化；全对全边则天然要等齐，所以被留在阻塞侧。同一个 `UNDEFINED` 交换模式，最终落点可以是流水线、有界流水线、近似流水线、阻塞、混合全量或混合选择六种结果中的任何一种，读选型代码时千万不要把「未定义」当成「流水线」的同义词。

### 持久数据集与复用输出的覆写

选型有两处后置覆写，发生在 `createOrReuseOutput` 的外层循环里。

第一处是持久化覆写。`isPersistentIntermediateDataset` 检查类型是否为两个阻塞类型之一、且边上带有要求产出的中间数据集标识；两个条件都满足时，类型被覆写为 `BLOCKING_PERSISTENT`，数据集标识换成边上要求产出的那个。也就是说「持久」不是选型时直接选的，而是先选成阻塞、再由边的持久化要求把类型从 `BLOCKING` 升到 `BLOCKING_PERSISTENT`。升完之后，唯一多了的字段是持久标记，这份结果在被消费后不会自动释放，只能等显式的外部调用删掉。

第二处是混合广播覆写。若类型是混合类型且分区器是广播型、当前类型又是选择型混合，就把类型改成全量混合，日志里写明这是为了支持广播优化、显著降低洗牌写入成本。广播意味着每个下游都要全量数据，选择型混合那条「只在下游真正需要时才保留全量」的优化在这里失效，不如直接全量写盘。这个覆写只认广播分区器，其他形状的边不进这条路。

复用判定本身只看两个谓词。`isPartitionTypeCanBeReuse` 在类型可重消费或是混合类型时才允许找现成输出，`allHybridOrSameReconsumablePartitionType` 进一步要求：两个类型要么同为可重消费且枚举相同，要么同为混合类型。两条判据保证同一份输出被多个下游复用时，下游读到的语义不变——可重消费保底读多次不坏，混合类型则允许在选择型与全量型之间由复用逻辑再做一次升级。

### 工厂分发：类型决定实现类

运行期造分区走 `ResultPartitionFactory.create`。它先做两件前置处理：若类型支持压缩且批洗牌压缩开关打开，就造一个缓冲压缩器；若分层存储工厂存在且类型是 `BLOCKING`，打一条警告日志后把类型替换成 `HYBRID_FULL`，因为开了分层存储后阻塞型的落盘方式不再合适。

然后是三路分发。流水线三类型进第一路，造 `PipelinedResultPartition`，子分区按类型选实现：近似流水线类型用 `PipelinedApproximateSubpartition`，其余用 `PipelinedSubpartition`。两个阻塞类型进第二路：子分区数达到排序洗牌下限时造 `SortMergeResultPartition`，否则造 `BoundedBlockingResultPartition` 并走 `initializeBoundedBlockingPartitions` 逐个建子分区。两个混合类型进第三路，委托给分层工厂的 `createTieredResultPartition`，全部参数从调用方原样透传。没有第四路，认不出的类型直接抛 `IllegalArgumentException`。

透传细节里藏着一行容易误读的代码：`isOverdraftBufferNeeded` 的实现只认标准流水线与有界流水线两个类型，近似流水线不在其列。也就是说近似类型虽然也是流水线大家族，缓冲供给上却不走透支通道。这个例外在两个地方的注释里都有解释，理由是阻塞洗牌的缓冲池上限已经够用、混合洗牌的缓冲池本就不设上限，透支只对前两类流水线分区有意义。

两个实现类各自有类型自检。`PipelinedResultPartition` 的内部校验只接受流水线三类型，`BoundedBlockingResultPartition` 的内部校验只接受两个阻塞类型，构造时把工厂传进来的类型喂给 `checkResultPartitionType`，类型与实现对不上当场抛错。于是「类型选错」不会变成运行时静默写错数据，而是在任务启动的第一秒就暴露。

<figure class="wiki-viz" data-viz="flink-partition-gate" data-kind="flow-chart" data-title="从交换模式到类型的选型门禁：五路分发、未定义二次判定与缓冲超时校验各拦一道"></figure>

### 运行期门禁：`markFinished` 与流水线区计算

类型表里最要紧的两个谓词在运行期有三个硬门禁。

第一个门禁在 `IntermediateResultPartition.markFinished`。这个方法开头连续两道断言：若类型 `mustBePipelinedConsumed` 为真，直接抛 `IllegalStateException`——必须流水线消费的分区根本不存在「全部产完」这个状态，它在产完之前就被消费完了；若 `dataAllProduced` 已经为真，再调一次也抛同一个异常，因为一轮执行里「全部产完」只能发生一次。两道断言都通过，才把标记置真并通知消费组。重置时 `resetForNewExecution` 反过来查：如果类型不可流水线消费且上次已全部产完，就把消费组标记回未完成，再清掉缓存与可释放组。两个门禁合起来保证：阻塞族分区在重执行时必须重新产数，流水线族分区在标记完成这件事上根本走不到。

第二个门禁在调度区的计算。`SchedulingPipelinedRegionComputeUtil.getMustBePipelinedConsumedResults` 按消费组遍历分区，只要类型 `mustBePipelinedConsumed` 为真就收集进来，注释写明同一消费组内的类型必然相同，所以遇到第一个非必须类型就直接跳出整组。区之间的边计算里，产出端是必须流水线类型的边被直接跳过、不生成区间边，效果是这条边的两端不会被拆进不同区——反正是必须同时在线，调度上本就是一个整体。

第三个门禁在跟踪与释放。`JobMasterPartitionTrackerImpl.startTrackingPartition` 的第一件事就是查 `isReleaseByScheduler`：为假直接返回，注释直说非调度器释放的分区不需要显式释放调用。换句话说，流水线组根本不进跟踪表；只有调度器组会被登记，等待调度器在判定不再需要时才发释放。执行侧的清理与之对称，按 `isReleaseByUpstream` 过滤要回收的分区 id 再发释放通知。一个查调度器组、一个查上游组，刚好把两组释放方分开处理，中间结果不会出现「两边都删」或「两边都不删」。

## 一次操作里数据怎么变

拿四条边走一遍选型与运行期门禁，假设边一是消息队列源头后的转发边，边二是批文件读出的全对全边，边三是要求持久产出的阻塞边，边四是带广播分区的混合边：

| 步 | 判定对象 | 读到的值 | 结论 |
|---|---|---|---|
| 0 | 边一的交换模式 | `PIPELINED` | 走显式流水线支，选 `PIPELINED_BOUNDED` |
| 1 | 边一的缓冲超时校验 | `canBePipelinedConsumed` 为真 | 放行，连边完成 |
| 2 | 边二的交换模式 | `UNDEFINED` 且上游不满足结束前无输出 | 进二次判定，按全局模式选型 |
| 3 | 二次判定的全局分支 | 全对全边命中阻塞支 | 选 `BLOCKING` |
| 4 | 边三的持久性检查 | 阻塞类型且带产出标识 | 覆写为 `BLOCKING_PERSISTENT`，换数据集标识 |
| 5 | 边四的广播覆写 | 混合选择加广播分区器 | 覆写为 `HYBRID_FULL`，打优化日志 |
| 6 | 边一进工厂 | 类型为有界流水线 | 造 `PipelinedResultPartition`，子分区用普通流水线实现 |
| 7 | 边二进工厂 | 类型为阻塞 | 子分区数达下限造排序合并实现，否则造有界阻塞实现 |
| 8 | 边四进工厂 | 类型为混合全量 | 委托分层工厂造实现 |
| 9 | 流水线区计算 | 边一的类型必须流水线消费 | 两端同区，不生成区间边 |
| 10 | 边二产完 | 调用 `markFinished` | 类型不为必须流水线且未标记过，放行置真 |
| 11 | 边一试图标记完成 | 类型为必须流水线 | 抛 `IllegalStateException`，调用方改走正常结束路径 |
| 12 | 跟踪注册 | 边四为调度器释放组 | 登记跟踪；边一为上游释放组，直接返回不登记 |
| 13 | 失败重执行 | 边二重置 | 不可流水线且曾产完，消费组回标记未完成 |

四点值得留意。

**第一，选型与覆写是两段式的。** 边三和边四的最终类型都不是选型当场决定的，而是选完之后看边上的附加要求再改一格。读日志定位问题时要把两段连起来看，只看选型结果会漏掉持久化与广播这两处改写。

**第二，同一个「流水线」有三档宽严。** 显式流水线交换模式落到有界变体，全局全近似模式落到近似变体，而裸的无界流水线只在直接指定类型的路径上出现。三档的消费约束依次是必须、可以、必须，缓冲有界性也不同。把它们混为一谈是读这份类型表最常见的错误。

**第三，门禁分布在三个不同的类里复查同一谓词。** `mustBePipelinedConsumed` 同时被 `IntermediateResultPartition` 的完成标记、调度区的区间计算和选型后的校验读到。谓词本身只有一行，重要的是三处调用方用的是同一把尺子，不会出现选型时认为可以流水线、调度时却拆了区这种自相矛盾。

**第四，释放方决定了要不要进跟踪表。** 边一在注册时被直接跳过，不是出错，而是设计：上游组分区随上游任务消亡，调度器不需要、也不应该去跟踪它。调试分区泄漏时先看类型属于哪组，再判断该查跟踪表还是查上游任务的清理路径。

## 关键取舍

### 取舍一：消费时机用三档枚举、不用两个布尔

代价是**类型表里多出一行近似流水线**。如果只用「必须等」和「必须同时」两个布尔，表达不了「可以边产边消、失败后允许下游重连、但不保证精确一次」这档语义，于是多出一个 `CAN_BE_PIPELINED` 档和一个 `PIPELINED_APPROXIMATE` 类型，工厂还要为它多造一种子分区实现。

换成两档会怎样：近似流水线那条本地恢复路径只能退回严格流水线，任务失败即整区重算，省下的代码远抵不上重算成本。**用多一档枚举换掉一条完整的恢复路径**，是这张类型表最典型的取舍：枚举值是廉价的，为它多写一类实现却能回收整段重算开销时，这笔交易值得做。

### 取舍二：释放方把决定权推给调度器或上游、不用引用计数

代价是**释放时机不够精确**。调度器组分区在下游读完之后还要等调度器判定不再需要才删，中间占着盘；上游组分区则在上游任务结束时一并清理，没有「下游先读完」的中间态，源码注释也坦承这个枚举是过渡方案。

换成引用计数会怎样：每个下游的消费进度都要回写计数，计数本身要跨进程同步，慢尾任务会把释放拖住；更麻烦的是任务失败重启时计数与真实持有对不齐。**用「按类型分工、各自一刀切」换掉「精确记账」**，在分区量级下这笔账是划算的——磁盘能省的那点空间，不值得引入一整套分布式计数协议。

### 取舍三：显式流水线默认绑有界缓冲、退路留给配置

代价是**裸无界流水线在正常编译路径上几乎不可达**。显式流水线交换模式直接落在有界变体上，用户想用无界只能绕开正常选型。这意味着批作业的洗牌等场景如果需要无界吞吐，要么走阻塞族、要么接受有界缓冲的背压。

这样设计的原因注释已经写明：固定上限的本地缓冲池能防住无界数据把全部网络缓冲吃光，也能避免检查点屏障被在途数据长时间堵住；反过来批作业没有屏障，本来应该无限缓冲，但它走的是阻塞与混合族，不经这条选型支。**用「默认有界、例外不走正门」换掉「每个作业自己在缓冲上限上试错」**，是把默认值的服务对象从编译器的方便换成运行时稳定。

### 取舍四：混合类型拆成全量与选择两档、不用一个开关

代价是**类型表与工厂分发都要多维护一档**。`HYBRID_FULL` 与 `HYBRID_SELECTIVE` 的差别只有可重消费一个字段，工厂却要对两档分别校验、分别决定要不要保留全量数据，复用判定也得把「都是混合类型」单列一条放行。

换成一档混合会怎样：要么全量保留、写入成本恒高，要么选择保留、失败恢复时可能丢数据。把这一个字段提成两个类型，是在编译期就把「这条边允不允许重消费」写死，让后面的复用与恢复逻辑只读谓词、不用再回头问配置。**用类型表的一行换掉调用方的一次配置协商**，这也是整个枚举的设计哲学：能提前钉进类型表的，就不要留给运行时猜。

## 边界与常见误解

**误解一：以为不带后缀的流水线类型是选型默认落点。** 显式流水线交换模式选的是 `PIPELINED_BOUNDED`，全局全流水线模式选的也是有界变体。裸 `PIPELINED` 只在直接指定类型的路径上出现，它注释里的「不设上限」在常规作业里根本触发不到。

**误解二：以为类型带 `Bounded` 前缀就等于缓冲有界标记为真。** 反过来：两个阻塞类型的有界标记都是假，它们实现类的名字里虽然带界，但那说的是落盘界限，不是网络缓冲池上限。有界标记为真的只有 `PIPELINED_BOUNDED` 与 `PIPELINED_APPROXIMATE`。读字段时看初始化参数，别看类名猜。

**误解三：以为可以流水线消费就等于必须流水线消费。** `canBePipelinedConsumed` 为真包含 `MUST_BE_PIPELINED` 与 `CAN_BE_PIPELINED` 两组，`mustBePipelinedConsumed` 只认组别为必须的那一组。近似流水线与两个混合类型都属于可、非必须：它们允许下游提前开始读，但调度上不会被强制同区。缓冲超时校验 uses 前者，调度划区 uses 后者，两处不能互换。

**误解四：以为选型选完类型就定了。** 后置覆写至少有两处：持久化要求把阻塞升成持久阻塞，广播加混合选择升成混合全量。任务执行图里看到的类型是覆写后的结果，和选型当场的返回值可能不同。

**误解五：以为所有分区都要进跟踪表等调度器释放。** 跟踪注册第一行查的就是释放方：上游组直接返回、不登记。只有调度器组才等待显式释放调用。排查分区残留时先分清组别，查错了地方会误判成泄漏。

**误解六：以为给必须流水线分区调完成标记是无害的空操作。** 它直接抛 `IllegalStateException`。这类分区不存在全部产完的状态，标记完成是阻塞族的收尾协议，流水线族走的是另一条结束路径，混调用要在启动期就炸、不能留到运行中。

**误解七：以为混合类型的两个值只是名字不同、行为一致。** 差别就在可重消费字段：全量可重复读、选择不可。失败时选全量不用重跑上游，选选择型则必须整段重算。广播边还会把选择型直接覆写为全量，就是为了这条差别。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `flink-runtime/.../io/network/partition/ResultPartitionType.java` | `BLOCKING` / `BLOCKING_PERSISTENT` | 阻塞两档：先产后消，调度器释放 |
| 同上 | `PIPELINED` / `PIPELINED_BOUNDED` / `PIPELINED_APPROXIMATE` | 流水线三档：必须、可、近似重连 |
| 同上 | `HYBRID_FULL` / `HYBRID_SELECTIVE` | 混合两档：可重消费与否 |
| 同上 | `mustBePipelinedConsumed` / `canBePipelinedConsumed` | 消费时机谓词 |
| 同上 | `isReleaseByScheduler` / `isReleaseByUpstream` | 释放方谓词 |
| 同上 | `isReconsumable` / `isBounded` / `isPersistent` / `supportCompression` | 复用、有界、持久与压缩能力谓词 |
| `flink-runtime/.../streaming/api/graph/StreamingJobGraphGenerator.java` | `getResultPartitionType` | 五路选型分发 |
| 同上 | `determineUndefinedResultPartitionType` | 未定义交换模式的二次判定 |
| 同上 | `checkBufferTimeout` | 缓冲超时门禁 |
| 同上 | `isPersistentIntermediateDataset` | 持久化覆写判据 |
| 同上 | `isPartitionTypeCanBeReuse` / `allHybridOrSameReconsumablePartitionType` | 输出复用判据 |
| `flink-runtime/.../io/network/partition/ResultPartitionFactory.java` | `create` | 按类型造实现类的三路分发 |
| 同上 | `isOverdraftBufferNeeded` | 透支缓冲的适用类型 |
| `flink-runtime/.../executiongraph/IntermediateResultPartition.java` | `markFinished` | 必须流水线分区的完成标记门禁 |
| 同上 | `resetForNewExecution` / `hasDataAllProduced` | 重执行重置与状态查询 |
| `flink-runtime/.../executiongraph/failover/SchedulingPipelinedRegionComputeUtil.java` | `getMustBePipelinedConsumedResults` | 按消费组收集必须流水线分区 |
| `flink-runtime/.../io/network/partition/JobMasterPartitionTrackerImpl.java` | `startTrackingPartition` | 按释放方决定是否登记跟踪 |

## 参考

- [Apache Flink 官方仓库](https://github.com/apache/flink)：本文所有符号的出处。`ResultPartitionType` 位于 `flink-runtime` 的 `org.apache.flink.runtime.io.network.partition` 包，选型逻辑在 `org.apache.flink.streaming.api.graph.StreamingJobGraphGenerator`，分区工厂与跟踪器同在网络分区包下。
- [Flink 官方文档：Execution Configuration](https://nightlies.apache.org/flink/flink-docs-stable/docs/deployment/config/)：批洗牌压缩与网络缓冲相关的配置项，本文压缩能力与缓冲上限两条取舍的配置出处。
- [Flink 官方文档：Savepoints](https://nightlies.apache.org/flink/flink-docs-stable/docs/ops/state/savepoints/)：阻塞分区在恢复路径上的可重读语义，以及持久分区只能由显式调用清理的官方表述。

## 与主核 / AI 的关系

主核里也有「中间结果以什么节奏被生产与消费」的同型问题：向量写入的攒批、索引构建的分片落盘、快照的临时产物——生产者与消费者常常分属不同阶段，中间那份数据的生命周期一含糊，问题就变成占盘、重复算或误删。对照这一页，五条工程启示：

1. **节奏与归属拆成两个独立维度，别用单个开关硬套。** `ResultPartitionType` 把消费时机与释放方做成两组各自独立的小枚举，再交叉成七个具体类型。维度一摊开，两组各自只有两三档，组合爆炸自然消失。给生成代码时先拆维度、后定类型表。
2. **把取向钉进类型表本身，而不是散落在调用方的判断里。** 七个值共用一个五参数构造函数，调用方只读谓词、不比较枚举值。任何「到处写相等比较」的场景都该警惕：先想想能不能把比较收敛成一个布尔谓词。
3. **门禁要复查同一谓词，不能各写各的。** 完成标记、调度划区、跟踪注册三处用的是同一把尺子，且都带非法调用立即抛错的硬门禁。分布式场景下同一判据出现两份实现，迟早有一对不上。
4. **默认值服务于稳定性，例外留配置口。** 显式流水线默认绑有界缓冲，不设上限只留给直接指定类型的调用方。改默认值之前先问「误用代价谁承担」。

（本文完）
