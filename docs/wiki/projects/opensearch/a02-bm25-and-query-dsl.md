---
project: opensearch
feature: bm25-and-query-dsl
title: BM25 相似度与查询 DSL 降级
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/opensearch/index/similarity/SimilarityProviders.java
    symbols: [SimilarityProviders, createBM25Similarity, createLegacyBM25Similarity]
  - path: server/src/main/java/org/opensearch/index/similarity/SimilarityService.java
    symbols: [SimilarityService, PerFieldSimilarity, DEFAULT_SIMILARITY, validateScoresArePositive]
  - path: server/src/main/java/org/opensearch/index/query/AbstractQueryBuilder.java
    symbols: [AbstractQueryBuilder, doToQuery]
  - path: server/src/main/java/org/opensearch/index/query/MatchQueryBuilder.java
    symbols: [MatchQueryBuilder, doToQuery, DEFAULT_OPERATOR]
  - path: server/src/main/java/org/opensearch/index/query/BoolQueryBuilder.java
    symbols: [BoolQueryBuilder]
  - path: server/src/main/java/org/opensearch/index/query/QueryStringQueryBuilder.java
    symbols: [QueryStringQueryBuilder]
---
## 一句话职责

把一份 JSON 查询子句降级成 Lucene 的 `Query`，并按字段绑定打分函数（默认 BM25，k1=1.2、b=0.75）。

## 机制是什么

**查询 DSL 是「两段式」：builder 负责解析与校验，`doToQuery` 负责生成 Lucene Query。** `AbstractQueryBuilder` 把公共部分固定下来：`toQuery(QueryShardContext)` 是 `final` 方法，先调子类的 `doToQuery`，再统一套 `BoostQuery`（`boost != DEFAULT_BOOST` 且不是 `MatchNoDocsQuery` 时）并登记命名查询（`context.addNamedQuery`）。子类只需实现 `doToQuery`、`doWriteTo`、`doXContent` 三个钩子。这解释了为什么 OpenSearch 有上百个 `*QueryBuilder` 却只有一套序列化与 boost 语义。

**`match` 不是「一个查询」，而是一条装配线。** `MatchQueryBuilder` 的字段声明就是它的全部能力清单：`query` / `operator` / `analyzer` / `minimum_should_match` / `fuzziness` / `prefix_length` / `max_expansions` / `fuzzy_transpositions` / `fuzzy_rewrite` / `lenient` / `zero_terms_query` / `cutoff_frequency`（已废弃）/ `auto_generate_synonyms_phrase_query`。默认算子是 `Operator.OR`（`DEFAULT_OPERATOR`）。

**打分函数是每索引一份、每字段可覆盖。** `SimilarityService.DEFAULT_SIMILARITY = "BM25"`。`SimilarityProviders.createBM25Similarity` 只读两个参数：`k1`（默认 1.2f）、`b`（默认 0.75f），还有一个 `discountOverlaps`；`assertSettingsIsSubsetOf("BM25", ..., "k1", "b", DISCOUNT_OVERLAPS)` 保证用户不能塞别的键。另有一个 `createLegacyBM25Similarity` 走 `LegacyBM25Similarity`，是给旧索引复现历史分数用的。

**建索引期会给打分函数做「良态性体检」。** `SimilarityService.validateSimilarity` 依次跑三项：分数非负、分数不随词频下降、分数不随 norm 上升。任一项失败就 `fail(...)`。这是防止自定义 similarity 把排序搞成反的。

**字段级覆盖靠 `PerFieldSimilarity`。** 它继承 Lucene 的 `PerFieldSimilarityWrapper`，`get(name)` 先查 `mapperService.fieldType(name)` 的 `getTextSearchInfo().getSimilarity()`，为空才回落到索引默认。也就是说相似度声明在 **mapping 的字段类型**上，不是查询里。

## 怎么实现的

`MatchQueryBuilder.doToQuery` 的第一件事是校验 analyzer 存在（`context.getIndexAnalyzers().get(analyzer) == null` 就抛 `analyzer [...] not found`），然后 `new MatchQuery(context)`，把十几个字段逐个 set 进去，最后 `matchQuery.parse(MatchQuery.Type.BOOLEAN, fieldName, value)`。**注意它固定用 `Type.BOOLEAN`**：即使你写了 `"type": "phrase"`，这个 builder 走的也是 boolean 语义，短语由 `MatchPhraseQueryBuilder` 另开一类。

`doToQuery` 的返回值还要过一道 `Queries.maybeApplyMinimumShouldMatch(query, minimumShouldMatch)`。原因是 `MatchQuery` 把多个词展开成 `BooleanQuery` 的 `SHOULD` 子句，`minimum_should_match` 需要在这些子句上重写；放在最后统一修补，避免每个分支各写一遍。

`doEquals` / `doHashCode` 把 14 个字段全列出来。这不是冗余——`AbstractQueryBuilder` 的 `equals` 用于查询缓存键，漏一个字段就会导致「参数不同但缓存命中」的错分。

`QueryStringQueryBuilder` 是另一个极端：它把 Lucene 的 `QueryStringQuery` 语法整个暴露出来（`allow_leading_wildcard`、`analyze_wildcard`、`phrase_slop`、`tie_breaker`、`quote_field_suffix`、`time_zone`、`max_determinized_states` 等），解析时把每个 JSON 字段映射到 setter。`maxDeterminizedStates` 的存在说明正则 / 通配符会被展开成自动机，必须限制状态数防爆炸。

`BoolQueryBuilder` 承担组合语义：`must` / `should` / `must_not` / `filter` 四类子句分别对应 Lucene `BooleanClause.Occur` 的 `MUST` / `SHOULD` / `MUST_NOT` / `FILTER`。`filter` 与 `must` 的差别只在「算不算分」，这决定了它能否被缓存与提前终止。

`SimilarityService` 的构造期把 `BUILT_IN` 表（BM25、LegacyBM25、boolean、classic、DFR、DFI、IB、LM-Dirichlet、LM-JelinekMercer、scripted）实例化，`PerFieldSimilarity` 作为默认 wrapper 挂到 `IndexSearcher` 上。`validateScoresArePositive` 用一组硬编码的假统计量（`CollectionStatistics("some_field", 1200, 1100, 3000, 2000)`、`TermStatistics(new BytesRef("some_value"), 100, 130)`、`FieldInvertState` 里 length=20、overlap=10 等）逐 freq 1..10 打分看是否 < 0 —— 它不测真实数据，只测函数形状。

## 关键取舍

**源码事实：** `SimilarityProviders` 里 `k1` 与 `b` 的默认值 `1.2f` / `0.75f`；`assertSettingsIsSubsetOf("BM25", indexCreatedVersion, settings, "k1", "b", DISCOUNT_OVERLAPS)`；`SimilarityService.DEFAULT_SIMILARITY = "BM25"` 与 `PerFieldSimilarity.get` 的回落逻辑；`AbstractQueryBuilder.toQuery` 的 `final` 修饰与 `MatchNoDocsQuery` 例外；`MatchQueryBuilder.DEFAULT_OPERATOR = Operator.OR` 与 `doToQuery` 里固定的 `MatchQuery.Type.BOOLEAN`；`CUTOFF_FREQUENCY_DEPRECATION_MSG` 说明 `cutoff_frequency` 已废弃；`validateSimilarity` 的三段体检。

**架构推论：** 把 `toQuery` 设成 `final`、只留 `doToQuery` 钩子，是「一个横切关注点只实现一次」的典型：boost 包装、命名查询、空查询处理都不用每个 builder 重写，代价是任何 builder 都逃不出这套包装（比如想给某个查询加自定义 wrap 就得在外层套 `BoostingQueryBuilder`）。

**架构推论：** 相似度挂在字段类型而不是查询上，意味着「同一索引里不同字段可以用不同打分」是免费的，但「同一次搜索用两种打分」做不到。要对比打分只能建两个索引。

**架构推论：** 建索引期就跑打分体检，把「坏 similarity」的成本从「线上结果错乱」提前到「建索引失败」。这是一次有意的严格化：它假设 similarity 是索引级不变量，而不是可热替换的实现。

**而有一处主核明显更强：** 主核 `engine/db/` 的查询计划可以 `EXPLAIN`，能看到每个算子用了哪条索引、估算行数、实际耗时；OpenSearch 虽然有 `profile: true`（`search/profile` 47 个类），但它只覆盖 query / fetch / agg 三个阶段的时间与 doc 数，看不到「为什么这个 term 走了 filter 而不是 must」「哪一段倒排被跳过了」这类结构信息。排查「同一条 DSL 为什么这次慢」时，主核能给出计划树，OpenSearch 只能靠 profile 时间与慢日志反推。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `index/query/AbstractQueryBuilder.java` | `toQuery` | 统一的 boost / 命名查询包装 |
| `index/query/MatchQueryBuilder.java` | `doToQuery` | match 子句到 `MatchQuery.parse` |
| `index/query/BoolQueryBuilder.java` | `BoolQueryBuilder` | 四类子句的组合语义 |
| `index/query/QueryStringQueryBuilder.java` | `QueryStringQueryBuilder` | 完整 Lucene 查询语法暴露 |
| `index/similarity/SimilarityProviders.java` | `createBM25Similarity` | k1=1.2、b=0.75 的唯一来源 |
| `index/similarity/SimilarityService.java` | `PerFieldSimilarity` | 字段级相似度覆盖 |
| `index/similarity/SimilarityService.java` | `validateScoresArePositive` | 建索引期的打分体检 |

## 参考

- [OpenSearch 官方文档：Query DSL](https://docs.opensearch.org/latest/query-dsl/)
- [OpenSearch 官方文档：Similarity](https://docs.opensearch.org/latest/mappings/mapping-parameters/similarity/)
- [Lucene 的 BM25Similarity 实现说明](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/search/similarities/BM25Similarity.html)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)

## 与主核 / AI 的关系

对照主核 `engine/db/`：主核的查询入口是 SQL 解析 + 计划生成，打分概念不存在（没有相关性排序）；OpenSearch 反过来，计划概念弱、打分概念强。主核 `query/` 层可以走 B-tree 范围扫描与图遍历，OpenSearch 只有倒排与 doc values 两种访问路径。

对 agent 工程的启示：其一，**钩子要窄**（`doToQuery` 只吐 Query，boost 与命名统一在外层做，agent 读一个子类就能确定它不会偷偷改分数）；其二，**默认参数必须能从一处读到**（k1 / b 只在 `SimilarityProviders` 里出现一次，agent 不必翻 105 个 query 文件）；其三，**把「已废弃」写进常量名**（`CUTOFF_FREQUENCY_DEPRECATION_MSG` 比注释更硬，agent grep 就能发现）；其四，**建索引期校验优于运行期兜底**（`validateSimilarity` 让 agent 在写入阶段就能判断配置是否自毁）；其五，**排序 / 打分类 API 的 profile 要能回答结构问题**，只有时间数字的 profile 让 agent 无法自主定位「为什么这条查询退化」。
