---
project: diskann
feature: bfs-prefetch-cache-factory
title: 缓存工厂按广度优先选盘：固定批次取盘，再切出共享缓存
page_type: feature
schema_version: 2
refs:
  - path: diskann-disk/src/search/provider/disk_vertex_provider_factory.rs
    symbols: [DiskVertexProviderFactory, BEAM_WIDTH_FOR_BFS, setup_cache, build_cache_via_bfs, insert_in_cache, create_disk_vertex_provider]
  - path: diskann-disk/src/data_model/cache.rs
    symbols: [CachingStrategy, Cache, insert, capacity]
  - path: diskann-disk/src/search/provider/cached_disk_vertex_provider.rs
    symbols: [CachedDiskVertexProvider, new, filter_cached_nodes]
  - path: diskann-disk/src/storage/api.rs
    symbols: [AsyncDiskLoadContext, num_nodes_to_cache]
---

# 缓存工厂按广度优先选盘：固定批次取盘，再切出共享缓存

## 先讲个场景

假设一个磁盘索引有一千个顶点，加载时想先预留一百个位置放内存缓存。谁先获得这些昂贵的位置，不是任意抽一百个编号，也不是见到第一个请求命中的就插进去。图头提供入口和维度，工厂先从入口向它的邻居逐层扩展，按队列次序读节点，并把已读到的向量、边和关联数据装进 `Cache`。

这里的运行单位是工厂的构造过程。`StaticCacheWithBfsNodes` 带一个数字，它同时描述想预先装入的数量与容量。需求为零会报错，超过总点数会降为总点数；没有配置缓存时，框架仍可建立供给器，但不会走这条遍历。下面的例子用窄图模拟两层邻居，重点看哪些点入队、何时读盘以及为什么到达容量后会截断一条广度优先序列。它不预测真实搜索的命中率，也不能据此推导任意图的最优内存比例。

<figure class="wiki-viz" data-viz="diskann-f43-levels" data-kind="cache-hierarchy" data-title="从图头、构建期读取到固定缓存，再到查询阶段"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f43-levels.html" title="从图头、构建期读取到固定缓存，再到查询阶段" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`DiskVertexProviderFactory::setup_cache` 根据头和选定的缓存策略构造一个共享容器，`build_cache_via_bfs` 负责在入口图上做有界广度优先的预读选点；`insert_in_cache` 把读出的节点写进 `Cache`。工厂负责填充和分享容器，查询时的缓存过滤与下标重映射留给另页说明。

## 机制是什么

`CachingStrategy` 有 `None` 和 `StaticCacheWithBfsNodes(usize)` 两项。工厂持有策略且保有可选的 `cache`。`new` 一旦发现策略不是 `None`，就在调用 `setup_cache` 时构造缓存，要求数量非零；取头、钳制到 `num_pts`、以 `medoid` 为入口，是依次发生的。这里的 `medoid` 来自磁盘文件头，并非每次查询现搜一个起点；该遍历不做向量到查询的距离比较，因此图结构决定初始顺序，查询表达什么偏好不会改变它。邻接表推进广度遍历，同层顺序依队列以及逐次入队，不能当作距离排序。

遍历同时维护三样东西：容纳真实数据的 `Cache`、记住已经入过队的 `visited`、等待读取的 `queue`。它的停止条件由 `cache.len() < num_nodes_to_cache` 和队列非空限制；它不保留并删除已读节点。出队不等于入缓存，某条边被发现也不等于其目标已经读盘；需要在读批结束后，借每点解析结果取邻接表才再次加队列。读循环固定用 `BEAM_WIDTH_FOR_BFS` 为 32 的批量窗口，与搜索时每次查询的宽度是两套设置。

<figure class="wiki-viz" data-viz="diskann-f43-queue" data-kind="space-scale" data-title="仓库三级队列和预算：32 点一批与目标容量不是一码事"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f43-queue.html" title="仓库三级队列和预算：32 点一批与目标容量不是一码事" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`DiskVertexProviderFactory` 的三个成员是 `aligned_reader_factory`、`caching_strategy` 和 `cache: Option<Arc<Cache<Data>>>`。创建查询供给器时会调用读取器工厂的 `build` 取得新读取器，并把 `Arc::clone` 得到的引用放进 `CachedDiskVertexProvider`。`None` 策略下工厂本身没有预先设置的缓存，调用者拿到的是装有零容量 `Cache` 的包装器。`Arc` 的共享是内存容器，不是让每个查询拿到同一份磁盘临时批次。

预读的 `Cache` 在 `build_cache_via_bfs` 里按 `dimension` 和 `num_nodes_to_cache` 构造；`vectors` 用近似目标容量的点乘维度单元来铺开，`capacity` 决定能登记多少键。`mapping` 把顶点号落到一份向量行、一份邻接表和一份关联数据，它们不在哈希表里各自复制一个完整对象。`insert` 先核对向量维度，已有编号可以覆盖这份内容，否则容量已到会报 `Cache is full`。这个容器是静态填充的，代码没有提供容量满时替换旧项的淘汰路径。

遍历局部用 `HashSet` 放已入队的编号，`VecDeque` 放待出队节点，`nodes_in_a_batch` 放从队头取出的至多三十二个编号。它们都是由函数局部创建并随函数结束而离开作用域，不是读取器中的长期索引。`visited` 与 `queue` 就用了预估的目标个数，但若图很宽，实际队列可容纳更多未读邻居；估算并不替容器设硬上限。数据 `Vec` 在插入邻接列表时 `push`，不会因为容量不同而改变对应关系。区分“已经登记在队集合里的 ID”“本批实际读回的窗口”和“已经可从共享 `Cache` 取到的结果”，能正确理解遍历发生的先后。这里的集合资格和容量记录均属于本次选择，不会备下独立的数据副本；所以它们是控制用的索引，不是增加了一个对查询始终开放的额外缓存层。

如果重复读到相同编号，去重真正依赖的是已入队集合，而非 `Cache` 能否接下一次插入。遇到已有编号，选点循环不会再压到队尾；已经排过一次的点即使后被另一邻点指回，也有相同的跳过规则。这个规则与容器用的顶点号类型有关，磁盘索引的这些对象按 `u32` 作为 `VectorIdType` 建模。工厂只解析符合该编号类型的记录，不能用某个向量文件里恰好存在的数字替代类型约束。

<figure class="wiki-viz" data-viz="diskann-f43-enqueue" data-kind="flow-chart" data-title="读批后的入缓存、入队与容量截断：三步不能合并"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f43-enqueue.html" title="读批后的入缓存、入队与容量截断：三步不能合并" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 先解析策略，再决定是否进行遍历

工厂的 `new` 初始化后，只在 `caching_strategy != CachingStrategy::None` 时调用 `setup_cache`。`setup_cache` 中对应 `StaticCacheWithBfsNodes(mut num_nodes_to_cache)` 的分支先判断是否为零并返回带 `IndexError` 的错误；因此若把预读点数目设为零，不是“关闭缓存”的另一种模式，应切到 `None`。接着取头和其中的 `num_pts`。请求的个数大于坐标点数时，它会打诊断日志并将局部副本降到总点数；不改变在 `self.caching_strategy` 中保存的设置。最终给缓存建容量的是调整后的值。

### 从一个入口启动扫描，记录“已排”而不只记录“已读”

`medoid` 转成 `u32` 后作为 `start_node`。队列压入它，同时插入已访问集合。这里 `visited` 的首个成员是起点，因此之后其他节点若邻接表能指回这里，不会被重复压入队尾。缓存初建时没有这些点的副本，后续出队才把真实数据落入缓存。与只把已解析对象放入 `visited` 不同，此封印涵盖尚未访问的成员：发现一个目标时已经把它安排到队列，无须等它再次被边发现。

### 从队头取出不超宽的子批

外层判断队列未空且缓存长度还未达到目标，内层取 `batch_size = min(queue.len(), BEAM_WIDTH_FOR_BFS)`。逐次 `pop_front` 按出队顺序追加到清空后的临时数组。若队列里只有少量点，不等待聚满三十二个才读；若很多，不把全队列一次读入，先取本批邻点。下轮再按新的队头继续。这是从广度搜索队列切批，不是并行遍历各层，亦不读取随机抽样的分区。

### 交给构建期供给器，只读这批目标

`create_disk_vertex_provider` 在工厂内部直接构造 `DiskVertexProvider`，不是查询工厂返回的 `CachedDiskVertexProvider`。它取的是同一个 `aligned_reader_factory` 经 `build` 产生的独立读取器，随后调用 `DiskVertexProvider::new`。`build_cache_via_bfs` 把这个供给器和 `BEAM_WIDTH_FOR_BFS` 传入，以便分配对齐扇区和批次。开始循环前又调用一次 `self.get_header` 取头，而不是已在 `setup_cache` 里解析出的那个对象直接传下来；路径以各自文件解析为准。

每批调用 `vertex_provider.load_vertices(&nodes_in_a_batch)`，将节点定位到扇区并提交到盘读路径。它返回成功不等于所有向量已经进入 `Cache`。后面的逐个解析和插入才是工厂真正交付候选的步骤。当前批是原始供给器内部读取的支撑，不是共享构建器的 `Cache`。沿用批量设施也意味着各条读请求的落位由供给器处理，这里并不另造一套磁盘存储格式或点号映射。

### 解析一个节点，再插入它等待邻居的结构

`insert_in_cache` 先调用 `process_loaded_node(node, idx)`，其中 `idx` 为该节点在原 `nodes_in_a_batch` 中的位置；不要把解析次序想成缓存长度或出队前后的另一个编号。节点解析后由原供给器读取精确向量、邻接表与关联数据，然后调用 `cache.insert`。边由 `AdjacencyList::from_iter_untrusted` 从磁盘已解出的编号列表构造，并不在这段工厂代码再做 Vamana 剪枝、去重或扇区重排。实际 Cache 插入完成后，主循环仍从 `cache.get_adjacency_list(node)` 取表进行排队，这使同一步之后所有邻边都以实际装载内容为来源。

### 邻边按遇见的次序加入等待集合

对已插入节点的每条邻边，若 `visited` 未包括该编号，就同时 `queue.push_back` 与 `visited.insert`。这与先全部写入缓存、再到别的阶段统一处理边不同：每插入一个节点便消费它的边，因此某个批内靠后的出队节点，也可能在被调用之前接到更早一批候选中新发现的邻点。入队判定是集合成员，不比较层数、距离和中心度；已经排入的节点即使后来被发现，也不会向队尾再添一份。简单的编号结构因此更接近按可达关系展开的访问路径，而不是按顶点编号的全表扫描。

### 容量在插入一个节点后重新检查

内层循环在 `insert_in_cache` 和后续边处理之后，判断 `cache.len() >= num_nodes_to_cache` 就 `break`。例如预取数原本是十，计划取前三十二个，到了第十个插入后就要停下。因此外层的一次评估能抽出一批，内层却可能实际只落十份。源码在这个位置修改了容器大小并结束当前内层，不是每个循环头再判断容量；其行文本要求入缓存确认后的数量达到或超过目标就停。超出总点数的情况由前置钳制作界，失配导致容器满时，插入返回错误而不是静默丢点。

### 边界截断与路径异常有各自表现

内层 `break` 结束随后边收集，可截断一批中本来尚未处理的目标，但它们仍在本批读取的临时区，不会被错算成 Cache 成员。外层循环的下一次条件也会因容器满而不进入。若没有下一目标且容量未满，广度遍历可以自然结束，返回一个小于目标的缓存。针对返回结果的测试即检查 `cache.len() <= num_nodes_to_cache` 与超过总点数后的限制，详情见工厂测试区。不应将“构造成功”解释成必然正好填够。

每次 `load_vertices`、`process_loaded_node` 或 `cache.insert` 的错误会用 `?` 向外传，失败不构成可用的预读结果。队列出队后没有重新加入，用于重新排队可靠性的是已访问集合；若故意对同一个节点发起两次插入，底层允许更新，这不会使遍历产生两份“已读”边列表，但也不能据它的静态填充行为推断任意重复插入的状态回滚。完成时最后一行日志位于 `setup_cache` 并由 `Arc::new` 包装，存入工厂的 `self.cache`，供后续每次 `create_vertex_provider` 重建查询代理时共享。

### 为什么选广度次序，以及它真正承诺的保证

广度优先让离入口跳数少的点先获得关注，队列先就绪，尤其适合作为内存预算的固定前缀。在一般图上，到远处的点往往要经过较少的中间展开；然而这只是对搜索路径的启发，源码没有保证所有查询先访问已缓存顶点，也没有事先对查询负载统计频率。你没有传入访问频率、边的权重或独立查询日志；可以看到的是确定入口、边顺序与遍历器条件。若同一批中已达预算的一半，还没解析的邻点即使就在当前已缓存节点的边里，也可能要等一个查询另行装载。

## 一次操作里数据怎么变

设头中 `dims=8`、`num_pts=6`，入口为 0，缓存的点数是 3。边关系是示例：0 的邻边为 1、2，1 的邻边为 3、4，2 的邻边为 3、5。初始化后，只有 0 在已访问集合和等待队列里，`Cache` 尚无节点。工厂在循环中把 0 出队，读入并解析、写进 Cache；从已写入节点的边列表按序排入 1、2。此时缓存有一项，队列为两项，再进入外层。

第二批取完队列里的两项，因此 `BEAM_WIDTH_FOR_BFS` 的上限没有用满：磁盘批量读准备 1、2，插入 1 后，边把 3、4 排到 2 后面；插入 2 后把 5 排到最后。此时缓存长是三。尽管调用了插入第三项，容量已满的内层截断不会再把 3、4、5 读回。最终共享内存是 0、1、2，最多保留的边仍可看到通往待读点的编号，但那些点的完整向量和边不在静态缓存里。若预算改成四，下一次会轮到从队头抽 3，既不会从最后一个入Cache 的 2 随手取邻点，也不会优先选择刚刚碰到的 5。

查询阶段调用 `create_vertex_provider`，它取新的读取器并包装克隆的 `Arc`。代理过滤批中已缓存者的机制是另一路径，见职责分工。本遍历供应的已入缓存者不会自动成为每个查询的搜索队列成员；它只有作为实际被访问的候选或需要装载的邻点时，才从内存层被取到。

再以预算四延续这一小图。其初始化时队列有入口 0，已访问集合也先包括它。因为实际 Cache 容量为四，容器可以为余下三点留位，读批也没有达到三十二的宽度。插入第三点后，等待队列里仍有已经排过的尾部编号；接下来的外层循环只检查容器没满、队列非空，故把下一点放入本批。这个点入缓存已凑满四点，即使其邻接表里尚有更大的编号，也不能把这四份记录改成一份补片或在被读区直接替代某条已缓存记录。观察这一演化的好办法是把 `Cache` 中的实际点号、读取批次和等待队列分别列出；只有真实的 Cache 长度用于判断现有预算，队列长度大并不增加它，预算用完也不将已读的临时结果当作永久项。

## 关键取舍

把预读的选点交给入口可达性与队列次序，避免启动时训练一个额外热度模型或逐点打业务权重。代价是对象布局与图度分布会强烈影响这一预算是否落在有用的点上。把 BFS 批次维持在 32 是预取 I/O 的节奏，而不是将缓存容量固定到 32；可以配更小或更大的目标，它不会被改写成这个常量。大批读有机会把一批扇区提交在一起，但访问目标是否处于同一个扇区仍由盘上布局决定，不因遍历是 BFS 而自动同页。

固定容量支持满载后只查不改，但也意味着后续查询遇到未预取的真正热点时没有 LRU 这类替换路径。要改变保留集合，当前实现能确认的是另建适当策略的工厂，不是读取途中由 `CachedDiskVertexProvider` 自动换出。此策略适合明确接纳“只保留一个前缀”的使用者；不能用固定预读比例代替对真实负载的评估。

## 边界与常见误解

- **这是工厂选点而非重复的查询缓存机制。** 既有 `disk-io-cache` 页已覆盖 `Cache` 基本形状、`CachedDiskVertexProvider` 的内存优先路径和过滤后的下标补偿。GROUPS 的 g3.4 与 g3.7 已由 v1 的 `c02-disk-io-cache.md` 覆盖；本页独立写的是 g3.4 在工厂构造处实际采用的 `setup_cache` / BFS 选点，并不声称源码有 g3.7 所述的文件句柄池。
- **零点请求不是关闭模式。** `StaticCacheWithBfsNodes(0)` 在 `setup_cache` 中报错；关掉策略用 `None`。大请求超过图头报价时会自动取到点数；这不是接受任意越界容量。
- **并非每读一个点就一定以该点结束 BFS。** 出队有一批的预算，批量 load 受损或只成功部分时，在包装层会失败返回；正常批次却可以在插入达到固定容量后截断剩余等待项。一个查询式的 `IO` 数字也不可能从这三十二里直接推导。
- **不计算距离，也没有一般图中的命中率保证和自适应淘汰。** 图的走向、度数与边次序决定实际访问候选，32 是预读批量，不代表全部未来搜索操作的命中率公式；本页不把示意图的比例冒充基准数字。
- **缓存可写不等于查询会写。** 选点时 `Cache::insert` 会写入容器；后续共享取用走引用和 `filter_cached_nodes`，不是由查询侧的 `load_vertices` 填到工厂的 `Arc`。底层若被外部可变访问，还要按 Rust 共享引用规则约定，不能想当然进行绕借用的写入。

## 源码落点

| 源码位置 | 符号 | 作用 |
|---|---|---|
| `diskann-disk/src/search/provider/disk_vertex_provider_factory.rs` | `setup_cache`、`build_cache_via_bfs`、`BEAM_WIDTH_FOR_BFS` | 解读策略、钳制预算、按出队顺序切片读盘并填充缓存 |
| `diskann-disk/src/search/provider/disk_vertex_provider_factory.rs` | `insert_in_cache`、`create_disk_vertex_provider` | 解析已读节点并填充缓存，创建供选点使用的底层读取器 |
| `diskann-disk/src/data_model/cache.rs` | `CachingStrategy`、`Cache`、`insert`、`capacity` | 静态缓存策略、真实可查询数据与容量边界 |
| `diskann-disk/src/search/provider/cached_disk_vertex_provider.rs` | `CachedDiskVertexProvider::new` | 使用工厂共享引用组装查询期代理，过滤行为单独阅读 |
| `diskann-disk/src/storage/api.rs` | `AsyncDiskLoadContext`、`num_nodes_to_cache` | 告诉磁盘加载路径预读规模，与 `search_io_limit` 各自为参数 |

## 参考

- [DiskANN](https://github.com/microsoft/DiskANN)：本页实现位置为 Rust 磁盘提供器工厂而非对 C++ 参数的转述。
- [DiskANN 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)：大索引 SSD 读取与内存利用的研究背景；本页的队列和限制仍以代码为准。
- [Rust `VecDeque`](https://doc.rust-lang.org/std/collections/struct.VecDeque.html)：入队尾、出队头和队列迭代的语义。

## 与主核 / AI 的关系

主核导入索引前预留工作集，可以把“提前花盘读时间换首查延迟”看成明确的加载步骤。AI 记忆检索若用入口邻近的历史知识做预热，宜记录选点基准，并处理实际图不大、预算为零、对象掉线和追到热区才需读盘等情况。固定缓存能让查询端返回稳定引用，而替换需要一个独立版本或重建步骤；不能仅凭“预读增加”承诺所有语言模型的检索延迟会同样下降。有代价的共享内存与构造期选择，应让扩容与证据对应用途明确。

