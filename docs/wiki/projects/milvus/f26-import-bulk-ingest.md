---
project: milvus
feature: import-bulk-ingest
title: 导入数据：外部文件批量入集
page_type: feature
schema_version: 2
refs:
  - path: internal/datanode/importv2/task_import.go
    symbols: [ImportTask, NewImportTask, Execute, importFile, sync, GetBufferSize]
  - path: internal/datanode/importv2/task_preimport.go
    symbols: [PreImportTask, NewPreImportTask, readFileStat]
  - path: internal/datanode/importv2/util.go
    symbols: [CheckRowsEqual, NormalizeStructArrayFields, CheckStructArrayConsistency, appendSystemFieldsDataWithCursor, AppendNullableDefaultFieldsData, FillDynamicData, RunEmbeddingFunction, GetInsertDataRowCount, NewImportSegmentInfo, SegmentPicker]
  - path: internal/datanode/importv2/hash.go
    symbols: [HashData, HashDataBySchema, buildRowSelections, gatherHashRows, HashedData]
  - path: internal/datanode/importv2/memory_allocator.go
    symbols: [MemoryAllocator, BlockingAllocate, AllocateSnapshotTask, GetMemoryAllocator, Release]
  - path: internal/datanode/importv2/task_manager.go
    symbols: [TaskManager, NewTaskManager, Update]
  - path: internal/datanode/importv2/task.go
    symbols: [UpdateAction, UpdateState, UpdateReason, UpdateFileStat, UpdateSegmentInfo]
---

# 导入数据：外部文件批量入集

## 先讲个场景

用户手上有一批 Parquet、JSON 或 CSV 文件，想一次性灌进一个已经建好 Schema 的集合。最朴素的做法是写个脚本逐行调 insert——但那会把几十万行拆成几十万次 RPC，还要自己处理主键分配、分区键路由、向量字段编码。Milvus 提供的导入（Import）走的是完全不同的路径：把外部文件当作输入源，先扫一遍弄明白每个文件的行数、大小和哈希分布，再按目标 Schema 校验并转成内部列式数据，最后分片写进预分配的段。整条链路跑在 DataNode 的 importv2 子系统里，由一组任务状态机驱动。

这条路径有四个和逐条插入完全不同的特点。第一，它是**两阶段**的：先 PreImport 扫文件统计，再 Import 真正转换落段。第二，它按文件并发、按目标 vchannel 与分区哈希分片，而不是逐行提交。第三，它把内存当稀缺资源——全局 `MemoryAllocator` 用条件变量限制并发导入占用，超预算的读要阻塞等待。第四，它的容错粒度是"分片"：失败的分片单独标记，续跑只需重试失败部分，而不是整批重来。这一页按源码真实路径讲清楚这四件事，以及一个容易被误解的事实——用户说的"导入任务失败可跳过坏行"在源码里其实不存在，`CheckRowsEqual` 遇到列不齐是整批拒绝。

## 一句话职责

把外部文件经 Reader 读成列式批次，按目标 Schema 校验补全，用主键/分区键哈希分到各 vchannel 与分区，再经 SyncManager 写成内部段并把段信息登记回任务。

## 机制是什么

### 两阶段任务：PreImport 与 Import

importv2 把一次导入拆成两类任务。`PreImportTask` 负责"侦察"：对每个文件建 Reader，逐批读出数据，统计行数、内存大小、按分区与 vchannel 的哈希分布，写成 `datapb.ImportFileStats`，交给任务管理器。`ImportTask` 负责"执行"：重新读一遍文件，每批做校验、补全、哈希分片，再写段。为什么要读两遍？因为第一阶段只产出统计，DataCoord 据此规划段与资源，第二阶段才真正落数据——把"规划"和"执行"分开，才能在导入开始前就知道每个段要装多少、需要多少槽位。

### 任务状态机

两类任务共享一套状态：`Pending → InProgress → Failed` 或完成。`NewImportTask` 把初始状态设为 `Pending`，`Execute` 一开场就把状态推进到 `InProgress`；任何一步校验失败都会 `UpdateState(Failed)` 加 `UpdateReason(err.Error())`，并把错误包成 future 返回。任务管理器 `TaskManager` 提供 `Update`、`GetTask` 等接口，用一个 `UpdateOperator` 函数式地修改任务状态。这种"状态 + 原因"的记账，让 DataCoord 能在任务卡住时给出具体原因，而不是一个笼统的 Failed。

### Reader 工厂与源存储

导入的文件不一定在 Milvus 自己的存储里。`NewSourceChunkManager` 按 options 构造源侧 ChunkManager——可能与目标存储不同。`NewReaderFactory` 按文件后缀或格式产出 Reader，Parquet、JSON、CSV、binlog 各有实现。Reader 接口统一提供 `Read()` 返回一个 `InsertData`、`Size()` 返回文件字节数、`Close()` 释放资源。上层的 `importFile` 与 `readFileStat` 只面对这个接口，不关心底层是什么格式——这就是"按目标 Schema 校验并转成内部段"的第一步：先把各种格式归一成 `InsertData`。

### 校验与补全的四道关

每批数据读出后要过一组变换，顺序在 `importFile` 里写得很清楚：`GetInsertDataRowCount` 取行数、`NormalizeStructArrayFields` 补齐并校验结构数组子字段、`appendSystemFieldsDataWithCursor` 追加系统字段、`AppendNullableDefaultFieldsData` 补可空字段默认值、`FillDynamicData` 填动态字段，非备份场景还要 `RunEmbeddingFunction` 跑 embedding 函数。最后 `HashData` 按主键与分区键分片。这些变换把"外部文件的一批裸数据"逐步变成"符合目标 Schema、带系统字段、能直接写段的列式批次"。

<figure class="wiki-viz" data-viz="milvus-import-steps" data-kind="step-machine" data-title="导入任务从校验到落段的推进步骤"></figure>

## 数据结构长什么样

### ImportTask：一个任务持有的全部上下文

`ImportTask` 嵌了 `datapb.ImportTaskV2`（JobID、TaskID、CollectionID、State），另持有 `segmentsInfo map[int64]*datapb.ImportSegmentInfo`、`req *datapb.ImportRequest`、`resource taskcommon.Resource`、`allocator allocator.Interface`、`manager TaskManager`、`syncMgr syncmgr.SyncManager`、`cm storage.ChunkManager`、`metaCaches map[string]metacache.MetaCache` 与 `picker *SegmentPicker`。这几个字段各管一段职责：allocator 分配 logID，syncMgr 把数据写成段，cm 读源文件，picker 选目标段，metaCaches 维护各通道的段元数据。构造时若发现是备份导入（`importutilv2.IsBackup`），还会 `UnsetAutoID`，保证 binlog 里的主键不被重新分配。

### PreImportTask：统计产物的容器

`PreImportTask` 嵌 `datapb.PreImportTask`，核心字段是 `FileStats []*datapb.ImportFileStats`。每个 `ImportFileStats` 携带 `ImportFile`、文件大小、总行数、总内存大小与 `HashedStats`（按分区与 vchannel 的哈希统计）。这份统计就是 DataCoord 规划段的依据。`readFileStat` 会先检查文件大小是否超过 `MaxImportFileSizeInGB`，超限直接报参数错误。

### ImportSegmentInfo：落地后的段登记

导入完成后，`NewImportSegmentInfo` 从 syncTask 取出 insert/stats/delta/bm25 四类 binlog，从 metaCache 找到段，组装成 `datapb.ImportSegmentInfo`：`SegmentID`、`ImportedRows`（段已刷行数）、`Binlogs`、`Statslogs`、`Bm25Logs`、`Deltalogs`、`ManifestPath` 与 `Stats`（写入器累计统计的 Publish）。这个结构把"这批导入产生了哪些文件、落在哪个段、多少行"一次性报给 DataCoord。它也是"导入段与在线段同构"的证据：字段清单里同时有 binlog、statslog、deltalog、manifest 与 statistics，和普通段加载所需的元数据完全一致。

### UpdateAction：状态变更的函数式封装

`TaskManager` 不直接改任务字段，而是接受一组 `UpdateAction`：`UpdateState`、`UpdateReason`、`UpdateFileStat`、`UpdateSegmentInfo` 等，每个都是 `func(Task)` 形态的闭包，定义在 `task.go`。`Update` 先把任务 `Clone()`，再逐个应用 action，最后写回 map。这种设计让"状态变更"变成可组合、可复现的操作序列——一次失败可以同时更新状态和原因，一次成功可以同时登记段信息和统计，而不需要在 TaskManager 里堆一堆专用方法。

### SegmentPicker：并发安全的 least-loaded 选择器

`SegmentPicker` 只有一个 `mu sync.Mutex` 与 `assigned map[int64]int64`（段ID → 已分配字节数）。`PickSegment` 在给定 vchannel 与分区下挑已分配最少的段，平局取 ID 最小者，然后把本次 size 记账——而且在选的时候就记账（`max(size, 1)`），不是等写完再记，否则并发调用会同时看到同一个"最空"的段。注释特别说明：`assigned` 只用于段间比较，不是 DataCoord 的段大小指标，不能拿去和段上限比。

### HashedData：二维分片视图

`HashedData` 定义为 `[][]*storage.InsertData`，两个维度分别是 vchannel 索引与分区索引。`HashData` 按目标 Schema 追加系统字段后调 `HashDataBySchema`：取主键列与分区键列，构造 `hashPK` 与 `hashPartition` 两个哈希函数，`buildRowSelections` 逐行算出 (channel, partition) 并记录源行下标，`gatherHashRows` 按分组容量分配新 `InsertData` 并用 `CopyFrom` 拷入选中行。同组内保留源文件顺序，缺列传 nil 给哈希函数。

### MemoryAllocator：带条件变量的预算闸门

`MemoryAllocator` 接口有 `BlockingAllocate`、`Allocate`、`AllocateSnapshotTask`、`Release`、`Used` 五个方法。实现 `memoryAllocator` 持有 `systemTotalMemory`、`usedMemory`、`mutex` 与 `cond *sync.Cond`。`BlockingAllocate` 按 `ImportMemoryLimitPercentage` 算出上限，`waitForMemory` 在超预算时阻塞在条件变量上，直到有任务 `Release` 唤醒。cancel 时返回 ctx.Err 且不扣内存。快照导入还有 `AllocateSnapshotTask`，原子地预留删除批次、有界的行缓冲与位图池，保证没有任务持有部分租约。

<figure class="wiki-viz" data-viz="milvus-import-shard-state" data-kind="collection-state" data-title="导入中各分片的写入与待处理状态"></figure>

## 怎么实现的

### 零号步骤：任务进入状态机

在碰文件之前，任务先经历状态机的初始化。`NewImportTask` / `NewPreImportTask` 把 `State` 设为 `datapb.ImportTaskStateV2_Pending`，`TaskManager.Add` 把它登记进 `tasks map[int64]Task`。`Execute` 一开场就把状态推到 `InProgress`；任何失败走 `Update(taskID, UpdateState(Failed), UpdateReason(err.Error()))`。`TaskManager.Update` 有个重要细节：若任务已是 Failed，直接返回——被取消的兄弟 reader 不能覆盖第一个失败原因，也不能把任务复活。它先 `task.Clone()` 再逐个应用 `UpdateAction`，把变更写回 map，这是"复制后改写"的元数据惯例。

### 第一步：校验任务合法性

`ImportTask.Execute` 一开场就做两道校验：`importutilv2.ValidateSnapshotTaskPartitions` 检查分区列表，`ValidateSnapshotImportTask` 检查文件、options 与快照 L0 源的一致性。任何一道失败就更新任务为 Failed 并返回一个包含错误的 future，后续步骤完全不执行。这是"失败不留半成品"的第一层——在碰任何文件之前先确认任务描述自洽。PreImport 的 Execute 也有完全相同的两道校验，两个任务共用同一套前置门禁。

### 第二步：构造源存储与 Reader

校验通过后，`NewSourceChunkManager` 按 options 建源侧 ChunkManager。这里有个关键设计：源存储与目标存储可以不是同一个——文件可能在外部 S3，而数据要写进 Milvus 自己的对象存储。`NewReaderFactory` 被构造出来，它对每个文件调 `NewReader(ctx, schema, file, rowBuffer, deleteBudget, shared)` 产出具体格式的 Reader。`rowBuffer` 与 `deleteBudget` 控制单文件读的内存上限，`shared *binlog.SnapshotL0Deletes` 在快照导入时让多个 reader 共享删除数据。

### 第三步：内存准入

每个文件的读取被提交到 `GetExecPool()` 的池里。普通导入先 `GetMemoryAllocator().BlockingAllocate(ctx, taskID, bufferSize)`——阻塞直到有足够内存，超时的任务被取消则不扣内存；读完 defer `Release` 并 `debug.FreeOSMemory()` 把页归还系统。快照场景走 `reserveSnapshotRead`，它内部调 `AllocateSnapshotTask` 原子预留行缓冲与删除预算。这个闸门是导入与在线写入的关键区别：逐条 insert 受流控限流，批量导入受全局内存预算约束，两者用不同机制保护同一份内存。

### 第四步：PreImport 的逐文件统计

`PreImportTask.readFileStat` 先 `reader.Size()` 取文件字节数，与 `MaxImportFileSizeInGB` 比较，超限报 `WrapErrParameterInvalidMsg`。然后进入读取循环：`reader.Read()` 拿到一批 `InsertData`；`CheckRowsEqual` 校验所有列行数一致（可为零行的字段除外）；`NormalizeStructArrayFields` 补齐结构子字段并校验逐行一致性；`GetRowsStats` 算按分区与 vchannel 的计数，`MergeHashedStats` 把它们并进 `hashedStats`。循环里累计 `totalRows` 与 `totalSize`。读完后组装 `ImportFileStats` 并通过 `UpdateFileStat(fileIdx, stat)` 写回任务管理器。注意这里有个细节：预导入只统计不落盘，它把统计结果交给 DataCoord 用于规划，真正的数据在第二阶段重读。

### 第五步：Import 的逐文件转换

`ImportTask.importFile` 是真正的数据路径。它同样循环 `reader.Read()` 直到 `io.EOF`，每批依次做：`GetInsertDataRowCount` 取行数（为 0 的批打日志跳过）、`NormalizeStructArrayFields`、`appendSystemFieldsDataWithCursor`（用 per-file 的 `FileIDRange` 写确定性的主键与 RowID）、`AppendNullableDefaultFieldsData`、`FillDynamicData`、非备份时 `RunEmbeddingFunction`。然后 `HashData` 分片，`t.sync(hashedData)` 写段。所有批次的 sync future 被收集起来，`conc.AwaitAll` 等全部完成——这里有个重要语义：一个文件的所有分片写完后才处理段登记，任何一个分片失败，`AwaitAll` 返回错误，整个文件失败。

### 第六步：确定性主键与备份语义

`NewImportTask` 里有一段容易被忽略的逻辑：备份导入时 `UnsetAutoID(req.GetSchema())`，因为 binlog 自带主键，不能被重新分配。`appendSystemFieldsDataWithCursor` 用 `importid.NewFileIDRange(file)` 得到的 per-file range 写入主键（autoID 集合）或 RowID（显式主键集合）。注释说明这个 range 是从主集群复制来的，保证跨集群导入时主键与 RowID 一致；若文件没有 range（`nil`），就退回本地 allocator 打 warning，让滚动升级窗口里的分歧可被 grep 到，而不是静默产生不同主键。这是"导入可跨集群复制数据"的关键保证。

### 第七步：哈希分片

`HashData` 用 `typeutil.AppendSystemFields` 补系统字段后调 `HashDataBySchema`。它先取主键字段与分区键字段的列，构造两个哈希函数：`hashByVChannel` 与 `hashByPartition`。`buildRowSelections` 逐行取 `pkColumn.GetRow(i)` 与 `partColumn.GetRow(i)`，算出目标 (channel, partition)，把源行下标追加到对应桶，桶内保留源顺序。`gatherHashRows` 为每个非空桶建一个带容量的 `InsertData`（`NewInsertDataBuilder(...).WithCapacity(len(indices)).WithFunctionOutputFields().Build()`），再用 `CopyFrom` 把选中行拷进去。结果 `HashedData[c][p]` 就是"第 c 个通道第 p 个分区"的那批数据。

### 第八步：选段与 Sync

`ImportTask.sync` 遍历 `HashedData` 的每个 (channel, partition) 桶：跳过零行桶，用 `picker.PickSegment` 在预分配的段里挑 least-loaded 段，按该桶数据的 `GetMemorySize()` 记账。如果 Schema 有 BM25 函数，就为每个输出稀疏字段建 `storage.NewBM25Stats()` 并 `AppendFieldData`。然后 `NewSyncTask` 用 allocator、metaCaches、请求时间戳、段ID、分区ID、集合ID、通道、数据与存储配置建一个同步任务，最后 `t.syncMgr.SyncDataWithChunkManager(ctx, syncTask, t.cm)` 把数据写出去，收集 future 与 syncTask。这一步把"导入"和"正常写入"收敛到同一个 SyncManager——导入产出的 binlog 格式与在线写入完全一致。

### 第九步：段登记与统计上报

所有 sync future 完成后，`importFile` 遍历 syncTasks，对每个调 `NewImportSegmentInfo(syncTask, t.metaCaches)`：从 syncTask 拿四类 binlog，从 metaCache 找段，`ImportedRows` 取 `segment.FlushedRows()`，`Stats` 取 `segment.Statistics().Publish()`——把写入器累计的统计直接上报，DataCoord 据此持久化。然后 `t.manager.Update(taskID, UpdateSegmentInfo(segmentInfo))` 把段信息写回任务。至此一个文件的导入闭环：读 → 校验 → 补全 → 分片 → 写段 → 登记。

### 第十步：失败路径与状态收敛

导入的失败分两类。校验类失败（`ValidateSnapshotTaskPartitions`、`CheckRowsEqual`、`NormalizeStructArrayFields` 等）发生在写段之前，直接返回错误并更新 Failed，不留半成品。写段类失败（`syncMgr.SyncDataWithChunkManager` 或 `conc.AwaitAll` 返回错误）发生在部分分片可能已写后，同样更新 Failed，但已写的分片留在段里由后续清理处理。任务状态的脑子在 TaskManager：`UpdateState`、`UpdateReason`、`UpdateFileStat`、`UpdateSegmentInfo` 这些 operator 把状态变更收敛到一处。清单里"结构错误整批拒"对应第一类；"单行错误可跳过计数"在源码里**没有对应实现**——`CheckRowsEqual` 一旦发现列行数不齐就整批返回错误，不存在逐行跳过计数的分支。

### 第十一步：PreImport 与 Import 的分工边界

两个任务都读文件、都 `CheckRowsEqual`、都 `NormalizeStructArrayFields`，但目的不同：PreImport 读是**为了统计**（行数、大小、哈希分布），读完只产出 `ImportFileStats`；Import 读是**为了落数据**，读完产出段。它们还共享同一个 `ReaderFactory`，所以格式解析只实现一次。理解这个分工，才能明白为什么导入要先做一遍预导入——DataCoord 需要统计来规划段与槽位，而规划必须在写之前完成。

<figure class="wiki-viz" data-viz="milvus-import-reject-fork" data-kind="flow-chart" data-title="导入校验的拒绝分支：整批拒绝与失败路径"></figure>

## 一次操作里数据怎么变

看一个最小实例：一个集合有两个 vchannel（c0、c1）、两个分区（p0、p1），用户导入一个 Parquet 文件，1000 行，其中主键是 int64。

| 步 | 动作 | 数据形态 | 说明 |
|---|---|---|---|
| 0 | PreImport 建 Reader | 源 S3 上的 parquet | `NewSourceChunkManager` 按 options 建源存储 |
| 1 | 文件尺寸检查 | `reader.Size()` = 2 MB | 与 `MaxImportFileSizeInGB` 比，未超限 |
| 2 | 逐批统计 | `hashedStats` 四格累加 | `GetRowsStats` + `MergeHashedStats` |
| 3 | 产出统计 | `ImportFileStats{TotalRows:1000}` | `UpdateFileStat` 写回任务管理器 |
| 4 | DataCoord 规划 | 预分配若干 ImportRequestSegment | 供 Import 阶段选段 |
| 5 | Import 重读文件 | 每批一个 `InsertData` | `BlockingAllocate` 先过内存闸门 |
| 6 | 校验与补全 | 系统字段、默认值、动态字段齐备 | `CheckRowsEqual` 保证列对齐 |
| 7 | 哈希分片 | `HashedData[2][2]` 四桶 | 按主键哈希到通道，分区键到分区 |
| 8 | 选段与 Sync | 每桶一个 syncTask | `picker.PickSegment` least-loaded |
| 9 | 写段 | binlog + stats + manifest | `SyncDataWithChunkManager` |
| 10 | 段登记 | `ImportSegmentInfo{ImportedRows:1000}` | `UpdateSegmentInfo` 回报 DataCoord |

两个观察点。第一，第 3 步的统计与第 6 步的重读是两条独立路径，SDK 读入的数据在两阶段各走一遍——这是两阶段设计的成本，换来的是写之前的全局规划能力。第二，第 7 步的 `HashedData` 是二维的：先按 vchannel 分，再按分区分，每个桶独立选段独立 Sync，所以同一文件的行可能落进多个段，段登记也会有多条。

把这个实例推进一步，看内存闸门怎么起作用。假设导入并发度是 4，4 个文件各要 256 MB，`ImportMemoryLimitPercentage` 算出上限 1 GB。前 3 个文件拿到内存开始读，第 4 个调 `BlockingAllocate` 时 `usedMemory = 768 MB`，加上 256 MB 正好到上限——还能进。若并发度升到 5，第 5 个文件就会阻塞在 `cond.Wait()` 上，直到前 4 个中某个 `Release` 并 `Signal`。若此时任务被 cancel，`waitForMemory` 返回 ctx.Err，内存一分不扣。这就是"导入受全局内存预算约束"的具体表现：不是无限并发，而是按预算排队。

再看失败分支。若第 6 步 `CheckRowsEqual` 发现向量列有 1000 行、标题列只有 999 行，它立刻返回 `WrapErrImportFailed`，`importFile` 把这个错误上抛，`Execute` 更新任务为 Failed——整批 1000 行一行都不写。若错误发生在第 9 步某个分片 Sync 失败，`conc.AwaitAll` 返回错误，同样 Failed，但其他分片可能已经写出 binlog——这些残留由 DataCoord 后续的段清理处理，不在导入任务里回滚。理解这个边界，才能正确描述"导入失败"的后果：校验失败干净利落，写段失败则可能留下需要清理的段。

## 关键取舍

### 两阶段读两遍 vs 单遍写

PreImport 扫一遍统计、Import 再读一遍落数据，代价是读入成本翻倍。收益是 DataCoord 能在写之前拿到全局的行数、大小与哈希分布，据此规划段与槽位，避免边写边发现段不够。对大文件导入，规划的准确性比多读一遍更重要；对小文件，两遍的开销也可以接受。

### 全局内存闸门 vs 无限制并发

`BlockingAllocate` 用条件变量把并发导入的总内存钉在 `ImportMemoryLimitPercentage` 之下。收益是导入不会把 DataNode 的内存打爆、影响在线写入；代价是导入任务可能排队等待，吞吐受预算限制。快照导入用 `AllocateSnapshotTask` 原子预留删除预算与行缓冲，代价是更复杂的准入逻辑，收益是不会出现"部分租约"导致的内存泄漏。

### 按 least-loaded 选段 vs 顺序填充

`SegmentPicker` 选已分配最少的段，并在选时记账。收益是预分配的段被均匀填满，不会一个段撑爆其他段空着；代价是需要互斥锁保护 `assigned`，并且记账值只是相对比较、不能当段大小用。平局取最小 ID 保证确定性，便于复现与调试。

### 整批拒绝 vs 逐行跳过

`CheckRowsEqual` 发现列不齐整批拒绝，不做逐行容错。收益是实现简单、语义干净——导入的段要么完整要么不存在；代价是单个坏行会拖垮整批，用户得自己清洗数据。这与在线写入入口的校验策略一致：宁可拒绝，也不写进不可读的段。

### 复用 SyncManager vs 专用写入路径

导入产出的数据走和在线写入同一个 `SyncManager`。收益是 binlog 格式、压缩、manifest 提交全部复用，导入段与在线段完全同构；代价是导入必须适配 SyncManager 的接口约束（如 metaCache、allocator）。这个选择让导入段能被查询节点像普通段一样加载，不需要特殊路径。

## 边界与常见误解

**误解一：以为导入是逐条 insert 的批量版。** 它走独立的 importv2 任务链：两阶段、按文件并发、哈希分片、走 SyncManager，与逐条 insert 完全不同的路径。

**误解二：以为坏行会被跳过计数。** `CheckRowsEqual` 发现列行数不齐就整批返回错误，源码里没有逐行跳过的分支。清单里"单行错误可跳过计数"的说法在源码里无依据。

**误解三：以为只扫描一次文件。** PreImport 扫一遍出统计，Import 再读一遍落数据，读两遍是设计使然。

**误解四：以为源存储就是目标存储。** `NewSourceChunkManager` 按 options 建源侧 ChunkManager，可以与目标存储不同，文件可能在外部 S3。

**误解五：以为导入能无限并发。** 全局 `MemoryAllocator.BlockingAllocate` 把总内存钉在预算内，超预算的任务阻塞等待或取消。

**误解六：以为 `SegmentPicker` 的 assigned 是段大小。** 注释明确说它只用于段间相对比较，不是 DataCoord 的段大小指标，不能和段上限比。

**误解七：以为备份导入也会重新分配主键。** 备份导入走 `UnsetAutoID`，用 binlog 自带主键；`FileIDRange` 保证跨集群主键一致。

**误解八：以为缺 per-file range 就报错。** `importid.NewFileIDRange` 返回 nil 时退回本地 allocator 并打 warning，让升级窗口的分歧可 grep，不是硬失败。

**误解九：以为所有分片写完才登记段。** 每个文件的所有分片 `AwaitAll` 后逐个 `NewImportSegmentInfo` 登记，多分片会产生多条段信息。

**误解十：以为导入失败能回滚已写分片。** 校验失败不留数据，但写段阶段某分片失败时其他分片可能已写出 binlog，由 DataCoord 后续清理。

**误解十一：以为 PreImport 与 Import 用不同的格式解析。** 两者共享 `ReaderFactory`，格式解析只实现一次。

**误解十二：以为 BM25 是导入特有的。** 若 Schema 配了 BM25 函数，`sync` 为输出稀疏字段建 BM25Stats，这是从 Schema 函数派生的通用能力。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/datanode/importv2/task_preimport.go` | `PreImportTask` / `readFileStat` | 第一阶段：扫文件统计行数、大小与哈希分布 |
| `internal/datanode/importv2/task_import.go` | `ImportTask` / `Execute` / `importFile` / `sync` | 第二阶段：校验补全、分片、写段与登记 |
| `internal/datanode/importv2/util.go` | `CheckRowsEqual` / `NormalizeStructArrayFields` / `appendSystemFieldsDataWithCursor` | 列对齐校验、结构归一与系统字段追加 |
| `internal/datanode/importv2/util.go` | `NewImportSegmentInfo` / `SegmentPicker` | 段信息上报与 least-loaded 选段 |
| `internal/datanode/importv2/hash.go` | `HashData` / `buildRowSelections` / `gatherHashRows` | 按主键与分区键把行分到二维桶 |
| `internal/datanode/importv2/memory_allocator.go` | `BlockingAllocate` / `AllocateSnapshotTask` | 全局内存预算闸门与快照原子准入 |
| `internal/datanode/importv2/task_manager.go` | `TaskManager` | 任务状态与统计的收敛点 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：`importv2` 目录下任务、哈希、内存分配各文件的出处。
- [Milvus 导入数据文档](https://milvus.io/docs/import_data.md)：用户侧导入流程与支持的格式说明。
- [Apache Parquet 文档](https://parquet.apache.org/docs/)：列式文件格式，对应 Parquet Reader 的输入源。

## 与主核 / AI 的关系

主核 `engine/db/` 没有"外部文件批量导入"这条独立路径，批量装载更接近底层页写入。Milvus 把导入做成独立的任务子系统，与在线写入共用 SyncManager。对照这一页，六条工程启示：

1. **规划与执行分离要付出重读代价。** 两阶段各读一遍文件换来写前规划；让 agent 设计批处理时，先确认"规划需要哪些全局信息"，再决定值不值得多读一遍。

2. **校验失败与写入失败要分开描述。** 前者不留数据，后者可能留残留；让 agent 写错误处理文档时，明确每类失败的数据后果，别笼统说"失败回滚"。

3. **全局资源闸门要用条件变量。** `BlockingAllocate` 把并发导入内存钉在预算内；让 agent 设计并发批处理时，把总预算做成全局闸门，而不是每个任务各自限流。

4. **分片选择器要在选时记账。** `SegmentPicker` 在选段那一刻就 charge size，避免并发下都选同一个；让 agent 写负载均衡选择器时，把记账放在决策点而非完成后。

5. **确定性 ID 靠文件级 range 复制。** `FileIDRange` 保证跨集群导入主键一致；让 agent 设计跨环境数据复制时，把 ID 分配与本地 allocator 解耦。

6. **复用写入内核让产物同构。** 导入走同一个 SyncManager，产出与在线段完全同构；让 agent 加批量入口时，优先复用现有写入内核，而不是另起一套格式。
