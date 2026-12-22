---
project: diskann
feature: inline-filter-adaptive-l
title: 内联过滤搜索与自适应 L：导航与命中分离，按样本命中率放大窗口
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/search/inline_filter_search.rs
    symbols: [InlineFilterSearch, AdaptiveL, AdaptiveLSearchError, inline_filter_search_internal, compute_adaptive_l, next_adaptive_l_sample_threshold, matched_results, sample_visited, sample_matched, next_adaptive_l_sample, original_l_search, search_l]
  - path: diskann/src/graph/ext/labeled.rs
    symbols: [QueryLabelProvider, Filtered, FilteredAccessor, decide, EvalFiltered]
  - path: diskann/src/graph/glue.rs
    symbols: [FilteredAccessor, Decision, Accept, Reject, expand_beam_filtered, PredicateMut]
  - path: diskann/src/graph/search/scratch.rs
    symbols: [SearchScratch, resize, best, visited]
  - path: diskann/src/neighbor/queue.rs
    symbols: [NeighborPriorityQueue, reconfigure, insert, closest_notvisited, search_l]
  - path: diskann-disk/src/search/search_mode.rs
    symbols: [SearchMode, InlineFilter, inline_filter, FnLabelProvider]
  - path: diskann-disk/src/search/provider/disk_provider.rs
    symbols: [filter_search, InlineFilterSearch, labeled::Filtered]
  - path: diskann/src/graph/test/cases/inline.rs
    symbols: [inline_search_three_level_no_adaptive_l_with_l2_finds_no_matches, inline_search_three_level_adaptive_l_with_l2_finds_matches, inline_search_returns_only_final_level_matches]
---

# 内联过滤搜索与自适应 L：导航与命中分离，按样本命中率放大窗口

## 先讲个场景

用户检索时总要附上条件：只找本部门的文档、只要在售商品。最简单的做法是先按向量找 L 个近邻，再把不满足条件的结果删掉；条件很严格时，删完可能一条不剩，想凑够 k 条就得把 L 开得很大。`InlineFilterSearch` 换了个顺序：每个被算距离的邻居都当场问谓词，匹配的收进结果桶，不管匹配与否都继续用作导航前沿。于是即使近处都没有合格点，图搜索也能穿过它们去找更远的合格点；条件命中率低时，还可通过 `AdaptiveL` 让搜索窗口在查询中途自动放大。下面的格子与数字是教学示意，不是实测。

同是过滤搜索，内联过滤不必像多跳搜索那样把被拒节点另存一批再读邻居，它让所有节点原地参与导航，所以路径不受谓词阻断。它和“先搜后筛”相比，多出来的成本主要是谓词调用本身；省下来的是不再为被拒点浪费窗口容量、不必把 L 预置到最坏情况。理解这两笔交换，下面的实现细节就不会看成单纯的参数调大调小。

<figure class="wiki-viz" data-viz="diskann-inline-flow" data-kind="flow-chart" data-title="内联过滤的两条分岔：Decision::Accept 同时入匹配桶与导航队列，Decision::Reject 只入导航队列"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-inline-flow.html" title="内联过滤的两条分岔：Decision::Accept 同时入匹配桶与导航队列，Decision::Reject 只入导航队列" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`InlineFilterSearch` 把普通 `Knn` 参数与可选的 `AdaptiveL` 打包成一种搜索参数：用带谓词的 `FilteredAccessor` 展开束，接受的点同时进入导航优先队列 `scratch.best` 和匹配列表 `matched_results`，并周期性用已见样本的命中比例重算搜索窗口 `l_search`；在开始时到达一定采样量后才第一次评估，直到采样中出现匹配或到达窗口上限。

## 机制是什么

内联过滤和普通“搜完再筛”的差别在于谓词什么时候起作用。普通路径只按距离导航，到后处理才看谓词，拒绝点消耗了窗口却不产生结果，占掉的名额无法补回；内联路径在访问时就问 `QueryLabelProvider::is_match`，但无论答案是什么，节点都进导航队列，所以被拒节点不会堵住前进路径，只是不进入结果桶。匹配列表是额外的、只累积接受者的容器，导航队列保持与普通搜索相同的容量 L 语义。搜索结束时取匹配列表前 L 个交给后处理，同属搜索的常规输出管道。

自适应 L 解决的是另一件事：基础窗口 L 小时，搜索圈很小，强条件下圈内可能没有合格点，即使路径通畅也走不到那里。它先按不放大运行，数一数访问了多少节点、其中多少匹配；在采样量达到 `sample_count` 时，用 `matched / visited` 估算当前查询在已访问区域的命中比例，再按分段公式把基础 L 放大，并把放大后的容量配置给导航队列。若样本中一条匹配也没有，仅凭一个样本无法判断命中率有多低，就把下一次评估阈值翻倍继续观察；一旦样本里出现匹配，就停止后续重算。命中率高时放大倍数为 1，队列不变，所以这条机制不必在每个查询上付出。

<figure class="wiki-viz" data-viz="diskann-inline-adapt" data-kind="step-machine" data-title="采样的推进：第 N 个样本处估算命中率并按比例放大，零命中时阈值翻倍直到出现匹配或到达上限"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-inline-adapt.html" title="采样的推进：第 N 个样本处估算命中率并按比例放大，零命中时阈值翻倍直到出现匹配或到达上限" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`InlineFilterSearch` 只有两个公开字段：`inner: Knn`（提供 `l_value` 与 `beam_width`）与 `adaptive_l: Option<AdaptiveL>`，构造器 `InlineFilterSearch::new(inner, adaptive_l)` 不校验、不合并参数。`AdaptiveL` 保存两个私有字段 `sample_count` 与 `scale_factor`，构造器 `AdaptiveL::new(sample_count, scale_factor)` 规定 `scale_factor >= 1.0`（否则 `ScaleFactorLessThanOne`）与 `sample_count >= 10`（否则 `SampleCountLessThanTen`）；源码注释给出的理由是命中率若大于 10% 十个样本内总会碰到，标准化的倍增曲线也会在 N 较小时估得过强。它有 `sample_count()` 与 `scale_factor()` 访问方法。

内部函数 `inline_filter_search_internal` 的局部状态可分为三组：结果侧，`matched_results: Vec<Neighbor<I>>` 单独收集全部 `Accept` 邻居，不和导航队列混放；导航侧沿用 `SearchScratch`，`best` 是容量为 L 的 `NeighborPriorityQueue`，`visited` 是已访问集合，`beam_nodes` 是本轮束，`hops`、`cmps` 为累计计数，`search_scratch(l, num_starting_points)` 借出时为起点留出额外容量；采样侧有 `sample_visited`、`sample_matched`、`next_adaptive_l_sample: Option<usize>`。每次循环还复用两个局部向量：`one_hop_neighbors` 暂存本轮所有邻居的 `(Decision, distance)`，`beam_nodes` 是当前束。`Ret` 结构把结束后的三样东西一起返回：`cmps`、`hops` 与 `matched_results`。

| 位置 | 存的内容 | 生命周期 |
|---|---|---|
| `AdaptiveL.sample_count` | 首次估算所需样本量 N | 跨查询只读复制 |
| `next_adaptive_l_sample` | 下次估算的已访问计数阈值，从 `Some(N)` 起步 | 单次查询，可翻倍或变 `None` |
| `sample_visited`、`sample_matched` | 累计样本数与命中数 | 单次查询，含起点与每层邻居 |
| `matched_results` | 所有谓词通过的邻居（随时可超出 L） | 搜索结束排序后取前 L |
| `scratch.best` | 按距离有序的导航候选，容量随放大而变大 | 单次查询，实际容量加起点 |
| `original_l_search` | 调用方给的 L，所有重算都以它为底数 | 整次查询不变 |

六个字段各属不同层次，初读时最容易把它们混为一个“窗口”。`AdaptiveL` 是调用方构造并交给搜索器的配置，生命周期长于一次查询，只读不改；`original_l_search` 与候选队列、样本计数、下一阈值都在一次 `search` 调用内从无到有；`matched_results` 是结果侧累积容器，导航侧 `best` 是容量可变的优先队列；只有后者被 `resize` 改动。`sample_count` 与 `scale_factor` 都是纯数值，没有函数指针或闭包，因此自适应策略对所有过滤谓词一视同仁，换谓词不影响相关配置怎么解释。需要注意 `adaptive_l` 的类型是 `Option<AdaptiveL>`，`None` 表示不启用放大但保留内联过滤的全程行为，两种情形在搜索器入口共用同一个函数，`adaptive_l` 取不到值时不会访问阈值与倍率的取值路径。

<figure class="wiki-viz" data-viz="diskann-inline-records" data-kind="collection-state" data-title="一个查询结束时的三类记录：scratch.best 里的导航候选、matched_results 里的全部接受者、以及后处理拿到的前 L 个"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-inline-records.html" title="一个查询结束时的三类记录：scratch.best 里的导航候选、matched_results 里的全部接受者、以及后处理拿到的前 L 个" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 一、构造参数时的两道数值门槛

`AdaptiveL::new` 用 `f64` 的 `scale_factor` 与 `usize` 的 `sample_count` 做检查，合格后只保存两值。`InlineFilterSearch::new` 不做任何额外校验，直接把 `Knn` 与可选配置封装，`Knn` 自身的 `l_value >= 1`、`beam_width >= 1` 约束在构造 `Knn` 时已经生效。磁盘层把 `AdaptiveL::new(10, 16.0)` 这类数值放进枚举 `SearchMode::InlineFilter { filter, adaptive_l: Option<AdaptiveL> }`，再由 `DiskIndexSearcher::search_internal` 分支构造 `InlineFilterSearch` 交给索引执行。同一个枚举中 `adaptive_l: None` 表示只做内联跟踪、不放大窗口；两者共享同一段 `inline_filter_search_internal`，区别只在传参。

### 二、判定在访问器一侧完成

`InlineFilterSearch::search` 的访问器约束是 `S::SearchAccessor: FilteredAccessor`。磁盘路径在 `filter_search` 中把调用方给的闭包包装成 `FnLabelProvider`（实现 `QueryLabelProvider<u32>` 的 `is_match`，每次调用多一层间接调用），再用 `labeled::Filtered::new(strategy, label_provider)` 包装策略；访问器的 `start_point_distances`、`expand_beam_filtered` 会把每个 ID 经 `decide` 变成 `Decision::Accept` 或 `Decision::Reject`，同时带上到查询的距离。内联搜索器本身不保存谓词函数，只消费给出的决策。

### 三、起点就区分两种记录

入口先取 `num_starting_points`，从索引借出带起点余量的暂存区。随后调用 `start_point_distances`：每个起点无条件进 `visited` 并 `best.insert`。然后如果决策是 `Accept`，再把同样的 `Neighbor` 推进 `matched_results`。所以被拒的起点第一轮就能被取为前沿，但不会成为输出结果；接受起点则在结果桶里多一份记录。`SearchScratch::best` 满时按距离丢弃更远的新插入，所以导航队列只留 L 个，而匹配列表和结果桶没有被拒起点污染。

### 四、每一轮的束、展开与双路写入

循环开始先看 `accessor.terminate_early()`；这是访问器可选的提前结束信号，默认实现为假。随后从 `best` 顺序取最近未访问者填满 `beam_nodes`（`closest_notvisited`），每取一个用 `search_record.record` 记录供调试与可观测性使用，队列空则提前结束。接着 `expand_beam_filtered(beam_ids, NotInMut::new(&mut scratch.visited), |id, distance| one_hop_neighbors.push((id, distance)))` 同时完成访问去重与邻居求距；`Decision` 的归属由访问器判定。回到搜索器后，`Accept(id)` 先推 `matched_results`、`sample_matched += 1`，然后不论结果，都用 `decision.into_inner()` 取到原始 ID 插进 `best` 并 `sample_visited += 1`。本轮结束再用 `one_hop_neighbors.len()` 加到 `cmps`，`beam_nodes.len()` 加到 `hops`。这与多跳搜索的 accepted-only 第二跳相反，导航不受过滤结果限制。

### 五、评估时机：达到下一个阈值才重算

只有传入了 `adaptive_l` 且 `next_adaptive_l_sample` 仍为 `Some(threshold)`，并且 `sample_visited >= threshold` 才进入评估。重算调用 `compute_adaptive_l(original_l_search, sample_visited, sample_matched, adaptive_l.scale_factor)`，得到候选 `new_l`。只有 `new_l > scratch.best.search_l()` 时才调用 `scratch.resize(new_l)`，放大队列容量；`resize` 走 `NeighborPriorityQueue::reconfigure`，把 `search_param_l` 与 `capacity` 都设成新值，保留已有条目并调整数组存储。若 `new_l` 等于或小于当前窗口，什么也不做。评估后的下一阈值由 `next_adaptive_l_sample_threshold(next_sample, sample_matched)` 决定：这一轮样本有匹配则返回 `None`，从此不再评估；否则返回 `next_sample.checked_mul(2)`，若翻倍溢出则同样变为 `None`。由于翻倍需要继续观察，零命中查询可能依次在 N、2N、4N…个样本处评估。注意源码的触发条件用 `sample_visited >= next_sample` 而不是相等判断，阈值只是下限：一轮循环可能一次增加数个样本，累计访问数越过阈值后，下一次检查立刻按实际累计数重算倍数，不会回退到阈值对应的样本数。

### 六、倍数的分段公式与上限夹取

`compute_adaptive_l` 先由 `matched / visited` 得到 `specificity`；`matched == 0` 时按 `1 / visited` 估算（把当次间隔视作至少一条潜在命中），`visited == 0` 直接返回 `base_l * max_multiplier`（仅在测试中会如此构造）。倍数分段为：`specificity >= 0.5` 时取 1；`0.1 <= specificity < 0.5` 时取 2；低于 0.1 时取 `2^(-log10(specificity))`，这样 10% 恰好 2 倍，1% 为 4 倍，0.1% 为 8 倍，呈对数刻度。最后用 `clamp(1.0, max_multiplier)` 把倍数夹在 `[1, scale_factor]` 内，返回 `(base_l as f64 * multiplier) as usize` 向下取整。`scale_factor` 就是注释里的预设最大倍数：它同时是调参的上界与 `sigma` 在乘法中的封顶，不能把它理解成“放大多少就一定是多少”。

### 七、为什么零命中会多次评估而一旦命中就停

采样估算依赖样本里匹配出现的比例，若第一次评估零命中，`1/visited` 给出的倍数可能偏低，放大的 L 不够大，搜索仍找不到匹配。翻倍阈值让样本继续积累，同时按新的 `1/visited` 得到更大的倍数再试。一旦 `sample_matched` 非零，阈值函数返回 `None`，后续不再评估，避免用较少的样本反复放大窗口导致延迟失控。这里的 `sample_matched` 是到那时为止的累计命中数（起点与历轮邻居都算），阈值是否继续翻倍也看这个累计值是否为零，而不是只看上一轮间隔里的增量；因此“出现匹配就停止重算”必须按累计值理解。

### 八、查询结束后结果桶如何排序输出

循环退出后，`matched_results` 用 `sort_unstable_by(neighbor::ord::fast_distance)` 升序排列。与导航队列不同，这个结果桶不受 L 容量约束，若搜索展开足够多，它可能积累超过 L 个接受者，但最终传给 `processor.post_process` 的是 `matched_results.into_iter().take(self.inner.l_value().get())`，即按距离取前原 L 个再交后处理，后处理再受输出缓冲容量限制。因此请求 k 小于 L 时结果条数可能小于 L；请求 k 大于 L 时最多拿到 L 条。返回的 `SearchStats` 由 `cmps`、`hops`、`result_count` 与固定为假的 `range_search_second_round` 组成。

### 九、放大后的容量与普通搜索的差异

`Knn` 里的 `l_value` 构造后不再变化，搜索器把它作为 `original_l_search` 保留；放大只改 `scratch.best` 的 `search_param_l` 和容量。所以一次查询的实际窗口是初始 L 与「最后一次成功放大后的值」之一，进程里的 `next_adaptive_l_sample` 与累计计数也随之废弃，不跨查询复用。`NeighborPriorityQueue::insert` 在固定模式下满时只在新元素比队尾近才插入并把旧的挤掉，由于容量已经变大，能留下的候选变多，后续束更容易选出离查询更近的候选并访问它们的邻居。过程不会因为窗口变大就回补已错过的分支，所以放大只改变之后的前沿，不追溯纠正之前发现的集合。

### 十、测试与回归覆盖的线索

模块内的单元测试验证 `AdaptiveL::new` 的两类错误、零匹配时阈值翻倍的序列 `[100,200,400,800]` 及 `usize::MAX` 返回 `None`、分段区域（1000 中 500 与 900 命中都按 1 倍，100 与 499 按 2 倍，10 条按约 400、1 条按约 800，均带 ±1 容差）、零匹配时逆转 `visited` 的估算，以及倍数被 `max_multiplier` 夹取。`graph/test/cases/inline.rs` 的三层网格测试直接对照：同一图、同一标签、`l_search=2, k=1` 时不带自适应得到 0 条，带上 `AdaptiveL::new(10, 16.0)` 则找到末层匹配点，只返回标签允许的层。

### 十一、文档与代码的若干不一致应回读源码

源码顶部注释的分段表写着 `10% ≤ specificity < 50% → 2× L` 与 `specificity < 10% → 2^(-log10(specificity))`，与 `compute_adaptive_l` 的实现一致；代码中 modest specificity 的注释却写了“2^(−log10)”，正确是 `2.0_f64.powf(neg_log10)`。另有注释称零命中时将样本量翻倍并“重新计算自适应 L”，但真正重算只在达到下一个阈值时发生；出现匹配后停止重算的规则与代码一致。测试函数名 `test_adaptive_l_sample_thresholds_double_only_without_matches` 也对得上 `next_adaptive_l_sample_threshold`。阅读时以函数体为准，注释仅作线索。

## 一次操作里数据怎么变

设 `l=8`、`beam_width=4`、`AdaptiveL::new(10, 16.0)`，匹配率假设约为 5%。起点 3 个，其中 1 个匹配。`sample_visited=3`，`sample_matched=1`，`next_sample=Some(10)`，`best.search_l()=8`。第一轮取 4 个前沿，展得 7 个新邻居：其中命中 0 个。这样 `sample_visited=3+7=10`，达到 10 的阈值。`specificity = 1/10 = 0.1`，落在 `0.1 ≤ s < 0.5`，倍数 2，`new_l = 8*2 = 16 > 8`，调用 `scratch.resize(16)`。本轮样本里 `sample_matched=1` 非零，`next_adaptive_l_sample` 变为 `None`，之后不再评估，尽管整体命中率比估算的 10% 低。

若第一轮 7 个新邻居中仍无命中，则 `sample_matched=1` 依然来自起点，阈值判断 `next_adaptive_l_sample_threshold(10, sample_matched)` 看到的累计值是 1 而不是 0，也会立刻返回 `None`。也就是说“首次样本内已有匹配就不翻倍”是针对累计计数，而非这一轮新样本，示例中的起点命中已经让后续重算停止。若去掉起点命中：`specificity = 1/10 = 0.1 → 2× → L=16`，阈值翻倍到 20；下一轮访问 10 个，累计到 20 仍无命中，估算 `1/20=0.05 → 2^1.301≈2.46× → 8*2.46≈19`，但 `19 > 16` 才放大到 19；阈值继续翻倍到 40，以此类推。由于放大按 `1/visited` 取对数刻度，样本越大给的上限越高，最终被 `scale_factor` 夹住，因此设了 16 的封顶后最大窗口是 128。若 16 倍仍未找到，搜索在队列耗尽或访问器要求终止时结束，没有额外的失败状态。

结果侧随例子变化：`matched_results` 只会追加 `Accept` 邻居，即便队列因 L 截掉了它们的导航位置。最后按距离排序后取原 L 个。

网上常用的表述是“命中率低时窗口自动放大”，但从源码看，命中的停止规则比这更细，而且被动停止之后窗口保持当前值继续搜索。真正的运行状态是：本查询是否已出现至少一次命中，已经通过；只要某次采样之后累计命中非零，后续阈值就变成 `None`，即便观测到的命中率很低也不再重算。因此更难从命中率反推某次查询是否放大过，需看运行日志或阅读是否进入了 `compute_adaptive_l` 分支。

<figure class="wiki-viz" data-viz="diskann-inline-shift" data-kind="curve-plot" data-title="示意：命中率越低所需的基础窗口越大；自适应窗口随命中率按分段倍率放大，但不超过 scale_factor 倍"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-inline-shift.html" title="示意：命中率越低所需的基础窗口越大；自适应窗口随命中率按分段倍率放大，但不超过 scale_factor 倍" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 关键取舍

内联过滤把谓词移到访问路径上，命中率低时靠窗口放大补回 roam 范围，代价是更多的图访问和距离比较。普通后置过滤在命中率很低时更糟，因为不匹配的点白占了窗口；内联过滤则让它们带路，只花了访问判定而不必重复求距。对每次访问都问谓词可能很贵（例如条件表不在内存里），此时把谓词挪到访问路径上的成本要单独估算。自适应 L 让调用方按查询决定花多少代价，但 `scale_factor` 的封顶仍然可能不够；有界窗口下的召回没有保证。可调的旋钮有三组：基础 L 与 `beam_width` 决定起步范围，`sample_count` 决定多快开始估算，`scale_factor` 决定上限。

## 边界与常见误解

- **放大不是每个查询都触发。** 命中率高时倍数为 1，不调用 `resize`；只有 `new_l` 严格大于当前 `search_l()` 时才放大。对命中率低于 50% 但 `scale_factor=1.0` 的配置，计算得出 2 也被夹回 1，什么都不会发生。
- **没有匹配就不翻倍是过强的说法。** 实际规则由累计 `sample_matched` 是否为零决定样本阈值是否翻倍，由本次计算 `specificity` 是否为零决定公式是否用 `1/visited`。已有起点命中既不会让结果桶为空，也不会让样本阈值继续翻倍。
- **自适应只放大不缩小。** 代码中只出现 `if new_l > scratch.best.search_l()` 才 `resize`，没有缩回原 L 的分支；`Knn` 里的 `l_value` 始终是原值，`original_l_search` 也从未被改写。虽然 `NeighborPriorityQueue::reconfigure` 本身能缩小，但搜索器从不利用这一能力。
- **`sample_count >= 10` 是接口校验，不是召回保证。** 测试里确有 `AdaptiveL::new(10, 16.0)` 能找到匹配的层，但样本小可能高估或低估命中率；文档示例对 1% 命中率给出的 4 倍只是默认估计，不是统计置信区间。
- **磁盘模式与核心库不是同一入口。** 磁盘用 `SearchMode::inline_filter(predicate, adaptive_l)` 把闭包适配成 `FnLabelProvider` 后交给 `labelled::Filtered`，再走 `InlineFilterSearch`；核心库路径需要调用方自己组合 `InlineFilterSearch` 与 `labeled::Filtered`。内存库的 `Filtered` 作用域也有 `inline_filtered` 方法，但那是不同的包装棱角。
- **放大后的容量与普通搜索的差异。** 可以这样自查：只传 `adaptive_l: None`，搜索行为就退化为带内联过滤的普通 KNN，`best` 容量始终为 L，结果桶是全部 `Accept`。传入 `Some` 且实际触发 `resize` 之后，`best` 从 L 变为更大的窗口，结果桶的取用上限却仍是 `original_l_search`。要得到更多结果，提升基础 L 的收益与放大规则的影响需要分别评估。

## 源码落点

- [AdaptiveL 与参数校验](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/inline_filter_search.rs#L26-L71)：`sample_count`、`scale_factor` 与两类错误。
- [inline_filter_search_internal](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/inline_filter_search.rs#L182-L299)：双路写入、采样与重配。
- [compute_adaptive_l 的分段与夹取](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/inline_filter_search.rs#L309-L345)：公式、零命中估算与上限。
- [labeled::FilteredAccessor](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/ext/labeled.rs#L162-L218)：`decide` 与 `EvalFiltered`。
- [SearchMode::inline_filter 与磁盘调用](https://github.com/microsoft/DiskANN/blob/main/diskann-disk/src/search/search_mode.rs#L88-L119)：闭包包装与入口分支。

## 参考

- [InlineFilterSearch 的 Search 实现与输出截断](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/inline_filter_search.rs#L105-L170)：`stats` 组装与 `take(l_value)`。
- [自适应 L 单元测试](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/inline_filter_search.rs#L362-L435)：阈值、分段与夹取。
- [三层网格对比测试](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/test/cases/inline.rs#L382-L549)：自适应开与关。
- [NeighborPriorityQueue 的插入与重配](https://github.com/microsoft/DiskANN/blob/main/diskann/src/neighbor/queue.rs#L131-L172)：窗口满后的淘汰与 `reconfigure`。

## 与主核 / AI 的关系

带权限或租户约束的检索是 RAG 的常见约束，命中率取决于查询的具体条件。内联过滤使条件苛刻时不必把基础 L 调成最坏值，自适应 L 让这种调整按查询自动进行；代价是查询延迟不再由配置的某个窗口直接封顶，而受 `scale_factor` 和实际图遍历影响。上线时应在固定样本上校准 `sample_count` 与 `scale_factor`，别把注释中的示例倍数当作所有数据集的效果。放大只改导航容量，不会改变结果桶的截取上限。

读这段实现时可以记住一个朴素的心智模型：它先用原窗口跑，数到第 N 个已见节点时看一眼命中比例，比例高就什么也不做；比例低到公式给出更大的窗口就换大一号，以后不再反复调整；若先前的样本里一个匹配都没有，就再看一倍多的样本再试，直到看见匹配或者到达倍数上限。任何推广为“窗口按命中率连续调整”的表述都比代码做得更多，不能据它推断延迟上界或召回保证。
