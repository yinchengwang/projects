---
project: diskann
feature: disk-search-mode-dispatch
title: 磁盘搜索模式：扁平扫描与图搜索四态
page_type: feature
schema_version: 2
refs:
  - path: diskann-disk/src/search/search_mode.rs
    symbols: [SearchMode, SearchPredicate, flat, flat_filtered, graph, graph_filtered, inline_filter, diverse_graph, diverse_graph_filtered]
  - path: diskann-disk/src/search/provider/disk_provider.rs
    symbols: [DiskIndexSearcher, search, search_internal, flat_search, filter_search, PostprocessStrategy, RerankAndFilter, DeterminantDiversityAndFilter]
  - path: diskann/src/flat/index.rs
    symbols: [knn_search, SearchStats]
  - path: diskann/src/graph/search/knn_search.rs
    symbols: [Knn, search]
  - path: diskann/src/graph/search/inline_filter_search.rs
    symbols: [InlineFilterSearch, inline_filter_search_internal, compute_adaptive_l]
---

# 磁盘搜索模式：扁平扫描与图搜索四态

## 先讲个场景

同一条查询、同一份磁盘索引，今天要全量扫描作为基线，明天要用图找近似邻居，赶上标签稀缺还要边搜边扩张窗口。调用方若是一个算法开关、一个谓词开关、一个自适应参数分开传，就可能凑出“扫描所有向量，但等待动态 L 扩张”这样没有执行含义的配置。`DiskIndexSearcher::search` 收一个 `SearchMode<'a>`，由调用方先选语义，再交给内部函数选择实现。

以六个点的玩具图为例，查询在前四个点上尤其近，图能较快找到它们。下图的数值`12 / 18 / 27 / 34 / 60 / 78`、图边和结果集合是为解释机制手拟的，不是仓库基准；真实代码没有内置这组数据。后面的数值`12 / 18 / 27 / 34 / 60 / 78`、图边和结果集合是为解释机制手拟的，不是仓库基准；真实代码没有内置这组数据。后面的真假转折同样以玩具解释为准。

所以一个专门的分流层要负责把算法、过滤与后处理绑定起来。扁平扫描只认得无序编号与距离流，图搜索还要沿邻接表推进；把一个模式里的谓词无差别塞给另一模式，就可能误以为扫描也在扩张导航束或普通图已经启用标签钩子。

<figure class="wiki-viz" data-viz="diskann-f44-modes" data-kind="matrix-grid" data-title="四种模式的三种过滤器关系：普通图与多样性图都能选硬过滤"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f44-modes.html" title="四种模式的三种过滤器关系" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`search_mode.rs` 的 `SearchMode` 把算法和过滤时机绑定成四种和类型（sum type，Rust 中由枚举的多个变体表达）。`DiskIndexSearcher::search_internal` 按变体选执行器和后处理器，`DiskAccessor` 提供扫描与图导航共同依赖的距离、邻接读取能力；四种模式不是四份完整搜索代码。

为什么还有一个专门的分流层？因为导航器、后处理器和访问器并不拥有同一组依赖：扁平扫描只认得一组无序编号与距离流，图搜索还要能够沿邻接表向前。把它们都假扮成普通图搜索，就会为了扫描无缘无故在建实例时把扫描视作导航；把谓词同时塞进图搜索配置，又可能误以为给普通图开了过滤钩子。模式枚举把这些差异固定在入口，调用方只需提供当前执行器实际使用的字段。

<figure class="wiki-viz" data-viz="diskann-f44-dispatch" data-kind="flow-chart" data-title="四模式在搜索入口分流：先选执行器，再确定访问和后处理"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f44-dispatch.html" title="四模式在搜索入口分流" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 机制是什么

`FlatScan`、`Graph`、`DiverseGraph` 都携带 `Option<SearchPredicate<'a>>`，这个别名是可发送、可同步的盒装闭包；`InlineFilter` 的过滤器必填，类型是 `Box<dyn QueryLabelProvider<u32> + 'a>`，另有 `Option<AdaptiveL>`。因此“四态”是**四种引擎及其过滤接入点**，不是四种过滤效果；扁平扫描本身有过滤与不过滤两条子分支。外层还要求 `search_list_size` 不小于 `return_list_size`；这一点不能由枚举结构保证，需要入口显式校验后才分流。后面的四幅图分别说明合法的配置、过滤接入点、入口分流和同一查询走不同路线的变化，读者不要将数组下标变化误读成磁盘上的节点重排。

过滤的硬约束不是“建图时不连不匹配的点”。扫描可以在枚举里就跳过不匹配编号；普通图仍按距离导航，最后交给 `RerankAndFilter` 去掉不匹配者；内联过滤在展开的邻边处消化 `Accept`，同时把节点留在导航池中；多样性图也先导航，后处理才选结果，并在多样性选择之前排除不匹配点。在线过滤是否拒绝一个点的**邻接表访问**，与是否把它留给导航是两回事。这里说的是过滤动作所在的环节，不是说前面三次展开都要保存到同一个结构。

外层还要求 `search_list_size` 不小于 `return_list_size`；扫描传给的 `k` 是内部重排起点数 `neighbors_before_reranking`，也就是这里的 `l`，而不是直接当作最终的 k。普通搜索会按输出长度装载；返回带原始索引向量的版本则截到 `stats.result_count`，其结果条数与返回列表的长度不是一回事。

## 数据结构长什么样

定义在 `search_mode.rs` 里的 `SearchMode<'a>` 是理解入口的关键。`FlatScan { filter }` 和 `Graph { filter }` 字段同名，含义不同：前者把编号判定织入扫描的迭代过滤，后者在重排期应用 `PostprocessStrategy::Apply`。`InlineFilter { filter, adaptive_l }` 没有能传 `None` 的必填谓词，构造器 `inline_filter` 将泛型闭包装进局部定义的 `FnLabelProvider<F>`，通过 `is_match` 适配到 trait object；自适应参数是 `Some` 或 `None`，表示是否启用扩张，而不是过滤开关。`DiverseGraph { filter, params }` 的 `params` 是非可选的结构，决定选样时怎样找多样性。

便利构造器依次提供 `flat`、`flat_filtered`、`graph`、`graph_filtered`、`inline_filter`、`diverse_graph`、`diverse_graph_filtered`。枚举本身仍为 `pub`，所以“构造不出非法组合”有具体粒度：错误算法与过滤它的阶段配对不能在枚举里表达；构造器并不会收回全部 Rust 的初始化能力，也没有把枚举总数限制在四个。谓词借用的生命周期是 `'a`，不是被 `SearchMode` 复制成自有标签集合。磁盘路径的编号按 `u32` 建模，谓词收 `&u32`；同名类型用于寻址与内联标签检查，不代表标签内容本身。

`DiskIndexSearcher` 在构建时建好 `DiskANNIndex<DiskProvider<Data>>`、供给器工厂和 `Arc<ObjectPool<DiskSearchScratch<...>>>` 池；搜索入口仍用 `SearchMode` 做分支。池里有 `pq_scratch`、`distance_cache`、`vertex_provider`，`DiskSearchScratch` 不按模式各存一份结果。查询时 `SearchOutput` 借用顶点编号、距离和关联数据三项定长切片，另有可选的向量切片。`extend_output` 根据 `cache_indexed_vectors` 决定是否额外复制原始索引向量；这既不是返回存储格式，也不是把查询结果放进共享缓存。

下面这组字段表是以磁盘搜索实际使用的关系为准，不从通用图索引的接口名倒推。过滤器、输出数据与查询草稿都存在不同生命周期：过滤器回答这次查询愿意用哪些点，导航列表记当前正走向哪里，`matched_results` 记筛选后可以输出的点，输出缓冲只持有最后取用的条目；不把其中任何一个称作持久化数据容器。

| 对象 | 保存什么 | 谁会消费或改写 |
|---|---|---|
| `SearchMode` | 所选变体及谓词、自适应/多样性参数 | `search_internal` 匹配；闭包按请求借用 |
| `SearchOutput` | 点号、距离、关联数据等切片，可选高点向量槽 | 后处理及扩展输出按有效条目填充 |
| `DiskSearchStrategy` | IO 跟踪、输出附向量开关、后处理过滤和池引用 | 为当前查询创建访问器，默认提供 `RerankAndFilter` |
| `DiskSearchScratch` | `distance_cache`、`pq_scratch`、`vertex_provider` | 单次查询计算；复用时清理 |
| `scratch.best` | 当前图导航候选队列 | 普通图、内联图及多样性共用导航思路 |
| `matched_results` | 经过内联过滤决策接受的点 | 内联末尾交至多 L 个条目用于重排 |

## 怎么实现的

### 先把枚举变成合法的 k 与 L

公开的 `search` 检查 `search_list_size >= return_list_size`，不满足直接报 `IndexError`，然后才调用 `search_internal`。扫描的 `flat_search` 又用 `NonZeroUsize::new(neighbors_before_reranking)` 守住零扫描清单。三种图模式里都走 `Knn::new(l, beam_width)`，外层的 `LZero`、`BeamWidthZero` 被映射成磁盘错误；没有传宽度时 `Knn` 取一。注意扫描分支根本没有实例化这个 `Knn`，所以启动扫描不靠边光束参数。另有一项公开的前置条件：零步进或初始零结果仍须满足独立校验，不能把它们当作类型保证的一部分。

`inline_filter` 的 `adaptive_l = None` 依然共用内联执行器；它只是不触发窗口调整，采样与匹配记录不是在 `Some` 才建立。反过来，扁平扫描过滤器为空时不调用动态判定，也不事后开扩 L。在类型里排除了“扫描 + 自适应 L”，并未排除“枚举字段值正常而运行时配置触发错误”的所有可能。

### 扁平面板：流式扫描、接受编号再全精度定位

在 `search_internal` 的 `FlatScan` 分支，`search_strategy` 收 `PostprocessStrategy::AcceptAll`，策略交给 `flat_search`。`DiskAccessor::new` 先核对压缩矩阵行数与 `provider.num_points` 一致；`with_flat_scan_filter` 把可选谓词装进访问器。`DistancesUnordered::distances_unordered` 从 `0..num_points` 枚举编号，谓词不成立时在拉取批次之前就排除；通过者按 `pq_scratch.max_vectors()` 组成批次，交给 `pq_distances` 对压缩码打分。

`knn_search` 把流中出现的每个距离插入容量为 `l` 的 `NeighborPriorityQueue`，累计的是超过该队列准入边界的比较数，而非顶层编号总数。扫描本身不计图跳数，结果返回 `hops: 0`；前缀过滤的意义是非匹配者不进该扫描 `best` 队列，因此不会只因进入扫描就能参与最后一批。扫描结束后，`RerankAndFilter` 再按 `distance_cache` 和访问器供给重排。扫描分支的 `AcceptAll` 避免在已经经过过滤的编号上算第二遍过滤；真正读取全精度向量和再次评分仍可发生，不能把 `AcceptAll` 读成永远不取盘。

### 普通图面板：导航不看谓词，后处理才剔除

`Graph { filter }` 先把 `None` 映射成 `AcceptAll`，`Some` 映射成 `Apply`，再经 `Knn::new` 和 `index.search(...)` 启动普通图搜索。`Knn::search` 初始化访问器与搜索草稿，调用 `search_internal`，拿遍历的 `scratch.best` 交给后处理器。图模式里自己的 `disk_provider.rs` 中也有同名方法，理解调用方向时要核对 `Search` trait 与 `DefaultPostProcessor`，而不是把同名方法当成同一个函数。

展开时访问器从 `expand_beam` 取待处理节点的邻接表，用 `pred.eval_mut(id)` 提前去掉无需进入该次距离批量计算的邻点。这是执行器的预裁剪，与 `Graph` 的硬后过滤策略是两套角色。普通图 `Knn` 配的是无标签的访问策略，过滤器没有进入贪心路径排序的决策；最终只保留匹配查询过滤条件的条目。导航未拒绝它们并不保证最终结果全匹配。另有 `search_io_limit` 截断图搜索的读取预算，以及提前终止检查；这属于预算限制，不等同于扫描到最后一个编号。

### 内联面板：两个容器，一次判定

`filter_search` 将 `strategy` 和标签过滤器交给 `labeled::Filtered::new`，用 `InlineFilterSearch::new` 保存原 `Knn` 与自适应选项。`InlineFilterSearch::search` 调用 `inline_filter_search_internal`；该函数里 `scratch.best` 保持所有候选以支持靠近查询方向的贪心导航，`matched_results` 只接 `glue::Decision::Accept(id)`。曲面读取阶段用 `expand_beam_filtered` 与 `NotInMut` 排除已访问节点，再由 `on_visit` 的决定分支处理一邻跳候选；内联判定通过编码在决策里，而非先返回一个全不匹配的结果再由末尾删掉。

扫描图结束前，`matched_results` 按距离排序；`InlineFilterSearch` 仅把其中至多 `L` 个交给后处理器，之后策略的 `AcceptAll` 仍可能需要全精度距离计算，但不再重复做查询谓词。这里有两个容易混淆的数字：导航池随自适应可以增加，后处理输入仍按最终 `inner.l_value()` 截取。`beam_nodes` 清空后从导航池取未访节点插入；它们的“未访”资格与“匹配”资格独立。

### 自适应用样本改变导航宽度

`inline_filter_search_internal` 在样本积累到 `next_adaptive_l_sample` 时调用 `compute_adaptive_l`。`sample_matched == 0` 时，会把 1 除以 `sample_visited` 用作很低的估计命中率；下一次阈值加倍，用不断翻倍的采样点再判断。已有匹配时，后续阈值函数不继续排队采样。`compute_adaptive_l` 用匹配数除以访问数，仅在计算时保护访问数为零。结果若比当前导航队列的 `search_l` 大，就 `scratch.resize(new_l)`，不把已经算出的匹配记录清空。`AdaptiveL` 的倍数上限限制增长，最终列表也不是只要出现一个匹配点就达到 `k`。

### 多样性面板：同一候选池，不同后处理

`DiverseGraph` 根据 `filter` 仍构造 `AcceptAll` 或 `Apply` 的磁盘访问策略；随后把策略和 `*params` 包进 `DeterminantDiversityAndFilter::new`，放入 `DiskSearchPostProcessor::DeterminantDiversity`，由 `index.search_with` 启动图遍历。它复用 `Knn::new`，但不用普通 `Knn` 默认后处理器来决定最终名单。后处理先取得 `candidate_ids`，有过滤器时先去非匹配编号，无候选直接返回零；然后按候选编号装载全精度向量，计算全精度距离，把向量转成 `f32` 拷贝到 `rowmajor::Owned`，再传给 `determinant_diversity`。返回值是候选下标，映射回编号、距离与关联数据才可写输出，不能直接把下标当顶点号。

### 查询草稿的装载、复用与代价

`DiskAccessor::ensure_loaded` 记录全精度读取时间与 `add_io_count(ids.len())`。每个编号在全精度阶段算距离，连同关联数据和可选的向量副本进入 `distance_cache`。`RerankAndFilter::post_process` 若命中缓存则直接用；未命中的编号集中到 `uncached_ids`，装载后再逐个 `get_vector` 与 `evaluate_similarity`，之后按 `fast_distance` 排序写入输出。这个缓存用于避免在当前查询内重复计算某点，不是永久 `Cache`；池化草稿下一次使用时会清理。`DiskAccessor::drop` 也会清空它的 `distance_cache`。

`PqScratch` 在 `pooled_for_query` 里按 `PQData` 与度量预计算查询表；`DiskAccessor::pq_distances` 调 `compute_pq_distance`，选择按当前分批压缩码做表查与聚合，再由回调交回估计距离。图导航借用 `start_point_distances` 与 `expand_beam`；扫描走 `distances_unordered`。因此展示“无谓词、普通图或内联、普/多样性”等过滤差异时，不应把最后一步的全精度重排去掉。`QueryStatistics` 还分开累计预处理时间和 IO 时间，`cpu_time_us` 是总微秒数减去显示的 IO 与预处理时间，不能把它直接等同于底层 CPU 指令开销。

### 输出与统计的对齐

`search` 包装器预分配 `return_list_size` 个条目，返回的向量保留完整长度，各槽依据 `result_count` 有效与否分别理解。`search_with_indexed_vectors` 同样预分配，最后 `.take(stats.result_count as usize)` 缩短结果；如果某有效项缺少它要求的原始向量，会报带顶点号的 `IndexError`。顶层统计涵盖距离比较和跳数，另有 IO 操作、装载数与查询时间；`DiverseGraph` 的候选选择方式没有改变这些计数需要重新解释这一要求，不能以输出长度推测比较次数。

## 一次操作里数据怎么变

假设开放集合只有六个，扫描到编号 4、5 时发现数值不合适，只保留前四个；用图找到的六个值即使都拿来比较，也要看哪些会进入最终 k。把它们按由远到近的压力扫描压低估计值，再用高点重排修正排序，可演示两种资源路径。图中只是假设数据，不是内置图表或召回测试。

<figure class="wiki-viz" data-viz="diskann-f44-trace" data-kind="state-diff" data-title="同一玩具查询的两种读路径：全量估计后重排，与沿邻边取高点"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f44-trace.html" title="同一玩具查询的两种读路径" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

先把 `query` 借给访问器，进入扫描时从编号流收集 `ids`；从压缩码算出的距离只进入扫描候选队列，没有直接写公开结果。扫描结束，后处理器读取已缓存条目，对未计算高点者装载并评分，排序后写 `SearchOutput`，同时更新输出长度与比较统计。换成普通图，入口由 `medoid` 给出，沿读取到的邻接表推进，先把导航候选放入 `scratch.best`，经过终止判断后同样把 `best` 交给 `RerankAndFilter`。转成 `InlineFilter` 时，导航池依然收全部可导航节点；匹配记录的插入与 `on_visit` 的 `Accept` 绑定，到结束时只取匹配记录的至多 `L` 个交给重排，不保证立即补足 `k`。转成 `DiverseGraph` 时，不是把最后 k 个重新排列，而是先按条件进入候选集，取高点，构造按行长拷贝的矩阵，再做多样性选择，最后才把保留下来的编号、距离与关联数据写入。

适配层不改变返回结构。缓存编号、压缩求和结果和全精度重排结果不是同一个消费阶段：取高点查到缓存就不用评分，查不到时才全精度算；`extend_output` 若请求原始索引向量，则可为输出条目再做向量副本。否则只输出高层指定的编号、距离和关联数据。删除过滤器不会把内联算法自动改成普通图，关闭自适应也不会改用扫描，因为它仍是枚举里另一种的变体。

## 关键取舍

把算法和过滤接入点绑定，换来的是在入口上能直读意图，新增一个模式也须明确哪一种过滤字段与后处理可用；代价是调用者面对四分支而不是一组独立配置，有些公共参数并不能作用于每一种模式。类型保证的是枚举可表达的结构，字段自身的 `None/Some` 以及运行时数值校验仍需分别理解。过滤器不允许在扫描上配置自适应，是因为其执行器根本没有那段每若干访问重估尺寸的步骤，不是因为从数学上判定过滤扫描永远不能扩张。

普通图允许先按查询方向导航，再过滤，适合过滤条件与图距离相关方向不构成独立策略时；硬过滤不匹配的近似节点不会自动变成更接近的近似邻居，过滤后结果不足时也不被承诺补齐。内联路径存两套角色候选并做标签检查，增加追踪、样本判定和可能的重读，换来导航不被窄过滤完全挡住；适应性也不是强制多倍增长，采样后低命中或上限都可能保留原尺寸。多样性处理加入高点装载、转 `f32`、行矩阵构造和行列式选择，不能再把它描述成“压缩图上更便宜的普通邻居排序”。扫描优势在语义对照，而非图搜索延迟，不把它当作实际路由默认值。

## 边界与常见误解

- **不是无过滤和三种过滤。** `Graph { filter: None, .. }`、`Graph { filter: Some, .. }` 都走普通 `Knn`，后处理策略不同；另两个引擎也有无过滤情形。修正清单按执行器枚举分区而不是把具体配置硬填成 `None`。
- **不是图任意出图点都能返回。** 后处理只能决定已经交给它的候选；磁盘预算、扫描预算过滤及邻居的可达性都会影响到的候选集，不能称无过滤器图搜索保证全局精确最近邻。扁平扫描也只对进入高点重排的压缩候选做排序，未先读压缩码评分的高点不会为它补漏。
- **扫描完成不是读完整份磁盘向量文件。** 当前扫描分支的候选来源是分批 `pq_distances`；只有未命中当前访问器的 `distance_cache` 的重排高点才另读。图模式也可能在读邻接表时已取到高点，避免重复评分不等于全量文件已驻留内存。
- **过滤时的访问与导航不是同一件事。** `Decision::Accept` 将编号记入匹配结果，`scratch.best` 仍插入导航候选；普通图的 `pred.eval_mut` 与 `RerankAndFilter::Apply` 是不同阶段的两项检查，不能混写为“两者都只做后过滤”。
- **返回值类型、输出长度与计数各有所指。** `search` 不定长截断，带向量结果截到有效个数；扫描的顶层 `hops: 0` 只表示未统计图跳数，比较数也不是全局点数或高点 IO 数。浮点累计是观测，不能从签名推断恒定的加速比。

## 源码落点

- [模式枚举与闭包适配](<D:/opensource-repos/vector/diskann/diskann-disk/src/search/search_mode.rs>)：`SearchMode`、`SearchPredicate`、各构造器、`FnLabelProvider`。
- [磁盘搜索入口和输出](<D:/opensource-repos/vector/diskann/diskann-disk/src/search/provider/disk_provider.rs>)：`DiskIndexSearcher::new`、`search`、`search_internal`、`flat_search`、`RerankAndFilter`、`DeterminantDiversityAndFilter`。
- [访问器与 PQ 距离](<D:/opensource-repos/vector/diskann/diskann-disk/src/search/provider/disk_provider.rs>)：`distances_unordered`、`pq_distances`、`start_point_distances`、`expand_beam`、`ensure_loaded`。
- [遍历执行器：扫描](<D:/opensource-repos/vector/diskann/diskann/src/flat/index.rs>) 与 [普通图](<D:/opensource-repos/vector/diskann/diskann/src/graph/search/knn_search.rs>)：前者 `knn_search`；后者 `Knn::new`、`Knn::search`。
- [遍历执行器：内联过滤](<D:/opensource-repos/vector/diskann/diskann/src/graph/search/inline_filter_search.rs>)：`InlineFilterSearch`、`inline_filter_search_internal`、`compute_adaptive_l`、`next_adaptive_l_sample_threshold`。

## 参考

- [Rust：枚举与数据承载变体](https://doc.rust-lang.org/book/ch06-01-defining-an-enum.html)：和类型的语言背景，不是模式枚举的运行规约。
- [Rust：trait object](https://doc.rust-lang.org/book/ch18-02-trait-objects.html)：解释 `Box<dyn QueryLabelProvider<u32>>` 的运行时分发。
- 对比 [多样性搜索：行列式去冗余](f35-diverse-search-determinant.md) 与 [内联过滤搜索与自适应 L](f37-inline-filter-adaptive-l.md)，前者解释选择算法，后者解释为何匹配点与导航点要分池。
- 结合 [磁盘布局与节点寻址](f39-disk-layout-sector-nodes.md) 与 [对齐批次 IO](f42-aligned-reader-platform-io.md) 观察：扫描矩阵的出发点是压缩码可以计量并算距离，而不是已经持有所有高点。

## 与主核 / AI 的关系

主核做检索计划时也应区分“要查谁”“什么时候排除”“返回哪一份向量”。把过滤器放在扫描前、路径决策中或结果选择里，会改变候选供给与代价。RPC 或 SQL 适配层若允许自由拼装所有组合，须先映射到明确执行器，再检查它支持哪些过滤时机。面向 AI 的记忆或工具检索复用这套分离，可把粗评用于找路，高点用于最终精选；标签不匹配只影响返回名单时，还需独立检查导航能否走通。该仓当前只在此磁盘搜索入口给出这四种组合，未承诺通用 SQL 标签执行、公平延迟或跨模式固定召回。
