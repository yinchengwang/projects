---
project: milvus
feature: packed-writer-batch
title: 打包写入 PackedWriter 与记录文件组织
page_type: feature
schema_version: 2
refs:
  - path: internal/storage/binlog_record_writer.go
    symbols: [BinlogRecordWriter, packedBinlogRecordWriterBase, PackedBinlogRecordWriter, PackedManifestRecordWriter, PackedTextManifestRecordWriter, initWriters, finalizeBinlogs, Close, appendV3Stats, SegmentManifestBasePath]
  - path: internal/storage/record_writer.go
    symbols: [packedRecordWriter, Write, CloseAndTell, NewPackedRecordWriter, packedRecordBatchWriter, v3BatchStats, writeBatch, newPackedRecordBatchWriter, Abort, AsNewColumnGroups]
  - path: internal/storagev2/packed/packed_writer.go
    symbols: [NewPackedWriter, PackedWriter, WriteRecordBatch, CloseAndTell]
  - path: internal/storagev2/packed/packed_writer_ffi.go
    symbols: [NewFFIPackedWriter, FFIPackedWriter]
  - path: internal/storagev2/packed/manifest_commit.go
    symbols: [ManifestUpdates, WriterOutput, CommitManifestUpdates, applyManifestUpdates]
  - path: internal/storagecommon/column_group_splitter.go
    symbols: [ColumnGroup, SplitColumns, DefaultPolicies, FillColumnGroupFormats, ColumnGroupFormats]
---

# 打包写入 PackedWriter 与记录文件组织

## 先讲个场景

一批插入到达 DataNode 后，并不会被拆成"每个字段一个小文件"写出去。那样做的话，一个 100 列的集合每写一批就产生 100 个对象存储文件，几天之内 manifest 就会被海量小文件淹没。Milvus 的做法是先做列分组：把适合放在一起的列划进同一个 `ColumnGroup`，再由 `PackedWriter` 把每个列组攒成一批，写成一个Parquet 风格的数据文件。这就是 `PackedBinlogRecordWriter` / `PackedManifestRecordWriter` 这一层做的事。

对读者来说，"攒批"有两个层面要分开。第一个层面是**逻辑上的一批记录**：`Write(r Record)` 收到的 `Record` 是一个 Arrow Record，包含若干列、每列若干行；writer 把它投影到自己的 schema 上，再交给底层 packed writer。第二个层面是**物理上的一次落盘**：底层 `PackedWriter` 内部有自己的缓冲，攒够 `bufferSize` 或到达分片上传阈值才真正写对象。`packedRecordWriter` / `packedRecordBatchWriter` 夹在中间，负责列组拆分、统计收集与路径计算，但真正的攒批与 Parquet 编码在 C++ 侧。

这一页讲清楚三件事：列组是怎么切出来的、`Write` 与 `Close` 各自把状态推进到哪一步、V3 路径为什么把"写文件"和"提交 manifest"分成两个阶段。顺带纠正一个常见误解：这里的"包"不是每条记录前面加长度前缀的自定义容器，而是 Arrow RecordBatch 加列组布局；回读靠 manifest 里登记的列组与文件路径定位，不靠扫一个带偏移表的自定义包文件。

## 一句话职责

`PackedBinlogRecordWriter` 与 `PackedManifestRecordWriter` 把 Arrow Record 按列组攒批写入对象存储：写入期只收集统计并交给底层 `PackedWriter`，关闭期一次性生成列组文件并把它们与统计原子登记进 manifest，读端按 manifest 的路径与列组信息定位数据。

## 机制是什么

### 一层门面、两种底层 writer

`BinlogRecordWriter` 是一个接口，要求实现 `RecordWriter` 外加 `GetLogs`、`GetRowNum`、`GetStatsBlobSize`、`FlushChunk`、`GetBufferUncompressed`、`Schema`。`packedBinlogRecordWriterBase` 把公共状态装起来：三个 ID、schema、Arrow schema、`ChunkedBlobsWriter`、分配器、`maxRowNum`、`bufferSize`、列组、统计收集器与结果字段。三个具体 writer 只在"底层 writer 类型"和"Close 怎么收口"上不同：V2 用 `packedRecordWriter` 直接写路径，V3 用 `packedRecordBatchWriter`（或文本专用 `packedTextBatchWriter`）返回 `WriterOutput` 再提交 manifest。

### 列组拆分是写入前的第一步

`initWriters` 在第一次 `Write` 时被调用。若调用方没有传 `columnGroups`，它就用 `storagecommon.SplitColumns(allFields, stats, DefaultPolicies()...)` 现场切分。`ColumnGroup` 有四个字段：`GroupID`、`Columns`（Arrow 列下标）、`Fields`（Milvus 字段 ID）和 `Format`。`SplitColumns` 依次套用 `DefaultPolicies` 里的策略——本地格式、可选的系统列拆分、可选的按平均大小拆分、按数据类型拆分、剩余短列合并——最后按 `GroupID` 排序。这意味着列组不是简单地"一列一个文件"，而是按类型与体积策略混合打包。

### V2 与 V3 的路径算法不同

`PackedBinlogRecordWriter.initWriters` 为每个列组调用 `metautil.BuildInsertLogPath` 算出路径，路径由根路径、集合/分区/段 ID、列组 ID 与分配到的 logID 组成；`logIdStart` 从分配器一次申请 `len(columnGroups)` 个 ID，然后逐个递增。`PackedManifestRecordWriter.initWriters` 则先算 `SegmentManifestBasePath`（`<root>/insert_log/<collectionID>/<partitionID>/<segmentID>`），再让底层 FFI writer 自己在该基路径下管理文件；Go 侧只保留一份"模拟路径"用于日志。注释特别强调：所有 V3 主存储 writer 都必须走这个 helper，自己拼 `minio.rootPath` 曾导致 issue #53052。

### 攒批的可见性边界

`packedRecordWriter.Write` 先把 Milvus `Record` 转成 Arrow Record（`toWriterRecord`），累加 `rowNum` 与每列的实际数据大小，再调 `pw.writer.WriteRecordBatch(rec)`。底层 `PackedWriter.WriteRecordBatch` 把 Arrow 数组通过 C Data Interface 导出给 C++，由 C++ writer 决定是否真的刷盘。Go 层能看到的是"逻辑上已写入的行数与字节"，不是"已经落盘的文件数"。`Close` 时才调 `CloseAndTell(numGroups)` 拿到每个列组的压缩后大小。这就是延迟攒批的可见性边界：写入期统计先行，物理大小要等关闭才知道。

### 回读靠 manifest 而不是自定义偏移表

`NewFFIPackedWriter` 的注释写得很直白：writer 只负责写数据文件，不知道 manifest 与版本；`Close` 返回列组句柄，调用方把它交给 `CommitManifestUpdates` 注册成 manifest 版本。读端 `NewFFIPackedReader` 先 `GetManifestHandleWithExtfs(manifestPath, ...)`，再按需要的列打开 reader。所以在这一层里，随机读一条记录靠的是 manifest → 列组 → 文件路径这条映射，加上 Parquet 列存自身的行组与统计，而不是"每条记录前置长度 + 偏移表"的自制布局。

<figure class="wiki-viz" data-viz="milvus-packed-column-segments" data-kind="array-segments" data-title="列组与记录批次的组织：Arrow 列按策略分组后交给底层 writer 攒批"></figure>

## 数据结构长什么样

### packedBinlogRecordWriterBase：公共状态与结果槽

这个基类持有的状态可分三组。身份与配置：三个 ID、schema、Arrow schema、`BlobsWriter`、`allocator`、`maxRowNum`、`bufferSize`、`multiPartUploadSize`、`columnGroups`、`storageConfig`、`writerFormat`、`basePath`。统计收集：`pkCollector`、`bm25Collector`、`tsFrom`/`tsTo`、`rowNum`、`writtenUncompressed`、`ttlFieldID`/`ttlFieldValues`、`nullCounts`、`validElementCounts`/`validElementUnknown`。结果槽：`fieldBinlogs`、`statsLog`、`bm25StatsLog`、`manifest`、`statsBlobSize`。`Write` 每批都在更新中间那组，`Close` 才把结果填进最后那组。

### ColumnGroup：列组的最小描述

`ColumnGroup{GroupID, Columns, Fields, Format}` 里 `Columns` 是 Arrow 列下标，`Fields` 是对应的 Milvus 字段 ID，`Format` 只对 loon writer 有意义。`FillColumnGroupFormats` 把空格式填成回退值，`ColumnGroupFormats` 抽成字符串切片传给底层。`DefaultShortColumnGroupID = 0` 说明短列默认合并到第 0 组——这直接回应了"小批写入先攒成包避免海量小文件"：同类短列在进入 writer 之前就被并成一个组。

### packedRecordWriter 与 packedRecordBatchWriter

两者都持有 `writer`、`bufferSize`、`columnGroups`、`bucketName`、`pathsMap`、`schema`、`arrowSchema`、`rowNum`、`writtenUncompressed` 与两级字节统计。差别在底层：V2 用 `packed.PackedWriter`（CGO 直接调 C++），V3 用 `packed.FFIPackedWriter`（走 milvus-storage 的 FFI）并返回 `WriterOutput`。V3 还多嵌了一个 `v3BatchStats`，它的 `writeBatch` 在写之前用 `logicalSizeLayout` 量每一列，构造批内逻辑大小，再 `AppendFieldLogicalSizes` 累积到 `fieldLogicalSizes`。注意 `v3BatchStats.writeBatch` 先调 `write(batchBytes)`，成功之后才 `s.rowNum += rows`、`s.writtenUncompressed += batchBytes`——写失败不会推进前缀，注释把它写成了不变量。

### ManifestUpdates：一次原子提交的清单

`ManifestUpdates` 把一次调用想做的全部文件级改动打包：`NewFiles` 是 FFI writer `Close` 返回的列组句柄，`ColumnGroups` 是跨节点的序列化描述，`DeltaLogs`、`Stats`、`DropIndexes`、`DropColumns` 分别是删除日志、统计项、索引删除和列删除。`WriterOutput` 接口要求 `Destroy`、`applyTo(handle)` 和 `invalidatedIndexColumns()`；调用方必须在 `CommitManifestUpdates` 返回后（无论成功失败）调用 `Destroy`。stats 更新靠 loon 的按 key 覆盖语义，列组追加与 delta log 添加则没有 key 冲突——一个 resolve 模式覆盖所有情况。

### 统计收集器为什么跟着 writer 走

`pkCollector` 与 `bm25Collector` 在每个 `Write` 里 `Collect(r)`，在 `Close` 里 `Digest` 或 `SerializeBlob`。V2 的 `writeStats` 把 bloom filter 与 BM25 统计写成独立的 `statsLog` 与 `bm25StatsLog` FieldBinlog；V3 的 `appendV3Stats` 用 `packed.WriteFile` 把 blob 写到 `<basePath>/_stats/bloom_filter.<pkFieldID>/<id>` 与 `<basePath>/_stats/bm25.<fieldID>/<id>`，再把 `StatEntry` 追加到 `ManifestUpdates.Stats`。注释明确：V3 的 `statsLog` / `bm25StatsLog` 字段保持 nil，因为统计嵌在 manifest 里，不再走 FieldBinlog；但 `statsBlobSize` 仍然累计，供上层填 `SegmentInfo.Stats`。

### 三个具体 writer 的差异

`PackedBinlogRecordWriter` 用于 V2 路径，底层是 `packedRecordWriter`，`Close` 收口后写独立统计 FieldBinlog。`PackedManifestRecordWriter` 用于 V3 主路径，底层是 `packedRecordBatchWriter`，`Close` 返回 `WriterOutput` 交给 manifest 提交。`PackedTextManifestRecordWriter` 是 V3 的文本特化版本，底层换成 `packedTextBatchWriter`，专门处理压缩中 TEXT 列的 `REWRITE_ALL` 策略。三者共享 `packedBinlogRecordWriterBase` 的状态与统计流程，只在"底层 writer 怎么构造"和"Close 怎么收口"两处分叉——这保证了无论哪条路径，写入期的统计行为完全一致。

### 路径计算为什么要集中

`SegmentManifestBasePath` 用 `metautil.JoinIDPath` 拼集合、分区、段三段 ID，再 `path.Join` 上 `common.SegmentInsertLogPath`。注释写明：minio、local 等所有后端都遵循这条规则，manifest 里存的就是这个键，loon 文件系统以命名空间根为基准，因此 manifest 路径、ChunkManager 键与物理位置是同一字符串。V3 的 flush、compaction、import 三条路径都必须通过它派生路径——曾有人直接用 `minio.rootPath` 拼接，在 local 存储下产生了错位的路径（issue #53052）。`SegmentPartitionBasePath` 是它的分区级版本，供 TEXT LOB 文件使用，两者共享同一套规则。

<figure class="wiki-viz" data-viz="milvus-packed-space-scale" data-kind="space-scale" data-title="包头与偏移信息随批量增长的比例：列组与统计的固定开销被更多行摊薄"></figure>

## 怎么实现的

### 第一步：构造 writer 时先转 Arrow schema

`newPackedBinlogRecordWriter` 与 `newPackedManifestRecordWriter` 都先 `ConvertToArrowSchema(schema, true)`，失败包成 `ErrSerializationFailed`。随后创建 `PkStatsCollector`（带 `maxRowNum` 与 `pkStatsConfig`）和 `Bm25StatsCollector`。`tsFrom` 初始化为 `typeutil.MaxTimestamp`、`tsTo` 初始化为 0，这样任何实际时间戳进来都能正确收窄区间。`ttlFieldID` 由 `getTTLFieldID(schema)` 得出，TTL 值切片初始为空。

### 第二步：首批 Write 触发列组拆分与底层 writer 创建

`initWriters` 只在 `pw.writer == nil` 时干活。若列组为空，它用 `getColumnStatsFromRecord(r, allFields)` 从当前 Record 的 Arrow 列算出每个字段的平均大小（`SizeInBytes() / Len()`），再喂给 `SplitColumns`。V2 从分配器申请一批 logID、拼出每个列组的路径，调 `NewPackedRecordWriter`；V3 先 `fillV3ColumnGroupFormats()`，再算 `basePath`，调 `newPackedRecordBatchWriter(..., true, pw.textRefsAsBinary, writerFormat, schemaBasedFormats)`。`true` 是 `validatePK`，保证主键存在。

### 第三步：每批 Write 同时推进四条线

三种具体 writer 的 `Write` 结构几乎一样：先 `initWriters`，再从 `r.Column(common.TimeStampField).(*array.Int64)` 逐行取时间戳更新 `tsFrom`/`tsTo`，接着 `collectTTLValues`、`pkCollector.Collect`、`bm25Collector.Collect`、`collectNullCounts`，最后 `pw.writer.Write(r)` 并刷新 `writtenUncompressed`。任何一步出错都直接返回，底层写失败额外包一层 `WrapErrStorage(err, "write record batch error")`。四条线里只有最后一条会真正产生数据文件，其余都是内存统计——这解释了为什么写入期看不到物理文件大小。

### 第四步：TTL 与空值统计的细节

`collectTTLValues` 只在 `ttlFieldID >= common.StartOfUserFieldID` 时工作：取 `r.Column(ttlFieldID)` 并断言为 `*array.Int64`，跳过 null 与非正值（两者都表示"永不过期"），把正值追加进 `ttlFieldValues`。`collectNullCounts` 遍历所有字段，对每列累加 `col.NullN()`，再调 `CollectVectorArrayValidElements` 收集向量数组的有效元素数；若某列数不出来，就把它放进 `validElementUnknown`，`finalizeBinlogs` 时该列的 binlog 不带 count。这些统计最后都写进 `datapb.Binlog` 的 `FieldNullCounts` / `FieldValidElementCounts` 字段，供读端跳过空行。

### 第五步：V2 的 Close —— 收口、补统计

`PackedBinlogRecordWriter.Close` 先 `pw.writer.Close()`（内部调 `CloseAndTell` 拿到各列组压缩大小），再 `finalizeBinlogs()`，最后 `writeStats()`。`finalizeBinlogs` 用 `writer.GetWrittenRowNum()` 填 `rowNum`，为每个列组装一条 `datapb.FieldBinlog`，里面带 `LogSize`、`MemorySize`、`LogPath`、`EntriesNum`、`TimestampFrom`/`TimestampTo` 与两级字段统计；`manifest` 字段取 `writer.GetWrittenManifest()`。V2 的统计是独立 FieldBinlog：`writeStats` 调两个 collector 的 `Digest`，把结果放进 `statsLog` 与 `bm25StatsLog`，并把每个 binlog 的 `MemorySize` 累加进 `statsBlobSize`。

### 第六步：V3 的 Close —— 先写文件，再一次提交

`PackedManifestRecordWriter.Close` 是这一页最值得记住的顺序：先 `pw.writer.Close()` 拿到 `WriterOutput`，有值就 `defer out.Destroy()`；再 `finalizeBinlogs()` 准备字段 binlog 元数据；然后构造 `updates := &packed.ManifestUpdates{NewFiles: out}`，调 `appendV3Stats(updates)` 把统计 blob 与 `StatEntry` 加进去；最后调 `packed.CommitManifestUpdates(MarshalManifestPath(basePath, ManifestEarliest), storageConfig, updates)`，把新的 manifest 路径写回 `pw.manifest`。注释把这套动作叫 do-then-commit：慢速文件写入先完成，快速 manifest 提交最后一次性完成。

### 第七步：CommitManifestUpdates 的原子性

`CommitManifestUpdates` 先看 `updates.isEmpty()`：空更新直接返回基路径，指针不动，避免"幽灵变更"。非空时解析基 manifest 路径，按需解析索引删除，再 `openTransaction(..., LOON_TRANSACTION_RESOLVE_OVERWRITE, getRetryLimit())`，依次 `applyManifestUpdates`、`commitTransaction`。整个 bundle 用一个 resolve 模式，是因为统计更新要靠按 key 覆盖，而列组追加和 delta log 添加本身不冲突。调用方持有的 `WriterOutput` 在返回后才 `Destroy`，保证提交过程中 C 内存一直有效。

### 第八步：Abort 与失败边界

`packedRecordBatchWriter.Abort` 只调用 `pw.writer.Destroy()`，不产生 `WriterOutput`，因此不会提交任何元数据；它清空 `fieldLogicalSizes`。注释特别指出：Abort 只阻止元数据发布，之前已经刷到存储的文件不会被删除，GC 会跳过已注册 V3 段前缀下的文件，这些孤立文件的回收依赖 manifest-aware orphan cleanup（issue #51649）。`Close` 失败时也会清空 `fieldLogicalSizes`，避免半成功的状态被误读。这是"元数据提交是唯一原子点，数据文件是先行写入"的直接后果。

### 第九步：文本列的专用路径

`PackedTextManifestRecordWriter` 用于压缩中 TEXT 列需要 `REWRITE_ALL` 的场景。它的 `initWriters` 调 `NewPackedTextBatchWriter`，并刻意传 `nil` 作为 `storagePluginContext`——注释解释：等 TEXT 读取链支持 CMEK 解密后再传真实上下文，现在加密 TEXT 会让它不可读。`textRefsAsBinary` 开关出现在另一个构造函数 `NewPartialPackedRecordBatchWriterWithTextRefsAsBinary` 里：它用二进制 LOB 引用表示新增的可空 TEXT 列，让 schema bump 时不重写已有 LOB 数据。`Close` 沿用同样的 do-then-commit 流程。

### 第十步：FlushChunk 与可见性

`packedBinlogRecordWriterBase.FlushChunk` 是一个空实现，直接返回 nil。这不是遗漏：底层 FFI writer 内部管理缓冲与刷盘时机，Go 层没有可手动强制的 chunk 边界。`GetBufferUncompressed` 返回 `multiPartUploadSize`，`GetWrittenUncompressed` 返回累计字节，这两个数字给上层判断内存压力与批大小。换句话说，"什么时候把缓冲写成对象"对这一层是黑盒——它能控制的只有交给底层多少行、以及何时 Close 收口。

<figure class="wiki-viz" data-viz="milvus-packed-write-state" data-kind="collection-state" data-title="包内已写记录与待写缓冲的状态：写入期只攒批和统计，Close 才提交文件与 manifest"></figure>

## 一次操作里数据怎么变

看一个最小实例：一个集合有 Int64 主键、FloatVector 向量与 VarChar 标题三列，用户写入 1000 行。

| 步 | 动作 | writer 状态 | 说明 |
|---|---|---|---|
| 0 | `newPackedManifestRecordWriter` | 统计槽就绪 | `tsFrom=MaxTimestamp`、`tsTo=0`，collector 已建 |
| 1 | 首批 200 行 `Write` | `initWriters` 跑一次 | 按平均大小切列组，创建 FFI writer |
| 2 | 同批写统计 | `tsFrom`/`tsTo` 收窄 | TTL、PK、BM25、null 计数累加 |
| 3 | 交给底层 | `rowNum=200` | `writeBatch` 量逻辑大小，调 `WriteRecordBatch` |
| 4 | 再写 4 批 | `rowNum=1000` | 缓冲满与否由 C++ writer 决定，Go 层不可见 |
| 5 | `Close` | `WriterOutput` 生成 | 列组文件已落盘，拿到句柄 |
| 6 | `finalizeBinlogs` | 元数据就绪 | 每列组一条 FieldBinlog，带时间与统计 |
| 7 | `appendV3Stats` | `updates.Stats` 追加 | bloom/bm25 blob 写文件，登记 StatEntry |
| 8 | `CommitManifestUpdates` | `manifest` 更新 | 一次事务提交列组与统计，返回新 manifest 路径 |
| 9 | `out.Destroy()` | 资源释放 | C 内存回收，但数据文件保留 |

两个观察点。第一，第 3 步与第 5 步之间有本质区别：`WriteRecordBatch` 成功只代表数据被交给底层 writer，物理文件大小要到 `CloseAndTell` / `WriterOutput.Close` 才知道。这就是为什么 `GetColumnGroupWrittenCompressed` 在写入期一直返回 0，而 `GetColumnGroupWrittenUncompressed` 从第一批起就在涨。第二，第 8 步是唯一的原子点：在此之前，数据文件和统计 blob 已经作为孤立对象躺在对象存储里；如果进程在提交前崩溃，这些文件不会被任何 manifest 引用，GC 也会跳过已注册段前缀下的文件，最终要靠 orphan cleanup 回收。

这也解释了 `GetLogs()` 为什么在 Close 之前拿不到完整结果。`packedBinlogRecordWriterBase.GetLogs` 返回的五个值——字段 binlog、统计日志、BM25 日志、manifest 字符串、过期分位数——都来自类里的"结果槽"，而这些槽只在 `finalizeBinlogs`、`writeStats` / `appendV3Stats`、Commit 之后才被填。`expirQuantiles` 是个例外：它每次都现场调 `calculateExpirQuantiles(ttlFieldID, rowNum, ttlFieldValues)`，所以取决于已累计的 TTL 值而非 Close。上层在 writer 关闭之前读 `GetRowNum()` 能拿到当前累计行数，但读 `GetLogs()` 只会得到半初始化的结果——调用顺序本身就是契约。

再看空间比例，对应第二张 space-scale 图：列组元数据（GroupID、路径、时间区间、null 计数）与统计 blob 的大小基本与行数无关，数据文件则随行数线性增长。一批只有 10 行时，固定开销占比很高；攒到几千行后，固定开销被摊薄。这就是"攒批"的收益——不是压缩算法更神奇，而是把每批都要写一遍的元数据成本摊到更多行上。需要注意 `NewAvgSizePolicy` 会在列平均字节超过阈值时把它拆成独立列组，所以"一行很宽"的表不会无限合并到短列组里；`NewSelectedDataTypePolicy` 也会把不适合合并的特殊类型单列成组。

## 关键取舍

### 列组合并 vs 一列一文件

合并短列减少对象数量与 manifest 条目，代价是读端可能读到不需要的列（虽然 Parquet 列存能按列裁剪，但列组粒度仍比单列粗）。`DefaultPolicies` 用 `AvgSizePolicy` 与 `SelectedDataTypePolicy` 在两者之间取平衡：大列与特殊类型单独成组，剩余短列合并。

### 写入期只记账 vs 立即暴露物理大小

让 `Write` 保持轻量，代价是调用方在 Close 之前看不到压缩后大小与最终路径。对批量写入场景这是划算的——一批数据往往反复追加，没必要每次都收口文件。

### do-then-commit vs 边写边登记

先写文件再原子提交 manifest，代价是失败时会留下孤立文件，收益是读端永远看不到"登记了一半"的列组。Milvus 明确把清理责任交给 manifest-aware orphan cleanup，而不是在写路径上做两阶段删除。

## 边界与常见误解

**误解一：以为"打包写入"是自定义长度前缀容器。** 实际是 Arrow RecordBatch 按列组写入，回读靠 manifest → 列组 → 文件映射。

**误解二：以为 `Write` 成功就意味着数据已经落盘。** 它只把记录交给底层 writer，物理大小要等 `Close` 才知道。

**误解三：以为 V3 还会写独立的 statslog FieldBinlog。** 不会。`appendV3Stats` 把统计写进 manifest 的 `StatEntry`，`statsLog` / `bm25StatsLog` 保持 nil。

**误解四：以为 `FlushChunk` 会强制刷盘。** 它是空实现，缓冲由底层 FFI writer 管理。

**误解五：以为 `Abort` 会删除已写文件。** 它只阻止元数据发布，孤立文件靠 orphan cleanup 回收。

**误解六：以为 `maxRowNum` 是这个 writer 的硬性分批阈值。** writer 把它交给 collector 与上层调度，自身 `Write` 不按它切文件。

**误解七：以为 `GetColumnGroupWrittenCompressed` 写入期就有值。** 它来自 `CloseAndTell`，要等 `Close` 之后才填。

**误解八：以为所有列都进同一个组。** `DefaultPolicies` 会按系统列、平均大小与数据类型拆组，短列才合并到 `DefaultShortColumnGroupID`。

**误解九：以为 TEXT 列可以直接用普通 V3 writer。** `validatePackedRecordBatchWriterSchema` 会拒绝，需要 `PackedTextManifestRecordWriter` 或 binary-ref 路径。

**误解十：以为 `CommitManifestUpdates` 的空更新也会推进 manifest 版本。** 空更新直接返回基路径，指针不变。

**误解十一：以为 `GetLogs()` 随时能拿到完整结果。** 字段 binlog、统计与 manifest 都是 Close 之后才填的结果槽。

**误解十二：以为列组格式一开始就确定。** `Format` 可能为空，由 `FillColumnGroupFormats` 用 `writerFormat` 回退填充。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/storage/binlog_record_writer.go` | `packedBinlogRecordWriterBase` / `PackedManifestRecordWriter.Close` | 公共状态、统计收集与 do-then-commit 收口 |
| `internal/storage/record_writer.go` | `packedRecordWriter.Write` / `v3BatchStats.writeBatch` | 记录转 Arrow、逻辑大小统计与失败不推进前缀 |
| `internal/storagev2/packed/packed_writer.go` | `NewPackedWriter` / `CloseAndTell` | CGO 层的攒批与关闭后大小回传 |
| `internal/storagev2/packed/packed_writer_ffi.go` | `NewFFIPackedWriter` | V3 的 FFI writer，只写数据文件不碰 manifest |
| `internal/storagev2/packed/manifest_commit.go` | `CommitManifestUpdates` / `ManifestUpdates` | 一次事务原子提交列组与统计 |
| `internal/storagecommon/column_group_splitter.go` | `ColumnGroup` / `SplitColumns` / `DefaultPolicies` | 列组拆分策略与格式填充 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：`binlog_record_writer.go`、`record_writer.go`、`manifest_commit.go` 的出处。
- [Milvus 存储架构文档](https://milvus.io/docs/architecture_overview.md)：DataNode、对象存储与 manifest 的职责划分。
- [Apache Arrow C Data Interface](https://arrow.apache.org/docs/format/CDataInterface.html)：Go 层如何把 RecordBatch 零拷贝交给 C++ writer。

## 与主核 / AI 的关系

主核 `engine/db/` 把一批 tuple 写进共享缓冲池再刷脏页，Milvus 把同一职责拆成"列组拆分 → Arrow RecordBatch 攒批 → 数据文件先行 → manifest 原子提交"。对照这一页，六条工程启示：

1. **固定开销要靠攒批摊薄，而不是靠更聪明的编码。** 让 agent 设计批量协议时，先算清每批固定成本，再决定批大小下限。

2. **把写失败的前缀推进藏进一个函数。** `v3BatchStats.writeBatch` 成功才加行数与字节，让 agent 实现批处理时避免"统计先于结果"的不变量破坏。

3. **慢操作先行、原子点收口。** do-then-commit 让读端永远看不到半登记状态；让 agent 设计多文件发布时，明确唯一的提交点。

4. **失败路径要定义清楚谁清理。** Abort 只阻止元数据发布，孤立文件交给 orphan cleanup；让 agent 写失败处理时，区分"撤销发布"与"回收资源"两件事。

5. **不变量违规要 panic，瞬时故障要重试。** 主键缺失直接报错，manifest 提交按重试次数退避；让 agent 区分这两类错误再决定恢复策略。

6. **统计口径要与读端约定一致。** V3 把统计塞进 manifest 而不是独立文件；让 agent 设计统计通道时，确保读写两端对"统计在哪"只有一种理解。
