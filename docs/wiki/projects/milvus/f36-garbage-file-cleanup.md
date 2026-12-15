---
project: milvus
feature: garbage-file-cleanup
title: 垃圾行回收与孤儿文件清理：按路径扫描与元数据登记的差集回收
page_type: feature
schema_version: 2
refs:
  - path: internal/datacoord/gc/garbage_collector.go
    symbols: [GarbageCollector, GcOption, RecycleUnusedBinlogFiles, recycleUnusedBinLogWithChecker, RecycleDroppedSegments, checkDroppedSegmentGC, RemoveObjectFiles, work]
  - path: internal/datacoord/gc/lob.go
    symbols: [recycleUnusedLOBFiles, collectUsedLOBFiles, scanOrphanLOBFiles, removeOrphanLOBFiles, isLOBFile]
  - path: internal/datacoord/snapshot/meta.go
    symbols: [SnapshotMeta, IsSegmentGCBlocked, segmentReferencedByGC]
  - path: internal/datacoord/manifest_supplier.go
    symbols: [GetPublishedManifestPaths]
  - path: internal/datacoord/server.go
    symbols: [initGarbageCollection, GCMissingTolerance, GCDropTolerance, GCScanIntervalInHour]
  - path: internal/storage/binlog_util.go
    symbols: [ParseSegmentIDByBinlog]
---

# 垃圾行回收与孤儿文件清理：按路径扫描与元数据登记的差集回收

## 先讲个场景

一次压缩把段 200 与 210 合并成段 300，调度侧把前两个段标记成 dropped，新段登记进元数据；一次失败的 sort 压缩把输出文件上传到对象存储，却在结果写回前崩了，于是多出一批没有任何段登记的文件；一次删除只改了段的 deltalog，旧的 binlog 还躺在桶里；TEXT 列把长文本外置成 LOB 文件，新版本的 manifest 不再引用其中一部分。这些文件共同的特征是：占着对象存储的容量，却不再被任何查询读取。如果不回收，磁盘用量只增不减。

Milvus 把这件事交给 DataCoord 的 `GarbageCollector`。它在 `work` 里同时起五条循环：一条按 `CheckInterval` 跑元数据侧回收（删 dropped 段行、回收索引与 DataView），一条按 `ScanInterval` 跑孤儿文件扫描，一条按独立的 LOB 周期回收外置大对象，一条清 dropped channel flag，一条处理暂停/恢复控制命令。两条核心路径分工明确：元数据路径从"段已被删除"这一事实出发，顺着段行把文件一起拿掉；孤儿扫描反过来从对象存储的实际文件列表出发，减去元数据仍登记的部分，剩下的就是遗留。两路都靠多重安全闸门挡住"误删在读文件"，而不是靠一个引用计数。

这一页要纠正清单里的一处措辞："引用计数未归零时跳过删除"在源码里并不存在。真正决定跳过的是四个互相独立的判定——文件的修改时间是否过了容忍窗口、段是否仍登记在元数据里、快照是否保护该段、以及 dropped 段是否过了 checkpoint 且目标段已建索引。图二按这四条真实分叉重画。

## 一句话职责

`GarbageCollector` 按巡检周期遍历对象存储路径与元数据登记，把不在活跃登记集合里、且已过安全窗口的文件从对象存储移除，并在删除前用时间容忍、快照保护、加载状态与 durable checkpoint 层层设闸，保证不会删到仍被查询引用的文件。

## 机制是什么

### 它解决什么

**第一，解决"有文件无登记"的孤儿。** `RecycleUnusedBinlogFiles` 为 insert_log、stats_log、bm25_log、delta_log、text_index、json_stats、json_index 七类前缀各建一个 `scanTask`，每项带一个 `checker` 闭包和一个从路径解析段 ID 的函数。`recycleUnusedBinLogWithChecker` 用 `WalkWithPrefix` 递归列出对象，对每个对象先查 `MissingTolerance`，再从路径解出 segmentID，调 `Meta.GetSegment` 拿登记信息，最后交给该前缀的 `checker` 判定"这个文件是否仍被登记需要"。checker 返回 true 就保留，返回 false 且没有快照保护，才提交删除。这就是集合差集：文件系统侧的集合减去元数据登记侧的集合。

**第二，解决"有登记无文件"的残留与段行清理。** `RecycleDroppedSegments` 在 `RangeReused` 里只收集 dropped 段与它们的压缩目标，不组装全量元数据。随后用 `ListLoadedSegments` 排除正在加载的段、用 `dataViewCompactionProtection` 保护仍被已发布 QueryView 引用的段与其祖先、用 `IsSegmentGCBlocked` 排除快照引用的段、再用 `checkDroppedSegmentGC` 过四道闸。全部通过才调 `RecycleDroppedSegment`，把段行与文件一起处理。这条路径保证压缩后的旧段不只是"文件没了"，元数据行也一起消失。

**第三，解决外置大对象的独立生命周期。** `recycleUnusedLOBFiles` 走的是另一套集合：从所有活跃段的 manifest 里读出 LOB 路径构成 `usedFiles`，再扫 `insert_log` 目录下的 `.vx` 文件，不在集合里且超过 `GCLOBSafetyWindow` 的才删。manifest 读取只要有一处失败就整体中止本轮，绝不带着不完整集合去做差集。

### 它不解决什么

- **不合并数据、不消除删除行。** 回收只删物理对象与元数据行；把删除标记真正应用到数据行是压缩任务的职责（见 f27–f31）。
- **不做 MVCC 可见性判断。** 判定"能不能删"看的是 droppedAt、durable checkpoint 与索引状态，不是行级时间戳。
- **不控制活跃的查询引用。** 查询侧是否拿到文件由 QueryView 与段加载状态决定，GC 只是读取 `ListLoadedSegments` 和快照保护集合作为保护信号。
- **不保证一次删净。** 删除失败只记 Warn 并增加失败计数，文件留到下一轮；`RemoveObjectFiles` 还把 KeyNotFound 当成功，容忍上一轮已删的情况。

### 上下游是谁

- **上游**：`initGarbageCollection` 把 `GCInterval`、`GCScanIntervalInHour`、`GCMissingTolerance`、`GCDropTolerance` 与 `SnapshotMeta`、`IndexMeta`、`ImportJobAlive` 一起装进 `GcOption`。
- **邻居**：`DataViewManager.ReferencedSegments` 提供已发布视图的段保护；`snapshot.SnapshotMeta` 维护 `segmentReferencedByGC` 集合；`importMeta` 通过 `ImportJobAlive` 告诉 GC 哪些 `import_v3` 前缀还活着。
- **下游**：`ChunkManager.Remove` / `RemoveWithPrefix` 真正发删除请求；`RemoveObjectPool` 限制并发删除数。

<figure class="wiki-viz" data-viz="milvus-gc-orphan-collection" data-kind="collection-state" data-title="磁盘文件集合与元数据登记集合的差集"></figure>

## 数据结构长什么样

### GcOption：把开关、周期与保护源集中注入

`GcOption` 持有 `Cli`（`storage.ChunkManager`）、`Enabled`、`CheckInterval`、`MissingTolerance`、`DropTolerance`、`ScanInterval`，以及 `RemoveObjectPool`、`DataViewGC`、`ImportJobAlive`、`IndexMeta`、`AnalyzeMeta`、`SnapshotMeta`。这里最值得注意的是三个时间量各管不同对象：`CheckInterval` 是元数据巡检周期，`ScanInterval` 是孤儿扫描周期（默认按小时配），`MissingTolerance` 是单个文件对象的修改时间容忍窗口；`DropTolerance` 则管段行 droppedAt 的过期判定。把它们混为一谈就会误判"为什么这个文件还没删"。

### GarbageCollector：五条循环共享的状态

`GarbageCollector` 持有 `ctx` / `cancel`、`Option`、`Meta`、`handler`、`startOnce` / `stopOnce`、`wg`、`cmdCh`、`pauseUntil`、`PausedCollection`、`controlChannels` 与 `systemMetricsListener`。`startOnce` 保证 `Start` 幂等，`PausedCollection` 是按集合 ID 索引的暂停记录映射，允许运维只暂停某个集合的元数据 GC。注意注释明确写着孤儿文件扫描不受集合级暂停控制——它按整个对象存储前缀走，无法干净地按集合切分。

### gcPauseRecords：按 ID 回滚的暂停堆

`gcCmd` 带 `cmdType`、`duration`、`collectionID`、`ticket`、`done`、`ctx` 与 `timeout`。`gcPauseRecord` 用 `id`、`ticket`、`pauseUntil` 三元组记录一条暂停；`gcPauseRecords` 用一个以 `pauseUntil` 为键的堆维护所有记录，并用 `maxLen` 限制条数。注释点破了一个易错点：ticket 并不唯一——REST 路由发出的每次暂停都用空 ticket——所以回滚必须按 `id` 调 `DeleteByID`，按 ticket 删会把别人的暂停一起抹掉。堆满时先弹出所有已过期记录再插入，仍满则返回 TooManyRequests。

### scanTask：七类前缀与各自的判定闭包

`RecycleUnusedBinlogFiles` 里的局部类型 `scanTask` 有四个字段：`prefix`、`checker`、`segmentIDFromPath`、`label`。七条任务分别对应 insert_log（checker 只要求 `segment != nil`）、stats_log（对 Importing 段一律保留，否则 `IsStatsLogExists(logID)`）、bm25_log（按 `GetBm25Statslogs` 的路径或重建路径比对）、delta_log（`IsDeltaLogExists(logID)`）、text_index、json_stats、json_index。它们共用 `recycleUnusedBinLogWithChecker`，差异全部收敛在闭包里——这是这套代码最值得借用的结构：扫描框架只有一份，业务判定按前缀注入。

### isSnapshotProtected：O(1) 的 fail-closed 判定

`recycleUnusedBinLogWithChecker` 里的局部闭包 `isSnapshotProtected` 把查询委托给 `snapshotMeta.IsSegmentGCBlocked(collectionID, segmentID)`。注释强调这个调用是 O(1)，并且内置了 fail-closed 分层：RefIndex 未加载时退回集合级粗粒度阻塞，已加载时点查预先算好的 `segmentReferencedByGC` 集合。以前这里需要逐次缓存，现在直接读集合与 map 就够了。类似的判定在 `RecycleDroppedSegments` 里也复用了一次。`SnapshotMeta` 这一侧维护的不是普通引用计数，而是两张按 GC 用途预先算好的集合：`segmentReferencedByGC` 与 `buildIDReferencedByGC`。前者装的是被至少一个已加载快照引用的段 ID，后者装的是被引用的索引 build ID；两者都没有 TTL——只要快照活着，保护就一直有效。这里的关键设计是 fail-closed：当某个快照的 RefIndex 还没加载完成时，代码不能假装"没有引用"，而是退回集合级的粗粒度阻塞，宁可多保护一批段，也不在有引用的情况下放行删除。这样即便在重启后 RefIndex 尚未恢复的窗口里，孤儿扫描也不会误删快照仍在读的文件。

### ChunkObjectInfo：扫描回调里实际拿到的对象

`WalkWithPrefix` 的回调参数是 `*storage.ChunkObjectInfo`，`recycleUnusedBinLogWithChecker` 主要用三个字段：`FilePath`（对象键，用来解析段 ID、交给 checker 比对、最终传给 `Cli.Remove`）、`ModifyTime`（与 `MissingTolerance` 比较，决定文件是否过了安全窗口）以及 `label` 对应的度量维度。扫描循环把 `total`、`valid`、`removed`、`unexpectedFailure` 四个计数分开维护：`total` 是遍历到的对象数，`valid` 是被各道闸保留的数，`removed` 是成功删除数，`unexpectedFailure` 是路径解析或删除失败数。这四者的差值就是"本轮判定为孤儿但删除失败"的残留量，收尾日志把它们一起打出。字段虽少，但足以支撑整套差集判定：路径决定归属，修改时间决定时机，其余状态都在元数据侧查。

<figure class="wiki-viz" data-viz="milvus-gc-skip-branches" data-kind="flow-chart" data-title="孤儿扫描中逐个对象的安全跳过分支"></figure>

## 怎么实现的

### 第一步：work 起五条循环并按周期触发

`work` 用 `wg.Add(5)` 起五个 goroutine。元数据循环调 `runRecycleTaskWithPauser`，在回调里依次跑 `recycleDataViews`、`RecycleDroppedSegments`、`RecycleChannelCPMeta`、`recycleUnusedIndexes`、`RecycleUnusedSegIndexes`、analyze 与 text/json 索引回收、`recycleSnapshots`。孤儿循环同样用 `runRecycleTaskWithPauser`，周期传 `Option.ScanInterval`，回调跑 `RecycleUnusedBinlogFiles`、`RecycleUnusedIndexFilesV0`、`recycleUnusedIndexFilesV1`、`recycleUnusedImportV3Prefixes`。LOB 循环用 `GCLOBCheckInterval` 单独调度。剩下两条是 `recycleDroppedChannelFlags` 与 `startControlLoop`。

### 第二步：构造七类扫描任务

`RecycleUnusedBinlogFiles` 先打一条带 `gcName` 与 `startAt` 的日志，再声明局部 `scanTask` 类型和七条任务。每条任务的 `prefix` 由 `Cli.RootPath()` 拼上 `common.SegmentInsertLogPath` 等常量；`label` 用 `metrics.InsertFileLabel`、`metrics.StatFileLabel`、`metrics.DeleteFileLabel` 等度量标签。循环里逐个调 `recycleUnusedBinLogWithChecker`，结束后给 `GarbageCollectorRunCount` 加一。这个结构让"新增一类文件前缀的回收"变成加一条任务，而不是复制一份扫描循环。

### 第三步：逐对象先查时间容忍

`recycleUnusedBinLogWithChecker` 用 `WalkWithPrefix(ctx, prefix, true, callback)` 递归遍历。每来一个对象先 `total++`，记下 `lastFilePath`，然后比较 `time.Since(chunkInfo.ModifyTime) <= Option.MissingTolerance`：未过窗口的直接在日志里说明"not expired"并返回 true，连路径解析都不做。这一步放在最前面是性能考量——对象存储上大部分文件都是新写的，先用一个时间比较挡掉它们，省去昂贵的元数据查询。

### 第四步：解析段 ID 与索引路径的特判

`insert_log` 前缀下的对象先尝试 `strings.CutPrefix` 去掉根路径，按 `/` 切成至多五段；若第四段是 `_index`，走 `parseIndexV2FilePath` 拿 collectionID、segmentID、buildID，再问 `newIndexFileReclaimChecker` 能否回收——解析失败的路径一律保护，绝不落入通用 binlog GC。其余对象调 `segmentIDFromPath`（通常是 `storage.ParseSegmentIDByBinlog`）；解析失败再试 `parseV3SegmentID`。若 V3 段仍登记在元数据且是 `StorageV3`，整段跳过——V3 文件由 loon 管理，dropped V3 段在 `RecycleDroppedSegments` 里按 basePath 整体回收。只有未登记的 V3 孤儿才落到共享 checker 路径，注释注明它对应失败压缩留下的输出。

### 第五步：checker 判定与快照保护

拿到 `segment` 后先调该前缀的 `checker`：insert_log 只要段还在就保留；stats_log 对 Importing 段保留（否则文件路径 logID 会被提前回收），其余用 `IsStatsLogExists`；bm25_log 逐字段比对 `GetBm25Statslogs`；delta_log 比对 `IsDeltaLogExists`。checker 返回 true 就 `valid++` 并跳过。checker 返回 false 时还要再问一次 `isSnapshotProtected(segmentID, collectionID)`——即便段已经不在登记里，只要快照还引用它，文件就不能删。两道判定都过了，才把路径投递到删除池。

### 第六步：受控并发删除与失败计数

删除以 `RemoveObjectPool.Submit` 提交，池大小来自 `GCRemoveConcurrent`，按配置动态 `Resize`。提交的函数里若带 indexBuildID，先 `guardIndexGC` 拿集合级守卫，再查 `IsBuildIDGCBlocked`；随后调 `Cli.Remove`，失败只记 Warn 并给 `unexpectedFailure` 加一，成功给 `removed` 加一。循环结束后 `conc.BlockOnAll(futures...)` 等全部完成，最后把扫描、有效、删除、失败数分别上报度量。没有任何一步会因为单个文件删除失败而中止整轮。

### 第七步：元数据侧收 dropped 段与压缩血缘

`RecycleDroppedSegments` 的 `RangeReused` 只做三件事：把状态为 Dropped 的段克隆进 `drops`、收集每个段的物理 channel、把所有 `CompactionFrom` 记录成 `compactToProtos` 与 `children`。因此注释说它"不组装每一段"，大集合上扫描代价可控。接着 `dataViewCompactionProtection(children)` 从 `DataViewManager.ReferencedSegments` 出发沿血缘 BFS，保留已发布视图的基段及其所需的中间祖先——否则一次 sort/merge 替换视图前沿时就会丢失血缘。

### 第八步：四道闸决定 dropped 段能不能回收

每个 dropped 段依次过：`collectionGCPaused` 检查集合级暂停；`loadedSegments.Contain` 排除正在加载的段；`IsSegmentGCBlocked` 排除快照保护；`checkDroppedSegmentGC` 做最后判定。后者先排除 `IsImporting && Compacted` 的 Restore 场景，再查 `isExpire(droppedAt)` 也就是 `DropTolerance`，再对压缩目标段要求已建索引（`A、B → C`，C 未建索引就不能删 A、B，否则读性能会退化），最后要求 `SegmentEffectiveDmlTs <= checkpoint`。任一不过就跳过，注释强调 checkpoint 绝不回退到历史 DataCoord checkpoint 或更新的控制 checkpoint。

### 第九步：LOB 与导入前缀两条补充路径

`recycleUnusedLOBFiles` 先用 `collectUsedLOBFiles` 顺序读所有活跃段和非活跃但快照保护段的 manifest，任一读取失败就整体中止；`scanOrphanLOBFiles` 只认 `isLOBFile` 判定的 `.vx` 文件，且必须同时满足不在 used 集合与超过 `GCLOBSafetyWindow`；`removeOrphanLOBFiles` 用同一个删除池提交并统计成功/失败。`recycleUnusedImportV3Prefixes` 在 `ImportJobAlive` 为 nil 时直接返回，否则列出 `import_v3` 前缀、按 jobID 汇总最新修改时间，只删既没有活跃 job 又过了容忍窗口的前缀——正常终止的 job 由导入子系统自己删，这条扫描只兜异常遗留。

<figure class="wiki-viz" data-viz="milvus-gc-write-overlap" data-kind="timeline-gantt" data-title="清理窗口与新写文件登记的时间重叠"></figure>

## 一次操作里数据怎么变

看一个最小实例：段 200（V1）与 210 被压缩成段 300，段 300 已建索引；段 200 的 droptAt 已过 `DropTolerance`，物理 checkpoint 已推进过它的 dmlTs；段 400 正在写入，同在 `insert_log` 前缀下。

| 步 | 动作 | 数据形态 | 说明 |
|---|---|---|---|
| 0 | meta 循环到点 | `CheckInterval` 触发 | 与孤儿循环并发，互不等待 |
| 1 | `RangeReused` | `drops={200,210}`、`compactTo={300}` | 只收 dropped 段与压缩血缘 |
| 2 | 四道闸 | 200 未加载、未被快照保护、checkpoint 已过 | 300 已建索引，性能不退化 |
| 3 | `RecycleDroppedSegment` | 段行 200 从元数据移除 | 文件删除同时提交 |
| 4 | 残留一次 | 某个 Remove 失败 | 段行已删，文件仍在对象存储 |
| 5 | orphan 循环到点 | `ScanInterval` 触发 | 默认按天级周期，远慢于 meta |
| 6 | `WalkWithPrefix` | 列出 `insert_log/.../200/...` 与 `.../400/...` | 两个段的文件混在同一前缀 |
| 7 | 时间容忍 | 段 400 文件 ModifyTime 很新 | 直接跳过，不查元数据 |
| 8 | 差集判定 | `GetSegment(200)==nil`，checker false | `GetSegment(400)` 存在，checker true |
| 9 | 提交删除 | 只删段 200 的残留文件 | 段 400 的文件完整保留 |

第 4 步是理解两路分工的关键。元数据路径按段行办事，段行删除与文件删除不在同一个事务里，任何一步失败都会留下段行已消失、文件仍存在的状态；孤儿扫描不依赖段行存在与否，只看"文件对应的 segmentID 在元数据里查不到"，正好把这种残留兜住。反过来，若段行还在（例如段 400），无论文件新旧，checker 都会保留它——查询有可能马上用到。

第 7 步解释了清理窗口为什么保守。段 400 的文件可能正在被写、被 seal、被登记，此时哪怕误判为孤儿也不能删。`MissingTolerance` 给写入与登记留出时间差：只有文件的修改时间老到足以确认"该登记早就登记完了"，扫描才继续往下走。这也是为什么孤儿扫描的周期（`ScanInterval`，默认 7 天）远大于元数据巡检周期（`GCInterval`）——它本来就是兜底，不需要快。

第 8 步的差集判定还带一层 V3 特判：若解析出的段是已登记的 V3 段，扫描整段跳过，因为 V3 文件由 loon 按 manifest 版本管理；只有段行彻底不存在的 V3 孤儿才落入通用删除路径。若段 200 被快照引用，第 8 步之后还会被 `IsSegmentGCBlocked` 拦下——"元数据查不到"并不等于"可以删"。

## 关键取舍

**源码事实：** 孤儿扫描以 `WalkWithPrefix` 的实际文件列表为左集合、以 `Meta.GetSegment` 加前缀 checker 为右集合做差集；删除前有 `MissingTolerance`、checker、快照保护三道闸；dropped 段回收另有 `DropTolerance`、已加载段、已发布视图血缘、压缩目标已建索引、`SegmentEffectiveDmlTs <= checkpoint` 五道判定；lob 扫描任一 manifest 读取失败就整体中止；单文件删除失败只记数不中断。

**架构推论：**

- 用"扫描 + 差集"而不是给每个文件挂引用计数，省掉了写入路径上的计数维护，代价是判定只能做到集合级保守——宁可多留一个周期，也不误删。
- 把七类文件前缀的判定收敛到 `scanTask.checker`，新增一类文件只需加一条任务，代价是 checker 闭包里散落着各前缀的路径规则，排障时要按前缀分别读。
- LOB 读 manifest 失败就整体 abort，把"不完整集合导致误删"的风险降到最低，代价是一次坏 manifest 会拖住整轮 LOB 回收。
- 删除失败不中断，保证一轮扫描的覆盖面，代价是残留要等下一轮——所以元数据路径与孤儿路径必须并存，缺一不可。

## 边界与常见误解

- **误解一：靠引用计数归零才删。** 没有引用计数。是否删除由时间窗口、元数据登记、快照保护集合、加载状态与 checkpoint 共同决定。
- **误解二：GC 会删正在写的文件。** 不会。`MissingTolerance` 先挡掉新文件，checker 又要求段仍登记时一律保留；V3 注册段整个跳过。
- **误解三：V3 孤儿文件也走 binlog 扫描删除。** 分情况。已登记的 V3 段由 loon 管理，dropped V3 段由 `RecycleDroppedSegments` 按 basePath 整体回收；只有段行不存在的 V3 孤儿才在 binlog 扫描里被删除。
- **误解四：扫描到孤儿就一定删掉。** 不。快照保护会拦下，`Remove` 失败只记 Warn 与失败计数，文件留到下一轮；KeyNotFound 被当作成功，容忍上一轮已删。
- **误解五：暂停记录按 ticket 唯一回滚。** 不。ticket 可以重复，REST 每次暂停都用空 ticket，回滚必须按 `gcPauseRecord.id` 走 `DeleteByID`。
- **误解六：LOB 扫描缺一个 manifest 还能继续。** 不。`collectUsedLOBFiles` 任一读取失败就整体中止本轮，避免用不完整的 used 集合误删。
- **误解七：孤儿扫描也受集合级暂停控制。** 不。`work` 的注释明确写了 orphan 文件目前不受集合级暂停控制。
- **误解八：`DropTolerance` 与 `MissingTolerance` 是同一个窗口。** 不。前者按段行 `droppedAt` 判定，后者按文件对象 `ModifyTime` 判定，分别服务于元数据路径与孤儿路径。
- **误解九：压缩后旧段必须等目标段建好索引才能删。** 对。`checkDroppedSegmentGC` 明确要求 `A、B → C` 中的 C 已在索引集合里，否则删掉旧段会让查询退化。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/datacoord/gc/garbage_collector.go` | `work` / `GcOption` | 五条并发巡检循环与参数注入 |
| `internal/datacoord/gc/garbage_collector.go` | `RecycleUnusedBinlogFiles` / `recycleUnusedBinLogWithChecker` | 七类前缀的路径扫描与差集判定 |
| `internal/datacoord/gc/garbage_collector.go` | `RecycleDroppedSegments` / `checkDroppedSegmentGC` | dropped 段回收与四道闸 |
| `internal/datacoord/gc/garbage_collector.go` | `RemoveObjectFiles` / `RemoveObjectPool` | 受控并发删除与失败容忍 |
| `internal/datacoord/gc/lob.go` | `recycleUnusedLOBFiles` / `scanOrphanLOBFiles` | 外置大对象的 manifest 差集与安全窗口 |
| `internal/datacoord/snapshot/meta.go` | `IsSegmentGCBlocked` / `segmentReferencedByGC` | O(1) 快照保护判定 |
| `internal/datacoord/server.go` | `initGarbageCollection` | 把周期与容忍参数装进 `GcOption` |

## 参考

- [Milvus GarbageCollector 源码](https://github.com/milvus-io/milvus/blob/master/internal/datacoord/gc/garbage_collector.go)
- [Milvus LOB 回收源码](https://github.com/milvus-io/milvus/blob/master/internal/datacoord/gc/lob.go)
- [Milvus 存储与压缩文档](https://milvus.io/docs/compaction.md)

## 与主核 / AI 的关系

主核 `engine/db/` 的 VACUUM FULL 重写表文件后，旧文件的回收由 catalog 与存储层配合完成：先让新版本对事务可见，再让旧版本在所有快照退出后释放。Milvus 的做法同构但工程形态不同——它把"版本可见性"拆成 DataView 前沿与快照引用集合，把"文件回收"做成独立的后台扫描，用时间窗口代替事务快照的可见性边界。好处是回收不影响写入路径，代价是判定只能保守，残留要等下一轮。

对 agent 工程有三条可搬用的经验：其一，资源回收用"实际集合减去登记集合"的差集模型，比在写入路径上挂引用计数更容易维护，但要接受保守延迟；其二，把判定按资源族收敛成带 checker 的任务表，扫描框架只写一份，新增族不动主循环；其三，任何基于不完整快照的批量删除都必须 fail-closed——读集合失败就整体中止，而不是带着缺口继续执行。
