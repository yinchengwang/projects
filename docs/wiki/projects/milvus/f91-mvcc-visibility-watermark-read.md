---
project: milvus
feature: mvcc-visibility-watermark-read
title: 可见性前沿与固定水位读：两套时间戳的前后分界
page_type: feature
schema_version: 2
refs:
  - path: internal/streamingnode/server/wal/interceptors/timetick/mvcc/query_mvcc.go
    symbols: [QueryMVCCManager, NewQueryMVCCManager, QueryVChannelMVCC, ObserveAppend, Minimum, Snapshot, SnapshotAt, WaitSnapshot, Publish, applyLocked]
  - path: internal/streamingnode/server/wal/adaptor/query_plan.go
    symbols: [walAdaptorImpl, GetLatestQueryPlanMVCC, getQueryPlanMVCC, GetQueryPlan, GetMVCCTimestamp, resolveQueryPlanMVCC, resolveBarrierMVCC, buildQueryPlanWorkNodes, queryPlanIncludesStreamingNode]
  - path: internal/streamingnode/server/wal/vchannel/growingruntime/mvcc.go
    symbols: [Runtime, WaitMVCCVisible, MayHaveVisibleGrowingSegments, mvccVisibleLocked, markGrowingTimeTick, markTransformTimeTick, advanceTimeTick]
  - path: internal/streamingnode/server/wal/vchannel/growingruntime/live.go
    symbols: [ApplyLiveEvent, applyLiveMessage]
  - path: internal/streamingnode/server/wal/vchannel/growingruntime/handles.go
    symbols: [AcquireGrowingSegmentHandles]
  - path: internal/streamingnode/server/wal/vchannel/growingruntime/segment.go
    symbols: [growingSegment, pinIfVisible, queryableAtLocked]
  - path: internal/streamingnode/server/wal/vchannel/growingruntime/types.go
    symbols: [Runtime]
  - path: internal/streamingnode/server/wal/snview/query_task_provider.go
    symbols: [SNQueryViewHandler, AcquireSearchSegmentTasks, AcquireQuerySegmentTasks]
  - path: internal/streamingnode/server/wal/vchannel/query_resource_module.go
    symbols: [VChannelRecoveryModule, visibleSnapshot]
  - path: internal/streamingnode/server/wal/vchannel/segment/query_snapshot.go
    symbols: [SegmentView, VisibleSnapshot, FlushedSegmentSnapshot, visibleAtDataVersionLocked]
  - path: internal/querynodev2/delegator/delegator.go
    symbols: [shardDelegator, Search, Query, QueryStream, speedupGuranteeTS, waitTSafe, UpdateTSafe, GetTSafe]
  - path: internal/querynodev2/delegator/distribution.go
    symbols: [channelQueryView, distribution, PinReadableSegments, Serviceable]
  - path: internal/views/qviews/utils.go
    symbols: [DataVersion, GT]
---

# 可见性前沿与固定水位读：两套时间戳的前后分界

## 先讲个场景

应用刚调用完一次插入并拿到成功响应，紧接着用一条强一致的检索去找这条新向量。写入确实已经进了日志，回复也没有被吞掉，可这次查询在某些节点仍可能找不到它，甚至等了一会儿才报“通道滞后”。原因未必是数据丢了，而是两个不同的“已经处理到哪”同时存在：日志里它已经确认，某个执行这些日志的运行时也把它应用完了，但列表、布点和删除的可见性并不是由同一个时间点裁决的。

这段实现把“要读到的数据范围”拆成两套彼此独立的时间刻度：一套是已确认日志前缀投出的 **MVCC 前沿**，每个虚拟渠道有一对数值——Growing 与 Transforming；另一套是每个运行时内存里的 **已应用刻度**——appliedGrowingTimeTick 与 appliedTransformTimeTick，记录这一进程已经真正把相关记录写进内存了多少。查询先用一个固定的时间戳去问 WAL“这个渠道此刻的前沿是什么”，拿到这一对值之后，再去问运行时“你追上了没有”。两套刻度对不上时，运行时等自己补齐，而不是把 WAL 的进度当成自己已经读完的证据。

这里没有名为 `VisibilitySet` 的 Go 类型，也没有“每个渠段独立参与水位计算”的 `tSafe` 合并表——清单里的那套命名在当前源码中找不到。真正按渠道划分的是 `QueryMVCCManager.frontiers` 这张 `map[string]QueryVChannelMVCC`，本篇按它写真实行为，并把清单里的其他说法在边界一节逐条纠正。

<figure class="wiki-viz" data-viz="milvus-mvcc-two-frontiers" data-kind="struct-layout" data-title="两张表：按渠道的已投出前沿与运行时里的已应用刻度"></figure>

## 一句话职责

在流式节点（StreamingNode）与查询节点（QueryNode）之间，把“某个固定时间戳处能看到哪些数据”定义成可判定的条件。WAL 侧的 `QueryMVCCManager` 从**已确认（ACK）的完整前缀**投影出每个渠道的 Growing 前沿和 Transforming 前沿；运行时的 `WaitMVCCVisible` 等自己把这两类变更应用到这两个刻度为止；`AcquireGrowingSegmentHandles` 再用请求携带的 `DataVersion` 决定哪些增长段属于这次查询视图。查询节点侧的 `waitTSafe` 是另一条独立的等待线，两条在代码里并存但记录的不是同一件事。

## 机制是什么

### 一条时间戳，两个执行刻度

`QueryVChannelMVCC` 只有两个字段：`GrowingTimetick` 与 `TransformingTimetick`。为什么需要两个？因为日志里的变更对执行侧的影响并不对称。纯插入只改变 Growing 这一侧——它往布点的增量数据里追加；删除与事务提交同时推进两个前沿；而创建集合、快照恢复会把两者一起设成当前时间戳。`applyLocked` 的 `switch` 正是按消息类型做这件事：`MessageTypeInsert` 只 `max` 更新 Growing；`MessageTypeDelete` 与 `MessageTypeCommitTxn` 两个都 `max`；`CreateCollection` 与 `RestoreSnapshot` 则直接把两者写成 `tick`；其余被 `AdvancesQueryTransformMVCC` 判为影响变换侧的消息只动 Transforming。

对称性被刻意打破后，一个只做了插入的渠道就不必等它把自己的 Transforming 刻度推到最新——因为那次变更根本不改变这一侧的内容。反过来，一条删除若只更新了 Growing，读者仍可能经过旧布点读到不被识别为“已删”的行；因此删除推进 Transforming 是必须的。

### 只有已确认前缀才推进前沿

`ObserveAppend` 与 `Publish` 是两条完全不同的入口。前者在写入落盘后调用，只把尚未被任何发布覆盖的候选项记进 `pending` / `pendingAll`，**不改** `frontiers`，不改 `through`；它只表达“存在一条比已发布前缀更新、属于某类查询相关变更的日志，读者若想读到它就必须等更晚的前沿”。后者 `Publish` 在一条**完整的 ACK 前缀**被消费完之后才运行，逐条应用这些消息并移动渠道的 `frontiers` 与全局 `through`，随后关闭并重建 `changed` 通道唤醒所有等待者。

这一分工解释了为什么 `Minimum` 与 `ObserveAppend` 有关而 `Snapshot` 与之无关。强一致读调用 `Minimum(channel, true)`：`minimum = max(through, pending[channel], pendingAll)`。也就是即使这条已经落盘的插入对布点是否生效尚未被确认，强读也不能假装它不存在而返回旧状态。弱一点的 `Eventually` 则可能直接复用当前完整快照，甚至需要等一条正在创建中的渠道先可见。

### 请求给定一个点时，快照是一个裁剪而非追赶

`SnapshotAt(channel, timestamp)` 回答“时间戳 T 处执行该看到什么”。它的规则是：只有当 `through >= T`（已确认前缀已经盖住这个时间点）时才有答案；答案就是把该渠道当前两个前沿分别裁剪到不超过 T：`min(frontier.GrowingTimetick, timestamp)` 与 `min(frontier.TransformingTimetick, timestamp)`。若前沿本身就低于 T，说明这个覆盖区间里没有影响该前沿的相关事件，保持原值即可；若高于 T，裁剪就是把之后发生的事件排除掉。注释写得很清楚：调用者一旦拿到这对值，就对一个固定的目标等待，不会被并发写入不断推高的前沿牵着走。

### 落盘不等于可读，WAL 前沿不等于内存已应用

`QueryMVCCManager` 回答的是“已确认日志投影出的目标前沿”，它本身不持有数据。真正的数据在 `growingruntime.Runtime` 里：`appliedGrowingTimeTick` 与 `appliedTransformTimeTick` 是它已经应用到内存的两个原子计数。`ApplyLiveEvent` 对每条消息先比较时间戳是否超过当前计数（`applyGrowing := timeTick > appliedGrowingTimeTick.Load()`，变换侧同理，并要求 `messageAdvancesTransformFrontier` 为真），只有当消息调用 `dispatchMessage` 成功后才用 `advanceTimeTick` 的 CAS 循环推高对应刻度并广播。

`advanceTimeTick` 是单调的：`next <= current` 直接放弃；否则 `CompareAndSwap` 直至成功。这保证乱序到达的旧时间戳不会把刻度拉回去。`mvccVisibleLocked` 要求**两个已应用刻度**都不低于被等待的那一对值；`WaitMVCCVisible` 在持有 `r.mu` 的循环里 `mvccCond.Wait()`，直到条件成立、运行时关闭或调用方取消。

## 数据结构长什么样

### 三个 struct，三套不同的时间与身份

| 结构 | 所在文件 | 关键字段 | 记的是什么 |
|---|---|---|---|
| `QueryMVCCManager` | `timetick/mvcc/query_mvcc.go` | `frontiers map[string]QueryVChannelMVCC`、`pending map[string]uint64`、`pendingAll`、`through`、`changed chan struct{}`、`mu sync.Mutex` | 已确认前缀的渠道投影、强读下限、唤醒通道 |
| `QueryVChannelMVCC` | 同上 | `GrowingTimetick`、`TransformingTimetick`（均为 `uint64`） | 一个渠道的两个时间前沿 |
| `Runtime`（`growingruntime`） | `growingruntime/types.go` | `appliedGrowingTimeTick`、`appliedTransformTimeTick`（`atomic.Uint64`）、`mvccCond *sync.Cond`、`segments`、`segmentIDs`、`queryRefs`、`closed` | 本进程已应用到内存的两条刻度与持有的数据 |

三者的关系是：`QueryMVCCManager` 按**虚拟渠道名字符串**索引；`Runtime` 是一个渠道的运行时对象，它不保存别渠道的前沿；`qviews.DataVersion` 则是第三个维度——一个由 `StreamingVersion` 和 `CompactVersion` 两个整数组成的版本，回答“哪些分段属于这次查询视图”，与时间无关。

### 管理器的字段含义再细一层

`QueryMVCCManager` 的六个字段里，`frontiers`、`pending`、`pendingAll`、`through` 这四个都是时间量，但职责分明。`frontiers` 只存放已经完整发布过的渠道投影：每个键是一个虚拟渠道名，值是该渠道最新的两个执行刻度；它由 `Publish` 的逐条应用结果决定，删除集合时整个键会被拿走。`pending` 记录的是“已经落盘、但还没有被任何一次发布覆盖的查询相关变更里最大的时间戳”，按渠道分开记，每次发布后凡是 `pending[channel] <= through` 的条目就被清掉；`pendingAll` 同理，但装的是**物理渠道级**屏障的时间戳——这类事件会同时影响所有渠道，因此不能只归到某一个渠道名下。`through` 是一个全局下界：所有已发布确认前缀的最右端，任何裁剪、任何等待都以它为起算点。`changed` 是一个只能用一次的唤醒通道：每次发布在末尾把它关掉并换成一个新的，于是所有正在 `select` 上等待的读者瞬间被唤醒，各自重新读锁内的状态来决定继续等还是返回。

`Async` 之外的三个等待函数——`Snapshot`、`SnapshotAt`、`WaitSnapshot`——对 `changed` 的用法各不相同：`Snapshot` 与 `SnapshotAt` 只是读一眼就返回，不持有通道；`WaitSnapshot` 会在未就绪时把 `changed` 收进 `select`，与 `ctx.Done()` 并列，所以唤醒它的要么是一次发布，要么是调用方取消。锁的粒度上，`ObserveAppend`、`Minimum`、`Snapshot`、`SnapshotAt`、`WaitSnapshot`、`Publish`、`ApplyRecoveryBarrier` 都只在很短的临界区内完成，没有哪个会在持锁期间等待通道或做 I/O。

### 时间戳、版本，莫混淆

`DataVersion` 是 `(StreamingVersion, CompactVersion)` 的字典序序偶，`GT` 先比前者、相等再比后者。它不是时间元组，不能和 `QueryVChannelMVCC` 的两个时间刻度混用。查询计划中的 `QueryPlanMVCC` 承载的才是那一对时间；`GetQueryPlanResponse.Plan` 把 `Version`、`Mvcc` 与工作节点列表一并返回，查询节点收到后在 `version.DataVersion` 上做分段过滤，同时按 `mvcc` 等待运行时。

<figure class="wiki-viz" data-viz="milvus-mvcc-visible-branches" data-kind="flow-chart" data-title="查询时怎么判断可见：先看前沿够不够，再看运行时追没追上，再按版本取段"></figure>

### 两个常在等待里被读错的量

- `through` 与渠道的 `frontiers` 不是同一个量：`through` 是**全局**已投出前缀的下界，`frontiers[channel]` 是该渠道已经投影到的位置。`WaitSnapshot` 等的是 `through >= minimum`，等到了才把 `frontiers[channel]` 作为结果返回；若 `through` 已足够而这个渠道没有 live 项，则返回 `ErrChannelNotFound`。
- `appliedGrowingTimeTick` 与 `latestTsafe` 也不是同一个量：前者是运行时的内存进度，后者是查询节点委托对象的 tSafe 边界；两者各有各的推进路径，下面分节说明。

## 怎么实现的

### 观察与发布：为什么投出的是完整前缀

`QueryMVCCManager` 的注释强调：只有按序的 ACK 前缀投出才能改变查询目标和渠道成员资格。`ObserveAppend` 只把类属查询相关的已落盘消息（插入，或 `AdvancesQueryTransformMVCC` 为真的变换类消息，以及已提交事务）记成候选最大时间戳；它**不改变** `frontiers`、`through`，也不删除通道成员。整个 `Publish` 在持锁期间对传入的消息序列一一应用：时间戳不大于 `through` 的跳过（防止重放把已经发布过的日志再次生效），其余走 `applyLocked`，并在每个消息处理完后按 `through` 清掉已经盖住的 `pending[channel]`。`barrierChannels` 里列出的渠道，其两个前沿都被至少推到 `through`——这是一种显式的“全局屏障”，通常来自 P 级（物理渠道级）的变换屏障。

`applyLocked` 在渠道层面还有三条成员规则：`channel == ""` 或 `IsPChannelLevel()` 的物理渠道级屏障只推所有现存渠道的 Transforming；控制渠道被忽略；`MessageTypeDropCollection` 把该渠道从 `frontiers` 里删掉。如果渠道尚未 live，只有 `CreateCollection` 与 `RestoreSnapshot` 能让它加入，其他类型的消息被忽略。这就保证了“先创建、后写入”的顺序，后到的其他消息不会无中生有地把渠道加回来。

### 强读下限的推导：Minimum 用 pending，Snapshot 不用

`Minimum(channel, strong)` 是决定“这次读至少要追到哪”的函数。它先以 `through` 起算；若 `strong` 为真，或者该渠道不在 `frontiers` 里（not live），就把两条 pending 的下界取进来：`max(through, pending[channel], pendingAll)`。这个设计的实际含义是：存在一条已经落盘的对后续读有影响的插入，但还没有进入任何已确认前缀，于是强一致读不能直接拿旧前沿冒充最新。

`Snapshot(channel, minimum)` 只是一个无副作用的读取：返回 `frontiers[channel]` 与 `through >= minimum` 的布尔值。`getQueryPlanMVCC` 若发现未就绪，会先 `TriggerSync` 让 TimeTick 侧尽快推进，再走 `WaitSnapshot`。这条等待不是忙等循环：`WaitSnapshot` 每次醒来都重新读 `through` 与最新通道，并 `select` 在 `ctx.Done()` 与 `changed` 之间等待，后者在 `Publish` 末尾被替换并 `close`，保证每个等待者都会被打醒去检查新状态。

### 固定点的求值：SnapshotAt 与屏障路径

`SnapshotAt` 是 `resolveBarrierMVCC` 的底层。当 `GetQueryPlanRequest` 的 `Mvcc` 是 `BarrierMvcc` 时，`resolveQueryPlanMVCC` 分两步：先看已投出的前缀是否盖住了这个屏障值，盖住了就直接返回裁剪后的渠道前沿；盖不住则先对底层的分配器调用 `BarrierUntil(ctx, barrier)`（若这个时间戳尚未分配，这一步会等），再对 `TimeTickInspector.EnsureBarrier` 请求该渠道在该值处的屏障，让后续的同步工作保证已确认前缀推进到至少这个值，之后直接把两前沿都当作 `barrier` 返回。零值屏障被直接判为非法请求。

`resolveQueryPlanMVCC` 是按请求携带的一致性种类分岔的：`BarrierMvcc` 走屏障路径；`QueryPlanMvcc` 直接采用调用者指定的那一对值（复用前一次拿到的手册快照）；`ConsistencyLevel` 则区分 Strong/Session（强读）、Bounded（带下限）、Customized（自定义下限）与其余（弱读）。Customized 路径会把给定下限与当前可见的前沿取较大者再当屏障，注释强调它**只是下限不是精确的历史快照**：比它新的已可见写入会被保留，而不是被裁剪掉。

### 运行时可见性的两个条件与一次广播

`Runtime.WaitMVCCVisible(ctx, growingTimetick, transformTimetick)` 先处理空指针、`ctx.Err()` 与已取消的快速返回；随后启动一个 goroutine，让 `ctx.Done()` 到来时对 `mvccCond` 发一次广播。为什么要这个 goroutine？因为 `sync.Cond.Wait` 本身不监听上下文，只有一个独立的唤醒者才能在取消时把等待者叫起来检查 `ctx.Err()`。等待循环在 `r.mu` 下检查 `mvccVisibleLocked`，不满足就检查 `r.closed`（关闭时返回 `NewViewInvalidated`）、检查 `ctx.Err()`，然后 `Wait`。

推高刻度的入口是 `ApplyLiveEvent` → `applyEvent`：如果事件是 `QueryBarrier`，直接 `markGrowingTimeTick` 与 `markTransformTimeTick`；如果是消息，则 `applyLiveMessage` 依据是否超过当前刻度决定 `applyGrowing`、`applyTransform`，调用 `dispatchMessage` 成功后才推刻度；如果事件是 `SegmentSealed`，调用 `markSegmentSealed`。`markGrowingTimeTick` 成功推高后，`collectSegmentsToReleaseLocked` 可能决定释放某些已经不再需要的段，随后对 `mvccCond` 广播。`markTransformTimeTick` 与 `markTimeTick` 也走同一套“成功推高才广播”的逻辑。

### 可见之后取段的规则：两个版本的比较

`AcquireGrowingSegmentHandles` 逐个遍历运行时里的段：先检查候选分区是否已加载，不加载则报 `ErrPartitionNotLoaded`；然后对每个段调 `pinIfVisible(dataVersion)`，内部用 `queryableAtLocked` 判断。该函数的条件是：段没有被释放、持有有效段对象，并且**该段没有在某个更晚的版本被封存**——`!hasSealedAtDataVersion || sealedAtDataVersion.GT(dataVersion)`。也就是说，一个段在被封存的那个版本及其之后的视图里，就不再作为增长段提供数据，改由封存段的工作节点承担；但在更早的版本里仍然属于增长段。取中后 `refs++` 并返回句柄，句柄释放时 `unpin` 并在引用归零时回收。

同一件事在 WAL 视图一侧有对应实现：`SegmentView.VisibleSnapshot` 对 `GROWING` 状态恒可见，对 `TOMBSTONED` 状态只有当封存版本严格大于请求版本时才仍作为增长段，否则返回 false；`FlushedSegmentSnapshot` 则只在封存版本不晚于请求版本、且段为已删墓碑状态时，把它当作“已刷盘、已不在增长侧”的段返回。

### 计划期就能省掉一个工作节点

`GetQueryPlan` 在规划检索任务时，对每个子请求调用 `buildQueryPlanWorkNodes`。它先问 `queryPlanIncludesStreamingNode`：如果视图没有 StreamingNode 或请求 `IgnoreGrowing`，不带它；否则再问运行时的 `MayHaveVisibleGrowingSegments(dataVersion, growing, transforming, partitionIDs)`。该函数若运行时已关闭、MVCC 尚未可见、或请求的分区未加载，都保守地返回 `true`（别把非法请求优化成成功空结果）；在可见且分区都加载的前提下，它逐段用 `queryableAtLocked(dataVersion)` 找候选，只要存在一个属于所选分区且在该版本仍可读的增长段就返回 `true`。全都不满足才返回 `false`，于是计划里不出现流式节点的工作项——这个优化只跳过节点，不改变过滤条件或分页语义。

### 查询节点侧的并行机制：waitTSafe

`shardDelegator.Search` 在进入分发前先调 `speedupGuranteeTS`：它把请求的保证时间戳记入 `latestRequiredMVCCTimeTick`；仅当一致性为 Strong、非迭代器、且请求未携带已指定的 `MvccTimestamp` 时，尝试用本地 WAL 的最新 MVCC 时间戳来**降低** `GuaranteeTimestamp`（若那条更小）。随后，除外部表分支或部分结果比例小于一之外，都调用 `waitTSafe(ctx, guarantee)` 等自己的 `latestTsafe` 追上。

`waitTSafe` 的快路径是 `latestTsafe.Load() >= ts` 直接返回；否则在 `tsCond` 的互斥锁下循环等待，每次 `Wait` 都带一个 `WaitTsafeStallTimeout`（默认 3 秒）的截止；超时若调用方未取消就返回 `WrapErrTsLagTooLarge`，让 Proxy 换副本。`UpdateTSafe` 在 `tsCond.LockAndBroadcast()` 之内 `Store` 新值，注释解释为什么必须在同一把锁下做：否则等待者可能先读到旧值、在广播之后才进入 `Wait`，从而错过唤醒。`UpdateTSafe` 还会在追平后按 `CatchUpStreamingDataTsLag` 清掉“追数据中”标记并通知 Leader 视图更新。

### 两个等待点不要混为一谈

`waitTSafe` 等的是渠道的委托对象确认“可服务到时间戳”，`WaitMVCCVisible` 等的是运行时确认“这两条内存刻度已到位”。新版视图执行路径（`SearchTask` 带 `viewQueryClient` 时走 `executeByQueryView`）选择的是固定的 `QueryView` 及其规划结果，不经过 `shardDelegator` 的旧入口；旧版分片客户端路径则先 `waitTSafe` 再把 `MvccTimestamp` 写进发往工作节点的请求。两套在同一个仓库里并存，配置与入口决定走哪条。

## 一次操作里数据怎么变

假设某渠道 ch0 在时间戳 100 处已确认并投出，两条前沿都是 100。t=120 时一条插入落盘并完成确认，t=130 时一条删除落盘并完成确认。下面是强一致查询要求“看到我这次操作”时的变化：

1. 插入在 t=120 完成时，`ObserveAppend` 只把 `pending[ch0]` 提到 120；`through` 仍为 100，`frontiers[ch0]` 仍是 (100,100)。此时强读的 `Minimum(ch0, true)` 返回 120，而弱读的 `Minimum(ch0, false)` 若 ch0 已 live 仍返回 100。
2. 消费端把到 t=120 为止的已确认前缀全部处理完，`Publish` 逐条 `applyLocked`：插入只把 `GrowingTimetick` 推到 120，`TransformingTimetick` 保持 100；`through` 提到 120；若 `pending[ch0] <= 120` 就把它删掉；`changed` 关闭唤醒所有 `WaitSnapshot` 的等待者。
3. 查询侧在规划阶段拿到 `QueryPlanMVCC{Growing:120, Transforming:100}`（或通过 SnapshotAt 用固定值 T 裁剪得到）。运行时若 `appliedGrowingTimeTick` 还停在 110，`mvccVisibleLocked` 因为 110 < 120 返回假，`WaitMVCCVisible` 挂起在 `mvccCond.Wait()`；此时即使 `appliedTransformTimeTick` 早已 140，也没用，两个条件必须同时成立。
4. 运行时应用完这条插入，`ApplyLiveEvent` 走 `applyLiveMessage`，`applyGrowing` 为真、`applyTransform` 为假（插入不推进变换刻度），`dispatchMessage` 成功，`markGrowingTimeTick(120)` 用 CAS 推高到 120 并 `Broadcast`。等待的查询被唤醒，重新检查两个条件，此时 `mvccVisibleLocked` 为真，返回 nil。
5. 之后 `AcquireGrowingSegmentHandles` 按 `version.DataVersion` 逐个问候选段 `queryableAtLocked`，把在该版本仍算增长段的句柄交给任务；一个封存版本不晚于该版本的段已经被跳过，它由封存侧承担。
6. t=130 的删除完成确认后，`ObserveAppend` 把 `pending[ch0]` 提到 130（因为删除推进变换侧）；下一次强读的 `Minimum` 变为 130。删除 `Publish` 之后，ch0 的 `GrowingTimetick` 与 `TransformingTimetick` 都推到 130，任何在旧快照 (120,100) 上等待的读者不会因此自动升到 130——它持有的是自己的固定目标，只等那一对值。

把这段过程里几处容易忽略的细节补上。第一，步骤 2 的 `Publish` 是一次 `iter.Seq2[message.ImmutableMessage, bool]` 的流式遍历：序列里每一项带一个 `insertOnly` 布尔值，当它为真且消息类型是 `MessageTypeCommitTxn` 时，`applyLocked` 会把它改判成插入只推 Growing——这是针对只含插入的事务提交的特殊路径。第二，序列中时间戳不超过当前 `through` 的消息会被直接跳过，所以一条重放的旧消息不会推翻已经发布的结果。第三，步骤 4 的 `applyGrowing`、`applyTransform` 两个布尔只看该条消息是否越过各自刻度，而“是否能推进变换刻度”还取决于 `messageAdvancesTransformFrontier` 对消息的分类；满足条件的那一侧才需要重放。第四，`WaitMVCCVisible` 被唤醒后会重新在锁内检查条件，如果期间又有别的消息把刻度通过广告推高到更高值，它也只按自己当初传入的那对目标值判断，不会被“顺手”带到新刻度。第五，若该渠道在等待期间被关闭或运行时 `closed` 置位，等待者收到的是 `NewViewInvalidated` 而不是无限等待，调用方据此重新向别处获取视图。

<figure class="wiki-viz" data-viz="milvus-mvcc-read-selection" data-kind="state-diff" data-title="同一条渠道在一致性谱系上的取值：可见范围由读取方式决定"></figure>

## 关键取舍

**把“已确认前缀”与“已应用于内存”分开，允许两个进度存在落差。** WAL 前沿一经 `Publish` 就前进，而运行时可能还在把消息写进段里。分开记使发布与执行各自在自己最合适的地方推进，读者只在真正需要某个固定点时等待，而不是让 WAL 的每次前进都阻塞发布。

**两个刻度而非一个。** 插入不影响变换侧，删除与事务提交两边都动，于是纯追加的渠道可以只推进 Growing 就让只读追加数据的查询通过；如果是一个单一水位，这类查询也得等 Transforming 追上，没有收益。代价是每个前沿的判断都要成对检查，任何把 `WaitMVCCVisible` 改成只看 Growing 的改动都会让删除可见性出现缺口。

**前缀而非逐条。** `Publish` 处理的是有序完成的确认前缀，`through` 只有一个全局值，`pending` 只记最大值。这让状态只有 O(渠道数) 的大小，不需要为每条消息记条目；代价是前缀中一个慢消息会挡住后续一切前沿推进，这也是为什么 `Minimum` 会把 pending 计入，迫使强读不能越过已落盘但未确认的变更。

**固定目标而不是追逐最新。** 拿到一对前沿之后，读者等的是这对值，不是不断被并发写入抬高的新值。这样一次查询所见的范围在它开始等待的那一刻就确定了；反过来，想读更新的数据得重新规划，不能指望等待循环“顺便”把它带上去。

**屏障只是下限。** Customized 自定义时间戳被当作下界而非精确快照，代码保留了比它新的可见写入 —— 这是有意的语义选择，而不是 `SnapshotAt` 的裁剪漏算。

## 边界与常见误解

- **没有 `VisibilitySet` 这个类型。** 本仓库的 Go 代码里检索不到按渠道分段的 `VisibilitySet`、也没有把各渠道前沿合并成一张 `tSafe` 表的类型；清单里“可见性集合”“按渠道水位划分段布局”“段齐了才计入”的提法并不对应现有实现。实际存在的是 `QueryMVCCManager`（按渠道记两个已投出前沿）与 `Runtime`（记已应用刻度、按 `DataVersion` 取段）。
- **DATA VERSION 不是时间水位。** `growingSegment.queryableAtLocked` 比较的是 `DataVersion`；同一请求可能携带一个时间对与一个版本对，前者决定何时能读，后者决定读哪些段，两者不能互换。
- **等待不是轮询，也不是自动升级。** `WaitMVCCVisible` 基于条件变量与广播，一旦目标达成即返回，不会因为期间有了更新的前沿而继续等。
- **弱读并不等于“看到全部未确认数据”。** `Minimum(channel, false)` 对已 live 的渠道仍以 `through` 为基，只是不把 pending 纳入；弱读与强读的差别在于是否把已经落盘但未确认的查询相关变更当作必须达到的下限。
- **tSafe 与 MVCC 前沿是两套记录。** 更新 `latestTsafe` 的那条路径演示的是委托对象的 tSafe 机制，它不负责源 WAL 里的 ACK 前缀投影；不要把 `delegator.UpdateTSafe` 当作 `QueryMVCCManager.Publish` 的别名。

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| `internal/streamingnode/server/wal/interceptors/timetick/mvcc/query_mvcc.go` | `QueryMVCCManager`、`ObserveAppend`、`Minimum`、`Snapshot`、`SnapshotAt`、`Publish` | 前缀投影、待确认下界、固定点裁剪 |
| `internal/streamingnode/server/wal/adaptor/query_plan.go` | `getQueryPlanMVCC`、`resolveQueryPlanMVCC`、`resolveBarrierMVCC`、`queryPlanIncludesStreamingNode` | 把一致性种类解析成时间对，决定是否带流式工作节点 |
| `internal/streamingnode/server/wal/vchannel/growingruntime/mvcc.go` | `WaitMVCCVisible`、`MayHaveVisibleGrowingSegments`、`mvccVisibleLocked` | 等待运行时追齐两条刻度，规划期的保守判断 |
| `internal/streamingnode/server/wal/vchannel/growingruntime/live.go` | `applyLiveMessage`、`advanceTimeTick` | 应用成功后单调推高刻度并广播 |
| `internal/streamingnode/server/wal/vchannel/growingruntime/handles.go`、`segment.go` | `AcquireGrowingSegmentHandles`、`queryableAtLocked` | 按 `DataVersion` 决定哪些增长段属于本次查询 |
| `internal/streamingnode/server/wal/vchannel/segment/query_snapshot.go` | `visibleAtDataVersionLocked`、`FlushedSegmentSnapshot` | WAL 视图侧增长段可见性规则 |
| `internal/querynodev2/delegator/delegator.go` | `waitTSafe`、`UpdateTSafe`、`speedupGuranteeTS` | 旧路径的 tSafe 等待与保证时间戳 |


## 参考

- [Milvus 源码：WAL 前缀与查询 MVCC 管理器](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/interceptors/timetick/mvcc/query_mvcc.go)
- [Milvus 源码：查询计划的 MVCC 解析](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/adaptor/query_plan.go)
- [Milvus 源码：运行时的 MVCC 可见等待](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/vchannel/growingruntime/mvcc.go)
- [Milvus 源码：增长段可见性](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/vchannel/growingruntime/segment.go)

## 与主核 / AI 的关系

- **检索索引也是“写入已提交”与“读者能看到”之间的桥梁。** 向量库常把索引更新与日志追加分成两条路径，RAG 系统在写入后立即检索时遇到的“查不到刚写入的内容”往往就卡在这个缝隙里。本例提供的可迁移经验是：把“已持久化的目标点”与“索引已经应用到哪个点”分别计数，并让读者声明自己需要哪个点。
- **一个简单的数值记录，就能把并发写入变成可判定的可见性。** 单调的原子刻度、一个条件变量、一个按渠道的映射表，就足以让并发读者在不加全局写锁的情况下等待一致的边界。任何复杂框架的上下文缓存也可以借用这个形状：先固定范围，再等追赶，而不是在数据变化中随波逐流。
- **一致性等级选择的是下限与等待策略，而不是“看多少数据”的固定集合。** 读侧选择 strong、bounded、customized 时实际在决定：要不要把已落盘但未确认的相关变更算作必须到达的下限，以及给定的时间点是否可以被裁剪到。把这个语义显式化，比让每个调用点自行猜测更安全。


