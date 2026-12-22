---
project: diskann
feature: filtered-range-search-predicate
title: 带谓词的过滤范围搜索：接受与拒绝都保留导航路径
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/search/filtered_range_search.rs
    symbols: [FilteredRange, filtered_range_search_internal, expand_beam_filtered, range_frontier, matched_in_range]
  - path: diskann/src/graph/search/range_search.rs
    symbols: [Range, RangeBuilder, build_filtered, InRange, range_slack, initial_slack]
  - path: diskann/src/graph/search/inline_filter_search.rs
    symbols: [inline_filter_search_internal, matched_results, AdaptiveL, compute_adaptive_l, next_adaptive_l_sample_threshold]
  - path: diskann/src/graph/glue.rs
    symbols: [FilteredAccessor, Decision, Accept, Reject, into_inner]
  - path: diskann/src/graph/ext/labeled.rs
    symbols: [QueryLabelProvider, is_match, Filtered, FilteredAccessor, decide]
  - path: diskann/src/graph/index.rs
    symbols: [DiskANNIndex, search_internal, SearchStats, InternalSearchStats]
  - path: diskann/src/graph/test/cases/filtered_range_search.rs
    symbols: [DivisibleByFourFilter]
---

# 带谓词的过滤范围搜索：接受与拒绝都保留导航路径

## 先讲个场景

你要找附近的电脑维修点，同时限定“能当场开票”。距离由半径管，经营资质由 `QueryLabelProvider::is_match` 管。一家店被划进半径，却因不能开票被拒绝，它本人不该进交付结果；它连接的另一家店可能符合条件，仍要允许从这家中间店接到后者。执行者因此要把三个问题分开：走到哪些点，交付哪些点，已经找到多少可交付点。源码中的 `FilteredRange` 正是一份距离参数与过滤访问器的组合，不是画一个掩码再丢掉整张图的不可通行区域。

下面的 A、B、C… 点是教学编号，色块和步数用来解释运行规则，并非一次仓库基准测试。普通的内存策略可以通过 `labeled::Filtered` 适配成过滤访问器；这不要求所有后端或任意标签系统都在范围路径中具有同样的能力或性能。

<figure class="wiki-viz" data-viz="diskann-filter-route" data-kind="flow-chart" data-title="过滤范围的两条分支：不通过谓词的点仍可按距离入导航前沿，结果只接纳同时满足谓词和内区间的点"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-filter-route.html" title="过滤范围的两条分支：不通过谓词的点仍可按距离入导航前沿，结果只接纳同时满足谓词和内区间的点" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`FilteredRange` 把同一套范围参数交给过滤版执行路径：第一轮调用 `inline_filter_search_internal`，分别收集可导航候选和谓词命中项；叠加半径决定是否进入第二轮。`filtered_range_search_internal` 调用 `FilteredAccessor::expand_beam_filtered`，把接受或拒绝的决策与距离一起交给前端判读；最终只有命中谓词且通过内区间的邻居进入结果容器。

## 机制是什么

对每条邻域结果，`expand_beam_filtered` 不一定直接把被拒点从回调序列中删掉。`Decision<T>` 有 `Accept` 和 `Reject`，两种都携带 ID。距离阶段仍给前节点需要的邻点算距；若邻居过期或已访问，仍由搜索访问器的谓词挡住重复、避免重新计入。所以逻辑上的测试顺序是：这条邻域是否值得处理，然后按范围条件导航，再分别判断谓词接受和内区间资格。并非所有被图看到的点都能立即成为前沿，也不是所有不在半径内的点就完全不可作为测试来源。

过滤和半径是两道独立条件。允许被拒点参与续搜，主要目的是不封死穿过它们的路径；并不能由此保证图搜索一定绕过调度边界，最终找全所有真实命中。若目标是召回很低的稀有资格，而多数邻点都失败，就必须把拒绝点继续探查的额外邻域与多比较与访问代价一起估算，下面的矩阵用来看这种趋势。

## 数据结构长什么样

`FilteredRange` 只有一个字段 `range_params: Range`。`FilteredRange::new` 经 `Range::builder(...).build_filtered()` 创建设定，`range()` 借出底层参数，`From<Range>` 也可转换。`FilteredRange` 没有再拷贝一套半径、束宽或松弛值，因此这些参数与普通范围共用同一个验证入口。`RangeBuilder::build_filtered` 成功后才给出 `FilteredRange`，不满足值时返回 `RangeSearchError`。

访问器的核心关系是 `FilteredAccessor<'a, A>`：`inner` 是原来能读图、求距的 `SearchAccessor`，`labels` 是 `&'a dyn QueryLabelProvider<A::Id>`。`QueryLabelProvider` 的 `is_match` 管的是这条 ID 的资格，`decide` 把真映射为 `Decision::accept`、假映射为 `Decision::reject`。适配器把同一个 ID 连同资格决定一起返回；它不按标签维护第二份图邻接。策略层面的 `labeled::Filtered` 把外部筛选器和原策略打包给 `search_accessor` 创建触碰，并将默认后处理与 `Unfiltered` 组成 `Pipeline`。这使访问器侧负责资格判断，后处理侧仍沿用数据库、磁盘或内存所约定的 ID 转换。`QueryLabelProvider` 接收的是搜索内部 ID；如果资格存于外部业务键或关联标签，调用方提供的策略必须已经能按这个内部身份正确解释，不能假设库在此自动转换编号。

`RangeBuilder::build_filtered` 成功后才给出 `FilteredRange`，不满足值时返回 `RangeSearchError`。`FilteredRange::new` 创建时组合的参数约束与普通范围共用同一套检查；例如 `beam_width` 未设置时设为一，为零会保留 `BeamWidthZero` 错误。`filtered_range_search_internal` 自身收到的 `matched_in_range` 是有界结果容器，`range_frontier` 是 FIFO ID 队列，`scratch` 则是跨轮共享的优先队列与访问集；`neighbors: Vec<(Decision<Id>, f32)>` 只在当前波次保存接口回传的资格及距离，并不是每次重新声明一份永久分布。`matched_in_outer_range` 沿用的是范围助手已经检查并尝试截取的外环接受点；`in_outer_range` 能在首轮把导航候选与接受候选一起收集并排序去重，之后作为二轮队列的种子。`FilteredAccessor` 的 `inner` 是底层访问器，并非留存到查询结束的第二个独立图；最终使用 `matched_in_outer_range.iter()` 交给后处理。

| 对象或字段 | 存放什么 | 不包含什么 |
|---|---|---|
| `FilteredRange::range_params` | 内/外半径、初轮 `starting_l`、`beam_width`、松弛、限量 | 谓词函数本身与图 |
| `Decision::Accept`、`Decision::Reject` | 接受或被拒的同一类 ID | 是否命中距离、是否作为前沿 |
| `scratch.best`、`matched_results` | 首轮导航用的全量候选、仅谓词通过结果 | 二者不等同，初始化就分开 |
| `matched_in_outer_range` | 有界、经半径再筛选的接受结果 | 未经过谓词的外环样本 |
| `in_outer_range`、`scratch.visited` | 可接力的合并外环、重设后的访问标记 | 已交付最终集合 |

<figure class="wiki-viz" data-viz="diskann-filter-walk" data-kind="trace-path" data-title="一次过滤前沿教学轨迹：通过三个邻域得到一次接纳，拒绝项和中途导航项并未从图上静音"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-filter-walk.html" title="一次过滤前沿教学轨迹：通过三个邻域得到一次接纳，拒绝项和中途导航项并未从图上静音" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 一、新对象仍从初轮 KNN 开始

`FilteredRange::search` 调用 `strategy.search_accessor` 构建绑定查询的访问器，然后读 `num_start_ids`，通过 `index.search_scratch(starting_l, num_start_ids)` 建立 `SearchScratch`。`to_knn` 只搬运 `starting_l` 和 `beam_width`。初轮这时还不是半径扫盘：`inline_filter_search_internal` 按普通导航推进，但接收带决策的边；真正决定纳入多少半径结果由后续 `InRange` 做。

入口距离由 `start_point_distances` 提供。代码先统一把起点加入 `scratch.visited`、`scratch.best`，再只有 `Decision::Accept` 时才记入 `matched_results`。这比丢弃拒绝起点更宽松：它们可以参与导航选择，但它们的距离不会被当成一次满足谓词的命中。每个邻域位置的资格与是否记录要看回调及适配器，调用方不必手工再跑一份 `is_match`。

### 二、首轮两路记录，最早命中集合不按外环截断

`inline_filter_search_internal` 每次从 `scratch.best` 找尚未展开的点装入束，再由 `expand_beam_filtered` 提供相邻的 `(decision, distance)`。对接受的 ID 追加到 `matched_results`；所有通过访问谓词的邻点仍可写入 `scratch.best`。因此 `matched_results` 能留下首轮已经见到的谓词通过点，不用等它进入某个 K 近邻尾部后才找回来。最后两路不再混用：`matched_results` 在助手返回前按距离排序，`best` 的导航顺序服务于继续选择前沿。

`FilteredRange` 把用户 `adaptive_l` 参数传成 `None`；这里不是内联过滤 API 的自动扩大窗口版本。它直接从该首轮的 `matched_results` 构造 `matched_in_outer_range`，为此选择 `self.radius()`、内径、以及有效 `max_returned`。经 `InRange::new` 过滤后再截断，这本就是交付时还需满足的内圈条件，所以源里名字 `in_outer_range` 指未排内圈，`matched_in_outer_range` 却已经过内外圈；不要把两处名称当成字面半径定义。

### 三、初轮的导航结果与接受结果合并后决定续搜

`in_outer_range` 接收 `scratch.best.iter().take(starting_l)` 并链接 `matched_in_outer_range.iter()`，半径外面径筛、内径为 `None`、容量为 `usize::MAX`，再调用 `sort_and_dedup`。这给第二轮的播种同时提供普通导航位置和首轮已经找到的接受位置；折回的近端命中点可能不能直接成为新的接纳，却能帮助导向其余后继，因此有界接受集不是唯一种源。

源码分支要求 `in_outer_range.len() >= (starting_l as f32 * initial_slack) as usize` 且 `matched_in_outer_range.len() < max_returned`。前者跟普通版本相同，后者在谓词条件上看结果容器还有没有量。即便大量不满足资格的点还绕在范围内，只要接受配额已经满了，也会跳过第二轮。这个版本没有 `DiskANNIndex::search_internal` 返回的首轮统计作为最终计数：函数在条件不成立时用初轮助手累计的比较数、跳数和 `range_search_second_round: false` 组装 `InternalSearchStats`；走第二轮时则取续搜函数的统计并标记为真。

### 四、续搜能穿过拒绝项，但不是无条件的向前一步

进入二轮前，`scratch.visited.clear()`；访问集只重新装入 `in_outer_range` 的 IDs，并由它构造 FIFO `range_frontier`。这时先前已经排在结果中的接受点，与普通导航点可能共同进入初始前沿。接下来循环取至多 `beam_width` 个节点，调用 `accessor.expand_beam_filtered(..., NotInMut::new(&mut scratch.visited), ...)`；邻域输出的是 `(Decision<Id>, f32)` 而不只是命中项。

对每个决策先看 `matched_in_range.is_full()`，满了结束此批。随后四类情况用互斥分支表达：接受的 ID 只有同时通过 `matched_in_range.push` 才被记入结果；若接受但区间或容量没通过，只有距离不超过导航界限才能入队；若拒绝但导航合格，则入队而不接纳；二者均否的点不进入该次后续前沿。拒绝点是 `Decision::into_inner()` 取得原本 ID 后入队，不能留一个没有图内身份的占位值。导航邻域半径始终是外半径乘 `range_slack`，不是内径乘 slack，也不是把谓词计成距离。`matched_in_range` 照常保留前批的接纳，第二轮的 `InRange` 通过 pushes 接入；容器不自动按距离重排本轮新点。

### 五、射线式说明与现实调度之间的区别

示例图把访问过程画成一条路径，便于把一次接受和四次拒绝对应坐标。实际 `expand_beam_filtered` 的返回次序、邻接遍历次序和比较调度并未被标准规定为线性次序；某个 ID 在图上连接它也不能说明会被哪批邻点回调。`visited` 和 `NotInMut` 会避免走回已访问的边，目标是减少重复工作；当前批外圈通过与否不会改变“把接受的 ID 加入结果”的判断，代码没有为未通过谓词的 ID 再创建一条独立的目标结果列表。

比较计数与跳数由批次输出数和束长累加。`capacity` 只给邻域临时向量预留空间，不能当实际退回或比较了多少条。对 `Decision::Reject` 标记的继续探索，需要看它是否进入下一批束，而不是按“过滤掉”一词推导它已经从访问序列消失。

`FilteredRange` 和过滤器结构，不提供免费改写过滤成本的开关。比较范围、导航与交付三个预算，能把“资格很少所以慢”说清楚；若要比较自动窗口与另一种存储策略，须先说明各自收到的样本和计的是什么，不能只把某次延迟归为命中率。
 
### 六、达到上限的后果

`InRange` 的 `max_returned` 决定结果缓冲是否还接得下。它在进入批次和再推一个邻居时检查；初轮与后轮使用同一个容量概念，但初轮生成接受列表、二轮增加新接纳并接力路由。导航窗口 `scratch.best` 则决定还要展开哪些位置；不能从资格命中多少直接补出它。接受容器已满时，可用的拒绝点也可能不再展开；导航池窗口变化却不等价于过滤决定撤销，区别应从两个容器各自的使用位置判断。外围张力和容量结合，正是实际成本区别于采样模型的原因。

<figure class="wiki-viz" data-viz="diskann-filter-selectivity" data-kind="matrix-grid" data-title="接受率的教学矩阵：比较数约等于所需命中数除接受率，选中一格可切换分母说明（非实测）"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-filter-selectivity.html" title="接受率的教学矩阵：比较数约等于所需命中数除接受率，选中一格可切换分母说明（非实测）" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一次操作里数据怎么变

假设资格只接受带星标的点，外半径 `R=0.6`、内径 `I=0.1`、导航上限 `N=0.9`、`starting_l=4`、`initial_slack=1.0`，不设交付上限。首轮候选 A、B 不带星标，C、D、E 带星标，距离分别是 0.18、0.30、0.40、0.78、0.12。可以按教学顺序安排为：首轮从 `scratch.best` 看见并导航 A、B、C、D、E；`matched_results` 只记 C、D、E。接受列表进入内区间后，只有 C、E 留在 `matched_in_outer_range`，D 留给融合后的导航源；不带内径地纳入 A、B、C、D、E，`in_outer_range` 就可能达到门槛 4。也就是说，首轮是否开始第二轮看后者及接受容量，不把 C、E 的两项接受数单独拿来判决。

假设上限为 3、无起点调整时有效限量为 3。批一取来 A、B。A 无资格且距离合适，仍进下一批；B 有资格但距离 0.93，超过 N 而不进前沿且不入结果；邻点 F 有资格且距离 0.25，写入结果和队尾。假设批二的种子带来 G（拒绝，距离 0.50）、H（拒绝，距离 0.40）、I（接受，距离 0.07）、J（接受，距离 0.56）；G、H 仍能在导航条件下成为后继，I 因内径被结果容器拒绝，J 接纳并入队。若此刻结果中已经有 C、E 两个命中，则 J 恰好凑成三项，`matched_in_range` 满载；批内剩余候选不再按循环继续展开。已入结果的前三项保留，前沿中没弹出的旧项不再自动交付。

如果上限取 2 而非 3，则 F 与 J 得以入结果，而针对后一接收项的预算已经耗尽；G、H 虽还能入前沿，主循环却不再为它们展开工作。这说明结果侧的上限不只决定最后能看多少项，还会重排后续可达的邻域，在谓词严格时尤其影响“多找几个”的代价。`SearchStats::result_count` 则反映最后后处理写出的数量，不应无条件等于容量；如果该后处理特意按起点做排除，它就描述处理后的交付数，不可混成图内完整命中数。普通范围的前沿是普通访问器给的点，过滤版本每次都会携带此谓词的决策；同一套可见例程读起来形近，差别集中在是否保留拒绝 ID 以及停止看的是哪一列。

## 关键取舍

最简单的过滤理解是尽量避免访问不符合资格的点，然而本过滤范围实现刻意保留它们作桥，避免在某个不合格点处截住所有后继。这样做把资格从结构裁剪变成逐邻点判定。如果资格与查询有关，同一枚 ID 可在这个查询接受、下一个查询拒绝，就不能按节点标签静态删图。通过谓词不等于实际交付，但范围优化不提供近似的低成本存在性证明。

源码的内联过滤实现另有 `AdaptiveL`，但 `FilteredRange` 自己调用助手时传 `None`，所以不能把阈值、倍增样本与上限参数直接归到 `FilteredRange` 身上。这里所谓换策略，具体要先判断过滤访问器的能力与标量规模：低选择率点借图分布会迅速增加访问邻域，动态窗口是相关实现的一种办法，另建资格感知索引则是其他架构选择。数学健康估算不能替代验证图是否真的到达某个命中的邻点。对比看吞吐与命中率，而不是只问最终计数是否等于平均值。

## 边界与常见误解

- **谓词不匹配不等于半径不匹配。** 导航范围外的拒绝点仍可能作为邻域来源被上层考虑；是否进入下一跳要看导航界限与路由逻辑。被内半径排掉的接受点也可留在导航前沿，因此“结果的近端留白”不代表路径也近端留空。批级的满状态还可以让本来有用的邻点无法继续；这一条和两种过滤判断需要分别诊断。
- **谓词通过不等于最终交付。** `is_match` 只映射 `Decision`，还需通过内区间、达到前点筛选并对上后处理策略；首轮与二轮的「外环」与「范围接受」不是同一个列表；初轮筛查只在结果侧套用内径，二轮种子则避开这个排除。
- **本页不是始终全量枚举。** 低选择率是成本放大的原因和更换查询策略的线索；允许通过被拒点并非准确率证明。`cmps`、`hops` 来自实际搜索累加；若要看延迟还需注意值和计量的单位，不用教学质量矩阵声称任何比重都必成倍变慢。面对真正很少见的资格，也不要照字面认为总可以沿拒绝点走到任何存在图路径的目标。拒绝点自身已属于图导航，它若未被展开则后继无从经此调度；图中还可能存在预算截断，单个资格命中即可接受不足以说明全局覆盖。
- **这个对象不自动重建索引。** `is_match` 每次判断资格；`DataProvider`、搜索访问器与后处理仍决定图 ID 能否转换到对外编号。交付存在额外可能需要的外部表示，不能从结果数替你补出不存在的标签或载荷。

## 源码落点

- [FilteredRange 入口与两轮判断](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/filtered_range_search.rs#L31-L247)：参数包装、接受集合、导航种子。
- [过滤前沿的接受与拒绝分支](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/filtered_range_search.rs#L253-L321)：`expand_beam_filtered`、满状态、对外前台收集。
- [内联过滤的首轮留存](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/inline_filter_search.rs#L172-L345)：两个列表与可选 `AdaptiveL`。
- [标签适配器及决策枚举](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/ext/labeled.rs#L42-L190) 和 [glue::Decision](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/glue.rs#L314-L367)。

## 参考

- [过滤范围测试的按模筛选示例](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/test/cases/filtered_range_search.rs#L65-L83)：`DivisibleByFourFilter` 展示谓词有真实的部分接受能力。
- [过滤路径的测试说明](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/test/cases/filtered_range_search.rs#L85-L95)：即使总是接受，两页的初轮接受列表也不能假定与无过滤完全一致。

## 与主核 / AI 的关系

带资格的附近记录查询，常用于知识库的主题和环境筛选、带权限或来源标记的证据检索。和数据库谓词思想相通的点是：先保属性和资格，再由查询决定交付；不能因为索引中没有符合项就删去可供其余查询走的桥点。AI 代理更适合把“走过了哪些不匹配节点”“铺了多少比较”“最后留下多少结果”分开观测，并在极低命中率时切换策略或增加预算。通用查询实现的可控性能，需要实验说明不同资格分布下的召回与延迟，而非只在平均值上宣称过滤免费。
