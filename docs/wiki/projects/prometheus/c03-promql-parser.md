---
project: prometheus
feature: promql-parser
title: PromQL 解析器
page_type: feature
schema_version: 1
refs:
  - path: ./promql/parser/parse.go
    symbols: [ParseExpr, Parser]
---
## 一句话职责

`Parser` 是 PromQL 的「文本 → AST」门面，`ParseExpr` 是它最核心的方法：`promql/parser/parse.go` 的接口注释原话是「ParseExpr parses the input into an expression AST. On error, the returned Expr may still be non-nil and hold the partially-built AST, so that tooling (such as a language server) can inspect or print what was parsed. A partial AST is well-formed for inspection and printing but must not be evaluated.」这句话定义了整个模块的边界——解析器负责语法、类型检查与位置信息，明确不负责执行、不负责存储；即使出错也尽量给出可供工具检查的半 AST，但严禁把半 AST 交给求值器。`parse.go`（1301 行）同时暴露 `ParseMetric`、`ParseMetricSelector`、`ParseSeriesDesc` 等入口，分别服务不同的调用场景。

## 机制是什么

外部稳定对象是接口 `Parser`，具体实现是私有的 `promQLParser{options Options}`。`NewParser(opts)` 的注释解释「Copy the functions so that later changes to the caller's map cannot affect, or race with, parsing」，因此内部用 `maps.Clone(opts.Functions)` 拷一份函数表。`Options` 包含 `EnableUnquotedUTF8Names`（注释：printer 是否输出非引号 Unicode 字母与点，parse 本身无论如何都接受）、`EnableExperimentalFunctions`、`EnableBinopFillModifiers`、`Functions map[string]*Function`；`functions()` 的注释写明若为 nil 用包级默认 `Functions`，非 nil 则整体替换，想扩展必须从 `Functions` 克隆起步，空 map 表示不接受任何函数。

`ParseExpr(input)` 的实现极薄：`p := newParser(input, pql.options)`、`defer p.Close()`、`return p.parseExpr()`。真正干活的是池化的低级 `parser`：`parserPool = sync.Pool{New: func() any { return &parser{} }}`。`newParser` 从池里取对象后逐字段重置——`functions = opts.functions()`、`injecting = false`、`parseErrors = nil`、`generatedParserResult = nil`、`lastClosing = 0`，并把 lexer 重建为 `Lexer{input: input, state: lexStatements}`，注释明确「Clear lexer struct before reusing」。解析器 struct 里还保存 `inject ItemType` / `injecting bool`（多起始符号注入）、`yyParser yyParserImpl`（yacc 生成）、`generatedParserResult any`、`parseErrors ParseErrors`、`lastClosing posrange.Pos`，以及 `lastHistogramCounterResetHintSet`（最近构造的直方图是否显式写了 `counter_reset_hint`）。

错误模型是可累积的 `ParseErrors []ParseErr`：`ParseErr` 带 `PositionRange`、`Err`、`Query` 与仅供单测用的 `LineOffset`。`ParseErrors.Error()` 的注释说明「Since producing multiple error messages might look weird when combined with error wrapping, only the first error produced by the parser is included in the error string」，想拿全部错误要类型断言到 `ParseErrors`。`addParseErrf` / `addParseErr` 把每条错误连同位置与原始查询串存入切片，`unexpected(context, expected)` 会拼出 `unexpected <item> in <context>, expected <...>`，且若当前 item 已是 `ERROR` 就跳过，避免重复报告 lexer 错误。顶层 `recover` 会把 `runtime.Error` 打到 stderr 并转成 `ErrUnexpected`（`unexpected error`），普通 panic 则直接取其 error。

## 怎么实现的

语法骨架来自 `generated_parser.y`（goyacc 生成 `generated_parser.y.go`）。`parse.go` 的 `parseGenerated(startSymbol)` 先 `p.InjectItem(startSymbol)` 再 `p.yyParser.Parse(p)`，最后返回 `p.generatedParserResult`。`InjectItem` 的注释点出这是「multiple start symbols」技巧（附 Bison 手册链接）：只允许注入 `startSymbolsStart` 与 `startSymbolsEnd` 之间的符号（`START_EXPRESSION`、`START_METRIC`、`START_METRIC_SELECTOR`、`START_SERIES_DESCRIPTION`），重复注入会 panic `cannot inject multiple Items into the token stream`。`Lex(lval)` 作为 yyLexer 接口实现，先处理注入的 item，然后跳过 `COMMENT`；遇到 `ERROR` 会用 `[lex.start, len(input))` 构造位置并 `addParseErr`，然后返回 0 告诉 yacc 输入结束；遇到 `RIGHT_BRACE / RIGHT_PAREN / RIGHT_BRACKET / DURATION / NUMBER` 就更新 `lastClosing`，供 AST 节点求 `PositionRange` 时使用。有意思的是 `Error(string)` 被写成 no-op，注释说「It is a no-op since the parsers error routines are triggered by mechanisms that allow more fine-grained control.」

`parser.parseExpr()` 在语法解析后只在「没有语法错误时」才调 `p.checkAST(expr)`（注释：`Only typecheck when there are no syntax errors.`）。`checkAST` 是一个按 AST 节点分派的递归类型检查器：`AggregateExpr` 要求 `Op.IsAggregator()`，`TOPK/BOTTOMK/QUANTILE/LIMITK/LIMIT_RATIO` 的 param 必须是 `ValueTypeScalar`，`COUNT_VALUES` 要求是 `ValueTypeString`；`BinaryExpr` 检查 `bool` 只能用于比较运算符、标量间比较必须带 BOOL、集合运算符强制 `CardManyToMany`、`ON` 与 `GROUP` 不能含同一标签，并在非向量操作数时把 `VectorMatching` 置 nil；`Call` 按 `Func.ArgTypes` 与 `Variadic` 校验参数个数与类型，还特别检查 `info()` 的第二个参数必须是不带 metric name 的 label selector，且至少含一个 matcher（注释：省略 data label selector 会带入所有 data labels，所以不能接受等价的空 `{}`）；`VectorSelector` 要求至少一个非空 matcher，注释说这是为了防止拼写错误导致「implicit selection of all metrics」，`info()` 场景则通过 `BypassEmptyMatcherCheck` 放行。

构造辅助函数把 yacc 语义动作与 AST 绑定：`assembleVectorSelector` 在 metric name 写在花括号外时补一个 `labels.MatchEqual` matcher（注释：写在里面就无需处理）；`newAggregateExpr` 用 `p.lastClosing` 或 `p.lex.findPrevRightParen` 修正位置，并校验参数数量，实验性聚合器未开启时要求 `--enable-feature=promql-experimental-functions`；`newBinaryExpression` 在 `EnableBinopFillModifiers` 关闭时拒绝带 fill modifier 的二元表达式；`newLabelMatcher` 把 `EQL/NEQ/EQL_REGEX/NEQ_REGEX` 映射到 `labels.MatchEqual` 等类型，非法 operator 直接 panic（注释：这不该发生，生成的 parser 应先捕获）。

`offset` / `@` / `anchored` / `smoothed` 这些修饰器都在 parse.go 里单独处理。`addOffset` 只允许修饰 `VectorSelector`、`MatrixSelector`（其内必须是 vector selector）、`SubqueryExpr`，否则报 `offset modifier must be preceded by an instant vector selector or range vector selector or a subquery`；重复设置报 `offset may not be set multiple times`，注释说明 `parseDuration` 已保证不会出现零 offset。`setAnchored` 与 `setSmoothed` 互斥，子查询上直接报 `anchored modifier is not supported for subqueries`。`setTimestamp` 先拒绝 `±Inf` / `NaN` / 超 int64 边界的 `@` 时间戳（`timestamp out of bounds for @ modifier: %f`），再通过 `getAtModifierVars` 定位 selector 上的 `Timestamp` 与 `StartOrEnd` 字段，重复设置报 `@ <timestamp> may not be set multiple times`。直方图字面量的解析同样在 parse.go：`buildHistogramFromMap` 逐字段读 `schema` / `sum` / `count` / `z_bucket` / `z_bucket_w` / `custom_values` / `counter_reset_hint`，`buildHistogramBucketsAndSpans` 把 `buckets` + `offset` 压成一个 `histogram.Span{Offset, Length}`，`histogramsSeries` 用 `a.Add(b)` / `a.Sub(b)` 生成测试序列并拒绝从高 schema 合并到低 schema。

## 关键取舍

**源码事实：** `promql/parser/parse.go`（1301 行）`Parser.ParseExpr` 注释「On error, the returned Expr may still be non-nil and hold the partially-built AST ... A partial AST is well-formed for inspection and printing but must not be evaluated.」

**源码事实：** `NewParser` 注释「Copy the functions so that later changes to the caller's map cannot affect, or race with, parsing.」`newParser` 注释「Clear lexer struct before reusing.」`ParseErrors.Error` 注释「only the first error produced by the parser is included in the error string.」`parseExpr` 注释「Only typecheck when there are no syntax errors.」`Lex` 里「Skip comments.」`Error(string)` 是 no-op，注释说明「parsers error routines are triggered by mechanisms that allow more fine-grained control.」`InjectItem` 注释引用 Bison multiple start symbols，并会在重复注入时 panic「cannot inject multiple Items into the token stream.」`VectorSelector` 检查注释「A Vector selector must contain at least one non-empty matcher to prevent implicit selection of all metrics (e.g. by a typo).」

**架构推论：** 其一，池化低级 parser 把高频解析的分配压到近零，代价是每个入口都必须完整重置状态。其二，「出错仍返半 AST」让语言服务器与 CLI 工具能继续工作，但用「must not be evaluated」划出安全边界。其三，语法错误优先于类型错误，避免 cascading error 淹没首因。其四，四个 start symbol 注入让同一份 yacc 文法服务表达式、指标名、selector、序列描述四种输入。其五，`info()` 的特殊类型检查表明解析器在语法层就开始体现业务语义。

而有一处主核明显更强：**主核 `engine/db/` 的 SQL 解析器与 catalog 深度耦合，类型检查直接读取表/列/索引元数据，并能在 `pg_stat_statements` 中追踪规范化语句与计划；Prometheus 的 `checkAST` 只看 PromQL 自己的四种 ValueType（scalar/vector/matrix/string），没有 catalog 依赖，错误位置靠 `PositionRange` + 原始查询串手工拼装**——这让解析器可独立复用，但也意味着「这个指标名是否存在」只能留给执行期的存储层发现。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `promql/parser/parse.go` | `Parser` | 对外解析门面接口（1301 行） |
| `promql/parser/parse.go` | `ParseExpr` | 文本到表达式 AST 的入口 |
| `promql/parser/parse.go` | `parserPool` / `newParser` | 池化与状态重置 |
| `promql/parser/parse.go` | `parseGenerated` / `InjectItem` | yacc 多起始符号注入 |
| `promql/parser/parse.go` | `Lex` / `checkAST` | token 供给与递归类型检查 |
| `promql/parser/parse.go` | `ParseErrors` / `ParseErr` | 可累积、带位置的错误模型 |
| `promql/parser/parse.go` | `buildHistogramFromMap` | 直方图字面量构造 |

## 参考

- [Prometheus 源码：promql/parser/parse.go](https://github.com/prometheus/prometheus/blob/main/promql/parser/parse.go)
- [Prometheus 文档：PromQL 操作符](https://prometheus.io/docs/prometheus/latest/querying/operators/)
- [goyacc 文档](https://pkg.go.dev/golang.org/x/tools/cmd/goyacc)
- [Prometheus 文档：查询函数](https://prometheus.io/docs/prometheus/latest/querying/functions/)

## 与主核 / AI 的关系

Prometheus 的 `Parser` 对应主核 `engine/db/` 的 **SQL parser + analyzer 前端**：`ParseExpr` ≈ 解析成 AST 的入口；`checkAST` ≈ 主核 query 层的类型推导与语义校验；`ParserOptions` 的函数表可控 ≈ 主核的 `pg_settings` 中启停语法特性（如 `EnableExperimentalFunctions` 对应 `pg_stat_statements` 之外的 feature gate）；`ParseErr.PositionRange` + 原始查询串 ≈ 主核报错时打印的 `LINE 1: ... ^` 定位；`parserPool` 复用实例 ≈ 主核用 memory context 管理解析期内存。**具体对照**：`Options.Functions` 空 map 拒绝所有函数 ≈ 主核按权限/扩展裁剪可用函数；`ParseErrors` 只把首条错误放进 `Error()` ≈ 主核语法错误 fail-fast 同时保留内部列表；`BypassEmptyMatcherCheck` ≈ 主核对特定系统查询放宽约束。**主核更强的一处是 catalog 驱动的语义分析**：主核能校验表/列/类型/权限，PromQL 的 `checkAST` 只校验四种 ValueType，指标是否存在要留到执行期。

对 agent 工程有五条启示。其一，**解析失败时保留半结构化结果**：agent 的 DSL 出错可给工具链继续检查。其二，**池化有状态解析器要集中重置**：复用对象容易漏字段。其三，**语法错优先于语义错**：避免级联错误淹没根因。其四，**用选项控制语言特性而非硬编码开关**：agent 的工具语法可按租户裁剪。其五，**错误必须带位置与原文**：agent 调试自然语言到查询的转换时，定位信息比错误类别更重要。
