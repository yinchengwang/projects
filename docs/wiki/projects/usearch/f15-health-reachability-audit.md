---
project: usearch
feature: health-reachability-audit
title: health 可达性审计：强连通分量与孤岛
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/basic/ram_index.hpp
    symbols: [health_plan, plan_health, task_t, bitset_t, reached_k, reaches_root_k, two_ways_to_root_k, island_role_t, unreached_island_k, stranded_island_k, lanes_k, unknown_depth_k, step_t, sweep, advance_depth, expand_, recheck_reaches_root_, count_in_and_out_links_, choose_root_, gather_islands_, close_islands_, label_islands_, in_component, finish, restart_sweep, widen, component_entries_, health_plan_t, graph_health_t, seeded_bijection, take_in_link_if_spare, record_heal_link]
  - path: include/usearch/utilities/types.hpp
    symbols: [reachability_t, audited_nodes, reachable_nodes, depth_from_root, depth_to_root, unlinked, underlinked, beyond_most_populated_depth, unreached_islands, stranded_islands, components]
  - path: include/usearch/basic/ram_indexes.hpp
    symbols: [health, read_retrying_once, plan_health, widest_reach_expansion]
  - path: cpp/usearch/dense_index.hpp
    symbols: [health, deferrable, answered_]
  - path: c/usearch/dense_index.h
    symbols: [usearch_dense_health, usearch_dense_health_t, usearch_reachability_t]
  - path: src_stub/dense.cpp
    symbols: [usearch_dense_health, through_executor, entries]
---

# health 可达性审计：强连通分量与孤岛

## 先讲个场景

索引建好了，插入也成功了，`size()` 报的条数对得上，但跑查询时总有那么几条向量怎么也召回不到。它们明明白白地躺在图里，键表能查到，向量列能读出来，唯独从入口点出发沿邻居边走，一条路都通不到它们。这不是水印没推到位——它们早已发布；也不是量化丢了精度——距离算得再准，走不到就是走不到。问题出在拓扑：指向它们的边在某次插入的多样性剪枝里被挤掉了，它们成了图里的孤岛。

你现在想回答的不是"修一下"，而是三个诊断问题：从根出发到底能走到多少节点；有多少条边只挂一头、没有任何反向入边；图里到底散着几个互相够不到、也够不到主分量的小簇。你要的是一份只读的报告，不动任何一条边，好让你判断这是插入参数的问题、还是该跑一次 `refine` 精修。

USearch 把这件事做成一次 `health` 审计。底层是一个可以多线程并行的 `health_plan`：从一个抽出的根开始，按深度一层一层双向扩散，正向记"从根到得了谁"，反向记"谁能回到根"，两个方向都通的节点才算在根的分量里。扩散收敛之后，它把分量外的节点收拢成孤岛列，用非递归的 Tarjan 找出强连通分量，再数入边、出边和弱连通分量，最后交出一份 `reachability_t`。报告里 `unlinked` 数没有入边的节点，`unreached_islands` 与 `stranded_islands` 数两类孤岛，`components` 数忽略方向后的连通块。这一页按"抽根 → 逐层双向扫描 → 收敛 → 收岛 → 定标签 → 出报告"的顺序，把这条只读链路讲清楚。

## 一句话职责

`plan_health(context)` 开一个只读的 `health_plan`，调用方反复 `sweep(task)` 逐层推进、`advance_depth()` 跨层屏障，收敛后 `finish()` 给出 `reachability_t`；它从单个抽出的根双向扫描已发布节点，量出根所在强连通分量的大小、逐层深度、入边与出边的失衡，以及根分量外那些无入边或无出边的孤岛数，全程不改图。

## 机制是什么

### 它量的是"搜索者能看到多少"，不是"图有多少节点"

这一区分是理解整份报告的门把手。`size()` 只回答"库里存了多少条"，它是一个计数，不保证任何一条都能被一次查询召回；`health` 回答的是"从搜索实际的起点出发，沿邻居边能摸到多少"，它关心的是可达性。一双鞋放在仓库里和一双鞋能被顾客拿到，是两件事——前者是库存，后者是动线。图索引里，插入把节点放进库存，邻居边构成动线，而多样性剪枝、容量挤占、并发改写都有可能在动线上留下断口。断口不会让 `size()` 变小，也不会让键表查不到，它只让查询在那条边上走到头。

`reachability_t` 的第一个字段 `audited_nodes` 是审计开始时已发布的节点数，也就是这份报告评判的总体；审计期间新插入的节点不算进来，它们会保持双向未标记的状态。`reachable_nodes` 才是关键：它等于从抽出的根正向可达、且能反向回到根的节点数，也就是根所在强连通分量的大小。搜索之所以能找到这些节点，是因为它从入口点出发顺邻居边走；一个只能被走到、走不回来的节点，在有向图里并不保证下次还走得到，所以审计用"双向都通"这个更严的判据来近似搜索者的真实视野。

两个方向的位图 `reached_k` 与 `reaches_root_k` 在 `component_entries_()` 里按位与再 popcount，得到的就是 `reachable_nodes`。这意味着"在分量里"不是一个事后统计的属性，而是一个当场判定的位运算：每个节点在审计结束时只有四种组合——双向都置位（分量内）、只正向（走得到回不来）、只反向（回得到走不到，通常由反向标记补出）、两位都没有（岛）。审计的全部复杂度，本质上就是把每个节点正确地归进这四类，并把后三类解释成 `unlinked`、`underlinked`、`unreached_islands`、`stranded_islands` 这些可读的计数。

### 为什么只看一个根，而不是所有入口点

图搜索的入口点通常是一小撮 landmark。审计的做法是抽一个根：优先沿用上一次审计保留下来的根，没有就用一个带种子的双射从已发布 ID 里抽。开审计与收尾审计共用同一个根——`restart_sweep()` 里 `kept` 为真时用旧根，否则才重新抽。这样两次报告才可比：如果 closing 审计换了一个根，分量大小的变化就可能是换根造成的，而不是修图造成的。源码注释写得很直白："opening and closing health checks share their root, so a different draw cannot read as progress"。

### 一次让位：当最大的孤岛比根分量还大

抽一个根有风险：万一抽到的是个小分量，报告就会把主图误判成孤岛。`choose_root_()` 为此留了一次纠错机会。收敛后它调 `gather_islands_()` 把主分量外的节点收拢，若发现最大孤岛的节点数比当前根分量还大，就让位一次——把根换成那个最大孤岛里排在最前的节点，从头重扫一遍。注意"一次"是硬约束：`root_ == drawn_root_` 这个条件只在第一轮成立，换根后 `drawn_root_` 被置为无效，第二次收敛不再让位，否则审计会来回震荡。这个设计在"抽根足够便宜"和"别把主图误判成岛"之间取了平衡。

### 深度为什么能精确到层

`expand_()` 每轮只展开深度恰好等于当前 `depth_` 的节点。它从 `reached_k` 位图里逐位取出节点，用 `for_each_link_` 在节点锁内读它的邻居表，对每条边：第一次到达的目标写入 `child_depth` 并置 `reached_k` 位，同时给目标累加一个入边计数；如果目标的深度正好是子层，再累加一个"更浅入边"计数。因为每个任务负责一个 64 位的 ID 段（`lanes_k = 64`），不同任务写互不重叠的位与计数，用 relaxed 原子就够，不需要锁全局。正向扩散收敛后，深度值就是最短路的跳数——第 n 层只展开第 n-1 层够到的节点，断链就发生在某条边没能让目标进入下一层的地方。

### 反向可达为什么要反复重扫

正向扩散的同时，`expand_()` 也用 `way_to_root_t` 记录每个节点看到的邻居里"谁离根最近"，再由 `mark_reaches_root_` 把自己的 `depth_to_root` 压到那个最小值加一。但一轮扩散里各任务的执行顺序不固定，某个节点第一次标记时看到的邻居可能还没被更新。于是 `advance_depth()` 在正向扩散推不动之后切到 `recheck_k`，让 `recheck_reaches_root_` 反复重读所有已到达节点的邻居，只要谁的 `depth_to_root` 还能降就再降一次，直到一轮下来一个都没降。这个不动点保证了反向深度也是精确的，与任务调度顺序无关。这就是为什么审计要把"推进"和"收敛"拆成两个步骤，而不是一遍扫完就出结果。

### 孤岛的两种坏法

`island_role_t` 用四个位描述一个孤岛节点：无外部节点指向它（`unreached_island_k`）、没有边指出去（`stranded_island_k`）、它指向主分量（`links_to_component_k`）、主分量有边指向它（`linked_from_component_k`）。前两位是强连通分量级别的角色，后两位记录与主分量的连接方向。一个既没有入边也没有出边的孤岛，是最坏的情况——搜索根本无从进入；一个有出边指向主分量但没有入边的孤岛，则是"单向可达"——从主分量走不进去，但从它自己能走出来。`label_islands_()` 把这两类分别累加到 `unreached_islands` 与 `stranded_islands`，前者提醒你"这些点搜不到"，后者提醒你"这些点虽然有出路，但没有回头的路"。

<figure class="wiki-viz" data-viz="usearch-health-component-islands" data-kind="graph-relate" data-title="根所在强连通分量与两类游离孤岛的拓扑关系"></figure>

## 数据结构长什么样

### `health_plan` 的五组列

`health_plan` 不是一个结果对象，而是一个持有全部暂存的可推进审计计划。它的列可以按用途分五组：第一组是 `bits_`，三份位图按 `bitset_t` 顺序排在一起——`reached_k`（从根可达）、`reaches_root_k`（能回到根）、`two_ways_to_root_k`（有两条回根路线，供剪枝时借走一条）；第二组是四份逐节点的字节列——`depths_from_root_`、`depths_to_root_`、`shallower_in_links_`、`in_links_`，分别记双向深度和两种入边计数，计数饱和在 255；第三组是 `depth_entries_`，一个长度为 `unknown_depth_k`（255）的数组，记每层到达了多少节点，用来找"最拥挤的一层"并算 `beyond_most_populated_depth`；第四组是七份孤岛列——`island_nodes_`、`island_offsets_`、`island_links_`、`island_components_`、`island_parents_`、`island_entries_`、`island_roles_`、`island_walk_`，把主分量外的节点压成紧凑的邻接结构；第五组是游标与计数——`root_`、`drawn_root_`、`depth_`、`step_`、`tallies_` 等，压缩当前的审计位置。所有列都从调用方 context 的分配器切出，规划期一次备齐。

### 一位一字与一个任务

`task_t` 只有两个字段：`position` 是任务在计划里的序号，`nodes` 是一段 `iota_view<node_id_t>`。`operator[]` 把第 i 个任务切成 ID 段 `[i × 64, min((i+1) × 64, visible))`，也就是一枚 64 位字覆盖的节点。`tasks()` 给出 `divide_round_up(visible, lanes_k)` 个任务。一个任务写自己的位与计数，天然无竞争，所以任意多线程可以同时 `sweep` 不同任务；`advance_depth()` 是唯一的单调用方屏障，等一层的所有任务都跑完才推进。

### `step_t` 四步状态机

审计在四个步骤之间走：`expand_k` 正向扩散并标记反向、`recheck_k` 反复降深度到根、`count_links_k` 最后一轮数入边出边并给孤岛打标签、`done_k` 收敛完成。`sweep()` 按当前步骤分派到三个私有函数，`advance_depth()` 负责切换：扩散一层没推到新节点就切到复查；复查一轮没有任何深度下降就选根或切到数边；数边之后直接 `done_k`。`finish()` 只在 `done_k` 时给出结果，其余状态返回内部错误——这是防止读者在扫描中途拿到偏低的计数。

### 报告字段的完整语义

`reachability_t` 一共十个字段，全部是 `std::size_t`：`audited_nodes` 是评判总体，`reachable_nodes` 是根分量大小，`depth_from_root` 与 `depth_to_root` 是两个方向的收敛深度，`unlinked` 数没有任何已到达节点指向它的条目，`underlinked` 数入边少于出边的条目，`beyond_most_populated_depth` 数落在最拥挤一层之后的条目，`unreached_islands` 与 `stranded_islands` 数两类孤岛，`components` 数忽略方向后的弱连通分量。它的 `operator+=` 让分片审计可以折叠：各类计数相加，深度取各片的最大值——搜索者要等最慢的那片走完，所以深度不能求平均。

### 只读的证据：谁都不写图

`for_each_link_` 是审计读边的唯一入口，它在 `node.lock()` 下遍历邻居表，注释明确"bits and counts only, never a metric verb"，也就是这一趟只做位运算和计数，不算距离、不调用度量。它不会调用任何改边函数；`take_in_link_if_spare`、`take_shallower_in_link_if_spare`、`record_heal_link` 这些会改审计列的函数，调用方全是精修的 heal/restitch，而不是审计本身。换句话说，审计产的矩阵是图的只读投影，精修拿这个投影去决定改哪些边，审计自己一行都不碰。

<figure class="wiki-viz" data-viz="usearch-health-depth-layers" data-kind="tree-ops" data-title="逐层推进的双向可达扩张：第 n 层只展开第 n-1 层够到的节点"></figure>

## 怎么实现的

### 第一步：开审计，绑定水印与分配器

`plan_health(context)` 只有一行有效代码：调 `plan_audit_(static_cast<node_id_t>(size()), context.allocator)`。水印 `size()` 是审计覆盖的上界，严格小于它的 ID 才会被扫；分配器来自调用方的遍历上下文。`plan_audit_` 内部先 `bind_` 把各列 resize 到水印宽度，再 `rebind` 设定根与初始状态。这里的一个关键决定是：审计的宽度来自"当前可见"，不是容量。之后新插入的节点即使 ID 小于容量，只要在水印之后，就不进这一次的总体。

### 第二步：抽根，而不是遍历所有入口点

`restart_sweep()` 先看上一次的根 `root_` 是否还小于水印；是就沿用，否则用 `seeded_bijection(0, visible, 0)` 抽一个。`seeded_bijection` 是带种子的双射，同一个种子和同一个水印总得到同一个根——这是审计可复现的根源。`drawn_root_` 记下"这次真正抽出来的根"，供 `choose_root_()` 判断是不是第一轮。`start_from_(root)` 把位图清零、深度列全置 `unknown_depth_k`、计数列清零、孤岛列全部清空，然后把根在两个方向都标为已到达、深度为零，`step_` 置为 `expand_k`。若图为空，根是无效值，`step_` 直接置 `done_k`。

### 第三步：每个任务处理一枚 64 位字

`operator[](position)` 把一个任务切成一条 ID 段。一个任务 `sweep` 进来，`expand_()` 先读当前字的 `reached_k` 位图，逐位取出已到达的节点，用 `depth_from_root(node) != own_depth` 跳过不属于本层的节点。饱和保护在这里：当 `depth_` 已经到 `unknown_depth_k - 1`（254）时，用 `shallower_in_links_` 取代深度继续扩散，避免溢出把深度绕回零。因此深度列的最大值实际上是 254，255 专门留给"没扫到"，这是注释里写明的饱和纪律。

### 第四步：一次读边同时做三件事

`expand_()` 对当前节点的每条邻居边做三件互不冲突的事。其一，`count_in_link_(target)` 给目标累加入边计数；若这是第一条入边（`count_in_link_` 返回 0）且 `reached_k` 还没置位，就写目标的 `depths_from_root_` 为子层深度、置位、累加本层到达数。其二，若目标的深度正好是子层，就给它累加一个"更浅入边"计数——这个计数后面供剪枝借边时用，保证任何一次借边都不会让某个节点失去它唯一的浅层入边。其三，用 `way_to_root_t::note` 记下这条边指向的节点的 `depth_to_root`，供本轮结束时标记自己的回根路径。三件事共用一次 `for_each_link_` 的锁内遍历，不重复读邻居表。

### 第五步：反向标记在任务结束时统一落笔

`mark_reaches_root_(node_id, way_to_root)` 把该节点看到的"最近的邻居回根深度"加一，写得比自己的 `depth_to_root` 更小就更新位与深度。它不在读边过程中逐条调用，而是在一个节点的所有邻居都读完、最小深度已经汇总出来之后才调用一次。这样每个节点只写自己那一格 `depths_to_root_`，不同任务之间依然无竞争。正向扩散在这一层就结束了：当前层每个节点都被展开过一次，新到达的节点带着子层深度进入下一轮。

### 第六步：屏障推进到下一层

`advance_depth()` 是调用方在每层任务跑完后要调的唯一函数。扩散步骤里它交换出 `reached_in_depth_` 与 `marked_in_depth_` 的累计数，累加进 `swept_entries_`；若本层一个都没到达，说明正向扩散收敛，切到 `recheck_k` 并返回 1；否则把到达数记入 `depth_entries_[depth_]`，深度加一，返回本层到达数。调用方拿到非零就再扫一层，拿到零也不代表结束——它可能只是切了步骤。这个接口故意不返回布尔，而是返回"这一轮做了多少事"，让进度显示有意义。

### 第七步：复查把反向深度压到不动点

`recheck_reaches_root_(task)` 重新读每个已到达节点的邻居，只看邻居的 `depth_to_root`，再调一次 `mark_reaches_root_`。它统计两类数：第一次被标记的节点数 `marked_count`，以及本轮深度被降低的次数 `lowered_count`。`advance_depth()` 在复查步骤里累加两者；若 `lowered_count` 为零，说明没有节点的回根路径还能再短，反向深度已经收敛，转入 `choose_root_()`。这个反复重扫是关键——一轮扩散里各任务的执行顺序不固定，某个节点第一次标记时邻居可能还没更新，只有不动点才能消除调度顺序的影响。

### 第八步：选根与一次让位

`choose_root_()` 先算当前根分量的大小 `component_entries_()`——它按位图字对 `reached_k` 与 `reaches_root_k` 做按位与再 popcount，所以"在分量里"就是"两个方向都标记了"。然后以 `visible - component` 作为孤岛数调 `gather_islands_()`。若收集失败就带状态收敛。收集成功后调 `close_islands_()` 给孤岛定强连通分量；若当前根是自己抽的（`root_ == drawn_root_`）且最大孤岛的节点数比根分量还大，就把根换成最大孤岛的首节点、清空 `drawn_root_`、从头 `start_from_` 重扫。这是唯一一次让位，换完以后 `drawn_root_` 无效，第二次收敛不会再让。

### 第九步：把孤岛收成紧凑列

`gather_islands_()` 一次扫描所有位图字，用 `~(reached & reaches_root)` 与水印掩码取交集，把主分量外的节点按 ID 升序压进 `island_nodes_`。它随后预留七份孤岛列，并先数一遍孤岛之间的边总数，再一次写入 `island_links_` 与 `island_offsets_`。这个"先数再写"的顺序有讲究：注释写明"Counted before placed, so no neighbor list stays locked across an allocation"——如果边数边分配，某个邻居表就会在锁内跨过一次可能很慢的分配，把写入者挡住。收拢时它还给每条指向主分量的边打上 `links_to_component_k` 位，并用 `mark_reaches_root_` 看这些岛节点是否有回根路径。

### 第十步：非递归 Tarjan 求强连通分量

`close_islands_()` 在单线程上用数组化的 Tarjan 找孤岛内的强连通分量，完全无递归。它把 `island_walk_` 这块缓冲切成五段：`order`（访问序）、`lowest`（栈上可达的最小序）、`stack`（当前栈）、`path`（当前递归路径）、`cursors`（每条路径上读到第几条边）。从一个未访问节点开始 `visit`，沿 `island_links_` 走；当某个节点的 `lowest` 等于自己的访问序时，它的强连通分量闭合，`close_component_()` 把栈上从该节点往上的一段弹出，用段内最小 ID 命名这个分量，写进 `island_components_`，并把段内所有节点的回根深度反复降到不动点。无递归的好处是深图不会爆栈，代价是要自己维护五个游标。

### 第十一步：定标签、选代表、数弱连通分量

`label_islands_()` 收尾做三件事。先把强连通分量级别的两个角色位（无入边、无出边）打到每个分量首节点上，再按边传播：若分量里有人被主分量指向，清掉它的"无入边"位；若有人指向主分量或指向别的分量，清掉它的"无出边"位。然后为每个分量选一个代表节点 `island_entries_`：优先选有跨越边的成员，其次选入边最少的，平局时用带种子的 `mix_bits` 打破——ID 顺序不参与决策，避免复查时代表来回跳。最后把 `island_walk_` 改造成并查集，把有跨越关系的分量与主分量合并，数出忽略方向后的弱连通分量数写进 `components`。

### 第十二步：数边与出报告

`count_in_and_out_links_(task)` 是收敛前的最后一轮。它统计两类失衡条目：`unlinked` 是入边计数为零的节点，`underlinked` 是入边少于出边的节点——后者意味着这个节点的边是"净流出"的，一次剪枝就可能让它失去所有回头路。它还顺便把主分量里指向某孤岛的最小节点号记进 `island_parents_`，供精修的 heal 决定从哪儿接边。`advance_depth()` 在数边步骤里调 `label_islands_()` 并置 `done_k`。`finish()` 这时才把 `tallies_` 加上 `audited_nodes = visible` 与 `reachable_nodes = component_entries_()`，再从 `depth_entries_` 里找最拥挤的一层，把它之后的节点数累加进 `beyond_most_populated_depth`，返回一份完整的 `reachability_t`。

### 第十三步：分片索引上的折叠

单片索引直接暴露 `plan_health`；分片索引在 `basic/ram_indexes.hpp` 里另有 `health(context)`。它调 `shards_.read_retrying_once(...)` 在一致的只读快照里对每个 live shard 各开一个 `plan_health`，把任务排空、`finish()` 之后用 `reachability_t::operator+=` 把各片报告相加。深度取各片最大，因为搜索要等最慢的那片走完。分片版本还提供 `reach_expansion()`，取 `widest_reach_expansion(shard_plans_)` 作为后续 reach 的广度——审计结果直接喂给修复阶段。这就是"审计一份、修一份"在多片场景下的落地方式。

### 第十四步：与精修审计列共用一张表

`health_plan` 的列不只服务于诊断。`take_in_link_if_spare` 与 `take_shallower_in_link_if_spare` 让精修在剪边时能借走一条入边，但只在还有富余时才允许——"a refusal leaves it untouched, so no node loses its last reached in-link"。`record_heal_link` 让 heal 写出一条新边后同步更新审计列，把新岛节点的深度与浅层入边数补上。审计列因此是精修期间的连通性账本：修边的同时账本跟着动，closing 审计再从同一个根扫一遍，就能准确算出这一轮接回了几个岛。理解了这一点，就明白为什么审计与修复在系统里是"两个通道、一份账本"。

<figure class="wiki-viz" data-viz="usearch-health-audit-diff" data-kind="state-diff" data-title="审计前后可达节点、入边失衡与孤岛数的只读对比"></figure>

## 一次操作里数据怎么变

设一张八节点的图，根是节点 0。节点 1、2、3 与根双向连通，节点 4 只能被根走到却没有边回到根，节点 5、6 互相指向但没有任何外部入边，节点 7 刚插入、还在水印之外。审计的宽度是 7（水印之前），节点 7 不进这次总体。

| 步 | 动作 | reached | reaches_root | 深度 | 孤岛/入边 |
|---|---|---|---|---|---|
| 0 | `start_from_(0)` | {0} | {0} | 两层深度 0 | 无 |
| 1 | 第 1 层展开 0 | {0,1,2,3,4} | 视回边 | 深度 1 写入 | in_links 累加 |
| 2 | 第 1 层标记回根 | 不变 | {0,1,2,3} | 4 的回根深度未定 | 4 无回根路径 |
| 3 | 第 2 层收敛 | 不再增长 | 不再增长 | 冻结 | 4 单向可达 |
| 4 | `recheck` 到不动点 | 不变 | 不变 | 回根深度精确 | 无下降 |
| 5 | `gather_islands_` | 不变 | 不变 | 不变 | 岛 = {4,5,6} |
| 6 | `close_islands_` | 不变 | 不变 | 不变 | 5-6 是一个强分量 |
| 7 | `count_in_and_out_links_` | 不变 | 不变 | 不变 | unlinked=2, underlinked=1 |
| 8 | `finish()` | 4 个双向 | — | from=1, to=1 | 2 类孤岛 |

报告读出来：`audited_nodes=7`，`reachable_nodes=4`（0、1、2、3），节点 4 虽被正向到达但 `reaches_root` 没置位，不算进分量；`unreached_islands` 记 5-6 这个小簇，`stranded_islands` 记那个只有出边没入边的单向点；`components` 忽略方向后数出两个弱连通块。整个过程中位图、深度列、入边计数一直在变，`nodes_[].neighbors` 一个字节都没动——这正是"审计只读"的证据。

逐条回答开头那三个诊断问题，报告里的对应关系是这样的。第一，"从根到不了多少节点"看 `audited_nodes - reachable_nodes`：7 减 4 等于 3，这 3 个就是搜索视野之外的节点——节点 4 单向、节点 5 和 6 是岛。第二，"多少条边只挂一头"看 `unlinked` 与 `underlinked`：前者数的是没有任何已到达节点指向它的条目，后者数的是入边少于出边的净流出条目，两者是逐节点统计，不是逐边统计，读的时候别把它当成边的绝对数量。第三，"有几个孤岛"看 `unreached_islands` 与 `stranded_islands`：一个是没有外部入边的小簇，一个是没有出边的小簇，两者都按强连通分量计，所以 5 和 6 互相指向只算一个岛。

### 如果此时跑 refine，报告会怎么变

如果此时有人跑 `refine`，heal 会在节点 3 与节点 5 之间加一条边。`record_heal_link` 把 5 的 `depths_from_root_` 置成 2、`shallower_in_links_` 置成 1，让账本跟上新边；同时节点 3 那边借走一条富余的入边，但 `take_in_link_if_spare` 保证它不会丢掉最后一条回头路。closing 审计再从同一个根 0 扫一遍，`reachable_nodes` 就应该涨到 6，`unreached_islands` 归零，`components` 从两个弱块合成一个。两次报告的差值就是这一轮修复的成效——而这一切都建立在"两次审计同一个根"的前提上：根若变了，差值里就掺进了抽根的随机性，再也分不清是修好了还是换了个起点看。

### 若审计期间还有插入

第 0 步的水印是 7，节点 7 刚插入、排在后面。它在本次审计的位图和深度列里没有位置，`sweep` 的任务只切到 ID 7 之前，所以它既不算进 `audited_nodes`，也不会被误判成孤岛。调用方若想把它纳入下一轮，可以调 `widen(8)` 把列扩到 8、给新节点的深度填 `unknown_depth_k`，再重扫；或者干脆重新 `plan_health`，那时 `size()` 已经是 8，根仍按种子抽出——若种子不变，抽出的根大概率还是 0，前后报告依旧可比。

## 关键取舍

**抽一根 vs 全入口点扫描。** 抽一个根很便宜，扫一遍的代价与分量大小成正比；但根抽错了会把主图误判成孤岛。系统用"沿用旧根 + 一次让位"来兜底，代价是审计结果依赖种子——同一张图换种子可能得到不同的分量大小，横向比较必须固定种子。

**双向可达判据 vs 单向可达。** 用"两个方向都通"比只用正向更严，能抓出单向连通的隐患；代价是 `reachable_nodes` 不等于"搜索一定能召回的节点数"，它只是搜索者视野的下界。一个只有入边没有出边的节点，搜索能走到，但审计不把它算进分量。

**逐层屏障 vs 一次遍历。** `advance_depth()` 把一层的所有任务等齐再推进，换来深度精确与任务可并行；代价是调用方必须写"扫任务、等屏障"的循环，不能一行 `audit()` 了事。这个接口把调度权交给调用方，是有意的——多线程与单线程共用同一套计划。

**审计只读 vs 修复改账。** 审计不写图，但需要被精修复用它的列。`take_*_if_spare` 的"借边不借最后一条"与 `record_heal_link` 的同步更新，让账本在修复过程中保持一致；代价是审计列与图状态之间存在短暂的"账本领先"窗口，closing 审计必须重扫才能确认。

## 边界与常见误解

**误解一：以为 `health` 会修图。** 不会。`health_plan` 的 `for_each_link_` 只读邻居表，不算距离也不改边；写边的是精修的 heal 与 restitch。审计给的 `reachability_t` 是一份诊断，修图要靠 `refine`。

**误解二：以为 `reachable_nodes` 等于已发布节点数。** 不等于。它只数根所在强连通分量的大小。一个从根走不到、或走得到但回不来的节点，都不算在内。`audited_nodes` 才是总体，两者的差才是"搜不到的节点数"。

**误解三：以为审计期间插入的新节点会被算进去。** 不会。审计宽度是开始时的 `size()` 水印，之后插入的节点 ID 不小于水印，`visible` 也不会在本次审计里增长。要让它们进下一次报告，得用 `widen()` 或重新 `plan_health`。

**误解四：以为抽到的根会一直是第一个节点。** 不一定。根由带种子的双射抽出，优先沿用旧根；只有旧根失效才重抽，且最大孤岛比根分量大时还会让位一次。所以横向比较两次报告必须固定种子。

**误解五：以为深度 255 是"非常深的一层"。** 不是。`unknown_depth_k = 255` 专指"没扫到"，实际最深可记录到 254，到顶后用浅层入边计数继续扩散，防止溢出绕回。

**误解六：以为 `unlinked` 与 `underlinked` 数的是孤岛。** 不是。前者数没有任何已到达节点指向它的条目，后者数入边少于出边的条目——都是逐节点的失衡计数，与孤岛的强连通分量分类是两套维度。

**误解七：以为分片审计把各片深度求和。** 不是。`reachability_t::operator+=` 把深度取各片最大，因为搜索者要等最慢的那片；只有各类计数才是相加的。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/basic/ram_index.hpp` | `health_plan` / `plan_health` | 只读审计计划与开审计入口 |
| `include/usearch/basic/ram_index.hpp` | `expand_` / `recheck_reaches_root_` | 正向逐层扩散与反向深度收敛 |
| `include/usearch/basic/ram_index.hpp` | `gather_islands_` / `close_islands_` | 孤岛收拢与非递归 Tarjan 强分量 |
| `include/usearch/basic/ram_index.hpp` | `label_islands_` / `count_in_and_out_links_` | 孤岛定标签与入边出边失衡计数 |
| `include/usearch/basic/ram_index.hpp` | `in_component` / `component_entries_` | 双向都通的分量判据与计数 |
| `include/usearch/utilities/types.hpp` | `reachability_t` | 十字段审计报告与跨片折叠 |
| `include/usearch/basic/ram_indexes.hpp` | `health` | 分片索引上的逐片审计与报告折叠 |
| `cpp/usearch/dense_index.hpp` | `health` / `deferrable` | C++ SDK 的异步健康查询入口 |
| `c/usearch/dense_index.h` | `usearch_dense_health` | C 接口的健康检查声明 |
| `src_stub/dense.cpp` | `usearch_dense_health` | C 接口的精确扫描式桩实现 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`basic/ram_index.hpp` 中 `health_plan` 与 `plan_health` 的实现，本页所有符号的出处。
- [USearch C API 文档](https://github.com/unum-cloud/usearch/blob/main/c/README.md)：`usearch_dense_health` 与 `usearch_reachability_t` 的公开调用方式。
- [Tarjan 强连通分量算法（Wikipedia）](https://en.wikipedia.org/wiki/Tarjan%27s_strongly_connected_components_algorithm)：`close_islands_()` 使用的非递归 Tarjan 背景。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：图入口点与可达性对召回率影响的理论背景。

## 与主核 / AI 的关系

主核做索引重建后会有"扫描验证"阶段，这一页给出三条可迁移的约束。

**第一，诊断与修复必须分离。** `health_plan` 只读，写边留给 heal；两份报告相减才知道修复有没有生效。AI 工程里做数据质量治理时，审计报告和修复动作也该是两个独立通道，否则无法判断某次修复是真是假。

**第二，可视性要有严格判据。** "双向可达"比"单向能走到"更严，它抓出的是"这次能召回、下次未必"的隐患。给 agent 设计图检索或依赖图时，可达性判据要写清楚是单向还是双向——用错判据会让报告系统性高估健康度。

**第三，收敛要有不动点。** 反向深度反复重扫到"一轮没有下降"才停，消除任务调度顺序的影响。任何并行迭代的收敛判据都不该是"扫了一遍"，而该是"这一遍什么都没变"——这是并行算法可复现的前提。
