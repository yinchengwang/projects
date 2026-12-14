---
project: qdrant
feature: hnsw-layers-overview
title: HNSW 多层图总览：GraphLayers 可导航小世界
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/index/hnsw_index/graph_layers.rs
    symbols: [GraphLayers, search_on_level, search_entry, SearchAlgorithm, GraphLayerData]
  - path: lib/segment/src/index/hnsw_index/entry_points.rs
    symbols: [EntryPoints, EntryPoint, get_entry_point, new_point]
  - path: lib/segment/src/index/hnsw_index/graph_links/view.rs
    symbols: [GraphLinksView, level_offsets, CompressionInfo]
  - path: lib/segment/src/index/hnsw_index/graph_links/links.rs
    symbols: [GraphLinks, GraphLinksResidency, load_universal]
  - path: lib/segment/src/index/hnsw_index/search_context.rs
    symbols: [SearchContext, lower_bound, process_candidate]
---

# HNSW 多层图总览：GraphLayers 可导航小世界

## 先讲个场景

你在一次向量检索里输入一个查询向量，期望在几十毫秒内从上百万个点里找出最相近的十个。如果只有一张扁平的邻接图，从任意一个入口点出发逐跳游走，你可能会在图的近邻区反复打转，走几十跳才能逼近目标——图是"小世界"的，任意两点之间路径很短，但**找到那条短路径本身**需要从正确的方向进入。qdrant 的做法是：不给一张图，而是给一摞图。最顶层只有极少数点，彼此用很长的边连着，一步就能横跨整个向量空间；往下每层的点指数级变多、边变短；最底下的零层几乎包含全部点，边最短也最精确。查询从顶层那个唯一的入口点进去，先在高层的稀疏图上做"粗定位"——只求大方向对，不追求精确——到了零层再换成保留一批候选的精确搜索。

这一层一层的结构就由 `GraphLayers` 承载。读者常问的三个问题正好对应它的三个部件：层数是怎么定的、每层邻居表存在哪、查询第一步读的是什么。这一页把 `GraphLayers` 的结构、入口点 `EntryPoints` 的维护、邻居表的落盘格式 `GraphLinks`、以及一次查询从入口逐层下降到零层的完整轨迹串起来讲清楚，让你明白"分层"为什么能把搜索步数压下来，而不是只背一个 HNSW  acronym。

## 一句话职责

`GraphLayers` 是一个多层可导航小世界图的读侧容器：它用 `EntryPoints` 记住从哪进图，用 `GraphLinks` 在磁盘上按层存每个点的邻居表，用 `visited_pool` 复用访问标记，并把查询拆成"高层单候选贪心下降 + 零层 ef 宽束搜索"两段；`search_entry` 负责前一段，`search_on_level` 负责后一段。

## 机制是什么

### 一摞图而不是一张图

HNSW 的关键洞察是把一张稠密图拆成一叠稀疏图。`GraphLayers` 本身并不保存"层"这个字段的列表——层数隐含在邻居表结构里：`GraphLinks::point_level` 返回某个点的最高层号，建图侧的 `GraphLayersBuilder::get_point_level` 则用 `links_layers[point_id].len() - 1` 算出同一个值。一个点的层数在建图时按几何分布随机抽取，层级越高点越少，大约每 m 个点才有一个进入上一层。于是顶层往往只有一两个点，底层几乎装下全部点。查询从最高层往下走，每层只需要很少几跳就能找到"离目标最近的那个点"，把它作为下一层的起点。

<figure class="wiki-viz" data-viz="qdrant-hnsw-layers-graph" data-kind="layer-graph" data-title="同一向量在多层各持一份邻居表：高层稀疏粗定位、底层稠密精确搜索"></figure>

### 高层粗定位与底层精确搜索的分工

分工写在源码的注释里：`search_on_level` 是原始 HNSW 论文的束搜索，通常只在零层用；`search_entry_on_level` 是"束宽为 1 的简化版"，专门用于零层以上的所有层。换句话说，上面的层根本不维护候选集，只维护一个"当前最近点"，走一步看邻居有没有更近的，有就更新，没有就下降到下一层。这是一个贪心的、单路径的过程，开销极小。真正的候选集维护——固定长度的 `nearest` 优先队列加上二叉堆 `candidates`——只发生在零层。这个分工是分层能省时间的根本原因：把昂贵的"维护一批候选"推迟到最底层，高层只做便宜的方向定位。

### 入口点决定从哪进图

`EntryPoints` 是查询的起点集合。它内部有两部分：`entry_points` 是按 level 从高到低排好的主入口点列表，`extra_entry_points` 是一个固定长度的优先队列，存"曾经是入口点但被更强的点顶替"的备用点。`get_entry_point` 接受一个过滤检查闭包：先在主列表里找第一个通过检查的点，找不到就去备用队列里挑层级最高的一个。之所以要按过滤条件挑选，是因为带 payload 过滤的查询不能从一个已被过滤掉的点进图——那样整条路径都走不通。备用队列提供了"主入口被过滤掉时仍有次优入口可用"的兜底。

### 邻居表以 GraphLinks 落盘

每一层的邻居表不是运行时现算的，而是建完图后序列化进链接文件。`GraphLinks` 是一个自引用结构：它持有一份序列化字节（可能在内存、可能是 mmap 的文件），另有一个零拷贝解析出的 `GraphLinksView` 借用这份字节。读路径的所有访问器都走这个视图，即使是通用后端也没有动态分派。`GraphLinksView` 里的 `level_offsets` 是每层的偏移数组，`reindex` 是点 id 的重映射表，`CompressionInfo` 描述邻居表是未压缩、位压缩还是"压缩且内联向量"三种格式之一。搜索热路径只读这些解析好的结构，不碰拥有者本身。

### 一次查询的两段式骨架

把上面的部件拼起来，一次 `GraphLayers::search` 就是：`SearchEntry::Point` 分支下先用 `search_entry` 从入口点逐层贪心下降到零层，得到一个零层起点；再把这个起点交给 `search_on_level`，用 ef 宽束在零层扩散；最后把 `nearest` 按分数排序取前 top 个返回。另一条 `SearchEntry::Seeds` 分支跳过下降，直接从一批给定种子开始零层搜索——这是为分片合并等场景准备的。理解这两段式骨架，就理解了为什么"高层只交换入口点、不保留候选集"：第一段的输出只是一个点，第二段才展开成一个集合。

### 层数由随机数决定且与数据分布无关

一个点能进入几层，在建图时用 `get_random_layer` 对均匀分布样本取 `-ln(sample) * level_factor` 再向下取整得到，`level_factor = 1 / ln(m)`。这意味着层数完全由随机数决定，与向量本身的内容无关——不要让"离原点近的点层数高"之类的数据偏见混进直觉。测试 `level_from_sample_level_boundaries` 明确断言 `P(level >= l) = m^-l`：m=16 时每 16 个点才有一个进入第 1 层，每 256 个点才有一个进入第 2 层。顶层的稀疏不是异常，而是几何分布的必然结果。层数期望约为 `1/(1-1/m)`，所以即使上百万个点，最高层也只有个位数到十几层——这正是"从顶层几步就能横跨向量空间"的数学依据。这个随机分层还带来一个工程好处：它无需在插入时维护全局有序结构，新增点只需抽一次随机数并建好对应层数的空邻居表即可，天然适合增量建图。

## 数据结构长什么样

### GraphLayers 的五个字段

`GraphLayers` 结构体有五个字段：`hnsw_m` 保存各层的连接数参数，`links` 是 `GraphLinks` 邻居表容器，`entry_points` 是入口点集合，`visited_pool` 是访问标记池，`residency` 记录链接文件的内存驻留策略。注意它不直接持有向量——向量在独立的向量存储里，搜索时通过 `FilteredScorer` 按点 id 取向量打分。这种"图与向量分离"的布局让图可以被压缩、mmap、换介质，而不影响向量存储的格式。

### EntryPoints 的两段结构

`EntryPoint` 很小，只有 `point_id` 和 `level` 两个字段，它的 `Ord` 实现只比较 `level`——所以固定长度优先队列排序的键就是层级。`EntryPoints` 把主入口点放在 `Vec<EntryPoint>` 里、备用点放在 `FixedLengthPriorityQueue<EntryPoint>` 里。`new_point` 处理新点插入时的三种情况：已有同层或更高层入口就保留它并把新点塞进备用；新点层级更高就用新点替换主入口、把旧入口降级到备用；一个入口都没有就直接把新点设为主入口。`main_points` 与 `extra_points` 分别把两段暴露给调用方。

### GraphLayerData 的落盘布局

`GraphLayerData` 是写进 `graph.bin` 的内容。它包含 `m`、`m0`、`ef_construct` 三个建图参数，以及 `entry_points` 的借用视图。也就是说，重启后加载图时，"从哪进图"和"图怎么建的"都从这个文件读出来。邻居表本身不在 `graph.bin`，而是在 `links.bin`（未压缩）、`links_compressed.bin`（位压缩）或 `links_comp_vec.bin`（压缩且内联向量）之一，由 `get_links_path` 按格式选路径。`GraphLayers::files` 返回的就是 `graph.bin` 加当前格式的链接文件这一对。

<figure class="wiki-viz" data-viz="qdrant-hnsw-layers-links-layout" data-kind="struct-layout" data-title="graph.bin 入口点记录与逐层链接表在文件里的排布"></figure>

### 链接文件的内部排布

`GraphLinksView` 的三种 `CompressionInfo` 对应三种物理布局。未压缩格式是一段扁平的 `u32` 数组，按点顺序连续摆放每个点的邻居，`offsets` 数组标出每个点的起点；压缩格式把邻居 id 位打包进字节流，用 `bitpacking_ordered::SliceReader` 读偏移，省掉大量空间；带向量的格式在每个零层点前额外放一份定长基础向量，每条邻居边再附带一份量化后的链接向量，供"内联图"搜索直接比较、免去回查向量存储。三种格式共享同一个 `GraphLinksView::load` 入口，按 `GraphLinksFormat` 分派。

### 驻留策略三态

`GraphLinksResidency` 有三个值：`Cold` 是纯 mmap、按需换页、可被操作系统回收，适合预期长期待在盘上的大图；`Cached` 是 mmap 但加载时阻塞预热页缓存，页仍可被回收；`Pinned` 是把链接读进匿名堆内存、不可被回收。`open_options` 按这三态决定 `Populate` 是否预热与 `Advice` 是否随机访问。`load_universal` 再根据后端类型决定是读进内存还是保留通用文件句柄——这套机制让同一份 `GraphLinks` 既能服务内存索引也能服务盘上索引。

### 搜索上下文的双结构

`SearchContext` 只有两个字段：`nearest` 是 `FixedLengthPriorityQueue<ScoredPointOffset>`，保存当前最优的 ef 个点，堆顶是最差的一个；`candidates` 是 `BinaryHeap<ScoredPointOffset>`，保存待扩展的候选。`with_entries` 把入口点标记为已访问并送进候选；`process_candidate` 在把点压进 `nearest` 后，只有"确实被加入"（要么队列没满，要么替换掉的不是同一个点）才推进候选堆。这两句话里藏着去重的关键：同一个点反复被邻居发现时，不会在候选堆里无限堆积。

## 怎么实现的

### 整条搜索的入口：GraphLayers::search

`GraphLayers::search` 是读侧的总调度。它先按 `entry` 分派：如果传的是 `SearchEntry::Point`，就调用 `search_entry` 从入口点的层级一路降到零层，把结果当作零层的起点；如果传的是 `SearchEntry::Seeds`，就直接用调用方给的一批种子点。接着用 `max(ef, top)` 保证 ef 不小于要返回的条数——否则候选池装不下 top 个结果。然后按 `algorithm` 分成 `SearchAlgorithm::Hnsw` 与 `SearchAlgorithm::Acorn` 两条：前者调 `search_on_level`，后者调 `search_on_level_acorn`。最后对 `nearest` 做 `into_iter_sorted` 取前 top 个。整个函数不到三十行，却把"入口分派—下降—零层搜索—排序截断"四件事串成一条直线。

### 入口点的选取：EntryPoints::get_entry_point

查询一开始要决定"从哪进图"。`get_entry_point` 先遍历 `entry_points` 主列表，找第一个让 `checker(point_id)` 为真的点——主列表按层级排序，所以第一个通过检查的就是最高层且可用的入口。如果主列表全被过滤掉，就退到 `extra_entry_points`：把备用队列里通过检查的点收集起来，用 `max_by_key(|ep| ep.level)` 挑层级最高的。这个两段查找保证了两件事：正常查询用最强入口，带过滤的查询在入口被剔除时仍能找到次强入口，不会因为"最高层那个点被过滤了"就整张图进不去。

### 高层贪心下降：search_entry 与 rev_range

`search_entry` 实现"从最高层降到零层"。它把入口点构造成一个 `ScoredPointOffset`，先用打分器算一次分数，然后用 `rev_range(top_level, target_level)` 逐层往下走，每层调用 `search_entry_on_level`，把返回的更近点作为下一层的起点。这里的 `target_level` 传的是 0，所以循环走遍所有层。`rev_range` 是倒序区间工具，正是"从高到低"的抽象。整段循环里每步都调用 `check_process_stopped`，让取消请求能立即打断一次长查询——这点在大图上很重要，否则停止信号要等整条下降路径走完才生效。

### 单层贪心的收敛：search_entry_on_level

`search_entry_on_level` 是束宽为 1 的贪心：从 `current_point` 出发，用 `for_each_link` 收集当前层的所有邻居，交给 `points_scorer.score_points` 批量打分，只要出现 `score_point.score > current_point.score` 就把 `changed` 置真并更新当前点；外层 `while changed` 直到某一轮没有更近的邻居才停。注意分数语义是"越大越近"，qdrant 统一把各类距离转成 similarity。批量打分一次算出一批邻居的分数，比逐个 `score_point` 调用省掉很多向量解码开销。这个函数不带 visited 标记，靠"单调变近"保证收敛——分数严格上升，图有限，所以必然停。

### 为什么高层只保留一个当前点

高层的目标不是找最近邻，而是"把查询送到零层的正确区域"。一个当前点加贪心转向已经足够完成定位：因为高层图极其稀疏，邻居少、边长，一步就能跨很远，贪心走几步就逼近目标附近。维护 ef 个候选在这里是浪费——候选堆的排序、lower_bound 判断都要付出成本，而稀疏图上多几个候选带来的收益微乎其微。源码注释直说这是"original HNSW paper"的标准做法。这份"高层省钱、底层花钱"的取舍，是分层结构能同时保证速度和召回的核心。

### 到达零层：从束宽 1 切到 ef 束宽

下降结束后，`search` 把零层起点交给 `search_on_level`。这里发生一次算法切换：从 `search_entry_on_level` 的单点贪心，变成 `SearchContext` 维护的 ef 宽束搜索。起点不止一个——`level_entries` 是一个切片，带 `Seeds` 入口时可以有多个起点，它们都被送进候选堆。ef 默认取 `max(ef, top)`，所以候选池至少和返回条数一样大。这一步的切换是整页最重要的概念：上面几层交换的是一个"点"，到零层才展开成一个"集合"，之后再也不缩小回单点。

### search_on_level 的主循环

`search_on_level` 的核心是 `while let Some(candidate) = search_context.candidates.pop()`。每轮先检查停止信号，再用 `candidate.score < search_context.lower_bound()` 判断是否该提前结束。没结束就从堆里弹出最近未扩展的候选，清空 `points_ids`，用 `for_each_link(candidate.idx, level, ...)` 遍历它的邻居，把没访问过的收进 `points_ids`；然后一次 `points_scorer.score_points(&mut points_ids, limit)` 批量打分，对每个打分结果调用 `search_context.process_candidate`，并立即用 `visited_list.check_and_update_visited` 打上访问标记。循环直到候选堆耗尽或被 lower_bound 截断。

### lower_bound 提前终止

`SearchContext::lower_bound` 取 `nearest.top()` 的分数——即当前最优 ef 个点里最差那个的分数。一旦堆顶候选的分数已经低于这个下界，说明"连最差的已选点都比这个候选好，而候选堆是按分数取的，后面的只会更差"，循环就可以 `break`。这是 HNSW 提前终止的全部秘密：不是走完整张图，而是"比当前最近还近的候选已经够 ef 个"。这个判断让搜索在零层也只扩散必要的一小片邻域，而不是扫全图。ef 越大下界越宽松、扩散越广、召回越高、耗时越长——这正是 ef 这个参数的物理含义。

### visited_pool 访问标记防重

访问标记来自 `visited_pool`，一个按点数大小复用的标记池。`get_visited_list_from_pool` 借出一个 `VisitedListHandle`，搜索过程中用 `check(link)` 判断邻居是否已访问、用 `check_and_update_visited` 原子地Check并置位。图是有环的，同一个点会从多条路径被发现；没有访问标记，候选堆会反复塞入同一个点、循环可能不终止。标记在"发现即打"而非"扩展才打"——`search_on_level` 里打分后立即对 `score_point.idx` 置位，这样另一条边再指向它时就直接跳过打分。池化复用的好处是避免每次搜索都分配一个和点数等大的位图。

### 邻居表读取：for_each_link 的过滤

`GraphLayers::for_each_link` 直接转发给 `self.links.links(point_id, level).for_each(f)`——从 `GraphLinks` 视图里取出这个点在这一层的邻居迭代器逐个回调。建图侧的 `GraphLayersBuilder::for_each_link` 多一步：它只遍历 `ready_list[link]` 为真的邻居，即已经完成连边的点，避免建图中间态里连到尚未就绪的点。读侧不需要这一步，因为落盘的图已经建完。这个差异说明"同一个 trait 方法在建图和查询两侧语义略有不同"，但调用方无需关心——`GraphLayersBase` trait 把细节封装在实现里。

### 图链接的落盘与加载：load_universal

`GraphLinks::load_universal` 是链接文件的加载入口。它先用 `open_options(residency)` 打开文件，按后端类型和驻留策略决定 `read_into_ram`：mmap 后端的 `Cold`/`Cached` 保留通用文件句柄，其他情况把整段读进 `GraphLinksEnum::Ram`。最后 `Self::try_new(owner, |x| GraphLinksView::load(x.as_bytes()?, format))` 构造自引用结构——拥有者持有字节，视图借用字节。`self_cell` 宏保证借用关系在类型层面成立。`links_heap_size_bytes` 揭示了一个细节：mmap 支持的链接堆占用为零，因为字节不在堆上——这正是大图能驻留盘上的原因。

### 搜索算法分派：Hnsw 与 Acorn

`SearchAlgorithm` 有两个变体。`Hnsw` 走标准 `search_on_level`；`Acorn` 走 `search_on_level_acorn`，后者实现 ACORN-1 算法，用 `hop1_visited_list` 与 `hop2_visited_list` 两张标记表支持"穿过被过滤掉的点继续走两跳"——当邻居被 payload 过滤剔除时，不是直接放弃，而是从它的邻居里继续找匹配点。这是带过滤查询的补偿机制。`GraphLayers::search` 只负责按枚举分派，不关心两者内部差异。这一页聚焦 `Hnsw` 骨架，`Acorn` 的两跳细节留给过滤相关的页。

### 链接文件的加载与格式转换

`GraphLayers::load` 是盘上图的加载入口。它先看 `compress` 标志：若为真，先用 `read_bin_via(&MmapFs, get_path(dir))` 读出 `GraphLayerData`，从中取 `m` 与 `m0` 构造 `HnswM`，调 `convert_to_compressed` 把链接文件原地转成压缩格式，再走 `load_universal`。转换之所以留在本地 mmap 路径上，是因为源码注解说当时还没有通用的 `UniversalWriteFs`——写操作只能用本地文件系统。若不需要转换，直接 `load_universal(&MmapFs, dir, residency)`。`get_links_path` 按 `GraphLinksFormat` 三选一返回 `links.bin`、`links_compressed.bin` 或 `links_comp_vec.bin` 的路径，所以同一目录下可能同时存在多个格式的链接文件，`files()` 只返回当前格式的那一份。这套"加载时可转换格式"的设计让索引能在不改结构代码的前提下切换空间/时间取舍。

### Acorn 两跳的独特数据结构

`search_on_level_acorn` 与标准束搜索最大的差别是它借了两张 visited 表。`hop1_visited_list` 标记两类节点：非删除且将被打分、加入 `search_context` 的邻居，以及被删除但被安排去探索其 2-hop 邻居的点。`hop2_visited_list` 记录已经作为 2-hop 探索过的节点——在它里面并不阻止该节点日后作为 1-hop 被正常处理。这个区分很关键：带 payload 过滤时，一个邻居可能因为不匹配而被"跳过"，但它的下一跳里也许有匹配点，Acorn 就顺着它继续找。`try_for_each_link` 遍历时，用 `rank < hop1_limit` 判断是不是"头部链接"，只有头部的非匹配点才被安排 2-hop 探索；超过 `hop1_limit` 的非匹配尾部链接则由 `hop1_tail_limit` 用均匀间隔共享预算，避免 payload-block 的尾巴占满打分额度。当 `m = 0`（纯 payload 图）时两个 limit 都设为 `usize::MAX`，退化为标准 `search_on_level` 的"全取"行为。

### 打分器把图步与向量步接起来

图搜索每走一步都要回答"这个邻居离查询多近"。`FilteredScorer` 就是这条桥梁：它持有 `raw_scorer`（可能来自量化向量，也可能来自原始向量存储）与 `ScorerFilters`（payload 过滤加删除检查）。`score_points(&mut points_ids, limit)` 先按过滤条件 `retain` 掉不匹配的邻居，再截断到 `limit` 个，最后用 `raw_scorer` 批量算出分数。`search_on_level` 主循环里交给它的是一批邻居点 id，拿回来的是 `ScoredPointOffset` 迭代器——图结构负责"去哪些点"，打分器负责"这些点有多近"，两者解耦。建图时用的是 `new_internal` 变体：它以"新点本身的向量"作查询、并传自己的 `not_deleted` 检查器，这与查询时的 `new` 变体语义不同。理解这层接口，才能明白为什么同一段 `search_on_level` 既能服务查询又能服务建图——只要换一个 scorer，一套图游走代码就复用了。

### 束搜索与贪心下降的收敛对比

两段搜索虽然共用图与打分器，收敛依据却完全不同。`search_entry_on_level` 靠"分数严格单调上升、图有限"保证终止——它不带 visited 表，因为只看单路径、不会分叉；一旦某轮没有更近邻居，`changed` 保持 false 就退出。`search_on_level` 则必须靠 `lower_bound` 与 visited 双重机制：它同时保留 ef 个点，允许"分数暂时不如当前但仍在队列"的点存在，若没有 visited，同一个环上的点会被反复塞进候选堆导致不终止。换句话说，束宽从 1 增到 ef 的同时，收敛责任就从"单调性"转移到了"下界 + 防重"。这也是为什么高层贪心可以省略 visited 表而零层不行——不是优化，是正确性所需。

<figure class="wiki-viz" data-viz="qdrant-hnsw-layers-descend-trace" data-kind="trace-path" data-title="查询从顶层入口逐层贪心下降到零层再束搜索的完整轨迹"></figure>

## 一次操作里数据怎么变

跟踪一次查询：从顶层入口点 0 出发，ef=4，目标向量靠近点 9。下面这张表把"高层下降"和"零层扩散"放在同一条时间线上，每一步只更新一个部件——这正是理解分层搜索的关键。

| 阶段 | 动作 | current / nearest | candidates | visited |
|---|---|---|---|---|
| 顶层 L2 | 从 entry_point 0 出发 | current=0 | — | 0 |
| L2 贪心 | 邻居里没有更近的，下降 | current=0 | — | 0 |
| L1 贪心 | 邻居 3 更近，更新；无更近，下降 | current=3 | — | 0,3 |
| 零层起点 | search_entry 返回 3 | nearest={3} | {3} | 3 |
| 零层第 1 轮 | 弹 3，扩邻居 5、7 | nearest={3,7} | {5,7} | 3,5,7 |
| 零层第 2 轮 | 弹 7，扩邻居 9、11 | nearest={3,7,9} | {5,9,11} | 3,5,7,9,11 |
| 零层第 3 轮 | 弹 9，扩邻居 12（已访问，跳） | nearest={3,7,9} | {5,11,12} | 3,5,7,9,11,12 |
| 触发停止 | 堆顶候选分 < lower_bound(9) | 保持 | — | — |

第 1、2 行是高层下降：注意 `candidates` 一直是空的——高层根本不用候选堆，只有一个 `current_point` 被反复更新。第 3 行降到零层时才把起点装进 `SearchContext`。第 4、5 行是零层扩散：每轮弹一个最近未扩展点，向它的邻居扩一圈，新的更近点同时进 `nearest` 和 `candidates`。第 6 行的邻居 12 已经在 visited 里（另一条路径到过），直接跳过打分——这是防环打转的关键。最后一行：堆顶候选 5 的分数已经低于当前最差结果 9 的分数，`lower_bound` 判真，循环 break。

### 为什么高层那几步不牵动候选集

回看整张表，前三行（L2 与 L1）里 `candidates` 与 `nearest` 始终是空的，只有 `current` 在变。这不是漏记，而是两段式骨架的直接体现：`search_entry` 在高层只调用 `search_entry_on_level`，后者既不开 `SearchContext` 也不碰 visited，只用一个局部变量记录当前最近点、靠"分数严格上升"收敛。`visited` 那一列在高层之所以标了 0、3，只是为了说明"沿同一点下降"时当前点被复用，并不意味着上层的点被登记进访问池——真正打访问标记的是零层的 `search_on_level`。

这也解释了一个常见困惑：既然高层不记 visited，贪心会不会绕圈？不会。因为 `search_entry_on_level` 只在 `score_point.score > current_point.score` 时才更新 current，分数严格单调上升；图有限，上升链必然终止。visited 在零层仍是必需的，因为那里保留了 ef 个候选、允许"分数暂时不如当前但仍在队列里"的点存在，同一个点会从多条边被反复发现，没有标记就会在环里打转。两层的停止依据因此完全不同：高层靠"分数不再上升"，零层靠"候选耗尽或 lower_bound 截断"。

### 两个阶段的部件对照

| 阶段 | 用的函数 | 维护的东西 | 停止条件 |
|---|---|---|---|
| 高层下降 | `search_entry` / `search_entry_on_level` | 单个 `current_point` | 分数不再上升且到达零层 |
| 零层搜索 | `search_on_level` | `nearest` + `candidates` + visited | 候选堆空或 `lower_bound` 截断 |

对照表说明：上层只交换"一个点"，下层才维护"一个集合"。这就是为什么高层图可以做得极稀疏——它只需要把 current 送到正确区域，不需要支撑完整的近邻搜索。

## 关键取舍

### 取舍一：分层换步数，代价是多份邻居表

同一个点出现在几层就在几层各存一份邻居，空间上比单层图多。换来的是搜索步数从"图直径量级"降到"层数 × 每层常数步"。层数按几何分布控制，期望值很小（约 1/(1-1/m)），所以多出来的空间有限。这是用少量冗余空间换查询时间的经典取舍。

### 取舍二：高层单点贪心、底层宽束，而不是全程宽束

如果所有层都用 ef 宽束，正确性没问题但高层会做大量无意义的候选排序——稀疏图上多候选几乎不提升定位精度。qdrant 把昂贵的候选维护推迟到零层，高层用最便宜的单点贪心。代价是高层一旦贪心走偏就没有"回头看候选"的纠错机会，靠的是图本身的导航性和随机层分布来兜底。

### 取舍三：图与向量分离，链接可 mmap

`GraphLayers` 不持有向量，只持有邻居表与入口点。这让链接文件可以独立压缩、mmap、按驻留策略换介质，向量存储另行管理。代价是打分时要按点 id 回查向量存储——`CompressedWithVectors` 格式正是为消除这次回查而把量化向量内联进链接表，用空间换一次随机访问。

### 取舍四：入口点按过滤条件挑选并留备用

`get_entry_point` 接受过滤检查，备用队列兜底。这让带 payload 过滤的查询仍能从有效点进图，代价是入口点维护逻辑复杂——`new_point` 要处理三种替换情况，`extra_entry_points` 要定长裁剪。收益是过滤查询不会因为"最强入口恰好被过滤"而退化。

## 边界与常见误解

**误解一：以为 `GraphLayers` 直接持有向量。** 不是。它只有 `hnsw_m`、`links`、`entry_points`、`visited_pool`、`residency` 五个字段；向量在独立向量存储里，通过 `FilteredScorer` 按 id 取。

**误解二：以为高层也在维护 ef 个候选。** 不是。`search_entry_on_level` 只维护一个 `current_point`，`SearchContext` 的双结构只在零层搜索里出现。上面几层交换的是一个点，不是一个集合。

**误解三：以为 `graph.bin` 里存着邻居表。** 不是。它只存 `m`/`m0`/`ef_construct` 与 `entry_points`；邻居表在 `links.bin` 系列文件里，由 `get_links_path` 按格式选路径。

**误解四：以为分数越小越近。** 在 qdrant 里相反——`similarity` 统一成"越大越近"，`search_entry_on_level` 用 `score > current` 判断更新，`lower_bound` 返回的是"最差已选点"的分数。弄反方向会把贪心写成远离目标。

**误解五：以为 `SearchEntry::Seeds` 也要先下降。** 不用。`Seeds` 分支直接把给定点当零层起点，跳过 `search_entry`；只有 `Point` 分支才逐层下降。分片合并等场景用 `Seeds` 绕过入口点。

**误解六：以为搜索会走完整张图。** 不会。`lower_bound` 在候选分数低于当前最差结果时就 break，visited 又阻止重复扩展，所以零层也只扩散局部邻域。ef 越大扩散越广，但不是全图扫描。

**误解七：以为层数与数据分布有关。** 无关。层数来自 `get_random_layer` 的几何分布抽样，`level_from_sample` 只吃一个均匀随机数与 `level_factor`，不看向量内容。测试数据边界时用的 `sample=0.2` 在 m=8 下仍落在第 0 层——这是概率规则，不是空间规则。

**误解八：以为备用入口点是排序好的。** 不是。`extra_points()` 内部用 `iter_unsorted()` 返回备用队列，它只保证按 level 取最大时才稳定；`get_entry_point` 需要 `max_by_key(|ep| ep.level)` 才能从备用的里挑最高的一个。把备用当有序列表用会挑错起点。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/index/hnsw_index/graph_layers.rs` | `GraphLayers` | 多层图读侧容器与 `search` 总调度 |
| `lib/segment/src/index/hnsw_index/graph_layers.rs` | `search_entry` | 从入口逐层贪心下降到零层 |
| `lib/segment/src/index/hnsw_index/graph_layers.rs` | `search_on_level` | 零层 ef 宽束搜索主循环 |
| `lib/segment/src/index/hnsw_index/entry_points.rs` | `EntryPoints` | 主/备入口点集合与按过滤挑选 |
| `lib/segment/src/index/hnsw_index/graph_links/view.rs` | `GraphLinksView` | 链接文件的零拷贝解析视图 |
| `lib/segment/src/index/hnsw_index/graph_links/links.rs` | `GraphLinks` | 自引用的邻居表容器与加载 |
| `lib/segment/src/index/hnsw_index/search_context.rs` | `SearchContext` | `nearest` 与 `candidates` 双结构 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`GraphLayers`、`EntryPoints`、`GraphLinks` 的直接出处。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：分层可导航小世界图与贪心下降的原始描述。
- [Qdrant 向量索引文档](https://qdrant.tech/documentation/concepts/indexing/)：HNSW 参数与图搜索的产品视角说明。

## 与主核 / AI 的关系

主核（`engine/db/`）的向量索引如果要引入分层图，这一页有四条经验值得直接借鉴。

1. **把"定位"和"精搜"拆成两个阶段。** qdrant 用高层单点贪心做粗定位、零层宽束做精搜，两个阶段用不同数据结构。给 agent 设计检索栈时，也可以先用一个廉价的粗排把候选缩到正确区域，再用昂贵的精排，而不是全程用最贵的算法。

2. **入口点要可按条件挑选并留兜底。** `get_entry_point` 接受过滤闭包、备用队列兜底，让带过滤的查询不至于进不去图。给 agent 设计带约束的图/树搜索时，入口点选择要参与约束判断，并准备次优入口。

3. **访问标记池化复用是热路径的必需品。** 图有环，没有 visited 就会打转；每次搜索新建位图又太贵。给 agent 写图游走或去重逻辑时，用可复用的标记池而不是局部新建集合。

4. **数据结构要能换介质。** `GraphLinks` 的三种驻留策略让同一份索引在内存和盘上通用。给 agent 设计索引存储时，把"结构"和"存放位置"解耦，才能在不同规模下复用同一套读取代码。
