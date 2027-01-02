---
project: redis
feature: dict-hashtable
page_type: feature
schema_version: 2
refs:
  - path: src/dict.c
    symbols: [dictAdd, dictFind, dictRehash]
---

# 哈希表与渐进 rehash

<figure class="wiki-viz" data-viz="redis-e01-dict-hashtable" data-kind="flow-chart" data-title="# 哈希表与渐进 rehash"></figure>

## 一句话职责

`src/dict.c` 的 dict 是 Redis 内部通用的哈希容器：它把「桶数翻倍」拆成一次搬一个桶的渐进 rehash，让查找与插入在任何时刻都只是常数级工作量，扩容成本被摊进日常读写，而不是集中在某一刻停下重建整表。

## 先讲个场景

Redis 的字典（`dict`）既是键空间的容器，也是哈希、集合、有序集合等类型的内部结构之一，还是命令表这类全局映射的载体。它是一张**链式哈希表**：桶数组的容量恒为 2 的幂，所以桶号就是哈希值与掩码按位与；桶里的成员冲突时挂成链表。它的特别之处在于**扩容不一次性做**：当元素数达到桶数时，Redis 并不立刻把所有条目搬到新数组，而是先插入一张同样格式、更大的备用表；之后每次查找、插入、删除时顺手搬动一小部分桶，直到旧表搬空才把它换到位。在两张表并存的期间，查找要都查一遍、新元素只能写进新表。这张表还有两种记忆优化：不想用值的字典（只要键）直接省掉值字段、甚至省掉条目分配；全局 resize 开关带三态，用来在 fork 出子进程（RDB 保存、AOF 重写）时避免大量内存页被写时复制。

## 数据结构长什么样



### dict 与两张表

`struct dict` 字段：`dictType *type`（哈希、比较、键值析构、resizeAllowed 等回调与位标志）、`dictBucket *ht_table[2]`、`unsigned long ht_used[2]`（两张表各自的元素数）、`unsigned long child_buckets[2]`、`long rehashidx`（下一个要搬的桶下标，-1 表示未在 rehash）、`unsigned pauserehash`（>0 时 rehash 与桶链压缩暂停）、`signed char ht_size_exp[2]`（每张表的容量指数，大小 = 1<<exp）、`int16_t pauseAutoResize`、`void *metadata[]`（可附带调用方元数据）。`DICTHT_SIZE(exp)`、`DICTHT_SIZE_MASK(exp)` 把指数换成大小与掩码。每个桶是 64 字节（一个缓存行）：`presence` 位图、`slots` 指针槽、`hashes` 标签、以及是否链有子桶的标志；64 位平台每桶 `DICT_BUCKET_SLOTS`=7 个槽，32 位 12 个。

### 哈希种子与 no_value

字典的哈希函数默认是 SipHash：`dictGenHashFunction` 调用 `siphash`，密钥是 16 字节的 `dict_hash_function_seed`，可通过 `dictSetHashFunctionSeed` 设置。`no_value` 的字典把条目的值省掉：槽为空时直接把键指针放进桶槽，并用指针最低三位作标签（`ENTRY_PTR_NORMAL=000` 条目、`ENTRY_PTR_IS_ODD_KEY=XX1` 奇数地址键、`ENTRY_PTR_IS_EVEN_KEY=010` 偶数地址键打标）区分。这依赖 `zmalloc` 的 8 字节对齐。

### 一个桶里有什么

新版字典的桶是 64 字节固定大小（`DICT_BUCKET_BYTES`），正好是一个缓存行。桶里最前面是位图 `presence`（每个槽一位，标记该槽是否有成员），接着是槽指针数组 `slots`（`dictBucket` 的内联数组，长度 `DICT_BUCKET_SLOTS`），以及每个槽的哈希标签数组 `hashes`。溢出时最后一个槽不再是条目，而是指向下一个子桶（`chained` 标志位记着桶链是否延续）——`getChildBucket()` 把它当成指向下一个 `dictBucket` 的指针、`findBucketForInsert` 顺着这条链找到能放下条目的桶、必要时分配新的子桶。一个逻辑桶（槽号）实际上是一个「桶链」：根桶加若干子桶。`dictChildBuckets` 宏统计两张表里各有几个子桶，用于内存统计与判断一张表是否真的空了（即使 `ht_used` 为 0，留着的空子桶也要被释放）。

### 哈希标签与字典类型

每个条目保存其完整哈希，槽里的 `hashes` 存一小段标签（`hashTag(h)`）。查键时先比标签，只有标签匹配才去比对键，省掉多数字符串比较。`dictType` 结构里装着：哈希函数、键复制/比较/释放、值复制/释放、`resizeAllowed`、`rehashingStarted`/`rehashingCompleted`、`bucketChanged`、`dictMetadataBytes`、`userdata`、`no_value`/`keys_are_odd`/`force_full_rehash` 三个位标志、`keyFromStoredKey`、`onDictRelease`。这套回调决定每种字典差异化的行为：键空间的比较函数要处理整数编码与嵌入的键、命令表的哈希函数是大小写不敏感的、TTL 字典的 `resizeAllowed` 会检查内存压力。

### 大小指数与容量上限别名

`ht_size_exp[2]` 用 `signed char` 存两张表的指数，0 表示一个顶层桶（`DICT_HT_INITIAL_EXP`），`-1` 表示该槽没有表；`DICTHT_SIZE(exp)` 把 `-1` 当成 0、其他当成 `1UL<<exp`。`_dictNextExp(size)` 由目标元素数算指数：先求桶数 `ceil(size*BUCKET_FACTOR/BUCKET_DIVISOR)`，再取到 2 的幂。注释给出的目标填充上限：64 位每桶 7 槽时约 91%，32 位每桶 12 槽时约 89%，换算时不使用除法。

## 机制是什么


dict 的基本结构是「桶数组 + 冲突链」。`dictEntry` 由 next 指针、键指针和一个值联合体组成；桶数组是 `dictEntry**`，桶数恒为 2 的幂——`DICTHT_SIZE(exp)` 是 `1<<exp`，`DICTHT_SIZE_MASK(exp)` 是 `size-1`，所以定位就是一次 `hash & mask`。默认哈希函数是 SipHash（`dictGenHashFunction` 调 `siphash`），种子是 16 字节随机量 `dict_hash_function_seed`，由 `dictSetHashFunctionSeed` 注入。冲突用链式处理：新元素挂到桶头，`dictInsertKeyAtLink` 里的注释写明理由——在数据库场景里「recently added entries are accessed more frequently」。

**双表并存是 rehash 的载体。** 平时只有 `ht_table[0]` 在用；扩容时新建 `ht_table[1]`，`rehashidx` 记录下一个要搬的桶下标（`-1` 表示当前不在 rehash）。rehash 期间**新元素一律插进表 1**，查找必须同时查两张表，`ht_used[0]` 是还没搬完的元素数、`ht_used[1]` 是已经搬过去的。

**扩容与收缩的阈值。** 元素数达到桶数（1:1）就翻倍；`dict_force_resize_ratio` 是 `dict.c` 里的常量 4，用作「即使全局禁止 resize 也要扩容」的硬上限。收缩方向是元素数低于桶数的 1/8——`HASHTABLE_MIN_FILL` 在 `src/dict.h` 里定义为 8，旁边注释写着「Minimal hash table fill 12.5%(100/8)」。初始桶数由 `DICT_HT_INITIAL_EXP`（值为 2）决定，即 4 个桶。

**无值模式省内存。** 集合、哈希、有序集合的元素索引这类「只要键不要值」的 dict 用 `no_value` 类型：条目结构退化成 `dictEntryNoValue`（省掉值联合体），桶为空时甚至把键指针直接塞进桶槽、不分配条目——指针最低 3 位被拿来区分「这是键」还是「这是条目」（`encodeEntryKey` / `entryIsKey`）。

本页只讲插入、查找与 rehash 的推进。为遍历提供稳定游标与安全迭代的部分在 e02，键空间语义在 C 组。

### 为什么要渐进 rehash

一次把几百万个元素从旧表搬到新表，会让事件循环停顿数毫秒甚至更久。Redis 用「双表 + 每次只搬一点」把这次停顿摊薄：扩容/收缩时只分配新表并设 `rehashidx`，之后每个查找、插入、删除都顺带搬一个桶，空闲时还可以由时间预算继续推进。代价是 rehash 期间内存里同时存在两张表（峰值翻倍），并且每次查找要多查一张表、每次插入要判断写哪张表。这是「把一次不可接受的延迟换成持续的小开销」的经典做法；主核（DSH 自己的引擎）若要处理大的索引或目录，也应考虑同样的取舍。

## 怎么实现的


**插入：`dictAdd` → `dictAddRaw` → `dictFindLinkForInsert` + `dictInsertKeyAtLink`。** `dictAdd` 本体只有几行：调 `dictAddRaw(d, key, NULL)`，失败返回 `DICT_ERR`；成功则在 `no_value` 为假时用 `dictSetVal` 写值。`dictAddRaw` 把工作拆成两段——先 `dictFindLinkForInsert` 找位置，再 `dictInsertKeyAtLink` 落盘。

`dictFindLinkForInsert` 的动作顺序是：算 hash → `_dictRehashStepIfNeeded(d, idx)`（顺手推进一格 rehash）→ `_dictExpandIfNeeded(d)`（可能触发扩容）→ 在两张表里找这个键。找到就返回 NULL 并把已有条目填进 `*existing`；没找到就返回**目标桶的地址**，源码注释写明「If we are in the process of rehashing the hash table, the bucket is always returned in the context of the second (new) hash table.」

`dictInsertKeyAtLink` 断言传进来的桶确实属于当前该用的那张表（`htidx = dictIsRehashing(d) ? 1 : 0`，断言用 `DICTHT_SIZE_MASK` 卡住上界），然后二选一：`no_value` 且桶为空时用 `encodeEntryKey` 把键直接放进桶槽（不分配条目），否则 `zmalloc(sizeof(*entry))` 分配条目；最后 `entry->next = *bucket`、`*bucket = entry`、`ht_used[htidx]++`。

**查找：`dictFind` → `dictFindLink` → `dictFindLinkInternal`。** `dictFind` 只做一件事：调 `dictFindLink(d, key, NULL)`，拿到链指针就解引用返回条目。`dictFindLink` 先判空（`dictSize(d) == 0` 直接返回 NULL），否则调 `dictFindLinkInternal` 并带上 hash 与可选的桶回填指针。

`dictFindLinkInternal` 的关键动作是 `_dictRehashStepIfNeeded(d, idx)` 推进 rehash；然后按 `tables = dictIsRehashing(d) ? 2 : 1` 决定查几张表。**在表 0 上，如果 `idx < rehashidx` 就直接跳过**——这些桶已经搬走，元素都在表 1 里。比较时先做指针相等判断（`key == visitedKey`），再调 dictType 的 `keyCompare`（未设置时用默认的 `dictDefaultCompare`）。

`_dictRehashStepIfNeeded` 有一处偏向缓存的细节：若刚访问的下标 `visitedIdx >= rehashidx` 且表 0 的该桶非空，就只搬这一个桶（`_dictBucketRehash`，注释说这是「being more CPU cache friendly」）；否则退回按 `rehashidx` 顺序搬（注释说这种路径「not CPU cache friendly」）。

**渐进 rehash：`dictRehash`。** `dictRehash(d, n)` 一次最多搬 n 个桶。函数开头的 `empty_visits = n*10` 是关键约束——源码注释写明：表里可能有大片空桶，「it will visit at max N*10 empty buckets in total, otherwise the amount of work it does would be unbound and the function may block for a long time」。也就是说预算按**桶数**计而不是按元素数计，遇到稀疏表会提前放弃。

两个全局闸门。`dict_can_resize` 是原子变量，三态 `DICT_RESIZE_ENABLE` / `DICT_RESIZE_AVOID` / `DICT_RESIZE_FORBID`；`FORBID` 直接返回 0。`AVOID` 时，扩容方向若 `s1 < 4*s0` 就跳过，收缩方向若 `s0 < 8*4*s1`（即 1/32）也跳过——源码注释把这两个阈值写成 `dict_force_resize_ratio` 与 `1 / (HASHTABLE_MIN_FILL * dict_force_resize_ratio)`。

搬运由 `rehashEntriesInBucketAtIndex` 完成：把整条链的节点逐个摘下来接到新表的桶头。桶号计算分两种情况——扩容时用新掩码重算 hash，收缩时直接用旧桶号掩到新掩码，源码注释解释：两个表大小都是 2 的幂，所以在小表上掩一下就是小表的桶号。每搬一个元素，`ht_used[0]--`、`ht_used[1]++`。

搬完由 `dictCheckRehashingCompleted` 收尾：`ht_used[0]` 归零时释放旧表、把表 1 的三元组复制到表 0、把表 1 重置、`rehashidx = -1`。

**rehash 由谁推进，三条路径。**

1. **读写时顺带推进。** `_dictRehashStepIfNeeded` 被 `dictFindLinkInternal`（查找）、`dictGenericDelete`（删除）、`dictFindLinkForInsert`（插入定位）调用；`_dictRehashStep` 另外被 `dictGetRandomKey` 与 `dictGetSomeKeys` 调用。
2. **后台按时间预算推进。** `dictRehashMicroseconds(d, us)` 反复调 `dictRehash(d, 100)` 直到时间用完；它开头检查 `d->pauserehash > 0`，非零就直接返回 0。
3. **扩容时整体重建。** `_dictResize` 里若 dictType 带 `force_full_rehash`，就 `while (dictRehash(d, 1000))` 把整表重排一遍。

**真实 caller。**

- `dictSetResizeEnabled` 在真实代码里的调用方是 `src/server.c` 的 `updateDictResizePolicy`：在 fork 子进程里置 `DICT_RESIZE_FORBID`，有活跃子进程时置 `DICT_RESIZE_AVOID`，否则置 `DICT_RESIZE_ENABLE`。该函数注释写明理由——有子进程时不要搬动大量内存页，「otherwise when a resize happens lots of memory pages are copied」，即规避写时复制。
- `dictRehashMicroseconds` 在 `src/dict.c` 之外的真实调用方是 `src/kvstore.c` 的 `kvstoreIncrementallyRehash`，它按 `threshold_us` 时间预算推进键空间里各个字典的 rehash，函数注释写明「Our hash table implementation performs rehashing incrementally while we write/read from the hash table. Still if the server is idle, the hash table will use two tables for a long time.」
- `force_full_rehash` 在真实代码里只有 `src/server.c` 的 `commandTableDictType` 打开，注释写「force full rehashing」——命令表扩容时整表重排。
- 键空间还多一道内存闸门：`dbDictType` 的 `resizeAllowed` 回调是 `dictResizeAllowed`，它会调 `overMaxmemoryAfterAlloc` 判断内存压力，所以内存吃紧时键空间会拒绝扩容。

**退化与回退路径。**

- **rehash 被暂停时读写照常。** `d->pauserehash` 由 `src/dict.h` 的 `dictPauseRehashing` / `dictResumeRehashing` 宏加减。`_dictRehashStepIfNeeded` 见到 `pauserehash != 0` 就直接返回，两张表继续并存——查找本来就查两张表，所以**暂停 rehash 不影响正确性，只影响搬迁速度**。
- **resize 被禁时仍有硬上限。** `dict_can_resize` 为 `AVOID` 时，`dictExpandIfNeeded` 仍允许在 `ht_used[0] >= dict_force_resize_ratio * DICTHT_SIZE(...)`（4 倍）时扩容，源码注释写明「A hash table is still allowed to expand if the ratio between the number of elements and the buckets >= dict_force_resize_ratio」。
- **插入位置失效有兜底。** `dictSetKeyAtLink` 的注释警告：拿到 `link` 之后到提交之间若表被扩容重分配，`link` 会失效；函数自己先存下两张表的 `ht_size_exp` 快照，事后发现尺寸变了就重新查一次桶。
- **扩容失败有出参。** `_dictResize` 有 `malloc_failed` 出参，`dictTryExpand` 把分配失败映射成 `DICT_ERR`；而 `dictExpand` / `dictShrink` 在尺寸非法时直接返回 `DICT_ERR`，不改动表。

### 搬一个桶到底做了什么

`rehashEntriesInBucketAtIndex(d, idx)` 从 `ht_table[0][idx]` 这个根桶开始沿子桶链走；对每个存在的槽取出条目指针。扩容时用新表掩码对条目的哈希重新定位（`dictGetHash` 取哈希后按新表大小算桶），收缩时直接用旧桶号掩到新表掩码（两表大小都是 2 的幂，小表的掩码是大表桶号的低位）。然后把条目接到新桶里——用 `findBucketForInsert` 在桶及其子桶链里找位置、必要时分配子桶——并 `ht_used[0]--`、`ht_used[1]++`。整条子桶链搬完后释放子桶、把根桶的 `presence` 清零。若是收缩，`dictShrinkIfNeeded` 在 `ht_used[0] * HASHTABLE_MIN_FILL <= slots`（1/8 填充）时触发，并在 `AVOID` 状态下放宽到 1/32；`dictShrink` 要求不在 rehash 且旧表槽数大于请求大小才做。`dictExpandIfNeeded` 的扩容阈值是槽数与元素数之比 1:1，`_dictExpandIfNeeded` 在 `pauseAutoResize > 0` 时直接返回。`dictRehash(d, n)` 结尾返回「表 0 是否还有内容」，用于调用方（如 `dictRehashMicroseconds` 的 while、`_dictBucketRehash`）判断还要不要继续。

## 一次操作里数据怎么变


### 一次扩容触发的渐进 rehash 起步

假设 `d`（HT 编码的哈希类型字典）已装满 7 个槽的一个桶。插入第 8 个键：`dictAddRaw` → `dictFindLinkForInsert` 先 `_dictRehashStepIfNeeded`（此时未在 rehash，什么也不做）再 `_dictExpandIfNeeded` → `dictExpandIfNeeded(d)` 发现 `ht_used[0]` 已不小于槽数，调 `dictExpand(d, ht_used[0]*2)`：分配一个更大的新桶数组作为 `ht_table[1]`，设置 `ht_size_exp[1]`，`rehashidx` 从 -1 变为 0。随后在两张表里查找该键（未找到）；因为在 rehash 中，返回的插入桶在新表 `ht_table[1]` 里——`dictInsertKeyAtLink` 断言桶属于表 1 后把新条目插到桶头，`ht_used[1]++`。现在 `dictSize(d)` 是两张之和（旧表 7 + 新表 1）。之后的每次 `dictFind` 都会 `_dictRehashStepIfNeeded`：若访问的桶（hash & 掩码）下标 ≥ rehashidx 且旧表该桶非空，就只搬这一个桶（`_dictBucketRehash`）；否则 `dictRehash(d, 1)` 从 `rehashidx` 起顺序搬一个非空桶并把 `rehashidx` 前移。每个被搬动的条目从旧表的桶里摘出、按新表掩码放好、`ht_used[0]--`、`ht_used[1]++`。等旧表所有桶搬空（包括子桶），`dictCheckRehashingCompleted` 释放旧表，把表 1 移回表 0，`rehashidx = -1`。

### 一次查找撞上「正在 rehash」的桶

设字典正从大小 128 的旧表扩到 256 的新表，`rehashidx` 为 40。查找键 `k`，哈希 `h` 的低 7 位给出旧桶号 90（≥ 40，旧表该桶尚未搬）：`_dictRehashStepIfNeeded(d, 90)` 发现 `90 >= rehashidx` 且旧表桶 90 非空，于是只搬这一个桶（`_dictBucketRehash`）——桶 90 里的条目按新掩码（低 8 位）重新定位到新表的桶 90 或 218，子桶链释放，`ht_used` 一减一增、`rehashidx` 不变（它只按顺序前进，桶 90 属于被访问桶跳过的那种「乱序」搬运）。接着 `dictFindLinkInternal` 查新表（`h & 255` 对应 218），命中即返回；若没命中，再看旧表桶 90——它刚刚被搬空，于是什么也没有。下一次查找一个落在桶 45 的键时，若此时旧表桶 45 非空也会直接搬它；若访问的桶比 `rehashidx` 小（已搬），或该桶为空，则退回 `dictRehash(d, 1)` 从 `rehashidx` 顺序搬一个桶。这些搬运都由读者顺带完成、不做额外扫描，`rehashidx` 在「访问桶已经搬到后面」时可能落后于真实进度，所以它在真正搬完前一直不会前移越过已搬的桶，而是被每次读写一点点推着走。当旧表彻底空了，`dictCheckRehashingCompleted` 释放旧表并把新表内容复制到表 0 的字段里、重置表 1、`rehashidx = -1`。

## 边界与常见误解


1. **「扩容是一次性把所有元素搬完的」——不是。** `dictRehash(d, n)` 每次最多搬 n 个桶；扩容只是把 `rehashidx` 置 0、分配新表，真正搬移由之后的读写或时间预算逐步推进。
2. **「rehash 期间只查新表」——两张表都要查。** 旧表里 `idx < rehashidx` 的桶已搬空被跳过，但 `idx >= rehashidx` 的桶还可能有条目，必须查；新表则装着新写入的条目与已搬来的。
3. **「rehash 期间新插入的元素可能进旧表」——不会。** `dictInsertKeyAtLink` 里 `htidx = dictIsRehashing(d) ? 1 : 0`，rehash 期间新元素一律进表 1，`dictInsertKeyAtLink` 用断言把桶必须属于正确表的约束钉住。
4. **「搬 n 个桶就是搬 n 个元素」——不是。** 搬桶是按桶计（含该桶的子桶链），桶里的元素数不限；而且空桶也算访问，连续访问的桶可能都是空的。
5. **「空桶没有上限地跳过」——有上限。** 每次调用最多访问 `n*10` 个空桶（`empty_visits = n*10`），防止在稀疏表上卡太久。
6. **「fork 子进程时仍然正常扩容」——不会。** `updateDictResizePolicy` 在有活跃子进程时置 `DICT_RESIZE_AVOID`、在子进程里置 `DICT_RESIZE_FORBID`——避免大量页面因 rehash 被复制。
7. **「`dict_force_resize_ratio` 是扩容阈值」——它是 `AVOID` 状态下才扩容的硬上限（4 倍），普通扩容阈值是元素数达到桶数 1:1。**

8. **「一次访问只搬 rehashidx 那一个桶」——不一定。** 若被访问的下标 `visitedIdx >= rehashidx` 且对应旧桶非空，会直接搬那个桶（`_dictBucketRehash`，更缓存友好）；否则才按顺序搬一格。
9. **「迭代器扫描期间字典照样搬桶」——不会。** 迭代器把 `pauserehash` 加一，`dictRehash` 与 `_dictBucketRehash` 见到 `pauserehash != 0` 都直接返回；扫描结束再减一恢复。

## 关键取舍


**源码事实：** 桶数恒为 2 的幂，定位是一次位与；冲突用链式，新元素挂桶头。**源码事实：** rehash 期间新写只进表 1，查找要查两张表，表 0 上 `idx < rehashidx` 的桶被跳过。**源码事实：** 搬桶预算按桶数计，每次最多访问 `n*10` 个空桶。**源码事实：** 扩容阈值 1:1、收缩阈值 1:8、强制扩容上限 4 倍，初始 4 桶。**源码事实：** resize 的三态闸门是进程级全局变量，由 `src/server.c` 的 `updateDictResizePolicy` 按 fork 子进程 / 活跃子进程切换。**源码事实：** `no_value` 类型的 dict 省掉值联合体，桶空时键指针直接入槽。

**架构推论：** 把扩容摊成「每次读写搬一个桶」，换来的是**任何时刻都不会出现一次长暂停**；代价是 rehash 期间内存占用翻倍、且同一批键的查找要比平时多查一张表。**架构推论：** 用「rehash 期间双写表 1」而不是「原地搬迁」，让插入路径不必判断目标桶属于哪张表（`dictInsertKeyAtLink` 用一个断言把这条不变式钉住），代价是 `_dictRehashStepIfNeeded` 这类函数必须处处记得「表 0 的旧桶已经空了」这条不变式——一旦漏掉就是静默丢键。**架构推论：** 找预算按桶数而不是元素数，是为了在稀疏表上止损；代价是负载因子很低时 rehash 会被拖得很慢（每次只推进一步却撞上大片空桶）。**架构推论：** 用进程级全局开关而不是「按 dict 粒度」的 resize 策略，是因为 Redis 的 fork 子进程共享整份地址空间，一个全局开关就足以保护写时复制；代价是粒度太粗，无法针对某个 dict 单独决策。主核是多写者引擎，若照抄这套「全局闸门 + 双表」，必须先想清楚并发写者下双表如何加锁——Redis 靠单线程事件循环天然免掉了这个问题。

### resize 的三态闸门

全局变量 `dict_can_resize` 有三个取值：`DICT_RESIZE_ENABLE`（正常扩容/收缩）、`DICT_RESIZE_AVOID`（避免大搬迁，仅在填充率极低或极高时强制）、`DICT_RESIZE_FORBID`（不搬）。`server.c` 的 `updateDictResizePolicy` 在有活跃子进程（RDB 保存/AOF 重写 fork 出的子进程）时置 AVOID，在子进程里置 FORBID，否则 ENABLE——因为有子进程时大量搬动内存页会触发写时复制（注释说 otherwise when a resize happens lots of memory pages are copied）。`dictRehash` 开头检查这个值：FORBID 直接返回 0，AVOID 状态下若扩容目标小于 4 倍新表大小（或收缩方向不足 1/32）则返回 0。这套三态让「子进程在跑的窗口期」里字典保持旧布局不变，代价是这段时间新增元素可能让表更满、表 2 长期存在。

### no_value 与指针标签

只要键不要值的字典（集合、有序集合的成员到分数索引等）用 `no_value` 去掉值字段。更进一步：桶为空时把键指针直接放进槽里，用低三位当标签——偶数键指针要打 `010` 标记，奇数键指针（如 sds）直接以其位为 `XX1`。这样在「稀疏」场景里省掉了条目分配；但读指针时必须先解码标签才能当作条目用（`dictGetKey` 等访问器按标签判断），写代码时容易出错。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/dict.c` | `dictAdd` | 插入入口：委托 `dictAddRaw` 定位并落盘，成功后写入值 |
| `src/dict.c` | `dictFind` | 查找入口：委托 `dictFindLink` 在两张表中定位键 |
| `src/dict.c` | `dictRehash` | 渐进 rehash 的推进器：按桶逐个搬迁，受 resize 闸门与空桶预算约束 |

### 符号与文件对应

- `src/dict.h`：`struct dict`、`dictType`、`dictIterator`、`dictEntry`（不透明）、`DICT_BUCKET_SLOTS`、`DICT_BUCKET_BYTES`、`DICT_HT_INITIAL_EXP`、`HASHTABLE_MIN_FILL`、`DICTHT_SIZE`/`DICTHT_SIZE_MASK`、`ENTRY_PTR_*`。
- `src/dict.c`：`dictAdd`、`dictAddRaw`、`dictFind`、`dictFindLink`、`dictFindLinkInternal`、`dictFindLinkForInsert`、`dictInsertKeyAtLink`、`dictRehash`（836）、`rehashEntriesInBucketAtIndex`、`_dictBucketRehash`、`dictCheckRehashingCompleted`（809）、`dictExpand`（742）、`_dictExpand`、`_dictResize`、`dictShrink`、`dictShrinkIfNeeded`（2247）、`dictExpandIfNeeded`、`_dictExpandIfNeeded`、`_dictRehashStepIfNeeded`、`dictRehashMicroseconds`（885）、`dictSetResizeEnabled`、`dict_can_resize`、`dict_force_resize_ratio`、`_dictNextExp`。
- `src/server.c`：`updateDictResizePolicy`；`src/kvstore.c`：`kvstoreIncrementallyRehash`；`src/db.c`：`dictResizeAllowed`。

### bucket 标签与编码函数

- `hashTag(h)`、`dictGetHash(d, key)`、`dictStoredKey2Key(d, stored)` 是标签与「存储键→查找键」转换的辅助函数：`keyFromStoredKey` 回调为 NULL 时两者同一。
- `dictType` 的 `dictMetadataBytes` 让某类字典在结构体后附带固定大小的元数据（用于哈希的字段级过期信息、命令表统计等），`dictMetadata(d)` 宏给出地址。
- `isDictWithMetaHFE(d)`、`htGetMetadataEx(d)` 在 `src/t_hash.c` 中据此读出附加在字典上的字段级过期元数据。

## 参考



- [Redis 源码：dict.c](https://github.com/redis/redis/blob/unstable/src/dict.c)
- [Redis 源码：dict.h](https://github.com/redis/redis/blob/unstable/src/dict.h)
- [Redis 文档：键空间遍历](https://redis.io/docs/latest/develop/use/keyspace/)
- [Redis 文档：内存优化](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/)

- [Redis 源码：src/dict.h 的 dict 结构与桶布局](https://github.com/redis/redis/blob/unstable/src/dict.h)
- [Redis 源码：src/dict.c 的 dictRehash 与 dictExpand](https://github.com/redis/redis/blob/unstable/src/dict.c)
- [Redis 文档：哈希表与 rehash（内存优化说明）](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/)

- [Redis 源码：src/kvstore.c（按槽组织字典的 kvstore 及其增量 rehash）](https://github.com/redis/redis/blob/unstable/src/kvstore.c)
- [Redis 配置参考：activerehashing 与哈希表重哈希时机](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)
- [Redis 源码：src/dict.c 的 dictRehashMicroseconds](https://github.com/redis/redis/blob/unstable/src/dict.c)

## 与主核 / AI 的关系

「渐进 rehash」这件事本身主核大概率不需要——主核是多写者引擎，哈希表扩容要面对并发写者，而 Redis 这套双表 + 免锁假设建立在单线程事件循环之上，直接照搬会立刻出现「两个线程同时往同一张新表里插」的竞态。主核真正值得带走的是**「扩容在内存压力下要被拒绝」这条闸门**：`dictResizeAllowed` 把 `overMaxmemoryAfterAlloc` 接到扩容决策上，等于承认「扩容本身要吃内存」，因此在高水位时宁可让负载因子变差也不扩表。

另一条可借鉴的是 `no_value` 这种**按用途裁剪条目结构**的做法：主核的向量索引里，「字段名到向量的映射」与「主键到整条记录的映射」是两种负载，用同一套条目结构会白付值指针的空间。AI 侧若用 Redis 存 embedding，dict 的 rehash 期间内存会短暂翻倍且查找变慢，这会体现为批量写入时的延迟尖峰——若 embedding 召回对延迟敏感，写入侧与读取侧最好不要共用同一个 keyspace。
