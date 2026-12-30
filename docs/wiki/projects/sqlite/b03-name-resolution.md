---
project: sqlite
feature: name-resolution
page_type: feature
schema_version: 2
refs:
  - path: src/resolve.c
    symbols: [sqlite3ResolveExprNames, sqlite3ResolveSelectNames, sqlite3ResolveOrderGroupBy]
---

# 名称解析

<figure class="wiki-viz" data-viz="sqlite-b03-name-resolution" data-kind="flow-chart" data-title="SQLite 名称解析：NameContext 链与 resolveExprStep"></figure>

## 一句话职责

SELECT t.a, b FROM t WHERE t.a = 1 里，名字 t.a 和 b 在语法树里只是一串字符：解析器要决定它们「指向哪个库、哪张表、哪一列、哪个游标」。这一步叫名称解析，在 resolve.c 里做：遍历表达式树，碰到名字就查当前的 NameContext，命中之后把那个 Expr 节点改成 TK_COLUMN。

场景一：SELECT b FROM t —— 先在本层 FROM 的表里找列 b；找不到再看 select 的结果集别名；再找不到就顺着 pNext 往外层找（相关子查询）。

场景二：SELECT x.b FROM main.x —— 带库名的三节名：先按 X 找 db->aDb 里的 Schema，再找表，再找列。

场景三：歧义。SELECT a FROM t1, t2 两个表都有 a —— 报错 ambiguous column name。

这一页讲三件事：NameContext 这个上下文长什么样（机制）、名字的三种形态怎么找（实现）、以及找不到时错误怎么报（边界）。

名称解析把语法树里的表名/列名绑定到模式中的具体对象：把 `Z`、`Y.Z`、`X.Y.Z` 三种形态的名字解析成「哪个库、哪张表、哪一列、哪条游标」，并对别名、歧义、越界等情况报出确定的错误。

## 先讲个场景

### 为什么解析在编译期完成

名字一旦绑定成列号，执行时就不需要再查任何字符串了：VDBE 的指令里存的是 iTable（游标号）与 iColumn（列号）。这让执行路径变得极简，也让「改表结构后要重新 prepare」成为必然 —— 绑定结果写在表达式树里，schema 变了就不成立。

### 为什么要有外层链

相关子查询 SELECT * FROM t WHERE EXISTS(SELECT 1 FROM s WHERE s.x = t.y) 里的 t.y 属于外层的 t。NameContext 的 pNext 链就是为此存在：内层解析到 t.y 时会一层层往外找，找到后在外层 NC 的 nRef 上加一 —— 这个计数让优化器知道该子查询是相关的、结果随外层每行变化。

### 场景四：同名别名的遮蔽

SELECT id AS a FROM t1，同时 FROM 里还有一个叫 a 的表 —— 结果集别名 a 优先于表名 a，但仅限结果集里出现的名字。这类优先级规则（别名先于真名、内层先于外层）都在 resolve 里一条条实现，语法树本身并不知道谁优先。

### 场景五：UPDATE / DELETE 里的名字

UPDATE t SET x = y 的 y 要么是表里的列、要么是行值引用；解析时同样走 NameContext。WHERE 里出现子查询时情况更麻烦：解析器要在子查询内部与外层来回切上下文，这也是 Delete/Update 编译比 SELECT 更绕的原因。

## 数据结构长什么样

NameContext 是「当前正在解析的名字可以指向哪里」的描述。它挂在 Parse 上的一条链里：pNext 指向外层（父查询）的 NameContext，链尾是 NULL（最外层）。字段包括 pSrcList（FROM 里的来源表列表：表名、别名、游标号）、uNC 联合体（按场景装 pEList / pAggInfo / pUpsert / iBaseReg）、nRef（本层已解析的名字计数，用来判断子查询是否相关）、nNcErr（本层累计的错误数）、ncFlags（NC_* 位标志）。

ncFlags 每一位都对应一句「此处允许什么」：NC_AllowAgg 允许聚合函数、NC_AllowWin 允许窗口函数、NC_NoSelect 禁止下钻进子查询、NC_IsDDL 表示正在编 DDL。源码在 sqliteInt.h 里用 assert 把这些常量与 Expr/Select 的对应位钉成相等 —— 它们其实是同一套位，借两个名字给不同层读。

解析的「输出」不是新树：Expr 节点被就地改写。命中一列后 Expr.op 变成 TK_COLUMN、iTable 存该表在 FROM 中的游标号（-1 表示 rowid）、iColumn 存列号、y.pTab 指向 Table 结构、affExpr 记录亲和性。

### SrcList 与 SrcItem

SrcList 是一张来源表数组：nSrc 个 SrcItem；SrcItem 里 zName（表名）、zAlias（别名）、iCursor（游标号）、pTab（指向 Table）、fg（标志位，如 JT_LEFT/JT_RIGHT 等）。名字解析找「Y.Z」的 Y 时，就是在这些 SrcItem 的 zName/zAlias 上比 —— 别名优先于真名。

### Expr 节点的字段

Expr 是表达式树的通用节点：op（节点类型，TK_ID/TK_COLUMN/TK_STRING…）、affExpr（亲和性）、iTable（表在 FROM 里的游标号）、iColumn（列号）、u.zToken（字符串或名字）、y.pTab（Table 指针）、pLeft/pRight。解析前 op 是 TK_ID、u.zToken 是名字；解析后 op 变 TK_COLUMN、iColumn 是列号 —— 同一个节点换了含义。

### Table 与列描述

Table 里 aCol 是列数组（每列 zCnName、eType、notNull、pDflt），iPKey 是 INTEGER PRIMARY KEY 列的序号（没有则 -1）。解析时在 aCol 中按名字找列，返回列号；rowid 被当成一个虚拟列，用特殊列号 -1 表示。

### Walker

Walker 是遍历器：xExprCallback 处理每个 Expr 节点，xSelectCallback 处理 Select 结构，walk 结果（WRC_Continue / WRC_Prune / WRC_Abort）决定是否继续或中止。名称解析的 walker 把 expr 回调设成 resolveExprStep，把 select 回调设成 resolveSelectStep，w.u.pNC 指向当前上下文。

### Parse 上的名字解析入口字段

Parse 里有 pNewTable（正在建的表的 Table 指针）、pSrcList（当前语句的来源表）、pAuxlist、nErr（累计错误数）、rc（错误码）、pOuterNC（外层 NameContext）。这些字段把「当前在解析哪条语句、它的上下文是什么」固定下来，resolve 的每个步骤都从这里取信息。

### SrcItem 上的标志位

SrcItem 的 fg 是 JT_* 位标志（JT_INNER、JT_LEFT、JT_RIGHT、JT_CROSS 等），记录 JOIN 类型。名字解析不看它，但它在同一个数组里 —— 这提醒我们 SrcList 的一份数据被优化器、解析器、代码生成器共享，谁都能读，改则要谨慎。

### 名字解析用到的游标号约定

FROM 里每个来源表在 Prepare 时分配一个游标号（iCursor），同时是 VDBE 的寄存器基址组。Expr.iTable 就存这个号 —— 所以「别名命中」最终不是把名字换成一个字符串，而是换成一个运行时可寻址的整数。行值（row value）出现在 >1 列的等式里时，会产生一个 rowid 游标（-1）与若干列游标。

## 一次操作里数据怎么变

一次 sqlite3ResolveExprNames(pNC, pExpr) 的大致步骤：① 保存并清零 NC_HasAgg、NC_MinMaxAgg、NC_HasWin、NC_OrderAgg 四个聚合标志；② 构造 Walker（xExprCallback = resolveExprStep，xSelectCallback = resolveSelectStep）；③ 调 sqlite3WalkExprNN 走完整棵树；④ 把这四个位的结果并回 pExpr 的 EP_* 属性；⑤ 返回 pNC->nNcErr>0 || w.pParse->nErr>0。

resolveExprStep 里对 TK_ID 的处理：先走「结果集别名」这条路 —— 拿当前 NC 的 uNC.pEList 去匹配（当 NC_UEList 置位）；再走「FROM 来源表」这条路 —— 在 pSrcList 的每个 SrcItem 里按名字匹配（表名或别名）；找不到就在外层 NameContext 里递归。

名字的三种形态：Z 与 Y.Z 和 X.Y.Z。带两点的是「库.表.列」：先在 db->aDb 里按库名找 Schema，再在该 Schema 的表中找。带一点的是「表.列」：在当前的来源表里找那个表名或别名。不带点的是裸列名：本层 → 别名 → 外层逐层找。

终端结果：命中则把 Expr 就地改写成 TK_COLUMN 并把 y.pTab、iColumn 填好；不命中则 sqlite3ErrorMsg 报 no such column —— 错误消息里带着原始名字，方便排查。

### 一次 resolveExprStep 的判定顺序

先看 Expr.op：若是 TK_ID（名字），先按结果集别名匹配（pEList 里 azName 与 zName 相同者），命中则用该表达式的副本替换当前节点；否则在 pSrcList 里逐个 SrcItem 比表名/别名；都没命中且当前 NC 有 pNext，就递归到外层（nRef 加一表示「用到了外层的名字」）。

### 一次 SELECT 列表的解析

sqlite3ResolveSelectNames 逐个表达式调 sqlite3ResolveExprNames；一个 SELECT 的 pEList 解析完之后把它的列名（azName）记到 NC 的 uNC.pEList 上（NC_UEList 置位）—— 这样后面的 WHERE、ORDER BY 里就能用 SELECT 列表里的别名。

### 一次 ORDER BY / GROUP BY 的解析

sqlite3ResolveOrderGroupBy 处理排序和分组里出现的「整数」：SELECT a, b FROM t ORDER BY 2 —— 2 是一个数字，要按「SELECT 列表的第 2 列」来解析（而不是字面量 2）。函数在 pEList 里按位置找那一列并改写引用。数字超出列数则报错。

### 一次错误：no such column

resolveExprStep 找不到列时调 sqlite3ErrorMsg(pParse, "no such column: %T", pExpr) —— %T 是 SQLite 的错误格式符，会把 Expr 按原始文本打印出来。错误记到 Parse 上，解析继续往下走（累计多条），最后由 sqlite3ResolveExprNames 的返回值决定。

### 一次全限定名字 X.Y.Z 的判定

X 只可能是库名（main/temp 或 ATTACH 进来的名字）。resolveExprStep 用 sqlite3LocateTable 在这三者上查表。X 这节支持字面量字符串 main，也支持标识符（main）—— 语法层两者都允许。查不到就报 no such table: X.Y。

### 从 TK_ID 到 TK_COLUMN 的字段变化

一次成功解析会把节点的 op 从 TK_ID 改为 TK_COLUMN，同时清掉 u.zToken、把 iTable/iColumn 填上；而对「结果集别名」的命中，则要用 exprDup 把对应表达式复制过来替换整个节点。后面还要再看 affExpr 的亲和性。

## 边界与常见误解

不负责语法树的构造（B02），也不负责生成执行代码（C 组）—— 名字解析结束时，表达式里不再有「名字」，只剩列引用，后续只看 TK_COLUMN。

边界由页面清单的 boundary 条目规定：名字解析负责绑定与歧义报错，其余不在此页。

- 不负责构造树

解析器给出的是语法树；名字解析只是改写它 —— 树的形状（哪些节点、怎么嵌套）不归它管，那是 B02 的事。

- 不负责生成代码

解析完成后表达式树里只剩 TK_COLUMN 与各种操作符节点；怎么把它们变成 VDBE 指令，是 C 组（表达式代码生成）的事。

- NC_NoSelect 就是「不下钻」

有些上下文（例如聚合函数的参数里）不允许出现子查询。这时 NC_NoSelect 置位，遍历器把 Select 回调置空 —— 解析不会进入子查询节点。这个开关的意义在于「让不合法的 SQL 在编译期就报错」。

- 相关子查询的 nRef 是计数不是布尔

nRef 累加的是「引用了几个外层的名字」，一个子查询可能引用多个外层列。这个数字后来被用在「能否缓存子查询结果 / 是否需要每行重算」的判断上。

- 别名可以遮蔽真名

SELECT a AS a FROM t 与 SELECT id AS name FROM t 中，结果集别名在同一层优先于来源表的列名。这是标准 SQL 的行为，但容易让人误以为「真名总是优先」。

## 机制是什么

边界（依据条目 `boundary`）：负责把语法树里的表名/列名绑定到模式里的具体对象，处理别名与歧义报错；不负责语法树的构造（B02）、不负责生成执行代码（C 组）。

整个机制建立在一个数据结构上：`NameContext`（定义在 `src/sqliteInt.h`）。它描述「当前正在解析的名字可以指向哪里」，字段包括：

- `pSrcList`：当前层 FROM 子句的来源表列表（`SrcList`），表名、别名、游标号都在这里。
- `uNC`：联合体，按场景装 `pEList`（结果集列清单，用于别名匹配）、`pAggInfo`、`pUpsert`、`iBaseReg`。
- `pNext`：指向外层（父查询）的 NameContext，构成一条从内到外的链；`NULL` 表示最外层。
- `nRef`：本层已解析的名字计数，用于判断子查询是否相关（correlated）。
- `nNcErr`：本层累计的解析错误数。
- `ncFlags`：一组 `NC_*` 位标志，控制「此处允许什么」。`src/sqliteInt.h` 里定义了 `NC_AllowAgg`（`0x000001`，此处允许聚合函数）、`NC_PartIdx`（`0x000002`）、`NC_IsCheck`（`0x000004`）、`NC_GenCol`（`0x000008`）、`NC_HasAgg`（`0x000010`）、`NC_IdxExpr`（`0x000020`）、`NC_SelfRef`（`0x00002e`）、`NC_Subquery`（`0x000040`）、`NC_UEList`（`0x000080`，`uNC.pEList` 有效）、`NC_UAggInfo`、`NC_UUpsert`、`NC_UBaseReg`、`NC_MinMaxAgg`（`0x001000`）、`NC_AllowWin`（`0x004000`）、`NC_HasWin`（`0x008000`）、`NC_IsDDL`（`0x010000`）、`NC_InAggFunc`（`0x020000`）、`NC_FromDDL`（`0x040000`）、`NC_NoSelect`（`0x080000`，不下钻进子查询）、`NC_Where`（`0x100000`）、`NC_OrderAgg`（`0x8000000`）。

`src/sqliteInt.h` 在这些常量上方写了取值约束（以 `assert()` 检查）：`NC_HasAgg == SF_HasAgg == EP_Agg`，`NC_MinMaxAgg == SF_MinMaxAgg == SQLITE_FUNC_MINMAX`，`NC_OrderAgg == SF_OrderByReqd == SQLITE_FUNC_ANYORDER`，`NC_HasWin == EP_Win`。

解析的输出是表达式节点本身被改写：命中一列后，`Expr.op` 变成 `TK_COLUMN`，`Expr.iTable` 存该表在 FROM 中的游标号，`Expr.iColumn` 存列号（rowid 为 `-1`），`Expr.y.pTab` 指向 `Table` 结构，`Expr.affExpr` 记录亲和性。命中结果集别名时，节点被整体替换成结果集对应表达式的副本，节点类型保持 `TK_COLUMN` 之外的原类型。

## 怎么实现的

### 入口与遍历骨架

三个公开入口都在 `src/resolve.c`：

- `sqlite3ResolveExprNames(NameContext *pNC, Expr *pExpr)`：解析单个表达式。它构造一个 `Walker`，把 `w.xExprCallback` 设为 `resolveExprStep`，把 `w.xSelectCallback` 设为 `resolveSelectStep`（当 `ncFlags` 含 `NC_NoSelect` 时置 `0`，即不下钻进子查询），`w.u.pNC = pNC`，然后调 `sqlite3WalkExprNN()` 走完整棵树。函数先保存 `NC_HasAgg|NC_MinMaxAgg|NC_HasWin|NC_OrderAgg` 四个聚合/窗口标志并清零，遍历结束后把结果合并回表达式属性：`ExprSetProperty(pExpr, pNC->ncFlags & (NC_HasAgg|NC_HasWin))`，最后把聚合标志还回 `pNC`。返回值是 `pNC->nNcErr>0 || w.pParse->nErr>0`（非零表示出错）。

  该函数同时做表达式树深度检查：在 `SQLITE_MAX_EXPR_DEPTH>0` 编译条件下累加 `w.pParse->nHeight += pExpr->nHeight`，并调 `sqlite3ExprCheckHeight()`，超限直接返回 `SQLITE_ERROR`。

- `sqlite3ResolveSelectNames(Parse *pParse, Select *p, NameContext *pOuterNC)`：解析整个 SELECT 及其所有后代。它同样构造 `Walker`（回调为 `resolveExprStep` / `resolveSelectStep`），`w.u.pNC = pOuterNC`，然后调 `sqlite3WalkSelect(&w, p)`。它的注释明确要求：所有 SELECT 应当已由 `sqlite3SelectExpand()` 展开过再调用本函数。

- `sqlite3ResolveOrderGroupBy(Parse *pParse, Select *pSelect, ExprList *pOrderBy, const char *zType)`：把 ORDER BY / GROUP BY 中「引用结果集列」的项替换成结果集表达式的副本。它先检查 `pOrderBy==0 || pParse->db->mallocFailed || IN_RENAME_OBJECT`，命中则直接返回 0；再检查 `pOrderBy->nExpr>db->aLimit[SQLITE_LIMIT_COLUMN]`，超限则报 `"too many terms in %s BY clause"` 并返回 1。最后遍历每一项，若 `pItem->u.x.iOrderByCol` 非零且超出 `pEList->nExpr`，调 `resolveOutOfRangeError()` 报错返回 1；否则调 `resolveAlias()` 做替换。

### 名字查找：lookupName

真正的查找发生在 `src/resolve.c` 的静态函数 `lookupName()`。它接收 `zDb`（库名，可为 `NULL`）、`zTab`（表名，可为 `NULL`）、`pRight`（列名所在节点）、`pNC`（当前 NameContext）、`pExpr`（待改写的表达式节点）。

查找顺序与关键分支：

1. **初始化为不匹配。** `pExpr->iTable = -1`，并置 `EP_NoReduce`。
2. **库名解析。** 若给了 `zDb`，先在 `db->aDb[0..db->nDb)` 里用 `sqlite3StrICmp(db->aDb[i].zDbSName, zDb)` 逐个比对，找到则取其 `pSchema`。如果全都不匹配但 `zDb` 大小写无关地等于 `"main"`，则取 `db->aDb[0].pSchema` 并把 `zDb` 换成 `db->aDb[0].zDbSName`——源码注释说明这个分支覆盖「main 库被 `SQLITE_DBCONFIG_MAINDBNAME` 改名」的情况。若 `ncFlags` 含 `NC_PartIdx` 或 `NC_IsCheck`，则直接把 `zDb` 置 `0` 忽略库限定符，注释给出的理由是不为遗留语法报错。
3. **从内向外遍历 NameContext 链。** `do { ... pNC = pNC->pNext; nSubquery++; } while( pNC )`，每轮从 `pNC->pSrcList` 的每个 `SrcItem` 出发。
4. **表名限定。** 若给了 `zTab`：有 `zDb` 时要求 `pTab->pSchema == pSchema`（且 `pSchema==0` 且 `zDb!="*"` 时跳过）；表名匹配先比 `pItem->zAlias`（别名），没有别名则比 `pTab->zName`；都不中时，若 `pTab->tnum==1`（即模式表），交给 `isValidSchemaTableName()` 判断——该函数只接受前缀为 `"sqlite_"`（长度 7）的名字，且要在 `LEGACY_SCHEMA_TABLE`、`PREFERRED_SCHEMA_TABLE`、`LEGACY_TEMP_SCHEMA_TABLE`、`PREFERRED_TEMP_SCHEMA_TABLE` 这几个常量里对上后缀。
5. **列名匹配。** 调 `sqlite3ColumnIndex(pTab, zCol)`（定义在 `src/select.c`），它先用 `sqlite3StrIHash()` 的哈希槽 `pTab->aHx[h % sizeof(pTab->aHx)]` 做「幸运命中」快速判定，失败则全量线性扫描 `pTab->aCol`，比对条件是 `aCol[i].hName==h && sqlite3StrICmp(aCol[i].zCnName, zCol)==0`。返回 `-1` 表示无此列。
6. **歧义判定。** 每次新增匹配 `cnt++`。若 `cnt>0` 时又来了一个匹配：先看 `pItem->fg.isUsing` 与 `sqlite3IdListIndex(pItem->u3.pUsing, zCol)`——不满足 USING 条件则清空 `pFJMatch` 让 `cnt` 继续增长（最终报 "ambiguous column name"）；若满足 USING 且是 INNER/LEFT JOIN（`jointype & JT_RIGHT)==0`），跳过当前表用最左表；若满足 USING 且是 RIGHT JOIN（`jointype & JT_LEFT)==0`），则 `cnt=0` 重置后用最右表；若是 FULL JOIN，则调 `extendFJMatch()` 累积候选，最后构造 `coalesce()` 函数节点（`pExpr->op = TK_FUNCTION`，`pExpr->u.zToken = "coalesce"`，`pExpr->affExpr = SQLITE_AFF_DEFER`）。
7. **rowid 兜底。** 若 `cnt==0 && cntTab>=1 && pMatch` 且 `ncFlags` 不含 `NC_IdxExpr|NC_GenCol`，且 `sqlite3IsRowid(zCol)` 为真（`src/expr.c` 中该函数对 `"_ROWID_"`、`"ROWID"`、`"OID"` 三个名字做 `sqlite3StrICmp` 比对），且 `VisibleRowid(pMatch->pSTab)`（即 `TF_NoVisibleRowid` 位未置），则 `cnt = cntTab`，`pExpr->iColumn = -1`，`pExpr->affExpr = SQLITE_AFF_INTEGER`。
8. **INTEGER PRIMARY KEY 特例。** 匹配到的列号 `j` 若等于 `pTab->iPKey` 且当前不在 `IN_RENAME_OBJECT` 状态，则 `pExpr->iColumn = -1`（即当作 rowid 处理）；否则 `pExpr->iColumn = (i16)j`。
9. **结果集别名匹配。** 若 `cnt==0 && (ncFlags & NC_UEList)!=0 && zTab==0`，则遍历 `pNC->uNC.pEList`，找 `fg.eEName==ENAME_NAME` 且 `sqlite3_stricmp(zEName, zCol)==0` 的项。命中后检查三件事：若 `NC_AllowAgg` 未置而原表达式带 `EP_Agg` 属性，报 `"misuse of aliased aggregate %s"`；若原表达式带 `EP_Win` 而（`NC_AllowWin` 未置或 `pNC != pTopNC`），报 `"misuse of aliased window function %s"`；若 `sqlite3ExprVectorSize(pOrig)!=1`，报 `"row value misused"`。三种情况都 `return WRC_Abort`。检查通过则调 `resolveAlias()` 把 `pExpr` 换成结果集表达式的副本。
10. **错误分支。** `cnt!=1` 时：若 `pFJMatch` 存在且 `pFJMatch->nExpr==cnt-1`，走 coalesce 路径；否则 `zErr = cnt==0 ? "no such column" : "ambiguous column name"`，按是否带 `zDb` / `zTab` 拼出错误消息（带双引号的标识符在 `cnt==0` 时追加提示 `"- should this be a string literal in single-quotes?"`），调 `sqlite3RecordErrorOffsetOfExpr()` 记录出错位置，`pParse->checkSchema = 1`，`pTopNC->nNcErr++`，`eNewExprOp = TK_NULL`。
11. **双引号字符串兼容。** 若 `cnt==0 && zTab==0` 且表达式带 `EP_DblQuoted` 属性，并且 `areDoubleQuotedStringsEnabled()` 为真，则调 `sqlite3_log(SQLITE_WARNING, "double-quoted string literal: \"%w\"", zCol)`，把 `pExpr->op` 改为 `TK_STRING` 并 `return WRC_Prune`。源码注释里作者明确说这是为兼容早期 MySQL 3.x 的历史包袱，且只用于遗留兼容。
12. **收尾。** 若 `pMatch` 非空且 `pExpr->iColumn>=0`，则 `pMatch->colUsed |= sqlite3ExprColUsed(pExpr)`；否则置 `pMatch->fg.rowidUsed = 1`。注释说明 `colUsed` 位掩码用于判断索引是否覆盖，第 63 位及之后统一置位。最后 `pExpr->op = eNewExprOp`。返回时若 `cnt==1` 则把 `pTopNC` 到 `pNC` 之间所有上下文的 `nRef` 加一，并 `return WRC_Prune`；否则 `return WRC_Abort`。

### 表达式遍历：resolveExprStep

`resolveExprStep()` 是 `resolveExprNames` 挂上的表达式回调，按 `pExpr->op` 分派：

- `TK_ROW`：改写为第一张表的 `TK_COLUMN`，`iColumn--`，`affExpr = SQLITE_AFF_INTEGER`。
- `TK_NOTNULL` / `TK_ISNULL`：做「NOT NULL 强度削减」优化——先递归解析左子树，若 `sqlite3ExprCanBeNull(pExpr->pLeft)` 为真则放弃优化；否则要求当前上下文链上每一层的 `ncFlags` 都带 `NC_Where`（不在 WHERE 子句里就不优化），满足则把节点改写成 `TK_INTEGER`（`pExpr->u.iValue = (pExpr->op==TK_NOTNULL)`），并把之前保存的 `nRef` 还原，避免把列误算成被引用而误判为相关子查询。源码注释给出的例子是 `CREATE TABLE t1(a INT NOT NULL); SELECT a, a IS NULL, a IS NOT NULL, count(*) FROM t1;`——在还不知道是否聚合时不能优化，所以只在 WHERE 子句里做。
- `TK_ID` / `TK_DOT`：三种名字形态的唯一入口，最终都调 `lookupName()`。`TK_DOT` 分支先用 `sqlite3ResolveNotValid()` 把 `"."` 运算符在 `NC_IdxExpr|NC_GenCol` 上下文里判为非法。
- `TK_FUNCTION`：解析函数名。先 `sqlite3FindFunction(db, zId, n, enc, 0)` 精确按参数个数查找；找不到再按 `-2` 查找（表示「任意参数个数」），此时置 `wrong_num_args=1`；再找不到置 `no_such_func=1`。若 `pDef->xFinalize!=0` 则 `is_agg=1`。聚合函数在 `NC_AllowAgg` 未置时被判为 "misuse of aggregate function"；窗口函数被误用时报 "misuse of window function"。函数不存在时报 "no such function"，但当 `pParse->db->init.busy!=0` 时（正在读 `sqlite_schema`）会被抑制，除非是内部专用函数（`no_such_func==2` 且 `init.busy==2`）。参数个数不对时报 "wrong number of arguments to function"。聚合函数的 `TK_FUNCTION` 节点被改写为 `TK_AGG_FUNCTION`；`pExpr->op2` 累加外层嵌套层数（`pExpr->op2 += (1 + pNC2->nNestedSelect)`），用来标记它被提升了几层。
- `TK_EXISTS` / `TK_SELECT` / `TK_IN`：处理子查询。递归解析后若 `pNC->nRef` 发生变化，则给表达式置 `EP_VarSelect` 并给子查询的 `Select` 置 `SF_Correlated`。
- `TK_VARIABLE`：参数（`?` / `?NNN` / `:name`）在 `NC_IsCheck|NC_PartIdx|NC_IdxExpr|NC_GenCol` 上下文中非法。
- `TK_IS` / `TK_ISNOT` 及所有比较运算符：检查左右两侧的向量元素个数是否一致，不一致报 "row value misused"。

### SELECT 层遍历：resolveSelectStep

`resolveSelectStep()` 是挂在 `Walker.xSelectCallback` 上的 SELECT 层回调，处理顺序：

1. 若 `p->selFlags` 已含 `SF_Resolved`，返回 `WRC_Prune` 跳过。
2. 若 `p->selFlags` 未含 `SF_Expanded`，改调 `sqlite3SelectPrep(pParse, p, pOuterNC)` 并返回（源码注释说明这是表达式内子查询的场景）。
3. LIMIT / OFFSET 用一个清零的 NameContext 解析——注释写明这两个子句不允许引用任何名字。
4. 递归解析 FROM 子句里的子查询：调 `sqlite3ResolveSelectNames(pParse, pItem->u4.pSubq->pSelect, pOuterNC)`。解析后比较 `pOuterNC->nRef` 前后是否变化，变化则置 `pItem->fg.isCorrelated`。
5. 构造本层 NameContext：`sNC.ncFlags = NC_AllowAgg|NC_AllowWin`，`sNC.pSrcList = p->pSrc`，`sNC.pNext = pOuterNC`。
6. 用 `sqlite3ResolveExprListNames()` 解析结果集列表。若存在 GROUP BY 或结果集里含聚合，则 `p->selFlags |= SF_Aggregate | (sNC.ncFlags&(NC_MinMaxAgg|NC_OrderAgg))`；否则清掉 `NC_AllowAgg`，禁止其他子句里出现聚合。
7. 挂上结果集列清单：`sNC.uNC.pEList = p->pEList; sNC.ncFlags |= NC_UEList;`——注释说明这是为了让 WHERE 等子句能引用结果集别名（SQLite 非标准扩展）。
8. 依次解析 HAVING（若 `(p->selFlags & SF_Aggregate)==0` 则先报 "HAVING clause on a non-aggregate query"）、WHERE（解析前后临时置/清 `NC_Where`）、表值函数的参数。
9. ORDER BY：调静态函数 `resolveOrderGroupBy(&sNC, p, p->pOrderBy, "ORDER")`。
10. GROUP BY：调 `resolveOrderGroupBy(&sNC, p, pGroupBy, "GROUP")`，随后逐项检查 `EP_Agg` 属性，命中报 "aggregate functions are not allowed in the GROUP BY clause"。
11. 复合 SELECT 检查：若 `p->pNext` 存在且 `p->pEList->nExpr != p->pNext->pEList->nExpr`，调 `sqlite3SelectWrongNumTermsError()`。
12. 若 `p->selFlags` 含 `SF_OnToWhere`，调 `sqlite3SelectCheckOnClauses()`。
13. 复合 SELECT 的 ORDER BY 在所有分支都解析完之后由 `resolveCompoundOrderBy(pParse, pLeftmost)` 处理。

### ORDER BY / GROUP BY 的三段式处理

`resolveOrderGroupBy()`（静态）负责「判定一个 ORDER BY/GROUP BY 项指的是哪一列」，`sqlite3ResolveOrderGroupBy()`（公开）负责「把该项替换成结果集表达式的副本」，`resolveCompoundOrderBy()`（静态）处理复合 SELECT。

`resolveOrderGroupBy()` 对每一项：

1. 用 `sqlite3ExprSkipCollateAndLikely()` 剥掉 COLLATE / LIKELY 包装。
2. 若不是 GROUP BY（`zType[0]!='G'`），先调 `resolveAsName()` 匹配结果集的 `AS` 别名。`resolveAsName()` 只在 `pE->op==TK_ID` 且结果集项的 `fg.eEName==ENAME_NAME` 且 `sqlite3_stricmp(zEName, zCol)==0` 时返回 `i+1`（1 起）。命中则置 `pItem->u.x.iOrderByCol = (u16)iCol` 并 `continue`。
3. 否则若是整数常量，`sqlite3ExprIsInteger(pE2, &iCol, 0, 1)` 取出，若 `iCol<1 || iCol>0xffff` 则调 `resolveOutOfRangeError()` 报错返回 1，否则置 `pItem->u.x.iOrderByCol = (u16)iCol`。`0xffff` 就是这里的上界常量（`u16` 字段的取值上限）。
4. 否则按普通表达式处理：置 `pItem->u.x.iOrderByCol = 0`，调 `sqlite3ResolveExprNames(pNC, pE)`；若成功，再用 `sqlite3ExprCompare(0, pE, pSelect->pEList->a[j].pExpr, -1)==0` 与结果集各项比对，命中则把 `iOrderByCol` 置为 `j+1` 并调 `windowRemoveExprFromSelect()` 移除该表达式所属的 Window 对象。
5. 最后调 `sqlite3ResolveOrderGroupBy()` 完成替换。

`sqlite3ResolveOrderGroupBy()` 的替换动作是 `resolveAlias(pParse, pEList, pItem->u.x.iOrderByCol-1, pItem->pExpr, 0)`。`resolveAlias()` 用 `sqlite3ExprDup()` 复制结果集第 `iCol` 项的原表达式，交换到 `pExpr` 里；若原 `pExpr` 是 `TK_COLLATE`，则用 `sqlite3ExprAddCollateString()` 把 COLLATE 保留下来（源码注释举例 `SELECT a+b, c+d FROM t1 ORDER BY 1 COLLATE nocase;` 应被改写成 `SELECT a+b, c+d FROM t1 ORDER BY (a+b) COLLATE nocase;`）。复制出的表达式还要调 `incrAggFunctionDepth(pDup, nSubquery)` 把其中 `TK_AGG_FUNCTION` 节点的 `op2` 增加 `nSubquery`，以便把聚合的层级提升信息带上。

`resolveCompoundOrderBy()` 的处理与上面类似但跨复合分支：先把 `pOrderBy` 各项的 `fg.done` 清零，然后沿 `pSelect->pPrior` 链从最左分支开始逐个尝试匹配。对表达式项，它复制一份 `pDup = sqlite3ExprDup(db, pE, 0)`，调 `resolveOrderByTermToExprList(pParse, pSelect, pDup)` 去匹配——该函数构造一个 `nc.ncFlags = NC_AllowAgg|NC_UEList|NC_NoSelect` 的临时上下文，临时置 `db->suppressErr = 1` 后调 `sqlite3ResolveExprNames()`，然后用 `sqlite3ExprCompare(0, pEList->a[i].pExpr, pE, -1)<2` 逐项比对，命中即返回 `i+1`。匹配成功后（`!IN_RENAME_OBJECT`）把该项替换成整数常量 `sqlite3ExprInt32(db, iCol)`，并保留原有的 COLLATE 包装。所有分支都匹配不上的项，最后报 `"%r ORDER BY term does not match any column in the result set"`。

### 别名替换：resolveAlias 与 incrAggFunctionDepth

`resolveAlias()` 的核心是三步 `memcpy` 交换：`pDup`（结果集表达式副本）、`temp` 与 `pExpr` 依次交换，使得 `pExpr` 最终持有结果集表达式的全部内容，而原来的 `pExpr` 被 `sqlite3ExprDeferredDelete()` 延后释放。若 `pExpr` 带 `EP_WinFunc` 属性，还要把 `pExpr->y.pWin->pOwner` 重新指向新的 `pExpr`。

`incrAggFunctionDepth(pExpr, N)` 构造一个 `Walker`，回调 `incrAggDepth()` 对每个 `TK_AGG_FUNCTION` 节点执行 `pExpr->op2 += pWalker->u.n`。只在 `N>0` 时才真正遍历。

### 单表/无表场景：sqlite3ResolveSelfReference

`sqlite3ResolveSelfReference()` 处理「只能引用单张表或不能引用任何表」的表达式：CHECK 约束（`NC_IsCheck`）、部分索引的 WHERE 子句（`NC_PartIdx`）、索引表达式（`NC_IdxExpr`）、生成列（`NC_GenCol`）、VACUUM INTO 的参数（类型 0）。

它构造一个假的 `SrcList`（用 `union { SrcList sSrc; u8 srcSpace[SZ_SRCLIST_1]; }` 复用内存），若 `pTab` 非空则填入 `pSrc->nSrc = 1`、`zName = pTab->zName`、`pSTab = pTab`、`iCursor = -1`。若 `pTab->pSchema != pParse->db->aDb[1].pSchema`，则给 `type` 加上 `NC_FromDDL`（注释说明这会让非 TEMP 模式元素上的 `TK_FUNCTION` 节点带上 `EP_FromDDL`）。最后设 `sNC.ncFlags = type | NC_IsDDL`，调 `sqlite3ResolveExprNames()` 与 `sqlite3ResolveExprListNames()`。

其注释写明输出语义：除 VACUUM INTO（type 0）外，`TK_COLUMN` 节点的 `Expr.iTable` 置 `-1`、`Expr.iColumn` 置列号；VACUUM INTO 情形下 `TK_COLUMN` 节点直接导致错误。

## 关键取舍

**取舍一：把「查找」和「报错」放在同一个函数里。** `lookupName()` 在找到匹配时改写表达式，在找不到或匹配过多时写错误消息并置 `pTopNC->nNcErr++`。好处是所有名字形态（`Z`、`Y.Z`、`X.Y.Z`）共享一条错误路径，错误文本格式统一；代价是这个函数体很长，把表名匹配、列名匹配、USING/FULL JOIN 消歧、rowid 兜底、触发器 new/old 引用、UPSERT 的 excluded 引用、双引号兼容全部塞在一起。

**取舍二：歧义不立即报错，而是先把计数推上去。** 同一列名在多张表出现时，函数先通过 `cnt` 计数并依据 JOIN 类型决定「用最左表」「用最右表」还是「构造 coalesce()」，只有当 USING 条件也不满足、且 `cnt` 最终不为 1 时才报 "ambiguous column name"。FULL JOIN 的处理是特例：把各候选列收集进 `pFJMatch`，最后生成一个 `coalesce()` 函数节点，`affExpr` 设为 `SQLITE_AFF_DEFER`。

**取舍三：结果集别名是兼容性扩展。** `NC_UEList` 机制让 WHERE / GROUP BY / HAVING 能引用结果集的 `AS` 别名。源码注释明确写这「不是标准 SQL」，是「为了向后兼容才支持的（有点离谱的）SQLite 扩展」，并且每次使用都会通过 `sqlite3_log()` 发一条警告。代价是别名引用的表达式会被重复求值（注释里写明「表达式将被重新求值」）。

**取舍四：双引号字符串兼容是明确的历史包袱。** 当双引号标识符匹配不到任何列时，`lookupName()` 会把它降级成 `TK_STRING` 字符串字面量，而不是报 "no such column"。源码注释里作者写道：这是早期为兼容使用双引号表示字符串的 MySQL 3.x 而加的 hack，他「非常后悔」，其后果是拼错的标识符会被静默转成字符串而非报错；因为大量遗留 SQL 依赖它，只能保留并通过 `sqlite3_log(SQLITE_WARNING, ...)` 记录警告。

**取舍五：深度检查与聚合标志的精细管理。** `sqlite3ResolveExprNames()` 每次进入都先清掉 `NC_HasAgg|NC_MinMaxAgg|NC_HasWin|NC_OrderAgg`，因为这些标志描述的是「本表达式内」的聚合情况；遍历完再把聚合标志通过 `ExprSetProperty` 写到表达式节点上，并把保存的旧值还回 `pNC`。这保证嵌套表达式的聚合标记不会污染外层。

**取舍六：NOT NULL 强度削减只在 WHERE 子句里做，且会还原 `nRef`。** 优化条件是：左子树不可能为 NULL，且当前上下文链上每一层都带 `NC_Where`。第二条件来自源码注释给出的具体反例（`a INT NOT NULL` 的列在聚合查询里仍可能为 NULL），第一条件则保证列不会被误算作「被引用」，从而避免把普通 SELECT 误判为相关子查询。

**取舍七：单值上限直接来自字段宽度。** `ORDER BY` 项的列号存在 `ExprList.a[].u.x.iOrderByCol` 这个 `u16` 字段里，因此 `resolveOrderGroupBy()` 用 `iCol>0xffff` 作为越界判定，`sqlite3ResolveOrderGroupBy()` 用 `pItem->u.x.iOrderByCol>pEList->nExpr` 作为越界判定。另一处独立上限是 `db->aLimit[SQLITE_LIMIT_COLUMN]`，来自 `src/sqliteLimit.h` 中 `SQLITE_MAX_COLUMN` 的默认值 `2000`（该头文件同时规定 `SQLITE_MAX_COLUMN` 不得超过 `32767`），超限时报 "too many terms in ORDER BY clause" 或 "too many terms in GROUP BY clause"。

**取舍八：错误计数放在 NameContext 上而非全局。** `NameContext.nNcErr` 累加本层错误数，`sqlite3ResolveExprNames()` 用 `pNC->nNcErr>0 || w.pParse->nErr>0` 判定失败，`sqlite3ResolveExprListNames()` 则在循环中一旦 `w.pParse->nErr>0` 就立刻返回 `SQLITE_ERROR`。这样错误可以按层归因，同时保留解析上下文的局部性。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| src/resolve.c | `sqlite3ResolveExprNames` | 单表达式解析入口；构造 Walker、清/还聚合标志、做表达式深度检查 |
| src/resolve.c | `sqlite3ResolveSelectNames` | 整个 SELECT 及其后代的解析入口，走 `sqlite3WalkSelect()` |
| src/resolve.c | `sqlite3ResolveOrderGroupBy` | 把 ORDER BY/GROUP BY 中指向结果集列的项替换成结果集表达式副本；检查 `SQLITE_LIMIT_COLUMN` 上限 |
| src/resolve.c | `sqlite3ResolveExprListNames` | 表达式列表版本的解析，逐项处理聚合标志 |
| src/resolve.c | `sqlite3ResolveSelfReference` | 单表/无表场景（CHECK、部分索引、索引表达式、生成列、VACUUM INTO） |
| src/resolve.c | `resolveExprStep` | 表达式节点回调：分派 TK_ID/TK_DOT/TK_FUNCTION/TK_ROW/TK_IS 等各类节点 |
| src/resolve.c | `resolveSelectStep` | SELECT 节点回调：LIMIT、FROM 子查询、结果集、HAVING、WHERE、ORDER BY、GROUP BY 的解析顺序 |
| src/resolve.c | `lookupName` | 名字查找核心：库/表/列三级匹配、USING 与 FULL JOIN 消歧、rowid 兜底、别名匹配、错误分支 |
| src/resolve.c | `resolveAlias` | 用结果集表达式副本替换别名引用，保留 COLLATE，处理 EP_WinFunc 的 owner 重指 |
| src/resolve.c | `incrAggFunctionDepth` / `incrAggDepth` | 提升聚合表达式层级时递增 `TK_AGG_FUNCTION` 节点的 `op2` |
| src/resolve.c | `resolveAsName` | 在结果集中匹配 `AS` 别名，返回 1 起的列号 |
| src/resolve.c | `resolveOrderGroupBy` | 判定 ORDER BY/GROUP BY 项指向的结果集列（别名、整数、表达式三条路径） |
| src/resolve.c | `resolveCompoundOrderBy` | 复合 SELECT 的 ORDER BY 解析，逐分支尝试匹配 |
| src/resolve.c | `resolveOrderByTermToExprList` | 把 ORDER BY 表达式与结果集表达式逐项比对，临时抑制错误输出 |
| src/resolve.c | `resolveOutOfRangeError` | 生成 "ORDER BY / GROUP BY term out of range" 错误消息 |
| src/resolve.c | `extendFJMatch` | 为 FULL JOIN 收集候选列，最终构造 coalesce() |
| src/resolve.c | `isValidSchemaTableName` | 校验 `sqlite_` 前缀的模式表名（sqlite_schema / sqlite_temp_schema） |
| src/resolve.c | `areDoubleQuotedStringsEnabled` | 判断是否把双引号标识符降级为字符串字面量 |
| src/resolve.c | `windowRemoveExprFromSelect` | 表达式被改写为结果集列后，从 `Select.pWin` 摘掉其 Window 对象 |
| src/sqliteInt.h | `NameContext` | 名称解析上下文：pSrcList、uNC、pNext、nRef、nNcErr、ncFlags |
| src/sqliteInt.h | `NC_AllowAgg` / `NC_UEList` / `NC_Where` / `NC_NoSelect` | 上下文标志位：允许聚合、结果集列表有效、处于 WHERE、不下钻进子查询 |
| src/sqliteInt.h | `sqlite3ResolveExprNames` / `sqlite3ResolveSelectNames` / `sqlite3ResolveOrderGroupBy` | 三个公开入口的函数声明 |
| src/select.c | `sqlite3ColumnIndex` | 按列名查列号：先走 `aHx` 哈希槽快速命中，失败再全量扫描 `aCol` |
| src/select.c | `sqlite3SelectPrep` | SELECT 准备总入口：先 `sqlite3SelectExpand()` 再 `sqlite3ResolveSelectNames()` |
| src/expr.c | `sqlite3IsRowid` | 判断名字是否为 `_ROWID_` / `ROWID` / `OID` 之一 |
| src/sqliteInt.h | `VisibleRowid` | 宏：`(TF_NoVisibleRowid)==0` 时表可见 rowid |
| src/sqliteLimit.h | `SQLITE_MAX_COLUMN` | 列数上限默认值 `2000`，上限 `32767`；经 `db->aLimit[SQLITE_LIMIT_COLUMN]` 生效 |

## 与主核 / AI 的关系

**架构推论：** 主核 `engine/db/` 是从零手写的多模态数据库内核，其分层（`common/`、`storage/`、`wal/`、`index/`、`txn/`、`catalog/`、`query/`、`spi/`、`modalities/`）中没有与 SQLite 的 `NameContext` 链对位的结构。SQLite 的名称解析是「一次解析期绑定 + 表达式节点改写」模型：名字在编译期就被钉死成游标号 + 列号，执行期不再查名字。主核的 `catalog/` 层如果采用运行期按名字查表的模型，两者在解析成本与执行期开销上的分布会完全不同。

**架构推论：** SQLite 这套机制对多模态场景有直接参考价值的一点是「一个名字解析器服务多种模式」。`NameContext` 的 `ncFlags` 把「此处允许什么」全部编码成位标志——`NC_IsCheck`、`NC_PartIdx`、`NC_IdxExpr`、`NC_GenCol` 分别代表四种「只能引用本表」的上下文。主核若要支持生成列、部分索引表达式等特性，需要同样一套「上下文受限」机制，而不是为每种特性各写一套解析逻辑。

**架构推论：** AI 侧的风险点集中在「错误消息的可诊断性」上。`lookupName()` 把错误分成 "no such column"、"ambiguous column name"、以及带双引号时的追加提示 "- should this be a string literal in single-quotes?"，并且用 `sqlite3RecordErrorOffsetOfExpr()` 记录出错的表达式位置。嵌入式 SDK（`engine/src/sdk/`）只依赖 SQLite 一个外部库，AI 生成的 SQL 若在 SDK 层被包装成统一的「查询失败」，这些细分错误类型就会丢失，用户无法区分「模型写错了列名」与「表里有两列同名」。SDK 层如果要保留可诊断性，需要把这些错误消息按类别转发，而不是压成单一字符串。

**架构推论：** 另一个可借鉴的点是「别名与列名同名的歧义处理策略」。SQLite 对 FULL JOIN 的同名列构造 `coalesce()` 函数节点，而不是直接报错——这在多模态场景里对应「多个模态分支返回同名列」的情况，是一种在语义上说得通的处理方式。

## 参考

- [SQLite Architecture（SQL 文本经 tokenizer → parser → code generator 的分层）](https://sqlite.org/arch.html)
- [SQLite Documentation Index（语言与编译选项总览）](https://sqlite.org/docs.html)
- [SQLite Result and Error Codes](https://sqlite.org/rescode.html)
- [SQLite Compile-Time Options（`SQLITE_MAX_COLUMN` 等上限的官方说明）](https://sqlite.org/compile.html)
- [sqlite/sqlite 源码：src/resolve.c](https://github.com/sqlite/sqlite/blob/master/src/resolve.c)
- [sqlite/sqlite 源码：src/sqliteInt.h](https://github.com/sqlite/sqlite/blob/master/src/sqliteInt.h)
- [sqlite/sqlite 源码：src/select.c](https://github.com/sqlite/sqlite/blob/master/src/select.c)
