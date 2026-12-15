---
project: usearch
feature: sample-roots-regions-projection
title: SAMPLE 抽样：根、路径、区域与投影
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/sample.hpp
    symbols: [sample_plan, sample_config_t, sample_inputs, sample_outputs, sample_result_t, draw, assign_ordinals, assign_coordinates, result, sample_greedy_walk, file_root_, attach_root_, draw_region_, draw_nearest_, draw_after_, walk_between_, claim_draw_, visit_, splitmix64_at, sample_projection, sample_gauss_newton, scale_classically_, shown_scale_, place_among_shown_, coordinates_seed_, candidate_t, none_k, seed, expansion_factor, shown, focus, written, visited_members, computed_distances]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [sample, dense_sample_source_t, read_retrying_once, snapshot]
---

# SAMPLE 抽样：根、路径、区域与投影

## 先讲个场景

你有一个上千万向量的索引，想从中挑出几百条"有代表性"的样本：既要铺得开，覆盖索引的各个角落，又不能纯随机撒点——随机点之间没有结构，画出来是一团噪云，看不出数据的形状。更实用的是，你手里已经有几条重点向量，希望样本围着它们长；而且你想把样本压到二维或三维坐标上直接画出来，坐标之间的距离最好能近似真实向量之间的距离。

USearch 把这件事做成一次 `sample` 调用。它不扫描整个索引——注释明确写"the plan never scans the index"——而是按配额一轮轮翻倍地抽：先抽几个根（你给的重点键，或按种子抽的入口），根之间用贪心游走沿图边连起来，每个根周围沿邻居边长出一个"区域"，从区域里按种子哈希挑出排名最低的点。区域半径由"到最近的已连根的距离"决定，所以每根附近只抽一小簇，点自然铺得开。抽到的每个点都带一个父节点与到父的距离，形成一棵 hangs-from 树；坐标则分三种情况算：你给了展示点时，用高斯-牛顿让每个点到最近展示点的距离尽量吻合；没给展示点但源是稠密向量时，用一次高斯随机投影把原始维度压到三维；两者都没有时，用经典缩放给前几十个点定坐标、其余点在其间求解。

这一页按"根 → 路径 → 区域 → 坐标"的顺序，讲清楚这套抽样为什么既稳定、又能铺开、还能近似保距。

## 一句话职责

`sample_plan` 在一次调用里用逐轮翻倍的配额抽根（focus 键或种子入口）、用 `sample_greedy_walk` 把新根接到最近的旧根并向最近的展示点游走、用 `draw_region_` 在每根周围按到最近根的距离为半径的区域里抽哈希排名最低的点，再由 `assign_coordinates` 按展示点高斯-牛顿、稠密随机投影或经典缩放三种之一给每个点定三维坐标；配额只作停止条件，所以小请求恰好是大请求的前缀。

## 机制是什么

### 不扫描，靠图游走铺开

抽样最忌"扫一遍全索引再随机挑"——那要付 O(N) 的代价。这个计划从不为抽样本而全扫：它只在无 focus 时用 `seeded_bijection` 按种子抽入口（`draw_so_far` 从 0 递增、映射到一个分片内的入口），再靠 `source_->walk` 与 `neighbors` 沿图边扩张。图本身已经把相近的点连在一起，所以沿边走出来的点天然成簇、簇间由根分隔——这正是"铺得开"的几何来源。计划读的 `total` 只是各分片水印之和，用来把种子抽的序号落到正确的分片，不是用来遍历。

### 配额翻倍：小请求是大请求的前缀

`draw()` 的外层循环用 `quota` 从 1 开始、每轮翻倍（`next = min_of(2 * quota, written_ + 1)`），但上限被"已写数加一"钳住——配额永远不超过还差多少。关键性质是：计划从不读"想要多少"（`wanted_` 只作停止条件），所以一个想要 10 个点的调用，与想要 100 个点的调用，前 10 个点完全相同。这就是文档里"a smaller call draws a prefix of a larger one"的含义。同一 seed 下整条序列可复现，因为每个点的抽取次序、哈希排名、坐标起点都由 `splitmix64_at(seed, counter)` 决定，没有随机状态。

### 根从哪来

根有两条来源。给了 focus 键时，`file_focus_()` 对每个 focus 键：若它是展示点，只把它的第一个入口登记为根（且不抽成样本）；否则它的每个入口经 `draw_nearest_` 抽成样本并登记为根。没给 focus 时，外层循环用 `seeded_bijection(drawn_so_far++, total, seed)` 抽入口，能抽成样本的登记为根，直到根数凑够本轮配额。展示点（`shown`）永远不被再抽成样本——`draw_()` 里第一道检查就是 `shown_index_(key) != none_k` 时返回，它们只作为路径的终点与坐标的锚点。

### 路径：根接根，再朝展示点走

`attach_root_()` 把第 n 个根接到它最近的旧根（`distance_` 算到所有旧根的距离，取最小），同时把这个距离记进两个根的 `root_radii_`——这就是区域半径的来源。然后 `walk_between_` 从旧根朝新根贪心游走，沿路的每个点都经 `draw_after_` 抽成样本、父节点设为上一个点。若有展示点，每个新根还要朝它最近的展示点游走一次。于是样本不是孤立点，而是一棵挂在展示点（或首点）上的树：`outputs_.parents` 记父键，`parent_distances` 记到父的距离。

### 区域：以到最近根的距离为半径

`draw_region_()` 是铺开的关键。它从根出发广度优先地沿邻居扩张，只进入离根不超过 `radius` 的点，`radius` 正是 `attach_root_` 记下的"到最近根的距离"。这个半径让相邻根的区域刚好在两者之间相遇而不重叠太多：每个根负责自己周围一小片，合起来覆盖整张图的采样面。扩张有上限 `quota * (visited_capacity_ / wanted_)`，防止一个高密度区域吃光预算。区域里的候选按 `splitmix64_at(seed, key_hash_(key))` 排名，取最低的 `quota` 个——用哈希而不是距离，是为了让不同轮次、不同区域的选择互不干扰且可复现。

### 坐标：三种解法按源能力分派

`assign_coordinates()` 有三条路。源若提供 `coordinates_of`（固定坐标），直接抄。若有展示点，按 `shown_scale_()` 把展示点坐标缩放到距离尺度，再对每个点用 `sample_gauss_newton` 求解：它最小化到最近若干展示点的相对距离误差，`sample_gauss_newton_steps_k = 8` 步阻尼高斯-牛顿。若源提供 `values_of`（稠密向量），用 `sample_projection` 做一次高斯随机投影：坐标是原始各维乘以一个不存下来的高斯矩阵、再除以 `sqrt(dimensions)`。其余源走 `scale_classically_()`：前 32 个点用经典缩放（对双重中心的平方距离做三次幂迭代 + 收缩，取三个特征向量），其余点在其间用高斯-牛顿求解。三种解法都刻意关掉收缩优化（`#pragma clang fp contract(off)`），保证换编译器的 fast-math 也得到同样的位。

<figure class="wiki-viz" data-viz="usearch-sample-greedy-region" data-kind="trace-path" data-title="从根出发的贪心路径与按最近根距离界定的区域"></figure>

## 数据结构长什么样

### 输入 `sample_inputs`

三个跨度：`shown` 是展示点键，"永不重抽、路径朝它走、坐标保留它"；`shown_coordinates` 是 `[shown,3]` 的展示点坐标；`focus` 是重点键——抽样要围着它们展开，空表示整张索引。展示点与 focus 是两个正交概念：前者决定坐标锚点与路径终点，后者决定根从哪来。

### 输出 `sample_outputs`

五个等长跨度，每个抽到的点一项：`keys` 是点的键、`entry_ordinals` 是该键的第几个入口（按 `get` 的顺序）、`parents` 是它挂靠的父键、`parent_distances` 是到父的距离、`coordinates` 是 `[keys,3]` 的三维坐标。首个没有展示点的调用里，第一个点挂靠自己。这五个跨度由调用方分配，计划只写不拥有。

### 报告 `sample_result_t`

只有三个计数：`written` 是实际写出的点数（区域抽干时会少于想要的），`visited_members` 是被区域扩张过邻居的点数，`computed_distances` 是计划算的距离次数（不含源内部的游走）。这三个数是抽样成本的可观测面：`visited_members / written` 说明区域扩张的浪费程度，`computed_distances` 说明坐标求解与选点的开销。注意 `distance_()` 每调用一次就把 `nodes.size()` 累加进 `computed_distances_`，所以一次批量距离算 8 个点就记 8 次——这个计数忠实反映距离核的调用量，而不是调用函数的次数。

### 候选 `candidate_t` 与哨兵 `none_k`

`candidate_t` 只有 16 字节：`u64_t rank` 是 `splitmix64_at(seed, key_hash_(key))` 的排名，`shard_node_t node` 是被候选的点。排序时先比 rank，rank 相同再比 shard、最后比 node，全序可判定，所以同一批候选的挑选与线程调度无关。`none_k` 是 `u32_t` 的最大值，同时表示"没抽成样本""不是根""没有树父"三种含义：`file_root_` 给展示点根记 `none_k`，`draw_nearest_` 遇到 shown 键返回它，`root_draws_` 用它区分展示点根与样本根。

### `shown_scale_` 的尺度对齐

有展示点时坐标不是原始距离，而是展示点坐标的尺度。`shown_scale_()` 取相邻展示点的真实距离之和与坐标距离之和的比值（`shown > 0 && measured > 0` 才用，否则取 1），`place_among_shown_` 再把每个样本到最近展示点的距离乘上这个 scale，交给高斯-牛顿。这样展示点画在哪，样本就围着它落在合适的远近——调用方给的布局是权威，距离只是相对形状。

### 计划的内部缓冲

`sample_plan` 从调用方 scratch 上一次性 `carve_` 出所有缓冲：抽到的节点与去重表、展示点表、最近展示点索引与距离、根表与半径、访问表与访问距离、候选表、坐标求解矩阵。`slots_for(count)` 给出 2 倍以上、向上取到 2 的幂的槽位数，线性探测去重。`visited_slots_` 每项把 generation 放高 32 位、序号放低 32 位，于是不同轮次的访问记录共存、只清零第一次用到的槽——`cleared_visit_slots_` 记已清到哪，避免每轮清零整表。

### 常量与旋钮

`sample_nearest_shown_k = 8`（每点最多对 8 个展示点求解）、`sample_gauss_newton_steps_k = 8`、`sample_scaling_draws_k = 32`（经典缩放的锚点数）、`sample_expansion_factor_k = 16`（区域每点可访问的行数）。`sample_config_t` 只有两个旋钮：`seed` 决定根、排名与坐标起点，`expansion_factor` 覆盖区域广度。零值 `expansion_factor` 回落到常量 16。一个点抽多少、区域铺多宽，全由这两个数控制。

<figure class="wiki-viz" data-viz="usearch-sample-projection-scatter" data-kind="curve-plot" data-title="投影到三维后的样本散点与区域覆盖"></figure>

## 怎么实现的

### 第一步：校验形状，一次性备齐缓冲

`draw()` 先核对五个输出跨度与展示点坐标的长度：任一 `entry_ordinals`、`parents`、`parent_distances` 不等于 `wanted`，或 `coordinates` 不等于 `wanted * 3`，或展示坐标不等于 `shown_count * 3`，返回 `shape_mismatch_k`。然后 `carve_all_()` 把所有缓冲切到 scratch 上，若总字节超过 scratch 就返回 `out_of_memory_k`。这一步把可失败的事全放在开头，后面三轮循环不再分配。

### 第二步：解析展示点，建立去重表

循环 `claim_shown_()` 把每个展示点键放进 `shown_slots_` 哈希.table，重复的键只保留第一个。对每个新展示点，`nodes_of(key, ...)` 取它的第一个入口（一个键可能有多个入口），存进 `shown_nodes_`。`nearest_shown_count_ = min_of(nearest_shown_stride_, resolved_shown_count_)` 决定每点最多对几个展示点求解。若 `wanted_` 为零，到此直接成功返回。

### 第三步：定总体与种子入口

`total` 累加 `source_->watermarks()` 里各分片水印。有 focus 时先 `file_focus_()` 把重点键登记为根。无 focus 时进入配额循环，用 `seeded_bijection` 把递增的 `drawn_so_far` 映射到入口，再按分片水印定位到 `shard_node_t{shard, entry}`，`draw_nearest_()` 能抽成就 `file_root_()` 登记为根。

### 第四步：把新根接到旧根

`attach_root_()` 对每个新根算到所有旧根的距离，取最近者，把这段距离写进两根的 `root_radii_`（取较小值），再 `walk_between_` 从旧根朝新根贪心走一遍、沿途抽点。有展示点时，新根还要朝最近的展示点 `walk_between_` 一次。这一步既建了树，又定了每个根的区域半径。

### 第五步：每根扩一个区域

`draw_region_(root, radius, quota, generation)` 从根广度扩张，只进离根不超过 `radius` 的点，最多访问 `quota * (visited_capacity_ / wanted_)` 个。候选按哈希排名用 `partial_sort` 取最低 `quota` 个，`draw_nearest_()` 逐个抽成样本。区域扩张用 `visit_` 的 generation 槽去重，不重复访问已来过的点。

### 第六步：翻配额，或提前收工

每轮结束看 `written_`：满了就 break；没满就算 `next = min_of(2 * quota, written_ + 1)`；若这一轮一个没抽到且配额涨不动（`next == quota`），说明区域已抽干，break。否则 `quota = next` 进入下一轮。这个"翻倍但不超过还差多少"的规则保证了前缀性质。

### 第七步：写序号与坐标

`assign_ordinals()` 若源提供 `ordinals_of` 就批量写，否则逐点 `nodes_of` 数出第几个入口。`assign_coordinates()` 按源能力分派到固定坐标、展示点求解、随机投影、经典缩放四路之一。三步走完，`result()` 交出 `written`、`visited_members`、`computed_distances`。

<figure class="wiki-viz" data-viz="usearch-sample-quota-flow" data-kind="flow-chart" data-title="配额翻倍递进与提前停止的抽样流程"></figure>

## 一次操作里数据怎么变

设一个索引有 1000 行、3 个展示点、想要 8 个点、种子固定。首轮 `quota=1`：`seeded_bijection` 抽 1 个入口、抽成根 0；`attach_root_` 从根 0 朝最近的展示点走，沿途抽 1 个点；`draw_region_` 在根 0 周围抽 1 个点。写出 2 个点，`written=2`。

第二轮 `quota=2`：再抽 2 个根，`attach_root_` 把它们接到根 0、半径记成到根 0 的距离；每根区域各抽 2 个点。写出约 6 个点，`written≈8`，满额停。若某根区域抽干只抽到 1 个，`written=7`，`quota` 从 2 涨到 4；若这一轮仍一个没抽到且配额卡住，提前收工，`written` 停在当前值。

| 步 | quota | 根数 | written | 动作 |
|---|---|---|---|---|
| 1 | 1 | 1 | 2 | 抽首根 + 朝展示点游走 + 区域 1 点 |
| 2 | 2 | 3 | 8 | 接根 + 两区域各 2 点，满额停 |
| 3 | — | — | 8 | assign_ordinals + assign_coordinates |

若改为 `wanted=3`，同样的种子下前 3 个抽到的点与上面首轮完全相同——这就是前缀性质。坐标求解也一致：前 3 个点各自对最近的展示点做高斯-牛顿，起点由各自键的哈希决定，与后面抽多少点无关。

### 每个输出字段在这一轮里怎么填

跟着第 1 个抽到的点看五个输出跨度：`keys[0]` 写它的键（由 `source_->key_of(node)` 得到）；`entry_ordinals[0]` 由 `assign_ordinals` 数出它是该键的第几个入口——若一个键存了多条向量（长文档切成多块），这一步决定了抽到的是哪一块；`parents[0]` 在首点无展示点时写它自己的键，否则写最近展示点的键；`parent_distances[0]` 写它到父的距离；`coordinates[0]` 在三步走完后由 `assign_coordinates` 填入三维坐标。

第二个点就不同了：`draw_nearest_` 先把新点对所有已抽点算距离（`distance_(node, drawn_.first(draw), ...)`），若有展示点还比展示点距离，取其中最小者作父。所以 `parents[1]` 可能是根 0 的键，也可能是某个展示点的键——`parents` 数组因此形成一棵以展示点（或首点）为根的树，读者可以拿它画出样本的层级结构，这正是"paths between roots"的输出侧证据。

### 坐标三步的时序

`draw()` 只负责选点与填父；`assign_ordinals()` 与 `assign_coordinates()` 在它之后依次调用，源码在 `ram_indexes::sample` 里就是 `plan.draw()` → `plan.assign_ordinals()` → `plan.assign_coordinates()` 三行。分开的好处是：坐标求解需要完整的点与距离表，放到最后做一次，避免每抽一个点就解一次浪费算力。`assign_coordinates` 内部又按源能力三选一：展示点存在时对每点调 `place_among_shown_`，稠密源调 `sample_projection`，都没有则 `scale_classically_()`。三条路互不重叠，同一次调用只会走其中一条。

## 关键取舍

**沿图走 vs 全表扫描。** 不扫全表换来亚线性成本与天然的簇结构，代价是样本偏向图可达的区域——一个从入口完全不可达的孤岛不会被抽到。这与 `health` 审计互为印证：可达性差的索引，抽样也会漏。

**哈希排名 vs 距离排名。** 区域选点用哈希而非距离，让不同轮次互不干扰、前缀稳定、可复现；代价是"代表性"只由区域边界保证，不保证抽到的是区域内最中心的点。

**三种坐标解法并存。** 按源能力分派让稠密向量、带展示点、纯图三种场景都能画；代价是三条路径的坐标语义不同——随机投影保的是线性结构，高斯-牛顿保的是到展示点的距离，经典缩放保的是样本两两距离，跨路径比较坐标没有意义。

**预算上限 vs 覆盖完整。** 区域访问上限与配额上限让成本可预测，代价是极不均匀的图可能有些角落抽不到点。这是可控的取舍：调大 `expansion_factor` 能 widen 覆盖，但线性增加距离计算。

## 边界与常见误解

**误解一：以为抽样会扫描整个索引挑最优点。** 不会。它只按种子抽入口、沿图游走、按哈希排名选点，`wanted` 只作停止条件。

**误解二：以为两次调用只要 seed 相同结果就相同。** 还要索引未变。展示点集合、focus、各分片水印、`wanted` 都会改变序列；只有"索引与所有输入不变"时同 seed 才逐点一致。

**误解三：以为展示点会被重新抽成样本。** 不会。`draw_()` 第一道检查就把 shown 键排除，它们只做路径终点与坐标锚点。

**误解四：以为坐标是原始向量的线性降维。** 只在稠密源且无展示点时是随机高斯投影；有展示点时坐标由距离拟合求得，两者几何含义不同。

**误解五：以为 `written` 总会等于想要的点数。** 不会。区域抽干时会少于 `wanted`，`sample_result_t::written` 如实反映实际写出数。

**误解六：以为父节点一定是最近的样本。** 不一定。`draw_nearest_` 在已抽点里取距离最小者作父；路径上的点父节点是上一个游走点，未必是全局最近。

**误解七：以为 focus 与 shown 是同一回事。** 不是。focus 决定根从哪来（围着哪些键抽），shown 决定坐标锚点与游走终点；一个键可以既是 focus 又是 shown——这时 `file_focus_` 只把它的首个入口登记为根、且不抽成样本。

**误解八：以为 `scale_classically_` 每次都随机。** 它的幂迭代起点由 `splitmix64_at(seed, axis*anchors+anchor)` 决定，同 seed 同矩阵；只有趋势是随机的，结果可复现。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/utilities/sample.hpp` | `sample_plan` / `draw` | 单次抽样的主循环与配额翻倍 |
| `include/usearch/utilities/sample.hpp` | `file_focus_` / `attach_root_` | 根的来源与根接根的区域半径 |
| `include/usearch/utilities/sample.hpp` | `sample_greedy_walk` / `walk_between_` | 沿图贪心游走与沿途抽点 |
| `include/usearch/utilities/sample.hpp` | `draw_region_` / `splitmix64_at` | 区域扩张与可复现的哈希排名 |
| `include/usearch/utilities/sample.hpp` | `assign_coordinates` / `sample_gauss_newton` | 坐标分派与展示点距离拟合 |
| `include/usearch/utilities/sample.hpp` | `sample_projection` / `scale_classically_` | 随机投影与经典缩放两条路径 |
| `include/usearch/dense/ram_indexes.hpp` | `sample` / `dense_sample_source_t` | 稠密多片索引上的抽样入口与数据源 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`utilities/sample.hpp` 中 `sample_plan` 的实现，本页所有符号的出处。
- [USearch C API 文档](https://github.com/unum-cloud/usearch/blob/main/c/README.md)：`usearch_dense_sample` 与抽样输出的公开调用方式。
- [Johnson-Lindenstrauss 引理（Wikipedia）](https://en.wikipedia.org/wiki/Johnson%E2%80%93Lindenstrauss_lemma)：随机高斯投影近似保距的理论背景。
- [经典多维缩放（Wikipedia）](https://en.wikipedia.org/wiki/Multidimensional_scaling)：`scale_classically_` 从距离矩阵求坐标的数学基础。

## 与主核 / AI 的关系

主核做查询结果可视化与样本预览时会面临同样的"挑代表、画坐标"问题，这一页给出三条可迁移的约束。

**第一，可复现要写进数据生成过程。** 根、排名、坐标起点都由种子哈希决定，同一输入逐点一致。给 agent 设计采样或数据预览时，可复现不是事后加个 seed 参数，而是让每一步选择都来自确定的哈希流。

**第二，小请求要是大请求的前缀。** `wanted` 只作停止条件，让"取 10 条"与"取 100 条"的前 10 条相同。这种前缀性质对增量预览、分页、缓存都极有价值——放大请求不必重算已有结果。

**第三，可视化要说明坐标语义。** 随机投影、距离拟合、经典缩放三种坐标不能混在一起比较。给 agent 生成图表时，必须让坐标的来历可追溯，否则读者会把"画得近"误读成"真的近"。
