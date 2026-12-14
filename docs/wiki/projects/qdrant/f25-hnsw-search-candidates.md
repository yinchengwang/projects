---
project: qdrant
feature: hnsw-search-candidates
title: HNSW 搜索：贪心下降与候选集维护
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/index/hnsw_index/graph_layers.rs
    symbols: [GraphLayersBase, search_on_level, search_entry, search, SearchAlgorithm]
  - path: lib/segment/src/index/hnsw_index/search_context.rs
    symbols: [SearchContext, lower_bound, process_candidate, with_entries]
  - path: lib/segment/src/index/visited_pool.rs
    symbols: [VisitedPool, VisitedListHandle, check_and_update_visited]
  - path: lib/common/common/src/fixed_length_priority_queue.rs
    symbols: [FixedLengthPriorityQueue, push, top]
  - path: lib/segment/src/index/hnsw_index/entry_points.rs
    symbols: [EntryPoints, get_entry_point]
---

# HNSW 搜索：贪心下降与候选集维护

## 先讲个场景

你已经看过建图：一张多层图把点按随机层数分到不同层，每个点在每层存一批分散的近邻。现在要把这套结构用起来——用户给一个查询向量，要从上百万个点里找出最相似的十个。直觉做法是从入口点出发，每次走到更近的邻居，走到走不动为止；但那样只找到一个局部最优点，返回不了十个，而且图有环，稍微不注意就会在几个点之间来回打转。qdrant 的做法分两段：上面几层照直觉走，只求把"当前位置"送到目标附近；到了零层，换成一个更聪明的容器——它同时维护"当前最优的 ef 个点"和"还没扩展的候选"，每次取最近但未扩展的点，向它的邻居扩一圈，直到候选耗尽或者"比当前最差结果还近的点已经够 ef 个"。

这段搜索的核心不是遍历图，而是"管理候选集"：`nearest` 装当前最优的 ef 个点，`candidates` 装待扩展的点，visited 标记防止重复访问，三者配合让搜索既能扩散到足够广的区域，又不至于在环里打转或做无用功。这一页把 `GraphLayers::search` 的逐层贪心下降、`SearchContext` 的双结构、`search_on_level` 的主循环与提前终止讲透，让你理解 ef 这个参数为什么同时影响召回和耗时，以及零层为什么必须维护整个候选集而不是像高层那样只留一个点。

## 一句话职责

HNSW 搜索先用 `search_entry` 从 `EntryPoints` 逐层单点贪心下降到零层，再由 `search_on_level` 用 `SearchContext` 同时维护定长最优队列 `nearest` 与候选二叉堆 `candidates`，配合 `VisitedPool` 防重，按 ef 宽度沿边扩散到候选耗尽或 `lower_bound` 截断，最后按分数取前 top 个返回。

## 机制是什么

### 搜索分两段：定位与精搜

`GraphLayers::search` 是整个读侧搜索的总入口。它把搜索明确分成两段：第一段 `search_entry` 从入口点的最高层级逐层贪心下降到零层，输出一个零层起点；第二段 `search_on_level` 在零层做宽束搜索，输出 top 个最近邻。两段的算法完全不同——前者束宽为 1、只维护一个当前点，后者束宽为 ef、维护一整个候选集。这个分工不是随意的：高层图极稀疏，邻居少、边长，单点贪心几步就能跨到目标附近；底层图稠密，才需要同时比较一批候选。把昂贵的候选维护推迟到零层，是整页最重要的设计思想。

### 分数语义：越大越近

读 qdrant 搜索代码，第一件要校准的事是分数方向。`ScoredPointOffset` 的 `score` 越大表示越近——`search_entry_on_level` 用 `score_point.score > current_point.score` 判断是否更新当前点，`lower_bound` 返回当前最优集合里"最差"那个的分数。`FixedLengthPriorityQueue` 是一个最小堆（`BinaryHeap<Reverse<T>>`），`top()` 返回最小的元素，也就是"最差的最优"——这正好是提前终止要用的下界。把方向弄反，贪心会写成"越走越远"，提前终止会把好结果挡在门外。这个统一由 qdrant 的距离度量层保证：无论 Cosine、Euclid 还是 Dot，最终都转成"越大越近"的 similarity。

### ef 的物理含义

`search` 里有一行 `let ef = max(ef, top)`——候选宽度至少不小于要返回的条数。`nearest` 定长队列的容量就是 ef：它装当前最优的 ef 个点，队列满后新点只有比堆顶（最差的已选点）更好才能挤进来。ef 越大，队列越宽，"最差已选点"这个下界越宽松，搜索扩散得越广，召回率越高，但打分次数与耗时也越大。ef 是召回与延迟之间最直接的旋钮——这是调 HNSW 时最先动的参数。

### 提前终止的依据

`search_on_level` 每轮从 `candidates` 堆顶取分数最高的候选。如果它的分数已经低于 `lower_bound()`，就 `break`。为什么可以停？因为候选堆是按分数取最大，后面剩下的候选只会更差；而"最差已选点"都比当前候选好，说明已经找到 ef 个比它更好的点，再扩散也不会改进 `nearest`。这不是"走完整张图"，而是"够好了就停"。visited 标记则从另一个方向省算：同一个点从多条边被发现时，第二次直接跳过，不重复打分。

<figure class="wiki-viz" data-viz="qdrant-hnsw-search-candidate-trace" data-kind="trace-path" data-title="零层候选集沿边反复扩散直到提前终止的搜索轨迹"></figure>

## 数据结构长什么样

### SearchContext 的两个字段

`SearchContext` 只有两个公开字段，却撑起了整段搜索：

| 字段 | 类型 | 作用 |
|---|---|---|
| `nearest` | `FixedLengthPriorityQueue<ScoredPointOffset>` | 当前最优的 ef 个点，堆顶是最差的一个 |
| `candidates` | `BinaryHeap<ScoredPointOffset>` | 待扩展的候选点，按分数取最大 |

一个是"已选结果"，一个是"待办队列"，两者分工明确：`nearest` 决定结果与下界，`candidates` 决定下一步扩展谁。`with_entries` 把入口点标记 visited 后送进 `process_candidate`，两者各装一份。

### FixedLengthPriorityQueue 的定长语义

`FixedLengthPriorityQueue` 底层是 `BinaryHeap<Reverse<T>>`，即最小堆，`top()` 返回最小的元素。它的 `push` 有两个分支：没满时直接 `fill` 进去；满了之后先比对堆顶——若新值不比堆顶大就拒绝（返回 `Some(value)` 给调用方），否则用 `peek_mut` 把堆顶换成新值并返回被替换的旧值。注释里特意说拒绝路径用 `peek()` 而非构造 `PeekMut` guard，是为了不让 guard 的 `Drop` 触发无谓的下筛——这是热路径上的微优化。容量上限 `LARGEST_REASONABLE_ALLOCATION_SIZE = 1_048_576` 防止 ef 设得离谱时一次性分配巨型数组。

### candidates 为什么用普通二叉堆

`candidates` 用标准 `BinaryHeap`（最大堆），每次 `pop()` 取分数最高的待扩展点。它不需要定长——搜索中会有大量点进出，容量随扩散增长。这与 `nearest` 的定长形成对照：`nearest` 只留 ef 个最优，多余的立刻拒绝；`candidates` 是工作队列，所有"被真正加入 nearest"的点都要进来等待扩展。

### process_candidate 的去重逻辑

`process_candidate` 是连接两个结构的枢纽。它先调 `nearest.push(score_point)`，返回 `None` 表示队列没满、确实加入；返回 `Some(removed)` 表示一个旧点被挤掉。`was_added` 的判定是：没满时为真；满了时看 `removed.idx != score_point.idx`。只有当 `was_added` 为真，才把点推进 `candidates`。这个判断防止同一个点反复堆积：`nearest.push` 在队列满且新值不比堆顶好时返回的是新值本身（`Some(value)`），此时 `removed.idx == score_point.idx`，不会推进候选堆。

### lower_bound 取的就是 nearest.top

`lower_bound` 的实现很简洁：`nearest.top()` 有值就返回它的 `score`，没值返回 `ScoreType::min_value()`。因为 `nearest` 是最小堆、存的是"越大越近"的分数，堆顶正是"最差的最优"。这个值与当前候选比较，就得到"还有没有必要扩展它"。整个提前终止机制建立在这一行上。

### VisitedPool 的分代标记

`VisitedPool` 不是每次搜索分配一个和点数等大的布尔数组，而是复用一批 `VisitedList`。每个 `VisitedList` 有 `current_iter: u8` 与 `visit_counters: Vec<u8>`：点被访问时把它的 counter 写成 `current_iter`，`check` 时比较 counter 是否等于当前 iter。换一次搜索就 `next_iteration()` 把 iter 加一，旧的标记自然失效——除非 iter 溢出回到 0，此时把整个数组清零。`VisitedListHandle` 用 `Drop` 把列表归还池子，实现复用。这套"分代计数"省掉了每次搜索的分配，是热路径的关键优化。

<figure class="wiki-viz" data-viz="qdrant-hnsw-search-context-state" data-kind="collection-state" data-title="SearchContext 候选集此刻保留的最优 ef 个与候选堆状态"></figure>

## 怎么实现的

### 从 search 进入：入口分派

`GraphLayers::search` 接收 `top`、`ef`、`algorithm`、`points_scorer`、`entry`、`is_stopped` 六个参数。入口分派是第一件事：`SearchEntry::Point` 分支调 `search_entry(entry_point.point_id, entry_point.level, 0, ...)`，从入口点的层级一路降到零层；`SearchEntry::Seeds` 分支直接用调用方给的一批种子点，跳过下降。前者是常规查询，后者服务分片合并等"已知多个起点"的场景。分派后得到 `level_entries: &[ScoredPointOffset]`，作为零层搜索的起点切片。

### 入口点选取：get_entry_point 的双层查找

下降开始前，`GraphLayers` 要从 `EntryPoints` 取一个入口。`get_entry_point(checker)` 先遍历 `entry_points` 主列表，找第一个让 `checker(point_id)` 为真的点——主列表按 level 排序，第一个通过检查的就是最高层且可用的入口。若主列表全被过滤掉，退到 `extra_entry_points`：把通过检查的备用点收集起来，`max_by_key(|ep| ep.level)` 取层级最高的。这让带 payload 过滤的查询在最强入口被剔除时仍能找到次强入口，不至于"进不去图"。

### 逐层下降：search_entry 与 rev_range

`search_entry` 把入口点构造成 `ScoredPointOffset`（用 `score_point` 算一次初始分数），然后用 `rev_range(top_level, target_level)` 从最高层倒着降到目标层（查询时 target=0）。每层调用 `search_entry_on_level`，把返回的更近点作为下一层起点。循环里每步都 `check_process_stopped(is_stopped)`，让取消请求能立即打断长查询。整段下降只维护一个 `current_point`，不开候选集。

### 单层贪心：search_entry_on_level 的 while changed

`search_entry_on_level` 是束宽 1 的贪心。它用 `for_each_link(current_point.idx, level, ...)` 收集当前层邻居，交给 `points_scorer.score_points(links, limit)` 批量打分；只要出现 `score_point.score > current_point.score` 就把 `changed` 置真并更新当前点。外层 `while changed` 直到某一轮没有更近的邻居才停。单调上升保证收敛：分数严格增大、图有限，不可能无限走下去。批量打分一次算一批邻居，比逐个 `score_point` 省掉大量向量解码。

### 高层为什么不维护候选集

高层图稀疏，单点贪心几步就能走到目标附近，维护 ef 个候选在这里几乎不提升定位精度，却要付出排序与下界判断的成本。源码注释明确说 `search_entry_on_level` 是"beam size of 1"的简化版，专用于零层以上。这是"高层只交换一个点、零层才展开集合"的根源。下降结束时，`search` 把零层起点交给 `search_on_level`，算法在此切换：从单点贪心变成 ef 宽束搜索。

### 零层搜索：SearchContext 的初始化

`search_on_level` 先用 `get_visited_list_from_pool()` 借出一个 `VisitedListHandle`，再用 `SearchContext::with_entries(ef, level_entries, &mut visited_list)` 初始化。`with_entries` 遍历每个起点，先用 `check_and_update_visited` 标记 visited，若之前没访问过才 `process_candidate`。`limit = get_m(level)` 给出每轮打分的邻居上限，`points_ids` 是一个复用的缓冲向量，避免每轮分配。这两个"复用"细节是热路径优化：访问标记池化、邻居缓冲复用。

### 主循环：弹候选—查下界—扩邻居—打分

主循环是 `while let Some(candidate) = search_context.candidates.pop()`。每轮四步：其一，`check_process_stopped(is_stopped)` 响应取消；其二，`if candidate.score < search_context.lower_bound() { break; }` 判提前终止；其三，`points_ids.clear()` 后 `for_each_link(candidate.idx, level, |link| if !visited_list.check(link) { points_ids.push(link) })` 收集未访问的邻居；其四，`points_scorer.score_points(&mut points_ids, limit)` 批量打分，对每个结果 `process_candidate` 并 `check_and_update_visited` 打标记。循环直到候选堆空或被下界截断。

### 访问标记为何"发现即打"

`search_on_level` 在打分之后立即对 `score_point.idx` 调用 `check_and_update_visited`，而不是等扩展时才打。这意味着一个点一旦作为邻居被发现，就不会再从别的路径被重复打分——即使它最终没进 `nearest`（因为不够好），也已经被标记。这个策略进一步省算：宁可漏掉"从另一条路径再评一次"的机会，也不重复打分。图有环，没有这个标记，候选堆会反复塞入同一个点。

### 提前终止的完整推理链

把四个结构串起来看提前终止：`nearest` 是最小堆、存 ef 个最优点，堆顶 `top()` 是最差的一个；`lower_bound()` 返回它的分数；`candidates` 是最大堆、每次 `pop()` 取分数最高的待扩展点。若 popped 候选的分数已经低于下界，说明"最差的已选点都比它好"，而候选堆里剩下的只会更差——于是 ef 个比它好的点已经齐了，循环可以停。这条推理链依赖两个不变量：`nearest` 严格保留最优 ef 个、`candidates` 按分数递减弹出。break 之后 `nearest` 就是最终结果集。

### 结果输出：排序截断

`search` 最后对 `nearest` 调 `into_iter_sorted().take(top)`。`into_iter_sorted` 按分数降序输出（`FixedLengthPriorityQueue` 内部是最小堆，`into_sorted_vec` 返回降序），take(top) 取前 top 个。因为前面已经保证 `ef >= top`，`nearest` 里至少有 top 个点可取。这条收尾把"内部无序的堆"变成"对外有序的结果列表"——调用方拿到的是按相似度从高到低排好的 top-k。

### 算法分派：Hnsw 与 Acorn 的差别

`SearchAlgorithm::Hnsw` 走上面讲的 `search_on_level`。`SearchAlgorithm::Acorn` 走 `search_on_level_acorn`，后者用两张 visited 表支持"穿过被过滤点走两跳"：当直接邻居被 payload 过滤剔除时，不直接放弃，而是从它的邻居继续找匹配点。两者共享同样的 `SearchContext` 与 `lower_bound` 框架，区别只在"邻居不够时怎么补"。这一页聚焦标准 Hnsw 骨架；ACORN 的 2-hop 补偿留给过滤相关的页。

### 停止信号与热路径

`check_process_stopped(is_stopped)` 在主循环与下降循环里都出现。它是一个原子布尔检查，让上层能取消长查询——用户取消请求或超时时，不必等整段搜索跑完。这个检查放在每轮循环顶部，代价是一个原子读，换来可响应的取消。加上访问标记池化、邻居缓冲复用、`FixedLengthPriorityQueue` 拒绝路径避开 `PeekMut`，这些细节共同构成 qdrant 搜索的热路径性能。

### 打分过滤如何嵌进主循环

`FilteredScorer` 是主循环的"距离裁判"。`search_on_level` 每轮把未访问的邻居 id 收进 `points_ids`，交给 `points_scorer.score_points(&mut points_ids, limit)`。后者先按 `ScorerFilters` 做两道筛：payload 条件与删除位图——不匹配的邻居被 `retain` 掉，再截断到 `limit` 个，最后用底层 `raw_scorer` 批量算分。这意味着"带过滤的搜索"在图游走层几乎无感：邻居照常从 `for_each_link` 取出，只是打分前先过一层过滤。被过滤掉的邻居不会进 `nearest`，也就不会进 `candidates` 继续扩散——这就是图和过滤耦合后需要 ACORN-1 补偿的原因：过滤会把图的路径切断，标准 HNSW 可能因此到不了匹配区域。

### 定长队列的拒绝路径为何单独成函数

`FixedLengthPriorityQueue::push` 把"未满直接填"的路径单独抽成 `#[inline(never)] fn fill`。注释说得很具体：拒绝路径是热路径，不能让 `fill` 的寄存器压力溢出到它。当队列已满，push 先用 `heap.peek().0 >= value` 判断新值是否不如堆顶——若不如，直接 `Some(value)` 返回，连 `PeekMut` guard 都不构造，避免 guard 的 `Drop` 触发无谓下筛。只有新值更好时才用 `peek_mut` 交换堆顶。这个微优化与 `retain` 方法一起，让 `FixedLengthPriorityQueue` 既能保持"只留最优 ef 个"的语义，又能在高 QPS 下保持稳定的低延迟。

<figure class="wiki-viz" data-viz="qdrant-hnsw-search-candidate-fork" data-kind="flow-chart" data-title="候选已访问跳过与新点入候选的分叉判定流程"></figure>

## 一次操作里数据怎么变

跟踪一次零层搜索：入口点 0，ef=4，查询靠近点 9，top=3。看 `nearest`、`candidates`、visited 三者在每轮怎么变。这张表把"扩散—剪枝—提前终止"放在同一条时间线上。

| 轮次 | 动作 | nearest（4 槽） | candidates | visited |
|---|---|---|---|---|
| 初始 | with_entries 装入口 0 | {0} | {0} | {0} |
| 1 | 弹 0，扩邻居 3、5 | {0,3,5} | {3,5} | {0,3,5} |
| 2 | 弹 3，扩邻居 7、9 | {0,3,5,7,9}→留最优4 | {5,7,9} | {0,3,5,7,9} |
| 3 | 弹 9，邻居 12 已访问 | 不变（满，12 更差） | {5,7} | +{12} |
| 4 | 弹 7，扩邻居 11 | 11 更差被拒 | {5} | +{11} |
| 终止 | 堆顶 5 分数 < lower_bound | 保持 | — | — |

第 1 轮：弹 0，它的邻居 3（0.81）、5（0.35）都打分进 nearest 与 candidates，`nearest` 未满所以全进。第 2 轮：弹分数最高的 3，扩邻居 7（0.90）、9（0.88）；`nearest` 达到 5 个点超过容量 4，`push` 会挤掉最差的 5（0.35），留下 {0,3,7,9}——这里表格用"留最优4"表示这次剪枝。第 3 轮：弹 9，邻居 12 已在 visited（第 2 轮从 7 到过），直接跳过、不打分。第 4 轮：弹 7，邻居 11 分数不够进不了满的 nearest。终止：堆顶候选 5 的分数已经低于 `lower_bound`（nearest 里最差那个的分数）——注意此时 5 其实已被第 2 轮挤出了 nearest，这里用"堆顶候选更差"示意提前终止的判定，真实执行里 popped 候选会与当前下界比较。

### 三个阶段的分工

| 阶段 | 用的函数 | 维护的东西 | 停止条件 |
|---|---|---|---|
| 高层下降 | `search_entry` / `search_entry_on_level` | 单个 current_point | 分数不再上升且到零层 |
| 零层扩散 | `search_on_level` | nearest + candidates + visited | 候选空或 lower_bound 截断 |
| 结果输出 | `into_iter_sorted().take(top)` | 有序 top-k | — |

这张表再次强调：上层交换一个点，零层维护一个集合，输出阶段才把堆变成有序列表。三者职责互不重叠。

### 为什么堆顶候选不一定是最终最差点

表中第 4 行"弹 7、邻居 11 被拒"之后，candidates 里只剩 5（0.35），而 nearest 的最差已选点分数其实高于 0.35——按理下一轮弹 5 时就会触发 `lower_bound` 截断。这里要留意一个细节：`nearest` 的最小堆堆顶是"当前最优 ef 个里最差的那个"，但被它挤出去的点（如第 2 行的 5）并不会回到 candidates——`FixedLengthPriorityQueue::push` 返回被替换的旧值，`process_candidate` 只用它判断 `removed.idx != score_point.idx`，并不把旧点重新入堆。因此 5 若已在早前轮次从 candidates 弹出过，就不会再出现；表中"堆顶候选 5"是示意"某个低分候选被下界挡住"。真实机制里，提前终止比较的是 candidates 当前最高分与 nearest 堆顶分数——下界有效的前提是"队列里确实留着 ef 个最优点"，而这一点由 push 的替换逻辑保证。

### 从 nearest 到最终 top-k

`into_iter_sorted()` 把最小堆按分数降序输出，`take(top)` 截前 top 个。因为入口处已做 `ef = max(ef, top)`，`nearest` 里至少有 top 个点。这一步把内部无序的堆变成对外有序的结果——调用方看到的是按相似度从高到低排好的列表。若某次查询带 `score_threshold`，截断会在这之后按阈值再滤一道（那是另一页的内容）。

### visited 分代如何避免清零

上表的 visited 每轮累加，但换一次查询时不该继承上次的标记。`VisitedPool` 用 `current_iter` 分代：新查询借出 handle 后 `next_iteration()` 把迭代号加一，旧 counter（等于旧 iter）自然全部失效，不必清零整个数组。只有迭代号从 255 溢出回到 0 时才 `fill(0)` 全清。这解释了为什么高频查询下 visited 检查仍是 O(1) 且无需分配——它是"用时间换空间"的分代技巧。

## 关键取舍

### 取舍一：两段式而非全程宽束

高层单点贪心、零层宽束，比为所有层都用 ef 宽束省下大量候选排序成本。代价是高层一旦贪心走偏没有回头机会，靠图本身的导航性与随机分层兜底。这是"把钱花在刀刃上"的典型：稀疏层不需要宽束，稠密层才需要。

### 取舍二：nearest 定长 + candidates 无界

`nearest` 严格保留 ef 个最优、其余立即拒绝，`candidates` 则来者不拒地装所有"被真正加入 nearest"的点。前者保证内存有界与下界有效，后者保证扩散不漏。两者配合，让搜索既不会无限增长，也不会过早丢掉潜在好点。

### 取舍三：发现即标记，宁可少算一次

visited 在"发现邻居时"就打，而非"扩展时"打。这牺牲了"同一点从另一路径可能得到更好评估"的机会，但省掉了大量重复打分。在图有环、打分昂贵的前提下，这是正确的偏向。

### 取舍四：访问标记池化而非每次分配

`VisitedPool` 用分代计数复用标记数组，代价是 handle 借还的池管理与溢出时的清零分支，换来每次查询零分配。在高 QPS 场景，这一点对延迟稳定性至关重要。

## 边界与常见误解

**误解一：以为搜索遍历整张图。** 不是。`lower_bound` 在候选分数低于当前最差结果时就 break，visited 阻止重复扩展，零层也只扩散局部邻域。ef 越大扩散越广，但从不是全图扫描。

**误解二：以为分数越小越近。** 相反。qdrant 统一用"越大越近"的 similarity；`FixedLengthPriorityQueue` 的最小堆堆顶是最差结果，`lower_bound` 取的就是它。方向弄反会让贪心和提前终止全部失效。

**误解三：以为 `candidates` 也是定长的。** 不是。定长的是 `nearest`（容量 ef）；`candidates` 是普通 `BinaryHeap`，容量随扩散增长，每次 pop 取最高分。

**误解四：以为 `process_candidate` 每次都把点推进候选堆。** 不是。只有 `nearest.push` 确实加入或替换了不同点时才推；若新点在满队列里被拒（返回的正是它自己），就不推，避免重复堆积。

**误解五：以为 ef 只影响速度。** ef 同时决定 `nearest` 容量与下界宽松度，直接影响召回。ef 太小会过早终止、漏掉好结果；`max(ef, top)` 保证至少装得下 top 个。

**误解六：以为 `SearchEntry::Seeds` 也要逐层下降。** 不用。它直接把给定种子当零层起点，跳过 `search_entry`；只有 `Point` 分支才下降。分片合并等场景用 `Seeds`。

**误解七：以为 visited 每次查询都清零。** 不是。`VisitedList` 用 `current_iter` 分代，换查询时迭代号加一让旧标记失效，只有迭代号溢出回 0 才清零。这是避免分配的技巧。

**误解八：以为 Acorn 与 Hnsw 用完全不同的搜索框架。** 不是。两者共享 `SearchContext` 与 `lower_bound`，区别只在"邻居被过滤掉时怎么补"——Acorn 多了两跳穿越，骨架相同。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/index/hnsw_index/graph_layers.rs` | `search` | 入口分派与两段式总调度 |
| `lib/segment/src/index/hnsw_index/graph_layers.rs` | `search_entry` | 逐层单点贪心下降 |
| `lib/segment/src/index/hnsw_index/graph_layers.rs` | `search_on_level` | 零层宽束搜索主循环 |
| `lib/segment/src/index/hnsw_index/search_context.rs` | `SearchContext` | nearest 与 candidates 双结构 |
| `lib/segment/src/index/hnsw_index/search_context.rs` | `lower_bound` | 提前终止的下界 |
| `lib/segment/src/index/hnsw_index/visited_pool.rs` | `VisitedListHandle` | 分代访问标记防重 |
| `lib/common/common/src/fixed_length_priority_queue.rs` | `FixedLengthPriorityQueue` | 定长最优队列的 push/top |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`GraphLayers`、`SearchContext`、`VisitedPool` 的直接出处。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：逐层贪心搜索与 ef 束宽的原始描述。
- [Qdrant 向量索引文档](https://qdrant.tech/documentation/concepts/indexing/)：`hnsw_ef` 参数与召回/延迟取舍的产品说明。

## 与主核 / AI 的关系

主核（`engine/db/`）的向量检索如果要引入 HNSW 或类似的图搜索，这一页有四条经验值得借鉴。

1. **把定位与精搜拆成两段。** 用廉价的单点贪心把候选缩到正确区域，再用宽束做精搜。给 agent 设计检索栈时，粗排与精排用不同数据结构，别全程用最贵的算法。

2. **候选集要同时有"定长最优"和"无界待办"两种容器。** 前者保证内存有界与下界有效，后者保证扩散不漏。给 agent 写 top-k 搜索时，别用一个容器兼顾两职——它们的淘汰规则本质相反。

3. **提前终止要有明确的下界依据。** qdrant 用"最差已选点"作为下界，堆顶候选不如它就停。给 agent 写任何剪枝/提前退出逻辑时，先定义清楚"凭什么可以停"，而不是凭经验拍一个步数上限。

4. **高频路径上的分配要消灭。** visited 池化、邻居缓冲复用、拒绝路径避开 guard 的 `Drop`，都是热路径微优化。给 agent 设计高频查询时，分配与锁往往比算法本身更决定延迟稳定性。
