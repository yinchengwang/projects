---
project: postgres
feature: json-jsonb-types
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/adt/jsonb.c
    symbols: [jsonb_in, jsonb_out]
  - path: src/backend/utils/adt/jsonb_util.c
    symbols: [JsonbValueToJsonb, JsonbIteratorNext]
  - path: src/backend/utils/adt/jsonb_gin.c
    symbols: [gin_extract_jsonb]
---

# JSON/JSONB

<figure class="wiki-viz" data-viz="postgres-l05-json-jsonb-types" data-kind="flow-chart" data-title="JSON 与 JSONB"></figure>

## 一句话职责


jsonb 把 JSON 文本解析为可规范化存储的二进制容器，并提供遍历、文本还原与 GIN 倒排键抽取。

讲 jsonb 的二进制容器：Jsonb/JsonbContainer 头与 JEntry 布局、JsonbValue 与 pushJsonbValue 的规范化（键排序去重、标量根包装）、JsonbValueToJsonb/convertToJsonb 序列化、JsonbIteratorNext 的迭代器、jsonb_out 与 GIN 键项抽取。

## 先讲个场景

PostgreSQL 有两种 JSON 类型。**`json`** 保存你输入的原始文本：空白、键的书写顺序、重复键都原样保留，取出来与输入完全一样；代价是每次对它做操作都要重新解析那段文本。**`jsonb`** 则在输入时就解析并**规范化**：对象键排序、去重，标量根值被包成一个单元素数组，最终存成一个紧凑的二进制容器。之后读它、比较它、给它建 GIN 索引都更快，而且「值相同的 JSON 不管怎么写，二进制表示都相同」—— 这让等值比较和索引有了确定的语义。

`jsonb` 的二进制格式是 `Jsonb`（一个 `varlena`）里面包一个 `JsonbContainer`：容器头是一个 `uint32`，编码了「有几个子项」和「这是对象还是数组、根是不是标量」；随后是一个 `JEntry` 数组，每个子项一个，记录该子项的类型（字符串/数字/布尔/null/容器）与长度（容器则用结束偏移）；最后是数据区，按顺序放着各子项的字节（字符串内容、numeric、子容器）。解析的中间态是 `JsonbValue` 树（在 `pushJsonbValue` 的构造栈上拼装），完成后再 `JsonbValueToJsonb` 序列化进容器；输出时 `JsonbToCString` 把它重新渲染成文本。遍历则用一个只前进的迭代器 `JsonbIteratorNext`（内部用显式栈，而不是函数递归）。

## 数据结构长什么样



### `Jsonb`、`JsonbContainer` 与 `JEntry`

`Jsonb` 就是 varlena 包着一个 `JsonbContainer root`。`JsonbContainer` 以一个 `uint32 header` 开头：`JB_CMASK`（计数位，掩码为 `0x0FFFFFFF`）、`JB_FOBJECT`、`JB_FARRAY`、`JB_FSCALAR` 几个标志位；如果子项计数超出 `JB_CMASK` 的范围，头部就设置「扩展」标志（`JB_IS_ESTORED` 之类），并在后面额外放一个 `uint32` 存真实的计数。`JEntry` 是 `uint32`：`JB_ETYPE_MASK`（类型位）区分 `jentryString`、`jentryNumeric`、`jentryBool`、`jentryNull`、`jentryContainer`；`JB_OFFSET_STRIDE` 决定偏移位的粒度。非容器的子项：JEntry 存长度；容器子项：JEntry 存「结束偏移」（相对于数据区起点），这样子迭代器知道这个子容器的范围。数据区：字符串是「长度 + 字节」（长度由 JEntry 给出）、数字是一个 `Numeric` 的字节（`VARSIZE` 可知）、布尔/ null 没有数据（只靠类型位）。`JsonbPair`（JsonbValue 的 object 用）：`{JsonbValue key; JsonbValue value}`（key 总是 `jbvString`）。`JsonbIterator`（`jsonb_util.c`）：`enum jbvType type`、`uint32 header`、`JsonbContainer *container`、`uint32 *children`（JEntry 数组）、`int nElems`、`int curIndex`、`uint32 curDataOffset`、`uint32 endOffset`、`bool isScalar`、以及 `ilist *parent`（父迭代器链）。

### `JsonbValue` 的联合

`JsonbValue`：`enum jbvType type;` 与联合 `val`：`string`（`char *val`、`int len`）、`numeric`（`Numeric`）、`boolean`（`bool`）、`object`（`JsonbPair *pairs`、`int nPairs`、`int size`）、`array`（`JsonbValue *elems`、`int nelems`、`int rawScalar`）、`binary`（`JsonbContainer *data`）。`pushJsonbValue(JsonbParseState **pstate, JsonbIteratorToken seq, JsonbValue *jbval)` 是构造入口：`seq` 为 `WJB_BEGIN_ARRAY`/`WJB_END_ARRAY`/`WJB_BEGIN_OBJECT`/`WJB_END_OBJECT`/`WJB_ELEM`/`WJB_KEY`/`WJB_VALUE`，它维护一个 `JsonbParseState` 链表（每个 state 有 `contVal`（当前正在构造的 JsonbValue）、`next`（上层）、`unique_keys` 标志）。对象结束时执行「按长度与字节排序 + 合并重复键」（用 `lengthCompareJsonbString` 之类的比较），数组则保持元素顺序。

### `JEntry` 的编码细节与「长度 vs 结束偏移」

`JEntry` 是一个 `uint32`。低 2 位（`JB_OFFSET_STRIDE` 相关）是「是否是容器」与类型位：`jentryString`、`jentryNumeric`、`jentryBool`、`jentryNull`、`jentryContainer` 等常量；其余位是长度或偏移（`JE_GETENDOFF`/`JE_GETLEN` 之类的宏按类型解释）。对于**非容器**子项，JEntry 直接存字节长度（字符串的长度、numeric 的 `VARSIZE`）。对于**容器**子项，JEntry 存的是「结束偏移」（即该子容器在数据区中的结束位置，相对于数据区起点），而不是它的长度 —— 因为数据区里子容器的长度在递归写入时只有到写完才知道，而存结束偏移让迭代器在进入子容器时可以直接算出它的范围 `endOffset`。**容器头的计数**：`JB_CMASK`（`0x0FFFFFFF`）能表示到约 2.68 亿个子项；超过时头部设 `JB_IS_ESTORED`（或 `JB_IS_LARGE` 之类）并紧跟一个 `uint32` 的扩展计数；`JB_FOBJECT` 表示对象、`JB_FARRAY` 表示数组、`JB_FSCALAR` 表示根是标量（`rawScalar` 数组）。**根对象/数组 vs 根标量**：根标量被包装成一个带 `JB_FARRAY | JB_FSCALAR` 的数组容器，里边只有一个元素。**数据区里的数字**：一个 `Numeric` 的原始字节（`VARSIZE` 可从 JEntry 得到长度），读取时直接按 `Numeric` 解。**字符串**：不带结尾 NUL，长度由 JEntry 给出（`val.string.val` 指向数据区里那一段）。

### 三个与「结构」有关的小对象

`JsonbInState`（jsonb.c）是输入期的状态：`JsonbParseState *parseState`（构造栈顶）、`JsonbValue *res`（根结果）、`bool unique_keys`（是否要求对象键唯一）、`bool skip_nulls`（是否跳过 null 字段，`jsonb_strip_nulls`/`jsonb_object` 类函数用）等；`jsonb_from_cstring` 用一个局部 `JsonbInState` 初始化为 `parseState = NULL`，把语义动作表 `semaction` 的函数指针指向 `jsonb_in_*` 系列，然后 `pg_parse_json_or_errsave` 驱动解析。`JsonbParseState` 是构造栈的节点：`JsonbValue contVal`（正在构造的对象/数组）、`JsonbParseState *next`（父节点）、`bool unique_keys`；`pushJsonbValue` 结束时 `pstate` 指向新的栈顶。`JsonbIterator` 的 `isScalar` 标志让「根是标量」时迭代器直接报 `jbiDone`/只返回一个 `WJB_ELEM` 而不返回 `WJB_BEGIN_ARRAY`（`JsonbIteratorNext` 里对 `isScalar` 的处理），这样语义上根是标量而不是数组。

### `json` 类型的存储

`json` 类型在 `pg_type` 里是一个 `varlena`（实际的 `text`），`json_in` 把输入字符串校验语法后原样存下来（`json_out` 直接输出这段文本）。它的操作函数（`json_object_field`、`json_array_element`、`json_each` 等）每次都用 `json_lex` 重新扫描文本、按结构找目标值 —— 这是 `json` 比 `jsonb` 慢的根本原因，也是 `json` 能保留原文的原因。

## 机制是什么



jsonb 的磁盘格式是 `Jsonb`（varlena）包裹 `JsonbContainer`：容器头部记录元素计数与类型标志，随后是 `JEntry` 数组描述每个子项的类型与长度/偏移，最后是按序排列的数据区。对象键经过排序去重，因此同值不同书写顺序的输入会得到相同二进制表示；标量在根层以单元素数组形式包裹。解析中间态是 `JsonbValue`，可在写入前做增量合并与去重。

`jsonb` 与 `json` 文本类型不同：后者保留原始文本与格式，本机制负责的是 jsonb 规范化容器。它不负责 SQL 级的 JSON 路径求值语义、不定义操作符语义，也不管理 GIN 索引的页结构；`jsonb_gin.c` 只把容器内容抽取成 GIN 可索引的键项。

`jsonb` 是「**写入时规范化、读取时快速遍历**」的二进制 JSON：输入文本经 `jsonb_in` → `jsonb_from_cstring`（`pg_parse_json_or_errsave` 驱动的词法/语法解析）回调到 `pushJsonbValue`，累积成一棵 `JsonbValue` 树（对象在 push 时按键排序并合并重复键，标量根被包装成 `rawScalar` 单元素数组）；然后 `JsonbValueToJsonb` → `convertToJsonb` 把它序列化成 `JsonbContainer`：头部（计数 + 对象/数组/标量标志）、`JEntry` 数组（每个子项的类型 + 长度或结束偏移）、数据区（字符串字节、numeric、子容器）。读的时候用 `JsonbIteratorInit`/`JsonbIteratorNext` 这个只前进的迭代器（显式栈）按 `WJB_BEGIN/ELEM/KEY/VALUE/END` 的 token 顺序遍历，或用 `JsonbToCString` 渲染回文本。`json` 类型则保存原始文本、每次操作都重新解析 —— 本页只讲 `jsonb` 的规范化容器。

`jsonb` 与 `json` 的差别在实现上就是「**何时解析**」：`json` 在输入时只做一次语法检查（`json_in` 调词法解析确认语法合法），然后把原始文本原样保存，之后每次对它求值（`->`、`->>`、`json_each` 等）都要重新词法解析那段文本；`jsonb` 则在输入时就把解析结果存成规范化的二进制容器，之后的查找/比较/索引都在容器上做，不再需要文本解析，但也失去了「原文的键顺序与空白」。`jsonb` 的遍历用 `JsonbIteratorNext`（显式栈的迭代器）而不是递归：一个原因是深嵌套的文档用递归可能耗尽 C 栈；另一个是迭代器可以 **暂停**（路径查找时只走需要的一支，`skipNested` 跳过其余）。`jsonb` 的比较（`jsonb_cmp`）基于规范容器逐项比较（类型 → 元素数 → 逐元素），所以「同值同表示」是等值比较与 btree/hash 索引可用的前提。

## 怎么实现的



1. `jsonb_in` 取得输入字符串后转调 `jsonb_from_cstring`：构造 `JsonLexContext` 与语义动作表，把 object/array 起止、字段名与标量回调接到 `jsonb_in_*` 系列，再由 `pg_parse_json_or_errsave` 驱动解析。
2. 回调通过 `pushJsonbValue` 累积到 `JsonbInState`；对象字段按唯一的 key 处理，重复键依 unique_keys 设置取舍。解析结束时 `state.result` 是根 `JsonbValue`。
3. `JsonbValueToJsonb` 把结果转成最终值：标量包装成 `rawScalar` 的单元素数组，并用 `pushJsonbValue` 依次发出 BEGIN_ARRAY/ELEM/END_ARRAY 后 `convertToJsonb`；`jbvObject`/`jbvArray` 直接序列化；已是 `jbvBinary` 时仅按长度复制 `val.binary.data`。
4. `convertToJsonb` 保留 varlena 头部空间后调用 `convertJsonbValue` 递归写入，每个节点返回 `JEntry` 描述长度与类型位；对象/数组的递归序列化使子项可以用长度或结束偏移定位，根节点的 `JEntry` 被丢弃，改由容器头表达根类型。
5. `JsonbIteratorNext` 是只前进不递归的游标：`JBI_ARRAY_START`/`JBI_OBJECT_START` 返回 `WJB_BEGIN_*` 并压入子迭代器，随后按 `curIndex` 与 `curDataOffset` 逐个返回 `WJB_ELEM`/`WJB_KEY`/`WJB_VALUE`，元素耗尽时 `freeAndGetParent` 回到父层并返回 END token；`skipNested` 为真时可跳过整段嵌套容器。
6. `jsonb_out` 调 `JsonbToCString(NULL, &jb->root, VARSIZE(jb))` 把容器重新渲染为 JSON 文本。`gin_extract_jsonb` 则用 `JB_ROOT_COUNT` 取根元素数，以 `2 * total` 预分配 `GinEntries`，遍历时把 KEY、数组元素中的字符串、VALUE 分别经 `make_scalar_key` 编码为 GIN 键项后返回。

实现细节：**`JsonLexContext`** 是 JSON 词法器的状态（输入指针、行/列位置、错误位置、token 类型、当前字符串值等），`pg_parse_json` 用「语义动作表」（`JsonSemAction` 的函数指针：`object_start`、`object_end`、`array_start`、`array_end`、`object_field_start`、`object_field_end`、`array_element_start`、`array_element_end`、`scalar`）来驱动，`jsonb` 自己提供了一张把动作接到 `pushJsonbValue` 的表。**`jsonb_in_object_field_start` 等回调** 把字段名/字符串/数值/布尔/null 转成 `JsonbValue` 再 push。**去重**：`pushJsonbValue` 在 `WJB_END_OBJECT` 时用 `qsort` 排序（`lengthCompareJsonbStringValue`）并扫描相邻的重复键，保留一个（源码的 `unique_keys` 参数控制是「相同则报错」还是「后写覆盖」；`jsonb_in` 传 `true` 表示 `unique_keys`，默认语义是后出现的键生效）。**标量根**：`JsonbValueToJsonb` 里若 `jbv.type` 不是 array/object 且不是 binary，就构造一个 `jbvArray`（`rawScalar = true`）并把标量作为唯一元素 push 进去，再 `convertToJsonb`。**`convertToJsonb`** 先按 `VARSIZE` 预留空间（`VARHDRSZ + sizeof(uint32)`），然后 `convertJsonbValue` 递归写每个子项并返回它的 `JEntry`（字符串：写字符串字节并返回长度；容器：递归写子容器，返回「结束偏移」）；对象/数组：写容器头（计数与标志位 + 可能的扩展计数）再写所有 JEntry 再写数据区。**`JsonbIteratorNext`**：每步按 `state` 推进：`JBI_ARRAY_START` → 返回 `WJB_BEGIN_ARRAY` 并把自己设为当前（若 `isScalar` 则视为非数组标量）；`JBI_ARRAY_ELEM` → 返回 `WJB_ELEM` 的值并 `curIndex++`；对象类似 `WJB_KEY` → `WJB_VALUE` → `WJB_KEY`…；到末尾返回 `WJB_END_*` 并 `freeAndGetParent`。`skipNested` 时，遇到子容器就直接把它整段的 `curIndex/curDataOffset` 跳过。**`JsonbToCString`**：`JsonbIteratorInit` + `JsonbIteratorNext`，按 token 写 `{`、`}`、`[`、`]`、`,`、`:`，字符串用 `escape_json` 转义，数字用 `numeric_out`，`null`/`true`/`false` 直接写。

补充：**`json` 类型的 `json_in`** 其实也要过一次解析器（`json_in` → `json_lex_string`/`pg_parse_json_or_errsave`），但只是验证语法，不构建容器；它保存的 `text *` 就是输入的原文。**`jsonb_recv`/`jsonb_send`**（二进制 I/O）：`jsonb_send` 写出容器的原始字节（带版本号字节 + 内容），`jsonb_recv` 读回并验证（`jsonb_in` 不做校验的版本 `jsonb_from_cstring` 与之对应）。**`jsonb_out`** 的输出中，对象的键按**容器里的顺序**（已排序）输出，所以规范化后的 `jsonb` 的文本输出是确定的（同一个值不论怎么输入，`jsonb_out` 结果相同，除非有非规范化的 Unicode 转义差别 —— 字符串按存储的字节输出，转义规则一致）。**`jsonb_hash`**：计算哈希用于 hash 聚合/连接，需保证 `jsonb_eq` 为真的两个值哈希相同；因为等值比较基于规范容器，哈希可以按容器内容计算（类型、计数、每个子项的类型与值）。**`jsonb_concat`（`||`）**：对象合并（右侧覆盖左侧的重复键）或数组连接，实现上要 `pushJsonbValue` 重新构造一个规范化容器（对象合并时按排序后的键归并）。**`jsonb_set`/`jsonb_insert`/`jsonb_delete`**（`jsonb_op.c`）：按路径在容器里定位并重建（路径是 `text[]`，每个组件是键名或数组下标 `#` 之类）；这些函数都是「读旧容器 → 构造新 `JsonbValue` → 序列化」。**`jsonpath` 的 `jsonb_path_match`/`jsonb_path_query`**：在容器上按路径表达式求值（`jsonpath_exec.c` 里的 `executeItemOptUnwrapTarget` 等），属于另一套机制。**GIN 的 `jsonb_path_ops`**：只索引「路径 → 值」的哈希（`make_scalar_key` 变体 `make_path_key`），比默认的 `jsonb_ops`（索引键、值）小得多，但支持的操作符子集不同（主要支持 `@>`）。

## 一次操作里数据怎么变


换一个场景：`SELECT '{"a":1}'::jsonb -> 'a'`（取对象里的字段）。

`->` 的 `jsonb_object_field`（或 `jsonb_get_element`）先用 `JsonbIteratorInit` 在根容器上建迭代器，`JsonbIteratorNext(&it, &v, false)` 得到 `WJB_BEGIN_OBJECT`（知道这是对象），然后循环 `WJB_KEY`/`WJB_VALUE` 对：对每个 `WJB_KEY`，比较键字符串 `'a'` 与目标；**因为对象键是排序的，它可以用二分查找跳着找**（`JsonbIteratorNext(..., true)` 的 `skipNested = true` 让不匹配的值整段跳过，不逐项展开）；匹配到 `'a'` 后返回对应的 `WJB_VALUE` 的 `JsonbValue`（这里是 numeric 1），由调用者转成 SQL 的 `jsonb` 标量返回（若用 `->>` 则转成文本 `"1"`）。这个例子里 `skipNested` 很关键：如果某个字段的值是很大的嵌套对象，跳过它不需要逐项访问。

再看一次 `jsonb` 的等值比较：`SELECT '{"a":1,"b":2}'::jsonb = '{"b":2,"a":1}'::jsonb` → true。因为两个输入在 `jsonb_in` 里都被规范化成「键排序后的同一个容器」，比较（`jsonb_cmp`）可以先看长度/头部，再逐子项比（`compareJsonbContainers` 递归/迭代地比较两个容器：先比类型，再比元素数，数字按 numeric 比较、字符串按长度与字节比较、容器递归比较）。这也是为什么键的排序是必要的：否则两个等值的对象会得到不同的字节顺序，等值比较就没有确定答案。

### 一次「查不到」的路径查找

`SELECT '{"a":{"b":[1,2,3]}}'::jsonb #> '{a,b,1}'`：`jsonb_extract_path` 从路径的第一个组件 `a` 开始：在当前容器（根对象）里找键 `a`，找到它的值为子容器 `{"b":[1,2,3]}`；下一个组件 `b` 进入子对象找键 `b` → 得到数组 `[1,2,3]`；第三个组件 `1` 是数组的下标（注意数组下标从 0 开始），取第 1 个元素 → `2`。每一步都是「进入一个容器、按排序的键查找（或按索引定位）」；因为键是排序的，对象里的查找可以在迭代器中用二分/线性跳过（`skipNested` 跳过不相关值）。如果路径的某一级不存在（比如 `{a,x}`），返回 SQL NULL（`#>` 是「取不到则为 NULL」），而路径语法错误才会报错。

### 一次对象合并

`SELECT '{"a":1}'::jsonb || '{"a":2,"b":3}'::jsonb`：`jsonb_concat` 把两个对象合并 —— 它先 `JsonbIteratorInit` 两个容器、`JsonbIteratorNext` 逐个取 `(key, value)` 对，按 key 排序归并：重复的键（`a`）取右侧的 `2`（右侧覆盖左侧），`b` 是新增。归并后重新 `pushJsonbValue` 构造一个 `JsonbValue`（对象，键排序）再 `JsonbValueToJsonb` 序列化成新的 `Jsonb`。数组的 `||` 则是连接（`array_cat` 式的），保持元素顺序。这说明了 `jsonb` 操作的一般模式：**输入容器 → 迭代 → 构造 `JsonbValue` 树 → 序列化回容器**，每次都重新规范化（所以结果也是有序键、去重的）。

## 边界与常见误解


- **误解：`jsonb` 保留输入的键顺序与空白。** 不。`jsonb` 规范化后键排序、空白与重复键被消除；要保留原文用 `json` 类型。
- **误解：`json` 与 `jsonb` 性能一样。** `jsonb` 在输入时要解析与规范化（更贵），但之后的操作（查找、比较、索引）更快；`json` 每次操作都要重新解析文本。
- **误解：`jsonb` 的标量根就是标量。** 存储上它被包成 `rawScalar` 的单元素数组（容器头带 `JB_FSCALAR`），所以「根总是容器」；语义上仍是标量。
- **误解：`jsonb` 保留重复键。** 默认在规范化时合并/去重（重复键取后出现的那个的语义）；`json.util` 里的 `jsonb_in` 接受一个 `unique_keys` 标志控制。
- **误解：GIN 键项就是原始字符串。** 超过 `JGIN_MAXLENGTH`（125 字节）的文本会被哈希（带 `JGINFLAG_HASHED`），数值会先 `numeric_normalize`（`1.0` 与 `1` 得到相同键）；查询时同样要编码才能匹配。
- **误解：`jsonb` 的遍历是递归函数。** `JsonbIteratorNext` 用显式迭代器栈（`ilist` + 父指针）迭代，支持 `skipNested` 跳过整段，也避免深嵌套文档的递归栈开销。
- **边界**：本页讲 `jsonb` 的容器格式、`jsonb_in`/`jsonb_out`、`JsonbValue`/`pushJsonbValue`、迭代器与 GIN 键项抽取。`jsonpath` 求值语义、操作符语义、`jsonb` 的聚合与比较函数在别的页面。

- **误解：`json` 类型的操作不会校验语法。** 不：`json_in` 也会做一次语法校验，只是之后保留原文不再解析。
- **边界**：`jsonb` 的「大小上限」由 varlena 的 `MaxAllocSize`（约 1 GB）限制；超大的 `jsonb` 会被 TOAST。`jsonpath` 的完整语法与求值语义（`jsonpath_exec.c`）是单独的一块，本页不展开。

## 关键取舍


- **源码事实：**对象键在容器中排序去重，标量根值以 `rawScalar` 单元素数组包装，`JEntry` 用长度或结束偏移描述子项。**架构推论：**以写入时的排序与规范化成本换取读取查找和等值比较的确定性，且顶层统一为容器简化遍历代码；若保留输入顺序与原文本，则无法保证同值同表示，索引与比较需额外规范化。
- **源码事实：**`make_text_key` 对超过 `JGIN_MAXLENGTH`（源码宏值 125 字节）的文本改为哈希后写入并置 `JGINFLAG_HASHED`，且数值先经 `numeric_normalize` 转成无尾随零的文本。**架构推论：**以哈希碰撞导致的额外重检为代价限制 GIN 键长度；若不截断，超长字符串会让索引项过大，而数值若不规范化则 `1.0` 与 `1` 会生成不同键。
- **源码事实：**`JsonbIteratorNext` 用显式迭代器状态与父链替代递归，并在元素取尽后释放子迭代器；`gin_extract_jsonb` 忽略结构 token，只收集键与值项。**架构推论：**把深度优先遍历转为可暂停的游标，避免大文档一次性展开为完整对象树；若递归返回整棵 `JsonbValue`，深嵌套文档的内存与栈开销会显著放大。

- **源码事实：对象键在容器中排序去重，标量根值以 `rawScalar` 单元素数组包装，`JEntry` 用长度或结束偏移描述子项。** 架构推论：以写入时的排序与规范化成本换取读取查找和等值比较的确定性，且顶层统一为容器简化遍历代码；若保留输入顺序与原文本，则无法保证同值同表示，索引与比较需额外规范化。
- **源码事实：`make_text_key` 对超过 `JGIN_MAXLENGTH`（源码宏值 125 字节）的文本改为哈希后写入并置 `JGINFLAG_HASHED`，且数值先经 `numeric_normalize` 转成无尾随零的文本。** 架构推论：以哈希碰撞导致的额外重检为代价限制 GIN 键长度；若不截断，超长字符串会让索引项过大，而数值若不规范化则 `1.0` 与 `1` 会生成不同键。
- **源码事实：`JsonbIteratorNext` 用显式迭代器状态与父链替代递归，并在元素取尽后释放子迭代器；`gin_extract_jsonb` 忽略结构 token，只收集键与值项。** 架构推论：把深度优先遍历转为可暂停的游标，避免大文档一次性展开为完整对象树；若递归返回整棵 `JsonbValue`，深嵌套文档的内存与栈开销会显著放大。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/adt/jsonb.c` | `jsonb_in` | 接收文本并驱动语义动作回调完成解析。 |
| `src/backend/utils/adt/jsonb.c` | `jsonb_out` | 将二进制容器渲染回 JSON 文本。 |
| `src/backend/utils/adt/jsonb_util.c` | `JsonbValueToJsonb` | 把解析结果 `JsonbValue` 规范化为可存储 Jsonb。 |
| `src/backend/utils/adt/jsonb_util.c` | `JsonbIteratorNext` | 以非递归游标逐项产出容器的结构/键/值 token。 |
| `src/backend/utils/adt/jsonb_gin.c` | `gin_extract_jsonb` | 遍历容器并抽取键与值，生成 GIN 索引项。 |

- `src/backend/utils/adt/jsonb.c`：`jsonb_in`、`jsonb_out`、`jsonb_recv`、`jsonb_send`、`jsonb_from_cstring`、`jsonb_in_object_start`/`_field_start`/`_array_element`/`_scalar` 等回调、`JsonbInState`。
- `src/backend/utils/adt/jsonb_util.c`：`JsonbValueToJsonb`、`convertToJsonb`、`convertJsonbValue`、`pushJsonbValue`、`JsonbIteratorInit`、`JsonbIteratorNext`、`JsonbToCString`、`compareJsonbContainers`、`JsonbDeepContains`。
- `src/backend/utils/adt/jsonb_gin.c`：`gin_extract_jsonb`、`gin_extract_jsonb_query`、`gin_consistent_jsonb`、`gin_triconsistent_jsonb`、`make_scalar_key`、`make_text_key`。
- `src/backend/utils/adt/jsonb_op.c`：`jb` 操作符（`->`、`->>`、`@>`、`?`、`||`、`-` 等）；`src/backend/utils/adt/jsonpath*.c`：jsonpath 求值。
- `src/include/utils/jsonb.h`：`Jsonb`、`JsonbContainer`、`JEntry`、`JsonbValue`、`JsonbIterator`、`JsonbParseState`、`JB_*` 宏。

## 参考

- [PostgreSQL 文档：JSON 类型](https://www.postgresql.org/docs/current/datatype-json.html) —— 说明 json 与 jsonb 的存储差异及 jsonb 的索引能力。
- [PostgreSQL 官方源码：jsonb 容器与迭代](https://github.com/postgres/postgres/blob/master/src/backend/utils/adt/jsonb_util.c) —— 对照 JEntry 布局、序列化与游标遍历。

## 与主核 / AI 的关系


暂无直接对应。主核若需要结构化文档类型，可借鉴“解析中间态 + 规范化二进制容器 + 可暂停游标”的分层；GIN 键编码与长度哈希策略需按主核索引实现确定。

`jsonb` 是一个「用规范化二进制表示换确定性与索引能力」的例子：同样是 JSON，`json` 保存原文、语义上更「忠实」；`jsonb` 在输入时排序键、去重、重排，换来等值比较的确定性、GIN 索引与更快的遍历。它的容器格式（头 + 每项的描述数组 + 数据区）非常像「一个二进制序列化格式」，并配套了一个显式栈的迭代器（不递归），这在大文档与深嵌套下很重要。对 AI/应用侧：一边是若需保留原文/顺序可用 `json`，而做索引与查询则用 `jsonb`；另一边是设计自己的「自描述二进制」时，可以借鉴「头 + 描述数组 + 数据区」的布局和「写入时规范化」的思路。

