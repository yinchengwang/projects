---
project: postgres
feature: node-tree-utilities
page_type: feature
schema_version: 2
refs:
  - path: src/backend/nodes/nodeFuncs.c
    symbols: [exprType, exprTypmod, exprCollation]
  - path: src/backend/nodes/equalfuncs.c
    symbols: [equal]
  - path: src/backend/nodes/copyfuncs.c
    symbols: [copyObjectImpl]
---

# 节点树工具

<figure class="wiki-viz" data-viz="postgres-k04-node-tree-utilities" data-kind="flow-chart" data-title="节点树工具"></figure>

## 一句话职责


节点树工具提供对表达式与查询树按节点类型分派查询、比较、复制和遍历的通用基础设施。

讲 PostgreSQL 的节点树通用工具：exprType/exprTypmod/exprCollation 按 nodeTag 取属性、equal 的结构等价比较、copyObject 的深拷贝、walker/mutator 的遍历改写，以及由 gen_node_support.pl 生成的代码。

## 先讲个场景

PostgreSQL 内部到处是一棵棵「节点树」：解析器产出 raw parse tree，语义分析产出 `Query` 树，规划器产出 `PlannedStmt` 树，执行器按计划节点执行。这些树里的节点是多态的：一个表达式可能是 `Var`、`Const`、`OpExpr`、`FuncExpr`、`SubLink`…… 而很多操作要「对任何表达式」做同一件事：取它的结果类型（`exprType`）、判断两个表达式是不是一样（`equal`）、复制一份好改写（`copyObject`）、遍历所有子节点找某个东西（`expression_tree_walker`）、或者改掉某些节点（`expression_tree_mutator`）。

这些通用工具集中在 `src/backend/nodes/` 里。它们的共同实现模式是：用 `switch (nodeTag(node))` 分派到每个节点类型的专门处理 —— `exprType` 对 `Var` 取 `vartype`、对 `Const` 取 `consttype`、对 `Param` 取 `paramtype`…… 而 `equal` 与 `copyObject` 的 switch 代码甚至不是手写的，而是由 `gen_node_support.pl` 从节点头文件的结构体定义生成（字段上的 `pg_node_attr` 注解决定哪些字段参与比较/拷贝/输出）。

这套工具不定义语义：它们不知道「这个节点是什么意思」，只机械地按节点种类读取字段或递归子字段。遇到未处理的 tag 或者「还没变换的 raw 树」就 `elog(ERROR)`，而不是猜一个结果。

## 数据结构长什么样



### 「节点树」的共同前提

所有节点都以 `Node` 为头（`NodeTag type` 字段），`nodeTag(node)` 就是读这个字段。节点类型在一个大枚举（`NodeTag`，在 `nodes/nodetags.h` 生成）里：`T_Var`、`T_Const`、`T_OpExpr`、`T_SelectStmt`、`T_Query`、`T_List`…… `Expression` 是节点的一个子类（`Var`、`Const`、`OpExpr` 等都属于表达式）。`List` 是特殊的节点：`type`（`T_List`/`T_IntList`/`T_OidList`/`T_XidList`）、`length`、`elements`（对 `List` 是 `ListCell *` 数组，每个 cell 有 `ptr_value`/`int_value`/`oid_value` 等联合）。`Node` 指针的约定：节点用 `makeNode(TypeName)` 分配（在 `CurrentMemoryContext` 里），由 `palloc` 分配。

### `Node` 属性：`exprType` 依赖的「每种节点的结果类型」

`exprType` 的分支实际上是一张「每个节点类型 → 它的结果类型从哪个字段来」的表：`Var.vartype`、`Const.consttype`、`Param.paramtype`、`OpExpr.opresulttype`、`FuncExpr.funcresulttype`、`WindowFunc.winfuncresulttype`、`Aggref.aggtype`、`CoerceViaIO.resulttype`、`RelabelType.resulttype`、`ArrayCoerceExpr.resulttype`、`NullIfExpr.opresulttype`、`CaseExpr.casetype`（或从 default 推）、`CoalesceExpr.coalescetype`、`MinMaxExpr.minmaxtype`、`RowExpr.row_typeid`、`ArrayExpr.array_typeid`、`ConvertRowtypeExpr.resulttype`、`SubLink`（从子查询首目标列取）等。`exprTypmod`、`exprCollation` 也是同样形式的表。理解这一点有助于明白：新增一种表达式节点时，必须在这几张表里为它添加分支，否则用到它的查询在取类型时就会 `elog(ERROR)`。

### `List` 的几种形态与 `ListCell`

`List` 在 PostgreSQL 里同时承担「指针列表」与「值列表」两种角色，靠 `List.type` 区分：`T_List` 的元素是 `void *`（`ListCell.ptr_value`），`T_IntList` 的元素是 `int`（`int_value`），`T_OidList` 的元素是 `Oid`（`oid_value`），新版本还有 `T_XidList`。`ListCell` 是一个联合体（union），每个 cell 既能存指针也能存整数；`List.length` 是元素个数，`elements` 指向 `ListCell` 数组（构造时连续分配）。`list_make1`/`list_make2`/`list_make3` 是常用的小列表构造器，通常从 `list_make1` 起步再 `lappend`；`list_concat`、`list_delete`、`list_member` 等是列表工具。`List` 本身也是一个 `Node`（`T_List`），所以可以把列表当节点传给 `equal`/`copyObject`/walker。

### `pg_node_attr`：字段上的「参与哪些操作」注解

节点头文件里的结构体用 `pg_node_attr(...)` 标注字段或整个结构体的特殊处理：例如 `pg_node_attr(equal_ignore)` 表示该字段不参与 `equal` 比较（`location`、`CoercionForm` 就是如此），`pg_node_attr(custom_copy_equal)` 表示该节点需要手写的 `_copy`/`_equal`，`pg_node_attr(no_query_jumble)` 表示不参与查询指纹，`pg_node_attr(read_write_ignore)` 表示不参与序列化。这些注解由 `gen_node_support.pl` 解析，生成的代码据此决定「要不要比较这个字段」。所以「哪些字段参与比较」是**写进头文件**的，而不是散落在生成代码里 —— 这对维护（新增字段时想清楚它是否该参与比较）很有帮助。

### `Expr`、`ExprState` 与 `Plan`：节点树的几个层次

节点树有三个主要层次：**表达式节点**（`Expr` 的子类：`Var`/`Const`/`OpExpr`/`FuncExpr`/`SubLink`…，在 `primnodes.h`）、**查询节点**（`Query` 及其子结构 `RangeTblEntry`/`TargetEntry`/`FromExpr`/`JoinExpr`…，在 `parsenodes.h`）、**计划节点**（`PlannedStmt` 及各种 `Plan` 子类与 `PlanState`，在 `plannodes.h`/`execnodes.h`）。`expression_tree_walker` 处理第一层；`query_tree_walker` 处理第二层并递归其表达式；而执行器有自己的 `ExecInitNode`/`ExecProcNode` 机制按计划节点走。`execExpr.c` 还会把表达式编译成 `ExprState`（字节码式的步骤列表），这与「节点树」是同一语义的两种表示。

### `ExtensibleNode` 与「第三方节点」

扩展可以在自己的模块里定义新的节点类型（`ExtensibleNode`）：它有一个 `NodeTag`（由 `ExtensibleNodeMethods` 注册），以及一个指向 `ExtensibleNodeMethods` 的指针（含 `nodeToString`/`stringToNode`/`copyObject`/`equal` 等钩子）。这些节点不参与 `gen_node_support.pl` 生成的代码，而是通过钩子完成比较/拷贝/序列化 —— 所以「switch 必须覆盖所有 tag」的说法对内置节点成立，对扩展节点则有专门的兜底路径（`equal`/`copyObject` 遇到 `T_ExtensibleNode` 时调它的钩子）。在 `exprType` 之类「语义相关」的函数里，扩展节点通常不被支持（会 `elog(ERROR)`），因为它们的语义只有扩展自己知道。

## 机制是什么



PostgreSQL 的表达式与查询是多态节点树：同一个“表达式”可能是 `Var`、`Const`、`OpExpr`、`FuncExpr` 或 `SubLink`。`exprType`/`exprTypmod`/`exprCollation` 用 `switch (nodeTag(expr))` 把三种类型属性从对应节点的字段中提取出来，调用者无需知道具体节点种类。`equal` 判断两棵树结构等价，`copyObjectImpl` 产生深拷贝。此外 `nodeFuncs.c` 还承载 `expression_tree_walker`/`query_tree_walker` 与 `expression_tree_mutator` 家族，让上层只写回调就能遍历整棵树。

边界：这些工具不定义语义，不校验类型合法性，也不做优化。它们依赖节点种类齐全的 switch 分支，遇到未处理的 tag 直接 `elog(ERROR)`；不保证未解析即 raw parse tree 的语义，例如对标量 `SubLink` 取类型时会检查子查询是否已变换。

这些工具的共同前提是「**多态节点树**」：一个 `Node *` 指向什么，由它的 `NodeTag` 决定，而所有节点共享 `NodeTag type` 这个前缀（`nodeTag()` 就是读它）。工具们用 `switch (nodeTag(node))` 分派：`exprType` 等三兄弟是「按 tag 取结果属性」（每类节点从自己哪个字段取类型/typmod/collation）；`equal` 是「按 tag 比较所有参与比较的字段」；`copyObject` 是「按 tag 分配新节点并递归拷贝子节点」；`expression_tree_walker`/`mutator` 是「按 tag 递归子节点并调用用户的回调」。它们都**不定义语义**，也不校验类型是否合法：遇到未处理的 tag 就 `elog(ERROR)`，而对「未变换的 raw 树取 SubLink 类型」这类情形也明确报错，而不是猜一个结果。

为什么要有 `exprType` 这样的「按节点类型取属性」的函数？因为表达式在语义分析后是**多态**的：`a + 1` 是 `OpExpr`、`lower(a)` 是 `FuncExpr`、`a` 是 `Var`、`1` 是 `Const`、`(SELECT max(x) FROM t)` 是 `SubLink` —— 而规划器与执行器在很多地方只关心「这个表达式的**结果类型**是什么」（要不要加类型转换、结果放哪个类型、是否要按 collation 比较）。`exprType`/`exprTypmod`/`exprCollation` 把「从节点里找出结果类型」这件事封装起来，让调用者不用写 `switch`。同样的道理适用于 `equal`（结构等价判断）、`copyObject`（深拷贝）、walker/mutator（遍历与改写）：这些都是对「任意节点树」的通用操作，实现一次、到处复用。代价是：**新增节点类型时必须在这些工具里加上对应分支**（`exprType` 手写、`equal`/`copy` 由生成器从结构体生成），否则用到它的地方会 `elog(ERROR)`。

## 怎么实现的



1. `exprType` 先处理 NULL 返回 `InvalidOid`，再按 `nodeTag` 分支：`Var` 取 `vartype`、`Const` 取 `consttype`、`Param` 取 `paramtype`；`GroupingFunc` 与 `BoolExpr`、`ScalarArrayOpExpr` 直接返回 `BOOLOID`/`INT4OID` 这类固定结果类型。
2. 对标量或数组 `SubLink`，`exprType` 取子查询首目标列的表达式类型，数组形式再经 `get_promoted_array_type` 提升为数组类型；若子查询尚未变换则 `elog(ERROR)`，防止从 raw 树误取类型。
3. `exprTypmod` 对 `NullIfExpr` 取第一参数 typmod、对 `CollateExpr` 透传到参数；对 `FuncExpr` 先用 `exprIsLengthCoercion` 判断是否为长度强制函数，是则用其第二个 `int4` 常量参数作为结果 typmod，否则返回 -1 表示不可知。`CaseExpr` 只有在 default 与各分支类型、typmod 全部一致时才返回该 typmod。
4. `exprCollation` 平行地从各节点取结果 collation；注释特别指出 `inputcollid` 是函数输入的统一 collation，可能不同于结果 collation，例如可排序与不可排序类型互换时两者不同。布尔结果节点（`BoolExpr`、`ScalarArrayOpExpr`）返回 `InvalidOid`。
5. `equal` 先做指针相等、NULL、`nodeTag` 相等三项快速判定，再经 `check_stack_depth` 后按 tag 分派到生成的 `equalfuncs.switch.c`；`List` 分支单独实现，先比 `type`/`length`，再逐元素递归。`Const` 比较走 `_equalConst`：先比类型/typmod/collation 等标量字段，若 `constisnull` 则所有同类型的 NULL 常量视作相等，否则用 `datumIsEqual`。
6. `copyObjectImpl` 对 NULL 返回 NULL，`check_stack_depth` 后按 tag 分派到 `copyfuncs.switch.c`；`List` 用 `list_copy_deep` 深拷贝，`IntList`/`OidList`/`XidList` 只需 `list_copy` 浅拷贝，因为元素本身是值而非指针。
7. 比较与复制都刻意不复制也不比较 `location` 与 `CoercionForm`，源码中把对应宏定义为空操作，使仅因写法位置不同的等价表达式被视为相等。遍历/替换则通过 `expression_tree_walker_impl` 与 `expression_tree_mutator_impl` 按 tag 递归子节点，回调返回 true 即可提前中止。

实现上的要点：**代码生成**。`equal`/`copyObject`/`nodeToString`/`stringToNode` 的逐节点代码由 `gen_node_support.pl` 从节点头文件（`primnodes.h`、`parsenodes.h`、`nodes.h` 等）的结构体定义生成（字段上的 `pg_node_attr` 注解决定参与哪些操作，例如 `location` 与 `CoercionForm` 不参与比较）。`exprType`/`exprTypmod`/`exprCollation` 则需要手写分支（从类型、typmod、collation 字段取值的「逻辑」各不相同）。**`equal` 的快速路径**：先比较指针是否相等（同一节点直接等）、再处理 NULL、再比 `nodeTag`；之后才逐字段。**`copyObject` 的深浅**：普通 `List` 用 `list_copy_deep`；`IntList`/`OidList`/`XidList` 的元素是值，因此 `list_copy` 浅拷贝就够。**walker 的提前中止**：回调返回 `true` 就停止遍历并向上返回 `true`，适合「查找是否存在 / 找到第一个就够」的用法。**mutator**：回调返回「可能被替换的新节点」，调用者通常先 `copyObject` 再 mutate，避免污染原树。**栈深度**：比较、拷贝、遍历这类递归函数入口都会 `check_stack_depth()`，树很深时提前报错而不是栈溢出。

再补几处实现细节：**`exprType` 的固定结果类型节点**：`BoolExpr`（`AND`/`OR`/`NOT`）结果是 `BOOLOID`，`ScalarArrayOpExpr`（`x = ANY(arr)`）结果是 `BOOLOID`，`GroupingFunc` 是 `INT4OID`，`NullTest`/`BooleanTest` 是 `BOOLOID`，`CoerceToDomain` 取 `resulttype`，`XmlExpr` 取 `type`，`JsonValueExpr` 之类新节点各取自己的字段；还有 `RowCompareExpr`（`row(a,b) < row(c,d)`）结果也是 `BOOLOID`。**`exprTypmod` 的 `-1`**：表示「类型修饰未知/不适用」（例如 `text` 没有 typmod，`numeric` 没有指定精度），调用者据此判断是否需要做长度检查。**`exprCollation` 的 `InvalidOid`**：不可排序的类型（如 `int4`）的结果 collation 是 `InvalidOid`；`exprInputCollation` 则给出「函数输入的 collation」（对 `lower(text)` 之类的函数，输入 collation 来自参数）。**walker 的 `query_tree_walker` flags**：`QTW_EXAMINE_RTES_BEFORE`、`QTW_EXAMINE_RTES_AFTER`、`QTW_DONT_COPY_QUERY`、`QTW_IGNORE_RT_SUBQUERIES`、`QTW_IGNORE_CTE_SUBQUERIES`、`QTW_IGNORE_JOINALIASES`、`QTW_EXAMINE_SORTGROUP` 等，让调用者决定要不要走进子查询、要不要看 RTEs。

## 一次操作里数据怎么变


看一次 `copyObject` + `mutator` 的组合：假设某个优化想「把 `WHERE a = 1` 里的 `a`（一个 `Var`）改指同一张表的另一个列号」。

代码通常是：`newtree = copyObject(whereClause);` 然后 `newtree = (Node *) expression_tree_mutator(newtree, replace_var_mutator, &ctx);`。`copyObject` 遍历这棵 `OpExpr`：它由 `copyObjectImpl` 按 tag 分派到 `_copyOpExpr`（由生成器写出）：分配一个新 `OpExpr`，递归 `copyObject` 它的 `args`（一个 `List`，于是 `list_copy_deep` 逐元素递归，`Const` 走 `_copyConst`、`Var` 走 `_copyVar`），其余 `opno`/`opresulttype` 等标量字段直接赋值；`location` 也照抄（复制不忽略位置，只是比较忽略）。得到的树与原树不共享任何节点 —— 之后可以放心地原地改。

`expression_tree_mutator(newtree, mutator, &ctx)` 递归这棵新树：遇到 `OpExpr` 时先递归它的 `args`，再调用户的 `mutator(node, ctx)`；用户的回调检查 `IsA(node, Var)` 且 `varattno == a 的列号`，就 `palloc` 一个新的 `Var`、把 `varattno` 改成目标列并返回它；否则原样返回 `node`。mutator 把这个返回节点作为 `OpExpr` 的新 `args` 成员。最终得到一个与原来结构相同、只有那个 `Var` 改了指的新 `OpExpr`。整个过程不触碰原树，也不需要用户写任何 `switch` —— 遍历与重建由 `expression_tree_mutator_impl` 生成代码完成。

如果用户忘了 `copyObject` 直接 mutator：`mutator` 的语义是「构造新节点并返回」，它通常不会原地改传入的节点（用户回调若不 `palloc` 而直接改 `varattno`，那才会污染原树）—— 所以文档化约定是：回调不应原地修改入参，而应返回新节点或原节点。

### 再看一段：`expression_tree_walker` 找「有没有 volatile 函数」

一个典型用例是判断某个表达式是否包含 volatile 函数（这决定它能不能在索引表达式里、能不能常量折叠）。调用者写一个回调：`bool contain_volatile_functions_walker(Node *node, void *context)`，里面用 `exprType` 之类的工具判断「若 node 是 FuncExpr 且 `func_volatile(funcid) == PROVOLATILE_VOLATILE` 就 `return true`」，否则返回 `false` 让 walker 继续。整个函数体就是：`return expression_tree_walker(node, contain_volatile_functions_walker, context);`。`expression_tree_walker` 按 `nodeTag(node)` 分派：对 `OpExpr` 递归 `args` 这个 `List`，对 `FuncExpr` 递归 `args`，对 `Var`/`Const` 直接返回 `false`（没有子节点）。一旦某个 `FuncExpr` 命中，回调返回 `true`，每一层递归看到 `true` 就立即向上返回 `true`，遍历提前结束。

### `copyObject` 在 `parse_analyze` 里的一次使用

语义分析在 `transformInsertStmt` 处理 `INSERT ... SELECT` 时往往要「把 `SELECT` 的 targetlist 拿一份副本」去做类型转换与默认值处理 —— 若直接改原 `SELECT` 的 targetlist，可能影响同一个查询里其它地方对它的引用。`copyObject` 给出独立的副本，之后对副本的改写不会影响原树。这个过程里 `copyObject` 走生成的 `_copyQuery`（复制 `rtable` 里的每个 `RangeTblEntry`、`targetList` 的每个 `TargetEntry`…），是「默认深拷贝」的一个典型应用。

## 边界与常见误解


- **误解：`exprType` 能对任意节点取类型。** 未知 tag 会 `elog(ERROR)`；对 raw 树里的标量 `SubLink` 取类型也会 `elog(ERROR)`（子查询尚未变换，取首目标列类型没有意义）。
- **误解：`equal` 比较一切。** 它忽略 `location` 与 `CoercionForm`，对 `Const` 的 NULL 按类型视为相等；它比的是「结构等价」，不是字节相同。
- **误解：`copyObject` 是浅拷贝。** 它是深拷贝（除了 `IntList`/`OidList`/`XidList` 这种元素是值的列表）；目的是给调用者一份可安全修改的副本。
- **误解：walker 只能遍历表达式。** 还有 `query_tree_walker`（遍历整个 `Query`）、`query_or_expression_tree_walker`（二者合一）与 `raw_expression_tree_walker`（处理 raw 树）。
- **误解：这些 switch 都是手写的。** 多数（equal/copy/out/read）由 `gen_node_support.pl` 从节点头文件生成；但 `exprType` 这种「从哪个字段取类型」的逻辑仍需在 `nodeFuncs.c` 里手写分支。
- **边界**：这些工具不定义语义、不校验合法性、也不做优化；每个节点「是什么意思」由各自机制页解释。

- **误解：walker 会走进子查询。** 取决于 `flags`：默认 `query_tree_walker` 会处理子查询，但 `QTW_IGNORE_RT_SUBQUERIES` 等可以跳过；`expression_tree_walker` 遇到 `SubLink` 时只看它的 `testexpr`（若有）而不会去遍历子查询内部的 `Query`（那要调用者自己做或用 `query_or_expression_tree_walker`）。
- **边界**：`nodeFuncs.c` 之外还有 `nodes/readfuncs.c`、`outfuncs.c`（`nodeToString`/`stringToNode` 的序列化，也由生成器生成），属于同一族「节点树的机械操作」。

## 关键取舍


- **源码事实：**`location` 与 `CoercionForm` 在 `equal` 中被显式忽略，`Const` 的所有 NULL 值按类型视为相等。**架构推论：**这让“结构等价”与源码位置解耦，便于把不同来源的等价表达式匹配起来；若比较位置，同一子句的不同书写位置将被判为不等，影响常量表达式缓存与去重。
- **源码事实：**`copyObjectImpl` 对 `IntList`/`OidList`/`XidList` 只做浅拷贝，其余 `List` 用 `list_copy_deep`。**架构推论：**按元素是否为指针区分拷贝深度，避免为标量元素做无意义递归；若一律深拷贝，开销与内存都会上升，若一律浅拷贝则共享节点树会被后续原地改写污染。
- **源码事实：**所有属性提取都依赖穷举 tag 的 switch，遇到未知 tag 直接报错。**架构推论：**放弃对第三方自定义节点的透明支持（`ExtensibleNode` 另有专门的比较/复制钩子），换取编译期可见的完整覆盖；若改为反射式字段查找，通用性提高但每节点访问都会付出查找成本。

- **源码事实：`location` 与 `CoercionForm` 在 `equal` 中被显式忽略，`Const` 的所有 NULL 值按类型视为相等。** 架构推论：让「结构等价」与源码位置解耦，便于把不同来源的等价表达式匹配起来；若比较位置，同一子句的不同书写位置会被判为不等，影响常量表达式缓存与去重。
- **源码事实：`copyObjectImpl` 对 `IntList`/`OidList`/`XidList` 只做浅拷贝，其余 `List` 用 `list_copy_deep`。** 架构推论：按元素是否为指针区分拷贝深度，避免为标量元素做无意义递归；若一律深拷贝，开销与内存都会上升，若一律浅拷贝则共享节点树会被后续原地改写污染。
- **源码事实：所有属性提取都依赖穷举 tag 的 switch，遇到未知 tag 直接报错。** 架构推论：放弃对第三方自定义节点的透明支持（`ExtensibleNode` 另有专门的比较/复制钩子），换取编译期可见的完整覆盖；若改为反射式字段查找，通用性提高但每节点访问都会付出查找成本。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/nodes/nodeFuncs.c` | `exprType` | 按节点种类返回结果类型 OID，含 SubLink 首列提升 |
| `src/backend/nodes/nodeFuncs.c` | `exprTypmod` | 返回可确定的 typmod，含长度强制函数识别 |
| `src/backend/nodes/nodeFuncs.c` | `exprCollation` | 返回结果 collation，并区分输入 collation |
| `src/backend/nodes/equalfuncs.c` | `equal` | 结构等价比较入口，忽略位置与强制形式字段 |
| `src/backend/nodes/copyfuncs.c` | `copyObjectImpl` | 深拷贝节点树/列表，对标量列表走浅拷贝 |

- `src/backend/nodes/nodeFuncs.c`：`exprType`、`exprTypmod`、`exprCollation`、`exprInputCollation`、`expression_tree_walker`、`expression_tree_mutator`、`query_tree_walker`、`query_or_expression_tree_walker`、`raw_expression_tree_walker` 等。
- `src/backend/nodes/equalfuncs.c` 及生成的 `*switch.c`：`equal`、`_equalConst` 等。
- `src/backend/nodes/copyfuncs.c` 及生成的 `*switch.c`：`copyObjectImpl`、`_copyConst`、`_copyList` 等。
- `src/backend/nodes/nodeFuncs.h` / `src/include/nodes/nodes.h`（`NodeTag`）、`src/backend/nodes/gen_node_support.pl`（生成器）。
- `src/backend/nodes/list.c`：`list_copy_deep`、`list_make1` 等。

## 参考

- [PostgreSQL 文档：查询树](https://www.postgresql.org/docs/current/querytree.html) —— 查询树与节点表示在实现中的位置
- [PostgreSQL 源码：nodeFuncs.c](https://github.com/postgres/postgres/blob/master/src/backend/nodes/nodeFuncs.c) —— 表达式属性提取与遍历实现
- [PostgreSQL 源码头文件：nodes.h](https://github.com/postgres/postgres/blob/master/src/include/nodes/nodes.h) —— 节点标签与 `copyObject`/`equal` 的对外声明

## 与主核 / AI 的关系


“多态节点 + 按 tag 分派”的组织方式可作主核 AST/表达式表示的对照；walkers/mutators 的回调约定也值得借鉴。暂无直接 AI 对应。

「多态节点树 + 按 tag 分派的通用工具」是编译器与数据库里非常常见的模式。值得借鉴的是：用代码生成保证「新增节点时所有 switch 都覆盖到」（而不是靠人手工同步）；把「结构等价」定义成与源码位置无关（`location` 忽略、NULL 常量等价），让缓存/匹配/去重得以工作；以及工具只做机械操作、语义归各节点。对自研内核的启发是：一旦表达式是多态的，尽早建立一组通用的「取类型 / 比较 / 拷贝 / 遍历 / 改写」设施，比在每个地方手写 switch 要可靠得多。

