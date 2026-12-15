---
project: vespa
feature: approximate-slack
title: 近似阈值与探索松弛：hnswApproximateThreshold等参数
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/prelude/query/NearestNeighborItem.java
    symbols: [NearestNeighborItem, hnswApproximateThreshold, hnswExplorationSlack, hnswTargetHitsMaxAdjustmentFactor, toProtobuf]
  - path: container-search/src/main/java/com/yahoo/search/query/ranking/Matching.java
    symbols: [Matching, approximateThreshold, explorationSlack, targetHitsMaxAdjustmentFactor, rankProperties]
  - path: searchlib/src/vespa/searchlib/query/tree/termnodes.h
    symbols: [NearestNeighborTerm, HnswParams, approximate_threshold, exploration_slack, target_hits_max_adjustment_factor]
  - path: searchlib/src/vespa/searchlib/attribute/attribute_blueprint_factory.cpp
    symbols: [visit, approximate_threshold, exploration_slack, target_hits_max_adjustment_factor, global_filter_lower_limit]
  - path: searchlib/src/vespa/searchlib/queryeval/nearest_neighbor_blueprint.cpp
    symbols: [set_global_filter, EXACT_FALLBACK, exploration_slack, target_hits_max_adjustment_factor, _adjusted_target_hits]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp
    symbols: [search_layer_helper, limit_dist, exploration_slack]
---

# 近似阈值与探索松弛：hnswApproximateThreshold等参数

## 先讲个场景

你给一个带过滤条件的向量查询调参，发现两件怪事。第一，过滤条件很严时，明明建了 HNSW 图，查询却走起了全量精确扫描，延迟突然跳高——原来系统判断「过滤后剩下的文档太少，走图不划算」，自己退回了精确路径。第二，图搜索会在某一步突然停下来，你以为是「凑够了 targetHits 个」，但日志显示返回数并不固定，停的时机似乎跟距离有关。这两件事分别由两个旋钮控制：`hnswApproximateThreshold` 决定「过滤命中率低到什么程度就放弃近似、退回精确」，`hnsw.explorationSlack` 决定「图搜索的候选距离比当前第 k 名差多少就停止」。再加一个 `hnsw.targetHitsMaxAdjustmentFactor` 给后置过滤时的目标放大封顶。这一页讲清楚三个参数各自落在源码的哪一处、怎么改变查询行为，以及它们共同的误区——名字像"距离阈值"，实际机制各不相同。

## 一句话职责

这组参数是 `NearestNeighborItem` 上的查询期旋钮：`hnswApproximateThreshold` 映射为全局过滤命中率下限、决定何时退回精确搜索；`hnsw.explorationSlack` 放宽图搜索 `(1+slack)*limit_dist` 的距离门槛、决定何时提前停；`hnsw.targetHitsMaxAdjustmentFactor` 给后置过滤的目标放大封顶——三者分别控制「走不走图」「走多深」「放大多少」。

## 机制是什么

### 近似阈值其实是过滤命中率下限

`hnswApproximateThreshold` 这个名字很容易望文生义成"距离阈值"，但源码里它走的是另一条线。`YqlParser` 里常量 `HNSW_APPROXIMATE_THRESHOLD = "hnsw.approximateThreshold"` 的注释写 `default 0.05`。`Matching.prepare` 把它写进排序属性 `vespa.matching.global_filter.lower_limit`——注意 key 是 `global_filter.lower_limit`，不是 `distance_threshold`。到了内容节点，`attribute_blueprint_factory.cpp` 把它填进 `NearestNeighborBlueprint::HnswParams.global_filter_lower_limit`。也就是说，它表达的是「全局过滤的命中率下限」：当过滤后的文档占比低于这个值时，图搜索的收益不足以抵消过滤开销，系统退回精确路径。理解这一点是这一页的关键——它是「是否走近似图」的开关，不是「距离多远算近邻」的闸。

### 探索松弛放宽的是动态距离门槛

`hnsw.explorationSlack`（`YqlParser` 注释 `default 0.0 (aka off)`）走的是真正的图搜索距离判据，但它不是静态阈值，而是一个放宽系数。`search_layer_helper` 每轮从候选堆取最近点，判断 `cand.distance > (1.0 + exploration_slack) * limit_dist` 成立就 break；邻居也要满足 `dist_to_input < (1.0 + exploration_slack) * limit_dist` 才会进候选堆。这里的 `limit_dist` 是当前第 `neighbors_to_find` 名的距离，随堆的收拢动态收紧。slack=0 时门槛就是 `limit_dist`，最早停；slack=0.2 时门槛放宽两成，循环会多探一批距离接近的边界候选。提前停的判据是**距离**，不是个数——凑够 k 只是把 `limit_dist` 收紧，并不终止循环。

### 目标放大系数给后置过滤封顶

`hnsw.targetHitsMaxAdjustmentFactor`（`YqlParser` 注释 `for post-filter, default 20`）只在带后置过滤时起作用。`NearestNeighborBlueprint.set_global_filter` 的 post-filtering 分支按估算命中率放大目标：`_adjusted_target_hits = min(target_hits / estimated_hit_ratio, target_hits * target_hits_max_adjustment_factor)`。前一项是「要搜多少才能在过滤后剩下 k 个」，后一项是成本封顶——命中率极低时，前者会变成天文数字，靠后者压住。三个参数放在一起看分工就清楚了：近似阈值决定走不走图，松弛决定在图上走多深，放大系数决定为过滤多搜多少。

<figure class="wiki-viz" data-viz="vespa-approx-threshold-curve" data-kind="curve-plot" data-title="近似阈值放宽时召回与耗时的权衡曲线"></figure>

## 数据结构长什么样

### 查询项上的三个 Double 旋钮

`NearestNeighborItem` 用三个 `Double` 字段保存这组参数：`hnswApproximateThreshold`、`hnswExplorationSlack`、`hnswTargetHitsMaxAdjustmentFactor`，初值都是 `null`——表示"没设，用默认"。此外还有同族的 `hnswFilterFirstExploration`、`hnswFilterFirstThreshold`、`hnswPostFilterThreshold`，分别管先过滤策略与后置过滤上限，属于相邻主题，这里只点名不展开。`toProtobuf` 逐个判断非空才写进 protobuf：`setApproximateThreshold`、`setExplorationSlack`、`setTargetHitsMaxAdjustmentFactor`。用可空 `Double` 而不是 `double` 的道理与 f32 的命中数一样：区分「用户没设」和「用户显式设了 0.0」——后者是有意义的（slack=0 表示关闭松弛），不能与缺省混为一谈。

### 从查询属性到 C++ HnswParams

这组参数有两条下发通道。其一，查询项经 `toProtobuf` 写进 `NearestNeighborTerm.HnswParams`，三个字段是 `std::optional<double> approximate_threshold / exploration_slack / target_hits_max_adjustment_factor`。其二，`Matching.prepare` 把它们写进 `rankProperties`（`vespa.matching.global_filter.lower_limit`、`vespa.matching.nns.exploration_slack`、`vespa.matching.nns.target_hits_max_adjustment_factor`），经请求上下文的 `CreateBlueprintParams` 下发。`attribute_blueprint_factory.cpp` 的 `visit` 把两条通道汇合：`hnsw_params.approximate_threshold.value_or(params.global_filter_lower_limit)`、`hnsw_params.exploration_slack.value_or(params.exploration_slack)`、`hnsw_params.target_hits_max_adjustment_factor.value_or(params.target_hits_max_adjustment_factor)`。查询项上显式设的值优先，没设就退回请求级 `CreateBlueprintParams` 的全局默认。这个 `value_or` 模式是理解参数优先级的核心：查询级覆盖 rank profile 级。

### 蓝图里的 HnswParams 与两个目标数

`NearestNeighborBlueprint` 构造时把上述旋钮拷进自己的 `_hnsw_params`，同时持有 `_target_hits` 与 `_adjusted_target_hits`（初值相等）。`_hnsw_params.exploration_slack` 与 `_hnsw_params.target_hits_max_adjustment_factor` 分别在搜索循环与目标放大处被读；近似阈值则通过 `global_filter_lower_limit` 影响 `set_global_filter` 里的算法选择。`_algorithm` 初值是 `EXACT`，在 `set_global_filter` 里可能被设为 `EXACT_FALLBACK`、`INDEX_TOP_K` 或 `INDEX_TOP_K_WITH_FILTER`——这三个标签就是这一页三组参数共同作用的结果。理解这些结构，才能解释为什幺同一份查询在不同参数下会走完全不同的代码路径。

### 请求级默认值从哪来

查询项没设旋钮时，`CreateBlueprintParams` 提供全局默认。`match_tools.cpp` 在匹配阶段调用 `ExplorationSlack::lookup(rank_properties, rank_setup.get_exploration_slack())` 与对应的 `TargetHitsMaxAdjustmentFactor::lookup`，从排序属性里读值；属性名与默认值定义在 `fef/indexproperties.cpp`：`ExplorationSlack::NAME = "vespa.matching.nns.exploration_slack"`、默认 0.00，`TargetHitsMaxAdjustmentFactor::NAME = "vespa.matching.nns.target_hits_max_adjustment_factor"`、默认 20.0。这条链把 rank profile 里的 `hnsw.explorationSlack` 一路送到 C++ 侧：`Matching.prepare` 写属性 → `match_tools.cpp` 读属性 → `CreateBlueprintParams` 持有 → `attribute_blueprint_factory.cpp` 的 `value_or` 兜底。默认值写在 C++ 常量里而不是 Java，说明即使没有 Java 容器参与（比如直接构造查询树的测试），节点侧仍有一套稳定的兜底值。

### 动态门槛 limit_dist 的维护

`search_layer_helper` 里的 `limit_dist` 不是参数，而是随搜索推进动态更新的状态。它初值是 `double` 最大值（无穷），每当 `best_neighbors` 压进一个新候选且堆超过 `neighbors_to_find` 时，弹出最差的并把 `limit_dist` 更新为新的 `top().distance`。这个"堆顶距离"就是当前第 k 名的距离，是搜索质量的实时度量。所有门槛判断都基于它乘以 `(1+slack)`：候选堆顶超过它才 break，邻居距离小于它才入堆。理解 `limit_dist` 是动态的，才能明白为什么 `explorationSlack` 不是"多搜固定步数"而是"多容忍一段相对距离"——门槛随着搜索收拢不断下降，松弛系数让下降过程慢一拍，多容纳边界候选。三个数据结构——候选优先队列 `NearestPriQ`、`best_neighbors` 堆、`limit_dist` 标量——共同实现了一次带弹性的提前停。

<figure class="wiki-viz" data-viz="vespa-approx-slack-fork" data-kind="flow-chart" data-title="距离达动态门槛提前停与继续探索的分叉"></figure>

## 怎么实现的

### 第一站：YQL 注解到查询项

`YqlParser` 解析 `{targetHits:10, hnsw.explorationSlack:0.1}nearestNeighbor(...)` 时，用常量 `HNSW_EXPLORATION_SLACK`、`HNSW_APPROXIMATE_THRESHOLD`、`HNSW_TARGET_HITS_MAX_ADJUSTMENT_FACTOR` 匹配注解名，把值填进 `NearestNeighborItem` 的对应字段。解析期不校验数值范围——负值或异常大的 slack 会一路带到节点，由后续逻辑以"门檻失效"的方式自然处理。这也是 Vespa 参数体系的一般风格：查询项只负责搬运，语义在消费端落实。

### 第二站：两条下发通道

查询项经 `toProtobuf` 把三个旋钮写进 protobuf；与此同时，`Matching.prepare` 把它们写进 `rankProperties`。为什么要两条？因为并非所有消费者都走查询树——有些全局参数（如 rank profile 里配的 `hnsw.explorationSlack`）本来就在请求属性里，节点侧可直接从 `CreateBlueprintParams` 读。两条通道在内容节点汇合，构成"查询级覆盖全局级"的优先级。

### 第三站：汇合成 HnswParams

`attribute_blueprint_factory.cpp` 的 `visit(query::NearestNeighborTerm& n)` 里，三个字段用 `value_or` 汇合：查询项 `n.get_hnsw_params()` 里有的值优先，否则用 `get_create_blueprint_params()` 的全局值。结果填进 `NearestNeighborBlueprint::HnswParams`。注意 `.global_filter_lower_limit = hnsw_params.approximate_threshold.value_or(params.global_filter_lower_limit)`——近似阈值在这里正式变成全局过滤下限，这也印证了前面"它不是距离阈值"的判断。构造完成后，蓝图把旋钮拷进 `_hnsw_params`，准备在搜索阶段消费。

### 第四站：近似阈值触发精确回退

`set_global_filter` 在 pre-filtering 情形下先数出过滤器命中数 `est_hits` 与命中率 `_global_filter_hit_ratio = hits / num_docs`。若命中率 `< _hnsw_params.global_filter_lower_limit`（即近似阈值），就把 `_algorithm` 设为 `EXACT_FALLBACK`、更新命中估计，并**不**设 `_pending_index_search`。结果：`perform_index_search` 不调图搜索，`createLeafSearch` 走 `ExactNearestNeighborIterator` 精确扫描。这就是过滤很严时延迟跳高的原因——系统判定"图里没多少可搜的，不如精确扫"，主动放弃了近似。调低近似阈值意味着更不容易触发回退、更多查询走图，耗时省但召回略降；调高则更保守，精确路径用得更多，召回稳但耗时涨。

### 第五站：松弛改变提前停的时机

`perform_top_k` 把 `_hnsw_params.exploration_slack` 传进 `find_top_k`/`find_top_k_with_filter`，最终到 `search_layer_helper`。循环每轮取候选堆顶，`cand.distance > (1.0 + exploration_slack) * limit_dist` 成立就 break；邻居距离超过同一门槛就不进候选堆。slack 越大，门槛越宽，循环走得越深、访问的节点越多。`limit_dist` 本身随 `best_neighbors` 收拢——堆满 `neighbors_to_find` 后弹出最差的，`limit_dist` 更新为新的 `top().distance`。这个"动态门槛 + 放宽系数"的组合，让提前停的判据既是距离又带弹性，而不是死板的个数。

### 第六站：放大系数封顶后过滤目标

同样在 `set_global_filter` 的 post-filtering 分支，`_adjusted_target_hits` 按 `min(target_hits / estimated_hit_ratio, target_hits * target_hits_max_adjustment_factor)` 计算。命中率低时前一项飙升，放大系数把它压在 `target_hits * factor` 以内。默认 20 意味着即使命中率只有 1%，也最多把目标放大到 20 倍，而不是 100 倍——用有限的成本换有限的召回补回。三个旋钮到此各就各位：近似阈值管回退、松弛管停的时机、放大系数管成本上限。

<figure class="wiki-viz" data-viz="vespa-approx-slack-diff" data-kind="state-diff" data-title="开松弛与不开松弛时返回集的差异对比"></figure>

## 一次操作里数据怎么变

### 解析期：旋钮留在 rank profile

设一个查询 `{targetHits:10}nearestNeighbor(embedding, q)`，rank profile 里配了 `hnsw.explorationSlack: 0.2`、`hnsw.approximateThreshold: 0.05`、`hnsw.targetHitsMaxAdjustmentFactor: 20`，并带一个命中率约 0.1 的过滤条件。解析期查询项上三个旋钮都是 `null`——用户没在 YQL 注解里写它们。`Matching.prepare` 把 rank profile 的值写进 `rankProperties`：`global_filter.lower_limit=0.05`、`nns.exploration_slack=0.2`、`nns.target_hits_max_adjustment_factor=20`。这三个属性随请求一起下发，形成查询级"全局默认"。

### 下发期：两条通道汇合

查询树经 `toProtobuf` 下发，但三个旋钮在查询项里是 null，protobuf 里不会出现对应字段。节点侧 `match_tools.cpp` 从 `rank_properties` 读出 `ExplorationSlack::lookup` 得到 0.2、`TargetHitsMaxAdjustmentFactor::lookup` 得到 20，填进 `CreateBlueprintParams`。`attribute_blueprint_factory.cpp` 的 `visit` 里，`value_or` 发现查询项 `hnsw_params` 里没有值，就退回 `params` 的全局值。若用户在 YQL 里显式写了 `hnsw.explorationSlack:0.1`，protobuf 会带上 0.1，`value_or` 就会选它——这就是查询级覆盖全局级的实际路径。

### 蓝图期：命中率决定走哪条路

`NearestNeighborBlueprint.set_global_filter` 算出过滤命中率约 0.1。它先与近似阈值 0.05 比较：0.1 > 0.05，不触发 `EXACT_FALLBACK`，保留图搜索路径。由于是后置过滤（filter 独立生效但超时后过滤），走 post-filtering 分支：`_adjusted_target_hits = min(10/0.1, 10*20) = min(100, 200) = 100`、`_pending_index_search = true`、`_algorithm` 维持 `INDEX_TOP_K` 系列。若命中率只有 0.01，低于 0.05，`_algorithm` 会变成 `EXACT_FALLBACK`、不设 pending，之后走精确扫描——这正是"过滤太严退回精确"的数据形态。

### 搜索期：slack 让边界候选进入返回集

`perform_index_search` 调 `perform_top_k`，以 `k=100`、slack=0.2 进 `find_top_k_with_filter`。`search_layer_helper` 的门槛是 `(1+0.2)*limit_dist`，`limit_dist` 随 Top-100 堆收拢。相比 slack=0，循环多探了一批距离在 1.0～1.2 倍 `limit_dist` 之间的边界候选——它们通过 `dist_to_input < (1+slack)*limit_dist` 进入候选堆，部分进入 `best_neighbors`。最后 `get_neighbors(k, distance_threshold)` 取回结果。若把 slack 调回 0，门槛收紧到 `limit_dist`，那批边界候选在入堆前就被挡掉，循环早停，耗时更省但返回集少了这段召回。一个参数改变的是 `(1+slack)` 这个乘数，影响的是搜索循环每一次入堆判断和退出判断——不是简单的"多走 N 步"，而是随 `limit_dist` 动态变化的弹性门槛。三个参数在同一查询里各管一段：阈值决定走不走图，放大系数把 k 从 10 抬到 100，松弛决定在图中多走几步。搜索结束后，`_ann_stats` 把访问节点数、距离计算数、`terminated_early` 与 `timeout_hit` 记进查询统计——通过观察这些统计字段，可以验证松弛是否真的多探了节点，以及提前停是不是由截止时间而非距离门槛触发的。若 `deadline->is_missed()` 为真，`search_layer_helper` 会直接清空 `best_neighbors` 返回，说明"停"还可能来自超时这条与松弛无关的独立路径。

## 关键取舍

**近似 vs 精确的成本换召回**：调低 `approximateThreshold` 让更多带过滤的查询留在图搜索路径上，省耗时但召回略降；调高则更频繁回退精确扫描，召回稳但延迟涨。阈值本质是"图搜索还值不值得走"的分界线，拐点取决于过滤命中率的业务分布。

**松弛的召回 vs 延迟**：slack=0 最早停、最省 CPU，但会漏掉距离略差的边界近邻；slack 调大把门槛放宽，补回这部分召回，代价是线性增长的访问量。它比"调大 targetHits"更精细——只补边界那一段，不做整体放大。

**放大封顶的成本确定性 vs 极端召回**：`target_hits_max_adjustment_factor` 越大，后置过滤时越能把命中数拉回目标，但一次查询可能放大几十倍搜索量；封顶牺牲极低命中率下的召回完整性，换取延迟可预测。

## 边界与常见误解

- **以为 hnswApproximateThreshold 是距离阈值，实际是过滤命中率下限。** 它写进 `global_filter.lower_limit`，在 `set_global_filter` 里与 `_global_filter_hit_ratio` 比较；真正的距离阈值是 `distanceThreshold`，走的是另一条 `get_neighbors(k, distance_threshold)` 的截断路径。

- **以为提前停的判据是"凑够 k 个"，实际是距离门槛。** `search_layer_helper` 在 `cand.distance > (1+slack)*limit_dist` 时 break；凑够 k 只把 `limit_dist` 更新为第 k 名的距离，并不终止循环。slack 越大越晚停。

- **以为 slack 越大越好，实际默认 0.0 就是关闭松弛。** `YqlParser` 注释写明 `default 0.0 (aka off)`；`explorationSlack` 非空才写进 rank properties。它是一次可选的召回增强，不是必调项。

- **以为放大系数对所有查询生效，实际只在 post-filtering 生效。** `_adjusted_target_hits` 只在 `set_global_filter` 的 post-filtering 分支被改写；没有后置过滤时它始终等于 `_target_hits`，放大系数不起作用。

- **以为查询项旋钮一定压过 rank profile，实际看 value_or 顺序。** `attribute_blueprint_factory.cpp` 用 `hnsw_params.xxx.value_or(params.xxx)`：查询项里有值才覆盖，没设就退回 `CreateBlueprintParams` 的全局默认。全局默认又来自 `match_tools.cpp` 对 rank_properties 的 lookup，而 `ExplorationSlack` 与 `TargetHitsMaxAdjustmentFactor` 的默认值常量写在 C++ 的 `indexproperties.cpp` 里（0.0 与 20.0）——即使完全不配 rank profile，节点侧也有确定的兜底行为，不会因缺参数而崩溃。

- **以为松弛和放大是一回事，实际作用在不同阶段。** `explorationSlack` 作用在 `search_layer_helper` 的每次入堆与退出判断，是搜索过程中的距离门槛；`target_hits_max_adjustment_factor` 作用在 `set_global_filter` 的目标计算，是搜索开始前的规模决定。一个调"走多深"，一个调"要找多少"，不能互相替代——前者补边界召回，后者补过滤后的数量缺口，二者叠加时成本会相乘，调参要一起看。

## 源码落点

| 落点 | 文件 | 作用 |
|---|---|---|
| 三个旋钮字段与序列化 | `container-search/src/main/java/com/yahoo/prelude/query/NearestNeighborItem.java` | `hnswApproximateThreshold` / `hnswExplorationSlack` / `hnswTargetHitsMaxAdjustmentFactor` |
| rank profile 下发 | `container-search/src/main/java/com/yahoo/search/query/ranking/Matching.java` | 把旋钮写进 `global_filter.lower_limit` 等属性 |
| C++ 参数结构 | `searchlib/src/vespa/searchlib/query/tree/termnodes.h` | `NearestNeighborTerm.HnswParams` 的三个 optional 字段 |
| 参数汇合 | `searchlib/src/vespa/searchlib/attribute/attribute_blueprint_factory.cpp` | `value_or` 合并查询级与全局级 |
| 回退与放大 | `searchlib/src/vespa/searchlib/queryeval/nearest_neighbor_blueprint.cpp` | `EXACT_FALLBACK` 判定与 `_adjusted_target_hits` |
| 搜索循环 | `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `search_layer_helper` 的 `(1+slack)*limit_dist` 判据 |

## 参考

- [Vespa 文档：近似最近邻搜索](https://docs.vespa.ai/en/approximate-nn-hnsw.html)
- [Vespa 文档：nearestNeighbor 查询算子](https://docs.vespa.ai/en/reference/query-language-reference.html#nearestneighbor)
- [Vespa 源码：nearest_neighbor_blueprint.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/queryeval/nearest_neighbor_blueprint.cpp)

## 与主核 / AI 的关系

这组参数是向量检索调参的"精细旋钮"，与 f31 的 `targetHits`、f32 的全局分配一起构成完整的召回-成本调节面：`targetHits` 调总量，全局分配调分片，`explorationSlack` 只补边界那一段召回，`approximateThreshold` 决定过滤场景下走不走图，`targetHitsMaxAdjustmentFactor` 给后过滤的成本封顶。在 AI 检索与 RAG 场景里，过滤条件普遍存在（按租户、时间、标签过滤），这三个参数决定了"过滤后还能不能吃到 HNSW 图的性能红利"——理解它们的真实落点，才能解释为什么某些带过滤的查询突然变慢，以及应该在哪个旋钮上动手。
