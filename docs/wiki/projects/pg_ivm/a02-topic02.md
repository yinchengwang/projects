---
project: pg_ivm
feature: topic02
title: 视图定义的限制检查在解析期拦下不支持的形态
page_type: feature
schema_version: 2
refs:
  - path: createas.c
    symbols: [ExecCreateImmv, check_ivm_restriction, check_ivm_restriction_walker, is_equijoin_condition, check_aggregate_supports_ivm, rewriteQueryForIMMV]
  - path: pg_ivm.c
    symbols: [create_immv, _PG_init]
  - path: matview.c
    symbols: [isIvmName, getColumnNameStartWith]
  - path: pg_ivm.h
    symbols: [Anum_pg_ivm_immv_viewdef, Anum_pg_ivm_immv_ispopulated]
---

# 视图定义的限制检查在解析期拦下不支持的形态

## 先讲个场景

一张对账表 `t`，二十来个字段，你想做一个按主键去重、随时能查的视图。写惯了原生 SQL 的人手会顺着敲出这些东西：

```sql
SELECT i, j FROM t ORDER BY i LIMIT 100;
SELECT i, count(*) FROM t GROUP BY i HAVING count(*) > 3;
SELECT DISTINCT ON (i) i, j FROM t;
SELECT i FROM t UNION SELECT i FROM s;
SELECT i, rank() OVER (ORDER BY j) FROM t;
```

这五条单看都是合法的 PostgreSQL 查询，`EXPLAIN` 能出计划，`CREATE MATERIALIZED VIEW` 也收。但把它们交给 `create_immv`，每一条都会在**建表之前**被拒，报错文本长这样：

```text
ERROR:  LIMIT/OFFSET clause is not supported on incrementally maintainable materialized view
ERROR:  HAVING clause is not supported on incrementally maintainable materialized view
ERROR:  DISTINCT ON is not supported on incrementally maintainable materialized view
ERROR:  UNION/INTERSECT/EXCEPT statements are not supported on incrementally maintainable materialized view
ERROR:  window functions are not supported on incrementally maintainable materialized view
```

这些错误有一个共同的时间属性，而它比错误文本本身重要得多：**它们全部发生在 `DefineRelation` 之前**。也就是说命令失败时，数据库里没有留下任何东西——没有空表、没有目录行、没有触发器。你不必 `DROP` 一张半成品，直接改定义重来即可。

这件事在 pg_ivm 里值得单独写一页，原因有三层。

第一层，**这些限制不是"实现偷懒"，而是增量维护的算术前提**。`LIMIT 100` 的视图在基表插入一行后，要回答的问题不是"新行满不满足 WHERE"，而是"现在第 100 名是谁、被我挤掉的那行怎么从视图里减掉"。窗口函数、聚合套表达式、`GROUPING SETS`、去重后的嵌套子查询，各自都缺一条"能用前后态差分算出来"的公式。pg_ivm 的整套 delta 计算（另一组特性的主题）建立在"每个视图行都能按某个键被唯一定位、且每个聚合都能由 count/sum 增量修正"之上，凡是破坏这个前提的形态，只能拒。

第二层，**拒绝必须发生在建表之前，否则失败会留下垃圾**。pg_ivm 的创建是两阶段的（另一页的主题）：先建空表并写目录，再回头灌数据。如果限制检查放在第二阶段，那么一条 `SELECT ... LIMIT 10` 会先建出一张空表、写下一行目录记录，然后才报错回滚。事务回滚当然能把它们撤掉，但代价是：错误消息里会混着"表已存在"这类二次错误、`CheckTableNotInUse` 这类与用户输入无关的失败会插进来、并发事务可能已经看见过那张空表。把检查提前，等于把"用户写错了"与"系统状态坏了"彻底分开。

第三层，**这里没有 `post_parse_analyze_hook`**。这是最容易想歪的一处：pg_ivm 的 `_PG_init` 只注册了三样东西——事务回调、子事务回调、`object_access_hook`。它**没有**挂分析器钩子，也**没有**挂执行器钩子。所谓"解析期拦下"是就效果而言：检查跑在 `ExecCreateImmv` 里，输入是 `transformStmt` 刚产出的、已完成名字解析与类型推导的 `Query` 树，位置在建表之前。真实顺序是"语法分析 → 语义分析 → **限制检查** → 改写 → 建表"。搞清这一点，你才能解释为什么错误消息里能出现 `json` 这种类型名（语法阶段还不知道类型），也才能解释为什么 `values(1)` 这种显然不是 SELECT 的输入反而通过了第一道 `SelectStmt` 闸门。

这一页讲的就是这个检查器：它如何在一条 `Query` 树上分叉、九个状态怎么在递归里传递、44 条拒绝分支各自对应什么机制缺口，以及为什么有几条检查刻意留在了改写函数里而不是这里。

## 一句话职责

`check_ivm_restriction(query)` 在 IMMV 建表之前，用一次手写的节点树遍历（`check_ivm_restriction_walker` 按 `nodeTag` 分叉）把凡是无法用前后态增量维护的查询形态逐条拒掉——子句级（HAVING、ORDER BY、LIMIT、DISTINCT ON、窗口、GROUPING SETS、集合运算、递归、FOR UPDATE）、表级（分区表、分区、继承父表、外部表、视图、VALUES、IMMV、TABLESAMPLE）、表达式级（系统列、无 btree 默认操作符类的类型、非白名单聚合、聚合套表达式、非等值外连接）、嵌套级（子查询里的 DISTINCT 与聚合、嵌套子链接）四类；它只读不写，报错一律 `ERRCODE_FEATURE_NOT_SUPPORTED`，唯一例外是目标列类型缺 btree 操作符类时的 `ERRCODE_UNDEFINED_OBJECT`。

## 机制是什么

### 它解决什么

三个具体问题。

**问题一：把"事后才炸"变成"当场就炸"。** 增量维护的正确性依赖一组形态假设。假设被打破时，最坏的失败模式不是报错，而是**静默算错**：视图里的行数慢慢与定义不一致，而没有任何日志。pg_ivm 选择了在入口处一次性把这些假设显式化，代价是拒绝了一批"用户觉得应该能行"的查询，收益是剩下的每一条都能给出确定答案。这不是保守，而是把不可判定的东西挡在门外——`LIMIT` 视图的正确增量维护需要"第 N 名"这种全局信息，而维护代码只看得到转换表里的那几行。

**问题二：给出能指导修改的报错。** 每条 `ereport` 都带一句具体的子句名，而不是笼统的"不支持的查询"。用户看到 `GROUPING SETS, ROLLUP, or CUBE clauses is not supported`，就知道该把 `ROLLUP` 拆成几条独立的 IMMV；看到 `Only simple equijoin is supported with outer join`，就知道该把 `a LEFT JOIN b ON a.x > b.x` 改成等值条件。walker 里 44 条 `ereport` 挂了 11 条 `errhint`，专门服务于这个目标——粗看比例不高，但那 11 条覆盖的正是"同一句 `this query is not allowed` 背后有多种原因"的场合。

**问题三：把检查成本压在一次线性遍历里。** 整棵树只走一遍，没有为每条规则单独扫树。这在 IMMV 上不算瓶颈（建视图本来就要全表跑一次），但设计上更干净：所有规则共享同一份上下文，`has_agg`、`has_outerjoin` 这类"全局事实"只需在走过时累积一次。

### 它不解决什么

四条边界，每条都能在源码里找到证据。

- **不检查易变函数**。`contain_mutable_functions` 是 `ExecCreateImmv` 里的**另一条**独立检查，跑在 `check_ivm_restriction` 之前。所以 `SELECT i FROM t WHERE j = random()` 报的是 `mutable function is not supported`，而不是任何一条限制消息。两条检查分开的理由是判据不同：一条问"这个函数在维护时能不能给出同一个值"，另一条问"这个形态能不能被差分维护"。
- **不检查列名数量**。`mv (a, b, c)` 配 `SELECT i, j` 这种"列名给多了"的错误，在 `rewriteQueryForIMMV` 开头才报（`too many column names were specified`），而它跑在限制检查**之后**。所以一个同时违反两条的定义，先看到的是限制错误。
- **不检查表结构兼容性**。`restore_immv` 路径上那份 `check_immv_compatibility`（逐列比对 `attname` / `atttypid` / `atttypmod` / `attcollation`）也是独立的一步，位置在改写之后。
- **不重复执行**。`check_ivm_restriction` 全仓只有**一个**调用点，就在 `ExecCreateImmv` 里。`refresh_immv` 走 `ExecRefreshImmv` 直接到 `RefreshImmvByOid`，不会重新过这道检查；后续每次基表 DML 触发的增量维护更是与它无关。也就是说：这是一道**一次性闸门**，而不是每次维护都复核的断言。

### 上下游是谁

- **上游**：`create_immv` 与 `restore_immv` 两个 SQL 入口都汇到 `ExecCreateImmv`，所以两条路径共享同一道检查。检查拿到的 `query` 是 `transformStmt` 的产物——`ctas->query` 被分析后的 `Query`，目标列已解析、RTE 已建好、`hasAggs` / `hasWindowFuncs` / `sortClause` 这些标志位都已被分析器填对。**这一点是整页的前提**：检查器完全不解析 SQL 文本，它读的全是分析器算好的字段。
- **下游**：通过检查后立刻进 `rewriteQueryForIMMV`，那里还有两条"漏网"的检查（`GROUP BY` 表达式是否出现在目标列、列名数量），然后是 `create_immv_nodata` 建表。所以检查器的输出不是"改写后的树"，它什么都不返回（`void`），纯粹靠 `ereport` 表达拒绝。
- **邻居**：`isIvmName` 与 `getColumnNameStartWith` 在 matview.c 里，检查器用前者判断"用户是不是想占用 `__ivm_` 前缀"，改写函数用后者找回 EXISTS 改写时加进去的计数列。两个函数一份前缀约定，跨文件共享。

<figure class="wiki-viz" data-viz="a02-check-entry-chain" data-kind="flow-chart" data-title="从 create_immv 到 DefineRelation 的六道关口：限制检查站在第四道，且只有它按节点类型分叉"></figure>

## 数据结构长什么样

### check_ivm_restriction_context：九个字段的遍历状态

整个检查器没有自己的 AST，它的状态全在这一个栈上分配的结构体里：

| 字段 | 类型 | 谁写 | 谁读 | 语义 |
|---|---|---|---|---|
| `has_agg` | bool | `T_Query` 里 `context->has_agg |= qry->hasAggs` | `T_JoinExpr`、`T_TargetEntry` | "到现在为止见过的查询里有聚合"——一旦置真永不复位 |
| `has_outerjoin` | bool | `T_JoinExpr` 遇到 `IS_OUTER_JOIN` | `T_Query` 的外连接分支、`T_SubLink` | 同上，语义是"这棵树里出现过外连接" |
| `has_subquery` | bool | `T_Query` 遍历 rtable 时遇到 `RTE_SUBQUERY` | `T_JoinExpr` | 同上，"出现过子查询" |
| `allow_exists` | bool | `T_FromExpr`（对 `quals` 置真）、`T_BoolExpr` 的 AND 分支 | `T_BoolExpr`、`T_SubLink` | **一次性令牌**，每个节点进来时先读出再清零 |
| `in_exists_subquery` | bool | `T_SubLink` 递归前后置真/置假 | `T_Var` | "当前是不是正在走 EXISTS 的子查询体" |
| `join_quals` | List | `T_JoinExpr` 追加 `joinexpr->quals` | 顶层 `T_Query` 的外连接分支 | 收集所有外连接的 ON 条件，留到最后统一校验 |
| `outer_join_rels` | Relids | `T_JoinExpr` 追加 `joinexpr->rtindex` | `T_Query` 外连接分支、`is_equijoin_condition` | 外连接的 RTE 编号集合，用于"从 Var 集合里剔掉外连接本身" |
| `exists_qual_vars` | List | `T_Var` 在 `in_exists_subquery` 为真且 `varlevelsup > 0` 时追加 | 顶层 `T_Query` | EXISTS 子查询里引用的外层 Var |
| `sublevels_up` | int | `T_Query` 进子查询时 +1、`T_CommonTableExpr` 进 CTE 时 +1 | 多处 | 嵌套深度，是"这条规则只管顶层"的分档开关 |

三个布尔"全局事实"（`has_agg` / `has_outerjoin` / `has_subquery`）**从不复位**，这是有意的：它们的语义是"整棵树里出现过没有"，不是"当前这层有没有"。而 `allow_exists` 与 `in_exists_subquery` 相反，是严格局部的、进出成对的。一个结构体里同时装"累加器"与"作用域标记"两类字段，是这类手写 walker 的典型形态；代价是读代码时必须分清哪个字段属于哪一类，否则会把 `has_agg` 当成"当前层有聚合"来用，写出只在顶层成立的判断。

`sublevels_up` 是分档开关，值得单独强调。它被用在四处：`DISTINCT`/`hasAggs` 的嵌套限制（`> 0` 才生效）、目标列类型的 btree 检查（`== 0` 才生效）、外连接的整套附加检查（`== 0` 才生效）、`exists_qual_vars` 的消费（`== 0` 才收敛）。这四条规则的作用域不同，却共用一个计数器——所以任何一次 `+1` 忘了 `-1`，症状会是"某些顶层规则莫名不生效"，而不是崩溃。

### 被读的 Query 字段：十一条整句拒绝全部来自分析器

检查器不推导任何东西，它只读 `Query` 上现成的字段。这张对照表能说明"为什么检查能这么短"：

| Query 字段 | 谁填的 | 检查器拿它判什么 |
|---|---|---|
| `groupClause` + `hasAggs` | 分析器 | `GROUP BY` 有而 `hasAggs` 假 → "GROUP BY 无聚合" |
| `havingQual` | 分析器 | 非 NULL → HAVING 拒绝 |
| `sortClause` | 分析器 | 非 NIL → ORDER BY 拒绝（源码注释承认"也许不必报错"） |
| `limitOffset` / `limitCount` | 分析器 | 任一非 NULL → LIMIT/OFFSET 拒绝 |
| `hasDistinctOn` | 分析器 | 真 → `DISTINCT ON` 拒绝（普通 `DISTINCT` 不会置这一位） |
| `hasWindowFuncs` | 分析器 | 真 → 窗口函数拒绝 |
| `groupingSets` | 分析器 | 非 NIL → GROUPING SETS/ROLLUP/CUBE 拒绝 |
| `setOperations` | 分析器 | 非 NULL → 集合运算拒绝 |
| `targetList` 长度 | 分析器 | 为 0 → 空目标列拒绝 |
| `rowMarks` | 分析器 | 非 NIL → FOR UPDATE/SHARE 拒绝 |
| `hasRecursive` | 分析器 | 真 → 递归 CTE 拒绝 |
| `rtable` 每项的 `relkind` / `rtekind` | 分析器 | 八种表形态各一条拒绝，另一条决定子查询是否下切 |

这张表解释了一个容易混淆的现象：**普通 `DISTINCT` 是通过的，`DISTINCT ON` 不是**。原因就在字段上——分析器对两者分别填 `distinctClause` 与 `hasDistinctOn`，而检查器只看后者。普通 `DISTINCT` 之所以放行，是因为 `rewriteQueryForIMMV` 会把它转成等价的 `GROUP BY` 并补一列 `count(*)`，于是它落进聚合视图那条已有公式里；`DISTINCT ON` 的语义是"每组取第一行"，需要 `ORDER BY` 才有意义，而 `ORDER BY` 本身被拒，转不出等价形态。

### 三条跨节点的隐式契约

除字段之外，遍历里有三处"顺序即语义"的契约，它们没有类型保护，只能靠读代码：

1. **rtable 先于 jointree**。`T_Query` 分支先自己遍历 `qry->rtable`（遇到 `RTE_SUBQUERY` 就递归子查询），再调 `query_tree_walker(qry, ..., QTW_IGNORE_RT_SUBQUERIES)` 走 jointree 与目标列。所以"子查询"这个事实总是在"外连接"之前被记录，`T_JoinExpr` 才能用 `has_subquery` 判定"外连接配子查询"。
2. **`T_Query` 的末尾才消费收集箱**。`join_quals` 与 `exists_qual_vars` 在整层的 rtable 与 jointree 都走完之后才被统一校验，因为校验需要"完整的目标列"来比对，而目标列是随遍历逐项进来的。
3. **`T_Query` 分支末尾不 return**。它 `break` 出 `switch`，最后统一 `return false`——语义是"这一层检查完了，让调用方的 `for` 循环继续"。walker 从不 `return true` 提前终止，因为真正的终止手段是 `ereport`。

<figure class="wiki-viz" data-viz="a02-form-matrix" data-kind="matrix-grid" data-title="支持与拒绝的形态对照：内连接、DISTINCT、EXISTS 落在放行侧，GROUPING SETS、VALUES、递归落在拒绝侧"></figure>

## 怎么实现的

### 第一步：入口只有一处，且输入是分析后的 Query

`check_ivm_restriction` 是 `static` 函数，全仓唯一调用点在 `ExecCreateImmv` 里，紧跟在可变函数检查之后：

```c
if (contain_mutable_functions((Node *) query))
    ereport(ERROR, ... "mutable function is not supported ...");
check_ivm_restriction((Node *) query);
rewritten = rewriteQueryForIMMV(query, into->colNames);
```

这段顺序决定了两件事。第一，**同一条定义里的多个问题，报出来的是排在前面的那个**：`SELECT i FROM t LIMIT 1` 里若有 `random()`，报的是 mutable；若只有 `LIMIT`，才轮到限制检查。第二，**检查看到的是"未改写"的树**：`DISTINCT` 还没变成 `GROUP BY`、聚合隐藏列还没加、EXISTS 还没改成 LATERAL。这一点极其关键——如果顺序反过来，那么 `SELECT DISTINCT i FROM t` 在改写后会变成 `GROUP BY` 形式，而"`GROUP BY` 必须配聚合"那条规则就会把它误杀。检查在前、改写在后，是"普通 `DISTINCT` 能通过"的**唯一**原因。

`check_ivm_restriction` 本体只有十几行：把九个字段初始化（`sublevels_up` 从 0 起），调一次 walker，然后什么都不做。没有返回值、没有输出参数、没有错误累积——失败即 `ereport`，成功即静默返回。

### 第二步：walker 的开场三步

`check_ivm_restriction_walker` 每次进入都先做三件事，顺序固定：

```c
bool allow_exists = context->allow_exists;
context->allow_exists = false;
if (node == NULL) return false;
check_stack_depth();
```

第一行是**读令牌**，第二行是**立刻作废令牌**。这就是 `EXISTS` 只允许出现在"紧贴 WHERE 的那一层"的实现：`allow_exists` 不是"向下传递的许可"，而是"只对当前这个节点有效的许可"。任何中间节点（比如一个函数调用的参数、一个 `CASE` 表达式、一个算术表达式）都会把令牌吃掉，于是它下面的 `EXISTS` 拿到的是 false。

第三行 `check_stack_depth()` 是防御性的：walker 是递归的，而表达式树深度不可控（用户可以写几千层嵌套括号）。PostgreSQL 的惯例是在递归入口显式检查栈深，避免被一条查询打成段错误——那是崩溃而不是报错。

### 第三步：T_Query 的十一条整句拒绝

进入 `T_Query` 分支后，是十一个连续的 `if (字段) ereport(ERROR, ...)`，每条一句话、每句点名一种子句：

1. `groupClause != NIL && !hasAggs` → "GROUP BY clause without aggregate is not supported"。没有聚合的 `GROUP BY` 等价于 `DISTINCT`，而它没有被改写函数转成带 `count(*)` 的形态，维护时无法定位多重度。注意 `SELECT DISTINCT` 在这个阶段 `groupClause` 还是 `NIL`（转换发生在改写函数里），所以它不会撞上这条。
2. `havingQual != NULL` → HAVING。增量维护只能修正聚合值，没法在"某行不再满足 HAVING"时把它从视图里删掉——那需要重新扫全组。
3. `sortClause != NIL` → ORDER BY。视图的行序没有语义，但排序会带来 `resjunk` 目标列与"哪一行先"的不确定性。源码在这里留了一句实话：`There is a possibility that we don't need to return an error`。
4. `limitOffset != NULL || limitCount != NULL` → LIMIT/OFFSET。这是最难增量的一条：新行进来可能把末尾行挤出窗口，而"被挤掉的是谁"需要全局排序信息。
5. `hasDistinctOn` → `DISTINCT ON`。语义上依赖 ORDER BY，而 ORDER BY 已被拒。
6. `hasWindowFuncs` → 窗口函数。窗口值依赖整个分区，一行变化会让整分区的输出都变。
7. `groupingSets != NIL` → GROUPING SETS/ROLLUP/CUBE。一个查询产出多组粒度，每组都要独立记账。
8. `setOperations != NULL` → UNION/INTERSECT/EXCEPT。`UNION ALL` 尚可用 bag union 处理（那是外连接归一化的主题），但 `INTERSECT`/`EXCEPT` 与去重 `UNION` 的多重度语义没法用一列计数表达。
9. `list_length(targetList) == 0` → "empty target list"。`SELECT FROM t` 在 PostgreSQL 里合法（零列表），但零列的视图没有可定位的行。
10. `rowMarks != NIL` → FOR UPDATE/SHARE。给视图定义加行锁没有意义：维护路径根本不走这条锁语义。
11. `hasRecursive` → 递归 CTE。递归的终止条件依赖数据本身，闭式差分不存在。
12. 上面十一条都不命中，才轮到系统列、目标列类型与 rtable 的检查。

这十一条的顺序也有实际影响：`SELECT DISTINCT ON (i) i, j FROM t LIMIT 1` 同时犯两条，报出来的是 `LIMIT`（第 4 条先于第 5 条）。用户按报错一条条改，会依次看到不同的消息——这是可接受的，但意味着**别把报错顺序当优先级**。

### 第四步：系统列靠负 varattno 拦

紧接着是系统列检查，实现只有五行：

```c
vars = pull_vars_of_level((Node *) qry, 0);
foreach(lc, vars)
    if (IsA(lfirst(lc), Var) && ((Var *) lfirst(lc))->varattno < 0)
        ereport(ERROR, ... "system column is not supported ...");
```

判据是 `varattno < 0`。PostgreSQL 用负的 `varattno` 表示系统列：`ctid` 是 -1、`xmin` 是 -2、`cmin` 是 -3、`xmax` 是 -4、`cmax` 是 -5、`tableoid` 是 -6。分析器把 `SELECT xmin FROM t` 里的 `xmin` 解析成 `varattno = -2` 的 `Var`，而不是一个普通列引用——这是系统列与用户列在节点树上的唯一区别，也是这条检查能一行写完的原因。

`pull_vars_of_level(qry, 0)` 的第二个参数是 `levelsup = 0`，含义是"只收本层的 `Var`"：外层查询的列在被引用的子查询里带着 `varlevelsup > 0`，不会被算进本层的集合。所以这条检查在每层 `T_Query` 上各跑一次，逐层覆盖。测试用例里四种写法各命中一次：直接选 `xmin`、在 WHERE 里比较 `xmin`、`xmin::text` 转成文本、`xidsend(xmin)` 包成函数——四种都躲不过，因为它们都只是在系统列外面套了一层表达式，`Var` 本身还在。

值得注意的是**它拦的是"引用"而不是"输出"**：`SELECT xmin::text AS x_min` 看似把系统列藏进了一个 text 列，但 `pull_vars_of_level` 拿到的是那个 `Var`，照样拒。理由是维护时无法重建"这行当时的 xmin"——事务号是行的物理属性，不是数据。

### 第五步：目标列类型必须能进 btree

第二个细检查只在顶层生效（`context->sublevels_up == 0`）：

```c
foreach(lc, qry->targetList)
{
    Oid atttype = exprType((Node *) tle->expr);
    if (!OidIsValid(GetDefaultOpClass(atttype, BTREE_AM_OID)))
        ereport(ERROR, (errcode(ERRCODE_UNDEFINED_OBJECT),
                errmsg("data type %s has no default operator class for access method \"%s\"",
                       format_type_be(atttype), "btree")));
}
```

判据是"该类型在 btree 访问方法下有没有默认操作符类"。这条检查的目的很具体：`CreateIndexOnIMMV` 要给 IMMV 建**唯一 btree 索引**（`DISTINCT` 或 `GROUP BY` 时用全部目标列，否则用推出来的基表主键），而一个 `json` 列既没有默认 btree 操作符类，也就没有等值比较，索引建不出来，增量维护里"按行定位"和"去重"两件事同时失效。

错误码与全篇其余条目不同：这里是 `ERRCODE_UNDEFINED_OBJECT`（42704，对象不存在），其余全是 `ERRCODE_FEATURE_NOT_SUPPORTED`（0A000，特性不支持）。这个区别是有意义的——"没有操作符类"是"你缺一个东西"，用户可以为该类型 `CREATE OPERATOR CLASS` 补上；"这个形态不支持"则是扩展的硬边界。回归测试用 `json` 列验证：`SELECT * from table_json` 在建表前就失败，而 `SELECT i, j->>''label'' AS label` 通过，因为 `->>` 的输出类型是 text。

这条检查只覆盖**原始目标列**：聚合隐藏列（`__ivm_count_*` 之类的 int8/numeric）由改写函数添加，永远是可索引类型，不需要复核。

### 第六步：嵌套层级的三条额外规则

`T_Query` 分支末尾有两条只在 `sublevels_up > 0` 时生效的规则，加上 `T_SubLink` 里的一条，共同构成"子查询比顶层更严"的格局：

- `sublevels_up > 0 && distinctClause != NIL` → "DISTINCT clause in nested query are not supported"。顶层 `DISTINCT` 能靠改写转成 `GROUP BY` 加计数列，子查询里的 `DISTINCT` 却在维护查询里没法被同样改写（改写函数只处理顶层的 `distinctClause`）。
- `sublevels_up > 0 && hasAggs` → "aggregate functions in nested query are not supported"。子查询里的聚合会让"这个视图行的值依赖多少基表行"变成不可判定的：外层一行可能对应内层任意多行，delta 传递要跨两层聚合。
- `T_SubLink` 里 `sublevels_up > 0` → "nested sublink is not supported"。子链接里再套子链接，可见性判断（"这行在语句前快照里可见吗"）要跨多层，维护代码只处理一层 EXISTS。

这三条合起来的效果是：**子查询只允许作为"筛选条件的一部分"出现，不允许成为一个独立的聚合/去重单元**。回归测试里 `SELECT * FROM (SELECT DISTINCT i, j FROM t) AS tmp` 与 `SELECT * FROM (SELECT i, j FROM t FOR UPDATE) AS tmp` 各命中一条，说明这些规则确实在子查询层面生效，而不只是顶层。

顺带一个实现细节：`query_tree_walker` 调用时带了 `QTW_IGNORE_RT_SUBQUERIES`。子查询的 rtable 项已经在前面那个显式 `for` 循环里手工递归过了，若不加这个 flag 就会走两遍——第二遍的 `sublevels_up` 是错的（没 +1），嵌套规则会失效。这个 flag 是"手工递归 + 通用遍历"混用时必须成对出现的东西。

### 第七步：rtable 的九道判据

`foreach(lc, qry->rtable)` 这一段是全篇最长的一块，每个 `RangeTblEntry` 依次过九道判据（八条拒绝 + 一条决定是否下切）：

| 判据 | 报错 | 为什么 |
|---|---|---|
| `rte->tablesample != NULL` | TABLESAMPLE clause | 采样比例固定，但样本集合随数据变，前态后态不可比 |
| `relkind == RELKIND_PARTITIONED_TABLE` | partitioned table | 分区表没有自己的存储，维护触发器挂不上去 |
| `relkind == RELKIND_RELATION && has_superclass(relid)` | partitions | 分区是某个父表的子表，父表上的触发器不会替它维护 |
| `relkind == RELKIND_RELATION && find_inheritance_children(relid, NoLock) != NIL` | inheritance parent | 父表查询默认含子表（除非 `ONLY`），而触发器只装在父表上 |
| `relkind == RELKIND_FOREIGN_TABLE` | foreign table | 外部表没有本地堆，更没有 AFTER 行触发器 |
| `relkind == RELKIND_VIEW \|\| RELKIND_MATVIEW` | VIEW or MATERIALIZED VIEW | 视图是规则展开，维护触发器装不到它背后的基表；嵌套 IMMV 同理不可维护 |
| `rtekind == RTE_VALUES` | VALUES | 常量表没有基表可挂触发器，`values(1)` 这种输入就是被这条拦下的 |
| `relkind == RELKIND_RELATION && isImmv(relid)` | including IMMV in definition | IMMV 套 IMMV，维护顺序无法拓扑排序 |
| `rtekind == RTE_SUBQUERY` | （视 `has_outerjoin` 而定） | 记 `has_subquery`，若已见外连接则报 "subquery is not supported with outer join" |
| 以上都不命中 | 放行 | 普通表、内连接、`LATERAL` 之外的一切都还要过后续表达式检查 |

两条值得单说。

**`VALUES` 那条解释了第一道闸门的漏洞**。`values(1)` 在 PostgreSQL 语法里就是一个 `SelectStmt`（`valuesLists` 非空），所以 `create_immv` 里那句 `!IsA(parsetree->stmt, SelectStmt)` 拦不住它——它不是 `INSERT`、不是 `CREATE`，它长得就是查询。真正拦下它的是这条 `RTE_VALUES` 判据。一个"看起来该被语法闸门拦住"的输入最终被语义闸门拦住，这是分层检查的常态：每一层只能拦它看得见的东西。

**分区与继承的四条判据是两组，不能合并**。`RELKIND_PARTITIONED_TABLE` 是"声明式分区父表"，`has_superclass` 是"某张表是别人的分区"，`find_inheritance_children` 是"某张表有传统继承子表"。三者的 relkind 都是 `RELKIND_RELATION`（分区父表除外），但维护触发器的安装方式完全不同：声明式分区父表上没有存储，传统继承父表的触发器不会级联到子表，而作为分区的叶子表被单独引用时，它的父表仍在维护链上。源码把它们拆成三条独立 `ereport`，正是为了让报错能说清是哪一种。

### 第八步：CTE 的两条判据

`T_CommonTableExpr` 分支只有两件事：

```c
if (isIvmName(cte->ctename))   /* 名字以 "__ivm_" 开头 */
    ereport(ERROR, ... "WITH query name %s is not supported ...");
if (cte->cterefcount == 0)
    ereport(ERROR, ... "Ureferenced WITH query is not supported ...");
context->sublevels_up++;
check_ivm_restriction_walker(cte->ctequery, context);
context->sublevels_up--;
```

第一条是命名空间保护：`__ivm_` 前缀留给隐藏列与隐藏 CTE，用户不能占用，否则改写函数插入的列会与用户的列撞名，症状是"视图多了一列"或"列名重复"。第二条的注释写得比代码长，值得复述：未被引用的 CTE 里如果有表，TRUNCATE 那张表时 IMMV 内容其实不受影响，所以**不该**跟着被清空；维护代码要判断"这个 CTE 到底有没有被引用"，而 `cterefcount` 就是现成的答案。既然这个信息现成，为什么不支持？源码的回答是"这种 CTE 除了包含修改命令之外没有用处，而修改命令已经被拒了"——所以直接禁止。报错文本里的 `Ureferenced` 是源码的拼写错误（少了 `n`），不是本页的笔误。

注意这里 `sublevels_up++` 也在做：CTE 体内的聚合与 DISTINCT 同样受第六步那两条嵌套规则约束。而 CTE 是"定义在顶层、被引用在顶层"的，若不加这一层计数，`WITH x AS (SELECT DISTINCT i FROM t) SELECT * FROM x` 就会被当成顶层放行——它实际上等价于一个子查询。

### 第九步：TargetEntry 的两条

`T_TargetEntry` 分支处理两件事，然后无条件 `expression_tree_walker` 下钻：

- `isIvmName(tle->resname)` → "column name %s is not supported"。用户写 `SELECT i AS "__ivm_count__"` 会撞这条。判据只看前缀六个字符，所以 `__ivm_anything` 一律拒，包括那些永远不会与隐藏列重名的名字。这是"宁可多拒"的选择：前缀是命名空间，不是精确名单。
- `context->has_agg && !IsA(tle->expr, Aggref) && contain_aggs_of_level((Node *) tle->expr, 0)` → "expression containing an aggregate in it"。意思是：一个目标列**本身不是聚合调用**，但里面**含有**聚合。`SELECT sum(i) * 0.5 FROM t` 与 `SELECT sum(i) / sum(j) FROM t` 都是这个形态。为什么要拒：改写函数只给"顶层的 `Aggref`"补隐藏列（`makeIvmAggColumn` 看到 `IsA(tle->expr, Aggref)` 才动手），`sum(i) * 0.5` 整个表达式不是 `Aggref`，于是 `sum(i)` 那部分拿不到配对的 `__ivm_sum_i__`，维护时无从修正。判据用 `contain_aggs_of_level(..., 0)` 而不是"扫全树"，正是为了只看本层聚合、不误伤子查询（子查询里的聚合另有第六步那条）。

`has_agg` 这个前置条件让这条检查只对聚合查询生效：非聚合查询的目标列里本来就不该有聚合（分析器会先报错），所以省掉一次遍历。

### 第十步：EXISTS 的一次性令牌与 AND 传递

`allow_exists` 的传递链是三段：

```c
case T_FromExpr:
    check_ivm_restriction_walker((Node *) from->fromlist, context);
    context->allow_exists = true;                 /* 只给 quals */
    check_ivm_restriction_walker(from->quals, context);
    break;

case T_BoolExpr:  /* AND_EXPR */
    foreach(lc, expr->args) {
        if (allow_exists) context->allow_exists = true;   /* 逐项续牌 */
        check_ivm_restriction_walker(opnode, context);
    }
```

`FromExpr` 是"FROM + WHERE"的容器节点：先走 `fromlist`（表与 JOIN 树），再**专门**把自己的 `allow_exists` 置真，然后才走 `quals`。也就是说令牌只在 WHERE 的直接子节点上有效。`AND` 的作用是把令牌续给每个合取项——`WHERE a AND EXISTS(...)` 里 `EXISTS` 挂在 `BoolExpr` 下面，若不续牌就会被吃掉。`OR` 与 `NOT` 不续牌，而且更进一步：

```c
case OR_EXPR: case NOT_EXPR:
    if (checkExprHasSubLink(node))
        ereport(ERROR, ... errhint("OR or NOT conditions and EXISTS condition can not be used together"));
```

`checkExprHasSubLink` 找的是**任何**子链接（`IN`、`= ANY`、标量子查询、`EXISTS` 全都算），不只是 `EXISTS`。这条规则的机制理由是可见性：`WHERE x OR EXISTS(...)` 的语义下，一行是否出现在视图里取决于"子查询此刻有没有匹配行"，而维护时只能看到转换表里的增量，`OR` 的另一半是任意表达式——无法把"因为子查询从有变无，所以这行该删"单独判定出来。`NOT EXISTS` 同理。

`T_Var` 分支则在 `in_exists_subquery` 为真时收集 `varlevelsup > 0` 的 `Var`：

```c
case T_Var:
    if (variable->varlevelsup > 0 && context->in_exists_subquery)
        context->exists_qual_vars = lappend(context->exists_qual_vars, node);
```

收集之后，回到顶层 `T_Query`（`sublevels_up == 0`）时统一消费：每个被收集的外层 `Var` 都必须在目标列里以**裸 `Var`** 的形式出现。判据是 `IsA(tle->expr, Var)` 且 `varno` / `varattno` 都相等。为什么要求裸 `Var`：维护时要靠这些列的值去定位"受这次子查询表变更影响的那一行"，若目标列里写的是 `a.i + 0`，改写后的视图就没有一列直接对应 `a.i`，定位键断掉。报错 hint 是 `targetlist must contain vars that are referred to in EXISTS subquery`。测试用例 `SELECT a.j FROM a WHERE EXISTS(SELECT 1 FROM b WHERE a.i = b.i)` 命中这条——因为 `a.i` 只在 WHERE 里、不在目标列里。

一个细节：EXISTS 这条比对用的是**原始 `varno`/`varattno`**，没有经过 `flatten_join_alias_vars`；而外连接那条（下一步）必须先 flatten。原因是两者要回答的问题不同：外连接要问"这个 Var 属于哪张基表"（所以必须化到基表），EXISTS 只要问"两个 Var 是不是同一列"（别名层相等就够了）。

### 第十一步：SubLink 的四道门

`T_SubLink` 分支是全篇最"挑剔"的一处，四道门依次过：

1. `!allow_exists || subLinkType != EXISTS_SUBLINK` → 报"只支持 WHERE 里的 EXISTS"。这条把 `IN (SELECT ...)`、`= ANY`、标量子查询全部拒掉。测试用例 `WHERE i IN (SELECT i FROM b WHERE k < 103)` 与 `SELECT (SELECT k FROM b WHERE a.i = b.i) FROM a` 各命中一次。
2. `sublevels_up > 0` → 嵌套子链接拒绝（第六步讲过）。
3. `subselect->cteList` 非空 → "CTE in EXIST clause"。EXISTS 子查询里带 CTE 会让改写（EXISTS 转 LATERAL）多一层作用域，且 CTE 的引用计数与维护触发器安装对不上。
4. `context->has_outerjoin` → hint "subquery with outer join is not supported"。外连接产生的 dangling 元组（补 NULL 的那一侧）与 EXISTS 的"有/无"判定互相干扰：一行可能因为外连接补 NULL 而存在、又因为 EXISTS 无匹配而该消失，两种"存在性"混在一起，维护代码分不开。

四道门都过后才 `sublevels_up++`、置 `in_exists_subquery = true`、递归子查询、再复原。注意 `in_exists_subquery` 只在这一处置真，所以 `T_Var` 的收集范围严格限定在 EXISTS 子查询体内——标量子查询（第 1 道门就拒了）不会污染这个收集箱。

### 第十二步：外连接的四条附加检查

外连接是全篇唯一需要"整层信息"的规则，所以它在 `T_Query` 末尾、`has_outerjoin && sublevels_up == 0` 时统一执行。四步：

**（一）每个连接条件必须是简单等值连接。** 遍历 `join_quals`，对每个 `OpExpr` 调 `is_equijoin_condition`。后者要求：二元 `OpExpr`、左右操作数各自恰好引用一个不同的表（先 `bms_del_members` 剔掉外连接自身的 rtindex，否则 `bms_num_members` 会把 JOIN 节点算进去）、并且该操作符要么可 merge join 且属于某个 opfamily、要么可 hash join。只要有一条不满足，报 hint `Only simple equijoin is supported with outer join`。机制理由：外连接归一化（另一页的主题）把外连接拆成"内连接部分 + 补 NULL 部分"，这要求连接条件能被当成等值键来分组，非等值条件切不开。

**（二）连接条件里引用的列必须出现在目标列里。** 先对每个 `OpExpr` 做 `flatten_join_alias_vars`（把 `USING`/`NATURAL` 产生的别名 Var 化成基表 Var），再 `pull_vars_of_level(..., 0)` 收集，逐个在目标列里找裸 `Var`。找不到就报 hint `targetlist must contain vars in the join condition with outer join`。理由与 EXISTS 那条同源：维护时要靠这些列判断"这个视图行是不是由外连接补 NULL 产生的"（dangling 元组）。

**（三）WHERE 不能含非空值拒绝的谓词。** 拿 `find_nonnullable_rels(quals)`（WHERE 里能被判定为"空值必然为假"的关系集合）与 `pull_varnos(quals)` 减去 `outer_join_rels`（WHERE 实际引用的关系集合）比，两者必须 `bms_equal`。不等就报 hint `WHERE cannot contain non null-rejecting predicates with outer join`。直觉解释：`WHERE b.x IS NULL` 这种谓词在 b 被补 NULL 时**为真**，于是"外连接补出来的行"反而被留下来，而维护代码假设 WHERE 只会剔除行、不会专门挑出补 NULL 的行。

**（四）目标列不能含非 strict 函数。** `contain_nonstrict_functions(targetList)` 为真就报 hint `targetlist cannot contain non strict functions with outer join`。strict 函数遇 NULL 入参必返 NULL，所以"这一行是补 NULL 产生的"可以从输出值反推；非 strict 函数（比如 `coalesce`）会把 NULL 吃成非 NULL，反推断掉，dangling 元组的生成就没了依据。

还有一条不在末尾、而在 `T_JoinExpr` 里的前置检查：`IS_OUTER_JOIN(joinexpr->jointype)` 时，若 `has_subquery` 则报 "subquery is not supported with outer join"，若 `has_agg` 则报 "aggregate is not supported with outer join"。后者的位置很关键——`has_agg` 是在 `T_Query` 开头就 `|=` 进去的，所以无论聚合写在连接前面还是后面，`T_JoinExpr` 都能看到它。这是"累加器先于子节点写入"的一个正面例子。

### 第十三步：Aggref 的四道门与白名单

`T_Aggref` 分支四道门，前三条对应 `Aggref` 上的三个可选字段：

- `aggfilter != NULL` → "aggregate function with FILTER clause"。`FILTER (WHERE ...)` 让聚合只统计部分行，增量公式里的"这组有多少行"要按谓词再分桶，`count(*)` 一列不够。
- `aggdistinct != NULL` → "aggregate function with DISTINCT arguments"。`count(DISTINCT i)` 需要按值去重的多重度，而隐藏列只有一列计数。
- `aggorder != NULL` → "aggregate function with ORDER clause"。有序聚合（`array_agg(x ORDER BY y)`）的结果依赖输入顺序，而增量维护拿到的是无序集合。
- `!check_aggregate_supports_ivm(aggfnoid)` → "aggregate function %s is not supported"，`%s` 由 `format_procedure` 给出带参数类型的完整签名。

白名单函数 `check_aggregate_supports_ivm` 在 PG14 及以上走 `switch (aggfnoid)`，硬编码 `F_COUNT_ANY`、`F_SUM_INT8`…`F_MAX_PG_LSN` 这一串 `fmgroids.h` 常量；PG13 及更早没有这些常量，只好用 `to_regprocedure("count(\"any\")")` 之类的字符串数组逐个解析比对。两个版本的函数集是同一份，`switch` 里数下来一共 **59 个 case**：`count` 两种、`sum` 八种、`avg` 七种、`min` 与 `max` 各二十一种。所以"五种聚合"是按**函数名**算的，按签名算是五十九个。

白名单只放这五个的理由是增量公式的存在性：`count` 与 `sum` 可以纯加减，`avg` 靠 `sum` 与 `count` 两个隐藏列重算，`min`/`max` 在删除极值时回表重扫。其它聚合（`stddev`、`string_agg`、`array_agg`、`bit_and`、自定义聚合）都没有这样的闭式修正，只能全量重算。

### 第十四步：检查之后，改写函数里还有两条

`check_ivm_restriction` 通过不等于定义就合法，`rewriteQueryForIMMV` 里还有两条独立的拒绝：

1. `list_length(colNames) > list_length(query->targetList)` → `too many column names were specified`（`ERRCODE_INVALID_PARAMETER_VALUE`）。这条必须在改写前判：改写会给目标列追加隐藏列，若先加列再比长度，用户就有可能"合法地"给出多余列名并把隐藏列改掉名。
2. `GROUP BY` 的每个 `SortGroupClause` 对应的 `TargetEntry` 若是 `resjunk` → "GROUP BY expression not appearing in select list"（同样是 `FEATURE_NOT_SUPPORTED`）。`SELECT count(i) FROM t GROUP BY i` 就是这种形态：`i` 是分组键却不在目标列里，`resjunk` 为真。拒的理由是视图里没有一列存着分组键的值，维护时无法回答"这一组对应哪个键"。

这两条与第十四步之间没有共享上下文——它们读的是 `query->targetList` 与 `query->groupClause`，与 walker 的九个字段毫无关系。**限制检查实际上是"一个 walker + 改写函数里的两段前置校验"的组合**，而不是单一函数。知道这一点，看报错时就不会困惑为什么有的消息在 createas.c 的另一处。

### 第十五步：错误码谱系与消息形态

把全部拒绝分支按 SQLSTATE 归类，只有三类：

| SQLSTATE | 名称 | 哪些分支 |
|---|---|---|
| `0A000` | `ERRCODE_FEATURE_NOT_SUPPORTED` | 33 条点名子句/形态的拒绝、11 条 `this query is not allowed`（各带 hint）、白名单外的聚合、mutable 函数 |
| `42704` | `ERRCODE_UNDEFINED_OBJECT` | 目标列类型缺 btree 默认操作符类 |
| `22023` | `ERRCODE_INVALID_PARAMETER_VALUE` | 列名给多了（在改写函数里） |

消息形态也统一：要么点名子句（`LIMIT/OFFSET clause is not supported ...`），要么用一句 `this query is not allowed ...` 配一条 `errhint` 说明具体原因。后者的使用场景是"同一句提示要覆盖多个触发点"：外连接的四个附加检查全部复用 `this query is not allowed`，靠 hint 区分。这让客户端代码可以按 SQLSTATE 统一处理（0A000 都是"这个定义不行，改定义"），而人靠消息与 hint 定位。

### 第十六步：这棵树为什么必须手写遍历

用 `query_tree_walker` 单跑一遍能不能实现？不能，因为需要的信息不在节点里：

- "外层 WHERE 里引用了子查询里的哪一列"要跨层比对，而通用 walker 到子查询边界就换作用域了。
- "这个 JOIN 是不是外连接、它的 rtindex 是多少"要在走到目标列之前就知道，因为目标列检查要用它剔除外连接自身的引用。
- "EXISTS 允许出现在哪里"是**位置相关**的许可（只允许紧贴 WHERE 的直接子节点），而通用 walker 不携带"我是谁的儿子"这种信息。

所以 `check_ivm_restriction_walker` 是"分叉 + 转发"的混合体：`T_Query`、`T_CommonTableExpr`、`T_FromExpr`、`T_JoinExpr`、`T_TargetEntry`、`T_BoolExpr`、`T_SubLink`、`T_Aggref`、`T_Var` 九个分支自己处理并决定怎么下钻，其余节点走 `expression_tree_walker` 默认转发。这个形态在 PostgreSQL 扩展里很常见（`contain_mutable_functions`、`find_nonnullable_rels` 都是同类），代价是必须自己保证 `sublevels_up` 的成对增减与 `allow_exists` 的及时清零。

<figure class="wiki-viz" data-viz="a02-sublevel-tree" data-kind="tree-ops" data-title="sublevels_up 随 RTE_SUBQUERY 与 CTE 递增：同一棵树里哪些规则管顶层、哪些只管嵌套层"></figure>

## 一次操作里数据怎么变

这一节把"数据怎么变"理解成"数据库状态怎么变"——因为检查器的全部意义就在于**什么都不变**。逐条走一遍。

前置：`mv_base_a(i int primary key, j int)`、`mv_base_b(i int primary key, k int)` 各 100 行，两条都为空闲状态，目录 `pg_ivm_immv` 里没有任何相关行。

| 步 | 用户输入 | 命中哪条 | 报错文本（节选） | 表/目录/触发器 |
|---|---|---|---|---|
| 0 | 起点 | — | — | 全空 |
| 1 | `SELECT i, j FROM t LIMIT 10 OFFSET 5` | `T_Query` 第 4 条 | LIMIT/OFFSET clause is not supported | 全空 |
| 2 | `... GROUP BY i, j HAVING sum(i) > 5` | `T_Query` 第 2 条 | HAVING clause is not supported | 全空 |
| 3 | `... GROUP BY i, j`（无聚合） | `T_Query` 第 1 条 | GROUP BY clause without aggregate | 全空 |
| 4 | `SELECT DISTINCT ON (i) i, j FROM t` | `T_Query` 第 5 条 | DISTINCT ON is not supported | 全空 |
| 5 | `SELECT i, rank() OVER (ORDER BY j) FROM t` | `T_Query` 第 6 条 | window functions are not supported | 全空 |
| 6 | `SELECT i FROM a UNION ALL SELECT i FROM b` | `T_Query` 第 8 条 | UNION/INTERSECT/EXCEPT statements | 全空 |
| 7 | `SELECT i, j, xmin FROM t` | `T_Query` 系统列 | system column is not supported | 全空 |
| 8 | `SELECT * FROM t_json`（含 json 列） | `T_Query` opclass | data type json has no default operator class | 全空 |
| 9 | `SELECT * FROM (SELECT DISTINCT i FROM t) s` | 嵌套 DISTINCT | DISTINCT clause in nested query | 全空 |
| 10 | `SELECT * FROM t TABLESAMPLE SYSTEM(50)` | rtable | TABLESAMPLE clause is not supported | 全空 |
| 11 | `SELECT i, j FROM a, v`（v 是视图） | rtable | VIEW or MATERIALIZED VIEW | 全空 |
| 12 | `values(1)` | rtable `RTE_VALUES` | VALUES is not supported | 全空 |
| 13 | `SELECT count(DISTINCT i) FROM t` | `T_Aggref` | aggregate function with DISTINCT arguments | 全空 |
| 14 | `SELECT sum(i) * 0.5 FROM t` | `T_TargetEntry` | expression containing an aggregate in it | 全空 |
| 15 | `WHERE i IN (SELECT i FROM b)` | `T_SubLink` 第 1 道 | sublink only supports subquery with EXISTS | 全空 |
| 16 | `SELECT a.j FROM a WHERE EXISTS (SELECT 1 FROM b WHERE a.i = b.i)` | EXISTS 目标列 | targetlist must contain vars ... | 全空 |
| 17 | `a LEFT JOIN b ON a.i > b.i` | 外连接第（一）步 | Only simple equijoin is supported | 全空 |
| 18 | `SELECT i FROM t GROUP BY i`（i 不在目标列） | 改写函数 | GROUP BY expression not appearing in select list | 全空 |
| 19 | `create_immv('mv (a,b,c)', 'SELECT i,j FROM t')` | 改写函数 | too many column names were specified | 全空 |
| 20 | `SELECT i, j FROM t` | 全部通过 | — | 表、目录行、8 个触发器、索引 |

十九条失败，一条成功，**前十九条结束时数据库里一行目录记录都没多**。这不是巧合，而是第（三）层设计目标的直接体现：`check_ivm_restriction` 在 `create_immv_nodata` 之前，`create_immv_nodata` 在 `StoreImmvQuery` 之前，而 `RefreshImmvByOid`（唯一会灌数据的那一步）在最后。

压成三句话。

**第一，失败的粒度是"整条定义"，不是"某个子句"。** 检查器不会告诉你"你的 LIMIT 不行但其余部分没问题"——它遇到第一条就抛。所以修定义是一个迭代过程：改一条、再跑、看下一条。源码头部的十一条 `if` 之所以按现在这个顺序排（`GROUP BY` 无聚合 → HAVING → ORDER BY → LIMIT → DISTINCT ON → 窗口 → GROUPING SETS → 集合运算 → 空目标列 → FOR UPDATE → 递归），并不意味着这个顺序有理论依据，它只是书写顺序。

**第二，报错时机决定"能不能重试"。** 全部十九条都在建表前失败，意味着同一个会话里可以直接改定义重来，不需要清理。对照 `restore_immv` 的 `check_immv_compatibility`：那条检查失败时表**已经存在**（restore 的前提），所以用户必须自己决定是删表重建还是改定义。两条检查的失败后果不同，仅因为位置不同。

**第三，通过检查不等于一定成功。** 第 20 步之后的 `RefreshImmvByOid` 还可能在灌数据阶段失败（比如定义里的函数在运行时抛错），那时表已建、目录行已写，靠事务回滚撤销。检查器只覆盖"静态可判定的形态问题"，不覆盖"运行时才暴露的问题"——这个分工必须清楚，否则会误以为"过了限制检查就一定建得成"。

## 关键取舍

### 取舍一：一次性拒掉整类形态，而不是运行时检测后降级

放弃的是覆盖率。`LIMIT`、窗口函数、`GROUPING SETS`、`UNION`、嵌套聚合、外连接配子查询——这些在真实报表里都很常见，用户第一次尝试时命中概率相当高。pg_ivm 的选择是"要么能正确增量维护，要么直接拒"，没有"先跑起来、错了再说"的中间档。

换来的是**没有静默错误**。另一条路是"先建视图，维护时发现形态不支持就退化成全量刷新"（`refresh_immv` 那条路本来就在），技术上完全可行。但那样一来，"我的视图到底是不是增量的"变成一个运行时才知道的问题，用户无法从建视图成功这件事推断性能特征。全部拒掉之后，`create_immv` 返回成功就是一条强承诺：这张视图的每次维护都是增量的。这个承诺值钱，因为它可以被写进容量规划。

### 取舍二：用一句通用消息覆盖多个触发点

放弃的是报错精度。外连接的四个附加检查全部报 `this query is not allowed on incrementally maintainable materialized view`，区别只在 `errhint`：`Only simple equijoin is supported with outer join`、`targetlist must contain vars in the join condition with outer join`、`WHERE cannot contain non null-rejecting predicates with outer join`、`targetlist cannot contain non strict functions with outer join`。EXISTS 的两条同理。

换来的是**客户端可以按 SQLSTATE 统一分流**。所有"形态不支持"都是 `0A000`，工具层不需要解析消息文本就能判断"这是定义问题、该让人改 SQL"。若每条分支都自定义消息与错误码，下游要维护一张四十项的错误码表。把精度放进 `errhint`（给人看）而不放进 `errmsg`（给程序看），是 PostgreSQL 生态里的常规分层。

### 取舍三：外连接的复杂检查放在"整层走完之后"，而不是"走到就查"

放弃的是局部性与内存。`join_quals` 与 `outer_join_rels` 必须在整层的 rtable 与 jointree 都走完之后才有完整信息——目标列是逐项进来的，"连接条件里的列有没有出现在目标列里"这个问题在走到 JOIN 节点时还答不了。所以检查器把 ON 条件攒进一个 `List`，最后统一遍历。

换来的是**每条规则只写一遍**。若在 `T_JoinExpr` 里就地检查，就得处理"目标列还没走完"的情况（要么再扫一遍树，要么把目标列也攒起来），代码会分裂成两套。攒到一个末尾统一校验的代价只是一个 `List` 与一个 `Relids`，而收益是四条规则共享同一份 `flatten_join_alias_vars` 结果。

### 取舍四：`__ivm_` 前缀按"字符串前缀"拒，而不是精确名单

放弃的是宽容度。`SELECT i AS "__ivm_foo"` 这种永远不会与任何隐藏列重名的名字也被拒。判据只有 `strncmp(s, "__ivm_", 6) == 0`。

换来的是**命名空间是封闭的**。改写函数会按需添加 `__ivm_count__`、`__ivm_count_<col>`、`__ivm_sum_<col>`、`__ivm_exists_count_<n>__` 等若干列，这个名单随版本增长。若按精确名单拒，每次新增一种隐藏列都要回头改检查器；而前缀预留之后，扩展可以在自己的命名空间里任意增加列名，永远不会与用户列撞车。代价是用户少了一小片命名自由——这一小片本来也不该给。

### 取舍五：检查只做一次，不做每次维护前的复核

放弃的是"防御性"。定义一旦进了目录，后续 `refresh_immv` 与每次基表 DML 的增量维护都不会重新过 `check_ivm_restriction`。若目录里的定义被手工改坏（比如跨大版本 `pg_upgrade` 后节点表示变了），维护路径不会给出"这个形态不支持"这类清晰错误，而是可能在别处失败。

换来的是**维护热路径上零额外成本**。每次基表 DML 都要走一遍维护，若每次都做全树检查，等于给每一条 INSERT 加一次 O(定义规模) 的遍历——而这遍检查在 99.99% 的情况下都会通过。检查一次、信任目录，是"冷路径严格、热路径快"的标准分工。代价由 `restore_immv` 与 `get_immv_def` 承担：升级恢复时会重新反解定义并走一遍完整检查，这正好是"重新获得信任"的时机。

## 边界与常见误解

**误解一：以为 pg_ivm 挂了 `post_parse_analyze_hook`，所以是"解析期"拦截。** 实际没有。`_PG_init` 只注册三样东西：`RegisterXactCallback`、`RegisterSubXactCallback`、把 `object_access_hook` 前插到 `PgIvmObjectAccessHook`。限制检查是 `ExecCreateImmv` 里的一次普通函数调用，位置在 `transformStmt` 之后、`DefineRelation` 之前。所以准确说法是"分析之后、建表之前"，而不是"解析期"。这个区别有实际后果：错误消息里可以出现 `json` 这种**类型名**（`data type json has no default operator class`），因为类型推导已经完成；而纯语法错误（比如 `SELEC i FROM t`）根本到不了这里，`pg_parse_query` 就会先抛。

**误解二：以为 `values(1)` 会被"必须是 SELECT"那道闸门拦住。** 实际不会。PostgreSQL 语法里 `VALUES (1)` 就是一个 `SelectStmt`（`valuesLists` 非空），`IsA(parsetree->stmt, SelectStmt)` 判真，所以 `create_immv` 里那句 `view definition must specify SELECT statement` 对它无效。真正拦下它的是 walker 里 rtable 的 `RTE_VALUES` 判据，报的是 `VALUES is not supported`。同一条输入被两层检查以不同理由处理，是最容易误读源码的地方——看到第一道闸门放行就以为后面没人管了。

**误解三：以为普通 `DISTINCT` 也被拒。** 实际只有 `DISTINCT ON` 被拒。检查器读的是 `hasDistinctOn`，这个字段只在使用 `DISTINCT ON (...)` 时置真；普通 `DISTINCT` 只填 `distinctClause`，而 `distinctClause` 的嵌套限制只在 `sublevels_up > 0` 时生效——顶层的 `DISTINCT` 完全合法，`rewriteQueryForIMMV` 会把它转成 `GROUP BY` 并补一列 `count(*)`，于是它落进聚合视图的既有公式。附带一个推论：**如果检查放在改写之后**，顶层的 `DISTINCT` 已经被转成 `groupClause`，就会撞上"GROUP BY 必须配聚合"那条规则而被误杀。顺序即正确性。

**误解四：以为"通过检查"就等于"这个定义一定能建成功"。** 不等于。检查器只做静态形态判定，`RefreshImmvByOid` 之后的灌数据阶段仍可能失败：定义里的某个 IMMUTABLE 函数在运行时抛错、基表在检查与灌数据之间被并发 DROP、堆交换时锁等待超时。这些失败发生在表已建、目录行已写之后，靠事务回滚撤销，而**不是**由检查器提前拦住。分界线是"能不能只看节点树就判定"。

**误解五：以为 `contain_mutable_functions` 是检查器的一部分。** 不是。它是 `ExecCreateImmv` 里独立的一行，跑在 `check_ivm_restriction` **之前**。所以一条定义同时含 `random()` 和 `LIMIT` 时，报的是 `mutable function is not supported`（带 hint `functions must be marked IMMUTABLE`），`LIMIT` 的问题要等改掉 `random()` 之后才会暴露。两条检查的判据也不同：一条问"这个函数在维护时能不能给出同一个值"，一条问"这个形态能不能被差分维护"。

**误解六：以为列名给多了也在限制检查里报。** 不在。`mv (a, b, c)` 配 `SELECT i, j` 报的 `too many column names were specified` 来自 `rewriteQueryForIMMV` 开头，位置在限制检查**之后**。所以"限制检查失败"与"定义参数不合法"是两条不同阶段的两类错误（`0A000` 与 `22023`）。顺带一提：`create_immv_nodata` 里还有一份同文本的检查，但**永远轮不到它**——改写那一步用的是用户原始目标列的长度，而 `create_immv_nodata` 拿到的是改写后（更长）的目标列。

**误解七：以为 `refresh_immv` 会重新跑一遍限制检查。** 不会。`refresh_immv` 走 `ExecRefreshImmv` → `RefreshImmvByOid`，与 `ExecCreateImmv` 是两条路，`check_ivm_restriction` 只有一个调用点。所以一个"当初合法、后来因为目录被改坏而不再合法"的定义，`refresh_immv` 会照跑不误，直到某处以别的方式失败。同理，`restore_immv` **会**重新检查（它也走 `ExecCreateImmv`），这就是升级恢复能重新获得信任的机制。

**误解八：以为外连接的检查只有"必须等值连接"一条。** 实际有四条，而且后三条比第一条更容易踩。`a LEFT JOIN b ON a.i = b.i` 这条等值条件下，仍可能因为"`a.i` 不在目标列里"、"WHERE 里有 `b.k IS NULL` 这种非空值拒绝谓词"、"目标列里有 `coalesce(b.k, 0)` 这种非 strict 函数"而失败，各自对应一条不同的 hint。四条的共同目的是让"补 NULL 产生的 dangling 元组"可被双向维护——这是另一页的主题，但要记住它的前提是由检查器在这里守住的。

**误解九：以为聚合白名单是"五种函数"。** 按函数名算是五个（`count`/`sum`/`avg`/`min`/`max`），按签名算是五十九个：`count` 两种、`sum` 八种、`avg` 七种、`min` 与 `max` 各二十一种。所以 `sum(money)` 通过而自定义的 `sum(mytype)` 不通过；`max(inet)` 通过而 `max(xml)` 不通过。判据是 `aggfnoid` 与硬编码的 `F_*` 常量逐个比对，PG13 及更早则退化成 `to_regprocedure` 字符串解析——两条实现给出的集合相同，只是写法受版本限制。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `createas.c` | `check_ivm_restriction` | 入口：初始化九个字段，调一次 walker，唯一调用点在 `ExecCreateImmv` |
| `createas.c` | `check_ivm_restriction_walker` | 主体：按 `nodeTag` 分叉，44 条 `ereport` 全部在这里 |
| `createas.c` | `is_equijoin_condition` | 外连接第（一）步：判二元操作符是否 merge/hash 可连接、两侧是否各引用一张表 |
| `createas.c` | `check_aggregate_supports_ivm` | `Aggref` 白名单：PG14+ 按 `F_*` 常量 `switch`，更早版本按字符串数组解析 |
| `createas.c` | `ExecCreateImmv` | 检查的位置：可变函数 → 限制检查 → 改写 → 建表，四步顺序即语义 |
| `createas.c` | `rewriteQueryForIMMV` | 检查之后的第二条防线：列名超量、`GROUP BY` 键不在目标列 |
| `pg_ivm.c` | `create_immv` | 上游：`pg_parse_query` 只认单条 `SelectStmt`，`transformStmt` 产出被检查的 `Query` |
| `pg_ivm.c` | `_PG_init` | 反证：只注册事务/子事务回调与 `object_access_hook`，没有 `post_parse_analyze_hook` |
| `matview.c` | `isIvmName` | `__ivm_` 前缀判据，CTE 名与目标列名两处复用 |
| `matview.c` | `getColumnNameStartWith` | 改写函数用它找回 EXISTS 改写时加进去的计数列 |
| `pg_ivm.h` | `Anum_pg_ivm_immv_viewdef` | 目录列号 2：被检查通过的定义最终以 `nodeToString` 存进这一列 |
| `pg_ivm.h` | `Anum_pg_ivm_immv_ispopulated` | 目录列号 3：检查失败时这一列所在的行根本不会被写入 |

## 参考

- [pg_ivm 官方仓库](https://github.com/sraoss/pg_ivm)：本文所有符号的出处，`createas.c` 里的 walker 与 `sql/pg_ivm.sql` 里的限制用例一一对应。
- [pg_ivm README 的 Restrictions 一节](https://github.com/sraoss/pg_ivm/blob/main/README.md)：上游对"哪些查询不能增量维护"的正式清单，本文逐条给出了对应的源码分支。
- [PostgreSQL CREATE MATERIALIZED VIEW](https://www.postgresql.org/docs/current/sql-creatematerializedview.html)：原生物化视图不受这些限制，对照可知 pg_ivm 的拒绝面来自增量维护而非物化视图语义。
- [PostgreSQL 扩展的钩子与回调](https://www.postgresql.org/docs/current/xfunc-c.html)：`_PG_init` 里能注册哪些钩子、为什么"解析后钩子"需要显式前插，用来核实本文"没有挂分析器钩子"的判断。
- [PostgreSQL 索引与操作符类](https://www.postgresql.org/docs/current/indexes-opclass.html)：解释 `GetDefaultOpClass` 与 btree 默认操作符类的关系，以及 `json` 为何没有等值比较。

## 与主核 / AI 的关系

主核目前没有"按定义自动维护的派生视图"，所有物化结果都是一次性快照。对照这一页，五条工程启示：

1. **能静态判定的不支持，就不要留到运行时才发现。** 检查器用一次遍历把 44 种拒绝形态挡在建表之前，收益是"返回成功"变成一条可依赖的承诺。给 agent 设计工具时同理：工具应当在一开始校验输入的可处理性（而非先执行、失败回滚），因为"失败但没留痕"与"失败留了半成品"对调用方的成本差一个量级。
2. **拒绝的理由要能指导下一步动作。** 44 条消息里有 33 条点名了具体子句，11 条带 hint 说明该改什么。反例是只回一句"不支持的查询"——那等于把定位成本全部推给用户。设计 DSL 或配置校验时，错误消息应当包含"哪个字段/哪种子句"与"改成什么形态可以"。
3. **检查的位置决定失败语义。** 同一套规则，放在建表前是"命令失败、库内无痕"，放在建表后是"要清理半成品"。位置不是风格问题，它直接决定调用方要不要写补偿逻辑。所以"验证放在哪一步"应当作为接口契约的一部分写下来，而不是留给实现者随手决定。
4. **检查只做一次时，必须有一个"重新获得信任"的入口。** 这里的热路径（每次基表 DML 的维护）不复核定义，冷路径（`create_immv` / `restore_immv`）复核。若只有热路径、没有冷路径的复核入口，一旦目录被外部篡改就永久失去保证。任何"缓存校验结果"的设计都要配一个"强制重新校验"的通道。
5. **命名空间要预留，不要靠精确名单。** `__ivm_` 前缀让扩展可以任意增加隐藏列而不改检查器，代价只是用户少了一小片命名自由。反过来，若靠精确名单，每次新增内部字段都要回头改校验逻辑，漏改的表现是"用户列与内部列悄悄撞名"。给 agent 的中间变量、临时文件、会话状态预留一个专属前缀，是同类做法的低成本版本。
