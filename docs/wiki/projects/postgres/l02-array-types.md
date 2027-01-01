---
project: postgres
feature: array-types
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/adt/arrayfuncs.c
    symbols: [array_in, array_out, construct_md_array, deconstruct_array]
---

# 数组类型

<figure class="wiki-viz" data-viz="postgres-l02-array-types" data-kind="flow-chart" data-title="数组类型"></figure>

## 一句话职责


数组类型把同类型元素连同维度与下标下界打包成单一 varlena 值，并提供文本构造、元素解构与外部格式输出。

讲数组类型的内部表示与 I/O：ArrayType 头（ndim/dataoffset/elemtype）、每维的长度与下界、NULL bitmap 与对齐的数据区、下标线性换算、ArrayMetaState 缓存、array_in/array_out、construct_md_array 与 deconstruct_array。

## 先讲个场景

在一张表里存一列标签列表，或者把几个值打包成一个参数，PostgreSQL 提供的类型是数组：`int4[]`、`text[]`、`numeric[]`…… 每种元素类型都有对应的数组类型（`pg_type.typarray` 指向它）。数组的文本形式是花括号加分隔符：`'{1,2,3}'`，多维是 `'{{1,2},{3,4}}'`，还可以带显式的维度与下界前缀，如 `'[0:2]={10,20,30}'`（表示下标从 0 到 2）。

存储上，一个数组是一个 `varlena` 值：`ArrayType` 头部有维度数（`ndim`）、到数据区的偏移（`dataoffset`）、元素类型 OID（`elemtype`），随后是每一维的长度与下界、一个可选的 NULL bitmap、再接着是连续排列的元素数据。**多维不是嵌套数组**，只是一维连续区加一个「每维多大、从几开始」的头 —— 任意下标通过维度与步长换算成线性位置。元素的类型信息（长度、是否按值传递、对齐、分隔符、I/O 函数）在数组 I/O 函数第一次被调用时缓存到 `ArrayMetaState` 里（放在 `fn_extra`），避免反复查目录。

数组机制只负责「容器与元素读写契约」：`array_in`/`array_out` 做文本与 `ArrayType` 的转换，`construct_md_array` 从 `Datum` 数组构造，`deconstruct_array` 把数组摊平成 `Datum` 数组；至于元素怎么比较、怎么排序、怎么运算，那是元素类型自己的函数。

## 数据结构长什么样


### `ArrayType` 的布局

在 `array.h` 里，`ArrayType` 的开头是 `int32 vl_len_`（varlena 头），接着是 `int ndim`（维度数）、`int32 dataoffset`（数据区相对于结构开始处的偏移，若没有 NULL bitmap 通常为 0，否则指向数据区；有一个标志位表示是否有 NULL）、`Oid elemtype`（元素类型 OID）。再往后是每维的 `int32 length` 与 `int32 lower_bound`（共 `2 * ndim` 个 int，按维度顺序），然后是可选的 NULL bitmap（每一位对应一个元素，1 表示 NULL），最后是元素数据区（按元素类型的对齐与长度排列）。访问宏：`ARR_NDIM(a)`、`ARR_DIMS(a)`、`ARR_LBOUND(a)`、`ARR_ELEMTYPE(a)`、`ARR_NULLBITMAP(a)`、`ARR_DATA_PTR(a)`、`ARR_HASNULL(a)`、`ArrayGetNItems(ndim, dims)`（由各维长度算元素总数）。

### `ArrayMetaState`：元素类型的缓存

`ArrayMetaState`（`array.h` 或 `arrayutils.h`）是一个小结构：`typlen`（元素长度）、`typbyval`、`typalign`、`typdelim`（分隔符，`	` 之类）、`typioparam`、`typreceive`（二进制输入函数 OID）、`typoutput`、`typSend`、`typsend`，以及 `typinput` 对应的 `FmgrInfo`（`in_typinfo`、`out_typinfo` 之类的 `FmgrInfo`）。它放在调用函数的 `fn_extra`（`FmgrInfo` 的扩展指针）里，`array_in`/`array_out` 第一次调用时用 `get_element_type`/`getTypeInputInfo` 等填好；因为 `fn_extra` 属于这个 `FmgrInfo`（它属于某个函数调用入口），所以缓存的生命周期是函数级的、不跨函数共享。源码在元素类型 OID 变化成一个新元素类型时（例如某个泛型的数组 I/O 被用于不同的元素类型）会重新获取。

### `ArrayIterator` 与 `array_iter` 宏

除了「先 deconstruct 成 `Datum[]`」，数组还能用迭代器逐元素访问而不必一次性摊平：`array_create_iterator(array, slice_ndim, mstate)` 创建一个 `ArrayIterator`（记录当前元素的下标、维度信息、元素类型元数据），`array_iterate(iter, &isnull, &value)` 每次返回下一个元素并前进；`array_release_iterator` 释放。它内部用「当前多维下标 + 每一维的步长」算数据指针，适合 `unnest`、`array_to_string` 这类只需顺序扫一遍的场景，避免分配 `Datum[]`。`slice_ndim` 可以只迭代子数组（例如对二维数组按 `slice_ndim = 1` 迭代表行）。另外 `ARR_*` 宏族（`ARR_NDIM`、`ARR_DIMS`、`ARR_LBOUND`、`ARR_ELEMTYPE`、`ARR_DATA_PTR`、`ARR_NULLBITMAP`）是直接基于结构体偏移的，遍历时还可以用 `ArrayGetOffset`/`ArrayGetOffset0` 把下标换算成元素序号。

### `ExpandedArrayHeader`：展开表示的数组

当数组要被频繁修改（比如 `UPDATE t SET arr[i] = x`、或一个函数里多次 `array_set_element`），每次都「解包 → 复制 → 改 → 重新打包」太贵。PostgreSQL 提供一个「expanded」表示：`ExpandedArrayHeader`（`expandeddatum.c`/`array_expanded.c`）是一个 `ExpandedObjectHeader` 加一个 `Datum *dvalues`、`bool *dnulls`、`int *dims`、`int *lbs`、`int ndims`、`ArrayMetaState *element_type` 等字段 —— 也就是把数组「摊平的 `Datum[]` 形式」作为一个可变的中间表示保存在内存里。它是「一个表示变体」而不是一种新类型：数组类型仍然相同，只是值在内存里以 expanded 形式存在，最终需要时再转成扁平的 `ArrayType`。本页不展开它的物化策略细节。

### 维度与下界的数据编码

数组头后面的维度部分，每个维度有两个 `int32`：`dims[k]`（该维的长度）与 `lbs[k]`（该维的下界）。`ArrayType` 的 `ndim` 为 0 表示空数组（此时维度部分为空、没有数据区）。访问一个下标 `(i1, i2, …)` 时，先检查每个 `ik` 在 `[lbs[k], lbs[k]+dims[k]-1]` 内（越界则报 `array subscript out of range`），再按 `ArrayGetOffset` 算出元素序号：`offset = 0; for k: offset = offset * dims[k] + (ik - lbs[k])`（行优先，最后一维变化最快）。元素在数据区里的字节位置 = `dataoffset` 之后按 `elemtype` 的对齐与长度排列；解引用由 `ArrayCastAndSet` 之类的辅助函数处理（区分按值类型与变长类型）。

## 机制是什么



`ArrayType` 头部记录维度数、数据偏移与元素类型 OID，随后是每维长度与下界数组、可选 NULL bitmap 和按元素类型对齐的数据区。数组本身是一维连续存储，多维只以维度/下界表达，元素位置由下标换算而来；元素类型信息（长度、按值传递、对齐、定界符、I/O 函数）在首次调用时缓存进 `ArrayMetaState`。

本机制负责数组容器与元素读写契约，不负责元素类型自身的比较、排序或运算，也不负责 expanded array 的延迟物化策略细节（`ExpandedArrayHeader` 属于表示变体）。数组维度上限由 `MAXDIM` 约束；空数组不保留维度信息，`construct_md_array` 对零元素直接返回空数组。

数组在 PostgreSQL 里就是「一种带自己的 I/O 函数的 varlena 类型」。`ArrayType` 用一个连续的数据区存放所有元素，头里记录了：有几个维度、每一维多长、从几开始（下界）、元素是什么类型、有没有 NULL bitmap、数据从哪个偏移开始。下标 (i1, i2, …) 到数据区的线性位置由「每维长度 + 元素大小」算出，所以多维数组不需要嵌套结构。文本表示（`array_in`/`array_out`）负责在「花括号 + 分隔符 + 引号」与 `ArrayType` 之间转换；构造（`construct_md_array`）负责从 `Datum` 数组造数组；`deconstruct_array` 把数组摊平成 `Datum[]` + `nulls[]` 供上层使用。元素类型信息（长度、是否按值、对齐、分隔符、I/O 函数）在 `fn_extra` 里缓存为 `ArrayMetaState`，避免每次 I/O 都查目录。数组机制不定义元素的比较或运算语义 —— 那是元素类型自己的函数。

数组的「机制」其实就三件事：**怎么存**（`ArrayType` 一维连续区 + 维度/下界/bitmap）、**怎么读入/写出**（`array_in` 用元素输入函数把文本解析成 `Datum` 再打包；`array_out` 用元素输出函数把值格式化成文本再拼成花括号结构）、**怎么拆开/装起**（`deconstruct_array` 把 `ArrayType` 摊平成 `Datum[]` + `nulls[]`；`construct_md_array` 反过来）。元素类型的属性（长度、是否按值、对齐、分隔符、I/O 函数）在 `ArrayMetaState` 里缓存，避免每次 I/O 都查 `pg_type`。数组的运算（连接、包含、比较、`unnest`）都建立在这三件事之上：它们要么先 `deconstruct` 再逐元素处理，要么直接用下标宏与迭代器读元素。**内存是 per-call 的**：数组的 `ArrayType` 是 `palloc` 出来的（可能在 `CurrentMemoryContext` 里），`deconstruct_array` 分配的 `Datum[]` 也归调用者管理。

## 怎么实现的



1. `array_in` 从字符串与元素类型 OID 出发，先在 `fn_extra` 中缓存 `ArrayMetaState`（含元素 I/O 函数 `FmgrInfo`），避免同一 I/O 函数反复查目录。
2. 若输入以 `[n]` 或 `[m:n]` 开头，`ReadArrayDimensions` 解析显式维度与下界，并校验维度数不超过 `MAXDIM`、上界不小于下界、上界不得为 `INT_MAX`；否则 `dim[]` 保持 -1 由嵌套花括号推断。
3. `ReadArrayStr` 逐 token 解析花括号层级与元素文本，按元素类型的分隔符切分，调用元素输入函数得到 `Datum` 与 NULL 标记，同时累计元素数与各层长度。
4. 解析完成后按元素值大小、对齐与 NULL 情况计算总字节数，添加数组头与 bitmap 开销，`palloc0` 分配并填写 `ndim`、`dataoffset`、`elemtype`、维度与下界，再按对齐规则写入元素。`construct_md_array` 是同一构造逻辑的数组入口，并拒绝维度为负、超过 `MAXDIM` 或总尺寸超过分配上限的请求。
5. `array_out` 依 `AARR_DIMS` / `AARR_LBOUND` 取维度与下界；若任一维下界不为 1，则必须在输出前加 `[lb:ub]` 显式维度说明，否则文本无法还原下标。它先用元素输出函数把每个值转为字符串，统计需加引号或转义的情况与总长度，再按嵌套花括号布局写出。
6. `deconstruct_array` 用 `ArrayGetNItems` 算元素数，分配 `Datum[]` 与可选 `bool[]`，读取 bitmap 判断 NULL，按元素类型长度与对齐前进，返回扁平元素数组供上层运算；调用者提供元素类型信息，函数只断言传入 OID 与数组头一致。

几个值得注意的实现点：**array_in 的分阶段**。`array_in` 先 `array_read` 之类的逻辑读入并解析（`ReadArrayDimensions` 处理可选维度前缀，`ReadArrayStr` 递归下降解析花括号层级和元素文本），同时把每个元素用元素的输入函数转成 `Datum` 并记录 NULL；全部读完才计算所需空间并分配，因为 `dataoffset`、bitmap 大小都依赖维度与 NULL 情况。**尺寸与溢出的校验**：`construct_md_array` 检查 `ndim`（不能为负、不超过 `MAXDIM`）、各维长度（不能为负）、元素总数与每维长度的乘积（用 `ArrayGetNItems` 并检查溢出）、总字节数（与 `MaxAllocSize` 比较），否则 `ereport(ERROR)`。**`array_out` 的引号规则**：元素文本若含花括号、分隔符、空白、双引号、反斜杠，或者是空串、或者与 `NULL` 字样相同，就要加双引号并在内部把 `"` 写成 `""`；`NULL` 元素输出为不带引号的 `NULL`。**`deconstruct_array` 的定长/变长**：`elmlen > 0` 的（定长）按 `att_align_nominal` 对齐后取值；`elmlen == -1` 的变长元素先取 `Datum` 并可能 `detoast`（视是否在 `Datum` 中已经是 toasted 形式）；`elmlen == -2` 的 cstring 直接取指针。**NULL bitmap 的布局**：`ARR_NULLBITMAP(a)` 指向一个 bitmap（每个元素 1 位，字节内的位序是「低位在前」），设置/读取用 `bitmapset` 类似的操作（或 `ArrayBitGet` 宏）。**`ArrayMetaState` 的缓存键**：它挂在 `FmgrInfo.fn_extra` 上，键是「元素类型 OID」；`array_in` 在每次调用开始时检查 `fn_extra` 里存的元素类型是否与本次相同，不同就重建。

再补一些实现细节。**输入解析的状态机**：`ReadArrayStr` 用递归下降处理花括号：每一层读 `{`，然后循环读元素（跳过空白、处理引号、读元素文本直到分隔符或 `}`）或子数组（遇到 `{` 递归）；读到 `}` 结束并返回本层元素数与长度。它把每一层的元素数记在 `dims[]` 里、下界默认 1（由 `ReadArrayDimensions` 给出显式维度时用给定的）；解析完检查各层长度一致（多维必须规则）。**引号与转义**：元素文本以 `"` 开头则读到下一个 `"`（内部 `""` 表示一个 `"`），否则读到分隔符；未加引号时首尾空白去掉。`NULL` 字样（不带引号、不区分大小写）表示 NULL。**`array_out` 的统计两遍**：第一遍对每个元素调输出函数得到字符串并记录（`palloc` 一份），同时判断是否需要引号；第二遍按总长度分配结果缓冲并写出嵌套花括号。**`construct_md_array`**：参数是 `Datum *elems`、`bool *nulls`、`int ndims`、`int *dims`、`int *lbs`、`Oid elmtype`、`int elmlen`、`bool elmbyval`、`char elmalign`；先 `ArrayGetNItems` 算元素数（若 0 返回 `construct_empty_array(elmtype)`），再检查 `ndims` 与每维长度合法、检查总大小，`palloc0` 后依次填头、维度、bitmap（若有 NULL）、按对齐拷元素。**`deconstruct_array`** 的签名与它对应；内部按 `ArrayGetNItems` 分配 `elems`（`Datum`）与 `nulls`（若 `elmlen == -1` 或 `!elmbyval` 时有意义），遍历时用 `ArrayBitGet`/bitmap 判断 NULL、用对齐步进。**`array_recv`/`array_send`**（二进制 I/O）：`typreceive`/`typsend` 的数组实现，按网络字节序读写 `ndim`、各维的 `dims`/`lbs`、`elemtype`、随后用元素的 `typreceive`/`typsend` 逐个处理元素 —— 用于 COPY BINARY 与协议层的二进制事务。

## 一次操作里数据怎么变


走一遍 `SELECT '{1,2,3}'::int4[]` 的数据流。语义分析阶段，`TypeCast` 的目标类型是 `int4[]`，源是一个「未知类型」的字符串常量，于是调用 `stringTypeDatum(int4[] 的 OID, "{1,2,3}", -1)`：它先 `getTypeInputInfo(数组类型 OID, &typinput, &typioparam)` 拿到 `array_in` 的 OID 和 `typioparam`（对数组是元素类型 OID，即 `int4`），再 `OidInputFunctionCall(typinput, "{1,2,3}", typioparam, -1)`。

`array_in` 里：`fn_extra` 空 → 用 `get_typlenbyvalalign`、`getTypeOutputInfo`、`getTypeInputInfo` 等为 `int4` 建 `ArrayMetaState`（`typlen = 4`、`typbyval = true`、`typalign = 'i'`、`typdelim = ','`、输入函数 `int4in` 的 `FmgrInfo`）。输入串不以 `[` 开头 → 没有显式维度，`dim[] = -1`。`ReadArrayStr` 跳过空白的 `{`，读第一个元素文本 `1`，用 `int4in("1", ...)` 得 `Datum 1`；读到 `,` 分隔；读 `2`、`, `、`3`；读到 `}` 结束。此时统计出：1 维、长度 3、下界 1（默认），元素数 3、无 NULL。计算所需空间：`ArrayType` 头（`sizeof(ArrayType)`）+ 维度数组（2 个 int：length=3、lbound=1）+ 数据（3 个 int4，每个 4 字节，按 4 字节对齐）。`palloc0` 分配，填 `ndim=1`、`dataoffset` 指向数据区（或 0 表示无 bitmap）、`elemtype = int4 的 OID`、`dims[0]=3`、`lbs[0]=1`，然后按对齐把 3 个 `Datum` 拷进数据区。返回这块内存的地址（一个 `Datum`）。

之后 `SELECT` 结果输出时调 `array_out`：它从 `ARR_DIMS`/`ARR_LBOUND` 读出 1 维、长度 3、下界 1；因为下界是 1，不加 `[1:3]=` 前缀；用元素输出函数 `int4out` 把每个元素转文本（`"1"`、`"2"`、`"3"`），检查是否需要引号（不需要），按 `{` 元素 `,` 元素 `}` 写出 `'{1,2,3}'`。

若输入是 `'[0:2]={10,20,30}'`：`ReadArrayDimensions` 认出 `[0:2]`，设 `dim[0]=3`、`lb[0]=0`（下界 0、上界 2）；输出的文本必须是 `[0:2]={10,20,30}`，因为 `array_out` 看到下界不为 1 必须写维度前缀，否则客户端读回去就是下界 1 的数组了。

### 二进制路径：`array_recv`（COPY BINARY 里的数组）

用 `COPY t FROM ... WITH (FORMAT binary)` 读入一个 `int4[]` 列时，走的是 `array_recv` 而不是 `array_in`。ow: 它按二进制协议读：先读 `ndim`（int32）、`hasnull` 标志（int32）、`elemtype`（OID），然后 `ndim` 个 `dims`、`dims` 个 `lbs`（均为 int32），元素数由 `ArrayGetNItems` 算出；预分配好 `ArrayType` 头与维度，再循环调用元素的 `typreceive` 函数（对 `int4` 是 `int4recv`）读每个元素（每个元素前有一个 int32 长度，-1 表示 NULL），写进数据区并设置 bitmap。读完把 `dataoffset` 等算好。`array_send` 做相反的事：写出 `ndim`、`hasnull`、`elemtype`、各维 `dims`/`lbs`，然后用元素的 `typsend` 逐个写出。二进制格式的好处是不必做文本解析，也不受 locale/collation 影响；但它是依赖于元素类型 `typreceive`/`typsend` 的，跨版本兼容性由 `typreceive`/`typsend` 自己保证。

### `array_agg` 的数据变化

`array_agg(x)` 是聚合函数（`pg_aggregate` 里 `aggtransfn = array_agg_transfn`、`aggfinalfn = array_agg_finalfn`）。随着每行到达，`array_agg_transfn` 把 `x` 追加到累加器（一个 `ArrayBuildState`）：它内部用可增长的 `Datum` 数组（`values`）/`nulls` 保存，而不是每次都重新 `construct`；`array_agg_finalfn` 在聚合结束时一次性 `construct_md_array` 成最终的 `ArrayType`。这样避免了「每来一行就重新构造一个数组」的 $O(n^2)$ 成本。这个 `ArrayBuildState` 是「构造阶段的可增数据结构」，与本页的 `ArrayType`（成品）是两回事。

## 边界与常见误解

- **误解：多维数组是嵌套数组。** 不是。存储是一维连续区加每维的长度与下界；访问时用下标的线性换算。
- **误解：数组下界总是 1。** 默认是 1，但可以显式指定（如 `[0:2]={...}`）；下界非 1 的数组输出时**必须**带维度前缀，否则读回来的下标就错了。
- **误解：空数组保留维度。** 不，`'{}'` 的 `ndim` 是 0，不保留维度信息（`construct_md_array` 对零元素直接返回空数组）。
- **误解：元素的比较/运算在数组机制里。** 不。数组只提供容器与读写契约；元素的比较、排序、运算由元素类型自己的函数负责。
- **误解：`deconstruct_array` 出来的变长元素总是独立内存。** 不；对变长元素它只是引用数组内部的字节，生命周期与数组相同（调用方若要保留必须自己拷贝或 detoast）。
- **误解：数组 I/O 每次都重新查类型目录。** 不；`ArrayMetaState` 缓存在 `fn_extra` 里。但每个 I/O 函数的 `fn_extra` 只缓存一种元素类型（它被用于数组类型的 `typinput` 时，每个元素类型有各自的数组类型、各自的 `array_in` `FmgrInfo` 实例）。
- **边界**：本页讲数组容器（`ArrayType`）的结构、下标换算、I/O（`array_in`/`array_out`）与 `construct_md_array`/`deconstruct_array`。数组运算（连接、包含、`unnest`、比较）、GIN 数组操作类、expanded array 的延迟物化细节都在别的页面。

## 关键取舍


- **源码事实：**多维数组仍以单一连续数据区存储，维度与下界只出现在头部；元素访问需根据下标与维度换算线性位置。**架构推论：**这使数组可作为单个 varlena 值参与存储、传输与快照，并把维度信息开销压到头部；若按嵌套子数组分配，嵌套层级会带来额外指针与非连续内存，但对元素寻址规则并无额外语义收益。
- **源码事实：**`array_out` 仅在下界不为 1 时输出显式维度前缀，否则省略。**架构推论：**牺牲“输出总带维度”的可读一致性，换取常见 1 基数组的紧凑文本；若总是输出维度前缀，默认数组的外部表示会显著冗长，且与历史输入格式的简洁惯例不符。
- **源码事实：**`array_in` 用 `fn_extra` 缓存元素类型 I/O 信息，元素类型变化时重新获取；`construct_md_array` 对 `elmlen == -1` 的元素先 detoast。**架构推论：**批量解析时避免逐元素查系统目录，并保证存储的元素不依赖外部 TOAST 指针；若每元素都重新查类型或保留外置引用，解析成本与生命周期风险都会上升。

- **源码事实：多维数组以单一连续数据区存储，维度与下界只出现在头部；元素访问需根据下标与维度换算线性位置。** 架构推论：使数组可作为单个 varlena 值参与存储、传输与快照，并把维度信息开销压到头部；若按嵌套子数组分配，嵌套层级会带来额外指针与非连续内存，但对元素寻址规则并无额外语义收益。
- **源码事实：`array_out` 仅在下界不为 1 时输出显式维度前缀，否则省略。** 架构推论：牺牲「输出总带维度」的可读一致性，换取常见 1 基数组的紧凑文本；若总是输出维度前缀，默认数组的外部表示会显著冗长。
- **源码事实：`array_in` 用 `fn_extra` 缓存元素类型 I/O 信息，元素类型变化时重新获取；`construct_md_array` 对 `elmlen == -1` 的元素先 detoast。** 架构推论：批量解析时避免逐元素查系统目录，并保证存储的元素不依赖外部 TOAST 指针；若每元素都重新查类型或保留外置引用，解析成本与生命周期风险都会上升。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/adt/arrayfuncs.c` | `array_in` | 解析外部数组文本、推断或读取维度并构造 ArrayType。 |
| `src/backend/utils/adt/arrayfuncs.c` | `array_out` | 依据维度/下界把数组元素格式化为带花括号的外部文本。 |
| `src/backend/utils/adt/arrayfuncs.c` | `construct_md_array` | 由 Datum/NULL 数组和维度信息组装扁平多维 ArrayType。 |
| `src/backend/utils/adt/arrayfuncs.c` | `deconstruct_array` | 按元素类型布局与 NULL bitmap 拆出扁平 Datum 数组。 |

- `src/backend/utils/adt/arrayfuncs.c`：`array_in`、`array_out`、`array_recv`、`array_send`、`construct_md_array`、`construct_array`、`deconstruct_array`、`deconstruct_expanded_array`、`array_set_element`、`array_get_element`、`array_length`、`array_cat`、`array_append`、`array_prepend`、`array_eq`、`array_cmp`。
- `src/backend/utils/adt/array_userfuncs.c`：`array_agg` 等用户可见函数；`src/backend/utils/adt/array_op.c`：数组运算与 `unnest`；`src/backend/utils/adt/arrayutils.c`：`ArrayGetNItems`、`ArrayGetOffset`、`ArrayCheckBounds`、`ArrayCastAndSet` 等下标与工具函数。
- `src/include/utils/array.h`：`ArrayType`、访问宏、`ArrayMetaState`、`ArrayIterator`（用于 `array_unnest` 等迭代）。
- `src/backend/utils/adt/expandeddatum.c` 与 `src/backend/utils/adt/expandedrecord.c`：expanded 表示的通用基础设施（数组的 expanded 表示在 `array_expanded.c`）。

## 参考

- [PostgreSQL 文档：数组类型](https://www.postgresql.org/docs/current/arrays.html) —— 说明数组下标、维度与文本表示。
- [PostgreSQL 官方源码：数组函数](https://github.com/postgres/postgres/blob/master/src/backend/utils/adt/arrayfuncs.c) —— 对照数组构造、输出与解构实现。

## 与主核 / AI 的关系


暂无直接对应。主核若实现数组值，可借鉴“扁平数据区 + 头部维度/下界”的表示；元素对齐、NULL bitmap 与文本转义规则需按主核存储格式定义。

数组的实现是一个「容器要尽量紧凑、语义留给元素」的例子：一个连续数据区 + 小的头部（维度与下界），换来数组可以像普通 varlena 一样被存储、TOAST、压缩、传输；I/O 与运算分层，元素类型只提供 I/O 和比较/哈希。几个值得借鉴的细节：多维用「维度与下界 + 线性下标换算」而不是嵌套结构；输出文本时对非 1 下界必须写维度前缀才能还原；null bitmap 是按元素一位、与数据区分离；类型相关的元数据（`ArrayMetaState`）可以在函数的 `fn_extra` 里缓存以避免反复查目录。对 AI/应用侧，数组是「把多个值塞进一个字段」的简便方式，但其下界、维度与 NULL 语义（以及变长元素的引用生命周期）容易踩坑。

