---
project: faiss
feature: nsg-pipnn-graph
title: NSG 导航图与 PiPNN 路径图：两种可导航近邻图的建法与分工
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/NSG.h
    symbols: [NSG, Graph, enterpoint, search_L, use_visited_hashset, sync_prune, tree_grow, dfs, attach_unlinked]
  - path: faiss/impl/NSG.cpp
    symbols: [NSG, init_graph, link, sync_prune, add_reverse_links, tree_grow, dfs, attach_unlinked, search_on_graph, EMPTY_ID]
  - path: faiss/IndexNSG.cpp
    symbols: [IndexNSG, IndexNSGFlat, build_type, nndescent_L, search]
  - path: faiss/impl/PiPNN.h
    symbols: [PiPNN, robust_prune, medoid_and_validate, entry_point, next_copy, graph, search_L, R]
  - path: faiss/impl/PiPNN.cpp
    symbols: [PiPNN, build_with_chunk, fill_reservoirs, final_prune, robust_prune, beam_search, SearchBeam, effective_alpha, medoid_and_validate]
---

# NSG 导航图与 PiPNN 路径图：两种可导航近邻图的建法与分工

## 先讲个场景

你已经有了 NNDescent 建出的 K 近邻图，搜索时从一个随机入口进去，靠候选池逐跳逼近查询点。但只要数据分布稍微偏一点，你就会发现问题：K 近邻图里全是短边，每个节点只连着身边几个近邻，从入口走到查询点附近可能要跨过几十跳；更糟的是图可能不连通，有些点根本走不到。近邻关系好，不等于「导航」好用。

faiss 里为此准备了两条路线。NSG（Navigating Spreading-out Graph）在 K 近邻图之上做一次「导航剪枝」：对每个点，从搜索路径上收集到的候选里挑出既能代表近邻、又能把搜索路径拉短的远邻，连成出度固定为 R 的图，再用 `tree_grow` 补齐不连通的点。PiPNN（Packed Index Path Nearest Neighbor）走另一条路：先找 L2 medoid 当入口，用分区与蓄水池采样收集候选，再用 `robust_prune` 剪成出度 R 的图，并为重复向量建一条 `next_copy` 链，搜索时顺着这条链把同一个向量一次走完。

两条路都产出「可导航的近邻图」，但一个从已有 KNN 图剪出导航骨架，一个从分区与采样直接建出路径优先的图。这一页讲清两者各连什么边、怎么保证连通、以及同一张表里导航边与普通近邻边的差别。

## 一句话职责

NSG 把已有的 K 近邻图经 `sync_prune` 剪成出度 R 的导航图、用 `tree_grow` 保证全图可达；PiPNN 从 medoid 入口出发经蓄水池采样与 `robust_prune` 建出出度 R 的路径图、用 `next_copy` 串起重复向量——两者都生成可供束搜索的多跳近邻图，但边的挑选依据和连通性策略完全不同。

## 机制是什么

### 导航边与普通近邻边不是一回事

普通 K 近邻图的边按「距离近」来选：每个点连自己最近的 K 个点。这样的边保精度，但路径短——从 A 到远处的查询点附近，要一跳一跳蹭过去。导航边按「能不能缩短从入口到各点的路径」来选：它可以是较远的邻点，只要它位于从入口走向那片区域的途中。NSG 的 `sync_prune` 正是用这条判据替换 KNN 边的：`djk < p.distance` 时把候选 p 判为被遮挡（occlude），因为它已经被更近的 result[t]「挡住」——从任意入口到 p，走 result[t] 更近，p 这条边对导航没有贡献。

遮挡判据要读懂两层：它比较的是「候选到已选邻居的距离 `djk`」与「候选到当前点的距离 `p.distance`」，前者更小就说明当前点到候选的这条边是绕路的。于是留下来的邻居既包含很近的点（保精度），也包含那些「不被其他已选点挡住」的较远点（保导航）。这就是导航边与普通近邻边各管什么。

### NSG 的输入是别人的 KNN 图

`IndexNSG` 自己不建 K 近邻图，它接收外部传进来的 `knn_graph`。`IndexNSG::build(n, x, knn_graph, gk)` 里 `gk` 是 KNN 图的度、`nndescent_L = GK + 50` 用于初始化搜索路径。NSG 内核的 `build` 先 `init_graph` 算向量中心、随机选一个入口点，用 `search_on_graph<false>` 在 KNN 图上从该入口搜出一个真正的近邻点，把它设为 `enterpoint`。随后 `link` 并行处理每个点：在自己的 KNN 图上跑一次搜索收集 `pool`，`sync_prune` 把 pool 剪成自己的出边，最后 `add_reverse_links` 补反向边。

### NSG 的连通性修复

剪枝可能让图不连通。`tree_grow` 用 `dfs` 从 `enterpoint` 遍历当前图，数出已连通节点数 cnt；若 cnt < ntotal，就调 `attach_unlinked` 找一个未连通点，把它接到一个「度数小于 R」的最近点上，然后重新遍历，直到全连通。源码注释特别说明：原论文是把孤立点接到生成树里最近的点，但那样会抬高最大度数、图难维护；faiss 改成接到「度数小于 R 的最近点」，从而把所有节点的度数压在 R 以内。这是实现与原论文的实质差异。

### PiPNN 的入口是 medoid

PiPNN 的 `build_with_chunk` 先 `check_params`，再算 `medoid_and_validate`——它在校验所有向量有限且平方范数不超过 `FLT_MAX / 8` 的同时，返回离均值最近的点（并列时取最小 id）当 `entry_point`。对 METRIC_INNER_PRODUCT 还会传 norm 指针算出 `norm_cv`，若 `norm_cv > 0.05` 就进入 cosine 模式。入口点确定后走 `fill_reservoirs` 采样、`final_prune` 剪枝，最后 `link_copies` 建重复向量链。

### PiPNN 的采样与剪枝分工

`fill_reservoirs` 用分区（partition）把 leader 汇聚成叶、给每个点收集 `reservoir_size`（默认 64）个候选；`final_prune` 对每个点调 `robust_prune`，按 `(distance, id)` 顺序挑不超过 R 个邻居写进图，不足的位置补 -1。`robust_prune` 的筛选与 NSG 的遮挡判据同源（都是「别连被更近点挡住的边」），但 PiPNN 把它包装成可以按 `alpha` 调强度的独立函数——`effective_alpha` 在 alpha 为 0 时返回默认的 1.2，只支持 L2 与内积两种度量。

### 重复向量走链不走边

`PiPNN` 多一个 `next_copy` 数组：指向「下一个拥有相同编码的行」，没有则 -1。这些重复行的图行是空的，搜索时用 `visit` lambda 沿 `next_copy[c] > c` 递增的链把重复点一次性纳入结果，链断了或重复 id 越界就停。这样图里只存一份导航结构，重复向量靠链展开——`reset` 时 `graph` 与 `next_copy` 一起清空，`entry_point` 回到 -1。

<figure class="wiki-viz" data-viz="faiss-nsg-nav-edge" data-kind="graph-relate" data-title="NSG 导航边与普通近邻边的覆盖关系：哪些远邻被保留、哪些被遮挡剪掉"></figure>

## 数据结构长什么样

### NSG 的图是一张扁平邻接矩阵

`nsg::Graph<node_t>` 只有四个字段：`data`（扁平数组）、`K`（每点邻居数）、`N`（总点数）、`own_fields`（是否自己分配）。第 i 个点的第 j 个邻居是 `data[i * K + j]`，`get_neighbors` 遇到负数就提前返回有效个数——搜索时靠这个跳过 `-1` 填充。`NSG` 结构体持有 `final_graph`（`shared_ptr<nsg::Graph<int32_t>>`）、`enterpoint`、`R`、`L`、`C` 与查询期 `search_L = 16`。

| 字段 | 默认值 | 作用 |
|---|---|---|
| `R` | 构造参数，典型 32 | 每点出度上限 |
| `L` | 构造参数 | 建图期搜索路径长度 |
| `C` | 构造参数 | 建图期候选池大小 |
| `search_L` | 16 | 查询期束宽 |
| `enterpoint` | 由 init_graph 决定 | 全局入口点 |
| `final_graph` | 空 | 建成的导航图，扁平 N×R |
| `use_visited_hashset` | 空 | 是否强制哈希访问表 |

### NSG 的 `Node` 与 `Neighbor`

`sync_prune` 里的 `pool` 是 `std::vector<Node>`，`Node` 带 `id` 与 `distance`；`Neighbor` 带 `id`、`distance` 与 `flag`。两者分别服务「候选收集」与「图内搜索」。`search_on_graph` 用 `collect_fullset` 模板参数决定要不要把访问过的点收进 `fullset`——`link` 里传 `true` 以便 `sync_prune` 用，`init_graph` 找入口时传 `false`。`Graph<node_t>` 的模板参数因此很关键：建图期用 `Graph<idx_t>` 指向外部 KNN 图，产出期用 `Graph<Node>`（节点里带距离）或 `Graph<int32_t>`（只有 id）承载导航图，二者共用 `at(i, j)` 的扁平下标与 `get_neighbors` 的负数提前返回逻辑。

`search_on_graph` 的初始化也体现了这层结构：它先把入口点的邻居塞进 `init_ids` 并 `vt.set`，不够 pool_size 时用随机点补齐，逐个算距装入 `retset` 并排序；主循环里 `retset[k].flag` 为真才扩展，遍历邻居时 `vt.get` 去重、`vt.set` 标记，只有距离小于 `retset[pool_size - 1].distance` 才 `insert_into_pool`，并用 `updated_pos` 记录最早被替换的位置推进游标。整段与 HNSW 的束搜索同构，只是作用在单层图上。

### PiPNN 的图与链

`PiPNN` 的结果字段是 `graph`（`ntotal × R` 的 `int32_t`，-1 填充）与 `next_copy`（每行指向下一个同编码的行或 -1）。建图参数是 `R`（默认 64）、`leaf_k`（2）、`hash_bits`（12）、`reservoir_size`（64）、`c_max`（1024）、`c_min`（128）、`leader_cap`（1000）、`leader_fraction`（0.005）、`alpha`（0 表示用 1.2）、`fanout`（{10, 3}）、`seed`（1234）与查询期 `search_L`（64）。

| 字段 | 默认值 | 作用 |
|---|---|---|
| `R` | 64 | 每点最大出度 |
| `reservoir_size` | 64 | 每点蓄水池候选数 |
| `alpha` | 0（即 1.2） | `robust_prune` 的遮挡强度 |
| `next_copy` | 空 | 重复编码行的递增链 |
| `entry_point` | -1 | L2 medoid |
| `search_L` | 64 | 查询束宽 |

`check_params` 在建图前逐项守住这些参数：`R >= 1`、`1 <= leaf_k <= c_max`、`hash_bits` 在 1..16、`reservoir_size` 在 1..255、`R <= reservoir_size`、`fanout` 每个 ≥1、`c_min <= c_max`、`c_max <= kMaxCMax`、`leader_cap <= kMaxLeaderCap`、`leader_fraction` 在 0..1，以及 alpha 要么为 0 要么有限且 ≥1。这一长串校验说明 PiPNN 的参数不是自由填的整数——它们彼此有依赖（例如 R 不能超过蓄水池容量），错了就在建图入口抛异常，而不是建到一半才发现图放不下。

`graph` 的类型是 `MaybeOwnedVector<int32_t>`，这是它能被 mmap 或共享视图的关键：`build` 末尾用 `create_view` 把 `GraphOwner` 持有的数据发布成视图，`reset` 则必须整体替换成空 `MaybeOwnedVector` 而不能 `clear()`——源码注释明说 `clear()` 会在视图上触发断言。`next_copy` 同样如此。这组字段类型把「可共享、可释放、不可就地清空」的所有权语义写进了类型本身。

### 两种图与 KNN 图的关系

NSG 把 KNN 图当输入、当「候选来源」：`search_on_graph` 在 `knn_graph` 上跑，`sync_prune` 再把 knn_graph 里没被访问到的邻居补进 pool，最后剪成自己的 `graph`。PiPNN 不需要外部 KNN 图，`fill_reservoirs` 直接从分区与蓄水池里攒候选。两者都只存 id，距离在搜索时用 `DistanceComputer` 现算。

<figure class="wiki-viz" data-viz="faiss-graph-build-matrix" data-kind="matrix-grid" data-title="逐条插入、迭代更新、导航剪枝三种建图方式的对照矩阵"></figure>

## 怎么实现的

### 第一步：NSG 找入口点

`NSG::init_graph` 先把所有向量累加求中心 `center`，随机取一个点 `ep`，以中心为查询在 KNN 图上跑 `search_on_graph<false>`，把 `retset[0].id` 定为 `enterpoint`。这一步用「离中心最近的点」而不是随机点当入口，是从源头缩短平均路径长度。

### 第二步：`link` 并行剪出每点出边

`link` 在 OpenMP 并行区里为每个线程建一张 `VisitedTable` 与一个 `DistanceComputer`，逐点 reconstruct 出向量、设为查询，在 KNN 图上 `search_on_graph<true>` 收集 `pool`，调 `sync_prune` 写 `graph`，然后清空 pool 与 tmp、`vt->advance()`。`sync_prune` 先把 KNN 图里未被访问的邻居补进 pool，排序、跳过自己，再把第一个已选点压进 result；之后按 `start < C` 遍历候选，遇到 `djk < p.distance` 就 occlude 跳过，直到 result 攒满 R 个。最后不足 R 的位置写 `EMPTY_ID`（-1）。

### 第三步：补反向边

`add_reverse_links` 为每个点的每个出边检查反向：若目标点的对应位置为空或距离更远，就把当前点写进去，用一个 `std::vector<std::mutex>` 按目标点加锁保护并发写。这让图在「出边固定 R」之外还有可用的反向边，但反向边不改变出度上限——它写进的是目标点的空槽或更差槽。

### 第四步：`tree_grow` 保证可达

`dfs` 用显式栈从 root 遍历，`vt.get` 防止重复访问；对外返回的 cnt 是连通节点数。`tree_grow` 循环：若 cnt 已达 ntotal 就停，否则 `attach_unlinked` 找第一个未访问点，在二次搜索的 pool 里挑 `degrees[node] < R` 的最近点连接，找不到就随机挑一个满足度数的点，写进 `final_graph->at(node, degrees[node])` 并递增度数，随后 `vt2->advance()`。这样每轮至少接上一个孤立点，最终全图连通且每点度数不超过 R。

### 第五步：NSG 查询

`IndexNSG::search` 用 `L = max(nsg.search_L, k)`，`VisitedTable::create(ntotal, use_visited_hashset)`，逐查询 `nsg.search` 后 `vt->advance()`。`NSG::search` 内部同样用 `search_on_graph` 式的束搜索：初始化 pool、排序，从最近未扩展点取邻居，`vt.get` 去重、`vt.set` 标记，距离小于当前最差门槛才入池。相似度度量会先用 `NegativeDistanceComputer` 翻转成「小更好」，结束时再把距离符号翻回来。

### 第六步：PiPNN 建图

`build_with_chunk` 在 `check_params` 后算 medoid 并校验向量，接着 `Duplicates dup(storage)` 识别重复向量，`BuildState st(...)` 建状态，`fill_reservoirs(st, storage, dup, p, verbose)` 采样候选，`final_prune(st, storage, dup, alpha, p.R, cosine)` 按 robust 规则剪成 R 出度，`dup.link_copies(...)` 建 `next_copy`。最后用 `GraphOwner` + `MaybeOwnedVector::create_view` 发布图，设置 `entry_point`、`ntotal`——注释强调发布之后没有会抛异常的操作，保证强异常安全。

### 第七步：PiPNN 的束搜索

`PiPNN::search` 先 `maxheap_heapify`，`cap = min(max(L, k), ntotal)`，把 `qdis` 里可能的 `NegativeDistanceComputer` 剥到底层拿 codes 用于预取。`beam_search` 用 `SearchBeam`（按 `(dis, id)` 排序的定长数组 + cursor）维护束；从 entry_point 开始，`visit` 沿 `next_copy` 链把重复点喂进 Top-k 最大堆；扩展时预取下一个即将访问的邻居行，用 `vt.set` 去重、`distances_batch_4` 四个一批算距，最后 `maxheap_reorder` 整理结果并 `vt.advance()`。

### 第八步：两条路径的分工

NSG 要外部 KNN 图当输入，靠遮挡剪枝把短边换成导航边，靠 `tree_grow` 补连通；PiPNN 自己从分区采样建图，靠 medoid 入口与重复链优化路径。`IndexNSG` 的 `build_type` 字段（构造时用 storage 的版本里设为 1）与 `nndescent_L = GK + 50` 说明它可以借 NNDescent 的 KNN 图，但 NSG 的剪枝与补边是独立步骤。选择哪条取决于你手里有没有现成的 KNN 图、以及数据里重复向量多不多。

## 一次操作里数据怎么变

看 NSG 上一个四节点小图：`enterpoint = 0`，KNN 图里 0 连着 1、2、3。

| 步 | 动作 | 当前点的 result / 图状态 |
|---|---|---|
| 0 | `init_graph` 定入口 | `enterpoint=0`（离中心最近） |
| 1 | 对点 0 跑 `search_on_graph` | pool 收集到 1(0.3)、2(0.5)、3(0.9) |
| 2 | `sync_prune` 排序、收首点 | result=[1(0.3)]，start 指向 2 |
| 3 | 考察 2(0.5) | `d(1,2)=0.2 < 0.5` → occlude，跳过 |
| 4 | 考察 3(0.9) | `d(1,3)=1.1 > 0.9` → 不被挡，收进 result |
| 5 | 写图 | `graph[0] = [1, 3]`（3 是导航远邻） |
| 6 | `tree_grow` 检查连通 | 若某点不可达，`attach_unlinked` 接到度数<R 的最近点 |

第 3、4 步是导航边的关键：2 被 1 挡住所以不连，3 虽远却因为「从 1 过去不如直接来」被保留。结果图里同时有近邻 1（保精度）与远邻 3（保导航）。

| 变化项 | KNN 图（输入） | NSG 图（输出） |
|---|---|---|
| 点 0 的邻居 | 1、2、3（全按距离） | 1、3（遮挡剪枝后） |
| 出度 | K（构造参数） | ≤ R（不足补 -1） |
| 连通性 | 可能不连通 | `tree_grow` 保证可达 |
| 距离 | 不存 | 不存，搜索时现算 |

把五步再看细一点，能看清 `sync_prune` 的两个输入来源如何汇合。第一步的 `pool` 并不只来自 KNN 图上的搜索：`sync_prune` 开头还会遍历 `knn_graph.at(q, i)`，把那些「没被 search_on_graph 访问到」的 KNN 邻居补进 pool（`vt.get(id)` 为真就跳过，避免重复）。因此候选集是「搜索路径上收集的点」与「原始 KNN 邻居」的并集——前者保证导航相关，后者保证不漏掉真实近邻。两个来源互补，才让剪枝后的图既不丢精度又有短路径。

排序之后，第一个元素固定进入 result（跳过自己 `q` 的情况）。这一步不需要遮挡判断，因为没有任何已选点能挡住最近的那个。真正的判断从第二个元素开始，一直循环到 `start < C`（C 是候选池上限）或 result 攒满 R 个。每个被遮挡的候选都被跳过、不写进图；被保留的依次写进 `graph.at(q, i).id` 与 `.distance`，剩下的槽写 `EMPTY_ID`。写完之后 `add_reverse_links` 再独立走一遍，把当前点补进目标点的空槽——所以最终图的「出边」由 sync_prune 决定，「入边」由反向补边决定，两者不是同一条规则。

<figure class="wiki-viz" data-viz="faiss-graph-edge-diff" data-kind="state-diff" data-title="同规模数据下 KNN 图与导航图的边数与搜索跳数差异"></figure>

### PiPNN 的对应状态变化

PiPNN 的路径从 `entry_point` 开始：`visit` 把 medoid 喂进 Top-k 堆与束，扩展时沿图行走到邻居；若邻居是重复向量，`next_copy` 链会把同编码的后续行一并纳入，而这些重复行自身的图行是空的。搜索结束时 Top-k 堆里的重复点会被一次性收齐，避免把它们当成不同的远点反复走。

## 关键取舍

### 取舍一：导航远邻换路径长度

NSG 的遮挡判据刻意保留一些远邻，因为它们能缩短从入口到各点的路径。代价是这些边不保局部精度——单看「最近邻召回」不如纯 KNN 边。收益是搜索跳数显著下降，尤其在入口离查询点很远时。

### 取舍二：固定出度换可维护性

两种图都把出度固定在 R，NSG 甚至把 `attach_unlinked` 改成「接度数<R 的点」而不是原论文的最近点，就是为了让所有节点度数不超过 R。好处是索引体积可预测、并发更新不用处理超度点；坏处是孤立点可能接到一个稍远的点。

### 取舍三：外部 KNN 图换构建灵活性

NSG 需要外部 KNN 图，好处是可以复用任意方式建出的图、把「建近邻」与「建导航」解耦，坏处是多一道前置步骤。PiPNN 自建候选，少一道依赖，但引入分区、蓄水池、重复链一整套自己的参数。

### 取舍四：重复向量用链换图空间

PiPNN 把重复向量从图里摘出来，用 `next_copy` 递增链串起来。图只存一份结构，省空间；代价是搜索时要额外走链，且 `reset` 时必须同时清 `graph` 与 `next_copy`，否则视图悬空。

## 边界与常见误解

**误解一：以为 NSG 自己建 KNN 图。** 它接收外部 `knn_graph`，`build` 只做入口选择、剪枝与补边。`IndexNSG::build_type` 与 `nndescent_L = GK + 50` 说明它可以借 NNDescent 的图，但那不是 NSG 的一部分。

**误解二：以为导航边就是更近的边。** 相反，`sync_prune` 会保留一些被遮挡判据认为「有用」的远邻，同时剪掉被更近点挡住的候选。

**误解三：以为补边后度数会超过 R。** faiss 的实现刻意把孤立点接到「度数<R 的最近点」，与原论文接到最近生成树点不同，目的正是压住最大度数。

**误解四：以为 PiPNN 的 `alpha=0` 表示不用遮挡。** `effective_alpha` 在 alpha 为 0 时返回默认 1.2；它只支持 L2 与内积两种度量，其他度量会抛异常。

**误解五：以为 PiPNN 的重复行也有出边。** 它们的图行是空的，靠 `next_copy` 链在搜索时展开；链按 id 递增，遇到 -1 或越界就停。

**误解六：以为 NSG 与 PiPNN 用同一套入口策略。** NSG 的入口是在 KNN 图上搜出的离中心最近点，PiPNN 的入口是 `medoid_and_validate` 算出的 L2 medoid（并列取最小 id）。

**误解七：以为这两种图能增量插入。** 它们都是一次性建图：`IndexNSG` 的 `build` 接收整批 KNN 图，`PiPNN::build` 强异常安全地一次性发布结果，都不支持逐条追加。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/NSG.h` | `NSG` | 图结构、入度参数与建图/搜索接口 |
| `faiss/impl/NSG.cpp` | `init_graph` | 求中心、选入口点 |
| `faiss/impl/NSG.cpp` | `sync_prune` | 遮挡判据剪出出边 |
| `faiss/impl/NSG.cpp` | `add_reverse_links` | 补反向边，加锁保护 |
| `faiss/impl/NSG.cpp` | `tree_grow` / `attach_unlinked` | 连通性修复，度数上限 R |
| `faiss/impl/NSG.cpp` | `dfs` | 遍历连通分量计数 |
| `faiss/impl/PiPNN.h` | `PiPNN` | 建图参数、graph 与 next_copy |
| `faiss/impl/PiPNN.cpp` | `build_with_chunk` | medoid、采样、剪枝、发布的完整流程 |
| `faiss/impl/PiPNN.cpp` | `robust_prune` | 按遮挡规则挑 R 个邻居 |
| `faiss/impl/PiPNN.cpp` | `beam_search` | 带重复链的束搜索 |

## 参考

- [NSG 论文（Fu 等，VLDB 2019）](https://vldb.org/pvldb/vol12/p1027-fu.pdf)：导航扩展图与遮挡剪枝的原始定义。
- [PiPNN 论文（Rubel 等，KDD '26）](https://arxiv.org/abs/2602.21247)：PiPNN 的路径优先建图与重复处理。
- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`impl/NSG.cpp`、`impl/PiPNN.cpp` 与对应 `Index` 封装的实现出处。
- [HNSW 论文（Malkov & Yashunin）](https://arxiv.org/abs/1603.09320)：多层可导航图与本文两种单层导航图的结构对照。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）的向量索引层以 HNSW 为主，NSG 与 PiPNN 提供两种单层替代：不靠分层，而靠「挑边」把搜索路径压短。对 AI 工程有四条启示。

其一，**边的用途可以不同**：近邻边保精度、导航边保路径，把它们混为一类会让图质量评价失真。给 agent 设计图结构时，先分清每条边服务哪个目标。其二，**连通性是建图的硬约束**：NSG 用 `tree_grow` 循环补边，直到全图可达；任何依赖「从入口能走到」的算法都要把连通性验证当成门禁。其三，**重复数据要显式建模**：PiPNN 的 `next_copy` 链把重复向量从图中抽出，既省空间又让搜索一次收齐，这比在通用图里硬塞重复点干净得多。其四，**强异常安全的发布点值得复用**：PiPNN 把所有会抛异常的建图步骤放在发布之前，最后一次性设置结果字段；让状态变更集中在一处，是并发与失败恢复友好的设计。
