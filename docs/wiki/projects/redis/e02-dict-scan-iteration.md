---
project: redis
feature: dict-scan-iteration
page_type: feature
schema_version: 2
refs:
  - path: src/dict.c
    symbols: [dictScan, dictGetIterator, dictNext, dictUnlink]
---

# 哈希表的反向遍历与安全游标

<figure class="wiki-viz" data-viz="redis-e02-dict-scan-iteration" data-kind="flow-chart" data-title="# 哈希表的遍历与安全游标"></figure>

## 一句话职责

dict 提供两套遍历：一套是**无状态游标扫描** `dictScan`——把进度编码进一个整数交给调用者保存，因此 rehash 期间表变大变小都不用重头再来；另一套是**有状态迭代器** `dictGetIterator` / `dictNext`——逐桶推进，可以在遍历途中安全地把元素摘出去（`dictUnlink`）。

## 先讲个场景

内部遍历一张字典有两条完全不同的路。**其一**是无状态的游标扫描：`dictScan` 从一个游标出发只走一步，返回下一个游标；游标是 0 表示遍历结束。推进方式不是普通的加一——那把游标的二进制位反过来、加一、再反回来，等价于**从高位往低位进位**。这样安排是为了保证：即使这张表在两次调用之间扩容或缩容了，已经扫过的位置也不会需要重扫，没扫的位置也不会被漏掉。rehash 期间字典有两张表，扫描时总是先扫小表的当前桶，再把游标在「扩展出来的」大表桶逐个扫完。**其二**是有状态的迭代器：`dictGetIterator`/`dictGetSafeIterator` 返回一个记着「第几张表、第几个桶、上次到哪个槽」的结构，`dictNext` 每次给出下一个条目。安全迭代器会让 rehash 暂停，这样调用方可以在遍历中删键；普通迭代器不改字典，但会在结束时校验一个指纹来发现被改动过。另有一条「摘链再释放」的删键路径：`dictUnlink` 先把条目从桶里摘下来但不释放它的键、值与条目内存，调用方用完之后再调 `dictFreeUnlinkedEntry`。

## 数据结构长什么样




### 游标与两张表的掩码

游标是一个整型 `unsigned long`（`SCAN` 里是 `unsigned long long`，经 `dictScan` 传入）。有效位由表的掩码决定：`m0 = DICTHT_SIZE_MASK(d->ht_size_exp[table])`，`v & m0` 是桶号。游标的其余高位被强行置 1（`v |= ~m`）以便反转向量在掩码范围内进位。`rev(v)` 是一段位交换循环：`s` 从机器字长的一半每次减半，`mask ^= mask << s` 生成交替的掩码，`v` 的两半互换，几轮后即完整位反转。

### dictIterator 的字段

`dictIterator` 里有 `dict *d`、`long index`（当前桶下标）、`int table`（扫到第几张表）、`int safe`、`dictBucket *bucket`（上一次返回的桶指针）、`int pos`（该桶内上一次返回的槽号）、`unsigned long long fingerprint`（普通迭代器开头的字典指纹）、`int prefetch`（是否开启预取）。初值由 `dictInitIterator` 设为 `table=0, index=-1, safe=0, bucket=NULL, pos=0, prefetch=0`；`dictGetSafeIterator` 再把 `safe` 置 1。

### 游标位与表掩码的对应

字典两张表的大小分别是指数 `ht_size_exp[0]`、`ht_size_exp[1]` 对应的 2 的幂；掩码 `m = size - 1` 的低 `exp` 位全为 1。游标 `v` 与掩码按位与就得到要扫的桶下标；其余高位被当作「游标进位用不到的空闲位」——推进前被置 1，以确保反向计数只在掩码的位内回绕。两张表并存时，`m0` 与 `m1` 的异或给出两表大小不同的那些位（大表多出的低位高位——确切说是大表掩码里小表掩码没有的位），`while (v & (m0 ^ m1))` 就是看这些位是否已全都为 0。桶号乘以桶的字节数（64）得到桶地址；桶里 `presence` 的每一位对应槽 `slots[i]`，链式桶的最后一个槽放的是子桶指针而非条目，且其 presence 位不会被置位。

### 回调收到的「槽位地址」是什么

`dictScanFunction` 的签名是 `(void *privdata, const dictEntry *de, dictEntry **plink)`。第三个参数 `plink` 不是紧跟在条目后面的 `next` 指针，而是「该条目所在的那个槽」的地址——根桶的 `slots[pos]` 或某个子桶的 `slots[pos]`（对于 no_value 的字典，槽里放的是键指针与标签位，按条目的访问器解读）。回调拿到这个地址就能把条目从链上摘下：若调用方要删除它，只需清掉该槽在 `presence` 位图里的那一位（或按标签把它当作键直接置空），之后扫描在重新读位图时就不会再看到它。这一设计替换了早期版本「传 `dictEntry**` 指向 next 链」的做法，使回调的删除不必去改链指针，也不会把尚未访问的条目移动位置。

### 迭代器的指纹怎么组成

`dictFingerprint(d)` 把字典的六个量——两张表指针、两张表的大小与已用元素数——按固定顺序灌进一个滚动哈希，每步把当前值左移若干位再异或下一个量（注释说用的是 Tomas Wang 的 64 位整数哈希）。这个指纹对「无论怎么改了字典都会变」：删一个条目改变了已用数、扩容改变了表指针和指数、rehash 过程中两张表的指针互换——任何一项变化都会（以很高概率）产生不同的指纹。普通迭代器在第一次 `dictNext` 时记下它，`dictResetIterator` 时再算一遍并断言相等，用来发现循环体中不合法地修改了字典。

## 机制是什么


**扫描游标是一个反向二进制计数器。** `src/dict.c` 的注释把算法讲得很清楚：起始时用游标 0 调函数，函数做一步迭代并返回新游标；新游标为 0 表示遍历结束。推进方式不是普通的 `v++`，而是「把游标的位反转、加一、再反转回来」。注释点明这套算法由 Pieter Noordhuis 设计。

为什么必须反转？因为哈希表大小恒为 2 的幂，键的位置由 hash 的低位决定。若表从 16 涨到 64（掩码从 4 位变 6 位），原来落在桶 `1100` 的键可能落到 4 个新桶里的任意一个。反转计数器让**高位先变**：已经扫过的低位组合不会被重复扫，表变大时游标可以直接继续往前，不用从头再来；表变小时同理，已经穷尽的高位变体不会被重扫。

**两张表怎么合并扫。** 注释解释：rehash 期间确实有两张表，但总是先扫小表，再把小表当前游标在**大表里的所有展开位置**都扫一遍——大表在这些位置上的桶与小表的桶是同一个键集合的扩展，这样就把两张表的问题化约成了一张表。

**迭代器是另一套东西。** `dictIterator` 记录当前表号 `table`、桶下标 `index`、当前条目 `entry`、下一个条目 `nextEntry`，以及两个模式位：`safe`（安全迭代，允许遍历期间修改 dict）与 `fingerprint`（普通迭代在收尾时校验 dict 是否被改过）。

**删键分两步。** `dictUnlink` 只把元素从桶链上摘下来，**不释放键、值与条目本身**；释放要另调 `dictFreeUnlinkedEntry`。源码注释给出动机：如果想先取出值再删，普通做法要查两次（先 `dictFind` 再 `dictDelete`），而 `dictUnlink` 让「摘链 → 用值 → 释放」变成一次查找。

本页只讲遍历与删键路径。rehash 的推进策略在 e01；SCAN 命令本身的游标语义与结果裁剪在 c06。

### 为什么要反向二进制游标

哈希表的桶数恒为 2 的幂，桶号是哈希值对掩码按位与的结果。普通遍历 「0、1、2、3…」 在表扩容时会失效：表从 16 个桶扩到 64 个，原来桶号 12（1100）的条目可能落到 011100、111100 等新桶；如果已经扫过旧表的 12 号桶，而新表的这些桶号排在「前面」，普通的顺序遍历将永远到不了它们——漏键。反向二进制计数器让游标**先变高位**：当游标已经走过 1100 时，所有以 1100 结尾的桶号都已经连同其在高位上的所有变体一起被扫过，扩容后新出现的桶恰恰都属于这些组合，因此不会漏。反过来缩容（16 → 8）：低位三位已经穷尽（因为高位的两个变体都扫过了），缩容后这些桶的组合不会重扫。这个方案还能天然处理 rehash 的双表：先扫小表的桶，再扫大表上由它扩展出来的所有桶（由 `m0 ^ m1` 的位控制循环次数），把双表问题化为单表。它完全无状态——不需要在服务端保存「扫到哪了」，游标在客户端手里。

## 怎么实现的


**`dictScan` 的骨架。** `dictScan` 本身只有一行，转调 `dictScanDefrag(d, v, fn, NULL, privdata)`——后者多带一组碎片整理回调，`dictScan` 传的是 NULL。

`dictScanDefrag` 的流程：

1. `dictSize(d) == 0` 直接返回 0（空表遍历立即结束）。
2. `dictPauseRehashing(d)`——源码注释写明原因：「This is needed in case the scan callback tries to do dictFind or alike.」回调里若做查找，查找会顺带推进 rehash，把正在扫的桶搬走。
3. **不在 rehash**：只扫表 0 的 `v & m0` 桶；然后 `v |= ~m0` 把掩码之外的位全置 1（注释：「Set unmasked bits so incrementing the reversed cursor operates on the masked bits」），再做 `rev(v)` → `v++` → `rev(v)`。
4. **正在 rehash**：先保证 `htidx0` 是较小的表、`htidx1` 是较大的表（源码里会交换）。扫小表的 `v & m0` 桶后，进入 do-while：扫大表的 `v & m1` 桶，同样做 `v |= ~m1` 加反转加一，循环条件是 `v & (m0 ^ m1)`——即「大小两表掩码不同的那些位还没被穷举完」。注释解释这一步：「Continue while bits covered by mask difference is non-zero」。
5. `dictResumeRehashing(d)`，返回新游标 `v`。

**`dictScanDefragBucket` 如何允许回调删元素。** 它遍历桶链时维护一个 `plink`（指向「上一个条目的 next 槽」或桶槽本身）。每次调 `fn(privdata, de, plink)` 之后检查：如果 `*plink` 仍然指向刚访问过的 `de`，说明回调没有删它，就把 `plink` 前进到 `&de->next`；否则说明回调已经把这条链摘了，`plink` 保持不动，指向回调留下的位置。源码注释写得很直白：「if `*plink` still pointing to 'de', then it means that the visited item wasn't deleted by fn()」。

**`dictGetIterator` 与 `dictNext`。** `dictGetIterator` 分配一个 `dictIterator` 并调 `dictInitIterator`，初值是 `table = 0`、`index = -1`、`safe = 0`、`entry = NULL`、`nextEntry = NULL`、`prefetch = 0`。`dictGetSafeIterator` 在此基础上把 `safe` 置 1。

`dictNext` 的循环体分两支：

- **`entry == NULL`（要取下一个桶）**：若是第一次取（`index == -1 && table == 0`），安全模式下调 `dictPauseRehashing`，普通模式下记录 `iter->fingerprint = dictFingerprint(iter->d)`。若正在 rehash，把 `index` 设为 `d->rehashidx - 1`——源码注释写明「skip the rehashed slots in table[0]」，即表 0 中已经搬走的那段桶直接跳过。然后 `index++`；越过当前表的末尾时，若正在 rehash 且还在表 0，就切到表 1 并把 `index` 归零，否则结束遍历。最后取 `ht_table[table][index]` 作为当前条目。
- **`entry != NULL`（还在同一条链上）**：当前条目换成先前保存的 `nextEntry`。

取到条目后立刻 `iter->nextEntry = dictGetNext(iter->entry)`，源码注释解释原因：「We need to save the 'next' here, the iterator user may delete the entry we are returning.」——**先记住下一个，再把当前交出去**，这样调用方删掉当前条目也不会让迭代器踩空。

**预取。** `dictIteratorEnablePrefetch` 打开后，`dictNext` 每次换桶时调 `dictIteratorPrefetchAhead`：`DICT_ITER_PREFETCH_AHEAD` 是 16，于是预取当前下标 +32 处的条目、+16 处的键、+8 处的值（值地址由 dictType 的 `prefetchEntryValue` 给出）。注释写明这是给「full scans that read every entry, like the RDB save」用的。

**收尾校验：`dictResetIterator`。** 若迭代器不是「一步都没走」的状态，安全模式下调 `dictResumeRehashing` 恢复搬迁；普通模式下断言 `iter->fingerprint == dictFingerprint(iter->d)`。`dictFingerprint` 把两张表的指针、指数、元素数共 6 个整数按顺序做滚动哈希（注释说用 Tomas Wang 的 64 位整数哈希），并解释这样「同一组整数换个顺序会（很可能）哈希到不同的数」。

**`dictUnlink` 与 `dictGenericDelete`。** `dictUnlink(d, key)` 就是 `dictGenericDelete(d, key, 1)`，第三个参数 `nofree = 1`。`dictGenericDelete` 的流程：空表直接返回 NULL；算 hash 得桶号；`_dictRehashStepIfNeeded` 推进一格 rehash；然后从表 0 开始扫链，若在表 0 且 `idx < rehashidx` 就跳过（桶已搬走）；找到匹配的键（先比指针，再比 `keyCompare`）就把条目从链上摘下——有前驱就改前驱的 next，否则改桶槽；`nofree` 为假时才调 `dictFreeUnlinkedEntry`；`ht_used[table]--`；再调 `_dictShrinkIfNeeded` 看是否该收缩。

`dictFreeUnlinkedEntry(d, he)` 做三件事：释放键、释放值、释放条目本身（`entryIsKey(he)` 为假时才释放，因为直接入槽的键没有独立条目）。它接受 `he == NULL`。

**真实 caller。**

- `dictScan` 的真实调用方：`src/db.c` 的 `scanGenericCommand`（集合内部扫描）、`src/kvstore.c` 的 `kvstoreScan`（键空间扫描）、`src/module.c` 的模块扫描回调、`src/t_hash.c` 的 `fieldsLpReclaimCollect`（哈希字段回收）。
- `dictGetIterator` / `dictInitIterator` 的真实调用方遍布各处，代表性的有：`src/t_set.c` 的集合迭代器、`src/t_zset.c` 的有序集合元素索引迭代、`src/rdb.c` 的哈希模板按字段索引、`src/pubsub.c` 的通道与模式遍历、`src/sentinel.c` 的实例表遍历、`src/redis-cli.c` 的多种客户端侧遍历。
- `dictGetSafeIterator` / `dictInitSafeIterator` 的真实调用方是**遍历期间可能改 dict** 的那些：`src/cluster_legacy.c` 的集群节点表、`src/config.c` 的配置表、`src/db.c` 的阻塞键表（`db->blocking_keys`）、`src/pubsub.c` 的客户端订阅表、`src/multi.c` 的 `watched_keys`、`src/latency.c` 的延迟事件表。
- `dictUnlink` 的真实调用方：`src/eval.c`（删 Lua 脚本缓存项）、`src/functions.c`（删函数库）、`src/module.c`（删模块配置队列项）、`src/pubsub.c`（退订时删通道 / 删模式）、`src/t_hash.c`（哈希字段集的反向查找表）、`src/t_set.c`、`src/t_zset.c`（有序集合的元素索引）。

**退化与回退路径。**

- **扫描可能重复返回元素。** 源码注释把这一条列为该设计的缺点：「It is possible we return elements more than once. However this is usually easy to deal with in the application level.」所以 `dictScan` 的调用方必须能容忍重复。
- **扫描回调删元素是被支持的。** `dictScanDefragBucket` 的 `*plink == de` 判断就是为此存在的；但删的必须是**当前正在访问的**那一条，删其他条目会破坏链指针语义。
- **普通迭代器 + 改 dict = 断言失败。** `dictResetIterator` 里 `assert(iter->fingerprint == dictFingerprint(iter->d))`——迭代期间 dict 被改过（扩容、增删）指纹就变了，程序会在收尾时断言失败。安全迭代器用 `dictPauseRehashing` / `dictResumeRehashing` 换掉了这条断言，代价是遍历期间 rehash 完全停摆。
- **`dictUnlink` 之后必须配一次 `dictFreeUnlinkedEntry`。** 源码注释把配对写进了示例：`entry = dictUnlink(dictionary, entry); ... dictFreeUnlinkedEntry(entry);`——只摘不释放就是内存泄漏。
- **删空表的兜底。** `dictGenericDelete` 在 `dictSize(d) == 0` 时直接返回 NULL，`dictUnlink` 因此返回 NULL，调用方拿到 NULL 要能正常处理。

### 位反转与掩码的处理

`rev(v)` 用对数轮（机器字长一半、四分之一…）的交换实现整字位反转。推进游标时先把掩码外的高位置 1（`v |= ~m`），再 `rev(v)`、`v++`、`rev(v)`：置 1 的位经过反转变为低位，加一时若产生进位会被它们吸收，不会溢出到有效位之外；重新反转回来，有效位的顺序与原来一致。rehash 时循环条件是 `while (v & (m0 ^ m1))`：`m0 ^ m1` 是两表掩码不同的那些高位（大表比小表多出的位）；这些位不为零说明在这个游标位置上，大表的扩展桶还没扫完，继续推进。扫描期间 `dictPauseRehashing` 把 `pauserehash` 加一，使回调里可能发生的 `dictFind` 不再顺带触发 `dictRehash`（否则正在扫描的桶会被搬走）。结束 `dictResumeRehashing` 减回。注意 `pauserehash` 在回调里也可能被别的暂停者（例如外层另有一个安全迭代器）再增加，所以 `dictScanDefragBucket` 末尾只有 `d->pauserehash == 1`（恰好只有自己暂停着）才压实桶链。

## 一次操作里数据怎么变



### 一次 SCAN 在一次 dictScan 调用里的推进

`scanGenericCommand` 调 `dictScan(ht, cursor, scanCallback, &data)`（`o` 非 NULL 时）。`dictScan` 转调 `dictScanDefrag(d, v, fn, NULL, privdata)`：`dictSize(d)` 非零，先 `dictPauseRehashing(d)`。假设当前不在 rehash：`m0` 是表 0 的掩码，`dictScanDefragBucket(d, fn, NULL, privdata, 0, v & m0)` 扫这个桶的链——从根桶出发，按 `presence` 位图取每个非空槽，调 `fn(privdata, b->slots[pos], &b->slots[pos])`，回调若把该条目的 `presence` 位清掉（删除），下一次读位图时自然跳过。扫完后 `if (d->pauserehash == 1) compactBucketChain(d, htidx, idx)` 压掉空洞。回到 `dictScanDefrag`：`v |= ~m0`、`v = rev(v)`、`v++`、`v = rev(v)` 得到新游标，`dictResumeRehashing(d)`，返回它。例如表大小 16（掩码 1111）：第一次调用 `v=0` 扫桶 0，返回的游标是位反转后的「掩码内高位先变」的值，依次扫过 8、4、12、2、10…。若期间某次调用前表已扩到 64，当前游标仍是按 4 位规则算出来的值，`v & 111111` 会落到「旧桶号 1100 的某个扩展」上——这些扩展所包含的旧键此前在扫 1100 时已看过，因此不会漏。

### 一次安全迭代器的完整一轮

对一张正在 rehash 的字典新建安全迭代器：`dictGetSafeIterator(d)` 分配 `dictIterator`，`dictInitIterator` 设 `table=0,index=-1,safe=0,bucket=NULL,pos=0,prefetch=0`，随后把 `safe=1`。循环调用 `dictNext(iter)`：第一次进来时 `index==-1` 且 `table==0`，安全模式调 `dictPauseRehashing(d)`（`pauserehash` 从 0 变 1）；因为正在 rehash，`iter->index` 被设成 `d->rehashidx`——旧表里这一下标之前的桶早已搬走，直接从当前位置开始扫；若已经 >= 旧表桶数则直接切到 `table=1, index=0`。第一次拿到桶指针 `b = &d->ht_table[iter->table][iter->index]`，`pos=0`；在循环里读 `b->presence >> pos` 找到第一个非空槽，记下 `iter->bucket = b`、`iter->pos`，返回 `b->slots[pos]`。之后每次调用从 `pos+1` 继续找本桶下一个非空槽，桶尾没有更多槽时若有 `chained` 就转到子桶、`pos=0` 接着；桶链走完就 `index++` 进入下一个桶，覆盖旧表剩余桶之后切到新表从头再来。遍历中调用方删掉刚返回的条目——`presence` 的该位被清，后续扫描自然跳过；因为 rehash 被暂停、桶链压缩也不发生，不会搬动尚未返回的条目。结束时 `dictReleaseIterator` → `dictResetIterator` 发现不是初始状态且是安全模式，于是 `dictResumeRehashing` 把 `pauserehash` 减回 0，`zfree` 掉迭代器。

### 游标在扩容前后如何接续

假设游标按 16 桶的表（掩码 1111）前进，依次扫过 0000、1000、0100、1100 这几个桶（按位反转的顺序）。在扫完 1100 时游标又被推进一次，其掩码内低四位已经是 0010（即接着要扫 2 号桶）。这时别的操作让表扩容到 64 桶（掩码 111111）。下一次调用以这个游标进来：`v & 111111` 给出要扫的大表桶号（它的低四位是刚算出的值、高位来自游标剩下的那些「已置 1」位，因为 `v |= ~m` 时旧掩码只有 4 位，第 4、5 位也被置 1 并被反转计数带到高位穷尽）。无论怎样，以 1100 结尾的四位组合以及它们在高位上的变体都已经在之前扫过；新桶中尚未被访问的部分正好是游标接着要走的位置。于是扩容后剩下的扫描只需要继续推进，不必重来。这就是选择「高位先变」的游标而不是普通下标的原因。

## 边界与常见误解

1. **「游标就是从头开始的桶下标」——不是。** 它是反向二进制计数器：反转、加一、再反转。用普通下标（加一）推进，在表扩容收缩时就会漏扫或重复。
2. **「rehash 期间只扫新表或只扫旧表」——都不会。** 先扫小表 `v & m0`，再用 `do…while (v & (m0 ^ m1))` 扫大表上 `v & m1` 的全部扩展位组合。
3. **「回调里删元素不安全」——这里的设计允许。** `dictScanDefragBucket` 先把 `pauserehash` 加一，回调删条目时条目不会移动；扫描按 `presence` 位图找到的是当前存在的槽。但返回的扫描结果可能漏掉或重复（见下）。
4. **「SCAN 保证每个键恰好返回一次」——不保证。** `dictScan` 的注释写明：保证遍历期间一直存在于字典的元素至少返回一次，但某些元素可能被返回多次；而且不会返回每个元素——同一条目在一个桶的链里会在一次回调中全部给出。
5. **「安全迭代器就是『可以随便改』」——它会暂停 rehash（`dictPauseRehashing`），允许删除；但迭代器本身对桶链的压缩也会因它暂停而不发生。**
6. **「普通迭代器在遍历中被修改也能继续」——不安全。** 普通迭代器只在开始时记录 `fingerprint`，结束时断言与当前一致；中途新增或删除元素（改了元素数或表指针）会让断言失败。
7. **「`dictUnlink` 等同于 `dictDelete`」——不等同。** `dictUnlink` 只摘链（`nofree=1`）并返回条目，键、值、条目内存都还在；必须再调用 `dictFreeUnlinkedEntry`。直接入槽的键（`entryIsKey`）没有独立的条目内存可释放。

## 关键取舍


**源码事实：** 扫描游标是反转后的二进制计数器，保证所有元素至少被返回一次，但可能重复返回。**源码事实：** 扫描期间 rehash 被暂停，回调若做查找也不会把正在扫的桶搬走。**源码事实：** rehash 期间扫描先扫小表，再穷举大表里对应的展开位置。**源码事实：** 迭代器在交出当前条目前先记住下一个，调用方删当前条目不会让迭代器踩空。**源码事实：** 普通迭代器收尾时用指纹断言校验 dict 未被改动，安全迭代器改为暂停 rehash。**源码事实：** `dictUnlink` 只摘链不释放，释放是独立的一步。

**架构推论：** 把扫描进度编码成整数而不是返回迭代器对象，是为了让 SCAN 协议能跨多次网络往返、甚至跨进程持久化——代价是**重复返回无法避免**，调用方必须自己去重。**架构推论：** 用「反转计数器」而不是「记录上次访问的键」来实现可续扫，是因为后者在 rehash 期间无法保证不漏——键可能已经搬到新表的另一个位置；反转计数器把「表大小变化」降级成「掩码变化」，是这套设计的核心洞察。**架构推论：** `dictScan` 暂停 rehash 而迭代器不暂停（除非是 safe 模式），说明两者对「遍历期间允许做什么」的假设不同：扫描是短促的、回调受限的；迭代器是长程的、可能要改数据的。**架构推论：** 指纹断言是一种「把运行期契约变成可执行检查」的做法——代价是调试构建与发布构建行为不同（断言在 release 下被编译掉，契约就没人守了）。主核是多写者引擎，这套「遍历期间暂停结构变更」的做法不可照搬：主核的扫描要面对并发写者，必须自己定义可见性规则；但「先记住下一个再交出当前」这条防御式约定值得直接抄——它是并发场景下防止迭代器踩空的标准做法。

### 无状态游标的代价：可以重复、必须整个桶给完

游标不进服务端字典的状态，换来的是「同一时间可以有多个 SCAN 在跑、服务端也不必为每个客户端记扫描位置」。代价之一是：同一个元素可能被返回两次（表扩容时，同一个条目可能在旧表与它的扩展桶里被两个游标位置先后扫到）；之二是「一次调用必须处理完一个桶的整条链」——`dictScanDefragBucket` 会走完根桶和所有子桶；即使外面有 `COUNT` 之类的预算，一个桶里的条目是作为一个单位一口气交出去的，因为无法保证「留着一半没扫的桶」下次还会被扫到。调用方（`SCAN` 命令）需要在结果去重，并接受一次返回可能多于 `COUNT` 的事实。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/dict.c` | `dictScan` | 无状态游标扫描的入口，用反转计数器推进，支持 rehash 期间不漏不重地覆盖所有元素 |
| `src/dict.c` | `dictGetIterator` | 分配并初始化迭代器，返回可供 `dictNext` 推进的遍历句柄 |
| `src/dict.c` | `dictNext` | 迭代器推进：跨桶前进、rehash 时跳过已搬走的桶、在交出当前条目前预存下一个 |
| `src/dict.c` | `dictUnlink` | 把元素从桶链上摘下但暂不释放，交给调用方取用值后再释放 |

### 符号与文件对应

- `src/dict.c`：`dictScan`（2085）、`dictScanDefrag`（2129）、`dictScanDefragBucket`（2093）、`rev`（1984）、`compactBucketChain`；`dictNext`（1685）、`dictInitIterator`（1576）、`dictResetIterator`（1601）、`dictGetIterator`（1611）、`dictGetSafeIterator`（1618）、`dictReleaseIterator`（1765）、`dictIteratorEnablePrefetch`（1591）、`dictIteratorPrefetchAhead`（1652）、`DICT_ITER_PREFETCH_AHEAD`（16）、`dictFingerprint`；`dictGenericDelete`（1072）、`dictDelete`（1104）、`dictUnlink`（1129）、`dictFreeUnlinkedEntry`（1135）。
- 调用方：`src/db.c`（`scanGenericCommand`、`dbRandomKey`）、`src/kvstore.c`（`kvstoreScan`）、`src/module.c`（模块扫描回调）、`src/t_hash.c`（`fieldsLpReclaimCollect`）；`dictGetIterator` 的使用者遍布 `t_set.c`、`t_zset.c`、`rdb.c`、`pubsub.c`、`sentinel.c`、`redis-cli.c`。

## 参考


- [Redis 源码：dict.c](https://github.com/redis/redis/blob/unstable/src/dict.c)
- [Redis 文档：SCAN](https://redis.io/docs/latest/commands/scan/)
- [Redis 文档：键空间遍历](https://redis.io/docs/latest/develop/use/keyspace/)

- [Redis 源码：src/dict.c 的 dictScanDefrag 与 dictScanDefragBucket](https://github.com/redis/redis/blob/unstable/src/dict.c)
- [Redis 命令文档：SCAN（游标语义与保证）](https://redis.io/docs/latest/commands/scan/)
- [Redis 源码：src/dict.c 的 dictNext 与 dictIterator](https://github.com/redis/redis/blob/unstable/src/dict.c)

## 与主核 / AI 的关系

这一页最值得主核带走的是**「先记住下一个，再把当前交出去」**这条约定：主核的向量索引遍历必然与删除、压缩、更新并发，如果迭代器在交出当前记录之后才去取「下一条」，那么并发删除就会让迭代器拿到已释放的内存。这是并发数据结构里最常见的一类缺陷，而 Redis 用一行「先存后交」就把它消掉了。

第二值得带走的是**「遍历期间结构变更被显式冻结」**这个思路在主核里的对应物：主核不能冻结写入，但可以给扫描一个**快照或版本号**，让扫描看到的是一致的视图，并把「扫描期间的并发写入不保证被看到」写进契约。

第三是**重复返回的容忍度**。Redis 的 SCAN 明确允许重复，主核的批量遍历接口若追求「不重不漏」，就必须引入快照或代价更高的版本链；AI 侧若用 Redis 遍历向量集合做批量重算或清理，要按「至少一次」而不是「恰好一次」来设计幂等，否则并发写入期间会漏算或重复算。
