---
project: qdrant
feature: hnsw-filtered-search
title: 带过滤 HNSW 搜索：FilteredScorer 过滤加 ACORN
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/index/hnsw_index/point_scorer.rs
    symbols: [FilteredScorer, ScorerFilters, check_vector, check_batched, score_points, score_points_unfiltered]
  - path: lib/segment/src/index/hnsw_index/graph_layers.rs
    symbols: [search_on_level, search_on_level_acorn, evenly_spaced, SearchAlgorithm]
  - path: lib/segment/src/index/hnsw_index/search_context.rs
    symbols: [SearchContext, lower_bound, process_candidate, with_entries]
  - path: lib/segment/src/index/hnsw_index/hnsw/read_view/dispatch.rs
    symbols: [search, search_vectors_with_graph_filtered, filtered_graph_algorithm, resolve_for_query_vectors]
  - path: lib/segment/src/types.rs
    symbols: [AcornSearchParams, ACORN_MAX_SELECTIVITY_DEFAULT, SearchParams]
  - path: lib/segment/src/index/query_optimization/optimized_filter.rs
    symbols: [OptimizedFilter]
---

# 带过滤 HNSW 搜索：FilteredScorer 过滤加 ACORN

## 先讲个场景

你已经熟悉不带过滤的 HNSW 搜索：从入口点逐层贪心下降，零层用 `SearchContext` 的 `nearest` 与 `candidates` 宽束扩散。现在加一个条件——用户只想看 `city = "北京"` 且 `price < 100` 的点。问题来了：图是按向量相似度连的边，完全不知道 payload 条件；游走时碰到的大量邻居根本不满足条件，算它们的距离是白费功夫；更糟的是，过滤会把图的路径切断——一个满足条件的点可能只有不满足条件的邻居，标准 HNSW 从入口走过去时会在半路卡住，到不了那片匹配区域，召回率骤降。

qdrant 用两层机制应对。`FilteredScorer` 把过滤做成打分器的前置关卡：邻居在算距离之前先过 payload 条件与删除位图，不过的邻居不进候选集、不继续扩散。而当过滤足够"稀疏"（估算命中数占可用向量数的比例不超过阈值）时，它改走 ACORN-1 算法：被过滤掉的邻居不再直接放弃，而是从它们再走一跳（2-hop），通过"穿过被过滤点"找到藏在后面的匹配点。这一页把这条带过滤的搜索链讲透：从 `dispatch` 的路径选择、`FilteredScorer` 的双道检查、到 `search_on_level` 与 `search_on_level_acorn` 两套扩散逻辑的差异，让你理解过滤为什么既省算又伤召回、以及 ACORN 是怎么把召回补回来的。

## 一句话职责

带过滤 HNSW 搜索先由 `dispatch` 按过滤基数估算决定走全扫还是图、走图时再由 `filtered_graph_algorithm` 按选择性决定是否启用 ACORN；`FilteredScorer` 在每次打分前用 `ScorerFilters` 挡掉不满足 payload 或已删除的邻居，普通图搜索直接在零层扩散合格邻居，ACORN 则在邻居被过滤时多走一跳（2-hop）穿过过滤区域维持连通。

## 机制是什么

### 过滤把图搜索劈成两半

图索引的连边依据是向量相似度，payload 条件是另一套完全不同的维度。把过滤塞进图搜索会遇到两个矛盾。其一，效率：如果先算距离再过滤，大量不满足条件的邻居白算了距离——过滤应该前置到算距离之前。其二，正确性：图的导航依赖"每一步都走向更近的点"，但被过滤点不能作为候选，路径一旦遇到连续的不匹配区域就断了，标准贪心会停在错误的地方。这两个矛盾分别由 `FilteredScorer`（前置过滤）和 ACORN（路径补偿）解决——前者管"算不算"，后者管"走不走得到"。

### FilteredScorer 的组成

`FilteredScorer` 有三个字段：`raw_scorer: Box<dyn RawScorer>` 是底层距离打分器，`filters: ScorerFilters` 是过滤关卡，`scores_buffer` 是复用的分数缓冲。`ScorerFilters` 又有两个字段：`filter_context: Option<OptimizedFilter>` 是从 payload 条件优化出来的检查器、`deleted: NotDeletedChecker` 是删除位图检查。也就是说，一个点要作为候选，必须同时满足"没被删除"与"符合 payload 条件"两道检查——这正是 `check_vector` 实现的：`self.deleted.check_infallible(point_id) && self.filter_context.as_ref().is_none_or(|f| f.check_infallible(point_id))`。

### 过滤前置在 score_points

`FilteredScorer::score_points` 是图搜索每轮调用的核心。它先对传入的 `point_ids` 调 `check_batched(point_ids, Select::Matches, Rest::Discard)`，把不满足条件的点原地丢弃、只留下匹配的，再用 `limit` 截断，最后把剩下的点交给 `score_points_unfiltered` 算真实距离。注意它就地修改 `point_ids`（注释明确警告 "This input will be wrecked during the execution"）——这是为了避免分配新向量，图搜索传进来的本来就是复用的临时缓冲。批量检查 `check_batched` 先过删除位图、再过条件检查器，两道都按 64 位字成批处理，热路径上没有逐点分支判断的开销。

### 三条路径的分派

`dispatch.rs` 的 `search` 是带过滤搜索的总调度。无过滤时，若段被禁用图（`m=0` 且 `payload_m=0`）、请求 `exact`、或可用向量数小于 `full_scan_threshold`，走 `search_plain_unfiltered_batched`，否则走 `search_vectors_with_graph`。有过滤时先估算基数 `estimate_cardinality` 并用 `adjust_to_available_vectors` 调整：估算上界 `max < full_scan_threshold` 走全扫（`small_cardinality` 遥测）、下界 `min > full_scan_threshold` 走图、落在中间则用 `sample_check_cardinality` 采样判定。`exact` 或图禁用时也直接走全扫。这套分派保证"过滤很稀时全扫、过滤很宽时走图"——而 ACORN 只可能在走图这条路里出现。

### ACORN 的启用条件

`filtered_graph_algorithm` 决定走 HNSW 还是 ACORN。先看请求有没有 `params.acorn` 且 `enable` 为真，没有就用 HNSW。然后算选择性：`selectivity = query_cardinality.exp as f64 / available_vector_count as f64`，即"估算命中数 / 可用向量数"。`max_selectivity` 取请求值或默认 `ACORN_MAX_SELECTIVITY_DEFAULT = 0.4`。当 `selectivity <= max_selectivity` 时用 ACORN，否则用普通 HNSW。注意是"选择性低（命中少）才用 ACORN"——这正对应"过滤切断图路径"最严重的场景。源码注释还指出，理论上删除点多的段也该用 ACORN，但那种段通常很快被优化器挑走重建，所以实际不做。

### 为什么过滤稀疏反而更该用 ACORN

直觉上命中少应该走全扫更快，但当估算基数没小到触发全扫、又稀疏到足以切断图时，普通 HNSW 的召回会很差：满足条件的点分散在图里、彼此不相连，贪心走到一个匹配点附近就停了，找不到其他匹配点。ACORN 的核心洞察是：被过滤掉的点虽然不能作为结果，但它们是图的"桥梁"——从匹配点穿过一个不匹配邻居再走一跳，往往能落到另一个匹配点。这就是 ACORN-1：允许 2-hop 穿越过滤区域，用一点额外打分换回召回。

<figure class="wiki-viz" data-viz="qdrant-filtered-hnsw-filter-fork" data-kind="flow-chart" data-title="候选先过过滤条件再入候选集的分叉判定流程"></figure>

## 数据结构长什么样

### ScorerFilters 的双道检查

| 字段 | 类型 | 作用 |
|---|---|---|
| `filter_context` | `Option<OptimizedFilter>` | payload 条件优化后的检查器，按位批量判断点是否命中 |
| `deleted` | `NotDeletedChecker` | 删除位图检查，判断点是否未删除 |

`check_vector` 把两道检查用 `&&` 串起来：删除检查在前、条件检查在后（`is_none_or` 表示没条件时直接通过）。`check_batched` 按 `Select::Matches` / `Select::NonMatches` 两种模式成批处理，先删后过滤，返回通过的点数并把匹配点紧凑排到切片前部。这套结构让同一份过滤逻辑既服务逐点检查（`peek_top_iter`）又服务批量检查（`score_points`）。

### AcornSearchParams

`AcornSearchParams` 定义在 `types.rs`，两个字段：`enable: bool` 默认 false（ACORN 默认关闭），`max_selectivity: Option<OrderedFloat<f64>>` 默认 `None`（使用时回退到 `ACORN_MAX_SELECTIVITY_DEFAULT = 0.4`）。注释把选择性定义为"估算满足条件的点数 / 总点数"，0.0 表示从不用、1.0 表示总用。默认值 0.4 意味着：当过滤命中不超过四成时启用 ACORN。这个参数挂在 `SearchParams.acorn` 上，按请求传入，不改图结构。

### SearchContext 的双容器

ACORN 与普通搜索共享同一个 `SearchContext`：`nearest` 是定长最小堆、装当前最优 ef 个点、堆顶是最差的一个；`candidates` 是最大堆、装待扩展点、每次 pop 取最高分。两者配合 `lower_bound()`（取 nearest 堆顶分）实现提前终止——popped 候选分数低于下界就停，因为剩下的只会更差。ACORN 只是换了"邻居怎么收集"，`SearchContext` 的候选维护、下界判断、结果输出完全不变。

### ACORN 的两张访问表

`search_on_level_acorn` 借出两张 `VisitedListHandle`：`hop1_visited_list` 标记已作为结果打分或已安排 2-hop 探索的点，`hop2_visited_list` 标记已作为 2-hop 邻居探索过的点。注释特别说明：在 hop2 表里的点不妨碍它之后作为 1-hop 被处理——两张表职责不同，一张管"是否要再次探索"、一张管"2-hop 是否已走过"。普通 `search_on_level` 只用一张 visited 表，这是两者在数据结构上最直观的差别。

### ACORN 的工作缓冲

`search_on_level_acorn` 预分配三个向量：`to_score`（待打分点）、`to_explore`（待走 2-hop 的不匹配邻居）、`tail_bridges`（尾部不匹配邻居的候选桥）。容量按 `hop1_limit * hop2_limit.min(16)` 估算，`m=0`（只有 payload 边）时退化到 `16*16`。`to_score` 与 `to_explore` 每轮循环 `clear()` 复用，不在热路径分配。`hop1_limit` 与 `hop2_limit` 都取 `get_m(level)`，且是"每次探索的预算"而非总量——注释说这是为了避免图链接多时过度打分。

### OptimizedFilter 的来源

`ScorerFilters.filter_context` 装的是 `OptimizedFilter`，不是原始 `Filter`。它由 `payload_index.filter_context_for_serial_checks` 或查询优化器从用户的过滤条件编译而来，内部会按各字段索引的估算成本重排条件顺序（命中率低的条件先查）。把它塞进 `ScorerFilters` 的好处是：图搜索每轮只需调用统一的 `check_batched`，不必关心底层是数值、布尔还是全文索引——优化器已经在编译阶段选好了检查器与顺序。这也是"过滤前置"能同时兼顾速度与正确性的基础。

### 删除检查器的双位图

`NotDeletedChecker` 同时持有 `point_deleted` 与 `vec_deleted` 两张位图：前者来自 id_tracker 的点删除标记，后者来自向量存储的向量删除标记。`check_vector` 用它的 `check_infallible` 一次判完。当查询上下文提供了跨段一致的 `deleted_points` 时，上层会用它覆盖本段视图——这与全扫路径的做法一致，保证同一节点在段内与跨段查询里被同样判定为删除或存活。

<figure class="wiki-viz" data-viz="qdrant-filtered-hnsw-candidate-state" data-kind="collection-state" data-title="过滤后候选集此刻装入的合格点与 ACORN 两跳缓冲状态"></figure>

## 怎么实现的

### 从 dispatch 到图搜索的入口

`HNSWIndexReadView::search` 先处理 `top == 0` 短路，再算 `is_hnsw_disabled = (m == 0 && payload_m == 0)` 与 `exact` 标志。`exact` 请求会克隆一份 params、把量化全部关掉（`ignore: true, rescore: false, oversampling: None`），保证精确打分。有过滤时先 `estimate_cardinality` 得原始估算，再用 `adjust_to_available_vectors` 把它按可用向量数与 id_tracker 的可用点数调整。这步调整很关键：payload 索引的估算可能包含已删除或延迟点，调整后才是搜索真正面对的命中规模。

### 基数估算的三段判定

过滤路径的规模判定分三段。`query_cardinality.max < full_scan_threshold`：上界都小于阈值，必定是小结果，走 `search_vectors_plain`（遥测记 `small_cardinality`）。`query_cardinality.min > full_scan_threshold`：下界都超过阈值，必定是大结果，走 `search_vectors_with_graph_filtered`。落在中间（估算区间跨过阈值）时，`sample_check_cardinality` 从可用点里采样、用 `filter_context_for_serial_checks` 逐点检查，判定是否超过阈值。这套"上界/下界/采样"三段法避免了对估算区间的大结果做无谓采样——只有在真正不确定时才付出采样成本。

### 多查询向量的过滤器解析

`resolve_for_query_vectors` 处理一次请求带多个查询向量的情况。注释说"图搜索对每个查询向量各自检查过滤，多个向量时先解析出命中的点集可能更便宜"。它构造 `FilterChecks::Lazy { expected_checks: graph_filter_checks(...) }`，调公共的 `resolve_for_query_vectors` 决定是否先把过滤物化成点集。单向量（`query_vectors < 2`）直接返回 None，不做物化——这是"多个查询共享过滤成本"的优化，与全扫路径的 `FilterChecks::Full` 形成对照。

### FilteredScorer 在每轮的调用

普通 `search_on_level` 的主循环与无过滤时几乎一样：从 `candidates` pop 候选、判 `lower_bound` 提前终止、用 `for_each_link` 收集未访问邻居到 `points_ids`、交给 `points_scorer.score_points(&mut points_ids, limit)`。区别全在 `score_points` 里：它先 `check_batched` 把不满足过滤或已删除的邻居丢弃，再截断到 `limit` 个，最后 `score_points_unfiltered` 算距离。图游走层对过滤几乎无感——邻居照常从边里取出，只是打分前多了一道关卡。被过滤掉的邻居不进 `nearest`、不进 `candidates`，自然不会继续扩散。

### 普通图搜索为何在稀疏过滤下失效

把上面的循环推到极端：假设满足条件的点很稀疏，入口点及其大部分邻居都不满足条件。`score_points` 把邻居全过滤掉，`process_candidate` 没有新点入 `candidates`，候选堆很快空掉，`search_on_level` 提前结束，`nearest` 里只有几个偶然碰到的匹配点。这不是提前终止的错——下界判断在"队列里确实留着 ef 个最优点"的前提下才有效，而过滤让候选根本装不满。图的连通性被过滤切断了，这才是召回差的根源。ACORN 就是为这个场景准备的。

### ACORN 的 1-hop 收集

`search_on_level_acorn` 每轮从 `candidates` pop 候选后，先用 `try_for_each_link` 遍历直接邻居，按 `rank` 分头尾：`is_head = rank < hop1_limit`。对每个 hop1 邻居分三种情况。其一，已在 `hop1_visited_list`：跳过。其二，`points_scorer.filters().check_vector(hop1)` 为真（匹配）：标记 visited、推进 `to_score`，攒够 `hop1_limit` 就 break。其三，不匹配：若是 `is_head`（头部链接），标记 visited 并推进 `to_explore` 准备走 2-hop；否则推进 `tail_bridges`。这个"头尾分流"让高 rank 的尾部不匹配点也有机会当桥，但不无限制全收。

### evenly_spaced 的尾部桥采样

尾部不匹配邻居不会全部用于 2-hop——`evenly_spaced(&tail_bridges, hop1_tail_limit)` 从里均匀取最多 `hop1_limit` 个。`evenly_spaced` 的实现很简洁：`picks = min(items.len(), limit)`，然后 `items[j * items.len() / picks]`。这保证桥点在尾部邻居里均匀分布，而不是只取最前面的几个——图链接的顺序往往按某种局部性排列，均匀采样能覆盖更广的区域。选中的尾部桥标记 visited 后推进 `to_explore`。

### ACORN 的 2-hop 穿越

对每个 `to_explore` 里的不匹配 hop1，`search_on_level_acorn` 再 `try_for_each_link(hop1, level, ...)` 走它的邻居 hop2。若 hop2 已在 `hop1_visited_list` 或 `hop2_visited_list.check_and_update_visited(hop2)` 为真（已走过），跳过；否则若 `check_vector(hop2)` 为真（匹配），标记进 `hop1_visited_list`、推进 `to_score`，攒够 `total_limit = to_score.len() + hop2_limit` 就 break。这样"匹配邻居 + 穿过不匹配点找到的二跳匹配邻居"一起进 `to_score`。注意 2-hop 找到的点被标记进 hop1 表，之后会像普通 1-hop 一样被扩散——桥接是临时的，结果点进入正常搜索流。

### 统一打分与过程化候选

收集完 `to_score` 后，`search_on_level_acorn` 调 `points_scorer.score_points_unfiltered(&to_score)`——注意是 `unfiltered`：候选在收集阶段已经逐点 `check_vector` 过，这里不必再过滤一遍。分数连同 idx 经 `search_context.process_candidate` 进 `nearest` 与 `candidates`。之后循环回到顶部 pop 新候选、判下界、走下一轮。`nearest`、`candidates`、`lower_bound` 与普通搜索完全共享——ACORN 只改了"每轮往 to_score 里收哪些点"，没动候选维护与终止逻辑。

### 提前终止与停止信号

两套搜索都在每轮顶部 `check_process_stopped(is_stopped)`，ACORN 的 2-hop 循环里也额外检查一次。取消请求能在任意一跳打断，不必等整轮扩散完成。`lower_bound` 提前终止在 ACORN 里同样有效——一旦 popped 候选不如当前最差结果，说明 ef 个更优点已经齐了。ACORN 的额外开销只在"候选还没满足下界"时发生，一旦接近答案就自然收敛，不会全程 2-hop。

### 遥测与算法归因

`search_vectors_with_graph_filtered` 按选中的算法把耗时记到不同计数器：`SearchAlgorithm::Hnsw` 记 `large_cardinality`，`SearchAlgorithm::Acorn` 记 `acorn`。加上无过滤的 `unfiltered_hnsw`、过滤全扫的 `small_cardinality` / `filtered_plain`，运维能从遥测里看到每条路径各被用了多少次、各自多快——这也是判断"ACORN 是否真的帮上忙"的实测入口。

### 图搜索的实际入口：按查询类型分派

`search_vectors_with_graph` 本身不直接跑图，而是按 `QueryVector` 的变体分派。`Discover` 查询走 `discover_search_with_graph`；`Nearest`、`RecommendBestScore`、`RecommendSumScores`、`Context`、`FeedbackNaive` 这些走 `search_with_graph`。两种入口最终都调用 `GraphLayers::search`，只是构造打分器的方式不同。换句话说，过滤与 ACORN 的逻辑位于这个分派之下——不管哪种查询形态，只要进了图，都经过 `FilteredScorer` 与 `search_on_level*` 这一层。这保证了带过滤搜索的一致性：过滤语义不会因为查询类型不同而改变。

### ACORN 在内联向量图上的降级

`search_with_graph` 有两条子路径。它先尝试 `search_with_vectors`（图内联了量化向量、且量化搜索启用时），否则回退 `regular_search`。关键边界是：源码在 `search_with_vectors` 里明确写着 ACORN 尚未在图内联向量上实现（`SearchAlgorithm::Acorn` 直接返回 `Ok(None)` 触发回退），而且这个分支把算法强制设成 `SearchAlgorithm::Hnsw`。也就是说，即使 `filtered_graph_algorithm` 选中了 ACORN，只要段用的是带内联向量的图格式，实际仍按普通 HNSW 搜索；ACORN 只在 `regular_search` 这条路径真正生效。这条降级不改变过滤语义（两条路径都过 `FilteredScorer`），只意味着 2-hop 补偿在内联向量段上不可用。

### 全扫侧使用的同一套 BatchFilteredSearcher

`search_plain_unfiltered_batched` 用的是与图侧同一个 `BatchFilteredSearcher`：先 `construct_plain_batch_searcher` 建好批量打分器（同样按是否启用量化选打分器、同样算 `oversampled_top`），再 `peek_top_visible` 按位图字扫全文，最后 `postprocess_plain_batch` 走与图侧相同的 `postprocess_search_result` 精排。这说明全扫与图搜索共享的不只是过滤检查器，连打分与后处理都是同一套——差异只在"候选怎么收集"：全扫按位图或过滤点集，图搜索按图边扩散。

<figure class="wiki-viz" data-viz="qdrant-filtered-hnsw-acorn-diff" data-kind="state-diff" data-title="普通 HNSW 与 ACORN 在同一稀疏过滤下的路径差异"></figure>

## 一次操作里数据怎么变

跟踪一次稀疏过滤查询：段内 1000 点，过滤只命中 20 点（选择性 0.02），`max_selectivity=0.4`，`ef=16`，图入口点不满足过滤。

| 阶段 | 普通 HNSW | ACORN |
|---|---|---|
| 算法选择 | selectivity=0.02 ≤ 0.4 →（若启用 acorn） | 启用 ACORN |
| 入口下降 | `search_entry` 逐层单点贪心，只走匹配邻居 | 同左 |
| 零层第 1 轮 | 弹入口，邻居全不匹配 → to_score 空 | 弹入口，不匹配邻居进 to_explore |
| 2-hop | 无 | 穿过不匹配邻居找到 3 个匹配点入候选 |
| 后续扩散 | 候选很快空，提前结束 | 匹配点进候选继续扩散 |
| 结果 | nearest 只有零星几点，召回低 | nearest 装满 ef 个，召回高 |

关键点有三处。第一，入口下降阶段两者都用 `search_entry`——ACORN 只作用于零层的宽束搜索，高层仍用单点贪心，因为高层图极稀疏、边少，2-hop 补偿在那里收益很小。第二，普通 HNSW 第 1 轮就"卡住"是典型的过滤断图：`score_points` 把不匹配邻居全丢弃，`process_candidate` 没有新点入候选，循环很快空。第三，ACORN 的 2-hop 不是无差别乱走——它只从"头部不匹配邻居 + 均匀采样的尾部桥"走，预算受 `hop1_limit` / `hop2_limit` 约束，避免图链接多时过度打分。

### 选择性阈值两侧的切换

若把过滤放宽到命中 600 点（选择性 0.6 > 0.4），`filtered_graph_algorithm` 返回普通 HNSW——这时匹配点密集、图连通性好，不需要 2-hop 补偿，ACORN 的额外打分反而是浪费。若把过滤收紧到命中 20 点但估算上界 `< full_scan_threshold`，dispatch 根本不会进图，直接走 `search_vectors_plain` 全扫——20 个点全扫比任何图游走都快。ACORN 真正发挥作用的是"中间地带"：估算基数没小到全扫、又稀疏到断图。

### 两跳之后的候选回流

ACORN 通过 2-hop 找到的匹配点被标记进 `hop1_visited_list` 后，会像普通匹配邻居一样进入 `nearest` 与 `candidates`，下一轮作为候选被 pop、再收集它的 1-hop 邻居——包括它的不匹配邻居（再走 2-hop）与匹配邻居（直接打分）。这形成一个"穿过过滤区域持续扩散"的链，直到 `lower_bound` 或候选耗尽。桥接点本身不进结果，只提供通路——这就是 ACORN-1 的精髓。

### 删除点的处理

`FilteredScorer` 的 `check_vector` 把删除检查与 payload 条件用 `&&` 串起来，删除点既不能作为结果、也不能作为桥——`to_explore` 只收"未删除但不匹配条件"的点。这保证 ACORN 不会穿过已删除的幽灵点。上层查询上下文的 `deleted_points`（跨段一致视图）与本段删除位图共同决定删除判定，与全扫路径一致。

## 关键取舍

### 取舍一：前置过滤省算但可能断图

`score_points` 先过滤再打分，省掉大量无效距离计算；但被过滤点不能进候选，图的路径会被切断。这是效率与召回的直接冲突——ACORN 用"多走一跳"把召回补回来，代价是额外遍历不匹配邻居的链接。

### 取舍二：选择性阈值把握 ACORN 的启用时机

`max_selectivity=0.4` 意味着"命中不到四成才启用"。太高的选择性下匹配点密集、图连通性好，ACORN 的 2-hop 是浪费；太低时估算基数会先触发全扫，轮不到图。`ACORN_MAX_SELECTIVITY_DEFAULT` 把这条边界量化成可配置参数，让用户能按数据分布调整。

### 取舍三：头尾分流与均匀采样控制 2-hop 预算

ACORN 不是对所有不匹配邻居都走 2-hop：头部（`rank < hop1_limit`）全收，尾部用 `evenly_spaced` 均匀采样最多 `hop1_limit` 个。这把 2-hop 的分支因子限制在可控范围，避免高连通图上过度打分。代价是可能漏掉某个恰好有用的尾部桥——用均匀采样换取成本上限。

### 取舍四：候选框架共享，算法只换邻居收集

两套搜索共用 `SearchContext`、`lower_bound`、`process_candidate`，只换每轮往 `to_score` 收集哪些点。这让 ACORN 的实现范围收敛到一个函数，也让两条路径的提前终止与结果输出语义完全一致——便于对照测试与维护。

## 边界与常见误解

**误解一：以为过滤是在算完距离之后做的。** 不是。`FilteredScorer::score_points` 先 `check_batched` 把不满足条件的邻居丢弃、再 `limit` 截断、最后才算距离。过滤前置是关键的性能设计。

**误解二：以为 ACORN 对任何过滤都开启。** 不是。`AcornSearchParams.enable` 默认 false，必须请求显式打开；且 `selectivity <= max_selectivity`（默认 0.4）才真正走 ACORN，否则用普通 HNSW。

**误解三：以为选择性越高越该用 ACORN。** 相反。选择性低（命中少）才用——命中多时图连通性好，普通 HNSW 就够，ACORN 的 2-hop 是浪费。

**误解四：以为 ACORN 改动了候选集维护。** 不是。它与普通搜索共享 `SearchContext` 的 `nearest` / `candidates`、`lower_bound` 提前终止与结果输出，区别只在"每轮收哪些点进 to_score"。

**误解五：以为 2-hop 会穿过删除点。** 不会。`check_vector` 把删除检查与条件检查 `&&` 串联，删除点既不进 `to_score` 也不进 `to_explore`。

**误解六：以为 `score_points_unfiltered` 是漏了过滤。** 不是。ACORN 收集 `to_score` 时已逐点 `check_vector` 过，`unfiltered` 表示打分阶段不再重复过滤——这是去重优化，不是遗漏。

**误解七：以为 `exact` 请求会走 ACORN。** 不会。`exact` 在 dispatch 阶段就短路到全扫路径，并关掉量化，根本不进图搜索。

**误解八：以为过滤基数估算一次就够。** 不是。估算区间跨过 `full_scan_threshold` 时，`sample_check_cardinality` 还会采样判定一次——只有区间完全落在阈值一侧才免采样。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/index/hnsw_index/point_scorer.rs` | `FilteredScorer` | 打分前的 payload 与删除双道过滤 |
| `lib/segment/src/index/hnsw_index/point_scorer.rs` | `ScorerFilters` | 批量与逐点过滤检查 |
| `lib/segment/src/index/hnsw_index/graph_layers.rs` | `search_on_level` | 普通零层宽束搜索 |
| `lib/segment/src/index/hnsw_index/graph_layers.rs` | `search_on_level_acorn` | ACORN-1 两跳穿越搜索 |
| `lib/segment/src/index/hnsw_index/hnsw/read_view/dispatch.rs` | `filtered_graph_algorithm` | 选择性阈值决定 HNSW 或 ACORN |
| `lib/segment/src/types.rs` | `AcornSearchParams` | ACORN 开关与默认选择性 |
| `lib/segment/src/index/hnsw_index/search_context.rs` | `SearchContext` | 两条路径共享的候选集与下界 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`FilteredScorer`、`search_on_level_acorn`、`filtered_graph_algorithm` 的直接出处。
- [ACORN 论文（arXiv:2307.14326）](https://arxiv.org/abs/2307.14326)：过滤图搜索的 2-hop 穿越算法原始描述。
- [Qdrant 过滤文档](https://qdrant.tech/documentation/concepts/filtering/)：payload 过滤与 `acorn` 搜索参数的产品说明。

## 与主核 / AI 的关系

主核（`engine/db/`）若要实现带过滤的向量检索，这一页有四条可迁移的经验。

1. **过滤要前置到打分之前。** qdrant 用 `check_batched` 先筛候选再算距离，省掉大量无效计算。给 agent 设计过滤检索时，把条件检查放在打分热路径入口，而不是结果阶段。

2. **过滤会切断图连通性，要有路径补偿。** ACORN 用 2-hop 穿过不匹配区域恢复召回。给 agent 设计图上的过滤搜索时，别假设"过滤只是少返回结果"——它会改变图的可达性，需要专门的补偿策略。

3. **算法选择要有量化阈值。** `selectivity <= max_selectivity` 把"何时用 ACORN"变成一个可调参数，而不是拍脑袋。给 agent 写策略选择时，把触发条件用可解释的度量（这里是选择性）固定下来，并暴露成配置。

4. **两条路径共享骨架便于对照。** 普通与 ACORN 搜索共用 `SearchContext` 与提前终止，只换邻居收集。给 agent 实现多个搜索算法时，把不变的部分抽成公共框架、只让差异点可插拔，能显著降低维护与测试成本。
