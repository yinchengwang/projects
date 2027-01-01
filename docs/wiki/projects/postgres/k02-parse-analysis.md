---
project: postgres
feature: parse-analysis
page_type: feature
schema_version: 2
refs:
  - path: src/backend/parser/analyze.c
    symbols: [parse_analyze_fixedparams, transformStmt]
  - path: src/backend/parser/parse_expr.c
    symbols: [transformExpr]
  - path: src/backend/parser/parse_clause.c
    symbols: [transformFromClause, transformWhereClause]
---

# SQL 语义分析

<figure class="wiki-viz" data-viz="postgres-k02-parse-analysis" data-kind="flow-chart" data-title="SQL 语义分析"></figure>

## 一句话职责


语义分析把 raw parse tree 补全为带类型、关系编号和权限信息的 `Query` 树。

讲 SQL 语义分析：parse_analyze_fixedparams 建 ParseState 并把 raw tree 变成 Query 树、transformStmt 的可优化/工具分派、范围表与命名空间、transformExpr 的表达式变换与类型推断、锁与权限记录的边界。

## 先讲个场景

语法分析产出的树只有名字：`RangeVar` 里的表名 `t`、`A_Expr` 里的操作符名字 `>`、`ColumnRef` 里的列名 `a`。语义分析要做的是把这些名字解析成内核里的真实对象 —— 表变成 `pg_class` 的一行（OID）、列变成「哪张表的第几列」（`Var` 节点，带 `rtindex` 和列号）、操作符变成 `pg_operator` 的 OID（`OpExpr`），并且推断每个表达式的类型、在需要时插入隐式类型转换。

这一步的入口是 `parse_analyze_fixedparams`。它创建一个 `ParseState`（本次分析的状态：范围表、命名空间、目标表、表达式上下文……），然后 `transformTopLevelStmt` → `transformStmt` 按语句类型分派。`SELECT`/`INSERT`/`UPDATE`/`DELETE` 这些「可优化语句」走完整的变换；而 `CREATE TABLE`、`SET` 之类的工具语句只被包进一个 `CMD_UTILITY` 的 `Query` 外壳 —— 源码注释说明了原因：工具命令在分析阶段不加锁，因为无法保证执行时还持有它。

一个值得体会的细节是 `LATERAL` 的处理：`FROM` 子句从左到右处理每一项，新加进来的项在全部处理完之前「只对 LATERAL 可见」，处理完才统一放开 —— 这就保证了 `LATERAL` 只能引用左侧的项，前向引用被天然挡住。另一个是锁：目标表在分析阶段就用 `setTargetTable` 打开并加锁，锁一直持到事务结束，让重写、规划、执行三个阶段看到的表结构保持一致。

## 数据结构长什么样



### `Query`：分析的产出

`Query` 是语义分析的最终产物，也是后续（重写、规划）的输入。它的主要字段：`commandType`（`CMD_SELECT`/`CMD_INSERT`/`CMD_UPDATE`/`CMD_DELETE`/`CMD_MERGE`/`CMD_UTILITY`/…）、`querySource`（`QSRC_ORIGINAL`/`QSRC_PARSER`/`QSRC_VIEW`/`QSRC_INSTEAD_RULE` 等，标识这条查询是从哪来的）、`canSetTag`、`rtable`（`RangeTblEntry` 的列表）、`jointree`（`FromExpr`/`JoinExpr` 构成的连接树，含 `quals`）、`targetList`（`TargetEntry` 列表：`resno`、`resjunk`、`expr`、`ressortgroupref`…）、`whereClause`、`groupClause`、`groupDistinct`、`havingQual`、`windowClause`、`distinctClause`、`sortClause`、`limitOffset`/`limitCount`、`rowMarks`（`FOR UPDATE` 等）、`withCheckOptions`、`hasAggs`、`hasWindowFuncs`、`hasSubLinks`、`hasTargetSRFs`、`hasDistinctOn`、`override`、`constraintDeps` 等。

### `RangeTblEntry` 与 `ParseNamespaceItem`

`RangeTblEntry`（RTE）描述 FROM 子句里的一个「范围表项」：`rtekind` 是类型（`RTE_RELATION` 表、`RTE_SUBQUERY` 子查询、`RTE_FUNCTION` 函数、`RTE_JOIN` 连接、`RTE_VALUES`、`RTE_CTE` 等）。对表而言有 `relid`、`alias`（`Alias`：`aliasname` 与 `colnames`）、`eref`（`Alias`，展开后的列名）、`inh`（是否包含子表）、`inhs`（要展开的继承子表 OID 列表）；权限位 `selectedCols`、`insertedCols`、`updatedCols`（位图集，记录这条语句会用到哪些列）—— 这些就是「所需权限的记录」。`ParseNamespaceItem` 是 `ParseState` 命名空间里的项：`p_names`（它提供的名字，如 `RangeVar` 或别名）、`p_rte`（对应 RTE）、`p_rel_visible`（这个名字能否作为表名引用）、`p_cols_visible`（能否引用它的列）、`p_lateral_only`/`p_lateral_ok`（LATERAL 可见性）、`p_perminfo`（权限信息）、`p_nscolumns`（列信息）。

### `ParseState` 的关键字段

`ParseState` 的前面是父指针 `p_parent`（子查询分析时用）；`p_cmd_type` 与 `p_expr_kind` 记录命令类型和「正在分析的表达式在哪个子句」；`p_rtable`、`p_joins`、`p_join_list`、`p_namespace`、`p_target_relation`、`p_target_nsitem`、`p_target_rangetblentry`；`p_hasAggs`/`p_hasWindowFuncs`/`p_hasSubLinks`/`p_hasTargetSRFs`；`p_next_resno`；`p_lateral_active`；`p_paramref_hook`/`p_coerce_param_hook`（参数类型推断的钩子，SPI 等可替换）；`p_sourcetext`（源文本）与 `p_queryEnv`。

### 表达式节点：从名字到可执行形式

`transformExpr` 的产出是一组「已解析」的表达式节点，它们和执行器看到的完全一样：`Var`（对某张范围表某一列的引用：`varno`、`varattno`、`vartype`、`vartypmod`、`varcollid`、`varlevelsup`；`varlevelsup > 0` 表示引用外层的列，即相关子查询）、`Const`（常量：`consttype`、`constvalue`、`constisnull`、`constcollid`、`constbyval`）、`Param`（`$n` 参数：`paramid`、`paramtype`）、`OpExpr`（操作符调用：`opno`、`opfuncid`、`opresulttype`、`opcollid`、`args`、`inputcollid`）、`FuncExpr`（函数调用：`funcid`、`funcresulttype`、`funcretset`、`funcformat`、`args`）、`BoolExpr`（AND/OR/NOT）、`NullTest`、`BooleanTest`、`RelabelType`（二进制兼容的类型重标）、`CoerceViaIO`/`FuncExpr`（隐式转换）、`CaseExpr`（带 `CaseWhen` 列表）、`CoalesceExpr`、`SubLink`（`subLinkType`：EXISTS/ALL/ANY/EXPR/ARRAY/MULTIEXPR）、`RowExpr`、`ArrayExpr`、`NullIfExpr`、`SQLValueFunction`、`GroupingFunc`、`WindowFunc` 等。这些节点全部定义在 `primnodes.h`。

### `TargetEntry` 与 `resjunk`

目标列表的每一项是 `TargetEntry`：`expr`（表达式）、`resno`（结果列号，从 1 起）、`resname`（列名/别名）、`ressortgroupref`（它被哪个 `ORDER BY`/`GROUP BY` 项引用）、`resorigtbl`/`resorigcol`（这一列最初来自哪张表的哪一列，供 `ORDER BY` 位置解析与权限追查）、`resjunk`（是否「垃圾」列：不输出给客户端、仅供内部使用，例如 `ORDER BY` 用到了但 `SELECT` 没列出的列）。理解 `resjunk` 对于解释「为什么一个 `SELECT` 的 `targetList` 里可能有比输出列更多的项」很关键。

### `ParseState` 与父指针做相关子查询

子查询分析通过 `parse_sub_analyze` 新建一个 `ParseState`，其 `p_parent` 指向外层。`transformColumnRef` 在一个 `ParseState` 的命名空间里找不到名字时，会沿 `p_parent` 往上找；找到的列会成为 `Var` 但 `varlevelsup` 加一（表示「向上跳一层」）。这就是相关子查询的表示方式：执行器按 `varlevelsup` 到外层行的位置取值。此外 `p_rtable` 在分析子查询时是共享的（子 `ParseState` 沿用上层的 `p_rtable` 指针），因此所有范围的 `rtindex` 在一个 Query 内唯一。

### `transformStmt` 的返回：`Query` 的两种形态

`Query` 有两种形态：可优化语句的「完整 Query」（有 `rtable`、`jointree`、`targetList` 等）与工具语句的「外壳 Query」（只有 `commandType = CMD_UTILITY` 与 `utilityStmt`）。后者 `rtable` 是 `NIL`，`jointree` 为 NULL，`hasAggs` 等标志一律假。`querySource` 用来区分这条 Query 是从原始语句来的（`QSRC_ORIGINAL`）、从视图展开来的（`QSRC_VIEW`）还是从重写规则来的（`QSRC_INSTEAD_RULE` 等），后续阶段（尤其重写）据此决定能做什么。`canSetTag` 表示这条 Query 执行后是否要报告命令标签（simple 查询里最后一个能设置标签的语句会发出 `CommandComplete`）。

## 机制是什么



`parse_analyze_fixedparams` 是带已知参数类型的分析入口：它创建 `ParseState`、登记 `$n` 参数类型、调用 `transformTopLevelStmt`，最后计算 query id、触发 `post_parse_analyze_hook` 并上报统计。`ParseState` 在这次分析内持有 rtable、namespace、joinlist、目标表关系等状态，同一 `ParseState` 的子层级由 `parse_sub_analyze` 以父子关系建立。

`transformStmt` 按节点类型分派：SELECT/INSERT/UPDATE/DELETE/MERGE 等可优化语句走完整变换，工具类语句只被包进 `CMD_UTILITY` 的 `Query` 外壳。边界在于它只确定语义与结构，不做规则改写、不做规划、不生成路径；权限检查在此仅记录所需权限位，实际校验在执行阶段。它也不是表达式求值器。

语义分析（parse analysis）是「把语法树变成 Query 树」的一步：`parse_analyze*` 系列函数（`_fixedparams` 已知参数类型、`_varparams` 参数类型未知需推断）创建一个 `ParseState`，交给 `transformTopLevelStmt`/`transformStmt` 递归分派。对可优化语句，各 `transformXxxStmt` 建立范围表（`rtable`）、命名空间（`p_namespace`）、连接树（`jointree`）与目标表，并把每个表达式经 `transformExpr` 转成执行器可用的节点（`Var`、`Const`、`OpExpr`、`FuncExpr`…），期间完成名字解析（访问 `pg_class`/`pg_operator`/`pg_proc`）与类型推断。对工具语句，只生成一个 `CMD_UTILITY` 的 `Query` 外壳 —— 注释说明这是因为工具命令在执行前难以保证还持有分析阶段加的锁。分析阶段取得的表锁（`AccessShareLock`、`setTargetTable` 的 `RowExclusiveLock`）一直持到事务结束，让重写、规划、执行三个阶段看到一致的表结构。

语义分析处理的对象是三种名字：**表名**（`RangeVar` → 查 `pg_class`/`pg_namespace` 找关系 OID，检查它是普通表/视图/外表等，建立 `RangeTblEntry`）、**列名**（`ColumnRef` → 在 `p_namespace` 里找，先找表别名、再找列，支持 `*` 的展开 `expandNSItemVars`）、**函数与操作符名**（`FuncCall`/`A_Expr` → 查 `pg_proc`/`pg_operator`，按参数类型做重载解析，必要时插入隐式转换）。此外还有少量「关键字语法」：`CASE`、`COALESCE`、`NULLIF`、`CAST`、`EXISTS`、`IN`、`BETWEEN`、`LIKE`、`IS NULL`、`ANY/ALL`、数组构造、行构造 —— 它们各自对应一个变换函数并产出相应的节点。语义分析还要推断类型（`exprType`/`exprTypmod`/`exprCollation`），这一组自动推导函数让每个新节点都能算出结果类型；推断失败或类型不匹配就报错（如 `operator does not exist: text > integer`）。

## 怎么实现的



1. `parse_analyze_fixedparams` 建立 `pstate`、设置 `p_sourcetext`，若有参数则 `setup_parse_fixed_parameters` 登记类型；`p_queryEnv` 携带查询环境。
2. `transformTopLevelStmt` 先尝试 `transformOptionalSelectInto`（把顶层 `SELECT ... INTO` 转成 `CreateTableAsStmt`），再进入 `transformStmt` 递归分派，回填 `stmt_location` 与 `stmt_len`。
3. `transformStmt` 对可优化语句调用各自 `transformXxxStmt`；MERGE、VALUES、集合操作、`DECLARE CURSOR`、`EXPLAIN`、`CREATE TABLE AS`、`CALL` 单独处理；其余语句生成 `CMD_UTILITY` 外壳。返回后统一设置 `querySource = QSRC_ORIGINAL` 与 `canSetTag = true`。
4. `transformFromClause` 从左到右处理 FROM 项，每项经 `transformFromClauseItem` 加入 rtable 并产生 namespace 项；处理时先把新项标为仅 LATERAL 可见，全部处理完再统一放开可见性，从而保证 LATERAL 只能引用左侧项。
5. `transformWhereClause` 先 `transformExpr` 再 `coerce_to_boolean`；`transformExpr` 保存并设置 `p_expr_kind` 后递归，按节点类型分派 `A_Expr`、`FuncCall`、`SubLink`、`TypeCast` 等到具体变换函数，期间完成操作符/函数解析和类型转换。
6. 目标表由 `setTargetTable` 打开并取 `RowExclusiveLock`（一直持有到事务结束），记入 `p_target_relation` 与 `p_target_nsitem`，并把 RTE 的所需权限设为传入的 ACL 模式。
7. 分析结束前汇总 collation、检查聚合与窗口函数位置，返回 `Query`；`free_parsestate` 关闭关系但不释放锁。`ParseState` 与结果树都在当前内存上下文，无跨进程共享。

实现上的几个要点：**参数类型**。`parse_analyze_fixedparams` 在 `ParseState` 里用 `setup_parse_fixed_parameters` 登记 `$n` 的参数类型；而 `parse_analyze_varparams` 让参数类型待定，由 `p_paramref_hook` 在遇到 `$n` 时推断（首次引用决定类型），这也是预备语句「先分析、后定参数类型」的基础。**LATERAL 的可见性**（`transformFromClause`）：逐项处理时把新项标为 `p_lateral_only` 且 `p_lateral_ok = false`，全部处理完再统一放开，于是 `LATERAL` 只能看到左边的项。**表达式上下文** `p_expr_kind`：`transformExpr` 进入前保存、设置新的 kind，退出时恢复；它决定某些语法是否允许（例如聚合函数、窗口函数、`DISTINCT` 的合法位置）以及报错时提示的信息。**子查询**：`transformSubLink` 通过 `parse_sub_analyze` 建立子 `ParseState`（`p_parent` 指向上层），共享上层的 rtable 与命名空间 —— 相关子查询因此可以引用外层的列（以 `varlevelsup > 0` 的 `Var` 表示）。**锁**：`parserOpenTable`/`setTargetTable` 在分析阶段就打开并锁定表，锁由事务管理释放；`free_parsestate` 只关闭关系。**分析结束**：汇总 collation、检查聚合与窗口函数出现的位置、沿 `p_joins` 递归处理，最后 `assign_query_collations`、`queryId` 计算、`post_parse_analyze_hook` 与统计上报。**子语句的分析**：`parse_sub_analyze` 还负责在分析一个 stmt 子树时新建合适的 `ParseState`（用于规则、CTE、子查询等）。

**transformStmt 的分派清单**：`SelectStmt` → `transformSelectStmt`（含 `VALUES`、集合操作 `transformSetOperationStmt`）；`InsertStmt` → `transformInsertStmt`；`UpdateStmt` → `transformUpdateStmt`；`DeleteStmt` → `transformDeleteStmt`；`MergeStmt` → `transformMergeStmt`；`DeclareCursorStmt` → `transformDeclareCursorStmt`；`ExplainStmt` → `transformExplainStmt`；`CreateTableAsStmt` → `transformCreateTableAsStmt`；`CallStmt` → `transformCallStmt`；其余 → `transformUtilityStmt`（包 `CMD_UTILITY` 外壳）。**SELECT 的变换顺序**（`transformSelectStmt`）：先 `transformWithClause`（CTE，先建 CTE 的 RTE）、再 `transformFromClause`、再 `transformTargetList`、`transformWhereClause`、`transformGroupClause`、`transformSortClause`、`transformLimitClause`、`transformWindowDefinitions`、`transformDistinctClause` 等，最后设 `hasAggs`/`hasWindowFuncs`。**INSERT 的变换**：`transformInsertStmt` 要处理 `VALUES`/`SELECT` 源、`ON CONFLICT`（`infer_arbiter_indexes` 等）、`RETURNING`（进 `returningList`）与目标表的权限位。**约束检查**：`transformCheckConstraints` 之类在分析阶段处理 `CHECK` 表达式，但在涉及视图时用 `AcquireRewriteLocks` 之类额外取锁。**锁的顺序**：`parserOpenTable` 先查名字再 `table_openrv` 并加锁；`setTargetTable` 对目标表取 `RowExclusiveLock`（若尚未以该强度锁）。锁全部由事务释放。**统计与 hook**：`parse_analyze_fixedparams` 末尾 `pgstat_report_parse()`（解析统计）、`queryId` 计算（`query_id` 基于查询树的内容做哈希，用于 `pg_stat_statements` 之类），调用 `post_parse_analyze_hook`。

## 一次操作里数据怎么变



走一遍 `SELECT a FROM t WHERE b > 1`。

`parse_analyze_fixedparams` 先建 `ParseState`，`p_sourcetext` 设为那条 SQL，参数类型为空（没有 `$n`），然后调 `transformTopLevelStmt`。后者先尝试 `transformOptionalSelectInto`（这里不是 `SELECT INTO`，跳过），再调 `transformStmt` → `transformSelectStmt`。

`transformSelectStmt` 的第一件事是 `transformFromClause`。只有一个 `RangeVar`（表 `t`）：`transformFromClauseItem` 调 `parserOpenTable` → 在 `pg_class` 里查 `t`（按 `search_path` 逐 schema 找）→ 得到表的 OID，检查 `relation` 的权限之前先 `AccessShareLock` 加锁 → 在 `p_rtable` 里追加一个 `RangeTblEntry`：`rtekind = RTE_RELATION`、`relid = t 的 OID`、`eref` 从表的列定义生成（列 `a`、列 `b`…）→ 在 `p_namespace` 里追加一个 `ParseNamespaceItem`，`p_names` 是 `"t"`，`p_rel_visible`/`p_cols_visible` 为真。这时命名空间里可以按名字找到 `t` 和它的列。

接着 `transformTargetList` 处理 `SELECT a`：对每个 `ResTarget` 的 `val`（一个 `ColumnRef`）调 `transformExpr` → `transformColumnRef` 在命名空间里查 `"a"` → 找到表 `t` 的第 1 列 → 生成 `Var`：`varno = t 的 rtindex`（在 rtable 里的下标）、`varattno = 列号`、`vartype` = 列的类型、`vartypmod` = 列的类型修饰、`varlevelsup = 0`。它被包成 `TargetEntry`（`resno = 1`、`expr = Var`）。

然后 `transformWhereClause` 处理 `b > 1`：`A_Expr` → `transformAExpr` → 查 `pg_operator` 找 `>` 与两个整数类型匹配的操作符 → 得到 OID → 生成 `OpExpr`（`opno`、`opfuncid`、`args = [Var b, Const 1]`、`opresulttype = bool`）→ 再 `coerce_to_boolean` 确认条件为布尔。至此 `whereClause` 是一个 `OpExpr`。

最后收尾：汇总 collation、检查聚合与窗口函数位置（本例没有）、设置 `commandType = CMD_SELECT`、`querySource = QSRC_ORIGINAL`、`canSetTag = true`；计算 query id；调用 `post_parse_analyze_hook`；上报解析统计。`free_parsestate` 关闭表关系，但锁不释放（属于事务）。返回的 `Query` 就是 `rewrite`、规划器的输入。

如果 `b` 不存在（比如写成 `WHERE c > 1`），`transformColumnRef` 在命名空间里找不到名字时就直接 `ereport(ERROR, (errcode(ERRCODE_UNDEFINED_COLUMN), errmsg("column "c" does not exist")))` —— 控制流走 j10 所述的长跳，事务中止。

### 换个语句：`INSERT INTO t(a) VALUES (1)`

`transformInsertStmt` 先处理目标表 `t`：`setTargetTable` 打开它（`RowExclusiveLock`）、建 `RangeTblEntry`（`rtekind = RTE_RELATION`）并把 `insertedCols` 标上位图、`requiredPerms` 设为 `ACL_INSERT`。然后处理 `VALUES`：每个 `VALUES` 是一个 `SelectStmt`（`op = SETOP_NONE` 但 `valuesLists` 非空），交给 `transformValuesClause` 变成子查询 RTE（`rtekind = RTE_VALUES`，列类型从第一个 `VALUES` 行推断并统一），外层 `INSERT` 的 `targetList` 是「目标表的列 → 子查询输出的列」的映射。`ON CONFLICT` 若有，会在分析阶段解析冲突目标（`infer_arbiter_indexes`）与冲突动作（`ON CONFLICT DO UPDATE` 的 `SET` 表达式）。`RETURNING` 的表达式进 `returningList`（同样是变换过的表达式）。最后 `Query->commandType = CMD_INSERT`，`rtable` 里既有目标表 RTE（下标 1，是 **resultRelation**），也有源子查询/值 RTE；`jointree->fromlist` 引用源。

### 换个语句：工具语句

`SET work_mem = '64MB'` 的 `VariableSetStmt` 进 `transformUtilityStmt`：只 `makeNode(Query)`，`commandType = CMD_UTILITY`，`utilityStmt = 原节点`，`querySource = QSRC_ORIGINAL`。它不查表、不加锁、没有 `rtable`。这条 `Query` 之后被 `ProcessUtility`（见 j03）按 `utilityStmt` 的具体类型分派。

### 分析出现错误时数据怎么变

任何一步 `ereport(ERROR, ...)`（例如列不存在、类型不匹配、聚合函数出现在 WHERE 里）都会长跳到外层错误处理器：`PostgresMain` 的 `PG_CATCH` 调 `EmitErrorReport` 把错误发给客户端，然后 `AbortCurrentTransaction()` 中止事务 —— 分析阶段取的锁（`AccessShareLock`、`RowExclusiveLock`）随之释放，`ParseState` 与已构造的节点（都在当前内存上下文，主要是 `MessageContext`）随内存上下文重置而丢弃，不会留下半成品。若这个分析发生在 SPI 或 PL/pgSQL 内部，那里有自己的 `PG_exception_stack`，错误会被它们先捕获并决定是否回滚子事务。

## 边界与常见误解


- **误解：语义分析会检查权限。** 它只**记录**所需权限（RTE 的 `selectedCols`/`insertedCols`/`updatedCols` 等位图，以及 `p_perminfo->requiredPerms`），真正的校验在执行阶段的 `ExecCheckPermissions`（权限判定算法另有其页）。
- **误解：语义分析也做规则改写或优化。** 不。它只确定语义与结构。`rewrite`（视图与规则的展开）、`planner`（生成计划）都是后续独立阶段。
- **误解：工具语句在分析阶段也被完整变换。** 不。绝大多数工具语句只被包进一个 `CMD_UTILITY` 的 `Query` 外壳，且**不加锁**（`DECLARE CURSOR`、`EXPLAIN`、`CREATE TABLE AS`、`CALL` 等内含可优化语句的是例外，单独处理）。
- **误解：分析阶段不做类型转换。** 不。它既做显式转换，也会插入隐式转换节点（`CoerceViaIO`、`FuncExpr`、`RelabelType` 等），并完成操作符/函数重载的选择。
- **误解：`LATERAL` 能引用它后面的 FROM 项。** 不能。`transformFromClause` 从左到右处理，新项在全部处理完之前只对 `LATERAL` 可见，全部处理后统一放开 —— 前向引用被阻止。
- **误解：`ParseState` 是共享的。** 无跨进程共享，都在当前内存上下文；子查询建立的是父子 `ParseState`。
- **边界**：本页到 `Query` 树为止。规则改写、规划、执行（以及权限的最终校验）各有其页。

- **误解：分析阶段就校验了权限。** 只记录所需权限位；权限的实际判定在执行阶段的 `ExecCheckPermissions`（另有页面）。
- **边界**：本页到 `Query` 树为止，重写、规划、执行各自另有页面。

## 关键取舍


- **源码事实：**工具类语句只被包进 `CMD_UTILITY` 的 `Query`，注释说明工具命令在此不加锁，因为无法保证执行时仍持有；`DECLARE CURSOR`、`EXPLAIN`、`CREATE TABLE AS` 例外，因为内部含可优化语句。**架构推论：**避免为不存在的锁生命周期承诺语义分析结果；若对工具语句做完整变换并据此加锁，锁会跨越不可控的执行时刻。
- **源码事实：**`AcquireRewriteLocks` 之外的常规 SELECT 关系锁由分析阶段的 `parserOpenTable`/`setTargetTable` 取得，锁持续到事务结束。**架构推论：**把锁生命周期与事务绑定，换取重写、规划、执行三阶段都看到稳定模式；若按阶段释放，中途 DDL 可让已分析的树失效。
- **源码事实：**`transformFromClause` 逐项处理 FROM 并在结束时统一放开 namespace 可见性。**架构推论：**这样只允许 LATERAL 引用左侧项，天然阻止前向引用；若一次性放开所有项，LATERAL 的依赖方向将无法静态判定。

- **源码事实：工具类语句只被包进 `CMD_UTILITY` 的 `Query`，注释说明工具命令在此不加锁，因为无法保证执行时仍持有；`DECLARE CURSOR`、`EXPLAIN`、`CREATE TABLE AS` 是例外，因为内部含可优化语句。** 架构推论：避免为不存在的锁生命周期承诺语义分析结果；若对工具语句做完整变换并据此加锁，锁会跨越不可控的执行时刻。
- **源码事实：常规 SELECT 的关系锁由分析阶段的 `parserOpenTable`/`setTargetTable` 取得，持续到事务结束。** 架构推论：把锁生命周期与事务绑定，换取重写、规划、执行三阶段都看到稳定模式；若按阶段释放，中途 DDL 可让已分析的树失效。
- **源码事实：`transformFromClause` 逐项处理 FROM 并在结束时统一放开 namespace 可见性。** 架构推论：只允许 LATERAL 引用左侧项，天然阻止前向引用；若一次性放开所有项，LATERAL 的依赖方向将无法静态判定。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/parser/analyze.c` | `parse_analyze_fixedparams` | 建立 ParseState、登记参数类型并驱动顶层分析 |
| `src/backend/parser/analyze.c` | `transformStmt` | 按语句类型分派变换或包成 CMD_UTILITY Query |
| `src/backend/parser/parse_expr.c` | `transformExpr` | 设置表达式上下文并递归完成表达式语义与类型 |
| `src/backend/parser/parse_clause.c` | `transformFromClause` | 处理 FROM 项并管理 LATERAL 可见性 |
| `src/backend/parser/parse_clause.c` | `transformWhereClause` | 变换条件表达式并强制为布尔类型 |

- `src/backend/parser/analyze.c`：`parse_analyze_fixedparams`、`parse_analyze_varparams`、`transformTopLevelStmt`、`transformStmt`、`transformSelectStmt`、`transformInsertStmt`、`transformUpdateStmt`、`transformDeleteStmt`、`parse_sub_analyze`、`setTargetTable`、`free_parsestate`。
- `src/backend/parser/parse_expr.c`：`transformExpr`、`transformColumnRef`、`transformAExpr`、`transformFuncCall`、`transformSubLink`、`transformTypeCast`。
- `src/backend/parser/parse_clause.c`：`transformFromClause`、`transformFromClauseItem`、`transformWhereClause`、`transformTargetList`、`transformGroupClause`、`transformSortClause`。
- `src/backend/parser/parse_relation.c`：`parserOpenTable`、`addRangeTableEntry`、`addRangeTableEntryForSubquery`、`expandNSItemVars`、`colNameToVar` 等名字查找。
- `src/include/parser/parse_node.h`：`ParseState`、`ParseNamespaceItem` 的定义；`src/include/nodes/parsenodes.h`：`Query`、`RangeTblEntry`、`TargetEntry` 等。

## 参考

- [PostgreSQL 文档：解析器阶段](https://www.postgresql.org/docs/current/parser-stage.html) —— 语义分析把 raw parse tree 转为查询树
- [PostgreSQL 源码：analyze.c](https://github.com/postgres/postgres/blob/master/src/backend/parser/analyze.c) —— 语句分派与 Query 构造

## 与主核 / AI 的关系


主核 SQL 前端同样需要“语法树到带类型查询表示”的语义补全阶段，本页给出可对照的阶段职责与锁生命周期处理。暂无直接 AI 对应。

语义分析是「名字 → 对象」的桥：它让语法层保持对目录的无知，又让执行层拿到的是带类型、带 OID、带列号的节点。对自研内核的启发：把「解析」「语义」「规划」「执行」四段分开，每段有清晰的数据结构（raw tree → Query → PlannedStmt）；在语义阶段就把锁拿到并持到事务结束，让后续阶段看到一致的 schema；`p_expr_kind` 这类「上下文标记」是限制语法与给出好错误信息的实用手段；`LATERAL` 用「先禁止、后统一放开」实现可见性规则，比在查找时特判更简单。

