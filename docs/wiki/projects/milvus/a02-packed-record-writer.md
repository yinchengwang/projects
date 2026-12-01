---
project: milvus
feature: packed-record-writer
title: 打包记录写入器
page_type: feature
schema_version: 1
refs:
  - path: ./internal/storage/binlog_record_writer.go
    symbols: [BinlogRecordWriter, packedBinlogRecordWriterBase, PackedBinlogRecordWriter, PackedManifestRecordWriter, SegmentManifestBasePath]
---
## 一句话职责

`BinlogRecordWriter` 把 Arrow 记录批次分列组写入 V2/V3 存储，同时收集主键、BM25、TTL、空值与有效元素统计；V3 在关闭时以一次 manifest 提交把数据和统计原子登记。

## 机制是什么

打包记录写入器面对的不是一个字段一个文件，而是“完整段”的生命周期。接口 `BinlogRecordWriter` 把 `RecordWriter` 扩展为 `GetLogs`、`GetRowNum`、`GetStatsBlobSize`、`FlushChunk`、`GetBufferUncompressed` 与 `Schema`，调用方可以在不依赖具体实现的情况下拿到列组 binlog、stats、manifest、过期分位数和资源计量。

`packedBinlogRecordWriterBase` 集中保存两类状态：输入侧的 collection/partition/segment、schema、allocator、`ColumnGroup`、storage config、buffer 参数与 writerFormat；输出侧的 `fieldBinlogs`、`statsLog`、`bm25StatsLog`、manifest、统计 blob 大小。额外的 `nullCounts`、`validElementCounts`/`validElementUnknown` 让每个列组的 binlog 记录空值与 VectorArray 有效元素数量，避免后续读取时重新扫描原始数据。

V2 `PackedBinlogRecordWriter` 持有 `packedRecordWriter`，首次写入时按字段统计调用 `storagecommon.SplitColumns`，为每个列组分配 log ID，构造路径后创建 writer。V3 `PackedManifestRecordWriter` 则通过 `SegmentManifestBasePath` 得到 `<root>/insert_log/<collection>/<partition>/<segment>`，使用 `newPackedRecordBatchWriter` 直接维护 manifest 文件。两者共享统计采集流程，但提交媒介不同。

## 怎么实现的

`Write` 每次先 `initWriters`，再读取时间戳列更新 `tsFrom`/`tsTo`，调用 `collectTTLValues`（只保留正数，null 与非正值表示“never expire”），让 `pkCollector` 与 `bm25Collector` 收集统计，最后 `collectNullCounts` 并把 Record 交给底层 writer。V2 写失败用 `merr.WrapErrStorage(err, "write record batch error")` 包装，并更新 `writtenUncompressed`。

初始化是延迟的：如果 `columnGroups` 为空，就用 `getColumnStatsFromRecord` 计算每字段平均字节数，再走默认策略拆组。V2 为每组调用 `allocator.Alloc` 取得连续 log ID，并通过 `metautil.BuildInsertLogPath` 生成路径；V3 先 `fillV3ColumnGroupFormats`，把 writerFormat 补为 paramtable 默认值，再把 `basePath` 交给 packed batch writer。路径 helper 的注释明确说明“manifest path, ChunkManager key and physical location are one string”，防止本地存储误拼远端 rootPath。

V2 `Close` 关闭底层 writer，`finalizeBinlogs` 将压缩/未压缩大小、路径、行数、时间范围、空值和有效元素统计填入 `datapb.Binlog`，随后 `writeStats` 把 PK/BM25 blob 另写成 stats log。V3 `PackedManifestRecordWriter.Close` 采用 do-then-commit：底层 `Close` 得到 `ManifestUpdates.NewFiles`，`appendV3Stats` 将 bloom/BM25 blob 写入 `_stats/...` 并追加 `StatEntry`，最后一次 `packed.CommitManifestUpdates` 登记 inserts + all stats atomically，成功后才写入 `pw.manifest`。

`SegmentManifestBasePath` 用 `metautil.JoinIDPath` 拼接三段 ID，再 `path.Join(rootPath, common.SegmentInsertLogPath, k)`；所有 flush、compaction、import 的 V3 writer 应复用它。`PackedManifestRecordWriter.GetFieldLogicalSizes` 只有在 manifest 非空时才返回，体现“未提交数据不可被当作已登记数据”的边界。

## 关键取舍

**源码事实：** `internal/storage/binlog_record_writer.go`（904 行）中，`BinlogRecordWriter` 注释说明 V3 stats 在 manifest 中而 `statsLog/bm25StatsLog` 为 nil；`collectTTLValues` 明确写着“Null and non-positive values mean never expire”；`PackedManifestRecordWriter.Close` 注释为“single packed.CommitManifestUpdates that registers inserts + all stats atomically”；`SegmentManifestBasePath` 注释强调 key、manifest path 与物理位置必须相同。

**架构推论：**

- 列组按统计拆分，使大字段和小字段有不同写入粒度，代价是 manifest 与列组元数据更复杂。
- 统计与数据一起提交，避免“数据已可见但 bloom/BM25 尚未登记”的半状态；代价是关闭阶段必须等待所有 blob 写完。
- V3 把 stats 作为 manifest `StatEntry` 而非旧 FieldBinlog，向后兼容需要调用方理解两套返回语义。
- 延迟初始化减少空段开销，但首个 Write 承担拆组、分配 ID 与创建远端 writer 的长尾。

而有一处主核明显更强：`engine/db/` 的 WAL + catalog 能把事务提交、可见性和锁等待统一纳入 MVCC；这里的 manifest 原子提交只覆盖 packed 文件集合，无法像 `pg_locks` 一样解释跨组件等待。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/storage/binlog_record_writer.go` | `BinlogRecordWriter` | 统一记录写入与统计接口 |
| `internal/storage/binlog_record_writer.go` | `packedBinlogRecordWriterBase` | 保存列组、统计与输出状态 |
| `internal/storage/binlog_record_writer.go` | `PackedBinlogRecordWriter` | V2 列组 binlog 写入 |
| `internal/storage/binlog_record_writer.go` | `PackedManifestRecordWriter` | V3 manifest + stats 原子提交 |
| `internal/storage/binlog_record_writer.go` | `SegmentManifestBasePath` | 生成段 manifest 基准路径 |

## 参考

- [Milvus binlog record writer 源码](https://github.com/milvus-io/milvus/blob/master/internal/storage/binlog_record_writer.go)
- [Milvus storage v2 packed 源码](https://github.com/milvus-io/milvus/tree/master/internal/storagev2/packed)
- [Milvus 存储架构文档](https://milvus.io/docs/storage.md)

## 与主核 / AI 的关系

打包记录写入器与 `engine/db/` 的 heap page、WAL 组提交和 TOAST 有直接类比：列组是按访问模式组织的页簇，`writtenUncompressed`/`LogSize` 对应页的逻辑与物理大小，V3 的 `CommitManifestUpdates` 对应“数据页 + WAL/目录元数据同一提交”。不同点是主核 MVCC 能按事务快照决定可见性，manifest 只描述文件集合与统计。

`SegmentManifestBasePath` 体现主核 catalog 的“逻辑对象到物理文件”映射；一旦 rootPath 规则不一致，读写就像 PostgreSQL 的 relfilenode 与 catalog 脱节。统计 blob 类似索引元数据，若未在同一提交登记，查询计划会像 `EXPLAIN ANALYZE` 读到过期统计。

给 agent 的启示：

1. 将数据文件、统计和目录更新放进一个明确提交点，拒绝半完成状态。
2. 对大对象按访问列组分桶，类似 TOAST/列存页，减少无关 I/O。
3. 为物理路径提供唯一 helper，避免不同后端各自拼接导致不可读数据。
4. 在写入时顺手收集 TTL、null、有效元素等事实，避免后续 agent 重放全量数据。
5. 记录逻辑大小与压缩大小，为资源调度和 `EXPLAIN` 风格代价估算提供输入。
