---
project: milvus
feature: sort-compaction
title: 单段重排 SortCompaction：把行序与常见查询顺序对齐
page_type: feature
schema_version: 2
refs:
  - path: internal/datanode/compactor/sort_compaction.go
    symbols: [sortCompactionTask, NewSortCompactionTask, preCompact, sortSegment, Compact, sortByFieldIDs]
  - path: internal/storage/sort.go
    symbols: [Sort, SortTimings, rowIndex, radixSortByInt64, keyInt64, keyString]
  - path: internal/util/importutilv2/reshard_schema.go
    symbols: [SortFieldIDs]
  - path: internal/datanode/compactor/timestamp_overwrite.go
    symbols: [timestampOverwriteRecord, overwriteRecordTimestamps, wrapReaderWithTimestampOverwrite]
  - path: internal/datanode/compactor/compactor_common.go
    symbols: [newCompactionSegmentRecordReaderWithFields]
  - path: internal/datanode/services.go
    symbols: [SortFieldIDs]
---

# 单段重排 SortCompaction：把行序与常见查询顺序对齐

## 先讲个场景

一个段写完之后，物理行序是写入顺序：数据按到达时间追加，主键散落在各处。查询侧按主键或分区键顺序扫描时，这种行序意味着频繁跳转——索引给出一批有序主键，回表时却要在段内来回跳。Milvus 的解决办法是把段"重排"一遍：读进整段、过滤掉删除与过期行、按存储顺序键排序、再写成一个新段，并在结果里打上 `IsSorted` 标记。此后 mix 压缩与建索引只吃已排序段，扫描也就顺着物理顺序走。

`sortCompactionTask` 是这条路径的执行者。它和 mix 压缩最大的区别在于输入只有一个段：`preCompact` 明确要求 `len(plan.GetSegmentBinlogs()) == 1`，否则返回"应该恰好处理一个段"的内部协议错误。它不需要跨段归并，只需要把一段读入、排好、写出。任务由 stats task 通道触发（flush 完成或聚类压缩写出后报信），不靠周期轮询。

这里要纠正清单里两处措辞。第一，"按主键或时间重排"不准确：真正的排序键由 `importutilv2.SortFieldIDs(schema)` 给出——普通集合是 `[主键]`，启用 namespace 分区键的集合是 `[分区键, 主键]`；时间列不参与排序，它只在删除过滤的 predicate 与时间戳覆盖里出现。第二，"相等看时间戳"也不准确：`storage.Sort` 的比较器只看 `sortByFieldIDs` 指定的列（int64 或 string），主键相等时比较器返回 0，稳定排序保持原相对顺序；时间戳通过 `wrapReaderWithTimestampOverwrite` 被统一覆盖成段的 commit_ts，作用是把导入/CDC 段的时间戳归一化，而不是参与排序。这一页按源码的真实分工讲。

## 一句话职责

`sortCompactionTask` 把单个已 Flushed 段的记录读出、过滤删除与过期行、按 `SortFieldIDs` 给出的存储顺序键在 `storage.Sort` 里稳定排序、写进一个新段，并在 `CompactionPlanResult` 里打上 `IsSorted` 或 `IsSortedByNamespace` 标记交还调度侧解锁后续压缩与建索引。

## 机制是什么

### 它解决什么

**第一，让物理行序与查询顺序一致。** 排序键来自 Schema 而非调用方随手给：`SortFieldIDs` 读主键字段，若 `UsesNamespacePartitionKey(schema)` 为真再加分区键字段，返回 `[]int64`。这个顺序与 Import V3 的落盘顺序共享，因此排序后的段既能加速按主键回表，也能配合 namespace 分区键做局部性优化。`datanode/services.go` 在分派 `SortCompaction` 任务时调用它，把结果传给 `NewSortCompactionTask`，任务自己不再推导排序键。

**第二，把"过滤 + 排序 + 写出"合成一次遍历。** `storage.Sort` 先把所有 reader 的记录读进来并按 predicate 选出有效行的 `rowIndex`，再把排序键抽成扁平切片、排序、按序写出。单段重排只是 `rr` 里只有一个 reader 的特例，但复用了同一套实现——不需要为它另写一套排序逻辑。`predicate` 按主键类型断言列（`Int64` / `VarChar`），取主键与时间戳，必要时取 TTL 列，交给 `EntityFilter.Filtered` 判定是否删除或过期。

**第三，用时间戳覆盖把导入段的时钟归一。** `wrapReaderWithTimestampOverwrite(rr, commitTs)` 在 commitTs 非零时把 reader 包一层：每帧返回一个 `timestampOverwriteRecord`，它的 `Column(TimeStampField)` 返回由 commitTs 填满的新数组，其他列回落到内层记录。这样 predicate 看到的时间戳是统一的段提交时间，写出段的时间戳也随之归一，之后 commit_ts 字段可以清零。这是导入与 CDC 段的特殊需求，普通 flush 段的 commitTs 为 0，包装直接返回原 reader，零开销。

### 它不解决什么

- **不跨段归并。** `preCompact` 强制单段输入；多段归并走 mix 压缩的 `mergeSortMultipleSegments`。
- **不按时间排序。** 时间列不进 `sortByFieldIDs`；它参与删除过滤与时间戳覆盖，不决定行序。
- **不做稳定的"主键+时间戳"双键比较。** 比较器只按排序键列逐一比，全等就返回 0；稳定性由 `slices.SortFunc` 与单 int64 键的 LSD 基数排序保证。
- **不重新计算 schema。** 排序键由分派侧从 Schema 推导后传入；任务只取 `t.plan.GetSchema()` 作为 writerSchema，不再调 `SortFieldIDs`。
- **不决定何时触发。** 触发由 `datacoord` 的 stats task 通道与 sort policy 负责（见 f34），任务只负责执行。

### 上下游是谁

- **上游**：`datanode/services.go` 在 `CompactionType_SortCompaction` 分支里校验预分配段 ID、调 `importutilv2.SortFieldIDs` 建任务；`datacoord` 的 sort policy 产出视图并派发。
- **下游**：`CompactionPlanResult` 里的 `CompactionSegment` 带 `IsSorted` / `IsSortedByNamespace`，调度侧据此解锁聚类任务与建索引。
- **邻居**：`storage.MergeSort` 是同一 sort.go 文件里的多路版本，`mixCompactionTask` 通过 `compaction.CanMergeSort` 在两个路径间选择；时间戳覆盖包装也被 merge-sort 路径共用。

<figure class="wiki-viz" data-viz="milvus-sort-compaction-steps" data-kind="step-machine" data-title="单段重排从读入到写出的推进步骤"></figure>

## 数据结构长什么样

### sortCompactionTask：单段任务的字段

`sortCompactionTask` 持有 `binlogIO`（上传）、`cm`（对象存储）、`currentTime`（TTL 判定基准）、`plan`、`ctx` / `cancel`、`collectionID` / `partitionID` / `segmentID`、`insertLogs`、`storageVersion` / `segmentStorageVersion`、`manifest`、`useLoonFFI`、`ttlFieldID`、`done`、`tr`（耗时记录）、`compactionParams`、`sortByFieldIDs` 与 `lobContext`。`segmentStorageVersion` 与 `storageVersion` 分开：前者是输入段自身的存储版本（决定 reader 走哪条读路径），后者是本次任务的输出版本（决定 writer 写 V2 还是 V3）。`sortByFieldIDs` 是分派侧算好的排序键，任务只读取。

### SortTimings：把一次排序拆成五段时间

`storage.SortTimings` 有 `ReadCost`、`FetchCost`、`SortCost`、`WriteCost`、`NumBatches`、`NumRows`。`FetchCost` 是 `RecordReader.Next()` 里等待下载与解码的时间；`ReadCost - FetchCost` 才是读循环本身（Retain 每条记录、对每行跑 predicate）的开销。这个拆分有明确的排障目的：读慢是因为对象存储，还是因为逐行处理——加读并发能治前者，治不了后者。单段任务在收尾日志里把这几段分别打出来，还上报 `DataNodeCompactionStageLatency`，标签是节点 ID、压缩类型与阶段名。

### rowIndex 与扁平排序键

`storage.Sort` 用 `[]rowIndex` 保存选中行，`rowIndex` 是 `{ri int32, i int32}`——第 ri 个 Record 的第 i 行。用值切片而不是指针切片，省掉每行一次堆分配。排序键按字段预抽成两种扁平结构：`int64Keys [fp][ri][]int64` 与 `stringKeys [fp][ri][]string`，抽取时对每个 Record 只调一次 `Column(fid)`。比较器因此不再做 map 查找与类型断言，只读两个平铺下标。`keyInt64` 与 `keyString` 是这两种键类型的枚举常量。

### 单 int64 键的基数排序

当 `len(sortByFieldIDs) == 1 && kinds[0] == keyInt64`（最常见的主键场景）时，`Sort` 走 `radixSortByInt64`：O(N) 稳定 LSD 基数排序，不调用比较器。多字段或 varchar 键才退回 `slices.SortFunc`，比较器按 `sortByFieldIDs` 的顺序逐列比较 int64 或 string，全等返回 0。这条分支解释了为什么"主键唯一"这件事很重要：单键基数排序快得多，而主键正好唯一，排序结果天然稳定。

### timestampOverwriteRecord：只换时间戳列的包装

`timestampOverwriteRecord` 包住一个 `storage.Record`，自己持有一个 `tsArray`。`Column(i)` 在 `i == common.TimeStampField` 时返回 `tsArray`，否则回落到内层；`TryColumn`、`Len`、`Retain`、`Release` 同理转发或平衡引用。`overwriteRecordTimestamps(rec, commitTs)` 在 commitTs 为 0 时原样返回 rec；非零时用 `Int64Builder` 填满 n 个 commitTs、对内层 `Retain` 后返回包装。`timestampOverwriteReader.Next()` 在推进前先 `Release` 上一帧包装（只释放自己创建的，commitTs 为 0 时返回的是内层别名，不能碰），`Close()` 同样清理。

### 两条 writer 版本线的区分

任务里 `storageVersion` 与 `segmentStorageVersion` 是两个独立字段，分别决定"输出写什么格式"与"输入按什么格式读"。前者来自 `t.compactionParams.StorageVersion`，传给 `storage.NewBinlogRecordWriter` 的 `WithVersion`；后者来自输入 segment 的 `GetStorageVersion()`，传给 reader 的 `WithVersion`。两者可以不同——一次排序往往就是把旧的 V1/V2 段写成当前版本的 V3 段。若把这两个值搞反，reader 会按输出版本去解输入文件，得到错误的列布局；`manifest` 字段（V3 段的元数据路径）也是按输入版本解释的。这组字段提醒：排序任务不只是"重排行"，还承担存储版本升级的副作用。

### LOB 上下文与 writer 选项

`sortSegment` 在构造 writer 前检查 `t.lobContext`：`ShouldRewriteAnyField()` 为真时按 `GetTextColumnConfigs` 生成 TEXT 列配置并加 `WithTextColumnConfigs`，`HasReuseAllFields()` 为真时加 `WithTextRefsAsBinary()`。这是因为 TEXT 列在 V3 里以外部 LOB 文件加内联引用存储，重排时要么重写这些文件、要么把引用当二进制原样搬运。reader 侧的 `GetSourceTextColumnConfigs(t.manifest)` 与 writer 侧的配置必须成对，否则文本解码与回写会对不上。`SortFieldIDs` 决定的只是排序键，LOB 处理是与之正交的另一条维度。

<figure class="wiki-viz" data-viz="milvus-sort-compaction-comparator" data-kind="tree-ops" data-title="排序比较器在排序键列上的判定路径"></figure>

## 怎么实现的

### 第一步：preCompact 锁定单段并解压 binlog

`preCompact` 先 `CheckCtxValid`，再检查 `len(t.plan.GetSegmentBinlogs()) != 1`——多段是内部协议违规，返回 `WrapErrServiceInternalMsg`。取唯一的 segment 填 `collectionID`、`partitionID`、`segmentID`，然后 `binlog.DecompressBinLogWithRootPath` 两次：一次对 `InsertBinlog` 与 `FieldBinlogs`，一次对 `DeleteBinlog` 与 `Deltalogs`。接着把 `insertLogs`、`storageVersion`、`segmentStorageVersion`、`manifest`、`useLoonFFI` 从 plan/params 抄进任务，`ttlFieldID = getTTLFieldID(schema)`。这些字段在后续 reader 构造里都要用，提前集中校验避免中途失败留下半初始化的任务。

### 第二步：Compact 串起四阶段

`Compact` 先查 ctx，开一个 span（名字却叫 `MixCompact-%d`，是历史遗留），调 `preCompact`，再 `initLOBCompactionContext` 初始化 TEXT 列的 LOB 策略。任一步失败都返回一个 `CompactionPlanResult{State: failed, PlanID: ...}` 而不是抛错——压缩任务以结果状态汇报失败，执行器据此记账。`sortSegment` 成功后才组装最终 planResult。这个"失败也返回结果而非 error"的约定与 mix、L0 等任务一致。

### 第三步：构造 writer 与过滤谓词

`sortSegment` 先取 `numRows = plan.GetTotalRows()`、`pkField = GetPrimaryFieldSchema(schema)`，用预分配的日志 ID 范围建 `allocator.NewLocalAllocator`，目标段 ID 取 `plan.GetPreAllocatedSegmentIDs().GetBegin()`。writer 选项包括 `WithUploader`（回调 `binlogIO.Upload`）、`WithVersion`、`WithStorageConfig`、`WithUseLoonFFI`、`WithWriterFormat`；若 LOB 上下文要求重写字段，再加 `WithTextColumnConfigs` 或 `WithTextRefsAsBinary`。然后 `ComposeDeleteFromDeltalogs` 加载删除主键，`NewEntityFilter(deletePKs, ttl, currentTime, commitTs)` 建过滤器，按主键类型造 predicate。

### 第四步：reader 包装的顺序

`newTextDecodedCompactionSegmentRecordReader` 负责把输入段读成 `RecordReader`，附带 `WithParallelChunkRead` 并发读配置；`logIfParallelReadIgnored` 在 manifest 或 StorageV1 输入上提示并发读被忽略。接着 `NewRecordMaterializer` 补齐缺失的函数输出列（见 f32），`newMaterializedRecordReader` 包一层；然后 `wrapReaderWithTimestampOverwrite` 再包一层；最后 `defer rr.Close()`。包装顺序是"解码 → 物化 → 时间戳覆盖 → 排序"，每层只改自己负责的那一维：物化补列，覆盖换时间列，排序整段重排行序。

### 第五步：调用 storage.Sort 一次完成过滤与排序

`storage.Sort(BinLogMaxSize, writerSchema, []RecordReader{rr}, srw, predicate, t.sortByFieldIDs)` 返回 `numValidRows`、`sortTimings`、`err`。内部顺序：读循环把所有帧 `Retain` 下来，对每行跑 predicate 收集索引；按键类型预抽扁平键；单 int64 键走 `radixSortByInt64`，其余走 `slices.SortFunc`；`RecordBuilder.prepareAppendDefaults` 准备默认值，再按索引顺序逐列 `appendValueAt` 写进输出 Record，攒到 batchSize 字节就 Flush 一批。整个过程对单段与多段是同一条代码路径，区别只在 `rr` 的长度。

### 第六步：收尾校验与耗时拆解

`sortSegment` 在写完后做一次硬校验：`numValidRows != numRows - deleted - expired` 时记 Warn 并返回 `WrapErrServiceInternal("unexpected row count")`——这是"重排只动顺序不动数据"的可观测保证。收尾日志把 `initWriterCost`、`loadDeltaCost`、`initReaderCost`、`sortTimings` 各阶段、`flushCost`、`compressCost` 与总耗时逐项打出，并上报 metrics。`debug.FreeOSMemory()` 在压缩大段后主动归还内存，因为整段记录都被 Retain 在内存里，GC 不一定及时归还。

### 第七步：结果描述与排序标记

结果段里 `SegmentID` 是预分配的目标 ID，`NumOfRows` 是 `numValidRows`，`IsSorted` / `IsSortedByNamespace` 由 `common.UsesNamespacePartitionKey(schema)` 决定：namespace 模式打 `IsSortedByNamespace=true`、`IsSorted=false`，否则相反。`Stats` 用 `buildCompactionOutputStats(insertLogs, nil, srw, numValidRows)` 生成——注释强调 V3 manifest 内嵌统计的路径下，若用 FieldBinlog 数组会静默报零，所以必须传 writer。`inheritSingleSourceText` 把源段的 TEXT 血缘继承到输出段，用 `readRows = numValidRows + deleted + expired` 作为实际读取行数。

### 第八步：时间戳覆盖的所有权细节

`timestampOverwriteReader` 的注释特意强调：下游 `storage.Sort` / `MergeSort` 把 `Next()` 返回的记录当 reader 所有，不会调 `Release`。因此包装器必须自己释放上一帧——`Next()` 里先 `Release` `r.last` 再读下一帧，`Close()` 里再释放一次。若忘记释放，每帧泄漏一个 int64 数组并把内层记录的 Arrow 缓冲钉住。`overwriteRecordTimestamps` 对内层 `Retain` 正是为了让调用方能独立管理输入记录；`Release` 平衡这一次 Retain。commitTs 为 0 时返回值与输入是同一对象，`r.last` 不记录它，避免双重释放。

### 第九步：并行读为什么可能被忽略

`SortReadConcurrency` 默认按 CPU 核数推导，多核机器上至少为 2。`logIfParallelReadIgnored` 在 manifest 非空（V3 段）或 `segmentStorageVersion == StorageV1` 时说明并发读无效：manifest 路径与 V1 reader 都是串行读输入。日志级别取决于并发是否由用户显式配置——用户配了却被忽略打 Warn，默认值被忽略只打 Info，避免每个段都报一条假告警。这段逻辑放在 sort 路径而不是通用 reader 里，是因为只有 sort 会主动请求并发读。

### 第十步：与 mix 归并路径的分工

`internal/compaction/merge_sort.go` 的 `CanMergeSort(plan, params)` 决定 mix 压缩走哪条路：符合归并条件时走 `storage.MergeSort`，否则退回逐行合并。`sortCompactionTask` 不经过这个判断——它天然是单段，永远走 `storage.Sort`。两条路径共享 sort.go 里的键抽取、比较器与写出逻辑，因此"排序结果的样子"是一致的；差异只在输入段数与是否需要根据删除位点做跨段对齐。

<figure class="wiki-viz" data-viz="milvus-sort-compaction-row-order" data-kind="state-diff" data-title="重排前后同段行序的差异"></figure>

## 一次操作里数据怎么变

看一个最小实例：单段 5 行，主键列取值 `[30, 10, 50, 20, 40]`，时间戳都是 commit_ts=900，其中主键 20 的行已被删除。Schema 没有 namespace 分区键，`SortFieldIDs` 返回 `[pkFieldID]`。

| 步 | 动作 | 数据形态 | 说明 |
|---|---|---|---|
| 0 | `preCompact` | 1 段、5 行、deltalog 1 个 | 段 ID 与日志 ID 来自预分配 |
| 1 | 解压 binlog | insert 与 delete 列就绪 | 删除主键集合含 20 |
| 2 | 构造 reader | 物化 + 时间戳覆盖包装 | 每行时间戳变为 900 |
| 3 | `Sort` 读循环 | 5 个 rowIndex，predicate 保留 4 个 | 主键 20 被过滤 |
| 4 | 抽键 | `int64Keys[0]` 扁平切片 | 单 int64 键走基数排序 |
| 5 | 排序 | `[10, 30, 40, 50]` | 稳定，主键唯一 |
| 6 | 写出 | 新段 4 行，按主键升序 | 行数校验 `4 == 5-1-0` |
| 7 | 结果 | `IsSorted=true` | 解锁 mix 压缩与建索引 |

第 2 步的时间戳覆盖值得单独看：原段每行的时间戳可能是导入时的各种值，包装后全部变成 900。predicate 里 `ts := r.Column(TimeStampField).Value(i)` 拿到的是 900，`EntityFilter.Filtered(pk, 900, expireTs)` 据此判断删除是否可见。若没有这层覆盖，导入段的删除位点可能与行时间戳不在同一时间轴上，过滤结果就会错。commit_ts 为 0 的普通 flush 段不包这一层，直接用原时间戳。

第 4、5 步是性能关键。若按朴素做法逐行比较，每个比较都要 `Column(pkFieldID)` 查 map 再做类型断言；`Sort` 先把整列抽成 `[]int64`，比较只是一次数组下标。单 int64 键又走 O(N) 的 LSD 基数排序，5 行看不出差距，百万行时差距很明显。varchar 主键或 namespace 双键走 `slices.SortFunc`，比较器按 `sortByFieldIDs` 顺序逐列比，全等返回 0；稳定排序保证相等键的行保持读入顺序。

第 6 步的校验是"重排只动顺序不动数据"的防线。若 `numValidRows` 与 `numRows - deleted - expired` 对不上，说明过滤或写入过程中丢了行——可能原因包括 predicate 误判、reader 提前 EOF、写入批次边界错误。任务直接返回内部错误，不会把一个行数不对的段交出去，因为 `datacoord` 会把这个段当作完整段登记，后续查询就会漏行。最后 `IsSorted=true` 是新段与旧段唯一的结构性差别：行内容没变，只是物理顺序变了。

再看写出阶段的批次边界。`RecordBuilder` 按 schema 为每一列建一个 builder，逐行 `appendValueAt` 追加；`rb.size` 累加每列的字节贡献，一旦 `rb.GetSize() >= batchSize` 就 `Build()` 出一个 Record 并 `rw.Write`，然后继续攒下一批。最后的不足一批的记录在循环结束后单独写出。批次边界只影响"一次写多少行"，不影响最终行序——排序已在写入前完成，写循环只是按 `indices` 的顺序把值依次搬进 builder。这里也解释了为什么 writer 参数用 `binLogMaxSize` 而不是行数：一批按字节计，窄行批大、宽行批小，但排序键与行内容在两种情况下完全相同。

`SortTimings` 在这五步里逐段计时：`ReadCost` 覆盖第 2、3 步（读帧 + Retain + predicate），其中 `FetchCost` 单列 `Next()` 里等待下载解码的部分；`SortCost` 覆盖第 4、5 步；`WriteCost` 覆盖第 6 步。收尾日志把 `sortReadCost`、`sortFetchCost`、`sortFilterCost = ReadCost - FetchCost`、`sortSortCost`、`sortWriteCost` 分别打出，并上报 `DataNodeCompactionStageLatency`。若一次排序很慢，这些字段能直接指出瓶颈在对象存储下载（FetchCost 高）、逐行过滤（FilterCost 高）还是排序本身（SortCost 高）——三者的优化手段完全不同。

## 关键取舍

**源码事实：** 排序键是 `[pk]` 或 `[namespace partition key, pk]`，由 `SortFieldIDs` 从 Schema 推导，时间列不参与；单 int64 键走 O(N) 稳定基数排序，其余走 `slices.SortFunc`；`sortCompactionTask` 强制单段输入；`timestampOverwriteReader` 必须自己释放上一帧包装；`preCompact` 失败时返回 `State: failed` 的 planResult 而非 error。

**架构推论：**

- 单段重排复用 `storage.Sort` 而非另写实现，代价是整段记录都要 Retain 在内存里，需要 `debug.FreeOSMemory()` 兜底。
- 排序键从 Schema 集中推导，保证压缩与 Import V3 的物理顺序一致；代价是调用方必须传对 Schema，任务自己不复核。
- 时间戳覆盖用 reader 包装实现，对下层完全透明；代价是包装器要精确管理 Retain/Release，注释专门警告了泄漏风险。
- 失败以结果状态汇报，执行器统一记账；代价是调用方必须检查 `State` 而不能只看 error。

## 边界与常见误解

- **误解一：按主键或时间排序。** 不是。排序键只有 `SortFieldIDs` 给出的主键或 `[分区键, 主键]`；时间列只用于删除过滤与时间戳覆盖。
- **误解二：主键相等时比较时间戳。** 不是。比较器只按排序键列逐一比，全等返回 0；稳定性来自基数排序或 `slices.SortFunc`，不是时间戳 tie-break。
- **误解三：单段重排会跨段归并。** 不会。`preCompact` 要求恰好一个段，多段归并走 mix 压缩的 merge-sort 路径。
- **误解四：`IsSorted` 与 `IsSortedByNamespace` 同时为真。** 不会。两者互斥，由 `UsesNamespacePartitionKey(schema)` 二选一。
- **误解五：时间戳覆盖参与排序。** 不。它把每行时间戳统一成 commit_ts，目的是让导入/CDC 段的删除判定在同一时间轴上；commitTs 为 0 时整层包装都被跳过。
- **误解六：`timestampOverwriteReader` 可以把记录交给下游释放。** 不行。下游把 `Next()` 结果当 reader 所有，包装器必须在推进与 Close 时自己释放上一帧。
- **误解七：并发读配置在任何输入上都生效。** 不。manifest 段与 StorageV1 段串行读，`logIfParallelReadIgnored` 会按配置来源打 Warn 或 Info。
- **误解八：任务失败会返回 error。** 不。`Compact` 返回 `State: failed` 的 `CompactionPlanResult`，errors 只在内部阶段传递。
- **误解九：输入与输出必须同存储版本。** 不。`segmentStorageVersion` 描述输入、`storageVersion` 描述输出，排序常常顺带把旧版本段写成当前版本；两者搞反会导致 reader 按错误布局解输入。
- **误解十：批次大小影响排序结果。** 不。`batchSize` 只决定写出时多少行凑一个 Record，排序在读循环之后、写之前已经完成，批次边界不改变行序。
- **误解十一：`SortCost` 高一定是对象存储慢。** 不。等待下载解码记在 `FetchCost`，逐行过滤记在 `ReadCost - FetchCost`，只有真正的键排序才记在 `SortCost`；三项的优化手段不同。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/datanode/compactor/sort_compaction.go` | `sortCompactionTask` / `preCompact` | 单段任务的状态与输入校验 |
| `internal/datanode/compactor/sort_compaction.go` | `sortSegment` / `Compact` | 读-过滤-排序-写出的主链 |
| `internal/storage/sort.go` | `Sort` / `rowIndex` / `radixSortByInt64` | 扁平键抽取与稳定排序 |
| `internal/util/importutilv2/reshard_schema.go` | `SortFieldIDs` | 从 Schema 推导存储顺序键 |
| `internal/datanode/compactor/timestamp_overwrite.go` | `timestampOverwriteReader` | 时间戳列覆盖与生命周期 |
| `internal/datanode/services.go` | `SortFieldIDs` | 分派时计算排序键并建任务 |

## 参考

- [Milvus SortCompaction 源码](https://github.com/milvus-io/milvus/blob/master/internal/datanode/compactor/sort_compaction.go)
- [Milvus storage.Sort 源码](https://github.com/milvus-io/milvus/blob/master/internal/storage/sort.go)
- [Milvus compaction 文档](https://milvus.io/docs/compaction.md)

## 与主核 / AI 的关系

单段重排对应主核 `engine/db/` 里的 CLUSTER / VACUUM FULL：都是把表或段按某个顺序重写一遍，让物理顺序贴合常见访问模式。主核用 SQL 声明聚类键并把重写纳入事务与 catalog；Milvus 把排序键推导成 Schema 派生的字段列表，把整条链做成可被压缩与导入共用的 `storage.Sort`。

对 agent 工程有三条可搬用的经验：其一，把"顺序"建模成从 Schema 推导的字段列表，而不是散落在各任务里的硬编码列；其二，排序这类通用操作做成可复用原语，让单段与多路场景共享同一套实现与校验；其三，reader 包装层的所有权必须在注释里写清"谁 Retain、谁 Release"，否则看似透明的包装会变成最难查的内存泄漏。
