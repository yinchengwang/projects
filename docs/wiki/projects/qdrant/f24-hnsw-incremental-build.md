---
project: qdrant
feature: hnsw-incremental-build
title: HNSW 建图：增量插入与邻居剪枝
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/index/hnsw_index/graph_layers_builder.rs
    symbols: [GraphLayersBuilder, link_new_point, link_new_point_on_level, link_with_heuristic, link_without_heuristic, get_random_layer]
  - path: lib/segment/src/index/hnsw_index/links_container.rs
    symbols: [LinksContainer, is_redundant, fill_from_sorted_with_heuristic, connect_with_heuristic, connect]
  - path: lib/segment/src/index/hnsw_index/entry_points.rs
    symbols: [EntryPoints, new_point, get_entry_point]
  - path: lib/segment/src/index/hnsw_index/mod.rs
    symbols: [HnswM, level_m]
  - path: lib/segment/src/index/hnsw_index/graph_layers.rs
    symbols: [search_on_level, search_entry]
---

# HNSW 建图：增量插入与邻居剪枝

## 先讲个场景

你往一个已经有几十万向量的集合里再插入一个点。索引不能推倒重来——那样每次写入都要重建整张图，线上根本受不了。qdrant 的做法是逐点增量建图：给新点抽一个随机层数，从入口点贪心走到它这一层，借用查询用的那套束搜索找出一批离它最近的邻居，然后按"多样性"剪枝挑出不超过上限的少数几个连上，最后让被连的每个点反向也连回新点。整个过程只碰新点附近的一小片邻域，与集合总规模几乎无关。

这里有两个反直觉的地方值得提前点破。第一，"找邻居"这一步复用的正是查询时的 `search_on_level`，只不过宽度换成建图参数 `ef_construct`——建图本质上是在每个新点上跑一次查询。第二，邻居不是简单取最近的 m 个，而是用"不比基点更近"的启发式把挤在同一方向的点剔掉，保留来自不同方向的点。这一页讲 `GraphLayersBuilder` 怎么把一次插入拆成"找候选—剪边—双向连边"三步，以及超连通上限时按什么规则淘汰边，让你理解建图为什么是逐点增量而不是一次成型。

## 一句话职责

`GraphLayersBuilder` 是 HNSW 图的可写构建态：它给每个新点抽随机层数、用 `search_on_level` 在每层找候选、借 `LinksContainer` 的启发式按多样性剪枝到 `level_m` 个邻居、同步补反向边，并用 `ready_list` 标记就绪，最后可转换成只读的 `GraphLayers`。

## 机制是什么

### 建图态与只读态的分离

`GraphLayersBuilder` 的注释说得很直白："Same as `GraphLayers`, but allows to build in parallel, convertible to `GraphLayers`"。它和只读的 `GraphLayers` 持有同样的核心部件——`hnsw_m`、`links_layers`、`entry_points`、`visited_pool`——但把链接层换成 `Vec<LockedLayersContainer>`，即每个点的每层链接都包在 `RwLock` 里，允许多个线程并行插入不同点。另外多出 `max_level`、`level_factor`、`use_heuristic` 三个建图参数和一个 `ready_list` 位图。建完后 `into_graph_layers` 把链接序列化落盘、重新以 mmap 加载，转换成只读的 `GraphLayers`。这个分离让"写"和"读"用两套数据结构，各自为自己那半场景优化。

### 一次插入分三步

`link_new_point` 是一次插入的总入口，它把工作分成清晰的三段。第一段找入口：从 `entry_points` 里挑一个可用的最高层入口点，如果它比新点层高，就先用 `search_entry` 贪心下降到新点的层，得到一个同层起点。第二段找候选并剪枝：从新点的层数往下逐层调用 `link_new_point_on_level`，每层用 `search_on_level`（宽度 `ef_construct`）找出最近的一批点，再剪枝。第三段连边：把选中的邻居写进新点的链接表，同时给每个邻居补一条反向边。最后把新点在 `ready_list` 里标记为已就绪，并交给 `entry_points.new_point` 看要不要更新入口点。三段里每段只动一小片数据，这是增量建图能做到局部化的原因。

<figure class="wiki-viz" data-viz="qdrant-hnsw-build-insert-steps" data-kind="step-machine" data-title="单点插入从抽层、找候选、剪枝到双向连边的建图推进"></figure>

### 层数由几何分布决定

`get_random_layer` 从一个均匀分布抽样本，交给 `level_from_sample` 算出层数：`(-ln(sample) * level_factor).floor()`，其中 `level_factor = 1 / ln(m)`。这保证 `P(level >= l) = m^-l`——每 m 个点才有一个进入第 1 层。注释特意解释了为什么用 `floor` 而不是四舍五入：舍入会得到 `m^-(l-0.5)`，在 m=16 时把第 1 层的点数放大四倍，白白撑大上层却对搜索没有好处。另一个细节是 `sample` 被 `max(f64::MIN_POSITIVE)` 夹住：均匀分布可能抽到恰好 0.0，`ln(0) = -inf` 会让层数饱和到 `usize::MAX`，进而让 `set_levels` 无界分配——这是个真实的越界防护，测试 `get_random_layer_handles_zero_sample` 专门守着它。

### 候选池是查询束搜索的产物

`link_new_point_on_level` 不自己实现找邻居，而是调用 `GraphLayersBase::search_on_level`，以 `[level_entry]` 为起点、宽度 `ef_construct` 跑一遍标准束搜索。也就是说，建图时的"候选集"和查询时的候选集是同一个东西——`SearchContext` 的 `nearest` 优先队列加 `candidates` 二叉堆。选出来的 `nearest` 既作为这一层的剪枝输入，又用 `iter_unsorted().max()` 取最近的一个作为下一层的 `level_entry`。建图复用了查询的全部逻辑，好处是两边行为一致：图上的边连接的正是"查询时会被找到"的点。

### 邻居剪枝用"不比基点更近"启发式

如果直接取最近的 m 个，可能出现多个邻居都挤在同一方向——它们彼此很近，提供的导航信息重复。qdrant 用 `LinksContainer::fill_from_sorted_with_heuristic` 按分数从近到远遍历候选，对每个候选调用 `is_redundant`：如果已经选中的某个邻居离这个候选比"候选离基点"还近，就跳过它。直觉是：既然从已选邻居能更快地走到这个候选，就不必再单独连一条边。这样保留下来的邻居彼此分散，覆盖不同方向，图的导航性更好。`is_redundant` 对分数完全相等的情形用 `>=` 而非 `>`，专门防止一组字节完全相同的向量互相不剪枝、把链接槽全占满、变成没有出边的"汇点"。

### 反向边同步建立

无向化的可达性靠反向边保证。`link_with_heuristic` 把新点的邻居选定后，遍历每个 `other_point`，调用它的链接表的 `connect_with_heuristic`，把新点反向连回去。这样"新点连谁、谁就反连新点"，图保持对称可达。非启发式路径 `link_without_heuristic` 更直白：对每个最近点对两侧各调一次 `connect`。反向边的剪枝同样受 `level_m` 上限约束——如果邻居自己的链接表满了，就要按规则淘汰一条边再把新点插进去。

<figure class="wiki-viz" data-viz="qdrant-hnsw-build-prune-fork" data-kind="flow-chart" data-title="邻居超上限时的剪枝分叉：多样性启发式与最远边淘汰"></figure>

## 数据结构长什么样

### GraphLayersBuilder 的字段表

| 字段 | 类型 | 作用 |
|---|---|---|
| `max_level` | `AtomicUsize` | 全图最高层，原子更新 |
| `hnsw_m` | `HnswM` | 每层连接数，`m` 与 `m0` |
| `ef_construct` | `usize` | 建图时查找候选的束宽 |
| `level_factor` | `f64` | `1/ln(m)`，几何分布参数 |
| `use_heuristic` | `bool` | 是否启用多样性剪枝 |
| `links_layers` | `Vec<LockedLayersContainer>` | 逐点逐层的邻居表，带锁 |
| `entry_points` | `Mutex<EntryPoints>` | 可并发访问的入口点集合 |
| `visited_pool` | `VisitedPool` | 访问标记池 |
| `ready_list` | `BitVec<AtomicUsize>` | 标记哪些点已完成连边 |

九个字段里，`links_layers` 与 `ready_list` 是建图特有的并行化设施。前者让不同点的链接表能被不同线程同时写，后者让遍历时只看已完成连边的点，避免建图中间态里连到半个邻居。

### LinksContainer 的双字段

`LinksContainer` 只有 `links: Vec<PointOffsetType>` 和 `processed_by_heuristic: u32`。后一个字段记"已经过启发式处理的链接数"，是一个优化：反向连边时，已经被启发式筛过的旧链接彼此之间的冗余检查可以跳过，因为它们当初就是按多样性选出来的；只有新插入的候选需要重新判冗余。`connect_with_heuristic` 借这个字段把候选分成"已处理"和"未处理"两组，省掉大量重复的距离计算。

### `ready_list` 与遍历可见性

建图侧的 `for_each_link` 比读侧多一道判断：它遍历 `links_layers[point][level]` 时，只把 `ready_list[link]` 为真的邻居交给回调。因为并行建图时，一个点的邻居可能还没完成连边，此时把它当有效邻居会连到一张残缺的表上。等某点插入完成，`link_new_point` 才把它的 `ready_list` 位设为 true。这道可见性门槛是并行增量建图正确性的关键。

### 三种连边操作的对照

| 操作 | 触发位置 | 满了怎么办 |
|---|---|---|
| `fill_from_sorted_with_heuristic` | 新点选邻居 | 按多样性逐个选，选够 `level_m` 就停 |
| `connect` | 非启发式反向边 | 按距离排序插入，满了淘汰最远一条 |
| `connect_with_heuristic` | 启发式反向边 | 满了把旧链接与新点合并后重跑启发式 |

三者的共同点是都受 `level_m` 约束，都不让链接表无限增长；区别在"满时谁留下"——一个看多样性、一个看距离、一个看"旧链接加新点"的多样性重选。

### 锁定粒度与并行边界

`LockedLayersContainer` 是 `Vec<RwLock<LinksContainer>>`——每个点的每一层各一把读写锁。插入新点 P 时，写者只锁 P 自己各层的链接表（写邻居）与被选邻居对应层的链接表（补反向边），不会锁全图。`entry_points` 单独用 `Mutex` 保护，因为它是全图共享的起点集合；`max_level` 用 `AtomicUsize`，`ready_list` 用 `BitVec<AtomicUsize>`，这些全图状态都用原子操作而非大锁。锁粒度的选择直接决定了并行建图的可扩展性：热点只集中在少数高连通点上，大部分点的插入互不干扰。

### 建图参数如何落进结构

`HnswM` 只有 `m` 与 `m0` 两个字段，`level_m(level)` 在零层返回 `m0`、其余层返回 `m`，`new2(m)` 默认令 `m0 = 2 * m`。这个"零层翻倍"的约定写进结构本身，建图与查询两边都通过 `level_m` 取上限，不会出现两边口径不一。`level_factor = 1/ln(m)` 在建图器构造时算好存下，之后每次抽层直接用。`ef_construct` 与 `use_heuristic` 则决定"找多少候选"与"怎么剪"——前者是努力量，后者是策略开关，彼此正交。

## 怎么实现的

### 建图入口 link_new_point 的分支

`link_new_point` 先算新点层数 `level = get_point_level(point_id)`，再从 `entry_points.lock().get_entry_point` 取一个通过过滤检查的入口点。若没有入口点（比如这个过滤条件下图还是空的），函数直接返回——新点暂时进不了图，但随后仍会把自己登记为入口点。若有入口点且它的层级高于新点，就调用 `search_entry`，从入口点的层级贪心下降到新点的层级，把找到的同层最近点作为 `level_entry`；若入口点层级不高于新点，直接用它的点 id 和分数作起点。这个分支保证"从哪开始找邻居"总是取一个层级合适、且过滤条件允许的点。

### linking_level 决定要走几层

拿到 `level_entry` 后，`link_new_point` 算 `linking_level = min(level, entry_point.level)`，然后从 `linking_level` 倒着降到 0，每层调一次 `link_new_point_on_level`。为什么取 min？因为新点只存在于 `0..=level` 这些层，而入口点也只在 `0..=entry_point.level` 这些层有链接；两层中较低的那个才是双方都存在的公共层，高于它的层新点根本没有邻居表可写。逐层下降时，上一层 `link_new_point_on_level` 返回的 `level_entry` 会作为下一层的起点——这个逐层传递让下降路径始终锚定在离新点较近的点上。

### 每层候选的求取

`link_new_point_on_level` 的核心是那次 `search_on_level(&[level_entry], curr_level, self.ef_construct, points_scorer, ...)`。它把单起点包成切片，用建图宽度 `ef_construct` 跑束搜索。返回的是 `FixedLengthPriorityQueue<ScoredPointOffset>`，里面是当前层离新点最近的至多 `ef_construct` 个点。函数用 `nearest.iter_unsorted().max()` 取出分数最高的那个（即最近的一个）更新 `level_entry`，交给下一层；然后把整个 `nearest` 传给剪枝函数。这一段把"找邻居"完全委托给查询逻辑，建图侧只负责"用它找出来的东西连边"。

### use_heuristic 的两条路径

拿到候选后按 `use_heuristic` 分叉：为真走 `link_with_heuristic`，为假走 `link_without_heuristic`。前者先把新点的邻居一次性按多样性选好，再逐个补反向边；后者对每个候选立刻做双向 `connect`。默认配置走启发式路径——注释里可以看到大量为它写的优化（原地读写、`processed_by_heuristic` 缓存）。非启发式路径保留作对照与测试基准，`connect_with_heuristic_simple` 这个 `#[cfg(test)]` 参考实现就是"把旧链接和新点放一起重跑一遍启发式"，用来验证优化过的快速路径结果相同。

### fill_from_sorted_with_heuristic 的多样性筛选

这是新点选邻居的核心。`fill_from_sorted_with_heuristic` 接收按分数排序的候选迭代器、`level_m` 和一个打分闭包。它维护 `selected_scores` 数组记录已选链接的分数，逐候选检查：对已选的每个 `(existing, existing_score)`，若 `is_redundant(score(candidate, existing), candidate.score, existing_score)` 为真就跳过。通过检查的候选被 push 进 `links`，直到数量达到 `level_m`。注意候选是"已排序"的——调用方传入 `nearest.into_iter_sorted()`，所以先遇到的总是更近的点，筛出来的自然是"从近到远、方向尽量分散"的一组。

### is_redundant 的精确语义

`is_redundant` 的名字来自 HNSW 论文的 "not closer than base" 测试。它比较三个量：候选到已选邻居的距离、候选到基点的距离（分数）、已选邻居到基点的距离。若"候选与已选邻居的相似度"高于"候选与基点的相似度"，说明从这个已选邻居出发比从基点出发更接近该候选，于是该候选冗余、不必直连。相等分数的特例用 `>=`：字节完全相同的向量彼此分数相等，若用严格 `>` 它们永远不会互相判冗余，于是每个重复向量都占满链接槽，整组变成一个进得去出不来的汇点。这个细节是线上事故级别的坑，注释写了整整两段解释。

### connect 的最远边淘汰

非启发式的 `connect` 演示了"满了怎么办"的最简单规则。它先算 `new_to_target`，然后线性扫描 `links` 找第一个"比新点离目标更远"的插入位置 `id_to_insert`。若链接表没满，直接在该位置插入；若满了且 `id_to_insert != links.len()`（即新点确实比现存某条边更近），就 `pop()` 掉最远的一条再插入。若新点比所有现存边都远，`id_to_insert` 等于长度，什么也不做——新点被自然淘汰。这是"超连通上限按距离淘汰"的朴素实现，复杂度线性，但 `level_m` 通常只有几十，扫描很便宜。

### connect_with_heuristic 的原地优化

`connect_with_heuristic` 是慢路径 `connect_with_heuristic_simple` 的快速等价版。它把旧链接和新点装进 `ItemsBuffer`，每个 `Item` 带惰性缓存的 `cached_score` 与 Optional 的 `order`。排序时，两个都已启发式处理过的项直接用 `order` 比较，避免重算分数；其余按缓存分数排。随后用 `read`/`write` 双指针原地读写：`items[read]` 是待处理候选，`items[0..write]` 是已处理结果，因为 `read <= write` 不会踩踏，省掉一个中间向量。注释明确列出它与慢路径的两点差异：(A) 都已处理的项跳过冗余检查，(B) 原地读写代替双缓冲。

### Item 的惰性分数缓存

`Item` 的三个字段里，`score: Cell<Option<ScoreType>>` 是惰性缓存——`cached_score` 第一次调用时才算、之后直接取。`order: Option<NonZeroU32>` 记这个项在已排序序列里的位置，用来判断"是否已经过启发式"。这两个字段配合，让 `connect_with_heuristic` 在候选很多时只算必要的距离：已处理项之间有序关系可用，不用重算；未处理项与新点的距离才算一次并缓存。这是把"多样性剪枝"从 O(m²) 距离计算压下来的关键工程细节。

### 打分器在建图侧的两种形态

剪枝需要算"候选与已选邻居的距离"，这个距离来自打分器。`FilteredScorer` 在建图时用 `new_internal`：以"新点自身的向量"为查询、用建图自己的 `not_deleted` 标记（而不是向量存储的删除位图），甚至对 PQ 这类"不能只靠编码打分"的量化方式，会退回取存储里的原向量来构造 scorer。查询时用的是 `new`，以用户查询向量为查询、按 payload 过滤与删除位图筛点。两者喂给同一套 `search_on_level` 与 `fill_from_sorted_with_heuristic`，只是 scorer 不同——这正是"建图复用查询逻辑"能成立的接口基础：图游走代码不关心打分器背后是用户查询还是插入点。

### 合并路径：从子图到全图

并行或远程建图会产生"在自己的 id 空间里编号"的子图。`merge_block` 用 `to_global` 把子图的局部 id 映射到段内全局 id，逐层把链接 push 进主构建器——因为每个点只有几十条链接，线性 `contains` 查重很便宜。`merge_from_other` 则合并一个同空间的构建器：先用 visited 去重逐点合并链接，再 `fetch_max` 更新 `max_level`，入口点用 `merge_from_other` 追加主列表（不合并备用，避免重复）。`into_graph_layers` 最后把 `links_layers` 转成边表、序列化到链接文件、以 mmap 重新加载成 `GraphLayers`。这条合并链保证"分块建、并行建、远程建"的最终结果与单点顺序插入在图结构上等价。

### subgraph_connectivity 的连通性估算细节

`subgraph_connectivity(rng, points, q)` 用随机删边 BFS 估算一个子图的连通性，是建图质量的观测工具而非构建步骤。它先用 `get_random_entry_point` 从目标点集里挑入口（挑不到就退到层数最高的点），然后从入口层逐层往下做 BFS：每遍历一条边就抛一次硬币，概率 `q`（默认 0.5）决定是否删掉这条边，只沿"没被删"的边扩展。数出可达点数除以总点数就是连通性估计。预算由 `SUBGRAPH_CONNECTIVITY_SEARCH_BUDGET = 64` 控制：若一轮 BFS 花掉的边数超过预算就不再重试；若这轮一条边都没遍历到（`spent_budget == budget_before_iteration`）也停止——图不可变、抛硬币只影响枚举到的边，重试也不会发现更多。这个"无进展即停"的收敛条件是后来补的，注释专门解释它避免无效重试。连通性估算让我们能验证多样性剪枝没有把图剪散：若剪枝过度，这个比例会明显下降。

### ready_list 的标记时机

`ready_list` 在 `link_new_point` 的最后才置位：`debug_assert!(!ready_list[point])` 确认没有重复标记，然后 `set_aliased(point, true)`。这之前，别的线程在 `for_each_link` 里遍历到这个点时会被跳过。置位之后紧接着调用 `entry_points.lock().new_point(point_id, level, checker)`，让新点参与入口点竞争。这个顺序很重要：必须先让新点可见、再让它成为入口，否则一个点可能先被选为起点、但它的邻居还没连好，查询走进来就断了。

### EntryPoints::new_point 的三种情况

`new_point` 处理入口点更新：遍历主列表，遇到第一个通过检查的候选，若它的 `level >= 新点 level`，保留它并把新点压进备用队列；若它层级更低，用新点替换它、把旧点降级到备用；若主列表里没有通过检查的点，就把新点 push 成新的主入口。这让最强入口始终反映当前最高层的点，同时保留一批次强入口供过滤查询兜底。`merge_from_other` 与 `merge_block` 则负责把并行子图或远程构建的图并回来，合并链接时用 visited 去重、且不合并备用入口以避免重复。

### 建图质量的观测量

`GraphLayersBuilder` 提供两个观测量：`get_average_connectivity_on_level(level)` 统计某层每个点的平均链接数，用于估算内存与渗流阈值；`subgraph_connectivity(rng, points, q)` 用带随机删边的 BFS 估算子图连通性——从入口点出发，每条边以概率 q 被丢弃，数可达点比例，预算上限是 `SUBGRAPH_CONNECTIVITY_SEARCH_BUDGET = 64`。这两个量不参与建图决策，但让我们能在测试里验证"剪枝没有把图剪散"：如果多样性剪枝过度，连通性估算会明显下降。

<figure class="wiki-viz" data-viz="qdrant-hnsw-build-candidate-pool" data-kind="collection-state" data-title="建图时候选池此刻保留的近邻集合与访问标记状态"></figure>

## 一次操作里数据怎么变

跟踪插入一个新点 P（层数 1，m=8，`ef_construct=16`），看每张链接表和 `ready_list` 怎么变。表格把三步推进放在同一条时间线上。

| 步 | 动作 | P 的 L0 链接 | 邻居 3 的 L0 链接 | ready[P] | entry_points |
|---|---|---|---|---|---|
| 0 | 抽层：level_from_sample → 1 | 空（2 层） | {5,7,9} | false | {入口 0} |
| 1 | set_levels 建空链接表 | 空 | {5,7,9} | false | {入口 0} |
| 2 | search_entry 从 0 降到 L1 | 空 | {5,7,9} | false | {入口 0} |
| 3 | L1 search_on_level 找候选 | 候选 {3,4} | {5,7,9} | false | {入口 0} |
| 4 | 剪枝：is_redundant 剔 4 | 选 {3} | {5,7,9} | false | {入口 0} |
| 5 | 反向 connect_with_heuristic | {3} | {5,7,9,P} | false | {入口 0} |
| 6 | L0 search_on_level 找候选 | 候选 {3,5,7,...} | {5,7,9,P} | false | {入口 0} |
| 7 | 剪枝选邻居 | {3,7,9} | {5,7,9,P} | false | {入口 0} |
| 8 | 补反向边、置 ready | {3,7,9} | {5,7,9,P} | true | {入口 0, 备用 P} |

第 0 步抽层给 P 建了两层空链接表（L0、L1），此时 `ready[P]=false`，别的线程遍历到 P 会被跳过。第 3 步先在 L1 找候选——注意 L1 图很稀疏，候选少。第 4 步剪枝时，若候选 4 与已选的 3 之间有"4 到 3 比 4 到 P 更近"的关系，4 被判冗余剔除，只连 3。第 5 步给点 3 补反向边；因为点 3 的链接表还没满，直接 push P。第 6、7 步在 L0 重复同样过程，候选更多、剪枝更重要。第 8 步所有反向边补完后才把 `ready[P]` 置真，并让 P 参与入口点竞争——P 层数 1 低于入口 0，所以进备用队列而不是替换主入口。

### 超上限时的两种结局

上表里点 3 的链接表没满，所以反向边直接 push。若假设点 3 的 L0 链接已经有 8 条（m0=16 时上限更高，这里取小值演示），`connect_with_heuristic` 会把 P 与 8 条旧链接合并、按分数排序、重跑启发式：若 P 离点 3 足够近，它会挤掉一条"方向被别的旧链接覆盖"的旧边；若 P 比所有旧边都远，它进不了点 3 的表，但 P 自己那侧仍连着点 3——图变成有向的。这是 HNSW 允许的：反向边不是强制对称，只是尽量补；启发式的目标是让每个点的出边覆盖不同方向，而不是严格双向对称。

### 并行插入时的读写交错

上面这张表假设单点插入。并行建图时，多个线程各自插不同点，唯一的共享写入点是"被选邻居的反向边"和"入口点集合"。两个线程可能同时想把新点连到同一个邻居：该邻居的 `RwLock` 保证两次 `connect_with_heuristic` 串行执行，链接表不会损坏，但后写入的那次看到的是已被前一次修改过的表——这正是"按距离淘汰"规则要在锁内重算的原因。`ready_list` 则让"还没插完的点"对其他线程的 `for_each_link` 不可见，避免一个线程把另一个线程半建好的点当有效邻居。理解这两点，就知道并行建图不是"各插各的那么简单"，而是靠锁与就绪标记把共享点串成正确的序列。

### 入口点在这张表里的角色

`entry_points` 从第 0 步到第 7 步一直是 `{入口 0}`，因为新点 P 层数只有 1，没资格替换主入口。第 8 步 `new_point` 才把 P 放进备用队列。若换成层数更高的点，替换会在第 8 步发生：主入口换成新点，旧入口降级进备用。这个延迟更新很关键——插入过程中查询仍用旧入口，不会突然改起点；只有新点完全就绪后，它才参与入口竞争。

## 关键取舍

### 取舍一：建图复用查询逻辑

`link_new_point_on_level` 直接调 `search_on_level`，不另写一套"找邻居"代码。好处是图上的边与查询行为天然一致、两边共用一套优化；代价是建图时会为每次插入跑一遍完整束搜索，`ef_construct` 越大建图越慢。这是用建图时间换图质量与代码一致性。

### 取舍二：多样性优先于纯距离

剪枝保留"方向分散"的点而非"距离最近"的点，牺牲了一点单跳的最近性，换来图的高导航性——从一个点出发的边覆盖不同方向，贪心搜索不容易陷在局部。代价是 `is_redundant` 的计算和重复向量特例处理，代码复杂度明显上升。

### 取舍三：并行建图带锁与就绪标记

`links_layers` 每层套 `RwLock`、`ready_list` 标记可见性，让多线程能同时插不同点。代价是锁开销与中间态可见性规则；收益是大图建图能吃到多核。这是"正确性优先于极致简单"的选择。

### 取舍四：严格升序层数与越界防护

`level_from_sample` 用 `floor` 并夹住零样本，宁可让层数分布略偏保守，也不让舍入放大上层点数或让 `ln(0)` 撑爆内存。这是用一点理论上的分布精度换可预测的内存与稳定的构建过程。

## 边界与常见误解

**误解一：以为插入是"改全局图"。** 不是。`link_new_point` 只碰新点的链接表、被选邻居的反向边和入口点，与集合总规模无关；这是增量建图能线上写入的前提。

**误解二：以为邻居就是最近的 m 个。** 不是。`fill_from_sorted_with_heuristic` 用多样性启发式剔掉方向重复的点，保留的是"分散的近邻"而非"最密的近邻"。

**误解三：以为反向边一定是对称的。** 不一定。反向边也受 `level_m` 上限约束；若邻居表已满且新点不够近，反向边不会被加入，图出现有向边。对称性只是"尽量"维持。

**误解四：以为 `ready_list` 是优化开关。** 不是，它是并行建图的正确性门槛。`for_each_link` 只遍历 ready 的邻居，防止建图中间态连到半成品。

**误解五：以为层数与向量内容有关。** 无关。`get_random_layer` 只吃均匀随机数与 `level_factor`，与向量位置无关；重复插入同一点也会重抽层数。

**误解六：以为 `ef_construct` 只管建图速度。** 它还决定候选池大小，直接影响剪枝质量；`ef_construct` 太小会让每个点只看几个候选，图的导航性变差、查询召回下降。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/index/hnsw_index/graph_layers_builder.rs` | `GraphLayersBuilder` | 可写构建态与增量插入总入口 |
| `lib/segment/src/index/hnsw_index/graph_layers_builder.rs` | `link_new_point` | 一次插入的三段式推进 |
| `lib/segment/src/index/hnsw_index/graph_layers_builder.rs` | `link_new_point_on_level` | 逐层找候选并剪枝 |
| `lib/segment/src/index/hnsw_index/links_container.rs` | `fill_from_sorted_with_heuristic` | 按多样性选邻居 |
| `lib/segment/src/index/hnsw_index/links_container.rs` | `is_redundant` | "不比基点更近"冗余判定 |
| `lib/segment/src/index/hnsw_index/links_container.rs` | `connect_with_heuristic` | 反向边超上限的重选 |
| `lib/segment/src/index/hnsw_index/entry_points.rs` | `new_point` | 入口点三情况更新 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`GraphLayersBuilder` 与 `LinksContainer` 的直接出处。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：增量插入、层数几何分布与邻居启发式剪枝的原始描述。
- [Qdrant 向量索引文档](https://qdrant.tech/documentation/concepts/indexing/)：`m` 与 `ef_construct` 的产品视角说明。

## 与主核 / AI 的关系

主核（`engine/db/`）若要实现增量图索引，这一页有四条经验值得借鉴。

1. **建图复用查询逻辑。** 让"找邻居"和"查询"跑同一套搜索代码，保证图上的边与查询行为一致。给 agent 建索引时，插入前的邻居搜索应与检索路径同构，而不是两套独立实现。

2. **选边按多样性而非纯距离。** 保留方向分散的邻居能显著提升导航性。给 agent 设计图/树的出边时，别只取最近的 k 个，要考虑覆盖度与冗余。

3. **并行写要有可见性门槛。** `ready_list` 让半成品不可见，避免别的线程读到残缺邻居。给 agent 写并发索引时，插入完成的标记顺序（先可见再发布入口）要显式设计。

4. **上限淘汰规则要写清楚。** `connect` 淘汰最远、`connect_with_heuristic` 重选多样性，规则不同但都防止无界增长。给 agent 写缓存或邻接表时，"满了怎么办"必须是一个明确的、可测试的规则。
