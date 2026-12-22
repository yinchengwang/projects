---
project: milvus
feature: flush-message-growing-segment
title: Flush 消息触发的段封存刷盘
page_type: feature
schema_version: 2
refs:
  - path: internal/datacoord/services.go
    symbols: [flushCollection, SaveBinlogPaths, Server]
  - path: internal/streamingnode/server/wal/interceptors/shard/shard_interceptor.go
    symbols: [shardInterceptor, handleManualFlushMessage, handleFlushSegment, handleFlushAllMessage, handleSchemaChange, handleAlterCollection]
  - path: internal/streamingnode/server/wal/interceptors/shard/shards/shard_manager_segment.go
    symbols: [FlushAndFenceSegmentAllocUntil, AsyncFlushSegment]
  - path: internal/streamingnode/server/wal/interceptors/shard/shards/partition_manager.go
    symbols: [partitionManager, FlushAndFenceSegmentUntil]
  - path: internal/streamingnode/server/wal/interceptors/shard/shards/segment_flush_worker.go
    symbols: [segmentFlushWorker, waitForTxnManagerRecoverDone]
  - path: internal/streamingnode/server/wal/vchannel/segment/view.go
    symbols: [SegmentView, ObserveInsert, Flush, FlushInsertChunk, observeFlushMeta, markPendingDataDurableLocked, pendingFlushChunkLocked]
  - path: internal/streamingnode/server/wal/vchannel/segment/task.go
    symbols: [commitL1SegmentTask, pendingFinalCommit, maybeSubmitNextLocked, flushL1BufferTask]
  - path: internal/streamingnode/server/wal/vchannel/segment/lifecycle_writer.go
    symbols: [buildCommitL1SegmentRequest, CommitL1SegmentWithTransformStart]
  - path: internal/streamingnode/server/wal/vchannel/segment/flush_policy.go
    symbols: [writeOnlyFlushPolicy, newDefaultWriteOnlyFlushPolicy]
  - path: internal/streamingnode/server/wal/vchannel/segment/flush.go
    symbols: [flushPack]
---

# Flush 消息触发的段封存刷盘

## 先讲个场景

用户想把一批已经确认的插入固化下来，并发起 flush。请求成功之后，他关心的不只是“消息队列已经收到通知”，还包括旧段是否停止接收新插入、对象存储是否出现字段文件、谁有权把它登记为已刷盘段。答案分布在协调者、发往 WAL 的 `ManualFlushMessage`、消费这一记录的节点、以及持有段视图的任务队列中。这里以当前快照里的流式路径为主，不把数据节点与数据协调者之间通过 RPC 逐段通知当作现行实现的唯一路径。这个页面追踪真实的先后关系：协调者广播手工刷盘、WAL 拦截器先封段、持有段视图的节点写盘并最终提交、协调者登记文件、任务返回后才释放恢复日志句柄。封存是停止往旧段追加的逻辑动作，提交是让元数据拥有落盘产物，二者不是一个瞬间。

## 一句话职责

这一条路径把已经进入业务日志的插入整理为有边界的数据文件，把旧增长段的最终提交与后续新段分开，并让协调者和消费端使用同一个刷盘结果。`ManualFlush` 负责跨 VChannel 的协议协作；`SegmentView` 负责每个段自己的封口与时序任务。没有哪个步骤仅因为收到一条消息就释放全部内存。

## 机制是什么

### 冻结与再分配不同层

协调者发出的 `ManualFlushMessage` 可以广播到集合的多个虚拟通道。WAL 接收它时，shard 拦截器调用 `FlushAndFenceSegmentAllocUntil`：封存此前分配的增长段，留下隔离标记阻止后续插入继续分配到旧段。真正限制后续写入去向的是分配器不再把新的插入落到正在封存的段；而同一个段的写盘由 SegmentView 的 `FlushInsertChunk` 组织 `flushPack`，再经 `PackWriter` 提交。新的写入要由新的段分配承接。这里不是一个普通 INSERT 的批次上限，而是一个协调者发起的协议动作。

### 三张时间表不能混用

段上有观察元数据、持久元数据，还有仅在内存有效的封口标记 `closingTimeTick`。观察插入把请求至多记到 `meta.CheckpointTimeTick`；持久水位 `durableMeta.CheckpointTimeTick` 只有在对象文件与发布过程推进之后才被写入。`observeFlushMeta` 先比较新时间与持久时间，避免把旧通知当成新封口；已经封口则返回同一界限。文件已经提交也不再另行改变封口值，终态由 `finalCommitDone`、已发布版本和元数据状态分别表示。

### 提交与保留并非一纸通知

插入和删除在 WAL 中的有界保留需要证据。`SegmentView` 在封口时持有刷盘消息副本，把待写缓冲交给任务；块完成不直接冲刷控制消息的句柄，要等最终提交覆盖到相应时间等条件满足。任务管理是段内串行的 FIFO，收到 flush 不会把所有内存字节立刻释放。释放本身是内存回收信号，断日志还须在包含 binlog 路径的脏快照确实持久化、截断点前移之后才能推进。

## 数据结构长什么样

| 记录 | 可观察字段 | 在流程里的角色 |
|---|---|---|
| `ManualFlushMessageHeader` | `CollectionId`、`SegmentIds`；广播信封还带通道目标 | 协调者发起封刷；WAL 拦截器回填本次封存段编号 |
| `FlushMessageHeader` | `CollectionId`、`PartitionId`、`SegmentId` | 只针对明确段的消息，和手工全集合 flush 各有处理器 |
| `SegmentAssignmentMeta` | `State`、`SchemaVersion`、`CheckpointTimeTick`、`Stat`、`PersistedStorage` | 段的持续视图；统计记录总行数、累计二进制大小和最后修改时间 |
| `flushPack` | `FromTimeTick`、`ToTimeTick`、`Schema`、`PreviousRows`、`Rows`、`BinarySize`、`Inserts`、`VChannel` | 一次落盘所需范围与原消息，是对象转换的输入而非整个段的新快照 |
| `flushResult` | `PersistedStorage` | 写盘产物包含的字段文件、统计、删除和文本日志引用集合 |
| `writeOnlyInsertBuffer` 与 `pendingFlushChunks` | 范围 tick、条目、行数、字节数 | 尚待写、已交任务但尚未 durable 的内容；可使用保留句柄 |
| `closingTimeTick`、`finalCommitDone`、`pendingFinalCommit` | 运行时封口界限、完成原子标志、最后提交任务 | 挡掉封口后到达的插入、幂等看待重复通知，防止双终提交 |
| 文件提交与发布 | `SaveBinlogPathsRequest` | `Flushed`、`Dropped`、字段与统计路径、`CheckPoints`、存储版本和段编号；把持久包关联到协调者管理的段，空段另有结束对象 |

`flushMessage` 不把对象存储的 manifest 装进自己，真正位置由落盘结果生成，再由发布调用回写至 `PersistedStorage`。表中留着包范围与最终版本两层状态，因为它们决定不同的判断。

第一，`flushPack` 的起止时间和行数说明一次转换取用了哪些记录，不把整个段后来的新增收入表单。写入器的返回对象仅带 `PersistedStorage`，对象存储路径由协调者以后接收的清单验证，不来自某个内存数组中的临时猜测。第二，观察水位、持久水位分开保存，使输入已经看到某时间时不至于提前把可用文件范围认作相同；条目仍在缓冲、上传或已交给任务，各自需要的保留政策不同。第三，`closingTimeTick` 是运行时拦截追加的边缘条件，封口后不会再接收对应条目，却仍然要服务更早的快照。最终任务把新发布出的版本并入 `SealedAtDataVersion`，组内旧任务与读取版本另有生命周期，不会因换个状态名就把记录从查询数据结构删掉。第四，`pendingFlushChunks` 只是未确认的检查表，其成功清的项以持久水位的比较为准，不能拿任务数量估计还缺多少上传。遇到无法恢复错误时，它和对应的消息保留区要一起变成可审查的失败证据，而不是伪造一个落盘标记。这解释了为什么不能只盯着一个 `State` 字段来推断整条写入链路是否安全。

## 怎么实现的

### 先决定该写什么再写到哪里

`DataCoord.flushCollection` 调用 `broadcastManualFlush`。后者构造 `NewManualFlushMessageBuilderV2`，带上集合编号、`WithBroadcast` 和 `OptBuildBroadcastAckSyncUp`，交给 broadcaster；不是直接 RPC 调用一台 DataNode。`ShardInterceptor.handleManualFlushMessage` 在消息进入 WAL 之前，用集合编号和消息时间调用 `FlushAndFenceSegmentAllocUntil`，把返回的段 ID 写进 `SegmentIds` 和 append 结果的额外响应中，然后才 `appendOp`。返回列表里的段可能还处于异步刷盘途中，所以拿到 ID 不等于拿到可读取的 binlog。

正常集合不在当前 shard 时，这是一条不可恢复的路径。源码单独处理了经本地协调者确认的、明确标为不可复制的历史或重试研发流程中的已删集合：它允许写一个不带段 ID 的空尽力而为的 flush。不能把这例外推广为删除过程中总能报成功。另有一类 `handleFlushSegment`，先检查这个段能否被刷盘，再追加到 WAL，成功后才更新 shardManager。它不在收到请求的瞬间伪造最终存储结果。

### 手工封口的结果是怎样的状态变化

`PartitionManager.FlushAndFenceSegmentUntil` 遍历符合边界的分区账户，逐个调用 `segment.Flush(policy.PolicyFenced(timeTick))`。这里封口是分配器的决定，阻止继续为目标段分片。`segmentFlushWorker` 的 `waitForTxnManagerRecoverDone` 要让恢复中的事务了结；它先造成所有插入先于自己的 flush 可见，再处理后续的写盘消息。这是序列要求，不是等待所有网络请求空闲后计时。flush 失败时可重试的状态保留下来，不可恢复错误才停止该任务重试。因此，所谓停新写既是最终可见性的隔离，也有需要在恢复时等待的次序前提。

### 一个段收到通知后不是立即写所有块

`SegmentView.ObserveInsert` 会把分配结果、行数和估算字节放在 `pending`。策略为 `newDefaultWriteOnlyFlushPolicy` 时就调用 `newFlushL1BufferTaskLocked`：`takeAll` 从活跃缓存取出一个 `writeOnlyInsertBuffer`，将其排入 `pendingFlushChunks`，并记录该块的 `toTimeTick`。主动封口的 `Flush` 不会将活跃缓冲直接当成已经写好的数据。它先 `observeFlushMeta`，若段第一次封口便设 `closingTimeTick`，保存通知本身。随后 `retainDataHandleLocked` 让句柄的有效期至少覆盖到封口后被提交所承认的界限。此时没有文件已经落盘。

### 为什么刷盘前的追加会被拒绝

`shouldObserveInsertLocked` 的插入接收条件同时检查封口标记为零、输入时间超过已观察水位，以及段状态允许持续增长。`ObserveInsert` 在无法恢复的段也返回 false，但会先 `IntoPoisoned`；它不能把一条待写数据静默丢掉。即使段只是封口，说明里也区分了“不再接收”与“错误”。另一种可能发生在恢复时，如果一段的持久元数据已显示刷盘完成，后来的同时间或旧时间插入不会变成另一个可提交块；这避免把一批已经超出封口的行挂进永远不会处理的新队列。封口针对的是一个已经存在的段，并非把并发写入客户端同步锁住。新分配的成功数据在另段（使用新 ID）获得独立生命周期。

### 谁来真正把列写到对象存储

Row 的结构进入段视图后，负责写盘的是 `FlushInsertChunk`。它先根据 `flushPackForTimeTickLocked` 找精确的待刷块，构建 `flushPack`，调用 `packWriter.FlushInsertBuffer`。若这个块以前尝试过且已有持久结果，可用 `pendingFlushChunkLocked` 的 `persisted` 再发布；失败重试不是无条件反复生成同名只读结果。成果必须含 `PersistedStorage`，否则这里报内部错误。之后 `appendPersistedStorage` 把批量文件路径和元数据汇总，再通过 `PersistGrowingSegment` 的发布桥让 DataCoord `SaveBinlogPaths` 记住最早位置和核查点。首个数据块的起点单独登记；后续块不反复覆盖它，因为起点已跨重启由协调者保存。

新建的流式路径使用段自己的 schema 与包写入器，不把 C++ 的旧 `FlushGrowingSegmentData` 路径说成这里的实现。查询节点的 `FlushData` 是另一条明确只接受增长段的 C/C++ 导出路径，有其 `CFlushConfig` 和偏移范围；源码在此二者之间没有隐式替代关系。列式写入后还要在协调者替段的生命周期里接受验证，协调者的段 ID 仍归它而非写入器所有。

### 多次写块如何组成最终封存

`enqueuePendingFlushChunkLocked` 每次对一个待写内容清空活跃缓存，`flushPackForTimeTickLocked` 据 tick 精确取出，并更新包统计。写盘任务把它变成持久化章节；对成功内容使用 `markPendingDataDurableLocked` 更新持久元数据并释放能安全释放的引用。最终 `Flush` 还要建 `commitL1SegmentTask`；若块非空，任务里还记录 `flushTimeTick`。任务限流和调度只给下一轮机会，但不把尚未确认的文件路径归到已经完成的元数据。读侧也可以看到持久化正在补齐的段，所以不能从“有可查增长段”推导出数据已经全部写盘。

### 合并提交的答复到底保证什么

`commitL1SegmentTask.Execute` 调用 `CommitL1SegmentWithTransformStart`，后者发出 `SaveBinlogPaths` 并检查协调者是否允许这个发布者写结果。`buildCommitL1SegmentRequest` 把 `Flushed` 设为真。例如向对象存储写包时成活的字段路径被联入 `Field2BinlogPaths`，各类 stats 按用途归并，删除路径仍附在请求中。已有字段不因 flush 而改变列式编码；实际解析仍由该段的快照确定。此调用成功后，`finalCommitDone` 置位并把段的元状态置为终态；若再看到显式 flush，不必从零开始另一个永久提交。

DataCoord 的 `SaveBinlogPaths` 不止登记一次任务：它把取到的 binlog 路径变成元数据新的版本，把 `Flushed` 段置为 `SegmentState_Flushed`（受排序压缩策略影响时，还可先不让非 L0 段进入查询视线）。空段用 `Dropped` 告诉协调者结束为空生命周期。这个发布还检查 WAL owner。旧通道拥有者晚到，哪怕文件还在对象存储里，也可能被返回 `errChannelMisrouted` 挡在发布之外。可见调用只认当前持久化流程，而不是任何后来到达的完成消息。

### 写盘过程中的重入和重复通知

段视图用锁把插入、封口和调度状态放在同一临界区；`maybeSubmitNextLocked` 只提交队首，`finishTask` 推进下一个任务。这样一段内不并发地同改 `pending`；重复调用 `observeFlushMeta` 则返回相同封口边界。回执重试时协调者可能已经记录了相同段完成提交；`SaveBinlogPaths` 在带上 `Flushed` 且段已有 `SealedAtDataVersion` 时检查重复字段结果的尺寸一致性，再返回已有的 DataVersion。即使接收请求的线程换了，也不必为已存在的段随意制造第二份唯一性判断。但源码并未宣称所有分配竞争都通过跨机事务解决，`errChannelMisrouted` 仍能区分旧发布者。

### 持久结果如何反过来改写可见状态

提交完成后，`Task.Execute` 写入 `SealedAtDataVersion`，将发布出的版本用于查询侧可见性；维护层将段计作 `TOMBSTONED` 等已有界产物，并不把“文件才刚写完”误当成“内存立刻消失”。读侧能依据版本和清单决定查找新数据文件还是保留旧增长段。这个版本和 `CheckpointTimeTick` 也是两类信息：前者用于协调新旧已发布数据，后者用于追踪消息和时间位置。缓冲中若仍有超出最终提交范围的未完成插入，代码告警并转入毒丸，而不是悄悄称已经把它写入存储。

### 清理与引用有前因后果

`markPendingDataDurableLocked` 只认不超过持久水位的句柄拆掉；`prunePendingFlushChunksLocked` 依据持久元数据裁剪已经完成待写块。失败路径把任务中的不可恢复错误记入 `unrecoverableError`，`collectAllPendingLocked` 把当前块和封口通知集中交给 `PoisonedRelease`，让上层可枚举而不能假装刷盘。WAL 截断则需要知道哪些消息仍被这样的情况占用，不得因调用过一次 `Flush` 就把它推掉。这是“产生了多少 binlog”和“哪些消息可以遗忘”两个问题，后一个还跨任务恢复和确认。

### 换成快照、变更或删除并不等于同一种 flush

代码里还有 `handleSchemaChange`、`handleCreateSnapshotMessage`、`handleTruncateCollectionMessage`，都对待封存的旧段调用同类的分配隔离；而 `handleManualFlushMessage` 额外返回集合本次段 ID，`handleFlushSegment` 只接受指定段。`CreateSnapshot` 冻结旧段后还要等输出，它需要的一分数据归属不应混进普通用户的 flush 接口承诺。另一方面，`CreateSegment` 从当前写入的 schema 取版本，再随消息头交给分配状态；已存在段里的列文件没必要在每次 flush 时按照全集合最新版本重排。这些共用底座，但保护对象不同。

### 为什么协调者的确认必须等异步完成

用户的 flush 响应可通过 broadcaster 的同步回执等各 VChannel 的处理，但 WAL 消息与 shard 分配封口可以先后发生。如果只有段 ID 列表就宣告全部文件就绪，尚无 binlog 的文件会被查询误认为可读。源码因此让提交先接受对象完成和协调者发布，后面才有可回收的句柄；等待的维度是“相关产出完成并被写入状态”，而不是“后台 goroutine 已经启动”。对需要读取已刷结果的调用者，持久元数据及已发布的清单比 goroutine 数量或日志消息条数更有用。

## 一次操作里数据怎么变

假设段 10 在观察水位 15，已经有两行在待写缓冲，其中有些包尚未持久化。请求标记为 20 的入口被封住时，首先改变的是分配状态和段内 `closingTimeTick=20`，插入消息在此后即使试图分配旧段也会被挡住；新插入被放到新段。携带 20 的 flush 通知本身被存入 `pendingDataHandles`，等待它封住的逻辑范围完成。写盘取到 `flushPack`，写明来源范围、旧行数、本次增行、本次字节与 schema；它完成上传后，结果发布返回持久存储位置，比较并推进 `durableMeta` 和相关统计。若中途失败，该块可能仍是待执行或可重试，旧消息的引用仍在，因此不能像已刷盘块那样被直接回收。

最终提交带着文件和断点去向协调者；请求成功后，段的 `finalCommitDone` 有新的可见值，终态和版本一并固定，提交之前已写到的范围才能统一释放。与此同时，数据被新段继续写入，因此“当前可见数据”不是从旧段清空后的真空。旧段仍可能为更早的查询服务，查询由已发布的数据版本和对应版本切分；最终文件被查询节点在合适时机装载，成为可搜索的副本。文件的引擎索引构建和加载不会因为这一段的情况就立即变成内存索引。写盘结果并不是给整个数据库换一份快照。协调者核对这一发布器的归属，同时把发布结果挂回对应的段；查询节点按自身读版本取一致的集合，较早的读取还可以选到已经发布过但不再是最新版本的旧段。新段接收的插入尚未持久化时也属于明确的增长范围，因此页面说的“旧段停止追加”不能推成“所有在线读取此刻只能看到文件”。只有当一次后台持久化也把新段清单和状态保存下来，日志截断点才会依据持久进度移动；存储器里的索引是否已加载，则属于读侧另一重异步工作。对普通应用来说，这几个时间差可用于安排提交确认和压力测试：要测试既有数据刷盘，就等相应版本；要检查高保证时间，就还要看查询节点能否读到该版本，而不是认为等待上传文件就自动搞定二者。

## 关键取舍

封存先固化范围，使逻辑边界清楚，提交失败也可重试，而不必让新段继承未知的旧包。代价是一个段上各任务要串行；包上传、回调和串行清理让基于流式的“提交即完成”带有延迟。允许先发布增长包的输入位置又在写完后确认，可支持恢复，但是必须始终保留“未完成”与“已完成”的差异。段的状态、持久元数据和落盘句柄多几张表并不是重复抄写，而是分别拒绝迟到插入、控制恢复和判断回收。

用 WAL 承载控制消息把协调动作与数据顺序绑在同一个流上；这免去每个节点靠时钟去猜恰好封在哪个时刻，但也延长了操作完成所依赖的参与者链。多个通道广播必须分开看结果；一个通道封了，不能用来推断所有其他通道已有文件。不该设计成看到消息就删除所有增长数据，否则崩溃后只剩没提交的对象文件。后台写入的并发控制在协调者执行 RPC，不能因为异步任务经常重试就认定一个段可以同时运行两份最终提交；`pendingFinalCommit` 和最终标志明确排斥那样的做法。

## 边界与常见误解

清单说“查询或系统发刷盘消息后，对应段落盘封存，内存写转入新段”。按源码应矫正两点：第一，当前流式入口是 DataCoord 的 manual flush 等广播与 WAL shard 拦截，许可与写盘由 StreamingNode 的视图和任务完成；经典查询与数据节点 flush 路径不能冒充唯一现行实现。第二，段 ID 写进通知时仍可能还在 async flush，“刷盘返回”只证明相关完成立于它的协议，不等同于任一条手工请求立即上传了所有未提交增长数据。新段承接的是新插入，旧段已有数据进入文件；查询节点可以有；自己的暂存和索引维护，不能把上传文件说成立即清内存。

- 第一类误解是认为已封段列表就等于已上传文件。源码先完成分配隔离，追加通知才带出编号；上传与发布仍可能等待、重试，要观察持久元数据和已接受版本，不能从列表长度推导文件数量。
- 第二类误解是认为旧内存写入停止后只能靠清理恢复。封口、回收、读侧装载各在推进；新段独立接写入，已有文件按版本服务，未完成包与句柄分别管理，不能只看旧段的状态断定整个通道是否健康。
- 第三类误解是认为仅指定段刷盘、集合刷盘与变更前清段可以互换。普通刷新针对明确段；手工广播列出本次段并等广播结果；变更与快照也调用分配隔离，却还要保护各自的逻辑范围，确认及后续等待并不相同。
- 第四类误解是把刷盘响应当成索引装载或某条在线搜索绿字的证明。它只说明相关协议与发布到了自己的完成边界；索引装载、查询缓存和保证时间的等待，都仍要按读侧机制判断。

## 源码落点

发消息入口看 `internal/datacoord/services.go` 的 `flushCollection`；消息种类看 `pkg/streaming/util/message/reflect_info.go` 的 `ManualFlushMessageHeader`。WAL 拦截看 `internal/streamingnode/server/wal/interceptors/shard/shard_interceptor.go` 的 `handleManualFlushMessage` 与 `handleFlushSegment`，分区分配器看 `shards/partition_manager.go` 与 `segment_flush_worker.go`。数据范围、对象写盘及最终提交依次读 `internal/streamingnode/server/wal/vchannel/segment/view.go` 的 `observeFlushMeta`、`FlushInsertChunk`、`task.go` 的 `commitL1SegmentTask`、`lifecycle_writer.go` 的 `buildCommitL1SegmentRequest`。协调者接受文件看 `internal/datacoord/services.go` 的 `SaveBinlogPaths`。图中符号名与源码定义逐一对读。

## 参考

[DataCoord 手动刷盘入口](https://github.com/milvus-io/milvus/blob/master/internal/datacoord/services.go)、[Shard 拦截器](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/interceptors/shard/shard_interceptor.go)、[SegmentView 的封口与持久水位](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/vchannel/segment/view.go)、[异步任务与最终提交](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/vchannel/segment/task.go)、[发布路径](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/vchannel/segment/lifecycle_writer.go)。以上按本机快照代码核对，不假定任何未测零拷贝或绝对延迟。

## 与主核 / AI 的关系

向量引擎最直接使用的是提交后的字段列和索引产物，不是 WAL 控制信封本身。写入的向量随批量列保存，按已发布的数据和段版本参与查询，AI 应用的检索服务不需要为持久化另写一套转码协议。对模型服务而言，大批量导入可以流水上传，但若要以已刷段和新建索引为基础，需要追踪的是这次协议结果、数据版本与缓存替换，而不是简单睡一段时间。`Flush` 是存储生命周期事件；它不等同于模型完成生成的进度，也不保证用户搜索立刻使用另一个索引质量配置。页中的图把这一步放在数据生产与检索之间，帮助排查写入滞留、失败上传或查询暂时不可见，而非作为 ANN 算法的调优图示。

<figure class="wiki-viz" data-viz="milvus-f87-manualflush-segment" data-kind="sequence-diagram" data-title="刷盘消息到段封存完成的往返"></figure>

<figure class="wiki-viz" data-viz="milvus-f87-l1-seal-states" data-kind="step-machine" data-title="刷盘时内存段转落盘的推进"></figure>

<figure class="wiki-viz" data-viz="milvus-f87-growing-sealed-diff" data-kind="state-diff" data-title="刷盘前后同段可写性对比"></figure>
