---
project: postgres
feature: acl-and-ownership
page_type: feature
schema_version: 2
refs:
  - path: src/backend/catalog/aclchk.c
    symbols: [ExecuteGrantStmt, ExecGrant_common]
  - path: src/backend/catalog/objectaddress.c
    symbols: [check_object_ownership]
---

# 权限与属主

<figure class="wiki-viz" data-viz="postgres-g07-acl-and-ownership" data-kind="flow-chart" data-title="权限与属主"></figure>

## 一句话职责


ACL 检查把对象 ACL、默认 ACL、角色成员关系和超级用户规则汇成“此角色可做哪些操作”的掩码；对象属主检查则在 DROP/ALTER 等对象命令分派前确认调用者是否具备该类对象的 owner 身份或替代资格。

讲对象的 ACL（授权位）与属主判定：默认 ACL 的合成、aclmask/object_aclcheck、GRANT/REVOKE 如何改写目录列、object_ownercheck 与 check_object_ownership 的规则。

## 先讲个场景



在 PostgreSQL 里，一句 `GRANT SELECT ON TABLE t TO role_a` 做了几件事：它把「允许 role_a 读 t」这个授权写进系统目录（`pg_class.relacl`），并从这一刻起影响所有后端对 `SELECT * FROM t` 的权限检查。同样地，一条 `ALTER TABLE t OWNER TO role_b` 改变的是「谁拥有这张表」，而这并不等同于给 role_b 授予一个叫做「owner」的权限位 —— 属主是另一套判定。还有 `DROP TABLE t` 这样的命令，要先判断「你是 t 的属主吗」。

本页讲 PostgreSQL 权限体系的这两条线：**ACL**（某种对象上某个角色被授予了哪些权限，以及权限怎样默认、怎样合并、怎样检查）和**属主**（对象归谁，如何判断一个角色是否算该对象的属主）。两者都围绕对象类型与目录字段展开：每个对象类型都有自己存放 ACL 的系统目录列，也有自己「owner 从哪来」的规则（比如索引的 owner 其实就是它父表的 owner）。GRANT/REVOKE 的执行（`aclchk.c` 里把 SQL 语句翻译成对目录 ACL 列的修改）以及通用入口 `check_object_ownership` 正是本页的主线。至于名字怎么解析成 OID、依赖图如何级联删除、每条 SQL 命令自己怎样检查权限，都不在本页。

## 数据结构长什么样




### `AclItem`、`AclMode` 与 `AclResult`

一个 ACL 是一串 `AclItem`（`utils/acl.h`）：每一项包含被授权者（`ai_grantee`，一个角色 OID 或 PUBLIC 的固定 OID）、授予者（`ai_grantor`）、权限位（`ai_privs`：一个 `AclMode` 掩码，带「是否有 grant option」的高位）。`AclMode` 是位掩码：`INSERT`、`SELECT`、`UPDATE`、`DELETE`、`TRUNCATE`、`REFERENCES`、`TRIGGER`、`EXECUTE`、`USAGE`、`CREATE`、`CONNECT`、`TEMPORARY` 等，每个对象类型只允许其中某个子集（`all_privileges` 给出）。`AclItem` 的存储则是一个数组（`Acl`），以 `ARRAY` 启动的 `aclitem[]` 形式放在目录列里。检查的结果是 `AclResult`：`ACLCHECK_OK`（允许）、`ACLCHECK_NO_PRIV`（不允许）、`ACLCHECK_NOT_OWNER` 等 —— 调用方据此报错。

### 目录里 ACL 与 owner 的位置

不同对象的 ACL 与 owner 在各自的目录里：关系的 ACL 是 `pg_class.relacl`、owner 是 `pg_class.relowner`；函数的 ACL 是 `pg_proc.proacl`、owner 是 `pg_proc.proowner`；数据库、schema、类型、语言、FDW 等各有自己的 ACL 列和 owner 列。ACL 列允许为 NULL —— 这表示「没有显式 ACL，使用该对象类型的默认 ACL」。`acldefault(objectType, ownerId)` 负责按类型与 owner 合成这个默认值；用户执行 GRANT/REVOKE 后，实际 ACL 才写回该列。默认 ACL 也能被 `ALTER DEFAULT PRIVILEGES` 影响，那部分记录在 `pg_default_acl` 目录里。

### `ObjectType` 与属主的计算

属主不是直接从某一个固定列读的 —— `check_object_ownership` 根据对象的 `ObjectType` 决定 owner 的依据：对 `relation` 派生对象（索引、序列、列、规则、触发器、策略、表约束）以父 relation 的 owner 为准；对 `domain constraint` 取所属 type 的 owner；对 routine、type、schema 等按对象地址查询对应目录的 owner 字段；对 role 则完全不同（用 CREATEROLE + ADMIN option 规则，而非 owner 字段）。`object_ownercheck` 是更底层的「这个角色是否具有 owner 权限」判断，它为许多对象类型走 syscache 或索引扫描得到 `ownerId`，再用 `has_privs_of_role` 判定。

### 权限位与「grant option」

`AclMode` 是一个 `uint64` 的位掩码，低若干位是各种权限位（`ACL_INSERT`、`ACL_SELECT`、`ACL_UPDATE`、`ACL_DELETE`、`ACL_TRUNCATE`、`ACL_REFERENCES`、`ACL_TRIGGER`、`ACL_EXECUTE`、`ACL_CREATE`、`ACL_CONNECT`、`ACL_TEMPORARY`、`ACL_USAGE` 等），另有若干高位用于内部标志。`ACL_GRANT_OPTION_FOR(priv)` 给出每个权限位对应的「转授权位」：当某一权限位与它的转授权位同时出现在 `ai_privs` 中时，表示该项持有者可以把该权限再授予别人。读代码时会看到 `ACL_xxx` 与 `ACL_GRANT_OPTION_FOR(ACL_xxx)` 成对出现，就是用来区分「有权限」与「能把权限授出」。

### 角色与 PUBLIC、以及「角色成员继承」

`AclItem` 的 grantee 是一个角色 OID；PUBLIC 用 `ACL_ID_PUBLIC`（即 `InvalidOid`，0）表示。ACL 检查时，`aclmask` 不只查 grantee 完全等于当前角色的项：它还会把当前角色所属的所有角色（`has_privs_of_role` 的继承闭包）的授权项算进来，PUBLIC 的授权项也算给所有人。owner 的「隐含」权限（该对象类型的全部权限）也被算作 owner（及其成员）的可用权限。这一套「把多个来源折算成一个掩码」的规则都在 `aclmask` 里实现，其输出就是这一角色在该对象上真正能做的操作集合。

### 角色继承链与 `pg_auth_members`

「一个角色拥有哪些角色（的权限）」由 `pg_auth_members` 目录描述：每行是一条「成员 → 角色」的边，并带有 `admin_option`、`inherit_option`、`set_option` 等标志（在较新版本中控制成员是否继承权限、能否把角色授予他人、能否 SET ROLE）。`has_privs_of_role(roleid, ownerId)` 就是在这个图上判断：roleid 是否等于 ownerId，或是 ownerId 的成员（沿继承边可达）。超级用户对任何对象都直接通过。权限检查里凡是涉及「这个角色有没有那个角色的权限」的地方，都走同一套继承判定。

## 机制是什么



对象的 ACL 保存在所属系统目录列（如 `pg_class.relacl`），缺省 ACL 为 NULL 时由 `acldefault` 按对象类型与 owner 合成默认值。`aclmask` 将直接授权、PUBLIC 授权、角色成员继承和 owner 隐含权限折算为 bitmask；`object_aclcheck`/`pg_class_aclcheck` 再把“是否包含请求权限”转成 `AclResult`。对象所有权不是 ACL 中的某一个普通权限位：generic `object_ownercheck` 取目录里的 owner OID，再以 `has_privs_of_role(requester, owner)` 判定用户是否是 owner 的成员/继承角色，超级用户直接绕过。

`ExecuteGrantStmt` 将解析树转换为内部 GRANT/REVOKE 请求，解析目标对象与 grantee、把权限名转成 `AclMode` 并拒绝对象类型不支持的权限；之后 `ExecGrant_common` 在相应目录上锁定目标 tuple，求出最合适 grantor 与可授出的 grant option，合并 ACL，更新目录 tuple 并同步更新 shared dependency 信息。`check_object_ownership` 则由对象命令的 objectaddress 主流程调用，依 `ObjectType` 分派到 `object_ownercheck` 或特殊规则（如角色需要 CREATEROLE + ADMIN，large object 兼容模式例外）。因此“能被授予某权限”和“是对象属主”是两条不同的授权判断。

本页只讲 ACL 与属主判定主流程，不展开 namespace 解析、不讲 dependency 图如何递归删除，也不逐个重述每种 SQL 命令自己的权限语义。

把「权限判断」拆成几个函数层次会更清楚。最底层是按对象与角色取 ACL：可能是目录里的 `relacl` 数组，也可能是 `acldefault` 合成的默认值。再往上是 `aclmask`：它把 ACL 中的直接项、`PUBLIC` 的授权、角色成员继承来的权限、以及 owner 的隐含全部权限折算成一个 `AclMode` 掩码。再往上是 `object_aclcheck`（特定类型如 `pg_class_aclcheck`）：把「是否包含我们请求的权限位」转成 `AclResult`。属主判断则是另一条独立的路：`object_ownercheck` 不查 ACL，而是取 owner OID 并用 `has_privs_of_role` 判定；`check_object_ownership` 在对象命令的通用流程里被调用，按对象类型找出「owner 是谁」（派生对象用它父对象的 owner；role 则用 CREATEROLE + ADMIN）。这两条路的交叉点是：owner 天然拥有全部权限（`aclmask` 里的隐含权限），但「是 owner」本身不是 ACL 位。

判断的顺序通常是：先看是否超级用户（直接放行），再看是否是 owner（`has_privs_of_role`）；若是普通角色，就按对象类型取 ACL 列并调用 `aclmask`，把直接授权、PUBLIC、成员继承与 owner 隐含权限合并成掩码，再与请求的权限位相与。这条链条的最后一步就是 `AclResult`：`ACLCHECK_OK` 或 `ACLCHECK_NO_PRIV`，调用方据此决定放行还是报「权限不够」。

## 怎么实现的




1. `ExecuteGrantStmt` 把解析器的 `GrantStmt` 转为 `InternalGrant`：先将名字解析为对象 OID（或按 schema 列举对象），将 grantee RoleSpec 变成 role OID / `ACL_ID_PUBLIC`，保留 grant/revoke、grant option、grantor 与 RESTRICT/CASCADE 行为。再按对象类型求 `all_privileges` 支持掩码，将权限字符串转成 `AclMode`，列级权限只对 relation 保留到 `col_privs`，其它类型的列授权直接报错。
2. `ExecGrantStmt_oids` 按对象类型分派：relation/sequence 用 `ExecGrant_Relation`，一般对象（database/type/function/schema/FDW 等）用 `ExecGrant_common`，large object 有单独分支。对象类型在这里决定 ACL 所在目录、ACL 字段与有效权限 bitset。
3. `ExecGrant_common` 以 RowExclusiveLock 打开对象目录，逐个 OID 用 `SearchSysCacheLocked1` 取 tuple 并建立 inplace tuple lock；此处把“锁住要修改的 catalog tuple”与“读取 ACL/owner 并形成更新”结合，降低并发 GRANT/REVOKE 互相覆盖的风险。若对象类型有专属检查回调（例如语言是否 trusted）就在改 ACL 前执行。
4. 若 ACL 列为 NULL，就用 `acldefault(objectType, ownerId)` 得到该对象类型的默认 ACL；否则复制现有 ACL。`select_best_grantor` 根据显式 grantor、已有 ACL 与 owner 选定真正 grantor 和可用 grant options；`restrict_and_check_grant` 限制请求到授予者可授出的范围，并按 SQL 标准警告或拒绝不足授权。
5. `merge_acl_with_grant` 生成新 ACL，`heap_modify_tuple` 仅替换 ACL 列，`CatalogTupleUpdate` 写回目录；随后解 tuple lock、更新 extension initial privileges，并通过 `updateAclDependencies` 校正 ACL 中涉及角色的 shared-dependency 记录。释放 syscache 引用后执行 `CommandCounterIncrement`，使同一语句后续处理重复对象时读到更新后的 ACL。
6. `object_ownercheck` 对超级用户立即成功；large object class ID 先映射到 `pg_largeobject_metadata`。若该对象类型有 syscache，就按 OID 取 owner 字段并释放缓存引用；否则按对象目录的 OID 列及 OID 索引打开关系扫描。最终通过 `has_privs_of_role(roleid, ownerId)` 判断调用角色是否具有 owner 角色权限，而不只做 `roleid == ownerId` 的直接比较。
7. `check_object_ownership` 按对象类型选择属主依据：relation 派生对象（index、sequence、column、rule、trigger、policy、table constraint）以父 relation owner 为准；domain constraint 取所属 type owner；routine/type/schema 等按 ObjectAddress 查询 owner。large object 可由 `lo_compat_privileges` 允许旧式 ACL 兼容；role 没有传统 owner，改用 CREATEROLE 并要求 ADMIN option，目标若为 superuser 则只能由 superuser 操作。某些内部对象类型被明确标为 unsupported，避免误套通用属主模型。

实现上还有几处细节。**并发保护**：`ExecGrant_common` 用 `SearchSysCacheLocked1` 取到目录元组并加 inplace tuple lock，这比只读后写回要安全 —— 两个并发的 GRANT 若都在没有锁的情况下读旧 ACL、再各自写回，后写的会覆盖前一个的授权。**只改 ACL 列**：`heap_modify_tuple` 只构造被修改的列，其余列保持原值，然后 `CatalogTupleUpdate` 写回并同步索引。**共享依赖**：被授权者与对象的关系记在 `pg_shdepend` 中（角色是共享对象），ACL 变化时用 `updateAclDependencies` 来校正，这样 `DROP ROLE` 能检查是否还有对象依赖这个角色。**扩展初始权限**：当扩展被安装时，其成员对象的初始权限由扩展控制文件声明；`ExecGrant_common` 也负责维护 `GetExtensionMembership` 相关的初始权限。**对象类型的差异**：`ExecGrantStmt_oids` 按类型分派到 `ExecGrant_Relation`、`ExecGrant_common`、large object 等不同实现，因为 ACL 所在目录与合法权限位都不同。

实现上还有几处细节。**并发保护**：`ExecGrant_common` 用 `SearchSysCacheLocked1` 取到目录元组并加 inplace tuple lock，这比只读后写回要安全 —— 两个并发的 GRANT 若都在没有锁的情况下读旧 ACL、再各自写回，后写的会覆盖前一个的授权。**只改 ACL 列**：`heap_modify_tuple` 只构造被修改的列，其余列保持原值，然后 `CatalogTupleUpdate` 写回并同步索引。**共享依赖**：被授权者与对象的关系记在 `pg_shdepend` 中（角色是共享对象），ACL 变化时用 `updateAclDependencies` 来校正，这样 `DROP ROLE` 能检查是否还有对象依赖这个角色。**扩展初始权限**：当扩展被安装时，其成员对象的初始权限由扩展控制文件声明；`ExecGrant_common` 也负责维护 `GetExtensionMembership` 相关的初始权限。**对象类型的差异**：`ExecGrantStmt_oids` 按类型分派到 `ExecGrant_Relation`、`ExecGrant_common`、large object 等不同实现，因为 ACL 所在目录与合法权限位都不同。

另一个实现细节是 `ExecGrant_Relation` 与 `ExecGrant_common` 的差异：前者除了处理表级 ACL，还要处理**列级权限**（把 column 的 grantee 与权限位编码进同一 ACL 数组中以 attnum 区分）以及 sequence 的特殊权限（USAGE/SELECT/UPDATE），而后者处理的是「对象本身没有列」的一般对象。这两条路径最终都把新 ACL 合并、写回对应目录列并维护依赖，只是合法的权限位集合与 ACL 的解析方式不同。

### 为什么「授权」要落到目录里而不是内存

ACL 存在系统目录列里，因此它的修改本身就是一次普通的目录写入：先通过 syscache/relcache 读到当前元组（并加锁），把 ACL 列替换后 `CatalogTupleUpdate`，再由缓存失效机制通知其它后端。这带来两个好处：一是持久性天然由目录的事务性保证（GRANT 与其它 DDL 一起提交或回滚），二是权限判断可以直接复用目录的缓存读取路径。代价是每次 GRANT 都要走一遍目录写入、索引同步与失效广播；也正因如此，实现里用 inplace tuple lock 来避免并发修改同一行 ACL 时相互覆盖。

## 一次操作里数据怎么变




以 `GRANT SELECT ON TABLE t TO role_a` 的完整路径为例。

`ExecuteGrantStmt` 接收解析树。它先把 `t` 解析成 OID（按名字解析，得到 `pg_class` 中的那个关系），把 `role_a` 解析成角色 OID（或 PUBLIC 的特殊 OID），把权限名 `SELECT` 翻成 `ACL_SELECT` 位。对于 `relation` 类型，`all_privileges` 掩码包含 SELECT，所以这个权限是合法的。若语句带列清单（`GRANT SELECT (c1) ON t ...`），它会把列权限另存到 `col_privs`；这里没有列清单，是表级权限。

接下来 `ExecGrantStmt_oids` 按对象类型分派到 `ExecGrant_Relation`。它以 `RowExclusiveLock` 打开 `pg_class`，对 `t` 的元组用 `SearchSysCacheLocked1` 取得并加一个 inplace tuple lock，防止并发的另一个 GRANT/REVOKE 同时改这一行。然后读 `relacl` 列：它现在可能是 NULL（从未 GRANT 过），于是调用 `acldefault(relation, owner)` 得到一个「owner 拥有全部权限」的初始 ACL；不是 NULL 则复制现有 ACL。`select_best_grantor` 选出这次授权的发出者（默认是 owner 或拥有 grant option 的角色），`restrict_and_check_grant` 确认它确实有资格授出 SELECT，然后 `merge_acl_with_grant` 把 role_a 的 SELECT 位合并进 ACL（新增一项或修改已有项）。

接着 `heap_modify_tuple` 构造一个只替换了 `relacl` 列的新元组，`CatalogTupleUpdate` 把它写回 `pg_class` 并同步目录索引。更新完成后，代码释放 tuple lock、更新 `pg_default_acl` 相关的初始权限信息、通过 `updateAclDependencies` 修正 `pg_shdepend` 中「角色 ↔ 对象」的依赖记录，最后 `CommandCounterIncrement` 让同一条语句里后续的对象读到更新后的 ACL。提交时，`CatalogTupleUpdate` 产生的目录变更发出一条缓存失效消息，其他后端在下一次接收时作废其相关 relcache/syscache 条目 —— 此后它们的权限检查就会看到新的授权。

最后，权限检查并不仅仅发生在 GRANT 里。一条普通的 `SELECT * FROM t` 在规划/执行之前会调用 `ExecCheckPermissions` 一类的检查函数：它把执行计划里 `RTEPermissionInfo` 记录的 requiredPerms（需要的权限位）与当前角色实际拥有的 `aclmask` 比较，发现缺少权限就报错。查询计划里会在这些权限信息的 `selectedCols`/`insertedCols`/`updatedCols` 里按位标记用到了哪些列 —— 这样列级权限也能在检查时体现。查出权限不足的结果与 GRANT 处 `object_aclcheck` 的 `AclResult` 是同一套判断的两个入口。

顺带一提，`GRANT` 的「授权者」（grantor）也会被记入 `AclItem`。当 owner 把权限授给 role_a、role_a 又带 grant option 授给 role_b 时，ACL 里会有两个不同 grantor 的项；之后若撤销 role_a 的授权，`merge_acl_with_grant` 会按 grantor 区分，只撤销由它授出的那一项。这种按 grantor 记录的方式让权限的「来源」可追溯，也使 REVOKE 能精确到某条授权链。

## 边界与常见误解



- **误解：属主就是 ACL 里的一个「owner 权限位」。** 不是。owner 是系统目录里的 `relowner`/`proowner` 等字段，属主判定是 `has_privs_of_role(roleid, ownerId)`（还需要算上角色成员继承），超级用户直接绕过。ACL 里也可以有 owner 的授权项，但「是不是属主」的判断不走 ACL。
- **误解：每个对象的 ACL 列总是存着完整列表。** 列可以为 NULL，表示「用默认 ACL」，读取时由 `acldefault` 合成。对象创建时不必把默认 ACL 实体化写入。
- **误解：`GRANT` 会主动去更新所有后端的内存缓存。** `GRANT` 改的是系统目录行（通过 `CatalogTupleUpdate`），其他后端靠缓存失效消息在下次接收时作废自己的条目。
- **误解：列级权限和表级权限一样适用于所有对象类型。** 列级权限只对 `relation`（及其派生对象）有意义，其它类型列授权直接报错。
- **误解：role 也有 owner。** 角色没有传统的 owner，相关操作改用 `CREATEROLE` 加 `ADMIN option` 判断，目标是超级用户时只有超级用户能操作。
- **边界**：本页只讲 ACL/属主的主流程与 GRANT/REVOKE 的执行。名字解析（`search_path`、`RangeVarGetRelid`）、依赖图的级联删除、以及每条 SQL 命令各自的权限检查语义都不在此页。
- **误解：`acldefault` 只是「owner 全部权限」的简单公式。** 它按对象类型区分：有的类型给 PUBLIC 一些默认权限（如函数默认给 PUBLIC EXECUTE），有的类型则没有。
- **误解：权限检查在读数据之前不做，靠执行器边读边拒。** 规划后执行前有一轮集中的权限检查（`ExecCheckPermissions`），缺少任何所需权限就直接报错，不会读到数据。

## 关键取舍


- 源码事实：`object_ownercheck` 以 `has_privs_of_role(roleid, ownerId)` 作为 owner 测试，超级用户直接 bypass；role 对象则不是传统 owner，而由 CREATEROLE 与 ADMIN option 规则处理。架构推论：把角色继承纳入 owner 资格，符合 PostgreSQL 的角色授权体系；若只比较 owner OID，会迫使组角色成员无法执行本应允许的 owner 操作。
- 源码事实：`ExecGrant_common` 在目录 tuple 上用 `SearchSysCacheLocked1`，复制/合并 ACL 后 `CatalogTupleUpdate`，再维护 shared dependency 并做命令计数器推进。架构推论：锁住被改 ACL 行可序列化并发 grantor/ACL 修改；若以未锁快照读后直接写回，两个 GRANT 可彼此覆盖授权。
- 源码事实：ACL 为 NULL 时读取路径使用 `acldefault`，而不是在对象创建时必须将默认权限实体化存入目录；GRANT 后再写入实际 ACL。架构推论：多数对象无需存储冗长默认 ACL，节省目录空间；代价是所有读取者必须知道默认 ACL 规则并用对象类型计算。
- 源码事实：`check_object_ownership` 按 object type 分派，部分对象用父对象 owner，角色、large object、transform 等有特殊路径。架构推论：对象类型的管理关系并不总是“其目录行的 owner 字段”；统一按 ObjectAddress 的 owner 字段做通用判断会对列、索引、角色等对象误授权或误拒绝。

- 源码事实：ACL 列允许 NULL、读取时用 `acldefault` 合成默认 ACL，而不是在对象创建时把默认权限实体化写入目录。架构推论：绝大多数对象从未被 GRANT/REVOKE，把默认值留空可节省大量目录行与存储；代价是所有读取路径都必须知道各对象类型的默认 ACL 规则并用 `acldefault` 计算。
- 源码事实：属主判定用 `has_privs_of_role`（包含角色成员继承）而不是 `roleid == ownerId`。架构推论：角色继承体系下的成员能执行属主操作，符合 PostgreSQL 的角色模型；代价是属主检查需要解析角色的继承闭包。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/catalog/aclchk.c` | `ExecuteGrantStmt` | 从 SQL GrantStmt 构造内部授权请求，解析对象/grantee 并校验权限类别及对象类型限制。 |
| `src/backend/catalog/aclchk.c` | `ExecGrant_common` | 对通用对象目录锁定 ACL tuple、选 grantor、合并新 ACL、更新目录及 shared dependency。 |
| `src/backend/catalog/objectaddress.c` | `check_object_ownership` | 在对象命令层按 ObjectType 选择属主检查规则，并处理父对象、角色等特殊情形。 |

- `src/backend/catalog/aclchk.c`：`ExecuteGrantStmt`、`ExecuteGrantStmt_oids`、`ExecGrantStmt_oids`、`ExecGrant_common`、`ExecGrant_Relation`、`acldefault`、`select_best_grantor`、`restrict_and_check_grant`、`merge_acl_with_grant`、`updateAclDependencies`。
- `src/backend/catalog/objectaddress.c`：`check_object_ownership`、`get_object_ownership` 一类属主查询辅助函数。
- `src/backend/utils/adt/acl.c`：`aclmask`、`aclcheck`、`aclitem` 的操作与解析。
- `src/backend/utils/cache`/`aclchk.c` 中的 `object_ownercheck`、`has_privs_of_role`（角色成员判定）。
- `src/include/utils/acl.h`：`AclItem`、`AclMode`、`AclResult` 等定义。

## 与主核 / AI 的关系


主核权限检查体系并未采用 PostgreSQL ACL 数组、PUBLIC/角色继承 bitmask 与对象 owner 规则的直接等价模型。可借鉴把“动作权限”与“对象属主资格”分开检查，并让对象类型显式声明特殊归属关系；不要将 PostgreSQL ACL 位或 superuser 规则映射为主核的现有权限语义。

PostgreSQL 的权限模型把「授权」（ACL）和「属主」刻意分开，并让对象类型决定两者存在哪里、怎样计算 —— 这让权限检查能被统一到少数几个入口（`object_aclcheck`、`object_ownercheck`、`check_object_ownership`），而新增对象类型时只需补齐这些入口里的分派。对自研内核的启发是：不要让每个命令自己判断「我能不能删这个对象」；把权限位和属主判断做成集中、按对象类型分派的基础设施，并注意与外键式的依赖记录（`pg_shdepend`）保持一致，才能在删角色、删对象时给出正确答案。

## 参考


- [PostgreSQL 文档：权限](https://www.postgresql.org/docs/current/ddl-priv.html) —— 说明对象权限、所有者权限与角色授权概念。
- [PostgreSQL 文档：GRANT](https://www.postgresql.org/docs/current/sql-grant.html) —— 说明 SQL GRANT/REVOKE 的授权与 grant option 行为。
- [PostgreSQL 官方源码：ACL 检查与 GRANT](https://github.com/postgres/postgres/blob/master/src/backend/catalog/aclchk.c) —— 支撑 ACL 读取、更新与 ownercheck 的目录路径。

- [PostgreSQL 源码：aclchk.c](https://github.com/postgres/postgres/blob/master/src/backend/catalog/aclchk.c)
- [PostgreSQL 源码：acl.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/adt/acl.c)
- [PostgreSQL 文档：GRANT](https://www.postgresql.org/docs/current/sql-grant.html)

