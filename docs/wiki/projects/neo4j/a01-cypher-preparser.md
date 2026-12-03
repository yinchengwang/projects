---
project: neo4j
feature: cypher-preparser
title: Cypher 预解析与 Unicode 转义替换
page_type: feature
schema_version: 1
refs:
  - path: community/cypher/front-end/parser/preparser/src/main/java/org/neo4j/cypher/internal/preparser/PreparserCypherLexer.java
    symbols: [PreparserCypherLexer, CypherPreparserLexer, fromString, offsetTable, UnicodeEscapeReplacementReader]
---
## 一句话职责

在 ANTLR 正式语法解析之前先扫一遍查询文本，把 `\uXXXX` 转义还原成真实字符，并维护一张「输入字符位置 → 解码后位置」的偏移表，让最终报错能指回用户原始输入。

## 机制是什么

Neo4j 的 Cypher 解析不是一步到位的。源码里 `PreparserCypherLexer` 的类声明写得很直接：`public final class PreparserCypherLexer extends CypherPreparserLexer implements CypherQueryAccess`。它继承了 ANTLR 生成的词法器，又实现 `CypherQueryAccess` 接口——这个接口要求暴露 `inputQuery()` 和 `offsetTable()` 两个方法。也就是说，**预解析阶段产出的不只是一个 token 流，还捆绑了原始查询字符串与偏移映射**。

为什么要单独做这一步？文件里 `fromString` 方法的注释写得很清楚：`Pre-parser step that replace unicode escape sequences`。Cypher 允许用户在标识符、字符串里写 Unicode 转义，但 ANTLR 的词法器按 codepoint 计数，而用户看到的原始字符串按 char（UTF-16 单元）计数。一个代理对（surrogate pair）在两者眼里长度不同，转义序列替换后长度更会变化。如果不做映射，解析器报出的行列号就会指向错误的位置。**偏移表是「解码后世界」回到「用户输入世界」的桥**。

`fromString` 有两个重载：公开版本 `fromString(final String cypher, boolean fullTokens)` 使用 `UnicodeEscapeReplacementReader.DEFAULT_BUFFER_SIZE`，带 `@VisibleForTesting` 的版本 `fromString(final String cypher, int bufferSize, boolean fullTokens)` 允许注入缓冲区大小。注释解释了 `fullTokens` 的语义：`if false the lexer produces optimised ThinCypherTokens, if true full tokens are produced, that are needed for some error handling`——**这是一条按错误处理需求切换 token 表示粗细的分支**：正常路径用轻量 token 省内存，需要详尽报错时切换到完整 token。

`CypherQueryAccess` 的引入让下游能同时拿到三种视图：token 流（ANTLR 消费）、原始查询（错误信息展示）、偏移表（位置换算）。这三者必须一起传递，否则「报错位置」这个看似简单的需求就会碎成多处不一致实现。

## 怎么实现的

`fromString` 的实现只有四步，但每一步都对应一个设计决策。第一步 `final var read = UnicodeEscapeReplacementReader.read(cypher, bufferSize)`——这个 reader 一边读一边替换 Unicode 转义，同时累积原始偏移与解码后偏移的对应关系。第二步 `final var lexer = new PreparserCypherLexer(read.charStream(), cypher, read.offsetTable())`——把 reader 产出的字符流交给词法器，同时把原始字符串与偏移表存进实例字段。第三步 `lexer.setTokenFactory(CypherToken.factory(fullTokens))`——按 `fullTokens` 选择 token 工厂。第四步返回构造好的词法器。

构造函数是私有的：`private PreparserCypherLexer(CharStream input, String inputQuery, int[] offsetTable)`。**这是刻意的——调用方只能走 `fromString`，无法传一个「偏移表与字符流不匹配」的组合进来**。字段 `inputQuery` 旁边还有一行注释 `Note, not always identical to what the parser sees`，提醒维护者这两者可能不同，不能假设相等。

`notifyListeners(LexerNoViableAltException e)` 覆盖了 ANTLR 的默认错误处理。它先用 `_input.getText(Interval.of(_tokenStartCharIndex, _input.index()))` 取出无法匹配的那段文本，构造消息 `Unexpected query part: '...'`，然后创建一个 dummy token：`getTokenFactory().create(_tokenFactorySourcePair, EOF, text, _channel, _tokenStartCharIndex, _input.index(), _tokenStartLine, _tokenStartCharPositionInLine)`，最后调用 `listener.syntaxError(...)`。**dummy token 用 EOF 类型但携带真实位置**，这样错误监听器不需要认识预解析阶段的内部 token 类型就能报告。

`inputQuery()` 与 `offsetTable()` 两个 getter 直接返回字段，没有拷贝。`offsetTable` 是 `int[]`，按 codepoint 索引映射到原始 char 索引。下游的 `Cypher25Parser` / `Cypher5Parser` 拿到这张表后，把 ANTLR 报出的偏移换算回用户输入。

## 关键取舍

**源码事实：** 类声明为 `extends CypherPreparserLexer implements CypherQueryAccess`，字段 `inputQuery` 带注释 `Note, not always identical to what the parser sees`，另有 `private final int[] offsetTable`。`fromString` 两个重载分别使用 `UnicodeEscapeReplacementReader.DEFAULT_BUFFER_SIZE` 与可注入 `bufferSize`，并按 `fullTokens` 调用 `CypherToken.factory(fullTokens)`。`notifyListeners` 构造 dummy token 时用 `EOF` 类型并附带真实的行、列、char 索引。

**架构推论：** 「预解析独立成一层」让 Unicode 转义处理与语法规则解耦——**词法预处理是正交关注点，不该混进 ANTLR 语法文件**。

**架构推论：** 「偏移表与 token 流一起传递」保证报错位置的准确性——**错误定位 requires 原始输入的身份信息，不能只靠解析后的结构**。

**架构推论：** 「fullTokens 按需求切换」是一条典型的可观测性分级——**正常路径省资源，异常路径保信息**。

**架构推论：** 「私有构造 + 静态工厂」把不一致状态挡在门外——**相关字段必须成组产生**。

**而有一处主核明显更强：** Neo4j 的偏移表是字符串级别的「位置换算」，而主核 `engine/db/` 的 `query/parser.c` 与 `catalog/catalog.c` 之间传递的是带类型的 token 结构，错误位置直接编码在 token 里，不需要事后换算。对 agent 工程而言，**「位置信息在词法阶段就固化进 token」比「事后用表换算」更少出错空间**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `community/cypher/front-end/parser/preparser/.../PreparserCypherLexer.java` | `PreparserCypherLexer` | 继承 ANTLR 词法器的预解析入口 |
| 同上 | `fromString` | 静态工厂，构造词法器并绑定偏移表 |
| 同上 | `offsetTable` | 解码后位置到原始 char 位置的映射 |
| 同上 | `notifyListeners` | 覆盖默认错误处理，生成 dummy token |
| 同上 | `UnicodeEscapeReplacementReader` | 边读边替换 Unicode 转义 |

## 参考

- [Neo4j Cypher 手册：Unicode 字符](https://neo4j.com/docs/cypher-manual/current/syntax/unicode/)
- [ANTLR4 Lexer 官方文档](https://www.antlr.org/api/Java/org/antlr/v4/runtime/Lexer.html)
- [Neo4j 源码仓库](https://github.com/neo4j/neo4j)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 `query/parser.c`，Neo4j 的预解析层有四点值得 agent 工程借鉴，也有一处主核更强。

**「预处理正交化」对应主核的分层纪律。** 主核把词法、语法、语义分在 `query/lexer.c`、`query/parser.c`、`query/analyze.c` 三层，每层只做一件事；Neo4j 把 Unicode 替换从 ANTLR 语法里剥离出来，同样是「正交关注点独立成层」。**agent 在解析 LLM 输出的工具调用时，也应把转义/规范化与语法解析解耦。**

**「位置身份随数据流传递」对应主核的错误码设计。** 主核内部错误码 `E_*` 与公开 `DB_E_*` 分离，同时携带位置信息；Neo4j 的 `CypherQueryAccess` 把原始字符串、token 流、偏移表捆在一起。**agent 的多步工具链要把「原始输入身份」贯穿到底，不能在中途丢掉。**

**「按需求切换 token 粒度」对应主核的 tracing 分级。** 主核在正常路径关闭详细 trace，调试路径才开启；Neo4j 的 `fullTokens` 也是同一逻辑。**agent 系统应在正常路径省资源、异常路径保信息。**

**「私有构造 + 静态工厂」对应主核的不变式约束。** 主核 `latch_lock()` / `latch_unlock()` 成对出现是硬纪律；Neo4j 用私有构造保证偏移表与字符流同步产生。**凡是有内在一致性的字段组，都要收窄构造入口。**

**主核更强的一点：** 主核把位置直接编码进带类型的 token 结构，而非事后用表换算——**「信息在产生时就固化」比「事后映射」少一个出错环节**，这是 agent 设计消息结构时值得对齐的目标。
