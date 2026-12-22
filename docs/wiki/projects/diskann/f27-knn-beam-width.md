---
project: diskann
feature: knn-beam-width-expansion
title: 搜索束宽：同一轮多个前沿、后端并行与存储无关的代价边界
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/search/knn_search.rs
    symbols: [Knn, KnnSearchError, BeamWidthZero, beam_width, l_value, Search]
  - path: diskann/src/graph/index.rs
    symbols: [DiskANNIndex, search_internal, search_scratch, SearchStats]
  - path: diskann/src/graph/search/scratch.rs
    symbols: [SearchScratch, beam_nodes, PriorityQueueConfiguration, clear]
  - path: diskann/src/graph/glue.rs
    symbols: [SearchAccessor, expand_beam, NotInMut]
  - path: diskann-inmem/src/provider/mod.rs
    symbols: [SearchAccessor, expand_beam, distances_to]
  - path: diskann/src/graph/test/cases/grid_search.rs
    symbols: [BEAM_WIDTHS, Knn]
---

# 搜索束宽：同一轮多个前沿、后端并行与存储无关的代价边界

## 先讲个场景

上一篇 `Knn` 的 `l_value` 决定搜索窗口留住多少候选，而 `beam_width` 决定一次给图访问器送多少条前沿。假如 L 里有多个尚待展开的点，开发者可以把 `beam_width` 从 1 调到 4，让这一个展开包有一次处理多项的机会。对真实后端，这可能比一件一件取得邻接表、再等待距离回调更快；但把数字从 1 改成 4 不是“启动四个线程”的开关。

阅读这一页先抓住三层责任：`search_internal` 负责切出多项前沿，并在一批返回后统一结算邻居；`SearchAccessor::expand_beam` 规定如何访问和求距；内存 provider 的 `SearchAccessor` 用同步循环实现，再通过 `std::future::ready` 包装成异步方法。所以“调用关系异步”与“这一批已经并行执行”不是一回事。下面的数值时间表和曲线都明确作简化，不能当作真实后端的延迟承诺。

<figure class="wiki-viz" data-viz="diskann-beam-width-gantt" data-kind="timeline-gantt" data-title="同一批前沿输入：教学时间表对比单路与四路后端调度"></figure>

## 一句话职责

把多方前沿交给一个粗粒度的批量接口，给后端同时铺开读取与求距的机会，同时把批间窗口选择和图状态回填留在搜索核心。并行可能降低时间，只是在这类接口的某项实现支持时；目录算法本身不保证这条路径是物理并行的。

## 机制是什么

`Knn` 的 `beam_width().get()` 经 `search_internal` 的 `beam_width` 参数传入，默认 1。一轮先清空本轮的局部 `beam_nodes`，再循环调用 `closest_notvisited`，最多提到配置宽度，或队列里没有未访问候选时停止选取。把集合交给 `expand_beam` 后，本轮结束前不能回填新的 best，因此在一个批次开始时最多只有该批额度的若干编号。图中批内选择不额外判断“是否是刚刚选中的同批节点”，但这不是发现新点的语义：那些编号尚未作为展开结果从图访问器出来。

`l_value` 与 `beam_width` 是两个独立参数。宽度管活跃批次有多大的输入，L 约束草稿中普通固定队列的人可保留宽度；比如 L=2 却要求 width=100，队列能选出的未访问会员仍有限，不是超预算后能补满。源码没有要求 L 与宽度成倍数，也没有把 F=16 当作结果条目数。当前例子按普通 `Knn` 说明；范围检索和过滤检索另有自己的前沿和访问约定。

## 数据结构长什么样

`beam_nodes: Vec<I>` 在源草稿的字段旁明确说明，它暂存该 hop 中要展开的编号，不是独立的图节点副本。处理一批前先调用 `scratch.beam_nodes.clear()` 清空上一批的本地列表，再把新选出的编号推入。该宽度参数不决定 `visited` 的大小，后者是内部编号的集合。邻居是 `neighbors: Vec<Neighbor<...>>`，每项带距离；一次返回时如果有多个来自同一邻居，由访问器约束去重，所有新候选再送往同一队列。索引还借 `search_scratch` 准备这次搜索使用的草稿，若从独立调用进入，不能假定上次同宽查询的窗口内容会留下。

<figure class="wiki-viz" data-viz="diskann-beam-width-collections" data-kind="collection-state" data-title="同一搜索草稿的三个集合：可见候选、当批前沿与访问历史互不相同"></figure>

## 怎么实现的

### 一、参数以 None 表示没指定，而不是关闭搜索

`Knn::new` 对 `Some(0)` 报 `BeamWidthZero`，对 `None` 采用常数一；`l_value` 另通过 `LZero` 保护。`Knn::new_default` 只是前者的默认宽度封装。公开的 `beam_width()` 返回非零值，`search` 再把这个值以 `Some` 传给内部的循环。这样公共构造入口不会把零或隐藏的任意选择变成“自动最优”的设置。

### 二、外层索引先敲定一个批次

内部循环在起点的首次比较完成、且 `has_notvisited_node` 成立时，才进入批处理；继续条件还要求访问器的 `terminate_early` 返回假。它先清掉旧的前沿列表，再反复选 `closest_notvisited`。这里的排序是队列选择，不是依赖后端调用次序的生成；选中的编号登记到 `search_record`，随后推入本批。当 `closest_notvisited` 已经返回空值时，内层选择循环结束，但展开仍可继续；所以前沿并不保证填满请求宽度，比如 L=1 时首轮前沿也只能有起点。

### 三、多路访问被合成一次异步接口调用

真正的数据处理通过 `accessor.expand_beam`：输入来自 `beam_nodes.iter().copied()`，谓词是 `glue::NotInMut`，调用把它接到 `scratch.visited`。回调向循环外创建的邻居向量追加 `Neighbor::new`。通用的异步接口没有固定线程数或调度方式，访问器可自行组织同一批内的取值与计算，结果经这个回调暂存。批内多项前沿能否并行由具体访问器把握，搜索层只管提交批次。

### 四、把队列回填写在展开后面

在 `expand_beam` 返回前，新邻居只是保存在暂存数组中。返回后 `neighbors.iter().for_each` 把它们插入 `best`，再累加邻居条目数到 `cmps`、累加本批前沿数到 `hops`。这条顺序使它们不会在批尚未回收时影响本批选择。选择与展开之间留出的接口让索引集中结算所有邻居；批间依赖仍然存在，一轮后必须等下一次 `while` 的条件才能重启。这里增加的是前沿和暂存条目数，不能根据 `hops` 直接推断物理经过了同样多的时间段。

### 五、抽象出了一条值得特化的粗粒度内核

`SearchAccessor::expand_beam` 在文档里说明它刻意定义为粗粒度接口，以便后端有单独的优化空间。它的契约并不保证所有找到的邻居必被回调，也不保证邻居和前沿的遍历顺序。实现可以跳过无法处理或过期的条目，但不能违背谓词与回调合作的约束；调用方需在自己的调用中避免重复。这条抽象因此并不等于 Rust 语法级别的 CPU 并行承诺。

### 六、内存后端的 `expand_beam` 是可确认的串行内核

`diskann-inmem/src/provider/mod.rs` 中的 `SearchAccessor::expand_beam` 遍历 `ids`。每个编号先由 `neighbors.get` 取出邻接表，再由 `IdLimit::is_in_bounds` 与过滤器筛选。它断言缓冲长度足够，调用专门化的 `expand_beam` 内核处理该邻接表的编号，并按返回的 `processed` 长度逐个发送回调。它不在这个位置逐前沿派生线程；`ready` 只是让调用方等待时得到一个已经准备好的结果。

### 七、内存内核留给 SIMD 与预取的空间

内部 `ExpandBeam` trait 的动态分派使后端能针对距离和维度特化，而不让整个图循环被各类类型重复单态化。这个接口的 `id_limit` 与数组长度是安全前提，注释要求受信编号在范围内，缓冲足以装入列表。入侵式表示中的实现甚至先预取若干节点，再按列表逐项求距、写入邻居数组。这里可以降低读取或距离内核时间，但它不是自动把节点读取拆成并行任务。

<figure class="wiki-viz" data-viz="diskann-beam-width-model-curves" data-kind="curve-plot" data-title="理想批代价模型：束宽减少串行批数，总计算保持的单位并不因并行消失"></figure>

### 八、批次所需暂存由模型与代码共同约束

在理想模型中，每项前沿贡献固定数量的邻居，那么总邻居数相同，增大束宽主要让同样多的条目挤进更少的批。每批回调的局部缓冲要装下本轮返回的邻居，扩展前需要足够大的暂存；源码对普通内核的邻居向量用索引最大度加松弛量来预留。这个预留和队列容量是不同资源，宽束不意味着草稿固定窗口自动变大。标签过滤或某些表示也可能跳过条目，不能仅以宽度乘度数来计算实际返回量。`SearchOutputBuffer` 还另有单独的交付上限，不宜以它反推临时邻域缓冲的大小。

### 九、前沿回填的结论与边缘记录

一次多路批最终仍通过同一个 best；而 `visited` 记过起点和某些新邻居，没有把选中的前沿提前变成已展开。一个前沿的回边指回同批别的编号时，访问器过滤与一次批内的唯一性约束仍决定哪个真实邻居会回填。即使所有前沿都进了 best，新后继也可能在 L 更小时挤掉尚未取得出边的候选。沿着图查找的记录钩子与最终交付行的条数之间仍可有两道筛选，所以调用方应分别保留图的证据和结果的证据。

## 一次操作里数据怎么变

设 L=10，普通查询的 best 里有两个未访问的编号 A@4、B@6，已访问的 P@1 在更前位置。宽度设为 2 时，前一段只挑 A、B；P 虽近却不能进前沿。展开 A 可能给 B 的后继，这属于访问器实际返回的结果，代码没有在输入选取时假设 A 和 B 在图里不互为邻点。假设本批首次返回 C@5、D@8，随后回调也报告已访问的 P，那 `NotInMut` 不让 P 再入队；对 C、D 的插入发生在返回之后。若队列饱和，则新项可以淘汰旧项，具体条目去向看比较值。窗口外没入队还不等于不在 `visited`，因为过滤和搜索历史与容量淘汰的时间点不同。

批量完成时，局部 `neighbors` 才被逐个送到 `best`；计数增加这个集合的长度。`beam_nodes` 保留本批编号供字面查看，在下轮开头被清空，不随结果输出。多路并不表示每次选中后马上修改窗口，也不是只看批中第一个最优候选；整个展开仍提供 A 和 B 两个来源的候选。

## 关键取舍

- **并行度的选择是后端的选择。** 通用索引并没有为此起线程或固定调度器；接入的访问器怎么实现，决定能否真正重叠等待。若你是自写访问器，需要按契约检查除已访问过滤与去重之外，输出和计数的语义一致。
- **召回与时间不能由两个数字直接决定。** 更宽的前沿可能给更有希望的求距批次，或者让更多的节点提前暴露；大 L 则留有更宽的常驻窗口。不存在固定公式能从两个整数算出某后端的召回率或延迟。记录查得邻居数、实际批数以及配置，才有依据解释变化。
- **切批的等待与局部存储存在牺牲。** 一批未返回前不重排候选，可能留下批间屏障；为了原批配额还要暂存前沿和回调缓冲。更瘦的访存未必让总工作下降，只可能摊薄关键路径，图与队列仍须要相同的正确性约束。

## 边界与常见误解

- **宽束不是更宽的关键搜索路径。** 如果只调 `beam_width`，L 仍约束普通搜索的窗口。一个节点的邻居被收了却因窗口尾项离开，就未必再有未来扩展；把 `l_value` 与宽度都放大，所看的不只是同一类代价。
- **并行不是说整个系统一次完成。** 该循环必须等当批展开返回后才结算，后继批次还取决于回填后的候选。并行提高的是批内机会；本页的时间表列出只是理想上界，别把示意图的格数当成某个磁盘或内存访问器确定的耗时。
- **向量化、预取与并发不互相替代。** 内存访问器的 SIMD 内核、预取和其顺序执行路径各有对应代码。即使函数返回 `SendFuture`，也不等于它把多处读取任务都放到不同线程；若后端另有专门并发，需要从它的实现仔细判断。

## 源码落点

- [搜索参数与调用入口](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/knn_search.rs#L65-L193)：`Knn` 的宽度验证与首次调用，联系下文内部循环理解。上方索引链接给出 `search_internal` 的 `while`、选择循环、展开与统一入队，决定本机制的本质。
- [磁盘无关的访问协议](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/glue.rs#L138-L219)：`SearchAccessor::expand_beam` 的细粒度注释说明批处理、回调与可重复约束。
- [内存访问器实现](https://github.com/microsoft/DiskANN/blob/main/diskann-inmem/src/provider/mod.rs#L472-L520)：从取出邻接表到专门化内核再到反馈邻域，可以核验本地循环；实现位置不是本文教学调度的保证。
- [数组内联的预取内核](https://github.com/microsoft/DiskANN/blob/main/diskann-inmem/src/repr/internal/intrusive.rs#L116-L171)：`ExpandBeam::expand_beam` 的候选缓冲写入方式，与选择参量数量级不同。

## 参考

- [DiskANN 工作区](https://github.com/microsoft/DiskANN)：前述 Rust crate、`diskann-inmem` 和内存搜索实现。
- [Knn API](https://docs.rs/diskann/latest/diskann/graph/search/struct.Knn.html)：可用来核对默认束宽与构造错误。源码的 `diskann/src/graph/test/cases/grid_search.rs` 里还有参数化 `BEAM_WIDTHS` 用例，但本页不把测试输出种成预期性能。

## 与主核 / AI 的关系

对一个记忆检索服务，宽度提供访问器的批量工作入口，与数据库线程数、IO 并发和列表大小要分开评估。候选召回决定该系统是否把要做的工作排在正确的路径上，物理后端决定它是否能重叠花费的时间。接入新的存储后端时，先确认是否能复现 `SearchAccessor` 的语义，再做某项批量内核的实测；不要假定异步签名本身已经提供了并行。若迁移到不同的存储，需要重新测延迟，不应该从入库过滤的收益估出检索线程扩展的收益。
