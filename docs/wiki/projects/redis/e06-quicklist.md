---
project: redis
feature: quicklist
page_type: feature
schema_version: 2
refs:
  - path: src/quicklist.c
    symbols: [quicklistPush, quicklistCreate, quicklistDelIndex, quicklistReplaceAtIndex]
---

# quicklist 分片链表

<figure class="wiki-viz" data-viz="redis-e06-quicklist" data-kind="flow-chart" data-title="# quicklist 分片链表"></figure>

## 一句话职责

quicklist 把一长串元素切成若干个 listpack 分片、用双向链表串起来：既拿到了 listpack 的紧凑编码，又拿到了链表式的 O(1) 两端插入与删除，还能在分片之间做合并来控制碎片。

## 先讲个场景

一个 Redis 列表可能有一百万个元素。如果每个元素都单独分配一个节点，链表指针与节点头的开销会压过数据本身；如果全塞进一个连续数组，那么在中间插入或删除就要搬动整个数组。quicklist 取两者之间：把一个列表切成若干**分片**，每个分片是一条双向链表的节点（`quicklistNode`），节点里装的是一块紧凑的 listpack，最多几十 KB。这样既保住了链表的头部与尾部操作是常数时间，又让大多数元素处在一块连续内存里、按字节紧挨着存放。分片多大由一个叫 `fill` 的配置项决定：给正数就是「每个 listpack 最多多少元素」；给负数是「每个 listpack 最多占多少字节」（-1 到 -5 分别对应 4K、8K 到 64K），默认是 -2 即 8K。特别大的元素（超过约 8KB）不进 listpack，单独占一个「纯数据」节点。另外可选的压缩（LZF）只压链表中段：因为列表最常被访问的是头尾两端，让靠近两端的若干节点保持未压缩，压缩深度之外的中间节点才压。

## 数据结构长什么样



### quicklist 与 quicklistNode

`quicklist`（64 位下 40 字节）：`quicklistNode *head, *tail`、`unsigned long count`（全部元素总数）、`len`（节点数）、`size_t alloc_size`（总分配字节，按分配器的 usable 大小记账）、`signed int fill : QL_FILL_BITS`、`unsigned int compress : QL_COMP_BITS`、`bookmark_count : QL_BM_BITS`、以及尾部的柔性数组 `quicklistBookmark bookmarks[]`（书签可选，用 realloc 扩展）。`quicklistNode`（32 字节）：`prev`/`next`、`unsigned char *entry`（数据区指针：listpack 或 `quicklistLZF` 或 PLAIN 裸字节）、`size_t sz`（**未压缩时**的 entry 字节数）、`count : 16`（本节点元素数）、`encoding : 2`（RAW=1 或 LZF=2）、`container : 2`（PLAIN=1 或 PACKED=2）、`recompress : 1`、`attempted_compress : 1`、`dont_compress : 1`、`extra : 9`。PLAIN 节点 `count` 恒为 1。`quicklistLZF` 是紧跟在 `entry` 开头的 `{ size_t sz; char compressed[]; }`：`sz` 是压缩后字节数，原始大小仍在 `node->sz` 里。

### fill、常量与上限

`optimization_level[] = {4096, 8192, 16384, 32768, 65536}`：`fill` 为 `-1..-5` 时查表得到字节上限（数组注释说再大就会超过 listpack 16 位计数字段的安全范围）。`quicklistSetFill` 把 `fill` 钳在 `[-5, FILL_MAX]`，`FILL_MAX = (1<<(QL_FILL_BITS-1))-1`（64 位下 16 位、有符号，32767）。`SIZE_SAFETY_LIMIT`=8192、`SIZE_ESTIMATE_OVERHEAD`=8（估算新元素增长的保守余量）、`MIN_COMPRESS_BYTES`=48（小于此不压缩）、`MIN_COMPRESS_IMPROVE`=8（压缩收益不到 8 字节放弃）。`quicklistNodeLimit(fill, &size, &count)` 根据 `fill` 给 `size` 或 `count` 其中一个赋值。

### quicklistNode 位域与大小

`quicklistNode` 在 64 位平台上恰好 32 字节：两个指针（`prev`、`next`）16 字节，`entry` 指针 8 字节，`sz` 8 字节，再加一个 32 位字的位置放 `count : 16`、`encoding : 2`、`container : 2`、`recompress : 1`、`attempted_compress : 1`、`dont_compress : 1`、`extra : 9`。头文件注释说明了三个字段的取值范围：`count` 最多 65536（因为 listpack 最大 65k，真实计数小于 32k）；`encoding` 2 位，RAW=1、LZF=2；`container` 2 位，PLAIN=1、PACKED=2。`quicklist` 在 64 位平台上 40 字节，其中 `fill` 是 `signed int : QL_FILL_BITS`（64 位平台 16 位、32 位平台 14 位），`compress` 是 `unsigned int : QL_COMP_BITS`（16 位/14 位），`bookmark_count` 占 4 位，后面是柔性数组 `quicklistBookmark bookmarks[]`。书签是给「记录列表某个位置、后面按书签访问」这种测试或内部用途用的，每个书签存一个名字与一个指向节点的指针；`quicklistSetFill` 把 16 位 fill 钳到 `FILL_MAX = 32767`，`quicklistNodeNegFillLimit` 索引不到时也钳到最后一级。

### 宏与访问器

`QL_NODE_IS_PLAIN(node)` 判断 `node->container == PLAIN`；`quicklistNodeIsCompressed(node)` 判断 `encoding == LZF`；`QL_NODE_IS_MERGED` 等宏是测试辅助。`quicklistNodeUpdateSz(node)` 把 `node->sz = lpBytes(node->entry)`（对 PACKED 节点）；`quicklistUpdateAllocSize(ql, old_sz, new_sz)` 用 `ql->alloc_size -= old_sz; ql->alloc_size += new_sz` 记账。`quicklistGetLzf(node, &data)` 从 `quicklistLZF` 头里取出压缩数据和长度，供 RDB 持久化与复制使用。

### 一个具体列表的分片样子

假设 `list-max-listpack-size = -2`（8KB 字节上限）、`list-compress-depth = 0`（不压缩）。对一个新键执行 `RPUSH k a b c ...` 共 4000 个 4 字节字符串：前几个分片每个大约装到 8KB 就新建一个节点，`head` 指向第一个，`tail` 指向最后新建的一个，`len` 等于分片数（约 3~4 个），`count` 等于 4000。`alloc_size` 累加了 quicklist 本身 40 字节、每个节点 32 字节、每个节点 `zmalloc` 的 listpack 可用字节、每个 PLAIN 节点的裸数据分配。每个 PACKED 节点的 `entry` 指向一块 listpack 内存：6 字节头（总长 4 字节、元素数 2 字节）+ 若干条目（每个条目 = 编码头 + 数据 + 反向长度）+ 1 字节 `0xFF`；节点 `sz = lpBytes(entry)`。若之后某个元素是 100KB 的大值，`isLargeElement` 为真，它单独成为一个 PLAIN 节点，插入到 `tail` 之后：`container = PLAIN`、`count = 1`、`sz = 100000`、`entry = zmalloc(100000)` 直接存字节，`len` 加一、`count` 加一。若再设 `list-compress-depth = 1`，中间节点（非头非尾且 `sz >= 48` 且压缩收益 ≥ 8）的 `entry` 变成 `quicklistLZF{size_t sz; char compressed[]}`，`encoding = LZF`，节点 `sz` 仍是未压缩长度；头尾两个节点保持 `RAW`。

## 机制是什么


**结构是「链表 + 分片」两层。** quicklist 本身只有 `head` / `tail` 两个指针、`len`（分片数）、`count`（元素总数）、`alloc_size`（占用字节）、`fill`、`compress` 几个字段。每个分片是一个 `quicklistNode`，持有 `entry` 指针、`sz`（字节数）、`count`（元素数）、`prev` / `next`、`container` 与 `encoding`。

分片有两种**容器**：`QUICKLIST_NODE_CONTAINER_PACKED`（内容是一整个 listpack，元素可以是数字或字符串）与 `QUICKLIST_NODE_CONTAINER_PLAIN`（内容是单个大对象的裸字节，元素数恒为 1）。**编码**有两种：`QUICKLIST_NODE_ENCODING_RAW`（未压缩）与 `QUICKLIST_NODE_ENCODING_LZF`（LZF 压缩过）。

**`fill` 决定分片何时切分。** `fill >= 0` 时它是**元素个数**上限；`fill < 0` 时它是**字节上限**，具体数值查 `optimization_level[]`——这个数组是 `{4096, 8192, 16384, 32768, 65536}`，注释写明最大只能是 64k，原因是「the largest possible limit is 64k so that the 16-bit count field of the listpack can't overflow」。`fill = -1` 对应 4KB、`-2` 对应 8KB、`-3` 对应 16KB、`-4` 对应 32KB、`-5` 对应 64KB。

**大元素单独成片。** `SIZE_SAFETY_LIMIT` 是 8192：超过这个尺寸的元素不塞进 listpack，而是独占一个 PLAIN 分片。

**压缩深度决定压哪些分片。** `compress` 是「距两端的深度」：深度为 0 表示完全不压缩；深度为 1 表示只有中间的（既不是头也不是尾的）分片才压缩；深度越大越靠近两端也会被压。头尾分片**永远不压缩**——源码里到处是 `assert(node->prev && node->next)` 这样的断言来保证这一点。

本页只讲分片链表这一层。分片内部的紧凑编码是 e05；列表命令的语义是 f02。

### 为什么要「链表 + 分片」

单一大 listpack 的中间插入/删除要搬动其后所有字节，元素多时是 O(n)；每个元素一个节点的普通双向链表又为每个元素付出两个指针加节点头的开销，且缓存不友好。quicklist 把两者取中：链表让头尾操作 O(1) 且插入删除只发生在局部节点；每个节点是一块 listpack，元素挨着存、节点级内存紧凑（相对每元素一个节点省下约 40 字节/元素），大多数在节点内的操作是在几十 KB 内 `memmove`。列表的访问模式通常集中在头尾，`compress` 深度让两端节点保持未压缩（可直接读写），中间的冷节点才用 LZF 压缩——压缩时先尝试，不可压缩或收益太小就放弃。`PLAIN` 节点则是为了不让一个超大元素把整节点撑爆：超过阈值的元素整个放一个裸数据节点，`count=1`。

## 怎么实现的


**创建：`quicklistCreate()`。** 用 `zmalloc_usable` 分配结构体并同时拿到实际可用字节数；`head = tail = NULL`、`len = 0`、`count = 0`、`alloc_size = 实际可用字节`、`compress = 0`、`fill = -2`、`bookmark_count = 0`。`quicklistNew(fill, compress)` 是「创建 + 设参数」的组合。

**参数钳制。** `quicklistSetFill` 把 fill 钳在 `FILL_MAX`（`(1 << (QL_FILL_BITS-1))-1`）与 -5 之间——上界受 listpack 的 16 位元素计数限制，下界 -5 对应 `optimization_level` 的最后一级 64KB。`quicklistSetCompressDepth` 把 compress 钳在 0 与 `COMPRESS_MAX`（`(1 << QL_COMP_BITS)-1`）之间，负数一律归 0。

**上限计算：`quicklistNodeLimit(fill, &size, &count)`。** 默认 `size = SIZE_MAX`、`count = UINT_MAX`；`fill >= 0` 时只给 `count` 赋值（`fill == 0` 时特殊处理成 1，注释写「Ensure that one node have at least one entry」），`fill < 0` 时只给 `size` 赋值成 `quicklistNodeNegFillLimit(fill)`。

`quicklistNodeNegFillLimit(fill)` 用 `offset = (-fill) - 1` 去索引 `optimization_level`，超出数组范围就钳到最后一级。

**能不能塞进去：`_quicklistNodeAllowInsert`。** 三道否决：节点为空、节点是 PLAIN、或者这个元素本身是大元素——都直接返回 0。否则估算 `new_sz = node->sz + sz + SIZE_ESTIMATE_OVERHEAD`（`SIZE_ESTIMATE_OVERHEAD` 是 8，源码注释解释这是**故意高估**：「We prefer an overestimation, which would at worse lead to a few bytes below the lowest limit of 4k」），再交给 `quicklistNodeExceedsLimit` 判断。

`quicklistNodeExceedsLimit` 的判定顺序值得注意：**先看字节上限，再看元素数上限**。如果这次是字节上限模式，就只比字节；如果是元素数模式，则先检查字节有没有突破 `SIZE_SAFETY_LIMIT`（突破也算超限，源码注释说「which is safe, see comments next to optimization_level and SIZE_SAFETY_LIMIT」），再比元素数。

**能不能合并：`_quicklistNodeAllowMerge(a, b, fill)`。** PLAIN 节点不参与合并；估算的合并后大小是 `a->sz + b->sz - 7`——源码注释解释这个 7：「approximate merged listpack size (- 7 to remove one listpack header/trailer, see LP_HDR_SIZE and LP_EOF)」，即两个 listpack 合并后省掉一份头部与结束标记。

**写入：`quicklistPush(quicklist, value, sz, where)`。** 它先做两个断言：「The head and tail should never be compressed (we don't attempt to decompress them)」——`quicklist->head->encoding != QUICKLIST_NODE_ENCODING_LZF`、`quicklist->tail->encoding != QUICKLIST_NODE_ENCODING_LZF`。然后按 `where` 分派到 `quicklistPushHead` / `quicklistPushTail`。

`quicklistPushTail` 的三条路径：

1. **大元素**：`__quicklistInsertPlainNode(quicklist, quicklist->tail, value, sz, 1)`——插一个 PLAIN 分片到尾部，返回 1。
2. **尾分片还能装**：`quicklist->tail->entry = lpAppend(quicklist->tail->entry, value, sz)`，然后 `quicklistNodeUpdateSz` 重算分片字节数、`quicklistUpdateAllocSize` 更新总占用。
3. **尾分片装不下**：新建一个分片，`node->entry = lpAppend(lpNew(0), value, sz)`，再 `_quicklistInsertNodeAfter` 挂到链表尾部。

两条路径最后都会 `quicklist->count++` 与 `quicklist->tail->count++`，返回值是「新分片是否被创建」（对比 `orig_tail != quicklist->tail`）。

**删除：`quicklistDelIndex(quicklist, node, p)`。** 函数的注释先声明了一条前提：「quicklistDelIndex() *requires* uncompressed nodes because you already had to get *p from an uncompressed node somewhere.」然后：

- 若是 PLAIN 分片，直接 `__quicklistDelNode` 删掉整个分片，返回 1。
- 否则 `node->entry = lpDelete(node->entry, *p, p)`（**`p` 是进出参**——`lpDelete` 会把被删元素的右邻位置写回来），更新分片大小与总占用，`node->count--`；若分片被删空则 `__quicklistDelNode` 删掉该分片。
- 最后 `quicklist->count--`，返回值表示「整个分片是否被删除」。

调用方 `quicklistDelEntry` 拿到这个返回值后修正迭代器：注释写明「after delete, the zi is now invalid for any future usage」，并把 `iter->current` 指向被删分片的前驱或后继、`iter->offset` 相应调整；源码还留下了一段说明为什么某些情况下 offset 不需要动：「[1, 2, 3] => delete offset 1 => [1, 3]: next element still offset 1」。

**替换：`quicklistReplaceAtIndex(quicklist, index, data, sz)`。** 它先 `quicklistInitIteratorEntryAtIdx` 定位到目标下标，定位成功就调 `quicklistReplaceEntry` 并返回 1，失败返回 0。

`quicklistReplaceEntry` 的分支是本页最复杂的部分：

1. **常规路径**：分片不是 PLAIN、新元素不是大元素、且 `lpReplace` 成功——直接替换 listpack 里的元素，更新分片大小与总占用，然后 `quicklistCompress` 重新评估压缩。
2. **PLAIN 分片且新元素仍是大元素**：`zfree` 旧数据、`zmalloc(sz)` 新分配、`memcpy` 进去、更新大小。
3. **PLAIN 分片但新元素变小**：走 `quicklistInsertAfter` 插入新元素，再 `__quicklistDelNode` 删掉整个旧 PLAIN 分片。
4. **节点已满或新元素是大元素**：先把 `node->dont_compress = 1`（注释「Prevent compression in __quicklistInsertNode()」），若目标不在分片末尾则用 `_quicklistSplitNode` **拆分**分片；建一个新分片插到原分片之后，若拆过则再把拆出的那半插到新分片之后，`quicklist->count++`；最后删掉被替换的旧元素，再 `_quicklistMergeNodes` **合并**回去。源码注释解释了为什么合并后还要再调 `quicklistCompress`：「We can't know if the current node and its sibling nodes are correctly compressed, and we don't know if they are within the range of compress depth」。

无论走哪条分支，最后都 `resetIterator(iter)`——注释写明「we reset iterator to forbid use of iterator after insert」。

**压缩：`__quicklistCompressNode`。** 三道门槛：节点带 `dont_compress` 标志就跳过；`assert(node->prev && node->next)` 保证既不是头也不是尾；`node->sz < MIN_COMPRESS_BYTES`（48 字节）不压——注释写「Don't bother compressing small values」。压缩用 LZF，若 `lzf_compress` 返回 0（数据不可压缩）或压缩后大小满足 `lzf->sz + MIN_COMPRESS_IMPROVE >= node->sz`（`MIN_COMPRESS_IMPROVE` 是 8）就放弃——**压缩收益不到 8 字节就不值得**。

压缩深度的控制在 `__quicklistCompress` 里：从头尾各走 `compress` 步，深度内的节点不压，深度外的才压。函数开头有两道早退：`quicklist->len == 0` 直接返回；`!quicklistAllowsCompression(quicklist) || quicklist->len < (unsigned int)(quicklist->compress * 2)` 直接返回——注释解释：「If length is less than our compress depth (from both sides), we can't compress anything.」

**真实 caller。**

- **列表命令。** `src/t_list.c` 用 `quicklistNew(server.list_max_listpack_size, server.list_compress_depth)` 建对象；`LPUSH` / `RPUSH` 走 `quicklistPush(subject->ptr, buf, strlen(buf), pos)`；`LSET` 走 `quicklistReplaceAtIndex(ql, index, vstr, vlen)`。
- **配置项。** `src/config.c` 里 `list-max-listpack-size`（别名 `list-max-ziplist-size`，默认值 -2）与 `list-compress-depth`（默认值 0）决定 `fill` 与 `compress`。这两个配置项都是 `MODIFIABLE_CONFIG`，运行时可以改。
- **持久化。** `src/rdb.c` 用 `quicklistNew(server.list_max_listpack_size, ...)` 建列表，并把每个分片按容器类型分别存成 listpack 或 plain node。
- **对象层。** `src/object.c` 的 `createQuicklistObject(fill, compress)` 调 `quicklistNew` 并把编码标成 `OBJ_ENCODING_QUICKLIST`。

**退化与回退路径。**

- **压缩失败的回退是「保持原样」。** LZF 压缩失败或收益不足时 `__quicklistCompressNode` 返回 0，节点保持 `QUICKLIST_NODE_ENCODING_RAW`——数据无损，只是没省下空间。
- **解压失败是有专门返回码的异常路径。** `__quicklistDecompressNode` 里 `lzf_decompress2(...) == 0` 时注释写「Someone requested decompress, but we can't decompress. Not good.」，它释放临时缓冲并返回 0。
- **头尾不能压是硬约束。** `quicklistPush` 与 `__quicklistCompressNode` 都有断言保证头尾不是 LZF 编码；`__quicklistCompress` 开头还断言 `quicklist->head->recompress == 0 && quicklist->tail->recompress == 0`——**头尾永远保持解压状态**，代价是最新的数据不享受压缩收益。
- **删除要求分片已解压。** `quicklistDelIndex` 的注释明确要求传入的是未压缩分片，因为元素指针本来就只能从未压缩分片里取到。
- **分片数太少时压缩深度不生效。** `quicklist->len < compress * 2` 时整条链都不压缩——一个只有 1 个分片的 quicklist 无论 `compress` 设多大都不会被压缩。
- **元素计数溢出由 `fill` 钳制来防。** `quicklistSetFill` 的上界 `FILL_MAX` 就是为了让单分片的元素数不撞上 listpack 的 16 位计数上限；`optimization_level` 最大 64k 也是同一个理由。

### 压缩与解压的触发

`quicklistDecompressNodeForUse(ql, node)`：若节点是 LZF，`__quicklistDecompressNode` 用 `lzf_decompress2` 解到新分配的 `node->sz` 字节缓冲，`entry` 换成它，`encoding=RAW`，并设 `recompress=1`（标记「用完后应立即恢复压缩」）。`__quicklistCompress` 的规则：从头尾各数 `compress` 个节点，把它们解压（`quicklistDecompressNode`），再把越过深度后的第一个节点压缩（`quicklistCompressNode`）；若被访问的 `node` 不在深度内就压缩它。`__quicklistCompressNode` 里先检查 `dont_compress`、断言非头非尾、`sz < MIN_COMPRESS_BYTES` 则跳过；`lzf_compress(node->entry, node->sz, lzf->compressed, node->sz)` 返回压缩后大小，0 表示不可压缩、`sz + MIN_COMPRESS_IMPROVE >= node->sz` 表示收益不够——都放弃并保持 RAW。压缩成功则 `zrealloc` 缩到实际压缩后大小、`zfree` 原始 listpack、`entry` 指向 `quicklistLZF`、`encoding=LZF`，并更新 `alloc_size`（新 = `sizeof(*lzf) + lzf->sz`，旧 = `node->sz`）。解压失败（数据损坏）返回 0，节点保持压缩状态。

## 一次操作里数据怎么变



### 一次 RPUSH 落到尾节点

`RPUSH k "v"`：`t_list.c` 的 `pushGenericCommand` 先 `lookupKeyWrite` 或（键不存在时）`createQuicklistObject(server.list_max_listpack_size, server.list_compress_depth)` 得到一个 quicklist，然后对每个值调 `quicklistPush(ql, value, sz, LIST_TAIL)`。`quicklistPush` 先断言 `tail` 不是 LZF 压缩态；`quicklistPushTail(ql, v, sz)`：若 `isLargeElement(sz, fill)` 为真（比如 sz 超过 8KB），建一个 PLAIN 节点、`zmalloc(sz)` 拷入数据、`_quicklistInsertNodeAfter(ql, ql->tail, node)`，返回 1。否则看 `_quicklistNodeAllowInsert(ql->tail, fill, sz)`：它估算 `new_sz = tail->sz + sz + 8`、`new_count = tail->count + 1`，调 `quicklistNodeExceedsLimit(fill, new_sz, new_count)`——`fill<0` 时只比 `new_sz` 与字节上限，`fill>=0` 时先确认 `new_sz` 不超 `SIZE_SAFETY_LIMIT` 再比元素数。允许的话 `tail->entry = lpAppend(tail->entry, value, sz)`（listpack 自己的 realloc/memmove 在这里），`quicklistNodeUpdateSz` 把 `sz = lpBytes(entry)` 刷新，`quicklistUpdateAllocSize` 用新旧差调 `alloc_size`，最后 `ql->count++`、`tail->count++`。不允许的话新建一个 `quicklistNode`（默认 container=PACKED、encoding=RAW），`node->entry = lpAppend(lpNew(0), value, sz)`，挂到尾部设 `new->prev = tail; tail->next = new; ql->tail = new; ql->len++`；`alloc_size` 加上新节点的分配。返回值告诉调用方是否新建了节点。

### 一次 LPOP 从中间节点删到空

设列表共有 5 个分片，第 3 个分片里只有 1 个元素，对它执行 `LPOP`：`t_list.c` 的 `popGenericCommand` 取到 `quicklistGetIteratorAtIdx(ql, LIST_HEAD, 0)` 拿到头部元素（或 `LPOP key count` 走 `quicklistPop` 系列）。`quicklistDelIndex(ql, node, &p)`：节点是 PACKED 且未压缩，调 `lpDelete(node->entry, p, &p)`，listpack 内部走 `lpInsert(..., NULL, NULL, 0, ...)` 的替换路径——`enclen=0`、`backlen_size=0`，`replaced_len` 是被删条目的整条长度，`memmove` 把右边条目连同 EOF 左移，必要时 `lp_realloc` 收缩，元素计数减一，总长写回头部。返回后 `quicklistNodeUpdateSz` 把 `sz` 刷成新的 `lpBytes`，`quicklistUpdateAllocSize(ql, 新sz, 旧sz)` 调整占用。紧接着 `node->count--` 为 0：`__quicklistDelNode(ql, node)` 摘链、`ql->len--`、`ql->count -= node->count`、按编码归还 `alloc_size`、`zfree(entry)` 与 `zfree(node)`，最后 `quicklist->count--`。如果调用方用的是 `quicklistDelEntry(iter, entry)`，它在删除前把 `prev`/`next` 记下，删完后 `iter->zi = NULL`，并把 `iter->current` 指向被删节点的前驱或后继（按迭代方向决定）、`offset` 设为 `0` 或 `-1`，使下一次 `quicklistNext` 从不存在的 `zi` 重新 `lpSeek` 定位。

### 一次 LSET 替换但新值变成大元素

`LSET k 5 <100KB 的字符串>`：`quicklistReplaceAtIndex` 用 `quicklistInitIteratorEntryAtIdx` 定位到第 5 个元素的所在节点与 listpack 内位置（`entry.zi`）。`quicklistReplaceEntry(iter, entry, data, sz)` 发现新 `sz` 是 `isLargeElement` 为真，于是走「节点已满或新元素是大元素」分支：先设 `node->dont_compress = 1`（防止 `__quicklistInsertNode` 之后立刻被压缩），若被替换元素不在节点末尾则 `_quicklistSplitNode(node, entry.zi）` 把节点拆成前后两半，新建一个节点（container=PLAIN、encoding=RAW、count=1、entry=`zmalloc(sz)` 拷入新值）插到原节点之后，`quicklist->count++`；随后把被替换的旧元素从原节点 `lpDelete` 掉；最后调 `__quicklistMergeNodes(quicklist, ...)` 检查相邻节点能否合并回去（`_quicklistNodeAllowMerge` 用 `a->sz + b->sz - 7` 估算）。结束时按 `quicklistCompress` 重新评估各节点，旧节点的 `dont_compress` 若不再必要会被清除。再看一个相反的过程：替换一个 PLAIN 节点（大值）里唯一的元素为普通小值——`quicklistReplaceEntry` 的第三条分支调 `quicklistInsertAfter` 插入小的新元素（进相邻节点或建新节点），然后 `__quicklistDelNode` 删掉旧的 PLAIN 节点，节点总数与 `count` 都随之变化。

## 边界与常见误解


1. **「大元素也会塞进 listpack」——不会。** `isLargeElement`（`fill>=0` 时是 `sz > SIZE_SAFETY_LIMIT=8192`；`fill<0` 时是超过对应字节上限）的元素走 `__quicklistInsertPlainNode` 独占一个 PLAIN 节点。
2. **「头尾节点也会被压缩」——不会。** `__quicklistCompressNode` 里有 `assert(node->prev && node->next)`；`quicklistPush` 也断言头尾不是 LZF 压缩态。
3. **「压缩失败会丢失数据」——不会。** LZF 压缩返回 0 或收益不足（`lzf->sz + MIN_COMPRESS_IMPROVE >= node->sz`）时直接返回 0，节点保持 RAW。
4. **「`compress` 是总压缩节点数」——不是。** 它是「距两端各保留多少节点不压缩」的深度；`compress=1` 表示只有中间（非头非尾）节点压缩。`__quicklistCompress` 里 `len < compress*2` 时直接返回，什么都不压。
5. **「`fill` 只能是正数」——不是。** 负数表示字节上限（-1..-5 → 4KB..64KB）；`fill == 0` 被特殊处理成 1（保证每节点至少一个元素）。
6. **「删除后保留空节点」——不会。** `quicklistDelIndex` 发现 `node->count == 0` 就 `__quicklistDelNode` 删节点；PLAIN 节点删元素即删整节点。
7. **「`quicklistDelIndex` 要求压缩节点」——相反：** 注释写明它要求未压缩节点（`*p` 得从一个未压缩的 listpack 里取得）；删除前节点必须已解压。

8. **「`quicklistReplaceEntry` 总是原地替换」——不是。** 节点已满（放不下新元素）或新元素是大元素时，它把原节点 `dont_compress=1`、必要时 `_quicklistSplitNode` 拆开、插入新节点、删旧元素，再 `_quicklistMergeNodes` 合并回来；每次都可能重建多个节点。
9. **「`quicklistDelEntry` 之后迭代器可以继续用」——部分可以。** 注释明确写「after delete, the zi is now invalid for any future usage」，必须靠函数修正的 `current` 与 `offset` 重新定位；而 `quicklistReplaceEntry` 所在路径在末尾调 `resetIterator(iter)`，注释说「we reset iterator to forbid use of iterator after insert」——替换后迭代器不可再用。
10. **「`quicklistNodeAllowInsert` 只看元素个数」——两头都看。** `quicklistNodeExceedsLimit` 里字节上限模式只比字节，元素数模式会先检查 `new_sz` 有没有突破 `SIZE_SAFETY_LIMIT`，再比计数，防止按个数配置时产生过大 listpack。
11. **「`fill` 取 -6 会读到数组外」——不会。** `quicklistNodeNegFillLimit` 对超越 `sizeof(optimization_level)` 的索引直接钳到最后一级（65536）。

## 关键取舍


**源码事实：** quicklist 是双向链表套 listpack 分片，两种容器（PACKED / PLAIN）、两种编码（RAW / LZF）。**源码事实：** `fill` 正值按元素数分片、负值按字节分片，字节档位是 4KB 到 64KB 五档。**源码事实：** 超过 8192 字节的元素独占一个 PLAIN 分片。**源码事实：** 头尾分片永不压缩，压缩深度是「距两端的距离」。**源码事实：** 小于 48 字节不压，压缩收益不足 8 字节放弃。**源码事实：** 替换操作可能触发分片拆分与合并。**源码事实：** 合并时估算大小要减 7（一份头部加结束标记）。

**架构推论：** 把「链表」和「紧凑编码」两层叠在一起，用分片切分同时拿到 O(1) 两端操作和低内存开销，代价是**同一份逻辑要在两个层次上各实现一遍**——插入要判断「塞进现有分片还是新开分片」，删除要判断「分片是否被删空」，替换要处理「拆分 + 合并」这一整套。**架构推论：** 「头尾永不压缩」是一条典型的**为常见路径优化**的取舍：头部是最新写入的数据，最可能被立刻读到，解压一次的成本远高于省下的空间。**架构推论：** 用 LZF 这种轻量压缩而不是 zlib，是因为列表元素多是短字符串、需要极快的解压速度；代价是压缩率低，且对不可压缩数据要白付一次扫描成本——所以才有「收益不足 8 字节就放弃」这条阈值。**架构推论：** 「允许 split + merge」让分片尺寸能自我修复，避免长期增删之后留下大量半满的小分片；代价是替换路径的复杂度显著上升，`quicklistReplaceEntry` 有四条分支、跨越了两个层面的操作。主核是多写者引擎，**quicklist 的整套逻辑不可照搬**：它假设整条链在单线程下被独占修改，而主核的列表段必然是并发写的；主核更适合「不可变段 + 段目录」的形态，让分段成为写入时确定的事实，而不是写入后自我修复的结果。AI 侧若把对话历史或上下文块存成 Redis 列表，用 `list-max-listpack-size` 调大分片会省内存但增加复制与 RDB 载入时的搬移量；更实际的风险是 `list-compress-depth` 默认是 0，也就是**默认完全不压缩**——上下文文本通常有相当的可压缩性，调成 1 通常能省下可观空间，代价是读时多一次 LZF 解压。

### 分片大小的旋钮 `fill`

`fill` 的正负是两种语义同一字段：正数按元素个数、负数按字节数（-1 到 -5 映射 4K 到 64K）。默认 -2 即 8K。分片太小则节点多、链表遍历指针多；太大则节点内 `memmove` 的成本高。这是「局部插入成本 vs 每节点开销」之间的平衡点。负数形式的粒度是固定的五个档，不是连续可调；`fill=0` 被特判为 1 以免产生零元素节点。`_quicklistNodeAllowInsert` 的估算里加了 8 字节余量（注释说宁可高估），可能让节点比 4K 下限略小就切分——宁可多分片也不冒超限的风险。

### 压缩的两侧不压

头尾永远不压缩的代价是两端两个节点各自省不下空间；收益是 `RPUSH`/`LPUSH`/`LPOP`/`RPOP` 这些最频繁的操作永远不必解压再压缩。深度之外再向内「冷」的节点才压缩。压缩收益的门槛（不足 8 字节不压）避免了「压了也省不了什么、却留下以后解压成本」。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/quicklist.c` | `quicklistCreate` | 创建空 quicklist，设定默认的 fill、压缩深度与占用记账起点 |
| `src/quicklist.c` | `quicklistPush` | 两端写入入口：校验头尾未压缩后分派到头插 / 尾插 |
| `src/quicklist.c` | `quicklistDelIndex` | 删除指定分片内的指定元素，返回该分片是否被整体删除 |
| `src/quicklist.c` | `quicklistReplaceAtIndex` | 按下标替换元素，内部可能触发分片拆分与合并 |

### 符号与文件对应

- `src/quicklist.h`：`quicklistNode`、`quicklistLZF`、`quicklist`、`quicklistIter`、`quicklistEntry`、`QUICKLIST_NODE_ENCODING_*`、`QUICKLIST_NODE_CONTAINER_*`、`QL_FILL_BITS`、`QL_COMP_BITS`、`QL_BM_BITS`、`quicklistNodeIsCompressed`、`QL_NODE_IS_PLAIN`。
- `src/quicklist.c`：`quicklistCreate`（134）、`quicklistNew`（175）、`quicklistSetFill`（160）、`quicklistSetCompressDepth`（150）、`quicklistCreateNode`（181）、`__quicklistCompressNode`（237）、`__quicklistDecompressNode`（280）、`__quicklistCompress`（333）、`quicklistNodeLimit`（498）、`quicklistNodeExceedsLimit`（514）、`isLargeElement`（534）、`_quicklistNodeAllowInsert`（542）、`_quicklistNodeAllowMerge`（561）、`quicklistPushHead`（611）、`quicklistPushTail`（641）、`_quicklistNodeIsCompressed`、`quicklistDelIndex`（759）、`quicklistDelEntry`（785）、`quicklistReplaceEntry`（815）、`quicklistNext`（1466）、`__quicklistDelNode`（706）、`optimization_level[]`（49）。
- `src/t_list.c`：`pushGenericCommand`、`quicklistNew` 调用；`src/config.c`：`list-max-listpack-size`、`list-compress-depth`；`src/object.c`：`createQuicklistObject`。

## 参考


- [Redis 源码：quicklist.c](https://github.com/redis/redis/blob/unstable/src/quicklist.c)
- [Redis 源码：quicklist.h](https://github.com/redis/redis/blob/unstable/src/quicklist.h)
- [Redis 文档：数据类型（List）](https://redis.io/docs/latest/develop/data-types/lists/)

- [Redis 源码：src/quicklist.h（quicklistNode 与 quicklist 结构）](https://github.com/redis/redis/blob/unstable/src/quicklist.h)
- [Redis 源码：src/quicklist.c（压缩、插入与迭代）](https://github.com/redis/redis/blob/unstable/src/quicklist.c)
- [Redis 配置参考：list-max-listpack-size / list-compress-depth](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)

## 与主核 / AI 的关系

quicklist 对主核最有价值的**不是**它的链表结构，而是「**分片 + 自我修复**」这个组合：主核的多模态记录常常是一段连续的消息或文档片段，如果按固定大小切段并允许段在删改后自动拆分与合并，就能同时避免「一个巨大段导致任何修改都要搬动全部数据」和「大量小段导致每个元素一个指针开销」这两个极端。这条思路可以移植到主核的段式存储上，但**必须重新设计并发语义**：Redis 的 split / merge 假设整条链没有并发写者，主核的段合并需要行锁或版本号保护。

另一条是「**收益不足就不压缩**」这条阈值纪律：主核若对向量块或大文本块做压缩，同样需要一条「压缩后收益低于 X 字节就放弃」的规则，否则在不可压缩数据上会白付 CPU 却只换来更大体积。

不可照搬的是**头尾永不压缩**这条优化——它建立在「头尾是热点」的假设上，主核的段访问分布未必如此（AI 侧常见的模式是随机访问中间的历史片段），按访问热度决定压缩优先级需要额外的采样统计，成本远高于 Redis 这条静态规则。AI 侧还要注意：Redis 列表的**元素必须是字符串或数字**，若把向量直接塞进列表，只能以二进制字符串形式存放，内存统计与压缩行为都会与预期不符。
