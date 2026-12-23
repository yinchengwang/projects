---
project: diskann
feature: search-io-limit-expand-budget
title: 搜索 IO 上限：每次扩展按剩余额度取节点，超限在下一轮前停
page_type: feature
schema_version: 2
refs:
  - path: diskann-disk/src/search/provider/disk_provider.rs
    symbols: [DiskProvider, DiskAccessor, DiskSearchStrategy, IOTracker, expand_beam, terminate_early, ensure_loaded, pq_distances, search_internal, search_strategy, DiskIndexSearcher, new]
  - path: diskann/src/graph/index.rs
    symbols: [search_internal]
  - path: diskann/src/graph/glue.rs
    symbols: [SearchAccessor, terminate_early]
  - path: diskann-disk/src/search/provider/cached_disk_vertex_provider.rs
    symbols: [CachedDiskVertexProvider, load_vertices]
  - path: diskann-disk/src/search/provider/disk_vertex_provider.rs
    symbols: [DiskVertexProvider, load_vertices, io_operations]
  - path: diskann/src/graph/search/inline_filter_search.rs
    symbols: [inline_filter_search_internal]
  - path: diskann/src/graph/ext/labeled.rs
    symbols: [FilteredAccessor, terminate_early]
  - path: diskann-benchmark/src/inputs/disk.rs
    symbols: [DiskSearchPhase, validate]
---
# 搜索 IO 上限：每次扩展按剩余额度取节点，超限在下一轮前停

## 先讲个场景

线上检索服务对尾延迟很敏感：99% 的查询几十毫秒回来，偶尔一个查询却要几百毫秒，因为它在图上越走越深、读盘越来越多。DiskANN 的搜索器自带一个止损数字 `search_io_limit`：每次图搜索开始时新建一个计数器 `IOTracker`，`expand_beam` 在每一轮用 `search_io_limit - io_count()` 算出“本轮还能读多少个节点”，把这一轮的候选截断到这么多；当累计读节点数超过上限，`terminate_early` 返回真，图搜索不再展开下一轮，直接带着当前收集到的结果去做后处理。一个具体场景是：把上限设为 200，某个查询在展开到第 180 个节点时还剩 20 的额度，下一轮只读 20 个；如果这 20 个不足以让搜索收敛，它就会比不设上限时少访问若干层，但能在更确定的读盘量内结束。

这听起来像”到上限就报错停机“，实际不是：搜索返回成功，只是可能少展开几轮，召回率下降。理解它的关键有三处——预算按“本轮取多少 id”来算，计数按“实际送进 `ensure_loaded` 的 id 数”来算，截断按“下一轮之前”来算。三者并不完全对齐，源码里能看到每处具体的写法。

<figure class="wiki-viz" data-viz="diskann-f48-cutoff-branch" data-kind="flow-chart" data-title="IO 次数到上限时的截断分叉：本轮截断与下一轮停止"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f48-cutoff-branch.html" title="IO 次数到上限时的截断分叉：本轮截断与下一轮停止" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`search_io_limit` 是 `DiskProvider` 上的一次搜索预算字段。`DiskAccessor`（实现 `glue::SearchAccessor`）在 `expand_beam` 中用它与 `IOTracker` 的计数差决定本轮最多取多少个候选节点，在 `terminate_early` 中把累计计数与上限比较（`>`），通知图搜索的主循环不再开始新一轮。它限制的是**候选展开**，不是每次 PQ 距离计算，也不是别处的批量读盘。

## 机制是什么

先看数字流向。`DiskIndexSearcher::new` 或 `DiskProvider::load_with` 把 `search_io_limit` 写进 `DiskProvider`；每次 `DiskProvider::search_internal` 新建 `IOTracker::default()`，零计数；`DiskSearchStrategy` 借入这个 tracker 的引用；`DiskAccessor::new` 拿到同一个引用；搜索循环中 `expand_beam` 读 `self.provider.search_io_limit - self.io_tracker.io_count()`，把它传给迭代器的 `take`；`ensure_loaded` 完成后 `io_tracker.add_io_count(ids.len())` 把消耗记回。tracker 是每个查询局部的，查询结束就丢弃；因此同一 searcher 上不同查询各自从零起算。还要注意“候选”从哪来：`DiskANNIndex::search_internal` 的每轮先从未访问队列中取至多 `beam_width` 个最接近的候选作为 `beam_nodes`，再交给 `expand_beam`；后者用上限折算成 `load_ids`。如果 `beam_width = 16` 而上限只剩 5，本轮就是“想扩 16 个，实际只读 5 个”。预算的计量对象是这一串候选节点，不是它们读完之后产生的邻居。邻居数与图度数有关，可能远大于预算。

<figure class="wiki-viz" data-viz="diskann-f48-io-timeline" data-kind="timeline-gantt" data-title="一次搜索里读盘、计算与 PQ 评估在时间轴上的交替"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f48-io-timeline.html" title="一次搜索里读盘、计算与 PQ 评估在时间轴上的交替" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`DiskProvider` 里与预算相关的字段只有一个 `search_io_limit: usize`，没有对应的“已用”字段；已用量在 `IOTracker` 中。`IOTracker` 定义在 `disk_provider.rs` 内，有三个原子字段：`io_time_us: AtomicU64`、`preprocess_time_us: AtomicU64`、`io_count: AtomicUsize`。注释写着它是单线程使用的，但为了让策略类型满足 `Send` 要求而使用了原子类型；读写用 `Relaxed` 次序。`io_count` 是上限判断的唯一依据，另外两个字段只是统计。

`DiskAccessor` 的成员解释了它为什么既读得到预算又读得到查询：`provider: &'a DiskProvider<Data>` 提供 `search_io_limit` 与 `pq_data`；`io_tracker: &'a IOTracker` 提供当前计数；`scratch: PoolOption<DiskSearchScratch<Data, VP>>` 提供本查询的 PQ 暂存与顶点访问器；`query`、`cache_indexed_vectors` 与 `flat_scan_filter` 服务于距离与重排。`DiskSearchScratch` 内的 `vertex_provider` 可能是包着共享 `Arc<Cache>` 的 `CachedDiskVertexProvider`，也可能是普通 `DiskVertexProvider`；两种实现对预算计数方式没有分别，因为计数发生在 `ensure_loaded` 的包装层。

`IOTracker` 出现在 `DiskSearchStrategy` 里，策略按值传给 `DiskANNIndex::search` 或 `filter_search`；图搜索的通用实现只通过 `SearchAccessor` 的 `expand_beam` 与 `terminate_early` 两个方法间接触及预算。也就是说，上限不在核心搜索循环里判断任何数值，核心只知道“访问器说停”。这层抽象让内存版本、磁盘版本或测试替身可以各自解释 `terminate_early`。

从数据结构的关系看，预算的生命周期落在四层对象里：`DiskIndexSearcher` 与 `DiskProvider` 是长期对象，后者持有上限；`IOTracker` 由 `DiskProvider::search_internal` 在每次查询的栈上创建，计数随查询共存亡；`DiskSearchStrategy` 通过一个共享引用 `&IOTracker` 把它带进 `DiskAccessor::new`，并借给 `DiskSearchScratch` 和 `DiskAccessor`；`DiskAccessor` 在每次扩展时读取。四个对象里没有任何一个持有“剩余预算”字段，剩余量每次现场用减法算出，这保证了只要 `io_count` 更新，下一步读到的就是最新余量。`DiskAccessor` 在 `Drop` 时只清空 `scratch.distance_cache`，不把计数写回 provider。

`PoolOption<DiskSearchScratch<...>>` 的取值提示了另一种可能：没有可用池时，scratch 可能来自对象池，也可能临时新建；无论哪种，`disk_search_strategy` 传下来的 `io_tracker` 引用都是本次查询的。`IOTracker` 的原子字段并不表示并发共享，注释说它是单线程使用的；同一 `DiskIndexSearcher` 上的多个查询各有自己的 tracker，互不可见。

把 `search_io_limit` 设成 `usize::MAX` 时，`expand_beam` 里的减法 `usize::MAX - io_count` 不会溢出（`io_count` 只会增大到已扩展节点数，远小于 `usize::MAX`），等价于“每轮按 `beam_width` 取完、不截断”，此时唯一的提前终止来自 `has_notvisited_node()` 为假。这正是基准缺省值的含义：不把 I/O 上限当约束，只让 `L` 与 `beam_width` 决定搜索。若想关闭上限又保留可读性，使用 `usize::MAX` 而不是 0，因为 0 会在第一轮把额度算成零。

<figure class="wiki-viz" data-viz="diskann-f48-recall-tail-curve" data-kind="curve-plot" data-title="上限提高时召回渐近饱和、尾延迟上涨——上限是 SLO 旋钮（示意）"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f48-recall-tail-curve.html" title="上限提高时召回渐近饱和、尾延迟上涨——上限是 SLO 旋钮（示意）" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 上限来自构造参数，并写进 provider

`DiskProvider::new` 接收 `search_io_limit` 并原样放入结构体；`DiskIndexSearcher::new` 的第二个参数就是它，`load_with` 路径则从 `AsyncDiskLoadContext.search_io_limit` 取得。基准输入校验 `DiskSearchPhase::validate` 对零值直接报错，并把缺省值映射为 `usize::MAX`。源码没有按索引规模或维度为这个上限推导默认值，完全由调用方给出。`DiskIndexSearcher::new` 的参数顺序是 `num_threads, search_io_limit, disk_index_reader, vertex_provider_factory, metric`，排在线程数之后是最近改动的公开签名，调用者在升级时要注意位置。

### `search_internal` 是让预算生效的组装点

`DiskProvider::search_internal` 先检查 `search_list_size >= return_list_size`，否则返回 `IndexError`；然后新建 `ResultOutputBuffer`、开始计时、`IOTracker::default()`。之后按 `SearchMode` 分成 `FlatScan`、`Graph`、`InlineFilter`、`DiverseGraph` 四个分支，各自用 `self.search_strategy(&io_tracker, ...)` 构造 `DiskSearchStrategy`。`search_strategy` 把 `io_tracker` 的引用、`vertex_provider_factory` 的引用、`scratch_pool` 的引用、后处理过滤和 `cache_indexed_vectors` 塞进策略，再把它交给 `index.search` 或 `filter_search`。最后汇总时它把 `io_tracker.io_count()` 写成统计字段。整个流程里预算只在策略与访问器之间出现，没有传回 `DiskProvider`。

### 每轮先减小号：预算不够就少取几个

`DiskAccessor::expand_beam` 的闭包里第一行是 `let io_limit = self.provider.search_io_limit - self.io_tracker.io_count();`，随后 `let load_ids: Box<[_]> = ids.take(io_limit).collect();`。这里的 `ids` 是图搜索在 `DiskANNIndex::search_internal` 中从优先队列里挑出的本轮的 `beam_nodes` 迭代器。`take` 是位置截断：只取前 `io_limit` 个，原本还想扩展的其余 beam 节点不进 `load_ids`，也就不会被读入与求邻。若 `io_limit == 0`，`load_ids` 为空，后面循环不执行。

### 减的是“已记的节点数”，不是“实际 I/O 次数”

`ensure_loaded` 在 `ids` 非空时调用 `ensure_vertex_loaded`，它先 `load_vertices(ids)` 再逐个 `process_loaded_node(id, idx)`。返回之后，包装层执行 `io_tracker.add_io_count(ids.len())`，单位是传入的 id 个数。底层 `DiskVertexProvider::load_vertices` 也有自己的 `io_operations += vertex_ids.len()`，但那是另一个计数器，不被 `expand_beam` 读取。如果某些节点已在静态缓存里，`CachedDiskVertexProvider::filter_cached_nodes` 会把它们从实际送到底层的列表中剔除，`DiskSectorGraph::read_graph` 可能根本不发出磁盘请求；然而 `ensure_loaded` 依旧按原始 `load_ids.len()` 记数。因此这个上限是“送入加载流程的节点个数上限”，是一个偏保守的代理量，而不是内核级 I/O 计数器。

### 到上限之后，下一次检查才停止

`terminate_early` 的写法是 `self.io_tracker.io_count() > self.provider.search_io_limit`：严格大于。当计数恰好等于上限时，它返回假，主循环还会再进入一轮；那一轮 `expand_beam` 算出的 `io_limit` 是零，`load_ids` 为空，`ensure_loaded` 立即返回，于是这一轮不读盘，也不产生邻居。只有计数超过上限后，下一轮才被增大括号挡掉。

### 为什么可能超过上限

上一轮开始时计数小于等于上限，按剩余额度截取后 `load_ids.len()` 最多等于剩余额度，因此一轮结束后计数最多恰好等于上限。可计数只增不减：如果另一条代码路径也调用 `ensure_loaded` 增大了计数，或者在同一次搜索中复用访问器使计数已处于上限，检查才会出现“大于”。更常见的是：`expand_beam` 受 `take` 保护，计数不会因截断本身越界。测试 `test_beam_search_respects_io_limit` 断言 `query_stats.io_count() <= io_limit`，与这一推导一致。

### `DiskAccessor::new` 与每一轮的邻接表、PQ 距离

`expand_beam` 在 `ensure_loaded` 之后，对 `load_ids` 中每个节点做一次 `get_adjacency_list`，用谓词 `pred.eval_mut` 过滤（通常是 `NotInMut` 未访问集合），把剩余编号送进 `pq_distances`，再通过回调 `f` 把距离与编号交给外围的 `neighbors`。这些邻居随后在 `DiskANNIndex::search_internal` 中插入 `scratch.best`。由此可见一轮中的次序是：取 beam、截断到剩余额度、批量读并计算精确距离、逐点取邻、算邻接的 PQ 距离、插队列。两种距离计算都在预算之外；预算只截断 `load_ids`。注意被 `take` 截掉的那些 beam 节点不会在读入后继续；它们在优先队列里仍是“已访问过？”以外的状态，下一轮是否还能被选中取决于核心搜索的实现，但既然计数已达上限，下一轮通常也不会产生新邻居。

### 起始节点的距离没有计入上限

`start_point_distances` 只对 `medoid` 一个点计算 PQ 距离：`self.pq_distances(&[start_vertex_id], ...)`。它没有调用 `ensure_loaded`，也不增加 `io_tracker.io_count()`；`pq_distances` 读的是已经放进内存的 `pq_data` 与查询预处理表，不走顶点读取器。因此第一个计数来自第一轮扩展，而不是入口节点的距离计算。类似地，每轮循环末尾对每个 `load_ids` 中的节点做 PQ 距离计算（`self.pq_distances(&ids, &mut |dist, id| f(id, dist))`）属于 CPU 工作，也不加计数。

### 停在哪里：由核心搜索的循环条件决定

`diskann/src/graph/index.rs` 的通用搜索循环写成 `while scratch.best.has_notvisited_node() && !accessor.terminate_early()`。两者任一不满足就退出：队列里没有未访问的最好候选，或访问器要求提前终止。退出后 `neighbors` 已经插入 `scratch.best`，由后处理按 `L` 取前若干、用全精度距离重排，返回结果。所以被上限终止的搜索仍是成功结果，只是候选池可能比自然收敛时小。

### 哪些路径会用这个钩子

- `SearchMode::Graph` 的普通 k-NN 搜索走 `self.index.search(knn_search, &strategy, ...)`；`DiskAccessor` 的 `expand_beam` 与 `terminate_early` 正是为这个循环提供。
- `SearchMode::InlineFilter`：`filter_search` 把策略包在 `labeled::Filtered::new(strategy, label_provider)` 里再调用 `InlineFilterSearch`。包装后的 `FilteredAccessor::terminate_early` 转发给内部的 `DiskAccessor::terminate_early`；`inline_filter_search_internal` 每轮循环开头调用 `accessor.terminate_early()` 决定是否 `break`。
- `SearchMode::FlatScan` 走 `flat_knn_search`，不是贪心图扩展，不依赖 `terminate_early`；但 `DiskProvider` 上仍然存着 `search_io_limit` 字段，只是这条路径不用它。
- `SearchMode::DiverseGraph` 走 `self.index.search_with` 与 `DeterminantDiversityAndFilter` 后处理器，访问器同为 `DiskAccessor`，循环同样通过 `SearchAccessor` 的提供方法判断停止。

### 计时与计数是两套观测

`IOTracker` 还有 `io_time_us`，由 `ensure_loaded` 用 `Instant::now()` 包住 `ensure_vertex_loaded` 的耗时并用 `IOTracker::add_time` 累加；`preprocess_time_us` 记录在 `DiskSearchScratch::pooled_for_query` 里调用 `pq_scratch.prepare_query` 的时间。搜索结束 `DiskProvider::search_internal` 把 `io_tracker.io_count()` 写成 `query_stats.total_io_operations` 与 `query_stats.total_vertices_loaded`，把 `io_time_us` 写成 `query_stats.io_time_us`，再用 `total_execution_time_us - io_time_us - query_preprocess_time_us` 计算 `cpu_time_us`。`preprocess_time_us` 不在 `IOTracker::add_io_count` 的路径上，但会进入 cpu 估算的扣减项，注意它只反映查询预处理这一步。

## 一次操作里数据怎么变

假设 `search_io_limit = 5`，`beam_width = 4`，并且缓存里有部分节点。用下表的具体一轮作演练（数字为示例，不是基准）：

1. 查询开始，`search_internal` 新建 `IOTracker`，`io_count = 0`。`start_point_distances` 计算 `medoid` 的 PQ 距离，`io_count` 仍为零。
2. 主循环检查 `terminate_early`：`0 > 5` 为假，继续。从最优队列取至多 4 个未访问节点作为 `beam_nodes`。
3. `expand_beam` 计算 `io_limit = 5 - 0 = 5`，`ids.take(5)` 取完 4 个，`load_ids` 长度为 4；`ensure_loaded` 送这 4 个去加载并处理，结束后 `io_count = 4`。
4. 下一轮检查：`4 > 5` 为假。若队列有 4 个候选，`io_limit = 5 - 4 = 1`，`take(1)` 只保留一个，`load_ids` 长度为 1。`io_count` 变为 5。
5. 又一轮检查：`5 > 5` 为假。`io_limit = 0`，`load_ids` 为空，`ensure_loaded` 直接返回，计数不变，无新邻居。
6. 再下一轮检查：`5 > 5` 仍为假，重复第 5 步。只要优先队列还有未访问成员，`has_notvisited_node()` 会一直为真，主循环无法通过计数超过 5 来退出。

这里暴露出一个值得注意的算术细节：在只有 `ensure_loaded` 增加计数的路径下，计数最多恰好等于上限，永远不会严格大于上限；而终止判据是大于。因此上述演练会停在最后一轮的空取动作上：不再读盘，但循环不能靠这个条件退出。换句话说，`terminate_early` 在这条路径下只在计数已越界时才会触发，例如同一 accessor 被复用或另一个途径增加了计数。阅读源码时应把行为写成“剩余额度为零后每次扩展都空转”，而不是“到达上限即自然终止”。

再换一个上限为 20、`beam_width = 6` 的示例：前两轮各取 6，计数为 12；第三轮取 6，计数为 18；第四轮取满 6 时剩余额度只有 2，`take(2)` 截到 2 个，计数变成 20；第五轮与之后每轮都算出 0。若用 `L` 更大、图更深，差别只会出现在最后那一轮的截断量上，上限越大，耗尽前的轮数越多，但每轮最多仍受 `beam_width` 限制。另一点：`beam_width` 与 `search_io_limit` 之间没有换算，上限为 200、`beam_width` 为 16 时最多约 12 轮满额扩展；上限为 200、`beam_width` 为 4 时满额扩展轮数更多，但每轮读得少。

还可以把这套机制与测试的断言对齐。`test_beam_search_respects_io_limit` 用 `io_limit = 11`、`beam_width = 4`，跑完搜索后检查 `io_count() <= io_limit`，并计算访问过的期望节点中有多少出现，要求达到百分之六十。按上文的算术，11 除以 4 的逐轮累加是 4、8、11，之后空转，计数正好停在 11，满足断言但不触发“严格大于”。测试能通过并不说明终止判据被触发，只说明截断与计数都守住了上限。若有人把 `terminate_early` 的 `>` 改成 `>=`，这个测试不会发现——两者在访问节点集合上的差别只出现在“还要不要多跑一轮空循环”，不改变已读集合。真正会影响结果的是 `expand_beam` 中的 `take`：如果漏了截断，计数会一步超过上限，测试的 `<=` 断言才会失败。

## 关键取舍

上限换的是确定性：一次搜索最多送入 `ensure_loaded` 的节点数有界，因而期望读盘与距离计算次数有界，尾延迟更可控。代价是可能切断尚能改善结果的路径，召回随上限从零增大而恢复，但超过某点后收益变小。它是一个偏保守的计数：被静态缓存命中的节点也计入消耗，所以对已预热索引设过小的上限会过早耗尽预算。

三种参数各自管一件事，调参时不要互相替代。`search_list_size`（`L`）决定优先队列保留多少候选并影响收敛判断；`beam_width` 决定每轮从未访问队列里并行取多少个候选去扩展；`search_io_limit` 决定整次查询送入加载流程的节点总数。把 `L` 调大而上限不变，搜索可能想访问更多候选，却被上限提前耗尽；把上限调大而 `L` 很小，搜索可能因队列满意而较早收敛，用不完额度。基准代码在 `DiskSearchPhase` 里同样把三者分开配置。尾延迟仍需留出余量给全精度重排与后处理：`total_execution_time_us` 的统计把 `io_time_us` 和 `query_pq_preprocess_time_us` 扣掉得到 `cpu_time_us`，说明 I/O 之外还有不可忽略的计算时间，上限只覆盖前者的一部分。

<figure></figure>

## 边界与常见误解

- **不是内核级 I/O 次数上限。** `io_count` 按传入 `ensure_loaded` 的 id 数计，不是 `read` 系统调用数，也不是磁盘读字节数；缓存命中同样计数，-sector 合并也不改变计数。它不能用来承诺设备级 IOPS。
- **不是每次距离计算的预算。** PQ 距离计算（`pq_distances`）与全精度重排不走计数。`L`、`beam_width` 控制的是候选队列宽度与每次从队列取多少个候选，不与 `search_io_limit` 等价。
- **截断在下一轮之前，而且判据是严格大于。** 恰好等于上限时还会进入一轮，那一轮因剩余额度为零而不读。别把“达到上限”理解成“立刻中止当前轮”。
- **停止不等于失败。** 上限触发时搜索正常返回已有候选的重排结果，召回可能下降；可以把它与 `search_list_size`、`beam_width` 一起当作召回与延迟的旋钮，而不是错误处理。
- **`FlatScan` 忽略它。** 扁平扫描从迭代器扫描与 PQ 评估，不经过 `expand_beam`。只有图搜索与内联过滤等使用 `DiskAccessor` 的路径受它约束；内联过滤的 `FilteredAccessor` 逐轮调用 `terminate_early`，其内部仍转发给 `DiskAccessor`，所以同样受同一上限约束。
- **“到达上限就立即退出”只对了一半。** `take` 语义让计数最多停在等于上限，而 `terminate_early` 用严格大于比较。零值在库层面只表现为每一轮都取不到节点，但不会让搜索报错；基准输入层另外拒绝零值。两者口径不同，配置与调用库 API 时应分别对待。
- **“上限覆盖整个查询时间”过于绝对。** 它只计扩展送入加载流程的顶点数，不限制 `pq_distances` 的 CPU 时间、后处理重排或入口距离计算；这些占查询总耗时中的不同份额，观测时看 `query_statistics` 里分开的字段，不能仅凭上限预测端到端延迟。

## 源码落点

| 源码位置 | 符号 | 作用 |
|---|---|---|
| `diskann-disk/src/search/provider/disk_provider.rs` | `IOTracker`、`ensure_loaded`、`expand_beam`、`terminate_early` | 计数、限额截断、停止判据 |
| `diskann-disk/src/search/provider/disk_provider.rs` | `DiskProvider::new`、`DiskIndexSearcher::new`、`load_with` | 上限如何进入 provider |
| `diskann/src/graph/index.rs` | `search_internal` | 核心循环检查 `terminate_early` 与 `has_notvisited_node` |
| `diskann-disk/src/search/provider/cached_disk_vertex_provider.rs` | `load_vertices`、`filter_cached_nodes` | 缓存命中被过滤但计数不变 |
| `diskann/src/graph/search/inline_filter_search.rs` | `inline_filter_search_internal` | 内联过滤每轮检查 `terminate_early` |
| `diskann/src/graph/ext/labeled.rs` | `FilteredAccessor::terminate_early` | 包装层把停止判断转发给 `DiskAccessor` |

## 参考

- [DiskANN 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)：图的贪心搜索与 SSD 读取背景。
- [Rust `Iterator::take`](https://doc.rust-lang.org/std/iter/trait.Iterator.html#method.take)：按数量截断迭代器的语义。

## 与主核 / AI 的关系

把搜索预算作为一等参数，是检索服务控制尾延迟的常见做法。主核在设置向量检索的超时与访存预算时，可以用 `search_io_limit` 的思路：相同查询集上扫描上限取值、记录召回与 P99，找到拐点；同时记住这个计数包含缓存命中，若索引已大量预热，上限值应相应放大。AI 记忆检索若把召回质量放在首位，可配合较高的 `L` 并放宽上限；若在严格延迟预算下运行，则应接受召回波动并评估影响。
