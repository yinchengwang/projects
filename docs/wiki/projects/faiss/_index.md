---
project: faiss
page_type: overview
display_name: Faiss
repo: https://github.com/facebookresearch/faiss
license: MIT
language: C++
stars: 41873
stars_as_of: 2026-11-23
refs:
  - path: faiss/Index.h
    symbols: [Index, SearchParameters]
  - path: faiss/IndexIVF.h
    symbols: [IndexIVFInterface, SearchParametersIVF]
  - path: faiss/impl/ProductQuantizer.cpp
    symbols: [ProductQuantizer]
  - path: faiss/impl/HNSW.cpp
    symbols: [HNSW, search_level_0]
  - path: faiss/impl/index_write.cpp
    symbols: [write_index]
---
## 一句话职责

Meta 开源的向量相似性检索库：把「高维向量 → 近似最近邻」做成一套可组合的 `Index` 类族，覆盖 IVF、PQ、HNSW 与 GPU。

## 机制是什么

**faiss 的核心思想是「一切皆 Index」。** `Index.h` 用 `struct Index` 统一 `train` / `add` / `search` 三种动作，所有向量以紧凑 row-major `x[i*d+j]` 存放；`SearchParameters` 作为独立参数基类，让每种索引族有自己的旋钮子类。`index_factory` 再往上加一层字符串 DSL（`IVF4096,PQ16` 一行即构造复合索引）。

**三个独有的机制面构成本组页面的骨架：**

- **IVF（倒排文件）**：`Level1Quantizer` 把量化器训练与桶存储解耦，`IndexIVF::search1` 走「粗量化 → 预取 → 逐桶扫描」三段式，`SearchParametersIVF` 暴露 `nprobe` / `max_codes` / `max_empty_result_buckets` 等预算旋钮；`InvertedLists` 家族让桶后端可换（内存数组 / mmap 磁盘 / 分块组合）。
- **压缩量化**：`ProductQuantizer` 把 d 维切成 M 段各自 k-means，`code_size = ceil(nbits*M/8)`；`IndexPQ` 用 ADC 查表算近似距离，并提供 polysemous / SDC 四种搜索模式；`ScalarQuantizer` 内置高斯 Lloyd-Max 最优码本，逐维量化。
- **HNSW 图**：`HNSW` 用 `random_level` 生成层级、`shrink_neighbor_list` 的启发式连边、`MinimaxHeapT` 双堆束搜索；`efConstruction` / `efSearch` 控制构建与查询预算。

**再往外是三类「胶水」机制**：`IndexRefine` 两阶段重排、`IndexIDMap` 业务 ID 映射、`IndexShards` 分片组合；`write_index` / `read_index` 用 fourcc 标签递归序列化；`GpuIndexIVFPQ` 用预计算表把 PQ 扫描搬上 GPU。

## 怎么实现的

本文按 5 个机制域、共 10 篇机制页组织，**每组恰好 2 篇**：

**A 索引抽象与暴力检索。** `a01` 讲 `Index` 的字段与纯虚接口、`SearchParameters` 的所有权纪律，以及 `index_factory` 的正则 DSL（`find_matching_parentheses` 的括号配对报错、`IDMap` 前后缀递归包裹）。`a02` 讲 `IndexFlat` 的零压缩码数组、L2 最大堆/IP 最小堆的 Top-K 选择、`IndexFlatCodes` 的模板方法（`sa_encode` / distance computer），以及 mmap 视图不可 `reset` 的生命周期约束。

**B IVF 倒排与聚类。** `b01` 讲 `search1` 的 `nprobe = min(nlist, ...)` 钳制、`quantizer->search` 与 `prefetch_lists` 的两段计时、五步逐桶循环，以及 `InvertedLists` 的 RAII 视图 `ScopedCodes` / `ScopedIds`。`b02` 讲 `Clustering` 以 Index 为分配器的 Lloyd 迭代、`nredo` 取最优、`nx == k` 的边界退化，以及 `IndexIVFFlat` 如何消费聚类结果（`add_core` 按桶号分给 OpenMP 线程）。

**C 量化与压缩。** `c01` 讲 PQ 的 `dsub` / `ksub` / `code_size` 推导、并行训练切片、为向量化保留冗余距离缓冲，以及 `IndexPQ` 的 `ST_PQ` / polysemous / `ST_SDC` 四模式。`c02` 讲 `kLloydMaxCentroids1/2/3/4/8` 高斯最优码本、四种开箱即训练的 qtype、`select_InvertedListScanner` 的复用，以及 Codec 接口带来的可组合性。

**D 图索引与组合器。** `d01` 讲 HNSW 的层概率公式、`offsets + neighbors` 扁平数组、`shrink_neighbor_list` 的邻居剔除启发式、`count_below(efSearch)` 与 `nstep > efSearch` 双停止条件。`d02` 讲 `IndexRefine` 的 `k_base = k*k_factor` 两阶段重排、`IndexIDMap` 强制 `add_with_ids`、`IndexShards` 的同构校验与标签平移。

**E 序列化与加速。** `e01` 讲 fourcc 类型标签 + 递归 `write_index`、`IO_FLAG_*` 位标志（尤其 `IO_FLAG_MMAP_IFC` 的临时方案标注）与反序列化的循环限制。`e02` 讲 `verifyPQSettings_` 的共享内存预算校验、`copyFrom` 的 CPU→GPU 搬运限制、预计算表与 `appendVectors_` 的子空间批量编码。

**盘点范围**：`.cache/repos/faiss` 浅克隆 `ee640eefc8a46e241d0d374c23ff5e4d90ce6ce7`；源码主体 `faiss/` 606 文件 / 约 18.7 万行（`impl/` 185 文件 / 6.2 万行，根 124 文件 / 4.3 万行，`gpu/` 137 文件 / 3.2 万行，`utils/` 94 文件 / 2.6 万行，`invlists/` 14 文件 / 4593 行）。`tests/` 167 文件 / 6.5 万行不建页。

- **v2 新增**：[`f01-train-add.md`](f01-train-add.md) —— 索引抽象的三步契约：train 产生码本、add 消耗码本、search 复用码本，而检查责任全部下放给子类
- **v2 新增**：[`f02-index-factory.md`](f02-index-factory.md) —— 一行字符串 DSL 拼出复合索引：正则前缀逐层剥离、预处理变换改写维度、括号递归回填与三类错误时机
- **v2 新增**：[`f03-flat-scan.md`](f03-flat-scan.md) —— IndexFlat 全扫描：codes 连续数组、L2 最大堆与内积最小堆的 Top-K、线性代价与精确基准
- **v2 新增**：[`f04-metric-selection.md`](f04-metric-selection.md) —— 距离度量选择：is_similarity_metric 决定排序方向、归一化后余弦等价于内积、选错度量改变结果集

- **v2 新增**：[`f05-topk-heap.md`](f05-topk-heap.md) —— 有序堆只保留当前最优的 k 个候选：CMax/CMin 方向、堆顶门槛一次比较淘汰、替换下沉与多线程归并

- **v2 新增**：[`f06-range-search.md`](f06-range-search.md) —— 半径查询返回变长结果集：lims 前缀和切分区间、分块缓冲收集命中、并行 partial result 合并

- **v2 新增**：[`f07-id-selector-mask.md`](f07-id-selector-mask.md) —— IDSelector 掩码在搜索期过滤候选：进堆前放行/拦截、选择器代价矩阵、删除时 DirectMap 两种模式的成本差异

- **v2 新增**：[`f08-ivf-inverted-direct-map.md`](f08-ivf-inverted-direct-map.md) —— IndexIVF 倒排分段存储与 DirectMap 反向定位：按中心分桶只扫少数列表、id→(list_no,offset) 两级跳转、映射开关下的删除代价差异

- **v2 新增**：[`f09-clustering-kmeans-train.md`](f09-clustering-kmeans-train.md) —— Clustering k-means 训练内核：以 Index 为分配器的 Lloyd 迭代、空簇 split_clusters 重激活、收敛早停与 nredo 取最优

- **v2 新增**：[`f10-ivf-two-stage-train.md`](f10-ivf-two-stage-train.md) —— IVF 训两段：train_q1 先学粗中心，train_encoder 再学残差细码本，类型与维度前置拒绝分支

- **v2 新增**：[`f11-ivfflat-raw-codes.md`](f11-ivfflat-raw-codes.md) —— IVFFlat 倒排存原向量：桶内精确比较、每维四字节的最高内存占用、只扫探查列表的轨迹

- **v2 新增**：[`f12-ivfpq-residual-pq.md`](f12-ivfpq-residual-pq.md) —— IVFPQ 残差乘积量化：减粗中心后切段编码、有损发生在子中心替换、ADC 查表估距与预计算表取舍

- **v2 新增**：[`f13-nprobe-search-budget.md`](f13-nprobe-search-budget.md) —— nprobe 探查预算：粗距离最近选桶、扫描量随探查桶数上升、召回曲线趋平、nprobe=nlist 才是全探查

- **v2 新增**：[`f14-ivflib-maintain.md`](f14-ivflib-maintain.md) —— IVFlib 维护原语：兼容性检查、merge_into 移动语义、区间搬运与编号置换，合并分裂的全量重分配边界

- **v2 新增**：[`f15-independent-quantizer.md`](f15-independent-quantizer.md) —— 子空间聚类与独立量化器：换粗量化器不改倒排结构，量化器与载荷走两条通道仅靠中心编号对接

- **v2 新增**：[`f16-product-quantizer-adc.md`](f16-product-quantizer-adc.md) —— 乘积量化与 ADC：d 维切 M 段逐段量化成字节码，查询预计算距离表再查表累加，非对称距离比对称编码更准

- **v2 新增**：[`f17-scalar-quantizer-lut.md`](f17-scalar-quantizer-lut.md) —— 标量量化与查找表：每维独立切成档位、用档位中点近似，训练统计范围，搜索预计算逐维距离表查表累加

- **v2 新增**：[`f18-indexpq-flat-pq.md`](f18-indexpq-flat-pq.md) —— IndexPQ 独立乘积量化：平铺码数组、全表 ADC 查表累加与 TopK 堆维护

- **v2 新增**：[`f19-sq-index-flat-scan.md`](f19-sq-index-flat-scan.md) —— IndexScalarQuantizer 扁平标量量化索引：字节码按维平铺、查询距离表查表累加与全库 TopK 堆

- **v2 新增**：[`f20-additive-quantizer-framework.md`](f20-additive-quantizer-framework.md) —— AdditiveQuantizer 加性量化框架：多层码本叠加求和、逐层残差束搜索与 ICM 迭代编码

- **v2 新增**：[`f21-residual-quantizer.md`](f21-residual-quantizer.md) —— 残差量化逐层拟合误差、束搜索编码与码长兑换

- **v2 新增**：[`f22-local-search-quantizer.md`](f22-local-search-quantizer.md) —— 局部搜索量化：扰动试改码字、ICM 优化与接受回退

- **v2 新增**：[`f23-polysemous-training.md`](f23-polysemous-training.md) —— 多义性训练码本重排、汉明阈值过滤与召回上限

- **v2 新增**：[`f24-two-layer-residual.md`](f24-two-layer-residual.md) —— Index2Layer 两级残差编码：粗中心加残差 PQ 的双段码与随机解码

- **v2 新增**：[`f26-hnsw-layered-graph.md`](f26-hnsw-layered-graph.md) —— HNSW 分层图：随机层数、各层独立邻居副本、扁平数组布局与从顶层入口逐层贪心下降的第零层束搜索

- **v2 新增**：[`f27-hnsw-greedy-insert.md`](f27-hnsw-greedy-insert.md) —— HNSW 增量建图：贪心搜候选、按遮蔽判据多样性剪枝、正向边与反向边两阶段无锁归并

- **v2 新增**：[`f28-ef-search-width.md`](f28-ef-search-width.md) —— efConstruction 与 efSearch 两道预算旋钮：建图候选宽度固化图质量、查询候选宽度可每次覆盖，召回换延迟的拐点诊断

- **v2 新增**：[`f29-visited-table.md`](f29-visited-table.md) —— VisitedTable 已访问标记表：版本号字节实现与哈希集合实现、`set` 返回值去重、图搜索防重复扩展与防绕圈

- **v2 新增**：[`f30-nn-descent-graph.md`](f30-nn-descent-graph.md) —— NNDescent 近邻图构建：随机初始化、邻居的邻居局部 join、update 四步换成员与迭代收敛

- **v2 新增**：[`f31-nsg-pipnn-graph.md`](f31-nsg-pipnn-graph.md) —— NSG 导航图与 PiPNN 路径图：遮挡剪枝留远邻、tree_grow 保连通、medoid 入口与重复向量链

- **v2 新增**：[`f32-indexhnsw-storage-adapter.md`](f32-indexhnsw-storage-adapter.md) —— IndexHNSW 适配层：hnsw 按值持图、storage 按指针持向量，换 PQ/SQ 存储不动图算法，own_fields 决定释放

- **v2 新增**：[`f33-vector-transform-family.md`](f33-vector-transform-family.md) —— VectorTransform 变换家族：PCA 降维/白化、ITQ 交替 SVD 旋转、L2 归一化三种预处理的训练与组合

- **v2 新增**：[`f34-pretransform-chain.md`](f34-pretransform-chain.md) —— PreTransform 预变换链：chain 挂多个 VectorTransform，add 与 search 共用 apply_chain，train 只训未就绪段，reconstruct 反向还原

- **v2 新增**：[`f35-index-refine.md`](f35-index-refine.md) —— 粗搜精排两段式：base 过搜 k×k_factor 候选，refine 只对候选重算精确距离再截断 Top-k

- **v2 新增**：[`f36-idmap-external.md`](f36-idmap-external.md) —— IndexIDMap 外部 ID 映射：id_map 按行号记业务编号，搜索收尾换算标签，删除同步压缩，IDMap2 另存反向表供重建

- **v2 新增**：[`f37-rowwise-minmax.md`](f37-rowwise-minmax.md) —— IndexRowwiseMinMax 逐行归一化：每行按自身 min/max 拉伸到 [0,1]，系数写在码头，解码乘加还原，异常隔离在本行

- **v2 新增**：[`f38-meta-indexes.md`](f38-meta-indexes.md) —— MetaIndexes 复合容器：只做包装不算距离，ThreadedIndex 底座承载分片/副本，四类容器各改一个维度可任意嵌套

- **v2 新增**：[`f39-index-lattice.md`](f39-index-lattice.md) —— 格点量化：子向量先定方向、再定尺度，训练只统计模长范围，解码靠位段还原不需查表

- **v2 新增**：[`f40-index-lsh.md`](f40-index-lsh.md) —— 随机投影哈希：旋转后逐位判符号压成签名字串，查询用汉明距离全扫描 Top-K

- **v2 新增**：[`f41-index-binary-family.md`](f41-index-binary-family.md) —— 二值索引家族：位串按字节平铺、汉明距靠位运算，Flat/HNSW/IVF/Hash/适配器分工

- **v2 新增**：[`f42-binary-hnsw-ivf.md`](f42-binary-hnsw-ivf.md) —— 二值图与倒排：HNSW 走 DistanceComputer、IVF 走 BinaryInvertedListScanner，骨架复用浮点版只换汉明距插槽，尾字节只比有效位

- **v2 新增**：[`f43-hamming-bitops.md`](f43-hamming-bitops.md) —— 汉明距离与位运算加速：异或后 popcount 数 1、码长编译期分派、SIMD 档位回退链，堆与计数两条 Top-K 路径

- **v2 新增**：[`f44-index-io-serialization.md`](f44-index-io-serialization.md) —— 索引 IO 序列化：fourcc 标签分派、父类/子类字段顺序、递归写读与五道反序列化防御

- **v2 新增**：[`f45-mmap-zero-copy.md`](f45-mmap-zero-copy.md) —— mmap 零拷贝加载：MappedFileIOReader 准读、MaybeOwnedVector 视图替换、缺页按需调页与页缓存共享

- **v2 新增**：[`f46-clone-index.md`](f46-clone-index.md) —— clone_index 深拷贝：TRYCLONE 动态类型分派、内层件递归重建、所有权标志与 aq 别名修复

- **v2 新增**：[`f47-index-shards.md`](f47-index-shards.md) —— IndexShards 多线程分片：一线程一片、本地 Top-k 与归并堆、ID 平移与异常聚合

- **v2 新增**：[`f48-index-replicas.md`](f48-index-replicas.md) —— 副本广播：完整数据复制、查询切片分派与写入广播的写放大代价

- **v2 新增**：[`f49-auto-tune.md`](f49-auto-tune.md) —— 参数空间自动调优：组合编号、Recall 准则、Pareto 工作点与 bounds 剪枝

- **v2 新增**：[`f50-gpu-migration-resources.md`](f50-gpu-migration-resources.md) —— GPU 迁移与资源管理：克隆搬运、显存池建流与跨设备固定成本

- **v2 新增**：[`f51-simd-dispatch-cpu-detect.md`](f51-simd-dispatch-cpu-detect.md) —— SIMD 分派与 CPU 特性检测：一份源码多档内核、运行时检测选路与回退链

- **v2 新增**：[`f52-distance-computer-lazy-api.md`](f52-distance-computer-lazy-api.md) —— DistanceComputer 惰性求距接口：带查询状态、逐对算距、代理底层存储

- **v2 新增**：[`f53-kmeans-1d-bucket.md`](f53-kmeans-1d-bucket.md) —— k-means 1d 一维精确聚类：排序后 DP 与 SMAWK 加速分段

- **v2 新增**：[`f54-threaded-index-worker-thread.md`](f54-threaded-index-worker-thread.md) —— ThreadedIndex 线程池底座：一索引一专属线程，runOnIndex 先派后等，WorkerThread 队列空则睡、关停先冲刷残留再退出

## 关键取舍

**faiss 最重要的取舍是「精度/速度旋钮全部显式暴露」。** `nprobe`、`k_factor`、`efSearch`、`nbits`、`M` 都是调用方可调参数，库不替你决定——**把权衡交给使用者，是 faiss 的灵魂**。

**第二个取舍是「压缩有损、结构可组合」。** PQ/SQ 以精度换内存，`IndexRefine` 再通过两阶段把精度补回来；组合器让小索引拼成大系统。

**第三个取舍是「存储与算法解耦」。** `InvertedLists` 让 IVF 的桶后端可换，`SearchParameters` 让旋钮与主体分离，`Codec` 接口让量化器可复用。

**第四个取舍是「兼容与防御优先」。** 序列化连「may not be useful」的字段也写；反序列化加循环限制与溢出检查；GPU 构造期做资源校验。

**与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）的关系**：**两者在「分区/索引/压缩/持久化」五个问题上同构，但可观测性差距明显**。faiss 的 IVF 对应主核分区与页目录；PQ/SQ 压缩对应 TOAST 与列式 `vstore`；HNSW 图对应主核手写的 `hnsw.c` / `vindex.c`（定长记录、checkpoint 式持久化、崩溃重建）；组合器对应 `pg_inherits` 与 `IndexAmRoutine`；fourcc 序列化对应页类型字节与 `H_LSN` / `H_CKSUM`。**faiss 把 do 做到极致，主核把 why 与 what-state 做成系统视图**：`pg_settings.source`、`pg_stat_activity.wait_event_type`、`EXPLAIN ANALYZE`、`pg_index.indisvalid` 在 faiss 里没有对等物。

**与 AI 工程的关系**：**faiss 的十个机制对 agent 系统直接可用**。其一，**接口要薄**：训练/添加/搜索三类动作撑起全库。其二，**旋钮要显式**：精度/速度权衡交给调用方。其三，**存储与算法解耦**：换后端不改循环。其四，**索引当派生结构**：可重建就不记日志。其五，**约束前置**：构造期校验资源。其六，**压缩可度量**：报告压缩率与误差。其七，**执行路径可解释**：agent 应报告探了哪些桶、卡在哪。其八，**配置可回读**：索引描述要可持久化、可审计。其九，**组合拓扑可查询**：报告索引由什么组成。其十，**反序列化当不可信输入**：循环限制与校验和。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `faiss/Index.h` | `Index` | 统一索引抽象（441 行） |
| `faiss/index_factory.cpp` | `index_factory` | 字符串工厂（1407 行） |
| `faiss/IndexIVF.cpp` | `search1` | IVF 逐桶搜索（1859 行） |
| `faiss/Clustering.cpp` | `Clustering` | k-means 迭代（648 行） |
| `faiss/impl/ProductQuantizer.cpp` | `ProductQuantizer` | 乘积量化（978 行） |
| `faiss/impl/ScalarQuantizer.cpp` | `ScalarQuantizer` | 标量量化（743 行） |
| `faiss/impl/HNSW.cpp` | `HNSW` | 分层图（2057 行） |
| `faiss/IndexRefine.cpp` | `IndexRefine` | 两阶段重排（398 行） |
| `faiss/impl/index_write.cpp` | `write_index` | fourcc 序列化（1534 行） |
| `faiss/gpu/GpuIndexIVFPQ.cu` | `GpuIndexIVFPQ` | GPU IVFPQ（623 行） |

## 参考

- [faiss 源码仓库](https://github.com/facebookresearch/faiss)
- [faiss Wiki](https://github.com/facebookresearch/faiss/wiki)
- [PQ 原始论文（Jégou et al.）](https://hal.inria.fr/inria-00548536)
- [HNSW 原始论文（Malkov & Yashunin）](https://arxiv.org/abs/1603.09320)

## 与主核 / AI 的关系

faiss 与主核（多模态数据库内核 `engine/db/`）在五个核心问题上给出同构的答案，但可观测性差距明显——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，分区与两级寻址。** IVF 的 `nlist` 桶 + `nprobe` 探桶，对应主核的分区与 `row_id / k` 页目录——**先定位局部、再局部扫描**。

**其二，压缩与存储。** PQ/SQ 用定长码换内存，对应主核的列式 `vstore`（每向量 `dim*4` 字节、页内连续）与 TOAST 分块压缩——**都是用固定长度换算术寻址**；区别在于主核保留 fp32 精度，faiss 选择有损压缩。

**其三，图索引的持久化哲学。** 主核 `vindex.h` 明确「索引是从数据重建的……插入路径上一条索引日志都不用写」，崩溃后 `reindex`；faiss 的 `write_index` 把图整份序列化——**都把图当派生结构**，主核的恢复策略更系统。

**其四，组合结构。** `IndexRefine` / `IndexShards` 是 C++ 对象，外部看不到拓扑；主核用 `pg_inherits` / `pg_partitioned_table` 把组合关系做成系统目录，`EXPLAIN` 可展示——**可查询性主核更强**。

**其五，持久化格式。** faiss 的 fourcc 只标类型不标版本；主核有 `H_LSN` / `H_CKSUM` 页头、`pg_control` 版本与重放幂等——**版本、校验和、恢复语义在主核是系统级纪律**。

**但有一处成熟度差距值得警惕：「do 与 why/what-state 的分离」。** **faiss 把 do（检索）做到极致，`nprobe` / `efSearch` / `k_factor` 一应俱全；主核额外把 why（配置来源 `pg_settings.source`）、what-state（索引状态 `pg_index.indisvalid`、使用统计 `pg_stat_user_indexes.idx_scan`）、how-much（`EXPLAIN ANALYZE` 的实际耗时/行数）做成可查询的系统视图**——**「系统当前处于什么状态、为什么这样、跑了什么、花了多少」必须能回答**。

**对 AI 工程，faiss 的机制直接可用。** 其一，**接口要薄**：三类动作撑起全库。其二，**旋钮要显式**：权衡交给调用方。其三，**存储与算法解耦**：换后端不改循环。其四，**索引当派生结构**：可重建就不记日志。其五，**约束前置**：构造期校验资源。其六，**压缩可度量**：报告误差与收益。其七，**执行路径可解释**：报告探了哪些桶。其八，**配置可回读**：索引描述可审计。其九，**组合拓扑可查询**：报告索引组成。其十，**持久化可校验**：版本 + 校验和 + 幂等恢复。
