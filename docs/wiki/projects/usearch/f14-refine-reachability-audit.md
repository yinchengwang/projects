---
project: usearch
feature: refine-reachability-audit
title: refine 精修：重选邻居与可达性审计
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/basic/ram_index.hpp
    symbols: [refine_plan_t, plan_refine, refine, restitch_neighborhoods_, gather_neighborhoods_, score_mates_, heal_, reach_, keep_link_into_component_, rewrite_list_, copy_neighbors_, advance, run, stop, next_round, reserve]
  - path: include/usearch/utilities/types.hpp
    symbols: [refine_report_t, refine_verdict_t, phase_t, reachability_t, health_k, heal_k, hubs_k, gather_k, restitch_k, reach_k, improved_k, converged_k, stopped_k, changed_nodes, added_links, dropped_links, islands_found]
  - path: include/usearch/dense/types.hpp
    symbols: [refine_config_t, expansion_factor, memory_limit, cache_bytes]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [refine, plan_refine, refine_plan_t, drain_tasks_, pick_home_shard_, shard_plans_]
  - path: include/usearch/basic/ram_index.hpp
    symbols: [snapshot_admission_t, reach_admission_t, keep_reach_, add_neighbor_candidates_, selected_neighbors, staged_ids]
---

# refine 精修：重选邻居与可达性审计

## 先讲个场景

图索引建好了，查得也还行，但你发现两件事。第一，早期插入的节点邻居是「当时能看到的全部」，后来插入的好邻居挤不进来——这些老节点的边永远停在初始状态。第二，跑一批查询时，总有那么几条向量怎么也召回不到：它们从入口点出发的各条路都走不通，因为指向它们的边在某次插入里被剪掉了。这种节点不在水印之外，它就明明白白地摆在图里，只是从根到不了。

USearch 把这两件事合成一次 `refine` 调用：它先做一遍可达性审计（`plan_health`），找出从根双向都到不了的孤岛；再做一轮邻居重选，把每个节点的候选重新打分、按选择器剪一遍；最后再审计一次，比较前后，给出一份 `refine_report_t`。整个过程由 `refine_plan_t` 驱动：七个阶段按 `phase_t` 顺序推进，任务在阶段内互不重叠，可以多线程并行跑；阶段之间是单调用方的屏障 `advance()`。搜索在整个精修期间照常运行——写邻居时只在节点自己的锁里做一次清空重写，读者用 `copy_neighbors_` 在锁内拷走完整的一版。

最容易误解的是它的目标：精修不是把距离算得更准，而是把连通修好。`refine_verdict_t::improved_k` 只看有没有邻居集合发生变化，不看召回率；`keep_link_into_component_` 甚至会特意留一条「更远但通向主分量」的边。这一页按「审计 → 阶段 → 写回 → 报告」的顺序讲清楚这件事。

<figure class="wiki-viz" data-viz="usearch-refine-phase-flow" data-kind="flow-chart" data-title="一轮精修从开审计、重选到复核的阶段流程"></figure>

## 一句话职责

`refine` 把一轮精修拆成 health、heal、hubs、gather、restitch、reach、closing health 七个阶段，用 `refine_plan_t` 在锁内重选每个节点的邻居、只重写被选中的行，并用前后两次 `reachability_t` 审计确认孤岛有没有被接回。

## 机制是什么

### 精修解决的是拓扑退化，不是精度

插入时选邻居只看当时可见的节点；随着图长大，早期节点的邻居集合不再是最优的。更严重的是多样性剪枝可能把某条唯一通向一个区域的边剪掉，让那片节点从根不可达。`refine` 的两个动作正对应这两种退化：重选（`restitch_neighborhoods_`）给每个节点一次重新挑邻居的机会，可达性修复（`heal_` 与 `reach_`）把孤岛接回主分量。

它不做的事同样重要：不改变存储标量、不重新量化、不重算范数列、不移动任何节点。分数用同一套度量重算，图还是那张图，只是边换了。所以精修可以边查边跑，也所以它的收益有上限——`restitch_neighborhoods_` 的候选只来自当前邻居和同邻域的 neighbor-mates，不会凭空找到远处的更好邻居。

### 一轮的七个阶段

`phase_t` 把一轮精修切成有序的阶段。开审计 `health_k` 双向从根扫，标记可达节点、记录深度、数出孤岛；`heal_k` 把审计点名的岛按最短路径接回主分量，不算距离；`hubs_k` 按种子抽一批 hub，让一核缓存装得下；`gather_k` 把每个节点归到最近的 hub 名下，形成邻域，过大的邻域再切分；`restitch_k` 逐邻域重选边，一线程独占一个邻域；`reach_k` 从孤岛里的节点做带种子的游走，把还没接回的再接一次；closing `health_k` 从同一个根重扫，给出结论。

`round_ordinal(phase_, swept_after_)` 把当前阶段映射成七阶段里的第几步，closing 审计（在 restitch 之后、再 heal 过）也被算进去。调用方可以据此显示进度，而不是把整个 `refine` 当成一个黑盒。

### 为什么阶段之间必须有屏障

同一阶段的任务是互不重叠的节点范围：`task_t` 带一个 `nodes` 区间，第 i 个任务处理第 i 段。`run(task, metric, context, selector)` 按当前阶段分派到 `health.sweep`、`heal_`、`reach_`、`gather_neighborhoods_` 或 `restitch_neighborhoods_`。任意多线程可以同时跑这些任务，因为范围不相交。但阶段之间必须等齐——gather 要用到全部 hub，restitch 要用到 gather 写出的邻域表——`advance()` 就是这个单调用方屏障：它调 `health.advance_depth()` 或 `advance_round_()`，抽 hub、按邻域排序、或切到下一阶段，返回是否还有后续阶段。

`drain_plan_` 的写法很朴素：`do { for (task : plan.tasks()) plan.run(...); } while (plan.advance()); return plan.finish();`。没有回调、没有后台线程、没有隐藏状态机，阶段推进完全由调用方驱动。这意味着调用方可以在任意任务之后 `stop()`，图仍保持正确——注释明确「a round stopped between tasks leaves the graph correct」。

### 搜索为什么不会被撕裂

`plan_refine` 拿 `shared_lock_t{shared_mutex_}` 并 `close_()` 发放器：批插入在这期间返回 `contended_k`，但搜索照常走，因为搜索也只持共享侧。真正改写一行时，`rewrite_list_` 先 `node.lock()`，把邻居表 `clear()`，再把 `context.selected_neighbors` 里的前 `connectivity` 个逐个 `push_back_reserved`，最后 `unlock()`。读者侧 `copy_neighbors_` 同样在 `node.lock()` 下把整个邻居表拷进 `staged_ids`，然后解锁。于是读者看到的永远是一整版旧邻居或一整版新邻居，不会是清了一半的表。

这一点是「边查边跑」的技术核心：不是靠多版本或 Copy-on-Write，而是靠一次短暂的互斥拷贝。锁的粒度是一行，不同行的精修任务可以并行，一个读某行的查询最多等这一行的写完成。

### 审计：双向可达与孤岛

`reachability_t` 记 `reachable_nodes`、`depth_from_root`、`depth_to_root`、`beyond_most_populated_depth`、`unlinked` 与 `underlinked`。`plan_health` 从一个抽出的根出发，双向扫描：正向记录从根到某点的深度，反向记录某点回到根的深度。只有两个方向都通的节点才算在根的分量里。`health_plan_t` 的任务是一枚 bitset 字，`sweep(task)` 做一层扩张，`advance_depth()` 推进到下一层，直到返回零表示收敛。

审计只读不改。它给出的是一份诊断：`islands_found` 数第一次审计没双向可达的节点，`opening` 与 `reachability` 两次快照可以相减。修图靠精修的 heal/reach，不靠审计本身。

### 重选：候选从哪来

`restitch_neighborhoods_` 对每个节点做四件事。`score_mates_` 把该邻域里的节点按四路一批打分，得到每个节点最近的 `connectivity` 个 neighbor-mates 和一份「主分量内最近节点」的 inward 距离。`add_neighbor_candidates_` 把该节点现有邻居加到候选里。`keep_diverse_t`（或另一个 selector）在候选上跑多样性与最近优先的选择，结果写进 `context.selected_neighbors`。`keep_reach_` 再把连通必需的边补回去。

注意度量不必对称：restitch 把每个有序对都打分，每个节点当一次查询。这样非对称距离下的有向边也能正确重选。

### 连通性为什么要显式保

多样性剪枝的目标是把邻居铺开，但它可能把所有「通向根」的边都剪掉。`keep_reach_` 用按深度归纳的办法保证：每个可达节点保留一条来自上一层的入边和一条通往下层（通往根方向）的出边，节点 0 永不移动。`keep_link_into_component_` 处理更棘手的一种——节点本身在主分量之外：若 `selected` 里没有一个在主分量内，就挑候选里最近的一个主分量节点，或退而求其次用 inward 的邻域伙伴，占一个槽位。这个被特意留下的边「更远但更分散」，正是图一里邻居集合变化的含义。

### 报告怎么读

`refine_report_t` 的字段都是计数：`reselected_nodes`（重选过的节点数）、`changed_nodes`（邻居集合真变了的）、`islands_found`、`islands_reconnected`、`neighborhoods`、`widest_neighborhood`、`added_links`、`dropped_links`、`opening`、`reachability`、`verdict`。`concluded_verdict(report)` 归纳为：若被停止就 `stopped_k`，否则有 `changed_nodes` 就 `improved_k`，一条都没变就 `converged_k`。 stalls 的情形（没有更多槽位可腾）单列。`finish()` 在阶段走到 `done_k` 且 verdict 不是 stopped 时返回成功，否则返回 `cancelled_k`——调用方据此知道这轮没跑完。

<figure class="wiki-viz" data-viz="usearch-refine-row-step-machine" data-kind="step-machine" data-title="被改写行在读者正走它时的状态推进"></figure>

<figure class="wiki-viz" data-viz="usearch-refine-neighbor-collection" data-kind="collection-state" data-title="精修前后一个节点的邻居集合变化"></figure>

## 数据结构长什么样

### `refine_plan_t` 持有什么

| 字段 | 类型 | 作用 |
|---|---|---|
| `health` | `health_plan_t` | 开审计与 closing 审计共用的扫描计划 |
| `taken` | `std::size_t` | 当前阶段已跑过的任务数，取消后可从下一个续跑 |
| `index_` | `ram_index*` | 绑定的索引，空表示未绑定 |
| `hold_` | `shared_lock_t` | 从 plan 到析构都持有的共享侧 |
| `phase_` | `phase_t` | 当前阶段 |
| `swept_after_` | 布尔 | 区分 opening 与 closing 审计（restitch 之后又 heal 过） |
| `tally_` | `refine_report_t` | 累计的计数与 verdict |
| `changed_` | 位图 | 本轮哪些节点的邻居集合变了 |
| `neighborhood_entries_` / `neighborhood_offsets_` | 缓冲 | 每个邻域的节点段 |
| `hub_nodes_` / `entry_neighborhoods_` | 缓冲 | 枢纽与每个节点归属的邻域 |
| `islands_left_` / `reach_left_` | 计数 | heal 与 reach 还剩多少没处理 |

plan 的析构 `release_()` 会把发放器 `reopen_()`。所以一个中途被丢弃的计划不会把索引永久关上——这是「失败也安全」的关键。

这张表按用途可以分三组。`health`、`tally_` 与两次 `opening`/`reachability` 是「诊断组」，只读地记录图健不健康；`hub_nodes_`、`entry_neighborhoods_`、`neighborhood_entries_`、`neighborhood_offsets_` 是「邻域组」，描述这一轮把节点怎么分组；`changed_`、`islands_left_`、`reach_left_` 是「进度组」，说明还有多少任务没做完。`phase_`、`taken`、`swept_after_` 三枚则把当前位置压缩成一个可显示的状态。

`task_t` 是阶段内的工作单位：它带一个 `nodes` 区间与一个 `position`。审计阶段的任务是一枚 bitset 字，gather/restitch 阶段的任务是一个 `[first, bound)` 的节点段。`operator[]` 按任务下标把它切出来，`tasks()` 给出当前阶段的任务数——`divide_round_up(phase_nodes_().size(), phase_width_())`。调用方拿到任务列表后逐条 `run`，互不重叠，所以并行安全；`taken` 记已跑的条数，取消后可从下一条续跑，而不是从头重来。

### 报告的两次快照

`reachability_t` 在 `opening` 与 `reachability` 各存一份。前者是开审计时的可达性，后者是 closing 审计（含最后一次 heal）之后的。若 `islands_found` 为 5、`reachability` 的孤岛数为 0，这一轮就把五个岛都接回来了。`added_links` 与 `dropped_links` 是累计的边数变化，`changed_nodes` 是节点数，两者不一定相等——一个节点可能加一条又删一条。

### 上下文的暂存区

`refine_plan_t::reserve(context)` 一次性把六个缓冲备齐：`neighborhood_mates` 装 neighbor-mates 与 inward，`staged_distances` 装打分中间值，`results` 装候选，`admitted` 装当前存活邻居，`selected_neighbors` 装本轮选中项，`staged_ids` 装拷贝出来的邻居 ID。加上 `reserve_traversal` 给游走用的空间，规划期就把所有可能分配做完，之后 `run`、`advance`、`finish` 一个字节都不分配——这是热路径可预测的前提。若 `reserve` 失败，规划期就返回 `out_of_memory_k`，不会让一个跑到一半的任务才发现暂存不够。

这些缓冲都从调用方 context 的 allocator 切出，且按本轮最宽邻域预留：一份缓冲服务整轮所有邻域任务，任务之间复用而不是各开一份。`neighborhood_capacity_` 与 `widest_list_` 在规划时确定，reserve 用它算出每块该多大——这正是「零分配任务」能成立的原因：上限已知，一次备齐。

## 怎么实现的

### 第一步：入口与前置拒绝

`refine(config, selector, codec, metric, context)` 先调 `plan_refine`。`plan_refine` 检查 selector 的连通度预算非零，否则 `config_mismatch_k`；再拿共享锁并 `close_()` 发放器，若已有批在飞或另一个精修持有发放器，返回 `contended_k`；接着 `plan_rounds_` 把审计、hub 抽取、邻域表与全部暂存备齐。任何一步失败都走 `refuse(status)`：释放计划、重开发放器、返回空计划。

这一步的设计原则是「所有可失败的事都在规划期」。进入任务循环之后，`run` 返回 `success_k` 是常态，`advance` 也不分配，所以一个跑到一半的计划不会因为内存不足而留下半张图。

### 第二步：开审计标记双向可达

`open_health_(phase_t::none_k)` 以当前 `size()` 为宽度启动 health 计划。每个 `health.sweep(task)` 处理一枚 bitset 字，正向与反向各扩一层；`health.advance_depth()` 返回是否还有下一层。`converge_()` 在扫不动时把审计结果存进 `tally_`，抽出 `islands()`。审计的根由种子决定，`round_seed(reachability_t)` 用 `reachable_nodes`、`unlinked`、`underlinked`、`depth_from_root` 混出下一轮的种子——同一份图、同一个种子，精修过程可复现。

### 第三步：heal 把岛接回主分量

`heal_(task)` 把审计点名的每个孤岛与一个已达双向可达的节点相连，不做距离计算。注释说得很清楚：这是「without a distance」的连边。它先解决「搜得到」的问题，让后续 gather/restitch 在连通图上工作。若没有孤岛，这个阶段的任务数为零，直接跳过。

### 第四步：抽 hub 让邻域装进一核缓存

`hubs_k` 阶段按 `refine_config_t::cache_bytes` 决定 hub 数。`cache_bytes` 为零时取执行器的每核缓存字节数；hub 太多装不进缓存，restitch 时就会反复换出。抽 hub 用带种子的随机，种子来自开审计的结果，因此 hub 集合对同一图稳定。

### 第五步：gather 归邻域并切分宽邻域

`gather_neighborhoods_(task, metric, context)` 把每个节点打到最近的 hub 名下，写 `entry_neighborhoods_`。若某 hub 名下的节点超过邻域容量，`split_wide_neighborhoods` 把它切成多个，`order_by_neighborhood` 在后续轮次按邻域排序以复用缓存。结果落在 `neighborhood_entries_` 与 `neighborhood_offsets_`：第 i 个邻域是 `[offsets[i], offsets[i+1])` 这一段节点。

### 第六步：restitch 在锁内改写一行

`restitch_neighborhoods_(task, metric, context, selector)` 是核心。它取出本邻域的节点段，`score_mates_` 打分得到 mate 与 inward；对每个节点：`results.clear()`，`add_neighbor_candidates_` 加入当前邻居，把 mate 转成候选，`metric.reset(value)` 后 `selector(*index_, metric, context)` 按预算剪出 `selected`，`keep_reach_` 补回连通必需的边，`keep_link_into_component_` 保证岛节点有一条通向主分量的边。最后 `rewrite_list_(node_id, connectivity, context)` 在 node 锁内清空再写入。

`changed_` 位图记下哪些节点的邻居集合变了，`tally_` 累加 `reselected_nodes`、`changed_nodes`、`added_links`、`dropped_links`。若 `kept == selected.size() && kept == live.size()`，说明新旧完全一致，`rewrite_list_` 都不调用，`changed_nodes` 不增加——这就是 `converged_k` 的判据来源。

### 第七步：读者侧的完整拷贝

`copy_neighbors_(node_id, context)` 在 `synchronization_t::concurrent_k` 下先 `node.lock()`，把 `node.neighbors` 逐项 push 到 `staged_ids`，同时给 `staged_distances` 预留同样容量，最后 `unlock()`。因为它一次拷贝整张表，读者在游走时看到的是某一时刻的完整邻居集合。`snapshot_admission_t` 用 `first_invisible_id` 卡住水印，`reach_admission_t` 再排除当前节点自身——精修的重选游走不会把节点自己当候选。

### 第八步：reach 从孤岛再走一遍

closing 审计之前还有 `reach_k`。它从仍未接回的岛节点出发做带种子的图游走（`reach_expansion()` 给出广度），把找到的连通节点接进图，然后 `check again`；若还有岛留下，再 heal 一次、再查一次，直到岛屿数不再下降。注释强调「No other phase walks the graph」——普通重选不游走，只有 reach 这一步走图，避免边改边走造成不确定。

### 第九步：closing 审计与 verdict

restitch 之后 `open_health_(phase_t::restitch_k)` 把 closing 审计挂上，`swept_after_` 标为已 sweep。它从同一个根再扫一遍，把 `reachability` 写进报告。`advance()` 最后返回 false，`phase_` 到 `done_k`。`finish()` 若 verdict 不是 stopped 就返回成功；`concluded_verdict` 把 changed_nodes 非零判为 `improved_k`、零判为 `converged_k`。

### 第十步：多轮与停止

`next_round()` 只在 `done_k` 时有效：清空 tally、`health.widen(size())` 把新插入的节点纳入、`reserve_round_` 重备暂存、再开一轮开审计。调用方通常跑一两轮就够——第一轮改动最大，之后邻居集合趋于稳定。中途可以 `stop()`：开审计或 heal 没跑完就结束且不写图；hub 抽取、gather 或 restitch 之后停则把已做的改动留下，verdict 记为 stopped。

### 第十一步：分片索引上的精修

`ram_indexes::plan_refine` 给每片各开一个 `refine_plan_t`，装在 `shard_plans_` 里；`drain_tasks_` 按 `pick_home_shard_` 让线程从本地片开始跑，每片一个轮次。`finish()` 停掉所有轮次、跑各自的 closing 审计，再用 `fold_shard_plans_` 把各片的 `refine_report_t` 相加。`reachability_t::operator+=` 让跨片审计的计数相加、深度取各片最大，于是分片索引的 `refine` 拿到的报告和单片语义一致。

### 第十二步：与 reshard 共用计划骨架

`plan_reshard` 与 `plan_refine` 共用一套阶段屏障与持有纪律：规划期拿独占/共享侧、关发放器、备齐暂存；`run` / `advance` / `finish` 只推进不改结构；析构重开。区别只在阶段集合——reshard 多了 `copy_k`、`partition_k`、`scatter_k`，用 `refine_config_t` 作为每个目标的精修配置。理解了精修计划，重分片就是换一组阶段。

## 一次操作里数据怎么变

设一个节点 X 当前邻居集合是 `{A, B, C, D}`，其中 D 是唯一一条通向主分量的边，A/B/C 彼此很近。开审计发现 X 不在根的分量里。

| 步 | 阶段 | X 的邻居集合 | 读者看到 |
|---|---|---|---|
| 0 | 初始 | `{A, B, C, D}` | `{A, B, C, D}` |
| 1 | `health_k` | 不变（只读） | `{A, B, C, D}` |
| 2 | `heal_k` | 若 X 是岛，加一条到主分量的边 | 可能被读到新边 |
| 3 | `gather_k` | 不变，X 被归到某邻域 | `{A, B, C, D}` |
| 4 | `restitch_k`：选邻居 | `selected = {B, C, E, F}`（E/F 是同邻域更分散的点） | 尚未改写 |
| 5 | `restitch_k`：`keep_reach_` | 补回 D（否则 X 又断） | 尚未改写 |
| 6 | `restitch_k`：`rewrite_list_` 锁内 | `{B, C, E, F, D}` | 锁内一瞬间旧/新二选一 |
| 7 | `reach_k` / closing health | 不变 | `{B, C, E, F, D}` |

第 6 步是唯一的写入点。`rewrite_list_` 先 `node.lock()`，`clear()` 再 `push_back_reserved`；读者若正走 X，`copy_neighbors_` 也要 `node.lock()`，因此它拿到的要么是完整的 `{A,B,C,D}`，要么是完整的 `{B,C,E,F,D}`，不存在 `{B,C}` 这样的中间态。

报告也随之确定：`reselected_nodes = 1`，`changed_nodes = 1`，`added_links` 记新进来的 E、F 两条，`dropped_links` 记被剪掉的 A、C 两条，D 被 `keep_reach_` 补回所以既不算新增也不算丢失，`verdict = improved_k`。注意 `keep_reach_` 补回 D 这件事不体现在「更近」上——D 可能比 E 远，但它保住连通。added/dropped 是边数累计，changed_nodes 是节点数，一个节点可能同时加一删一，两者不会相等。

这份报告还能横向比较两轮：`opening.islands_found` 与 `reachability.islands_found` 的差值是这一轮接回的岛数；`reselected_nodes` 与 `changed_nodes` 的差值是「看了但没动」的节点数；`neighborhoods` 与 `widest_neighborhood` 说明 hub 分桶是否均匀——若最宽邻域接近容量上限，说明 `cache_bytes` 给小了，restitch 的工作集装不进一核缓存。这些数都是累加的：`refine_report_t::operator+=` 让分片精修能把各片报告合成一份，计数相加、verdict 取更严重的一个。

### 若第二轮再跑

第二轮用 `round_seed(opening)` 抽不同 hub，X 可能被归到另一个邻域，候选里又出现新点。若这一轮所有节点的 `kept == live.size()`，`changed_nodes = 0`，verdict 变 `converged_k`，继续跑下去只是白花钱。这就是默认只跑一两轮的经验来源。

### 若精修期间有批插入

`plan_refine` 已经 `close_()` 发放器，批插入在 `dispense_` 处返回 `contended_k`，不会与重选同时改一张邻居表。搜索不受影响，只会在读 X 的那一行短暂等锁。若调用方中途 `stop()`，发放器在 plan 析构时 `reopen_()`，下一批正常进行。

## 关键取舍

**锁内整行重写 vs 多版本。** `rewrite_list_` 用很短的互斥把清空与写入合成一次原子切换，省掉多版本存储；代价是读某行时可能等一次写。对图游走这种「读多改少」的负载很划算，而精修本来就不常跑。

**邻域内重选 vs 全局重选。** gather 把节点按 hub 归到一核装得下的邻域，restitch 只在邻域内挑 mate，代价是看不到远处的更优邻居；收益是每个邻域能并行、缓存命中稳定、规划期可精确预留。

**保连通 vs 保最近。** `keep_reach_` 与 `keep_link_into_component_` 会强行保留一条更远但通向主分量的边，牺牲了局部距离最优；换来的是没有孤岛——对召回而言，搜得到比每条边都最近更重要。

**一轮精修 vs 多轮。** 第一轮改动最大、之后趋平，默认一两轮；代价是深度退化靠单轮修不干净，但多轮收益递减，不如把时间花在插入质量上。

## 边界与常见误解

**误解一：以为精修会提高距离精度。** 不会。它重算分数但只换邻居，不改标量、不改量化、不改范数。`improved_k` 说的是邻居集合变了，不是距离更准。

**误解二：以为精修期间查询被挡住。** 不会。`plan_refine` 持共享侧并关发放器，挡的是批插入；搜索照常走，只在读某节点的邻居表时短暂等它那把锁。

**误解三：以为 `rewrite_list_` 是逐条替换。** 不是。它在锁内 `clear()` 整个邻居表，再从 `selected_neighbors` 逐条 push；读者靠 `copy_neighbors_` 也在锁内整表拷贝，才不会读到半张表。

**误解四：以为审计会修图。** 不会。`plan_health` 只读，给出 `reachability_t`；修图靠 `heal_` 与 `reach_`。审计和修复是两套阶段。

**误解五：以为 `keep_reach_` 是在优化距离。** 不是。它按深度归纳保住入边与出边，让双向可达的节点在整轮中保持可达；它保留的边可能比被替换掉的边更远。

**误解六：以为 `stop()` 会回滚已完成的重选。** 不一定。开审计或 heal 没跑完就停，图没被写；hub、gather 或 restitch 之后停，已经写下的改动保留，verdict 记为 `stopped_k`。注释的说法是「a round stopped between tasks leaves the graph correct」——正确，但不等于没变。

**误解七：以为分片精修只是把各片报告相加。** 报告确实相加，但每片各跑一个 `refine_plan_t`、各有自己的开审计与 closing 审计；`reachability_t::operator+=` 把计数相加、深度取最大，才让合并后的语义与单片一致。

**误解八：以为 `converged_k` 表示没有孤岛。** 不表示。verdict 只看 `changed_nodes`；孤岛数看 `islands_found` 与 closing 审计的 `islands`。一轮没有改边但仍有孤岛，会得到 `converged_k` 而不是报错——此时该检查 heal 是否被 stop 过早。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/basic/ram_index.hpp` | `plan_refine` / `refine` | 规划一轮精修并在调用线程上排空任务 |
| `include/usearch/basic/ram_index.hpp` | `refine_plan_t` / `phase_t` | 七阶段计划、任务范围与屏障 |
| `include/usearch/basic/ram_index.hpp` | `restitch_neighborhoods_` / `score_mates_` | 邻域内打分与重选 |
| `include/usearch/basic/ram_index.hpp` | `rewrite_list_` / `copy_neighbors_` | 写侧整行重写与读侧整行拷贝 |
| `include/usearch/basic/ram_index.hpp` | `keep_reach_` / `keep_link_into_component_` | 保深度边与把岛接回主分量 |
| `include/usearch/utilities/types.hpp` | `refine_report_t` / `reachability_t` | 报告计数与开合两次可达性快照 |
| `include/usearch/dense/types.hpp` | `refine_config_t` | 广度、暂存上限与每核缓存预算 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`basic/ram_index.hpp` 中 `refine_plan_t` 与 `restitch_neighborhoods_` 的实现。
- [USearch 并发调用说明](https://github.com/unum-cloud/usearch/blob/main/include/usearch/README.md)：精修与搜索并发、发放器关闭的官方描述。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：图连通性与邻居选择策略的背景。
- [USearch 验证模型](https://github.com/unum-cloud/usearch/tree/main/verification)：并发与提交协议的 Promela 模型。

## 与主核 / AI 的关系

主核做索引重建时会把「扫描验证」与「改写结构」分开；这一页给出三条可迁移的约束。

**第一，诊断与修复分离。** `plan_health` 只读，`heal_` / `reach_` 才改边，两次快照可以相减。AI 工程里做数据质量治理时，审计报告和修复动作也该是两个独立通道，否则无法判断修复是否有效。

**第二，热路径的分配必须前移。** `plan_refine` 把所有暂存备齐，`run` / `advance` / `finish` 零分配；这让精修期间的延迟可预测。并行算子的中间状态也应在提交前一次备好，而不是在任务里临时申请。

**第三，局部性优化要显式保留连通。** `keep_reach_` 用按深度归纳的办法，在剪枝时保住必要边；对应到 agent 工程，就是任何「按相似度裁剪上下文/依赖图」的操作都要留一条通往根的链路，否则会制造不可达的信息孤岛。
