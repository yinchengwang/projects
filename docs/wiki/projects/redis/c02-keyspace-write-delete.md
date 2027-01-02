---
project: redis
feature: keyspace-write-delete
page_type: feature
schema_version: 2
refs:
  - path: src/db.c
    symbols: [dbAdd, setKey, dbDelete, dbSyncDelete]
---

# 键的写侧插入与删除

<figure class="wiki-viz" data-viz="redis-c02-keyspace-write-delete" data-kind="flow-chart" data-title="# 键的写侧插入与删除"></figure>

## 一句话职责

Redis 把「往键空间放值」拆成新增原语与高层写入口两个层次，把「从键空间拿走键」统一到一个两阶段摘链的删除实现上，释放方式按命令语义与配置在同步与后台线程之间选择。

## 先讲个场景

往键空间里放一个值、或者拿走一个键，是每条写命令都要落到的地方。Redis 把它收敛成几个入口：新建用 `dbAdd`（只能在键确定不存在时用），覆盖或新增用 `setKey`（注释自称「高层 Set 操作」，并写明「数据库里的所有新键都应该经由这个接口创建」），删除用 `dbDelete`（跟随 `lazyfree-lazy-server-del` 配置）或 `dbSyncDelete`（强制同步）；还有一个 `dbAsyncDelete` 供 `UNLINK` 这类明确想慢释放的命令使用。它们背后是三个内部实现：插入的 `dbAddInternal`、替换已有键值的 `dbSetValue`、真正执行删除的 `dbGenericDelete`。`setKey` 不关心键原先在不在：在就走替换（值的类型、编码、TTL 都可能被换掉），不在就新增；两条路径最后都汇合到同一个「键已修改」的通知步骤（`keyModified`），更新访问时间并唤醒等待 `WATCH` 的客户端、失效客户端追踪。删除的复杂度更高：字典摘链分两个阶段，中间允许模块钩子运行；值可能同步释放，也可能交给后台线程。

## 数据结构长什么样


### kvSpec：新增时的规格

`dbAdd` 构造一个空的 `kvSpec`（`kvSpecInit` 填默认值）传给 `dbAddInternal`。规格里带有 `metabits`（对象元数据位：是否有过期、是否有模块元数据…）、`no_evict` 等。元数据位的排布有约定：「过期永远是第一个 meta（从低位起算）」，所以带过期位时 `setExpireByLink` 能直接找到过期时间写在元数据区里的哪个位置；模块元数据则 `memcpy` 到元数据区开头。

### link、kvobj 与键内嵌

插入用到 `dictEntryLink`——字典桶里的那个链接（`kvstoreDictSetAtLink` 接受一个已经算好的桶链接，可以直接把对象插进去）。`kvobjSet(keyname, val, metabits)` 把键名内嵌进键值对象，于是“键”与“值”在一段连续内存里，`kvobjGetKey(kv)` 不需要再查别处。对象被放进字典后，若调用方给的是 `*valref` 指针，会被改写成“存进库里的那个对象”——因为对象可能被重新分配，调用方原来的指针可能已失效。

### 过期字典与主字典的所有权

`db->keys` 是主字典，`db->expires` 是过期字典；两者按同一槽位路由、同一键名。过期条目**没有析构回调**——它的存在只是标记了 TTL 值，键值对象的所有权始终在主字典那边（删过期条目不等于对 kvobj 做 `decrRefCount`）。这两个字典在写入/删除时都要同步：`setKeyByLink` 写入带 TTL 的新值要 `setExpireByLink`；清 TTL 要删 `db->expires` 条目；删除键要一并删过期条目。

### 键大小直方图与槽位占用

每写一个键，`updateKeysizesHist` 会把这个键的体积（`getObjectLength(kv)`：集合类的元素个数、字符串的字节数等）记进一个按类型分组的直方图——直方图本身不存键，只是统计「这个库里有多个键属于多少元素量级」，供分析用。开了内存追踪时 `updateSlotAllocSize` 会重新统计该槽位的占用字节，供集群按槽统计内存。两者与键的生死同步：新增时加、删除时减、覆盖时按类型的旧长度与新长度分别增减。

### 成员级过期字典与 WATCH

对着集合类键，成员级别的 TTL 另放在 `db->subexpires` 里（与主字典按同一槽位、键名对应）；类型支持成员级过期（`typeMaySubexpire`）时，插入、覆盖与删除都要去碰这份结构。客户端对某个键 `WATCH` 之后，那个键的每次改动都会触发 `touchWatchedKey`——它遍历所有 WATCH 着该键的客户端列表，给它们打上「该键被改过」的标记（事务执行时据此决定是否失败）。客户端追踪则是 `trackingInvalidateKey`：开启了追踪的客户端收到对应键的失效通知，用来做客户端缓存。

## 机制是什么



`src/db.c` 把「往键空间里放一个值」和「从键空间里拿走一个键」各收敛成两个入口：新增用 `dbAdd`，覆盖或新增用 `setKey`；删除用 `dbDelete`（跟随惰性释放配置）或 `dbSyncDelete`（强制同步）。四个入口背后是三个内部实现：`dbAddInternal`（插入）、`dbSetValue`（替换已有键的值）、`dbGenericDelete`（删除）。

`setKey` 是注释里自称的「High level Set operation」——注释明确写着「All the new keys in the database should be created via this interface」，也就是说它是新建键的推荐入口，`dbAdd` 是它下面的低层原语。

**插入与覆盖的分工。** `dbAdd` 只负责「键原先不存在」这一种情况：它构造一个不带任何元数据的键值对象塞进主字典。`setKey` 负责「无论原先存不存在」的情况：它先判断键在不在，在就走替换（值的类型、编码、TTL 都可能被换掉），不在就走新增。两条路径都会写键空间通知事件、都会更新键大小直方图、都会触发 WATCH 与客户端追踪失效。

**删除的分工。** `dbDelete`、`dbSyncDelete`、`dbAsyncDelete` 都是 `dbGenericDelete` 的包装，区别只在第二个参数 `async`：`dbSyncDelete` 传 0（同步释放），`dbAsyncDelete` 传 1（交给后台线程释放），`dbDelete` 传 `server.lazyfree_lazy_server_del`——也就是跟随 `lazyfree-lazy-server-del` 配置，该配置默认关闭，所以 `dbDelete` 默认行为等同同步删除。

本页只讲写侧的插入、覆盖与删除动作本身。读侧查找与过期判定在 c01，过期时间的记录方式在 c03，对象编码的转换在 d02，键空间通知的投递机制在 i02。

### 为什么新增与覆盖要分开

新增键（`dbAdd`）的前提是键确定不存在、link 已知：它不必查表，直接构造对象、写元数据、唤醒阻塞者。覆盖或新增（`setKey`）则要处理「键已经存在」这一半：值被替换、旧值要释放、TTL 要被重置（或保留）、模块要收到 unlink 回调、WATCH 客户端要被告知。两者都会发通知、更新直方图、触发 WATCH 与追踪失效，但只有后者要考虑旧值的所有权转移，所以拆成两层而不是一个带「是否覆盖」参数的函数。`setKeyByLink` 再用三个模式标志（已存在 / 不存在 / 加或改）避免重复查找。

### 覆盖时模块回调与重查

`dbSetValue` 的 overwrite 路径上有一串动作：丢旧的模块元数据位、给旧对象加引用计数、`keyMetaOnUnlink`、`moduleNotifyKeyUnlink`、唤醒被删的阻塞者、减回引用计数，最后 `dbRefreshLink` 重新确认链接位置。之所以要“重新确认”，是因为这些模块钩子可能替换值、也可能查询键而移动字典条目；不重查就可能把新对象写到一个已经不属于这个键的位置。代价是覆盖路径比「直接交换两个指针」复杂得多，而大部分普通字符串键并不带模块元数据，此时这些钩子多半什么都没做。

## 怎么实现的


**新增：`dbAdd` → `dbAddInternal`。** `dbAdd` 只做一件事：构造一个空的 `kvSpec`（`kvSpecInit`，不带元数据），然后转给 `dbAddInternal`。`dbAddInternal` 的动作按源码顺序是：

1. `getKeySlot(key->ptr)` 算出槽位——集群模式下键必须落在自己的槽里。
2. `kvobjSet(key->ptr, val, spec->metabits)` 造出键值对象：键内嵌在对象里，值是调用方给的对象。
3. `initObjectLRUOrLFU(kv)` 给这个新键一个初始老化分——这是新键第一次进入 LRU/LFU 体系。
4. `kvstoreDictSetAtLink(db->keys, slot, kv, link, 1)` 写进主键空间。
5. 处理元数据：若 `spec->metabits` 带过期位，按注释「Expiry is always the first meta (from last)」取出过期时间，调 `setExpireByLink` 写进去；若带模块元数据位，则 `memcpy` 到 kvobj 的元数据区开头。
6. `spec->no_evict` 为真时 `blessSetNoEvict(db, kv, 1)`——把键标记为 NO-EVICT，淘汰时跳过。
7. `signalKeyAsReady(db, key, kv->type)` 唤醒等在这个键上的阻塞客户端。
8. `notifyKeyspaceEvent(NOTIFY_NEW, "new", key, db->id)` 发新增事件。
9. `updateKeysizesHist(db, kv->type, -1, getObjectLength(kv))` 把这个键的体积记进直方图。
10. 开了内存追踪时 `updateSlotAllocSize` 修正槽位占用。
11. 最后 `*valref = kv`——**把调用方手里的值指针改写成存进库里的那个**。

`dbAdd` 的注释给了两条硬契约：存进库的是键的一份拷贝；值对象可能被重新分配因而调用方手里的指针失效，所以要用返回的 `*valref`；值的引用计数**不会**被加一，调用方事后**不能**再 `decrRefCount` 它。

**覆盖：`setKey` → `setKeyByLink`。** `setKey` 的注释列出四条语义：值可能被重分配（`*valref` 会被改写）；WATCH 了这个键的客户端会被通知；**过期时间会被重置（键变成持久键），除非 flags 里带 `SETKEY_KEEPTTL`**；查找可以在这个接口之外做，结果用 `SETKEY_ALREADY_EXIST` 或 `SETKEY_DOESNT_EXIST` 告知。

`setKeyByLink` 按 flags 分三种模式：`SETKEY_ALREADY_EXIST` 要求必须提供 link（键确定存在，直接取用）；`SETKEY_DOESNT_EXIST` 时 link 可选（键确定不存在，link 若给出就当插入桶用）；不带这两个标志时是「加或改」模式，此时用 `lookupKeyWriteWithLink` 查一次，由返回值决定走哪条分支。

键已存在时的动作：

1. `dbSetValue(db, key, valref, *link, 1, 1, flags & SETKEY_KEEPTTL)` 完成真正的替换。
2. `notifyKeyspaceEvent(NOTIFY_OVERWRITTEN, "overwritten", key, db->id)`。
3. 类型变了就再发一条 `NOTIFY_TYPE_CHANGED`（`"type_changed"`）。
4. 新值是列表时唤醒阻塞客户端：类型没变走 `signalKeyAsReadyNonEmptyList`（只唤醒「等非空」的等待者，注释举例是 `BLMOVEM EXACTLY`）；类型变了走 `signalKeyAsReady`（把 `BLPOP`/`BLMOVE`/模块等待者都唤醒）。

键不存在时直接 `dbAddByLink` 走新增。最后两条路径汇合到 `keyModified(c, db, key, *valref, !(flags & SETKEY_NO_SIGNAL))`：有值就更新 LRM 时间戳；`signal` 为真时 `touchWatchedKey` 通知 WATCH 客户端、`trackingInvalidateKey` 发客户端追踪失效。

**替换的实现：`dbSetValue`。** 它的 `overwrite` 参数区分两种语义——「整体替换一个键」（视作先删后加，需要发删除信号）与「只是更新一个键的值」（不发信号）。`setKey` 传的是 overwrite=1。

overwrite 路径上依次做：丢掉旧的模块元数据位；`incrRefCount(old)` 保住旧对象（注释说明模块钩子可能通过 `RM_StringDMA` 触发 `dbUnshareStringValue` 把旧值释放掉）；`keyMetaOnUnlink` 释放模块元数据；`moduleNotifyKeyUnlink(key, old, db->id, DB_FLAG_KEY_OVERWRITE)`——注释写明「虽然键并没有真的从库里删掉，但覆盖视作 unlink + add 两步，所以仍然要调模块的 unlink 回调」；`signalDeletedKeyAsReady` 尝试唤醒等待者；`decrRefCount(old)`；最后 `dbRefreshLink` 重新确认 link——注释理由是「上面的模块钩子可能替换了值或者查了键，这会移动条目」。

值本身的替换有两条分支。**就地交换**：当旧值与新值的引用计数都是 1、编码都不是 EMBSTR、且没有模块元数据要释放时，只交换两者的 `type`/`encoding`/`ptr`，旧对象留在库里、新对象被换出去等着释放——避免了重新分配。**整体替换**：否则造一个新的 `kvobjSet(key->ptr, val, newKeyMetaBits)` 写回原位，并单独处理过期：`keepTTL` 为真时把旧过期时间搬进新对象并同步更新 `db->expires` 里的条目；否则把 `db->expires` 里的条目删掉（键变成持久键）。之后更新键大小直方图与槽位占用。

旧值的释放有三条路：多线程 IO 模式下且旧值是 RAW 编码字符串、引用计数为 1 时，交给 IO 线程延迟释放；否则 `lazyfree-lazy-server-del` 打开时走 `freeObjAsync`；否则直接 `decrRefCount`。

**删除：`dbDelete` / `dbSyncDelete` → `dbGenericDelete`。** `dbGenericDelete` 用两阶段摘链：先 `kvstoreDictTwoPhaseUnlinkFind` 找到条目，摘除动作放到后面做，中间的模块钩子即使改动字典也不会出问题。找到后按顺序：

1. 记录旧长度 `oldlen` 与类型 `type`。
2. 类型支持成员级过期（`typeMaySubexpire`）时，从 `db->subexpires` 里摘掉这个键。
3. 是流类型时 `streamKeyRemoved` 清理 IDMP 跟踪。
4. `incrRefCount(kv)`——注释写明这是为了防 `RM_StringDMA` 路径把 kv 释放掉，引用计数从 1 变 2。
5. 若是 NO-EVICT 键，`blessSetNoEvict(db, kv, 0)` 取消标记。
6. 有模块元数据时 `keyMetaOnUnlink`。
7. `moduleNotifyKeyUnlink` 通知模块键已摘除。
8. `signalDeletedKeyAsReady` 唤醒阻塞在这个键上的客户端。
9. `decrRefCount(kv)`——注释写明「必须在 `freeObjAsync` 之前 decr，否则引用计数可能大于 1，`freeObjAsync` 就不起作用」。
10. 重新 `dictGetKV(*link)` 取一次 kv——注释说明「因为 `dbUnshareStringValue`，库里的值可能已经变了」。
11. 若 `kvobjGetExpire(kv) != -1`，从 `db->expires` 里删掉对应条目。注释特别澄清：删这个条目**不是**对 kvobj 的 `decrRefCount`——过期字典的条目类型没有析构回调，kvobj 的所有权在主字典那边。
12. 异步路径（`async` 为真）下：`updateSlotAllocSize` 修正占用，`freeObjAsync(key, kv, db->id)` 把值交给后台线程，再 `kvstoreDictSetAtLink(db->keys, slot, NULL, &link, 0)` 把主字典里的槽位置成 NULL——注释说这是「在主字典里把键设为 NULL」，避免异步线程释放后又被字典二次释放。
13. `kvstoreDictTwoPhaseUnlinkFree` 真正完成摘除。主键空间的字典类型 `dbDictType` 的键析构回调是 `dictDestructorKV`（定义在 `src/server.c`），它的最后一句就是 `decrRefCount(kv)`——**同步路径的值释放正是在这一步随条目析构发生的**，所以同步路径里 `dbGenericDelete` 自己并不去释放值。
14. 除非带了 `DB_FLAG_NO_UPDATE_KEYSIZES`，否则 `updateKeysizesHist` 把这个键的体积从直方图里减掉。

找不到键时 `dbGenericDelete` 返回 0，调用方据此判断「没删掉任何东西」。

**同步删除与延迟删除的选择。** 三条包装路径对应三种意图：命令自己明确要慢释放时用 `dbAsyncDelete`——`src/db.c` 的 `delGenericCommand` 就是这么分的：`lazy ? dbAsyncDelete : dbSyncDelete`，`UNLINK` 走异步、`DEL` 走同步。`dbDelete` 跟随全局配置 `lazyfree-lazy-server-del`（默认关闭）。`dbSyncDelete` 用于必须立刻释放的场合。

即便是异步路径也不保证一定慢释放：`src/lazyfree.c` 的 `freeObjAsync` 先算「释放代价」，只有代价超过 `LAZYFREE_THRESHOLD`（源码里定义为 64）且对象引用计数为 1 时才真的 `bioCreateLazyFreeJob` 交给 bio 线程，否则就地 `decrRefCount`。引用计数不为 1 时也不能异步释放——注释说明这很少发生，但核心代码里确实有地方会 `incrRefCount` 保护对象后再 `dbDelete`。

**真实调用方。** `dbAdd` 的调用者是「新建一个集合型键」的场景：`src/t_hash.c` 的 HSET 新建路径、`src/t_list.c` 的 LMOVE/RPOPLPUSH 目标键、`src/t_zset.c` 的 ZADD 新建、`src/t_set.c` 的 SADD 新建、`src/t_array.c`、以及 `src/module.c` 的模块写接口。`setKey` 的调用者是「写一个字符串或整体替换」的路径：`src/t_string.c` 的 `setGenericCommand` 与 `getsetCommand`、MSET 家族、`src/bitops.c` 的 BITFIELD、`src/geo.c` 的落库、`src/sort.c` 的 STORE 落库、`src/t_set.c` 与 `src/t_zset.c` 的落库命令、以及 `src/module.c` 的模块写接口（那里带 `SETKEY_NO_SIGNAL`，因为模块自己管追踪失效）。`dbSyncDelete` 的调用者是 `src/db.c` 的 `delGenericCommand`（DEL 的同步分支）、条件删除路径（按 `lazyfree-lazy-user-del` 在 `dbAsyncDelete` 与 `dbSyncDelete` 之间二选一）、`src/t_string.c` 的 `getdelCommand`，以及 `src/rdb.c` 载入时的重复键处理（`RDBFLAGS_ALLOW_DUP` 模式下先删旧键再装新键）。

### 删除的两阶段与引用计数

`dbGenericDelete` 最开始用 `kvstoreDictTwoPhaseUnlinkFind` 只找到条目而不摘除——中间的步骤会调模块钩子（`keyMetaOnUnlink`、`moduleNotifyKeyUnlink`），钩子可能读写字典、进而移动条目。为在钩子期间保住旧对象，先 `incrRefCount(kv)` 把引用计数从 1 抬到 2；在异步释放之前又必须先 `decrRefCount(kv)` 降回 1——注释写明「否则引用计数可能大于 1，`freeObjAsync` 就不起作用」。`signalDeletedKeyAsReady` 唤醒阻塞在这个键上的客户端，然后从 `db->expires` 里删掉过期条目（条件：`kvobjGetExpire(kv) != -1`）。异步路径把值交给 `freeObjAsync` 后，用 `kvstoreDictSetAtLink(db->keys, slot, NULL, &link, 0)` 把主字典里的槽位置成 NULL，避免后台线程释放完之后字典再二次释放；最后 `kvstoreDictTwoPhaseUnlinkFree` 真正完成摘除。同步路径上真正释放值的是字典类型 `dbDictType` 的析构回调 `dictDestructorKV`（其最后一句 `decrRefCount(kv)`），`dbGenericDelete` 自己不去释放。最后（除非带 `DB_FLAG_NO_UPDATE_KEYSIZES`）`updateKeysizesHist` 把键的体积从直方图里减掉。

## 一次操作里数据怎么变


### 一次 SET 覆盖已有键

执行 `SET k v`（不带 TTL 选项）：命令实现调 `setKey`，`setKeyByLink` 以加或改模式查一次——`lookupKeyWriteWithLink` 发现键已存在，拿到条目链接与旧值。走已存在分支：`dbSetValue` 传 `overwrite=1`、`keepTTL` 为假——先把旧模块元数据位丢掉、给旧对象加引用计数以在模块回调期间保住它，然后调 `keyMetaOnUnlink`、`moduleNotifyKeyUnlink`（当作 unlink + add），唤醒等在这个键上被删除的阻塞者，减旧对象引用计数，再 `dbRefreshLink` 确认链接还指向原位（模块钩子可能动过）。旧值与新值引用计数都是 1、编码都不是 EMBSTR、也没有模块元数据要释放时，就地交换二者的 `type`/`encoding`/`ptr`：旧对象留在库里、新值对象被换出去等着释放；否则造一个新的键值对象写回原位，并删掉 `db->expires` 里那条 TTL 记录（带 `SETKEY_KEEPTTL` 时则把旧 TTL 搬进新对象）。接着依次发 `overwritten` 通知、类型变了再发 `type_changed`、新值是列表则按类型是否变化唤醒相应等待者；回到 `setKeyByLink` 末尾 `keyModified`：更新 LRM 时间戳，若没带 `SETKEY_NO_SIGNAL` 就 `touchWatchedKey` 通知 WATCH 客户端并 `trackingInvalidateKey`。键大小直方图与槽位占用也相应更新。

### 一次新增与一次删除的字段变化

`HSET h f v` 在一个不存在的键上：`dbAdd` 构造空规格，`dbAddInternal` 用 `kvobjSet` 造出把键名内嵌的键值对象并给它初始老化分，通过 `kvstoreDictSetAtLink` 写进 `db->keys` 的对应槽位字典；没有过期位，所以 `db->expires` 不变；发一条 `new` 通知，更新键大小直方图，把 `*valref` 改写为库内对象返回。之后同一键被其它命令反复改，直方图会按新长度再调。再后来一条 `DEL h`：`dbGenericDelete` 两阶段摘链找到条目，先抬引用计数撑过模块回调（这里没有模块元数据，`keyMetaOnUnlink` 之类不做什么），唤醒等在这个键上被删除的阻塞者，把引用计数降回 1，从 `db->expires` 删掉过期条目（若有），同步路径下由字典析构回调 `dictDestructorKV` 对键值对象做最后一次 `decrRefCount` 把它释放，最后 `updateKeysizesHist` 把它的体积从直方图里减掉。键从主字典消失；如果配置开启了惰性删除，则 `db->keys` 里先置 NULL，值交给后台线程释放。

## 边界与常见误解


1. **「`dbAdd` 可以用来覆盖已有键」——不能。** 它只用于键确定不存在的新增，并直接假定槽位、link 都是可用的。
2. **「`setKey` 默认保留原 TTL」——不会。** 默认把键变成持久键（删掉 `db->expires` 条目）；只有 `SETKEY_KEEPTTL` 才把旧 TTL 搬进新对象。
3. **「覆盖只是换值，不触发模块回调」——会触发。** 注释写明它被当作 unlink + add 两步，旧值摘除时调模块的 unlink 回调。
4. **「`UNLINK` 一定异步释放」——不一定。** `freeObjAsync` 先算释放代价，只有超过 `LAZYFREE_THRESHOLD`（64）且引用计数为 1 才交给后台线程，否则就地 `decrRefCount`。
5. **「`DEL` 一定同步释放」——跟配置走。** `dbDelete` 跟随 `lazyfree-lazy-server-del`（默认关闭，等同同步）；`DEL` 命令的 `delGenericCommand` 里 `lazy ? dbAsyncDelete : dbSyncDelete` 决定分发。
6. **「删过期字典条目会释放 kvobj」——不会。** 过期条目没有析构回调；kvobj 的所有权在主字典，字典摘除时的析构回调才减它的引用计数。
7. **「替换永远重新分配对象」——不一定。** 满足条件（双方引用计数为 1、非 EMBSTR、无模块元数据）时就地交换三个字段，旧对象留在库里、新对象换出去释放。

8. **「`setKey` 预先查过一次键，插入时不会重复查」——取决于模式。** 带 `SETKEY_ALREADY_EXIST` 时直接取用调用方的 link 不再查；带 `SETKEY_DOESNT_EXIST` 时直接新增；只有都不带的加或改模式才会查一次，查是通过 `lookupKeyWriteWithLink` 完成的（它按写意图做查找与过期判定，见 c01）。
9. **「新增键时 `db->expires` 不会有任何改动」——带过期位时会有。** `dbAddInternal` 在 `spec->metabits` 带过期位时调 `setExpireByLink` 写入过期时间，并同步过期字典对应条目。
10. **「`dbAdd` 之后调用方可以释放传入的值对象」——不能。** 注释写明值的引用计数不会被加一，调用方事后不能再对旧值 `decrRefCount`；存进库里的可能是重新分配后的对象，必须用 `*valref` 返回的那个。

## 关键取舍


**源码事实：** 新增与覆盖分成两个入口，`setKey` 内部再按「键在不在」分派；`dbAdd` 只能用于键原先不存在的场景。**源码事实：** `setKey` 默认重置 TTL，只有 `SETKEY_KEEPTTL` 才保留。**源码事实：** 覆盖被当作「unlink + add」两步，模块的 unlink 回调照常触发。**源码事实：** 删除走两阶段摘链，模块钩子期间不真正摘除。**源码事实：** 异步释放有代价门槛（`LAZYFREE_THRESHOLD` 为 64）和引用计数门槛，不是无条件慢释放。**源码事实：** 过期字典的条目没有析构回调，kvobj 的所有权始终在主字典。

**架构推论：** 「删除时先 `incrRefCount` 再 `decrRefCount`，且 decr 必须早于 `freeObjAsync`」这一串操作，是为了让模块 API 在删除途中仍能安全访问该键的值；代价是删除路径上多了几次引用计数操作，且任何在 `freeObjAsync` 之后还持有该 kvobj 指针的代码都会踩空。**架构推论：** 惰性释放只对「大对象」有意义——小对象异步释放的调度开销大于直接释放的收益，所以用代价门槛把大部分删除留在主线程；主核若实现异步回收，同样的阈值与「引用计数为 1」前提都得重新论证，因为主核的页/段回收粒度与 Redis 的对象粒度完全不同。**架构推论：** `setKey` 默认清 TTL 是一个容易被忽略的语义：它把「写值」和「设 TTL」拆成了两件事，命令层若想保留 TTL 必须显式传标志；这与主核的事务语义直接冲突——在主核里改值与改过期时间若不在同一个事务内，就会出现「读到旧值但 TTL 已变」的中间态，Redis 靠单线程命令原子性规避了这个问题。

### 惰性释放的门槛

异步删除不是无条件的：`freeObjAsync` 先估代价，超过 64 才交给后台线程，且要求引用计数为 1。大部分小对象留在主线程同步释放——调度开销大于收益。命令的语义、模块回调与引用计数规则都按「对象可能被别处持有」来写，因此删除路径上多了几次引用计数操作，任何在 `freeObjAsync` 之后还持有 kvobj 指针的代码都会踩空。

### 过期时间的重置

`setKey` 默认把键变成持久键：只有显式带 `SETKEY_KEEPTTL` 时才把旧过期时间搬进新对象并同步 `db->expires`。这一语义来自 SET 命令本身的约定（覆盖一个键应当清掉它的 TTL），写时实现的选择是「整体替换」把过期时间当作元数据重新处理。

### 就地交换的条件

只有「双方引用计数都是 1、编码都非 EMBSTR、没有模块元数据要释放」时才就地交换——这样就省掉一次对象分配与一次旧对象释放。引用了这个对象的东西（比如共享的字符串、模块持有的句柄）就不能走这条路，宁可多一次分配。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/db.c` | `dbAdd` | 新增键的低层入口：构造空元数据规格后转给内部插入实现 |
| `src/db.c` | `setKey` | 高层写入口：按「键在不在」分派到替换或新增，并统一处理 TTL、通知与追踪失效 |
| `src/db.c` | `dbDelete` | 删除键，释放方式跟随 `lazyfree-lazy-server-del` 配置 |
| `src/db.c` | `dbSyncDelete` | 删除键并同步释放值对象，不交给后台线程 |

### 符号与文件对应

- `src/db.c`：`dbAdd`、`dbAddInternal`、`dbAddByLink`、`setKey`、`setKeyByLink`、`dbSetValue`、`keyModified`、`dbDelete`、`dbSyncDelete`、`dbAsyncDelete`、`dbGenericDelete`、`delGenericCommand`。
- `src/server.h`：`kvSpec`、`SETKEY_ALREADY_EXIST` / `SETKEY_DOESNT_EXIST` / `SETKEY_KEEPTTL` / `SETKEY_NO_SIGNAL`、`struct redisDb`（`keys`、`expires`、`subexpires`）。
- `src/kvstore.c`：`kvstoreDictSetAtLink`、`kvstoreDictTwoPhaseUnlinkFind`、`kvstoreDictTwoPhaseUnlinkFree`；`src/kvobj.c`：`kvobjSet`、`kvobjGetKey`。
- `src/lazyfree.c`：`freeObjAsync`、`LAZYFREE_THRESHOLD`；`src/notify.c`：`notifyKeyspaceEvent`、`NOTIFY_NEW`/`NOTIFY_OVERWRITTEN`/`NOTIFY_TYPE_CHANGED`；`src/tracking.c`：`trackingInvalidateKey`。

### 相关的通知常量与键大小统计

`notifyKeyspaceEvent` 在 `src/notify.c`；用到的通知类常量（`NOTIFY_NEW`、`NOTIFY_OVERWRITTEN`、`NOTIFY_TYPE_CHANGED`）定义在 `src/server.h` 的键空间通知位里，对应的类名分别是 `new`、`overwritten`、`type_changed`。键大小直方图由 `updateKeysizesHist` 维护（`src/db.c`），槽位内存统计由 `updateSlotAllocSize` 更新。

## 参考



- [Redis 源码：db.c](https://github.com/redis/redis/blob/unstable/src/db.c)
- [Redis 文档：内存与延迟优化](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/)
- [Redis 命令：DEL](https://redis.io/docs/latest/commands/del/)
- [Redis 命令：UNLINK](https://redis.io/docs/latest/commands/unlink/)

- [Redis 源码：src/db.c 的 dbAdd / setKey / dbGenericDelete](https://github.com/redis/redis/blob/unstable/src/db.c)
- [Redis 源码：src/lazyfree.c 的 freeObjAsync](https://github.com/redis/redis/blob/unstable/src/lazyfree.c)
- [Redis 文档：UNLINK 命令与惰性释放配置](https://redis.io/docs/latest/commands/unlink/)

- [Redis 文档：SET 命令（含 KEEPTTL 语义）](https://redis.io/docs/latest/commands/set/)
- [Redis 源码：src/kvstore.c（按槽位组织的字典集合）](https://github.com/redis/redis/blob/unstable/src/kvstore.c)
- [Redis 文档：键空间通知（NOTIFY_* 类名）](https://redis.io/docs/latest/develop/reference/notifications/)

## 与主核 / AI 的关系

写侧的三段式——「新增原语 / 高层写入口 / 删除包装」——对主核有直接参考价值：把「这个键存在吗」的判断收敛到唯一入口，可以避免每个写命令各自实现一遍存在性检查与 TTL 处理。但主核的多写者并发让「存在性判断 + 写入」不再能是一个原子步骤，Redis 靠单线程命令执行消掉的竞态，在主核里必须靠锁或事务来补。

删除路径上的两阶段摘链与引用计数保护顺序，是主核实现「删除期间仍有并发读者」时可直接套用的模式：先让读者看见的是一个仍然有效的对象引用，摘除推迟到所有钩子跑完。AI 侧若用 Redis 存向量索引或对话缓存，删除一条 embedding 记录与维护 TTL 是两件事，`setKey` 默认清 TTL 这一点很容易在「更新向量」时被忽略，从而让本应过期的缓存变成永久键——在主核的存储层做类似操作时，过期时间应当与值同事务更新。
