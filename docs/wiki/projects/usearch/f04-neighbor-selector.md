---
project: usearch
feature: neighbor-selector
title: 邻居选择器：多样性剪枝与最近优先
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/basic/ram_index.hpp
    symbols: [keep_closest_t, keep_diverse_t, fill_selection, a_selector, staged_distances, selected_neighbors, place_, back_link_one_]
  - path: include/usearch/utilities/types.hpp
    symbols: [connectivity_32_k, traversal_stats_t]
---

# 邻居选择器：多样性剪枝与最近优先

## 先讲个场景

往图索引里插一个新节点时，最后一步是给它挑几个邻居连上边。最直觉的做法是「挑距离最近的 32 个」——把游走评分出来的候选按距离升序排好，取前 32 个就是了。短边确实让查询更快收敛，但会埋下一个隐患：如果这 32 个邻居全都挤在查询点附近的同一个小簇里，从这个节点出发的游走就永远走不出这个簇，图的另一头即使有更近的点也到不了。图索引要的不只是「近」，还要「连得出去」——需要一些指向远方的长边把不同区域缝起来。

usearch 把这件事做成一次调用的入参：同一个 selector 概念，既有 `keep_closest_t`（朴素最近优先，不剪枝），也有 `keep_diverse_t`（相对邻域剪枝：一个候选只有在「比每个已保留邻居更靠近查询」时才留下）。前者保精度，后者保连通，都是一次调用就能切换的策略。插入的 `place_` 和反连的 `back_link_one_` 都调用同一个 selector，因此「选邻居」这条规则贯穿建图始终。这一页就讲清两种策略的判据、剪枝的实现、以及为什么多样性剪枝的成本是候选数的平方。

<figure class="wiki-viz" data-viz="usearch-selector-graph-relate" data-kind="graph-relate" data-title="keep_diverse_t 剪枝前后的邻居分布：留下彼此离得远的，丢掉躲在已留邻居身后的"></figure>

## 一句话职责

`keep_closest_t` 与 `keep_diverse_t` 是两个满足 `a_selector` 概念的函子：它们读 `traversal_context.results` 里按距离升序的候选，把选中的邻居写进 `context.selected_neighbors`，并各自持有一个 `connectivity` 度数预算。`keep_closest_t` 直接取最近的 `connectivity` 个；`keep_diverse_t` 逐个考察候选，只有当用户查询到它的距离小于「它到每个已保留邻居的距离」时才保留，判据通过 `published_value_of` 从已保留邻居一侧发度量调用，使非对称距离也能同类比较。随后 `fill_selection` 把落选的最近候选补满度数。

## 机制是什么

### 它解决什么

**把「近」与「连通」变成两种可切换的策略。** `keep_closest_t` 的注释直白——plain NSW selection，nearest `connectivity` candidates，no pruning。它不做任何距离外的判断，纯粹取最近的一批，适合对精度敏感、图本身已足够连通的场景。`keep_diverse_t` 则实现 HNSW 论文式的相对邻域剪枝：一个候选若落在某个已保留邻居的「势力范围」内（即它离那个邻居比离查询更近），就被丢弃，因为它能从那个邻居到达，不必单独连边。结果是留下的邻居彼此距离更远，长边被保住。

**让非对称度量也能正确剪枝。** 关键点在剪枝时度量从哪一侧调用。`keep_diverse_t` 在判断一个候选是否被某已保留邻居遮挡时，用 `metric.reset(index.published_value_of(candidate.node_id))`——把**候选节点自己的值**设为查询，再让已保留邻居逐个 push 进来评分。源码注释解释：The kept neighbor queries the later candidates, as the node queried them all: an asymmetric distance compares like with like。也就是说，度量比较的是「同一源头到其他节点」的距离，而不是混合两个方向，因此即使距离函数不对称（如某些散度）也比较得有意义。

**把补边与剪枝分开。** `fill_selection` 是独立的第三步：两种 selector 都只保留一个升序候选的子序列，`fill_selection` 用一个合并走（merge-walk）把落选的最近候选追加到 `selected_neighbors`，直到凑够 `connectivity`。这样剪枝决定「优先连谁」，补边决定「度数不够时补谁」，两者职责清晰。

### 它不解决什么

它不决定邻居表的最终持久化布局——`selected_neighbors` 只是选择结果，真正写入节点由 `place_` 与 `back_link_one_` 完成。它不重排候选顺序：两种 selector 都保持 `results` 的升序，写出的邻居也是升序子序列。它也不保证图整体连通——多样性剪枝只是倾向于保长边，孤岛问题由 `health` 可达性审计与重开机制另行处理。

### 上下游是谁

- **上游**：`place_`（插入）先用 `search_around_` 找出候选填进 `results`，再调 selector；`back_link_one_`（反连）在重选邻居列表时也调 selector。
- **用户入参**：selector 是模板参数，默认 `keep_diverse_t`；调用方改类型即可切换策略，两个实现都自带 `connectivity` 字段。
- **下游**：`fill_selection` 补边；结果写进 `node_t` 的 `neighbors`；剪枝消耗的距离记进 `traversal_stats_t` 的 `computed_distances_in_refines` 与 `computed_distances_in_reverse_refines`。

## 数据结构长什么样

```cpp
struct keep_closest_t {
    std::size_t connectivity = connectivity_32_k;
    template <typename index_type_, typename metric_type_, typename context_type_>
    void operator()(index_type_ const&, metric_type_&, context_type_& context) const noexcept {
        context.selected_neighbors.clear();
        std::size_t const kept_count = min_of(connectivity, context.results.size());
        for (std::size_t position = 0; position != kept_count; ++position)
            context.selected_neighbors.push_back_reserved(context.results[position]);
    }
};
```

`keep_closest_t` 的全部就是这段：清空 `selected_neighbors`，把 `results` 前 `kept_count` 个按顺序 copy 进去。`kept_count` 取 `connectivity` 与候选数的较小值——候选不足时全部保留。`connectivity_32_k` 是 `utilities/types.hpp` 里的默认度数常量 32。

`keep_diverse_t` 没有额外成员，只有 `connectivity` 一个字段。它复用 `context.staged_distances` 当作 `nearest_kept` 暂存：`nearest_kept` 的前 `candidates_count` 个槽存每个候选「到最近已保留邻居的距离」，后 `candidates_count` 个槽存一轮度量的距离输出。注释写得很清楚：A refused growth keeps no pick, which an insertion's fill then covers——暂存扩容失败时索性不做剪枝，交给 `fill_selection` 补边。

| 字段/容器 | 归属 | 作用 |
|---|---|---|
| `connectivity` | 两个 selector 各有 | 邻居数预算，默认 32 |
| `context.results` | `traversal_context` | 升序候选，selector 的输入 |
| `context.selected_neighbors` | `traversal_context` | selector 的输出：选中的邻居 |
| `context.staged_distances` | `traversal_context` | `keep_diverse_t` 复用的剪枝暂存 |
| `computed_distances_in_refines` | `traversal_stats_t` | 剪枝消耗的距离计数 |

### 两段暂存的具体布局

`keep_diverse_t` 把 `staged_distances` 当一块 `2 × candidates_count` 的暂存来用。前 `candidates_count` 个槽叫 `nearest_kept`：第 `position` 个槽存「候选 position 到当前最近已保留邻居的距离」，初值是该候选到查询的距离。后 `candidates_count` 个槽叫 `round`，是每轮度量的距离输出区，通过 `nearest_kept.data() + candidates_count` 定位。

这个布局有个精妙之处：`nearest_kept` 的初值就是候选到查询的距离，于是判据 `nearest_kept[position] < candidate.distance`（候选到最近已留邻居的距离小于到查询的距离）在还没有任何已留邻居时必然不成立——每个候选第一次都顺利通过。只有随着已留邻居增加、`nearest_kept` 被逐个 `min_of` 更新为更小值，遮挡才会发生。暂存尾部 `round` 只在一轮 drain 期间有效，drain 完就把结果合并回前半段，可以复用。

### 为什么选升序候选而不是任意顺序

`fill_selection` 能用一个合并走区分「已选」与「落选」，前提是两种 selector 都保持候选的升序子序列。`keep_closest_t` 直接 copy 前 `kept_count` 个，天然升序；`keep_diverse_t` 按 `position` 递增遍历，push 进 `selected` 的也是升序。这个不变式让 `fill_selection` 只需两个游标就能 O(candidates) 完成补边，不需要额外哈希集合判断谁被选过。若 selector 打乱顺序，合并走就会失效——这是 `a_selector` 概念虽未明说、实现却共同遵守的隐式契约。

### `connectivity` 是 selector 自己的预算

每个 selector 都带一个 `connectivity` 字段（默认 `connectivity_32_k`），不是从索引读的。这意味着同一个索引可以用不同度数建图：`place_` 里 `wanted = min(connectivity, walk.expansion_factor)`，`selected_count = min(selected_neighbors.size(), connectivity)`，都以 selector 的预算为准。反连时 `back_link_one_` 也读 `selector.connectivity` 作为邻居表容量上界。度数因此是 selector 对象的一部分，而非散落各处的配置常量。

### 两种策略的输入输出对照

把一次插入的关键容器列成表，两种 selector 的差别就一目了然：

| 环节 | `keep_closest_t` | `keep_diverse_t` |
|---|---|---|
| 读什么 | `results` 前 `kept_count` 个 | `results` 全部，逐个判遮挡 |
| 写什么 | `selected_neighbors` 升序前几个 | `selected_neighbors` 未遮挡子序列 |
| 用暂存 | 不用 | 复用 `staged_distances` 两段 |
| 距离计算 | 零 | 每保留一个邻居评分后续候选 |
| 长边 | 基本丢弃 | 倾向保住 |
| 成本 | O(candidates) | O(candidates × connectivity) |

这张表解释了为什么默认模板参数是 `keep_diverse_t`：对图索引来说，连通性通常比「每一条边都最近」更重要，尤其在聚类明显的高维数据上。但默认不意味着唯一——`keep_closest_t` 的存在让用户能在度数预算相同的前提下换一种取舍，代价只是改一个模板参数。

<figure class="wiki-viz" data-viz="usearch-selector-selection-flow" data-kind="flow-chart" data-title="候选逐个被判为保留或丢弃的判定流程"></figure>

## 怎么实现的

### 第一步：`a_selector` 概念约束了什么

`a_selector` 要求 selector 能被 `selector(index, metric, context)` 调用、不抛异常、有可转成 `std::size_t` 的 `connectivity` 成员。它还规定 selector 只能写 `context.selected_neighbors` 与 `context.staged_distances`，`staged_ids` 与 `reverse_ids` 属于调用它的遍历——这条纪律让 selector 与游走、反连不互相踩缓冲。

### 第二步：`keep_closest_t` 是一次线性拷贝

它清空输出、算 `kept_count`、逐位 copy。没有距离计算、没有分支、没有暂存。代价是 O(connectivity)，收益是最近的邻居一个不漏——它把「近」做到极致，代价是完全不管这些邻居是否彼此靠近。

### 第三步：`keep_diverse_t` 用两段暂存打底

进入时 `candidates_count = context.results.size()`。它先尝试把 `nearest_kept` 扩容到 `candidates_count * 2`，成功则把前半段每个槽初始化为对应候选到查询的距离（`nearest_kept[position] = context.results[position].distance`）。这一步的语义是：在还没有任何已保留邻居时，每个候选到自己（通过查询）的距离就是它的基线；一旦该值被更新为「到某已保留邻居的更小距离」，就说明它受到了遮挡。

### 第四步：主循环逐个考察候选

`for position in [0, candidates_count)`，且 `selected.size() != connectivity` 时继续。取 `candidate = context.results[position]`，先看 `nearest_kept[position] < candidate.distance`——若成立说明这个候选已被某个已保留邻居遮挡（它到那个邻居比到查询更近），`continue` 丢弃；否则 `selected.push_back_reserved(candidate)` 保留。保留后若已满 `connectivity` 就 `break`。

### 第五步：保留一个候选后，用它去筛后续候选

这是最关键的机制。保留 candidate 后，代码进入内层循环：把 candidate 的值设为度量查询（`metric.reset(index.published_value_of(candidate.node_id))`），然后把所有「尚未被遮挡」的后续候选 push 进度量暂存，按批 drain 出「每个后续候选到 candidate 的距离」，写进 `nearest_kept` 的后半段。逐个把这些距离用 `min_of` 合并回前半段：`nearest_kept[later] = min_of(nearest_kept[later], round[slot++])`。这样每个后续候选都记住了「它到最近已保留邻居的距离」。

### 第六步：为什么只按已保留邻居查询一次就够

源码注释给出证明思路：一个被拒绝的候选永远保持被拒绝（A rejected candidate stays rejected, so it never stages again），因为 `nearest_kept` 只取最小值、单调下降。每保留一个新邻居，就把后续候选到它的距离并进 `nearest_kept`；已拒绝的候选被跳过，只有每对自身的距离能决定保留邻居是否拒绝它。半径取「本轮暂存中最远候选到查询的距离」`context.results[farthest].distance`——度量只要求在此半径内精确。

### 第七步：暂存满时分批 drain

`metric.push` 返回 `metric_staging_t::refused_k` 时，本批 `drain` 掉再继续下一批。循环里 `first` 与 `round_end` 两个指针推进，中间跳过已拒绝的候选；每批 `staged_count` 个写进 `round.first(staged_count)` 这段暂存。满批 drain 让 SIMD 度量一次算多个距离，这是 `keep_diverse_t` 比朴素逐对比快的原因之一——但总体成本仍是候选数乘已保留邻居数。

### 第八步：距离计数进 telemetry

每批 drain 后 `computed_distances += staged_count` 且 `computed_distances_in_refines += staged_count`。调用方看到 `computed_distances_in_refines` 高，就知道建图时邻居选择花了多少距离计算——这是调优 `connectivity` 与候选宽度的量化依据。反连路径里还有 `computed_distances_in_reverse_refines`，它把反连重选的开销单列。

### 第九步：`fill_selection` 用合并走补边

两种 selector 都只保留升序候选的子序列。`fill_selection` 用两个游标 `position`（遍历 `results`）与 `matched`（遍历 `selected_neighbors`）做一次合并：若两者当前 node_id 相同则只推进 matched（该候选已选），否则把 `results[position]` 追加进 `selected_neighbors`。追加直到满 `connectivity` 或候选耗尽。因为是合并走，成本 O(candidates)，且不会重复。

### 第十步：插入路径里的 selector 调用

`place_` 先用 `search_around_` 找出候选，再 `selector(*this, metric, context)`、`fill_selection(context, connectivity)`。它先算 `wanted = min(connectivity, walk.expansion_factor)`，候选不足时还会等待前批次发布再重走。注意 selector 在 `record.value = std::move(incoming)` 之前调用——此时新节点的值还在调用方手里，游走用它当查询，剪枝从已发布节点取值。

### 第十一步：反连路径里的重选

`back_link_one_` 给某个已存在节点补一条反向边时，若它的邻居表已满，会复制整张表、追加新节点、在锁外重新评分，然后调 selector 重选。重选前后用 `computed_distances_in_refines` 的差算出开销并搬到 `computed_distances_in_reverse_refines`。最后 relock 验证列表未变才应用——发生了竞争就从头再来。selector 在这里与插入路径完全同构，说明「邻居怎么挑」是一条统一规则。

### 第十二步：两种策略的成本差异

`keep_closest_t` 是 O(candidates) 的一次拷贝，零距离计算；`keep_diverse_t` 对每个保留的邻居都要把后续候选评分一遍，最坏 O(candidates × connectivity) 次距离计算。这就是「多样性有代价」的量化解释：它用更多建图时的距离计算，换来查询时更好的图连通性。

<figure class="wiki-viz" data-viz="usearch-selector-state-diff" data-kind="state-diff" data-title="同一批候选在两种选择器下的结果差异：最近优先只留最近的，多样性留散开的"></figure>

## 一次操作里数据怎么变

一次插入新节点、候选 12 个、`connectivity = 4` 的剪枝过程：

| 步 | 候选（升序，距离） | 动作 | `selected_neighbors` |
|---|---|---|---|
| 0 | 2(0.10),5(0.14),1(0.19),8(0.24),3(0.31),… | 候选就位 | 空 |
| 1 | 同上 | 保留 2(0.10)，以它查后续距离 | [2] |
| 2 | 5 到已留邻居 2 的距离 0.12 < 到查询 0.14 → 被遮挡 | 丢弃 5 | [2] |
| 3 | 1 到 2 的距离 0.25 > 到查询 0.19 → 保留 | 以 1 查后续 | [2,1] |
| 4 | 8、3 被已保留邻居遮挡 | 丢弃 | [2,1] |
| 5 | 远处 11(0.71) 无遮挡 | 保留 | [2,1,11] |
| 6 | `fill_selection` 补最近落选者 | 补 5 | [2,1,11,5] |

注意第 2 步的判据细节：候选 5 到查询的距离是 0.14，到已保留邻居 2 的距离若小于 0.14（比如 0.12），说明「离 2 比离查询还近」，就被 2 挡住——从 2 能到达它，不必单独连边。第 5 步的远处节点 11 到任何已保留邻居的距离都大于它到查询的 0.71，没有任何邻居能遮挡它，于是作为长边被保住——这正是多样性剪枝的核心价值。`keep_closest_t` 在同样输入下会直接取 [2,5,1,8]，四个全在小簇里，长边 11 被丢掉。

### 距离计算花在哪

保持候选 12、保留 4 个邻居的规模，`keep_closest_t` 只做一次 12 项的线性拷贝，零距离计算。`keep_diverse_t` 则每保留一个邻居，就要把后续未被遮挡的候选分批 push / drain 一遍：保留 2 号时评分约 11 个后续候选，保留 1 号时再评分约 9 个，依次递减，总计约 30 次距离计算，全部记进 `computed_distances_in_refines`。若暂存每次只能装 4 个，这 30 次会拆成 8 批 drain，每批一次度量调用——批量化降低了调用开销，但总距离数不变。这就是「多样性有代价」的具体量级：建图时多花约 30 次评分，换来一条能连到远处簇的长边。

### 一次反连重选的额外变化

新节点 2 号接入后，`back_link_one_` 还要给它的每个邻居补反向边。假设邻居 2 号的列表已满（degree = 4），它会被复制出来、追加新节点 ID、在锁外对这 5 个成员重新评分，然后再次调用同一个 selector。此时 `results` 装的是「邻居 2 号自己的 4 个旧邻居 + 新节点」，度量查询是 `published_value_of(neighbor_id)`——从 2 号自己出发。重选若把新节点挤进 `selected_neighbors`，就 relock 验证列表未变再写回；若期间有其他写者改过列表，整个重选推倒重来。这次重选的距离消耗记进 `computed_distances_in_reverse_refines`，与前一次插入的 `computed_distances_in_refines` 分开。同一个 selector 因此服务两种语义不同的评分：插入时查询是新节点的值，反连时查询是旧邻居的值——它不关心查询是谁，只按升序候选做遮挡判据。

## 关键取舍

**连通 vs 精度。** `keep_diverse_t` 保长边、倾向覆盖全图，`keep_closest_t` 保最近、让短路径收敛快。多样性对高维、易形成簇的数据更稳，最近优先在簇结构弱时延迟更低。选哪个是数据相关的决定，而不是非黑即白。

**剪枝成本 vs 边数质量。** 多样性剪枝最坏 O(candidates × connectivity) 次距离计算，建图更慢；换来的是每节点度数里每条边都更有「信息量」。对一次性建图、多次查询的负载，这笔投资通常划算。

**从已保留侧查询 vs 从查询侧查询。** 用 `published_value_of(candidate.node_id)` 当度量查询，保证非对称距离也比较同类节点；代价是每个保留邻居都要 reset 一次度量。若度量昂贵，这部分开销会被 `computed_distances_in_refines` 如实记录。

**剪枝与补边分离。** selector 只决定优先连谁，`fill_selection` 负责补满度数。剪枝激进也不会让节点度数不足——补边兜底。代价是最终边表里仍有少量最近边，多样性并非绝对。

## 边界与常见误解

**误解一：以为 `keep_diverse_t` 按候选到查询的距离剪枝。** 它剪的是「候选到最近已保留邻居的距离」与「候选到查询的距离」的比较，后者是基线。两个距离混在一起才是相对邻域判据。

**误解二：以为度量从查询侧发出。** 恰恰相反，`metric.reset(index.published_value_of(candidate.node_id))` 把候选节点的值当查询，从已保留邻居一侧评分。这是为了非对称距离也能同类比较。

**误解三：以为被丢弃的候选可能后来被重新考虑。** 不会。`nearest_kept` 只取最小值、单调下降，一旦某候选 `nearest_kept[position] < candidate.distance` 成立就永远成立；源码注释明确说 rejected candidate stays rejected。

**误解四：以为 selector 决定最终邻居表。** 不是。selector 只写 `selected_neighbors`，`fill_selection` 还会补入落选的最近候选，最终写表由 `place_` / `back_link_one_` 完成。

**误解五：以为 `computed_distances_in_refines` 只统计插入。** 反连重选也消耗距离，它被单独记进 `computed_distances_in_reverse_refines`，两者都属于建图期的距离开销。

**误解六：以为多样性剪枝保证全图连通。** 它只是倾向于保留长边。真正的可达性由 `health` 审计与饥饿重开负责，剪枝不能替代连通性检查。

**误解七：以为 `connectivity` 是索引的全局配置。** 它是 selector 对象自己的字段，插入、反连都以传入的 selector 预算为准。同一张索引可以用不同度数建图，度数不是散落各处的常量。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/basic/ram_index.hpp` | `keep_closest_t` | 朴素最近优先，零距离计算 |
| `include/usearch/basic/ram_index.hpp` | `keep_diverse_t` | 相对邻域剪枝，从已保留侧发度量 |
| `include/usearch/basic/ram_index.hpp` | `a_selector` | selector 的约束与可写缓冲边界 |
| `include/usearch/basic/ram_index.hpp` | `fill_selection` | 合并走补满度数 |
| `include/usearch/basic/ram_index.hpp` | `place_` / `back_link_one_` | 插入与反连两处调用 selector |
| `include/usearch/utilities/types.hpp` | `connectivity_32_k` / `traversal_stats_t` | 默认度数与剪枝距离计数 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`basic/ram_index.hpp` 中 `keep_diverse_t`、`keep_closest_t` 与 `fill_selection` 的原始实现。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：相对邻域图剪枝启发式的出处。
- [USearch README](https://github.com/unum-cloud/usearch/blob/main/README.md)：邻居度数与建图质量的调参说明。
- [NumKong 张量库](https://github.com/unum-cloud/numkong)：剪枝批量 drain 所依赖的距离内核。

## 与主核 / AI 的关系

主核的索引层同样要在「局部最优」与「全局可达」之间取舍，但把连通性做成可查询的元数据而非一个 selector 模板参数。对照这一页，五条工程启示：

1. **「近」不等于「可达」。** 只挑最近的邻居会让图退化成局部簇。给 agent 设计连接策略时，要显式保留跨区域的边，而不是指望最近邻自然覆盖全图。
2. **非对称度量要按同类比较。** 剪枝时从已保留节点一侧发度量，保证比较双方同源。把距离方向搞反，看似无关紧要，实则悄悄改变判据含义。
3. **剪枝成本要记账。** `computed_distances_in_refines` 把建图期距离开销量化，调优才有依据。任何 O(n²) 的启发式都该配一个计数器。
4. **剪枝与补边分离。** selector 决定优先级、补边兜底度数，让激进剪枝不会破坏基本约束。职责分离比一个大函数更容易验证。
5. **策略做成入参而非硬编码。** 两种 selector 同属一个概念、一次调用可切换。把选择权交给调用方，让同一套骨架服务不同数据分布。
