---
project: diskann
feature: saturate-adjacency-list
title: 饱和插入补齐邻接表：剪枝后不满度数的表按原候选顺序贪心回填
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/index.rs
    symbols: [occlude_list, robust_prune, robust_prune_list, saturate_after_prune, force_saturate, multi_insert_bootstrap]
  - path: diskann/src/graph/internal/prune.rs
    symbols: [Options, force_saturate, Scratch, Context, robust_prune]
  - path: diskann/src/graph/config/mod.rs
    symbols: [Config, Builder, saturate_after_prune, pruned_degree, alpha]
  - path: diskann/src/graph/adjacencylist.rs
    symbols: [AdjacencyList, push, resize, ResizeGuard, finish, contains]
  - path: diskann-disk/src/storage/disk_index_writer.rs
    symbols: [node_len, create_disk_layout, max_degree]
---

# 饱和插入补齐邻接表：剪枝后不满度数的表按原候选顺序贪心回填

## 先讲个场景

Vamana 的 RobustPrune 是个"淘汰型"算法：它从候选池里一个个挑邻居，凡是被已选邻居遮住的就丢掉。丢完之后，选中的邻居数往往达不到配置里的 `pruned_degree`——比如目标是 64，实际只留下 41 条边。这对内存索引没什么问题，变长邻接表本来就能长能短；但对**定长存储后端**是麻烦：磁盘索引的布局里每个节点的长度 `node_len` 是按最大度数算死的，`node_length = (max_degree + 1) * size_of::<u32>() + vector_size + associated_data`，无论实际邻居是 41 条还是 64 条，磁盘上都得占同样大的槽位。表里空着的部分只能写填充字节。

既然槽位反正留着，不如把剪枝时被跳过的候选按顺序塞回去，把邻接表补满到目标度数。这就是**饱和插入（saturation）**：剪枝完成后，再沿原始候选池扫一遍，凡是还没进邻接表、又没被排除的 ID，就一条条 `push` 进去，直到长度达到 `degree`。补进来的边不经过遮挡判定，质量当然不如剪枝选出来的那批；但它们本来就得占磁盘空间，与其空着不如放点可能有用的连接。

这一页讲清三件事：饱和的触发条件（全局配置开关与每次剪枝的强标志如何或起来）、回填的具体算法（按候选池顺序贪心、靠 `push` 自动去重）、以及为什么这个机制默认关闭却在磁盘后端被强制打开。读完你应该能解释：为什么饱和只在 `alpha > 1.0` 时按配置生效、为什么 bootstrap 阶段无条件饱和、以及补边为什么"数量够但不一定最优"。

## 一句话职责

饱和插入是剪枝后的定长补齐步骤：`occlude_list` 在 RobustPrune 返回后，若 `force_saturate` 为真或配置了 `saturate_after_prune` 且 `alpha > 1.0`，就按候选池顺序把被跳过的候选 `push` 进邻接表，直到长度达到 `pruned_degree`，让定长存储后端能直接落位。

## 机制是什么

### 它解决的是存储形态问题，不是召回问题

 RobustPrune 的输出天然是变长的：遮挡判定淘汰得越多，留下的邻居越少。源码里的 `found` 返回值就是入选数量，上层用 `neighbors.resize(found)` 把邻接表截到这个长度。`debug_assert!(neighbors.len() <= degree)` 明确断言结果不超过度数上限——注意是"不超过"，没有"等于"的保证。

定长后端需要的是"恰好等于"。磁盘布局按 `max_degree` 预计算节点字节数，节点长度与邻居数无关；若邻接表不满，写盘时只在尾部补 filler。饱和机制把这些 filler 位置换成真实边：被遮挡规则淘汰的候选重新入表。这些边的质量弱于剪枝选出的边——它们之所以被淘汰，正因为当时判断它们冗余——但既然空间已经付了钱，放一条弱连接总比放零字节划算。理解这一点是理解整页的钥匙：**饱和优化的是存储利用率，不是图质量，甚至可能轻微损害图质量**。

### 两个触发条件：全局开关与逐次强标志

饱和的触发写在 `occlude_list` 末尾的一行条件里：`if options.force_saturate || (self.config.saturate_after_prune() && alpha > 1.0f32)`。两个来源是或关系：

- **全局配置 `saturate_after_prune`**：`Config` 的布尔字段，`saturate_after_prune(bool)` 设置，`try_from_builder` 里用 `unwrap_or(false)` 解析——**默认是关的**。它还要过一道 `alpha > 1.0` 的闸：alpha 恰为 1.0 时不按配置饱和。
- **逐次强标志 `force_saturate`**：`prune::Options` 的唯一字段，随这次剪枝调用传进来，绕过全局配置与 alpha 闸。

拆成两路的原因是不同调用点诉求不同：配置开关适合"整个索引都想要定长邻接表"的后端；强标志适合"这一次剪枝必须饱和"的特殊阶段——插入重试的末轮兜底、multi_insert bootstrap 的初始建图，都属后者。

### 回填算法：一次线性扫描，贪心到满

饱和代码本身极短：遍历 `context.pool.iter()`（候选池，保持按源点距离升序），一旦 `neighbors.len() >= degree` 就 `break`；跳过 `exclude(id)` 为真的 ID；其余直接 `neighbors.push(*neighbor.id())`。三个细节决定行为：

1. **顺序是候选池原序**：不是按"补哪条边收益最大"重排，而是近的先补。这解释了大图上的现象——补进来的边数量够，但组合未必最优。
2. **`exclude` 仍生效**：起点 ID（由 `is_not_start_point` 排除）、被过滤谓词拒绝的 ID 不会被补进来。饱和不破坏剪枝阶段的排除约束。
3. **`push` 自带去重**：`push` 先 `contains` 再追加，重复边直接跳过。源码注释写得很明确——"AdjacencyList filters out duplicates. No need to explicitly check"，所以回填循环不用自己查重。

<figure class="wiki-viz" data-viz="diskann-saturate-collection" data-kind="collection-state" data-title="剪枝后邻接表在补齐前后的集合快照"></figure>

### 为什么 alpha 要参与条件

`alpha == 1.0` 时 RobustPrune 的遮挡阈值最严（任何遮挡因子大于 1 就淘汰），留下的邻居通常少；按理说这时更需要补齐，为什么反而不补？源码没有给注释解释，但把这个条件与默认值合起来看，意图是清楚的：`saturate_after_prune` 是给"需要定长邻接表的后端"用的开关，这类后端在建图时会显式配置 `alpha > 1.0`；条件里的 alpha 判断是一个保守闸门——避免用户在实验性低 alpha 配置下意外得到被填满的图，改变了召回基线。换句话说，它是"配置生效的前置条件"，不是优化逻辑的一部分。

### 强标志的三个落点

`force_saturate: true` 出现在两类场景。其一，`multi_insert_bootstrap` 里的注释直接说明了动机——"During bootstrap, we want the graph to be as dense as possible to aid in early navigation"，bootstrap 阶段图还很空，密度有助于早期导航，于是无条件饱和。其二，插入重试路径里 `force_saturate: insert_retry.is_some_and(|v| v.should_saturate(attempt))`——候选不够时最后一轮放大搜索窗口并饱和兜底（该算法的阈值与轮次约束见 f06）。其余常规插入路径显式传 `false`，让全局配置决定是否补齐。

磁盘后端的构建与搜索测试代码则统一写 `b.saturate_after_prune(true)`：`diskann-disk/src/build/builder/core.rs`、`diskann-benchmark/src/disk_index/build.rs`、`diskann-disk/src/search/provider/disk_vertex_provider.rs` 里的 config builder 都这么配。这说明全局开关的真正用户是磁盘索引——它的节点长度按 `max_degree` 定死，补满才不浪费。

## 数据结构长什么样

### Config 里的布尔字段

`Config` 的 `saturate_after_prune: bool` 与其他构建参数并列，由 `Builder` 的同名 `Option<bool>` 字段供给。`try_from_builder` 用 `unwrap_or(false)` 解析——这是"默认关闭"的唯一出处。Accessor `saturate_after_prune()` 返回该布尔值，`occlude_list` 是唯一读取点。测试 `test_saturate_after_prune` 用 `[true, false]` 两个值构造 Builder，断言解析结果一致，把这个默认值行为锁住。

### prune::Options：只有一位的逐次控制

`Options` 是 `#[derive(Debug, Clone, Copy)]` 的小结构，唯一字段 `force_saturate: bool`，文档写得很直白——"Force adjacency list saturation"，并解释饱和就是把剪枝后候选表按最大度数用原候选池里被跳过的邻居贪心补齐。因为 `Copy`，调用点可以廉价地按条件造一个 Options：`prune::Options { force_saturate: insert_retry.is_some_and(...) }`。这个结构体的"廉价构造"约束写在文档里——它是热路径参数。

### 剪枝上下文里的邻接表

`prune::Context` 有三个字段：`pool: SortedNeighbors`（输入候选）、`states: &mut Vec<State>`（暂存）、`neighbors: &mut AdjacencyList<I>`（输出）。饱和发生在 `robust_prune` 返回之后、`Context` 还没解构归还之前——它直接往同一个 `neighbors` 里追加，不另建输出。这样设计省掉一次拷贝，也保证补进来的边与剪枝选出的边共享同一个去重约束。

### AdjacencyList 的去重与截断

`AdjacencyList<I>` 是一层 `Vec<I>` 包装（`#[repr(transparent)]`）。`push(i)` 先查 `contains(i)`（底层走 `ContainsSimd` 的 SIMD 判重）再追加；`contains` 不重复保证被源码明确标注为"unsafe code must not rely on this"——它是算法层约束而非内存安全约束。`resize(found)` 返回一个 `ResizeGuard`，调用方用 `guard.finish(found)` 把长度截到实际填入数——这正是 RobustPrune 输出变长的实现手段。饱和阶段绕开 guard，直接 `push` 追加，因为此时要做的是"加长到 degree"而不是"截断到 found"。

### 磁盘节点的定长布局

磁盘索引的元数据记录 `node_len`，写盘时按公式把它算成 `(max_degree + 1) * 4 + vector_size + associated_data_length * size`。邻居数可变，但节点长度固定，尾部用 filler 补齐到 `node_len`；节点在扇区里的偏移由 `(i % num_nodes_per_sector) * node_len` 算出。这个寻址公式要求每条节点严格等长——如果邻接表长度随剪枝结果波动，寻址就要额外存一个长度字段。饱和把邻接表稳定在度数上限附近，正好贴合这套布局。

写盘时邻居数以 4 字节写入，写入前用 `min(final_nbrs.len(), max_degree)` 做截断保护；读端又在测试里断言 provider 的 `graph_degree` 与索引的 `pruned_degree` 相等。两端合起来说明：定长布局不是写盘侧的孤注，而是构建期配置、写盘截断、读端校验三处共同维护的不变量。饱和让剪枝输出尽量贴近这个不变量，减少尾部 filler 与截断发生时的信息损失。

## 怎么实现的

### 第一步：RobustPrune 产出 found 条边

`occlude_list` 先把候选池通过 `pool.map_in` 投影成可线性访问的缓存（被 `exclude` 的候选映成 `None`），然后调 `robust_prune(cache, states, degree, alpha, prune_kind, ...)`。返回的 `found` 是入选数量，通常小于 `degree`。随后 `neighbors.resize(found)` + 遍历 `states[..found]` 把每个入选位置映射回池中的真实 ID，`guard.finish(found)` 收尾。此时邻接表长度 = found，可能远低于目标度数。

### 第二步：判定是否进入饱和

`if options.force_saturate || (self.config.saturate_after_prune() && alpha > 1.0f32)`。注意 `alpha` 是局部变量，取自 `self.config.alpha()`；`degree` 取自 `self.config.pruned_degree().get()`。两个条件任一成立就进入回填循环，否则邻接表保持 RobustPrune 的原样。默认配置下两个条件都不成立——`saturate_after_prune` 默认 false、常规插入传 `force_saturate: false`——所以默认行为是"不饱和"。

### 第三步：按 pool 原序贪心回填

循环体逐行做完四件事：检查 `neighbors.len() >= degree` 就停；检查 `exclude(*neighbor.id())` 就跳过；`neighbors.push(*neighbor.id())` 追加；`push` 内部去重。没有距离阈值、没有遮挡判定、没有任何重排——纯粹"从候选池头开始，能加就加，加满为止"。这是整页最关键的算法事实：**补进来的边数量够，但不一定最优**，因为它完全继承候选池顺序，而候选池顺序只是到源点的距离顺序，没考虑新边与已选边的方向覆盖。

### 第四步：为什么补进来的是"被跳过的候选"

RobustPrune 淘汰的候选在 `states[i].occlude_factor` 上被标成 `f32::MAX`，永久排除；但候选池 `pool` 本身没变，那些 ID 仍按原序躺在里面。饱和重新扫 pool，相当于把"永久排除"的标记忽略掉，重新考虑同一批候选。这就是"补齐用被跳过的候选"的实现真相——不是新搜一批点，而是回头把刚才扔掉的捡回来。由于底层数据已在工作集缓存里（见 f08），这次回填不再读存储层，只是遍历池中的 ID 并写邻接表。

### 第五步：起点与过滤约束不被破坏

`exclude` 闭包在投影阶段把起点映成 `None`，饱和阶段又检查一次 `exclude(id)`。两道检查保证起点不会被补进普通点的邻接表（起点的"只出不进"约束，见 f09）。过滤搜索场景里 `exclude` 还能携带谓词拒绝，饱和不会把被过滤掉的 ID 塞回来。这是饱和能安全开启的前提：它只改变"要不要补满"，不改变"哪些 ID 有资格成为邻居"。

### 第六步：bootstrap 的无条件饱和

`multi_insert_bootstrap` 里造 `prune::Options { force_saturate: true }`，注释点明动机是早期导航需要稠密图。bootstrap 是批量插入的第一阶段，此时图几乎为空，RobustPrune 的候选池也小，剪枝后可能只剩寥寥几条边；若不饱和，后续插入搜索的起始导航会很差。这里的饱和不看配置、不看 alpha，直接强制。代价是 bootstrap 阶段的图边质量偏低，但随后续插入的剪枝与反向边回填会逐渐被修正。

### 第七步：插入重试的末轮兜底

常规插入里 `force_saturate` 来自 `insert_retry.is_some_and(|v| v.should_saturate(attempt))`：只在启用重试算法且当前轮被判定为"该饱和"的那一轮强制补齐（f06 讲 `should_saturate` 的阈值判定）。这条路径的语义与 bootstrap 不同——它不是为了导航，而是候选不足时"用满度数换召回"的退路：既然搜索窗口翻了倍还不够，就把能补的边都补上，尽量增加命中机会。

### 第八步：磁盘后端为什么必须开

磁盘索引把 `node_len` 按最大度数算死，扇区寻址依赖每条节点等长（`disk_sector_graph.rs` 的 `(i % num_nodes_per_sector) * node_len`）。若邻接表长度随剪枝结果波动，写盘时要么浪费 filler，要么得变长编码并额外存偏移。三个磁盘相关构建点统一 `saturate_after_prune(true)`，把邻接表稳定在度数上限，写盘逻辑就能直接按 `max_degree` 切槽。这是"换存储形态"的典型工程折中：图质量略降，换取 O(1) 的扇区寻址与更简单的写盘。

<figure class="wiki-viz" data-viz="diskann-saturate-statediff" data-kind="state-diff" data-title="同一次剪枝在补齐开关两种设置下的邻接表差异"></figure>

## 一次操作里数据怎么变

假设 `pruned_degree = 6`、候选池按距离升序是 `[c1, c2, c3, c4, c5, c6, c7, c8]`，RobustPrune 选出 `[c1, c3, c5]`（`found = 3`）：c2 被 c1 遮住、c4 被 c3 遮住、c6 被 c5 遮住、c7 与 c8 因渐近 alpha 循环提前退出未被评估。

| 步 | 动作 | 邻接表 | 说明 |
|---|---|---|---|
| 0 | `robust_prune` 返回 found=3 | `[c1, c3, c5]` | 只含通过遮挡判定的边 |
| 1 | `resize(3)` + `guard.finish(3)` | `[c1, c3, c5]` | 表被截断到 found |
| 2 | 判定饱和条件（关闭） | `[c1, c3, c5]` | 默认配置下直接结束 |
| 2' | 判定饱和条件（开启） | `[c1, c3, c5]` | 进入回填循环 |
| 3' | 扫到 c2，不在表中，`push` | `[c1, c3, c5, c2]` | 距离最近，先补 |
| 4' | 扫到 c3，已存在，`push` 返回 false | 不变 | `contains` 去重 |
| 5' | 扫到 c4、c6、c7 依次 `push` | `[c1, c3, c5, c2, c4, c6]` | 长度到 6 |
| 6' | 扫到 c8 前检查 `len >= degree` | 停止 | break，c8 不进表 |

结果是开启时邻接表恰好 6 条：3 条"优质边"加 3 条"被淘汰的边"。后者按距离顺序补入，而非按"哪条更能覆盖新方向"排序——这就是"数量够但不一定最优"。若某个候选 ID 被 `exclude` 命中（起点或过滤拒绝），它在第 3'–5' 步会被跳过，跳过后继续扫下一个，直到补满或池耗尽。

### 与未饱和的度数分布对照

未饱和时邻接表长度由遮挡判定决定：不同点的 found 差异很大，度数分布是一条有长尾的曲线；饱和后几乎所有点都被补到 `degree`（除非候选池本身不足 `degree`），分布被压成一根尖峰。对磁盘后端，这个尖峰正是想要的——节点长度按固定度数算，长度稳定才能 O(1) 寻址。对内存后端，尖峰没有收益，只增加了弱边。

把这个差异放到一次插入里看更直观：未饱和的邻接表写盘时尾部全是无信息的 filler，读节点时这些字节仍要从扇区读进来、又被丢弃；饱和后它们变成真实邻居 ID，搜索展开这条邻接表时就多了几条可走的边。代价是这几条边当初被遮挡规则判过冗余，导航效率未必高——但"能走一条弱边"通常好过"读到一段零字节"。这也是磁盘后端宁可牺牲一点图质量也要饱和的务实理由。

需要说明的是，源码仓库里没有"开启饱和后召回下降多少"的实测曲线；`Config` 默认 `false` 与磁盘构建的显式 `true` 是能直接读到的事实，召回影响只能从"补进来的边原本被判冗余"这个算法事实推导——因此这里的曲线图是机制示意，不是基准测量。

<figure class="wiki-viz" data-viz="diskann-saturate-curves" data-kind="curve-plot" data-title="开启补齐后度数分布被压平、召回略降的变化曲线"></figure>

## 关键取舍

### 取舍一：定长存储 vs 图质量

饱和把邻接表稳定到度数上限，换来磁盘扇区的 O(1) 寻址与零 filler 浪费；代价是把被遮挡规则淘汰的弱边塞回图里，可能降低导航效率。内存后端不需要定长，默认关闭；磁盘后端必须定长，统一打开。同一份算法、两种配置，正是 `Config` 把这个选择做成布尔开关的价值。

### 取舍二：贪心顺序 vs 最优补边

补边若按"边际收益最大"排序，需要额外算每条候选与已选边的方向覆盖，代价是 O(n²) 的距离计算；源码直接用候选池原序，一次线性扫描搞定。这是明确的性能取舍：饱和是剪枝后的廉价收尾，不该把 O(n²) 的复杂度再引入一遍。

### 取舍三：默认关闭 vs bootstrap 强制打开

默认关闭让内存索引保持剪枝的高质量；bootstrap 强制打开让稀疏初图具备可导航性。两者不矛盾——bootstrap 是一次性的启动阶段，后续插入会逐步重写邻接表，临时低质量可以接受；常规插入若默认饱和，则会持续把弱边留在最终图里。

### 取舍四：全局开关 vs 逐次强标志

把饱和拆成 `Config` 开关与 `Options.force_saturate` 两路，让"后端级的稳定策略"与"单次调用的特殊需求"各走各的路。若只留全局开关，bootstrap 与重试兜底就得临时改配置；若只留强标志，每个调用点都要重复写配置判断。两路或起来是最小复杂度的折中。

## 边界与常见误解

**误解一：以为饱和会重新搜索候选。** 不会。它只重扫已有的候选池 `context.pool`，把 RobustPrune 淘汰的 ID 捡回来。没有新的图遍历、没有新的距离计算。

**误解二：以为补进来的边和剪枝选出的边等价。** 不等价。补进来的边正是被遮挡规则判为冗余的候选，只是按距离顺序捡回，没做二次质量评估。源码注释把这点写得很清楚——贪心补齐，不保证最优。

**误解三：以为默认开启。** 默认关闭。`try_from_builder` 用 `unwrap_or(false)` 解析；只有显式配置或 `force_saturate` 强标志才会触发。磁盘后端的构建代码显式打开了它。

**误解四：以为 alpha=1.0 时按配置仍会饱和。** 不会。条件里有 `alpha > 1.0f32` 的闸；alpha 恰为 1.0 时全局开关不生效（强标志仍能生效，因为它走或的另一侧）。

**误解五：以为饱和会把起点或过滤掉的 ID 补进来。** 不会。回填循环仍检查 `exclude(id)`，起点的"只出不进"与过滤谓词约束都被保留。

**误解六：以为需要自己查重。** 不需要。`push` 内部先 `contains` 再追加，源码注释明确说不用显式检查。

**误解七：以为饱和改变邻接表的最大度数上限。** 不会。`degree = pruned_degree` 是上限，补到 `>= degree` 立即 break；`debug_assert!(neighbors.len() <= degree)` 在饱和前已断言剪枝结果不越界，饱和本身也不会越过上限。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann/src/graph/index.rs` | `occlude_list` | 剪枝后按条件饱和、按 pool 顺序贪心回填 |
| `diskann/src/graph/index.rs` | `multi_insert_bootstrap` / `force_saturate` | bootstrap 阶段强制饱和以助早期导航 |
| `diskann/src/graph/internal/prune.rs` | `Options` / `force_saturate` | 逐次强标志，控制这次剪枝是否补齐 |
| `diskann/src/graph/config/mod.rs` | `saturate_after_prune` / `Config` / `alpha` | 全局开关、默认 false、alpha 闸 |
| `diskann/src/graph/adjacencylist.rs` | `AdjacencyList` / `push` / `resize` / `ResizeGuard` | 去重追加、截断到 found、饱和绕开 guard |
| `diskann-disk/src/storage/disk_index_writer.rs` | `node_len` / `create_disk_layout` | 定长节点布局，解释为什么磁盘需要饱和 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：`graph/config`、`graph/index.rs` 与 `diskann-disk/src/storage/disk_index_writer.rs` 的源码与本页全部符号出处。
- [Vamana / DiskANN 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)：RobustPrune 的遮挡规则与度数约束背景。
- [Rust Vec::resize 文档](https://doc.rust-lang.org/std/vec/struct.Vec.html#method.resize)：`resize` 与 `ResizeGuard::finish` 所依赖的标准库语义。

## 与主核 / AI 的关系

饱和插入是个小机制，却给出一个在主核与 agent 系统里反复出现的教训。

其一，**"数据形态要贴合存储布局"。** 磁盘索引的节点长度按最大度数算死，变长的剪枝输出与定长扇区不匹配，源码选择补齐而不是改寻址公式。主核的页面、WAL 记录、tuple 也都是定长或按页对齐的——上层算法的自然输出形态与底层存储的自然形态不一致时，总有一边要让步。让 agent 设计存储层时，先问清"寻址公式依赖什么不变量"，比事后补填充字节划算得多。

其二，**默认值是策略声明，不是随意选择。** `saturate_after_prune` 默认 false，磁盘构建显式 true，这不是遗漏而是"内存求质量、磁盘求形态"的策略分工。给 agent 配检索系统时，默认值同样应该在代码里表达主流场景的选择——把"特殊情况才开"的开关默认打开，会悄悄改变所有用户的召回基线。

其三，**贪心补齐是"够用即可"的工程智慧。** 按候选池原序补齐不是最优，但它是 O(n)，且补进来的边本来就是"空间已付费"的填充位。主核的空闲空间回收、agent 的上下文裁剪都有同构问题：用最便宜的贪心把已付费的资源用满，往往好过追求最优却付出超线性代价。区分"必须最优的路径"与"够用就好的收尾"，是控制复杂度的关键。
