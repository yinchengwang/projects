---
project: diskann
feature: multihop-filter-search
title: 多跳过滤搜索：穿过不匹配点一步够到匹配邻居
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/search/multihop_filter_search.rs
    symbols: [MultihopFilterSearch, multihop_search_internal, rejected_start_points, one_hop_neighbors, candidates_two_hop_expansion, two_hop_neighbors, expand_beam_filtered, expand_beam_accept_only, terminate_early, SearchStats]
  - path: diskann/src/graph/glue.rs
    symbols: [FilteredAccessor, Decision, Accept, Reject, expand_beam_accept_only, Predicate, PredicateMut, HybridPredicate, NotInMut]
  - path: diskann/src/graph/ext/labeled.rs
    symbols: [QueryLabelProvider, Filtered, FilteredAccessor, EvalFiltered, decide]
  - path: diskann/src/graph/search/scratch.rs
    symbols: [SearchScratch, best, visited, beam_nodes, hops, cmps]
  - path: diskann/src/neighbor/queue.rs
    symbols: [NeighborPriorityQueue, insert, closest_notvisited, has_notvisited_node, search_l]
  - path: diskann-inmem/src/provider/mod.rs
    symbols: [Filtered, multihop_filtered]
  - path: diskann/src/graph/test/cases/multihop.rs
    symbols: [EvenFilter, RejectAll, AcceptAll, reject_triggers_two_hop_expansion, reject_all_yields_nothing]
---

# 多跳过滤搜索：穿过不匹配点一步够到匹配邻居

## 先讲个场景

图上的近邻大多来自同一片区域。用户加上强条件“只看某个组织发布的技术报告”，而真正匹配的点只占全库千分之几，且离查询最近的那些点里一条都不满足。普通后置过滤会把它们全筛掉，结果空空如也；纯内联搜索虽然允许不匹配点留在导航前沿里继续带路，但每走一步都要算一个邻居的距离，才能知道它会不会成为下一步的前沿。`MultihopFilterSearch` 换了一个思路：先对邻居做廉价的资格判定，若邻居不匹配但可能通向匹配点，直接读取它的邻接表，只给其中匹配的再算距离。这样一次推广可以跨过曾被拒绝的点，而不是让它们逐层占满窗口。

下文用教学图解释这一过程：节点旁标注谓词结果，距离数值只为演示。要提醒的是，本节标题里的“多跳”对应实现中的两跳展开：光束取出的前沿节点经 `expand_beam_filtered` 得到一跳邻居；对其中被拒的一跳邻居再调 `expand_beam_accept_only` 得到二跳邻居。它并不是可以任意设定跳数上限的路径搜索。

<figure class="wiki-viz" data-viz="diskann-multi-route" data-kind="trace-path" data-title="一跳不匹配、二跳命中的教学图：前沿 S 的邻居被拒后，只读取它的邻接表并接纳其中的匹配点"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-multi-route.html" title="一跳不匹配、二跳命中的教学图：前沿 S 的邻居被拒后，只读取它的邻接表并接纳其中的匹配点" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`MultihopFilterSearch` 包装一份普通 `Knn` 参数，向缓存池借一份 `SearchScratch`，在 `FilteredAccessor` 的支持下对每个批次做两级邻域展开：匹配的一跳邻居直接进导航队列，被拒的一跳邻居按距离排序后只取一批继续看它们的邻接表，只有其中的匹配点才计算到查询的距离并入队；最后把队列内容交给后处理写结果。

## 机制是什么

普通带过滤的搜索每个被拒绝的邻居都面临一个选择：丢弃它，就切断了从它通往匹配点的路径；留下它，就要为一条未必有用也无法成为结果的距离买单，并且占用窗口。多跳搜索把“导航资格”和“结果资格”拆成两个不同问题。导航资格由过滤谓词给出，任何通过谓词的节点都算候选；结果资格则由调用方在构造或后处理阶段决定，队列里有节点并不等于它会被交回给用户。

第二级展开只关心匹配点，所以访问器提供的专用方法 `expand_beam_accept_only` 承诺只把被接受的 ID 回调出来：它先读邻接表拿到原始 ID，再用 `EvalFiltered` 把资格判断和未访问判断合成一个谓词，匹配者才被允许计算距离。这样二跳读取邻接表的代价与做距离比较的代价分开了：前者按度计，后者只按匹配数计。代价是资格检查次数远多于距离比较次数，源码模块注释与 RFC 都强调：当距离计算（如高维或倒角距离）很贵而谓词很便宜时，这套交换才划算；若两者都很便宜或谓词昂贵，未必比内联过滤更省。

<figure class="wiki-viz" data-viz="diskann-multi-branch" data-kind="flow-chart" data-title="一批前沿展开后的两条分支：接受的一跳直接入队，被拒的一跳截断后只看匹配的二跳"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-multi-branch.html" title="一批前沿展开后的两条分支：接受的一跳直接入队，被拒的一跳截断后只看匹配的二跳" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`MultihopFilterSearch` 本身只有一个公开字段 `inner: Knn`，构造器 `MultihopFilterSearch::new(inner)` 只做包装，没有额外的跳数、层数或过滤参数，所有可调旋钮仍是 `l_value`、`beam_width` 与过滤访问器。每次调用 `search` 时新建局部状态：`ret`（`Ret<I>`）在最后汇总 `cmps`、`hops` 与 `rejected_start_points`；三个候选向量在循环外一次性按 `max_degree_with_slack` 预留容量后每轮清空复用——`one_hop_neighbors` 存放 `(Decision<I>, f32)` 全量一跳结果，`candidates_two_hop_expansion` 存被拒的邻居（带距离），`two_hop_neighbors` 存二跳被接受的 `Neighbor<I>`。批次前沿借用 `scratch.beam_nodes`；导航队列是 `scratch.best`，已访问集合是 `scratch.visited`，二者与普通 KNN 同型。

| 对象 | 存放内容 | 由谁消费 |
|---|---|---|
| `scratch.best` | 通过谓词的候选（含被拒起点），按距离有序、容量为 L | 下轮取束、最终后处理 |
| `scratch.visited` | 起点与所有已做过距离计算或谓词判定的 ID | `NotInMut` 谓词，避免重复求距 |
| `one_hop_neighbors` | 本批光束所有未被访问邻居的资格决策与距离 | 按决策分流 |
| `candidates_two_hop_expansion` | 被拒的一跳邻居，排序后截断至 `max_degree_with_slack()/2` | 第二次展开的输入 |
| `rejected_start_points` | 起点中被过滤访问器判为拒绝的 ID | 后处理前跳过它们 |
| `scratch.hops`、`scratch.cmps` | 两层展开分别累加的访问次数与距离比较次数 | 写入 `SearchStats` |

`max_degree_with_slack` 返回的是索引配置的 `max_degree`（见 `DiskANNIndex::max_degree_with_slack`），所以被拒邻居的高峰展开只看度的一半左右，不影响时结果条目超过 L 的窗口被丢弃的标准语义。

从所有者看，这份状态全部是每次查询的局部量：`ret` 的 `cmps` 与 `hops` 在循环结束时由 `scratch` 中同名字段拷贝而来，随后在不满足门控、过滤后点数不多于 L 的情况下原样进入 `SearchStats`；三个邻居向量借自局部作用域，循环每轮靠 `clear` 回收容量而不释放；`beam_nodes`、`best` 与 `visited` 属于从索引池中借出的 `SearchScratch`，借出时附带 `num_starting_points` 的额外容量。缓冲区类型是带容量上限的定长数组，当用户以 `index.search_with(multihop, ..., CopyIds, ...)` 直接调用时，处理就是拷贝；若换成磁盘上的默认处理器，则会把内部 ID 映射成用户 ID 与关联数据。

这里没有单独的“过滤条件对象”被保存到状态里。谓词属于访问器、随查询生命周期一起存在，多跳器只在接口上依赖 `Decision` 的两种变体来分流，因此同一份代码可以用于标签过滤，也可以用于别的访问器实现。唯一特别保存的是被拒起点集合，它只服务于出口过滤，不参与循环内的导航决策。

<figure class="wiki-viz" data-viz="diskann-multi-window" data-kind="sequence-diagram" data-title="一次循环的三段调用：取束、带决策的一跳过滤展开、仅接受点的二跳展开，以及队列的两次写入"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-multi-window.html" title="一次循环的三段调用：取束、带决策的一跳过滤展开、仅接受点的二跳展开，以及队列的两次写入" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 一、入口校验与暂存区准备

`Search for MultihopFilterSearch` 的关联访问器类型限为 `FilteredAccessor`，所以调用方必须给它一个带资格判定的策略，例如用 `labeled::Filtered` 包装普通策略再传入。函数里先由 `strategy.search_accessor` 构造绑定查询的访问器，读取 `num_starting_points().await`，调 `index.search_scratch(self.inner.l_value().get(), num_starting_points)` 从池里借出暂存区；这里多传的附加容量是给起点用的。再用 `index.max_degree_with_slack()` 作为度上界传给内部函数，作为三个邻居向量预留容量的依据，也作为二跳候选截断量的分母来源。

### 二、起点：所有起点都入队，被拒的另外记账

内部函数先声明 `rejected_start_points: HashSet`，然后调用 `accessor.start_point_distances`：回调里若 `Decision` 是拒绝，就把 ID 记入集合；无论接受还是拒绝，起点都被插入 `scratch.visited` 与 `scratch.best`。得到的结果是：被拒的起点仍能作为通往其余节点的入口参与导航，但会在最终交给后处理的迭代器里被滤掉。`search` 里的后处理用 `scratch.best.iter().filter(|n| !ret.rejected_start_points.contains(n.id())).take(l_value)`，也就是只排除这里记下拒绝决策的起点，不是排除所有起点（一律排除由别的搜索器负责）。若谓词全部拒绝，队列里唯一内容就是被拒起点，它们被滤掉后结果为空。

### 三、批次前沿从优先队列最近未访问者里取

主循环条件是 `scratch.best.has_notvisited_node() && !accessor.terminate_early()`。每轮先清空 `beam_nodes` 与三个向量，然后最多取 `beam_width` 个最近未访问者：每次调 `closest_notvisited` 后记录搜索轨迹 `search_record.record`，再推入 `beam_nodes`；队列耗尽时提前停止填充。之后以这批 ID 调 `accessor.expand_beam_filtered`，排除已访问的邻居（`NotInMut::new(&mut scratch.visited)`），回调结果以 `(Decision<I>, f32)` 推入 `one_hop_neighbors`。这次调用对每个通过未访问检查的新邻居都算了到查询的距离。`scratch.cmps` 增加 `one_hop_neighbors.len()`，`scratch.hops` 增加光束宽度内实际取出的节点数，而不是比较次数。

### 四、按决策分流：接受进队列，拒绝等待二跳

遍历 `one_hop_neighbors` 时匹配 `Decision`：`Accept(id)` 直接用 `Neighbor::new(id.into_inner(), distance)` 插进 `scratch.best`；`Reject(id)` 放进 `candidates_two_hop_expansion` 保留其距离。两者互斥且穷尽，不会有一个 ID 同时在一跳阶段既入队又被二跳再找一次；不过它二跳时可能作为别的被拒节点的邻居出现，此时 `visited` 已经含它，邻居列表里的未访问检查会把它拦下，不会重复入队。

### 五、截断：按到查询距离排序后只看前一半度

`candidates_two_hop_expansion.sort_unstable_by(neighbor::ord::fast_distance)` 按距离升序排好，再 `truncate(max_degree_with_slack / 2)`。这一步是防止扇出失控的关键：若不截断，每个被拒邻居都要再读一次邻接表，展开代价可能方向性地放大多倍。被截掉的那部分被拒邻居本轮不会再被二跳检查，但请注意它们仍留在 `visited` 里（一跳阶段算距时及 `expand_beam_filtered` 的写法决定），后续轮次也不会作为一跳候选重现。这条截断与 `beam_width` 的截断是两道独立的阀门：前者管二跳邻居数量，后者管每轮取多少个前沿。

### 六、第二级展开：只让匹配的二跳点付距离

把截断后的邻居 ID 收进 `two_hop_expansion_candidate_ids`，再调 `accessor.expand_beam_accept_only(ids, NotInMut::new(&mut scratch.visited), |id, distance| two_hop_neighbors.push(Neighbor::new(id.into_inner(), distance)))`。按 `FilteredAccessor` 的接口约定，实现方必须保证只把 `Accept` 的 ID 及距离交给回调：在 `labeled::FilteredAccessor` 中它转调内部 `expand_beam`，谓词换成 `EvalFiltered::new(pred, self.labels)`，内部先读邻接表，再用该谓词检查每个原始邻居，只有未被访问且被标签提供者接受的邻居才进入求距与回调。`two_hop_neighbors` 收集完以后逐个插入 `scratch.best`，下一轮它们就和一跳接受者一样参与取束。随后 `scratch.cmps` 再加 `two_hop_neighbors.len()`，`scratch.hops` 加 `two_hop_expansion_candidate_ids.len()`，所以跳数在这一层记的是被展开的节点数，而非真正被接纳的二跳结果数。

### 七、终止：队列空了或访问器要求提前结束

每轮开始时检查 `terminate_early`；它由访问器决定，默认实现返回假。`scratch.best` 的 `has_notvisited_node` 依赖队列的未访问游标，已全部取出的节点不再计入。循环结束后 `search` 把 `scratch.best` 中非被拒起点按距离序传给 `processor.post_process`；默认后处理负责把内部 ID 映射成用户需要的输出，磁盘路径上的 `labeled::Filtered` 会给默认处理链加一个 `Unfiltered` 步骤来剥掉包装访问器，避免把过滤包装误当输出类型。统计中的 `range_search_second_round` 固定为假，因为多跳不是两轮范围搜索，它没有半径持久状态。

### 八、可调用入口在哪

核心库导出 `MultihopFilterSearch`，测试与基准都通过 `index.search_with(multihop, &labeled::Filtered::new(strategy, filter), processor, context, query, output)` 的方式调用。内存提供者 `diskann-inmem` 的 `Filtered` 作用域提供一个 `multihop_filtered(params, output)` 便捷方法，内部同样包成 `Smuggle` 策略后走 `index.search`。磁盘索引的 `SearchMode` 当前枚举了 FlatScan、Graph、InlineFilter、DiverseGraph 四种，没有 Multihop 变体；因此不能假设 `DiskIndexSearcher::search` 能直接指定多跳模式。标签过滤子库中的 beta 搜索是另一套独立实现，不在本文范围。

### 九、与来源对照的统计口径

源码中 `helpers` 计数用 `scratch.cmps`（每次求距加一）、`scratch.hops`（每轮加入的束节点数加二跳候选数）。`SearchStats` 最终包含两者与 `result_count`。比较次数中若同一节点被不同路径遇见，`visited` 会防止它被再次算距；但多个被拒邻居可能共享同一个匹配的二跳邻居，后者也会因 `visited` 而只被算一次。因此二跳阶段回调到的距离数不等于候选邻居列表的总条目数，想核对开销要看谓词调用次数（源码没有单独为它记数，反而是在各访问器内部做判定）与 `hops` 的关系，而不能只看距离比较数。


## 一次操作里数据怎么变

设 `l_value=4`、`beam_width=1`，起点 10（被拒），其邻接表为 0、1、3；0 匹配、1 和 3 被拒。1 的邻接表含 2（匹配）；3 的邻接表含 4（匹配）。度参数 `max_degree_with_slack=4`，故二跳最多取两个被拒候选。

初始化：`visited={10}`；`best` 中只有 10（距离 5.0），`rejected_start_points={10}`。第 1 轮：取束 [10]；`expand_beam_filtered` 返回 (Accept 0, 1.2)、(Reject 1, 2.0)、(Reject 3, 3.5)，`visited={10,0,1,3}`；`cmps` 加 3 得 3，`hops` 加 1 得 1。0 入队。两个被拒都保留（2 ≤ 4/2），按距离排为 [1, 3]。二跳：查看 1 与 3 的邻接表，只有匹配的 2 与 4 被算距（设 1.5 与 2.5），`two_hop_neighbors=[2,4]`；随后入队，`cmps` 加 2 得 5，`hops` 加 2 得 3。`best` 现含 10、0、2、4，容量 4 满，最远的是 10。

第 2 轮：最近未访问为 0；它的邻接表里 1 与 10 都已在 `visited`，回调为空。第 3 轮：取 2；它的邻接若指向已看过的节点都被跳过。之后取 4，同样无新接受者，队列再无未访问节点，循环退出。后处理收到的候选是 `best.iter()` 过滤掉被拒起点 10 后的 0、2、4，若请求 k=3 就全部交付。

若把 `max_degree_with_slack` 改为 2，二跳容量 1，按距离只保留 1 而截掉 3，那么 4 虽满足谓词也不会被找到。结果里少了 4 并非图不连通，而是每批二跳展开的名额被更近的被拒邻居占满。也说明上界名额小的时候，具体由哪个被拒邻居晋级会直接决定哪条路径能被发现。

继续算下去：第 4 轮取到 4 之后，它的邻接表里除了已看过的 3，还有匹配的 6，因为 6 不在 `visited` 中，一跳阶段就会给它算距并作为 `Accept` 直接入队；下一轮取到 6 时，若它的邻居都已看过，队列用完。四轮累计 `hops` 为 1+1+1+1+1 再加第 1 轮的二跳 2，共 7；`cmps` 是每轮实际回调的新邻居数；最终交给后处理的是 0、2、4、6 中按距离排好且容量允许的条目。查询若只要 k=2，后处理只取前两个。整个过程里，队列始终只放通过谓词的点，被拒邻居只存在于当轮的两个局部临时向量中，下一轮开头即被清空。

<figure class="wiki-viz" data-viz="diskann-multi-budget" data-kind="curve-plot" data-title="示意而非实测：每批二跳名额越大，可被下一批前沿发现的结果越多，但谓词与邻接表读取也随之增加"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-multi-budget.html" title="示意而非实测：每批二跳名额越大，可被下一批前沿发现的结果越多，但谓词与邻接表读取也随之增加" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 关键取舍

多跳搜索把一部分距离计算换成了廉价的谓词判定与邻接表读取，适合高维或昂贵距离、过滤后足够密集的情形，代价是第二跳可能读很多邻接表。每批二跳展开名额取度参数的一半，是源码内置的防扇出阀门，`beam_width` 决定一轮同时取多少前沿。每批被拒邻居只被截断一次，较远者即使邻接表里有匹配点也不会再被检查，所以召回对更近的被拒邻居占住名额很敏感。它不做任何持久记录，不跨查询复用候选；所谓“跳”是算法内部的展开层级，不是给用户指定的路径长度预算。要进一步提高召回，先调大 L 或束宽，再看二跳上限是否成为瓶颈。

## 边界与常见误解

- **没有用户可配的跳数上限或“放弃”状态。** 清单式想象里“多跳次数用尽就放弃”并不存在于实现：没有 hop budget 参数，没有超限报错，队列里没未访问节点或访问器要求提前终止时循环才结束。`rejected_start_points` 只是为过滤被拒起点，不是超时记录。
- **不是穿过任意多个不匹配点。** 每个批次前沿最多跨过一跳被拒节点到达其二跳邻居；二跳邻居若本身也被拒则什么都不会产生，不会被再次放进二跳候选，因此不会一路“跳”过整条拒绝链。要穿过更多层需要后续批次把新的匹配点当跳板，但不能保证被拒连线会被连续跨越。
- **跳过与保留取决于决策，但被拒邻居仍付一次距离。** 一跳阶段对被拒邻居算了到查询的距离，这个距离被用来排序决定二跳资格，不会进入结果；二跳匹配点才进行第二次距离计算并进入导航队列。不要把“只给匹配点算距”理解为全流程只算匹配点的距离。起点阶段被拒起点也会先算一次距再入队，这是为了让它们能直接参与第一批展开的排序。
- **默认后处理链要剥掉过滤包装。** `labeled::Filtered` 的默认后处理是 `Unfiltered` 加内部策略的默认处理；调用方自定义处理器时需使用 `Unfiltered` 适配，不能直接把包装访问器的类型当成普通访问器。输出 ID 仍是搜索内部 ID，换映射留给上层或后处理。
- **磁盘 `SearchMode` 没有多跳入口。** 不要从旧文档或清单假定 `DiskIndexSearcher` 能选 `Multihop`；当前可核实入口是核心索引配合 `labeled::Filtered`，以及内存提供者的 `Filtered::multihop_filtered`。磨掉包装访问器的 `Smuggle` 是内存路径的权宜之计，不是公开并行保证。

## 源码落点

- [MultihopFilterSearch 与其 Search 实现](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/multihop_filter_search.rs#L27-L111)：参数、暂存区、后处理与统计口径。
- [multihop_search_internal 主循环](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/multihop_filter_search.rs#L124-L244)：起点记账、两级展开、排序截断与终止。
- [FilteredAccessor 接口约定](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/glue.rs#L434-L499)：`expand_beam_filtered` 与 `expand_beam_accept_only` 的语义差异。
- [labeled::FilteredAccessor](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/ext/labeled.rs#L162-L218)：`EvalFiltered` 支撑的二跳只接受实现。

## 参考

- [多跳过滤单元测试](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/test/cases/multihop.rs#L144-L260)：两跳发现 2、4 节点与全部拒绝的基线。
- [RFC 01128：过滤搜索算法取舍](https://github.com/microsoft/DiskANN/blob/main/rfcs/01128-filtered-algorithms.md)：多跳与 beta 过滤、内联过滤的对比，以及谓词计数约为距离比较数 R/2~R/3 倍的经验规律（原文作者表述，仅供参考）。
- [内存提供者的多跳调用入口](https://github.com/microsoft/DiskANN/blob/main/diskann-inmem/src/provider/mod.rs#L1042-L1054)：`multihop_filtered`。

## 与主核 / AI 的关系

让检索器只返回带有某个 ACL 标签、且达到相关性阈值的证据，是 RAG 与多租户助手的常见约束。当这些标签对应的文档占比极低而查询又需要它们时，多跳搜索可以避免为少量命中把大量不匹配点放进窗口却不读它们邻居。在能判断标签便宜、距离昂贵时，这种交换最合适；标签判定同样要访问外部系统的场景应把那份成本也算进去。应用层记住返回列表可能短于请求 k，不应假设总能凑满。
