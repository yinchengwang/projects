---
project: solr
feature: qparser-and-local-params
title: 查询解析器的本地参数分派
page_type: feature
schema_version: 1
refs:
  - path: solr/core/src/java/org/apache/solr/search/QParser.java
    symbols: [QParser, getParser, getLocalParams, getParam]
  - path: solr/core/src/java/org/apache/solr/search/QParserPlugin.java
    symbols: [QParserPlugin, DEFAULT_QTYPE, createParser]
  - path: solr/core/src/java/org/apache/solr/search/LuceneQParser.java
    symbols: [LuceneQParser, parse]
  - path: solr/core/src/java/org/apache/solr/search/SolrQueryParser.java
    symbols: [SolrQueryParser]
  - path: solr/core/src/java/org/apache/solr/parser/SolrQueryParserBase.java
    symbols: [SolrQueryParserBase, setDefaultOperator, getFieldQuery]
  - path: solr/core/src/java/org/apache/solr/search/DisMaxQParser.java
    symbols: [DisMaxQParser, parseQueryFields, addMainQuery, getParser]
  - path: solr/core/src/java/org/apache/solr/search/ExtendedDismaxQParser.java
    symbols: [ExtendedDismaxQParser, splitIntoClauses, parseOriginalQuery, addShingledPhraseQueries, Clause]
---
## 一句话职责

`QParser.getParser` 先剥掉查询串开头的 `{!...}` 本地参数块，用其中的 `type` 选出一个 `QParserPlugin`，再交给它把剩余字符串解析成 Lucene `Query` —— 一个入口、一层可选装饰、多种语法并存。

## 机制是什么

`QParserPlugin` 是插件的注册面：`DEFAULT_QTYPE` 的值就是 `LuceneQParserPlugin.NAME`，即默认解析器是 `lucene`；`createParser(qstr, localParams, params, req)` 是唯一的抽象方法。于是「解析器」在 Solr 里是一个可被配置项 `defType` 与查询内 `{!type=}` 覆盖的名字，而不是硬编码的类。

`QParser` 是抽象基类，字段里最要紧的是 `localParams`。它还有 `stringIncludingLocalParams`（原始串，含 `{!...}`）、`valFollowedParams`、`localParamsEnd` 三个解析痕迹，用于报错时还原原貌。取值优先级由 `getParam(name)` 表达：先查 `localParams`，再回落到全局 `params` —— 因此 `{!f=title}foo` 里的 `f` 只影响这一条子查询。

`SolrQueryParser` 是 `lucene` 解析器的实现。它的类注释写 "Solr's default query parser, a schema-driven superset of the classic lucene query parser"，本体是生成出来的 `QueryParser`，真正的字段语义在父类 `SolrQueryParserBase`（`public abstract class SolrQueryParserBase extends QueryBuilder`）：`setDefaultOperator(Operator)` 决定裸词之间是 AND 还是 OR，`getFieldQuery(field, queryText, slop)` 决定一个字段上的一句话怎么变成 Query。`SolrQueryParser` 只在 `getBooleanQuery` 上加了一处覆写：若 `parser.isAutoFixPureNegative()` 为真就 `QueryUtils.makeQueryable(q)`，把「只有否定子句」的查询修成可执行形状——因为纯否定布尔查询在 Lucene 里匹配不到任何文档，而用户写 `-foo` 时显然期望「除 foo 以外的一切」。

`QParser` 的取值语义还有一处被作者自己标记为待改进。`getParam(name)` 里先查 `localParams` 再查全局，紧接着一行注释 `// TODO: replace with a SolrParams that defaults to checking localParams first?` —— 说明「两级覆盖」本应由 `SolrParams` 的默认链表达，而不是在每个取值点手写两段判断。同一文件里 `getSortSpec()` 也走同样的两级取值：`sortStr`、`start`、`rows` 都先问 `localParams` 再问全局。

`DisMaxQParser` 与 `ExtendedDismaxQParser` 都不直接继承 `QParser` 的解析能力，而是各自组装一个 `SolrPluginUtils.DisjunctionMaxQueryParser`（edismax 用的是 `ExtendedSolrQueryParser` 子类）。它们共用一个技巧：用一个 schema 里不可能存在的字段名当默认字段，再 `addAlias` 把该名字映射到 `qf` 里列出的真实字段——于是「多字段 OR + 取最高分 + tiebreaker」这套语义可以只用 `DisjunctionMaxQuery` 表达，不必为每个字段单独建分支。

## 怎么实现的

第一跳剥本地参数。`QParser.getParser(qstr, parserName, allowLocalParams, req)` 只在 `qstr.startsWith(QueryParsing.LOCALPARAM_START)` 且 `allowLocalParams` 为真时进入解析，用 `QueryParsing.parseLocalParams(qstr, 0, localParams, globalParams)` 拿到结束位置。取值的两条路：本地参数里有 `v=` 就把它当查询文本（`valFollowedParams = false`）；否则把 `{!...}` 之后的子串当查询文本并写回 `localParams.set(QueryParsing.V, val)`。然后 `parserName = localParams.get(QueryParsing.TYPE, parserName)` —— **本地参数里的 `type` 覆盖调用方给的默认解析器**。

第二跳取插件并实例化。`req.getCore().getQueryPlugin(parserName)`，为空抛 400 并带上原始串便于定位；否则 `qplug.createParser(qstr, localParams, req.getParams(), req)`。三个解析痕迹（`stringIncludingLocalParams`、`valFollowedParams`、`localParamsEnd`）被回填到 parser 上。`allowLocalParams` 的默认判定在另一个重载里：`defaultParser == null || equals(DEFAULT_QTYPE) || equals(FunctionQParserPlugin.NAME)` —— 只有 `lucene` 与 `func` 默认允许本地参数。

第三跳是 `lucene` 分支。`LuceneQParser.parse()` 空串直接返回 null；否则 `new SolrQueryParser(this, getParam(CommonParams.DF))`，然后依次 `setDefaultOperator(QueryParsing.parseOP(getParam(QueryParsing.OP)))`、`setSplitOnWhitespace(...)`（默认取 `SolrQueryParser.DEFAULT_SPLIT_ON_WHITESPACE`）、`setAllowSubQueryParsing(true)`，最后 `lparser.parse(qstr)`。

第四跳是 dismax 与 edismax。`DisMaxQParser.parseQueryFields` 先 `SolrPluginUtils.parseFieldBoosts(solrParams.getParams(DisMaxParams.QF))`，为空则回落到 `df`，两者都没有就抛 "Neither qf nor df are present."。`DisMaxQParser` 用一个常量 `IMPOSSIBLE_FIELD_NAME = "\uFFFC\uFFFC\uFFFC"` 当占位默认字段（注释说「A field we can't ever find in any schema」），把别名映射到 schema 里的真实字段，从而让 `DisjunctionMaxQueryParser` 在不知道 schema 的情况下也能按 `qf` 展开。`parse()` 的骨架是 `addMainQuery` → `addBoostQuery`（`bq`）→ `addBoostFunctions`（`bf`），`addMainQuery` 返回 false 时整体返回 null。

`ExtendedDismaxQParser.parse()` 多了几步。它先 `subQuery(config.altQ, null)` 处理空查询串；有查询串时建 `ExtendedSolrQueryParser`、`addAlias`、`setPhraseSlop(config.qslop)`、`setAllowLeadingWildcard(true)`。关键设计在注释里：「defer escaping and only do if lucene parsing fails, or we need phrases」——先 `splitIntoClauses(userQuery, false)` 切出子句，`rebuildUserQuery` 重建主查询（注释说明这是为了让 `userFields` 的改动传播进查询），`parseOriginalQuery` 失败才退到 `parseEscapedQuery(up, escapeUserQuery(clauses), ...)`。最后 `addPhraseFieldQueries` 按 `pf/pf2/pf3` 生成 shingled 短语提升：`addShingledPhraseQueries` 里 `minClauseSize = 2`，短语长度不足或全被停用词吃掉时直接返回空并跳过。

## 关键取舍

**源码事实：** `QParserPlugin.DEFAULT_QTYPE = LuceneQParserPlugin.NAME`；`getParser` 只在 `qstr.startsWith(QueryParsing.LOCALPARAM_START)` 时解析本地参数；`DisMaxQParser.IMPOSSIBLE_FIELD_NAME = "\uFFFC\uFFFC\uFFFC"`；`parseQueryFields` 的报错原文是 "Neither qf nor df are present."；`ExtendedDismaxQParser` 的注释 "defer escaping and only do if lucene parsing fails, or we need phrases"；`addShingledPhraseQueries` 里 `pp.minClauseSize = 2`，且当 `clauses.size() < shingleSize` 时直接 return；`SolrQueryParserBase` 是 `extends QueryBuilder` 的抽象类。

**架构推论：** 「默认解析器可被本地参数覆盖」让一条查询能混用多种语法（`{!prefix f=mb}abc` 与 `{!dismax qf=title}foo bar` 各管一段），代价是查询串的语义取决于插件注册表，读一条查询必须同时知道 schema 与 solrconfig。

**架构推论：** dismax 用不可能存在的字段名当默认字段，是「用数据占位代替分支判断」的典型——`qf` 为空时不报错、不特判，而是让别名表接管，代码路径统一。

**架构推论：** edismax 先按原样解析、失败才转义重解析，等于把「用户写的查询的容错」做成两段式；这样正常查询保持精确语义，畸形查询才被降级成宽松匹配。

**架构推论：** `lucene` 与 `func` 是唯一两个默认允许本地参数的解析器，其余解析器要显式打开——这条不对称默认说明「本地参数」被视为一种语法糖而非通用设施，滥用会导致查询串被多层 `{!...}` 套嵌而难以排查。

**架构推论：** 参数覆盖写在取值点而不是 `SolrParams` 层（那条 TODO 就是证据），让每个需要覆盖的地方都得重复两段 if；一旦某个新参数忘了走 `getParam`，本地参数就会静默失效——这类「约定靠自觉」的地方是 bug 温床。

**架构推论：** 三档解析器（lucene / dismax / edismax）共享同一个 `QParser` 抽象与本地参数机制，但各自组装完全不同的内部解析器，等于「接口统一、实现分家」；好处是新增语法只要实现 `createParser`，坏处是同一句话在不同解析器下语义可能不同，用户切换 `defType` 时行为不可预期。

**架构推论：** edismax 里 `userFields`（`uf`）不只决定「哪些字段可搜」，还决定「子句里的字段名要不要被清掉」——`splitIntoClauses` 里 `if (clause.field != null && !config.userFields.isAllowed(clause.field)) clause.field = null;` 把不允许的字段降级成默认字段查询。这是一条**权限式的语法改写**：用户写的 `title:foo` 在 `uf` 不含 `title` 时会静默变成「在默认字段里找 title:foo 这两个词」。

**而有一处主核明显更强：** 主核 `engine/db/` 的查询入口是 SQL 解析器 + 执行计划（`src/query/` 下按算子拆分，配合 `src/index/` 的 B-tree 与向量索引），任何查询都要先过语法校验再生成计划，**语义白纸黑字只由语法决定**；Solr 的查询语义还要叠加插件注册表与 schema，读一条查询要三方信息。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/search/QParser.java` | `QParser` | 解析器的抽象基类，持有 localParams |
| `solr/core/src/java/org/apache/solr/search/QParser.java` | `getParser` | 剥 `{!...}`、选插件、实例化 |
| `solr/core/src/java/org/apache/solr/search/QParser.java` | `getParam` | localParams 优先、全局参数兜底 |
| `solr/core/src/java/org/apache/solr/search/QParserPlugin.java` | `DEFAULT_QTYPE` | 默认解析器名，指向 lucene |
| `solr/core/src/java/org/apache/solr/search/QParserPlugin.java` | `createParser` | 插件唯一必须实现的方法 |
| `solr/core/src/java/org/apache/solr/search/LuceneQParser.java` | `LuceneQParser` | lucene 语法的包装，设置 OP 与切词开关 |
| `solr/core/src/java/org/apache/solr/search/SolrQueryParser.java` | `SolrQueryParser` | 把纯负查询自动修正为可查形状 |
| `solr/core/src/java/org/apache/solr/parser/SolrQueryParserBase.java` | `setDefaultOperator` | 裸词之间 AND / OR 的默认关系 |
| `solr/core/src/java/org/apache/solr/parser/SolrQueryParserBase.java` | `getFieldQuery` | 字段级 Query 的生成点 |
| `solr/core/src/java/org/apache/solr/search/DisMaxQParser.java` | `parseQueryFields` | qf 解析并回落到 df |
| `solr/core/src/java/org/apache/solr/search/DisMaxQParser.java` | `addMainQuery` | 主查询 + pf 短语，返回是否非空 |
| `solr/core/src/java/org/apache/solr/search/ExtendedDismaxQParser.java` | `splitIntoClauses` | 把用户串切成子句，保留原始与转义形态 |
| `solr/core/src/java/org/apache/solr/search/ExtendedDismaxQParser.java` | `parseOriginalQuery` | 先原样解析，失败再走转义分支 |
| `solr/core/src/java/org/apache/solr/search/ExtendedDismaxQParser.java` | `addShingledPhraseQueries` | 按 pf/pf2/pf3 生成滑窗短语提升 |
| `solr/core/src/java/org/apache/solr/search/ExtendedDismaxQParser.java` | `Clause` | 子句的字段 / 短语 / 操作符三元信息 |

## 参考

- [Solr 查询解析器总览](https://solr.apache.org/guide/solr/latest/query-guide/query-syntax-and-parsers.html)
- [DisMax 与 eDisMax 解析器参考](https://solr.apache.org/guide/solr/latest/query-guide/dismax-query-parser.html)
- [本地参数语法](https://solr.apache.org/guide/solr/latest/query-guide/local-params.html)
- [Apache Solr 源码仓库](https://github.com/apache/solr)

## 与主核 / AI 的关系

对照主核 `engine/db/`：那边的查询解析是「一种语法 + 一套算子」，语法即语义；这边是「一个入口 + 一组可插拔语法」，语义由插件与 schema 共同决定。前者的可预测性更强，后者的表达力更强。

**其一，默认值要被显式覆盖链管理。** `getParam` 的「本地优先、全局兜底」是一条清晰的两级覆盖链。agent 拼接工具参数或提示词时也应显式定义覆盖顺序，而不是到处 `or` 一条默认值。

**其二，给不支持的情况一条明确错误。** `getParser` 遇到未注册的解析器抛 400 并回带原始串；`parseQueryFields` 抛 "Neither qf nor df are present."。agent 面对歧义输入同样应报错，而不是猜一个解析器。

**其三，容错做成第二段。** edismax「先原样解析、失败才转义」避免了对正常查询的过度改写。agent 解析结构化输出时也该先严格解析，失败再用宽松兜底，而不是一上来就模糊匹配。

**其四，占位符是消除分支的好工具。** 用不可能存在的字段名当默认字段，让 `qf` 为空与不为空走同一条代码。agent 的参数归一化也可用「安全占位值」合并分支。

**其五，别名让逻辑名与物理名解耦。** `addAlias(IMPOSSIBLE_FIELD_NAME, tiebreaker, queryFields)` 把逻辑字段映射到多个真实字段。agent 的工具名 / 模型别名映射同理，逻辑名稳定、物理实现可换。

**而有一处主核明显更强：** 主核的查询有明确的执行计划与算子边界（`src/query/`），能对计划做代价评估；Solr 的 `Query` 是 Lucene 对象树，重写由 Lucene 内部完成，**没有「先出计划再执行」这一层，也就没有计划级的可解释性**。
