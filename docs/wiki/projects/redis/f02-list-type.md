---
project: redis
feature: list-type
page_type: feature
schema_version: 2
refs:
  - path: src/t_list.c
    symbols: [listTypePush, listTypePop, pushGenericCommand, listTypeTryConversion]
---

# 列表类型

<figure class="wiki-viz" data-viz="redis-f02-list-type" data-kind="flow-chart" data-title="# 列表类型"></figure>

## 一句话职责


`src/t_list.c` 给列表类型提供「从两端推入、从两端弹出」的命令语义，并在列表变大或变小时决定紧凑编码（listpack）要不要升级为通用编码（quicklist）。

列表命令的语义层在 `src/t_list.c`：listpack 与 quicklist 两种编码被 `listTypePush`/`listTypePop`/`listTypeLength`/`listTypeTryConversion` 等适配函数遮住；`pushGenericCommand` 先 `listTypeTryConversionAppend` 按本次待插入元素一次性预判升级再逐个 `listTypePush`；`popGenericCommand` 用 `listTypePop` 或区间 `addListRangeReply`+`listTypeDelRange`，`listElementsRemoved` 统一处理通知、直方图、删空键与降级尝试；`listTypeTryConversionRaw` 让 listpack 超限升 quicklist、单节点 quicklist 在收缩期降到半阈值以下才降回，用滞回避免编码频繁翻转。

## 先讲个场景


一个列表键最初只是一个小 listpack：几个元素塞在一块紧凑内存里，`LPUSH k a` 直接 `lpPrepend`。当元素越加越多（或某个元素很大），`list-max-listpack-size` 的门槛被越过，对象在真正写入之前就被升级成 quicklist——多个 listpack 节点串成的双向链表。之后删除元素，列表变短了；只有当 quicklist 退化到只剩一个 packed 节点、并且大小和元素数都降到阈值（收缩期还要再折半）以下时，才会降回 listpack。这对升降的阈值不对称，就是「滞回」：防止在阈值附近因为一次 push/pop 反复转换编码。命令层看到的一切都是「列表」：`LPUSH`/`RPUSH`/`LPOP`/`RPOP`/`LRANGE`/`LINDEX`/`LSET`/`LINSERT`/`LREM`/`LTRIM`/`LPOS`/`LMOVE`/`LMPOP`——实现上每个命令都先 `lookupKeyWriteWithLink`（或 `lookupKeyReadOrReply`），按 `o->encoding` 分派到 `lp*` 或 `quicklist*` 函数。两种编码的差异只出现在这一层适配函数里。

一个列表键最初只是一个小 listpack：几个元素塞在一块紧凑内存里，`LPUSH k a` 直接 `lpPrepend`。当元素越加越多（或某个元素很大），`list-max-listpack-size` 的门槛被越过，对象在真正写入之前就被升级成 quicklist——多个 listpack 节点串成的双向链表。之后删除元素，列表变短了；只有当 quicklist 退化到只剩一个 packed 节点、并且大小和元素数都降到阈值（收缩期还要再折半）以下时，才会降回 listpack。这对升降的阈值不对称，就是「滞回」：防止在阈值附近因为一次 push/pop 反复转换编码。命令层看到的一切都是「列表」：`LPUSH`/`RPUSH`/`LPOP`/`RPOP`/`LRANGE`/`LINDEX`/`LSET`/`LINSERT`/`LREM`/`LTRIM`/`LPOS`/`LMOVE`/`LMPOP`——实现上每个命令都先 `lookupKeyWriteWithLink`（或 `lookupKeyReadOrReply` 或 `lookupKeyWriteOrReply`），按 `o->encoding` 分派到 `lp*` 或 `quicklist*` 函数。两种编码的差异只出现在这一层适配函数里。所有写命令在修改前都会把待加入元素的字节数与个数先交给 `listTypeTryConversionAppend`，移出元素后则调用 `listTypeTryConversion(o, LIST_CONV_SHRINKING, ...)`，由此决定了编码在什么时候翻转。

## 数据结构长什么样




### 适配层的函数族

`t_list.c` 对每个操作都提供两个编码的分派：`listTypePush(subject, value, where)`（quicklist 走 `quicklistPush`，listpack 走 `lpPrepend`/`lpAppend`，整型值分别走 `ll2string` 与 `lp*Integer`）、`robj *listTypePop(subject, where)`（quicklist 走 `quicklistPopCustom`，listpack 走 `lpFirst`/`lpLast`+`lpGet`+`lpDelete`）、`unsigned long listTypeLength(subject)`（`quicklistCount` 或 `lpLength`）、`size_t listTypeAllocSize(o)`（`quicklistAllocSize` 或 `lpBytes`）、`listTypeInitIterator(&li, subject, index, direction)` / `int listTypeNext(&li, &entry)` / `listTypeGetValue` / `listTypeEqual` / `listTypeDelete` / `listTypeInsert` / `listTypeReplaceAtIndex` / `listTypeDelRange` / `listTypeTryConversion` / `listTypeTryConversionAppend` / `listTypeDup`。`LIST_HEAD` 为 0、`LIST_TAIL` 为 1，既表示命令的操作端也用来表达迭代方向：`listTypeInitIterator` 里「`LIST_HEAD` 表示从尾开始向头走」（`AL_START_TAIL`），`LIST_TAIL` 表示从头向尾走（`AL_START_HEAD`）。`listTypeIterator` 里保存 `subject`、`encoding`（转换后会被断言检测到）、`direction`、以及 quicklist 迭代器 `quicklistIter` 或 listpack 的当前指针 `lpi`。`listTypeEntry` 保存对当前元素的引用 `lpe` 或 `quicklistEntry` 与 `li` 指针。这个适配层就是「命令层看不到编码差异」的全部真相。

### 适配层的函数族与两个枚举

`t_list.c` 对每个操作都提供两种编码的分派：`listTypePush(subject, value, where)`（quicklist 走 `quicklistPush`，listpack 走 `lpPrepend`/`lpAppend`，整型值分别走 `ll2string` 与 `lp*Integer`）、`robj *listTypePop(subject, where)`（quicklist 走 `quicklistPopCustom`，listpack 走 `lpFirst`/`lpLast`+`lpGet`+`lpDelete`）、`unsigned long listTypeLength(subject)`（`quicklistCount` 或 `lpLength`）、`size_t listTypeAllocSize(o)`（`quicklistAllocSize` 或 `lpBytes`）、`listTypeInitIterator(&li, subject, index, direction)` / `int listTypeNext(&li, &entry)` / `listTypeGetValue` / `listTypeEqual` / `listTypeDelete` / `listTypeInsert` / `listTypeReplaceAtIndex` / `listTypeDelRange` / `listTypeTryConversion` / `listTypeTryConversionAppend` / `listTypeTryConversionRaw` / `listTypeDup`。`list_conv_type` 是 `server.h` 里的枚举，取值 `LIST_CONV_AUTO`、`LIST_CONV_GROWING`、`LIST_CONV_SHRINKING`（3700 行附近）；`LIST_HEAD` 为 0、`LIST_TAIL` 为 1，既表示命令的操作端也用来表达迭代方向：`listTypeInitIterator` 里「`LIST_HEAD` 表示从尾开始向头走」（映射到 `AL_START_TAIL`），`LIST_TAIL` 表示从头向尾走（映射到 `AL_START_HEAD`）。`listTypeIterator` 里保存 `subject`、`encoding`（转换后会被 `serverAssert(li->subject->encoding == li->encoding)` 检测到）、`direction`、以及 quicklist 迭代器 `quicklistIter iter` 或 listpack 的当前指针 `lpi`；`listTypeEntry` 保存 `li` 与 `lpe`（listpack）或 `quicklistEntry`。这套 `listType*` 函数族就是「命令层看不到编码差异」的全部真相：`pushGenericCommand`、`popGenericCommand`、`lindexCommand`、`lrangeCommand`、`lposCommand`、`lremCommand` 这些命令处理器里没有任何 `lp*` 或 `quicklist*` 的直接调用，全部经由适配层。

### 对象里编码标记的三种取值

列表对象 `robj` 的 `encoding` 字段只可能是 `OBJ_ENCODING_LISTPACK` 或 `OBJ_ENCODING_QUICKLIST`（旧版本还有 ziplist 与 linkedlist，现在不再有）。`OBJ_ENCODING_LISTPACK` 时 `o->ptr` 直接指向一块 listpack 内存（6 字节头 + 条目 + `0xFF`）；`OBJ_ENCODING_QUICKLIST` 时 `o->ptr` 指向 `quicklist` 结构（`head`/`tail`/`len`/`count`/`alloc_size`/`fill`/`compress`）。编码的选择在「新建对象」与「转换」两处决定：新建走 `createListListpackObject()`（设 encoding = LISTPACK、`o->ptr = lpNew(0)`，初始为空 listpack）；从 listpack 升级走 `listTypeTryConvertListpack`（换 `o->ptr` 为 quicklist、改 encoding）；降级走 `listTypeTryConvertQuicklist`（把唯一节点的 listpack 摘出来、释放 quicklist 壳、改 encoding）。从 RDB 或复制加载时由 `rdbLoadObject` 按存储的编码重建对象；`listTypeDup` 给 COPY 复制出**同编码**的对象（listpack 用 `lpDup`，quicklist 用 `quicklistDup`）。任何 `listType*` 适配函数遇到第三种编码都会 `serverPanic("Unknown list encoding")`——编码取值是封闭的两种，断言之外的分支只是防御。

### quicklistIter 与 listTypeIterator 的分工

`listTypeIterator` 有 `robj *subject`、`int encoding`、`long index`、`unsigned char direction`、`union { quicklistIter iter; unsigned char *lpi; }` 这一族字段。初始化 `listTypeInitIterator(li, subject, index, direction)` 把 subject 与 encoding 记下、按方向把 `AL_START_TAIL`/`AL_START_HEAD` 或 `lpSeek` 定位到 index。`listTypeNext(li, entry)` 先检查编码未变，然后：quicklist 调 `quicklistNext(&li->iter, &entry->entry)`；listpack 把 `li->lpi` 给 `entry->lpe`，并立即把它推进到下一个（`lpNext` 或 `lpPrev`），返回值表示是否有当前条目——可见 listpack 的迭代器「总是指向下一个要返回的条目」，删除时必须按方向重新定位（`listTypeDelete` 里删完若 direction 为 LIST_HEAD 且 `p` 为 NULL，则把 `lpi` 设回 `lpLast`）。`listTypeGetValue(entry, &vlen, &lval)` 对 quicklist 调 `quicklistGetValueAtIterator`（字符串返回指针 / 整数返回 NULL 并填 lval），对 listpack 调 `lpGet`。`listTypeSetIteratorDirection` 切换方向时同样要修正在 `lpi` 上要前进到 `lpNext` 还是 `lpPrev`。`listTypeEqual` 把相等比较交给 `quicklistCompare` 或 `lpCompare`，并传入 `cached_longval`/`cached_valid` 避免每个元素重复解析整数。

## 机制是什么




列表在 Redis 里有两种内部表示：**listpack**（整个列表塞在一个紧凑数组里）与 **quicklist**（多个 listpack 节点串成双向链表，节点可压缩）。命令层看不到这个区别——`LPUSH`/`RPUSH`/`LPOP`/`RPOP` 对用户是同一套语义，差别被 `listTypePush`、`listTypePop` 这层适配掉了。

命令层真正需要操心的是**何时切换编码**。Redis 的做法是把它做成一个显式的、带上下文的判断，而不是在每次插入后检查长度。`listTypeTryConversion` 接受一个 `list_conv_type`：`LIST_CONV_AUTO`（刚建好列表，让函数自己选）、`LIST_CONV_GROWING`（即将加入元素，只考虑从 listpack 升到 quicklist）、`LIST_CONV_SHRINKING`（刚删掉元素，考虑从 quicklist 降回 listpack）。`server.h` 里 `list_conv_type` 枚举就这三个值。

底层 quicklist 自身的节点拆分合并属于 E 组（e06 页），本组内部不重复；阻塞客户端的解除也不在本页（见 I 组）。

### 为什么要有滞回

如果把编码转换写成「每次写入后检查是否超过阈值」，那么在阈值附近交替做 push 与 pop 会让对象在 listpack 与 quicklist 之间来回转换：每次转换都要重建容器（分配 quicklist、挂节点、释放 listpack，或反向拆掉 quicklist），代价远大于省下的内存。Redis 的做法是只在一个方向用原阈值、在收缩方向用折半后的严格阈值：升到 quicklist 只要超过 `list-max-listpack-size`，降回 listpack 却要求大小与元素数都低于该阈值的一半。这样只有真正大幅缩水才会降级，阈值附近的小幅波动不触发转换。另一个取舍是**预估而不是事后检查**：`listTypeTryConversionAppend` 在真正插入之前，用本次要放入的所有元素的字节数与元素个数算一次 `quicklistNodeExceedsLimit(server.list_max_listpack_size, lpBytes(o->ptr) + add_bytes, lpLength(o->ptr) + add_length)`，一旦判断要升级就直接转换，随后逐个元素 `listTypePush` 一定进 quicklist，不会出现「先塞进 listpack 撑爆、再回头拆分」的尴尬。

### 为什么要有滞回

如果把编码转换写成「每次写入后检查是否超过阈值」，那么在阈值附近交替做 push 与 pop 会让对象在 listpack 与 quicklist 之间来回转换：每次转换都要重建容器（分配 quicklist、挂节点、释放 listpack，或反向拆掉 quicklist），代价远大于省下的内存。Redis 的做法是只在一个方向用原阈值、在收缩方向用折半后的严格阈值：升到 quicklist 只要超过 `list-max-listpack-size`，降回 listpack 却要求大小与元素数都低于该阈值的一半。这样只有真正大幅缩水才会降级，阈值附近的小幅波动不触发转换。另一个取舍是**预估而不是事后检查**：`listTypeTryConversionAppend` 在真正插入之前，用本次要放入的所有元素的字节数与元素个数算一次 `quicklistNodeExceedsLimit(server.list_max_listpack_size, lpBytes(o->ptr) + add_bytes, lpLength(o->ptr) + add_length)`，一旦判断要升级就直接转换，随后逐个 `listTypePush` 一定进 quicklist，不会出现「先塞进 listpack 撑爆、再回头拆分」的尴尬。但这条判据不完美：整型编码的元素长度没有计入 `add_bytes`（只计个数），所以纯整型元素组成的列表在元素个数模式（正数 fill）下才会被正确触发，在字节模式下只能靠 `SIZE_SAFETY_LIMIT` 的保护线兜底。转换判据里 `quicklistNodeExceedsLimit` 的语义（字节上限模式直接比 `new_sz > sz_limit`；元素数模式先查 `SIZE_SAFETY_LIMIT` 再比 `new_count`）来自 quicklist 层（e06 页），这里只是复用它的定义。

### 转换时谁持有回调

`beforeConvertCB fn` 与 `void *data` 两个参数贯穿 `listTypeTryConvertListpack` 与 `listTypeTryConvertQuicklist`，在两个函数里都被放在真正改动 `o->ptr` 与 `o->encoding` 之前调用（`if (fn) fn(data)`）。t_list.c 里自身的调用都传 NULL，但该接口在别处被使用（如模块、内存统计）——回调的意义是「转换之前先做点事」：例如记录旧编码下的尺寸用于记账，或者在转换前把引用从旧编码解开。`listTypeTryConversion` 是不带 argv 的普通包装（给「删完之后」用），`listTypeTryConversionAppend` 是带 argv 的 `LIST_CONV_GROWING` 包装（给「写之前」用）。与之对照的是 `listTypeNext` 里的断言 `serverAssert(li->subject->encoding == li->encoding)`——迭代器在构造时记下了编码，迭代中编码若被转换，断言立刻失败。这就是为什么依赖转换的写操作（`LINSERT` 在找 pivot 之前、`LREM`/`LPOS` 这类迭代之前）必须先完成可能的转换，不能再迭代中触发。

## 怎么实现的


**推入：`pushGenericCommand`。** 四个变体 LPUSH/RPUSH/LPUSHX/RPUSHX 共用它，`where` 区分头尾、`xx` 区分「仅当键存在」。

1. `lookupKeyWriteWithLink` 取列表对象，`checkType(c, lobj, OBJ_LIST)` 判类型；`existed` 记录键之前是否存在。
2. 键不存在时：若命令是 `xx` 变体，回 `shared.czero`（整数 0）立即返回——**这是本命令的退化路径**，语义是「没推成」而不是报错。否则建 `createListListpackObject()` 并 `dbAddByLink` 插入键空间，初始编码就是 listpack。
3. `listTypeTryConversionAppend(lobj, c->argv, 2, c->argc-1, NULL, NULL)`：在真正推入之前，先用「本次要加入的所有元素的字节数与个数」预判要不要升成 quicklist。它是 `listTypeTryConversionRaw` 的 `LIST_CONV_GROWING` 包装。
4. 逐个 `listTypePush(lobj, c->argv[j], where)` 推入，每个元素 `server.dirty++`。
5. 回 `listTypeLength` 得到的长度；发 `lpush`/`rpush` 键空间通知；更新键大小直方图。
6. 唤醒阻塞客户端：源码注释说明 `dbAdd()` 只会为**新建**的键发信号，对已存在的列表推入必须显式 `signalKeyAsReadyNonEmptyList`——否则那些已经在等「再多来几条」的客户端（如 BLMOVEM EXACTLY）不会被重新处理。

**`listTypePush`。** 按目标对象的编码分派：quicklist 走 `quicklistPush`（头/尾由 `where` 决定）；listpack 走 `lpPrepend`/`lpAppend`。两条路上都额外处理了**整型编码的元素**：整型编码的值底层是整数而非 sds 字符串，无法直接取指针，所以先用 `ll2string` 格式化成 32 字节栈缓冲再交给 `quicklistPush`（listpack 那条路则有专门的 `lpPrependInteger`/`lpAppendInteger`）。未知编码直接 `serverPanic`。

**弹出：`listTypePop`。** quicklist 走 `quicklistPopCustom`，它把值以 `unsigned char*` 或整型两种形态之一返回，取不到字符串时用 `createStringObjectFromLongLong` 补一个字符串对象；listpack 走 `lpFirst`/`lpLast` 定位、`lpGet` 取出、再 `lpDelete` 删除。两条路都返回一个新分配的字符串对象，调用方负责释放。

**弹出命令：`popGenericCommand`。** 可选第三参数 `count`。`count` 为 0 时走快路径直接回 `shared.emptyarray`；不传 count 时取单个元素（`listTypePop` + `addReplyBulk`）；带 count 时不逐个弹，而是算好区间（`where` 决定从头取还是从尾取）后 `addListRangeReply` 一次性回，再用 `listTypeDelRange` 整段删除。

**编码转换：`listTypeTryConversion` 家族。** 真正的分派在 `listTypeTryConversionRaw`：

- 对象是 quicklist 且 `lct == LIST_CONV_GROWING` → **直接返回**，注释写明「Growing has nothing to do with quicklist」——增长期只考虑往上走。
- 对象是 quicklist 且非增长期 → `listTypeTryConvertQuicklist(o, shrinking)`。
- 对象是 listpack 且 `lct == LIST_CONV_SHRINKING` → **直接返回**，对称地，缩小时不考虑往下走。
- 对象是 listpack 且非缩小型 → `listTypeTryConvertListpack(o, argv, start, end, fn, data)`。

`listTypeTryConvertListpack` 的判据是 `quicklistNodeExceedsLimit(server.list_max_listpack_size, lpBytes(o->ptr) + add_bytes, lpLength(o->ptr) + add_length)`。`add_bytes` 只累加**字符串编码**元素的 sds 长度——源码注释解释：只有字符串编码对象的长度能 O(1) 拿到，整型编码的元素长度不可预知，被跳过。超限则新建 `quicklistNew(server.list_max_listpack_size, server.list_compress_depth)`，把原 listpack 挂上去（长度为 0 时直接 `lpFree` 释放），然后把对象编码改成 `OBJ_ENCODING_QUICKLIST`。

`listTypeTryConvertQuicklist` 的降级条件更严：quicklist 必须**只有一个节点**且该节点的容器是 `QUICKLIST_NODE_CONTAINER_PACKED`，否则直接返回（多节点的 quicklist 不会退回 listpack）。然后用 `quicklistNodeLimit(server.list_max_listpack_size, ...)` 拿到字节与个数两个阈值；若本次是收缩（`shrinking` 为真），**两个阈值都折半**——源码注释写明这是为了避免因频繁增删而在 listpack 与 quicklist 之间反复横跳。只有节点大小与元素数都低于（折半后的）阈值时才降级：把 listpack 从唯一节点里摘出来、`quicklistRelease` 掉整个 quicklist、编码改回 `OBJ_ENCODING_LISTPACK`。

**阈值的来源。** `list-max-listpack-size` 配置项默认值是 `-2`（`src/config.c` 里 `createIntConfig("list-max-listpack-size", ..., -2, ...)`）。负值在 `src/quicklist.c` 里通过 `quicklistNodeNegFillLimit` 查一张表 `optimization_level[] = {4096, 8192, 16384, 32768, 65536}`，偏移量是 `(-fill) - 1`，所以 `-2` 对应 **8192 字节**。正值则转为「节点最多放多少个元素」的条数限制。

### 两个转换函数逐行

`listTypeTryConvertListpack`：`add_bytes` 与 `add_length` 先算；判据通过后 `if (fn) fn(data)` 调用 beforeConvertCB（允许调用方在转换前记录旧尺寸等），`quicklist *ql = quicklistNew(server.list_max_listpack_size, server.list_compress_depth)`，`if (lpLength(o->ptr)) quicklistAppendListpack(ql, o->ptr); else lpFree(o->ptr);`，`o->ptr = ql; o->encoding = OBJ_ENCODING_QUICKLIST;`。注意原 listpack 内存变成一个节点持有，不复制。`listTypeTryConvertQuicklist`：先 `quicklistNodeLimit(server.list_max_listpack_size, &sz_limit, &count_limit)` 得阈值（正值是元素数上限，负值是字节上限 4K..64K 之一），收缩时二者除以二；然后比较 `ql->head->sz > sz_limit || ql->count > count_limit` 决定是否返回；转换时 `o->ptr = ql->head->entry; ql->head->entry = NULL; ql->alloc_size -= ql->head->sz; quicklistRelease(ql); o->encoding = OBJ_ENCODING_LISTPACK;`——同样不复制 listpack 字节，只把指针挪出来。两个函数都保证「转换本身 O(1) 级的指针交接」，真正的数据搬运发生在后续的 push/pop 里。

## 一次操作里数据怎么变




### 一次把 listpack 升级为 quicklist 的 LPUSH

假设 `list-max-listpack-size = -2`（8KB 字节上限），键 `k` 是一个 7900 字节的 listpack，现在执行 `LPUSH k <200 字节的字符串>`：`pushGenericCommand(c, LIST_HEAD, 0)` → `lookupKeyWriteWithLink` 找到 `lobj`（encoding = LISTPACK，existed = 1）→ `listTypeTryConversionAppend(lobj, c->argv, 2, 2, NULL, NULL)` → `listTypeTryConversionRaw(lobj, LIST_CONV_GROWING, argv, 2, 2, ...)`：编码是 LISTPACK 且 lct 不是 SHRINKING，走 `listTypeTryConvertListpack`。`add_bytes` 累加 `argv[2]` 的 sdslen = 200（它是 `sdsEncodedObject`）；`add_length = 1`；`quicklistNodeExceedsLimit(-2, lpBytes(o->ptr) + 200, lpLength(o->ptr) + 1)` → `7900 + 200 = 8100 > 8192`？否——若实际是 8000+200 则 8200 > 8192 为真，转换发生：调 `beforeConvertCB`（这里是 NULL）、`quicklistNew(server.list_max_listpack_size, server.list_compress_depth)` 建一个空 quicklist、`lpLength(o->ptr)` 非 0 所以 `quicklistAppendListpack(ql, o->ptr)`（把原 listpack 变成第一个节点）、`o->ptr = ql`、`o->encoding = OBJ_ENCODING_QUICKLIST`。回到 `pushGenericCommand`，`for (j = 2; j < c->argc; j++) listTypePush(lobj, c->argv[j], where)`：现在走 quicklist 分支 `quicklistPush(subject->ptr, value->ptr, sdslen(value->ptr), QUICKLIST_HEAD)` → 尾部节点是 listpack，`lpPrepend` 把 200 字节元素塞进去；`server.dirty++`。之后 `llen = listTypeLength(lobj)` 回整数 2；`keyModified`；`existed` 为真所以 `signalKeyAsReadyNonEmptyList(c->db, c->argv[1])`；`notifyKeyspaceEvent(NOTIFY_LIST, "lpush", key, db->id)`；`updateKeysizesHist(c->db, OBJ_LIST, llen - (c->argc - 2), llen)`。整个过程中「转换判据在插入之前用待插入元素的总字节数一次算清」。

### 一次 LPUSH 触发的 listpack → quicklist 升级

假设 `list-max-listpack-size = -2`（8KB 字节上限），键 `k` 是一个 8000 字节的 listpack，现在执行 `LPUSH k <200 字节的字符串>`：`pushGenericCommand(c, LIST_HEAD, 0)` → `lookupKeyWriteWithLink` 找到 `lobj`（encoding = LISTPACK，existed = 1）→ `listTypeTryConversionAppend(lobj, c->argv, 2, 2, NULL, NULL)` → `listTypeTryConversionRaw(lobj, LIST_CONV_GROWING, argv, 2, 2, ...)`：编码是 LISTPACK 且 lct 不是 SHRINKING，走 `listTypeTryConvertListpack`。`add_bytes` 累加 `argv[2]` 的 sdslen = 200（它是 `sdsEncodedObject`）；`add_length = 1`；`quicklistNodeExceedsLimit(-2, lpBytes(o->ptr) + 200, lpLength(o->ptr) + 1)` → `8000 + 200 = 8200 > 8192` 为真 → 转换发生：调 `beforeConvertCB`（这里是 NULL）、`quicklistNew(server.list_max_listpack_size, server.list_compress_depth)` 建一个空 quicklist、`lpLength(o->ptr)` 非 0 所以 `quicklistAppendListpack(ql, o->ptr)`（原 listpack 变成第一个节点）、`o->ptr = ql`、`o->encoding = OBJ_ENCODING_QUICKLIST`。回到 `pushGenericCommand`，`for (j = 2; j < c->argc; j++) listTypePush(lobj, c->argv[j], LIST_HEAD)`：现在走 quicklist 分支 `quicklistPush(subject->ptr, value->ptr, sdslen(value->ptr), QUICKLIST_HEAD)`，`lpPrepend` 把 200 字节元素塞进头节点（若头节点装不下则新建一个 quicklistNode）；`server.dirty++`。之后 `llen = listTypeLength(lobj)` 回长度；`keyModified`；`existed` 为真所以 `signalKeyAsReadyNonEmptyList(c->db, c->argv[1])`；`notifyKeyspaceEvent(NOTIFY_LIST, "lpush", key, db->id)`；`updateKeysizesHist(c->db, OBJ_LIST, llen - (c->argc - 2), llen)` 更新键大小直方图。整个过程中「转换判据在插入之前用待插入元素的总字节数一次算清」。

### 同一次 LPOP 在 listpack 与 quicklist 上的两条路径

同样 `LPOP k`，键 `k` 的值是 `[a, b, c]`。**listpack 路径**：`popGenericCommand(c, LIST_HEAD)` 发现 `o->encoding == LISTPACK`；`listTypePop(o, LIST_HEAD)` 调 `lpFirst(o->ptr)` 得到 `a` 的指针 `p`，`lpGet(p, &vlen, intbuf)` 返回字符串指针（整型时写进 `intbuf`），`createStringObject((char*)vstr, vlen)` 造出 client 要回的对象，然后 `subject->ptr = lpDelete(subject->ptr, p, NULL)`——listpack 内部 `lpInsert(..., NULL, NULL, 0, ...)` 的零长替换路径把 `b`、`c` 与 EOF 左移，元素计数减一、总长写回头部，必要时 realloc 收缩。**quicklist 路径**：`listTypePop(o, LIST_HEAD)` 调 `quicklistPopCustom(q, QUICKLIST_HEAD, &value, NULL, &vlong, listPopSaver)`；`quicklistPopCustom` 走到头节点（PACKED、未压缩）的第一个元素 `lpGet` 取值、`lpDelete` 删它，若节点删空则删节点；若值在 listpack 里是整数编码，路径 2 返回 `vlong` 而不调用 `listPopSaver`，`listTypePop` 再用 `createStringObjectFromLongLong(vlong)` 补一个对象。之后两条路径都回到 `popGenericCommand`：`addReplyBulk(c, value)`、`decrRefCount(value)`、`listElementsRemoved(c, key, LIST_HEAD, o, 1, oldsize, 1, NULL)`——里面 `listTypeLength` 现在是 2，不是 0，于是尝试 `listTypeTryConversion(o, LIST_CONV_SHRINKING, ...)`（listpack 会直接返回；quicklist 若因此只剩一个 packed 节点且降到半阈值以下就会降回 listpack），再 `keyModified`、`dirty++`。

### 一次 LRANGE 的负索引换算

`LRANGE k -3 -1`：`lrangeCommand` 解析 `start = -3`、`end = -1`，`lookupKeyOrReply` 并 `checkType`，然后 `addListRangeReply(c, o, start, end, 0)`。函数里 `llen = listTypeLength(o)`；`if (start < 0) start = llen + start` → `llen - 3`；`if (end < 0) end = llen + end` → `llen - 1`；`if (start < 0) start = 0`；`if (start > end || start >= llen) { addReply(c, shared.emptyarray); return; }`；`if (end >= llen) end = llen - 1`；`rangelen = (end - start) + 1`；`int from = reverse ? end : start;`。随后按编码分派：quicklist 走 `addListQuicklistRangeReply(c, o, from, rangelen, reverse)`——用 `quicklistInitIteratorAtIdx(&iter, o->ptr, reverse ? AL_START_TAIL : AL_START_HEAD, from)` 定位，循环 `quicklistNext(&iter, &entry)`，每取一个就 `addReplyBulkCBuffer`（字符串）或 `addReplyBulkLongLong`（整数）并计入 `arraylen`；listpack 走 `addListListpackRangeReply(c, o, from, rangelen, reverse)`——`lpSeek(o->ptr, from)` 定位，循环里 `lpGet` 取值、`lpNext`/`lpPrev` 前进，按 reverse 决定返回顺序。两个函数都先 `addReplyArrayLen(c, rangelen)`。`reverse` 为 1 的场景是 `RPOP key count`：`popGenericCommand` 里 `reverse = (where == LIST_HEAD) ? 0 : 1`——从尾弹出时返回的数组顺序是尾元素在前，所以迭代器从尾往头走。

## 边界与常见误解

1. **「列表一旦是 quicklist 还能变回 listpack」——只有单节点且该节点是 PACKED 容器时才行。** `listTypeTryConvertQuicklist` 第一行检查 `ql->len != 1 || ql->head->container != QUICKLIST_NODE_CONTAINER_PACKED` 直接返回；多节点结构或带 PLAIN 大元素节点的 quicklist 永远停在 quicklist。
2. **「收缩时按同样的阈值降级」——不是。** `shrinking` 为真时 `sz_limit /= 2; count_limit /= 2`；注释说明这是为了避免因频繁增删在 listpack 与 quicklist 之间反复横跳。
3. **「整型编码元素的长度会被计入转换预估」——不会。** `listTypeTryConvertListpack` 里 `if (!sdsEncodedObject(argv[i])) continue;`——只有字符串编码对象的长度能 O(1) 拿到，整型编码元素被跳过（只计入 `add_length`）。
4. **「LPUSHX 对不存在的键报错」——不是。** 回 `shared.czero`（整数 0）并返回；`LINSERT` 对不存在的键也回 0，找不到 pivot 回 -1。
5. **「空列表仍作为一个键存在」——不存在。** `listElementsRemoved` 里 `llen == 0` 时 `dbDelete` 并 `notifyKeyspaceEvent(NOTIFY_GENERIC, "del", ...)`；`LTRIM`/`LREM` 删空同样删键。源码注释说只有加载很老的 RDB 后才可能见到空列表。
6. **「LPOP k 0 会删键或报错」——不会。** `hascount && !count` 走快路径回 `shared.emptyarray`，不碰数据；不带 count 才是单弹回 bulk / 键不存在回 null。
7. **「LPOP k 3 是逐个弹出三次」——不是。** 带 count 走区间：算出 `rangelen = min(count, llen)`、`rangestart`、`rangeend`、`reverse`，一次 `addListRangeReply` 回数组，一次 `listTypeDelRange` 整段删，`listElementsRemoved(..., rangelen, ...)`。
8. **「LPOS 的 RANK 可以为 0」——不行。** 解析时 `rank == 0` 报错；`RANK` 负值表示从尾开始扫描（`direction = LIST_HEAD`），返回值是 `matchindex = (direction == LIST_TAIL) ? index : llen - index - 1`，始终是从头数的下标。
9. **「LINSERT 会先找到 pivot 再转换」——相反。** 代码注释说明「无法判断值能否插入、又不能在迭代中转换、也不想遍历两遍」，于是先 `listTypeTryConversionAppend(subject, c->argv, 4, 4, ...)` 假定要插入并可能提前升级，再找 pivot；若 pivot 找不到，可能已经转换了编码而回 -1。
10. **「pop 之后 keyModified 一定会调用」——不是。** `listElementsRemoved` 的 `signal` 参数为 0 时跳过 `keyModified`（用于批量移动等场景自己统一触发）。
11. **「BLPOP 之类的阻塞命令在 t_list.c」——入口在，但实现是 `blockingPopGenericCommand` 与阻塞模块；阻塞客户端的管理见 I 组，本页不展开。**
12. **「LMPOP 会从所有键各弹一些」——不会。** `mpopGenericCommand` 遍历键列表，在**第一个非空且类型正确**的键上取出 `count` 个并返回，然后返回。

## 关键取舍


**源码事实：** 编码切换是**滞回**的——增长期只升不降，收缩期要低于一半阈值才降，源码注释直接写明「避免因频繁插入删除而反复转换」。**源码事实：** 降级要求 quicklist 只剩一个 packed 节点，多节点结构永远停在 quicklist。**源码事实：** 转换判据在插入**之前**用待插入元素的总字节数一次算清，而不是插完再看。**源码事实：** 整型编码的元素在长度预估里被跳过，因为其长度不可 O(1) 获取。**源码事实：** 已存在的列表被推入时需要显式 `signalKeyAsReadyNonEmptyList`，新建键由 `dbAdd` 代劳。

**架构推论：** 用「预估 + 滞回阈值」而不是「每次插入后检查长度」，把编码转换的触发次数从「随元素个数线性增长」压到「每次跨越阈值才一次」，代价是阈值附近会有一段「明明已经超了但还没转」的窗口。**架构推论：** 半阈值滞回等价于给转换加了一个迟滞回环，避免在阈值附近因一次 push/pop 就翻转编码；代价是小列表可能长期占用 quicklist 内存。**架构推论：** 把整型编码的处理泄漏到 `listTypePush`（每次都要判断元素是不是 int 编码）说明「同一语义、不同表示」的知识被复制到了多处；主核若有多表示的值对象，更干净的做法是在值对象层统一抽象出「取字节视图」接口。**架构推论：** 阻塞唤醒信号由 `dbAdd` 与命令两条路径分别负责，语义正确但容易漏——注释专门记了这个坑，说明这类「谁负责通知」的不变量最好集中到一处。

### 阈值两半与单节点

收缩期的「半阈值」不是随意取的：它是把「转换回 listpack」的门槛设在远离升级点的位置，形成一个迟滞回环。代价是「明明已经低于升级阈值但还没降回」的窗口永远存在：一个 7KB 的 quicklist 要缩到 4KB 以下才会变回 listpack，这段时间它占用的是 quicklist 的结构开销（节点指针与节点头）。单节点限制则意味着带 PLAIN 节点（大元素）或已分裂成多片的 quicklist 根本没有退路——只要还有大元素或多片结构，编码就是 quicklist。

### 把编码知识泄漏到适配层的代价

`listTypePush` 里每次都要判断 `value->encoding == OBJ_ENCODING_INT` 再决定是 `ll2string` 还是取 `sdslen`；`listTypeEqual` 把「当前元素与待比较对象的相等」分派到 `quicklistCompare` 或 `lpCompare`，且要传入 `cached_longval` / `cached_valid` 的缓存状态（避免对每个元素重复做整数解析）。这些是把「同一语义、不同表示」的知识复制到适配层的代价——对维护者而言，任何一个列表操作都要在 `lp*` 与 `quicklist*` 两套 API 中各找一遍对应函数。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/t_list.c` | `pushGenericCommand` | LPUSH/RPUSH/LPUSHX/RPUSHX 的共同入口：建键、预判转换、逐个推入、唤醒阻塞者 |
| `src/t_list.c` | `listTypePush` | 按目标编码分派，把元素压入 quicklist 或 listpack，并处理整型编码元素 |
| `src/t_list.c` | `listTypePop` | 按目标编码分派，从 quicklist 或 listpack 摘出首/尾元素并返回新对象 |
| `src/t_list.c` | `listTypeTryConversion` | 编码切换的外层入口（不传待插入元素），向下分派到 quicklist↔listpack 的两个判据 |

### 符号与文件对应

- `src/t_list.c`：`listTypeTryConvertListpack`（23）、`listTypeTryConvertQuicklist`（67）、`listTypeTryConversionRaw`（113）、`listTypeTryConversion`（130）、`listTypeTryConversionAppend`（136）、`listTypePush`（147）、`listTypePop`（176）、`listTypeLength`（205）、`listTypeAllocSize`（215）、`listTypeInitIterator`（229）、`listTypeNext`（273）、`listTypeGetValue`（297）、`listTypeReplaceAtIndex`（373）、`listTypeEqual`（405）、`listTypeDelete`（418）、`listTypeDup`（447）、`listTypeDelRange`（468）、`pushGenericCommand`（484）、`linsertCommand`（549）、`llenCommand`（614）、`lindexCommand`（621）、`lsetCommand`（651）、`listPopRangeAndReplyWithKey`（693）、`addListQuicklistRangeReply`（717）、`addListRangeReply`（762）、`listElementsRemoved`（794）、`popGenericCommand`（822）、`mpopGenericCommand`（879）、`lrangeCommand`（924）、`ltrimCommand`（938）、`lposCommand`（1015）、`lremCommand`（1115）、`lmoveHandlePush`（1173）、`lmoveGenericCommand`（1223）、`blockingPopGenericCommand`（1306）、`lmpopGenericCommand`（1430）、`lmovemMoveAndReply`（1549）。
- `src/server.h`：`list_conv_type`（3700）、`LIST_HEAD` / `LIST_TAIL`（669）。
- 配置：`list-max-listpack-size`（默认 -2，即 8KB）、`list-compress-depth`（默认 0）；见 `src/config.c`。

## 参考



- [Redis 源码：t_list.c](https://github.com/redis/redis/blob/unstable/src/t_list.c)
- [Redis 源码：quicklist.c](https://github.com/redis/redis/blob/unstable/src/quicklist.c)
- [Redis 文档：列表数据类型](https://redis.io/docs/latest/develop/data-types/lists/)
- [Redis 命令：LPUSH](https://redis.io/docs/latest/commands/lpush/)

- [Redis 源码：src/t_list.c（列表命令与编码适配）](https://github.com/redis/redis/blob/unstable/src/t_list.c)
- [Redis 源码：src/listpack.c（listpack 编解码）](https://github.com/redis/redis/blob/unstable/src/listpack.c)
- [Redis 命令文档：LPUSH / LPOP / LRANGE / 列表命令总览](https://redis.io/docs/latest/commands/list/)
- [Redis 配置：list-max-listpack-size](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)

- [Redis 源码：src/t_list.c（列表命令与编码适配）](https://github.com/redis/redis/blob/unstable/src/t_list.c)
- [Redis 源码：src/listpack.c（listpack 编解码）](https://github.com/redis/redis/blob/unstable/src/listpack.c)
- [Redis 命令文档：LPUSH / LPOP / LRANGE / 列表命令总览](https://redis.io/docs/latest/commands/list/)
- [Redis 配置：list-max-listpack-size](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)

## 与主核 / AI 的关系

Redis 的列表只有「紧凑数组」和「分片链表」两种表示，靠滞回阈值切换；主核若要给多模态文档做「小对象内联、大对象外置」的分级存储，这套「先预估、后切换、切换带迟滞」的做法可以直接照搬，尤其是**迟滞**这一点——没有迟滞的分级会在阈值附近疯狂搬迁对象，主核的多写者场景下这种抖动会直接变成写放大。

命令层同时知道「listpack 还是 quicklist」和「元素是不是整型编码」，这是典型的表示泄漏。主核的多模态值对象（向量、标量、文本、图像）同样有多种内部表示，若在每个算子里都写一遍「如果是向量就取 float 指针、否则取字节指针」，很快会出现漏改的分支；更稳的做法是让值对象自己提供统一的字节视图或访问器。

AI 侧用 Redis 存对话历史时常用 list 存消息、用 ZSET 存「按时间排序的会话」。若历史里混入了可表示成整数的 token id，列表会走整型编码路径，字节预估会把它们跳过——这在容量规划时是个盲区，不能按「所有元素都计入字节预算」来估算内存。
