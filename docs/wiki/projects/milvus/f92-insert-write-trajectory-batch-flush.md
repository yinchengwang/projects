---
project: milvus
feature: insert-write-trajectory-batch-flush
title: 插入双入口到统一落盘：小包成批、大包分包的写入轨迹
page_type: feature
schema_version: 2
refs:
  - path: internal/proxy/dml/task_insert_streaming.go
    symbols: [InsertTask, Execute, repackInsertDataForStreamingService, repackInsertDataAtProxyForStreamingService, buildInsertMessageForStreamingService]
  - path: internal/proxy/channelmgr/msg_pack.go
    symbols: [GenInsertMsgsByPartition, getMaxSingleRowSize]
  - path: internal/streamingnode/server/wal/interceptors/shard/shard_interceptor.go
    symbols: [shardInterceptor, handleInsertMessage]
  - path: internal/streamingnode/server/wal/vchannel/module.go
    symbols: [VChannelRecoveryModule, handleInsertMessage, requestPersistThrough]
  - path: internal/streamingnode/server/wal/vchannel/segment/insert_message.go
    symbols: [InsertBatch, BuildInsertBatches, forEachSegmentInsertMessage, forEachSegmentInsertMessageFromInsert]
  - path: internal/streamingnode/server/wal/vchannel/segment/view.go
    symbols: [SegmentView, ObserveInsert, FlushInsertChunk, RequestPersistThrough, requestPersistThrough]
  - path: internal/streamingnode/server/wal/vchannel/segment/insert_buffer.go
    symbols: [writeOnlyInsertBuffer, appendMessage, flushPack, takeAll, Messages]
  - path: internal/streamingnode/server/wal/vchannel/segment/flush_policy.go
    symbols: [flushPolicy, writeOnlyFlushPolicy, dynamicWriteOnlyFlushPolicy, ShouldFlush]
  - path: internal/streamingnode/server/wal/vchannel/segment/pack_writer.go
    symbols: [growingBulkPackWriter, NewBulkPackWriter, FlushInsertBuffer, buildGrowingInsertData, writeGrowingBulkPack]
  - path: internal/streamingnode/server/wal/vchannel/segment/task.go
    symbols: [flushL1BufferTask, commitL1SegmentTask, newFlushL1BufferTaskLocked]
  - path: pkg/util/paramtable/service_param.go
    symbols: [ServiceParam, WALMaxMessageSize]
  - path: pkg/util/paramtable/quota_param.go
    symbols: [MaxInsertSize]
---

# 插入双入口到统一落盘：小包成批、大包分包的写入轨迹

## 先讲个场景

一个应用把一行嵌入向量随时写进来，一次一条，请求很小但很密；另一个应用每批灌入几万行，请求本身很大。如果前者每来一条就在对象存储里写一个文件，写放大和元数据数量会失控；如果后者被拆成上万个独立请求逐条走完整流程，开销又集中到每条的往返上。真实系统里，这两种流量最终落到同一个存储格式：都是某个增长段里的一段列式数据，最后经同一个打包写入器落成 binlog。

先说清楚一个事实，免得一开始就抱有错误预期：当前仓库里**没有**一个按固定时间窗口攒够才提交的独立写入引擎，也没有名为 `BatchWriter`、`StreamingWriter` 之类按入口分类的双实现。两条入口在 Proxy 入口处就已经合并为同一种消息——`InsertTask.Execute` 把一次插入请求整理成一个或多个 WAL 消息发出；大批量在 Proxy 被按消息大小切分成更小的消息，小请求则各自是一个消息。到了 StreamingNode，消息被同一个缓冲结构接纳，由同一条阈值策略决定何时落盘。所谓“统一”，指的是落盘路径、列式格式与打包写入器完全共享，而不是两种不同 API 归一。

<figure class="wiki-viz" data-viz="milvus-insert-two-entry-funnel" data-kind="graph-relate" data-title="两条写入入口汇聚到同一条落盘路径"></figure>

## 一句话职责

把一次插入请求从 Proxy 的列式字段数据变成若干条带时间戳、渠道与段归属的 WAL 消息；StreamingNode 不区分消息来自小请求还是大请求的切分结果，一律按段积累进 `writeOnlyInsertBuffer`，达到配置的行数、字节数或年龄阈值时封成一个块，交给 `growingBulkPackWriter` 编码为同一种 binlog。条目切分和落盘打包解决的是两个不同层面问题：前者控制单条消息在传输与日志侧的大小，后者控制对象存储上的文件数量。

## 机制是什么

### 大批量先在入口被“摘断”

在 Proxy，`InsertTask.Execute` 根据请求是否带分区键走 `repackInsertDataForStreamingService` 或 `repackInsertDataWithPartitionKeyForStreamingService`，后者按哈希把行分到不同渠道的行偏移。每个渠道再调用 `repackInsertDataAtProxyForStreamingService`：它通过 `GenInsertMsgsByPartition` 把属于该渠道、该分区的行偏移切成不超过阈值的一批批，每批生成一个 `msgpb.InsertRequest`，再经 `buildInsertMessageForStreamingService` 包成一条 `message.MutableMessage`。这就是“批”在写入轨迹里的唯一形态：一批行对应一条 WAL 消息，消息体仍是一段连续的列式字段。

### 切分阈值与单行上限是两回事

`GenInsertMsgsByPartition` 里有两个数：`PulsarCfg.MaxMessageSize` 在注释里被称为跨 WAL 的打包阈值，无论后端是什么 WAL 都用它决定一“批”加到多少就收手；另一个是通过 `getMaxSingleRowSize` 查到的**后端硬上限**——Pulsar 是 `maxMessageSize`，Kafka 是 `ProducerMessageMaxBytes`，Rocksmq 与 Woodpecker 返回零、表示没有覆盖单个条目的硬限制。只有当后端有硬上限且**单行**就达到它时才报 `ErrParameterTooLarge`；跨 WAL 阈值本身不拦截单行超限——单行超过阈值但后端没限制时，它自己成一批，照常发出。

### 打包之后再按需二次二分

`repackInsertDataAtProxyForStreamingService` 在调用 `GenInsertMsgsByPartition` 时传的 `segmentID` 是零。批切好、封装完，函数检查 `msg.EstimateSize()` 是否超过 `pulsar.maxMessageSize`，仅在消息同时携带 `partialUpdateCAS` 或启用了幂等结果（`carriesUnbudgetedMetadata`）时才考虑二次拆分。原因写在注释里：`EstimateSize` 只算了列数据，行号、时间戳、protobuf 封装与这两类附加元数据都没算入切批所依据的预算，普通插入的超出是设计内的余量；幂等结果每条主键都带、大小随行数增长，不加处理会在启用幂等后确定性失败。二次拆分按行偏移对半切开、递归重做，直到单行消息仍超限则报错。

### 网关不做的消息级工作交给后续环节

Proxy 下发的消息头里 `SegmentID` 是零，注释明确写着“段由 StreamingNode 分配”。在 StreamingNode 的 `shardInterceptor.handleInsertMessage` 里，消息先过 Schema 版本校验（不匹配返回 `NewSchemaVersionMismatch`），再对头的每个分区构造 `AssignSegmentRequest`，用这个分区在 Proxy 估出的行数、二进制大小和时间戳向 `shardManager.AssignSegment` 要一个段号，把结果填进 `PartitionSegmentAssignment.SegmentId`，再交给后续追加。分配时遇到“时间戳太旧、等待新段、被栅栏挡住”都会以 `ErrRedo` 让这条消息重新来过，所谓“段在写入侧按需延后决定”体现的正是这个交接点。

### 消费侧把消息重组成缓冲

已经追加的消息经过 WAL 复制后，由 `VChannelRecoveryModule.ObserveMessage` 取走。对插入，`handleInsertMessage` 调用 `BuildInsertBatches`，把一条消息按目标段聚合成 `map[int64]InsertBatch`；一个段得到一个 `InsertBatch`，含时间戳、若干分配记录、总行数与总二进制大小。对每个段调用 `SegmentView.ObserveInsert`：先记录元数据（`CheckpointTimeTick` 与被修改的行数、字节数、最后修改时间），再把消息追加进 `writeOnlyInsertBuffer`。**同一条消息无论来自 Proxy 的哪条入口，在这里都不再有任何区别**：缓冲不记录它是“流式小包”还是“批式大包”，只记消息数、行数、字节数与首末时间戳。

### 阈值有行数、字节和年龄，前两者默认不启用

`ObserveInsert` 每追加一条就调用 `flushPolicy.ShouldFlush(s.pending, batch.timeTick)`。默认的 `dynamicWriteOnlyFlushPolicy` 每次都从 `paramtable` 读两个配置——`dataNode.segment.insertBufSize`（默认 16 MiB）作为 `maxBytes`，`dataNode.segment.syncPeriod`（默认 600 秒）作为 `maxAge`；它构造一个 `maxRows=0` 的 `writeOnlyFlushPolicy`，因此**默认策略按行数不触发**；行数上限只能由调用 `newWriteOnlyFlushPolicy` 的测试或定制路径给出。`ShouldFlush` 在缓冲非空的前提下检查三项：行数达到正上限、字节数达到正上限、或“当前时间戳的物理时间减去缓冲首条消息的物理时间”严格大于最大年龄。任一条成立就 `newFlushL1BufferTaskLocked()`，把当前缓冲整体取走封块。

### 缓冲到文件之间是编码，不是再一次选择 writer

被取走的缓冲成了 `flushPack`，其中带着节点分配元数据、集合与分区、段与渠道、首末时间戳、行数、字节数与消息序列。`FlushInsertChunk` 找到与目标时间戳匹配的块，调用 `PackWriter.FlushInsertBuffer`。`growingBulkPackWriter` 先 `buildGrowingInsertData`：把每段的消息解成 `InsertRequest`，用包里保存的时间戳覆盖其内部的时间戳字段，对缺少函数输出字段的旧消息用本地的 `functionStore` 补算嵌入或分析结果，再经 `writebuffer.PrepareInsert` 准备成 `storage.InsertData`。随后按存储版本选定底层打包写入器写 binlog，回传的 `flushResult` 带着 binlog、统计与清单路径。

## 数据结构长什么样

### 从请求到消息：三层都在描述同一批行

| 层次 | 结构 | 关键字段 | 它管什么 |
|---|---|---|---|
| 请求 | `msgstream.InsertMsg`（请求的 `InsertRequest`） | `FieldsData`（列式字段）、`NumRows`、`Timestamps`、`RowIDs`、`HashValues` | Proxy 预处理得到的整批行的列式表示 |
| 消息头 | `message.InsertMessageHeader` | `CollectionId`、`SchemaVersion`、`Partitions`（每项带 `PartitionId`、`Rows`、`BinarySize`、`SegmentAssignment`） | 这一条消息属于哪个集合、哪些分区、落哪个段、占多少行与字节 |
| 落盘缓冲 | `writeOnlyInsertBuffer` | `entries []message.RetainedImmutableMessage`、`fromTimeTick`、`toTimeTick`、`rows`、`binarySize` | 段内已接纳但尚未封块的消息与累计量 |

`InsertBatch` 是消息进入段视图前的中间形态：`timeTick`、`assignments`、`rows`、`binarySize`，一个段一个。`writeOnlyInsertBuffer.appendMessage` 在列表为空时把第一条的时间戳设为 `fromTimeTick`，每次都更新 `toTimeTick`，累加行数与字节数，并把消息的保留句柄追加进去。`flushPack()` 把这些字段原样搬进封好的包，`reset()` 清空，`takeAll()` 返回一份副本并重置原缓冲——这就是“封块”的数据动作。

把 `writeOnlyInsertBuffer` 的七个字段放一起看，能看出它同时服务三件事。`entries` 是数据本身，保存的是带引用计数的保留句柄而不是裸消息，保证它们在被封进块、等待写盘或被重试重用时不会因为 WAL 截断而被释放；`Messages()` 把它临时展开成 `[]message.ImmutableMessage` 供传入 `flushPack` 与打包使用，注释里保留了“这里只借用底层数据、读方不得改写”的要求。`rows` 与 `binarySize` 是封口的判据来源，前者来自 `ObserveInsert` 累加的 `InsertBatch.rows`（由头的分区行数汇总而来），后者同理；二者在全生命周期只增不减，直到 `takeAll` 之后新缓冲从零开始。`fromTimeTick` 与 `toTimeTick` 是时间范围的边界：首条写入时记下前者，以后每条都刷新后者，封块时把它们写进 `flushPack.FromTimeTick`、`ToTimeTick` 以及 `syncPack.WithTimeRange`，从而块在日志轴上是一个连续闭区间。`persisted` 则是状态位的角色：它由 `FlushInsertChunk` 成功写入后挂上来，在下一次对同一块的重试中被直接读取，让“已写进对象存储、但还没向协调者成功发布”的这段中间态不必重新编码。

### 阈值策略的两个实现

`flushPolicy` 接口只有一个方法；`writeOnlyFlushPolicy` 是纯函数式的三参数策略（`maxRows`、`maxBytes`、`maxAge`），`dynamicWriteOnlyFlushPolicy` 每次调用都从配置读出后两者、行数给零，再委托给前者。成立的规则在 `ShouldFlush` 里是短路求值的：空缓冲直接假；行数规则先于字节数规则，先于年龄规则。年龄用消息时间戳换算的物理时间比较，而不是本地墙钟与消息时间混用，保证多副本判断一致。

### 回执与可重试：成功产物会被保留

`writeOnlyInsertBuffer` 还有一个 `persisted *flushResult` 字段，注释说成功的对象输出在 DataCoord 发布重试期间可以复用。这意味着一次落盘成功而发布元数据失败时，重试不必再编码一次，直接用先前结果；段视图在后续同块重试里先查这个缓存。它和 `TakeAll` 一起说明封块与写盘不是原子的一体化动作，可能重复进入写任务，仍按同一块的末时间戳定位。

## 怎么实现的

### 入口分派：分区键与否

`InsertTask.Execute` 先决定渠道列表：若 `vChannels` 为空则向渠道管理器要。随后按 `partitionKeys == nil` 选择两个重做函数之一。带分区键时 `repackInsertDataWithPartitionKeyForStreamingService` 在命名空间模式下还可能走单渠道快路径，否则把分区键哈希映射到各分区的行偏移，再对每组调用 `repackInsertDataByPartitionForStreamingService`；不带时，它按 `channel2RowOffsets` 分组，对每个渠道、每个分区调用同一函数。两条分支都在分区维度上生成多个消息，然后统一走 `streaming.WAL().AppendMessagesWithOptions(ctx, msgs, ...)` 追加，出错时用 `invalidateMismatchedWriteSchema` 处理 Schema 不匹配的返回。

### 一个分区如何变成一个或多个消息

`repackInsertDataByPartitionForStreamingService` 在 `SplitChunkProxy` 打开时走切分路径，最终都到达 `repackInsertDataAtProxyForStreamingService`。它维护一个待处理列表 `pending`，初值是整个行偏移序列且 `insertMsg` 为空；循环里取出第一项：若它还没有被切过，就 `GenInsertMsgsByPartition` 按行偏移连续块算出若干 `InsertMsg`，再按累计行数把对应的行偏移片段配回每个 `InsertMsg`，插到列表前面；若已经切好，就调用 `buildInsertMessageForStreamingService` 构造消息。`buildInsertMessageForStreamingService` 用一个 `InsertRequest` 携带整段列式数据、分区、渠道与 Schema 版本，并把 `SegmentID` 留为零。

### 切分器内部的行定位与零拷贝

`GenInsertMsgsByPartition` 不是简单按行数均匀切，而是逐行累计 `EstimateEntitySize` 的估计大小，累计值加上当前行达到或超过 `splitThreshold` 时就在当前行之前截断一批（只在不显式设置阈值或阈值无效时才不截）。段与分区在切前就固定；一批的行可以是连续区间的视图（`useRangeView` 成功时返回共享底层字段的 `FieldData` 范围视图），也可以是把逐行数据拼进新消息的拷贝路径（不连续或视图不可用时 `copyContiguousRows`）。注释提醒共享底层存储，调用方须把原消息与切出的消息都当只读直到序列化，以免构造消息体时把原数据改掉。

### 幂等附加的预算漏洞被显式补上

切分之后每批封装成消息，`EstimateSize()` 给出估算体积。普通插入即使略超 `pulsar.maxMessageSize` 也直接接受，因为行号、时间戳与 proto 封装的额外开销留有裕量（该参数刻意设在 broker 硬限制之下）。但当消息带 `partialUpdateCAS` 或幂等结果时，这些附加元数据在打包之后才附着、不受行大小预算约束，幂等结果还随主键数量线性增长；于是只有这时才在超限时把行偏移对半再切，直到符合限制，或某次已经只剩一行仍然超限，则报“单行插入塞不进一条 WAL 消息”。

### 段归属延后到追加时刻

因为 Proxy 不指定段号，`shardInterceptor.handleInsertMessage` 在真正追加前为每个分区调用 `AssignSegment`。它先处理 `EnableWriteBeforeMaterialization` 打开时的函数字段预计算，失败时按 `PreparationRequiredError` 让上层重跑，或在不可恢复时终止。随后对每个分区：若 `BinarySize` 为零就用 `msg.EstimateSize()` 补上（这时函数输出尚未物化，注释说明与旧行为一致），再带着行数、字节数与消息时间戳去分配段。`ErrTimeTickTooOld`、`ErrWaitForNewSegment`、`ErrFencedAssign` 三种情况返回 `ErrRedo` 让消息重新分配；成功后把 `SegmentId` 写回头的分区描述，最后 `OverwriteHeader(header)` 再走 `appendOp`。注意分配成功后即使后续失败也不会回滚段分配，注释直接承认了这点简化。

### 缓冲的接纳与封块的两个动作

`ObserveInsert` 在不可恢复的段上不接纳新消息：把消息标记为毒化以便消费方枚举处理，直接返回假。正常情况下，它为每个分配记录更新段元数据，然后 `appendMessage` 把这一条消息的克隆追加进缓冲。是否封块完全取决于 `ShouldFlush` 的返回值，与这条消息本身大小无关——一条大消息会让字节数立即越过 16 MiB 并触发封块，一条小消息即使递进来时缓冲里已有许多条，只要三项阈值都没到就继续攒。

### 年龄阈值如何在没有新消息时也生效

年龄规则只在有新插入被 `ObserveInsert` 处理时才被请教；如果一个段在倒数第二条之后没有新消息，它不会因时间流逝自动封。也就是说，单看 `ShouldFlush(buffer, batch.timeTick)` 的调用点，默认 600 秒的年龄阈值只会在这期间等到下一条写入到达时兑现，并不是独立的后台定时器。想让旧缓冲在无新写入时被持久化，走的是另一条入口：`RequestPersistThrough(targetTimeTick)` 对首条不晚于目标时间戳的非空缓冲调度 `newFlushL1BufferTaskLocked`；在底层，`PChannelRecoveryManager` 的共享 L0 检查循环会按 `SyncPeriod` 让 `l0Materializer.FlushStale` 回收 L0 延迟物化，这与插入缓冲的封块是相关却不同的机制。

### 块被写出时的时间戳归一与统计

`FlushInsertChunk` 定位与目标时间戳匹配的块后调用打包写入器。`buildGrowingInsertData` 为包里的每条消息复制请求元数据，覆盖字段 `ShardName`、`CollectionID`、`PartitionID` 与 `SegmentID`，并把所有行的时间戳与基类时间戳都改成消息所属块的时间刻度——注释说明 Proxy 装填的时间是接收时分配的 TSO，这里统一改成 WAL 时间刻度，使各副本与检查点在该时间戳列上保持一致。之后调用 `writebuffer.PrepareInsert` 并按 `pack.SegmentID` 过滤出本段的数据，同时收集 `BM25Stats`。多分区消息在这里被拒绝：一条插入消息体只对应一个段，Proxy 已按段构造。

## 一次操作里数据怎么变

设想两次写入：一次是 100 行的小插入，一次是 20000 行的大插入，后者在 Proxy 被切成三批。

1. 小插入的消息先到，`shardInterceptor.handleInsertMessage` 为它分配段号 S 并追加；消费侧 `BuildInsertBatches` 按消息头里的段号聚合，S 得到含 100 行和相应字节数的 `InsertBatch`。
2. `ObserveInsert` 把消息克隆入 S 的缓冲，`rows` 从零累加到 100、`binarySize` 的估计值设为 `X`、`fromTimeTick` 与 `toTimeTick` 都是它的时间刻度；`ShouldFlush` 被调用，行数规则因上限为零不成立，累计字节远小于 16 MiB，时间差为零，返回假，缓冲继续开着。
3. 大插入的三条消息各自到达，每条都像第 1 步那样过段分配；段号可能相同也可能不同（取决于段管理器当时把新段分配给了哪里）。若三条中有一部分落到 S，S 的 `ObserveInsert` 被调用三次，每次 `rows` 与 `binarySize` 累加、`toTimeTick` 向前推、`entries` 追加一条；期间如果累加使字节数在某次越过 16 MiB，则立刻封块，否则三条都留在缓冲里。这里小消息与大消息的切分结果没有任何区别，都被当成一条消息接纳。
4. 封块的动作发生在 `newFlushL1BufferTaskLocked` 内：`enqueuePendingFlushChunkLocked` 调 `pending.takeAll()`，这块连同它的 `fromTimeTick` 与 `toTimeTick` 进入 `pendingFlushChunks` 队列，缓冲重置为空，下一次 `ObserveInsert` 从干净状态重新累计。
5. 写任务 `flushL1BufferTask.Execute` 调 `FlushInsertChunk`，按时间戳找到该块，得到包含这些消息与行数、字节数的 `flushPack`，打包写入器把行按格式编码成 binlog 并返回清单路径与统计；`flushResult` 暂存进块里。
6. 如果后续的元数据发布需要重试，同样的 `FlushInsertChunk` 再次被调用时可以直接拿到已缓存的 `persisted` 结果，不必把消息重新编码一遍；成功之后段元数据的检查点时间戳与已修改行数随之更新。

这里再强调第 3 步里两个容易被想当然的点。其一，三条大消息不一定触发三次独立封块：每条到达时都会检查阈值，但只有把累计字节数推过 `dataNode.segment.insertBufSize` 的那一次会立刻把整个缓冲连同先前的小消息一起封走，后面的消息进入一个全新的空缓冲重新累计；如果三条加起来的字节仍未到线，则它们与早先的小消息共享同一个块，在下一个触发点（后续写入或显式请求）一起落盘。其二，封块取的始终是“当时缓冲里已有的全部”，而不是只取到阈值附近的一小段：`takeAll()` 是把整个结构换掉，这是一刀切的分块方式，所以块的实际大小往往略高于阈值（封块触发的那条消息本身也算在内）。最后，写入侧对这三条消息的成功响应只说明它们被追加并复制到了日志里；落到对象存储、再被协调者登进段元数据，是第 5、6 步才发生的事。这条时间线上，QueryNode 看到新数据与否又另有自己的可见性规则。

<figure class="wiki-viz" data-viz="milvus-insert-buffer-occupancy" data-kind="collection-state" data-title="同一个段缓冲里的几种到达模式：小包频繁到达、大包一次占据大半"></figure>

<figure class="wiki-viz" data-viz="milvus-insert-buffer-threshold" data-kind="curve-plot" data-title="缓冲阈值权衡：阈值越大时延越高、文件越少"></figure>

## 关键取舍

**靠消息大小阈值而不是靠定时器攒批。** 一“批”就是一条消息，由字节阈值决定边界，没有“等到窗口满再一起发”的提交端延迟。这样每一次用户请求的返回时间不依赖其他请求，尾延迟不受同段其他写入快慢影响；代价是稀疏到达时缓冲可能长时间不封块，年龄条件只在有新消息迎来时才有机会评估。

**字节计数用估计值，与封口的真实大小允许存在差。** 切批时每行估算的是列数据大小，封装、行号、时间戳不在预算内；封口判断字节数也只用消息携带或估算的 `binarySize`。这是为简单和速度付出的代价，源码把“幂等和 CAS 这类不受行预算约束的附加物会击穿余量”单独识别出来，只对它们做二次拆分。

**流式码流下导向无拷贝，回调边界要求只读。** 连续区间的批次用范围视图共享原字段存储，避免大请求的数据被整段复制；这要求封装构造前后都不改写原请求。稀疏、不连续的批次退回逐行追加，是通用但更昂贵的路径。

**缓冲接纳与落盘成功分开。** 消息到达段视图即进入缓冲，可读的查询视图由另一套机制决定何时可见；封块只是把消息取走排进写队列，真正落盘成功、元数据发布、检查点推进是后续步骤。把“写入返回成功”理解为“这一行已经进了 binlog 文件”是不准确的。

**入口合并意味着优化只需关心消息形状。** 一旦切分结束，后续的缓冲、阈值、封块、编码、打包写入器对所有消息一视同仁。想在 Proxy 侧换取更少的消息数，只需调整切分阈值；想减少文件数量，要调整的则是缓冲阈值与打包写入器的切块大小，两者不在同一层，也不互相替代。

## 边界与常见误解

- **没有“流式写入器”和“批式写入器”两个类。** 当前实现里根本找不到这两个名字，所有插入走同一条 `growingBulkPackWriter`。清单里“流式逐条与批式大批共用同一落盘路径，入口不同段内统一”的后半句成立：入口是 Proxy 的同一任务，段内是同一缓冲；但前半句容易让人以为存在两条不同的写入组件。
- **攒批不由固定时间窗口驱动。** 清单把“攒批窗口”与“写入时延的权衡”写成一个窗口参数调节吞吐与延迟，但源码里 `ShouldFlush` 只在 `ObserveInsert` 被调用时评估，且默认策略只看字节数与年龄、不看行数；年龄阈值也不是一个会主动触发提交的定时器。没有任何一个配置项是“客户端请求在代理端最多等多少毫秒再合并”的等待窗口。
- **跨 WAL 的切分阈值与后端硬限制是不同配置。** 前者是 `pulsar.maxMessageSize` 的数值，被借用于所有 WAL 的切批；后者按 WAL 类型取各自的参数。把二者当成同一个数，会错误地认为 Rocksmq 或 Woodpecker 也会按单行硬限制拒绝大行。
- **`.unavailable` 例外是幂等与 CAS 的元数据。** 普通插入即使超过阈值也被发出；如果看到超大消息，先确认它是否带了这两类附加物。
- **段号不一定在 Proxy 就已经确定。** 头里的 `SegmentID` 在构建时为 0，`AssignSegment` 在 StreamingNode 的拦截器里完成；一条大批切出的多个消息不保证落到同一个段，因此“大批的一批”与“段内缓冲的一次封块”不是同一个分组。

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| `internal/proxy/dml/task_insert_streaming.go` | `InsertTask.Execute`、`repackInsertDataAtProxyForStreamingService` | 分派、切批、封装与二次拆分 |
| `internal/proxy/channelmgr/msg_pack.go` | `GenInsertMsgsByPartition`、`getMaxSingleRowSize` | 按估计大小切分连续区间，区分跨 WAL 阈值与后端单行上限 |
| `internal/streamingnode/server/wal/interceptors/shard/shard_interceptor.go` | `handleInsertMessage` | 校验 Schema、按分区 `AssignSegment`、填段号后追加 |
| `internal/streamingnode/server/wal/vchannel/module.go` | `handleInsertMessage` | 消费端按段构建 `InsertBatch` 并交给段视图 |
| `internal/streamingnode/server/wal/vchannel/segment/view.go`、`insert_buffer.go` | `ObserveInsert`、`writeOnlyInsertBuffer`、`takeAll` | 接纳消息、累计指标、封块 |
| `internal/streamingnode/server/wal/vchannel/segment/flush_policy.go` | `writeOnlyFlushPolicy.ShouldFlush`、`dynamicWriteOnlyFlushPolicy` | 行数、字节数、年龄三个阈值 |
| `internal/streamingnode/server/wal/vchannel/segment/pack_writer.go` | `FlushInsertBuffer`、`buildGrowingInsertData`、`writeGrowingBulkPack` | 从缓冲块编码为 binlog |

## 参考

- [Milvus 源码：Proxy 插入任务的流式路径](https://github.com/milvus-io/milvus/blob/master/internal/proxy/dml/task_insert_streaming.go)
- [Milvus 源码：插入消息切批](https://github.com/milvus-io/milvus/blob/master/internal/proxy/channelmgr/msg_pack.go)
- [Milvus 源码：段内插入缓冲与刷新阈值](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/vchannel/segment/flush_policy.go)
- [Milvus 源码：增长段打包写入器](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/vchannel/segment/pack_writer.go)

## 与主核 / AI 的关系

- **“入口切分”与“落盘聚合”是两个独立杠杆。** 对入库管线，控制单条记录的大小和对象存储上的文件大小通常被混作一件事。本例清楚地把它们分开：Proxy 按字节阈值把大批折成多条消息，StreamingNode 按缓冲阈值把多条消息合成一个文件；调节前者改变传输与日志的条目数，调节后者改变文件数与延迟。
- **写请求成功与持久化是不同步的承诺。** 请求成功只说明消息已经确认进入日志，不代表它所在缓冲已经封块写盘。对应到日志采集或模型训练数据管道，把“已收到”和“已写入对象存储”当作同一时刻，会让你在重启、监控吞吐或重试时得出错误结论。
- **阈值策略是纯函数，测试与调参更容易。** `ShouldFlush` 只依赖缓冲内容与当前时间戳，没有隐藏计时器；这是把副作用限制在调用者里的好处。要改变策略只改一个方法，而不用重组管道。
