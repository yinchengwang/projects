---
project: tantivy
feature: query-parser-ast
title: QueryParser 的语法树：一句查询如何变成可组合的 Query 对象
page_type: feature
schema_version: 2
refs:
  - path: src/query/query_parser/query_parser.rs
    symbols: [QueryParser, parse_query, parse_query_to_logical_ast, compute_logical_ast_with_occur_lenient, compute_logical_ast_from_leaf_lenient, convert_to_query, default_occur, all_negative, make_non_negative, trim_ast, QueryParserError]
  - path: src/query/query_parser/logical_ast.rs
    symbols: [LogicalAst, LogicalLiteral, Clause, Leaf, Boost, simplify]
  - path: query-grammar/src/lib.rs
    symbols: [parse_query, parse_query_lenient]
  - path: query-grammar/src/user_input_ast.rs
    symbols: [UserInputAst, UserInputLeaf, UserInputBound, Occur]
  - path: query-grammar/src/query_grammar.rs
    symbols: [aggregate_binary_expressions, aggregate_infallible_expressions, binary_operand, ast]
---

# QueryParser 的语法树：一句查询如何变成可组合的 Query 对象

## 先讲个场景

搜索框里输入 `title:rust AND (systems OR programming)`，用户期待的是「标题含 rust，并且含 systems 或 programming 之一」。这句话里藏了三种结构：字段限定 `title:` 把词绑定到某一列，括号把 OR 子表达式括成一个整体，AND 把两部分压成必须同时满足。人眼一眼看懂，程序却要把这串字符拆成一棵树——根是 AND，左孩子是 `title:rust` 这个叶子，右孩子是一个 OR 节点，OR 下面再挂两个叶子。tantivy 的 `QueryParser` 做的正是这件事：先由 `query_grammar` 把字符流切成一棵「用户输入语法树」`UserInputAst`，再按 schema 把每个词解析成真正的 term，降级成 `LogicalAst`，最后递归翻译成 `BooleanQuery`、`TermQuery`、`PhraseQuery` 这些可以组合、可以编译成 Weight 的 Query 对象。

关键在于「可组合」。解析结果不是一条扁平的命中列表，而是一棵自然嵌套的查询对象树：AND 变成 `BooleanQuery` 的一个 `Must` 子句集合，OR 变成 `Should` 子句集合，括号自然对应子树边界，boost 对应包在外层的 `BoostQuery`。正因为中间层是树，查询才能继续被组合：解析器产出的 Query 可以直接塞进 `BooleanQuery` 与其他查询拼装，也可以交给 Searcher 编译成 Weight。这页讲的是这棵树从字符到对象的完整路径，以及为什么解析失败会在 scorer 构造之前就拦住——坏查询不应该拖垮正在跑的搜索线程。

<figure class="wiki-viz" data-viz="tantivy-query-parser-ast-tree" data-kind="tree-ops" data-title="查询语句被拆成逻辑 AST 的节点形状"></figure>

## 一句话职责

`QueryParser::parse_query` 把输入字符串经 `query_grammar::parse_query` 解析为 `UserInputAst`，再由 `compute_logical_ast_with_occur_lenient` 按 schema 与默认字段把每个词转成 term、生成 `LogicalAst`，最后由 `convert_to_query` 递归翻译成可组合的 Query 对象树；任一步失败都返回 `QueryParserError`，不会产出半截查询。

## 机制是什么

### 两层 AST：语法层与逻辑层

tantivy 的解析分成两层，这是理解整条链的关键。第一层是 `query-grammar` crate 产出的 `UserInputAst`，它只认识语法，不认识 schema：`Clause(Vec<(Option<Occur>, UserInputAst)>)` 表示带出现约束的子句列表，`Boost(Box<UserInputAst>, OrderedFloat<f64>)` 表示带提升因子的子树，`Leaf(Box<UserInputLeaf>)` 表示叶子。叶子又分字面量、范围、集合、存在性、正则与 All 等多种形态。这一层的字符串还是原始文本，例如 `title:rust` 里的 `rust` 只是 `phrase` 字段里的字符。

第二层是 `src/query/query_parser/logical_ast.rs` 定义的 `LogicalAst`，它认识 schema：`Leaf(Box<LogicalLiteral>)` 里的 `LogicalLiteral::Term` 已经是一个真正的 `Term`（字段名 + 编码后的字节），`Phrase` 带位置与 slop，`Range` 带 `Bound<Term>`，`Set` 带 `Vec<Term>`，还有 `All`、`Regex`、`Exists`。`Clause` 里的 `Occur` 也已确定——不再是 `Option`，每个子句都有 `Must`/`Should`/`MustNot` 三种之一。`Boost` 节点则原样保留分数。两层之间由 `compute_logical_ast_with_occur_lenient` 及其叶子处理器搭桥。

### 词法与优先级在 grammar 层定死

`query_grammar::ast` 先解析一个 `occur_leaf`，再按需要扩展成布尔表达式。`binary_operand` 只认 `AND ` 与 `OR ` 两个带尾空格的关键字；`aggregate_binary_expressions` 把一串 `leaf` 按操作符聚合：`Some(BinaryOperand::And)` 把当前 leaf 并进上一个子句组并标 `Occur::Must`，`Some(BinaryOperand::Or)` 新开一个 `Should` 子句组。源码测试把这个优先级写得很清楚：`a OR b AND c` 得到 `(?a ?(+b +c))`，`a AND b OR c` 得到 `(?(+a +b) ?c)`——**AND 优先于 OR**。括号则由括号表达式直接返回一棵子 `UserInputAst`，例如 `foo:(A OR B)` 得到 `(?"foo":A ?"foo":B)`，括号内的元数组成员各自继承前缀字段。

`-` 与 `+` 前缀是另一套表达：它们把 `Occur` 直接写进子句。`aggregate_infallible_expressions` 里有一处细节——当 `occur` 是 `MustNot` 且上下文操作符是 OR 时，会「合成一个 ShouldNot」：把 ast 包一层 `Occur::MustNot` 的单子句，再放进 `Should` 组。这样 `a OR -b` 得到 `(?a ?(-b))` 而不是把 `-b` 误当成全局排除。源码注释明确说 `x AND y OR z` 可以写成 `(+x +y) z`，这说明 `+`/`-` 与 AND/OR 是等价可互换的两种记法。

### 字段解析：最长字段名优先，缺省字段兜底

把 `UserInputAst` 降级时，第一个卡点是「这个词查哪个字段」。`compute_path_triplets_for_literal` 处理三种情况：用户写了 `field_name` 就走 `split_full_path` 拆成 `(Field, json_path)`；没写就取 `default_fields` 里的所有字段，每个都生成一份 `(field, "", phrase)` 三元组——这正是「默认字段有多个时，一个词会同时查多个字段」的来源，最终这些字段叶子会被 `Should` 串起来；若一个默认字段都没有，返回 `NoDefaultFieldDeclared`。字段拆分有歧义时（字段名本身含点），源码选择**最长字段名**的匹配；对 quickwit 还有一条把转义的 `\.` 不当分隔符的 hack。

`split_full_path` 失败时不会立刻报错，而是先尝试把 `full_path` 当成 JSON 子路径，追加到所有「已索引的 JSON 默认字段」上（`default_indexed_json_fields`）；仍找不到才返回 `FieldDoesNotExist`。这条兜底让 `identity.username:fulmicoton` 这类点分路径能命中名为 `identity` 的 JSON 字段下的 `username` 子路径。

### 从词到 Term：分词器与字段类型共同决定

确定 `(field, json_path, phrase)` 后，`compute_logical_ast_for_leaf` 按字段类型分派。`generate_literals_for_str` 对文本字段调用该字段配置的 `TextAnalyzer::token_stream`，把每个 token 变成 `Term::from_field_text(field, &token.text)` 并记录 `token.position`。切分结果决定叶子形态：只有一个 term 时产出 `LogicalLiteral::Term`；多于一个 term 时，若字段没开 positions 就返回 `FieldDoesNotHavePositionsIndexed`，否则产出带 `terms` 向量与 `slop`/`prefix` 标记的 `LogicalLiteral::Phrase`。这就是「查 `title:"the art of war"` 必须给字段开 positions」的硬性要求来源。前缀短语要求至少两个 term，否则返回 `PhrasePrefixRequiresAtLeastTwoTerms`。

数值、日期、布尔、IP、facet 这些类型走 `compute_boundary_term`：按 `FieldType` 的分支把字符串解析成 `u64`/`i64`/`f64`/`bool`/Rfc3339 日期，再编成带类型前缀的 `Term`；解析失败对应 `ExpectedInt`、`ExpectedFloat`、`ExpectedBool`、`DateFormatError` 等错误。若字段既没索引也不是支持 fast field 范围的数值类型，返回 `FieldNotIndexed`。`resolve_bound` 则把范围查询的边界转成 `Bound<Term>`：`*` 直接是 `Bound::Unbounded`，`[]` 是 `Included`，`{}` 是 `Excluded`。

### 全负查询与空子句的修补

两个容易踩坑的修补逻辑。`all_negative` 递归检查整棵树：叶子一定不是全负，`Boost` 看孩子，`Clause` 则要求所有子子句都是 `MustNot` 或递归全负。若命中，`compute_logical_ast_lenient` 一边往错误列表塞 `AllButQueryForbidden`，一边调用 `make_non_negative` 在顶层 `Clause` 末尾追加一个 `Should` 的 `LogicalLiteral::All`——这样 `-title:foo` 不会被解释成「什么都不匹配」的查询，而是「匹配除 foo 之外的全部文档」，同时把配置错误报告给调用方。`trim_ast` 则在转换为 Query 前递归删掉空 `Clause`；整棵树被删空时，`convert_to_query` 返回 `EmptyQuery`，让「无效输入」退化成「匹配零文档」而不是让搜索线程 panic。

### 翻译成 Query 对象树

`convert_to_query` 是最后一步，把 `LogicalAst` 递归翻译：`Clause` 先把每个孩子的 `Occur` 与子树分别转换，再交给 `BooleanQuery::new`；`Leaf` 交给 `convert_literal_to_query`，按字面量类型分别造 `TermQuery::new`、`PhraseQuery::new_with_offset_and_slop`、`PhrasePrefixQuery::new_with_offset`、`RangeQuery::new`、`TermSetQuery::new`、`AllQuery`、`RegexQuery::from_regex`、`ExistsQuery::new`；若字段被 `set_field_fuzzy` 标记过，则 `Term` 叶子改走 `FuzzyTermQuery::new` 或 `FuzzyTermQuery::new_prefix`；`Boost` 节点把子树转成 Query 后包进 `BoostQuery::new`。至此，解析产物已经是标准 Query 树，可以被 Searcher 像任何其他查询一样编译执行。

<figure class="wiki-viz" data-viz="tantivy-query-parser-ast-steps" data-kind="step-machine" data-title="从词法 token 到 Query 对象的构造步骤"></figure>

## 数据结构长什么样

### 三层结构的对照

| 层 | 类型 | 关键字段 | 持有的是 |
|---|---|---|---|
| 语法树 | `UserInputAst` | `Clause(Vec<(Option<Occur>, UserInputAst)>)`、`Boost`、`Leaf` | 原始字符串与出现约束 |
| 逻辑树 | `LogicalAst` | `Clause`、`Leaf(Box<LogicalLiteral>)`、`Boost` | 已解析的 `Term` 与确定的 `Occur` |
| 查询树 | `Box<dyn Query>` | `BooleanQuery`、`TermQuery`、`PhraseQuery`、`BoostQuery` 等 | 可编译成 Weight 的执行配方 |

三棵树形状同构而语义逐级具体化：语法树的 `Leaf` 里是 `phrase: String`，逻辑树的 `Leaf` 里是 `Term`/`Bound<Term>`/`Vec<(usize, Term)>`，查询树的叶节点是能产出 scorer 的 Query 对象。同构让递归翻译成为可能——每层的 `Clause` 都对应一次「收集子句 + 造布尔节点」，`Boost` 都对应一次「包一层加权」。

### `Occur` 从哪里来

`Occur` 有三种：`Must`（必须匹配、贡献分数）、`Should`（可选匹配、贡献分数）、`MustNot`（必须不匹配、不贡献分数）。它有两个来源：语法里显式的 `+`/`-` 前缀，以及 `default_occur()`——当 `conjunction_by_default` 为真（调用过 `set_conjunction_by_default`）时是 `Must`，否则是 `Should`。同一个 `AND`/`OR` 关键字在不同上下文会产生不同 `Occur`：`aggregate_infallible_expressions` 用「下一个操作符」决定默认 `Occur`，`AND` 后的词默认 `Must`，`OR` 后的词默认 `Should`。所以 `set_conjunction_by_default` 只影响没有显式操作符的裸词，不会改写 `AND`/`OR` 表达式。

### `LogicalLiteral` 的七种叶子

| 变体 | 载荷 | 对应 Query |
|---|---|---|
| `Term` | 单个 `Term` | `TermQuery`（或模糊标记下的 `FuzzyTermQuery`） |
| `Phrase` | `Vec<(usize, Term)>` + `slop` + `prefix` | `PhraseQuery` / `PhrasePrefixQuery` |
| `Range` | `lower: Bound<Term>`、`upper: Bound<Term>` | `RangeQuery` |
| `Set` | `Vec<Term>` | `TermSetQuery` |
| `All` | 无 | `AllQuery` |
| `Regex` | `Arc<Regex>` + `field` | `RegexQuery` |
| `Exists` | 字段名字符串 | `ExistsQuery` |

这张表解释了「语法扩展为什么要改 parser」：新增一种查询语法，需要在 `UserInputLeaf` 加变体、在 grammar 里加解析规则、在 `LogicalLiteral` 加对应变体、在 `convert_literal_to_query` 加翻译分支——四处都要动。正则查询还会被 `allow_regexes()` 开关拦住，默认不允许；这是一条刻意的能力闸门。

### boost 的两条来源

boost 有两条来源且会相乘：语法里的 `^factor` 生成 `UserInputAst::Boost`，降级时经 `ast.boost(factor as Score)` 变成 `LogicalAst::Boost`，翻译时包 `BoostQuery`；另一条是 `set_field_boost` 在 parser 上预设的字段级 boost，`compute_logical_ast_from_leaf_lenient` 对每个字段叶子调用 `field_boost(field)` 再 `boost`。文档明确说两者相乘——`country:France^3.0` 在字段 boost 为 2 时得到 6 倍权重。`LogicalAst::boost` 还有个细节：当 boost 与 1.0 的差小于 `Score::EPSILON` 时不生成 `Boost` 节点，避免无意义的包装。

### 语法树节点与 schema 的绑定关系

`UserInputAst` 的三个变体与 `LogicalAst` 的三个变体一一对应，这种同构不是巧合，而是为了让 `compute_logical_ast_with_occur_lenient` 能写成一次简单的深度优先遍历：每遇到一个 `Clause` 就递归处理孩子并把 `Option<Occur>` 降级成确定的 `Occur`；每遇到一个 `Boost` 就把子树递归后重新包一层；每遇到一个 `Leaf` 就调用叶子处理器，把原始 `phrase` 字符串换成真正带字段编号的 `Term`。schema 的信息只在这第三类节点上被消费——字段名是否存在、字段是否索引、用哪个 tokenizer、值该编成哪种类型，全部集中在叶子解析里。这正是分层的好处：语法树可以脱离索引单独构造与序列化，schema 相关的工作被压缩到一个递归函数的一支。理解这一点也就能回答「为什么 grammar 被拆成独立 crate」：它既能被 query parser 复用，也能被前端拿去做输入预校验，而这一切都不需要打开索引。

### 三种 Occur 对 scores 的差别

`Must` 与 `Should` 都会贡献分数，`MustNot` 不贡献分数——这个差别贯穿 `BooleanQuery::new` 之后的 Weight 构造：`MustNot` 的子句只做过滤，`Should` 的子句参与求和或取最大值。语法层的 `+`/`-` 与布尔操作符在这一点上完全等价，`aggregate_infallible_expressions` 里的复杂分支（尤其是「MustNot 遇到 OR 时合成 ShouldNot」）本质上都是在保证「排除子句不被误当成可选的正向子句」。对读者而言，最实用的结论是：`-a -b` 这类全负查询必须补一个 `All` 才能有合法的布尔语义，这就是 `make_non_negative` 存在的原因。

<figure class="wiki-viz" data-viz="tantivy-query-parser-ast-reject" data-kind="flow-chart" data-title="非法语法产生 QueryParserError 的分支"></figure>

## 怎么实现的

### 第一步：字符串进 grammar，产出语法树

`parse_query` 调用 `parse_query_to_logical_ast`，后者第一句是 `query_grammar::parse_query(query)`，失败就映射成 `QueryParserError::SyntaxError(query.to_string())`。这一步完全不接触 schema：括号不匹配、非法转义、在词首出现布尔操作符这类纯语法问题都在这里被拦下。grammar 还提供一个 `parse_query_lenient` 版本，它返回 `(UserInputAst, Vec<LenientError>)`，把局部错误记录成带位置的诊断信息，而不是整体失败——这是给「尽力而为」的搜索框用的。

### 第二步：递归降级，补齐 `Occur`

`compute_logical_ast_with_occur_lenient` 对语法树做深度优先遍历。`UserInputAst::Clause` 分支先取 `default_occur()`，逐个子节点递归转换，再用 `occur_opt.unwrap_or(default_occur)` 给没有显式约束的子节点补上默认 `Occur`，组装成 `LogicalAst::Clause`；`Boost` 分支递归后调 `ast.boost()`；`Leaf` 分支调 `compute_logical_ast_from_leaf_lenient`，不可恢复的错误把该叶子替换成空 `Clause`，后续由 `trim_ast` 清掉。错误在这里不是立即抛出，而是收集进 `Vec<QueryParserError>`——这是「lenient」的含义：一棵 AST 可以同时携带结果和诊断。

### 第三步：叶子解析，字段与目标确定

`compute_logical_ast_from_leaf_lenient` 根据 `UserInputLeaf` 的变体分别处理。`Literal` 走 `compute_path_triplets_for_literal` 拿到 `(Field, json_path, phrase)` 列表，每个三元组再走 `compute_logical_ast_for_leaf`；若其中部分字段失败但至少一个成功，错误被清空——源码注释解释这是「默认字段里既有 text 也有非 text 字段」的正常情况。多个成功字段会产出多个叶子，用 `Should` 串成一个 `Clause`；范围、集合、存在性、正则叶子有各自的解析分支。

### 第四步：文本叶子交给分词器

`generate_literals_for_str` 是文本字段的核心：从 `TokenizerManager` 取到该字段配置的 `TextAnalyzer`，开 `token_stream(phrase)`，逐个 token 记录 `(token.position, Term::from_field_text(field, &token.text))`。一个 term 退化为 `Term`；多个 term 要求字段有 positions，否则抛 `FieldDoesNotHavePositionsIndexed`；有 positions 则产出 `Phrase { terms, slop, prefix }`。JSON 字段走 `generate_literals_for_json_object`，额外尝试把 phrase 直接转成 fast value（例如数字），并把 `Term::from_field_json_path` 的路径编码进每个 term。

### 第五步：全负查询修补与简化

`compute_logical_ast_lenient` 在子树构造完成后检查 `all_negative`。命中时追加 `AllButQueryForbidden` 错误，并调用 `make_non_negative` 给顶层 `Clause` 加一个 `Should` 的 `All` 叶子。随后 `parse_query_to_logical_ast` 在严格模式下调用 `ast.simplify()`：`LogicalAst::simplify` 递归简化每个孩子，若一个 `Clause` 的所有子子句 `Occur` 都相同且与父 `Occur` 一致（只处理 `Should` 与 `Must`），就把这些孙子句「提升」到父层，减少无意义的嵌套。`LogicalAst::boost` 的小 epsilon 优化也在这里生效。

### 第六步：翻译成 Query 对象

`convert_to_query` 对 `trim_ast` 之后的树递归翻译。严格模式 `parse_query` 只要 `err` 非空就返回第一个错误，**不会**把带错查询交给调用方；lenient 模式则把错误列表一并返回，让调用方知道哪些子句被替换成了空查询。`Clause` 分支用 `BooleanQuery::new(occur_subqueries)` 收口——这是「可组合」的落点：每个子句已经是 `Box<dyn Query>`，布尔查询只是把它们按 `Occur` 分组。`Leaf` 分支按 `LogicalLiteral` 变体分派到具体 Query 构造器；`Boost` 分支包 `BoostQuery`；`None` 返回 `EmptyQuery`。

### 第七步：解析失败早于 scorer

整条链里没有任何一步会创建 Weight 或 scorer：`parse_query` 的返回值是 `Result<Box<dyn Query>, QueryParserError>`，错误在构造 Query 树之前就返回。只有调用方拿到 Query 后交给 `Searcher::search`，才会进入 `Query::weight` → `Weight::scorer` 的执行阶段。这意味着一条语法错误的查询永远走不到段内扫描，不会在搜索线程跑到一半才失败——这正是「坏查询不拖垮搜索线程」的实现依据。`query-grammar` 的 lenient 变体即使产出查询，也只是把坏叶子换成空查询（匹配零文档），同样不会在 scorer 里抛异常。

### 第八步：默认字段展开成 Should 子树

当输入没有字段名时，`compute_path_triplets_for_literal` 为每个默认字段生成一份三元组，`compute_logical_ast_from_leaf_lenient` 为每个三元组造一个叶子，最后包成 `LogicalAst::Clause(asts.into_iter().map(|ast| (Occur::Should, ast)).collect())`。文档举例：默认字段是 `body` 与 `title`、且开启 conjunction 时，`Barack Obama` 被解释为 `(body:Barack OR title:Barack) AND (body:Obama OR title:Obama)`。这里有一个容易误解的边界——`body:Barack Obama` **不会**让 Obama 也绑定到 body：字段前缀只作用于紧跟的那个词，Obama 仍走默认字段集合。

## 一次操作里数据怎么变

以默认字段为 `title`（`TEXT`，带 positions）、查 `title:rust AND (systems OR programming)` 为例。

| 步 | 动作 | 数据形态 |
|---|---|---|
| 1 | `query_grammar::parse_query` | `UserInputAst::Clause([(None, Leaf("title:rust")), (None, Clause([Leaf("systems"), Leaf("programming")]))])`，内层子句带 `Occur::Should` |
| 2 | `compute_logical_ast_with_occur_lenient` | 逐节点递归，外层 `AND` 的两个孩子分别标 `Must` |
| 3 | `compute_path_triplets_for_literal` | `title:rust` → `(title_field, "", "rust")`；两个裸词 → 默认字段 `title` 的三元组 |
| 4 | `generate_literals_for_str` | 每个 phrase 经分词得到一个 `Term`，产出三个 `LogicalLiteral::Term` |
| 5 | `ast.simplify()` / `trim_ast` | 同 `Occur` 的嵌套被拉平，空子句被删；没有全部负的情况无需补 All |
| 6 | `convert_to_query` | 三个叶子 → `TermQuery`；内层 OR → `BooleanQuery(Should)`；外层 AND → `BooleanQuery(Must)`；产出 `Box<dyn Query>` |
| 7 | `Searcher.search` | Query 树编译成 Weight，按段扇出执行——解析阶段已经结束 |

对比「同一句话在有无默认字段时」的差异：若 `QueryParser::new` 传入空 `default_fields`，裸词 `systems` 在 `compute_path_triplets_for_literal` 里直接返回 `NoDefaultFieldDeclared`，严格模式 `parse_query` 立刻报错；带默认字段时则展开成 Should 子树。字段默认值就是在这一步、而不是在分词阶段生效——分词器只负责把 phrase 切成 token，词归哪个字段由 parser 决定。

再看一条错误输入的路径：`foo:(a AND` 括号未闭合，`query_grammar::parse_query` 返回 `Err`，`parse_query_to_logical_ast` 映射成 `SyntaxError("foo:(a AND")`，`parse_query` 直接把错误抛给调用方，整个过程中没有创建任何 Query 对象，更没有碰 scorer。另一类错误如 `-title:foo` 语法合法，但 `all_negative` 判定后同时产出「修补后的查询」与 `AllButQueryForbidden` 错误；调用 lenient 接口可以拿到二者，严格接口则只看到错误。

### 默认字段展开的内存形态

一个词查 N 个默认字段时，内存里会短暂存在 N 份 `LogicalAst::Leaf`，每份持有同一个 term 字节的不同 `Field` 编号；`convert_to_query` 之后它们变成 N 个 `TermQuery` 装进一个 `BooleanQuery` 的 `Should` 组。源码测试 `test_parse_query_to_logical_ast_helper_with_default_fields` 用 `["title", "text"]` 验证了不同字段的降级形态。理解这一点对性能判断有用：默认字段越多，查询树越大、TermQuery 越多，段内要读的倒排也越多——语义上的「一个词」在物理上是一次多字段并集。

### 默认 Occur 如何改变语义

开启 conjunction 之后，裸词之间从 `Should` 变成 `Must`，这在逻辑树上体现为同一层 `Clause` 里 `Occur` 的不同。它不改变树的形状，只改变 `BooleanQuery::new` 收到的约束集合：前者只要任一子句命中即可，后者要求全部命中。因为变化发生在 `default_occur()` 这一处，其它解析逻辑无须感知这个开关——把「语义配置」收敛到单点注入，是这段代码值得借鉴的设计。

## 关键取舍

**严格 vs lenient。** `parse_query` 在任一环节出错就返回第一个 `QueryParserError`，保证拿到的 Query 树完全正确；`parse_query_lenient` 与 `build_query_from_user_input_ast_lenient` 把坏叶子换成空查询、继续产出可执行的查询并附上诊断列表，适合面向终端用户的搜索框。两者共用同一套降级逻辑，只是错误处理方式不同。

**语法层与逻辑层分离。** grammar crate 不依赖 schema，可以做纯语法测试（源码里 `a OR b AND c` 这类断言都在 grammar 层）；QueryParser 负责把语法树绑定到具体索引。代价是新增语法要改四处，但换来的是 grammar 可以单独序列化 `UserInputAst`——它带 `Serialize` 派生，便于前端把查询树传给后端再解析。

**错误收集而非立即抛出。** 降级过程中错误被攒进 `Vec`，允许「部分字段成功」的查询继续存在；严格模式在最后统一取第一个错误。这让多默认字段场景更健壮，代价是错误顺序依赖遍历顺序，诊断信息不如逐个立即抛出直观。

**全负查询修补而非拒绝。** 选择「补一个 All 子句 + 报错」而不是「直接返回 Err」，是为了让 lenient 调用方仍然得到有意义的查询；严格调用方仍会看到 `AllButQueryForbidden`。这是一个同时照顾两类用户的折中。

**AND 优先于 OR。** 这是查询语言层面的决定，写在 grammar 的聚合逻辑里而非 AST 简化里；因此 grammar 层的 AST 与最终 LogicalAst 在优先级上一致，不需要二次修正。对习惯「从左到右」求值的前端用户来说，这条优先级需要文档说明。

## 边界与常见误解

**误解一：以为字段前缀会作用于后面所有词。** 源码明确说 `fieldname:` 只作用于紧跟的词；`body:Barack Obama` 里的 Obama 仍走默认字段集合。

**误解二：以为 `set_conjunction_by_default` 会改写 `AND`/`OR` 表达式。** 它只改 `default_occur()`，即没有显式操作符的裸词；显式 `AND`/`OR` 的 `Occur` 由 grammar 决定。

**误解三：以为短语查询只要有 positions 就行。** 还要求分词后至少两个 term；一个 term 的短语会退化成 `Term`，前缀短语则报 `PhrasePrefixRequiresAtLeastTwoTerms`。

**误解四：以为 `-title:foo` 会被直接拒绝。** 严格模式返回 `AllButQueryForbidden`，lenient 模式会把它改写成「All 减去 foo」的查询并附上同样的错误。

**误解五：以为正则查询默认可用。** `regexes_allowed` 默认为 false，`UserInputLeaf::Regex` 分支会返回 `UnsupportedQuery("Regex queries are not allowed.")`，必须显式调用 `allow_regexes()`；而且正则只支持文本字段、不支持 JSON 路径。

**误解六：以为解析错误会在搜索时抛出。** 解析与执行完全分离，错误在 `QueryParser` 层返回；`Searcher.search` 拿到的永远是构造完成的 Query 树。

**误解七：以为 boost 只有语法里的 `^`。** `set_field_boost` 提供的字段级 boost 会与语法 boost 相乘，两者都体现在 `LogicalAst::Boost` 上。

**误解八：以为错误只在严格模式里有意义。** lenient 模式同样返回错误列表，只是把不可执行的叶子换成空查询；它适合交互式搜索框，但调用方应当展示诊断，否则用户会以为查询成功却看不到结果。

**误解九：以为 `trim_ast` 会删掉所有空结构。** 它只删空 `Clause`（叶子不会是空的），递归发生在子树上；若整棵树被删空，`convert_to_query` 才返回 `EmptyQuery`，让「输入全无效」变成「匹配零文档」的稳定语义。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `query-grammar/src/lib.rs` | `parse_query`、`parse_query_lenient` | 纯语法解析入口与 lenient 变体 |
| `query-grammar/src/user_input_ast.rs` | `UserInputAst`、`UserInputLeaf`、`UserInputBound`、`Occur` | 语法树三种节点与叶子/边界形态 |
| `query-grammar/src/query_grammar.rs` | `aggregate_binary_expressions`、`binary_operand`、`ast` | AND/OR 优先级与出现约束聚合 |
| `src/query/query_parser/query_parser.rs` | `QueryParser`、`parse_query`、`compute_logical_ast_with_occur_lenient` | 语法树到逻辑树的绑定与错误收集 |
| `src/query/query_parser/query_parser.rs` | `compute_logical_ast_from_leaf_lenient`、`generate_literals_for_str`、`compute_boundary_term` | 叶子按字段类型解析成 term |
| `src/query/query_parser/query_parser.rs` | `convert_to_query`、`all_negative`、`make_non_negative`、`trim_ast` | 逻辑树到 Query 树、修补与空树退化 |
| `src/query/query_parser/logical_ast.rs` | `LogicalAst`、`LogicalLiteral`、`simplify` | 逻辑节点定义、七种叶子与树简化 |

## 参考

- [tantivy 源码：query_parser.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/query/query_parser/query_parser.rs)：语法树到逻辑树再到 Query 的完整降级链。
- [tantivy 源码：logical_ast.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/query/query_parser/logical_ast.rs)：`LogicalAst` 与 `LogicalLiteral` 的节点定义。
- [tantivy 源码：query-grammar](https://github.com/quickwit-oss/tantivy/tree/main/query-grammar)：独立于 schema 的语法解析器与 AST 类型。
- [tantivy 官方文档：Query Parser](https://docs.rs/tantivy/latest/tantivy/query/struct.QueryParser.html)：查询语法与默认字段的公开说明。

## 与主核 / AI 的关系

主核 `engine/db/` 的 SQL 解析同样经历「词法 → 语法树 → 语义绑定 → 执行计划」的分层，tantivy 的 `UserInputAst → LogicalAst → Box<dyn Query>` 是同一套路在全文检索上的缩影。

1. **语法层不依赖存储层。** grammar crate 不知道 schema，正如 SQL parser 不知道表的物理布局；语义绑定（字段存在、是否索引、用哪个 tokenizer）集中在 QueryParser，这一分层让前端可以预校验语法、后端负责与索引匹配的语义校验。
2. **中间表示是可组合的树。** `LogicalAst` 与 Query 树都保持嵌套结构，而不是提前物化成候选集；这让查询可以继续被布尔组合、被 boost 包装，也从设计上排除了「边解析边扫倒排」这种把错误拖到执行期的做法。
3. **错误分层比「一律报错」更有用。** 严格模式保正确性、lenient 模式保可用性，两者共享降级逻辑；给 agent 设计查询接口时，返回「查询 + 诊断列表」往往比只返回错误更适合交互式场景。
4. **默认值在绑定期生效。** 默认字段、默认 Occur、字段 boost 都在降级时注入叶子，而不是在分词或执行时补救；把配置决定收敛到一个阶段，行为才可预测。
5. **能力闸门要显式。** 正则默认关闭、短语要求 positions、模糊要逐字段开启——这些开关写在 parser 层而不是执行层，让「这个索引支持哪些查询」在构造期就能回答，避免运行到一半才发现能力缺失。
