---
project: milvus
feature: knowhere-engine
title: KnowhereEngine：统一向量索引引擎入口
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/index/vector/KnowhereEngine.h
    symbols: [KnowhereEngine, native_index, backing_owner, KnowhereIndexType, Metric, Dim, SetDim, IsEmbeddingList, IsEmptyEmbListIndex, EmptyEmbListOffsets, PrepareVectorSearchParams, KnowhereMmapSupported, DecodeVectorByIdsResult, DecodeEmbListByIdsResult]
  - path: internal/core/src/index/vector/KnowhereEngine.cpp
    symbols: [ValidatePhysicalTypes, ValidateMetricType, IsUnsupportedMemoryCombination, ValidateVersion, CreateTypedIndex, CreateIndex, CreateDataViewIndex, CheckedVectorRowBytes, IsEmbListEngine, PrepareVectorSearchParams, DecodeEmbListByIdsResult]
  - path: internal/core/src/index/vector/VectorDiskBuilder.cpp
    symbols: [KnowhereEngine, engine_, EncodeEmptyEmbeddingOffsets, EnsureOpen, InputSpec, TryReserveBuild]
  - path: internal/core/src/index/vector/VectorMemBuilder.cpp
    symbols: [PrepareInput, CountValidParents, PackValidityBitmap, element_level, embedding_offsets, empty_embedding_list, all_null, BuildIdMapOnly, ValidatePhysicalValues, ValidatePhysicalChunks, vector_bytes_per_element, failed_, sealed_, KnowhereBuildStatusToErrorCode]
  - path: internal/core/src/index/vector/VectorIndexReader.cpp
    symbols: [KnowhereEngine, GetEmbListByIds, EffectiveSearchParams, CalcDistByIDs]
  - path: internal/core/src/index/vector/VectorReaderUtils.h
    symbols: [RetrieveEmbeddingLists, ValidateIdRequest]
  - path: internal/core/src/index/vector/VectorMemLoader.cpp
    symbols: [EmptyEmbeddingListState, DecodeEmptyEmbeddingList]
  - path: internal/core/src/index/vector/VectorDiskLoader.cpp
    symbols: [EmptyEmbeddingList, DecodeEmptyEmbeddingListBytes, DecodeEmptyEmbeddingList, IsValidEmptyEmbeddingListOffsets]
---

# KnowhereEngine：统一向量索引引擎入口

## 先讲个场景

同一个 Milvus 集合可以建不同类型的向量索引：小表用平坦索引、大表用 IVF 倒排、超大表用 HNSW 或 DiskANN，度量可以是 L2、内积、余弦，甚至 embedding-list 的 `MAX_SIM`。如果每种组合都在调用方写一套创建、训练、搜索、删除代码，索引类型一换就要改一遍上层。Milvus 的做法是把 Knowhere 内核包进一个统一门面 `KnowhereEngine`：建索引、查询、取向量都先构造这个引擎，索引类型、度量、维度与物理类型在构造那一刻锁定，上层只见句柄；真正的文件管理、mmap 依赖与类型擦除藏在引擎内部。

这页按 `KnowhereEngine.h` / `KnowhereEngine.cpp`、`VectorDiskBuilder.cpp`、`VectorIndexReader.cpp` 与 `VectorReaderUtils.h` 的真实代码，把这个门面逐层拆开：先看它持有什么、对外暴露什么，再看创建期怎样把非法组合挡在工厂之前，最后看一次查询怎样从引擎走到 Knowhere 内核再返回。深页的重点在「跨边界的每一步」——配置在哪一步转、错误在哪一步暴露、所有权在哪一步交接。

<figure class="wiki-viz" data-viz="milvus-kh-layers" data-kind="arch-layers" data-title="引擎封装层与 Knowhere 内核层的依赖：上层只见三接口、内核藏类型擦除"></figure>

## 一句话职责

`KnowhereEngine` 是向量索引的统一句柄：构造时接收物理类型、元素类型、索引类型、度量、版本与可选的视图/磁盘依赖，立刻用 `CreateIndex` / `CreateDataViewIndex` 建出 `knowhere::Index<knowhere::IndexNode>`；之后自描述（`Metric()` / `Dim()` / `IsEmbeddingList()`）、搜索参数转换（`PrepareVectorSearchParams`）、结果解码（`DecodeVectorByIdsResult` / `DecodeEmbListByIdsResult`）都围绕这个句柄，构建器与查询器只持有它而不碰 Knowhere 工厂。

## 机制是什么

### 句柄持有什么

`KnowhereEngine` 只有几个成员：`backing_owner`（`shared_ptr<const void>`）持有磁盘索引依赖的文件管理与本地文件，`native_index`（`knowhere::Index<knowhere::IndexNode>`）是内核句柄，加上私有的 `index_type_`、`metric_type_`、`dim_`、`physical_type_`、`embedding_list_`、`use_knowhere_build_pool_` 和 `empty_emb_list_offsets_`。注释说明 `backing_owner` 必须声明在 `native_index` 之前——析构时先释放内核节点，再释放它可能还在引用的文件管理/mmap 依赖。这个成员顺序本身就是一条所有权规则。

### 三个构造函数对应三种驻留形态

第一个构造函数只传类型/度量/版本，走 `CreateIndex(..., nullptr, true, true)`——内存索引、检查内存组合、检查版本兼容。第二个多一个 `knowhere::ViewDataOp`，走 `CreateDataViewIndex`：DataView 索引通过 `view_data` 读调用方内存而不是拥有副本，也没有文件管理，服务 build-in-place 与增长段路径。第三个传 `backing_owner` 与 `Pack<shared_ptr<FileManager>>`，走磁盘创建路径：`engine_object` 只在同步 `Create<T>` 调用期间借用，`backing_owner` 则长期保留内核需要的文件管理依赖。三种形态共用同一个类，调用方按驻留方式选构造。

### 自描述接口锁定组合

`KnowhereIndexType()`、`Metric()`、`Dim()`、`PhysicalType()`、`IsEmbeddingList()`、`UseBuildPool()` 都是只读 getter；`SetDim(int64_t)` 是唯一 setter，用于索引还没定型时补维度。`IsEmptyEmbListIndex()` 通过偏移数组是否非空判断是不是「全空列表」索引；`EmptyEmbListOffsets()` 返回常量引用，空时返回一个静态空向量。`SetEmptyEmbListOffsets` 有两个重载：值版本用 `make_shared<const vector<size_t>>(move(offsets))` 发布新代，shared_ptr 版本直接接管。注释强调「setter 发布新代，不能改读者已看到的代」——这是写时复制的不可变发布。

### 类型擦除集中在 `CreateIndex`

`CreateIndex` 先 `ValidatePhysicalTypes`，可选 `ValidateVersion`，再用 `DispatchPhysicalVectorDataType` 按物理类型分派到模板 `CreateTypedIndex<T>`。模板内部再校验度量、检查不支持的内存组合，最后调 `IndexFactory::Instance().Create<T>(index_type, version[, engine_object])`。`T` 是 `float` / `bin1` / `float16` / `bfloat16` / `int8` / `sparse_u32_f32` 之一，在这一点被擦除；上层只与 `Index<IndexNode>` 打交道。`CreateDataViewIndex` 把 `ViewDataOp` 打包成 `knowhere::Pack` 再复用 `CreateIndex`，不另开一套工厂调用。

### 组合校验前置到创建期

`ValidatePhysicalTypes` 只接受六种物理向量类型，元素类型必须是 `NONE` 或与物理类型一致，稀疏向量不能做 embedding-list 元素。`ValidateMetricType<T>` 按 `T` 选 `IsBinaryVectorMetricType` / `IsIntVectorMetricType` / `IsFloatVectorMetricType`：二值向量配汉明/杰卡德，浮点向量配 L2/IP/余弦/BM25/MAX_SIM 系列，各走各的合法表。`IsUnsupportedMemoryCombination` 再拦两类特例：`INDEX_FAISS_BIN_IVFFLAT` 配 L2、以及稀疏索引配 L2/余弦/汉明/杰卡德/子结构等度量。这些检查全在构造时跑，非法组合在那一刻就抛 `DataTypeInvalid` 或 `MetricTypeInvalid`，不会拖到搜索时。

### 工厂失败也要分类

`CreateTypedIndex` 处理三层失败：工厂返回 `expected` 无值时，按 status 映射错误码（`invalid_index_error` 映射成 `Unsupported`）；`Node() == nullptr` 时抛 `MemAllocateFailed`——注释点明 `Index<T>::Create` 用 `new(std::nothrow)`，工厂把空指针当成功 expected 返回，这层必须补检查。成功时 `std::move(created.value())` 把句柄交给调用方。错误分类保留在源码边界，上层看到的是稳定的 Milvus 错误码而不是 Knowhere status。

### 搜索参数转换是唯一的配置入口

`PrepareVectorSearchParams(params)` 从 `VectorSearchParams` 取 `search_params_`，写 `METRIC_TYPE` 与 `TOPK`，若 trace 上下文有 id 再补 `TRACE_ID` / `SPAN_ID` / `TRACE_FLAGS`，返回内核配置对象（`knowhere::Json` 是它在文件里的类型名）。`EffectiveSearchParams` 在查询器里用 `engine.Metric()` 覆盖请求的度量，再叠增长段默认参数与少量覆盖键——也就是说「创建时锁定的度量」在查询配置里说话，请求不能临时改。这条往返图要画清：参数先转配置，再调内核搜索，配置错在这一步暴露。

### 结果解码也归门面

`DecodeVectorByIdsResult<T>` 从 result 读 `rows` / `dim` / tensor，按 `CheckedVectorRowBytes<T>` 算行字节（二值向量要求维度被 8 整除），`CheckedPayloadBytes` 防溢出，再 `FastMemcpy` 到 `vector<uint8_t>`。`DecodeEmbListByIdsResult<T>` 读 `EMB_LIST_OFFSET`，校验从 0 开始且单调，按偏移末尾算总字节，同样拷出。文件末尾对五种物理类型显式实例化两个模板——这是类型擦除的另一面：编译期展开，运行期无分支。

<figure class="wiki-viz" data-viz="milvus-kh-matrix" data-kind="matrix-grid" data-title="索引类型与度量组合的合法性矩阵：非法组合创建期拒绝"></figure>

## 数据结构长什么样

### `KnowhereEngine` 的成员布局

按声明顺序：`backing_owner`、`native_index` 是公开成员；`index_type_`、`metric_type_`、`dim_`、`physical_type_`、`embedding_list_`、`use_knowhere_build_pool_`、`empty_emb_list_offsets_` 是私有成员。`empty_emb_list_offsets_` 是 `shared_ptr<const vector<size_t>>`，不可变代，读者拷贝句柄时共享同一代。拷贝构造是 default，拷贝赋值被 delete，移动构造是 default，移动赋值手工实现——移动赋值里先清空自己的 `native_index` 与 `backing_owner`，再逐个 move 对方的成员，避免旧句柄还持有已转移的资源。

### `IndexVersion` 与版本兼容

`ValidateVersion` 用 `knowhere::Version::VersionSupport(Version(version))` 检查版本，错误信息带上当前 knowhere 版本。磁盘创建路径传 `check_compatible = false`，因为磁盘索引自带版本元数据，创建句柄时不必再按当前版本校验；内存路径传 true。这个差异让「加载老索引」与「新建索引」走不同的兼容策略。

### 搜索配置快照

`PrepareVectorSearchParams` 返回的配置对象是一次搜索的配置快照。它带度量、top-k 与可选 trace 字段；`search_params_` 里的其他键原样保留。配置一旦交给 `native_index.Search` 就不再改——查询器里的 `EffectiveSearchParams` 只负责产出这份配置，不改引擎状态。

### `DataSetPtr` 结果

`DecodeVectorByIdsResult` / `DecodeEmbListByIdsResult` 消费 `knowhere::DataSetPtr`。向量结果用 `GetTensor()` 拿连续数据，embedding-list 结果还用 `Get<const size_t*>(EMB_LIST_OFFSET)` 拿分段偏移。两类结果都先校验指针非空、行数与维度合法，再按字节宽度解码，把 Knowhere 的原始数据集翻成 Milvus 侧的 `vector<uint8_t>`（embedding-list 还带 `vector<size_t> offsets`）。

### `VectorSearchParams` 与覆盖键

查询器的 `EffectiveSearchParams` 先用 `index_->growing_search_defaults_` 覆盖 `search_params_`，再对 `kGrowingQueryOverrides` 列出的键按请求值覆盖回；BM25 度量还要从请求里取 `BM25_AVGDL`。这组覆盖逻辑让增长段搜索参数可配、但度量始终由引擎锁定。

### `vector_bytes_per_element` 与字节宽度

解码结果时要按物理类型算每行字节数，这个换算收敛在 `CheckedVectorRowBytes<T>(dim)`：浮点类型返回 `dim × sizeof(float)`，float16/bfloat16 按各自宽度，int8 按一字节，二值类型要求维度能被 8 整除并返回 `dim / 8`。`CheckedPayloadBytes(row_bytes, rows)` 再做一次乘法溢出检查。这段换算与构建侧 `vector_bytes_per_element(element_type, dim)` 是同一个不变量的两处应用——一处算内存布局、一处校验内核返回的数据大小，保证「送进去的分片宽度」与「取回来的字节宽度」对得上。

### `use_knowhere_build_pool_` 的资源语义

`UseBuildPool()` 暴露的是「是否用 Knowhere 构建线程池」这一标志，默认 true。三个构造函数都接收它并原样保存，构建侧据此决定把建索引任务交给 Knowhere 的线程池还是调用方自己的执行资源。这个标志不参与索引类型/度量的合法性校验，只影响构建期的资源归属——把它放在引擎里而不是散落在各构建器，避免同一索引在不同调用点用不同线程池。

<figure class="wiki-viz" data-viz="milvus-kh-seq" data-kind="sequence-diagram" data-title="查询从引擎到内核再返回的往返：参数先转配置，再调内核搜索"></figure>

## 怎么实现的

### 第一步：调用方构造引擎

构建器（如 `VectorDiskBuilder`）或查询器持有 `KnowhereEngine` 实例。构造时传入物理类型、元素类型、索引类型、度量、版本，以及按驻留形态附加的 `ViewDataOp` 或 `backing_owner + Pack<FileManager>`。这一步就把「索引类型、度量、维度」三元组定下来——`dim_` 初值 0，可由 `SetDim` 在后续定型，之后不再改。

### 第二步：物理类型校验

`ValidatePhysicalTypes(physical_type, elem_type)` 的 switch 只放行 `VECTOR_FLOAT` / `VECTOR_BINARY` / `VECTOR_FLOAT16` / `VECTOR_BFLOAT16` / `VECTOR_INT8` / `VECTOR_SPARSE_U32_F32`；其他值抛 `DataTypeInvalid`。元素类型若是 `NONE`（普通向量）或与物理类型一致才合法；稀疏向量做元素直接抛 `Unsupported`。这一步拦的是「组合在类型层面就不可能」。

### 第三步：版本兼容校验

内存路径调 `ValidateVersion(version)`，用 `Version::VersionSupport` 检查索引版本是否被当前 knowhere 支持。磁盘路径跳过这一步（`check_compatible = false`），因为磁盘索引带的版本元数据由加载器另行处理。版本校验的位置差异反映了「新建」与「加载」的不同生命周期。

### 第四步：度量按物理类型分派校验

`CreateIndex` 调 `DispatchPhysicalVectorDataType(physical_type, lambda)`，按类型实例化 `CreateTypedIndex<T>`。模板里 `ValidateMetricType<T>` 用 `if constexpr` 按 `T` 选合法度量表：二值走 `IsBinaryVectorMetricType`，int8 走 `IsIntVectorMetricType`，其余走 `IsFloatVectorMetricType`。任何不匹配抛 `MetricTypeInvalid`，错误信息带物理类型名与度量名。

### 第五步：内存组合特例拦截

`IsUnsupportedMemoryCombination(index_type, metric_type)` 再挡两类：二进制 IVF flat 配 L2，以及稀疏倒排 / WAND 配若干非法度量。这个检查只在内存路径启用（`reject_memory_combination = true`），磁盘路径不拦——因为磁盘索引的度量能力由加载时的配置决定。特例表是硬编码的，新增组合要在这里登记。

### 第六步：工厂创建与句柄检查

`CreateTypedIndex` 调 `IndexFactory::Instance().Create<T>`：无 `engine_object` 时两参数版本，有则三参数版本（把 ViewData pack 或磁盘 FileManager pack 传进去）。返回的 `expected` 无值时映射错误码；有值但 `Node() == nullptr` 时抛 `MemAllocateFailed`；都通过才 `move` 出句柄。调用方拿到的是 `Index<IndexNode>`，不知道 `T` 是什么——类型擦除在这里完成。

### 第七步：embedding-list 标志在构造期锁定

三个构造函数都用 `embedding_list_(IsEmbListEngine(elem_type, metric_type_))` 初始化成员。`IsEmbListEngine` 要求 `elem_type != NONE` 且 `get_el_metric_type(metric_type).has_value()`。这个标志之后只读，决定 `IsEmbeddingList()` 返回什么、取回路径是否允许 embedding-list 解码。构造期锁定意味着换度量必须重建引擎，不能在已有索引上切换。

### 第八步：拷贝、移动与空列表偏移的代管理

拷贝构造按位拷贝所有成员（共享 `backing_owner`、intrusive knowhere 句柄、`empty_emb_list_offsets_` 的同一代）；移动赋值手工逐个转移并先清空自己旧资源。`SetEmptyEmbListOffsets` 值版本新建 `shared_ptr<const vector<size_t>>` 发布新代，老读者手里仍拿旧代——写时复制让「读者正在用的偏移表不会被改」。这是查询与构建并发时的关键安全边界。

### 第九步：查询器取引擎并生成配置

`VectorIndexReader` 通过 `GetEngine()` 拿 pin 住的引擎句柄，调 `EffectiveSearchParams(engine, params)` 生成有效参数：度量强制用 `engine.Metric()`，增长段默认参数与覆盖键按需叠加。再调 `PrepareVectorSearchParams` 把配置转成内核配置对象。这一步是「参数 → 配置」的唯一转换点，度量不匹配或 trace 字段非法都会在这里暴露。

### 第十步：调内核搜索并解码结果

引擎的 `native_index` 执行搜索/取回，返回 `DataSetPtr`。取 embedding-list 时走 `GetEmbListByIds`：按 `engine.PhysicalType()` 分派到 `RetrieveEmbeddingLists<T>`，后者先断言 `engine.IsEmbeddingList()`，校验 id 请求，调 `native_index.GetEmbListByIds(dataset, metric_type)`，再用 `DecodeEmbListByIdsResult<T>` 解码。空列表索引走 `IsEmptyEmbListIndex()` 分支：用 `EmptyEmbListOffsets()` 与 `IsRowValid` 校验逻辑 id，结果偏移全 0。取普通向量则走 `DecodeVectorByIdsResult<T>`，按行字节宽度解码。

### 第十一步：`CalcDistByIDs` 与 mmap 能力查询

`VectorIndexReader::CalcDistByIDs` 把查询数据集、位图、标签数组交给 `engine.native_index.CalcDistByIDs`，`KnowhereMmapSupported(index_type)` 用 `IndexFactory::FeatureCheck(index_type, MMAP)` 查询某索引是否支持 mmap。两者都是「上层只见门面、能力查询也走门面」的例子：调用方不直接问 Knowhere 工厂，而是问引擎。

### 第十二步：构建侧复用同一引擎

`VectorDiskBuilder` 构造时 `engine_ = std::make_unique<KnowhereEngine>(PhysicalVectorDataType<T>(), elem_type, index_type, metric_type, version, ...)`，把 `EMB_LIST` 写进配置，按 `engine_->IsEmbeddingList()` 决定空列表发布分支。构建与查询共用同一封装：同一套组合校验、同一套类型擦除、同一套 embedding-list 判定。这正是「构建与查询共用同一引擎入口」的完整含义——不是共用一个函数，而是共用一套不变量与错误分类。

### 第十三步：`PrepareInput` 在构建前归一输入

`VectorMemBuilder.cpp` 的 `PrepareInput(logical_rows, physical_rows, parent_validity, embedding_offsets, has_scalar_fields, elem_type, expected_rows, build_params, engine)` 是构建侧把批次交给引擎前的归一化关卡。它先从 `engine.IsEmbeddingList()` 取模式，再算 `element_level = elem_type != NONE && !embedding_list`——和 `IsEmbListEngine` 的判定互补：元素类型非空但不是 embedding-list 模式时，按元素级普通向量输入处理。这一步把「引擎锁定的模式」翻译成「这一批输入该怎么解释」，构建与查询因此走同一套模式语义。

### 第十四步：embedding-list 输入的偏移不变量

`PrepareInput` 在 embedding-list 分支断言四条：不能带标量字段（`!has_scalar_fields`）、必须有 `embedding_offsets`、`offsets.size() == valid_parents + 1`（有效父行数加一）、`offsets.front() == 0 && is_sorted && offsets.back() == physical_rows`。`valid_parents` 由 `CountValidParents(logical_rows, parent_validity)` 数出。这四条把「父行 → 子向量分段」的映射卡死：偏移表必须是从 0 开始、单调、终点等于物理向量数的前缀和，且长度恰好覆盖每个有效父行。任何一条不满足就在构建期抛错，不会把错位分段送进内核。普通向量分支则反向断言「不带偏移」且 `valid_parents == physical_rows`，两条分支互斥。

### 第十五步：可空父行的有效性位图

`PrepareInput` 若 `parent_validity` 存在，就用 `PackValidityBitmap(parent_validity, logical_rows)` 打包一张 LSB-first 的 `validity_bitmap`，并记 `nullable = true`；若构建参数带 mmap 标志，还要求 `local_dir` 存在并生成 `NullableMmapOptions`。注释强调这张位图必须活得比所有挂过它的 `Build`/`Add` 调用久，因为 knowhere 的 `IdMapData::FromValidBitmap` 只是视图它、不拷贝。这是门面与内核之间的一条生命周期契约：`validity_bitmap` 存在 `PreparedInput` 里、随批次存活，而不是临时栈对象。`all_null = parent_validity && valid_parents == 0`、`empty_embedding_list = embedding_list && !all_null && physical_rows == 0` 两个标志在这里定型，决定后续走哪种发布分支。

### 第十六步：空列表索引的偏移编码

磁盘构建侧 `EncodeEmptyEmbeddingOffsets(dim, offsets)` 先 `IsValidEmptyEmbeddingListDimension(dim)` 与 `HasValidEmptyEmbeddingListBounds(offsets)` 双重校验，再按 `GetEmptyEmbeddingListPayloadSize(offsets.size())` 分配字节，用 `ToValidDataCount(offsets.size())` 算 wire 上的有效数据数，最后 `EncodeEmptyEmbeddingListPayload(bytes.data(), dim, wire_count, offsets)`。加载侧 `VectorDiskLoader.cpp` 的 `DecodeEmptyEmbeddingListBytes` / `DecodeEmptyEmbeddingList` 解出偏移后会检查 `IsValidEmptyEmbeddingListOffsets`（含 front==0 与单调），不合法就按坏数据处理。这条编解码链与 `KnowhereEngine::SetEmptyEmbListOffsets` 的不可变代配合：构建期编码偏移、加载期解码成 `shared_ptr<const vector<size_t>>` 发布，读者拿到的永远是完整一代，不会出现半套偏移。

### 第十七步：磁盘构建的依赖注入

`VectorDiskBuilder` 构造函数用 `LocalDirectory::CreateOwned(local_dir, "vector_disk_XXXXXX", "vector disk")` 建本地目录，再包成 `VectorDiskBuildFileManager` 与 `shared_ptr<FileManager>`，通过 `knowhere::Pack` 传给 `KnowhereEngine` 的第三个构造函数。这里正好印证了前面对 `backing_owner` 与 `engine_object` 的区分：`file_manager_` 作为 `backing_owner` 长期持有，pack 只是创建时的临时参数。构造完再用 `engine_->SetDim(dim)` 定型——`dim < 0` 或稀疏类型以外的 `dim == 0` 都抛 `ConfigInvalid`，把维度错误挡在创建期。

### 第十八步：`EnsureOpen` 的状态闸

`VectorDiskBuilder::EnsureOpen(operation)` 要求 `!failed_`、`!sealed_`、`engine_ != nullptr` 三条都成立，否则抛错。失败过的构建器不能续用、封存过的构建器不能改写、`engine_` 缺失时任何操作都拒绝。这与引擎「组合构造期锁定」一脉相承：门面把状态机也收在自己这一层，调用方只见 `Build` / `InputSpec` / `TryReserveBuild` 等动作，状态合法性统一由 `EnsureOpen` 守卫，不在每个动作里各写一遍。

### 第十九步：能力查询与输入推导都过门面

`InputSpec()` 把 `build_params_` 与 `engine_->native_index` 交给 `vector_builder::DeriveInputSpec`，`TryReserveBuild(shape)` 交给 `vector_builder::TryReserveBuild`，`KnowhereMmapSupported(index_type)` 用 `IndexFactory::FeatureCheck(index_type, MMAP)`。三者都从引擎句柄出发，不让调用方直接摸工厂。把「这个索引需要什么输入 / 能预留多少空间 / 是否支持 mmap」这类能力问题留在门面，换索引类型时调用方代码不动——这是 arch-layers 图里「上层只见三接口」在具体方法上的落地。

### 第二十步：维度定型的一次性

构建侧 `SetDim` 只在维度尚未确定时写入：`input_dim == 0` 时把 `engine.Dim()` 设为输入维度，否则断言 `input_dim == engine.Dim()` 必须相等。查询侧 `EffectiveSearchParams` 强制用 `engine.Metric()`，两侧都体现同一原则——「创建时锁定、之后只读」。维度与度量这两类最容易被误改的属性，被分散在构建期的 `SetDim` 与查询期的 `Metric()` 覆盖两处守住，运行时不存在「配置和索引对不上」的中间态。

### 第二十一步：可空索引的 IdMap 只发布一次

`VectorMemBuilder.cpp` 的 `BuildIdMapOnly(engine, prepared, logical_rows, build_params, is_sparse)` 处理「可空但没有数据」的索引：它先断言 `prepared.nullable`，生成一个 0 行的 dataset，把 `prepared.IdMapDataFor(logical_rows, true)` 塞进去，再调 `engine.native_index.Build(dataset, config, engine.UseBuildPool(), prepared.options)`。注意这里也走 `engine.UseBuildPool()`——构建线程池的选择从引擎成员传入，不在调用点散落。建完再用 `ValidCount()` 读回有效父行数，断言它等于 `prepared.valid_parents`。这条路径证明「引擎门面」不仅服务正常建索引，也服务只发布有效性映射的特殊构建，且线程池与句柄都复用同一套。

### 第二十二步：物理值的字节宽度校验

`ValidatePhysicalValues<T>(input, type)` 用 `vector_bytes_per_element(type, input.dim)` 算单行字节数，再经 `CheckedBytes(physical_rows, row_bytes, ...)` 得到期望总字节，断言它能被 `sizeof(T)` 整除、再除以 `sizeof(T)` 得期望值个数，最后核对 `input.physical_values.size() == expected_values`。稀疏 `T` 走 `if constexpr` 单独分支，只断言行数相等。这段校验把「维度 × 每行字节 × 行数」三者的乘积关系卡死：任何一处溢出或不对齐都在交给内核前抛错，和 `CheckedVectorRowBytes` / `CheckedPayloadBytes` 在结果解码侧的校验是同一组不变量的正反两面。

### 第二十三步：分批输入的块对齐

`ValidatePhysicalChunks<T>(input, type)` 先算 `row_values = row_bytes / sizeof(T)`（断言整除且 >0），再逐块检查 `chunk.size() % row_values == 0`（每块必须是整行），把每块行数累加进 `total_rows` 并断言 `total_rows == input.physical_rows`。累加时用 `std::numeric_limits<int64_t>::max() - total_rows` 防溢出。这与 `VectorArrayChunk` 构造期的 `physical_count` 校验同源：分块输入不能出现「半行」，否则送进内核的数据会错位。引擎门面把这些校验收在构建器里，调用方只负责提供 `(physical_values / physical_chunks, dim, type)` 三件套。

### 第二十四步：`DeriveInputSpec` 与预留的入口

`InputSpec()` 与 `TryReserveBuild(shape)` 最终都委托 `vector_builder` 命名空间：`DeriveInputSpec(build_params_, engine_->native_index)` 从建索引参数与内核句柄推导输入规格，`TryReserveBuild(engine_->native_index, build_params_, shape)` 按规格预留资源。两者都把 `native_index` 作为入参，说明「能力查询」也需要门面持有的内核句柄——调用方不知道内核是什么类型，只把引擎交出去。这与 `KnowhereMmapSupported` 用 `FeatureCheck` 查询能力是同一种委托模式：门面负责「持有并暴露句柄」，具体推导/预留逻辑交给专门的工具函数。

### 第二十五步：预留、失败与封存三种状态的分流

`TryReserveBuild(shape)` 返回布尔值表示这次构建能否按给定形状预留资源，它先过 `EnsureOpen("reserve")`，再把 `native_index`、`build_params_` 与 `shape` 一起交给工具函数。真正的 `Build(input)` 则过 `EnsureOpen("build")`，并在开头就把 `sealed_ = true` 置上——构建一旦开始就不再接受后续输入。`failed_` 与 `sealed_` 两个标志把构建器切成「可继续、已失败、已封存」三种状态，失败与封存都不可再写。`BuildIdMapOnly` 里若内核 `Build` 返回非 success，就把 status 经 `KnowhereBuildStatusToErrorCode` 翻成本仓错误码抛出，而不是静默吞掉——这与 `CreateTypedIndex` 对工厂失败的分类是同一种「跨边界必分类」纪律，只是发生在构建期而不是创建期。

## 一次操作里数据怎么变

看一次 HNSW + 余弦查询的完整往返。

**构造**：物理类型 `VECTOR_FLOAT`，元素类型 `NONE`，索引类型 `HNSW`，度量 `COSINE`，版本 V。`ValidatePhysicalTypes` 放行浮点；`ValidateVersion` 检查版本；`CreateIndex` 分派到 `CreateTypedIndex<float>`；`ValidateMetricType<float>` 用 `IsFloatVectorMetricType(COSINE) = true` 放行；`IsUnsupportedMemoryCombination(HNSW, COSINE) = false`；`IndexFactory::Create<float>(HNSW, version)` 成功，`Node() != nullptr`；`embedding_list_ = false`（元素类型 NONE）。引擎记住这些值，`SetDim(768)` 定型。

**配置**：`VectorSearchParams` 带 `search_params_ = {ef: 64}`、`metric_type_ = "COSINE"`、`topk_ = 10`。`EffectiveSearchParams` 用 `engine.Metric()`（COSINE）覆盖请求度量，叠增长段默认参数；`PrepareVectorSearchParams` 产出内核配置对象（含 metric_type、topk、ef 与 trace 字段）。

**调用**：`native_index.Search(dataset, config)` 在 Knowhere 内核里跑 HNSW。Milvus 不碰内核实现——只保证送进去的配置合法、句柄有效。

**返回**：结果 `DataSetPtr` 带 top-10 的 tensor 与 ids。`DecodeVectorByIdsResult<float>` 读 `rows=10`、`dim=768`，`CheckedVectorRowBytes<float>(768)=3072`，`CheckedPayloadBytes(3072,10)=30720`，从 tensor 拷出 30720 字节返回。若用户请求的是 embedding-list 索引且 `GetEmbListByIds`，则走 `DecodeEmbListByIdsResult<float>`，先校验 `EMB_LIST_OFFSET` 从 0 单调，再按偏移解码。

**错误路径**：把度量写成二值索引不支持的 `COSINE`，`ValidateMetricType<bin1>` 在构造期就抛 `MetricTypeInvalid`；把工厂返回的节点做成空指针，`Node() == nullptr` 检查抛 `MemAllocateFailed`；把版本设成不支持的版本，`ValidateVersion` 抛断言错误。三种错误都在「构造期或配置转换期」暴露，不会拖到搜索中途。

**换度量的代价**：同一批数据想从 `COSINE` 改成 `L2`，必须重新 `CreateIndex`——因为 `Metric()`、`embedding_list_` 与内核索引都在构造期定型，`EffectiveSearchParams` 又强制用 `engine.Metric()` 覆盖请求。旧引擎句柄不能「改个配置继续用」，这是组合前置校验换来的确定性：运行时不存在度量与索引不匹配的状态。

**DataView 路径的差异**：增长段用第二个构造函数，传进 `ViewDataOp`，`CreateDataViewIndex` 把操作打包成 `Pack` 交给工厂。这条路径读调用方内存而不拥有副本、也没有文件管理——构建与查询共享同一个引擎类型，但资源所有权完全不同。调用方必须保证 `view_data` 指向的内存在引擎使用期间有效，这是「借用」换来的零拷贝。

**磁盘路径的借用边界**：第三个构造函数里 `engine_object` 只在同步 `Create<T>` 调用期间借用，`backing_owner` 才长期持有文件管理与本地文件依赖。注释特意区分这两者：前者是「创建时的临时参数」，后者是「内核整个生命周期的依赖」。把两者混成一个 shared_ptr 会让临时对象被无故延长生命周期，或让真正需要的依赖提前释放——引擎用两个独立参数把这个边界写死在接口上。

## 关键取舍

**一个门面包三种驻留。** 内存、DataView、磁盘三个构造函数复用同一个 `KnowhereEngine`。收益是调用方只认一个类型；代价是构造逻辑有三条分支，错误路径要分别测。

**组合校验前置。** 类型、版本、度量、内存组合四道检查全在构造期。收益是搜索时只处理合法组合；代价是换索引/度量必须重建引擎，不能热切换。

**类型擦除集中一处。** `DispatchPhysicalVectorDataType` 把类型分派收在 `CreateIndex` 与解码模板里。收益是上层不写 T；代价是六种物理类型都要显式实例化，`Decode*` 模板末尾的实例化列表要随新类型更新。

**所有权显式排序。** `backing_owner` 声明在 `native_index` 之前，析构顺序写进成员声明顺序。收益是内核节点先释放、依赖后释放；代价是维护者必须理解这个隐式顺序，移动赋值里也要手工维持。

**不可变偏移代。** `empty_emb_list_offsets_` 用 `shared_ptr<const vector<size_t>>` 发布。收益是读者拿到的代不会被写者改；代价是每次发布分配一个新 vector，写频繁时要多一次拷贝。

**能力查询走门面。** `KnowhereMmapSupported` 用 `FeatureCheck` 把能力查询留在引擎层。收益是调用方不直接依赖工厂；代价是每种新能力都要在门面加一个包装函数。

## 边界与常见误解

**误解一：`KnowhereEngine` 自己实现距离计算。** 不实现。它是句柄与校验层，`native_index` 才是 Knowhere 内核节点；搜索、建图、量化都在内核里，门面只做入口校验、配置转换与结果解码。

**误解二：查询可以临时改度量。** 不行。`EffectiveSearchParams` 用 `engine.Metric()` 覆盖请求的 `metric_type_`；度量在构造期锁定，换度量必须重建引擎与索引。

**误解三：拷贝引擎会复制索引数据。** 不会。拷贝构造共享 intrusive knowhere 句柄与 `backing_owner`，偏移表也共享同一代；只有 `vector<size_t>` 的 setter 会发布新代。注释明确「不复制索引数据或 O(rows) 偏移数组」。

**误解四：磁盘创建路径也检查版本兼容。** 不检查。第三个构造函数传 `check_compatible = false`，磁盘索引的版本由加载器另行处理；只有内存路径在 `CreateIndex` 里 `ValidateVersion`。

**误解五：`SetDim` 可以随便改维度。** 只能在索引定型前用。维度一旦交给索引内核就锁定；`SetDim` 是给「构造时还不知道维度」的路径补值，不是热修改接口。

**误解六：稀疏向量能做 embedding-list 元素。** 明确禁止。`ValidatePhysicalTypes` 对 `elem_type == VECTOR_SPARSE_U32_F32` 抛 `Unsupported`，`RetrieveEmbeddingLists<T>` 的稀疏特化也是编译期删除。

**误解七：工厂失败都归成同一种错误。** 不是。`invalid_index_error` 映射成 `Unsupported`，其他 status 经 `KnowhereStatusToErrorCode` 分类，`Node() == nullptr` 单独映射 `MemAllocateFailed`。错误分类刻意保留在边界，不能笼统吞掉。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/index/vector/KnowhereEngine.h` | `KnowhereEngine` / `native_index` / `backing_owner` | 门面句柄的成员布局、自描述与偏移代发布 |
| `internal/core/src/index/vector/KnowhereEngine.cpp` | `CreateIndex` / `CreateTypedIndex` / `ValidateMetricType` | 校验、类型擦除创建与错误分类 |
| `internal/core/src/index/vector/VectorDiskBuilder.cpp` | `engine_` / `KnowhereEngine` | 构建侧复用引擎并发布空列表偏移 |
| `internal/core/src/index/vector/VectorIndexReader.cpp` | `EffectiveSearchParams` / `GetEmbListByIds` | 查询侧取引擎、覆盖度量与取回分段 |
| `internal/core/src/index/vector/VectorReaderUtils.h` | `RetrieveEmbeddingLists` / `ValidateIdRequest` | embedding-list 取回的断言、解码与稀疏拒绝 |
| `internal/core/src/index/vector/VectorMemLoader.cpp` | `EmptyEmbeddingListState` / `DecodeEmptyEmbeddingList` | 全空列表索引的加载态解码 |

## 参考

- [Milvus 源码：KnowhereEngine.h](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/vector/KnowhereEngine.h)：门面句柄的成员、构造函数与自描述接口。
- [Milvus 源码：KnowhereEngine.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/vector/KnowhereEngine.cpp)：组合校验、类型擦除创建、配置转换与结果解码。
- [Milvus 文档：索引说明](https://milvus.io/docs/index-explained.md)：用户侧索引类型、度量与选型原则。

## 与主核 / AI 的关系

主核（`engine/db/`）若接入第三方索引库，Milvus 的 `KnowhereEngine` 提供五条可借鉴经验：

1. **用门面封装第三方内核。** 上层只持有引擎句柄、只见建/搜/删接口，内核的类型擦除与工厂调用集中在门面内；换索引类型不动调用方。
2. **组合校验前置到构造期。** 类型、版本、度量、能力特例在创建时就挡住，错误以本仓错误码暴露；不要让非法配置拖到查询中途。
3. **成员声明顺序表达所有权。** 依赖对象先声明、内核句柄后声明，析构顺序自然正确；移动赋值里显式清空旧资源，避免半转移状态。
4. **配置转换单一入口。** 搜索参数到内核配置的转换只在一处做，度量由引擎锁定、请求不能临时改；配置错在这一步暴露，排查路径短。
5. **不可变代管理共享状态。** 读者共享的偏移表用 `shared_ptr<const T>` 发布，写者发布新代而不是原地改；并发读不锁也能拿到一致快照。
