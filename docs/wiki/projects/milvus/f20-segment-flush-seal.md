---
project: milvus
feature: segment-flush-seal
title: 刷盘与封存：growing 段写满后落盘成 sealed
page_type: feature
schema_version: 2
refs:
  - path: internal/streamingnode/server/wal/interceptors/shard/stats/stats_manager.go
    symbols: [StatsManager, AllocRows, allocRows, registerNewGrowingSegment, RegisterNewGrowingSegment, UnregisterSealedSegment, selectSegmentsWithCapacityPolicy, notifyIfTotalGrowingBytesOverHWM, ErrNotEnoughSpace]
  - path: internal/streamingnode/server/wal/interceptors/shard/utils/stats.go
    symbols: [SegmentStats, AllocRows, ReachLimit, ShouldBeSealed, isOverAssignmentTarget, BinaryCanBeAssign, RowsCanBeAssign, FlushSize, ModifiedMetrics, Collect, SaturatingSubUint64]
  - path: internal/streamingnode/server/wal/interceptors/shard/stats/stats_seal_worker.go
    symbols: [sealWorker, NotifySealSegment, loop, asyncMustSealSegment, notifyToSealSegmentWithCapacityPolicy, notifyToSealSegmentWithTimePolicy, notifyToSealSegmentUntilLessThanLWM]
  - path: internal/streamingnode/server/wal/interceptors/shard/shards/segment_manager.go
    symbols: [segmentAllocManager, AllocRows, Flush, IsFlushed, SealPolicy, GetFlushedStat, ackSem, txnSem]
  - path: internal/streamingnode/server/wal/interceptors/shard/shards/segment_flush_worker.go
    symbols: [segmentFlushWorker, checkIfReady, doOnce, asyncFlushSegment, errDelayFlush]
  - path: internal/streamingnode/server/wal/vchannel/growingruntime/segment.go
    symbols: [growingSegment, markFlushed, markSealed, shouldReleaseAt, safeToReleaseForReplayLocked]
---

# 刷盘与封存：growing 段写满后落盘成 sealed

## 先讲个场景

用户用 SDK 往一个集合持续写入，StreamingNode 在 WAL 的 shard 拦截器里把每条插入分配到当前 growing 段。这个段有软性的行数目标和字节目标：目标在创建段的 WAL 消息里就定下来，例如 100 万行或 1 GiB。用户一批一批写，某一批刚好越过目标线时，系统不会把这批数据切两半——它让这一批写进当前段，然后给段打上"该封存了"的标记。此后新的插入请求再来，分配器不再给这个段，而是异步申请一个新段来承接后续行。

读者最容易困惑的地方是"封存到底发生在哪一刻"。源码里其实有三个不同的时刻：**统计侧判定过线**（`SegmentStats.AllocRows` 把这次分配记进 `ReachLimit`）、**分配侧状态翻转**（`segmentAllocManager.Flush` 把 `SegmentAssignmentMeta.State` 从 GROWING 改成 FLUSHED）、**消费侧看见 sealed**（VChannel 的 growingruntime 回放 Flush 消息后调用 `markSealed` 记下 `DataVersion`）。三者由一条异步流水线串起来，不是一次同步函数调用。如果只盯着其中一个，就会误以为"写满即落盘"，而忽略了中间还有通知路由与等待飞行写入两段。

这一页就把这条链路按真实代码顺序拆开：谁记统计、谁判定过线、谁发通知、通知丢了怎么办、flush 消息为什么要等飞行中的写入结束、封存之后为什么不能再写、以及重启恢复时怎么把运行期的 `ReachLimit` 重新算出来。读懂这条链，就明白了 Milvus 为什么能把"无限写入"切成一串大小受控、可独立落盘和压缩的段，也能理解为什么一次写入偶尔会被要求"换个段再来"——那不是错误，而是段生命周期的正常交接。

## 一句话职责

把持续写入切成一段一段：分配侧用软目标记账并判定封存时机，seal worker 异步把封存信号路由给对应通道，flush worker 在飞行写入结束后往 WAL 追加 Flush 消息并把段状态置为 FLUSHED，下游 growingruntime 回放该消息后把段标记为 sealed 与 flushed，后续写入换用新段。

## 机制是什么

### 分配与封存是两条解耦的链路

写入路径上，`segmentAllocManager.AllocRows` 只做三件事：检查 timetick 是否太旧、检查段是否还处于 GROWING、增加 `ackSem` 后把统计交给 `StatsManager.AllocRows`。它不直接写 Flush 消息。统计侧发现过线时，通过 `NotifySealSegment` 把一个带策略的信号交给后台 `sealWorker`，再由 worker 找到该通道的 `SealOperator` 发起异步 flush。两段之间靠通道和回调连接，写入线程不会因为封存而阻塞。

### 目标线是软的，允许一次跨界

`SegmentStats.MaxRows` 与 `MaxBinarySize` 的注释写明它们是"soft assignment target"，在段进入 growing 时固定。`AllocRows` 如果看到 `ReachLimit` 已经为真，或者 `Modified` 已经越过目标，就直接返回 false；否则即使这一批的字节数或行数超过了 `BinaryCanBeAssign` / `RowsCanBeAssign` 的余量，也照样收下并置 `ReachLimit = true`。设计意图写得很清楚：目标线是封存阈值，不是准入硬限——不可拆的一批写入跨过去之后，段就该封存了，但这一批不能丢。

### 通知可以丢，兜底扫描不能丢

`sealWorker.sealNotifier` 是有界通道（容量 100），`NotifySealSegment` 用带 `default` 的 `select` 发送：通道满就静默丢弃。这不是疏漏，注释明确说容量策略会被周期扫描，丢一个低延迟提示不会让段永远卡在目标线之上。`loop` 里默认一分钟一次的定时器会依次跑容量、时间、阻塞 L0 三种策略扫描，这就是丢通知后的恢复路径。

### 触发封存的原因不止"写满了"

`policy/seal_policy.go` 定义了十一种 `PolicyName`：容量、生命周期、空闲、节点内存、growing 字节高水位、阻塞 L0、fenced 等。`selectSegmentsWithTimePolicy` 按 L1 的最大存活时间、L1 的空闲时间加最小体积、L0 的最大存活时间挑选；`selectSegmentsUntilLessThanLWM` 用最大堆从体积最大的段开始挑，直到总量低于低水位。也就是说"写满"只是最常见的一种，内存压力、时间老化与 DDL 栅栏同样会触发封存。

### 高水位与低水位是一对滞后阈值

`statsConfig` 里 `growingBytesHWM` 严格大于 `growingBytesLWM`，`Validate` 在构造期就检查这一点。`notifyIfTotalGrowingBytesOverHWM` 只看高水位：全局 `totalFlushSize` 一旦越过它，就投一个带 5 秒冷却的通知；`notifyToSealSegmentUntilLessThanLWM` 则一直封到总量低于低水位才停。中间的差值就是滞后区间——它避免系统在阈值附近来回抖动，每写一批就封一个段。高水位决定"什么时候开始收"，低水位决定"什么时候收够"，两者共同控制封存的粒度。

### 时间策略按段的等级分别计量

`selectSegmentsWithTimePolicy` 不是对所有段用同一把尺子。L1 段看 `CreateTime` 到现在的时长是否超过 `l1MaxLifetime`，再看体积超过 `l1MinSizeFromIdleTime` 且 `LastModifiedTime` 距今超过 `l1MaxIdleTime` 的空闲条件；L0 段只看 `l0MaxLifetime`。这两种策略的存在说明：封存不只是为了限制内存，也是为了让长期挂着的小段和已停止更新的段尽快进入可压缩状态。一个每天只写几行的表，靠容量永远攒不满，靠时间策略才能被封存。

### 不可逆性由状态机保证

`segmentAllocManager.Flush` 只在 GROWING 状态生效，翻转后把统计从 `StatsManager` 注销；之后 `AllocRows` 遇到非 GROWING 状态直接返回 `ErrNotGrowing`。消费侧 `markSealed` 记录 `sealedAtDataVersion`，若同一段第二次收到不同的数据版本会直接 panic——sealed 是一个不可逆的事实，不是可以来回切换的标志位。同理，`SealPolicy()` 只有在 FLUSHED 之后才允许读，之前调用直接 panic；把状态约束写在访问器里，比在调用方到处加注释更可靠。

`markSegmentSealed` 之后还有一个释放判断：只有截断水位 `truncateTo` 已经大于或等于该段的 `sealedAtDataVersion`，并且应用进度超过 `flushTimeTick`（或该段根本没有 flush 时间戳）时，`shouldReleaseAt` 才返回 true，运行时才会移除段元数据并释放 segcore C 段。也就是说 sealed 并不意味着立刻从内存里消失：查询仍需要它，直到数据版本推进过它。这是"不可写"与"可回收"之间的第二道门，很多把 sealed 等同于"已释放"的误解都来自忽略这一步。

<figure class="wiki-viz" data-viz="milvus-seal-state-steps" data-kind="step-machine" data-title="段从写入到封存的状态推进：跨界分配、通知、状态翻转、Flush 消息与 sealed 回放"></figure>

## 数据结构长什么样

### SegmentStats：统计与软目标放在同一个结构里

`SegmentStats` 的字段可分三组。`Modified` 是 `ModifiedMetrics{Rows, BinarySize}`，记录累计写入量；`MaxRows`、`MaxBinarySize` 是分配时固定的软目标；`ReachLimit` 是运行期布尔，表示已经收下过那次跨界分配。`RuntimeFlushSize` 只用于 StreamingNode 的高/低水位决策，不写进恢复元数据；`CreateTime`、`LastModifiedTime`、`CreateSegmentTimeTick` 分别是本地创建时间、最后修改时间与创建消息的时间戳；`BinLogCounter`、`BinLogFileCounter` 是异步统计；`Level` 区分 L0 与 L1 段。

### 三个判定函数把"还能不能写"讲清楚

`BinaryCanBeAssign` 与 `RowsCanBeAssign` 用 `SaturatingSubUint64` 做饱和减法，返回剩余额度；`isOverAssignmentTarget` 判断 `Modified` 是否已经超过目标；`ShouldBeSealed` 返回 `ReachLimit || isOverAssignmentTarget`。这个组合很关键：`ReachLimit` 是运行期才有的，重启重建 `SegmentStats` 时它会丢，但因为持久化下来的 `Modified` 已经越线，`isOverAssignmentTarget` 仍能推出同样的封存结论。`stats_manager.go` 的 `selectSegmentsWithCapacityPolicy` 正是靠这一点在恢复后重新扫描出该封存的段。

### StatsManager：按段、通道、全局三层记账

`StatsManager` 用 `segmentStats`（段 ID 到统计）与 `segmentIndex`（段 ID 到 `SegmentBelongs`）保存主索引；`pchannelStats` 与 `vchannelStats` 各自聚合一份 `aggregatedMetrics`；`pchannelIndex` 反向记录每个物理通道有哪些段；`growingL1SegmentsByChannel` 按 (pchannel, vchannel) 收集 L1 growing 段，用于把本地删除压力算到最早的段上；`segmentDeletePressures` 存每个段的删除行数与字节；`sealOperators` 按通道名保存封存执行器。全局还有 `totalStats` 与 `totalFlushSize`，后者用于高水位判断。注册新段时 `registerNewGrowingSegment` 会同时更新这三层账，并在 `RuntimeFlushSize == 0` 时用 `Modified.BinarySize` 兜底。

### SealSegmentSignal 与 SealOperator

`SealSegmentSignal` 只有三个字段：`SegmentBelongs`（段属于哪个集合、分区、通道）、`Stats`（当时的统计快照）与 `SealPolicy`（为什么封）。`SealOperator` 接口要求两个方法：`Channel()` 返回所属物理通道，`AsyncFlushSegment` 接收信号且必须非阻塞。`shardManagerImpl` 实现后者时按 `PartitionUniqueKey()` 找到分区管理器；找不到就只记一条告警日志，因为段可能已经被删掉了。

### segmentAllocManager：分配元数据与两个信号量

`segmentAllocManager` 包着 `SegmentAssignmentMeta`，另有两个原子计数器：`ackSem` 在每次成功分配时加一、插入被确认后减一；`txnSem` 记录运行中的事务数，注释提醒它在 WAL 恢复后会丢失。封存时用到的 `flushedStats` 与 `sealPolicy` 只能在状态变成 FLUSHED 之后读取，否则 `SealPolicy()` / `GetFlushedStat()` 会 panic——这是把状态机约束写进访问器的做法。

### statsConfig：阈值随机器规格变化

`newStatsConfig` 从 `paramtable` 读参数：`growingBytesHWM` 与 `growingBytesLWM` 是阈值比例乘以 `hardware.GetMemoryCount()`，不是固定字节数；`memoryThreshold` 是节点内存使用率阈值；`l1MaxLifetime`、`l1MaxIdleTime`、`l1MinSizeFromIdleTime`、`l0MaxLifetime` 与两个 `blockingL0` 参数分别控制时间与删除阻塞策略。`statsConfig.Validate` 要求高水位严格大于低水位，否则构造 `StatsManager` 时直接 panic，避免配置错误在运行时变成反复封存。

<figure class="wiki-viz" data-viz="milvus-seal-channel-gantt" data-kind="timeline-gantt" data-title="多个通道并行写入与封存的时序：各通道独立攒段、封存错峰发生"></figure>

## 怎么实现的

### 第一步：异步申请新段

`partitionManager.assignSegment` 遍历现有段调用 `AllocRows`，如果都失败就调用 `asyncAllocSegment` 并返回 `ErrWaitForNewSegment`。分配 worker 在 `doOnce` 里用 `NewCreateSegmentMessageBuilderV2` 构造消息，头部带上 `CollectionId`、`PartitionId`、`SegmentId`、`StorageVersion`、`MaxRows`、`MaxSegmentSize` 与 `Level: datapb.SegmentLevel_L1`，再 `wal.Append`。这一步把软目标写进 WAL：段的"终身配额"在创建消息里就定了，不是后面某个人随手设的。

注意这里的目标来自 `w.limitation.SegmentRows` 与 `w.limitation.SegmentSize`，并且 `initSegmentConfig` 在重试之间保持这些值不变——注释写明这是为了跨重试的一致性。换句话说，一个新段的容量在创建它的那一刻就锁死：即便中途参数表被热更新，这个已发出的创建消息也不会改。这样统计侧判定用的 `MaxRows` / `MaxBinarySize` 与恢复时重建的软目标是同一份，不会出现"写入时按旧目标封存、恢复后按新目标判断"的分裂。段 ID 也在这里分配，随后 WAL 回放创建消息时才会真正建立 `segmentAllocManager`。

### 第二步：把新段注册进统计管理器

`RegisterSealOperator` 在通道建立时把执行器与恢复出来的段一起注册；运行中新段通过 `RegisterNewGrowingSegment` 加入。`registerNewGrowingSegment` 检查通道必须有对应执行器、段 ID 不能重复，然后把统计写进 `segmentStats` 与 `segmentIndex`，登记到 `pchannelIndex`，若 `Level` 是 L1 再加入 `growingL1SegmentsByChannel`，最后把 `Modified` 汇总到全局、通道两级账上。重复注册、给不存在的通道注册都直接 panic——这些是不变量违规，不是可恢复的用户错误。

### 第三步：分配前的两道闸门

`segmentAllocManager.AllocRows` 先比较 `req.TimeTick <= s.inner.Stat.CreateSegmentTimeTick`，成立就返回 `ErrTimeTickTooOld`，让上层重新分配时间戳；再检查 `s.inner.State != SEGMENT_ASSIGNMENT_STATE_GROWING`，成立就返回 `ErrNotGrowing`。通过后先 `s.ackSem.Inc()`，注释说明为什么要提前占一个 ack：一次成功的分配可能立刻触发容量封存，flush worker 必须等这条插入真的追加进 WAL 才能发 Flush 消息。随后才调用 `StatsManager.AllocRows`。

### 第四步：统计侧判定这次分配

`StatsManager.AllocRows` 先拒绝行数为零或字节数为零的统计（直接 panic，这是调用方的 bug），再进 `allocRows`。它取出 `SegmentStats`，调用 `stat.AllocRows(insert)`。若返回 false，说明该段已经收过跨界分配或已经越线，`allocRows` 返回 `ErrNotEnoughSpace`；上层 `AllocRows` 看到这个错误会把 `ackSem` 减回去，让 `assignSegment` 去试别的段。

`allocRows` 在统计更新成功后还会做一组连锁记账，这些动作解释了"为什么封存判定必须是集中式的"。首先它调用 `stat.AllocRuntimeFlushSize(runtimeFlushSize)` 累加运行期刷盘字节，并用 `SaturatingAddUint64` 把它加进全局 `totalFlushSize`，同时通过 `metricHelper.ObserveFlushPressureBytesUpdate` 刷新监控指标。随后它把这次写入的 `insert` 汇总到 `totalStats`，以及该段所属的 `pchannelStats` 与 `vchannelStats` 两级聚合里，最后再刷新一次物理通道的指标。注意这些账在 `SegmentStats.AllocRows` 更新之后才动——也就是说先判断这次分配是否被接受，接受了才记账，避免出现"段拒绝了写入却计入了通道字节"的偏差。若段的 `FlushSourceMode` 是 `FlushSourceWriteBuffer`，`runtimeFlushSize` 会被强制改成 `insert.BinarySize`，因为 write buffer 路径上的实际刷盘字节与查询节点 growing 段的口径不同。

### 第五步：跨界那一次怎么处理

`SegmentStats.AllocRows` 的核心分支有三条：已经 `ReachLimit` 或 `isOverAssignmentTarget()` → 置位并返回 false；这一批的字节或行数超过剩余额度 → 置 `ReachLimit = true` 但继续往下；最后 `Modified.Collect(m)` 把统计累加上去，刷新 `LastModifiedTime`，返回 true。也就是说跨界那批数据既被接受，又给段打上了"下一次别再给我"的标记。这正是软目标的含义：阈值管的是"何时封"，不是"这批能不能拆"。

### 第六步：从判定到通知

`allocRows` 在写入成功后返回 `stat.ShouldBeSealed()`。`StatsManager.AllocRows` 收到 true 就调 `worker.NotifySealSegment(segmentID, policy.PolicyCapacity())`。另外每次分配结束都会调 `notifyIfTotalGrowingBytesOverHWM`：它读全局 `totalFlushSize`，超过 `growingBytesHWM` 就通过带冷却的 `growingBytesNotifier` 通知 worker。前者是单段的低延迟提示，后者是全局内存压力提示，两条路径最终都落到封存决策上。

### 第七步：封存 worker 的五路循环

`sealWorker.loop` 用 `select` 等五类事件：sealNotifier 来了单段信号就立刻 `asyncMustSealSegment`；定时器到点先 `updateConfig` 再跑容量、时间、阻塞 L0 三种扫描；节点内存监听器在使用率超过 `memoryThreshold` 时投一个 `PolicyNodeMemory`；growing 字节高水位通知触发 `PolicyGrowingSegmentBytesHWM` 的 LWM 扫描。内存监听器注册时带 30 秒冷却，字节通知器带 5 秒冷却，避免压力抖动造成封存风暴。

定时器默认一分钟一次（`defaultSealWorkerTimerInterval`），但它不只是"再扫一遍"：`case <-timer.C` 分支会先调 `statsManager.updateConfig()`，从 `paramtable` 重新读一遍阈值。这意味着管理员热更新封存参数后，不需要重启 StreamingNode，下一轮定时器就会用新配置。监听器分支与字节通知分支也各自先 `updateConfig()`，所以内存压力触发的封存用的是当时的阈值。唯一不刷新的路径是单段 `sealNotifier`——它只带段 ID 与策略，不走配置更新，这样低延迟提示不会被配置读取拖慢。

### 第八步：周期扫描如何兜底

`notifyToSealSegmentWithCapacityPolicy` 直接扫 `selectSegmentsWithCapacityPolicy`，对每个 `ShouldBeSealed()` 的段发容量策略——注释写明它在恢复注册后和周期性兜底时都会跑。`selectSegmentsWithTimePolicy` 对 L1 查最大存活时间与"体积超过最小值且空闲超时"两个条件，对 L0 查最大存活时间。`selectSegmentsWithBlockingL0Policy` 按 (pchannel, vchannel) 找创建时间最早的 L1 段，检查该段上累积的删除行数或字节是否越过阈值。`selectSegmentsUntilLessThanLWM` 把所有段按 `FlushSize()` 放进最大堆，从最大的开始挑，直到总量降到低水位以下。

### 第九步：把信号路由到通道

`asyncMustSealSegment` 先调 `getSealOperator` 拿段归属、统计副本和执行器；段可能已经被异步注销，这时直接返回。拿到后组装 `utils.SealSegmentSignal{SegmentBelongs, Stats, SealPolicy}` 并调用 `operator.AsyncFlushSegment`。接口注释要求这个方法非阻塞——统计线程不能等 WAL 追加完成。

### 第十步：状态翻转与注销统计

`shardManagerImpl.AsyncFlushSegment` 按分区键找到 `partitionManager`，后者在 `AsyncFlushSegment` 里查段；`flushSegment` 先看 `IsFlushed()`，已封存就返回 false，避免重复记指标。否则调 `segmentAllocManager.Flush(sealPolicy)`：它只在 GROWING 状态生效，记录策略、把 `inner.State` 改成 FLUSHED，并调用 `UnregisterSealedSegment` 从段表、通道表、全局账里减掉这份统计。`UnregisterSealedSegment` 用 `SaturatingSubUint64` 防止下溢，并在通道统计归零时删掉对应条目。

### 第十一步：flush worker 等待飞行中的写入

`asyncFlushSegment` 起一个 goroutine 构造 `segmentFlushWorker`。它先等 `txnManager.RecoverDone()`，否则恢复期的事务可能在 Flush 消息之后才写进 WAL，破坏"插入全在 Flush 之前"的一致性。`checkIfReady` 再看 `AckSem()` 与 `TxnSem()`：任何一个大于零就返回 `errDelayFlush`，`do` 用指数退避（初始 10 毫秒、上限 1 秒）重试。这是在把异步通知的"立即"收敛成 WAL 顺序上的"正确"。

### 第十二步：追加 Flush 消息并让下游看见 sealed

`doOnce` 用 `NewFlushMessageBuilderV2` 构造消息，头部带集合、分区与段 ID，然后 `wal.Append`。成功后日志会记下策略名与额外信息、封存时的统计、消息 ID 和时间戳。下游 VChannel 的 growingruntime 回放时，`MessageTypeFlush` 分支调用 `markFlushed(msg.TimeTick())`；`markSegmentSealed` 则先 `markFlushed(0)` 再 `markSealed(sealedAt)`，并在截断水位已经追上该版本、`safeToReleaseForReplayLocked` 允许时释放段。`markSealed` 若发现同一段已有不同 `sealedAtDataVersion`，直接 panic，杜绝"封存位置被改写"。

### 第十三步：flush source mode 的 sticky 选择

`UpdateFlushSourceMode` 处理一个容易踩坑的细节：同一个段可能由 write buffer 路径或查询节点 growing 路径刷盘，两条路径统计刷盘字节的口径不同。它只接受 `FlushSourceWriteBuffer` 与 `FlushSourceGrowing` 两种模式；若当前模式不是 Unknown 且与新模式不一致，就直接返回，保持第一次选定的模式不变——这是 sticky 语义，避免一个段在两条路径之间来回切换导致统计口径漂移。切到 WriteBuffer 模式时，它会把 `stat.RuntimeFlushSize` 重置为 `Modified.BinarySize`，再用 `SaturatingAddUint64` / `SaturatingSubUint64` 同步全局 `totalFlushSize` 的差值。这样高水位判断看到的始终是单一口径的刷盘字节。

### 第十四步：删除压力如何归到最早的 L1 段

阻塞 L0 策略的前提是"本地删除已经堆到某个 growing 段前面，需要先把它封掉"。`RecordDelete` 只在 pchannel、vchannel、timetick 都非零且行列字节不全为零时才记；它遍历 `growingL1SegmentsByChannel[key]`，跳过 `CreateSegmentTimeTick == 0` 或创建时间晚于当前删除 timetick 的段，把删除行数与字节累加进 `segmentDeletePressures`。`selectSegmentsWithBlockingL0Policy` 再按 (pchannel, vchannel) 找创建时间最早的 L1 段——因为删除只有排在最前面的段才真正阻塞可见性——然后用 `reachBlockingL0Threshold` 判断行数或字节是否越过阈值，越过就给它打上 `PolicyBlockingL0`。两个配置若为负则整条策略关闭，返回 nil。

### 第十五步：LWM 扫描用最大堆而不是排序

`selectSegmentsUntilLessThanLWM` 先把每段按 `FlushSize()` 装进 `segmentWithBinarySize` 切片，再用 `typeutil.NewObjectArrayBasedMaximumHeap` 按 `binarySize` 建最大堆。循环里每次 `Pop()` 出体积最大的段，把它加进待封列表并从 `restSpace` 里扣掉它的字节，直到总量降到低水位以下或堆空。选最大的段先封，是为了用最少次封存释放最多字节——这跟"每个段都封一点"的均匀策略相反，是有意识的选择。堆而非全排序，是因为多数情况下只需要弹出少数几个段就越过阈值，不必为所有段付 O(n log n) 的排序代价。

### 第十六步：路由时如何区分可恢复与不可恢复

`getSealOperator` 把三种结果分开处理：段不在 `segmentIndex` 里返回 `ok=false`，调用方 `asyncMustSealSegment` 直接忽略——封存是异步的，段可能在这期间已经被注销；段存在但 stats 缺失、或通道执行器缺失，则直接 panic，因为这两个是内部不变量被破坏，不是能靠重试修复的状态。类似地，`segmentFlushWorker.do` 在重试循环里用 `status.AsStreamingError(err).IsUnrecoverable()` 判断错误：不可恢复就打日志后停止，可恢复才按指数退避重试。这种"能恢复的才重试、不能恢复的立刻暴露"的分层，贯穿了整条封存链路。

<figure class="wiki-viz" data-viz="milvus-seal-write-diff" data-kind="state-diff" data-title="封存前后的段可写性差异：GROWING 可分配、FLUSHED 拒绝写入并由新段承接"></figure>

## 一次操作里数据怎么变

下面把一次真实的写入放到放大镜下，看统计与状态在每一步停在哪个位置。设某 L1 growing 段的软目标是 `MaxRows = 100`、`MaxBinarySize = 1 GiB`，当前已写 90 行。用户先提交一批 15 行，随后又提交一批 10 行。每一步都只推进一处状态，读者可以对照后面的 step-machine 图逐帧核验。

| 步 | 动作 | 段状态 | 关键字段 |
|---|---|---|---|
| 0 | 写入请求到 shard 拦截器 | GROWING | `Modified.Rows = 90`，`ReachLimit = false` |
| 1 | `AllocRows` 查 timetick、查状态 | GROWING | `ackSem` 加一 |
| 2 | `SegmentStats.AllocRows` 发现 15 > `RowsCanBeAssign()` | GROWING | 接受这一批，`ReachLimit = true`，`Modified.Rows = 105` |
| 3 | `ShouldBeSealed()` 返回 true | GROWING | 发 `PolicyCapacity()` 信号 |
| 4 | 用户再提交一批 10 行 | GROWING → 拒绝 | `ReachLimit` 为真，返回 `ErrNotEnoughSpace`，`ackSem` 减回 |
| 5 | `assignSegment` 改试其他段、无果 | — | `asyncAllocSegment()` + `ErrWaitForNewSegment` |
| 6 | seal worker 收到信号，路由到分区 | FLUSHED | `Flush` 翻转状态，`UnregisterSealedSegment` 减账 |
| 7 | flush worker 等 `ackSem` 与 `txnSem` 归零 | FLUSHED | `wal.Append(FlushMessage)` |
| 8 | growingruntime 回放 Flush 消息 | sealed | `markFlushed`、`markSealed(DataVersion)` |

这张表读两遍能看到两个设计细节。第一，第 2 步与第 4 步的差别就是软阈值的行为：跨界那批被接受，下一批被拒，段的生命周期因此有个明确的"最后一批"。如果目标是硬上限，第 2 步就得把 15 行拆成 10+5，两半会带着不同的 WAL 位置，恢复与查询都要处理这个裂口；软目标用"略微超出"换掉了整个拆分协议。第二，第 6 步与第 7 步不是一回事：状态翻转发生在发信号的执行器侧，Flush 消息要等飞行写入确认后才进 WAL；中间这段时间消费者仍按 growing 段处理，但因为分配器已经不再给它新行，不会有新的数据写进来。

再看恢复场景。若进程在第 2 步之后、第 3 步之前崩溃，`ReachLimit` 作为运行期字段不会写进恢复元数据。重启后 `NewSegmentStatFromProto` 用持久化的 `ModifiedRows` 与 `ModifiedBinarySize` 重建统计，此时 `Modified.Rows = 105 > MaxRows = 100`，`isOverAssignmentTarget()` 为真，`ShouldBeSealed()` 照样返回 true；`RegisterSealOperator` 里的 `notifyToSealSegmentWithCapacityPolicy` 会立刻把它扫出来封存。这就是"运行期标志可丢、持久化统计不能丢"的实际收益。

最后看多通道并行的情形，对应第二张 timeline-gantt 图。pchannel A 的分区在时刻 t1 攒满一个段并发出封存信号，pchannel B 的分区因为写入速率较低，到 t3 才到线；两个通道各自维护 `sealOperators` 与 `pchannelIndex`，封存信号带着自己的 `SegmentBelongs` 路由，不会互相等待。全局只有一个共享的 `totalFlushSize` 与高水位阈值，它决定"整体压力太大时再挑几个段加封"，但不要求所有通道同时到达同一水位。换句话说，段封存是每通道局部决定的事件，高水位只做全局调节，不是全局同步点。

## 关键取舍

### 软目标 vs 硬上限

把目标做成软的，代价是段可能略微超过配置的行数或字节数，收益是不用把一批不可拆的写入切成两半，也不用为"刚好差一行"设计复杂的拆分协议。对向量写入来说，批内行往往共享同一个 schema 与时间戳，拆开反而会引入更多边界情况。

### 可丢的异步通知 vs 同步封存

`sealNotifier` 满就丢，省掉了阻塞写入线程的风险；代价是封存可能延迟到下一次周期扫描。`StatsManager` 因此在注册执行器时与定时器里都主动跑一遍容量扫描，用"多扫几次"换"绝不漏封"。这是一个典型的"提示走快路、正确性走慢路"的设计。

### 不可逆 sealed vs 灵活回退

`Flush` 一翻转就不再接受分配，`markSealed` 遇到冲突数据版本直接 panic。这牺牲了"改主意"的灵活性，换来的是下游可以放心地按 sealed 段建索引、落盘和压缩，不必随时准备处理"这个段又活了"。

## 边界与常见误解

**误解一：以为 `MaxRows` / `MaxBinarySize` 是硬上限。** 它们是软目标，允许一次跨界分配，之后才拒绝后续写入。

**误解二：以为 `ReachLimit` 会被持久化。** 它是运行期字段，恢复时用 `Modified` 与目标的比较重新推导封存结论。

**误解三：以为封存等于立刻把数据写成对象存储文件。** 这里发生的是状态翻转与 Flush 消息追加，真正的落盘在下游路径。

**误解四：以为封存通知必须送达。** `sealNotifier` 满时静默丢弃，周期扫描是兜底。

**误解五：以为 Flush 消息可以在飞行写入期间立刻追加。** `checkIfReady` 会等 `ackSem` 与 `txnSem` 归零，否则重试。

**误解六：以为 sealed 段还能继续接写入。** `AllocRows` 只认 GROWING 状态，否则返回 `ErrNotGrowing`。

**误解七：以为 `sealedAtDataVersion` 可以被后续消息覆盖。** 同一段收到不同版本会直接 panic。

**误解八：以为高水位是固定字节数。** `growingBytesHWM` 由比例乘以机器内存数得出。

**误解九：只有写满才触发封存。** 还有生命周期、空闲、阻塞 L0、节点内存与 DDL 栅栏等策略。

**误解十：高水位通知一到就只封一个段。** `notifyToSealSegmentUntilLessThanLWM` 用最大堆连续挑最大的段，直到总量降到低水位以下，可能一次封好几个。

**误解十一：时间策略只按一种时长判断。** L1 同时看最大存活与空闲加最小体积，L0 只看最大存活；等级不同，尺子不同。

**误解十二：`growingL1SegmentsByChannel` 只是索引。** 它把删除压力归到每个 (pchannel, vchannel) 上，`selectSegmentsWithBlockingL0Policy` 靠它找创建最早的 L1 段来封存。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/streamingnode/server/wal/interceptors/shard/stats/stats_manager.go` | `StatsManager.AllocRows` / `UnregisterSealedSegment` | 统计判定、发通知与封存后减账 |
| `internal/streamingnode/server/wal/interceptors/shard/utils/stats.go` | `SegmentStats.AllocRows` / `ShouldBeSealed` | 软目标、跨界分配与恢复期推导 |
| `internal/streamingnode/server/wal/interceptors/shard/stats/stats_seal_worker.go` | `sealWorker.loop` / `asyncMustSealSegment` | 五路事件循环与信号路由 |
| `internal/streamingnode/server/wal/interceptors/shard/shards/segment_manager.go` | `segmentAllocManager.AllocRows` / `Flush` | 分配闸门与 FLUSHED 状态翻转 |
| `internal/streamingnode/server/wal/interceptors/shard/shards/segment_flush_worker.go` | `checkIfReady` / `doOnce` | 等待飞行写入并向 WAL 追加 Flush 消息 |
| `internal/streamingnode/server/wal/vchannel/growingruntime/segment.go` | `markFlushed` / `markSealed` | 回放后的 flushed 与 sealed 标记 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：`stats_manager.go`、`stats_seal_worker.go` 与 `segment_flush_worker.go` 的出处。
- [Milvus 架构总览](https://milvus.io/docs/architecture_overview.md)：StreamingNode、WAL 与 DataNode 的职责划分。
- [Milvus compaction 文档](https://milvus.io/docs/compaction.md)：sealed 段后续如何被压缩与清理。

## 与主核 / AI 的关系

主核 `engine/db/` 用 WAL 与 buffer pool 管理脏页刷盘，Milvus 把同样的职责拆成"统计判定 → 异步信号 → WAL 消息 → 下游标记"四段。对照这一页，六条工程启示：

1. **软阈值要考虑不可分割的工作单元。** 让 agent 设计限流或分批策略时，明确"允许一次跨界"比"硬切一批"更少边界情况。

2. **运行期标志必须能从持久化状态重建。** `ReachLimit` 丢失后靠 `Modified` 与目标重算，让 agent 设计恢复逻辑时区分"提示字段"与"可推导事实"。

3. **快路可以丢，慢路必须全。** 有界通道加周期扫描的组合，让 agent 在高并发路径上既保延迟又保最终一致。

4. **顺序一致性优先于立即完成。** Flush 消息必须排在飞行插入之后；让 agent 设计消息流水线时，显式等待计数器归零比事后修复乱序便宜得多。

5. **把状态机的约束写进访问器。** `SealPolicy()` / `GetFlushedStat()` 在非 FLUSHED 状态直接 panic，让误用立刻暴露而不是悄悄产生脏读。

6. **不可逆操作要有唯一的落点。** 状态翻转只发生在 `Flush`，sealed 标记冲突直接 panic；让 agent 把"不能回头"的决定收敛到一个函数。
