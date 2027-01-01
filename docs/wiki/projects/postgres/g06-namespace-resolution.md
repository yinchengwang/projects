---
project: postgres
feature: namespace-resolution
page_type: feature
schema_version: 2
refs:
  - path: src/backend/catalog/namespace.c
    symbols: [RangeVarGetRelidExtended, LookupCreationNamespace, recomputeNamespacePath]
---

# 命名空间解析

<figure class="wiki-viz" data-viz="postgres-g06-namespace-resolution" data-kind="flow-chart" data-title="命名空间解析"></figure>

## 一句话职责


命名空间解析把未限定或限定的 SQL 名称按当前用户、search_path 和权限规则映射为对象 OID，并为新对象选择允许创建的 schema。

把 SQL 中的对象名按 search_path 解析成 OID：未限定名沿搜索路径查找、显式名精确查找并检查 USAGE，创建目标另按 CREATE 规则选择；同时缓存展开后的路径。

## 先讲个场景


在 SQL 里你写 `SELECT * FROM orders`，并没有说明它在哪个 schema；`orders` 可能是 `public` 下的表，也可能是你所在 schema 下的，甚至可能有一张同名的临时表。数据库怎样决定用哪一张？这就是 PostgreSQL 的**命名空间解析**：把 SQL 文本里「可能未限定」的对象名，结合当前的 `search_path`，变成确切的 OID（对象标识符）。

同样重要的是反过来的问题：`CREATE TABLE orders (...)` 应该把表建到哪个 schema？它的规则和查找时的规则并不相同 —— 查找看 `USAGE` 权限并优先搜索路径靠前的 schema，创建看 `CREATE` 权限并使用显式路径中第一个可创建的位置，还可能按需初始化 `pg_temp`。这两套规则为什么要分开，实现又怎样保证「在解析名字和实际拿锁之间没有别人把对象改掉」，都是本页要讲的内容。

整体上，本页沿着三条线展开：`search_path` 怎样被展开并缓存成一串最终的 OID 列表（`activeSearchPath`）；未限定名和显式名怎样分别解析（`RelnameGetRelid` 与 `LookupExplicitNamespace`）；以及最外层的 `RangeVarGetRelidExtended` 如何在解析名字的同时加锁、并在并发 DDL 导致名字被替换时重试。对象权限 ACL 的通用判定、syscache 怎样存取目录元组，都不在本页范围内。

## 数据结构长什么样


### 两个搜索路径：`baseSearchPath` 与 `activeSearchPath`

namespace 的代码里有一组全局（每进程）状态描述当前的搜索路径：`baseSearchPathValid` 表示缓存是否有效，`baseSearchPath` 是展开并过滤过的 base 路径，`baseSearchPathTempNamespace`/`baseSearchPathTempMissing` 记录临时 schema 的信息，`baseSearchPathFirstNS` 是显式路径的第一个 namespace（供创建使用）；`activeSearchPath` 则是最终用于查找的列表（在 base 基础上加上隐式项、经 hook 调整后的结果）。这些列表是一串 OID（`Oid`），查找时逐个用 `RelnameGetRelid` 查；另有 `activeCreationNamespace`（默认创建位置）等。这些数组放在 `SearchPathCache` 缓存里，键是 `(namespace_search_path 字符串, roleid)`，这样同一个 GUC 字符串与角色的组合只需展开一次。

### 缓存的条目

`cachedNamespacePath` 管理一个哈希表，把「search_path 字符串 + 角色 OID」映射到一份 `SearchPathCacheEntry`：里面有展开出的 base 路径 OID 列表、第一个 namespace、临时 schema 信息等。缓存项还带有有效性判断：如果 GUC 字符串与角色没变，且用户没换（`namespaceUser == GetUserId()`），就直接用缓存的路径。另外，因为某些 hook（如 `object_access_hook`）可以改变可见性，只要它们存在，最终路径就不能只是简单缓存的结果，每次都要重算。

### `RangeVar` 与 `ObjectAddress`

SQL 解析器把一个表名解析成 `RangeVar`：`catalogname`（库名，通常为空）、`schemaname`（schema 名，可空）、`relname`（对象名）、以及 `inh`、`relpersistence` 等。命名解析的入口 `RangeVarGetRelidExtended` 接收它；解析成功后得到 `Oid`（有时是 `ObjectAddress`）。带 `RVR_MISSING_OK`、`RVR_NOWAIT`、`RVR_SKIP_LOCKED` 等标志控制行为；一个可选的 `callback` 允许调用者在取得锁之前检查权限或先取别的锁。

### 搜索路径里的几个「特殊名字」

`namespace_search_path` 里可以写 `$user`：它被替换成当前角色同名（即 `GetUserNameFromId(GetUserId(), true)` 得到的名字）的 schema；如果该 schema 不存在，这一项就直接被丢掉（不算错误）。`pg_temp` 是一个别名，代表「本会话的临时 schema」—— 真实的 schema 名是 `pg_temp_<procno>`，只在第一次真正需要时才创建。`pg_catalog` 是系统目录所在 schema，它总会被放到路径中（除非用户显式指定了位置）。解析时，`pg_temp` 与 `pg_catalog` 不在显式路径里时被隐式地前置：先 `pg_temp`（如存在）再 `pg_catalog`，再跟用户其余项 —— 具体相对顺序要看源码 `finalNamespacePath` 的写法。这些名字的展开都发生在路径缓存建立时，而不是每次查名字时。

### `SearchPathCache` 与哈希键

`SearchPathCache` 是一个哈希表：键由「GUC 字符串的内容」与「角色 OID」组成（字符串会先被规范化或直接作为键的一部分），值是展开好的 `SearchPathCacheEntry`。之所以把角色也算进键里，是因为 `$user` 的展开与 `USAGE` 权限的过滤依赖于当前角色；同一个字符串对不同角色可能得到不同的路径。当 `baseSearchPathValid` 为假（GUC 改了、角色变了、或某次失效导致需要重算）时，`recomputeNamespacePath` 会重新走一遍 `cachedNamespacePath`，命中缓存就直接用，未命中才做 `preprocessNamespacePath`。

### `RangeVar` 的几个标志

`RangeVarGetRelidExtended` 的 `flags` 位包括 `RVR_MISSING_OK`（找不到时不报错而返回 InvalidOid）、`RVR_NOWAIT`、`RVR_SKIP_LOCKED`（后两者用于不等待的加锁，DROP/ALTER 之类会用到）。`callback` 的类型是 `RangeVarCallbackForDropRelation` 一类，在取锁前被调用（因此可以在锁之前检查权限、或在需要时先取别的锁）。这些标志与回调一起构成了「按名字找对象并安全地锁住」的通用接口。

## 机制是什么



未限定关系名不是一个固定 OID：`RelnameGetRelid` 按当前 `activeSearchPath` 的顺序逐个 namespace 查 `pg_class`，第一个同名 relation 赢得解析；`RangeVarGetRelidExtended` 负责把 SQL parser 产生的 `RangeVar` 路由到该查找，并在需要时对目标 relation 加锁、处理“查找过程中并发 DDL 改名/替换”的重试。若名字显式带 schema，则必须精确解析该 schema；调用 `LookupExplicitNamespace` 会先看 `pg_namespace`，再检查当前用户对 schema 的 `USAGE` 权限并调用 namespace search hook。

创建目标的路由规则不完全等于对象查找规则：`LookupCreationNamespace` 对普通 schema 检查 `CREATE`，对 `pg_temp` 别名可按需初始化本 backend 的临时 schema；未限定 CREATE 则使用 search_path 的第一个可创建 namespace（或延迟待建的临时 schema）。search_path 本身被缓存为 OID 路径：按 `(namespace_search_path 字符串, roleid)` 键缓存解析后的候选列表与权限结果，再加入隐式 `pg_catalog`、当前 backend 的 `pg_temp`，过滤重复项并经 hook 决定最终顺序。

本页负责“名字 -> namespace/OID”以及 search_path 展开，不负责对象权限 ACL 的通用判断/属主逻辑（见权限页），也不负责 syscache 如何存取 `pg_namespace`/`pg_class` 元组。

为什么 `search_path` 要展开并缓存，而不是每次查都现算？因为解析名字是热路径：一条 SQL 里可能有很多对象引用，每次都要按名字读 GUC 字符串、拆逗号、查每个 schema 的 OID 与权限、处理 `$user`/`pg_temp` 别名、插入隐式项 —— 代价很高。所以代码把它展开成一串 OID（也把权限过滤的结果包含进去），并且以 `(search_path 字符串, roleid)` 为键缓存。只有当 GUC 字符串或当前角色变了，或者因为 hook 必须每次重算时，才会重新展开。另一个微妙点是 `firstNS`：显式路径的第一个 namespace 被单独记下来供「未限定名字的 CREATE」使用；如果没有这个字段，默认创建位置可能错误地落到隐式的 `pg_catalog` 或 `pg_temp` 上。

为什么 `search_path` 要展开并缓存，而不是每次查都现算？因为解析名字是热路径：一条 SQL 里可能有很多对象引用，每次都要按名字读 GUC 字符串、拆逗号、查每个 schema 的 OID 与权限、处理 `$user`/`pg_temp` 别名、插入隐式项 —— 代价很高。所以代码把它展开成一串 OID（也把权限过滤的结果包含进去），并且以 `(search_path 字符串, roleid)` 为键缓存。只有当 GUC 字符串或当前角色变了，或者因为 hook 必须每次重算时，才会重新展开。另一个微妙点是 `firstNS`：显式路径的第一个 namespace 被单独记下来供「未限定名字的 CREATE」使用；如果没有这个字段，默认创建位置可能错误地落到隐式的 `pg_catalog` 或 `pg_temp` 上。

把这三个层面合起来，命名解析的机制可以概括成：**路径展开（带权限过滤与隐式项）→ 按路径顺序（或按显式 schema）查找 → 对结果加锁并校验稳定性**。创建则是同一套路径基础设施上的另一条规则：取显式的第一个可创建位置并检查 CREATE 权限。

## 怎么实现的



1. `recomputeNamespacePath` 若 `baseSearchPathValid` 且 `namespaceUser == GetUserId()` 就直接返回，否则以当前 GUC `namespace_search_path` 和 role ID 调 `cachedNamespacePath`。缓存未命中时 `preprocessNamespacePath` 拆分逗号列表，把普通 schema 名查成 OID，只有 `USAGE` 通过的才保留；`$user` 替换为当前 role 同名 schema；`pg_temp` 替换本 session temp namespace，不存在且处于首位时记录 `temp_missing`。
2. `finalNamespacePath` 去重、逐个调用 `InvokeNamespaceSearchHook(namespaceId, false)`；记录显式路径第一个 namespace 作为 `firstNS`（供默认创建 namespace 使用），再把不在显式路径中的 `pg_catalog` 和本 backend temp namespace 前置加入最终搜索路径。若存在 `object_access_hook`，最终路径每次都重算，因为 hook 可能改变可见顺序。
3. `RangeVarGetRelidExtended` 先拒绝 catalogname 不是当前数据库的跨库引用；带 `RELPERSISTENCE_TEMP` 时要求 current temp namespace 已初始化，显式 schema 若不是该 temp namespace 就报错；一般显式 schema 走 `LookupExplicitNamespace`，未限定名走 `RelnameGetRelid`，它按 `activeSearchPath` 顺序返回首个命中 OID。
4. `RangeVarGetRelidExtended` 在查找前记录 `SharedInvalidMessageCounter`。如请求锁且结果有效，先对刚解析出的 OID 加锁（NOWAIT/SKIP_LOCKED 则走条件锁）；若锁过程中处理了失效消息，再按名字重查一次。重查得到同 OID 即答案稳定；若 OID 改变就解锁旧 OID 并对新结果重试，避免名称刚被并发 DDL 替换时锁错对象。`NoLock` 路径明确接受可能变化并返回首次答案。
5. 查不到且 `RVR_MISSING_OK` 未设时返回 InvalidOid 并报 undefined relation；若 missing-ok，同样仍处理 pending invalidation，以清理负 catcache 条目。callback 在取得 relation lock 之前执行，所以可在锁前检查调用者权限或获取其他锁；如果 OID 因并发 DDL 改变，callback 会对新 OID 再执行。
6. `LookupCreationNamespace` 对 `pg_temp` 调 `AccessTempTableNamespace(false)` 后返回临时 schema；普通名称用 `get_namespace_oid` 并检查 `ACL_CREATE`。调用该路径可能创建或清理临时 namespace，并推进 command counter。`LookupExplicitNamespace` 则区别地检查 `ACL_USAGE`；对象查找与对象创建因此使用不同权限。
7. `AccessTempTableNamespace` 记录当前事务访问了临时 schema；创建前检查数据库 `ACL_CREATE_TEMP`，拒绝 recovery 与 parallel worker，按 `pg_temp_<procno>` 创建或清理当前后端 namespace，并建立相应 toast-temp schema；设置 `MyProc->tempNamespaceId` 防止别的后端并发清除正在使用的临时对象。

实现里有几处专门的保护与细节。**`temp_missing`**：当 `search_path` 的第一个显式项是 `pg_temp` 而本会话还没有临时 schema 时，不能立刻创建（可能只是查询，用户并无权创建临时表），于是记录一个「缺失」标记，等真正需要访问临时 schema 时才创建。**`temp namespace` 的防并发清除**：`AccessTempTableNamespace` 会设置 `MyProc->tempNamespaceId`，因为临时 schema 是在 backend 退出时统一清理的，若另一个 backend 在它仍被使用时清理就会破坏它 —— 这个字段让清理方知道有人在用。**`SharedInvalidMessageCounter`**：解析名字前记下当前已处理的失效消息计数，加锁后比较是否变化；变化了就要重查名字，因为名字到 OID 的映射可能已经过时。**hook 的顺序**：`InvokeNamespaceSearchHook` 在 `finalNamespacePath` 阶段被调用，而 `InvokeNamespaceSearchHook` 也可用于显式 schema 的校验。

实现里有几处专门的保护与细节。**`temp_missing`**：当 `search_path` 的第一个显式项是 `pg_temp` 而本会话还没有临时 schema 时，不能立刻创建（可能只是查询，用户并无权创建临时表），于是记录一个「缺失」标记，等真正需要访问临时 schema 时才创建。**`temp namespace` 的防并发清除**：`AccessTempTableNamespace` 会设置 `MyProc->tempNamespaceId`，因为临时 schema 是在 backend 退出时统一清理的，若另一个 backend 在它仍被使用时清理就会破坏它 —— 这个字段让清理方知道有人在用。**`SharedInvalidMessageCounter`**：解析名字前记下当前已处理的失效消息计数，加锁后比较是否变化；变化了就要重查名字，因为名字到 OID 的映射可能已经过时。**hook 的顺序**：`InvokeNamespaceSearchHook` 在 `finalNamespacePath` 阶段被调用，而 `InvokeNamespaceSearchHook` 也可用于显式 schema 的校验。

实现里对「创建」的另一处细节是 `RangeVarGetAndCheckCreationNamespace`（由它调用 `LookupCreationNamespace`，并可按需传出已解析的 namespace OID 与是否覆盖了已有对象等）。临时 schema 的生命周期也在 `namespace.c` 里：`AccessTempTableNamespace` 负责建立与记录，backend 退出时由 `RemoveTempRelations`/`AtEOXact_Namespace` 一类函数清理。这些函数与 `pg_namespace` 的缓存（syscache）协作，但真正的「名字 → OID」决策在 namespace.c 中完成。

## 一次操作里数据怎么变



看 `SELECT * FROM orders` 的解析过程。

首先，解析器已经把 `orders` 变成一个 `RangeVar`（`schemaname` 为空）。分析阶段在需要把它变成 OID 时调用 `RangeVarGetRelidExtended(rv, lockmode, flags, ...)`。它先检查 `catalogname` 是否为空或等于当前库。因为名字未限定，它调用 `RelnameGetRelid("orders")`：后者遍历当前的 `activeSearchPath` —— 假设依次是 `[pg_catalog, 我的schema, public, pg_temp_3]`（顺序来自 search_path 的展开与隐式项插入）。对每个 namespace，它查 `pg_class` 的 `(relname, relnamespace)` 索引（通常经由 syscache 的 `RELNAMENSP` 命中直接返回），第一个找到 `orders` 的 schema 比如是 `public`，于是得到它的 OID。

接着，如果调用者要求加锁（比如 `AccessShareLock`），`RangeVarGetRelidExtended` 会在解析前记录 `SharedInvalidMessageCounter`，然后对刚解析出的 OID 加锁。加锁过程中如果处理了失效消息（说明有并发的 DDL 改了目录），它会按名字重新解析一次：若重查得到的 OID 与刚才相同，说明名字到 OID 的映射是稳定的，继续；若不同，说明对象在这期间被替换/重建，于是解锁旧 OID、对新 OID 重试。最后把 `orders` 的表 OID 返回给调用者。整个过程里，`search_path` 的展开结果本身是缓存的 —— 只有当 GUC 字符串或当前角色变了，才会重跑 `recomputeNamespacePath`。

如果调用的是 `CREATE TABLE orders`，则会用 `LookupCreationNamespace`：它取的是 search_path **显式列表**中的第一个可创建的 namespace（而不是最终搜索列表的第一项，因为后者可能把隐式的 `pg_catalog`/`pg_temp` 放在前面），并检查该 schema 上的 `CREATE` 权限；若目标是 `pg_temp` 且尚未建立，它会调 `AccessTempTableNamespace` 创建本会话的临时 schema（并检查数据库级的 `ACL_CREATE_TEMP`）。

再补一个「创建」的例子。执行 `CREATE TABLE t (id int)` 时，`DefineRelation` 需要确定目标 namespace：它调用 `RangeVarGetCreationNamespace`（内部走 `LookupCreationNamespace`）。没有指定 schema 时，使用 `activeCreationNamespace`（来自显式路径的第一个），检查在该 schema 上的 CREATE 权限；如果 `search_path` 的第一项是 `pg_temp` 且本会话尚未有临时 schema，就调用 `AccessTempTableNamespace` 来创建它（这会使 `MyProc->tempNamespaceId` 被设置，并可能推进命令计数器）。获得 namespace OID 后，表就建在那里。若 `DefineRelation` 之后还需要引用这个新表（例如建索引、授权），它会通过 OID 直接操作，而不再按名字解析。

整个解析过程中，真正读磁盘的次数取决于 syscache 是否命中；而 search_path 的展开只在 GUC 或角色变化时才重新进行。

## 边界与常见误解


- **误解：未限定名总是解析到 `public`。** 不是，它按 `search_path` 展开后的顺序逐个 schema 查找，第一个同名对象胜出。`public` 只是默认路径中的一项。
- **误解：`search_path` 就是一个字面上的列表，原样使用。** 展开时会按用户对每个 schema 的 `USAGE` 权限过滤、替换 `$user` 与 `pg_temp` 别名、插入隐式的 `pg_catalog` 与临时 schema、去重并调用 namespace search hook。
- **误解：创建对象和查找对象用同一套权限。** 查找（解析）用 `USAGE` 权限；创建用 `CREATE` 权限（`pg_temp` 还涉及数据库级的 `ACL_CREATE_TEMP`）。这不是笔误，是刻意把「能访问 schema」与「能在其中创建对象」分开。
- **误解：名字解析出来的 OID 在整个语句期间一定稳定。** 只有走到加锁并检查失效消息的那条路径才保证；`NoLock` 的调用明确接受名字可能已经变化。
- **误解：`pg_catalog` 永远排在最前。** 只有在它不在显式 `search_path` 里且没有 hook 改变时，才会被隐式前置；用户显式写了它的位置，就按用户的位置。
- **边界**：本页只负责「名字 → namespace/OID」以及 `search_path` 的展开。对象权限的通用判断与属主逻辑在权限页；`pg_namespace`、`pg_class` 元组如何被 syscache 存取在 syscache 页。
- **误解：`pg_temp` 是一个固定的 schema。** 它是对本会话临时 schema 的别名，真实名字是 `pg_temp_<procno>` 这样的每 backend 一个的 schema，并且是惰性创建的。
- **误解：`search_path` 中的 `$user` 若对应 schema 不存在会报错。** 不会；不存在的 `$user` 项会被直接忽略。

## 关键取舍

- 源码事实：`RangeVarGetRelidExtended` 在加锁前解析名称、锁 OID 后对比失效消息计数，必要时重查并改锁新 OID；`NoLock` 时不做这轮稳定性检查。架构推论：把“名字稳定”绑定到 relation lock 与失效处理，常见有锁操作可得到稳定对象；无锁调用者必须接受答案变化，若所有调用都强行加锁会增加无意义锁开销并与已持锁调用者形成锁顺序问题。
- 源码事实：search_path preprocess 阶段对普通 schema 过滤 `USAGE`，再将隐式 `pg_catalog` 与 session `pg_temp` 前置；创建 namespace 使用显式路径第一个元素，而不一定是搜索列表中的首个隐式项。架构推论：对象解析与默认 CREATE 目标被拆成两个结果，避免把隐式搜索目录误当成用户选择的创建位置；若共用一个列表首项，默认建表可能落入系统目录或临时目录。
- 源码事实：`LookupExplicitNamespace` 检查 `USAGE`，`LookupCreationNamespace` 检查 `CREATE`，`LookupCreationNamespace` 还会初始化 `pg_temp`。架构推论：把“可以解析/访问 schema”与“可以在 schema 里创建对象”分开，防止只拥有一个权限就同时获得另一个权限；把它们合并会导致读权限被错误提升为建对象权限。
- 源码事实：search_path cache entry 以路径字符串和 roleid 为索引，缓存 OID 列表、finalPath、首个可创建 schema 与 temp-missing 标志；hook 存在时重算 finalPath。架构推论：缓存减少反复 catalog lookup 与 ACL 查询，但把 role 和 hook 也纳入语义一致性条件；若只缓存字符串，role 切换后会沿用前用户权限过滤结果。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/catalog/namespace.c` | `RangeVarGetRelidExtended` | 执行 RangeVar 路由、显式/隐式 namespace 选择、可选 callback 与 relation-lock 后失效重查。 |
| `src/backend/catalog/namespace.c` | `LookupCreationNamespace` | 为 CREATE 选定 schema 并检查 CREATE 权限，支持按需初始化 `pg_temp`。 |
| `src/backend/catalog/namespace.c` | `recomputeNamespacePath` | 从 `(search_path, role)` 缓存取最终 OID 搜索路径与默认创建 namespace，更新 active generation。 |

- `src/backend/catalog/namespace.c`：`recomputeNamespacePath`、`cachedNamespacePath`、`preprocessNamespacePath`、`finalNamespacePath`、`RelnameGetRelid`、`RangeVarGetRelidExtended`、`RangeVarGetRelid`、`LookupExplicitNamespace`、`LookupCreationNamespace`、`AccessTempTableNamespace`、`get_namespace_oid`。
- `src/include/catalog/namespace.h`：命名解析的接口声明与 `RangeVarGetRelid` 相关标志。
- `src/include/catalog/namespace.h` 中 `SearchPathCache` 相关声明（OID 路径的缓存）。

- `src/backend/catalog/namespace.c`：`recomputeNamespacePath`、`cachedNamespacePath`、`preprocessNamespacePath`、`finalNamespacePath`、`RelnameGetRelid`、`RangeVarGetRelidExtended`、`RangeVarGetRelid`、`LookupExplicitNamespace`、`LookupCreationNamespace`、`AccessTempTableNamespace`、`get_namespace_oid`。
- `src/include/catalog/namespace.h`：命名解析的接口声明与 `RangeVarGetRelid` 相关标志。
- `src/include/catalog/namespace.h` 中 `SearchPathCache` 相关声明（OID 路径的缓存）。

- `src/backend/catalog/namespace.c`：`AccessTempTableNamespace`、`RangeVarGetCreationNamespace`、`RangeVarGetAndCheckCreationNamespace`、`RemoveTempRelations`。

## 与主核 / AI 的关系


主核的多模态对象定位不使用 PostgreSQL schema/search_path 的名称遮蔽规则。可借鉴把名字解析结果绑定调用身份、把“读/使用 namespace”与“创建对象”权限拆开；不要把 search_path 当成主核的对象发现路径。

命名解析看起来只是「找一张表」，但它牵涉到 SQL 的可见性规则（search_path）、权限（USAGE/CREATE）、并发 DDL 下的名字稳定性（加锁 + 失效计数重试）以及临时 schema 的生命周期。理解这些，才能明白为什么 PostgreSQL 里「同名对象」的行为有时出乎意料（比如临时表遮蔽持久表、`pg_catalog` 的隐式优先、只读用户可能能看到某个 schema 却无法在其中建表）。对自研内核的启发是：名字到对象的解析应明确区分「查找」与「创建」，并把权限过滤做成路径展开的一部分而不是事后检查。

## 参考


- [PostgreSQL 文档：模式与搜索路径](https://www.postgresql.org/docs/current/ddl-schemas.html) —— 说明 schema namespace、search_path 与对象名解析规则。
- [PostgreSQL 文档：客户端连接默认值](https://www.postgresql.org/docs/current/runtime-config-client.html) —— 说明 search_path 参数及其配置入口。
- [PostgreSQL 官方源码：namespace 解析实现](https://github.com/postgres/postgres/blob/master/src/backend/catalog/namespace.c) —— 支撑名称解析、search_path cache 与 temp namespace 路由。

- [PostgreSQL 源码：namespace.c](https://github.com/postgres/postgres/blob/master/src/backend/catalog/namespace.c)
- [PostgreSQL 文档：search_path](https://www.postgresql.org/docs/current/runtime-config-client.html)
- [PostgreSQL 文档：模式（schema）](https://www.postgresql.org/docs/current/ddl-schemas.html)

