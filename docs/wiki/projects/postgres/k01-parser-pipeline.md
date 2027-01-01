---
project: postgres
feature: parser-pipeline
page_type: feature
schema_version: 2
refs:
  - path: src/backend/parser/parser.c
    symbols: [raw_parser]
  - path: src/backend/parser/scansup.c
    symbols: [downcase_truncate_identifier, scanner_isspace]
---

# SQL 词法与语法解析

<figure class="wiki-viz" data-viz="postgres-k01-parser-pipeline" data-kind="flow-chart" data-title="SQL 词法与语法解析"></figure>

## 一句话职责


解析流水线把 SQL 源文本变成只含语法结构、尚未解析语义的 raw parse tree。

讲 PostgreSQL 的 SQL 词法与语法解析：flex 词法器与 bison 文法如何由 raw_parser 组合、RawStmt 与 raw 节点、RawParseMode 对片段的复用、标识符折叠截断与多词关键字的前瞻处理。

## 先讲个场景

一条 SQL 文本到达后端后，第一步是解析：把它切成 token（词法），再按文法归约成一棵树（语法）。PostgreSQL 把这一步叫「raw parse」，产出的树是 raw parse tree —— `SelectStmt`、`InsertStmt`、`A_Expr`、`RangeVar` 之类的节点。它此时还不懂表是否存在、列是否存在、类型是什么；这些是下一步「语义分析」（`parse_analyze`）的事。

这一层的实现是经典的 flex + bison：`scan.l` 描述 token 的匹配规则（关键字、标识符、数字、字符串、运算符、注释、空白），`gram.y` 描述文法与归约动作（一个 `a_expr` 归约成什么样的 `A_Expr` 节点）。两个文件在构建期被 flex 与 bison 生成成普通 C 代码（`scan.c`/`gram.c`），运行期没有外部依赖。`raw_parser` 是入口：它初始化扫描器（把关键字表接上）、初始化 bison 状态、调用 `base_yyparse`，最后返回一个 `RawStmt` 的列表。

有两个设计细节值得一提。其一，解析器**刻意不访问任何表** —— 源码注释说明这样即使处在已中止的事务里也能完成基本解析；代价是语义工作都留给了 analyze。其二，`base_yylex` 做一次 token 前瞻，把 `NOT NULL`、`WITH TIME ZONE` 这种多词形式合并成一个 token，于是文法不必为了这些多词关键字而破坏 LALR(1) 的前瞻限制。

## 数据结构长什么样


### `RawStmt` 与节点类型

`raw_parser` 的返回值是 `List *`，元素是 `RawStmt`。一个 `RawStmt` 除了 `stmt`（指向具体的语句节点，如 `SelectStmt`、`InsertStmt`、`CreateStmt`）之外，还带着 `stmt_location` 与 `stmt_len`：这条语句在原始查询字符串里的起始位置与长度。这对后续报错（要指出是哪条语句、哪个位置）和日志都很有用 —— 一条查询串里有多条语句时尤其如此。

具体节点都定义在 `parsenodes.h` 中。以查询为例：`SelectStmt` 里有 `distinctClause`、`intoClause`、`targetList`（`ResTarget` 列表，每项的 `val` 是表达式）、`fromClause`（表引用，可能是 `RangeVar`、`JoinExpr`、`RangeSubselect` 等）、`whereClause`、`groupClause`、`havingClause`、`sortClause`、`limitCount`/`limitOffset`、`withClause`、`op`（集合运算：`SETOP_UNION`/`INTERSECT`/`EXCEPT`）等。表达式节点有 `A_Const`（常量）、`ColumnRef`（列引用）、`A_Expr`（运算符表达式，`kind` 区分 `AEXPR_OP`/`AEXPR_IN`/`AEXPR_BETWEEN`/`AEXPR_LIKE` 等）、`A_Star`（`*`）、`ParamRef`、`TypeName`、`TypeCast` 等 —— 它们都是「未解析」形式，`A_Expr` 里的 `name` 只是一个名字列表，不是操作符 OID。

### `scanner_init` 与关键字表

词法分析的入口是 `scanner_init(const char *str, core_yyscan_t yyscanner)`。它调用 flex 生成的 `yylex_init` 建立扫描器状态，然后把 `ScanKeywords`（关键字名数组）与 `ScanKeywordTokens`（对应的 token 编号数组）交给扫描器 —— 这样 `scan.l` 在读到一个标识符时能查表判断它是不是关键字、是哪个 token。`yyextra`（指向 `core_yy_extra_type`）里保存当前扫描器的辅助数据：关键字表指针、查询串的起始位置（用于报错时定位）、是否有语法错误的标志、以及 `RawParseMode` 的 lookahead token 与 `have_lookahead`。

### `RawParseMode`

`RawParseMode` 是一个枚举：`RAW_PARSE_DEFAULT`、`RAW_PARSE_TYPE_NAME`、`RAW_PARSE_PLPGSQL_EXPR`、`RAW_PARSE_PLPGSQL_ASSIGN1`/`2`/`3`。它让同一个 `raw_parser` 能解析完整语句、类型名、PL/pgSQL 的表达式与赋值目标 —— 做法是 `mode_token[]` 把模式映射成 `MODE_TYPE_NAME` 之类的 token，预置进 `lookahead_token`，文法开头有一条 `mode` 规则按它选择起始产生式。

### `core_yy_extra_type`：扫描器的随身状态

`yyextra` 指向的 `core_yy_extra_type` 是词法+语法共用的一份状态，字段包括：`keywords`（关键字名数组）与 `keyword_tokens`（对应 token 编号数组），`scanner_held` 之类标志、输入串的起始指针（`str`），`parsetree`（语法归约的最终结果，`List *`），`lookahead_token` 与 `have_lookahead`（`RawParseMode` 预置的起始 token），`paren_depth`（括号嵌套深度，用于判断某些位置上的 token 是否有歧义），以及 `lloc` 类型的 `yylloc` 位置信息。法号 `yyerror` 与 `base_yylex` 都能访问它。所有节点都分配在调用时的 `CurrentMemoryContext` 里，返回后由调用方负责。

### `TypeName` 与 `RangeVar` 这些「未解析」节点

`RangeVar` 是最典型的名字占位：`catalogname`、`schemaname`、`relname`（都是字符串）、`inh`（是否包含子表，来自 `ONLY` 与否）、`relpersistence`、以及 `location`（在源串中的位置）。它只是一个名字，不是关系 OID。`TypeName` 描述一个类型名：`names`（如 `pg_catalog`/`int4` 的名字列表）、`typmods`（类型修饰，如 `numeric(10,2)` 的 `10, 2`）、`arrayBounds`（数组维度）、`setof`（是否 `SETOF`）等 —— 与 `RangeVar` 一样尚未解析成 `pg_type` 的 OID。`A_Expr` 表达运算符式的表达式，`kind` 区分运算符、`IN`、`BETWEEN`、`LIKE`、`IS NULL` 等，`name` 是名字列表（未解析成操作符 OID）。

## 机制是什么



`raw_parser` 组合 flex 词法分析器与 bison 语法分析器：`scanner_init` 初始化扫描器并把关键字表接入，`parser_init` 初始化语法分析状态，`base_yyparse` 产出 `yyextra.parsetree`。返回值是按 `RawParseMode` 组织的一个或多个 `RawStmt`，其内部只保留语法糖层面的节点，例如 `RangeVar`、`A_Expr`、`SelectStmt` 等。

这一阶段刻意不做表访问，源码注释明确说明这样即使处在已中止事务中也能完成基本解析，代价是产出的树必须交给语义分析补全语义。因此本机制不负责类型推断、函数解析、权限检查或规则改写；它也不负责执行，连表名是否存在都不确认。标识符的大小写折叠与截断属于词法支持，目标列、子句和表达式的语义留给后续阶段。

SQL 解析分两步：**词法**（`scan.l`，flex 生成）把文本切成 token；**语法**（`gram.y`，bison 生成）按文法把 token 归约成树。`raw_parser` 是这两步的入口：它用 `scanner_init` 建立扫描器（把关键字表接上）、用 `parser_init` 初始化 bison 状态、调用 `base_yyparse` 得到 `yyextra.parsetree`。产出的树是 raw parse tree —— 只有语法层面的节点（`SelectStmt`、`A_Expr`、`RangeVar`…），不含任何语义解析结果（表 OID、操作符 OID、类型）。这一阶段刻意不访问表，所以它在事务已中止的状态下也能完成；语义留给 `parse_analyze`。`RawParseMode` 让同一个入口还能解析「类型名」「PL/pgSQL 表达式」「PL/pgSQL 赋值目标」这类片段：预置一个 mode token 当作起始符号。

### 为什么用「两阶段解析」

把解析拆成「raw（语法）→ analyze（语义）」，主要是为了让文法对系统目录一无所知。语法分析只需要知道「哪些词是关键字、哪些词能当标识符、语法规则是什么」，这些在构建期就固定了；而「这个表叫 `t` 是指哪张表、`>` 是哪个操作符、`b` 是什么类型」依赖运行期的目录内容与 `search_path`。如果把这些写进文法动作，就得在按 token 归约的同时访问系统目录，那么：文法要随目录内容变化、错误恢复时要考虑「事务已中止、不能读表」的情形，而且 PL/pgSQL 等复用同一份文法的场景也得跟着改。分层之后，raw 树可以缓存（例如预备语句的分析前形式）、可以单独测试，事务状态也不影响它。

### 与后续阶段的分工

- 本页（raw parse）：文本 → raw parse tree。不做类型推断、不查函数、不查权限、不知道表是否存在。
- 语义分析（`parse_analyze`）：raw tree → `Query` 树。解析名字（`pg_class`/`pg_proc`/`pg_type`）、做类型推断、构造 `Var`/`OpExpr`/`FuncExpr`。
- 重写（rewrite）：把视图、规则展开成新的 `Query`。
- 规划（planner）：`Query` → `PlannedStmt`（执行计划）。
- 执行（executor）：`PlannedStmt` → 结果。
这个链条也解释了为什么 `raw_parser` 的「无锁、纯内存」只在第一步成立：后续每一步都要访问目录或共享状态。

## 怎么实现的



1. 调用方（如 `postgres.c` 处理查询串、`parse_type.c` 解析类型名、`spi.c` 处理预备语句）传入源文本和 `RawParseMode`；模式决定是否预置 lookahead token。
2. `raw_parser` 用 `scanner_init` 建立 `core_yyscan_t`，把 `ScanKeywords` 和 `ScanKeywordTokens` 交给扫描器，使关键词能被识别成独立 token。
3. 当 `mode != RAW_PARSE_DEFAULT` 时，函数从 `mode_token[]` 取对应的 `MODE_*` token 存入 `yyextra.lookahead_token` 并置 `have_lookahead = true`。这让同一套文法可以解析表达式片段、类型名或 PL/pgSQL 赋值目标。
4. `parser_init` 初始化 bison 状态，`base_yyparse` 消费 token 并调用文法动作构造 raw 节点；词法层的 `base_yylex` 过滤器通过一次 token 前瞻把 `NOT`、`WITH`、`NULLS_P`、`FORMAT`、`WITHOUT` 等替换为 `*_LA` 形式，避免文法需要多 token 前瞻而破坏 LALR(1)。
5. 由 `scansup.c` 提供词法支持：`downcase_truncate_identifier` 对未加引号标识符做折叠与截断，内部 `downcase_identifier` 对 7 位 ASCII 直接转小写，对单字节编码的高位字符才用 `tolower()`，随后在超过 `NAMEDATALEN` 时调用 `truncate_identifier`，并按 `pg_mbcliplen` 保证不切断多字节字符。
6. `scanner_isspace` 用硬编码的空格、制表、换行、回车、垂直制表、换页字符集合判断空白，源码注明必须与 `scan.l` 的 `{space}` 集合一致，避免使用可能受 locale 影响的 `isspace()`。
7. `scanner_finish` 释放扫描器；`yyresult` 非零表示语法错误，此时返回 `NIL`，否则返回 `yyextra.parsetree`。整条路径都在当前内存上下文分配，无共享状态或锁。

实现上的几个要点：**关键字表**。`ScanKeywords`（名字）与 `ScanKeywordTokens`（token 编号）由 `kwlist.h` 在构建期生成，`scanner_init` 把它们交给扫描器；每个关键字还有一个类别决定它能否当标识符。**多词 token 的前瞻合并**。`scan.l` 里的 `base_yylex` 包住 `yylex`：取一个 token 后看一看下一个，如果组成 `NOT NULL`、`WITH TIME ZONE` 等多词形式就合并成一个 `*_LA` 形式的 token —— 源码注释说明这样做避免了扫描器回溯，也让文法保持 LALR(1)。**标识符折叠与截断**（`scansup.c`）：未加引号的标识符经 `downcase_truncate_identifier` 折叠（7 位 ASCII 直接转小写，单字节编码的高位字符用 `tolower()`，多字节原样保留），超过 `NAMEDATALEN` 时用 `truncate_identifier` 截断并用 `pg_mbcliplen` 保证不切断多字节字符。**空白判定**用硬编码的字符集合（`scanner_isspace`），源码注明必须与 `scan.l` 的 `{space}` 集合一致，以避开 locale 的影响。**内存**：整条路径都在当前内存上下文分配，无共享状态、无锁。

### 生成物与构建期依赖

`scan.l` 与 `gram.y` 是「源文件」，构建时由 flex 生成 `scan.c`、由 bison 生成 `gram.c`（以及一些辅助文件；`gram.c` 实际上是包含在 `gram.y` 里由 bison 生成的 `.c`）。运行期 PostgreSQL 不依赖 flex/bison。这也是为什么修改语法（加一个新关键字、改一条产生式）后必须重新跑构建 —— 而这些生成物通常不提交（或者由源码树里的 Makefile 规则重新生成）。

### 错误上报在解析层怎么发生

`syntax error at or near 某 token` 是由 `scan.l` 里的 `yyerror` 发出的。它从 `yyextra` 里取输入串与当前位置（`yylloc`），用 `scanner_errposition` 计算字符位置，再调 `ereport(ERROR, (errcode(ERRCODE_SYNTAX_ERROR), errmsg(...), errposition(pos)))`。因为调的是 `ereport(ERROR)`（见 j10 的错误上报页），事务会被中止、错误长跳到 `PostgresMain`。另外，词法器在遇到无法识别的字符、未闭合的字符串/注释、非法转义时也会报错；`scanner_isspace` 的错误使用（受 locale 影响）曾被源码特别避免。

## 一次操作里数据怎么变


走一遍 `SELECT a FROM t WHERE b > 1`。

`raw_parser(str, RAW_PARSE_DEFAULT)` 先调 `scanner_init` 建立扫描器，把关键字表接上；再 `parser_init` 初始化 bison 状态。随后 `base_yyparse` 反复调 `base_yylex` 取 token：`SELECT` 被查表识别为关键字 token；`a` 是未加引号的标识符，经 `downcase_truncate_identifier` 折叠（已经小写，不变）；`FROM`、`WHERE` 是关键字；`t`、`b` 是标识符；`>` 是运算符 token；`1` 作为 `ICONST` 返回，同时记录其整数值。空白被跳过，每个 token 在 `yyextra` 里记录自己的位置（`yylloc`），用于报错。

归约过程（简化）：`1` 归约成 `A_Const`（值为整数 1）；`b` 归约成 `ColumnRef`（fields 中是名字 `b`）；`b > 1` 归约成 `A_Expr`，其 `kind = AEXPR_OP`、`name` 是包含 `">"` 的名字列表、`lexpr` 与 `rexpr` 分别是上述两个节点。`a` 归约成 `ResTarget`（`val` 是一个 `ColumnRef`）。`SELECT a FROM t WHERE b > 1` 最终归约成 `SelectStmt`：`targetList` 含一个 `ResTarget`、`fromClause` 含一个 `RangeVar`（表名 `t`、`schemaname = NULL`、`relname = "t"`）、`whereClause` 是那个 `A_Expr`。最外层的 `stmtmulti` 规则把它包成 `RawStmt`（记下 `stmt_location` 与 `stmt_len`）并放进返回列表。

`base_yyparse` 返回 0，`raw_parser` 返回这个列表。之后 `parse_analyze` 接手：`RangeVar` 的 `t` 被解析成真实的表（查 `pg_class`，得到 OID）、`ColumnRef` 的 `a`/`b` 被解析成 `Var`（带表的 `rtindex` 与列号）、`A_Expr` 的 `>` 被解析成操作符 OID 并做类型推断，最终产出 `Query` 树。语法有错时则不同：bison 调 `yyerror`，它用 `parser_errposition` 报 `syntax error at or near "..."`（`ereport(ERROR)`，走 j10 的错误上报机制），并置错误标志；`base_yyparse` 返回非零，`raw_parser` 返回 `NIL`。

如果模式不是默认值（例如 SPI 要解析一个表达式片段 `RAW_PARSE_PLPGSQL_EXPR`），`raw_parser` 会把 `MODE_PLPGSQL_EXPR` 作为 lookahead token 预置进去，文法从对应的起始产生式开始，于是同样的词法与表达式规则被复用。

### 一个非默认模式的例子

`parse_type.c` 想要把 `int4[]` 或 `character varying(10)` 这样的类型名解析成 `TypeName` 节点时，调用 `raw_parser(*str, RAW_PARSE_TYPE_NAME)`（或经由 `typeStringToTypeName` 之类的帮助函数）。`raw_parser` 发现 `mode != RAW_PARSE_DEFAULT`，从 `mode_token[]` 取出 `MODE_TYPE_NAME` 放进 `yyextra.lookahead_token`，置 `have_lookahead = true`。文法开头的规则看到这个起始 token 后走「解析一个 `Typename`」的产生式，返回的 `RawStmt->stmt` 是一个 `TypeName` 节点（而非语句节点）。词法与标识符折叠规则完全复用，所以 `int4[]` 和 `int4` 在词法层看到的东西与在普通 SQL 里一样：标识符 `int4`、方括号、数组维度。

### 语法错误时的数据变化

当 `base_yyparse` 遇到不符合文法的 token（比如 `SELECT FROM`），bison 会调用 `yyerror`。`yyerror` 通过 `ereport(ERROR, ...)` 抛错 —— 这意味着控制流不再返回 `raw_parser`，而是长跳到外层的 `PG_exception_stack`（`PostgresMain` 的 `PG_CATCH`），当前事务被中止。`raw_parser` 里「返回 NIL」的那条路径只对 `base_yyparse` 正常返回非零（错误恢复后）成立，实际的 SQL 解析路径几乎总是直接以异常结束。之后 `exec_simple_query` 的 `PG_TRY` 捕获它，发 `ErrorResponse` 给客户端、中止事务，并在 `ReadyForQuery` 里报状态 `'E'`（失败事务状态）。这条链正是「解析错误」与「执行错误」在错误处理上的统一之处：都是 `ereport(ERROR)`。

## 边界与常见误解


- **误解：解析阶段会检查表是否存在。** 不。`raw_parser` 不访问任何目录，源码注释说明这样即使当前事务已中止也能完成基本解析。表名是否存在是 `parse_analyze` 的事。
- **误解：解析失败返回一棵「错误树」。** 语法错误时 `yyerror` 直接 `ereport(ERROR)`（经 j10 的错误上报机制抛出一个 ERROR），并置错误标志；`raw_parser` 返回 `NIL`，调用方拿到的是 `NIL` 且当前事务已被错误中断。
- **误解：关键字就是关键字。** 每个关键字在 `kwlist.h` 里有一个类别（`UNRESERVED_KEYWORD`、`COL_NAME_KEYWORD`、`TYPE_FUNC_NAME_KEYWORD`、`RESERVED_KEYWORD`），决定它能否作为列名、函数名或类型名 —— 这是 SQL 兼容性的一部分。
- **误解：引号标识符也会折叠为小写。** 双引号内的标识符保留大小写与内容；只有未加引号的标识符会折叠（且多字节字符不折叠，只对单字节/ASCII 处理）。
- **误解：`RawParseMode` 是另一套解析器。** 不是同一份词法与文法，只是由预置的 mode token 选择不同的起始产生式。
- **边界**：本页只讲词法与语法（产出 raw parse tree）。语义分析（`parse_analyze`）、重写、规划、执行各自另有页面；`raw_parser` 的输出只是 `parse_analyze` 的输入。

- **误解：解析器知道哪张表。** 不。`RangeVar` 只是一个名字；`A_Expr` 的名字也只是一个字符串列表。表和操作符的解析都在 `parse_analyze`。
- **边界**：本页只讲 raw parse；`parse_analyze`、重写、规划、执行在别的页面。

## 关键取舍


- **源码事实：**解析器被约束为不访问表，因此 raw tree 保留 `RangeVar`、`A_Expr` 等未解析形式。**架构推论：**这换来在事务已中止等异常状态下仍可解析的能力，代价是同一份语义工作必须集中在 analyze 阶段；若把名字解析放进文法动作，文法就要访问系统目录，错误恢复与事务状态处理会复杂得多。
- **源码事实：**`base_yylex` 用前瞻过滤器而不是在 `scan.l` 里识别多词 token，注释指出这样避免扫描器回溯。**架构推论：**用一次前瞻换取 LALR(1) 文法与扫描器性能；若在文法里直接容纳多词 token，需要允许词间注释并引入回溯，常规解析成本上升。
- **源码事实：**未加引号标识符的折叠只对单字节编码使用 locale `tolower()`，多字节字符原样保留；截断用 `pg_mbcliplen`。**架构推论：**放弃了 SQL99 的完整 Unicode 大小写规范化，以避免依赖尚未具备的基础设施；若强行按 locale 折叠多字节字符，可能产生长度变化并破坏后续字符边界。

- **源码事实：解析器不访问表，raw tree 保留 `RangeVar`/`A_Expr` 等未解析形式。** 架构推论：换来在事务已中止等异常状态下仍可解析，代价是语义工作集中在 analyze 阶段；若把名字解析写进文法动作，文法就要访问系统目录，错误恢复与事务状态处理都会复杂得多。
- **源码事实：`base_yylex` 用一次前瞻过滤器而不是在 `scan.l` 里识别多词 token。** 架构推论：用一次前瞻换 LALR(1) 文法与扫描器性能；若在文法里直接容纳多词 token，需要允许词间注释并引入回溯，常规解析成本上升。
- **源码事实：未加引号标识符的折叠只对单字节编码用 locale 的 `tolower()`，多字节原样保留，截断用 `pg_mbcliplen`。** 架构推论：放弃 SQL99 的完整 Unicode 大小写规范化以避免依赖尚不具备的基础设施；若按 locale 折叠多字节字符，可能产生长度变化并破坏后续字符边界。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/parser/parser.c` | `raw_parser` | 初始化扫描器与文法、选择解析模式并返回 raw parse tree |
| `src/backend/parser/scansup.c` | `downcase_truncate_identifier` | 未加引号标识符的大小写折叠与按字节安全截断入口 |
| `src/backend/parser/scansup.c` | `scanner_isspace` | 判定与 `scan.l` 一致的空白字符集合 |

- `src/backend/parser/parser.c`：`raw_parser`、`parser_init`、`base_yyparse` 的调用与 `mode_token[]`。
- `src/backend/parser/scan.l`（及生成物 `scan.c`）：词法规则、`base_yylex`、`yyerror`。
- `src/backend/parser/gram.y`（及生成物 `gram.c`）：文法与归约动作（构造 `SelectStmt`/`A_Expr`/`RangeVar` 等）。
- `src/backend/parser/scansup.c`：`downcase_truncate_identifier`、`downcase_identifier`、`truncate_identifier`、`scanner_isspace`。
- `src/backend/parser/kwlist.h`（及生成的关键字表）：关键字及其类别。

## 参考

- [PostgreSQL 文档：词法结构](https://www.postgresql.org/docs/current/sql-syntax-lexical.html) —— 标识符大小写折叠与长度限制的用户可见规则
- [PostgreSQL 文档：解析器阶段](https://www.postgresql.org/docs/current/parser-stage.html) —— 词法/语法解析与后续语义分析的阶段划分
- [PostgreSQL 源码：parser.c](https://github.com/postgres/postgres/blob/master/src/backend/parser/parser.c) —— raw parse tree 解析入口

## 与主核 / AI 的关系


主核同样需要把 SQL 文本转成语法树，本页的分阶段边界（语法结构 vs 语义解析）可作为设计参照，具体节点与文法不可照搬。暂无直接 AI 对应。

把解析解耦成「词法 + 语法」并刻意不做语义，是一个清晰的分层：文法不必理解目录，目录变了也不需要重新生成文法；语法错误的报告也能统一在解析层完成。对自研内核的启发：其一，解析器产出「未解析形式」的树（名字而非 OID），让语义分析成为独立一步，便于做缓存、并行与错误恢复；其二，「同一套文法 + 不同的起始符号」比维护多套解析器省得多；其三，像标识符折叠、空白判定这种看似琐碎的细节若随 locale 变化，会让「同一 SQL 在不同环境解析不同」，最好显式定义。

