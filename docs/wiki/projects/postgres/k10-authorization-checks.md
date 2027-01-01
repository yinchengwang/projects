---
project: postgres
feature: authorization-checks
page_type: feature
schema_version: 2
refs:
  - path: src/backend/catalog/aclchk.c
    symbols: [object_aclcheck_ext, aclcheck_error]
  - path: src/backend/utils/adt/acl.c
    symbols: [aclmask, has_privs_of_role]
---

# 权限检查

<figure class="wiki-viz" data-viz="postgres-k10-authorization-checks" data-kind="flow-chart" data-title="权限检查"></figure>

## 一句话职责


在访问某个对象前，用 ACL 位掩码判定当前角色是否持有所需特权，并把失败翻译成统一的权限错误上报。

讲 PostgreSQL 的权限判定：AclItem 与 AclMode、aclmask 的两遍扫描（直授/PUBLIC 与角色继承）、has_privs_of_role 与 SET ROLE 的区别、object_aclcheck_ext 的统一入口、aclcheck_error 的错误翻译、ExecCheckPermissions 的表级与列级检查。

## 先讲个场景

`GRANT SELECT ON t TO alice` 之后，alice 查这张表就能通过；`REVOKE` 之后又不能了。这背后的机制分两层：**写入**（`GRANT`/`REVOKE` 修改目录里的 ACL 数组）与**判定**（查询执行前读取 ACL、算出「这个角色是否持有需要的特权位」）。这一页讲的是后者 —— `object_aclcheck_ext`/`aclmask` 这条判定路径。

它的输入是「对象类别、对象 OID、角色、所需特权位」；它从目录里读出对应对象的 ACL（`pg_class.relacl`、`pg_proc.proacl`、`pg_namespace.nspacl` 等），在内存里算出一个「实际持有的特权位」的结果，再与请求的掩码比对。判定要处理几种「不只是直接授予」的情形：授予给 `PUBLIC`（任何人都算）、授予给某个角色而这个角色从父角色继承（`has_privs_of_role` 展开成员关系）、以及所有者隐式拥有的 grant option。为此 `aclmask` 做了两遍扫描：第一遍只看直接授予与 `PUBLIC`（便宜），第二遍才对还没满足的位做可能昂贵的角色继承判断。

判定返回之后，`aclcheck_error` 把失败翻译成用户看得到的错误（`permission denied for table t`、`must be owner of ...`）。这一层与行级安全（k09）是两套独立的判定：ACL 回答「能不能读这张表/这个列」，RLS 回答「能读哪些行」。

## 数据结构长什么样


### `AclItem` 与 `AclMode`

`Acl` 是一个 `AclItem` 的数组（`AclItem` 在 `acl.h` 里定义）：`ai_grantee`（被授予者的 OID，0 表示 `PUBLIC`）、`ai_grantor`（授予者的 OID）、`ai_privs`（一个 `AclMode`，位掩码）。`AclMode` 的位：`ACL_SELECT`、`ACL_INSERT`、`ACL_UPDATE`、`ACL_DELETE`、`ACL_TRUNCATE`、`ACL_REFERENCES`、`ACL_TRIGGER`、`ACL_EXECUTE`、`ACL_CREATE`、`ACL_CONNECT`、`ACL_TEMPORARY`、`ACL_MAINTAIN`、`ACL_USAGE`、`ACL_SET`、`ACL_ALTER_SYSTEM` 等（不同对象类别支持不同的子集）。另有「授予选项」位：每个特权位 `x` 都有一个同名对应位 `ACL_GRANT_OPTION_FOR(x)`（即把位左移一位），`ACL_ALL_RIGHTS_SELECT` 之类是集合的别名。`ACLMASK_ALL`/`ACLMASK_ANY` 是两个判定模式（要求全部位、或任一位）。ACL 存在各目录的 `*acl` 列（`relacl`、`proacl`、`nspacl`、`datacl`、`typacl`、`attacl`、`tblspcacl`、`fdwacl`、`srvacl`、`lrgacl`、`publsn` 等）里，类型是 `aclitem[]`（在 SQL 里可见为 `relacl::text[]`）。列级 ACL 在 `pg_attribute.attacl`。

### `AclItem` 与默认 ACL

当某个对象的 ACL 列是 `NULL`，表示「没有被 GRANT/REVOKE 显式改写过」，此时其有效 ACL 按默认推导：所有者对自己的对象拥有全部特权（以及 grant option），`PUBLIC` 可能拥有某些默认特权（例如函数默认对 PUBLIC 有 `EXECUTE`，类型与语言为 `USAGE`，数据库为 `CONNECT`/`TEMPORARY`），其余按 `ALTER DEFAULT PRIVILEGES` 设置的默认权限（`pg_default_acl`）。`aclmask`/`object_aclmask_ext` 里的 `acldefault`（或 `get_default_acl` 相关）负责这一展开：它把「NULL 的 ACL」与「所有者/默认权限」合成为一份可比较的 `Acl *`。这就是为什么「没写 GRANT」也常常能 `EXECUTE` 一个函数 —— 因为默认 ACL 给了 `PUBLIC`。

### `RTEPermissionInfo`：查询要检查什么

权限检查在查询执行前的入口是 `ExecCheckPermissions`，它遍历 `Query.rteperminfos`（`RTEPermissionInfo` 的列表，与 `rtable` 中的 RTE 按 `perminfoindex` 对应）。每个 `RTEPermissionInfo` 有：`relid`（关系）、`inh`（是否含子表）、`requiredPerms`（位掩码：这条查询需要哪些权限）、`checkAsUser`（以谁的身份检查，`InvalidOid` 表示当前用户）、`selectedCols`/`insertedCols`/`updatedCols`（位图集：涉及哪些列 —— 用于列级 ACL 检查）。`ExecCheckOneRelPerms` 对每个 `RTEPermissionInfo` 先检查表级（`requiredPerms` 非空时调 `object_aclcheck_ext`），再对涉及的每一列检查其 `attacl`（若有列级 ACL）。

### `AclItem` 的位布局与 `aclitem` 文本

`AclItem` 在内存里是定长结构（`AclItem` 定义在 `acl.h`）：`ai_grantee`（`Oid`）、`ai_grantor`（`Oid`）、`ai_privs`（`AclMode`）。在 SQL 里它以 `aclitem` 文本显示，例如 `alice=r/postgres` 表示「alice 拥有 SELECT，由 postgres 授予」；字母与特权的对应：`r`=SELECT、`a`=INSERT、`w`=UPDATE、`d`=DELETE、`D`=TRUNCATE、`x`=REFERENCES、`t`=TRIGGER、`X`=EXECUTE、`c`=CREATE、`C`=CONNECT、`T`=TEMPORARY、`U`=USAGE（不同对象类型用其中一部分）；字母后带 `*` 表示带授予选项。`pg_class.relacl` 的每一行是一个 `aclitem[]`，一个条目就是「某个被授予者在某授予者下持有的一组特权」。`grantee` 的 OID 为 0 表示 `PUBLIC`。

### `AclMode` 的「授予选项位」技巧

`AclMode` 里「是否带 grant option」不是另开一个数组，而是占每一位的相邻位：每个特权位 `x` 的 grant option 是 `ACL_GRANT_OPTION_FOR(x)`，即 `(x << 1)` 之类的位移。因此 `ai_privs` 一个整数里同时编码了「持有哪个特权」与「能否再授予」。`aclmaskext` 里判断「有授予选项」就是 `result & ACL_GRANT_OPTION_FOR(mask)`，而 `aclmask` 只保留普通位（不带 grant option）作为「是否持有该特权」的结果。这也是为什么 `ACLMASK_ANY`/`ACLMASK_ALL` 只需比较 `result & mask`。另外 `ACL_ALL_RIGHTS_*` 是按对象类别预定义的「全部特权位」集合（`ACL_ALL_RIGHTS_RELATION`、`ACL_ALL_RIGHTS_FUNCTION` 等）和 `ACL_ALL_RIGHTS_STR`（文本形式的 `"arwdDxtXUCTcsA"` 之类，用于解析显示的字符串）。

### `Acl` 在目录里的存储与默认 ACL

ACL 存放为 `aclitem[]` 类型，落在各自的 `*acl` 列：`pg_class.relacl`、`pg_proc.proacl`、`pg_namespace.nspacl`、`pg_database.datacl`、`pg_type.typacl`、`pg_attribute.attacl`（列级）、`pg_tablespace.spcacl`、`pg_foreign_data_wrapper.fdwacl`、`pg_foreign_server.srvacl`、`pg_largeobject_metadata.lomacl`、`pg_language.lanacl`、`pg_parameter_acl.paracl`（参数）。`NULL` 表示「没有被显式 GRANT/REVOKE 过」，此时用 `acldefault(objtype, ownerId)` 算出的默认 ACL：所有者总是拥有全部特权；`PUBLIC` 的默认由对象类型决定（函数与类型/语言对 `PUBLIC` 有默认的 `EXECUTE`/`USAGE`，数据库有 `CONNECT`/`TEMPORARY`，其余默认为空）。`pg_default_acl` 里还可以为「某角色在某模式中创建的对象」设定 `ALTER DEFAULT PRIVILEGES` 的默认权限，它们在该对象创建时被写成该对象的 ACL（而不是运行时计算）。

## 机制是什么



权限检查是对象访问的前置判定：调用者给出对象类别、对象 OID、角色与所需特权位，机制读取该对象的 `Acl` 数组，逐条累加匹配的授予位，据此返回“允许”或“无权限”。它把“谁能授予什么”与“是否被授予”分开：前者是 GRANT/REVOKE 主流程维护 ACL 内容，后者是本机制读取 ACL 并作出判定。

本机制不负责 ACL 的写入与合法性校验（那是 GRANT/REVOKE 与 ALTER DEFAULT PRIVILEGES 的职责）、不负责默认权限的构造、不负责对象是否存在这类前置错误，也不负责 `BYPASSRLS`、superuser 之外的行级策略判定。与行级安全的分界是：这里判定“能不能访问这张表/这个列”，RLS 判定“能看到表里哪些行”。两者在同一个查询中会各自独立生效。

另一条边界是角色关系：`has_privs_of_role` 只回答“当前角色是否拥有目标角色的特权”，并不回答“能否 SET ROLE 到目标角色”——后者由 `member_can_set_role` 按 set_option 链单独判定。把两者混用会把“可继承的特权”和“可切换的身份”混为一谈。

权限检查回答的是「给定对象、角色与所需特权位，这个角色是否持有它」。实现上分三层：**数值层** `aclmask(acl, ownerId, roleid, mask, how)` 在内存里的 ACL 数组上累加实际持有的位（直接授予 + 授予给 `PUBLIC` + 经可继承成员关系授予）；**对象层** `object_aclmask_ext`/`object_aclcheck_ext` 按对象类别找到 ACL 的存储位置（读哪个目录的哪个 `*acl` 列）、读取所有者 OID、处理 NULL ACL（默认 ACL）、可选地区分「对象不存在」（`is_missing`），并用 `ACLMASK_ANY` 把结果折算为 `ACLCHECK_OK`/`ACLCHECK_NO_PRIV`；**调用层** `ExecCheckPermissions`/`ObjectCreationMightCreateAcl` 等把检查放到该放的地方（查询执行前对 `RTEPermissionInfo` 检查表级与列级，DDL 里检查属主）。角色一侧，`has_privs_of_role` 回答「是否拥有目标角色的特权」：`member == role` 或 superuser 直接为真，否则用 `roles_is_member_of(member, ROLERECURSE_PRIVS, ...)` 展开可继承的多级成员关系。

这套机制的判定对象是「特权位」而不是「角色关系」。`aclmask` 拿到一份「已展开的」ACL（`object_aclmask_ext` 已经把 NULL ACL 用 `acldefault` 展开、把 `aclitem[]` 解析成 `AclItem` 数组）、所有者 OID、角色 OID 和请求的掩码，算出该角色「实际持有的位」。它要考虑的来源只有四种：**直接授予**（`ai_grantee == roleid`）、**授予给 PUBLIC**（`ai_grantee == 0`）、**经可继承角色成员关系间接持有**（`has_privs_of_role(roleid, ai_grantee)`）、以及**所有者隐式持有**（针对 grant option 位）。`how` 参数决定「满足多少算通过」：`ACLMASK_ALL`（掩码中所有位都要有）还是 `ACLMASK_ANY`（任一位有即可）—— `object_aclcheck_ext` 用的是 `ACLMASK_ANY`，因为它的调用约定是「传进来的 `requiredPerms` 表示这些权限里的任意一个即可」（例如 `SELECT` 或 `UPDATE FOR` 之类组合）。如果调用方要「同时需要多个特权」，就得自己逐位调用或传 `ACLMASK_ALL`。

## 怎么实现的



1. `aclmask` 是判定的核心。它先做两项快速返回：`mask == 0` 直接返回 0；当请求的特权位包含授予选项位且 `has_privs_of_role(roleid, ownerId)` 成立时，所有者隐式获得全部 grant option 位。
2. 第一遍扫描 ACL，只看直接授予给 `roleid` 或 `PUBLIC` 的条目，把这些条目的 `ai_privs` 与 `mask` 相与后累加。每累加一次就按 `how` 判断是否可提前结束：`ACLMASK_ALL` 要求结果等于掩码，`ACLMASK_ANY` 只要求非零。这个提前返回使常见“任一权限即可”的判定不必扫完整个数组。
3. 第一遍结束后计算 `remaining = mask & ~result`，第二遍只看未命中的部分。这一遍要跳过第一遍已处理的条目，并且在执行代价较高的 `has_privs_of_role(roleid, aidata->ai_grantee)` 之前，先检查该条目是否真的含 `remaining` 中的位；源码注释说明这是为了把昂贵的间接成员关系测试推迟到确有需要时。
4. `has_privs_of_role` 本身也有快速路径：`member == role` 直接为真；`superuser_arg(member)` 为真直接为真；其余情况通过 `roles_is_member_of(member, ROLERECURSE_PRIVS, ...)` 展开多级成员关系，再判断目标角色是否在结果列表中。源码注释明确它不沿非继承的授权递归，只有可继承的授予才自动带来特权。
5. `object_aclcheck_ext` 是对象级检查的统一入口：它调用 `object_aclmask_ext` 取回实际持有的位，用 `ACLMASK_ANY` 语义判定，非零即 `ACLCHECK_OK`，否则 `ACLCHECK_NO_PRIV`。带 `is_missing` 参数的版本把“对象不存在”与“无权限”区分开：对象缺失时置 `*is_missing = true` 并返回无权限，而不是抛错。
6. 对象类别到 ACL 存储位置的映射、所有者 OID 的读取以及 `is_missing` 的语义都在 `object_aclmask_ext` 内部完成，因此 `object_aclcheck_ext` 自身保持极薄——它只负责把“持有的位”折算成二值结果。这种分工使各类对象的调用方不必各自实现结果折算。
7. `aclcheck_error` 把失败结果翻译成用户可见错误：`ACLCHECK_OK` 直接返回（便于调用方在统一位置调用而不必先判断）；`ACLCHECK_NO_PRIV` 按 `objtype` 选 “permission denied for <类别> %s” 模板；`ACLCHECK_NOT_OWNER` 选 “must be owner of <类别> %s”。两类都按对象类别穷举 switch，并对尚未使用的类别显式 `elog(ERROR)` 而不是给一个含糊消息。
8. 消息模板用 `gettext_noop` 标记以便翻译抽取，最终以 `ERRCODE_INSUFFICIENT_PRIVILEGE` 抛出。函数注释说明形参 `objectname` 不加双引号，因为很多调用方传入的字符串本身已带引号，避免出现双重引号。

要点：**`aclmask` 的两遍**：第一遍只找 `ai_grantee == roleid` 或 `ai_grantee == ACL_ID_PUBLIC (0)` 的条目，累加 `ai_privs & mask`；每累加一次按 `how`（`ACLMASK_ALL` 要求 `(result & mask) == mask`，`ACLMASK_ANY` 只要非零）决定是否提前返回。第一遍结束若未满足，计算 `remaining = mask & ~result`，第二遍遍历未在上一遍处理的条目：先看 `(aidata->ai_privs & remaining)` 是否非零（跳过不含所需位的），再调 `has_privs_of_role(roleid, aidata->ai_grantee)` 判断是否通过角色成员关系间接持有 —— 注释说明这一「先便宜后昂贵」的排序。**所有者与 grant option**：`aclmask` 若 `(mask & ACL_GRANT_OPTION_FOR(ACL_ALL_RIGHTS)) != 0` 且 `has_privs_of_role(roleid, ownerId)`，则把 `ACL_GRANT_OPTION_FOR(ACL_ALL_RIGHTS)` 并入结果（属主对自己的对象拥有全部特权与授予选项）。**has_privs_of_role 的边界**：它沿 `ROLERECURSE_PRIVS` 只走可继承的成员关系（`pg_auth_members.inherit_option`），不走非继承的授予；`member_can_set_role` 则沿 `set_option` 链（`ROLERECURSE_SETROLE`）判断能否切换为某角色。**`object_aclcheck_ext` 的 `is_missing`**：`object_aclmask_ext` 在找不到对象（如 `get_catalog_object_by_oid` 返回 NULL）时把 `*is_missing = true` 并返回 0（不报错），于是调用方可以决定「报无权限」还是「报对象不存在」。**`aclcheck_error` 的模板**：按 `objtype` 从一张表（如 `ACL_OBJECT_RELATION` 对应 `permission denied for table %s`/`must be owner of table %s`）里选消息，未列出的类别用 `elog(ERROR)` 兜底；错误码 `ERRCODE_INSUFFICIENT_PRIVILEGE`。**`pg_class_aclcheck` 等旧式函数**：一类对象的快捷封装，内部调 `object_aclcheck`。**SQL 层的 `has_table_privilege` 等**：`pg_class_aclcheck` 的 thin wrapper，用于在查询里查看权限。

再补一些实现细节。**`roles_is_member_of` 的结果**：它返回 `List *`（OID 列表）或按调用方式用 `Oid` 数组；`has_privs_of_role` 在列表里找目标角色。它从 `pg_auth_members` 读成员关系（每个成员关系有 `roleid`、`member`、`grantor`、`admin_option`、`inherit_option`、`set_option`），按 `ROLERECURSE_PRIVS` 只递归 `inherit_option = true` 的边；这是「INHERIT」角色的语义：成员自动获得角色的权限。**`superuser_arg`** 用 `pg_authid.rolsuper` 判断（带缓存）；`has_privs_of_role` 里 `superuser_arg(member)` 直接为真 —— 超级用户拥有所有角色的特权，不需要在 ACL 里出现。**`object_aclmask_ext` 的对象类别分派**：`switch (classid)` 里按目录表 OID 找到对应的 ACL 列（例如 `RelationRelationId` → `pg_class.relacl`，`ProcedureRelationId` → `pg_proc.proacl`），用 `SearchSysCache` 或 `systable_beginscan` 取行、`SysCacheGetAttr` 取 `relacl` 属性；关系类对象还要处理「关系不存在（`is_missing`）」。**`object_aclcheck_ext` 的折算**：`if (aclresult != 0) { return ACLCHECK_OK; }` 否则把 `*is_missing` 透传出来并返回 `ACLCHECK_NO_PRIV`。**`aclcheck_error` 的调用约定**：`ACLCHECK_OK` 时直接 `return`（不报错），所以调用方常写 `aclcheck_error(object_aclcheck(...), objtype, name);` 而不判断；`ACLCHECK_NOT_OWNER` 只在用 `object_ownercheck` 或某些 DDL 场景出现。**`object_ownercheck`**：读对象的所有者 OID，判断 `has_privs_of_role(roleid, ownerId)`（超用户通过 `superuser_arg` 直接通过）。**`ExecCheckPermissions`**：遍历 `rteperminfos`，对每个 `RTEPermissionInfo` 调 `ExecCheckOneRelPerms`：先检查表级 `requiredPerms`，再对 `selectedCols`/`insertedCols`/`updatedCols` 中的每一位（仅对那些 `attacl != NULL` 的列）做列级 `object_aclcheck_ext(AttributeRelationId, attid, checkAsUser, priv)` 检查；若 `checkAsUser` 与当前用户不同（视图属主），它会切到 `SetUserIdAndSecContext` 以该身份检查。

## 一次操作里数据怎么变


换一个例子，具体看「列级 ACL」与「所有者」两种情形。

**列级 ACL**：`GRANT SELECT (id) ON t TO alice`（只授予 `id` 列的 SELECT）。`pg_class.relacl` 里会出现一条 `alice=S/id` 的条目（只在授权时用列级位图形式记录，`pg_attribute.attacl` 中 `id` 列会有对应条目吗？——实际上 PostgreSQL 的列级特权记在 `pg_attribute.attacl` 上，而 `relacl` 记录表级特权）。当 alice 执行 `SELECT id FROM t`：`RTEPermissionInfo.requiredPerms = ACL_SELECT`、`selectedCols = {id 的列号}`。`ExecCheckOneRelPerms`：表级 `requiredPerms` 的检查 —— 若 alice 在表级没有任何 SELECT（`relacl` 里没有），那么表级检查是否失败？PostgreSQL 的做法是：当只有列级权限时，表级 `ACL_SELECT` 那一项可以「看成」满足（因为 `selectedCols` 的检查会逐列进行）—— 具体由 `ExecCheckOneRelPerms` 的 `if (remainingPerms != 0)` 之后对 `selectedCols` 的逐列检查决定：它逐个检查有 `attacl` 的列是否满足。如果 alice 只被授予了 `id` 列，那么 `SELECT id` 通过、`SELECT name` 失败（`aclcheck_error` 报「permission denied for table t」—— 列级权限的错误消息也是表级模板）。这就是「列级权限可以让访问比表级更严格，但不能突破表级」的语义。

**所有者**：`ALTER TABLE t ADD COLUMN ...` 等 DDL 会调 `object_ownercheck(RelationRelationId, relid, roleid)`（或 `object_aclcheck_ext` 的 `ACLCHECK_NOT_OWNER` 结果）判断调用者是否表的属主 —— 属主可以修改自己拥有的对象（但**不能**转移给不拥有的角色，`ALTER ... OWNER TO` 另有规则）。**superuser**：`has_privs_of_role(superuser, role)` 直接返回真，于是所有的 ACL 检查对它都不会失败；`object_ownercheck` 里对 superuser 也有直接返回真。但「superuser 万能」并不等于别的约束都不存在：例如 `COPY ... TO '/path'` 要 `pg_read_server_files`/`pg_write_server_files` 角色的成员（superuser 默认是这两个角色的成员）、`SET ROLE` 到某角色要 `member_can_set_role` 为真等。

### 再看一次 `GRANT` 之后的变化

`GRANT SELECT ON t TO alice` 走 `ExecGrant_Relation`（`aclchk.c`）：它打开 `pg_class` 找到 `t` 的行，读出 `relacl`（若为 NULL 先用 `acldefault` 生成一份），用 `aclupdate` 把「grantee=alice, grantor=当前用户, privs=SELECT」的条目加进去（或者更新已有条目），再把修改后的 `aclitem[]` 写回 `pg_class`（通过 `CatalogTupleUpdate` 或 `heap_modify_tuple`），推进 `CommandCounterIncrement()`，并记录依赖/发送缓存失效消息（`CacheInvalidateRelcache`）让各后端的 `Relation` 缓存失效。之后 alice 的查询在 `ExecCheckPermissions` 时读到新的 `relacl`，`aclmask` 第一遍就命中（`ai_grantee == alice`），返回非零 → `ACLCHECK_OK` → 查询继续。

### 「先查缓存还是先查权限」

权限检查每次都在执行前重复做 —— 它不把「alice 有 SELECT」缓存起来（除了 `pg_class` 等目录行本身的 syscache 缓存，那是行数据）。因此 `REVOKE` 之后，已准备好的语句（prepared statement）下次执行时也会重新检查权限（除非是计划缓存复用了之前的结果 —— 实际上 PostgreSQL 对 prepared statement 在重新计划时会重新做权限检查；对于没有重计划的执行，`ExecCheckPermissions` 仍在每次 `ExecutorStart` 时执行）。这保证了权限撤销能立刻生效，代价是每次查询启动都要做这些比较（通常很快，因为 ACL 数组很小、第一遍扫描即命中）。

## 边界与常见误解


- **误解：权限检查会改变 ACL。** 不会，它只读取 ACL。`GRANT`/`REVOKE` 才是写路径。
- **误解：表级权限检查过了，列级就不必管。** 若某列有列级 ACL（`pg_attribute.attacl` 非 `NULL`），则该列要单独检查，可以比表级更严格。
- **误解：`has_privs_of_role` 也能判断能不能 `SET ROLE`。** 不能。那条路由 `member_can_set_role` 按 `set_option` 链判定；`has_privs_of_role` 只看可继承（`inherit_option`）的授予。
- **误解：`superuser` 也走 ACL。** 不走；`has_privs_of_role` 对 superuser 直接返回真，`object_ownercheck` 亦然。但 superuser 不等于「什么约束都不存在」（仍有如 `pg_read_server_files` 之类的角色资格要求）。
- **误解：RLS 与 ACL 是一回事。** 不是：ACL 判定「能否访问这张表/这个列」，RLS 判定「能看到哪些行」；两者在同一查询中各自独立生效。
- **误解：对象不存在时一定报「无权限」。** 带 `is_missing` 的 `object_aclcheck_ext` 能区分「对象不存在」与「没有权限」；但有些调用方为了避免泄露对象是否存在，对外可能统一报无权限。`aclcheck_error` 本身只处理 `NO_PRIV` 与 `NOT_OWNER` 两种失败。
- **边界**：本页讲「是否被授予」的判定。ACL 的写入与合法性校验（`GRANT`/`REVOKE`、`ALTER DEFAULT PRIVILEGES`）、默认权限的构造、RLS 的行级过滤都在别的页面。

- **误解：`aclmask` 一次扫描就能算完。** 它分两遍：第二遍才处理「经角色继承间接持有」的条目，且会先看该条目是否含需要的位再决定是否调 `has_privs_of_role`（因为后者可能昂贵）。
- **误解：`ACLMASK_ANY` 与 `ACLMASK_ALL` 只是参数。** 它们的语义不同：`ANY` 要求掩码中任一位持有，`ALL` 要求全部。`object_aclcheck_ext` 用 `ANY`，所以调用方传的掩码必须表达「任一即可」。
- **误解：`GRANT` 的授予立即对正在执行的查询生效。** 不：在事务提交前别的会话看不到（目录的 MVCC 可见性），提交后新查询才会用新的 ACL。
- **边界**：本页讲「是否被授予」的判定。ACL 的写入与合法性校验（`GRANT`/`REVOKE`、`ALTER DEFAULT PRIVILEGES`、`REASSIGN OWNED` 等）、默认权限的构造、RLS 的行级过滤都在其他页面。

## 关键取舍

- 源码事实：`aclmask` 分两遍扫描，第一遍只处理直接授予与 `PUBLIC`，第二遍才做带 `has_privs_of_role` 的间接授予。放弃“一遍扫描并在每个条目上做成员关系判断”换来避免对每个 ACL 条目都付出一次可能昂贵的角色递归展开；代价是数组被遍历两次，且第二遍需要额外维护 `remaining`。
- 源码事实：`object_aclcheck_ext` 用 `ACLMASK_ANY` 折算，即持有掩码中任一特权位即视为通过。放弃“必须持有全部位”的严格折算使调用方可以按位组合查询所需能力而不必逐位调用；代价是调用方必须自己保证传入的掩码确实表达了“任一即可”的语义。
- 源码事实：`has_privs_of_role` 对 superuser 直接返回真，并以 `ROLERECURSE_PRIVS` 展开成员关系。放弃“把 superuser 当作 ACL 中的显式条目”使 ACL 内容保持精简；代价是 superuser 判定必须在每次检查时短路，且该函数不能用于“能否 SET ROLE”这种需要 set_option 链的场景。
- 源码事实：`aclcheck_error` 在 `ACLCHECK_OK` 时不做任何事而直接返回，同时对未列出的对象类别用 `elog(ERROR)` 兜底。放弃“调用方必须先判断结果再报错”的接口形态，使调用点可以写成“检查后无条件调用报错函数”；代价是一个本该成功的调用也可能流入该函数，只能靠这条早退分支消化。
- 架构推论：把“取位”与“折算结果”拆成 `object_aclmask_ext` 与 `object_aclcheck_ext` 两层，使需要知道具体持有哪几位的调用方可以复用同一套取位逻辑。源码只呈现了这种分层，未说明是否有意为此；若合并成一层，`ACLMASK_ALL` 与按位查询的调用方就需要重复实现取位。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/catalog/aclchk.c` | `object_aclcheck_ext` | 把对象 ACL 持有的位折算成 ACLCHECK_OK/NO_PRIV 并回传对象缺失标记 |
| `src/backend/catalog/aclchk.c` | `aclcheck_error` | 按对象类别与失败类型选择错误模板并抛出权限不足错误 |
| `src/backend/utils/adt/acl.c` | `aclmask` | 两遍扫描 ACL 累加直接与继承授予位，并按 ANY/ALL 语义提前返回 |
| `src/backend/utils/adt/acl.c` | `has_privs_of_role` | 判定角色是否拥有目标角色的可继承特权，含自身与 superuser 快速路径 |

- `src/backend/utils/adt/acl.c`：`aclmask`、`aclcheck`、`has_privs_of_role`、`member_can_set_role`、`roles_is_member_of`、`acldefault`、`aclitem` 的输入输出。
- `src/backend/catalog/aclchk.c`：`object_aclcheck_ext`、`object_aclmask_ext`、`object_ownercheck`、`pg_class_aclcheck`、`aclcheck_error`、`ExecCheckPermissions`（在 `execMain.c`）、`ExecCheckOneRelPerms`。
- `src/backend/executor/execMain.c`：`ExecCheckPermissions`、`ExecCheckOneRelPerms`、`ExecCheckRTEPerms` 等。
- `src/include/utils/acl.h`：`AclMode`、`AclItem`、`ACLMASK_*`、`aclcheck_error` 声明；`src/include/nodes/parsenodes.h`：`RTEPermissionInfo`。

## 参考

- [PostgreSQL 文档：GRANT 与特权](https://www.postgresql.org/docs/current/sql-grant.html) —— 支撑 ACL 条目、授予选项与继承语义的背景。
- [PostgreSQL 文档：角色成员关系](https://www.postgresql.org/docs/current/role-membership.html) —— 支撑可继承特权与 SET ROLE 的区分。
- [PostgreSQL 文档：权限与角色检查函数](https://www.postgresql.org/docs/current/functions-info.html) —— 支撑 `has_table_privilege` 等以 ACL 掩码判定的对外接口。
- [PostgreSQL 官方源码：ACL 检查与报错](https://github.com/postgres/postgres/blob/master/src/backend/catalog/aclchk.c) —— 支撑对象级折算与错误模板细节。
- [PostgreSQL 官方源码：ACL 位运算](https://github.com/postgres/postgres/blob/master/src/backend/utils/adt/acl.c) —— 支撑两遍扫描与角色成员判定实现。

## 与主核 / AI 的关系


暂无直接对应。主核若实现权限检查，可借鉴“所需特权以位掩码表达、ANY/ALL 语义显式传入、昂贵角色展开推迟到确有需要”三点；ACL 的存储格式、默认权限与所有者语义需按主核自身的对象模型定义。

权限判定是「把访问控制做成数据（ACL 数组）+ 一个纯函数（aclmask）」的经典设计：ACL 由 `GRANT`/`REVOKE` 维护，判定只读它、没有副作用，于是可以被查询执行前的 `ExecCheckPermissions` 调用，也可以在 SQL 里用 `has_table_privilege` 查询。对自研内核的启发：其一，判定逻辑要和「授权语句」分开，且必须考虑「PUBLIC」「角色继承」「所有者」「超级用户」这四种来源；其二，先便宜后昂贵的两遍扫描是性能上的好习惯（不要对每个 ACL 条目都展开一次角色成员关系）；其三，继承（INHERIT）与切换（SET ROLE）是两条不同的路径，混用会造成越权理解；其四，列级 ACL 可以比表级更严，不能「表级过了就放行所有列」。

