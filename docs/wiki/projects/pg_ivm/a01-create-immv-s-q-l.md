---
project: pg_ivm
feature: create-immv-s-q-l
title: create_immv 从 SQL 文本到 IMMV 的两阶段创建
page_type: feature
schema_version: 2
refs:
  - path: pg_ivm.c
    symbols: [create_immv, parseNameAndColumns, CreateChangePreventTrigger]
  - path: createas.c
    symbols: [ExecCreateImmv, create_immv_nodata, create_immv_internal, StoreImmvQuery, CreateIndexOnIMMV]
  - path: matview.c
    symbols: [RefreshImmvByOid, refresh_immv_datafill, refresh_by_heap_swap, get_immv_query]
  - path: pg_ivm.h
    symbols: [Anum_pg_ivm_immv_viewdef, Anum_pg_ivm_immv_ispopulated, ExecCreateImmv]
  - path: pg_ivm--1.10.sql
    symbols: [pg_ivm_immv, ispopulated, lastivmupdate]
  - path: ruleutils.c
    symbols: [pg_ivm_get_viewdef]
---

# create_immv 从 SQL 文本到 IMMV 的两阶段创建

## 先讲个场景

你有一张对账明细表 `t`，报表要一个按主键去重、随时能查的汇总视图。原生做法是 `CREATE MATERIALIZED VIEW`，然后自己记得在某处 `REFRESH`。你听说 pg_ivm 能让视图自己跟上基表，于是照文档敲了一行：

```sql
SELECT pgivm.create_immv('mv', 'SELECT i FROM t');
```

多出来的那对单引号值得停一下。为什么不是 `CREATE IMMV mv AS SELECT ...`？因为 PostgreSQL 的扩展机制没有给语法层留插入关键字的口子——`CREATE MATERIALIZED VIEW` 是内核写死的语法，扩展只能在**已有的**语法位置挂函数、类型、访问方法。所以 pg_ivm 唯一能选的入口，是「一个接收两段文本的普通函数」：第一段是目标关系名（还可以带括号列名），第二段是一整条 SELECT 字符串。

字符串入口把难题推迟到了函数内部。你要造的不是一份"视图定义"，而是四件互不相同的对象：一张**真表**（不是 relkind 为 m 的物化视图）、一条**目录记录**（存定义、存状态）、一组装在每张基表上的**维护触发器**、以及一个供后续按行定位的**唯一索引**。这四件东西的创建顺序不能随便排：

- 表必须先建成**空的**——因为定义一个 IMMV 时还不知道要往里面写什么；
- 目录记录必须在灌数据**之前**写下——因为灌数据的那段代码（复用 `refresh_immv` 的执行路径）是从目录里把定义读回来的，不是从内存里的变量拿的；
- 索引必须等数据灌完**之后**再建——否则每一行插入都要维护一次索引；
- 挡住用户直写 IMMV 的触发器必须**最后**装——早一步就可能把自己灌数据的动作挡在门外。

这一页讲的正是这条顺序：`create_immv` 进来只做「建空表 + 登记目录」，把 `ispopulated` 写成 false；紧接着的 `RefreshImmvByOid` 拿着同一条 relid 回头把「装触发器、灌数据、换文件、建索引、装防改闸门、把 `ispopulated` 翻成 true」一次做完。两段之间**没有任何内存里的对象被传递**，唯一穿过分界线的状态是 `pg_ivm_immv` 里的 `viewdef` 与 `ispopulated` 两列。看懂这一点，你就能解释为什么 `restore_immv` 能复用同一条路、为什么高隔离级别下只发 WARNING 而不是报错、以及为什么改一改视图定义的列名会让恢复失败。

## 一句话职责

`create_immv(immv, view_definition)` 把一段 SELECT 文本包装成一个 `CreateTableAsStmt`（`objtype` 借 `OBJECT_MATVIEW` 换来内核一整套建视图检查），先建**空的**真表并把未改写的分析树写进 `pg_ivm_immv`（`ispopulated = false`），再由 `RefreshImmvByOid` 从目录读回定义、重做一遍改写、装基表触发器、把数据灌进临时堆后整文件交换、建唯一索引、装防改触发器，最后把 `ispopulated` 翻成 true；返回值是这一步实际插入的行数。

## 机制是什么

### 它解决什么

三个具体问题，每一个都对应一处绕不开的约束：

1. **扩展没有语法入口，只能拿字符串换 DDL**。`create_immv(text, text)` 是唯一可能的形态。代价是名字与定义都得自己解析：`parseNameAndColumns` 手工扫一个不带引号的左括号，把 `mv (a, b)` 拆成限定名与列名；`pg_parse_query` 只做词法语法分析，产出 `RawStmt`。这也是为什么它要求"恰好一条语句"——多条语句的字符串会被 `list_length(parsetree_list) != 1` 挡掉。
2. **IMMV 必须是一张能装的普通表**。物化视图（relkind 为 m）的数据由内核的 `REFRESH MATERIALIZED VIEW` 独占管理，扩展没法在它上面自由地做堆交换、也没法往它身上装自定义触发器。所以 IMMV 的 relkind 是 `RELKIND_RELATION`，`pg_ivm_immv` 目录额外记住"这张表其实是个视图"。`get_immv_def` 的第一行就是拿 relkind 做分流：不是普通表就直接返回 NULL。
3. **定义必须能被反复"重放"成同一张表**。建表时的列序来自改写后的目标列，而灌数据、全量刷新、每次增量维护，都要重新从目录里取出定义再改写一遍。只要这条重放不幂等，列就会错位——所以目录里存的不是用户原文，而是 `nodeToString` 之后的查询树。

### 它不解决什么

四条明确的边界：

- **不是 `CREATE MATERIALIZED VIEW`**。没有 `pg_class.relkind = 'm'`，没有 `pg_rewrite` 里的 ON SELECT 规则，`REFRESH MATERIALIZED VIEW mv` 不认识它，`\d+` 看到的就是一张普通表。所有"DBA 对物化视图的常规操作"在这里都得换成 pg_ivm 自己的函数。
- **不做增量**。创建这一次是全量：把定义跑一遍，结果整堆换进去。增量维护从"基表第一次被 DML 修改"才启动，那是 AFTER 触发器的事。
- **不保证高隔离级别下的一致**。在 `REPEATABLE READ` / `SERIALIZABLE` 下，并发的另一个事务可能在拿到锁之前已经增量更新并提交了视图，而这个不一致在创建期**检测不出来**——源码在这里只发 `WARNING`，把选择权留给用户（要么改到 READ COMMITTED，要么事后补一次 `refresh_immv`）。对照 `refresh_immv`：同样的场景在那边是 `ERROR`（`ERRCODE_T_R_SERIALIZATION_FAILURE`）。
- **不强制"必须有索引"**。推不出唯一键时它发一条 `NOTICE` 就放过，视图照样能用，只是后续维护退化成顺序扫描。这是有意的宽容：错误会让"建视图"这件本该成功的事失败，而降级只会让维护变慢。

### 上下游是谁

- **上游**：SQL 层声明是 `STRICT` 的两个 text 参数，所以 `NULL` 参数直接返回 `NULL`、根本不进 C 函数。真正的调用者除了人，还有 `get_create_immv_commands()` 生成的恢复脚本——那个脚本逐条重放 `create_immv` 调用。
- **下游**：`create_immv_nodata` → `create_immv_internal` 负责建表与写目录；`RefreshImmvByOid` 负责第二阶段；`CreateIvmTriggersOnBaseTables`、`CreateIndexOnIMMV`、`CreateChangePreventTrigger` 各自负责一类配套对象。
- **邻居**：`restore_immv` 走的是**同一个** `ExecCreateImmv`，区别只在 `matviewOid` 有效（表已存在）、`skipData = !populate`、以及多一个 `replace` 开关。两者能共用一条函数，正是因为第二阶段只依赖"目录里有定义、表已存在"这两件事。

<figure class="wiki-viz" data-viz="create-immv-layers" data-kind="arch-layers" data-title="从 SQL 函数到 DefineRelation：一次创建跨了五层，哪一层只做语法、哪一层才碰目录"></figure>

## 数据结构长什么样

### 借来的两个节点：CreateTableAsStmt 与 IntoClause

`create_immv` 没有自己的 DDL 节点，它手工拼了一个内核早就有的 `CreateTableAsStmt`。逐字段看它填了什么，能看出它的全部策略：

| 字段 | 值 | 为什么要这个值 |
|---|---|---|
| `ctas->query` | `parsetree->stmt` | 直接挂原始 `SelectStmt`，交给 `transformStmt` 分析 |
| `ctas->objtype` | `OBJECT_MATVIEW` | 借物化视图的身份，白拿内核四条检查（见下） |
| `ctas->is_select_into` | `false` | 不是 `SELECT ... INTO` |
| `ctas->into->rel` | `makeRangeVarFromNameList(names)` | 限定名来自 `parseNameAndColumns` |
| `ctas->into->colNames` | `colNames` | 可为 NIL，也可来自 `mv (a, b)` |
| `ctas->into->accessMethod` / `options` | `NULL` / `NIL` | 不给用户指定表访问方法或 reloptions 的口子 |
| `ctas->into->onCommit` | `ONCOMMIT_NOOP` | 视图不能是临时对象，也不需要 ON COMMIT 行为 |
| `ctas->into->viewQuery` | `parsetree->stmt` | 只是占位，下一行就被 `transformStmt` 覆写 |
| `ctas->into->skipData` | `false` | 决定 `do_refresh = !skipData`，`create_immv` 恒为真 |

`objtype` 选 `OBJECT_MATVIEW` 是这一页最划算的一笔。`transformCreateTableAsStmt` 里有一整段只在 `stmt->objtype == OBJECT_MATVIEW` 时执行，四条检查全部免费：数据修改型 CTE（`WITH d AS (DELETE ...) SELECT ...`）被拒、临时对象被拒、绑定参数被拒、unlogged 被拒。换成 `OBJECT_TABLE` 就得自己在扩展里重写这四条。

### 目录的四列：pg_ivm_immv

```sql
CREATE TABLE pgivm.pg_ivm_immv(
  immvrelid regclass NOT NULL,
  viewdef text NOT NULL,
  ispopulated bool NOT NULL,
  lastivmupdate xid8,
  CONSTRAINT pg_ivm_immv_pkey PRIMARY KEY (immvrelid)
);
```

四列各有分工，而**创建路径只碰其中三列**：

- `immvrelid`：主键，也是唯一查找键。类型选 `regclass` 而不是裸 `oid`，让 `SELECT * FROM pgivm.pg_ivm_immv` 直接显示表名而不是一个数字。`isImmv`、`get_immv_query`、`RemoveImmvEntry`、`setLastUpdateXid` 四处的 `systable_beginscan` 都用主键等值命中，一次扫描就够。
- `viewdef`：`nodeToString` 之后的**查询树文本**，不是用户输入的 SQL 原文。这是全篇第二重要的选择：原文没法可靠重放（用户可能写 `SELECT *`、可能写 `mv (a, b)` 让列名与定义分离），而节点树可以 `stringToNode` 还原成 `Query`，再交给 `rewriteQueryForIMMV` 重算隐藏列。代价是它跟 PostgreSQL 内部节点表示绑定，跨大版本不能直接搬——这正是 `restore_immv` 存在的理由。
- `ispopulated`：唯一的**阶段标记**。`StoreImmvQuery` 写 false，`RefreshImmvByOid` 翻成 true；`refresh_immv(x, false)` 又翻回 false。整个两阶段创建就是围着这一位转。
- `lastivmupdate`：`xid8`，记录"最后一次增量更新这个视图的事务号"，供并发冲突检测用。**创建路径把它写成 NULL**——`StoreImmvQuery` 里那句 `isNulls[Anum_pg_ivm_immv_lastivmupdate - 1] = true` 就是它。新建的视图还没有任何增量更新，NULL 是事实；而 `getLastUpdateXid` 读到 NULL 时返回 `InvalidFullTransactionId`，`XidInMVCCSnapshot` 对它判假，于是"刚建好的视图"永远通过并发检查，不需要额外分支。

四列的位置靠 `pg_ivm.h` 里的四个宏钉死（`Anum_pg_ivm_immv_immvrelid` 到 `Anum_pg_ivm_immv_lastivmupdate`），而 `Natts_pg_ivm_immv` 是 4。这组宏同时被 `StoreImmvQuery`、`RefreshImmvByOid`、`setLastUpdateXid`、`getLastUpdateXid` 四处的 `values[]` 与 `isNulls[]` 下标引用——写错一个数字，表现是"目录里某一列莫名空着"，而不会有编译错误。

### 三份查询树：raw、analyzed、rewritten

这是最容易绕晕的地方。一次 `create_immv` 里同时存在三份形态不同的查询树，它们的内容、去向完全不同：

| 形态 | 谁产出 | 里面有什么 | 最终去了哪 |
|---|---|---|---|
| raw | `pg_parse_query` | `RawStmt` 包着的 `SelectStmt`，纯语法树，没有类型、没有 RTE | 只用于 `IsA(SelectStmt)` 判断和喂给 `ctas->query` |
| analyzed | `transformStmt` | `Query`，目标列已解析、有 RTE、**没有**隐藏列 | 被 `transformCreateTableAsStmt` 存进 `into->viewQuery`，随后写进目录的 `viewdef` |
| rewritten | `rewriteQueryForIMMV` | analyzed 的副本 + `__ivm_count__` 等隐藏列 + DISTINCT 转 GROUP BY | 只用于生成表的 `ColumnDef`，**不进目录** |

两个直接后果。第一，**表里有隐藏列，目录里的定义里没有**：`create_immv_nodata` 是从 `rewritten->targetList` 生成 `ColumnDef` 的，所以 `__ivm_count__` 会成为表的真列；而 `StoreImmvQuery` 写的是 `into->viewQuery`，也就是没有隐藏列的那份。第二，**灌数据时必须能重新算出同样的隐藏列**：`RefreshImmvByOid` 从目录取出 analyzed 形态，再调一次 `rewriteQueryForIMMV`——所以这个改写函数对同一份输入必须给出同一份输出（同顺序、同列名），否则数据就会灌到错列上。

### 表的结构从哪来

`create_immv_nodata` 的名字有点误导：`create_immv` 走的**永远是它**，无论最终是否灌数据。它做的全部工作是遍历目标列、跳过 `resjunk`、为每个非 junk 项造一个 `ColumnDef`：列名优先取 `into->colNames` 里对应的那一个（用尽后回落到 `tle->resname`），类型/typmod/collation 取 `exprType` / `exprTypmod` / `exprCollation`。造完交给 `create_immv_internal`。

两个顺带的细节。其一，列名列表"少可以、多不行"——超出的部分落到那句 `too many column names were specified` 上；其二，可排序类型如果解析不出 collation，这里会主动报 `no collation was derived for column ...`，而不是留给 `DefineRelation` 去采纳类型的默认 collation（那样就成了静默的错语义）。

<figure class="wiki-viz" data-viz="create-immv-roundtrip" data-kind="sequence-diagram" data-title="create_immv 的一次往返：建空表、写目录、换文件、建索引各在哪一步"></figure>

## 怎么实现的

### 第一步：两个参数先被拆成名字与列名

`create_immv` 拿到的是两段 `text`，第一段既可能是 `mv`，也可能是 ` mv2 ( x  ) `。`parseNameAndColumns` 用一个手写的引号状态机扫描：遇 `"` 翻转 `in_quote`，遇不带引号的 `(` 就停下来，记 `has_colnames = true`。然后把那个位置写成 `\0`，前半段交给 `stringToQualifiedNameList` 变成限定名列表，后半段（如果有）先倒着跳过尾部空白、要求最后一个非空白字符是 `)`，置零后再 `SplitIdentifierString(ptr, ',', &cols)` 拆成列名。

三个值得注意的实现选择。其一，**引号里的括号不算分隔符**——这样关系名写成 `"mv(x)"` 这种带括号的引用标识符时不会被误拆，也是这个状态机存在的唯一理由。其二，名字解析用的是 `stringToQualifiedNameList`，所以大小写折叠、双引号、`schema.table` 全部按 SQL 标识符规则走，不用自己写。其三，`list_length(cols) == 0` 时会报 `must specify at least one column name`——`mv ()` 这种写法不会退化成"没给列名"，而是明确报错。

### 第二步：pg_parse_query 只认一条 SELECT

定义字符串被 `pg_parse_query` 解析成 `RawStmt` 列表，随后两道闸门：`list_length(parsetree_list) != 1` 用 `elog(ERROR, "invalid view definition")` 挡掉多语句与空串；`!IsA(parsetree->stmt, SelectStmt)` 用 `ereport` 报 `view definition must specify SELECT statement`。后者覆盖了 `CREATE` / `INSERT` / `UPDATE` / `DELETE` / `DROP` 五种"看起来像 SQL 但不是查询"的输入——回归测试里这五条各命中一次，报的都是同一句话。

这里有个容易忽略的层级差异：多语句走 `elog` 而不是 `ereport`。`elog(ERROR, ...)` 不带 SQLSTATE 与错误位置，客户端拿到的是一个 `XX000` 级别的内部错误；`ereport` 带 `ERRCODE_INVALID_PARAMETER_VALUE` 与可读消息。同样是"参数不对"，一个被当成内部约束违反、一个被当成用户错误——写扩展时这种混用很常见，因为它不影响功能，只影响客户端能不能优雅处理。

### 第三步：伪造一段 source text，把报错文本接上

紧接着是一个看起来很奇怪的动作：拼一个 `command_buf`，内容是 `SELECT create_immv('relname' AS 'sql');` 后面再接一行原样的 `sql`，然后赋给 `pstate->p_sourcetext`。这段文本**从不被解析、也不会被执行**——真正跑的是 `sql` 本身。

它的用途是"给分析期的报错提供一份语句原文"。`transformStmt` 在分析阶段抛出的错误会引用 `pstate->p_sourcetext` 来做错误位置与上下文展示；如果这份文本是空的，用户只会看到一条没有上下文的报错。更实际的一处在下游：`ExecCreateImmv` 把这同一个 `pstate->p_sourcetext` 当作 `queryString` 传给 `RefreshImmvByOid`，最后落到 `pg_plan_query`——也就是说 `pg_stat_statements` 与错误上下文里看到的语句，是这段拼接出来的伪命令，而不是用户原本敲的那句 `SELECT pgivm.create_immv(...)`。源码里那句 `/* XXX: should we check t_sql before command_buf? */` 的自问，说的就是这段构造与参数校验的先后顺序还没理顺。

### 第四步：手工搭一个 CreateTableAsStmt

接下来是纯粹的节点构造：`makeNode(CreateTableAsStmt)`、`makeNode(IntoClause)`，逐字段填上目标关系、列名、访问方法、表空间、`onCommit`、`skipData`，再把原始 `SelectStmt` 同时挂到 `ctas->query` 与 `ctas->into->viewQuery` 两处。后者马上会被覆盖，但先填上是有意义的——`transformCreateTableAsStmt` 只有在 `objtype == OBJECT_MATVIEW` 时才写 `viewQuery`，万一将来有人把 `objtype` 改成别的，这里至少不会留一个野指针。

`objtype` / `relkind` 那两行还包了一层版本分支：PG14 起节点字段叫 `objtype`、取值 `OBJECT_MATVIEW`；PG13 及更早叫 `relkind`、取值就是 `OBJECT_MATVIEW` 这个枚举本身。同一个语义在两个大版本里换了名字，扩展只能靠 `PG_VERSION_NUM` 分叉。这类分叉在 createas.c 里遍地都是（`viewQuery` 的强转也是同一个原因：PG18 起它被声明成 `Query *`，之前是 `Node *`）。

### 第五步：transformStmt 把 raw 换成 Query，并顺手改写 viewQuery

`transformStmt(pstate, (Node *) ctas)` 走的是内核的分析路径：`transformCreateTableAsStmt` 先 `transformStmt` 分析 `ctas->query`，把结果写回 `stmt->query`；再在 `OBJECT_MATVIEW` 分支里做那四条检查；最后 `stmt->into->viewQuery = copyObject(query)`。

**这一步是整条链的关键接缝。** `create_immv` 先前手工塞进 `viewQuery` 的原始 `SelectStmt` 在这里被替换成一份**分析后、未改写**的 `Query` 副本。此后所有"把定义写进目录"的动作拿到的都是这一份。`create_immv` 自己只做了一句 `Assert(query->commandType == CMD_UTILITY && IsA(query->utilityStmt, CreateTableAsStmt))` 来确认形状，然后把 `query->utilityStmt` 转回 `CreateTableAsStmt` 交给 `ExecCreateImmv`。

### 第六步：ExecCreateImmv 的入口分派

`ExecCreateImmv` 是 `create_immv` 与 `restore_immv` 的共用入口，靠 `matviewOid` 是否有效分叉：

- **无效（create 路径）**：先 `CreateTableAsRelExists(stmt)` 查重名。重名在这里直接 `ereport(ERROR, "relation ... already exists")`——因为 `ctas->if_not_exists` 从来没被设过，恒为 false，内核那条"存在就跳过"的分支永远走不到。
- **有效（restore 路径）**：`replace` 为真先 `RemoveImmvEntry` 摘掉旧登记；否则 `isImmv` 一查，已在册就报 `relation ... is already registered as an IMMV`（`ERRCODE_DUPLICATE_OBJECT`）。

然后是一句 `do_refresh = !into->skipData`。对 `create_immv` 来说 `skipData` 恒为 false，所以 `do_refresh` 恒为 true——**`create_immv` 没有"只建定义不灌数据"的选项**，那条能力只存在于 `restore_immv(populate => false)` 里。

### 第七步：检查与改写：mutable 函数、restriction、rewriteQueryForIMMV

三道关，顺序固定：

1. `contain_mutable_functions(query)` 为真就拒。理由很硬：增量维护要在**事后**重算这段表达式，如果它依赖 `now()`、`random()` 这类易变函数，建视图那一刻算出的值与维护时算出的值不是同一个答案。所以报错提示是"函数必须标 IMMUTABLE"。
2. `check_ivm_restriction(query)` 走一遍节点树，把不支持形态（HAVING、窗口函数、集合运算、递归 CTE 等）在建表**之前**挡下。这一步在 createas.c 里，而 wipe 掉的是"等某次基表更新才炸"的那类延迟失败。
3. `rewriteQueryForIMMV(query, into->colNames)` 产出 rewritten 形态：EXISTS 子查询改写成 LATERAL、DISTINCT 转 GROUP BY、给每个聚合列补 `__ivm_count_<列>` 与（avg 才有的）`__ivm_sum_<列>`、最后给 DISTINCT/聚合查询补一列 `__ivm_count__`。

第一件在这里被拦下的还有列名超量：`list_length(colNames) > list_length(query->targetList)` 报 `too many column names were specified`。这句报错在 `create_immv_nodata` 里还有一份同文的检查，但**永远轮不到它**——改写这一步在前，而它用的正是用户原始目标列的长度。

### 第八步：create_immv_nodata 把 targetList 变成 ColumnDef

拿到 rewritten 之后，`ExecCreateImmv` 在 create 路径上调 `create_immv_nodata(rewritten->targetList, into)`。注意参数：传的是**改写后**的目标列，所以 `__ivm_count__` 这些隐藏列在这里正式成为表的列。这一步的注释写得很明确——"模仿 `create_ctas_nodata`"，也就是照抄 PostgreSQL 自己"没有数据也要先建表"的那套代码，好处是列定义、collation 校验、列名超量检查全部与内核一致。

### 第九步：create_immv_internal 建表、建 TOAST、写目录

`create_immv_internal` 是个"假 DDL"函数：把 `IntoClause` 的字段搬进一个临时的 `CreateStmt`，然后 `DefineRelation(create, RELKIND_RELATION, ...)`。三件事按顺序发生：

1. `DefineRelation` 建表并拿到 `ObjectAddress`。**relkind 硬编码为 `RELKIND_RELATION`**，注释还专门写了一句"IMMV 的 relkind 必须是普通表"。
2. `CommandCounterIncrement()` 之后 `NewRelationCreateToastTable`。绝大多数 IMMV 用不上 TOAST，但一个宽表视图（比如把大字段 join 进来）会用到，所以这一步不能省。`CommandCounterIncrement` 在 `NewRelationCreateToastTable` 内部还会再做一次，目的是让 TOAST 表对后续插入可见。
3. `StoreImmvQuery(objectId, into->viewQuery, false)`——**写目录，`ispopulated` 明确传 false**。

顺序不能换：`DefineRelation` 必须先成功（表 OID 有了），`StoreImmvQuery` 才有 key 可写；而 `recordDependencyOnExpr` 又在 `StoreImmvQuery` 里，所以依赖关系天然在表建好之后才登记。

### 第十步：StoreImmvQuery 写的是哪一份查询树

这个函数只有十来行，但有两处必须看清。

第一处，`values[]` 的四项：`immvrelid = viewOid`、`viewdef = CStringGetTextDatum(nodeToString(viewQuery))`、`ispopulated = 传入的 false`、`lastivmupdate` 置 NULL。用的是 `heap_form_tuple` + `CatalogTupleInsert`，也就是直接往系统表塞行，绕开了 SPI 与权限检查——扩展写自己的目录表就该这么做。

第二处，`recordDependencyOnExpr(&address, (Node *) viewQuery, NIL, DEPENDENCY_NORMAL)`。这一句把"视图定义里出现的所有对象"登记成 IMMV 的依赖，**回归测试里那条 `DROP TABLE t` 报 `other objects depend on it` 就是它**。没有这句，删掉基表之后 IMMV 会变成一张没人能维护的孤儿表，而数据库不会拦。

还有一处值得点出：写进目录的是 `into->viewQuery`，也就是**没有隐藏列**的 analyzed 形态。第二次改写（`RefreshImmvByOid` 里那次）必须能把隐藏列重新算出来，且列序与建表时一致。这个隐含契约没有任何断言保护，全靠 `rewriteQueryForIMMV` 是纯函数。

### 第十一步：RefreshImmvByOid 从目录重放定义

`ExecCreateImmv` 在 `do_refresh` 为真时调 `RefreshImmvByOid(relid, true, false, pstate->p_sourcetext, qc)`。注意第三个参数 `is_create = true`——它唯一的作用是跳过并发冲突检测（"这是创建，不是刷新，不用比 `lastivmupdate`"）。

这个函数开头做的第一件事是切换身份与收紧环境：`SetUserIdAndSecContext(relowner, ... | SECURITY_RESTRICTED_OPERATION)`、`NewGUCNestLevel()`，PG17 起还多一句 `RestrictSearchPath()`。理由在注释里：让视图定义里的函数以**属主**身份运行，并限制 `search_path`，这样"创建时能跑通、之后的 refresh 却失败"的概率会小很多。结束时 `AtEOXact_GUC(false, save_nestlevel)` 与 `SetUserIdAndSecContext(save_userid, save_sec_context)` 还原。

然后是目录操作：按主键查 `pg_ivm_immv`，查不到就报 `is not an IMMV`；读出 `oldPopulated`；`CheckTableNotInUse` 挡住"当前事务里已经有打开的扫描"这种自己踩自己的情况；再判断 `skipData != (!oldPopulated)` 决定要不要改写 `ispopulated`。**创建路径下 `oldPopulated` 是 false（刚被 `StoreImmvQuery` 写成 false），`skipData` 是 false，条件成立，于是这里把 `ispopulated` 翻成 true**——两阶段的状态交接就在这一行完成，紧接着一个 `CommandCounterIncrement` 让这行改动对本事务可见。

### 第十二步：先把基表触发器装上，再取快照

再往下是 `viewQuery = get_immv_query(matviewRel)`：读 `viewdef` 那一列的文本，`stringToNode` 还原成 `Query`。**这是第二阶段真正拿到定义的地方**——不是从 `ExecCreateImmv` 的栈上传下来的。

接着 `if (!skipData) dataQuery = rewriteQueryForIMMV(viewQuery, NIL);`：第二次改写，`colNames` 传 NIL。列名不需要了，因为名字已经在表的 `attname` 里；`resname` 对不对不影响按位置插入。这也解释了 `pg_ivm_get_viewdef` 为什么要拿表的目标列去覆盖 `Query` 的 `resname`——**列名的唯一真源是表定义，不是目录里的定义文本**。

然后是 `if (!skipData && !oldPopulated) CreateIvmTriggersOnBaseTables(dataQuery, matviewOid);`。位置很讲究，注释写了原因：要在"生成数据"之前装，因为装上之后才需要等并发事务结束、再取一份能看到它们提交结果的快照；反过来的话，灌数据与装触发器之间会留一个窗口，窗口里对基表的修改没人接住。

### 第十三步：make_new_heap 与 refresh_immv_datafill

数据不写进 IMMV 自己的堆，而是写进一张**临时堆**：`make_new_heap(matviewOid, tableSpace, relam, relpersistence, ExclusiveLock)` 复制目标表的结构（含 TOAST、访问方法、持久性），再 `LockRelationOid(OIDNewHeap, AccessExclusiveLock)` 钉住，`CreateTransientRelDestReceiver(OIDNewHeap)` 做成元组接收器。

取快照那两句 `PushActiveSnapshot(GetTransactionSnapshot())` 只在非事务级快照隔离级别下执行。注释说得很清楚：READ COMMITTED 下要重新推一份最新快照，才能看到"本事务开始之后、其他事务已提交"的基表改动。这也是 `create_immv` 在高隔离级别下只能给 WARNING 的技术根源——那里用的是事务级快照，看不到并发提交。

`refresh_immv_datafill` 自己是一条标准执行链：`copyObject` → `AcquireRewriteLocks` → `QueryRewrite` → `pg_plan_query` → `PushCopiedSnapshot` + `UpdateActiveSnapshotCommandId` → `CreateQueryDesc(..., dest, ...)` → `ExecutorStart` / `ExecutorRun` / `ExecutorFinish` / `ExecutorEnd`。返回值是 `queryDesc->estate->es_processed`，也就是这一趟插了多少行——最终就是 `create_immv` 的返回值。

### 第十四步：finish_heap_swap 换文件

`refresh_by_heap_swap` 只有一行 `finish_heap_swap(..., reindex = true)`。它把 IMMV 与临时堆的物理文件**整体交换**，然后重建目标表上的索引、丢掉临时堆。三个参数值得记：`reindex` 为真（交换后索引必须重建，否则索引里还是旧堆的 TID）、`RecentXmin` 与 `ReadNextMultiXactId()` 作为冻结与多事务的边界。

用堆交换而不是"先 DELETE 全部再 INSERT"有三个好处：旧数据对读者一直可见，直到提交那一刻才整体切换；不产生海量死元组；崩溃时要么全换要么全不换。代价是它需要 `AccessExclusiveLock` 级别的时间窗，以及一次整表复制。

### 第十五步：索引为什么在数据之后建

回到 `ExecCreateImmv`，`CreateIndexOnIMMV(query, matviewRel)` 是在 `RefreshImmvByOid` **之后**调用的。原因很直接：如果先建索引再灌数据，每一行插入都要维护一次 B+ 树；而这里的数据量可能是整张基表。

注意传给它的 `query` 是 `ExecCreateImmv` 里的**原始 analyzed 查询**（`stmt->query`），不是 `rewritten`。原因在于三条分支各自依赖的字段在原始形态里才完整：`query->groupClause` 有 GROUP BY，`query->distinctClause` 还留着 DISTINCT（改写会把它转成 `groupClause`），`query->hasAggs` 与 `groupClause == NIL` 一起识别"只有一行的聚合视图"。三条分支：

- 无 GROUP BY 的聚合 → 直接 `return`，不建索引（视图只有一行，键没有意义）。
- 有 GROUP BY → 用分组列建唯一索引。
- 有 DISTINCT → 用全部目标列建唯一索引。
- 都不是 → 从查询里推基表主键列（`get_primary_key_attnos_from_query`），推不出就发 `NOTICE` 并放弃。

索引名固定是 `<表名>_index`，`DefineIndex` 之后还会 `recordDependencyOn` 到每个基表主键约束上（`DEPENDENCY_NORMAL`）——所以删掉基表主键，这个索引会跟着消失。建之前还有一段 `CheckIndexCompatible` 的去重：已经存在等价索引就直接返回，不重复建。

### 第十六步：防改触发器最后装

`CreateChangePreventTrigger(relid)` 在索引之后。它一次性建四个语句级 BEFORE 触发器（INSERT / DELETE / UPDATE / TRUNCATE），`trigname` 都写 `IVM_prevent_immv_change`，都指向同一个 C 函数，`CreateTrigger` 的 `isInternal` 传 `true`，最后对每个都 `recordDependencyOn(..., DEPENDENCY_AUTO)`，收尾一次 `CommandCounterIncrement`。

**同一个 `trigname` 写四次而不冲突，靠的正是 `isInternal = true`**：内核在 `CreateTrigger` 里对内部触发器的名字追加 `_<trigger oid>` 保证唯一（`snprintf(internaltrigname, ..., "%s_%u", stmt->trigname, trigoid)`），而对用户触发器（`isInternal = false`）则原样使用、重名直接报 `trigger ... already exists`。所以磁盘上真实的 `tgname` 形如 `IVM_prevent_immv_change_16420`，四个各不相同；`stmt->trigname` 只是前缀。基表上那八个维护触发器同理，真实名字是 `IVM_trigger_ins_before_16431` 这种形态——`refresh_immv(x, false)` 里那句 `strncmp(tgname, "IVM_trigger_", 12)` 按前缀匹配，后缀不影响它。

那个 C 函数只做一件事：`ImmvIncrementalMaintenanceIsEnabled()` 为假就 `ereport(ERROR, "cannot change materialized view ...")`。而 `ImmvIncrementalMaintenanceIsEnabled()` 就是 `immv_maintenance_depth > 0`——也就是"当前是不是扩展自己的维护代码在写"。所以闸门不是"禁止写 IMMV"，而是"禁止**外人**写 IMMV"。

装在最末的理由也在这里：创建过程中 `RefreshImmvByOid` 往临时堆里写，临时堆是另一个 relid、没有这些触发器，所以理论上不冲突；但把顺序统一成"先干完活、再上锁"，就不需要论证这个例外了。

### 第十七步：返回值、命令标签与那句 WARNING

`RefreshImmvByOid` 结束时用 `SetQueryCompletion(qc, CMDTAG_REFRESH_MATERIALIZED_VIEW, processed)` 填了命令标签与行数；回到 `ExecCreateImmv` 又把它改成 `CMDTAG_SELECT`（`qc->commandTag = CMDTAG_SELECT`）。所以这条函数在协议层看起来像一次 SELECT，行数照样能报。再往外，`create_immv` 一句 `PG_RETURN_INT64(qc.nprocessed)` 把行数交出去——与 `REFRESH MATERIALIZED VIEW` 返回的行数同源，都是 `es_processed`。

最后是 `if (IsolationUsesXactSnapshot()) ereport(WARNING, ...)`。它发的是 `WARNING` 不是 `ERROR`，`errdetail` 说"视图可能不包含并发事务的影响"，`errhint` 给两条出路：改到 READ COMMITTED，或者事后跑一次 `refresh_immv`。选择 WARNING 的理由是：创建本身没有错，错的只是快照时机；报错会让一条本来能用的命令失败，而 WARNING 把决定权交给知道自己隔离级别的人。

<figure class="wiki-viz" data-viz="create-immv-ispopulated-steps" data-kind="step-machine" data-title="ispopulated 在创建路径上的推进：false → true，以及哪一步同时装了触发器"></figure>

## 一次操作里数据怎么变

拿一次具体创建走完：基表 `t (i int primary key)` 里有 100 行，执行 `SELECT pgivm.create_immv('mv', 'SELECT i FROM t')`。

| 步 | 动作 | 表 `mv` | `pg_ivm_immv` 行 | 基表触发器 |
|---|---|---|---|---|
| 0 | 起点 | 不存在 | 无 | 无 |
| 1 | `parseNameAndColumns` 拆出 `mv`，`pg_parse_query` 得到 1 条 `SelectStmt` | 不存在 | 无 | 无 |
| 2 | `transformStmt` 产出 analyzed `Query`，写回 `into->viewQuery` | 不存在 | 无 | 无 |
| 3 | 三道检查通过，`rewriteQueryForIMMV` 产出 rewritten（本例无隐藏列） | 不存在 | 无 | 无 |
| 4 | `DefineRelation` + `NewRelationCreateToastTable` | 建好，**0 行** | 无 | 无 |
| 5 | `StoreImmvQuery(oid, viewQuery, false)` | 0 行 | 1 行：`(mv, nodeToString, false, NULL)` | 无 |
| 6 | `RefreshImmvByOid` 读目录、`stringToNode`、再改写一次 | 0 行 | 同上 | 无 |
| 7 | `skipData != !oldPopulated` 成立 → 更新 `ispopulated` | 0 行 | `ispopulated` 变 **true**，`lastivmupdate` 仍 NULL | 无 |
| 8 | `CreateIvmTriggersOnBaseTables` | 0 行 | 同上 | `t` 上 8 个（4 事件 × 前后） |
| 9 | `make_new_heap` + `refresh_immv_datafill` | 0 行（数据在临时堆里，100 行） | 同上 | 同上 |
| 10 | `finish_heap_swap`（reindex） | **100 行**，文件已换 | 同上 | 同上 |
| 11 | `CreateIndexOnIMMV` → `mv_index`（unique on `i`），发 NOTICE | 100 行，多一个索引 | 同上 | 同上 |
| 12 | `CreateChangePreventTrigger` 装 4 个 BEFORE 触发器 | 100 行 | 同上 | 加上 IMMV 自身的 4 个 |
| 13 | 返回 `nprocessed = 100`；非事务级快照则无 WARNING | 100 行 | 同上 | 同上 |
| 14 | 第一次 `INSERT INTO t` 并提交 → `AtPreCommit_IVM` | 101 行（增量维护写） | `lastivmupdate` 写入 xid8 | 同上 |

把这张表压成三句话。

**第 4 步到第 7 步是"定义阶段"**：表、TOAST、目录行依次落定，`ispopulated` 从"无此行"到 false 再到 true，但表里的行数一直是 0。这中间如果事务回滚，目录行与空表一起消失，什么也不留。

**第 8 步到第 10 步是"数据阶段"**：触发器先装、数据后灌、最后整文件交换。交换是这条链上唯一一个"外部可见性突变"的时刻——之前读者看到空表，之后看到 100 行，中间没有"看到一半"的窗口。

**第 11 步到第 12 步是"配套阶段"**：索引与防改闸门都在数据之后。这两步如果失败，整个事务回滚，前两步一起撤销——所以不存在"表有数据但没索引也没闸门"的中间态被人看见。

### 为什么表必须先建空

因为 `RefreshImmvByOid` 需要四样东西才能干活：一个有效的 relid（`make_new_heap` 的原型）、一条目录记录（`get_immv_query` 的来源）、一个已知的 `oldPopulated`（决定要不要装触发器）、以及一个不在使用中的表（`CheckTableNotInUse`）。这四样只有"先建表 + 先写目录"才能同时满足。

反过来"先算数据再建表"（普通 CTAS 的路子）会撞上另一个问题：算数据要用改写后的查询，而改写要用 `into->colNames` 覆盖列名——列名最终是写在表定义上的，不先有表就没法确定。所以顺序不是风格，是依赖。

### 为什么定义要经过目录，而不是内存里直接传

`ExecCreateImmv` 手上明明已经有 `rewritten`，为什么不直接拿它灌数据，非要存进目录再读回来重算一遍？因为**第二阶段必须是"可以用一条 relid 触发"的**。`refresh_immv`、`restore_immv(populate => true)`、以及 `create_immv` 自己，手上都只有一个 relid（create 路径刚刚建出来、restore 路径从函数参数拿到）。把 `RefreshImmvByOid(relid, ...)` 做成唯一的填装入路，三条 SQL 入口就共用一套数据填充逻辑；连 TRUNCATE 触发的重算也复用同一对 `refresh_immv_datafill` + `refresh_by_heap_swap`，只是不从 `RefreshImmvByOid` 进去。

代价是每次创建都要多做一次 `nodeToString` / `stringToNode` 往返与一次重复改写。收益是这条路径只有一份实现，任何一处的修复（比如快照时机、身份切换、并发检测）自动对所有入口生效。

### 为什么 ispopulated 要先 false 再 true

`ispopulated` 的语义是"表里的内容是否已经与定义一致"。建表那一刻它是空的、定义已经登记，所以 false 是诚实的。把它一开始就写 true 会打开一个危险的窗口：如果灌数据阶段失败并回滚，目录行会跟着回滚——这种情况下 true 也没人看见；但如果有人在同一个事务里、灌数据之前读了这张 IMMV（比如定义里的某个函数做了查询），true 会让它以为数据在。

更实际的理由是 `RefreshImmvByOid` 里那句条件：`skipData != (!oldPopulated)`。它用"当前状态"与"目标状态"比较来决定要不要写目录，而不是无脑写。有了先 false 这一步，`create` 路径的目标状态（true）与当前状态（false）不同，状态更新才会发生；如果建表时就写 true，这句条件为假，`ispopulated` 的写入就被跳过了——恰好在这一条路径上是对的，但语义上就变成了"靠巧合正确"。

<figure class="wiki-viz" data-viz="create-immv-catalog-diff" data-kind="state-diff" data-title="pg_ivm_immv 一行在三个阶段的样子：无此行、ispopulated=false、ispopulated=true 而 lastivmupdate 仍是 NULL"></figure>

## 关键取舍

### 取舍一：借 OBJECT_MATVIEW 的身份，而不是自己写检查

放弃的是"语义纯粹"：IMMV 的 `relkind` 是 `r` 而不是 `m`，但节点里的 `objtype` 是 `OBJECT_MATVIEW`。这两个身份不一致会让人困惑——`\d` 显示普通表、`CREATE MATERIALIZED VIEW` 不认它，可内核分析器却按物化视图给它做检查。

换来的是四条检查与一整套节点构造免费：数据修改型 CTE、临时对象、绑定参数、unlogged 四条拒绝逻辑一行都不用写；`transformCreateTableAsStmt` 还会顺手把 `viewQuery` 填好，正好是 `StoreImmvQuery` 需要的那份 analyzed 形态。**用一次身份借用，换掉四段容易写漏、写错、写不全的检查代码**，这在扩展开发里几乎是标准操作。

### 取舍二：目录里存 nodeToString，而不是用户原文

放弃的是跨版本可移植与人类可读性：`viewdef` 是一串 `{QUERY :commandType 1 :querySource ...}`，直接看没法读；节点表示在大版本之间会变，PG13 的文本不能被 PG17 的 `stringToNode` 还原。

换来的是**可重放**。用户原文有太多不可重放的形态：`SELECT *` 依赖当时的表结构、`mv (a, b)` 让列名与定义分离、CTE 名字在不同 `search_path` 下解析结果不同。存节点树等于存"分析之后的确定答案"，重放时不受这些影响。代价由 `restore_immv` 与 `get_restore_immv_commands()` 承担——升级恢复时用**新版本**重新反解一次定义再写回，而不是搬旧文本。

### 取舍三：两阶段跨过一次内存边界，靠目录传状态

放弃的是局部性：一次函数调用被拆成两个文件里的两段，调试时要跨 createas.c 与 matview.c 看；中间态（空表 + `ispopulated=false` 的目录行）是真实存在、对同事务内可见的。

换来的是**填装逻辑只有一份**。`refresh_immv`、`restore_immv(populate)`、`create_immv`、以及 TRUNCATE 触发的重算，全都走 `RefreshImmvByOid` / `refresh_immv_datafill` / `refresh_by_heap_swap`。任何一处修复自动覆盖四条路径；测试也只需要对着 `refresh_immv` 写一遍。

### 取舍四：无 GROUP BY 的聚合视图不建索引

放弃的是"每张 IMMV 都有唯一索引"这条整齐的规则——用户看到 `NOTICE` 缺失、`\d` 里没有 `_index`，会怀疑是不是建失败了。

换来的是省掉一个永远只有一行的表上的索引。聚合视图没有 GROUP BY 时，整个视图就是一行（`SELECT count(*) FROM t` 恒返回一行），按行定位根本不需要键，索引维护反而是纯开销。同理，推不出唯一键时也只发 `NOTICE` 而不是报错：没有索引只影响维护性能，不影响正确性。

### 取舍五：高隔离级别只 WARNING，不 ERROR

放弃的是"要么一致要么失败"的强保证。在 `REPEATABLE READ` / `SERIALIZABLE` 下建出来的视图可能漏掉并发事务的影响，而这句话只是终端上的一行 `WARNING:`，很容易被忽略——尤其在 CI 或脚本里。

换来的是命令仍然成功。这与 `refresh_immv` 的选择正相反：那边同场景直接 `ERROR`（`ERRCODE_T_R_SERIALIZATION_FAILURE`，还带"重试可能成功"的 hint）。两处不对称的理由是**时机不同**：创建时视图刚建、还没有任何维护发生过，不一致可以靠事后一次 refresh 补上；而 refresh 本身是"重建一致性"的动作，它若还看到不一致，就没有下一道补救手段了。

## 边界与常见误解

**误解一：以为 `create_immv` 建的是物化视图。** 实际建的是 `RELKIND_RELATION` 的普通表，`create_immv_internal` 里那句 `relkind = RELKIND_RELATION` 是硬编码的，旁边的注释还专门强调了一遍。最直接的证据是 `get_immv_def` 的第一个检查：`get_rel_relkind(matviewOid) != RELKIND_RELATION` 就 `PG_RETURN_NULL()`——函数先确认"这是张表"才继续。附带后果是 `REFRESH MATERIALIZED VIEW mv` 对它会报"不是一个物化视图"，而 `SELECT * FROM mv` 完全正常。

**误解二：以为 `create_immv` 走的是 `CREATE TABLE AS` 那条灌数据的路。** 实际它走的是 `create_immv_nodata`——名字里的 "nodata" 说的是"建表阶段不带数据"，而这个函数对 `create_immv` 是**必经**的，因为 `skipData` 恒为 false、表恒先建空。数据是随后 `RefreshImmvByOid` 灌进临时堆再换文件换进去的。搞混这一点的后果是：看代码时找不到"数据从哪来"，因为建表那段真的一行数据都不会插。

**误解三：以为目录里的 `viewdef` 就是用户敲的那段 SQL。** 实际是 `nodeToString(analyzed Query)`，连列名覆盖都还没发生——用户写 `mv2 (x)` 时，`viewdef` 里仍是 `SELECT i`（`resname` 还是 `i`），列名 `x` 只存在于表定义里。所以 `get_immv_def` 输出 `SELECT i AS x FROM t`，那个 `AS x` 是 `pg_ivm_get_viewdef` 拿表的目标列覆盖 `resname` 之后反解出来的。**"定义文本"与"输出文本"是两份东西**，中间隔着一个 tupledesc。

**误解四：以为隐藏列也写在 `viewdef` 里。** 不在。`StoreImmvQuery` 收到的是 `into->viewQuery`（analyzed，没有隐藏列），而 `create_immv_nodata` 拿到的是 `rewritten->targetList`（有隐藏列）。所以目录里的定义与表的结构**故意不同**：表上多出 `__ivm_count__` 这些真列，定义里一个都没有。灌数据时靠"再改写一次"把它们算回来——这意味着 `rewriteQueryForIMMV` 必须是确定性的纯函数，同一个输入必须给同一个列序，否则数据会静默灌错列。

**误解五：以为高隔离级别下 `create_immv` 会失败。** 只发 `WARNING`。而且这个 `WARNING` 是有条件的：`IsolationUsesXactSnapshot()` 为真才发，也就是 `REPEATABLE READ` 与 `SERIALIZABLE`。同一场景下 `refresh_immv` 是 `ERROR`（`the materialized view is incrementally updated in concurrent transaction`），`IVM_immediate_before` 在多表视图上也是 `ERROR`——同一个问题三种处置，取决于"此刻还有没有补救手段"。

**误解六：以为 `refresh_immv(x, false)` 会把所有触发器都卸掉。** 它只卸名字以 `IVM_trigger_` 开头的那些，也就是装在**基表**上的八个维护触发器；`IVM_prevent_immv_change` 不在这个前缀里，所以 IMMV 自身那四个防改触发器会留着。这个区分很要紧：如果连防改触发器一起卸掉，从"关掉维护"到"重新开启维护"的这段时间里，用户就能直接往 IMMV 里写脏数据。

**误解七：以为重名会走 `CreateTableAsRelExists` 的返回分支。** 那句 `if (CreateTableAsRelExists(stmt)) return InvalidObjectAddress;` 实际上永远拿不到 `true`：PG14 起调的是内核同名函数，而它只有在 `ctas->if_not_exists` 为真且关系已存在时才返回 true；`create_immv` 从来没设过这个字段（`makeNode` 出来就是 false），所以内核直接 `ereport(ERROR, "relation ... already exists")`。PG13 及更早用的是本文件里那份静态副本，逻辑相同、`ctas->if_not_exists` 同为 false。也就是说 `ExecCreateImmv` 在这条路径上**只会抛错、不会返回**，而 `qc` 也就没有"未初始化就被读"的机会。

**误解八：以为改一改视图定义再 `restore_immv` 就能换掉列。** `check_immv_compatibility` 逐列比对 `attname`、`atttypid`、`atttypmod`、`attcollation`，任何一项不同都报 `table definition mismatch with view definition`，并指明是哪一列；列数多了报 `too many columns in table`，少了报 `table is missing column`。所以 `restore_immv` 的语义是"给一张已存在的、结构完全匹配的表补回元数据与触发器"，不是"重新定义它"。

**误解九：以为 `create_immv` 的返回值是"视图里的行数"。** 是**这一趟插入的行数**，来自 `queryDesc->estate->es_processed`，与 `REFRESH MATERIALIZED VIEW` 报的行数同源。对带 GROUP BY 的视图，它是分组数；对无 GROUP BY 的聚合视图，它恒为 1；对空结果的视图，它是 0——而视图"有 0 行"与"建视图插了 0 行"是同一件事，但别拿它去判断视图"是否已填充"，那个要看 `ispopulated`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `pg_ivm.c` | `create_immv` | SQL 入口：拆名字、解析、造 `CreateTableAsStmt`、调 `ExecCreateImmv` |
| `pg_ivm.c` | `parseNameAndColumns` | 引号状态机找左括号，拆限定名与列名列表 |
| `pg_ivm.c` | `CreateChangePreventTrigger` | 建四个语句级 BEFORE 触发器，挡住外部对 IMMV 的写 |
| `createas.c` | `ExecCreateImmv` | 两阶段的总调度：查重、检查、改写、建表、填装、索引、闸门 |
| `createas.c` | `create_immv_nodata` | 从 rewritten 目标列造 `ColumnDef`，列名可被 `colNames` 覆盖 |
| `createas.c` | `create_immv_internal` | 假 `CreateStmt` → `DefineRelation` → TOAST → `StoreImmvQuery` |
| `createas.c` | `StoreImmvQuery` | 写目录行：`viewdef` 用 `nodeToString`，`ispopulated` 传 false，`lastivmupdate` 置 NULL |
| `createas.c` | `CreateIndexOnIMMV` | 按 GROUP BY / DISTINCT / 基表主键三条路推唯一键，推不出发 NOTICE |
| `createas.c` | `rewriteQueryForIMMV` | 补隐藏列、DISTINCT 转 GROUP BY、EXISTS 转 LATERAL |
| `matview.c` | `RefreshImmvByOid` | 第二阶段主体：读目录、翻 `ispopulated`、装触发器、换堆、并发检测 |
| `matview.c` | `get_immv_query` | 从 `viewdef` 文本 `stringToNode` 还原查询树 |
| `matview.c` | `refresh_immv_datafill` | 改写 → 加锁 → 规划 → 执行，行数由 `es_processed` 给出 |
| `matview.c` | `refresh_by_heap_swap` | `finish_heap_swap`，`reindex = true` |
| `pg_ivm.h` | `Anum_pg_ivm_immv_viewdef` | 目录列号 2，四处 `values[]` 下标都靠它 |
| `pg_ivm.h` | `Anum_pg_ivm_immv_ispopulated` | 目录列号 3，两阶段的状态标记 |
| `pg_ivm--1.10.sql` | `pg_ivm_immv` | 四列定义：`immvrelid` 主键、`viewdef`、`ispopulated`、`lastivmupdate` |
| `ruleutils.c` | `pg_ivm_get_viewdef` | 反解定义文本，并用表的目标列覆盖 `resname` |

## 参考

- [pg_ivm 官方仓库](https://github.com/sraoss/pg_ivm)：本文所有符号的出处，`createas.c` 与 `matview.c` 两个文件覆盖了整条创建路径。
- [pg_ivm README 的 create_immv 一节](https://github.com/sraoss/pg_ivm/blob/main/README.md)：函数签名、自动建索引的三种情形、以及高隔离级别只给警告的上游说明。
- [PostgreSQL CREATE MATERIALIZED VIEW](https://www.postgresql.org/docs/current/sql-creatematerializedview.html)：`objtype` 借用的那个身份在内核里的语义与限制，对照可知哪些检查是免费的。
- [PostgreSQL CREATE TABLE AS](https://www.postgresql.org/docs/current/sql-createtableas.html)：`CreateTableAsStmt` 与 `IntoClause` 的原始用途，本文只是把它当壳用。
- [PostgreSQL 扩展构建说明](https://www.postgresql.org/docs/current/extend-extensions.html)：解释为什么扩展加不了 SQL 关键字，只能以函数形式接收视图定义字符串。

## 与主核 / AI 的关系

主核目前没有"物化视图"这一类对象，创建路径都是"一次 DDL 决定一切"。对照这一页，五条工程启示：

1. **没有语法入口时，字符串入口要把"解析"当成正式的一层。** `parseNameAndColumns` 手写了引号状态机、还单独处理了列名列表，就是为了让字符串入口不退化成一个正则。给 agent 设计"接受一段配置字符串"的接口时，要么给它一个真正的解析器，要么明确限定它只能接受哪种形态——中间地带最后一定会在引号、括号、空白上翻车。
2. **借壳拿检查是划算的，但要把"壳的身份"与"真实身份"写成一处可查的常量。** 这里 `objtype = OBJECT_MATVIEW` 与 `relkind = RELKIND_RELATION` 并存，两个值必须一起看才不出错。任何"借用一个类型/枚举来复用逻辑"的设计，都要在代码里留一个显式的地方说明这对映射，否则下一个维护者会按 `objtype` 去推断 `relkind`。
3. **两阶段之间只传"可持久化状态"，不传内存对象。** 穿过 `RefreshImmvByOid` 的只有 relid，其余全靠目录两列重建。这条纪律让 `create_immv`、`refresh_immv`、`restore_immv(populate)` 三个 SQL 入口共用一份填装逻辑，代价是每次都要重建。给 agent 设计多阶段流程时，把中间态写成"可落在存储里的最小集"，比在内存里传一堆上下文更容易复用、也更容易在崩溃后恢复。
4. **顺序即契约，而且要用注释把"换顺序会怎样"写在旁边。** 空表 → 目录 → 触发器 → 数据 → 索引 → 闸门，每一步的注释都给了理由（"要在生成数据之前装触发器因为要先等并发事务"）。这类顺序在代码里看不出来，只能靠注释；没有注释的顺序，下一个人一定会按"看起来更顺"的方式重排。
5. **同一类失败在不同阶段的处置可以不同，但必须能解释。** 并发维护冲突在 `create_immv` 是 WARNING、在 `refresh_immv` 是 ERROR、在多表视图的 `before` 触发器里也是 ERROR。三种处置的共同理由是"还有没有下一道补救手段"。给 agent 定错误策略时，判据不该是"严重程度"，而是"此刻还能不能补救"——否则它会一律选 ERROR，把可恢复的场景变成不可恢复。
