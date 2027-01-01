---
project: postgres
feature: row-level-security
page_type: feature
schema_version: 2
refs:
  - path: src/backend/rewrite/rowsecurity.c
    symbols: [get_row_security_policies, add_security_quals, add_with_check_options]
  - path: src/backend/utils/misc/rls.c
    symbols: [check_enable_rls]
---

# 行级安全

<figure class="wiki-viz" data-viz="postgres-k09-row-level-security" data-kind="flow-chart" data-title="行级安全 RLS"></figure>

## 一句话职责


在查询重写阶段把策略表达式转成扫描限定条件与写入检查项，使不可见或不允许写入的行在访问路径上被过滤或直接报错。

讲行级安全（RLS）的规划侧实现：RowSecurityPolicy 与 pg_policy、check_enable_rls 的三态判定、get_row_security_policies 如何按命令与角色选策略、add_security_quals 与 add_with_check_options、写入面与 ON CONFLICT/MERGE 的组合。

## 先讲个场景

对象级权限（`GRANT SELECT ON t TO alice`）只能回答「这张表整体让不让你查」；有时需求更细：用户 alice 只能看到 `tenant_id = 'A'` 的行，用户 bob 只能看到 `'B'` 的行。这就是行级安全（Row-Level Security, RLS）：`ALTER TABLE t ENABLE ROW LEVEL SECURITY` 打开开关，再用 `CREATE POLICY` 定义每条策略（针对某个命令、某些角色、一个 `USING` 表达式与一个 `WITH CHECK` 表达式）。

它的实现放在**重写阶段**（见 k03）：重写器对查询里的每个「普通表」的 `RangeTblEntry` 调 `get_row_security_policies`，先判断这张表对这个当前用户是否启用 RLS（`check_enable_rls`），若是，就把匹配的策略表达式编译成两类东西挂到查询树上 —— **读的限定** `securityQuals`（作为普通条件，扫描时按它过滤哪些行可见）与**写的检查** `WithCheckOption`（执行器在插入/更新新行时求值，不满足则报错）。执行器不需要知道「这是 RLS」：它只是按通用的表达式求值机制跑这些条件。

两个语义要点：其一，**permissive vs restrictive**。permissive 策略之间是「或」的关系（任一允许即可），restrictive 策略则是「且」（必须都满足）；如果一条 permissive 都没有（比如开了 RLS 却没写策略），会插入常量 `false` —— 隐式默认拒绝，普通用户什么都看不到。其二，**绕过者**：超级用户、带 `BYPASSRLS` 属性的角色、以及默认情况下的表所有者不受 RLS 限制；`ALTER TABLE ... FORCE ROW LEVEL SECURITY` 可以让所有者也被约束，而 `row_security` GUC 只有超级用户可以关。

## 数据结构长什么样



### `RowSecurityPolicy`：一条策略的运行时形式

系统目录 `pg_policy` 的一行对应一个策略：`polname`（名字）、`polrelid`（表）、`polcmd`（命令：`'r'`=SELECT、`'a'`=INSERT、`'w'`=UPDATE、`'d'`=DELETE、`'*'`=ALL，即 `CMD_SELECT` 等）、`polroles`（适用的角色 OID 数组，空表示 PUBLIC）、`polqual`（`pg_node_tree`：USING 表达式）、`polwithcheck`（`pg_node_tree`：WITH CHECK 表达式，或为 NULL）、`polpermissive`（是否 permissive）。在内存里，`RowSecurityPolicy` 有 `policyOid`、`polname`、`polrelid`、`polcmd`、`polpermissive`、`roles`（`List` of `Oid`）、`qual`（`Expr`）、`with_check_qual`（`Expr`）、`hassublinks`（是否含子链接，用于后续处理）。`get_row_security_policies` 用 `get_policies_for_relation` 从 `pg_policy`（或 `Relation` 的缓存 `rel->rd_rsdesc` 中的策略列表）里按「命令匹配 + 角色匹配」筛出适用的策略。

### `RTEPermissionInfo`：以谁的身份检查

`RangeTblEntry` 的权限信息在新版本被拆到 `RTEPermissionInfo`（`rteperminfos` 列表里）：`relid`、`inh`、`requiredPerms`（位图：`ACL_SELECT`、`ACL_INSERT`、`ACL_UPDATE`、`ACL_DELETE`、`ACL_TRUNCATE`、`ACL_REFERENCES`、`ACL_TRIGGER`、`ACL_MAINTAIN`）、`checkAsUser`（以哪个用户的身份检查权限，`InvalidOid` 表示当前用户）、`selectedCols`/`insertedCols`/`updatedCols`（位图集：涉及哪些列）。`get_row_security_policies` 从 `rteperminfos` 取这个 `RTEPermissionInfo`，用 `checkAsUser`（若有效）或当前用户确定 `user_id`，再把该 user 显式传给 `check_enable_rls` —— 这样「视图等以别人身份检查」的场景（`security_invoker` 视图、`security_definer` 视图）也能正确判定「对这个身份而言 RLS 是否启用」。这也是策略的 `roles` 匹配依据。

### `WithCheckOption`：写入时验收的结构

`WithCheckOption`（在 `parsenodes.h`）既是视图的 `WITH CHECK OPTION` 也是 RLS 写入检查的载体：`kind`（`WCO_RLS_INSERT_CHECK`、`WCO_RLS_UPDATE_CHECK`、`WCO_RLS_CONFLICT_CHECK`、`WCO_RLS_SELECT_CHECK`、`WCO_VIEW_CHECK`）、`relname`（表名，用于报错消息）、`polname`（策略名；permissive 合成的检查为空串）、`qual`（要满足的表达式 `Expr`）、`cascaded`（视图级联检查的标志）。执行器在 `ExecCheckWithCheckOptions`（或各修改节点里）逐个求值 `qual`：`ExecQual` 为假就 `ereport(ERROR, ...)`，eclass 与错误文本按 `kind` 区分 —— 例如 `WCO_RLS_INSERT_CHECK` 报「new row violates row-level security policy for table "t"」。视图的 `WCO_VIEW_CHECK` 报「new row violates check option for view」。这些 `WithCheckOption` 挂在 `Query.withCheckOptions`（一个 `List`），由重写器（视图展开与 RLS）共同填充。

### `root->securityQuals` 与 RTE 的 `securityQuals`

读方向的限定既有「整个查询级」的 `Query.securityQuals`，也有「某个 RTE 级」的 `RangeTblEntry.securityQuals`（一个 `List` of `Expr`，是「这个关系读取前必须满足的条件」）。RLS 的 permissive/restrictive 结果通过 `add_security_quals` 加到 RTE 的 `securityQuals` 上（`ChangeVarNodes` 修正 varno）。规划器处理 RTE 的 `securityQuals` 时，把它们与 `WHERE` 条件合并但当作「安全屏障」（`security_level`，防止泄露性函数被优化器下推到过滤之前）。`security_barrier` 视图的条件也走这同一套机制 —— 所以 RLS 与 security-barrier 视图的组合行为取决于两个条件列表的拼接顺序（见 k03）。`Query.hasRowSecurity` 表示「这个查询涉及 RLS」（哪怕只是 `RLS_NONE_ENV` 的标记），用于计划缓存失效与环境感知。

### `pg_class` 上的两个标志与 `row_security` GUC

`pg_class.relrowsecurity`（`ENABLE ROW LEVEL SECURITY`）与 `pg_class.relforcerowsecurity`（`FORCE ROW LEVEL SECURITY`）是判定 RLS 是否启用的目录字段。`check_enable_rls` 读它们（通过 `Relation` 缓存的 `rd_rel`），并结合：当前用户是否超级用户或具 `BYPASSRLS` 属性（`has_bypassrls_privilege`）、当前用户是否表的属主（`relowner`）、是否在 `InNoForceRLSOperation`（例如引用完整性检查内部）、以及 `row_security` GUC（`ROW_SECURITY_OFF` 时非绕过用户对受 RLS 影响的查询报错）。这些输入决定返回哪一态。

### `RowSecurityDesc`：关系上的策略缓存

`RelationData`（关系的运行时描述）里有一个 `rd_rsdesc`（`RowSecurityDesc *`）：它保存这个关系的策略列表（`policies`）、是否启用 RLS 与是否 FORCE 的标志、以及 `rls_read_policy`/`rls_write_policy` 之类的去重缓存。`RelationBuildRowSecurity` 在第一次需要时从 `pg_policy` 读入并构造它；目录变化（`pg_policy` 插入/删除/更新）会通过缓存失效消息使关系的这个缓存失效、下次重建。`get_policies_for_relation` 优先从 `rel->rd_rsdesc` 拿策略，而不是每次都去扫 `pg_policy` —— 策略是相对静态的目录数据，缓存收益很大。需要注意的是 `RowSecurityDesc` 里存的是「以该表为 varno 1」的表达式节点；使用它们的查询必须 `copyObject`，不能直接改。

## 机制是什么


行级安全把策略保存为 `RowSecurityPolicy`（含命令类型、适用角色数组、USING 与 WITH CHECK 表达式以及 `hassublinks` 标记），在重写期为每个可访问的关系决定“读哪些行可见”与“写哪些行可以落盘”。判定是否启用由 `check_enable_rls` 完成，它读取 `pg_class.relrowsecurity`/`relforcerowsecurity`，并考虑 BYPASSRLS、表所有者与 `row_security` GUC。

本机制只负责“生成本查询的策略限定”，不负责策略的存取控制（CREATE/ALTER POLICY 的权限与 catalog 写入）、不负责执行期的行过滤本身，也不负责用户对表的对象级 ACL 判定。限定最终以普通表达式和 `WithCheckOption` 的形式挂到查询树上，因此实际过滤由扫描与修改节点使用通用表达式机制执行。与普通视图的 `WITH CHECK OPTION` 复用同一套 `WithCheckOption` 结构，但 RLS 产生的检查带独立 kind，便于执行期区分。

RLS 的实现核心是一句「**在重写期把策略变成查询树上的普通条件**」：对查询里的每个普通表 RTE，`get_row_security_policies` 先 `check_enable_rls` 判断是否对这个用户启用 RLS（三态：`RLS_NONE`、`RLS_NONE_ENV`、`RLS_ENABLED`）。启用时，它按「命令类型 × 角色」从 `pg_policy` 里筛出适用策略：`permissive` 策略用 OR 合成一条表达式，`restrictive` 策略各自单独一条（自然 AND），无 permissive 时插入常量 `false`（默认拒绝）。读方向的定额放进 RTE 的 `securityQuals`；写方向的验收做成 `WithCheckOption`（`WCO_RLS_INSERT_CHECK`、`WCO_RLS_UPDATE_CHECK`、`WCO_RLS_CONFLICT_CHECK` 等）。策略里的表达式都是「以该表为 `varno = 1`」保存的，挂到外层查询时用 `ChangeVarNodes` 改成该表在 `rtable` 里的实际下标；并且全程用 `copyObject`，避免把目录里共享的表达式节点直接挂到查询树上而被后续改写修改。

## 怎么实现的


1. `get_row_security_policies` 只处理 `RTE_RELATION` 且 `relkind` 为普通表或分区表；其他 relkind 直接返回空。它从 `rteperminfos` 取 `RTEPermissionInfo`，按 `checkAsUser` 或当前用户确定 `user_id`，然后把该 user 显式传给 `check_enable_rls`，使视图等“以别人身份检查”的场景也能正确判定。
2. `check_enable_rls` 三级返回：`RLS_NONE` 表示不启用（内置关系或没有 RLS 标记）；`RLS_NONE_ENV` 表示当前不应用、但结论依赖环境（BYPASSRLS 用户、或未 FORCE 的表所有者）；`RLS_ENABLED` 表示必须应用。所有者分支仅在 `relforcerowsecurity` 为真且不处于 `InNoForceRLSOperation` 时才升级为启用，注释说明这是为了让引用完整性检查在 FORCE 场景下仍能通过。
3. `get_row_security_policies` 对 `RLS_NONE_ENV` 只置 `hasRowSecurity = true` 而不加任何限定。这种“标记但不过滤”的形态配合计划缓存，使环境（GUC 或当前角色）变化时可以强制重新规划，避免把旧环境下的判定结果长期复用。
4. 命令类型由 `rt_index == root->resultRelation` 决定：目标关系用查询的命令类型，其它关系一律按 `CMD_SELECT`。于是 `UPDATE t1 ... FROM t2` 中 t1 得到 UPDATE 策略、t2 得到 SELECT 策略。对于 `SELECT ... FOR UPDATE/SHARE`（权限位含 `ACL_UPDATE`），先加 UPDATE 的 USING 限定，再叠加 SELECT 的，源码注释说明顺序是“更高特权的策略优先”。
5. `add_security_quals` 把同类的 permissive 策略表达式用 OR 合成一条，restrictive 策略则各自单独加入（天然 AND）。两类都用 `ChangeVarNodes` 把内层 varno 1 改写为当前 `rt_index`。若一条 permissive 都没有，则插入常量 false，形成隐式默认拒绝。
6. `add_with_check_options` 结构相同，但产物是 `WithCheckOption`：permissive 合成一条且 `polname` 置空（失败时含义是“没有任何策略允许”，而非违反某条具体策略），restrictive 每条各生成一个并保留策略名以便报错定位。宏 `QUAL_FOR_WCO` 决定取 WITH CHECK 表达式，或在该策略未定义时回退用 USING；`force_using` 为真时一律用 USING。
7. 写入面的组合比较复杂：INSERT/UPDATE 先为自身命令类型加检查；若还需要 SELECT 权限（如带 RETURNING），再把 ALL/SELECT 策略以“写入检查项”而非扫描限定的形式加入，注释说明这样做是为了让违规时报错而不是静默丢弃行。`INSERT ... ON CONFLICT DO UPDATE/DO SELECT` 额外产生 `WCO_RLS_CONFLICT_CHECK` 来校验冲突行，DO UPDATE 再为实际执行的 UPDATE 加 `WCO_RLS_UPDATE_CHECK`；MERGE 则预先取 UPDATE/DELETE/INSERT 策略，待执行期按最终动作决定用哪一套。
8. `hasSubLinks` 在收集过程中被逐条 OR 进来，只要任一策略表达式含子链接就置真，供上层决定是否需要额外处理。全程对策略表达式使用 `copyObject`，避免把 catalog 中的共享表达式节点直接挂到查询树上而被后续改写修改。

几个要点：**三态与计划缓存**。`check_enable_rls` 对「当前用户能绕过（BYPASSRLS 或未 FORCE 的所有者）」返回 `RLS_NONE_ENV` 而不是 `RLS_NONE`；`get_row_security_policies` 对此只置 `root->hasRowSecurity = true` 而不加任何限定。这样查询计划一旦被缓存，`hasRowSecurity` 会让规划器在其依赖的环境值变化时重新计划（`plan_cache_mode` 与 `query_requires_rewrite` 相关），避免把「当前角色绕过」的结论固化。**命令类型**：`rt_index == root->resultRelation` 用查询的命令类型，其余 RTE 按 `CMD_SELECT`；`SELECT ... FOR UPDATE/SHARE` 因权限位含 `ACL_UPDATE`，先加 UPDATE 的 USING 再叠加 SELECT 的。**策略表达式复制**：`get_policies_for_relation` 返回的策略列表里 `qual`/`with_check_qual` 来自目录缓存（`rel->rd_rsdesc`）；`add_security_quals`/`add_with_check_options` 用 `copyObject` 复制表达式再 `ChangeVarNodes`。**表达式里的子链接**：策略表达式可含子查询（如 `EXISTS (SELECT 1 FROM ...)`），`hassublinks` 标志让重写器知道需要递归处理这些子查询的 RLS（同样给它们的 RTE 加限定）并正确取锁。**`WithCheckOption` 的 `kind`**：`WCO_RLS_INSERT_CHECK`、`WCO_RLS_UPDATE_CHECK`、`WCO_RLS_CONFLICT_CHECK`、`WCO_RLS_SELECT_CHECK`（用于 RETURNING 等需要 SELECT 权限的检查）以及视图的 `WCO_VIEW_CHECK`；`polname` 对 permissive 合成项为空、对 restrictive 保留策略名，便于报错定位。**`QUAL_FOR_WCO` 宏**：取策略的 WITH CHECK；若其未定义则回退为 USING（`force_using` 为真时一律用 USING）。

## 一次操作里数据怎么变



再看一个写入的组合：`INSERT INTO t VALUES (1) ON CONFLICT (id) DO UPDATE SET x = 1 RETURNING *`，表 `t` 有 RLS，策略是「FOR ALL TO PUBLIC USING (owner = current_user)」（一条 permissive，`WITH CHECK` 未定义，所以回退到 USING）。

重写期 `get_row_security_policies` 对 `t`（`resultRelation`，命令为 `CMD_INSERT`）做：`check_enable_rls` 得 `RLS_ENABLED`。它先为 INSERT 自身命令取 `INSERT`/`ALL` 策略，生成 `WCO_RLS_INSERT_CHECK`（qual = `owner = current_user`，permissive 合成一条，`polname` 为空）。因为这条语句带 `RETURNING`，还需要 SELECT 权限 —— 于是把 SELECT/ALL 策略也以「写入检查项」的形式加入（一个 `WCO_RLS_SELECT_CHECK` 或类似 kind），源码注释说明了为何作为检查项而不是扫描限定：要的是违规时报错，而不是静默过滤掉行。因为有 `ON CONFLICT DO UPDATE`，还额外生成 `WCO_RLS_CONFLICT_CHECK`（校验要更新的冲突行）与 `WCO_RLS_UPDATE_CHECK`（校验实际的 UPDATE 动作）。

执行阶段（`ExecInsert` → `ExecUpdate`）：`INSERT` 的新行先过 `WCO_RLS_INSERT_CHECK`（若 `owner != current_user` 则报错 "new row violates row-level security policy for table t"）；命中冲突行后，`ON CONFLICT` 分支用 `WCO_RLS_CONFLICT_CHECK` 校验那个已存在的行是否允许被更新，再用 `WCO_RLS_UPDATE_CHECK` 校验更新后的新行；`RETURNING` 要输出的行同样受 SELECT 检查约束。所有条件都是普通的表达式，执行器用 `ExecQual`/`ExecCheckWithCheckOptions` 求值。

### 读到「不属于自己」的行

用户 bob 执行 `SELECT * FROM t WHERE id = 5`，`t` 的 RLS 策略允许 `owner = current_user` 的行。重写后查询的 `t` RTE 带上 `securityQuals = [owner = 'bob']`。规划器把 `id = 5` 与 `owner = 'bob'` 一起作为扫描条件。若 `id = 5` 那行的 `owner` 是 `'alice'`，它不满足 `owner = 'bob'`，因此扫描不返回它 —— 对 bob 来说「这行不存在」：查询返回 0 行，**不报错**。这一点与「写」不同：读时不可见的行只是被过滤掉。

### 通过 `security_invoker` 视图访问

一个视图 `v` 由 `alice` 创建并属于她，`security_invoker = on`（以查询者身份检查底层表权限与 RLS）。`bob` 查 `v`：视图展开（k03）后是对 `t` 的引用，此时 `t` 的 `RTEPermissionInfo.checkAsUser` 被设为「bob 的 OID」（或 InvalidOid 表示当前用户 bob）。`get_row_security_policies` 因此用 `user_id = bob` 调 `check_enable_rls`，用 bob 的角色去匹配策略的 `roles`，并用 bob 的身份判断「是否是所有者」。若视图是 `security_definer`（默认、属主 alice 的权限），则 `checkAsUser = alice`，RLS 也按 alice 判定：alice 是 `t` 的所有者、默认绕过 RLS —— 于是 bob 通过这个视图能看到 `t` 的全部行，除非 `t` 设了 `FORCE ROW LEVEL SECURITY`。这正是「视图所有者能否绕过 RLS」这一常见安全考量的机制根源；源码注释也说明 `get_row_security_policies` 用 `checkAsUser` 显式传 user 就是为了让这种场景判定正确。

### `row_security = off` 的表现

`row_security` GUC 的默认是 `on`。如果某个普通（非超级、无 BYPASSRLS）用户在会话里 `SET row_security = off`，然后执行一条会被 RLS 过滤的查询，`check_enable_rls`（或调用它的重写器）会报错：`query would be affected by row-level security policy for table 某表`（提示要么打开 `row_security`，要么由超级用户来执行）。原因是 `row_security = off` 的语义不是「忽略 RLS」，而是「不要悄悄过滤行 —— 如果我可能看不到全部数据就报错」。只有超级用户或 `BYPASSRLS` 角色能把 `row_security = off` 真正当作「绕过」（此时 `check_enable_rls` 返回 `RLS_NONE_ENV`，并不报错）。这体现在数据上：普通用户的查询在规划/重写阶段就抛出 `ERROR`（长跳到错误处理器，事务中止），而超级用户的查询只是不打上 RLS 限定。

## 边界与常见误解

- **误解：表所有者不受 RLS 影响（永远）。** 默认如此，但 `ALTER TABLE ... FORCE ROW LEVEL SECURITY` 之后所有者也要受策略约束（`InNoForceRLSOperation` 期间例外，例如引用完整性检查）。
- **误解：超级用户受 RLS 限制。** 不受。超级用户与带 `BYPASSRLS` 属性的角色绕过 RLS（`check_enable_rls` 对它们返回 `RLS_NONE_ENV`，只标记而不加限定）。
- **误解：开了 RLS 但没写策略 = 什么都能看。** 正好相反：没有 permissive 策略会插入常量 `false`，普通用户什么都看不到、也写不进。
- **误解：RLS 是执行器里的专门分支。** 不是。它把条件变成普通的表达式与 `WithCheckOption` 挂在查询树上，执行器用通用的表达式求值机制处理；只是 `WithCheckOption` 的 `kind` 用 `WCO_RLS_*` 来区分。
- **误解：RLS 与对象级权限是同一层。** 不是。对象级 ACL（`GRANT`/`REVOKE` 后的权限检查）是另一套机制；RLS 在它之上按行过滤。
- **误解：RLS 只适用于 SELECT。** 不。`INSERT`/`UPDATE`/`DELETE` 都有对应策略与检查，还有 `ON CONFLICT`、`MERGE`、`RETURNING` 等组合。
- **误解：`row_security = off` 只是「不启用 RLS」。** 对非绕过用户，遇到会被 RLS 影响的查询时它会直接报错，只有超级用户/BYPASSRLS 可以把它关掉。
- **边界**：本页讲「如何为当前查询生成策略限定」。策略的定义与权限（`CREATE`/`ALTER`/`DROP POLICY` 的权限与目录写入）、执行期的行过滤、对象级 ACL 判定都在别的页面。

## 关键取舍

- 源码事实：`RLS_NONE_ENV` 被当作“标记可能有 RLS 但不加限定”的第三态，`get_row_security_policies` 仅置 `hasRowSecurity` 就返回。放弃“当前不适用就当作完全没有 RLS”使后续环境变化能被感知并触发重新规划；代价是这类查询多背一个“必须重规划”的标记，且 `hasRowSecurity` 为真并不代表本查询真的加了任何过滤。
- 源码事实：写入路径把 ALL/SELECT 策略作为写入检查项加入，并在 `get_row_security_policies` 的注释中写明是为了“避免静默丢弃要插入的行”。放弃把这些限定当作扫描条件过滤掉，换取违规时给出明确错误；代价是同一策略在 SELECT 与 INSERT ... RETURNING 场景下的产物类型不同，阅读时需按 `WCOKind` 分辨。
- 源码事实：`add_with_check_options` 给 permissive 合成的检查项故意不填策略名，restrictive 则各自保留名字。放弃统一报出具体策略名换取语义准确——permissive 全部失败意味着“没有任何策略授权”，把它归咎于某一条策略会误导运维；代价是错误信息在两种策略下的详细程度不对等。
- 源码事实：`add_security_quals` 在没有 permissive 策略时插入常量 false，而不是直接报错或跳过。放弃“无策略即无限制”的直觉默认，换取默认拒绝的安全姿态；代价是所有策略都被删除或角色不匹配的表在查询时表现为“返回零行”，需要使用者自己意识到这是 RLS 生效而非数据为空。
- 架构推论：MERGE 的策略预取与执行期选择把“用哪套策略”推迟到动作确定之后。若在重写期强行二选一，会在同一语句中同时执行 UPDATE 与 INSERT 时用错策略；当前形态避免了这一点，但代价是查询树上挂载了多套检查项，执行期必须按动作挑选。源码只说明了这一组织方式，未对代价作显式讨论。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/rewrite/rowsecurity.c` | `get_row_security_policies` | 判定 RLS 状态、按命令类型收集策略并产出扫描限定与写入检查项 |
| `src/backend/rewrite/rowsecurity.c` | `add_security_quals` | 把 permissive 策略用 OR 合成、restrictive 逐条加入，并处理默认拒绝 |
| `src/backend/rewrite/rowsecurity.c` | `add_with_check_options` | 生成写入检查项，按策略是否有 WITH CHECK 表达式决定回退到 USING |
| `src/backend/utils/misc/rls.c` | `check_enable_rls` | 依据 relrowsecurity/relforcerowsecurity、BYPASSRLS 与所有者身份返回三态判定 |

- `src/backend/rewrite/rowsecurity.c`：`get_row_security_policies`、`add_security_quals`、`add_with_check_options`、`get_policies_for_relation`、`check_role_for_policy`、`GetRowSecurityPolicies` 相关。
- `src/backend/utils/misc/rls.c`：`check_enable_rls`（返回 `RLS_NONE`/`RLS_NONE_ENV`/`RLS_ENABLED`）、`InNoForceRLSOperation`。
- `src/backend/commands/policy.c`：`CreatePolicy`、`AlterPolicy`、`DropPolicy`、`policy_role_ok`（策略定义与权限，不在本页）。
- `src/include/utils/rel.h`、`src/include/rewrite/rowsecurity.h`：`RowSecurityPolicy`、`WCOKind` 等定义；`src/backend/executor/execMain.c`：`ExecCheckWithCheckOptions`（执行期验收，不在本页展开）。

## 参考

- [PostgreSQL 文档：行级安全策略](https://www.postgresql.org/docs/current/ddl-rowsecurity.html) —— 支撑策略、permissive/restrictive 组合与默认拒绝语义。
- [PostgreSQL 文档：CREATE POLICY](https://www.postgresql.org/docs/current/sql-createpolicy.html) —— 支撑 USING 与 WITH CHECK 的表达式含义及适用命令类型。
- [PostgreSQL 文档：行级安全与 FORCE ROW LEVEL SECURITY](https://www.postgresql.org/docs/current/sql-altertable.html) —— 支撑表所有者与 FORCE 选项对 RLS 生效范围的影响。
- [PostgreSQL 官方源码：RLS 重写](https://github.com/postgres/postgres/blob/master/src/backend/rewrite/rowsecurity.c) —— 支撑策略收集、限定合成与写入检查项细节。
- [PostgreSQL 官方源码：RLS 启用判定](https://github.com/postgres/postgres/blob/master/src/backend/utils/misc/rls.c) —— 支撑三态返回与环境相关判定。

## 与主核 / AI 的关系


暂无直接对应。主核若实现行级策略，可借鉴“permissive 取并、restrictive 取交、缺省拒绝”“读限定与写检查项分开产出”“环境相关判定要留可重规划标记”这三条；策略目录、身份切换与错误上抛需由主核自身的权限模型承接。

RLS 的实现方式是「把安全策略编译成普通查询条件」—— 这让执行器几乎不需要为它改代码（只是多了对 `WithCheckOption` 的求值），而策略的语义完全集中在重写期。对自研内核的启发：其一，默认拒绝（无 permissive 即 `false`）与「permissive 或、restrictive 且」的组合规则简单而强大；其二，用 `RLS_NONE_ENV` 这种「当前不适用但依赖环境」的第三态来配合计划缓存，是一个很细但很重要的设计；其三，写方向的违规要「报错」而不是「静默过滤」，因为静默丢弃会让用户误以为写成功了 —— 这是安全与可用性的取舍。对 AI/应用侧，多租户表用 RLS 可以把隔离逻辑放在数据库里，但要注意所有者/超级用户的绕过、以及 `RETURNING` 等组合场景的检查。

