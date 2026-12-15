---
project: faiss
feature: ef-search-width
title: efConstruction 与 efSearch：建图宽度与查询宽度的两道预算旋钮
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/HNSW.h
    symbols: [SearchParametersHNSW, efSearch, efConstruction, HNSW, check_relative_distance, bounded_queue, prune_headroom]
  - path: faiss/impl/HNSW.cpp
    symbols: [extract_search_params, greedy_update_nearest_impl, search_impl, search_from_candidates_fixVT, search_neighbors_to_add_fixVT, shrink_neighbor_list_inner, prepare_level_tab]
  - path: faiss/IndexHNSW.cpp
    symbols: [hnsw_add_vertices_deterministic, hnsw_search, IndexHNSW, search]
  - path: faiss/impl/hnsw/MinimaxHeap.h
    symbols: [MinimaxHeapT, pop_min, count_below]
---

# efConstruction 与 efSearch：建图宽度与查询宽度的两道预算旋钮

## 先讲个场景

同一份 HNSW 索引上线后，运维说「召回不够」，你第一反应可能是重建索引。但 faiss 里有个更便宜的旋钮：`efSearch`——不改一个字节的图，只在查询时传一个更大的搜索宽度，召回就上来了，代价是延迟变长。反过来，如果你在建库阶段就发现无论怎么调 `efSearch` 召回都上不去，问题多半出在图本身：建图时候选搜得太窄，邻居连得不好，这时候要动的是另一个旋钮 `efConstruction`，而且必须重建索引才能生效。

这两个参数名字只差一个词，却管的是两个完全不同的阶段：`efConstruction` 作用于建图，决定每条新向量插入时搜多少候选来挑邻居，建完就固化进图的结构；`efSearch` 作用于查询，决定第 0 层束搜索保留多少候选，每次查询都能覆盖。把它们混为一谈是 HNSW 调参最常见的错误——改错了要么白等重建，要么白付延迟。这一页讲清两件事：每个旋钮到底卡在哪段循环上、以及改哪一个才能补上哪一类误差。

<figure class="wiki-viz" data-viz="faiss-ef-param-grid" data-kind="matrix-grid" data-title="efConstruction 与 efSearch 分别作用于建图与查询的对照格"></figure>

## 一句话职责

`efConstruction` 在建图期限定每条新向量的候选邻居宽度、固化图的质量；`efSearch` 在查询期限定第 0 层候选堆宽度并通过 `SearchParametersHNSW` 每次覆盖——前者越大图越好但建得越慢，后者越大召回越高但查得越慢。

## 机制是什么

### 两个旋钮，两段循环

HNSW 的读写是对称的两段流程，各有一个宽度参数。建图时，`hnsw_add_vertices_deterministic` 为每条新点调 `compute_forward_links_deterministic`，后者在每一层调 `search_neighbors_to_add_fixVT` 搜候选；这个搜索用 `results.size() < efConstruction || C::cmp(results.top().d, dis)` 决定候选能不能进结果队列，超过上限就 `pop`。所以 `efConstruction` 控制的是「建图时每条新点看到的候选规模」——它越大，挑邻居时视野越广，剪枝前的选择越优。

查询时，`search_impl` 从 `entry_point` 出发，在高层单点贪心下降，到第 0 层才构造 `MinimaxHeapT candidates(ef)`，其中 `ef = max(efSearch, k)`。`search_from_candidates_fixVT` 在循环里维护这个候选堆，并在 `do_dis_check` 时用 `candidates.count_below(d0) >= efSearch` 提前停。所以 `efSearch` 控制的是「查询时同时推进多少条搜索路径」——它越大，被探索的分支越多，越不容易漏掉真正的最近邻。

### 固化与可覆盖的分界

两个参数最本质的区别是生效时机。`efConstruction` 是 `HNSW` 结构体的字段，只在建图时被读，改它必须重建索引；它的效果已经「焊」进 `neighbors` 数组里——每条点的邻居是谁，建完就定了。`efSearch` 虽然也是 `HNSW` 的字段（默认 16），但 `extract_search_params` 会在每次搜索前检查是否传入了 `SearchParametersHNSW`，若有就用它的 `efSearch` 覆盖。这意味着同一份图可以在一次请求里用 `efSearch=32`、下一次用 `64`，图本身不动。

`SearchParametersHNSW` 一共三个字段：`efSearch`、`check_relative_distance`、`bounded_queue`。后两个分别控制提前停止判定和是否使用有界队列。它们都是查询期参数，与 `efConstruction` 的建图期语义形成清晰分界：一个改结构，一个改搜索努力量。

### 两个 16 与 40 的默认值

`HNSW.h` 里 `efConstruction = 40`、`efSearch = 16`。`efSearch` 的默认值在两处出现：`HNSW` 结构体字段与 `SearchParametersHNSW` 字段都是 16，保持一致。这两个默认数是工程折中——40 的建图宽度在多数数据集上已能连出像样的图，16 的查询宽度在召回与延迟之间取中间值。它们不是理论最优，只是「开箱能用」的起点；真正上线前要靠 recall/latency 曲线定。

需要留意 `efSearch` 会被 `max(efSearch, k)` 兜底：请求返回 k 条结果时，候选堆至少要装得下 k 个点。所以把 `efSearch` 设得比 k 小不会更快，只会触发这个兜底，实际宽度还是 k。

## 数据结构长什么样

### 两个参数在结构体里的位置

`HNSW.h` 的 `HNSW` 结构体里，`efConstruction` 和 `efSearch` 是两个相邻的 `int` 字段，旁边是 `check_relative_distance`、`search_bounded_queue`、`prune_headroom` 等开关。这些字段的尺寸与顺序是 C++ 结构体布局的细节，读者真正要记住的是它们的角色分组：`efConstruction` 与 `prune_headroom` 属于建图配置，`efSearch` 与 `check_relative_distance` / `bounded_queue` 属于查询配置。

| 字段 | 默认值 | 生效阶段 | 作用 |
|---|---|---|---|
| `efConstruction` | 40 | 建图 | 新点插入时候选队列的宽度上限 |
| `efSearch` | 16 | 查询 | 第 0 层候选堆宽度，可被 `SearchParametersHNSW` 覆盖 |
| `check_relative_distance` | true | 查询 | 是否用 `count_below` 提前停止 |
| `bounded_queue` | true | 查询 | 是否启用有界候选队列 |
| `prune_headroom` | 0.2 | 建图 | 剪枝留白比例，间接影响建图宽度 |

### 候选堆的形态

两个参数最终都落到同一种容器：`std::priority_queue<NodeDistCloserT<C>>`（建图）或 `MinimaxHeapT`（查询）。建图侧的候选队列 top 是「当前最差的候选」，满了就弹掉最差的；查询侧的 `MinimaxHeapT` 用 `pop_min` 取最近的候选扩展，用 `count_below` 数「比当前点更近的候选有几个」。两者虽然容器不同，但都体现同一个模式：**用一个固定容量的池子保留当前最优的一批点，容量就是 ef 值**。

`MinimaxHeapT` 在距离模式（CMax）下底层是最大堆，堆顶是最远的结果，便于淘汰；相似度模式（CMin）下方向翻转。`push` 把 NaN 距离当作中性值处理，`count_below(thresh)` 统一两种比较语义。理解这层封装，就明白为什么 `efSearch` 一个整数能同时驱动 L2 与内积两种度量的搜索。

`MinimaxHeapT` 的内部字段也印证了「ef 就是容量」这件事：构造时 `n = n_in` 定下堆的最大容量，`ids` 与 `dis` 两个 vector 一次性分配 `n` 个槽位；`k` 是当前堆里实际元素数，`nvalid` 记录有效条目（NaN 或已淘汰的会被剔除）。`push` 在 `k == n` 时先看新值是否严格优于堆顶 `dis[0]`，不优就直接 `return`，优则 `heap_pop` 弹掉最差、`heap_push` 压入新值——这就是「堆满了只换更近的」那句判断的真正实现。`pop_min` 由运行时按 NONE/AVX2/AVX512 分派，取出的永远是「按 HC 最好」的元素（距离模式最近、相似度模式最相似）。`max()` 返回 `dis[0]` 即最差门槛，`size()` 返回 `nvalid`。`clear()` 只重置 `k` 与 `nvalid`、不重新分配内存，让同一份堆能跨查询复用——这也是 efSearch 增大不增加常驻内存、只增加每次查询运算量的原因：分配一次 `n` 个槽，之后反复使用。

### 两道宽度与两道上限的嵌套

理解两个 ef 参数，还要分清它们与 M 的关系。建图时 `search_neighbors_to_add_fixVT` 用 efConstruction 决定「剪之前能看多少候选」，随后 `shrink_neighbor_list_inner` 用 `M = nb_neighbors(level)` 把候选剪到「最终留多少邻居」——所以 efConstruction 和 M 是嵌套的两道宽度，前者 ≥ 后者才有挑选余地。查询时 efSearch 决定候选堆容量，而 k 是最终结果数；`ef = max(efSearch, k)` 保证候选堆至少和结果集一样大。把两组对照起来看：建图是「efConstruction 选 → M 收敛」，查询是「efSearch 撑 → k 收敛」。ef 值越大，收敛前的选择面越宽，这就是两个旋钮共同的物理意义。

### 覆盖链条上的三个来源

一次查询的 `efSearch` 可能来自三处，优先级从低到高：`HNSW::efSearch` 字段（默认 16）→ `SearchParametersHNSW::efSearch`（每次调用传入）→ `max(efSearch, k)` 的兜底。`extract_search_params` 负责前两级覆盖：`do_dis_check = hnsw.check_relative_distance; efSearch = hnsw.efSearch;`，若 `dynamic_cast<SearchParametersHNSW*>(params)` 成功就改用参数值。`search_impl` 再做最后一级兜底。这条链条说明「宣传的 efSearch=16」未必是实际宽度——结果集要求 k 条时会抬高它。

<figure class="wiki-viz" data-viz="faiss-ef-candidate-state" data-kind="collection-state" data-title="efSearch 大小决定动态候选列表的长度状态"></figure>

## 怎么实现的

### 第一步：建图期 efConstruction 怎么生效

`hnsw_add_vertices_deterministic` 从最高层桶开始处理新点，每条新点由于 `compute_forward_links_deterministic` 走到 `compute_forward_links_impl`。在新点所在的每层，它调 `search_neighbors_to_add_dispatch`，最终落到 `search_neighbors_to_add_fixVT`。这个函数把入口点先放进 `results` 和 `candidates`，然后循环 `while (!candidates.empty())`：弹出最近节点、遍历邻居、`vt.set` 去重、算距离，再按 `results.size() < efConstruction || C::cmp(results.top().d, dis)` 决定是否入队，超过 efConstruction 就 `pop`。**efConstruction 就是这段循环里结果队列的上限**——它决定一条新插入能「看多远」来挑邻居。

### 第二步：efConstruction 固化进图

搜出的候选交给 `shrink_neighbor_list_inner` 按多样性判据剪到 `M = nb_neighbors(level)`，然后写进新点的邻居槽。注意这里有两道宽度：efConstruction 是「剪之前看多少候选」，M 是「剪之后留多少邻居」。两者独立——efConstruction 大只是候选池大，最终邻居数仍受 M 限制。所以调大 efConstruction 不会让图变稠，只会让同样的 M 个邻居挑得更准。这个效果在建完图后固化，改它必须重建。

### 第三步：查询期 efSearch 怎么生效

`IndexHNSW::search` 把请求转给 `hnsw_search`，后者按包大小分块调用 `HNSW::search`。`search_impl` 先在高层做单点贪心下降（这段与 efSearch 无关），到第 0 层才算 `ef = max(cur_efSearch, k)` 并构造 `MinimaxHeapT candidates(ef)`。`cur_efSearch` 来自 `extract_search_params` 的覆盖链条。候选堆先压入上层传下来的 `nearest`，再进入 `search_from_candidates_fixVT` 的扩展循环。**efSearch 就是这段循环里候选堆的容量**——它决定查询同时推进多少条路径。

### 第四步：提前停止与 efSearch 的关系

`search_from_candidates_fixVT` 每轮 `pop_min` 取出最近候选 `d0`；若 `do_dis_check` 为真且 `candidates.count_below(d0) >= efSearch`，循环直接 break。这个判据的直觉是「已经有 efSearch 个比当前候选更近的点在池子里，继续扩展也不太可能翻盘」。所以 efSearch 同时决定两件事：候选堆能装多少、以及提前停止的门槛有多高。调大 efSearch 会让搜索走更多步、算更多距离——这就是延迟随 efSearch 上升的直接原因。

### 第五步：关闭提前停止时的兜底

若 `check_relative_distance` 为 false（或 `SearchParametersHNSW` 里覆盖成 false），提前停止判据被跳过，循环改用 `nstep > efSearch` 作为步数上限。此时 efSearch 变成「最多扩展多少步」的预算。两条路径都把 efSearch 当作努力量的度量，只是口径不同：一个看候选质量，一个看步数。默认 `check_relative_distance = true` 走质量口径，通常更高效。

### 第六步：带宽度的比较器一致性

建图的 `search_neighbors_to_add_fixVT` 与查询的 `search_from_candidates_fixVT` 都按 `is_similarity` 分派到 `C_distance` / `C_similarity` 模板实例。efConstruction 与 efSearch 只是容量整数，不改变比较方向——无论 L2 还是内积，两个旋钮的含义一致。这也是 faiss 能用同一套参数文档覆盖多种度量的原因：参数控制「看多少」，比较器控制「什么叫更好」，两者正交。

### 第七步：两条路径的对照

把两段放一起看：建图是「搜候选（efConstruction 宽）→ 多样性剪枝到 M → 写邻居槽」，查询是「候选堆（efSearch 宽）→ 逐层扩展 → 结果集收 Top-K」。efConstruction 影响图的先验质量，efSearch 影响给定图上的搜索彻底程度。一个常见的诊断方法：固定 efSearch 很大（比如 512），若召回仍不理想，说明图的先验质量差，要调 efConstruction 重建；若召回随 efSearch 上升很快饱和，说明图已经够好，只需选一个性价比高的 efSearch。

### 第八步：从参数到代价的完整链条

 efConstruction 增大 → 每条新点建图时多算距离、候选池更大 → 建图时间上升、图质量提高（固化）；efSearch 增大 → 第 0 层候选堆更大、提前停止门槛更高 → 查询距离计算次数上升、召回提高（每次查询）。两条链条互不干扰：改 efSearch 不影响索引大小与建图时间，改 efConstruction 不影响单次查询的参数覆盖能力。理解这个正交性，才能把「召回不够」正确归因到两段中的一段。

## 一次操作里数据怎么变

以一份建好的图、`efSearch = 16`、`k = 10` 的一次查询为例，看候选堆状态怎么被 efSearch 塑造。

| 步 | 动作 | 候选堆大小 | 触发条件 | 说明 |
|---|---|---|---|---|
| 0 | 读参数 | 0 | `extract_search_params` | 取 `HNSW::efSearch` 或被 `SearchParametersHNSW` 覆盖 |
| 1 | 兜底 k | 0 | `ef = max(efSearch, k)` | k=10 < 16，ef 仍为 16 |
| 2 | 压入入口 | 1 | `candidates.push(nearest)` | 上层贪心传下来的最近点 |
| 3 | 扩展邻居 | ≤16 | `add_to_heap` | 每轮弹最近点、邻居入堆，满时淘汰最差 |
| 4 | 提前停止 | ≤16 | `count_below(d0) >= 16` | 池里已有 16 个更近点就停 |
| 5 | 收结果 | — | `ResultHandler` | 按度量方向收 Top-10 |

若把 `efSearch` 改成 64，第 1 步 ef 变成 64，第 3 步候选堆能装更多点，第 4 步停止门槛抬高，查询会多走若干轮、多算若干距离——图与索引文件完全不变。

### 候选堆内部的逐步变化

把第 2–4 步再放大一层：候选堆用 `ids` + `dis` 两个定长数组实现，压入入口点时 `k = 1`、`nvalid = 1`；每轮 `pop_min` 取走 `dis` 中最小的那个（距离模式），再从它的邻居里挑没被 `vt.set` 标记过的新点压入。堆未满时每个新点直接 `heap_push` 进去、`k` 加一；一旦 `k == n`（n 就是 efSearch），`push` 会比较新点与堆顶 `dis[0]`：若新点不比最差的堆顶更近，直接丢弃；否则 `heap_pop` 弹掉堆顶、`heap_push` 换进新点，堆的容量始终卡在 efSearch。于是「候选列表有多长」这个看似抽象的问题，落到实现上就是 `k <= n` 这个恒成立的约束——`n` 由 efSearch 定，`k` 随搜索推进增长到 n 为止。

### 停止条件在候选堆上的读数

第 4 步的 `count_below(d0)` 直接扫描候选堆的 `dis` 数组：对距离模式逐个判断 `dis[i] < d0`，数出「比当前取出的最近点还近」的条目个数。当这个数达到 efSearch，说明堆里塞满了比 d0 更近的备选，继续从 d0 向外扩展的边际收益很低，循环就停。这里 efSearch 再次同时扮演两个角色：它先是堆的容量 n，又是停止阈值——同一个整数既决定「能装多少」又决定「装到什么程度算够」，这正是调大 efSearch 会同时延长搜索路径、抬高停止门槛的原因。若关闭 `check_relative_distance`，这条按候选质量的判定被跳过，改由 `nstep > efSearch` 的步数上限兜底，此时 efSearch 变成「最多扩展多少轮」的计数器。

<figure class="wiki-viz" data-viz="faiss-ef-recall-curve" data-kind="curve-plot" data-title="efSearch 增加时召回趋平而查询耗时上升的曲线"></figure>

### 改 efSearch 前后什么变了

变的是查询期的临时状态：候选堆的容量、`count_below` 的门槛、最终算的距离次数、延迟。不变的是 `HNSW` 的全部持久字段与 `neighbors` 数组——这正是「同一份图不同预算」的含义。改 efConstruction 则相反：它改变建图期候选队列容量，最终改变邻居表内容，必须重建索引。

### 一个诊断流程

先固定 `efSearch` 为较大值跑 recall，若已达标，说明图够好，只需往下找满足召回的最小 efSearch（性价比点）；若不达标，说明图质量不足，调大 efConstruction 重建，再重跑上面的步骤。这个流程把两个旋钮的责任分得清清楚楚：efSearch 管「搜索努力量」，efConstruction 管「图的先验质量」。

## 关键取舍

### 取舍一：efSearch 的召回换延迟

efSearch 每翻一倍，距离计算次数大致也翻倍，召回却在高位趋平。拐点之后每多一个百分点的召回要付出 disproportionate 的延迟。曲线图要帮读者找到「召回够用」的最小 efSearch，而不是默认越大越好。

### 取舍二：efConstruction 的图质量换建图时间

调大 efConstruction 让每条新点挑邻居时看得更广，图质量提高，但建图时间是全库级别的放大。这个代价只在建库时付一次，适合「写少读多」的场景；频繁重建的索引则要权衡。

### 取舍三：可覆盖性换确定性

efSearch 能被每次查询覆盖，灵活但意味着同一份索引的表现依赖调用方传参——不传就用默认 16，可能召回不足。efConstruction 固化在图里，不可覆盖但结果稳定。两种设计各有场景：在线服务用可覆盖的 efSearch 做弹性调参，离线基准用固定的 efConstruction 保证可比性。

## 边界与常见误解

**误解一：以为改 efSearch 要重建索引。** 不用。`efSearch` 只影响查询，通过 `SearchParametersHNSW` 每次覆盖即可，图一个字节不改。

**误解二：以为改 efConstruction 能即时生效。** 不能。它只在建图期被读，效果固化进邻居表，必须重建索引。

**误解三：以为 efSearch 可以小于 k。** 不行。`search_impl` 用 `max(efSearch, k)` 兜底，候选堆至少装得下 k 条结果。

**误解四：以为 efSearch 越大越划算。** 不是。召回在高位趋平，延迟近似线性上涨；拐点后边际收益很低，要找满足目标召回的最小值。

**误解五：以为 efConstruction 越大图越稠。** 不是。最终邻居数由 `M = nb_neighbors(level)` 决定，efConstruction 只决定剪枝前看多少候选，不改变每条点的邻居数上限。

**误解六：以为召回上不去就调 efSearch。** 不一定。把 efSearch 调到很大仍不达标，说明图的先验质量差，应调 efConstruction 重建。

**误解七：以为两个 ef 参数与其他参数强耦合。** 不。`efSearch` 与比较器正交——L2 和内积用同一套宽度语义；`efConstruction` 与 `prune_headroom` 都在建图侧但作用不同，一个是候选视野，一个是剪枝留白。

**误解八：以为 efSearch 越大越占索引内存。** 不。`MinimaxHeapT` 的 `ids`/`dis` 按 `ef` 分配，但它是搜索期的临时堆，用完 `clear()` 复用，不写进 `HNSW` 结构。真正决定索引体积的是图的 `neighbors` 数组与向量存储，与 efSearch 无关——调大它只增加单次查询的算距离次数，不增加常驻内存。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/HNSW.h` | `SearchParametersHNSW` | 查询期覆盖 efSearch / check_relative_distance / bounded_queue |
| `faiss/impl/HNSW.cpp` | `search_neighbors_to_add_fixVT` | 建图候选用 efConstruction 作队列上限 |
| `faiss/impl/HNSW.cpp` | `extract_search_params` | efSearch 的三级覆盖链条 |
| `faiss/impl/HNSW.cpp` | `search_impl` | `ef = max(efSearch, k)` 兜底与候选堆构造 |
| `faiss/impl/HNSW.cpp` | `search_from_candidates_fixVT` | 候选堆扩展与 count_below 提前停止 |
| `faiss/impl/hnsw/MinimaxHeap.h` | `MinimaxHeapT` | 有界候选堆与 pop_min / count_below |

## 参考

- [faiss 官方仓库：HNSW.cpp 与 HNSW.h](https://github.com/facebookresearch/faiss)：两个 ef 参数的实现与默认值出处。
- [HNSW 原始论文（Malkov & Yashunin）](https://arxiv.org/abs/1603.09320)：efConstruction 与 efSearch 的提出与实验曲线。
- [faiss Wiki：HNSW 参数调优](https://github.com/facebookresearch/faiss/wiki)：召回/延迟权衡的工程调参经验。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）的 `hnsw_am.h` 也暴露 `ef` 参数，并用 `vec_bench` 与 hnswlib 参考实现做召回/延迟对照。faiss 把 ef 拆成建图与查询两个，粒度更细；主核的 `ef` 作用在查询侧，建图质量由其他构建参数决定。

**两道预算对应两类可观测性。** efConstruction 是「建库花多少」，efSearch 是「每次查询花多少」；主核用 `EXPLAIN ANALYZE` 报告实际耗时与行数，把「花了多少」做成查询路径的系统视图。faiss 的 `HNSWStats`（`ndis` / `nhops`）也记录距离计算次数与跳数，但要调用方主动读取——可观测性需要额外接线。

**参数正交对应职责分离。** efSearch 可在每次查询覆盖、与度量无关；这种「结构参数固定、努力量参数弹性」的设计值得 agent 系统借鉴：把「一次性构建决策」与「每次请求的资源预算」分开暴露，才能在线上灵活调优而不重建。

对 AI 工程，这一页给出四条启示。其一，**区分固化参数与弹性参数**：改结构要重建，改努力量可即时覆盖，别混在一起。其二，**预算参数要有兜底**：`max(efSearch, k)` 防止参数设得过小导致结果凑不齐。其三，**用曲线找拐点**：召回趋平后就别再加预算，把性价比点交给数据决定。其四，**先诊断再调参**：召回不足先判断是图质量还是搜索努力量的问题，再决定动哪个旋钮。
