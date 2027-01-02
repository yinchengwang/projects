---
project: redis
feature: robj-refcount
page_type: feature
schema_version: 2
refs:
  - path: src/object.c
    symbols: [incrRefCount, decrRefCount, createStringObject]
---

# 对象与引用计数

<figure class="wiki-viz" data-viz="redis-d01-robj-refcount" data-kind="flow-chart" data-title="# 对象与引用计数"></figure>

## 一句话职责

Redis 用一个 22 位引用计数标记一个值对象被谁持有；计数归零即销毁对象，而「共享对象」与「栈上对象」用两个保留值把这两种非所有权语义编码进同一个字段。

## 先讲个场景

Redis 里所有的值都包在一个 `robj`（`struct redisObject`）里：一个很短的头部告诉外界"这是什么类型、内部用什么编码表示、有没有人还在用它"，再用一个指针指向真正的数据。这个头部里有个关键字段 `refcount`——引用计数——它是这一层唯一的"持有权凭证"：谁想继续留着这个对象，谁就 `incrRefCount`；谁用完了，谁就 `decrRefCount`；计数减到 0，这个对象就被释放掉。复杂的部分在于两种特殊对象。一种是**全局共享对象**（如小整数）：它被所有客户端、所有线程共用，计数被设成一个特殊的"不可变"值——加一、减一都是空操作，所以多个线程可以不加锁地读它。另一种是**栈上对象**：它根本不在堆上，计数被设成另一个标记值，对它做任何引用计数操作都算编程错误（会 panic），用它的代码必须绕开计数路径。`robj` 头部还有 `iskvobj` 位：为 1 时这个外壳其实是键值统一对象 `kvobj` 的基座，后面紧跟着内嵌的键名和一些元数据位。

## 数据结构长什么样


### 位域布局

`struct redisObject` 的前五个字段是位域：`unsigned type:4`（逻辑类型：字符串、列表、集合、有序集合、哈希、流、模块…）、`unsigned encoding:5`（物理编码：RAW、EMPTY、LISTPACK、HT、SKIPLIST、EMBSTR、INT…）、`unsigned refcount:22`、`unsigned iskvobj:1`、`unsigned metabits:8`、`unsigned lru:24`，最后是 `void *ptr`。注释特别标明 `metabits` 与 `lru` **只在 `iskvobj` 为 1 时有意义**——普通的 `robj`（比如一个命令参数里的临时字符串）不读这两个字段。`refcount` 只有 22 位，最大值 4194303 被保留给共享对象，4194302 给栈上对象，因此普通对象的计数上限是 4194301。`ptr` 根据 `type` 与 `encoding` 被解释成不同东西：sds 指针、字典指针、跳表指针、quicklist 指针，或者对整数编码的字符串来说，值直接编码在 `ptr` 里。

### kvobj：同一结构多出的部分

`iskvobj` 为 1 时，`robj` 基座后面依次是：一个字节的 `kvBits`（键 sds 的类型、no_evict 位）、内嵌的键名 sds；对小字符串值还有内嵌在键之后的值 sds。头部的注释给了布局示意：`serverObject(16 字节) | kvbits(1) | key | value`。带元数据（如过期时间）时，8 字节一格的元数据块排在 `serverObject` 之前，按类别逆序排列，对象指针仍指向 `serverObject`，因此释放时必须用 `kvobjGetAllocPtr(o)` 找回真正的分配起点。`kvBits` 里还带 `no_evict` 位，对应键级淘汰时跳过的「受保护键」。

### 三种字符串形态的结构差别

同为字符串对象，`encoding` 不同，内存布局完全不同。**整数编码**（INT）：`ptr` 字段本身不指向任何地址，而是把整数值按指针宽度存进去；这样一个非常小的整数对象就是 16 字节外壳，无任何额外分配，`OBJECT ENCODING` 也报告为 `int`。**EMBSTR**：`robj` 与 sds 头加上字符内容一次性分配，`ptr` 指向紧跟在外壳后面的那段 sds；释放时一次 `zfree_with_size` 归还整个块。**RAW**：`robj` 单独分配，`ptr` 指向另一块单独分配的 sds，释放分两步。一个字符串在创建时会先在整数与 EMBSTR 之间选择；命令执行结束时 `tryObjectEncoding` 还可能把 RAW 的、能被解析为整数的字符串转成 INT——这些编码转换的判定见 d02。对本页的要点是：不论哪种编码，持有权凭证都是同一外壳里的 `refcount`，释放时按 `type` 分派不同的 `freeXxxObject` 处理底层结构。

### 共享对象集合里的样子

`createSharedObjects` 在启动时造好若干共享值，它们被 `makeObjectShared` 把计数改成 `OBJ_SHARED_REFCOUNT`；最显眼的是 `shared.integers[OBJ_SHARED_INTEGERS]`（一万个），每个都是一个整数编码的 robj。还有共享的错误回复 `shared.syntaxerr`、空批量串、以及共享的「零/一」等常用字符串对象。它们都是普通的 robj，只是计数特殊。`makeObjectShared` 的注释说，这些对象可以在整个「对象空间」里被任意共享，计数不可变，因此不同线程访问它们时无需互斥锁。

### kvobj 布局里与引用计数相关的一字节

`kvobj` 的 `serverObject` 之后紧跟一个字节 `kvBits`：`key_sds_type:2`（内嵌键的 sds 头类型）、`no_evict:1`（受保护键位）、余下 5 位保留。带元数据时，8 字节的元数据块排在 `serverObject` 之前，所以从 `kvobj*` 指针往前数要看 `metabits` 才能知道分配起点——这就是 `kvobjGetAllocPtr` 的作用。普通 `robj` 没有 `kvBits`（只有 `iskvobj` 才有这个字节）。

## 机制是什么



`robj`（`struct redisObject`，定义在 `src/object.h`）是 Redis 里所有值的统一外壳：`type:4`、`encoding:5`、`refcount:22`、`iskvobj:1`、`metabits:8`、`lru:24` 几个位域加一个 `void *ptr`。`type` 说明它是哪种逻辑类型，`encoding` 说明它内部用哪种物理表示，`ptr` 指向底层结构。`metabits` 与 `lru` 只在 `iskvobj` 为 1 时有意义——那时这个 `robj` 就是键空间里的 `kvobj`，键的 sds 被嵌在外壳之后；`src/object.h` 的注释写明「metabits and lru are Relevant only when iskvobj is set」。

引用计数是这一层唯一的「持有权」凭证：谁想留着这个对象，谁就 `incrRefCount`；用完必须 `decrRefCount`，减到 0 就地释放。计数不是普通整数，`src/object.h` 留了两个保留值：

- `OBJ_SHARED_REFCOUNT` = `(1 << OBJ_REFCOUNT_BITS) - 1`，`OBJ_REFCOUNT_BITS` 是 22，即 4194303，注释写的是「Global object never destroyed」。
- `OBJ_STATIC_REFCOUNT` = `(1 << OBJ_REFCOUNT_BITS) - 2`，即 4194302，注释是「Object allocated in the stack」。
- `OBJ_FIRST_SPECIAL_REFCOUNT` 就等于 `OBJ_STATIC_REFCOUNT`。

这两个保留值的意义在于：**共享对象的计数是「不可变」的**，增和减都是空操作，因此多个线程可以不加锁地读同一个共享对象；**栈上对象的计数是「只读标记」**，对它做引用计数操作属于编程错误，调用方必须显式绕开。

本页只讲计数本身的增减规则与字符串对象的创建形态。按类型释放底层结构是另一件事（d03），编码如何选择与切换也是另一件事（d02）。

### 引用计数这一层解决什么问题

`robj` 是值的统一外壳，而同一个值可能被多个地方同时引用：键空间里的键、命令参数数组、共享整数表、客户端的 `argv`、延迟释放队列、被追踪的 LRU 候选池……一处释放不能影响别处仍在读它的指针。于是每个对象记一个引用计数：谁要持有谁加一，谁要放弃谁减一，减到 0 才真正释放底层结构与外壳。这一层也被扩展出两种特殊形态——共享对象（计数不可变，多线程只读免锁）与栈上对象（计数只读标记）。普通对象之外，`robj` 还承担两种角色：命令参数/临时值，以及键空间里带键名与元数据的 `kvobj`（由 `iskvobj` 区分，后者才是键值统一对象）。

### 共享对象如何被『找到』

共享小整数的 lookup 发生在「把长期值为整数形式的对象装进库」这条路径：`createStringObjectFromLongLongWithOptions(value, …)` 先看值是否在 `OBJ_SHARED_INTEGERS` 范围内、且全局的共享开关没有关闭；满足就返回 `shared.integers[value]`，否则分配一个新的整数对象。返回的对象带着共享计数，于是它在键空间里的每一次出现、以及命令参数解析时引用的同一小整数，都是同一个指针。这个思路本身很简单，价值在于把最常出现的值（0 到 9999）变成常量。`createSharedObjects` 还造了若干其他共享对象，它们同样被 `makeObjectShared` 标记成不可变计数。

## 怎么实现的


**增。** `incrRefCount` 分三层：正常计数只有在 `o->refcount < OBJ_FIRST_SPECIAL_REFCOUNT - 1` 时才 `++`；等于 `OBJ_SHARED_REFCOUNT` 时走注释里写的「Nothing to do: this refcount is immutable」；等于 `OBJ_STATIC_REFCOUNT` 时 `serverPanic("You tried to retain an object allocated in the stack")`；其余落到 `serverPanic("You tried to retain an object with maximum refcount")`。也就是说普通对象的计数最高只能涨到 `OBJ_FIRST_SPECIAL_REFCOUNT - 1`，再往上就是越界。

**减。** `decrRefCount` 依次做这些事：

1. 计数等于 `OBJ_SHARED_REFCOUNT` 就直接 `return`——共享对象永远不会被销毁。
2. 计数 `<= 0` 走 `serverPanic("illegal decrRefCount for object with: type %u, encoding %u, refcount %d")`，把类型、编码、计数一起打出来。
3. 计数减一；只有减到 0 才进入释放。
4. 释放先试一条 EMBSTR 快路径：`o->type == OBJ_STRING && o->encoding == OBJ_ENCODING_EMBSTR && !o->iskvobj` 时，`serverAssert(sdsType(o->ptr) == SDS_TYPE_8)`（断言旁的注释写明「embstr always type_8」），然后 `zfree_with_size(o, sizeof(robj) + sdsAllocSize(o->ptr))` 一次性归还。源码注释写明这条快路径的目的：「no inner allocation to free, and we can compute the alloc size to hint jemalloc for a faster deallocation」。
5. 非快路径下，`o->ptr != NULL` 时按 `o->type` 分派到 `freeStringObject` / `freeListObject` / `freeSetObject` / `freeZsetObject` / `freeHashObject` / `freeModuleObject` / `freeStreamObject` / `freeGCRAObject`（`ENABLE_GCRA` 编译开关下）/ `freeArrayObject` / `bitroarFree`，默认 `serverPanic("Unknown object type")`。分派前还要处理 `iskvobj` 情形：`alloc = kvobjGetAllocPtr(o)` 取到真实分配指针，若 `getModuleMetaBits(o->metabits)` 非零还要先 `keyMetaOnFree((kvobj *)o)` 摘掉模块元数据。最后 `zfree(alloc)` 归还外壳本身。

**共享对象的持有约定。** `src/object.c` 的 `makeObjectShared` 把 `refcount` 置成 `OBJ_SHARED_REFCOUNT`；它上方的注释给出理由：共享对象「can be shared everywhere in the "object space" of Redis」，计数不可变，于是「free to access shared objects such as small integers from different threads without any mutex」。`src/server.c` 的 `createSharedObjects` 用它造了 `OBJ_SHARED_INTEGERS` 个共享小整数（`OBJ_SHARED_INTEGERS` 在 `src/server.h` 里是 10000），`src/object.c` 的 `createStringObjectFromLongLongWithOptions` 在值落在 `[0, OBJ_SHARED_INTEGERS)` 且未被禁用共享时，直接返回 `shared.integers[value]`。

**栈上对象。** `src/server.h` 的 `initStaticStringObject` 宏把栈上对象的 `refcount` 置为 `OBJ_STATIC_REFCOUNT`。`src/server.c` 的 `dictEncObjKeyCompare` 是这条约定的真实 caller，它的注释写明「Due to OBJ_STATIC_REFCOUNT, we avoid calling getDecodedObject() without good reasons, because it would incrRefCount() the object, which is invalid」，于是它在调用 `getDecodedObject` 前后都先判 `o->refcount != OBJ_STATIC_REFCOUNT`，栈上对象就完全绕开了引用计数路径。

**字符串对象的两种形态。** `createStringObject` 按长度二选一：长度不超过 `OBJ_ENCODING_EMBSTR_SIZE_LIMIT`（在 `src/object.c` 里定义为 44）走 `createEmbeddedStringObject`，否则走 `createRawStringObject`。函数上方的注释写明「The current limit of 44 is chosen so that the biggest string object we allocate as EMBSTR will still fit into the 64 byte arena of jemalloc」。两者的差别在内存布局：`createEmbeddedStringObject` 用 `zmalloc_usable(sizeof(robj) + val_sds_size)` 一次分配，外壳后面紧跟一个 SDS_TYPE_8 的 sds，外壳与字符串在同一块内存里；`createRawStringObject` 则是 `createObject(OBJ_STRING, sdsnewlen(ptr, len))`，外壳与 sds 是两块独立分配。

**退化路径。** 引用计数层有三条「什么都不做」的分支，都必须点名真实 caller：

- **共享对象增减皆空操作。** 真实 caller 是 `src/object.c` 的 `getDecodedObject`——它在 `sdsEncodedObject(o)` 为真时无条件 `incrRefCount(o)` 并把**原指针**返回（`sdsEncodedObject` 是 `src/server.h` 里的宏，判的是编码为 RAW 或 EMBSTR）。这条路径对共享对象是安全的：计数不变，调用方随后 `decrRefCount` 也不释放。
- **栈上对象增减皆非法。** 真实 caller 是上面提到的 `src/server.c` 的 `dictEncObjKeyCompare`，它显式跳过。
- **EMBSTR 免分派释放。** 真实 caller 是 `src/object.c` 的 `decrRefCount` 自身——计数归零时 EMBSTR 字符串不会走到 `freeStringObject`，而是直接 `zfree_with_size` 一次性归还；RAW 字符串才需要 `freeStringObject` 去 `sdsfree` 那块独立的 sds。

### 释放一个普通对象的完整路径

`decrRefCount` 先把计数减一；若结果不为 0 就返回。若等于 0：先看 EMBSTR 快路径（字符串 + EMBSTR 编码 + 非 kvobj），断言 sds 头是 `SDS_TYPE_8`，然后 `zfree_with_size(o, sizeof(robj) + sdsAllocSize(o->ptr))` 整个归还。否则走通用路径：先决定要归还的分配指针——普通对象就是 `o` 本身，`iskvobj` 则是 `kvobjGetAllocPtr(o)`，并且当 `getModuleMetaBits(o->metabits)` 非零时调用 `keyMetaOnFree((kvobj *)o)` 释放键上的模块元数据；然后如果 `o->ptr != NULL`，按 `o->type` 的 switch 调对应 `freeStringObject`/`freeListObject`/`freeSetObject`/`freeZsetObject`/`freeHashObject`/`freeModuleObject`/`freeStreamObject`/`freeArrayObject` 或 `bitroarFree`（`ENABLE_GCRA` 下另有 `freeGCRAObject`），未知类型 `serverPanic`；最后 `zfree(alloc)` 归还外壳本身。`incrRefCount` 则分三层：正常计数 `< OBJ_FIRST_SPECIAL_REFCOUNT - 1` 时自增；等于 `OBJ_SHARED_REFCOUNT` 什么都不做；等于 `OBJ_STATIC_REFCOUNT` 或更大时各自 `serverPanic`。

## 一次操作里数据怎么变


### 一次 SET 让共享小整数从生成到被持有

`SET counter 42`：命令层把值 "42" 转成对象时调 `createStringObjectFromLongLongWithOptions(42, …)`——值在 `[0, OBJ_SHARED_INTEGERS)` 内且共享没有被禁用，于是直接返回 `shared.integers[42]`，这个对象的 `refcount` 是 `OBJ_SHARED_REFCOUNT`。随后 `setKey` 把它放进键空间（写入键值对象时持有它，具体是 `dbSetValue` 里的就地交换或新对象构造）。于是这个 `robj` 被两个地方同时持有：全局共享整数表，以及这个键的值。由于共享对象的计数不可变，键空间里存的和共享表里的是同一个指针、同一计数——没有任何地方会因为"多了一个持有者"而加一。当键后来被覆盖、删除时，对它的 `decrRefCount` 只是对那个不可变计数做了一次空操作（`refcount == OBJ_SHARED_REFCOUNT` 就 return），对象不会被释放。反过来，如果值是一个超过共享范围的数（比如 123456），它会成为一个普通的整数编码对象，计数为 1，由键空间持有，释放时计数减到 0 才走类型分派归还。这就是共享对象的意义：最常见的值（小整数）永远不会分配、也不会被释放。

### 一次长字符串在 TTL 与保存期间的访问变化

再设一个场景：一个普通（非共享）的字符串对象 `v` 被键持有。`GET k` 走到 `lookupKey`，读取 `v` 的访问时间：若无活跃子进程且未带 NOTOUCH，就写 `val->lru = LRU_CLOCK()`（或 LFU 时 `updateLFU`），这动的是 `lru` 位域，不是计数；命中统计加一。此时 `v` 的 `refcount` 仍是 1——只有键空间持有它，访问查找并不会 `incrRefCount`。当 `SET k 其他值` 覆盖它时，`dbSetValue` 先 `incrRefCount(old)` 在模块回调期间保住旧对象（计数 1 → 2），完成回调后再 `decrRefCount(old)`（2 → 1）；若这最后一减得到 0（比如旧对象就是该键唯一持有者且没有被留在别处），就走释放路径；否则仍由别处持有。如果在 `rdbSave` 运行期间对象又被释放，子进程里的副本（fork 后各自的引用计数副本）各自做自己的减计数，因为内存是写时复制的。

## 边界与常见误解


1. **「`decrRefCount` 对共享对象会把它减到 0 再释放」——不会。** 计数等于 `OBJ_SHARED_REFCOUNT` 时直接 `return`；`incrRefCount` 同样是空操作。
2. **「对栈上对象做 `incrRefCount` 无害」——会 panic。** `serverPanic("You tried to retain an object allocated in the stack")`；`dictEncObjKeyCompare` 就是因为这一点才在调用 `getDecodedObject` 前判断 `refcount != OBJ_STATIC_REFCOUNT` 绕开计数。
3. **「普通对象的计数可以一直涨」——不能。** 22 位里最高两个值留给共享与栈上，超过 `OBJ_FIRST_SPECIAL_REFCOUNT - 1` 再 `incrRefCount` 会 `serverPanic("...maximum refcount")`。
4. **「`decrRefCount` 对已为 0 的对象是空操作」——不是。** 计数 `<= 0` 会 `serverPanic("illegal decrRefCount for object with: type %u, encoding %u, refcount %d")`。
5. **「`robj` 的 `metabits` 与 `lru` 对所有对象都有意义」——只对 `iskvobj == 1` 有意义。** `object.h` 注释写明「metabits and lru are Relevant only when iskvobj is set」。
6. **「`kvobj` 释放时直接 `zfree(o)` 即可」——不对。** 带元数据的 `kvobj` 有排在基座之前的元数据块，要 `kvobjGetAllocPtr(o)` 取真正的分配起点，且若带模块元数据位还要 `keyMetaOnFree`。
7. **「EMBSTR 对象释放时要先释放 `ptr` 指向的 sds」——不用。** EMBSTR 的 sds 与 `robj` 一次分配（内嵌），因此 `zfree_with_size(o, sizeof(robj) + sdsAllocSize(o->ptr))` 一次归还整个对象；它也不该是 `kvobj`（条件里有 `!o->iskvobj`）。

8. **「`incrRefCount` 对栈上对象也是加一」——不是，会 `serverPanic("You tried to retain an object allocated in the stack")`。** 栈上对象用宏 `initStaticStringObject` 初始化，计数是只读标记。
9. **「EMBSTR 释放路径对所有字符串对象都走」——只对 `!iskvobj` 的 EMBSTR 字符串。** kvobj 即使值是内嵌字符串，其释放走通用路径：先经 `kvobjGetAllocPtr` 取分配起点，再按 `o->type` 分派。
10. **「`refcount` 字段可以用来数一数一个对象被多少个地方持有」——对共享对象没有意义。** 它的计数是固定值 `OBJ_SHARED_REFCOUNT`，加一减一都不改变它。

## 关键取舍


**源码事实：** 引用计数是 22 位位域，普通对象的计数上限是 `OBJ_FIRST_SPECIAL_REFCOUNT - 1`，越界即 panic。**源码事实：** 共享对象的计数不可变，增减都是空操作，因此共享对象永不销毁。**源码事实：** 栈上对象的计数是错误标记，对它做增减都会 panic。**源码事实：** EMBSTR 的释放有专门快路径，跳过了按类型的分派。**源码事实：** `createStringObject` 的 44 字节阈值来自 jemalloc 的 64 字节 arena。

**架构推论：** 用两个保留值把「共享」与「栈上」这两种非所有权语义塞进同一个计数字段，省掉了额外标志位与额外分支，代价是这两个值不能再当普通计数用、正常计数上限被压到 4194301。**架构推论：** 共享对象「计数不可变」把并发读的安全性做进了数据表示本身——读线程不需要任何同步，因为计数根本不会被写；代价是共享对象永远不可改写，所以只能承载回复串、小整数这类不可变负载。**架构推论：** EMBSTR 把外壳与 sds 合成一次分配，收益是省一次分配、少一次 cache miss，代价是 sds 一旦需要扩容就要搬迁（sds 自身用预分配吸收小增长）。**架构推论：** 「计数归零即销毁」让生命周期管理成为线性成本，但 Redis 的值对象几乎不跨线程共享，计数争用极小；主核是多写者引擎，若照搬这套「单计数器 + 保留值」的约定，必须另外解决并发增减的原子性。

### 共享对象的代价：计数不再诚实

把运行期共享对象（`makeObjectShared` 设置 `OBJ_SHARED_REFCOUNT`）的计数设成不可变的固定值，换来的是任何线程都可以不加锁地读它——它比普通引用计数多一层「全局共享」的语义；代价是 `INFO` 之类的统计不能从计数上判断有多少持有者，也用不了「计数到 0 才释放」这条规则（它永不释放）。栈上对象同理：它的计数只是一个标识，真正说明"这些对象不能离开当前栈帧"。把这一层限制写进 `incrRefCount`/`decrRefCount` 的检查里（并 panic），任何错误的使用会在调试构建里立刻暴露，而不是留下悬空指针。

### 两个保留值挤在 22 位里

`OBJ_SHARED_REFCOUNT` 与 `OBJ_STATIC_REFCOUNT` 占据了 `refcount` 的高端值。普通对象最多才四百万个引用——在单线程 Redis 里远远够不到这个量级；保留它们几乎不花什么，却让特殊对象的判定变成一次整数比较。`OBJ_FIRST_SPECIAL_REFCOUNT` 被定义为 `OBJ_STATIC_REFCOUNT` 作为普通计数增长的边界。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/object.c` | `incrRefCount` | 引用计数递增，含共享对象、栈上对象、计数越界三条特殊分支 |
| `src/object.c` | `decrRefCount` | 引用计数递减，归零时按类型释放，含 EMBSTR 快速释放路径 |
| `src/object.c` | `createStringObject` | 按长度在 EMBSTR 与 RAW 两种形态之间创建字符串对象 |

### 符号与文件对应

- `src/object.h`：`struct redisObject`、`OBJ_REFCOUNT_BITS`、`OBJ_SHARED_REFCOUNT`、`OBJ_STATIC_REFCOUNT`、`OBJ_FIRST_SPECIAL_REFCOUNT`、`OBJ_ENCODING_*`、`kvBits`、`kvobjBits`。
- `src/object.c`：`incrRefCount`（636）、`decrRefCount`（650）、`makeObjectShared`、`createSharedObjects` 的调用方、`createStringObjectFromLongLongWithOptions`、`getDecodedObject`、`tryObjectEncoding`、`freeStringObject`（568）等 `freeXxxObject`。
- `src/server.h`：`initStaticStringObject` 宏、`OBJ_SHARED_INTEGERS`（10000）、`shared.integers` 等共享对象集合。
- `src/server.c`：`createSharedObjects`（造共享小整数等）、`dictEncObjKeyCompare`（绕过栈上对象的计数路径）。

### 编码常量的命名

`OBJ_ENCODING_*` 在 `src/object.h` 里从 0 开始编号：RAW 0、INT 1、HT 2、ZIPMAP 3（已不用）、LINKEDLIST 4（已不用）、BTREE 5（有序集合的压缩 B+ 树）、INTSET 6、SKIPLIST 7、EMBSTR 8、QUICKLIST 9、STREAM 10、LISTPACK 11、LISTPACK_EX 12、SLICED_ARRAY 13、TMPL_LP 14、TMPL_ARRAY 15、BITMAP_ROARING 16。它们占 5 位位域，所以在 `robj` 里刚好放得下。

## 参考



- [Redis 源码：object.c](https://github.com/redis/redis/blob/unstable/src/object.c)
- [Redis 源码：object.h](https://github.com/redis/redis/blob/unstable/src/object.h)
- [Redis 文档：内存优化](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/)
- [Redis 文档：OBJECT 命令](https://redis.io/docs/latest/commands/object/)

- [Redis 源码：src/object.h（robj 位域与 kvobj 布局）](https://github.com/redis/redis/blob/unstable/src/object.h)
- [Redis 源码：src/object.c（incrRefCount / decrRefCount / makeObjectShared）](https://github.com/redis/redis/blob/unstable/src/object.c)
- [Redis 文档：对象的类型与编码（OBJECT ENCODING）](https://redis.io/docs/latest/commands/object-encoding/)

- [Redis 命令文档：OBJECT ENCODING / OBJECT REFCOUNT](https://redis.io/docs/latest/commands/object-refcount/)
- [Redis 文档：内存优化与对象编码说明](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/)
- [Redis 源码：src/object.c 的 getDecodedObject 与 tryObjectEncoding](https://github.com/redis/redis/blob/unstable/src/object.c)

## 与主核 / AI 的关系

Redis 这套「单一计数 + 两个保留值」的持有权约定可以直接借鉴的是**语义部分**：主核若要给句柄（表、索引、页、事务上下文）做生命周期管理，同样需要区分「我拥有」「别人拥有」「我只是在读一个不该被改的共享结构」这三态，并让越权操作立刻失败而不是静默通过。不能照搬的是**实现部分**：Redis 的计数增减发生在单线程主循环里，天然不需要原子操作；主核是多写者引擎，同一个句柄的引用计数会被多个写者同时改动，主核必须用原子增减或读侧引用保护（epoch/RCU 之类）来替代裸计数，「计数不可变即线程安全」这条推论在主核不成立。AI 侧若把检索结果对象挂在缓存里并由推理线程异步读取，引用计数的判定与释放时机就要按主核自己的并发模型重新定义，不能假设读侧只是「看一眼」。
