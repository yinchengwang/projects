---
project: faiss
feature: hnsw-layered-graph
title: HNSW 分层可导航小世界图：随机层数、层级副本与逐层下降的搜索入口
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/HNSW.h
    symbols: [HNSW, SearchParametersHNSW, assign_probas, cum_nneighbor_per_level, levels, offsets, neighbors, entry_point, max_level, random_level, set_default_probas, nb_neighbors, cum_nb_neighbors, neighbor_range, efSearch, efConstruction, is_similarity]
  - path: faiss/impl/HNSW.cpp
    symbols: [random_level, set_default_probas, prepare_level_tab, nb_neighbors, cum_nb_neighbors, neighbor_range, greedy_update_nearest_impl, search_impl, search_from_candidates_fixVT, shrink_neighbor_list, clear_neighbor_tables]
  - path: faiss/IndexHNSW.cpp
    symbols: [hnsw_add_vertices_deterministic, IndexHNSW, efSearch, efConstruction]
  - path: faiss/impl/hnsw/MinimaxHeap.h
    symbols: [MinimaxHeapT, count_below, pop_min]
---

# HNSW 分层可导航小世界图：随机层数、层级副本与逐层下降的搜索入口

## 先讲个场景

你手里有一批上百万条的高维向量，想查「跟这条查询最像的十条」。最笨的办法是把每条都算一遍距离，精确但慢得无法上线。你听说过「小世界图」：给每条向量连几条邻居，查询时从某个入口出发，沿着边一步步走到越来越近的点，通常几十跳就能落到目标附近。但纯图有个麻烦——入口点选得不好，或者图里有些远处的「长程边」没被利用，贪心走法容易卡在局部最优，Walk 半天还在离查询很远的地方打转。

HNSW 的解决办法很朴素却有效：**把图分成好几层，越往上越稀疏，连边跨度越大**。想象一张城市地图：顶层只有几条高速公路，能让你几步就从城市一端跨到另一端；中层是主干道，范围覆盖整座城；底层是每一条街道，包含所有地点。查询时你先在高速公路上快速逼近目标城区，再下到主干道缩小范围，最后在街道层做精细搜寻。 faiss 把这套思路落进 `HNSW` 这个结构：每个向量按随机抽样的结果决定自己出现在哪几层，层数越高越稀少；`entry_point` 是全图层数最高的那个点，搜索从它出发，从 `max_level` 逐层下降，每层只做「把当前最近点换成更近邻居」的贪心，到第 0 层才换成带 `ef` 个候选的束搜索。

这一页讲清四件事：层数怎么由随机概率定下来、同一个向量在各层怎么各存一份邻居、扁平数组怎么表达多层图、以及一次查询为什么只在高层保留一个当前点而不保留候选集。读完你会明白 HNSW 的加速来自「高层粗定位、底层精搜索」的分工，而不是某种神秘的近似公式——它搜的还是真实图，只是把搜索路径变短了。

<figure class="wiki-viz" data-viz="faiss-hnsw-layer-copies" data-kind="layer-graph" data-title="同一向量在多层各存一份邻居副本的分层图"></figure>

## 一句话职责

`HNSW` 用 `random_level` 给每个向量抽一个随机层数，把多层图压进 `levels` + `offsets` + `neighbors` 三个扁平数组，搜索时从 `entry_point` 出发、在 `max_level` 到 1 层用 `greedy_update_nearest_impl` 贪心下降，只在第 0 层用 `MinimaxHeapT` 保留 `ef` 个候选做束搜索。

## 机制是什么

### 高速公路与街道的分工

HNSW（Hierarchical Navigable Small World，分层可导航小世界图）的核心不是「存一份图」，而是「存一组层层细化的图」。第 0 层包含所有向量，每个点有 `2 * M` 个邻居槽；第 1 层及以上只保留随机抽样出的少数点，每个点有 `M` 个邻居槽。层数越高，留下的点越少、边越稀疏、单条边跨越的距离越远。搜索因此分成性质完全不同的两段：上层用**贪心**快速逼近（只跟踪一个当前最近点，走到没有更近邻居为止），底层用**束搜索**保证结果质量（同时维护 `ef` 个候选，直到停止条件满足）。

这两段的差别是理解 HNSW 的关键。很多初次读代码的人会把所有层当成同一种搜索，以为高层也有候选堆——其实没有。`search_impl` 里从 `max_level` 到 1 只循环调用 `greedy_update_nearest_impl`，`nearest` 是单个点号、`d_nearest` 是单个距离；只有降到第 0 层才构造 `MinimaxHeapT candidates(ef)` 并调用 `search_from_candidates_fixVT`。高层只负责把入口点「挪」到查询附近，真正的近邻搜索全在第 0 层完成。

### 层数服从几何分布

`HNSW` 构造函数 `HNSW(int M)` 用 `rng(12345)` 固定随机种子，调 `set_default_probas(M, 1.0 / log(M))` 生成每层概率。公式是 `proba = exp(-level / levelMult) * (1 - exp(-1 / levelMult))`，其中 `levelMult = 1 / log(M)`；逐层累加直到 `proba < 1e-9` 停止。结果存进 `assign_probas`，它是每个层级的抽样概率，总和接近 1。`random_level()` 抽一个 `rng.rand_float()`，从 `assign_probas` 第 0 项开始累减：落在哪一层就返回哪一层；极小概率走完所有层也没命中，就返回最后一层。层数期望是几何分布——`M` 越大，`levelMult` 越小，层数期望越低，但第 0 层邻居槽 `2 * M` 越多。

注意 `levels` 数组存的是 `pt_level + 1`（见 `prepare_level_tab`），也就是「基准层 = 1」。代码里判断一个点属不属于某层时用 `levels[i] > level`，真实层号要减一。这个「+1 偏移」容易看漏，读 `levels` 里的数字时别直接把它当层号。

### 同一个点在各层各有一份邻居

一个出现在第 L 层的点，在第 0 到第 L 层**各有一份邻居表**，各层的邻居互相独立：第 2 层的邻居不代表第 1 层也是邻居。`neighbor_range(no, layer_no, &begin, &end)` 用 `offsets[no] + cum_nb_neighbors(layer_no)` 定位到 `neighbors` 扁平数组的一段，这段就是点 `no` 在第 `layer_no` 层的邻居槽。因为 `cum_nneighbor_per_level` 是累计值，第 0 层占 `2*M` 个槽，第 1 层占接下来的 `M` 个，第 2 层再占接下来的 `M` 个，依此类推——`nb_neighbors(layer_no)` 就是相邻两个累计值之差。

这份「按层分段」的设计让多层图完全落进一维数组：不需要指针、不需要每层的独立容器，一个点的所有层邻居在 `neighbors` 里是连续的一段，靠算术就能切出来。代价是给点重编号（`permute_entries`）时必须把 `levels`、`offsets`、`neighbors`、`entry_point` 全部重映射——图是派生结构，整体重排比重载索引更划算。

### 搜索入口与两个预算旋钮

`entry_point` 记录全图 `max_level` 最高的那个点，搜索起点就是它。它不随查询变化——无论查询落在数据空间的哪个角落，都从同一个顶层入口往下走，靠上层的长程边快速逼近。`efConstruction` 决定建图时每层为候选集保留多少近邻（在 `search_neighbors_to_add` 的参考实现里能看到 `results.size() < efConstruction` 的判断），`efSearch` 决定第 0 层束搜索保留多少候选。两者都不改变图的基本结构：`efConstruction` 在建图期固化连接质量，`efSearch` 可在查询期通过 `SearchParametersHNSW` 覆盖——这是 faiss「构建期固化、查询期可调」的典型分工。

## 数据结构长什么样

### HNSW 的字段清单

`HNSW.h` 里的字段可以分三组读。第一组是层级描述：`assign_probas`（每层抽样概率）、`cum_nneighbor_per_level`（每层累计邻居槽数）、`levels`（每个点的层数加一）、`max_level`（全图最大层号）。第二组是图存储：`offsets`（长度 `ntotal + 1`，记录每个点在 `neighbors` 数组里的起点）与 `neighbors`（真正存邻居点号的扁平数组，注释直说 "this is where all storage goes"）。第三组是搜索与构建状态：`entry_point`、`efConstruction`、`efSearch`、`prune_headroom`、`check_relative_distance`、`search_bounded_queue`、`rng`。`is_similarity` 决定比较方向，`HNSW::C_distance`（`CMax`）用于「距离越小越近」，`C_similarity`（`CMin`）用于「分数越大越近」。

| 字段 | 类型 | 作用 |
|---|---|---|
| `assign_probas` | `vector<double>` | 每层抽样概率，总和约等于 1 |
| `cum_nneighbor_per_level` | `vector<int>` | 累计邻居槽数，逐层相减得每层槽数 |
| `levels` | `vector<int>` | 每点层数 + 1（基准层 = 1） |
| `offsets` | `vector<size_t>` | 每点在 neighbors 数组里的起点，长度 ntotal + 1 |
| `neighbors` | `MaybeOwnedVector<storage_idx_t>` | 扁平邻居表，所有存储都在这里 |
| `entry_point` | `storage_idx_t` | 搜索入口，初值 -1 |
| `max_level` | `int` | 全图最大层号，初值 -1 |

### 多层图如何映射到一维数组

想象三个点：点 0 在 2 层、点 1 在 1 层、点 2 只在 0 层。若 `M = 4`，第 0 层每点 8 个槽、第 1 层及以上每点 4 个槽。那么 `levels` 是 `[3, 2, 1]`（层号加一），`cum_nneighbor_per_level` 是 `[0, 8, 12, 16]`。`offsets` 按每点的层数累加：点 0 占 16 个槽、点 1 占 12 个、点 2 占 8 个，`offsets = [0, 16, 28, 36]`。`neighbor_range(0, 1, &begin, &end)` 给出 `begin = 0 + 8 = 8`，`end = 0 + 12 = 12`——这正是点 0 在第 1 层的 4 个邻居槽。`neighbor_range(0, 0, ...)` 给出 `[0, 8)`，是它在第 0 层的 8 个槽。一个点的所有层邻居在数组里紧挨着，靠 `cum_nb_neighbors` 加偏移就能切开。

这张映射关系是本章最需要看清的东西：层数决定一个点占多少槽，槽按层从低到高排布，起点由 `offsets` 给出，`-1` 表示空槽。`clear_neighbor_tables(level)` 遍历所有点、把某层的槽全置 `-1`；`neighbor_range` 遇到 `-1` 就 `break`，所以邻居表是「前缀有效、后面全空」的形态，而不是稀疏散点。

<figure class="wiki-viz" data-viz="faiss-hnsw-neighbor-fields" data-kind="struct-layout" data-title="HNSW 图存储字段布局：levels、offsets、neighbors 与 entry_point"></figure>

### `SearchParametersHNSW` 的查询期覆盖

`SearchParametersHNSW` 只有三个字段：`efSearch`（默认 16）、`check_relative_distance`（默认 true）、`bounded_queue`（默认 true）。`extract_search_params` 在每次搜索前先从 `hnsw` 读取这三个值，若传进来的 `params` 能 `dynamic_cast` 成 `SearchParametersHNSW`，就用参数里的值覆盖。这意味着同一份建好的图可以用不同 `efSearch` 反复查：调大更准更慢，调小更快但召回下降，而图本身一个字节都不用改。`efSearch` 还会在第 0 层被 `max(efSearch, k)` 兜底，保证候选池至少装得下要返回的 k 条结果。

### 可达性与对称性

HNSW 的连边在建图时保证近似对称：新点连向谁，谁也反向连回新点（见 `add_links_starting_from` 里对 `neighbors_to_add` 逐个反向 `add_link_tpl`）。第 0 层所有点都在图里，理论上从 `entry_point` 可达所有点；上层只含少数点，层级越高越稀疏。搜索只在第 0 层收集结果，高层只是「导航」——这就是为什么高层不需要维护候选集，也不需要区分距离与相似度以外的任何状态。

## 怎么实现的

### 第一步：构造期定下层概率与槽数

`HNSW(int M)` 只做两件事：`rng` 用固定种子 12345 初始化，`set_default_probas(M, 1.0 / log(M))` 填 `assign_probas` 和 `cum_nneighbor_per_level`。`set_default_probas` 的循环从 `level = 0` 开始，每轮算 `proba = exp(-level / levelMult) * (1 - exp(-1 / levelMult))`，小于 `1e-9` 就停；否则把概率压进 `assign_probas`，并把累计槽数 `nn` 加上本层配额——第 0 层加 `2 * M`，其余层加 `M`——再压进 `cum_nneighbor_per_level`。循环结束时，这张表描述了「任意层数的点各需要多少个连续邻居槽」。这一步不碰任何向量，只把层级与槽数的规则备好。

### 第二步：随机层数与层级表

`prepare_level_tab(n, preset_levels)` 为新加的 n 个点建层级表。非预置时，对每个点调 `random_level()` 得到层号，`pt_level + 1` 压进 `levels`（基准层 = 1）；预置时直接采用调用方给好的 `levels`。随后遍历这些点，算出 `local_max_level`（本批最大层号），并按 `cum_nb_neighbors(pt_level + 1)` 累加 `offsets`——每个点占的槽数正好等于它所在层数对应的累计槽数。最后 `neighbors.resize(offsets.back(), -1)`，把所有槽初始化为空。返回的 `local_max_level` 由调用方决定是否抬高全局 `max_level`。这一步把「随机层数」变成「数组里的确定偏移」，是后续所有寻址的基础。

### 第三步：入口点的确定时机

`entry_point` 初值是 -1，表示图为空。`hnsw_add_vertices_deterministic` 在按层桶排序后，从最高层桶开始处理：若 `entry_point == -1`，就把当前桶第一个点设为入口，同时设 `max_level` 为该层；若某个批次出现 `pt_level > max_level` 的点，则标记 `raise_entry_point`，等该批次处理完再抬高入口。这个延迟很关键——注释明确说「在增量 add 上，直接抬高入口会让已经插入的整张图变成孤儿」。入口点必须是已连好边的点，不能是一个还没接进图的新点。搜索开头 `if (hnsw.entry_point == -1) return stats` 处理空图，直接返回空结果。

### 第四步：上层的贪心下降

`search_impl` 取 `nearest = entry_point`，`d_nearest = qdis(nearest)`，然后 `for (level = max_level; level >= 1; level--)` 每层调一次 `greedy_update_nearest_impl`。这个函数只做一件事：反复查看当前 `nearest` 在本层的邻居槽，用 `neighbor_range` 取 `[begin, end)`，每 4 个邻居一组调 `distances_batch_4` 批量算距离，遇到比 `d_nearest` 更近的就更新 `nearest` 与 `d_nearest`；一圈下来若 `nearest` 没变（`nearest == prev_nearest`），说明本层走到局部最优，返回统计。整个过程**只保留一个点**，没有候选堆、没有访问标记表——这也是上层便宜的原因。

### 第五步：为什么高层不做束搜索

高层贪心的合理性来自层数分布：越高层点越少、边越长，局部最优通常已经离查询很近，再往下传一个好入口就够了。若在高层也维护 `ef` 个候选，每层都要跑一遍完整束搜索，省下的搜索步数会被候选维护开销吃掉。HNSW 的设计把「找全局好入口」和「在入口附近精确搜」拆成两段：前者用单点贪心在稀疏图上跳跃，后者用多点束搜索在稠密图上精修。理解这个分工，就理解了为什么第 0 层只有第 0 层需要 `efSearch`。

### 第六步：落到第 0 层的束搜索

降到第 0 层后，`ef = max(efSearch, k)`，`MinimaxHeapT candidates(ef)` 构造候选堆并把上层传下来的 `nearest` 推进去。`search_from_candidates_fixVT` 是统一搜索体：先把初始候选按 `sel` 过滤后进结果集并 `vt.set` 标记；然后 `while (candidates.size() > 0)` 每次 `pop_min` 取出当前最近候选 `v0`，若 `do_dis_check` 为真且 `candidates.count_below(d0) >= efSearch` 就提前停；否则遍历 `v0` 的邻居，用 `vt.set` 去重（访问过就跳过不算距离），新点既进候选堆也在更近时进结果集。若 `do_dis_check` 为假，则用 `nstep > efSearch` 作为步数上限兜底。两种停止条件分别对应「质量已经够」与「预算已经用完」。

### 第七步：相似度与距离的统一

`HNSW` 支持两种比较语义，靠 `is_similarity` 切换。`C_distance = CMax<float, int64_t>` 表示「距离越小越近」，`C_similarity = CMin<float, int64_t>` 表示「分数越大越近」。`greedy_update_nearest_impl`、`search_impl`、`add_links_starting_from` 都是模板函数，编译期按比较器实例化；`C::cmp` 把「更近」统一成一个方向。`MinimaxHeapT` 的堆叠方向也随之翻转——距离模式用最大堆存结果（堆顶最远，便于淘汰）、相似度模式用最小堆。上层贪心与底层束搜索共享同一套比较器，所以一首 HNSW 索引既能跑 L2 也能跑内积，不需要两套图遍历代码。

### 第八步：比较器与堆的模板配合

`HNSW.h` 里 `NodeDistCloserT<C>` 与 `NodeDistFartherT<C>` 是两个适配器：前者让 `priority_queue` 把「最差元素」放堆顶（满了就弹掉），后者把「最好元素」放堆顶（先处理最近的）。注释写得很清楚——对 `CMax`（距离），最差是最大 d；对 `CMin`（相似度），最差是最小 d。`HC_for<C>` 把 64 位 id 的比较器映射成堆用的 32 位版本（`MinimaxHeapT` 用 `int32_t` id）。这套模板设计让同一段搜索代码在两种度量下都成立，代价是读代码时要在几种 `NodeDist*` 别名之间绕一圈——记住 `C_distance` 是默认、`C_similarity` 是可选，就不容易迷路。

### 第九步：批量距离计算的价值

`greedy_update_nearest_impl` 与 `search_from_candidates_fixVT` 都化了「四个邻居一组」的优化：先把 4 个邻居点号攒进 `buffered_ids` / `saved_j`，再一次性调 `distances_batch_4` 或 evaluator 的 `evaluate` 批量算距离。源码注释直说参考版在单测里、优化版才是生产路径。这种做法对 HNSW 尤其有效——图遍历是「算少量距离 + 大量指针跳转」的负载，批量距离能把计算指令攒在一起，减少函数调用与分支。读代码时别把参考版当生产路径，两者结果在 `test_hnsw.cpp` 里对照过。

### 第十步：访问标记表的作用域

`VisitedTable vt` 在一次搜索里全局共享，第 0 层用 `vt.set(v1)` 防止同一节点被多条路径重复扩展。上层贪心不用它——因为贪心只跟踪一个点，不会「重复访问」；到了第 0 层束搜索同时展开多个候选，邻居可能交叉，才需要位图去重。`vt.reserve(efSearch)` 预先按候选规模留容量，`vt.prefetch(v1)` 提前把邻居数据预取进缓存。访问标记是「一次搜索内有效」的临时状态，搜索结束就丢弃；它不写进 `HNSW` 结构，也不跨查询复用。

### 第十一步：从建图到查询的完整闭环

把前面串起来：`HNSW(int M)` 定下层概率与槽数 → `random_level()` 给每个点抽层数、`prepare_level_tab` 把它变成 `levels` / `offsets` / `neighbors` 的布局 → `hnsw_add_vertices_deterministic` 按层从高到低建边、定下 `entry_point` → 查询时 `search_impl` 从入口出发，在 `max_level` 到 1 层逐层贪心下降 → 第 0 层用 `MinimaxHeapT` + `search_from_candidates_fixVT` 做带 `ef` 候选的束搜索 → 结果交给 `ResultHandler` 收集 Top-K。`efSearch` 可在每次查询用 `SearchParametersHNSW` 覆盖，`efConstruction` 在建图期固化。整条路径没有近似向量压缩，精度损失只来自「图遍历没走遍全图」这一件事；这正是 HNSW 与 PQ/SQ 类索引的根本区别。

## 一次操作里数据怎么变

以 `M = 4`、`2*M = 8`、`max_level = 2`、三个点为例（点 0 在 2 层、点 1 在 1 层、点 2 在 0 层），看一次查询从第 2 层降到第 0 层发生了什么。

| 步 | 动作 | 当前 nearest | 候选堆 / 访问表 | 说明 |
|---|---|---|---|---|
| 0 | 空图检查 | `entry_point` | — | `entry_point != -1`，可查 |
| 1 | 第 2 层贪心 | 点 0 | 无候选堆 | 点 0 无更近邻居，不动 |
| 2 | 降到第 1 层 | 点 0 → 点 1 | 无候选堆 | 点 1 更近，换入口 |
| 3 | 降到第 0 层 | 点 1 | `candidates.push(nearest)` | 构造 `ef = max(efSearch, k)` 的堆 |
| 4 | 束搜索扩张 | 变量 | `count_below` / `vt.set` | 逐点扩展、去重、入堆 |
| 5 | 停止条件 | — | 结果集 | 质量达标或步数用尽 |

关键观察：**第 1、2 步只改一个整数 `nearest`，不碰候选堆和访问表**；只有第 3 步降到底层才一次性建堆。这就是「高层只做粗定位」在数据上的体现——上层搜索的代价是每层若干次邻居距离计算，没有堆操作的常数开销。`offsets` 在这五步里始终不变：图结构只读，搜索不修改任何邻居槽。

<figure class="wiki-viz" data-viz="faiss-hnsw-descent-trace" data-kind="trace-path" data-title="查询从顶层入口逐层下降到第零层的轨迹"></figure>

### 层数与槽数的对应关系

`M = 4` 时第 0 层 8 槽、其余层 4 槽。`cum_nneighbor_per_level = [0, 8, 12, 16]`。点 0 在 2 层，占 16 槽；点 1 在 1 层，占 12 槽；点 2 在 0 层，占 8 槽。`offsets = [0, 16, 28, 36]`。`neighbor_range(1, 0, ...)` 给出 `[16, 24)`，即点 1 在第 0 层的 8 个邻居槽——搜索到第 0 层从点 1 扩展时，读的就是这一段。空槽是 `-1`，`neighbor_range` 的调用方遇到它就停止遍历。

### 一次查询改了什么、没改什么

改的只有搜索期的临时状态：`nearest` / `d_nearest`（上层）、`candidates` 堆、`vt` 访问位图、`ResultHandler` 结果集。没改的是 `HNSW` 的全部持久字段：`levels`、`offsets`、`neighbors`、`entry_point`、`max_level` 全程只读。这个区分很重要——HNSW 查询是纯读操作，多线程查询同一份图不需要写锁；只有建图 `add` 才改邻居槽，而 faiss 的确定性建图用批次 + 反向边归并避免并发冲突。

### 入口点何时才会变

`entry_point` 在正常搜索中永不改变。它只在建图时更新：图为空时设为首个已连边点，或增量插入更高层点后延迟抬高。这意味着「起点固定」是 HNSW 的常态——不管查询在什么位置，都从同一个顶层点开始下降。有人担心这会不会导致某些区域起点太远，答案是高层长程边把距离摊平了：从最高层一小步就能跨过很远的区域，固定起点的代价被分层结构消化掉。

## 关键取舍

### 取舍一：贪心换上层速度，束搜索换底层精度

上层单点贪心让每层只花「若干次距离计算」，不建堆、不标记，代价是可能停在局部最优；但因为上层稀疏、边跨度大，局部最优通常已足够接近查询。底层保留 `ef` 个候选，确保最终结果质量。两段分工让总搜索步数远小于全图遍历，同时精度可控——这是 HNSW 能把近似检索做成「可调旋钮」的根本原因。

### 取舍二：扁平数组换紧凑存储，牺牲重编号灵活性

`offsets + neighbors` 让多层图压进一维数组，缓存友好、算术寻址；代价是给点重编号（删除压缩、ID 重映射）必须全量重建数组。`permute_entries` 就是为这事准备的：它把 `levels`、`offsets`、`neighbors`、`entry_point` 一次性重映射。faiss 选择「图是派生结构，可重建就不做增量删除」这条路，和主核把索引当派生结构的哲学一致。

### 取舍三：随机层数换长程边，固定种子换可复现

层数用 `random_level()` 按几何分布抽，高层天然稀疏且连通跨度大；`rng(12345)` 固定种子让同一批数据建出的图完全可复现，便于调试与对照。代价是所有索引同构——想要不同图结构得显式换种子。生产上这通常是好事：可复现的图更容易定位召回问题。

### 取舍四：第 0 层 2M 槽换 GPU 互操作

`keep_max_size_level0` 参数让第 0 层邻居数在剪枝后仍不少于 `2 * M`，注释明确指出这是为了让 `GpuIndexCagra::copyFrom(IndexHNSWCagra*)` 能工作。一个跨后端兼容需求反过来约束了核心剪枝逻辑——这是工程里常见的「下游依赖反向锁定上游」现象。

## 边界与常见误解

**误解一：以为所有层都用候选堆搜索。** 不是。`search_impl` 只在第 0 层构造 `MinimaxHeapT`；从 `max_level` 到 1 层调用的是 `greedy_update_nearest_impl`，只维护单个 `nearest`。高层是导航，底层才是搜索。

**误解二：以为 `levels` 里存的就是层号。** 不是。`prepare_level_tab` 压进的是 `pt_level + 1`（基准层 = 1），真实层号要减一。读 `levels[i] > level` 这类判断时记得减一才对得上第 0 层。

**误解三：以为同一个点的各层邻居是一样的。** 不是。每层各存一份独立邻居表，由 `cum_nneighbor_per_level` 分段。第 2 层的邻居不代表第 1 层也是邻居，高层稀疏、底层稠密是两回事。

**误解四：以为 `entry_point` 会随查询移动。** 不会。它在搜索中恒定，只在建图时（空图首个点、或更高层点插入后延迟）更新。固定起点靠高层长程边消化距离，不是每次查询重新选起点。

**误解五：以为 `efSearch` 改动要重建图。** 不用。`SearchParametersHNSW` 可在每次查询覆盖 `efSearch`，图结构一个字节不改。改 `efConstruction` 才需要重建，因为它影响建图期候选宽度。

**误解六：以为 `efSearch` 可以小于 k。** 不行。`search_impl` 里 `ef = max(efSearch, k)` 兜底，候选池至少装得下 k 条结果。把 `efSearch` 设得比 k 小不会更快，只会触发这个兜底。

**误解七：以为高层也用访问标记表去重。** 不。`VisitedTable` 只在第 0 层束搜索里用；上层贪心只跟踪一个点，不会重复扩展，不需要位图。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/HNSW.h` | `HNSW` / `SearchParametersHNSW` | 图字段布局与查询期参数覆盖 |
| `faiss/impl/HNSW.cpp` | `random_level` / `set_default_probas` | 随机层数与每层槽数生成 |
| `faiss/impl/HNSW.cpp` | `prepare_level_tab` / `neighbor_range` | 层级表与扁平数组寻址 |
| `faiss/impl/HNSW.cpp` | `greedy_update_nearest_impl` | 上层单点贪心下降 |
| `faiss/impl/HNSW.cpp` | `search_impl` / `search_from_candidates_fixVT` | 底层束搜索与停止条件 |
| `faiss/IndexHNSW.cpp` | `hnsw_add_vertices_deterministic` | 建图入口点与按层建边 |
| `faiss/impl/hnsw/MinimaxHeap.h` | `MinimaxHeapT` / `count_below` | 候选堆与提前停止判定 |

## 参考

- [faiss 官方仓库：HNSW.cpp 与 HNSW.h](https://github.com/facebookresearch/faiss)：`HNSW` 分层图结构、搜索与连边的实现出处。
- [HNSW 原始论文（Malkov & Yashunin）](https://arxiv.org/abs/1603.09320)：分层可导航小世界图的理论基础与层概率推导。
- [faiss Wiki：HNSW 与索引选择](https://github.com/facebookresearch/faiss/wiki)：`efConstruction` / `efSearch` 调参的工程背景。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）自带的 HNSW 实现（`engine/db/src/modalities/vector/hnsw.c`、`hnsw_search.c`、`vindex.c`）与 faiss 的 `HNSW` 在「多层近邻图怎么存、怎么走」上是直接对照。

**扁平数组对应定长记录。** faiss 用 `offsets + neighbors` 把多层图压进一维数组；主核 `vindex.h` 用定长记录 `[u32 id][u8 level][u16 cnt[]][u32 links[]]`，明确「定长才能放进定长槽页，寻址才是算术」。两者都放弃指针换缓存局部性；主核额外为页存储预留 id 与层级，faiss 则把层数拆进独立的 `levels` 数组。

**派生结构的持久化哲学一致。** 主核注释明确「索引是从数据重建的，插入路径上一条索引日志都不用写」，崩溃后 `reindex`；faiss 用 `write_index` 把整份图序列化，`read_index` 恢复，且 `permute_entries` 必须全量重映射。都把图当派生结构；主核的「不记日志、崩溃重建」策略在系统层面更明确。

**预算旋钮对应可观测性。** faiss 把 `efConstruction` / `efSearch` 显式暴露给调用方，却只在 verbose 时靠 `print_neighbor_stats` 打印统计；主核除了 `ef` 参数，还有 hnswlib 参考实现做召回/延迟对照基准。两库都把权衡交给使用者，但「图处于什么状态、这次搜索花了多少步」在主核有更系统的查询路径。

对 agent 工程，这一页给出四条可直接用的启示。其一，**图用扁平数组**：算术寻址比指针图更缓存友好，也更容易序列化。其二，**分层把「导航」与「搜索」分开**：粗定位用便宜的单点贪心，精搜索用贵的束搜索，别用一个算法干两件事。其三，**入口点要连好边再抬高**：增量插入时过早切换入口会让已有图变成孤儿。其四，**预算旋钮要能每次调用覆盖**：`efSearch` 通过 `SearchParametersHNSW` 传入，让同一份图在不同延迟预算下复用。
