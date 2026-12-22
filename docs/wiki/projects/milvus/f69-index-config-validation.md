---
project: milvus
feature: index-config-validation
title: 索引配置 ConfigKnowhere 与参数校验：从 Go 入口到内核 ConfigCheck
page_type: feature
schema_version: 2
refs:
  - path: internal/proxy/ddl/task_index.go
    symbols: [checkTrain, CreateIndexTask, PreExecute]
  - path: internal/util/indexparamcheck/index_params_validation.go
    symbols: [ValidateFieldIndexParams, ExpandIndexParams, ValidateIndexParamsMapSize, FillDimension, ValidateIndexParams]
  - path: internal/util/indexparamcheck/vector_index_checker.go
    symbols: [vecIndexChecker, StaticCheck, CheckTrain, CheckValidDataType, HandleCStatus]
  - path: internal/util/indexparamcheck/conf_adapter_mgr.go
    symbols: [IndexCheckerMgr, indexCheckerMgrImpl, GetChecker]
  - path: internal/util/indexparamcheck/constraints.go
    symbols: [MinNBits, MaxNBits, MinNList, MaxNList, HNSWMinM, HNSWMaxM, HNSWMinEfConstruction, HNSWMaxEfConstruction, FloatVectorMetrics, SparseMetrics, BinaryVectorMetrics]
  - path: internal/util/indexparamcheck/utils.go
    symbols: [CheckIntByRange, CheckStrByValues, ValidateArrayOfVectorMetricType]
  - path: internal/core/src/segcore/vector_index_c.cpp
    symbols: [ValidateIndexParams]
  - path: internal/core/src/config/ConfigKnowhere.cpp
    symbols: [KnowhereInitImpl, KnowhereSetSimdType, KnowhereInitBuildThreadPool, KnowhereInitSearchThreadPool, KnowhereInitGPUMemoryPool]
  - path: internal/core/src/index/IndexTypeAdapter.cpp
    symbols: [AdaptIndexType, RuntimeJsonCastType]
  - path: internal/util/indexparamcheck/hybrid_index_checker.go
    symbols: [HYBRIDChecker, CheckTrain]
  - path: internal/util/indexparamcheck/bitmap_index_checker.go
    symbols: [BITMAPChecker, CheckTrain, CheckValidDataType]
---

# 索引配置 ConfigKnowhere 与参数校验：从 Go 入口到内核 ConfigCheck

## 先讲个场景

用户想给一个稠密向量字段建 HNSW 索引，顺手写了 `{"index_type": "HNSW", "metric_type": "L2", "M": 16, "efConstruction": 200, "nlist": 128}`。这组参数里混进了 IVF 才用的 `nlist`，还拼了一个合法的 `efConstruction`。他期望的结果只有两种：要么建成，要么在建索引这一步告诉他是哪个键、哪个值不对。

Milvus 的做法是把「参数校验」拆成两半。Go 侧管结构和语义：键值对展平、未知索引名、字段类型与索引类型是否匹配、度量类型是否在对应物理类型的白名单里，这些都写在 `internal/util/indexparamcheck` 里，在 `CreateIndexTask.PreExecute` 的创建索引任务预处理阶段就跑掉。数值本身是否落进合法区间、某个键在特定索引版本里认不认，这部分交给内核：`internal/core/src/segcore/vector_index_c.cpp` 的 `ValidateIndexParams` 把参数塞进一棵 `knowhere::Json`，调用 `IndexStaticFaced<T>::ConfigCheck`，由 knowhere 自己决定协议。这页跟着源码走一遍这条链，顺带把同目录下的 `ConfigKnowhere` 说清楚——它不是参数校验器，而是进程启动时给 knowhere 配置全局状态的地方。

<figure class="wiki-viz" data-viz="milvus-icv-flow" data-kind="flow-chart" data-title="度量与索引类型组合不合法的拒绝分支"></figure>

## 一句话职责

`IndexChecker` 体系是建索引时的守门人：Go 侧的 `IndexCheckerMgr` 按索引名给出一个 `IndexChecker`，它先用数据结构与白名单挡住明显不匹配的组合，再把参数交给内核的 `ConfigCheck` 做数值级校验；`ConfigKnowhere` 是另一个职责，它在进程启动时设置 knowhere 的全局开关（SIMD 类型、线程池、GPU 内存池、日志），两者都在 `internal/core` 的配置与校验边界上，但一个管「这次建索引的参数合不合法」，一个管「整个进程怎么跑」。

## 机制是什么

### 校验不是一层，是四层依次收窄

第一层在 `checkTrain`：拿到 `index_type`，用 `vecindexmgr.IsVecIndex` 判断它是不是已知索引——不认识的字符串到这里就停，`DataCoord` 根本收不到任务。第二层是 `ValidateFieldIndexParams`：它不看具体数值，只做字段相关的结构判断——嵌套数组不能建索引、元素可空的数组不能建索引、参数总大小不能超过 `proxy.maxIndexParamsSize`、`warmup` 参数要能被 `common.ValidateWarmupPolicy` 解析、`ARRAY_OF_VECTOR` 的度量要落在允许族里；对定长向量字段还会调 `FillDimension` 把字段的维度抄进参数里，用户显式给了一个和 Schema 不一致的维度会被当场拒掉。第三层是 `IndexChecker.CheckTrain`，它先调 `StaticCheck` 做度量白名单与索引名存在性，再按字段类型做维度范围检查。第四层在内核：`ValidateIndexParams` 把 map 序列化过去，knowhere 按类型调 `ConfigCheck`。

### ConfigKnowhere 与索引参数校验是两件事

`internal/core/src/config/ConfigKnowhere.h` 只有 10 个函数声明，全部是 `knowhere::KnowhereConfig` 的薄包装。`KnowhereInitImpl` 用 `std::call_once` 做一次性初始化：设置 `SetBlasThreshold(16384)`、`SetEarlyStopThreshold(0)`，把 glog 接到 zap sink，读 gflags flagfile。`KnowhereSetSimdType` 把字符串 `"auto"`、`"avx512"`、`"avx2"`、`"avx"`、`"sse4_2"` 映射到对应的 `SimdType`，不认识的直接 `ThrowInfo(ConfigInvalid, "invalid SIMD type")`，`SetSimdType` 失败时也包装成 `ConfigInvalid`。`KnowhereInitSearchThreadPool` 设置搜索线程池大小后还会调 `SetAioContextPool(num_threads)`，返回假就抛 `Failed to set aio context pool`。`KnowhereInitGPUMemoryPool` 对 `(0, 0)` 走 `SetRaftMemPool()`，对 `init_size > max_size` 抛 `Error Gpu memory pool params: init_size ... can't not large than max_size`。这三个 `Get*IndexVersion` 函数则读的是 knowhere 的最小/当前/最大版本号，给 Go 侧比对索引版本用。

这些配置是进程级的全局状态，加载一次、影响所有后续索引；而用户的 `index_type`、`metric_type`、`M` 是每个索引实例自己的事。把它们混在一起讲会得出一个错误结论——「参数校验就是设置 ConfigKnowhere」。源码里没有任何一行把两者串起来：`ValidateIndexParams` 走的是 `IndexStaticFaced`，`ConfigKnowhere` 走的是 `KnowhereConfig`。

### checker 是注册表，不是 if-else 链

`indexCheckerMgrImpl` 是一个 `map[IndexType]IndexChecker`，`sync.Once` 保证只装配一次。`GetChecker` 先问 `vecindexmgr.IsVecIndex(indexType)`：所有向量索引——IVF_FLAT、HNSW、DISKANN、稀疏倒排……都共用同一个 `IndexVector` 键下的 `vecIndexChecker`；非向量索引按名字查固定表：`INVERTED`、`STLSORT`（以及历史拼写 `"Asceneding"`）、`TRIE`/`Trie`/`"marisa-trie"`、`BITMAP`、`HYBRID`、`RTREE`、`AUTOINDEX`、`NGRAM`、`FMINDEX`。找不到就返回 `Can not find index: X , please check`，这是未知索引名的标准报错。

### 白名单在 Go 侧，数值范围在多处

`constraints.go` 把合法区间写成常量：`MinNBits=1`、`MaxNBits=16`、`DefaultNBits=8`、`MinNList=1`、`MaxNList=65536`、`HNSWMinM=1`、`HNSWMaxM=2048`、`HNSWMinEfConstruction=1`、`HNSWMaxEfConstruction=2147483647`、`MaxBitmapCardinalityLimit=1000`。度量白名单按物理类型分表：`FloatVectorMetrics` 是 `L2`、`IP`、`COSINE` 三项；`SparseMetrics` 是 `IP`、`BM25` 两项；`BinaryVectorMetrics` 是 `HAMMING`、`JACCARD`、`SUBSTRUCTURE`、`SUPERSTRUCTURE`、`MHJACCARD` 五项；`IntVectorMetrics` 与浮点共用三种。稀疏倒排另有 `SparseInvertedIndexAlgos` 六项，注释说明这一项因为 C++ knowhere 已不校验，只由 Go 侧 `StaticCheck` 挡住。

### 结构化校验跑在 DataCoord 落库前

`ValidateIndexParams(index *model.Index)` 不碰数值范围，只做三组 KV 的重复键检查——`IndexParams`、`UserIndexParams`、`TypeParams` 各自用 `checkDuplicateKey` 扫一遍，重复就报 `duplicate X key in Y params`——再校验 `mmap_enabled` 与 `index_offset_cache_enabled` 这些属性键是否只出现在支持的索引类型上。它被 `DataCoord` 的 `CreateIndex`/`AlterIndex` 路径调用，和 Proxy 的 `checkTrain` 形成两道互补的闸：Proxy 管用户给的过滤器参数，DataCoord 管协调层规划出来的规范参数。

<figure class="wiki-viz" data-viz="milvus-icv-relate" data-kind="graph-relate" data-title="用户参数到内核配置的映射链"></figure>

## 数据结构长什么样

### IndexChecker 接口只有四个方法

`CheckTrain(dataType, elementType, params) error` 是主入口，做训练与构建参数的完整校验；`CheckValidDataType(indexType, field)` 只管索引类型与字段是否相容，不看参数；`StaticCheck` 做不依赖训练数据的那部分结构检查（度量白名单、索引名存在性）；`SetDefaultMetricTypeIfNotExist` 纯粹是填充默认值，不是校验。`vecIndexChecker`、`BITMAPChecker`、`HYBRIDChecker` 等都实现了这个接口，并内嵌一个 `baseChecker` 或 `scalarIndexChecker`——`baseChecker` 的 `CheckTrain` 直接返回 `nil`，`StaticCheck` 返回 `unsupported index type`，是故意的最小实现，让它成为嵌入后可覆盖的基底。

### 参数在内存里的形态：map[string]string

从 `ExpandIndexParams` 出来后，参数已经是一个 `map[string]string`。键是 `index_type`、`metric_type`、`dim`、`nlist`、`nbits`、`M`、`efConstruction` 这些字符串；值也全是字符串，`"16"` 而不是 `16`。这个形态决定了校验方式：`CheckIntByRange` 先 `strconv.Atoi` 转整数，合不拢就返回 false；`CheckStrByValues` 只做切片包含判断。到 `StaticCheck` 结束时，这个 map 被遍历一遍，转成 `[]*commonpb.KeyValuePair` 塞进 `indexcgopb.IndexParams`，再 `proto.Marshal` 成字节切片交给 CGO。

### C++ 侧的形态：knowhere::Json

`vector_index_c.cpp` 的 `ValidateIndexParams` 入口参数是 `(index_type, data_type, element_type, serialized_index_params, length)`。它 `ParseFromArray` 解析 proto 后，逐项写入 `knowhere::Json json; json[param.key()] = param.value();`——注意值还是字符串，knowhere 内部自己解析类型。然后 `check_leaf_type` 是一个按 `milvus::DataType` 分派的 lambda：`VECTOR_BINARY` 走 `IndexStaticFaced<knowhere::bin1>`，`VECTOR_FLOAT` 走 `fp32`，`VECTOR_BFLOAT16` 走 `bf16`，`VECTOR_FLOAT16` 走 `fp16`，`VECTOR_SPARSE_U32_F32` 走 `sparse_u32_f32`，`VECTOR_INT8` 走 `int8`；`VECTOR_ARRAY` 取 `element_type` 再递归选叶子类型，其余返回 `invalid_args`。

### 常量表就是规格书

`constraints.go` 的每个常量都在 `hnsw_checker_test.go` 等测试里被当成边界值使用：`invalidMParamsMin[HNSWM] = strconv.Itoa(HNSWMinM - 1)`、`invalidMParamsMax[EFConstruction] = strconv.Itoa(HNSWMaxEfConstruction + 1)`。换句话说，这些常量的最新边界值就是 Go 测试的输入，而真正在执行这组边界的是内核的 `ConfigCheck`。`supportDimPerSubQuantizer` 与 `supportSubQuantizer` 两个列表限定了 IVF_PQ 的 `m` 与 `nlist` 可取值的集合，`supportDimPerSubQuantizer` 包含 `32, 28, 24, 20, 16, 12, 10, 8, 6, 4, 3, 2, 1`，`supportSubQuantizer` 包含 `96, 64, 56, 48, 40, 32, 28, 24, 20, 16, 12, 8, 4, 3, 2, 1`。这些数字放在源码里，是为了让 Go 侧的错误提示和内核的实际接受范围保持一致。

### 错误码的翻译约定

`HandleCStatus` 处理 CGO 返回的 `CStatus`。`error_code == 0` 返回 `nil`；knowhere 报告用户索引参数非法时给的是 `ConfigInvalid(2006)`，在这个边界被统一翻译成 `merr.WrapErrParameterInvalidMsg("%s", errorMsg)`——也就是 1100 码、消息后缀 `invalid parameter`；其他错误码走 `merr.SegcoreError`。这个约定让 SDK 和端到端测试可以按码分流：2006 不是内部故障，只是用户参数错。

### 注册表本身也只是一个 map

`indexCheckerMgrImpl` 的结构只有两个字段：`checkers map[IndexType]IndexChecker` 和 `once sync.Once`。所有具体 checker 都是无状态的单例，构造器（`newVecIndexChecker`、`newHYBRIDChecker` 等）返回的是接口值，测试和运行期拿到的都是同一批实例。因为无状态，任何并发请求共用同一个 checker 都不会互相污染参数——参数 map 是调用方自己传进来的，校验过程只读不写（除 `FillDimension` 会往调用方的 map 里补 `dim` 这项，这是发生在拿 checker 之前的字段级步骤）。

### 一份参数从入口到内核的字段清单

在 `CreateIndexTask` 里，用户请求的 `extraParams` 与历史字段 `params` 都成了 `[]*commonpb.KeyValuePair`。展平之后 map 里大致有这些键：`index_type` 与 `metric_type` 来自用户；`dim` 来自字段 Schema；`nlist`、`nbits` 一类算法参数来自用户；`index_engine_version` 是 Go 侧按内核版本填入的；`mmap_enabled`、`index_offset_cache_enabled` 属于属性开关。到了 `AdaptIndexType` 里，还会再加 `field_type`、`element_type`、`array_element_type`、`nested`、`is_nested`、`value_type` 这些由字段与元素类型派生的键。两张表名字接近，但一张面向「校验能否建」，一张面向「构建器怎么建」。

<figure class="wiki-viz" data-viz="milvus-icv-matrix" data-kind="matrix-grid" data-title="参数名与合法区间的校验格：每一行都是入口能拦下的规则"></figure>

## 怎么实现的

### 第一步：检查任务 PreExecute 阶段先做粗筛

`CreateIndexTask.PreExecute` 在真正执行前会调 `checkTrain`，`GetChecker(indexType)` 拿不到 checker 就直接报 `invalid index type`。索引名为 HYBRID 时它还在这里把 `bitmap_cardinality_limit`、`hybrid_low_cardinality_index_type`、`hybrid_high_cardinality_index_type` 这些协调层才定的键补进参数，因为用户不允许自己指定这些——源码注释写着 `Does not allow the user to specify the index type for hybrid index. This is by design.`。

### 第二步：类型兼容性由 vecindexmgr 决定

对 `IsVectorType(field.DataType)` 且索引名不是 `AUTOINDEX` 的情况，`checkTrain` 调 `checkVecIndexWithDataType(indexType, effectiveDataType, effectiveElementType)`，这个函数由组合根注入；缺省时用 `defaultVecIndexDataTypeCheck` 保持宽松，只是为了把 CGO 边界留在外面做白盒测试。`ARRAY_OF_VECTOR` 有一个隐蔽分支：当度量不属于 `EmbListMetrics` 时，每个子向量按普通向量独立索引，因此有效数据类型被改成 `elementType`、有效元素类型改成 `None`，这样 `IsDataTypeSupport` 检查的是「HNSW 是否支持浮点向量」而不是「HNSW 是否支持向量数组」。

### 第三步：ValidateFieldIndexParams 做字段级结构检查

它先拒掉三种情况：`IsNestedArrayTypeSchema` 为真的递归数组字段不能建索引、`Array` 且 `ElementNullable` 的字段不能建索引、`ArrayOfVector` 的度量不在元素类型白名单里。然后 `ValidateIndexParamsMapSize` 把所有键值对的 `len(key)+len(value)` 累加，超过 `ProxyCfg.MaxIndexParamsSize` 报 `index params size exceeds limit`。`ValidateWarmupIndexParams` 校验 warmup 策略串。之后才拿 checker。对定长向量字段，`FillDimension` 从 `field.GetTypeParams()` 与 `field.GetIndexParams()` 找 `dim`：Schema 里找不到报 `dimension not found in schema`；用户参数里也给了 dim 而且和 Schema 不一样，报 `dimension mismatch, dimension in schema: X, dimension: Y`；没给就抄进去。

### 第四步：StaticCheck 的白名单

`StaticCheck` 先按 `dataType` 分支：`IsDenseFloatVectorType` 走 `FloatVectorMetrics`；`IsSparseFloatVectorType` 走 `SparseMetrics`，并额外检查 `inverted_index_algo` 是否在六个算法名里；`IsBinaryVectorType` 走 `BinaryVectorMetrics`；`IsIntVectorType` 走 `IntVectorMetrics`；`IsArrayOfVectorType` 调 `ValidateArrayOfVectorMetricType(elementType, false, metric)` 要求浮点、二值、整数各家族自己的度量表。然后从 map 里取 `index_type`，不存在就报 `no indexType is specified`；`vecindexmgr.IsVecIndex(indexType)` 为假就报 `indexType X is not supported`。

### 第五步：CheckTrain 把 map 交给内核

通过白名单后，`StaticCheck` 把 map 转成 `indexcgopb.IndexParams{Params: []*commonpb.KeyValuePair{...}}`，`proto.Marshal` 成字节，调 `C.ValidateIndexParams(cIndexType, cDataType, cElementType, blob, len)`，再 `HandleCStatus`。回到 Go 的 `CheckTrain`，对定长向量字段和元素定长的 `ARRAY_OF_VECTOR`，它再用 `CheckIntByRange(params, DIM, 1, math.MaxInt)` 确认维度能解析且非负——`vecIndexChecker.CheckTrain` 的源码写着报错串 `should be larger than 0 and smaller than math.MaxInt`，虽然实际范围含 1。最后调 `baseChecker.CheckTrain` 收尾。

### 第六步：内核 ConfigCheck 按物理类型选实例

`vector_index_c.cpp` 里，`ValidateIndexParams` 取 `knowhere::Version::GetCurrentVersion().VersionNumber()` 作为版本号，把 `index_type`、版本号、`json`、`error_msg` 传给 `IndexStaticFaced<T>::ConfigCheck`。返回 `knowhere::Status::success` 时 `CStatus` 的 `error_code` 填 `milvus::Success`，消息为空；否则填 `milvus::ConfigInvalid` 并把 `error_msg` 复制出来。这个函数本身不做数值判断——它只是把 Go 的表交给 knowhere 的静态校验入口，由内核决定 `M` 是否过大、`nlist` 是否超过 65536、`nbits` 是否在 1..16。

### 第七步：按索引类型的专有规则

非纯向量索引各自有 checker。`BITMAPChecker.CheckTrain` 对 JSON 字段要求必须有 `json_cast_type`（缺就 `ParameterMissing`）、只允许 `BOOL` 与 `VARCHAR`（否则 `json_cast_type X is not supported for BITMAP index`）、必须有 `json_path`，还要能通过 `checkJSONCastFunction`；非 JSON 字段回到 `scalarIndexChecker.CheckTrain`。`HYBRIDChecker` 对 JSON 允许 `BOOL`、`DOUBLE`、`VARCHAR` 或数组 cast，而且 `bitmap_cardinality_limit` 在 JSON 字段上可选、给了才查 `[1, 1000]`，非 JSON 字段必须给。`BITMAPChecker.CheckValidDataType` 还拒掉主键列——`create bitmap index on primary key not supported`，只允许 bool、整数、字符串、数组字段（数组元素同理）。这些 checker 让「类型匹配」不仅是「索引名已知」，还是「这个字段类型够不够格建这个索引」。

### 第八步：AUTOINDEX 是一个例外

`AUTOINDEXChecker.CheckTrain` 直接返回 `nil`，不检查参数——因为用户给 AUTOINDEX 时只能带 `metric_type`，真正参数由服务端配置在别处展开。`index_params_validation.go` 里的 `AdjustAutoIndexParamsByDataType`、`GetDenseFloatAutoIndexParams`、`GetSparseAutoIndexParams` 和 `PrepareFunctionOutputIndexParams` 负责把 AutoIndex 的配置解析成具体参数：浮点字段按普通或大 topk 集合属性选 `autoIndexConfig.IndexParams` 或 `LargeTopKIndexParams`，稀疏字段按 BM25/IP 选不同配置，二值字段根据 MinHash 函数类型决定是否走 deduplicate 配置。`CheckAutoIndexConfig`（由 `ValidateParamTable` 调用）启动时逐个对配置里的参数调 `CheckAutoIndexHelper` 再走对应 `StaticCheck`，配置不合法就 `panic`——这是配置层面的校验，不是用户请求层面的。

### 第九步：DataCoord 的第二次把关

`ValidateIndexParams(model.Index)` 在 DataCoord 的 `CreateIndex`、`AlterIndex` 路径被调用。它把 `IndexParams`、`UserIndexParams`、`TypeParams` 分别转成 `KeyValuePair2Map`，再检查重复键；然后调 `ValidateMmapIndexParams(indexType, indexParams)`（`mmap_enabled` 解析布尔失败拒绝，为真但索引不支持 mmap 拒绝）与 `ValidateOffsetCacheIndexParams`（`index_offset_cache_enabled` 只有 BITMAP 支持）。这一步不复查数值范围，但确保持久化的规范参数没有重复键、没有把 mmap 开在错误的索引上。

### 第十步：C++ 侧的适配层也做一致性检查

`IndexTypeAdapter.cpp` 的 `AdaptIndexType` 在建索引的 C++ 入口处读取 `request.params` 里的嵌套标志：如果用户显式配置了 `nested` 但和 Schema 推导的值不一致，抛 `DataTypeInvalid`、消息 `configured nested value X disagrees with the schema-derived value Y`。它把 `index_type`、`index_engine_version`、`field_type`、`element_type`、`array_element_type`、`nested`、`is_nested` 写进参数；`value_type` 对 `VECTOR_ARRAY` 取元素类型，其他取字段类型，然后由 `VectorUsesDiskLoad` 决定家族是 `kVectorDisk` 还是 `kVectorMem`。JSON 字段走另一条判断：`RuntimeJsonCastType` 检查 cast 名，`NGRAM` 配 BOOL/DOUBLE 的历史产物在 2.6.0/2.6.1 被接受过，适配层把它们归一成 `INVERTED_INDEX_TYPE`。

### 第十一步：ConfigKnowhere 的进程级初始化

`KnowhereInitImpl(const char* conf_file)` 用 `std::once_flag` 保证只跑一次：设置 BLAS 阈值 16384、early stop 阈值 0，打印版本，装日志；非嵌入式时若有配置文件名则 `gflags::SetCommandLineOption("flagfile", conf_file)`，最后关掉 stdout 缓冲。`KnowhereInitBuildThreadPool`、`KnowhereInitSearchThreadPool`、`KnowhereInitFetchThreadPool`、`KnowhereInitGPUMemoryPool` 在启动阶段被调用，它们的入参来自进程配置而非某个索引的参数表。`EnableKnowhereScoreConsistency` 调 `EnablePatchForComputeFP32AsBF16()`，是一个编译特性开关。这三个版本查询函数 `GetMinimalIndexVersion`、`GetCurrentIndexVersion`、`GetMaximumIndexVersion` 返回版本号整数，给 Go 侧决定「已有索引以哪个版本构建、还能否加载」用。



## 一次操作里数据怎么变

看一次「用户建 HNSW 索引，但混进一个坏参数」的完整路径。

**入口**：请求带 `index_type="HNSW"`、`metric_type="L2"`、`dim=768`、`M=16`、`efConstruction=200`、`nlist=128`。`CreateIndexTask.PreExecute` 调 `checkTrain`。`GetChecker("HNSW")` 返回 `vecIndexChecker`。`vecindexmgr.IsVecIndex("HNSW")` 为真，`IsDataTypeSupport("HNSW", FloatVector, None)` 为真，数据类型检查通过。

**字段级检查**：`ValidateFieldIndexParams` 调 `FillDimension`，Schema 里 `dim=768`，参数里没给，于是写进 map。`ValidateIndexParamsMapSize` 数了一遍字节数，远小于阈值。`checker.CheckValidDataType` 通过。

**Go 白名单**：`StaticCheck` 判断 `IsDenseFloatVectorType` 为真，`CheckStrByValues(params, "metric_type", FloatVectorMetrics)` 里 `"L2"` 命中；`index_type` 键存在且被 vecindexmgr 认识。这个阶段 `nlist` 是否对 HNSW 有意义并不看——白名单只看度量。

**跨语言**：map 转成 `IndexParams{Params: [...]}`，`proto.Marshal` 成 blob，`C.ValidateIndexParams("HNSW", FloatVector, None, blob, len)`。C++ 解析 proto，构造 `json["M"]="16"`、`json["efConstruction"]="200"`、`json["nlist"]="128"` 等键值，`Version::GetCurrentVersion().VersionNumber()` 取出当前版本，调 `IndexStaticFaced<knowhere::fp32>::ConfigCheck("HNSW", version, json, error_msg)`。如果 `nlist` 在这个索引类型下不被接受，`ConfigCheck` 返回非 success，`CStatus` 的 `error_code` 变 `ConfigInvalid`，`error_msg` 是 knowhere 给的具体话。

**回程**：`HandleCStatus` 读到 2006，调 `merr.WrapErrParameterInvalidMsg` 转成 1100 码，创建索引请求失败，错误信息带着内核原话。

**如果全部合法**：`ConfigCheck` 返 success，`HandleCStatus` 返 nil，`ValidateFieldIndexParams` 返 nil，`checkTrain` 返 nil。DataCoord 收下任务后还会调用 `ValidateIndexParams`，再检查一遍三组参数有无重复键——协调层会往规范参数里追加 `index_engine_version`、`mmap_enabled` 之类的键，这一步兜底重复。此后索引进入真实构建，构建器再调 `AdaptIndexType` 这一套。数据在每一步的形态变化：`[]*commonpb.KeyValuePair` → `map[string]string` → protobuf 字节 → `knowhere::Json`（值仍为字符串） → `Knowhere::Config`（内核解析后的强类型配置）→ 成功返回 `nil`。

**如果错误在 Go 层**：比如 `metric_type="HAMMING"` 配浮点字段，`StaticCheck` 的 `CheckStrByValues` 返回 false，立即 `WrapErrParameterInvalidMsg("metric type HAMMING not found or not supported, supported: [L2 IP COSINE]")`，blob 根本不会被序列化，CGO 根本不会被调用。这个分支从「报错更早、不付跨语言成本」的角度看是最优解。

**如果建图参数越界**：比如 `M=4096`，Go 侧白名单不拦，得靠内核 `ConfigCheck` 返回错误再翻成 1100。这正是「参数范围以内核为准」的体现。

**如果参数表本身超长**：比如用户把一整段注释字符串当一个键值塞进去，`ValidateIndexParamsMapSize` 在调用 checker 之前就把总和算出来，超过 `ProxyCfg.MaxIndexParamsSize` 直接拒，报错带着「size exceeds limit」这条嘴——校验链在这里短路，CGO 不会被触碰。

**如果这次建索引只是改了索引名**：`checkTrain` 仍照常走一遍，参数表可能一字未改，但它仍然是本次请求的完整校验。Milvus 不在 Go 侧缓存「上次校验通过」的结论——参数校验是幂等的纯函数，成本远低于维护一份带失效逻辑的缓存。

## 关键取舍

**检查放 Go 侧还是内核。** 白名单、类型兼容这类检查放在 Go 侧，好处是错误信息细、不依赖 CGO 调用、测试可以用纯 Go 跑；代价是常量表要与内核同步维护。数值范围放在内核，好处是单一事实来源、新增索引类型不用改 Go；代价是跨语言边界——参数要序列化、错误码要翻译、真实范围只在测试里以常量的加减一形式出现。

**ConfigInvalid 翻成 ParameterInvalid。** 内核把所有不合法的用户索引参数都报成 `ConfigInvalid(2006)`。`HandleCStatus` 专门把这一种翻译成 1100 码（`invalid parameter` 后缀）。这样做符合 SDK 的期望：用户参数问题应该得到参数错误码而不是内部故障码。代价是信息在翻译中有所损失——具体哪一项越界只留在消息字符串里。

**统一 vecIndexChecker 而非每索引一个 checker。** 所有向量索引共享一个 `vecIndexChecker`，分派留给 `vecindexmgr.IsVecIndex` 与内核的 `ConfigCheck`。好处是新增向量索引时 Go 侧只有注册表要动；代价是 Go 层无法给出像「HNSW 的 M 必须 ≤ 2048」这样的精确错误，只能转述内核的话。

**AUTOINDEX 不校验。** `AUTOINDEXChecker` 是空壳，因为 AUTOINDEX 的具体参数由服务端配置决定，用户只承诺一个度量类型。这把 AUTOINDEX 的校验责任挪到了启动期的 `CheckAutoIndexConfig`（配置不合法就 panic）与运行期 `PrepareFunctionOutputIndexParams`。

**Fail-fast 与未来兼容。** 参数校验尽量前置到 `PreExecute`：数据节点和索引任务不会因为一个非法参数白跑一趟。错误码、报错顺序、名字匹配方式（`GetChecker` 区分大小写）都算公共契约，改动会影响 SDK 的错误处理。

## 边界与常见误解

**误解一：参数校验发生在建完索引或搜索时。** 不是。绝大多数不合法参数在 `CreateIndexTask.PreExecute` 就返回错误；真正建索引的构建器、数据节点都不会被调度。只有 `mmap_enabled` 这类属性键由 DataCoord 的 `ValidateIndexParams` 再查一次。

**误解二：ConfigKnowhere 负责校验索引参数。** 不是。它只做进程启动阶段的一次性全局配置——SIMD 类型、线程池、GPU 内存池、BLAS 阈值。它里面的 `ThrowInfo(ConfigInvalid, ...)` 是给这些全局配置用的，和用户索引的参数表无关。

**误解三：未知参数会被静默忽略。** 不是由 Go 侧作保证。Go 侧的 `StaticCheck` 只查白名单和已知键，未知键是否能过是由内核 `ConfigCheck` 决定的；两者协同，不能只依赖其中一层。

**误解四：数值区间应该以 JSON 报错里的文本为权威。** 以源码常量为准：`HNSWMaxEfConstruction=2147483647`、`HNSWMaxM=2048`、`MaxNList=65536`、`MaxNBits=16`。非法的边界用例在 `hnsw_checker_test.go` 等测试里用「常量减一/加一」构造。`vecIndexChecker.CheckTrain` 里维度报错文字写「smaller than math.MaxInt」但实际 `CheckIntByRange` 用的是 `<=`，边界处按源码逻辑。

**误解五：度量类型不区分大小写。** 区分。`CheckStrByValues` 调用 `funcutil.SliceContain` 做精确匹配，`"ip"` 与 `"IP"` 不通。索引类型名也一样区分大小写——`GetChecker` 靠精确的 map 键查。

**误解六：度量白名单能拦住所有不合法组合。** 不能。Go 侧的 `StaticCheck` 只查度量名是否在对应物理类型的列表里，不检查「这个度量能不能配这个具体索引」——比如 HNSW 配 `COSINE` 是允许的，但稀疏倒排配 `L2` 会被 `StaticCheck` 拒，而 IVF 的 `nlist` 越界则要等内核的 `ConfigCheck` 才报。

**误解七：错误都是 1100 码。** 内核的 `ConfigInvalid` 会翻成 1100，但 `ValidateArrayOfVectorMetricType`、`ValidateWarmupIndexParams` 等 Go 侧函数返回的也是 `WrapErrParameterInvalidMsg`；如果 `IndexStaticFaces::ConfigCheck` 崩了或 proto 解析失败，则走 `merr.SegcoreError`，那是别的码。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/proxy/ddl/task_index.go` | `checkTrain` / `CreateIndexTask.PreExecute` | 建索引入口的粗筛、类型兼容、HYBRID 参数补全 |
| `internal/util/indexparamcheck/index_params_validation.go` | `ValidateFieldIndexParams` / `ExpandIndexParams` / `FillDimension` | 字段级结构校验、参数展平、维度同步 |
| `internal/util/indexparamcheck/vector_index_checker.go` | `vecIndexChecker.StaticCheck` / `HandleCStatus` | 度量白名单、索引名检查、错误码翻译 |
| `internal/util/indexparamcheck/conf_adapter_mgr.go` | `GetChecker` / `registerIndexChecker` | 索引名到 checker 的注册表 |
| `internal/util/indexparamcheck/constraints.go` | `HNSWMaxM` / `MaxNList` / `FloatVectorMetrics` | 合法区间与度量白名单常量 |
| `internal/util/indexparamcheck/hybrid_index_checker.go` | `HYBRIDChecker.CheckTrain` | JSON 与普通字段的 cardinality 校验 |
| `internal/core/src/segcore/vector_index_c.cpp` | `ValidateIndexParams` | 跨语言边界，按类型调内核 `ConfigCheck` |
| `internal/core/src/index/IndexTypeAdapter.cpp` | `AdaptIndexType` | C++ 入口的一致性检查与 family 归一 |
| `internal/core/src/config/ConfigKnowhere.cpp` | `KnowhereInitImpl` / `KnowhereSetSimdType` | 进程级 knowhere 全局配置（非参数校验） |

## 参考

- [Milvus 源码：indexparamcheck](https://github.com/milvus-io/milvus/tree/master/internal/util/indexparamcheck)：`IndexChecker` 接口、各 checker、约束常量与校验入口。
- [Milvus 源码：vector_index_c.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/segcore/vector_index_c.cpp)：`ValidateIndexParams` 及按物理类型分派到 knowhere 的 `ConfigCheck`。
- [Milvus 源码：ConfigKnowhere.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/config/ConfigKnowhere.cpp)：进程级 knowhere 全局配置。
- [Knowhere](https://github.com/milvus-io/knowhere)：`KnowhereConfig` 与 `IndexStaticFaced<T>::ConfigCheck` 的实现方。

## 与主核 / AI 的关系

主核（`engine/db/`）若要接入向量索引参数校验，这份机制给出四条可借鉴经验：

1. **校验分两层、责任分明。** 类型/白名单在宿主语言查，数值范围交给内核库的静态校验入口；Go/C++ 边界只做序列化与错误码翻译。
2. **区间常量集中成规格书。** `constraints.go` 每个常量都有「减一/加一」的负数测试，保证宿主与内核对边界的理解一致。
3. **用户错误的错误码要翻译。** 内核的 `ConfigInvalid` 统一转成 `ParameterInvalid`，让 SDK 能按码区分「用户参数错」与「内部故障」。
4. **全局配置与实例参数分开。** 进程级的线程池、SIMD、内存池配置不应与每个索引的参数校验共享一个入口，否则错误信息与生命周期都会混淆。
