---
project: diskann
page_type: overview
display_name: DiskANN
repo: https://github.com/microsoft/DiskANN
license: MIT
language: Rust
stars: 1979
stars_as_of: 2026-11-29
refs:
  - path: diskann/src/graph/config/mod.rs
    symbols: [Config, PruneKind, IntraBatchCandidates, MaxDegree, TriangleInequality, Occluding]
  - path: diskann/src/graph/pipnn/mod.rs
    symbols: [build_graph, Rows, Dataset, Backend, Kernels, leaf_k, c_max, p_samp, fanout, max_depth]
  - path: diskann/src/graph/search/knn_search.rs
    symbols: [Knn, BeamWidthZero, LZero, l_value, beam_width, SearchStats]
  - path: diskann-disk/src/build/builder/build.rs
    symbols: [DiskIndexBuilder, MergedVamanaIndexBuilder, determine_build_strategy]
  - path: diskann-inmem/src/epoch.rs
    symbols: [Registry, ReadGuard, WriteGuard, Retire, try_advance]
  - path: diskann-bftree/src/provider.rs
    symbols: [BfTreeProvider, BfTreeProviderParameters, FullPrecision, Quantized, StripedLocks]
---

---
project: diskann
page_type: overview
display_name: DiskANN
repo: https://github.com/microsoft/DiskANN
license: MIT
language: Rust
stars: 1979
stars_as_of: 2026-11-29
refs:
  - path: diskann/src/graph/config/mod.rs
    symbols: [Config, PruneKind, IntraBatchCandidates, MaxDegree, TriangleInequality, Occluding]
  - path: diskann/src/graph/pipnn/mod.rs
    symbols: [build_graph, Rows, Dataset, Backend, Kernels, leaf_k, c_max, p_samp, fanout, max_depth]
  - path: diskann/src/graph/search/knn_search.rs
    symbols: [Knn, BeamWidthZero, LZero, l_value, beam_width, SearchStats]
  - path: diskann-disk/src/build/builder/build.rs
    symbols: [DiskIndexBuilder, MergedVamanaIndexBuilder, determine_build_strategy]
  - path: diskann-inmem/src/epoch.rs
    symbols: [Registry, ReadGuard, WriteGuard, Retire, try_advance]
  - path: diskann-bftree/src/provider.rs
    symbols: [BfTreeProvider, BfTreeProviderParameters, FullPrecision, Quantized, StripedLocks]
---
## 一句话职责

可组合的向量索引库：同一套 Vamana 图算法通过 `DataProvider` 跑在内存、SSD、BfTree 与 Garnet KV 上，并把建图、量化、搜索参数与实时更新拆成可替换部件。

## 机制是什么

**DiskANN3 是「可组合库」而不是单体索引。** README 的定位很清楚：用户只需为自己的存储实现 `DataProvider` trait，库用向量更新与查询 API 通过它读写数据。仓库给出的 provider 示例包括内存（最高性能、易失）、磁盘（大于内存）、Garnet（KV 映射）与 Bf-tree（接到数据库 B 树）。

**五个机制域、十篇页面**：A 图构建与量化、B 搜索与过滤、C 磁盘与 IO、D 内存与并发、E 存储后端与绑定，每组两篇。

**三个独有面**：其一，`graph/config` 用 `PruneKind` + `robust_prune` 把 Vamana 的 alpha 剪枝做成度量驱动的可配置策略；`graph/pipnn` 提供「无图搜索的三步建图」。其二，`diskann-disk` 用搜索期 PQ + 扇区对齐读取 + 共享缓存把 Vamana 图放到 SSD。其三，`diskann-inmem` 用 epoch-based reclamation 与 `multi_insert` 三阶段并发支撑无合并实时更新。

## 怎么实现的

**A 组讲「图怎么长出来」。** `a01` 讲 `Config` 的 `pruned_degree`/`max_degree`/`alpha`/`PruneKind` 与 `robust_prune` 的渐近 alpha 循环（1.0 → alpha，增量 `alpha.min(1.2)`），默认值 `ALPHA=1.2`/`GRAPH_SLACK_FACTOR=1.3`/`MAX_OCCLUSION_SIZE=750`。`a02` 讲 PiPNN 的重叠叶 → 叶内 `leaf_k` 近邻 → RobustPrune 三步，默认 `c_max=512`/`fanout=[10,3]`/`max_depth=30`，以及 PQ / 标量 / MinMax 三档量化训练。

**B 组讲「查询怎么走」。** `b01` 讲 `Knn` 的 `l_value` 与 `beam_width` 双旋钮、`NonZeroUsize` 与 `BeamWidthZero`/`LZero` 校验、`SearchScratch` 的 `best`/`visited`/`beam_nodes` 与对象池复用，`SearchStats` 报告 `cmps`/`hops`。`b02` 讲 `parse_query_filter` 的深度上限 2、`GenericIndex` 的倒排索引与反向映射、`InlineBetaStrategy` 的距离乘 `beta`、`AdaptiveL` 的 `sample_count >= 10` 约束。

**C 组讲「SSD 上的图」。** `c01` 讲 `DiskIndexBuilder` 的共享流水线、`CommonBuildConfig` 与 `VamanaBuildConfig` 分层（搜索期 PQ 与建图量化独立）、`PQGeneration` 的训练校验。`c02` 讲 `DiskSectorGraph` 的扇区寻址公式、`AlignedFileReader` 的三重对齐与平台工厂、`CachedDiskVertexProvider` 的 `filter_cached_nodes`、`Cache` 的有界容量、`PQScratch` 的 A128 对齐缓冲。

**D 组讲「并发与实时更新」。** `d01` 讲 `Representation` 的 `retire`/`read_guard` 与 EBR 的 retire/reclaim 分离、`ReadGuard::share` 无初始分配、起点固定在槽空间开头。`d02` 讲 `multi_insert` 三阶段、`DynamicBalancer` 动态偷取、`max_minibatch_par` 上限、`inplace_delete` 的局部修补与 IP-DiskANN 论文。

**E 组讲「怎么接进数据库」。** `e01` 讲 `DataProvider` 契约、`BfTreeProvider` 的两层向量存储与 `FullPrecision`/`Quantized` 策略、`StripedLocks` 的 Fibonacci 哈希条带。`e02` 讲 Garnet 的 `extern "C"` 导出表、`docs/ffi-design.rs` 的非编译契约、`IndexState` 三态与 `InsertResult::SuccessStartTraining`，并明确 Python 绑定只在 legacy C++ 分支。

**盘点范围**：1493 文件 / 880 个 `.rs` / 约 30.91 万行；主力 crate 为 `diskann-quantization`（144 文件/6.13 万行）、`diskann`（86/3.52 万）、`diskann-inmem`（63/2.84 万）、`diskann-disk`（85/1.88 万）、`diskann-label-filter`（50/1.27 万）。`rfcs/` 与 `vectorset/` 不建页。

- **v2 新增**：[`f01-vamana.md`](f01-vamana.md) —— Vamana 插入建图：先搜索 l_build 个候选，再用遮挡规则剪到目标度数并补反向边

- **v2 新增**：[`f02-robust-prune-occlusion.md`](f02-robust-prune-occlusion.md) —— RobustPrune 遮挡剪枝主循环：alpha 控制下逐候选扫描已选邻居的贪心判定

- **v2 新增**：[`f03-alpha-maxdegree-lbuild.md`](f03-alpha-maxdegree-lbuild.md) —— alpha 管剪枝、max_degree 管度数上限、l_build 管搜索窗口，三者分阶段作用并间接联动

- **v2 新增**：[`f04-adjacency-dedup.md`](f04-adjacency-dedup.md) —— 邻接表用一层 Vec 包装把判重做进追加 API，反向边反复回填不会撑爆表

- **v2 新增**：[`f05-backedge-injection.md`](f05-backedge-injection.md) —— 反向边按目标点聚合后一次写回，BackedgeBuffer 六档内联让常见情形零分配

- **v2 新增**：[`f06-insert-retry.md`](f06-insert-retry.md) —— 候选不够时 search_l 翻倍重试，受 max_retries 与阈值双闸约束，末轮可饱和兜底

- **v2 新增**：[`f07-multi-insert-batch.md`](f07-multi-insert-batch.md) —— 批量插入三阶段并行，批内相邻项注入候选池避免同批相关向量漏边

- **v2 新增**：[`f08-workingset-cache-reuse.md`](f08-workingset-cache-reuse.md) —— 工作集缓存复用：generation 标记与 seed 的零拷贝命中

- **v2 新增**：[`f09-start-point-strategy.md`](f09-start-point-strategy.md) —— 起点选择策略：五种入口向量的参数、计算与写入 provider 冻结槽位

- **v2 新增**：[`f10-saturate-adjacency-list.md`](f10-saturate-adjacency-list.md) —— 饱和插入补齐邻接表：剪枝后按候选池原序贪心回填到目标度数，换定长存储

- **v2 新增**：[`f11-inner-product-occluding-prune.md`](f11-inner-product-occluding-prune.md) —— 内积遮挡剪枝变体：PruneKind 按度量分流，内积走相似度倍数比较，余弦归一化仍走距离比

- **v2 新增**：[`f12-pipnn-overlap-leaves.md`](f12-pipnn-overlap-leaves.md) —— PiPNN 无搜索建图：重叠叶子并行成图，叶内取近邻后统一 RobustPrune 剪枝

- **v2 新增**：[`f13-sq-scale-shift.md`](f13-sq-scale-shift.md) —— 标量量化 SQ 的缩放平移：逐维平移搬进无符号区间，全局步长统一尺度

- **v2 新增**：[`f14-sq-compensated-distance.md`](f14-sq-compensated-distance.md) —— 补偿距离：内积靠预存补偿项修正，平方距离按 B 相消只需乘 a²

- **v2 新增**：[`f15-pq-codebook-training.md`](f15-pq-codebook-training.md) —— PQ 码本训练：逐段独立跑 kmeans++ 与 Lloyd's，中心拼回一张 BasicTable

- **v2 新增**：[`f16-pq-lookup-distance.md`](f16-pq-lookup-distance.md) —— PQ 距离表与查表求距：一次预算 8 KB LUT，整轮搜索按段查表累加

- **v2 新增**：[`f17-pq-table-layouts.md`](f17-pq-table-layouts.md) —— PQ 表布局：基本表紧凑、填充表对齐、转置表块转置，布局跟着访问走

- **v2 新增**：[`f18-spherical-quantization.md`](f18-spherical-quantization.md) —— 球形量化：中心化后保距旋转并归一化到单位球，只编码方向，范数存进补偿项

- **v2 新增**：[`f19-minmax-quantization.md`](f19-minmax-quantization.md) —— MinMax 量化：每条向量自算 min/max 定缩放，无需训练即可流式写入

- **v2 新增**：[`f20-binary-quantization.md`](f20-binary-quantization.md) —— 二值量化与位距离：一位符号码按字节打包，距离退化成异或后 popcount

- **v2 新增**：[`f21-bitslice-bitpacking.md`](f21-bitslice-bitpacking.md) —— 位切片与 1 到 8 位打包：编译期位宽加可插拔排列，一套视图按位偏移读写任意位宽

- **v2 新增**：[`f22-hadamard-rotation-preprocess.md`](f22-hadamard-rotation-preprocess.md) —— 哈达玛变换与随机旋转预处理：量化前把能量摊平到各维，四种保距变换按维度与目标分派
- **v2 新增**：[`f23-multi-vector-maxsim-chamfer.md`](f23-multi-vector-maxsim-chamfer.md) —— 多向量 MaxSim 与 Chamfer 距离：每个查询分量只取文档中最好的匹配，再跨分量求和
- **v2 新增**：[`f24-quantizer-serialization-schema.md`](f24-quantizer-serialization-schema.md) —— 量化器序列化与模式演进：版本写在文件标识符里，按字段槽位解析而不是按固定偏移硬读
- **v2 新增**：[`f25-kmeans-plusplus-lloyds.md`](f25-kmeans-plusplus-lloyds.md) —— k-means 与 k-means++ 初始化：D² 加权播种、交替分配/更新，以及为什么仓库里没有「收敛阈值」
- **v2 新增**：[`f26-knn-greedy-beam-convergence.md`](f26-knn-greedy-beam-convergence.md) —— Knn 贪心束搜索：候选窗口、异步展开与可复核的搜索轨迹
- **v2 新增**：[`f27-knn-beam-width-expansion.md`](f27-knn-beam-width-expansion.md) —— 搜索束宽：同一轮多个前沿、后端并行与存储无关的代价边界
- **v2 新增**：[`f28-priority-queue-bounded-insertion.md`](f28-priority-queue-bounded-insertion.md) —— 邻居优先队列：定长修剪、分离存储与可增长的插入路径
- **v2 新增**：[`f29-search-scratch-pool.md`](f29-search-scratch-pool.md) —— 搜索暂存区复用：对象池借出、单次搜索独占与清空边界
- **v2 新增**：[`f30-search-accessor-query-distance.md`](f30-search-accessor-query-distance.md) —— 搜索访问器：固定查询、后端邻域展开与算距
- **v2 新增**：[`f31-search-output-buffers.md`](f31-search-output-buffers.md) —— 搜索输出缓冲：定长切片、可增长向量与平行结果列
- **v2 新增**：[`f32-range-search-radius-expansion.md`](f32-range-search-radius-expansion.md) —— 范围搜索与半径扩展：初始 KNN、外环判定与两轮续搜
- **v2 新增**：[`f33-filtered-range-search-predicate.md`](f33-filtered-range-search-predicate.md) —— 带谓词的过滤范围搜索：接受与拒绝都保留导航路径
- **v2 新增**：[`f34-paged-search-resume.md`](f34-paged-search-resume.md) —— 分页搜索断点续搜：可增长队列、页缓冲与优先队列淘汰
- **v2 新增**：[`f35-diverse-search-determinant.md`](f35-diverse-search-determinant.md) —— 多样性搜索：行列式去冗余
- **v2 新增**：[`f36-multihop-filter-search.md`](f36-multihop-filter-search.md) —— 多跳过滤搜索：穿过不匹配点一步够到匹配邻居
- **v2 新增**：[`f37-inline-filter-adaptive-l.md`](f37-inline-filter-adaptive-l.md) —— 内联过滤搜索与自适应 L：导航与命中分离，按样本命中率放大窗口
- **v2 新增**：[`f38-search-record-and-stats.md`](f38-search-record-and-stats.md) —— 搜索记录与统计：前沿出队钩子与累计计数是两条观察通道
- **v2 新增**：[`f39-disk-layout-sector-nodes.md`](f39-disk-layout-sector-nodes.md) —— 磁盘索引布局：第 0 块放头，等长节点按扇区就地寻址
- **v2 新增**：[`f40-graph-header-metadata-serde.md`](f40-graph-header-metadata-serde.md) —— GraphHeader 与 GraphMetadata：固定定长字节序，版本检查留给后续操作
- **v2 新增**：[`f41-sector-read-node-offset.md`](f41-sector-read-node-offset.md) —— 扇区图读取：一批请求搬运对齐字节，按本地位置切回顶点
- **v2 新增**：[`f42-aligned-reader-platform-io.md`](f42-aligned-reader-platform-io.md) —— 对齐文件读取器：平台在批次里完成 IO，调用方只认读窗口
- **v2 新增**：[`f43-bfs-prefetch-cache-factory.md`](f43-bfs-prefetch-cache-factory.md) —— 缓存工厂按广度优先选盘：固定批次取盘，再切出共享缓存
- **v2 新增**：[`f44-disk-search-mode-dispatch.md`](f44-disk-search-mode-dispatch.md) —— 磁盘搜索模式：扁平扫描与图搜索四态
- **v2 新增**：[`f45-disk-pq-rerank.md`](f45-disk-pq-rerank.md) —— 磁盘 PQ 压缩与重排：导航用小编码，高点按需读
- **v2 新增**：[`f46-disk-memory-to-disk-layout.md`](f46-disk-memory-to-disk-layout.md) —— 磁盘索引写出：内存图转磁盘布局
- **v2 新增**：[`f47-disk-index-load-context-prefetch.md`](f47-disk-index-load-context-prefetch.md) —— 磁盘索引加载上下文：加载期预取与搜索期 IO 上限分属两个阶段
- **v2 新增**：[`f48-search-io-limit-expand-budget.md`](f48-search-io-limit-expand-budget.md) —— 搜索 IO 上限：每次扩展按剩余额度取节点，超限在下一轮前停
- **v2 新增**：[`f49-disk-index-reader-per-query-handles.md`](f49-disk-index-reader-per-query-handles.md) —— 磁盘索引读取器按查询新建：文件句柄随读取器归属，随 Drop 关闭
- **v2 新增**：[`f50-label-expression-parse-depth-limit.md`](f50-label-expression-parse-depth-limit.md) —— 标签表达式解析与嵌套深度上限：把 JSON 过滤对象建成语法树，逻辑嵌套最多两层
- **v2 新增**：[`f51-label-encoder-and-roaring-bitmap-store.md`](f51-label-encoder-and-roaring-bitmap-store.md) —— 标签编码与位图属性存储：字符串属性先编成 u64，再用 Roaring 位集合按内部 id 存取
- **v2 新增**：[`f52-inverted-index-posting-list-intersection.md`](f52-inverted-index-posting-list-intersection.md) —— 倒排索引与 posting list 求交：字段值编码成 KV 键，值下挂文档位图，AND 时把位图逐项求交
- **v2 新增**：[`f53-beta-filter-label-distance-offset.md`](f53-beta-filter-label-distance-offset.md) —— Beta 过滤：只对命中标签的候选乘折扣，借优先队列改变图搜索方向
- **v2 新增**：[`f54-inline-beta-document-strategy.md`](f54-inline-beta-document-strategy.md) —— 内联 Beta 文档策略：外层放缩并筛选结果，内层算分数与决定导航
- **v2 新增**：[`f55-inplace-delete-neighbor-repair.md`](f55-inplace-delete-neighbor-repair.md) —— 就地删除与邻居修复：只改局部入边，用近似候选补边，再交由剪枝与整理收尾
- **v2 新增**：[`f56-soft-hard-delete-two-phase-semantics.md`](f56-soft-hard-delete-two-phase-semantics.md) —— 软删除与硬删除两阶段语义：delete 只让结果退场，release 要等入边归零
- **v2 新增**：[`f57-vertex-consolidate-deleted-marker-reclaim.md`](f57-vertex-consolidate-deleted-marker-reclaim.md) —— 顶点 consolidate 与删除标记回收：只对一个点重组邻接表，借来两跳候选再剪枝
- **v2 新增**：[`f58-epoch-retire-reclaim-separation.md`](f58-epoch-retire-reclaim-separation.md) —— epoch 回收：retire 让新读者停步，reclaim 等最慢的 guard 离场
- **v2 新增**：[`f59-slot-state-machine-publish-order.md`](f59-slot-state-machine-publish-order.md) —— 槽位状态机与发布顺序：Tag 的五种取值决定谁能读，Release 与 Acquire 决定何时能读
- **v2 新增**：[`f60-free-id-allocation-reuse.md`](f60-free-id-allocation-reuse.md) —— 自由 ID 分配与复用：Freelist 先取回收队列，空了才铸新号，再不够就合作扫描与推进纪元
- **v2 新增**：[`f61-multithreaded-minibatch-parallel-insert.md`](f61-multithreaded-minibatch-parallel-insert.md) —— 多线程插入的 minibatch 并行：max_minibatch_par 同时管分片数、任务数与各个并行阶段
- **v2 新增**：[`f62-bftree-provider-assembly.md`](f62-bftree-provider-assembly.md) —— Bf-Tree Provider 装配：一套算法、三种存储、各自的键空间
- **v2 新增**：[`f63-bftree-provider-id-mapping.md`](f63-bftree-provider-id-mapping.md) —— 外部 ID 与内部 ID：BfTreeProvider 选的是身份映射，不建映射表
- **v2 新增**：[`f64-bftree-adjacency-striped-locks.md`](f64-bftree-adjacency-striped-locks.md) —— Bf-Tree 邻接表与条带锁：n+1 个单元的条目、一把乘法哈希、读无锁写加锁
- **v2 新增**：[`f65-bftree-quantized-vector-store.md`](f65-bftree-quantized-vector-store.md) —— Bf-Tree 量化向量存储：量化码一棵树、全精度一棵树，重排只是可选后处理

## 关键取舍

**源码事实：** `diskann/src/graph/config/defaults.rs` 写 `ALPHA = 1.2`、`GRAPH_SLACK_FACTOR = 1.3`、`MAX_OCCLUSION_SIZE = 750`；`graph/pipnn/mod.rs` 声明 build 不选起点、不量化、不序列化、不搜索；`diskann-disk/src/search/provider/disk_sector_graph.rs` 的扇区寻址为 `i / num_nodes_per_sector`；`diskann-inmem/src/epoch.rs` 警告长寿命读者会无限延迟回收；`diskann-garnet/docs/ffi-design.rs` 声明「not compiled」但必须随 lib.rs 同步。

**架构推论：** 「算法与存储解耦」是 DiskANN3 最大的结构决策——`DataProvider` 一个 trait 换掉整个后端。

**架构推论：** 「搜索期与建图期量化分离」让内存/精度/延迟成为三条独立轴。

**架构推论：** 「实时更新不合并」把索引维护从批处理变成在线局部修补——代价是并发控制复杂。

**架构推论：** 「跨语言契约手写」换来可控 ABI，但带来双轨同步债务。

**而有一处主核明显更强：** PG 有 `pg_index.indisvalid`、`pg_settings.source`、`pg_buffercache`、`EXPLAIN ANALYZE` 与 `pg_locks` 五类系统视图，索引状态、配置来源、缓存命中、执行路径、锁等待全部可查询；DiskANN 的对应能力散落在进程内计数器与返回值里，没有系统目录，也没有统一的可观测面。「系统当前处于什么状态、为什么这样、跑了什么」必须能回答——这是主核值得坚持的方向。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `diskann/src/graph/config/mod.rs` | `Config` / `PruneKind` | Vamana 构建配置与剪枝规则 |
| `diskann/src/graph/internal/prune.rs` | `robust_prune` | Vamana 遮挡剪枝核心 |
| `diskann/src/graph/pipnn/mod.rs` | `build_graph` | 无搜索建图三步流水线 |
| `diskann/src/graph/search/knn_search.rs` | `Knn` / `beam_width` | KNN 搜索参数 |
| `diskann-label-filter/src/parser/query_parser.rs` | `parse_query_filter` | 标签谓词解析 |
| `diskann-disk/src/build/builder/build.rs` | `DiskIndexBuilder` | 磁盘构建流水线 |
| `diskann-disk/src/search/provider/cached_disk_vertex_provider.rs` | `CachedDiskVertexProvider` | 磁盘节点缓存 |
| `diskann-inmem/src/epoch.rs` | `Registry` / `ReadGuard` | epoch 回收 |
| `diskann/src/graph/index.rs` | `multi_insert` / `inplace_delete` | 并发更新 |
| `diskann-bftree/src/provider.rs` | `BfTreeProvider` | BfTree 存储后端 |
| `diskann-garnet/src/lib.rs` | `create_index` / `search_vector` | Garnet FFI |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)
- [DiskANN 项目 Wiki（论文与机制总览）](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)
- [DiskANN 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)
- [Fresh-DiskANN 论文](https://arxiv.org/abs/2105.09613)

## 与主核 / AI 的关系

DiskANN 与主核（多模态数据库内核 `engine/db/`）在五个核心问题上给出同构答案，但成熟度差距明显——**这五个同构点恰好是十篇机制页的骨架**。

**其一，索引键与堆表分离。** `CachedDiskVertexProvider` 从 SSD 取节点，相当于 PG 索引页从堆表取 tuple；`DiskSectorGraph` 的扇区寻址对应 `BufferPool` 按 block 号取页——**「索引用于找、数据用于用」**。但 PG 有 `pg_buffercache` 可查命中率，DiskANN 的 cache 没有系统视图。

**其二，配置来源可追溯。** `Config` 的 `try_from_builder` 做交叉校验，对应 PG 的 `postgresql.conf` + `ALTER SYSTEM` + `pg_settings.source`——**「非法配置挡在构造期」**，但 DiskANN 没有「当前生效值来自哪里」的可查询记录。

**其三，执行路径可观测。** `SearchStats` 报告 `cmps`/`hops`，对应 `EXPLAIN ANALYZE` 的 actual rows/time——**单次调用可度量**，但 PG 有 `pg_stat_statements` 跨查询聚合，DiskANN 没有。

**其四，删除与回收。** EBR 的 retire/reclaim 分离对应 MVCC 的 `xmin/xmax` 与 `VACUUM`——**「旧版本何时可回收」是同一问题**；PG 能报告 dead tuples 与长事务阻塞，DiskANN 的 `try_advance` 只有进程内状态。

**其五，锁与等待。** `StripedLocks` 的 Fibonacci 哈希条带对应 `pg_locks` 的锁模式与 `pg_stat_activity.wait_event_type`——**「并发冲突要能观察」**；DiskANN 靠不相交分区规避冲突，没有可查询的锁/等待视图。

**而有一处主核明显更强：**「生命周期、配置来源、执行路径、锁等待要能查询」。PG 用 `pg_index.indisvalid`、`pg_settings.source`、`EXPLAIN ANALYZE`、`pg_locks` 四张视图回答「系统处于什么状态、为什么、跑了什么、谁在等」；DiskANN 全靠进程内计数器与调用方日志——**这是主核必须守住的观察面优势**。

对 AI 工程，DiskANN 的五个机制直接可用。其一，**「存储抽象单一契约」**：agent 的记忆后端可换而不改检索算法。其二，**「搜索参数双轴」**：召回与并行度分别按预算调，不混成一个旋钮。其三，**「更新不合并」**：长期运行的 agent 知识库需要在线局部修补。其四，**「读无锁 + epoch 回收」**：读密集的检索服务要避免锁成为瓶颈。其五，**「可观测性要有系统视图」**：agent 的索引状态、配置来源、执行路径必须可查询——这是把 DiskANN 的教训反向用到主核与 agent 平台的关键。
- **v2 新增**：[`f66-garnet-kv-provider.md`](f66-garnet-kv-provider.md) —— Garnet KV 上的 provider：图在 Rust 里走，数据按词条交给宿主的回调
- **v2 新增**：[`f67-garnet-free-space-id-reuse.md`](f67-garnet-free-space-id-reuse.md) —— Garnet 的空闲空间图：一位记录可用状态，复用队列与量化切换决定何时取号
- **v2 新增**：[`f68-garnet-ffi-callback-bridge.md`](f68-garnet-ffi-callback-bridge.md) —— Garnet 的 FFI 桥：函数指针接回宿主，标签判断无权决定几何接纳
- **v2 新增**：[`f69-versioned-save-load-records.md`](f69-versioned-save-load-records.md) —— 版本化保存与加载：带版本号的记录树，兼容由类型自己的旧版分支决定
- **v2 新增**：[`f70-record-manifest-sidecar-binaries.md`](f70-record-manifest-sidecar-binaries.md) —— 记录清单与侧车二进制：句柄指向内容，文件登记和最终清单才构成一次成功保存
- **v2 新增**：[`f71-benchmark-job-json-output.md`](f71-benchmark-job-json-output.md) —— 基准作业与 JSON 结果：先匹配注册表，再建库或加载，逐项保存结果而不是整轮重跑
- **v2 新增**：[`f72-recall-and-exact-groundtruth.md`](f72-recall-and-exact-groundtruth.md) —— 召回率与真实近邻：完整的暴力打分为何还要核对并列距离
- **v2 新增**：[`f73-synthetic-data-label-generators.md`](f73-synthetic-data-label-generators.md) —— 合成数据与标签工具：球面样本只是分布之一，固定种子标签也不等于均匀抽样
- **v2 新增**：[`f74-vector-data-iterator-batches.md`](f74-vector-data-iterator-batches.md) —— 向量数据迭代器：按块读定长记录，用 seek 控制随位置，不用整库读进内存
- **v2 新增**：[`f75-tokio-rayon-parallel-build.md`](f75-tokio-rayon-parallel-build.md) —— 构建的并行调度：Tokio 派任务、内部算法可再并行，两级工作并非总是越多越好
- **v2 新增**：[`f76-tracing-instrumentation.md`](f76-tracing-instrumentation.md) —— 追踪、计数器与计时：用现成的穷举证据和库内返回统计，而不是假想一个统一埋点层
- **v2 新增**：[`f77-error-layers-recoverability.md`](f77-error-layers-recoverability.md) —— 错误分层与可重试分类：读旧版失败与内部结构失效不是同一种失败，重试不等于改换格式
- **v2 新增**：[`f78-graph-test-synthetic-provider.md`](f78-graph-test-synthetic-provider.md) —— 测试用合成图提供者：小格子几何可枚举，内存提供者用来守住图算法的调用契约
- **v2 新增**：[`f79-input-validation-nonzero.md`](f79-input-validation-nonzero.md) —— 参数校验与非零类型防线：能解析的 JSON 不一定能执行，半合法数组也不自动满足每项约束
- **v2 新增**：[`f80-cross-arch-simd-dispatch.md`](f80-cross-arch-simd-dispatch.md) —— 跨架构 SIMD 抽象与运行时分派：一个后端证书决定能发什么指令，按编译目标选当前型
- **v2 新增**：[`f81-distance-families-similarity-semantics.md`](f81-distance-families-similarity-semantics.md) —— 距离函数族与相似度语义：相同两向量可给出不同值，数学值不等于图搜索的排序分值
- **v2 新增**：[`f82-contains-simd-dedup.md`](f82-contains-simd-dedup.md) —— contains 用 SIMD 去重：先找同道邻边是否存在，再决定是否追加；查到第一位不等于要删重复
- **v2 新增**：[`f83-rowmajor-views-reborrow.md`](f83-rowmajor-views-reborrow.md) —— 行主序矩阵视图与借用转换：按行解释切片，拥有数组、重借视图与可复用容量不是一种所有权
- **v2 新增**：[`f84-element-types-vector-repr.md`](f84-element-types-vector-repr.md) —— 元素类型转换与向量表示：VectorRepr 接通距离与还原，f16 和整数并不是同一张图精度选项
- **v2 新增**：[`f85-aligned-allocation-ownership.md`](f85-aligned-allocation-ownership.md) —— 对齐分配与所有权封装：Poly 使对象和分配器成对，Bump 只整体归还
- **v2 新增**：[`f86-matrix-kernels-maxsim.md`](f86-matrix-kernels-maxsim.md) —— 矩阵核与 MaxSim 分块：GEMM-lite 只输出每行最大点积，已有核不另存 m×n 中间表
- **v2 新增**：[`f87-object-pool-scratch-reuse.md`](f87-object-pool-scratch-reuse.md) —— 对象池与搜索暂存复用：池只保存空闲对象，借完可以新建，不能保证每次查询零分配
- **v2 新增**：[`f88-flat-scan-recall-baseline.md`](f88-flat-scan-recall-baseline.md) —— 平坦索引作为召回基线：按行扫描完整候选，再利用后处理输出前 K
- **v2 新增**：[`f89-binary-row-discriminated-records.md`](f89-binary-row-discriminated-records.md) —— 两种 DiskANN 二进制记录：定宽矩阵先核对字节预算，错列文件先核对各行长度
- **v2 新增**：[`f90-projected-eigen-all-pairs.md`](f90-projected-eigen-all-pairs.md) —— ProjectedEigen：每个子向量配对都贡献一项负平方内积
- **v2 新增**：[`f91-multi-vector-repr-allocation.md`](f91-multi-vector-repr-allocation.md) —— 同一多向量矩阵的三种句柄：形状、原始行存储与谁负责释放
- **v2 新增**：[`f92-sharded-adjacency-buffer.md`](f92-sharded-adjacency-buffer.md) —— 内存邻接缓冲：一块定宽记录、片锁与可变快照
- **v2 新增**：[`f93-fixed-slice-max-heap.md`](f93-fixed-slice-max-heap.md) —— 固定切片上的最大堆：回调改根、沿孩子下坠与堆序而非排序
- **v2 新增**：[`f94-linalg-sgemm-shape-checks.md`](f94-linalg-sgemm-shape-checks.md) —— 线性代数外壳：三张矩阵先查溢出再比长度，beta 有无翻译成覆盖或累加，下三角只写一半
- **v2 新增**：[`f95-chunk-offsets-pq-partition.md`](f95-chunk-offsets-pq-partition.md) —— PQ 分块偏移表：三道构造校验、缓存维度、余数前置均分与分块视图长度绑定
- **v2 新增**：[`f96-vertex-id-dense-index-compile-time-width-guard.md`](f96-vertex-id-dense-index-compile-time-width-guard.md) —— 稠密顶点号两道闸：关联常量的编译期宽度断言、运行期最大可达号校验、IdRange 的委托式迭代器
- **v2 新增**：[`f97-async-bound-bundles-empty-traits.md`](f97-async-bound-bundles-empty-traits.md) —— 约束打包的四个名字：AsyncFriendly / SendFuture / AssertSend / Const 与 SupportedLaneCount
- **v2 新增**：[`f98-allocator-forwarding-alignment.md`](f98-allocator-forwarding-alignment.md) —— 分配器两方法契约、零字段错误、转发时布局改回去、对齐指数化
- **v2 新增**：[`f99-tracked-logging-macros.md`](f99-tracked-logging-macros.md) —— 四个带调用方位置的日志宏、file!/line! 不认 track_caller、两个自定义字段与读日志的优先次序、不开功能时的「只校验格式」替身
- **v2 新增**：[`f114-insert-retry-config.md`](f114-insert-retry-config.md) —— InsertRetry 实验性插入重试配置：三字段（两个 NonZeroU32 一个 bool）与 should_retry、should_saturate 两个判定
- **v2 新增**：[`f115-graph-strategy-markers.md`](f115-graph-strategy-markers.md) —— graph::strategy 的两个零大小标记 FullPrecision 与 Quantized（只派生 Debug/Clone/Copy，无字段）
- **v2 新增**：[`f100-vector-id-trait-and-local-counter.md`](f100-vector-id-trait-and-local-counter.md) —— VectorId 特质的十四个约束与 blanket 实现（文档建议优先 u32）；Counter 的 Relaxed 加减与 LocalCounter 的「本地攒、析构写回」
- **v2 新增**：[`f101-async-tools-around-iter.md`](f101-async-tools-around-iter.md) —— 环形窗口迭代器 Around：skip 中心、长度上限 n-1、越界静默夹取、ExactSizeIterator、get_unchecked（附 DynamicBalancer 原子计数器）
- **v2 新增**：[`f100-error-module-facade.md`](f100-error-module-facade.md) —— DiskANN 的错误模块门面：再导出、StandardError 与 message! 宏
