---
project: diskann
feature: disk-index-load-context-prefetch
title: 磁盘索引加载上下文：加载期预取与搜索期 IO 上限分属两个阶段
page_type: feature
schema_version: 2
refs:
  - path: diskann-disk/src/storage/api.rs
    symbols: [AsyncDiskLoadContext, AsyncQuantLoadContext]
  - path: diskann-disk/src/search/provider/disk_provider.rs
    symbols: [DiskProvider, load_with, DiskIndexSearcher, create_disk_index_searcher]
  - path: diskann-disk/src/search/provider/disk_vertex_provider_factory.rs
    symbols: [DiskVertexProviderFactory, from_disk_index_path, new, setup_cache, build_cache_via_bfs, insert_in_cache, BEAM_WIDTH_FOR_BFS]
  - path: diskann-disk/src/search/provider/cached_disk_vertex_provider.rs
    symbols: [CachedDiskVertexProvider, new, filter_cached_nodes]
  - path: diskann-benchmark/src/disk_index/search.rs
    symbols: [search_disk_index]
  - path: diskann-benchmark/src/inputs/disk.rs
    symbols: [DiskSearchPhase, validate]
---
# 磁盘索引加载上下文：加载期预取与搜索期 IO 上限分属两个阶段

## 先讲个场景

上线一台向量检索服务，索引文件比内存大得多：邻接表、全精度向量和关联数据都留在 SSD 上。运维把服务重启后，第一批查询总比稳态慢——因为图搜索从入口节点开始，一路要读不少扇区。DiskANN 的做法是让“加载”这一步多干一点活：先按广度优先把一批节点读进内存并放进共享缓存，服务对外可用时这些点已经不需要碰盘。但问题马上来了：我想只控制“搜索时最多读几次盘”，该怎么把这个数字传进去？

在 v0.63.0 的 Rust 代码里，这两个旋钮分别叫 `num_nodes_to_cache` 和 `search_io_limit`。它们同时出现在结构体 `AsyncDiskLoadContext` 上，看起来像一对，却分别流向工厂构造和搜索器字段：前者在加载时把一批节点放进 `Cache`，后者只影响之后每次 `expand_beam` 还能读多少。本页沿着这条加载路径走一遍，并说明两份常被混淆的参数为什么属于两个阶段。

<figure class="wiki-viz" data-viz="diskann-f47-load-trace" data-kind="sequence-diagram" data-title="加载上下文：建工厂、BFS 预热、构造 DiskProvider 三个时刻"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f47-load-trace.html" title="加载上下文：建工厂、BFS 预热、构造 DiskProvider 三个时刻" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`AsyncDiskLoadContext` 汇总一次磁盘索引加载需要的参数：量化与元数据、要预读缓存的节点数、单次搜索的 IO 上限和索引总点数。`DiskProvider` 实现 `LoadWith<AsyncDiskLoadContext>`，按上下文决定是否做 BFS 预热、怎样建工厂，以及把 IO 上限写进搜索 provider。真正执行预热的是 `DiskVertexProviderFactory::setup_cache` 和 `build_cache_via_bfs`，本页只讲它们与上下文的关系。

## 机制是什么

先看四个字段。`AsyncDiskLoadContext` 由若干公开字段组成：`quant_load_context` 携带量化加载、度量与索引路径前缀；`num_nodes_to_cache` 是加载时要预读并留在内存的节点数；`search_io_limit` 与第 48 页的搜索截断相关；`num_points` 是索引向量总数，随 provider 一起保存，用于校验 PQ 数据行数。这四个字段都是普通数值，没有关联约束：源码不会因为调大了预取节点数就自动调大 IO 上限，也不会因为设了 IO 上限就改变预取规模。

`DiskProvider::load_with` 拿到上下文后做的事很线性。先把 `num_nodes_to_cache` 转成缓存策略：大于零用 `CachingStrategy::StaticCacheWithBfsNodes(n)`，等于零用 `CachingStrategy::None`。这一步是转化，不是校验——传入一个超出索引规模的数，工厂会在 `setup_cache` 里钳到 `num_pts`；传入零在这里被解释为“不缓存”，而不是错误。工厂的 `new` 完成后已经带着填好的 `Arc<Cache<Data>>`，`load_with` 再调一次 `VertexProviderFactory::get_header` 取图头，用图头里的 `num_pts`、`dims` 和度量构造 `DiskProvider` 的字段。

<figure class="wiki-viz" data-viz="diskann-f47-context-paths" data-kind="graph-relate" data-title="上下文四个字段各流向哪里，谁不在搜索路径上"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f47-context-paths.html" title="上下文四个字段各流向哪里，谁不在搜索路径上" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`AsyncDiskLoadContext` 定义在 `diskann-disk/src/storage/api.rs`，四个字段的类型和用途在文档注释里写得很直白：

| 字段 | 类型 | 来源与流向 |
|---|---|---|
| `quant_load_context` | `AsyncQuantLoadContext` | 含量化加载信息、度量与 `metadata` 路径前缀；后半段用来构造 `DiskIndexReader` |
| `num_nodes_to_cache` | `usize` | 大于零时转成 `StaticCacheWithBfsNodes`，决定 `Cache` 容量与 BFS 遍历目标 |
| `search_io_limit` | `usize` | 原样传给 `DiskProvider`，作为每次搜索的 `io_tracker` 计数上限 |
| `num_points` | `usize` | 写进 `DiskProvider.num_points`，与 PQ 压缩数据行数一起供 `DiskAccessor::new` 校验 |

为什么 `num_nodes_to_cache` 不放在 `DiskProvider` 上？因为它的有效期只到 `load_with` 结束：只要工厂完成了 `setup_cache`，`Cache` 里已经装好节点，之后查询拿到的工厂和缓存都是既成事实。单独存一个数字到 `DiskProvider` 没有消费者。`search_io_limit` 相反：它必须在每次搜索开始时被读取。

`DiskProvider` 的字段可以分成两组。`graph_header`、`distance_comparer`、`pq_data`、`num_points`、`metric` 是“数据说明”，构造后不变。`search_io_limit` 是“预算提示”，在 `DiskIndexSearcher::new` 里被写进去，供 `DiskAccessor::terminate_early` 与 `expand_beam` 计算剩余额度。`DiskIndexSearcher` 则持有 `DiskANNIndex<DiskProvider>`、工厂和 scratch 池，三个部分与 `num_nodes_to_cache` 无直接引用关系。

可以用一句话概括三者关系：上下文是入口，工厂是缓存的装配车间，provider 是搜索期预算的持有者。`quant_load_context` 里还有 `AsyncQuantLoadContext` 的 `metric` 字段，它会被转换成距离比较器，间接影响 PQ 预处理，但不影响预取选点。

再看搜索期 per-query 数据结构的位置，以免把两个“缓存”混起来。`DiskSearchScratch` 有三个成员：`distance_cache` 是把顶点号映射到（全精度距离、关联数据、可选索引向量）的哈希表；`pq_scratch` 保存查询预处理的 PQ 距离表与坐标暂存；`vertex_provider` 是本次查询自己的供给器，可能包着共享的 `Arc<Cache>`，但未命中的节点只在这个供给器内部的 `vector_buf` 与邻接表里流转。共享 `Cache` 长度由 `num_nodes_to_cache` 固定且在预热后不再增长；`DiskSearchScratch` 则随查询从 `ObjectPool` 取出，查询结束清空后归还。加载上下文里的预取只影响前者，不改变后者的结构。`DiskAccessor` 自身只有对 `DiskProvider`、`IOTracker`、scratch、查询切片与一个布尔标志的借用，没有任何与预取相关的字段。这也是为什么调大预取比例不会让单次查询的工作区变大：它只让更多顶点能在 `CachedDiskVertexProvider` 的内存分支里被命中，而未命中的顶点仍按原有路径走盘读与解析。

从对象关系看，`AsyncDiskLoadContext` 是纯数据，生命周期只在一次 `load_with` 调用内；它没有 `Arc`，也没有回调。工厂里的 `Arc<Cache<Data>>` 由每个查询复制一份引用；`DiskProvider` 的 `pq_data` 也是 `Arc<PQData>`，因为 `DiskIndexReader` 取出的量化表在多个 accessor 间共享。三种共享都指向“读多写少”的对象：预热缓存写入只发生在构造时、PQ 表只读、距离缓存是每个查询自己的可写空间。把写入口留给预热阶段，是这套加载上下文可以避免任何锁的原因。

<figure class="wiki-viz" data-viz="diskann-f47-prefetch-cost" data-kind="curve-plot" data-title="预热是把首查的盘读提前付掉：预读数与首查延迟、加载时间的定性关系"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f47-prefetch-cost.html" title="预热是把首查的盘读提前付掉：预读数与首查延迟、加载时间的定性关系" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 从 `load_with` 开始：先决定策略，再建工厂

`DiskProvider::load_with` 的第一段用了一个代码块把工厂的构造包在 `graph_header` 的赋值里。它根据 `ctx.num_nodes_to_cache > 0` 选择策略，然后调用 `DiskVertexProviderFactory::<Data, AlignedFileReaderFactory>::from_disk_index_path`，传入图文件路径和策略。这个路径来自 `get_disk_index_file(ctx.quant_load_context.metadata.prefix())`，不是单独的配置项。工厂构造完成后，`load_with` 立即用 `VertexProviderFactory::get_header` 取图头——此时工厂里的预热缓存已经装好。注意代码块内的局部变量 `vertex_provider_factory` 在返回的 `DiskProvider` 里并不存在：它不是存储字段，只是用来取头和在运行时创建查询供给器；如果通过 `DiskIndexSearcher` 使用，则由 searcher 持有同一工厂并在每次查询时把引用交给搜索策略。这个边界解释了一个常见疑问——为什么在 `load_with` 返回后不能“再触发一次预热”：这条路径上工厂已经不再被持有，预热只会在构造时执行一次。

### 工厂的 `new` 是预热发生的地方

`DiskVertexProviderFactory::new` 接收读取器工厂与策略，初始化 `cache: None`，随后只在策略不是 `None` 时调用 `setup_cache`。`setup_cache` 处理 `StaticCacheWithBfsNodes` 分支的顺序是：先校验参数非零，再取头、读取 `num_pts` 做上限钳制，最后用入口 `medoid` 调 `build_cache_via_bfs` 并把结果放进 `Arc`。`build_cache_via_bfs` 自己又取了一次头，并创建工作用的 `DiskVertexProvider`；它维护 `visited`、`queue` 和每批 `nodes_in_a_batch`，每批最多 `BEAM_WIDTH_FOR_BFS` 个节点，插入后检查容量。这个细节已由 BFS 缓存工厂一页展开，本页只把它当作加载上下文的下游。

### `num_nodes_to_cache` 为零：在加载路径里是合法的

有一种容易被误读的分支：如果上下文的 `num_nodes_to_cache` 为 0，用户给 `setup_cache` 传零会报错。`load_with` 不会传零，而是把零解释成 `CachingStrategy::None`，于是工厂不预热、`cache` 保持 `None`，随后 `create_vertex_provider` 为每个查询构造一个零容量的 `Arc<Cache>`。结果是一样的——查询不命中共享缓存——但路径不同：不会抛出 `IndexError`。因此“设成零就是关闭缓存”在 `AsyncDiskLoadContext` 层面成立，在 `StaticCacheWithBfsNodes(0)` 层面不成立。

### `search_io_limit` 原样写入 provider

`load_with` 在最后调用 `Self::new(&index_reader, graph_header, metric, num_points, ctx.search_io_limit)`。`DiskProvider::new` 的第五个参数就是 `search_io_limit`，它被直接放进结构体字段，不经过任何换算。真正的使用发生在 `DiskSearchStrategy` 借入 `IOTracker` 之后；加载阶段没有 `IOTracker`，也没有任何预读受这个上限约束。换句话说，加载时即使上限设得很小，BFS 预热也不会因此只读几个节点。

`load_with` 里还构造了 `DiskIndexReader`：它由 `get_pq_pivot_file` 与 `get_compressed_pq_file` 两个路径支撑，读取 PQ 枢轴与压缩数据，与图文件不是同一个读取路径。随后 `Self::new` 用 `disk_index_reader.get_pq_data()` 取到 `Arc<PQData>`，并用 `Data::VectorDataType::distance(metric, Some(graph_header.metadata().dims))` 建立距离比较器。这些步骤与预热彼此独立：即使不预热，PQ 数据与比较器也会被构造，因为它们服务于每次搜索时的距离估计与重排。反过来说，预热只改写图文件对应的 `Cache`，不碰 PQ 文件。

理解这点的调试价值在于读出失败来源：如果加载成功但第一次查询报“PQ data contains N points, expected M points”，问题在上下文给出的 `num_points` 与 PQ 文件不匹配，与 `num_nodes_to_cache` 无关；如果加载本身在 `build_cache_via_bfs` 内以队列为空或 `Cache is full` 失败，才是预取参数或底层索引的问题。

### 搜索器构造器：`DiskIndexSearcher::new` 是另一条入口

同步/独立的路径不经过 `AsyncDiskLoadContext`：`DiskIndexSearcher::new(num_threads, search_io_limit, disk_index_reader, vertex_provider_factory, metric)` 的第二个参数才是 IO 上限，工厂通常由调用方先建好，比如 `from_disk_index_path` 加上显式的 `CachingStrategy`。基准代码就是这条路径：`search_disk_index` 在构造 `DiskVertexProviderFactory`（日志中为 `disk_index` 加载）之后，把 `search_params.search_io_limit` 或 `usize::MAX` 作为第二个实参传给 `DiskIndexSearcher::new`。这里也能看出两者只是不同入口上的同名字段，不是同一个结构体里的一对约束。

### `search_io_limit` 的零值语义

`DiskProvider::new` 本身没有对 `search_io_limit` 的值做检查；零值的拦截在基准输入校验里：`DiskSearchPhase::validate` 对 `search_io_limit == 0` 和 `num_nodes_to_cache == 0` 都直接 `bail`。直接调用库 API 时如果传零，`expand_beam` 里的 `self.provider.search_io_limit - self.io_tracker.io_count()` 会立即算出零，后续 `take(0)` 使没有任何节点被读。因此零在库层面不是“关闭上限”，而是“一次都不读”。

### `num_points` 的角色：不只是计数

`DiskProvider` 保存的 `num_points` 被 `DiskAccessor::new` 用来比对 PQ 压缩数据的行数：`provider.pq_data.pq_compressed_data().nrows()` 与 `provider.num_points` 不等就直接报 `IndexError`。因此上下文里给错了总点数，错误会在第一次建立 accessor 时暴露，而不是在加载时暴露——这是这个字段唯一的前置校验。

### 一次加载涉及几次“取头”

细读会发现图头被取得不止一次：`DiskVertexProviderFactory::new` 里的 `setup_cache` 取一次 `get_header`，`build_cache_via_bfs` 创建内部工作供给器时再取一次，工厂 `from_disk_index_path` 返回后 `load_with` 又调 `VertexProviderFactory::get_header`，`DiskIndexSearcher::new` 路径也会从工厂取头再读取 `max_degree`。这些调用每次都通过 `self.aligned_reader_factory.build()` 建一个读取器、读一块对齐缓冲区并解析，不存在一次读取后缓存在工厂里的图头。对正确性的影响有限——同一文件内容不变，结果相同——但对加载延迟的估算有意义：每次取头都包含打开文件与一次对齐读的开销。预热命令数越大，前面的批量读越多，相对而言这些固定开销越不显眼。

### 加载完成后还有哪些状态

`load_with` 返回 `DiskProvider`，工厂被 `get_header` 使用后就不在 `DiskProvider` 字段里；如果调用方走的是 `DiskIndexSearcher` 路径，则由 `DiskIndexSearcher` 保存工厂，并在构造 `DiskSearchStrategy` 时把工厂引用交给 `DiskAccessor::new` 去建 scratch。这条链说明预热缓存与查询期的 per-search 缓存非同一对象：前者是 `Arc<Cache<Data>>`，后者是 `DiskSearchScratch.vertex_provider` 内部的读取器窗口与距离缓存。

## 一次操作里数据怎么变

下面的顺序描述一次带预热的加载，数字仅为示例：索引有 1000 个点、维度 8，`num_nodes_to_cache = 64`，`search_io_limit = 200`。

1. 调用方构造 `AsyncDiskLoadContext`，填入量化上下文、`64`、`200` 和 `1000`。此时没有读盘。
2. `load_with` 判断 `64 > 0`，选 `StaticCacheWithBfsNodes(64)`，调用 `from_disk_index_path`；工厂 `new` 进入 `setup_cache`。
3. `setup_cache` 取头、钳制（64 ≤ 1000 不变）、`Cache::new(dimension, 64)`，然后 `build_cache_via_bfs` 从 `medoid` 出发按 32 的批次读并插入节点，直到缓存长度达到 64 或队列为空。此阶段读盘的次数只由 BFS 与批大小决定，`search_io_limit = 200` 未参与。
4. `load_with` 用 `VertexProviderFactory::get_header` 取图头，再构造 `DiskIndexReader`（读 PQ 数据）；创建的 `DiskProvider` 带上 `search_io_limit = 200` 与 `num_points = 1000`。重名工厂与 provider 已脱离局部作用域。
5. 第一次查询由 `DiskIndexSearcher` 构造 `DiskSearchStrategy` 的 `DiskAccessor`，`DiskAccessor::new` 比对 PQ 行数。若 64 个预热点覆盖本次路径上的多数节点，这些点直接由共享 `Cache` 提供，不产生盘读；否则对未缓存节点，`expand_beam` 按剩余额度最多 `take(io_limit)` 个。
6. 每次 `ensure_loaded` 之后，`io_tracker.add_io_count(ids.len())` 把消耗记入本查询的计数器；预热读过的节点不会预先出现在这个计数里，因为它们发生在搜索开始之前、且用的是另一套读取器。

把同一场景的第二组数字放在一起对照，两个阶段的分界更清楚。假设把 `num_nodes_to_cache` 改成 `0`，其他不变：`load_with` 选择 `None`，工厂不取头、不建 `Cache`，`DiskProvider` 构造时收到的 `search_io_limit` 仍是 `200`。第一组加载中那次 64 点的预热读盘被省掉了，加载更快；但查询时原来命中的那 64 个点都要走底层读取器，`io_tracker` 会更早到达 200，召回可能提前截断。反过来，如果把 `search_io_limit` 改成 `usize::MAX` 而不动预取，加载行为完全一样，只是查询不再因为额度耗尽而在语义上提前停止。这两种“改一个参数”的对照，正好说明它们影响的指标不同：一个主要改变查询前已经准备好的状态集合，另一个改变查询中可以继续做多少读盘。指标的观测点也不同：前者只能看到加载完成后的缓存容量与加载耗时，后者可以从 `query_statistics.total_io_operations` 与 `io_time_us` 读出。需要评估这组参数时，建议对同一个查询集分别测冷启动耗时、首查延迟、稳定后的 P99 与召回，而不是只看其中一项。若索引规模只有几十个点，预取很快填满，两个参数差异会被噪声淹没；若图由多个不连通的团组成，BFS 从入口出发可能根本到不了其他团，那些团中的点不会被预热，此时加大预取数也无济于事。这些情形都表明加载上下文只是把数字传下去，不能替代对图结构与冷热分布的判断。

## 关键取舍

把预取数量作为上下文中的一个数值，是最省设计的方案：调用方只给一个整数，工厂自己决定怎么选。代价是这个整数不反映实际热点，热点分布要与入口可达性一致才划算。把上限放在 provider 级别，意味着一旦 `DiskIndexSearcher` 构造完成，同一 searcher 上的所有查询共享同一个上限；要逐查询改变，需要换一个 provider 或另建 searcher，没有 setter。

两个字段放同一个结构体，方便配置，却容易让人以为“预取越多、上限越大”是一条自动关系。源码里没有这种联动。调优时应分开看：预热像一次性的启动成本，上限是每次查询的尾部预算；前者靠 `num_nodes_to_cache` 换首查延迟，后者靠 `search_io_limit` 换稳态尾延迟。load context 只替你保存这些值，不替你平衡它们。

从内存角度看，预热成本是双边的：一方面 `Cache` 需要能装下预取数对应的向量、邻接与关联数据；另一方面 `build_cache_via_bfs` 在遍历时还会有一个按目标容量初始化的队列与已访问集合，图很宽时队列可能比预估长。这些都是加载期的临时开销，加载完成后队列与集合释放，只剩共享 `Cache` 常驻。因此调大 `num_nodes_to_cache` 的即时效果是内存常驻量上升、启动时间上升；查询端的收益只在命中真实路径时兑现。若服务一启动就承压高并发查询，预热阶段的额外耗时通常比在首批查询中临时读盘更可控；反之，若索引很少重启，或查询分布极其稀疏，未命中比例很高，取消预热可能是更简单的选择。

## 边界与常见误解

- **“加载时会把全索引读进内存。”** 不会。`num_nodes_to_cache` 只决定进 `Cache` 的点数，缓存未命中时查询仍会走底层读取器。预热比例再高，共享缓存也不会自动变成全量索引。
- **“`search_io_limit` 也限制加载时的读。”** 不。加载阶段的 BFS 读盘由 `build_cache_via_bfs` 的循环和 `BEAM_WIDTH_FOR_BFS` 决定；`search_io_limit` 只在 `DiskAccessor` 的 `expand_beam` 和 `terminate_early` 中出现。
- **“零值两种参数等价。”** 不等价：`num_nodes_to_cache = 0` 在 `load_with` 中合法且表示不缓存；`search_io_limit = 0` 在库层面没有被拒绝，会让每次扩展都不能读节点；基准的 `validate` 会把两者都当作非法。粘贴配置时要确认这条区别。
- **“预取更多就一定更快。”** 只对“预取命中路径、且读盘是瓶颈”的场景成立；预取本身也占盘读时间与内存，若查询去的多是未缓存区域，预热只会增加启动开销。
- **“两条入口的参数可以互换。”** `AsyncDiskLoadContext` 没经过 `DiskIndexSearcher::new`，而 `DiskIndexSearcher::new` 也不经过 `AsyncDiskLoadContext`；它们是同一套组件上的两条装配路径，配置不能直接复制。`load_with` 是泛型实现，`DiskIndexSearcher::new` 是普通关联函数，二者接受的参数形态也不同：前者一次交齐预取数与 IO 上限，后者由调用方先建工厂、再单独传入上限。

- **“加载时会校验所有参数。”** `load_with` 只做了策略转换，没有检查 `search_io_limit` 是否为零，也没有检查 `num_points` 是否与真实索引一致；后者要等首次建立 accessor 时才暴露。`num_nodes_to_cache` 的零值在 `load_with` 里反而是合法输入，和直接构造 `StaticCacheWithBfsNodes(0)` 的结果不同。不要把基准输入层的校验结果当成库层行为。

## 源码落点

| 源码位置 | 符号 | 作用 |
|---|---|---|
| `diskann-disk/src/storage/api.rs` | `AsyncDiskLoadContext` | 加载上下文，四个公开字段 |
| `diskann-disk/src/search/provider/disk_provider.rs` | `DiskProvider`、`load_with`、`DiskIndexSearcher::new` | 将 `num_nodes_to_cache` 转成策略、把 `search_io_limit` 写进 provider |
| `diskann-disk/src/search/provider/disk_vertex_provider_factory.rs` | `from_disk_index_path`、`new`、`setup_cache`、`build_cache_via_bfs` | 加载阶段真正执行预热的工厂 |
| `diskann-benchmark/src/disk_index/search.rs` | `search_disk_index` | 基准把两个参数分别交给工厂与 `DiskIndexSearcher::new` |
| `diskann-benchmark/src/inputs/disk.rs` | `DiskSearchPhase::validate` | 输入层拒绝零值（与库层行为不同） |

## 参考

- [DiskANN 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)：SSD 索引的搜索与内存缓存背景。
- [Rust `Arc`](https://doc.rust-lang.org/std/sync/struct.Arc.html)：共享缓存与多读取器引用计数的基础。

## 与主核 / AI 的关系

主核（`engine/db/`）在打开大索引时同样面对“启动时预取多少、查询时允许读多少”的两个预算；DiskANN 把它们拆成不同阶段的参数，避免一个数字同时影响启动时间和查询尾延迟。AI 记忆系统使用磁盘向量索引时，建议把 `num_nodes_to_cache` 当部署期参数，按重启成本与首查 P99 调；把 `search_io_limit` 当服务期参数，按召回与尾延单调。两者应分别记录在配置与指标中，不能用一个开关同时兜底。
