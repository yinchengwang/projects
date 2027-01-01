---
project: postgres
feature: plan-reference-fixing
page_type: feature
schema_version: 2
refs:
  - path: src/backend/optimizer/plan/setrefs.c
    symbols: [set_plan_references, fix_scan_expr]
  - path: src/backend/optimizer/plan/subselect.c
    symbols: [SS_finalize_plan]
---

# Plan 引用修整

<figure class="wiki-viz" data-viz="postgres-e13-plan-reference-fixing" data-kind="flow-chart" data-title="Plan 引用修整：setrefs、参数作用域与计划定型"></figure>

## 一句话职责


引用修整把 planner 格式的 Var、Param 和子计划依赖改写为执行器能按 rangetable、子计划输出列及运行期参数槽解释的引用，并校验参数依赖闭包。

`set_plan_references` 是整个规划的最后一道「引用定型」pass：它把 `create_plan` 产出的、仍带规划期 rangetable 编号的 Plan 树展平成一棵执行期 range table（按层累积 `rtoffset` 平移 Var 的 varno），用 `fix_scan_expr`、`fix_join_expr`、`fix_upper_expr` 把表达式引用改成扫描列/INDEX_VAR/OUTER_VAR/INNER_VAR/子树输出列号（resno），落地 `PlaceHolderVar`、`AlternativeSubPlan` 与聚合引用，删除不再需要的 SubqueryScan/Append 节点，收集依赖对象与节点编号；`SS_finalize_plan` 先递归算每个节点的 `allParam`/`extParam` 并校验 `PARAM_EXEC` 的作用域（先子计划再主计划）。

## 先讲个场景


`create_plan` 把选定的 `Path` 树翻译成了 `Plan` 树。但这样构造出来的树还不能直接交给执行器：它用的是规划阶段的表达式引用方式。
在设计划阶段，表达式里的 `Var`（对某个关系某个列的引用）里 `varno` 是「这个关系在（当前 Query 层的）range table 里的下标」；一个嵌套查询有多个 Query 层，各自有一套 range table，下标都从 1 开始，同一个 `Var` 的编号在不同层里指不同的东西。而执行器只能看到**一棵平铺的 range table**（`PlannedStmt.rtable`），因此所有 `Var` 的编号都要按各层在全局表里的偏移（`rtoffset`）平移。
更麻烦的是引用的目标是「子计划输出的第几列」：
- 一个连接节点的表达式里，若引用了左子树产物中的某列，它必须变成 `OUTER_VAR` + 该列在左子树输出（targetlist）中的位置；引用右子树则用 `INNER_VAR`。
- 上层节点（排序、聚合）的表达式引用它的子节点输出的列，也要换成「resno」（该列在子节点 targetlist 中的位置）；如果下层已经有这个表达式的输出项，就直接引用它（复用，不重算）；没有则可能保留表达式让它自己算，或者报错。
- 索引扫描的索引条件引用的是索引元组的列（`INDEX_VAR`）。
- 规划里引入的「抽象」结构要「落地」：`PlaceHolderVar` 在它该计算的层展开为它的表达式；`AlternativeSubPlan` 要按估计选出一个具体的子计划；聚合引用要换成聚合输出列。
还有参数（`PARAM_EXEC`）。哪些参数在哪个作用域里可用？这个不归 `setrefs` 管，而由 **`SS_finalize_plan`** 先算：它遍历计划树（包括子计划）算出每个节点的 `allParam`（它和子树用到的所有参数）与 `extParam`（由外层提供的那些），并检查参数是否都在作用域内。
所以收尾有先后：先 `SS_finalize_plan`（先子计划、再主计划）算参数依赖，再 `set_plan_references` 做引用定型，最后组装 `PlannedStmt`。这一页讲引用修整：`set_plan_references` 的流程、`fix_scan_expr`/`fix_join_expr`/`fix_upper_expr` 对三种节点的处理、`SS_finalize_plan` 与 `allParam`/`extParam`、以及 PHV/AlternativeSubPlan/依赖与节点编号的落地。

## 数据结构长什么样


### 表达式的引用：`Var`、`Param` 与特殊 varno

`Var` 的字段：`varno`（关系在 range table 里的下标，或特殊值）、`varattno`（该关系中的列号）、`vartype`/`vartypmod`/`varcollid`、`varlevelsup`（引用的是第几层外层的 range table —— 相关变量）。特殊 varno 常量：`INDEX_VAR`（引用索引元组的列）、`OUTER_VAR`（连接节点的左子树输出）、`INNER_VAR`（右子树输出）、`ROWID_VAR` 等（定义在 `primnodes.h` / `access/attnum.h`）。`Param` 的 `paramkind`（`PARAM_EXTERN` 来自 PREPARE、`PARAM_EXEC` 内部参数、`PARAM_SUBLINK`、`PARAM_MULTIEXPR`）、`paramid`、`paramtype`。执行器在求值表达式时，就是按这些编号从「返回元组」/参数数组里取值的。

### 「子树输出」的索引：`TargetEntry` 与 resno

每个 `Plan` 的 `targetlist` 是一个 `TargetEntry` 链表，`resno` 从 1 开始。`fix_join_expr`/`fix_upper_expr` 需要把表达式里的 `Var` 匹配到下层输出的某一列：它建一个「`tlist` 的索引」（按变量或表达式到 `TargetEntry` 的映射，`build_tlist_index`/`tlist_member`）来查。若找到（对应的表达式在下层输出里），改用对下层输出列的引用（`fix_upper_expr` 的 `set_upper_references` 会把目标列的表达式替换成 `Var` 指向下层输出）。对 `PlaceHolderVar` 也有专门的目标列索引（`phv` 到输出的映射）。

### 参数集合：`allParam` 与 `extParam`

`Plan.allParam` 与 `Plan.extParam` 是两个 `Bitmapset`（参数号集合）。`allParam` 是这个节点及其子树（表达式、子节点、子计划）用到的全部 `PARAM_EXEC`；`extParam` 是其中「不在本节点/子树的范围内定义」、必须由更外层提供的参数。`SS_finalize_plan` 维护当前的参数作用域（`valid_params`，一个 Bitmapset），在遍历时把每个节点能提供的参数加入、把其表达式里的参数与作用域核对，并汇总出上面两个集合。`PlannedStmt.paramExecTypes`（`List`）按参数号记录每个 `PARAM_EXEC` 的类型；执行器按它给参数分配 Datum 空间。

### 修整前后：三处关键差异

**范围编号**：修整前，表达式里每个 `Var` 的 `varno` 是「当前 Query 层的 rtable」下标；不同子计划（SubPlan）各有自己的 rtable，编号各自从 1 开始。修整后：所有 rtable 被附加到 `PlannedStmt.rtable` 这个平铺的列表，某个 Var 的 `varno` 变成它在平铺表中的位置 —— 也就是它原来所在层的偏移量（`rtoffset`）加上本层编号。所以一个 Var 的编号在不同子计划里是不同的（因为各自的偏移不同），但每个都在全局表中唯一对应一个关系。

**子树引用**：连接与上层节点不再用「关系 + 列号」引用变量，而是引用「子树输出的列槽位」：`OUTER_VAR`/`INNER_VAR`（连接的左右子树）、或直接写列号（上层节点用 `fix_upper_expr`，把 Var 换成对下层 targetlist 的 resno 引用，或把它作为表达式保留）。这些 varno 是放在 `access/attnum.h` 中的常量（`OUTER_VAR`、`INNER_VAR`、`INDEX_VAR` 等），执行器的表达式求值器（`ExecEvalExpr`）按它们从不同的「元组」取列（外层元组、内层元组、索引元组）。

**参数**：`Param` 的 `paramid` 可能被规范化（重新分配）；它的类型记在 `global->paramExecTypes` 里，按编号索引。参数的作用域由 `SS_finalize_plan` 算出的 `allParam`/`extParam`（`Bitmapset`）描述：执行器在运行一个节点前，会用这些集合判断「当前是否已经提供了所需的参数值」。对于 `initPlan`，它的结果由某个参数携带（`setParam`）；对于 `NestLoop` 的参数化内侧，其参数由外侧行的值提供（`nestParams`）。

## 机制是什么




`create_plan` 之后，Plan 树仍可能使用原 Query 层级的 varno、scan 节点 base Var 和跨层表达式；子查询各自的 rangetable 也尚未合并。`set_plan_references` 作为最终结构处理 pass，将 rangetable 展平、调整扫描 Var 的索引，并把 join/upper 节点表达式中可由子计划输出提供的变量改为 `OUTER_VAR` / `INNER_VAR` 与相应 resno 引用。它还解析 PARAM_MULTIEXPR、AlternativeSubPlan、聚合替换及 operator function OID 等 executor 需求。

引用修整不重新选择 Path、不改成本或谓词语义（e08/e09/e11），也不负责 Path→Plan 节点创建（e12）。`SS_finalize_plan` 在 setrefs 前递归求 Plan 节点 `allParam`/`extParam` 集合，检查 PARAM_EXEC 的作用域和传递依赖；setrefs 则主要落实表达式引用表示、扁平 rangetable、依赖对象与 plan node ID。

这本质上是「从规划表示到执行表示的编译末段」：`create_plan` 确定了「做哪些操作」，但「表达式里的每个变量/参数指向哪里的哪一列」还得统一规范化。两种表示的差别有三层：**编号系统**（局部 rangetable 编号 vs 全局平铺表编号 + 子树输出列号）、**特殊引用**（INDEX_VAR / OUTER_VAR / INNER_VAR 这些执行器约定）、**抽象的落地**（PlaceHolderVar、AlternativeSubPlan、aggno）。修整 pass 把这三层一并解决。

这本质上是「从规划表示到执行表示的编译末段」：`create_plan` 确定了「做哪些操作」，但「表达式里的每个变量/参数指向哪里的哪一列」还得统一规范化。两种表示的差别有三层：**编号系统**（局部 rangetable 编号 vs 全局平铺表编号 + 子树输出列号）、**特殊引用**（INDEX_VAR / OUTER_VAR / INNER_VAR 这些执行器约定）、**抽象的落地**（PlaceHolderVar、AlternativeSubPlan、aggno）。修整 pass 把这三层一并解决。

换个角度：`create_plan` 的产物是「以规划期的名（rangetable 编号、表达式对象）」写的计划；`setrefs` 则把它「改写成以执行期的地址（子结果槽位、平铺表位置、参数编号）」。只有做完这个改写，执行器才能机械地按 `varno`/`varattno` 从元组里取列 —— 它不会去理解「这是哪张表」「属于哪个连接侧」。

换句话说，这一步是「把方案的命名空间改成机器的命名空间」。规划阶段一切都是「以名字引用」的：`t1.col`、某个 rangetable 项、某个参数占位符、某个抽象表达式（PlaceHolderVar）。执行器却只会「以下标引用」：全局 range table 的第 k 项、元组的第 i 列、参数数组的第 p 个槽。`set_plan_references` 做的是这套翻译；同时它顺带把执行器需要的附加信息（参数依赖、依赖对象 OID、节点编号）算出来，并把规划期为了「隔离编号」而留着的一些中间节点（SubqueryScan、Append 包装）清理掉。它不改动任何计划选型：用什么扫描、什么连接、什么顺序，这些都是 `create_plan` 之前就定下的。

## 怎么实现的



1. 顶层调用方先对普通子计划和 initplan 运行 `SS_finalize_plan`，再处理主 Plan，确保依赖子计划的 PARAM_EXEC 集合已计算；随后 `set_plan_references` 记录当前 flat rangetable 长度作为 rtoffset，并把本层 RTE、rowmark、appendrel 信息搬入 PlannerGlobal 的 executor 全局表。
2. `set_plan_refs` 递归遍历 Plan 节点，对 scan 节点调用 `fix_scan_expr`。普通 Var 的 `varno`/语法编号按 rtoffset 平移；参数节点由 `fix_param_node` 规范化；PlaceholderVar 在扫描层展开为其表达式，AlternativeSubPlan 根据估计执行次数选定一个实现。
3. 对 index-only、SubqueryScan、Append、MergeAppend、ForeignScan 等节点先做专用子计划引用处理；join 节点建立 child targetlist 的索引，`fix_join_expr` 将可匹配输出的表达式改为对应内部/外部 varno 和 resno。
4. upper 节点通过 `fix_upper_expr` 根据下层 indexed targetlist 匹配 Var、PlaceHolderVar 或可直接复用的非 Var 表达式；无法在子计划输出找到所需 Var 会报错，避免执行期引用到不存在的列。输出表达式不能复用下层项时则保留并递归修正其内部引用。
5. `SS_finalize_plan` 遍历目标列表、qual、节点特有表达式及左右子计划，汇总 PARAM_EXEC ID。它按 Gather rescan、NestLoop 参数、initPlan setParam 等作用域传播 `valid_params`，对不在作用域内的 Param 报错，最后填充每节点 `allParam` 与去除本节点可供给参数后的 `extParam`。
6. 修整期间同步收集关系 OID 与其他 PlanInvalItem 依赖、登记 plan node ID，并在引用已经统一后删除无用 SubqueryScan/Append/MergeAppend 节点；这些节点在此之前承担父子 var 编号隔离作用，过早消除会使 join/upper 引用无法匹配。

实现上有两个贯穿的组织方式。其一是**四类节点的专门改写函数**：扫描（`fix_scan_expr`）、连接（`fix_join_expr`）、上层（`fix_upper_expr`）、以及参数与子计划（`fix_param_node` 等）；其二是**「tlist 索引」**（把下层 targetlist 的表达式/列映射成列号），它是「把表达式的 Var 对到输出列」的依据。

另外，`set_plan_references` 在改引用的同时做「记录」的工作：把计划涉及的关系 OID 等记成 `PlanInvalItem`（供执行期对象被修改后触发重规划），给每个节点分配 `plan_node_id`（EXPLAIN 与执行期用）。这些「副产品」也不能漏。

实现上有两个贯穿的组织方式。其一是**四类节点的专门改写函数**：扫描（`fix_scan_expr`）、连接（`fix_join_expr`）、上层（`fix_upper_expr`）、以及参数与子计划（`fix_param_node` 等）；其二是**「tlist 索引」**（把下层 targetlist 的表达式/列映射成列号），它是「把表达式的 Var 对到输出列」的依据。

另外，`set_plan_references` 在改引用的同时做「记录」的工作：把计划涉及的关系 OID 等记成 `PlanInvalItem`（供执行期对象被修改后触发重规划），给每个节点分配 `plan_node_id`（EXPLAIN 与执行期用）。这些「副产品」也不能漏。

实现上最琐碎的地方是「哪些表达式该在同层计算、哪些该引用子树输出」。`fix_upper_expr` 通过 `tlist_member` 一类检查，在下层 targetlist 里找同样的表达式；如果找到了，上层只需引用那个输出列（`set_upper_references` 甚至会把上层目标列的表达式替换成对下层列的 Var，从而省去投影），找不到则保留表达式在上层算。类似地，`fix_join_expr` 判断一个 Var 属于哪一侧是看它的 `varno` 对应的关系在左还是右的 `relids` 里；若两边都不属于（是外层的关系），它可能是一个参数化引用（由 `replace_nestloop_params` 之前已替换成 Param）或更上层的变量 —— 需要报错或按上下文处理。

## 一次操作里数据怎么变


### `set_plan_references(root, plan, rtable, ...)` 的流程

1. **建平铺的 rtable 并记偏移**：`set_plan_references` 从 `root->glob->rtable` 出发（或传入的 `rtable` 列表），记录当前长度作为 `rtoffset`（这一层的 RTE 将被追加在之后）。它把本层的 rtable 项、行标记（`rowMarks`）、appendrel 信息搬进全局的清单里；`glob->boundParams` 等也一起。
2. **递归 `set_plan_refs(root, plan, rtoffset)`**：对每个节点：
   - 扫描节点（SeqScan、IndexScan、BitmapHeapScan、TidScan、FunctionScan 等）：用 `fix_scan_expr` 修整 `targetlist` 与 `qual`；对 IndexScan 还要修整 `indexqual`/`indexqualorig`/`indexorderby` 等（把 Var 指向索引列 `INDEX_VAR`），把 `indexid` 设置好。
   - 连接节点：先递归处理左右子树（`set_plan_refs` 得到 `outer_plan`、`inner_plan`），再 `fix_join_expr` 修整 `join.quals`/`join.joinqual`/`nestParams`/`hashclauses`/`mergeclauses` 等（变成 `OUTER_VAR`/`INNER_VAR` 的引用）。
   - 上层节点（Agg、Sort、WindowAgg、Limit、Append…）：递归子节点后，用 `fix_upper_expr`（或 `set_upper_references`）把它们的表达式引用到子节点的输出列上；`Append`/`MergeAppend` 处理子计划的引用。
   - 其它：`ModifyTable`、`ProjectSet`、`Gather` 等各自的引修。
3. **处理子计划**：`set_plan_references` 也递归地对 `glob->subplans` 的每个子计划调用（每个子计划有自己的 rtable 与偏移）。
4. **删除无用节点**：某些 `SubqueryScan`/`Append`/`MergeAppend` 在引用修整后不再必要，用 `remove_plan_refs` 删除（替换为其子计划）。
5. **收集依赖与节点编号**：`record_plan_references` 记录每个节点依赖的对象（`PlanInvalItem`，如关系的 `relid`）与 `plan_node_id`。
6. 返回；调用方把 `plan` 挂入 `PlannedStmt`。

### `fix_scan_expr` 对一种表达式做了什么

以 `t1.a + 10 = t2.b` 中的一个 `Var` 为例：它若出现在扫描 t1 的条件/目标列里，`varno`（原有编号）加 `rtoffset` 变成执行器平铺表里的关系号；若它出现在索引条件里（对一个索引扫描的 `indexqual`），则它变成 `INDEX_VAR` + 索引列号（因为执行器在索引元组上判断条件）。`PlaceHolderVar`（由子查询上拉产生的「推迟计算」表达式）在扫描层会被展开为它的定义表达式（递归修整其内部引用）；`AlternativeSubPlan` 则按「估计执行次数」选一个实现。`Param` 由 `fix_param_node` 规范化（可能分配新的编号）。

### `fix_join_expr`：变量属于哪一侧

对连接节点的表达式 `expr`，`fix_join_expr_mutator` 遍历：
- `Var`：看它的 `varno`（带 rtoffset 后）属于外侧（左子树的 relids）还是内侧（右子树的 relids）。若属于外侧：`varno = OUTER_VAR`，`varattno` = 该列在左子树 targetlist 中的 `resno`；属于内侧则 `varno = INNER_VAR`。若两边都匹配（例如 `t1.a = t2.a` 中的 Var 分属左右），各自处理。若是外层（更上层的）变量，可能是 `Param`（参数化嵌套循环的情形由之前阶段已替换）。
- 若某个 Var 找不到在子树输出中的列 → 报错（`elog(ERROR, "variable not found in subplan target lists")`）—— 说明前面某步该把列放到子树输出里却没放（这属于前面阶段的约定）。

### `fix_upper_expr` 与「复用下层输出」

上层节点（例如 `Sort` 的排序键、`Agg` 的聚合参数/分组列、`WindowAgg` 的函数参数）的表达式引用其子节点的输出。`set_upper_references` 做的是：
- 对下层的 `targetlist` 建一个「表达式 → 输出列号」的索引；
- 上层的每个表达式若能在下层找到相同表达式 → 改成对该输出列的 `Var` 引用（只把列号填上，不需要重算）；
- 找不到 → 如果这个表达式只用到下层提供的列，则它在原地按下层引用改写（递归 `fix_upper_expr`）；如果它引用了下层根本不提供的列 → 报错（说明下层 targetlist 缺了必需项）。
- 对 `Aggref`/`WindowFunc` 也会按它们在 `aggno`/`winref` 上的输出列做替换。

### `SS_finalize_plan`：参数作用域

`SS_finalize_plan(root, plan, scan_params)`：递归地遍历 Plan 树（包括 `initPlan` 与子计划），维护一个 `valid_params`（当前作用域中可用的 `PARAM_EXEC` 集合）：
- 先处理每个 `initPlan`（子计划）：它产生一个 `setParam`（参数号），结果赋给那个参数；`initPlan` 用到的参数来自它外层的 `valid_params`。这个 setParam 加入 valid_params 供后面的节点使用。
- 表达式里的 `Param`（`PARAM_EXEC`）必须在 `valid_params` 中，否则 `elog(ERROR, "PARAM_EXEC ... not found")`。
- 对 `Gather`（其 workers 的 rescan 参数）等有特殊作用域。
- 汇总本节点与子节点的 `allParam`；`extParam = allParam - (本节点内产生的参数)`（粗略）。
- 结果写进每个节点的 `allParam` 与 `extParam`。

### 顺序

`standard_planner` 在 `create_plan` 之后先对所有子计划调用 `SS_finalize_plan`，再对主计划此刻调用它（这样每个子计划已经算出了它的参数依赖），调用 `set_plan_references(root, plan)` 修整整个计划，最后组装 `PlannedStmt`（`planTree`、`rtable`、`subplans`、`paramExecTypes`、`numParams`、`planId` 等）并返回给 `planner_hook` 的调用者。

## 边界与常见误解


- 以为 `set_plan_references` 会改变计划的算法或选型：不会。它只改「表达式怎么引用值」（varno/varattno、OUTER/INNER_VAR、Param 编号）、删除已被取代的中间节点、计算参数依赖、收集依赖对象与节点编号。
- 以为 `create_plan` 的输出已经能直接执行：不。Var 还按规划阶段的 rangetable 编号，参数未编号/未定型；必须先经 `SS_finalize_plan` 与 `set_plan_references`。
- 以为所有 Var 都会被改写一次：不 —— 一个表达式可能被上层节点「复用下层输出」的规则改成对下层 targetlist 列号的引用，而不只是 varno 平移；在扫描层、连接层、上层，改写规则不同（`fix_scan_expr` / `fix_join_expr` / `fix_upper_expr`）。
- 以为 `OUTER_VAR`/`INNER_VAR` 是关系号：不，它们是执行器的特殊常量，表示「左子树/右子树的输出元组」，后面跟的是列号（resno）。
- 以为上层表达式里的变量一定能找到下层输出：不 —— 如果下层 targetlist 没有对应的列（前面阶段没放），这里会报错（`variable not found in subplan target lists`）。这个错误通常意味着前面阶段的约定没满足。
- 以为 param 的依赖可以不分作用域：不 —— `SS_finalize_plan` 会检查参数是否在当前有效集合内，不在就报错。子计划/initPlan 的参数作用域必须正确。
- 以为 delet 无用节点（SubqueryScan/Append）可以提前做：不 —— 它们（在定型前）承担「父子树 var 编号隔离」的作用；引用统一后才能删（"过早消除会使 join/upper 引用无法匹配"）。
- 以为先 setrefs 再 finalize 也一样：不 —— 顺序是先 finalize（子计划→主计划），再 setrefs：参数依赖必须在修整前算好（子计划的参数集合要先定型），而 setrefs 会改表达式与删节点。
- 以为 `set_plan_references` 处理每个节点只一次：还有「引用修整后的子计划递归」以及「删除无用节点」这些会改变树结构；处理的是「定型整棵树」。

## 关键取舍


- **源码事实：**把 setrefs 放在 Plan 树完成后统一处理；早期转换虽可减少后续工作，却可能在父节点输出 targetlist 尚未定型时无法判定 Var 应映射到哪个子计划 resno。
- **源码事实：**upper 表达式优先复用子计划已有 targetlist 项，否则展开 PlaceholderVar 并递归修整；若缺少 Var 对应列则硬错误。盲目保留原始 base Var 会令执行器无法在 join 输出槽中找到该属性。
- **源码事实：**`SS_finalize_plan` 与 setrefs 分开且先处理子计划，因为 `extParam/allParam` 需要依赖子计划已定型的参数集；Planner caller `standard_planner` 在 `planner.c` 先对子计划再对主计划 finalize，随后才 set references。合并为一次前序遍历会在父节点处理时尚无子计划参数闭包。
- **源码事实：**先收集全局依赖和 node ID 再删除透明计划节点，以便 plan cache 失效和节点引用仍有完整来源；若在此 pass 前删去子查询/Append 层，跨 RTE 编号与 tlist 映射更难恢复。

- **把修整放在树构造完成后统一做**：此时每个子树的输出 targetlist 已确定，能准确定位「该引用哪一列」；代价是要再做一遍整树遍历，而且在此之前中间节点不能删。
- **上层表达式优先复用下层输出**：省计算；代价是「找不到对应列 → 报错」，对前面阶段（tlist 要包含什么）有较强约定。
- **特殊 varno（OUTER_VAR/INNER_VAR/INDEX_VAR）**：执行器用统一表达式求值器处理不同来源的列；代价是表达式求值要按 varno 分派，且修整时必须正确判断列属于哪一侧。
- **PlaceHolderVar 在指定层展开**：保证「该延迟计算的表达式不在错误位置求值」（尤其外连接空值侧）；代价是展开与目标列匹配的逻辑复杂。
- **finalize 与 setrefs 分开、且 finalize 先**：参数依赖要在子计划定型后算（子计划先于主计划）；代价是两个 pass 需要一致理解计划结构。
- **删除无用的 SubqueryScan/Append/MergeAppend 只能放在修整后**：保留它们的隔离语义；代价是树在修整前比最终形态大。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/optimizer/plan/setrefs.c` | `set_plan_references` | 建立全局执行 rangetable 并启动最终 Plan 引用/依赖修整 |
| `src/backend/optimizer/plan/setrefs.c` | `fix_scan_expr` | 转换 scan 层 Var/Param/PlaceholderVar 等表达式引用 |
| `src/backend/optimizer/plan/subselect.c` | `SS_finalize_plan` | 计算各节点参数依赖集并验证运行期参数作用域 |

- `src/backend/optimizer/plan/setrefs.c`：`set_plan_references`、`set_plan_refs`、`fix_scan_expr`、`fix_join_expr`、`fix_upper_expr`、`fix_param_node`、`set_upper_references`、`reduce_outer_joins`（不，那是别的）。
- `src/backend/optimizer/plan/subselect.c`：`SS_finalize_plan`、`finalize_plan`、`finalize_primnode`。
- `src/backend/optimizer/plan/planmain.c`、`src/backend/optimizer/plan/planner.c`：`standard_planner` 的收尾次序（finalize 子计划 → finalize 主计划 → setrefs → PlannedStmt）。
- `src/backend/optimizer/util/var.c`：对 Var 的遍历/替换工具；`src/backend/optimizer/util/tlist.c`：tlist 查找/索引。
- `src/include/nodes/primnodes.h`：`Var`、`Param` 与特殊 varno 常量。

- `src/backend/optimizer/plan/setrefs.c`：`set_plan_references`、`set_plan_refs`、`fix_scan_expr`、`fix_join_expr`、`fix_upper_expr`、`fix_param_node`、`set_upper_references`。
- `src/backend/optimizer/plan/subselect.c`：`SS_finalize_plan`、`finalize_plan`、`finalize_primnode`。
- `src/backend/optimizer/plan/planner.c`：`standard_planner` 的收尾次序（finalize 子计划 → finalize 主计划 → setrefs → PlannedStmt）。
- `src/backend/optimizer/util/var.c`：对 Var 的遍历/替换工具；`src/backend/optimizer/util/tlist.c`：tlist 查找/索引。
- `src/include/nodes/primnodes.h`：`Var`、`Param` 与特殊 varno 常量。

## 与主核 / AI 的关系


暂无直接对应。引用定型可类比编译器把中间表示符号解析为最终操作数，但主核自身若存在执行计划引用体系需单独验证，不能映射成 PostgreSQL 的 varno/resno。

引用修整是「多阶段编译中最后一步『地址分配』」的经典例子：前端/中端阶段用符号名（rangetable 编号、表达式对象）引用值，在生成最终代码前要统一换算为运行时地址（全局表下标、子结果槽位号、参数编号）。做法是完成所有节点结构后做一个全局 pass，把所有引用改为执行器约定形式，并同时算出运行时需要的参数作用域与依赖。这个「先构造、后定型」的分工在任何编译器/查询引擎、以及把中间表示编译为执行计划/任务图/工具调用链的系统里都很常见。

## 参考


- [PostgreSQL 官方源码：setrefs.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/setrefs.c) —— 支撑 rangetable 展平、Var 到子计划输出引用映射及节点依赖收集。
- [PostgreSQL 官方源码：subselect.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/subselect.c) —— 支撑 PARAM_EXEC 作用域校验和 allParam/extParam 计算。
- [PostgreSQL 官方源码：planner.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/planner.c) —— 支撑 finalize 与 setrefs 的真实调用顺序。

- [PostgreSQL 源码：setrefs.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/setrefs.c)
- [PostgreSQL 源码：subselect.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/subselect.c)
- [PostgreSQL 源码：createplan.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/createplan.c)
- [PostgreSQL 文档：EXPLAIN 与计划](https://www.postgresql.org/docs/current/using-explain.html)

