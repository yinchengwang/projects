---
project: redis
feature: object-free-by-type
page_type: feature
schema_version: 2
refs:
  - path: src/object.c
    symbols: [freeStringObject, freeListObject, freeHashObject, freeSetObject, freeZsetObject]
---

# 按类型释放值对象

<figure class="wiki-viz" data-viz="redis-d03-object-free-by-type" data-kind="flow-chart" data-title="# 按类型释放值对象"></figure>

## 一句话职责


这五个 `free*Object` 函数是「`robj` 外壳」与「底层结构」之间的桥：按对象的实际编码挑出正确的底层释放函数，外壳本身留给引用计数层归还。

引用计数归零后按类型释放底层结构的五个函数（`freeStringObject`/`freeListObject`/`freeSetObject`/`freeZsetObject`/`freeHashObject`，被 `decrRefCount` 的 `switch(o->type)` 唯一调用）：它们只释放 `ptr` 指向的底层结构、不碰外壳，并按 `encoding` 各自分派——字符串只有 RAW 才 `sdsfree`（EMBSTR 走快路径、INT 空转），列表按 QUICKLIST/LISTPACK，有序集合按 SKIPLIST（dict+zsl+zset 三次释放）/BTREE/LISTPACK，集合与哈希把分派下沉到 `setTypeFree`/`hashTypeFree`（哈希释放前断言字段级过期元数据已标记 trash），未知编码一律 `serverPanic`；另有一组只把内存交还操作系统的 `dismissXxxObject`，仅在 jemalloc+Linux、非 THP、引用计数为 1 且平均单元超过一页时逐个遍历。

## 先讲个场景

一个值对象的引用计数被减到 0，就到了释放它的时候。释放分两层：外层由引用计数层统一负责——`decrRefCount` 在计数归零后做完与 `type` 相关的分派，最后把 `robj` 外壳本身归还；内层才是本页的五个函数——按逻辑类型（字符串、列表、集合、有序集合、哈希）分派出去，再由每个函数按当前编码挑出真正要释放的底层结构。它们都遵守同一套约定：只释放 `ptr` 指向的东西；碰上自己认不出的编码（比如编码字段被改坏了）就直接 `panic`，而不是悄悄放过；有的类型要连带着处理挂在底层结构上的元数据——比如哈希的字段级过期时间，它作为字典的元信息挂在哈希表上，哈希被释放前必须先确认已被标记为垃圾。当对象还在、只是希望内存尽快能被系统收回去（比如 fork 出来的子进程序列化完一个值之后），另有一组 `dismissObject` 旁路，作用是把内存交还给分配器以便操作系统回收，而不是析构对象。

## 数据结构长什么样



### 底层结构的编码与释放函数对应

- 字符串：`encoding` 为 RAW（独立 sds）→ `sdsfree(o->ptr)`；EMBSTR（外壳内的 sds）与 INT（值存在 `ptr` 槽里）没有独立堆块。
- 列表：QUICKLIST → `o->ptr` 是一个 `quicklist`（带头尾节点指针与长度），`quicklistRelease` 逐个释放节点与其中的 listpack/lzf 块；LISTPACK → `lpFree(o->ptr)` 释放那块连续内存。
- 集合：四种编码（INTSET、LISTPACK、LISTPACK_EX、HT）的释放函数注册在 `t_set.c` 的 `setTypeOps` 表里，`setTypeGetOps(o->encoding)->free(o)` 取出调用；HT 编码的集合底层是 `dict`。
- 有序集合：SKIPLIST 的 `o->ptr` 是 `zset` 结构（内含一个成员→跳表结点的 `dict` 和一个 `zskiplist`）；BTREE 编码的底层是压缩 B+ 树；LISTPACK 编码是一块连续内存。
- 哈希：HT 编码的底层是 `dict`，且可能附带 `dictWithMetaHFE` 形式的元数据（`htGetMetadataEx(d)->expireMeta`）；LISTPACK、LISTPACK_EX（带过期时间的 listpackEx）、TMPL_LP、TMPL_ARRAY 各有一种表示。

### 这些结构里与「释放前必须成立」有关的字段

哈希字段级过期的元信息里有一个 `trash` 标记，断言它在 HT 与 LISTPACK_EX 释放前必须为 1——模型上可以理解为哈希从数据库摘除时设定「这块元数据已被搬走/作废」，然后才释放其主体；这条约定把释放顺序与过期元数据的清理绑在一起。`dismiss` 一侧用 `size_hint`（序列化值的大小）与元素数相除来估计「单个分配的平均大小」，与 `server.page_size` 比较决定要不要逐个成员 `dismiss`。

### QUICKLIST 的 quicklist 与节点

`quicklistRelease(o->ptr)` 处理的对象是一个 `quicklist` 结构：`head`/`tail` 指向双向链表的首尾节点，`len` 是节点数，`count` 是元素总数。每个 `quicklistNode` 有 `prev`/`next` 指针、`sz`（本节点数据区的字节数）、`entry`（指向数据区）以及压缩标记与 `container`（容器类型）。节点数据区可能是一个 listpack，也可能是被 LZF 压缩过的 `quicklistLZF`（有 `sz` 字段记录压缩后长度）。释放时遍历节点，按是否压缩解出 `entry` 长度并 `zfree`，再释放节点本身与 quicklist 结构。dismiss 一侧也要区分压缩与否，用 `quicklistLZF->sz` 或 `node->sz` 作为要交还的长度。

### TMPL 哈希与 LISTPACK_EX 的结构

模板化的哈希有两种形态：`TMPL_LP` 的底层是一块 listpack（模板字段共享，值连续存放）；`TMPL_ARRAY` 的底层是 `hashTemplateArray` 结构，带有 `field_count` 与一个 `sds` 指针数组 `values[]`（模板化字段的值）。释放时前者只需 `hashTemplateLpFree`，后者要连值数组一起释放。`LISTPACK_EX` 的底层是 `listpackEx` 结构，头部的 `lp` 指向数据 listpack，并带一个 `meta` 元数据（其中含 `trash` 标记）。

### `type` 与 `encoding` 两个枚举如何配合

`o->type` 只有少数几个值（字符串、列表、集合、有序集合、哈希、流、模块、数组、位图……），它决定 `decrRefCount` 调用哪个释放函数。`o->encoding` 在同一 `type` 下指出 `ptr` 真正指向什么：对字符串是 RAW/EMBSTR/INT；对列表是 QUICKLIST/LISTPACK；对集合是 INTSET/LISTPACK/LISTPACK_EX/HT；对有序集合是 SKIPLIST/BTREE/LISTPACK；对哈希是 HT/LISTPACK/LISTPACK_EX/TMPL_LP/TMPL_ARRAY。释放函数的任务就是把这个组合翻译成「要把哪些块还回分配器」。若组合不存在（例如类型是列表而编码是 HT），函数会走到 `serverPanic`。

## 机制是什么



一个 `robj` 的内存分两块：外壳本身（`sizeof(robj)`），以及 `ptr` 指向的底层结构。释放必须分两步——先按编码释放底层结构，再归还外壳。第二步由 `decrRefCount` 统一完成（那是 d01 的事），第一步就是本页这五个函数干的。

五个函数按逻辑类型分：`freeStringObject`（字符串）、`freeListObject`（列表）、`freeSetObject`（集合）、`freeZsetObject`（有序集合）、`freeHashObject`（哈希）。它们共同遵守两条约定：

- **只释放底层结构，不碰外壳。** 外壳的归还路径只有一条，集中在引用计数层。
- **必须按当前编码分支。** 同一个逻辑类型有多种物理表示，释放方式各不相同；用错编码释放轻则泄漏，重则读到已释放内存。

有些类型的释放还要连带处理「登记在全局结构里的元数据」——哈希的字段级过期时间就是这样，它挂在底层 dict 的元数据上，释放前必须确认它已经被标记为垃圾。

### 为什么分两步、为什么按编码分派

`robj` 是统一外壳，但外壳里的 `ptr` 的解释完全依赖 `encoding`：字符串的 `ptr` 可能是 RAW 的 sds、EMBSTR 嵌在外壳内的 sds、也可能是一个整数；集合可能是 intset、listpack 或字典；哈希可能是 listpack、带过期的 listpack、模板化的两种形态或字典。释放时必须先看编码才能知道该释放什么，否则要么泄露、要么把内嵌的东西当独立分配释放掉（严重错误）。把「外壳归还」与「底层结构释放」分开，是因为所有类型在这一步上完全一致（`zfree` 一个分配指针），留在引用计数层做一次即可；而底层结构各不相同，交给按类型分组的五个函数。类型分发（`o->type` 的 switch）放在 `decrRefCount`，编码分发放在各自的 free 函数里——这样新增一种编码只需改对应类型的释放函数，不需要动对象层。

### 为什么 `free` 只按类型、编码在下一层

`decrRefCount` 的 switch 只看 `o->type` 决定调哪个 `freeXxxObject`；每个函数内部才看 `o->encoding`。两层分开，是因为同一逻辑类型的不同编码释放差别很大：字符串的 RAW 要 `sdsfree`、EMBSTR 什么都不用做；有序集合的 SKIPLIST 要释放字典、跳表和 zset 结构三样，而 BTREE 只调一次 `zbtreeFree`。若把两层合成一个大 switch，入口处就会长到没法维护，且新增编码要动的地方更多。按类型分组的另一个效果是：每个函数能声明自己「释放的只是底层结构」，外壳归还在调用方统一处理。`dismiss` 系列则复用同一「类型 → 编码」结构，只是动作换成 `dismissMemory`。

## 怎么实现的



**`freeStringObject`。** 函数体只有一句条件：`if (o->encoding == OBJ_ENCODING_RAW) sdsfree(o->ptr);`。EMBSTR 的 sds 与外壳在**同一块内存**里，没有独立可释放的堆块；INT 编码的值直接存在 `ptr` 槽里，更没有堆块。所以这两种编码下这个函数什么都不做，外壳由 `decrRefCount` 一次性 `zfree` 掉。

**`freeListObject`。** 按编码二分：`OBJ_ENCODING_QUICKLIST` → `quicklistRelease(o->ptr)`；`OBJ_ENCODING_LISTPACK` → `lpFree(o->ptr)`；其它编码 `serverPanic("Unknown list encoding type")`。

**`freeSetObject`。** 函数体只有一句 `setTypeFree(o)`。真正的分派在 `src/t_set.c`：`setTypeFree` 取 `setTypeGetOps(o->encoding)->free(o)`——集合的四种编码（INTSET / LISTPACK / LISTPACK_EX / HT）各自在 `setTypeOps` 表里注册了释放函数。`src/t_set.c` 的注释写明它「Frees the internals of a set object (but not the robj itself). Called by freeSetObject() in object.c」。

**`freeZsetObject`。** 三种编码三种释放：`OBJ_ENCODING_SKIPLIST` → 取 `zs = o->ptr`，然后 `dictRelease(zs->dict)` 释放「成员到分数」的字典、`zslFree(zs->zsl)` 释放跳表、`zfree(zs)` 释放 zset 自己的外壳；`OBJ_ENCODING_BTREE` → `zbtreeFree(o->ptr)`；`OBJ_ENCODING_LISTPACK` → `zfree(o->ptr)`；默认 `serverPanic("Unknown sorted set encoding")`。

**`freeHashObject`。** 函数体只有一句 `hashTypeFree(o)`。分派在 `src/t_hash.c` 的 `hashTypeFree`：

- `OBJ_ENCODING_HT` → 释放前先判 `isDictWithMetaHFE((dict*)o->ptr)`，若该哈希登记过字段级过期时间，就断言 `htGetMetadataEx((dict*)o->ptr)->expireMeta.trash == 1`（含义是「它已经被标记为垃圾」），然后 `dictRelease`。
- `OBJ_ENCODING_LISTPACK` → `lpFree(o->ptr)`。
- `OBJ_ENCODING_LISTPACK_EX` → 断言 `((listpackEx *) o->ptr)->meta.trash == 1` 后 `listpackExFree(o->ptr)`。
- `OBJ_ENCODING_TMPL_LP` → `hashTemplateLpFree(o->ptr)`；`OBJ_ENCODING_TMPL_ARRAY` → `hashTemplateArrayFree(o->ptr)`。
- 默认 `serverPanic("Unknown hash encoding type")`。

**唯一的调用者。** 这五个函数在 `src/object.c` 之外没有别的调用点：全仓搜下来，调用方只有 `decrRefCount` 里那个按 `o->type` 的 switch（`OBJ_STRING` → `freeStringObject`、`OBJ_LIST` → `freeListObject`、`OBJ_SET` → `freeSetObject`、`OBJ_ZSET` → `freeZsetObject`、`OBJ_HASH` → `freeHashObject`）。也就是说，**引用计数归零是进入按类型释放的唯一入口**，没有旁路。

**退化与回退路径。**

- **字符串在 EMBSTR / INT 编码下没有可释放的底层结构。** 真实 caller 是 `src/object.c` 的 `decrRefCount`：EMBSTR 走 `zfree_with_size(o, sizeof(robj) + sdsAllocSize(o->ptr))` 快路径，直接跳过 `freeStringObject`；INT 编码走普通路径调用 `freeStringObject`，而该函数因编码不是 RAW 而什么都不做。
- **未知编码直接 panic，不静默放过。** 真实 caller 是 `decrRefCount` 的 switch：一旦 `o->type` 与 `o->encoding` 对不上（例如编码被改坏），`freeListObject` / `freeZsetObject` / `hashTypeFree` 会 `serverPanic`。
- **集合与哈希的释放要多走一层。** 真实 caller 仍是 `decrRefCount`：`freeSetObject` → `setTypeFree` → `setTypeGetOps(...)->free(o)`，`freeHashObject` → `hashTypeFree` → 按编码的 switch。
- **旁路：只归还内存、不逐个析构。** `src/object.c` 里与这五个函数一一对应的还有 `dismissStringObject` / `dismissListObject` / `dismissSetObject` / `dismissZsetObject` / `dismissHashObject`，它们走的是 `dismissMemory` 而不是 `free`，效果是把内存还给分配器以便操作系统回收。统一入口 `dismissObject` 的注释写明它为什么有条件地逐个归还：「Because of the cost of iterating all node/field/member/entry of complex data types, we iterate and dismiss them only when approximate average we estimate the size of an individual allocation is more than a page size of OS」——平均单元不超过一个内存页时，只交出顶层结构，不进去遍历。

**边界说明。** 这些函数调用的是 `sdsfree` / `lpFree` / `quicklistRelease` / `dictRelease` / `zslFree` / `zfree` 等，最终落到 `zmalloc` / `zfree`；分配器统计与 RSS 记账属于 e07，本页不展开。

### 各函数的精确分支

`freeStringObject`：`encoding == OBJ_ENCODING_RAW` 时 `sdsfree(o->ptr)`，其余什么都不做。`freeListObject`：QUICKLIST → `quicklistRelease`，LISTPACK → `lpFree`，否则 `serverPanic("Unknown list encoding type")`。`freeSetObject` 直接转给 `setTypeFree`，它按 `o->encoding` 从 `setTypeOps` 表里取出对应释放函数。`freeZsetObject` 用 switch：SKIPLIST 先 `dictRelease(zs->dict)` 再 `zslFree(zs->zsl)` 最后 `zfree(zs)`；BTREE → `zbtreeFree(o->ptr)`；LISTPACK → `zfree(o->ptr)`；默认 panic。`freeHashObject` 转 `hashTypeFree`：HT 时若是带元数据的字典先断言 `trash == 1` 再 `dictRelease`；LISTPACK → `lpFree`；LISTPACK_EX 断言 `meta.trash == 1` 后 `listpackExFree`；TMPL_LP / TMPL_ARRAY 分别调模板释放函数。另有 `freeModuleObject`（先调模块类型的 `free` 回调再释放 `mv`）、`freeStreamObject`、`freeArrayObject`、`freeGCRAObject`。`dismissObject` 的结构与此同构：按 `o->type` 调 `dismissXxxObject`，内部按编码处理，并在平均单元 ≥ 页大小时才遍历成员。

### dismiss 与 free 的逐项对照

`dismissStringObject` 只在 RAW 时 `dismissSds(o->ptr)`。`dismissListObject`：QUICKLIST 时若 `size_hint / ql->len >= server.page_size` 就遍历节点，压缩节点用 `((quicklistLZF*)node->entry)->sz`、未压缩用 `node->sz` 作为长度调 `dismissMemory`；LISTPACK 时 `dismissMemory(o->ptr, lpBytes(o->ptr))`；其他编码 panic。`dismissSetObject`：HT 且平均成员 ≥ 页时遍历字典条目，带成员级过期（`setHashtableHasExpire(o)`）用 `sEntryDismissMemory` 否则 `dismissSds`，然后 `dismissDictBucketsMemory(set)`；LISTPACK_EX / INTSET / LISTPACK 直接按各自长度 dismiss 整块。`dismissZsetObject`：SKIPLIST 且平均成员 ≥ 页时沿 `zsl->header->level[0].forward` 逐结点 `dismissMemory(zn, 0)`，再对 `zs->dict` 做 `dismissDictBucketsMemory`；BTREE 调 `zbtreeDismissMemory`；LISTPACK 按 `lpBytes`。`dismissHashObject`：HT 同理遍历 `hEntryDismissMemory` 与 `dismissDictBucketsMemory`；LISTPACK、LISTPACK_EX（`lpt->lp`）、TMPL_LP 各按 `lpBytes`；TMPL_ARRAY 在平均 ≥ 页时对 `hta->values[i]` 逐个 `dismissSds`，再 `dismissMemory(hta, sizeof(*hta) + n*sizeof(sds))`。`dismissStreamObject` 在 `raxSize(rax) > 0` 且平均 ≥ 页时用 `raxStart`/`raxSeek("^")`/`raxNext` 遍历条目，每个 `ri.data` 按 `lpBytes` dismiss。

## 一次操作里数据怎么变



### 删除一个哈希键时的两层释放

假设键 `h` 是一个 HT 编码的哈希并带字段级过期。执行 `DEL h`：`dbGenericDelete` 把条目从主字典与过期字典里摘掉后，引用计数减到 0 进入 `decrRefCount`。此时计数归零、类型是哈希：若不是 EMBSTR 快路径，就按 `type` 走 `freeHashObject(o)` → `hashTypeFree(o)`。后者看到 `encoding` 是 HT：先检查这个字典是不是带字段级过期元数据的形态（`isDictWithMetaHFE`），是就断言 `expireMeta.trash == 1`——确认过期元数据已经作废；然后 `dictRelease(dict)` 释放字典里所有条目、字段、值以及桶数组。回到 `decrRefCount`，再对 `kvobj` 的分配起点 `zfree(alloc)` 归还外壳。整个过程没有动哈希里任何字段的值（它们在摘链时已被处理或随字典一起释放）。若此前这个键已经以字段级过期时间为理由被清理过一遍，就只是一次普通无元数据哈希的释放。

### 一次列表键被删除时释放链上的节点

设键 `mylist` 是一个 QUICKLIST 编码的列表。`DEL mylist` 把键从主字典与过期字典里摘掉，引用计数归零。`decrRefCount` 不走 EMBSTR 快路径（不是字符串），按 `o->type` 进 `freeListObject(o)`：编码为 QUICKLIST，于是 `quicklistRelease(ql)`。它从 `head` 开始沿 `next` 逐个节点：若节点带压缩标记则先取 `quicklistLZF->sz` 的长度并释放压缩数据块与节点，否则释放 `entry` 指向的 listpack 数据与节点；最后释放 `quicklist` 结构本身。每个 listpack 内部（一个连续块）不用逐元素释放——整块 `zfree` 即可。回到 `decrRefCount`，再 `zfree(alloc)` 归还 `robj` 外壳（若 `iskvobj`，`alloc` 是含元数据的分配起点）。过程中没有用到摘要里的元素值，也不发通知——通知在删除键的入口已经发过。若是 LISTPACK 编码（同一逻辑类型但很小），路径不同：`lpFree(o->ptr)` 一块就结束。

### 一次带字段级过期的 HT 哈希被覆盖时的释放

再设一个场景：键 `h` 是一个 HT 编码、带字段级过期的哈希，被 `SET h x` 覆盖（类型从哈希变成字符串）。`dbSetValue` 以 overwrite 语义替换：它先把旧值对象用 `incrRefCount` 保住、走完模块回调与唤醒后 `decrRefCount(old)`。计数归零时 `type` 是 `OBJ_HASH`，进 `freeHashObject` → `hashTypeFree`：编码是 HT，`isDictWithMetaHFE` 为真，于是断言 `htGetMetadataEx(d)->expireMeta.trash == 1`；若该断言成立，`dictRelease(d)` 释放整个字典（含各条目、字段与值），随后 `decrRefCount` 对 `kvobj` 的分配起点做 `zfree(alloc)`。原先挂在字段上的过期时间随字典一起消失；新值 `x` 是字符串对象，此刻已装进同一个键值对象。

## 边界与常见误解


1. **「这五个 free 函数会归还 `robj` 外壳」——不会。** 外壳的归还只有一条路：`decrRefCount` 最后对 `alloc` 调 `zfree`（其中 `kvobj` 的 `alloc` 由 `kvobjGetAllocPtr` 取得）。
2. **「EMBSTR 的字符串释放时要 `sdsfree`」——不用。** 它与外壳同块分配；`freeStringObject` 只在 RAW 时才 `sdsfree(o->ptr)`。
3. **「INT 编码的字符串要释放点东西」——不用。** 值直接存在 `ptr` 槽位里；`freeStringObject` 因编码不是 RAW 而什么都不做。
4. **「未知编码会被静默跳过」——不会。** `freeListObject`、`freeZsetObject`、`hashTypeFree` 碰到不认识的编码都 `serverPanic`，编码被改坏的情况会立刻炸出来。
5. **「`free` 与 `dismiss` 是同一件事」——不是。** `free` 是对象销毁时真正释放内存；`dismissObject` 是对象仍存活时把内存交还操作系统以便回收（`madvise(MADV_DONTNEED)` 一类的操作），只在 jemalloc + Linux 才有实际效果，且在 `thp_enabled` 时为安全直接返回。
6. **「`dismiss` 会对每个元素逐个操作」——不一定。** 复杂类型只有估计的平均单个分配 ≥ 一页（`size_hint / 元素数 >= server.page_size`）时才遍历逐个 `dismissMemory`，否则只交出顶层结构。
7. **「free 函数在 db 层也会被直接调用」——没有别的调用点。** 这五个函数在 `src/object.c` 之外没有任何调用者，唯一来源是 `decrRefCount` 里按 `o->type` 的 switch。

8. **「`dismissObject` 与 `decrRefCount` 会互相调用对方」——不会。** `dismiss` 路径不改变引用计数（它要求 `refcount == 1` 才动作），也不释放外壳；它只是把内存页交还系统。
9. **「解散对象（dismiss）在有透明大页的系统上照样可用」——不会。** `dismissObject` 第一行就是 `if (server.thp_enabled) return;`，因为 `madvise(MADV_DONTNEED)` 在透明大页下可能不生效。

## 关键取舍


**源码事实：** 五个 free 函数只释放底层结构，外壳一律由 `decrRefCount` 归还。**源码事实：** 释放必须按当前编码分支，未知编码一律 panic。**源码事实：** 集合与哈希把编码分派下沉到各自的文件（`src/t_set.c` / `src/t_hash.c`），`src/object.c` 里只剩一行转发。**源码事实：** 哈希释放前要断言字段级过期元数据已被标记为 trash。**源码事实：** `freeStringObject` 对 EMBSTR 与 INT 编码不做任何释放。

**架构推论：** 把「按编码分派」下沉到类型文件、对象层只保留「类型名 → 释放函数」的映射，好处是新增编码时不必改对象层；代价是多了一层调用，`src/object.c` 里的 `freeSetObject` / `freeHashObject` 已经薄到只剩一行。**架构推论：** 未知编码选择 panic 而不是静默跳过，是把「内存状态被改坏」这类问题在第一时间炸出来，而不是带着可疑状态继续跑；代价是任何编码改动若漏改释放函数，都会立刻变成服务不可用而不是慢慢泄漏。**架构推论：** 字符串释放要区分 RAW 与 EMBSTR，根源是 EMBSTR 把两块内存合成了一块；这条差异把心智负担推给了上层——拷贝路径必须自己判断编码，编码判断因此散落在多处。**架构推论：** 「dismiss」与「free」分成两套并行实现，可以让后台删除只归还内存而不逐个析构，代价是同一套类型分派被写了两遍，两边不同步就会产生行为差异（例如 dismiss 路径覆盖的编码集合与 free 路径不一致）。主核若要在多写者下做到同样的效果，更可能选择单一析构路径 + 引用计数归零触发，而不是维护两套并行的类型分派。

### 编码分派下沉到类型文件

`object.c` 里 `freeSetObject` 与 `freeHashObject` 只剩转发，真正的编码 switch 在 `t_set.c`、`t_hash.c`。好处是新增编码时不必改动对象层，坏处是多一层调用，而且读到这两个函数时看不出会释放哪些结构，必须跳过去看。`freeListObject` 与 `freeZsetObject` 却把 switch 留在对象层——它们的编码种类少、且各自类型文件未必提供统一的 `typeFree` 入口。这种布局是逐步演进的结果，并非一个统一规则。

### 未知编码选择 panic

遇到不认识的编码直接 `serverPanic` 而不是静默跳过：静默跳过在「对象已从键空间摘除、其扩展结构仍被引用」的情况下会造成泄漏，或者更糟——错误释放内嵌内存。panic 让这种被改坏的内存状态第一时间暴露为服务不可用，而不是慢慢泄漏。代价是任何新增编码若忘了改释放函数，上线就会崩而不是无害地退。

### dismiss 的门槛与平台

`dismissMemory` 的意义在于避免写时复制：fork 出的子进程序列化完成后不再访问这些页，把它们 `madvise` 掉可以降低父子进程共享页的 COW 成本。但这有两个前提：分配器是 jemalloc 且运行在 Linux（否则操作无效），以及透明大页未开启（开启时 `madvise(DONTNEED)` 可能不起作用）。逐个成员遍历很贵，所以用「平均一个分配 ≥ 一页」这一启发式来限制遍历范围，只对大概率有大块内存可回收的对象这么做。这个贪心的代价是可能漏掉一些本来可回收的大对象（平均小但个别很大的情况）。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/object.c` | `freeStringObject` | 释放字符串的底层 sds；只有 RAW 编码才有独立堆块可释放 |
| `src/object.c` | `freeListObject` | 按 QUICKLIST / LISTPACK 编码释放列表的底层结构 |
| `src/object.c` | `freeHashObject` | 转发给 `src/t_hash.c` 的 `hashTypeFree`，由后者按哈希编码释放 |
| `src/object.c` | `freeSetObject` | 转发给 `src/t_set.c` 的 `setTypeFree`，由后者按集合编码释放 |
| `src/object.c` | `freeZsetObject` | 按 SKIPLIST / BTREE / LISTPACK 编码释放有序集合的底层结构 |

### 符号与文件对应

- `src/object.c`：`freeStringObject`（568）、`freeListObject`（574）、`freeSetObject`（584）、`freeZsetObject`（588）、`freeHashObject`（608）、`freeModuleObject`（612）、`freeStreamObject`（618）、`freeGCRAObject`（623）、`freeArrayObject`（632）；`dismissStringObject`（705）、`dismissListObject`（712）、`dismissSetObject`（737）、`dismissZsetObject`（771）、`dismissHashObject`（799）、`dismissStreamObject`（841）、`dismissArrayObject`（861）、`dismissObject`（887）。
- `src/t_set.c`：`setTypeFree`、`setTypeGetOps`；`src/t_hash.c`：`hashTypeFree`、`isDictWithMetaHFE`、`htGetMetadataEx`、`listpackExFree`、`hashTemplateLpFree`、`hashTemplateArrayFree`。
- `src/quicklist.c`：`quicklistRelease`；`src/listpack.c`：`lpFree`；`src/dict.c`：`dictRelease`、`dismissDictBucketsMemory`；`src/t_zset.c`：`zslFree`、`zbtreeFree`；`src/stream.c`：`freeStream`。

### 几个长度函数与范围

`quicklistRelease` 在 `src/quicklist.c`；`lpFree`、`lpBytes` 在 `src/listpack.c`；`intsetBlobLen` 在 `src/intset.c`；`dismissDictBucketsMemory`、`dictRelease` 在 `src/dict.c`；`zslFree` 与 `zbtreeFree` 在 `src/t_zset.c`；`freeStream` 与流相关的遍历在 `src/stream.c`；`raxStart`/`raxSeek`/`raxNext`/`raxStop` 在 `src/rax.c`；`arFree`/`arDismiss` 在 `src/array.c`（模块公共数组类型）；`sEntryDismissMemory`、`hEntryDismissMemory` 在 `t_set.c`/`t_hash.c` 里。

## 参考



- [Redis 源码：object.c](https://github.com/redis/redis/blob/unstable/src/object.c)
- [Redis 源码：t_hash.c](https://github.com/redis/redis/blob/unstable/src/t_hash.c)
- [Redis 源码：t_set.c](https://github.com/redis/redis/blob/unstable/src/t_set.c)
- [Redis 文档：内存优化](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/)

- [Redis 源码：src/object.c 的 freeStringObject / freeListObject / freeZsetObject](https://github.com/redis/redis/blob/unstable/src/object.c)
- [Redis 源码：src/t_hash.c 的 hashTypeFree](https://github.com/redis/redis/blob/unstable/src/t_hash.c)
- [Redis 源码：src/t_set.c 的 setTypeFree](https://github.com/redis/redis/blob/unstable/src/t_set.c)

- [Redis 源码：src/object.c 的 dismiss 系列与 dismissObject](https://github.com/redis/redis/blob/unstable/src/object.c)
- [Redis 源码：src/quicklist.c（quicklistRelease 与节点结构）](https://github.com/redis/redis/blob/unstable/src/quicklist.c)
- [Redis 源码：src/listpack.c（lpFree 与 listpack 布局）](https://github.com/redis/redis/blob/unstable/src/listpack.c)

## 与主核 / AI 的关系

主核若采用「一份逻辑值对应多种物理表示」的设计，释放路径就必须像 Redis 一样**按当前表示分派**，而不能按逻辑类型分派——否则就会重演「用 listpack 的方式释放一个 quicklist」这类错误。Redis 这套做法里最值得抄的是**把编码分派下沉到拥有该编码的类型文件**，主核的多模态列（向量列、倒排列、位图列）可以照此把各自的析构逻辑收在列自己的实现里，对象/元数据层只维护「列类型 → 析构入口」的映射。反过来，主核不能照抄的是**用进程 panic 处理编码不匹配**：Redis 是单线程，panic 等于快速失败；主核是多写者引擎，编码状态被改坏时更可能表现为读到了半析构的对象，需要靠校验与断言把问题定位到写入点，而不是让整个引擎退出。AI 侧若把模型输出、向量缓存挂在同一套对象层上，释放时的编码判断必须按主核自己的并发模型重新确认，尤其是「引用计数归零」这个唯一入口在主核里不能照搬成简单的计数相等。
