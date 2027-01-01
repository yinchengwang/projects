---
project: postgres
feature: join-search
page_type: feature
schema_version: 2
refs:
  - path: src/backend/optimizer/path/joinrels.c
    symbols: [join_search_one_level, make_join_rel]
  - path: src/backend/optimizer/path/joinpath.c
    symbols: [add_paths_to_joinrel]
  - path: src/backend/optimizer/path/allpaths.c
    symbols: [standard_join_search]
---

# 连接枚举与算法候选

<figure class="wiki-viz" data-viz="postgres-e06-join-search" data-kind="flow-chart" data-title="连接枚举与算法候选：DP、合法性与 joinpath"></figure>

## 一句话职责


连接搜索逐层构造合法的关系组合，并为每个组合生成可比较的连接算法路径。

连接搜索用动态规划在关系集合上逐层组合：`standard_join_search` 把初始关系放入 `join_rel_level[1]`、逐层调用 `join_search_one_level` 配对（有 joininfo/等价类连接或顺序约束时考虑 bushy，必要时才笛卡尔积），每次配对经 `make_join_rel` 查集合是否已存在并由 `join_is_legal` 检查外连接/半连接/LATERAL 合法性，合法则创建 joinrel 并 `add_paths_to_joinrel` 枚举嵌套循环（含参数化内侧）、合并、哈希及并行/FDW 的候选路径。

## 先讲个场景


当 FROM 里有多个表、它们之间有连接条件（`WHERE a.id = b.aid AND b.k = c.k`）时，优化器要决定的不只是「用哪个索引读每张表」，还有**先连哪两个、再和谁连、用什么算法连**。这就是连接枚举（join order / join search）。
问题的规模很可观：N 个关系的连接顺序可能有 N! 种（一个 10 表的查询就有 362 万棵树），还要为每个连接选算法（嵌套循环、哈希、合并）、为内侧选是否用索引。PostgreSQL 的做法是**动态规划**：
- 以「关系集合」（`relids`，一个位图）作为子问题的身份。`{A,B}` 的 joinrel 不管由 `A⋈B` 还是 `B⋈A` 算出都是同一个。
- 先算只有 1 个关系（基表）的路径；再对每个大小为 2 的集合求连接路径；然后用大小为 1 和 2 的集合组合出大小 3 的；如此逐层，直到所有关系。
- 每个 joinrel 上，用「该集合的最优子路径」（或几个候选）去与另一个集合组合。因为每个子集只保留最优的一批路径，这一步就能以较低代价找到较好的树形。
- 并不是层层都穷举：若要用一个更大的子集当一侧（bushy 树，如 `(A⋈B)⋈(C⋈D)`），它只在有连接条件等有利情形下被考虑；毫无连接条件的笛卡尔积会尽量推迟。
关键约束是**合法性**：外连接（LEFT/RIGHT/FULL）有空值扩展语义，半连接（SEMI/ANTI）有方向性，LATERAL 有依赖顺序 —— 这些都不是随便交换两边就等价的。`join_is_legal` 在构造 joinrel 之前按 `SpecialJoinInfo` 检查，非法就返回 NULL。另外如果关系太多（`geqo_threshold` 之上）会改用 GEQO 遗传算法来搜；本页只讲标准 DP。
这一页讲：关系的集合与 joinrel、逐层搜索循环、`make_join_rel`/`join_is_legal`、`add_paths_to_joinrel` 的算法枚举（嵌套循环/合并/哈希及并行与非标准连接）。

## 数据结构长什么样


### 连接关系（joinrel）与它的身份

`RelOptInfo` 对连接结果也适用（`reloptkind = RELOPT_JOINREL`）。它的身份是 `relids`：一个 `Bitmapset`，其中每一位对应 `PlannerInfo` 里一个关系（基础关系的 relid 下标）。`join_rel_hash`（以 relids 为键的哈希表）与 `join_rel_list`（列出所有已构造的 joinrel）让同一个集合不会重复构造 —— 当不同组合（`A⋈B` 与 `B⋈A`、或 `(A⋈B)⋈C` 与 `A⋈(B⋈C)`）指向同一个 relid 集合时，它们找到的是同一个 joinrel，其 `pathlist` 里累积各自贡献的候选路径。joinrel 上还有：`joininfo`（可以作为连接条件用的 RestrictInfo）、`baserestrictinfo` 里能被下推到这里的（`joinrel->baserestrictinfo`）、`reltarget`（连接输出的列）、`rows`（估计行数）、`pathlist` 等。

### `SpecialJoinInfo`

外连接、半连接等「不能随意交换」的连接，在规划早期（`deconstruct_jointree` 之后 `make_one_rel` 之前）被整理成 `SpecialJoinInfo` 列表（`root->join_info_list`）。每个 `SpecialJoinInfo` 描述一个特殊连接：`jointype`（`JOIN_LEFT`、`JOIN_FULL`、`JOIN_SEMI`、`JOIN_ANTI`……）、`lhs`/`rhs`（左右两侧涉及的关系集合：`min_lefthand`/`min_righthand` 是最小的必需关系集；`syn_lefthand`/`syn_righthand` 是语法上写的那一侧集合）、`ojrelid`（这个外连接在 rtable 里的 OJ RTE 的下标）以及「延迟」标记（`delay_pg` 之类）。`join_is_legal` 用这些信息判断：现在这个连接（把 rel1 与 rel2 合成一个集合）是否会破坏某个特殊连接需要的关系划分（比如把右表的一部分提前连到左连接的外面）。

### 连接条件：`RestrictInfo` 与等价类

可以用于连接的 `RestrictInfo` 来自两类：WHERE 中的连接条件（引用了两个以上关系）被分发到 `joininfo`（按涉及的 relids 的补集或其中一侧为键）；以及由等价类（`EquivalenceClass`，「a.x = b.y」把 a.x 与 b.y 放进同一个等价类）派生的。生成 joinrel 时会从这两类中收集「这个 joinrel 的 join clause」（`generate_join_implied_equalities` 用等价类为某个连接对生成等值条件）。这些条件决定了「能不能用哈希连接（有没有可哈希等式）」「能不能用合并连接（有没有可 merge 的等式）」。

### `JoinPathExtraData` 与连接路径的种类

生成连接路径时，`add_paths_to_joinrel` 把一批公共参数打包成 `JoinPathExtraData`：`restrictlist`（这个连接对上可用的 RestrictInfo 列表，从 joinrel 的 join clause 收集而来）、`sjinfo`（对应的 SpecialJoinInfo）、`semifactors`（半/反连接的选择率因子）、`mergeclause_list`（可用于合并连接的等值条件）、`param_source_rels` 等。算法上的连接路径依次是 `NestLoopPath`、`MergePath`、`HashPath`（都是 `JoinPath` 的变种，`JoinPath` 带 `jointype`、`inner_path`/`outer_path`、`restrictclauses`、`joinrestrictinfo`、可能还有 `bitmap` 条件）。每条路径记录它的 `path.pathkeys`（输送什么顺序，合并连接会保留连接键上的顺序）、`rows` 与代价。

### 渐进式「窗口」：`join_rel_level`

搜索的「层次」由一个数组 `join_rel_level[]` 表示：`join_rel_level[k]` 是指针数组，装这一层（由 k 个初始 jointree 项组成）的 `RelOptInfo`。每一层的构造只依赖更小的层（这就让它成为自底向上的 DP）。为什么按「项数」分层而不是按实际关系数？因为 jointree 项可能本身就是一个继承/分区父项（一个项对应多个子关系）或子查询 —— 「初始项」正好是连接搜索的基本单元。

### GEQO 的开关及它在结构上的位置

`make_rel_from_joinlist` 决定用哪种搜索：若 `geqo_threshold` 被满足（连接数超过阈值，或 `geqo` 设置为 `GEQO_ON`/`GEQO_FORCE_ON`），调用 `geqo()`；否则用 `standard_join_search`。两条路径的输入输出一致（都是「最终关系的路径」），区别只在搜索方式。`geqo` 把连接顺序编码为「基因」（排列），用遗传算法找近似最优解，其细节在另一页。

## 机制是什么



标准搜索使用动态规划：`join_rel_level[k]` 保存由 k 个初始 jointree 项组成的连接关系，逐层尝试关联连接条件或连接顺序约束允许的组合。`join_is_legal` 在 `make_join_rel` 内检查外连接、半连接和 LATERAL 的限制；`RelOptInfo` 以 relids 集合作为 joinrel 身份，多个构造顺序可汇入同一关系对象。

在每个合法 joinrel 上，`add_paths_to_joinrel` 再考虑 nestloop、mergejoin、hashjoin 等实现并按成本、路径键和参数化信息保留非支配候选。搜索不是对任意 SQL 都穷举所有排列：约束使部分顺序不合法，启发式延迟无条件笛卡尔组合。规划规模过大时调用端可改走 GEQO；本页不讨论其遗传算法细节。

连接搜索可以理解为「在集合上做动态规划」：一个关系的集合是一个子问题，它的「最优候选集」由它的子集的候选集组合而来。这种子问题归并之所以有效，是因为连接的结果只由「这个集合里有哪些关系、连接条件是什么」决定，而不取决于先连哪一个 —— 这就是为什么 relids 能作为 joinrel 的同一身份。在这个框架上，再叠加「合法性」（SQL 语义限制哪些组合）与「算法选择」（同一个连接对可生成多种算法的路径）这两层。

连接搜索可以理解为「在集合上做动态规划」：一个关系的集合是一个子问题，它的「最优候选集」由它的子集的候选集组合而来。这种子问题归并之所以有效，是因为连接的结果只由「这个集合里有哪些关系、连接条件是什么」决定，而不取决于先连哪一个 —— 这就是为什么 relids 能作为 joinrel 的同一身份。在这个框架上，再叠加「合法性」（SQL 语义限制哪些组合）与「算法选择」（同一个连接对可生成多种算法的路径）这两层。

与关系建模一样，连接搜索不直接「读数据」：它所有的判断都基于候选路径自带的行数、代价与排序信息，以及连接条件（`RestrictInfo`）的可匹配性。它输出的也不是最终计划（那是 `create_plan` 的事），而是「最终关系的几条候选路径」。

## 怎么实现的



1. `standard_join_search` 将 `initial_rels` 放进 `join_rel_level[1]`，从二元层开始逐层调用 `join_search_one_level`，处理完该层关系后为其生成分区连接/并行 gather 等路径并确定 cheapest。
2. `join_search_one_level` 优先对有 joininfo、等价类连接或顺序约束的关系配对；满足条件时也考虑 bushy 组合。若当前层完全无解，最后尝试左深/右深笛卡尔组合；存在特殊连接约束时允许中间层暂时空缺。
3. 每次候选配对调用 `make_join_rel`，先合并 relids 并由 `join_is_legal` 判定方向、特殊连接类型及 LATERAL 参数关系；非法候选返回 NULL，不构造路径。合法后创建或查找对应 joinrel 与 RestrictInfo 列表。
4. 对 INNER join 两种输入方向都会尝试；外/半/反连接依据语义决定可用方向，FULL JOIN 只有可支持其条件的实现。特殊情况可先唯一化半连接 RHS 再按普通连接处理。
5. `add_paths_to_joinrel` 选择可用 merge 条件并计算参数来源约束，调用不同路径构造逻辑：nestloop 可利用参数化内侧路径，mergejoin 需要可用排序或加排序，hashjoin 根据哈希连接条件建立候选；可并行及 FDW 路径也按条件加入。
6. 成本下界预检和 `add_path` 剔除被现有路径支配者；每个 joinrel 同一规划调用内由 `PlannerInfo` 持有，多个等价组合累计各自候选路径，不涉及跨后端同步锁。

实现上，连接搜索的几个核心函数职责分明：`join_search_one_level` 负责「产生这一层的 joinrel 候选」（配对），`make_join_rel` 负责「一个配对的合法性 + 创建/查找」，`add_paths_to_joinrel` 负责「为这个连接对枚举算法路径」，`add_path` 负责「剪枝」。

值得注意的几点：其一，配对时的「连接条件来源」有两处 —— `joininfo`（被分发到连接对的 RestrictInfo）与等价类（由 `generate_join_implied_equalities` 从等值类导出隐含条件）。其二，连接条件也会影响「能生成哪种算法的路径」：只有可哈希的等式才有哈希连接，只有可合并的等值才有合并连接。其三，很多 joinrel 会有来自多个父子组合的路径（例如 `{A,B,C}` 可以由 `{A,B}⋈C`、`{A,C}⋈B`、`A⋈{B,C}` 得到），它们都通过 `add_path` 在同一路径列表里比较，最终选出最优的一些。

实现上，连接搜索的几个核心函数职责分明：`join_search_one_level` 负责「产生这一层的 joinrel 候选」（配对），`make_join_rel` 负责「一个配对的合法性 + 创建/查找」，`add_paths_to_joinrel` 负责「为这个连接对枚举算法路径」，`add_path` 负责「剪枝」。

值得注意的几点：其一，配对时的「连接条件来源」有两处 —— `joininfo`（被分发到连接对的 RestrictInfo）与等价类（由 `generate_join_implied_equalities` 从等值类导出隐含条件）。其二，连接条件也会影响「能生成哪种算法的路径」：只有可哈希的等式才有哈希连接，只有可合并的等值才有合并连接。其三，很多 joinrel 会有来自多个父子组合的路径（例如 `{A,B,C}` 可以由 `{A,B}⋈C`、`{A,C}⋈B`、`A⋈{B,C}` 得到），它们都通过 `add_path` 在同一路径列表里比较，最终选出最优的一些。

实现上的另一个细节是「初始化」：`standard_join_search` 一开始把 `initial_rels`（初始关系数组）放进 `join_rel_level[1]`；但初始关系里可能有一个是继承/分区的子关系（appendrel）—— 它们的路径已经在 `set_rel_pathlist` 阶段生成了。之后的每一层只把「连接」当作新候选的来源。

此外，`join_search_one_level` 里配对时的左右顺序很重要：对同一个「左右关系」的配对，`make_join_rel`（内部对 INNER 会尝试两个方向）负责去重，使得「rel1 ⋈ rel2」与「rel2 ⋈ rel1」不会被当成两个不同的 joinrel。这一层「按集合归一」是把 N! 降到 2^N 的关键。

## 一次操作里数据怎么变


### 一次标准的 DP 搜索

`query_planner` 调 `make_one_rel(root, joinlist)`：先 `set_base_rel_pathlists`（第 e05 页）为每个基础关系生成候选路径；然后 `make_rel_from_joinlist`。如果连接数超过 `geqo_threshold`（且开了 GEQO）就走 `geqo`；否则 `standard_join_search`。

`standard_join_search(root, ...)`：
1. 把初始关系（`initial_rels` 里由 jointree 项去重、去掉被继承展开掉的那一个）放入 `root->join_rel_level[1]`。
2. `for (level = 2; level <= nrels; level++)` 调 `join_search_one_level(root, level)`。
3. 每个 level 结束后，遍历当前层的 joinrel，为它生成额外的路径（`generate_partitionwise_join_paths`、`generate_useful_gather_paths` 等），并 `set_cheapest(rel)`。
4. 若某一层没有生成任何 joinrel（可能因为特殊连接的「延迟」），继续判断是否可以提前结束 —— 有 `join_info_list` 的情况可能到不了全集？实际是「中间层可以有空缺」的延迟处理。
5. 最终所有关系的 joinrel（`relids` 是全集）的 `cheapest_total_path` 是「基础关系的最终路径」，返回它。

`join_search_one_level(root, level)` 的关键是**配对**。它按这样几种方式找左右两边：
- **用 joininfo 配对**（最常用）：对一个已计算的 joinrel（较小）与一个基础关系（或另一个已计算的），看它们之间有没有连接条件能构成合法的连接（有 `joininfo`）。这种「一侧是单表、另一侧是已连接的子集」形成的是**左深树**为主的匹配。
- **bushy 配对**：两侧都是已连接的子集（大小都 > 1），当存在**共享的等价类**或顺序约束使得两边必须被连接时——它会在没有更简单的匹配时尝试某些 (left, right) 对。这样允许生成 `(A B) ⋈ (C D)` 这类形状。
- **笛卡尔积配对**：若前面都没有产生任何 joinrel，才把所有已确定的「关系」两两配对（不管有没有连接条件）。这保证连通性，又避免无条件笛卡尔积带来的组合爆炸。
- 配对后调 `make_join_rel(root, rel1, rel2)`：先查 `join_rel_hash`（该集合是否已存在）；用 `join_is_legal` 判定方向/类型是否合法；合法则 `build_join_rel` 创建 joinrel（计算估计行数 `set_joinrel_size_estimates`、收集 join clauses）并调用 `add_paths_to_joinrel` 生成该连接对的路径。

所以 joinrel 的「代价」来自它的 `pathlist` 中路径的代价（由 `cost_size` 与 `cost_*_join` 算出）；「最优」由 `set_cheapest` 选。一个 joinrel 的 `pathlist` 会累积来自不同连接对（不同组合）的候选路径，最终留存的只是 `add_path` 判为「不被支配」的那些。

### `add_paths_to_joinrel`：算法枚举

对每个 joinrel，按两侧关系的候选路径生成各算法的 join 路径：
- **嵌套循环**（`add_paths_to_joinrel` 调 `try_nestloop_path`）：外侧是 rel1 的某条路径，内侧是 rel2 的某条路径。对内侧，可以是任意可用路径（顺序扫描等），也可以是**参数化路径**（依赖外侧提供的参数）：`try_nestloop_path` 检查 `ParamPathInfo` 的要求（外侧必须能提供那些参数）并算成本。参数化的内侧（如「内表的索引，按 outer 的列 = 参数来找」）让嵌套循环在自连接和选择性高的等值连接上变得非常有用。并行版本也在这里（parallel nestloop 在内侧并行地执行）。
- **合并连接**（`add_paths_to_joinrel` 的 `match_merge`）：需要连接条件是「可合并」的等值（`equality_ops` 的成员、操作符族一致），两侧按这些键排序。若一侧的路径没有按这些键的排序，可在这条路径上额外加 Sort（`create_sort_path` 由 `make_merge_join_path` 加），或利用已经有序的路径（例如索引扫描）。闭环（semi/anti）也支持 merge。
- **哈希连接**：需要可哈希的等值条件（`hashable`）。对每个侧选一条路径，构造 `HashJoin` 的候选：外侧扫描，内侧先建哈希表（或反过来）。它会计算 `cost_hashjoin`（哈希表大小、附带哈希的内存成本、可能的 batching）；并行哈希连接也生成。
- **特殊情况**：`JOIN_SEMI`/`JOIN_ANTI` 的「unique-ify RHS」：为了允许嵌套循环的使用，把内侧去重（`create_unique_path`）后按普通连接的语义处理。
- **FDW**：若涉及外部表，调用 FDW 的 `GetForeignJoinPaths`；分区连接由 `generate_partitionwise_join_paths` 在层后处理。

所有生成的路径都交给 `add_path` 比较（被支配者丢弃）。注意：连接代价估算部分包括 `cost_size`（输出行数）与 `cost_*_join`（每个算法的成本公式）。

### 合法性与约束：几个不合法/受限的例子

- `t1 LEFT JOIN t2 ON ...` 再与 `t3` 连接，若试图先生成 `t2 ⋈ t3`（跳过外连接）就可能非法：因为 t2 只为匹配左行而存在（不匹配时补 NULL），先把它与 t3 连接会改变其内容与空值语义。`join_is_legal` 会根据 `SpecialJoinInfo` 的 `min_lefthand`/`min_righthand` 判定——右侧的关系集合不能在没有完成该外连接之前与其他关系连成一个不按此划分的集合。
- 半连接 `SEMI` 的右侧对输出不贡献列，只是「是否存在」的判定，因此两侧不可随意交换/合并。
- `LATERAL` 右侧的查询依赖左侧列（`lateral_vars`），顺序固定，`join_is_legal` 要核实依赖可满足。
- 对于合法的 INNER 连接，两个方向（rel1⋈rel2 与 rel2⋈rel1）都会尝试（`make_join_rel` 对 `JOIN_INNER` 用两个方向的调用）。
- 对 OUTER 连接只有一种有意义的连接对（外连接需要保留哪一侧），由 `SpecialJoinInfo` 约束。

## 边界与常见误解


- 以为连接搜索枚举所有 N! 种顺序：不是。DP 按关系集合（子集）来算，每个子集只生成与保留有限的候选；bushy 只在有利条件时考虑，笛卡尔积尽量推迟。
- 以为每个「连接结果」只能有一条路径：不 —— `pathlist` 保存多条（不同算法、不同顺序、不同输出顺序/启动代价）；`set_cheapest` 只是标记最优的那条。
- 以为 DP 对每个子集「只取最优」就总能得到全局最优：并不完全 —— 连接的代价不一定满足最优子结构（缓冲、并行、排序等因素），所以 planner 保留的是「不被支配的一组路径」，而不只有一条。
- 以为连接顺序只受「连接条件」约束：外连接的空值语义、半连接的方向、LATERAL 的依赖都会约束合法性（`join_is_legal`）。非法组合连 joinrel 都不会被构造。
- 以为半连接/反连接可以像普通内连接那样交换两侧：不可以；它的方向有语义。
- 以为连接算法选择与顺序选择是分开的两步：同时进行 —— `add_paths_to_joinrel` 对每种顺序下的每种算法都生成路径。
- 以为并行连接只是在代价上打折：不 —— 由 `parallel_aware`/`parallel_safe`、worker 数、共享 GUC（`parallel_setup_cost` 等）决定哪些路径可并行，并由 Gather 节点汇合。
- 以为背包式地「先小表」总是最优：不 —— 连接的选择性由条件与统计估算决定；小表先未必好（例如适合用哈希的小表作内侧等）。
- 以为超过阈值只是「慢一点」：如果关系数超过 `geqo_threshold`，会改用 GEQO（遗传算法）来近似搜索 —— 那是另一种搜索方式（另页）。
- 以为 `make_join_rel` 被重复调用会重建：不会，它以 relids 查 hash 表，同一个集合只构造一次。

## 关键取舍


- **源码事实：**逐层 DP 会生成不同子集关系，bushy 组合只在有相关连接条件或顺序约束时考虑；笛卡尔积延迟到无连接边或最后补救阶段。**架构推论：**限制组合规模以换取规划时间可控；全面枚举无连接条件的 bushy 子树会显著扩大候选数，而过度限制又可能漏掉仅能以笛卡尔子问题满足的合法计划。
- **源码事实：**`join_is_legal` 检查 `SpecialJoinInfo` 的最小左右关系集和 LATERAL 依赖，路径生成还拒绝参数化依赖与当前外连接输出冲突的候选。**架构推论：**连接算法候选必须服从 SQL 语义和可供参数顺序；若只按估算成本排列而不验证这些依赖，低成本方案也可能无法保持空值扩展或相关引用语义。

- **按关系集合做 DP**：每个子集只算一次，指数级复杂度但可行；代价是关系数多时（2^N 太大）需要阈值或 GEQO。
- **限制 bushy 组合**：bushy 树（左右皆已有连接）只在有连接条件等有利情形考虑；代价是可能漏掉某些真正最优的树形，收益是搜索空间可控。
- **笛卡尔积推迟**：尽量避免无条件的组合爆炸；代价是某些「只能通过笛卡尔积」的最优计划找不到（但通常有别的等价的、下限的树形）。
- **合法的连接顺序有限制**：外连接/半连接/LATERAL 不只是「代价」问题而是合法性问题；代价是搜索要带着这些约束（`SpecialJoinInfo`/`join_is_legal`）走。
- **算法候选全交给 add_path 剪枝**：每种算法（nestloop/merge/hash/并行/参数化）都造路径候选；代价是候选数量多，收益是最终选择更有依据。
- **参数化路径与排序利用**：嵌套循环的内侧按参数走索引、合并连接利用已有的排序；代价是路径记录了很多依赖（`param_info`、`pathkeys`）。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/optimizer/path/joinrels.c` | `join_search_one_level` | 枚举指定关系数层级的合法连接组合 |
| `src/backend/optimizer/path/joinrels.c` | `make_join_rel` | 语义验证后取得 joinrel 并触发路径生成 |
| `src/backend/optimizer/path/joinpath.c` | `add_paths_to_joinrel` | 为已确定的 joinrel 组合算法和路径属性 |
| `src/backend/optimizer/path/allpaths.c` | `standard_join_search` | 初始化分层集合并驱动标准动态规划搜索 |

- `src/backend/optimizer/path/allpaths.c`：`standard_join_search`、`make_one_rel`、`make_rel_from_joinlist`。
- `src/backend/optimizer/path/joinrels.c`：`join_search_one_level`、`make_join_rel`、`join_is_legal`、`build_join_rel`。
- `src/backend/optimizer/path/joinpath.c`：`add_paths_to_joinrel`、`try_nestloop_path`、`try_mergejoin_path`、`try_hashjoin_path`。
- `src/backend/optimizer/util/pathnode.c`：`create_nestloop_path`、`create_mergejoin_path`、`create_hashjoin_path`。
- `src/include/optimizer/paths.h` 与 `src/include/nodes/pathnodes.h`：`RelOptInfo`、`SpecialJoinInfo`、`RestrictInfo`。
- `src/backend/optimizer/path/costsize.c`：`cost_joinrel_size_estimates` 与各连接代价函数。

- `src/backend/optimizer/path/allpaths.c`：`standard_join_search`、`make_one_rel`、`make_rel_from_joinlist`。
- `src/backend/optimizer/path/joinrels.c`：`join_search_one_level`、`make_join_rel`、`join_is_legal`、`build_join_rel`。
- `src/backend/optimizer/path/joinpath.c`：`add_paths_to_joinrel`、`try_nestloop_path`、`try_mergejoin_path`、`try_hashjoin_path`。
- `src/backend/optimizer/util/pathnode.c`：`create_nestloop_path`、`create_mergejoin_path`、`create_hashjoin_path`。
- `src/include/optimizer/paths.h` 与 `src/include/nodes/pathnodes.h`：`RelOptInfo`、`SpecialJoinInfo`、`RestrictInfo`。
- `src/backend/optimizer/path/costsize.c`：`cost_joinrel_size_estimates` 与各连接代价函数。

## 参考



- [PostgreSQL 文档：查询规划器](https://www.postgresql.org/docs/current/planner-optimizer.html) —— 规划器选择查询执行方案
- [PostgreSQL 源码：joinrels.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/joinrels.c) —— 连接顺序合法性与关系枚举

- [PostgreSQL 源码：joinrels.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/joinrels.c)
- [PostgreSQL 源码：joinpath.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/joinpath.c)
- [PostgreSQL 文档：规划器的工作原理](https://www.postgresql.org/docs/current/planner-optimizer.html)
- [PostgreSQL 文档：EXPLAIN 与 JOIN](https://www.postgresql.org/docs/current/using-explain.html)

- [PostgreSQL 源码：joinrels.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/joinrels.c)
- [PostgreSQL 源码：joinpath.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/joinpath.c)
- [PostgreSQL 文档：规划器的工作原理](https://www.postgresql.org/docs/current/planner-optimizer.html)
- [PostgreSQL 文档：使用 EXPLAIN](https://www.postgresql.org/docs/current/using-explain.html)

## 与主核 / AI 的关系


动态规划枚举关系子集、比较不同 join 算法，是数据库优化器通用概念；主核是否使用同样的合法性结构与算法需单独核实。暂无直接 AI 对应。

连接搜索是「子集动态规划 + 合法性与算法约束」的经典实现：把「选连接顺序」问题归约成「在每个子集上求最优候选」，再用约束（外连接的空值扩展、半连接方向、LATERAL 依赖）限制哪些组合可以出现。这个思路在任何需要「枚举组合并剪枝」的场景里都适用 —— 例如查询多源检索的融合顺序、把多个工具调用组合成流水线：要按集合或子问题来组织搜索，并尽早过滤掉语义上不成立或代价显然被支配的候选。

