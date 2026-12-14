---
project: usearch
feature: best-first-walk
title: Best-first 图游走：候选队列与提前停止
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/basic/ram_index.hpp
    symbols: [scored_node, closer_t, further_t, traversal_context, expand_frontier_, rank_round_, search_around_, round_radius_, sample_landmarks_]
  - path: include/usearch/utilities/ram_buffers.hpp
    symbols: [max_heap_dary, sorted_buffer, top, erase_below]
  - path: include/usearch/utilities/types.hpp
    symbols: [default_expansion_factor, traversal_stats_t, connectivity_32_k]
---

# Best-first 图游走：候选队列与提前停止

## 先讲个场景

你在一个有上百万节点的近邻图里查一个向量。最笨的办法是把所有节点算一遍距离再排序——准确，但百万次距离计算换来一次查询，线上根本扛不住。图索引的承诺是「只走一小部分节点就能逼近全局最近邻」。可「走一小部分」到底怎么走才既快又准？

如果你按广度优先一层层铺开，会浪费大量距离计算在与查询明显无关的节点上；如果你只看当前最近节点的邻居，又容易陷进一个局部洼地，错过图另一头更近的簇。usearch 的做法是**按距离决定下一步扩展谁**：手里始终握着一批已评分的候选，每次挑距离最近的那个去展开它的邻居，新发现的节点按距离插入候选；当候选已经攒满、而待扩展队列里最近的那个都已经比候选里最远的还远时，就按图搜索的近似判据提前收工。这就是 best-first（最佳优先）游走加提前停止。

真正让人困惑的是两个细节。第一，游走里同时存在两个容器，一个按距离升序排、一个按距离优先出队，它们的比较器方向正好相反，却装着同一批节点ID——为什么要这样设计？第二，停止条件不是「队列空了」，而是「待扩展的最优点比候选里最差点还差」。这是 best-first 图搜索的经典近似判据：它假设继续展开比当前最差候选还远的节点无益于 Top-k，于是提前收工。它是启发式而非严格保证——正因为如此，usearch 与 HNSW 一样属于近似最近邻，召回要靠把 `expansion_factor` 调宽来补。这一页就把 `basic/ram_index.hpp` 里从 `traversal_context` 到 `search_around_` 的这条主干拆开，讲清两个容器、每一轮的展开与排名、提前停止的判据与它的假设，以及 `expansion_factor` 这个旋钮究竟调的是什么。

<figure class="wiki-viz" data-viz="usearch-best-first-dual-heaps" data-kind="collection-state" data-title="results 有序缓冲与 frontier 距离优先堆：两个方向相反却共享同一批节点的容器"></figure>

## 一句话职责

`search_around_` 用一次批量度量把「播种—扩展—评分—排名」压进一个循环：`traversal_context` 里的 `results`（按距离升序的 `sorted_buffer`，`top()` 是最远候选）保存当前最优的一批节点，`frontier`（以 `further_t` 比较的八叉堆，`top()` 是距离最近的待扩展点）决定下一个展开谁；`expand_frontier_` 每轮展开堆顶节点的邻居并批量暂存评分，`rank_round_` 把评分结果按距离写回两个容器，当 `results` 攒满 `expansion_factor` 且堆顶节点已不优于最远候选时停止。`expansion_factor` 控制候选宽度，默认由 `default_expansion_factor(connectivity) = connectivity × 2` 派生。

## 机制是什么

### 它解决什么

**把「搜多少」从固定步数变成质量驱动的判据。** 图游走如果按固定跳数停止，就必须在「跳数设小漏召回」与「跳数设大费延迟」之间二选一。best-first 把停止权交给数据本身：当待扩展队列里最好的那个节点都已经比候选集里最差的还远，源码就认定继续走无益于 Top-k，于是收工。这个判据是图搜索的近似假设——它不依赖图的层数或度数，只依赖「候选已满」与「距离单调」两条前提，而后者并非严格成立，所以调窄宽度会掉召回。

**把距离计算批量化。** usearch 的距离度量不是一次算一个，而是 `reset` / `push` / `drain` 三段式：一轮里把所有待评分节点 `push` 进度量的暂存区，再一次 `drain` 出整批距离。`expand_frontier_` 在一轮里把多个 frontier 节点的邻居合并到 `staged_ids` 统一评分，度量内部可以按标量类型、量化等级打包成 SIMD 指令。游走的「最佳优先」语义与度量的「批量 scoring」因此能同时成立。

**把失败的游走变成可观测的降级，而不是崩溃。** scratch 空间不够、度量拒绝暂存、节点尚未接线——这些情况都不抛异常，而是把游走提前结束，并在 `traversal_stats_t` 里累加 `saturated_walks`、`computed_distances`、`visited_members`。调用方据此判断这次排名是不是被 scratch 截断，而不是图里真的没有更近的点。

### 它不解决什么

它不是多层 HNSW 的逐层下降。这份源码里没有 `entry_point`，节点靠状态字里的 `wired_k` 由插入方发布，搜索从随机播下的 landmark 出发；把这条游走讲成「从顶层入口逐层下降」是对源码的误读。它也不保证找到全局最近邻——`expansion_factor` 有限、候选满后半径收紧，都属于近似搜索的取舍。它不替调用方重排结果：量化索引里游走拿到的是近似距离，注释明确要求「retrieve widely from the quantized index and rerank against the originals」，重排在上层做。

### 上下游是谁

- **上游**：`search`、`search_if`、`multiply`、`attend`、`maxsim` 共用这同一个 `fold_walk_` → `search_around_` 主干，只在 `fold` 处不同——最近邻搜索用 `dummy_fold_t`，过滤搜索用 `predicate_fold`，批算子用自己的归约器。
- **下游**：`sample_landmarks_` 负责首批种子，`expand_frontier_` / `rank_round_` 负责每轮推进，度量负责把暂存节点变成距离；三者都只读写调用方传入的 `traversal_context`。
- **邻居**：插入路径的 `add_neighbor_candidates_` 也调 `search_around_`，但把准入规则从「快照水印」换成「放宽到已接线在前批次的节点」，所以同一套游走同时服务于搜索与建图。

## 数据结构长什么样

### 一个候选，两个比较方向

`scored_node` 只存 `node_id` 与 `distance` 两个字段，却带两个比较器。`closer_t` 按距离升序（`first.distance < second.distance`），给候选集用；`further_t` 按距离降序（`first.distance > second.distance`），给 frontier 用。同一个结构体、两种排序方向，是理解整个机制的钥匙。

### `traversal_context` 里的六个工作区

```cpp
using results_array_t  = sorted_buffer<scored_node, closer_t, scored_allocator_t>;
using frontier_queue_t = max_heap_dary<8, scored_node, further_t, scored_allocator_t>;
using visited_set_t    = growing_hash_set<node_id_t, std::hash<node_id_t>, visits_allocator_t>;
// results:   已评分、按距离升序，top() 是最远候选
// frontier:  待扩展、按距离优先，top() 是最近待扩展点
// visited:   已精确检查过的节点，永不丢失
```

`results` 是 `sorted_buffer`，`top()` 返回 `elements_[size_ - 1]`，也就是当前这 `expansion_factor` 个候选里**距离最大**的那个。`frontier` 是 arity 为 8 的 `max_heap_dary`，配合 `further_t` 后，堆顶 `elements_[0]` 是**距离最小**的待扩展点——名字叫「max-heap」是相对比较器而言的，实际出队的是最近节点。`visited` 是精确哈希集合，一旦某节点被评分就插入，之后永不重复评分。三者加上 `staged_ids`（一轮暂存的ID）、`staged_distances`（一轮的距离输出）、`selected_neighbors`（选择器输出）构成游走的全部工作区。

| 容器 | 类型 | 比较器 | `top()` 是谁 | 容量 |
|---|---|---|---|---|
| `results` | `sorted_buffer` | `closer_t` | 最远的已评分候选 | `expansion_factor` |
| `frontier` | `max_heap_dary<8>` | `further_t` | 最近的待扩展点 | 无硬上限，可 `erase_below` 裁剪 |
| `visited` | `growing_hash_set` | 哈希 | 无（只查 contains） | 随游走增长 |
| `staged_ids` / `staged_distances` | `growing_buffer` | 无 | 一轮批量评分的输入输出 | `round_capacity` |

### `round_capacity` 与 `filling_nodes` 的关系

一轮展开多少节点不是随手定的：`filling_nodes = divide_round_up(expansion_factor, connectivity)`。候选宽度除以每节点度数再向上取整，得到「填满一批候选需要展开几个节点」。例如 `connectivity = 32`、默认 `expansion_factor = 64`，则每轮展开 2 个 frontier 节点，它们的邻居合起来大约填满 64 个候选槽。scratch 预留也按这个规模：`results.reserve(expansion_factor)`、`frontier.reserve(expansion_factor + round_capacity)`、`visited.reserve(expansion_factor × connectivity)`。

### `search_config_t` 只有一个旋钮

```cpp
struct search_config_t {
    std::size_t expansion_factor = 0;   // 0 表示从 connectivity 派生
};
```

零值是「交给图自己决定」：`resolved_config_` 在零值时写进 `default_expansion_factor(connectivity)`，也就是两倍数。这个结构故意做得极小——游走的宽度是唯一暴露给用户的质量/延迟旋钮，其余都由模板参数与节点度数决定。

### 为什么两个容器不合并成一个

一个自然的问题是：既然 `results` 与 `frontier` 装着同一批节点，为什么不只留一个？答案是它们回答两个不同的问题，需要两种访问模式。`results` 要随时知道「第 k 近是谁、最远候选是谁」，用于淘汰与停止判据，所以它按距离升序排好、`top()` 一次给出最远者；`frontier` 要随时知道「下一步该展开谁」，所以它按距离优先出队、`top()` 一次给出最近者。若合并成一个容器，每次都要额外维护「最远」与「最近」两个端点，还要在两者之间反复切换排序方向。拆成两个后，两个问题都变成 O(1) 的 `top()`，代价只是同一节点存两份——在 `expansion_factor` 只有几十的量级上，这份冗余可以忽略。

### scratch 是线程私有的复用缓冲

`traversal_context` 由调用方持有、每线程一份，六个工作区在构造时用分配器绑定好。每次查询开头 `clear()` 只是把 `size_` 归零，不释放内存；`reserve` 发现容量够就什么也不做。这意味着第一次查询承担分配成本，之后反复查询零分配。这也解释了为什么 `expand_frontier_` 在预留失败时不抛异常——scratch 是调用方给的资源，游走只能「尽力而为」，预留不够就记 `saturated_walks` 并收工。

<figure class="wiki-viz" data-viz="usearch-best-first-trajectory" data-kind="trace-path" data-title="一次查询从播种到收敛的扩展轨迹：每轮只展开堆顶节点的邻居"></figure>

## 怎么实现的

### 第一步：`search` 把活交给 `fold_walk_`

带 `fold` 的 `search` 重载只有一行：`return fold_walk_(query, metric, fold, context.results, context, config)`。普通 `search` 则传一个 `dummy_fold_t`。`fold_walk_` 先根据同步模式取水印：并发模式下原子加载 `last_visible_id_`，标记/独占模式下还要用 `shared_mutex_.snapshot()` 进出各探一次，失败就返回 `contended_k`。水印把整趟游走钉在同一个可见性快照上——游走只会定位水印以下的节点。

### 第二步：`fold_walk_below_` 清空工作区并定宽

进入 `fold_walk_below_` 后，先算 `widest_list = connectivity()`（图记录的最宽度数），再用 `resolved_config_({config.expansion_factor}, widest_list)` 把零宽派生出来，然后 `reserve_traversal` 一次性把六个工作区预留好。接着清空 `results`、`frontier`、`visited`——注意每趟查询都从干净的工作区开始，但 `traversal_context` 本身是线程复用的，缓冲区不会重新分配。最后调用 `search_around_`，传入 `snapshot_admission_t`。

### 第三步：`search_around_` 的主循环只有两条分支

`search_around_` 是整条主干。它先算 `filling_nodes`，然后进 `while(true)`：如果 `frontier` 为空，就调 `sample_landmarks_` 播种并 `continue`；否则调 `expand_frontier_` 展开一轮，再根据返回值决定是继续 `rank_round_` 还是收工。整趟游走的全部逻辑就压缩在这两条分支里，没有第三个出口。

### 第四步：播种——随机起点与提示种子

`sample_landmarks_` 先预留 `visited` 空间，再通过准入对象拿到采样区间 `[sampling_first, sampling_bound)`。调用方若传了 `seeds`（landmark 提示解析出的节点），先按序取种子，每个只取一次，未准入或已访问的跳过；种子用完之后才改用 `uniform_below` 从随机生成器 `splitmix64_t` 里抽，抽到已访问的就环形向前探测。这个顺序保证「提示在前、随机在后」，且无论走哪条路，抽到的ID都先标记 `visited` 再压进 `staged_ids`——**种子阶段就把访问标记落下**，后面的展开不会重复评分它们。

### 第五步：种子也要批量评分并进 fold

抽够 `wanted` 个种子后，`sample_landmarks_` 按度量暂存大小分批 `reset(query)` / `push` / `drain`（半径用 `unbounded_radius`，种子阶段不求精确剪枝），每批都把距离交给 `fold.absorb`——所以提示种子和随机种子一样，都会先被结束条件检查一遍，`sated_k` 会直接终止游走。评分完的种子按距离写进 `results`（限宽 `expansion_factor`）与 `frontier`，一趟就位。

### 第六步：`expand_frontier_` 每次只碰堆顶附近

展开阶段的核心是一个最多跑 `filling_nodes` 次的循环。每轮取 `best = frontier.top()`（最近的待扩展点），先做停止检查：若 `results` 已满且 `best.distance > results.top().distance`，说明连最近待扩展点都比最远候选差，第 0 次命中直接返回 `exhausted_k`，否则 `break`。通过后 `copy_neighbors_` 在锁内复制 `best` 的邻居表到 `staged_ids`，`frontier.pop()`，并对下一个堆顶节点发出预取。随后逐个邻居：不准入的跳过、已访问的跳过、`metric.push` 暂存；暂存满就地 `score_staged_` 评分一轮再继续，最后一个邻居也被标记 `visited`。这一轮里被评分的邻居都进了 `staged_ids` 的压缩段。

### 第七步：`score_staged_` 用半径提前掐断不可能的候选

`score_staged_` 把 `[scored_count, staged_count)` 这段新暂存的距离 `drain` 出来，Drain 的半径由 `round_radius_` 给出：候选满时是 `results.top().distance`，否则是无穷。度量的契约允许——距离在半径以内必须精确，超出半径可以报告任意大于半径的值。于是一个 SIMD 内核一旦发现某候选不可能优于当前最差点，就能当场停算。这是「提前停止」在度量层的延伸：不仅是游走不再展开，连单次距离计算都能提前收手。

### 第八步：`rank_round_` 把评分写回两个容器

排名阶段先补齐可能尚未评分的暂存段，然后视情况裁剪 frontier：若 `results` 已满且 frontier 余量装不下这一批，就 `erase_below(results.top())`，把比最远候选还远的待扩展点一次性删掉腾位。随后遍历本轮每个评分结果：先尝试 `results.insert(scored, expansion_factor)` 限定宽有序插入，没挤进候选的直接跳过；挤进候选的再插入 `frontier`。插入失败意味着 scratch 不够，记一次 `saturated_walks` 并结束游走。

### 第九步：进入 frontier 的条件是「改进了候选」

`rank_round_` 里，一个节点只有在能进入 `results`（即比当前最远候选更近，或候选尚未满）时才会同时进入 frontier。这保证 frontier 里留着的都是「有可能贡献更优解」的节点，配合 `erase_below` 的裁剪，队列不会无限膨胀。源码注释把它写成一条不变式：a candidate enters the frontier iff it improved the results——唯一例外是种子与「frontier 本来为空」时的兜底，后者正是重开机制的入口。

### 第十步：提前停止为什么是近似判据

停止判据依赖两个事实：其一，`results` 已满且按距离升序，`results.top()` 是当前第 `k` 近的候选；其二，`frontier` 按距离优先，`best` 是所有待扩展节点里最近的。若 `best.distance > results.top().distance`，则所有待扩展节点都比第 `k` 近候选远，源码据此在 `expand_frontier_` 开头就 `break`，把这一步的距离计算全部省掉。要注意这只是启发式：远节点的邻居在欧氏空间里往往不更近，但图结构并不保证这一点，所以判据成立并不等于严格没有更优解——它是召回与延迟之间的可调假设。

### 第十一步：半径收紧与度量剪枝的配合

`round_radius_` 让「候选满」这件事立刻传导到度量层：候选一满，后续所有 `drain` 都只要求算出是否优于 `results.top()`，内核用打包距离一对比就能丢弃整组候选。这解释了一个反直觉现象——`expansion_factor` 调大不仅让 `results` 更宽，还让半径收紧得更晚，于是每轮可评分的候选更多、访问节点更多，召回随之上升但延迟也上升。宽度、半径、访问数三者是同一件事的三个侧面。

### 第十二步：一轮结束后的三种返回值

`expand_frontier_` 可能返回 `advanced_k`、`exhausted_k`、`sated_k`、`saturated_k`。`advanced_k` 继续 `rank_round_`；`exhausted_k` 与 `sated_k` 直接结束游走；`saturated_k` 表示 scratch 或度量拒绝，带着已排名结果收工。`search_around_` 对它们的处理不同：只有 `advanced_k` 才进入排名，其余全部返回——但已写进 `results` 的部分保留，调用方仍能拿到一个偏短的排名，并通过 telemetry 识别它被截断了。

### 第十三步：telemetry 记录的是这一趟的份额

`search_result_t` 带一个 `traversal_stats_t`，它由 `context.telemetry` 减去进入时的快照得到。`computed_distances` 统计本趟评分的候选数（近似等于访问节点数），`visited_members` 统计展开过的 frontier 节点数，`saturated_walks` 统计因 scratch 不足提前收工的次数。这些计数器让「`expansion_factor` 从 64 调到 128 到底多算了多少距离」变成可测量的事实，而不是感觉。

### 第十四步：`copy_neighbors_` 为什么必须锁内复制

`expand_frontier_` 展开一个节点时，不是直接遍历它的邻居表，而是先调 `copy_neighbors_<synchronization_>(best.node_id, context)` 把整张表复制进 `staged_ids`。原因在同步契约：`concurrent_k` 模式下写者可能正在改这张表——插入时 `place_` 与反连时 `back_link_one_` 都会在锁内改邻居。复制发生在短暂的锁内，随后的评分全在锁外，度量可以花几毫秒而不阻塞任何线程。若复制失败或 `visited` 预留不够，代码把这段复制回退（`staged_ids.resize_reserved(segment_start)`），frontier 条目不出队——源码注释说 The entry stays on the frontier - nothing is lost, only postponed，只记一次 `saturated_walks`。这是「宁可推迟也不丢节点」的纪律。

### 第十五步：边复制边预取下一个堆顶

`frontier.pop()` 之后，只要队列还没空，代码就对新的 `frontier.top().node_id` 发一次 `prefetcher_.prefetch`：预取的是节点记录本身，不是它的邻居表——因为写者可能在复制前移动记录，只有拿锁那一刻看到的地址才可靠。这个预取把下一个待展开节点的数据提前拉进缓存，与当前批次的度量评分重叠。它体现了 usearch 热路径的一贯思路：游走的逻辑很轻，真正的成本在内存访问与距离计算，所以凡是能把访存提前的地方都提前。预取策略由 `cache_hints_type_` 模板参数决定，默认是 `dummy_cache_hints_t`，什么都不做；需要时换成 ForkUnion 的缓存提示即可。

### 第十六步：fold 在每一轮评分后都被问一次

分摊在种子、展开、排名三处的 `fold.absorb` / `settle_fold(fold)` 调用不是装饰：批算子 `multiply`、`attend`、`maxsim` 就是靠在 fold 里累积各自的状态，把同一个 `search_around_` 主干改造成不同的算子。`fold.absorb` 返回一个 `walk_demand_t`——`sated_k` 表示「我要的东西已经够了，别再走了」，它会在种子阶段就终止游走，比候选填满还早。普通最近邻搜索传的是 `dummy_fold_t`，永远不 sated，于是走完整的提前停止流程。这条设计让「游走骨架」与「游走产出什么」解耦：骨架只管按距离推进，产出交给 fold 定义。

### 第十七步：把这几步串成一次不浪费的查询

把主干再利用一遍：`fold_walk_` 取一次水印快照，`fold_walk_below_` 预留工作区并清空，`search_around_` 在「播种 / 展开 / 排名」三态间循环，`sample_landmarks_` 与 `expand_frontier_` 负责产出待评分节点，`score_staged_` 与 `rank_round_` 负责评分和写回，`round_radius_` 在候选满后把半径收紧传给度量层。每一层只做一件事，且都不持有跨调用的状态——所有中间态都在调用方的 `traversal_context` 里。这解释了为什么同一套模板能被 basic、dense、sequence、geospatial 各模态复用：它们换的是度量与 fold，骨架本身与载荷类型无关。代价是模板实例化多、编译时间长，换来的是热路径零虚调用、行为可预测。

### 第十八步：同步模式是模板参数，不是运行时分支

`search` 的第一个模板参数是 `synchronization_t`：默认 `concurrent_k` 假设有活跃写者，游走只读水印以下的节点、展开时短暂锁住节点复制邻居表；标记成 `immutable_k` 或 `exclusive_k` 时，调用方在整趟查询期间把写者挡在外面，锁被彻底编译掉。`fold_walk_` 里 `if constexpr (synchronization_ == concurrent_k)` 决定走哪条，未选中的分支不留任何运行时代码。这意味着「安全」与「快」是编译期二选一：并发场景付一点锁成本，只读或独占场景把锁成本降到零。同一个 `search_around_` 主干因此能同时服务在线查询与离线构建——后者由调用方保证没有写者，游走就不必自己证明同步契约。

### 第十九步：为什么种子也要经过同一个 fold

`sample_landmarks_` 里每批种子评分后都调 `fold.absorb` 并 `settle_fold(fold)`，而不是直接写进候选。这让「提示种子」与「展开发现的邻居」在 fold 眼里完全等价——两者都是「一轮评分的节点」。对最近邻搜索这一层没有差别，但对批算子差别很大：`multiply` / `attend` 用种子阶段就能吸收一部分归约结果，`maxsim` 可能在种子阶段就 `sated_k` 收工。把种子也纳入 fold，等于让所有产出都走同一条归约路径，避免「起点特殊处理」这种容易出错的分支。这也再次说明：游走骨架只认识「一批评分 + 一个 fold」，种子和普通邻居在它眼里没有身份差别。

<figure class="wiki-viz" data-viz="usearch-best-first-stop-flow" data-kind="flow-chart" data-title="候选未满、候选已满与提前停止三种分叉：停止条件在哪一步被判定"></figure>

## 一次操作里数据怎么变

取一个 `connectivity = 32`（默认度数）、`expansion_factor = 0`（派生为 64）的图，查询一个向量，观察两个容器与几个计数器。

| 步 | 动作 | `results`（升序） | `frontier.top()` | `visited` | `computed_distances` |
|---|---|---|---|---|---|
| 0 | `fold_walk_below_` 清空 | 空 | 空 | 空 | 0 |
| 1 | `sample_landmarks_` 抽 32 个种子 | 32 个（最近到最远） | 最近种子 | 32 | 32 |
| 2 | 第 1 轮 `expand_frontier_`（展开 2 个） | 候选纳入更近邻居 | 更新的最近点 | 32 + 邻居数 | 32 + 邻居数 |
| 3 | `rank_round_` 排名并裁剪 | 仍限 64 | 只剩优于最远候选者 | 不变 | 不变 |
| 4 | 重复若干轮 | 逐渐收敛到 64 个最近 | 越来越接近阈值 | 持续增长 | 持续累加 |
| 5 | `results` 满且 `best.distance > results.top()` | 64 个 | 已不优于最远候选 | 停止增长 | 不再增加 |
| 6 | 返回 `search_result_t` | 升序 64 条 | — | — | 本趟总评分次数 |

第 1 步有个容易被忽略的事实：种子阶段就标记了 `visited`，所以第 2 步展开种子邻居时，如果邻居恰好也是另一个种子，它不会再被评分一次。第 3 步的 `erase_below` 则把 frontier 里比第 64 名还远的种子一次性清掉——这一步让队列从「一批随机起点」迅速聚焦到「确实有可能进前 64 的节点」。

第 4 到第 5 步是收敛段。每轮展开 `filling_nodes = 64/32 = 2` 个节点，它们的邻居合起来约 64 个，与候选宽度相当，所以每次排名后 `results` 都基本保持在 64 个附近。`frontier` 始终按最近优先出队，先扩展洼地中心的节点，再逐渐向外围扩散；当外围最近节点都进不了前 64 时，游走结束。整个过程里，`results` 只增不减地变优（按距离），`frontier` 则不断被裁剪，两者像一把剪刀一样把搜索空间收窄。

### 一个 Hub 节点被展开的那一轮

把第 2 步再放大：假设堆顶是一个度数 32 的 hub，它的邻居里有一半已在 `visited`、剩下 16 个是新节点。`copy_neighbors_` 先在锁内把 32 个ID整段复制进 `staged_ids`，`frontier.pop()` 摘掉堆顶，然后给下一个堆顶发预取。随后遍历这 32 个ID：8 个未准入的（落在新批次水印之后）被跳过，8 个已访问的被跳过，剩下 16 个逐个 `push` 进度量暂存。若度量暂存只装 8 个，第 9 个来时 `refused_k`，就地 `score_staged_` 把这 8 个的距离 drain 出来交给 fold，再 `reset` 收后 8 个——一轮展开因此可能分两批评分，但它们共用同一个半径与同一轮排名，最后只在 `rank_round_` 里统一写回两个容器。

这一轮结束时，`visited` 多了 16 个、`computed_distances` 多了 16、`visited_members` 加一（只算展开的 frontier 节点，不算被评分的邻居）。注意 `frontier.top()` 已经换成另一个更近的待扩展点——best-first 的「最佳」正是靠每次 pop 后堆自动重排得到的。

<figure class="wiki-viz" data-viz="usearch-best-first-width-curve" data-kind="curve-plot" data-title="expansion_factor 与召回、访问节点数的曲线：调参该停在哪一段"></figure>

## 关键取舍

**候选宽度是唯一旋钮，换来接口极简。** `search_config_t` 只有一个 `expansion_factor`，其余全部由度数与模板参数决定。好处是调用方几乎不用调参，零值还能自动派生；代价是想要更细的控制（比如分别限定每轮展开数与候选数）就必须改模板或自己传配置结构。

**用距离优先换偏差风险。** best-first 每轮都扩展当前最近的节点，这是贪心的；它可能在某个局部洼地耗尽 `expansion_factor` 而没跳出去。图的长边与随机种子提供了一定补救——种子撒在图的多个位置，即便某一簇走偏，别的种子仍可能找到全局近邻。这与「固定从单一入口出发」的实现相比，是主动用多次播种对抗局部最优。

**批量度量换暂存管理复杂度。** `reset/push/drain` 让 SIMD 打包成为可能，但游走必须自己管理暂存何时满、满了何时评分、评分后如何把距离对回ID。代码里因此出现 `staged_ids`、`staged_distances`、`scored_count` 一整套「分批处理又不打乱顺序」的记账。它换来的是热路径上几乎零虚调用的距离计算。

**提前停止是启发式，不是严格保证。** `best.distance > results.top().distance` 是源码采用的收敛判据：它认为比当前最差候选更远的待扩展点不必再展开。这个判断在图搜索里是近似成立的——距离单调性并不保证「远节点的邻居一定更远」，所以收窄 `expansion_factor` 会让这个判据更早成立，从而掉召回。源码据此保守地只在判据成立时收工，但「判据成立 ⇒ 没有更优解」本身是近似假设，不是数学定理；这正是 `computed_distances` 与召回之间那条权衡曲线存在的原因。

## 边界与常见误解

**误解一：以为 `frontier` 是「最大堆，堆顶最远」。** 它确实是 `max_heap_dary`，但比较器是 `further_t`（距离大者序小），于是「比较器意义下的最大」对应距离最小——`top()` 是最近的待扩展点。把堆顶读成最远点，整个 best-first 的走向就全反了。

**误解二：以为 `results.top()` 是最近候选。** 恰恰相反，`results` 用 `closer_t` 升序排，`sorted_buffer::top()` 返回末尾元素，即最远候选。它同时充当「第 k 近阈值」与淘汰对象，这正是它能当停止判据的原因。

**误解三：以为停止条件是「frontier 空了」。** frontier 空只触发重开（播种），不是正常终止。正常终止是候选满且堆顶不优于最远候选；`exhausted_k` 表示度量再也抽不出新种子，`sated_k` 表示 fold 要求结束——它们是另外的出口。

**误解四：以为这是多层 HNSW 的逐层下降。** 这份 v3 源码里没有 `entry_point` 成员，`basic/ram_index.hpp` 里 `layer` 只出现一次。游走从随机或提示种子出发，在同一张图上按距离推进，不存在层级切换。

**误解五：以为 `expansion_factor = 0` 就是「不保留候选」。** 零值是「从 `connectivity` 派生」，实际取 `connectivity × 2`。真正表示「不要结果」的是 `wanted = 0` 在 `scan` 里的短路，与游走宽度无关。

**误解六：以为 `visited` 是近似布隆过滤器。** 它是精确的 `growing_hash_set`，一旦标记就永不重复评分。它也不影响导航拓扑——过滤搜索里 `results` 仍然路由过所有评分节点，只是 `admitted` 另存准入结果。

**误解七：以为 scratch 不足会抛异常。** 不会。暂存预留失败、度量拒绝首个候选、frontier 插入失败都只是把游走提前结束并累加 `saturated_walks`，返回的排名偏短但状态仍是 `success_k`；调用方要靠 telemetry 才能区分「图里没更好点」与「scratch 不够」。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/basic/ram_index.hpp` | `scored_node` / `closer_t` / `further_t` | 一个候选两种比较方向 |
| `include/usearch/basic/ram_index.hpp` | `traversal_context` | results / frontier / visited 六个工作区 |
| `include/usearch/basic/ram_index.hpp` | `search_around_` | 播种—展开—排名主循环与重开 |
| `include/usearch/basic/ram_index.hpp` | `expand_frontier_` | 展开堆顶邻居、提前停止判据 |
| `include/usearch/basic/ram_index.hpp` | `rank_round_` / `round_radius_` | 写回容器、裁剪 frontier、收紧半径 |
| `include/usearch/basic/ram_index.hpp` | `sample_landmarks_` | 随机与提示种子的批量评分 |
| `include/usearch/utilities/ram_buffers.hpp` | `max_heap_dary` / `sorted_buffer` / `erase_below` | 两个容器的物理实现 |
| `include/usearch/utilities/types.hpp` | `default_expansion_factor` / `traversal_stats_t` | 默认宽度与一趟游走的计数器 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`basic/ram_index.hpp` 中 `search_around_`、`expand_frontier_` 与 `traversal_context` 的原始实现。
- [USearch README](https://github.com/unum-cloud/usearch/blob/main/README.md)：`expansion_factor` 作为搜索宽度参数的官方说明。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：best-first 搜索与提前停止判据的经典出处。
- [NumKong 张量库](https://github.com/unum-cloud/numkong)：`drain` 半径剪枝所依赖的打包距离内核。

## 与主核 / AI 的关系

主核的索引层同样要在「多算一点提召回」与「少算一点降延迟」之间取舍，但把候选宽度做成了可查询的执行参数，而不是一个写死在搜索配置里的整数。对照这一页，五条工程启示：

1. **停止判据要由数据给出，不是由步数给出。** 给 agent 写检索循环时，让「剩余候选都不优于已得结果」成为终止条件，比设固定迭代上限更稳健。
2. **两个方向相反的集合要起清楚名字。** `results` 是升序缓冲、`frontier` 是距离优先堆，比较器方向相反却共享节点。命名与注释必须点明 `top()` 到底是谁，否则后续维护者会把堆顶读反。
3. **提前停止要能传导到最底层。** 游走在候选满后把半径收紧，度量内核据此在单次距离计算里提前收手。分层裁剪比只在顶层少走几步更有效。
4. **降级的游走必须可观测。** scratch 不足时返回偏短排名加 `saturated_walks`，而不是崩溃或静默返回错误结果；调用方能区分「没找到」与「没算完」。
5. **宽度是旋钮，副作用要能量化。** `expansion_factor` 只调一个数，但 `computed_distances` 让「调大到底多花多少」可测。执行参数配上代价计数器，调优才有依据。
