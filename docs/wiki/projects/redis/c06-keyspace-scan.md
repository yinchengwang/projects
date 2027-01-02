---
project: redis
feature: keyspace-scan
page_type: feature
schema_version: 2
refs:
  - path: src/db.c
    symbols: [scanGenericCommand]
---

# 键空间游标扫描

<figure class="wiki-viz" data-viz="redis-c06-keyspace-scan" data-kind="flow-chart" data-title="# 键空间游标扫描"></figure>

## 一句话职责

Redis 的 SCAN 家族靠一个不透明的游标把「遍历整个键空间」拆成多次可中断的调用：每次尽量返回 `COUNT` 个元素，超预算就带着新游标返回，调用者重复调用直到游标归零。

## 先讲个场景

`SCAN` 用来遍历整个键空间而不阻塞服务器：客户端拿着一个游标反复调用，每次服务端只扫一小段，把新游标和这一批键返回；游标归零就表示结束。它背后是 `scanGenericCommand`，HSCAN、SSCAN、ZSCAN 也共用这一个实现——区别只在第二个参数 `o` 是不是 NULL：为 NULL 时遍历当前数据库的键空间，否则遍历那个集合对象内部的元素。游标对调用方来说是合不透明的黑盒数字：你只负责原样把它传回来，不需要理解它；服务端用 `parseScanCursorOrReply` 解析（不是合法数字就回 `invalid cursor`）。过程中要过滤：`MATCH` 给一个模式，`COUNT` 是个提示（想一次扫多少个，但不是保证），`TYPE` 只适用于键空间扫描，`NOVALUES` 只适用于 HSCAN。不同的编码走不同的路：大型的哈希表（SET/HASH 的 HT 编码、ZSET 的跳表字典、或整个键空间）才做增量游标扫描；紧凑的 listpack、intset 之类一次全部返回、游标直接归零。每次返回的结果都可能超过 COUNT，也可能一个都匹配不上却带着非零的游标。

## 数据结构长什么样


### scanData 与结果载体

`scanData` 是传给扫描回调的上下文：`keys`（结果容器，一个 `vec`，带有栈上 256 格的临时数组 `keys_stack`）、`o`（被扫对象或 NULL）、`type`（要匹配的关键字类型，`LLONG_MAX` 表示不用类型匹配）、`typename`（类型名字符串）、`pattern`（模式串，NULL 表示不做匹配）、`sampled`（已访问条目计数）、`no_values`（HSCAN 的 NOVALUES）、`db`（当前库）。回调把命中的键（键空间扫描是 `sds`，集合是成员指针，哈希是 `HashEntry`，有序集合是跳表结点的借用指针）推入 `keys`，这些指针都是**借用**自字典或对象，不拥有所有权；扫描结束后由 Step 3 把它们复制进客户端回复缓冲。`vec` 里的指针在拼回复时依然有效，因为回复是在同一次命令执行里同步构造的。

### 各类扫描载体的「游标」含义

**键空间**：`kvstoreScan` 的游标是复合整数——高 48 位是哈希表内的扫描位置，低位是字典（槽位）序号；当前字典扫完时它负责找到下一个非空字典继续，找不到返回 0。**集合/哈希的 HT 编码**：内部就是一张字典，游标直接交给 `dictScan`（反向二进制进位法，rehash 期间安全，详见 e02）。**有序集合的 BTREE 编码**：`zbtreeScan` 返回自己的 `uint64_t` 下一个游标。**紧凑编码**：不用游标，游标固定为 0。集群模式下的“被跳过的字典”：`scanShouldSkipDict` 转调 `accessKeysShouldSkipDictIndex`，后者查询 `clusterCanAccessKeysInSlot`，正在被原子迁移导入的槽字典整个跳过。

### 游标在字典里到底编码了什么

`dictScan` 的游标是一个无符号整数，按哈希表当前的掩码位解释：低几位对应桶号，高位的模式位表示「已经走过的层级」。字典扩容时掩码变宽，同一游标在新掩码下对应的桶包含原桶里的所有条目映射到的新位置（因为新位置是旧位置的超集）；缩容时则相反。算法就是在这个二进制结构上按位进位并结合哈希函数最低位补全扫描，使得整个表能被完整覆盖。这也解释了为什么游标不能当成「第 N 个桶」：掩码一变，同一个数字对应的桶位置就变了。

### 集合类的字典从哪里取

- SET 若编码为 HT，`o->ptr` 直接就是那张字典；
- HASH 若编码为 HT，`o->ptr` 也是字典（哈希表里每个条目是一个 `HashEntry`，字段在 key 位，值挂在 entry 上）；
- ZSET 若编码为 SKIPLIST，`o->ptr` 是 `zset` 结构，扫描取它内部的 `zs->dict`（成员到跳表结点的映射），而回复时靠结点指针拿到成员的 sds 与分值；
- SORTED SET 的 BTREE 编码走另一条：`zbtreeScan` 带自己的游标与元素表示，返回的是 `uint64_t` 的下一个游标。

### 结果容器 vec 与回复

`vec` 是一个可增长的指针数组，初始化时用一块栈上 256 项的区域 `keys_stack`，超出后才去堆上分配；`vecPush` 追加借用的指针，`vecRelease` 在回复后释放堆上的部分。因为收集只发生在同一轮命令执行内，而回复在这期间同步构造，借用指针不会失效。

## 机制是什么


`src/db.c` 的 `scanGenericCommand` 是 SCAN、HSCAN、SSCAN、ZSCAN 的共同实现。函数的第二个参数 `o` 决定遍历对象：`o` 为 NULL 时遍历当前数据库的键空间；否则遍历这个集合对象内部的元素。它的开头有一句断言：对象必须是 NULL，或者是集合、有序集合、哈希三者之一。

**游标是调用方无法解释的黑盒。** 命令的游标参数由 `parseScanCursorOrReply` 解析——不是合法数字就回 `invalid cursor`。`scanGenericCommand` 拿到的游标只用于「从哪里继续」，返回给客户端时原样回传。

**`COUNT` 是提示而不是保证。** 源码注释写得很清楚：遍历时把最大迭代次数设为 `COUNT` 的十倍，「so if the hash table is in a pathological state (very sparsely populated) we avoid to block too much time at the cost of returning no or very few elements」——宁可少返回几个，也不让一次调用卡住。

**不同编码走不同遍历策略。** 源码第二步的注释给出判据：「if the object is encoded with a listpack, intset, or any other representation that is not a hash table, we are sure that it is also composed of a small number of elements. So to avoid taking state we just return everything inside the object in a single call, setting the cursor to zero to signal the end of the iteration.」也就是说紧凑编码一次性返回全部、游标归零，只有哈希表形态才做增量游标扫描。

本页只讲游标推进与结果裁剪。哈希表渐进 rehash 的实现本身在 e01，游标在 rehash 期间如何保持安全在 e02，键匹配之后的命令语义不在本页。

### 为什么游标扫描需要「反向二进制进位」

普通的 `for (i=0; i<n; i++)` 遍历在扫描过程中如果哈希表扩容或收缩（rehash），序号的含义就变了——同一个序号下可能是不同的桶，已扫过的键可能被漏掉。`dictScan` 用的游标推进方式保证：从游标 0 开始，如果哈希表在扫描期间发生 resize（扩容）或 rehash（同一大表的收缩），新表与旧表的桶序号之间满足一组位映射关系，按既定的游标算法继续扫，**已经在扫描开始前存在、且一直未被删除的每个桶都会被访问至少一次**。它不保证不重复（同一条目可能被访问两次），但保证不漏。`kvstoreScan` 把这一套扩展成多字典：游标高位放表内位置，低位放槽位字典序号，当前槽扫完就转到下一个非空槽。因此 SCAN 的语义是「最终完整性」而不是「一次性快照」。

## 怎么实现的


**选项解析。** 第一步逐个解析参数。`COUNT` 默认值是 10，小于 1 直接回语法错误。`MATCH` 记下模式串与长度，并且有特判：`use_pattern = !(patlen == 1 && pat[0] == '*')`——模式正好是 `*` 时等价于关掉匹配。`TYPE` 只在 `o == NULL`（键空间扫描）时允许，类型名经 `getObjectTypeByName` 解析；**未知名当前不报错**——源码里那句回错误的语句被注释掉了，旁边留着 `TODO: uncomment in redis 8.0`。`NOVALUES` 只允许用于 HSCAN，否则回 `NOVALUES option can only be used in HSCAN`。

**选取遍历载体。** 哈希表形态有三条：`OBJ_SET` 且编码是 `OBJ_ENCODING_HT`、`OBJ_HASH` 且编码是 `OBJ_ENCODING_HT`、`OBJ_ZSET` 且编码是 `OBJ_ENCODING_SKIPLIST`——有序集合取的是跳表里的那个字典 `zs->dict`。键空间扫描（`o == NULL`）则由 kvstore 提供多字典的遍历。

**哈希表形态的游标推进。** `maxiterations` 的算式是 `(count > LONG_MAX / 10) ? LONG_MAX : count * 10`。扫描上下文 `scanData` 装着：结果容器 `keys`、被扫对象 `o`、目标类型 `type`、模式串 `pattern`、已采样计数 `sampled`、`no_values`、类型名 `typename`、以及数据库 `db`。

集群模式下有一处削减：若 `o == NULL`、用了模式匹配、且启用了集群，就用 `patternHashSlot(pat, patlen)` 推断出这个模式只可能落在哪个槽——注释写的是「A pattern may restrict all matching keys to one cluster slot.」；`patternHashSlot` 在 `src/cluster.c`，只有当模式不含通配符、不含转义、且（要么整串匹配一个键、要么带非空哈希标签）时才返回具体槽号，否则返回 -1 表示不能削减。

推进循环是 `do { cursor = kvstoreScan(...) } while (cursor && maxiterations-- && data.sampled < count)`——键空间扫描调 `kvstoreScan(c->db->keys, cursor, onlydidx, scanCallback, scanShouldSkipDict, &data)`，集合内扫描调 `dictScan(ht, cursor, scanCallback, &data)`。循环继续的条件有三个：游标还没归零、迭代预算没用完、采样数还没达到 `count`。

`kvstoreScan`（`src/kvstore.c`）的游标是复合的：注释写明「During dictionary traversal, 48 upper bits in the cursor are used for positioning in the HT. Following lower bits are used for the dict index number」——高位是哈希表内的位置，低位是字典序号。当前字典扫完时，`kvstoreScan` 找下一个非空字典继续；找不到就返回 0，表示遍历结束。

**结果裁剪：扫描回调。** `scanCallback` 对每个被访问到的条目做四件事。

第一，**模式匹配**：`stringmatchlen` 不匹配就跳过——注意模式是在**取到键之后**才匹配的，过滤发生在遍历过程中而不是遍历之后。

第二，**过期检查**，只对键空间扫描生效：`expireIfNeeded(data->db, NULL, kv, 0) != KEY_VALID` 就跳过。源码注释点明这一条用的是 kvobj 而不是 robj，「to avoid robj creation」，并且强调检查顺序——先判过期，再判类型。

第三，**类型过滤**，也只对键空间扫描生效：若指定了类型名，未知类型（`LLONG_MAX`）会把所有键都跳过；已知类型则用 `objectTypeCompare` 比对，不匹配就跳过。

第四，**集合内部元素的过期**：集合成员用 `sEntryIsExpired` 判、哈希字段用 `hEntryIsExpired` 判，过期的成员/字段被跳过。

最后 `data->sampled++`——这个计数是**访问过的条目数**，不是返回给客户端的条数。循环条件里的 `data.sampled < count` 用的是它，所以带模式匹配时返回的条目数可能远少于 `COUNT`。

**紧凑编码的遍历。** 非哈希表形态各有分支：

- **集合（紧凑编码）**：回复长度固定发 2（游标 + 数组），游标恒为 0。长度是否延迟取决于 `deferred_len = use_pattern || setTypeHasExpireSupport(o)`——注释解释：带模式的集合长度未知；带成员过期的集合里「过期成员尚未被移除，所以回复长度事先也不知道」。迭代用 `setTypeInitIterator(&si, o, SET_ITER_SKIP_EXPIRED)` 直接跳过过期成员。
- **有序集合的 BTREE 编码**：走 `zbtreeScan(o->ptr, cursor, count, zsetBtreeScanReply, &data)`，这一支**是**带游标的，返回的下一个游标由 `zbtreeScan` 给出；回复可能走流式（`data.streaming`）或缓冲后统一发出两种路径。
- **哈希或有序集合的 LISTPACK 编码**：直接用 `lpFirst`/`lpGet`/`lpNext` 走一遍 listpack，游标恒为 0；哈希返回字段与值两列（`NOVALUES` 时只返回字段）。
- **哈希的 LISTPACK_EX 编码**：同样遍历 listpack，但每个字段后面跟着一个过期时间戳，`lpGetIntegerValue` 取出后用 `hashTypeIsExpired` 判断；因为可能有字段被过期，**长度总是延迟给出**。
- **哈希的模板编码**（`OBJ_ENCODING_TMPL_LP` 与 `OBJ_ENCODING_TMPL_ARRAY`）：用 `hashTypeInitIterator`/`hashTypeNext` 迭代，游标恒为 0。
- 落不到任何一支就 `serverPanic("Not handled encoding in SCAN.")`。

**回复格式。** 哈希表形态的回复固定是长度为 2 的数组：先回新游标，再回元素数组。有序集合的元素数组长度是元素数的两倍——每个成员后面跟着它的分值（分值直接从跳表节点上取）。键空间扫描与集合、哈希的元素数组则是每元素一项。

**键空间扫描里被跳过的字典。** `scanShouldSkipDict` 转调 `accessKeysShouldSkipDictIndex`，后者判 `clusterCanAccessKeysInSlot`——原子槽位迁移期间，正在被导入的槽里的键处于中间态，不能访问，因此整个字典被跳过。这个回调同时被 `dbRandomKey`、`keysCommand` 与 `scanCommand` 复用。

**真实调用方。** `src/db.c` 的 `scanCommand`（SCAN，传入 `o = NULL`）、`src/t_hash.c` 的 `hscanCommand`、`src/t_set.c` 的 `sscanCommand`、`src/t_zset.c` 的 `zscanCommand` 都调用它。后三者都先用 `lookupKeyReadOrReply` 取到对象并用 `checkType` 校验类型，然后在调用前后用 `updateSlotAllocSize` 修正内存追踪的槽位占用（因为遍历过程可能触发过期删除，键的分配大小会变）。注意 `scanGenericCommand` 的注释只写了「This command implements SCAN, HSCAN and SSCAN commands.」，但 ZSCAN 实际也走这里——这条注释与实际调用者不一致。

**退化路径。** 几种情况会让一次 SCAN 返回零个元素却带着非零游标：模式过滤掉了全部采样到的键；类型过滤掉了全部采样到的键；采样到的键都已过期。调用者必须靠「游标是否归零」判断是否结束，不能靠「本次返回了几个」。反过来，一次调用也可能返回**多于** `COUNT` 的元素——紧凑编码分支是一次性全量返回，哈希表分支在 `data.sampled` 达标前可能已经收集了超过 `count` 个匹配项。

### 游标循环中的三个停止条件与采集计数

循环 `do { cursor = kvstoreScan(...) } while (cursor && maxiterations-- && data.sampled < count)`：游标变为 0 表示整个遍历结束；`maxiterations--`（初值 `maxiterations = count*10`，溢出时取 `LONG_MAX`）是迭代预算——每调一次底层扫描算一次；`data.sampled < count` 由回调维护，回调一进来就 `data->sampled++`（无论最终是否被过滤），所以模式复杂、大部分键不匹配时，本轮很快会因为「访问了 count 个键」而停下，而不是一直扫到凑够 count 个匹配项。若哈希表非常稀疏（空桶多），迭代预算防止卡住，代价是可能返回很少或零个元素。集群削减：`if (o == NULL && use_pattern && server.cluster_enabled) onlydidx = patternHashSlot(pat, patlen)`，只在模式确实能落到唯一槽时缩小扫描范围，否则 `-1` 即全扫。`scanShouldSkipDict` 跳过迁移中的槽。

## 一次操作里数据怎么变



### 一次 SCAN 0 COUNT 100 MATCH user:* 的推进

客户端第一次调用 `SCAN 0 COUNT 100 MATCH user:*`：`scanCommand` 解析游标 0 后调 `scanGenericCommand(c, NULL, 0)`。选项段记下 `count=100`、`pattern="user:*"`、`use_pattern=1`。由于 `o==NULL`，进入哈希表形态路径：`maxiterations = 1000`；`scanData` 的 `pattern` 指向模式串、`sampled=0`、`db=c->db`；非集群下 `onlydidx = -1`。`do` 循环里 `cursor = kvstoreScan(c->db->keys, cursor, -1, scanCallback, scanShouldSkipDict, &data)`：`kvstoreScan` 从游标 0 开始，扫当前槽字典的若干桶，对每个条目调 `scanCallback`——`sampled` 先加一，然后按 `o==NULL` 取键名；`stringmatchlen` 判模式，不匹配就 `return`；匹配了再 `expireIfNeeded(db, NULL, kv, 0)`，已过期（KEY_EXPIRED/KEY_DELETED）就跳过；然后 `vecPush(keys, keyStr)`。`kvstoreScan` 返回新游标；循环条件仍成立（有游标、没超迭代、`sampled` 未到 100）就继续扫下一批，直到 `sampled >= 100` 或游标归零或迭代预算用完。最后 Step 3 回一个两元素数组：`[新游标, 匹配到的键数组]`；`vecRelease(&keys)`。若这一轮没匹配上任何键但游标非零，客户端仍应继续用新游标调用，直到得到 0。

### 第二次调用的延续

客户端拿到新游标 `cursor1` 后再次调用 `SCAN cursor1 COUNT 100 MATCH user:*`。`scanGenericCommand` 照旧解析选项、填 `scanData`；`cursor` 是非零的，`kvstoreScan` 从它指示的字典与大表位置继续，不会从头来；位于同一字典后面桶里的条目被依次回调，匹配的进入向量。若中途某客户端删了不少键、或写入了新键导致字典扩容，游标仍按新掩码继续——之前已经扫过的桶被映射到的位置也是新的编码所能覆盖的，所以整个遍历结束后，那些一直存在的键至少都被访问过一次。当 `kvstoreScan` 返回 0，循环条件为假，`addReplyBulkLongLong(c, 0)` 回给客户端游标 0，这一轮 SCAN 结束。如果这次调用中最后一个被扫条目的采样数刚好达到 `count` 而游标已归零，同样以 0 结束——两种情形对客户端没有区别：重新以 0 开始是新的一遍完整遍历。

### 一次 HSCAN 在紧凑编码上的即时返回

客户端对小哈希 `HSCAN h 0 MATCH f* NOVALUES`：`hscanCommand` 先 `lookupKeyReadOrReply` 取到对象并 `checkType`，再调 `scanGenericCommand(c, o, 0)`。这里 `o` 非 NULL 且是哈希，若编码是 LISTPACK，则不进入哈希表循环，直接走 `lpFirst(o->ptr)` 的逐项遍历：每次 `lpGet` 读出一个字段名，匹配模式就取它的值（`NOVALUES` 时跳过值）并 `addReplyBulkCBuffer` 写进回复；不匹配就把指针再往前进一格跨过值。回复开头 `addReplyArrayLen(c, 2)`、`addReplyBulkLongLong(c, 0)` 写明游标为 0，长度因用了模式而延迟（`replylen = addReplyDeferredLen(c)`），结束时 `setDeferredArrayLen(c, replylen, cur_length)` 回填实际条数。整个对象一次扫完，游标 0 告诉客户端遍历结束；调用返回前再用 `updateSlotAllocSize` 修正内存追踪——遍历中若触发了成员过期删除，键的分配大小已经变了。

## 边界与常见误解

1. **「本次没返回键就表示遍历完了」——不是。** 模式/类型过滤或过期都可能让本次返回零个元素却带着非零游标；结束只看游标是否归零。
2. **「一次最多返回 COUNT 个」——不保证。** 紧凑编码一次性全量返回；哈希表路径在 `sampled` 达到 `count` 之前已经收集的匹配项可能超过 `count`；`COUNT` 只是工作量提示。
3. **「COUNT 控制扫描的键数、所以也控制返回数」——`sampled` 计数是访问过的条目（含被过滤的），不是返回数。** 带 `MATCH` 时返回条数可以远少于 `COUNT`。
4. **「游标可以做算术、按页号理解」——不能。** 它是与哈希表位置和字典序号绑定的不透明值，服务的字典扩容、rehash 都会改变其含义；调用方只能原样回传。
5. **「SCAN 会访问每个键至少一次 → 所以看到的是快照」——不是快照。** 遍历过程中其它客户端可以改动键空间；SCAN 的保证只是「全表扫一遍期间一直存在的键，至少被返回一次」；在此期间被修改/删除/过期、或遍历中移动了位置的键可能漏掉或重复。
6. **「`TYPE` 写错类型名会报错」——当前不会。** 未知类型名对应的错误分支被注释掉了（留有 `TODO: uncomment in redis 8.0`），但该类型名会让回调把所有键都跳过。
7. **「`NOVALUES` 可用于 SCAN/SSCAN」——不行。** 只允许 `HSCAN`（对象类型须为哈希），否则回 `NOVALUES option can only be used in HSCAN`。

## 关键取舍


**源码事实：** `COUNT` 是提示，实际最多做十倍迭代，返回条数既可能少于 `COUNT` 也可能多于。**源码事实：** `MATCH` 为 `*` 时被当作关闭匹配。**源码事实：** `TYPE` 只在键空间扫描有效，未知名当前不报错（错误分支被注释，留有 8.0 的 TODO）。**源码事实：** `NOVALUES` 只允许 HSCAN。**源码事实：** 紧凑编码一次性返回并把游标置零，只有哈希表与 BTREE 编码走增量游标。**源码事实：** 过期与类型过滤发生在遍历过程中，不是遍历之后。**源码事实：** 集群下若模式可归约到单个槽，只扫那个字典。**源码事实：** 迁移中的槽整字典跳过。

**架构推论：** 游标不透明是有意的设计——调用者无法解释游标，Redis 就能在不破坏客户端协议的前提下替换底层遍历策略（哈希表、BTREE、listpack 各走各的），这是把「遍历键空间」做成稳定 API 的前提。代价是调用者无法把游标持久化后跨重启继续，也无法并发地用多个游标保证不重不漏。**架构推论：** 过滤在遍历过程中进行而不是遍历完再筛，是为了不让一次 SCAN 拉回整个键空间再丢掉大部分；代价是「返回条数」与「采样条数」不再等价，调用方无法用返回条数推断进度。**架构推论：** 紧凑编码一次性返回并把游标置零，是把「小对象不值得维护状态」这一判断编码进协议——它让 HSCAN/SSCAN 在小集合上变成 O(n) 的一次性操作，代价是这类命令在大集合退化到紧凑编码时会有一次明显的耗时尖峰。**架构推论：** 集群下按模式归约槽位，是把「模式扫描」从全节点扫描收敛到单槽扫描；但这个归约只在模式不含通配符时成立，含通配符时每个节点仍要扫自己的槽——主核做分布式扫描时，同样的「能否把谓词下推成键空间裁剪」问题会以类似形式出现。

### 游标协议：不透明、不保证不重复

SCAN 返回的游标被刻意做成调用方不应解释的数字（`parseScanCursorOrReply` 要一个合法无符号整数）。这种设计把哈希表 rehash 的细节完全藏在服务端，代价是客户端无法并行地在同一个迭代里“跳到某个位置”，也无法预估什么时候结束；好处是字典扩容、收缩、rehash 期间客户端可以放心继续用旧游标。SCAN 允许同一条目返回多次，不允许漏掉在全量遍历期间一直存在的条目。另外它是无状态的：服务端不为一次 SCAN 保存任何上下文（没有会话来记录游标到哪了），状态全在客户端手里回传的游标里——所以可以对键空间做多个并发的 SCAN 而互不干扰。

### 过滤顺序与开销

`scanCallback` 先做 `MATCH` 的 `stringmatchlen`（最快的拒绝对吧），再做 `expireIfNeeded` 与类型比较；键空间扫描用 kvobj 而非 robj 避免了为过期检查创建 robj；集合字段与成员的过期检查也只对非键空间调用。过滤在回调里进行而不是先收集再过滤——这样不匹配的条目不进 `keys` 向量、不占用「已收集」的内存，但它们仍然消耗 `sampled` 预算。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/db.c` | `scanGenericCommand` | SCAN 家族的共同实现：选项解析、按编码分派遍历方式、游标推进、模式/类型/过期三重过滤与回复组装 |

### 符号与文件对应

- `src/db.c`：`scanGenericCommand`（约 1926 行）、`scanCallback`（1775）、`scanCommand`（2297）、`parseScanCursorOrReply`（1857）、`scanShouldSkipDict`（1910）、`accessKeysShouldSkipDictIndex`、`accessKeysShouldSkipDict`。
- `src/kvstore.c`：`kvstoreScan`；`src/dict.c`：`dictScan`；`src/cluster.c`：`patternHashSlot`、`clusterCanAccessKeysInSlot`；`src/cluster_slot_stats.c` 等。
- `src/t_hash.c`：`hscanCommand`；`src/t_set.c`：`sscanCommand`；`src/t_zset.c`：`zscanCommand`、`zbtreeScan`、`zsetBtreeScanReply`。
- `src/server.h`：`scanData`、`NOTIFY_*` 之类与扫描无关的常量；`src/util.c`：`stringmatchlen`。

### 命令入口与键的类型

- `src/server.c` 的命令表中 `SCAN`、`HSCAN`、`SSCAN`、`ZSCAN`、`SORT_RO` 等各自落到上面列出的命令函数；扫描相关的 `SCAN` 类命令的键规格（首参数、是否允许 0 个键）由 `src/commands/` 下的 JSON 生成。
- `src/server.h` 里 `scanData` 的定义（`vec *keys`、`robj *o`、`long long type`、`sds pattern`、`unsigned long sampled`…）与 `LLONG_MAX` 哨兵值用于「不用类型匹配」。
- `src/util.c` 的 `stringmatchlen` 是通配模式匹配的实现；`src/db.c` 的 `accessKeysShouldSkipDictIndex` 供键空间扫描、随机键与 KEYS 共用。

## 参考



- [Redis 源码：db.c](https://github.com/redis/redis/blob/unstable/src/db.c)
- [Redis 文档：SCAN](https://redis.io/docs/latest/commands/scan/)
- [Redis 文档：键空间遍历](https://redis.io/docs/latest/develop/use/keyspace/)
- [Redis 命令：HSCAN](https://redis.io/docs/latest/commands/hscan/)

- [Redis 命令文档：SCAN](https://redis.io/docs/latest/commands/scan/)
- [Redis 命令文档：HSCAN](https://redis.io/docs/latest/commands/hscan/)
- [Redis 源码：src/db.c 的 scanGenericCommand 与 scanCallback](https://github.com/redis/redis/blob/unstable/src/db.c)

- [Redis 命令文档：SSCAN](https://redis.io/docs/latest/commands/sscan/)
- [Redis 命令文档：ZSCAN](https://redis.io/docs/latest/commands/zscan/)
- [Redis 源码：src/cluster.c 的 patternHashSlot](https://github.com/redis/redis/blob/unstable/src/cluster.c)

## 与主核 / AI 的关系

「不透明游标 + 采样推进 + 过滤前置」是主核做全表或全向量集合遍历时最值得直接借用的形状：不透明游标让底层存储结构可以自由更换遍历实现；过滤前置避免把无关数据拉回；`COUNT` 作为提示而非承诺，让调用方无法依赖精确的进度。

主核是多写者引擎，这一点与 Redis 的差别最大：Redis 的 SCAN 在单线程里遍历一个近乎静止的哈希表，返回的集合是一个近似快照；主核的扫描要与并发写入共存，扫描期间新写入的记录是否可见、已删除的记录是否会被返回，都需要主核自己定义可见性规则——是按扫描开始时的快照、还是按每条记录各自的事务可见性判定，两种语义给出的结果集合完全不同。

AI 侧用 SCAN 遍历向量集合做批量重算或清理时，要特别注意 Redis 的两条语义：`COUNT` 不保证返回条数，所以按返回条数估算剩余工作量会失真；而过滤在遍历中发生，被模式或类型过滤掉的键不会出现在任何一次返回里，因此「扫完了」只能由游标归零来判定，不能靠「这次返回为空」判定——后者在过滤掉全部键时会在同一游标上反复空转。
