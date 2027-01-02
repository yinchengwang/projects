---
project: redis
feature: keyspace-read-lookup
page_type: feature
schema_version: 2
refs:
  - path: src/db.c
    symbols: [lookupKeyRead, lookupKeyReadWithFlags, lookupKeyWrite]
---

# 键的读侧查找

<figure class="wiki-viz" data-viz="redis-c01-keyspace-read-lookup" data-kind="flow-chart" data-title="# 键的读侧查找"></figure>

## 一句话职责

Redis 把「按键找到值」收敛到一组查找入口上：命中时顺手做过期判定、访问时间更新与命中计数，未命中时补一条 `keymiss` 通知——读路径上全部副作用都在这一次查找里完成。

## 先讲个场景

一条 `GET k` 到达，命令实现不直接摸哈希表，而是调 `lookupKeyRead(db, key)`——读侧查找的统一入口。它内部先调 `dbFindByLink`：在主键空间的字典里按 `getKeySlot(key)` 找到对应的槽字典，再在这一槽的字典里散列出那条 entry。若命中，接着调 `expireIfNeeded` 判断这条键的过期时间是否已到；若已过期，就在主节点上把它删掉并同步传播（服务器此时不会把过期键返给客户端），而在只读副本上则只是回答「过期了」、不删。若键有效，查找会顺手更新它的访问时间（LRU/LFU）——`maxmemory-policy` 需要的最近使用信息就是在每次读的时候攒起来的——并把命中计数加一。若键不存在（或已过期），读路径会给键空间通知发一条 `keymiss` 事件并把未命中计数加一。所有这些动作都有开关：`LOOKUP_NOTOUCH`、`LOOKUP_NONOTIFY`、`LOOKUP_NOSTATS` 可以分别关掉它们，`LOOKUP_NOEFFECTS` 是一次关三个。到最后，调用方拿到的就是「一个 kvobj 指针」或「NULL」——过期与不存在对外完全一样。

## 数据结构长什么样


### lookupKey 的输入与输出

输入是一个 `redisDb *`、一个 `robj *key`（键名，`key->ptr` 是它的 sds 字符串）、一组 `LOOKUP_*` 标志，以及一个可选的 `dictEntryLink *link` 输出参数。返回值是 `kvobj *`：本版本把键与值统一为「键值对象」，命中时指向对象本身。`link` 的语义分三种：命中时指向该键在字典里的条目；未命中时指向这个键**应该被插进去的桶**；字典还没来得及分配（或键逻辑过期 / 被裁剪）时为 NULL。

### dbFindByLink 与按槽的字典

`db->keys` 是一个 `kvstore`：集群模式下按槽位拆分字典、非集群下可视为一个整体。`dbFindByLink` 先 `getKeySlot(key)` 得到槽号，再调 `kvstoreDictFindLink(db->keys, slot, key, &bucket)`，它在对应槽的字典里查找，返回条目链接或桶链接。因此一次查找由「算槽号 → 选字典 → 哈希探测」组成，同时带回「找到的条目」与「找不到时该插哪只桶」，写路径可以直接用后者插入，避免二次查找。

### 过期判定与 keyStatus

`expireIfNeeded` 返回 `keyStatus`：`KEY_VALID`（还有效）、`KEY_EXPIRED`（已过期但没删）、`KEY_DELETED`（已过期且已删）、`KEY_TRIMMED`（键处在槽位迁移的裁剪任务里）。它先查键是否在裁剪任务中，再查是否过期；过期时还需过几道关口：当前客户端是否带 `CLIENT_MASTER`（复制来的命令中键永不视为过期）、是否只读副本且没带强制删除、配置是否允许惰性过期删除、是否被暂停（`PAUSE_ACTION_EXPIRE`）、是否带 `EXPIRE_AVOID_DELETE_EXPIRED`。

### 过期标志与统计量

`LOOKUP_*` 标志在 `lookupKey` 里映射成 `expire_flags`：`EXPIRE_FORCE_DELETE_EXPIRED`（写意图且非只读副本）、`EXPIRE_AVOID_DELETE_EXPIRED`（`LOOKUP_NOEXPIRE`）、`EXPIRE_ALLOW_ACCESS_EXPIRED`、`EXPIRE_ALLOW_ACCESS_TRIMMED`。统计侧：`server.stat_keyspace_hits` / `stat_keyspace_misses` 两个十六位计数器，以及 `NOTIFY_KEY_MISS` 类的通知事件；两者都只对读路径生效（写路径被 `LOOKUP_WRITE` 排除）。

### 键值对象里与查找相关的字段

`kvobj` 同时挂着键名、值的类型与编码、值本身，以及两个与过期/淘汰有关的字段：一个是过期时间（对象是否带 TTL、TTL 在哪，由键空间的过期字典或对象自身字段承载，由 `keyIsExpired` 读取），另一个是访问时间戳 `lru`（`serving` 淘汰算法用它，LFU 策略下同一字段被当作频率与时间一起更新的计数）。查找路径会读它们、也会写 `lru`。`db->keys` 是主字典集合，`db->expires` 是另一本按同样方式组织的过期字典；`db->expires` 在每次查找时用来判断这个键有没有 TTL，两份表用同一个键名、同一个槽位路由，所以人和数据的对应关系是一对一的。`redisDb` 还记着 `id`（库编号，通知消息里带上它）、`avg_ttl` 等统计。

## 机制是什么



`src/db.c` 对外暴露三个查找入口：`lookupKeyRead`（纯读）、`lookupKeyReadWithFlags`（纯读且可带标志）、`lookupKeyWrite`（写意图）。三者的实质差别只有一行标志位，函数体都落到同一个内部实现 `lookupKey` 上。

`lookupKey` 的注释把它的副作用列成四条：

1. 键到达 TTL 时被过期掉；
2. 键的最近访问时间被更新；
3. 全局 keys hits/misses 统计被更新（`INFO` 里可见）；
4. 开启键空间通知时，未命中会触发 `keymiss` 事件。

返回值是 `kvobj *`——本版本把键和值统一成一个键值对象。找不到、或键在逻辑上已过期且被判为无效时，返回 NULL。

读与写的差别由 `LOOKUP_WRITE` 标志承载。全部标志定义在 `src/server.h`：`LOOKUP_NOTOUCH`（不更新访问时间）、`LOOKUP_NONOTIFY`（未命中不发通知）、`LOOKUP_NOSTATS`（不记命中统计）、`LOOKUP_WRITE`（准备写这个键）、`LOOKUP_NOEXPIRE`（做过期检查但不删键）、`LOOKUP_ACCESS_EXPIRED`（允许取到已过期的键）、`LOOKUP_ACCESS_TRIMMED`（允许取到正在被裁剪的槽位里的键），以及把前四个关掉的组合 `LOOKUP_NOEFFECTS`。

本页只讲读路径上的查找、过期判定与命中统计。插入与覆盖走 c02，主动扫描过期键走 c04，键空间通知的投递走 i02。

### 为什么有三个入口

读命令取到对象之后不应该改它；写命令则需要在必要时先把到期的键过期掉，好让写操作的行为一致。Redis 用 `LOOKUP_WRITE` 这个标志区分两者，并在 `lookupKey` 里按标志决定：是否强制删除过期键（只在写意图且非只读副本时）、以及是否计入读侧的命中/未命中统计。入口函数本身极薄：`lookupKeyReadWithFlags` 断言没有写标志，`lookupKeyWriteWithFlags` 加上写标志，只是为了把「意图」写在调用点上，便于阅读与静态检查。代价是查找不再是纯函数——副作用的先后顺序（先过期判定、再更新访问时间、最后记统计）成了一条隐式契约，任何绕过这三个入口直接碰字典的代码都会漏掉这些行为。

### 为什么键空间要分两本字典

键值字典回答「这个键存了什么」，过期字典回答「这个键什么时候过期」。两者分开的理由很直接：过期字典只装带过期的键，扫描过期键时遍历它是稀疏的集合，而不是把全部键过一遍；主字典的结构也因此不用为每个键是否带 TTL 多留一份索引路径。过期判断时，先看主字典里有没有这个键，再去过期字典里取它的到期时间（两本字典用同一个键名、按同一槽位路由）。代价是新增或删除带 TTL 的键时两本字典要一起维护、删除过期键时要两边都删——这由设置过期时间与删除路径承担。查找只读这两本表，不修改它们（除了过期删除）。

## 怎么实现的


**三个入口的差别。** `lookupKeyReadWithFlags` 先 `serverAssert(!(flags & LOOKUP_WRITE))`——断言调用方没有塞进写意图——再 `lookupKey(db, key, flags, NULL)`；`lookupKeyRead` 就是 `lookupKeyReadWithFlags(db, key, LOOKUP_NONE)`。`lookupKeyWrite` 转手给 `lookupKeyWriteWithFlags`，后者做的是 `lookupKey(db, key, flags | LOOKUP_WRITE, NULL)`。源码注释把两条路径的语义写明：读入口「不应在拿到对象之后再写这个键」，写入口则是「如果需要，顺手把到期的键过期掉」。

**查找本身。** `lookupKey` 第一步调 `dbFindByLink` 在主键空间 `db->keys` 里找。该函数的注释写明它一次返回两样东西：命中时 link 指向该键的条目，未命中时 link 指向「这个键应该被插进去的那只桶」，哈希表尚未分配时 link 为 NULL。也就是说一次哈希查找同时给出了「找到了什么」和「要插到哪里」。

**过期判定。** 命中后按标志拼出 `expire_flags`：`LOOKUP_WRITE` 且当前不是只读副本时加 `EXPIRE_FORCE_DELETE_EXPIRED`；`LOOKUP_NOEXPIRE` 加 `EXPIRE_AVOID_DELETE_EXPIRED`；`LOOKUP_ACCESS_EXPIRED` 加 `EXPIRE_ALLOW_ACCESS_EXPIRED`；`LOOKUP_ACCESS_TRIMMED` 加 `EXPIRE_ALLOW_ACCESS_TRIMMED`。然后交给 `expireIfNeeded`，返回非 `KEY_VALID` 就把结果置 NULL 并把 link 清空。

`expireIfNeeded` 的返回值语义写在 `src/db.c` 的注释里：`KEY_VALID` 表示键还有效；`KEY_EXPIRED` 表示已过期但没删；`KEY_DELETED` 表示已过期且已删；`KEY_TRIMMED` 表示键在槽位迁移的裁剪任务里。

**只读副本不删过期键。** `lookupKey` 先算 `is_ro_replica = server.masterhost && server.repl_slave_ro`，只有「带写意图且不是只读副本」才给出 `EXPIRE_FORCE_DELETE_EXPIRED`。源码注释给的理由是：在只读副本上强制删除会让副本与主节点不一致，因此禁止；但可写副本上必须允许，好让写命令的行为保持一致。注释还点出一个例外——写意图标志可能在只读命令执行期间被置上，因为命令触发的事件可能让模块追加写操作。

**访问时间更新。** 条件是「没带 `LOOKUP_NOTOUCH`」且「当前没有活跃子进程」（`hasActiveChildProcess()`，注释的理由是这时更新会引发 copy-on-write 狂潮）。更新策略由 maxmemory-policy 决定：带 LFU 标志走 `updateLFU`；否则，**只有不是 LRM 策略**时才写 `val->lru = LRU_CLOCK()`。注释明确写了「LRM policy should NOT update timestamp on reads」。

还有一条隐式注入：若当前客户端带 `CLIENT_NO_TOUCH`，且当前执行的命令不是 `touchCommand`（判断条件是 `server.executing_client->cmd->proc != touchCommand`），就临时补上 `LOOKUP_NOTOUCH`。语义是「这个客户端的访问不许影响 LRU」，而 `TOUCH` 命令恰恰就是要改 LRU 的，所以要给它开后门。

**统计与通知。** 命中时 `server.stat_keyspace_hits++`；未命中时先 `notifyKeyspaceEvent(NOTIFY_KEY_MISS, "keymiss", key, db->id)`，再 `server.stat_keyspace_misses++`。两处都被 `!(flags & (LOOKUP_NOSTATS | LOOKUP_WRITE))` 守住——写路径不计入读侧的命中统计。源码在这两处都留了 TODO：写侧要用独立的统计口径和独立的事件。

**退化路径。** 「逻辑上已过期」不等于「查不到」，但对外表现一致：`expireIfNeeded` 返回 `KEY_EXPIRED`（副本上，或带 `EXPIRE_AVOID_DELETE_EXPIRED`）时，键其实还留在字典里，查找却返回 NULL，同时 link 被清空。`lookupKeyWriteWithLink` 的注释把四种返回组合列清楚了：找到且有效 → 返回 kvobj、link 是键的条目；不存在 → 返回 NULL、link 是应插入的桶；已过期或被裁剪 → 返回 NULL、link 为 NULL（键可能还留在字典里）；字典尚未分配 → 返回 NULL、link 为 NULL。第三种情况下 link 为 NULL 是关键——调用方不能把它当作「可插入的桶」直接用，否则会把一个还没被物理删除的过期键重复插入。

**真实调用方。** 读侧最常见的是 `lookupKeyReadOrReply`（找不到就直接回错误回复），`src/t_string.c` 的 `getGenericCommand`、`src/t_hash.c`、`src/t_set.c`、`src/t_zset.c` 的读命令都走它。需要「查但别扰动 LRU」的场景用 `lookupKeyReadWithFlags`：`src/db.c` 的 `typeCommand` 与 `src/expire.c` 的 `expireCommand` 都带 `LOOKUP_NOTOUCH`。完全不想产生任何副作用的场景用 `LOOKUP_NOEFFECTS`：`src/blocked.c` 判断被阻塞的键是否已就绪、`src/module.c` 的模块读接口都这么写。写侧入口 `lookupKeyWriteOrReply` 是列表、集合、有序集合、哈希、流在「先取到对象再改它」时的标准取法。

### 过期的最后一步：deleteExpiredKeyAndPropagate

`expireIfNeeded` 通过所有关口之后，若调用方给了 `key` 就打 `deleteExpiredKeyAndPropagate(db, key)`；若只给了 `kv`，就先把键名从对象里取出来包成一个临时字符串对象再调，完之后释放它。这个删除不是静默的——它和普通写命令一样要走传播路径（把 DEL 记进 `also_propagate` 队列，见 a05），所以副本与 AOF 会看到这条删除。返回 `KEY_DELETED` 通知调用方「键已不在」。多数情况下调用方是 `lookupKey`，它把返回值置为空，再回到统计/通知分支：未命中计数加一、可能发 `keymiss`。

## 一次操作里数据怎么变



### 一次读命中的完整动作序列

设 `GET k` 命中一个有效的字符串键。命令实现在执行前调 `lookupKeyReadOrReply` → `lookupKeyRead(db, key)` → `lookupKey(db, key, 0, NULL)`：`dbFindByLink` 给出该键的条目链接与 `kvobj` 指针；`expireIfNeeded` 判断未过期（`keyIsExpired` 为假）返回 `KEY_VALID`；于是进入有效分支：先看当前客户端是否带 `CLIENT_NO_TOUCH`（若带且正在执行的不是 `TOUCH` 命令，则补上 `LOOKUP_NOTOUCH`），再检查是否有活跃子进程（有则跳过访问时间更新，避免写时复制的连锁反应）；没有的话，按 `maxmemory-policy`——LFU 走 `updateLFU(val)`，否则在非 LRM 策略下写 `val->lru = LRU_CLOCK()`。随后 `server.stat_keyspace_hits` 加一。返回的对象被命令层取出来编码成回复字节写进输出缓冲（b02），整个读路径没有修改字典结构本身。

### 一次未命中的变化

设 `GET k` 的键不存在。`dbFindByLink` 在对应槽字典里没找到，返回 NULL 并把「应插入的桶」写进 link（调用方通常传 NULL 不关心）。`lookupKey` 进入未命中分支：若未带 `LOOKUP_WRITE` 与 `LOOKUP_NONOTIFY`，调 `notifyKeyspaceEvent(NOTIFY_KEY_MISS, "keymiss", key, db->id)` 发一条键空间通知（是否真的投递取决于配置，见 i02）；再若未带 `LOOKUP_NOSTATS` 与 `LOOKUP_WRITE`，`server.stat_keyspace_misses` 加一。返回 NULL，调用方据此回复空。整个过程不改字典、不写 `lru`、不影响过期结构——未命中只是一次读操作。若键存在但已过期且未删（只读副本上的情形），走的也是同一分支：键对象留在字典里，但对调用方而言与不存在完全等价，同样计入未命中。

### 一次读过期的键会怎样

设 `GET k` 命中的键 TTL 已到，且当前是主节点、正在执行写意图的查找（比如 `SET` 之前先要取旧值）。`expireIfNeeded` 依次通过：不在裁剪任务里、确实过期、不是主客户端、不是只读副本、配置允许惰性删除、没带避免删除标志、过期动作没被暂停——于是调 `deleteExpiredKeyAndPropagate(db, key)`：把键从主字典与过期字典里删掉，把这条删除登记进传播队列（见 a05），返回 `KEY_DELETED`。回到 `lookupKey`：结果置 NULL、`link` 置 NULL，进入未命中分支（若带写标志则不记读侧统计与通知）。对调用方而言，它拿到的是一次「没找到」。而在只读副本上，同样的 TTL 已到只会让 `expireIfNeeded` 返回 `KEY_EXPIRED`：键仍在字典里，查找返回 NULL 且 `link` 为 NULL——调用方不能据此直接插入，否则会与主节点的 DEL 重放撞车。两种情形对外都是「查不到」，内部却一个删了、一个没删。

## 边界与常见误解


1. **「查找是纯函数」——不是。** `lookupKey` 有四个副作用：过期删除、访问时间更新、命中/未命中统计、未命中通知；只是每个都能用标志关掉。
2. **「过期键在查找里一定被删除」——不一定。** 在只读副本上 `expireIfNeeded` 只返回 `KEY_EXPIRED` 不删；带 `LOOKUP_NOEXPIRE`、暂停过期、或 `masterhost != NULL` 且无强制删除时同样不删。
3. **「`lookupKeyWrite` 与 `lookupKeyRead` 是两段不同的代码」——不是。** 两者都是 `lookupKey` 的薄包装，差别只在 `LOOKUP_WRITE` 标志。
4. **「写路径也会记进 keyspace hits/misses」——不会。** 统计与未命中通知被 `LOOKUP_WRITE` 挡住；源码在此处留了 TODO，写路径的统计要另立口径。
5. **「副本上过期的键可以随便读」——不是。** 过期键在副本上被逻辑隐藏，返回 NULL，键留在字典里等主节点的 DEL。
6. **「查找返回 NULL 就一定可以插入」——不是。** 只有「未命中且字典已分配」时 `link` 才指向可插入的桶；逻辑过期或被裁剪时 `link` 是 NULL，直接插入会重复。
7. **「带 `LOOKUP_ACCESS_EXPIRED` 能拿到过期键的值」——能。** 该标志让 `expireIfNeeded` 直接返回 `KEY_VALID`（过期检查前返回），调用方于是拿到对象。

8. **「命中即一定记一次 hit」——不一定。** 带 `LOOKUP_NOSTATS`、或带 `LOOKUP_WRITE`、或客户端在 `NO-TOUCH` 下用 `LOOKUP_NOTOUCH` 时，统计的计数规则不同；`ttl`、`exists`、`type` 等命令用带 `NOTOUCH` 的标志或走的是不统计标志的路径时可以绕开计数。
9. **「`db->keys` 在数据库里只有一个字典」——不是。** 它是一个按槽位组织的字典集合（kvstore）；集群模式下每个槽一个字典，路由由 `getKeySlot(key)` 决定，主从或导入期间另有限制（`clusterCanAccessKeysInSlot`），这些都在 `expireIfNeeded` 与 `dbFindByLink` 里体现。

## 关键取舍


**源码事实：** 读与写的差别被压缩成标志位而不是两套函数，三个入口函数本身极薄，只做断言与标志拼装。**源码事实：** 查找的四个副作用各自可关，`LOOKUP_NOEFFECTS` 就是四个「不做什么」标志的组合。**源码事实：** 只读副本不删过期键，只返回 `KEY_EXPIRED`；可写副本允许删。**源码事实：** 写路径的命中/未命中统计与通知被显式排除，源码留有 TODO。**源码事实：** 有活跃子进程时不更新访问时间。

**架构推论：** 把过期检查塞进查找而不是各命令自己判断，意味着「读到一个逻辑上已过期的键」与「读到一个不存在的键」对调用方完全等价，命令层不必再关心 TTL；代价是查找不再是纯函数——副作用的先后顺序（先过期判定、再更新访问时间、最后记统计）成了一条隐式契约，任何绕过这三个入口直接摸字典的代码都会漏掉这些行为。**架构推论：** 「副作用可关闭」而不是「拆出无副作用版本」，是为了给 SCAN、KEYS 这类遍历命令留一条不污染 LRU、不虚增 hits/misses 的路；`src/db.c` 的 `scanCallback` 正是直接调 `expireIfNeeded` 而不是 `lookupKeyRead`，就是为了既跳过过期键又不计入读侧统计。**架构推论：** 把删除过期键的权利收在主节点（副本只判不删），是把副本一致性交给主节点 DEL 传播来保证；主核若做多副本，需要一套等价的「谁有权删除」仲裁，否则副本之间会在同一条键上分叉。

### 副作用的可关闭性

四个副作用都各自挂着一个 `LOOKUP_*` 标志，而且有一个组合 `LOOKUP_NOEFFECTS`。为什么不用「一个无副作用的独立查找函数」？因为调用点的需求各不相同：`SCAN` 要跳过过期键但不想污染 LRU；`type`/`expire` 读键但不该改访问时间；`blocked.c` 判断等待的键是否就绪时需要完全无副作用的读取（不删、不统计、不通知）。用标志位把这些需求塞进同一条热路径，避免维护多份几乎相同的查找代码——代价是函数体要读一堆条件判断，且每个调用点都要自己记得该带哪些标志。

### 过期删除权归主节点

只读副本上发现过期键只返回 `KEY_EXPIRED`，不删；主节点则在写意图下强制删除并传播。这样副本数据与主节点一致，过期删除不会各自为政。但可写副本必须允许删除，否则写命令在可写副本上的行为会与主节点不一致。集群导入期间（假的主客户端）键永远视为有效，避免误删仍在使用的数据。删除权与一致性之间的平衡，集中在这几个标志与 `expireIfNeeded` 里的判断顺序上。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/db.c` | `lookupKeyRead` | 纯读查找入口，等价于带 `LOOKUP_NONE` 的带标志版本 |
| `src/db.c` | `lookupKeyReadWithFlags` | 纯读查找的可配置版本，断言标志里不含写意图 |
| `src/db.c` | `lookupKeyWrite` | 写意图查找入口，内部追加 `LOOKUP_WRITE` 标志 |

### 符号与文件对应

- `src/db.c`：`lookupKey`（约 302 行）、`lookupKeyReadWithFlags`（372）、`lookupKeyRead`（379）、`lookupKeyWriteWithFlags`（389）、`lookupKeyWrite`（393）、`lookupKeyReadOrReply`（408）、`keyIsExpired`、`expireIfNeeded`（约 3143 行）、`deleteExpiredKeyAndPropagate`、`deleteExpiredKeyAndPropagate`、`dbFindByLink`（3269）、`dbFind`（3259）。
- `src/server.h`：`LOOKUP_*`、`EXPIRE_FORCE_DELETE_EXPIRED` 等过期标志、`CLIENT_NO_TOUCH`、`PAUSE_ACTION_EXPIRE`、`keyStatus` 枚举。
- `src/kvstore.c`：`kvstoreDictFindLink`；`src/evict.c`：`keyIsExpired`、`updateLFU`；`src/notify.c`：`notifyKeyspaceEvent`。

### 其它文件里的相关符号

- `src/kvstore.c`：`kvstoreDictFindLink`、`kvstoreDictGet`；`src/kvobj.c`：`kvobjGetKey`、`dictGetKV`。
- `src/server.h`：`struct redisDb`（含 `keys`、`expires`、`id`、`avg_ttl`）、`kvobj` 的 `lru` 字段位置。
- `src/notify.c`：`notifyKeyspaceEvent`；`src/expire.c`：`expireCommand`、`setExpire`、`getExpire`。

## 参考



- [Redis 源码：db.c](https://github.com/redis/redis/blob/unstable/src/db.c)
- [Redis 文档：键空间通知](https://redis.io/docs/latest/develop/pubsub/keyspace-notifications/)
- [Redis 命令：TYPE](https://redis.io/docs/latest/commands/type/)
- [Redis 命令：INFO](https://redis.io/docs/latest/commands/info/)

- [Redis 源码：src/db.c 的 lookupKey 与 expireIfNeeded](https://github.com/redis/redis/blob/unstable/src/db.c)
- [Redis 文档：键过期与键空间通知](https://redis.io/docs/latest/develop/reference/notifications/)
- [Redis 文档：键空间概览](https://redis.io/docs/latest/develop/use/keyspace/)

- [Redis 文档：键空间与数据库命令](https://redis.io/docs/latest/commands/select/)
- [Redis 源码：src/expire.c（过期时间设置与删除）](https://github.com/redis/redis/blob/unstable/src/expire.c)
- [Redis 文档：过期字典与主动过期机制说明，见配置项 hz 与 active-expire-effort](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)

## 与主核 / AI 的关系

「一次查找带齐过期判定、访问时间与统计」是主核存储层读路径可以直接借用的形状：把跨层的一致性检查收进唯一的入口，命令层就只面对「有值 / 没值」两种结果，不必在每条读命令里重写 TTL 判断。主核是多写者引擎，Redis 这套「查找即过期判定」依赖单线程顺序执行才成立——并发事务下两个写者同时命中同一个过期键时，谁来真正删除、删除要不要走事务日志，都得由主核自己定义，不能照搬 Redis 的就地删除加 DEL 传播。

AI 侧若用 Redis 承担向量缓存或会话缓存，命中统计与 `keymiss` 通知是观察缓存命中率的天然数据源；但要注意 `lookupKeyWrite` 不计入命中统计，用写路径做压测会让 `INFO` 里的 `keyspace_hits/misses` 失真。另外 `CLIENT_NO_TOUCH` 与 `TOUCH` 的后门规则说明：一旦把缓存访问权交给不同的客户端身份，LRU/LFU 的老化行为会随客户端角色变化，缓存的淘汰分布也会跟着变。
