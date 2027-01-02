---
project: redis
feature: set-type
page_type: feature
schema_version: 2
refs:
  - path: src/t_set.c
    symbols: [setTypeAdd, setTypeRemove, setTypeIsMember, setTypeSize, setTypeMaybeConvert, setTypeRandomElement]
---

# 集合类型

<figure class="wiki-viz" data-viz="redis-f04-set-type" data-kind="flow-chart" data-title="# 集合类型"></figure>

## 一句话职责

`src/t_set.c` 负责集合类型的成员级语义：加成员、删成员、判成员、算基数、随机取元素，并在集合变大时决定是否放弃紧凑编码换成哈希表。

## 先讲个场景

一个集合一开始只有几个成员 `a b c`，Redis 把它放在一个紧凑的 listpack 里：`SADD s a b c` 直接把三个成员追加进一块连续内存。接着 `SADD s 123` 仍然走 listpack 的线性查找——找到就返回 0，没找到就追加并返回 1，同时检查成员数是否超过 `set-max-listpack-entries`（默认 128）。当元素变多或某个成员很长（超过 `set-max-listpack-value`，默认 64 字节），集合在写入时就被换成真正的哈希表 HT，之后 `SISMEMBER`、`SADD` 的判别都是 O(1)。反过来，如果集合的成员全是整数，并且一开始就是用整数建的，`setTypeCreate` 会先给一个 `intset`（有序的整数数组，默认上限 `set-max-intset-entries` 512 个）。新版本还给集合加了**成员级过期**：`SEXPIRE s 60 MEMBERS 1 a` 会给成员 `a` 一个 60 秒的过期时间，为此集合会先转换成 `LISTPACK_EX`（每个成员后跟一个 TTL 槽位，整个 listpack 按 TTL 升序排）或带过期元数据的 HT。所有这些「表示」被一张操作表 `setTypeOps` 隔开：命令层只写「取操作表 → 调函数指针」，每种编码各自实现一套 `rawAdd`/`rawRemove`/`isMember`/`iterNext`/`randomElement`/`size`。

## 数据结构长什么样



### setTypeOps：每个编码一张函数指针表

`struct _setTypeOps` 的成员：`int (*rawAdd)(robj *set, char *str, size_t len, int64_t *llvalp, int str_is_sds, int after_convert, int *target_enc);`、`int (*rawRemove)(...)`、`int (*isMember)(...)`、`void (*iterInit)(setTypeIterator *si);`、`void (*iterReset)(...)`、`int (*iterNext)(setTypeIterator *si, char **str, size_t *len, int64_t *llele);`、`void (*randomElement)(...)`、`unsigned long (*size)(const robj *set);`、`size_t (*allocSize)(...)`、`robj *(*dup)(...)`、`void (*free)(...)`、`void *(*convertFrom)(robj *set, unsigned long cap, int panic);`，以及成员过期的 `getExpire`、`setExpire`、`rawAddEx`、`minExpire`、`expire` 五个可选指针（只有能存过期时间的编码——`LISTPACK_EX` 与带元数据的 `HT`——才非 NULL）。四个 extern 实例：`setTypeOpsIntset`（1156）、`setTypeOpsListpack`（1326）、`setTypeOpsListpackEx`（1736）、`setTypeOpsHT`（2178）。`setTypeGetOps(encoding)` 用 switch 返回表指针，未知编码 `serverPanic("Unknown set encoding")`；注释说它是「把编码映射到后端实现的唯一位置，其它函数都经它分派而不是 switch `robj->encoding`」。`setTypeIterator` 里保存 `subject`、`mode`（`SET_ITER_RAW` 或 `SET_ITER_SKIP_EXPIRED`）、`encoding`、`typeOps`、缓存的 `iterNext` 函数指针、`expire`（当前条目的过期时间），以及按编码复用的 `dictIterator di` / `long ii` / `unsigned char *lpi` 等游标。`rawAdd` 的返回值语义写在注释里：1 加进去了、0 已存在、-1 装不下（且**不修改对象**），`target_enc` 告诉调用方该转成什么编码。

### 三种紧凑编码的字节块

`intset` 是一块连续内存：头里是 `encoding`（每整数 2/4/8 字节）与 `length`，后面是排好序的整数数组——头部 8 字节（uint32 encoding + uint32 length）加 `length * encoding` 字节。`LISTPACK` 的 `o->ptr` 就是 listpack：6 字节头、成员逐个作为条目排在一起（成员可以是整数编码或字符串编码），没有额外槽位。`LISTPACK_EX` 的 `o->ptr` 是 `listpackEx` 包装：`ExpireMeta meta` 在前、`unsigned char *lp` 在后；里面的 listpack 每个成员是 **(member, ttl) 一对**，按 ttl 升序排列，无 TTL 的成员用 `LPEX_NO_TTL`（0）并放在所有带 TTL 的成员之后。源码注释点明这种排序的用处：「这样最早过期的成员总在第一个，过期成员总是 listpack 的前缀」；ttl 以绝对 Unix 毫秒整数存储，所以每个成员多花 2 字节左右。`HT` 的 `o->ptr` 是 `dict`，其类型 `setDictType` 标记 `no_value = 1`（dict 只有键没有值）、`keys_are_odd = 1`（sds 指针总是奇数）、`dictSdsHash`/`dictSdsKeyCompare` 哈希与比较、`setDictEntryDestructor` 析构、`dictMetadataBytes = setDictMetadataBytes` 返回 `sizeof(size_t)`（分配大小记账）。带成员过期时 dict 被换成 `setDictTypeWithExpire`：元数据换成 `htMetadataEx`（含集合级别的 `ExpireMeta` 与成员私有的 `ebuckets elemExpires`），`onDictRelease` 销毁成员过期树；`dictTypeAddMeta` 就地替换类型并重新分配 dict 头。每个成员的键在带过期版本里是 `SetEntry`（成员 sds + 过期元数据），无过期版本里就是普通 sds。`setTypeExpireTimeElapsed` 的三个豁免常量：`server.loading`、`CLIENT_MASTER`、`server.allow_access_expired`。

### 从 robj 到编码：类型判定链

`robj` 的 `type` 是 `OBJ_SET`，`encoding` 是 `OBJ_ENCODING_INTSET` / `OBJ_ENCODING_LISTPACK` / `OBJ_ENCODING_LISTPACK_EX` / `OBJ_ENCODING_HT` 之一，`ptr` 指向对应容器（intset 裸指针 / listpack 裸指针 / `listpackEx*` / `dict*`）。`checkType(c, o, OBJ_SET)` 在命令入口处统一做类型检查，非集合格子回 `WRONGTYPE`。`setTypeCreate(value, size_hint)` 把「第一个成员」的形态当作选型依据：值能 `isSdsRepresentableAsLongLong` 并且 `size_hint <= set_max_intset_entries` → `createIntsetObject()`；否则若 `size_hint <= set_max_listpack_entries` → `createSetListpackObject()`；否则 `createSetObject()`（HT 编码）并 `dictExpand(o->ptr, size_hint)`。创建函数族：`createSetObject()` 创建空 dict（`dictCreate(&setDictType)`）并设 `OBJ_ENCODING_HT`，`createIntsetObject()` 用 `intsetNew()` 并设 `OBJ_ENCODING_INTSET`，`createSetListpackObject()` 用 `lpNew(0)` 并设 `OBJ_ENCODING_LISTPACK`，`createSetListpackExObject()` 用 `lpexCreateWrapper(lpNew(0))` 并设 `OBJ_ENCODING_LISTPACK_EX`。集合成员在 listpack 中按插入顺序排（不是排序的），在 intset 中按数值升序，在 `LISTPACK_EX` 中按 TTL 升序、无 TTL 的排最后，在 HT 中无序。这些差异由各自的 `iterNext` 实现分别处理：`isIterNext` 按索引取 intset；`lpIterNext` 走 `lpNext`；`lpexIterNext` 每次跨过成员与 TTL 两个元素（`lpNext(lp, lpNext(lp, lpi))`）；`htIterNext` 走 `dictNext`。`setTypeIterator` 结构里还有 `union` 或并列的成员：`dictIterator di`（HT）、`long ii`（intset 的索引）、`unsigned char *lpi`（两种 listpack）。`setTypeInitIterator` 初始化为 `si->expire = EB_EXPIRE_TIME_INVALID`。

## 机制是什么



集合是**无序、去重**的成员容器。内部有四种表示：**intset**（全是整数时的排序数组）、**listpack**（普通紧凑数组）、**listpack_ex**（带成员级过期时间的紧凑数组）、**HT**（哈希表）。

命令层对外只有一套语义，但内部编码差异很大。Redis 用一张**操作表**（`setTypeOps`）把这层差异隔开：每个编码注册一组函数指针（`rawAdd`/`rawRemove`/`isMember`/`size`/`randomElement`/`iterInit`/`iterNext`/…），`setTypeGetOps(set->encoding)` 按当前编码取出对应的那张表，所有集合 API 都经它分派。

整数集合内部的宽度升级算法（16 位 → 32 位 → 64 位）属于 D 组（d04 页）；哈希表本身的实现属于 E 组（e01 页）。本页讲的是**集合命令层**的行为：成员操作语义，以及「什么时候该换编码」。

### 为什么用操作表而不是 if/switch

集合的四种编码在语义上做同一件事（加成员、删成员、判存在、遍历、随机取、计数），但实现完全不同：intset 是有序整数数组，listpack 是线性紧凑数组，listpack_ex 是带 TTL 的 (member, ttl) 对，HT 是 dict。早期代码在每个函数里 `if (encoding == INTSET) ... else if (listpack) ...` 地重复分派；现在改成把每种编码的函数指针收进一张 `setTypeOps` 表，公共层只写 `setTypeGetOps(set->encoding)->fn(...)`。好处是新增一种编码只需补一张表，公共函数不用改；代价是每次调用多一层间接跳转。为了抵消这层开销，`setTypeAddAuxInline` 被标成 `always_inline`（注释说明：当它是普通函数调用时，`SADD` 每加一个成员都要付出一次函数帧、保存寄存器与栈保护的代价），`setTypeNext` 也在初始化时把 `iterNext` 缓存进迭代器结构。成员级过期又在操作表上追加了五个可选函数指针（`getExpire`/`setExpire`/`rawAddEx`/`minExpire`/`expire`），只有 `LISTPACK_EX` 与带元数据的 `HT` 实现了它们——能力探测就是 `setTypeHasExpireSupport` 看这些指针是否非 NULL。

### 为什么需要「能力探测」与「过期支持」

不是所有编码都能存成员过期：`intset` 只有整数没有 TTL 槽位，`LISTPACK` 也没有。`setTypeHasExpireSupport(set)` 就是看 `setTypeOps` 里的 `getExpire`/`setExpire` 是否非 NULL，只有 `LISTPACK_EX` 与带元数据的 `HT` 实现。命令要做「设过期」时，先调用 `setTypeConvertToExpireEncoding(set)` 把不能存过期的集合转换过去：intset 或 listpack 如果成员数不超过 `set_max_listpack_entries`（且 intset 的成员最长 20 字符时要求 `set_max_listpack_value >= 20`）就转成 `LISTPACK_EX`，否则转 HT；已经是 HT 则 `setHashtableAddExpireSupport` 给它加上元数据。这套「按需转」的思想也体现在读写路径上：读 `SISMEMBER` 时若集合支持过期，必须额外 `getExpire` 并比较时间，而不支持过期的集合走的是更廉价的 `ops->isMember`。另一个必要的基础设施是「单一过期权威」：判断过期时若在 AOF 重放（`server.loading`）或命令来自主客户端（`CLIENT_MASTER`，也覆盖 ASM 导入）就**一律不按本地时钟判**——注释说明这些路径操作的是主库已经决定过的状态，主库对每个过期成员都有显式的 `SREM`，若副本按自己的时钟判断就会与主库分叉。真正的清理有两种：读路径/采样命令开头的惰性清扫（`setTypeExpireIfNeeded`），以及活跃过期周期通过 `db->subexpires` 遍历调 `setTypeExpire`。

## 怎么实现的


**加成员：`setTypeAdd` → `setTypeAddInline` → `setTypeAddAuxInline`。** 三层是同一套逻辑的包装：`setTypeAdd` 收 sds 字符串，`setTypeAddAuxInline` 收「字符串+长度」或「裸整数」，`setTypeAdd` 只是把 `sdslen` 填进去。

`setTypeAddAuxInline` 先处理**裸整数输入**：只有 intset 能直接吃整数，其它编码必须先把整数 `ll2string` 成 32 字节的栈缓冲 `tmpbuf` 再当字符串用（源码注释写明「Only intset can consume a bare integer directly」）。然后调 `ops->rawAdd(...)`，返回值有三种含义：

- 返回 **1**：加进去了。
- 返回 **0**：成员已存在，什么也没做。
- 返回 **-1**：**当前编码装不下这个值**。此时 `serverAssert(str)` 保证手里有字符串形态（否则无从转换），然后 `setTypeConvertAndExpand(set, target_enc, ops->size(set) + 1, 1)` 换成目标编码，再用新编码的 `rawAdd` 重来一次，并断言这次必须成功。

加完之后还有一条 intset 专属的升级检查：若加成功且当前编码是 intset，就调 `maybeConvertIntset(set)`——它比较 `intsetLen(subject->ptr)` 与 `intsetMaxEntries()`，超了就 `setTypeConvert(subject, OBJ_ENCODING_HT)`。`intsetMaxEntries()` 返回 `server.set_max_intset_entries`，但源码里额外压了一道：`if (max_entries >= 1<<30) max_entries = 1<<30;`，注释写明是「limit to 1G entries due to intset internals」。

**删成员：`setTypeRemove` → `setTypeRemoveAux`。** 同样先把裸整数转成字符串（intset 除外），再 `setTypeGetOps(setobj->encoding)->rawRemove(...)` 返回 1/0。

**判成员：`setTypeIsMember` → `setTypeIsMemberAux`。** 有一条**带成员过期时间的集合**的额外分支：`setTypeHasExpireSupport(set)` 为真时，先用 `ops->getExpire` 取该成员的过期时间——取不到（成员不存在）直接返回 0；取到了就返回 `!setTypeExpireTimeElapsed(expire)`，也就是**逻辑上已过期的成员视为不是成员，但这里不删除它**。

`setTypeExpireTimeElapsed` 自己也有豁免条件，源码注释写得很细：处于 AOF 重放（`server.loading`）或当前命令来自主客户端（`CLIENT_MASTER`，涵盖 ASM 导入）时，一律不按本地时钟判过期——注释给的理由是这些路径操作的是主库已经决定过的状态，主库对每个过期成员都有显式的 SREM，若副本按自己的时钟判断就会与主库分叉。

**基数：`setTypeSize`。** 一行：`setTypeGetOps(subject->encoding)->size(subject)`。

**随机取元素：`setTypeRandomElement`。** 同样是 `ops->randomElement(...)` 分派，返回值是当前编码，由调用方决定把 `str` 还是 `llele` 当成结果读。相邻的 `setTypePopRandom` 对 listpack 有一份专门实现：用 `lpNextRandom` 随机定位并直接删除，避免重新查找。

**编码切换判据：`setTypeMaybeConvert(set, size_hint)`。** 这是集合层的「该不该换编码」决策点，规则很短：

- 集合是 listpack 或 listpack_ex 且 `size_hint > server.set_max_listpack_entries` → 转 HT。
- 集合是 intset 且 `size_hint > server.set_max_intset_entries` → 转 HT。

两条规则都只往 HT 转，**没有从 HT 转回紧凑编码的路径**。它的唯一调用者是 `saddCommand`：键已存在时用 `c->argc - 2`（本次要加的成员数）作为 size_hint；键不存在时走 `setTypeCreate` 另有一套选编码的逻辑。

`setTypeCreate(value, size_hint)` 的选法是：值能表示成整数且 `size_hint <= server.set_max_intset_entries` → intset；否则 `size_hint <= server.set_max_listpack_entries` → listpack；否则建哈希表并 `dictExpand(o->ptr, size_hint)` 预扩容。源码注释承认提示可能不准：「We may oversize the set by using the hint if the hint is not accurate, but we will assume this is acceptable to maximize performance」。

`setTypeConvertAndExpand` 限定目标编码只能是 HT、LISTPACK、LISTPACK_EX 三者之一，并且有一条断言：带成员过期的集合（listpack_ex）**只能转 HT**，不能转回普通 listpack——注释写明「A set with member expirations keeps them: it can only grow to a hashtable」。

两个阈值来自配置项，源码默认值在 `src/config.c`：`set-max-listpack-entries` 默认 **128**，`set-max-intset-entries` 默认 **512**。

### 过期清扫与子键通知

`setTypeExpireIfNeeded(db, set)` 在写命令与采样命令开头调用（`saddCommand`、`spopCommand`、`srandmemberWithCountCommand`、`sinterstore` 等的源集合）。它走 `setTypeExpireIfNeededSlow`：`ops->minExpire(set, 1)` 取精确的最早过期时间，若无效或还没到就返回 0；若处于加载、`allow_access_expired`、副本、主客户端或过期暂停状态则返回 0；否则 `setTypeExpire(db, set, &quota, 1, 0)` 删除全部过期成员（`quota = UINT32_MAX`）。`setTypeExpire` 的内部：配额与 `memvec` 收集（通知开启时），调用 `ops->expire(set, now, *quota, setExpireMemberCb, &ctx)`；回调里 `propagateSetMemberDeletion` 生成 `SREM key member` 进传播流（`alsoPropagateForced(..., PROPAGATE_AOF|PROPAGATE_REPL`)`，即使触发命令要求不传播也要传播）、`stat_expired_subkeys++`（主动过期还记 `stat_expired_subkeys_active`）；删除后用 `notifyKeyspaceEventWithSubkeys(NOTIFY_SET, "sexpired", key, db->id, 成员数组, 数量)` 发子键通知；若成员全删光则发 `del` 通知并 `dbDelete`。`setTypeUpdateSubexpiry(db, set)` 把集合在 `db->subexpires`（estore）里的登记刷新为当前最早过期时间：取 `setTypeGetMinExpire(set, 1)` 与已登记值比较，`estoreAdd`/`estoreUpdate`/`estoreRemove` 三选一。`setTypeExpireTimeElapsed` 的豁免条件（`loading`、`CLIENT_MASTER`、`allow_access_expired`）保证副本不会自行判断过期。`listpack_ex` 的 `lpexExpire` 用有序性：从头扫，`ttl == LPEX_NO_TTL` 或 `ttl >= now` 就停，`lpDeleteRange(lp, 0, expired * 2)` 一次删完前缀；`HT` 的 `htExpire` 走 `ebExpire` 对私有树遍历过期条目并以 `htOnMemberExpire` 回调逐个 `dictDelete`。

## 一次操作里数据怎么变




### 一次向 listpack 集合塞入超长成员的 SADD

设集合 `s` 是 listpack 编码，`set-max-listpack-entries = 128`、`set-max-listpack-value = 64`，现有 10 个短成员。执行 `SADD s <200 字节的字符串>`：`saddCommand` → `lookupKeyWriteWithLink` 找到集合（existed = 1）→ `setTypeExpireIfNeeded`（不涉及过期，直接过）→ `setTypeMaybeConvert(set, c->argc - 2)`：`size_hint = 1`，`1 > 128` 为假，不转 → 循环 `setTypeAddInline(set, argv[2]->ptr)` → `setTypeAddAuxInline`：字符串输入，`str` 非空；`ops = setTypeGetOps(OBJ_ENCODING_LISTPACK)`；`ops->rawAdd(set, str, 200, &llvalp, 0, 0, &target_enc)`。`lpRawAdd` 检查长度 200 > `set_max_listpack_value`（64）→ `*target_enc = OBJ_ENCODING_HT`，返回 -1。回到 `setTypeAddAuxInline`：`added == -1` → `serverAssert(str)` → `setTypeConvertAndExpand(set, OBJ_ENCODING_HT, ops->size(set) + 1, 1)`，`cap = 11`：`htConvertFrom` 建 dict 并 `dictExpand(d, 11)`，用 `SET_ITER_RAW` 迭代旧 listpack 把 10 个成员逐个 `dictAdd`，返回新 dict；`setTypeFree(set)` 释放旧 listpack；`set->encoding = OBJ_ENCODING_HT; set->ptr = d`。然后 `setTypeGetOps(OBJ_ENCODING_HT)->rawAdd(set, str, 200, NULL, 0, 1, &target_enc)`（`after_convert = 1`，此时不必再查重）成功返回 1；`serverAssert(added == 1)`。`setTypeAddAuxInline` 此时编码不再是 intset，跳过 `maybeConvertIntset`，返回 1。回到 `saddCommand`：`added = 1`，`size = 11`，`keyModified`、`notifyKeyspaceEvent(NOTIFY_SET, "sadd", key, db->id)`、`dirty += 1`，回复整数 11。整个过程只发生一次编码转换，转换本身 O(n)（n = 旧集合大小），由「装不下」这个返回值触发。

### 一次 SEXPIRE 让 HT 集合获得过期元数据

设集合 `s` 是 HT 编码（10 个成员，`dictType = setDictType`，没有过期元数据）。执行 `SEXPIRE s 60 MEMBERS 1 a`：`sexpireGenericCommand(c, commandTimeSnapshot(), UNIT_SECONDS)` 先 `lookupKeyWrite` 拿到集合、`checkType(OBJ_SET)`，`parseSetExpireArgs` 解析出 `expireTime = now + 60000`、`memberCount = 1`、`firstMemberPos` 指向 `a`、`expireCondition = 0`。`obey = mustObeyClient(c)` 为假（普通客户端）。`oldlen = setTypeSize(set) = 10`。逐个成员：`setTypeGetExpire(set, member, &cur)` → `setTypeHasExpireSupport(set)` 为假 → `ops->isMember` 返回 1，`cur` 保持 `EB_EXPIRE_TIME_INVALID`；`setMemberIsGone(exists, cur)` 假；几个 `expireCondition` 判定为假（无条件）；`checkAlreadyExpired(expireTime)` 假；于是 `setTypeConvertToExpireEncoding(set)`：集合编码是 HT 且不支持过期 → `setHashtableAddExpireSupport(set)`：`dictTypeAddMeta(&d, &setDictTypeWithExpire)` 把 dict 换成带元数据版本（`meta->elemExpires = ebCreate()`，`meta->expireMeta.trash = 1`），`set->ptr = d`。然后 `ops = setTypeGetOps(HT); ops->setExpire(set, member, sdslen(member), 0, 1, expireTime)`：`htSetExpire` 找到 `a` 的 entry（此时还是普通 sds），`sEntryHasExpiry` 假 → `sEntryAddExpiry(sOldEntry, &usableDiff)` 重分配带过期头 → `ebAdd(&htGetMetadataEx(ht)->elemExpires, &setMemberExpireBucketsType, sEntry, expireTime)` 挂进私有过期树。回复 `:1`（SME_UPDATED）。收尾 `setTypeUpdateSubexpiry(c->db, set)` 在 `db->subexpires` 里登记该集合最早过期时间；`keyModified`、`notifyKeyspaceEventWithSubkeys(NOTIFY_SET, "sexpire", key, db->id, &a, 1)`、`dirty++`；命令被改写成 `SPEXPIREAT key <绝对毫秒> MEMBERS 1 a` 传播。

### 一次 SPOP 从 HT 集合里随机弹出一个成员

设集合 `s` 是 HT 编码，4 个成员 `a b c d`。执行 `SPOP s`：`spopCommand` 检查 `c->argc == 3` 走 `spopWithCountCommand`，`c->argc > 3` 报语法错误；`lookupKeyWriteOrReply(c, argv[1], shared.null[c->resp])` 找到集合，`checkType(OBJ_SET)`；`setTypeExpireIfNeeded(c->db, kv)` —— 这个集合没有过期支持，`setTypeHasExpireSupport` 为假直接返回 0，不删键；`size = setTypeSize(kv) = 4`，`updateKeysizesHist(c->db, OBJ_SET, 4, 3)`；`ele = setTypePopRandom(kv)`：编码不是 LISTPACK，于是 `setTypeRandomElement(set, &str, &len, &llele)` → `htRandomElement` → `dictGetFairRandomKey(set->ptr)`（按桶均匀取样而非 `dictGetRandomKey` 的朴素版），得到例如 `c`，`createStringObject(str, len)` 造对象；`setTypeRemoveAux(set, str, len, llele, 1)` 从 dict 里删掉键 `c`。`notifyKeyspaceEvent(NOTIFY_SET, "spop", key, db->id)`；`rewriteClientCommandVector(c, 3, shared.srem, key, ele)` 把传播的命令改写成 `SREM s c`；`addReplyBulk(c, ele)` 回字符串 `c`；`decrRefCount(ele)`。`setTypeSize(kv)` 现在是 3 不为 0，`keyModified` 传 `kv`；`server.dirty++`。整个过程中 dict 的缩容不会立即发生（由后续 `dictShrinkIfNeeded` 或 `SREM` 批量删时处理）。

### 一次 SINTERSTORE 把两个集合的交集写进目标键

设 `a = {1,2,3}`（intset）、`b = {2,3,4}`（listpack），目标键 `d` 尚不存在。`SINTERSTORE d a b` → `sinterstoreCommand` → `sinterGenericCommand(c, c->argv+2, 2, c->argv[1], 0, 0)`：逐个 `lookupKeyRead` 取源集合，`dstkey` 非空所以对每个源先 `setTypeExpireIfNeeded`（无过期，跳过）；`empty` 计数为 0；`qsort(sets, 2, ..., qsortCompareSetsByCardinality)` 按基数升序排——两者都是 3，顺序保持 `a` 在前；创建 `dstset`：`sets[0].set->encoding == OBJ_ENCODING_INTSET` → `createIntsetObject()`（注释：第一个源是 intset 所以结果也先当 intset，元素按升序插入对 intset 高效）；`setTypeInitIterator(&si, sets[0].set, SET_ITER_SKIP_EXPIRED)`，`while (setTypeNext(&si, &str, &len, &intobj) != -1)` 迭代 `1,2,3`，对每个元素在 `b` 上 `setTypeIsMemberAux(sets[1].set, str, len, intobj, ...)`：`1` 不在 `b` 里 → `j` 没走完，丢弃；`2`、`3` 在 `b` 里 → `setTypeAddMergeExpire(dstset, ..., expire, 0)` 加进目标（`farthest = 0` 表示取最近过期；两边都无过期则按普通加）。迭代结束 `cardinality = 2`。`setTypeSize(dstset) > 0`：若全整数且目标不支持过期则 `maybeConvertToIntset(dstset)`（本就 intset，直接返回）；`setKey(c, c->db, dstkey, &dstset, 0)` 写进键空间并清掉目标旧 TTL（`setKey` 的最后一个参数为 0，不带 KEEPTTL 语义）；`setKey` 内部会发 `sinterstore` 通知；`addReplyLongLong(c, 2)` 回 2；`dirty++`。若交集为空则回 0 并 `dbDelete(c->db, dstkey)` 删掉旧目标键并通知 `del`。

## 边界与常见误解

1. **「集合只有 intset 与 HT 两种编码」——还有 `LISTPACK` 与 `LISTPACK_EX`。** 默认阈值 `set-max-listpack-entries` 128、`set-max-intset-entries` 512；还有一个长度阈值 `set-max-listpack-value` 64（成员超过它时 listpack 装不下）。
2. **「`rawAdd` 返回 -1 时对象已被部分修改」——不会。** 注释写明「in which case it does not mutate the object at all」；调用方据此安全地转换编码再重试。
3. **「转换可以任意方向」——不行。** `setTypeConvertAndExpand` 断言目标只能是 `HT`/`LISTPACK`/`LISTPACK_EX`，且断言 `LISTPACK_EX` **只能转 HT**（注释：带成员过期的集合只能长成哈希表）。`intset` 不能作为转换目标（`convertFrom = NULL`），反向用 `maybeConvertToIntset`。
4. **「intset 的上限就是 `set-max-intset-entries`」——还有额外压制。** `intsetMaxEntries()` 把 `max_entries >= 1<<30` 时钳到 `1<<30`，注释：limit to 1G entries due to intset internals。
5. **「逻辑过期的成员会被当成员」——不会。** `setTypeIsMemberAux` 对带过期支持的集合先 `getExpire`，再返回 `!setTypeExpireTimeElapsed(expire)`；过期成员视为不存在，但**这里不删除**。
6. **「副本会按自己的时钟删过期成员」——不会。** `setTypeExpireTimeElapsed` 在 `server.loading` 或当前客户端带 `CLIENT_MASTER`（含 ASM 导入）时返回 0（视为未过期）；注释解释这些路径操作的是主库已经决定的状态，主库对每个过期成员都有显式 `SREM`，副本自行判断会分叉。
7. **「`SPOP`/`SRANDMEMBER` 永远只返回未过期的成员」——有已知限制。** `setTypeExpireIfNeededSlow` 的注释写明：在副本、载入中、允许访问过期数据、过期被暂停这些情况下不做清扫，采样类命令可能选中逻辑上已过期的成员。
8. **「`SADD` 只是往结构里加」——不是。** `saddCommand` 开头会先 `setTypeExpireIfNeeded` 清掉逻辑过期的成员并逐个传播 `SREM`；注释的理由是：一个被重新加入的成员不能静默替换旧的，否则副本或 AOF 不会按自己时钟判断而保留旧的那个及其 TTL。
9. **「`SPOP` 传播的就是 `SPOP`」——不是。** 它被改写成 `SREM key ele` 传播（`rewriteClientCommandVector(c, 3, shared.srem, ...)`），使副本按确定的删成员执行。
10. **「`SMOVE` 总是搬成员」——源与目标是同一个集合时是 no-op**，只回 1/0 表示该成员是否在集合里（`setTypeIsMemberLazy`）。
11. **「`SCARD` 精确扣掉过期成员」——不是。** `scardCommand` 直接 `setTypeSize`；带 TTL 的集合里逻辑过期成员仍被计数，直到被删除。
12. **「`SINTERSTORE` 与 `SUNIONSTORE` 合并过期时间的方式相同」——不同。** `setTypeAddMergeExpire` 的 `farthest` 标志：交集取最近的过期时间（`farthest = 0`），并集取最远的（`farthest = 1`）。

## 关键取舍


**源码事实：** 紧凑编码装不下新值时的策略是「换编码再重试」，而不是原地扩容——因为紧凑编码的元素宽度与容器形态在创建时就定死了。**源码事实：** intset 的条目上限除了配置项外还被 `1<<30` 额外压住，注释说明是 intset 内部表示的限制。**源码事实：** 集合只向哈希表单向升级，没有自动降级路径。**源码事实：** 带成员级过期的集合只能往 HT 走，不能退回普通 listpack。**源码事实：** 逻辑过期的成员在判存时算「不存在」但不被删除；真正的清理发生在写路径上——`saddCommand` 开头会调 `setTypeExpireIfNeeded` 扫掉逻辑过期成员并逐个传播 SREM。**源码事实：** `setTypeExpireIfNeededSlow` 在副本、载入中、允许访问过期数据、过期被暂停时都直接返回不扫；它的注释还写明一条已知限制：这些情况下 SPOP/SRANDMEMBER 可能选中逻辑上已过期的成员。

**架构推论：** 用一张 `setTypeOps` 表把「同一语义、五种编码」隔离开，新增一种编码只要补一张表而不必改所有调用点；代价是每次调用多一层间接跳转，热路径上靠 `setTypeAddAuxInline` 上的 `always_inline` 抵消——源码注释明确说 SADD 每个成员都要付一次函数帧、寄存器保存与栈保护器的开销，所以要把内联版本塞进调用者。**架构推论：** 单向升级（不回缩）避免了「集合变大变小反复转换」的抖动，代价是曾经很大的集合即使被删到只剩几个成员，也会一直占着哈希表的内存——这是一个明确的内存换 CPU 的取舍。**架构推论：** 「逻辑过期」与「物理删除」分离，让读路径保持无副作用，回收集中到写路径与后台扫描；代价是采样类命令（SPOP/SRANDMEMBER）在回收没跑之前可能选到逻辑过期成员，源码把这条限制写在了注释里而不是试图在读路径上兜底。**架构推论：** `size_hint` 来自命令的参数个数（`c->argc - 2`），是**乐观估计**——一次 SADD 加 1000 个成员就可能让一个紧凑集合直接升到哈希表，即使其中多数是重复成员；用「预判 + 可能过度升级」换来了插入路径上不必反复检查长度。

### 为什么紧凑编码「换编码再重试」而不是扩容

intset 的元素宽度（`int16`/`int32`/`int64`）在创建时按元素大小定死，遇到更大的整数只能整块升级宽度（见 d04 页）；listpack 的成员超过 `set-max-listpack-value` 后，放进 listpack 会让每项头开销与线性查找都不划算了。Redis 没有选择「原地扩容」，而是让 `rawAdd` 返回 -1 并告诉调用方目标编码，由 `setTypeAddAuxInline` 统一地 `setTypeConvertAndExpand` 后重试。这样每种编码的实现都只负责「能不能装」与「怎么装」，转换策略只有一处。代价是一次转换要重打包整个集合（O(n)），但只在跨越阈值时发生一次。

### 只升不降与过期元数据的迁移

集合的编码只向 HT 单向升级：`setTypeMaybeConvert` 只把 listpack/intset 转成 HT，`setTypeConvertAndExpand` 的目标集合里也没有 intset。没有收缩降回紧凑编码的路径（与列表的滞回阈值不同）。带成员过期的集合只能往 HT 走（断言），因为 LISTPACK_EX 的容量与有序性不适合大量成员；转 HT 时要先把集合从 `db->subexpires` 的登记摘掉（`estoreRemove`），换成新元数据后再 `setTypeUpdateSubexpiry` 重新登记——否则全局过期扫描结构里会留下一个指向已释放元数据的条目。`setHashtableAddExpireSupport` 用 `dictTypeAddMeta(&d, &setDictTypeWithExpire)` 就地替换 dict 的 type 并分配带过期元数据的头，注意 dict 可能因此搬家（`set->ptr = d`）。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/t_set.c` | `setTypeAdd` | 加成员：经 ops 表分派，编码装不下时换编码重试，intset 超限后转哈希表 |
| `src/t_set.c` | `setTypeRemove` | 删成员：经 ops 表分派，返回是否真的删掉了 |
| `src/t_set.c` | `setTypeIsMember` | 判成员：支持成员级过期时把逻辑过期成员算作不存在 |
| `src/t_set.c` | `setTypeSize` | 基数：经 ops 表分派返回元素个数 |
| `src/t_set.c` | `setTypeMaybeConvert` | 集合层的编码升级判据：按 size_hint 与两个阈值决定是否转哈希表 |
| `src/t_set.c` | `setTypeRandomElement` | 随机取元素：经 ops 表分派，返回当前编码由调用方解释 |

### 符号与文件对应

- `src/t_set.c`：`setTypeGetOps`（140）、`setTypeCreate`（169）、`setTypeMaybeConvert`（184）、`intsetMaxEntries`（194）、`maybeConvertIntset`（202）、`maybeConvertToIntset`（211）、`setTypeAddAuxInline`（249）、`setTypeAddExAux`（298）、`setTypeGetExpireAux`（331）、`setTypeAddMergeExpire`（370）、`setTypeRemove`（380）、`setTypeIsMemberAux`（413）、`setTypeInitIterator`（432）、`setTypeNextWithExpire`（454）、`setTypeNext`（486）、`setTypePopRandom`（531）、`setTypeSize`（559）、`setTypeConvertAndExpand`（579）、`setTypeExpireTimeElapsed`（682）、`setTypeConvertToExpireEncoding`（712）、`setTypeIsMemberLazy`（864）、`setTypeExpire`（923）、`setTypeExpireIfNeededSlow`（991）、`setTypeUpdateSubexpiry`（1022）、`isRawAdd`（1070）、`isResolveEncodingForAdd`（1046）、`setTypeOpsIntset`（1156）、`setTypeOpsListpack`（1326）、`lpexRawAddCommon`（1440）、`lpexSetExpire`（1530）、`lpexExpire`（1568）、`setTypeOpsListpackEx`（1736）、`setDictType`（1791）、`setDictTypeWithExpire`（1805）、`setHashtableAddExpireSupport`（1875）、`htRawAddCommon`（1895）、`htSetExpire`（1984）、`htExpire`（2050）、`setTypeOpsHT`（2178）、`saddCommand`（2206）、`sremCommand`（2256）、`smoveCommand`（2304）、`spopCommand`（2733）、`sinterGenericCommand`（3100）、`sunionDiffGenericCommand`（3392）、`sscanCommand`（3789）、`sexpireGenericCommand`（3903）。
- 依赖：`src/dict.c`（HT 编码的 dict、no_value、`dictTypeAddMeta`）、`src/intset.c`（intset 有序整数数组，d04）、`src/listpack.c`（listpack 编解码，e05）、`src/set_entry.h`（`SetEntry` 成员带过期元数据）。
- 配置：`set-max-intset-entries`（默认 512）、`set-max-listpack-entries`（默认 128）、`set-max-listpack-value`（默认 64）；见 `src/config.c`。

## 参考



- [Redis 源码：t_set.c](https://github.com/redis/redis/blob/unstable/src/t_set.c)
- [Redis 文档：集合数据类型](https://redis.io/docs/latest/develop/data-types/sets/)
- [Redis 命令：SADD](https://redis.io/docs/latest/commands/sadd/)
- [Redis 命令：SMEMBERS](https://redis.io/docs/latest/commands/smembers/)

- [Redis 源码：src/t_set.c（集合命令与编码）](https://github.com/redis/redis/blob/unstable/src/t_set.c)
- [Redis 命令文档：SADD / SREM / SISMEMBER / 集合命令总览](https://redis.io/docs/latest/commands/sadd/)
- [Redis 命令文档：SEXPIRE / 成员级过期](https://redis.io/docs/latest/commands/sexpire/)
- [Redis 配置：set-max-intset-entries / set-max-listpack-entries](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)

- [Redis 源码：src/t_set.c（集合命令与编码）](https://github.com/redis/redis/blob/unstable/src/t_set.c)
- [Redis 命令文档：SADD / SREM / SISMEMBER / 集合命令总览](https://redis.io/docs/latest/commands/sadd/)
- [Redis 命令文档：SEXPIRE / 成员级过期](https://redis.io/docs/latest/commands/sexpire/)
- [Redis 配置：set-max-intset-entries / set-max-listpack-entries / set-max-listpack-value](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)

## 与主核 / AI 的关系

Redis 的集合是「精确去重 + 随机取样」的容器，intset 这一层专门为「全整数成员」优化。对 AI 侧最常见的用法——用集合存「已经处理过的文档 id」「已经向量化的 chunk id」——成员天然是整数，intset 编码能用排序数组做到 O(log n) 查找与极致的内存密度，这比任何通用哈希实现都省。

但集合只向 HT 单向升级这条规则对主核有直接教训：主核的「已处理 id 集合」这类结构如果按天累积，Redis 会在某个阈值后一次性把内存占用抬上去且不再回落；主核的多写者引擎如果照搬这种「只升不降」策略，峰值内存会被永久性地钉在最高水位上，更合理的做法是保留一条显式的压缩/归档路径（Redis 自己的做法是在 RDB 载入路径上显式调用转换函数，而不是靠自动降级）。

另外，「逻辑过期与物理删除分离」对主核的 TTL 语义很关键：主核要保证「读到过期即读不到」，但回收可以滞后；Redis 把这条不变量落在 `setTypeExpireTimeElapsed` 的几个豁免条件里（副本、AOF 重放、主客户端命令），主核的多副本场景需要逐条对应设计，否则副本按本地时钟删除会让主从分叉。
