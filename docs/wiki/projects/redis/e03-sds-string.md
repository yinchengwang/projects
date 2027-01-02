---
project: redis
feature: sds-string
page_type: feature
schema_version: 2
refs:
  - path: src/sds.c
    symbols: [sdsnewlen, sdsMakeRoomFor, sdsRemoveFreeSpace, sdscatlen]
---

# 动态字符串

<figure class="wiki-viz" data-viz="redis-e03-sds-string" data-kind="flow-chart" data-title="# 动态字符串"></figure>

## 一句话职责

sds 是 Redis 内部统一的字符串表示：在 `char *` 之前塞一段变长头部，把「长度」和「已分配容量」一起带在身上，于是取长度是 O(1)、追加不会算出目标大小、扩容可以按增长因子摊平。

## 先讲个场景

sds 是 Redis 中所有字符串值的载体：键名、字符串值、协议缓冲、AOF 缓冲、日志里拼出来的字符串……都是一个 sds。它看起来就是一个 `char *` 指针——直接可以当 C 字符串传给 `printf`——但它**指向的是内容的第一个字节，头部在它前面**。头部里放着这个字符串的长度和已分配的容量，所以取长度是 O(1) 而不必 `strlen`；追加前可以先看还有没有空余，没有才去扩容，因此追加不会每次都重新分配和拷贝。长度只有几个字节时用最窄的头部，长一点换成宽头部；极端短的串（不到 32 字节）头部只有 1 个字节，连长度都塞在同一字节里。头部紧挨内容的那个字节还带有类型号，以及 5 个留给用户用的标志位。sds 的接口是 `sdsnewlen`/`sdsMakeRoomFor`/`sdscatlen`/`sdsResize`/`sdsRemoveFreeSpace`/`sdsfree` 这一组——它们是按「先看空间、再决定是否扩容」的约定设计的，与 C 的裸字符串完全不同。

## 数据结构长什么样





### 五种头部

`src/sds.h` 里五个 packed 结构：
- `sdshdr5 { unsigned char flags; char buf[]; }`：只有 1 字节头，`flags` 高 5 位是长度（低 3 位是类型号 0）。注释说它实际不使用、直接访问 flags 字节。
- `sdshdr8 { uint8_t len; uint8_t alloc; unsigned char flags; }`：三字节头，`alloc` 注释「excluding the header and null terminator」。
- `sdshdr16 { uint16_t len; uint16_t alloc; unsigned char flags; }`、`sdshdr32`（uint32_t）、`sdshdr64`（uint64_t）依次加宽 `len` 与 `alloc`。

`flags` 字节：低 3 位是类型（`SDS_TYPE_MASK=7`，`SDS_TYPE_BITS=3`），其余 5 位未用于类型的部分可作 aux 位。`sdsType(s)` 读 `s[-1] & 7`；`SDS_TYPE_5_LEN(s)` 读 `s[-1] >> 3`。`sdsHdrSize(type)` 给出各类型头长。`SDS_HDR(T, s)` 反推头指针。`SDS_MAX_PREALLOC` 为 `1024*1024`。

### 几个头部字段各自的含义与读法

`len` 是**已用字节数**（字符串的逻辑长度），不含头与结尾空字节；`alloc` 是**已分配的可存放字节数**（不含头与结尾的 `\0`），可用空间 `sdsavail(s) = alloc - len`。读取都是通过 `SDS_HDR(T, s)` 把 `s` 往前推头部大小得到头指针，再返字段：
```
sdshdr8  *sh = SDS_HDR(8, s);   len = sh->len;   alloc = sh->alloc;
```
`sdshdr16` 及以上的 `len`/`alloc` 与 `flags` 在 packed 结构里不是自然对齐的——`sdshdr16` 是 2+2+1=5 字节，`sdshdr32` 是 4+4+1=9 字节，`sdshdr64` 是 17 字节。`sdshdr8` 是 3 字节。`sdsHdrSize(type)` 给出这些常量：TYPE_5 的 1、8 的 3、16 的 5、32 的 9、64 的 17。`sdsAllocPtr(s)` 用 `s - sdsHdrSize(s[-1] & SDS_TYPE_MASK)` 回到分配起点。`sdslen`、`sdsavail`、`sdsalloc` 在 `sds.h` 里是按 `sdsType(s)` 的 switch 写的内联函数（小型字符串用窄字段读）。

### 一个实际的 sdshdr8 字符串摆在内存里

设一个字符串内容为「hello」（五个字节），创建时用 `sdsnewlen("hello", 5)`：长度 5 小于 32，本可选 TYPE_5，但非空串确实会用 TYPE_5 的 1 字节头（flags 高 5 位存 5、低 3 位为 0），整个分配是 1+5+1=7 字节；若内容长度是 40 字节，则用 TYPE_8：`len=40`、`alloc=40`（创建时不预留多余）、`flags=1`（类型号 1），共 3+40+1 字节，`s` 指向第 4 个字节开始的内容区。`s[-1]` 是 flags，`s[-2]` 是 alloc，`s[-3]` 是 len。追加时 `alloc` 被改大——例如把 40 字节串追加 50 字节后经贪心扩容到了 `newlen = (40+50)*2 = 180`，若仍用 TYPE_8，则 `alloc` 写成实际可用的 `bufsize - 3 - 1`（可能大于 180，取决于分配器多给的空间），之后 `sdsavail = alloc - len`。这些字节都在同一块连续分配里。

### 宽度与内容长度的关系

一个 sds 在内存中的头部宽度由长度决定：内容不足 32 字节时可选 `sdshdr5`（头 1 字节）；32 到约 250 字节用 `sdshdr8`（头 3 字节）；约 251 到 65.5 千字节用 `sdshdr16`（头 5 字节）；再大到 4GB 以下用 `sdshdr32`（头 9 字节）；超大才用 `sdshdr64`（头 17 字节）。后四种头部字段顺序都是 `len`、`alloc`、`flags`，区别只是前两个字段的整数宽度。`sdshdr5` 只有一个 `flags` 字节，该字节低 3 位是类型码 0、高 5 位存长度，所以它最多表达 31 字节的串，而且不能记录分配多余容量。`sdsHdrSize(type)` 对应的头长分别是 1、3、5、9、17。判断类型只需看内容前的那个字节 `flags` 的低三位。

### 键名与键值在 kvobj 里的内嵌 sds

除了独立分配的 sds，键空间里的键值对象 `kvobj` 还可以把键名（和小字符串值）的 sds 直接嵌在对象结构之后：`object.h` 的布局注释给出的是 `serverObject | kvbits | sdshdr5 "mykey"\0 | sdshdr8 "myvalue"\0`。这些内嵌 sds 同样以 `flags` 标识头部类型、以 `len` 记长度，只是分配与释放随 `kvobj` 一起（不单独 `sdsfree`）。`kvBits` 里记着内嵌键所用的 sds 头类型（`key_sds_type` 2 位，只可能是 SDS_TYPE_5 到 32，键不会超过 4GB）。这类 sds 指针同样满足「头部在内容之前」的约定，所以 `sdslen` 之类的内联函数照常可用。

## 机制是什么



一个 sds 指针指向的是**字符串内容的第一个字节**，头部在它前面。`src/sds.h` 定义了五种头部类型 `SDS_TYPE_5` / `SDS_TYPE_8` / `SDS_TYPE_16` / `SDS_TYPE_32` / `SDS_TYPE_64`，各自对应不同宽度的 `len` 与 `alloc` 字段；类型号存在紧贴内容前的那一个 `flags` 字节里（`sdsType(s)` 读 `s[-1]` 的低 3 位，`SDS_TYPE_BITS` 是 3）。`sdshdr8` 的布局是 `uint8_t len`、`uint8_t alloc`、`unsigned char flags`，`sdshdr16/32/64` 同理只是把前两个字段加宽，注释写明 `alloc` 是「excluding the header and null terminator」。

`sdshdr5` 只有 1 个字节的 `flags`，其中高 5 位直接存长度（`SDS_TYPE_5_LEN(s)` 取 `s[-1] >> SDS_TYPE_BITS`）。`src/sds.h` 的注释写明「sdshdr5 is never used, we just access the flags byte directly」——它的字段布局只是留作文档。

`flags` 字节里除类型号外的 5 个空闲位被当作「用户数据位」：`sdsSetAuxBit` / `sdsGetAuxBit` 可以往里塞标志位，注释说明用途是「special uses like immutable SDS embedded in other structures」，并警告**自动扩容会丢失这些位**。

类型的选择由 `sdsReqType(string_size)` 决定：长度小于 `1<<5` 用 TYPE_5；不超过 `(1<<8) - sizeof(struct sdshdr8) - 1` 用 TYPE_8；不超过 `(1<<16) - sizeof(struct sdshdr16) - 1` 用 TYPE_16；64 位 long 的平台上再依次是 TYPE_32 与 TYPE_64。注意阈值里减去了头部大小——`src/sds.c` 的注释解释原因：以前只按逻辑长度选类型、忽略头部大小，会导致 `alloc` 字段被截断，与真实缓冲区大小不一致。

本页只讲 sds 自身的分配、扩容与收缩。字符串在 Redis 对象里的编码是 D 组；底层分配器的实现是 e07。

### 为什么要头部里放长度与容量

C 字符串不记录长度：取长度要扫描到 `\0`，追加要先找结尾、再分配足够大的新缓冲、拷贝原内容。sds 把长度与已分配容量都放在头里：`sdslen` 读一个字段，`sdscatlen` 先 `sdsMakeRoomFor` 检查 `avail`（`alloc - len`）够不够，不够才分配并按贪心策略多扩一些。于是「多次追加」在大多数情况下变成几次纯 `memcpy`，只在跨越容量时重新分配。字符串也是二进制安全的：长度决定内容边界，中间可以夹 `\0`。所有这些对调用方都是透明的——一个 sds 变量仍然是一个 `char*`。

### 头部类型与 `s[-1]` 的布局

`sds` 的头部结构是 packed 的：字段之间没有填充字节，因此头部大小就是各字段宽度之和。`sdshdr8` 依次是 `len`(1)、`alloc`(1)、`flags`(1)，`buf[]` 紧接其后；`s` 指向 `buf`。因此 `s[-1]` 正是 `flags`，`sdsType(s)` 只要读这一个字节——这使类型判断是 O(1) 的而且不需要在调用点传递类型。其他类型的头部只是前两个字段更宽，`flags` 始终紧贴 `buf` 之前。`sdshdr5` 没有 `len`/`alloc` 字段：它的唯一字节既存类型（低 3 位 0）又存长度（高 5 位，最大 31），所以无法记录剩余容量——这解释了它只在极短且不再增长的串上使用，以及为什么扩容时遇到 TYPE_5 要升到 TYPE_8。头部的 aux 位（`flags` 的 5 个高位）在 TYPE_5 上被长度占了，所以 `sdsSetAuxBit` 对 TYPE_5 直接返回。

## 怎么实现的


**创建：`sdsnewlen` → `_sdsnewlen`。** `sdsnewlen(init, initlen)` 调 `_sdsnewlen(init, initlen, 0)`（第三个参数 `trymalloc` 为 0 表示分配失败即 panic）；`sdstrynewlen` 则是 `trymalloc = 1` 的版本，分配失败返回 NULL。

`_sdsnewlen` 的步骤：

1. `type = sdsReqType(initlen)`；若 `type == SDS_TYPE_5 && initlen == 0`，改成 TYPE_8。源码注释写明原因：「Empty strings are usually created in order to append. Use type 8 since type 5 is not good at this.」——TYPE_5 记不住剩余空间，每次追加都得先扩容。
2. `hdrlen = sdsHdrSize(type)`；做溢出检查（`initlen + hdrlen + 1 <= initlen` 即为溢出）。
3. `s_malloc_usable(hdrlen + initlen + 1, &bufsize)` 一次性把**头部 + 内容 + 结尾空字节**申请下来。
4. `adjustTypeIfNeeded(&type, &hdrlen, bufsize)`：若实际可用字节数 `bufsize - hdrlen - 1` 超过了当前类型能表达的上限（`sdsTypeMaxSize`），就按真实可用大小重选类型并更新头部长度。注释解释触发条件：jemalloc 之类分配器可能返回比请求更大的缓冲区，导致 `alloc` 字段与真实缓冲区不匹配、浪费内存并带来不一致。
5. `sdsnewplacement(sh, bufsize, type, init, initlen)` 完成初始化——它相当于 C++ 的 placement new：按类型写好 `len` 与 `alloc`，`init` 为 NULL 时把内容清零，为 `SDS_NOINIT` 时完全不碰内容，否则 `memcpy` 进去，最后在 `s[initlen]` 写一个结尾空字节。

**扩容：`sdsMakeRoomFor` → `_sdsMakeRoomFor(s, addlen, greedy)`。** `sdsMakeRoomFor` 传 `greedy = 1`；`sdsMakeRoomForNonGreedy` 传 0。函数体：

1. `avail = sdsavail(s)`；`avail >= addlen` 就直接返回原串，什么都不做。
2. `reqlen = newlen = len + addlen`，并断言 `newlen > len` 以捕捉 size_t 溢出。
3. **贪心增长**：`greedy == 1` 时，若 `newlen < SDS_MAX_PREALLOC`（`src/sds.h` 里定义为 `1024*1024`，即 1MB）就 `newlen *= 2`，否则 `newlen += SDS_MAX_PREALLOC`。注释把这两种情况的理由写在一起：「When greedy is 1, enlarge more than needed, to avoid need for future reallocs on incremental growth. When greedy is 0, enlarge just enough so that there's free space for 'addlen'.」
4. `type = sdsReqType(newlen)`；若算出 TYPE_5 就改成 TYPE_8，注释写明：「Don't use type 5: the user is appending to the string and type 5 is not able to remember empty space, so sdsMakeRoomFor() must be called at every appending operation.」
5. **头部长度变了就不能 realloc**：`use_realloc = (oldtype == type)`。类型相同走 `s_realloc_usable(sh, hdrlen + newlen + 1, &bufsize, NULL)`，地址可能整体搬家；若 `adjustTypeIfNeeded` 又改了类型，还要 `memmove` 把内容挪到新的头部长度之后，并重写 `s[-1] = type` 与长度。类型不同则只能 `s_malloc_usable` + `memcpy` + `s_free(sh)`，注释写明「Since the header size changes, need to move the string forward, and can't use realloc」。
6. 最后 `usable = bufsize - hdrlen - 1`，`sdssetalloc(s, usable)`。

**收缩：`sdsRemoveFreeSpace(s, would_regrow)` → `sdsResize(s, sdslen(s), would_regrow)`。** `sdsResize` 的行为：

- `sdsalloc(s) == size` 就立刻返回原串。
- `size < len` 时把 `len` 截到 `size`（数据被截断）。
- `type = sdsReqType(size)`；若 `would_regrow` 为真且类型是 TYPE_5，改成 TYPE_8，注释写明「Don't use type 5, it is not good for strings that are expected to grow back.」——`would_regrow` 这个参数就是给「马上还要往里写」的调用方留的提示。
- `use_realloc = (oldtype == type || (type < oldtype && type > SDS_TYPE_8))`：同类型、或降级但仍高于 TYPE_8 时走 realloc，否则重新分配。走 realloc 时还有一个 jemalloc 专属优化：源码先算 `alloc_already_optimal = (je_nallocx(newlen, 0) == bufsize)`，注释解释「We aim to avoid calling realloc() when using Jemalloc if there is no change in the allocation size, as it incurs a cost even if the allocation size stays the same.」——分配尺寸没变就不调 realloc。
- 收尾 `s[len] = 0`、`sdssetlen(s, len)`、`sdssetalloc(s, newsize)`。源码注释特别说明：「The sdsAlloc size will be set to the requested size regardless of the actual allocation size, this is done in order to avoid repeated calls to this function when the caller detects that it has excess space.」——**记账按请求值走，不按实际分配值走**，这样调用方看到「还有富余」就不会反复来调。

**追加：`sdscatlen(s, t, len)`。** 取 `curlen = sdslen(s)`，先 `s = sdsMakeRoomFor(s, len)`（分配失败返回 NULL），再 `memcpy(s + curlen, t, len)`，`sdssetlen(s, curlen + len)`，最后写 `s[curlen + len] = '\0'`。整个过程**没有中间的拷贝缓冲**——这是 sds 相对「C 字符串 + 预估容量」的核心差别。

**释放。** `sdsfree` 对 TYPE_5 走 `s_free(sdsAllocPtr(s))`，其余类型走 `s_free_with_size(sdsAllocPtr(s), sdsAllocSize(s))`。源码注释解释了为什么 TYPE_5 要区别对待：「TYPE_5 has no alloc field so sdsAllocSize() returns the requested size which may not match the actual allocation, so not suitable for s_free_with_size().」

**真实 caller。**

- `sdsnewlen` 的真实调用方遍布全仓，代表性的有：`src/networking.c` 用 `sdsnewlen(SDS_NOINIT, c->bulklen+2)` 预分配批量字符串的读取缓冲、`src/aof.c` 用它预分配 AOF 命令缓冲、`src/config.c` 读配置文件、`src/eval.c` 算脚本的 SHA1、`src/acl.c` 存用户名、`src/cluster_legacy.c` 存节点 ID。`init` 传 `SDS_NOINIT` 的用法（`src/aof.c`、`src/networking.c`、`src/cluster.c`、`src/config.c`、`src/bitroar.c`）是「只申请空间、内容自己填」，省掉一次 memcpy；传 NULL 的用法（`src/bitops.c`、`src/hyperloglog.c`、`src/evict.c`）是「申请并清零」。
- `sdsMakeRoomFor` 的真实调用方：`src/networking.c` 的查询缓冲（`c->querybuf = sdsMakeRoomFor(c->querybuf, readlen)`）、`src/replication.c` 的复制缓冲、`src/rio.c` 的连接输出缓冲、`src/tracking.c` 拼装客户端追踪失效消息。
- `sdsRemoveFreeSpace` 的真实调用方：`src/server.c` 的 `clientsCronResizeQueryBuffer`（`c->querybuf = sdsRemoveFreeSpace(c->querybuf, 1)`，因为查询缓冲马上还要继续写）、`src/networking.c` 收缩命令参数数组（`argv[j] = sdsRemoveFreeSpace(argv[j], 0)`）、`src/object.c` 收缩字符串对象（`o->ptr = sdsRemoveFreeSpace(o->ptr, 0)`）、`src/module.c` 收缩模块 key。
- `sdscatlen` 的真实调用方：`src/t_string.c` 的 APPEND 命令、`src/tracking.c` 拼装失效消息协议、`src/server.c` 生成 INFO 文本、`src/sentinel.c`、`src/script_lua.c`。

**退化与回退路径。**

- **类型 5 是「省空间但不能追加」的退化形态。** `sdsavail` 对 TYPE_5 恒返回 0，`_sdsMakeRoomFor` 永远不选 TYPE_5，`sdsResize` 在 `would_regrow` 为真时也避开 TYPE_5。所以 TYPE_5 只可能出现在「长度 1 到 31 的新建字符串」上，一旦要追加就必须先升级成 TYPE_8。
- **分配失败有两条路。** `sdsnewlen` 走的是 panic 路径（`trymalloc = 0`），失败直接终止进程；`sdstrynewlen` 返回 NULL。`_sdsMakeRoomFor` 在 realloc 或 malloc 失败时返回 NULL，调用方必须检查——`sdscatlen` 就是 `if (s == NULL) return NULL`。
- **头部类型被迫升级时的搬移。** `adjustTypeIfNeeded` 在分配器给了更大的缓冲区时会把类型往上抬，这就要求把内容整体后移。`_sdsMakeRoomFor` 的 realloc 分支用 `memmove` 处理，`sdsResize` 的非 realloc 分支用 `memcpy` 处理——两者都用 `len + 1` 作为拷贝长度，**结尾空字节一起搬**，所以搬完不需要额外补写。
- **辅助位会丢。** `flags` 字节里的 5 个用户位在头部被重写时就消失——`adjustTypeIfNeeded` 改类型时 `s[-1] = type` 直接覆盖，`sdsResize` 走 realloc 且类型变化时同样覆盖。`src/sds.h` 的注释已提前警告「The aux bits are lost if the SDS is auto-resized」。
- **收缩会截断数据。** `sdsResize` 里 `if (size < len) len = size;`——把 size 传小就是截断，没有任何保护。

### 类型变化的处理：头在内容之前

由于头部紧贴在内容前面，分配地址是 `s - hdrlen`；不同的头部类型有不同的尺寸，类型变化时内容在分配块里的偏移就变了。`_sdsMakeRoomFor` 于是只有「新类型与旧类型相同」时才用 `s_realloc_usable`（分配器负责可能的重定位）；类型升级时分配新的更大块（`s_malloc_usable`），`memcpy` 内容到新头之后，释放旧块，再把 `s` 设为 `newsh + hdrlen`。`s_realloc_usable` 之后还有一次 `adjustTypeIfNeeded`：分配器（jemalloc）可能给出比请求更大的可用字节，导致所选类型表达不了 `alloc` 而被截断，此时改用更大类型的头部并 `memmove` 内容、重写 `s[-1]`。`_sdsnewlen` 同样在分配后调用它。`sdsResize` 收缩的 realloc 条件更宽松：同类型，或「降级但新类型仍宽于 TYPE_8」——降一点点时头长差异不大，可用 realloc；若降到 TYPE_8 或 TYPE_5 头长差太多就重新分配。`sdsfree` 依 `sdsType(s)` 决定是否带大小调 `s_free_with_size`。

## 一次操作里数据怎么变




### 一次 sdscatlen 的扩容与写入

设 `s` 是一个 `sdshdr8` 的 sds，`len = 200`、`alloc = 255`（可用 55），现在 `sdscatlen(s, "x", 30)`。`sdsMakeRoomFor(s, 30)`：`avail = alloc - len = 55 >= 30`，于是直接返回原 `s`，什么都不分配——然后 `memcpy(s + 200, "x", 30)`、`sdssetlen(s, 230)`、`s[230] = '\0'`。若是追加 100 字节：`avail=55 < 100`，`newlen = 200+100 = 300 >= SDS_MAX_PREALLOC`？不，300 < 1MB，所以贪心成 300*2 = 600；`sdsReqType(600)` 得 TYPE_16（> 255 - 头长），`oldtype` 是 TYPE_8，头长从 3 变 5——类型不同不能用 `realloc`，于是 `s_malloc_usable(5 + 600 + 1)` 分配新块，`memcpy` 新内容头部之后的位置，`s_free(sh)` 释放旧块，新 `s = newsh + hdrlen`；`s[-1] = type`、`sdssetlen(s, 200)`、`sdssetalloc(s, bufsize - hdrlen - 1)`。返回的指针变了，调用方必须把返回的 `s` 存回。之后的写入 `memcpy` 到 `s+200`，`len` 变 300，写 `\0`。若 `s` 本来长 1.5MB、再追加 10 字节：`newlen = 1.5MB+10 >= 1MB`，于是新长度是 `newlen + 1MB`——线性增长，而不是翻倍。

### 指针在扩容后变了，老指针不能再用

续上一屏的 `sdscatlen`：TYPE_8 的 s 追加 100 字节时，`_sdsMakeRoomFor` 走「类型不同」分支，即分新块、拷内容、`s_free(sh)`、返回新的 `s = newsh + 5`。调用方的局部变量 `s` 必须被赋值为返回的新指针；若它仍拿着旧指针去做 `memcpy`，就是在 UAF 写已释放内存上。同理，在返回值上 `sdssetlen` 记 300、`sdsavail = alloc - 300`。若类型没有变化（同为 TYPE_16 的串继续追加），走的是 `s_realloc_usable`：即使 realloc 把块搬到新地址，返回的 `s` 也已被更新为 `newsh + hdrlen`，调用方同样要用返回值。一次「追加 → 扩容 → 写内容」的顺序是：先 `sdsMakeRoomFor(s, addlen)` 得到可能新的 `s`，再 `memcpy(s + curlen, t, addlen)`，再设置新长度与 `s[curlen + addlen] = '\0'`——中间没有第二块缓冲区，字符串始终只占一块连续内存。

### 一次 sdsResize 收缩后的状态

设一个由 TYPE_16 承载的 sds，`len=1000`、`alloc=8000`（早先大幅贪心扩过）。因为空闲太多被调用 `sdsRemoveFreeSpace(s, 0)`：它转成 `sdsResize(s, 1000, 0)`。`sdsalloc(s) != 1000`，继续；`size=1000 >= len=1000` 不截断；`sdsReqType(1000)` 得 TYPE_16（> 255 阈值），与 `oldtype` 相同，`use_realloc = 1`；在 jemalloc 上先算 `je_nallocx(oldhdrlen+1000+1, 0)` 是否等于旧的 `bufsize`——若相等就不调 realloc，不搬内存；否则 `s_realloc_usable` 缩到请求大小。收尾 `s[1000]='\0'`、`sdssetlen(s, 1000)`、`sdssetalloc(s, newsize)`——这里 `newsize = bufsize - oldhdrlen - 1` 仍来自分配器返回的实际可用，但注释强调 `sdssetalloc` 的语义是「按请求值记」，让调用方看到 alloc 恰等于请求后就不会反复调用收缩。下一次追加超过 0 字节时，`avail` 极小，`sdsMakeRoomFor` 会按贪心规则再次把 `newlen` 翻倍。若收缩的对象是很快还要追加的，调用方会传 `would_regrow=1`，使 `sdsReqType` 哪怕算出 TYPE_5 也会被换成 TYPE_8。

### 一次 sdsResize 收缩后的状态（续）

`sdssetalloc(s, newsize)` 之后，`sdsavail(s)` 就是 `newsize - 1000`，接近 0。下一次调用方若再追加哪怕一个字节，`avail >= addlen` 不成立，`_sdsMakeRoomFor` 会走贪心分支：`reqlen = 1000 + 1`，小于 1MB 所以 `newlen = 2002`，`sdsReqType(2002)` 仍是 TYPE_16（`2002 <= 65535 - 5 - 1`），与旧类型相同，于是 `s_realloc_usable` 扩到 `5 + 2002 + 1`；如果分配器返回的地址变了，函数用 `newsh + hdrlen` 重新算出 `s` 并返回。调用方拿到新指针后 `memcpy` 这一字节、设置 `len = 1001`、写 `s[1001] = '\0'`。如果这次调用方传的是 `sdsMakeRoomForNonGreedy(s, 1)`，则 `newlen` 保持在 `1001`，只在空间不够时精确地扩到够用，不预留翻倍。若这个字符串后来被全部追加到超过 65530 字节，`sdsReqType` 算出 TYPE_32，头长从 5 变 9——`use_realloc` 为假，改走 `s_malloc_usable` 新块、`memcpy` 内容、`s_free` 旧块，`s` 指向新块的 `newsh + 9`，同时 `s[-1] = SDS_TYPE_32`。

## 边界与常见误解


1. **「可以 `free(s)`」——不行。** `s` 指向内容而非分配起点；释放要用 `sdsfree(s)`（它经 `sdsAllocPtr(s)` 回到头之前的分配地址）。
2. **「`sdsalloc(s)` 总是等于实际分配可用大小」——不一定。** `sdsMakeRoomFor` 里记的是 `bufsize - hdrlen - 1`（真实可用）；而 `sdsResize` 的注释明说：`sdsAlloc size` 会被设为**请求的**大小，而非实际分配大小，以免调用方误以为有富余而反复来缩。
3. **「手工写的 `sdsMakeRoomFor` 先扩再拷」——函数本身不看内容。** 它只保证 `addlen` 字节的空间可用；实际写入由调用方（如 `sdscatlen`）做。
4. **「贪心扩容在超过 1MB 后仍翻倍」——不。** `newlen >= SDS_MAX_PREALLOC` 时只 `+= SDS_MAX_PREALLOC`，避免一次要过多内存。
5. **「空串用 TYPE_5」——不。** `_sdsnewlen` 里 `type == SDS_TYPE_5 && initlen == 0` 改成 TYPE_8：空串通常马上要追加，而 TYPE_5 记不住空余容量。
6. **「TYPE_5 的 `sdsAllocSize` 可靠」——不可靠。** 它只按长度算请求大小，`sdsfree` 因此对 TYPE_5 用不带大小的 `s_free`，而不是 `s_free_with_size`。
7. **「sds 中间不能有 `\0`」——可以。** 二进制安全：长度存在头里，结尾的 `\0` 只是为兼容 C 字符串接口。
8. **「用户位（aux bits）会跟着 sds 走下去」——不会。** 头部注释警告自动扩容可能丢失这些位：类型变化时重新分配，新头只写类型位。

10. **「`sdsResize` 只用于缩小」——也可用于放大。** 它接受任意 `size`；`size < len` 时会把长度截到 `size`（数据被截断）。`sdsRemoveFreeSpace` 只是传入当前长度的特例。

## 关键取舍


**源码事实：** 长度与容量存在头部里，`sdslen` 是 O(1)，尾部永远带一个空字节。**源码事实：** 五种头部类型按长度与真实可用容量选取，阈值扣除了头部大小。**源码事实：** 贪心扩容在 1MB 以下翻倍、1MB 以上加 1MB。**源码事实：** TYPE_5 没有 `alloc` 字段、可用空间恒为 0，因此不能用于追加。**源码事实：** `sdsResize` 把 `alloc` 记成请求值而非实际分配值。**源码事实：** `flags` 字节有 5 个用户位，扩容会丢。

**架构推论：** 把长度放进头部，让「取长度」从 O(n) 变成 O(1)，代价是每个字符串多付 1 到 16 字节的头部，以及 `sds *` 指针在扩容后可能失效——Redis 用「所有会改长度的函数都返回新指针」这条纪律来兜住，调用方必须重新赋回。**架构推论：** 头部类型随长度变化，意味着同一段代码要处理 5 种布局；Redis 用 `SDS_HDR_VAR` 宏把分支集中到头部的 switch 里，换来的是调用侧代码不必关心类型。**架构推论：** 「记账按请求值」与「分配器可能给更大缓冲」这两条组合起来，说明 sds 的 `alloc` 是**可用性上界**而不是**精确占用量**——这对精确的内存统计是不利的，Redis 因此另有 `zmalloc` 层面的记账（e07）。**架构推论：** 贪心扩容用「翻倍」换摊还次数，用「加 1MB」换大字符串不再反复搬——两段式增长律是典型的空间时间折中，代价是短命的字符串可能浪费接近一半的分配空间。主核若要复用这套字符串表示，要特别注意**并发写者下指针失效**这条纪律会变成数据竞争：Redis 是单线程所以「返回新指针、由调用方重新赋回」是安全的，主核必须改用不可变字符串 + 引用计数，或者在锁内完成更新。

### 贪心扩容的切换点

`newlen < 1MB` 时翻倍，达到 1MB 后改为每次加 1MB。翻倍在字符串还小时让增量追加的分摊成本接近常数，避免每次追加都重新分配；但字符串大起来之后翻倍会让内存占用翻倍，于是改成线性增长——代价是大的追加可能更频繁地触发重分配，换来内存上限更可预期。`sdsMakeRoomForNonGreedy` 给需要精确控制的调用方一个「只扩够用」的变体。`sdsResize` 的 `would_regrow` 同理：如果一个串马上还要长回去，就不要缩得太小（特别不要退回 TYPE_5——它记不住容量，追加时又要整块重分配）。

### 类型选择的边界：为什么减去头大小

`sdshdr8` 的 `len` 与 `alloc` 只能表达 0 到 255。如果选择类型时只看内容长度等于 255 就选 TYPE_8，`alloc` 还要装下「头与结束符之外可用字节数」，分配器还可能多给一些，于是实际可用可能超过 255、写进 `alloc` 字段就被截断。因此阈值里的长度要扣掉头（`sizeof(struct sdshdr8)`）和结尾的 `\0`；再加上 `adjustTypeIfNeeded` 用分配器返回的真实大小再校正一次，双保险。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/sds.c` | `sdsnewlen` | 创建入口：选头部类型、申请「头部 + 内容 + 空字节」，并按真实可用容量校正类型 |
| `src/sds.c` | `sdsMakeRoomFor` | 扩容入口：保证尾部至少有指定长度的空间，贪心增长并处理头部类型变化带来的搬移 |
| `src/sds.c` | `sdsRemoveFreeSpace` | 收缩入口：把分配收紧到当前长度，`would_regrow` 提示调用方是否还会继续写入 |
| `src/sds.c` | `sdscatlen` | 追加入口：先保证容量再直接拷贝，无中间缓冲 |

### 符号与文件对应

- `src/sds.h`：`sds`、`sdshdr5/8/16/32/64`、`SDS_TYPE_*`、`SDS_TYPE_MASK`、`SDS_TYPE_BITS`、`SDS_MAX_PREALLOC`、`SDS_NOINIT`、`sdsType`、`sdslen`、`sdsavail`、`sdsalloc`、`sdsAllocPtr`、`sdsSetAuxBit`、`sdsGetAuxBit`。
- `src/sds.c`：`sdsReqType`（33）、`sdsTypeMaxSize`（45）、`adjustTypeIfNeeded`（75）、`_sdsnewlen`（98）、`sdsnewplacement`（139）、`sdsnewlen`、`sdstrynewlen`、`sdsfree`（221）、`_sdsMakeRoomFor`（278）、`sdsMakeRoomFor`（341）、`sdsMakeRoomForNonGreedy`（346）、`sdsRemoveFreeSpace`（356）、`sdsResize`（369）、`sdscatlen`。
- 常见调用方：`src/networking.c`（读协议时的输入缓冲）、`src/aof.c`（AOF 命令缓冲）、`src/config.c`、`src/eval.c`、`src/acl.c`。

### 相关常量

`SDS_TYPE_MASK` 是 7（三位）；`SDS_TYPE_BITS` 是 3；`SDS_NOINIT` 是全局字符串指针（`extern const char *SDS_NOINIT`），传给创建函数表示不触碰内容。`SDS_MAX_PREALLOC` 为 `1024*1024`。`SDS_TYPE_5` 对应值 0、`SDS_TYPE_8` 为 1、`SDS_TYPE_16` 为 2、`SDS_TYPE_32` 为 3、`SDS_TYPE_64` 为 4。`sdsnewplacement` 在 `sds.c` 约 139 行，按类型写 `len` 与 `alloc`、处理 `init` 的三种取值（NULL 清零、SDS_NOINIT 不碰、其他 memcpy）并写结尾 `\0`。`sdsnewlen` 在约 195 行（包装 `_sdsnewlen(..., 0)`），`sdstrynewlen` 在约 199 行（`trymalloc = 1`）。

## 参考



- [Redis 源码：sds.c](https://github.com/redis/redis/blob/unstable/src/sds.c)
- [Redis 源码：sds.h](https://github.com/redis/redis/blob/unstable/src/sds.h)
- [Redis 文档：数据类型（String）](https://redis.io/docs/latest/develop/data-types/strings/)

- [Redis 源码：src/sds.h（头部结构与类型常量）](https://github.com/redis/redis/blob/unstable/src/sds.h)
- [Redis 源码：src/sds.c（_sdsnewlen / _sdsMakeRoomFor / sdsResize）](https://github.com/redis/redis/blob/unstable/src/sds.c)

- [Redis 源码：src/sds.c 的 adjustTypeIfNeeded 与 sdsnewplacement](https://github.com/redis/redis/blob/unstable/src/sds.c)
- [Redis 源码：src/sds.h 的 sdsSetAuxBit / sdsGetAuxBit](https://github.com/redis/redis/blob/unstable/src/sds.h)
- [Redis 文档：内存优化中的字符串与 SDS 说明](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/)

## 与主核 / AI 的关系

sds 值得主核直接借鉴的是**「长度随字符串一起走」这条最朴素的原则**：它把 `strlen` 从热路径上彻底移除，并且让「追加」变成一次 memcpy 而不是「估算容量 + 可能失败」。主核的多模态记录里字段值经常是变长的（文本、元数据、向量二进制块），用长度前缀而不是空字节结尾来定界，能同时拿到「二进制安全」与「O(1) 取长度」。

另一条值得带走的是**「所有改变长度的操作返回新指针，由调用方重新赋回」**这条纪律——在单线程里它足以防止悬垂引用；主核是多写者引擎，同样的纪律必须配上加锁或写时复制，否则「重新赋回」本身就是一个竞态窗口。

不可照搬的是**「头部类型随长度分档」**：它让短字符串省下头部，也让所有访问都要过一遍 switch；主核的字段长度分布通常不如 Redis 那样集中（小 key 多、字段短），用单一长度前缀（固定 4 或 8 字节）通常更简单也更快。

AI 侧若把 prompt、上下文片段或向量元数据塞进 Redis 字符串，要留意 sds 的**扩容是按指针返回的**：批量拼接时若把中间结果存进容器而不重新赋回指针，就会在第一次扩容后留下悬垂指针——这类 bug 在小数据量下不出现，只有当字符串跨过 1MB 阈值或触发头部类型升级时才会显形。
