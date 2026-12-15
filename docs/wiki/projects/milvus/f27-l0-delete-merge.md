---
project: milvus
feature: l0-delete-merge
title: L0 快速合并：把删除标记按 Bloom Filter 拆分回目标段
page_type: feature
schema_version: 2
refs:
  - path: internal/datanode/compactor/l0_compactor.go
    symbols: [LevelZeroCompactionTask, NewLevelZeroCompactionTask, Compact, process, getMaxBatchSize, splitAndWrite, applyBFInParallel, loadBF, BatchApplyRet, GetSlotUsage]
  - path: internal/datacoord/compaction/policy/l0.go
    symbols: [L0CompactionPolicy, NewL0CompactionPolicy, Trigger, TriggerOneCollection, GroupL0ViewsByPartChan, OnCollectionUpdate]
  - path: internal/compaction/common.go
    symbols: [ComposeDeleteDataFromSegments, ComposeDeleteFromDeltalogs]
  - path: pkg/util/hardware/hardware_info.go
    symbols: [GetFreeMemoryCount]
---

# L0 快速合并：把删除标记按 Bloom Filter 拆分回目标段

## 先讲个场景

一个集合在线跑了几天，用户陆续删了几万条记录。Milvus 不会去改写这些数据所在的 sealed 段——它们早已上传对象存储、被多个查询节点加载，物理上不可变。删除只是被写成一个个很小的 L0 段：这些段里没有一行完整数据，只有一批 `(主键, 时间戳)` 删除对。随着删除越来越多，L0 段会越攒越多，查询节点加载段时要为每个 L0 段单独读一次删除日志、再把这些删除对折进段内位图；小文件多了，I/O 次数和删除重放的启动开销都会涨。

L0 压缩要解决的正是这个问题：把散落在多个 L0 段里的删除标记，按"哪条删除可能命中哪个 sealed 段"重新分组，为每一个目标段生成一份合并后的删除日志，并把这些结果登记回协调层。注意它并不"合并存活行"——sealed 段的数据文件一个字节都不动，L0 压缩的产物只是目标段侧新的 deltalog 路径。这是它和 Mix 压缩最本质的区别：Mix 会把多个段的行真正归并重写成一个大段，而 L0 只做删除侧的瘦身与重路由。理解这一点，就不会把这一页误读成"把小段拼成大段"。

这一页按源码真实路径把链路拆开：从 DataCoord 的 `L0CompactionPolicy` 判定哪些集合有 L0 积压，到 DataNode 的 `LevelZeroCompactionTask` 用 `process` 分批、用 `loadBF` 加载目标段主键 Bloom Filter、用 `applyBFInParallel` 并行筛选、再用 `splitAndWrite` 为每个段写回一份 deltalog。全文会反复强调一个事实：所谓"快速合并"快在不重排数据、只重写删除，代价是字段数据文件保持原样，读路径仍要在加载时把删除折进位图。

## 一句话职责

`L0CompactionPolicy` 按 L0 段变化触发压缩，`LevelZeroCompactionTask` 把所有 L0 段的删除对合成一份 `DeleteData`，分批加载目标 sealed 段的主键 Bloom Filter 做候选筛选，再按段把命中的删除写成新的 deltalog 并回报给协调层推进回放游标——全程不改写任何字段数据文件。

## 机制是什么

### 它解决什么

**第一，把"多个 L0 删除文件"收敛成"每段一份删除文件"。** 删除来了就写一个 L0 段，删除越多 L0 段越多。L0 压缩把所有 L0 段的删除对用 `ComposeDeleteDataFromSegments` 汇总成一份内存里的 `DeleteData`，再按目标段切开，为每个段产出一条 deltalog。查询节点加载段时面对的不再是一长串 L0 文件，而是每个目标段统一的一份删除视图，加载时的文件数显著下降。

**第二，用 Bloom Filter 把全量匹配降成候选筛选。** 一条删除要不要写进某个目标段，取决于那条主键是否存在于该段。精确判定要把段的所有主键读出来逐个比对，代价高。源码的做法是从目标段的 stats 里取出主键 Bloom Filter，用 `BatchPkExist` 批量问"这批主键是否可能在该段"。Bloom Filter 只给"可能命中"，误报会让某些删除被多写进不相关的段，但不会漏写——这是它换来性能所接受的代价。

**第三，用内存预算给批处理定规模。** L0 删除总量可能很大，一次性把全部目标段的 Bloom Filter 都加载进内存有 OOM 风险。`process` 用硬件空闲内存乘 `L0BatchMemoryRatio` 得到上限，再用 `getMaxBatchSize` 按删除数据体积算出每批能装多少个目标段，并受 `L0CompactionMaxBatchSize` 硬上限约束。这是典型的"以可观测资源预算驱动并发"设计。

<figure class="wiki-viz" data-viz="milvus-l0merge-steps" data-kind="step-machine" data-title="LevelZeroCompactionTask 从读删除到写回目标段的推进步骤"></figure>

### 它不解决什么

- **不重排、不合并存活行**。这是 L0 压缩与 Mix 压缩的分水岭。sealed 段的字段 binlog 一个字节不改，产出只有删除侧 deltalog。
- **不做精确存在性判定**。Bloom Filter 会误报，命中只是"可能存在"，最终的行级过滤由查询节点加载段时的 C++ `DeletedRecord` 按主键做。
- **不保证一次跑完所有目标段**。目标段按 `getMaxBatchSize` 切片分批，每批独立加载 BF、独立写回，批与批之间是串行的。
- **不处理外部集合**。`L0CompactionPolicy.Trigger` 明确跳过 `IsExternal()` 的集合，注释写着 external collection 的 L0 压缩会被跳过。
- **不替协调层做元数据提交**。DataNode 只返回 `CompactionPlanResult`，段的删除日志登记、回放游标推进由 DataCoord 完成。

### 上下游是谁

- **上游**：DataCoord 的 `L0CompactionPolicy` 在 L0 段变化时产出 `TriggerTypeLevelZeroViewChange` / `TriggerTypeLevelZeroViewIDLE` 事件，经 inspector 生成 `CompactionPlan` 派给 DataNode。
- **下游**：`storage.NewDeltalogWriter` 写出删除日志上传对象存储；结果里的 `Deltalogs` 被 DataCoord 用来更新段元数据并推进回放游标。
- **邻居**：`compaction.ComposeDeleteDataFromSegments` 负责把多个 L0 段的 deltalog 汇总，`pkoracle.NewBloomFilterSet` 与 `packed.NewStatsResolver` 负责 BF 的加载与路径解析。

## 数据结构长什么样

### LevelZeroCompactionTask：一次压缩任务的全部上下文

`LevelZeroCompactionTask` 嵌入 `io.BinlogIO`（提供 `Download` / `Upload`），另持有 `allocator allocator.Interface`、`cm storage.ChunkManager`、`plan *datapb.CompactionPlan`、`ctx` / `cancel`、容量为 1 的 `done chan struct{}`、`tr *timerecord.TimeRecorder` 与 `compactionParams compaction.Params`。`NewLevelZeroCompactionTask` 用计划的预分配 log ID 区间建出 `allocator.NewLocalAllocator`，用 `context.WithCancel` 把生命周期绑到父上下文。`Complete` 往 done 通道发信号，`Stop` 先 cancel 再等 done——这是 compactor 接口的异步任务协议，让执行器能在任务外优雅收尾。

### BatchApplyRet：并行 BF 命中的账本

`BatchApplyRet` 是一个别名结构：`StartIdx int` 加 `Segment2Hits map[int64][]bool`。`applyBFInParallel` 把全部删除主键按 `BloomFilterApplyBatchSize` 切片，每个切片提交一个 future，把结果以 `typeutil.ConcurrentMap[int, *BatchApplyRet]` 收集。`StartIdx` 记录这批在原数组里的起点，命中布尔切片与 `pks[startIdx:endIdx]` 一一对应——传下标而不是值本身，是为了让主键与时间戳在聚合时仍然对齐。

### segmentDeletes：按段聚合的删除对

`splitAndWrite` 内部定义一个局部 `segmentDeletes`，持有 `pks []storage.PrimaryKey` 与 `tss []typeutil.Timestamp` 两条平行切片。遍历命中矩阵时，第 i 个命中为真就取 `allDelta.Pks[startIdx+i]` 与 `allDelta.Tss[startIdx+i]` 分别追加进对应段的切片。平行数组布局让"命中 → 收集"这一步只是两次 append，无需构造临时对象。

### 目标段的 Bloom Filter 集合

`loadBF` 为每个目标段提交一个 future：先 `binlog.DecompressBinLogWithRootPath` 解压 stats log（V3 段是 no-op），再用 `packed.NewStatsResolver(segment.GetManifest(), ...).BloomFilterPaths(pkField.GetFieldID())` 从 manifest 解析出主键 Bloom Filter 路径。若段有 manifest 却解析不出任何 BF 路径，直接报 `WrapErrDataIntegrityMsg` 数据完整性错误——这不是"可以容忍的缺失"，而是计划非法。加载出来的主键统计交给 `pkoracle.NewBloomFilterSet` 构造成 BF 集合，用互斥锁写进结果 map，最后 `conc.AwaitAll` 等全部完成。

### DeleteData 与它的内存体积

`ComposeDeleteDataFromSegments` 产出的 `DeleteData` 持有 `Pks`、`Tss` 与 `RowCount`。它的 `Size()` 用来估算内存膨胀：`getMaxBatchSize` 以 `allDelta.Size()` 为 `baseMemSize`，与 `memLimit` 相除得到每批目标段数。`Compact` 在更早处还累加过所有 L0 段 deltalog 的 `MemorySize`，用 `l0MemSize > memLimit` 做一次硬门禁——超了直接返回 `ErrServiceMemoryLimitExceeded`，连 process 都不进。这里用的是字节数而非行数：主键是 varchar 时，每个主键的长度差异很大，字节数比行数更能反映真实内存压力。也正因为 `Size()` 只是估算而非精确分配量，源码才额外留了 `L0CompactionMaxBatchSize` 这个硬上限，防止估算偏差让单批目标段过多。理解了这两个数字的来源，就能明白为什么同一批删除在窄主键集合上能一次处理很多目标段，而在宽主键集合上批宽会被压得很小。

### 目标段列表里的两种 binlog 视图

`Compact` 面对的 `plan.GetSegmentBinlogs()` 混合了两类段，它们的 binlog 字段含义完全不同。L0 段只有 `Deltalogs`——删除日志里装的是主键与时间戳，没有任何向量或标量列；target 段（L1/L2 的 sealed 段）则带 `FieldBinlogs`（字段数据）与 `Field2StatslogPaths`（统计日志）。`loadBF` 只从 target 段的 stats log 里取主键 BF，`splitAndWrite` 只为 target 段写回 deltalog。两类段在 `lo.Filter` 里按 `Level == SegmentLevel_L0` 一刀切开，后面对它们的处理路径再无交集。这种"同一份计划里混装两种角色、入口处一次分流"的做法，让 DataCoord 只需生成一个计划就能描述"用哪些删除、路由到哪些目标"，代价是 DataNode 必须在入口就校验两类段都不为空——`targetSegments` 为空直接报协议错误，正是为了防止角色缺失时后续步骤拿到错误语义的数据。

<figure class="wiki-viz" data-viz="milvus-l0merge-state-diff" data-kind="state-diff" data-title="L0 压缩前后：删除文件数与段侧删除视图的变化"></figure>

## 怎么实现的

### 第一步：DataCoord 判定哪些集合有 L0 积压

`L0CompactionPolicy` 的 `Trigger` 先检查 ctx，再取 `Meta.GetCompactableSegmentGroupByCollection()` 得到每个集合的可压缩段，然后算出活跃集合与空闲集合的差集。它按集合遍历：`GetCollection` 返回 nil 就跳过，`IsExternal()` 为真也跳过（源码明确记录"skip l0 compaction for external collection"）。随后 `ActiveCollections.Read(collID)` 标记活跃，`GroupL0ViewsByPartChan` 按分区与通道把段分组，产出 `CompactionView`。活跃集合的视图进 `TriggerTypeLevelZeroViewChange`，空闲集合的进 `TriggerTypeLevelZeroViewIDLE`。这个区分让"新删除刚到"和"长期沉默"两类集合走不同调度优先级，避免空闲集合的 L0 一直得不到压缩。

### 第二步：手工触发走 TriggerOneCollection

除全局触发外，`TriggerOneCollection` 支持按集合手工触发。它先确认集合存在且非 external，再用 `SelectSegments` 过滤出"健康、已刷盘、未在压缩、未在导入、级别为 L0"的段。若一个都没有就直接返回空。这条路径说明 L0 压缩的候选集有严格的完整性要求：任何正在导入或正在压缩的段都不会被再次选入，避免同一批删除被两条任务重复处理。过滤条件里 `!segment.IsCompacting` 与 `GetLevel() == SegmentLevel_L0` 是最关键的两条。

### 第三步：任务构造与生命周期绑定

`NewLevelZeroCompactionTask` 把计划、IO、存储、参数装进任务，`context.WithCancel(ctx)` 让任务能被外部取消，预分配 log ID 区间交给 `allocator.NewLocalAllocator`。`Complete` 与 `Stop` 通过 `done` 通道配对：执行器任务结束时调 `Complete`，需要中止时调 `Stop`（先 cancel 再等 `Complete` 的信号）。`GetPlanID`、`GetChannelName`、`GetCompactionType`、`GetCollection`、`GetSlotUsage` 这一组 getter 把任务元数据暴露给调度层。`GetCollection` 直接取 `plan.GetSegmentBinlogs()[0].GetCollectionID()`——源码注释说明段列表长度在入队前已校验，所以这里不做越界保护。

### 第四步：Compact 的入口校验与段分类

`Compact` 起一个 OTel span `L0Compact`，记录排队等待时长，用 `funcutil.CheckCtxValid(ctx)` 拒绝已取消或超时的任务。随后用 `lo.Filter` 把计划的段列表切成两半：`l0Segments` 是 `Level == SegmentLevel_L0` 的删除段，`targetSegments` 是其余级别的sealed 段。如果 `targetSegments` 为空，返回 `WrapErrServiceInternalMsg("illegal compaction plan with empty target segments")`——源码注释明确这是 DataCoord 生成计划的协议违规，不是用户输入。这个校验很关键：没有目标段就没有"删除要路由到哪里"的答案，任务无法进行。

### 第五步：解压 L0 binlog 并估算删除内存

`Compact` 调 `binlog.DecompressCompactionBinlogsWithRootPath(rootPath, l0Segments)` 把所有 L0 段的 binlog 解压（把 LogID 还原成可下载地址）。接着遍历每个 L0 段的 `Deltalogs`，把里面每条 binlog 的 `MemorySize` 累加成 `memorySize`。这一步是内存门禁的前置：它给出的 `l0MemSize` 会在 `process` 里与上限比较。注意这里累加的是删除 binlog 的字节数，而不是行数——删除对里主键是 varchar 时，字节数比行数更能反映实际内存压力。

### 第六步：process 的内存硬门禁

`process` 先用 `hardware.GetFreeMemoryCount()` 读机器空闲内存，乘 `DataNodeCfg.L0BatchMemoryRatio` 得到 `memLimit`。如果 `float64(l0MemSize) > memLimit`，直接返回 `merr.Wrap(merr.ErrServiceMemoryLimitExceeded, ...)`，错误信息里带上请求内存与上限的具体数值。这是一个硬失败而非降级：内存不够时宁可让这次 L0 压缩失败、下次重试，也不冒险把节点压垮。设计取向很清楚——段维护属于后台任务，稳定性优先于吞吐。

### 第七步：汇总全部 L0 删除对

过了内存门禁后，`process` 调 `compaction.ComposeDeleteDataFromSegments(ctx, pkField.DataType, l0Segments, WithDownloader(t.Download), WithStorageConfig(...))`，把所有 L0 段的 deltalog 下载、反序列化，聚合成一份 `allDelta`。这一步把"多个小删除文件"在内存里恢复成"一份按主键与时间戳排列的删除集合"，是后续按段拆分的数据源。它和 Mix 压缩里 `ComposeDeleteFromDeltalogs`（按单个段的删除构造 pk→ts 映射）是同一套删除读取工具的不同入口：前者跨段汇总，后者单段过滤。

### 第八步：用内存预算算批大小

`getMaxBatchSize(float64(allDelta.Size()), memLimit)` 计算每批能处理多少个目标段：初始 `batchSize = 1`，若 `memLimit > baseMemSize` 则取 `int(memLimit / baseMemSize)`；再读 `L0CompactionMaxBatchSize`，当它大于 0 且算出的 batchSize 超过它时收窄到上限，小于等于 0 表示不设上限。随后 `batch = ceil(len(targetSegments) / batchSize)`，把目标段切成若干批。源码注释强调 batchSize 控制的是"deltadata 在内存中的膨胀比"——批里目标段越多，同一批删除要同时对照的 BF 越多，内存占用越高。

### 第九步：逐批加载目标段 BF

每一批先调 `t.loadBF(ctx, batchSegments)`。该函数为每个目标段提交 future：解压 stats log、用 `packed.NewStatsResolver` 按主键 field ID 解析 BF 路径、用 `compaction.LoadStatsFromPaths` 下载统计、用 `pkoracle.NewBloomFilterSet(pks...)` 构造 BF 集合。解析出的路径为空但有 manifest 时报数据完整性错误。结果用互斥锁写进 `bfs` map，`conc.AwaitAll` 等待全部完成。并行加载让批内 N 个目标段的 BF 准备时间接近单个段，而不是 N 倍。

### 第十步：并行应用 BF 得到命中矩阵

`t.splitAndWrite(ctx, allDelta, segmentBfs)` 内部先调 `applyBFInParallel`。它把 `allDelta.Pks` 按 `compactionParams.BloomFilterApplyBatchSize` 切片，每片提交 `batchPredict`：建 `storage.NewBatchLocationsCache(pks)`，对每个段的 BF 调 `BatchPkExist(lc)` 得到布尔命中切片，塞进 `Segment2Hits`。结果以 `ConcurrentMap[int, *BatchApplyRet]` 收集，`StartIdx` 记住切片起点。`conc.AwaitAll` 等所有切片完成。这里的关键是把"M 个主键 × N 个段"的匹配矩阵按主键维度并行化，段维度则在每个 future 内顺序遍历。

### 第十一步：命中矩阵还原成每段删除对

回到 `splitAndWrite`：遍历 `retMap`，对每个 `(segmentID, hits)` 切片，第 i 个 `hit` 为真时取 `allDelta.Pks[startIdx+i]` 与 `allDelta.Tss[startIdx+i]`，追加进 `segmentData[segmentID]` 的 `pks` / `tss`。空切片的段被跳过，不为它写 deltalog。这里的主键与时间戳靠同一个 `startIdx + i` 下标取，保证平行数组不串位——这也是 `BatchApplyRet` 必须带 `StartIdx` 的原因。

### 第十二步：为每段写出 deltalog

对每个有命中的段，`splitAndWrite` 分配一个 log ID，按段是否有 manifest 选存储版本：有 manifest 走 `StorageV2`，用 `packed.UnmarshalManifestPath` 解析 base path 再 `metautil.BuildDeltaLogPathV3(basePath, logID)`；无 manifest 走 `StorageV1`，用 `metautil.BuildDeltaLogPath(rootPath, collectionID, partitionID, segmentID, logID)`。然后 `storage.NewDeltalogWriter(...)` 建 writer，`storage.BuildDeleteRecord(deletes.pks, deletes.tss)` 构造 Arrow 删除记录，一次 `writer.Write(record)` 写整条、`writer.Close()` 收尾。结果 `CompactionSegment` 的 `NumOfRows` 记删除条数，`Deltalogs` 带上 logID、路径、条目数、内存大小与时间戳范围，`Stats = buildCompactionOutputStats(nil, deltalogs, nil, 0)`——insert 侧为 nil，stats blob 大小为 0，这正是"L0 只写删除侧"的代码证据。

### 第十三步：无命中段也要回报确认

`process` 在拿到一批 `batchResults` 后，把有结果的段从 `segmentBFs` 里删除，然后对本批所有目标段做检查：仍留在 `segmentBFs` 里的说明这批删除没有命中它，追加一个只有 `SegmentID` 的空 `CompactionSegment`。源码注释解释得很清楚：一次成功的 BF 扫描已经证明了这些段没有匹配的删除，把它们的 ID 确切回报给协调层，就能推进它们的回放游标，而不必重新采样一个可能已经变化的段集合。这是 L0 压缩里一个容易被忽略但很重要的语义——"成功处理无命中"和"写出删除"同等重要。

### 第十四步：结果封装与错误收敛

所有批次完成后，`Compact` 把 `resultSegments` 装进 `datapb.CompactionPlanResult`，带上 PlanID、`State = completed`、Channel 与 Type，交给执行器上报。整条链路的错误收敛有三层：入口的 ctx 校验与段分类（协议违规）、process 的内存门禁（资源不足）、loadBF / splitAndWrite 的 I/O 与数据完整性错误。任何一层返回错误，`Compact` 都直接上抛，不产出半成品结果——这与 L0 段"删除标记本身可重复应用"的幂等性相配合：失败后重试不会造成重复删除。

<figure class="wiki-viz" data-viz="milvus-l0merge-gantt" data-kind="timeline-gantt" data-title="L0 压缩各批次与在线写入的时间重叠"></figure>

## 一次操作里数据怎么变

看一个最小实例：一个集合有一个 sealed 段 S1（100 万行、主键 int64），期间积累了 3 个 L0 段，每个含 1 万条删除对；另有 S2、S3 两个 sealed 段，删除大多与它们无关。

| 步 | 动作 | 数据形态 | 说明 |
|---|---|---|---|
| 0 | L0 段积累 | 3 个 L0 段，各 1 万删除对 | 删除来了只写小文件，不动 S1/S2/S3 |
| 1 | 策略触发 | `TriggerTypeLevelZeroViewChange` 事件 | `L0CompactionPolicy` 按活跃集合分组 |
| 2 | 任务构造 | `LevelZeroCompactionTask` | 预分配 log ID，绑定 cancel ctx |
| 3 | 段分类 | l0Segments=3，targetSegments=3 | 无目标段则报协议错误 |
| 4 | 内存估算 | `memorySize` ≈ 3 × 删除字节 | 超限直接 `ErrServiceMemoryLimitExceeded` |
| 5 | 汇总删除 | `allDelta` 3 万条 | `ComposeDeleteDataFromSegments` 跨段汇总 |
| 6 | 算批大小 | `getMaxBatchSize` → 比如每批 2 段 | 内存预算决定批宽 |
| 7 | 加载 BF | `bfs` 含 S1/S2 的 BF | `loadBF` 并行解析 manifest 取 BF 路径 |
| 8 | 并行筛选 | `BatchApplyRet` 命中矩阵 | `applyBFInParallel` 按主键切片并行 |
| 9 | 拆分删除 | S1 命中 2.8 万、S2 命中 200 | `splitAndWrite` 按 `startIdx+i` 还原 |
| 10 | 写回 deltalog | S1/S2 各一条新 deltalog | V2 路径 `basePath/_delta/<logID>` |
| 11 | 无命中确认 | S3 追加空 `CompactionSegment` | 证明无命中，推进回放游标 |
| 12 | 结果上报 | `CompactionPlanResult` completed | DataCoord 登记删除并推进游标 |

两个观察点。第一，字段数据完全没动：S1 仍是 100 万行的原始 binlog，变化只在 S1 侧多了一条合并后的 deltalog，查询节点加载 S1 时按这条日志置删除位图。第二，命中数 2.8 万而非 3 万，是因为 Bloom Filter 允许把不存在的删除"误投"给 S1——多写的几百条删除在 C++ `DeletedRecord` 按主键找行偏移时找不到对应行，会被计为 missing delete 而忽略，不影响正确性。这正是"候选筛选"而非"精确判定"的直观体现。

把时间维度也纳入考虑：L0 压缩启动后，在线写入并不会暂停。第 2 步分类时锁定的 3 个 L0 段是当时的快照，压缩期间新到的删除会写进新的 L0 段，不属于本次计划，自然也不会被本轮汇总——它们留给下一轮触发处理。这意味着一次 L0 压缩不追求"清空所有 L0"，而是"消化触发时刻已经积累的那一批"。这种设计让压缩任务有明确的输入边界，不会因为写入不停而永远追不上；代价是高并发删除场景下 L0 段可能持续有小批量积压，需要靠触发策略的活跃/空闲区分来反复调度。从查询视角看，整个压缩窗口内它读的始终是"sealed 段 + 旧删除视图"，直到新的 deltalog 被登记、下一次段加载才切换到合并后的视图——压缩不制造中间态的可见性混乱。

再推一步看分批：若目标段有 100 个、`getMaxBatchSize` 算出每批 20 个，则会跑 5 批。每批只把本批 20 个段的 BF 放进内存，批间 BF 被释放——用时间换空间。若某批里 S1 恰好没有命中，它也会被追加空结果，协调层据此推进它的游标，不会因为"这批没写文件"而卡住。批与批之间串行，但每批内部 `loadBF` 并行加载多个段的 BF、`applyBFInParallel` 并行筛查多片主键，所以单批的耗时接近"最慢那个段的 BF 加载"而非"段数 × 单段加载"。

## 关键取舍

**源码事实：** `internal/datanode/compactor/l0_compactor.go` 中 `process` 用 `hardware.GetFreeMemoryCount() * L0BatchMemoryRatio` 做硬门禁，超限返回 `WrapErrServiceMemoryLimitExceeded`；`getMaxBatchSize` 注释写"batchSize controls the expansion ratio of deltadata in memory"，`L0CompactionMaxBatchSize <= 0` 表示无上限；`splitAndWrite` 注释为"spilt all delete data to segments"，且 `buildCompactionOutputStats(nil, deltalogs, nil, 0)` 表明 insert 侧与 stats 侧为空；`process` 对无命中目标段追加空 `CompactionSegment` 以推进回放游标。

**架构推论：**

- Bloom Filter 把全量主键比对降为候选筛选，代价是误报会多写一些删除到不相关段，由加载侧按主键忽略。
- 以内存预算决定批大小，避免大 L0 在单次压缩中 OOM，代价是空闲内存波动会让吞吐不完全稳定。
- V2/V1 双路径按 manifest 是否存在选择，保护滚动升级兼容，代价是路径构造与错误分类更复杂。
- 无命中段也回报确认，让协调层前进而非重采样，牺牲一点结果消息体换取调度确定性。

而有一处主核明显更强：`engine/db/` 的 VACUUM/MVCC 有事务快照与可见性规则，能解释"为何删除对某快照生效"；L0 compactor 只按主键 + 时间戳重写删除，没有 `EXPLAIN ANALYZE` 式可见性计划或 `pg_locks` 等待链。

## 边界与常见误解

- **误解一：L0 压缩会把小段合并成大段。** 不会。它只重写删除侧 deltalog，sealed 段的字段 binlog 一个字节不动；真正把行归并成大段的是 Mix 压缩。
- **误解二：Bloom Filter 命中就等于该行真被删。** 不是。BF 只给"可能命中"，误报会把删除写进不相关段，最终按主键定位行偏移由查询节点的 C++ `DeletedRecord` 完成，找不到就忽略。
- **误解三：无命中的目标段不需要出现在结果里。** 恰恰相反。源码专门为它们追加只有 `SegmentID` 的空结果，让协调层能推进这些段的回放游标，避免下次重新采样。
- **误解四：内存不够时会降级成小批继续跑。** 不会。`l0MemSize > memLimit` 是硬失败，整次任务返回 `ErrServiceMemoryLimitExceeded`，等下次重试。
- **误解五：外部集合也会做 L0 压缩。** 不会。`L0CompactionPolicy.Trigger` 与 `TriggerOneCollection` 都显式跳过 `IsExternal()` 集合。
- **误解六：删除数据会参与目标段的行级合并。** 不会。`splitAndWrite` 只把命中的 `(主键, 时间戳)` 写成 deltalog，目标段的行数据既不读出也不重写；删除的最终行级生效发生在查询节点加载段时的 C++ 层。
- **误解七：BF 解析不到路径可以跳过该段继续。** 不可以。当段带 manifest 却拿不到主键 BF 路径时，`loadBF` 直接返回 `WrapErrDataIntegrityMsg`，把这种情况当作数据完整性错误而不是"暂时不可用"。源码的选择是宁可让任务失败重试，也不在 BF 缺失时盲写全量删除——那会把大量无关删除灌进目标段。
- **误解八：`Compact` 的 `memorySize` 累加与 `process` 的 `memLimit` 是同一回事。** 不是。前者是"输入 L0 删除日志的总字节数"，后者是"机器空闲内存 × 比例"得到的处理预算；前者超后者触发硬失败，后者再与 `allDelta.Size()` 一起决定批宽。混淆这两个数会得出"内存不够就少处理几个段"的错误结论。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/datanode/compactor/l0_compactor.go` | `LevelZeroCompactionTask` | L0 任务状态与生命周期 |
| `internal/datanode/compactor/l0_compactor.go` | `process` | 内存门禁、分批与无命中确认 |
| `internal/datanode/compactor/l0_compactor.go` | `getMaxBatchSize` | 按内存预算算批宽 |
| `internal/datanode/compactor/l0_compactor.go` | `applyBFInParallel` / `BatchApplyRet` | 并行 BF 命中矩阵 |
| `internal/datanode/compactor/l0_compactor.go` | `splitAndWrite` / `loadBF` | 按段拆分删除并写 deltalog |
| `internal/datacoord/compaction/policy/l0.go` | `L0CompactionPolicy` | L0 触发策略与候选集合 |
| `internal/compaction/common.go` | `ComposeDeleteDataFromSegments` | 跨段汇总删除对 |
| `pkg/util/hardware/hardware_info.go` | `GetFreeMemoryCount` | 空闲内存探针 |

## 参考

- [Milvus L0 compaction 源码](https://github.com/milvus-io/milvus/blob/master/internal/datanode/compactor/l0_compactor.go)
- [Milvus compaction 文档](https://milvus.io/docs/compaction.md)
- [Milvus 存储与删除机制说明](https://milvus.io/docs/delete.md)

## 与主核 / AI 的关系

L0 压缩与 `engine/db/` 的 VACUUM 同构：都是后台把"变更记录"按目标对象重路由，而不是原地改写主数据。Bloom Filter 的候选筛选对应主核索引扫描前的可见性/页目录过滤，都只给"可能相关"，精确判定留给更下层。

按内存预算分批对应主核 buffer pool 的脏页淘汰与并行 Hash Join 的内存上限；`ErrServiceMemoryLimitExceeded` 是硬失败，而 PostgreSQL 常通过 work_mem 与 spill 让计划继续执行。V2/V1 路径则像 heap page 与 TOAST 格式兼容。

给 agent 的启示：

1. 先用廉价候选过滤缩小范围，再做精确写入或校验。
2. 让批大小由可观测资源预算驱动，并提供显式上限。
3. 成功处理"无命中"也要产出确认，避免协调层重复采样。
4. 兼容多代物理格式时把分支集中在路径/编码边界。
5. 取消、超时、内存不足都要在任务生命周期中可追踪，而非静默丢弃。
