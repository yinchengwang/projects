---
project: redis
feature: hash-type
page_type: feature
schema_version: 2
refs:
  - path: src/t_hash.c
    symbols: [hashTypeSet, hashTypeGetValue, hashTypeDelete, hashTypeLength, hashTypeTryConversion, hashTypeInitIterator]
---

# 哈希类型

<figure class="wiki-viz" data-viz="redis-f03-hash-type" data-kind="flow-chart" data-title="# 哈希类型"></figure>

## 一句话职责

`src/t_hash.c` 负责哈希类型的字段级语义：写入字段、取值、删字段、算长度、迭代字段，并在字段变多或值变大时把紧凑编码升级为通用编码。

## 先讲个场景


一个哈希键 `user:1` 一开始是一个小 listpack：`HSET user:1 name alice age 30` 把字段与值成对追加进一块紧凑内存。当字段越来越多（超过 `hash-max-listpack-entries`，默认 512）或者某个值太长（超过 `hash-max-listpack-value`，默认 64 字节），对象在写入之前就被转换成真正的哈希表 HT。如果给它挂了字段级过期——`HEXPIRE user:1 60 FIELDS 1 age`——那么编码还会多出一种 `LISTPACK_EX`（字段、值、TTL 三元组）或 HT 上的 `HashEntry` 附带过期时间。字段的过期时间到点了：主库的读路径会在取到过期字段时把它惰性删除、发 `hexpired` 子键通知、并把删除传播给副本；副本则只把这个字段当成不存在，不删除，等主库的 `HDEL` 到达。还有模板编码 `TMPL_LP`/`TMPL_ARRAY`：很多键共享同一份字段名（例如 `HSET` 批量导入、`HIMPORT` 场景），字段名只存一份，值各自一份。

一个哈希键 `user:1` 一开始是一个小 listpack：`HSET user:1 name alice age 30` 把字段与值成对追加进一块紧凑内存。当字段越来越多（超过 `hash-max-listpack-entries`，默认 512）或者某个值太长（超过 `hash-max-listpack-value`，默认 64 字节），对象在写入时就被转换成真正的哈希表 HT。如果给它挂了字段级过期——`HEXPIRE user:1 60 FIELDS 1 age`——那么编码还会多出一种 `LISTPACK_EX`（字段、值、TTL 三元组）或 HT 上的 `HashEntry` 附带过期时间。字段的过期时间到点了：主库的读路径会在取到过期字段时把它惰性删除、发 `hexpired` 子键通知、并把删除传播给副本；副本则只把这个字段当成不存在，不删除，等主库的 `HDEL` 到达。还有模板编码 `TMPL_LP`/`TMPL_ARRAY`：很多键共享同一份字段名（例如 `HSET` 批量导入、`HIMPORT` 场景），字段名只存一份，值各自一份。这些表示之间的切换全部集中在 `hashTypeTryConversion` 和一个大的 `hashTypeSet` 分派函数里。

## 数据结构长什么样




### 五种编码的载体

`LISTPACK` 的 `o->ptr` 就是一块 listpack（`field0,value0,field1,value1,...`），字段查找用 `lpFind(..., 1)`（步长 1），删除用 `lpDeleteRangeWithEntry(lp, &fptr, 2)`。`LISTPACK_EX` 的 `o->ptr` 指向 `listpackEx` 结构：前面有元数据头（`meta` 里含 `trash` 等字段），后面跟着一块 listpack，每个条目是三元组 `field,value,ttl`——查找步长 2，TTL 为 `HASH_LP_NO_TTL`（0）表示未设。`HT` 的 `o->ptr` 是 `dict`，它的 key 不是 sds 而是 `HashEntry`（字段名 + 值 + 可选的 `ExpireMeta`，由 `hEntryCreate`/`hEntryUpdate`/`hEntryGetExpiry` 等操作），过期时间挂在哈希私有的 `ebuckets` 上（`htMetadataEx` 的 `elemExpires`）。`TMPL_LP` 的 `o->ptr` 是一块 listpack，**首项是模板 ID**（所以 `hashTypeLength` 是 `lpLength - 1`），后面每一项是一个值；字段名从共享的 `hashTemplate` 里按顺序取。`TMPL_ARRAY` 的 `o->ptr` 是 `hashTemplateArray`：`sds *values` 数组（`field_count` 个）加 `alloc_size`。`hashTypeIterator` 按编码持有 `fptr`/`vptr`/`tptr` 或 `dictIterator` 或 `field_index`，`hashTypeNext` 按编码推进。模板由全局模板注册表管理（`hashTemplate` 带 `key_refcount` 与 `mem_size`）。

### 五种编码的载体与阈值常量

`LISTPACK` 的 `o->ptr` 就是一块 listpack（`field0, value0, field1, value1, ...` 交替排列），字段查找用 `lpFind(..., 1)`（步长 1），删除用 `lpDeleteRangeWithEntry(lp, &fptr, 2)` 一次删两项。`LISTPACK_EX` 的 `o->ptr` 指向 `listpackEx` 结构：前面是元数据头（`meta` 字段里含 `trash` 等），后面跟着一块 listpack，每个条目是三元组 `field, value, ttl`——查找步长是 2，TTL 值为 `HASH_LP_NO_TTL`（0）表示未设过期。`HT` 的 `o->ptr` 是 `dict`，它的 key 不是 sds 而是 `HashEntry`（字段名 + 值 + 可选的 `ExpireMeta`，由 `hEntryCreate`/`hEntryUpdate`/`hEntryGetExpiry`/`hEntryHasExpiry` 操作）；过期时间挂在哈希私有的 `ebuckets` 上（`htMetadataEx` 的 `elemExpires`，桶类型 `hashFieldExpireBucketsType`），并通过 `htGetMetadataSize` 记入分配大小。`TMPL_LP` 的 `o->ptr` 是一块 listpack，**首项是模板 ID**（所以 `hashTypeLength` 是 `lpLength - 1`），后面每一项是一个值；字段名从共享的 `hashTemplate` 里按顺序取。`TMPL_ARRAY` 的 `o->ptr` 是 `hashTemplateArray`：`sds *values` 数组（`field_count` 个）加 `alloc_size`。`hashTypeIterator` 按编码持有 `fptr`/`vptr`/`tptr` 或 `dictIterator di` 或 `field_index`，外加缓存的 `expire_time` 与 `tmpl`；`hashTypeNext` 按编码推进。模板由全局模板注册表管理（`hashTemplate` 带 `key_refcount` 与 `mem_size`，`hashTemplatePerKeyMemoryShare` 只用于 MEMORY USAGE，不并入 `kvobjAllocSize`——注释解释了原因：那样会随别的键增删漂移）。阈值常量在 `server` 结构里：`hash_max_listpack_entries`（512）、`hash_max_listpack_value`（64）、`hash_min_template_entries`（0）、`hash_max_template_entries`；写标志 `HASH_SET_TAKE_FIELD (1<<0)`、`HASH_SET_TAKE_VALUE (1<<1)`、`HASH_SET_KEEP_TTL (1<<2)`、`HASH_SET_NO_TEMPLATE_CONVERT (1<<3)`。

### HashEntry 与 listpackEx 的字段

`HashEntry` 是 HT 编码里的「键」：`field`（sds 字段名）、`value`（sds 值）与可选的过期元数据。`hEntryCreate(field, value, flags, &usable)` 创建一个新 entry（`flags` 里可带 `ENTRY_TAKE_VALUE` 表示接管值的所有权，不复制），`hEntryUpdate(hOldEntry, value, newEntryFlags, &usableDiff)` 就地改值（若需要则会 realloc，所以旧指针可能失效）、`hEntryGetExpiry` 取过期时间、`hEntryHasExpiry` 判断是否挂有 `ExpireMeta`、`hfieldPersist(o, entry)` 把字段从哈希私有 ebuckets 摘掉（`EB_EXPIRE_TIME_INVALID` 表示无过期）。`listpackEx` 结构的前部是 `ExpireMeta meta`（含 `trash` 等字段，用于全局字段过期扫描结构 estore 的登记与回收）加 `unsigned char *lp` 指针；三元组里的第三个元素用整数编码存储绝对过期时间。`HashTypeSetEx`（`hashTypeSetExInit` 初始化）携带 `key`、`hashObj`、`db`、`client`、`expireSetCond`（`HFE_NX/XX/GT/LT` 条件）、`minExpireFields` 等字段，用于在一批「设过期」操作中统一维护最小过期时间跟踪。`hashTypeIsFieldsWithExpire(o)` 判断哈希是否有任何字段带过期：`LISTPACK`/`TMPL_*` 一律返回 0，`LISTPACK_EX` 看 `listpackExGetMinExpire(o)` 是否有效，`HT` 看 `ebGetTotalItems(meta->elemExpires, ...)` 是否非零。

### 两个辅助结构：estore 与 fieldvec

带字段级过期的哈希除了对象内部的元数据（`listpackEx.meta` 或 `htMetadataEx.expireMeta`），还在数据库级有一个登记：每个库一个 `subexpires`（estore），哈希对象在其中有桶位记录，供后台的主动过期扫描遍历。`estoreRemove(db->subexpires, getKeySlot(key), o)` 在哈希的最后一个带 TTL 的字段被删掉时把它从全局 HFE 数据结构里摘掉（`hdelCommand` 里 `if (isHFE && hashTypeIsFieldsWithExpire(o) == 0)` 就是这一分支）。`estoreAdd` 在设置过期时登记。后台的主动过期通过每个 bucket 的 `ebExpireDryRun` / `ebGetNextTimeToExpire` 与 `hashTypeExpireIfNeeded` 遍历过期字段。另一个结构是 `fieldvec`：命令层用 `fieldvecInit` / `vecPush` / `vecData` / `vecSize` / `vecRelease` 收集本次被修改或被删除的字段名，供 `notifyKeyspaceEventWithSubkeys(..., 字段数组, 数量)` 发出「带字段列表的子键通知」——`HSET`、`HDEL`、`HEXPIRE` 都用它；没有变化的命令（`HGET`）不发。

## 机制是什么



哈希类型是「字段名 → 值」的映射。命令层对外只有一套语义（HSET/HGET/HDEL/HLEN/HSCAN/HGETALL），内部却有多套表示：

- **listpack**：字段与值交替排在一个紧凑数组里，适合字段少、值短的哈希。
- **listpack_ex**：在 listpack 的「字段、值」二元组后面多挂一个**字段级过期时间**槽位，变成三元组。
- **HT**：真正的哈希表（dict），字段多或值长时使用。
- **TMPL_LP / TMPL_ARRAY**：模板编码——多个键共享同一份字段名副本，值各存一份。

哈希类型还支持**字段级 TTL**（HEXPIRE/HPERSIST 族），这是它比普通 KV 更复杂的地方：过期时间挂在字段上而不是键上，因此需要一套独立于键空间过期机制的元数据（listpack_ex 的第三个槽位、HT 的 `ebuckets`）。

底层 dict 的实现属于 E 组（e01 页），键空间的读写与删除属于 C 组（c01/c02 页），本页都不重复。

### 为什么要有五种编码

哈希有两种典型访问模式：字段少、值短（例如一个对象的几个属性）时，用一块连续内存的 listpack 最省；字段多时，线性扫描找字段的 O(n) 不可接受，必须换成 dict 的 O(1) 哈希查找。第三种 `LISTPACK_EX` 是为字段级过期加的：每个字段多一个 TTL 槽位，只在需要时使用，避免所有哈希都背上 TTL 数组。第四、五种模板编码是反过来的思路：如果很多键的字段名相同（批量导入、固定 schema），把字段名抽出来共享一份，值各自存一份，键级内存大幅下降——代价是多一次间接（按字段下标取），且模板本身有引用计数与全局注册表。`hashTypeTryConversion` 在写入前用「本次要加的字段数、每个值的长度、累计字节」三个判据决定要不要升级，把判据集中在一个函数里，命令层不用自己算。

### 为什么要有五种编码

哈希有两种典型访问模式：字段少、值短（例如一个对象的几个属性）时，用一块连续内存的 listpack 最省；字段多时，线性扫描找字段的 O(n) 不可接受，必须换成 dict 的 O(1) 哈希查找。第三种 `LISTPACK_EX` 是为字段级过期加的：每个字段多一个 TTL 槽位，只在需要时使用，避免所有哈希都背上 TTL 数组。第四、五种模板编码是反过来的思路：如果很多键的字段名相同（批量导入、固定 schema），把字段名抽出来共享一份，值各自存一份，键级内存大幅下降——代价是多一次间接（按字段下标取），且模板本身有引用计数与全局注册表。`hashTypeTryConversion` 在写入前用「本次要加的字段数、每个值的长度、累计字节」三个判据决定要不要升级，把判据集中在一个函数里，命令层不用自己算。转换是「升级不回头」的：`hashTypeTryConversion` 只对紧凑编码检查，一旦成了 HT 或 TMPL_ARRAY 就不再考虑转回 listpack——哈希不像列表那样有收缩滞回，因为它可以在编码转换之外通过 `dictShrinkIfNeeded` 缩容。

## 怎么实现的


**转换判据：`hashTypeTryConversion`。** 它是「要不要换编码」的集中决策点，参数是 `(db, o, argv, start, end)`——`argv` 是即将写入的字段/值数组，`start`/`end` 是其中的范围。

第一步先看当前编码：只有 `OBJ_ENCODING_LISTPACK`、`OBJ_ENCODING_LISTPACK_EX`、`OBJ_ENCODING_TMPL_LP` 三种需要检查，其余（HT、TMPL_ARRAY）**直接返回**。TMPL_LP 的目标编码是 TMPL_ARRAY，其余的目标是 HT。

第二步查**字段数**：`new_fields = (end - start + 1) / 2`——参数是字段/值成对出现的，所以除以 2。若 `new_fields > server.hash_max_listpack_entries` 就 `hashTypeConvert(db, o, OBJ_ENCODING_HT)` 并立刻 `dictExpand(o->ptr, new_fields)` 预扩容哈希表。

第三步查**值长度**：逐个参数遍历，**只统计字符串编码对象**（源码注释：只有字符串编码对象的长度能 O(1) 拿到），若某个长度超过 `server.hash_max_listpack_value` 就转目标编码；否则把长度累加到 `sum`。

第四步查累计字节：`lpSafeToAdd(lp, sum)` 不成立就转目标编码（listpack_ex 编码要先取 `((listpackEx*)o->ptr)->lp` 拿到底层 listpack）。

两个阈值来自配置项，源码默认值在 `src/config.c`：`hash-max-listpack-entries` 默认 **512**，`hash-max-listpack-value` 默认 **64**。

**写入：`hashTypeSet`。** 按编码分派，标志位用 `HASH_SET_*` 一族表达：

- **listpack**：`lpFind` 以步长 1 找字段。找到就 `lpReplace` 替换值并置 `update = 1`；没找到就 `lpBatchAppend` 一次追加 field/value 两项。追加之后若 `hashTypeLength(o, 0) > server.hash_max_listpack_entries`，就地 `hashTypeConvert(db, o, OBJ_ENCODING_HT)`。
- **listpack_ex**：找字段的步长是 2（因为多了 TTL 槽位）。替换时若旧字段带 TTL 且调用方没给 `HASH_SET_KEEP_TTL`，就调 `listpackExUpdateExpiry(o, field, fptr, vptr, HASH_LP_NO_TTL)` 把 TTL 清掉（`HASH_LP_NO_TTL` 在 `src/t_hash.c` 里定义为 0）；新字段走 `listpackExAddNew`。
- **HT**：`dictFindLink` 一次拿到桶与链接。字段不存在 → `hEntryCreate` 后 `dictSetKeyAtLink(ht, hNewEntry, &bucket, 1)`；字段已存在 → 先 `hfieldPersist(o, hOldEntry)` 把旧 TTL 从哈希私有的 ebuckets 里摘掉（源码注释给的理由：必须先摘，因为接下来的 `hEntryUpdate` 可能重分配并释放这个 entry），再 `hEntryUpdate`；若 entry 被重分配过则用 `dictSetKeyAtLink` 把 dict 的 key 换成新 entry；只有调用方要求 `HASH_SET_KEEP_TTL` 时才把旧 TTL 重新 `ebAdd` 回 ebuckets。
- **模板编码**：用 `hashTemplateFieldIndex` 查字段在模板里的下标。已存在 → `hashTypeTmplWriteValueAt` 原地改值；不存在 → `hashTypeTmplAddFields` 把它并进模板。

函数收尾先按 `HASH_SET_TAKE_FIELD`/`HASH_SET_TAKE_VALUE` 释放没被接管的 SDS，然后做一次**自动转模板**：若没设 `HASH_SET_NO_TEMPLATE_CONVERT`（该标志用于「一次加 N 个字段」的场景，避免每加一个字段就重建一次模板）且 `server.hash_min_template_entries > 0`，就调 `hashTypeTryConvertToTemplate(o, server.hash_min_template_entries, server.hash_max_template_entries, NULL)`。`hash-min-template-entries` 默认 **0**，即默认关闭。

**取值：`hashTypeGetValue`。** 返回值是 `GetFieldRes` 枚举：`GETF_OK`、`GETF_NOT_FOUND`、`GETF_EXPIRED`、`GETF_EXPIRED_HASH`。按编码分派取到字段值后，还有一段**过期处理**是本页最需要点名的地方：

- 若 `server.allow_access_expired` 为真，或字段的过期时间还没到，或带了 `HFE_LAZY_ACCESS_EXPIRED` 标志 → 直接返回 `GETF_OK`。
- 副本上（`server.masterhost` 为真）：带 `CLIENT_MASTER` 标志的客户端（数据导入用的假主客户端）视为有效；普通用户客户端则**当作已过期但不删除**，返回 `GETF_EXPIRED`——源码注释说明副本不能按自己的时钟删字段。
- 载入中（`server.loading`）、或带 `HFE_LAZY_AVOID_FIELD_DEL`、或处于 `PAUSE_ACTION_EXPIRE` 暂停状态 → 返回 `GETF_EXPIRED` 且不删。
- 其余情况走**惰性删除**：`hashTypeDelete(o, field)` 删字段、`propagateHashFieldDeletion(db, key, field, ...)` 把删除传播出去、`server.stat_expired_subkeys++`，并更新键大小直方图。如果这个字段是哈希里的最后一个字段，哈希本身也会被删除。

**删除：`hashTypeDelete`。** listpack 用 `lpDeleteRangeWithEntry(zl, &fptr, 2)` 一次删掉字段与值两项；listpack_ex 用 `lpDeleteRangeWithEntry(lpt->lp, &fptr, 3)` 连 TTL 槽位一起删三项；HT 走 `dictDelete`（释放交给 `dictEntryDestructor`）；模板编码走 `hashTypeTmplDropFields`。返回 1 表示删掉了，0 表示字段不存在。

**长度：`hashTypeLength(o, subtractExpiredFields)`。** 各编码的元素计数方式不同：listpack 是 `lpLength / 2`；listpack_ex 是 `lpLength / 3`（三元组）；HT 是 `dictSize(d)`；TMPL_LP 是 `lpLength - 1`（源码注释：首项是模板 ID）；TMPL_ARRAY 是 `hta->field_count`。

第二个参数控制要不要**扣掉已过期的字段**。listpack_ex 侧只有在 `lpt->meta.trash == 0` 时才调 `listpackExExpireDryRun(o)` 做一次试算；HT 侧只有在字典已注册进全局 HFE 数据结构（`isDictWithMetaHFE(d)`）且 `meta->expireMeta.trash == 0` 时才用 `ebExpireDryRun` 试算。函数注释直接写明 `subtractExpiredFields=1` 在字段很多时「might be pricy」。

**迭代：`hashTypeInitIterator` / `hashTypeNext`。** 初始化按编码分派：listpack 系把 `fptr`/`vptr`（listpack_ex 还有 `tptr`）置空表示「尚未开始」；HT 用 `dictInitIterator`；模板编码把 `field_index` 置为 -1。`hashTypeNext` 推进游标并返回 `C_OK`/`C_ERR`：listpack 系成对前进（`fptr` 走一步、`vptr` 跟着走），listpack_ex 还要多跳一个 TTL 槽位；HT 走 `dictNext` 并在 `skipExpiredFields` 为真时跳过过期条目；模板编码只递增 `field_index`。函数开头统一处理：`server.allow_access_expired` 为真时把 `skipExpiredFields` 强制置 0。

### 转换、删除与长度逐行

`hashTypeTryConversion`：先取 `tmpl_lp` 标志决定目标编码是 `TMPL_ARRAY` 还是 `HT`；三种紧凑编码之外直接 return；非模板时检查 `new_fields > server.hash_max_listpack_entries`，成立则 `hashTypeConvert(db, o, OBJ_ENCODING_HT)` 后立刻 `dictExpand(o->ptr, new_fields)`；然后对 argv 的每个字符串编码元素取 `sdslen`、超过 `hash_max_listpack_value` 就转、否则累加 `sum`；最后 `lpSafeToAdd(lp, sum)` 不成立则转。`hashTypeDelete` 按编码：listpack `lpDeleteRangeWithEntry(zl, &fptr, 2)`、listpack_ex 3 项、HT `dictDelete`、模板 `hashTypeTmplDropFields`。`hashTypeLength`：`lpLength/2`、`lpLength/3`、`dictSize`、`lpLength - 1`、`hta->field_count`，并在 `subtractExpiredFields` 时按 `trash == 0` 决定是否试算。`hashTypeConvert`（3454）按 `(源编码, 目标编码)` 分派到 `hashTypeConvertListpack`、`hashTypeConvertListpackEx`、`hashTypeConvertTmplLp`、`hashTypeConvertTmplArray` 等。

## 一次操作里数据怎么变



### 一次 HSET 把 listpack 的字段推到阈值

设 `hash-max-listpack-entries = 512`，键 `u` 是一个有 510 个字段的 listpack。执行 `HSET u f1 v1 f2 v2 f3 v3`：`hsetCommand` 先 `hashTypeLookupWriteOrCreate` 得到已有哈希，`hashTypeTryConversion(c->db, kv, c->argv, 2, 7)`：`new_fields = (7 - 2 + 1) / 2 = 3`；`510 + 3 > 512`？代码里实际是 `new_fields`（本次新增的字段数）与阈值比较，而不是「现有 + 新增」——所以此处不触发转换（3 > 512 为假）。接着遍历参数逐个 `hashTypeSet`：`lpFind` 找不到 `f1`，`lpBatchAppend` 追加 `(f1,v1)`；写入后 `hashTypeLength(o, 0) > 512` 的**就地检查**在写完第三个字段后为真（513 > 512），于是 `hashTypeConvert(db, o, OBJ_ENCODING_HT)`——把 listpack 逐对搬进 dict，`o->ptr` 换成 dict、`o->encoding = OBJ_ENCODING_HT`。此后同一次命令循环里的第二、三个字段都是往 HT 里写。函数返回 `created = 3`（三个都是新字段），`keyModified`、`updateKeysizesHist(…, 510, 513)`、`dirty += 3`、`notifyKeyspaceEventWithSubkeys(NOTIFY_HASH, "hset", key, db->id, 字段数组, 3)`。注意这条路径下「升级」发生在**写完之后**（`hashTypeSet` 里的长度检查），而 `hashTypeTryConversion` 里的字段数判断只在单次命令加的字段数本身超过阈值时提前转换。两条判据都保留，各自兜住不同情形。

### 一次 HSET 把 listpack 的字段推到阈值

设 `hash-max-listpack-entries = 512`，键 `u` 是一个有 510 个字段的 listpack。执行 `HSET u f1 v1 f2 v2 f3 v3`：`hsetCommand` 先 `hashTypeLookupWriteOrCreate(c, argv[1])` 得到已有哈希，调 `hashTypeTryConversion(c->db, kv, c->argv, 2, 7)`：`new_fields = (7 - 2 + 1) / 2 = 3`；比较的是 `new_fields > server.hash_max_listpack_entries`（本次命令带来的字段数本身超过 512 才提前转，3 不成立）——此处不触发转换。接着它选择写入分支：`numfields = (argc - 2) / 2 = 3`，`kv->encoding == LISTPACK` 但 `numfields >= 5` 不成立、也不是模板哈希，于是进入逐对循环 `for (i = 2; i < argc; i += 2) created += !hashTypeSet(c->db, kv, argv[i]->ptr, argv[i+1]->ptr, HASH_SET_COPY | HASH_SET_NO_TEMPLATE_CONVERT)`。每个 `hashTypeSet`：`lpFind` 找不到 `f1`，`lpBatchAppend` 追加 `(f1, v1)`，`o->ptr = zl`；然后 `if (hashTypeLength(o, 0) > server.hash_max_listpack_entries)` ——第一次 511、第二次 512、第三次 513 > 512 成立，于是 `hashTypeConvert(db, o, OBJ_ENCODING_HT)` 把 listpack 逐对搬进 dict（`o->ptr` 换成 dict、`o->encoding = OBJ_ENCODING_HT`）。此后同一次命令循环里的字段都往 HT 里写。循环结束调 `hashTypeTryConvertToTemplate(kv, server.hash_min_template_entries, ...)`（默认 0 即关闭，不动作）。函数回 `created = 3`（三个都是新字段）、`keyModified`、`updateKeysizesHist(c->db, OBJ_HASH, 510, 513)`、`dirty += 3`、`notifyKeyspaceEventWithSubkeys(NOTIFY_HASH, "hset", key, db->id, 字段数组, 3)`。两条判据都保留：`hashTypeTryConversion` 的字段数判断只在「单次命令加的字段数本身超过阈值」时提前转换；「写完后超阈值」由 `hashTypeSet` 里的就地检查兜住。

### 一次 HGET 命中已过期字段时的行为

设 `HGET u age`，`u` 是 HT 编码，`age` 的过期时间已经过去（`expireAt < commandTimeSnapshot()`）。`hgetCommand` → `hashTypeGetValueObject(db, o, field, flags, &val, &expireTime, &isHashDeleted)` → `hashTypeGetValue(db, o, field, &vstr, &vlen, &vll, hfeFlags, expiredAt)`：编码是 HT，`hashTypeGetFromHashTable(o, field, &value, expiredAt)` 用 `dictFind` 找到 entry 并取出 `expiredAt`；返回值不是 `GETF_NOT_FOUND`，继续。检查：`allow_access_expired` 为假、`expiredAt < snapshot`、没有 `HFE_LAZY_ACCESS_EXPIRED` 标志——所以不能直接返回。再看 `server.masterhost`：主库为假；`server.cluster_enabled` 假；跳过副本与导入分支。再查 `server.loading`（假）、`HFE_LAZY_AVOID_FIELD_DEL`（没设）、`isPausedActionsWithUpdate(PAUSE_ACTION_EXPIRE)`（假）——都不是，于是走到删除：`serverAssert(hashTypeDelete(o, field) == 1)` 从 dict 里删掉 `age`；`propagateHashFieldDeletion(db, key, field, sdslen(field))` 生成一条删除命令写入传播流；`server.stat_expired_subkeys++`；`updateKeysizesHist(db, OBJ_HASH, l+1, l)` 把直方图从 N+1 改到 N；`length = hashTypeLength(o, 0)` 若不为 0 发 `notifyKeyspaceEventWithSubkeys(NOTIFY_HASH, "hexpired", key, db->id, &field, 1)`；若 length == 0 则发 `del` 通知、`dbDelete(db, key)`、返回 `GETF_EXPIRED_HASH`、`*isHashDeleted = 1`。最后 `keyModified(NULL, db, keyObj, o, ...)`；返回 `GETF_EXPIRED`；`hgetCommand` 看到返回值不是 OK 就回 nil（客户端看不到值）。若是副本：`server.masterhost` 为真且当前客户端不是 `CLIENT_MASTER`，`hashTypeGetValue` 在第 2166 行直接返回 `GETF_EXPIRED`——不删除、不传播、不改直方图，但客户端同样收到 nil，直到主库的 `HDEL` 通过复制到达后再真正删掉。

## 边界与常见误解

1. **「哈希只有 listpack 与 HT 两种编码」——还有 `LISTPACK_EX`；新版本又加了 `TMPL_LP` 与 `TMPL_ARRAY`。** 五种编码在 `hashTypeTryConversion`、`hashTypeSet`、`hashTypeDelete`、`hashTypeLength`、`hashTypeConvert` 里都要各写一段分支。
2. **「转换只看字段数」——不是。** 字段数、单值长度（`hash-max-listpack-value`，默认 64）、累计字节（`lpSafeToAdd`）三个判据；而且只统计 `sdsEncodedObject` 的元素，整型编码对象被跳过。
3. **「`listpack_ex` 与 `listpack` 只差一个槽位」——查找语义不同。** listpack 的 `lpFind` 步长是 1，listpack_ex 是 2（字段、值、TTL 三元组），删除分别删 2 项与 3 项。`hashTypeGetFromListpack` 读 TTL 时 `h = lpNext(lpt->lp, vptr)`，`lpGetIntegerValue(h, &expire)`，为 `HASH_LP_NO_TTL`（0）时不设过期。
4. **「字段的过期与键的过期走同一套机制」——不是。** 字段级 TTL 的元数据挂在哈希对象上：`LISTPACK_EX` 存在第三个槽位，`HT` 存在 `HashEntry` 的 `ExpireMeta` 与哈希私有的 `ebuckets`（`htMetadataEx`）；键的过期仍在键空间层。
5. **「副本上过期的字段会被立即删除」——不会。** `hashTypeGetValue` 在 `server.masterhost` 为真时，对普通用户客户端返回 `GETF_EXPIRED` 但不删除；带 `CLIENT_MASTER` 的导入客户端视为有效；注释写明副本不能按自己的时钟删字段。
6. **「`hashTypeLength` 总是精确」——不是。** 传 `subtractExpiredFields = 1` 时，只在没有待回收垃圾（`meta.trash == 0`）时才做试算（listpack_ex 用 `listpackExExpireDryRun`，HT 用 `ebExpireDryRun`）；否则返回未扣减的计数。函数注释说这种精确计数「might be pricy」。
7. **「HSET 的返回值是成功字段总数」——不是。** 返回的是新建字段的个数 `created`（覆盖已存在字段不计）；`HMSET` 则回 `+OK`。`hashTypeSet` 的返回值反向：**0 表示新增、1 表示更新**。
8. **「HDEL 不会删键」——会。** 删到 `hashTypeLength(o, 0) == 0` 时 `keyremoved = 1`，`dbDeleteSkipKeysizesUpdate` 加上 `del` 通用通知；同时它发的 `hdel` 子键通知列出了实际删掉的字段。
9. **「模板哈希支持字段过期」——不支持。** `hashTypeGetMinExpire` 对 `TMPL_LP`/`TMPL_ARRAY` 直接返回 `EB_EXPIRE_TIME_INVALID`；`hashTypeIsFieldsWithExpire` 对模板与普通 listpack 返回 0。注释说 HFE 会强制先转换离开这些编码。
10. **「HDEL 批量删期间 HT 会不会自己缩容」——不会。** 进入时 `dictPauseAutoResize`，删完若未删空再 `dictResumeAutoResize` + `dictShrinkIfNeeded`。
11. **「HSETEX 的字段过期时间是相对 TTL」——传播时会改写为绝对时间的 `HPEXPIREAT`。** `hexpireGenericCommand` 里若原命令不是 `HPEXPIREAT` 本身，则把第 0 个参数换成 `shared.hpexpireat`、过期时间位置换成绝对毫秒；一个字段都没更新时 `preventCommandPropagation(c)` 不传播。

## 关键取舍


**源码事实：** 转换用**双阈值**——字段数（`hash-max-listpack-entries`，默认 512）与单值长度（`hash-max-listpack-value`，默认 64），而不是单一阈值。**源码事实：** 长度预估只统计字符串编码对象，整数编码的对象被跳过。**源码事实：** HT 路径上「先摘 TTL 再改值」的顺序是注释明确要求的，因为 entry 可能被重分配释放。**源码事实：** 过期字段在**读路径**上被惰性删除并传播删除；副本上不删只标记过期。**源码事实：** `hashTypeLength` 只有在没有待回收垃圾（`trash == 0`）时才做精确的过期扣减，否则返回未扣减的计数。

**架构推论：** 双阈值对应 listpack 的两种不同开销来源——元素个数带来的每项头开销，和长字符串带来的字节膨胀；只用一个阈值会顾此失彼（字段多但值短的哈希用长度阈值卡不住，字段少但值超长的哈希用个数阈值卡不住）。**架构推论：** 惰性删除把「没人读的过期字段」也清掉，不完全依赖后台扫描；代价是读命令变成了有副作用的写命令——要 `server.dirty++`、要传播删除、要发通知，读延迟与复制流量都会上升。**架构推论：** 副本按自己的时钟删字段会造成主从数据分叉，所以副本只标记不删、让主库来删，这是「单一过期权威」原则的落地。**架构推论：** `hashTypeLength` 的「有垃圾就不精确算」是拿精度换开销——它保证计数的 O(1) 路径不被破坏，但代价是同一时刻不同调用方拿到的长度可能不一致。

### 双阈值与「先摘 TTL 再改值」

两个阈值对应 listpack 的两种开销来源：字段数带来每项头的开销，长字符串带来字节膨胀；只用一个阈值会顾此失彼。改值路径上 `hashTypeSet` 的 HT 分支有一个顺序约束：先 `hfieldPersist(o, hOldEntry)` 把旧 TTL 从 ebuckets 摘掉，再 `hEntryUpdate`，因为更新可能重分配并释放旧 entry（注释写明）。若不先摘，ebuckets 里就留下一个指向已释放 entry 的引用；若更新后 entry 换了地址，还要 `dictSetKeyAtLink` 把 dict 的 key 换成新 entry。惰性删除把「没人读的过期字段」也清掉，代价是读命令变成有副作用的写命令（要 `dirty++`、传播删除、发通知）。副本按自己的时钟删字段会造成主从分叉，所以副本只标记不删。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/t_hash.c` | `hashTypeSet` | 字段写入：按编码分派替换/追加/建 entry，处理字段级 TTL 的继承与清除，末尾可自动转模板 |
| `src/t_hash.c` | `hashTypeGetValue` | 字段取值：按编码分派查找，并处理字段级过期的「可访问/惰性删除/只标记」三条路径 |
| `src/t_hash.c` | `hashTypeDelete` | 字段删除：listpack 删两项、listpack_ex 删三项、HT 走 dictDelete、模板走 dropFields |
| `src/t_hash.c` | `hashTypeLength` | 字段计数：各编码的计数方式不同，并可选择是否扣减已过期字段 |
| `src/t_hash.c` | `hashTypeTryConversion` | 紧凑编码是否需要升级的集中判据：字段数、值长度、累计字节三条 |
| `src/t_hash.c` | `hashTypeInitIterator` | 字段迭代器的初始化：按编码准备各自的游标状态 |

### 符号与文件对应

- `src/t_hash.c`：`hashTypeTryConversion`（1969）、`hashTypeGetFromListpack`（2013）、`hashTypeGetFromHashTable`（2066）、`hashTypeGetValue`（2100）、`hashTypeGetValueObject`（2224）、`hashTypeExists`（2266）、`hashTypeSet`（2307）、`hashTypeSetExpiryHT`（2485）、`hashTypeSetExInit`（2621）、`hashTypeSetExDone`（2667）、`hashTypeDelete`（2709）、`hashTypeLength`（2764）、`hashTypeAllocSize`（2807）、`hashTypeInitIterator`（2843）、`hashTypeNext`（2875）、`hashTypeConvertListpack`（3304）、`hashTypeConvertListpackEx`（3361）、`hashTypeConvert`（3454）、`hashTypeTryConvertToTemplate`（3679）、`hashTypeExpireIfNeeded`（4063）、`hashTypeGetMinExpire`（4093）、`hashTypeIsFieldsWithExpire`（4143）、`hashTypeBuildFreshListpack`（4251）、`hsetCommand`（4294）、`hsetexCommand`（4853）、`hgetCommand`（5184）、`hdelCommand`（5521）、`hgetallCommand`（5765）、`hscanCommand`（5778）、`hexpireGenericCommand`（6594）。
- 标志：`HASH_LP_NO_TTL`（1610）、`HASH_SET_TAKE_FIELD/TAKE_VALUE/KEEP_TTL/NO_TEMPLATE_CONVERT`（2297-2303）、`HFE_EX/PX/EXAT/PXAT/NX/XX/GT/LT`（4679 起）。
- 配置：`hash-max-listpack-entries`（默认 512）、`hash-max-listpack-value`（默认 64）、`hash-min-template-entries`（默认 0）、`hash-max-template-entries`。

## 参考



- [Redis 源码：t_hash.c](https://github.com/redis/redis/blob/unstable/src/t_hash.c)
- [Redis 文档：哈希数据类型](https://redis.io/docs/latest/develop/data-types/hashes/)
- [Redis 命令：HSET](https://redis.io/docs/latest/commands/hset/)
- [Redis 命令：HEXPIRE](https://redis.io/docs/latest/commands/hexpire/)

- [Redis 源码：src/t_hash.c（哈希命令与编码）](https://github.com/redis/redis/blob/unstable/src/t_hash.c)
- [Redis 命令文档：HSET / HGET / HDEL / 哈希命令总览](https://redis.io/docs/latest/commands/hset/)
- [Redis 命令文档：HEXPIRE / HPERSIST 字段级过期](https://redis.io/docs/latest/commands/hexpire/)
- [Redis 配置：hash-max-listpack-entries / hash-max-listpack-value](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)

- [Redis 源码：src/t_hash.c（哈希命令与编码）](https://github.com/redis/redis/blob/unstable/src/t_hash.c)
- [Redis 命令文档：HSET / HGET / HDEL / 哈希命令总览](https://redis.io/docs/latest/commands/hset/)
- [Redis 命令文档：HEXPIRE / HPERSIST 字段级过期](https://redis.io/docs/latest/commands/hexpire/)
- [Redis 配置：hash-max-listpack-entries / hash-max-listpack-value](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)

## 与主核 / AI 的关系

「字段级 TTL 与键级 TTL 是两套元数据」是 Redis 哈希里最容易踩坑的设计，主核若要做文档内的字段级过期（向量库里的 chunk 元数据、推理结果里的分项置信度）必须照抄这个分层：子键的过期集合要与主键的过期集合分开，否则主键被删时子键的回收就断了。

Redis 这里的惰性删除策略对主核也有参考价值：读命令顺带做回收能覆盖「没人再访问的过期数据」，但主核是多写者引擎，读路径变成写路径会引入行锁冲突与可见性延迟——主核更适合把这种回收交给后台清理线程，只在读路径上做「标记不可见」。

AI 侧常用哈希存「文档 id → {embedding, metadata}」。这个用法把 embedding 的大字节和 metadata 的小字段混在同一个阈值体系里：`hash-max-listpack-value` 默认 64 字节意味着只要 embedding 超过 64 字节，哈希就会立刻从紧凑编码升级成哈希表——也就是每个字段都要付一份 dict entry 与 SDS 的开销。若要控制内存，必须显式把这个阈值调到 embedding 的实际字节数以上，否则紧凑编码形同虚设。
