---
project: postgres
feature: rewrite-and-views
page_type: feature
schema_version: 2
refs:
  - path: src/backend/rewrite/rewriteHandler.c
    symbols: [QueryRewrite, rewriteTargetView, AcquireRewriteLocks]
  - path: src/backend/rewrite/rewriteDefine.c
    symbols: [DefineRule]
---

# 重写与视图展开

<figure class="wiki-viz" data-viz="postgres-k03-rewrite-and-views" data-kind="flow-chart" data-title="重写与视图展开"></figure>

## 一句话职责


重写阶段把一条已分析的查询按规则与视图定义展开成若干待执行查询，并挂上行级安全条件。

讲查询重写与视图展开：QueryRewrite 的三步（非 SELECT 规则 → SELECT 规则/视图展开 → 标签归属）、rewriteTargetView 的自动更新视图、fireRIRrules 与 activeRIRs 防环、RLS 条件注入与权限位迁移。

## 先讲个场景

语义分析完成后，查询里对视图的引用还只是一个 `RangeTblEntry`（指向 `pg_class` 里 `relkind = 'v'` 的那一行）。但视图没有存储 —— 它只是一条定义。重写（rewrite）这一步把这条定义「展开」进查询：`SELECT a FROM v` 里的 `v` 被替换成视图定义的子查询，外层的列引用被改指向子查询的输出列。展开之后，规划器只看到基表与子查询，不再需要关心「视图」是什么。

同一步也处理「规则」（`CREATE RULE`）：一条 `ON INSERT` 的规则可以把一个 `INSERT` 改写成「往另一张表插入并记日志」，或者干脆替换（`INSTEAD`）原操作，甚至一条语句变成多条或不执行。这就是为什么 `QueryRewrite` 返回的是一个**查询列表**而不是一条查询。它的顺序是先 `RewriteQuery`（应用非 SELECT 规则）、再 `fireRIRrules`（展开 SELECT 规则/视图）—— 因为规则动作可能产生新的查询，而新查询里对视图的引用也需要展开。

RLS（行级安全）的过滤条件也在这里注入：对每个表 RTE 取策略条件（`securityQuals`、`withCheckOptions`），拼到查询里。这个阶段只做结构改写并保留/迁移权限位，不做规划、不执行，也不做权限的最终校验。

## 数据结构长什么样


### `pg_rewrite` 里的一行：`RewriteRule`

规则存在系统目录 `pg_rewrite` 里，一行是一个 `FormData_pg_rewrite`：`rulename`（规则名）、`ev_class`（作用的关系 OID）、`ev_type`（事件：`'1'`=SELECT、`'2'`=UPDATE、`'3'`=INSERT、`'4'`=DELETE，即 `CMD_SELECT`/`CMD_UPDATE`/`CMD_INSERT`/`CMD_DELETE` 的字符编码）、`ev_enabled`（规则启用状态：`'O'`=origin、`'D'`=disabled、`'A'`=always、`'R'`=replica）、`is_instead`（是否 INSTEAD，即替换原动作）、`ev_qual`（`pg_node_tree`：`WHEN` 条件表达式）、`ev_action`（`pg_node_tree`：动作查询列表）。在内存里，`RewriteRule` 有 `ruleId`、`event`、`qual`、`actions`、`action`、`enabled` 等字段。视图的规则是一条 `event = CMD_SELECT`、`is_instead = true` 的规则，动作就是视图定义的 `SELECT` 查询。

### `Query` 清单的传递

`QueryRewrite` 的入参是 `Query *parsetree`，返回值是 `List *`（`Query` 的列表）。`RewriteQuery` 输出 `querylist`（每条可能是从规则动作拷出来的查询，其中第一条通常是原查询本身，当存在非 INSTEAD 规则时把它放在规则动作之后或之前视情况而定）。`fireRIRrules` 是原地修改——它对每个查询递归处理其中的 RTE。之后还要处理 `resultRelation`（目标表的下标）：如果目标表被重写改成了别的表（比如 INSERT 规则的目标），要把 `resultRelation` 指向新的 RTE。`AcquireRewriteLocks` 在重写开始前对所有 rtable 里的关系取锁（也用于对「非解析器直接产出」的树补锁）。

### `Query` 的 `hasRowSecurity` 与 `securityQuals`

RLS 注入后，`Query` 上有 `hasRowSecurity`（是否需要按 RLS 处理），RTE 上有 `securityQuals`（读取时要满足的条件列表）与 `withCheckOptions`（写入时校验的条件）。`security_barrier` 视图会让这些条件在视图的上下文中被隔离（`SecurityBarrier` 视图与普通视图在规划时的处理不同，这是为了避免优化器把用户的泄露性函数下推到过滤条件之前）。

### `view_query_is_auto_updatable` 的可更新条件

一个视图能被自动更新（可对其做 INSERT/UPDATE/DELETE 并由重写器改写成对基表的 DML）需要满足：它的 `SELECT` 是「单表、无 JOIN、无聚合/窗口/DISTINCT/GROUP BY/HAVING/集合操作/LIMIT/OFFSET、目标列里不含可 volatile 的函数或某些表达式、不涉及外表的只读等」—— 具体由 `view_query_is_auto_updatable` 逐条检查，返回 NULL 表示可更新，否则返回不能更新的原因（错误消息的文本）。此外「列级可更新性」由 `view_col_is_auto_updatable` 检查（例如某一列来自 `CASE` 表达式就不可更新）。`rewriteTargetView` 会在改写前调用这两个检查，若不通过则 `error_view_not_updatable` 报错（除非视图上有 `INSTEAD OF` 触发器，那种情形交给执行器）。

### `RelationGetRewriteRules` 的缓存

关系的规则列表并非常常查 `pg_rewrite`：`RelationGetRewriteRules(rel)` 在 `rel->rd_rules` 还不存在时从 `pg_rewrite` 读入，缓存在 `Relation` 里（`rd_rules_cached` 标志）。`fireRIRrules` 与 `RewriteQuery` 都通过这个缓存拿规则，理由是规则体系在事务间不常变化（即使被 DDL 更改，`Relation` 缓存会随 `CacheInvalidateRelcache` 失效）。另外 `RelationGetIndexExpressions`、`RelationGetCheckConstraints` 等类似接口也采用了「在 Relation 上缓存目录内容」的模式。

### `Query` 中与重写有关的字段

`Query` 里与重写直接相关的字段：`commandType`、`querySource`、`canSetTag`、`resultRelation`（目标表在 `rtable` 中的下标，0 表示没有目标表）、`rtable`、`jointree`、`targetList`、`returningList`（DML 的 `RETURNING` 表达式）、`withCheckOptions`（写入后要校验的条件）、`hasRowSecurity`、`override`（`OVERRIDING SYSTEM VALUE` 等）、`constraintDeps`（该查询引用的约束依赖，用于缓存失效），以及 `stmt_location`/`stmt_len`（源串中的位置）。重写修改的是这些字段所引用的结构（RTE 的替换、Var 的重指、列表的拼接）。

## 机制是什么



`QueryRewrite` 只处理 `QSRC_ORIGINAL` 且 `canSetTag` 的顶层查询。它分三步：先用 `RewriteQuery` 应用所有非 SELECT 规则（可能得到零到多条查询），再对每条查询执行 `fireRIRrules` 展开 SELECT 规则即视图，最后决定哪条查询负责设置命令结果标签。返回的是一个查询列表，因为一条规则可以展开出多条动作。

边界上，此机制不规划、不执行，也不进行权限校验；它只做结构改写并记录权限位。视图展开把视图的 ON SELECT 规则换成基表引用，`rewriteTargetView` 只处理目标是视图、且视图可自动更新的情形；含 INSTEAD OF 触发器或不可自动更新的视图交由递归的 `RewriteQuery` 与执行器处理。行级安全（RLS）条件也在此阶段注入。

重写阶段的核心抽象是「**规则 = 事件 + 条件 + 动作列表**」。一条规则挂在某个关系（`ev_class`）上，针对一个事件（SELECT/INSERT/UPDATE/DELETE），有一个可选的 `WHEN` 条件（`ev_qual`）和一组动作查询（`ev_action`）。应用规则时，如果条件成立，就把动作查询实例化：把动作里的 `OLD`/`NEW` 变量替换成对目标表的引用（旧行/新行），把它们合并进结果查询列表。`is_instead` 标记决定是「替换」原操作还是「附加」在原操作之后。视图是这个机制的**特例**：视图的 `ON SELECT` 规则（`is_instead = true`）的动作就是视图定义的查询 —— 所以「展开视图」和「应用一条 SELECT 规则」是同一件事（`fireRIRrules` 做的）。RLS 条件也被看作是这个阶段要注入的查询片段（`securityQuals`、`withCheckOptions`），只是它来自策略（`pg_policy`）而不是 `pg_rewrite`。

重写的「顺序」本身是一条语义规则：**非 SELECT 规则先、SELECT 规则后**。原因是非 SELECT 规则（`ON INSERT`/`UPDATE`/`DELETE`）的动作可能本身引用视图，也可能把原动作变成一个对不同关系的操作；只有先把这些事件规则都应用完、产出一批查询，再用 `fireRIRrules` 统一展开其中所有对视图的引用，才能保证「规则的动作也在重写范围内」。反过来若先展开视图再应用事件规则，规则动作里新出现的视图就会漏掉展开。另一条语义规则是「规则可以一条变多条」：`DO ALSO` 规则把规则动作与原动作一起放进列表；`DO INSTEAD` 替换原动作；`DO INSTEAD NOTHING` 让列表为空。执行器（`ExecutorStart`/`ExecutorRun`）因此要能处理「一组查询」，而 `canSetTag` 决定哪一条负责报告命令标签。还有一点：**重写不做权限校验**，它只是把权限位（`requiredPerms`、`selectedCols`…）与 `checkAsUser`（以谁的身份检查权限，即 `security_invoker` 与否）带到改写后的基表 RTE 上，让执行器在真正读表时按正确的身份检查。

## 怎么实现的



1. `AcquireRewriteLocks` 递归遍历 rtable：关系 RTE 按 `rellockmode` 取锁并持有到事务结束（`forExecute` 为 false 时降为 `AccessShareLock`），同时刷新 `rte->relkind`；JOIN RTE 中被删除列的 alias var 置为 NULL；子查询 RTE 与 CTE、SubLink 子查询递归处理。
2. `QueryRewrite` 调 `RewriteQuery` 应用非 SELECT 规则，得到 `querylist`；每条查询再经 `fireRIRrules` 展开 SELECT 规则，并把 `queryId` 回填为原始查询的 id。
3. `fireRIRrules` 逐个 RTE 检查 `rd_rules` 中的 `CMD_SELECT` 规则；对已使用的关系应用 `ApplyRetrieveRule`；用 `activeRIRs` 检测视图自引用造成的无限递归。
4. `rewriteTargetView` 复制视图的 ON SELECT 查询，校验 `view_query_is_auto_updatable` 与列级可更新性，取基表的 `RowExclusiveLock`，把基表 RTE 追加到外层 rtable，把视图 targetlist 的 Var 改指新 RTE。
5. 随后迁移权限信息：新 RTE 的 `checkAsUser` 依 `security_invoker` 取查询者或视图属主，`requiredPerms` 继承视图，`selectedCols` 保留基表位图，`insertedCols`/`updatedCols` 经 `adjust_view_column_set` 映射到基表列；视图 RTE 的 `securityQuals` 移到新目标 RTE。
6. `ReplaceVarsFromTargetList` 替换外层所有引用视图的 Var，`ChangeVarNodes` 把 `resultRelation` 等 RTI 引用改指基表，非 DELETE 语句还要按视图 targetlist 修正 resno。
7. RLS 挂接在 `fireRIRrules` 内：对普通表与分区表 RTE 调 `get_row_security_policies` 取 `securityQuals` 与 `withCheckOptions`，插入到 RTE 与查询的前部；新条件含 SubLink 时补锁并递归触发 RIR，同样用 `activeRIRs` 防环。
8. 规则定义侧由 `DefineRule` 完成：先 `transformRuleStmt` 分析动作与条件，再以 `AccessExclusiveLock` 锁定关系，交给 `DefineQueryRewrite` 校验可适用 relkind、属主权限、禁止改写 OLD/NEW，并写入 `pg_rewrite` 与依赖记录。

关键函数与分工：**`AcquireRewriteLocks`** 递归遍历 rtable（含子查询 RTE、CTE、SubLink 子查询）对关系取锁并持到事务结束，同时刷新 `rte->relkind`、把 JOIN RTE 中已删除列的 alias Var 置空。**`RewriteQuery`** 对目标表按事件查规则（`matchLocks`、`HeapTuple` 或从 `RelationGetRewriteRules` 缓存取），逐个应用：`ApplyRule` 检查规则启用状态与 `WHEN` 条件，`RewriteRuleAction` 实例化动作查询并把 `NEW`/`OLD` 引用替换成对目标表的 `Var`（`ReplaceVarsForInsert` 等），把结果按 `is_instead` 决定是把原查询替换掉还是追加其后。**`fireRIRrules`** 遍历 rtable 中 `rtekind = RTE_RELATION` 且关系有 SELECT 规则的项，调 `ApplyRetrieveRule`：把视图的 `ON SELECT` 动作拷成一个子查询 RTE，替换原 RTE；用 `activeRIRs` 列表检测自引用（已在展开中就报无限递归）；用 `ReplaceVarsFromTargetList` 把外层引用视图列的 `Var` 改指子查询列。**`rewriteTargetView`**：对 DML 目标为视图的情形，校验 `view_query_is_auto_updatable`（单表、无聚合/窗口/集合操作等，可更新的列有约束）、取基表锁、建基表 RTE 并迁移权限信息（`checkAsUser` 依 `security_invoker`、`requiredPerms` 继承、`selectedCols` 保留、`insertedCols`/`updatedCols` 经 `adjust_view_column_set` 映射、`securityQuals` 搬到新目标 RTE）。**RLS**：对普通表与分区表 RTE 调 `get_row_security_policies` 取 `securityQuals`、`withCheckOptions`，`securityQuals` 拼在 RTE 现有条件**之前**（保证表自身的策略优先于 security-barrier 视图的条件）；新条件含 `SubLink` 时递归 RIR。**规则定义侧** `DefineRule`/`DefineQueryRewrite`：校验 relkind、属主权限、禁止改写 OLD/NEW，写入 `pg_rewrite` 并登记依赖。

实现细节再补几条。**规则启用状态**：`RewriteRule.enabled` 来自 `pg_rewrite.ev_enabled`，只有 `'O'`（origin，默认，普通会话生效）与 `'A'`（always）在正常会话中应用，`'D'`（disabled）不应用、`'R'`（replica）只在复制/恢复时应用；`ev_enabled` 用于逻辑复制时让规则不重复执行。**`WHEN` 条件**：规则的 `ev_qual` 被分析成一个表达式，应用时以 `OLD`/`NEW` 的当前值检查；不满足就不应用这条规则。**规则动作的实例化**：`RewriteRuleAction` 复制规则的 action（一个 `Query` 列表），把其中的 `OLD`/`NEW` 变量引用（`RangeTblEntry` 的 `rtekind = RTE_RELATION` 加一个特殊标记 `rte->self_reference`）替换成对目标表的 `Var`，并把目标表 RTE 追加进动作查询的 rtable。**`activeRIRs`**：一个 `List`（实际上是 `Oid` 列表）记录正在展开的关系，`fireRIRrules` 进入某关系的规则展开前先把 OID 加进去，结束时移除；在 `ApplyRetrieveRule` 里若发现某视图的 OID 已在 `activeRIRs` 中就 `ereport(ERROR, "infinite recursion detected in rules for relation ...")`。**`selectRuleAction`**：找视图的 `ON SELECT` 规则（名字通常是一个内部名），若视图没有该规则（比如被删掉了）就报错。**`security_barrier` 视图**：在 `fireRIRrules` 里对带 `security_barrier` 的视图，把它的 `securityQuals` 作为一个「屏障」放到子查询的 `securityQuals` 上（在规划时阻止条件下推），以保证用户提供的泄露性函数不能在策略过滤之前运行。

## 一次操作里数据怎么变


前面走了 `SELECT ... FROM v` 的展开，这里换一个：**一条 `ON INSERT` 的规则**。

假设 `CREATE RULE r AS ON INSERT TO t1 DO ALSO INSERT INTO log VALUES (NEW.id)`。执行 `INSERT INTO t1 VALUES (5)`：语义分析产出 `Query{commandType = CMD_INSERT, resultRelation = t1 在 rtable 中的下标}`。`QueryRewrite` 调 `RewriteQuery`：它按事件 `CMD_INSERT` 查 `t1` 的规则，找到 `r`（`is_instead = false`，即「DO ALSO」）。处理逻辑是：先把原查询（`INSERT INTO t1 ...`）留在 `querylist` 中；再把规则的动作（`INSERT INTO log ...`）实例化 —— 动作查询里的 `NEW` 被替换成对 `t1` 的引用（`ReplaceVarsForInsert`/`RewriteRuleAction` 之后，动作查询的 rtable 里追加 `t1` 的 RTE，`NEW.id` 对应的 `Var` 指向 `t1` 的 `id` 列，且从「新插入的行」取值——在 INSERT 中即那个 `VALUES` 的常量）。于是 `querylist` 变成两条查询。之后对这两条查询各调 `fireRIRrules` 展开其中可能出现的视图，并把 `queryId` 回填。最后 `QueryRewrite` 决定哪条（或多条）设置标签：`canSetTag` 被设为「只有原查询能设置命令标签」，因为执行器会依次执行这个列表里的查询、并且只有其中一个发 `CommandComplete`。

执行阶段（`ExecutorStart` 之前的 `ExecutorRun` 循环对每个 Query 调用）会按列表依次执行这两条查询：先把行插入 `t1`，再把 `log` 插入一条。`INSERT 0 1` 的标签来自原查询。如果规则是 `DO INSTEAD`，则原查询被**替换**（不出现在 `querylist` 里），`commandType` 也可能变成规则动作的类型；如果 `DO INSTEAD NOTHING`，`querylist` 为空，语句什么也不做。

### 一条被 `DO INSTEAD NOTHING` 的规则

若 `CREATE RULE r AS ON DELETE TO t DO INSTEAD NOTHING`，执行 `DELETE FROM t`：`RewriteQuery` 找到 `r`，`is_instead = true` 且动作列表为空 —— 原查询被移除、没有新查询加入，`querylist` 为空。`QueryRewrite` 返回 `NIL`。执行路径看到空列表，就不调用执行器，命令标签报告 `DELETE 0`（由 `QueryCompletion` 给出）。与之对比的是没有规则时的普通 `DELETE`：`querylist` 里只有原查询，`canSetTag = true`，执行后报告 `DELETE n`。

### 一条 `DO ALSO` 的规则与 `RETURNING`

`CREATE RULE r AS ON UPDATE TO t DO ALSO INSERT INTO log VALUES (NEW.id)`，执行 `UPDATE t SET x = 1 RETURNING id`：原查询的 `returningList` 含 `id` 的 `Var`；规则动作查询是 `INSERT INTO log ...`，它没有 `returningList`。重写后 `querylist` 有两条查询，原查询（带 `RETURNING`）的 `canSetTag = true`，规则动作的 `canSetTag = false`。执行器按顺序执行：先（或按规则顺序）执行动作查询（`log` 插入），再执行原查询并收集 `RETURNING` 的行返回给客户端（`SELECT` 风格的结果集）。这也解释了为什么 `RETURNING` 的结果只来自原查询 —— 规则动作的 `RETURNING` 若存在，其结果不会被发送给客户端（除非规则是 `DO INSTEAD` 并成为主查询）。

## 边界与常见误解


- **误解：视图是存储的结果。** 不是。视图只有定义（`pg_rewrite` 里一条 `ON SELECT` 规则），每次查询时展开。物化视图（`MATERIALIZED VIEW`）才存结果，另有机制。
- **误解：重写只处理视图。** `CREATE RULE` 的规则可以是 `ON INSERT`/`UPDATE`/`DELETE`，可以让一条语句变成多条或不执行。顺序是先非 SELECT 规则、后 SELECT 规则 —— 反过来的话，规则动作里新出现的视图引用就不会被展开。
- **误解：重写阶段校验权限。** 不。它只保留/迁移权限位（`requiredPerms`、`selectedCols`/`insertedCols`/`updatedCols`、`checkAsUser`），真正的 ACL 校验在执行阶段。
- **误解：视图展开由规划器做。** 不，由重写器在计划之前完成；规划器只处理基表与子查询。
- **误解：`QueryRewrite` 返回一条查询。** 它返回一个列表：一条规则可以展开成多条动作，`DO INSTEAD NOTHING` 时甚至为空。
- **误解：视图自引用一定报错。** 它靠 `activeRIRs` 检测并报「infinite recursion in rules for relation」错误，而不是栈溢出 —— 但同样不允许。
- **边界**：本页讲重写的结构展开（规则应用、视图展开、RLS 条件注入、权限位迁移）。规划器、执行器、RLS 策略的语义各自另有页面。

- **误解：`QueryRewrite` 只针对 SELECT。** 它处理所有可优化语句（含 INSERT/UPDATE/DELETE/MERGE）；`fireRIRrules` 的「RIR」是「retrieve」规则（即 SELECT 规则）之意，两者分工不同。
- **边界**：本页只讲结构重写。规划、执行、权限校验的算法在各自页面。

## 关键取舍


- **源码事实：**`AcquireRewriteLocks` 对关系 RTE 取锁后 `relation_close(rel, NoLock)`，注释说明锁要持有到事务结束；`forExecute=false` 时统一用 `AccessShareLock`。**架构推论：**重写、规划、执行都依赖同一份模式快照，因此放弃阶段性释放锁；若提前放锁，中途 DDL 会让已展开的查询与基表结构不一致。
- **源码事实：**`rewriteTargetView` 仅对可自动更新的视图做基表替换，并把视图权限位映射到基表；不可自动更新时 `error_view_not_updatable` 报错而非静默回退。**架构推论：**把视图展开放在重写阶段，使规划器只需处理基表；若留给规划器再展开，权限与 RLS 条件的挂接位置将无法在此阶段确定。
- **源码事实：**RLS 的 `securityQuals` 被拼到 RTE 现有 `securityQuals` 之前，注释说明这样保证表自身的 RLS 条件优先于 security-barrier 视图的条件。**架构推论：**顺序即优先级；若反过来拼接，视图屏障条件可能先于策略过滤，造成策略可见范围被错误放大。

- **源码事实：`AcquireRewriteLocks` 对关系 RTE 取锁后 `relation_close(rel, NoLock)`，注释说明锁要持有到事务结束；`forExecute = false` 时统一用 `AccessShareLock`。** 架构推论：重写、规划、执行都依赖同一份模式快照，因此放弃阶段性释放锁；若提前放锁，中途 DDL 会让已展开的查询与基表结构不一致。
- **源码事实：`rewriteTargetView` 仅对可自动更新的视图做基表替换，并把视图权限位映射到基表；不可自动更新时 `error_view_not_updatable` 报错而非静默回退。** 架构推论：把视图展开放在重写阶段，使规划器只需处理基表；若留给规划器再展开，权限与 RLS 条件的挂接位置将无法在此阶段确定。
- **源码事实：RLS 的 `securityQuals` 被拼到 RTE 现有 `securityQuals` 之前，注释说明这样保证表自身的 RLS 条件优先于 security-barrier 视图的条件。** 架构推论：顺序即优先级；若反过来拼接，视图屏障条件可能先于策略过滤，造成策略可见范围被错误放大。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/rewrite/rewriteHandler.c` | `QueryRewrite` | 顶层重写入口，三步产出查询列表并决定命令标签 |
| `src/backend/rewrite/rewriteHandler.c` | `rewriteTargetView` | 把可自动更新视图改写为基表目标并迁移权限位 |
| `src/backend/rewrite/rewriteHandler.c` | `AcquireRewriteLocks` | 递归取关系锁、刷新 relkind、清理失效 JOIN alias |
| `src/backend/rewrite/rewriteDefine.c` | `DefineRule` | CREATE RULE 的分析、加锁与规则落库入口 |

- `src/backend/rewrite/rewriteHandler.c`：`QueryRewrite`、`RewriteQuery`、`fireRIRrules`、`ApplyRetrieveRule`、`rewriteTargetView`、`AcquireRewriteLocks`、`RewriteRuleAction`、`ApplyRule`、`view_query_is_auto_updatable`。
- `src/backend/rewrite/rewriteDefine.c`：`DefineRule`、`DefineQueryRewrite`、`DefineView`、`ViewSelectRuleSi` 相关；`src/backend/rewrite/rewriteSupport.c`：`SetRelationRuleStatus`、`RelationGetRewriteRules`。
- `src/backend/rewrite/rowsecurity.c`（如果独立存在）：`get_row_security_policies`。
- `src/include/rewrite/rewriteHandler.h`、`src/include/nodes/parsenodes.h`（`Query`、`RangeTblEntry` 的 `securityQuals`、`withCheckOptions` 字段）。

## 参考

- [PostgreSQL 文档：规则系统](https://www.postgresql.org/docs/current/rules.html) —— 规则与视图展开的用户可见机制
- [PostgreSQL 文档：CREATE RULE](https://www.postgresql.org/docs/current/sql-createrule.html) —— 规则定义语法与限制
- [PostgreSQL 源码：rewriteHandler.c](https://github.com/postgres/postgres/blob/master/src/backend/rewrite/rewriteHandler.c) —— 重写与视图展开实现

## 与主核 / AI 的关系


主核若有视图或等价抽象，本页给出的“重写期展开 + 权限位迁移 + 安全条件前插”顺序可作对照；规则系统本身不必照搬。暂无直接 AI 对应。

视图与规则统一用「重写」实现，是 PostgreSQL 一个很漂亮的抽象：不需要在执行器里为「视图」写专门路径，重写后就是普通查询。对自研内核的启发：把「逻辑对象」的展开做成查询树到查询树的转换，放在语义分析与规划之间；用 `activeRIRs` 这样的「正在展开集合」防环；RLS 这类安全条件也作为查询片段注入，并注意拼接顺序（安全相关的地方「顺序即优先级」）。同时要承认：重写阶段的返回是列表（一条规则可多动作），这要求执行路径能处理「多条查询」而不是一条。

