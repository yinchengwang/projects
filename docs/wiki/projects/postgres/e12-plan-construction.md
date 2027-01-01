---
project: postgres
feature: plan-construction
page_type: feature
schema_version: 2
refs:
  - path: src/backend/optimizer/plan/createplan.c
    symbols: [create_plan, create_scan_plan, create_join_plan]
---

# Plan 树构造

<figure class="wiki-viz" data-viz="postgres-e12-plan-construction" data-kind="flow-chart" data-title="Plan 树构造：从 Path 到执行节点"></figure>

## 一句话职责


Plan 构造把已选定的 Path 树落实为 executor 可识别的 Plan 节点，装配其子计划、输出列、过滤条件和节点专属参数。

计划树构造把选定的 `Path` 树翻译成执行器认识的 `Plan` 树：`create_plan` 经 `create_plan_recurse` 按 `pathtype` 分派，`create_scan_plan` 整理扫描的目标列（物理/索引/path tlist）与 quals（含参数化与伪常量 gating）并构造 SeqScan/IndexScan/BitmapHeapScan/TidScan 等，`create_indexscan_plan` 区分 indexqual 与 qpqual 并保留 lossy 条件的重检，`create_join_plan` 分派嵌套循环/合并/哈希并把条件分为连接与后过滤（按外连接语义），上层节点各由 Sort/Agg/WindowAgg/Unique/Limit/Append/Gather 的 builder 构造；得到的树还要经 setrefs/finalize 定型。

## 先讲个场景


到了规划的最后一个大阶段：计划树构造。前面已经选出了一条「最优路径」，这条路径是一棵由 `Path` 节点组成的树 —— 每个节点描述了一种访问方式（顺序扫描、索引扫描、哈希连接……）以及它的代价、输出行数、所需参数等。但是执行器不认识 `Path`：执行器只认识 `Plan` 节点树（`SeqScan`、`IndexScan`、`NestLoop`、`HashJoin`、`Sort`、`Agg`……）。`create_plan(root, best_path)` 的工作就是把前者翻译成后者。
这个翻译不是「按名字对应」那么简单，每个 Plan 节点由它自己的 builder 构造，需要填充很多细节：
- **目标列**（`targetlist`）：这个节点输出哪些列/表达式？扫描节点可以直接输出物理表的列（这种「物理 tlist」能让它不做额外投影），也可以输出索引里的列（仅索引扫描）、或者路径的目标表达式。
- **过滤条件**（`qual`）：扫描节点上的堆过滤条件（`qpqual`）、连接节点上的连接条件（`joinqual`）与连接后过滤（`otherclauses`）、索引条件（`indexqual`）等 —— 它们的选择与区分直接影响正确性（尤其外连接的空值扩展语义）。
- **算法的专有参数**：合并连接的排序列与操作符、哈希连接的哈希条件和哈希函数、嵌套循环的参数（参数化内侧的参数列表）、排序节点的排序键、聚合节点的策略（哈希/排序/普通）、Limit 节点的 offset/count/with ties 等。
- **子节点**：递归地先构造子路径的 Plan，然后挂上（`lefttree`/`righttree`、`subplan` 等）。
另外，`create_plan` 产出的东西还不是最终可用的：里面的变量（`Var`）还引用着规划阶段的 rangetable 编号、参数还没有最终编号，需要后面 `set_plan_references` 一类步骤（下一节 e13）做「引用修整」。
这一页讲 `create_plan` 与它的分派：扫描节点（`create_scan_plan`）、索引节点（`create_indexscan_plan` 的 qual 分工）、连接节点（`create_join_plan`）、上层节点（排序/聚合/窗口/Limit/Append/Gather）的 builder，以及「目标列与条件如何塑形」。

## 数据结构长什么样



### Plan 节点树与 Path 树的对应

`Plan` 是全部计划节点的公共头：`type`（节点类型，如 `T_SeqScan`）、`startup_cost`/`total_cost`、`plan_rows`/`plan_width`、`parallel_aware`、`parallel_safe`、`plan_node_id`（EXPLAIN 用的编号）、`targetlist`（输出的列，List of TargetEntry）、`qual`（不满足时丢弃行的过滤条件）、`lefttree`/`righttree`（子计划）、`initPlan`（初始化的子计划）、`extParam`/`allParam`（参数依赖，稍后由 setrefs 计算）。具体节点在其上加字段：`Scan` 有 `scanrelid`、`planrel`；`IndexScan` 有 `indexid`、`indexqual`、`indexqualorig`、`indexorderby`、`indexorderbyorig`、`indexorderbyops`、`indexorderbynulls`、`qpqual`、`indexids`（多索引？）、`indexstrategy`；`BitmapHeapScan` 有 `bitmapqualorig`（原条件）、`bitmapqual`（位图树）；`SeqScan` 有 `operation`（顺序/并行）…；`NestLoop` 有 `join.joinqual`/`join.quals`、`nestParams`；`MergeJoin` 有 `mergeclauses`、`mergefamilies`/`mergecollations`/`mergestrategies`/`mergenullsfirst`、`mergeSkip`；`HashJoin` 有 `hashclauses`、`hashoperators`、`hashcollations`、`hashkeys`；`Sort` 有 `numCols`、`sortColIdx`、`sortOperators`、`sortCollations`、`sortNullsFirst`、`presortedCols`（增量排序）；`Agg` 有 `aggstrategy`、`grpColIdx`、`grpOperators`、`aggvals` 等；`Limit` 有 `limitOffset`/`limitCount`、`limitOption`（WITH TIES）、`uniqColIdx`…；`Gather` 有 `num_workers`；`Append` 有 `appendplans`、`part_prune_index` 等。这些子类结构定义在 `plannodes.h` 里。

### 构造用到的「环境对象」

`create_plan` 有一个 `CreatePlanContext` 之类的递归工作状态（`root`、当前 `curOuterRels` 等）。「哪些外层关系当前可用」用 `curOuterRels`（一个 `Bitmapset`）表达：在处理嵌套循环的参数化内侧时，外侧已经提供了哪些关系 —— 可用来决定「这个变量可以转成参数」。`root->glob->paramExecTypes` 记录新分配的 `PARAM_EXEC` 参数的类型；`root->glob->lastPHId` 等用于占位符/子计划编号。`PlannedStmt` 最终把 `planTree`、`rtable`、`subplans`、`params`（类型数组）、`numParams`、`planId` 等一起打包。

### 目标列与过滤条件在节点上的位置

一个 Plan 节点同时干两件事：**产出列**与**筛行**。`targetlist` 是它产出的列（`TargetEntry` 列表）；`qual` 是它筛行的条件（不满足就丢弃）。不同的节点的「过滤」分散在不同字段里：扫描节点用 `plan.qual`（对堆元组再检查的过滤，即 `qpqual`）与索引自己的 `indexqual`（索引页里检查）；连接节点用 `join.joinqual`（连接条件本身）与 `join.quals`（连接之后对该结果行再检查的过滤，即 `otherclauses`）。`scanrelid`（扫描）指向 `rtable` 里被扫描的关系下标；`planrel` 则指向该关系的 `RangeTblEntry`。这些字段在 `set_plan_references` 之前仍用「规划阶段的编号」（rangetable 下标）—— 这就是为什么说 `create_plan` 的输出「未定型」。

### 表达式里的 Var 与 Param

`create_plan` 期间还在用规划阶段的 `Var`：`varno` 是 rangetable 里关系的位置，`varattno` 是该关系的列号。对扫描节点，`Var` 可能被「特化」成 `INDEX_VAR`（引用索引的输出列，仅索引扫描/索引条件用）或 `INNER_VAR`/`OUTER_VAR`（连接节点引用左右子树输出的列，由 `set_plan_references` 设置）。`Param`（`PARAM_EXEC`）表示运行期才有的值：来自外层的相关变量（在参数化嵌套循环内侧）、来自子计划（InitPlan）、来自执行器的 PREPARE 参数等；它们的 `paramid` 在 `finalize_plan` 里定，类型在 `root->glob->paramExecTypes`。

### 计划节点之间的三种「连接关系」

`Plan.lefttree` 与 `Plan.righttree` 是二元子节点（扫描没有子节点；一元节点如 Sort/Agg 只用 lefttree；连接节点两个都用）。`Plan.initPlan` 是一个「初始化子计划」列表：这些子计划只需执行一次（结果变成参数），在整棵计划开始前算好；`Plan.extParam`/`allParam` 记录这个节点（及其子树）需要的执行器参数。`SubPlan` 是另一类：它出现在表达式里（作为 Param 的 subplan 引用），是「按需／每行」执行的子计划，经 `PARAM_EXEC` 把结果带入外层表达式。这种区分（InitPlan 一次 vs SubPlan 每次）在 `create_plan` 之前（`SS_process_sublinks`/`make_subplan`）就已决定，本阶段只负责把它们组织进最终的树。

### `PlannedStmt` 的组成

最终的 `PlannedStmt` 把 `planTree`（顶层 Plan）、`rtable`（被引用的 RangeTblEntry 列表）、`subplans`（整棵计划用到的子计划，按 subplan 编号索引）、`paramExecTypes`（PARAM_EXEC 参数的类型数组）、`numParams`、`commandType`、`queryId`、`utilityStmt`、`planId`/`planNodeId` 等打包。在定型（setrefs）之前，`planTree` 里各节点的 `targetlist`/`qual` 还可能携带指向「原始 rangetable」的 Var；`set_plan_references` 遍历整棵树，按每个扫描节点实际输出的列把 Var 重写成「第几个列」的形式，并据此填充 `extParam`/`allParam`。这一步也决定哪些表达式是「每次执行时重算」与「只算一次」（参数）。“`create_plan` 的产物是带未定型引用的计划”这一句正是指这个阶段。

## 机制是什么



Path 描述规划器候选的执行形态与属性，Plan 则是将交给执行器消费的节点树；构造过程按 `pathtype` 分派到扫描、连接、排序、聚合、Append、Limit 等具体 builder。Path 树每个节点决定相应 Plan 节点类型，目标列表与 quals 依据路径目标、关系属性和节点是否自行投影而整理，计划节点同时复制成本/行数等 explain 信息。

本页只负责 Path→Plan 转换和节点塑形，不选择或支配 Path（e08）、不计算成本/基数（e09），也不做最终 Var/Param 执行引用定型（e13 的 setrefs pass）。本阶段 Plan 中的 Var 仍可能沿用 parser rangetable 编号；之后由 `set_plan_references` 重写，不能把 create_plan 的输出误称为完全就绪的 executor reference 结构。

可以把它看成「从**声明式候选**到**可执行指令**的代码生成」：Path 说的是「用这个索引、按这个方向、输出这个顺序」，Plan 则说「这个节点是什么类型、目标列是什么、过滤条件是什么、子节点是谁」。翻译的关键不是选择（选择已定），而是**把语义细节落到位**：哪些条件是连接条件、哪些要回表再查、哪些输出列可以直接从物理元组取、参数如何传入内侧、空值扩展如何保留。

可以把它看成「从**声明式候选**到**可执行指令**的代码生成」：Path 说的是「用这个索引、按这个方向、输出这个顺序」，Plan 则说「这个节点是什么类型、目标列是什么、过滤条件是什么、子节点是谁」。翻译的关键不是选择（选择已定），而是**把语义细节落到位**：哪些条件是连接条件、哪些要回表再查、哪些输出列可以直接从物理元组取、参数如何传入内侧、空值扩展如何保留。

`create_plan` 的一个隐含职责是**保证计划可被正确执行**：它把路径里表达的访问方式、过滤与顺序选型逐项落实，并保证语义细节（哪些条件在连接处处理、哪些在连接后、外连接空值侧如何、参数化如何传）。它的输出随后还能被检查（`set_plan_references` 以及执行前的准备），并且 EXPLAIN 所展示的就是这棵树（经过定型后）。

## 怎么实现的



1. `create_plan` 初始化递归工作状态，调用 `create_plan_recurse` 按 `best_path->pathtype` 分派。扫描类交 `create_scan_plan`，JoinPath 交 `create_join_plan`，其他上层 Path 调专用 builder；未识别节点类型报错。
2. `create_scan_plan` 从 `baserestrictinfo` 或 index path 的 `indrestrictinfo` 取过滤条件；参数化扫描并入 `ppi_clauses`。伪常量作为 gating qual 时可在扫描节点上方插入 Result；根据 CP flags 和 scan 能力决定使用物理 tuple tlist、index tlist 或 path target list。
3. 按实际 Path 类型建立 SeqScan/IndexScan/BitmapHeapScan/TidScan 等节点。构造 index scan 时把 IndexClause 表达式准备成 index Var 引用，移除已由 index 保证的重复/蕴含条件，保留特殊或 lossy 情形需要 executor recheck 的 qpqual，并在内连接参数化场景将外侧变量替换为 NestLoop Param。
4. `create_join_plan` 根据 NestPath、MergePath、HashPath 选择相应 join builder，递归构造 inner/outer 子树，按外连接语义分离 join clause 与其他过滤条件；对于 nestloop inner path 先处理参数化并记录 `curOuterRels`，使子表达式能转换为正确的运行期参数。
5. 上层节点 builder 可插入 Sort/IncrementalSort 或 Group/Unique/Agg，并把 Path 的 pathkeys 转换为排序列/操作符；Limit builder携带 offset/count 及 WITH TIES 比较列。Projection、Gather、Materialize 等是否引入额外节点取决于路径所需投影/并行/游标语义。
6. 完成当前 query level 顶层后附加 initPlans、装饰输出列并清理临时参数状态。后续规划调用方依次执行 `SS_finalize_plan` 与 `set_plan_references`；后两者不是 Plan 节点类型选择的一部分。

实现的组织形式是「按节点类型一个 builder」：`create_plan_recurse` 的 switch 把每种 `pathtype` 映射到对应函数，函数再递归转换子路径、填字段、调用 `make_*` 构造节点。这些 `make_*` 函数（在 `createplan.c` 里）大多只是分配节点、设几个字段、设代价/行数，真正的「决定」由 Path 带来。

还有一个贯穿的细节是「条件的分流」：一条查询条件可能最终出现在不同位置（扫描的 `qpqual`、索引的 `indexqual`、连接的 `joinqual`、连接之上的 `otherclauses`、乃至一个 `Result` 的 gating qual）。`create_plan` 里很多代码都在做这个分流 —— 它的依据是条件的「可移动性/安全性」（是否已由索引保证、是否来自外连接的空值扩充、是否是伪常量）。

实现的组织形式是「按节点类型一个 builder」：`create_plan_recurse` 的 switch 把每种 `pathtype` 映射到对应函数，函数再递归转换子路径、填字段、调用 `make_*` 构造节点。这些 `make_*` 函数（在 `createplan.c` 里）大多只是分配节点、设几个字段、设代价/行数，真正的「决定」由 Path 带来。

还有一个贯穿的细节是「条件的分流」：一条查询条件可能最终出现在不同位置（扫描的 `qpqual`、索引的 `indexqual`、连接的 `joinqual`、连接之上的 `otherclauses`、乃至一个 `Result` 的 gating qual）。`create_plan` 里很多代码都在做这个分流 —— 它的依据是条件的「可移动性/安全性」（是否已由索引保证、是否来自外连接的空值扩充、是否是伪常量）。

实现上有一个常见的模式是：builder 先把所有需要的字段算成局部变量（目标列、qual、子计划），再调用 `make_*` 函数分配节点并执行赋值。`make_*` 函数很多也很机械（`make_seqscan`、`make_indexscan`、`make_nestloop`……）。同时它们都会把 `Path` 的 `startup_cost`/`total_cost`/`rows`/`width` 复制到 `Plan`（供 `EXPLAIN` 显示与上层节点预算），并给每个节点分配 `plan_node_id`。

## 一次操作里数据怎么变


### 扫描：`create_scan_plan` 做了什么

输入是一个扫描类的 Path（`SeqPath`、`IndexPath`、`BitmapHeapPath`、`TidPath`、`SubqueryScanPath`、`FunctionScanPath`……）。它：
1. 决定「扫描节点本身要输出哪些目标列」：若 `root->glob->...`/flags 允许使用「物理 tuple 布局」并且 `rel` 的列都能直接从堆元组取，就用物理 tlist（实现里叫 `build_physical_tlist`；遇到 dropped 列之类无法直接取时返回 NIL 回退）；对 IndexOnlyScan 用 `build_index_tlist`（从 IndexOptInfo 的 indextlist 建）；否则用 `path->pathtarget->exprs` 的 `build_path_tlist`。
2. 收集过滤条件：`rel->baserestrictinfo`（或对索引路径用 `indexpath->indrestrictinfo`）中去掉「已被参数化条件/索引条件保证」的条件；对参数化扫描再加上 `param_info->ppi_clauses`。若 qual 列表里有「伪常量」（如 `false`、`true` 或 `x = x`/`x <> x` 之类常量不可变的），处理成 `gating qual`：必要时在扫描上方加一个 `Result` 节点来短路。
3. 生成通用的 `Scan` 字段（`scanrelid` 设为 `relid`，`plan.qual` 设为上面收集的 quals，`plan.targetlist` 设为上面决定的目标列，`planqual` 记录原始限定）。
4. 按 Path 的具体类型构造对应节点：`make_seqscan`、`make_indexscan`、`make_indexonlyscan`、`make_bitmap_heapscan`、`make_tidscan`、`make_subqueryscan`……并在这些函数里设置专有字段（例如 indexscan 的 `indexid`、扫描方向 `indexorderdir`、`indexqual`/`indexqualorig`，以及堆过滤的 `qpqual`）。

对 `IndexScan`/`IndexOnlyScan`：`indexqual` 是「在索引里检查的条件」（`IndexClause` 里的索引条件表达式，用索引列的 Var 表示），`indexqualorig` 是原始形式（执行器 recheck 时用）；从 `indrestrictinfo` 中去掉已经被索引条件「蕴含」的条件（用 `predicate_implied_by` 或等价类上的 `ec_*` 判断）作为 qpqual，但**保留**那些 lossy 的（`indexclause->indexquals` 需要执行器重检的），否则会多返回行。对 `BitmapHeapScan`：`create_bitmap_subplan` 把 `BitmapIndexPath` 的位图条件变成 `BitmapIndexScan` 节点（位图树），堆扫描节点上用 `bitmapqualorig`（原始条件）在堆上再检查（lossy 情形）。

### 连接：`create_join_plan`

`create_join_plan(root, best_path)`：按 `best_path->pathtype`：`T_NestLoop` → `create_nestloop_plan`；`T_MergeJoin` → `create_mergejoin_plan`；`T_HashJoin` → `create_hashjoin_plan`。每个函数：
1. 递归调 `create_plan` 转换 `outer_path` 与 `inner_path`（得到 `outer_plan`、`inner_plan`）；对嵌套循环的 inner，可能会先调 `create_plan` 转换前检查 `curOuterRels`（加入 outer 的关系，供参数替换用）。
2. 把 `joinrestrictinfo`（连接条件）分成 `joinclauses`（真的由这个连接执行的条件）与 `otherclauses`（当前不能放进连接、放在其他过滤中的）。对外连接：来自 ON 的条件是 join 条件；被下推到连接之上的 WHERE 条件不能当连接条件（因为空值扩充后的行也要判断）。这一区分由 `get_joinquals` / `classify_join_clauses` 按 `is_pushed_down`/`outerjoin_delayed` 等标志做。
3. 按算法设置专有字段：merge 的 `mergeclauses`（等值连接条件，从 `path->mergeclause_list`）与操作符/排序族；hash 的 `hashclauses`（可从 joinclauses 里挑可哈希的等值）与 `hashoperators`；nestloop 的 `nestParams`（参数化条件）。
4. 建好节点（`make_nestloop`、`make_mergejoin`、`make_hashjoin`）并设置 `join.jointype`、`join.quals` 与 `join.joinqual`。
5. 对嵌套循环的参数化内侧：在转换内侧子树之前，把当前外层提供的关系计入 `curOuterRels`；转换时，内侧里的外层变量会被换成 `Param`（在 `replace_nestloop_params` 里），并记录进 `nestParams`。

### 上层节点与包装

对于排序/聚合/窗口/去重/Limit/Append/Gather 等 Path，各自有 builder 函数：`create_sort_plan` 用 `path->pathkeys` 生成 `sortColIdx` 等；`create_agg_plan` 设定分组策略与聚合参数；`create_unique_plan` 设去重键；`create_windowagg_plan` 设窗口相关；`create_limit_plan` 设 limit offset/count 与 WITH TIES 的比较列；`create_append_plan` 递归建子计划；`create_gather_plan` 设 worker 数；`create_materialize_plan`/`create_memoize_plan` 为内侧的重复扫描缓存。`create_projection_plan`（`make_result`/`project`）用于改变目标列表的表达式计算。有的路径需要先在子节点上插入 `Sort`、`Gather` 等，具体由 builder 判断（例如 `create_mergejoin_plan` 若一侧路径未排序，需要先将一个 Sort 节点放在下面 —— 但 Path 阶段已经生成了带 Sort 子路径的 MergePath，所以这里是对应转换）。

### 收尾

`create_plan` 返回的是「当前 query level 的顶层 Plan」（可能是 `ModifyTable`、`Sort`、`Agg` 等）。调用者（`standard_planner`）随后：`finalize_plan` 处理整棵树（把参数依赖、子计划、initPlan 编号），`set_plan_references` 重写所有 `Var` 的 `varno`/`varattno`（让它们对应执行器的「列号」而不是 rangetable 索引）并把 `Param` 分配好 `paramid`；然后组装 `PlannedStmt`。`create_plan` 里的还有一些「按需」的插入：例如在 `ModifyTable` 之前加 `Result`、在某个节点上记 `parallel_safe` 等。

## 边界与常见误解


- 以为 `create_plan` 会「选」计划：不。它拿的是已经选定的 `best_path`；比较、选择在路径阶段完成，代价计算也在那时。
- 以为 `create_plan` 的输出就是最终可执行计划：还不完全是 —— Var/Param 的引用还需 `set_plan_references`/`finalize_plan` 改写定型（e13）。在此之前它们仍指规划阶段的 rangetable。
- 以为扫描节点的目标列总是「物理表的列」：不，可以是物理 tlist、索引 tlist 或 path target（表达式），取决于路径与查询需要的输出。
- 以为可以直接把「看着重复」的 qual 删掉：不。只有证明被索引条件蕴含的才能删；lossy 的索引/位图条件必须保留原条件，执行器要重检（会多返回行）。
- 以为外连接的条件可以随意归类：不。ON 的条件与 WHERE 下推的条件在语义上不同（后者要在空值扩充后判断），外连接时归错会改变空值扩展的行为，结果错误。
- 以为嵌套循环的参数化内侧不需要专门处理：不。内侧对外层列的引用要被替换成 Param、并记进 `nestParams`；这需要转换时跟踪 `curOuterRels`。
- 以为一个 Path 节点唯一对应一种 Plan 节点：大体是一一对应的（每种 Path 有 builder），但一个 Path 可能被包装（如投影需要时加 Result；并行子路径加 Gather），最终树里节点数可以比 Path 多。
- 以为 `create_join_plan` 会对所有连接类型一视同仁：不。SEMI/ANTI 的 join 类型、外连接的空值扩展、`hashjoin` 只对可哈希的等值条件、`mergejoin` 需要排序条件，各类都有自己的约束。
- 以为 `create_plan` 会访问表数据：不。它只读 Path/RelOptInfo/表达式树这些规划数据结构，不读数据页。

## 关键取舍


- **源码事实：**Plan 节点按 path type 专用 builder 分派，复用 Path 已确定的连接算法和输出属性；代价是每类节点 builder 必须保持与对应 Path 结构同步。若延迟到执行器再解释任意 Path，会令执行器依赖规划期对象和 optimizer 私有细节。
- **源码事实：**scan target list 在执行器可使用物理列布局时优先构造物理 tlist，以便扫描节点避免额外投影；索引仅扫描使用 index tlist，普通关系若含 dropped column 等情况则回退到 path tlist。强行统一采用逻辑目标列表可能失去扫描投影优化，始终用物理 tlist又无法表达复杂表达式/列布局缺口。
- **源码事实：**IndexScan 的 qpqual 去掉已由索引条件证明的限制，但 lossy index clause 必须保留原条件重检；谓词蕴含检查仅针对 immutable 条件。若一概删去“像是重复”的 qual，lossy bitmap/index 可能产生 false positives 而输出错误行。
- **源码事实：**`create_plan` 明确保留 planner 格式 Var，引用编号之后集中修正；把两阶段合并会让 build 时子计划输出 tlist 尚未完全确定的处理更复杂，并打破 setrefs 最终化约定。

- **按 Path 类型分派的 builder**：与 Path 类型对应简单直接；代价是每类节点都要改 builder 与 Path 结构同步。
- **物理 tlist 优先**：省去投影操作；代价是遇到 dropped 列等无法直取时要回退到 path tlist（代码更复杂）。
- **删除被索引蕴含的 quals**：减少回表 CPU；代价是要严格判断（不能删 lossy 的），依赖 immutable 的条件。
- **外连接条件分离为 joinclauses / otherclauses**：保证空值扩展语义正确；代价是条件分类要按 `is_pushed_down`/`outerjoin_delayed` 等标志仔细处理。
- **参数化内侧用 Param 替换引用**：把「外层列」变成运行期参数，支撑索引式嵌套循环；代价是转换时要跟踪 `curOuterRels` 并正确记录 `nestParams`。
- **两段式：构造后再定型（setrefs）**：让构造阶段可以继续用规划阶段的表达式（Var 的 rangetable 编号），收尾统一改写；代价是必须保证所有引用场景都能被定型步骤覆盖。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/optimizer/plan/createplan.c` | `create_plan` | 以获选顶层 Path 启动递归 Plan 树生成并完成该层收尾 |
| `src/backend/optimizer/plan/createplan.c` | `create_scan_plan` | 组合扫描目标列表、限制条件、参数化 quals 与扫描节点 builder |
| `src/backend/optimizer/plan/createplan.c` | `create_join_plan` | 将 JoinPath 分派成实际 join Plan 并附加一次性 gating 条件 |

- `src/backend/optimizer/plan/createplan.c`：`create_plan`、`create_plan_recurse`、`create_scan_plan`、`create_indexscan_plan`、`create_indexonlyscan_plan`、`create_bitmap_heap_scan_plan`、`create_tidscan_plan`、`create_join_plan`、`create_nestloop_plan`、`create_mergejoin_plan`、`create_hashjoin_plan`、`create_sort_plan`、`create_agg_plan`、`create_windowagg_plan`、`create_unique_plan`、`create_limit_plan`、`create_append_plan`、`create_gather_plan`、`create_gather_merge_plan`。
- `src/backend/optimizer/plan/setrefs.c`：`set_plan_references`。
- `src/backend/optimizer/plan/planmain.c`：`query_planner`（之前阶段的入口）。
- `src/include/nodes/plannodes.h`：`Plan`、`Scan`、`IndexScan`、`Join` 等节点结构；`src/include/nodes/pathnodes.h`：各类 `Path`。

- `src/backend/optimizer/plan/createplan.c`：`create_plan`、`create_plan_recurse`、`create_scan_plan`、`create_indexscan_plan`、`create_indexonlyscan_plan`、`create_bitmap_heap_scan_plan`、`create_tidscan_plan`、`create_join_plan`、`create_nestloop_plan`、`create_mergejoin_plan`、`create_hashjoin_plan`、`create_sort_plan`、`create_agg_plan`、`create_windowagg_plan`、`create_unique_plan`、`create_limit_plan`、`create_append_plan`、`create_gather_plan`、`create_gather_merge_plan`。
- `src/backend/optimizer/plan/setrefs.c`：`set_plan_references`。
- `src/backend/optimizer/plan/planmain.c`：`query_planner`（前一阶段的入口）。
- `src/include/nodes/plannodes.h`：`Plan`、`Scan`、`IndexScan`、`Join` 等节点结构；`src/include/nodes/pathnodes.h`：各类 `Path`。

## 与主核 / AI 的关系


暂无直接对应。Path 到 executor 节点树的分层可以作为优化器接口设计参照，但主核自己的算子节点与表达式引用规则必须由其执行层源码确认。

计划树构造是典型的「把中间表示翻译成执行指令」的过程：输入是带代价与属性的声明式候选（Path），输出是带具体字段与子节点的执行树（Plan），而且还要再经过一次「引用定型」才能用。它对其他系统（例如把检索/数据流计划翻译成执行引擎的 DAG、把查询意图翻译成工具调用序列）是很好的参照：**语义细节（过滤条件放哪儿、参数如何传、空值如何扩展）必须在生成阶段落定，而最后的引用/编号可以留到收尾统一处理**。

## 参考


- [PostgreSQL 文档：查询规划器](https://www.postgresql.org/docs/current/planner-optimizer.html) —— 说明规划器产出供执行器使用的计划。
- [PostgreSQL 官方源码：createplan.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/createplan.c) —— 支撑 Path 节点分派、扫描/连接 builder 与 tlist/qual 塑形。
- [PostgreSQL 官方源码：pathnodes.h](https://github.com/postgres/postgres/blob/master/src/include/nodes/pathnodes.h) —— 支撑 Path/RelOptInfo 数据结构边界。

- [PostgreSQL 源码：createplan.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/createplan.c)
- [PostgreSQL 源码：setrefs.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/setrefs.c)
- [PostgreSQL 源码：plannodes.h](https://github.com/postgres/postgres/blob/master/src/include/nodes/plannodes.h)
- [PostgreSQL 文档：使用 EXPLAIN](https://www.postgresql.org/docs/current/using-explain.html)

