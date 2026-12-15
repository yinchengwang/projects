---
project: milvus
feature: kmeans-clustering
title: KmeansClustering 训练倒排中心
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/clustering/KmeansClustering.cpp
    symbols: [KmeansClustering, Run, SampleTrainData, FetchDataFiles, FetchSegmentViaManifest, CopyFieldDatasToBuf, CentroidsToPB, CentroidIdMappingToPB, IsDataSkew, StreamingAssignandUpload, Train, Assign, GetCentroids]
  - path: internal/core/src/clustering/KmeansClustering.h
    symbols: [KmeansClustering, ClusteringResultMeta, GetClusteringResultMeta, GetRemoteCentroidsObjectPrefix, GetRemoteCentroidIdMappingObjectPrefix, SampleTrainData, StreamingAssignandUpload, IsDataSkew]
  - path: internal/core/src/clustering/analyze_c.cpp
    symbols: [Analyze, DeleteAnalyze, GetAnalyzeResultMeta]
  - path: internal/util/analyzecgowrapper/analyze.go
    symbols: [Analyze, CgoAnalyze, GetResult, Delete]
  - path: internal/core/src/common/Consts.h
    symbols: [KMEANS_CLUSTER, CENTROIDS_NAME, OFFSET_MAPPING_NAME, NUM_CLUSTERS, ANALYZE_ROOT_PATH]
---

# KmeansClustering 训练倒排中心

## 先讲个场景

用户给一个上亿行的浮点向量集合做聚类压缩，或者给一个大规模段建 IVF 倒排索引时，第一步都不是立刻搬数据或分桶，而是先回答一个问题：这批向量在空间里自然聚成几团、每团的中心在哪。只有先定下中心，后面的行才能按"离谁最近"被分进对应的桶；搜索时也才能先找出最近的几个桶，只在桶内部做精确距离计算。这个"先训中心、再按最近中心分桶"的前置步骤，就是 k-means 训练。

Milvus 把这件事单独做成一个 analyze 阶段，放在 `internal/core/src/clustering/KmeansClustering.cpp` 里。它跟"聚类压缩搬行"和"IVF 建索引分桶"的关系是：**训练中心是独立的、只读的、可失败重试的前置工序**。它读各段向量、采样、调 knowhere 的 k-means 内核训练，产出簇心文件和"每行 → 簇 ID"的映射文件并上传对象存储；它不改写任何输入段。下游的 compaction 或索引构建再下载这些产物决定行去哪个桶。

先厘清一个边界，避免把图规划当成源码事实：清单里写"k-means 迭代推进到收敛、看漂移早停"是对**内核行为**的示意描述。本地 milvus 仓里**不含 knowhere 源码**（没有 `knowhere/cluster/cluster.h` 的实现），`KmeansClustering` 只通过 `knowhere::ClusterFactory` 创建名为 `KMEANS_CLUSTER`（常量值 `"KMEANS"`）的聚类器，把采样数据交给它的 `Train`，再通过 `Assign` 和 `GetCentroids` 取回结果。迭代与漂移的**具体循环在 knowhere 内部**，milvus 侧看不到也改不了。因此本页讲得实的是 milvus 这一层：怎么采样、怎么喂数据、怎么把训练结果变成可持久化的中心与映射、倾斜时怎么拒收；迭代收敛曲线只作为架构示意，不冒充源码里存在的函数。

<figure class="wiki-viz" data-viz="milvus-kmeans-steps" data-kind="step-machine" data-title="k-means 训练从采样到上传的推进步骤"></figure>

## 一句话职责

`KmeansClustering::Run` 把"给一批向量训出倒排中心"收成一条只读流水线：从 `AnalyzeInfo` 读出各段的 insert 文件或 manifest，采样到受预算约束的内存缓冲，交给 knowhere 的 KMEANS 聚类器 `Train`，取出簇心与逐行簇 ID，转成 protobuf 后上传 `centroids` 与每段的 `offset_mapping`，最后通过 `GetClusteringResultMeta` 把产物路径交给 Go 侧。

## 机制是什么

### 训练是一个独立的 analyze 阶段

CGO 入口 `Analyze`（`internal/core/src/clustering/analyze_c.cpp`）先把序列化的 `AnalyzeInfo` 反序列化，校验字段类型必须是 `VECTOR_FLOAT`——不是浮点向量就在 `Analyze` 里直接抛 `DataTypeInvalid`，根本进不到训练。然后它用 collection/partition/field/buildID/version 拼出 `FieldDataMeta` 与 `IndexMeta`，建出 chunk manager、Arrow 文件系统和 `FileManagerContext`，构造 `KmeansClustering`，调 `Run<float>`，最后把 C++ 对象指针交回 Go 持有。这个对象是"活的"：`GetAnalyzeResultMeta` 返回的指针指向对象内部的 `std::string`，直到 Go 调 `DeleteAnalyze` 对象销毁前都有效。

### 采样预算由配置给定，不是拍脑袋

`Run` 读 `num_clusters`、`train_size`、`dim`、`min_cluster_ratio`、`max_cluster_ratio`、`max_cluster_size`，逐个断言合法性：`num_clusters > 0`、`train_size > 0`、`min_cluster_ratio` 在 (0,1)、`max_cluster_ratio > 1`、`max_cluster_size > 0`。训练行数 `train_num = train_size / sizeof(T) / dim`，即从"训练字节预算"反推行数。若 `train_num >= data_num`，就把训练行数压到全量数据行数、`random_sample = false`、训练映射能顺序映射回全部段；否则 `random_sample = true`，需要随机挑段直到预算用完。若 `train_num < num_clusters`，说明样本不够分，直接抛 `ClusterSkip`，不做训练。这些断言把"参数不合理"挡在采样之前。

### 采样有两条读取路径，对应两代存储

`SampleTrainData` 先复制一份 segment id 顺序；随机采样时用 `std::mt19937` 按当前时间播种后 `std::shuffle` 洗牌。对每段，`full = num_rows × dim × sizeof(T)`，`expected = min(full, 剩余预算)`，然后按该段有没有 manifest 分路：有 manifest 走 `FetchSegmentViaManifest`，把 manifest 路径塞进 `Config` 的 `SEGMENT_MANIFEST_KEY` 调 `CacheRawDataToMemory`；没有 manifest 走 `FetchDataFiles`，按文件尾部的数字把 insert log 排序后分批读。`expected` 取 min 的设计让整段读和被截断的最后一段读都用同一个字节数断言，空段或短段读会立刻被 `FileReadFailed` 抓住。

### 文件批大小由内存上限与切片大小推导

`FetchDataFiles` 里 `batch = DEFAULT_FIELD_MAX_MEMORY_LIMIT / FILE_SLICE_SIZE`。注释解释得很直白：常规 `CacheRawDataToMemory` 假设内存总是够，但聚类采样是"先预分配一大块训练缓冲，再临时 pulling + memcpy"，所以要限制每批文件数，避免临时内存叠加把预分配缓冲挤爆。每批读回的 `FieldDataPtr` 经 `CopyFieldDatasToBuf` 拷进预分配缓冲，`size = min(expected_train_size - offset, data->Size())`，拷完就把该 `FieldDataPtr` reset 释放。

### 训练只调一次，产物有两部分

采样完成后 `GenDataset(train_num, dim, buf.release())` 把缓冲变成 knowhere dataset，`train_conf[NUM_CLUSTERS]` 写入簇数，`cluster_node.Train(*dataset, train_conf)` 执行一次训练。训练返回的 tensor 被解释成 `uint32_t*`——这是**每行的簇 ID**；`cluster_node.GetCentroids()` 返回簇心向量。这里有个明确的生命周期约定：簇心归 `cluster_node` 所有，所以 `centroids_res.value()->SetIsOwner(false)`，不能由调用方释放；训练数据 `dataset.reset()` 在训完当场释放，几 GB 的采样缓冲训完即丢。knowhere 内部会记录每轮迭代耗时——但那是在内核里，milvus 只负责传参与取结果。

### 分配与上传在同一个流式函数里完成

`StreamingAssignandUpload` 做三件事：先把簇心 protobuf 序列化上传到 `GetRemoteCentroidsObjectPrefix()/centroids`；再对每个段，要么直接用训练阶段已算出的映射（`i < trained_segments_num`），要么重新下载整段、用 `cluster_node.Assign(*dataset)` 分配簇 ID、再用 `CentroidIdMappingToPB` 转成段级映射，上传到 `GetRemoteCentroidIdMappingObjectPrefix(segment_id)/offset_mapping`；最后累加每簇行数交给 `IsDataSkew` 做倾斜门禁。三件都做完才设 `is_runned_ = true`。

### 倾斜门禁用三道阈值判"不做"

`IsDataSkew` 先把各簇行数排序、算平均值，然后依次检查：最小簇行数 ≤ `min_cluster_ratio × avg` 报"minimum cluster too small"；最大簇行数 ≥ `max_cluster_ratio × avg` 报"maximum cluster too large"；最大簇字节数 `back() * dim * sizeof(T) >= max_cluster_size` 报"maximum cluster size too large"。任一命中就抛 `ErrorCode::ClusterSkip`，整次 analyze 作废、产物不生效。这是"宁可不做也不做坏"的门禁——极度倾斜的分桶会让下游段大小失控。

### 产物是三份，不是一个

analyze 的输出不是单个文件。`ClusteringResultMeta` 有三个字段：`centroid_path` / `centroid_file_size` 指向簇心文件，`id_mappings` 是"每段 offset_mapping 路径 → 文件大小"的无序映射。这些路径由两个 prefix 函数拼出，根是 chunk manager 的 root path，下面依次是 `ANALYZE_ROOT_PATH`（常量 `"analyze_stats"`）、`build_id/index_version/collection_id/partition_id/field_id`，映射文件再多拼一层 `segment_id`。文件名分别来自常量 `CENTROIDS_NAME`（`"centroids"`）与 `OFFSET_MAPPING_NAME`（`"offset_mapping"`）。

### 引用语义是 load-bearing 的

`KmeansClustering.h` 的注释专门解释为什么 `GetClusteringResultMeta` 返回 `const ClusteringResultMeta&` 而不是值：CGO 边界把 `std::string` 成员的裸 `char*` 交给 Go，按值返回会让指针指向已析构的局部副本，Go 读到的是释放后的内存。Go 侧 `CgoAnalyze` 用 `runtime.SetFinalizer` 检测对象泄漏，并在 `Delete` 里调 `DeleteAnalyze`。`GetResult` 的注释还记录了一个历史坑：早先用 `C.CString("")` 初始化再 `defer C.free`，deferred 参数在 defer 语句处求值，释放的是初始空串而不是 C++ 写回的指针——改成从 nil 开始才避免误释 C++ 内存。

### 采样与分配的分工是可切换的

随机采样时，训练用的样本不是全部行，训练得到的"行 → 簇 ID"映射对不上原始段的完整行序，所以 `trained_segments_num = 0`，`StreamingAssignandUpload` 会重读每个段重新分配；全量采样时 `trained_segments_num = segment_ids.size()`，映射能直接按段顺序复用，assign 阶段只对训练外的段做重读。这条分工把"随机抽样省训练内存"的代价明确记在账上：省了训练输入，多付一遍分配时的读。

### 单一职责：只训练，不建索引、不搬行

`KmeansClustering` 不建 IVF 索引、不做 PQ 量化、不搬运行、不做聚类树的粗分细分。它只产出中心与映射，把这些结果以对象存储文件的形式交给下游。IVF 的桶构建在索引构建路径（`BuildSession` / typed builder）里，聚类压缩的行搬运在 `clustering_compaction_task` 里。把训练从这两条路径里抽出来，好处是训练失败可以单独 `ClusterSkip`，下游还没开始动数据就已经知道要不要继续。

<figure class="wiki-viz" data-viz="milvus-kmeans-assign-tree" data-kind="tree-ops" data-title="样本到最近中心的分配下切路径"></figure>

## 数据结构长什么样

### 一个可运行的小例子

把输入具体化：4 个段共 200 万行、768 维、训练预算 20 万行、`num_clusters = 100`。`AnalyzeInfo` 里 `insert_files` 是段 ID 到文件路径列表的映射、`num_rows` 是段 ID 到行数的映射、`manifest_paths` 对 V1 段是空串、对 V3 段是 manifest 路径。`base_config` 只建一次：`STORAGE_VERSION_KEY = STORAGE_V3`、`DATA_TYPE_KEY = VECTOR_FLOAT`、`ELEMENT_TYPE_KEY = NONE`、`DIM_KEY = 768`。逐段读时 V1 盖 `INSERT_FILES_KEY`、V3 盖 `SEGMENT_MANIFEST_KEY`，共用同一套字节拷贝逻辑。训练缓冲 `200000 × 768 × 4 ≈ 586 MB` 一次分配，`offset` 在段间单调推进；若某段只有 3 万行，`expected` 就是 3 万行的字节数，不会越过段边界把下一段数据混进来。

### `AnalyzeInfo` 是输入契约

`Run` 的参数是序列化的 `milvus::proto::clustering::AnalyzeInfo`。它携带按段组织的 `insert_files`（段 ID → insert log 路径列表）、`manifest_paths`（段 ID → manifest 路径）、`num_rows`（段 ID → 行数）、字段 schema、`dim`、`num_clusters`、`train_size`、三个倾斜阈值以及存储配置。`Run` 把这些 protobuf map 拷成 C++ 的 `std::map`：这样后面查段、排序、迭代都用原生容器，也把 protobuf 的反序列化集中在一处。

### `Config` 是通用键值配置载体

`FetchSegmentViaManifest` 在 `base_config` 上盖一个 `SEGMENT_MANIFEST_KEY = manifest_path` 就得到该段的读配置。`base_config` 在 `Run` 里只建一次，写入 `STORAGE_VERSION_KEY = STORAGE_V3`、`DATA_TYPE_KEY`、`ELEMENT_TYPE_KEY`、`DIM_KEY`。注释点明这是镜像 indexbuilder 的 `get_config`：`SEGMENT_MANIFEST_KEY` 之所以逐段盖，是因为 analyze 是多段而一次索引构建只覆盖单段。`element_type` 对 FloatVector 是 `DataType::NONE`，manifest reader 只对 array/vector-array 才查它，所以 NONE 是正确的。

### 训练缓冲是预分配的 `uint8_t[]`

`Run` 用 `std::make_unique<uint8_t[]>(train_size_final)` 一次性分配训练缓冲，`SampleTrainData` 往里顺序填字节，`offset` 全程单调推进，直到预算用完。`CopyFieldDatasToBuf` 每拷完一个 `FieldDataPtr` 就 reset 释放，保证峰值内存是"预分配缓冲 + 当前一批文件"而不是"缓冲 + 全部源文件"。缓冲交给 `GenDataset` 时 `buf.release()` 把所有权转出去，`dataset->SetIsOwner(true)` 让 dataset 负责释放。

### `ClusteringCentroidsStats` 是簇心的持久化形态

`CentroidsToPB` 遍历 `num_clusters × dim`，为每个簇 add 一个 `VectorField`（带 dim），把第 i 个簇的 dim 个 float 写进 `FloatArray`。这是 protobuf 形态的簇心表——下游 `clustering_compaction_task` 与 IVF 构建都能反序列化它。它跟训练时 knowhere 内部的簇心 tensor 是两份数据：前者持久化，后者随 `cluster_node` 存活。

### `ClusteringCentroidIdMappingStats` 是按段切分的映射

训练返回的簇 ID 是一个扁平数组，前若干行属于段 0、接着属于段 1……`CentroidIdMappingToPB` 按 `num_row_map.at(segment_ids[i])` 把它切成段级 stats：每段一条，`centroid_id_mapping` 存该段每行的簇 ID，`num_in_centroid` 存该段各簇的行数（用 `compute_num_in_centroid` 在 `[start,end)` 上累加）。`cur_offset` 逐段推进。这份"按段切分"是让下游能只下载某段的映射而不必碰全量数组。

### `ClusteringResultMeta` 是产物清单

前面说过它的三个字段。它不存簇心数据本身，只存"路径 + 大小 + 每段映射的路径大小表"。Go 侧 `GetResult(size)` 拿这个清单，按 size 分配指针数组，逐个 `C.GoString` 拷出路径。这份清单在 `StreamingAssignandUpload` 末尾才填完——赋 `cluster_result_.centroid_path`、赋 `centroid_file_size`、`id_mappings = std::move(remote_paths_to_size)`。上传中途失败时 `is_runned_` 仍是 false，`GetClusteringResultMeta` 会抛 `UnexpectedError`，不会出现"清单说有、文件没传完"的状态。

### `KMEANS_CLUSTER` 是内核选择键

`ClusterFactory::Instance().Create<T>(KMEANS_CLUSTER)` 用常量 `"KMEANS"` 从 knowhere 的聚类工厂取聚类器。若返回 `invalid_cluster_error`，抛 `ClusterSkip`（可跳过，不是系统错误）；其他错误抛 `KnowhereError`。工厂返回的 `expected` 被 `std::move` 进 `knowhere::Cluster<knowhere::ClusterNode>`，后续 `Train` / `Assign` / `GetCentroids` 都打在这个对象上。这层类型擦除让 milvus 不依赖具体聚类算法的实现细节。

## 怎么实现的

### 第一步：CGO 入口解析并校验

`Analyze` 先 `ParseFromArray` 把字节流转成 `AnalyzeInfo`，断言反序列化成功；取 `field_schema().data_type()` 转 `DataType`，只放行 `VECTOR_FLOAT`。它把 collection id、partition id、field id、build id、version 塞进 `FieldDataMeta` / `IndexMeta`，用 storage config 建 chunk manager 与 Arrow 文件系统，组装 `FileManagerContext`。若带了加密插件上下文，就把 key 注册进 `PluginLoader`。这一步把"输入契约 + 存储环境"一次备齐，后面所有读都走这个上下文。

### 第二步：构造 KmeansClustering 对象

`KmeansClustering` 构造函数用 `FileManagerContext` 造 `MemFileManagerImpl`，断言非空；从上下文里取 collection id 与 partition id 拼出 `msg_header_`（日志前缀）。对象构造完还没训练，`is_runned_ = false`。CGO 侧 `Analyze` 成功后 `clusteringJob.release()` 把裸指针交给 Go，`CgoAnalyze` 持有它直到 `Delete`。

### 第三步：Run 收集各段并断言输入完整

`Run` 遍历 `config.insert_files()` 把每段的路径列表拷进 `insert_files`，把 `manifest_paths()` 拷成 map，把 `num_rows()` 拷成 map。它遍历 `num_rows` 累加 `data_num`、收集 `segment_ids`，并对每段断言"至少有 insert files 或 manifest 之一"，否则抛"segment id has neither insert files nor manifest"。这个断言保证后面采样时 `segment_file_paths.at()` 不会抛 `out_of_range`，把坏配置挡在读取之前。

### 第四步：建 base_config，只建一次

`base_config[STORAGE_VERSION_KEY] = int64_t(STORAGE_V3)`，`base_config[DATA_TYPE_KEY] = static_cast<DataType>(config.field_schema().data_type())`，`ELEMENT_TYPE_KEY` 同理，`DIM_KEY = config.dim()`。注释说明这是镜像 indexbuilder 的 `get_config` 且 element_type 对 FloatVector 取 NONE 是正确值。base_config 被传给 `SampleTrainData` 与 `StreamingAssignandUpload`，在逐段读时各自盖 manifest 键——一处构造、多处复用，避免每段重复推导配置。

### 第五步：参数断言与簇数校验

`num_clusters > 0`、`train_size > 0`、`min_cluster_ratio` 在 (0,1)、`max_cluster_ratio > 1`、`max_cluster_size > 0` 依次断言。任何一条不满足都在采样前抛错。这一步把"配置错误"与"数据错误"分开：配置错在入口就报，不会等读到一半才发现簇数是 0 导致后面除零。

### 第六步：创建 knowhere 聚类器

`ClusterFactory::Instance().Create<T>(KMEANS_CLUSTER)` 返回 expected。有值就 move 进 `cluster_node`；无值时按错误码分派：`invalid_cluster_error` 抛 `ClusterSkip`（这类错误被当成"这次不做聚类"而不是系统故障），其他抛 `KnowhereError`。这条分派让"内核不支持该聚类"与"内核真的坏了"在调用方眼里是两种命运：前者可跳过，后者要排查。

### 第七步：算训练行数并决定采样策略

`data_size = data_num × dim × sizeof(T)`，`train_num = train_size / sizeof(T) / dim`。若 `train_num >= data_num`，全量参与训练：`train_num = data_num`、`random_sample = false`、`trained_segments_num = segment_ids.size()`。若 `train_num < num_clusters`，样本数不够分，抛 `ClusterSkip`。否则 `random_sample` 保持 true。训练字节预算 `train_size_final = train_num × dim × sizeof(T)`。`TimeRecorder` 在这里起步，分三段记录采样、训练、上传耗时。

### 第八步：分配训练缓冲并采样

`std::make_unique<uint8_t[]>(train_size_final)` 预分配缓冲，`SampleTrainData` 填充。随机采样时按时间播种的 `mt19937` 洗牌段顺序；非随机时保持声明顺序。每段 `expected = min(full, 剩余预算)`：有 manifest 走 `FetchSegmentViaManifest`，否则把 insert log 按尾部数字排序后走 `FetchDataFiles`。`rc.RecordSection("sample done")` 记下采样耗时。

### 第九步：批量读文件并即时释放

`FetchDataFiles` 按 `batch = DEFAULT_FIELD_MAX_MEMORY_LIMIT / FILE_SLICE_SIZE` 切批，每批把文件列表塞进 `Config` 的 `INSERT_FILES_KEY`，`CacheRawDataToMemory` 读回一组 `FieldDataPtr`。`CopyFieldDatasToBuf` 拷进缓冲并逐个 reset。读完断言 `fetched_file_size == expected_remote_file_size`，不符就 `FileReadFailed`。`FetchSegmentViaManifest` 除了改成盖 `SEGMENT_MANIFEST_KEY` 外走同一套拷贝与断言——两条路径共用 `CopyFieldDatasToBuf`，避免字节级逻辑出现两份实现。

### 第十步：训练并取回两类产物

`GenDataset(train_num, dim, buf.release())` 后 `dataset->SetIsOwner(true)`。`train_conf[NUM_CLUSTERS] = num_clusters`，`cluster_node.Train(*dataset, train_conf)` 返回 expected；失败按 knowhere 状态码转 `SegcoreError` 并带上 `what()`。成功后 `res.value()->SetIsOwner(true)`，`rc.RecordSection("clustering train done")`，`dataset.reset()` 释放训练数据。接着从训练结果的 tensor 取 `uint32_t*` 簇 ID；`cluster_node.GetCentroids()` 取簇心，因为簇心归 cluster_node 所有所以 `SetIsOwner(false)`。

### 第十一步：把 tensor 转成持久化 protobuf

`CentroidsToPB<T>(centroids, num_clusters, dim)` 把簇心写成 `ClusteringCentroidsStats`；`CentroidIdMappingToPB(centroid_id_mapping, segment_ids, trained_segments_num, num_rows, num_clusters)` 把扁平映射切成段级 stats 并算每簇行数。这两步把 knowhere 的内存 tensor 变成与语言、进程无关的 protobuf，让产物可以跨 CGO 边界、落对象存储、被 Go 侧消费。

### 第十二步：上传簇心与逐段映射

`StreamingAssignandUpload` 先把 `centroid_stats` 序列化成字节，经 `AddClusteringResultFiles` 上传到 `centroid_remote_path`，把路径与大小写进 `cluster_result_`。再遍历 `segment_ids`：`i < trained_segments_num` 的段直接上传训练映射；其余段重新下载整段到 `T[]`，`GenDataset` 后 `cluster_node.Assign(*dataset)` 分配，失败按 knowhere 状态码抛错，成功后 `SetIsOwner(true)`、取 tensor、转段级 stats、上传。所有段的 `num_in_centroid` 累加进 `num_vectors_each_centroid`。

### 第十三步：倾斜门禁在上传末尾执行

遍历完所有段后调 `IsDataSkew<T>(config, dim, num_vectors_each_centroid)`。命中任一阈值就打日志"data skew! skip clustering"并抛 `ClusterSkip`——注意此时簇心文件和部分映射可能已经上传，但 `is_runned_` 没置位，Go 侧拿不到结果清单，等同于整次作废。源码注释写得很清楚："nothing takes affect"。门禁通过才把 `remote_paths_to_size` move 进 `cluster_result_.id_mappings`、`is_runned_ = true`。

### 第十四步：Go 侧取结果与生命周期管理

`CgoAnalyze.GetResult(size)` 分配指针数组，`GetAnalyzeResultMeta` 把 C++ 对象里的路径指针逐个写进数组，Go 用 `C.GoString` 拷出。因为指针指向 C++ 字符串，Go 不能 free；`CgoAnalyze.Delete` 调 `DeleteAnalyze` 销毁对象，`runtime.SetFinalizer` 兜底报泄漏。这条引用约定是"产物可跨 CGO 边界"的关键：路径数据在对象存活期间一直有效，销毁后才失效。

### 第十五步：下游如何消费这些中心

聚类压缩路径里，`clustering_compaction_task` 下载 `centroids` 与每段的 `offset_mapping`，按簇 ID 把行分发到 `ClusterBuffer`；IVF 索引路径里，quantizer 用簇心作为倒排桶中心，搜索时按最近中心选桶。两条路径都只读不写 analyze 产物。`KmeansClustering` 本身不关心谁消费——它只保证"中心 + 映射 + 清单"三份产物在对象存储上一致、可下载、倾斜时根本不发布。

<figure class="wiki-viz" data-viz="milvus-kmeans-drift-curve" data-kind="curve-plot" data-title="迭代轮数与中心漂移收敛曲线（架构示意）"></figure>

## 一次操作里数据怎么变

看一个最小实例：某集合 4 个段共 200 万行，向量维度 768，字段是 `VECTOR_FLOAT`，`num_clusters = 100`，`train_size` 折算成 20 万行的训练预算。Go 侧构造 `AnalyzeInfo` 序列化后调 `Analyze`。

**入口校验**：`Analyze` 反序列化，确认 `VECTOR_FLOAT`，建 `FileManagerContext`，构造 `KmeansClustering`，调 `Run<float>`。`Run` 收集 4 段的 insert 文件与行数，`data_num = 2,000,000`。

**采样决策**：`train_num = 200,000 < data_num`，所以 `random_sample = true`，4 段洗牌后依次读，每段取 5 万行（4×5 万 = 20 万正好用完预算）；最后一段若行数不足则按 `expected = min(full, remaining)` 截断。`train_size_final = 200,000 × 768 × 4 ≈ 586 MB`，`make_unique<uint8_t[]>` 一次分配。`trained_segments_num = 0`——训练映射对不上完整段，后面要重读全部分配。

**采样读文件**：假设某段有 12 个 insert log 文件，`batch = DEFAULT_FIELD_MAX_MEMORY_LIMIT / FILE_SLICE_SIZE`。每批文件并发读回（批大小由常量推导，不在业务代码里硬编码），`CopyFieldDatasToBuf` 拷进 586 MB 缓冲。读完断言字节数等于 `expected`。`rc.RecordSection("sample done")` 记时。

**训练**：`GenDataset(200000, 768, buf)`，`train_conf["num_clusters"] = 100`，`cluster_node.Train` 执行内核训练，返回 20 万个 `uint32_t` 簇 ID 与 100 个 768 维簇心。`dataset.reset()` 把 586 MB 放掉。`GetCentroids` 取簇心，`SetIsOwner(false)` 表示不归自己释放。

**转换与门禁**：`CentroidsToPB` 写出 100 个 `VectorField`；`CentroidIdMappingToPB` 把 20 万个训练簇 ID 切成 4 段各 5 万个（但 `trained_segments_num = 0`，这批映射会被丢弃）。`StreamingAssignandUpload` 上传簇心后，对 4 个段各重新下载整段（每段 50 万行），`Assign` 分配出 50 万个簇 ID，累计每簇行数。`IsDataSkew` 排序后算平均 2 万行/簇：若最小簇 ≤ `min_cluster_ratio × 2万` 或最大簇 ≥ `max_cluster_ratio × 2万` 或最大簇字节 ≥ `max_cluster_size`，抛 `ClusterSkip`，整次作废；否则上传 4 份 `offset_mapping`。

**发布**：`cluster_result_.centroid_path` / `centroid_file_size` 与 4 条映射路径写进 `id_mappings`，`is_runned_ = true`。`GetAnalyzeResultMeta` 把路径交给 Go，`GetResult(4)` 返回 1 个簇心路径 + 4 个映射路径。Go 消费完调 `Delete`，C++ 对象销毁，指针失效。

**下游**：聚类压缩拿 100 个簇心与 4 份映射，按 `i % bufferNum` 把簇轮转分配到若干 `ClusterBuffer`，逐行按簇 ID 搬进对应 buffer；IVF 构建拿 100 个簇心作为 100 个倒排桶的中心，把每行分到最近中心对应的桶。两者都不改 analyze 产物。

**倾斜分支**：若训练出的簇里某簇占 30 万行、平均 2 万行，`max_cluster_ratio = 5` 时 30 万 ≥ 10 万命中"maximum cluster too large"，抛 `ClusterSkip`。Go 侧 `Analyze` 收到错误，不生成任何结果清单，`ClusteringCompactionPolicy` 这次触发就算失败结束——输入段一个字节没动，下次可以重新触发。

**早停的边界**：内核迭代到第几轮停、漂移阈值是多少，都在 knowhere 内部。milvus 这一层只看到一次 `Train` 调用与它的耗时（`rc.RecordSection("clustering train done")`）。所以"训练成本集中在前几轮"是内核层面的概括，不是 milvus 能观测或配置的量；milvus 能配置的是 `num_clusters`、`train_size` 与三个倾斜阈值。

## 关键取舍

**全量采样 vs 随机采样。** 全量时训练映射能顺序复用，省掉 assign 阶段的重读；随机时训练缓冲受预算约束，代价是 `StreamingAssignandUpload` 重读每段重新分配。源码用 `trained_segments_num` 把这两种路径的映射复用关系显式记下来。

**预分配缓冲 vs 逐批喂给内核。** 训练缓冲一次分配 `train_size_final`，避免训练中途扩容；代价是临时 pulling 内存要额外限制，`FetchDataFiles` 用 `batch = 内存上限 / 切片大小` 控制每批文件数，拷完即 reset 释放。

**V1 文件列表 vs V3 manifest。** 两条读取路径共存，`FetchDataFiles` 按 insert log 排序读，`FetchSegmentViaManifest` 按 manifest 读整段，共用 `CopyFieldDatasToBuf`。代价是两套入口都要维护字节数断言，收益是新旧存储段都能作为训练输入。

**内核作为类型擦除边界。** milvus 只通过 `ClusterFactory` + `Train`/`Assign`/`GetCentroids` 三个动作与聚类内核交互，`invalid_cluster_error` 当可跳过处理。收益是换聚类实现不动 milvus 代码；代价是迭代细节（收敛、漂移）在 milvus 侧不可观测，文档不能编造。

**倾斜宁可跳过。** `IsDataSkew` 三道阈值命中就 `ClusterSkip`，即便簇心已上传也不发布结果。收益是不产出大小失控的段；代价是极端分布下聚类压缩/倒排训练永远不会生效，需要调阈值或换策略。

**引用语义保跨语言边界。** `GetClusteringResultMeta` 返回引用、Go 侧从 nil 起步接指针、用 finalizer 兜底。收益是零拷贝暴露产物路径；代价是生命周期契约写进注释并靠 `DeleteAnalyze` 自觉遵守，误用就是悬垂指针。

## 边界与常见误解

**误解一：milvus 自己做 k-means 迭代循环。** 不做。本地仓不含 knowhere 源码，`ClusterFactory::Create(KMEANS_CLUSTER)` 把训练委托给内核；milvus 只传 `NUM_CLUSTERS`、调 `Train`、取 `Assign` / `GetCentroids`。迭代轮数与漂移早停在内核里，本页曲线只是架构示意。

**误解二：训练会构建一棵分层聚类树。** 不会。`Run` 只有一次 `Train` 与（对未训练段）一次 `Assign`，没有粗分簇→细分子簇的多级结构；产物是一个扁平的簇心集合加逐行簇 ID。

**误解三：analyze 会改写输入段或建好 IVF 索引。** 不。它只读向量、上传簇心与映射文件，输入段一个字节不动；建 IVF 桶是下游索引构建的事，搬行是下游 compaction 的事。

**误解四：训练样本一定等于全量数据。** 不一定。`train_num = train_size / sizeof(T) / dim`，小于 `data_num` 就随机采样；只有预算够全量时才 `random_sample = false`。样本不够 `num_clusters` 直接 `ClusterSkip`。

**误解五：训练得到的簇 ID 直接就是全量行的映射。** 随机采样时不是。`trained_segments_num = 0` 表示训练映射被丢弃，`StreamingAssignandUpload` 重读每段用 `Assign` 重新分配；只有全量采样才复用训练映射。

**误解六：倾斜时降低簇数继续做。** 不。`IsDataSkew` 命中就直接抛 `ClusterSkip`，没有降级路径。即便簇心文件已上传，`is_runned_` 没置位，Go 侧拿不到清单，等同于作废。

**误解七：`GetClusteringResultMeta` 返回值拷贝更安全。** 恰恰相反。头文件注释说明按值返回会让 CGO 拿到的裸指针指向已析构的局部副本——返回常引用是 load-bearing 的正确做法，指针有效性绑定到对象生命周期。

**误解八：标量聚类键也走 KmeansClustering。** 不。`analyze_c.cpp#Analyze` 只接受 `VECTOR_FLOAT`，非浮点向量在入口就抛 `DataTypeInvalid`。标量聚类键走 Go 侧统计路径，不训练 kmeans。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/clustering/KmeansClustering.cpp` | `Run` / `SampleTrainData` / `FetchDataFiles` | 参数校验、采样策略与两种读取路径 |
| `internal/core/src/clustering/KmeansClustering.cpp` | `Train` / `Assign` / `GetCentroids` | 委托 knowhere 内核训练、分配与取簇心 |
| `internal/core/src/clustering/KmeansClustering.cpp` | `CentroidsToPB` / `CentroidIdMappingToPB` / `IsDataSkew` | 产物转 protobuf 与倾斜门禁 |
| `internal/core/src/clustering/KmeansClustering.h` | `ClusteringResultMeta` / `GetClusteringResultMeta` | 产物清单与跨 CGO 引用语义 |
| `internal/core/src/clustering/analyze_c.cpp` | `Analyze` / `GetAnalyzeResultMeta` / `DeleteAnalyze` | CGO 入口、结果暴露与对象销毁 |
| `internal/util/analyzecgowrapper/analyze.go` | `CgoAnalyze` / `GetResult` | Go 侧持有结果与指针生命周期 |
| `internal/core/src/common/Consts.h` | `KMEANS_CLUSTER` / `CENTROIDS_NAME` | 内核选择键与产物文件名常量 |

## 参考

- [Milvus 源码：KmeansClustering.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/clustering/KmeansClustering.cpp)：采样、训练、分配、倾斜门禁与上传的实现。
- [Milvus 源码：analyze_c.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/clustering/analyze_c.cpp)：CGO 入口与结果元数据的生命周期。
- [Milvus 文档：聚类压缩](https://milvus.io/docs/clustering-compaction.md)：用户侧 analyze + compaction 两阶段流程。

## 与主核 / AI 的关系

主核（`engine/db/`）若要给倒排或聚类索引训中心，这套实现提供五条可借鉴经验：

1. **训练与消费解耦成两阶段。** analyze 只读、只产出中心与映射文件，下游 compaction / 索引构建各自消费；训练失败 `ClusterSkip` 不动数据，重试安全。
2. **内存预算显式化。** 训练行数从字节预算反推，文件批大小从内存上限与切片大小推导，预分配缓冲拷完即释放临时对象——每处内存决策都有公式而不是魔数。
3. **按代际分读取路径但共用字节逻辑。** V1 insert log 与 V3 manifest 两条入口，共用 `CopyFieldDatasToBuf` 与字节数断言，新旧段都能训练。
4. **质量门禁宁可跳过。** `IsDataSkew` 的三道阈值命中即作废，不产出失衡的分桶；这对"训练出来的中心是否值得用"给了可执行的判据。
5. **跨语言边界的生命周期要写进契约。** 返回常引用、Go 侧从 nil 接指针、finalizer 兜底——零拷贝的收益要靠显式生命周期约定来兑付，否则就是悬垂指针。
