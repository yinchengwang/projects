---
project: redis
feature: intset-encoding
page_type: feature
schema_version: 2
refs:
  - path: src/intset.c
    symbols: [intsetAdd, intsetSearch]
  - path: src/t_set.c
    symbols: [setTypeMaybeConvert]
---

# 整数集合编码

<figure class="wiki-viz" data-viz="redis-d04-intset-encoding" data-kind="flow-chart" data-title="# 整数集合编码"></figure>

## 一句话职责

整数集合把一组整数按升序塞进一段定长数组，用「按元素宽度分级」的紧凑表示省内存；元素超出当前宽度就整表升级，元素数量超阈值就整表换编码。

## 先讲个场景

一个只装整数的集合，Redis 不必为每个成员都分配一个字符串对象——`SADD s 1 2 3` 把它存成一块**按数值升序排列的定宽整数数组**：结构体头部只有两个 32 位字段（一个说明数组里每个元素占几字节，一个记录元素个数），数据区紧跟其后是一串首尾相接、占同样宽度的整数，每个元素 2 字节、4 字节或 8 字节，取决于集合里最大和最小值的范围。因为是有序的，查找可以二分，插入时先用二分找到位置、再把后面的元素整体后移一格。当新来的整数比当前数组「装得下」的范围更大（比如原本只有 16 位宽、现在来一个 100000）时，整块表要**升级**到更宽的表示：把 `encoding` 改成新的宽度，扩大数据区，然后把所有元素从后往前逐个搬到新位置，最后把新值放在头部（负数）或尾部（正数）——因为它一定比原有所有值都大或都小。这个升级只会发生三次（16→32→64），之后不再回退。

## 数据结构长什么样



### 头部与数据区

`intset`：`encoding`（`INTSET_ENC_INT16`=2、`INTSET_ENC_INT32`=4、`INTSET_ENC_INT64`=8）、`length`（元素个数）、`int8_t contents[]`（变长数组，实际按 `encoding` 换算成 int16_t/int32_t/int64_t 来读写）。头部共 8 字节；总分配大小 `intsetAllocSize` 为 `sizeof(intset) + length*encoding`。两个头部字段都以大端/小端相关的方式存储，读写时经过 `intrev32ifbe` 转换；每元素的读 `_intsetGetEncoded`（按给定编码用 `memcpy` 取出并 `memrev*ifbe`）、写 `_intsetSet` 也做字节序处理。重分配 `intsetResize(is, len)` 用 `zrealloc` 调整大小，并在长度与宽度相乘时断言不溢出。

### 集合编码与集合对象的关系

`intset` 只是 `SET` 类型的一种内部编码 `OBJ_ENCODING_INTSET`；集合对象 `robj` 的 `encoding` 字段取值为它时，`ptr` 指向这个 `intset`。集合还有 LISTPACK、LISTPACK_EX、HT 编码；`t_set.c` 的 `setTypeOps` 表按编码提供插入、删除、查找等操作的实现。成员级过期存在 `LISTPACK_EX`，纯整数集合则是 `INTSET`。`intsetMaxEntries()` 取 `server.set_max_intset_entries`（默认 512），并把上限钳到 `1<<30` 个元素。

### 一个 16 位三元素 intset 在内存里的样子

按 `intset.h` 的定义，头部是 `encoding` 与 `length` 两个 32 位字段，接着是 `contents[]`。若集合为 `{1, 2, 3}`：`encoding` 为 `INTSET_ENC_INT16`（值为 2），`length` 为 3，后面跟着六个字节：1 的 16 位、2 的 16 位、3 的 16 位。大端机器上每个整数会经过字节交换（`memrev16ifbe`）存放，读回时再换。总分配是 `sizeof(intset) + 3*2 = 14` 字节。若集合里后来出现 40000（超出 16 位正范围但不超过 32 位），整表升级为 `INTSET_ENC_INT32`：总分配变成 `8 + 4*4 = 24` 字节，每个元素占四个字节，三个旧元素后靠成 32 位整数，40000 放在末尾。若再出现 -2000000000（超出 int32，属 int64 范围），整表升为 64 位。三种编码下元素数量上限与宽度共同决定数组大小，代码用 `intsetAllocSize` 计算。

### 集合对象层面谁持有 intset

`robj`（集合类型、`OBJ_ENCODING_INTSET` 编码）的 `ptr` 指向这个 `intset`；成员级过期不适用于 intset（它只由 sds 或整数数组表示，无成员时间戳）；集合的其他编码如 `LISTPACK`、`LISTPACK_EX`、`HT` 各有自己的 `ptr` 结构。`t_set.c` 里 `setTypeGetOps(encoding)` 按编码选操作表，例如 `setTypeAdd`/`setTypeRemove`/`setTypeIsMember` 都调它对应实现；INTSET 的实现就转到这里的 `intsetAdd` 等函数。`maybeConvertIntset` 使用 `intsetLen(subject->ptr) > intsetMaxEntries()`；`intsetMaxEntries` 取 `server.set_max_intset_entries` 并钳到 `1<<30` 上限。

### 字节序与两个头字段的读写约定

头部的 `encoding` 与 `length` 在文件中以大端/小端相关的形式存放，代码里所有访问都写成 `intrev32ifbe(is->encoding)` 与 `intrev32ifbe(is->length)`：《intset.h》的约定是小端机器上恒等、大端机器上做字节交换。元素读取 `_intsetGetEncoded` 对 int16/int32/int64 分别用 `memcpy` 取到局部变量再 `memrev*ifbe` 转成本地整数，写入 `_intsetSet` 先把本地整数写进数组再 `memrev*ifbe`。这样 intset 的内存表示（以及 RDB 里它作为字符串保存的原样字节）不依赖主机字节序。`encoding` 字段里存的是宽度字节数（2、4、8），不是档位编号。

## 机制是什么



`src/intset.h` 里 `intset` 是个极简结构：`uint32_t encoding`、`uint32_t length`、`int8_t contents[]`——8 字节头，后面接一串定长整数。

`src/intset.c` 里宽度分三级，源码注释写明「Note that these encodings are ordered, so: INTSET_ENC_INT16 < INTSET_ENC_INT32 < INTSET_ENC_INT64」，三档定义分别是 `sizeof(int16_t)`、`sizeof(int32_t)`、`sizeof(int64_t)`，即 2、4、8 字节。整张表**只有一种宽度，所有元素共用**。

元素按数值**升序**存放，于是查找可以二分、插入位置可以由查找结果直接给出。

宽度选哪一级由元素的取值范围决定：`_intsetValueEncoding` 判「超出 int32 范围 → INT64；超出 int16 范围 → INT32；否则 INT16」。新表由 `intsetNew` 建立，初始宽度是 INT16。

整数集合是 Redis 的**集合类型（SET）的一种内部编码**（`OBJ_ENCODING_INTSET`），不是独立的逻辑类型。它的价值在于：全是整数的集合可以只存数字，不必为每个成员付一份 sds 的开销。

本页只讲整数集合内部的插入、查找与宽度升级，以及集合类型在整数集合与通用编码之间切换的判据。哈希表编码的集合语义在 F 组，字符串编码的一般性选择规则在 d02。

### 为什么用 intset

集合全是整数时，每个成员若存成一个 sds 对象，至少要对象外壳加 sds 头再加几个字节数字——固定开销远大于数据本身。intset 把它压成一块连续数组：全体元素共享一个宽度字段，每个元素只占真正需要的字节数（16 位值时仅 2 字节）。有序排列让 `SISMEMBER` 能用二分做 O(log n) 查找，也让 `SRANDMEMBER` 之类的操作能直接按下标取值（`intsetRandom`）。代价是插入需要移动元素，且扩容或升级宽度时要重新分配整块内存并搬迁。当元素变多（超过 `set-max-intset-entries`）时集合被转成哈希表，查找降为 O(1) 平均但每元素开销回升。

### 编码是两个字段，不是对象外壳

intset 没有用 `robj` 的 `encoding` 字段来存宽度——那是集合对象的外壳字段（`OBJ_ENCODING_INTSET`）。intset 自己的 `encoding` 字段存的是元素宽度（2/4/8 字节），与集合类型无关。混看这两个同名概念容易得出「intset 的 encoding 就是 OBJ_ENCODING_SKIPLIST」之类的错误结论。intset 是纯数组；它不持有任何 robj 指针，也不做成员过期。另需说明：在 RDB 格式里，intset 编码的集合会被序列化成一个字符串（把这块内存原样写出），载入时按长度与编码字段重建。

## 怎么实现的


**宽度判定 `_intsetValueEncoding`。** 三档：值落在 int32 之外 → `INTSET_ENC_INT64`；落在 int16 之外 → `INTSET_ENC_INT32`；否则 `INTSET_ENC_INT16`。因为编码有序（16 < 32 < 64），「比当前编码宽」就等价于「装不下」。

**查找 `intsetSearch`。** 注释写明「Search for the position of "value". Return 1 when the value was found and sets "pos" to the position of the value within the intset. Return 0 when the value is not present in the intset and sets "pos" to the position where "value" can be inserted.」流程是：

1. 长度为 0 时直接 `*pos = 0` 返回 0。
2. 否则先做两次边界判断（利用升序）：值大于最大值 → `*pos = length` 返回 0；值小于最小值 → `*pos = 0` 返回 0。注释写明这是「the case where we know we cannot find the value, but do know the insert position」。
3. 然后标准二分：`mid = ((unsigned int)min + (unsigned int)max) >> 1`，按 `value > cur` / `value < cur` 收缩区间。
4. 命中则 `*pos = mid` 返回 1；未命中则 `*pos = min`（应插入位置）返回 0。

**插入 `intsetAdd`。** 注释写明「Insert an integer in the intset」。顺序是：

1. 先算 `valenc = _intsetValueEncoding(value)`，并把 `*success` 预置为 1。
2. **宽度升级分支**：`if (valenc > intrev32ifbe(is->encoding))` 调 `intsetUpgradeAndAdd`。源码注释解释了为什么这时不必先查重：「If we need to upgrade, we know that this value should be either appended (if > 0) or prepended (if < 0), because it lies outside the range of existing values.」并补一句「This always succeeds, so we don't need to curry *success.」
3. **同宽分支**：先 `intsetSearch(is,value,&pos)`；命中说明已存在，把 `*success` 置 0 并原样返回；未命中则 `intsetResize(is, length+1)` 扩容、`intsetMoveTail(is,pos,pos+1)` 把 pos 之后的元素整体后移一格。
4. 最后 `_intsetSet(is,pos,value)` 写入、`is->length` 加一。

**宽度升级 `intsetUpgradeAndAdd`。** 注释是「Upgrades the intset to a larger encoding and inserts the given integer.」步骤：

1. 取旧编码 `curenc`、新编码 `newenc`、旧长度，并按值的正负算 `prepend = value < 0 ? 1 : 0`。
2. **先把 `is->encoding` 换成新编码，再 `intsetResize(is, length+1)`**——顺序不能反，搬迁期间读写必须用同一套宽度。
3. 搬迁**从后往前**：`while(length--) _intsetSet(is, length+prepend, _intsetGetEncoded(is, length, curenc));`。源码注释写明「Upgrade back-to-front so we don't overwrite values.」
4. 新值落位：`prepend` 为真写在下标 0，否则写在扩容后的末位。

**集合层的切换判据 `setTypeMaybeConvert`。** `src/t_set.c` 里它的注释是「Check if the existing set should be converted to another encoding based off the size hint.」判据只有两条：

- 集合当前是 `OBJ_ENCODING_LISTPACK` 或 `OBJ_ENCODING_LISTPACK_EX`，且 `size_hint > server.set_max_listpack_entries` → 转 `OBJ_ENCODING_HT`。
- 集合当前是 `OBJ_ENCODING_INTSET`，且 `size_hint > server.set_max_intset_entries` → 转 `OBJ_ENCODING_HT`。

两条都走 `setTypeConvertAndExpand(set, OBJ_ENCODING_HT, size_hint, 1)`。两个阈值都是运行时可配置项：`src/config.c` 里 `set-max-intset-entries` 默认 512、`set-max-listpack-entries` 默认 128。

**真实 caller。** `setTypeMaybeConvert` 的 caller 是 `src/t_set.c` 的 `saddCommand`——且只在键已存在时调用（新建集合走 `setTypeCreate`，由工厂方法按 `size_hint` 直接选初始编码），传进去的 `size_hint` 是 `c->argc - 2`，即这次 SADD 携带的成员个数。

**另外三条与整数集合相关的退化路径。**

- **插入后越界转哈希表。** `src/t_set.c` 的 `setTypeAddAuxInline` 在插入成功后判 `if (added && set->encoding == OBJ_ENCODING_INTSET) maybeConvertIntset(set);`，注释写明「Post-insert overflow check: an intset that grew past the configured limit converts to a hash table.」`maybeConvertIntset` 判 `intsetLen(subject->ptr) > intsetMaxEntries()` 就调 `setTypeConvert(subject, OBJ_ENCODING_HT)`；`intsetMaxEntries` 取 `server.set_max_intset_entries`，并额外钳到 `1<<30`，注释写「limit to 1G entries due to intset internals」。
- **装不进整数的成员直接换编码。** `src/t_set.c` 的 `isRawAdd` 在字符串形式无法转成整数时返回 -1，并把目标编码写进 `target_enc`（由 `isResolveEncodingForAdd` 决定是 LISTPACK 还是 HT）；`setTypeAddAuxInline` 收到 -1 后调 `setTypeConvertAndExpand(set, target_enc, ops->size(set) + 1, 1)`，转换后重试。
- **整数集合不能由通用转换接口产生。** `src/t_set.c` 的 `setTypeConvertAndExpand` 只接受 `OBJ_ENCODING_HT` / `OBJ_ENCODING_LISTPACK` / `OBJ_ENCODING_LISTPACK_EX`，其它目标 `serverPanic("Unsupported set conversion")`；`setTypeOpsIntset` 表项里的 `.convertFrom` 注释写明「intentionally left NULL: setTypeConvertAndExpand() never targets intset (see maybeConvertToIntset())」。真正把集合转成整数集合的是 `maybeConvertToIntset`，它的前置条件是「已知所有成员都是整数」——`src/t_set.c` 的集合运算落盘路径上就有 `if (only_integers && !setTypeHasExpireSupport(dstset)) maybeConvertToIntset(dstset);` 这样一处调用。

**初值的选定。** `src/t_set.c` 的 `setTypeCreate` 是工厂方法：值能表示为整数且 `size_hint <= server.set_max_intset_entries` 时返回整数集合；否则 `size_hint <= server.set_max_listpack_entries` 时返回 listpack；再否则返回哈希表（并按 `size_hint` 预扩容）。

**持久化路径上的升级。** `src/rdb.c` 载入 `RDB_TYPE_SET_INTSET` 时，若 `intsetLen(o->ptr) > server.set_max_intset_entries` 就 `setTypeConvert(o, OBJ_ENCODING_HT)`——旧快照里的整数集合在载入时同样可能被就地换成哈希表。

### 升级的搬迁为什么不覆盖

升级把每个元素的宽度变宽，`length` 位置需要放到更高的下标。倒序处理 `for length-1 .. 0`：第 i 个元素从 `i` 搬到 `i+prepend`（`prepend` 为 1 时新值会占第 0 位，于是旧元素都往后挪一位；为 0 时位置不变）。当 `prepend=0` 时每个旧元素其实留在原位；当 `prepend=1` 时 i 搬到 i+1。倒序意味着先搬的（最高下标）写到更靠后的位置，那里还没有被后面的搬移写入，不会覆盖尚未读出的数据；正序则会把还没搬的元素盖掉。`_intsetSet` 按新编码、`_intsetGetEncoded` 按旧编码处理字节序。移动 `intsetMoveTail` 的实现是把 `(length - from)` 个元素从 `from` 搬到 `to`，用按编码换算成字节数、地址为 `(intN_t*)contents+from` 的方式一次 `memmove`（允许重叠区域）。

## 一次操作里数据怎么变




### 一次把 intset 从 16 位升级到 32 位的插入

设 `s` 是一个 INT16 的 intset，已含 3 个元素（长度 3）。`SADD s 70000`：`setTypeAdd` → `setTypeAddAux` → 编码为 INTSET 时调 `intsetAdd(is, 70000, &success)`。先算 `valenc = _intsetValueEncoding(70000)`：它大于 `INT16_MAX`（32767）而小于 `INT32_MAX`，得到 `INTSET_ENC_INT32`；这比当前 `is->encoding`（`INTSET_ENC_INT16`）宽，于是走 `intsetUpgradeAndAdd(is, 70000)`。`curenc = INT16`，`newenc = INT32`，`length = 3`，`prepend = value < 0 ? 1 : 0` 为 0。先把 `is->encoding` 设为 `INTSET_ENC_INT32`，再 `is = intsetResize(is, 4)`：分配大小从 8+3×2=14 变为 8+4×4=24 字节（地址可能变）。接着倒序搬迁：`length` 依次为 2、1、0，把位置上旧 16 位整数用 `_intsetGetEncoded(is, length, curenc)` 读出，再 `_intsetSet(is, length+0, v)` 按 32 位写到同一位置——因为新宽度更大，往后的位置写不会覆盖还没搬的元素。最后 `prepend==0` 所以把 70000 写到 `is->length`（第 3 位）并把 `length` 加一。返回的 `is` 指针被集合层装回集合对象——若 `zrealloc` 搬了家，旧指针就失效了。

### 三次插入分别落在三个分支

**追加到尾部（同宽、值在范围外端）。** intset 为 INT16 含 {1, 2, 3}，插入 5：`valenc == INT16` 不超过当前编码，走同宽分支；`intsetSearch` 先看 `5 > _intsetGet(is, max)=3` 成立，直接 `*pos = length=3` 返回 0；`intsetResize(is, 4)` 扩到 8 + 8 = 16 字节；`pos < length` 不成立，不移动；`_intsetSet(is, 3, 5)`，`length` 变为 4。**插在中间。** 插 0 到这个 {1, 2, 3, 5}：二分返回 `pos = 0`，`pos < length` 成立，`intsetMoveTail(is, 0, 1)` 把全部四个元素整体后移一格，然后 `_intsetSet(is, 0, 0)`，结果 {0, 1, 2, 3, 5}。**升级并插在头部。** 插 -40000 到 INT16 的 {0,1,2,3,5}：`_intsetValueEncoding(-40000)` 为 INT32，大于当前编码，进 `intsetUpgradeAndAdd`：`prepend = 1`，先设 `encoding = INT32` 再 `intsetResize(is, 6)`；倒序搬迁时第 i 个旧元素写到 i+1（按旧 16 位读、新 32 位写）；最后 `_intsetSet(is, 0, -40000)`，`length` 变为 6。每次 `intsetResize` 都可能让指针改变，集合对象里的 `ptr` 必须被换成本次 `intsetAdd` 的返回值。

### 一次删除与一次查找的变化

删掉 -40000（从上面的 {−40000, 0, 1, 2, 3, 5}）：`intsetRemove(is, -40000, &success)` 先算它的宽度是 INT32，不超过当前编码（32 位），调 `intsetSearch` 二分找到 `pos = 0`，把 `success` 置 1；因为 `pos < len-1`，`intsetMoveTail(is, 1, 0)` 把后面五个元素整体左移一格盖掉第 0 位；再 `intsetResize(is, len-1)` 缩到 5 个元素的空间并 `is->length = len-1`。注意编码仍是 INT32——每个元素继续占 4 字节，不会因为最小的元素走了就缩回 INT16。随后 `SISMEMBER s 3`：`intsetFind` 先算 `_intsetValueEncoding(3)` 为 INT16，不超过当前编码，再二分查找，命中返回 1。当这个集合通过 `SADD` 增长到元素数超过 `set-max-intset-entries`（默认 512）时，集合层调 `setTypeConvert(set, OBJ_ENCODING_HT)` 把它转为哈希表编码，此后 `ptr` 变成一个字典——intset 不再存在。

### 查找宽度不够的值会直接说没有

对上面那个已经降回 5 个元素但宽度仍为 INT32 的 intset，执行 `SISMEMBER s 5000000000`：`intsetFind` 先算 `_intsetValueEncoding(5000000000)` 得到 INT64，它大于当前编码 INT32，于是直接返回 0——一个 64 位范围的数不可能存在于 32 位宽的表里，不必二分查找。这条捷径说明「宽度」本身也是值域信息的一部分。

## 边界与常见误解



1. **「intset 里的元素可以是不同宽度」——不能。** 整张表只有一种编码宽度，所有元素共用；宽度由所有元素（尤其最大绝对值）的范围决定。
2. **「升级插入也会先查重」——不会。** 越界值必定比现有任何元素都大或都小，所以一定追加在尾部或头前，不会重复；`success` 直接预置为 1。
3. **「升级时先扩容再改编码」——顺序不能反。** `intsetUpgradeAndAdd` 先 `is->encoding = newenc` 再 `intsetResize`——搬迁必须按新宽度计算位置而按旧宽度读值。
4. **「插入是按升序放进去，但不需要移动其他元素」——需要移动。** 插入不是简单追加；同宽分支 `intsetMoveTail(is, pos, pos+1)` 把 pos 之后的元素整体后移一格（`memmove`）。
5. **「删掉元素后 intset 会缩回更窄的宽度」——不会。** `intsetRemove` 只把后面的元素左移并 `intsetResize` 到更小的长度，编码宽度不变。
6. **「intset 自己去判断该不该变成哈希表」——不会。** 转换由集合层 `maybeConvertIntset`（插入后 `intsetLen > intsetMaxEntries()`）与 `setTypeMaybeConvert`（`size_hint > server.set_max_intset_entries`）决定，走 `setTypeConvert` 转成 `OBJ_ENCODING_HT`。
7. **「`set-max-intset-entries` 配多大都生效」——上限被钳到 `1<<30`。** 注释写明「limit to 1G entries due to intset internals」。

10. **「查找一个超宽的值会先二分再判定」——不会。** `intsetFind` 先算值的宽度，大于当前编码就直接返回 0。

11. **「intset 可以存浮点数」——不能。** intset 只装整数；浮点成员无法解析为整数，集合会改用 listpack 或哈希表编码。

## 关键取舍



**源码事实：** 整数集合所有元素共用一种宽度，宽度有 2 / 4 / 8 三档且编码有序。**源码事实：** 元素按升序存放，查找是二分。**源码事实：** 升级时先换编码再扩内存，且从后往前搬迁。**源码事实：** 宽度只升不降。**源码事实：** 转换阈值 `set-max-intset-entries` 默认 512、`set-max-listpack-entries` 默认 128，都是运行时可配置项。**源码事实：** 整数集合只能由 `maybeConvertToIntset` 产生，通用转换接口明确拒绝把它当目标。

**架构推论：** 单一宽度换来的是「按下标直接寻址」与「O(log n) 二分」，代价是只要有一个大整数，整张表就得按最宽的元素付钱——100 个小整数加 1 个 64 位值，内存比全用 16 位宽翻了一倍还多；这正是 Redis 给整数集合设条目数上限、并在超限时整体换编码的原因。**架构推论：** 宽度只升不降，省掉了「降宽要重新排序或搬迁」的复杂度，代价是短暂插入一个大整数会让整表长期停在宽状态。**架构推论：** 「先扩容、再从后往前搬迁」把升级的搬迁压成一次自尾向头的顺序遍历，代价是升级不是原地完成的，中间需要一份新内存。**架构推论：** 把「装不下」（宽度）与「太多元素」（条数）拆成两个正交判据，比单一阈值更贴近真实内存画像——16 位整数哪怕几百个也很便宜，而 64 位整数哪怕几十个也不划算。**架构推论：** 把「反向转换」单独留一个入口（`maybeConvertToIntset`）而不是塞进通用转换接口，是因为「所有成员都是整数」这个前提只有调用方自己知道；主核若做多表示的列，「可否降级」的判定权必须交给掌握语义的那一层。

### 只升不降

宽度升级后删除所有大整数，intset 不会缩回更窄的宽度——一个 64 位表即使只剩小整数也按每元素 8 字节存。避免降级的理由是降级需要再检查全部元素、重新搬迁，且「发生宽度升级」通常意味着这个集合以后还会出现大值；只升不降让升级逻辑单向且简单，代价是重新变小的集合会多占内存。同样，删除只是后段左移和 `zrealloc` 变小，编码字段保持原样。

### 阈值决定何时放弃紧凑编码

`set-max-intset-entries` 默认 512：超过这个元素数就转成哈希表。intset 的插入与升级是 O(n) 移动，元素多时直线变慢；换成哈希表后单次操作变平均 O(1)。这个阈值可以在运行时配置，并额外钳到十亿上限（`1<<30`）——注释说这是 intset 内部（长度字段与字节计算）的安全约束。所以「纯整数集合」不一定在任何规模下都保持 intset 编码。

### 小集合的空间与速度对比

对几十个整数的集合，intset 每个成员只占 2 到 8 字节，而哈希表编码的集合每个成员至少要一个 `dictEntry`（两个指针加一个键指针/值）外加 sds 对象；所以哈希表在 512 个元素以内都比 intset 占用更大，但插入时不移动元素、查找不依赖有序。一旦元素数超过阈值转成哈希表后，集合的这些操作都会走 `t_set.c` 中按编码取出的另一套函数实现。这个取舍线与 listpack/listpack_ex 对非整数集合的阈值线（默认 128）是两条并行的路径。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/intset.c` | `intsetAdd` | 往整数集合插入元素：宽度不够就升级，同宽就二分定位后插入 |
| `src/intset.c` | `intsetSearch` | 在升序整数集合里二分查找，并同时给出应插入的位置 |
| `src/t_set.c` | `setTypeMaybeConvert` | 依据 size_hint 与配置阈值，判断集合是否要从紧凑编码换成哈希表 |

### 符号与文件对应

- `src/intset.h`：`intset`、`INTSET_ENC_INT16/32/64`（`sizeof(int16_t)` 等）。
- `src/intset.c`：`_intsetValueEncoding`（46）、`_intsetGetEncoded`（56）、`_intsetGet`（77）、`_intsetSet`（82）、`intsetNew`（98）、`intsetAllocSize`（105）、`intsetResize`（112）、`intsetSearch`（123）、`intsetUpgradeAndAdd`（165）、`intsetMoveTail`（190）、`intsetAdd`（212）、`intsetRemove`（242）、`intsetFind`（262）、`intsetRandom`（268）、`intsetMax`/`intsetMin`、`intsetGet`、`intsetLen`、`intsetBlobLen`、`intsetValidateIntegrity`。
- `src/t_set.c`：`setTypeMaybeConvert`、`maybeConvertIntset`、`setTypeConvertAndExpand`、`setTypeConvert`、`setTypeAddAuxInline`；`src/config.c`：`set-max-intset-entries`、`set-max-listpack-entries` 的默认值。

### 与集合转换有关的函数

`setTypeConvert`（集合转成指定编码并迁移元素）与 `setTypeConvertAndExpand`（带 `size_hint` 的版本，在转换时按需扩容）都在 `src/t_set.c`；它们把 INTSET 里的每个整数插入新编码的容器。`intsetValidateIntegrity`（`src/intset.c`）校验一段字节是否是合法的 intset（编码合法、长度、升序、无重复），被 RDB 载入与调试用的完整性检查调用。

## 参考



- [Redis 源码：intset.c](https://github.com/redis/redis/blob/unstable/src/intset.c)
- [Redis 源码：t_set.c](https://github.com/redis/redis/blob/unstable/src/t_set.c)
- [Redis 文档：SET 命令](https://redis.io/docs/latest/commands/set/)
- [Redis 文档：内存优化](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/)

- [Redis 源码：src/intset.c（整数集合的二分、升级与移动）](https://github.com/redis/redis/blob/unstable/src/intset.c)
- [Redis 源码：src/intset.h（intset 结构与编码常量）](https://github.com/redis/redis/blob/unstable/src/intset.h)
- [Redis 配置参考：set-max-intset-entries](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)

- [Redis 源码：src/t_set.c 的 setTypeMaybeConvert 与 maybeConvertIntset](https://github.com/redis/redis/blob/unstable/src/t_set.c)
- [Redis 配置参考：set-max-intset-entries 说明](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)
- [Redis 命令文档：OBJECT ENCODING（集合的 intset/listpack/hashtable）](https://redis.io/docs/latest/commands/object-encoding/)

## 与主核 / AI 的关系

整数集合这套「按取值范围选宽度、装不下就整表升级」的做法，对主核的直接参考价值在**向量与量化列**：一个 float32 向量列里若混进几个 float64 或高精度向量，同样会出现「一个元素拖垮整列」的问题，主核可以用同一套判据——按列统计最大宽度，超阈值就整列升级或改存 blob。另一处可借鉴的是**「装不下」与「太多元素」分成两个判据**：主核的稀疏向量列同样要分别回答「精度够不够」和「条目太多不多」两个问题，用一个阈值同时管会误伤。不可照搬的是**宽度只升不降**这条：主核的列是后台线程批量重写的，压缩线程完全可以在重写时顺手降宽，把「不降级」这条省事规则换成「重写时重新评估」。AI 侧若用 Redis 存用户画像里的 ID 集合或标签集合，整数集合能让纯数字标签省下每成员一份 sds 的开销，但一旦掺入非数字成员就会触发 `isRawAdd` 那条「装不下就整表换编码」的路径，内存占用会从「几个字节一个成员」跳到哈希表量级，这个跳变必须在容量规划时提前算进去。
