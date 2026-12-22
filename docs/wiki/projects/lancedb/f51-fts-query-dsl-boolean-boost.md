---
project: lancedb
feature: fts-query-dsl-boolean-boost
title: 全文查询 DSL：Match、Phrase、Boost 与布尔组合的表示与下发
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/index/scalar.rs
    symbols: [FullTextSearchQuery, InvertedIndexParams, DocumentGranularity]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [FtsQuery, MatchQuery, BoostQuery, BooleanQuery, CombinedFieldsQuery, Occur, Operator]
  - path: rust/lancedb/src/query.rs
    symbols: [full_text_search]
  - path: rust/lancedb/src/table/query.rs
    symbols: [namespace_fts_query, convert_to_namespace_query]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [fts_query_requires_document_granularity_support, contains_combined_fields, apply_query_params, test_query_combined_fields_requires_structured_fts, test_query_combined_fields_uses_structured_fts, test_query_row_document_granularity_uses_structured_fts, test_query_document_granularity_requires_server_support]
  - path: rust/lancedb/src/table/datafusion/udtf/fts.rs
    symbols: [FtsTableFunction, parse_fts_query, to_json, from_json, test_fts_udtf_boolean_must_query, test_fts_udtf_boolean_should_query, test_fts_udtf_boolean_must_not_query, test_fts_udtf_phrase_with_slop, test_fts_udtf_match_with_boost, test_fts_udtf_boost_query, test_fts_udtf_multi_match_query]
---

# 全文查询 DSL：Match、Phrase、Boost 与布尔组合的表示与下发

## 先讲个场景

最朴素的全文检索是传一个字符串：`full_text_search("quick brown fox")`。但产品经理很快会提出要求：标题里出现某个词的结果要排在正文里出现的前面，短语必须按顺序命中，术语 A 不能和术语 B 同时出现，还要支持“至少命中其一”的可选子句。把这些意图塞进一个字符串既容易歧义又难校验，于是 LanceDB 的接口接受一个结构化的查询对象：`Match`、`Phrase`、`Boost`、`Boolean`、`MultiMatch`、`CombinedFields` 等变体，由它们组成一棵查询树。落到本仓代码，这棵树先由 Lance 的查询类型描述，再按执行路径被序列化成 JSON 或压缩成旧式字符串字段；远端还要先核对服务端版本，决定用结构化请求还是拒绝。本页把这些类型、连线与版本检查按源码整理清楚，打分与命中计算本身留给 Lance 内核。读完至少能分清两件常被混淆的事：给匹配词加权重与把某个子查询降权，都只是调整分数；真正决定一行是否出现的，是必须、可选与排除这三种子句在树上的位置。

## 一句话职责

`FullTextSearchQuery` 包装一棵 `FtsQuery` 树和可选检索列；`FtsQuery` 的各变体由 Lance 的倒排查询类型定义并由本仓重导出。LanceDB 负责把树放进查询计划、在本地经 UDTF 或命名空间请求执行、在远端按服务端版本把树序列化成结构化 JSON 或旧式字符串查询，并在能力不足时返回 `NotSupported`。树的求值、分数累加与排序由 Lance 的倒排内核完成。

## 机制是什么

### 两种风格：字符串查询与结构化查询

`FullTextSearchQuery` 有两个构造入口：`new("quick brown")` 形式构造的字符串查询，在远端旧协议里对应请求体的 `query` 字段加 `columns`；`new_query(FtsQuery::…)` 构造的结构化查询，对应请求体里的 `query` 子树。`rust/lancedb/src/index/scalar.rs` 把 `lance_index::scalar::inverted::query::*` 全部重导出，`remote/table.rs` 以 `FtsQuery`、`MatchQuery`、`Occur`、`Operator` 等名字使用它们，因此调用方写的 `MatchQuery`、`PhraseQuery`、`BoostQuery`、`BooleanQuery` 都是 Lance 的类型，`FtsQuery` 是枚举的根。

### `Occur` 的三种子句

`BooleanQuery::new(vec![(Occur::Must, q1), (Occur::Must, q2)])` 是测试里的常见写法。`Occur` 有三个取值：`Must` 必须命中、`Should` 可选（至少一个命中即可，且参与评分）、`MustNot` 必须不命中。`udtf/fts.rs` 的测试分别验证：两条 `Must` 命中 `puppy` 与 `runs` 只剩一行；两条 `Should` 命中 `puppy` 或 `cat` 得到五行；`Must` 加 `MustNot` 排除含 `training` 的行，得到两行。注意 `MustNot` 并不单独构成命中条件，它只是在其他正条件选出的结果里做减法。

<figure class="wiki-viz" data-viz="lancedb-ftsq-tree-ops" data-kind="tree-ops" data-title="布尔组合与子查询构成的查询树"></figure>

### `BoostQuery` 是两路分数按权重合并，不是过滤

`BoostQuery::new(positive, negative, Some(0.3))` 接收两个子查询：`positive` 为主，`negative` 只在同文档命中时额外计分，默认权重由 `None` 指定。测试 `test_fts_udtf_boost_query` 用 `MatchQuery("puppy")` 作正向、`MatchQuery("training")` 作负向并指定 0.3，断言结果仍是 3 行——与只查 puppy 时一样——说明带负权重的子句不会把含 training 的行剔除，只影响分数；同时 `_score` 列出现。`MatchQuery::with_boost(2.0)` 则是给单个词查询整体乘权重，对命中共集合不做任何变化。

### 短语查询 reliant on 位置信息

`PhraseQuery::new("quick brown").with_column(Some("text")).with_slop(1)` 的测试在建 FTS 索引时特意传了 `with_position(true)`，因为短语按词在文档中的顺序与间距匹配，没有词位置就无法判定。`slop` 允许词之间有间隔。测试 `test_fts_udtf_phrase_with_slop` 只有“执行成功且返回非空”的断言，没有固定哪些行命中，因此可以认为 slop 的具体允许距离由 Lance 定义，本仓只验证请求能走通。

### 多列：`MultiMatch` 与 `CombinedFields`

`MultiMatchQuery` 只含一个字段 `match_queries: Vec<MatchQuery>`，每条 `MatchQuery` 自带列名与权重。`test_fts_udtf_multi_match_query` 对 title 与 content 各建 FTS 索引，一条查 title 的 Document、一条查 content 的 data，两个条件都以 `MatchQuery` 表达，组合后命中一行。`test_fts_udtf_multi_match_with_boost` 给 title 上的 important 权重 2.0、content 上的 data 权重 1.0，断言命中两行、`_score` 列存在。另一个变体 `CombinedFieldsQuery` 是单条查询串加一组列名与列权重：测试 `try_new("hello world", vec!["title","text"])` 再接 `try_with_boosts(vec![2.0,1.0])` 与 `with_operator(Operator::And)`，期望请求体是 `{"combined_fields":{"query":"hello world","columns":["title","text"],"boost":[2.0,1.0],"operator":"And"}}`。

## 数据结构长什么样

整个 DSL 是一棵以 `FtsQuery` 为根的和类型树。叶子节点有三类：`MatchQuery`（待匹配的词句文本加上可选 `column`、`document_granularity`、`boost`、`operator` 等字段），`PhraseQuery`（短语文本加上可选 `column`、`slop` 等），以及 `CombinedFieldsQuery`（单条查询串加列列表与逐列权重）。内部节点是组合：`BooleanQuery` 持有 `must`、`should`、`must_not` 三个 `Vec<FtsQuery>`，`BoostQuery` 持有 `positive` 与 `negative` 两个 `FtsQuery` 再加可选权重，`MultiMatchQuery` 持有 `Vec<MatchQuery>`。`FullTextSearchQuery` 在外面包一层，另有整条查询的列集合与可选 `wand_factor`。

### 嵌套规则与形状限制
从类型上看，`Must`、`Should`、`MustNot` 的每个槽位都能放任意 `FtsQuery`，组合因此不受层级限制：在 `Must` 里放一个自身带 `Should` 的布尔节点，构成“必须满足这一组可选条件”的语义。需要小心的是，组合只是数据结构层面的允许，服务端能否接受与各叶子要求的版本有关。每个 `Match` 与 `Phrase` 还可以单独声明文档粒度，粒度要求按树上所有叶子向内检查并向上汇总，所以把需要新能力的子句藏得更深并不会绕过版本检查。

这些叶子与内部节点的区分在实践中很有用：判断一个查询类型能挂哪些参数，只需看它是叶子还是组合。叶子负责描述“要匹配什么文本”，因此带文本、列名与文本相关内容；组合负责描述“如何组合结果”，因此只带子查询与权重或关系类型，不直接持有查询文本。两者在类型上是同一个枚举的变体，所以可以自由互相嵌套，这也解释了为什么 `BooleanQuery` 不是一种特殊的 `MatchQuery`。

<figure class="wiki-viz" data-viz="lancedb-ftsq-param-matrix" data-kind="matrix-grid" data-title="查询类型与可挂参数的对应矩阵"></figure>

### 递归与任意嵌套

因为 `BooleanQuery` 的三个字段都是 `Vec<FtsQuery>`，`BoostQuery` 的 `positive` 与 `negative` 也是 `FtsQuery`，树可以任意深度嵌套：`Must` 分支里放 `Boost`，`Boost` 的正向再放 `Boolean`。远端辅助函数 `fts_query_requires_document_granularity_support` 与 `contains_combined_fields` 正是递归遍历整棵树，`Boost` 看两边，`Boolean` 看 `must`、`should`、`must_not` 三个列表串接后的每一项；叶子 `Match`、`Phrase`、`MultiMatch` 直接判断，`CombinedFields` 不暴露文档粒度。递归存在意味着能力检查不能只看根节点：哪怕顶层是 `Boost` 或 `Boolean`，哪怕叶子嵌在 `MustNot` 里，其中任何 `Match` 带 `ListElement` 粒度都会触发整条查询的版本要求。

### 值对象与请求字段

`MatchQuery::new(text)` 之后可用 `with_column(Some("..."))`、`with_boost(2.0)`、`with_document_granularity(DocumentGranularity::ListElement)` 等构建器方法链式追加；`PhraseQuery` 有 `with_column` 与 `with_slop`；`BoostQuery::new` 第三个参数是 `Option<f64>` 权重。`FtsQuery` 在序列化时每个变体对应 JSON 里的一个键：`Match` 变体在请求体里的 `query.match` 下，字段名如 `document_granularity` 取值 `"row"`；`CombinedFieldsQuery` 在 `query.combined_fields` 下，带 `query`、`columns`、`boost`、`operator` 四键，`operator` 取值 `"And"`。这些键名由 Lance 的派生宏决定，本仓测试直接以 JSON 断言。

## 怎么实现的

### 本地入口：`full_text_search` 只挂载不解析

`rust/lancedb/src/query.rs` 中 `FullTextSearchQueryExt::full_text_search(mut self, query: FullTextSearchQuery) -> Self` 只把查询对象存进构建器；查询对象先到达 `table/query.rs` 的 `AnyQuery::FullTextSearch`。本地原生执行时它被交给 Lance 的倒排扫描器，本仓不解释 `Occur` 的语义，也不拆分 `Boost` 的两路分数。

### 本地管线里的分支：图 `lancedb-ftsq-machine` 对应的三处判断

`table/query.rs` 的 `namespace_fts_query` 决定把查询推给命名空间服务端时怎么编码：若 `fts.query` 不是“`Match` 且其 `operator` 为 `Or`”这一种情况，就 `serde_json::to_value(&fts.query)` 再反序列化成服务端结构体，填进 `structured_query: Some(...)`，`string_query: None`；否则取 `fts.columns()` 与 `fts.query.query()` 拼成旧式 `StringFtsQuery`。也就是说默认的短语、布尔、带乘数的 `Match` 以及带 `And` 的 `Match` 都走结构化请求，只有最简单的或查询才走字符串字段。

`convert_to_namespace_query` 在转换前先 `query.base().check_filter()?`，然后检查 `full_text_search.wand_factor`：非 `None` 且不为 `1.0` 时返回 `NotSupported`，提示命名空间 `QueryTable` 不支持非默认 `wand_factor` 应本地执行；注释说明默认值 `1.0` 与 `None` 等价可安全下推。其余 `AnyQuery` 变体（向量、filter-only）各有转换分支，FTS 只是其中一种。

### 远端：版本先决条件与结构化请求体

`RemoteTable::apply_query_params` 处理 `params.full_text_search` 时按顺序检查。第一步：`full_text_search.wand_factor.is_some()` 直接 `NotSupported`，提示 Enterprise 不支持 `wand_factor`。第二步：`fts_query_requires_document_granularity_support(&query)` 若为真而服务端版本不支持文档粒度（`support_fts_document_granularity()` 为假），返回 `NotSupported` 并点名需要 Enterprise 0.6.0 或更高；测试 `test_query_document_granularity_requires_server_support` 用三个旧版本参数化验证请求未发出就失败，测试 `test_query_row_document_granularity_uses_structured_fts` 则确认 `Row` 粒度也写进 JSON 且不需要新版本。第三步：`support_structural_fts()` 为真时直接把 `{"query": full_text_search.query.clone()}` 放进 `body["full_text_query"]`；否则走旧式分支，`contains_combined_fields` 为真报需要 0.3.0，`has_and`（顶层 `Match` 或 `MultiMatch` 中任一 `MatchQuery` 的 `operator == Operator::And`）为真报需要 0.3.0，其余才用 `{"columns": [...], "query": 查询字符串}`。

### 版本测试精确到嵌套位置

`test_query_combined_fields_requires_structured_fts` 在 0.2.0 版本、无请求发生的 handler 下逐一执行五种形态：顶层 `CombinedFields`、`Must` 里的 `CombinedFields`、`Should` 里的 `CombinedFields`、`MustNot` 里的 `Boost`（其负向为 `CombinedFields`）、以及 `Boost` 正向为 `CombinedFields`。五种都在发出 HTTP 请求前返回 `NotSupported`，消息同时包含 `CombinedFields` 与 `0.3.0`。`test_query_combined_fields_uses_structured_fts` 在 0.3.0 版本下断言 JSON 形状，并返回一个 Arrow IPC 结果，证明这条请求成功完成。

### UDTF：SQL 里的查询对象

`table/datafusion/udtf/fts.rs` 的 `FtsTableFunction` 实现 `TableFunctionImpl`：`fts(table_name, fts_query)` 必须恰好两个参数，参数必须是字符串字面量（`Utf8` 或 `LargeUtf8`）；second 参数经 `parse_fts_query` → `from_json` 反序列化成 `FtsQuery`，包成 `FullTextSearchQuery::new_query` 交给 `TableResolver::resolve_table`。某个实现把它转成带 FTS 的 `BaseTableAdapter`。`to_json` 用于序列化查询，失败包 `InvalidInput` 并带出原错误；`parse_fts_query` 额外包成 DataFusion 的 `Plan` 错误并附上示例格式 `{"match": {"terms": "query"}}`。反序列化由 Lance 派生宏完成，本仓不逐字段校验查询树，未知字段名或形状错误在此报错。

### 本地 UDTF 的验证范围

`udtf/fts.rs` 的测试用 `SessionContext::new()`，注册 `fts`，再执行 `SELECT … FROM fts('docs', '<json>')`。布尔、短语 slop、`MatchQuery::with_boost`、`BoostQuery`、`MultiMatch` 覆盖都在该模块里，断言包括返回行数、`_score` 列存在、`_doc_index` 内容。但注意这些是集成测试对某套固定数据集跑出的结果，不能倒推出打分公式。

### 命名空间与远端的差别

命名空间路径 `namespace_fts_query` 不做服务端版本检查，只要能序列化就直接下推；远端 HTTP 路径则先判版本再构造 JSON。所以同一棵查询树在本地、命名空间服务端、Enterprise 远端三条路径上的预期不同：本地看索引是否配有位置、服务端看版本。`wand_factor` 是唯一在两条远程路径上都被显式拒绝的非默认参数。

### 从 `QueryBase` 到执行器

`QueryBase::FullTextSearch` 结构里还有 `limit`、`offset`、`fast_search`、`with_row_id`、`select` 等公共查询参数，它们和 `FullTextSearchQuery` 一起组成查询；`full_text_search` 既可作为主查询（`query.full_text_search(q)`），也可作为向量查询的复合条件（先 `nearest_to` 再 `full_text_search`，用于混合检索）。本仓不因它是复合条件改变查询树的内部表示。

## 一次操作里数据怎么变

用同一个包含三种类型文本的小表做对照：表有标题列与正文列，各建了 FTS 索引，标题里的 important 应比正文里的更重要。初始只查 `MatchQuery("puppy")` 时有 3 行命中。把同一查询整体乘 2.0，仍是同样的 3 行，行集合与顺序不变，只是每行分数按乘数变化——`test_fts_udtf_match_with_boost` 只断言行数与 `_score` 列存在，并没有断言分数精确翻倍，因为 BM25 分值还要看索引统计。再改用 `BoostQuery` 把 `MatchQuery("training")` 作为负向权重 0.3，仍是 3 行，但含 training 的那一行排名会受影响——同样只有行数断言。如果引入 `BooleanQuery::new(vec![(Occur::Must, Match("puppy")), (Occur::MustNot, Match("training"))])`，命中行数降为 2，这是真正过滤。概括：`with_boost` 与 `BoostQuery` 改变分数，`MustNot` 改变命中集合。为什么降权子句不排除行？因为它是一种加法式的分数修正，文档即使命中负向短语也仍然满足正向条件，只是排名被压低；若业务上要求彻底不要残留某个词，只能把它写进排除分支，不要期待靠权重把它压到看不见。

<figure class="wiki-viz" data-viz="lancedb-ftsq-state-diff" data-kind="state-diff" data-title="加提权与不加提权时同一查询的排序差异"></figure>

换成 `Should` 分支，`puppy` 与 `cat` 至少命中一个就得 5 行，比只查 puppy 的 3 行多，说明 `Should` 在纯析取里扩展了命中集合；而 `Must` 要求两个条件同时成立时只剩 1 行。若把 `MustNot` 分支里的条件改成 `Should`，它仍然只起排除作用，不会变成可选命中——子句类别由外侧的关系词决定，不会被子查询内部的组合方式改变。每次查询执行都要经过“对象 → JSON → 版本检查 → 结果 Arrow 批”的过程：`to_json` 失败在构造请求前报错，版本不支持在发出请求前报错，`from_json` 失败在 SQL 规划期报错。整个过程中，索引文件与行数据都不因查询而改变；变的只有本次请求携带的查询树、服务端算出的分数与返回的行。因此这些查询都是只读操作，不需要在查询后做任何一致性处理。

<figure class="wiki-viz" data-viz="lancedb-ftsq-machine" data-kind="step-machine" data-title="从查询对象序列化成服务端认识的形态的推进"></figure>

## 关键取舍

**结构化表达换来一致性与可校验性。** 字符串查询在远端旧协议里仍然存在，但布尔、短语、多列都只能通过结构化查询或 `CombinedFields` 表达，旧服务端会直接拒绝。把查询建模成可序列化的树，可以在客户端完成能力探测，错误也不必等到远程执行才暴露。

**文档粒度是一项全局要求。** `MatchQuery` 或 `PhraseQuery` 上指定 `ListElement` 时，要求的版本与行粒度不同，且该要求会沿整棵树向上传播。好处是语义一致：一条查询里混用行文档与列表元素文档容易给出难以解释的结果，统一要求有对应索引的文档粒度即可；代价是混合写法在老服务端上整条被拒。

**权重与过滤分开。** `with_boost`、`BoostQuery` 的负向权重都不改变集合，若需要排除某类文档应使用 `MustNot` 或普通过滤条件。把权重当过滤是使用这种 DSL 时最容易犯的错误。

## 边界与常见误解

- **“`full_text_search` 传入字符串与传入查询对象完全等价。”** 两者在本地执行最终都落到 Lance，但远端编码不同：默认短语、布尔、带乘数或带 `And` 的 `Match` 都走 `structured_query`，只有“`Match` 且 `operator` 为 `Or`”才走旧式 `string_query`；旧服务端遇到 `And` 或 `CombinedFields` 直接拒绝。
- **“`BoostQuery` 会过滤文档。”** `BoostQuery::new(positive, negative, weight)` 的 `negative` 只是按权重修正分数，测试 `test_fts_udtf_boost_query` 的命中行数与只查 puppies 相同，为 3 行。真正的排除靠 `MustNot`。
- **“`Match` 的 boost 让命中的行翻倍或变少。”** 它只是给叶子分数乘权重；测试只断言行数不变与 `_score` 列存在，没有断言固定分值。
- **“短语查询在任意索引上都能用。”** 源码测试在创建索引时传了 `with_position(true)`，否则没有词位置便无法按词序匹配；`index.py` 的文档也说明 `with_position=False` 会禁用短语支持。
- **“`CombinedFields` 与 `MultiMatch` 是一回事。”** 两者都能表达多列查询与权重，但结构不同：`MultiMatchQuery` 是若干独立 `MatchQuery`，`CombinedFieldsQuery` 是一条查询串加列列表、列权重与单一 `Operator`。测试 `test_query_combined_fields_uses_structured_fts` 给出的 JSON 是 `{"combined_fields":{"query":"hello world","columns":["title","text"],"boost":[2.0,1.0],"operator":"And"}}`。
- **“非法列名会在提交前就报错。”** 本仓 `from_json` 只做 JSON 形状反序列化，不能据此断言列名一定在客户端被校验；列是否存在、是否有 FTS 索引的报错点取决于具体查询路径与后端实现，本页未在源码中找到所有路径共用的列名存在性检查。

## 源码落点

- [查询类型重导出](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/index/scalar.rs)：`FullTextSearchQuery`、`InvertedIndexParams`、`DocumentGranularity`，以及 `lance_index::scalar::inverted::query::*` 的整组重导出。
- [查询构建器](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/query.rs)：`FullTextSearchQueryExt::full_text_search`。
- [本地与命名空间编码](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/query.rs)：`namespace_fts_query`、`convert_to_namespace_query`。
- [远端版本检查与请求体](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/table.rs)：`fts_query_requires_document_granularity_support`、`contains_combined_fields`、`apply_query_params`、`test_query_combined_fields_requires_structured_fts`、`test_query_combined_fields_uses_structured_fts`、`test_query_row_document_granularity_uses_structured_fts`、`test_query_document_granularity_requires_server_support`。
- [SQL 表函数与集成测试](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/datafusion/udtf/fts.rs)：`FtsTableFunction`、`parse_fts_query`、`to_json`、`from_json`、`test_fts_udtf_boolean_must_query`、`test_fts_udtf_boolean_should_query`、`test_fts_udtf_boolean_must_not_query`、`test_fts_udtf_phrase_with_slop`、`test_fts_udtf_match_with_boost`、`test_fts_udtf_boost_query`、`test_fts_udtf_multi_match_query`。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)：查询类型重导出、远端版本检查与 UDTF 集成测试。
- [LanceDB 文档](https://lancedb.github.io/lancedb/)：全文检索的公开用法，含查询语法与加权示例。
- [全文索引与分词参数](f50-fts-index-tokenizer-params.md)：建索引时的 `with_position`、分词器与块大小如何影响查询能力。

## 与主核 / AI 的关系

RAG 的关键词召回常需要比“一句查询串”更细的控制：标题命中要提权、短语要保序、排除低质栏目要用 `MustNot`。理解这些表达式都会编译成同一棵 `FtsQuery` 树，且权重和过滤是两回事，能避免把分词问题、索引缺少词位置问题与查询写法问题混为一谈。Claude、GPT 这类模型生成的检索词如果直接拼进 `fts()` 的 JSON 参数，形状错误会在规划阶段报错；先在本机构造对象再序列化更稳妥。
