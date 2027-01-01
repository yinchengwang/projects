---
project: postgres
feature: index-tuple-representation
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/common/indextuple.c
    symbols: [index_form_tuple, index_deform_tuple, nocache_index_getattr]
---

# IndexTuple 编码

<figure class="wiki-viz" data-viz="postgres-d02-index-tuple-representation" data-kind="flow-chart" data-title="索引元组（IndexTuple）的编码与读取"></figure>

## 一句话职责


IndexTuple 将索引键值压成页内可存储的紧凑记录，并提供按属性取回 Datum 的解码路径。

索引元组是索引里存储一项的结构：固定头 `IndexTupleData`（堆行 TID + 16 位的 `t_info`：空值、变长、AM 保留位与大小）后跟按索引描述符编码的键值（有 NULL 时先加一张固定长度的位图）。`index_form_tuple` 构造它，`index_deform_tuple` 与 `index_getattr` 读它。

## 先讲个场景

索引是堆表的辅助结构：它保存一些「键」，以及每一条对应的堆表位置。当查询通过索引找到一条记录时，它需要知道这个键对应的行在哪里 —— 所以每个索引项里必须带着那个位置（TID）。除此之外，索引项里存的就是参与索引的列的值（可能是排好序的键列、可能是 INCLUDE 的附加列），有时还可能有访问方法自己的附加数据。
这个结构叫**索引元组**（IndexTuple）。它的形式与堆元组（上一组讲的 HeapTuple）相似：一个头，后面按描述符把属性值紧挨着排起来，有 NULL 时加一张位图。但它的头与堆元组很不一样：没有事务号，没有删除标记，没有 ctid；只有两样东西 —— 指向堆行的 TID，以及一个 16 位的 `t_info`：最高位表示有没有空值，次高位表示有没有变长属性，再下一位留给索引访问方法，剩下的 13 位表示这个元组一共多少字节。
这一页讲索引元组的头与位的划分、数据区从哪里开始（有 NULL 时要先越过一张固定大小的位图）、如何用与堆元组相同的编码规则构造它、如何解构与读取单个属性、按需把元组截短，以及为什么索引元组里不能留一个指向 TOAST 表的外部指针。它不涉及 B 树等访问方法对键的特殊解释（如 pivot 元组或 posting list 元组），也不讲堆元组的事务头。

## 数据结构长什么样

### `IndexTupleData`

两个字段：`ItemPointerData t_tid`（指向它对应的堆行的位置：块号与页内偏移）与 `unsigned short t_info`。`t_info` 的位划成四段：第 15 位（`0x8000`，`INDEX_NULL_MASK`）表示这个元组带空值位图；第 14 位（`0x4000`，`INDEX_VAR_MASK`）表示有变长属性；第 13 位（`0x2000`，`INDEX_AM_RESERVED_BIT`）是留给索引访问方法的，例如 B 树用它来区分一种特殊的元组形态；低 13 位（`0x1FFF`，`INDEX_SIZE_MASK`）存这个元组的总字节数。三个内联函数 `IndexTupleSize`、`IndexTupleHasNulls`、`IndexTupleHasVarwidths` 就是取这三样。因为大小只有 13 位，索引元组有硬大小上限（8191 字节）。

### 空值位图

跟在头后面的是 `IndexAttributeBitMapData`：`uint8 bits[(INDEX_MAX_KEYS + 8 - 1) / 8]`。注意大小是固定的（按最大索引列数算），不随这个索引实际有多少列变化。头里的注释解释了原因：头里没有地方存属性数，所以位图的长度不能依赖属性数；而按照对齐规则，反正也没多少可省的。

### 数据区的起点

`IndexInfoFindDataOffset(t_info)`：如果 `t_info` 没有空值标志，返回 `MAXALIGN(sizeof(IndexTupleData))`；否则返回 `MAXALIGN(sizeof(IndexTupleData) + sizeof(IndexAttributeBitMapData))`。也就是说数据区总是在一个对齐边界上开始，是否带位图决定了起点落在前一个还是后一个边界上。从这个起点往后，各属性按索引的 `TupleDesc` 用与堆元组完全相同的规则放置：每个属性按其对齐要求（类型自身的对齐）填补到边界，按值传递的值直接放字节，按引用传递与变长值放指针所指的内容；短头的变长值与一般形式都可能出现。没有 `t_hoff` 这种字段，因为起点只取决于 `t_info`；也没有属性数的字段 —— 属性数由描述符给出（那为什么 `t_info` 的低位是大小而不是属性数？因为大小是读取所必需的，而属性数在解构时由描述符提供）。

### 两种读取入口

`index_getattr(tup, attnum, desc, &isnull)` 是一个内联宏/函数：若元组没有空值标志且该属性的 `attcacheoff` 是有效值，那么数据区起点加这个偏移就是属性所在，直接返回（按值或按引用）。否则调 `nocache_index_getattr(tup, attnum, desc)`：从数据区起点开始，按描述符逐属性算对齐、读长度、跳过，直到目标属性；遇到空值位图里的位为 1 的属性，返回空值并标记 `isnull`。这与堆元组解构中「缓存偏移只对确定的前缀有效」的规则完全一样。`index_deform_tuple` 是把全部属性一次性解出来，写进输出数组。

## 机制是什么



索引页保存的不是 heap tuple 本身，而是 IndexTuple：固定头部 `IndexTupleData` 携带指向 heap 行的 TID 与 `t_info`，其后按 tuple descriptor 描述的顺序排列属性数据。`t_info` 编码元组尺寸及 NULL、变长等标志；存在 NULL 时，位图位于固定头后、数据区前。

`index_form_tuple` 和解码函数处理标准 IndexTuple 的构造与属性访问；它不负责 B-tree pivot/posting tuple 的专属语义，也不负责 heap tuple 的 MVCC header。属性对齐、NULL bitmap 与 varlena 布局遵循 tuple descriptor，不能按固定偏移假定所有列可直接访问。

索引元组与堆元组共享“属性如何编码”的规则却有不相同的头，原因是两者要回答的问题不一样：堆元组要回答“这一版的这一行是否可见”，所以需要事务号、命令号、更新后的位置；索引元组要回答“这些键值对应的堆行在哪”，所以只需要 TID。除此之外，索引元组必须尽量小（索引页里要装下很多项才能提高树的分支度、减少 I/O），所以它的头只有通过 13 个位来编码大小与两个布局标志，没有余量用来存 t_hoff 或属性数。

索引元组与堆元组共享「属性如何编码」的规则却有不相同的头，原因是两者要回答的问题不一样：堆元组要回答「这一版的这一行是否可见」，所以需要事务号、命令号、更新后的位置；索引元组要回答「这些键值对应的堆行在哪」，所以只需要 TID。除此之外，索引元组必须尽量小（索引页里要装下很多项才能提高树的分支度、减少 I/O），所以它的头只有 16 位来编码大小与两个布局标志，没有余量用来存 `t_hoff` 或属性数。

这让索引元组读起来像一种「需要外部 schema 才能解释的记录」：头只告诉你有多少字节、有没有空值和变长，真正的列布局完全依赖与它配套的描述符（该索引的元组描述符）。这种设计在索引页里很值：每一条索引项省下的字节乘以页里的项数，就变成了更高的扇出与更少的上层节点访问。

## 怎么实现的



1. `index_form_tuple` 转到指定 memory context 的构造实现，先检查属性数上限，扫描 `isnull` 决定是否设置 `INDEX_NULL_MASK`，再用 `IndexInfoFindDataOffset` 算数据区起点。
2. `heap_compute_data_size` 按 descriptor、值和 NULL 数组计算数据长度；总尺寸加上头部后按 MAXALIGN 对齐并分配零初始化空间。
3. `heap_fill_tuple` 顺序写入属性值与可选 NULL bitmap。其产生的变长标记被映射为 IndexTuple 的 `INDEX_VAR_MASK`；TOAST_INDEX_HACK 构建下还处理外置属性，避免索引记录依赖外部存储引用。
4. 构造器检查尺寸能否装入 `t_info` 的 size 位域，随后写入 `t_info` 并返回当前上下文拥有的元组内存。超属性数或尺寸溢出会报错。
5. `index_deform_tuple` 根据 `t_info` 取得数据区和 NULL bitmap，按 descriptor 解出全部属性至 `Datum[]` / `isnull[]`。
6. 单属性访问通常经 `index_getattr` 宏复用 `attcacheoff`；偏移不可缓存且目标非 NULL 时进入 `nocache_index_getattr`，从已知缓存起点或首个 NULL 前位置逐属性计算对齐偏移。

关于 `index_form_tuple` 与 `heap_form_tuple` 的差别，可以总结为三处：一是头（只有 TID 与 t_info）；二是数据区起点用 `IndexInfoFindDataOffset` 从 `t_info` 推出（有 NULL 位图时向后移一个对齐块）；三是变长标志位：`heap_fill_tuple` 在内部用一个 hash 意义上的标志位（`HEAP_HASVARWIDTH` 之类的概念）表示「写到了变长」，索引构造把这个结果映射为 `t_info` 的 `INDEX_VAR_MASK`。

还有一个实践中容易忽略的点：`index_getattr` 的快速路径只适用于“没有 NULL 且偏移可缓存”的属性。由于 `IndexTupleHasNulls` 为真时整个宏都会走慢路径（即使目标属性是非空的且位置确定），带 NULL 的索引项读取会明显慢一些；这是「位图不改变偏移，但前面有空值时数据区起点就不同了」的必然结果 —— 数据区起点由是否有位图决定，而位图的存在是整个元组的属性。

关于 `index_form_tuple` 与 `heap_form_tuple` 的差别，可以总结为三处：一是头（只有 TID 与 `t_info`）；二是数据区起点用 `IndexInfoFindDataOffset` 从 `t_info` 推出（有 NULL 位图时向后移一个对齐块）；三是变长标志位：`heap_fill_tuple` 在内部用一个标志表示「写到了变长」，索引构造把这个结果映射为 `t_info` 的 `INDEX_VAR_MASK`。

还有一个实践中容易忽略的点：`index_getattr` 的快速路径只适用于「没有 NULL 且偏移可缓存」的属性。由于 `IndexTupleHasNulls` 为真时整个宏都会走慢路径（即使目标属性是非空的且位置确定），带 NULL 的索引项读取会明显慢一些；这是「位图不改变偏移，但前面有空值时数据区起点就不同了」的必然结果 —— 数据区起点由是否有位图决定，而位图的存在是整个元组的属性。

另外，`t_info` 的 13 位大小字段给出的是「总字节数（含头与位图）」。读取方取元组长度靠它；页内行指针里另有一份长度。两者应当一致，构造时写的是对齐后的最终尺寸。

## 一次操作里数据怎么变

### 构造：index_form_tuple_context

`index_form_tuple(desc, values, isnull)` 是个薄包装，转调 `index_form_tuple_context(desc, values, isnull, CurrentMemoryContext)`。步骤是：
1. 检查 `desc->natts` 不超过 `INDEX_MAX_KEYS`（超出就报错）。
2. 扫一遍 `isnull` 数组：有任何一个为真就设置 `INDEX_NULL_MASK`。
3. 用 `IndexInfoFindDataOffset(t_info)` 算出数据区起点 `data_offset`（依据当前已置的标志）。
4. 调 `heap_compute_data_size(desc, values, isnull, ...)` 算出属性数据的总长度（按对齐、变长、可能的短头等规则，与堆元组构造完全一样）。
5. `size = data_offset + data_size`，按 `MAXALIGN` 向上取整；用 `palloc0` 分配（清零使对齐空洞与位图初值确定）。把 `t_info` 设好：大小位 |= `size` 掩码，再 OR 上前面设置的标志位。
6. 若有 NULL，把位图指针设为 `IndexTupleData` 之后的位置（`heap_fill_tuple` 会往里写）；否则传 NULL。
7. 调 `heap_fill_tuple(desc, values, isnull, data, &infomask, bitmap)` 把各属性写入数据区；`heap_fill_tuple` 在遇到变长属性时会在 `infomask` 里留置一个位，函数把这个标志映射成 `INDEX_VAR_MASK` 并补进 `t_info`。
8. 设置 `t_tid`（调用者之后会填上真实的堆位置；有时先置无效），返回这个分配的元组（在指定的内存上下文里）。

结果是一个自包含的字节块：它的头告诉你多大、有没有 NULL、有没有变长；数据区的布局由描述符描述。

### 解构

`index_deform_tuple(tup, desc, values, isnull)`：先从 `t_info` 算出数据区起点，并判断是否有位图；然后它并不自己重写一遍逻辑，而是调内部函数 `index_deform_tuple_internal`（`heap_deform_tuple` 也共用这套实现的不同入口）：从数据区起，逐属性看位图（若有）判断空值，否则用描述符的对齐与长度从字节里取；结果写入 `values[]` 与 `isnull[]`。为什么不能直接调堆元组的 `heap_deform_tuple`？因为那个函数从头里的 `t_hoff` 取数据起点，而索引元组没有这个字段，头只大得多的小。

### 单属性读取

`index_getattr` 的实现逻辑：先看有没有空值标志。若没有，取该属性的紧凑信息（`CompactAttribute`），如果它的 `attcacheoff` 是有效的（描述符最终化时给「前面全是定长非空」的属性算出来的偏移），则直接 `data_offset + attcacheoff` 得到位置并按 `attlen`/`attbyval` 取出值 —— 这是最常见的快路径；若 `attcacheoff` 无效（属性前面有变长或空值），则调 `nocache_index_getattr` 做逐属性遍历。若元组带空值标志，宏会先检查位图里的这一位，为 1 则返回空值，为 0 才去取偏移（缓存偏移在这种情况下也被认为不能用，因为位图不改变偏移但前面的空值会改变数据的起点 —— 所以同样走慢路径）。

`nocache_index_getattr(tup, attnum, desc)`：从数据区起点开始，对每个属性：看位图决定是否为空（空则跳过，不占数据）；非空则取该属性的对齐与已知长度（定长），加上可能的填充后前移；变长属性要读它的头（短头或常规头）才能知道长度。一直走到 `attnum` 为止，返回那个属性的 Datum。属性在变长之后时偏移不可缓存，所以这种读取每次都要从头走 —— 这解释了为什么 `cacheoff` 只对固定的前缀有效。

### 截短与复制

`CopyIndexTuple(source)`：按 `IndexTupleSize(source)` 的大小 `palloc` 一块新内存并 `memcpy` 整个元组（包括头、位图与数据）。
`index_truncate_tuple(sourceDescriptor, source, leavenatts)`：返回一个新元组，只含前 `leavenatts` 个属性的数据。它不重新编码各属性，而是利用「前面的属性按顺序排列」这一事实：算出保留前 `leavenatts` 个属性所需的字节数（需要按描述符走一遍这些属性的长度），复制头与这段数据，然后重新计算 `t_info` 的大小位以及 NULL/变长标志（后两个只能保守地设 —— 若前面本来就有空值或变长，置上；否则看被截掉的后面有没有）。有些访问方法在只需要键列（不需要 INCLUDE 的附加列）时用它减少数据量。

### 索引里的 TOAST 约束

堆元组里的外置值是 `varatt_external`：它引用 TOAST 表里的一个值编号。索引元组不能带这样的引用：索引项的生命周期可能比堆行更长（HOT 之外的更新要新增索引项、删除索引项由 VACUUM 做），而且索引项一旦建立就被各种扫描读取，TOAST 值的删除时机与它无关。若构造索引元组时传入一个外置 Datum，必须先把它的内容取回（去 TOAST）再往元组里写 —— 这就是源码里 `TOAST_INDEX_HACK` 所做的事（在构造时对外部值调用 detoast；对过大的可压缩值还尝试压缩）。另外索引键的总大小有上限（源于 `t_info` 的 13 位大小），装不下就会插入失败。

## 边界与常见误解

- 以为索引元组也有事务头：没有。它没有 xmin/xmax、ctid、命令号这些字段，只有 TID 与 t_info。
- 以为空值位图的长度随索引列数变化：不，它是固定长度（按 INDEX_MAX_KEYS 计算），因为头里没存属性数。
- 以为索引元组的数据紧跟固定头：不一定，若置了 NULL 标志则要先越过一整张位图。
- 以为可以用堆元组的 `heap_deform_tuple` 解构索引元组：不能（数据区起点来源不同）；要用 `index_deform_tuple`。
- 以为 `t_info` 低位存的是属性数：不是，是元组大小；属性数由描述符给出。
- 以为索引元组的大小可以任意：受 `t_info` 的 13 位大小字段（以及索引页能容纳的大小）限制。
- 以为索引元组里可以存外置值（TOAST 指针）：不能，必须先取回内容；否则索引项就会依赖一份可能被删的 TOAST 数据。
- 以为读取每个属性的代价一样：前面全是定长非空的属性可以靠缓存的偏移直接定位；遇到变长或空值之后，后面的属性每次都要从头走。
- 以为 `INDEX_AM_RESERVED_BIT` 有统一的含义：没有，它由各索引访问方法自定。
- 以为索引元组构造时要自己写一套编码规则：不用，它复用 `heap_compute_data_size` 与 `heap_fill_tuple`，唯一的差异在头与位图。

## 关键取舍


- **源码事实：**可缓存属性偏移时直接访问；变长或 NULL 影响后续布局时才逐属性走 `nocache_index_getattr`。**架构推论：**以 descriptor 缓存加慢路径减少常见固定布局属性的重复计算；若所有访问都重新扫描前序列会更简单，但读取后部属性成本会随列数上升。
- **源码事实：**IndexTuple 头与可选 NULL bitmap 紧凑相邻，数据区按 tuple descriptor 对齐，构造器仅对最终尺寸做最大对齐。**架构推论：**这种按需位图与紧凑布局节省索引页空间，但要求访问者尊重 `t_info` 和 descriptor；固定列偏移布局更容易读取，却无法自然兼容 NULL 和变长属性。
- **源码事实：**TOAST_INDEX_HACK 下外部 datum 会去外部化，且可尝试压缩超目标的可压缩值。**架构推论：**索引元组不依赖 heap 外部 TOAST 指针的生命周期，代价是索引键可能需要物化/压缩数据并占更多页空间。

- **头里用 15 位编码大小与标志，不存属性数与偏移**：非常紧凑；代价是大小的上限（约 8KB）与读取必须配合描述符。
- **固定长度的 NULL 位图**：数据区起点只由 `t_info` 决定；代价是即使只有一个 NULL 也占一整张位图的空间。
- **复用堆元组的编码与填充函数**：编码规则只有一处；代价是构造时要把内部标志位翻译成索引的位。
- **偏移缓存只用于确定的定长前缀**：常见情形快；代价是有空值或有变长后，后部属性读取要线性前移。
- **不允许外置值**：索引项自包含、不依赖 TOAST 的生命周期；代价是索引可能要存进大键的完整内容（并可能借压缩）。
- **`index_truncate_tuple` 不重新编码前缀**：便宜；代价是只适用于保留前若干属性的情形。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/common/indextuple.c` | `index_form_tuple` | 依据 descriptor、值和 NULL 数组创建标准索引元组。 |
| `src/backend/access/common/indextuple.c` | `index_deform_tuple` | 将完整 IndexTuple 按属性布局拆成 Datum 与 NULL 数组。 |
| `src/backend/access/common/indextuple.c` | `nocache_index_getattr` | 在偏移无法缓存时计算指定属性的真实数据地址。 |

- `src/include/access/itup.h`：`IndexTupleData`、`IndexAttributeBitMapData`、`t_info` 的位宏、`IndexInfoFindDataOffset` 与 `index_getattr`。
- `src/backend/access/common/indextuple.c`：`index_form_tuple_context`、`index_deform_tuple`、`index_deform_tuple_internal`、`nocache_index_getattr`、`CopyIndexTuple`、`index_truncate_tuple`。
- `src/backend/access/common/heaptuple.c`：被索引元组复用的 `heap_compute_data_size` 与 `heap_fill_tuple`。

- `src/include/access/itup.h`：`IndexTupleData`、`IndexAttributeBitMapData`、`t_info` 的位宏、`IndexInfoFindDataOffset` 与 `index_getattr`。
- `src/backend/access/common/indextuple.c`：`index_form_tuple_context`、`index_deform_tuple`、`index_deform_tuple_internal`、`nocache_index_getattr`、`CopyIndexTuple`、`index_truncate_tuple`。
- `src/backend/access/common/heaptuple.c`：被索引元组复用的 `heap_compute_data_size` 与 `heap_fill_tuple`。
- `src/backend/access/heap/heaptuple.c` 与 `src/backend/access/common/tupdesc.c`：共用的属性编码规则与 `CompactAttribute` 的 `attcacheoff`。

## 参考


- [PostgreSQL 文档：索引类型](https://www.postgresql.org/docs/current/indexes-types.html) —— 介绍索引存储键并由访问方法执行搜索的概念边界。
- [PostgreSQL 官方源码：IndexTuple 编码](https://github.com/postgres/postgres/blob/master/src/backend/access/common/indextuple.c) —— 对照构造、对齐和属性解码实现。

- [PostgreSQL 源码：itup.h](https://github.com/postgres/postgres/blob/master/src/include/access/itup.h)
- [PostgreSQL 源码：indextuple.c](https://github.com/postgres/postgres/blob/master/src/backend/access/common/indextuple.c)
- [PostgreSQL 源码：heaptuple.c](https://github.com/postgres/postgres/blob/master/src/backend/access/common/heaptuple.c)
- [PostgreSQL 官方文档：索引访问方法接口（索引元组相关）](https://www.postgresql.org/docs/current/indexam.html)

## 与主核 / AI 的关系


暂无直接对应。索引编码只提供页内记录表示；不要与主核 heap tuple 的事务头或 MVCC 可见性结构混为一谈。

索引元组是「同一种编码规则 + 不同的头」的一个例子：属性数据的编码与解构被做成公共机制（对齐、变长头、位图），而头由使用场景决定。它的教训是，对一个需要极度紧凑的记录结构，头里省掉的字段（t_hoff、属性数）会以“读取时必须依赖外部描述符并且要按顺序走”的形式付出代价 —— 这是一个存储密度与访问灵活性之间的直接交换。

