---
project: redis
feature: ziplist-legacy-encoding
page_type: feature
schema_version: 2
refs:
  - path: src/ziplist.c
    symbols: [ziplistIndex]
---

# 旧版紧凑列表编码

<figure class="wiki-viz" data-viz="redis-d05-ziplist-legacy-encoding" data-kind="flow-chart" data-title="# 旧版紧凑列表编码"></figure>

## 一句话职责

ziplist 是 Redis 早期的紧凑列表编码，它靠「每个条目自带前一条目的长度」实现双向遍历；今天它只出现在读旧 RDB 快照的路径上，`ziplistIndex` 是这套定位语义的入口。

## 先讲个场景

`ziplist` 是 Redis 早期用来紧凑存放小列表/小哈希/小有序集合的一种结构：整个集合是一段连续的内存块，头部记着总字节数、最后一个条目的偏移以及元素个数；中间是首尾相接的条目，每条自己的头部先写明「我前面那条一共有多长」，再写「我这条是字符串还是整数、多长」。这样从任意一个条目出发，往前跳一步只需要减去前一条的长度字段，反向遍历是常数时间的；往后走则必须先把当前条目的编码头解开，才知道它有多长。每条目都带着「我前面那条多长」的冗余信息，一旦在中间插入或删除，后面所有条目的这个字段都要跟着改——这是 ziplist 最出名的代价。如今它已不是活跃编码：新写入的数据用 listpack 系的紧凑表示，ziplist 只留作**从旧版本 RDB 快照载入时的兼容格式**：读进来先校验完整性，再逐条目转成 listpack 或 quicklist，然后改掉对象的编码。也就是说它只在读路径上存在，不会留在内存里。

## 数据结构长什么样



### 头部三个字段与两个哨兵位置

`ziplist` 的开头是三个字段：`zlbytes`（整个 ziplist 占用的字节数，含头部与结束字节）、`zltail`（最后一个条目的偏移，用于 O(1) 跳到尾部）、`zllen`（条目数，uint16）。`ZIPLIST_HEADER_SIZE` 是 10 字节，`ZIPLIST_END_SIZE` 是 1（末尾的 `0xFF`）。`ZIPLIST_ENTRY_HEAD` 指向第一个条目、`ZIPLIST_ENTRY_TAIL` 通过 `zltail` 指向最后一个、`ZIPLIST_ENTRY_END` 指向结束字节。因为 `zllen` 只有 16 位，计数到达 `UINT16_MAX` 后停在该值，此时要知道确切条目数只能从头全扫一遍（`ziplistLen` 的文档如此）。整表另有 `ZIPLIST_MAX_SAFETY_SIZE = 1<<30` 的上限，防止 `zlbytes` 溢出。

### 条目与编码

条目是 `<prevlen><encoding><entry-data>`。`prevlen`：前一条目的总长度，< 254 时占 1 字节，≥ 254 时占 5 字节（首字节为 254，后跟 4 字节小端长度）。`encoding`：字符串有 3 种长度编码（`|00pppppp|` 6 位长度 ≤ 63、`|01pppppp|qqqqqqqq|` 14 位大端 ≤ 16383、`|10000000|qqqqqqqq|rrrrrrrr|ssssssss|` 32 位大端），整数有 6 种：int16、int32、int64、24 位带符号、8 位带符号、以及 `|1111xxxx|` 立即数编码（xxxx 取值 1..13，写入时是值减 1，因为 0000 与 1111 不可用）。整数一律按小端存，只有字符串长度字段按大端。条目本身可能同时是 `prevlen` 1 或 5 字节与 encoding 1 或 5 字节的组合。

### 一个 5 元素 ziplist 的字节样子

假设五个元素是四个字符串和一个整数，按顺序排列。头部 10 字节：`zlbytes` 等于整段字节数，`zltail` 等于末尾那个条目相对起点的偏移，`zllen` 为 5。第一个条目的 `prevlen` 是 0（它前面没有条目），之后每个条目的 `prevlen` 是其前一个条目的总字节数——可能 1 字节（前面短）也可能 5 字节（前面长过 253 字节）。字符串条目按照长度选编码：2 字节用 6 位头 |00pppppp|；100 字节用 14 位头；上千字节用 32 位头。整数条目按其范围选 int16/int32/int64 或压缩形式，文字串 "12" 这样的内容若能被当整数解析也会存成整数。最后一个是 0xFF，不需要长度。整个数组末尾没有单独的元数据。

### 逐条目的总长度怎么算

一个条目的总长 = `prevlen` 的字节数（1 或 5）+ `encoding` 头的字节数（字符串 1、2、5；整数多为 1 的编码字节跟着数据）+ 数据字节数。正向遍历就是循环把当前条目的总长加到指针上；反向遍历则是读当前条目头部里的 `prevlen` 得到前一条的总长，再减去它。因为 `prevlen` 要表达「前一条总长」，只需要 1 字节就能表示 0 到 253，所以它平时只占 1 字节；当前一条总长超过 253 时，字段变成 5 字节（首字节 254 作为标记，后接 4 字节长度）。当某种插入让某条目的总长从 253 以下跨到 254 以上，后面那个条目的 `prevlen` 就要从 1 字节变成 5 字节——它的总长也变了，于是再后面一个条目的 `prevlen` 可能也要变：这就是级联。`zlbytes` 记录了整段总长，用它可以做越界检查；`zltail` 的偏移值也用 `zlbytes` 校验不得超过它。

## 机制是什么



`src/ziplist.c` 顶部的注释描述了布局：整个 ziplist 是一段连续内存，开头是固定的头（总字节数 uint32、尾条目偏移 uint32、条目数 uint16），末尾是一个 `0xFF` 的结束条目，中间是若干条目。

每个条目的格式是 `<prevlen> <encoding> <entry-data>`。`prevlen` 是**前一条目的总长度**：小于 254 时只占 1 字节，等于或大于 254 时占 5 字节（首字节 254，后跟 4 字节小端长度）。`encoding` 说明本条目是字符串还是整数，以及字符串的长度编码方式。

关键设计是：`prevlen` 让**反向遍历每步都是 O(1)**——给定当前条目指针，直接减去 `prevlen` 就得到前一条目的起点；而**正向遍历必须解 `encoding` 才能算出本条目有多长**。两个方向的成本不对称，这正是 `ziplistIndex` 要分别写两套逻辑的原因。

今天 ziplist 已经不是活跃编码：新写入的列表用 listpack（e05），列表 / 哈希 / 有序集合的紧凑编码都已换成 listpack 系。ziplist 剩下的价值是**兼容读取与升级路径**——`src/rdb.c` 载入旧版本 RDB 快照时仍会遇到 ziplist 编码的列表、哈希与有序集合。

本页只讲这套旧编码的定位与遍历语义。listpack 的实现是 e05，列表 / 哈希 / 有序集合的命令语义是 F 组。

### 为什么有 `prevlen`，又为什么被淘汰

连续数组天然只有「向后走」的一种方向：从头开始按条目长度累加。ziplist 在每条前面多记了一份「前一条的总长」，是为了能做到从尾往前的反向遍历（尾部操作如 `RPOPLPUSH` 读尾部时用得上）。代价是每条目多 1 到 5 字节；更麻烦的是写——插入、删除一个条目会改变后面条目的 `prevlen`，于是必须在写入后级联更新它们，甚至触发整表重分配。listpack 替掉了它：listpack 的条目用「本条目自己多长」作为反向定位依据，不再依赖前一条的长度，所以不用级联维护。ziplist 因此退回到只读兼容格式，只在从旧快照载入时被用到，读完即升级。这个起落是「为一种布局特性付出写放大代价」的教科书案例。

### 为什么还有 `ziplistTest`

`ziplistTest` 注册在 `server.c` 的测试命令表里，至今仍可通过 `DEBUG` 类的测试入口触发对 ziplist 的单元自测——反正是编译进二进制的小段代码，对线上路径没有影响。`redis-check-rdb` 这个离线工具同样认识旧类型名 `list-ziplist`、`zset-ziplist`、`hash-ziplist`，能把一个旧 RDB 文件按 ziplist 条目逐个解读打印出来。它们的存在说明「ziplist 作为编码不再被写入」，但「ziplist 的读取代码」仍要长期保留，因为旧快照可能一直留在生产机器的磁盘上。

## 怎么实现的


**头部与边界。** `src/ziplist.c` 的宏把布局写死：`ZIPLIST_BYTES` 取总字节数、`ZIPLIST_TAIL_OFFSET` 取尾条目偏移、`ZIPLIST_LENGTH` 取条目数（uint16）、`ZIPLIST_HEADER_SIZE` 是 `sizeof(uint32_t)*2+sizeof(uint16_t)`、`ZIPLIST_END_SIZE` 是 `sizeof(uint8_t)`、`ZIPLIST_ENTRY_HEAD` 指向第一个条目、`ZIPLIST_ENTRY_TAIL` 用头里的偏移直接指向最后一个条目、`ZIPLIST_ENTRY_END` 指向末尾那个 `0xFF`。

**条目编码。** 字符串长度有三种编码：`|00pppppp|`（1 字节头，长度 ≤ 63）、`|01pppppp|qqqqqqqq|`（2 字节头，长度 ≤ 16383，14 位大端）、`|10000000|qqqqqqqq|rrrrrrrr|ssssssss|`（5 字节头，32 位大端长度）。整数有六种编码：int16（3 字节）、int32（5 字节）、int64（9 字节）、24 位有符号（4 字节）、8 位有符号（2 字节）、`|1111xxxx|` 立即数（1 字节，取值 1 到 13——源码注释说明 0000 与 1111 不可用，所以要减 1）。所有整数一律小端存放，即使编译到大端平台（只有上面那两种字符串长度字段按注释是大端）。

**长度上限。** `ZIPLIST_LENGTH` 是 uint16，宏上方的注释写明「this macro should never overflow the unsigned 16 bit integer... When UINT16_MAX is reached we want the count to stay there to signal that a full scan is needed to get the number of items inside the ziplist」。另一个安全上限是 `ZIPLIST_MAX_SAFETY_SIZE`，定义为 `(1<<30)`，注释写明「Don't let ziplists grow over 1GB in any case, don't wanna risk overflow in zlbytes」。

**`ziplistIndex`。** 注释是「Returns an offset to use for iterating with ziplistNext. When the given index is negative, the list is traversed back to front. When the list doesn't contain an element at the provided index, NULL is returned.」函数体分两支：

- **负下标（从尾往前）。** 先 `index = (-index)-1`，把「倒数第 n 个」翻译成「从尾往前走 n 步」。起点 `p = ZIPLIST_ENTRY_TAIL(zl)`，也就是头里记的尾条目偏移。若 `p[0] != ZIP_END`，用 `ZIP_DECODE_PREVLENSIZE` 解出 `prevlen` 占几字节、用 `ZIP_DECODE_PREVLEN` 解出前一条目的总长度，然后 `while (prevlen > 0 && index--)` 循环：`p -= prevlen` 跳到前一条目，再解出新位置的 `prevlen`。源码注释解释了这里为什么不需要「安全」检查：「when going backwards, we know the header we're parsing is in the range, we just need to assert (below) that the size we take doesn't cause p to go outside the allocation.」
- **非负下标（从头往后）。** 起点 `p = ZIPLIST_ENTRY_HEAD(zl)`，然后 `while (index--)` 循环：`p += zipRawEntryLengthSafe(zl, zlbytes, p)` 前进一条目，若 `p[0] == ZIP_END` 就跳出。源码注释解释了这里为什么必须用「安全」版本：「When we go forward, we need to be careful not to decode an entry header if it's past the ziplist allocation.」`zipRawEntryLengthSafe` 内部先调 `zipEntrySafe` 校验条目头与条目数据不会越出 ziplist 的分配范围，再返回「头部长度 + 数据长度」。

两支汇合后统一判越界：`if (p[0] == ZIP_END || index > 0) return NULL;`——落在末尾、或步数没走够（下标超出元素个数），都返回 NULL。返回前还会 `zipAssertValidEntry(zl, zlbytes, p)` 校验条目本身在分配范围内（这一次的校验额外包含 `prevlen` 指回的前一条目位置）。

**真实 caller。**

- **兼容读取与升级路径的主入口是 `src/rdb.c`。** 旧 RDB 快照里的 `RDB_TYPE_LIST_ZIPLIST` / `RDB_TYPE_HASH_ZIPLIST` / `RDB_TYPE_ZSET_ZIPLIST` 在载入时先过 `ziplistValidateIntegrity`，其回调把每个 ziplist 条目取出来转成新格式：`_ziplistEntryConvertAndValidate` 的注释写明「The ziplist element pointed by 'p' will be converted and stored into listpack.」，用的是 `ziplistGet` + `lpAppend` / `lpAppendInteger`；列表走的是 `_listZiplistEntryConvertAndValidate`，注释写明「...converted and stored into quicklist」，用的是 `ziplistGet` + `quicklistPushTail`；哈希走 `_ziplistPairsEntryConvertAndValidate`，除转 listpack 外还检查字段名是否重复。转换完成后 `src/rdb.c` 会把对象编码改成 `OBJ_ENCODING_QUICKLIST` 或 `OBJ_ENCODING_LISTPACK`——**ziplist 在读路径上被就地升级掉，不会留在内存里**。
- **`ziplistIndex` 自身的 caller 主要在 `src/ziplist.c` 内。** `ziplistDeleteRange` 用它把下标转成指针；`ziplistRandomPair` / `ziplistRandomPairs` / `ziplistRandomPairsUnique` 用它定位随机抽样的起点（这些函数的注释里写明 `total_count` 是预先算好的「length/2 of the ziplist (to avoid calls to ziplistLen)」）。
- **`src/redis-check-rdb.c`** 按 `list-ziplist` / `zset-ziplist` / `hash-ziplist` 这些类型名识别旧快照里的 ziplist 编码。
- **`src/server.c`** 把 `ziplistTest` 注册进测试命令表，所以 ziplist 至今仍有自测入口。

**退化与回退路径。**

- **下标越界返回 NULL 而不是崩溃。** 真实 caller 是 `src/ziplist.c` 的 `ziplistDeleteRange`：`p = ziplistIndex(zl,index); return (p == NULL) ? zl : __ziplistDelete(zl,p,num);`——定位失败就原样返回 ziplist，不做任何删除。
- **正向定位用「安全」长度，越界不解析。** 真实 caller 是 `ziplistIndex` 的正向分支本身：`zipRawEntryLengthSafe(zl, zlbytes, p)` 在解 encoding 之前先确认条目没越出 `zlbytes`。
- **反向定位只做断言。** 真实 caller 是 `ziplistIndex` 的反向分支：`assert(p + prevlensize < zl + zlbytes - ZIPLIST_END_SIZE)` 与 `assert(p >= zl + ZIPLIST_HEADER_SIZE && p < zl + zlbytes - ZIPLIST_END_SIZE)`——注释说这里不需要「安全」检查，因为反向走时已知解析的表头在范围内，只需断言步长不会跑出分配。
- **载入时的最终退路是报损坏。** 真实 caller 是 `src/rdb.c`：`ziplistValidateIntegrity` 失败时 `rdbReportCorruptRDB("List ziplist integrity check failed.")` 并放弃载入该键。

### 两个方向的遍历函数

`ziplistIndex` 决定起点与步进方式：负下标用 `ZIPLIST_ENTRY_TAIL` 取尾条目再减 `prevlen`；非负下标用 `ZIPLIST_ENTRY_HEAD` 取首条目再加安全长度。`ziplistNext(zl, p)` 从给定条目移到下一条目：它解当前条目编码与数据长度得到本条目总长，然后加上去；碰到 `ZIP_END` 返回 NULL。`zipRawEntryLengthSafe` 与不带安全版本的差别是前者先调 `zipEntrySafe` 确认「编码头」与「数据」都不越过 `zlbytes` 的边界，再返回长度。`ziplistValidateIntegrity` 用于 RDB 载入：一遍走完整表，检查边界、条目编码、`prevlen` 与前面的实际长度是否一致（`deep` 参数可以控制是否做深度检查），并统计元素数。`_ziplistEntryConvertAndValidate` 类型的 RDB 载入回调在遍历中把每个条目 `ziplistGet` 出来用 `lpAppend`/`lpAppendInteger` 写入 listpack，列表则用 `quicklistPushTail`。

## 一次操作里数据怎么变



### 反向定位一个元素：指针怎么退回去

设一个 ziplist 有五条元素，`ziplistIndex(zl, -2)` 要倒数第二个。先把负下标换算成步数 `index = (-index)-1 = 1`，`p = ZIPLIST_ENTRY_TAIL(zl)`（头里 `zltail` 给出的尾条目指针）。若 `p[0] != ZIP_END`，用 `ZIP_DECODE_PREVLENSIZE` 读出这个尾条目的 `prevlen` 占几字节、用 `ZIP_DECODE_PREVLEN` 读出前一条目的总长度；`while (prevlen > 0 && index--)`：每轮 `p -= prevlen` 跳到前一条目，再在新位置重新解它的 `prevlen`。第一轮后到达第四条（`index` 变 0），循环结束，指针即指向倒数第二。反向走时不需要安全长度函数——解析的头位置已知在分配内，只需断言步长不越界。若下标是 +2：`p = ZIPLIST_ENTRY_HEAD(zl)`，循环两次 `p += zipRawEntryLengthSafe(zl, zlbytes, p)`，每次都先由 `zipEntrySafe` 确认条目头与数据没越出范围，再返回条目长度；途中碰到 `ZIP_END` 就停。两条支汇合后越界（`p[0]==ZIP_END || index>0`）返回 NULL；最后 `zipAssertValidEntry` 校验条目本身。

### 从快照载入一个旧的哈希 ziplist

旧快照里有类型 `RDB_TYPE_HASH_ZIPLIST` 的一个键：载荷是一段 ziplist，奇数位是字段名、偶数位是字段值。载入时：先调 `ziplistValidateIntegrity` 校验（深校验会检查每个条目的 `prevlen` 是否与前面实际长度一致、条目是否越过结束字节）；通过后 `_ziplistPairsEntryConvertAndValidate` 逐对 `ziplistGet` 取字段与值，用 `lpAppend` 写入新的 listpack，同时检查字段名是否重复；完成后在对象里把 `encoding` 置成 `OBJ_ENCODING_LISTPACK`、`ptr` 指向新分配的 listpack。列表类型则不同：`_listZiplistEntryConvertAndValidate` 每读一个条目就 `quicklistPushTail` 到一个新建的 quicklist 里，完成后把编码改成 `OBJ_ENCODING_QUICKLIST`，于是内部列表节点的数据块是 listpack。整个过程中旧的 ziplist 字节在 rdb 缓冲里被读完就丢弃，内存里不会再出现 `ziplist` 编码的对象。若校验失败，`rdbReportCorruptRDB` 会记录错误并中止载入。

### 一个 ZSET ziplist 的载入转换

旧快照里 `RDB_TYPE_ZSET_ZIPLIST` 的载荷是成员与分值交替的 ziplist。载入回调 `_ziplistEntryConvertAndValidate` 取成员（`ziplistGet`，字符串或整数）与分值（同样取原始字节，再用 `strtod` 之类的解析成 double），写入新的 listpack：成员用 `lpAppend`，分值的文本再用 `lpAppend` 写回；每对之间检查成员是否与之前的重复。转换后对象 `encoding` 变为 `OBJ_ENCODING_LISTPACK`（小有序集合的紧凑形态）。若是较大的有序集合、需要跳表编码，则后续的插入操作会按阈值把它转成 `OBJ_ENCODING_SKIPLIST`（`zset-max-listpack-entries` 或 `zset-max-listpack-value`）。载入过程中旧的 ziplist 从不被当作对象暴露，转换完成前不进入键空间字典（载入在 `rdbLoadStringObject`/`rdbGenericLoadStringObject` 里构造出对象后才 `dbAdd`）。若 ziplist 条目数刚好是奇数（成员没有对应的分值），`_ziplistPairsEntryConvertAndValidate` 判为损坏。

## 边界与常见误解


1. **「ziplist 支持双向 O(1) 遍历」——只有反向是 O(1)。** 正向每步要解当前条目的编码才能知道长度，必须调用 `zipRawEntryLengthSafe`。
2. **「中间插入不会影响已有的 prevlen」——会影响。** 在中间插入或删除后，后面所有条目的 `prevlen` 都可能变化（跨过 254 字节阈值时还会从 1 字节变 5 字节），需要 `__ziplistCascadeUpdate` 级联修正。
3. **「`ZIPLIST_LENGTH` 总是准确的」——到 `UINT16_MAX` 后饱和。** 注释说计数停在那里不溢出，表示需要全扫才能知道元素数。
4. **「ziplist 没有大小限制」——有。** `ZIPLIST_MAX_SAFETY_SIZE` 为 `1<<30`（1GB），防止 `zlbytes` 溢出。
5. **「ziplist 仍然用来存新数据」——不是。** 新写入用 listpack；ziplist 只出现在 RDB 兼容读取与 `ziplistTest` 自测里。
6. **「载入旧的列表值后对象还是 ziplist 编码」——不会。** 转换后对象编码被改成 `OBJ_ENCODING_QUICKLIST` 或 `OBJ_ENCODING_LISTPACK`。
7. **「损坏的旧快照会被跳过继续载入」——不是。** `ziplistValidateIntegrity` 失败会 `rdbReportCorruptRDB` 报损坏，放弃载入该键（乃至整个 RDB 载入失败）。

8. **「ziplist 载入后能继续用 ziplist 操作命令」——不能。** 内存里没有 ziplist 对象：载入回调把数据写进 listpack/quicklist 后立即改掉对象编码，后续命令走新编码的实现。
9. **「`ziplistGet` 只能取字符串」——不是。** 它按条目的编码返回：字符串给指针和长度，整数给出整数值（`vstr` 为 NULL 时用 `vlong`）。转换回调据此选择 `lpAppend` 还是 `lpAppendInteger`。

## 关键取舍


**源码事实：** ziplist 每条目自带前一条目的总长度，因此反向遍历每步 O(1)、正向遍历必须解 encoding 才能算长度。**源码事实：** 字符串长度有 3 种编码、整数有 6 种编码，条目头最短 1 字节。**源码事实：** 条目数用 uint16 计数，满了停在 `UINT16_MAX` 表示需要全扫描。**源码事实：** 整个结构有 1GB 的安全上限。**源码事实：** ziplist 现在只出现在 RDB 兼容读取路径与自测里，读入后即被升级为 listpack / quicklist。

**架构推论：** 用「每条目冗余前一条目长度」换取双向遍历能力，代价是每条目多占 1 到 5 字节，并且插入或删除之后被改动位置之后的所有 `prevlen` 都会失效、需要级联修正——`src/ziplist.c` 里的 `__ziplistCascadeUpdate` 就是干这个的。**架构推论：** 「反向 O(1)、正向需解头」的不对称让 ziplist 更适合尾部操作，这正是它当年的设计取向。**架构推论：** 把 ziplist 留成只读兼容格式、读入即升级为 listpack，是把「新写入走新格式」与「旧数据仍可读」分开，避免为兼容长期付成本；代价是每次读旧快照都要付一次格式转换的 CPU 与临时内存。**架构推论：** 主核若要做多版本数据文件兼容，值得抄的是「读入即升级」这条策略——不要让旧格式长期留在活跃数据里；同时要抄的是「越界返回空指针而不是崩溃」这条边界约定。

### 兼容读取而不是保留旧格式

ziplist 在旧版 RDB 里可能以 `RDB_TYPE_LIST_ZIPLIST`、`RDB_TYPE_HASH_ZIPLIST`、`RDB_TYPE_ZSET_ZIPLIST` 三种类型出现。载入时服务端不把它当作一种可长期使用的编码来决定后续操作，而是校验、逐条目读出、写进新编码的容器、再把对象的编码字段改掉。这样旧数据仍可读，内存里不会有 ziplist 的存在。代价是载入一个大的旧快照时多一次转换的 CPU 与临时内存；好处是主路径（插入、删除、遍历、过期）永远只面对新编码。若旧数据损坏（条目越过边界、`prevlen` 不一致、哈希字段名重复），`rdbReportCorruptRDB` 会报损坏并取消载入——宁可失败也不把结构不一致的数据放进库。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/ziplist.c` | `ziplistIndex` | 把下标转成条目指针：负下标从尾反向走，非负下标从头正向走，越界返回 NULL |

### 符号与文件对应

- `src/ziplist.c`：`ziplistIndex`、`ziplistNext`、`ziplistGet`、`ziplistLen`、`ziplistValidateIntegrity`、`zipRawEntryLengthSafe`、`zipEntrySafe`、`zipAssertValidEntry`、`__ziplistCascadeUpdate`、`__ziplistDelete`、`ziplistDeleteRange`、`ziplistRandomPair(s)(Unique)`、`ziplistTest`；宏 `ZIPLIST_BYTES`、`ZIPLIST_TAIL_OFFSET`、`ZIPLIST_LENGTH`、`ZIPLIST_HEADER_SIZE`、`ZIPLIST_END_SIZE`、`ZIPLIST_MAX_SAFETY_SIZE`。
- `src/ziplist.h`：对外接口声明。
- `src/rdb.c`：`RDB_TYPE_*_ZIPLIST` 的载入分支、`_ziplistEntryConvertAndValidate`、`_listZiplistEntryConvertAndValidate`、`_ziplistPairsEntryConvertAndValidate`；`src/redis-check-rdb.c`：旧类型名识别。

### ziplist 的接口与常量

- `src/ziplist.h` 声明对外函数：`ziplistNew`、`ziplistResize`、`ziplistIndex`、`ziplistNext`、`ziplistPrev`、`ziplistGet`、`ziplistPush`、`ziplistInsert`、`ziplistDelete`、`ziplistDeleteRange`、`ziplistLen`、`ziplistFind`、`ziplistValidateIntegrity`、`ziplistBlobLen` 等。
- `src/ziplist.c` 内的编码宏：`ZIP_STR_06B`/`ZIP_STR_14B`/`ZIP_STR_32B`（三种字符串编码掩码）、`ZIP_INT_16B`/`ZIP_INT_24B`/`ZIP_INT_32B`/`ZIP_INT_64B`/`ZIP_INT_8B`/`ZIP_INT_IMM`（整数编码），以及 `ZIP_BIG_PREVLEN`（254）、`ZIP_END`（0xFF）、`ZIP_DECODE_PREVLEN` 等解码宏。

## 参考



- [Redis 源码：ziplist.c](https://github.com/redis/redis/blob/unstable/src/ziplist.c)
- [Redis 源码：rdb.c](https://github.com/redis/redis/blob/unstable/src/rdb.c)
- [Redis 文档：数据类型（List）](https://redis.io/docs/latest/develop/data-types/lists/)
- [Redis 文档：持久化 RDB](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/)

- [Redis 源码：src/ziplist.c（ziplist 布局与遍历）](https://github.com/redis/redis/blob/unstable/src/ziplist.c)
- [Redis 源码：src/rdb.c（旧 ziplist 类型的载入与转换）](https://github.com/redis/redis/blob/unstable/src/rdb.c)
- [Redis 文档：listpack 与紧凑编码演进说明（list-max-listpack-size 等）](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)

- [Redis 源码：src/ziplist.h（对外接口）](https://github.com/redis/redis/blob/unstable/src/ziplist.h)
- [Redis 源码：src/rdb.c 的 RDB_TYPE_LIST_ZIPLIST 载入分支](https://github.com/redis/redis/blob/unstable/src/rdb.c)
- [Redis 工具：redis-check-rdb 源码](https://github.com/redis/redis/blob/unstable/src/redis-check-rdb.c)

## 与主核 / AI 的关系

ziplist 对主核的直接价值不大——它是 Redis 自己的历史包袱，主核不需要照抄这套编码；真正值得带走的是**「旧格式只读兼容 + 读入即升级」这条策略**：主核若要支持多版本数据文件或多种向量索引格式并存，正确的做法是让旧格式只出现在读取路径上，读进来就转成当前格式，不要让两套格式在活跃数据里长期共存，否则每个读写路径都要做格式判断，复杂度会渗透到每一处。同时值得带走的是**「下标越界返回空指针而不是崩溃」**这条约定——主核的多模态列要支持按序号访问，越界必须是一个可判定的返回值，而不是让读路径踩到未定义行为。不可照搬的是 ziplist 的**「每条目冗余前一条目长度」**：它让插入与删除都需要级联修正 `prevlen`，在主核的并发写模型下这种「一个元素的改动牵连后续一串元素」的结构会直接与行锁粒度冲突，主核更适合用变长记录加目录索引的形态。AI 侧若把模型版本、特征维度的历史产物落盘，保留旧格式只用于回放与迁移、当前形态统一由新格式承担，与 Redis 这条「读入即升级」的路线是一致的。
