---
project: postgres
feature: subquery-transform
page_type: feature
schema_version: 2
refs:
  - path: src/backend/optimizer/prep/prepjointree.c
    symbols: [pull_up_sublinks, pull_up_subqueries]
  - path: src/backend/optimizer/plan/subselect.c
    symbols: [convert_ANY_sublink_to_join, make_subplan]
---

# 子查询与子链接转换

<figure class="wiki-viz" data-viz="postgres-e03-subquery-transform" data-kind="flow-chart" data-title="子查询与子链接转换：半连接、上拉与子计划"></figure>

## 一句话职责


子查询转换在语义允许时把嵌套查询并入外层连接树，否则保留独立子计划接口。

子查询与子链接转换把「表达式里的子查询」与「FROM 里的子查询」尽量转成等价连接：`pull_up_sublinks` 在允许的 qual 位置把 `ANY`/`EXISTS` 的 SubLink 交给 `convert_ANY_sublink_to_join` 等改写成 `JOIN_SEMI`/`JOIN_ANTI`（`NOT IN` 只有在能证明无 NULL 时才行）；`pull_up_subqueries` 在子查询「简单」时把它的 FROM 接进外层、替换输出 Var 并维护 nullingrels/占位表达式；不能改写或取值类的由 `make_subplan` 递归规划为 SubPlan/InitPlan，并用 PARAM_EXEC 参数传递相关值。

## 先讲个场景


一条查询里经常有「查询里套查询」。最表层是两种：
一种是 **FROM 里的子查询**：`SELECT * FROM (SELECT a, b FROM t WHERE ...) s JOIN u ON ...`。如果这个子查询「很简单」（没有聚合、没有 LIMIT、没有 DISTINCT、没有集合运算、没有易变函数），优化器完全可以把它的表和条件摊平到外层，让 `t` 和 `u` 直接做连接 —— 连接的顺序与方式就可以自由选择了。这就是上拉（pull-up）子查询。
另一种是 **WHERE 里的子链接（SubLink）**：`x IN (SELECT y FROM t2)`、`EXISTS (SELECT 1 ...)`、`x = ANY (SELECT ...)`。它们出现在表达式的语法位置，看上去像「对一个值做运算」，但其实是存在量词。若能确认语义等价，它们可以改写成**半连接**（semi-join：外层行只要有匹配就输出一次）或**反连接**（anti-join：外层行没有匹配才输出）。改写成连接之后，优化器就能像处理普通连接那样为其选择算法（嵌套循环、哈希、合并）与顺序。
这些改写都有严格的「为什么有时候不能改」的理由：
- `NOT IN` 遇到子查询里的 NULL 时结果会是 UNKNOWN（行被过滤）而不是「不在集合里」；不证明没有 NULL，就不能简单地当成反连接。
- 子查询在 `OR`、`NOT`、外连接的空值侧等位置时，改写成连接会改变真假或空值语义。
- 子查询里有易变函数（如 `random()`）时，改写会改变它的调用次数。
- 含有 LIMIT、聚合、DISTINCT、集合运算的子查询不能上拉（这些操作必须在形成结果之后再与外层连接）。
不能改写的子链接不会报错，而是保留为**子计划**（SubPlan）：执行时按需（或一次）求值，并通过 `PARAM_EXEC` 参数与外层交换相关值。
这一页讲查询优化器的「子查询与子链接转换」：SubLink 的种类与位置、转成半连接/反连接的条件、上拉 FROM 子查询的条件与列替换、UNION ALL 展开成追加关系，以及保留下来的子计划（`make_subplan` 与 InitPlan/SubPlan）。

## 数据结构长什么样


### SubLink：表达式里的子查询

`SubLink` 是一个表达式节点：`subLinkType` 说明它是哪一种（`EXISTS_SUBLINK`、`ALL_SUBLINK`、`ANY_SUBLINK`、`ROWCOMPARE_SUBLINK`、`EXPR_SUBLINK`、`ARRAY_SUBLINK`、`CTE_SUBLINK` 等）；`testexpr` 是左操作数与操作符构成的条件表达式（对 `EXISTS` 为空）；`operName`/`operOid` 说明比较用的操作符（`= ANY` 时是等号）；`subselect` 是子查询的 `Query`。`SubLink` 出现在 `Query` 的表达式里（WHERE、HAVING、JOIN 的 ON、目标列表等）。`subLinkId` 用于区分同一条语句里的多个子链接（`MULTIEXPR` 类型用）。

### JoinExpr 与 JOIN_SEMI / JOIN_ANTI

改写后的半/反连接用一个 `JoinExpr` 表示：`jointype` 分别是 `JOIN_SEMI` 与 `JOIN_ANTI`；`larg` 是外层的关系树（原来 jointree 的某部分）；`rarg` 是作为 RTE_SUBQUERY 加入外层范围表的子查询；`quals` 是连接条件（把原 `testexpr` 里子查询的返回值换成对子查询输出列的 Var）。半连接与反连接的「右」侧总是作为存在性检验，其输出列不进入最终结果 —— 这是它们和普通 JOIN 的本质区别。在路径生成阶段（`make_one_rel`）它们被当作连接关系参与搜索，但产生的路径只输出左侧的列。

### RTE_SUBQUERY 与上拉后的表示

`FROM` 子查询作为一个 `RTE_SUBQUERY` 出现在外层的 `rtable` 上：它的 `subquery` 是那个 `Query`；`security_barrier`、`lateral` 等属性决定它是否安全可上拉。上拉之后，该 RTE 从「子查询」变成它所含的关系（或一组关系），其输出 `Var`（原来指向该 RTE）被替换成来源的 `Var` 或表达式。这时「向外层提供一个列」的关系由一个 Var 指回真正的来源。`PlaceHolderVar`（`phv` 节点）在改写里出现：它表示「某个表达式必须在指定的关系层级求值」（因为它的计算可能被下推或延迟而改变语义，如外连接空值侧）；`PlaceHolderInfo`（在 `PlannerInfo` 里）记录这个 `phv` 的定义、该在哪里求值。

### `PlannerGlobal` 里的子计划与参数

`make_subplan` 把规划好的子查询（`PlannerInfo`）的结果转换为一个 `SubPlan` 节点，追加到 `root->glob->subplans`（全局的子计划列表）；子计划用 `PARAM_EXEC` 参数与外层传递相关值 —— 这些参数的类型记在 `glob->paramExecTypes`。子计划需要引用的外层变量（`parParam` 里的参数号与对应的值表达式）由 `set_deparse` / `replace_correlation_vars` 一类过程收集。最终 `finalize_plan` 把所有这些参数引用统计进 `PlannedStmt` 的参数表。

### 改写前后的对照

改写之前，`x IN (SELECT y FROM t2 WHERE t2.k = t1.k)` 的结构是：外层的 `rtable` 里只有 `t1`；它的 `jointree` 的条件里挂着一个表达式树：`OpExpr`（`=`，左 `x` 的 `Var`，右是一个 `SubLink`：`subLinkType = ANY_SUBLINK`，`testexpr` 是 `x` 与 `=`，`subselect` 是 `SELECT y FROM t2 WHERE t2.k = t1.k`）。改写之后：外层 `rtable` 多了一个 `RTE_SUBQUERY`（就是原 `subselect`），`jointree` 里多了一个 `JoinExpr`（`jointype = JOIN_SEMI`），它的 `quals` 是等值 `OpExpr`：左边是原 `x`，右边是对新 RTE 输出列的 `Var`。

这个对照说明了改写里最关键的一步：**把「子查询里的值」变成「一个关系的输出列」**。原来 `testexpr` 的右操作数是一个 SubLink（值），改写后它是一个 `Var`（从新 RTE 读的列）；原来 SubLink 的 `subselect` 变成 `rarg` 指向的 RTE。与此同时，子查询里引用外层 `t1` 的 `Var`（相关变量）不需要被替换 —— 它仍在表达式里，引用外层的 RTE；`pull_up_sublinks` 在检查时已确认这些相关引用处在该层允许的范围内。

## 机制是什么



`SubLink` 出现在 WHERE 或 JOIN 条件时，某些 ANY/EXISTS 可被转成半连接或反连接，消除表达式子查询边界，让后续连接优化器统一考虑。FROM 子查询也可被拉平，但必须满足简单子查询条件并维护 Var、PlaceHolderVar、外连接空值标记等语义。不是所有嵌套结构都能拉平：例如任意布尔上下文中的 ANY、引用不安全外侧关系的相关项或语义敏感的子查询都需保留。

转换失败不代表查询错误。`make_subplan` 递归调用 `subquery_planner`，构造 `SubPlan` 或 `InitPlan`，相关参数通过 `parParam`/`args` 传入；无相关参数且结果形态合适时可以用执行参数返回结果。这里不负责最终连接顺序，也不负责子计划执行时的缓存与重扫细节。

转换的目标只有一个：**把优化器能选择的范围放大**。子查询或子链接作为「黑盒」时，优化器只能先把它整体算出来，再与外层拼装；改写成连接或摊平之后，外层就能统一考虑连接顺序、算法与条件下推。所以判定的核心永远是「等价吗」：不改变三值逻辑、不改变外连接的空值语义、不改变易变函数的调用次数、不改变子查询内部的限制/聚合含义。

转换的目标只有一个：**把优化器能选择的范围放大**。子查询或子链接作为「黑盒」时，优化器只能先把它整体算出来，再与外层拼装；改写成连接或摊平之后，外层就能统一考虑连接顺序、算法与条件下推。所以判定的核心永远是「等价吗」：不改变三值逻辑、不改变外连接的空值语义、不改变易变函数的调用次数、不改变子查询内部的限制/聚合含义。

还有一点是「改写位置」的差别：FROM 子查询的上拉由 `pull_up_subqueries` 处理，它管的是 RTE；SubLink 的改写由 `pull_up_sublinks` 处理，它管的是 `jointree` 的条件表达式。两者都必须在 `query_planner`（连接搜索）之前做完，否则搜索看到的关系就不对。因此它们在 `subquery_planner` 的预处理序列里有固定的位置（上拉子链接在上拉 FROM 子查询之前或紧邻）。

## 怎么实现的



1. `subquery_planner` 在表达式预处理前调用 `pull_up_sublinks`，仅沿 jointree 的合适 qual 位置递归检查 ANY/EXISTS；外连接 ON 中还按可用关系集合限制拉升位置。
2. `convert_ANY_sublink_to_join` 检查相关 Var 是否都在允许集合、测试表达式是否引用外层关系，以及易变表达式等条件；`NOT ANY` 还需证明相关值非空，否则不能以反连接替代 SQL 三值逻辑。
3. 成功后子查询作为新的 RTE 加入外层 range table，测试表达式中的子查询 Param 替换成输出 Var，形成 `JOIN_SEMI` 或 `JOIN_ANTI`；调用者将 JoinExpr 插入 jointree，并递归处理新加入的子树。
4. `pull_up_subqueries` 递归判断 FROM 子查询是否简单可合并，拉升时替换输出 Var 并维护 nullingrels、lateral 与占位表达式；随后简单 UNION ALL 可改为 appendrel。不能安全拉平的子查询保留为 RTE。
5. 表达式阶段 `make_subplan` 复制输入 Query（规划会改写它），依据类型设定预期取数比例并递归规划；收集父层 `plan_params` 后构造子计划。独立 EXISTS/标量/数组等可成为 InitPlan，相关项保留 SubPlan；无关 ANY 在条件满足时可用 hash table，否则可能加 Materialize。
6. 子计划、路径和子层 `PlannerInfo` 追加到共享 `PlannerGlobal` 列表，最终引用修整时同步处理；规划失败时由子规划的内存上下文清理临时结构。

实现上可以分为三个层次：**判定**（一个子查询/子链接能不能被改写：看查询里有没有阻止改写的结构、看它的位置与对外部变量的引用、看 NULL 语义）、**改写**（修改 `rtable`/`jointree`/表达式：把一个子查询变成 RTE_SUBQUERY 或把它的内容接进来、把输出 Var 替换为来源 Var、把 `testexpr` 换成连接条件、维护空值标记与占位表达式）、**未改写时的兜底**（`make_subplan` 把子查询规划成子计划，用 `SubPlan`/`InitPlan` 表示，相关变量成为 `PARAM_EXEC` 参数）。

关于相关变量还有个细节：子计划需要的外层值（correlated Vars）会被转换成参数，`parParam` 记录参数号，`args` 记录对应的外层表达式；执行器在求值子计划之前先算这些参数值。非相关的 EXISTS/标量/ARRAY 子查询可以利用「结果不依赖外层行」变成 InitPlan（一次求值），这需要把它的结果放进一个执行器参数。

实现上可以分为三个层次：**判定**（一个子查询/子链接能不能被改写：看查询里有没有阻止改写的结构、看它的位置与对外部变量的引用、看 NULL 语义）、**改写**（修改 `rtable`/`jointree`/表达式：把一个子查询变成 RTE_SUBQUERY 或把它的内容接进来、把输出 Var 替换为来源 Var、把 `testexpr` 换成连接条件、维护空值标记与占位表达式）、**未改写时的兜底**（`make_subplan` 把子查询规划成子计划，用 `SubPlan`/`InitPlan` 表示，相关变量成为 `PARAM_EXEC` 参数）。

关于相关变量还有个细节：子计划需要的外层值（correlated Vars）会被转换成参数，`parParam` 记录参数号，`args` 记录对应的外层表达式；执行器在求值子计划之前先算这些参数值。非相关的 EXISTS/标量/ARRAY 子查询可以利用「结果不依赖外层行」变成 InitPlan（一次求值），这需要把它的结果放进一个执行器参数。

从实现角度还有一个值得注意的机制：**所有改写都是就地修改 Query 树**，且大部分发生在 `subquery_planner` 的早期（在 `preprocess_expression` 等步骤之前）。这让后续的处理统一面对「改写后」的形式。代价是：改写者必须小心它们依赖的中间状态（比如改写子链接时需要一个构造好的 `rtable` 与 jointree 的引用关系）。此外，子计划的递归规划会把子查询的 Query 复制一份 —— 因为原树可能还会被别的分支引用（例如被重写规则或缓存引用）。

## 一次操作里数据怎么变


### 一条 `x = ANY (SELECT y FROM t2)` 的改写

`subquery_planner` 在预处理阶段调用 `pull_up_sublinks(root)`，它检查 jointree 的 qual 位置上的表达式（WHERE 与 JOIN 的 ON）。对表达式里遇到的 `SubLink`，看它是不是 `ANY_SUBLINK`/`EXISTS_SUBLINK` 且在允许的位置。以 `x = ANY (SELECT y FROM t2)` 为例：`convert_ANY_sublink_to_join` 检查子查询是否安全（没有聚合/LIMIT/DISTINCT？可以有；不能有的是易变函数、不能有影响语义的东西）、`testexpr` 是否只引用外层变量等。通过后：把子查询的 `Query` 变成一个 `RTE_SUBQUERY` 加到外层的 `rtable` 末尾；`testexpr` 变成一个等值条件：外层 `x` 等于新 RTE 的 `y` 输出列（对 `ANY` 多列或 `ROWCOMPARE` 的情况要按行比较处理）；生成一个 `JoinExpr`（`jointype = JOIN_SEMI`、`larg` 为原来的 jointree、`rarg` 为新 RTE、`quals` 为条件）。然后把它插回 jointree 原本要求条件的那个位置。

对 `NOT`：`x <> ALL (SELECT y)` 或 `x NOT IN (SELECT y)` 可转成 `JOIN_ANTI`，但需要证明子查询的列不可能是 NULL（否则三值逻辑不等价）。若 `testexpr` 可能为 NULL，也会有相应的检查（`convert_NOT_ANY_sublink_to_anti_join` 在不能证明非空时返回假，保留为 SubPlan）。`EXISTS (SELECT ...)` 可以无条件（在允许位置）转成半连接，`NOT EXISTS` 转成反连接。

如果子链接在 WHERE 的 `OR` 里（`WHERE a OR x IN (...)`），那它就不能作为一个顶层连接条件改 —— 只能在 `(a OR x IN (...))` 这个整体上保留为 SubPlan。若在某层外连接的 ON 里，`pull_up_sublinks` 还会按「该位置可用的关系集合」限制可引用的变量（比如外连接的空值侧对哪些变量可见）。

### 一个 FROM 子查询的上拉

`pull_up_subqueries` 递归遍历 FROM。它先处理子查询的自身（先上拉它内部的子查询），再判断它是否可上拉。可上拉的判定（`is_simple_subquery`）：没有聚合/GROUP BY/HAVING/WINDOW/LIMIT/DISTINCT/集合运算/窗口；目标列里没有 SRF 或 volatile 函数；没有 `FOR UPDATE`；不是 `security_barrier` 等。可以的话：把它的 `jointree` 并到外层的 jointree 里（与外层 FROM 的其他表做连接）；原外层的 `Var` 指向该子查询时，改为指向它来源的基表列（或表达式）；若涉及外连接，相应地在 `Var` 上补上 `nullingrels`（「此列来自外连接的空值侧」）；若某个在子查询里计算的表达式可能被下推到外连接的空值侧（语义会不同），就用 `PlaceHolderVar` 包住它，确保在原层级计算。若不可上拉，保留为 RTE_SUBQUERY → 计划里是个 SubqueryScan 节点。

### 简单 UNION ALL 的展开

`flatten_simple_union_all` 把 `FROM (SELECT ... UNION ALL SELECT ...) ss` 这种（无 ORDER/LIMIT/DISTINCT）改写为「父关系 + 子关系」的 appendrel：`root->append_rel_list` 里加两项，父是指向该 UNION ALL 的 RTE，子分别是两个分支；每个分支的列与父列出 `append_rel` 的列映射（翻译表）。然后每个分支各自参与规划；最终的 Append 节点把各分支结果拼接。若 UNION 是有去重的，就不能这么展开（会保留 SetOp）。

### 子计划：`make_subplan`

对无法改写的子链接（以及标量/ARRAY/多列等），在 `subquery_planner` 的「表达式预处理」阶段由 `SS_process_sublinks` 遍历表达式，遇到 `SubLink` 调 `make_subplan`。它 `copyObject` 子查询（因为规划会改写那棵 Query 树，不能破坏原树），然后递归地 `subquery_planner` 规划它，得到子层的 `PlannerInfo`（其 `parent_root` 指向外层的 root）。它把子查询里的相关外部变量识别出来（`pull_up_sublinks` 不会处理这些，只由子计划的参数化机制处理），生成 `SubPlan`：`subplan->parParam` 是参数号列表、`args` 是对应的外层表达式；子计划的结果通过 `PARAM_SUBLINK`/`PARAM_EXEC` 返回。

特殊优化：`EXISTS`/标量/ARRAY 子查询如果**不相关**，可变成 `InitPlan`（由 `PARAM_EXEC` 参数承载结果，外层只引一次）；若相关的 `EXISTS` 用到哈希表可行（子查询的匹配列可作为哈希键）则生成带哈希的 `SubPlan`。`ALL`/`ANY` 可能加 `Materialize` 或哈希子计划，以便多个外层行共享子查询结果。

## 边界与常见误解


- 以为所有子查询都会被上拉/改写成连接：不，只有满足「语义依然等价」的简单情形；带聚合、LIMIT、DISTINCT、集合运算、易变函数的都不行。
- 以为 `NOT IN` 总能变成反连接：不。子查询列或左值可能为 NULL 时，SQL 的三值逻辑让 `NOT IN` 返回 UNKNOWN；源码要求能证明「无 NULL」才转。
- 以为子链接只在 WHERE 顶层能改写：它也可能在 JOIN 的 ON 里被改写，但要按该位置的可见关系集合（外连接语义）来限制；在 OR/NOT 里则不能作为顶层连接条件改写。
- 以为改写失败是错误：不是。转换失败只是保留为 `SubPlan`，查询结果不变，只是可能慢一些（子查询会被反复执行）。
- 以为「半连接」就是普通的连接：半连接只输出左（外层）侧的行，且每个外层行最多出现一次；反连接输出没有匹配的外层行。
- 以为 `make_subplan` 会共享（不复制）子查询树：它必须复制，因为规划会改写 Query 树；直接改原树会让重写规则或缓存里的原树受影响。
- 以为子计划总是一次求值：不 —— `InitPlan`（不相关、一次）与 `SubPlan`（相关、每行/按需）是两种；`ANY`/`ALL` 还可能用哈希或物化来减少重复计算。
- 以为上拉子查询是无条件的优化：上拉可能把一个表达式带到一个不合适的层级去求值（如外连接空值侧），这时用 `PlaceHolderVar` 把它按原位置计算。
- 以为 `UNION ALL` 一定能展开：无 ORDER/LIMIT/DISTINCT 的简单 UNION ALL 可以（变 appendrel）；UNION（去重）或带 LIMIT 的不能。
- 以为这些改写发生在执行时：不，它们全在规划期对 Query 树的变换；执行器只看到最终的 Plan（SubPlan / InitPlan / 连接节点 / SubqueryScan）。

## 关键取舍


- **源码事实：**`pull_up_sublinks` 只在顶部 qual/可安全插入的位置转换；`convert_ANY_sublink_to_join` 对 `NOT IN` 采取可空性证明，否则返回失败。**架构推论：**宁可保留 SubPlan，也不因忽略 NULL 语义造成结果变化；不受限地拉升会让外连接或 OR/NOT 上下文产生错误的真假/未知值行为。
- **源码事实：**`subselect.c` 对可执行为 InitPlan 的无相关 EXISTS、标量或数组子查询，以 PARAM_EXEC 表示结果；相关子计划携带父参数，而 ANY/ALL 仍需逐外层行检验，可选择哈希或物化。**架构推论：**两种表示分别适合一次求值和逐行依赖；强行统一为 InitPlan 会丢失相关性，统一为逐行 SubPlan 则会增加重复执行成本。

- **保守判定**：不能严格证明等价时就保留 SubPlan；代价是有些其实可以优化的查询仍然跑得慢，但是正确性有保证。
- **把 ANY/EXISTS 变成半/反连接**：让外层能选哈希/合并/嵌套循环半连接，往往比逐行 SubPlan 快得多；代价是实现复杂（NULL、外连接、相关变量的检查）。
- **上拉 FROM 子查询**：多表一起做连接顺序与访问方式选择；代价是列替换、空值标记（nullingrels）与占位表达式，容易出错。
- **不相关的子查询变成 InitPlan**：一次计算而不是每行重算；代价是必须等整个子查询先算完（可能限制流水线）。
- **相关的 SubPlan（含哈希/物化）**：按需执行；代价是可能有重复执行，需要缓存/哈希减少开销。
- **简单 UNION ALL 展开成 appendrel**：每个分支独立优化，最后 Append；代价是不能对整体做某些优化（别名互换等）。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/optimizer/prep/prepjointree.c` | `pull_up_sublinks` | 驱动 qual 中可转换子链接的安全位置搜索 |
| `src/backend/optimizer/prep/prepjointree.c` | `pull_up_subqueries` | 递归尝试合并 FROM 子查询并替换其输出引用 |
| `src/backend/optimizer/plan/subselect.c` | `convert_ANY_sublink_to_join` | 验证 ANY 相关性与空值安全并生成半/反连接 |
| `src/backend/optimizer/plan/subselect.c` | `make_subplan` | 子查询递归规划并选择 SubPlan/InitPlan 表示 |

- `src/backend/optimizer/prep/prepjointree.c`：`pull_up_sublinks`、`pull_up_sublinks_jointree_recurse`、`pull_up_subqueries`、`flatten_simple_union_all`。
- `src/backend/optimizer/plan/subselect.c`：`convert_ANY_sublink_to_join`、`convert_EXISTS_sublink_to_join`、`make_subplan`、`process_sublinks_mutator`、`SS_process_sublinks`。
- `src/backend/optimizer/util/var.c` 与 `joininfo.c`：Var 的替换与连接条件处理。
- `src/include/nodes/primnodes.h`：`SubLink`、`JoinExpr`、`PlaceHolderVar`；`src/include/nodes/pathnodes.h`：`PlannerInfo`、`PlaceHolderInfo`、`AppendRelInfo`。

- `src/backend/optimizer/prep/prepjointree.c`：`pull_up_sublinks`、`pull_up_sublinks_jointree_recurse`、`pull_up_subqueries`、`flatten_simple_union_all`。
- `src/backend/optimizer/plan/subselect.c`：`convert_ANY_sublink_to_join`、`convert_EXISTS_sublink_to_join`、`make_subplan`、`process_sublinks_mutator`、`SS_process_sublinks`。
- `src/backend/optimizer/util/var.c` 与 `joininfo.c`：Var 的替换与连接条件处理。
- `src/include/nodes/primnodes.h`：`SubLink`、`JoinExpr`、`PlaceHolderVar`；`src/include/nodes/pathnodes.h`：`PlannerInfo`、`PlaceHolderInfo`、`AppendRelInfo`。

## 参考



- [PostgreSQL 文档：子查询表达式](https://www.postgresql.org/docs/current/functions-subquery.html) —— EXISTS、IN/ANY 的 SQL 语义
- [PostgreSQL 源码：subselect.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/subselect.c) —— 子计划转换与 InitPlan 构造

- [PostgreSQL 源码：prepjointree.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/prep/prepjointree.c)
- [PostgreSQL 源码：subselect.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/subselect.c)
- [PostgreSQL 源码：prepunion.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/prep/prepunion.c)
- [PostgreSQL 文档：规划器的工作原理](https://www.postgresql.org/docs/current/planner-optimizer.html)

- [PostgreSQL 源码：prepjointree.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/prep/prepjointree.c)
- [PostgreSQL 源码：subselect.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/subselect.c)
- [PostgreSQL 源码：prepunion.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/prep/prepunion.c)
- [PostgreSQL 文档：规划器的工作原理](https://www.postgresql.org/docs/current/planner-optimizer.html)

## 与主核 / AI 的关系


半连接、反连接和子计划是主核 SQL 查询优化常见概念；主核实现需独立核对。暂无直接 AI 对应。

子查询改写是「语义保守、机会激进」的范例：改写能带来巨大的性能提升（尤其是把子链接变成半连接后，可以用哈希半连接一次做完），但每一个改写都必须先通过严格的条件证明它不改变结果。它提醒在自动化决策（例如把用户意图改写成更高效的计划、或把嵌套查询翻译成检索/调用序列）时，可优化的空间往往来自「消除嵌套边界」，而安全边界来自对 NULL、副作用与求值次数这些语义细节的判断。

