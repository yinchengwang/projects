---
project: diskann
feature: search-record-and-stats
title: 搜索记录与统计：前沿出队钩子与累计计数是两条观察通道
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/search/record.rs
    symbols: [SearchRecord, record, NoopSearchRecord, VisitedSearchRecord, RecallSearchRecord, push, ids]
  - path: diskann/src/graph/search/knn_search.rs
    symbols: [Knn, RecordedKnn, search_internal, search_scratch, post_process, finish]
  - path: diskann/src/graph/index.rs
    symbols: [SearchStats, search_internal, InternalSearchStats, SearchScratch, closest_notvisited, expand_beam, start_point_distances, robust_prune_with]
  - path: diskann/src/graph/search/inline_filter_search.rs
    symbols: [inline_filter_search_internal, matched_results, NoopSearchRecord]
  - path: diskann/src/graph/search/multihop_filter_search.rs
    symbols: [multihop_search_internal, rejected_start_points]
  - path: diskann/src/graph/glue.rs
    symbols: [SearchAccessor, expand_beam]
  - path: diskann/src/flat/index.rs
    symbols: [SearchStats, knn_search]
  - path: diskann-benchmark/src/disk_index/search.rs
    symbols: [DiskSearchStats]
---

# 搜索记录与统计：前沿出队钩子与累计计数是两条观察通道

## 先讲个场景

一次向量查询找到了近邻，但工程师还想回答两个不同的问题：搜索把哪些节点当成了前沿，以及为了到达那里做了多少距离计算。前者像访问日志，可以逐条交给宿主程序；后者像本次调用的账单，随结果一起返回。`SearchRecord` 与 `SearchStats` 分别服务这两个问题。前台只想拿到近邻的调度，和后台希望逐次核对路径的排查者，经常面对同一份索引副本，却发现记录器比重新搜一遍还要占内存。下面用一条带两个前沿的小路径说明，后端的距离回调数、前沿出队数与最终返回条数怎样分别变化。示意数字只解释计数点，不是典型延迟或实测结果；只有先分清谁在何时记账，才能决定把观测成本放在调用方、还是反复复用的查询服务之外。

<figure class="wiki-viz" data-viz="diskann-record-sequence" data-kind="sequence-diagram" data-title="搜索的调用顺序：注入记录器之后，每次前沿出队才回调一次"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-record-sequence.html" title="搜索的调用顺序：注入记录器之后，每次前沿出队才回调一次" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`SearchRecord` 是泛型搜索内核向调用方交出前沿访问事件的观测点；`SearchStats` 是搜索执行后携带距离回调、前沿处理以及输出条数的值对象。记录器观察当下，统计汇总过去，两者都不决定下一条边该不该走。

## 机制是什么

`search_internal` 每轮从 `scratch.best` 里取出最近未访问的节点，填进束。节点刚出队时，在 `record(closest_node, scratch.hops, scratch.cmps)` 处调用记录器，然后才把它加入束、展开邻居。因此这次回调上的两个计数是取前沿时的累计快照，不是这一轮结束后的值，更不是最终总数。起点通过 `start_point_distances` 直接进优先队列和已访问集合，通常不产生记录回调；普通出队也不触发起点那一段。

统计跟随暂存区走。`scratch.cmps` 在每次距离回调时累加；`scratch.hops` 在展开结束、按 `beam_nodes.len()` 增加。一般 KNN 路径里，取 m 个前沿并收到 n 个新邻居回调，是 m 个出队事件与 n 次距离计数并行，不是 m 次访问只算 n 次比较后一一配对。实时搜索另计多少条结果填进输出缓冲；`InternalSearchStats::finish(result_count)` 把内核暂存区值和后处理值合成 `SearchStats`。其中布尔量标记范围搜索进入第二轮，不是第四个计数器，也不是命中延迟分析器。不要把它与扁平搜索的 `SearchStats` 混为同一个类型：后者有 `cmps` 和 `result_count`，没有这页的图搜索结构。

<figure class="wiki-viz" data-viz="diskann-record-counter-layout" data-kind="struct-layout" data-title="SearchStats：计数与检索交付项分开快照"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-record-counter-layout.html" title="SearchStats：计数与检索交付项分开快照" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`SearchStats` 是 `Debug, Clone, Copy` 的值对象，字段为 `cmps: u32`、`hops: u32`、`result_count: u32`、`range_search_second_round: bool`。`InternalSearchStats` 少了交付条数，多了前两个计数和第二轮标志，由 `finish` 组合。计数定义在持久化结构之外：这里没有逐查询写入文件，也没有在此结构内放起止时刻、线程号或共享锁。

`SearchRecord<T>` 要求 `Send + Sync + 'static` 且 `T: Eq`；`record` 默认实现为空，并接收已复制的前沿及其两个 u32 累计值。`NoopSearchRecord` 是空单元结构，测试断言它不携带负载。`VisitedSearchRecord<T>` 的公开 `visited: Vec<Neighbor<T>>` 保存副本而非原图边；构造时可选容量，`ids()` 投影出 id。它不记录 hops、cmps。`RecallSearchRecord<T>` 另存 groundtruth、running_recall，以及公开的 `hops`、`recall` 两个向量，每次回调按 `contains` 命中情况增加累计召回数。两者都是工具，不是每个搜索自动启用的透明埋点。

`SearchScratch` 持有导航队列、完成比较后的已见集合、可复用的束和局部计数。分析时要把“邻接表里有边”与“后端实际回调新邻居”分开：前者是静态图容量，后者才是这一次会计入 cmps 的集合。队列里的位置、集合里的 id 和记录器留下的历史副本各承担不同职责，也不共享一次搜索后的释放期限。

`DiskSearchStats` 位于基准层，是另一个带时间结果的展示对象，不能从它的字段回推内核每次回调的语义。它说明基准层可以做统一展示，但这不等于每一次内部存储读取、邻居整形和前端处理都会单独成为 GraphHeader 之外的持久化指标。跨层对照时，应分别查看对象拥有者、建立时点和读取方式，不给同名的 `cmps` 默认套上相同的汇总公式。

也不能把工作集当成记录的存储容器：工作集按算法需要较小范围持有向量，衰减或回收取决于它的借用期限；带路径的 `Vec<Neighbor<T>>` 则随观察器生命周期保存每个已报告前沿的副本。两者同时存在时，只有后者适合统计出现过哪些出队项，只有前者说明本轮可以直接取到哪些向量。对用户交付的 Top-k 另由输出缓冲负责；它甚至可能采用平行结果列，这在形式上也不是一个节点加一个观测信息的统一记录格式。因此与性能或召回相关的数据结构要按借用、复制、落盘三种流向分开看，尤其不能将某次查询暂存的长度当作长期保留能力。

<figure class="wiki-viz" data-viz="diskann-record-trace" data-kind="trace-path" data-title="前沿出队与邻居求距：两个不同的计数口径"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-record-trace.html" title="前沿出队与邻居求距：两个不同的计数口径" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 入口决定注入哪一个记录器

普通 `Knn::search` 从调用方的 l_value、beam_width 构造暂存区，再把 `&mut NoopSearchRecord::new()` 传给 `search_internal`。`RecordedKnn<'r, SR>` 包住 `inner: Knn` 和 `recorder: &'r mut SR`，`RecordedKnn::new` 只装配二者。它同样解析搜索访问器、借用暂存区、等待内部搜索及后处理，却将调用者的 recorder 传入。不是给 `DiskANNIndex` 装一个长期属性，也不是一个默认全局日志开关。

### 泛型回调让分发留在内核

内部搜索以 `SR: SearchRecord<DP::InternalId> + ?Sized` 为参数，record 在一次前沿取出后调用。传空结构实例时，调用可由编译器内联为空；传自己的记录器时，业务可在每次回调里取样或累计，而无需修改搜索的收敛条件。`RecordedKnn` 通过可变引用借用外部观测对象，持有期与本次调用一致，记录器不必刻意创建新内存结构。这里所说默认关闭的代价是“没有记录动作”，并不能保证宿主驱动的所有算子或读取加比较耗时都不会随记录器类型与开发生成方式变化。

### 前沿出队时机早于展开

主循环先清空 `beam_nodes`，再填入直到 beam_width。每个 `closest_notvisited` 从优先队列取出最近的未访问节点，`record` 拿着当前 hops、cmps 立刻回调，之后才把 id 放入本束。一轮填充完才开始 `expand_beam`。最后没有更多前沿时，不再调用记录和展开。因此图里记到的节点是实际选择过的前沿集合；内部搜索收缩到零项后，旧邻居或此前从未出队的残余候选不应被误当作一次实际出队。

### 已见过滤和计数来自后端

后端展开要在前束的邻域里过滤已经见过的点，再对新候选计算与查询的距离并回调。`SearchAccessor::expand_beam` 的契约没有承诺固定遍历顺序，也没有要求把所有发现的项都处理完；猜测“一跳必记邻接表所有边”是错的。内核把实际收到的 `neighbors.len()` 计入 cmps，不复算邻接表最大度。后端批量优化可以重用一次请求或 SIMD 计算，但 SearchStats 记录的仍是进入这段计数路径的回调数量，不宣称是 CPU 指令数或延迟。

### 起点的距离先独立结算

若本地 `scratch.visited` 为空，搜索调用 `start_point_distances`：每个结果插入已见集合和 `scratch.best`，同闭包内把 `scratch.cmps` 加一。未初始化的暂存区，起点这一步并不调用搜索记录器。后续展开的单个前沿可能发现若干邻居，于是第一轮记出队时更接近“只有一个起点距离”，展开积累后才出现大得多的距离量。多轮里的值单调累积，但记录条数与 hops 不一定每条一加；若无需等到下一页，仍要让搜索自然达到退出条件。

### hops 累计的是展开的前沿

展开接收整束，然后邻居计数进入 cmps，`scratch.hops += scratch.beam_nodes.len() as u32`。一次里面取出多个节点共享循环轮次时，hops 把它们分别算进去而不是加一。hops 不是 BFS 深度，也不等同于记录器回调次数。在普通确定路径里二者相关，但多起点、束宽和未来扩展会影响两者，应从返回值读本次计数而非用某个常量公式替代。

### result_count 在处理器之后才知道

`Knn` 等常规入口先运行内核，`processor.post_process` 消费队列迭代器并写输出缓冲，拿到实际返回的计数，再调用 `finish`。`result_count` 在这里是后处理写入条的现值，不是窗口容量，更不是所有较近者已经齐全的证明。后处理可丢弃未知 id、截短或改变输出项数，所以不能从 `SearchStats` 反推出“窗口内一定有这么多可用邻居”。

### RecordedKnn 只给内置贪心路径提供包壳

`RecordedKnn` 的 `Search` 实现在 `knn_search.rs` 里。内联过滤和多跳内核虽然已经形参化并调用 `search_record.record`，它们各自公开的 `Search` 实现当前传 `NoopSearchRecord`。看到 `pub(crate)` 的内核参数，不应就声称这些外部算法都提供了同名公开的可记录包装。想扩展写自己的实验路径时应把它们放进相应内核或其显式封装；它们与普通 `Knn` 的记录能力不能简单等同于“所有图检索都开放”。

### 专用状态机有自己的统计口径

内联过滤的 `matched_results` 收集导航中接受筛选的项，比较计数由一轮接收的邻居累计，前沿计数仍按本束计；post_process 只取前 L 个接受项，最终返回数仍由输出缓冲决定。多跳过滤在额外二跳阶段加比较与该阶段候选展开的计数，多出的计数未必都对应普通一跳记录事件。调用方查看不同搜索类型时，该比较作跨策略读法必须明确：共享字段名不代表每轮前沿与邻居计数的公式完全相同。

### 建图可以复用同一个记录器

`robust_prune_with` 用 `VisitedSearchRecord` 收集剪枝候选并喂给遮挡过程。这是记录的第二种用途：不是打印轨迹，而是使搜索结果和额外候选一起交由 `PruneAccessor::fill`。这里的 `record.push` 与调研查询的 `RecordedKnn` 不是同一调用路径。若在剪枝阶段流式观察，不要把 candidate 换成最终邻接边的数量；集合到 `max_occlusion_size` 的限制为止，并非每次插入都保留全量已见节点。

### 比较器读的是距离，不读统计表

优先队列用 `Neighbor` 的距离决定谁最近；计数只是 `u32` 累加。`cmps > hops` 只能提示跨过“多少前沿”之外还有多个待算距离的邻居，它并非严谨的性能证明。相同跳数，在不同后端上可能有不同批处理量；相同比较数，也可能因为已有过滤、数据分布、距离计算宽度和缓存状况不同而有不同耗时。要以本实现验证瓶颈，最好将查询、后端、窗口和统计同步记录，不要仅凭一次小窗口数值认定硬件瓶颈。

### 读值时保留三条独立轴

要观察路径，用 `RecordedKnn::new(inner, &mut recorder)` 并读 `VisitedSearchRecord.visited`；要重放某次前沿，以它的 `Neighbor` 和 id 为主，它保存的不是经过边指针。要读账单，用返回的 `SearchStats` 中 cmps 与 hops；要核对交付，还要检查结果缓冲中的实际条目。不要通过重算 hops 来获取路径长度，也别用结果个数减少就说发生了剪枝或筛选。工具提供的 `RecallSearchRecord` 侧重运行中召回曲线，同样无法替你补足后端未报告的调用开销。

## 一次操作里数据怎么变

开始查询时，暂存区已借出；若它是上一次调用复用的，要关注 `search_scratch` 返回时的清理语义，不能把上一查询的 visited 当本查询计数。普通入口给访问器接入查询；搜索初始化点通常走起点距离闭包，向 visited 和 best 插入，cmps 加一。此时记录器不参与。记录来源只包括实际交给内核的策略和后端结果，没有读取内存地图时每次偏移算术的独立计数。

一次束展开：`closest_notvisited` 取出前沿，nearest 的 id 先经 `record`，再经 `beam_nodes.push`。访问器在束的邻域里回调合格的新候选；每个候选对应一次 cmps 增加，并先把结果存到 neighbors。展开返回后，它们统一插回 `best`；本轮新前沿数加到 hops。下一轮从优先队列重新取最小的未访问项。循环可以因为无未访问节点或访问器的 `terminate_early` 停止，剩余窗口容量不会自动记作出队，更不会记为返回项。

调用结束以后，记录器和累计值各自提供证据，不是同一个对象的两份副本。如果中间需要释放暂存区，已经交回的结果不因暂存区清空而改变；同理，把记录器中的节点重新拼成图也不保证能复原后面的每一步选择。已有输出解析错误时应对照后端返回、记录转发的原值以及处理器的筛选决策。不要让单个斜杠或未查看的实现对话掩盖真正重要的时间顺序：先出队，随后记录一次，再展开并计算，最后依赖具体查询的处理流程统计究竟交出了什么。`finish` 复制另两项与第二轮标志，交出不可变阅读的值即可；SearchStats 不持有访问器，不延长任何后端借用，也不把记录流保留到函数外。若调用者将返回值和同一个 recorder 的一整段栈放在一起分析，便能用结果检查此次观测；其他调用中的纪录不能混为这一份账单。

## 关键取舍

可空记录器优先把观测留在边界。图搜索的核心迭代只保留一个泛型回调点，不引入消息队列、格式化日志与上锁的输出流。普通查询在静态分派下默认无操作，想看到逐前沿就显式加包装；代价是记录器类型改变调用点，也不能在同一次普通 `Knn` 返回中顺便把手持 recorder 交回来。

统计跟随暂存区累积，避免每找到一条边都分配结果向量。好处是 id、距离、束和累计计数都在本次搜索的局部状态里；代价是调用者必须理解“累计字段”“本次回调的副本”和“结束后的快照”分别为三个阶段。若服务要多维度汇总，应在外面按接口组织自己的指标，不应假设这个值对象已实现全局聚合。

记录线程安全约束而未承诺内核加锁。`SearchRecord` 的 trait 要求便于组合和跨线程传递，内核实际通过可变借用调用 `record`。观测器内部若触及共享结构，读者自己负责合理的并发协调；不要仅看到 trait 上 `Send + Sync` 就判断同一 recorder 实例可由多个查询并发写。每查询拥有独立暂存区与记录器，聚合另设位置，是较清晰的职责划分。

## 边界与常见误解

- **不是逐邻居回调。** 常规内核的 `record` 对前沿出队调用，展开回调负责新邻居；只有选为前沿的节点才进入这条记录事件流。`VisitedSearchRecord` 保存的也不是整张图全部访问清单。
- **不是默认打开或全算法公开。** 默认 `NoopSearchRecord` 的 `record` 为空；目前公开可插入的 `RecordedKnn` 包装绑定 KNN 的搜索内核，专用过滤实现说明它们把内部形参接好，却没有在各自外部实现中暴露同样入口。
- **计数是调用点口径，不是指令级剖析。** `cmps` 随距离回调增加，由批次数、过滤后实际返回项和起点决定；不是必然的 `hops × degree`。`hops` 是前沿处理量，不能等价为树高、层数或唯一节点数。
- **不是所有路径都恰好一种计数。** 多跳的一跳、二跳分别有单独的计数增点，成绩字段仍取同一 `SearchStats` 外壳。跨策略指标应附策略名，不能看到字段同名就假定含义绝对一致。
- **`result_count` 不是 K。** 它采样自后处理写入值，可少于请求，也可由自定义处理器决定；`closest_notvisited` 弹出剩余项更不代表已经交付。
- **记录示意的下一次坐标不能凭空推算。** 一个回调的 hops、cmps 是该前沿取出时的快照，比较值尚未加本轮邻居。对记录点作曲线时需记住批次数和剩余邻居数，否则容易把两回合间的累积增量和单次瓶颈混成一件事。

## 源码落点

| 源码位置 | 符号 | 阅读方法 |
|---|---|---|
| `diskann/src/graph/search/record.rs` | `SearchRecord`、`NoopSearchRecord`、`VisitedSearchRecord`、`RecallSearchRecord` | 看默认空实现、内置收集器以及各自采样的字段 |
| `diskann/src/graph/search/knn_search.rs` | `Knn`、`RecordedKnn` | 对照普通查询与包装查询的 recorder 实参 |
| `diskann/src/graph/index.rs` | `search_internal`、`SearchStats`、`InternalSearchStats` | 沿起点、出队、展开的计数点读，再看 `finish` |
| `diskann/src/graph/glue.rs` | `SearchAccessor::expand_beam` | 后端回调契约与未保证遍历顺序的边界 |
| `diskann/src/graph/search/inline_filter_search.rs` | `inline_filter_search_internal` | 过滤匹配集合、采样与比较的分支不是普通 KNN 的记录样本 |
| `diskann/src/graph/search/multihop_filter_search.rs` | `multihop_search_internal` | 一跳与二跳各自增加距离计算及前沿处理量 |
| `diskann-benchmark/src/disk_index/search.rs` | `DiskSearchStats` | 基准显示的延迟与计数来源不同，不要把基准结果字段直接当内核字段 |

## 参考

- [微软 DiskANN 仓库](https://github.com/microsoft/DiskANN)：Rust workspace 当前实现的来源；阅读记录与统计时以仓库代码为准。
- [DiskANN 项目与论文总览](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)：图检索的性能度量背景。
- [DiskANN 原始论文](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)：检索阶段每次距离计算均有成本，解释为什么值得记录查询级计数。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）做查询执行观测时，也会把候选数、过滤后的结果数与页的访问量分开；本页的教训是，字段名称相似不等于统计口径相同。给 AI 检索做审计时，可以把一次问题拆成查询级账单与轨迹事件：账单回答这次工作多大，轨迹回答哪些节点确实影响过路径。若把两者都写进不可变的 Trace，评测时便可定位是窗口过小、路径走偏，还是后端多算了。反过来，不要在在线热路径默认开启每跳日志；将其作为显式诊断或建图内部候选收集使用，与正常查询分开，能保留一个简单可预测的内核。
