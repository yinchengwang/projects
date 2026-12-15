---
project: qdrant
feature: graph-layers-healer
title: 图链修复：GraphLayersHealer 补回被删邻居
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/index/hnsw_index/graph_layers_healer.rs
    symbols: [GraphLayersHealer, search_shortcuts_on_level, heal_point_on_level, heal, save_into_builder, old_to_new, point_deleted, to_heal_count]
  - path: lib/segment/src/index/hnsw_index/hnsw/build/healing_builder.rs
    symbols: [HealingBuilder, build_main, BlockSeeds]
  - path: lib/segment/src/index/hnsw_index/links_container.rs
    symbols: [LinksContainer, fill_from_sorted_with_heuristic, connect_with_heuristic, ItemsBuffer]
  - path: lib/segment/src/index/hnsw_index/graph_layers_builder.rs
    symbols: [GraphLayersBuilder, add_new_point, LockedLayersContainer]
  - path: lib/segment/src/index/visited_pool.rs
    symbols: [VisitedPool, VisitedListHandle, check_and_update_visited]
  - path: lib/segment/src/vector_storage/raw_scorer.rs
    symbols: [RawScorer, new_raw_scorer, score_points, score_internal]
---

# 图链修复：GraphLayersHealer 补回被删邻居

## 先讲个场景

一次段优化把一万个点里的八百个判成已删除，剩下的九千二百个要搬到新段。优化器没有重跑一遍 HNSW 建图——那样太贵——而是把旧图的邻接表照搬过来，再用一张 `old_to_new` 映射把旧点号翻译成新点号。问题出在翻译这一步：某个存活点的邻接表里有一条边指向旧点 317，而 317 恰好在那八百个被摘掉的点里，`old_to_new[317]` 是 `None`。这条边在新图里没有落点，成了一条悬空边。

悬空边不只是"多存了一个无效整数"。图搜索从入口逐层贪心下降、零层宽束扩散，每一步都靠邻居表取下一批候选；一旦某个高频入口的若干条边指向已删点，游走就会在这些死路上浪费打分预算，甚至整个局部区域的可达性被切断，本该召回的点因为路径断了而再也走不到。更隐蔽的是反向边：A 曾把 B 写进邻居，B 被删后 A 这边没改，可如果 B 的其它邻居也曾把 A 当桥，删点会在图里留下成片的"半断链"。

qdrant 在优化期离线做这件事：新段建图时，`HealingBuilder::build_main` 先把旧图交给 `GraphLayersHealer`，它扫描每一层的链接容器，把所有含已删邻居的 `(point, level)` 挑出来放进 `to_heal`，然后对每个待修复点做一次"穿过已删子图找边界点"的搜索，拿到的边界点按启发式补进邻接表，最后把结果连同 `old_to_new` 翻译一起写回 `GraphLayersBuilder`。这一页讲的就是这条修复链：怎么找坏边、怎么在已删区域里找可用的替代邻居、以及为什么反向边必须一并补上。

## 一句话职责

`GraphLayersHealer` 在段优化迁移旧 HNSW 图时，按 `old_to_new` 映射识别邻接表中指向已删点的悬空边，对每个受影响点在每一层用 DFS 穿过已删点子图、收集"未删除的边界点"作为替代邻居，经 `LinksContainer::fill_from_sorted_with_heuristic` 剪枝补链并回填反向边，最后在 `save_into_builder` 里把链接的旧点号翻译成新点号灌进新图构建器。

## 机制是什么

### 坏边的来源：映射翻译不是图重建

段优化的迁移路径里有一条"复用旧图"的快路：`HealingBuilder` 保留旧图的层级与链接，只把点号换掉。`old_to_new` 是一个按下标索引的 `Vec<Option<PointOffsetType>>`——存活点映射为新点号，删除点是 `None`。链接容器里存的是旧点号，所以只要邻居被删，翻译就没有目标。

`GraphLayersHealer::new`  construction 期就在找这些坏边：它对旧图的每个 `(point, level)` 调 `to_edges_impl`，用 `fill_from` 复制该点在该层的前 `level_m` 条链接到一个 `LinksContainer`，然后 `container.iter().any(|neighbor| old_to_new[neighbor as usize].is_none())`——只要有一个邻居是删除点，这个 `(point, level)` 就进 `to_heal`。注意这里检查的是"报告的邻接表"，而 `to_edges_impl` 只给出前 `level_m` 条；超出预算的边不参与判断，因为它们本来也不会被写进新图。

### 修复发生在"建新图"而非"查旧图"

这个时序很关键。`build_main` 先 `old.populate_links()` 把旧图链接载入，再 `migrate.start()`，构造 healer、`to_heal_count()` 拿进度总量、`heal` 并行跑修复、`healer.save_into_builder(&local.graph)` 写回构建器，最后才把缺的点用普通 HNSW 插入。也就是说修复是**离线迁移的一部分**：它有线程池、有进度计数、有 `check_process_stopped` 取消点，但不在查询热路径上。这正是"坏边先摘除、再按邻居重连"能做得比较彻底的原因——不用考虑在线读的一致性窗口。

### 普通搜索与修复搜索的方向恰好相反

`search_shortcuts_on_level` 的注释把差异写得很清楚。普通 `search_on_level` 是 BFS（队列）：已删除点被忽略，未删除点既进结果也进搜索队列。修复搜索是 DFS（栈）：已删除点进搜索队列但不进结果，未删除点进结果但不进搜索队列。换言之，它在"已删子图"的范围里走，只把删除区与非删除区的**边界点**当成候选。这些边界点就是替补邻居——它们没被删、又与被修复点在图上相邻（只隔了一条已删边），最有可能维持原有的导航连通性。

### 剪枝与反向边同等重要

找到边界点后不能直接塞进邻接表：`heal_point_on_level` 先保留当前链接里所有未删除的 `valid_links`，再把 `shortcuts` 按分数排序后交给 `fill_from_sorted_with_heuristic`，预算是 `level_m - valid_links.len()`——只补缺的槽位。启发式会跳过与已选点近似 redundant 的候选，避免补进一片方向相同的邻居。补完正向边后，循环 `container` 对每个新链接取写锁，若对方还没有指回本点的边，就用 `connect_with_heuristic` 加上反向边。少这一步，图就变成单向的：从 A 能到 B，从 B 回不到 A，游走的可达性依旧是断的。

<figure class="wiki-viz" data-viz="qdrant-healer-broken-links" data-kind="graph-relate" data-title="旧图邻接表指向已删点的悬空边与可替代的边界点"></figure>

### 它不解决什么

它不删除旧段、不改 `old_to_new` 本身，只改链接；它不处理 `level_m` 之外的边（那些边本就不写回）；它不做全图连通性证明——启发式剪枝后仍不保证每个点都可达，只是把明显断掉的边补上；它也不重算点的层级，点的 level 原样保留。删除点本身由 id_tracker 与位图负责，healer 只把它们当"不可用节点"看待。

### 上下游是谁

上游是 `lib/segment/src/index/hnsw_index/hnsw/build/healing_builder.rs` 的 `HealingBuilder::build_main`，在 `has_main_graph()` 为真时才走修复；`BlockSeeds` 负责 payload 块的种子链接，是同一迁移路径的兄弟机制。下游是 `GraphLayersBuilder::add_new_point`，它把修复后的链接按新点号写入新图层；打分由 `RawScorer` 提供——有量化用 `quantized_vectors.raw_scorer(query)`，否则用 `new_raw_scorer(query, vector_storage)`。访问去重借用 `VisitedPool`，与搜索路径共享同一套池化结构。

## 数据结构长什么样

### GraphLayersHealer 的五个字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `links_layers` | `Vec<LockedLayersContainer>` | 旧图每层链接的可写副本，按旧点号索引，每个容器是 `RwLock` 包住的 `LinksContainer` |
| `to_heal` | `Vec<(PointOffsetType, usize)>` | 待修复的 `(旧点号, 层号)` 清单，构造期一次算好 |
| `old_to_new` | `&[Option<PointOffsetType>]` | 旧点号到新点号的映射，删除点为 `None`；既是坏边判据也是最终翻译表 |
| `hnsw_m` | `HnswM` | 各层的连接数预算，`level_m(level)` 给出该层最多几条边 |
| `ef_construct` | `usize` | 修复搜索时 `FixedLengthPriorityQueue` 的容量，决定能收集多少边界候选 |

`visited_pool` 是第六个字段，类型为 `VisitedPool`，给并行修复的每个任务借出一张访问表。`to_heal_count()` 只返回 `to_heal.len()`，供上层 `migrate.track_progress` 建立进度条——修复粒度是"点×层"，不是"点"。

### LockedLayersContainer 与 LinksContainer

`LockedLayersContainer` 来自 `graph_layers_builder.rs`，本质是 `RwLock<LinksContainer>` 的一层封装，`to_edges_impl` 提供只读遍历、`links(point_id, level)` 给出可写句柄。`LinksContainer` 自己只有两个字段：`links: Vec<PointOffsetType>` 与 `processed_by_heuristic: u32`。后者记录"已经过启发式筛选的边数"，`fill_from` 与 `fill_from_sorted_with_heuristic` 都会重置它，`connect_with_heuristic` 会把它清零以防后续误用启发式前提。

关键方法是 `fill_from_sorted_with_heuristic`：它按候选分序遍历，对每个候选与已选边两两算 `is_redundant`，冗余就跳过，否则入选并记下分数，直到凑满 `level_m`。`heal_point_on_level` 传的候选来自 `FixedLengthPriorityQueue::into_iter_sorted()`，所以"按分数优先"与"方向多样性"两条要求同时满足。

### 修复搜索的四个容器

`search_shortcuts_on_level` 里同时出现四个局部容器：

| 容器 | 类型 | 角色 |
|---|---|---|
| `visited_list` | `VisitedListHandle` | 从池里借出的访问表，标记已处理过的点号 |
| `nearest` | `FixedLengthPriorityQueue<ScoredPointOffset>` | 结果集，容量 `ef_construct`，只装未删除的边界点 |
| `neighbours` | `Vec<PointOffsetType>` | 每轮复用的邻居临时缓冲，容量 `2 * limit` |
| `pending` | `Vec<ScoredPointOffset>` | DFS 栈，只装已删除点，`pop()` 取下一个待探索节点 |

`scores_buffer` 是配套的分数缓冲，长度按 `neighbours` 扩容后交给 `score_points` 原地写分。`pending` 用栈而不是队列是刻意的：注释里写着"以后可以换成真正的优先队列，以便在已删子图里朝更优分数导航"——当前实现是深度优先，先钻到底再回溯。

### ItemsBuffer 与反向边写入

`ItemsBuffer` 定义在 `links_container.rs`，是 `connect_with_heuristic` 的临时工作缓冲。反向边循环里 `let mut items = ItemsBuffer::default();` 只创建一次，在多个目标点的写锁之间复用，避免每条边都分配一次。这也解释了为什么反向边要在正向边写完之后集中补——它需要一个稳定的 `container` 作为遍历源。

### old_to_new 的双重身份

同一张映射在修复里扮演两个角色。构造期它是"坏边探测器"：`point_deleted(point)` 就是 `self.old_to_new[point as usize].is_none()`。收尾期它是"翻译表"：`save_into_builder` 遍历 `links_layers`，先把自身旧点号经 `old_to_new` 换成新点号（删除点整条跳过），再把每条链接也 `filter_map(|link| self.old_to_new[link as usize])` 翻译一遍。也就是说，修复阶段所有内部计算都用旧点号，直到 `add_new_point` 之前才统一换到新空间——这让"已删点"在整个修复过程中始终可索引，`old_to_new[deleted] == None` 才是唯一判据。

<figure class="wiki-viz" data-viz="qdrant-healer-heal-steps" data-kind="step-machine" data-title="逐条扫描链接表修复坏边的推进过程" steps="6"></figure>

## 怎么实现的

### 第一步：构造期登记待修复点

`GraphLayersHealer::new` 遍历旧图的链接，用 `to_edges_impl` 的回调把每一层的前 `level_m` 条边复制进 `LinksContainer`，并检查是否存在 `old_to_new[neighbor].is_none()`。命中就把 `(point_id, level)` 压进 `to_heal`。这一步把"哪些点需要修"全部前置，后面的并行 `heal` 只处理清单，不再重复扫描全图。

### 第二步：找已删子图的入口

`search_shortcuts_on_level` 从待修复点 `offset` 出发。它先 `visited_list.check_and_update_visited(offset)` 标记自身，再读 `links_layers[offset][level]`：已删邻居压进 `neighbours`，未删邻居只标记 visited 不压入——因为它们本来就和待修复点直连，不需要当"桥"。随后 `scorer.score_points(&neighbours, ...)` 给这批已删入口打分，装进 `pending` 栈。如果运气不好一个已删邻居都没有，`pending` 为空，`nearest` 也为空，修复就只剩"保留 valid_links"这一步——这不是错误，说明该点的边本来就都指向存活点，它被放进 `to_heal` 只是因为超出了前 `level_m` 之外的坏边。

### 第三步：DFS 穿过已删子图找边界

`while let Some(candidate) = pending.pop()` 是主循环。三道提前判断依次是：`nearest` 已满且候选分数低于堆顶就跳过这条分支；`check_and_update_visited(candidate.idx)` 为真说明走过，跳过；否则读该已删点的邻居，过滤掉已 visited 的，批量打分。打分后按 `point_deleted(idx)` 分流：未删除的是边界点，压进 `nearest`（容量 `ef_construct`，超出时堆自动淘汰最差）；已删除的是栈的下一站，压进 `pending`。这个"只把未删点当结果、只把已删点当路径"的反向设计，正是修复搜索与普通搜索的本质区别。

### 第四步：启发式补链

`heal_point_on_level` 先收集 `valid_links`（当前邻接表里未删除的那些），再拿 `shortcuts` 的排序结果调用 `fill_from_sorted_with_heuristic(candidates, level_m - valid_links.len(), scorer_fn)`。`scorer_fn` 是 `|a, b| scorer.score_internal(a, b)`，算的是两个**已存点**之间的距离——`RawScorer::score_internal` 在原始存储里直接读两条向量算相似度，在量化/内联 Turbo 存储里则走各自的对称码打分。补链预算是"缺几个补几个"，不会把 `valid_links` 挤掉。之后 `for &link in &valid_links { container.push(link); }` 把旧的好边加回去，得到完整的新邻接表，用 `fill_from` 写回写锁。

### 第五步：补反向边

`for other_point in container` 遍历刚确定的每个邻居，拿它的写锁，若它的链接里还没有本点，就调 `connect_with_heuristic(offset, other_point, level_m, scorer_fn, &mut items)`。这里的目标点 `other_point` 可能本身也在 `to_heal` 里、稍后会被另一个并行任务修改——但每个任务只锁一个目标容器，写锁保证不会同时改同一条邻接表；而 `offset` 自己的容器在反向边阶段已经释放写锁，不会自锁。这是并行修复能成立的关键。

### 第六步：并行执行与取消

`heal` 用 `pool.ambient_install(|handoff| { ... })` 在线程池里跑 `to_heal.into_par_iter().with_max_len(HNSW_BUILD_MAX_PAR_LEN).try_for_each(...)`。每个任务开头 `check_process_stopped(stopped)?`，取 `handoff.enter_guard()`，从 `vector_storage.get_vector::<Random>(offset)` 取被修复点的向量，按是否有量化选打分器，调 `heal_point_on_level`，成功后 `counter.fetch_add(1, Ordering::Relaxed)` 推进度。`try_for_each` 让任一任务出错就整体返回错误——段优化不会带着半修复的图继续。

### 第七步：翻译并灌进新图

`save_into_builder(self, builder)` 消费掉整个 healer。对每个旧点，若 `old_to_new[old_offset]` 是 `None` 就跳过；否则把该点每层容器 `into_inner().into_vec()` 里的每条链接做 `filter_map(|link| old_to_new[link])`——**这里再过滤一次删除点**，因为修复搜索收集的边界点一定未删，但 `valid_links` 里理论上也可能残留映射为 None 的边。翻译后的 `links_by_level` 交给 `builder.add_new_point(new_offset, links_by_level)`；后者写进新图的 `links_layers`、`ready_list` 置位、`entry_points.new_point` 登记。至此旧图的图结构以"点号换新、坏边被替、反向边补齐"的形态进入新段。

<figure class="wiki-viz" data-viz="qdrant-healer-reconnect-fork" data-kind="flow-chart" data-title="发现悬空边后保留、重连与直接摘除的分叉判定"></figure>

## 一次操作里数据怎么变

跟踪一个具体点：旧点 317 的邻居是 `[12, 45, 88, 317, 401]`，其中 45 被删（`old_to_new[45] = None`），`level_m = 5`，`ef_construct = 16`。

| 阶段 | 邻接表 / 容器状态 | 关键动作 |
|---|---|---|
| 构造期 | `to_heal` 加入 `(317, 0)`；`links_layers[317][0]` 复制出五条边 | `container.iter().any(...)` 命中 45 |
| 入口 | `neighbours = [45]`（12、88、401 未删只被标记 visited） | `scorer.score_points` 给 45 打分，`pending = [(45, s)]` |
| DFS | `pop` 45，读它的邻居 `[317, 62, 77]`；62 未删入 `nearest`，77 已删入 `pending`，317 已 visited 跳过 | 只把未删点当边界候选 |
| 回溯 | `pop` 77，类似地找到 91、103 两个未删点入 `nearest` | 直到栈空或 `nearest` 满 |
| 补链 | `valid_links = [12, 88, 401]`（3 条），`level_m - 3 = 2`，启发式从 `[62, 77→91, 103]` 里挑 2 条 | `fill_from_sorted_with_heuristic` |
| 反向边 | 给 62 与 91 各补一条指回 317 的边 | `connect_with_heuristic` |
| 翻译 | `old_to_new[317]=2000`，`old_to_new[12]=1100`，62→1800，91→1930 | `save_into_builder` → `add_new_point` |
| 新图 | 点 2000 的邻接 `[1100, 1800, 1930, ...]`，无 45、无旧号 | 新段图可导航 |

三个细节值得单独记。第一，`valid_links` 的过滤用的是 `point_deleted`，不是"新映射是否存在"——两者此刻等价，但语义是"旧点是否已删"。第二，`nearest` 的容量是 `ef_construct` 而不是 `level_m`，所以搜索能收集比槽位更多的候选，供启发式挑方向更分散的那些。第三，"摘除"并没有一个显式的 remove 动作：坏边是在 `valid_links` 过滤时被排除、在 `fill_from_sorted_with_heuristic` 时不入选、在 `save_into_builder` 的 `filter_map` 时被丢弃——三次隐式过滤叠加，保证坏边不会漏进新图。

### 反向边的连锁效应

如果 62 的邻接表原本满了（`level_m = 5`），`connect_with_heuristic` 会按 62 到各邻居的距离插入 317，可能把最差的那个邻居挤出去。这意味着一次修复不只是改一个点——它可能连锁改动邻居的邻接表。被挤出的点如果恰好是另一个待修复点的桥，后续任务仍能从旧图读到它（因为每个任务读的是自己的 `links_layers` 副本，而副本之间按写锁串行修改），不会读到半更新状态；但这种"补一条边、挤一条边"的涟漪确实存在，是图修复非局部性的体现。

### 删除点当桥的边界

DFS 只在已删点之间穿行，边界点不进 `pending`。所以如果一片已删区域周围一个未删点都没有，搜索会走遍整个连通分量后返回空 `nearest`——该点只能保留 `valid_links`。这种"孤岛"通常意味着该区域整体会被优化器丢弃，不值得强行连边；源码也没有为空结果设置回退路径。

## 关键取舍

### 取舍一：复用旧图 + 局部修复，而不是全量重建

全量 HNSW 建图要对每个点做完整搜索与剪枝，代价随点数近线性增长且不可跳过。复用旧图只扫描坏边、只修受影响的 `(point, level)`，把成本压到"被删邻居的点数×层数"。代价是图的全局最优性不再保证——补链靠的是局部边界点与启发式，而不是从零搜索出的最优邻居。`to_heal_count()` 暴露进度，说明作者预期这是一段可观但可控的离线工作。

### 取舍二：DFS 穿已删区，而不是 BFS 走存活区

普通搜索用 BFS 是因为它要在存活图里找最近邻；修复搜索用 DFS 是因为它要在已删区里尽快找到出口边界。两者目标函数不同：前者要"近"，后者要"可达"。用栈的代价是没有优先级——注释里明说以后可以换优先队列按分数导航，当前实现可能先钻进一条低质量的深链。换来的是实现极简：一个 `Vec` 当栈，不需要额外的优先队列结构。

### 取舍三：`ef_construct` 当候选池，启发式剪到 `level_m`

搜索端收集远多于槽位的候选（`ef_construct` 通常远大于 `level_m`），补齐端再用 `fill_from_sorted_with_heuristic` 按方向与距离剪枝。这复用了一段成熟的边选择逻辑，避免为修复单独写一套规则。代价是"按分数排序"与"方向多样性"两个目标在 `is_redundant` 里耦合，调参时不能只看距离阈值。

### 取舍四：翻译推迟到最后一步

修复全程用旧点号，直到 `save_into_builder` 才做 `old_to_new` 翻译。好处是删除点在映射表里始终是 `None`，判据统一；坏处是 `links_layers` 的大小是旧点数，一个新段里已经不存在的点号仍然占着索引位置——但这是离线结构，内存成本可接受，换来的是"边到底指向谁"在整个修复过程中无需二次判断。

## 边界与常见误解

- **以为 healer 会删掉坏边对应的点。** 不会。它只改链接容器，点的删除由 id_tracker 与向量位图决定；`old_to_new[deleted] = None` 是输入而不是输出。
- **以为修复搜索和普通搜索一样是 BFS。** 相反。`search_shortcuts_on_level` 用栈 DFS，已删点进栈不进结果，未删点进结果不进栈——方向与普通图搜索恰好颠倒。
- **以为找到边界点就直接写进邻接表。** 不是。先经 `fill_from_sorted_with_heuristic` 按分数排序并做冗余剪枝，预算只有 `level_m - valid_links.len()`，只补缺的槽位。
- **以为补了正向边就够了。** 不够。`heal_point_on_level` 末尾必须给每个新邻居用 `connect_with_heuristic` 补反向边，否则图仍是单向可断的。
- **以为 `old_to_new` 只在最后翻译时用。** 它在构造期就是坏边判据：`point_deleted(point)` 直接读 `old_to_new[point].is_none()`，最后又当翻译表，一份映射两种身份。
- **以为 `to_heal` 是"点数"。** 它是 `(point, level)` 对数，一个点若在多层都有坏边会被修多次；进度条计数也是这个粒度。
- **以为修复在查询路径上。** 不是。它由 `HealingBuilder::build_main` 在段优化迁移时调用，带线程池、进度追踪与 `check_process_stopped` 取消点，是离线步骤。图中"补链"与"摘除"两条收尾都发生在建新图期间，查询侧看到的只是修复完成后的邻接表。
- **以为 `old_to_new` 翻译只发生一次。** 它先当坏边判据，再在 `save_into_builder` 里翻译自身点号与每条链接，且对链接又做一次 `filter_map` 把映射为 `None` 的点滤掉。两次过滤叠加，是为了确保任何残留的悬空边都不会漏进新图；这也是为什么新图里再也看不到已删点的旧编号。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/index/hnsw_index/graph_layers_healer.rs` | `GraphLayersHealer` | 五个字段与三个阶段的入口，构造期登记待修复点 |
| `lib/segment/src/index/hnsw_index/graph_layers_healer.rs` | `search_shortcuts_on_level` | 栈式 DFS 穿已删子图、收集未删除边界点 |
| `lib/segment/src/index/hnsw_index/graph_layers_healer.rs` | `heal_point_on_level` | 启发式补链与反向边写入 |
| `lib/segment/src/index/hnsw_index/graph_layers_healer.rs` | `save_into_builder` | `old_to_new` 翻译并灌进新图构建器 |
| `lib/segment/src/index/hnsw_index/hnsw/build/healing_builder.rs` | `HealingBuilder` | 在 `build_main` 里编排修复、进度与缺点的常规插入 |
| `lib/segment/src/index/hnsw_index/links_container.rs` | `LinksContainer` | 邻接表容器与启发式选边算法 |
| `lib/segment/src/index/hnsw_index/graph_layers_builder.rs` | `GraphLayersBuilder` | `add_new_point` 接收修复后的链接 |
| `lib/segment/src/index/visited_pool.rs` | `VisitedPool` | 并行任务借出与归还访问表 |
| `lib/segment/src/vector_storage/raw_scorer.rs` | `RawScorer` | 修复搜索的 `score_points` 与启发式的 `score_internal` |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`graph_layers_healer.rs`、`healing_builder.rs`、`links_container.rs` 的直接出处。
- [HNSW 原始论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：分层可导航小世界图的建图、启发式连边与层级搜索定义。
- [Qdrant 优化器文档](https://qdrant.tech/documentation/concepts/optimizations/)：段优化何时重建索引、何时复用旧图的产品侧说明。

## 与主核 / AI 的关系

主核（`engine/db/`）的向量索引若支持"删除后原地复用图"，这一页提供三条可迁移的经验。

1. **删除是可导航性的破坏事件。** 删除点在图上留下的不是空洞而是断边，图搜索的可达性与召回都受影响。给 agent 设计可删除的索引时，要把"删除后的图修复"当作一等公民，而不是等重建时顺手处理。
2. **离线修复可以用与在线搜索相反的策略。** 修复搜索用 DFS 穿删除区找边界点，在线搜索用 BFS 在存活区找最近邻——同一张图、两种目标函数、两种遍历容器。给 agent 实现"修补"类算法时，别直接复用在线路径，先问目标函数是否一致。
3. **反向边必须与正向边成对写入。** 只补一半的邻接表依旧是不可达的；`connect_with_heuristic` 写反向边、并且允许它挤掉旧邻居，是修复非局部性的来源。给 agent 写图更新逻辑时，把"双向一致性"做成不可拆的一步，而不是两个可选的调用。
