---
project: milvus
feature: index-type-spectrum
title: 索引类型谱系：Flat、IVF、HNSW 与量化索引
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/index/vector/VectorFamilyTest.cpp
    symbols: [Profiles, INDEX_FAISS_IDMAP, INDEX_FAISS_IVFFLAT, INDEX_FAISS_IVFPQ, INDEX_FAISS_IVFSQ8, INDEX_HNSW, NLIST, NPROBE, EF, EFCONSTRUCTION]
  - path: internal/core/src/index/vector/VectorDiskBuilder.cpp
    symbols: [INDEX_DISKANN, VectorDiskBuilder, EnsureOpen]
  - path: internal/core/src/index/IndexTypeAdapter.cpp
    symbols: [AdaptIndexType, VectorUsesDiskLoad, INDEX_TYPE, AdaptedIndexType, families]
  - path: internal/core/src/common/Types.h
    symbols: [IndexType, IndexIsSparse, IsFloatVectorMetricType, IsBinaryVectorMetricType]
  - path: internal/core/src/index/vector/KnowhereEngine.cpp
    symbols: [ValidateMetricType, IsUnsupportedMemoryCombination, DispatchPhysicalVectorDataType, CreateTypedIndex, KnowhereMmapSupported]
  - path: internal/core/src/index/vector/KnowhereEngine.h
    symbols: [KnowhereEngine, native_index, KnowhereIndexType, Dim, Metric, PrepareVectorSearchParams]
---

# 索引类型谱系：Flat、IVF、HNSW 与量化索引

## 先讲个场景

用户在 Milvus 里建集合、插入向量，到了建索引这一步会面对一串名字：`FLAT`、`IVF_FLAT`、`IVF_PQ`、`HNSW`、`DISKANN`，还有二值和稀疏向量各自的一套。这些名字不是随便起的——它们对应完全不同的数据结构：有的把原始向量一条条存着每次全比，有的先聚类再只搜几个桶，有的建一张分层近邻图做游走，有的把向量压成短码省内存。选错了，小表可能多花冤枉钱建索引，大表可能慢到不可用。Milvus 的做法是把用户写的索引名转成一份 Knowhere 内核参数，由 `KnowhereEngine` 按物理类型、度量与版本把请求交给对应内核。

这页按 `VectorFamilyTest.cpp` 的 `Profiles()`、`IndexTypeAdapter.cpp` 的 `AdaptIndexType`、`Types.h` 的度量判定、`KnowhereEngine.cpp` 的校验与创建路径，把这个谱系逐格拆开。重点不在每个内核的算法细节——那属于 Knowhere——而在 Milvus 这一侧：哪些索引类型真实存在、它们各带什么参数、用户选的名字怎么映射到家族与内核、以及选型时召回和空间各付出什么代价。

<figure class="wiki-viz" data-viz="milvus-spect-matrix" data-kind="matrix-grid" data-title="索引类型与适用规模、物理类型的对照格"></figure>

## 一句话职责

Milvus 的索引类型谱系是一条「名字 → 家族 → 内核」的映射链：用户给的索引名（如 `IVF_FLAT`、`HNSW`）经 `AdaptIndexType` 归一成 `INDEX_TYPE` 参数与 `kVectorMem` / `kVectorDisk` 家族，`KnowhereEngine` 再按物理类型与度量校验合法性、分派到 Knowhere 的具体内核；Flat 保精确、IVF 与 HNSW 换速度、PQ/SQ 与 DiskANN 用空间或磁盘换规模。

## 机制是什么

### 谱系不是一张平表，而是几个维度交叉

`VectorFamilyTest.cpp` 的 `Profiles()` 列出了一批真实跑过的组合：浮点 `INDEX_FAISS_IDMAP`（无参数）、`INDEX_FAISS_IVFFLAT`（`NLIST=16`、`NPROBE=4`）、`INDEX_FAISS_IVFPQ`（`NLIST`、`M`、`NBITS` 加 `NPROBE`）、`INDEX_FAISS_IVFSQ8`、`INDEX_HNSW`（`M=16`、`EFCONSTRUCTION=200`、搜索 `EF=128`）；二值有 `INDEX_FAISS_BIN_IDMAP` 与 `INDEX_FAISS_BIN_IVFFLAT`（度量 JACCARD）；稀疏有 `INDEX_SPARSE_INVERTED_INDEX` 与 `INDEX_SPARSE_WAND`（度量 IP）。磁盘侧另有 `INDEX_DISKANN`。这些组合说明「索引类型」至少和物理类型、度量、驻留方式三个维度绑在一起，不能只看名字。

### Flat 是精确基线

`INDEX_FAISS_IDMAP` 不带构建参数，也不带搜索参数——它不压缩、不聚类、不建图，每条向量原样存着，查询时逐一算距离。它的价值是召回满、结果确定、没有训练成本，代价是查询耗时随行数线性增长。小表用它最省事；大表用它就要付出全扫的代价。growing 段的临时索引在阈值之前走的正是这条暴力路径——只不过那时还没有内核索引。

### IVF 用聚类换搜索范围

`INDEX_FAISS_IVFFLAT` / `IVF_PQ` / `IVF_SQ8` 都带 `NLIST`（聚类中心数）与搜索期 `NPROBE`（探几个桶）。构建时先把向量分到 `NLIST` 个桶，查询时只在最近的 `NPROBE` 个桶里找——用一点召回损失换掉大部分距离计算。`IVF_PQ` 额外带 `M`（子空间数）与 `NBITS`（每子空间位数），把向量压成短码；`IVF_SQ8` 是标量量化到 8 位。两者的共同点是原始向量不再完整保留，空间降下来了，但距离是近似的。

### HNSW 用图换搜索跳数

`INDEX_HNSW` 的构建参数是 `M`（每层邻居数）与 `EFCONSTRUCTION`（建图时候选表大小），搜索参数是 `EF`（搜索时候选表大小）。它建一张分层近邻图，查询从入口层往下逐层游走，靠 `EF` 控制搜索 breadth。`EF` 越大召回越高、越慢；`M` 越大图越密、占用越多。它不像 IVF 那样要训中心，但建图本身成本不低，而且邻接表是一笔固定的额外空间开销。

### 磁盘索引把图放到盘上

`INDEX_DISKANN` 走 `kVectorDisk` 家族，由 `VectorUsesDiskLoad(index_type, version)` 判定——磁盘索引的构建让本地文件管理参与，加载时也要走分块与预热路径。它把大图放在磁盘、只把必要部分载入内存，用延迟 I/O 换更大容量；代价是查询延迟受磁盘访问影响，构建管线也更复杂。Milvus 这一侧只负责把它分派到磁盘家族、准备 FileManager 与编译参数，真正的 Vamana 图算法在内核里。

### 可空向量数组走 HNSW_SQ

`INDEX_HNSW_SQ` 在测试里作为 `VECTOR_ARRAY` 的默认索引出现——元素可空的向量数组用带标量量化的 HNSW 建元素级索引。这说明「向量字段」不只是单一浮点列：`IndexTypeAdapter` 对 `VECTOR_ARRAY` 取元素类型作为 `value_type`，把嵌套信息写进参数，再按元素类型选内核。谱系里因此还有一条「字段形态」的维度：普通向量、二值、稀疏、向量数组各走各的合法类型集合。

<figure class="wiki-viz" data-viz="milvus-spect-space" data-kind="space-scale" data-title="各索引类型的额外空间占比：邻接表、倒排表与量化码的代价"></figure>

## 数据结构长什么样

### 一个 Profile 就是一份索引配方

`Profiles()` 里的 `Profile` 结构把索引类型、度量、物理类型、维度、构建参数、搜索参数放在一起。例如 `FloatIVFPQ` 带 `NLIST=16`、`M=4`、`NBITS=8` 与 `NPROBE=4`；`FloatHNSW` 带 `M=16`、`EFCONSTRUCTION=200`、`EF=128`。这些配方是内核参数的真实形状：Milvus 不重新定义算法参数，只是把用户给的键值整理成 `knowhere::Json` 交给 `IndexFactory`。

### 参数键来自 Knowhere 的常量

`NLIST`、`NPROBE`、`M`、`NBITS`、`EF`、`EFCONSTRUCTION` 都在 `knowhere::indexparam` 命名空间下，`NUM_BUILD_THREAD` 在 `knowhere::meta` 下。Milvus 用这些常量而不是裸字符串，意味着参数名与内核版本绑定：内核改了参数名，编译期就会报错，不会静默传一个内核不认的键。

### 索引类型在 `IndexType` 里只是字符串

`Types.h` 把 `IndexType` 定义为 `knowhere::IndexType`，一个字符串别名。`IndexIsSparse` 判断它是不是 `INDEX_SPARSE_INVERTED_INDEX` 或 `INDEX_SPARSE_WAND`；度量判定用 `IsFloatVectorMetricType` 与 `IsBinaryVectorMetricType` 分表。类型本身不携带结构信息，真正的结构由 `KnowhereEngine` 在创建时按类型和物理类型查出来。

### `AdaptIndexType` 的归一产物

`IndexTypeAdapter.cpp` 的 `AdaptIndexType` 把请求里的索引名写进 `INDEX_TYPE` 参数，把引擎版本写进 `INDEX_ENGINE_VERSION`，把字段类型、元素类型、是否嵌套都写进参数；对向量字段，它用 `VectorUsesDiskLoad` 决定家族是 `kVectorDisk` 还是 `kVectorMem`，并把 `value_type` 写进参数。产物 `AdaptedIndexType` 是一个「家族 + 值类型 + 归一参数」的三元组，后续构建会话只认这三者，不再解析原始请求。当索引名是 `INDEX_DISKANN` 时，`VectorUsesDiskLoad` 判定为真，构建会话走 `VectorDiskBuilder`：它用 `EnsureOpen` 守卫状态，把本地文件管理经 `knowhere::Pack` 注入引擎——家族不同，同一份索引名的构建管线完全不同。

### `KnowhereEngine` 是类型的持有者

引擎把 `index_type_`、`metric_type_`、`dim_`、`physical_type_` 作为不可变成员，创建时通过 `DispatchPhysicalVectorDataType` 按物理类型实例化模板，`CreateTypedIndex<T>` 调 `IndexFactory::Create<T>` 得到 `native_index`。用户看到的 `KnowhereIndexType()`、`Metric()`、`Dim()` 都是只读 getter。索引类型的「身份」在创建那一刻锁定，之后查询不能再改。

### 家族是调度单位

`kVectorMem` / `kVectorDisk` 定义在 `Families.h`，是构建与加载调度用的家族名。内存家族用 `VectorMemBuilder` / `VectorMemLoader`，磁盘家族用 `VectorDiskBuilder` / `VectorDiskLoader`。同一套 `KnowhereEngine` 被两种家族复用，差异在依赖注入：磁盘家族要准备本地目录与 `FileManager`，内存家族不需要。家族因此是「资源与生命周期」的分类，不是算法分类。

### 配方表里没写出来的稀疏与二值

`Profiles()` 还列了 `INDEX_FAISS_BIN_IDMAP`、`INDEX_FAISS_BIN_IVFFLAT`（度量 JACCARD）和 `INDEX_SPARSE_INVERTED_INDEX`、`INDEX_SPARSE_WAND`（度量 IP，带 `DROP_RATIO_BUILD`）。它们与浮点 IVF/HNSW 的区别不在参数多少，而在物理类型与度量表完全不同：二值向量按汉明/杰卡德系比，稀疏向量按非零项比、维度由数据推导。选型时这两类先被 `IndexIsSparse` 与度量校验分到独立轨道，不会和浮点索引混用同一套配方。

<figure class="wiki-viz" data-viz="milvus-spect-curve" data-kind="curve-plot" data-title="行数增大时各索引的召回与耗时权衡：平坦满召回但慢，近似索引快但有损"></figure>

## 怎么实现的

### 第一步：用户给出索引名与参数

建索引请求里带着索引类型字符串（如 `HNSW`）和一组键值参数。这些参数先由 Go 侧的 C-ABI 适配器整理成 `IndexTypeAdapterRequest`：`index_type`、`field_type`、`element_type`、`params`、`index_engine_version`、`is_nested` 等。适配器在这一层不推断家族——注释明确「source shape 与 output transport 都是显式的，不从 family 或 engine version 推断」。

### 第二步：`AdaptIndexType` 归一并校验一致性

`AdaptIndexType` 先检查请求非空，再读配置里的嵌套参数：若用户显式配了 `nested` 且与 schema 推导出的不一致，直接抛 `DataTypeInvalid`。然后把索引名、版本、字段类型、元素类型、嵌套标志写进参数，对向量字段算出 `value_type`（`VECTOR_ARRAY` 取元素类型，其余取字段类型），用 `VectorUsesDiskLoad` 决定家族。产物里的 `params` 已经是内核可直接消费的形态。

### 第三步：家族分流到内存或磁盘构建器

拿到家族后，构建会话按 `kVectorMem` / `kVectorDisk` 选 builder。内存家族用普通 `KnowhereEngine` 构造；磁盘家族在本地建临时目录、包成 `FileManager`，通过 `knowhere::Pack` 注入引擎。这一步不挑具体算法——IVF、HNSW、DiskANN 都是各自家族里的索引类型，家族只决定资源与依赖，算法由内核按 `INDEX_TYPE` 参数选。

### 第四步：引擎按物理类型与度量校验组合

`KnowhereEngine` 构造时 `ValidatePhysicalTypes` 只放行六种物理类型；`ValidateMetricType<T>` 按类型选合法度量表——浮点走 `IsFloatVectorMetricType`（L2/IP/COSINE/BM25/MAX_SIM 系列），二值走 `IsBinaryVectorMetricType`（HAMMING/JACCARD/SUPERSTRUCTURE 等）。`IsUnsupportedMemoryCombination` 再拦特例：二进制 IVF flat 配 L2、稀疏索引配若干非法度量。组合错误在创建期就抛，不会拖到搜索中途。

### 第五步：`DispatchPhysicalVectorDataType` 做类型擦除

校验通过后，`CreateIndex` 调 `DispatchPhysicalVectorDataType(physical_type, lambda)`，按物理类型实例化 `CreateTypedIndex<float>` / `<bin1>` / `<sparse_u32_f32>` 等模板。模板内部再调 `IndexFactory::Instance().Create<T>(index_type, version[, engine_object])`——真正的内核对象在这里按索引类型被造出来。调用方只拿到 `Index<IndexNode>`，不知道 `T` 也不知道内核具体类。

### 第六步：度量与版本在创建期锁定

`ValidateVersion` 用 `Version::VersionSupport` 检查索引版本是否被当前内核支持；磁盘路径跳过这一步，因为版本由磁盘索引元数据承载。`Metric()` 一旦锁定，查询期的 `EffectiveSearchParams` 会强制用它覆盖请求里的度量。这两条一起保证：索引以什么度量建的，就只能以什么度量查，不存在运行时错配。

### 第七步：搜索参数在查询期转成内核配置

`PrepareVectorSearchParams` 把 `VectorSearchParams` 转成内核配置：写 `METRIC_TYPE`、`TOPK`，trace 上下文有 id 时补 trace 字段。对 IVF 来说 `NPROBE` 是搜索参数、对 HNSW 来说 `EF` 是搜索参数——它们都从请求参数原样带到内核配置里，由内核在搜索时解释。Milvus 不重新实现这些算法参数，只保证它们被正确传递、度量与 topk 被正确写入。

### 第八步：能力查询也走门面

`KnowhereMmapSupported(index_type)` 用 `IndexFactory::FeatureCheck(index_type, MMAP)` 查询某索引是否支持 mmap；`IndexFactory::GetIndexFeatures()` 返回全部索引特性，经 `vector_index_c.cpp` 暴露给 Go 侧的 `vecindexmgr`。用户侧想知道「这个索引能不能用某种能力」，走的是同一套门面，不直接摸内核工厂。

### 第九步：量化与磁盘的代价在选型时承担

`IVF_PQ` 的 `M`/`NBITS` 与 `IVF_SQ8`、`HNSW_SQ` 的量化都把原始向量换成短码，省内存但距离变成近似；`DISKANN` 把图放盘上，省内存但查询有 I/O。`space-scale` 图把这笔账画出来：HNSW 的邻接表随 `M` 增长、IVF 的倒排表随 `NLIST` 与桶内向量增长、量化码按 `dim×NBITS/M` 缩水、DiskANN 的图主体在盘上。选型的本质是在「召回、延迟、内存、磁盘」四个量之间按业务优先级排序。

### 第十步：选型先看行数，再看物理类型与度量

小表（几千到几万行）用 Flat 就够，精确且无训练成本；中等规模（几十万到几百万）用 IVF_FLAT 或 HNSW，前者训练便宜、后者查询稳；更大表用 IVF_PQ/SQ8 或 DiskANN 压空间。物理类型先筛掉一批：二值只能配汉明/杰卡德系的索引与度量，稀疏走专门的倒排/WAND，向量数组走 HNSW_SQ。度量再筛一遍：不支持的组合在创建期就被拒绝。这三步是选型的最小决策链。

## 一次操作里数据怎么变

看一次「用户建 HNSW 索引 → 查询」的完整路径。

**建索引**：用户请求索引名 `HNSW`、参数 `{M:16, efConstruction:200}`、字段类型 `VECTOR_FLOAT`、度量 `L2`。适配器把请求整理成 `IndexTypeAdapterRequest`，`AdaptIndexType` 写入 `INDEX_TYPE="HNSW"`、`field_type`、`value_type=VECTOR_FLOAT`，`VectorUsesDiskLoad("HNSW", version)` 为假，家族定为 `kVectorMem`。

**创建引擎**：构建器构造 `KnowhereEngine(VECTOR_FLOAT, NONE, "HNSW", "L2", version, ...)`。`ValidatePhysicalTypes` 放行浮点；`ValidateVersion` 检查版本；`CreateIndex` 分派到 `CreateTypedIndex<float>`；`ValidateMetricType<float>` 用 `IsFloatVectorMetricType(L2)=true` 放行；`IsUnsupportedMemoryCombination("HNSW","L2")=false`；`IndexFactory::Create<float>("HNSW", version)` 造出内核节点。引擎记住 `Metric()="L2"`、`Dim()=768`。

**建图**：`native_index.Build(dataset, config)` 在内核里按 `M=16`、`EFCONSTRUCTION=200` 建分层图。Milvus 这一侧只送数据与参数，不碰建图算法；构建会话结束后产物由 `Artifact` 发布。

**查询**：请求带 `topk=10`、`search_params={ef:64}`、度量 `COSINE`。`EffectiveSearchParams` 强制用引擎的 `L2` 覆盖请求的 `COSINE`——想用余弦就得在建索引时选余弦，不能查时改。`PrepareVectorSearchParams` 写入 `METRIC_TYPE=L2`、`TOPK=10`、`ef=64`，交给 `native_index.Search`。内核按 `EF=64` 游走图，返回 top-10。

**换索引的代价**：同一批数据想从 `HNSW` 换成 `IVF_PQ`，不能直接改参数——索引类型在构造期锁定，必须用新类型重新 `CreateIndex`、重新 Build。`IVF_PQ` 还要训中心与量化码，构建成本与 HNSW 不同；查询参数也从 `EF` 变成 `NPROBE`。若换成 `DISKANN`，家族从 `kVectorMem` 变 `kVectorDisk`，构建会话改走 `VectorDiskBuilder`，先建本地目录与 `FileManager` 再建引擎，产物也从纯内存句柄变成带盘上文件的索引。

**二值与稀疏的岔路**：若字段是二值向量，同一批请求里的 `HNSW` 会在 `ValidateMetricType<bin1>` 处被拒——二值只能配汉明/杰卡德系的索引与度量；若字段是稀疏向量，`IndexIsSparse` 把它识别出来，走 `INDEX_SPARSE_INVERTED_INDEX` / `INDEX_SPARSE_WAND`，度量 IP，和浮点 IVF 的聚类路径完全不同。选型的第一道闸永远是物理类型，第二道才是规模。

**错配路径**：把二值字段配 `L2`，`ValidateMetricType<bin1>` 用 `IsBinaryVectorMetricType(L2)=false` 在创建期抛 `MetricTypeInvalid`；把稀疏索引配 `COSINE`，`IsUnsupportedMemoryCombination` 把它挡住。两种错配都在「创建」这一步被拦，不会拖到查询中途才发现。

**参数传递的细节**：建 HNSW 时，`M=16` 与 `EFCONSTRUCTION=200` 原样进入 `knowhere::Json` 构建配置；查询时 `EF=64` 随搜索参数进入内核配置。Milvus 不解释这些数字的含义，只保证键名来自 `knowhere::indexparam` 常量、值不被截断。IVF 的 `NPROBE` 同理——它只在搜索期起作用，构建期只认 `NLIST`。这种「构建参数与搜索参数分离」的约定让同一份索引能用不同搜索强度反复查，而不必重建。

**能力查询的分支**：若用户先问「HNSW 能不能 mmap」，`KnowhereMmapSupported("HNSW")` 走 `FeatureCheck(index_type, MMAP)` 直接问内核工厂；若问「当前集群支持哪些索引」，Go 侧 `vecindexmgr` 经 `GetIndexFeatures()` 拿到全量特性表。这两条都不经过引擎实例——能力是索引类型的属性，不是某个已建索引实例的属性。

## 关键取舍

**Flat 精确但线性。** 召回满、无训练、确定性结果；代价是查询 O(n)。规模是唯一的分界线：小表用它省心，大表必须换近似索引。

**IVF 训练便宜、参数直观。** `NLIST` 与 `NPROBE` 把「分多少桶、探几个桶」直接暴露给用户，调参含义清楚；代价是召回受探桶数影响，且高维下聚类质量会下降。

**HNSW 查询稳、建图贵。** 图索引不依赖查询期聚类，延迟稳定；代价是建图时间与 `M` 决定的邻接表空间，且内存常驻。

**量化省空间、损精度。** PQ/SQ8/HNSW_SQ 把向量压成短码，内存降一个数量级；代价是距离近似，召回下降，且需要额外参数（`M`、`NBITS`）。

**磁盘索引扩容量、增延迟。** DiskANN 把图放盘上，能用较小内存查超大表；代价是查询受 I/O 影响，构建需本地文件管理与分块加载管线。

**家族与算法分离。** `kVectorMem`/`kVectorDisk` 决定资源与依赖，索引类型决定算法；收益是同一引擎能挂多种内核；代价是两层映射都要维护，新增索引类型要同时检查家族判定与工厂注册。

**组合校验前置。** 类型、度量、版本、特例都在创建期拦；收益是搜索时只处理合法组合；代价是换索引或度量必须重建，不能热切换。

## 边界与常见误解

**误解一：Milvus 自己实现了 HNSW / IVF / PQ 算法。** 没有。这些内核在 Knowhere 里，Milvus 只做类型适配、组合校验、参数传递与结果解码。这页讲的是「怎么把请求送到对的内核」，不是内核算法本身。

**误解二：`INDEX_FAISS_IDMAP` 也要先训练。** 不需要。它无构建参数、无搜索参数，原样存向量、查询全扫；训练成本是 IVF 聚类和 HNSW 建图才有的。

**误解三：查询时可以临时把度量从 L2 改成 COSINE。** 不行。`EffectiveSearchParams` 强制用 `engine.Metric()`，度量在构造期锁定。换度量必须重建索引。

**误解四：所有向量索引都在内存里。** 不是。`VectorUsesDiskLoad` 把 DiskANN 分到 `kVectorDisk` 家族，走磁盘构建与分块加载；同一套 `KnowhereEngine` 覆盖两种驻留方式，但依赖注入完全不同。

**误解五：稀疏向量用 IVF_FLAT。** 稀疏走 `INDEX_SPARSE_INVERTED_INDEX` 或 `INDEX_SPARSE_WAND`，度量 IP；`IndexIsSparse` 专门识别它们。普通浮点 IVF 的聚类对稀疏高维数据不适用。

**误解六：参数名是 Milvus 自定义的。** 不是。`NLIST`/`NPROBE`/`M`/`NBITS`/`EF`/`EFCONSTRUCTION` 都来自 `knowhere::indexparam`，`NUM_BUILD_THREAD` 来自 `knowhere::meta`。Milvus 只是搬运与校验。

**误解七：向量数组和浮点向量用同一套索引。** 不完全是。`VECTOR_ARRAY` 取元素类型作为 `value_type`，可空元素的向量数组在测试里走 `INDEX_HNSW_SQ`；嵌套信息还会写进参数。字段形态是选型的额外一维。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/index/vector/VectorFamilyTest.cpp` | `Profiles` / `INDEX_FAISS_IVFPQ` / `INDEX_HNSW` | 真实跑过的索引配方与参数形状 |
| `internal/core/src/index/IndexTypeAdapter.cpp` | `AdaptIndexType` / `VectorUsesDiskLoad` / `INDEX_TYPE` | 索引名归一、家族判定与参数写入 |
| `internal/core/src/common/Types.h` | `IndexType` / `IndexIsSparse` / `IsFloatVectorMetricType` | 类型别名、稀疏识别与度量分表 |
| `internal/core/src/index/vector/KnowhereEngine.cpp` | `ValidateMetricType` / `IsUnsupportedMemoryCombination` / `CreateTypedIndex` | 组合校验、类型擦除创建与能力查询 |
| `internal/core/src/index/vector/KnowhereEngine.h` | `KnowhereEngine` / `KnowhereIndexType` / `Metric` | 引擎句柄的自描述接口 |

## 参考

- [Milvus 源码：VectorFamilyTest.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/vector/VectorFamilyTest.cpp)：真实使用的索引类型、物理类型与参数配方。
- [Milvus 文档：索引说明](https://milvus.io/docs/index-explained.md)：用户侧索引类型与选型原则。
- [Knowhere 文档](https://github.com/milvus-io/knowhere)：索引内核的类型与参数定义。

## 与主核 / AI 的关系

主核（`engine/db/`）若要接入第三方向量索引，这份谱系提供四条可借鉴经验：

1. **名字到家族到内核分两层。** 家族管资源与生命周期，索引类型管算法；调用方按家族选构建器，引擎按类型选内核，两层各自演进互不污染。
2. **参数键用内核常量而非裸字符串。** 参数名与内核版本绑定，编译期就能发现不匹配，避免运行期静默丢参数。
3. **组合校验前置到创建期。** 物理类型、度量、版本与特例在创建时一次拦完，搜索路径只处理合法组合。
4. **度量在索引创建期锁定。** 查询配置强制用索引的度量，杜绝「建索引用 L2、查询传 COSINE」这类静默错配。
