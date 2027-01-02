---
project: redis
feature: object-encoding-transition
page_type: feature
schema_version: 2
refs:
  - path: src/object.c
    symbols: [tryObjectEncoding, getDecodedObject, dupStringObject]
---

# 对象编码与转换

<figure class="wiki-viz" data-viz="redis-d02-object-encoding-transition" data-kind="flow-chart" data-title="# 对象编码与转换"></figure>

## 一句话职责


字符串对象有 RAW / EMBSTR / INT 三种内部表示，写入时把对象换到最省的形态，读取时把它换回能直接取字节的形态，这就是 Redis 的编码转换。

`src/object.c` 里字符串对象的编码决策与解码：`tryObjectEncoding`（→`tryObjectEncodingEx(o, 1)`）只处理 RAW/EMBSTR 且 `refcount <= 1` 的字符串——长度 ≤ 20 且 `string2l` 成功则转 INT（RAW 就地释放 sds 改 `ptr`/`encoding`，EMBSTR 重建），否则长度 ≤ `OBJ_ENCODING_EMBSTR_SIZE_LIMIT`（44）则转 EMBSTR（新建、释放旧的），都不行才 `trimStringObjectIfNeeded` 收掉尾部多余空闲；读取方向 `getDecodedObject` 对 RAW/EMBSTR 只 `incrRefCount` 返回原指针、对 INT 用 `ll2string` 建文本对象；`dupStringObject` 按原编码复制出不共享的新对象；就地改值前 `dbUnshareStringValueByLink` 把共享/EMBSTR/INT 换成独占 RAW。

## 先讲个场景

Redis 的字符串值在内存里不一定是一段字符数组：一个 PUT 进来的 "123" 可能被压成整数直接塞在对象头部的指针槽里（INT 编码），一个 20 字节的小串可以与对象头合并成同一块内存（EMBSTR），只有较长的才保持"外壳 + 独立的 sds"（RAW）。这些选择发生在值写入键空间之前：命令把命令行参数里的值对象交给 `tryObjectEncoding`，它在确保"没有任何别的引用还指向这个对象"的前提下，往更省内存的方向转换：能转成整数就转；否则长度不超过 44 就转成 EMBSTR；再不行只把 sds 尾部多余的空闲空间裁掉一点。反方向也有一个函数：`getDecodedObject`——当某处代码需要把这个值当字符数组来用时，INT 编码会被现场解成十进制的文本对象，而 RAW/EMBSTR 原样返回（只是多计一个引用）。另外 `dupStringObject` 提供一份"编码相同、但不共享"的拷贝。

## 数据结构长什么样



### 三种编码在 `robj` 上的样子

三者共用同一个 `robj` 外壳，差别只在 `encoding` 与 `ptr`。INT：`ptr` 本身存整数值（强制转换成指针）；编码字段是 `OBJ_ENCODING_INT`。EMBSTR：`ptr` 指向紧跟在 `robj` 之后同一块分配里的 sds，sds 头固定是 `SDS_TYPE_8`，长度上限 44 字节（`OBJ_ENCODING_EMBSTR_SIZE_LIMIT`，`src/object.c` 常量）。RAW：`ptr` 指向单独一块分配出来的 sds。三者共享同一组与编码相关的 `OBJECT ENCODING` 名称：`int`、`embstr`、`raw`。`sdsEncodedObject(o)` 宏判断编码是不是 RAW/EMBSTR——这两类才真正"是一段字符数组"。

### 用于判断的值与阈值

`len = sdslen(s)`。整数化要求 `len <= 20` 且 `string2l(s, len, &value)` 返回真正能表示为一个 long 的值——注释写明更长的串无法表示成 32/64 位整数。EMBSTR 化的条件是 `len <= 44`。尾部裁剪 `trimStringObjectIfNeeded` 的判据是 `sdsavail(o->ptr) > len/10`。`try_trim` 参数：`tryObjectEncoding` 传 1，表示允许裁剪。用于共享判定的 `o->refcount > 1` 意味着"还有别的地方持有"。把这些量放一起看：转换的每一步都是一个整数字段或长度比较，不做任何复制——只有新建对象的两条分支（EMBSTR 整数化、RAW EMBSTR 化）才分配内存。

### EMBSTR 与 RAW 在分配上的差别

RAW 是两个分配：先 `zmalloc(sizeof(robj))` 得到外壳，`encoding` 置 `OBJ_ENCODING_RAW`，`ptr` 指向 `sdsnewlen(..., len)` 得到的独立 sds。EMBSTR 只分配一次：向分配器要 `sizeof(robj) + sizeof(sdshdr8) + len + 1` 字节，外壳放在最前，紧接着放一个 sds 头与字符内容（内部写的是 `SDS_TYPE_8` 头与结尾的 `\0`），`ptr` 指向外壳之后那段 sds。`createEmbeddedStringObject` 断言长度不超过 `OBJ_ENCODING_EMBSTR_SIZE_LIMIT`（44）。因为两种布局不同，哪些操作能就地做也就不同：RAW 的 sds 独立可换可释放，EMPTY→INT 只需改写 `ptr`；EMBSTR 与外壳同块，不能就地改成 INT，只能换新对象。

### 判断「能否转换」用的字段

`o->type` 必须为 `OBJ_STRING`；`sdsEncodedObject(o)` 为真表示 `encoding` 是 RAW 或 EMBSTR（INT 没有字符数组可读）；`o->refcount == 1` 表示没有别处持有；`sdslen(o->ptr)` 用来比较两个阈值；`string2l(s, len, &value)` 判断字符数组是否就是某个长整数；`sdsavail(o->ptr)` 用于裁剪判断（`> len/10`）。整数化后的对象里，值直接存在 `o->ptr` 这个指针大小的槽里，没有额外的 sds。`tryObjectEncodingEx` 还有一个 `try_trim` 参数区分「允许裁剪」与否的调用方。

### 一个值进入命令参数时的初始形态

命令行解析阶段，协议层把参数解析成 `robj`：如果参数是一段纯 ASCII 文本，通常会先得到一个 RAW 编码的字符串对象（`createObject(OBJ_STRING, sdsnewlen(...))` 内部分配）；若参数是超短的串，可能一开始就是 EMBSTR。所以进入 `setCommand` 时，`c->argv[2]` 的编码未必是 RAW——`tryObjectEncoding` 的 `if (o->encoding == OBJ_ENCODING_EMBSTR) return o` 与整数分支里的编码判断都依赖这一点。要理解「转换前是什么形态」，就得记得参数对象是协议层造出来的，命令层只负责在写库前把它换成更省的形式。`parseScanCursorOrReply` 之类只看文本读参数的函数则不存在转换。

## 机制是什么


`src/object.h` 里编码号是按位宽从窄到宽排的一组常量：`OBJ_ENCODING_RAW` 0、`OBJ_ENCODING_INT` 1、`OBJ_ENCODING_HT` 2、`OBJ_ENCODING_INTSET` 6、`OBJ_ENCODING_SKIPLIST` 7、`OBJ_ENCODING_EMBSTR` 8、`OBJ_ENCODING_QUICKLIST` 9、`OBJ_ENCODING_LISTPACK` 11。字符串这一类实际只用到前三种：

- **RAW**：外壳 `robj` 加一块独立的 sds 堆内存。
- **EMBSTR**：外壳与 sds 合并成**同一次分配**，sds 固定为 SDS_TYPE_8，长度有上限。
- **INT**：整个值就是一个整数，直接放在 `robj` 的 `ptr` 槽里（指针当整数用），不额外占堆内存。

编码转换有两个相反的方向：**写入方向**是「往省内存的方向换」（`tryObjectEncoding`），**读取方向**是「往好用的方向换」（`getDecodedObject`）。两者都只处理字符串；其他类型（list / set / hash / zset）也有各自的紧凑编码，但那是各类型命令自己管的，不在这条路径上。

本页只讲 `src/object.c` 里这一层的编码决策与解码。各类型的增删语义在 F 组，底层结构（sds、listpack、intset 等）的实现在 E 组。

### 为什么编码切换要在写库之前做

`tryObjectEncoding` 的调用点集中在字符串命令（`setCommand`、`msetGenericCommand`、`appendCommand` 等）里，位置在把命令行参数交给 `setKey` 之前。原因在 `tryObjectEncodingEx` 开头的 `if (o->refcount > 1) return o;`：一旦对象被键空间持有，它就不再是独占的——可能是共享整数、可能被 WATCH 的键信息引用、可能被慢日志快照引用。转换往往要就地改 `encoding`/`ptr` 或换新对象，必须确认没有别人也指着它。命令参数在刚刚解析出来时，绝大多数是独占的，这是转换成本最低、最不会踩共享的时机；转换失败（共享、长度超限）就带着原编码进库，语义不变只是省不了内存。两个方向被刻意分开：编码只在写入时单向往省内存的方向做，读取时 `getDecodedObject` 另走一条"产出可用形式"的路，而不是把库里的对象改回去。

## 怎么实现的



**写入方向：`tryObjectEncoding`。** 它本身只是 `tryObjectEncodingEx(o, 1)` 的薄包装，真正干活的是后者，顺序是：

1. 断言类型必须是 `OBJ_STRING`（`serverAssertWithInfo(NULL,o,o->type == OBJ_STRING)`）。注释写明「the only type we encode in this function. Other types use encoded memory efficient representations but are handled by the commands implementing the type」。
2. `if (!sdsEncodedObject(o)) return o;` —— 只有 RAW 或 EMBSTR 值得转换（`sdsEncodedObject` 是 `src/server.h` 里的宏，判编码为 RAW 或 EMBSTR）；已经是 INT 的对象原样返回。
3. `if (o->refcount > 1) return o;` —— 注释给出原因：共享对象「can be shared everywhere in the "object space" of Redis and may end in places where they are not handled. We handle them only as values in the keyspace.」
4. **整数化**：`len = sdslen(s)`，`if (len <= 20 && string2l(s,len,&value))`。注释解释「a string larger than 20 chars is not representable as a 32 nor 64 bit integer」。
   - 原编码是 RAW：`sdsfree(o->ptr)` 释放那块独立 sds，把 `o->encoding` 改成 `OBJ_ENCODING_INT`，`o->ptr = (void*) value`，返回**同一个**对象。
   - 原编码是 EMBSTR：不能就地改（EMBSTR 的 sds 与外壳同块内存），于是 `decrRefCount(o)` 释放原对象，返回 `createStringObjectFromLongLongForValue(value)` 新建的 INT 对象。
5. **EMBSTR 化**：`if (len <= OBJ_ENCODING_EMBSTR_SIZE_LIMIT)`（`src/object.c` 里定义为 44）且当前不是 EMBSTR，就 `createEmbeddedStringObject(s, sdslen(s))` 建新对象、`decrRefCount(o)` 释放旧对象、返回新对象。注释写明理由：「the object and the SDS string are allocated in the same chunk of memory to save space and cache misses」。
6. **都换不了时**：`if (try_trim) trimStringObjectIfNeeded(o, 0);` 然后返回原对象。`trimStringObjectIfNeeded` 的注释是「Optimize the SDS string inside the string object to require little space, in case there is more than 10% of free space at the end of the SDS」，判定条件为 `sdsavail(o->ptr) > len/10`。

**读取方向：`getDecodedObject`。** 注释写明「Get a decoded version of an encoded object (returned as a new object). If the object is already raw-encoded just increment the ref count.」

- `if (sdsEncodedObject(o)) { incrRefCount(o); return o; }` —— RAW/EMBSTR 不复制，加个引用计数就把原指针返回。
- `if (o->type == OBJ_STRING && o->encoding == OBJ_ENCODING_INT)` —— 用 `char buf[32]` 与 `ll2string(buf,32,(long)o->ptr)` 把整数转成十进制文本，再 `createStringObject(buf,strlen(buf))` 生成一个 RAW 对象返回。
- 其余编码 `serverPanic("Unknown encoding type")`。

**复制：`dupStringObject`。** 注释写明它「Duplicate a string object, with the guarantee that the returned object has the same encoding as the original one」，并且「duplicating a small integer object (or a string object that contains a representation of a small integer) will always result in a fresh object that is unshared (refcount == 1)」。

- RAW → `createRawStringObject(o->ptr,sdslen(o->ptr))`；EMBSTR → `createEmbeddedStringObject(o->ptr,sdslen(o->ptr))`；INT → `createObject(OBJ_STRING, NULL)` 后把 `encoding` 置成 INT、`ptr` 从原对象复制；其它编码 `serverPanic("Wrong encoding.")`。

**真实 caller。** `tryObjectEncoding` 的 caller 全在 `src/t_string.c`：`setCommand`、`setnxCommand`、`setexCommand`、`psetexCommand`、`getsetCommand`、`msetGenericCommand`（MSET / MSETNX 共用）、`msetexCommand`、`appendCommand`。共同模式是「先把命令行参数里的值对象换到最省的编码，再交给 `setKey` 写进库」。`getDecodedObject` 的 caller 横跨读写两侧：`src/t_string.c` 的 `setGenericCommand`（`OBJ_SET_IFEQ` 条件比较分支）与 `lcsCommand`、`src/db.c` 的 `dbUnshareStringValueByLink`、`src/bitops.c`、`src/pubsub.c`、`src/rdb.c` 等。`dupStringObject` 的 caller 是 `src/db.c` 的对象复制分支、`src/lazyfree.c`、`src/module.c`、`src/slowlog.c`。

**退化与回退路径。** 转换不是必然发生的，每条不转换的分支都得点名真实 caller：

- **共享对象不转换。** 真实 caller 是 `src/t_string.c` 的 `setCommand`——它对 `c->argv[2]` 调 `tryObjectEncoding`，若该对象被多处共享（`o->refcount > 1`）则原样返回，代价是这次写入拿不到 INT 或 EMBSTR 的内存收益。
- **已是 INT 编码的不再转换。** 真实 caller 同为 `setCommand`：`tryObjectEncoding` 的 `!sdsEncodedObject(o)` 判断让 INT 对象直接返回。
- **长度超阈值的只做裁剪。** 真实 caller 同为 `setCommand`：`len <= 20` 与 `len <= 44` 两条阈值任一不满足，就只剩 `trimStringObjectIfNeeded` 收掉 SDS 尾部 10% 以上的空闲空间。
- **就地改写前必须先解除共享。** 真实 caller 是 `src/db.c` 的 `dbUnshareStringValueByLink`——它判断 `o->refcount != 1 || o->encoding != OBJ_ENCODING_RAW` 时，用 `getDecodedObject` 取出解码形态，再用 `createRawStringObject` 复制成一份独占的 RAW 对象替换回库，最后 `decrRefCount(decoded)` 释放解码副本。

### 就地转换与新建再返回

RAW→INT 是唯一真正的就地转换：既然 RAW 的 sds 是单独分配的，把它释放之后只需把 `encoding` 改成 INT、把 `ptr` 槽写成整数值，对象地址不变、地址里其它字段（如 lru）也不动。EMBSTR→INT 就不能这样——EMBSTR 的 sds 与 `robj` 在同一块分配里，改成 INT 会把那块内存变成"没有 sds"的状态，而那个对象仍可能被别处引用；所以先 `decrRefCount(o)` 再 `createStringObjectFromLongLongForValue(value)` 建新的。RAW→EMBSTR 同理是新建 `createEmbeddedStringObject(s, sdslen(s))` 后 `decrRefCount(o)`。这几个分支里调用方必须改用函数返回值，不能继续用旧指针。`getDecodedObject` 的分支只有两条：`sdsEncodedObject` 加引用计数后返回自身；字符串且 INT 则 `ll2string` 到栈上 32 字节缓冲再 `createStringObject`。`dupStringObject` 按原编码分别调用 `createRawStringObject`、`createEmbeddedStringObject` 或 `createObject(OBJ_STRING, NULL)` 后填 `encoding`/`ptr`，未知编码 panic。

### 两个方向的函数如何互相配合

`getDecodedObject` 的注释明确说返回值是「a decoded version of an encoded object (returned as a new object). If the object is already raw-encoded just increment the ref count」——所以调用方拿到的引用要么是原对象的增量计数，要么是新建对象，两种情形都以 `decrRefCount` 收尾。它只认识字符串的三种编码：`sdsEncodedObject` 原样加计数返回；字符串加 `OBJ_ENCODING_INT` 走 `ll2string(buf, 32, (long)o->ptr)` 加 `createStringObject`；其他编码 `serverPanic("Unknown encoding type")`。`tryObjectEncoding` 是相反的路径：先确认独占，再按「能否变整数 → 能否变 EMBSTR → 只裁剪」的次序尝试，各分支返回的对象可能不是原来的那个。`dupStringObject` 是第三种需求：复制时必须保持编码，于是它按 RAW/EMBSTR/INT 各自重建，且结果永远是新分配的、不共享的对象。就地改值的 `dbUnshareStringValueByLink` 则把这三者串起来：先用 `getDecodedObject` 取得可用的文本/字符、再 `createRawStringObject` 造一份独占 RAW、替换库里的值，最后释放解码副本。

## 一次操作里数据怎么变



### 一次 SET 里 RAW 字符串变成 INT 对象

设客户端执行 `SET k 10086`：命令行参数 `c->argv[2]` 是一个 RAW 编码的字符串对象 "10086"（即使它正好等于某个共享整数，命令参数在解析时可能已经是整数对象，此处以 RAW 为例）。`setCommand` 在写库前调 `tryObjectEncoding(c->argv[2])`：类型是字符串、是 sds 编码、`refcount == 1`；`len = 5 <= 20` 且 `string2l` 成功得到 `value = 10086`；编码是 RAW 于是 `sdsfree(o->ptr)` 释放那块短的 sds，`o->encoding = OBJ_ENCODING_INT`，`o->ptr = (void*)10086`，返回同一个对象。之后 `setKey` 把这个对象装进库。当客户端 `GET k` 时，回复代码调 `getDecodedObject(o)`：它不是 sds 编码而是 INT，于是 `ll2string(buf, 32, 10086)` 得到 "10086"，`createStringObject(buf, 5)` 新建一个 RAW 字符串对象返回；写完回复后调用方 `decrRefCount` 这个临时对象。若后来 `APPEND k 7` 要改库里的值：`dbUnshareStringValueByLink` 发现它是 INT 编码（不是 RAW），于是先 `getDecodedObject` 得到文本 "10086"，复制成独占的 RAW，替换回库，释放解码副本——此后的值是 RAW 编码，再 append 就在 RAW 的 sds 上就地追加。

### 一次 SETEX 的转换与过期时的编码变化

`SETEX k 10 12.5` 的值 "12.5" 不是整数：`tryObjectEncoding` 发现 `string2l` 失败，`len=4 <= 44`，于是 RAW 值被换成新建的 EMBSTR（旧的 RAW 对象 `decrRefCount` 释放）。写完库后对象占用是：**一个 EMBSTR 的 robj 持有字符串**。过一会儿键被读走：`GET` 调 `getDecodedObject` 得到原对象（`incrRefCount`），回复字节直接拷贝 sds，用完 `decrRefCount`。如果随后 `INCRBY` 之类的整数命令把它当作数字改，命令会先将值解析成整数，改写后的新值是整数编码（`createStringObjectFromLongLongForValue`）并替换进库——这次编码是 INT；过期时间由 `expireIfNeeded` 检查，与编码无关。可见值的编码可以随着命令在 RAW/EMBSTR/INT 之间变化，而类型始终是字符串；同一个键被 `OBJECT ENCODING k` 查询时，报告的正是当时值的编码。

### 一次 INCR 把一个 INT 对象变回字符再变整数

`INCR k` 时键的值若是字符串编码的 "41"（RAW），命令把它解析成整数 42，然后调用 `createStringObjectFromLongLongForValue(42)` 得到新的整数编码对象写回键（旧对象引用计数减一释放）。此后 `OBJECT ENCODING k` 报告 `int`。若之后的 `GET k` 只是读，`getDecodedObject` 现场 `ll2string` 成 "42" 并新建一个对象；用完释放。若之后 `SETRANGE k 0 99` 要改第一个字节，就地改写路径发现当前值 `encoding != RAW`，便 `getDecodedObject` 得到文本、`createRawStringObject` 造独占 RAW、替换回库、释放临时对象；最后执行修改使值变成 "99"（RAW）。整数编码只存在于「值仍是纯整数」的时刻；任何按字节位置改写的命令都会把它退回字符形态。

## 边界与常见误解


1. **「SET 存入 "123" 之后一定是 int 编码」——不一定。** 若参数对象被多处持有（`refcount > 1`，例如共享对象），`tryObjectEncoding` 直接返回不转换；只有独占的对象才会被转换。
2. **「已经是 INT 的对象还会再转换一次」——不会。** `if (!sdsEncodedObject(o)) return o;` 让非 RAW/EMBSTR 直接返回。
3. **「超过 44 字节的字符串会被压缩」——不会。** 只剩 `trimStringObjectIfNeeded`：当尾部空闲 `sdsavail > len/10` 时把 sds 裁到更小；这是对 sds 空间的小优化，不是编码切换。
4. **「`getDecodedObject` 一定返回新对象」——不是。** RAW/EMBSTR 只是 `incrRefCount(o)` 后返回同一个指针；只有 INT 才新建一个字符串对象。
5. **「转换总是返回同一个对象」——不一定。** RAW→INT 就地改、返回原对象；EMBSTR→INT、RAW→EMBSTR 会新建对象并释放旧的，调用方必须使用返回值。
6. **「`dupStringObject` 复制的对象共享原对象的计数」——不。** 注释写明复制出来的对象 `refcount == 1`、不共享；即使原对象是共享的小整数也如此。
7. **「编码转换是永久的、不可逆的」——不是。** INT 只会在需要就地改值时被 `dbUnshareStringValueByLink` 转回 RAW（复制一份独占 RAW），`tryObjectEncoding` 里没有 INT→RAW 的分支。

8. **「`tryObjectEncoding` 会把所有能装的数变成共享整数」——不会。** 对可转整数的值它调用 `createStringObjectFromLongLongForValue(value)`，能否返回共享对象取决于那条函数内部的共享判定，而多处共享的参数对象本身在 `refcount > 1` 时就被拒绝转换。
9. **「解码出来的 INT 对象可以直接留在库里」——不要这样做。** `getDecodedObject` 返回的是供调用方临时使用的新对象；要留下文本属性就必须把原值的编码改成 RAW（或通过 `setKey` 写回一个新值），否则 INT 对象的 `ptr` 里仍是整数。
10. **「如果对象已经在字典里，SET 也能把它转成 INT」——转换发生在入字典之前，不在字典里的查找路径上。** 对库内已有的对象，只能通过就地改写前 `dbUnshareStringValueByLink` 走向 RAW 的方向，或写回一个新对象。

## 关键取舍


**源码事实：** `tryObjectEncoding` 只处理字符串类型，其他类型的紧凑编码由各类型命令自己负责。**源码事实：** 两条阈值写死在源码里——20 个字符（能否塞进整数）与 44 字节（能否塞进 jemalloc 的 64 字节 arena）。**源码事实：** 共享对象被明确排除在转换之外。**源码事实：** `getDecodedObject` 对 RAW/EMBSTR 不复制，只加引用计数；对 INT 则新建一个 RAW 对象。**源码事实：** `tryObjectEncoding` 里没有把 INT 变回 RAW/EMBSTR 的分支，INT 变回 RAW 形态只发生在写就地的路径上（`src/db.c` 的 `dbUnshareStringValueByLink`）。

**架构推论：** 编码选择放在「解析完命令行参数、还没写库」的那一刻，而不是「写进库的那一刻」，是因为此刻参数对象还没有被数据库以外的东西持有，转换代价最低、也最不容易踩到共享。**架构推论：** 用「解码返回新对象 + 原对象加计数」而不是「就地解码」，把不可变表示与可变表示彻底分开，读路径永远不会写脏共享对象；代价是解码 INT 对象每次都要分配一次内存。**架构推论：** INT 编码让「12345」这类值完全不占堆内存，是 Redis 内存优化的主力之一，代价是所有需要按字节处理字符串的命令都必须先解码一次。**架构推论：** 共享对象禁止转换，是为了让「不可变即可无锁并发读」这条安全性质不被破坏；主核是多写者引擎，若要复用同一套编码转换思路，必须显式区分「独占可变」与「共享不可变」两种所有权状态，主核的转换通常只能在获得写所有权之后做。

### 阈值为什么是 20 与 44

`len <= 20` 是「能否装进 64 位整数」的保守上界：64 位有符号数最长是 20 个字符（负号加 19 位）。`len <= 44` 来自分配器：`robj` 结构 16 字节，sds 头对 44 字节的字符串需要 3 字节头（`SDS_TYPE_8`）加 1 字节结束符，16+3+44+1 = 64——正好放进 jemalloc 的 64 字节全小类，所以 EMBSTR 能"一次分配"就拿到整个对象。阈值写死在源码的 `#define OBJ_ENCODING_EMBSTR_SIZE_LIMIT 44` 与字面量 20 里，不随平台变化。

### 解码 INT 要分配一次

`getDecodedObject` 对 INT 编码每次都要 `ll2string` + `createStringObject` 分配一个新对象，写回复后还要 `decrRefCount`。为什么不让 INT 对象也能"按字符读"？因为它的 `ptr` 槽里根本没有字符数组，要读就得现场生成——要么为零分配的临时栈缓冲（只在某些函数里用），要么像这里一样分配一个能被通用代码持有、计数、最终释放的对象。用一次分配换掉「字符串值的所有消费方都要知道整数编码怎么读」的复杂性。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/object.c` | `tryObjectEncoding` | 写入方向的编码选择：INT 化、EMBSTR 化，都不成时裁剪 SDS 尾部 |
| `src/object.c` | `getDecodedObject` | 读取方向的解码：RAW/EMBSTR 加计数返回，INT 转成新的 RAW 对象 |
| `src/object.c` | `dupStringObject` | 按原编码复制字符串对象，保证副本不被共享且引用计数为 1 |

### 符号与文件对应

- `src/object.c`：`tryObjectEncoding`（1024）、`tryObjectEncodingEx`（964）、`getDecodedObject`（1047）、`dupStringObject`、`trimStringObjectIfNeeded`、`createEmbeddedStringObject`（228）、`createRawStringObject`（156）、`createObject`（112）、`createStringObjectFromLongLongForValue`、`OBJ_ENCODING_EMBSTR_SIZE_LIMIT`（348）。
- `src/server.h`：`sdsEncodedObject` 宏。
- `src/db.c`：`dbUnshareStringValueByLink`、`dbSetValue`（就地交换分支里对 TTL 的处理）。
- `src/t_string.c`：`setCommand`、`setGenericCommand`、`appendCommand`、`msetGenericCommand`；`src/bitops.c`、`src/lcs.c` 等 `getDecodedObject` 的调用点。

### 相关的命令与可观测入口

- `OBJECT ENCODING key` 调用 `objectCommand` 读取 `o->encoding` 并按名字表输出 `raw`/`embstr`/`int` 等。
- `APPEND` 与 `SETRANGE` 对库中已有字符串值做修改：命令先 `lookupKeyWrite` 取到对象、必要时 `dbUnshareStringValueByLink` 拿到独占 RAW，再改 sds 并更新（并调用 `signalModifiedKey`、`notifyKeyspaceEvent` 等常见的键修改回调）。
- `SET` 的可选参数（`EX/PX/EXAT/PXAT/KEEPTTL`、`XX/NX/GET`）在 `src/t_string.c` 的 `setGenericCommand` 中解析后决定是否走 `setKey` 或 `dbSetValue`；编码转换总是发生在写值之前。

## 参考



- [Redis 源码：object.c](https://github.com/redis/redis/blob/unstable/src/object.c)
- [Redis 源码：object.h](https://github.com/redis/redis/blob/unstable/src/object.h)
- [Redis 文档：内存优化](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/)
- [Redis 文档：SET 命令](https://redis.io/docs/latest/commands/set/)

- [Redis 源码：src/object.c 的 tryObjectEncodingEx / getDecodedObject / dupStringObject](https://github.com/redis/redis/blob/unstable/src/object.c)
- [Redis 文档：内存优化（`embstr` 与 `raw` 编码说明）](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/)
- [Redis 命令文档：OBJECT ENCODING](https://redis.io/docs/latest/commands/object-encoding/)

- [Redis 命令文档：OBJECT ENCODING](https://redis.io/docs/latest/commands/object-encoding/)
- [Redis 源码：src/t_string.c（SET 家族与 APPEND）](https://github.com/redis/redis/blob/unstable/src/t_string.c)
- [Redis 文档：优化 Redis 内存占用](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/)

## 与主核 / AI 的关系

Redis 这套「同一份值有多种物理表示、按读写方向各自转换」的设计，对主核最有参考价值的是**表示与逻辑解耦**这一点：主核的列式行存里，同一个逻辑字段可以有字典编码、RLE、位图、量化向量等形态，读路径与写路径各自决定用哪种。但主核不能照搬「写时换到最省形态」这条时机选择——主核是多写者引擎，行可能在写线程与后台压缩线程之间流转，编码切换必须由持有写锁的一方发起，并保证切换过程中读者看到的是一致形态；Redis 之所以敢在参数解析阶段就地换编码，前提是那会儿对象还没被共享。另一处差别在解码策略：Redis 的 `getDecodedObject` 每次解码都可能分配内存，主核的解码若发生在扫描热路径上会放大分配压力，通常需要缓存解码结果或提供不解码的算子。AI 侧若用 Redis 存 embedding 或特征向量，用 JSON 字符串塞进去会直接触发「长度超阈值、不转换、只裁剪」这条退化路径，既拿不到 INT 编码也拿不到 EMBSTR，内存占用会比预期高得多。
