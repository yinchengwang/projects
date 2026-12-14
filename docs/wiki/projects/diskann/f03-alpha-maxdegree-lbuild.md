---
project: diskann
feature: alpha-maxdegree-lbuild
title: alpha、max_degree 与 l_build 三参数联动：召回、内存与建图时间的三角取舍
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/config/mod.rs
    symbols: [Config, Builder, try_from_builder, alpha, l_build, max_degree, pruned_degree, MaxDegree, max_occlusion_size]
  - path: diskann/src/graph/config/defaults.rs
    symbols: [ALPHA, GRAPH_SLACK_FACTOR, MAX_OCCLUSION_SIZE]
  - path: diskann/src/graph/index.rs
    symbols: [search_scratch, l_build, pruned_degree, max_degree_with_slack, estimate_visited_set_capacity, SearchScratchParams]
  - path: diskann/src/graph/internal/prune.rs
    symbols: [robust_prune, Options, current_alpha]
  - path: diskann/src/graph/search/scratch.rs
    symbols: [SearchScratch, SearchScratchParams, search_l, estimate_node_visited_set_size, MARGIN_FACTOR]
  - path: diskann/src/graph/search/knn_search.rs
    symbols: [Knn, beam_width, l_value]
---

# alpha、max_degree 与 l_build 三参数联动：召回、内存与建图时间的三角取舍

## 先讲个场景

建一个 Vamana 图索引，摆在你面前最显眼的是三个数：`alpha`、`max_degree`、`l_build`。文档会告诉你"alpha 管剪枝力度、max_degree 管度数上限、l_build 管搜索窗口"，但真正让人踩坑的是——**这三个数落在不同阶段、按不同的方式互相牵制**。你把 `max_degree` 翻倍，内存确实跟着翻倍，但召回可能只涨零点几个点；你把 `l_build` 调大，建图搜索看得更远、候选池更好，可剪枝的平方级成本也跟着抬头；你把 `alpha` 调到 1.0 想"剪得更干净"，结果图反而更稀、召回更低——因为 alpha 越大其实剪得越松。

更隐蔽的一层是三者并不独立：`max_degree` 的默认值不是写死的，而是 `pruned_degree × 1.3` 的松弛倍数（`GRAPH_SLACK_FACTOR`）；`l_build` 不只决定搜索看多远，还通过 `estimate_visited_set_capacity` 决定访问集合的预分配大小，进而影响内存峰值；alpha 不只是剪枝阈值，还在 `occlude_list` 里和饱和后处理开关联动（`alpha > 1.0` 才触发）。所以"调一个数"往往会顺带挪动另外两个的效果。这一页就沿着构建期的一条调用链，把三个参数各自作用的阶段、彼此的约束关系、以及调错的典型后果讲清楚，并回答一个实践者最关心的问题：在召回、内存、建图时间这个三角里，哪个旋钮该先动。

## 一句话职责

`Config` 把 `alpha`（剪枝阈值，默认 1.2）、`max_degree`（邻接表上限，可由 `MaxDegree::Slack(1.3)` 从 `pruned_degree` 推出）、`l_build`（建图搜索窗口）收进一份构造期校验过的配置；三者分别作用于剪枝阶段、邻接表写入阶段与搜索阶段，通过 `l_build → 候选池 → max_occlusion_size → 剪枝` 和 `alpha → 图密度 → max_degree 触发频率` 两条链路间接联动。

## 机制是什么

### 它解决什么

**第一，把三个独立的成本轴拆开。** Vamana 建图的成本可以粗分为三块：搜索候选花的时间、剪枝候选花的平方级时间、以及邻接表占据的内存。这三个数分别掐住一块：`l_build` 决定搜索广度，`alpha` 决定剪枝后留下的边数（进而决定剪枝比对量），`max_degree` 决定邻接表能涨到多长才触发重剪。把它们分开，调参者才能定位"慢在哪、贵在哪"。

**第二，用构造期校验把非法组合挡在外面。** `Config::try_from_builder` 在建配置时检查：`max_degree >= pruned_degree`、`max_backedges <= pruned_degree`、`slack` 必须有限且 ≥ 1.0、`backedge_ratio` 落在 (0,1]。违反任一条都在构造期变成 `ConfigErrorInner`，而不是等到插入半途崩溃。三个参数的关系因此是"编译期式"的静态不变量，不是运行期碰运气。

**第三，让默认值可用。** `defaults.rs` 给出的 `ALPHA = 1.2`、`GRAPH_SLACK_FACTOR = 1.3`、`MAX_OCCLUSION_SIZE = 750` 是源码注释里"跨数据集经验上不错"的折中。`MaxDegree::default_slack()` 用 1.3 倍松弛，让绝大多数反向边插入只追加不重剪——这直接回应了"max_degree 该怎么设"的问题：默认不必手填，让 slack 从 `pruned_degree` 推出来即可。

### 三个参数落在哪条链上

`l_build` 进入 `DiskANNIndex::search_scratch(l, additional)`，作为 `SearchScratchParams.l_value` 构造搜索暂存区；搜索用 `scratch.best.search_l()` 作为窗口初值，在图上做 best-first 展开，访问过的点进 `visited`；插入时这些访问点经 `SortedNeighbors::new` 截断到 `max_occlusion_size`（默认 750）成为剪枝候选池。所以 `l_build` 的作用链是"**搜索广度 → 候选池质量 → 剪枝输入**"，它不直接改剪枝规则，但决定了剪枝能看到什么。

`alpha` 进入 `occlude_list` → `prune::robust_prune` 的 `current_alpha`，决定遮挡判定的阈值；阈值越高，越多候选被放行，邻接表越接近目标度数，图越密。它作用在**剪枝阶段**，不改变搜索看多远，也不改变邻接表的写入上限。

`max_degree` 进入 `max_degree_with_slack()`（`config.max_degree()`），在 `add_edge_and_prune` 里判断"追加后是否超限"：`len <= max_degree` 走 `append_vector` 快路径，超过才调 `robust_prune_list` 重剪回 `pruned_degree`。它作用在**邻接表写入阶段**，不改变剪枝规则本身。

### 它不解决什么

- **不自动选最优参数。** 默认值是经验值，不是针对某个数据集的最优解；调参仍需回归验证。
- **不把三者放进同一个优化目标。** 没有"给定目标召回自动反推三参数"的逻辑；用户必须自己理解每个旋钮的方向。
- **不改变搜索期查询参数。** `l_build` 只用于建图搜索；查询时走 `Knn::l_value` 与 `beam_width`，两者是不同阶段的配置。
- **不在运行期动态调整。** `Config` 构造后字段私有，三个值固定；所谓"自适应 L"属于过滤搜索的另一套机制，不是这里三个旋钮的联动。

### 上下游是谁

- **上游**：`Config::try_from_builder` 从 `Builder` 读三个字段并校验；`Builder` 提供 `alpha()`、`l_build()`、`max_degree()` 等链式设值方法。
- **下游**：`index.rs` 用 `l_build()` 构造搜索 scratch、用 `alpha()` 驱动剪枝、用 `max_degree()` 决定回填是否重剪；`scratch.rs` 用 `l_build` 估算访问集合容量。
- **邻居**：`pruned_degree` 是三者的"锚"——`max_degree` 默认由它乘 slack 得出，`max_backedges` 默认等于它，剪枝目标度也是它。理解三参数联动，先要看懂 `pruned_degree` 这个基准。

<figure class="wiki-viz" data-viz="diskann-params-layers" data-kind="arch-layers" data-title="三个参数分别作用在建图哪个阶段的分层图"></figure>

## 数据结构长什么样

### Config 的字段布局与校验关系

`Config` 把十来个字段收成一个结构体，其中本页关心三个：`l_build: NonZeroU32`、`alpha: f32`、`max_degree: NonZeroU32`，外加锚点 `pruned_degree: NonZeroU32`。`l_build` 与 degree 系列都用 `NonZero` 类型，零值在类型层就构造不出来；`alpha` 是普通 `f32`，构造期**没有**校验（源码里 `// TODO: Error checking for alpha.` 明晃晃挂着）——这是三参数里唯一不受构造期保护的一个，传 NaN 或负值会静默进入剪枝。

`try_from_builder` 的校验顺序值得记：先读 alpha（无校验），再把 `pruned_degree` 转成 `NonZeroU32`，接着按 `MaxDegree` 的三种形态算 `max_degree`：`Value(max)` 直接取值，`Slack(slack)` 先查 `slack >= 1.0 && is_finite()` 再取 `(slack * pruned_degree) as usize`，`Same` 直接等于 `pruned_degree`。然后检查 `max_degree >= pruned_degree`，否则报 `Degrees` 错。这段逻辑把"slack 倍数"与"绝对值"两种表达统一成一个上限值。

### MaxDegree 三形态的语义

`MaxDegree::Value(usize)` 给绝对上限；`MaxDegree::Slack(f32)` 给相对 `pruned_degree` 的倍数，最终值由 `(slack * pruned_degree) as usize` 向下取整；`MaxDegree::Same` 让上限等于目标度。源码注释明确说 `Same` 不适合插入密集的负载，因为每次反向边追加都可能触发二次剪枝，只适合只读场景。默认走 `default_slack()`，即 1.3 倍——83 对 64 就是这么来的（`64 × 1.3 = 83.2 → 83`）。

### SearchScratchParams 与访问集合容量

`search_scratch(l, additional)` 构造 `SearchScratchParams { l_value: l, max_degree: max_degree_with_slack(), num_frozen_pts: additional }`，从对象池取一块 `SearchScratch`。`estimate_node_visited_set_size(max_degree, search_list_size)` 用公式 `MARGIN_FACTOR × max_degree × GRAPH_SLACK_FACTOR × search_list_size` 估算访问集合上界，`MARGIN_FACTOR = 1.1` 是从 Sift 1M 与 OpenAI 数据集实测调出来的。这里出现了一个有意思的嵌套：`GRAPH_SLACK_FACTOR` 既用于算 `max_degree`（配置层），又用于估访问集合（scratch 层）——同一个 1.3 在两个层面各用一次，所以"调 slack"会同时影响邻接表容量与搜索暂存区大小。

把这两个"L"对照着看，还能澄清一个常见困惑：为什么源码里有两个 `GRAPH_SLACK_FACTOR`。一个是 `config/defaults.rs` 里的 `f32 = 1.3`，用于把 `pruned_degree` 折成 `max_degree`；另一个是 `search/scratch.rs` 里的 `f64 = 1.3`，用于估访问集合上界。两个常量值相同但类型与用途都不同，改动时必须同步——只改一个会让"邻接表容量"与"搜索暂存区容量"的假设脱节。`SearchScratchParams` 把 `l_value`、`max_degree`、`num_frozen_pts` 三元组作为对象池的键：参数相同就复用同一块 scratch，参数变化就重新分配。这意味着 `l_build` 每次改值都会让池里的旧块失效——调参一旦变动，第一轮插入要付重新分配的代价，之后才摊薄。

### 查询侧参数作为对照

`knn_search.rs` 的 `Knn` 有 `l_value` 与 `beam_width` 两个参数，`l_value` 是查询窗口，`beam_width` 是并行展开宽度。它们与建图的 `l_build` 分属不同阶段：插入走 `search_internal(None, ...)`（beam_width 按 1 处理），查询走 `Knn::search` 并传 `Some(beam_width)`。把这三个"L 类"参数混为一谈是常见误解——`l_build` 只在建图时生效，改它对已建好的索引查询毫无影响。

<figure class="wiki-viz" data-viz="diskann-maxdegree-curves" data-kind="curve-plot" data-title="max_degree 变化时图大小与召回的两条曲线"></figure>

## 怎么实现的

### 第一步：Builder 设值与构造期交叉校验

用户用 `Builder::new(pruned_degree, max_degree, l_build, prune_kind)` 起步，再链式调 `.alpha(1.2)`、`.l_build(100)`、`.max_degree(...)` 等。源码里 `Builder::new` 的文档专门提醒"选择 `PruneKind` 依赖距离函数，选错会显著损害图质量"——这与 alpha 的校验缺失形成对照：度量绑定靠文档约束，degree 关系靠代码约束。`try_from_builder` 把所有非零约束、slack 范围、degree 与 backedges 的大小关系一次查完，把配置错误压在构建之前。

### 第二步：l_build 进入搜索 scratch

插入时 `search_scratch(self.l_build(), num_start_ids)` 取出按 `l_build` 配置的 scratch，`search_l = scratch.best.search_l()` 是窗口初值。`l_build` 越大，`best` 优先队列装得越多，best-first 停得越晚，访问的节点越多。插入搜索用 `search_internal(None, &mut accessor, &mut scratch, &mut search_record)`，`None` 意味着 beam 宽度按 1 处理——一次只展开一个最优点，所以"窗口大"换来的是"走得更远"，不是"并行更宽"。这一步决定了候选池的上限：再多的访问点，最终也会被截到 `max_occlusion_size`（750）。

### 第三步：alpha 驱动渐近剪枝

`occlude_list` 读 `alpha = config.alpha()` 与 `degree = config.pruned_degree()`，把 alpha 传进 `robust_prune`。后者从 `current_alpha = 1.0` 起步，每轮乘 `increment_factor = alpha.min(1.2)` 并用 `.min(alpha)` 夹住，直到等于目标 alpha。alpha 越大，终点越高、放行越多；alpha=1.0 时一轮就结束，剪得最狠。同一个 alpha 还在 `occlude_list` 末尾参与饱和判断：`if force_saturate || (saturate_after_prune() && alpha > 1.0)` 才补齐邻接表——alpha=1.0 时这个开关自动失效。这就是"alpha 与饱和联动"的落点。

### 第四步：max_degree 决定回填是否重剪

`add_edge_and_prune` 先把反向边去重追加进老点的邻接表，然后判断 `adj_list.len() <= max_degree_with_slack()`：成立就走快路径（`append_vector` 或 `set_neighbors`），不成立才 `robust_prune_list` 重剪回目标度。`max_degree` 因此不是一个"硬截断"阈值，而是"触发剪枝的松弛上限"——邻接表可以在 `[pruned_degree, max_degree]` 区间内自由膨胀而不付剪枝代价。默认的 1.3 倍 slack 让这段区间有 19 条的余量（64→83），绝大多数小增量都落在里面。

### 第五步：三者的间接联动链

把上面三步串起来，得到两条联动链。第一条：**l_build → 候选池质量 → 剪枝效果**。窗口大，搜索看到的点更多更远，`SortedNeighbors` 截断后的 750 个候选质量更高，同样的 alpha 下剪出的边方向更分散、覆盖更好。第二条：**alpha → 图密度 → max_degree 触发频率**。alpha 大，剪枝留下的边多，邻接表更接近目标度，回填反向边时更容易越过 `max_degree` 触发重剪——也就是说 alpha 调大不仅让剪枝本身留下更多边，还会让后续更新更频繁地付二次剪枝代价。两条链里只有一个直接旋钮（alpha 或 l_build），但影响会顺着链传导到另一个参数的作用面。

### 第六步：为什么 max_degree 翻倍、召回只涨一点

图搜索的召回主要由"边是否指向正确的方向"决定，而不是由"每个点多存几条冗余边"决定。`alpha` 的遮挡剪枝已经把同方向的冗余边剔掉，再把 `max_degree` 从 64 提到 128，只是允许邻接表在触发重剪前多涨一些——它并不改变剪枝后写入的边集（那个由 `pruned_degree` 与 alpha 决定）。所以图大小近乎翻倍，召回却只涨一点。真正提升召回的手段是让候选更好（`l_build` 更大）或让剪枝更松（alpha 更大），而不是抬高度数上限。度数上限的价值在于**减少回填时的重剪次数**——它是一个性能旋钮，不是质量旋钮。这也是源码把 `MaxDegree::Same` 标记为"不适合插入密集负载"的原因：上限压得越紧，更新越频繁触发重剪。

### 第七步：l_build 影响的是候选池质量，不是邻接表长度

`l_build` 只决定搜索阶段看多远，不直接决定剪枝后留下的边数——那个由 `degree = pruned_degree` 钉死。窗口小的搜索可能看不到某些远处的优质候选，于是剪枝只能在"局部近邻"里挑，边更集中；窗口大的搜索把远处的点也带进候选池，剪枝能挑到方向更分散的边。这就是"窗口大的那份边更分散、窗口小的更集中"的机制。要验证这一点，可以对照 `VisitedSearchRecord` 记下的路径：`l_build` 小的时候搜索更早收敛，跳数少、访问点少。

### 第八步：构造期不变量如何保护三者

`max_degree >= pruned_degree` 保证上限不低于目标度，否则"触发重剪回目标度"就自相矛盾；`slack >= 1.0` 保证松弛倍数不会把上限压到目标度以下；`max_backedges <= pruned_degree` 保证一次插入补的反向边不超过目标度。这三条把三参数（连同 `pruned_degree` 与 `max_backedges`）锁成一个自洽的配置空间。唯一没被代码校验的是 alpha——传 0 或负数不会报错，但会让遮挡判定退化或反常。这是调参时最该自己盯住的一个数。

### 第九步：从配置到一次插入的数值轨迹

沿用 f01 的取值：`pruned_degree = 64`，`MaxDegree::Slack(1.3)` → `max_degree = 83`，`l_build = 100`，`alpha = 1.2`，`max_occlusion_size = 750`。插入一个点：搜索 scratch 的 `l_value = 100`，访问集合容量按 `1.1 × 64 × 1.3 × 100 ≈ 9152` 预分配；搜索收敛后 `visited` 里的点截到最近 750 个进剪枝；剪枝从 alpha=1.0 渐近到 1.2，按遮挡规则剪到 64 条写出边；回填时老点从 70 涨到 71（≤83）走快路径，另一个已满到 83 的老点追加到 84（>83）才重剪回 64。三个数在这条轨迹上各管一段、互不越界——这就是"三参数联动"的完整画面。

<figure class="wiki-viz" data-viz="diskann-params-statediff" data-kind="state-diff" data-title="同一份数据在两组参数下生成的邻接表差异"></figure>

## 一次操作里数据怎么变

同一批 1000 个点、同一套度量，跑两次建图，只改 `l_build`：`A 组 l_build=20`，`B 组 l_build=100`；其余参数相同（`pruned_degree=64`、`alpha=1.2`、`max_degree=83`）。观察插入中点 X 的邻接表形成过程。

| 阶段 | A 组（窗口 20） | B 组（窗口 100） | 差异根源 |
|---|---|---|---|
| 搜索 scratch | l_value=20，访问集合容量 ≈1830 | l_value=100，容量 ≈9152 | `estimate_node_visited_set_size` 按 l_build 线性放大 |
| 搜索收敛 | 约 60 个访问点，3 跳 | 约 320 个访问点，7 跳 | 窗口小更早停，走不到远处 |
| 候选池 | 60 个全进剪枝（<750） | 320 个全进剪枝（<750） | 都未触发 750 截断 |
| 剪枝结果 | 64 条边集中在近处几个方向 | 64 条边分散到更远方向 | 候选质量不同，alpha 相同 |
| 后续回填 | 邻接表 64~83 浮动 | 邻接表 64~83 浮动 | max_degree 相同，触发频率相近 |

关键结论：**两组邻接表长度相同（都被剪到 64），但边指向不同**。A 组的边挤在 X 附近的几个簇里，B 组的边覆盖更广。这解释了为什么 `l_build` 影响召回而不是图大小——它改变的是"剪枝从哪些候选里挑"，不是"挑几条"。同时注意访问集合容量的差异：B 组预分配约 5 倍的内存给 `visited`，这是调大 `l_build` 的内存代价之一，虽然它不写进邻接表。

再看一次只改 `alpha` 的对照：`alpha=1.0` 时剪枝最狠，邻接表可能只有 40~50 条（远低于 64），图稀、召回低，但 `occlude_list` 的饱和后处理被跳过；`alpha=1.2` 时剪到接近 64，图密、召回高，饱和开关可触发；`alpha=2.0` 时剪得更松，邻接表逼近 64 甚至靠饱和补满，但剪枝比对更多、回填更容易触发 83 上限重剪。三个数里，只有 alpha 同时影响"图密度"与"更新成本"两端。

为什么 alpha=1.0 时邻接表会短于目标度数？因为遮挡判定用的是比率 `d(p,k)/d(j,k)`：即使 alpha=1.0，只要某个已选邻居离候选比源点离候选更近（比率>1），候选仍会被剪掉。候选越密集，这种"近邻遮挡近邻"的情况越多，最后攒不够 64 条。`while found < degree` 的外层循环在 `current_alpha == alpha` 后退出，不会再放宽阈值来凑数——这正是"剪得狠"的代价。反过来 alpha=2.0 放宽到比率 2 才剪，大量候选被放行，`found` 很快到 64。理解这条"alpha 决定 found 长度"的链路，就能把 f02 的剪枝主循环与本页的参数调节接上：alpha 不是一个抽象权重，它直接写在 `states[i].occlude_factor > current_alpha` 这个比较里。

## 关键取舍

### l_build：搜索广度 vs 建图时间

调大 `l_build` 让搜索走更远、候选更好、召回更高，代价是访问更多节点、预分配更大的 `visited` 集合、剪枝输入更多。它是三者中"最贵"的旋钮——影响搜索时间与剪枝时间两端。源码默认没有给 `l_build` 一个常量（必填），因为最优值强依赖数据规模。

### max_degree：更新成本 vs 内存

`max_degree` 留的 slack 越大，反向边插入越容易走快路径、少重剪，但邻接表可能更长、内存更多、遍历扇出更大。它是"以空间换更新吞吐"的旋钮，几乎不直接影响召回——这是最容易被误调的一个数：想提召回去抬 `max_degree` 是走错了方向。

### alpha：召回 vs 图密度与更新成本

alpha 越大剪得越松、图越密、召回上限越高，但剪枝比对更多、回填更容易触发重剪，饱和开关也可能补满邻接表。它是唯一横跨"建图质量"与"更新成本"两端的旋钮，也是唯一没有构造期校验的一个数——传值时要自己确认有限且为正。默认 1.2 是经验折中。

### 三者与查询参数的边界

`l_build` 只在建图期生效，查询期的窗口是 `Knn::l_value`；调大前者不会让已建好的索引查得更好，调大后者才影响线上召回与延迟。把两者分开，才能做到"建图时一次投入换质量、查询时按 SLO 调延迟"。

## 边界与常见误解

- 以为 alpha 越大剪得越狠、图越稀，其实相反：阈值越高遮挡越难成立，放行越多，图越密。默认 1.2；`alpha=1.0` 时 `occlude_list` 的饱和后处理还会因为 `alpha > 1.0` 不成立而跳过。
- 以为 `max_degree` 是邻接表的硬截断阈值，其实它是"触发重剪的松弛上限"；`len <= max_degree` 时只追加不剪，邻接表可以在 `[pruned_degree, max_degree]` 内自由浮动。默认值来自 `1.3 × pruned_degree` 向下取整，不是写死的常数。
- 以为调大 `max_degree` 能提召回，其实它几乎不改变剪枝后写入的边集（那由 `pruned_degree` 与 alpha 决定），只减少回填时的重剪次数——它是性能旋钮，不是质量旋钮。
- 以为 `l_build` 也会作用于查询，其实它只用于建图搜索 scratch；查询走 `Knn::l_value` 与 `beam_width`，两者分属不同阶段。
- 以为三个参数都在构造期被校验，其实只有 degree 系列、slack、backedge 比例有校验；`try_from_builder` 里 alpha 那行挂着 `// TODO: Error checking for alpha.`，传 NaN/负值不会报错。
- 以为 `IntraBatchCandidates` 是剪枝规则的一部分，其实它是独立的候选来源枚举（`None`/`Max(n)`/`All`），与 alpha 的遮挡判定无关。
- 以为 `GRAPH_SLACK_FACTOR` 只用于算 `max_degree`，其实它还出现在 `estimate_node_visited_set_size` 公式里，同一个 1.3 同时影响邻接表容量与搜索访问集合的预分配。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann/src/graph/config/mod.rs` | `Config` / `Builder` | 三参数字段与链式设值入口 |
| `diskann/src/graph/config/mod.rs` | `try_from_builder` | 构造期交叉校验与 slack 折算 |
| `diskann/src/graph/config/mod.rs` | `MaxDegree` | Value / Slack / Same 三种上限表达 |
| `diskann/src/graph/config/defaults.rs` | `ALPHA` / `GRAPH_SLACK_FACTOR` | 默认 1.2 与松弛倍数 1.3 |
| `diskann/src/graph/index.rs` | `search_scratch` | l_build 进入搜索暂存区 |
| `diskann/src/graph/index.rs` | `estimate_visited_set_capacity` | 按 l_build 估算访问集合容量 |
| `diskann/src/graph/index.rs` | `max_degree_with_slack` | 回填时判断追加还是重剪 |
| `diskann/src/graph/internal/prune.rs` | `robust_prune` / `Options` | alpha 驱动的渐近剪枝主循环 |
| `diskann/src/graph/search/scratch.rs` | `SearchScratchParams` / `estimate_node_visited_set_size` | 访问集合容量公式与 MARGIN_FACTOR |
| `diskann/src/graph/search/knn_search.rs` | `Knn` / `l_value` / `beam_width` | 查询期参数，与 l_build 分阶段 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：本文所有符号的出处，注意本地是 Rust workspace v0.63.0，目录结构为各 crate，而非旧 C++ 的 `src/` + `include/`。
- [DiskANN 项目 Wiki：论文与机制总览](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)：Vamana 构建参数的上游论文背景。
- [Vamana 论文：Rand-NSG / Vamana 的图构建与剪枝](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)：遮挡剪枝与 alpha 的出处。

## 与主核 / AI 的关系

这一页讲的是参数联动的工程方法，对 AI 系统有几条直接可用的经验。其一，**把成本拆成正交轴**：召回、内存、更新时间分别对应不同的旋钮，调参前先定位瓶颈在哪一端，而不是把所有参数一起乱试——这套"先分解再归因"的思路适用于任何带多个超参的检索系统。其二，**警惕间接联动**：`max_degree` 名义上管内存，实际影响更新成本；alpha 名义上管剪枝，实际改变图密度与后续重剪频率——agent 在做参数推荐时必须沿调用链追踪二阶效应。其三，**构造期校验的边界要看清**：degree 关系被代码锁住，alpha 却只有文档约束，这种"部分参数受保护、部分靠自觉"的配置面需要额外的运行时断言兜底——把这类不对称写进文档，是避免线上事故的关键。
