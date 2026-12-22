---
project: diskann
feature: search-accessor-query-distance
title: 搜索访问器：查询对象、邻域展开与距离计算的边界
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/glue.rs
    symbols: [SearchAccessor, SearchStrategy, HybridPredicate, NotInMut, FilteredAccessor, expand_beam, starting_points]
  - path: diskann/src/provider.rs
    symbols: [DataProvider, NeighborAccessor, NeighborAccessorMut, get_neighbors, set_neighbors]
  - path: diskann-inmem/src/provider/mod.rs
    symbols: [SearchAccessor, Strategy, distances_to, expand_beam, Provider, search_accessor, post_process_as]
  - path: diskann-inmem/src/repr/mod.rs
    symbols: [Search, ExpandBeam, evaluate, id_limit, PostProcess]
  - path: diskann-inmem/src/repr/internal/packed.rs
    symbols: [ExpandBeam, reader, distance, evaluate, prefetch_tag]
  - path: diskann-disk/src/search/provider/disk_provider.rs
    symbols: [DiskAccessor, DiskSearchStrategy, ensure_loaded, cache_indexed_vectors]
  - path: diskann/src/graph/index.rs
    symbols: [DiskANNIndex, search_internal, start_point_distances, expand_beam]
---

# 搜索访问器：查询对象、邻域展开与距离计算的边界

## 先讲个场景

所有图搜索看起来都在做同一件事：从起点开始，反复挑出值得访问的顶点，取它的邻居，算这些邻居离查询有多远，把合适的候选送回来。真存盘时这些邻居可能位于一张内存拥塞数组，也可能位于按扇区读出的磁盘节点，甚至经过量化。若算法直接访问每种后端的数组，连一个 hop 都要按存储版型写一遍；若把距离计算整个上移给调用者，底层又拿不到利用率最高的批量读取机会。

访问器就是这段策略与存储之间的边缘对象。它保有一个查询，把“取出这一波邻接表并算出距离”作为一次粗粒度调用交给策略。访问器不必接收访问历史 `HashSet` 来筛掉重复点；谓词由通用内核传入，后端可以批量读、批量算，但必须按自己的性能约束控制次数。以下讲清谁拥有访问器、哪些调用真的属于一次往返，以及距离何时可以预处理、何时只能逐次算。

<figure class="wiki-viz" data-viz="diskann-qaccessor-layers" data-kind="arch-layers" data-title="搜索访问器的职责分层：策略构造、访问器执行与底层向量和邻域"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-qaccessor-layers.html" title="搜索访问器的职责分层：策略构造、访问器执行与底层向量和邻域" loading="lazy" style="width:100%;min-height:645px;border:1px solid #d5e3e7;border-radius:8px"></iframe>></figure>

## 一句话职责

`SearchAccessor` 是图搜索的扩展接口，负责给出起点、为起点求距，以及 `expand_beam` 的邻接表读取和固定查询到邻居的距离计算。它不一个人维护优先队列或访问历史。它由一个具体的访问策略为特定查询构造，通常借用数据后端和查询数据。

## 机制是什么

`glue::SearchAccessor` 不是 `DataProvider` 的别名。`DataProvider` 定义索引需要的号映射、上下文、错误及与读写有关的关联类型；`NeighborAccessor` 单独取一张邻接表，当前签名接收 `&mut AdjacencyList<Self::Id>`。搜索访问器把这些底层能力合在上方的展开操作里，按查询解释距离。插入、删除的检索也会构造访问器，接口因此不保证一定只增地读图，也不保证一次展开只访问一个点。

`expand_beam` 接收一批待展开的内部编号、一个 `HybridPredicate` 和一个邻居回调。谓词可以先检查访问历史；回调取得编号与浮点距离。它们不是底层 `get_neighbors` 的参数：访问器实现仍可决定如何读、在哪一层过滤、读后保留什么。源码明确没有规定 ID 的遍历顺序、叶子距离的计算顺序或谓词求值顺序，所以依赖确定顺序时要在上层记录或实现处核实，不能从接口声明补出一个保证。

## 数据结构长什么样

`SearchStrategy` 的关联类型 `SearchAccessor` 带有与外层 `Provider` 相同的内部编号。它的 `search_accessor` 接收工厂主体、数据后端、上下文与查询值，返回可失败构造的访问器。接口的文档将查询进入“构造查询计算器”的时机定义为一次；这只是入口约定，不表示所有实现都在构造时预计算每个候选的距离。展开策略抽象不是靠公开的字段间接访问查询：有的策略把它放在访问器里，有的只把它给更底层的展开内核。

内存后端能说明这种边界的真实对象。`provider::SearchAccessor<'a>` 的一系列借用字段如下；这里的 `repr::ExpandBeam` 是 crate 内部动态接口，与上层 `glue::SearchAccessor` 同名但职责不同，也不可把它们都叫作公开策略 trait。

```rust
// diskann-inmem，省略私有初始化和回调类型约束
neighbors: &'a Neighbors;
ids: AdjacencyList<u32>;
expand_beam: Box<dyn repr::ExpandBeam + 'a>;
id_limit: IdLimit;
buffer: Vec<Neighbor<u32>>;
post_process: Option<Box<dyn repr::PostProcess + 'a>>;
provider: &'a (dyn Any + Send + Sync);
start_points: Range;
counters: LocalCounters<'a>;
```

`neighbors` 管理邻接表来源；`ids` 保存本次从表里取出后经谓词保留的编号；`buffer` 是计算后放回距离的本地结果槽；`id_limit` 记录内部展开内核可安全接受的编号范围。`expand_beam` 是具体数据类型和指标载荷，而不是另一个存储地。`provider` 和 `post_process` 属于后处理支持，`start_points` 与 `counters` 分别是本次起点的范围和轻量统计；`counters` 不参与距离选择。这些字段以引用和有界类型的语义组织，不能据此断定查询已经深拷贝进整个数组，更不能画出未经测量的字节偏移。

磁盘解析的结构不同：`DiskAccessor<'a, Data, VP>` 有 `provider`、`io_tracker`、`scratch: PoolOption<DiskSearchScratch<...>>`、`query: &'a [Data::VectorDataType]`、`cache_indexed_vectors` 与 `flat_scan_filter`。`DiskSearchScratch` 含 `distance_cache`、`pq_scratch`、`vertex_provider`。这里查询切片和本次距离缓存都在访问器上，`cache_indexed_vectors` 则决定是否额外保留来源向量副本；它可以为后处理提供数据，但会让每项缓存占用增加。清空缓存和释放自己的后备分配是不同的动作，`Drop` 调用 `clear` 不应理解为把借来的 provider 或全库向量顺便销毁。`scratch_pool` 位于 `DiskSearchStrategy` 与磁盘搜索器的生命层，缓存可清空，一个访问器结束后不把该查询当作公共缓存持续散发；并行请求也不会因共用一个池而共享缓存内容。

两张结构图放在一起读，注意这里的同一概念可以换位置而语义不变。通用策略只给出编号和距离，内部展开对象可以有 reader 或 PQ 表；`GraphDataType::VectorIdType` 在磁盘访问器上为 `u32`，到底属于哪个后端仍是类型与构造决定。`SearchAccessor` 字段里的 `ids` 是本次展开的临时编号，不是后端永久编号空间；源有多长、有无空洞、是否已删除，要由后端数据和谓词核实。`filter` 放在 `expand_beam` 入参，而非每次访问器都持有一份 `HashSet`，所以数据布局上能同时存放多个查询各自的访问集合，不由访问器本身统计重复。

<figure class="wiki-viz" data-viz="diskann-qaccessor-relate" data-kind="graph-relate" data-title="全局内核、查询访问器借用、内存展开内核与磁盘缓存的关系"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-qaccessor-relate.html" title="全局内核、查询访问器借用、内存展开内核与磁盘缓存的关系" loading="lazy" style="width:100%;min-height:645px;border:1px solid #d5e3e7;border-radius:8px"></iframe>></figure>

## 怎么实现的

### 一、Strategy 是构造工厂，SearchAccessor 才是执行者

`DiskANNIndex::search_with` 接收一个 `SearchStrategy`；`Knn::search` 交给它的 `search_accessor` 调用，得到绑定查询的访问器。`SearchAccessor` 要求 `HasId`，所以 `search_internal` 可从 `starting_points` 或 `start_point_distances` 得到 `DP::InternalId`、再把它们写入优先队列。策略本身可带配置和后端引用，不要求它每次自己执行 `get_neighbors`；同样的策略可以产生不同查询或不同借约生命期的访问器。调用者选择实现 strategy，内核选择使用打开窗口和访问器接口，存储版型不必成为算法泛型参数。

### 二、内存策略把查询传到动态展开内核

以本页固定的内存后端为例，`diskann-inmem` 的 `Strategy` 实现 `SearchStrategy`，把具体类型交给 `SearchAccessor<'a>`。`Search` 的 `search_accessor` 给定代表达式，`FullPrecision` 的 `__search_accessor` 为具体元素类型造动态 `expand_beam`，再装配普通邻接表、范围和统计。全精度路径把元素与其查询作为切片交给 `make_expand_beam`；`into_expand_beam` 构造带查询与指标的结果对象并把类型擦成 `Box<dyn repr::ExpandBeam>`。按数据表示和指标分派后，主体搜索路径无需按每一种存储表示重复实例化。

### 三、动态接口分开单点和批量求距

crate 私有的 `repr::ExpandBeam` 有两个求距操作：`evaluate(i)` 用于起点或单点，`expand_beam(list, buffer)` 用于整串内部编号。它先提供 `id_limit()`，`SearchAccessor::new` 保存该限制，展开前将收到的邻居按 `id_limit.is_in_bounds` 和传入 `filter` 同时保留。合法编号到内核的后置条件由接口安全约定约束；过滤先于批量调用很重要，因而不合法或不需继续展开的编号不进入那条要求调用方满足边界的路径。两者各取 `pred.eval_mut(i)` 一次来判断当次是否允许，最后返回距离条目交给上层。

### 四、内存起点与邻居各有自己的数据入口

内存 `SearchAccessor::start_point_distances` 把 `start_points` 的范围交给 `distances_to`，逐个调内部内核的 `evaluate`。后者的 `evaluate(p)` 返回 `Some(distance)` 才计数并调用外部回调，返回 `None` 被 `distances_to` 转成“取不到起点”的错误。邻居循环调用内部 `expand_beam.evaluate(p)` 的规约相同，两者走同一内部入口。不过这些单点操作只在起点求距及 FlatScan 的 `DistancesUnordered` 等分支用到，图展开走批量入口；不能说每次邻居展开都会先逐个 `evaluate`，再跑一遍批量计算。`starting_points` 自身只把范围转成 Vec，请求向量未参与起点编号的列出。

### 五、先读表、后过滤、批量算、再回调

公开的内存 `impl glue::SearchAccessor` 把展开委派到同名私有方法。先检查后处理是否缩小过 `buffer`，若小于最大度就用 `resize_with` 恢复默认槽；实际邻居数必须落在 buffer 范围内。对传入 `ids` 逐个执行 `neighbors.get(i,&mut self.ids)` 和一次 get_neighbors 计数；用 `retain` 同时过滤访问谓词和内部编号界，随后调用动态 `expand_beam` 得到 `processed`。只有 `[..processed]` 才干回调，余留条目不是成功结果。`ids` 被重复借用为临时复用；读取表与距离计算阶段不在回调里再操作该表。

### 六、查询的预处理不等于把全库距离预存起来

典型的全精度表示将查询存成 `Calf::Borrowed(query)`，有些配置也能使用拥有型查询；具体 `eval` 按查询和数据元素类型解释，按指标和表示形式选择展开内核。以 `packed.rs` 的通用内核为例，它持有 `reader`、`distance` 与预取器。它逐候选取可读的数据切片、评估距离、写入 `Neighbor`，并在接口所有权上只借不写 `self`，所以可以连续求多个点的距离。构造时算出的可能是可复用的指标上下文或距离查表，并非保证任何后端都要遍历一遍整个索引。

浮点、整型或量化数据的查询处理尺度也不同。通用 floating-point 包装里的 `Calf` 可在借用查询与拥有型查询中选一个；`DiskAccessor` 在借约构造阶段把查询转换并交给 `prepare_query` 准备 PQ 距离表。之后查某邻居的压缩距离是读表累加，而不是重新计算与全精度查询的欧氏距离。二次重排可以有另一条全精度比较器路径，不能用这条细节说所有搜索结果在展开期间都已经是最终重排精度。

### 七、预取与批处理可在同一接口下面做实

源码文档把 `expand_beam` 故意设为粗粒度操作，让后端实现有机会优化。内存全精度内核的 `evaluate` 先检查界再读点求距；批量接口则允许对整批邻点做独立预取。`packed.rs` 的包装器按 `tag_lookahead`、`data_lookahead` 向可读标记和数据发起预取，有可读项才加入输出；这不是替换距离语义，也不是要求上层提前访问未筛过的邻点。源码对于可读标记未命中时跳过、对越界给出错误的处理，是后端完成这一批工作必须维护的契约；细看内存批算子时，预取出错与谓词都没命中、数据正常但无可读项不能混作同一原因。

磁盘访问器的批边界还叠着预算。`DiskAccessor::expand_beam` 先取 `search_io_limit.saturating_sub(io_tracker.io_count())`，再令 `ids.take(io_limit)` 收集待加载编号；若已有 IO 超出预算，可被取次数是零。`ensure_loaded` 调底层载入、增加计数，并为每点准备全精度查询距离、关联数据和可选索引向量。接着访问器从当前各点读取邻接表，逐个清空临时编号集合、按谓词过滤，最后这一批送 `pq_distances`。因此一组加载可能只属于几个邻接表，却被数条邻接表共享，不把“一批邻点”等同于“每次都只为一个节点发起读盘”。`terminate_early` 则让上层在下一轮之前停止；展开过程中把预算调到零，不改变已经收下的那个批次。

### 八、FilteredAccessor 用同层外层组合，而不是在图算法里塞分支

图搜索内核传的是 `NotInMut` 的通用谓词，`eval_mut` 用 `HashSet::insert` 的不存在返回值筛选并记录。它的不可变 `eval` 查 `contains`，两者应一致；其他过滤路径可将一种谓词翻译成 `Accept`、`Reject` 决策。`FilteredAccessor` 是较新的过滤装配路径，它包住原访问器而使接受者成为 `HasId` 的有效元素包装，被拒绝的邻居仍能供后台导航。若把通用策略改适，需要区分“导航能否经过”与“最终可返回”，不能只在最后的回调过滤把所有未接受的图边删掉。

这层过滤器复用后端的展开与算距，访问集合却属于一次内核运行；请求接口过滤与否不能仅靠“搜索入口存在谓词字段”来推断。策略选择、过滤语义和实际存储运算在三个不同层满足各自约定。接受与拒绝的顺序或边重复由过滤器的状态规则保证；底层未被声明有序，不能把教学回放中可观察到的结果顺序当作所有实现固定输出。

### 九、错误与终止不是同一个成功信号

起点求距中的 `None` 被 `distances_to` 上升为错误；常规展开的不可读数据可以省略，未处理数量不是低置信度也不自动报错，但若后端丢掉原本应当合法提供的候选，会损害遍历质量。谓词返回 true 通常要给这个编号一个结果；已投递项没有被强制再次投递，某个被允许的候选可以在短暂存取异常等特殊状况下不回调。实现不应把它理解为“每个满足过滤的点必须保留原来顺序并恰好出现一次”。这里要记录的是可核实的返回规约与调用者必须维持的历史，不是把循环伪码中过滤与计数位置当作时序规范。

### 十、后处理仍要用这个访问器，但它读的不是刚才的展开缓冲

内存访问器的 `post_process_as` 可通过 `provider` 下推到具体类型来取得外部映射，把内部编号换成调用者理解的 `M`；这个转换在结果侧完成。若配置了后处理步骤，复用 `buffer` 处理候选再输出，所以开头“有无缩小的 buffer”的恢复确有必要。一致性方面，构造用一次查询，展开可能在不同时刻读取，接口没有承诺固定快照。后处理收到的访问器可以再次用到数据映射或求距能力，具体行为取决于策略；一般的内核只依赖其接口，不自行假定一个 `DiskAccessor` 背后有什么缓存。

<figure class="wiki-viz" data-viz="diskann-qaccessor-sequence" data-kind="sequence-diagram" data-title="内存访问器一次邻居展开：谓词筛选、批量算距和上层后处理回填"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-qaccessor-sequence.html" title="内存访问器一次邻居展开：谓词筛选、批量算距和上层后处理回填" loading="lazy" style="width:100%;min-height:645px;border:1px solid #d5e3e7;border-radius:8px"></iframe>></figure>

## 一次操作里数据怎么变

假设查询 q 的窗口里选出了编号 0 与 6 作为可展开点，历史目前有 0 和 6。调用 `expand_beam([0,6], pred, f)`。实现可自行决定迭代顺序，这里为手算假定传入序列先 0 后 6；源码并不保证任一后端都会按这个顺序展开。本段讲内存 `expand_beam`，并假定没有并发删除等干扰。

先取空编号临时表；第一次 `neighbors.get(0, &mut self.ids)` 清空并写入 0 的原始边，例如 [1,6,3]。来源表本身没有因拷贝而改变。谓词检查 1 尚未见过返回 true；遇到 6 已在历史则拒绝；3 未见过允许。这一轮批量列表是 [1,3]，不是原来整张表。下一批内部距离核按这些保留编号计算；若两处读取都成功，就得到给定查询到 1 与 3 的距离，例如 0.4 与 1.1，输出 buffer 有效区为 [(1,0.4),(3,1.1)]，`processed` 是 2。

上层回调依次收到这两个结果，在自己的局部 `neighbors` 中积累后插入优先队列。此时“进入窗口”不等同于“已经展开”；窗口访问旗标和历史集合是两个记录层。接着 `neighbors.get(6,&mut self.ids)` 清掉先前的 [1,3]，得到 6 的新邻点；不要把它们误认为 0 仍留下并复用。若 6 的邻接表计算后有上次计算时没出现的新候选，内部内核用同一查询计算它们，不会因调用多个表而把它们误算成“查询到 0”的距离。假设 6 返回 [[8,0.9]]，批处理缓冲的有效头部换为这一项，而此前窗口中的 2 和 5 仍由上层保存，不是内存访问器替它记住的候选。

起点求距走单点入口，邻居得距在图展开中走批量入口，两者收到的距离仍属于同一个查询。若下一步把这些返回编号加入共享 `visited`，归属的是上层依据候选消费情况更新的草稿，不是距离内核自己持有。假设磁盘预算在那个时刻只允许读取上述两张表之一，那么磁盘所得的这一批更少；预算不足时不能拿内存例子的全部候选充当必然结果。后处理收到队列迭代器与可写 `output`，例如默认 `Translate` 把内部号换成外部号，输出缓冲不可用时也可能提前停止。此时的临时缓冲是上层展开缓冲与结果数组，不是访问器先前保有的查询切片。源码全用循环迭代，上述三步列表只是逐项过程的简写，没有声称不会多次读表或计算。

## 关键取舍

分开策略、访问器与存储让算法可以对不同服务后端复用，不必让核心优先队列理解扇区格式。其代价是把更多前提交给 trait 契约：遍历顺序不固定、谓词可反复求值、不可用邻居可能省略、读表可在满足条件时被过滤。实现更容易优化成一批批读或 SIMD 求距，却也更难单凭图上的边得到每次距离调用的确切数量。访问器异步返回使句柄跨越等待；内存于是用动态内部接口减少大型搜索算法的泛型展开，表意清楚，代价是动态分发与类型边界的维护。

查询整个搜索生命期固定属于构造层，这能让一次查询只准备一次表并共享给多个邻居表；它不意味着一次访问器对全局索引都拥有一致版本。对于内存表示，特定点和历史会随查询推进、后端并发可能推进；对于磁盘缓存，访问器自己决定是否保留原始向量又增加内存成本。停止条件和预算也没有在策略层自动归一化，具体后端需自行把外部预算解释正确，核心只负责调度访问器。

## 边界与常见误解

- **访问器不是给后端传进来的全部过滤状态。** `visited` 属于搜索草稿，当前通过 `HybridPredicate`、例如 `NotInMut` 交给展开。过滤器能够记录，但不同实现的求值顺序和内部并行方式由规约释放；不保证“同一编号只检查一次”这类更强条件。
- **一次展开不等于一次往返，也不等于一张表。** `expand_beam` 可逐个邻接表计算并回调；预算会在进入时限制需要加载的编号。源码允许后端把优化留给实现，因此“接口接收一批候选就能预测只有一个读盘或一次函数跳转”会过度推断。
- **查询固定，不表示距离已对所有全库点预先算好。** 构造时可准备查询编码、距离表；待展开邻居的数据和最终精度依后端而定。重排使用的全精度距离是额外步骤，和展开阶段的代理距离需分别命名。
- **策略角色不能和插入剪枝边界当成一个访问器。** 剪枝有 `PruneAccessor`、其自有 `fill` 与不同元素距离接口；搜索 `expand_beam` 的本地缓冲区、查询和邻居读取规则不应直接写进“所有访问器”。跨后端能复用图算法，仍需满足各自关联类型与错误规范。

## 源码落点

- [SearchAccessor 契约及展开五件事](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/glue.rs#L112-L254)：起点一致性、展开参数与“无顺序保证”的明文说明。
- [SearchStrategy、谓词与后处理边界](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/glue.rs#L533-L679)：查询构造接口和 `NotInMut` 与候选流后处理。
- [NeighborAccessor 与内存策略装配](https://github.com/microsoft/DiskANN/blob/main/diskann/src/provider.rs#L344-L355)，[Provider、Strategy、SearchAccessor 的引用字段](https://github.com/microsoft/DiskANN/blob/main/diskann-inmem/src/provider/mod.rs#L406-L448)：底层取表和上层执行拆分。
- [内存展开流程](https://github.com/microsoft/DiskANN/blob/main/diskann-inmem/src/provider/mod.rs#L472-L520) 与 [动态接口边界](https://github.com/microsoft/DiskANN/blob/main/diskann-inmem/src/repr/mod.rs#L231-L268)：保留顺序不固定、异步包装与安全约束。
- [批读实现的单点距离和预取](https://github.com/microsoft/DiskANN/blob/main/diskann-inmem/src/repr/internal/packed.rs#L99-L195)，[磁盘访问器的预算与加载](https://github.com/microsoft/DiskANN/blob/main/diskann-disk/src/search/provider/disk_provider.rs#L762-L983)：对比两种存储下的执行成本来源。

## 参考

- [DiskANN 仓库](https://github.com/microsoft/DiskANN)、[内存访问器 API](https://docs.rs/diskann-inmem/latest/diskann_inmem/provider/struct.SearchAccessor.html) 与 [数据提供者 API](https://docs.rs/diskann/latest/diskann/provider/trait.DataProvider.html)：Rust workspace 的接口正文；本页不引用旧 C++ 版本。距离示例与边编号均为教学数值，非性能实验。

## 与主核 / AI 的关系

数据库存储接口若直接让执行器把页内偏移算清，就很难对待不同介质执行与请求局部预算。这里的分法是让匹配查询的访问器封装一次粗粒度操作，保留上层对遍历、过滤结果的决定权。AI 检索的内存页缓存、向量压缩与重排，分别对应多种查询计算方式；接口上的“固定查询”是这些实现可以摊正则化的前提，并不是自动保证加速。接入新后端至少应先验证一致性：同一带访问历史的展开能给出等价编号与距离，再谈预取、批量或缓存收益。对同一份数据用不同策略时，要把起点、过滤规则和输出阶段一并记录，算法结果差异不能只归因于某个抽象层。
