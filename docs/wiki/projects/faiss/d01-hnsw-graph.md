---
project: faiss
feature: hnsw-graph
title: HNSW 分层可导航小世界图
page_type: feature
schema_version: 1
refs:
  - path: faiss/impl/HNSW.cpp
    symbols: [HNSW, random_level, set_default_probas, neighbor_range, search_level_0]
  - path: faiss/IndexHNSW.cpp
    symbols: [IndexHNSW, efSearch, efConstruction]
  - path: faiss/impl/hnsw/MinimaxHeap.h
    symbols: [MinimaxHeap, MinimaxHeapT]
---
## 一句话职责

用随机层数的多层近邻图把高维检索变成「从入口点贪心跳到最近邻」的图遍历，用 `efConstruction` / `efSearch` 控制构建质量与查询预算。

## 机制是什么

**HNSW（Hierarchical Navigable Small World）用「高速公路 + 本地街道」的比喻最好理解：** 上层节点稀疏、连边跨度大，负责快速接近目标区域；底层包含所有节点，负责精确定位。查询从最高层入口点开始，贪心走到当前层最近节点，再降到下一层继续，最后在第 0 层做束搜索。

`faiss/impl/HNSW.cpp` 开头就是图结构的算术：`HNSW::nb_neighbors(layer_no)` 用 `cum_nneighbor_per_level[layer_no+1] - cum_nneighbor_per_level[layer_no]` 算某层每节点的邻居槽数；`neighbor_range(no, layer_no, &begin, &end)` 用 `offsets[no] + cum_nb_neighbors(layer_no)` 定位到扁平 `neighbors` 数组的一段——**整个多层图被压进 `offsets[] + neighbors[]` 两个连续数组**，节点号是数组下标，没有指针。

**层数由随机采样决定。** `HNSW::set_default_probas(M, levelMult=1/log(M))` 按 `proba = exp(-level / levelMult) * (1 - exp(-1 / levelMult))` 逐层生成概率，直到 `proba < 1e-9` 停止；`cum_nneighbor_per_level` 第 0 层累计 `M*2` 个邻居，上层每层 `M` 个。`random_level()` 用 `rng.rand_float()` 落在哪层就返回哪层——**层数服从几何分布，M 越大层数期望越小**。`HNSW(int M)` 构造函数固定 `rng(12345)`——**默认种子固定，构建可复现**。

`efConstruction` 与 `efSearch` 是两个核心预算：构建时 `add_links_starting_from` 在候选集里保留至多 `efConstruction` 个更近邻；查询时 `efSearch` 是束宽。`IndexHNSW.cpp` 里 `efSearch` 可被 `SearchParametersHNSW` 的 `hnsw_params->efSearch` 覆盖——**构建期固化结构，查询期可调预算**。

## 怎么实现的

**连边算法分两步：找候选 + 裁剪。** `hnsw_detail::greedy_update_nearest` 在给定层从入口点出发，用 `neighbor_range` 取邻居，通过 `qdis.distances_batch_4` 一次算 4 个距离（注释「the following version processes 4 neighbors at a time」，参考版在单测 `test_hnsw.cpp`）——**批量距离计算是 HNSW 构建的性能关键**。当最近点不再变化时返回。`add_links_starting_from` 从最近点出发收集候选，交给 `HNSW::shrink_neighbor_list`。

**`shrink_neighbor_list` 的启发式值得逐句读。** 注释写「Enumerate vertices from nearest to farthest from query, keep a neighbor only if there is no previous neighbor that is closer to that vertex than the query」：对候选 v1，遍历已保留邻居 v2，若 `Comp::cmp(dist_v1_q, dist_v1_v2)` 成立（即 v2 比查询点更靠近 v1）就判定 v1 冗余。`keep_max_size_level0` 参数确保第 0 层邻居数不少于 `2*M`，注释指出这是为了 `faiss::gpu::GpuIndexCagra::copyFrom(IndexHNSWCagra*)` 能工作——**一个为了 GPU 互操作而保留的下界**。`prune_headroom` 用 `max_size - max_size * clamp(headroom, 0, 0.5)` 预留修剪余量。

**查询循环是双堆束搜索。** `search_level_0_impl` / `HNSW::search_level_0` 用 `MinimaxHeapT` 维护两个堆：`candidates`（下一次要扩展的点，按距离最小/最相似优先 `pop_min`）与 `res`（已找到的结果）。`extract_search_params` 解析出 `do_dis_check`、`efSearch`、`sel`。`add_to_heap` lambda 每次把邻居加入候选堆，若比当前阈值更近则加入结果堆；`do_dis_check` 时用 `candidates.count_below(d0) >= efSearch` 提前停，否则 `nstep > efSearch` 停。**两种停止条件对应「已看到足够多更近点」与「扩展步数用尽」**。`VisitedTable vt` 用 `vt.set(v1)` 去重，`vt.prefetch(v1)` 预取。

**`MinimaxHeap.h` 的模板设计支持距离/相似度两种模式。** `MinimaxHeapT<HC_ = CMax<float,int32_t>>`：距离模式底层是最大堆（堆顶最远），相似度模式是最小堆；`push` 把 NaN 距离当 `HC::neutral()` 处理，`count_below(thresh)` 用 `HC::cmp(thresh, dis[i])` 统一两种语义。`pop_min` 是运行时派发（NONE + AVX2 + AVX512）。`HNSW::permute_entries(map)` 展示图重编号：构造逆映射 `imap`，对 `levels` / `offsets` / `neighbors` / `entry_point` 全部重映射——**图索引的批量删除/压缩本质是一次全量重编号**。

## 关键取舍

**源码事实：** `faiss/impl/HNSW.cpp`（2057 行）的 `set_default_probas` 按 `exp(-level/levelMult)*(1-exp(-1/levelMult))` 分配层概率，`nb_neighbors` 第 0 层 `M*2`、上层 `M`；`shrink_neighbor_list` 注释「v1 is bad if some previously-kept neighbor v2 is closer to v1 than the query」，并因 `GpuIndexCagra::copyFrom` 保留 `keep_max_size_level0`；`search_level_0` 用 `count_below(d0) >= efSearch` 或 `nstep > efSearch` 双停止条件；`HNSW(int M)` 固定 `rng(12345)`。`faiss/impl/hnsw/MinimaxHeap.h`（113 行）的 `MinimaxHeapT` 用 `HC::neutral()` 处理 NaN。

**架构推论：** 「扁平数组 + 偏移」让图结构紧凑、缓存友好，代价是重编号必须全量拷贝（`permute_entries`）。

**架构推论：** 「固定随机种子」让构建可复现，但所有索引同构——生产环境多样性要靠显式设置种子。

**架构推论：** 「shrink 启发式」用局部几何近似度而非全局最优，是 ANN 图索引精度/构建时间的经典折中。

**架构推论：** 「为 GPU 互操作保留 2M 下界」说明跨后端兼容会反向约束核心算法。

**而有一处主核明显更强：「图的大小与状态要能被查询」。** faiss 的 `print_neighbor_stats` 只在 verbose 时打印平均邻居数；主核有 `pg_index.indisvalid`（索引是否可用）、`pg_stat_user_indexes.idx_scan`（使用次数）与 `VACUUM FULL` 式重建——**索引生命周期与使用统计在主核是一等公民**。

对 agent 工程最直接的价值有五条。其一，**图结构要紧凑**：扁平数组优于指针图。其二，**随机层数要可复现**：固定种子便于调试。其三，**连边启发式要理解几何意义**：别盲目调 M。其四，**双停止条件**：既看步数也看候选质量。其五，**索引状态可查询**：agent 的图索引要能报告规模、状态与使用次数。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `faiss/impl/HNSW.cpp` | `HNSW` | 分层图结构与搜索（2057 行） |
| `faiss/impl/HNSW.cpp` | `random_level` / `set_default_probas` | 随机层数生成 |
| `faiss/impl/HNSW.cpp` | `neighbor_range` | 扁平邻居数组寻址 |
| `faiss/impl/HNSW.cpp` | `search_level_0` | 双堆束搜索 |
| `faiss/IndexHNSW.cpp` | `IndexHNSW` | HNSW 索引包装（1902 行） |
| `faiss/IndexHNSW.cpp` | `efSearch` / `efConstruction` | 查询/构建预算 |
| `faiss/impl/hnsw/MinimaxHeap.h` | `MinimaxHeapT` | 双模式堆（113 行） |

## 参考

- [faiss 源码：HNSW.cpp](https://github.com/facebookresearch/faiss/blob/main/faiss/impl/HNSW.cpp)
- [faiss 源码：IndexHNSW.cpp](https://github.com/facebookresearch/faiss/blob/main/faiss/IndexHNSW.cpp)
- [HNSW 原始论文（Malkov & Yashunin）](https://arxiv.org/abs/1603.09320)
- [PostgreSQL 索引统计视图](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系

faiss 的 HNSW 与主核（多模态数据库内核 `engine/db/`）自带的 HNSW 实现在「**多层近邻图的持久化、构建与查询**」上是直接的对照——主核有 `engine/db/src/modalities/vector/hnsw.c`、`hnsw_search.c`、`vindex.c` 与 hnswlib 参考实现。

**「offsets + neighbors 扁平数组」对应主核 `vindex.h` 的定长记录布局**：主核每个节点一条定长记录 `[u32 id][u8 level][u16 cnt[]][u32 links[]]`，明确「定长才能放进定长槽页，寻址才是算术」；faiss 用 `neighbor_range` 按 `cum_nneighbor_per_level` 切片——**两者都是「用算术寻址换指针」**，主核还额外为页存储预留 id 与层级。

**「checkpoint 式持久化」的直接对照**：主核 `vindex.h` 注释明确「索引是从数据重建的（向量在 vstore 里，图是算出来的）……插入路径上一条索引日志都不用写」，崩溃后 `reindex`；faiss 的 `write_index` 把整份 HNSW 图序列化，`read_index` 恢复，且 `permute_entries` 必须全量重映射——**都把图当「可重建的派生结构」**，主核的策略更明确（不记日志）。

**「efSearch / efConstruction 预算」对应主核 `hnsw_am.h` 的 `ef` 参数与 `vec_bench` 对照基准**：主核用 hnswlib 做参考实现验证召回/延迟，faiss 用 `efSearch` 在运行期调预算——**都有参考实现作为质量锚点**。

**「pg_index.indisvalid 式状态」是 faiss 的缺口**：主核能报告索引是否重建完成，faiss 的 `print_neighbor_stats` 只在 verbose 时打印——**状态可查询性主核更强**。

对 agent 工程最直接的价值有五条。其一，**图用扁平数组**：缓存友好。其二，**索引当派生结构**：可重建就不记日志。其三，**固定种子可复现**：便于调试与对照。其四，**双停止条件**：步数与候选质量并重。其五，**状态可查询**：报告图规模、状态与重建进度。
