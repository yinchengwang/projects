---
project: postgres
feature: tuple-descriptor-layout
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/common/heaptuple.c
    symbols: [heap_compute_data_size, heap_fill_tuple, heap_deform_tuple]
  - path: src/backend/access/common/tupdesc.c
    symbols: [CreateTupleDescCopy, FreeTupleDesc, equalTupleDescs]
---

# Tuple descriptor 与 tuple 编码

<figure class="wiki-viz" data-viz="postgres-c06-tuple-descriptor-layout" data-kind="flow-chart" data-title="元组描述符与堆元组的编码布局"></figure>

## 一句话职责


TupleDesc 把列的类型、长度、对齐与约束元数据组织成可复用描述符，heap tuple 编解码器据此把 Datum 数组转成带 null bitmap 的紧凑数据区并还原。

`TupleDesc` 是「这一行的列长什么样」的描述，`HeapTuple` 是按它排出的字节；`heap_form_tuple`（经 `heap_compute_data_size` 与 `heap_fill_tuple`）把值编排成字节，`heap_deform_tuple` 把字节还原成值。

## 先讲个场景

数据库里的「一行」在内存中其实是一段字节。而同一段字节有没有意义，完全取决于你手里有没有它的「结构描述」—— 哪一列是什么类型、占几个字节、要不要按 8 字节对齐、是不是可能为空。这份描述在 PostgreSQL 里叫元组描述符（TupleDesc），而按它排出来的字节叫堆元组（HeapTuple）。
执行器每处理一行，都要做两件相反的事。有时手里有若干个值（比如某个函数的结果、或者从别的元组里取出的几个列），要把它们按描述符排成一段能存进页的字节 —— 这叫形成元组。另一些时候手里是一段字节，要把它还原成逐个值给上层看 —— 这叫解构元组。这两件事在查询执行中每秒发生无数次，所以它们的实现非常在意细节：怎么尽量少读元数据、怎么只为真正出现的空值付空间、怎么更快地跳过那些长度已知且没有空值的列。
这一页讲描述符里的两层结构（完整属性与给热路径用的紧凑副本）、元组的头部与空值位图、各列的数据如何按对齐规则排在数据区里、形成元组的三步与解构元组的推进方式。它不涉及页面布局（行指针、空闲空间），也不展开 TOAST 的完整机制与行类型的类型系统部分。

## 数据结构长什么样

### `TupleDesc` 与它的两层属性数组

`TupleDescData` 的字段：`natts`（列数，只含用户属性，不含系统列）；`tdtypeid` 与 `tdtypmod`（这份描述符对应的行类型；具名行类型时 `tdtypeid` 是它的类型 OID、`tdtypmod` 为 -1；匿名行类型时 `tdtypeid` 是 `RECORDOID`，`tdtypmod` 依情况而定）；`tdrefcount`（引用计数，-1 表示不计数）；`constr`（约束相关的非空标记）；`defaults`（默认值表达式，可为空）；`tdhasoid`、`tdver`（版本号）；`attrs[FLEXIBLE_ARRAY_MEMBER]`（每个属性一个 `Form_pg_attribute`，即 `FormData_pg_attribute`）；以及 `compact[FLEXIBLE_ARRAY_MEMBER]`（每个属性一个 `CompactAttribute`）。目录来源的属性完整而宽：里面有属性名、类型 OID、统计信息、存储方式、默认值指示等。`CompactAttribute` 只留热路径要用的：`attcacheoff`（在该元组里的固定偏移，未知为 -1）、`attlen`（定长字节数，变长为 -1，cstring 为 -2）、`attbyval`、`attalignby`（对齐字节数）、位字段 `attispackable`（存储方式不是 PLAIN，可压成短头）、`atthasmissing`、`attisdropped`、`attgenerated`、以及 `attnullability`（非空约束状态：无约束、有约束、有效、无效四种字符）。修改完整属性后必须重新生成紧凑副本；`TupleDescFinalize` 负责整理出最终状态。

### `HeapTupleHeaderData` 与 `HeapTupleData`

行头（存在页里、随元组存）的字段：`t_choice`（一个联合，普通行里放堆事务字段，也可能是其他用途）、`t_ctid`（这一行自己或更新后新版本的位置）、`t_infomask`、`t_infomask2`、`t_hoff`（用户数据起点相对行头起始的字节偏移，含头部与空值位图并已对齐）、`t_bits`（柔性数组，空值位图的起始）。`t_infomask` 与布局相关的位：`HEAP_HASNULL`（有空值位图）、`HEAP_HASVARWIDTH`（有变长列）、`HEAP_HASEXTERNAL`（有指向外部的 TOAST 引用）、旧式的 `HEAP_HASOID_OLD`。`t_infomask2` 的低位存这一行有多少属性。与行头相对，`HeapTupleData` 是内存里的「元组句柄」：`t_len`（这一行连同头部的总长）、`t_self`（它的 TID）、`t_tableOid`、以及指向行头的 `t_data`。

### 空值位图

只有行头 `HEAP_HASNULL` 被置上（也就是这一行至少有一个空值）时，空值位图才存在。位图紧跟在行头之后，第 i 个属性占第 i 位（从 0 开始），为 1 表示该列为空。位图长度按属性个数换算，再按 `MAXALIGN` 向上对齐，所以数据区总是从一个对齐后的地址开始。每一行内部，位图的长度只取决于描述符的列数，而不是本行真的有哪个列为空。位图之后就是数据区，`t_hoff` 标记的正是这个起点。

### 数据区里的布局规则

数据区按属性顺序排列。每一列的起始位置要先按其对齐要求（`attalignby`，通常是 1、2、4、8）补齐到相应倍数。固定长度的按值类型（`attbyval`）直接把 Datum 的值作为若干个字节写进去；定长但按引用传递的类型，以及所有变长类型，Datum 是一个指向实际内容的指针，写进数据区的是指针所指的那些字节。变长值（varlena）自身有头：常规形式是 4 字节（含总长与标志位），短的形式是 1 字节头条目，能覆盖最长 126 字节的数据。只有可压缩的存储（`attispackable`）才允许用短头，而且短头不保证满足类型的对齐要求 —— 读取方必须从头字节判断格式。被 TOAST 到外部表的值在数据区里只占一个很小的引用结构（一个带有外部标志的变长头），真正的内容在 TOAST 表里。内存中的「展开值」（expanded object，某些类型的特殊内存表示）在形成元组时会被先展平成普通的变长表示。

## 机制是什么



`TupleDescData` 保存 `natts`、复合类型标识、typmod、引用计数、版本、约束和属性数组；每列的 `FormData_pg_attribute` 含 `atttypid`、`attlen`、`attbyval`、`attalign`、storage 等信息。`CompactAttribute` 是面向热路径的紧凑副本，保存长度、by-value、对齐字节数、是否可 pack、missing/drop 标志及空值约束状态；修改完整属性后必须重新填充 compact 版本，并在使用前 `TupleDescFinalize`。

数据区按属性顺序排列，固定长度值按 attalign 对齐；varlena 可能使用短头形式而省略常规对齐，展开值在形成 tuple 时会被 flatten。null bitmap 仅在 tuple 含 NULL 时出现，每个属性对应一位；tuple header 的 `t_hoff` 指向对齐后的用户数据起点，`t_infomask` 标出 null、变长或外部值等实际布局特征。此处不讲 page line pointer、页内空闲空间偏移或元组在页中的安放管理。

这页讲的是内存里一种「自描述字节串」的编码：头里有一部分位告诉你「这段数据有什么特殊情况」（有没有空值、有没有变长、有没有外部引用），描述符提供其余的结构信息（每列的类型、长度、对齐），两者合起来就能把字节还原成值。为什么不全靠描述符？因为同一张表的行在数据区上的实际排法并不总是相同：某行可能没有某个变长值、可能用了短头、可能把大值挪到了外部，这些都会让后面的列偏移变化。所以「实际怎么排」必须由代码边走边算，而头里的标志与值的头字节是判断依据。

这页讲的是内存里一种「自描述字节串」的编码：头里有一部分位告诉你「这段数据有什么特殊情况」（有没有空值、有没有变长、有没有外部引用），描述符提供其余的结构信息（每列的类型、长度、对齐），两者合起来就能把字节还原成值。为什么不全靠描述符？因为同一张表的行在数据区上的实际排法并不总是相同：某行可能没有某个变长值、可能用了短头、可能把大值挪到了外部，这些都会让后面的列偏移变化。所以「实际怎么排」必须由代码边走边算，而头里的标志与值的头字节是判断依据。

另一个角度看，这套编码是「按列顺序的紧凑布局」，它与定长槽位的行格式正好相反：每列只占它实际需要的空间（空值完全不占），相邻列紧密贴在一起，代价是定位第 k 列必须先走过前 k-1 列（或依赖那套只对前缀有效的偏移缓存）。这让它在存储上很省，特别是表里有很多空值或短字符串时；但在随机访问一个靠后的列时要付出遍历的代价。

## 怎么实现的



1. 描述符创建或复制时，以 `natts` 分配 `TupleDescData` 与 `FormData_pg_attribute` 数组；`CreateTupleDescCopy` 平拷属性后清除不属于该轻量副本的 defaults/constraints 等字段，逐列重建 `CompactAttribute` 并 finalize。带约束的深拷贝由另一接口处理。
2. `heap_compute_data_size` 按列遍历 Datum/isnull：NULL 不占数据区；packable varlena 可按短头大小估算且无需通常对齐；展开对象按 flatten 后尺寸计算；其余值根据 `attalignby`、`attlen` 计算填充与长度，并用溢出检查防止 tuple 超过允许分配大小。
3. tuple 构造者为 header、可能存在的 null bitmap 和数据区计算空间，并将数据区预先清零；`heap_fill_tuple` 顺序处理每个值，维护 null bitmap 的位掩码，写入 by-value 或复制 by-reference 内容，并设置 `HEAP_HASNULL`、`HEAP_HASVARWIDTH`、`HEAP_HASEXTERNAL` 等提示位。对 varlena 可按 storage 元数据转换为 short header，expanded value 则复制 flatten 内容。
4. `TupleDesc` 的缓存偏移 `attcacheoff` 只对可确定的前缀属性使用；NULL、missing 与变长值可能使后续偏移不能固定。`TupleDescFinalize` 计算首个不可缓存 offset/首个非保证属性，形成/读取期间可使用 `CompactAttribute` 的预计算字段避开重复访问宽属性结构。
5. `heap_deform_tuple` 先比较 tuple 实际属性数与 descriptor 数，避免写出调用方数组；优先直接读取缓存偏移前缀，再按对齐及实际长度推进变长区间，遇 null bitmap 位时返回 null，descriptor 比 tuple 多出的尾列按 missing value 或 NULL 补足。
6. `FreeTupleDesc` 要求非正引用计数并释放约束、默认值表达式、missing 值等子结构；引用计数型描述符经 `Incr/DecrTupleDescRefCount` 与 `ResourceOwner` 配对，引用归零后才释放。`equalTupleDescs` 除列数/类型/version 外逐列比较布局与属性语义，版本变化也会使描述符不相等。

补充几个实现上的小点。第一，「紧凑属性」并不是另一套元数据：它由 `TupleDescFinalize` 从完整属性填出来并计算好偏移缓存，删改列之后（比如 `ALTER TABLE` 后重建描述符）会重新做一遍。`TupleDescCompactAttr` 之类的访问器取的就是这个数组。第二，`t_hoff` 里含位图并且已对齐，这个设计让「找到数据区起点」只需读一个字段，而不必每次去算列数与对齐。第三，空值位图的位序：第 0 个属性在第 0 位（最低位），按位索引时与列下标一一对应。

还有关于共享：解构时返回的 Datum 很多是指向元组内部的指针，所以它不能单独释放；如果调用者要长期保留某个列的值，必须用 `datumCopy` 这类函数复制一份，或使用能拷贝数据的类型输入函数。这在执行器里是一个常见的坑：把解构出的 Datum 存进跨行的状态，而行已被释放或槽被重用。

补充几个实现上的小点。第一，「紧凑属性」并不是另一套元数据：它由 `TupleDescFinalize` 从完整属性填出来并计算好偏移缓存，删改列之后（比如 `ALTER TABLE` 后重建描述符）会重新做一遍。`TupleDescCompactAttr` 之类的访问器取的就是这个数组。第二，`t_hoff` 里含位图并且已对齐，这个设计让「找到数据区起点」只需读一个字段，而不必每次去算列数与对齐。第三，空值位图的位序：第 0 个属性在第 0 位（最低位），按位索引时与列下标一一对应。

还有关于共享：解构时返回的 Datum 很多是指向元组内部的指针，所以它不能单独释放；如果调用者要长期保留某个列的值，必须用 `datumCopy` 这类函数复制一份，或使用能拷贝数据的类型输入函数。这在执行器里是一个常见的坑：把解构出的 Datum 存进跨行的状态，而行已被释放或槽被重用。

再补一点 `heap_form_tuple` 周边的情况：它返回的 `HeapTuple` 是一份独立的、自己带长度字段的内存拷贝（不是页里的那一条）。在页里读出的元组是页内的字节、由页缓冲区支撑；而 `heap_form_tuple` 造出来的元组是单独分配的「自包含」副本，可以被随意传递或存进内存表。两者的行头格式完全一样，所以各种形成、解构、比较函数对它们一视同仁。

## 一次操作里数据怎么变

### 形成元组：heap_form_tuple

输入是一个 `Datum` 数组与一个 `isnull` 数组（每个非空 Datum 已指向或包含相应类型的值）。第一步是 `heap_compute_data_size(tupleDesc, values, isnull)`：遍历每个属性，空值跳过；否则按紧凑属性决定怎么算 —— 按值传递或定长按引用传递的值按其长度加对齐填充计算；变长值先看长度再决定是否可能用短头（可压缩且很短时按短头算），对齐要求同样按可能的短头考虑；展开对象按其展平后的长度计算。全部累加，并做溢出检查（元组大小不能超过允许的最大值）。这一步的结果是数据区长度。

第二步是分配。总空间 = 行头（`SizeofHeapTupleHeader`）+ 空值位图（若有空值，长度按列数算并对齐）+ 数据区长度。分配后用 `t_infomask` 记下三个标志：有任一空值则置 `HEAP_HASNULL`，有任一变长列则置 `HEAP_HASVARWIDTH`，有任何外部引用则置 `HEAP_HASEXTERNAL`。把 `t_hoff` 算好（行头 + 位图，对齐）。数据区被清零 —— 定长值之间的对齐空洞因此是确定的零，不会泄露内存内容。空值位图也清零。

第三步是 `heap_fill_tuple(tupleDesc, values, isnull, data, &infomask, &bitmap)`。它按列循环（下标 0 到列数减一）：为空的列把位图对应位置 1 然后跳过（不占数据区）；否则先按该列的对齐要求补齐位置（如果这个列是短头变长值，按规则可能不补到 4 字节），若 `attbyval` 则把 `values[i]` 的若干个字节写入；否则按 `attlen` 把指针指向的内容复制进去（定长按引用）；变长为 -1 时读它的头得到长度，若允许短头且很短就转成短头形式再复制，否则整块复制；`attlen` 为 -2（cstring）时按字符串长度加终止符复制；展开值先展平再复制；外部值则直接复制它的引用头并更新标志。函数结束时把最终的 `t_infomask` 与位图交回给调用者，由调用者写进行头。

### 解构元组：heap_deform_tuple

输入是元组、描述符、输出 Datum 数组与 isnull 数组。它先取行头，比较行头 `t_infomask2` 里的属性数与描述符的 `natts`：如果元组里存的属性比描述符少（某些情况下旧元组与较新的描述符），后面缺的按「missing 值或 NULL」处理；如果多于，多出的忽略。然后数据指针从元组起始加 `t_hoff` 开始（空值位图位于 `t_hoff` 之前）。循环每个属性：先看空值位图这一位是否为 1，是则输出 `isnull[i] = true` 并跳到下一列，偏移不变；否则按紧凑属性里的 `attcacheoff` —— 如果它是有效值（即这一列属于可以预先算定偏移的前缀），直接把位置设为那个偏移；否则按当前列的对齐要求补齐并从前一列之后算起。读值：按值传递的类型按 `attlen` 取若干字节组装成 Datum；固定长度按引用与变长类型则得到一个指向数据区对应位置的指针作为 Datum —— 变长的要先用头部算出总长度才能知道下一列从哪里开始（短头还是常规头看头字节），定长的长度已知。如此推进，直到所有列。返回后，有些 Datum 指向元组内部，调用者不必（也不应）释放；元组被释放后这些指针也随之失效。

### 描述符的创建、复制与清理

`CreateTupleDesc(natts, attrs)` 分配描述符并挂上给定的属性数组；`CreateTupleDescCopy` 是浅复制 —— 复制属性数组，但把只属于深副本的约束、默认值等指针清掉，然后重建紧凑属性并做最终化；需要带约束的拷贝则用另一接口走深复制并管理那些子结构的引用。`TupleDescFinalize` 在紧凑属性里算出可以缓存偏移的属性前缀（把定长、非空、且前面没有变长值的列算出确切偏移），以及第一个「不保证偏移」的属性位置 —— 这样解构时一遇到这个位置之后的列就不再信任 `attcacheoff`。`FreeTupleDesc` 释放描述符以及它拥有的约束、默认值、missing 值等子结构，前提是引用计数已不大于零；带引用计数的描述符由 `IncrTupleDescRefCount` 与 `DecrTupleDescRefCount` 成对增减，并通过资源拥有者机制在出错时自动归还。`equalTupleDescs` 逐项比较两个描述符是否等价：列数、类型标识、版本、每列的类型、长度、对齐、存储方式、是否可空、missing 值等，风格上与目录里的属性行比较类似，但会忽略类型修饰与引用计数这类不影响元组布局的字段。

## 边界与常见误解

- 以为描述符只描述列的数据类型：不，它还决定每列的对齐、是否按值传递、是否可以压缩短头、有没有 missing 值 —— 这些全都影响字节布局。
- 以为 `CompactAttribute` 是独立的一份真相：不是。它是从完整属性派生的缓存，改了完整属性不重新生成它，后续造元组就会用旧信息。
- 以为每行都带空值位图：不是，只有出现空值时才带；全非空的行没有位图。
- 以为空值在数据区里占一个固定位置：不是。空值的列不占数据区，只有位图里的一位。
- 以为变长值总是 4 字节头且按 4 字节对齐：不是。短的变长值可以用 1 字节短头，此时通常不补齐到 4 字节；读取时要从头字节判断。
- 以为 `heap_deform_tuple` 会复制所有列的数据：不会。按引用的列与变长列往往直接指向元组内部，元组释放后这些指针失效。
- 以为描述符列数与元组里实际属性数总是一致：不一定，解构时会做比较；多的忽略、少的按 missing 或空补。
- 以为 `heap_compute_data_size` 只是求长度：它还要做溢出检查，并处理展开值的展平长度。
- 以为 `attcacheoff` 对所有列都有意义：只有前面都是定长非空的前缀才会算好偏移，遇到空值或变长值就不再可靠。
- 以为形成的元组在数据区之外没有别的变化：它还会根据实际内容设置三个状态位（空值、变长、外部引用），反映真实布局。

## 关键取舍


- 源码事实：TupleDesc 同时保存完整 `FormData_pg_attribute` 与小型 `CompactAttribute`，源码要求改变完整属性后刷新紧凑副本。架构推论：以重复元数据换取 tuple 形成/解构热路径少读、更紧凑的工作集；只保留完整属性可减少副本维护，但每列处理需做更多地址计算并触及更大的结构。
- 源码事实：`attcacheoff` 仅在确定属性前缀有效；遇到 NULL、变长、missing 等因素会从较早位置扫描并重算。架构推论：选择对稳定前缀快速解码，同时不强行维护每种 tuple 的完整偏移索引；若为所有 tuple 保存 offset 表，空间成本会随属性数增加，且 tuple 内容变化仍需对应维护。
- 源码事实：null bitmap 只在 tuple 有 NULL 时设置，属性数据按对齐规则紧密编码；NULL 不写入数据区。架构推论：通过条件性 bitmap 与省略 null 数据节省常见 tuple 空间，代价是读取时必须结合 header/null 位恢复属性位置；固定宽度槽位会让随机定位简单，却会浪费大量 NULL 与短 varlena 空间。
- 源码事实：`equalTupleDescs` 把 `tdtypmod`、`tdrefcount` 排除比较，但会检查 descriptor version、attlen/attbyval/attalign 等。架构推论：相等性针对可安全重用的行类型/layout，而不是内存对象完全相同；若把引用计数也纳入，就会让纯生命周期差异阻止描述符复用。

- **两份属性（完整 + 紧凑）**：热路径循环读的是更小、更紧凑的数据；代价是修改完整属性后必须同步紧凑副本。
- **偏移缓存只用于确定前缀**：常见的无空值定长前缀可以 O(1) 定位；代价是遇到空值或变长就要从头算。
- **条件性空值位图**：没有空值的行省掉整张位图；代价是读取时要用一个头里标志分支。
- **短头变长**：小值省 3 个字节且省对齐；代价是读取必须先看头字节判断格式。
- **不复制解构结果**：避免每次读取的拷贝成本；代价是 Datum 的生命周期与元组绑定。
- **数据区预清零**：确定的方式填对齐空洞；代价是多写一遍。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/common/heaptuple.c` | `heap_compute_data_size` | 按 NULL、packing、expanded value 与属性对齐规则计算 tuple 数据区长度并检查溢出。 |
| `src/backend/access/common/heaptuple.c` | `heap_fill_tuple` | 写入 null bitmap 与每个属性的物理表示，并更新 tuple 内容标志位。 |
| `src/backend/access/common/heaptuple.c` | `heap_deform_tuple` | 依据 descriptor 缓存偏移、bitmap 和属性长度把物理 tuple 还原为 Datum/null 数组。 |
| `src/backend/access/common/tupdesc.c` | `CreateTupleDescCopy` | 复制属性元数据但清理约束/默认值类字段，再重建 compact 属性与版本缓存。 |
| `src/backend/access/common/tupdesc.c` | `FreeTupleDesc` | 释放 descriptor 及其约束、默认值和 missing value 子对象。 |
| `src/backend/access/common/tupdesc.c` | `equalTupleDescs` | 判断两个 descriptor 的属性、物理布局及相关约束/version 是否兼容。 |

## 与主核 / AI 的关系


主核没有 PostgreSQL 关系列描述符及这种 tuple data area 编码的直接对应物。可以参考用紧凑元数据支撑热路径、区分逻辑 schema 与物理编码的设计；不要将 PostgreSQL 的 varlena 对齐、null bitmap 或行类型版本规则套用于主核对象。

这里展示的是「结构描述（schema）与编码数据分离」的经典做法，但编码是面向空间与访问速度的定长/变长混合布局，而不是自描述格式。它的读取代价取决于数据的形状：定长非空的前缀最快，后面遇到变长与空值就要逐段算。凡是「一大段扁平字节 + 一个外置的描述」的设计，都会遇到类似的问题：怎么缓存偏移、怎么用便宜的标志表示布局上的特例。

## 参考



- [PostgreSQL 文档：数据库物理存储布局](https://www.postgresql.org/docs/current/storage-page-layout.html) —— 说明 heap tuple header 与 tuple data 的物理组织。
- [PostgreSQL 官方源码：tuple descriptor 定义](https://github.com/postgres/postgres/blob/master/src/include/access/tupdesc.h) —— 支撑 TupleDescData、CompactAttribute 与引用生命周期字段。

- [PostgreSQL 源码：tupdesc.h](https://github.com/postgres/postgres/blob/master/src/include/access/tupdesc.h)
- [PostgreSQL 源码：heaptuple.c](https://github.com/postgres/postgres/blob/master/src/backend/access/common/heaptuple.c)
- [PostgreSQL 源码：htup_details.h](https://github.com/postgres/postgres/blob/master/src/include/access/htup_details.h)
- [PostgreSQL 官方文档：数据库物理存储（开发者概述）](https://www.postgresql.org/docs/current/storage.html)

- [PostgreSQL 源码：tupdesc.h](https://github.com/postgres/postgres/blob/master/src/include/access/tupdesc.h)
- [PostgreSQL 源码：heaptuple.c](https://github.com/postgres/postgres/blob/master/src/backend/access/common/heaptuple.c)
- [PostgreSQL 源码：htup_details.h](https://github.com/postgres/postgres/blob/master/src/include/access/htup_details.h)
- [PostgreSQL 官方文档：数据库物理存储（开发者概述）](https://www.postgresql.org/docs/current/storage.html)

