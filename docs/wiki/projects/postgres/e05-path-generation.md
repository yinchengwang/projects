---
project: postgres
feature: path-generation
page_type: feature
schema_version: 2
refs:
  - path: src/backend/optimizer/path/allpaths.c
    symbols: [set_rel_pathlist, set_base_rel_pathlists]
  - path: src/backend/optimizer/path/indxpath.c
    symbols: [create_index_paths]
  - path: src/backend/optimizer/path/tidpath.c
    symbols: [create_tidscan_paths]
---

# 访问路径生成

<figure class="wiki-viz" data-viz="postgres-e05-path-generation" data-kind="flow-chart" data-title="访问路径生成：顺序/索引/位图/TID 与候选剪枝"></figure>

## 一句话职责


访问路径生成针对每个关系枚举可行的扫描实现，并把有价值的候选登记给成本比较阶段。

路径生成在关系模型之后为每个关系枚举访问候选：`set_base_rel_pathlists` 对每个基础关系调 `set_rel_pathlist`，按 RTE 类型分派到普通表（`set_plain_rel_pathlist`：顺序扫描、并行顺序扫描、`create_index_paths` 匹配索引的普通/仅索引/位图/参数化路径、`create_tidscan_paths` 的 TID 路径与 `CURRENT OF` 特例）、继承/分区父项（appendrel 组合子路径）、子查询、函数、外部表等；被接受的候选进入 `RelOptInfo.pathlist` 或 `partial_pathlist`，由 `add_path` 剪枝、`set_cheapest` 记下最优。

## 先讲个场景


优化器为查询里的每个关系建好了模型：关系有哪些列、多少行、有什么索引、带哪些约束。接下来的问题是：**读这个关系有哪些办法？** 对一张普通的表，可能的读法并不只有顺序扫描：
- **顺序扫描**（SeqScan）：从头到尾读所有页。没有条件可用时，或者表很小、条件选择率不高时，这是最便宜的。
- **索引扫描**（IndexScan / IndexOnlyScan）：如果条件能匹配某个索引的键，用索引定位到要读的页与行；如果查询要的列都在索引里，还可以只读索引（仅索引扫描）。
- **位图扫描**（BitmapHeapScan）：当有多个条件能分别走不同索引时，先用 BitmapIndexScan 拿到 TID 集合（可能 BitmapAnd 求交、BitmapOr 求并），再统一回表（位图堆扫描）。
- **TID 扫描**：如果条件直接给出了物理行位置（`ctid = ...`），跳过索引直接定位到行。
- 此外还有**并行**版本（用多个 worker 分担）、**采样**（TABLESAMPLE）等。
每一条候选都叫一个 **Path**：它带着「大概要花多少代价」「大概返回多少行」「输出是什么顺序」等信息。生成这些候选的过程就是路径生成（`set_rel_pathlist` 及其各专门函数）。它做的事情包括：遍历关系的可用索引、判断某个索引对哪些条件可用、判断某个索引的输出是否已有需要的顺序、给每条路径算代价、把候选加到 `rel->pathlist` 里。`add_path` 会在加的时候与已有候选比较，把被支配的（在任何方面都不更好的）丢弃。
路径生成只负责**制造候选**，不负责最终选哪个：最后的选择要看上层需求（输出的排序、是拿全部行还是只要开始几行、是否作为连接的内侧需要参数化）。这一页讲单表路径生成：按 RTE 类型分派的入口、普通表的各类路径、索引路径与位图路径的匹配、TID 扫描与 `CURRENT OF` 特例、并行路径与 `add_path` 的剪枝。

## 数据结构长什么样


### `Path` 与它的子类

所有路径的基类是 `Path`：`pathtype`（节点类型，如 `T_SeqScan`、`T_IndexScan`、`T_BitmapHeapScan`、`T_NestLoop` 等）、`parent`（所属关系的 `RelOptInfo`）、`pathtarget`（输出列）、`param_info`（这条路径对哪些「外部参数」有依赖 —— 参数化的路径需要外层提供某些值）、`rows`（估计行数）、`startup_cost`/`total_cost`（启动与总代价）、`pathkeys`（输出的排序）、`parallel_aware`、`parallel_safe`（是否可并行）、`parallel_workers`（请求的 worker 数）、`pathtarget` 等。子类各自加上自己的东西：`IndexPath` 有 `indexinfo`、`indexclauses`、`indexquals`、`indexorderbys`、`indexorderbycols`、`path.scantype`（普通扫描还是仅索引扫描）、`indexonly`；`BitmapHeapPath` 有 `bitmapqual`；`TidPath` 有 `tidquals`；`SubqueryScanPath` 有 `subpath`。这些结构定义在 `pathnodes.h` 里。

### 关系的两个路径列表与 `PathTarget`

`RelOptInfo` 有两个路径列表：`pathlist`（普通路径）与 `partial_pathlist`（只覆盖部分数据、可被并行 Gather 汇合的路径）。前者由 `add_path` 维护，后者由 `add_partial_path` 维护。此外 `RelOptInfo` 还有 `cheapest_total_path`、`cheapest_startup_path`、`cheapest_parameterized_paths` 等「最便宜」的指针（`set_cheapest` 计算后写入）。路径的「输出列」是一个 `PathTarget`（表达式列表与它们的类型），就是前面建模时的 `reltarget` 细化到某条路径。

### `IndexPath` 与位图的结构

`IndexPath` 里：`indexinfo` 是指向 `IndexOptInfo` 的指针（索引定义）；`indexclauses` 是这条索引路径用到的 `IndexClause`（一条查询条件对应一个索引列/表达式，带该条件在索引里如何用来扫描）；`indexquals` 是需要在索引页里检查的「索引限定条件」（有些条件可能只是边界，不用于过滤）；`indexorderbys` 是查询所需的 ORDER BY 列（当索引正好提供该顺序时，把这个需求「吸收」进索引路径，不必再排序）；`indexorderbycols` 是这些列的排序操作符；`scantype`（`ST_IndexScan` 或 `ST_IndexOnlyScan`）。位图路径 `BitmapHeapPath` 的 `bitmapqual` 是一棵由 `BitmapAndPath`/`BitmapOrPath`/`BitmapIndexPath` 组成的树：叶子是某个索引的位图扫描，内部是并/交。`TidPath` 的 `tidquals` 是能确定 TID 的条件列表。

### `ParamPathInfo` 与 `IndexClause`

参数化路径的「依赖哪些参数」由一个 `ParamPathInfo` 描述：它挂在 `Path.param_info` 上，里面记录 `paramids`（需要由外层提供的 `PARAM_EXEC` 参数号）与 `ppi_rows`（在该组参数下该路径估计返回多少行 —— 因为有了参数值，选择率会变化）。同一个关系可能有多组不同的 `ParamPathInfo`（不同的参数集合），对应不同的参数化路径。

`IndexClause` 是把「查询条件」与「索引怎么用它」联系起来的小结构：`rinfo` 是那条 `RestrictInfo`（条件），`indexcol`（这个条件匹配索引的哪一列或哪个表达式），`indexqualorig`（原始条件，用于在索引扫描时重新检查或生成 recheck），`indexqual`（在索引页上实际检查的条件，可能是把原条件改写为对索引列的引用），还有 `indexcol_is_bool_constant_for_query` 等标志。`indexorderbyorig` 等类似地记录「排序所需的列如何与索引列对应」。这些结构让同一个 `IndexOptInfo` 能派生出多条用途不同（等值查找、范围扫描、满足排序）的路径。

## 机制是什么



关系模型建立和大小估计完成后，路径生成根据 RTE 类型派发到普通表、外表、采样表、appendrel、子查询、函数和值等专门逻辑。普通表常考虑顺序扫描、并行顺序扫描、索引扫描与 TID 扫描；候选进入 `RelOptInfo.pathlist` 或并行 `partial_pathlist`，由 `set_cheapest` 标记成本领先路径。

本机制负责生成候选，不负责选定最终全查询计划（最终关系及上层排序/聚合另行比较），也不负责执行扫描。候选受谓词、安全性、索引能力、LATERAL 参数化和并行安全约束；没有可用 TID 路径时，普通顺序/索引路径仍可参加竞争，除 `CURRENT OF` 等执行器要求特例。

路径生成要解决的是「同一个关系可以怎样被读取」。这个问题的答案取决于三样东西：关系有哪些可用的访问结构（索引、TID、外部表接口）、查询有哪些条件能以这些结构来用（索引匹配、TID 条件、参数化条件）、上层要什么（输出的顺序、是只要开始几行还是全部行）。生成的每条候选路径把这些信息合在一起：它说「用这个索引、按这个方向扫、条件是这些、代价大约这么多、输出已按这些列排好序」。接下来的连接搜索与上层规划就从这个候选集里挑选与组合。

路径生成要解决的是「同一个关系可以怎样被读取」。这个问题的答案取决于三样东西：关系有哪些可用的访问结构（索引、TID、外部表接口）、查询有哪些条件能以这些结构来用（索引匹配、TID 条件、参数化条件）、上层要什么（输出的顺序、是只要开始几行还是全部行）。生成的每条候选路径把这些信息合在一起：它说「用这个索引、按这个方向扫、条件是这些、代价大约这么多、输出已按这些列排好序」。接下来的连接搜索与上层规划就从这个候选集里挑选与组合。

再概括一下它和相邻两步的关系：前面（关系建模）给的是「静态事实」——这个关系多少行、有哪些索引、有哪些条件；路径生成把这些事实变成「可选的读法」——每条读法有自己的访问方式、代价、输出性质；后面（连接搜索与上层需求）在这些读法之上做组合与选择。三者之间是「事实 → 候选 → 决定」的关系。

## 怎么实现的



1. `make_one_rel` 先完成 base rel 估算和并行标记，再由 `set_base_rel_pathlists` 遍历基础关系调用 `set_rel_pathlist`；appendrel 成员路径由父 appendrel 统一组合。
2. `set_rel_pathlist` 按 RTE 和继承标记选择专用函数，完成后运行 `set_rel_pathlist_hook`，合并合适的 partial path，调用 `set_cheapest`。
3. 普通表路径入口 `set_plain_rel_pathlist` 先调用 `create_tidscan_paths`；若发现 `CURRENT OF`，该 TID 路径是唯一允许路径并提前返回。否则再加入顺序扫描、符合条件的并行部分扫描及索引路径。
4. `create_index_paths` 遍历关系的 `IndexOptInfo`，先略过未证明可用的部分索引，再分别匹配限制条件、连接条件和等价类条件；构造普通/参数化 `IndexPath`，位图候选先收集，再择取 BitmapAnd/BitmapOr 组合为 BitmapHeapPath。
5. `create_tidscan_paths` 从条件识别 `ctid = 常量`、可用 OR/数组形式、范围条件和 `CURRENT OF`；连接等值还可能形成依赖外关系的参数化路径。`tidpath.c` 的范围扫描仅在 table AM 支持 TID 范围能力时加入。
6. 候选的路径键、required_outer、估计成本和并行属性附着在 Path；`add_path`/`add_partial_path` 依据支配关系过滤，随后上层连接搜索可组合存活候选。

实现上，路径生成有几处值得注意的机制。第一是「分派表」：`set_rel_pathlist` 按 RTE 类型/继承标记选一个专门的生成函数，这是因为不同的关系来源（普通表、子查询、函数、外部表……）读取方式完全不同，但都需要产出 `Path` 放进同一个 `pathlist`。第二是「索引匹配的谓词化」：一个查询条件要能用于某个索引，需要在操作符族里找匹配的成员，并确认条件在索引键上的方向（等值/范围/前向/反向），以及它与部分索引谓词的蕴含关系 —— 这些判断在 `indxpath.c` 中有相当多细节，且直接决定「索引能不能用」。第三是「以排序换代价」：一条有序的索引路径可能比用更便宜的索引 + 上层排序更贵；路径生成阶段只能把它作为一个候选加入，由上层决定。第四是「参数化」：为连接内侧生成的候选，必须把「它依赖哪些外层值」写进 `ParamPathInfo`，供连接搜索判断这种依赖是否满足。

实现上，路径生成有几处值得注意的机制。第一是「分派表」：`set_rel_pathlist` 按 RTE 类型/继承标记选一个专门的生成函数，这是因为不同的关系来源（普通表、子查询、函数、外部表……）读取方式完全不同，但都需要产出 `Path` 放进同一个 `pathlist`。第二是「索引匹配的谓词化」：一个查询条件要能用于某个索引，需要在操作符族里找匹配的成员，并确认条件在索引键上的方向（等值/范围/前向/反向），以及它与部分索引谓词的蕴含关系 —— 这些判断在 `indxpath.c` 中有相当多细节，且直接决定「索引能不能用」。第三是「以排序换代价」：一条有序的索引路径可能比用更便宜的索引 + 上层排序更贵；路径生成阶段只能把它作为一个候选加入，由上层决定。第四是「参数化」：为连接内侧生成的候选，必须把「它依赖哪些外层值」写进 `ParamPathInfo`，供连接搜索判断这种依赖是否满足。

路径生成在代价方面的一个特点是「估算与选择同处一气」：生成每条候选时就立刻用 `costsize.c` 的公式算出 estimate（代价与行数），因为候选的去留（`add_path`）就依赖它。代价公式本身是解析的（页访问、CPU 处理、串行/并行、启动代价 vs 总代价），并不执行真正的扫描；这使规划可以在毫秒级完成，代价是公式中的假设（缓存命中、页面随机代价等）必须靠配置参数调准。

## 一次操作里数据怎么变


### 从 `make_one_rel` 到候选集

`query_planner` 调 `make_one_rel(root, joinlist)`。它对基础关系执行 `set_base_rel_pathlists(root)`：遍历 `root->simple_rel_array`（按 rtable 下标，每个是基础关系），对每个调用 `set_rel_pathlist(root, rel, rti, rte, ORIGINAL)`。`set_rel_pathlist` 做分派（由 RTE 种类与 `rte->inh` 决定）：
- 普通表（`RTE_RELATION`，且不是继承或继承已展开）→ `set_plain_rel_pathlist`；
- 继承/分区父表（`rte->inh`）→ `set_append_rel_pathlist`（每个子关系已经建好模型、各自生成路径；父项是把子路径通过 Append/MergeAppend 组合起来，并按父约束翻译到子项）；
- 子查询（`RTE_SUBQUERY`）→ `set_subquery_pathlist`（先规划子查询得到子路径 → 加一个 `SubqueryScanPath`）；
- 函数（`RTE_FUNCTION`）→ `set_function_pathlist`；
- 外部表 → `set_foreign_pathlist`（后调用 FDW 的 `GetForeignPaths`）；
- VALUES / CTE 等类似。
分派完成后，`set_rel_pathlist` 检查 `set_rel_pathlist_hook`（若已注册）、对合适的路径建 partial（并行）路径、`set_cheapest(rel)`。

普通表的路径（`set_plain_rel_pathlist`）：
1. 先调 `create_tidscan_paths`；若检测到 `CURRENT OF`（`root->parse->hasTargetSRFs`？不，`root->glob->dependsOnRole`？实际上是 `hasRowSecurity`/`curScanStatus` 的 `CURRENT OF` 标记：`root->parse->rowMarks` 里的 `RTE` 标记了 `CURRENT OF`），只保留 TID 路径并返回（不允许其它读法）。
2. 添加顺序扫描路径（`create_seqscan_path`）。表很小或有并行时会有并行版本。
3. 枚举索引路径：`create_index_paths`。
4. 依赖采样（`TABLESAMPLE`）时加采样路径（`create_samplescan_path`）。
5. 加「并行」路径：对能并行的路径生成 partial 版本：`create_seqscan_path` 的 parallel 分支；索引路径则有 parallel index scan / index only 版本。所有这些被加入的是 `rel->partial_pathlist`。

### 索引路径生成 `create_index_paths` 的内部

它依次处理几类条件来源：`baserestrictinfo`（单表的限定条件）、`joinclauses`（可用于连接的条件 → 生成参数化路径，变成 rel 的「依赖外层参数」的路径）、等价类（提供有序性的需求）。对每个 `IndexOptInfo`：
- 先用 `predicate_implied_by` 检查 partial 索引（`indpred` 不为空）：若查询的条件不能证明蕴含谓词，跳过这个索引（因为索引里没有不满足谓词的行，用它会漏行）。
- 对每个可能匹配索引列的条件（`match_clause_to_index` / `match_clause_to_indexcol` 按操作符族匹配：条件的操作符是否是该列 opclass 的某个成员，且两侧能放在索引键上），构造 `IndexClause`；每个索引列可匹配「等值/范围」类条件。
- 把匹配的条件组成 `indexquals`（能由索引扫描直接检查的条件）与 `predicate`（其它过滤条件）。若一个条件都不能匹配 → 该索引不产生可用路径（除「有序扫全索引」这种为满足 ORDER BY 的特殊情形）。
- 由索引能否提供请求的排序（索引的键序与 `indexorderbys` 匹配，含正向/反向）决定 `indexorderbys`；它能省掉上层排序（或让 MergeJoin 可用）。
- 对每个组合构造 `IndexPath` 并 `add_path`。若索引是仅索引（查询需要的列都在索引里），再生成 `indexonly` 的版本。
- 位图路径：把每个可用索引的「位图索引扫描」路径收集到 `bitindexpaths`，再调 `create_bitmap_paths`（或 `build_bitmap_and/or_paths`）考虑组合：`BitmapOr`（条件之间的 OR）、`BitmapAnd`（多个索引的交集）、以及单个索引的位图扫描。组合的代价按每个子索引的代价加上「位图堆扫描」代价；`BitmapAnd` 有「索引数量上限」等保护避免组合爆炸。

### 参数化路径与 TID 路径

参数化路径（`required_outer` 非空的 `Path`）是为「关系在连接里作为内侧被反复调用」准备的：条件里有一些变量来自别的（外层）关系（例如 `t2.a = t1.a`，`t2` 在连接内侧、`t1.a` 是一个参数），这时 `t2` 上的索引可以按 `t2.a = $1` 来用 —— 生成的 `IndexPath` 的 `param_info` 记录了它依赖 `t1` 的这些变量。位图路径同样可以有参数化版本。TID 路径（`create_tidscan_paths`）：它从 `baserestrictinfo` 与「连接条件」里收集能确定 ctid 的条件（形如 `ctid = 常值`/`ctid IN (...)`/`ctid 的范围`）；若 `CURRENT OF`，则只留这条路径。参数化的 TID 路径让外层每行提供一个 ctid，直接读那一行。

### `add_path` 的剪枝

`add_path(newpath, ...)`：先看 `newpath` 的 `param_info`（它的 required_outer）。在 `rel->pathlist` 中与「相同的 required_outer」的已有路径比较：若新路径在总代价/启动代价（其一是按 `consider_startup`、`consider_param_startup` 决定要考虑的）都不比已有路径好，且行数不更少 → 丢弃；反过来若新路径支配了某些旧路径 → 删掉它们。路径的「路径键」（输出的顺序）也算一个维度：有不同排序的路径互不支配（因为不同排序可能被上层需要）。这样候选集保持为一个「对各个维度都是最优候选」的子集。最后 `set_cheapest(rel)` 从存活的候选里挑总代价与启动代价最低的，写进 `cheapest_total_path`/`cheapest_startup_path` 与 `cheapest_parameterized_paths`。

## 边界与常见误解


- 以为路径生成就选定了计划：不，它只把候选放进 pathlist；选择在最上层（或上层 RelOptInfo）进行，还要结合输出顺序、启动代价与并行。
- 以为顺序扫描总是会被禁用而只用索引：不 —— 顺序扫描是指数级的最便宜一条路径；索引虽然快定位，但索引的随机 I/O 与堆回表也有代价，表小或条件选择率低时顺序扫描更便宜。
- 以为 `create_index_paths` 会对所有索引都生成路径：不 —— partial 索引的谓词必须被查询条件蕴含；条件无法匹配索引键的索引不会产生路径（除非为了排序需求走「按索引序扫全表」）。
- 以为位图路径能把任意多个索引都用上：不 —— 组合是启发式的（有选择地组合），不是穷举所有子集。
- 以为索引路径只有「索引扫描」一种：还有仅索引扫描（当查询需要的列都在索引中）、并行索引扫描、参数化索引扫描、索引位图扫描。
- 以为 `CURRENT OF` 总是走普通路径：不 —— 它是必须用 TID 路径的特例，即使 TID 扫描被 GUC 关闭也只能用它（「执行器能力约束优先于用户偏好」）。
- 以为候选路径都是「最便宜的就够了」：不 —— 排序需求（pathkeys）让一些不是最便宜但有序的路径也有存在价值；启动代价也让开始得快的路径有存在价值。
- 以为并行路径直接放在 pathlist 里：不 —— 它们在 partial_pathlist 里，最后由 Gather/Gather Merge 汇总。
- 以为代价估算是路径生成决定的：代价由 `costsize.c` 的代价函数计算（每页/每行的代价模型）；路径生成只是调用并附带结果。
- 以为 `add_path` 只保留一条路径：它保留的是一组（在不同排序、不同参数集、不同启动/总量权衡下可能最优的）。

## 关键取舍


- **源码事实：**索引位图路径会延迟组合，限制条件位图组合为每个关系挑选有前景的组合；连接位图按不同参数化集合产生候选。**架构推论：**这减少索引数增加时组合爆炸；若穷举每个索引子集，可能更全面但规划成本迅速增长。
- **源码事实：**普通访问路径可被 GUC 掩码控制，但 `CURRENT OF` 即使禁用 TID scan 仍必须使用 TID 路径，且因此阻止添加其他路径；其它不支持/不匹配的条件则不创建对应候选。**架构推论：**执行器能力约束优先于用户对一般算法候选的偏好；如果只按开关忽略特殊路径，会生成无法正确执行的计划。

- **枚举所有可用访问方式**：可能找到非常便宜的计划；代价是索引/条件很多时枚举成本（以及候选数量）会上升，所以位图组合被限制为启发式。
- **路径保留多个维度**：不是只留最便宜的一条，而是保留各排序、各启动/总量权衡下的候选；代价是 `pathlist` 更大、连接搜索的组合更多（但剪枝控制了它）。
- **参数化路径**：让嵌套循环的内侧能按外层值用索引（这是很多查询的关键）；代价是路径要记录参数依赖，连接搜索要检查匹配。
- **`CURRENT OF` 强制 TID 路径**：保证语义正确；代价是这条特例绕过了通常的候选/开关机制。
- **位图路径的启发式组合**：用「若干有希望的索引」而非全部子集；代价是可能错过某些组合下的最优。
- **代价模型简化**：索引/页的代价公式是固定模型（`random_page_cost`、`seq_page_cost` 等）：代价是统计/参数与实际不符时选择不当；收益是代价估算便宜、可比较。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/optimizer/path/allpaths.c` | `set_rel_pathlist` | 按关系类型派发路径生成并运行扩展 hook |
| `src/backend/optimizer/path/allpaths.c` | `set_base_rel_pathlists` | 对基础关系逐一启动路径生成 |
| `src/backend/optimizer/path/indxpath.c` | `create_index_paths` | 匹配谓词与索引能力并建立索引/位图路径 |
| `src/backend/optimizer/path/tidpath.c` | `create_tidscan_paths` | 从 ctid/当前游标条件生成直接 TID 或范围路径 |

- `src/backend/optimizer/path/allpaths.c`：`set_base_rel_pathlists`、`set_rel_pathlist`、`set_plain_rel_pathlist`、`set_append_rel_pathlist`、`set_subquery_pathlist`、`set_function_pathlist`、`create_seqscan_path`。
- `src/backend/optimizer/path/indxpath.c`：`create_index_paths`、`build_index_paths`、`match_clause_to_index`、`create_bitmap_and_paths` / `create_bitmap_or_paths`。
- `src/backend/optimizer/path/tidpath.c`：`create_tidscan_paths`。
- `src/backend/optimizer/util/pathnode.c`：`add_path`、`add_partial_path`、`set_cheapest`。
- `src/backend/optimizer/path/costsize.c`：各类路径的代价函数（`cost_seqscan`、`cost_index`、`cost_bitmap_heap_scan` 等）。
- `src/include/nodes/pathnodes.h`：`Path`、`IndexPath`、`BitmapHeapPath`、`TidPath`、`ParamPathInfo`。

- `src/backend/optimizer/path/allpaths.c`：`set_base_rel_pathlists`、`set_rel_pathlist`、`set_plain_rel_pathlist`、`set_append_rel_pathlist`、`set_subquery_pathlist`、`set_function_pathlist`、`create_seqscan_path`。
- `src/backend/optimizer/path/indxpath.c`：`create_index_paths`、`build_index_paths`、`match_clause_to_index`、`create_bitmap_and_paths`、`create_bitmap_or_paths`。
- `src/backend/optimizer/path/tidpath.c`：`create_tidscan_paths`。
- `src/backend/optimizer/util/pathnode.c`：`add_path`、`add_partial_path`、`set_cheapest`。
- `src/backend/optimizer/path/costsize.c`：各类路径的代价函数（`cost_seqscan`、`cost_index`、`cost_bitmap_heap_scan` 等）。
- `src/include/nodes/pathnodes.h`：`Path`、`IndexPath`、`BitmapHeapPath`、`TidPath`、`ParamPathInfo`、`IndexClause`。

## 参考



- [PostgreSQL 文档：索引扫描与规划](https://www.postgresql.org/docs/current/indexes.html) —— 索引访问路径的用户可见基础
- [PostgreSQL 源码：indxpath.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/indxpath.c) —— 索引候选构造与筛选

- [PostgreSQL 源码：allpaths.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/allpaths.c)
- [PostgreSQL 源码：indxpath.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/indxpath.c)
- [PostgreSQL 源码：tidpath.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/tidpath.c)
- [PostgreSQL 文档：使用 EXPLAIN](https://www.postgresql.org/docs/current/using-explain.html)

- [PostgreSQL 源码：allpaths.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/allpaths.c)
- [PostgreSQL 源码：indxpath.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/indxpath.c)
- [PostgreSQL 源码：tidpath.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/tidpath.c)
- [PostgreSQL 文档：使用 EXPLAIN](https://www.postgresql.org/docs/current/using-explain.html)

## 与主核 / AI 的关系


可把扫描路径看作主核查询引擎选择物理访问方法的概念参照；并行与索引能力需按主核代码核对。暂无直接 AI 对应。

路径生成是「候选空间枚举 + 剪枝」在数据库里的具体样子：先为每个关系生成所有可行的「读法」，再用一个偏序（路径 A 是否在所有方面不差于路径 B）剪掉被支配的候选，最后把剩下的交给上层组合。它对检索系统同样有启发：一个查询可以有多种检索路径（全文、向量、标量过滤、位图交并），每条有各自的代价与输出特性（是否已排序、是否可按参数化），系统要能为它们生成候选、估算代价、并在需要时组合使用。

