---
project: vespa
feature: hnsw-insert-connect-prune
title: 插入建图：邻居探索、连边与剪枝
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp
    symbols: [connect_new_node, select_neighbors, select_neighbors_heuristic, select_neighbors_simple, shrink_if_needed, have_closer_distance, remove_link_to, max_links_for_level, internal_prepare_add_node, internal_complete_add_node, filter_valid_nodeids, search_layer]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.h
    symbols: [SelectResult, add_link_to, PreparedAddDoc, PreparedAddNode]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index_utils.h
    symbols: [HnswTraversalCandidate, HnswTraversalCandidateVector, NearestPriQ, LesserDistance, FurthestPriQ]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_graph.cpp
    symbols: [set_link_array]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_graph.h
    symbols: [get_link_array, set_entry_node, EntryNode]
---

# 插入建图：邻居探索、连边与剪枝

## 先讲个场景

你已经把向量字段声明成张量、配好了 `hnsw` 块，往里喂第一条文档。表面上看这只是一次写入，实际发生的事情远比「把一个向量存进去」复杂：C++ 核要先在图里为这个向量找位置，从入口层一路往下逐层探索候选邻居，把候选按启发式规则剪到上限，然后**不只写自己的邻居表，还要给每个被选中的邻居反向加一条指回自己的边**，最后因为加边让邻居的度数超限，再对每个邻居做一次就地收缩。一条向量插进去，图上可能 Simultaneously 改动了好几个节点的邻接链表。

更让人意外的是这件事被拆成了两半：探索候选在 `internal_prepare_add_node` 里做，真正落边在 `internal_complete_add_node` 里做，中间隔着一次读守卫与写线程的交接；图还很小时（活跃节点不到一万）甚至整个走单阶段。为什么不能一口气做完？为什么选中邻居之后还要回头收缩它们？同一个候选集合为什么换一种选法连出的边完全不同？这一页沿着 `connect_new_node` 及它调用的一串函数，把插入建图这条链路从候选探索一直拆到邻接链表的最后一次覆写。

## 一句话职责

插入建图把一条新向量变成一个图节点：在每一层用 `search_layer` 探索出候选，用 `select_neighbors` 剪到连边上界，再由 `connect_new_node` 写自己的邻居表、给每个邻居补反向边、对每个邻居调 `shrink_if_needed` 重评估其全部旧边；整个过程分 prepare 收集与 complete 落边两段，两阶段门槛之前退回单阶段直写。

## 机制是什么

### 一次插入要同时维护两个方向的边

HNSW 是无向图，但底层存储只保存「出边」：每个节点每层挂一段邻居编号数组（`LinkArray`）。要让搜索时从任意节点都能走到邻居，插入时就必须保证双向——新节点记下邻居，邻居也记下新节点。`connect_new_node` 的名字有点误导，它做的远不止「连接新节点」：它先把 `neighbors` 写进新节点自己的层，然后遍历 `neighbors` 给每个邻居调 `add_link_to` 补一条反向边，最后再遍历一遍对每个邻居调 `shrink_if_needed`。也就是说，一条插入会写「一个新节点 + N 个邻居」共 N+1 份邻接表——这正是场景里那条「为什么要改好几个节点」的答案。

### 候选来自逐层探索，不是全局排序

新节点的层数由 `RandomLevelGenerator` 决定，最高层从入口点开始下降：`while (search_level > node_max_level)` 里逐层调 `find_nearest_in_layer` 找最近入口，降到新节点的最高层后，进入 `while (search_level >= 0)` 循环，每层调一次 `search_layer`。每次探索传的宽度是 `_cfg.neighbors_to_explore_at_construction()`（默认 200），探索结果放在 `FurthestPriQ best_neighbors` 里——一个把最远候选放在堆顶的最差优先队列。这里的 200 是「每层候选宽度」而不是整条插入的总预算，每层都会重新探索并重新剪枝。

### 两种选边算法共用一份候选

`select_neighbors` 是分发点：配置里 `heuristic_select_neighbors()` 为真走 `select_neighbors_heuristic`，否则走 `select_neighbors_simple`。两个函数接收同一份候选、返回同样的 `SelectResult`（`used` 是要连的边，`unused` 是被丢弃的节点编号），但选出的集合可能完全不同。简单法按距离排序取前 `max_links` 个；启发式把候选压进 `NearestPriQ`，逐个用 `have_closer_distance` 检查「有没有更近的已选邻居把当前候选的空间遮住」，被遮住就丢进 `unused`。前者追求「绝对最近」，后者追求「空间分散」。

### 收缩是重新评估，不是截断

加反向边会让邻居的度数增长，超过该层上界时 `shrink_if_needed` 出手。它的做法不是把数组尾部截掉，而是把节点全部旧邻居重新算一遍距离，构造成候选，再交给同一个 `select_neighbors` 重新选——也就是说收缩用的是和插入完全一致的选边规则。被选中的写回，被丢弃的不仅从本节点的数组移除，还通过 `remove_link_to` 从对端节点的数组里把反向边也删掉。这个「重选 + 双向删除」保证了收缩之后图仍然是对称的。

### 它不解决什么

`connect_new_node` 不做持久化，也不刷新入口点——入口点由 `internal_complete_add_node` 在全部层连完后、发现新节点层数更高时才用 `set_entry_node` 更新。它不检查重复连边：`add_link_to` 只是把新编号 push 到数组末尾，去重靠调用方保证候选里没有自己（`filter_valid_nodeids` 里有 `CHECK(nodeid != self_nodeid)`）。它也不保证「收缩后邻居还连着新节点」——收缩按自己的距离规则重选，理论上可能把刚加的边当成最差边丢掉，这是启发式选边的固有取舍。

### 上下游是谁

- **上游**：`prepare_add_document` 判两阶段门槛，`internal_prepare_add` / `internal_prepare_add_node` 收集每层候选存进 `PreparedAddDoc`；`complete_add_document` 再交给 `internal_complete_add` / `internal_complete_add_node`。
- **下游**：`_graph.set_link_array` 把新数组写进 `LinkArrayStore`，旧数组引用被移除，交给存储层的 generation 回收；`_id_mapping.allocate_ids` 负责文档 ID 到节点编号的映射。
- **邻居**：`search_layer` 的探索、`RandomLevelGenerator` 的层数分布、`_distance_ff->for_insertion_vector` 的距离函数，分别属于查询探索、层次结构与距离算法三条装配线，这里只消费它们的产物。

<figure class="wiki-viz" data-viz="vespa-hnsw-insert-connect-machine" data-kind="step-machine" data-title="新节点从探索到落边的推进：connect_new_node 先写自己、再补反向边、最后收缩邻居"></figure>

## 数据结构长什么样

### SelectResult：选边的输出容器

`hnsw_index.h` 里的 `SelectResult` 是一个只能移动的结构体（`SelectResult(const SelectResult&) = delete`，`SelectResult(SelectResult&&) noexcept = default`）。它有两个字段：`HnswTraversalCandidateVector used` 存被选中的候选（保留距离信息），`LinkArray unused` 存被丢弃的节点编号（只要编号，因为丢弃后不再需要距离）。禁止拷贝是因为候选向量可能很大，选边在热路径上，作者用移动语义避免中途复制。两个选边函数都返回它，`shrink_if_needed` 与 `internal_prepare_add_node` 都消费它——一个是「从旧边里挑哪些留」，一个是「从候选里挑哪些连」。

### LinkArray 与双向存储的粒度

`LinkArray` 的定义是 `std::vector<uint32_t, vespalib::allocator_large<uint32_t>>`，即一段用大页分配器管理的无符号整数数组，元素是节点编号。它挂在节点的某一层上：一个节点有若干层，每层一段 `LinkArray`。`get_link_array` 走 `levels_ref → 层数组 → 该层的 link 引用` 两次解引用才能拿到，`set_link_array` 则是「新增一个新数组、把层里那格的引用原子替换、移除旧引用」的写时复制。理解这一点才知道为什么补一条反向边要整段重建数组：不是原地 push 而是复制旧数组、追加新编号、换引用。

### 候选结构体与两个优先队列

`HnswTraversalCandidate` 带 `nodeid`、`levels_ref`、`distance` 三个字段，`HnswCandidate` 再继承它加一个 `docid`。候选比较器有两个：`LesserDistance` 让距离小的排在前面，`GreaterDistance` 反之。基于它们，`NearestPriQ` 是「最近候选在堆顶」的优先队列（`std::priority_queue<HnswTraversalCandidate, HnswTraversalCandidateVector, GreaterDistance>`），`FurthestPriQ` 是「最远候选在堆顶」并额外暴露 `peek()` 返回底层容器。启发式选边用前者逐个弹最近候选；探索候选收集用后者，方便随时看到当前最差的一个。

### PreparedAddDoc 与每层连接的形态

`PreparedAddDoc` 持有写守卫与图守卫，以及一个 `nodes` 集合；每个 `PreparedAddNode` 有 `connections`，它是 `std::vector<Links>`，每层一个 `Links`。`internal_prepare_add_node` 里 `auto& links = connections[search_level]`，每个 link 是 `(neighbor.nodeid, neighbor.levels_ref)` 二元组——存 `levels_ref` 是为了稍后 `filter_valid_nodeids` 能确认邻居的层数组还有效。这份结构让「探索」与「落边」彻底分离：prepare 阶段候选可能因为并发写入失效，complete 阶段才用 `still_valid` 过滤。

### 层上界从哪里取

`max_links_for_level` 是一行三元表达式：`(level == 0) ? _cfg.max_links_at_level_0() : _cfg.max_links_on_inserts()`。第 0 层用更大的上界（工厂里是 m 的两倍），更高层用小上界（m）。注意一个容易看漏的细节：`internal_prepare_add_node` 里选边时传的是 `_cfg.max_links_on_inserts()`，**不论当前是不是第 0 层**；第 0 层的大上界只在 `shrink_if_needed` 里通过 `max_links_for_level` 生效。也就是说「新连出去的边数」与「已有边被收缩到的目标度数」用的是两个口径，这个错位是读代码时最容易混淆的地方。

<figure class="wiki-viz" data-viz="vespa-hnsw-insert-select-fork" data-kind="flow-chart" data-title="select_neighbors 的两条选边路径：启发式遮挡过滤与简单距离截断"></figure>

## 怎么实现的

### 第一步：两阶段插入的边界

插入有两套入口。冷启动阶段（`prepare_add_document` 看到 `active_nodes < _cfg.min_size_before_two_phase()`）返回 `PreparedFirstAddDoc`，`complete_add_document` 认出它不是 `PreparedAddDoc` 就直接 `add_document(docid)` 单阶段走完——`add_document` 里 `GenerationGuard no_guard_needed` 与 `GenerationGuard no_hnsw_graph_guard_needed` 都是空的，因为写线程独占。过了门槛才走 prepare/complete：`internal_prepare_add` 拿读守卫与 `make_guard()` 收集候选，`internal_complete_add` 拿到写线程后调用 `internal_complete_add_node` 真正落边。这个边界决定了下面所有连边动作都发生在 complete 阶段、在写线程的独占保护下。

### 第二步：入口点缺失就跳过整个探索

`internal_prepare_add_node` 开头先算 `node_max_level = std::min(_level_generator->max_level(), max_max_level)`（`max_max_level` 是常量 29），然后 `if (entry.nodeid == 0)` 直接 `op.nodes.emplace_back(std::move(connections))` 返回。此时图还没有入口（`get_entry_node` 返回默认构造的 `EntryNode`），新节点成为第一个节点，它没有任何邻居可连。注意它仍然把一个空的 `connections` 放进 `op.nodes`——保持节点数与子空间数对齐，complete 阶段照常 `make_node`。这是整条链路里唯一不需要探索的情况。

### 第三步：从入口层下降到新节点层

有入口时，`search_level = entry.level`，先跑一个 `while (search_level > node_max_level)`：每层调 `find_nearest_in_layer(stats, *df, entry_point, search_level)` 找该层最近点，更新 `entry_point`，然后 `--search_level`。这一步是「高层快速下降」，不收集候选，只把搜索的起点从入口的层数一路拉近到新节点的最高层。降到目标后 `best_neighbors.push(entry_point)` 把这个下降终点作为第一个候选塞进 `FurthestPriQ`——这样每层探索都不是从零开始，而是带着上一层的落点。

### 第四步：每层用 search_layer 收集候选

主循环 `while (search_level >= 0)` 每层调一次 `search_layer(stats, *df, _cfg.neighbors_to_explore_at_construction(), 0.0, false, best_neighbors, search_level, nullptr)`。注意第四参数 `exploration_slack` 传 `0.0`、末尾的 `deadline` 传 `nullptr`——建图探索既不松弛也不限时，与查询期的探索参数完全不同。`best_neighbors` 在层间复用：上一层的结果作为下一层的起点，逐层收窄。探索完立刻 `select_neighbors(best_neighbors.peek(), _cfg.max_links_on_inserts())` 剪枝，把 `used` 里的每个邻居转成 `(nodeid, levels_ref)` 存进 `connections[search_level]`；如果某候选的 `levels_ref` 取出的层数组长度不大于当前层，会打一条 warning 并跳过——说明它不够高，不能在这一层相连。

### 第五步：select_neighbors 只是一个开关

`select_neighbors` 的函数体没有任何自己的逻辑，只有 `if (_cfg.heuristic_select_neighbors())` 的二选一转发。这个布尔来自 `HnswIndexConfig`，由工厂写死为 `true`，所以实际线上路径永远是启发式；简单法只有在改 C++ 配置并重新编译后才会走到。把它单独抽成一个函数，价值在于让 prepare 探索与 shrink 收缩共用同一个选边口径——两处都写 `select_neighbors(...)`，改一处两处都变。这个「一个分发点、两个实现」的结构是理解「同一份候选两种选法」的关键：候选相同，算法不同，结果自然不同。

### 第六步：简单法只按距离截断

`select_neighbors_simple` 先把候选复制一份 `HnswCandidateVectorT sorted(neighbors)`，用 `std::sort` 加 `LesserDistance()` 按距离升序排，然后顺序遍历：前 `max_links` 个进 `result.used`，剩下的只把 `nodeid` 塞进 `result.unused`。它没有距离计算——候选进来时已经带着距离，排序即可。这条路径选出的邻居是「绝对最近的 k 个」，但它们可能全挤在空间的同一个方向上，导致图在该方向上过密、反方向过疏。这正是启发式要修复的问题。

### 第七步：启发式用遮挡规则挑分散邻居

`select_neighbors_heuristic` 先把所有候选压进 `NearestPriQ nearest`，然后循环 `while (!nearest.empty())`：取堆顶最近候选，调 `have_closer_distance(candidate, result.used)`；若返回真（已有更近邻居遮住它）就丢进 `unused`，否则收进 `used`。一旦 `used.size() == max_links`，把堆里剩余的全部倒进 `unused` 并结束。这里的关键在 `have_closer_distance`：它对候选 `get_vector`，构造插入向量距离函数 `for_insertion_vector`，然后遍历 `result` 里每个已选邻居算距离，只要有一个 `dist < candidate.distance` 就返回真。几何含义是「从新节点到这个候选的方向上，已经有更近的邻居了，连这条边是冗余的」。它还会先看候选向量是否 `non_existing_attribute_value()`——读线程里写线程可能已经删掉张量，此时直接返回真把候选挡掉，避免拿到空向量算距离。

### 第八步：complete 阶段过滤失效候选

`internal_complete_add_node` 对每个子空间的 `prepared_node` 先 `make_node` 建出节点，然后每层 `auto neighbors = filter_valid_nodeids(level, prepared_node.connections[level], nodeid)`。这个函数是 prepare 与 complete 之间的安全网：候选在 prepare 时被选中，但 complete 可能已经过了很久，期间并发写入可能让候选失效。`still_valid(nodeid, levels_ref)` 校验节点编号与层数组引用都还对得上，检查 `nodeid != self_nodeid` 排除自己，再取层数组确认 `level < levels.size()`，全过才收进有效列表。过滤后的 `LinkArray` 才传给 `connect_new_node`。这就是为什么探索与落边要拆两段：中间这段窗口必须有，失效检查也必须有。

### 第九步：connect_new_node 的三段式落边

真正改图的是 `connect_new_node`，它按顺序做三件事。第一，`_graph.set_link_array(nodeid, level, neighbors)`——把过滤后的邻居写进新节点该层。第二，`for (uint32_t neighbor_nodeid : neighbors)` 取邻居旧边，调 `add_link_to(neighbor_nodeid, level, old_links, nodeid)` 给邻居补一条指回新节点的边。第三，再遍历一遍 `neighbors` 调 `shrink_if_needed(neighbor_nodeid, level)`——因为第二步让邻居度数涨了，可能超限。三个循环的顺序不能换：必须先写自己再补反向边，否则并发读者会看到一个「邻居指向自己、自己却不认邻居」的不对称状态；收缩必须在所有反向边都加完之后，否则先收缩的邻居可能没算到后来加的边。

### 第十步：add_link_to 是整段复制后追加

`add_link_to` 定义在头文件里，函数体只有三行：`LinkArray new_links(old_links.begin(), old_links.end())` 复制旧数组，`new_links.push_back(new_link)` 追加新编号，`_graph.set_link_array(nodeid, level, new_links)` 整体替换。没有原地写，也没有去重检查。这配合 `set_link_array` 的「新增 + 原子换引用 + 移除旧引用」形成写时复制：读者持有旧 `LinkArrayRef` 的不会看到半更新状态，写线程换引用后旧引用交给 generation 回收。代价是每补一条反向边都要复制一整段邻居数组——在度数不高（默认几十）时可接受，这也是把连边上界设得较小的原因之一。

### 第十一步：shrink_if_needed 把旧边重新过一遍选边

`shrink_if_needed` 读 `old_links = _graph.get_link_array(nodeid, level)` 与 `max_links = max_links_for_level(level)`，只有 `old_links.size() > max_links` 才动手。动手时它先建 `HnswTraversalCandidateVector neighbors`，对每条旧边用 `_distance_ff->for_insertion_vector(get_vector(nodeid))` 算距离、塞进候选；再 `auto split = select_neighbors(neighbors, max_links)` 用与插入相同的规则重选；把 `split.used` 的节点编号组成 `new_links` 写回；最后遍历 `split.unused`，对每个被淘汰的编号调 `remove_link_to(removed_nodeid, nodeid, level)`。这里有两个要点：一是「重算距离」——它不信任旧边里保存的顺序，而是以当前节点向量为基准重新度量；二是「双向删除」——被淘汰的边不只从本节点移除，连对端的反向边也一起删，避免留下一侧有、一侧无的幽灵边。

### 第十二步：remove_link_to 与入口点的收尾

`remove_link_to(remove_from, remove_id, level)` 读 `remove_from` 的旧边，把不等于 `remove_id` 的编号收进 `new_links`，整段写回——同样是复制过滤、整体替换。它负责收缩时的反向删除。全部层连完后，`internal_complete_add_node` 检查 `if (num_levels - 1 > get_entry_level())`，只有新节点层数真的更高才 `set_entry_node({nodeid, levels_ref, num_levels - 1})` 把入口换成新节点。入口更新放在最后，意味着在连边过程中入口始终是旧节点，读线程看到的图始终是连通可达的。这条收尾把「探索—选边—连边—收缩—换入口」串成一个完整的、对外原子可见的插入。

<figure class="wiki-viz" data-viz="vespa-hnsw-insert-shrink-state" data-kind="collection-state" data-title="shrink_if_needed 前后邻居链表的状态变化：重算距离、重选边、双向删除"></figure>

## 一次操作里数据怎么变

拿一次具体插入看各处状态，假定第 0 层上界 32、其他层 16、探索数 200、启发式开。新节点落在第 2 层（0、1、2 三层），某邻居在第 0 层原本已有 32 条边。

| 步 | 动作 | 新节点第 0 层 | 该邻居第 0 层 | 谁被改 |
|---|---|---|---|---|
| 0 | prepare 前 | 不存在 | 32 条旧边 | 无 |
| 1 | `find_nearest_in_layer` 从入口降到第 2 层 | 未建 | 32 | 只更新 `entry_point` |
| 2 | 每层 `search_layer` + `select_neighbors` | 候选存进 `connections` | 32 | `PreparedAddDoc` |
| 3 | `filter_valid_nodeids` 过滤失效候选 | 有效列表待写 | 32 | 有效列表 |
| 4 | `make_node` 建节点 | 空邻居 | 32 | 节点与映射 |
| 5 | `set_link_array` 写自己 | 16 条邻居 | 32 | 新节点 |
| 6 | `add_link_to` 补反向边 | 16 | **33** | 该邻居 |
| 7 | `shrink_if_needed` 重选 | 16 | **32**（换边） | 该邻居 + 被淘汰对端 |

第 6、7 步是理解成本最高的两处。补反向边让邻居从 32 涨到 33，跨过上界；收缩不是把刚加的第 33 条边截掉，而是把 33 条旧边全部重算距离、用启发式重选 32 条——刚加的边可能留下，也可能被某条空间上更分散的旧边挤掉。若被挤掉的恰好是新节点，那么 `remove_link_to` 会把新节点数组里指向该邻居的边也一起删掉——结果就是这次插入在第 0 层和该邻居没有连上，但图仍然对称、仍然可达。这不是 bug，而是启发式选边「宁可少一条冗余边，不留一堆同向边」的直接后果。

如果把视角拉到整次喂数据，两阶段门槛的影响也在这张表之外：图还很小时走单阶段直写，连边同样经过 `connect_new_node` 的三段式，只是省去了 prepare/complete 的守卫交接；过了门槛才出现上表第 2、3 步的候选暂存与失效过滤。因此无论冷启动还是稳态，本页讲的探索、选边、连边、收缩四件事一步都不会少——变的只是「候选什么时候被取、由谁持有读守卫」这一层并发包装，连边与收缩的算法本身始终一致。

### 一个容易忽略的时序

`search_layer` 在 prepare 阶段用的是当时的 `_graph.nodes_size` 快照，而 `connect_new_node` 在 complete 阶段才真正改边。两阶段之间若有其他插入并发发生，prepare 选出的候选可能已经被新插入的边影响——但 `filter_valid_nodeids` 只检查「节点是否还有效」，不重新评估「它是否还是最佳邻居」。这是有意的：complete 阶段在写线程独占下做，图的一致性靠锁与 generation 保证，不靠重算所有候选。读者看到的始终是某个一致版本的图，而不是探索中途的半成品。

## 关键取舍

**启发式默认开，换空间分散换建图 CPU。** `select_neighbors_heuristic` 每收一个候选都要遍历已选邻居算距离，比简单法多一层比较；换来的是邻居在空间上散开，图的可达性更好。工厂把开关写死为 `true`，等于替用户做了这个取舍。

**双向连边换对称性，代价是 N 份邻接表被改。** 一条插入写 N+1 份数组，而且每份反向边都要整段复制重建。度数上界小（默认 m=16、底层 32）让这个代价可控——如果度数很大，一次插入的写放大就难以接受。

**收缩重评估换边质量，代价是边可能被反复改写。** `shrink_if_needed` 不信任旧边顺序，每次超限都全部重算重选；这保证收缩后的边集与插入用同一套质量规则，但也意味着一个热点节点可能被多次插入反复收缩，每次都重写整段数组。

**两阶段分离换并发安全，代价是候选可能失效。** prepare 收集与 complete 落边之间必须有失效检查 `filter_valid_nodeids`；冷启动阶段干脆退回单阶段，用独占换简单。这是「用纪律换锁」的又一处体现。

## 边界与常见误解

- **以为 `connect_new_node` 只写新节点，其实它还给每个邻居补反向边、再对每个邻居收缩**：一次插入改的是 N+1 个节点的邻接表，这才是「插一条向量为什么要改好几个节点」的真正原因。
- **以为 `select_neighbors_simple` 会重新算距离，其实它只按候选自带距离排序**：距离在 `search_layer` / `shrink_if_needed` 阶段就算好了，选边函数只做排序与截断。
- **以为第 0 层选边也用 `max_links_at_level_0`，其实 prepare 阶段无条件传 `max_links_on_inserts`**：大上界只在 `shrink_if_needed` 里通过 `max_links_for_level` 生效，「新连边数」与「收缩目标度数」是两个口径。
- **以为 `shrink_if_needed` 是截断尾部，其实它把全部旧边重算距离后用启发式重选**：刚加的边也可能被淘汰，这是质量优先的取舍。
- **以为收缩只改本节点，其实它用 `remove_link_to` 把被淘汰边的反向边也删掉**：图始终保持对称，不留单侧幽灵边。
- **以为 `have_closer_distance` 只是距离比较，其实它先挡掉张量已被删的候选**：`non_existing_attribute_value()` 为真时直接返回真，防的是读线程里的并发删除。
- **以为每个 `nearestNeighbor` 插入都会更新入口点，其实只有层数超过当前入口层才 `set_entry_node`**：入口更新放在连边全部完成之后，保证过程中图始终可达。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `connect_new_node` | 三段式落边：写自己、补反向边、收缩邻居 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `select_neighbors` / `select_neighbors_heuristic` / `select_neighbors_simple` | 选边分发、启发式遮挡、简单截断 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `have_closer_distance` | 遮挡判定与已删张量候选的过滤 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `shrink_if_needed` / `remove_link_to` | 超限重评估与双向删除 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `internal_prepare_add_node` / `internal_complete_add_node` | 两阶段探索与落边、入口点收尾 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.h` | `SelectResult` / `add_link_to` | 选边输出容器与整段复制追加 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index_utils.h` | `NearestPriQ` / `FurthestPriQ` / `LesserDistance` | 候选队列与距离比较器 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_graph.cpp` | `set_link_array` | 写时复制替换邻接表 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_graph.h` | `get_link_array` / `set_entry_node` | 邻接表读取与入口更新 |

## 参考

- [Vespa 源码：hnsw_index.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp)：连边、选边与收缩的原始实现。
- [Vespa 源码：hnsw_index_utils.h](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/tensor/hnsw_index_utils.h)：候选结构与优先队列的定义。
- [HNSW 原始论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：启发式邻居选择与分层探索的算法出处。
- [Vespa 文档：近邻搜索](https://docs.vespa.ai/en/nearest-neighbor-search.html)：图索引参数与建图行为的官方说明。

## 与主核 / AI 的关系

插入建图讲的其实是「一次写操作要在多少数据结构上维持不变量」。主核的 B+树插入只改一个页内的槽位与内容，而 Vespa 的一条向量插入要同时改 N+1 个节点的邻接表、还要保持双向对称——写放大的量级完全不同。三条对 AI 工程可迁移的判断：其一，**双向不变量必须在同一个函数里一次维护完**，`connect_new_node` 把「写自己、补反向、收缩」放在一处，避免读者看到半更新状态；其二，**"重新评估优于增量截断"**，收缩用与插入相同的规则重选，保证边集质量口径一致；其三，**当一次写要改多个邻接结构时，用写时复制与 generation 回收让读者始终看到一致版本**，这是单写多读纪律在图结构上的又一次落地。
