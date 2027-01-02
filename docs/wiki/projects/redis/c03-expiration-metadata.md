---
project: redis
feature: expiration-metadata
page_type: feature
schema_version: 2
refs:
  - path: src/db.c
    symbols: [setExpire]
---

# 过期时间元数据

<figure class="wiki-viz" data-viz="redis-c03-expiration-metadata" data-kind="flow-chart" data-title="# 过期时间元数据"></figure>

## 一句话职责

Redis 把「这个键什么时候失效」记成一个绝对毫秒时间戳，写进键值对象自带的元数据区，同时在过期字典里登记一份索引——一份让读取零成本，一份让扫描只遍历带 TTL 的键。

## 先讲个场景


`EXPIRE k 100` 要做的事看起来只是「记下这个键将在 100 秒后过期」，但在 Redis 里这件事牵动三个结构。过期时间被换算成一个**绝对时间戳**（Unix 毫秒）传给 `setExpire`；这份时间戳同时存进两处。一处是键值对象自己的元数据区——`kvobj` 的一个槽位，`kvobjGetExpire` 从那里读出它；另一处是数据库的过期字典 `db->expires`：它是主键空间 `db->keys` 的影子索引，只装着带 TTL 的键，目的是让「扫描所有带 TTL 的键」这种操作能在一个稀疏集合上进行。两份表示必须在每次设置、清除时保持同步。`setExpire` 的注释还提醒一件容易忽略的事：给一个**本来没有 TTL 的键**加上过期时间，键值对象可能被重新分配（对象里的元数据区变大），所以调用方必须使用它返回的新指针，不能再拿着旧指针。

`EXPIRE k 100` 看起来只是「记下这个键将在 100 秒后过期」，但在 Redis 里它牵动三个结构。过期时间先换算成一个**绝对时间戳**（Unix 毫秒）传给 `setExpire`，然后同时存进两处。一处是键值对象自己的元数据区——`kvobj` 的一个槽位，`kvobjGetExpire` 从那里读出它；另一处是数据库的过期字典 `db->expires`，它是主键空间 `db->keys` 的影子索引，只装着带 TTL 的键，让「扫描所有带 TTL 的键」这种操作能在稀疏集合上进行。两份表示必须在每次设置、清除时保持同步。`setExpire` 的注释还提醒一件容易忽略的事：给一个**本来没有 TTL 的键**加上过期时间，键值对象可能被重新分配（元数据区变大），所以调用方必须使用它返回的新指针。

## 数据结构长什么样


### 对象元数据区：过期时间写在哪

`kvobj` 的头部有一个 `metabits` 字段，是一组位标记：某一位表示这个对象的元数据区里有过期时间（`KEY_META_MASK_EXPIRE`），另一位表示有模块元数据。元数据区紧跟在对象后面，各项按固定 ID 排布，约定「过期永远是第一个 meta」——`kvobjMetaRef(kv, KEY_META_ID_EXPIRE)` 返回该槽位地址，读出或写入时间戳。于是判断有无 TTL 只查一位，读时间戳只读一个槽位，更新已有 TTL 就是往这个 8 字节位置写新值。若对象本来没有这一位，加 TTL 必须先 `kvobjSet(kvobjGetKey(kv), kv, kv->metabits | KEY_META_MASK_EXPIRE)` 造一个带位的新对象——这正是「可能重新分配」的来源。

### db->expires：只装带 TTL 的键的影子字典

`db->expires` 也是一个按槽位组织的字典集合，键名直接复用主字典里的 sds（注释：Reuse the sds from the main dict in the expire dict），值是对同一个 kvobj 的引用。它的字典类型 `dbExpiresDictType` **没有键析构回调**：从这个字典里摘掉条目并不会减对象的引用计数，对象的所有权始终归主字典。为什么不存一份「键名到时间戳」的独立映射？因为时间戳已经在对象里了，过期字典只需要回答「哪些键有 TTL」，查时间时从对象取即可；扫描过期键时遍历这个稀疏集合比遍历全部键高效得多。

### 成员级过期：db->subexpires

哈希与集合类型支持成员/字段级的过期。这类键在 `db->subexpires` 里也有一个条目，记录的是该对象所有成员里最早到期的那个时间（`kvobjGetMinSubexpiry` 扫描对象得出）。设过期时间时若类型可能带成员级过期（`typeMaySubexpire`），先把它从 `subexpires` 里摘出来（`estoreRemove`）、写完再放回去（`estoreAdd`）——因为中间的对象重分配可能把它释放。`estore` 有自己的组织方式，`estoreAdd` 把对象按最早到期时间放进对应槽位。

### 为什么要单独记一个「最早成员到期」时间

带有成员级过期的键，在 `db->subexpires` 里登记的是「这个键所有成员里最早到期的那个时刻」，而不是每个成员一条记录。这样做的好处是扫描「哪个键快过期」时只需在这个结构里按时间找最早的条目，不必打开每个对象去扫成员；成员到期的那次检查再进入对象内部遍历成员按时间删除。维护这份最早时间的代价是：每次成员增删或修改成员 TTL 都要重新算一次最小到期时间（`kvobjGetMinSubexpiry` 扫描对象得出），并在 `db->subexpires` 里更新对应条目。设置键级过期时，`estoreRemove` 把整个条目摘出来、`estoreAdd` 再按更新了的最小时间放回去，避免了它引用的对象在重分配中被释放。

## 机制是什么


过期时间在 Redis 里有**两份表示**，这是本页的核心。

第一份在键值对象内部。`src/object.c` 的 `kvobjGetExpire` 读的是对象元数据区里的一个槽位——前提是对象的 `metabits` 带 `KEY_META_MASK_EXPIRE` 位；没有这一位就直接返回 `-1`，表示「无过期时间」。写这份的是 `kvobjSetExpire`。

第二份是过期字典 `db->expires`。它是主键空间 `db->keys` 的一个影子索引，只装着带 TTL 的键，字典类型 `dbExpiresDictType` 没有键析构回调——它只是借用主字典里那个键值对象，不拥有它。

时间是**绝对时间戳**而不是相对 TTL。`setExpire` 的注释写明：`when` 参数是「键不再被认为有效之后的绝对 Unix 毫秒时间」。命令层把 EX/PX 这类相对时间在进入这里之前就换算成绝对时间了。

本页只讲过期时间怎么被记录、读取与清除。主动扫描过期键的算法在 c04，内存淘汰在 c05，查找时的过期判定在 c01。

### 为什么过期时间要存两份

对象里的时间戳是**判定**用的：查找一个键时，`expireIfNeeded` 通过 `kvobjGetExpire` 读它，跟当前时间比一下就知道是否过期，不需要额外查表。过期字典是**索引**用的：主动过期扫描（c04）、`INFO` 的统计、以及 `dbDelete`/`dbSetValue` 里清除 TTL 时，需要知道「这个库里哪些键带 TTL、所有 TTL 最早什么时候到期」——这在一个只装带 TTL 键的稀疏集合上做，比在全部键里逐个查对象快得多。两份表示因此不是冗余：判定需要 O(1) 的本地读取，扫描需要稀疏的可遍历集合。代价是每次设置/清除 TTL 都要同时更新两处，并且要处理「设 TTL 可能重新分配对象」带来的主字典条目替换。

## 怎么实现的


**入口与委派。** `setExpire(client *c, redisDb *db, robj *key, long long when)` 是一行委派：`return setExpireByLink(c, db, key->ptr, when, NULL)`。带 link 的版本 `setExpireByLink` 才是真正的实现——link 是主字典里那个键的条目指针，传入它可以省掉一次查找。`setExpire` 的注释有一条重要提醒：「It may reallocate kvobj. The returned ref may point to a new object」，也就是**返回的 kvobj 可能是新对象**，调用方必须改用返回值。

**定位键。** `setExpireByLink` 先算槽位 `getKeySlot(key)`。若调用方没给 link，就自己 `kvstoreDictFindLink(db->keys, slot, key, NULL)` 去找，并紧跟一句 `serverAssert(keyLink != NULL)`——**主字典里必须有这个键**，否则直接断言失败。这条断言是这份元数据接口的前置条件：过期时间只能挂在一个已经存在的键上。

**读旧值。** `kvobj *kv = dictGetKV(*keyLink)` 拿到键值对象，`long long old_when = kvobjGetExpire(kv)` 读出当前过期时间，`-1` 表示原来没有 TTL。

**分支 A：键原来已有过期时间。** 只做一件事：`kvobj *kvnew = kvobjSetExpire(kv, when)`，然后 `serverAssert(kv == kvnew)`。注释解释了为什么可以断言相等——「Val already had an expire field, so it was not reallocated」。因为过期元数据位已经在对象里，写新时间戳只是改槽位里的值，不需要重新分配。这一分支**不会**碰过期字典：键已经在 `db->expires` 里了。

**分支 B：键原来没有过期时间。** 动作多得多：

1. 开了内存追踪就先记下旧占用 `oldsize = kvobjAllocSize(kv)`。
2. 若这个键的类型支持成员级过期（`typeMaySubexpire`，即哈希字段与集合成员各自带 TTL），先 `estoreRemove(db->subexpires, slot, kv)` 把它从全局的成员过期结构里摘掉。注释给的理由是「先从全局 subexpires DS 摘掉，再去改 kvobj，免得 kvobj 在过程中被释放」。
3. `kvobjSetExpire(kv, when)` 写入过期时间。这里**可能重新分配**：对象原本没有 `KEY_META_MASK_EXPIRE` 位，元数据区放不下这个字段，`kvobjSetExpire` 会用 `kvobjSet(kvobjGetKey(kv), kv, kv->metabits | KEY_META_MASK_EXPIRE)` 重新分配一个带该位的对象。若指针变了，就 `kvstoreDictSetAtLink(db->keys, slot, kvnew, &keyLink, 0)` 把主字典里的条目换成新对象，并在开了内存追踪时用 `updateSlotAllocSize` 修正占用。
4. `kvstoreDictAddRaw(db->expires, slot, kv, NULL)` 把这个键登记进过期字典，并断言成功。这一步是「只遍历带 TTL 的键」这种扫描方式能成立的前提。
5. 若第 2 步摘出过成员过期信息，把新的成员过期时间 `estoreAdd` 回 `db->subexpires`。

**可写副本的额外记账。** 函数末尾算 `int writable_slave = server.masterhost && server.repl_slave_ro == 0`；若当前有客户端 `c`、本实例是可写副本、且该客户端不是主节点连接（`!(c->flags & CLIENT_MASTER)`），就调 `rememberSlaveKeyWithExpire(db, key)`——让副本自己记住哪些键带 TTL，好在副本上也能正确处理过期。

**元数据位机制。** `src/object.c` 的 `kvobjSetExpire` 逻辑很短：若对象没有过期元数据位，且 `expire` 不是 `-1`，先重新分配加上这一位；然后 `*kvobjMetaRef(kv, KEY_META_ID_EXPIRE) = expire` 写值。它的注释同样提醒「may reallocate the value」，并且要求「Use the returned object instead of 'val' after calling this function」。`kvobjGetExpire` 则是它的读侧镜像：没有过期元数据位就返回 `-1`。

**清除过期时间。** `removeExpire` 在 `src/db.c`：两阶段摘链从 `db->expires` 里找到并摘掉条目，然后 `kvobjSetExpire(kv, -1)` 把对象上的过期值清掉，返回 1 表示清掉了、0 表示这个键本来就没有 TTL。`getExpire(db, key, kv)` 是读侧接口：可以传入已有的 kvobj 免一次查找，否则用 `dbFindExpires` 查；查不到或没有 TTL 都返回 `-1`。

**「时间戳已经过去」的退化路径。** 命令层不会给键写一个已经过期的 TTL。`src/expire.c` 的 `expireGenericCommand` 与 `src/t_string.c` 的 `setGenericCommand` 都先调 `checkAlreadyExpired(when)`：若绝对时间戳已经过去，直接 `dbGenericDelete` 把键删掉，并把命令重写成 `DEL` 或 `UNLINK` 再传播。源码注释给的理由是——如果传的是绝对时间戳（EXAT/PXAT），这个时间戳可能早就过去了，那就得删键；传播成显式的 DEL 之后，副本与 AOF 拿到的是确定的删除指令，而不是一个已经越界的 TTL。

**真实调用方。** `setExpire` 的调用者是所有设置 TTL 的命令路径：`src/expire.c` 的 `expireGenericCommand`（EXPIRE/PEXPIRE/EXPIREAT/PEXPIREAT 家族）、`src/t_string.c` 的 `setGenericCommand`（SET 的 EX/PX/EXAT/PXAT 选项）、`src/t_string.c` 里 MSET 携带过期参数的路径、`src/t_string.c` 的 GETEX，以及 `src/module.c` 的模块过期接口（那里注释同样写着「setExpire() might realloc kvobj」，并把返回值赋回 `key->kv`）。`src/db.c` 的 `dbAddInternal` 在插入带过期元数据的新键时也走同一套逻辑。`removeExpire` 的调用者是 `src/expire.c` 的 PERSIST 命令、`src/t_string.c` 的 SET PERSIST 选项、`src/module.c` 的模块接口，以及 `src/db.c` 的 `dbSetValue`——就地交换分支里，当不保留 TTL 且旧值有过期时间时，它调 `removeExpire` 把 `db->expires` 里的条目摘掉。

### setExpireByLink 的两条分支在代码上的差别

**旧 TTL 已存在**（`old_when != -1`）：只有一句有效代码 `kvobjSetExpire(kv, when)`，接着断言 `kv == kvnew`——注释写明「Val already had an expire field, so it was not reallocated」。不碰 `db->expires`（键早已在里面），不重新算槽位占用，也不动 `subexpires`。**旧 TTL 不存在**（`old_when == -1`）：先按内存追踪记下 `oldsize`；若 `typeMaySubexpire(kv->type)` 则 `estoreRemove(db->subexpires, slot, kv)` 摘下成员级过期记录（注释：先从全局 subexpires DS 摘掉再做后面的事，免得 kvobj 在过程中被释放）；`kvobjSetExpire` 可能重分配，若指针变了就 `kvstoreDictSetAtLink(db->keys, slot, kvnew, &keyLink, 0)` 替换主字典条目并 `updateSlotAllocSize` 修正槽位占用，再 `kv` 指向新对象；`kvstoreDictAddRaw(db->expires, slot, kv, NULL)` 断言成功；`subexpiry` 有效则 `estoreAdd(db->subexpires, slot, kv, subexpiry)` 放回去。两旁支最后都检查 `writable_slave` 且客户端非主节点，决定要不要 `rememberSlaveKeyWithExpire`。`removeExpire` 先 `kvstoreDictTwoPhaseUnlinkFind` 过期字典，拿不到条目就返回 0；拿到后 `kvobjSetExpire(kv, -1)`（断言不重分配）再 `kvstoreDictTwoPhaseUnlinkFree` 摘除条目，返回 1。

## 一次操作里数据怎么变



### 给一个没有 TTL 的键加上过期时间

设 `EXPIRE k 100` 落在一个持久键 `k` 上，此时命令层已把 100 秒换算成绝对毫秒时间戳。`setExpire(c, db, key, when)` 委派 `setExpireByLink(c, db, key->ptr, when, NULL)`：先算槽位，没给 link 就用 `kvstoreDictFindLink` 找到主字典里的条目（必须存在，否则断言失败），取出 `kv`，读对象里的旧过期时间 `old_when` 为 -1，走「没有旧 TTL」分支。开了内存追踪就记下旧占用；类型不支持成员级过期就跳过 `estoreRemove`；`kvobjSetExpire(kv, when)` 发现对象没有过期位，于是造一个带 `KEY_META_MASK_EXPIRE` 位的新对象并把时间写进它的元数据槽——`kv != kvnew`，于是把主字典的对应条目换成新对象（`kvstoreDictSetAtLink`），并按内存追踪修正槽位占用；随后 `kvstoreDictAddRaw(db->expires, slot, kv, NULL)` 把这个键登记进过期字典（断言成功）；如果有成员级过期信息就 `estoreAdd` 放回去。函数返回新的 kvobj 指针——而原来持有旧指针的调用方必须改用这个返回值，因为旧对象已被释放。若这个库是可写副本且命令不是来自主节点，还要 `rememberSlaveKeyWithExpire` 记一笔。

### 修改已有 TTL 而不重分配

设键 `k` 已经带 TTL，再执行 `EXPIRE k 300`：时间换算成新绝对毫秒后进 `setExpireByLink`，找到条目、读出 `old_when`（非 -1），走「已有旧 TTL」分支：`kvobjSetExpire(kv, when)` 检查到对象已带 `KEY_META_MASK_EXPIRE` 位，不重新分配，只往 `*kvobjMetaRef(kv, KEY_META_ID_EXPIRE)` 写入新的时间戳；断言 `kv == kvnew` 通过；不碰 `db->expires`（条目早已存在、引用的是同一个对象），不动槽位占用，不碰 `subexpires`。函数返回同一个指针。若这次命令来自一台可写副本上的本地客户端，末尾还要 `rememberSlaveKeyWithExpire(db, key)` 把该键记进副本自己的 TTL 记录；来自主节点的命令则跳过。

### 清除过期时间与一枚已过去的绝对时间戳

两种特殊输入各走一条路。`PERSIST k`：`removeExpire(db, key)` 先在 `db->expires` 里做两阶段查找，找不到条目就返回 0（说明本来没有 TTL）；找到后取条目里的 kvobj，`kvobjSetExpire(kv, -1)` 把对象槽位写成 -1 并断言没有重新分配（对象本来就有过期元数据位，减个值不会改变大小），然后 `kvstoreDictTwoPhaseUnlinkFree` 把过期字典条目摘掉并返回 1。强调的是：摘这个条目并不会对对象做引用计数减一，对象仍归主字典所有，只是它的过期时间成了负数，`kvobjGetExpire` 从此返回 -1。另一边，`PEXPIREAT k <过去时刻>`：命令层先做过期检查，发现绝对时间已经过去，不等 `setExpire`，直接对键做一次删除并把命令改写为 `DEL` 再进传播队列——于是副本与日志里看到的是一条普通的删除，而不是一条把 TTL 设到过去的命令。两种操作结束时，一个让键变成持久键、一个让键消失，而 `db->expires` 里对应条目都没了。

## 边界与常见误解

1. **「过期时间是相对 TTL」——不是。** 存的是「键不再被认为有效之后的绝对 Unix 毫秒时间」；EX/PX 这类相对时间在进入 `setExpire` 之前就换算成绝对时间戳了。
2. **「过期时间只存在对象或只存在过期字典」——两处都有。** 对象元数据区的时间戳与影子字典的登记必须同步；清除时（`removeExpire`）两处都要去掉。
3. **「给任何键设 TTL 都不会重新分配对象」——不对。** 原本已有 TTL 的键只改写槽位（断言 `kv == kvnew`）；本来没有的键可能被重新分配，`setExpire` 的返回值才是新对象。
4. **「过期字典的条目也拥有对象」——不拥有。** 它的字典类型没有析构回调，删条目不 `decrRefCount`；对象归主字典所有。
5. **「过期时间可以挂在一个不存在的键上」——不行。** `setExpireByLink` 用 `serverAssert(keyLink != NULL)` 要求主字典里必须有这个键。
6. **「命令层可以给键写一个已经过期的 TTL」——不会。** `checkAlreadyExpired(when)` 若发现时间戳已过去，直接 `dbGenericDelete` 把键删掉，并把命令重写成 `DEL`/`UNLINK` 再传播。
7. **「成员级过期和键过期是一回事」——不是。** 支持成员级过期的类型在 `db->subexpires` 里还有一个按最早到期时间组织的条目；设置/清除键过期时若涉及这类类型，要先摘掉再放回。

## 关键取舍


**源码事实：** 过期时间是绝对毫秒时间戳，不是相对 TTL。**源码事实：** 过期信息存两份：对象内的元数据位与 `db->expires` 影子索引。**源码事实：** 给原本没有 TTL 的键加 TTL 可能触发键值对象重新分配；改已有 TTL 不会。**源码事实：** 过期字典的条目类型没有析构回调，从它那里删条目不等于释放对象。**源码事实：** 带成员级过期的键还牵着一个 `db->subexpires` 结构。**源码事实：** 过期时间只能挂在已存在的键上，否则断言失败。**源码事实：** 时间戳已过去的命令走删除分支并传播成 DEL/UNLINK。

**架构推论：** 双份表示是典型的空间换扫描效率：过期字典只装带 TTL 的键，主动过期扫描遍历它比遍历整个键空间小一个量级；代价是每次设 TTL 都要维护两份状态，而两份状态的一致性完全依赖 Redis 的单线程执行——并发场景下这两份结构的原子更新需要额外协议。**架构推论：** 把 TTL 放进对象而不是挂在旁边，让「读一个键的过期时间」不需要二次查找，代价是「加 TTL」会因元数据位不足而重新分配对象，从而可能让持有该对象指针的调用方手里的指针失效——这就是 `setExpire` 必须在注释里强调返回新指针的原因。主核的多模态对象若要支持行级 TTL，元数据随对象走会引发同样的指针失效问题。**架构推论：** 绝对时间戳把「何时过期」在写入时就钉死，跨命令、跨副本不会漂移；代价是依赖墙上时钟，机器时钟回拨会让本该过期的键看起来尚未到期。主核若引入租约/TTL，需要单独决定时钟来源（墙上时钟还是逻辑时钟）并显式记录这一假设。**架构推论：** 命令层把「已过期的时间戳」转成删除而不是写入无效 TTL，是为了让复制流与 AOF 里出现的永远是可重放的确定指令；主核的 WAL 里若直接记录一个已越界的绝对过期时间，恢复时可能遇到语义歧义。

### 两份表示的代价与收益

把 TTL 既放在对象里又建一个稀疏索引，是为了让「判定」和「扫描」两类操作都便宜。代价是同步成本：每次 PERSIST 或 SET 不带 KEEPTTL、每次覆盖键都要动过期字典；给本来没有 TTL 的键加 TTL 还可能触发对象重分配与主字典条目替换（内存追踪下还得修正槽位占用）。如果只放对象里，主动过期就得遍历所有键；如果只放过期字典，每次查找都要多一次字典查询。另一个后果是接口契约的分量：`setExpire` 返回新指针而不是 void，调用方必须接收它——一个看起来像「设置一个字段」的函数却可能更换对象，这是元数据内嵌在对象头部带来的必然后果。

### 用绝对时间而不是 TTL 计数

存绝对毫秒时间戳而不是剩余秒数，意味着不需要在每次读取时做「初始 TTL 减经过时间」的计算，重启后（RDB 保存的就是绝对时间）含义也不变。相对时间只在命令入口换算一次。过期判断因此就是一个整数比较。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/db.c` | `setExpire` | 记录键的绝对过期时间：委派给带 link 的版本，负责在对象元数据与过期字典之间保持两份表示一致 |

### 符号与文件对应

- `src/db.c`：`setExpire`、`setExpireByLink`、`removeExpire`、`getExpire`、`dbFindExpires`、`getKeySlot`。
- `src/object.c`：`kvobjGetExpire`、`kvobjSetExpire`、`kvobjMetaRef`、`kvobjSet`、`kvobjGetKey`。
- `src/server.h`：`KEY_META_MASK_EXPIRE`、`KEY_META_ID_EXPIRE`、`struct redisDb`（`keys`、`expires`、`subexpires`）、`dbExpiresDictType`、`EB_EXPIRE_TIME_INVALID`。
- `src/expire.c`：`expireGenericCommand`、`checkAlreadyExpired`、`expireCommand`；`src/t_string.c`：`setGenericCommand`、`getexCommand`。
- `src/db.c`：`dbAddInternal`、`dbSetValue`（调用 `setExpireByLink` / `removeExpire` 的地方）；`src/replication.c`：`rememberSlaveKeyWithExpire`。

### 时间与到期判断相关常量

- `src/server.h` 里 `KEY_META_MASK_EXPIRE`、`KEY_META_ID_EXPIRE` 定义过期元数据位与它在元数据区里的编号；同处还有 `EB_EXPIRE_TIME_INVALID`（`subexpires` 里表示无成员级过期的哨兵值）。
- `keyIsExpired`（`src/expire.c`）是过期判定的读侧：从主字典拿到 kvobj，用 `kvobjGetExpire` 读时间戳与当前时钟比较，可带 `now` 参数供扫描时复用同一个时刻；`getExpire(db, key, kv)` 返回 `-1` 表示该键没有 TTL 或不存在。
- 过期命令实现集中在 `src/expire.c` 的 `expireGenericCommand`（EXPIRE/PEXPIRE/EXPIREAT/PEXPIREAT/TTL/PTTL 等共用）；SET 系列选项的过期处理在 `src/t_string.c` 的 `setGenericCommand`。

## 参考



- [Redis 源码：db.c](https://github.com/redis/redis/blob/unstable/src/db.c)
- [Redis 源码：object.c](https://github.com/redis/redis/blob/unstable/src/object.c)
- [Redis 文档：键空间与过期](https://redis.io/docs/latest/develop/use/keyspace/)
- [Redis 命令：EXPIRE](https://redis.io/docs/latest/commands/expire/)

- [Redis 源码：src/db.c 的 setExpireByLink / removeExpire / getExpire](https://github.com/redis/redis/blob/unstable/src/db.c)
- [Redis 源码：src/object.c 的 kvobjGetExpire / kvobjSetExpire](https://github.com/redis/redis/blob/unstable/src/object.c)
- [Redis 文档：EXPIRE 命令](https://redis.io/docs/latest/commands/expire/)
- [Redis 配置参考：lazyfree-lazy-server-del 等](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)

- [Redis 命令文档：PEXPIREAT](https://redis.io/docs/latest/commands/pexpireat/)
- [Redis 命令文档：PERSIST](https://redis.io/docs/latest/commands/persist/)
- [Redis 源码：src/expire.c（过期命令与 keyIsExpired）](https://github.com/redis/redis/blob/unstable/src/expire.c)

## 与主核 / AI 的关系

「一份内嵌、一份索引」的双份过期表示，对主核的多模态存储有直接借鉴价值：行对象自带过期字段让读取不必二次查表，而过期索引让后台回收只扫该扫的集合。但主核是多写者引擎，这两份结构的更新需要跟值写入放在同一个锁或事务保护下，否则读者可能看到「值已更新、过期索引未更新」的中间态——Redis 靠单线程避免了这一整类问题。

AI 侧的向量缓存尤其依赖过期语义：嵌入向量按 TTL 淘汰是控制显存与召回新鲜度的常规手段。把 TTL 做成绝对时间戳并允许随时重分配对象，对主核的含义是——若向量记录与其过期信息分离存放，重分配向量缓冲区就会让过期引用悬空；因此过期字段更适合与记录同生共死。另外，命令层「时间戳已过去就转成删除」的做法提示：AI 侧写入带 TTL 的缓存时，若 TTL 在到达存储层之前就已越界，应当直接判为无效而不是写入一条永远过期的记录。
