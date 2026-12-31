---
project: milvus
feature: packed-record-writer
title: 打包记录写入器
page_type: feature
schema_version: 2
refs:
  - path: ./internal/storage/binlog_record_writer.go
    symbols: [BinlogRecordWriter, packedBinlogRecordWriterBase, PackedBinlogRecordWriter, PackedManifestRecordWriter, SegmentManifestBasePath]
---

<figure class="wiki-viz" data-viz="milvus-a02-packed-record-writer" data-kind="flow-chart" data-title="Milvus 打包记录写入器：列组拆分、统计采集与 manifest 原子提交"></figure>

## 一句话职责

`BinlogRecordWriter` 把 Arrow 记录批次分列组写入 V2/V3 存储，同时收集主键、BM25、TTL、空值与有效元素统计；V3 在关闭时以一次 manifest 提交把数据和统计原子登记。

## 机制是什么

打包记录写入器面对的不是一个字段一个文件，而是“完整段”的生命周期。接口 `BinlogRecordWriter` 把 `RecordWriter` 扩展为 `GetLogs`、`GetRowNum`、`GetStatsBlobSize`、`FlushChunk`、`GetBufferUncompressed` 与 `Schema`，调用方可以在不依赖具体实现的情况下拿到列组 binlog、stats、manifest、过期分位数和资源计量。

`packedBinlogRecordWriterBase` 集中保存两类状态：输入侧的 collection/partition/segment、schema、allocator、`ColumnGroup`、storage config、buffer 参数与 writerFormat；输出侧的 `fieldBinlogs`、`statsLog`、`bm25StatsLog`、manifest、统计 blob 大小。额外的 `nullCounts`、`validElementCounts`/`validElementUnknown` 让每个列组的 binlog 记录空值与 VectorArray 有效元素数量，避免后续读取时重新扫描原始数据。

V2 `PackedBinlogRecordWriter` 持有 `packedRecordWriter`，首次写入时按字段统计调用 `storagecommon.SplitColumns`，为每个列组分配 log ID，构造路径后创建 writer。V3 `PackedManifestRecordWriter` 则通过 `SegmentManifestBasePath` 得到 `<root>/insert_log/<collection>/<partition>/<segment>`，使用 `newPackedRecordBatchWriter` 直接维护 manifest 文件。两者共享统计采集流程，但提交媒介不同。

### 为什么统计与数据一起提交

避免「数据已可见但 bloom 或 BM25 尚未登记」的半状态 —— 代价是关闭阶段要等所有 blob 写完。

### 为什么用列组而不是单文件

大字段与小字段粒度不同 —— 列组拆分让写入与压缩更灵活，代价是 manifest 与元数据更复杂。

### 为什么 stats 是 StatEntry

V3 把 stats 挂在 manifest 的 StatEntry 上而不是旧 FieldBinlog —— 数据与统计同一次提交。

### 为什么延迟初始化

空段在 Write 之前不建任何 writer —— 首个 Write 付拆组与建 writer 的代价。

### 为什么先写数据再写 stats

V2 的 finalizeBinlogs 之后才 writeStats —— 数据先落盘，统计后来。

### 为什么 V3 用 manifest 而不是独立 log

manifest 是 V3 的目录：把所有列组文件与统计一次登记 —— 一份提交就完整。

### 为什么接口要暴露 Schema

调用方要知道这批记录属于什么字段类型 —— Schema 给了结构的说明。

### 为什么资源计量放写入器

开销发生在写入侧：writtenUncompressed 就地在写时累计。

### 为什么写入时不重扫

统计写时采集，读时直接用 —— 不需要读完整段再统计。

### 为什么路径有唯一 helper

本地存储与远端 rootPath 的拼接容易错 —— 集中一处避免两边不一致。

## 怎么实现的

`Write` 每次先 `initWriters`，再读取时间戳列更新 `tsFrom`/`tsTo`，调用 `collectTTLValues`（只保留正数，null 与非正值表示“never expire”），让 `pkCollector` 与 `bm25Collector` 收集统计，最后 `collectNullCounts` 并把 Record 交给底层 writer。V2 写失败用 `merr.WrapErrStorage(err, "write record batch error")` 包装，并更新 `writtenUncompressed`。

初始化是延迟的：如果 `columnGroups` 为空，就用 `getColumnStatsFromRecord` 计算每字段平均字节数，再走默认策略拆组。V2 为每组调用 `allocator.Alloc` 取得连续 log ID，并通过 `metautil.BuildInsertLogPath` 生成路径；V3 先 `fillV3ColumnGroupFormats`，把 writerFormat 补为 paramtable 默认值，再把 `basePath` 交给 packed batch writer。路径 helper 的注释明确说明“manifest path, ChunkManager key and physical location are one string”，防止本地存储误拼远端 rootPath。

V2 `Close` 关闭底层 writer，`finalizeBinlogs` 将压缩/未压缩大小、路径、行数、时间范围、空值和有效元素统计填入 `datapb.Binlog`，随后 `writeStats` 把 PK/BM25 blob 另写成 stats log。V3 `PackedManifestRecordWriter.Close` 采用 do-then-commit：底层 `Close` 得到 `ManifestUpdates.NewFiles`，`appendV3Stats` 将 bloom/BM25 blob 写入 `_stats/...` 并追加 `StatEntry`，最后一次 `packed.CommitManifestUpdates` 登记 inserts + all stats atomically，成功后才写入 `pw.manifest`。

`SegmentManifestBasePath` 用 `metautil.JoinIDPath` 拼接三段 ID，再 `path.Join(rootPath, common.SegmentInsertLogPath, k)`；所有 flush、compaction、import 的 V3 writer 应复用它。`PackedManifestRecordWriter.GetFieldLogicalSizes` 只有在 manifest 非空时才返回，体现“未提交数据不可被当作已登记数据”的边界。

### 为什么 Read 之前不许 GetFieldLogicalSizes

未提交的数据不能被当作已登记数据 —— 这是一个硬边界。

### 为什么 writtenUncompressed 要更新

计量是资源预算的依据 —— 写入时累计未压缩字节。

### 两者共用的采集流程

collectNullCounts、collectTTLValues、pkCollector、bm25Collector 都在 base 里 —— 子类只换提交媒介。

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

## 先讲个场景

### 场景一：一个字段一个文件不够

面对的是「完整段」的生命周期 —— 接口 BinlogRecordWriter 一次给出列组 binlog、统计与 manifest。

### 场景二：V2 与 V3 的差别

V2 的 PackedBinlogRecordWriter 持有 packedRecordWriter；V3 的 PackedManifestRecordWriter 用 newPackedRecordBatchWriter 维护 manifest 文件。

### 场景三：以 manifest 为提交点

V3 关闭时一次 packed.CommitManifestUpdates 把 inserts 与全部 stats 登记 —— 原子提交。

### 场景四：延迟初始化

columnGroups 为空时在首个 Write 才算字段平均字节数并拆组 —— 空段没有准备开销。

### 场景五：读方靠统计而不是重扫

nullCounts 与 validElementCounts 写在每个列组的 binlog 里 —— 读取时不用重新扫描原始数据。

### 场景六：TTL 的正数约定

collectTTLValues 只保留正数：null 与非正值都表示 never expire —— 负数不会变成「很快过期」。

### 场景七：数据与统计同一时刻可见

V3 的 manifest 提交把 inserts 与 stats 一起登记 —— 读者不会看到只登记了一半的段。

### 场景八：空段不花成本

延迟初始化：没有写任何记录时 columnGroups 为空 —— 不分配 ID、不建 writer。

### 场景九：stats 与 manifest 一起登记

bloom 与 BM25 blob 写入 _stats/ 目录并追加 StatEntry —— 之后才整份 manifest 提交。

## 数据结构长什么样

### BinlogRecordWriter 接口

扩展 RecordWriter：GetLogs、GetRowNum、GetStatsBlobSize、FlushChunk、GetBufferUncompressed 与 Schema —— 六个方法。

### packedBinlogRecordWriterBase 的状态

输入侧：collection、partition、segment、schema、allocator、ColumnGroup、storage config、buffer 参数、writerFormat；输出侧：fieldBinlogs、statsLog、bm25StatsLog、manifest、统计 blob 大小。

### 统计字段

nullCounts、validElementCounts 与 validElementUnknown —— 每个列组记录空值与 VectorArray 有效元素数。

### 两种 writer 的结构

V2 持 packedRecordWriter；V3 持 newPackedRecordBatchWriter —— 共享统计采集流程。

### datapb.Binlog 的字段

压缩与未压缩大小、路径、行数、时间范围、空值与有效元素统计 —— finalizeBinlogs 填它。

### StatEntry 与 statsLog

V3 的 stats 作为 manifest 的 StatEntry；V2 另外写 statsLog 与 bm25StatsLog，V3 里这两个为 nil。

### maxTimestamps 与时间范围

tsFrom 与 tsTo 两个时间戳 —— 从时间戳列更新。

### fieldBinlogs 的类型

[]*datapb.FieldBinlog —— finalizeBinlogs 之后按列组填好，交给协调层。

### statsLog 与 bm25StatsLog

V2 里是单独的 log；V3 里为 nil，stats 改以 StatEntry 进 manifest —— 注释写明了 V3 stats 在 manifest 中。

### writerFormat

writerFormat 是列组格式；V3 里 fillV3ColumnGroupFormats 把默认值从 paramtable 填进来。

### 资源计量

writtenUncompressed 累计未压缩字节 —— 资源计量与统计采集并行。

### 统计 blob 大小

GetStatsBlobSize 返回统计 blob 的大小 —— 与 manifest 的 StatEntry 对得上。

### 输入与输出的划分

base 把状态分成输入侧（collection、schema、allocator、config、buffer 参数）与输出侧（fieldBinlogs、logs、manifest）—— 输入来自调用方、输出给协调层。

### Schema 的用途

Schema 是指针，来自段的结构 —— 列组的字段归属靠它判断。

### ColumnGroup 的描述

ColumnGroup 描述一组字段的集合 —— SplitColumns 的结果。

### Base 与两个子类

PackedBinlogRecordWriter 与 PackedManifestRecordWriter 都嵌 packedBinlogRecordWriterBase —— 共享统计采集。

### 记录批次的形状

Arrow 记录批次（RecordBatch 风格）按列组织 —— 写入时按列组切成多个批次。

### partitionKey 与 clusteringKey

Partition 与 Clustering 信息在输入状态里 —— 影响列组的归属与 manifest 路径。

### 过期分位数

接口能让调用方拿到过期分位数 —— TTL 统计的产物。

### 统计 blob 两类

PK 的 bloom blob 与 BM25 的 blob —— 分别由 pkCollector 与 bm25Collector 写入。

### 存储配置

storage config 决定 chunk manager 与压缩方式 —— 写入器的输入侧参数。

### buffer 参数

buffer 参数影响 batch 的大小 —— 写入吞吐的旋钮。

### manifest 字段的初值

pw.manifest 提交成功后才写 —— 之前它是空的。

### 列组信息的形状

ColumnGroup 是字段列表的分组，SplitColumns 返回它 —— base 里保存一份。

### 记录中的列

Record 里的列按 field id 排列 —— 写入时每个列组的列被取出来放进批次。

### 统计与数据的对应

每个列组的 binlog 配一份 null count 与有效元素数 —— 下标一一对应。


### 统计入口的清单

nullCounts、validElementCounts、validElementUnknown、tsFrom、tsTo —— 写入时一口气采集。

### writerFormat 的取值来源

V2 由构造决定；V3 由 fillV3ColumnGroupFormats 从 paramtable 补默认值 —— 两种来源。


### 为什么 base 集中保存

两个子类的状态几乎相同：集中放在 packedBinlogRecordWriterBase —— 子类只多一个具体 writer。


### 统计字段的用处

空值数与有效元素数都写到 binlog 上 —— 下游归并、召回时不必再扫一遍数据。


### 结构小结

base 的两类状态、两个子类的提交媒介、一套统计 —— 这就是打包写入器的骨架。

## 一次操作里数据怎么变

### 一次 Write

先 initWriters，再读时间戳列更新 tsFrom/tsTo，调 collectTTLValues（只保留正数，null 与非正值表示 never expire），让 pkCollector 与 bm25Collector 收集统计，最后 collectNullCounts 并把 Record 交给底层 writer。

### 一次 initWriters

用 getColumnStatsFromRecord 算每字段平均字节数并按默认策略 SplitColumns 拆组；V2 为每组 allocator.Alloc 取连续 log ID，用 metautil.BuildInsertLogPath 生成路径；V3 先 fillV3ColumnGroupFormats 补默认值再交给 packed batch writer。

### 一次 V2 Close

关闭底层 writer → finalizeBinlogs 填 datapb.Binlog → writeStats 把 PK/BM25 blob 另写 stats log。

### 一次 V3 Close 的 do-then-commit

底层 Close 得 ManifestUpdates.NewFiles → appendV3Stats 写 _stats/... 并追加 StatEntry → 一次 packed.CommitManifestUpdates 登记 inserts 与全部 stats，成功后才写 pw.manifest。

### 一次 SegmentManifestBasePath

用 metautil.JoinIDPath 拼三段 ID，再 path.Join(rootPath, common.SegmentInsertLogPath, k) —— 注释强调 manifest path、ChunkManager key 与物理位置是同一个字符串。

### 一次 GetFieldLogicalSizes

只有 manifest 非空时才返回 —— 未提交的数据不能被当作已登记数据。

### 一次 collectNullCounts

逐列统计空值数并写进 nullCounts —— 每个列组自己的。

### 一次 getColumnStatsFromRecord

算每字段平均字节数，按默认策略拆组 —— 大字段与小字段有不同粒度。

### 一次 allocator.Alloc

V2 为每组取连续 log ID，动次打次 —— 一次 Alloc 拿到 n 个连续 ID。

### 一次 FlushChunk

接口方法：把当前 chunk 刷出 —— 由调用方按需触发。

### 一次 PkCollector

pkCollector 收集主键统计（bloom 等）—— 之后写进 stats blob。

### 一次写失败

V2 写失败用 merr.WrapErrStorage 包装成 write record batch error —— 并更新 writtenUncompressed。

### 一次 close 的统计

appendV3Stats 写 _stats 目录并把 StatEntry 追加进 manifest 更新 —— 再去 Commit。

### 一次 CommitManifestUpdates 的成功

成功后才把结果写进 pw.manifest —— 失败时 manifest 仍不非空。

### 一次 tsFrom 与 tsTo

读取时间戳列更新两个边界 —— 描述事件里的时间范围就来自它们。

### 一次 collectTTLValues 的输出

正数 TTL 被收集 —— 其余当作 never expire。

### 一次 Flush 与 Close 的分工

FlushChunk 刷当前 chunk；Close 才收尾统计与提交 —— 两件事。

### 一次 GetBufferUncompressed

接口方法给出未压缩的 buffer —— 资源计量用。

### 一次 fillV3ColumnGroupFormats

V3 先补列组格式的默认值 —— 再交 basePath 给 packed batch writer。

### 一次 appendV3Stats

把 bloom 与 BM25 blob 写到 _stats/... 并在 manifest 更新里追加 StatEntry。

### 一次 pw.manifest 的确认

CommitManifestUpdates 成功之后才把它赋给 pw.manifest —— 失败就没有。

### 一次写入的数据流

Record → 拆列组 → 各 writer 写批次 → 收集统计 → 完成时 finalize。

### 一次空值计数收集

collectNullCounts 遍历列取 null 数 —— 每个列组自己的计数。

### 一次 V2 路径准备

metautil.BuildInsertLogPath 生成路径并调 allocator.Alloc 取 ID —— 一个列组一份。


### 一次 V3 提交的收尾

写完才更新 manifest，pw.manifest 在成功之后非空。

## 边界与常见误解

- 文件数与列组：每个列组一份 binlog —— 列组拆得越细，文件越多。
- 「V2 与 V3 的 stats 在同一个地方」：V3 的 stats 在 manifest；V2 写 statsLog 与 bm25StatsLog，V3 里它们为 nil。
- 「未提交也能读字段大小」：GetFieldLogicalSizes 只在 manifest 非空时返回。
- 「TTL 是 0 就是永不过期」：null 与非正值都表示 never expire —— 正数才是有效 TTL。
- 「列组是每字段一个」：按字段平均字节数与默认策略 SplitColumns 拆组 —— 可能是多字段一组。
- 「V3 先写 manifest 后写数据」：do-then-commit：先底层 Close 得文件，再统计，最后原子提交。
- 「写入失败没关系」：V2 用 merr.WrapErrStorage(err, write record batch error) 包装并更新 writtenUncompressed —— 错误要往上返。
- 「路径随便拼」：SegmentManifestBasePath 是唯一 helper，注释说 manifest path、ChunkManager key 与物理位置必须相同 —— 否则本地与远端会错位。
- 「延迟初始化没有代价」：首个 Write 承担拆组、分配 ID 与创建远端 writer 的长尾。
- 「空值与有效元素数是读时算」：写入时就采集，避免读取时重扫原始数据。

- V2 的 stats 另写：writeStats 把 PK 与 BM25 的 blob 写成 stats log —— 与数据分开落盘。
- manifest 与 ChunkManager：manifest path、ChunkManager key 与物理位置是同一个字符串 —— 别自己拼路径。

- 不是所有 flush 都走 V3：V2 与 V3 是两个实现，调用方按格式选择。
- manifest update 是拿到的：ManifestUpdates.NewFiles 来自底层 Close —— 不是自己构造。

- 三个 ID 的拼接：collection、partition、segment 三段 ID 用 metautil.JoinIDPath 连起来 —— 路径就位。
- v2 的 fieldBinlogs 与 v3 的 manifest：V2 的结果是 fieldBinlogs 数组，V3 的结果是 manifest —— 闭包之后才知道。
