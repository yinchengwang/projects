---
project: milvus
feature: clustering-compaction-relayout
title: 聚类压缩：按向量邻近把行搬到同段重排分布
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/clustering/KmeansClustering.cpp
    symbols: [KmeansClustering, Run, SampleTrainData, StreamingAssignandUpload, IsDataSkew, CentroidsToPB, CentroidIdMappingToPB, Train, Assign, GetCentroids]
  - path: internal/core/src/clustering/KmeansClustering.h
    symbols: [KmeansClustering, ClusteringResultMeta, GetClusteringResultMeta, GetRemoteCentroidsObjectPrefix]
  - path: internal/core/src/clustering/analyze_c.cpp
    symbols: [Analyze, DeleteAnalyze, GetAnalyzeResultMeta]
  - path: internal/datanode/compactor/clustering_compactor.go
    symbols: [clusteringCompactionTask, ClusterBuffer, Compact, mapping, mappingSegment, getVectorAnalyzeResult, getScalarAnalyzeResult, generatedVectorPlan, switchPolicyForVectorPlan, splitCentroids, flushLargestBuffers, flushAll, getMemoryBufferHighWatermark]
  - path: internal/datacoord/compaction/policy/clustering.go
    symbols: [ClusteringCompactionPolicy, CalculateClusteringCompactionConfig, TriggerClusteringCompactionPolicy, ClusteringSegmentsView]
---

# 聚类压缩：按向量邻近把行搬到同段重排分布

## 先讲个场景

一个装着上亿条向量的集合，数据是按写入时间落段的：同一天写进来的行挤在同一个段里，而它们在向量空间里可能彼此相距很远。用户查询时带一个目标向量，搜索要在每个段上各做一次 ANN，再把各段的 Top-k 归并——跨的段越多，要加载的索引越多、要合并的候选越多。如果能让"向量空间里相近的行"住进同一个段，那么一次搜索只要少数几个段就能覆盖大部分近邻，跨段归并的开销自然下降。

聚类压缩（Clustering Compaction）做的就是这件事。它是两阶段流程：第一阶段叫 analyze，在 C++ 侧 `KmeansClustering` 里从各段采样向量、训练出簇心，并为每一行算出它属于哪个簇，把簇心文件与"行偏移 → 簇 ID"映射文件上传对象存储；第二阶段叫 compaction，Go 侧 `clusteringCompactionTask` 下载这些结果，逐行读回输入段，按簇 ID 把行分发到对应的 `ClusterBuffer`，由 buffer 写出新的段。新旧段的差别不在行数，而在行的归属——相近的向量被搬到了同一个新段。

这里要先纠正一个容易照抄清单犯错的点：图规划里写"先粗分簇再细分子簇、聚类树"，但源码里并没有分层聚类树。`KmeansClustering.Run` 是一次单层 kmeans：`SampleTrainData` 采样、`Train` 训练、`Assign` 分配、`GetCentroids` 取簇心，全程一个扁平的簇集合。真正在"分层"的是下游的桶映射：`splitCentroids` 把 N 个簇轮转分配到若干个 `ClusterBuffer`，`switchPolicyForVectorPlan` 用内存预算决定桶数。这一页按源码的真实结构讲，不编造不存在的聚类树。

## 一句话职责

DataCoord 按分区统计与新增数据量触发 `ClusteringCompaction`，C++ `KmeansClustering` 训练单层 kmeans 产出簇心与逐行的簇 ID 映射，Go 侧 `clusteringCompactionTask` 按映射把每行分发到对应 `ClusterBuffer`，在内存水位约束下刷写成新段并上传分区统计——让向量空间相近的行物理上同居一段。

## 机制是什么

### 它解决什么

**第一，把"按时间分布"改成"按向量邻近分布"。** 输入段的划分依据是写入时间，输出段的划分依据是簇归属。每行通过 analyze 产出的 `offset → centroid id` 映射找到目标簇，再由 `offsetToBufferFunc` 找到承载该簇的 `ClusterBuffer`。相近向量落进同一个 buffer，也就落进同一个输出段。搜索时因此少跨段。

**第二，把聚类训练与数据搬迁解耦成两阶段。** analyze 只读样本、训练簇心、写映射文件，不改动任何段；compaction 只读映射、搬运行、写新段。两阶段之间用对象存储上的 `centroids` 与 `offset_mapping` 文件衔接。这样做的好处是训练可以独立失败重试（`ClusterSkip`），不会留下半搬完的段；DataCoord 也能在 analyze 完成后再决定要不要继续 compaction。

**第三，用内存水位约束搬运过程。** 聚类压缩要同时开多个 `ClusterBuffer`（每个持有一个 `MultiSegmentWriter` 和一个 `RecordBuilder`）。`getMemoryLimit` 用机器内存乘 `ClusteringCompactionMemoryBufferRatio` 算出上限，`getMemoryBufferHighWatermark` 取 70%，`getMemoryBufferLowWatermark` 取 30%。`mappingSegment` 每写 100 行检查一次总缓冲字节，超过高水位就 `flushLargestBuffers` 把最大的几个 buffer 刷到对象存储，直到回落到低水位。这是典型的"高水位触发、低水位停止"的滞回控制，避免反复抖动。

<figure class="wiki-viz" data-viz="milvus-clustering-tree" data-kind="tree-ops" data-title="KmeansClustering 从采样到簇心映射的分层路径"></figure>

### 它不解决什么

- **不构建分层聚类树**。源码是单层 kmeans（`ClusterFactory::Create<KMEANS_CLUSTER>`），只有一次 `Train` 与一次 `Assign`，没有粗分簇→细分子簇的多级结构。
- **不使用标量量化或 IVF 索引**。聚类压缩只是重排行的物理位置，不建 PQ/BinaryIVF 索引；那是索引构建路径的事。
- **不保证每段只装一个簇**。`splitCentroids` 按 `i % num` 把簇轮转分配到 `bufferNum` 个桶，一个桶通常承载多个簇；桶数由内存预算与簇数共同决定。
- **不在数据倾斜时硬做**。`IsDataSkew` 发现最小簇过小、最大簇过大或最大簇字节超限时抛 `ClusterSkip`，整次 analyze 被跳过。
- **不处理外部集合**。`ClusteringCompactionPolicy` 与提交路径都跳过 `IsExternal()` 集合；analyze 的 C++ 注释也写明只跑在 native 集合上。

### 上下游是谁

- **上游**：DataCoord 的 `ClusteringCompactionPolicy` 按分区统计版本、新数据大小阈值与最小/最大间隔判定触发，生成带 `AnalyzeTaskID`、`ClusteringKeyField` 与预分配段 ID 的计划。
- **analyze 侧**：CGO 入口 `Analyze` 解析 `AnalyzeInfo`，检查字段类型必须是 `VECTOR_FLOAT`，构造 `KmeansClustering` 并 `Run<float>`；结果经 `GetAnalyzeResultMeta` 暴露给 Go。
- **下游**：`uploadPartitionStats` 上传 `PartitionStatsSnapshot`，供后续分区键感知的搜索使用；输出段经 `CompactionPlanResult` 回报 DataCoord。

## 数据结构长什么样

### KmeansClustering 与它的结果元数据

`KmeansClustering` 是 C++ 类，构造时拿 `FileManagerContext`，`Run<T>` 接受序列化的 `AnalyzeInfo`。`ClusteringResultMeta` 有三个字段：`centroid_path` / `centroid_file_size` 是簇心文件的位置与大小，`id_mappings` 是"每段路径 → 文件大小"的无序映射。`GetClusteringResultMeta` 返回常引用而非拷贝——头文件注释明确说明这是 load-bearing 的：CGO 边界把 `std::string` 成员的裸指针交给 Go，按值返回会让指针指向已析构的局部副本。`GetRemoteCentroidsObjectPrefix` 用 buildID / indexVersion / collectionID / partitionID / fieldID 拼出簇心对象前缀，`GetRemoteCentroidIdMappingObjectPrefix(segmentID)` 再多拼一层段 ID。

### ClusteringResultMeta 的三份产物

analyze 的输出不是一份，而是三份。第一份是簇心文件（`CENTROIDS_NAME`），序列化 `ClusteringCentroidsStats`，记录每个簇的中心向量。第二份是每个段的 `offset_mapping` 文件（`OFFSET_MAPPING_NAME`），序列化 `ClusteringCentroidIdMappingStats`，记录该段每一行的簇 ID 与各簇行数。第三份是结果元数据本身（`id_mappings` 的路径/大小表），让 Go 侧知道该下载哪些文件。三份都通过 `AddClusteringResultFiles` 上传到对象存储，路径由上面两个 prefix 函数决定。

### ClusterBuffer：一个簇桶的写入状态

`ClusterBuffer` 持有 `id int`、`writer *MultiSegmentWriter`、`builder *storage.RecordBuilder`、`appendErr error`、`closed bool` 与 `clusteringKeyFieldStats *storage.FieldStats`。每个 buffer 对应一个输出桶：行通过 `WriteRecord(r, row)` 追加进 builder，攒够时 `writeRecord` / `FlushChunk` 把 builder 里的行交给 `MultiSegmentWriter` 写出。因为 `MultiSegmentWriter` 本身会按目标大小切段，一个 buffer 可以产出多个输出段——`GetCompactionSegments()` 把它们一次性收走。buffer 是每个 worker 独占的，这也是 `ClusteringCompactionTask` 不需要给 writer 加锁的原因。

### 两类聚类键的分发函数

`clusteringCompactionTask` 用两个函数把行路由到 buffer。标量聚类键时是 `keyToBufferFunc(key interface{}) *ClusterBuffer`：analyze 阶段 `scalarAnalyze` 统计各标量值频次，`splitClusterByScalarValue` 把值分桶，`keyToBufferFunc` 用 map 查 buffer，nil 值走单独的 `nullBuffer`。向量聚类键时是 `offsetToBufferFunc(offset int64, idMapping []uint32) *ClusterBuffer`：按行在段内的偏移查 analyze 产出的簇 ID，再由 `splitCentroids` 的 `groupIndex` 找到承载该簇的 buffer。两个函数二选一，由 `isVectorClusteringKey` 决定。

### 分区统计快照

`mapping` 收尾时为每个输出段构造 `storage.SegmentStats`：`FieldStats` 用 buffer 的 `clusteringKeyFieldStats.Clone()`，`NumRows` 取段的 `NumOfRows`，装进 `PartitionStatsSnapshot.SegmentStats` 映射。这份快照由 `uploadPartitionStats` 上传，记录"哪个段含哪些聚类值"，是分区键感知查询的基础。它和输出段一起构成聚类压缩的完整产物——前者描述数据在哪，后者描述数据本身。

### 簇心与映射的 proto 形态

`ClusteringCentroidsStats` 与 `ClusteringCentroidIdMappingStats` 是 analyze 与 compaction 之间的线协议。前者持有一组 `VectorField`，每个是簇心向量；后者持有该段的簇 ID 序列与 `num_in_centroid`（每簇行数）。Go 侧 `getVectorAnalyzeResult` 下载这两个 proto 的反序列化结果：簇心用来构造 buffer 的 `FieldStats`（这样每个输出段的统计里带着它承载的簇心），offset mapping 用来把行偏移翻译成簇 ID。`CentroidIdMappingToPB` 把训练返回的扁平 `uint32_t*` 按段切开时，同时累计每簇行数——这正是 `IsDataSkew` 判断倾斜用的 `num_vectors_each_centroid` 的来源。理解这条数据流，就能明白为什么倾斜判定必须在上传前、`StreamingAssignandUpload` 内部完成：一旦上传了，后面 compaction 就会基于倾斜的映射搬出大小失控的段，而撤销成本极高。

<figure class="wiki-viz" data-viz="milvus-clustering-matrix" data-kind="matrix-grid" data-title="簇与目标缓冲区容量的配比格"></figure>

## 怎么实现的

### 第一步：DataCoord 判定是否触发聚类压缩

`TriggerClusteringCompactionPolicy` 先看当前分区统计版本。版本为 0（从未做过聚类压缩）时，累加所有段的字节，超过 `ClusteringCompactionNewDataSizeThreshold` 就触发，否则跳过。版本非 0 时先取统计的提交时间：距上次不足 `ClusteringCompactionMinInterval` 就跳过，超过 `ClusteringCompactionMaxInterval` 就直接触发（长期没做，数据已足够碎）。处于中间区间时，按"段 ID 是否在统计的 `SegmentIDs` 里"分成已压缩与未压缩两组，未压缩字节超过阈值才触发。`ClusteringCompactionPolicy.Trigger` 还额外检查所有段都是 L2、集合不是 external、没有正在进行的聚类压缩任务，避免重复调度。

### 第二步：计划生成时定行数上限与预分配 ID

`SubmitClusteringViewToScheduler` 用 `policy.GetExpectedSegmentSize` 取期望段大小，`CalculateClusteringCompactionConfig` 算三个量：`totalRows` 是输入总行数；`segmentRows` 由 `estimateRowsBySegmentSize` 用"总字节 / 总行数"反推每段能装多少行，再受全局 `maxRows` 上限约束；`maxSegmentRows = segmentRows × ClusteringCompactionMaxSegmentSizeRatio`，`preferSegmentRows = segmentRows × ClusteringCompactionPreferSegmentSizeRatio`。计划里带上 `AnalyzeTaskID`、`ClusteringKeyField`、`InputSegments`、`PreAllocatedSegmentIDs` 与 `MaxSize`。这些行数参数让下游 writer 与规划器对"段满"的判断一致。

### 第三步：CGO 入口 Analyze 的参数校验

C++ 侧 `Analyze(CAnalyze*, serialized_analyze_info, len, plugin_context)` 先把字节反序列成 `AnalyzeInfo`，从里头取字段类型与 field ID。它检查 `field_type != DataType::VECTOR_FLOAT` 就抛 `DataTypeInvalid`——当前聚类训练只支持浮点向量，标量聚类键是在 Go 侧单独处理的，不走这条 CGO 路径。接着构造 `FieldDataMeta` 与 `IndexMeta`（buildID、version、collection、partition、field），建 chunk manager 与 Arrow filesystem，装进 `FileManagerContext`。注释特别说明要无条件设置 Loon FFI 属性，因为 manifest 读取路径依赖它，而 V1 段根本不读这些属性——无条件设置比逐段判断 manifest 更省事也更可靠。

### 第四步：Run 的采样与训练准备

`KmeansClustering.Run<float>` 从 `AnalyzeInfo` 里取 insert files、manifest paths、num_rows、num_clusters、train_size、dim、min/max cluster ratio 与 max cluster size，逐项断言合法性（簇数、训练量、ratio 范围都必须为正或落在区间内）。它用 `ClusterFactory::Instance().Create<T>(KMEANS_CLUSTER)` 建聚类对象，失败时按错误类型抛 `ClusterSkip` 或 `KnowhereError`。`train_num = train_size / sizeof(T) / dim` 是训练样本数：当训练样本不小于数据总量时，改成全量训练并把 `random_sample` 置 false、`trained_segments_num` 设为全部段数——这样后续 assign 阶段不必重读，直接用训练时算好的映射。

### 第五步：SampleTrainData 的抽样

`SampleTrainData` 把各段数据填进预分配的 `uint8_t` 缓冲，直到达到 `train_size_final` 预算。`random_sample` 为真时随机挑段和行，为假时顺序读完所有段。V3 段走 `FetchSegmentViaManifest`（按 manifest 读整段），V1 段走 `FetchDataFiles`（按 insert log 列表读）。源码注释说明了一个重要细节：训练阶段按段顺序采样时，training id mapping 能按顺序映射回段（`trained_segments_num = all`，assign 阶段不再重读）；而随机采样时训练映射被丢弃（`trained_segments_num = 0`），`StreamingAssignandUpload` 会重读每个段重新 assign。这是"省一次读"与"随机抽样"之间的权衡。

### 第六步：Train、GetCentroids 与结果转换

采样的缓冲经 `GenDataset(train_num, dim, buf.release())` 变成 knowhere dataset，`cluster_node.Train(*dataset, train_conf)` 执行一次单层 kmeans，训完立刻 `dataset.reset()` 释放训练数据——这一步内存峰值控制很关键，几 GB 的训练缓冲训完即丢。训练返回的 tensor 是"每行的簇 ID"（`uint32_t*`），`GetCentroids` 返回簇心向量。`CentroidsToPB` 把簇心转成 `ClusteringCentroidsStats`，`CentroidIdMappingToPB` 把扁平的簇 ID 数组按段切成多条 `ClusteringCentroidIdMappingStats`，并记录每簇行数 `num_in_centroid`。

### 第七步：IsDataSkew 的倾斜门禁

`StreamingAssignandUpload` 在上传前先累计每个簇的行数，然后调 `IsDataSkew`。它把各簇行数排序，算平均值：最小簇 ≤ `min_cluster_ratio × avg` 判为过小，最大簇 ≥ `max_cluster_ratio × avg` 判为过大，最大簇字节 ≥ `max_cluster_size` 判为超容。任一命中就抛 `ErrorCode::ClusterSkip`，整次聚类被跳过、什么都没上传。这个门禁很重要：如果簇分布极度倾斜，搬运后的段大小会失控，聚类重排反而制造新的碎片——宁可不做，也不做坏。

### 第八步：StreamingAssignandUpload 的分配与上传

对于训练时已算出映射的段（`i < trained_segments_num`），直接上传训练得到的 `id_mapping_pb`；对于没参与训练的段，重新下载该段数据到缓冲，`cluster_node.Assign(*dataset)` 用训练好的簇心给每行分配簇 ID，再用 `CentroidIdMappingToPB` 转成段级映射并上传。所有段的 `num_vectors_each_centroid` 累加后交给 `IsDataSkew`。簇心文件与所有映射文件上传完成后设置 `is_runned_ = true`。`GetAnalyzeResultMeta` 把结果里的路径与大小暴露给 Go 侧——注意它返回引用，指针生命周期绑定到 C++ 对象，Go 侧必须持有对象到 `DeleteAnalyze` 为止。

### 第九步：clusteringCompactionTask 的初始化

Go 侧 `NewClusteringCompactionTask` 构造任务，`init` 从计划 schema 找主键字段与聚类键字段（缺任一个都报 `ServiceInternal`，因为这是计划的内部契约），收集 BM25 输出字段，设置 `ttlFieldID`、`currentTime = time.Now()`、`isVectorClusteringKey = typeutil.IsVectorType(...)`。`memoryLimit = getMemoryLimit()` 用机器内存乘比例，`bufferSize = compactionParams.BinLogMaxSize` 兼作读写缓冲大小，`mappingPool` 与 `flushPool` 两个 worker 池用 `ClusteringCompactionWorkerPoolSize`（下限 1）创建。这两个池把"分行到 buffer"与"刷 buffer 到文件"分开并行，互不阻塞。

### 第十步：Compact 的主流程编排

`Compact` 起 span `clusteringCompaction-<planID>`，依次做五件事：`init` 校验与初始化；`initLOBCompactionContext` 处理 TEXT 列；`CheckCtxValid` 拒绝已取消任务；`DecompressCompactionBinlogsWithRootPath` 解压输入 binlog；按聚类键类型走 `getVectorAnalyzeResult` 或 `getScalarAnalyzeResult` 拿到 buffer 分配方案。然后 `mapping` 把输入段逐行搬进 buffer 并刷写成输出段，`uploadPartitionStats` 上传统计，最后装 `CompactionPlanResult`。`defer t.cleanUp(ctx)` 保证退出时释放共享 buffer。整条链路的错误层层上抛，不会留下"搬了一半"的输出段登记。

### 第十一步：向量聚类键的桶规划

`getVectorAnalyzeResult` 按 `AnalyzeResultPath` 拼出簇心文件路径（`common.Centroids`）与每个段的 offset mapping 路径（`common.OffsetMapping`），下载并反序列化成 `ClusteringCentroidsStats` 与段级映射表，存进 `segmentIDOffsetMapping`。`switchPolicyForVectorPlan` 决定开多少个桶：`bufferNum = len(centroids)`，但若 `memoryLimit / expectedBinlogSize` 更小，就用内存算出的数——每个桶至少要留一个 binlog 的内存预算。`generatedVectorPlan` 调 `splitCentroids(centroidsOffset, bufferNum)` 用 `i % num` 把簇轮转分配到桶，为每个桶建 `FieldStats`（写入它承载的簇心）、`newBucketWriter` 与 `ClusterBuffer`，并设置 `offsetToBufferFunc` 用 `groupIndex[centroidID]` 找到目标 buffer。

### 第十二步：标量聚类键的桶规划

标量路径 `getScalarAnalyzeResult` 调 `scalarAnalyze` 扫描所有段、统计每个标量值的出现次数，再 `splitClusterByScalarValue` 把值分成若干桶（含 null 单独一桶）。每个桶建 `FieldStats`（从标量值生成统计）、writer 与 buffer，`keyToBufferFunc` 用 map 把标量值映射到 buffer，nil 走 `nullBuffer`。源码留了一条 TODO：值太多时 map 会很大，未来应按范围选 buffer。这条 TODO 说明标量分桶目前是精确映射，尚未做区间化压缩——是一个明确的可扩展点，而不是已经实现的机制。

### 第十三步：mapping 的并行搬运

`mapping` 对每个输入段提交一个 future 调 `mappingSegment`，用 `conc.BlockOnAll` 等全部完成；任一 worker 失败就 `cancel(err)`，收尾时用 `context.Cause(ctx)` 保留第一个触发取消的错误，而不是被兄弟 worker 的 `context.Canceled` 覆盖。全部搬运完成后 `flushAll` 把剩余 buffer 刷干净，再遍历 `clusterBuffers` 收 `GetCompactionSegments()`，为每个输出段构造 `SegmentStats`（`FieldStats` 用 buffer 的统计 Clone，`NumRows` 取段行数），汇总成 `PartitionStatsSnapshot`。整段代码里"失败保留首个原因"的细节，是大规模并行任务里很值得借鉴的错误处理。

### 第十四步：mappingSegment 的逐行分发与水位刷写

`mappingSegment` 为每个段收集删除表、建 `EntityFilter`，下载该段的 offset mapping（向量键时），建 reader + materializer + 时间戳覆盖包装。逐行循环里先 `entityFilter.Filtered(pk, ts, expireTs)` 跳过删除/过期行，再按聚类键类型找 buffer：向量键用 `offsetToBufferFunc(offset, mappingStats.GetCentroidIdMapping())`，标量键用 `keyToBufferFunc(key)`。`clusterBuffer.WriteRecord(r, row)` 把行写进 buffer，`writtenRowNum` 累加。每 100 行检查一次 `getBufferTotalUsedMemorySize()`，超过 `getMemoryBufferHighWatermark()` 就 `flushLargestBuffers`。`flushLargestBuffers` 按 buffer 已用字节降序排序，逐个提交 flush future，直到总字节降到 `getMemoryBufferLowWatermark()` 以下。高水位 70%、低水位 30% 的滞回区间，避免在每个 100 行检查点反复触发刷写。

<figure class="wiki-viz" data-viz="milvus-clustering-curve" data-kind="curve-plot" data-title="桶数增加时单桶承载簇数的下降曲线"></figure>

## 一次操作里数据怎么变

看一个最小实例：一个集合有一个分区、6 个输入段共 600 万行，向量维度 768，聚类键是其中的浮点向量字段，`num_clusters = 100`。

| 步 | 动作 | 数据形态 | 说明 |
|---|---|---|---|
| 0 | 触发判定 | 未压缩段字节 > 新数据阈值 | `TriggerClusteringCompactionPolicy` |
| 1 | 计划生成 | `AnalyzeTaskID` + 预分配段 ID | `CalculateClusteringCompactionConfig` 算行数上限 |
| 2 | CGO Analyze | `AnalyzeInfo` 反序列化，校验 VECTOR_FLOAT | `analyze_c.cpp#Analyze` |
| 3 | 采样 | `train_size_final` 字节缓冲 | `SampleTrainData`，全量或随机 |
| 4 | 训练 | 100 个簇心 + 每行簇 ID | `Train` / `GetCentroids` |
| 5 | 倾斜门禁 | 各簇行数分布检查 | `IsDataSkew` 通过才继续 |
| 6 | 上传结果 | centroids + 6 份 offset mapping | `StreamingAssignandUpload` |
| 7 | Go 初始化 | `memoryLimit`，N 个 worker | `clusteringCompactionTask.init` |
| 8 | 桶规划 | 100 簇轮转分配到 8 个 buffer | `switchPolicyForVectorPlan` + `splitCentroids` |
| 9 | 逐行搬运 | 每行按簇 ID 进 buffer | `offsetToBufferFunc` + `WriteRecord` |
| 10 | 水位刷写 | 超 70% 刷最大 buffer，降到 30% | `flushLargestBuffers` |
| 11 | 收尾 | 输出段 + 分区统计快照 | `mapping` + `uploadPartitionStats` |

两个观察点。第一，输入 6 段变成输出若干段，输出段的划分依据是簇而非输入段：同一簇的行可能来自 6 个不同输入段，搬进同一个 buffer 后写进同一个新段。第二，analyze 阶段不改动任何输入段，它只产出簇心与映射文件；如果 `IsDataSkew` 判定倾斜，整次聚类在上传前就停住，输入段毫发无损——这是"分析失败不伤数据"的设计。

再看桶数的影响。假设内存预算只够开 8 个 buffer，100 个簇按 `i % 8` 轮转分配，每个 buffer 承载约 12–13 个簇。若把预算提到 20 个 buffer，每桶只装 5 个簇，段内向量更聚焦，但 20 个 `MultiSegmentWriter` 同时开、内存压力更大。`switchPolicyForVectorPlan` 用 `memoryLimit / expectedBinlogSize` 给这个数字设了硬上限——桶数不是越多越好，曲线在工作点之后边际收益递减而内存成本线性上升。清单里"聚类数增加时搜索跨段率下降"的说法应理解为架构推论：源码里没有这个曲线函数，真实可控的是桶数与每桶簇数的配比。

把刷写节奏也放进这个例子：每写 100 行检查一次总缓冲字节，假设 8 个 buffer 都攒到接近 `expectedBinlogSize`，总字节越过 70% 高水位，`flushLargestBuffers` 按各 buffer 已用字节降序提交 flush future，先刷最大的那个，直到总字节回落到 30% 低水位才停。刷出去的字节经 `MultiSegmentWriter` 的 binlog writer 上传，buffer 内部 builder 清空后继续接收后续行。这意味着同一个 buffer 的字节会被分批写成多个 binlog 组，最终 `GetCompactionSegments()` 把它们作为多个输出段一起返回——一个簇桶对应多个物理段是常态，而不是异常。

## 关键取舍

**源码事实：** `KmeansClustering.Run` 只调一次 `cluster_node.Train` 与 `GetCentroids`，没有分层聚类；`IsDataSkew` 用 min/max cluster ratio 与 max cluster size 三个阈值判倾斜并抛 `ClusterSkip`；`splitCentroids` 用 `i % num` 把簇轮转分配到 buffer；`switchPolicyForVectorPlan` 用 `memoryLimit / expectedBinlogSize` 限制桶数；`getMemoryBufferHighWatermark` / `getMemoryBufferLowWatermark` 分别是 70% / 30%。

**架构推论：**

- 单层 kmeans 训练快、实现简单，但对非凸分布的聚类效果有限；分层聚类能更细，代价是训练复杂度和映射层级。
- 高/低水位滞回控制避免刷写抖动，代价是峰值内存要按高水位预留。
- 轮转分配让各 buffer 负载天然均衡，代价是不保证同簇一定独占一段（一个 buffer 含多个簇）。
- 倾斜门禁宁可跳过也不硬做，避免产出大小失控的段，代价是极端分布下聚类压缩永远不会生效。

而有一处主核明显更强：`engine/db/` 的 CLUSTER/VACUUM 有事务快照与可执行计划；聚类压缩的"按簇搬迁"是后台物理重排，没有"为何这行对该查询可见"的语义层解释。

## 边界与常见误解

- **误解一：聚类压缩会构建一棵聚类树。** 不会。`KmeansClustering.Run` 是单层 kmeans，源码里没有粗分簇→细分子簇的多级结构；清单里的"聚类树"是图规划措辞，不是实现。
- **误解二：每个输出段只装一个簇。** 不是。`splitCentroids` 按 `i % num` 轮转分配，一个 buffer（进而一个输出段）通常承载多个簇；桶数受内存预算约束，不等于簇数。
- **误解三：analyze 阶段会改写输入段。** 不会。它只读样本、训练簇心、上传映射文件，输入段一个字节不动；真正搬行发生在第二阶段 `mappingSegment`。
- **误解四：数据倾斜时会减小簇大小继续做。** 不会。`IsDataSkew` 命中就直接抛 `ClusterSkip`，整次聚类被跳过，不做降级。
- **误解五：标量聚类键也走 CGO 的 KmeansClustering。** 不。`analyze_c.cpp#Analyze` 只接受 `VECTOR_FLOAT`；标量键走 Go 侧 `scalarAnalyze` + `splitClusterByScalarValue`，不训练 kmeans。
- **误解六：`ClusterBuffer` 与输出段一一对应。** 不。一个 buffer 持有一个 `MultiSegmentWriter`，writer 按目标大小自动切段，所以一个 buffer 可产出多个段。
- **误解七：刷写是每个 buffer 一到阈值就立刻刷。** 不。`flushLargestBuffers` 按字节降序挑最大的 buffer 刷，直到总字节回落到 30% 低水位；70% 只是触发点，不是"只刷一个"。
- **误解八：`IsDataSkew` 与刷写水位是同一类阈值。** 不是。前者作用在聚类训练阶段，判断簇的行数/字节分布是否失衡，越线就整次跳过；后者作用在搬运阶段，控制内存缓冲何时落盘。前者是"做不做"的门禁，后者是"做的时候如何控资源"。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/core/src/clustering/KmeansClustering.cpp` | `Run` / `SampleTrainData` / `Train` | 采样与单层 kmeans 训练 |
| `internal/core/src/clustering/KmeansClustering.cpp` | `StreamingAssignandUpload` / `IsDataSkew` | 分配簇 ID、上传映射、倾斜门禁 |
| `internal/core/src/clustering/KmeansClustering.h` | `ClusteringResultMeta` | 簇心与映射文件的路径元数据 |
| `internal/core/src/clustering/analyze_c.cpp` | `Analyze` / `GetAnalyzeResultMeta` | CGO 入口与结果暴露 |
| `internal/datanode/compactor/clustering_compactor.go` | `clusteringCompactionTask` / `mappingSegment` | 逐行分发到 buffer |
| `internal/datanode/compactor/clustering_compactor.go` | `splitCentroids` / `flushLargestBuffers` | 簇到桶的轮转分配与水位刷写 |
| `internal/datacoord/compaction/policy/clustering.go` | `TriggerClusteringCompactionPolicy` | 聚类压缩触发判定 |

## 参考

- [Milvus clustering compaction 源码](https://github.com/milvus-io/milvus/blob/master/internal/datanode/compactor/clustering_compactor.go)
- [Milvus KmeansClustering 源码](https://github.com/milvus-io/milvus/blob/master/internal/core/src/clustering/KmeansClustering.cpp)
- [Milvus compaction 文档](https://milvus.io/docs/compaction.md)

## 与主核 / AI 的关系

聚类压缩与 `engine/db/` 的 CLUSTER 同构：都是按某个键把行物理重排到新的存储单元，让后续访问局部性更好。区别在于主核按用户指定的排序键，Milvus 按 kmeans 学到的簇归属——一个是显式声明，一个是数据驱动学习。

采样训练与高水位刷写，对应主核的采样统计（`ANALYZE`）与 buffer pool 的脏页淘汰：都用有限内存处理超量数据，都用阈值控制何时把中间结果落盘。`ClusterSkip` 的"宁可不做也不做坏"，对应主核在统计信息不足时放弃某种计划选择。

给 agent 的启示：

1. 把"学习分布"与"物理重排"拆成两阶段，中间产物持久化，失败可独立重试。
2. 用高/低水位滞回控制后台刷写，避免在阈值附近反复抖动。
3. 对数据倾斜设硬门禁，宁可跳过也不产出失控的段。
4. 桶数由内存预算推导而非拍脑袋，让资源约束显式化。
5. 不照抄图规划里的措辞——回源码确认机制是否真的存在，再决定怎么写。
