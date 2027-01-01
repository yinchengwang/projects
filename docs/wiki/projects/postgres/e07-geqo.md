---
project: postgres
feature: geqo
page_type: feature
schema_version: 2
refs:
  - path: src/backend/optimizer/geqo/geqo_main.c
    symbols: [geqo]
  - path: src/backend/optimizer/geqo/geqo_eval.c
    symbols: [geqo_eval]
  - path: src/backend/optimizer/geqo/geqo_pool.c
    symbols: [random_init_pool, alloc_pool]
---

# 遗传查询优化

<figure class="wiki-viz" data-viz="postgres-e07-geqo" data-kind="flow-chart" data-title="遗传查询优化：GEQO 的编码、种群与连接树构造"></figure>

## 一句话职责


GEQO 在关系数较多时以遗传搜索近似探索连接顺序，并把优胜染色体转为连接关系。

GEQO 在连接数达到阈值（`geqo_threshold`）或 GUC 要求时替代标准 DP：把初始关系的连接次序编码为 `Gene` 数组的染色体，用随机初始化的 `Pool`（`random_init_pool`）经 `geqo_selection`、交叉（默认 ERX）、变异生成子代，由 `geqo_eval` 在临时内存上下文里用 `gimme_tree`（按 tour 顺序把关系按连接条件并入 clump、最后强制笛卡尔）构造 joinrel 并取最便宜总代价作适应度，经 `spread_chromo` 插入池，最后取最优 tour 构造并返回 joinrel。

## 先讲个场景


查询里连接的表一多，优化器最头疼的「连接顺序搜索」就炸了。标准做法是动态规划：对「关系集合」的每个子集求最优连接路径，再逐层组合。可是子集数是 2^N 量级的（虽然连接条件会剪掉一些）。10 个表还可以；超过 `geqo_threshold`（默认 12）后，光是枚举子集就可能让规划时间长得不可接受。
GEQO（Genetic Query Optimizer，遗传查询优化）就是为这种大连接准备的**另一种搜索方式**：不再枚举所有子集，而是像遗传算法那样在「连接顺序的候选」里进化。一个候选连接顺序（一条排列，称为 tour 或染色体）经 `gimme_tree` 变成一棵连接树、算出路路径的代价作为**适应度**；一群这样的候选组成池，每代选两个好父本、交叉出一个子代、再评价、替换池里最差的。若干代后取最优的那条。
要点有三：
- **编码**：一条染色体就是把「初始关系」排成的一个顺序；交叉（如 ERX 边重组）尽量继承两个父本里好的相邻关系。
- **评价法**：每个顺序都真正去构造一次连接树（`make_join_rel`→`add_paths_to_joinrel`）并取最便宜路径的代价；评估间不能互相污染，所以每次在临时内存上下文里做，做完恢复规划器的状态。
- **构造树是贪心的**：`gimme_tree` 按顺序把关系逐一并入当前的「clump」（已连接的关系组），优先与有连接条件的 clump 合并，最后才把没有连接条件的组用笛卡尔积强制合并。
GEQO 是启发式的，不保证全局最优；也不利用启动代价和参数化路径（它只用最便宜总代价）。它只替代「连接顺序搜索」这一环，其余（单表路径、算法候选、代价估算、合法性检查）都是同一套。这一页讲 GEQO 的流程与数据结构：编码、池与初始化、评估、选择与交叉、clump 构造。

## 数据结构长什么样


### 染色体、基因与池

`Gene` 就是一个整数（`typedef int Gene`），取值是初始关系的编号（1..num_gene）。`Chromosome` 有一个 `string`（`Gene *`，长度 `num_gene` 的排列）与 `fitness`（double，越小越好；无效 tour 是很大的数）。`Pool` 有 `size`（染色体的个数）、`string_length`（每条的长度，即关系个数）、`data`（`Chromosome *` 数组）与 `index_to_chromosome[]`（按 fitness 排序的索引映射）。`sort_pool` 排序、`spread_chromo` 用 fitness 把子代插入池中并淘汰最差的个体（按排序的索引移位）。

### GEQO 的私有状态：`GeqoPrivateData`

挂在 `root->join_search_private`（planner 的扩展状态）上：`initial_rels`（初始关系数组）、`pool`（池）、`generations`、`gimme_tree` 用到的东西（`clumps` 之类），以及 `root`。它跟着一次 `geqo()` 调用生灭（`root->join_search_private` 的分配与释放都在这里）。

### `Clump`：构造树时的「已连组」

`gimme_tree` 里的 `Clump` 是一个小结构（在 `geqo_eval.c` 里局部定义）：`rels`（`RelOptInfo *` 列表或合并后的一个 joinrel）、`size`（这组包含多少个初始关系）、`num_rels` 等。它表示「已经被合并成一组的关系」。`merge_clump` 把一个 clump 与已有的 clumps 合并（调用 `make_join_rel`），返回合并后的新 clump（或 NULL 表示不能合并）。这里的所有合并仍经过 `make_join_rel` 的合法性检查，不会绕过外连接/半连接的约束。

### 记录的「外部」结构

`geqo` 的函数在规划器里操作的是同一套 `PlannerInfo`/`RelOptInfo`（`initial_rels` 是基础关系的 `RelOptInfo` 或由 appendrel 组合起来的子关系）。返回的是一个 `RelOptInfo *`（全部关系的 joinrel），其 `pathlist` 里的路径就是 GEQO 的搜索所构造出来的候选。

### GA 参数的来源与规模估算

`geqo_effort`、`geqo_pool_size`、`geqo_generations` 三个 GUC 控制预算：`gimme_pool_size(nr_rel)` 在没有显式指定 `geqo_pool_size` 时按 `effort` 与关系数决定池大小；`gimme_number_generations(pool_size)` 按池大小决定代数（池越大需要的代数越少）。经验上池大小与代数都随关系数增长，但都有上限，这样即使连接数很多，评估次数也有界（每次评估构造一棵计划树）。这些值是「经验公式」而非精确推导 —— GEQO 的设计目标就是让大连接下的规划时间可预测。

### 池里的「适应度序」与选择

`Pool` 的染色体数组本身不排序（插入时用 `spread_chromo` 的移动维护一个「按 fitness 排列的索引」`index_to_chromosome[]`），而 `geqo_selection` 用 `linear_rand` 按这个次序选：越靠前的（fitness 越小）被选中的机会越大（`bias` 控制偏向程度）。每代对池里的每个位置各产生一个新个体，用新个体与当前成员比较后决定替换哪一个（`spread_chromo`）：这使池的总体质量随代际提高，同时保留多样性（不是简单地把最差的全部换掉，而是按序插入、尾部挤出）。

## 机制是什么



当 `allpaths.c` 判定启用 GEQO 且关系项数量达到阈值时，连接搜索改调 `geqo`，不再执行标准全层动态规划。染色体编码初始关系访问次序，种群保存多种候选；每代选择父本、交叉生成子代并按规划成本评估，优胜个体保留。最终最优 tour 由 `gimme_tree` 按其顺序构建合法 joinrel。

它降低大连接问题的搜索压力，但不保证找到全局最低成本，也不支持标准路径选择中的所有维度：`geqo_eval` 明确不优化部分结果快速取数，也不利用参数化路径信息。关系合法性仍由共同 `make_join_rel` 等接口约束；本机制不替代扫描路径或连接算法生成。

GEQO 把「选连接顺序」当作一个组合优化问题来近似求解：解空间是关系的所有排列，目标函数是「用这个顺序构造出的计划的总代价」。遗传算法在这里提供一个「在有限预算内尽量找到好解」的流程 —— 它不保证最优，但把搜索成本变成可预测的（固定池大小与代数）。这个替换是在「连接顺序搜索」这一层发生的，因此它和标准 DP 共享其余的机制（路径生成器、算法候选、代价估算、合法性检查）。

GEQO 把「选连接顺序」当作一个组合优化问题来近似求解：解空间是关系的所有排列，目标函数是「用这个顺序构造出的计划的总代价」。遗传算法在这里提供一个「在有限预算内尽量找到好解」的流程 —— 它不保证最优，但把搜索成本变成可预测的（固定池大小与代数）。这个替换是在「连接顺序搜索」这一层发生的，因此它和标准 DP 共享其余的机制（路径生成器、算法候选、代价估算、合法性检查）。

从另一个角度看，GEQO 的「机制」是把连接顺序搜索变成一个黑盒的进化过程：它不需要知道「为什么某个顺序好」，只要对任意候选顺序能用 `gimme_tree` 构造成一棵计划树并算出总代价即可。这让它可以复用标准规划器里一切「构造连接路径与代价」的代码，而只替换「哪些顺序被尝试」这一部分。

## 怎么实现的



1. `geqo` 获取 planner extension 私有状态并保存初始关系列表，设置随机种子；根据关系数与 effort 或用户配置决定 pool 大小和代数，分配 `Pool` 中每个染色体的 Gene 数组。
2. `random_init_pool` 反复生成随机 tour 并调用 `geqo_eval` 计算适应度；无效个体不占种群位置。连续大量初始尝试仍无有效项时报告错误，避免无限重试。
3. 初始 pool 按 fitness 排序；每代 `geqo_selection` 选择父母，编译期选定的交叉算子产生子代，`geqo_eval` 评估并由 `spread_chromo` 按适应度插入、替换当前最差成员。
4. `geqo_eval` 为每次评估建立临时 MemoryContext，保存并暂时断开既有 join-rel hash，记录 join_rel_list 长度；`gimme_tree` 依据 tour 将关系聚为 clump 并尝试合法合并，必要时强制尝试剩余合法组合。
5. 若能形成单一 joinrel，以其 cheapest total path 的 cost 与 disabled_nodes 作为 fitness；非法 tour 返回最大惩罚。退出时恢复 join_rel_list/hash 并删除临时上下文，避免每个评估的临时路径元数据累积。
6. 主循环结束后取排序首位 chromosome，再调用 `gimme_tree` 构造最终关系；清理 pool、父子染色体和 planner extension 私有状态，返回最优 joinrel。

从实现上看，有几处值得留意。其一，编码选择「关系排列」而不是「树形」，使交叉变异简单（只需保持排列的性质），代价是从排列到树的映射（`gimme_tree`）需要一层贪心构造。其二，评估在隔离状态下进行（保存并恢复 join-rel 状态），否则评估间会互相污染、内存会不断增长 —— 这也是为什么 GEQO 的每一步都刻意小心处理内存上下文与规划器状态。其三，评价用「最便宜总代价」一种指标（而不是同时考虑启动代价/参数化），因此 GEQO 下的计划在「快速取数」等维度上不如标准 DP 全面。

从实现上看，有几处值得留意。其一，编码选择「关系排列」而不是「树形」，使交叉变异简单（只需保持排列的性质），代价是从排列到树的映射（`gimme_tree`）需要一层贪心构造。其二，评估在隔离状态下进行（保存并恢复 join-rel 状态），否则评估间会互相污染、内存会不断增长 —— 这也是为什么 GEQO 的每一步都刻意小心处理内存上下文与规划器状态。其三，评价用「最便宜总代价」一种指标（而不是同时考虑启动代价/参数化），因此 GEQO 下的计划在「快速取数」等维度上不如标准 DP 全面。

GEQO 在源码里还有一个很容易被忽略的细节：它对「外部关系/并行」的处理。GEQO 生成的 joinrel 路径是普通路径；如果涉及并行，`standard_join_search` 在每层后会做的那步（`generate_useful_gather_paths` 等）并不适用于 GEQO（它没有「逐层」的概念），因此 GEQO 下可并行的连接路径可能要等到更上层（例如上层关系或 Gather 的处理）去生成 —— 其可用性弱于 DP 情形。这一点与「不利用启动代价与参数化」一致：GEQO 是全面性上做了取舍的近似搜索。

## 一次操作里数据怎么变


### `geqo(root, number_of_rels, initial_rels)` 的主流程

1. 取得/建立 `GeqoPrivateData`（在 `root->join_search_private`），存入 `initial_rels`。
2. 设随机种子（`geqo_seed` 非零时用它；否则从系统随机源取），用 `geqo_random` 生成后续的随机数（决定选择与初始池）。
3. 由 `gimme_pool_size(number_of_rels)` 与 `gimme_number_generations(pool_size)` 算出池大小与代数（`geqo_effort`、`geqo_pool_size`、`geqo_generations` 等 GUC 影响）。
4. `alloc_pool` 分配池；`random_init_pool` 反复生成随机排列并用 `geqo_eval` 评价，填满池（无效的丢弃）。
5. `sort_pool` 按 fitness 排序。
6. 对每代：对池里每个下标做一次「选择—交叉—变异—评价—插入」：
   - `geqo_selection(root, momma, daddy, pool, bias)`：用 `linear_rand` 按 fitness 排序的序号做偏向选择，选出两个父本；
   - 按编译时选定的交叉算子（默认 ERX：`gimme_edge_table` → `gimme_tour`）产生子代的 `Gene *`；子代还带上 `fitness`；
   - `geqo_mutation` 以一定概率交换子代基因；
   - `geqo_eval(root, child->string, num_gene)` 评价；
   - `spread_chromo(root, child, pool)` 把子代按 fitness 插入（替换最差者或按序插入）。
7. 代数结束时，取 `pool->data[0]`（排序后最优）的染色体；再调一次 `gimme_tree` 构造 `RelOptInfo` 并返回。释放池与临时对象。

### `geqo_eval` 与 `gimme_tree` 的细节

`geqo_eval(root, tour, num_gene)` 在评估前把规划器的「已有连接关系」状态保存下来：`join_rel_list` 的长度（或指针）、`join_rel_hash`；然后用一个新的临时内存上下文执行 `gimme_tree`；结束后把 `join_rel_list` 截回该长度、恢复 `join_rel_hash`，并删除临时上下文。这样每个 tour 的评估都是一个「干净的世界」：不会把一个 tour 产生的 joinrel 留给下一个 tour（否则，不同的构造会互相影响最优路径或 debug 断言）。

`gimme_tree(root, tour, num_gene)`：`clumps = NIL`。遍历 tour 的每个 gene：拿它对应的初始关系的 `RelOptInfo`；`new_clump` = 单个关系的 clump；`clumps = merge_clump(root, clumps, new_clump, num_gene, false)`。`merge_clump` 会比较 new_clump 与 clumps 里每个 clump：若两者可以合法相连（`join_is_legal` 允许）且 `desirable_join` 为真（两者之间有连接条件），就 `make_join_rel` 合并成一个更大的 clump，从 clumps 中移除旧的两个、加入新的，并继续（直到新 clump 不能再与任何 clump 合并）。最后 `merge_clump` 以「强制」模式把没有连接条件的剩余 clumps 也合并（笛卡尔积），直到只剩一个 joinrel，返回它。

`desirable_join(root, rel1, rel2)`：检查两个关系之间是否有连接条件（能形成 joininfo）；对 INNER 且无连接条件时返回假（不主动笛卡尔）；有的话真。这样构造器会先「沿着连接条件」把关系组合在一起，只在不得不时用笛卡尔积。

### 最优个体的输出

`geqo()` 返回的 `RelOptInfo *` 就是全部关系的最终 joinrel。它由 `gimme_tree` 用最终最优的 tour 构造 —— 但注意：这一步构造的 joinrel 用的是「规划器当前的正常状态」（不再是临时上下文里的），并且其路径会被放入规划器，供上层的 `set_cheapest`/后续处理使用。

## 边界与常见误解


- 以为 GEQO 保证找到最便宜的计划：不，它是启发式搜索（有限池、有限代），只能保证返回一个较好的计划；GEQO 的搜索是随机的，不同运行可能得到不同的计划（除非固定 `geqo_seed`）。
- 以为 GEQO 与 GEQO 之外的路径是两套不同的路径生成/代价模型：不，它只替换「连接顺序的搜索」；单表路径、`add_paths_to_joinrel` 的算法候选、代价估算都是同一套。
- 以为 GEQO 检查所有连接顺序：不，它只评估「池里的染色体」经 `gimme_tree` 构造的那棵树（贪心构造，一条 tour 一棵树）。
- 以为 GEQO 会利用启动代价、参数化路径、并行等所有优化维度：它按最便宜总代价评价（`geqo_eval`），不特别考虑「快速取数」与参数化路径。
- 以为 `gimme_tree` 总是先合并有连接条件的关系：是的（`desirable_join`），且只在最后才把没有连接条件的 clump 强制用笛卡尔积相连；若在强制合并时违反合法性仍会失败。
- 以为一条染色体唯一对应一棵连接树：不 —— 同一个排列经 `gimme_tree` 得到树，但多个排列可能构造出同一棵树；反过来同一个排列总是构造同样的树。
- 以为 `geqo_eval` 的评估不影响规划器状态：它必须在临时内存上下文里进行并在结束后恢复 `join_rel_list`/`join_rel_hash`，否则不同评估的候选会互相污染、内存也会累积。
- 以为 GEQO 一遇到无效 tour 就失败：不，它会丢弃该个体并重新生成，直到池满；但连续多次无法得到有效个体时会报错。
- 以为 GEQO 的交叉只发生在两个父本的对应位置：不，ERX/ OX / PX / PMX 都是排列上的算子（继承的是「相邻关系」或「区间顺序」），并不一一对应。
- 以为 GEQO 只在「很大的连接」时用：它可由 `geqo` GUC 强制开启（`force_on`/`on`），也可关闭；阈值判断依赖连接数与 GUC。

## 关键取舍


- **源码事实：**遗传搜索用有限 pool/代数近似替代标准 DP；随机初始化会丢弃无效 tour，`geqo_eval` 对无效连接顺序返回最大 fitness。**架构推论：**用不保证最优的搜索换取大规模连接规划的可控开销；若完整枚举可能保留更优解，但连接组合增长会拖慢优化器。
- **源码事实：**每次适应度计算使用独立临时 MemoryContext，并恢复 `join_rel_list` 和原 hash；`gimme_tree` 对关系按 desirable join 合并，最后才尝试强制合并剩余 clump。**架构推论：**这控制重复评估的内存与笛卡尔候选生成；若评估中不恢复状态会让候选互相污染、内存随种群评估次数增长，若一开始总强制合并则会耗费更多路径构造预算。

- **遗传搜索代替穷举子集**：大连接时把规划时间控制在可预测的范围内；代价是不保证全局最优，而且结果可能随随机数变化。
- **用排列编码**：交叉与变异的实现简洁、可以继承好的「相邻关系」；代价是同一树形有多种编码，搜索空间里有冗余。
- **贪心构造（gimme_tree）**：从 tour 到树是确定的、线性时间；代价是不同 tour 可能得到同一棵树（编码冗余）且构造过程本身可能错过更好的树形。
- **只按总代价评价**：评价简单；代价是不照顾启动代价/参数化路径（快速取数、嵌套循环内侧）。
- **固定池大小与代数（effort）**：预算可预测；代价是「努力程度」这一旋钮要由用户调（更大 effort 更慢但可能更好）。
- **每次评估都隔离（临时上下文 + 恢复状态）**：评估干净、内存不累积；代价是每次评估都要重建一棵计划树（成本高）。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/optimizer/geqo/geqo_main.c` | `geqo` | 管理种群初始化、迭代、遗传算子和最佳 tour 输出 |
| `src/backend/optimizer/geqo/geqo_eval.c` | `geqo_eval` | 在隔离规划临时状态下将 tour 评为成本适应度 |
| `src/backend/optimizer/geqo/geqo_pool.c` | `alloc_pool` | 分配固定种群容量及 chromosome Gene 存储 |
| `src/backend/optimizer/geqo/geqo_pool.c` | `random_init_pool` | 随机填充有效个体并排除非法 tour |

- `src/backend/optimizer/geqo/geqo_main.c`：`geqo`、`gimme_pool_size`、`gimme_number_generations`。
- `src/backend/optimizer/geqo/geqo_eval.c`：`geqo_eval`、`gimme_tree`、`merge_clump`、`desirable_join`。
- `src/backend/optimizer/geqo/geqo_pool.c`：`alloc_pool`、`random_init_pool`、`sort_pool`、`spread_chromo`。
- `src/backend/optimizer/geqo/geqo_selection.c`：`geqo_selection`、`linear_rand`。
- `src/backend/optimizer/geqo/geqo_erx.c`：`gimme_edge_table`、`gimme_tour` 等 ERX 交叉算子；以及 `geqo_ox1.c`、`geqo_ox2.c`、`geqo_px.c`、`geqo_pmx.c`。
- `src/backend/optimizer/geqo/geqo_mutation.c`：`geqo_mutation`；`geqo_copy.c` 等。

- `src/backend/optimizer/geqo/geqo_main.c`：`geqo`、`gimme_pool_size`、`gimme_number_generations`。
- `src/backend/optimizer/geqo/geqo_eval.c`：`geqo_eval`、`gimme_tree`、`merge_clump`、`desirable_join`。
- `src/backend/optimizer/geqo/geqo_pool.c`：`alloc_pool`、`random_init_pool`、`sort_pool`、`spread_chromo`。
- `src/backend/optimizer/geqo/geqo_selection.c`：`geqo_selection`、`linear_rand`。
- `src/backend/optimizer/geqo/geqo_erx.c`：`gimme_edge_table`、`gimme_tour` 等 ERX 交叉算子；另有 `geqo_ox1.c`、`geqo_ox2.c`、`geqo_px.c`、`geqo_pmx.c`。
- `src/backend/optimizer/geqo/geqo_mutation.c`：`geqo_mutation`；`geqo_copy.c`、`geqo_random.c` 等。

## 参考



- [PostgreSQL 文档：查询规划器配置](https://www.postgresql.org/docs/current/runtime-config-query.html) —— GEQO 相关规划配置入口
- [PostgreSQL 源码：geqo_main.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/geqo/geqo_main.c) —— 遗传查询优化主循环

- [PostgreSQL 源码：geqo 目录](https://github.com/postgres/postgres/tree/master/src/backend/optimizer/geqo)
- [PostgreSQL 源码：geqo_main.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/geqo/geqo_main.c)
- [PostgreSQL 源码：geqo_eval.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/geqo/geqo_eval.c)
- [PostgreSQL 文档：遗传查询优化](https://www.postgresql.org/docs/current/runtime-config-query.html)

- [PostgreSQL 源码：geqo 目录](https://github.com/postgres/postgres/tree/master/src/backend/optimizer/geqo)
- [PostgreSQL 源码：geqo_main.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/geqo/geqo_main.c)
- [PostgreSQL 源码：geqo_eval.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/geqo/geqo_eval.c)
- [PostgreSQL 文档：遗传查询优化](https://www.postgresql.org/docs/current/runtime-config-query.html)

## 与主核 / AI 的关系


遗传算法作为连接顺序近似搜索可与主核优化策略作概念对照；主核是否存在相同机制需核验源码。暂无直接 AI 对应。

GEQO 是「当精确搜索代价太高时，用近似搜索换取可预测预算」的样板：它保留了完整的目标函数（用真实计划构造器评估代价），只是不再穷举解空间。这与其他近似算法（局部搜索、模拟退火、向量检索中的近似最近邻）共享同一种取舍 —— 用「不保证最优」换取「时间可控」。它也提醒：做近似搜索时，编码、评估与状态隔离这些工程细节与算法同样重要。

