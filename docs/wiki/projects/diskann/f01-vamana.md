---
project: diskann
feature: vamana
title: Vamana 插入建图：先搜索再剪枝，反向边回填如何避免度数爆炸
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/index.rs
    symbols: [insert, search_and_prune, search_internal, add_edge_and_prune, robust_prune_list, occlude_list, multi_insert, aggregate_backedges]
  - path: diskann/src/graph/internal/prune.rs
    symbols: [robust_prune, State, Context, Scratch, Options]
  - path: diskann/src/graph/config/mod.rs
    symbols: [Config, PruneKind, IntraBatchCandidates, MaxDegree, TriangleInequality, Occluding, update_occlude_factor]
  - path: diskann/src/graph/search/knn_search.rs
    symbols: [Knn, beam_width, RecordedKnn]
  - path: diskann/src/graph/internal/sorted_neighbors.rs
    symbols: [SortedNeighbors, map_in]
  - path: diskann/src/utils/async_tools.rs
    symbols: [around, DynamicBalancer]
---

# Vamana 插入建图：先搜索再剪枝，反向边回填如何避免度数爆炸

## 先讲个场景

你手里有一批刚算好的向量，要把它们插进一个已经存在的 Vamana 图索引。最天真的想法是：给新点找几个近邻，直接把边连上就完事。但图不是表格——**你不能只改新点这一侧**。如果你让新点指向某个老点，却不让老点指回新点，那么之后从任意入口做贪心搜索时，走到老点就再也过不来这条边，新点在网络里是"半条通路"，很多查询根本找不到它。反过来，如果你老老实实给每个被连到的老点都补一条反向边，老点的邻接表就会随着一次次插入持续变长，几轮之后某个热点点的度数膨胀到几十甚至上百，图遍历的扇出成本直线上升，剪枝算法本身的二次复杂度也开始咬人。

DiskANN3 Rust workspace 的解法把这两件事拆成两个动作：**先让新点自己沿图跑一遍搜索，把搜到的候选按遮挡规则剪成目标度数的出边；再把新点作为反向边逐个回填给那些出边指向的点，填的时候用度数上限和松弛余量决定是"直接追加"还是"再剪一次"**。所以一次插入修改的是两处邻接表——新点的出边表、以及若干老点的入边表——而不是一处。

更微妙的是第一段"搜索"。插入时的搜索不是拿一个现成的查询接口查 top-k，而是把**新向量本身当查询**、用建图专用的窗口大小 `l_build` 从起始点做一轮 best-first 贪心，把访问过的节点整锅端出来当候选池。图因此有一种"自己长出来"的味道：新点的邻居必须是它自己能走到的点，而不是全局最近的那批点。这一页就沿着 `DiskANNIndex::insert` 一路走到 `add_edge_and_prune`，把每一步的判定条件和对应的配置旋钮讲清楚，再说明批量版本 `multi_insert` 如何在并发下把同样的逻辑并行化而不让邻接表互相打架。

## 一句话职责

`DiskANNIndex::insert` 先用 `set_element` 拿到内部 ID，以新向量为查询调用 `search_internal` 搜出 `l_build` 窗口内的候选，经 `robust_prune` 按 `PruneKind` 与 `alpha` 剪到 `pruned_degree` 后写源点出边，再对前 `max_backedges` 个邻居逐个调用 `add_edge_and_prune` 回填反向边；回填时若邻接表超过 `max_degree` 触发二次剪枝，否则只做一次去重追加。

## 机制是什么

### 它解决什么

**第一，让新点的邻居"可达"。** 插入搜索用新向量当查询，从图的起始点出发做 best-first 遍历。这意味着最终被选为邻居的点，都是新点沿现有图真正能走到的点。如果改用一次全局 KNN 查询直接取最近点，那些点可能落在图的另一个连通区域，新点虽然有边指向它们，但从别的入口走过来时未必能命中这条边——边是双向的，可达性才双向。

**第二，在连通性和度数之间给一个可调的余量。** Vamana 的目标是每张邻接表大致维持在 `pruned_degree` 条边，但如果每次回填反向边都立刻把老点剪回目标度数，一个新点的加入会连锁触发一堆老点的重剪，代价很高。`max_degree` 独立于 `pruned_degree` 存在，默认通过 `MaxDegree::default_slack()` 留 1.3 倍松弛（`GRAPH_SLACK_FACTOR = 1.3`）。源码注释把意图写得很直白：这段余量"greatly reduces the number of prunes required during backedge insertion"。

**第三，让扇出有上界。** 每个老点最多接受 `max_backedges` 条新反向边（默认就等于 `pruned_degree`，还可用 `backedge_ratio` 指定成比例），所以一次插入最多给 `max_backedges` 个老点各加一条入边。这两个数字一起把"一次插入改多少张表"钉死。换句话说，插入的成本不是由全图规模决定，而是由这两个上限决定——哪怕图里有上亿个点，一次插入触碰的邻接表数量也有确定的天花板。这对在线导入场景尤其重要：调用方能提前估算写放大，而不是担心某次插入突然把半个图重剪一遍。

### 图靠搜索自己长出来

把"搜索得到候选"和"剪枝选出邻居"串起来看，会得到 Vamana 建图最反直觉的一点：**图不是先算好全局最近邻再连边，而是靠一轮一轮的插入搜索自己长出来的**。新点只能连到它自己能走到的点；随着图越来越完整，后续插入的搜索能走得更远、看到的候选更好，图质量也随之提升。这也是为什么初始阶段需要 bootstrap——当图还稀疏、反向边来源很少时，单靠搜索看不到足够候选，于是源码用 `force_saturate` 把邻接表填密，帮早期导航脱离"冷启动"。理解这一点，才能明白为什么插入不是一次简单的 KNN 查询加连边，而是一套"搜索—剪枝—回填—必要时加密"的完整循环。

### 它不解决什么

- **不做全局重排。** 一次插入只动新点的出边表和被选中的邻居的入边表，图里其他点不会被重新剪枝。曾有边不会因为新点更近而被顶替，除非某次回填恰好把那张表撑过了 `max_degree`。
- **不保证补上所有反向边。** 出边邻居最多 `pruned_degree` 个，但只回填前 `max_backedges` 个（`new_neighbors.iter().take(num_back_edges)`）。配置允许 `max_backedges <= pruned_degree`，所以有些出边不会被对侧看到——这是召回与更新成本之间的显式取舍。
- **不承担向量持久化。** 向量写进 provider 是 `set_element` 的事；索引层只操作邻接表。返回的 `Guard` 要由调用链走到 `guard.complete()` 才算整次插入完成。
- **不在核心层做 epoch 或加锁。** 核心 `DiskANNIndex::multi_insert` 用任务分区让每个并发任务更新互不相交的点集，避免写冲突；epoch 回收与细粒度锁属于 provider 层（`diskann-inmem` 的 epoch、`diskann-bftree` 的 striped lock），不在 `index.rs` 里。

### 上下游是谁

- **上游**：`DiskANNIndex::insert` 与 `DiskANNIndex::multi_insert` 是公开入口；它们接收一个 `InsertStrategy` / `MultiInsertStrategy`，由策略决定如何构造搜索访问器与剪枝访问器。
- **下游**：`set_element` 写入 provider 并返回 `Guard`；`PruneAccessor::neighbors` 负责 `get_neighbors` / `set_neighbors` / `append_vector` / `set_neighbors_bulk`；`PruneAccessor::fill` 负责把候选 ID 对应的向量灌进工作集 `Map`。
- **邻居**：`Config` 集中定义所有阈值；`SortedNeighbors` 把候选池截断并排序；`BackedgeBuffer` 在批量场景聚合反向边；`DynamicBalancer` 用原子计数器分发任务。

<figure class="wiki-viz" data-viz="diskann-vamana-insert-flow" data-kind="flow-chart" data-title="一次插入从搜索候选到剪枝再到补反向边的分叉"></figure>

## 数据结构长什么样

### Config 的八个旋钮

`diskann/src/graph/config/mod.rs` 的 `Config` 把建图参数收成一个结构体，八个字段各有明确职责。`pruned_degree` 是剪枝目标度，`occlude_list` 最终把邻接表压到这个长度；`max_degree` 是触发剪枝的上限，只有邻接表长度大于它才重剪；`l_build` 是建图搜索窗口，决定插入搜索看多远；`alpha` 是遮挡阈值，默认 1.2；`prune_kind` 是按度量选出的遮挡规则；`max_occlusion_size` 限制候选池大小，默认 750，类型上限是 `u16`（65535）；`max_backedges` 限制一次插入补多少反向边；`intra_batch_candidates` 决定批内候选怎么取。

`Config::try_from_builder` 在建配置时就做交叉校验：`max_degree >= pruned_degree`，`max_backedges <= pruned_degree`，`backedge_ratio` 必须落在 `(0.0, 1.0]`，slack 必须有限且至少 1.0。违反任何一条都在构造期变成 `ConfigErrorInner`，而不是等到插入时崩溃。**配置即不变量**是这一层的设计取向。

`MaxDegree` 有三种形态：`Value(usize)` 给绝对值、`Slack(f32)` 给相对 `pruned_degree` 的倍数（最终值向下取整）、`Same` 让上限等于目标度。注释明确说 `Same` 不适合插入密集的负载，因为会触发过度剪枝，只适合只读场景。

### State 三字段与 occlude_factor 的语义

`diskann/src/graph/internal/prune.rs` 的 `State` 只有三个 `f32`/`u16` 字段，却撑起整个剪枝算法。`occlude_factor` 记录某个候选到目前为止观测到的最大遮挡因子；一旦它被设为 `f32::MAX`，这个候选就被永久排除。`last_checked` 记这个候选已经和"已选邻居列表"里的第几个位置比对过，避免重复计算。`neighbor` 是第 n 个**已被选中**的候选在原始候选池里的下标——注意这是下标而不是 ID，取回时要用 `candidates[states[n].neighbor]`。这套索引天然跳过了未入选的候选，所以比对只发生在真正入选的邻居之间。

`Context` 把三样东西打包：输入的 `SortedNeighbors` 候选池、按位置对齐的 `states`、输出的邻接表 `neighbors`。`Scratch` 是可复用的分配池，`as_context(max)` 把内部 `pool` 截断成指定长度后借出一个 `Context`。在插入循环里，这些 scratch 在重试轮次之间复用，避免每轮重新分配。

### SortedNeighbors 与邻接表

`SortedNeighbors::new(neighbors, max)` 做两件事：用 `select_nth_unstable_by` 把第 `max` 个元素放到正确位置，只对前缀排序，然后 `truncate(max)`。它把"取最近的 max 个候选并排序"压成一次部分选择加一次前缀排序，而不是对全量排序。`map_in` 把候选从一种元素类型投影到另一种（例如从带距离的候选投影成纯 ID），并保留按距离升序的性质。

邻接表 `AdjacencyList` 内部就是一个 `Vec<I>`，但 `push` 会先用 `ContainsSimd` 查重，重复边不会插进去；`extend_from_slice` 返回本次真正新增的边数。`add_edge_and_prune` 正是用这个返回值判断是否"什么都没变可以跳过"。这个去重语义在反向边聚合里同样重要：`BackedgeBuffer` 用 `Inner::None/One/Two/Three/Four/Many` 的分层枚举，让最多四条反向边不分配堆内存——源码注释说反向边长度分布严重偏向 1 或 2，这个特化为常见情形省掉了分配。

### 工作集 View 与 Guard

`PruneAccessor::fill` 把候选 ID 灌进 `workingset::Map`，返回一个 `View`，剪枝闭包通过 `view.get(id)` 取向量、通过 `computer.evaluate_similarity` 算距离。`Map` 支持一个 zero-copy 的 `Overlay`：批量插入时直接把调用方传进来的 batch 当种子，不用再从 provider 取一遍向量。`Map` 的 `prepare` 用 `generation` 计数做淘汰——本轮 fill 中出现的键被提升为当前代，其余旧代条目按容量淘汰。这是缓存层，不是索引正确性的一部分。

<figure class="wiki-viz" data-viz="diskann-vamana-adj-rewrite" data-kind="step-machine" data-title="插入过程中邻接表被改写的那几步推进"></figure>

## 怎么实现的

### 第一步：set_element 拿到内部 ID 和 Guard

`insert` 的第一件事是 `data_provider.set_element(context, id, vector).await`，失败时用 `escalate` 把错误升级成"插入需要 set_element 成功"。返回的 `guard` 持有内部 ID，函数末尾必须 `guard.complete().await`。`Guard` 的存在让整个插入成为一次可提交的操作：provider 层能在 `complete` 之前保留回滚或延迟发布的余地。`internal_id = guard.id()` 之后所有图操作都用这个内部 ID，外部 ID 只在这一次调用里出现。

### 第二步：构造访问器，确定起始点与窗口

`strategy.insert_search_accessor(&data_provider, context, vector)` 构造搜索访问器。源码特别注明"不把起始点从 `visited_nodes` 里过滤掉，因为它们需要产生从起始点出发的出边"——这是一个容易踩的坑：起始点既要当搜索入口，也要当候选。随后 `num_start_ids = accessor.num_starting_points().await?` 得到起始点数量，`prune_strategy.prune_accessor(...)` 拿到剪枝访问器，`search_scratch(self.l_build(), num_start_ids)` 取一个按 `l_build` 配置好的搜索 scratch，`search_l = scratch.best.search_l()` 是实际窗口初值。

### 第三步：插入搜索走的是 search_internal，不是 Knn 接口

这里有一个必须澄清的事实：**插入并不调用 `Knn::new` 或 `Knn::search`**。它直接调 `index.search_internal(None, &mut accessor, &mut scratch, &mut search_record)`，第一个参数是 `beam_width`，传 `None` 意味着 `unwrap_or(1)`——建图搜索是宽度为 1 的贪心遍历，一次只取一个最近未访问节点展开。`Knn` 是给外部查询用的 `Search` 实现，它的 `search` 才会把 `Some(self.beam_width.get())` 传进去；`beam_width` 是并行展开宽度，`None` 在 `Knn::new` 里也默认成 1。所以"搜索入口是 `Knn`"这个说法对查询成立，对插入不成立——插入复用的是同一个 `search_internal` 内核，但绕过了 `Knn` 这层参数封装。

`search_internal` 的循环很朴素：初始化起始点距离后，只要最佳队列里还有未访问节点且 `terminate_early` 为假，就取出最多 `beam_width` 个最近未访问节点作为 frontier，对每个调用 `accessor.expand_beam` 展开邻居，把结果塞回优先队列。`VisitedSearchRecord` 在每次取 frontier 节点时记一条路径——这正是我们第三张图要画的东西：它记录搜索真正走过的节点和跳数，而不是全部邻居。

### 第四步：候选池截断到 max_occlusion_size

搜索结束后，`search_record.visited` 是所有访问过的节点（带距离）。插入用 `SortedNeighbors::new(&mut search_record.visited, self.max_occlusion_size())` 把它截断并排序——默认最多 750 个候选。这里发生了一次关键的"降采样"：搜索可能访问了几千个点，但只有最近的 750 个进入剪枝。原因很实际：遮挡判定是候选数平方级的，750 是源码注释里"给足候选又不让剪枝时间爆炸"的折中。

### 第五步：robust_prune 的两层循环

`DiskANNIndex::robust_prune`（在 `index.rs` 里）先 `accessor.fill(...)` 把候选向量灌进工作集，再调 `occlude_list`。注意它和 `internal/prune.rs` 里那个同名函数不是一回事：前者是 I/O 与工作集准备层，后者是纯算法层。`occlude_list` 取 `alpha = config.alpha()`、`degree = config.pruned_degree()`，把候选投影成 `cache`，然后调用纯算法：

```
let found = prune::robust_prune(cache, states, degree,
                                alpha, prune_kind, compute_distance);
```

纯算法的核心是一个"渐近 alpha"外层循环：从 `current_alpha = 1.0` 开始，每轮 `current_alpha = (current_alpha * increment_factor).min(alpha)`，其中 `increment_factor = alpha.min(1.2)`，直到 `current_alpha == alpha` 才退出。`while found < degree` 保证一旦攒够目标度就提前停。这个写法把原版 Vamana 的外置多轮 alpha 循环内聚进一次调用，调用方不必自己驱动。

内层对每个候选 `i` 从 `last_checked` 继续扫描已选邻居。比对用的是 `prune_kind.update_occlude_factor(*neighbor_distance, distance, occlude_factor, current_alpha)`，其中第一个参数是源点到候选的距离 `d(p, k)`，第二个是已选邻居到候选的距离 `d(j, k)`。一旦某个邻比对把遮挡因子推过 `current_alpha`，就 `break` 并把这个候选标为跳过；如果一路扫完都没超过阈值，候选入选，它的 `neighbor` 下标被写进 `states[found].neighbor`，`found` 加一。

### 第六步：遮挡规则的真实判定式

简报里问"是不是 `d(p, r) <= d(p, u)` 就遮挡"——**不是**。源码里没有这个直接的绝对距离比较。`PruneKind::update_occlude_factor` 按度量分两种：

`TriangleInequality`（L2 / Cosine / CosineNormalized）的判定是比率：若 `distance_jk == 0.0` 直接返回 `f32::MAX`（候选与某个已选邻居完全重合，无条件丢弃）；否则 `current_factor.max(distance_ik / distance_jk)`。候选被丢弃的条件是"对所有已选邻比对取到的**最大比率**超过 `alpha`"。直觉是：如果已选邻居 `j` 离候选 `k` 非常近，而源点 `p` 离 `k` 远，那么 `d(p,k)/d(j,k)` 很大，`k` 就被 `j` 遮住了——因为要找 `k` 的话走 `p→j→k` 更自然，不必从 `p` 直连。比率形式和绝对距离形式在 `alpha = 1` 时接近，但源码做的是比率，且容忍度由 `alpha` 连续调节。

`Occluding`（InnerProduct）的判定是倍数：若 `distance_jk < current_alpha * distance_ik`，返回 `current_alpha + OCCLUDING_MASK`（掩码是 0.01），否则保持 `current_factor`。这里两个距离实际是相似度分数，代码注释说明内积的相似度是负值；倍数条件成立意味着 `j` 与 `k` 的相似度比 `i` 与 `k` 好到 `alpha` 倍，于是把因子抬到刚好超过 `alpha` 让候选出局。`PruneKind::from_metric` 明确写了映射：L2 / Cosine / CosineNormalized → `TriangleInequality`，InnerProduct → `Occluding`。**度量决定剪枝语义**，选错会让图质量显著下降，`Builder::new` 的文档专门提醒这一点。

`alpha` 越大，遮挡条件越难满足，剪枝越宽松，图越密。默认 1.2 是经验值；`alpha == 1.0` 时 `occlude_list` 的饱和后处理还会因为 `alpha > 1.0` 不成立而跳过——这两个开关是联动的。

### 第七步：批内候选是 IntraBatchCandidates，不是第三个 PruneKind

这里要纠正一个容易混的点：`IntraBatchCandidates` 和 `TriangleInequality`、`Occluding` **不是同一类东西**。`PruneKind` 只有两个变体；`IntraBatchCandidates` 是另一个独立的配置枚举，有三个变体：`None`（不考虑批内候选）、`Max(NonZeroU32)`（取中心附近最多 max 个）、`All`（考虑全批，是默认值）。它控制的是"候选从哪来"，而不是"怎么判定遮挡"。`get(batch_size)` 把枚举换算成实际数量：`None` 给 0，`Max` 与批大小取 min，`All` 给整个批大小。

在 `search_and_prune` 里，批内候选通过 `async_tools::around(ids, position, candidates)` 取——它返回一个以 `position` 为中心、跳过自身、环形绕回的窗口。源码注释解释：如果批内元素时间上高度相关（彼此可能是近邻），开大这个值能防止批化造成的召回下降；但批很大又会拖慢插入。插入搜索的候选池是"图搜索结果 + 批内窗口"的并集，两者一起进 `robust_prune_with`。

### 第八步：写源点出边，再回填反向边

剪枝结果 `new_neighbors` 先写回源点：`prune_accessor.neighbors().set_neighbors(internal_id, &new_neighbors)`。这一步是整次插入里对源点邻接表的唯一一次写入。随后进入反向边阶段：`num_back_edges = config.max_backedges()`，对 `new_neighbors.iter().take(num_back_edges)` 里的每个 `source` 调 `add_edge_and_prune(&mut prune_accessor, &[internal_id], *source, ...)`——把新点作为一条入边加到老点 `source` 的邻接表上。

`insert` 版本一次处理一个目标，所以 `targets` 是只含一个元素的切片；批量版本会把同一个 `source` 的多条入边聚合成一个切片再一次性调用，减少访问次数。

### 第九步：add_edge_and_prune 决定追加还是重剪

`add_edge_and_prune` 先读出 `source` 现有邻接表，可选地用 `to_remove` 过滤掉要删的点，再 `extend_from_slice(targets)` 去重追加，拿到 `num_new_edges`。若新增为零且没有删除，直接返回——什么都没变。

真正的分叉在长度判断：若 `adj_list.len() <= self.max_degree_with_slack()`（也就是 `max_degree`），**只追加不剪枝**：没有删除时用 `append_vector` 追加新增的那一段，有删除时用 `set_neighbors` 整体写回。只有超过上限才走重剪分支：`robust_prune_list(accessor, source, &adj_list, scratch, Options { force_saturate: false })`，允许瞬时错误（`allow_transient`），然后把剪枝结果 `scratch.neighbors` 用 `set_neighbors` 写回。这个分支的注释说得很清楚：回填反向边时候选有限，只要保留其中最好的，不需要饱和填充，所以 `force_saturate` 传假。

**度数不爆炸靠三道闸叠加。** 第一道是 `max_backedges`：一次插入最多给这么多个老点加反向边，从源头限制影响面。第二道是 `max_degree` 相对 `pruned_degree` 的松弛：小增量直接追加，不必每次都剪；只有越过上限才剪回目标度。第三道是 `AdjacencyList::push` 的去重：同一条边重复回填不会让列表变长。批量版本还有第四道——`aggregate_backedges` 用 `BackedgeBuffer` 把同一 `source` 的多条入边先去重聚合，再一次性交给 `add_edge_and_prune`。

### 第十步：multi_insert 的三阶段与并发控制

`multi_insert` 把单插入逻辑并行化，源码文档明确分三阶段。**Set Elements**：`set_elements` 用 `PartitionIter` 把批次切成最多 `max_minibatch_par` 份，每份在一个 tokio 任务里调 `set_chunk` 逐个 `set_element`，收集全部 `Guard`。**Candidate Generation**：`DynamicBalancer` 持有 `Arc<[InternalId]>` 和一个 `AtomicUsize`，每个任务用 `fetch_add(Relaxed)` 抢占一个下标做 `search_and_prune_batch`，同一批的 `ids` 通过 `work.all()` 传给批内候选逻辑。**Graph Update**：先 `aggregate_backedges` 聚合反向边，再顺序执行 `set_neighbors_bulk` 写所有源点出边，最后按 `async_tools::partition` 给每个任务分一段不相交的反向边范围并行 `add_edge_and_prune`。

并发控制的核心思路是**让写操作互不重叠**，而不是靠全局锁：候选生成用原子计数器动态领取任务；图更新的反向边阶段按范围切分，每个任务负责不同的 `source`，因此不会有两个任务同时改同一张邻接表。源码文档写得很明确："每个 `multi_insert` 对每个 id 至多做一次更新（set 或 append），算法在不让 provider 参与的情况下解决多次插入引起的邻接表冲突。"`index.rs` 里唯一的 `Mutex` 出现在原地删除的工作表里，不在插入路径上。真正的 epoch 与细粒度锁在 provider 层——这是回答"epoch 在哪一层"的关键：**核心索引层没有 epoch，并发安全来自分区与 provider 的语义**。

### 第十一步：bootstrap 何时触发

当批内候选不足时，`multi_insert` 会跑一个 bootstrap：`multi_insert_bootstrap_leaf` 把当前 `PendingEdge` 的已有边与批内其他所有元素合并成候选表，再用 `force_saturate: true` 做一次 `robust_prune_list`，让早期图尽量密以便导航。触发条件写成一个不太显眼的判断：`resolved_candidates < work.len()` 且 `backedges.len().div_ceil(8) <= work.len()`。第一个条件排除 `All` 或足够大的 `Max(n)`——那些情况下每个元素在剪枝时已经看过整批。第二个条件是"反向边来源少于八分之一批大小"的启发式，源码注释说明这个常数 8 是为了在索引初始为空、反向边稀疏时频繁触发，而稳定后很少触发。bootstrap 同样用 `DynamicBalancer` 并行，且结果会重新聚合反向边。

### 第十二步：experimental insert_retry 与饱和填充

`Config` 有一个实验字段 `experimental_insert_retry`。开启后 `num_insert_attempts` 不再固定为 1，而是 `max_retries()`；每轮结束用 `should_retry(attempt, neighbors.len())` 判断候选是否太少，若重试就把 `search_l *= 2`、`scratch.resize` 并清空，用更大的窗口重搜。`should_saturate(attempt)` 则决定这一轮是否强制饱和填充——把被剪枝跳过但仍在候选池里的点贪心补到目标度。另外全局开关 `saturate_after_prune` 也会在 `alpha > 1.0` 时触发同样的填充。默认 `SATURATE_AFTER_PRUNE = false`，因为饱和会拖慢建图；它主要为"邻接表长度由后端固定"的 provider 准备。

### 第十三步：删除路径复用同一套剪枝

虽然这一页讲的是插入，但值得点出 `inplace_delete` 与插入共享机制：删除一个点时，指向它的边要换成指向它的邻居，这个"换边"最终同样落到 `add_edge_and_prune` 与 `robust_prune_list` 上，只是额外传了 `to_remove` 集合先过滤待删 ID。换句话说，插入和删除不是两套图更新算法，而是同一个"追加边 + 必要时重剪"原语在不同方向上的应用。理解这一点，就能明白为什么 `add_edge_and_prune` 的签名里带一个 `to_remove` 参数——它同时服务两个调用场景。

### 第十四步：从一次插入到一次批插入的调用链对照

把单插入和批插入的调用链并排列出来，可以更清楚地看到哪些步骤是共享的、哪些是批特有的：

| 步骤 | 单插入 `insert` | 批插入 `multi_insert` |
|---|---|---|
| 写入向量 | `set_element` 单个 | `set_elements` 分块并发 `set_chunk` |
| 搜索 | `search_internal(None, ...)` 原地 | `search_and_prune_batch` 经 `DynamicBalancer` 领取任务 |
| 批内候选 | 无 | `around(ids, position, candidates)` 提供窗口 |
| 剪枝 | `robust_prune` | `robust_prune_with` |
| 产出 | 直接 `set_neighbors` | `PendingEdge` 暂存，最后 `set_neighbors_bulk` |
| 反向边 | 逐个 `add_edge_and_prune` | `aggregate_backedges` 后按范围分区并行 |

两条路径共享 `search_internal` 内核与 `internal::prune::robust_prune` 纯算法，差别只在并发编排与是否引入批内候选。这正是 Rust workspace 分层设计的收益：算法只写一遍，策略层决定怎么调度。

<figure class="wiki-viz" data-viz="diskann-vamana-search-path" data-kind="trace-path" data-title="一次插入实际走过的图路径与跳过的邻域"></figure>

## 一次操作里数据怎么变

拿一次具体的插入走完：图里已有起始点 S 和若干老点，配置 `pruned_degree = 64`、`max_degree = 83`（slack 1.3 向下取整）、`l_build = 100`、`alpha = 1.2`、`max_backedges = 64`、`max_occlusion_size = 750`。现在插入新向量 X。

| 步 | 动作 | X 的出边表 | 老点 A 的邻接表 | 说明 |
|---|---|---|---|---|
| 0 | `set_element` | 空 | 已有 70 条边 | 拿到内部 ID 与 Guard |
| 1 | `search_internal` | 未动 | 未动 | 从 S 出发访问约 300 点，`VisitedSearchRecord` 记下路径 |
| 2 | `SortedNeighbors::new` | 未动 | 未动 | 300 个访问点截断成最近 750 个（此处全留） |
| 3 | `robust_prune` | 剪出 64 条 | 未动 | 渐近 alpha 1.0→1.2，遮挡剪到 64 |
| 4 | `set_neighbors(X)` | 64 条 | 未动 | 源点出边一次性写入 |
| 5 | 回填 A：`get_neighbors` + `extend_from_slice` | 未动 | 70→71 | A 在 X 的出边表里，且 71 ≤ 83 |
| 6 | 判定 `len <= max_degree` | 未动 | 71 条 | 走 `append_vector`，不剪枝 |
| 7 | 回填另一个已满的老点 B | 未动 | 83→84→剪回 64 | 超过 83，触发 `robust_prune_list` |

三点值得留意。**搜索阶段只动 `visited` 记录，不改任何邻接表**——插入不是"边搜边连"，而是"搜完再统一剪、统一写"。**第 5 步和第 6 步是两处不同的表**：X 的出边表在第 4 步写一次，A 的入边表在第 5 步追加；这就是"一次插入改两处"的落点。**第 7 步展示了松弛余量的价值**：A 从 70 涨到 71 免于剪枝，而已经顶到 83 的 B 才被重剪回 64——如果把 `max_degree` 设成和 `pruned_degree` 一样，A 和 B 都得剪，代价明显更高。

还要看清一个时间窗口：第 4 步之后、第 5 步之前，X 的出边已经写好，但 A 还没有指回 X。此刻若有查询从 X 出发能走到 A，反过来从 A 出发却到不了 X。插入函数没有为这个中间态加锁或做原子提交，它是顺序完成所有回填后才 `guard.complete()`。也就是说，在图索引的增量更新里，"双向可达"不是每一步都成立的不变量，而是整个插入函数返回之后才成立的性质——并发查询若正好落在这个窗口里，可能短暂漏掉新点。这是用最终一致性换插入吞吐的直接后果，也是把 epoch / 锁留在 provider 层的原因。

### 为什么搜索只看 l_build 窗口

`l_build` 决定 scratch 的候选队列容量，搜索在"最佳队列里还有未访问节点"时持续扩展，但队列大小受窗口约束。远处的点根本不会进入这次搜索的 `visited`，因此也不会成为 X 的候选——不是被剪枝规则淘汰，而是压根没被看到。这解释了第三张图里那条被跳过的邻域：它离 X 不近，搜索在收敛前就停在那儿了。调大 `l_build` 能让搜索走更远、召回更好，代价是更多距离计算和更大的候选池（剪枝本身也更慢）。

## 关键取舍

### 松弛度换剪枝次数

把 `max_degree` 与 `pruned_degree` 分离，默认 1.3 倍余量，换来的是反向边插入时绝大多数小增量只追加不重剪。代价是邻接表可能暂时超过目标度，图遍历的扇出比理论值高一些，内存也多一点。选 `MaxDegree::Same` 能省内存，但插入密集时会频繁触发二次剪枝，源码明确不建议。

### 度量绑定剪枝规则

`PruneKind::from_metric` 让 L2 / Cosine 走比率式三角不等式、内积走倍数式遮挡。好处是图算法与距离函数解耦，同一套 `robust_prune` 注入不同规则；代价是配置必须和度量一致，选错会静默地造出低质量图——`Builder::new` 的文档专门提醒"选择 `PruneKind` 依赖距离函数，选错会显著损害图质量"。

### 批内候选的质量与吞吐

`IntraBatchCandidates::All` 默认把整批当候选，召回最好，但批大时 `around` 取窗口加距离计算的成本线性上升。`None` 省掉批内计算，适合数据本身时间上不相关的批量导入。`Max(n)` 是中间档，源码建议高自相似的大批用 32 左右。这是一条直接可调的"插入吞吐 vs 图质量"旋钮。

### 目标度与反向边上限的 asymmetry

`max_backedges <= pruned_degree` 是构造期强制的不变量。允许出边比入边多，意味着新点能看到更多老点，而老点不一定都能看到新点——这省了更新成本，但牺牲了一部分双向可达性。把它设成等于 `pruned_degree`（默认）是"尽量对称"的选择，调小则偏向写入吞吐。

## 边界与常见误解

- 以为插入时调用的是 `Knn` 查询接口，其实它直接调 `search_internal(None, ...)`，`beam_width` 为 `None` 即按 1 处理；`Knn` 的 `beam_width` 只服务于外部查询。
- 以为遮挡判定是"已选邻居比新点更近就遮挡"的绝对距离比较，其实 L2/Cosine 走的是比率 `d(p,k)/d(j,k)` 对 `alpha` 的比较，内积走的是 `d(j,k) < alpha * d(p,k)` 的倍数比较，两类都不是直接的 `d(p,r) <= d(p,u)`。
- 以为 `IntraBatchCandidates` 是 `PruneKind` 的第三个变体，其实 `PruneKind` 只有 `TriangleInequality` 与 `Occluding` 两个变体；`IntraBatchCandidates` 是独立的配置枚举（`None` / `Max(n)` / `All`），管的是候选来源而非遮挡判定。
- 以为每个出边邻居都会收到反向边，其实只回填前 `max_backedges` 个；配置允许它小于 `pruned_degree`，这时部分出边是单向的。
- 以为 `max_degree` 一到就会被剪回目标度，其实判断是"超过上限才剪"，等于上限时仍走 `append_vector` 快路径；正是这段 slack 减少了反向边剪枝次数。
- 以为 `index.rs` 里的 `multi_insert` 用 epoch 或全局锁协调并发，其实它靠 `DynamicBalancer` 的原子计数器和不相交的范围分区让任务各改各的表；epoch 回收在 `diskann-inmem`，细粒度锁在 `diskann-bftree`，都不在核心插入路径上。
- 以为 `robust_prune` 只有一个实现，其实 `index.rs` 里的同名方法是 I/O 与工作集准备层，`internal/prune.rs` 里的才是纯算法层；后者被前者通过 `occlude_list` 调用。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann/src/graph/index.rs` | `insert` | 单插入主流程：set_element→搜索→剪枝→写出边→回填反向边 |
| `diskann/src/graph/index.rs` | `search_and_prune` | 批量候选生成：搜索加批内候选，产出 PendingEdge |
| `diskann/src/graph/index.rs` | `search_internal` | 插入与查询共用的 best-first 内核，插入传 beam_width=None |
| `diskann/src/graph/index.rs` | `add_edge_and_prune` | 回填反向边，按 max_degree 决定追加还是重剪 |
| `diskann/src/graph/index.rs` | `robust_prune_list` | 对现成邻接表做剪枝的专用入口 |
| `diskann/src/graph/index.rs` | `occlude_list` | 配置 alpha/degree/prune_kind，调纯算法并做饱和后处理 |
| `diskann/src/graph/index.rs` | `multi_insert` | 三阶段批量插入与并发分区 |
| `diskann/src/graph/index.rs` | `aggregate_backedges` | 用 BackedgeBuffer 聚合反向边来源 |
| `diskann/src/graph/internal/prune.rs` | `robust_prune` | 渐近 alpha 的遮挡剪枝纯算法 |
| `diskann/src/graph/internal/prune.rs` | `State` | occlude_factor / last_checked / neighbor 三字段 |
| `diskann/src/graph/config/mod.rs` | `Config` / `MaxDegree` | 目标度、上限、松弛与构造期校验 |
| `diskann/src/graph/config/mod.rs` | `PruneKind` | TriangleInequality 与 Occluding 两种遮挡规则 |
| `diskann/src/graph/config/mod.rs` | `IntraBatchCandidates` | 批内候选来源枚举 |
| `diskann/src/graph/search/knn_search.rs` | `Knn` / `beam_width` | 外部查询参数，与插入路径区分 |
| `diskann/src/graph/internal/sorted_neighbors.rs` | `SortedNeighbors` | 候选池部分选择排序与截断 |
| `diskann/src/utils/async_tools.rs` | `around` / `DynamicBalancer` | 批内窗口与并发任务分发 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：本文所有符号的出处，注意本地是 Rust workspace v0.63.0，目录结构为各 crate，而非旧 C++ 的 `src/` + `include/`。
- [DiskANN 项目 Wiki：论文与机制总览](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)：Vamana 与 RobustPrune 的上游论文背景。
- [Vamana 论文：Rand-NSG / Vamana 的图构建与剪枝](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)：遮挡剪枝与 alpha 的出处，本文第六步的比率式判定即源于此。

## 与主核 / AI 的关系

这一页讲的是向量图索引的增量写入面，不涉及主核的事务或 WAL。对 AI 应用来说，三点工程启示值得带走。其一，**增量写入要同时改两侧**：Vamana 一次插入改新点出边与老点入边，任何"只写一边"的图结构更新都会留下单向死路，agent 生成图更新逻辑时必须把两侧写入列成不可拆的两步。其二，**用余量换更新成本**：`max_degree` 相对 `pruned_degree` 的 slack 说明"不必每次更新都把结构压回最优"，给高频小更新留缓冲是通用手法。其三，**并发安全优先靠分区而非加锁**：核心插入层让每个任务改不相交的点集，把 epoch 与锁下推到 provider，这种分层让算法代码保持无锁，也给 agent 一个可复用的并发设计范式。
