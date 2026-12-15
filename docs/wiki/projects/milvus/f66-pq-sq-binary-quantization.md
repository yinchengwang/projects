---
project: milvus
feature: pq-sq-binary-quantization
title: 向量索引的标量量化 PQ 与二值量化
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/index/vector/VectorFamilyTest.cpp
    symbols: [Profiles, INDEX_FAISS_IVFPQ, INDEX_FAISS_IVFSQ8, NLIST, NPROBE, M, NBITS]
  - path: client/index/hnsw.go
    symbols: [hnswQuantIndex, WithRefineType, NewHNSWSQIndex, NewHNSWPQIndex, NewHNSWPRQIndex, sqType, pqM, refineType]
  - path: client/index/ivf.go
    symbols: [ivfPQMKey, ivfPQNbits, ivfRefineKey, ivfRefineTypeKey, WithRefineType, NewIvfRabitQIndex, WithRbqBits]
  - path: internal/util/indexparamcheck/constraints.go
    symbols: [MinNBits, MaxNBits, DefaultNBits, IVFM, NLIST, supportDimPerSubQuantizer, supportSubQuantizer]
  - path: internal/util/indexparamcheck/ivf_pq_checker_test.go
    symbols: [Test_ivfPQChecker_CheckTrain, paramsNotMultiplier, invalidParamsNbitsUpper]
  - path: internal/core/src/segcore/IndexConfigGenerator.cpp
    symbols: [VecIndexConfig, REFINE_TYPE, SUB_DIM, SSIZE, get_refine_quant_type]
---

# 向量索引的标量量化 PQ 与二值量化

## 先讲个场景

一个十亿行、维度 768 的浮点向量集合，原始向量本身就要占掉 3 TB 内存。把它全放进内存做暴力检索，机器成本不可接受；但如果什么都不做只上 IVF，倒排桶里仍然存着全精度向量，省不下多少。于是大家会想到：能不能先把向量压缩成短码——比如把 768 维切成 32 段，每段用一个 8 位码字代替；或者干脆把每维压成 8 位整数，甚至 4 位。压缩后单次查表算距离比全精度点积快，内存也降一个数量级，代价是距离不再精确、召回会有损失。这就是量化索引要解决的问题。

Milvus 把这件事拆成三层：用户在客户端构造器里选量化种类与参数（`NewHNSWPQIndex`、`NewHNSWSQIndex`、`NewIvfRabitQIndex`），Go 侧的 `indexparamcheck` 在训练前校验参数合法性（维数能否被子量化器数整除、位数是否在区间内），C++ 侧的 `KnowhereEngine` 按类型把请求交给 knowhere 内核。milvus 自己不实现码本训练或查表算距——那在 knowhere 里——它负责的是"哪种量化有哪些参数、参数怎么传、什么时候被拒、refine 怎么配"。

先厘清边界，避免把示意图当源码事实：本节讲到的"子向量分段、每子段一码、查表累加"是乘积量化的通行原理，用于解释参数形状；本地 milvus 仓不含 knowhere 源码，码本如何训练、码字表如何组织、距离如何查表累加这些**内核细节不在本仓里**。本页写得实的部分全部是 milvus 这一侧能查到的东西：类型名、参数键、合法区间、校验分支、临时索引与持久索引的差异、`has_raw_data` 的下游用途。

<figure class="wiki-viz" data-viz="milvus-pq-subseg-layout" data-kind="array-segments" data-title="PQ 子向量分段与码字的内存布局"></figure>

## 一句话职责

量化索引用"压缩表示 + 可选 refine 精排"替换全精度向量：`m` 决定把向量切成几个子空间、`nbits` 决定每子空间码字用几位、`sqType` / `refineType` 决定标量量化的精度档位，Go 侧 checker 在创建期把这些参数验一遍，内核按类型建出压缩索引；查询时先用压缩表示粗排，开了 `refine` 再用高精度向量对候选重排。

## 机制是什么

### 量化不是写入路径的事，是索引类型的事

数据写入 Milvus 时仍然是原始向量，量化发生在建索引这一步。`VectorFamilyTest.cpp` 的 `Profiles()` 列出了一批真实跑过的索引配方，其中 `FloatIVFPQ` 带 `INDEX_FAISS_IVFPQ`、`NLIST=16`、`M=4`、`NBITS=8`、搜索期 `NPROBE=4`；`FloatIVFSQ8` 带 `INDEX_FAISS_IVFSQ8`、`NLIST=16`、`NPROBE=4`。这两条配方说明：PQ 与 SQ 都是"IVF 聚类 + 量化压缩"的组合——先用倒排把搜索范围缩到几个桶，桶内再用压缩表示算近似距离。索引一旦建成，`has_raw_data` 是否成立就决定了下游能不能把索引当原始列用。

### 三条量化家族：SQ、PQ、二值粗码

客户端 `client/index/hnsw.go` 里并排放着三个量化索引构造器，对应三条家族：`NewHNSWSQIndex` 用标量量化，`sqType` 可取 `sq4u`、`sq6`、`sq8`、`fp16`、`bf16`，默认是 `SQ8`；`NewHNSWPQIndex` 用乘积量化，`pqM` 是子量化器个数、`nbits` 是每个子量化器的位数；`NewHNSWPRQIndex` 在 PQ 之上再加 `nrq` 参数。三者共享 `hnswQuantIndex` 里的图参数 `m`（HNSW 的图度数）和 `efConstruction`，以及可选的 `refine`。IVF 侧另有 `NewIvfRabitQIndex`，用 `rbqBits` 控制每维量化位数。二值向量则走 `INDEX_FAISS_BIN_IDMAP` 与 `INDEX_FAISS_BIN_IVFFLAT` 这一组，度量是 `JACCARD`——它本来就是 0/1 位图，不存在浮点量化，但"用短码换内存与速度"的思路同源。

### refine 是量化索引的标配补丁

`hnswQuantIndex` 的注释写得很直白："Refine keeps full-precision vectors alongside the quantized ones and re-ranks with them, trading storage for recall."。`WithRefineType` 把 `refine` 置为 true 并记下 `refineType`，knowhere 接受的精度档位是 `sq4u`、`sq6`、`sq8`、`fp16`、`bf16`、`fp32`、`flat`。注意这是**显式开启**才有：`commonParams` 里只有 `idx.refine` 为真才下发 `refine` 与 `refine_type`，不开启时不会下发一个空值让服务端拒绝。普通 HNSW 映射到 `FaissHnswFlatConfig`，它的 `CheckAndAdjust` 会在设置 `refine` 或 `refine_type` 时直接拒绝建索引。这就是"粗排用短码、精排用高精度"的开关所在。

### 量化参数在创建期被集中校验，不靠运行时猜

`internal/util/indexparamcheck/constraints.go` 把量化相关的常量集中在文件头：`MinNBits = 1`、`MaxNBits = 16`、`DefaultNBits = 8`；IVF 的 `NLIST` 上界 `MaxNList = 65536`；PQ 的子量化器键写作 `IVFM = "m"`，与 HNSW 图度数键 `HNSWM = "M"` 分开。同一张表里还列着 `supportDimPerSubQuantizer` 与 `supportSubQuantizer` 两组离散允许值——前者是"每个子量化器分到几维"的白名单，后者是"子量化器个数"的白名单，用于更细的整数组合校验。校验发生在 `CheckTrain`，非法参数在建索引请求阶段就被打回，不会等到搜索时才发现码表不对。

<figure class="wiki-viz" data-viz="milvus-quant-bits-recall" data-kind="curve-plot" data-title="量化位数与召回、内存的权衡曲线"></figure>

## 数据结构长什么样

### 一条 Profile 就是一份量化配方

`VectorFamilyTest.cpp` 的 `Profile` 结构把索引类型、度量、物理类型、维度、构建参数、搜索参数放在一起。`FloatIVFPQ` 是 `NLIST=16, M=4, NBITS=8` 加 `NPROBE=4`，`FloatIVFSQ8` 是 `NLIST=16` 加 `NPROBE=4`。这些键值最终进入 `knowhere::Json`。`VectorFamilyEdgeTest` 里还有一条 `INDEX_HNSW_SQ` + `VECTOR_ARRAY` 的配方，带 `REFINE=true`、`REFINE_TYPE="FLAT"`——这是量化索引与可空向量数组组合时的真实形态。配方的意义在于：它不是文档里的建议值，而是测试里真正构建与加载过的组合。

### PQ 的 m 是子量化器数，nbits 是每子量化器位数

`hnswPQIndex` 的字段 `pqM` 与 `nbits` 分别写进 `hnswPQMKey`（字符串 `m`）与 `hnswPQNbitsKey`（字符串 `nbits`）。构造器注释给出服务端默认值：`pqM` 默认 32，`nbits` 默认 8 且合法区间 `[1, 24]`。IVF 侧用 `ivfPQMKey` 与 `ivfPQNbits`，键名同样是 `m` / `nbits`。这两个参数决定压缩后的码长：向量被切成 `m` 段，每段用 `nbits` 位表示，因此单条向量的索引码长约为 `m × nbits` 位——这正是"省内存"的量化根据，也是"召回下降"的来源。注意这里的 `m` 与 HNSW 的图度数 `M` 只是大小写不同，语义完全不同，源码注释专门提醒过这一点。

### SQ 的类型串与 refine 的类型串是两回事

`hnswSQIndex` 的 `sqType` 字段写进 `hnswSQTypeKey`（`sq_type`），默认 `SQ8`；`WithRefineType` 写的是 `refine_type`，可取 `fp32`、`flat` 等更高精度的档位。两者出现在同一份参数映射里，但作用不同：`sq_type` 决定索引主体用什么精度存，`refine_type` 决定额外保留哪一份高精度向量用于重排。把两者混为一谈会得到"我配了 fp32 怎么还是量化"的错觉——实际上索引主体仍然是量化码，fp32 只在 refine 阶段参与。

### RaBitQ 与 PRQ 的附加参数

`ivfRabitQIndex` 额外带 `rbqBits`（`rbq_bits`，每维位数，区间 `[1, 9]`，服务端默认 1）与 `refine_k`；搜索侧 `ivfRabitQAnnParam.WithRabitQueryBits` 写的是另一个键 `rbq_bits_query`。`hnswPRQIndex` 则同时带 `pqM`、`nrq`、`nbits` 三个字段。这些参数说明量化不是"一个位数旋钮"，而是一族各自带规范化参数的结构；客户端构造器的职责就是把它们按正确键名整理出来。

读这张校验表时还要注意一个细节：`ivf_pq_checker_test.go` 里 `validParamsWithoutNbits` 期望成功，说明 `nbits` 可以省略、由默认值补齐；但 `invalidParamsWithoutIVF` 期望失败，说明 `m` 不能省。也就是说哪些参数可缺省、哪些必填，在 checker 的测试样例里写得一清二楚——`DefaultNBits=8` 就是为"省略 nbits"这条路径准备的。这与构造器注释里"服务端默认 32 个子量化器、8 位"的说法一致：客户端可以不传，服务端按默认填，但一旦传了错值，checker 就拒绝而不是静默回退到默认。这种"缺省有默认、显式错值报错"的契约对调用方很友好，也避免了拼错参数后性能悄悄劣化却无人察觉。

### 校验表里藏着离散白名单

`constraints.go` 里的 `supportDimPerSubQuantizer = [32, 28, 24, 20, 16, 12, 10, 8, 6, 4, 3, 2, 1]` 与 `supportSubQuantizer = [96, 64, 56, 48, 40, 32, 28, 24, 20, 16, 12, 8, 4, 3, 2, 1]` 不是连续区间，而是允许值集合。`ivf_pq_checker_test.go` 的 `Test_ivfPQChecker_CheckTrain` 验证了这点：`DIM=128, IVFM=4` 合法，`IVFM=5` 因为不能整除维度而被拒；`NBITS` 填 `0` 或 `65` 分别被 `invalidParamsNbitsLower` 与 `invalidParamsNbitsUpper` 判失败；缺 `DIM`、缺 `m`、`m=0`、填 `NAN` 全都有对应失败样例。这些测试就是参数契约的可执行描述。

## 怎么实现的

### 第一步：构造器把量化参数整理成字符串映射

用户调用 `NewHNSWPQIndex(metricType, m, efConstruction, pqM, nbits)` 时，`hnswPQIndex` 把图参数存进内嵌的 `hnswQuantIndex`，把 `pqM`、`nbits` 存进自己的字段。`Params()` 先调 `commonParams(HNSWPQ)` 拿到 `metric_type`、`index_type`、`M`、`efConstruction`（可选地带 `refine` / `refine_type`），再补上 `m` 与 `nbits`。这里所有值都用 `strconv.Itoa` 转成字符串，因为下游 `checker` 与 knowhere 配置读取的都是字符串键。构造器本身不做校验——它只负责"按正确键名表达意图"。

### 第二步：m 的大小写是有语义的

`hnsw.go` 的注释明确写着 `M`（graph degree）与 `m`（number of PQ sub-quantizers）是两个不同参数，case 敏感。`constraints.go` 也把它们拆成 `HNSWM = "M"` 与 `IVFM = "m"` 两个常量。这意味着在请求映射里写错一个字母不会报错，而是被解释成另一个含义——把图度数写成小写会变成子量化器数，把 PQ 段数写成大写会变成图度数。客户端构造器存在的意义之一，就是把这种"看起来一样、语义不同"的键收进类型化的字段，让调用方没有机会拼错。

### 第三步：refine 只有显式开启才下发

`WithRefineType` 同时置 `refine = true` 与 `refineType`。`commonParams` 里有一段专门注释："Only emitted once the caller opts in, so an index built without refine does not carry an empty refine_type the server would reject."。这段逻辑很关键：如果无条件下发 `refine_type=""`，服务端会把它当成非法档位拒绝；现在只有用户显式调用才出现这两个键。对于普通 HNSW，`FaissHnswFlatConfig::CheckAndAdjust` 会拒绝任何 `refine` 设置——所以"给 HNSW 加 refine"只对三个量化变体有效，这条约束写在客户端注释里而不是只在服务端报错。

### 第四步：Go 侧 checker 在 CheckTrain 里验量化参数

`GetIndexCheckerMgrInstance().GetChecker("IVF_PQ")` 拿到的 checker，在 `CheckTrain` 里对 `DIM`、`NLIST`、`IVFM`、`NBITS`、`Metric` 逐项校验。`ivf_pq_checker_test.go` 用表驱动列出了二十余组输入：合法组合放行，`dim` 为 `NAN`、`nbits` 为 `NAN`、缺 `dim`、缺 `m`、`m=0`、用二进制度量等组合全部期望报错。这个校验发生在训练之前——也就是说，参数写错的索引在建索引请求阶段就失败，不会占用一轮 knowhere 训练时间。

### 第五步：nlist 与 m 的整除关系

`paramsNotMultiplier` 这组样例把 `DIM` 设为 128、`IVFM` 设为 5，期望 `CheckTrain` 报错。为什么 5 不行？因为 PQ 要把 128 维切成 `m` 段，每段必须等长，128 不能被 5 整除。这条约束把"子量化器数"和"向量维度"绑在一起：调 `m` 不能随手调，必须同时满足维度整除与离散白名单。`constraints.go` 的 `supportDimPerSubQuantizer` 与 `supportSubQuantizer` 两组允许值就是为这类整数组合校验服务的，避免用户配出一个理论上有意义、内核实现却不支持的组合。

### 第六步：nbits 的合法区间与缺省

`MinNBits = 1`、`MaxNBits = 16`、`DefaultNBits = 8` 是 Go 侧 checker 的区间。测试里 `0` 与 `65` 分别被判失败，正好落在区间两侧之外。注意客户端注释里 `hnswPQIndex` 说 `nbits` 的合法区间是 `[1, 24]`，而 Go checker 的 `MaxNBits` 是 16——两者描述的是不同索引族：HNSW_PQ 走 HNSW 的构造路径，IVF_PQ 走 Go checker 这条路径。写页面时不能把一边的区间套到另一边；真实生效的区间以该索引类型实际穿过的校验器为准。

### 第七步：度量表决定哪些向量能用量化索引

`constraints.go` 把度量分表：`FloatVectorMetrics = [L2, IP, COSINE]`，`BinaryVectorMetrics = [HAMMING, JACCARD, SUBSTRUCTURE, SUPERSTRUCTURE, MHJACCARD]`，`SparseFloatVectorMetrics = [IP, BM25]`。`ivf_pq_checker_test.go` 的 `p1` 到 `p7` 依次验证 L2、IP、COSINE 合法，HAMMING、JACCARD、SUBSTRUCTURE、SUPERSTRUCTURE 非法。这意味着 PQ 不是"所有向量都能压"的通用开关：它是浮点向量专属的量化手段，二值向量有自己按位比较的路径，稀疏向量有按非零项比较的路径。类型判定在创建期完成，不会把浮点 PQ 的参数下发给二值索引。

### 第八步：临时索引用 DVR，与持久索引的量化不同

`internal/core/src/segcore/IndexConfigGenerator.cpp` 的 `VecIndexConfig` 构造里有一段关键注释："For Dense vector, use IVFFLAT_CC/SCANN_with_data_view_refiner(DVR) as the growing and temp index type."。也就是说，growing 段与临时密封段并不直接建一个持久的 PQ 索引，而是用带数据视图 refine 的轻量临时索引顶着。`build_params_` 里写入 `REFINE_TYPE = config_.get_refine_quant_type()`、`SUB_DIM = config_.get_sub_dim()`、`SSIZE = max(chunk_rows / nlist, 48)`。这些是**临时索引**的量化与 refiner 参数，与用户为持久索引选的 `sq_type` / `nbits` 不是同一套配置。把两者混为一谈会得出"growing 段也用 IVF_PQ"的错误结论。

### 第九步：SUB_DIM 与 SSIZE 给粗排定粒度

`SSIZE` 用 `chunk_rows / nlist` 算出来并至少取 48，`SUB_DIM` 直接来自配置。`SegcoreConfig.h` 里 `set_sub_dim` / `get_sub_dim` 成对存在，测试配置里 `sub_dim` 有取 2、4、`dim` 等不同值。这两个参数决定临时索引在粗排时把向量按什么粒度处理：`nlist` 决定倒排桶数，`ssize` 给每桶期望的行数下限，`sub_dim` 给子维度分块。它们与持久索引的 `m` / `nbits` 一样是"粒度"参数，但服务于不同的索引阶段——前者是未封存段的临时粗排，后者是封存段的持久压缩。

### 第十步：has_raw_data 决定能否用索引当原始列

`internal/core/src/common/resource_c.h` 里 `LoadResourceRequest` 有一个 `bool has_raw_data` 字段，注释写"the filed contains raw data or not"。`internal/core/src/index/vector/VectorLoadResource.cpp` 的 `EstimateVector` 先调 `IndexStaticFaced<T>::EstimateLoadResource`，拿到结果后再调 `IndexStaticFaced<T>::HasRawData(index_type, index_version, config)` 填这个标志。`internal/core/src/index/contracts/query/IVectorReader.h` 也把 `HasRawData()` 列为读接口的纯虚方法。含义是：量化索引如果没开 refine，就没有高精度原始向量可读，下游加载资源估算与列读取必须绕开它，改从原始向量列取。这正是"省内存"的代价在加载路径上的体现。

### 第十一步：refine_k 与搜索期 nprobe 的配合

量化索引的查询参数有两类：`ivfAnnParam.Params()` 把 `nprobe` 写进搜索参数，`ivfRabitQAnnParam.WithRabitQueryBits` 写 `rbq_bits_query`。`NBITS` / `NPROBE` 在 `Profiles()` 里分别属于构建参数与搜索参数——`NPROBE` 决定查几个倒排桶，`nprobe` 越大召回越高、耗时越长。`refine_k` 则控制精排阶段取多少个候选重新算距离。三者串起来是同一条粗排→精排流水线：`nprobe` 定粗排范围，`rbq_bits_query` 定查询端量化位数，`refine_k` 定精排候选数。任何一段调大都会提升召回、增加耗时。

### 第十二步：二值向量走独立的度量轨道

`Profiles()` 里 `BinaryIVFFlat` 与 `BinaryIdMap` 用 `INDEX_FAISS_BIN_IVFFLAT`、`INDEX_FAISS_BIN_IDMAP`，度量是 `JACCARD`；`constraints.go` 的 `BinIvfMetrics = [HAMMING, JACCARD]` 限定二值 IVF 只接受这两种度量，而 `BinIDMapMetrics` 还额外接受 `SUBSTRUCTURE`、`SUPERSTRUCTURE`。二值向量本身已经是 0/1 位图，"二值量化"在 Milvus 语境里更多指这种以位为单位存储与比较的索引，而不是对浮点向量做一次性二值化。查表算距在这里变成按位运算，度量表与浮点 PQ 完全分离，`IsBinaryVectorMetricType` 一类判定在创建期就把两条轨道分开。

把这几组参数放到一起看，能读出量化索引的参数分层：`m`、`nbits`、`sq_type`、`rbq_bits` 决定"码怎么编"，属于构建期；`nprobe`、`ef`、`rbq_bits_query` 决定"粗排怎么查"，属于搜索期；`refine`、`refine_type`、`refine_k` 决定"要不要精排、精排多少"，是横跨两期的可选层。`Profiles()` 里的 `FloatIVFPQ` 把三者叠在一起——构建期 `NLIST=16, M=4, NBITS=8`，搜索期 `NPROBE=4`；而 `VectorFamilyEdgeTest` 的 `INDEX_HNSW_SQ` 又把 `REFINE=true, REFINE_TYPE="FLAT"` 叠上去。这些配方说明量化不是单一参数，而是三层参数的组合，读代码时先分清每层属于哪个阶段，才不会把 `M` 与 `m`、`sq_type` 与 `refine_type` 弄混。

另外值得记一笔的是这些参数的落点分散在三处：客户端构造器（`client/index/`）负责表达意图，Go 侧 checker（`internal/util/indexparamcheck/`）负责合法性，C++ 侧 `KnowhereEngine` 与 `VecIndexConfig` 负责把它们翻译成内核配置或临时索引配置。同一语义在不同层用不同常量名出现（`m` / `ivfPQMKey` / `IVFM`、`nbits` / `ivfPQNbits` / `NBITS`），因此自审时要逐个反引号回源码确认，不能凭名字一致就当成同一份定义。

<figure class="wiki-viz" data-viz="milvus-quant-coarse-refine" data-kind="step-machine" data-title="量化粗排出候选、refine 精排定前 K 的推进"></figure>

## 一次操作里数据怎么变

以建一个 `HNSW_PQ + refine(fp32)` 索引为例，把整个流程按阶段走一遍，可以清楚看到参数分别在哪一刻生效。第一个阶段是构造器：`NewHNSWPQIndex(metricType, m, efConstruction, pqM, nbits)` 把图度数与 PQ 参数分别存进 `hnswQuantIndex` 与 `hnswPQIndex` 的字段，此时还没有任何字符串映射，`refine` 也默认是关的。第二个阶段是开启精排：调用 `WithRefineType("fp32")` 之后，`refine` 被置为真、`refineType` 记成 `fp32`；这一步是显式的，构造器不会自动带上空的 `refine_type`，因为服务端会把它当非法档位拒收。第三个阶段是下发：`Params()` 先产出 `metric_type`、`index_type`、`M`、`efConstruction` 这些图参数，再补上小写 `m`（子量化器数）与 `nbits`，最后因为 `refine=true` 附上 `refine` 与 `refine_type=fp32`。这份字符串映射经 C-ABI 进入 C++ 侧。第四个阶段是校验：`KnowhereEngine` 按 `VECTOR_FLOAT` 与 `IP` 度量检查组合合法性，Go 侧 checker 已在更早的 `CheckTrain` 里验过整除关系与位数区间，所以到这里参数已经是合规的。第五个阶段是构建：knowhere 按类型建出压缩码索引，并因为开了 refine 额外保留一份 fp32 向量；`HasRawData()` 由内核按类型与配置算出，决定加载资源估算与列读取能否把索引当原始列用。

查询时，请求带 `ef` 与可选的 `refine_k`。内核先在压缩码上跑 HNSW 游走，得到一批候选；这一步的比较用的是码字近似距离，所以快但不准。随后 refine 阶段对这批候选取回 fp32 向量重算真实距离并重排，输出最终 Top-K。参数变化的因果链是：`nbits` 与 `pqM` 改变索引体积和粗排精度，`ef` 改变候选数量，`refine_k` 改变精排规模。如果不开 refine，`has_raw_data` 为假，索引只能给出近似结果——这在加载资源估算时就已经确定，不是查询时临时决定的。理解这条链的关键在于：压缩码决定"候选从哪来、排得多粗"，refine 决定"候选里谁才是真最近"，两者分工明确，调参时才不会把一类参数当成另一类用。若在客户端只配了 `sq_type` 却没调 `WithRefineType`，下发映射里就不会出现 `refine` 与 `refine_type`，索引只留量化码、不做二次精排，这正是 `commonParams` 中那段"don't carry an empty refine_type"注释要守住的边界。

## 关键取舍

**压缩率 vs 召回。** `m × nbits` 越小，单条向量的码越短、内存越省、粗排越快，但近似距离越偏离真实距离。源码不替用户选拐点，只通过 `MinNBits` / `MaxNBits` 与离散白名单划出合法区间。

**refine 开不开。** 开 refine 用空间换召回：`refine_type` 指定保留的高精度档位，代价是索引体积显著上升；不开则 `has_raw_data` 为假，下游不能从索引读原始列。这条取舍在创建期就写进参数，不会在查询期改变。

**持久索引 vs 临时索引。** 封存段用用户选的 PQ / SQ 类型，growing 段与临时索引用 `IVFFLAT_CC` / DVR 加 `SUB_DIM`、`SSIZE`、`REFINE_TYPE`。收益是增量段不必反复重建昂贵码本，代价是两套参数要分别维护，写文档时不能互相套用。

**校验在入口 vs 在内核。** Go checker 在 `CheckTrain` 里把整除关系、位数区间、度量表验完，失败立即返回；收益是不浪费一轮训练，代价是同一约束在客户端注释、Go 常量与测试样例里各写一遍，改一处要同步三处。

**键名大小写承载语义。** `M` 与 `m`、`sq_type` 与 `refine_type`、`rbq_bits` 与 `rbq_bits_query` 都靠名字区分。收益是表达紧凑，代价是拼错不报错而变成另一个含义；构造器因此成了必要的护栏。

## 边界与常见误解

**误解一：milvus 自己做 PQ 码本训练与查表算距。** 不做。本地仓不含 knowhere 源码，`KnowhereEngine` 只把 `INDEX_TYPE` 等参数交给内核；码字表怎么建、距离怎么累加都在内核里，本页的分段示意不是 milvus 的函数。

**误解二：`m` 和 `M` 是同一个参数。** 不是。`M` 是 HNSW 图度数，`m` 是 PQ 子量化器数，`constraints.go` 用 `HNSWM` 与 `IVFM` 两个常量分开，写错大小写会改变语义。

**误解三：`sq_type=fp32` 就等于索引不量化。** 不是。`sq_type` 决定索引主体精度，即使填高精度档，主体仍是量化路径；`fp32` 更常见的用法是作为 `refine_type`，只在精排阶段保留高精度副本。

**误解四：growing 段也用用户选的 IVF_PQ。** 不。`IndexConfigGenerator.cpp` 明确把 dense 的 growing / 临时索引设为 `IVFFLAT_CC` 或 SCANN with DVR，并使用 `SUB_DIM`、`SSIZE`、`REFINE_TYPE`，与持久索引的量化配置是两套。

**误解五：`nbits` 的区间在所有索引里都是 1–16。** 不。Go checker 的 `MaxNBits = 16` 管的是 IVF_PQ 这条路径，`hnswPQIndex` 注释里给的区间是 `[1, 24]`。区间以实际穿过的校验器为准。

**误解六：二值量化就是把浮点向量二值化。** 不。Milvus 里的二值索引面向本身就是 0/1 位图的 `VECTOR_BINARY` 字段，度量走 `HAMMING` / `JACCARD` 表，与浮点 PQ 是两条独立轨道。

**误解七：开了 refine 就能从索引读原始列。** 取决于 `HasRawData()`。`refine` 让索引保留高精度副本，但 `has_raw_data` 由内核按 `index_type` + 配置算出，加载资源估算与列读取都以这个标志为准，不能凭参数名推断。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/index/vector/VectorFamilyTest.cpp` | `Profiles` / `INDEX_FAISS_IVFPQ` | 量化索引的真实构建配方与参数形状 |
| `client/index/hnsw.go` | `hnswQuantIndex` / `NewHNSWPQIndex` / `WithRefineType` | SQ/PQ/PRQ 构造器与 refine 开关 |
| `client/index/ivf.go` | `ivfPQMKey` / `ivfRefineKey` / `NewIvfRabitQIndex` | IVF 量化参数键与 RaBitQ 附加参数 |
| `internal/util/indexparamcheck/constraints.go` | `MinNBits` / `MaxNBits` / `IVFM` / `supportSubQuantizer` | 位数区间、子量化器键与离散白名单 |
| `internal/util/indexparamcheck/ivf_pq_checker_test.go` | `Test_ivfPQChecker_CheckTrain` | 整除关系与区间校验的可执行样例 |
| `internal/core/src/segcore/IndexConfigGenerator.cpp` | `VecIndexConfig` / `REFINE_TYPE` / `SUB_DIM` | growing 与临时索引的粗排量化配置 |

## 参考

- [Milvus 源码：VectorFamilyTest.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/vector/VectorFamilyTest.cpp)：量化索引的真实配方与参数组合。
- [Milvus 源码：hnsw.go](https://github.com/milvus-io/milvus/blob/master/client/index/hnsw.go)：SQ / PQ / PRQ 构造器与 refine 开关。
- [Milvus 源码：constraints.go](https://github.com/milvus-io/milvus/blob/master/internal/util/indexparamcheck/constraints.go)：量化参数的区间与白名单。
- [Milvus 文档：索引说明](https://milvus.io/docs/index.md)：用户侧索引类型与参数总览。

## 与主核 / AI 的关系

主核（`engine/db/`）若要给向量列加量化索引，这套实现提供四条可借鉴经验：

1. **参数用类型化构造器收口。** `M` 与 `m`、`sq_type` 与 `refine_type` 这类靠大小写或前缀区分的键，通过构造器字段表达，调用方拼不出歧义映射。
2. **校验前移到训练之前。** Go checker 在 `CheckTrain` 里验整除、区间与度量表，错误在建索引请求阶段就返回，不浪费一轮昂贵训练。
3. **压缩与精排分离。** 粗排用短码、refine 用高精度重排，`has_raw_data` 把"有没有高精度副本"显式传给加载与列读取路径，代价透明可见。
4. **区分持久与临时索引的配置。** 封存段用用户选的量化类型，growing 段用 DVR 轻量索引，两套参数各自维护；文档写作时尤其不能把临时索引的 `SUB_DIM` 当成持久索引的 `m`。

对 agent 工程的启示：把易混淆参数收进类型化接口、把合法性校验放在昂贵操作之前、把"近似结果与精确结果的取舍"做成显式开关而不是隐式行为，并让下游能通过明确标志判断是否值得回读高精度数据。
