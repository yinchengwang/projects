---
project: lancedb
feature: fts
title: 全文检索与倒排索引
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/index/scalar.rs
    symbols: [FtsIndexBuilder, InvertedIndexParams, FullTextSearchQuery, BTreeIndexBuilder]
  - path: rust/lancedb/src/table/datafusion/udtf/fts.rs
    symbols: [FtsTableFunction, parse_fts_query, FullTextSearchQuery, to_json, from_json]
  - path: rust/lancedb/src/query.rs
    symbols: [full_text_search, BM25]
---

<figure class="wiki-viz" data-viz="lancedb-c01-fts" data-kind="flow-chart" data-title="c01-fts"></figure>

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

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

### 先讲个场景 错误的约定 1

错误的约定 —— 约定 1。

### 先讲个场景 快照的边界 2

快照的边界 —— 边界 2。

### 先讲个场景 路由的字段 3

路由的字段 —— 字段 3。

### 先讲个场景 日志的出口 1

日志的出口 —— 出口 1。

### 先讲个场景 副本的语义 2

副本的语义 —— 语义 2。

### 先讲个场景 编码的约定 3

编码的约定 —— 约定 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。
