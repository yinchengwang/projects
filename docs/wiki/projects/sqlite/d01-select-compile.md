---
project: sqlite
feature: select-compile
page_type: feature
schema_version: 2
refs:
  - path: src/select.c
    symbols: [sqlite3SelectPrep, sqlite3Select, sqlite3GenerateColumnNames]
---

# SELECT 编译

<figure class="wiki-viz" data-viz="sqlite-d01-select-compile" data-kind="flow-chart" data-title="SQLite SELECT 编译：准备层与代码生成层"></figure>

## 一句话职责

`sqlite3Select` 把一棵已解析、已解析名字的 `Select` 树编译成 VDBE 程序：分配游标、展开 FROM 子句、生成结果列名与类型、组织 WHERE 过滤、GROUP BY 聚合、ORDER BY 排序和 DISTINCT 去重，并决定结果输出去向。

## 先讲个场景

当你写一句 SELECT a, b FROM t WHERE a>1 ORDER BY b，SQLite 并不会把它逐字解释着跑，而是先把它编译成一条 VDBE 字节码程序，再由虚拟机执行。这段编译分两层：sqlite3SelectPrep 做语义准备——展开 FROM 与星号、解析标识符、补齐列类型，它一条指令也不产；sqlite3Select 拿着准备好的树，安排游标、WHERE、GROUP BY、ORDER BY、DISTINCT 与子查询，落成 opcode。

为什么要分两层？因为「这棵树意味着什么」和「这棵树怎么变成指令」是两类问题：前者要回答通配符展开后有几列、名字指向哪个表、比较用什么排序规则；后者只关心按哪条路生成代码。

### 从一条语句看两层分工

一条 SELECT 从解析树到 bytecode 只有两个入口：sqlite3SelectPrep 与 sqlite3Select。前者把树整理成「每列名字、类型、指向都确定」的形态；后者把树翻译成指令。想做「语句为什么执行得慢」的分析，可以从 sqlite3Select 里 WHERE 层返回的 WInfo 入手；想查「列名为什么不对」，则要看准备层与 GenerateColumnNames。

再看子查询：FROM (SELECT ...) 这样的形态在代码生成期有三种可能——协程、物化、扁平化。走哪条并不由 SQL 写法决定，而是由 sqlite3Select 在遍历 FROM 项时逐个判断条件后选出来的。

## 数据结构长什么样

编译期在树上读写的状态有：

- **Select**：pEList（结果表达式列表，每项有 zEName 与 fg.eEName）、pSrc（FROM 子句，SrcList）、pWhere、pGroupBy、pOrderBy、pHaving、pPrior / pNext（复合 SELECT 的前后分支）、pLimit、selFlags 位集（SF_Aggregate、SF_HasTypeInfo、SF_OrderByReqd、SF_Recursive、SF_UFSrcCheck）。
- **Parse**：同一编译上下文里各层共用的临时状态，nErr（错误计数）、pVdbe（正在构造的程序）、colNamesSet（列名是否已定）。
- **AggInfo**：聚合路径的累加器描述：nSortingColumn、pGroupBy、若干 AggInfo_func。
- **sqlite3WhereInfo（WInfo）**：WHERE 层的句柄，whereOutputRowCount / WhereIsOrdered 用来把行数与顺序反馈回来。

结果列的「名字」挂在 Vdbe 上：sqlite3VdbeSetNumCols 定列数，逐列用 sqlite3VdbeSetColName 写入；名字来源按优先级是 AS 别名、源表列名（必要时拼成 表名.列名）、最后回退 column%d。

### 位集 selFlags 上的几个关键位

SF_Aggregate 标「这个 SELECT 带聚合或 GROUP BY」，聚合路径的开关；SF_HasTypeInfo 是准备层已完成幂等检查；SF_OrderByReqd 表示 ORDER BY 不能删；SF_Recursive 表示递归 CTE 内部；SF_UFSrcCheck 用于 UPDATE...FROM 的目标表名冲突检查。这些位在 sqlite3Select 的各处分支里被读改。

### Expr 与 ExprList

结果列表、WHERE、GROUP BY、ORDER BY、HAVING 都是 Expr 或 ExprList。Expr 是表达式树的节点（op 字段是语法记号，如 TK_COLUMN、TK_AGG_FUNCTION、TK_FUNCTION），ExprList 是带序号的表达式数组（nExpr 长度）。聚合分析 sqlite3ExprAnalyzeAggregators 会遍历这些树，把 TK_AGG_FUNCTION 节点改指向 AggInfo。

### UPDATE...FROM 的冲突检查

当 SELECT 是以 UPDATE...FROM 的形式被编译（SF_UFSrcCheck 置位）时，三端的表名必需互不相同（目标表与 FROM 中的表名），否则报 ambiguous column name 一类错误。

### 结果列的去向：eDest

pDest 指向的结果目的地决定代码怎样输出：SRT_Output 交给 VDBE 寄存器、SRT_EphemTab 写临时表（物化子查询的结果）、SRT_DistQueue / SRT_DistFifo 用于 UNION 一类的去重队列、SRT_Coroutine 走协程、SRT_Exists 用于 EXISTS 求值、SRT_Discard 则是「只算不交」的丢弃。IgnorableDistinct 正是按这个字段判断 DISTINCT 与 ORDER BY 是否可以省掉。

### 表达式与列名的元数据

Expr 上有 op（记号）与 affExpr（仿射表达式信息）、flags；列节点 TK_COLUMN 带 iTable（第几个 FROM 项的游标号）与 iColumn（该表第几列，负数表示 rowid）。ExprList 每项的 zEName 是列名，fg.eEName 记名字来源：来自 AS 记为 ENAME_NAME。结果列的类型由 sqlite3ExprAffinity 等函数从表达式推出后再写进 Vdbe。

### AggInfo 里的两个滑块

AggInfo 的 nSortingColumn 是排序键列数、pGroupBy 指向 GROUP BY 的 ExprList，另有 aFunc[] 数组，每项描述一个聚合函数：pF / pFunc（函数定义）、iDistinct（是否 DISTINCT）、iOBTab（专用排序表号）、pFExpr。sDistinct 与 sAggInfo 都是 sqlite3Select 的局部变量。

### 排序与去重的临时表

sSort 是 SQLite 内部的结构，pOrderBy 是要排的列表、eTnctType 是排序器类型、pOBTab 是排序临时表的游标号。DISTINCT 用 OP_OpenEphemeral 开表，GROUP BY 用 OP_SorterOpen 开排序器，两者都在收尾时按计划器反馈决定是否改成空操作。

### 子查询在 FROM 里长什么样

FROM 项（SrcItem）上的 pSub 指向子查询的 Select，pTab 是给这个子查询临时造的 Table（列名来自子查询结果列），iCursor 是分配好的游标号；### 后面 flattenSubquery 能否成功，取决于子查询有没有聚合、DISTINCT、LIMIT 等不可扁平化的成分。

## 一次操作里数据怎么变

### 一次编译走到哪一步

1. 入口：sqlite3Select 取 db，sqlite3GetVdbe 拿程序；p==0 或 pParse->nErr 非零直接返回 1；SQLITE_SELECT 授权检查失败也返回 1。
2. 准备：sqlite3SelectPrep(pParse, p, 0) 依次走三步，每步之后看 pParse->nErr。
3. 列名：目的地是 SRT_Output 时 sqlite3GenerateColumnNames，末尾 generateColumnTypes 补类型。
4. FROM：遍历 pTabList->nSrc，逐项做外连接强度削弱（FULL/LEFT JOIN 在「该表不可能是 NULL 行」时可降级为 JOIN）、子查询列数检查、子查询 ORDER BY 删除判断与 flattenSubquery 扁平化尝试。
5. 主路径：非聚合时 sqlite3WhereBegin 选索引；聚合时构造 AggInfo、分析聚合函数，GROUP BY 用排序器或 WHERE_GROUPBY 直出。
6. 收尾：generateSortTail 生成排序输出循环，sqlite3VdbeResolveLabel 闭合 LIMIT 目标，rc = (pParse->nErr>0)。

### 一个能说明整套流程的细节

SELECT count(*) FROM t 被 isSimpleCount 认出后不走通用累加器，而是优先挑一个最小的索引直接 OP_OpenRead + OP_Count + OP_Close；挑索引的条件是 bUnordered==0、szIdxRow<pTab->szTabRow、pPartIdxWhere==0。

### WHERE 层返回了什么

sqlite3WhereBegin 选完计划返回 pWInfo，里面带 rows（估算输出行数）与 orderBy（计划是否已按某顺序出数）。sqlite3Select 用 whereOutputRowCount 覆盖 p->nSelectRow；若 WhereIsOrdered 的返回值等于 sSort.pOrderBy->nExpr，说明计划器已按 ORDER BY 的列序输出，于是把 sSort.pOrderBy 置 0、之前开的排序临时表 sqlite3VdbeChangeToNoop 改空。

### 聚合路径为什么用排序器

有 GROUP BY 时，若计划器不能直接按组序出数（WhereIsOrdered(pWInfo) != pGroupBy->nExpr），就 OP_SorterInsert 把每一行插进排序器，OP_SorterSort 排出次序，再用 OP_Compare 比较相邻两组的键：组一变，OP_Gosub 进「输出子程序」，OP_Gosub 进「resetAccumulator」清零累加器。

### OFFSET 与 LIMIT 为什么要拖到最后才闭合

LIMIT 的跳转目标 iEnd 在 sqlite3Select 里延迟到所有分支之后才 sqlite3VdbeResolveLabel(v, iEnd)：因为前面任一分支（排序、去重、聚合输出）都可能提前 hits。而 OFFSET 要在去重之后生效，所以带 DISTINCT 的语句不能把 DISTINCT 优化掉。

### 一个 EXISTS 子查询的产物

sqlite3Select 处理 SRT_Exists 时，把它当作「只问有没有一行」：把 ORDER BY 摘掉、可能把 DISTINCT 保留（取决于 LIMIT/OFFSET），然后走相同的 WHERE 代码生成，只是结果不交给调用方而是设「找到了」。OP_Once 用于保证只求值一次的子查询。

### 复合 SELECT 走 multiSelect

遇到复合 SELECT（UNION / UNION ALL / INTERSECT / EXCEPT）时，sqlite3Select 不再自己按 FROM 生成，而是转给 multiSelect 处理：它把每个分支当独立 SELECT 递归编译，再用 OP_Compound 需要的临时表与去重手段拼起来，列名由最左分支决定（GenerateColumnNames 开头的 while(pSelect->pPrior) 跳转到最左分支）。

## 边界与常见误解

常见误解与边界：

- 以为准备阶段会生成字节码：不会，它只改树（展开通配符、绑定名字、补类型）。
- 以为列名由表定义决定：名字唯一正式的保证只有 AS 子句那一档，其余是历史兼容行为。
- 以为 ORDER BY 永远保留：目的地为 SRT_Exists / SRT_Discard / SRT_DistQueue 等时 ORDER BY 会被摘掉并登记释放；子查询的 ORDER BY 在六个条件同时成立时也会被删。
- 以为 DISTINCT 总能省掉：SRT_Exists 且带 LIMIT/OFFSET 的形态要保留，因为 OFFSET 必须作用在去重之后。
- 以为排序与去重索引都是按最终计划开的：代码生成先无条件开，随后按计划器反馈用 sqlite3VdbeChangeToNoop / sqlite3VdbeChangeOpcode 改掉。

- 以为 FROM 项的游标号在优化之后才分配：sqlite3SrcListAssignCursors 在 sqlite3SelectExpand 里就分好了，目的是让后续的寄存器、OP_Open 都能引用稳定编号。
- 以为扁平化总是好事：flattenSubquery 只在条件满足时才把子查询并进父查询，带聚合或 GROUP BY 的子查询通常留在物化路径。
- 以为外连接只能原样生成：当能证明右表不会产生 NULL 行时（ExprImpliesNonNullRow），LEFT JOIN 可降级为 JOIN，FULL 与 RIGHT 也按同样思路处理。

- 以为 SELECT 编译只调一次 sqlite3Select：涉及子查询、视图视图层与复合语句时，sqlite3Select 会被递归或多次调用。
- 以为 ORDER BY 里可以用结果列序号：代码生成阶段会先把序号解析成对应的表达式（按 pEList）。

## 机制是什么

SQLite 的 SELECT 编译分成两层：

- **准备层** `sqlite3SelectPrep` 负责语义准备，不产生字节码。它按固定顺序做三件事——`sqlite3SelectExpand` 展开 FROM 子句与通配符、`sqlite3ResolveSelectNames` 解析标识符与绑定表达式、`sqlite3SelectAddTypeInfo` 补齐子查询结果集的列类型与排序规则。函数开头有 `SF_HasTypeInfo` 幂等检查，已准备过的 `Select` 直接返回。
- **代码生成层** `sqlite3Select` 负责把准备好的树翻译成 VDBE 指令。它按顺序安排：丢弃无意义的 ORDER BY（`IgnorableDistinct` 场景）、调用 `sqlite3SelectPrep`、检查 UPDATE...FROM 的目标表名冲突（`SF_UFSrcCheck`）、在 `SRT_Output` 目的地下调用 `sqlite3GenerateColumnNames` 定下结果列名、窗口函数改写（`sqlite3WindowRewrite`）、FROM 子句级优化（外连接强度削弱、子查询扁平化）、复合 SELECT 转交 `multiSelect`、EXISTS 转连接、WHERE 常量传播，然后进入 FROM 子句代码生成与聚合/非聚合两条主路径。

`sqlite3Select` 的返回值语义是 `rc = (pParse->nErr>0)`：返回 0 表示编译成功，非 0 表示解析上下文中已记录错误。函数体内所有出错路径统一 `goto select_end` 汇合，错误信息由各处 `sqlite3ErrorMsg` 写入 `pParse`。

## 怎么实现的

1. **入口与前置检查**：`sqlite3Select` 取 `pParse->db`，通过 `sqlite3GetVdbe` 拿到待构造的 Vdbe。若 `p==0` 或 `pParse->nErr` 非零直接返回 1；否则先做 `sqlite3AuthCheck(pParse, SQLITE_SELECT, 0, 0, 0)` 授权检查，失败即返回 1。

2. **ORDER BY 与 DISTINCT 的先行裁剪**：当 `IgnorableDistinct(pDest)` 为真时（目的地为 `SRT_Exists`、`SRT_Discard`、`SRT_DistQueue`、`SRT_DistFifo`），若存在 `p->pOrderBy` 就用 `sqlite3ParserAddCleanup(pParse, sqlite3ExprListDeleteGeneric, p->pOrderBy)` 把它从树上摘掉并置 `p->pOrderBy = 0`。DISTINCT 的清除带一个例外：目的地为 `SRT_Exists` 且 `p->pLimit` 非空而 `p->pLimit->pRight==0` 时不清除，因为此时 OFFSET 必须作用在去重之后。

3. **准备阶段**：`sqlite3SelectPrep(pParse, p, 0)`。`sqlite3SelectPrep` 依次调用 `sqlite3SelectExpand`、`sqlite3ResolveSelectNames`、`sqlite3SelectAddTypeInfo`，每步之后检查 `pParse->nErr`，出错即返回。`sqlite3SelectExpand` 内部的 `selectExpander` 会调用 `sqlite3SrcListAssignCursors` 给 FROM 子句各项分配 VDBE 游标号，为 FROM 中的子查询构造临时 `Table` 结构，并展开 `*` 与 `TABLE.*`。

4. **结果列名**：`pDest->eDest==SRT_Output` 时调用 `sqlite3GenerateColumnNames(pParse, p)`。该函数先 `sqlite3VdbeSetNumCols(v, pEList->nExpr)` 设定结果列数，再逐列决定名字：`AS` 子句给出的名字优先级最高（`pEList->a[i].zEName` 且 `fg.eEName==ENAME_NAME`）；否则当 `srcName` 为真且表达式是 `TK_COLUMN` 时取源表列名，`iColumn<0` 时改用 `pTab->iPKey` 指向的行键，若连行键列号也小于 0 则名字为 `"rowid"`；`fullName` 为真时名字拼成 `"表名.列名"`；其余情况回退到 `sqlite3MPrintf(db, "column%d", i+1)`。函数以 `generateColumnTypes(pParse, pTabList, pEList)` 收尾补列类型。复合 SELECT 的列名由最左分支决定，函数开头 `while( pSelect->pPrior ) pSelect = pSelect->pPrior;` 完成这一跳转。函数还受 `pParse->colNamesSet` 保护，重复调用直接返回。

5. **FROM 子句优化与子查询代码生成**：`sqlite3Select` 遍历 `pTabList->nSrc` 每一项。外连接强度削弱的条件是 `pItem->fg.jointype` 含 `JT_LEFT` 或 `JT_LTORJ`，且 `sqlite3ExprImpliesNonNullRow` 判定该表不可能是连接的 NULL 行，且 `OptimizationEnabled(db, SQLITE_SimplifyJoin)` 成立——此时按 `FULL JOIN → RIGHT JOIN`、`LEFT JOIN → JOIN`、`RIGHT JOIN → JOIN` 逐级改写 `pItem->fg.jointype`。对 FROM 中的子查询，先检查视图声明列数与子查询列数是否一致（`pTab->nCol != pSub->pEList->nExpr` 时报 `expected %d columns for '%s' but got %d`），再依次跳过 `MATERIALIZED` CTE（`pItem->u2.pCteUse->eM10d==M10d_Yes`）和聚合子查询（`pSub->selFlags & SF_Aggregate`），随后判断是否删除无意义的子查询 ORDER BY（条件见下），最后调用 `flattenSubquery(pParse, p, i, isAgg)` 尝试把子查询并入父查询。子查询的代码生成有四条互斥路径：`fromClauseTermCanBeCoroutine` 为真时走协程（`OP_InitCoroutine` + `sqlite3SelectDestInit(&dest, SRT_Coroutine, ...)` + `sqlite3VdbeEndCoroutine`）；CTE 已生成物化代码时走 `OP_Once` + `OP_Gosub` + `OP_OpenDup`；`isSelfJoinView` 命中时复用前一项已物化的视图（`OP_Gosub` + `OP_OpenDup`）；否则走物化路径（`OP_Goto` 跳到 `OP_Return` 之后，`sqlite3SelectDestInit(&dest, SRT_EphemTab, pItem->iCursor)`）。

6. **非聚合路径**：当 `!isAgg && pGroupBy==0` 时，先按需 `OP_OpenEphemeral` 开一个 DISTINCT 临时表（`sqlite3VdbeChangeP5(v, BTREE_UNORDERED)`，`sDistinct.eTnctType = WHERE_DISTINCT_UNORDERED`），再调用 `sqlite3WhereBegin(pParse, pTabList, pWhere, sSort.pOrderBy, p->pEList, p, wctrlFlags, p->nSelectRow)` 交给 WHERE 层选索引，`pWInfo==0` 即出错退出。计划器回报的输出行数 `sqlite3WhereOutputRowCount(pWInfo)` 若小于 `p->nSelectRow` 就用前者覆盖；目的地位于 `SRT_DistQueue` 到 `SRT_DistFifo` 之间时再减去 `Tuning(30,1)`（UNION 隐含 DISTINCT 的代价折扣）。若计划器已能按 ORDER BY 顺序出数（`sqlite3WhereIsOrdered(pWInfo) == sSort.pOrderBy->nExpr`），就把 `sSort.pOrderBy` 置 0 并用 `sqlite3VdbeChangeToNoop` 把之前开的排序临时表改成空操作。最后 `selectInnerLoop` 生成内层循环，`sqlite3WhereEnd(pWInfo)` 收尾。

7. **聚合路径**：当存在聚合函数或 GROUP BY 时进入 `else` 分支。若有 `pGroupBy`，先把结果集与 GROUP BY 之间的别名清零（`pItem->u.x.iAlias = 0`），并把 `p->nSelectRow` 压到 66——`assert( 66==sqlite3LogEst(100) )` 说明这是 LogEst 刻度下 100 行对应的估值上限。随后构造 `AggInfo`，设置 `pAggInfo->nSortingColumn` 与 `pAggInfo->pGroupBy`，用 `sqlite3ExprAnalyzeAggList` 分析结果列表与排序列表中的聚合函数，`sqlite3ExprAnalyzeAggregates` 分析 HAVING。若 GROUP BY 与 ORDER BY 列表相同（`sqlite3CopySortOrder` 成立且 `sqlite3ExprListCompare` 返回 0），置 `orderByGrp = 1`。有 GROUP BY 时先 `OP_SorterOpen` 开排序器，随后 `sqlite3WhereBegin` 传入 `WHERE_GROUPBY`（`sDistinct.isTnct==2` 时改传 `WHERE_DISTINCTBY`）与可选的 `WHERE_SORTBYGROUP`；若计划器不能直接按组序出数（`sqlite3WhereIsOrdered(pWInfo) != pGroupBy->nExpr`），走 `OP_SorterInsert` + `OP_SorterSort` 的排序路径，用 `OP_Compare` 比较前后两组键值，组变化时 `OP_Gosub` 到输出子程序并 `OP_Gosub` 到 `resetAccumulator` 重置累加器。无 GROUP BY 时分两种：`isSimpleCount` 命中 `SELECT count(*) FROM <tbl>` 形态时直接发 `OP_OpenRead` + `OP_Count` + `OP_Close`，并在其中挑选 `bUnordered==0 && szIdxRow<pTab->szTabRow && pPartIdxWhere==0` 的最小索引；否则走通用累加器路径，`sqlite3WhereBegin` 传入 `minMaxFlag|distFlag`，`updateAccumulator` 生成累加代码，`finalizeAggFunctions` 收尾。

8. **排序与收尾**：若 `sSort.pOrderBy` 仍非空，`generateSortTail` 生成排序输出循环。最后 `sqlite3VdbeResolveLabel(v, iEnd)` 闭合 LIMIT 跳转目标，`rc = (pParse->nErr>0)` 决定返回值。

9. **错误与清理**：所有失败路径跳到 `select_end`，其中 `sqlite3ExprListDelete(db, pMinMaxOrderBy)` 释放 min/max 优化期间追加的 ORDER BY 列表。`sqlite3SelectPrep` 内的 `sqlite3SelectExpand` 在 `pParse->nErr` 时立即中止后续步骤。

## 关键取舍

- **源码事实：**`sqlite3SelectPrep` 用 `SF_HasTypeInfo` 位做一次性检查，展开、名字解析、类型补齐三步严格按此顺序，且每步后立即检查 `pParse->nErr`。**架构推论：**展开必须先于名字解析，因为解析需要知道通配符展开后的实际列集合；而类型补齐必须最后做，因为子查询结果集的列类型依赖已经解析完成的标识符。顺序反了会导致列数或类型信息与最终结果集不匹配。

- **源码事实：**`sqlite3Select` 返回 `rc = (pParse->nErr>0)` 而不是直接返回 `SQLITE_OK`/`SQLITE_ERROR`，错误详情由 `sqlite3ErrorMsg` 写入 `pParse`。**架构推论：**错误集中在 `pParse` 一处，调用方只需在编译结束后统一检查 `pParse->nErr` 与 `db->mallocFailed`，不必逐层传递错误码；代价是错误发生点与错误消息分离。

- **源码事实：**编译期同时生成排序索引和 DISTINCT 索引，随后按计划器反馈用 `sqlite3VdbeChangeToNoop` / `sqlite3VdbeChangeOpcode` 把不再需要的指令改掉（`OP_OpenEphemeral` 改成 `OP_Noop`，或在 `p->iLimit==0` 时改成 `OP_SorterOpen` 并置 `SORTFLAG_UseSorter`）。**架构推论：**先无条件生成再回头裁剪，避免了在生成排序代码之前就确定计划形态所必需的额外往返；代价是生成阶段要短暂持有最终不会使用的游标号。

- **源码事实：**删除 FROM 子句子查询的 ORDER BY 需同时满足六个条件：外层有 ORDER BY 或 FROM 项数大于 1、子查询无 LIMIT、子查询无 `SF_OrderByReqd`/`SF_Recursive`、外层无 `SF_OrderByReqd`、且 `OptimizationEnabled(db, SQLITE_OmitOrderBy)` 成立。**架构推论：**删掉子查询的 ORDER BY 会改变行的产生顺序，进而改变外层 LIMIT/聚合函数的输入顺序，因此只在能证明外层顺序由别处保证时才删除。

- **源码事实：**聚合路径把 `p->nSelectRow` 压到 66，且该值由 `assert( 66==sqlite3LogEst(100) )` 锚定。**架构推论：**聚合查询的输出行数上限等于分组数，用 100 行对应的 LogEst 估值作为上界，是为了让代价模型在"行数极多"时不再区分 100 行和更多行，避免分组数无界增长拖慢估算。

- **源码事实：**`sqlite3GenerateColumnNames` 对 `AS` 子句名字的优先级最高，`SQLITE_FullColNames` 决定是否拼成 `"表名.列名"`，而 `SQLITE_ShortColNames` 与 `fullName` 任一成立都会让 `srcName` 为真。**架构推论：**这三条开关互相独立地覆盖了"别名优先""短名""全名"三种历史行为；函数注释明确写道 SQLite 对列名唯一的正式保证只有 `AS` 子句这一条，其余是为了不破坏历史应用而保留的。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/select.c` | `sqlite3SelectPrep` | SELECT 准备层：依次做展开、名字解析、类型补齐，受 `SF_HasTypeInfo` 幂等保护 |
| `src/select.c` | `sqlite3Select` | SELECT 代码生成层：分配游标、FROM 子句优化与子查询代码生成、WHERE 委托、聚合与排序分支、错误汇合到 `select_end` |
| `src/select.c` | `sqlite3GenerateColumnNames` | 决定结果列数与每列的名字（`AS` 优先、源表列名、`表名.列名`、回退 `column%d`），并触发列类型生成 |

## 与主核 / AI 的关系

本页描述的是 SQLite 自身的查询编译器，与主核（`engine/db/` 自研多模态数据库内核）的查询层只在"从解析后的语法树生成可执行计划"这一抽象形态上对应：两边都把规划分成"语义准备"与"代码生成"两个阶段，但主核不生成 VDBE 字节码，而是构造自己的算子节点树。AI 侧没有直接对应实现；本页可作为 AI 理解 SQLite "语义准备与代码生成分离"这一设计模式的材料。

## 参考

- [SQLite 官方文档：SELECT 语句](https://sqlite.org/lang_select.html) —— SELECT 语法与 DISTINCT / GROUP BY / ORDER BY / LIMIT 的标准语义
- [SQLite 官方文档：查询优化器概览](https://sqlite.org/optoverview.html) —— 规划器如何挑选索引、JOIN 顺序与代价估算
- [SQLite 源码：src/select.c](https://github.com/sqlite/sqlite/blob/master/src/select.c) —— 本页全部符号的实现文件
- [SQLite 官方文档：架构总览](https://sqlite.org/arch.html) —— 从 SQL 文本到 B-Tree 的整体分层
