---
project: kuzu
feature: cypher-parser
title: Cypher 解析：ANTLR4 语法树到语句对象
page_type: feature
schema_version: 1
refs:
  - path: src/parser/parser.cpp
    symbols: [parseQuery, KuzuCypherParser, Transformer, ParserErrorListener, ParserErrorStrategy]
  - path: src/include/parser/antlr_parser/kuzu_cypher_parser.h
    symbols: [KuzuCypherParser, notifyQueryNotConcludeWithReturn]
  - path: src/include/parser/transformer.h
    symbols: [Transformer, transform, registerTransformExtension]
---
## 一句话职责

把 Cypher 文本变成 ANTLR4 语法树，再转成可绑定的语句对象，并在此期间接管语法错误与语义校验。

## 机制是什么

Kùzu 的解析层只有 36 个文件、约 2798 行，因为语法主体由 ANTLR4 从 `.g4` 生成（`cypher_lexer.h`、`cypher_parser.h` 不在仓内源码树里，而在生成目录）。仓内保留的是三层薄薄的手写代码：`Parser` 入口、`KuzuCypherParser` 语义覆写、`Transformer` 语法树到语句对象的转换。

`Parser::parseQuery`（`src/parser/parser.cpp`）的签名是 `std::vector<std::shared_ptr<Statement>> Parser::parseQuery(std::string_view query, std::vector<extension::TransformerExtension*> transformerExtensions)`——一次可以解析多条语句，并把扩展 transformer 列表一路传给转换器。

`KuzuCypherParser` 继承生成的 `CypherParser`，但覆写了六个 `notifyXxx` 方法：`notifyQueryNotConcludeWithReturn`、`notifyNodePatternWithoutParentheses`、`notifyInvalidNotEqualOperator`、`notifyEmptyToken`、`notifyReturnNotAtEnd`、`notifyNonBinaryComparison`。**这是「语法正确但语义不对」的第二道闸门**：ANTLR 只管文法，Kùzu 在生成类的钩子点上补了 Cypher 方言规则。

`Transformer` 持有 `CypherParser::Ku_StatementsContext& root` 与 `transformerExtensions`，对外提供 `transform()`、`registerTransformExtension()` 以及一大族 `transformXxx` 方法（`transformStatement`、`transformWhere`、`transformRegularQuery`、`transformSingleQuery`、`transformCopyFrom` 等）。BIND 阶段看到的是它产出的 `Statement` 树，不再接触 ANTLR 上下文。

## 怎么实现的

`parseQuery` 的第一步不是建 lexer，而是防御空输入：先 `StringUtils::ltrim` 与 `ltrimNewlines`，然后检查 `queryStr.empty()` 就抛 `ParserException("Cannot parse empty query. This should be handled in connection.")`。代码注释直说原因——「empty query will cause antlr to hang」，所以连接层虽应拦截，这里仍重复检查一次。

接着是标准的 ANTLR 管线：`ANTLRInputStream(queryStr)` → `CypherLexer`，`lexer.removeErrorListeners()` 后挂上自造的 `ParserErrorListener` → `CommonTokenStream` 并 `tokens.fill()` → `KuzuCypherParser(&tokens)`，同样移除默认监听器、挂 `ParserErrorListener`，并 `setErrorHandler(std::make_shared<ParserErrorStrategy>())`。**移除默认监听器是为了把错误信息统一到 Kùzu 的异常格式**：`ParserErrorListener::syntaxError` 覆写里还会用 `formatUnderLineError` 生成带下划线的片段，方便用户定位出错列。

最后一行 `Transformer transformer(*kuzuCypherParser.ku_Statements(), std::move(transformerExtensions)); return transformer.transform();` 完成了从语法树到语句对象的跨越。注意 transformer 拿到的是 `ku_Statements()` 的**引用**而非拷贝，因此它必须在 parser 与 token stream 仍存活期间完成转换——这也是为什么整个流程写在同一个函数作用域内。

## 关键取舍

**源码事实：** `src/parser/parser.cpp` 里对空查询抛出的异常文案是「Cannot parse empty query. This should be handled in connection.」，注释明确写着空查询会让 ANTLR 挂住；`KuzuCypherParser` 只覆写六个 `notifyXxx` 钩子而没有重写文法；`Transformer` 构造函数直接保存 `Ku_StatementsContext&` 和扩展向量。

**架构推论：** 把生成器产物与手写语义检查分层，能让文法升级与方言规则各自演进；`notifyXxx` 是把「非上下文无关」的约束塞进 ANTLR 管线的实用折中，比在 transformer 里翻语法树更省事。

**架构推论：** 一次 `parseQuery` 返回语句向量而非单条语句，说明解析层从一开始就知道多语句脚本是常态；`transformerExtensions` 按值移动进转换器，让扩展有机会在不改生成文法的前提下注入新语句类型。

**架构推论：** `ParserErrorStrategy` 与 `ParserErrorListener` 分离，前者管恢复策略、后者管错误呈现，职责切得干净；代价是错误信息ansi化后丢失了 ANTLR 原始诊断结构。

**而有一处主核明显更强：`engine/db/` 的 SQL 解析直接嵌在查询层，`parse`/`plan` 的边界与 `EXPLAIN` 输出同源，错误码可经 SPI 一路映射到公开 `DB_E_*`；Kùzu 的 `ParserException` 是 C++ 异常文本，agent 想按类别处理语法错误只能解析字符串。** Kùzu 的增益是解析层极小、扩展注入点前置，主核的增益是错误可分类与可观测。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/parser/parser.cpp` | `parseQuery` | 解析入口与 ANTLR 管线 |
| `src/include/parser/antlr_parser/kuzu_cypher_parser.h` | `KuzuCypherParser` | 语义钩子覆写 |
| `src/include/parser/antlr_parser/parser_error_listener.h` | `ParserErrorListener` | 统一错误呈现 |
| `src/include/parser/transformer.h` | `Transformer` | 语法树转语句对象 |

## 参考

- [Kùzu 源码：parser.cpp](https://github.com/kuzudb/kuzu/blob/master/src/parser/parser.cpp)
- [ANTLR4 官方文档](https://www.antlr.org/)
- [openCypher 语法参考](https://opencypher.org/resources/)

## 与主核 / AI 的关系

对照 `engine/db/`：主核的 SQL 解析与 `EXPLAIN` 共享同一套语句结构，语法错误经内部 `E_*` 码映射成公开 `DB_E_*`；Kùzu 的 `Parser`/`Transformer`/`Binder` 三段分离更清晰，但错误只以 `ParserException` 文本呈现。主核有一处明显更强：**错误可分类**——调用方不必解析字符串就能判断是语法错误还是绑定错误；Kùzu 的 agent 若要按类别重试或改写查询，只能做文本匹配。

对 agent 工程的启示有五条。其一，**入口先做防御性校验**：空输入必须挡在昂贵解析器之前。其二，**生成器产物与手写语义钩子分层**：文法升级与方言规则互不牵连。其三，**错误呈现统一到一个监听器**：用户与调用方看到同一份信息。其四，**多语句解析返回向量**：脚本化调用是常态而不是例外。其五，**扩展注入点前置**：`transformerExtensions` 让新语句类型无需改生成文法。
