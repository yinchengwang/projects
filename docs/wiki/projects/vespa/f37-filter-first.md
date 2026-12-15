---
project: vespa
feature: filter-first
title: filter-first：先过滤后探索与后置过滤阈值
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/prelude/query/NearestNeighborItem.java
    symbols: [NearestNeighborItem, hnswFilterFirstExploration, hnswFilterFirstThreshold, hnswPostFilterThreshold, toProtobuf]
  - path: searchlib/src/vespa/searchlib/query/tree/termnodes.h
    symbols: [HnswParams, filter_first_exploration, filter_first_threshold, post_filter_threshold, distance_threshold]
  - path: searchlib/src/vespa/searchlib/attribute/attribute_blueprint_factory.cpp
    symbols: [visit, filter_first_upper_limit, filter_first_exploration, global_filter_upper_limit, distance_threshold]
  - path: searchlib/src/vespa/searchlib/queryeval/nearest_neighbor_blueprint.cpp
    symbols: [set_global_filter, perform_top_k, filter_first_upper_limit, filter_first_exploration, _low_hit_ratio, EXACT_FALLBACK, _adjusted_target_hits]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp
    symbols: [search_layer_filter_first, search_layer_filter_first_helper, exploreNeighborhood, exploreNeighborhoodByOneHop, top_k_candidates, low_hit_ratio]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.h
    symbols: [GlobalFilterWrapper, search_layer_filter_first, top_k_candidates]
---

# filter-first：先过滤后探索与后置过滤阈值

## 先讲个场景

你给一个向量查询加了租户过滤：`where tenant == "acme" and nearestNeighbor(embedding, q)`。全库一千万文档里 acme 只有三千篇，命中率 0.03%。默认情况下 Vespa 走的是后过滤：图搜索照常在整张图上爬，爬出候选后再用过滤器把非 acme 的丢掉。结果就是查询慢得离谱——图探索本身没少做，最后却把绝大部分成果扔了。你听说有个 `hnsw.filterFirstExploration` 参数能让系统"先过滤再探索"，于是加上 `{targetHits:10, hnsw.filterFirstExploration:0.2, hnsw.filterFirstThreshold:0.05}nearestNeighbor(...)`，延迟果然掉了下来，但召回也跟着变了——有些明显该命中的 acme 文档不见了。

这里有三个谜题。第一，"先过滤"到底先到什么程度：是不是把过滤后的文档抽出来单独建一张小图？答案是否定的——没有第二张图，代码做的是在**同一张图**上改走一条邻居探索路径，从当前候选向外多走两到三跳、只收通过过滤器的邻居。第二，`filterFirstThreshold` 与 `filterFirstExploration` 各管什么：前者是"命中率多低才切到这条路径"的开关，后者是"稀疏区域要不要再探第三跳"的系数。第三，为什么先过滤会漏召回：因为图里的可达性是按原始连接算的，只沿可见邻居走，可能走进一片不可见节点围出的死胡同，原本几跳可达的可见节点反而绕不到。这一页把从查询项参数、`set_global_filter` 的策略选择，到 `search_layer_filter_first` 的多跳探索，再到 `get_neighbors` 的最终截断整条链拆开，告诉你这两条路的真实代价与边界。

## 一句话职责

filter-first 是带过滤条件的 HNSW 查询的一条替代探索路径：`set_global_filter` 用估算命中率与 `filter_first_upper_limit` 比较决定要不要启用；启用后 `top_k_candidates` 调 `search_layer_filter_first`，它不按原始邻居逐个算距离，而是用 `exploreNeighborhood` 在当前候选周围做两到三跳的扩展、只收集通过 `GlobalFilterWrapper::check` 的节点，再统一算距离；后置过滤阈值 `post_filter_threshold` 则通过 `_adjusted_target_hits` 放大目标数来补偿过滤损耗。

## 机制是什么

### 两条路径：常规探索与先过滤探索

`top_k_candidates` 在把入口点压进 `best_neighbors` 之后做一次二选一：若 `filter && filter->is_active() && low_hit_ratio` 成立，走 `search_layer_filter_first`；否则走普通的 `search_layer`。这个分支在层级下降循环之后、第 0 层探索之前——高层导航仍用普通方式，只有最关键的第 0 层换成过滤优先。`low_hit_ratio` 来自蓝图：`_low_hit_ratio = _global_filter_hit_ratio.value() < _hnsw_params.filter_first_upper_limit`，即"过滤器命中率低于上限"时判定为稀疏。参数名叫 threshold，比较的却是命中率上限，这是一个典型的望文生义陷阱——它不是距离阈值，也不是探索深度阈值，而是"要不要切换策略"的判据。

### 常规路径为什么在强过滤下浪费

普通 `search_layer_helper` 每弹出一个候选，就把它在第 0 层的直接邻居逐个取出：`acquire_node`、`try_mark`、`acquire_docid`、算距离，然后才用 `filter_wrapper.check` 决定要不要进 `best_neighbors`。注意顺序——**距离先算，过滤后查**。命中率 0.03% 时，一万个邻居里只有三个能通过过滤，其余九千九百多次距离计算全部白费。更糟的是候选堆的准入：`candidates.emplace` 发生在过滤检查之前，所以不可见节点照样占据候选堆的位置、照样参与 `limit_dist` 的收紧，把真正可见的好候选挡在门外。这就是强过滤下延迟与召回同时恶化的根源。

### 先过滤路径把顺序反过来

`search_layer_filter_first_helper` 的主循环结构与普通版相同（候选堆、`limit_dist`、提前停判据都照搬），但邻居获取换成了 `exploreNeighborhood`：它先把当前候选周围通过过滤器的节点收集进一个 `std::deque<uint32_t> neighborhood`，然后主循环只对这批**已经过滤过**的节点算距离、进候选堆与结果堆。源码注释写得很清楚：`exploreNeighborhood only returns nodes that pass the filter, no need to check that here`——过滤被前移到了探索阶段，距离计算只花在存活节点上。命中率越低，省下的距离计算越多，这就是延迟下降的来源。

### 多跳扩展：为什么不是只看直接邻居

`exploreNeighborhood` 维护两个双端队列：`todo` 是待扩展边界，`found` 是通过过滤的收集结果。它先调两次 `exploreNeighborhoodByOneHop`：第一跳从当前候选出发，第二跳把第一跳新加进 `todo` 的节点再展开一遍。第三跳是有条件的——`if (static_cast<double>(todo.size()) < exploration * (max_neighbors_to_find * max_neighbors_to_find))` 才执行，意思是"前两跳后边界仍然很小、说明处在图的稀疏区域，值得再探一跳"。`exploration` 就是查询项上的 `hnsw.filterFirstExploration`：它越大，触发第三跳的门槛越宽，探索越深、召回越好、代价越高。这个设计避免了对密集区域做无意义的深挖——那里两跳早就收集满了 `max_links_for_level(level)` 个可见邻居，`todo` 很大，第三跳条件不成立。

### 一跳内部的实现细节

`exploreNeighborhoodByOneHop` 有几个关键约束。其一，`uint32_t nodesToExplore = todo.size()` 在进入循环时快照，本轮新压进 `todo` 的节点留到下一跳处理——这正是"跨跳"的实现方式。其二，它在遍历邻居时**先把所有邻居压进 todo**，然后才做 `visited.try_mark` 与过滤检查；源码注释解释说即使当前节点已访问或已过滤，也要把它压进下一跳的边界（"Just explore everything in the next hop"），因为图里的连接是无向的，绕过一个已访问节点可能从另一侧到达可见区域。其三，`found.size() >= max_neighbors_to_find` 就立即返回，收集量有硬上限——每轮只给主循环有限数量的候选，避免过滤极宽松时这一跳退化成全图遍历。其四，`filter_wrapper.check(neighbor_docid)` 放在 `try_mark` 之后，通过才 `found.push_back`。

### 后置过滤阈值走的是另一条通道

`hnsw.postFilterThreshold` 不是给 filter-first 用的，它映射到 `global_filter_upper_limit`（`attribute_blueprint_factory.cpp` 里 `.global_filter_upper_limit = hnsw_params.post_filter_threshold.value_or(params.global_filter_upper_limit)`），用于蓝图向查询规划器声明"我在命中率低于多少时希望拿到全局过滤器"。真正补偿后置过滤损耗的是 `_adjusted_target_hits`：`set_global_filter` 的后过滤分支按 `min(target_hits / estimated_hit_ratio, target_hits * target_hits_max_adjustment_factor)` 放大目标数。两个"阈值"分工明确：`filterFirstThreshold` 决定第 0 层走哪条探索路径，`postFilterThreshold` 参与过滤器上限声明与命中率估算，放大系数则决定搜多少个才能在过滤后凑够 targetHits。

### 它不解决什么

filter-first 不建任何额外的索引或位图：没有"过滤后的子图"，每次查询都在原图上现场多跳。它不保证召回不低于后过滤——跳过不可见邻居可能让某些可见节点变得不可达。它不改变高层导航：入口点与上面各层仍按原图走最近优先。它也不保证 JIT 一定能拿到足够候选：`found` 有上限、探索有第三跳条件、提前停判据 `(1+slack)*limit_dist` 照旧生效，三者任一都可能让返回数少于目标。

### 上下游是谁

上游是 `NearestNeighborItem` 上的三个可空 `Double` 字段，经 `toProtobuf` 写进 `NearestNeighborTerm.HnswParams` 的 `std::optional<double>`。中间由 `attribute_blueprint_factory.cpp` 用 `value_or` 合并查询级与请求级默认，填进 `NearestNeighborBlueprint::HnswParams`。下游是 `perform_top_k` 把 `_low_hit_ratio`、`filter_first_exploration` 一起传给 `find_top_k_with_filter`，最终到 `top_k_candidates` 的二选一。邻居是 f33 讲过的 `exploration_slack` 与 `global_filter_lower_limit`：前者仍控制提前停，后者控制是否回退到精确搜索——精确回退发生时，这条 filter-first 路径根本不会被调用。

<figure class="wiki-viz" data-viz="vespa-filterfirst-explore-machine" data-kind="step-machine" data-title="exploreNeighborhood 的两跳收集与条件性第三跳推进"></figure>

## 数据结构长什么样

### 查询项上的三个可空旋钮

```java
private Double hnswFilterFirstExploration = null;
private Double hnswFilterFirstThreshold = null;
private Double hnswPostFilterThreshold = null;
```

三者都是 `Double` 对象而不是基本类型，`null` 表示"没设，走默认"。`setHnswFilterFirstExploration`、`setHnswFilterFirstThreshold`、`setHnswPostFilterThreshold` 是对应 setter；`toProtobuf` 逐个判非空才调用 `setFilterFirstExploration`、`setFilterFirstThreshold`、`setPostFilterThreshold`。`toString` 与 `discloser` 也只在非空时输出，所以排障日志里看不到这三个字段时，说明它们根本没下发，而不是值为零。把这些值与 f33 的三个旋钮（近似阈值、探索松弛、放大系数）放在一起看，`NearestNeighborItem` 上一共有六到七个可选旋钮，全都遵循同一套"可空即未设"的纪律。

### C++ HnswParams 的九个 optional

`termnodes.h` 里的 `HnswParams` 是一组 `std::optional`：`distance_threshold`、`approximate_threshold`、`exploration_slack`、`prefetch_tensors`、`filter_first_exploration`、`filter_first_threshold`、`post_filter_threshold`、`target_hits_max_adjustment_factor`、`explore_additional_hits`。filter-first 三兄弟占其中三个。optional 让"显式设 0"与"未设"可区分——对 exploration 而言，显式 0 意味着不做第三跳但仍走 filter-first 路径，这与未设（回落到请求级默认）可能不同。这个结构是从 protobuf 直接构造的，所以 Java 侧的非空判断与 C++ 侧的 `value_or` 恰好对接。

### 蓝图侧的四个派生值

`NearestNeighborBlueprint::HnswParams`（注意与查询树的同名结构不同，是蓝图内部持有的拷贝）把 optional 解成具体值：`filter_first_upper_limit`、`filter_first_exploration`、`global_filter_upper_limit`、`global_filter_lower_limit`。`attribute_blueprint_factory.cpp` 的 `visit(query::NearestNeighborTerm&)` 里，每个字段按 `hnsw_params.xxx.value_or(params.xxx)` 合并——查询项有的值优先，没有就用 `CreateBlueprintParams` 的请求级默认。这是理解参数优先级的唯一入口：查询里写的 `hnsw.filterFirstThreshold` 压过 rank profile 的默认，但压不过"精确回退"这条硬判定（回退时这些值根本不被读）。

| 结构 | 字段 | 语义 |
|---|---|---|
| `NearestNeighborItem` | `hnswFilterFirstExploration` / `hnswFilterFirstThreshold` | 查询项上的可空旋钮 |
| `termnodes.h: HnswParams` | `filter_first_exploration` / `filter_first_threshold` / `post_filter_threshold` | protobuf 解出的 optional 值 |
| `NearestNeighborBlueprint` | `filter_first_upper_limit` / `filter_first_exploration` | 合并后的具体判据 |
| `top_k_candidates` | `low_hit_ratio` / `filter` | 第 0 层的路径二选一 |

### 探索期的两个队列与一个包装器

`exploreNeighborhood` 用 `std::deque<uint32_t> todo`（下一跳的扩展边界）与 `std::deque<uint32_t> found`（本轮通过的可见节点）交替工作。每个 `todo` 节点被展开时，它的所有邻居都压进 `todo` 尾部——所以队列是跨跳滚动的，不会在一跳内把新节点展开掉。过滤检查封装在 `internal::GlobalFilterWrapper<type>` 里：SINGLE 型的 `check(docid)` 是 `!_filter || _filter->check(docid)`——没有过滤器时一律通过；MULTI 型还要处理子空间映射。这个包装器还带 `clamp_nodeid_limit`，把图节点上限按过滤器可见的最大值收紧，让候选堆不必装不可能通过的 nodeid。

### 普通路径与过滤优先路径的对照

两条路径的公共骨架完全相同：候选优先队列 `NearestPriQ`、`BestNeighbors` 结果堆、动态 `limit_dist`、`(1+exploration_slack)*limit_dist` 提前停、截止时间检查。差别只在"邻居从哪来、什么时候过滤"：普通路径直接遍历 `_graph.get_link_array`，逐个算距离后再 `filter_wrapper.check`；过滤优先路径先 `exploreNeighborhood` 收一包已过滤的 nodeid，再对这包算距离，主循环里不再检查过滤。这个对照是理解"为什么强过滤下 filter-first 更快、弱过滤下反而更慢"的钥匙——多出来的两跳遍历在弱过滤时是纯开销，省下的距离计算却很有限。

<figure class="wiki-viz" data-viz="vespa-filterfirst-candidate-trace" data-kind="trace-path" data-title="同一候选在常规路径与 filter-first 路径下的两种命运"></figure>

## 怎么实现的

### 第一步：查询项接收三个旋钮

YQL 解析器遇到 `hnsw.filterFirstExploration`、`hnsw.filterFirstThreshold`、`hnsw.postFilterThreshold` 注解时，把值填进 `NearestNeighborItem` 的三个对应 `Double` 字段。解析期不校验范围——负数或大于 1 的值会原样下发，语义由消费端自然处理（负 exploration 让第三跳条件更难成立，负 threshold 让切换更容易）。`toProtobuf` 在非空时逐个写入 `ItemNearestNeighbor` 的字段。三个旋钮都不写进 rank properties，这与 f33 中 `explorationSlack` 走两条通道不同——filter-first 只有查询项一条下发路径。

### 第二步：protobuf 到蓝图参数

内容节点反序列化得到 `query::NearestNeighborTerm`，其 `HnswParams` 里的三个 optional 被 `attribute_blueprint_factory.cpp` 的 `visit` 解包。三个字段分别落到 `filter_first_exploration`、`filter_first_upper_limit`（来自 `filter_first_threshold`）、`global_filter_upper_limit`（来自 `post_filter_threshold`），每个都用 `value_or` 兜底到 `CreateBlueprintParams` 的全局值。同时 `distance_threshold` 经 `convert_distance_threshold` 转换——若小于 `double` 最大值，用距离函数把用户阈值换算到本度量空间，否则保留无穷大。构造出的 `NearestNeighborBlueprint` 把这些具体值拷进自己的 `_hnsw_params`。

### 第三步：set_global_filter 决定走哪条大路

`set_global_filter` 先把 `_algorithm` 清成 `EXACT`、`_pending_index_search` 清成 false，然后判断：若 `_approximate` 且近邻索引存在，且全局过滤器 active（pre-filtering），就数出 `_global_filter_hits = _global_filter->count()`，算 `_global_filter_hit_ratio = hits / num_docs`。若命中率小于 `global_filter_lower_limit`（近似阈值，见 f33），设 `_algorithm = EXACT_FALLBACK`、不设 pending——这一查询直接走精确扫描，filter-first 不会登场。若命中率过关，则保留图搜索路径并设 `_pending_index_search = true`。若是后过滤（过滤器不 active），走 `_adjusted_target_hits = min(target_hits / estimated_hit_ratio, target_hits * factor)` 放大目标数。这个分支结构说明：filter-first 是图搜索内部的路径选择，排在"走不走图"之后。

### 第四步：perform_top_k 把判据传到核内

`perform_top_k` 按过滤器状态分三路：lazy filter 活跃时把全局过滤器与 lazy filter 合成 `FallbackFilter`；全局过滤器 active 时用 `_global_filter`；都没有就走无过滤的 `find_top_k`。前两路调 `find_top_k_with_filter`，传入的关键实参是 `_low_hit_ratio = _global_filter_hit_ratio.value() < _hnsw_params.filter_first_upper_limit`、`filter_first_exploration`、`k + explore_additional_hits`、`exploration_slack`、`distance_threshold`。注意 `_adjusted_target_hits` 作为 k 传入，所以后过滤放大后的目标数会同时影响 filter-first 路径要收集多少候选——两个机制在这里交汇。

### 第五步：top_k_candidates 的第 0 层二选一

`find_top_k_with_filter` 拿读锁后调 `top_k_by_docid`，后者先 `top_k_candidates`。`top_k_candidates` 从图里取入口节点，若 `entry.nodeid == 0`（空图）直接返回空结果；否则从最高层逐级 `find_nearest_in_layer` 下降到第 0 层，把入口点压进 `best_neighbors`，然后做那句关键判断：`if (filter && filter->is_active() && low_hit_ratio)` 走 `search_layer_filter_first`，否则走 `search_layer`。三道条件缺一不可——过滤器存在、处于 active 状态、命中率低于阈值。任何一个不满足都回到普通路径，哪怕用户在查询里设了 exploration 参数。

### 第六步：search_layer_filter_first 选择访问追踪器

`search_layer_filter_first` 与 `search_layer` 一样，用 `estimate_visited_nodes` 估算访问量，再按 `estimated_visited_nodes >= nodeid_limit / 128` 在 `BitVectorVisitedTracker` 与 `HashSetVisitedTracker` 之间选择：预计访问面大时用位图（常数时间、内存与 nodeid 上限成正比），稀疏时用哈希集合（省内存）。然后把探索任务交给 `search_layer_filter_first_helper`。这个分支在 f26 讲图存储时已经出现过，这里复用——说明两条探索路径共享同一套"按估算选数据结构"的工程基建。

### 第七步：helper 主循环的过滤前移

`search_layer_filter_first_helper` 的初始化与普通版完全相同：把 `best_neighbors.peek()` 里的入口点压进候选堆、打访问标记、若入口不过滤就弹出；`limit_dist` 设成 `double` 最大值。主循环取候选堆顶，判断 `cand.distance > (1.0 + exploration_slack) * limit_dist` 就 break——提前停判据与普通版一字不差。弹出候选后不再遍历 `_graph.get_link_array`，而是调 `exploreNeighborhood`，拿到 `neighborhood` 后再逐个 `acquire_node`、取 `levels_ref`、`acquire_docid`、`acquire_subspace`，最后算距离、进候选堆与 `best_neighbors`。`best_neighbors.emplace` 时源码特意注明不必再查过滤——`exploreNeighborhood` 返回的每个 nodeid 都已通过。

### 第八步：exploreNeighborhood 的两跳加条件第三跳

`exploreNeighborhood` 先把当前候选的 nodeid 压进 `todo`，记下 `max_neighbors_to_find = max_links_for_level(level)`。第一跳 `exploreNeighborhoodByOneHop(stats, todo, found, visited, level, filter_wrapper, nodeid_limit, max_neighbors_to_find)` 从候选自己开始展开；第二跳把第一跳新入队的节点展开；第三跳的条件是 `todo.size() < exploration * (max_neighbors_to_find * max_neighbors_to_find)`——注意 `todo.size()` 是双精度比较，右边是"最大邻居数的平方乘以 exploration 系数"。命中率低时可见节点稀少，`todo` 增长很慢，条件成立，再探一跳去更远处找可见节点；命中率高时 `found` 早早攒满、提前返回，`todo` 也膨胀得快，第三跳不发生。`exploration` 越大，右边门槛越高，越容易触发第三跳。

### 第九步：一跳内部先入队后判定

`exploreNeighborhoodByOneHop` 用 `nodesToExplore = todo.size()` 快照本轮工作量。每取出一个 nodeid，就遍历它的链接数组：nodeid 超上限就跳过；其余邻居**无条件**压进 `todo`（注释明说即使当前节点已访问或已过滤也要压），然后才 `visited.try_mark`——已访问就跳过后续；`stats.count_visited_node()` 记账；`acquire_docid` 后 `filter_wrapper.check(neighbor_docid)` 通过才 `found.push_back`。`found` 一到 `max_neighbors_to_find` 立刻 `return`，剩余 `todo` 留给下一跳。这个"先入队、后过滤"的顺序是全页最反直觉的一处：它保证了绕过不可见节点继续扩展的可能，也解释了为什么 filter-first 不是简单地"过滤后遍历子图"——图拓扑始终完整，只是收集时挑人。

### 第十步：结果截断仍由 get_neighbors 完成

`top_k_by_docid` 拿到候选后调 `candidates.get_neighbors(k, distance_threshold)`，再按 docid 排序返回。`HnswSingleBestNeighbors::get_neighbors` 先把堆截到 k（`while (_candidates.size() > k) _candidates.pop()`），再遍历 `peek()` 跳过 `hit.distance > distance_threshold` 的项。也就是说，filter-first 只改变"候选怎么找"，最后的数量闸与距离闸仍与无过滤路径共用同一套代码。`_distance_heap` 在一阶段匹配里由迭代器动态调低阈值、后续相位恢复原阈值，保证一阶段认为命中的文档在后续相位仍算命中——这段逻辑对 filter-first 与常规路径一视同仁。

### 第十一步：高层导航仍不认过滤器

`top_k_candidates` 在下降到第 0 层之前执行一个 `while (search_level > 0)` 循环，每一层调 `find_nearest_in_layer(stats, df, entry_point, search_level)`。注意这个函数的签名——它只接统计、距离函数、入口点与层号，没有 `filter` 参数。也就是说，高层导航完全不看过滤器，入口点可能被一路引向一片对本次查询不可见的区域附近，只有下到第 0 层才开始过滤判断。这是有意的设计：高层节点稀疏，多跳探索的收益抵不过成本，而且入口点切换涉及原子量 `entry_nodeid_and_level`，不宜在查询期频繁改写。理解这一点，才能解释为什么 filter-first 只在第 0 层生效——它不是"整张图都按过滤探索"，而是"最后一层换算法"。副作用也很直接：如果高层把入口停在一片不可见簇的边缘，第 0 层的过滤优先探索要从更远的地方绕进来，召回与延迟都受影响，这部分损失与 `filterFirstExploration` 无关。

### 第十二步：limit_dist 是可见候选的第 k 名距离

两条探索路径共用同一段收束代码：`best_neighbors.emplace` 之后 `while (best_neighbors.size() > neighbors_to_find) { best_neighbors.pop(); limit_dist = best_neighbors.top().distance; }`。关键在于 `best_neighbors` 在过滤优先路径里**只装通过过滤的节点**——`exploreNeighborhood` 已经替主循环筛过一遍。因此 `limit_dist` 表达的是"第 k 个可见候选的距离"，而不是"第 k 个任意候选的距离"。命中率越低，可见候选越稀少、整体越差，这个第 k 名距离就越大；提前停判据 `cand.distance > (1.0 + exploration_slack) * limit_dist` 的门槛随之放宽，循环会走得更深才停。这是 filter-first 省钱之外的第二个效应：省下的距离计算让门槛涨得慢，多出来的探索深度又补回一部分召回。反过来，命中率高时 `limit_dist` 收紧得快，循环早停，多跳开销却照付——这就是弱过滤下 filter-first 反而更慢的量化解释。源码里没有为 filter-first 单独写一套提前停逻辑，它完全复用普通路径的判据，差别只来自喂给 `best_neighbors` 的候选集合不同。

### 第十三步：截止时间与预取在过滤后各做一次

主循环每轮末尾都有 `if (deadline != nullptr && deadline->is_missed()) break;`；函数开头若 `deadline->is_missed()` 为真，还会把 `best_neighbors` 整个清空再返回——宁可返回空集也不返回在超时状态下攒出的半成品。过滤优先 helper 一字不差地继承了这两处检查。预取逻辑也一样：`prefetch_tensors` 为真时，helper 在收齐 `neighbor_link_metas` 后对每个 link 调 `prefetch_vector(_vectors, link.neighbor_docid)`，提前把向量搬进缓存。不同之处在于，过滤优先路径里 `neighbor_link_metas` 的元素来自 `neighborhood`，而 `neighborhood` 里的 nodeid 都已经过 `filter_wrapper.check`——所以预取只花在可见节点上。这一步把 filter-first 的收益从"省距离计算"扩展到"省内存带宽"：强过滤下不可见文档连预取都省了。两处细节都不在任何参数的控制之下，是路径切换后自动获得的副产品。

### 第十四步：结果按 docid 排序而非按距离排序

`top_k_by_docid` 拿到 `candidates.get_neighbors(k, distance_threshold)` 之后，最后一行是 `std::sort(result.begin(), result.end(), NeighborsByDocId())`，把结果按 docid 升序排列返回。这常常让人意外——一次"最近邻搜索"为什么返回的不是距离序？答案是图搜索在这一层只负责产出候选集，最终排名由下游一阶段排序表达式重新算分决定；按 docid 升序便于与倒排迭代器、属性列等其他搜索器按文档号归并。距离信息随 `Neighbor` 一起返回，供排序特征读取，但顺序不是最终顺序。`get_neighbors` 也不补齐：过滤后可见候选可能少于 k，它就返回少于 k 条。整个链路里"目标数"始终是一个上限意图而非硬保证——`targetHits`、放大后的 `_adjusted_target_hits`、`max_neighbors_to_find` 三道数量语义层层作用，最终返回数由过滤后的真实分布决定。把这点记牢，才能解释为什么同样的查询参数在不同租户下返回条数会不同。

### 第十五步：统计字段把两条路径的效果外显出来

`AnnStats::visit` 暴露 `terminated_early`、`timeout_hit`、`distances_computed`、`nodes_visited` 四个观测点，`visitMembers` 里还能看到 `filter_first_heuristic_used`。`distances_computed` 在 filter-first 路径里只对可见邻居增长，`nodes_visited` 却在 `exploreNeighborhoodByOneHop` 里对所有展开过的邻居增长——两者之比是衡量"过滤前移省了多少算"的直接指标。若一次查询的 `nodes_visited` 很高而 `distances_computed` 很低，说明大量节点被展开但被过滤器挡在距离计算之前；反过来两者都高而 `filter_first_heuristic_used` 为假，则说明命中率没跨过阈值，这次根本没有走 filter-first，调 exploration 不会有任何效果。这些统计随查询回包的可视化状态输出，不写日志也能逐请求比对；调参时应当先读它们确认路径真的切换了，再看延迟与召回变化，否则很容易把后过滤的行为误记到 filter-first 头上。

### 第十六步：从 get_neighbors 到一阶段排序的交接

`top_k_by_docid` 返回的是 `std::vector<Neighbor>`，每个元素只有 `docid` 与 `distance` 两个数。`NearestNeighborBlueprint::createLeafSearch` 把这份候选包装成搜索迭代器，在图搜索完成（`perform_index_search`）之后交给一阶段排序框架。一阶段排序会用 rank profile 里的表达式对每个候选重新算分，这时 `setRawScore` 在 WAND 场景下写入的原始分与图搜索返回的 `distance` 是两种不同来源的信号——前者来自词项匹配的相似度，后者来自向量距离，二者可以共同进入排序表达式。filter-first 只负责把"距离够近且通过过滤"的候选交到这道门口，它不替排序做决定。理解这个交接点，才能解释为什么两个查询走同一条 filter-first 路径却可能排出完全不同的顺序——树形与排序配置在下游，与候选生成正交。

<figure class="wiki-viz" data-viz="vespa-filterfirst-recall-curve" data-kind="curve-plot" data-title="过滤命中率变化时两种策略的召回差与扫描代价"></figure>

## 一次操作里数据怎么变

设一千万文档、命中率 0.5%、`targetHits=10`、`hnsw.filterFirstThreshold=0.05`、`hnsw.filterFirstExploration=0.3`、无放大系数覆盖。

1. **蓝图期**：`_global_filter_hit_ratio = 0.005`，小于近似阈值 0.05 吗？若近似阈值也是默认配置且高于 0.005，会直接 `EXACT_FALLBACK`，本次与 filter-first 无关。假设近似阈值为 0.001，命中率过关，保留图搜索。`_low_hit_ratio = 0.005 < 0.05` 为真，切 filter-first 的条件就位。

2. **入口期**：入口节点在第 0 层被压进 `best_neighbors`；若它不过滤，立刻从结果堆弹出——源码里有 `CHECK(best_neighbors.peek().size() == 1)` 保证此时堆里只有入口。候选堆仍有它，用来做导航起点。

3. **第一跳**：当前候选的链接数组里有 16 个邻居，只有 1 个属于 acme。`exploreNeighborhoodByOneHop` 把 16 个都压进 `todo`，访问标记打全，过滤检查只把那 1 个放进 `found`。主循环只对这个可见节点算距离——15 次距离计算被省掉。

4. **第二跳**：第一跳入队的 16 个节点被逐个展开，又各出 16 个邻居。`todo` 涨到两百多，`found` 又收进几个可见节点。`max_neighbors_to_find` 是每层连边上界，收集量到上限就提前返回。

5. **第三跳判定**：`todo.size()` 约 200，`max_links_for_level(0)` 是 32，`32*32*0.3 = 307`，200 < 307 成立——图还处在稀疏区域，再探一跳。若 exploration 只有 0.1，右边是 102，条件不成立，第三跳被省掉，这就是 exploration 参数的实际作用点。

6. **主循环收束**：可见候选陆续进 `best_neighbors`，`limit_dist` 随堆满 10 个而收紧；`(1+slack)*limit_dist` 到点就 break。时间截止检查每轮都做，超时直接跳出。

7. **截断**：`get_neighbors(10, distance_threshold)` 截到 10 个并按 docid 排序返回。若同时配了 post-filter 放大，`k` 已不是 10 而是放大后的值，这里截的数量也跟着变。

整条链里，`low_hit_ratio` 是唯一决定走不走 filter-first 的布尔，它由"实际命中率 < filter_first_threshold"算出；`exploration` 只决定第三跳；`post_filter_threshold` 与放大系数作用在目标数上，不参与路径选择。三者虽都叫"过滤相关参数"，落点完全不同。

### 两次 count() 与命中率的不同来源

pre-filtering 分支里 `_global_filter_hits = _global_filter->count()` 是一次实打实的计数——过滤器自己知道可见文档集合的大小，所以命中率是精确的。post-filtering 分支拿不到这个值（过滤器此时不 active），只能用规划器传进来的 `estimated_hit_ratio` 估算，因此 `_adjusted_target_hits` 只是"尽力放大"，不保证过滤后真能凑够 targetHits。lazy filter 分支更特殊：`FallbackFilter::create` 把全局过滤器与 lazy filter 合成一个，`use_filter->count()` 数的是两者共同可见的文档，`_lazy_filter_hit_ratio` 随之重算，`_low_hit_ratio` 也基于这个合成命中率——所以一条查询若同时带全局过滤与 lazy filter，filter-first 的开关看的是两者叠加后的稀疏度，而不是任何单独一个。理解命中率来源的差异，才能解释为什么同一套参数在不同过滤组合下效果不同。

### 三种命中数与它们的边界

这次查询里出现了三个容易混淆的数字：`targetHits=10` 是用户要的最终条数，`_adjusted_target_hits` 是图搜索要搜的候选数（后过滤时可能远大于十），`max_neighbors_to_find` 是每轮探索能收进 `found` 的上限。三者的关系是：目标数决定 `best_neighbors` 的容量与 `limit_dist` 的最终高度；放大后的目标数决定 `top_k_candidates` 传给 `search_layer_filter_first` 的 `k`；每轮收集上限则只约束单次 `exploreNeighborhood` 的工作量，不直接限制总候选数——主循环可以跑多轮，每轮收一批。若把放大系数调得很大而每轮收集上限不变，探索轮数会增加、延迟上涨，但收集上限仍是每轮的瓶颈。反过来若把 `targetHits` 调到零，`best_neighbors` 的容量为零、`limit_dist` 行为退化，结果可能为空——源码没有对零做特殊兜底，这是参数校验缺位的一处边界。

## 关键取舍

**距离计算 vs 图遍历量。** filter-first 把过滤前移，省下大量对不可见节点的距离计算，代价是每轮候选要做两到三跳的邻居展开与 `todo` 记账。命中率极低时这笔交易很划算；命中率接近 1 时，多跳遍历纯属额外开销，常规路径更快。切换点由 `filter_first_threshold` 定，本质上是在问"过滤掉的文档比例，值不值得多走两跳"。

**可见子集的连通性 vs 原图导航质量。** 只沿可见邻居扩展，省了算力，却改变了可达性——原来三跳可达的可见文档，可能因为中间两跳都是不可见节点而走不到。`exploration` 调大能补回一部分（多探一跳），但补不回被过滤器切断的所有路径。这是 filter-first 召回下降的结构性原因，不是 bug。

**收集上限 vs 探索充分性。** `found` 被 `max_links_for_level(level)` 钳住，保证单轮工作量有界；但也意味着命中率极低时，每轮能交给主循环的可见候选很少，需要更多轮才能攒够目标数。第三跳条件用 `todo.size() < exploration * (max_links_for_level(level) * max_links_for_level(level))` 来识别稀疏，是对"工作量大概率还很小"的启发式判断，不是精确估计。

**精确回退优先于 filter-first。** 近似阈值判定命中率过低时直接走精确扫描，连图都不进。这条硬规则意味着"调 filter-first 参数救不了极端强过滤的查询"——先要确认近似阈值没把查询踢出图搜索路径，才轮得到 filter-first 发挥作用。

## 边界与常见误解

- **以为 filterFirstThreshold 是距离阈值，其实它是命中率上限。** 它写进 `filter_first_upper_limit`，在 `set_global_filter` 里与 `_global_filter_hit_ratio` 比较，决定 `_low_hit_ratio` 布尔；真正的距离阈值是 `distance_threshold`，走 `convert_distance_threshold` 换算后在 `get_neighbors` 里截断。

- **以为 filter-first 会先过滤出文档再建一张小图，其实没有第二张图。** 它只在第 0 层换了一条探索函数：`exploreNeighborhood` 在原图上多跳收集已过滤节点。入口点与高层导航仍用原图，索引本身完全不变。

- **以为 `exploreNeighborhoodByOneHop` 会把不可见邻居丢掉、只沿可见路径走，其实它把所有邻居都压进 `todo`。** 源码注释明确说即使当前节点已访问或已过滤也压——这是为了让搜索能绕过不可见节点继续扩展。真正被过滤掉的只是 `found`（进入距离计算的那批）。

- **以为 `hnsw.postFilterThreshold` 是 filter-first 的开关，其实它映射到 `global_filter_upper_limit`。** 它参与蓝图向规划器声明过滤器上限，补偿损耗靠的是 `target_hits_max_adjustment_factor` 放大 `_adjusted_target_hits`；切换 filter-first 的是 filterFirstThreshold 与命中率的比较。

- **以为 filter-first 一定比后过滤召回高，其实强过滤下它可能更低。** 只沿可见邻居扩展会损失原图的可达性，某些可见节点变成不可达；`exploration` 调大能缓解但不能消除。后过滤费算力，却在图的完整拓扑上探索，召回基线更稳。

- **以为设了 filterFirstExploration 就一定会走这条路径，其实还要过三道条件。** `top_k_candidates` 要求 `filter` 非空、`filter->is_active()` 为真、`low_hit_ratio` 为真；此外近似阈值若触发 `EXACT_FALLBACK`，第 0 层探索函数根本不会被调用。参数只是弹药，路径选择另有开关。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `container-search/.../prelude/query/NearestNeighborItem.java` | `hnswFilterFirstExploration` / `hnswFilterFirstThreshold` / `hnswPostFilterThreshold` | 查询项三个可空旋钮 |
| `searchlib/.../query/tree/termnodes.h` | `HnswParams` | protobuf 解出的九个 optional 参数 |
| `searchlib/.../attribute/attribute_blueprint_factory.cpp` | `filter_first_upper_limit` / `filter_first_exploration` | 查询级与请求级参数合并 |
| `searchlib/.../queryeval/nearest_neighbor_blueprint.cpp` | `set_global_filter` / `perform_top_k` / `_adjusted_target_hits` | 精确回退判定、低命中率布尔、目标放大 |
| `searchlib/.../tensor/hnsw_index.cpp` | `top_k_candidates` / `search_layer_filter_first` | 第 0 层路径二选一 |
| `searchlib/.../tensor/hnsw_index.cpp` | `exploreNeighborhood` / `exploreNeighborhoodByOneHop` | 两跳收集与条件性第三跳 |
| `searchlib/.../tensor/hnsw_index.h` | `GlobalFilterWrapper` | SINGLE/MULTI 的过滤检查封装 |
| `searchlib/.../tensor/hnsw_single_best_neighbors.cpp` | `get_neighbors` | 数量截断与距离截断 |

## 参考

- [Vespa 文档：带过滤的近似最近邻搜索](https://docs.vespa.ai/en/approximate-nn-hnsw.html)：过滤与 HNSW 组合的两种策略及参数说明。
- [Vespa 源码：hnsw_index.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp)：`search_layer_filter_first` 与 `exploreNeighborhood` 的实现。
- [Vespa 源码：nearest_neighbor_blueprint.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/queryeval/nearest_neighbor_blueprint.cpp)：命中率估算、精确回退与目标放大的分支。

## 与主核 / AI 的关系

filter-first 是"过滤条件普遍存在"这一 AI 检索现实的直接产物：按租户、权限、时间过滤几乎每次 RAG 查询都有，而后过滤在高选择性下会把图搜索的算力全浪费在最终被丢掉的文档上。三个参数的职责必须在调参时分开看：`filterFirstThreshold` 是策略切换点（过滤有多严才值得换路），`filterFirstExploration` 是召回补偿（多探一跳找可见邻居），`postFilterThreshold` 与放大系数是目标数补偿（过滤后还能凑够几条）。给检索链路做自动化时，可以先看 `AnnStats` 里的 `nodes_visited`、`distances_computed` 与 `filter_first_heuristic_used`：若启发式没启用而延迟很高，问题在切换阈值；若启用了但召回下降，问题在探索跳数与原图可达性——两者要用不同旋钮修。
