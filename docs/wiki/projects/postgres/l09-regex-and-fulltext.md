---
project: postgres
feature: regex-and-fulltext
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/adt/regexp.c
    symbols: [RE_compile_and_execute, textregexeq, regexp_matches]
  - path: src/backend/utils/adt/tsvector_op.c
    symbols: [TS_execute, ts_match_tt]
  - path: src/backend/utils/adt/tsquery.c
    symbols: [parse_tsquery]
---

# 正则与全文

<figure class="wiki-viz" data-viz="postgres-l09-regex-and-fulltext" data-kind="flow-chart" data-title="正则与全文"></figure>

## 一句话职责


正则与全文机制把模式或查询表达式编译成可复用的内部形式，再对字符串或词位向量判定是否匹配并可选地返回命中信息。

讲正则与全文两条匹配路径：正则的 Spencer 引擎、pg_wchar 转换、按（模式、flags、collation）缓存与 REG_NOSUB 优化、regexp_matches 的一次性匹配；全文的 tsvector 词位/位置/权重、tsquery 的逆波兰 QueryItem、TS_execute 的回调求值与三值 TS_MAYBE。

## 先讲个场景

`'abc123' ~ '[a-z]+'` 是正则匹配，`to_tsvector('english', 'The fat cat sat') @@ to_tsquery('cat & sat')` 是全文检索。两者都属于「给一个模式/查询表达式，再给一段数据，判断是否匹配」，但实现完全不同。

**正则**的引擎是 Henry Spencer 的那套正则实现（`src/backend/regex/`）。数据库存储的是多字节编码的文本，而引擎按「宽字符」（`pg_wchar`，每个码点一个定长元素）工作，所以两边都要做编码转换：模式转成宽字符后编译（`regcomp`）成一个 `regex_t`（NFA 的节点序列），目标串也转成宽字符后执行（`regexec`）。编译结果按「模式 + 编译标志 + collation」缓存在 `regexp.c` 里；`RE_compile_and_execute` 是统一入口，它在调用者不要子匹配（`nmatch < 2`）时自动加上 `REG_NOSUB`，从而让引擎不必记录捕获组位置。

**全文**是另一套：`tsvector` 保存「规范化后的词位 + 它在原文中的位置 + 权重（A~D）」，`tsquery` 保存查询表达式（以逆波兰的 `QueryItem` 序列：操作数与 AND/OR/NOT/短语操作符）。`TS_execute` 用一个栈按后序序列求值：遇到操作数就调回调，去 `tsvector` 里查这个词位在不在（`checkcondition_str` 做二分查找），遇到操作符就从栈上取一组布尔值做逻辑或短语判断。短语（`<->`、`<N>`）需要 `tsvector` 里的位置信息，权重限制（如 `cat:AB`）需要权重信息。

## 数据结构长什么样


### 正则：`regex_t` 与缓存条目

`regex_t` 是 Spencer 正则库的编译结果：`re_magic`（魔法数）、`re_nsub`（捕获子表达式个数）、`re_info`、指向 NFA 节点数组的指针（`re_guts *re_guts`，里面是 `reinst`/`regnode` 序列、字符类 `cclass`、颜色与边界优化等）。`RE_compile_and_cache` 的缓存是一个固定大小的数组（`nregex` 之类），每个条目有：`pattern`（`text` 的原样拷贝）、`cflags`、`collation`、`re`（`regex_t *`）、`re_mcxt`（编译的独立内存上下文）。命中时把条目移到数组前端（自组织）；未命中时用 `AllocSetContextCreate` 建独立上下文、转 `pg_wchar`（`pg_mb2wchar_with_len` 或 `pg_mb2wchar`）后 `pg_regcomp`，失败就删掉该上下文。`regmatch_t` 是子匹配位置数组：`rm_so`（起始字节/字符偏移）、`rm_eo`（结束偏移）。

### 全文：`tsvector`、`WordEntry` 与 `tsquery`、`QueryItem`

`tsvector` 的存储（`tsvector.h`）：varlena 头、`int32 size`（词位数）、`int32 lenLexemes`（词位字符串区长度）、随后是 `WordEntry[]`（每个词位一个：`hash`（哈希值，用于快速比较）、`pos`（在后面的词位池里的位置）、`len`（词位长度，最高位可能表示是否前缀/是否分词？））、再是「位置与权重」的 `WordEntryPos` 数组（每个元素是一个 `uint16`：位置 + 权重位）、最后是词位字符串池（各词位文本集中存放）。`tsquery` 的存储：varlena 头、`int32 size`（QueryItem 个数）、`int32 lenoperand`（操作数字符串区长度）、`QueryItem[]`（每个是 `uint32`：低 3 位是类型 `QI_VAL`/`QI_OPR`/`QI_OPERAND` 等，其余是操作符或操作数在池里的位置）、最后是操作数字符串池。`QueryItem` 的类型：`QI_VAL`（词位操作数，`valcrc` 哈希 + 字符串池偏移）、`QI_OPR`（操作符：`OP_NOT`、`OP_AND`、`OP_OR`、`OP_PHRASE`）、`QI_OPERAND` 等。`TSQueryParserStateData` 是解析器的状态（`polstr` 缓冲、`curpol` 当前操作符位置等）；`TSExecuteCallback` 是 `TS_execute` 的回调类型（`bool (*)(QueryOperand *val, void *arg)`）。`TSTernaryValue` 是内部三值：`TS_NO`、`TS_YES`、`TS_MAYBE`。

### `QueryItem` 的类型标签与后序序列

`QueryItem` 是一个 `uint32`：低 3 位（`QI_VAL`、`QI_OPR`、`QI_OPERAND`、`QI_PHRASE` 等的标记）决定这一项是什么，其余位给出它的索引或操作符。操作数（`QI_VAL`）的内容在 `QueryOperand` 里（`valcrc`（字符串 CRC 哈希，用于在表达式索引等地方快速比较）、`length`、`distance`（短语距离，对 `<N>`）、`weight`（权重限制位：A~D 哪些允许））；操作符是 `QI_OPR`，其值（`op` 字段）为 `OP_NOT`、`OP_AND`、`OP_OR`、`OP_PHRASE`。一个形如 `(cat & sat) | !dog` 的查询，其后序 `QueryItem[]` 是：`cat`、`sat`、`&`、`dog`、`!`、`|`（操作数在前，操作符在后）。求值时从左到右扫描，遇操作数压栈、遇操作符出栈计算 —— 这就是为什么 `tsquery` 的存储形式是「后序序列 + 操作数字符串池」。`tsquery` 的头部还有 `size`（QueryItem 个数）、`lenoperand`（字符串池长度）以及 `size` 与 `items[]` 的对齐。`tsquery` 还有一种「文字化」的表示（`tsquery_out` 输出 `'cat' & 'sat' | !'dog'` 这样的文本），便于阅读与调试。

### `tsvector` 的 `WordEntry` 与位置/权重

`WordEntry`（`ts_type.h`）有三个字段：`hashtrue`（是否哈希过）、`pos`（在词位池里的字节偏移）、`len`（词位长度，最高位可能是 `0x80000000` 之类的前缀/特殊标记）。`WordEntryPos` 是一个 `uint16`：低 12 位左右是位置值（1~16383），高 2 位是权重（`WordEntryPos` 的 A=3、B=2、C=1、D=0 的编码 —— 即权重 `WEIGHT_A` 等）。由于位置只有 14 位，一个词位在一个文档里的位置若超过 `MAXENTRYPOS`（16383）就会被截断（有 `tsvector` 的 size 上限）—— 这是 `tsvector` 的隐含上限之一。`tsvector` 的词位按字典序排序（`WordEntry` 的 `hashtrue` 之外用 `strncmp` 比较词位字节），`checkcondition_str` 用二分查找在 `WordEntry[]` 里定位目标词位，再检查它的位置数组是否满足查询的权重/距离要求。

## 机制是什么



正则路径以 Spencer 正则引擎为后端：模式文本按编码转为宽字符后编译，编译结果按「模式+编译标志+collation」缓存，执行时把目标串也转为宽字符并调用引擎。全文路径是另一套机制：`tsquery` 把查询文本解析为逆波兰形式的 `QueryItem` 序列（AND/OR/NOT/PHRASE 与词位操作数），`tsvector` 保存词位及其位置/权重；`TS_execute` 按查询树递归求值，由回调判断某个词位操作数是否存在。

两者都属于「模式/表达式 + 数据 → 布尔结果（可带附加信息）」，但语义层完全不同：正则匹配字符序列，全文匹配规范化后的词位并支持位置短语与权重。本机制不负责 `to_tsvector` 的分词与词典规范化细节，也不负责 GIN/GiST 的索引页结构；正则函数只调用引擎，不实现字符类、量词的匹配算法。

正则与全文都回答「模式 + 数据是否匹配」，但走的是两条完全不同的路。**正则**：把模式转成宽字符后编译（Spencer 的 `regcomp`），编译结果按（模式、编译标志、collation）缓存在会话里；执行时把目标串也转成宽字符交给 `regexec`。`RE_compile_and_execute` 是统一入口，并在不需要子匹配（`nmatch < 2`）时自动加 `REG_NOSUB`；`regexp_matches` 这类 SRF 首次调用一次性算出全部匹配位置，之后逐次组装结果。**全文**：`tsvector` 保存「规范化后的词位 + 位置 + 权重」，`tsquery` 保存查询表达式（逆波兰的 `QueryItem` 序列 + 操作数字符串池）。`TS_execute` 按后序序列用栈求值，词位操作数由回调（`checkcondition_str` 在 `tsvector` 里二分、`checkcondition_QueryOperand` 在查询操作数里查）判断是否存在；短语匹配要用位置、权重限制要用权重；内部有三值 `TSTernaryValue`（`TS_MAYBE` 只在缺位置求短语时出现），公开的 `TS_execute` 把它保守地当 true。

正则与全文虽然都做「匹配」，但机制上的差别很清楚：**正则**处理的是「字符流」，它的模式要编译成 NFA（正则引擎的内部形式），匹配是「在字符流上模拟 NFA」；数据库这层要做的是「编码转换（pg_wchar 宽字符）+ 编译缓存（按模式、flags、collation）+ 调用引擎」，并把捕获组的位置（`regmatch_t`）换算回文本切片。**全文**处理的是「词位流」：文档先经分词与词典规范化成为 `tsvector`（词位 + 位置 + 权重），查询解析成 `tsquery`（后序 `QueryItem` 序列）；匹配（`TS_execute`）只是「按后序序列做布尔运算」，每次遇到词位操作数就问一个回调「这个操作数在文档里吗、权重/位置对不对」。这样「怎么分词、怎么规范化」与「怎么匹配查询」是分开的：`TS_execute` 不关心词典，只关心回调。正则那边也有类似的分层：`regcomp`/`regexec` 不关心数据库编码，只处理 `pg_wchar`；`regexp.c` 负责数据库这层的编解码与缓存。

## 怎么实现的



1. `RE_compile_and_execute` 先按调用者是否需要子匹配设置 `REG_NOSUB`，再 `RE_compile_and_cache` 取已编译模式，最后 `RE_execute` 执行。是否返回捕获组信息由 `nmatch` 决定，因此同一模式在"只判真假"与"要子匹配"两种用途下可能对应不同编译标志。
2. `RE_compile_and_cache` 在缓存数组中按长度、编译标志、collation 与模式字节逐项比较，命中则移到数组前端（自组织策略），未命中才转宽字符并新建独立内存上下文编译，避免编译中途出错泄漏缓存资源。
3. `textregexeq` 是 `~` 操作符的实现：取左操作数为数据、右操作数为模式，固定 `REG_ADVANCED` 与当前 collation，`nmatch = 0` 表示只要布尔结果，因此可走 `REG_NOSUB` 快速路径。
4. `regexp_matches` 是集合返回函数：首次调用时在 `multi_call_memory_ctx` 里解析 flags、把输入串复制进多调用上下文，并由 `setup_regexp_matches` 一次性完成全部匹配（把原串转宽字符、编译模式、记录各次匹配与子表达式位置），后续每次调用只从已算好的位置表构造一个结果数组，直到耗尽。
5. `parse_tsquery` 按 flags 选择 tokenizer（标准、plain 或 websearch 风格），初始化 `TSQueryParserStateData` 与值解析器，`makepol` 生成后序（逆波兰）`QueryItem` 列表；空词位时发 NOTICE 并返回 size 为 0 的查询，过大则由 `TSQUERY_TOO_BIG` 报错，否则按 `COMPUTESIZE` 打包头部、QueryItem 与操作数字符串。
6. `TS_execute` 的公开返回类型是 `bool`，其实现将 `TS_execute_recurse(...) != TS_NO` 直接转为真假；只有内部递归及 `TS_execute_ternary` 返回 `TSTernaryValue`，保留 `TS_MAYBE`。该值仅在短语匹配需要词位位置而 caller 通过 `TS_EXEC_PHRASE_NO_POS` 表示未提供位置时出现；`TS_execute` 按源码注释将这种不确定情况视作 true。
7. `ts_match_tt` 是文本对文本的便捷入口：先把左侧经 `to_tsvector` 规范化、右侧经 `plainto_tsquery` 解析，再调 `ts_match_vq`；后者把 `tsvector` 的词位数组与操作数字符串放入 `CHKVAL`，交给 `TS_execute` 配 `checkcondition_str` 做二分查找与权重/位置检查。

实现要点：**正则的缓存**：`RE_compile_and_cache` 遍历一个固定大小的数组，按「模式长度与字节、`cflags`、`collation`」比较；命中就把它交换到数组头部（自组织，频繁的模式留在前面）；未命中就 `AllocSetContextCreate` 一个独立内存上下文，在里面转宽字符并 `pg_regcomp`，失败则删除上下文，成功则把条目存入。`RE_compile_and_execute` 的 `nmatch < 2 → cflags |= REG_NOSUB` 是一个直接的可省工作量的优化（不记录子匹配位置）。**`regexp_matches`** 是 SRF：首次调用（`SRF_IS_FIRSTCALL`）切到 `multi_call_memory_ctx`，算 `setup_regexp_matches`：把输入串复制到多调用上下文（因为后续调用要用）、转宽字符、编译、用 `regexec` 循环找出所有匹配（按 `g` 标志决定是否继续），把每个匹配的起止位置与子表达式位置存成数组；之后每次调用（`SRF_PERCALL`）从数组取下一个匹配，构造 `text[]` 结果返回，直到耗尽。**`parse_tsquery`** 的解析器：按 flags 选 tokenizer（`parse_tsquery` 的标准词法器、`plain` 的、`websearch` 的），用 `TSQueryParserStateData`（优先级栈 `polstr`、当前操作符位置 `curpol`）把中缀表达式转换为后序；`pushval_morph` 调词典对每个词位做规范化（可能展开成多个词位、带权重或前缀标志）；操作符的优先级：`!` 最高、`<->`/`<N>` 次之、`&` 再次、`|` 最低；最后 `COMPUTESIZE` 打包。**`TS_execute`**：`TS_execute_recurse(QueryItem *curitem, void *arg, uint32 flags, TSExecuteCallback chkcond)` 是一个递归函数，按下标 `curitem - item` 或 `curitem + 1` 移动：遇到 `QI_VAL` 调 `chkcond(&curitem->qoperand, arg)`，遇到操作符递归其两个（或一个）操作数并按 `OP_AND`/`OP_OR`/`OP_NOT`/`OP_PHRASE` 组合（`OP_PHRASE` 需要位置，若 `flags & TS_EXEC_PHRASE_NO_POS` 则返回 `TS_MAYBE`）；返回 `TSTernaryValue`。`TS_execute` 只是 `return TS_execute_recurse(...) != TS_NO`。**短语匹配**：`TS_phrase_execute` 传入左/右操作数各自的 `ExecPhraseData`（位置数组），计算满足距离（`<N>`）的组合。**`ts_match_vq`**：把 `tsvector` 的词位条目与 `tsquery` 的操作数装进 `CHKVAL`，`checkcondition_str` 在 `tsvector` 的词位数组里二分查找并比较权重位。

补充几个实现细节。**`pg_regcomp` 与字符类**：`pg_regcomp(re, string, len, cflags, collation)` 的 `collation` 参数被用来初始化字符分类（`pg_locale_t`；`[[::alpha:]]` 之类按 locale 判断），这也是「同一模式不同 collation 需要不同编译结果」的原因。**`REG_ADVANCED`**：PostgreSQL 用的是一组固定的高级正则标志（`REG_EXTENDED | REG_NOSUB | REG_NEWLINE | REG_ADVANCED` 之类），让 `~` 操作符的语言是「扩展正则 + 高级特性」（非贪婪、后行断言、`\m`/`\y` 词边界等），而不是 POSIX 基础正则。**`regexp_matches` 的 `setup_regexp_matches`**：`p = VARDATA_ANY(pattern)`、`flags` 解析为 `cflags` 和 `regexp_matches_options`（是否 global、是否只取第一个、是否要子匹配）；`pg_regcomp` 编译一次；然后在一个循环里 `pg_regexec` 从上次结束位置继续（`g` 标志）收集每个匹配的 `regmatch_t`（`rm_so`/`rm_eo`）与每个子表达式的起止，写入一个结果数组 `match_locs`。**`regexp_split_to_table`** 也是 SRF，它按匹配分隔符切分文本（`regexp_split_to_array` 是它的数组版本）。**`ts_match_vq`/`checkcondition_str`**：`CHKVAL` 结构包含 `tsvector *` 的词位数组与 `QueryOperand` 数组（`chkval->arrb`/`chkval->arrend` 等）；`checkcondition_str` 用 `TS_Compare`（`strncmp` 词位）在 `WordEntry` 里二分；找到后返回 `WeightCheck` 的结果（`ts_compare_weights` 检查权重位、位置数组用于短语）。**`ts_phrase_execute`**：它递归求值短语操作符两侧，分别得到 `ExecPhraseData`（位置数组 `pos`、长度 `npos`、是否 `negate`），然后检查是否存在 `posA[i] + N == posB[j]` 这样的组合（对 `<->` 是 N=1）；若任一侧没有位置信息（`TS_EXEC_PHRASE_NO_POS`），返回 `TS_MAYBE`。**`to_tsvector`/`tsvector` 的构建**：`parsetext` 用 `TSParserCache` 的分词器、`TSLexeme` 数组、按词典 `TSL_` 前缀处理 `Lexize`，每个词频/位置存进 `TSVectorBuildState`，最后 `tsvector_build` 排序去重（同一词位的多个位置合并成一个 `WordEntry` 的多个 `WordEntryPos`）。

## 一次操作里数据怎么变



再看一次全文查询：`SELECT to_tsvector('english', 'The fat cat sat on the mat') @@ to_tsquery('english', 'cat <-> mat')`。

`to_tsvector` 调 `parsetext`：先用默认分词器按空白与标点切出词 `The`、`fat`、`cat`、`sat`、`on`、`the`、`mat`，每个词交给 `english` 词典（停用词表 + Snowball 词干）：「The」是停用词丢弃、「fat」保留（位置 2）、「cat」保留（位置 3）、「sat」保留（位置 4）、「on」「the」停用词丢弃、「mat」保留（位置 6）—— 注意位置计数按原文的词序号（即使停用词被丢弃，位置编号仍有对应的序号）。`tsvector` 结果（排序后，词位按字节序）：`'cat':3 'fat':2 'mat':6 'sat':4`。

`to_tsquery('english', 'cat <-> mat')`：`parse_tsquery` 解析出 `cat`、`mat` 两个操作数与 `PHRASE` 操作符，词典把 `cat`/`mat` 规范化（词干后仍是 cat/mat），得到后序序列：`QI_VAL "cat"`、`QI_VAL "mat"`、`QI_OPR OP_PHRASE`（距离 1）。`@@` 的 `ts_match_vq(tsvector, tsquery)`：把 `tsvector` 的词位数组与词位池、`tsquery` 的操作数数组装进 `CHKVAL`，调 `TS_execute(query, &chkval, flags, checkcondition_str)`。`TS_execute` 遍历后序序列：第一个 `QI_VAL cat` → `checkcondition_str` 在 tsvector 的词位里二分找到 `cat`（位置 3，权重 D）→ 压栈 true；`QI_VAL mat` → 找到（位置 6）→ 压栈 true；`OP_PHRASE` → 弹出两个操作数，检查「cat 的位置 3 与 mat 的位置 6 是否满足距离（<-> 要求相邻，即位置差为 1？）」—— 实际 `<->` 是「紧邻」（next）的词位，位置 3 与 6 差 3 → 不满足 → 结果 false。若查询是 `'cat <3> mat'`（距离恰为 3）→ true。这说明短语匹配需要 `tsvector` 里的位置信息，而 `TS_execute` 的 `flags` 里可以带 `TS_EXEC_PHRASE_NO_POS` 表示「不提供位置」（此时短语判断会得到 `TS_MAYBE`）。

### 再看一次 `regexp_replace` 与 `ts_match_tt`

**`regexp_replace('abc123def', '[0-9]+', '#', 'g')`**：`regexp_replace(text, pattern, replacement, flags)` 编译模式（`nmatch` 不为 0，因为替换要定位匹配区间），循环 `pg_regexec` 找每个匹配：`abc123def` 的第一个匹配是 `123`（位置 3..6）→ 把 `abc` + `#` 写入结果缓冲，从匹配结束处继续；没有更多数字 → 追加 `def` → 得到 `abc#def`。替换串里的 ``、`\&` 等会被解释为子表达式引用（`replace_text_regexp` 处理 `replacement` 的转义）；`flags` 的 `g` 决定是否全局替换（否则只替换第一个）。

**`SELECT 'fat cat sat'::text @@ 'cat'::tsquery`**：`@@` 有 `text @@ text` 的形式？ —— 实际 `text @@ text` 不是内置（`@@` 两边是 `tsvector`/`tsquery`，或 `text @@ tsquery` 会把 text 隐式 `to_tsvector`？ 旧版本允许 `text @@ tsquery`，还有 `ts_match_tt(text, text)` 这个函数把两侧分别 `to_tsvector` 与 `plainto_tsquery`）；`ts_match_tt('fat cat sat', 'cat')`：左 `to_tsvector('fat cat sat')`（用默认配置）→ `'cat':2 'fat':1 'sat':3`；右 `plainto_tsquery('cat')` → `'cat'`；`ts_match_vq` 把 tsvector 的词位与 tsquery 的操作数装进 `CHKVAL`，`TS_execute` 遇到 `QI_VAL cat` 调 `checkcondition_str`：在 `WordEntry[]` 里二分找 `cat` → 找到（位置 2、权重 D）→ 返回 true（`tsquery` 的 `'cat'` 无权重限制）→ 结果 true。

### `tsvector` 的合并与 `tsquery` 解析里的一次失败

**合并两个 tsvector**：`SELECT to_tsvector('a b') || to_tsvector('c d')`。`tsvector_concat` 把两个 `tsvector` 的词位合并并「按第一个文档的最大位置偏移第二个文档的位置」：左边 `'a':1 'b':2`，右边 `'c':1 'd':2`，偏移后右边变成位置 3、4 → 结果 `'a':1 'b':2 'c':3 'd':4`。实现是归并两个已排序的词位数组（相同的词位合并位置数组），所以「连接」不只是文本拼接，而是保留全部位置供短语查询使用。

**`tsquery` 过大**：若查询里有非常多的操作符/操作数（超过 `TSQUERY_TOO_BIG` 的上限），`parse_tsquery` 在 `makepol`/`pushval` 时发现缓冲区超过阈值 → `ereport(ERROR, errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED), errmsg("tsquery is too large"))`。若解析后没有任何有效词位（例如全是停用词）→ 发一条 `NOTICE` 并返回一个 `size` 为 0 的 `tsquery`；它在求值时相当于「什么都不匹配」（`TS_execute` 对空 `tsquery` 返回 false）。

## 边界与常见误解

- **误解：正则与全文是一回事。** 不是：正则匹配字符序列（可以任意组合、有捕获组），全文匹配「规范化后的词位」并支持位置短语与权重。
- **误解：正则每次执行都要重新编译。** 不：按（模式、`cflags`、`collation`）缓存；同一查询重复执行命中已编译的结果。
- **误解：同一模式只有一份编译结果。** 不一定：要子匹配（`nmatch >= 2`）与不要子匹配（自动加 `REG_NOSUB`）是不同的 `cflags`，可能是两个缓存条目。
- **误解：正则的字符类与数据库 encoding 无关。** 字符类（如 `[[:alpha:]]`）受 collation 的 `LC_CTYPE` 影响，所以 collation 进入缓存键；引擎按 `pg_wchar`（码点）工作。
- **误解：`tsquery` 是一棵指针树。** 存储形式是逆波兰的 `QueryItem` 序列加操作数字符串池（求值时用操作数栈），不是指针树 —— 这样便于序列化与按文本形式保存。
- **误解：`TS_MAYBE` 是普通词位回调的返回值。** 它只在短语匹配需要位置而调用者通过 `TS_EXEC_PHRASE_NO_POS` 表示未提供位置时出现；公开的 `TS_execute`（返回 bool）把它当作「可能匹配」而取 true。
- **误解：全文匹配不依赖位置。** 短语（`<->`、`<N>`）依赖 `tsvector` 里的位置；权重（A~D）用于 `ts_rank` 与带权重限制的查询。
- **边界**：本页讲正则的编译/缓存/执行与全文的 `tsquery`/`tsvector`/`TS_execute`。分词与词典规范化（`to_tsvector` 的细节）、GIN/GiST 索引页结构在别的页面。

## 关键取舍


- **源码事实：**正则编译结果按模式、flags、collation 缓存，命中时把条目移到数组前端；`nmatch < 2` 会自动加入 `REG_NOSUB`。**架构推论：**以缓存查找与搬移换取重复查询免编译，代价是同一模式在"要子匹配"与"不要子匹配"场景下会编译成两份；若按模式单一缓存，就无法同时获得 `REG_NOSUB` 的执行收益。
- **源码事实：**`regexp_matches` 首次调用就一次性算出全部匹配位置，后续调用只组装结果。**架构推论：**把匹配成本集中到首调用，使 SRF 每次返回的固定开销很低，代价是即使调用者只取第一行也已付出全量扫描；若逐次增量匹配，则每次都要维护可恢复的引擎状态。
- **源码事实：**`TS_execute` 对外返回 `bool`，将递归结果中除 `TS_NO` 外都映射为 true；`TS_MAYBE` 是内部三值递归 / `TS_execute_ternary` 的结果，只可能源于短语求值缺少位置（`TS_EXEC_PHRASE_NO_POS`），不是普通词位回调的一般状态。**架构推论：**把“缺少位置时无法确定短语关系”保留为内部 maybe，并由 bool API 保守映射为可能匹配，避免误判为不匹配；需要精确保留不确定性的调用者应使用 ternary 入口。

- **源码事实：正则编译结果按模式、flags、collation 缓存，命中时把条目移到数组前端；`nmatch < 2` 会自动加入 `REG_NOSUB`。** 架构推论：以缓存查找与搬移换取重复查询免编译，代价是同一模式在「要子匹配」与「不要子匹配」场景下会编译成两份；若按模式单一缓存，就无法同时获得 `REG_NOSUB` 的执行收益。
- **源码事实：`regexp_matches` 首次调用就一次性算出全部匹配位置，后续调用只组装结果。** 架构推论：把匹配成本集中到首调用，使 SRF 每次返回的固定开销很低，代价是即使调用者只取第一行也已付出全量扫描；若逐次增量匹配，则每次都要维护可恢复的引擎状态。
- **源码事实：`TS_execute` 对外返回 `bool`，将递归结果中除 `TS_NO` 外都映射为 true；`TS_MAYBE` 是内部三值递归/`TS_execute_ternary` 的结果，只可能源于短语求值缺少位置（`TS_EXEC_PHRASE_NO_POS`），不是普通词位回调的一般状态。** 架构推论：把「缺少位置时无法确定短语关系」保留为内部 maybe，并由 bool API 保守映射为可能匹配，避免误判为不匹配；需要精确保留不确定性的调用者应使用 ternary 入口。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/adt/regexp.c` | `RE_compile_and_execute` | 决定是否要子匹配、取编译缓存并执行匹配。 |
| `src/backend/utils/adt/regexp.c` | `textregexeq` | `~` 操作符入口，以固定编译标志与当前 collation 判定匹配。 |
| `src/backend/utils/adt/regexp.c` | `regexp_matches` | 集合返回函数，首调用完成全部匹配、逐次输出结果数组。 |
| `src/backend/utils/adt/tsvector_op.c` | `TS_execute` | bool API：把递归执行结果除 `TS_NO` 外映射为 true；内部 maybe 仅关联缺少短语位置的情形。 |
| `src/backend/utils/adt/tsvector_op.c` | `TS_execute_ternary` | 保留并返回内部 `TSTernaryValue`，使调用者可以区分 `TS_MAYBE`。 |
| `src/backend/utils/adt/tsvector_op.c` | `ts_match_tt` | 文本对文本入口，先经 to_tsvector/plainto_tsquery 再复用向量查询匹配。 |
| `src/backend/utils/adt/tsquery.c` | `parse_tsquery` | 依 flags 选 tokenizer，生成逆波兰 QueryItem 并打包为 TSQuery。 |

- `src/backend/utils/adt/regexp.c`：`RE_compile_and_cache`、`RE_compile_and_execute`、`RE_execute`、`textregexeq`、`textregexne`、`texticregexeq`、`regexp_matches`、`setup_regexp_matches`、`regexp_replace`、`regexp_split_to_array`、`regexp_split_to_table`、`regexp_count`、`regexp_instr`、`regexp_substr`、`regexp_like`。
- `src/backend/regex/`：`regcomp.c`、`regexec.c`、`regexport.c`、`regis.c`（Spencer 正则引擎）。
- `src/backend/utils/adt/tsvector.c` / `tsvector_op.c`：`to_tsvector` 相关、`TS_execute`、`TS_execute_recurse`、`TS_phrase_execute`、`ts_match_vq`、`ts_match_tt`、`ts_rank`、`ts_headline`；`tsquery.c`：`parse_tsquery`、`plainto_tsquery`、`phraseto_tsquery`、`websearch_to_tsquery`、`pushval_morph`、`makepol`。
- `src/include/tsearch/ts_type.h`：`tsvector`、`WordEntry`、`tsquery`、`QueryItem`；`src/include/tsearch/ts_public.h`：`TSExecuteCallback`、`TS_execute` 声明。

## 参考

- [PostgreSQL 文档：正则表达式](https://www.postgresql.org/docs/current/functions-matching.html) —— 说明 `~` 类操作符与 `regexp_matches` 的语义差异。
- [PostgreSQL 文档：文本搜索查询](https://www.postgresql.org/docs/current/datatype-textsearch.html) —— 介绍 tsvector/tsquery 表示与短语、权重语义。
- [PostgreSQL 官方源码：tsquery 解析](https://github.com/postgres/postgres/blob/master/src/backend/utils/adt/tsquery.c) —— 对照 tokenizer 选择与逆波兰打包。

## 与主核 / AI 的关系


暂无直接对应。主核可借鉴"编译结果按模式指纹缓存"与"表达式树 + 回调求值"的两层结构；正则引擎与分词词典属于外部能力，需单独选型。

这一页把两个「模式匹配」系统放在一起对比：正则（字符层面、通用、有捕获组）与全文（词位层面、经过词典规范化、支持位置短语与权重）。它们各自的关键工程点是：正则要「编译一次、多次执行」，所以有按（模式、flags、collation）的缓存，并且有 `REG_NOSUB` 这类按用途选择编译标志的优化；全文要把「查询表达式」变成一种可序列化、可用栈求值的形式（逆波兰 `QueryItem`），并把「某个词位在不在文档里、在什么位置、什么权重」交给回调 —— 这样同一份 `TS_execute` 可以服务于 `tsvector` 内存值、表达式索引、以及各种存储实现。对自研内核的启发：模式匹配不要每次都重新编译；「匹配」与「存储/索引」之间用回调或接口隔开（全文的 `checkcondition` 回调就是一个好例子）。

