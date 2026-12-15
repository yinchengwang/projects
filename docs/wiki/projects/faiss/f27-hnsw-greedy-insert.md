---
project: faiss
feature: hnsw-greedy-insert
title: HNSW 建图：贪心插入、多样性剪枝与反向边归并
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/HNSW.cpp
    symbols: [add_links_starting_from, add_links_starting_from_impl, search_neighbors_to_add_dispatch, search_neighbors_to_add_fixVT, shrink_neighbor_list_inner, shrink_neighbor_list, add_link_tpl, pruned_neighbor_size, greedy_update_nearest_impl, compute_forward_links_impl, compute_forward_links_deterministic, merge_reverse_links_impl, merge_reverse_links_deterministic]
  - path: faiss/impl/HNSW.h
    symbols: [HNSW, prune_headroom, keep_max_size_level0, neighbor_range, neighbors, LockVector, VisitedTable]
  - path: faiss/IndexHNSW.cpp
    symbols: [hnsw_add_vertices_deterministic, Edge, reverse_edges, edge_counter, bstart, incoming, kBucketBits, theta, raise_entry_point]
  - path: faiss/impl/VisitedTable.h
    symbols: [VisitedTable, VisitedTableVector, VisitedTableSet, visited_table_hashset_threshold]
---

# HNSW 建图：贪心插入、多样性剪枝与反向边归并

## 先讲个场景

你已经知道 HNSW 是一张分层图：上层稀疏做导航、底层稠密做精搜。但图是怎么「长出来」的？假设你有一百万条向量要入库，每来一条新向量，你希望它连到附近的若干点，让以后查询能顺着这些边走到它；你又不希望它连太多边——边太多图就稠密，查询时每跳要算的距离爆炸，内存也吃不消。最简单粗暴的做法是「连最近的 M 个」，但那样有个隐蔽的坑：如果最近的 M 个点全挤在同一个方向，这张图就会退化成一条链——查询从反方向过来时根本没有边能跨进这个区域，贪心走法会卡在门口。

faiss 的做法分两步：**先从入口贪心搜出一批候选邻居，再按「多样性」剪枝**——新候选与已保留邻居如果彼此很近、而查询点（也就是新点）比它们都远，就说明这个候选被已保留的点「遮蔽」了，丢掉也不损失连通性。剪完再把边加上，并**同步补反向边**：新点连谁，谁就反过来连新点。这样图保持近似对称、从任意点都能走回来。这一页讲清三件事：一次插入怎么从找邻居走到加边、剪枝为什么不按最近距离硬截断、以及 faiss 当前的确定性建图怎么把双向边拆成两阶段以避免并发冲突。读完你会明白 HNSW 的「图连通且边数有上限」不是靠运气，而是靠一套明确的插入与剪枝纪律。

<figure class="wiki-viz" data-viz="faiss-hnsw-insert-steps" data-kind="step-machine" data-title="一次插入从贪心找邻居到剪枝加反向边的推进过程"></figure>

## 一句话职责

`hnsw_add_vertices_deterministic` 逐条插入向量：先 `compute_forward_links_deterministic` 从入口贪心搜候选并按 `shrink_neighbor_list` 的多样性规则剪到上限，再把反向边收集到 `reverse_edges`，由 `merge_reverse_links_deterministic` 归并到目标点的邻居表，保证图连通、边数不超上限且构建结果与插入顺序无关。

## 机制是什么

### 一次插入的三段式

faiss 当前只有一条图建路径：`IndexHNSW::add` → `hnsw_add_vertices_deterministic` → 每个新点的 `compute_forward_links_deterministic` 与后续的 `merge_reverse_links_deterministic`。`add_links_starting_from` / `add_links_starting_from_impl` 是保留的旧增量路径，逻辑同源：搜候选 → 剪枝 → 双向 `add_link_tpl`。理解任一条都能看懂机制，但读生产代码要认准确定性路径。

一次插入在数据上分三段。**第一段是「定位」**：从全图 `entry_point` 出发，在高于新点层数的层做单点贪心下降（`greedy_update_nearest_impl`），把最近点传给新点所在的层。**第二段是「搜候选」**：在新点所在的每一层，以这个最近点为起点跑一次类似查询的束搜索，`search_neighbors_to_add_fixVT` 用 `VisitedTable` 去重、按 `efConstruction` 保留最近的点，产出候选集合。**第三段是「选边与连边」**：候选经 `shrink_neighbor_list` 剪到每层的邻居上限，正向写进新点自己的邻居槽，反向边收集起来稍后归并到目标点。三段合起来就是「增量建图」的全部。

### 为什么不能只连最近的 M 个

如果只按距离取最近 M 个，遇到「一簇点都在同一侧」时图会退化：所有这些点的邻居都互相指向，从簇外几乎没有边能进簇。剪枝规则用了一个几何判据：对候选 `v1`，遍历已保留的邻居 `v2`，如果 `dist(v1, v2)` 比 `dist(v1, q)` 更近（即 v2 比查询点 q 更靠近 v1），就说明 v1 与 q 之间「隔着」一个已保留点 v2，走 q→v2→v1 比直接连 q→v1 更自然，这条边冗余，丢掉。源码注释原话是「v1 is bad if some previously-kept neighbor v2 is closer to v1 than the query」。这不是按距离截取，而是按「谁遮蔽了谁」来挑，保留下来的邻居在空间上更分散——这就是「多样性剪枝」的含义，也是 HNSW 图连通性的工程保证。

### 反向边与近似对称

新点连向某个目标后，目标也要连回新点，否则从目标走不回新点，图就不再对称可达。旧路径 `add_links_starting_from_impl` 里先对新点的候选逐个 `add_link_tpl(pt_id, other_id)`，再对 `neighbors_to_add` 里每个目标加锁并 `add_link_tpl(other_id, pt_id)`——正反两次都调用同一个加边函数，目标邻居表满时同样会触发剪枝。确定性路径把这件事拆开：阶段 A 只写新点自己的槽（对当前快照只读），把「谁该反向连我」记成 `pt_reverse_edges`；阶段 B 按目标分组，把这些入边归并进目标槽。两阶段之间没有锁竞争，结果也不受线程数影响。

## 数据结构长什么样

### 候选队列与访问表

`search_neighbors_to_add_fixVT` 的局部状态有两个：一个是 `std::priority_queue<NodeDistCloserT<C>> link_targets`（候选堆，top 是最差候选，满了就弹掉最差的），一个是 `VisitedTable vt`（访问标记表，防止同一节点被多条路径重复计算）。候选堆的规模由 `efConstruction` 控制：参考实现里 `results.size() < efConstruction || C::cmp(results.top().d, dis)` 决定是否入堆，超过上限就 `pop`。`VisitedTable` 有两种实现——`VisitedTableVector` 用版本化字节数组，`set` 时比较 `visited[no] == visno`，`get`/`set` 快；`VisitedTableSet` 用 `unordered_set`，构造 O(1)、`advance` 只做 clear。选哪个由 `visited_table_hashset_threshold` 与 `use_visited_hashset` 决定，工厂方法 `VisitedTable::create` 封装这个判断，按图的规模自动挑选更合适的实现，调用方不必关心内部用的是位图还是哈希集合。

| 局部状态 | 形态 | 作用 |
|---|---|---|
| `link_targets` | 优先队列 `NodeDistCloserT<C>` | 候选邻居，top 为当前最差，满时淘汰 |
| `vt` | `VisitedTableVector` 或 `VisitedTableSet` | 一次搜索内去重，避免重复算距离 |
| `pt_reverse_edges` | `vector<pair<storage_idx_t, int>>` | 阶段 A 收集的反向边：(目标点号, 层号) |
| `reverse_edges` | `vector<Edge>` | 全批反向边缓冲，按目标分组后归并 |
| `incoming` | `vector<storage_idx_t>` | 某个目标在本轮收到的入边源点列表 |

### `Edge` 结构与反向边缓冲

`hnsw_add_vertices_deterministic` 里定义一个局部 `struct Edge`，只有三个字段：`int level`、`HNSW::storage_idx_t dest`、`HNSW::storage_idx_t src`。阶段 A 里 `pt_reverse_edges` 记的是 `(目标, 层)`，写进全局 `reverse_edges` 时转成 `{目标层, 目标点, 新点}`。缓冲按本批所有点邻居槽总数上界一次性分配（`cap_sum`），用 `edge_counter.fetch_add` 无锁领取写入区间——默认初始化以保证未写槽不会被读。阶段 B 先用 `bstart` 按 `dest & kBucketMask`（`kBucketBits = 8`，即 256 个桶）做计数排序，再用原地循环置换把每条边放进目标对应的桶，保证每个目标由恰好一个线程归并，彻底免去锁。

### `prune_headroom` 与槽数余量

`prune_headroom` 默认 0.2，`pruned_neighbor_size(max_size, headroom)` 返回 `max_size - max_size * clamp(headroom, 0, 0.5)`。也就是说剪枝目标不是塞满 `max_size`，而是留出 20% 空槽。注释解释这是「为后续插入留空间、避免 O(n²) 开销与频繁剪枝节点的锁竞争」。`keep_max_size_level0` 为真时，被剪掉的 outsiders 会被补回来直到填满 `max_size`——这个开关服务于 `GpuIndexCagra::copyFrom(IndexHNSWCagra*)` 的兼容性。所以邻居表实际有效长度是「上限减去余量」，第 0 层在特定开关下才填满。

<figure class="wiki-viz" data-viz="faiss-hnsw-prune-fork" data-kind="flow-chart" data-title="邻居超上限时的多样性剪枝分叉判定"></figure>

### 邻居槽的前缀有效形态

`neighbors` 扁平数组里每个点每层一段槽，空槽是 `-1`。`add_link_tpl` 先看 `neighbors[end - 1] == -1`：若末端为空，向前找第一个非空位置插进去即可；否则把新边与现有邻居全放进 `resultSet`、按上限剪枝、再写回。确定性路径写正向边时也用同样的前缀填充：`while (i < end) neighbors[i++] = -1` 把剩余槽清空。读取方遇到 `-1` 就 `break`，所以邻居表永远是「有效前缀 + 空尾」的形态，不会出现中间空洞。这个约定贯穿建图与查询。

## 怎么实现的

### 第一步：入口确定与按层分桶

`hnsw_add_vertices_deterministic` 开头若 `n == 0` 直接返回。`prepare_level_tab(n, preset_levels)` 先给新点定层，若 `entry_point == -1` 就把最高层桶的第一个点设为入口并记下 `max_level`；若某批出现比 `max_level` 更高的点，只置 `raise_entry_point = true`，等这批的边都连好再真正抬高入口——注释明确说提前抬高会让已插入的整张图变成孤儿。接着按每个新点 `levels[pt_id] - 1` 建直方图与桶排序 `order`，从最高层桶往第 0 层处理。每个桶内先用 `rng2` 做随机置换，去掉数据集原始顺序带来的偏置。`init_level0 = false`（CAGRA 导入）时从层 1 开始，跳过 level-0-only 桶。

### 第二步：批次上限与提前中断

桶内不是一次性处理完，而是「前缀倍增」分批：`theta = max(1, 0.02 * ntotal)` 是单批大小上界（ParlayANN 里的 theta），`grow = min(done == 0 ? 1 : done, theta)`，批次从 1 个开始逐步翻倍直到桶尾。这样先插入的点可作为后插入点的导航基础。每批处理时都按 `check_period = InterruptCallback::get_period_hint(max_level * d * efConstruction)` 轮询中断——注释说一批可能占全索引 2%，只在批边界轮询会耗时数分钟。阶段 A 里用 `interrupt` 标志配合 OpenMP，每 `check_period` 次检查一次 `InterruptCallback::is_interrupted()`，被中断就抛错退出。

### 第三步：阶段 A 的正向边计算

每个新点在阶段 A 里先 `set_query(*dis, pt_id)` 把距离计算机指向自己，然后调 `compute_forward_links_deterministic`。它内部按 `is_similarity` 分派到 `compute_forward_links_impl<C_distance>` 或 `<C_similarity>`。函数先从 `entry_point` 出发，在「新点不存在的更高层」用 `greedy_update_nearest_impl` 贪心下降；然后在新点所处的每层，以传下来的最近点为入口调 `search_neighbors_to_add_dispatch`，搜出候选。这一步只读当前图快照——新点自己的槽还没接进图，其他点的槽对整批都保持不可变，所以批内可以并行。

### 第四步：搜候选的访问去重

`search_neighbors_to_add_dispatch` 按 `VisitedTable` 的具体类型（`VisitedTableVector` 或 `VisitedTableSet`）派发到 `search_neighbors_to_add_fixVT`。它把入口点先 `results.emplace` 和 `vt.set`，然后 `while (!candidates.empty())` 从候选堆取最近节点，遍历邻居槽，`if (!vt.set(nodeId)) continue` 跳过已访问点，对新点算 `qdis(nodeId)` 并按 `efConstruction` 门槛决定是否入 `results` 与 `candidates`。这就是「一次插入的搜索边界」：靠访问标记表控制，一条插入最多扩展 `efConstruction` 规模的前沿，不会把整张图走遍。参考版与优化版（4 个邻居一组批量算距离）在 `test_hnsw.cpp` 里对照，生产走优化版。

### 第五步：候选剪枝的几何判据

搜到候选后，`M = nb_neighbors(level)` 取本层邻居上限，`shrink_neighbor_list_inner` 把候选转成 `NodeDistFartherT` 堆再调 `shrink_neighbor_list`。后者从最近的候选开始，对每个 `v1` 遍历已保留的 `v2`，用 `qdis.symmetric_dis(v2.id, v1.id)` 算两者距离，若 `Comp::cmp(dist_v1_q, dist_v1_v2)` 成立就判定 v1 被遮蔽、`good = false`，跳过；否则保留。保留数达到 `max_size` 就返回。`keep_max_size_level0` 时把被遮蔽的候选收进 `outsiders`，最后补填到上限。这段逻辑决定「上限不是硬截断」——被丢掉的是被遮蔽的点，不是简单的第 M+1 近。

### 第六步：写正向边与收集反向边

剪枝完成后，新点在自己每层的邻居槽里写候选点号：`begin/end = neighbor_range(pt_id, level)`，`i = begin`，逐条 `hnsw.neighbors[i++] = other_id`，剩余槽填 `-1`。若 `other_id == pt_id`（新点自己是入口时出现）则跳过。每写一条正向边就 `pt_reverse_edges.emplace_back(other_id, level)`——这是「谁要反向连我」的清单。注意此时新点不可达，对同批其他点的快照没有影响，整个阶段 A 无锁且线程数无关。

### 第七步：阶段 B 的反向边分组

阶段 A 产出的 `pt_reverse_edges` 汇总到全局 `reverse_edges` 缓冲后，阶段 B 先按 `dest & kBucketMask` 计数排序填 `bstart`，再原地置换把每条 `Edge` 放进目标桶；每个桶由一个线程处理，桶内先按 `(level, dest)` 排序，再把相同 `(level, dest)` 的边的 `src` 收进 `incoming`。这样每个目标点在本轮的所有入边集中在一次调用里——`merge_reverse_links_deterministic(*dis, dest, level, incoming, keep_max_size_level0 && level == 0)`。注释直说「src order does not matter; the merge re-sorts each set」，所以阶段 A 的写入顺序不影响结果。

### 第八步：反向归并的确定性剪枝

`merge_reverse_links_impl` 把目标点现有邻居与 `incoming` 合并：先排序去重、跳过 `v == node` 的自环；若总数不超过上限就直接写回；否则构造 `(距离, id)` 数组，按「距离优先、id 兜底」排序——这个 id 兜底让并列距离的结果与收集顺序无关，是确定性的关键。接着用与正向剪枝相同的遮蔽判据挑出 `kept`，按 `pruned_neighbor_size(max_size, prune_headroom)` 限额，`keep_max_size_level0` 时补 outsiders。最后写回邻居槽、尾部填 `-1`。正反两条路径共用同一套剪枝几何与 headroom，保证两侧度数可比。

### 第九步：从阶段 B 到下一批

阶段 B 全部桶归并完成后 `InterruptCallback::check()`，`s = e` 推进批次边界。若 `raise_entry_point` 为真，此时才设 `hnsw.max_level = pt_level`、`entry_point = order[i0]`——入口点接好了边，不会孤儿化。然后进入下一批，重复阶段 A/B。整层桶处理完 `i1 = i0`，继续下一层。循环结束后按 `init_level0` 断言处理边界。这套「分层 → 分桶 → 分批 → 两阶段」的结构，把原本需要全局锁的增量建图变成一组可并行的局部操作。

### 第十步：与旧增量路径的对照

`add_links_starting_from` / `add_links_starting_from_impl` 保留了单条插入的直白形态：搜候选 → `shrink_neighbor_list_inner` 剪枝 → 先连正向、再对 `neighbors_to_add` 逐个加锁连反向，全程用 `LockVector locks` 保护并发。`add_link_tpl` 在槽满时把新边和旧邻居一起放 `resultSet` 重剪，保证度数不超上限。确定性路径把「加锁逐条补反向边」换成「按目标归并批量补」，换来线程数无关的确定性；两条路径的剪枝判据与 headroom 完全一致，理解一条就能迁移到另一条。

### 第十一步：插入闭环与可复现性

把十一步串起来：定层分桶 → 批次推进 → 阶段 A 从入口贪心定位、搜候选、多样性剪枝、写正向边并记反向边 → 阶段 B 按目标归并反向边、同判据再剪枝 → 批末抬高入口 → 下一批。每一步的输入都只依赖已连好的图快照与固定的比较器，不依赖线程调度；`rng(12345)` 定层、`rng2(789)` 桶内置换、剪枝并列按 id 兜底，三者一起让同一批数据建出的图完全可复现。这是 faiss 当前默认走确定性建图的原因——可复现的图更容易做召回对照与问题定位。

## 一次操作里数据怎么变

以一次插入新点 `pt_id = 9`、`levels[9] - 1 = 1`（在 L1/L0）、`M = 4`（L0 八槽、L1 四槽）为例，看状态怎么推进。

| 步 | 动作 | 点 9 的槽 | 目标点槽 | 临时状态 |
|---|---|---|---|---|
| 0 | 定层分桶 | 未写入 | 不变 | `offsets` 已按层扩展，槽全 -1 |
| 1 | 上层贪心 | 未写入 | 不变 | `nearest` 从 entry_point 换到 L1 近点 |
| 2 | L1/L0 搜候选 | 未写入 | 不变 | `link_targets` 装候选、`vt` 标访问 |
| 3 | 多样性剪枝 | 未写入 | 不变 | 候选被遮蔽判据筛到上限 |
| 4 | 写正向边 | L1/L0 槽填目标号 | 不变 | `pt_reverse_edges` 记下反向边 |
| 5 | 反向归并 | 不变 | 目标槽加入 9 | `incoming` 按目标分组 |
| 6 | 抬高入口（若需要） | 不变 | 不变 | `entry_point` / `max_level` 更新 |

关键观察：**第 4 步只改新点自己的槽，第 5 步只改目标点的槽**，两者之间靠 `reverse_edges` 传递意图。正向与反向用同一个剪枝判据，但各自独立剪——所以一条 "+9" 的正向边不一定在目标侧也保留下来（目标侧槽可能已满且 9 被遮蔽）。这叫「近似对称」而非严格对称：绝大多数边双向存在，但不保证每一条都对称。

<figure class="wiki-viz" data-viz="faiss-hnsw-candidate-state" data-kind="collection-state" data-title="建图过程中候选堆与访问标记表的状态变化"></figure>

### 一次插入的搜索边界

`efConstruction` 决定候选堆能留多少点，`VisitedTable` 决定哪些点不会被重复算距离。两者一起划出一次插入的搜索边界：从入口出发最多扩展 `efConstruction` 规模的前沿，访问过的点不再进队列。调大 `efConstruction` 能找到更多更好的候选，建图更慢但图质量更高；调小则更快但容易漏掉好邻居。这个参数只在建图期生效，图建好后改它没有意义——与 `efSearch` 可在查询期覆盖形成鲜明对照。

### 边数上限的两道闸门

第一道是 `M = nb_neighbors(level)` 决定的物理槽数：第 0 层 `2*M`、上层 `M`，再多也写不进去。第二道是 `pruned_neighbor_size` 留出的 headroom：即便槽够，剪枝也只填到 `max_size * (1 - prune_headroom)`。两道闸门一起保证度数有上限且留有余量。`keep_max_size_level0` 打开时第 0 层会补满，这是为 GPU 拷贝兼容留的特例。

### 临时状态的生命周期

`link_targets`、`vt`、`pt_reverse_edges` 都是一次插入（或一个子阶段）的局部状态，生命周期到此结束；`reverse_edges` 跨越阶段 A 与 B，但只在当前批次内有效，归并完就丢弃。持久化的只有 `neighbors` 数组里写入的边与可能的 `entry_point` 更新。理解这个区分很重要——建图期的临时状态不进入索引文件，`write_index` 序列化的是最终的图结构。

## 关键取舍

### 取舍一：多样性剪枝换连通性，牺牲最近的 M 个

按遮蔽判据挑邻居让边在空间上更分散，图从任意方向都能进入；代价是某些很近的点对可能没有直连边，要靠一两跳中转。这是用「局部 shortest path 可替代性」换「全局连通性」，是 ANN 图索引的经典折中。

### 取舍二：两阶段无锁换确定性，牺牲即时反向边

阶段 A 只写自己的槽、阶段 B 按目标归并，全程无锁且结果与线程数无关；代价是反向边不能立即生效，要等批次结束。相比旧路径「加锁逐条补反向边」，这在批量入库时吞吐更高、可复现性更好。

### 取舍三：headroom 换插入友好，牺牲初始度数

留出 20% 空槽让后续插入不必每次都触发重剪；代价是初始图的平均度数低于物理上限。对频繁增量插入的场景这是划算的——一次重剪的代价远高于多留几个空槽。

### 取舍四：id 兜底排序换可复现，牺牲一点排序自由度

反向归并时并列距离按 id 排序，让结果与边的收集顺序无关；代价是并列距离的点对不能按「先来后到」偏好保留。对调试与对照来说，可复现比微小的偏好更有价值。

## 边界与常见误解

**误解一：以为剪枝就是截最近的 M 个。** 不是。`shrink_neighbor_list` 按遮蔽判据剔除「被已保留点挡住」的候选，保留下来的邻居更分散；被丢的不一定是第 M+1 近。

**误解二：以为正向边与反向边一次写成。** 确定性路径分两阶段：阶段 A 写自己的槽并收集 `pt_reverse_edges`，阶段 B 按目标归并反向边。两者之间隔着一个全局缓冲。

**误解三：以为邻居表会填满物理槽。** 通常不会。`prune_headroom` 默认 0.2，剪枝目标只有上限的 80%；只有 `keep_max_size_level0` 打开时第 0 层才补满。

**误解四：以为图是严格对称的。** 不是。正反两侧各自剪枝，一侧保留的边另一侧可能因槽满或遮蔽被剪掉，只能保证近似对称。

**误解五：以为入口点来了更高层的新点就立刻抬高。** 不是。`raise_entry_point` 延迟到批次结束才生效，提前抬高会让已插入的图变成孤儿。

**误解六：以为 `add_links_starting_from` 是生产路径。** 当前 `IndexHNSW::add` 只走 `hnsw_add_vertices_deterministic`。旧路径保留作参考与对照，逻辑同源但不是生产入口。

**误解七：以为 `efConstruction` 查询时也能覆盖。** 不能。只有 `SearchParametersHNSW` 的 `efSearch` / `check_relative_distance` / `bounded_queue` 能在查询期覆盖；`efConstruction` 只在建图期生效。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/HNSW.cpp` | `compute_forward_links_impl` | 阶段 A：贪心定位、搜候选、写正向边 |
| `faiss/impl/HNSW.cpp` | `search_neighbors_to_add_fixVT` | 候选搜索的访问去重与 efConstruction 门槛 |
| `faiss/impl/HNSW.cpp` | `shrink_neighbor_list` | 多样性剪枝的遮蔽判据 |
| `faiss/impl/HNSW.cpp` | `merge_reverse_links_impl` | 阶段 B：反向边归并、id 兜底确定性剪枝 |
| `faiss/impl/HNSW.h` | `prune_headroom` / `keep_max_size_level0` | 剪枝余量与第 0 层补满开关 |
| `faiss/IndexHNSW.cpp` | `hnsw_add_vertices_deterministic` | 分层分桶、批次推进、两阶段建图 |
| `faiss/impl/VisitedTable.h` | `VisitedTableVector` / `VisitedTableSet` | 建图搜索的两种访问去重实现 |

## 参考

- [faiss 官方仓库：HNSW.cpp 与 IndexHNSW.cpp](https://github.com/facebookresearch/faiss)：确定性建图、连边与剪枝的实现出处。
- [HNSW 原始论文（Malkov & Yashunin）](https://arxiv.org/abs/1603.09320)：邻居选择启发式与 efConstruction 的理论背景。
- [ParlayANN：并行近邻图构建](https://github.com/ParlayANN/ParlayANN)：批次上界 theta 与并行建图的工程来源。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）的 `hnsw.c` 与主核手写图索引走的是「插入路径上不写索引日志、崩溃后 reindex」的路子，faiss 的确定性建图则把整份图序列化。两者对「建图是一次性派生计算」的判断一致，但工程手段不同。

**无锁并行对应事务隔离。** faiss 用「阶段 A 只读快照、阶段 B 按目标分组」避免并发冲突，本质是给建图划了一个清晰的读写边界；主核用 latch 与事务隔离保护页结构。前者把并发控制前移到算法结构里，后者靠通用数据库机制。

**遮蔽判据对应查询规划。** 多样性剪枝问的是「这条边能不能被两跳替代」，查询规划器问的是「这个索引能不能被另一个索引覆盖」——都是在挑「保留什么」而不是「堆多少」。给 agent 设计检索结构时，边的价值要看它在整体路径里的可替代性。

**可复现性对应可审计。** 固定种子、批次结构、id 兜底排序让同一批数据建出的图一致；主核靠 WAL 与 checkpoint 让状态可重放。两条路都指向同一个目标：出了问题能重放、能对照。

对 agent 工程，这一页给出四条启示。其一，**连边要按可替代性剪，不按最近距离截**：图要连通，不能退化成单向链。其二，**双向边要么同步写、要么两阶段归并**：别让图丢失反向可达性。其三，**并发冲突优先靠结构拆分解决**：按目标分组比加锁更可扩展。其四，**结果要与执行顺序无关**：并列时按 id 兜底，让构建可复现、可审计。
