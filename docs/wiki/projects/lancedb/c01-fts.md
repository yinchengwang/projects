---
project: lancedb
feature: fts
title: 全文检索与倒排索引
page_type: feature
schema_version: 1
refs:
  - path: rust/lancedb/src/index/scalar.rs
    symbols: [FtsIndexBuilder, InvertedIndexParams, FullTextSearchQuery, BTreeIndexBuilder]
  - path: rust/lancedb/src/table/datafusion/udtf/fts.rs
    symbols: [FtsTableFunction, parse_fts_query, FullTextSearchQuery, to_json, from_json]
  - path: rust/lancedb/src/query.rs
    symbols: [full_text_search, BM25]
---
## 一句话职责

用倒排索引 + BM25 给文本列做全文检索，并把查询以 UDTF 形式接进 DataFusion 的执行计划。

## 机制是什么

LanceDB 的全文检索建立在 Lance 的倒排索引之上。`rust/lancedb/src/index/scalar.rs` 用两行重导出把 Lance 实现接到自己的索引家族：

```rust
pub use lance_index::scalar::FullTextSearchQuery;
pub use lance_index::scalar::InvertedIndexParams as FtsIndexBuilder;
```

`Index::FTS(FtsIndexBuilder::default())` 就是建全文索引的标准写法；`IndexType::FTS` 在 `index.rs` 里有别名 `INVERTED` / `Inverted`——**用户侧的「全文检索」与底层「倒排索引」是同一件事的两个名字**。

查询侧，`QueryBase::full_text_search(FullTextSearchQuery)` 的 docstring 明确：「The results will be returned in order of BM25 scores. This method is only valid on tables that have a full text search index.」——**BM25 是排序函数，不是布尔匹配**；没有索引的表调用它会失败。

LanceDB 还把 FTS 包装成 DataFusion 的表函数（UDTF）：`rust/lancedb/src/table/datafusion/udtf/fts.rs` 的 `FtsTableFunction` 实现 `TableFunctionImpl::call`，从 SQL 表达式里抽字符串参数，再经 `parse_fts_query` 解析成 `FullTextSearchQuery`。这让全文检索能写进 SQL（源码给出的 JSON 格式提示是 `{"match": {"column": "text", "terms": "query"}}`），并与 `WHERE` 子句一起被 DataFusion 优化——测试里直接打印 `EXPLAIN` 与 `EXPLAIN ANALYZE for FTS with WHERE clause`，说明**过滤下推到 FTS 扫描是真实存在的执行路径**。

## 怎么实现的

`FtsTableFunction` 的实现层级：

1. `TableResolver` trait 提供 `resolve_table(name, fts_query)`——**把表名解析成「可选带 FTS 查询」的 TableProvider**；
2. `call(&self, exprs: &[Expr])` 用 `extract_string_literal(expr, param_name)` 取参数，`parse_fts_query(json)` 反序列化；
3. `parse_fts_query` 用 `serde_json::from_str` 解析，失败时报「Invalid FTS query JSON: … Expected format: {"match": {"column": "text", "terms": "query"}}」；
4. 解析出的 `FullTextSearchQuery::new_query(query)` 交给 resolver，resolver 再 downcast 到 `BaseTableAdapter` 并应用 FTS 查询。

`to_json` / `from_json` 提供 FTS 查询对象的序列化往返，用于跨语言/跨进程传递：`to_json(query: &lance_index::scalar::inverted::query::FtsQuery)` 用 serde 序列化，失败包成 `Error::InvalidInput` 并附原文「Failed to serialize FTS query to JSON: …」；`from_json` 对称处理。

索引构建侧有多个真实边界（来自 `create_index.rs` 的 FTS 分支与测试）：

- `prepare_index` 对 FTS 调用 `resolve_lance_fts_field_path`，支持嵌套字段路径（测试 `test_create_index_nested_field_paths` 用 `Index::FTS` 建在 `payload.text` 上）；
- `with_position(true)` 开启位置信息，用于 **phrase query**（测试 `test_..._phrase` 明确「Create FTS index with position information for phrase queries」）；
- n-gram tokenizer 的默认 `min_ngram_length=3`（测试 `test_..._n-gram tokenizer` 注明）；
- ListElement 粒度要求字段路径有 List 层，否则报错；
- 建 FTS 索引时默认名用原始 column（含点），后缀 `_idx` 或 `_list_element_idx`。

查询侧，`full_text_search` 把 `FullTextSearchQuery` 放进 `QueryRequest.full_text_search`；执行时若同时有向量查询，`VectorQuery::execute_hybrid` 会把两路结果融合（见混合检索页）。过滤与 FTS 的组合有两种路径：SQL `WHERE` 走 UDTF 接口，Rust API 走 `only_if` + 查询计划里的 filter 下推。

## 关键取舍

**源码事实：** `rust/lancedb/src/index/scalar.rs`（436 行）两行重导出 `pub use lance_index::scalar::FullTextSearchQuery;` 与 `pub use lance_index::scalar::InvertedIndexParams as FtsIndexBuilder;`。`rust/lancedb/src/query.rs`（5563 行）的 `full_text_search` docstring「The results will be returned in order of BM25 scores. This method is only valid on tables that have a full text search index.」`rust/lancedb/src/table/datafusion/udtf/fts.rs`（1936 行）的 `FtsTableFunction` 实现 `TableFunctionImpl::call`，`parse_fts_query` 的错误原文「Invalid FTS query JSON: … Expected format: {"match": {"column": "text", "terms": "query"}}」，测试里出现 `EXPLAIN ANALYZE for FTS with WHERE clause`、`with_position(true)` 的注释「Create FTS index with position information for phrase queries」与「n-gram tokenizer (default min_ngram_length=3)」。`rust/lancedb/src/index.rs` 里 `IndexType::FTS` 别名 `INVERTED` / `Inverted`。

**架构推论：** 「全文检索直接复用 Lance 倒排索引」让 LanceDB 不必自研 BM25 实现，代价是行为细节（分词器、位置索引、短语查询）由 Lance 决定——**封装层要保持与底层实现的语义一致**。

**架构推论：** 「UDTF 接入 DataFusion」让 FTS 能写进 SQL 并与 `WHERE` 组合，执行计划可 `EXPLAIN ANALYZE`——**检索能力融入查询引擎，而不是旁路接口**。

**架构推论：** 「位置信息可选」是典型的存储/能力折中：phrase query 需要位置，但索引更大。

**架构推论：** 「序列化往返用于跨语言」说明多语言绑定（Python/Node/Java）共享同一查询表达，避免各语言各写一套 JSON 解析。

**而有一处主核明显更强：全文索引的状态与评分可观测。** 主核 `engine/db/src/modalities/ft/` 有 `bm25.c`、`ft_index_view.c`、`ft_scan.c`，把 BM25 与索引视图做成内核模态；PG 的 `EXPLAIN ANALYZE` 能展示全文扫描的实际行数。LanceDB 的 BM25 分数在结果列里，但没有「索引分词器配置/词表规模/命中统计」的系统视图。

对 agent 工程最直接的价值有五条。其一，**「复用成熟检索实现」**：全文检索不必自研 BM25。其二，**「检索融入查询引擎」**：agent 的文本检索要能与结构化过滤组合并进入执行计划。其三，**「位置信息按需开启」**：phrase query 与索引体积要权衡。其四，**「查询表达可序列化」**：跨语言/跨进程共享同一表达。其五，**「索引状态与评分可观测」**：agent 要能解释「为什么这条排前面」。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/index/scalar.rs` | `FtsIndexBuilder` / `InvertedIndexParams` | 倒排索引参数（Lance 重导出） |
| `rust/lancedb/src/index/scalar.rs` | `FullTextSearchQuery` | 全文查询对象（重导出） |
| `rust/lancedb/src/table/datafusion/udtf/fts.rs` | `FtsTableFunction` | DataFusion UDTF 接入 |
| `rust/lancedb/src/table/datafusion/udtf/fts.rs` | `parse_fts_query` / `to_json` / `from_json` | 查询 JSON 往返 |
| `rust/lancedb/src/query.rs` | `full_text_search` / `BM25` | BM25 排序的全文检索入口 |
| `rust/lancedb/src/index.rs` | `IndexType::FTS` | 索引类型别名 INVERTED |

## 参考

- [LanceDB 全文检索文档](https://docs.lancedb.com/guides/full-text-search)
- [LanceDB 源码：udtf/fts.rs](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/datafusion/udtf/fts.rs)
- [BM25 论文](https://www.opensirf.info/people/robertson/docs/1994-SIGIR-BM25.pdf)
- [Apache DataFusion UDTF 文档](https://arrow.apache.org/datafusion/user-guide/sql/udtf.html)

## 与主核 / AI 的关系

LanceDB 的全文检索与主核（多模态数据库内核 `engine/db/`）在「**文本检索如何成为内核能力而非外挂**」这个问题上同构。

**「`FtsTableFunction` 作为 UDTF」在主核里有精确对应：全文检索模态与 SQL 集成。** `engine/db/src/modalities/ft/` 下有 `bm25.c`（评分）、`ft_index_view.c`（索引视图）、`ft_scan.c`（扫描）与 `tokenizer.c`，与 PG 的 `tsvector` / `tsquery` 一样把全文检索纳入 SQL 执行——**LanceDB 通过 DataFusion UDTF 达到同样的融合效果**。

**「BM25 排序」在主核里有对应：`bm25.c` 的评分实现。** 两者都以词频/逆文档频率为基础给出相关性分数——**分数要作为一列返回，供上层融合**。

**「`to_json` / `from_json` 查询往返」在主核里有对应：`COPY` 与中立格式。** PG 的 `COPY` 用中立文本格式交换数据；LanceDB 用 JSON 交换查询表达——**跨边界要用稳定序列化格式**。

**「位置信息开启 phrase query」在主核里有对应：TOAST 式的按需存储。** PG 的 TOAST 为大值单独存储、行里留指针；LanceDB 的位置索引按需建立——**「额外信息按能力需求开启」是共同取舍**。

**「索引状态可观测」是主核更强的一处。** 主核有 `ft_index_view.c` 暴露索引视图，PG 有 `EXPLAIN ANALYZE` 展示全文扫描行数；LanceDB 的 FTS 配置与命中统计缺少系统视图。

对 agent 工程最直接的价值有五条。其一，**「复用成熟检索实现」**：不自研 BM25。其二，**「检索融入查询引擎」**：文本检索与结构化过滤可组合。其三，**「位置信息按需开启」**：权衡能力与体积。其四，**「查询表达可序列化」**：跨语言共享。其五，**「评分与索引状态可观测」**：能解释排序结果。**
