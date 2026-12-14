---
project: diskann
feature: robust-prune-occlusion
title: RobustPrune 遮挡因子剪枝主循环：候选怎么被逐个判定与淘汰
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/internal/prune.rs
    symbols: [robust_prune, State, Context, Scratch, Options, occlude_factor, last_checked, neighbor]
  - path: diskann/src/graph/config/mod.rs
    symbols: [PruneKind, update_occlude_factor, TriangleInequality, Occluding, from_metric, OCCLUDING_MASK]
  - path: diskann/src/graph/config/defaults.rs
    symbols: [ALPHA, MAX_OCCLUSION_SIZE, GRAPH_SLACK_FACTOR]
  - path: diskann/src/graph/index.rs
    symbols: [occlude_list, robust_prune, robust_prune_list, saturate_after_prune]
  - path: diskann/src/graph/internal/sorted_neighbors.rs
    symbols: [SortedNeighbors, new, map_in]
---

# RobustPrune 遮挡因子剪枝主循环：候选怎么被逐个判定与淘汰

## 先讲个场景

你已经把新点的候选池搜出来了——几百个 ID，按到新点的距离从小到大排好。下一步不是直接取前若干名当邻居，因为最近的点往往挤在同一个方向：把三十个几乎重合的近邻全连上，等于把三十条边浪费在同一个扇区，图在其他方向上反而是空的。Vamana 的 RobustPrune 做的是"挑代表"：从最近的候选开始，一个候选只有在你已经选中的邻居里找不到另一个能把它"遮住"的点时，才被接纳为新邻边。所谓遮住，是说从源点经过那个已选邻居再到它，比从源点直连它更自然，于是这条直连边就是冗余的。

判定不是一次性算完的。源码把整个过程写成一颗"渐近 alpha"的双重循环：外层把剪枝阈值从 1.0 一点点乘到配置的目标 `alpha`，内层对每个候选按距离升序扫描、拿它和每个已选邻居比对，每比一次就更新一个叫 `occlude_factor` 的历史最大值。一旦这个值超过当前阈值，候选立即出局；如果一路扫完都没超过，它就入选。两个细节决定了这不是最优解而是贪心：候选只和"已经入选"的邻居比，后面的候选不会回头淘汰前面的；每个候选的比对从这个候选被首次检查时停下的地方续扫，靠 `last_checked` 记录进度，而不是每轮从头再来。

这一页就把这颗主循环拆开：先看清 `State` 三个字段各自扮演什么角色，再跟着内层循环的每一步走一遍，然后回答两个最容易搞错的问题——遮挡判定到底是不是简单的绝对距离比较（不是），以及 alpha 调大究竟让图变稀还是变密（变密）。读完你应该能解释：为什么剪枝是 O(n²) 的、为什么候选池要截断到 750、以及为什么源码把 `f32::MAX` 同时当成"永久排除"和"已选中"的标记。

## 一句话职责

`internal::prune::robust_prune` 接收按源点距离升序排列的候选与一块 `State` 暂存，用 `PruneKind::update_occlude_factor` 在渐近 alpha 的外层循环里逐候选扫描已选邻居并累计最大遮挡因子，把通过判定的候选下标写进 `states[..found]` 后返回入选数量，由上层 `occlude_list` 换算成图 ID。

## 机制是什么

### 它解决什么

**第一，去掉冗余方向。** 候选池里最近的若干点常常彼此很近。如果 k 离已选邻居 j 极近，而离源点 p 远，那么查询要找 k 时走 p→j→k 比 p→k 更顺路，p→k 这条边就没必要存在。遮挡规则把这类"被代表"的候选剔除，让有限的度数预算覆盖更多不同方向。

**第二，把剪枝力度交给一个连续旋钮。** `alpha` 越大，遮挡条件越难满足，越多的候选被放行，图越稠、召回上限越高，但建图时距离计算更多、邻接表更大。默认值 1.2 是源码注释里"跨一组数据集与度量都经验上不错"的折中。把这个旋钮单独抽出来，调参者就不必改算法代码。

**第三，让同一套循环适配不同度量。** 剪枝内核不写死距离公式，而是注入一个 `PruneKind` 与一个 `compute_distance` 闭包。`PruneKind::from_metric` 把 L2/Cosine/CosineNormalized 映射到 `TriangleInequality`（比率式），把 InnerProduct 映射到 `Occluding`（倍数式）。算法骨架不变，规则可换——这是可组合库设计在剪枝这一层的体现。

### 两层循环的形状

外层是 `while found < degree`，只要还没攒够目标度数就继续。每轮结束把 `current_alpha` 乘一个 `increment_factor = alpha.min(1.2)` 并用 `.min(alpha)` 夹住，直到它等于目标 `alpha` 才在末尾 `break`。注意源码里的 `break` 写在"current_alpha == alpha"的判断里，而不是每轮无条件——如果 alpha 是 1.0，第一轮就退出；alpha 是 1.2，则 1.0 → 1.2 两轮；alpha 更大则按 1.2 的倍率渐进（1.0 → 1.2 → 1.44 → …到目标值）。这把原版 Vamana 需要调用方驱动的多轮 alpha 剪枝内聚进一次调用。

内层按 `candidates.iter().enumerate()` 的顺序扫描每个候选 i。候选本身带一个到源点的距离 `neighbor_distance` 与一个可选 ID；如果 ID 是 `None`（检索失败），直接把该位置的 `occlude_factor` 设成 `f32::MAX` 跳过——这对应" Retrieval 不完美时的降级"。真正进入判定的是 ID 有效的候选。

### 它不解决什么

- **不重排已经入选的邻居。** 一个候选一旦在较早的 i 位置入选，后续更近或更优的候选不会把它顶掉。这是严格的贪心：先到先得，按距离升序只是让"先到"的那批尽量好。
- **不算全局最优邻居集。** 它只看候选之间的相互遮挡，不做组合搜索；`alpha=1` 时的结果与"三角不等式贪心"一致，而非全局最近邻集。
- **不承担 I/O 与工作集准备。** `internal::prune::robust_prune` 是纯算法函数，只接收距离闭包；把候选 ID 灌进工作集、算好距离、把下标换回图 ID 的都是 `index.rs` 里的 `robust_prune` / `occlude_list`。
- **不保证邻接表恰好等于 degree。** 候选不够时 `found` 会小于 degree；是否补齐到定长由 `Options.force_saturate` 或全局 `saturate_after_prune` 决定，那是后处理。

### 上下游是谁

- **上游**：`index.rs` 的 `occlude_list` 准备 `prune::Context`，把候选经 `map_in` 投影成可线性访问的工作集元素，然后调纯算法并接收返回的 `found`。
- **入参**：按源点距离升序的候选 `SortedNeighbors<Option<V>>`、与候选位置逐一对应的 `states`、目标 `degree`、目标 `alpha`、剪枝规则 `prune_kind`、距离闭包 `compute_distance`。
- **出参**：返回 `usize` 型的 `found`，并把每个入选候选在原始候选池中的下标写进 `states[0..found].neighbor`；上层据此换算图 ID。
- **邻居**：`SortedNeighbors` 保证候选有序且已截断到 `max_occlusion_size`（默认 750，类型 `u16`）；`AdjacencyList` 承接最终邻接表并去重。

<figure class="wiki-viz" data-viz="diskann-robust-prune-step" data-kind="step-machine" data-title="候选按距离升序扫描时遮挡因子的逐位更新"></figure>

## 数据结构长什么样

### State 三字段与 f32::MAX 的双重含义

`State` 是按候选位置对齐的跟踪结构，只有三个字段。`occlude_factor` 记录该候选到目前为止观测到的最大遮挡因子；一旦被设为 `f32::MAX`，表示它要么被永久排除，要么已经入选并被"封存"，两种情况都不会再被考虑。`last_checked` 是 `u16`，记这个候选已经和已选邻居列表里的第几个位置比对过，避免后续轮次重复计算。`neighbor` 也是 `u16`，存第 n 个**已入选**候选在原始候选池里的下标——注意是下标而不是图 ID，取回具体候选要写 `candidates[states[n].neighbor]`。这三个字段同时服务"候选"与"邻居"两种角色：states[i] 跟踪候选 i 的进度，states[n] 记录第 n 个邻居的位置。

`f32::MAX` 用得很巧：内层循环一开头 `if occlude_factor > current_alpha { continue; }` 会跳过所有被封存的候选，而正常计算的遮挡因子最多只会接近 `alpha`（默认 1.2），永远远小于 `f32::MAX`。于是同一个哨兵值既表达"这个候选已经出局/入选，别再看了"，又不和任何真实判定值冲突。

### Context 与 Scratch 的分工

`Context` 把三样东西打包成低层算法看到的视图：输入候选池 `pool: SortedNeighbors`、按位置对齐的 `states: &mut Vec<State>`、输出邻接表 `neighbors: &mut AdjacencyList`。`Scratch` 是可复用的分配池，含 `pool: Vec<Neighbor<I>>`、`states`、`neighbors` 三个字段；`as_context(max)` 把内部 pool 截断成指定长度后借出一个 `Context`。在批量插入里这些 scratch 跨轮复用，省掉反复分配；`robust_prune_list` 正是靠 `scratch.as_context(self.max_occlusion_size())` 反复剪不同点的邻接表。

`Options` 只有一个字段 `force_saturate`，声明是否强制把剪枝后的邻接表饱和填充到目标度。这个结构刻意做成"cheap to construct"，方便在每次调用时按场景传值。

`Scratch` 的复用策略值得再看一层。剪枝不同顶点时，`pool`、`states`、`neighbors` 三块缓冲会被反复清空重填：每一次 `robust_prune_list` 都先 `scratch.pool.clear()` 再 `reserve(list.len())`，`occlude_list` 里则 `states.clear()` 后 `states.resize(pool.len(), State::default())`。如果每次剪枝都重新分配，批量更新的分配开销会盖过算法本身。`as_context(max)` 用 `SortedNeighbors::new(&mut self.pool, max)` 把同一块 pool 截断复用，输出的 `neighbors` 也是同一张 `AdjacencyList`——`resize(found)` 拿守卫写完后 `finish(found)`，下一步再来时 `clear` 即可。这种"分配一次、多轮借用"的模式贯穿整个剪枝路径，也是为什么低层算法只接受借来的 `&mut Context` 而不自己拥有数据。

### 被投影的候选池

`SortedNeighbors::new` 用 `select_nth_unstable_by` 把第 max 个元素放到正确位置，然后只对前缀 `sort_unstable_by`，最后 `truncate(max)`——一次部分选择加一次前缀排序，而不是全量排序。`map_in` 把候选从一种元素类型投影到另一种（例如从带距离的 ID 投影成 `Option<V>` 工作集元素），并保留按距离升序的性质，输出的 `SortedNeighbors` 继承有序性。在 `occlude_list` 里，`pool.map_in(&mut storage, |id| if exclude(*id) { None } else { map.get(*id) })` 把源点自己排除成 `None`，其余换成工作集里的向量引用，这样内层比对就能直接用闭包算距离。

<figure class="wiki-viz" data-viz="diskann-robust-prune-matrix" data-kind="matrix-grid" data-title="候选与已选中邻居两两之间的遮挡判定矩阵"></figure>

## 怎么实现的

### 第一步：渐近 alpha 的外层循环

`robust_prune` 一进来设 `current_alpha = 1.0`、`increment_factor = alpha.min(1.2)`。`while found < degree` 驱动整个流程：如果候选充足，往往第一轮（alpha=1.0）就攒够 degree 并提前结束；候选稀疏时，每轮把阈值放宽一点再扫一遍，让更多候选有机会入选。每轮末尾先是 `if current_alpha == alpha { break; }`，然后 `current_alpha = (current_alpha * increment_factor).min(alpha)`。这个写法的效果是：alpha 值越小，剪得越严；alpha 越大，放宽得越慢（每轮最多乘 1.2），但终点阈值越高、放行越多。

### 第二步：候选 i 的快速跳过

内层对每个 i 先取出 `states[i]` 的 `occlude_factor` 与 `last_checked`（用解构把另外字段忽略）。若 `occlude_factor > current_alpha`，说明这个候选在上轮就被封存了，`continue` 跳过。接着读 `neighbor.distance()` 得到 d(p,i)，再取 ID；ID 为 `None` 就把该状态的位置设 `f32::MAX` 并跳过。注意这里"候选距离"作为参数名 `distance_ik` 传给后面 `update_occlude_factor`——命名里的 i 指源点，k 指当前候选。

### 第三步：只和已选邻居比，且只从上次停下的地方续扫

核心的 `while last_checked as usize != found` 循环是理解复杂度的关键。`found` 是当前已选邻居的个数，`last_checked` 是这个候选上次检查到第几个邻居。每轮用 `states[last_checked].neighbor` 取出第 `last_checked` 个邻居在候选池中的下标，先把 `last_checked` 加一。如果这个邻居在候选池里的位置 `result_position >= i`，说明它排在候选 i 后面（或就是 i 自己），不该拿来遮挡 i，跳过；否则用 `compute_distance(neighbor, v)` 算候选 i 与这个已选邻居的距离 d(j,k)。

两个细节：其一，这个循环只遍历"已选邻居"（通过 `states[n].neighbor` 间接定位），未入选的候选从不参与遮挡判定；其二，`last_checked` 在循环内与循环后都被写回 `states[i]`，所以下一轮 alpha 放宽时，i 只和"新增的"那些邻居比，已经比过的不会重算。这正是把 O(n²) 的朴素四重循环压到可承受范围的关键——它仍然与候选数平方相关，但常数小得多。

### 第四步：更新遮挡因子并即时剪枝

每比一个邻居，调用 `prune_kind.update_occlude_factor(d(p,i), d(j,k), occlude_factor, current_alpha)` 拿到新的最大遮挡因子。紧接着 `if occlude_factor > current_alpha { break; }`——一旦超过阈值立即停止扫描，把这个候选判出局。这种"早停"让被明显遮挡的候选只需比到第一个"遮得住它的"邻居就退出，不必扫完所有已选邻居。

### 第五步：入选的封存与落位

如果扫完所有已选邻居都没超过阈值，候选通过。源码把 `states[i].occlude_factor` 设成 `f32::MAX` 封存它，然后 `states[found].neighbor = i as u16; found += 1;`。这里有个精妙的细节：写 `states[found]` 时，如果 found < i，这一步会覆盖掉 `states[found]` 原来作为"候选 found"的跟踪状态——但候选 found 要么已经在前面被处理过（i 是升序，found 只会小于等于 i），要么它的状态已不再需要，所以覆盖是安全的。最终 `states[0..found]` 变成一张"入选候选在原池中的下标"表，返回给上层。

### 第六步：三角不等式规则的真实判定式

`TriangleInequality` 分支不是直接的 `d(p,r) <= d(p,u)` 绝对距离比较。源码写的是：若 `distance_jk == 0.0`（候选与已选邻居完全重合）直接返回 `f32::MAX` 无条件丢弃；否则返回 `current_factor.max(distance_ik / distance_jk)`。候选出局的条件是"对所有已选邻比对取到的最大比率超过 alpha"。直觉是：已选邻居 j 离候选 k 极近、源点离 k 远，则比率 d(p,k)/d(j,k) 很大，k 被 j 遮住——找 k 走 p→j→k 更自然。`alpha=1` 时这个比率式接近三角不等式的绝对比较，但源码做的始终是比率，容忍度由 alpha 连续调节。

### 第七步：内积规则的倍数判定

`Occluding` 分支按相似度工作。源码注释说明内积的相似度是负值（足够相似的向量）。判定是：若 `distance_jk < current_alpha * distance_ik`，返回 `current_alpha + OCCLUDING_MASK`（掩码常量 0.01），否则保持 `current_factor`。加 0.01 掩码是为了让返回值刚好越过 `current_alpha` 触发出局，又不至于像 `f32::MAX` 那样极端。`PruneKind::from_metric` 明确映射：L2 / Cosine / CosineNormalized → 三角不等式，InnerProduct → Occluding。度量选错会导致图质量显著下降，配置层把这个绑定放在 `from_metric` 里而不是让调用方随手传。

### 第八步：上层的 occlude_list 如何消费结果

`index.rs::occlude_list` 先把 `pool.map_in(...)` 成 `cache`（排除源点自己），调用纯算法拿到 `found`，然后用 `neighbors.resize(found)` 拿一个写守卫，逐个把 `states[n].neighbor` 对应的 ID 写进输出邻接表，`guard.finish(found)` 收尾，并断言 `neighbors.len() <= degree`。如果开启了饱和（全局 `saturate_after_prune` 且 `alpha > 1.0`，或 `Options.force_saturate` 为真），它会按原候选顺序把被跳过但还没入选的候选贪心 `push` 进邻接表直到补满 degree——`AdjacencyList::push` 自带去重，所以这里不用显式查重。默认 `SATURATE_AFTER_PRUNE = false`，因为饱和会拖慢建图，主要为邻接表长度由后端固定的 provider 准备。

### 第九步：复杂度与为什么要截断候选池

内层循环对每个候选比对所有已选邻居，最坏 O(m²)（m 为候选数），外加渐近 alpha 的外层最多若干轮。`max_occlusion_size` 默认 750，类型上限 `u16`（MAX=65535），源码注释直说：剪枝对候选数是平方复杂度，750"给足候选又不让剪枝时间爆炸"。插入搜索可能访问几千个点，只有最近的 750 个进入剪枝——这是候选池截断的根本原因。理解这一点，就能回答"为什么不把所有访问点都拿去剪枝"：不是不想，是平方级成本不允许。

### 第十步：与 Backedge 剪枝共享同一内核

回填反向边时，若邻接表超过 `max_degree`，`add_edge_and_prune` 会调 `robust_prune_list`。它把现成邻接表里的 ID 重新填进工作集、算好到源点的距离，构造候选池，再走同一个 `occlude_list` → `robust_prune`。区别只在传进去的 `Options.force_saturate = false`（注释：反向边场景只有有限候选，保留其中最好的即可，不必饱和）。插入主路径与更新路径因此共享一套剪枝算法，只是候选来源与后处理开关不同。

<figure class="wiki-viz" data-viz="diskann-robust-prune-alpha" data-kind="curve-plot" data-title="alpha 增大时保留边数与图密度的变化曲线"></figure>

## 一次操作里数据怎么变

取一次具体的剪枝：候选池按到源点距离升序排好（d 分别为 0.10、0.12、0.13、0.20、0.25、0.30），目标 `degree = 4`，`alpha = 1.2`，用 `TriangleInequality`。为看清判定，下面以最终阈值 `current_alpha = 1.2` 这一轮为例（渐近循环实际先从 1.0 起步再放宽到 1.2）。假设候选 1 与候选 0 距离 d(j,k) = 0.05，候选 2 与候选 0 距离 0.20，候选 3 与候选 0 距离 0.09。

| 步 | 候选 i | 已选邻居 | 关键计算 | occlude_factor 变化 | 结果 |
|---|---|---|---|---|---|
| 0 | — | 空 | current_alpha = 1.2 | 各 state 默认 0.0 | 无邻居，首个候选直接入选 |
| 1 | 0（d=0.10） | 空 | while 循环被跳过 | — | 入选，states[0].neighbor=0，found=1 |
| 2 | 1（d=0.12） | 0 | d(p,1)/d(0,1)=0.12/0.05=2.4 | 0→2.4 > 1.2 | 被候选 0 遮挡，出局 |
| 3 | 2（d=0.13） | 0 | d(p,2)/d(0,2)=0.13/0.20=0.65 | 0→0.65 ≤ 1.2 | 通过，入选，found=2 |
| 4 | 3（d=0.20） | 0、2 | 与 0 比率 0.20/0.09≈2.22 | 0→2.22 > 1.2 | 早停，出局 |
| 5 | 4（d=0.25） | 0、2 | 与 0 比率 0.25/0.24≈1.04、与 2 的比率更小 | 取历史最大 ≤ 1.2 | 入选，found=3 |
| 6 | 5（d=0.30） | 0、2、4 | 某比率 = 1.35 | 0→1.35 > 1.2 | 早停，出局 |
| 7 | — | — | found=3 < degree=4，current_alpha=1.2=alpha | 循环退出 | 返回 3 条（未补满） |

最后一步展示了"未补满"的常态：`while found < degree` 的外层循环在 alpha 到顶后 `break`，若候选不够或遮挡太强，found 可以小于 degree。是否补满由饱和开关决定，默认不补——邻接表短一点比强行连冗余边更健康。

再看一眼三个字段在这张表里的联动，就能把"贪心"落到实处：`states[n].neighbor` 只记录入选候选的下标，所以上一步的已选邻居集合不随被剪掉的候选增长；`states[i].last_checked` 让候选 4、5 在扫描时跳过那些"位置 ≥ i"的邻居（指向自己的或排在后面的），避免自遮挡与未来遮挡；`states[i].occlude_factor` 取历史最大而非最近一次，所以即使某个邻居只是"曾经"遮住候选，候选也不会因为后来遇到一个远的邻居就重新放行。三个字段分别负责"已选集合""扫描进度""历史峰值"，缺一不可——这正是主循环能在 O(m²) 内完成遮挡判定的全部状态。

对照 f01 里插入主路径的表，可以更清楚看到剪枝在整条链上的位置：搜索阶段只填 `visited` 不改邻接表；候选池截断到 750 后进入这一节的主循环；主循环返回的 `found` 条边经 `occlude_list` 换算成图 ID 写进新点出边；最后才是反向边回填。换句话说，本节是"搜完—写回"之间那段纯计算——它决定了新点的出边到底连向哪些方向，也决定了后续回填会把新点带给哪些老点。把剪枝结果从 `states[0..found].neighbor` 的下标表换成图 ID 的那一步在 `occlude_list` 里完成：`neighbors.resize(found)` 拿写守卫，逐个把 `states[s.neighbor]` 对应的下标换成图 ID，`guard.finish(found)` 收尾，并断言长度不超过 degree。下标与 ID 的这层分离让纯算法层完全不依赖 provider 的 ID 编码，换后端时不用动剪枝循环。

## 关键取舍

### 贪心早停 vs 全局最优

每个候选只和已入选的邻居比，一旦被遮挡立即退出，入选的邻居不会被后来的候选替换。这换来了 O(m²) 而非指数级的组合搜索，也换来了实现的简单——`last_checked` 让每轮只做增量比对。代价是结果依赖候选的扫描顺序（按距离升序是最自然的顺序），且不一定是最优邻居集。Vamana 论文接受了这个取舍，因为图索引本就允许近似。

### alpha 的召回与开销

alpha 越大剪得越松，图越密，召回上限越高，但邻接表更长、扇出更大、建图时距离计算更多；alpha 越小剪得越狠，图越稀、内存越省，但可能剪掉有用的长程边使召回下降。默认 1.2 是经验折中。要注意内积路径的掩码 0.01 与比率路径的除法在数值特性上完全不同，同一个 alpha 值在两种度量下的"松紧感"并不等价。

### 候选池上限与图质量

`max_occlusion_size` 默认 750，压住剪枝的平方复杂度。调大能让剪枝看到更多候选、图质量略升，但建图时间近似平方增长；类型上限 `u16`（65535）是状态字段宽度的硬约束（`states[i].neighbor` 是 `u16`）。这是典型的"用更多计算换更好图"的旋钮，但受类型宽度封顶。

### 度量绑定规则

`PruneKind::from_metric` 让算法与距离函数解耦，同一套 `robust_prune` 注入不同规则。代价是配置必须和度量一致：内积走比率式会算出毫无意义的遮挡，L2 走倍数式也一样。`from_metric` 把绑定做成函数而非约定，减少选错的机会。

## 边界与常见误解

- 以为遮挡判定是"已选邻居比新点更近就遮挡"的绝对距离比较（`d(p,r) <= d(p,u)`），其实 L2/Cosine 走的是比率 `d(p,k)/d(j,k)` 与 alpha 的比较，内积走的是 `d(j,k) < alpha * d(p,k)` 的倍数比较，都不是直接的绝对距离比较。
- 以为每个候选每轮都从头扫所有已选邻居，其实 `last_checked` 记下进度，后续轮次只从上次停下的地方续扫；而且只扫"已入选"的邻居（通过 `states[n].neighbor` 定位），未入选的候选不参与遮挡。
- 以为 `f32::MAX` 只表示"永久排除"，其实它同时标记"已入选/已封存"——两种情况内层开头都会 `continue` 跳过，因此同一个哨兵值承担两个语义。
- 以为 `alpha` 越大剪得越狠、图越稀，其实相反：阈值越高遮挡越难成立，放行越多，图越密。默认 1.2；alpha=1.0 时 `occlude_list` 还会因为 `alpha > 1.0` 不成立而跳过饱和后处理，两个开关联动。
- 以为剪枝一定补满到目标度数，其实 `while found < degree` 在 alpha 到顶后 `break`，候选不够时 found 可小于 degree；默认 `SATURATE_AFTER_PRUNE = false` 不补齐。
- 以为 `IntraBatchCandidates` 是 `PruneKind` 的第三个变体，其实 `PruneKind` 只有 `TriangleInequality` 与 `Occluding` 两个变体；批内候选是独立配置枚举，管的是候选来源，不是遮挡判定。
- 以为 `index.rs` 的 `robust_prune` 与 `internal/prune.rs` 的 `robust_prune` 是同一个函数，其实前者是 I/O 与工作集准备层（负责 `fill` 和下标换 ID），后者是纯算法层；前者通过 `occlude_list` 调用后者。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann/src/graph/internal/prune.rs` | `robust_prune` | 渐近 alpha 的双重循环主算法 |
| `diskann/src/graph/internal/prune.rs` | `State` | occlude_factor / last_checked / neighbor 三字段状态 |
| `diskann/src/graph/internal/prune.rs` | `Context` / `Scratch` | 算法视图与可复用分配池 |
| `diskann/src/graph/internal/prune.rs` | `Options` | force_saturate 开关 |
| `diskann/src/graph/config/mod.rs` | `PruneKind` | TriangleInequality 与 Occluding 两种规则 |
| `diskann/src/graph/config/mod.rs` | `update_occlude_factor` | 比率式与倍数式遮挡判定的真实实现 |
| `diskann/src/graph/config/mod.rs` | `from_metric` | 度量到剪枝规则的绑定 |
| `diskann/src/graph/config/mod.rs` | `OCCLUDING_MASK` | 内积规则的 0.01 越阈掩码 |
| `diskann/src/graph/config/defaults.rs` | `ALPHA` / `MAX_OCCLUSION_SIZE` | 默认 1.2 与候选上限 750 |
| `diskann/src/graph/index.rs` | `occlude_list` | 上层准备与结果换算，含饱和后处理 |
| `diskann/src/graph/index.rs` | `robust_prune` | I/O 与工作集准备层 |
| `diskann/src/graph/index.rs` | `robust_prune_list` | 反向边场景的现成邻接表剪枝 |
| `diskann/src/graph/internal/sorted_neighbors.rs` | `SortedNeighbors` / `map_in` | 候选池部分选择排序与类型投影 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：本文所有符号的出处，注意本地是 Rust workspace v0.63.0，目录结构为各 crate，而非旧 C++ 的 `src/` + `include/`。
- [DiskANN 项目 Wiki：论文与机制总览](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)：Vamana 与 RobustPrune 的上游论文背景。
- [Vamana 论文：Rand-NSG / Vamana 的图构建与剪枝](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)：遮挡剪枝与 alpha 的出处，本文第六步的比率式判定即源于此。

## 与主核 / AI 的关系

这一页讲的是图索引剪枝的纯算法面，不涉及主核事务。对 AI 应用有三点可迁移的工程启示。其一，**贪心早停是近似检索的常态**：候选按距离升序扫、被遮挡立即退出、已选邻居不被替换——agent 在生成图更新或近邻筛选逻辑时，要接受"先到先得"的顺序依赖，而不是强求全局最优。其二，**一个连续旋钮控制结构密度**：alpha 把召回与建图开销的取舍压到一个数上，且按度量自动选判定规则，这种"算法骨架不变、规则注入"的做法适合可组合系统。其三，**用哨兵值统一语义**：`f32::MAX` 同时表达"排除"和"封存"，配合 `last_checked` 的增量续扫，把平方级循环压到工程可承受——这是写高性能索引代码时值得复用的状态压缩技巧。
