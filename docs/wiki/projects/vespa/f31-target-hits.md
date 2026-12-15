---
project: vespa
feature: target-hits
title: targetHits：每节点目标命中数与探索深度
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/prelude/query/NearestNeighborItem.java
    symbols: [NearestNeighborItem, targetHits, totalTargetHits, minTargetHits, resolveTargetHits, hnswExploreAdditionalHits]
  - path: container-search/src/main/java/com/yahoo/prelude/query/SerializationContext.java
    symbols: [SerializationContext, contentShareOf]
  - path: searchlib/src/vespa/searchlib/queryeval/nearest_neighbor_blueprint.cpp
    symbols: [NearestNeighborBlueprint, perform_top_k, _adjusted_target_hits, _distance_heap, explore_additional_hits]
  - path: searchlib/src/vespa/searchlib/queryeval/nearest_neighbor_blueprint.h
    symbols: [HnswParams, exploration_slack, target_hits_max_adjustment_factor]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp
    symbols: [top_k_candidates, search_layer_helper, exploration_slack, limit_dist, get_neighbors]
---

# targetHits：每节点目标命中数与探索深度

## 先讲个场景

你在 YQL 里写 `{targetHits:10}nearestNeighbor(embedding, q)`，请求发到容器，容器把这句翻译成查询树下发到每个内容节点。每个内容节点各自持有一份 HNSW 图的局部副本，它会从入口层往下逐层游走，最终在第 0 层收拢一批近邻返回。问题来了：节点怎么知道要收多少个？收 1 个就停，还是把整个图翻一遍？这就是 `targetHits` 回答的问题——它是「每个内容节点要吐出多少个近邻」的声明。你写 10，核内就把「找到 10 个」当成搜图的停止目标之一。但这里藏着两个反直觉的地方，值得先摆出来。第一，`targetHits` 不是全局总数，而是**单节点**目标；你往后写多少分片，每个节点都各自按这个数收。第二，它也不是「精确返回 10 个」——它是一个提示，真实返回可能更多也可能更少，图探索的深度与它相关，但被若干旋钮共同调节。这一页就顺着 `targetHits` 从 YQL 注解走到核内的 `search_layer_helper`，把它怎么决定探索深度、什么时候被放大、放大后代价怎么涨讲清楚，并顺带说明 `totalTargetHits` 与 `minTargetHits` 这对兄弟参数在跨节点分配里的位置（它们负责「总数怎么摊」，但摊完落到每个节点上，最终还是变成这一页讲的 per-node 目标数）。

## 一句话职责

`targetHits` 是 `NearestNeighborItem` 上声明「每个内容节点期望返回多少近邻」的查询参数：它在序列化期经 `resolveTargetHits` 决定写进 protobuf 的 `targetNumHits`，在内容节点转成 `NearestNeighborBlueprint` 的 `_target_hits`，再作为 `perform_top_k` 的 k 与探索预算的基准，驱动 HNSW 图收拢候选。

## 机制是什么

### 从注解到一个整数

`NearestNeighborItem` 把 `targetHits` 存成一个 `Integer`，初值 `null`。`YqlParser` 遇到 `{targetHits:10}` 这样的注解时把它填进项，序列化时由 `resolveTargetHits` 决定真正写出去的数。这段逻辑很短，但把三种情况分得很干净：若显式设了 `targetHits`，直接返回它；否则必须有 `totalTargetHits`，不然抛 `IllegalStateException("targetHits or totalTargetHits must be set before this is serialized")`；若有总数，就取 `minTargetHits`（没设则默认 100，注释写明「确保至少有一些探索」），返回 `Math.max(minTargetHits, context.contentShareOf(totalTargetHits))`。换句话说，节点最终收到的那个整数，要么是你手写的单节点目标，要么是「全局总数按内容份额摊到本节点、再被保底数兜住」的结果。

### 内容份额是什么

`resolveTargetHits` 的第二个参数是一个 `SerializationContext`，它持有 `contentShare`——「当前查询在本节点上要查的内容占整个查询组全部内容的比例」。工具方法 `contentShareOf(value)` 的实现是 `(int)Math.ceil(value * contentShare)`：直接乘份额再向上取整。为什么要向上取整而不是四舍五入？因为 NearNeighbor 是召回场景，宁可每节点多报一点，也不要因为取整把目标数压到不够。这里埋着一个关键事实：`targetHits` 与 `totalTargetHits` 二选一，且这个选择在下发前就被 `ValidateNearestNeighborSearcher` 校验过——两者都设会报「cannot have both targetHits and totalTargetHits set」，意为容器不允许你同时给出单节点目标与全局总数，因为那样两套分配口径会互相打架。

### 落到内容节点变成什么

序列化的产物是 protobuf 的 `QueryTreeItem`，其中 `NearestNeighborItem.toProtobuf` 调 `setTargetNumHits(resolveTargetHits(context))` 与 `setAllowApproximate(...)`。到了内容节点，`proto_tree_converter.hpp` 把项转成 `NearestNeighborTerm`，`attribute_blueprint_factory.cpp` 的 `visit` 再把它构造为 `NearestNeighborBlueprint`，构造函数把 `n.get_target_num_hits()` 存进 `_target_hits`，同时让 `_adjusted_target_hits = target_hits`（初值相同），并用 `target_hits` 构造 `_distance_heap`。也就是说，从这一刻起，「要找多少」变成了蓝图内部的一个整数，后续所有探索预算都以它为锚。

### 它不是一个硬承诺

`NearestNeighborTerm` 的类注释写得很直白：Target num hits (K) is a hint to how many neighbors to return，实际返回可能更多，也可能在查询结果少时更低。为什么不能硬承诺？因为 HNSW 是近邻图，候选的数量与质量取决于图的连通性、过滤条件、探索松弛与截止时间；强行凑满只会返回一堆不相关的点。Vespa 的做法是把 `targetHits` 当作「目标规模」而非「精确个数」，让探索围绕它展开，再由距离阈值与过滤做最后截断。理解这一点，才能理解为什幺后面会有 `_adjusted_target_hits` 这个「放大后的目标数」——它不是另一套目标，而是同一目标在特定条件下被推导出的探索规模。

<figure class="wiki-viz" data-viz="vespa-targethits-node-state" data-kind="collection-state" data-title="targetHits 摊到各节点后的目标命中数状态"></figure>

## 数据结构长什么样

### 查询项里的三个命中数字段

`NearestNeighborItem` 有三个与命中数相关的字段：`targetHits`（单节点目标，`Integer`，可空）、`totalTargetHits`（全局总数，`Integer`，可空）、`minTargetHits`（保底数，`Integer`，可空）。三者的关系是互斥加保底：前两个必填其一，第三个只在前两个里的 `totalTargetHits` 起作用时才参与计算。默认保底值 100 硬编码在 `resolveTargetHits` 里，而不是作为字段初值——这保证了「用 `targetHits` 时不会莫名多出 100 的影子」，只有走全局分配路径时保底才出现。这一设计把「单节点显式声明」与「全局分配」两条路径彻底分开，避免默认值串味。三个字段都被 `encode` / `toProtobuf` 按同一种口径写进序列化流，接收端再根据是否为空重建意图：空 `targetHits` 表示「请用全局口径」，空 `totalTargetHits` 且空 `targetHits` 则是不合法，在容器侧就被拦下。

### 蓝图里的 _target_hits 与 _adjusted_target_hits

`NearestNeighborBlueprint` 有两个紧跟命中数的成员：`_target_hits`（原始目标，来自查询项）与 `_adjusted_target_hits`（调整后目标，构造时与原始值相等）。二者分离的意义在后面显现：当查询带后置过滤（post-filtering）时，命中率很低，若仍按原始 k 搜图，真正通过过滤后剩下的结果会远少于 k。于是蓝图在 `set_global_filter` 里按估算命中率把目标放大。另一个相关结构是 `_distance_heap`，它在构造时以 `target_hits` 为容量，用于精确路径（非图路径）上维护 Top-k 堆，并对堆设了距离阈值。堆里的元素按距离排序，插入一个新候选时若超过阈值就直接拒绝，若堆满则弹出最差的一个——这与 HNSW 图侧 `best_neighbors` 的维护逻辑相似，但作用在不同的搜索路径上。

### HnswParams 携带的探索旋钮

`NearestNeighborBlueprint::HnswParams` 是一组旋钮的集合，其中与探索预算直接相关的有 `explore_additional_hits`（额外的探索命中数，即 HNSW 文献里的 ef）与 `target_hits_max_adjustment_factor`（放大系数上限，防止后置过滤把目标放得过大）。构造蓝图时这些值从 `NearestNeighborTerm` 的 `hnsw_params` 逐项拷贝；若查询项没给，则由 `attribute_blueprint_factory.cpp` 用请求上下文里的 `CreateBlueprintParams` 兜底。这一层结构说明：`targetHits` 决定「要多少」，HnswParams 决定「为了这些要多探多少」，两者分工明确。同组旋钮里还有 `distance_threshold`（距离阈值）、`global_filter_lower_limit` / `global_filter_upper_limit`（过滤命中率上下限）、`filter_first_upper_limit` / `filter_first_exploration`（先过滤策略的开关与预算）、`prefetch_tensors`（是否预取向量）；它们与命中数一起决定一次图搜索的形态，但只有 `explore_additional_hits` 直接与 k 相加形成探索上限。

### 图搜索侧的两个数字

真正搜图时，`perform_top_k` 以 `k = _adjusted_target_hits` 作为返回目标，以 `k + _hnsw_params.explore_additional_hits` 作为 `explore_k`。再往下，`top_k_candidates` 调 `search_layer` 时传入的 `neighbors_to_find` 是 `std::max(k, explore_k)`——也就是取两者里较大的那个作为「候选堆的容量」。这意味着探索深度实际上由 `explore_additional_hits` 主导，而 `targetHits` 是它的地基：你把 `targetHits` 从 10 调到 100，探索预算也跟着从 `10+ef` 抬到 `100+ef`。这一比例关系是理解「调大不是免费」的入口。另一处细节是 `top_k_candidates` 从 `_graph.get_entry_node()` 取入口，若 `entry.nodeid == 0` 说明图里还没有入口点，直接返回空的结果集——此时无论 `targetHits` 写多大都不会有候选，因为图上无可游走的起点。

<figure class="wiki-viz" data-viz="vespa-targethits-recall-curve" data-kind="curve-plot" data-title="targetHits 放大时探索量、召回与耗时的权衡曲线"></figure>

## 怎么实现的

### 第一站：YQL 注解到项的字段

整条链路的起点是 `YqlParser.buildNearestNeighbor`。它解析 `{targetHits:10}nearestNeighbor(...)` 的节点，把注解值填进 `NearestNeighborItem`。`targetHits` 在项里只是一个 `Integer` 字段，没有单位、没有上下限——校验留给下游。注解被读成整数后写入项，项本身不判断它是否合理。这与 `NearestNeighborItem` 的整体设计一致：它是一个数据结构，不是校验器；校验集中在 `ValidateNearestNeighborSearcher`。

### 第二站：序列化期的 resolveTargetHits

`NearestNeighborItem.encode` 调用 `IntegerCompressor.putCompressedPositiveNumber(resolveTargetHits(context), buffer)`，把结果压缩写进栈转储；`toProtobuf` 则调用 `builder.setTargetNumHits(resolveTargetHits(context))`。两个序列化通道都经过同一个 `resolveTargetHits`，保证栈转储与 protobuf 两条路径算出的目标数一致。这是个容易被忽略的设计点：Vespa 同时支持旧的栈转储协议与新的 protobuf 协议，若两条路径各自算一遍，很容易因取整方式不同产生偏差；统一到同一个私有方法就把风险消除了。

### 第三站：resolveTargetHits 的三分支

`resolveTargetHits` 的实现只有几行，却是最值得逐字读的代码。第一分支：`if (targetHits != null) return targetHits;`——显式设了就用它，完全绕过全局分配与保底。第二分支：若 `targetHits` 为 null 且 `totalTargetHits` 也为 null，抛异常，说明「必须先设一个」。第三分支：既然有 `totalTargetHits`，就取 `minTargetHits`（为 null 则 100），返回 `Math.max(minTargetHits, context.contentShareOf(totalTargetHits))`。这里的 `Math.max` 是保底语义的核心：全局摊下来的份额可能很小（比如 3 个节点摊 100 只剩 33，或某节点只占 1% 份额摊到 1），保底数把它托到至少 100，避免小分片探索过浅。正是这个分支，把 f32 要讲的「多节点命中分配」与这一页的 per-node 目标连接起来——分配完成后，落到每个节点上的仍是一个 per-node 的整数，走的是同一条下游链路。

### 第四站：校验器挡住非法组合

在容器下发之前，`ValidateNearestNeighborSearcher` 用 `NNVisitor.validate` 检查命中数相关的组合：`targetHits` 与 `totalTargetHits` 不能同时设；不能两者都缺；`targetHits` 与 `totalTargetHits` 都必须 ≥1；若同时给了 `totalTargetHits` 与 `minTargetHits`，前者不能小于后者。这组校验把「两个口径混用」「负数或零」「保底反超总数」三类常见手误挡在查询发出之前。它解释了为什么 `resolveTargetHits` 可以放心地假设输入合法——上游已经把门守住了。`minTargetHits` 的语义也因此清晰：它是全局分配路径下的**下限**，不是独立的第三个目标口径。

### 第五站：蓝图构造与初值相等

到了内容节点，`NearestNeighborBlueprint` 构造函数接收 `target_hits`、`approximate` 与 `hnsw_params`。它把 `_target_hits` 与 `_adjusted_target_hits` 都设为 `target_hits`，用 `target_hits` 构造 `_distance_heap`，并把 `hnsw_params` 里的旋钮逐项拷进自己的 `_hnsw_params`。此刻两个目标数相等，说明没有过滤时不需要调整。构造函数还调 `_distance_heap.set_distance_threshold(_hnsw_params.distance_threshold)`，把距离阈值设进精确路径的堆——这是另一道截断，与 `targetHits` 共同决定最终返回数。

### 第六站：后置过滤把目标放大

`set_global_filter` 是 `_adjusted_target_hits` 唯一会被改写的场合。在 post-filtering 分支里，注释写明目标是「让 targetHits 个命中暴露给第一阶段排序」，做法是按查询的估算命中率放大：`_adjusted_target_hits = std::min(target_hits / estimated_hit_ratio, target_hits * target_hits_max_adjustment_factor)`。前一项是「要搜多少才能在过滤后剩下 k 个」，后一项是成本封顶——乘上放大系数上限，防止命中率极低时把目标放成天文数字。这段逻辑把 `targetHits`、命中率与成本上限三者绑在一起：过滤越严，放大越强，但强到 `target_hits_max_adjustment_factor` 倍就停。这正是「调大不是免费」的制度化的版本——系统自己也会为了凑够 k 而放大探索，但有上限。

### 第七站：perform_top_k 定下 k 与 explore_k

`perform_top_k` 以 `uint32_t k = _adjusted_target_hits` 起手，然后分三条路径。带 lazy filter 且活跃时，构造可能的 `FallbackFilter`，以 `k` 为目标、`k + explore_additional_hits` 为探索上限调 `find_top_k_with_filter`；只有 global filter 活跃时，走另一分支的 `find_top_k_with_filter`；完全没有过滤时，调 `nns_index->find_top_k(stats, k, df, k + explore_additional_hits, exploration_slack, prefetch_tensors, doom, distance_threshold)`。三条路径都把 `k` 作为返回目标、`k + explore_additional_hits` 作为探索预算——这是 `targetHits` 驱动探索深度的最直接证据。算法标签 `_algorithm` 相应设为 `INDEX_TOP_K_WITH_FILTER` 或 `INDEX_TOP_K`，而若没有 pending index search（例如估算命中率过低触发 `EXACT_FALLBACK`），`createLeafSearch` 会退回 `ExactNearestNeighborIterator`，用 `_distance_heap` 做精确扫描。

### 第八站：find_top_k 到 top_k_candidates

`find_top_k` 先 `_graph.make_guard()` 拿到图的一致性快照，再调 `top_k_by_docid`。后者用 `std::max(k, explore_k)` 作为 `top_k_candidates` 的 k——注意这里取的是返回目标与探索上限中的较大值，也就是 `explore_additional_hits > 0` 时实际候选堆容量等于 `k + explore_additional_hits`。`top_k_candidates` 从 `_graph.get_entry_node()` 取入口点，若 `entry.nodeid == 0` 说明图为空直接返回空集；否则从最高层往第 1 层逐层 `find_nearest_in_layer` 下降，把每层最近点作为下一层入口，最后把入口点压进 `best_neighbors`，在第 0 层调用 `search_layer`。这一「高层导航、底层收拢」的结构说明 `targetHits` 只在第 0 层的收拢阶段影响候选数量——高层导航只找单点最近邻，不看 k。

### 第九站：search_layer_helper 的停止判据

`search_layer_helper` 是探索循环本体。它维护一个 `NearestPriQ candidates`（按距离排序的优先队列，待扩展）与一个 `best_neighbors`（当前最近的 k 个）。`limit_dist` 初值为 `double` 最大值，表示「还不知道门槛」。循环里每次取 `candidates.top()`，先看 `cand.distance > (1.0 + exploration_slack) * limit_dist` 是否成立——成立就 `break`，这是探索的提前停止判据：待扩展点已经比当前第 k 名的距离乘以松弛系数还差，继续扩展不会改善 Top-k。弹出的候选通过 `_graph.get_link_array` 取邻接表，逐邻居检查有效性、去重（visited.try_mark），算距离 `dist_to_input`，若 `dist_to_input < (1.0 + exploration_slack) * limit_dist` 才放进 `candidates`；若同时 `dist_to_input < limit_dist` 且通过过滤，就压进 `best_neighbors`。当 `best_neighbors.size() > neighbors_to_find` 时弹出最差的一个，并把 `limit_dist` 更新为新的 `top().distance`。这段循环揭示一个关键事实：**停止判据是距离（`limit_dist`），不是个数**——个数只决定堆的容量与 `limit_dist` 何时被收紧；`exploration_slack` 则把门槛放宽 `(1+slack)` 倍，slack 越大，越晚停，探索越深。这正是 f33 要讲的「探索松弛」，但它与 `targetHits` 在这里交汇：`neighbors_to_find` 越大，`limit_dist` 收紧得越慢，循环自然越长。

### 第十站：get_neighbors 的最后截断

探索结束后，`top_k_by_docid` 调 `candidates.get_neighbors(k, distance_threshold)` 取回恰好 k 个（不足则取全部），再按 docid 排序。距离阈值在这里做最后一道闸：超过阈值的候选被丢弃，所以返回数可能少于 `targetHits`。这说明 `targetHits` 是「上界意图」而非「硬保证」——图探索给了候选池，阈值与过滤再做减法。把 f33 会讲的 `distanceThreshold` 与这一页的目标数放在一起看，就理解了为什么页面开头要强调「hint」二字。

### 第十一站：为什么小分片要保底

把链路从头到尾串起来：`targetHits` 给出 per-node 目标 → `resolveTargetHits` 在序列化期定下这个数 → protobuf 转成 `NearestNeighborTerm._target_num_hits` → 蓝图持有 `_target_hits` 并可能放大为 `_adjusted_target_hits` → `perform_top_k` 用 k 与 k+ef 驱动搜图 → `search_layer_helper` 以 `limit_dist` 与松弛系数决定何时停。在这个链条里，「保底」只出现在序列化期（全局分配路径的 `Math.max(minTargetHits, ...)`）：它保证每个内容节点，无论内容份额多小，都至少探索 100 个目标对应的深度。没有这个保底，一个占 1% 份额的分片按 `contentShareOf(100)=1` 只搜 1 个近邻，归并到全局时这部分召回几乎为零。保底把小分片从「几乎不搜」拉回「至少像样地搜」，这就是它存在的全部理由。

### 第十二站：调大 targetHits 的真实代价

从 `neighbors_to_find = max(k, k+ef)` 可以看出，`targetHits` 每加一，`explore_additional_hits` 不变的话，候选堆容量就加一，`limit_dist` 收紧更慢，`search_layer_helper` 的循环轮数近似线性增长；每一轮都要遍历邻接表、算距离、写堆。同时 `_distance_heap` 的容量也按 `targetHits` 增长，精确路径的扫描成本同比上升。因此「把 targetHits 从 10 调到 100」换来的召回稳定性提升，是用近似线性的耗时增长买的。这个线性关系在图探索与精确扫描两条路径上都成立，是调参时最该记住的成本模型：它不是一次性开销，而是按查询次数持续累积的 CPU 成本。

### 第十三站：构造期就把旋钮固化进蓝图

回看 `NearestNeighborBlueprint` 的构造函数，会发现命中数之外的旋钮也在这里一次性固化。`_hnsw_params` 的初始化列表逐项从 `hnsw_params` 拷贝：`explore_additional_hits`、`global_filter_lower_limit`、`global_filter_upper_limit`、`filter_first_upper_limit`、`filter_first_exploration`、`exploration_slack`、`prefetch_tensors`、`target_hits_max_adjustment_factor`；`distance_threshold` 要先经 `convert_distance_threshold(hnsw_params.distance_threshold, *_distance_calc)` 转换——因为距离阈值是用户空间的值，而不同距离度量（欧氏、内积、余弦）的换算口径不同，必须借距离计算器转成核内可比的值。构造函数还调 `_distance_heap.set_distance_threshold(_hnsw_params.distance_threshold)`，把同一阈值设进精确路径的堆。最后 `setEstimate(HitEstimate(est_hits, false))` 用总文档数作初始命中估计。这些动作都在构造期完成，执行期只读不再改——这保证了同一蓝图的搜索行为稳定，不会因查询执行中的状态变化而漂移。

### 第十四站：perform_index_search 用 deadline 记账

`perform_index_search` 是图搜索的实际调用点，它围绕 `perform_top_k` 做了一层计时与统计。进入时先把 `_ann_stats.time_allocated` 设为 `deadline.time_left()`——这是搜索「分到」的时间预算；然后开 `vespalib::Timer`，调 `perform_top_k`，结束后把 `timer.elapsed()` 记进 `_ann_stats.time_used`。更关键的是 `_ann_stats.terminated_early = deadline.was_missed()`：若搜索因截止时间提前中断，这个标志为真；`timeout_hit` 还要再看 `deadline.type() == vespalib::Deadline::TIMEOUT` 才算数。调用完 `_pending_index_search = false`，最后 `_ann_stats.flush(setup_stats)` 把统计冲刷到查询级的 `QuerySetupStats`。这些字段解释了为什么「调大 targetHits」的风险不只是慢——它可能直接撞上 deadline，让搜索提前中断，返回的候选比目标少，且统计里留下 `terminated_early`/`timeout_hit` 的痕迹。运维排查 ANN 查询质量问题时，正是看这些字段判断「是图没搜够，还是时间不够」。

### 第十五站：算法标签决定走迭代器还是精确扫描

`_algorithm` 字段贯穿整个蓝图生命周期。构造时是 `EXACT`；`set_global_filter` 里可能被设为 `EXACT_FALLBACK`；`perform_top_k` 三条路径分别设为 `INDEX_TOP_K_WITH_FILTER` 或 `INDEX_TOP_K`。`createLeafSearch` 据此分派：`INDEX_TOP_K_WITH_FILTER` 与 `INDEX_TOP_K` 走 `NnsIndexIterator::create(tfmd, _found_hits, _distance_calc->function())`，直接把图搜索已经找到的命中包装成迭代器；其余标签走 `ExactNearestNeighborIterator::create(...)`，传 `_distance_heap`、全局过滤器与 `matching_phase != FIRST_PHASE`，在文档上逐个精确算分。这条分派把「近似图路径」与「精确扫描路径」彻底分开：`targetHits` 只在前者里驱动 `explore_k` 与候选堆；后者用的是容量等于 targetHits 的 `_distance_heap`。`visitMembers` 把这些内部状态全部暴露出来——`target_hits`、`adjusted_target_hits`、`algorithm`、`top_k_hits` 以及一整组参数——供查询追踪与诊断使用。读这些字段就能还原一次查询「想要多少、实际放大到多少、走了哪条路、返回多少」的完整故事。

### 第十六站：候选去重与向量预取

`search_layer_helper` 的循环里还有两处影响成本但容易被忽略的细节。其一是 `VisitedTracker visited(nodeid_limit, estimated_visited_nodes)`：每个节点通过 `visited.try_mark(neighbor_nodeid)` 去重，已访问过的邻居直接跳过，避免同一个节点在图的多条路径上被反复计算距离。`estimated_visited_nodes` 作为初始容量提示，减少哈希表扩容开销。其二是 `prefetch_tensors` 开关：取邻接表时先把邻居的元数据收进 `neighbor_link_metas`，若开关打开，再对每个邻居调 `prefetch_vector(_vectors, link.neighbor_docid)` 批量预取向量，把随机内存访问变成可流水化的预取序列。这两处都不改变 `targetHits` 的语义，却直接决定「同样探索 N 个候选要花多少 CPU」——调大 targetHits 让循环更长，去重与预取的质量就更能放大或缓解成本差异。理解它们，才能明白为什么「线性增长」是近似而非精确：常数因子由这些实现细节决定。

<figure class="wiki-viz" data-viz="vespa-targethits-explore-machine" data-kind="step-machine" data-title="核内探索不足目标数时继续放宽推进的过程"></figure>

## 一次操作里数据怎么变

### 容器组装阶段：一个整数与两个空字段

跟随一次 `{targetHits:10}nearestNeighbor(embedding, q)` 的生命周期看数据形态的变化。容器组装阶段，`YqlParser.buildNearestNeighbor` 把注解读进项，`NearestNeighborItem` 里此刻是 `targetHits=10`、`totalTargetHits=null`、`minTargetHits=null`。另外两个与探索相关的字段 `hnswExploreAdditionalHits=0`、`approximate=true` 也一并就位。这个阶段的目标数只是一个待序列化的 `Integer`，还没有被任何份额计算碰过。校验器 `ValidateNearestNeighborSearcher` 随后扫一遍：确认 `targetHits` 与 `totalTargetHits` 没有同时设、值 ≥1、查询特征 `query(q)` 存在且是一维索引张量、`embedding` 是类型兼容的属性字段——任何一项不满足就返回错误结果，查询不下发。

### 序列化阶段：resolveTargetHits 定下最终整数

`resolveTargetHits` 看到 `targetHits` 非空，直接返回 10。`encode` 用 `IntegerCompressor.putCompressedPositiveNumber(10, buffer)` 把它压进栈转储；`toProtobuf` 则用 `builder.setTargetNumHits(10)` 与 `setAllowApproximate(true)` 写进 protobuf。两条通道都经过同一个 `resolveTargetHits`，所以无论容器与内容节点之间走旧协议还是新协议，写出去的目标数都是 10。这一点在多节点场景尤其重要：`SerializationContext` 为每个目标节点单独构造，`contentShare` 不同，`contentShareOf` 的结果就不同——同一份查询树被序列化成 N 份，每份带不同的 `targetNumHits`，这正是「全局总数按节点摊」在协议层的落点。

### 内容节点阶段：项转成蓝图

内容节点收到 protobuf 后，`proto_tree_converter.hpp` 的 `handle` 把 `ItemNearestNeighbor` 转成 `NearestNeighborTerm`，带上 `query_tensor_name` 与 `target_num_hits`。`attribute_blueprint_factory.cpp` 的 `visit` 按张量名从请求上下文取出查询张量，构造距离计算器，再以 `n.get_target_num_hits()`、`n.get_allow_approximate()` 与一组 `hnsw_params` 构造 `NearestNeighborBlueprint`。蓝图里 `_target_hits=10`、`_adjusted_target_hits=10`、`_distance_heap` 容量 10，算法标签 `_algorithm=EXACT`（初值）。这一刻数据从「查询项里的字段」变成了「蓝图内部的成员」，后续加工都在蓝图内进行。

### 过滤放大阶段：10 变成 100

若查询带后置过滤且命中率估算为 0.1、放大系数上限 20，`set_global_filter` 的 post-filtering 分支把目标改写：`_adjusted_target_hits = min(10/0.1, 10*20) = min(100, 200) = 100`。同时 `est_hits` 被压到 `min(总文档数, 100)`，`_pending_index_search` 置为 true，`setEstimate` 更新命中估计。若过滤器命中率低于 `global_filter_lower_limit`，则走 `EXACT_FALLBACK`：不放蓝图搜索，退回精确迭代器。这段说明同一个 `targetHits=10` 在不同过滤条件下会被推导成完全不同的探索规模，甚至完全换一条搜索路径。

### 搜图与截断阶段：目标数被消费

`perform_index_search` 计时后调 `perform_top_k`，取 `k=100`、`explore_k=100+ef`；`top_k_by_docid` 用 `max(k, explore_k)` 作候选堆容量；`top_k_candidates` 从入口层逐层下降，第 0 层 `search_layer_helper` 把 `limit_dist` 从无穷大逐步收紧为第 100 名的距离，循环在候选距离超过 `(1+slack)*limit_dist` 时停止。最后 `get_neighbors(100, distance_threshold)` 截掉超阈值的，按 docid 排序返回。`_ann_stats` 把访问节点数、计算距离数、是否提前终止记进查询统计。注意这条链上，用户写的 10 只在最初几步原样出现，之后被放大、被加到 ef、被 max、被阈值削减——所谓「目标命中数」是一个沿途不断被加工的意图，而非最终返回个数。

## 关键取舍

**显式单节点目标 vs 全局分配**：`targetHits` 给你对单节点探索量的精确控制，代价是你必须自己知道分片规模、按节点数手动估算总数；`totalTargetHits` 让 Vespa 按 `contentShare` 自动摊，还带保底，代价是你放弃了「每个节点必须恰好搜这么多」的确定性——摊不匀时各节点目标不同，最终结果依赖归并。选哪个取决于你更在意可控性还是省事。

**放大以补召回 vs 成本封顶**：后置过滤场景下把目标按命中率放大，能把过滤后剩余的命中数拉回 k，但每放大一倍就多近一倍的探索成本；`target_hits_max_adjustment_factor` 用封顶换取成本确定性，放弃的是极低命中率下的召回完整性——宁可少召回，也不让一次查询拖垮节点。

**提前停止 vs 穷尽探索**：`search_layer_helper` 用 `(1+slack)*limit_dist` 做停止判据，slack=0 时最早停、最省 CPU，但可能错过距离略差的真实近邻；slack 调大则多探一些边界候选、换回一点召回，代价是线性增长的耗时。这是速度与召回的经典权衡，Vespa 把它做成一个可调旋钮而非写死策略。

## 边界与常见误解

- **以为 targetHits 是全局总数，实际它是单节点目标。** 每个内容节点都按这个值各自收近邻，最终全局结果是各节点返回归并后的 Top-k；写 `targetHits:10` 在 5 分片部署里意味着最多 50 个候选被归并，不是总共 10 个。

- **以为返回数恰好等于 targetHits，实际它是 hint。** 类注释明说实际返回可能更多（图探索给出的候选超过 k）或更少（图连通性不足、距离阈值截断、过滤后不足）。把它当精确个数会在断言里踩坑。

- **以为 minTargetHits 是第三个目标口径，实际它只是全局分配的下限。** 只有走 `totalTargetHits` 路径时它才参与 `Math.max`；显式写 `targetHits` 时它被完全忽略。同时设 `targetHits` 与 `totalTargetHits` 会被校验器直接拒绝。

- **以为探索深度由 targetHits 单独决定，实际 explore_additional_hits 才是主导。** `neighbors_to_find = max(k, k+ef)`，ef 通常远大于 k，是它把候选堆撑大；`targetHits` 是地基，但真正让你「多探多少」的是 `hnsw.exploreAdditionalHits`。

- **以为停止判据是「凑够 k 个就停」，实际是距离门槛。** `search_layer_helper` 在候选距离超过 `(1+slack)*limit_dist` 时 break；凑够 k 只是收紧了 `limit_dist`，若 slack 较大，循环还会继续探一批距离接近的边界候选。

- **以为调大 targetHits 只影响返回个数，实际它同时抬高 CPU 成本。** 候选堆容量、距离计算次数、`_distance_heap` 扫描量都随 k 近似线性增长；在深度分页或高并发场景里，盲目调大是常见的延迟来源。

## 源码落点

| 落点 | 文件 | 作用 |
|---|---|---|
| 查询项字段与序列化 | `container-search/src/main/java/com/yahoo/prelude/query/NearestNeighborItem.java` | `targetHits` / `totalTargetHits` / `minTargetHits` 三个字段与 `resolveTargetHits` 的三分支 |
| 内容份额计算 | `container-search/src/main/java/com/yahoo/prelude/query/SerializationContext.java` | `contentShareOf` 的乘份额加向上取整 |
| 组合校验 | `container-search/src/main/java/com/yahoo/search/searchers/ValidateNearestNeighborSearcher.java` | 互斥、下限、保底不反超总数 |
| 蓝图构造与放大 | `searchlib/src/vespa/searchlib/queryeval/nearest_neighbor_blueprint.cpp` | `_target_hits` / `_adjusted_target_hits` / `perform_top_k` |
| 探索循环 | `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `top_k_candidates` / `search_layer_helper` / `get_neighbors` |

## 参考

- [Vespa 文档：nearestNeighbor 查询算子](https://docs.vespa.ai/en/reference/query-language-reference.html#nearestneighbor)
- [Vespa 文档：近似最近邻搜索与 targetHits](https://docs.vespa.ai/en/approximate-nn-hnsw.html)
- [Vespa 源码：NearestNeighborItem.java](https://github.com/vespa-engine/vespa/blob/master/container-search/src/main/java/com/yahoo/prelude/query/NearestNeighborItem.java)

## 与主核 / AI 的关系

`targetHits` 是向量检索这条主链上「用户意图 → 核内预算」的转换器：它把应用层的「我要几个近邻」翻译成 HNSW 搜图循环的候选堆容量与停止门槛。往上，它和 `totalTargetHits`/`minTargetHits` 共同承接多节点部署的分配问题；往下，它与 `hnsw.exploreAdditionalHits`、`exploration_slack`、`distanceThreshold` 一起决定一次图搜索走多深、何时停、最终返回多少。在 AI 检索（RAG、语义搜索、推荐召回）里，`targetHits` 是检索侧最直接的可调旋钮——调大它意味着给重排阶段喂更多候选、召回更稳，但查询延迟与 CPU 成本同步上涨，这正是一页讲透它的工程价值所在。
