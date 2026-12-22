---
project: diskann
feature: range-search-radius-expansion
title: 范围搜索与半径扩展：初始 KNN、外环判定与两轮续搜
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/search/range_search.rs
    symbols: [Range, RangeBuilder, InRange, range_search_internal, initial_slack, range_slack, RangeSearchError, inner_radius]
  - path: diskann/src/graph/search/knn_search.rs
    symbols: [Knn, search]
  - path: diskann/src/graph/index.rs
    symbols: [DiskANNIndex, search_internal, SearchStats, InternalSearchStats, range_search_second_round]
  - path: diskann/src/graph/glue.rs
    symbols: [SearchAccessor, expand_beam, NotInMut, CopyIds, SearchPostProcess]
  - path: diskann/src/graph/search/scratch.rs
    symbols: [SearchScratch, best, visited, beam_nodes]
---

# 范围搜索与半径扩展：初始 KNN、外环判定与两轮续搜

## 先讲个场景

用户想查“图书馆入口两百米内的咖啡店”，没有给出结果数。范围查询有内外两道边界：太远的不要，已经进了入口大厅的也不要。图上如何保证查得到附近其余候选？从入口出发的 K 近邻搜索先收下一批点，再看里面有多少点进入范围。若近处已经足够密集，就在这一点一带做第二轮的半径前沿扩展；若发现范围附近空得厉害，初始搜索不足以支持扩展，则直接交返首轮结果。这里的“两轮”不是固定运行两遍，也不是一个按半径穷尽全图的保证。

下面的操作数字都是手算示例。距离可以是负值：源码明说内积被取反后作为距离，所以外边界不天然大于零，合理参数也不等于真实空间里的正球半径。

<figure class="wiki-viz" data-viz="diskann-range-route" data-kind="flow-chart" data-title="范围搜索的两道门：初轮外环计数决定续搜，第二轮再把内半径和上限用于交付"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-range-route.html" title="范围搜索的两道门：初轮外环计数决定续搜，第二轮再把内半径和上限用于交付" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`Range` 是交给统一 `Search` 接口的查询参数。它先按 `starting_l` 运行普通 KNN，再用原 `radius` 圈出未排重的外环候选；满足条件时将外环和继续使用的搜索暂存区交给 `range_search_internal`，后者按 `radius * range_slack` 的导航界限扩展前沿。`InRange` 记录内半径、外半径及数量约束，最后交给后处理写出。它不拥有索引，也不修改邻接表、不曾为范围查询重新建图。

### 输入与输出怎么划界

参数阶段只确认静态约束，不验证点和半径是否构成连通邻域。调用方把一个查询、图策略和上下文一起交给 `DiskANNIndex::search`；搜索结果和权重不同的访问统计随 `SearchStats` 返回。用户提供的输出容器可能只收下部分结果，真正成功写出多少以 `result_count` 和相关结果容器为准，不能凭空由交付点数反推搜索看见的全部点数。

## 机制是什么

普通 KNN 的截断窗口不表达“半径内的点都要”。`Range` 先用同一批起始点和一个有界候选窗口找到可以接力的入口，再用宽度可变的前沿继续走。首轮进入外半径的数量不是查询结果数，而是是否值得续搜的证据：够多才给后续路径提供位置。第二轮继续选择半径内点进入结果；导航宽度则允许比结果半径更宽，以便从近处点到达仍在外半径内的其他点。

这条路径按图遍历和参数预算工作，不提供全图距离的逐点扫描。`InRange` 内部可以排序去重，`range_search_internal` 并不在每推入一个点时自动去重；普通搜索并未在此强制全局有序或唯一。避免漏点或重复的验收需要针对普通范围和过滤范围分别看，不能把过滤版本测试中的去重直接套到全部运行时路径。

## 数据结构长什么样

`Range` 的 `max_returned: Option<usize>` 为 `None` 表示不设用户数量上限；`starting_l` 和 `beam_width` 都是 `NonZeroUsize`。`radius: f32` 是外边界，`inner_radius: Option<f32>` 指定要排除的近端边界；`initial_slack` 用于第一轮去向判断，`range_slack` 用于第二轮前沿的导航宽度。构造默认值是 `initial_slack=1.0`、`range_slack=1.0`、`max_returned=None`、`inner_radius=None`，未指定束宽时归一为正数 1。

`InRange<I>` 只有四项状态：`neighbors: Vec<Neighbor<I>>`、`radius: f32`、`inner_radius: Option<f32>`、`max_returned: usize`。它既充当结果缓冲，又在第二轮充当停止条件。`SearchScratch<A::Id>` 的 `best` 队列、`visited` 集合和 `beam_nodes` 临时束与邻接图分开；首轮已经写进暂存区的距离和访问标记不会被当作另一张独立的图索引。

`InRange::new` 接受一个可迭代的候选流，依次过滤内径和外径，再截取到容量，结果成为 `neighbors` 的初始内容。内径检查对 `distance <= inner` 排除，开放的内端不保留，外端只留 `distance <= radius` 一侧。`InRange::push` 则每次只接收一个已经算好距离的邻点；它先看当前长度是否到达 `max_returned`，再调用 `check`，成功追加才报告接受。`is_full` 是当前长度等于上限，索引遍历用它决定是否还值得继续展开。

`Range` 和 `InRange` 的 `max_returned` 虽同名却分属参数校验层与有界结果容器。前者的有效值可能为 `usize::MAX`，也不能以少于 `starting_l` 的用户设定构造；后者经 `new` 得到具体上限，在循环中作为停止信号。内区间中已经接纳的邻居没有自动写入图；它作为下一批继续探索的路线。用一个明确的范围对象、访问器与有界容器，可以把有效上限与首轮窗口各自记录，而不是把所有限制挤成单一的 K。

再看 `InRange` 和首轮 `best` 的差别。`best` 是用于选择未访问邻点的有序窗口，满时有淘汰；范围结果是一个可以连续追加的向量，第二轮把接纳项放进结果，读取交接则借助库中已有的 `SearchOutputBuffer` 或调用方指定的后处理。所谓交集由调用方在半径上再附加的条件实现，不是新造一个对半径和谓词通用适配的容器；最关键的是过滤策略和半径结果各有职责，不要一组参数包干所有工作。

| 参数或结构 | 源码中的实际作用 | 容易误认成 |
|---|---|---|
| `starting_l`、`beam_width` | 初轮窗口、前后两轮共用的束宽 | 结果上限或某一轮专用的参数 |
| `initial_slack` | 比较外环数量与 `starting_l * initial_slack` | 球半径的放缩 |
| `range_slack` | 比较邻点距离与 `radius * range_slack` | 内半径或交付上限 |
| `InRange::check` | 检查区间并受容量约束 | 根据距离挑选全局最好的 k 条 |

<figure class="wiki-viz" data-viz="diskann-range-rounds" data-kind="step-machine" data-title="首轮有界队列交给第二轮：按束弹出前沿，只把内外环内的有效候选加入结果"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-range-rounds.html" title="首轮有界队列交给第二轮：按束弹出前沿，只把内外环内的有效候选加入结果" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 一、Builder 把参数边界挡在搜索开始前

`Range::validate_and_create` 检查 `starting_l` 与 `beam_width` 非零、半径和松弛参数有限；`max_returned` 一旦设置就不得小于 `starting_l`，`inner_radius` 不得大于外半径。`initial_slack` 必须落在零到一之间，`range_slack` 不得小于一。它允许外半径为负值，也有内外相等的情况；别名不同不表示能在构造时预先判断实际距离是否 NaN。计数器入口和 builder 由同一验证函数建立实例，别把取值范围当作可以随手传入的负松弛。

`effective_max_returned` 在有上限时用饱和加法把起点数加到它上面。`effective_max_returned(num_start_ids)` 是调用的前提准备。`effective_max_returned` 和 `InRange::max_returned` 不是同一口径：前者未设上限对应当前可用的 `usize::MAX`，后者接受具体数值，有界结果容器用当前长度与它比较。延长限量服务于起点过滤或转换后少交付的情况，不是给指定数量加上一批恰好都进入交付的后备。

### 从距离判据走到接入结果

源码把判据落实到两个位置：`InRange::new` 在建立容器时先筛再截取初始列表，`check` 在第二轮用于逐个邻点。此处没有针对所有度量充分普遍化的解析半径公式，距离由访问器与度量定义，内积也可能产生负距离。边界本身在 `f32` 中比较，距离的舍入、精度及具体量化路径仍由访问器和后端决定，这里不凭借某一内积或 L2 公式改造其判断。

### 二、首轮外环只是圈点，并未用内半径过滤

`Range::search` 先创建绑定查询的访问器，读取 `num_start_ids`，再调用 `index.search_scratch(starting_l, num_start_ids)`。`search_internal` 的 `beam_width` 来自 `self.beam_width()`。其返回的首轮距离和跳数记录为 `initial_stats`，图搜索过程自身并不接收半径。

首轮之后，`InRange::new(radius, None, starting_l, scratch.best.iter())` 创建 `in_outer_range`。这里不设内径，上限为 `starting_l`。用 `starting_l * initial_slack` 转换为整数后比较，两头都以 `InRange::len()` 和 `in_outer_range.len()` 计数。注意一侧由乘积进行小数到整数的截断转换，另一侧为浮点乘法以后的非有限数处理并不是普通验证的承诺；有限松弛不等于能保证乘积永不被截断为异常。本文不替实现补出未写的溢出校验。

正常进入续搜分支必须有 `in_outer_range.len() >= (starting_l as f32 * initial_slack()) as usize`，普通范围还要求计数不超过 `max_returned`。若数量大于有效上限，原实现走不下续搜分支，也不能把它改述为“以 max_returned 为精确截断点”。没有续搜时，最终处理仍消费 `in_range`，而不是 `in_outer_range` 本身。

### 三、第二轮只把外环有界候选交给前沿，重设访问前提

`InRange::new(self.radius(), self.inner_radius(), max_returned, in_outer_range.iter())` 按顺序过滤，检查 `dist > radius` 与 `inner_radius` 排除区间，收集后再受数量上限限制。也就是说先把不合格项过滤再截断，不能先取前若干再删内部点。普通路径未调用 `sort_and_dedup`；排序去重是该类型提供的操作，但不是此分支自动发生的步骤。此外，访问器未保证邻域返回顺序固定，因此不能据此依赖 FIFO 的结果顺序或把接纳即入队理解成按距离分支。

续搜前清空 `scratch.visited`，仅以当前外环 ID 回填；用这组 `in_outer_range.take()` 构造 FIFO `VecDeque`。这是用当前范围内仍值得作为前沿的点开始其余探索，不把首轮所有访问点都丢掉再从头打印查询日志。首轮仍保留在 `internal` 的累计比较数与跳数里，而续搜的工作计数被后续包装成最终统计。终态有空闲且第二轮执行时标记 `range_search_second_round: true`。

### 四、扩展的外部结果是邻点，前沿才决定下一步

`range_search_internal` 每次清空 `beam_nodes`，从 `range_frontier.pop_front()` 取至多 `beam_width` 个。它对这些 ID 调用 `accessor.expand_beam`，传入 `NotInMut::new(&mut scratch.visited)`，把尚未访问的邻居及其距离放进本地 `neighbors`。候选访问状态的写入由谓词和访问器约定负责，不是这个函数另行维护一份独立邻接矩阵。

对本次产生的每个邻居，先用 `in_range.push` 尝试接纳。如果被接纳，或者它的距离不超过导航半径，都会入队；即使 `push` 因容量满而拒收，只要导航半径允许仍可能入队。接纳判定同时看外径、排除条件与数量约束。内半径只决定是否记入 `in_range`，并未阻挡前沿；这与后文的过滤路径是两套不同的判定。

前沿的循环条件是 `!range_frontier.is_empty() && !in_range.is_full()`。内层批次也检查满状态并提前中断；批内已经排队但未弹出的剩余点不再继续展开。每次比较和跳数用该批次 `neighbors.len()` 与 `beam_nodes.len()` 更新，`capacity` 只是分配提示，不是实际比较数；每次跳数按这一批进入束的节点数计，不凭度数上限估时延。普通两轮返回最后接入的统计，首次结果数量仍由 `processor.post_process` 给出。

<figure class="wiki-viz" data-viz="diskann-range-frontier" data-kind="curve-plot" data-title="参数扫描的教学示意：范围阈值放宽与导航松弛提高，已发现的工作量怎样增长（非实测曲线）"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-range-frontier.html" title="参数扫描的教学示意：范围阈值放宽与导航松弛提高，已发现的工作量怎样增长（非实测曲线）" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一次操作里数据怎么变

取一组只供手算的入口距离：0.08、0.16、0.28、0.36、0.50、0.65、0.82。设 `starting_l=4`、`initial_slack=0.5`，在 `radius=0.6` 下，首轮外环可装四个值，截断后的门槛为二，所以满足条件。上限设为 52，有效限量为 53，因此内区间填不满不是本轮停止的原因。若外半径只有 0.3，能进中途外环的就只余三项，仍达到门槛二；但外半径降为 0.25，只剩两项时，比较虽不“空”，按该例也会跳过两轮。空与不空不是唯一触发条件；门槛为 `2,3,4` 的这个小例子不等于对所有配置作保证。

设 `inner_radius=Some(0.1)`、`range_slack=1.5`、`beam_width=2`。`in_outer_range` 中的四个点全作为初始前沿，随后按束取最先两个。第一束邻域得到距离 0.07、0.25、0.45、0.56、0.88；据此：0.07 被内径排除但保留在导航范围内；0.25、0.45、0.56 放进结果，且 0.56 因接纳也可导航；0.88 超出导航宽度 0.9。第二束加入一个新邻居 0.33，记为结果后继续接力。0.60 恰等外径时由 `distance <= self.radius` 接纳，0.10 则被内径的严格比较排除。

用队列状态可画出：批次一消耗两个存点，周围邻域被分成接纳、导航但未入选与两者都不落入三类；批次二只从剩余前沿取，不去把刚发现的所有邻点再混成一个无差别列表。候选可能先进入 `in_range`，之后成为下一批的 `beam_nodes`；`best` 保留首轮寻优来源，`visited` 在本分支续搜候选进入访问器时避免再算同一路径，实际求距由各访问器约定。普通范围未保证最终顺序或去重，所以此例的邻域保序不能当作任意实现输出必然升序的证据；要检验这一点，用 `InRange` 自身测试或后处理规则。若调用方另行选择能去重的后处理，则多出的同 ID 项可能在那时丢掉；判断这一路径是否需要它，应查看实际 `processor`，不是根据 `Range` 的名字假定本轮已经做过。

把该批接纳满置为真，测例若还有第四个不同邻点，就由 `in_range.push` 在容量条件拒绝，不会覆盖此前接纳的条目。相对地，空前沿会使外层停止；它可能意味着图中可继续展开的候选已经走完，并不等于整个索引没有其他向量。需要注意 `in_range.is_full` 在这种模式里是上限满、不是“没有搜寻到任何点”，所以它只影响后续工作，不把已写出的结果清空。

## 关键取舍

半径直观，却只限制交付范围，不限制邻域数量。窄半径可能仍因很多邻点被比较而付出工作，宽半径可能多数邻点不进入结果；当图被局部断开或谓词选择性极低时，范围内实际存在的点与图搜索能找到、重排后仍留下的点都要分开看。这里的探索有前沿与停止限制，不是记录所有半径内向量后等待收集。

`range_slack` 大于一可以扩大续搜观察区域，同时带来更多导航机会与负载。提高 `starting_l` 改变初轮用多少候选换后备前沿，在初始门槛与上限之间又改变分支条件。- **结果预算别与启发式混用。** 真实字段是 `initial_slack`、`range_slack`；后者不影响每个点是否算进交付范围，却能增加或减少可继续发现邻点的路径。
- **充裕预算不等价于穷尽。** 外部没有快速路线进入更深处时，增长半径也不必然填满结果。要排查“范围内明明存在却漏了”，应同时观察起点、图连通路径、前沿是否空、初轮有无足量外环以及后处理；仅看到 `range_search_second_round: false` 还不足以区分是哪一个阶段留下了空缺。
- **范围与 KNN 不是同一个数值旋钮换名字。** 初轮仍依赖 `best` 窗口筛选，后轮改用前沿。两轮都使用已算出的邻域距离定位后继，并不意味着它们扫描了所有向量；因此“没有第二轮”不能一概解释为图内没有其余半径点，仍可能是初轮计数没触发。也不应把所有内存、磁盘、KV provider 当成在此均满足相同召回；具体访问器必须遵守过滤边界、起始点与距离语义，本文论证的是核心路径，不代替某一个生产实现的性能或覆盖保证。两个参数不能都当成召回概率，也不是延迟毫秒上限。图中曲线只是教学设计以说明可能的跃迁，不是基于仓库数据的承诺：扩大半径可能改变触发条件、导航邻域或调用次数，未必随半径平滑增加；cache、去重、提前满和访问器处理同样会影响实测。

## 边界与常见误解

- **不是半径内全点精确枚举。** 两轮受起始窗口、搜索图与预算约束，后处理还可能改变数量；`max_returned` 的文档明确说初轮不遵守它，代码也不把所有超额一律当报错或最终上限。若设置了它，必须了解首轮与第二轮不是同一个有界容器。
- **不是由最近边界点单独触发。** 实现俗称为两轮，真正的证据是首轮外环数量达到门槛、且还剩结果预算；内半径不在这个触发计数里。源码没有“到外半径再沿边扩一次全图”的确定规则。
- **内外边界语义不同。** 外边界用 `<=`，内边界用 `>`，两者相等时内边界排除、外边界接纳。`range_slack` 改变导航界限而不是内边界；负距离可以进入有效区间，别用“必须非负半径”误改参数校验。
- **构造期错误证明的是参数符合约束，不是查询召回率。** 外半径有限错误为 `RadiusValueError`，内半径有限及顺序错误为 `InnerRadiusValueError`；它们用 `f32` 校验，不保证图遍历得到全部点。
- **笔记里的上界不是精确性证明。** 源代码把“半径内所有点”写在搜索用途的注释里，实际 API 同时暴露初轮触发、导航松弛、图预算和交付容量，且实现允许提前停止。应用若要求严格完整，应另行与全量候选对照并核实交付，不可只设置无限上限就省略这些证据。

## 源码落点

- [搜索参数及构建校验](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/range_search.rs#L30-L297)：`Range`、`RangeBuilder`、内半径与两种松弛。
- [首轮外围圈点、第二轮分派](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/range_search.rs#L299-L399)：`InRange::new` 的两次使用与统计切换。
- [范围缓冲与前沿循环](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/range_search.rs#L402-L555)：`InRange`、`range_search_internal`、满状态。
- [共享图搜索内核](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/index.rs#L1930-L1996) 与 [暂存区字段](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/scratch.rs#L26-L78)：初轮队列与访问记录。

## 参考

- [范围搜索单元测试](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/range_search.rs#L561-L735)：边界、过滤先于截断、去重与预算复制。
- [范围搜索的网格用例](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/test/cases/range_search.rs#L1-L199)：基线包括结果、比较数、跳数和第二轮标志；不能由这些用例推出任意半径精确覆盖或耗时单调。

## 与主核 / AI 的关系

主核可以把半径当作近邻召回的契约，而不是强制 Top-K 排名。AI 记忆检索需要“附上两个或更多相关证据”时，范围搜索保留阈值下数量不定的机会；交付层再对服务预算设上限。应当显式报告截断和是否进行了第二轮，以免应用把固定输出条数误口述为全量检索。数据库中的执行计划可将此拆为导航工作量与后处理过滤量，索引平面只需要保证距离正确；把负距离、内半径与松弛的语义统一，比换成另一套“相似度高就是更近”的浮点比较更可靠。
