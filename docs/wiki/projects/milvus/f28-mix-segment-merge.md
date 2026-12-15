---
project: milvus
feature: mix-segment-merge
title: Mix 压缩：多段混合归并为目标大小的大段
page_type: feature
schema_version: 2
refs:
  - path: internal/datanode/compactor/mix_compactor.go
    symbols: [mixCompactionTask, NewMixCompactionTask, preCompact, mergeSplit, writeSegment, Compact, estimatedOutputSegmentCount, buildWriterOptions, GetBM25FieldIDs, getTTLFieldID]
  - path: internal/datanode/compactor/segment_writer.go
    symbols: [MultiSegmentWriter, NewMultiSegmentWriter, rotateWriterOrGrowCurrent, rotateWriter, closeWriter, GetCompactionSegments, SetSegmentMaxRows, compactionAlloactor, errCompactionSegmentIDsExhausted]
  - path: internal/datanode/compactor/merge_sort.go
    symbols: [mergeSortMultipleSegments]
  - path: internal/compaction/merge_sort.go
    symbols: [CanMergeSort]
  - path: internal/compaction/entity_filter.go
    symbols: [EntityFilter, NewEntityFilter, EntityFilterImpl, Filtered, GetDeletedCount, GetExpiredCount, GetMissingDeleteCount]
  - path: internal/datacoord/compaction/policy/helpers.go
    symbols: [HasTooManyDeletions, IsMixCompactionSelectable, GetExpectedSegmentSize, RowCappedSize, PlanMaxSegmentRows]
  - path: internal/datacoord/compaction/policy/policy.go
    symbols: [TriggerTypeSegmentSizeViewChange, CompactionTriggerType, GetCompactionType]
---

# Mix 压缩：多段混合归并为目标大小的大段

## 先讲个场景

一批数据在线写了几天，磁盘上留下一串大小不一的 sealed 段：有的接近目标大小，有的只有几兆，还有的因为导入或刷盘节奏留下了半空的段。查询节点加载集合时要把每个段都建索引、都挂到查询路径上，段越多，加载开销和搜索时要跨的段数就越多。用户希望系统能把这些碎片"归并成大段"：几个小段的行合到一起，按目标大小切成一个或几个新段，旧段随后被回收。

这就是 Mix 压缩（源码里的 `CompactionType_MixCompaction`）干的活。它和 L0 压缩完全不同：L0 只重写删除侧、不碰行数据；Mix 会把输入段的每一行真正读出来，过滤掉被删除和过期的行，再按时间戳写进新的段文件。需要强调一个事实：清单里把它叫 `MixCompactor`，但本地源码里并不存在这个标识——真正的实现类型是 `mixCompactionTask`（小写开头、非导出），构造入口是 `NewMixCompactionTask`。这一页按源码的真实命名走。

Mix 压缩有两条执行路径：默认走 `mergeSplit`，逐段读取、逐行过滤、写进一个能自动切段的 `MultiSegmentWriter`；当计划满足排序前提且配置打开时走 `mergeSortMultipleSegments`，用 `storage.MergeSort` 一次归并多个已排序输入。两条路径共用一个 writer，产出都是"目标大小附近"的新段。触发它的也不是定时器，而是 DataCoord 的策略：段太小太碎、或单段删除太多，任一条件越线就入队。这一页把从触发判定到逐行归并、再到段切分的完整链路讲清楚。

## 一句话职责

DataCoord 用 `HasTooManyDeletions` 与段大小/数量策略判定碎片压力并生成 `MixCompaction` 计划，`mixCompactionTask` 用 `mergeSplit` 或 `mergeSortMultipleSegments` 把多个输入段的存活行按时间序归并，经 `MultiSegmentWriter` 按目标大小与行数上限切成新段，同时过滤删除与过期行、保留单调时间戳。

## 机制是什么

### 它解决什么

**第一，把段碎片收敛成目标大小的大段。** 输入是若干个大小不一的 sealed 段，输出是按 `plan.GetMaxSize()` 与 `plan.GetMaxSegmentRows()` 切分的新段。`MultiSegmentWriter.rotateWriterOrGrowCurrent` 在当前段写满字节数或行数时自动切到下一段，因此一次 Mix 压缩可能是 N 个输入段 → 1 个或多个输出段。段数下降直接减少查询节点要加载、要跨的段数量。

**第二，在归并的同时完成删除与 TTL 过滤。** `writeSegment` 为每个输入段构造 `compaction.EntityFilter`（它综合了 deltalog 删除、集合 TTL 与行级过期字段），逐行判断 `Filtered(pk, ts, expireTs)`：被删或过期的行不写进新段。所以 Mix 压缩不只是"搬行"，它顺手把删除物理化——输出段里不再含那些行，读路径后续也不必再为它们置删除位图。

**第三，保留时间戳的单调性。** 每个输入段的行带自己的时间戳，归并写出时 `overwriteRecordTimestamps(rec, seg.GetCommitTimestamp())` 用段的提交时间戳覆盖行时间戳。这样一来，输出段里来自不同输入段的行，时间戳按输入段的提交顺序单调，不会出现"后写进的行时间戳反而更早"的乱序——这正是清单里"归并后时间戳仍单调"的源码依据。

<figure class="wiki-viz" data-viz="milvus-mixmerge-collection" data-kind="collection-state" data-title="待合并段集合按大小排布：大段居中、小段两侧"></figure>

### 它不解决什么

- **不重排向量分布**。Mix 只按输入顺序归并、不按向量邻近搬行；按聚类重排是 Clustering 压缩的职责。
- **不做删除的精确行过滤之外的语义**。过滤依赖 `EntityFilter` 的删除表与 TTL，BF 之类候选机制不在这里；误报与缺失的语义在过滤器里判定。
- **不一定输出一个段**。输出段数由目标大小与行数上限决定，`estimatedOutputSegmentCount` 只是预分配 ID 时的估算，实际可能更多。
- **不强制排序**。默认 `mergeSplit` 输出是非排序段，需要后续 sort compaction 补排序标记；只有满足 `CanMergeSort` 时才输出保持排序的段。
- **不处理正在导入或不可见的段**。`IsMixCompactionSelectable` 排除 `GetIsInvisible()` 的段，只收已排序段（或按命名空间排序的段）。

### 上下游是谁

- **上游**：DataCoord 的触发策略——段大小视图变化（`TriggerTypeSegmentSizeViewChange`）、单段删除过多（`HasTooManyDeletions`）、强制合并等，经 inspector 生成 `CompactionPlan`（类型为 MixCompaction）派给 DataNode。
- **下游**：`MultiSegmentWriter` 写出字段 binlog、stats log、BM25 log 与 manifest，结果封装成 `CompactionSegment` 回报 DataCoord 登记。
- **邻居**：`compaction.ComposeDeleteFromDeltalogs` 收集每个输入段的删除表，`EntityFilter` 做行级过滤，`storage.MergeSort` 是排序归并路径的底层实现。

## 数据结构长什么样

### mixCompactionTask：一次 Mix 任务的全部上下文

`mixCompactionTask` 持有 `binlogIO io.BinlogIO`、`cm storage.ChunkManager`、`currentTime time.Time`、`plan *datapb.CompactionPlan`、`ctx` / `cancel`、`collectionID` / `partitionID`、`targetSize int64`、`maxRows int64`、`bm25FieldIDs []int64`、`done chan struct{}`、`tr *timerecord.TimeRecorder`、`compactionParams compaction.Params`、`sortByFieldIDs []int64`、`ttlFieldID int64`、`lobContext` 与 `estimatedOutputSegmentCount`。`NewMixCompactionTask` 把上下文、IO、存储、计划与参数装进去，`currentTime` 取 `time.Now()`——这个时间是 TTL 过滤的基准，任务创建时固定，保证整次压缩对"是否过期"的判定一致。

### MultiSegmentWriter：能自动切段的输出器

`MultiSegmentWriter` 不是并发安全的（源码注释 `// Not concurrent safe`），它持有 `writer *storage.BinlogValueWriter`、当前段 ID `currentSegmentID`、`segmentSize`（字节目标）、`segmentMaxRows`（行数上限）、`currentRows`、schema、集合/分区/channel、`binLogMaxSize`、`res []*datapb.CompactionSegment` 与 `allocator *compactionAlloactor`。`NewMultiSegmentWriter` 组装它，随后调用方用 `SetSegmentMaxRows` 把计划里的行数上限灌进去。切段逻辑集中在 `rotateWriterOrGrowCurrent`：当前段已写字节 ≥ `segmentSize` 或行数 ≥ `segmentMaxRows` 时，调 `rotateWriter` 关闭当前 writer、分配新段 ID、开新 writer。这个 writer 让"归并一段连续数据流"与"切成多个目标大小段"解耦——上游只管写行，切段由 writer 负责。

### compactionAlloactor：段 ID 与 log ID 的双预算

`compactionAlloactor`（源码拼写如此）把段 ID 分配器与 log ID 分配器绑在一起，外加一个 `segmentIDBudgetExhausted bool`。`allocSegmentID` 在预算耗尽时返回 `errCompactionSegmentIDsExhausted`。`rotateWriterOrGrowCurrent` 捕获这个错误后不是失败，而是标记预算耗尽并继续往当前段写——"预分配的段 ID 用完了就别切了，把当前段写满"是一个务实的降级：段可能超过目标大小，但不会让任务因 ID 不够而失败。这个细节对理解"输出段数可能超估算"很关键。

### EntityFilter：删除与过期的统一判定

`compaction.EntityFilter` 接口提供 `Filtered(pk, ts, expireTs)` 与 `GetDeletedCount` / `GetExpiredCount` / `GetMissingDeleteCount` 等计数。`NewEntityFilter` 用删除表、集合 TTL、当前时间与段提交时间构造 `EntityFilterImpl`。逐行过滤时，主键和行时间戳决定"是否被删除"，过期时间（TTL 字段或集合 TTL）决定"是否过期"，任一命中就返回 true 让该行被跳过。计数在收尾时上报指标（`DataNodeCompactionDeleteCount` / `DataNodeCompactionMissingDeleteCount`），让运维能看到这次归并到底丢了多少行、有多少删除没找到对应行。

### 两条路径共享的 writer 配置

`buildWriterOptions` 给 writer 加上存储配置、loon FFI、存储格式；当预估输出段数大于 1 且开了 `EnableDeferredBloomFilter` 时，用 `DefaultPkStatsConfig(maxRows)` 加 `UseDeferredBloomFilter = true`，避免单输出场景里哈希缓存的额外开销。LOB/TEXT 列根据 `lobContext` 决定是否 REUSE_ALL 或 REWRITE_ALL。`mergeSplit` 与 `mergeSortMultipleSegments` 都调它生成 `writerOpts`，所以两条路径生成的段在物理格式与索引配置上一致。

### 预分配 ID 区间的含义

计划里的 `PreAllocatedSegmentIDs` 与 `PreAllocatedLogIDs` 是两个 `IDRange`（Begin/End）。`mergeSplit` 与 `mergeSortMultipleSegments` 都把它们交给 `NewLocalAllocator`，再经 `NewCompactionAllocator` 绑成双预算分配器。预分配的意义是让 DataNode 在压缩过程中不再访问 etcd 申请 ID——段与 log ID 在计划生成时一次性划好区间，压缩是"离线分配、本地消费"。如果估算低估了输出段数，`compactionAlloactor` 会用完预算并触发上一节说的降级；如果估算高估，未用的 ID 只是浪费一段区间，不影响正确性。理解了这一点，就能明白为什么 `estimatedOutputSegmentCount` 只用于 LOB 策略与 bloom filter 配置，而不是用来硬限制输出段数——真正决定切段的是 writer 的字节与行数阈值。

<figure class="wiki-viz" data-viz="milvus-mixmerge-steps" data-kind="step-machine" data-title="mixCompactionTask 逐段归并的推进步骤"></figure>

## 怎么实现的

### 第一步：DataCoord 判定碎片压力并入队

Mix 压缩的触发不靠定时器。段大小视图变化时走 `TriggerTypeSegmentSizeViewChange`，`policy.go` 的 `GetCompactionType` 把它映射到 `datapb.CompactionType_MixCompaction`。`policy/helpers.go` 的 `HasTooManyDeletions` 检查单段的三个指标：deltalog 文件数超过 `SingleCompactionDeltalogMaxNum`、删除行数占比超过 `SingleCompactionRatioThreshold`、删除日志总字节超过 `SingleCompactionDeltaLogMaxSize`——任一越线就返回 true，把该段列为单段压缩候选（单段压缩是 Mix 的一种特例）。`IsMixCompactionSelectable` 再补一道筛选：段必须非 invisible，且已按合并键排序（或按命名空间排序）。这些判定把"什么时候该压缩"变成压力驱动而非时间驱动。

### 第二步：计划生成时定目标大小与段数上限

DataCoord 生成计划时用 `GetExpectedSegmentSize` 取期望段大小：若集合所有稠密向量字段都是 DiskANN 索引，用 `DiskSegmentMaxSize`，否则用 `SegmentMaxSize`（乘 MB 转字节）。`RowCappedSize` 与 `PlanMaxSegmentRows` 把字节上限与行数上限对齐——字节目标小于期望段大小时，行数上限按比例缩小，保证规划器与 writer 对"段满了"的判断一致。计划里带上 `MaxSize`（目标字节）、`MaxSegmentRows`（行数上限）与预分配的段/log ID 区间。这个"规划时定死目标"的设计，让 writer 在归并时不必再问协调层。

### 第三步：任务构造与生命周期

`NewMixCompactionTask` 建 `context.WithCancel`，记录 `currentTime = time.Now()`，装好 IO、存储、计划、参数与排序字段。`Compact` 起 OTel span `MixCompact-<planID>`，先调 `preCompact` 做校验与初始化，再解压 binlog、构造 LOB 上下文，最后按 `CanMergeSort` 分叉到两条执行路径。`Complete` 与 `Stop` 通过 `done` 通道配对，和 L0 任务一样遵循 compactor 的异步协议。`currentTime` 在构造时固定这一点很重要：TTL 过滤基于"任务创建时刻"，而不是逐行读取的当前时间，否则一次长任务里前后行的过期判定会不一致。

### 第四步：preCompact 的校验与估算

`preCompact` 先 `CheckCtxValid` 拒绝已取消任务，再检查 `len(plan.GetSegmentBinlogs()) < 1` 与 `plan.GetMaxSize() == 0`——两者都是 DataCoord 生成计划的协议违规，报 `WrapErrServiceInternalMsg`。接着从第一个输入段取 collectionID / partitionID，用 `GetBM25FieldIDs` 与 `getTTLFieldID` 识别 BM25 字段与 TTL 字段，遍历所有输入段的 `FieldBinlogs` 累加 `currSize`（内存字节）与 `maxRows`（行数）。`estimatedOutputSegmentCount = ceil(currSize / targetSize)`，若有 `MaxSegmentRows` 还要取 `max(..., ceil(maxRows / maxSegmentRows))`。这个估算值喂给 `buildWriterOptions` 决定要不要开 deferred bloom filter，也喂给 LOB 策略决定 REUSE 还是 REWRITE。

### 第五步：解压 binlog 与选执行路径

`Compact` 调 `binlog.DecompressCompactionBinlogsWithRootPath(rootPath, plan.SegmentBinlogs)` 把所有输入段的 binlog 解压，再 `ensureLOBCompactionContext`。然后 `compaction.CanMergeSort(plan, compactionParams)` 判定：配置 `UseMergeSort` 必须打开；每个输入段必须按计划的合并键已排序（命名空间分区键看 `GetIsSortedByNamespace`，否则看 `GetIsSorted`）；输入段数不超过 `MaxSegmentMergeSort`。满足走 `mergeSortMultipleSegments`，否则走 `mergeSplit`。排序路径的额外收益是输出段保持排序标记，省掉后续 sort compaction；代价是每个 reader 持有一条 live record，reader 越多内存越高，所以有段数上限。

### 第六步：mergeSplit 为每个输入段建 reader 与过滤器

`mergeSplit` 用预分配的段 ID 和 log ID 区间建 `NewCompactionAllocator`，再建 `MultiSegmentWriter` 并 `SetSegmentMaxRows`。它遍历 `plan.GetSegmentBinlogs()`，对每个段调 `writeSegment`。`writeSegment` 内部先 `ComposeDeleteFromDeltalogs` 收集该段删除表，构造 `EntityFilter`；再用 `newTextDecodedCompactionSegmentRecordReader` 建读取器，`NewRecordMaterializer(writerSchema, functions, existingFields)` 物化记录（补上函数字段等派生列）。读取器读一批、物化一批，逐行过滤、写出——这种"一个段一个 reader"的方式内存占用稳定，与排序路径的"所有 reader 同时开"形成对比。

### 第七步：writeSegment 的逐行过滤与切段写出

`writeSegment` 的读取循环里，每行取主键列与时间戳列，有 TTL 字段时再取过期列，调 `entityFilter.Filtered(pk, ts, expireTs)`。命中删除/过期时，把之前累积的连续存活区间用 `rb.Append(r, sliceStart, i)` 收进 `RecordBuilder`，并把 `sliceStart` 设为 -1；未命中时若 `sliceStart == -1` 就记下起点。一批结束时，把最后一段存活区间追加进 builder，`rb.Build()` 出记录，经 `overwriteRecordTimestamps(rec, seg.GetCommitTimestamp())` 覆盖时间戳后 `mWriter.Write(out)` 写出。这里有个重要注释：`Append` 不是原子的，失败的 builder 可能持有半行，绝不能让它进 `Build`——所以每次失败都 `rb.Release()` 并清理物化记录。没有删除行时走快路径，直接整批覆盖时间戳写出。

### 第八步：MultiSegmentWriter 的切段与结果收集

上游不断 `Write`，`MultiSegmentWriter` 内部在每次写前调 `rotateWriterOrGrowCurrent`。当前 writer 为空就 `rotateWriter` 分配第一个段；否则检查字节与行数是否满，满了就 `rotateWriter`：分配新段 ID、关闭旧 writer（`closeWriter`），用 `NewBinlogRecordWriter` 开新 writer，重置 `currentRows`。`closeWriter` 把旧 writer 的字段 binlog、stats log、BM25 log、manifest、过期分位数取出来，组装成 `CompactionSegment` 追加进 `res`，`Stats` 用 `buildCompactionOutputStats` 记下聚合体积。收尾时 `GetCompactionSegments()` 返回全部输出段；若一个都没产出（输入行全被过滤），`mergeSplit` 会补一个 `NumOfRows: 0` 的空段占位，保证计划有结果回报。

### 第九步：mergeSort 路径的并行归并

排序路径 `mergeSortMultipleSegments` 为每个输入段建 reader、`NewRecordMaterializer` 物化、`wrapReaderWithTimestampOverwrite` 包一层时间戳覆盖，再用 `ComposeDeleteFromDeltalogs` + `NewEntityFilter` 构造 `segmentFilters`。它按主键类型定义 `predicate`：递增 `segmentTotalRows`，取主键与时间戳、TTL 过期列，返回 `!segmentFilters[ri].Filtered(...)`。最后 `storage.MergeSort(binLogMaxSize, writerSchema, segmentReaders, output, predicate, sortByFields)` 一次归并所有 reader——每个 reader 堆顶一条 live record，按合并键选出最小的一条写出，被 predicate 拒绝的行直接跳过。这条路径用空间换时间：reader 数受 `MaxSegmentMergeSort` 约束，正是为了防止 live record 太多撑爆内存。

### 第十步：结果封装与索引内联

两条路径产出 `res` 后，`Compact` 调 `applyLOBCompaction` 处理 TEXT 列的 LOB 复用/重写，然后为每个输出段内联建文本索引（源码注释说明：只有排序输出建，因为非排序输出是中间态，后续 sort compaction 会重建，提前建是浪费）。最终返回 `CompactionPlanResult`，DataCoord 收到后把输出段的 binlog、stats、manifest 登记进元数据，旧输入段进入回收流程。`mergeSplit` 与排序路径虽然读法不同，但都收敛到同一个 `MultiSegmentWriter`，所以输出段的物理结构、manifest 与统计格式一致。

<figure class="wiki-viz" data-viz="milvus-mixmerge-trigger" data-kind="flow-chart" data-title="段数或删除比触发 Mix 压缩的判定分支"></figure>

## 一次操作里数据怎么变

看一个最小实例：三个输入段 S1（100 万行，1 MB 目标大小下接近满）、S2（20 万行）、S3（5 万行），其中 S2 有 3 万行被删、S1 有 1 万行过期。

| 步 | 动作 | 数据形态 | 说明 |
|---|---|---|---|
| 0 | 触发判定 | `HasTooManyDeletions(S2)=true` | 删除行数占比越线，S2 入队 |
| 1 | 计划生成 | targetSize=1 MB，预分配段/log ID | `GetExpectedSegmentSize` 定目标 |
| 2 | 任务构造 | `mixCompactionTask`，`currentTime=t0` | TTL 判定基准固定 |
| 3 | preCompact | `maxRows=125` 万，`estimatedOutput=2` | 累加输入字节与行数 |
| 4 | 解压 binlog | 三个段的 binlog 可下载 | `DecompressCompactionBinlogsWithRootPath` |
| 5 | 选路径 | `CanMergeSort=false` → `mergeSplit` | 输入非全排序 |
| 6 | 建 reader/filter | 每段一个 reader + EntityFilter | 删除表按段收集 |
| 7 | 逐行过滤 | S2 跳 3 万、S1 跳 1 万 | `Filtered(pk, ts, expireTs)` |
| 8 | 覆盖时间戳 | 输出行时间戳=段 commitTs | `overwriteRecordTimestamps` |
| 9 | 写出切段 | writer 满 1 MB 自动 rotate | 输出 O1、O2 两段 |
| 10 | 结果回报 | `CompactionPlanResult` | DataCoord 登记新段、回收旧段 |

两个观察点。第一，输出段数由数据量而非输入段数决定：3 个输入段归并后可能是 2 个（甚至 1 个）输出段，取决于字节与行数哪个先到上限。第二，归并同时把删除物理化了：S2 被删的 3 万行不再出现在输出段里，查询节点加载 O1/O2 时不必再为这些行置删除位图——这正是 Mix 压缩与 L0 压缩"只重写删除侧"的本质区别。

再看切段：假设 O1 写到 98 万行时字节目标到了，`rotateWriterOrGrowCurrent` 关闭 O1、`closeWriter` 把 O1 的 binlog/stats/manifest 收进结果，然后分配 O2 继续写。如果预分配的段 ID 正好用完，allocator 返回 `errCompactionSegmentIDsExhausted`，writer 标记预算耗尽并继续往 O1 写——O1 可能略超目标大小，但任务不会失败。这个降级在 Import 与 Mix 之间是一致的：宁可段稍大，也不丢数据或中断任务。

把这个实例换成排序路径会怎样？若三个输入段都带 `IsSorted` 标记且段数不超过 `MaxSegmentMergeSort`，`CanMergeSort` 通过，`Compact` 走 `mergeSortMultipleSegments`。此时三个 reader 同时打开，每个堆顶一条 live record，按合并键（通常是主键）选出最小的一条写出；`predicate` 对每条记录做同样的删除/TTL 判定。输出段仍交给同一个 `MultiSegmentWriter`，所以字节切段、时间戳覆盖、统计收集完全一致，唯一的差别是"读法"：mergeSplit 一次读一个段、输出非排序；mergeSort 一次读所有段、输出保序。选择哪条路径由输入是否已排序和段数上限决定，而不是用户能直接指定的开关——用户感知到的只是"压缩后搜索跨段更少"，内部走哪条是自适应结果。

## 关键取舍

**源码事实：** `internal/datanode/compactor/mix_compactor.go` 中 `preCompact` 用 `ceil(currSize/targetSize)` 与 `ceil(maxRows/maxSegmentRows)` 取最大值估算输出段数；`writeSegment` 用 `overwriteRecordTimestamps(rec, seg.GetCommitTimestamp())` 覆盖行时间戳；`segment_writer.go` 的 `rotateWriterOrGrowCurrent` 在段 ID 预算耗尽时标记 `segmentIDBudgetExhausted` 并继续写当前段；`internal/compaction/merge_sort.go` 的 `CanMergeSort` 要求所有输入按合并键排序且段数不超过 `MaxSegmentMergeSort`。

**架构推论：**

- mergeSplit 一次只读一个段，内存稳定，但输出非排序、需后续 sort compaction 补标记。
- mergeSort 一次开所有 reader，用空间换时间且输出保序，代价是 reader 数受硬上限约束。
-  writer 按字节与行数双阈值切段，让规划器与 writer 对"段满"判断一致，代价是两个阈值需要同步维护。
- 段 ID 预算耗尽时降级为"继续写满当前段"，避免任务失败，代价是输出段可能略超目标大小。

而有一处主核明显更强：`engine/db/` 的 VACUUM 有事务快照、可见性规则与 `EXPLAIN ANALYZE` 式执行计划；Mix 压缩的过滤只按删除表与 TTL，没有"为何这行对某快照可见"的可解释计划。

## 边界与常见误解

- **误解一：Mix 压缩会把所有输入并成一个段。** 不一定。`MultiSegmentWriter` 按目标字节与行数切段，输入 3 段可能输出 2 段甚至更多；`estimatedOutputSegmentCount` 只是预分配估算。
- **误解二：`MixCompactor` 是源码里的类型。** 不是。清单写的是 `MixCompactor`，本地源码里真正的实现是 `mixCompactionTask` 与 `NewMixCompactionTask`，没有导出 `MixCompactor` 类型。
- **误解三：Mix 压缩输出一定是排序段。** 不是。默认 `mergeSplit` 输出非排序段，需要后续 sort compaction；只有 `CanMergeSort` 通过才走保序的排序路径。
- **误解四：段 ID 用完了任务就失败。** 不是。`rotateWriterOrGrowCurrent` 捕获 `errCompactionSegmentIDsExhausted` 后标记预算耗尽、继续往当前段写，段可能略超目标但数据不丢。
- **误解五：触发靠固定定时。** 不是。段大小视图变化、单段删除过多（`HasTooManyDeletions`）、强制合并等压力条件才入队；`MixCompactionTriggerInterval` 只是策略轮询节拍，真正决定压不压的是压力阈值。
- **误解六：归并会把删除标记带到输出段。** 不会。存活行才写进输出段，被删/过期的行在 `EntityFilter.Filtered` 处被跳过，输出段不再含这些行——这就是删除物理化。
- **误解七：`estimatedOutputSegmentCount` 是输出段硬上限。** 不是。它只用于选择 bloom filter 配置与 LOB 策略；真正切段由 writer 的字节与行数阈值决定，预分配 ID 用完时还会降级为继续写当前段。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/datanode/compactor/mix_compactor.go` | `mixCompactionTask` / `NewMixCompactionTask` | Mix 任务状态与生命周期 |
| `internal/datanode/compactor/mix_compactor.go` | `preCompact` / `mergeSplit` / `writeSegment` | 校验估算、逐段归并、逐行过滤 |
| `internal/datanode/compactor/segment_writer.go` | `MultiSegmentWriter` / `rotateWriterOrGrowCurrent` | 按目标大小与行数自动切段 |
| `internal/datanode/compactor/merge_sort.go` | `mergeSortMultipleSegments` | 排序归并路径 |
| `internal/compaction/merge_sort.go` | `CanMergeSort` | 排序路径准入判定 |
| `internal/compaction/entity_filter.go` | `EntityFilter` / `NewEntityFilter` | 删除与 TTL 的行级过滤 |
| `internal/datacoord/compaction/policy/helpers.go` | `HasTooManyDeletions` | 单段删除压力触发判定 |

## 参考

- [Milvus mix compaction 源码](https://github.com/milvus-io/milvus/blob/master/internal/datanode/compactor/mix_compactor.go)
- [Milvus compaction 文档](https://milvus.io/docs/compaction.md)
- [Milvus 段与存储说明](https://milvus.io/docs/storage.md)

## 与主核 / AI 的关系

Mix 压缩与 `engine/db/` 的 VACUUM/CLUSTER 同构：都是把多份物理记录读出来、过滤无效行、按目标写回新物理文件，再回收旧文件。逐行过滤对应主核的可见性判定，writer 自动切段对应主核按页面/段大小分裂写。

按内存预算与行数上限切段，对应主核 buffer pool 的脏页淘汰与并行算子内存上限；`errCompactionSegmentIDsExhausted` 的降级写满当前段，对应主核在空间不足时尽量完成而非中断。两条路径（mergeSplit / mergeSort）则像主核的顺序扫描与索引扫描：一个稳、一个快，按输入是否有序选择。

给 agent 的启示：

1. 把"何时压缩"做成压力驱动而非定时驱动，让资源花在需要的地方。
2. 让规划器与写入器共享同一组"段满"阈值，避免两边判断不一致。
3. 归并时顺手做行级过滤，把删除物理化，减少读路径负担。
4. 为有序输入准备快路径，但用硬上限约束其内存。
5. 预算耗尽时优雅降级（写满当前段）而非直接失败，同时把降级写进日志便于追踪。
