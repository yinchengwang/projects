---
project: redis
feature: listpack
page_type: feature
schema_version: 2
refs:
  - path: src/listpack.c
    symbols: [lpAppend, lpGet, lpGetValue, lpDelete, lpReplace, lpInsert]
---

# 紧凑列表 listpack

<figure class="wiki-viz" data-viz="redis-e05-listpack" data-kind="flow-chart" data-title="# 紧凑列表 listpack"></figure>

## 一句话职责

listpack 是 Redis 的紧凑列表格式：一整段连续内存里依次排着「头 + 一串条目 + 结束标记」，每个条目自带反向长度，因此既能从头顺扫也能从尾倒扫，同时省掉每个元素一个独立分配的指针开销。

## 先讲个场景

listpack 是 Redis 现在的紧凑编码：小的哈希、小的有序集合集合、列表的 quicklist 节点里的数据块都用它。它把整个容器放在一段**连续内存**里：开头是六字节的头（四字节总字节数加两字节元素个数），中间是首尾相接的条目，结尾是一个 0xFF 结束标记。每个条目由三段组成：先是一个**编码头**，说明这个元素是字符串还是整数、多长；然后是数据；最后是「反向长度」——一个 1 到 5 字节的变长整数，记录本条目（编码头加数据）一共有多少字节。这个条目的存在是跟 ziplist 相比最直观的差别：ziplist 为了从后往前遍历，要记录「前一条多长」，于是任何中间位置的增删都会让后面所有条目的记录失效、触发一连串级联更新；而 listpack 记录的是**自己**多长，反向走时找到本条记录就能直接退回上一个条目的起点，别的条目一概不用动。代价是正向遍历仍要解析编码头才知道多长，而且插入删除后当前位置之后的字节仍要整体挪动。

## 数据结构长什么样



### 头部与结束标记

头部 6 字节：前 4 字节是 listpack 的总字节数（小端 32 位整数，`lpGetTotalBytes`），后 2 字节是元素个数（`lpGetNumElements`）。`LP_HDR_SIZE` 值为 6。`LP_EOF` 是 0xFF，作为最后一个字节的结束标记（它本身不是一个合法编码，因为 `0xFF` 不是任何字符串或整数的编码头）。`LP_HDR_NUMELE_UNKNOWN` 是 `UINT16_MAX`，表示计数已超出 16 位可表达的范围、不可信。`lpGetTotalBytes(lp)` 与 `lpGetNumElements(lp)` 分别读这两个字段；`lpBytes(lp)` 返回结构字节数（含头与 EOF）。整个 listpack 的容量由分配器决定，`lp_malloc_size(lp)` 可查询分配的实际大小。

### 条目编码

条目由编码头开始。字符串三种编码：`0xxxxxxx` 低 7 位是长度（1 字节头，最多 127）；`1110xxxx xxxxxxxx` 12 位长度（2 字节头，最多 4095）；`11110000` 加上后四个字节的 32 位长度（5 字节头）。整数六种：7 位无符号（1 字节）、13 位有符号（2 字节）、16 位（3 字节）、24 位（4 字节）、32 位（5 字节）、64 位（9 字节）。整数数据小端存放。`lpEncodeGetType(s, size, intenc, &enclen)` 在含入一个字符串时会先看它能否解析为 64 位整数，若能就以整数编码写入。条目末端的反向长度由 `lpEncodeBacklen(buf, enclen)` 按 1 到 5 字节变长写出：`enclen` 不超过 127 用 1 字节、不超过 16383 用 2 字节、不超过 2097151 用 3 字节、不超过 268435455 用 4 字节、更大用 5 字节。

### 每个条目里各字段的字节数

按编码头首字节的位模式可以推出本条目的编码长度（`lpEncodeBacklenBytes` 再给出 backlen 的字节数）。7 位无符号整数总长 2 字节（1 编码+1 backlen）；6 位短字符串是 1 + 长度 + backlen；13 位整数头 2 字节，另有 1 字节 backlen，总 4 字节；16 位整数头 3 字节，24 位头 4 字节，32 位头 5 字节，64 位整数头 1 字节前导 0xF3 加 8 字节值，编码总长 9 字节；backlen 对每种长度按阈值取 1 至 5。`LP_ENCODING_7BIT_UINT_ENTRY_SIZE` 等宏把各组件的字节数写成常量，`lpGetWithSize` 里把 `*entry_size` 设成整条长。`listpack` 中整数按小端有符号存放，13 位/24 位等压缩整数需要做符号扩展（用 `negstart`、`negmax` 判断负值）。

### 空 listpack 与一般 listpack 的字节

`lpNew(capacity)` 创建的空 listpack：头部 6 字节里总长为 `LP_HDR_SIZE + 1`（或容量对应的值），元素数为 0，随后紧跟一个 `0xFF`。所以空的时候 `lpFirst` 返回 NULL（`p[0] == LP_EOF`），`lpLength` 返回头部里的 0。含 n 个元素的 listpack：6 字节头里总长 = 6 + 各条目长度之和 + 1（EOF）；`lpBytes(lp)` 返回这个总长；`lpGetTotalBytes` 与 `lpBytes` 是同一件事的两个名字（前者是宏）。元素个数 `lpGetNumElements` 在计数未饱和时等于 n，否则等于 `UINT16_MAX`。`lpSeek(lp, index)` 实现 0 基下标访问：index < 0 时从 `lpPrev` 尾端走，正数时从 `lpFirst` 正向走；越界返回 NULL。这些函数都是对一段 `unsigned char *lp` 的操作，没有别的状态对象。

## 机制是什么


`src/listpack.c` 的整体布局是：**6 字节头部 + 若干条目 + 一个 `0xFF` 结束标记**。头部由 `LP_HDR_SIZE`（值为 6，注释写「32 bit total len + 16 bit number of elements」）与两个宏定义：前 4 字节是整个 listpack 的总字节数（`lpGetTotalBytes`），后 2 字节是元素个数（`lpGetNumElements`）。最后那个 `0xFF` 是 `LP_EOF`。

**每个条目由三段组成：`<编码头> <数据> <反向长度>`。** 编码头决定数据怎么解释：

- **字符串**有三种：`0xxxxxxx`（6 位长度，1 字节头）、`1110xxxx xxxxxxxx`（12 位长度，2 字节头）、`11110000` 后跟 4 字节长度（32 位长度，5 字节头）。
- **整数**有六种：7 位无符号（1 字节头）、13 位有符号（3 字节头）、16 位（4 字节头）、24 位（5 字节头）、32 位（6 字节头）、64 位（10 字节头）。

**反向长度是双向遍历的关键。** 条目尾部额外存一个「反向长度」字段，值是本条目**编码头 + 数据**的总长度（不含反向长度本身）。`lpEncodeBacklen` 按 1 到 5 字节变长编码：长度不超过 127 用 1 字节，不超过 16383 用 2 字节，不超过 2097151 用 3 字节，不超过 268435455 用 4 字节，更大用 5 字节（`LP_MAX_BACKLEN_SIZE` 就是 5）。因此反向走一步是 O(1)：读出反向长度、减去它就是上一个条目的起点；而正向走一步必须解编码头才能算出本条目多长。

**头里的元素计数可能「不可信」。** 元素个数字段只有 16 位，满了之后 `lpLength` 就无法直接给出答案。源码用 `LP_HDR_NUMELE_UNKNOWN`（`UINT16_MAX`）表示「计数已溢出、不可用」。

本页只讲 listpack 自身的编解码与增删改。把它包成链式节点的列表是 e06；哈希 / 集合 / 有序集合选用紧凑编码的策略是 D 组。

### 为什么要自己实现「反向长度」

一条条目是变长编码，正向知道当前条目的起点和它的编码头就能算出长度。反向则不知道前一条从哪开始，所以必须把「往回走多远」随条目一起存下来。最直接的做法是每条记录「前一条多长」（ziplist 的做法），但这会使修改影响别的条目。listpack 记的是「本条自己的编码头+数据长度」：从条目末尾往回读出一个变长整数就是它，退回多少完全由本条自身决定。这使得每一个条目可以独立地知道自己的边界，且插入/删除时不需要修改相邻条目的元数据。变长编码让绝大多数条目只多 1 字节（长度 ≤ 127），较大的条目才多占几字节。

## 怎么实现的


**一切修改都走 `lpInsert`。** `lpAppend`、`lpReplace`、`lpDelete` 都只是它的薄封装，源码注释写明「It is implemented in terms of lpInsert(), so the return value is the same as lpInsert().」

`lpInsert(lp, elestr, eleint, size, p, where, newp)` 的完整流程：

1. **判断这是不是删除。** `delete = (elestr == NULL && eleint == NULL)`；若是删除，`where` 被强制改成 `LP_REPLACE`。源码注释解释：「when deletion, it is conceptually replacing the element with a zero-length element. So whatever we get passed as 'where', set it to LP_REPLACE.」
2. **把 `LP_AFTER` 归一化成 `LP_BEFORE`。** 注释写明：「If we need to insert after the current element, we just jump to the next element (that could be the EOF one) and handle the case of inserting before. So the function will actually deal with just two cases: LP_BEFORE and LP_REPLACE.」——整个实现只有「插到前面」与「替换当前」两种动作。
3. **记下偏移量。** `poff = p - lp`。因为后面可能要 `realloc`，裸指针会失效，偏移量不会。
4. **编码元素。** 给了字符串就调 `lpEncodeGetType` 判断它能不能表示成整数——能就返回 `LP_ENCODING_INT` 并把编码结果写进临时缓冲 `intenc`，此时 `eleint` 指向它；否则按字符串编码。`enclen` 是编码后的长度。
5. **算反向长度。** `backlen_size = lpEncodeBacklen(backlen, enclen)`——删除时为 0。
6. **算新长度。** 若是替换，先算旧条目的占用 `replaced_len = lpCurrentEncodedSizeUnsafe(p) + lpEncodeBacklenBytes(replaced_len)`；新总长 `= 旧总长 + enclen + backlen_size - replaced_len`。**超过 `UINT32_MAX` 直接返回 NULL**——头部只有 32 位长度字段，装不下就放弃。
7. **按需 realloc。** 变长时先 `lp_realloc` 再 `memmove`；变短时先 `memmove` 再 `lp_realloc` 释放空间。源码注释说明了这个顺序：「we do that before memmoving the memory to make room for the new element if the final allocation will get larger, or we do it after if the final allocation will get smaller.」
8. **写入条目与反向长度。** 整数走 `memcpy(dst, eleint, enclen)`，字符串走 `lpEncodeString`，然后把 `backlen` 跟在后面。
9. **更新头部。** 插入时元素数 +1、删除时 -1；总数写回 `lpSetTotalBytes`。
10. **回填 `*newp`。** 若调用方要了新位置，就填上 `dst`；若是删除且 `dst[0] == LP_EOF`（说明删的是最后一个元素），`*newp` 置 NULL。

**`lpAppend` / `lpReplace` / `lpDelete` 三个封装。**

- `lpAppend(lp, ele, size)`：算出末尾的 EOF 指针 `eofptr = lp + lpBytes - 1`，然后 `lpInsert(lp, ele, NULL, size, eofptr, LP_BEFORE, NULL)`——即在结束标记之前插入。
- `lpReplace(lp, p, s, slen)`：`lpInsert(lp, s, NULL, slen, *p, LP_REPLACE, p)`，**同时把调用方的游标 `*p` 更新到新位置**。
- `lpDelete(lp, p, newp)`：`lpInsert(lp, NULL, NULL, 0, p, LP_REPLACE, newp)`，两个元素指针都传 NULL 触发删除语义；`newp` 拿到被删元素的右边那个（删的是最后一个则为 NULL）。

**读：`lpGet` 与 `lpGetValue`。** `lpGet(p, count, intbuf)` 的行为取决于 `intbuf`：

- `intbuf` 为 NULL 时，若条目编码成整数，**返回 NULL** 并把整数值写进 `*count`；若编码成字符串，返回**指向 listpack 内部**的字符串指针，并把长度写进 `*count`。
- `intbuf` 非 NULL 时，函数**总是按字符串返回**：整数条目会用 `ll2string` 渲染进 `intbuf`，返回该缓冲指针。

`lpGetValue(p, slen, lval)` 是更常用的封装：先调 `lpGet(p, &ele_len, NULL)`；拿到字符串指针就 `*slen = ele_len` 返回该指针；否则 `*lval = ele_len` 并返回 NULL。源码注释写明：「When the function returns NULL, it populates the integer value by reference in 'lval'. Otherwise if the element is encoded as a string a pointer to the string (pointing inside the listpack itself) is returned, and 'slen' is set to the length of the string.」——**返回的字符串指针指向 listpack 内部，没有任何拷贝**。

**`lpLength` 会顺手改头。** 元素数没溢出时直接返回头部字段；溢出时从头扫一遍数出个数，若扫出来的数又落回 16 位可表示范围，就把新值**写回头部**。源码注释专门提醒：「As a side effect of calling this function, the listpack header could be modified.」

**真实 caller。**

- **哈希的 listpack 编码。** `src/t_hash.c` 是最典型的使用者：字段与值交替存放，所以条目数是字段数的两倍——`length = lpLength(o->ptr) / 2`；带过期时间的 LISTPACK_EX 编码是三倍（`lpLength(lpt->lp) / 3`）。改值走 `lpReplace(zl, &vptr, (unsigned char*)value, sdslen(value))`，遍历走 `lpGetValue(vptr, &slen, &val)`。
- **集合的 listpack 编码。** `src/t_set.c`：`set->ptr = lpAppend(lp, (unsigned char *)str, len)` 写入，`lpDelete(set->ptr, p, NULL)` 删除，随机取元素用 `lpSeek(lp, r)` 定位后 `lpGetValue`。
- **有序集合的 listpack 编码。** `src/t_zset.c` 同样以 `lpReplace` / `lpGetValue` 为主。
- **列表命令。** `src/t_list.c`：写入用 `lpPrepend` / `lpAppend`，删除用 `subject->ptr = lpDelete(subject->ptr, p, NULL)`，按下标改写用 `lpReplace(subject->ptr, &entry->lpe, ...)`。
- **quicklist 的节点内容。** `src/quicklist.c` 的每个节点持有一整个 listpack：`lpPrepend` / `lpAppend` 往里塞，`lpDelete` 删，`lpReplace` 改，`lpLength` 记节点元素数。
- **持久化。** `src/rdb.c` 用 `lpAppend` 逐条把集合 / 哈希写进 listpack，载入时用 `lpGet` / `lpGetValue` 逐条读出。
- **其它。** `src/db.c` 的 SCAN 紧凑编码分支、`src/geo.c` 的地理编码、`src/module.c` 的哈希字段扫描、`src/debug.c` 的调试输出、`src/aof.c` 的 AOF 命令重写。

**退化与回退路径。**

- **返回的字符串指针随修改失效。** `lpGet` / `lpGetValue` 返回的是 listpack **内部**的地址，任何一次 `lpInsert` 都可能 `realloc` 整个结构。真实调用方 `src/t_list.c` 的迭代器删除就同时更新了两个指针：`iter->subject->ptr = lpDelete(iter->subject->ptr, p, &p);`——结构指针与游标指针都要跟着改。
- **删除会「抹掉」一个条目而不是压缩内存。** 删除语义是「替换成零长度元素」，随后由 `lpSetTotalBytes` 把总长调小、尾部数据前移；条目个数减一。
- **计数溢出的降级。** 元素数超过 `UINT16_MAX` 后头部计数变成 `LP_HDR_NUMELE_UNKNOWN`，此后 `lpLength` 退化为**全量扫描**。源码注释写明：「Too many elements inside the listpack. We need to scan in order to get the total number.」
- **长度装不下就放弃。** `lpInsert` 里 `if (new_listpack_bytes > UINT32_MAX) return NULL;`——调用方必须处理 NULL，否则会用一个野指针。
- **有一段专门用来抓 bug 的死代码。** `lpInsert` 末尾有一段被 `#if 0` 关掉的逻辑，注释写明：「This code path is normally disabled: what it does is to force listpack to return *always* a new pointer after performing some modification to the listpack, even if the previous allocation was enough. This is useful in order to spot bugs in code using listpacks: by doing so we can find if the caller forgets to set the new pointer where the listpack reference is stored, after an update.」——把「忘记接收新指针」这类错误变成可检测的崩溃。

### `lpInsert` 的指针与偏移量

函数一开始保存 `poff = p - lp`：因为随后可能 `realloc` 使 `lp` 搬家，那个 `p` 指向的地址会失效，而相对起点的偏移量是稳定的；`realloc` 之后用 `dst = lp + poff` 重新得到原位置。变大时先 `lp_realloc` 扩出空间，再 `memmove` 把 `poff` 之后的内容后移给新条目腾位置；变小时 `memmove` 把之后的内容前移，再 `lp_realloc` 收敛分配大小（检查条件是 `new_listpack_bytes > lp_malloc_size(lp)`，避免没必要时就调 `realloc`）。`newp` 回填的是新 listpack 里的目标位置——删除时（`delete`）如果 `dst[0] == LP_EOF` 说明删的是最后一个，回填 NULL。编码上，若调用方给的是字符串（`elestr`）就交给 `lpEncodeGetType` 决定是否转成整数，否则按字符串写入 `lpEncodeString`；若给的是 `eleint` 则直接 `memcpy` 整数编码。更新：仅当动作不是纯 `LP_REPLACE`（即真插入）时元素计数 +1、删除时 -1；`LP_REPLACE` 的替换不改计数。

## 一次操作里数据怎么变



### 一次 lpReplace 把短串改成整数

设 listpack 有一条目 "123"：编码头是 6 位长度 3 的字符串头、三个字节的 '1''2''3'、一个 1 字节的 backlen（值为 4）。现在 `lpReplace(lp, &p, "42", 2)`：进入 `lpInsert`，`elestr="42"`，`size=2`，`where=LP_REPLACE`，`newp=&p`。`lpEncodeGetType("42", 2, intenc, &enclen)` 发现它能表示为一个整数，于是整数编码写入临时缓冲 `intenc`，`enctype=LP_ENCODING_INT`，`eleint` 指向 `intenc`，`enclen` 为整数编码后的长度（如 42 用 7 位无符号 1 字节，`enclen=1`）。`backlen_size = lpEncodeBacklen(backlen, enclen)` 得 1。`old_listpack_bytes` 是原总长；`replaced_len` 算成旧条目（4 字节编码部分 + 1 字节 backlen = 5）长度。`new_listpack_bytes = old + 1 + 1 - 5 = old - 3`，小于旧的且不超过 `UINT32_MAX`。由于变小，**先** `memmove(dst+1+1, dst+5, old_listpack_bytes - poff - 5)` 把后面的条目和 EOF 往前挪 3 字节，**再** `lp_realloc(lp, new_listpack_bytes)` 释放尾部。然后 `*newp = lp + poff`（更新调用方的游标），写入整数编码的字节与 backlen；因为 `where == LP_REPLACE` 且不是删除，头部元素计数不变；`lpSetTotalBytes(lp, new_listpack_bytes)`；返回新的 `lp` 指针。原来的 "123" 字符串不复存在——它被编码成了 7 位无符号整数 42。

### 一次 lpAppend 追加后与一次 lpDelete 之后

**追加。** lpAppend 取 `eofptr = lp + lpGetTotalBytes(lp) - 1`（指向 0xFF）。`lpInsert(lp, "abc", NULL, 3, eofptr, LP_BEFORE, NULL)`：编码为 6 位短字符串（头 1 字节 + 数据 3 字节，enclen 4），backlen 为 1（值为 4）。`replaced_len` 为 0（BEFORE）。`new_bytes = old + 4 + 1`。若分配器给的空间够就不 realloc；`memmove(dst+5, dst, old_bytes - poff)` 把原本在这一位置的 EOF（1 字节）往后挪到新末尾；写入条目与他自己的 backlen；`num_elements+1`；`lpSetTotalBytes` 写回；EOF 仍在新总长-1 处。**删除。** `lpDelete(lp, p, &newp)`：`delete=1`，`where=LP_REPLACE`，enclen=0、backlen_size=0；`replaced_len` 是旧条目总长（编码+backlen）；`new_bytes = old - replaced_len`；`memmove(dst, dst + replaced_len, old - poff - replaced_len)` 把后面的条目与 EOF 统一的左移覆盖旧条目；若变小则 `lp_realloc` 收缩；`*newp = dst`，如果 `dst[0] == LP_EOF`（删的是最后一条）则 `*newp = NULL`；`num_elements - 1`；写回总长。列表末尾的 EOF 在左移后依然正确。

### 替换、批量与合并

`lpReplace` 传入的 `p` 是被替换条目的地址，内部调 `lpInsert(lp, s, NULL, slen, *p, LP_REPLACE, p)`，既返回新 listpack 也把 `*p` 更新到替换后新条目所在的位置（在同一偏移，除非没搬家）。`lpAppendInteger` 走 `lpInsertInteger`，避免走文本再解析的往返。`lpBatchAppend`：一次调用 `lpBatchInsert` 把一批 `listpackEntry` 追加到 EOF 前，比多次 `lpAppend` 省去多次 realloc。`lpDeleteRange(lp, index, num)`：先把 index 转成条目指针，再 `lpDeleteRangeWithEntry` 从该位置连续删 num 个——字节搬家只做一次。`lpMerge(first, second)`：把第二个 listpack 的条目合并到第一个末尾；递归地，较小的一侧会被拆开，最终用一次连续的拷贝把两个块拼成一个（并在必要时 realloc）。这些批操作共同点是尽量减少对底层的单条修改次数——每次 `lpInsert` 都可能 realloc 与 memmove。

## 边界与常见误解

1. **「listpack 采用和 ziplist 一样的 prevlen」——不是同一个东西。** ziplist 的 prevlen 是前一条目的总长度，会让增删触发后续条目的级联修改；listpack 的 backlen 是本条目编码头加数据的长度，反向退一步只需看本条记录，别的条目不受影响。但插入删除之后的 `memmove` 仍然存在。
2. **「头部元素数永远可信」——不可信。** 只有 16 位；超过 `LP_HDR_NUMELE_UNKNOWN` 后 `lpLength` 退化为全扫描（`lpFirst` + `lpNext` 数到底），数出来的值若又低于 65535 会回写头部。
3. **「`lpGet` 返回的字符串指针可以长期持有」——不能。** 它指向 listpack 内部；任何修改引发的 `realloc` 或 `memmove` 都会让它失效。且 `intbuf` 为 NULL 时整数编码返回 NULL、值放在 `*count`；要给整数渲染文本必须传 `intbuf`。
4. **「`lpReplace` 不会改动调用方的指针」——会。** 它在成功提交后把 `*p` 更新为 `newp`（新 listpack 中的同位置）；调用方如果不保存也可能指向已丢弃的旧块。
5. **「`LP_AFTER` 需要单独实现」——不需要。** 函数先把 `p = lpSkip(p)` 再当作 `LP_BEFORE` 处理；实现只需处理「插到前面」与「替换当前」两种。
6. **「删除会被当作负数个元素的插入」——概念上是零长替换。** 删除把 `where` 强制为 `LP_REPLACE`、`enclen=0`、`backlen_size=0`，之后照「替换」的路径 `memmove`：后续元素向前覆盖。
7. **「listpack 可以无限大」——受 32 位总长限制。** `new_listpack_bytes > UINT32_MAX` 时 `lpInsert` 返回 NULL，写入失败。

## 关键取舍


**源码事实：** listpack 是单块连续内存，头部 6 字节，尾部 `0xFF` 结束标记。**源码事实：** 条目由编码头、数据、反向长度三段组成，反向长度按 1 到 5 字节变长编码。**源码事实：** 元素个数只有 16 位，溢出后 `lpLength` 退化为全扫描并会顺手回写头部。**源码事实：** 所有修改都收敛到 `lpInsert` 一个原语，`LP_AFTER` 被归一化成 `LP_BEFORE`。**源码事实：** `lpGet` 返回的是内部指针，`intbuf` 非空时整数会被渲染成字符串。**源码事实：** 新总长超过 `UINT32_MAX` 时 `lpInsert` 返回 NULL。

**架构推论：** 用「每条目冗余反向长度」换来双向 O(1) 遍历，代价是每条目多占 1 到 5 字节，并且**插入或删除会让被改动位置之后所有条目的反向长度失效**，需要级联修正——这正是 listpack 复杂度的主要来源。**架构推论：** 「所有修改走一个原语」把 4 种操作（追加 / 插入 / 替换 / 删除）压成 2 种内存动作（插到前面 / 替换当前），大幅减少了需要单独验证的路径数；代价是这个原语的参数组合多（元素指针两个、长度、游标、位置语义、位置回填），调用者容易传错——源码专门留了一段 `#if 0` 的检测代码，说明这条路径历史上确实出过「忘记接收新指针」的 bug。**架构推论：** 「长度装不下就返回 NULL」是把格式本身的 32 位限制暴露成错误，而不是静默截断——这是正确的取舍，但对调用方是硬约束。主核若要复用 listpack 式紧凑编码，需要注意它**完全不适合并发写**：整个结构是一块连续内存，任何插入都要 `memmove` 后半段，这在主核的多写者模型下会与行锁粒度直接冲突——主核更适合「每元素独立分配 + 目录数组」的形态，把紧凑性让给只读快照与不可变数据。AI 侧若把向量或文档片段塞进 listpack，要意识到任何一次写入都要搬动后半段数据，向量集合频繁更新时这会成为主要开销。

### 单块连续内存的代价

listpack 的优点显而易见——一块内存、无指针、缓存局部性好、每元素仅比数据多几个字节。代价是所有变更都是 O(后续字节数) 的 `memmove`：在头部插入一个条目要搬动整个 listpack。由于它只用于「小」容器（阈值由 `hash-max-listpack-entries`、`zset-max-listpack-entries` 等配置控制，超过就转哈希表/跳表），这个代价被限制在可接受范围。这和 ziplist 的教训相通：紧凑编码让读取快、省内存，但写入需要挪动大段数据；选择紧凑还是通用结构，是空间/读性能与写成本之间的权衡。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/listpack.c` | `lpInsert` | 唯一的修改原语：处理插入 / 替换 / 删除三种语义，负责编码、反向长度、搬移与头部更新 |
| `src/listpack.c` | `lpAppend` | 在结束标记之前追加元素，是 `lpInsert` 的封装 |
| `src/listpack.c` | `lpGet` | 按条目指针取值：整数回填到出参、字符串返回内部指针，或统一渲染进调用方缓冲 |
| `src/listpack.c` | `lpGetValue` | 取值封装：字符串回填长度并返回内部指针，整数回填到 `lval` 并返回 NULL |
| `src/listpack.c` | `lpReplace` | 替换当前条目并同步更新调用方游标 |
| `src/listpack.c` | `lpDelete` | 删除当前条目，并把右边相邻条目的指针回传给调用方 |

### 符号与文件对应

- `src/listpack.c`：`lpNew`（224）、`lpFree`、`lpNext`（523）、`lpPrev`（568）、`lpFirst`（600）、`lpLast`（609）、`lpLength`（619）、`lpGet`（855）、`lpGetWithSize`（674）、`lpGetValue`（864）、`lpGetIntegerValue`（880）、`lpNewWithEntries`（1348）、`lpInsertInteger`（1383）、`lpPrepend`（1392）、`lpAppend`（1408）、`lpAppendInteger`（1415）、`lpBatchAppend`（1429）、`lpReplace`（1438）、`lpReplaceInteger`（1446）、`lpDelete`（1454）、`lpDeleteRangeWithEntry`（1459）、`lpDeleteRange`（1498）、`lpBatchDelete`（1528）、`lpMerge`（1589）、`lpDup`（1671）、`lpBytes`（1679）、`lpSeek`（1701）、`lpValidateFirst`/`lpValidateNext`、`lpInsert`（1039）。
- 调用方：哈希/有序集合/集合的紧凑编码实现（`t_hash.c`、`t_zset.c`、`t_set.c`）、`quicklist.c`（节点数据块）、`rdb.c`（旧 ziplist 转换后的载体）。

## 参考


- [Redis 源码：listpack.c](https://github.com/redis/redis/blob/unstable/src/listpack.c)
- [Redis 源码：listpack.h](https://github.com/redis/redis/blob/unstable/src/listpack.h)
- [listpack 格式规范](https://github.com/antirez/listpack)
- [Redis 文档：数据类型（Hash）](https://redis.io/docs/latest/develop/data-types/hashes/)

- [Redis 源码：src/listpack.c（布局、lpInsert 与 lpGet）](https://github.com/redis/redis/blob/unstable/src/listpack.c)
- [Redis 文档：紧凑编码与 listpack 阈值配置](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)
- [Redis 源码：src/listpack.h（对外接口）](https://github.com/redis/redis/blob/unstable/src/listpack.h)

## 与主核 / AI 的关系

listpack 对主核的价值主要在**只读快照与不可变数据**上：把一批定长或短变长字段压进一块连续内存，既省指针开销又让顺序扫描极快，这正是「训练样本清单」「模型元数据表」「一次推理的输入打包」这类场景需要的。但它的**插入要搬动后半段**这一条决定了它不能做主核的可变主存储——主核的多模态记录是并发写入的，任何一次更新都会把整块结构挪一遍。

主核真正值得借鉴的是**「把格式本身的容量上限暴露成显式失败」**这条纪律：listpack 的长度字段只有 32 位，装不下时 `lpInsert` 返回 NULL 而不是静默截断；主核的页格式、段格式、向量块格式都应有同等的显式失败路径，否则溢出会在很后面才以难以定位的方式爆掉。

另一条是**「内部指针的失效范围要写进契约」**：listpack 的所有读接口都返回内部地址，任何写操作之后全部失效。这在单线程里靠「重新赋回指针」就能兜住，在主核的并发模型下必须换成不可变快照或引用计数 + 写时复制。AI 侧则要注意一个具体的坑：把向量塞进 listpack 后**任何一次追加都会让之前取出的指针失效**，若调用方缓存了元素指针再回头使用，读到的可能是被覆盖的数据——这类 bug 在小集合下几乎不出现，只有元素变多触发 `memmove` 后才会显形。
