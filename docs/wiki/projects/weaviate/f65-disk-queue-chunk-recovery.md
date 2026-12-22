---
project: weaviate
feature: disk-queue-chunk-recovery
title: 分片磁盘队列：chunk 任务日志、重启恢复与队列长度观测
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/queue/queue.go
    symbols: [DiskQueue, DiskQueueOptions, Queue, NewDiskQueue, Init, Close, Push, DequeueBatch, decodeChunk, checkIfStale, readChunk, Size, Flush, Pause, Resume, PrepareForBackup, ForceSwitch, Drop, EnableMaintenanceMode, DisableMaintenanceMode, Retain, Rewind, ReleaseRetention, finishChunk, forgetChunk, quarantineChunk, analyzeDisk, salvageUnreadableChunk, chunkWriter, chunk, chunkRef]
  - path: adapters/repos/db/queue/scheduler.go
    symbols: [Scheduler, SchedulerOptions, NewScheduler, RegisterQueue, UnregisterQueue, Start, PauseQueue, ResumeQueue, schedule, scheduleQueues, dispatchQueue, sendToAvailableWorker, compressTasks, queueState, RetryAfter, Retrying]
  - path: adapters/repos/db/queue/task.go
    symbols: [Task, Batch, TaskDecoder, TaskGrouper]
  - path: adapters/repos/db/vector_index_queue.go
    symbols: [VectorIndexQueue, NewGeoIndexQueue, newVectorIndexQueueWithID, Insert, Delete, Flush, OnBatchProcessed, BeforeSchedule, geoQueueChunkSize, vectorIndexQueueDecoder, encodeVector, Task, TaskGroup]
  - path: adapters/repos/db/vector_index_queue_metrics.go
    symbols: [VectorIndexQueueMetrics, NewVectorIndexQueueMetrics]
  - path: adapters/repos/db/queue/metrics.go
    symbols: [Metrics, NewMetrics]
  - path: adapters/repos/db/shard_write_put.go
    symbols: [updateVectorIndexesIgnoreDelete, updateMultiVectorIndexesIgnoreDelete]
  - path: adapters/repos/db/nodes.go
    symbols: [NodeShardStatus]
  - path: adapters/repos/db/index.go
    symbols: [IncomingGetShardQueueSize]
---

# 分片磁盘队列：chunk 任务日志、重启恢复与队列长度观测

## 先讲个场景

一个分片在异步索引模式下收到一批新对象，向量要先写进磁盘上的任务队列，再由调度器把它们成批喂给 HNSW 或 Flat 索引。如果节点在中途断电，重启后队列必须把还没处理完的任务恢复出来；如果磁盘上有半条没写完的记录，不能让整个分片起不来；如果上游某段时间写得太快，也不能把任务无限堆进内存。这一页讲的就是 `adapters/repos/db/queue` 这套实现：它把队列做成磁盘上的分块日志，用 chunk 文件、文件头、记录长度前缀与 `.processed`、`.corrupt` 等派生文件来完成恢复。

要澄清的是：这套队列里没有"队列满就回拒上游"的背压逻辑。`Push` 只会在队列已关闭或记录为空时返回错误，除此之外都会把记录追加到当前 chunk；`DiskQueueOptions` 里也没有容量上限字段，`Size()` 是待处理记录数的观测值，不是触发拒绝的阈值。所谓"队列长度"在这里是给节点状态和调度观测用的信号，而不是保护内存的闸门。

<figure class="wiki-viz" data-viz="weaviate-diskq-chunk-capacity-state" data-kind="collection-state" data-title="一个队列此刻的 chunk 切面与待处理记录数"></figure>

## 一句话职责

`queue` 包提供 `DiskQueue`（持久化的分块任务队列）、`Scheduler`（从多个队列各取一批任务分给固定 worker）与 `Task`/`Batch` 抽象。`VectorIndexQueue` 在它们之上把分片的向量增删编码成任务并交给调度器；`Size()` 汇总出的队列长度出现在分片状态与指标里。

## 机制是什么

### 磁盘队列：追加写 chunk，读侧按名推进

`DiskQueue` 维护一个写端 `chunkWriter` 和一个读端 `chunkReader`。写端在目录下按微秒时间戳命名创建 `chunk-<ts>.bin`，文件头是 `WV8Q` 魔数、1 字节版本和 8 字节大端记录数；每条记录先是 4 字节大端长度再是原始字节。写满 `chunkSize`（默认 10MB）后 `Promote` 固化当前文件并新建下一个。读端按文件名顺序取最旧的未处理 chunk，整块解码成 `Batch` 交给调度器；处理成功后由 `OnBatchProcessed` 回调触发索引刷盘，成功则 `finishChunk` 删除文件或给损坏文件改名隔离。

<figure class="wiki-viz" data-viz="weaviate-diskq-recovery-flow" data-kind="flow-chart" data-title="Init 到 DequeueBatch 的恢复与去向"></figure>

### 恢复：analyzeDisk、salvageUnreadableChunk 与尾部截断

`Init` 先 `analyzeDisk` 扫目录：清理上一次维护模式遗留的 `.processed` 墓碑、按正则挑出 `chunk-\d+\.bin`、删空文件、读每个文件头里的记录数并累加 `recordCount` 与 `diskUsage`。头读不出来的文件走 `salvageUnreadableChunk`：太短的（不足一个头）直接删，因为记录只会写在头之后；头损坏但文件够长的改名为 `.corrupt` 保留现场并报错记录；环境错误或"更新版本写的未知版本头"则返回错误让初始化失败，以免误删有效任务。随后 `newChunkWriter` 的 `Open` 会接管最后一个 chunk 作为续写目标：若它已有记录数就说明是完整块，关掉另建新块；若没有计数，说明是写到一半的残块，就用 `bufio` 读出每条记录的长度并 `Discard` 跳过，数出其中已有的完整记录。

### 尾部撕裂：截断到最后完整记录

`Open` 在数记录时若遇到 `io.ErrUnexpectedEOF`，说明记录被写入一半就断电，会打一条 `queue_log_corruption` 错误日志，把文件 `Truncate` 到最后一个完整记录之前、再 `Sync`，并回退 `size`。这样恢复后的队列既不会因为半条记录在 `dequeue` 时反复崩，也不会丢掉前面完好的记录。`decodeChunk` 也有类似的保护：读记录长度时若超长或为零就标记损坏而不再分配内存；头部声称的记录数若大于块体积能容纳的上限，就粗略钳回上限；如果整块所有记录都解不出来且有多于一条，则归因于解码器而不是数据本身，不隔离文件。

### 处理与回放：OnBatchProcessed 失败保留 chunk

`DequeueBatch` 先 `readChunk` 取最旧的未处理 chunk；若无，则 `checkIfStale` 看是否有一块"写入后很久没有新记录"的当前块，若超时 `staleTimeout` 就 `Promote` 封块并立刻读它。`decodeChunk` 返回任务数组和"是否有损坏"信号，空任务时只收尾不派发。正常时构造 `Batch{Task, OnDone}`：`OnDone` 会调 `OnBatchProcessed`，若它返回错误（例如索引刷盘失败）就 `retryLater(q.id)` 并**保留**这块 chunk，下一轮再回放；成功才 `finishChunk`，损坏的块走 `quarantineChunk` 改名隔离。这样"只有另一份数据（索引）已经持久化之后，任务才算处理完"。

### 调度器：每队列一轮一批，按 key 分片压缩

`Scheduler.scheduleQueues` 随机遍历注册的队列：跳过已有活跃任务、正在退避重试、`BeforeSchedule` 返回 true、或 `Size()==0` 的队列。`dispatchQueue` 调 `DequeueBatch` 拿到 `Batch`，按 `task.Key() % workers` 把任务分到 `Workers` 个分区，再对每个分区 `compressTasks`：若任务实现 `TaskGrouper`，就按连续相同的 `Op()` 合并成一个组任务（如把多条 `Add` 合成 `AddBatch`）。所有分区都成功才 `batch.Done()`；任一分区失败就 `RetryAfter(RetryInterval)` 并 `batch.Cancel()`，整个批次下一轮从块文件重新回放。

### 队列长度：记录数口径与汇聚

`DiskQueue.Size()` 返回 `recordCount`，在 `Push` 成功时加一、`forgetChunk` 移除 chunk 时减去其记录数、`quarantineChunk` 同理从队列计数里移除。`nodes.go` 组装分片状态时，对 `ForEachVectorQueue` 与 `ForEachGeoQueue` 求和 `queue.Size()` 得到 `VectorQueueLength`；`Index.IncomingGetShardQueueSize`/`GetShardQueueSize` 把这个数字暴露给远端节点。它是"此刻还压在磁盘上待处理的记录数"，读的是内存计数而非每次扫盘，随 chunk 追加与移除增减，不是容量上限。

### 维护：暂停不拒写，封块为备份

`Pause` 只暂停反队列的调度，不阻止 `Push`；`PrepareForBackup` 暂停队列、`Flush` 并把当前活动块 `Promote` 封成只读文件，再打开 `maintenanceMode`，使处理完的块改为写 `.processed` 墓碑而非删除，避免备份拷贝到一半文件被改导致校验不符。备份结束后 `DisableMaintenanceMode` 才清理这些块。`ForceSwitch` 在暂停下强封当前块并列出目录内容；`Retain`/`ReleaseRetention` 允许新索引接管前保留已处理块供 `Rewind` 回放。

## 数据结构长什么样

### DiskQueue 的字段与选项

`DiskQueue` 包含 `id`、`dir`、`scheduler`、`taskDecoder TaskDecoder`、`onBatchProcessed func() error`、`onChunkRemoved func()`、`metrics *Metrics`、`chunkSize uint64`、`staleTimeout time.Duration`。读写都受 `m sync.RWMutex` 保护，`rmLock` 另护 chunk 的移除与墓碑。当前写端 `w *chunkWriter`、读端 `r *chunkReader`，内存计数 `recordCount uint64`、`diskUsage int64`、`lastPushTime time.Time`、`closed bool`、`maintenanceMode atomic.Bool`、`retained bool` 与 `retainedFrom int64`。`DiskQueueOptions` 的必填项是 `ID`、`Scheduler`、`Dir`、`TaskDecoder`，可选项有 `Logger`、`StaleTimeout`、`ChunkSize`、`OnBatchProcessed`、`OnChunkRemoved`、`Metrics`，默认 `ChunkSize` 为 `defaultChunkSize = 10 * 1024 * 1024`，`StaleTimeout` 为 `defaultStaleTimeout = 100 * time.Millisecond`。

### chunkWriter 与记录格式

`chunkWriter` 持有 `dir`、`maxSize`、`f *os.File`、缓冲写器 `w lazyBufferedWriter`、`size`、`recordCount`、`reader *chunkReader` 与 `lastSeq int64`（只增不减，防止时钟回拨导致文件名重排）。头固定 `chunkHeaderSize = len("WV8Q") + 1 + 8` 字节；名称 `chunk-<seq>.bin` 以 `chunkTimeNow` 的微秒值生成，若与已有名冲突就递增重试直到 `createChunkMaxAttempts = 1000`。`chunkRef` 只记 `path`、`count`、`size`，是读端列表里的一格；`chunk` 则是打开后的句柄。派生命名由正则区分：`chunk-\d+\.bin$` 是数据块，`chunk-\d+\.bin\.processed$` 是已处理墓碑，`.corrupt` 是被隔离的损坏块，互不匹配，避免被当成数据重读。

### Scheduler 与 queueState

`Scheduler` 持有队列映射 `queues`、`chans`（每个 worker 一个接收通道）、`Workers`、`RetryInterval`、`ctx`。`queueState` 是每个注册队列的调度状态：`q Queue`、`paused bool`、`retryAfter time.Time`、`scheduled` 与 `activeTasks` 两个共享计数、`ctx`/`cancelFn`。`Task` 接口只有 `Key() uint64`、`Op() uint8`、`Execute(ctx) error`；`Batch` 含 `Tasks []Task`、`Ctx`、`OnDone`、`OnCanceled`。实现了 `TaskGrouper` 的 `NewGroup` 可以把同类任务合成 `TaskGroup`。

### VectorIndexQueue 的队列包装

`VectorIndexQueue` 内嵌 `*queue.DiskQueue`，另有 `shard *Shard`、`scheduler *queue.Scheduler`、`vectorIndex VectorIndex`、`metrics *VectorIndexQueueMetrics`、`dims atomic.Int32`（首个向量的维度，用于校验后续向量长度）、`asyncEnabled bool`、`switching atomic.Bool`。消费时 `vectorIndexQueueDecoder` 把记录首字节解释为操作码：`vectorIndexQueueInsertOp`、`vectorIndexQueueDeleteOp`、`vectorIndexQueueMultiInsertOp`、`vectorIndexQueueMultiDeleteOp`；随后是 8 字节大端 docID，单向量为 2 字节长度加若干 4 字节 float 位，多向量每行再带 2 字节子长度。几何属性队列用独立 ID 与 `geoQueueChunkSize = 24 * 1024` 的较小块，防止一个超大块在只有一个 worker 时饿死别的队列。

### 默认值与环境变量

`newVectorIndexQueueWithID` 用 `shard.path()` 下的 `QueueDirName(queueID)` 作为 `Dir`，并以 `ASYNC_INDEXING_STALE_TIMEOUT` 覆盖 `StaleTimeout`；调度器侧时间间隔由 `intervalFromEnv` 从环境变量读取（`RetryInterval` 等），`vectorIndexQueue` 的 `ChunkSize` 为零时退回 `DiskQueue` 默认的 10MB。

### 磁盘文件与内存计数的对应

队列目录里同时存在几类文件，读账时要分清。数据块是 `chunk-<seq>.bin`，配一个固定头与若干"长度前缀 + 记录"；`chunkRef` 是读端列表对它们的轻量描述（路径、条数、字节数），读端只持有 `chunkRef` 列表而不是把内容载入内存。`.processed` 是已处理墓碑，表示块里记录已刷盘、可以在安全时机删除；`.corrupt` 是损坏块改名后的 quarantine 副本，保留供排查而不参与调度。内存里 `recordCount` 只计入读端列表中的块，`diskUsage` 同理；因此 `Size()` 在 `finishChunk` 之后一定等于被移除块的计数，不会与磁盘上的实际任务数长期偏离。写入时 `Push` 会把含长度前缀的记录长度（`n`）累进 `diskUsage`，而 `chunkWriter.Write` 会把 `w.size` 与实际写入字节累进，这两处口径在正常路径下一致，重启时由 `analyzeDisk` 读文件大小重新累加 `<fileSize>`，从而回到同一口径。

<figure class="wiki-viz" data-viz="weaviate-diskq-vector-task-sequence" data-kind="sequence-diagram" data-title="入队到 Flush：一次写入触发的任务往返"></figure>

## 怎么实现的

### 写入路径：VectorIndexQueue.Insert 到 DiskQueue.Push

`Shard.updateVectorIndexesIgnoreDelete` 对每个目标向量调 `WithVectorIndexQueue(...)` 得到队列再 `Insert`。`VectorIndexQueue.Insert` 先检查 `asyncEnabled`：若关闭就直接 `common.AddVectorsToIndex` 写索引，不进队列；开启则逐条 `v.Validate`、用 `dims.CompareAndSwap(0, int32(v.Len()))` 记住首维并拒绝不一致长度的后续向量，然后 `encodeVector` 编成字节缓冲，`DiskQueue.Push` 追加。`delete` 路径类似，先把操作码与 docID 大端写入缓冲再 `Push`。`Push` 复制记录、前置 4 字节长度，在锁内写入写端并更新 `lastPushTime`、`recordCount`、`diskUsage` 与两项指标。

### 写入的边界：容量由谁约束

`Push` 只拒绝已关闭队列和空记录；`chunkWriter.Write` 只负责在写满 `maxSize` 时封块新建，不拒绝内容。因此"队列不停增长"在磁盘上表现为不断增加 `chunk-N.bin`，内存侧 `recordCount` 只是计数器。真正保护资源的是**上游的数据量控制**与**消费侧批大小**：几何队列用更小的 chunk 限单批工作量，HNSW 一类调用方在 `fillQueue` 里每 1000 条就 `Insert` 一批滚动写入，避免一次性把所有向量读进内存。若想在上游施加背压，需要由调用方轮询 `Size()` 或 `GetShardQueueSize` 自行决定，队列本身不提供拒收机制。

### 读取路径：readChunk、decodeChunk 与 Batch

`readChunk` 调 `chunkReader.ReadChunk`，遇到 `errChunkProcessed` 触发 `finishChunk` 收尾，遇到文件缺失走 `dropMissingChunk` 并记日志说丢了多少条，遇到空文件删除并记错误，遇到损坏头走 `quarantineChunk` 隔离，其他错误原样返回。取到 chunk 后 `decodeChunk` 循环读长度再读记录，`decodeTask` 会捕获解码 panic 转成错误；某条解码失败只跳过该条并记为 `undecodable`，继续后面的记录。全部成功无异常时返回任务数组；有损坏信号时也随批次带上，等这批任务处理完再隔离文件，不丢弃能救出的记录。

### 处理成功的确认

`Batch.OnDone` 里的顺序是：先调 `onBatchProcessed`（索引刷盘），如果它返回错误，就 `retryLater(q.id)` 并**保留**这块 chunk；否则调 `finishChunk(c.path, corruptChunkErr)`，把它删除或隔离。`finishChunk` 内部调 `removeChunk`（`os.Remove` 后 `forgetChunk`）或 `quarantineChunk`（改名到 `.corrupt` 并从队列计数移除）。`forgetChunk` 从 `q.r.forget(path)` 拿回 `ref`，在 `m` 锁内减 `recordCount`、`diskUsage` 并更新指标，最后调 `onChunkRemoved` 钩子。这样"删文件"和"减计数"在同一处配对，不会出现计数残留。

### Init 的完整顺序

`NewDiskQueue` 只校验四项必填、套上字段默认值并构造结构体，不碰磁盘。`Init` 才 `os.MkdirAll` 建目录、`analyzeDisk` 算 `chunkList` 与计数、`newChunkReader(dir, chunkList)`、`newChunkWriter(dir, q.r, q.Logger, chunkSize)` 接管最后一块，把写端新增的记录数加回 `recordCount` 并记 `diskUsage`，最后设 `lastPushTime = time.Now()`。`VectorIndexQueue` 构造时仅在 `asyncEnabled` 为真时才调用 `q.Init()` 并 `scheduler.RegisterQueue(&viq)`；否则整个队列只是占位。`Close` 会先置 `closed` 再 `UnregisterQueue`，然后关写端与读端。

### 调度与按 key 分区

`Scheduler.dispatchQueue` 把一批任务按 `t.Key() % uint64(s.Workers)` 分配，保证同一 key 的任务总落到同一个 worker，从而避免同一个 docID 的增删乱序。随后 `compressTasks` 把连续同 `Op()` 的任务合成 `TaskGroup`，如 `AddBatch(ctx, ids, vectors)`。分区完成后先数出非空分区数为 `pending`，每个分区执行完成回调 `complete(true)` 或失败回调 `complete(false)`；当 `failed` 为真且所有分区都回调后，执行 `batch.Cancel()` 并 `q.RetryAfter(s.RetryInterval)`，否则 `batch.Done()`。`sendToAvailableWorker` 遍历 worker 通道非阻塞投递，满了就等 100ms 再试，直到上下文取消。

### VectorIndexQueue 的消费

解码出的 `Task` 的 `Execute` 依据操作码分派：插入调用 `idx.Add` 或 `idx.AddMulti`，删除调用 `idx.Delete` 或 `idx.DeleteMulti`；成组的 `TaskGroup.Execute` 则调用 `AddBatch`/`Delete(id...)` 等。`OnBatchProcessed` 先 `store.WriteWALs()` 再 `vectorIndex.Flush()`，并把错误向上返回给 `DiskQueue.DequeueBatch` 的成功回调，从而"索引刷盘失败则回放该块"。`BeforeSchedule` 会检查 `switching` 压缩开关与 `checkCompressionSettings`：若索引实现提示达到压缩阈值，就在 `activeTasks == 0` 时暂停队列、执行升级并在回调里恢复。

### 指标与状态

`DiskQueue.Metrics()` 返回 `*queue.Metrics`，它持有 `queueSize`、`queueDiskUsage` 两个 Gauge 与 `partitionProcessingDuration` 观测器：`Size(size)` 与 `DiskUsage(size)` 分别设置前两者，`TasksProcessed(start, count)` 记录分区处理耗时；`Size`/`DiskUsage`/`TasksProcessed` 分别在 `Push`、`forgetChunk` 与 `dispatchQueue` 回调里被调用。`VectorIndexQueueMetrics` 只计 `insertCount`、`deleteCount` 两个计数器，在 `Insert`/`delete` 上按条数累加。`Scheduler.logQueueStats` 在调试级别记一次出的任务数。节点状态下 `VectorIndexingStatus` 由分片 `GetStatus()` 给出，`VectorQueueLength` 是各队列 `Size()` 之和；`RemoteIndex.GetShardQueueSize` 经守护端 `indices.getGetShardQueueSize` 路由到 `Index.IncomingGetShardQueueSize`，读取的是这个求和值。

### 暂停、备份与保留

`Pause` 调 `scheduler.PauseQueue(id)`，若不需要立刻返回还会 `Wait` 等当前任务完成；它不阻止 `Push`，所以暂停期间新任务会继续填充 chunk。`PrepareForBackup` 暂停队列、`Flush` 缓冲、`Promote` 当前块使之后只有只读文件，再 `EnableMaintenanceMode`；这样备份时长块不会被删。`DisableMaintenanceMode` 之后会清掉墓碑及其对应的块文件；若处于 `retained` 状态则按 `retainedFrom` 保留编号不小于它的块。`Rewind` 把保留的已处理块重新加回读端列表，供新索引第一次启动时重放；已处理但被保留的块以 `.processed` 墓碑存在，直到 `ReleaseRetention` 或 `DisableMaintenanceMode` 之后才清。

### 与更高层的衔接

`fillQueue` 在 `AsyncIndexingEnabled` 为真时把 LSM 里尚未被索引认领的向量送进队列，重启后进行幂等补齐；`FillQueue` 是导出入口，`Index` 初始化流程里也会调用它。`Shard.ForEachVectorQueue`/`ForEachGeoQueue` 遍历各队列，用于状态查询、备份、关闭与丢弃。`drop` 时对队列调 `Drop` 会 `Close` 再 `os.RemoveAll(q.dir)`；`shard_shutdown` 则该关的关、该放的放。`Accept` 路径上，异步索引开启的分片其 `VectorIndexingStatus` 会报 `INDEXING`，直到队列处理完才变 `READY`。

### 从备份恢复的细节

备份开始前 `PrepareForBackup` 封块，使正在写的 chunk 也变成不可变文件；否则恢复队列时，备份拷贝的旧版本 chunk 可能与新建或后续追加的块冲突。恢复时 `analyzeDisk` 先清掉上次维护模式残留的 `.processed` 墓碑文件，再逐个识别数据块；`chunkWriter.Open` 接管最后一个块继续写。这就是队列目录本身能作为一份完整备份快照的原因：它只含只读的块文件和墓碑。

## 一次操作里数据怎么变

假设一个异步索引分片收到一条带向量的对象，`Shard.updateVectorIndex` 辨认出目标向量索引后走到 `updateVectorIndexesIgnoreDelete`，调 `WithVectorIndexQueue` 取到队列并 `Insert`。`Insert` 校验向量并记下维度，把操作码、docID、长度与浮点位编进缓冲，逐条 `DiskQueue.Push`：缓冲前面加上 4 字节长度，追加到当前 `chunk-<ts>.bin`，写端 `recordCount` 加一、`diskUsage` 加上实际写入字节数，`recordCount` 与 `diskUsage` 两项指标同步更新。此时任务在磁盘上，内存里只有计数。

调度器的 `scheduleQueues` 在下一轮随机遍历到该队列，发现 `Size() > 0` 且无活跃任务，`dispatchQueue` 调 `DequeueBatch`。`readChunk` 若发现旧块已处理就 `finishChunk` 跳过，直到拿到一个未处理的块（或等 `staleTimeout` 后把当前块 `Promote` 再读）。`decodeChunk` 把它解成一组 `Task`，调度器按 key 分区并压缩成组任务，投递给 worker；worker 调 `TaskGroup.Execute`，最终调到 `vectorIndex.AddBatch`。全部成功后 `batch.Done()` 触发 `OnDone`：`OnBatchProcessed` 先写存储的 WAL，再 `vectorIndex.Flush()`，成功后 `finishChunk` 删除该块并 `forgetChunk`，`recordCount` 减去这块的记录数，节点状态里 `VectorQueueLength` 随之下降。若 `Flush` 返回错误，块保留且调度器 `retryLater`，下一轮会再次读出同一块里的同一批记录并再试。

再看一次重启后首次启动：`Init` 调 `analyzeDisk` 拿到所有尚未处理的 `chunkRef` 并把它们的条数累加进 `recordCount`；随后 `newChunkReader(dir, chunkList)` 建立读端列表，`newChunkWriter(dir, q.r, q.Logger, chunkSize)` 的 `Open` 找到最新一块，如果它头里计数为零（写到一半的活动块）就边读长度边 `Discard` 数出已完整写入的条数，并在此过程中遇到不完整尾巴时 `Truncate` 到最后一个完整记录再 `Sync`；最后把写端新增的记录数加进 `recordCount`。这之后再进调度，`Size()` 已等于重启前未处理任务的真实总数；读到旧块时，块内记录经 `decodeChunk` 解出 `Task`，按 key 分区与压缩后执行 `Execute`，成功则 `Batch.Done` 删除该块并减 `recordCount`，于是节点状态里的 `VectorQueueLength` 逐步回落到零。

再设想另一种情况：几条任务送入时向量维度与首条不一致。`Insert` 用 `dims.CompareAndSwap(0, int32(v.Len()))` 记下首个维度，后面的记录若 `v.Len()` 与它不同就直接返回 `inconsistent vector lengths` 错误，并且该条不会被 `Push` 进队列；已经写入的前几条仍在块里，照常由调度器取走并刷盘。这样错误是逐条拦截的：坏数据不会进块，前面的好数据不受牵连。若 `asyncEnabled` 为假，`Insert` 根本不会走 `DiskQueue.Push`，而是直接 `common.AddVectorsToIndex`，队列在磁盘上也没有输出。

## 关键取舍

- **磁盘分块日志而非内存通道**：任务在断电后可从 `.bin` 块恢复，代价是每个任务要编码、前缀与同步；换来越过进程生命周期的持久性。
- **处理成功依赖索引刷盘**：`OnBatchProcessed` 失败就保留块重放，换来不丢任务，但同一批可能被重复执行，要求索引操作幂等。
- **队列不设容量上限**：`Push` 只在关闭或空记录时拒绝，保护资源靠上游节奏与小 chunk；换来的是写入路径简单、不会因"队列满"返回业务错误，但需要调用方自行观测 `Size()`。
- **调度器按 key 分区再组批**：同一 docID 的操作稳定落到同一 worker 保证有序，再把连续同类操作合成批减少索引调用次数。

## 边界与常见误解

- **没有"队列满就背压回拒上游"的实现。** `Push` 不检查容量上限，`DiskQueueOptions` 也没有 cap 字段；上游写入不会因为队列长而报"队列已满"。真正防止内存无界的是批大小与队列落盘：任务本身写磁盘，调用方按批滚动 `Insert`，而不是靠队列拒收。
- **队列长度不是背压信号，而是观测值。** `Size()` 返回待处理记录数，用于 `VectorQueueLength`、`GetShardQueueSize` 与指标；没有阈值与之比较。
- **崩溃后不是全量重来。** 头部损坏的大块会被隔离为 `.corrupt` 并保留现场，短头或空文件被删除，末尾半条记录被截断到最后完整记录；已处理的块由 `.processed` 标记不再重放。
- **"已处理"不等于已从磁盘删除。** 备份维护模式下会保留已处理块和墓碑，直到 `DisableMaintenanceMode` 或 `ReleaseRetention` 之后才清。
- **每个分片不是只有一个队列。** 每个向量目标（以及每个 geo 属性）各有一个 `VectorIndexQueue`；`VectorQueueLength` 是它们 `Size()` 的求和。
- **`Push` 的成功不代表立即被消费。** 写入只追加到当前 chunk，读端要等块封口（写满 maxSize 或空闲超过 `staleTimeout`）或调度器按名取到旧块；因此新任务的可见延迟由块大小与超时决定，而不是由某个背压阈值决定。暂停状态下 `Push` 仍会继续写入，只是调度端不再派发。
- **不要期待 `Push` 返回"队列已满"。** 搜遍 `queue` 包没有容量上限字段与拒收分支；若主核需要背压，应在调用侧按 `Size()` 或 `VectorQueueLength` 自行限流。

## 源码落点

- `adapters/repos/db/queue/queue.go`：`DiskQueue` 的全部生命周期、chunk 读写与恢复、维护模式与保留。
- `adapters/repos/db/queue/scheduler.go`：`Scheduler` 的调度、按 key 分区、组批与失败重试。
- `adapters/repos/db/vector_index_queue.go`：`VectorIndexQueue`、编解码与 `TaskGroup` 的执行分派。
- `adapters/repos/db/nodes.go`：`VectorQueueLength` 的求和。
- `adapters/repos/db/index.go`：`IncomingGetShardQueueSize` 与 `GetShardQueueSize`。

## 参考

- Weaviate 源码 [adapters/repos/db/queue/queue.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/queue/queue.go)
- Weaviate 源码 [adapters/repos/db/queue/scheduler.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/queue/scheduler.go)
- Weaviate 源码 [adapters/repos/db/vector_index_queue.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/vector_index_queue.go)

## 与主核 / AI 的关系

主核若要为向量索引或 embedding 构建做异步旁路，这套磁盘分块队列提供了可借鉴的三件东西：把任务写成带长度前缀的块文件而不是放在内存里；把"索引刷盘成功"作为删块的唯一前提，失败就回放；给每块设大小上限并在调度时按 key 分区再组批。同时要清醒地看到它不提供背压——需要的话应在调用侧用队列长度自行限流，而不是指望 `Push` 拒收。对于 AI 场景里反复重试的幂等写入，回放语义也要求索引的 Add 天然幂等。
