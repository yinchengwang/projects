---
project: postgres
feature: range-and-multirange
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/adt/rangetypes.c
    symbols: [range_in, range_out, range_contains]
  - path: src/backend/utils/adt/multirangetypes.c
    symbols: [make_multirange, multirange_contains_elem]
---

# 范围类型

<figure class="wiki-viz" data-viz="postgres-l07-range-and-multirange" data-kind="flow-chart" data-title="范围类型"></figure>

## 一句话职责


范围类型以一对可包含或不包含的边界表示连续区间，多重范围则把多个互不重叠的区间装进一个规范化值。

讲范围与多范围类型：RangeType/RangeBound/flags 的布局、range_in/out 与 canonical 规范化、range_contains 等区间谓词、MultirangeType 的有序不重叠不变量与构造期合并、二分查找。

## 先讲个场景

「今天下午 3 点到 5 点被占了」「这个编号属于 100 到 200 之间」——这类「一段连续的值」用范围类型（`range`）表示最自然：`int4range`、`tstzrange`、`daterange`、`numrange` 等（也可以 `CREATE TYPE ... AS RANGE` 自定义）。文本形式是 `[1,10)` 这样的区间：方括号表示包含该端，圆括号表示不包含，`empty` 是空区间，留空的一端表示无界（如 `(,5]`）。还有「多范围」（`multirange`）：若干互不重叠、有序的区间，如 `'{[1,3), [5,7)}'`。

`RangeType` 是一个 `varlena`：除了 `rangetypid`（是哪种范围类型）之外，它存放着「按子类型长度与对齐排列的 0 到 2 个边界值」，最后一个字节是标志（空、下界含、上界含、下界无穷、上界无穷）。`MultirangeType` 类似，但要存多个区间及它们的段信息。一个关键设计是**规范化**：在 `make_range` 构造时，内置的 canonical 函数会按子类型比较规则把数学上等价的写法统一成同一种形式 —— 对 `int4range`，`[1,9]` 规范化为 `[1,10)`，而 `[1,1)` 变成 `empty`。规范化的结果是「同一个数学区间只有一种二进制表示」，于是等值比较（`=`）、包含（`@>`）、索引都能建立在确定的表示上。

范围机制自己负责表示、I/O 与区间级谓词；『两个边界值谁大谁小』的比较是子类型的事 —— 它通过 `typcache` 里的 `rng_cmp_proc_finfo` 和 collation 来做。

## 数据结构长什么样


### `RangeType` 的字节布局与 flags

`RangeType`（`rangetypes.h`）是 `varlena`，紧随 `vl_len_` 的是一个 `Oid rangetypid`（这个范围属于哪种范围类型 —— 因为 `range_in` 等函数是通用的，看到值时必须知道它是 `int4range` 还是 `daterange`）。然后是边界值：若下界/上界存在（不是无界、也不是空），下界值与上界值按子类型的长度与对齐依次存放（可能为变长 varlena，也可能按值传递）。最后 1 字节是 `flags`：`RANGE_EMPTY`（空）、`RANGE_LB_INC`（下界包含）、`RANGE_UB_INC`（上界包含）、`RANGE_LB_INF`（下界无界）、`RANGE_UB_INF`（上界无界）。空区间没有边界值，只有 `RANGE_EMPTY`。`RangeBound` 是内存里的边界表示：`Datum val`、`bool infinite`、`bool inclusive`、`bool lower`；`range_deserialize(RangeType *rng, TypeCacheEntry *typcache, RangeBound *lb, RangeBound *ub, bool *empty)` 把它拆成两个 `RangeBound`；`range_serialize` 反过来。`MultirangeType`：`vl_len_`、`Oid multirangetypid`、`uint32 rangeCount`、随后是每段的 `RangeType` 数据（或每段的 flags/偏移/长度条目 + 边界数据，具体是「每段一个 RangeType」的紧凑拼接），对齐按子类型。`multirange_get_range`/`multirange_get_bounds` 从多范围里取出第 i 段。

### 子类型信息：`TypeCacheEntry.rangeInfo`

范围类型的 `TypeCacheEntry`（在 `typcache.c` 里 `load_typcache_rangetype` 填充）有 `rangeInfo`（`TypeCacheRangeInfo`）：`subtype`（子类型 OID）、`typrelid`（范围类型自身的 pg_class 行？）、`rng_collation`、`rng_cmp_proc_finfo`（子类型的比较函数 `FmgrInfo`，由 `subtype_opclass` 的 opfamily 里的比较过程得到）、`rng_canonical_finfo`（规范化函数 `FmgrInfo`，可空）、`rng_subdiff_finfo`（子类型减法，用于 GiST 的距离）。`range_get_typcache(fcinfo, rngtypoid)` 取这个缓存项，若参数是 NULL 或不是范围类型就报错。对这些信息的依赖解释了「自定义范围类型时必须指定 `subtype_opclass`（从而定出比较函数）」—— 比较、规范化、包含判定都要用。

### `pg_range` 目录与范围类型的登记

每个范围类型在 `pg_type` 里有一行（`typtype = 'r'`），并在 `pg_range` 里有一行描述它的子类型与配套函数：`rngtypid`（范围类型 OID）、`rngsubtype`（子类型 OID）、`rngmultitypid`（对应的多范围类型 OID）、`rngcollation`（比较边界用的 collation）、`rngsubopc`（子类型的操作类 —— 决定比较函数）、`rngcanonical`（规范化函数 OID，可为 0）、`rngsubdiff`（子类型差值函数 OID，用于 GiST 的距离）。多范围类型在 `pg_type` 里 `typtype = 'm'`，在 `pg_range` 里通过 `rngmultitypid` 被关联到范围类型。`typcache` 的 `load_typcache_rangetype` 就是从 `pg_range` 读这些，填进 `TypeCacheRangeInfo`：`subtype`、`rng_collation`、`rng_cmp_proc_finfo`（用 `rngsubopc` 的 opfamily 的 BTORDER_PROC 得到）、`rng_canonical_finfo`、`rng_subdiff_finfo`。创建范围类型时（`CREATE TYPE AS RANGE`）由 `DefineRange` 写入 `pg_type` 与 `pg_range`，并自动创建同名的多范围类型。

### `MultirangeType` 的段信息

`MultirangeType` 在 `varlena` 头后是 `Oid multirangetypid`、`uint32 rangeCount`，接着是 `rangeCount` 个 `RangeType` 数据（每段其实就是一个 `RangeType` 的完整字节：它自带 `rangetypid`？？ —— 实现里多范围的各段是不带 `rangetypid` 的「裸边界 + flags」紧凑形式，通过 `multirange_get_range` 临时构造一个 `RangeType *` 来访问）。多范围的 `multirange_get_range(mr, &typcache, i)` 返回第 i 段的 `RangeType *`（可能是原位指针或临时拷贝），`multirange_get_bounds` 直接取第 i 段的下界/上界 `RangeBound`（不必构造 `RangeType`）。因为各段共享同一个 `rangeCount` 与多范围类型，所以多范围的存储比「一个 `RangeType[]` 数组」更紧凑（不重复每段的类型 OID）。`multirange_is_empty` 判断 `rangeCount == 0`。

## 机制是什么



`RangeType` 是 varlena 值：头部之后紧跟自身类型 OID，随后是按元素类型对齐的零到两个边界值，末字节是标志位（`RANGE_EMPTY`、`RANGE_LB_INC`、`RANGE_UB_INC`、`RANGE_LB_INF`、`RANGE_UB_INF`）。序列化时 `make_range` 会按子类型比较规则做规范化（如空区间统一表示、边界可取整），因此同一个数学区间只有一种规范二进制形式。

`MultirangeType` 保存 `multirangetypid`、`rangeCount`、每段的 flags 与偏移/长度条目，以及按子类型对齐的边界数据；构造时先排序再合并相邻或重叠的段，保证内部各段互不重叠且有序。范围机制负责区间表示与区间级谓词，不负责子类型的比较实现（由 typcache 中的 `rng_cmp_proc_finfo` 与 collation 提供），也不负责 GiST 索引页结构。

范围类型把「一段连续区间」作为一个值：`RangeType` 存了它所属的范围类型 OID、0~2 个边界值、以及一个标志字节（空 / 两端是否含 / 两端是否无界）。它依赖子类型的比较函数（通过 `typcache` 的 `rangeInfo`）来判断边界的次序与包含关系，并可配置一个 **canonical 函数** 在构造时把等价的边界形式统一（如 `int4range` 把 `[1,9]` 改成 `[1,10)`）—— 规范化的结果是同一数学区间有唯一的二进制表示，于是等值比较与索引能用确定的方式做。`multirange` 是「一组有序、互不重叠、不相邻的区间」，构造（`make_multirange`）时先排序、去空、合并相邻/重叠段，之后判断元素是否在集合内可以用二分查找（`multirange_bsearch_match`）。区间级谓词（`@>`、`<@`、`&&`、相邻、并/交/差）都在规范化后的表示上做；特别注意空区间按集合语义是任何集合的子集。

范围类型是一个「由**子类型比较**决定语义」的容器类型：`RangeType` 里只存边界值与几个标志位，而「两个边界谁在前」「含不含端点时怎样比较」「是否为空（下界 >= 上界）」都必须通过子类型的比较函数（`typcache` 的 `rng_cmp_proc_finfo` 加 `rngcollation`）来判断。为了让「同一个数学区间有唯一的表示」，它支持一个可选的 **canonical 函数**（如 `int4range` 的 `int4range_canonical`）：在构造（`make_range`）时调用，把等价的边界形式统一（例如把含上界的 `9` 改成不含的 `10`）。`multirange` 在这个基础上再加上一条不变量：**各段有序、互不重叠、不相邻** —— 由 `multirange_canonicalize` 在构造时保证（排序、去空、合并相邻/重叠），使得「元素是否在集合里」可以用二分查找（`multirange_bsearch_match`），而不是逐段扫描。区间级谓词（包含、重叠、相邻、并/交/差）全部建立在「边界比较」与「规范化」之上；空区间按集合语义处理（空是任何集合的子集）。

## 怎么实现的



1. `range_in` 用 `get_range_io_data` 缓存子类型的输入函数与 typioparam，`range_parse` 解析 `[`/`(`、边界文本、`]`/`)` 以及 `empty`、无穷边界，产出 flags 与两个边界字符串。
2. 对存在的边界调用子类型输入函数，构造 `RangeBound`（`val`、`infinite`、`inclusive`、`lower`），再交 `make_range` 做规范化与序列化；解析失败或子类型输入失败时按 escontext 返回 NULL 或报错。
3. `range_out` 反向：`range_deserialize` 把二进制拆成两个 `RangeBound` 与 empty 标志，按 flags 判断是否有界，调用子类型输出函数后由 `range_deparse` 拼成外部文本。
4. `range_contains` 取本范围的 typcache 后调 `range_contains_internal`：若被包含范围为空则恒真（空集是任何集合的子集），若容器为空则恒假；否则要求容器下界不大于对方下界、上界不小于对方上界，边界包含性由 `range_cmp_bounds` 一并处理。
5. `make_multirange` 先调 `multirange_canonicalize`：用 `range_compare` 对输入区间排序，丢弃空区间，再用 `range_adjacent_internal` 判定相接（无重叠的相邻区间）并 `range_union_internal` 合并，有重叠的同样合并，有间隙的则作为新段保留。
6. 规范化后 `multirange_size_estimate` 计算总尺寸并 `palloc0` 分配，写入类型 OID、段数与边界数据。`multirange_contains_elem` 在非空多重范围上调用 `multirange_bsearch_match`，以 `multirange_elem_bsearch_comparison` 对有序段二分查找，命中时要求元素落在该段的下界（含）与上界（含/不含）之内。

实现要点：**`range_parse`** 只处理文本结构：识别第一个字符是 `[` 还是 `(`、最后一个字符是 `]` 还是 `)`、中间按逗号分成两个边界文本；`"empty"` 是空区间；边界文本为空串表示无界（置 `RANGE_LB_INF`/`RANGE_UB_INF`）；不检查边界值是否合法（那是子类型输入函数的事）。**`make_range`**：先按 flags 构造两个 `RangeBound`（有界时由子类型输入得到 `Datum`），若存在 canonical 函数则调用它（`canonicalize_range` 之类），再检查是否为空（下界 >= 上界 判 `empty`），最后 `range_serialize`。**`range_cmp_bounds`** 是「边界比较」的核心：先处理无穷/空/是否含边界的规则（例如相同值时「含」的边界大于「不含」的边界；无穷下界小于一切、无穷上界大于一切），再调子类型比较函数。**`range_contains_internal`**：`if (empty2) return true; if (empty1) return false;` 然后比较边界。**`range_adjacent_internal`**：两个非空范围 `A`、`B` 相邻当 `A.ub == B.lb` 且不重叠且不是「两边的同一端点都不含」（即至少一边包含那个挂在中间的端点）；实现上调 `range_cmp_bounds` 检查上界与下界的关系。**`range_union_internal`**：两个范围有重叠或相邻时返回它们的并（否则报错或由调用者判断）；`range_intersect_internal`、`range_minus_internal` 类似。**`multirange_canonicalize`**：`qsort` 输入区间（`range_compare` 按下界、上界排序），跳过空区间，然后线性扫描：若当前区间与累积结果相邻或重叠则 `range_union_internal` 合并；否则开始新段。**`make_multirange`**：`multirange_size_estimate` 估算总字节数（含每段的 `RangeType` 头、边界、段信息的开销），`palloc0` 分配，写 `multirangetypid`、`rangeCount`，再逐段拷贝 `RangeType` 字节（或写段偏移表）。**`multirange_bsearch_match`**：`lo = 0, hi = rangeCount - 1`，每步取中间段与该元素比较（`multirange_elem_bsearch_comparison`：元素与段的下界/上界比较），返回命中的段或不存在。

补充细节：**`range_parse` 不调用子类型**，它只切出「`[` 或 `(`、边界文本 1、边界文本 2、`]` 或 `)`」并处理 `empty`；对空串边界置 `RANGE_LB_INF`/`RANGE_UB_INF`。**`make_range` 的步骤**：`if (typcache->rangeInfo.canonicalFn)` 调 `FunctionCall4Coll`（`canonicalize_range` 传入下界、上界、empty 与 collation），然后检查 `empty`（若空则忽略边界），否则 `range_serialize`。**`range_serialize`**：计算大小（`sizeof(RangeType)` + 边界值大小 + 1 字节 flag），`palloc0`，写 `rangetypid`、边界值（按子类型的对齐与长度，`StoreAttribute` 式的 `CopyDatumTo`）、写 `flags`。**`range_deserialize`**：读 `flags`；若有下界（非 INF、非 EMPTY）则按对齐读出 `Datum`（变长边界用 `PG_DETOAST_DATUM`？ 边界通常已解包），构造 `RangeBound`。**`range_cmp_bounds`** 的核心规则：若两边都是无穷，比较谁更「无限」（下界的 -∞ 在下界比较里最小、上界的 +∞ 最大，这里用 `lower` 标志区分）；若一边无穷另一边有界则无穷更小/更大；若值相等则比较「是否含」（同值的含边界比不含「大」：作为下界时含的下界更小？ `inclusive` 的取舍按 `lower` 分支处理）；最后调子类型比较函数。**`range_contains_elem`**：把元素转成一个单点范围（对离散类型用 canonical 把 `[x,x]` 变成 `[x,x+1)`）或直接比较下界与上界（按 `lower`/`upper` 的包含规则）。**`multirange_canonicalize`** 的合并循环用的是 `range_cmp` 排序与 `range_adjacent_internal`/`range_overlaps_internal` 判断，合并用 `range_union_internal`；结果用一个临时数组（`RangeType **ranges`）收集，再算大小分配。**`multirange_contains_elem`**：先 `if (rangeCount == 0) return false;`，然后 `multirange_bsearch_match(mr, &elem, ...)` 定位候选段，命中后再用 `range_contains_elem` 或 `range_cmp_bound_values` 细判。

## 一次操作里数据怎么变


走一遍 `SELECT '[1,9]'::int4range @> 5` 与一个**多重范围构造**。

**int4range 的规范化**：`range_in("[1,9]", INT4RANGEOID, -1)` → `range_parse` 得下界 `"1"`、上界 `"9"`、flags = `RANGE_LB_INC | RANGE_UB_INC`（两端都含）→ 用 `int4in` 把两个字符串转成 `int4` → `make_range(typcache, &lb, &ub, empty, &result)`。`make_range` 里若 `typcache->rangeInfo.canonicalFn` 非空（`int4range` 配了 `int4range_canonical`），先调用 canonical 函数：它对「上界含」的 `9` 改为「上界不含的 `10`」（因为整数离散，`[1,9]` 与 `[1,10)` 等价），于是 `lb = {1, inclusive}`, `ub = {10, exclusive}`；再检查下界是否 >= 上界（是则 `empty = true`，不存边界）。最后 `range_serialize` 写：`rangetypid = int4range 的 OID`、下界 `int4 1`、上界 `int4 10`、`flags = RANGE_LB_INC`。结果就是规范化的 `[1,10)`。输出时 `range_out` 得到 `'[1,10)'`。`@> 5` 的右操作数是元素（`int4`）而不是范围：它走 `range_contains_elem`：把元素与下界/上界按子类型比较 `5 >= 1 && 5 < 10` → true。

**多重范围构造**：`SELECT '{[5,7), [1,3), [3,5), empty}'::int4multirange`。`multirange_in` → `range_parse`/`range_in` 逐段解析（`[5,7)`、`[1,3)`、`[3,5)`、`empty`）→ `make_multirange` → `multirange_canonicalize`：排序得 `[1,3), [3,5), [5,7)`；丢弃 `empty`；`[1,3)` 与 `[3,5)` 相邻（`range_adjacent_internal`：3 是前者的上界、后者的下界，且相接）→ `range_union_internal` 合并成 `[1,5)`；再与 `[5,7)` 相邻合并 → `[1,7)`。最后得到单段的 multirange `{[1,7)}`。之后 `multirange_contains_elem(5)` 用二分查找在有序段中定位 → 命中 → true。

**`numrange` 不做 canonical**：`'[1,9]'::numrange` 保持「上界含 9」—— 因为 `numeric` 是稠密的，没有「9 的后继」可以改写。于是 `'[1,9]'::numrange = '[1,10)'::numrange` 是 false，而 `int4range` 的对应比较是 true。

### 一次 `multirange` 的集合运算

`SELECT '{[1,3), [5,7)}'::int4multirange - '{[2,6)}'::int4multirange`（差集）：`multirange_minus` 把两个多范围都解析为有序不重叠的段（`[1,3)`、`[5,7)` 与 `[2,6)`），然后对第一个多范围的每一段与第二个多范围的每一段做 `range_minus`（若相交则可能「切出」多段结果：`[1,3) - [2,6)` 得到 `[1,2)`；`[5,7) - [2,6)` 得到 `[6,7)`），最后用 `make_multirange` 合并可能重复/相邻的结果段。结果两段 `[1,2)` 与 `[6,7)` 不相邻（中间有 2..6 的间隙）→ 保持两段：`{[1,2), [6,7)}`。若减出来两段相邻（如 `[1,2)` 与 `[2,3)`），`make_multirange` 会合并成 `[1,3)`。这再次体现「构造期规范化」：不管运算过程怎样产生段，最终都经 `make_multirange` 得到有序、不重叠、不相邻的标准形式。

### 一次 `range_send` 的二进制格式

`COPY ... WITH (FORMAT binary)` 导出 `int4range` 值时走 `range_send`：它先 `range_deserialize`，写 1 字节 `flags`（`RANGE_EMPTY`、`RANGE_LB_INC` 等），若不是空则对下界（若有）与上界（若有）各写一个子类型的二进制格式（用 `SendFunctionCall`）；子类型的二进制格式本身带 4 字节长度前缀。`range_recv` 反向：先读 flags、再按需读子类型边界值（调用子类型的 `typreceive`），最后由 `make_range` 规范化（所以二进制输入也会被规范化，例如收到 `[1,9]` 的 int4range 二进制会被规范成 `[1,10)`）。

## 边界与常见误解

- **误解：`[1,9]` 与 `[1,10)` 是不同的范围。** 对 `int4range` 是同一个（规范化为 `[1,10)`）；对 `numrange` 则不同（没有 canonical 函数，`numeric` 稠密无后继）。取决于范围类型的配置。
- **误解：范围可以含「无穷」边界值。** 无界用 `RANGE_LB_INF`/`RANGE_UB_INF` 表示（文本里留空，如 `(,5]`）；它与子类型的 `±Infinity` **值**不是一回事 —— 对有 `±Infinity` 的子类型（如 `float8range`），`'(-Infinity,5]'` 是含一个有限边界值的范围，而 `'(,5]'` 是无下界。
- **误解：空区间与其他范围的包含关系不确定。** 空集是任何集合的子集：`range @> empty` 恒真；`empty @> range` 仅当 `range` 也是 empty（容器为空则恒假）。
- **误解：多重范围可以无序或有重叠。** 不：构造时（`make_multirange`）保证有序、互不重叠、不相邻 —— 否则二分查找（`multirange_bsearch_match`）不成立。
- **误解：范围类型的比较/包含不需要子类型信息。** 需要：边界值的比较由子类型的 `rng_cmp_proc_finfo` 与 collation 决定。
- **误解：`range_in` 的错误都是格式化错误。** 边界的值本身由子类型输入函数解析（如 `daterange` 的边界必须是日期），子类型输入失败的错误会原样报出。
- **边界**：本页讲范围/多重范围的表示、I/O、规范化与区间级谓词。子类型的比较实现（`typcache`）、GiST 的 `range_ops` 索引页结构在别的页面。

## 关键取舍


- **源码事实：**构造路径统一做规范化（空区间表示、边界包含性调整），`make_multirange` 依赖排序后合并相邻/重叠区间。**架构推论：**以构造期的一次排序与合并成本，换取等值比较与包含判断可基于规范表示直接比较，索引（尤其 GiST）无需处理大量等价写法；若保留未合并的原始段，每次谓词都要先做归并。
- **源码事实：**`range_contains_internal` 先判空：被包含区间为空返回 true，容器为空返回 false，随后比较边界。**架构推论：**这与集合论语义一致，使 `contains` 对空区间有确定答案；若把空区间当作普通边界对，会出现上下界比较反常结果。
- **源码事实：**`multirange_contains_elem` 走二分查找而非逐段线性扫描。**架构推论：**段数增大时查询代价按对数增长，前提是规范化保证段有序；若允许无序多重范围，二分前提不成立，只能线性扫描。

- **源码事实：构造路径统一做规范化（空区间表示、边界包含性调整），`make_multirange` 依赖排序后合并相邻/重叠区间。** 架构推论：以构造期的一次排序与合并成本，换取等值比较与包含判断可基于规范表示直接比较，索引（尤其 GiST）无需处理大量等价写法；若保留未合并的原始段，每次谓词都要先做归并。
- **源码事实：`range_contains_internal` 先判空：被包含区间为空返回 true，容器为空返回 false，随后比较边界。** 架构推论：这与集合论语义一致，使 `contains` 对空区间有确定答案；若把空区间当作普通边界对，会出现上下界比较反常结果。
- **源码事实：`multirange_contains_elem` 走二分查找而非逐段线性扫描。** 架构推论：段数增大时查询代价按对数增长，前提是规范化保证段有序；若允许无序多重范围，二分前提不成立，只能线性扫描。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/adt/rangetypes.c` | `range_in` | 解析边界文本、调用子类型输入并规范化为 RangeType。 |
| `src/backend/utils/adt/rangetypes.c` | `range_out` | 反序列化边界并调用子类型输出拼接外部文本。 |
| `src/backend/utils/adt/rangetypes.c` | `range_contains` | 取 typcache 后执行区间包含的边界比较。 |
| `src/backend/utils/adt/multirangetypes.c` | `make_multirange` | 排序合并输入区间并序列化带 flags/偏移的多重范围。 |
| `src/backend/utils/adt/multirangetypes.c` | `multirange_contains_elem` | 在有序段上二分判断元素是否落在任一段内。 |

- `src/backend/utils/adt/rangetypes.c`：`range_in`、`range_out`、`range_recv`、`range_send`、`range_parse`、`range_deparse`、`make_range`、`range_serialize`、`range_deserialize`、`range_cmp_bounds`、`range_contains`、`range_contains_internal`、`range_contains_elem`、`range_overlaps`、`range_adjacent`、`range_union`、`range_intersect`、`range_minus`、`range_eq`、`range_cmp`、`range_lower`、`range_upper`、`int4range_canonical`、`numrange_canonical`。
- `src/backend/utils/adt/multirangetypes.c`：`multirange_in`、`multirange_out`、`make_multirange`、`multirange_canonicalize`、`multirange_contains_elem`、`multirange_bsearch_match`、`multirange_get_range`、`multirange_size_estimate`。
- `src/backend/utils/adt/rangetypes_gist.c`：`range_ops` GiST 操作类（`gist_range_consistent`、`gist_range_union` 等）。
- `src/backend/utils/cache/typcache.c`：`load_typcache_rangetype`、`TypeCacheRangeInfo`；`src/include/utils/rangetypes.h`：`RangeType`、`RangeBound`、`RANGE_*` 标志、`MultirangeType`。

## 参考

- [PostgreSQL 文档：范围类型](https://www.postgresql.org/docs/current/rangetypes.html) —— 说明范围/多重范围的边界包含性与空区间语义。
- [PostgreSQL 官方源码：多重范围实现](https://github.com/postgres/postgres/blob/master/src/backend/utils/adt/multirangetypes.c) —— 对照规范化合并与二分查找。

## 与主核 / AI 的关系


暂无直接对应。主核若引入区间类型，需要同时定义规范化规则与子类型比较契约，否则包含与索引谓词无法保持一致性。

范围类型的「规范化 + 集合语义」是很多人第一眼看错的地方：`int4range` 的 `[1,9]` 与 `[1,10)` 是同一个值，而 `numrange` 不是（因为 numeric 稠密）。规范化把「同一数学区间的多种写法」压成一种规范表示，之后比较/索引才确定；`multirange` 则用「构造时排序合并」保证有序、不重叠、不相邻的不变量，从而使二分查找（一个区间集合的成员判断）成立。对自研内核的启发：区间类型的关键不在「怎么存两个边界」，而在于「规范形式是什么、由谁定义（子类型比较 + 可选 canonical 函数）」，以及「空区间、无界、含/不含端点」这些边界情形必须逐个想清楚（尤其包含关系里空集是任何集合的子集这一点）。

