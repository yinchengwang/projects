---
project: milvus
feature: timetick-ack-boundary-visibility
title: TimeTick、已确认边界与查询可见性
page_type: feature
schema_version: 2
refs:
  - path: pkg/mq/msgstream/msg.go
    symbols: [TsMsg, BaseMsg, InsertMsg, DeleteMsg, UpsertMsg, TimeTickMsg, Marshal, Unmarshal, CheckAligned]
  - path: pkg/mq/msgstream/unmarshal.go
    symbols: [UnmarshalDispatcher, ProtoUnmarshalDispatcher, ProtoUDFactory, NewUnmarshalDispatcher]
  - path: pkg/mq/common/message.go
    symbols: [GetMsgType, GetMsgTypeFromRaw, MsgTypeKey]
  - path: pkg/streaming/util/message/message_type.go
    symbols: [MessageType, MessageTypeTimeTick, MessageTypeInsert, MessageTypeDelete, MessageTypeTxn, MessageTypeFlush, MessageTypeCreateSegment]
  - path: pkg/streaming/util/message/properties.go
    symbols: [CheckIfMessageFromStreaming, messageVersion, messageTypeKey]
  - path: pkg/streaming/util/message/message_impl.go
    symbols: [messageImpl, MessageTypeWithVersion, Payload, decodePayload, Properties]
  - path: pkg/streaming/util/message/reflect_info.go
    symbols: [NewInsertMessageBuilderV1, NewDeleteMessageBuilderV1, NewTimeTickMessageBuilderV1, MutableInsertMessageV1, ImmutableDeleteMessageV1]
  - path: pkg/streaming/util/message/specialized_message.go
    symbols: [SpecializedImmutableMessage, Header, Body, MustBody, decodeProtoB]
  - path: pkg/proto/messagespb/messages.pb.go
    symbols: [InsertMessageHeader, DeleteMessageHeader, TimeTickMessageHeader, PartitionSegmentAssignment, SegmentAssignment]
  - path: internal/proxy/dml/task_upsert_streaming.go
    symbols: [UpsertTask, appendUpsertAttempt, packInsertMessage, packDeleteMessage]
  - path: internal/proxy/dml/task_insert_streaming.go
    symbols: [repackInsertDataForStreamingService]
  - path: internal/proxy/dml/task_delete.go
    symbols: [repackDeleteMsgByHash]
  - path: internal/streamingnode/server/wal/vchannel/growingruntime/dispatch.go
    symbols: [dispatchMessage, applyInsertMessage, applyLiveDeleteMessage, applyDeleteRequest]
  - path: internal/streamingnode/server/wal/vchannel/growingruntime/segment.go
    symbols: [applyDelete, deleteTimestampsFromRequest, insertTimestampsFromRequest]
---

# TimeTick、已确认边界与查询可见性

## 先讲个场景

应用刚完成一批写入，紧接着用高一致性查询寻找新向量，却被要求稍后再试，或者一直等到超时。写入请求已经返回成功，看到新数据竟还要等另一个维度进展：消费端有没有把持久化或删除处理到某个业务时间刻度、查询节点有没有更新自己的可服务边界。Milvus 把两类问题分开：`TimeTick` 是先推进一个已确认的时间前沿，再把边界告知消费者；查询请求带自己的保证时间戳，查询节点才决定能否开始读取。本文以本机的流式 WAL 水位、`shardDelegator` 查询视线和等待队列为例，解释这条等待从哪里来。`rootcoord` 的经典周期广播是另外一套实现，不会把两套参数或步骤混为一谈。

还有一个细微差别常导致误诊：业务把一条记录的确认时间交给后续请求，查询节点尚未收到这个版本，计算就不能沿用旧的边界批准它。可服务前沿等待带来的是安全条件，而不是新增索引或模型的效果；确认已到数据库的另一环节，也不能把应用对服务状态的猜测代替它。

## 一句话职责

有界的 tick 组织把已确认的变更汇入一个按序时间边界，并为消费者建立可追赶的起点或增量。查询节点按同一语义更新自己的 `latestTsafe`，让请求在需要更新的保证边界时等待；tick 是进度信号，不是“发了多少行”“已经刷了几次段”或成功的网络调用次数。

## 机制是什么

### tick 的来源与可信进度

`pkg/mq/msgstream/msg.go` 的 `TimeTickMsg` 把 `BaseMsg` 与 `*msgpb.TimeTickMsg` 嵌在一起。传统反序列化还会把信封基类时间复制到该消息的 `BeginTimestamp` 与 `EndTimestamp`。新版 `NewTimeTickMsg` 用 `NewTimeTickMessageBuilderV1` 准备空专用头、仅含基类信息的 tick 体，并在外围 `WithTimeTick(ts)`、`WithLastConfirmed(...)`，使用 `WithAllVChannel()` 与可选的 `WithNotPersisted()`。读取该类界限时，要声明看的是记录包装值、头还是体；这些不是同一个解析口。因此仅看时间里出现一项 `ts`，不能认定它已被日志持久保存。当前 `timeTickSyncInspectorImpl` 分别产生非持久心跳与持久边界，二者承担不同作用。

### 一次 Tick 的承认接口

`timeTickAppendInterceptor` 在写入经过 WAL 时挂上时间。普通消息向 `AckManager` 申请一档时间和 `LastConfirmed` 依赖；非 tick 故障可把该项 Ack 标错，记录随后才有机会被告知下游。`timeTickSyncOperator.sendTsMsg` 先调用 `syncAcknowledgedDetails`，用 `ackManager.SyncAndGetAcknowledged` 读已承认的详情，从聚合表获取 `LastAllAcknowledgedTimestamp()` 和 `EarliestLastConfirmedMessageID()`。水位信息至少依赖所有早期已承认消息的进度，不能仅采一个最新请求的局部最大时间。

### 当前订阅者如何拿到边界

老式 `MqTtMsgStream` 可以通过使用 tick 来合批，新版查询的管道仍可以看到删除记录、给更新排水并推进 `latestTsafe`。它们不是同一个组件，但都要求完成到边界所覆盖的内容，再做出可以依赖这个时间的观察。观察时需要说明是哪一层的 tick：队列记录里的缺口代理 WAIT、节点已发布视图、已刷写的内容或查询的 `GetTSafe()` 都是不同的值。

## 数据结构长什么样

一张表不足以说明边界，因为它同时属于生产确认、消息存在和可读区间三种账。下表按查看的责任主体引出各状态的字段归属。第一行先确定某条 tick 记录的含义，再看内部确认聚合怎样挑出可作为 tick 的值。中间两行一旧一新，故意并列，便于区分批量 API 的内存位置与当前查询节点的时间前沿。最后一行提示，即使某类查询的时间供应变量不存在，它也会以不同输入取得装载后的版本，不能将这里的通用路径硬套给所有集合。对外查询时，`waitTSafe` 的结果与被调用方的后续解码、段落排水和 MVCC 过滤有不同作用；表里的值要带回对应的对象上下文，而不可只按一个整数名交换。

| 层次 | 持有的状态 | 用来解释什么 |
|---|---|---|
| tick 记录 | 记录级 `TimeTick` 与 `lastConfirmed`，正文的基类时间，`_v` 等属性；`IsPersisted` 反映持久提示 | 哪个消费者从该条开始可以直接定位；未持久心跳能否作为长期恢复依据 |
| 生产者与运维内表 | `AckManager` 的在途 acker；`ackDetails` 聚合；`lastPublishedTick` | 哪种记录已被承认、何种记录需要下一轮边界、何时不需重发旧边界 |
| 老式批客户端 | `chanMsgBuf`、`chanMsgPos`、`chanTtMsgTime`、`lastTimeStamp`；批级起止时间及消息位置 | 每条虚拟通道在哪个 tick 前收到了哪些对象、下一批从哪里继续 |
| 查询服务面 | `shardDelegator.latestTsafe` 原子值，及与 `tsCond` 关联的等待；`GuaranteeTimestamp` 与 `MvccTimestamp` | 查询保证到了哪一时刻；页面快照与等待什么版本允许多少范围可见 |
| 外部集合特例 | `skipStreamingForExternalTable` 分支返回最大时间，不执行普通流等待 | 这类集合根据刷新后的清单取得旧删除信息，不拿低保证时间绕过装载数据 |

注意这里没有一张“每条记录必须配一张时间表”的通用存储格式。旧消费批本身的 `BeginTs`、`EndTs` 是一种汇总，实际位置则按被读的 consumer 分组。较新的记录把时间连在不可变消息与持久化承认机制上。`lastPublishedTick` 单个整数有单调记录作用，不能替代所有 acker、查询 lags、消息与偏移。核对时间戳来源时，应指出对象究竟在生产者承认管理表、消息信封，还是查询节点该分片的可服务状态；不同对象的生存时间和推进规则互不接管。

## 怎么实现的

### 写出边界前先把签收收拢

运行入口是 `SyncWithQueryBarriers`。它先取得 `TimeTickSyncMu`，此锁把同步操作串行化；检查 WAL 已关或已 fencing 后回到 `sendTsMsg`。如果 `ackDetails.Empty()`，这一轮不产生 watermark，因为尚无已承认的详情。这与“系统按时必须盲增一个数字”不同。`syncAcknowledgedDetails` 调用失败会告警，仍把能取到的详情加入；这次快照是否反映完整集群的所有事项，还要看确认失败是否被上层判出，而不能单看该函数没返回错误。

`AckManager` 为 append 分配的时间不只是递增标尺。未承认的在途条目可以先占一个临时档位，错误 Ack 会反馈到数据了结状态。tick 本身和某些附近的屏障消息触发 `CleanupTxnUntil`，tombstone 管理器也 `Advance` 到该时间，以清除已过边界的旧事务记录。这些是生产者处理事务状态的局部作用；本节不把“清理本节点的 tombstone”与“已经物理删掉所有数据”混写。

### 由已确认前缀挑一个值，而非随意播当前钟表

`sendTsMsg` 输出的 `ts` 来自 `LastAllAcknowledgedTimestamp()`，依赖 ID 来自 `EarliestLastConfirmedMessageID()`。前者回答哪些先前进度已足够承认，后者给老读者一个不早于它所依赖的位置的恢复起点。如果只取成功条目的最大时间，先前失败的较低时间会被越过，滞后消费者重新追赶就失去明确起点。发到 WAL 时 `NewTimeTickMsg` 带上这组值；若本次有 `queryBarriers`，还构造 `NewMVCCBarrierMessageBuilderV2`，头记目标 vchannel 列表、时间仍是这个 `ts`，通过同一次同步把查询需要的前沿写入日志。

`sendTsMsgToWAL` 在追加前用 `MVCCManager().QueryMVCC().Publish` 发布查询目标；源码注释说已确认数据构成完整持久前缀，边界可在运行期完成前被看到，查询仍等运行期可见。这里不能简化成“所有消费者收到 tick 就立刻拥有一致的数据”。追加返回后，`WriteAheadBuffer.Append(msgs, tsMsg)` 加入数据与边界对象，ackDetails 清空并记录 `lastPublishedTick`；任一步途中的错误也要独立处理，不能将写入本地缓冲当成已经抗断电。

### 周期、持久与有界追赶是三个不同的限制

`inspector/impls.go` 的 `background` 根据 `ProxyCfg.TimeTickInterval` 建定时器，默认配置项为 `proxy.timeTickInterval`，单位毫秒、默认 200；每轮遍历已注册的 pchannel 的同步操作者，执行 `asyncSync`。`maybeForcePersistedSync` 用 `DataNodeCfg.SyncPeriod` 判断距离上次持久触发是否达界，后者来自 `dataNode.segment.syncPeriod`，默认 600 秒；到界时先请求持久 tick，未到界请求非持久心跳。源码注释解释这个顺序：每个 pchannel 同一时间只允许一次在途同步，若先启动心跳可能占据名额；一次持久的请求也是完整同步，可带出最新 ack 信息。

这并不等于每个 200ms 都刷盘。`sendTsMsg` 还会根据 acknowledged details 是否带有非持久消息及调用传入的 `forcePersisted` 决定本次 `persist`，并在 `sendTsMsgToWAL` 用 `WithNotPersisted` 标注不需要落盘的心跳。`NewTimeTickMsg` 同样接收 `persist` 决定是否设置该标记。`dataNode.timetick.interval` 默认 500 是另一项旧式适配设置；`proxy.timeTickInterval` 的间隔是调度，非每次追加的完成时限，不应相加成自由选择的端到端时延。

### 多输入的 tick 到达节奏不同，旧合批先等齐再继续

`MqTtMsgStream.consumeToTtMsg` 运行一个底层 consumer；它记录各个消息，在看到 `MsgType_TimeTick` 时设置对应 `chanTtMsgTime` 并退出这一轮。它给单轮读取套 3 秒定时，超时就退出本轮等待，不意味着该信道已收到新的 tick。`allChanReachSameTtMsg` 统计 `chanTtMsgTime` 的值数量：若当前各信道的 tick 相同，清除同步标记并返回此值；若不同，只把标记置于已到最大时间的人，下一轮不必再拉它们，只让落后者读。若所有时间值相同但仍不大于上次 `lastTimeStamp`，合批循环继续等待。这个代码对齐的是已有各条消费者目前到达的 tick，而不是自行创造最大时间就推给业务。

### 边界后的批保留起点，没读完的部分留到下一轮

`bufMsgPackToChannel` 一次默认用所有输入 consumer，直到 `continueBuffering` 拒绝扩展或 `DropCollection` 强制结束。它按本轮 `currTs` 把记录时间不大于它的旧消息加入 `timeTickBuf`，更后的留在 `tempBuffer` 等下次；记录的 `TimeTick` 自身不加入普通业务数组。每个被读到的 consumer 记一份新的开始位置：还有未来消息就取那条的首位置，否则取 tick 本身的位置。新批的 `BeginTs` 来自之前 `lastTimeStamp`，`EndTs` 为 `currTs`，还可以合并时把每段起止位置带给上层。

`continueBuffering` 的启用项为 `EnablePursuitMode`、`PursuitLag`、`PursuitBufferSize`、`PursuitBufferTime`，配置位于 `MQCfg`。追批时尚待整理的数据量超过配置大小、已等待时间耗尽或首个 tick 为零就停止扩展；tick 太落后于当前物理时间还要看是否超过追批门槛才能继续。可见这里衡量的是 MQ 批大小与追赶时间，不是整张对象的磁盘水位。

### 拿到并确认的消息与交给上层并不在同一时刻

`continueBuffering` 若查到追批功能未开启，则直接不继续，不能把它解释为“开着就会自动消除所有重复或缺口”。`consumeToTtMsg` 看到 tick 后给已取对象 `Ack`，而 `bufMsgPackToChannel` 再参与把批推进；二者不是同一时点。尤其是在缓存 `receiveBuf` 或业务任务中仍有对象时，不宜把生产者成功边界下推成远端提交。

### 边界到达查询节点后，由本地可服务前沿门控

新版 `growingruntime.dispatchMessage` 将数据写入增长段或对旧版本应用删除；`querynodev2` 的排水由 `filter_node` 和 `delete_node` 配合，删除批按已见时间顺序交 `ProcessDeleteBatches`。这里的 `latestTsafe` 是查询侧的原子时间边界；`UpdateTSafe(tsafe)` 若收到不比当前值大的时间就返回，否则加锁设值和广播唤醒等待者。`sd.waitTSafe` 先看当前值是否已够，不够检查降级和超大滞后，再围绕条件变量等下一次更新；停顿达到配置上限会以可重试错误结束等待，而不是假装返回满足的保证。

`timeTickSyncOperator.SyncWithQueryBarriers` 中目标集合是特定 vchannel 的进度请求，不是把某一查询的 `GuaranteeTimestamp` 塞进数据 WAL 冒充业务时间。`inspector` 会记录查询 barrier 的目标、完成并唤醒。源码 `inspector.go` 明确 `EnsureBarrier` 返回意味着对应目标确认已公布到 WAB，**不等待下游消费**；`SyncWithQueryBarriers` 返回值是已发布的 VChannel frontiers，也不充当消费水位。因此后端同步协作为上游加快边界，真正阻塞读的主体仍是查询节点检查自己的可服务时间。

### 无数据与服务故障让水位可以停止

`sendTsMsg` 的注释与源码都保留空 ackDetails 不发布新边界的路径，这意味着边界有进展需要承认动作，不是仅有 CPU 时刻。`timeTickSyncOperator` 保留 `lastPublishedTick`、积极记录确认失败并要求重新推进；`QueryNode` 的 `waitTSafe` 对 lag 与 stalls 都可报错。`UpdateTSafe` 即使被调用，也仅允许增大，所以迟到的小 tick 不能将已经承诺的读取边界倒退。对比监听：等的是本地条件满足，没人保证一次广播即可直接解除全部查询等待。

### 为什么不能把所有 TimeTick 稳妥地忽略

老式 `MqTtMsgStream` 需要 `isDMLMsg` 识别删除与插入、把相同业务 ID 重复出现的插入/删除剪掉，均是合批与处理视图；它不吞掉所有同 ID。新版 `dispatchMessage` 的局部 default 不处理 `MessageTypeTimeTick`，更不能得出结论说 tick 无使用者；其推进、ack、特殊对象处理与查询侧边界由其它模块维护。对一张表判断新写入能不能看见，还要考虑 MVCC 所依据的版本与已经可见的数据范围，这是保证时间的作用点。

## 一次操作里数据怎么变

把一次写入放回时间线，不只是等待 T 被编码成一条 tick 通知。写入先在写入面成为带承认条件的项，若干先行项可能处于不同成功、错误或尚未认可的状态。同步者不越过尚未确认的低位。于是它形成的前沿可能停在 T 之前；接收方看到进度前移了也不意味着这一批的数据全部到了，尤其当直到下一条消息的确认才达到要求的边界。读者携带的保证时间不同时，在同一时刻可能一个请求已在读，而另一个还等待，不稳定不是必然因数据丢失。

当一条较新 tick 到来并让查询边界达到 T，查询节点才可继续向目标段索要可服务版本。旧有插入和删除的可见性由版本过滤显式处理，结果不应以集合中记录数量变大作为水位证据。如果前沿被更新后仍读不到，需另查是否版本范围、字段过滤、段是否服务或加载期间的数据就绪等；这些检查不能靠继续提升 producer 的 tick 数值代替。

即使下一次正常推进，也只会为后面的查询放宽时间门槛。在往回指定 MVCC 快照的页内，边界已经达到新的时间并不会抹去历史约束。因此可以同时存在“全局最新内容可读”和“这次页面仍按旧时间观察”的两种实际现象。

设普通写入在时间 T 得到确认，T 之前部分记录仍有未完成 Ack，另一边有 T 之后的新请求已经分配位置。同步操作者只取一个早于 T 的 wholly acknowledged tick，并把当前查询所需 barrier 目标附在这轮同步上。此时 T 的消息存在也不意味着边界达到 T。消费者收到较早 tick 后可能释放了前置批；查询若保证 T，看到 `latestTsafe` 没过 T，就进入等待，不能把提交当成已经超过自己的可服务前沿。

进一步等到后续诚实 Ack、重新聚合，tick 才可能增到 T 或更大；写入缓存和 query 侧的可用间隙获推进。若查询已获得满足的目标，旧删除与新插入依据同一个版本时间判断，而无需给每行各自造一排 time tick。若条目的 Ack 因重试而重复，边界所表达的是承认的进度；它不能证明批里某个业务主键只处理过一次。若消费者提前 Ack 而尚未持久化，返回的早边界也不能自行补上那个缺口；对存储正确性的保证只能在各阶段承担。

## 关键取舍

周期同步将有界 tick 与提交失败/慢消费分开，读端用等待目标而不是无限读取变强的物理时钟。它能防止把尚无确认的最大时刻当成已完成，但没进展时可能等待、超时或扩容失败排查。`Bounded` 在代理或 DS 的相应入口涉及对最新 MVCC timestamp 减去 `GracefulTime`，并能向查询节点取下界，最终边界满足请求的时间则是逐请求的。`Eventually` 使用很低占位时间，不意味着代回当前真实钟；这里不把一致性枚举当成本地墙钟的承诺。

把 tick 做成消费者可追溯的有序点，旧批能批量追赶、给下游统一整理删除与插入。代价是缓存和释放点增多，更多水位混在一个类别名称下；代码中的 `latestTsafe`、`lastPublishedTick`、`lastTimeStamp` 不是同一实体的大小号不一，而是不同分工。非持久心跳提高了响应或可观测节奏，却不让持久恢复凭心跳凭空建立。

## 边界与常见误解

- 不能把每个 `proxy.timeTickInterval` 当成必落盘一次的承诺，也不能把默认 600 秒的持久同步周期与默认 200 毫秒的调度混成一个范围。`flush`、删除写段、消费者同步和查询等待需要分别跟踪。
- 当前 WAL 中的 tick 与 `MVCCBarrier` 不是任意排列的两条业务通知。`SyncWithQueryBarriers` 还看 vchannel 目标、空 acknowledgement 与 WAB 发布；`EnsureBarrier` 只承诺包含目标确认已到达 WAB，不等于查询节点已经应用。
- `UpdateTSafe` 的最大值约束说明它一般是单调可服务范围，但降级配置可能让等待返回低于目标；等待也不是无限阻塞，有最大滞后、stall timeout 与 context 错误路径。强一致语义最终通过请求路径的保证和查询节点能力共同满足，不能只靠一句“全局多播已推进”。
- 非持久 tick 仍有推进消息处理或给查询提供信号的作用，不等于它没有下游、也绝不应用于 durable recovery checkpoint。`proxy.timeTickInterval` 与 `dataNode.segment.syncPeriod` 的配置都有具体代码约束，不能只凭数值把调度解释为端到端的最大时延。
- REST 或一致性枚举中的超时、停滞或降级都是需要叠回请求效果的条件。强一致语义最终通过请求路径的保证和查询节点能力共同满足，不能只靠一句“全局多播已推进”。

## 源码落点

经典 tick 消息与 `MqTtMsgStream` 的分批、位置、`Seek` 从 `pkg/mq/msgstream/msg.go` 的 `TimeTickMsg` 和 `mq_msgstream.go` 的 `continueBuffering`、`bufMsgPackToChannel`、`consumeToTtMsg`、`allChanReachSameTtMsg` 读起。新版消息构造在 `internal/streamingnode/server/wal/interceptors/timetick/timetick_message.go`；周期性持久/非持久触发看 `inspector/impls.go`；签收与同步、发布看 `timetick_sync_operator.go` 和 `timetick_interceptor.go`。查询侧读 `internal/querynodev2/delegator/delegator.go` 的 `waitTSafe`、`UpdateTSafe`、`pipeline/delete_node.go` 和 `pkg/util/paramtable/component_param.go` 的参数定义。`f74-rootcoord-timetick-sync.md` 另解释经典 RootCoord 跨角色收集 tick 的路径。

## 参考

[经典 tick 批流与继续缓冲](https://github.com/milvus-io/milvus/blob/master/pkg/mq/msgstream/mq_msgstream.go)、[周期 tick 触发](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/interceptors/timetick/inspector/impls.go)、[已确认 tick 制作与发布](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/interceptors/timetick/timetick_sync_operator.go)、[查询节点保障时戳等待](https://github.com/milvus-io/milvus/blob/master/internal/querynodev2/delegator/delegator.go)、[参数表](https://github.com/milvus-io/milvus/blob/master/pkg/util/paramtable/component_param.go)。按本机代码核对。

## 与主核 / AI 的关系

向量主核的索引和相似度计算不生成 TimeTick；它只按轮到可见的版本与过滤条件执行。查询等待也是数据库服务与代理/协调者的协作，不是模型延迟。AI 应用在提交写入之后马上用高一致性读取，要说明业务期望的是哪份数据版本，不能把模型生成、写入 RPC 成功、WAL 承认与可检索状态视同。对离线知识库，后台批量导入与在线检索的隔离可以借用边界的可观测性，但只能通过源码说明的连接方式实现，不能把强一致请求移入训练循环当极速操作。

<figure class="wiki-viz" data-viz="milvus-timetick-ack-sync-steps" data-kind="step-machine" data-title="从 acknowledged details 到查询可见边界"></figure>

<figure class="wiki-viz" data-viz="milvus-timetick-wait-range-diff" data-kind="state-diff" data-title="保证时间在本地可服务前沿前后"></figure>

<figure class="wiki-viz" data-viz="milvus-timetick-lag-sync-tradeoff" data-kind="curve-plot" data-title="降低目标滞后与更高同步压力"></figure>
