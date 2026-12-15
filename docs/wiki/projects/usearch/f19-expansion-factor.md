---
project: usearch
feature: expansion-factor
title: expansion_factor：一次游走宽度与召回延迟的取舍
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/types.hpp
    symbols: [default_expansion_factor, connectivity_32_k, connectivity_128_k, divide_round_up, filling_nodes, traversal_stats_t]
  - path: include/usearch/dense/types.hpp
    symbols: [candidates_count_t, insert_config_t, search_config_t, vram_insert_expansion, geometry_t]
  - path: include/usearch/basic/ram_index.hpp
    symbols: [resolved_config_, fold_walk_below_, search_around_, expand_frontier_, rank_round_, round_radius_, reserve_traversal, round_capacity, non_zero_expansion_factor]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [non_zero_expansion_factor, queue_sizes_, queue_sizes_t, reserve_queues_, traversal_memory_usage]
  - path: src/lib.hpp
    symbols: [rejects_expansion_factor, search_config_of]
  - path: bench/dense/ram_index_search.hpp
    symbols: [expansion_add, expansion_refine, expansion_search]
---

# expansion_factor：一次游走宽度与召回延迟的取舍

## 先讲个场景

你拿一份已经建好的图索引做检索评测，查同样的 1000 条查询、要 Top-10，第一遍很快但召回率只有九成出头，第二遍把某个参数从 64 调到 128，召回涨了一点、耗时几乎翻倍，第三遍调到 1024，召回几乎到顶、延迟却涨了十几倍。你想知道这个旋钮到底动了什么，为什么它能在同一个索引上把「快而糙」和「慢而准」连续地挪动，以及为什么它明明写在查询配置里，却又有一份单独的插入配置也叫这个名字。

这个旋钮就是 `expansion_factor`。在 USearch 里它是 `candidates_count_t`（32 位无符号）的一个字段，出现在 `insert_config_t`、`search_config_t`、`refine_config_t` 三种配置结构里。语义是一句话：**一次图游走保留多少个候选**——不是邻居表的度数，不是要返回的 Top-k，而是游走过程中「当前最好的这一批」有多大。把它调大，游走会多展开几条路径、多算一些距离，从而更不容易卡在局部最优；代价是每轮评分与队列维护的开销跟着涨。

最容易被忽略的是零值的含义。`insert_config_t` 与 `search_config_t` 的注释都写得很清楚：零表示「从连通度推导」，具体是 `default_expansion_factor(connectivity) = connectivity * 2`。所以默认不写这个字段，等价于取连通度的两倍——连通度 32 时是 64。GPU 插入是个例外：`vram_insert_expansion` 把零映射到实测的 128，源码注释还附了 SIFT-10M u8 上 128 比 64 召回更高的三组数字。这一页把「零如何回落」「游走内部怎样被这个数塑造」「插入广度与查询广度为何不能互换」三件事讲透。

## 一句话职责

`expansion_factor` 是配置结构里「一次游走保留多少候选」的 32 位宽度：零由 `resolved_config_` / `non_zero_expansion_factor` 回落成 `default_expansion_factor(connectivity)` 即连通度两倍（GPU 插入由 `vram_insert_expansion` 回落到 128），查询经 `fold_walk_below_` 决定结果队列容量与停止半径、插入经 `reserve_traversal` 决定候选与暂存容量，调大它以延迟换召回。

## 机制是什么

### 它不是度数，也不是 Top-k

先把三个容易混的数分开。`geometry_t::connectivity` 是每个节点邻居表的目标度数，构造索引时冻结；`search` 的请求里另有「要返回几个」的 `wanted`；`expansion_factor` 是游走过程中维护的候选数。三者的关系在源码里写得很直白：`reserve_traversal` 把 `results` 预留成 `walk.expansion_factor + connectivity`，把 `visited` 预留成 `walk.expansion_factor * connectivity`——候选来自「展开的节点数 × 每节点的邻居数」，而连通度只是单个节点的宽度。所以把 `expansion_factor` 当成度数会低估内存，当成 Top-k 会误解停止条件。

### 零值回落：一处推导，三处调用

`default_expansion_factor(connectivity)` 的定义只有一行 `return connectivity * 2;`，注释解释了原因：插入的候选表既要装下某节点的所有邻居，又要装下邻居可能指回来的反向链接，所以取两倍。`resolved_config_` 在 basic 索引里把零补成这个值；`non_zero_expansion_factor` 在 dense 索引里做的是同一件事，只是写法是三元表达式：`config.expansion_factor ? config.expansion_factor : static_cast<candidates_count_t>(default_expansion_factor(connectivity()))`。NVMe 索引的同名成员函数直接转发给目录分片，VRAM 索引则先调用内核的再兜底。

于是「默认值不用写」不是省略，而是明确契约：**零就是让实现当场按冻结的连通度算**。连通度 32 得到 64，连通度 128（NVMe 上为匹配 512 字节扇区推荐的档位）得到 256。这个回落发生在每次调用点，不写进索引、不缓存——同一个索引上不同查询可以带不同的宽度。

### 查询游走：宽度同时塑造容量、停止与半径

一次查询走 `fold_walk_below_` → `search_around_` → 每轮 `expand_frontier_` 与 `rank_round_`。`expansion_factor` 在这里出现三次。其一，`reserve_traversal` 按它给结果队列、frontier、visited、暂存按上式预留容量。其二，`search_around_` 算出 `filling_nodes = divide_round_up(expansion_factor, connectivity)`——一轮展开几个 frontier 节点才够填满候选数；宽度越大，每轮展开的节点越多。其三，`stopping` 这个候选队列的容量就是宽度：`expand_frontier_` 里 `stopping_full = stopping.size() == expansion_factor`，一旦候选满了，且 frontier 里最好的节点已经比候选中最差的还远，就提前停止。

`round_radius_` 也看这个数：候选满时用最差候选的距离作为本轮半径，不满时返回 `unbounded_radius`。宽度越大，候选越晚填满，半径越晚收紧，于是更多偏远节点会被评分。这就是召回随宽度上升、延迟也随宽度上升的直接原因：不是加了一个「多找一点」的开关，而是同时放宽了候选容量、每轮展开量与距离半径。

### 插入游走：它改的是图，不是这一次查询

插入时的 `expansion_factor` 走的是同一套 `search_around_` 骨架，但目标不同：它是在给新节点挑邻居，以及给老节点补反向链接。`resolved_config_({config.expansion_factor}, widest_list)` 里的 `widest_list` 是当前最宽的邻居表，而不是冻结的连通度——图在长，`widest_list` 可能被手工接线撑大。`reserve_traversal` 的注释明确写「一个重选的候选是游走宽度加节点自己的邻居表，这也覆盖反向链接的整张表加追加的节点」。所以插入宽度决定「新点能从多少候选里挑邻居」，进而决定建出来的边有多好；查询宽度只决定这一次游走读多广，图一个字节都不变。这就是两份配置不能互换的根。

### GPU 插入的例外：零映射到 128

`vram_insert_expansion(0)` 返回 128 而不是 `connectivity * 2`。注释里给了实测数字：SIFT-10M u8、连通度 32，插入用 64（即两倍连通度）相比 128，在查询宽度 64/128/1024 时 recall@10 从 0.9302/0.9717/0.9989 掉到 0.9158/0.9610/0.9978。换句话说，GPU 插入阶段贪便宜省下的候选预算，会变成之后所有查询都还不了的召回债。这是一个很具体的「插入广度影响图的边、查询广度只影响这一次查询」的证据。

### 上限与拒绝

宽度是 32 位 `candidates_count_t`。C 接口拿的是 `std::size_t`，`rejects_expansion_factor` 在宽度超过 32 位上限时返回真并写一条溢出错误，但 `traversal == scan_k` 的精确扫描不读宽度——`search_config_of` 也只在非 scan 时把宽度转成 `candidates_count_t`。所以超限值不是被截断，而是在入口被拒。另一层上限是内存：`reserve_queues_` 里 `visited` 按 `expansion_factor * connectivity` 预留，宽度翻倍意味着这张表翻倍；分配失败会返回 `out_of_memory_k`，或者游走中以 `saturated_walks` 计数提前收尾。

<figure class="wiki-viz" data-viz="usearch-exp-factor-recall-curve" data-kind="curve-plot" data-title="查询广度增大时召回趋顶、延迟继续上升的甜点区间"></figure>

## 数据结构长什么样

### 配置结构里的同一个字段

| 结构 | 文件 | 字段默认值 | 谁消费 |
|---|---|---|---|
| `insert_config_t` | `include/usearch/dense/types.hpp` | `expansion_factor = 0`（注释：默认连通度两倍） | 插入接线、重选邻居 |
| `search_config_t` | 同上 | `expansion_factor = 0`（注释：调大以延迟换召回） | 查询游走、过滤、多向量批 |
| `refine_config_t` | 同上 | `expansion_factor = 0`（注释：同每次游走） | refine 再选择、reshard |
| `search_config_t::traversal` | 同上 | `walk_k` | `scan_k` 时宽度被忽略 |

三份配置共用同一个字段名和同一个回落函数，但落点不同：插入经 `reserve_traversal` 与 `search_around_`，查询经 `fold_walk_below_`，精修经 `plan_refine` 一类的计划结构。名字相同不代表作用相同，最容易踩的坑就是改了 `insert_config_t` 的字段却期待查询立刻变准。

### 回落链条上的函数

```cpp
constexpr std::size_t default_expansion_factor(std::size_t connectivity) noexcept {
    return connectivity * 2;
}
```

| 函数 | 位置 | 零值处理 |
|---|---|---|
| `default_expansion_factor` | `utilities/types.hpp` | 唯一定义：连通度 × 2 |
| `resolved_config_` | `basic/ram_index.hpp` | `if (!config.expansion_factor) config.expansion_factor = default_expansion_factor(connectivity);` |
| `non_zero_expansion_factor` | `dense/ram_index.hpp` | 三元表达式，conn 来自冻结的 `geometry_.connectivity` |
| `vram_insert_expansion` | `dense/types.hpp` | 零 → 128，注释给出实测召回对比 |
| `build_expansion_` | VRAM 索引 | 零 → `default_expansion_factor(connectivity)`，供建图形状计算 |

`resolved_config_` 是私有静态函数，被 `fold_walk_below_`、`reserve_traversal`、`plan_refine` 等多处调用；`non_zero_expansion_factor` 是公开成员，基准与报告用它把「实际用了多宽」记进 `report.expansion`，这样即使调用方传零，报告里也是解析后的数字，不是零。

### 一次游走按宽度分出的五块暂存

`queue_sizes_t` 把宽度翻译成五个容量，dense 版的 `queue_sizes_` 是：

| 字段 | 大小 | 作用 |
|---|---|---|
| `results` | `expansion_factor + connectivity` | 排序后的候选结果 |
| `refining_candidates` | `max(connectivity+1, expansion_factor)` | 反向链接重选时的整表加追加节点 |
| `frontier` | `expansion_factor + connectivity` | 未展开的前沿，剪掉候选半径外的部分 |
| `visited` | `expansion_factor * connectivity` | 已访问节点集合，随游走变宽可重哈希 |
| `ahead` | `filling_nodes(expansion_factor, connectivity)` | 预取：一轮要展开的节点数 |

`filling_nodes` 定义在 `utilities/types.hpp`，是 `divide_round_up(expansion, connectivity)`，即「为填满宽度需要展开几个节点」。连通度 32、宽度 64 得 2；宽度 1024 得 32。这解释了为什么延迟随宽度近似线性涨：每轮展开的节点数正比于宽度，每节点又要扫一整条连通度大小的邻居表。

### 观测面：traversal_stats_t

`traversal_stats_t` 里有 `visited_members`、`computed_distances`、`restarts` 等字段。它们让「宽度换召回」不再是口号：`visited_members` 数被展开的节点，`computed_distances` 数实际算的距离，`restarts` 数 frontier 饥饿时的重开。基准 `bench/dense/ram_index_search.hpp` 把这三个数按线程累加进 `telemetry_lane_t`，并把 `config.expansion_factor` 直接设成 `bench.settings.expansion_search.value`——也就是说宽度是基准的一等设置，而报告里的 `visited` 是每个查询实际访问的节点数。宽度调大而 `visited` 没涨，说明图早早耗尽了可达节点，再加宽也不会涨召回。

### 为什么零不是「关闭游走」

宽度为零并不表示不游走：`resolved_config_` 会把它补成两倍连通度。真正的「不按宽度游走」是 `traversal = scan_k`，它精确评分每个已发布节点、只保留宽度那么多的近邻，宽度在这里只决定保留多少，不决定扫多少。C 接口的 `rejects_expansion_factor` 也专门让 `scan_k` 跳过宽度溢出检查——因为那条路读不到宽度的上界。要小心把「零宽度」理解成「全表扫描」，那是 `scan_k` 的语义，与字段取值无关。

<figure class="wiki-viz" data-viz="usearch-exp-factor-zero-flow" data-kind="flow-chart" data-title="零宽度从连通度推导的回落路径：插入、查询、GPU 插入三条分叉"></figure>

## 怎么实现的

### 第一步：入口解析，零变具体数

C 调用的宽度先过 `rejects_expansion_factor`：非 scan 且大于 32 位上限就写溢出错误并拒绝；`search_config_of` 再把合法的 `std::size_t` 转进 `search_config_t::expansion_factor`。到了索引内部，查询路径在 `fold_walk_below_` 开头做 `resolved_config_({config.expansion_factor}, widest_list)`，插入与其他路径用 `non_zero_expansion_factor(config)`。两者结果一致：非零原样用，零回落到连通度两倍。报告侧用解析后的数回填 `report.expansion`，让「实际宽度」可查。

### 第二步：预留，把宽度变成内存

`reserve_traversal` 用解析后的 `walk.expansion_factor` 给七块暂存预留空间：结果、前沿、visited、暂存 ID、暂存距离、选中的邻居、准入表。其中 `visited.reserve(walk.expansion_factor * connectivity)` 是最大的一块——每个展开节点都可能贡献一整条邻居表的 ID。预留失败直接返回状态，不会带着半套容量进游走。dense 版另有 `queue_sizes_` 作为「一份配置下五块结构的初始大小」，`reserve_queues_` 逐块预留，`traversal_memory_usage` 用同一组大小报告字节数。同一份配置在内存占用上是可以提前算出来的。

### 第三步：seed 之后按轮展开

`search_around_` 把种子（landmark 提示优先、随机兜底）先塞进前沿，然后每轮调用 `expand_frontier_`：`filling_nodes = divide_round_up(expansion_factor, connectivity)` 决定这轮最多展开几个前沿节点；对每个节点，先 `metric.reset(query)`，再把它的邻居拷进 `staged_ids`，经过准入与去重后压入度量暂存。一个满的暂存会提前结算本轮，按当前半径排空，这就是 staged metric 与宽度交互的地方：宽度越大，暂存越容易在轮中填满，半径收紧得越晚。

### 第四步：停止判据里的宽度

`expand_frontier_` 里 `stopping_full = stopping.size() == expansion_factor`。候选未满时，即使前沿已经没有比当前最差候选更近的节点，也会继续展开；一旦满了，`best.distance > stopping.top().distance` 就提前退出。这带来两个后果：宽度小的时候停止早、延迟低，但一个稍远处的近邻可能还没被发现就被剪掉；宽度大的时候停止晚，半径被最差候选撑得更大，远处的点也有机会进候选。召回曲线之所以在某个点后趋平，是因为图的可达邻域有限——候选已经装下了所有真正近的点，再加宽只会装进更远的、对 Top-k 无用的点。

### 第五步：rank_round_ 把候选与前沿一起更新

`rank_round_` 先把暂存里的 ID 按距离排空、喂给 fold，然后对每个打分节点做两件事：`results.insert(scored, expansion_factor)` 尝试进候选队列，`frontier.insert(scored)` 尝试进前沿。前沿插入失败会记一次 `saturated_walks` 并结束游走——这是内存不足时的优雅降级，不是报错。宽度作为参数同时传给结果队列的容量上界与半径函数 `round_radius_`，所以「多大算满」在三处是同一个数，不存在候选与半径用了不同宽度的不一致。

### 第六步：插入路径复用骨架但改写图

插入的邻门挑选走 `resolved_config_` 后进入同一 `search_around_`，只是 fold 换成了选邻居的逻辑，结果队列的宽度决定新点能从多少候选里挑。`reserve_traversal` 的注释特意提到反向链接的重选：一个候选要能装下被补边节点的一整张邻居表再加新节点，这也是宽度要按 `walk.expansion_factor + connectivity` 预留的原因。`refine` 与 `reshard` 再用一遍同一套骨架，配置来自 `refine_config_t::expansion_factor`；基准里三个设置 `expansion_add`、`expansion_refine`、`expansion_search` 分别喂给插入、精修、查询三段，互不串值。

### 第七步：GPU 的额外取整

VRAM 上还有一层设备相关的取整：`build_expansion_` 在零时取 `default_expansion_factor(connectivity)`，非零时原样；`gpu_walk_breadth(expansion, count)` 取两者的最大值，因为一个 GPU 核的波宽不能小于查询批大小。`build_shape_` 按这个宽度算每片要开多少候选槽、visited 槽与 scratch 字节，`build_fits_` 再判断是否装得进设备。所以 GPU 上「同一个 expansion_factor」最终落到的槽数可能与 RAM 不同，但接口与回落语义保持一致。

<figure class="wiki-viz" data-viz="usearch-exp-factor-insert-vs-search" data-kind="state-diff" data-title="调大插入宽度改动图的边，调大查询宽度只改变这一次的候选与半径"></figure>

## 一次操作里数据怎么变

设连通度 32（默认宽度为 64），一次查询传 `search_config_t{}`（宽度零）、要 Top-10。下表跟踪解析后的宽度与几个观测量。

| 步 | 动作 | 宽度 | 候选容量 | 半径 | `visited_members` |
|---|---|---|---|---|---|
| 0 | `fold_walk_below_` 入口 | 0 → 64 | — | — | 0 |
| 1 | `reserve_traversal` | 64 | `results=96` | — | 0 |
| 2 | `search_around_`，`filling_nodes=2` | 64 | 64 个 stopping | 无界（未满） | 0 |
| 3 | 第 1 轮展开 2 节点，评分其邻居 | 64 | 未满 | 无界 | 2 |
| 4 | 第 7 轮候选满 64 个 | 64 | 64 | 最差候选距离 | 14 |
| 5 | frontier 最优已比候选最差更远 | 64 | 64 | 收紧 | 14 |
| 6 | 返回 Top-10 + 统计 | — | — | — | 14 |

把宽度改成 256 再跑：`filling_nodes=8`，每轮展开 8 个节点、评分 8×32 个邻居，`visited` 预留从 64×32=2048 涨到 8192；候选要到 256 个才满，半径收紧更晚，第 4 步会推迟到更多轮之后。查询结束时 `computed_distances` 明显增大，这才是延迟上升的来源。若召回在第 256 与 1024 之间几乎不变，说明多出来的距离都花在远处节点上了。

### 宽度相同、连通度不同的对照

连通度 128 时零值回落到 256，与「连通度 32、手动传 256」得到同一个宽度，但 `filling_nodes` 不同：前者 `divide_round_up(256,128)=2`，后者 `divide_round_up(256,32)=8`。也就是说，同样的候选容量，宽邻居表每轮展开更少节点、每节点算更多距离；窄邻居表每轮展开更多节点、每节点算更少距离。总距离数相近，但暂存批次与预取深度不同。这正是 `queue_sizes_` 要把宽度与连通度分开传的原因。

### 宽度的两个副作用要分开记账

上表的第 4、5 两步看起来是同一件事——「候选满了所以停」——其实是两条独立的开销。第一份是**评分开销**：每轮展开 `filling_nodes` 个节点、每个节点贡献一整条连通度大小的邻居 ID，`computed_distances` 按实际新打分的 ID 数累加。宽度从 64 改成 256，`filling_nodes` 从 2 变成 8，同样要到候选满，前几轮就要多评分三倍以上的节点。第二份是**队列维护开销**：`rank_round_` 对每个新打分节点都要尝试 `results.insert(scored, expansion_factor)` 与 `frontier.insert(scored)`，前者把超出宽度的劣解挤掉、后者剪掉候选半径之外的前沿；宽度越大，结果队列越长、比较与搬移的次数越多。这两份开销都随宽度增长，但后者在基准的 `visited_members` 里看不到，只能从延迟侧观察到——这也是「只看访问节点数会低估宽度的代价」的原因。

### 饱和度是宽度调不上去时的信号

`traversal_stats_t` 还有一个 `saturated_walks` 计数：当 `frontier.insert` 失败、`rank_round_` 提前收尾时加一。它的语义与 `restarts` 不同——`restarts` 是 frontier 饥饿时重开，`saturated_walks` 是暂存/容量撑不住时降级。所以调大宽度后若召回没涨而 `saturated_walks` 涨了，说明瓶颈不在「看得不够广」而在「暂存装不下」，这时候再加宽只会把预留内存翻倍、换来更多降级；正确做法是给 `cache_bytes` 更多预算或换更紧凑的度量暂存。反过来，`visited_members` 很早就停住、而召回仍低于目标，才说明是真的搜干了可达区域，此时换种子/补边比调宽度更有用。基准把这三个数都记进 `telemetry_lane_t`，就是为了让这两种失败模式可区分。

### 插入宽度改变后续查询的起点

一份 SIFT-10M u8、连通度 32 的索引，插入宽度用 64（两倍连通度）建出来的图，在查询宽度 64/128/1024 下的 recall@10 是 0.9158/0.9610/0.9978；插入宽度用 128 建出来的图则是 0.9302/0.9717/0.9989。同一张查询配置、同一个索引规模，只因建图时的宽度不同，三个查询档位的召回全线下降。这组数字写在 `vram_insert_expansion` 的注释里，也解释了为什么 GPU 插入把零值映射到 128 而不是通用公式。

## 关键取舍

**自动回落 vs 显式可调。** 零值回落到连通度两倍，让绝大多数用户不必知道这个旋钮；代价是「零」不再是可读的状态——配置里看到零，得自己去算连通度才知道实际宽度。报告用 `report.expansion` 回填解析值弥补了一点，但配置与运行值仍不是一回事。

**候选容量 vs 内存。** `visited` 按宽度×连通度预留，宽度翻倍这块就翻倍。宽候选换来更高召回，同时换来更大的每次查询内存占用与更多的距离计算。USearch 选择提前预留而不是按需增长，好处是热路径无分配、内存可预测，坏处是宽度调太大时可能在预留阶段就 `out_of_memory_k`，哪怕实际游走根本用不到那么多。

**停止早 vs 召回足。** 候选满 + 前沿更远就停，是很有效的剪枝，但它的效果直接受宽度影响：宽度小则候选早满、早停，偏远真近邻可能被剪掉。把宽度当成「提前停止的宽松度」比当成「多找几个」更贴近实现。

**插入宽度 vs 查询宽度。** 两者共用一套骨架与同一个回落公式，但一个改图、一个不改图。把它们合并成一个全局参数会让「建图时用宽一点、查询时用窄一点」这种最常见的调优策略无法表达；分成两份配置则引入了「我改的是哪一份」的混淆。USearch 选择分开，并把 GPU 插入的零值单独映射，等于承认两个阶段的最优宽度确实不同。

## 边界与常见误解

**误解一：以为零宽度表示不游走。** 不是。零由 `resolved_config_` / `non_zero_expansion_factor` 补成连通度两倍；真正的全量精确扫描是 `traversal = scan_k`，那是另一条路径。

**误解二：以为 expansion_factor 就是 Top-k。** 不是。Top-k 是调用方要返回的条数；宽度是游走中维护的候选数，通常远大于 k。基准查询 Top-10 时宽度可以是 64、128 甚至 1024。

**误解三：以为调大查询宽度会改动索引。** 不会。查询的候选、前沿、半径都是本次游走的临时状态，图与向量一个字节不改。会改图的是插入与 refine 的宽度。

**误解四：以为插入宽度与查询宽度可以互换。** 不能。插入宽度决定新点能从多少候选里挑邻居、反向链接补得多好；注释里 SIFT-10M 的三组召回数字直接量化了插入宽度对后续查询的影响。

**误解五：以为所有零值都回落到连通度两倍。** GPU 插入例外：`vram_insert_expansion(0) = 128`，是实测值而不是公式值。VRAM 建图还会经 `gpu_walk_breadth` 与查询批大小取最大值。

**误解六：以为宽度可以无限调。** 它是 32 位 `candidates_count_t`。C 接口在超过上限且非 scan 时以 `rejects_expansion_factor` 拒绝；再往上还会撞到 `visited.reserve` 的内存上限。

**误解七：以为 `scan_k` 也受宽度限制。** `rejects_expansion_factor` 明确让 scan 跳过宽度检查，`search_config_of` 也只在非 scan 时转换宽度。精确扫描逐条评分已发布节点，宽度只决定保留多少结果。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/utilities/types.hpp` | `default_expansion_factor` | 零宽度的唯一回落：连通度 × 2 |
| `include/usearch/utilities/types.hpp` | `divide_round_up` / `filling_nodes` | 一轮展开多少节点才填满候选 |
| `include/usearch/dense/types.hpp` | `insert_config_t` / `search_config_t` / `refine_config_t` | 三个阶段的同名字段及各自注释 |
| `include/usearch/dense/types.hpp` | `vram_insert_expansion` | GPU 插入零宽度映射到 128 与实测召回数字 |
| `include/usearch/basic/ram_index.hpp` | `resolved_config_` / `fold_walk_below_` | 查询入口的零值解析与游走宽度传递 |
| `include/usearch/basic/ram_index.hpp` | `expand_frontier_` / `rank_round_` / `round_radius_` | 停止判据、候选更新与半径收紧 |
| `include/usearch/dense/ram_index.hpp` | `queue_sizes_` / `traversal_memory_usage` | 宽度到五块暂存的容量翻译 |
| `src/lib.hpp` | `rejects_expansion_factor` / `search_config_of` | C 接口宽度上限检查与配置构造 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`utilities/types.hpp` 的 `default_expansion_factor`、`dense/types.hpp` 的 `vram_insert_expansion` 与本页全部符号的出处。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：`efConstruction` / `efSearch` 与本页插入/查询二分宽度的对应关系。
- [USearch 基准说明](https://github.com/unum-cloud/usearch/blob/main/benchmarks/README.md)：`expansion_add` / `expansion_search` 设置如何喂给三段基准并报告召回与延迟。

## 与主核 / AI 的关系

主核的查询执行器同样有「扫多宽、停多早」的旋钮，这一页给出三条可迁移的经验。

**第一，零值要有推导规则而不是魔法值。** USearch 把零定义为「按连通度算两倍」，让默认配置自适应索引结构。给 agent 设计参数时，缺省值最好写成一条可解释的公式，并把解析后的值写进报告，避免配置与运行值两张皮。

**第二，一个旋钮同时影响容量、停止与半径时要说清。** 宽度不是单点开关，它同时改候选队列大小、每轮展开数与距离半径。文档若只说「调大更准」，调用方就无法理解为什么内存和延迟一起涨。把影响面逐项列出来，才能做有依据的容量规划。

**第三，构建期与查询期的同类参数必须分开。** 插入宽度改图、查询宽度不改图，注释里的召回对比量化了前者的长期影响。给 agent 写索引/训练系统时，构建参数与查询参数即使同名也必须分属不同配置对象，否则「建宽查窄」这一最常见的权衡就无法表达。
