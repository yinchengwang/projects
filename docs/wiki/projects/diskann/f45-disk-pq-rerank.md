---
project: diskann
feature: disk-pq-rerank
title: 磁盘 PQ 压缩与重排：导航用小编码，高点按需读
page_type: feature
schema_version: 2
refs:
  - path: diskann-disk/src/storage/disk_index_reader.rs
    symbols: [DiskIndexReader, new, get_pq_data]
  - path: diskann-disk/src/storage/quant/pq/pq_generation.rs
    symbols: [PQGeneration, PQGenerationContext]
  - path: diskann-disk/src/search/provider/disk_provider.rs
    symbols: [DiskProvider, DiskAccessor, DiskSearchScratch, RerankAndFilter, post_process, ensure_loaded, pq_distances, flat_search]
  - path: diskann-disk/src/search/pq/pq_scratch.rs
    symbols: [PQScratch, new, set]
  - path: diskann-disk/src/search/pq/quantizer_preprocess.rs
    symbols: [prepare_query, preprocess_query]
  - path: diskann-disk/src/build/configuration/disk_index_build_parameter.rs
    symbols: [NumPQChunks, new_with, PQChunksError]
  - path: diskann-providers/src/model/pq/fixed_chunk_pq_table.rs
    symbols: [FixedChunkPQTable, compute_pq_distance]
  - path: diskann-disk/src/storage/quant/generator.rs
    symbols: [QuantDataGenerator, generate_data]
  - path: diskann-providers/src/storage/pq_storage.rs
    symbols: [load_pq_compressed_vectors_bin]
---

# 磁盘 PQ 压缩与重排：导航用小编码，高点按需读

## 先讲个场景

假设一条查询想找五个点，而图导航已经访问了两百个点。若每访问一个点就为候选读完整向量，读取次数会随导航工作量走；若一直只用压缩距离，误差又会影响最后的排序。这里的“重排”是把已找到的候选按新距离重新排，不是把整幅磁盘图换地址。这条路径先让导航读取带邻接表的节点块、对邻点查表估距，再只为交给后处理器的一部分高点计算精确距离。

压缩值与高点值可以明显不同。下面六个数是为解释机制编造的；图节点与每个候选的选择是真实代码，召回率、IO 降幅和延迟提升并不是这组数能证明的结论。在真实实现中，先准备查询表和读邻接，距离表随后可供起点与邻点共用；后处理只消费已经收集到的候选。因此“少量”指的是可能用于这一阶段的高点，不是每次导航邻接都额外做了一个标记。

<figure class="wiki-viz" data-viz="diskann-f45-flow" data-kind="step-machine" data-title="磁盘查询的三段：PQ 估距用于导航，高点重排只对后处理候选"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f45-flow.html" title="PQ 粗算、导航与高点重排的先后" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

压缩路径让距离比较通常不必对每个图候选再读原向量；`DiskProvider` 持有图头、高点距离计算器和 `Arc<PQData>`，`DiskAccessor` 用 `PQScratch` 在 8 位码与预计算查表值间求近似距离。`RerankAndFilter::post_process` 才是普通重排名单的出口，高点装载、关联数据随顶点块读取、调用方可选拿回原向量，也在这一层分清。

## 机制是什么

构建期有**搜索用 PQ** 与可能存在的**建图期量化**两套量化路径。搜索用 PQ 由 `DiskIndexBuilder::generate_compressed_data` 启动，代码训练 `PQGeneration` 对应的量化器，然后 `QuantDataGenerator::generate_data` 写出压缩码；建图量化由后端按图的构建选项配置，不在这页执行 HQ 解量化或建立新的搜索协议。搜索端读的是搜索 PQ，PQ 表的查表规则应与距离度量一起查，不能把 `f32` 原向量等于 PQ 的重构中心。

磁盘压缩实际按每个点一个字节码计算，而不是任意比特预算直接驱动磁盘。`NumPQChunks::new_with` 接受一至维度个 chunk，并要原始维度非零。若输入是一百二十八维 `f32`，每份原向量占五百一十二字节；chunk 数为八、十六、三十二、六十四时，矩阵码长为八、十六、三十二、六十四字节。这个 8 位码长度只是压缩码，不含码本、图头、节点邻接表或高点文件的读量。“压缩比越高越好”应指字节更少，不是 chunk 更多。若维度不能被 chunk 数整除，还有子向量划分的细节，不能假设每 chunk 恰好整分。

## 数据结构长什么样

`PQScratch` 有四项：`aligned_pqtable_dist_scratch` 是查询与每块各个中心的距离表，`aligned_dist_scratch` 放一批点的求距结果，`aligned_pq_coord_scratch` 放当前批点的码字节，`query_scratch` 是预处理前的查询。前三个由带对齐限制的 `Poly` 分配，长度按 `graph_degree`、`num_pq_chunks`、`num_centers` 求出，不按磁盘高点向量宽度。`DiskSearchScratch` 把这组缓冲与 `distance_cache`、`vertex_provider` 放在一起，由每查询借用的访问器使用。

图边上的节点块是另一份数据：在一个 `DiskVertexProvider` 批次里，节点带全精度向量、邻接和关联数据；批量估距的是展开得到的邻点，而不是把邻接表字节再解释成 PQ 码。`DiskIndexReader::new` 按 `DiskIndexBuilder::new` 生成的两个文件路径加载枢轴表和码矩阵；矩阵此时在内存里，而 `DiskVertexProvider` 所需图文件中的高点向量，按图路径取批时才装载。两类数据用途、更新时机与数据形态都不同。

高通读不求整份文件驻留：`distance_cache` 是当前访问器里的 `HashMap`，一次装载可留下高点距离与其他字段，后面查询内部可复用。

如何分别保存高点向量与压缩码，直接关系到查询是否会为了比较距离反复读取完整记录。`DiskIndexSearcher` 的高点读取与运行中的候选列表不是同一个对象。图头提供起点，码矩阵已在内存，节点块和查询距离表各有自己的载体。下面会把这些文件、缓冲和每次调用重新覆盖的数据分开，避免把一次压缩估距的轻量误认成整条查询不再访问磁盘。

`PQScratch` 表的大小随 chunk 数与中心数增长；码字节槽与距离槽还受一次处理的节点宽度约束。`PQData` 则由 `DiskIndexReader` 装配，包含量化表和已读入的压缩码；其 `Arc` 共享不表示可以在不同查询里就地覆写矩阵。图档的文件头是另一份信息，定位点时由供给器使用。`DiskProvider` 里的距离计算器专门处理高点，而不是把查询距离表换一种类型复用。

图档中的高点向量与独立码矩阵不是同一个载体，查询距离表也不能替代高点距离。数据结构和读取方式共同确定：在什么阶段只需要码，何时才要完整的向量、边与关联数据。高点数据不逐点线性取文件，因为批量提供器同时受节点粒度、对齐读与批处理约束。`get_vector` 返回当前提供器的向量视图，不能凭它认定所有高点已常驻；`get_associated_data` 与 `get_adjacency_list` 分别从同一批解析结果取得关联值和邻居。`ensure_vertex_loaded` 在缺失批上先 `load_vertices`，再对每个点 `process_loaded_node`，把原记录变成可查询的视图。

## 怎么实现的

### 一次性装载码本，逐查询准备距离表

`DiskIndexReader::new` 让 `PQStorage` 读 pivot 文件并得到 `FixedChunkPQTable`，取码矩阵的元数据，再按点数与 `nchunks` 校验二进制矩阵形状，组成 `PQData`。`DiskIndexSearcher::new` 从图头、PQ 维度、chunk 数与中心数构造 `DiskSearchScratch` 模板，并在查询时调用 `pooled_for_query`。其中 `PQScratch::prepare_query` 先复制并校验查询 `f32` 长度，再调用 `preprocess_query`。

`preprocess_query` 对每块中心计算查询点与它的距离，得到 `num_chunks × num_centers` 的 `f32` 表。当前实现的 `L2`、`Cosine` 与 `CosineNormalized` 都进入 `SquaredL2` 的 `process_into`，`InnerProduct` 用 `InnerProduct` 的 `process_into`。这里的“余弦进入平方欧氏”属于现有分派，不能顺手写成所有度量共用同一个算法，也不能说它在搜索阶段对所有输入做了归一化。表建立时才做与中心比较，之后查表。

### 粗算只查每个码的对应项

`DiskAccessor::pq_distances` 将待判编号交给 `compute_pq_distance`，同时给出 chunk 数、对齐查表、压缩码矩阵和临时结果槽。`compute_pq_distance` 与相关查表函数以 `u8` 码作位置索引，将查询距离表中的对应项累加为该点估计；`pq_distances` 再逐项回调点号及 `f32` 距离。因此导航走 `expand_beam` 时得到的是先有读取、再有邻边批量估距的顺序。图入口的 `medoid` 也在 `start_point_distances` 里估距。扁平扫描把这些估距串成流，但扫描过滤在编号上更早。

查表是近似：码字重合的向量块一般会产生相同的粗算贡献；真正向量的细节并非原样保存在四分之一或被减半的码里。压缩精度还依赖训练、编码和度量输入，不保证每对距离都偏大/偏小，不能据一次估计大小直接决定高点最终名次。

### 高点批量装载而非逐点读一个向量

`RerankAndFilter::post_process` 接受遍历给的候选编号。它先查当前 `distance_cache`：若命中，复用那里保存的全精度距离、关联数据和可选向量；若未命中，把编号放进 `uncached_ids`。之后 `ensure_vertex_loaded` 将这些未缓存编号批量交给 `vertex_provider` 的 `load_vertices` 与 `process_loaded_node`。这按顶点供给器取全精度向量和关联数据，不是只靠 `get_vector` 就能保证新点已经读入。`ensure_loaded` 用 `distance_comparer.evaluate_similarity` 算高点距离并缓存，单条后处理链又对这些候选排序，`extend_output` 才把它们写入输出。

标准后处理可以按谓词先排掉不匹配编号再查缓存和读高点；内联模式在更早处筛成匹配候选时，后处理器传入的是 `AcceptAll`，不需要重做同一谓词。后者仍可能为高点距离读取节点块，不能说“过滤发生在访问时，所有后处理就没有 IO”。图导航若在展开时将已读节点算过高点，命中缓存能避免该点重算；未命中则仍执行高点读取。取消重复打分和取消高点读取是不同层次的事。

### 扁平扫描也保留重排接口

`flat_search` 建 `DiskAccessor` 并带可选扫描过滤，调用 `flat_knn_search`，传入一个 `RerankAndFilter`，内部处理 `PostprocessStrategy::AcceptAll`。扫描的码流选出的清单交给后处理器时才计算所需高点值。它的 `AcceptAll` 只表示已经处理过的扫描谓词不重做，不表示评分或高点读取已消失。压缩图候选与高点重排候选数量的关系在每模式传入的后处理入口决定，不能把最终 k 误读为最多只读取 k 个高点：扫描里传给后处理的起点数就是 `neighbors_before_reranking`。

### 两种返回路径与高点副本

普通 `search` 的 `SearchOutput` 保存点号、距离及关联数据。`search_with_indexed_vectors` 另给可选向量切片；`extend_output` 在 `cache_indexed_vectors` 打开时复制候选的原始索引向量，缺向量会产生错误而非填回 PQ 中心。高点重排后的距离返回给调用方，不是未重排的 PQ 估计；两者是否完全一致未作保证。返回原始向量属于按输出需要复制，不能和“导航不用所有原向量”混为同一缓存机制。

### 增减 chunk 的边界

`NumPQChunks::new_with` 拒绝零维或 `num_chunks > dim`；大于零的合法 chunk 数是可配置的。chunk 越小，码矩阵每向量通常越短，却不一定让节点块整体同比缩小：节点中仍有向量和邻接表，节点长公式另计两者，文件 IO 还要算批读、对齐与扩展节点。增长导航的候选宽度或最终高点重排名单，会增加另一方向的成本。扩大重排名单是访问器收到更多候选后高点读取与算距的工作，不是把 `NumPQChunks` 改成能自动补救所有漏召回的开关。

## 一次操作里数据怎么变

第一步把高点文件中的块搬进本次读取缓存，第二步得到邻接编号后在内存做 PQ 查表；第三步把导航池里的特定候选取出去查询高点缓存，未命中就另装高点向量，并写回高点距离与关联数据。这里“两次读”是逻辑数据流示意：若高点节点刚由邻边批次装载，后处理命中已有 `distance_cache` 就可能不再次触发高点载荷。

从一次查询的顺序看：`search_internal` 新建本次 `IOTracker`，调用策略入口取得访问器；草稿池先借出或新建 `DiskSearchScratch`，再为查询准备好距离表。导航经过节点时，`ensure_loaded` 把高点记录留在本次缓存，邻边可马上交由 `pq_distances` 粗算。导航候选列表改变之后，由后处理入口接收一组已确定要输出的候选编号，而不是再扫描所有导航节点。

后处理内部先收集命中缓存者，并把未命中编号收集到另一个列表；随后按高点供给器批量装载未命中的记录，逐个算高点距离并加入候选结果。命中和未命中最后都进入同一组排序，而不是某些永远是高点、某些永远是粗估的部分混合输出。排序完成后，`extend_output` 重排以顶点编号、距离和关联数据为主要返回字段，精确向量只作为需要时另取的载荷。这样可以让存储布局决定读取方式，调用方决定是否需要向量。到此处输出里的距离是高点距离，关联数据与向量槽也有对应编号。若用户还要核验原向量，可以从已有向量副本或当前提供器复制，额外的向量输出仍需这些存储代价。

查询结束后，本次访问器的缓存清空，草稿归还到池；复用该草稿之前还会 `clear` 供体及 `distance_cache`。因此同一次查询中能从缓存省下对某点的高点计算，不代表下条查询沿用非零初始命中列表。压缩码与表的结构也可以缓存，它们和“这个点在这一查询里算过多少”是不同生命周期。

<figure class="wiki-viz" data-viz="diskann-f45-paths" data-kind="cache-hierarchy" data-title="高点载荷按需读取：导航读节点块，重排先查点级缓存"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f45-paths.html" title="导航块、PQ 码矩阵与高点点级缓存的往返" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 关键取舍

用 8 位码可以缩窄每个点需要扫描或查询的距离来源，把许多查询准备转成内存中表查与累加。代价是距离误差会改变近邻次序和图导航方向，码也不能直接还原路径上所有点的准确值。把高点放在带向量的节点块里，可以服务导航时的邻接读取，但块也包含边与填充；一旦维持一份独立的稠密高点矩阵，就需要另一套复制、对齐与一致性机制。此处用已有节点载体加按需缓存，换取布局一致，某些高点恰好已装载的查询可以复用。

重排名单越大，可能纠正更多粗排误序、覆盖率也看候选供给，但高点向量比较和读量上升；名单小则成本低、纠偏能力有限。用分母更多 chunk 可能改善量化表达，但反方向增加码字节和内存表。调 chunk 与调重排名单是两个旋钮，一个决定粗计算分辨尺，一个决定最终请回多少高点。没有从源码可得的通用最优值或保证单调增长的召回曲线，因此下游要测实际数据。

## 边界与常见误解

- **不是所有磁盘节点字节都属于 PQ。** chunk 库在独立数据矩阵里常驻；节点块仍需全精度向量、邻度和关联数据。所谓“磁盘节点只存压缩码”应修正为此搜索路径通常不向“每个导航候选”请求它的原向量，高点仍按需读取。
- **不是每个图排名点都重排。** 只有交给后处理器的候选才会走这条高点路径；错的粗排可以把真近点挤出固定列表，增加后市候选也无法捞回未进入高点名单的点。
- **不是每次后处理都要多点重读。** 高点先查访问器 `distance_cache`，再用批量提供器拉缺失点；节点 supplier 是每次查询所有并清空的草稿组件，而 `DiskIndexSearcher` 的缓存预热可以保有另一个共享高层缓存，不能混淆两者的所有权与清理时机。
- **不是固定的压缩比、IO 降低或召回增益。** 原始向量类型、节点边域和填充及批对齐使一块节点不等于只存一个压缩码；召回还依赖模型训练及量测。对“IO 越高越召回”这类经验说法，只能讲适用的代价方向，下面只画码长与旋钮的模型关系，没有实测坐标。

<figure class="wiki-viz" data-viz="diskann-f45-curve" data-kind="curve-plot" data-title="PQ chunk 与高点重排名单是关于不同代价的旋钮（解析示意）"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f45-curve.html" title="PQ 码长与前 k 重排名额的解析示意" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

图上的码长条按 `128` 维 `f32` 计算，只指单个搜索 PQ 码的字节数；最终名单放大时，高点读取与高点计算可能更多，两项都要实际测量。
- **重排名单是请求候选的边界，不是召回的保底。** 扩名单能改变先前进入列表的邻居，不能补回压根没供给的编号；名次改变也可能让早先已错过的点仍不被找回。

## 源码落点

- [高点距离、访问器与缓存](<D:/opensource-repos/vector/diskann/diskann-disk/src/search/provider/disk_provider.rs>)：`DiskAccessor::pq_distances`、`ensure_loaded`、`RerankAndFilter::post_process`。
- [查询缓冲与预处理](<D:/opensource-repos/vector/diskann/diskann-disk/src/search/pq/pq_scratch.rs>)、[度量与查表](<D:/opensource-repos/vector/diskann/diskann-disk/src/search/pq/quantizer_preprocess.rs>)：`PQScratch`、`prepare_query`。
- [码矩阵读取](<D:/opensource-repos/vector/diskann/diskann-disk/src/storage/disk_index_reader.rs>)：`DiskIndexReader::new`。
- [搜索 PQ 生成与代码编号](<D:/opensource-repos/vector/diskann/diskann-disk/src/build/builder/build.rs>)：`DiskIndexBuilder::generate_compressed_data`、`NumPQChunks::new_with`。
- [提供器与装配](<D:/opensource-repos/vector/diskann/diskann-disk/src/search/provider/disk_provider.rs>)：`DiskIndexSearcher::new`、`ensure_vertex_loaded`、`DiskSearchScratch::pooled_for_query`。

## 参考

- [磁盘布局与节点寻址](f39-disk-layout-sector-nodes.md)：高点存在哪一段、怎样从节点号定位。
- [缓存预热](f43-bfs-prefetch-cache-factory.md) 与 [搜索模式](f44-disk-search-mode-dispatch.md)：预热缓存不同于动态候选重排；过滤的时机在模式入口选定。
- [DiskANN 上游仓库](https://github.com/microsoft/DiskANN)：本页以仓库 Rust 磁盘索引读取和重排代码为准。
- [乘积量化背景](https://www.cs.cmu.edu/~jegelka/world/demo-pq.html)：解释子空间码本的论文背景，不是该仓库码字符号。

## 与主核 / AI 的关系

主核或 AI 检索层可以把“召回清单”与“最终排序对象”分开：走图时用低成本码，最终给出少量对象时回查存储。缓存应做到按点号可重复定位，命中不复用上次查询距离以外的数据；如果过滤器改变可接受对象，正在缓存的高点距离未必不能复用，但高点和关联数据应来自同一访问上下文。是否值得读高点取于精度要求、二次重排带宽与查询连接约束，不是每次召回越多就越好。正文的压缩率、读量和召回变化是机制的条件式描述，未借无关数据充当测试结果。
