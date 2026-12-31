---
project: faiss
feature: hnsw-graph
title: HNSW 分层可导航小世界图
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/HNSW.cpp
    symbols: [HNSW, random_level, set_default_probas, neighbor_range, search_level_0]
  - path: faiss/IndexHNSW.cpp
    symbols: [IndexHNSW, efSearch, efConstruction]
  - path: faiss/impl/hnsw/MinimaxHeap.h
    symbols: [MinimaxHeap, MinimaxHeapT]
---

<figure class="wiki-viz" data-viz="faiss-d01-hnsw-graph" data-kind="flow-chart" data-title="Faiss HNSW 分层可导航小世界图：offsets/neighbors、随机层数与束搜索"></figure>

## 一句话职责

用随机层数的多层近邻图把高维检索变成「从入口点贪心跳到最近邻」的图遍历，用 `efConstruction` / `efSearch` 控制构建质量与查询预算。

## 机制是什么

**HNSW（Hierarchical Navigable Small World）用「高速公路 + 本地街道」的比喻最好理解：** 上层节点稀疏、连边跨度大，负责快速接近目标区域；底层包含所有节点，负责精确定位。查询从最高层入口点开始，贪心走到当前层最近节点，再降到下一层继续，最后在第 0 层做束搜索。

`faiss/impl/HNSW.cpp` 开头就是图结构的算术：`HNSW::nb_neighbors(layer_no)` 用 `cum_nneighbor_per_level[layer_no+1] - cum_nneighbor_per_level[layer_no]` 算某层每节点的邻居槽数；`neighbor_range(no, layer_no, &begin, &end)` 用 `offsets[no] + cum_nb_neighbors(layer_no)` 定位到扁平 `neighbors` 数组的一段——**整个多层图被压进 `offsets[] + neighbors[]` 两个连续数组**，节点号是数组下标，没有指针。

**层数由随机采样决定。** `HNSW::set_default_probas(M, levelMult=1/log(M))` 按 `proba = exp(-level / levelMult) * (1 - exp(-1 / levelMult))` 逐层生成概率，直到 `proba < 1e-9` 停止；`cum_nneighbor_per_level` 第 0 层累计 `M*2` 个邻居，上层每层 `M` 个。`random_level()` 用 `rng.rand_float()` 落在哪层就返回哪层——**层数服从几何分布，M 越大层数期望越小**。`HNSW(int M)` 构造函数固定 `rng(12345)`——**默认种子固定，构建可复现**。

`efConstruction` 与 `efSearch` 是两个核心预算：构建时 `add_links_starting_from` 在候选集里保留至多 `efConstruction` 个更近邻；查询时 `efSearch` 是束宽。`IndexHNSW.cpp` 里 `efSearch` 可被 `SearchParametersHNSW` 的 `hnsw_params->efSearch` 覆盖——**构建期固化结构，查询期可调预算**。

### 为什么要分层

上层稀疏连边跨度大，一次贪心就能跳到目标附近；底层稠密，负责精确定位。分层让搜索步数从 O(n) 降到 O(log n) 量级。

### 为什么邻居数按层递减

上层是「高速公路」，边少而长；底层是「本地街道」，边多而短 —— M 在第 0 层乘 2 反映了这种不对称。

## 怎么实现的

**连边算法分两步：找候选 + 裁剪。** `hnsw_detail::greedy_update_nearest` 在给定层从入口点出发，用 `neighbor_range` 取邻居，通过 `qdis.distances_batch_4` 一次算 4 个距离（注释「the following version processes 4 neighbors at a time」，参考版在单测 `test_hnsw.cpp`）——**批量距离计算是 HNSW 构建的性能关键**。当最近点不再变化时返回。`add_links_starting_from` 从最近点出发收集候选，交给 `HNSW::shrink_neighbor_list`。

**`shrink_neighbor_list` 的启发式值得逐句读。** 注释写「Enumerate vertices from nearest to farthest from query, keep a neighbor only if there is no previous neighbor that is closer to that vertex than the query」：对候选 v1，遍历已保留邻居 v2，若 `Comp::cmp(dist_v1_q, dist_v1_v2)` 成立（即 v2 比查询点更靠近 v1）就判定 v1 冗余。`keep_max_size_level0` 参数确保第 0 层邻居数不少于 `2*M`，注释指出这是为了 `faiss::gpu::GpuIndexCagra::copyFrom(IndexHNSWCagra*)` 能工作——**一个为了 GPU 互操作而保留的下界**。`prune_headroom` 用 `max_size - max_size * clamp(headroom, 0, 0.5)` 预留修剪余量。

**查询循环是双堆束搜索。** `search_level_0_impl` / `HNSW::search_level_0` 用 `MinimaxHeapT` 维护两个堆：`candidates`（下一次要扩展的点，按距离最小/最相似优先 `pop_min`）与 `res`（已找到的结果）。`extract_search_params` 解析出 `do_dis_check`、`efSearch`、`sel`。`add_to_heap` lambda 每次把邻居加入候选堆，若比当前阈值更近则加入结果堆；`do_dis_check` 时用 `candidates.count_below(d0) >= efSearch` 提前停，否则 `nstep > efSearch` 停。**两种停止条件对应「已看到足够多更近点」与「扩展步数用尽」**。`VisitedTable vt` 用 `vt.set(v1)` 去重，`vt.prefetch(v1)` 预取。

**`MinimaxHeap.h` 的模板设计支持距离/相似度两种模式。** `MinimaxHeapT<HC_ = CMax<float,int32_t>>`：距离模式底层是最大堆（堆顶最远），相似度模式是最小堆；`push` 把 NaN 距离当 `HC::neutral()` 处理，`count_below(thresh)` 用 `HC::cmp(thresh, dis[i])` 统一两种语义。`pop_min` 是运行时派发（NONE + AVX2 + AVX512）。`HNSW::permute_entries(map)` 展示图重编号：构造逆映射 `imap`，对 `levels` / `offsets` / `neighbors` / `entry_point` 全部重映射——**图索引的批量删除/压缩本质是一次全量重编号**。

### search_level_0_impl 的循环

while candidates 非空：pop_min 取最近点，取邻居算距离，更近的进 candidates 与 results —— 直到候选耗尽或达到 ef。

### shrink_neighbor_list 的剪枝

候选按距离从小到大处理，每条只有不被已留邻居「遮挡」才保留 —— 这正是 HNSW 论文里的启发式剪枝规则。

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

## 先讲个场景

### 场景一：高速公路加本地街道

上层节点稀疏、连边跨度大，负责快速接近目标区域；底层包含所有节点，负责精确定位。查询从最高层入口点开始，贪心走到当前层最近节点，再降到下一层，最后在第 0 层做束搜索。

### 场景二：两个预算

构建时 efConstruction 决定候选集保留多少；查询时 efSearch 是束宽 —— 构建期固化结构，查询期可调预算。

### 场景三：默认种子固定

HNSW(int M) 构造函数固定 rng(12345) —— 同一批输入构建出的图可复现，便于排错与回归。

### 场景四：为 GPU 互操作留的下界

keep_max_size_level0 确保第 0 层邻居数不少于 2*M —— 注释指明这是为了 faiss::gpu::GpuIndexCagra::copyFrom 能工作。

### 场景五：批量算距离提速

greedy_update_nearest 一次算 4 个邻居的距离 —— 注释里说参考版在单测 test_hnsw.cpp 里，还有单条版本可对照。

### 场景六：建图与查询分开调

同一张图，建图时调 efConstruction 换来质量，查询时调 efSearch 换来召回 —— 两个参数互不影响，可以分别拧。

### 场景七：换底层存储

storage 可以是 IndexFlat（原始向量）或 SQ / PQ 压缩后的码 —— 图本身只管邻居，距离由 storage 给。

## 数据结构长什么样

### 两个连续数组

offsets（每个节点起始偏移）与 neighbors（邻居编号）—— 整个多层图压进这两个数组：neighbor_range 用 offsets[no] + cum_nb_neighbors(layer_no) 定位一段，邻居数由 nb_neighbors 给出。

### cum_nneighbor_per_level

第 0 层累计每节点 M*2 个邻居，上层每层 M 个 —— neighbor_range 的区间长度就是 nb_neighbors(layer_no)。

### 概率表 proba

set_default_probas(M, levelMult) 按 proba = exp(-level/levelMult) 乘 (1 - exp(-1/levelMult)) 逐层算，直到 proba < 1e-9 —— 层数的几何分布由它决定。

### levels 数组

每个节点存自己的最高层（levels[i]）—— random_level() 抽出来写进去；构建与查询都要按它判断哪些层参与。

### MinimaxHeapT

两个堆：candidates（下一次要扩展的点，按距离最小 pop_min）与 results（保留前 ef 个）—— search_level_0_impl 用它们做双堆束搜索。

### IndexHNSW 的字段

hnsw（HNSW 图本身）、storage（底层索引：Flat 或 SQ / PQ）、efSearch、efConstruction、own_fields —— efSearch 可被请求级参数覆盖。

### offsets 的含义

offsets 数组长度是 n+1：第 i 个节点的邻居存于 offsets[i] 到 offsets[i+1] —— 前缀和式的索引。

### neighbors 的宽度

每节点每层的邻居槽数是 cum_nneighbor_per_level 的差；第 0 层 M*2、上层 M —— 槽数是容量，实际邻居可能更少。

### levels 与入口点

入口点（entry_point）是最高层的一个节点，查询从它开始；levels 数组记录每个节点被分到的最高层。

### MinimaxHeap 的实现

MinimaxHeap.h 里的 MinimaxHeap 与 MinimaxHeapT 是一个按距离维护的堆，支持 pop_min 与 update —— 候选与结果两个堆都用它。

### HNSW 的构造参数

HNSW(int M)：M 决定每层邻居数；efConstruction 与 efSearch 在 IndexHNSW 上；levelMult 默认 1/log(M)。

### 邻接表与 offsets

neighbors 是扁平的 idx_t 数组，offsets 是每个节点的起点 —— 节点 i 的邻居区段是 offsets[i] 到 offsets[i+1]，区间内按层再细分。

### 每层槽数的前缀和

cum_nneighbor_per_level 是前缀和数组：layer 层每节点的槽数就是相邻两项的差，第 0 层是 M*2、上层是 M。

### visible_table 之类的辅助

HNSW 里还有可见性表与 visited 标记 —— 搜索时避免重复访问同一节点；它们是搜索期的临时结构，不属于图本身。

### offsets 的大小

offsets 长度等于节点数加一（末尾哨兵），neighbors 长度等于各层槽数的总和 —— 图的内存占用就是两个数组。

### HNSW 的 M 与 max_level

M 决定每层槽数；max_level 是一个上限，防止 random_level 抽到过高的层 —— 层的实际高度不会超过它。

### 槽的类型

neighbors 的元素是 idx_t（向量编号），-1 表示空槽 —— 与扁平索引的标签类型一致。

### 图的只读视图

搜索不修改图：search_level_0 只读 offsets 与 neighbors，用局部堆保存遍历状态 —— 所以多线程并发搜索是安全的。

### levels 的用途

levels[i] 是节点 i 所在的最高层 —— 插入新节点时只在它的层级范围内连边。


### 槽数与 M 的关系

第 0 层是 2M 个槽而上面各层是 M —— 底层要容纳更多短边，上层只要少数长边。M 是构造参数，槽数随它线性变。

## 一次操作里数据怎么变

### 一次 add 的连边

add_links_starting_from 从入口点出发分层下降，到对应层收集候选，交给 shrink_neighbor_list 裁剪，然后把新节点写进 neighbors 数组、更新 offsets —— 邻居是双向写。

### 一次 search_level_0

束搜索在 candidates 里 pop_min 取最接近的点扩展，把更近的邻居塞进去，直到候选堆空或到预算 —— results 里留着前 ef 个候选作为返回。

### 一次 distances_batch_4

greedy_update_nearest 一次处理 4 个邻居（注释 the following version processes 4 neighbors at a time）—— 批量距离计算是构建的性能关键。

### 一次 shrink_neighbor_list 的逐条判断

对候选 v1 遍历已保留邻居 v2：若 cmp(dist_v1_q, dist_v1_v2) 成立（v2 比查询点更靠近 v1）则 v1 冗余 —— 从近到远枚举。

### 一次 prune_headroom

裁剪时预留余量：prune_headroom = max_size - max_size 乘 clamp(headroom, 0, 0.5) —— 不裁到正好，给后续插入留位置。

### 一次 random_level

rng.rand_float() 落在哪层返回哪层 —— 节点被分到某个层级的概率由上层的 proba 表决定。

### 一次 neighbor_range 的定位

neighbor_range(no, layer_no, &begin, &end) 用 offsets[no] + cum_nb_neighbors(layer_no) 算出 begin 与 end —— 取这段就是该节点在该层的邻居。

### 一次双向写邻居

新节点连到旧节点后，旧节点的邻居表也要更新 —— 否则图不对称；这是 add 里最细的一步。

### 一次 efSearch 覆盖

SearchParametersHNSW 里的 hnsw_params->efSearch 若存在就覆盖索引上的 efSearch —— 查询级预算。

### 一次 greedy_update_nearest

在给定层从入口点出发，用 neighbor_range 取邻居，算距离，走到最近点直到不再变化 —— 层内的贪心下降。

### 一次 search_level_0 的双堆

candidates 用 MinimaxHeapT 存待扩展点（pop_min 取最近的），results 存已扩展的结果 —— 每扩展一个邻居就 update 一次。

### 一次到层底

greedy_update_nearest 一直走到当前层没有更近的邻居为止，再降一层 —— 下降的层数就是节点的层级。

### 一次添加的层数选择

random_level() 决定新节点分到哪层；若它比当前最高层还高，它就是新的入口点 —— 图的高度因此单调不减。

### 一次批量距离的收益

distances_batch_4 把 4 个邻居的距离一次算完 —— 与逐个算相比，SIMD 利用率更高。

### 一次邻居更新的可见性

插入时新邻居写进 neighbors 数组、同时更新 offsets 前缀和 —— 前缀和与数组必须一致，否则 neighbor_range 会错位。

### 一次从入口点开始

entry_point 是最高层的某个节点 —— 搜索第一步就是拿它的邻居开始算距离。

## 边界与常见误解

- 「HNSW 是精确检索」：它是近似图索引，搜索结果是按图遍历找到的候选，召回取决于 efSearch —— 要精确结果用 IndexFlat。
- 「邻居数随便定」：第 0 层是 M*2、上层是 M，由 cum_nneighbor_per_level 定；shrink_neighbor_list 只保证不少于这个数（keep_max_size_level0 的下界）。
- 「ef 越大越好」：efConstruction 大构建慢但图质量高；efSearch 大召回高但查询慢 —— 两个 ef 是两个不同阶段的旋钮。
- 「层数是均匀分布」：几何分布（exp），M 越大层数期望越小 —— M 决定图的「高速公路」密度。
- 「种子无所谓」：默认 rng(12345) 固定，图因此可复现；改成随机种子后同一批数据的图会不同。
- 「图是单层」：多层；查询从最高层入口点开始逐层下降，只在第 0 层做束搜索。
- 「距离可以任意度量」：IndexHNSW 默认用 L2（或 IP）；换度量要换 storage 与距离计算器。
- 「offsets 是节点号」：offsets 是数组偏移，节点号是数组下标，两者不是同一个东西。

- neighbors 是定长槽：每层开的槽数固定，删邻居后槽位空着还是压缩要看实现 —— 空槽用 -1 表示。
- 入口点必须是最上层节点：从非最上层入口开始搜索会漏掉那些只在更高层可达的路径。

- efConstruction 的最小值：它必须不小于 M（否则候选集装不下邻居数），IndexHNSW 的构造里会检查。
- 图的规模：offsets 加 neighbors 的大小与节点数乘平均层数乘邻居数成正比 —— 不是 O(n) 常数那么小。
