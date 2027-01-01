---
project: postgres
feature: text-and-varlena
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/adt/varlena.c
    symbols: [cstring_to_text, text_to_cstring, text_catenate, text_length]
  - path: src/backend/utils/adt/varchar.c
    symbols: [varchar, bpchar]
---

# text 与 varlena

<figure class="wiki-viz" data-viz="postgres-l06-text-and-varlena" data-kind="flow-chart" data-title="text 与 varlena"></figure>

## 一句话职责


text 作为变长字符串的规范表示，在 C 字符串与 varlena 值之间转换，并按声明长度实施截断与补空语义。

讲 text 与 varlena：三种头部形态与访问/解包宏，cstring_to_text/text_to_cstring 的分配与 NUL 处理，text_length 按编码分路径，text_catenate 的拼接前提，varchar/bpchar 两个长度强制函数（截断、补空格、隐式与显式的区别）。

## 先讲个场景

PostgreSQL 里几乎所有的「变长」数据（`text`、`varchar`、`char(n)`、`bytea`、数组、`jsonb`、`numeric`……）都是同一种容器：**`varlena`**。它的头描述总长度，后面跟着正文的原始字节。为了节省空间，`varlena` 头部有几种形态：标准 4 字节头；长度不超过 126 字节时用 1 字节的**短头部**；数据太大时会被 **TOAST**（存到单独的 TOAST 表里，datum 变成指针）或者被压缩。所有这些形态的差异都被一组宏屏蔽掉：`VARDATA_ANY` 取正文指针、`VARSIZE_ANY_EXHDR` 取正文长度、`PG_DETOAST_DATUM` 解包成一个标准头部的副本。

`text` 就建立在这个容器上：正文是不带结尾 `NUL` 的字节序列，长度由头部记录。`varchar(n)` 和 `char(n)` 在存储上与 `text` **完全相同** —— 它们不是新的格式，区别只在于有一个长度限制（`typmod`），在转换时通过 `varchar()` / `bpchar()` 这两个「长度强制函数」来实施：`varchar` 超长时按多字节边界截断（隐式转换时要求截掉的都是空格，否则报错）；`char(n)` 不足时补空格、超长时截断（隐式转换同样有约束）。

一个容易忽略的事实是：`text` 的 `length()` 返回的是**字符数**，而不是字节数 —— 多字节编码（如 UTF-8）下要解包并逐字符扫描；只有单字节编码的数据库才能用一个减法（`toast_raw_datum_size - VARHDRSZ`）直接得到长度。

## 数据结构长什么样


### `varattrib_1b` / `varattrib_4b` 与 `va_header` 的标志位

varlena 的内存布局是「一个或几个字节的头 + 正文」。标准形态：`va_header` 是 4 字节的 `uint32`，低 30 位（或按约定 `VARATT_4B`）存总长度 `VARSIZE`，最高 2 位是标志：`0b00` 普通 4 字节头；`0b01` 是 1 字节短头所在的 `varattrib_1b`（此时头就是 1 个字节，低 7 位是长度 `VARSIZE_1B`，高 1 位为 1 表示短头）；`0b10` 是压缩头（`va_header` 的高 2 位为 0b10，低 30 位是压缩后的总长度，另有压缩方法位，在 2 字节的 `va_compressed` 里）；`0b11` 是外置（`va_external`，其实是一块 18 字节的 `varatt_external` 结构，记录 TOAST 表的 relid、valueid、rawsize 以及压缩信息等）。解包宏：`PG_DETOAST_DATUM(d)` 调 `pg_detoast_datum` 返回一个保证是「标准 4 字节头且未压缩」的指针；`PG_DETOAST_DATUM_PACKED(d)` 调 `pg_detoast_datum_packed`，返回**可能**是短头的（但保证未压缩、未外置）版本；`VARSIZE_ANY(d)` 给出任何形态的总长度；`VARSIZE_ANY_EXHDR(d)` 给出正文长度；`VARDATA_ANY(d)` 给出正文指针。`toast_raw_datum_size(d)` 直接返回原始（未解包）datum 的尺寸。

### `text` 与 `varchar`/`bpchar` 的类型定义与 typmod

在 `pg_type` 里 `text`、`varchar`、`bpchar` 都是 varlena 基类型（`typlen = -1`、`typbyval = false`、`typalign = 'i'`、`typstorage = 'x'` 之类）。`varchar(n)` 的 `typmod = n + VARHDRSZ`（`VARHDRSZ = 4`）；`char(n)`（`bpchar`）同样 `typmod = n + VARHDRSZ`。`pg_cast` 里为 `varchar` 与 `bpchar` 注册了「长度强制转换」：源类型 → 目标类型的 cast 函数 `varchar(varchar, integer, boolean)` 和 `bpchar(bpchar, integer, boolean)`，第三个参数是 `isExplicit`（是否显式转换）。`bpchar` 是 PostgreSQL 内部对 `char(n)` 的类型名（`bpchar` = blank-padded char）；`char` 不带 `(n)` 时默认 `char(1)`。

### `pg_mbcliplen` 与编码

`pg_mbcharcliplen(str, len, limit)` 返回「不超过 `limit` 个字符」的最长字节前缀长度（按数据库编码判断字符边界）；`pg_mbstrlen_with_len(str, len)` 统计字符数；`pg_database_encoding_max_length()` 返回当前数据库编码的最大单字符字节数（单字节编码为 1）。`text_length` 正是用 `max_length == 1` 判断「可以按字节算」；否则解包并 `pg_mbstrlen_with_len`。

### `varattrib_4b` 的位布局与短头的判定

在 `varatt.h` 里，`varattrib_4b` 的 `va_header` 是一个 `uint32`：最低 2 位（`VARATT_IS_4B`、`VARATT_IS_SHORT`、`VARATT_IS_EXTERNAL`、`VARATT_IS_COMPRESSED` 前的标志位）说明形态。具体地：`va_header & 0x01` 为 0 且高位为 `0x00` 是普通 4 字节头（`VARATT_IS_4B_U`）；`0x01` 且再一位为 0 是「1 字节短头」（`VARATT_IS_SHORT`，此时值以一个 `varattrib_1b` 开头：`va_header` 就 1 字节，低 7 位存长度，`VARSIZE(event)` 的换算要把低位按 7 位读）；`0x10` 是压缩（`VARATT_IS_COMPRESSED`）；`0x11` 是外置（`VARATT_IS_EXTERNAL`）。`VARSIZE_ANY(PTR)` 的宏展开：若 `VARATT_IS_SHORT` 读短头的长度，否则读 `va_header >> 2`（4 字节头）；`VARSIZE_ANY_EXHDR` 则分别减 `VARHDRSZ_SHORT`（1）或 `VARHDRSZ`（4），对压缩/外置它不适用（必须先解包）。

### `bpchar` 与 `varchar` 的输入函数、比较与输出

`bpcharin`/`varcharin` 是输入函数，它们会校验长度（`bpchar` 补空格到 `n`；`varchar` 超长报错），实现里用 `pg_mbcharcliplen`。比较方面：`bpchareq`/`bpcharcmp` 在比较前用 `bpcmp` 的「忽略尾随空格」语义（通过 `bpcharlen` 去尾随空格再 memcmp/`varstr_cmp`）；`varchar_cmp` 则用 `varstr_cmp`（按 collation）。`bpcharout`/`varcharout` 直接输出正文（`bpchar` 的尾随空格会被输出吗？ `bpcharout` 输出全部正文，所以 `char(5)` 的值 `'ab'` 会显示成 `'ab   '`；而 `bpchar → text` 的 cast 会去掉尾随空格，这是 SQL 标准的「char 转 varchar 去掉填充」）。`bpchar` 的 `length`（`bpcharlen`）返回「去掉尾随空格后的字符数」？ —— 在 PostgreSQL 里 `char_length('ab'::char(5))` 返回 2（忽略填充空格），这与 `varchar` 一样。

## 机制是什么



text 与 varchar、char(n)、bpchar 都是 varlena 家族：头部用 `VARSIZE` 系列宏描述总长度，正文是原始字节。`VARHDRSZ` 与短头部的差别通过 `VARSIZE_ANY_EXHDR`、`VARDATA_ANY`、`PG_DETOAST_DATUM` 等宏屏蔽，因此同一份代码可处理短头部、压缩或已 toast 的值。字符数长度需按数据库编码计算，只有在编码最大字节长度为 1 时才等价于字节数。

本机制负责字符串表示、长度计算、拼接与长度约束强制，不负责正则匹配、排序比较或字符串索引策略；`varchar.c` 中 `varchar` 与 `bpchar` 是两个 typmod 长度强制函数，它们不解析文本、不新建独立存储格式，而是复用 text 的二进制布局。varlena 本身也不承诺正文是否已解 TOAST 或压缩，调用者需按各函数文档使用相应解包宏。

`text` 是 `varlena` 家族的一个成员：一个 `varlena` 值由「头部（长度 + 形态标志）」与「正文（原始字节）」构成。头部有三种形态（标准 4 字节、1 字节短头、压缩）以及一种特殊形态（TOAST 外置指针），访问时用 `VARSIZE_ANY`/`VARDATA_ANY`/`VARSIZE_ANY_EXHDR` 屏蔽差异；需要「普通未压缩」的副本时用 `PG_DETOAST_DATUM`（或 `_PACKED`）。`text` 的正文**不带** NUL 结尾、长度由头部显式记录；与 C 字符串互转靠 `cstring_to_text(`/`text_to_cstring`（各自分配一次）。长度以**字符**计（`text_length` 在单字节编码下可直接用字节数，多字节编码才解包并 `pg_mbstrlen_with_len`）。拼接 `text_catenate` 只是「按字节长度分配、两段 memcpy」，与编码无关，但前提是入参已解包。`varchar(n)` 与 `char(n)` 复用 `text` 的存储布局，只多 `typmod` 与长度强制函数 `varchar`/`bpchar`：`varchar` 超长时按字符边界截断（隐式转换要求截掉的是空格），`bpchar` 不足补空格、超长同样截断。

`text` 的机制可以概括为「**头部 + 字节** + 一组**形态无关的访问宏**」。头部记录总长度与形态（普通 4 字节、1 字节短头、压缩、外置），正文是原始字节、不带 NUL；所以「字符串的长度」要明确是字节长度（`VARSIZE_ANY_EXHDR`）还是字符长度（`pg_mbstrlen_with_len`，单个字符在 UTF-8 下 1~4 字节）。读写函数在使用前必须**解包**：`PG_DETOAST_DATUM`/`PG_DETOAST_DATUM_PACKED` 把压缩或外置的值变成可读的（必要时分配并拷贝）。`varchar(n)`/`char(n)` 不长出新的表示：它们用 `typmod` 记住长度、用 `varchar()`/`bpchar()` 这两个长度强制函数在「文本进、文本出」的转换里做截断或补空格。因此 `text`、`varchar`、`bpchar` 的值在内存里是同一类对象，区别在于**比较语义**（`bpchar` 忽略尾随空格）、**长度语义**（`char(n)` 的 `length` 忽略填充）与**类型转换规则**（`char(n)` → `text` 去填充空格）。

## 怎么实现的



1. `cstring_to_text` 以 `strlen` 取长度后转调 `cstring_to_text_with_len`；后者 `palloc(len + VARHDRSZ)`、`SET_VARSIZE` 写入总长度并 `memcpy` 正文，产生一个全新分配的完整头部 text 值。
2. `text_to_cstring` 用 `pg_detoast_datum_packed` 解包压缩/外置值，按 `VARSIZE_ANY_EXHDR` 取正文字节数，分配 `len + 1` 字节、复制正文并显式置 `'\0'`；若解包产生了新副本则 `pfree` 释放，避免调用者拿到内部临时块。
3. `text_length` 走两条路径：`pg_database_encoding_max_length() == 1` 时直接用 `toast_raw_datum_size(str) - VARHDRSZ` 得到字节长度，无需解包；多字节编码才 `DatumGetTextPP` 后以 `pg_mbstrlen_with_len` 统计字符。
4. `text_catenate` 假定入参为短头部但未压缩、未外置的 text，取两侧 `VARSIZE_ANY_EXHDR`，分配 `len1 + len2 + VARHDRSZ`，按偏移分别 `memcpy` 两段正文。它对负长度做了防御性归零，并注明此处更合理的做法是报错。
5. `bpchar` 先按 typmod 减去 `VARHDRSZ` 得到目标字符数 `maxlen`；用 `pg_mbstrlen_with_len` 求实际字符数。字符数超限时以 `pg_mbcharcliplen` 得到安全字节截断点，非显式转换还要求被截掉的部分全是空格，否则报右截断错误；字符数不足时把差额字节补空格，从而保持定长语义。
6. `varchar` 先按字节长度判断是否已满足 `maxlen`；超限时同样按多字节边界截断，隐式转换要求多余字符均为空格，然后用 `cstring_to_text_with_len` 构造结果。两函数都通过 escontext 支持软错误返回。

实现细节：**`cstring_to_text_with_len`** = `palloc(len + VARHDRSZ)`、`SET_VARSIZE(result, len + VARHDRSZ)`、`memcpy(VARDATA(result), s, len)`，返回 full-size 头部的 `text`（不尝试短头）。**`text_to_cstring`** = `PG_GETARG_TEXT_PP(0)`（即 `pg_detoast_datum_packed`）→ `len = VARSIZE_ANY_EXHDR(t)` → `palloc(len + 1)` → `memcpy` → `result[len] = ' '` → 若 `t` 是解包产生的副本则 `pfree`。**`text_length`** = 取 `pg_database_encoding_max_length()`：为 1 时 `toast_raw_datum_size(str) - VARHDRSZ`；否则 `DatumGetTextPP` 后 `pg_mbstrlen_with_len`。**`text_catenate`** = `len1 = VARSIZE_ANY_EXHDR(t1)`、`len2 = VARSIZE_ANY_EXHDR(t2)`、`palloc(len1 + len2 + VARHDRSZ)`、`SET_VARSIZE`、`memcpy(VARDATA(result), VARDATA_ANY(t1), len1)`、`memcpy(VARDATA(result) + len1, VARDATA_ANY(t2), len2)`；源码对负的 `len1`/`len2` 做了防御归零（并注释说更合理是报错）。**`varchar` 函数**：入参是 `varchar` 的 datum（用 `PG_GETARG_TEXT_PP` 解包）、`typmod`（`maxlen = typmod - VARHDRSZ`）、`isExplicit`；若 `VARSIZE_ANY_EXHDR`（字节数）≤ maxlen 直接返回原值（保留原值并返回一个拷贝？—— 它返回 `PG_RETURN_TEXT_P(src)`，即原样的 Datum）；否则 `pg_mbcharcliplen(VARDATA_ANY(src), len, maxlen)` 求截断字节数，若 `!isExplicit` 且被截掉部分不全为空格则报错（`ERRCODE_STRING_DATA_RIGHT_TRUNCATION`，通过 `escontext` 软错误）；最后 `cstring_to_text_with_len` 构造。**`bpchar` 函数**：先 `pg_mbstrlen_with_len` 得实际字符数：超了就按 `pg_mbcharcliplen` 截断（隐式同样要求截掉全是空格）；不足就 `palloc(maxlen + VARHDRSZ)` 并 `memset` 补空格（`VARDATA(result)[len..maxlen)` 填 `' '`），正文长度设为 `maxlen` 字节（这里的 maxlen 是字节数也是字符数，因为单字节填充）。两个函数都用 `escontext`（`ErrorSaveContext`）接口，失败时可以返回软错误而不一定抛异常（用于 COPY 等场景）。

实现上的要点：**`SET_VARSIZE` 与短头**。`SET_VARSIZE(PTR, len)` 写 `va_header`：若 `len` 能用短头表示（≤ `MaxHeapTupleSize` 之类且无 TOAST 标志）一般仍写 4 字节头；`SET_VARSIZE_SHORT` 写 1 字节短头（`varlena.c` 的 `cstring_to_text_with_len` 用 `SET_VARSIZE`，所以产生 4 字节头）。`pg_detoast_datum` 的逻辑：若 `VARATT_IS_SHORT` 直接返回原指针（短头也是可读的！）；若压缩则 `palloc` 并解压；若外置且未被压缩（外置存储通常也压缩）就取出来；解包后的副本在 `CurrentMemoryContext`，调用者负责（许多 `PG_GETARG_TEXT_PP` 是在函数上下文里，由 `fmgr` 的 `fn_mcxt` 在调用后清理）。**`pg_mbcharcliplen`** 的实现：逐字符前进（用 `pg_mblen` 查当前编码下该字符的字节数），直到累计字符数到达 `limit` 或字符串结束，返回已消耗的字节数；`pg_mbstrlen_with_len` 循环同样地数。**`text_substr`** 用 `pg_mbstrlen_with_len` 把字符位置换算成字节偏移（`pg_mbcharcliplen` 之类的 `pg_mbcliplen` 调用），保证不切断多字节字符。**`textcat`** 对多字节没有特殊处理（拼接是字节拷贝），但对「超过最大长度」的结果会 `ereport(ERROR, "requested length too large")`（由 `palloc` 的上限或显式检查）。**`text_catenate` 对短头/解包的要求**：源码注释说调用者要保证入参是「short-header, not compressed, not external」；`textcat` 内部先用 `PG_GETARG_TEXT_PP`（解包为 packed 形式），再调用。

## 一次操作里数据怎么变


再看两个更具体的场景。

**TOAST 与解包**：假设 `t.body` 是一个 100 KB 的 `text` 列，插入时它被压缩并 TOAST 到 TOAST 表里，于是 `pg_class` 里那一行存的是 18 字节的外置指针。`SELECT length(body) FROM t`：`text_length` 收到的是一个「外置」的 datum —— 它若走单字节路径可以 `toast_raw_datum_size` 得到原始（未压缩）尺寸而不解包；若走多字节路径，`DatumGetTextPP`（即 `PG_DETOAST_DATUM_PACKED`）会读 TOAST 表、必要时解压，得到解包后的副本（在 `CurrentMemoryContext` 里），再 `pg_mbstrlen_with_len` 统计。函数结束时（若是解包出来的临时副本）会 `pfree`。`SELECT body FROM t` 则把整段取出（或按需解包）交给客户端。

**`bpchar` 的模式匹配与比较**：`SELECT 'abc  '::char(5) = 'abc'::char(5)` → true（`bpchar` 两边都补足到 5 个字符：`'abc  '` 与 `'abc  '`）；`SELECT 'abc'::char(5)::text` → `'abc  '`（补了 2 个空格）？ 实际上 `bpchar → text` 的转换会去掉尾随空格（`rtrim` 的语义，SQL 规定 `char(n)` 转成 `text`/`varchar` 时去掉填充空格），所以结果是 `'abc'`。这解释了为什么 `char(n)` 的「补空格」在很多比较中不可见：比较时忽略尾随空格，转换成文本时也去掉。与之相对，`varchar` 没有填充，比较按字节（配合 collation），`varchar(n)` 与 `text` 在比较时几乎一致（`varchar` 的值若来自 `varchar(n)` 列，已经由长度强制保证不超过 n）。

### 一次子串：`substr('你好世界'::text, 2, 2)`

`'你好世界'` 是 UTF-8：每个汉字 3 字节，共 12 字节。`text_substr(text, start, len)` 先 `DatumGetTextPP`（解包）。它要按**字符**定位：`start = 2` 表示从第 2 个字符起（PostgreSQL 的 `substr` 起始位置从 1 开始，且对起始位置为负的规则另有规定），`len = 2` 取 2 个字符。实现用 `pg_mbcharcliplen(VARDATA_ANY(t), VARSIZE_ANY_EXHDR(t), start - 1)` 得到「跳过前 1 个字符」的字节数 = 3，再用 `pg_mbcharcliplen` 从该偏移起取 2 个字符的字节数 = 6，于是 `cstring_to_text_with_len(p + 3, 6)` 得到 `'好世'`（6 字节正文的 text）。若在单字节编码下，这一步只是简单的加减（字符位置等于字节位置）。这正体现「字符数 vs 字节数」：同一份函数在不同编码下所做的计算不同，但结果都是「按字符」。

### 一次数长度：`length('😀a'::text)`（UTF-8，emoji 4 字节 + a 1 字节）

`text_length` 发现 `max_length`（`pg_database_encoding_max_length()`）是 4（UTF-8）而不是 1 → `DatumGetTextPP` 解包 → `pg_mbstrlen_with_len("ða", 5)`：`pg_mblen` 对首字节 `0xF0` 判断这是 4 字节字符 → 跳过 4 字节计数 1 → 对 `'a'` 判断 1 字节 → 计数 2 → 返回 2。`octet_length` 则直接返回 5。若数据库是 SQL_ASCII（`max_length == 1`）且值里含这些字节，`length` 会返回 5（按字节数）。

## 边界与常见误解


- **误解：`text` 的 `length` 返回字节数。** 返回字符数（按数据库编码）；字节数用 `octet_length()` 或 `VARSIZE_ANY_EXHDR`。
- **误解：`char(n)` 与 `varchar(n)` 是不同存储格式。** 不。都是 `varlena`（与 `text` 相同布局）；区别只是 `typmod` 与长度强制函数，以及比较语义（`bpchar` 忽略尾随空格）。
- **误解：`char(n)` 的比较按字节。** 不，`bpchar` 比较时忽略尾随空格（按填充后的语义）。
- **误解：`text` 可以直接当 C 字符串用。** 不。`text` 正文不带结尾 NUL；要 C 字符串必须 `text_to_cstring`（分配并 NUL 结尾）。
- **误解：`varlena` 一定是已解包的普通值。** 不。可能是短头、压缩的、或外置（TOAST 指针）；访问前要用适当的宏（`PG_DETOAST_DATUM` / `VARSIZE_ANY` / `toast_raw_datum_size`）。
- **误解：`text_catenate` 可用于任何 `text` 值。** 不。它假定入参已是短头且未压缩、未外置，调用者须先解包（`PG_DETOAST_DATUM_PACKED`）；否则正文偏移会算错。
- **误解：UTF-8 下 `length` 与 `octet_length` 相同。** 不同；一个汉字通常 3 字节、emoji 4 字节。
- **边界**：本页讲 `varlena`/`text` 的表示、长度、拼接与 `varchar`/`bpchar` 的长度强制。正则（`regexp`）、排序/比较（collation）、字符串索引策略在别的页面。

- **误解：`text` 的正文尾部有 NUL。** 不。`text` 正文就是字节，长度由头部给出；最后没有 `\0`。所以 `text` 不能直接当 C 字符串传给 `strlen`/`printf %s` —— 必须先 `text_to_cstring`（它会分配一份带 NUL 的拷贝）。
- **误解：短头的 varlena 不能直接读。** 短头是可读的：`VARDATA_ANY`/`VARSIZE_ANY_EXHDR` 会正确处理它；只有「压缩」和「外置」才需要先解包（`PG_DETOAST_DATUM`）。源码的 `text_catenate` 要求「未压缩未外置」但可以是短头。
- **边界**：`bpchar` 的「忽略尾随空格」只用于比较与 `length` 一类；`char(n)` 的 `typmod` 决定长度约束，而值的显示由输出函数决定（不同客户端可能 trim）。`text` 的排序与比较依据 collation（`varstr_cmp`），与编码/字节序不是一回事。

## 关键取舍


- **源码事实：**`text_length` 在单字节编码数据库下直接读原始 datum 尺寸而不解包，多字节编码才逐字符扫描。**架构推论：**以分支换取常见编码下的常数时间长度查询，代价是长度语义依赖数据库编码；若统一走 `pg_mbstrlen_with_len`，单字节场景也要解包并扫描全部字节。
- **源码事实：**`bpchar` 对不足长度的值补空格、对超长值仅在显式转换时静默截断，隐式转换要求多余字符为空格。**架构推论：**定长 char(n) 的填充与截断规则与 SQL 语义对齐，避免隐式赋值悄悄丢弃非空格数据；若隐式转换也静默截断，列赋值会丢失用户未察觉的字符。
- **源码事实：**`text_to_cstring` 对解包副本做 `pfree`，`text_catenate` 要求入参未被压缩或外置。**架构推论：**把解包生命周期收在原函数内部，避免调用者误释放缓存值；若把未解包或已压缩的 text 直接传入 `text_catenate` 并假定布局，正文偏移会算错。

- **源码事实：`text_length` 在单字节编码数据库下直接读原始 datum 尺寸而不解包，多字节编码才逐字符扫描。** 架构推论：以分支换取常见编码下的常数时间长度查询，代价是长度语义依赖数据库编码；若统一走 `pg_mbstrlen_with_len`，单字节场景也要解包并扫描全部字节。
- **源码事实：`bpchar` 对不足长度的值补空格、对超长值仅在显式转换时静默截断，隐式转换要求多余字符为空格。** 架构推论：定长 `char(n)` 的填充与截断规则与 SQL 语义对齐，避免隐式赋值悄悄丢弃非空格数据；若隐式转换也静默截断，列赋值会丢失用户未察觉的字符。
- **源码事实：`text_to_cstring` 对解包副本做 `pfree`，`text_catenate` 要求入参未被压缩或外置。** 架构推论：把解包生命周期收在原函数内部，避免调用者误释放缓存值；若把未解包或已压缩的 `text` 直接传入 `text_catenate` 并假定布局，正文偏移会算错。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/adt/varlena.c` | `cstring_to_text` | 由 C 字符串分配带完整 varlena 头部的 text 值。 |
| `src/backend/utils/adt/varlena.c` | `text_to_cstring` | 解包 text 并复制为以 NUL 结尾的 C 字符串。 |
| `src/backend/utils/adt/varlena.c` | `text_catenate` | 按两侧正文字节数分配并拼接为新的 text 值。 |
| `src/backend/utils/adt/varlena.c` | `text_length` | 按编码特征选择字节长度或逐字符计数。 |
| `src/backend/utils/adt/varchar.c` | `varchar` | 按 typmod 截断 varchar 值，区分隐式与显式转换。 |
| `src/backend/utils/adt/varchar.c` | `bpchar` | 按 typmod 截断或补空格，实现定长字符语义。 |

- `src/backend/utils/adt/varlena.c`：`cstring_to_text`、`cstring_to_text_with_len`、`text_to_cstring`、`text_to_cstring_buffer`、`text_catenate`、`textcat`、`text_length`、`text_substr`、`text_pos`、`text_reverse`、`text_overlay`、`text_repeat`、`toast_raw_datum_size` 的调用。
- `src/backend/utils/adt/varchar.c`：`varchar`、`bpchar`、`varchar_support`、`varcharin`/`bpcharin`（输入函数，含长度校验）、`bpcharout`（输出，去掉尾随空格？ 取决于版本）、`varchar_cmp`/`bpchareq` 等比较。
- `src/backend/access/common/detoast.c`：`pg_detoast_datum`、`pg_detoast_datum_packed`、`toast_raw_datum_size`。
- `src/include/varatt.h`：`varattrib_1b`/`varattrib_4b`、`VARSIZE_ANY`/`VARDATA_ANY`/`VARSIZE_ANY_EXHDR`、`SET_VARSIZE`、`VARHDRSZ`。
- `src/backend/utils/mb/mbutils.c`：`pg_mbstrlen_with_len`、`pg_mbcharcliplen`、`pg_database_encoding_max_length`。

## 参考

- [PostgreSQL 文档：字符类型](https://www.postgresql.org/docs/current/datatype-character.html) —— 说明 char(n)/varchar(n)/text 的长度与填充差异。
- [PostgreSQL 官方源码：varlena 字符串函数](https://github.com/postgres/postgres/blob/master/src/backend/utils/adt/varlena.c) —— 对照 text 构造、解包与长度计算。

## 与主核 / AI 的关系


暂无直接对应。主核可采用“变长头部 + 统一解包宏”的表示，但长度语义与定长填充规则需结合主核字符编码与列类型约束确定。

`varlena` 是 PostgreSQL 里「一个头 + 数据」的通用变长容器，几乎所有大对象都复用它；它的几种头部形态（短头、压缩、TOAST 外置）通过一组访问宏统一，这是一种很实用的「按需解包」设计：能不解包就不解包（比如别名字符串长度查询用 `toast_raw_datum_size`），要读正文才解包。对自研内核的启发：其一，字符串类型不必各搞一套格式（`text`/`varchar`/`char(n)` 存的东西一样，规则不同而已）；其二，「长度」的语义（字符 vs 字节）必须与编码绑定；其三，C 字符串与带长度的字节串之间的转换点要明确（谁是拥有者、要不要拷贝、结尾 NUL），否则很容易出现悬垂指针或截断。

