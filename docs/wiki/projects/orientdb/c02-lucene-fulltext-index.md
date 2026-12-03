---
project: orientdb
feature: lucene-fulltext-index
title: Lucene 全文索引与事务增量
page_type: feature
schema_version: 1
refs:
  - path: lucene/src/main/java/com/orientechnologies/lucene/engine/OLuceneFullTextIndexEngine.java
    symbols: [OLuceneFullTextIndexEngine, createIndexWriter, buildDocument, getResults, hasRangeQuerySupport, validatedPut, put, get, remove]
  - path: lucene/src/main/java/com/orientechnologies/lucene/tx/OLuceneTxChanges.java
    symbols: [OLuceneTxChanges, numDocs, getDeletedDocs, isDeleted, isUpdated, deletedDocs, searcher]
  - path: lucene/src/main/java/com/orientechnologies/lucene/builder/OLuceneQueryBuilder.java
    symbols: [OLuceneQueryBuilder, constructQueryString, buildQuery, prepareParseError, query]
---
## 一句话职责

把文档字段交给 Lucene 建全文索引并提供事务内可见的增量变更：`OLuceneFullTextIndexEngine` 管索引写入与查询，`OLuceneTxChanges` 保存未提交的 put/remove，`OLuceneQueryBuilder` 把 OrientDB 条件翻译成 Lucene Query；不负责 SBTree 键序、SQL 解析与 WAL 格式。

## 机制是什么

Lucene 模块是 OrientDB 的可插拔全文索引实现。`OLuceneFullTextIndexEngine` 实现索引引擎接口，方法覆盖 `init`、`createIndexWriter`、`put`/`validatedPut`、`get`、`remove`、`getResults`、`buildDocument`、`buildQuery`、`hasRangeQuerySupport`、`updateUniqueIndexVersion`。`createIndexWriter` 说明它持有 Lucene `IndexWriter`；`buildDocument` 把 OrientDB 记录转成 Lucene `Document`；`buildQuery` 与 `getResults` 完成查词到结果集的闭环。

最有特点的是事务增量层 `OLuceneTxChanges`。它是一个接口：`put(Object key, OIdentifiable value, Document doc)`、`remove(Object key, OIdentifiable value)`、`searcher()`、`numDocs()`、`getDeletedDocs()`、`isDeleted(...)`、`isUpdated(...)`、`deletedDocs(Query query)`。默认方法多为 0 或空集，具体实现（SingleRid/MultiRid）才维护真实变更。这意味着事务内的全文查询是在 Lucene 已提交索引之上叠加一层「逻辑删除/新增文档」的视图，而不是每次写都立刻提交 Lucene 索引。

`OLuceneQueryBuilder` 负责把文本条件变成 Lucene 查询：`constructQueryString` 拼查询串，`buildQuery` 产出 Query，`prepareParseError` 处理解析失败，`query` 是入口。它让 `CONTAINSTEXT` 之类的 OrientDB 算子能走 Lucene 的打分与语法。

## 怎么实现的

`OLuceneFullTextIndexEngine.put` 与 `validatedPut` 的区别对应普通索引写入与唯一性校验写入；`updateUniqueIndexVersion` 与 SBTree 引擎的对应方法同构，说明全文索引也参与唯一性版本控制。`hasRangeQuerySupport` 返回是否支持范围查询——全文索引通常只对词项有意义，这个方法让上层规划器知道不要给它下发纯范围扫描。

`getResults` 把 Lucene 的命中文档转回 `OIdentifiable`（RID），完成「词项→记录」的映射。`buildDocument` 决定哪些字段被索引、如何分词与存储，是全文索引语义的核心。

事务增量的关键在 `isDeleted`/`isUpdated`：查询时在 Lucene 层拿到候选文档后，再用这两个方法过滤掉事务内已删除或已被更新的旧文档，并把 `numDocs`/`deletedDocs` 计入计数，从而让同一事务的读看到自己的写。`searcher()` 返回 Lucene `IndexSearcher`，让增量层能在同一个 searcher 上做二次查询。

这套设计的代价是：Lucene 索引提交与 OrientDB 事务提交不是同一时刻，需要事务层保证增量视图在提交时被正确刷入主索引。

## 关键取舍

**源码事实：** `OLuceneFullTextIndexEngine` 有 `createIndexWriter`、`buildDocument`、`getResults`、`buildQuery`、`hasRangeQuerySupport`、`validatedPut`、`updateUniqueIndexVersion`；`OLuceneTxChanges` 定义 `put`/`remove`/`searcher`/`numDocs`/`getDeletedDocs`/`isDeleted`/`isUpdated`/`deletedDocs`，默认实现返回 0 或空集；`OLuceneQueryBuilder` 有 `constructQueryString`/`buildQuery`/`prepareParseError`/`query`。

**架构推论：** 事务增量视图让全文索引无需每次写都提交 Lucene，换取批量提交能力；代价是读路径要叠加两层过滤。

**架构推论：** 把 OrientDB 条件翻译成 Lucene Query，使 SQL 前端无需知道 Lucene 语法，索引插件自己负责适配。

**架构推论：** `hasRangeQuerySupport` 让规划器按索引能力下发算子，避免把不合适的查询塞给全文引擎。

**而有一处主核明显更强：** 主核 `engine/db/` 的向量与 B-tree 模态统一走事务与 WAL，索引与日志的时序有单一来源；OrientDB 的 Lucene 提交与 WAL 分属两套机制，事务可见性靠 `OLuceneTxChanges` 补丁式叠加。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lucene/src/main/java/com/orientechnologies/lucene/engine/OLuceneFullTextIndexEngine.java` | `OLuceneFullTextIndexEngine` | 全文索引引擎 |
| `lucene/src/main/java/com/orientechnologies/lucene/engine/OLuceneFullTextIndexEngine.java` | `createIndexWriter` / `buildDocument` / `getResults` | 写入、建文档、回 RID |
| `lucene/src/main/java/com/orientechnologies/lucene/engine/OLuceneFullTextIndexEngine.java` | `validatedPut` / `updateUniqueIndexVersion` / `hasRangeQuerySupport` | 唯一性与能力声明 |
| `lucene/src/main/java/com/orientechnologies/lucene/tx/OLuceneTxChanges.java` | `OLuceneTxChanges` | 事务内增量变更接口 |
| `lucene/src/main/java/com/orientechnologies/lucene/tx/OLuceneTxChanges.java` | `isDeleted` / `isUpdated` / `deletedDocs` / `searcher` | 读时过滤与搜索入口 |
| `lucene/src/main/java/com/orientechnologies/lucene/builder/OLuceneQueryBuilder.java` | `OLuceneQueryBuilder` | 条件到 Lucene Query |
| `lucene/src/main/java/com/orientechnologies/lucene/builder/OLuceneQueryBuilder.java` | `constructQueryString` / `buildQuery` / `prepareParseError` | 查询串拼装与错误归一 |

## 参考

- [Apache Lucene 官方文档](https://lucene.apache.org/core/documentation.html)
- [OrientDB 全文索引文档](https://orientdb.com/docs/3.2/sql/FullTextIndex)
- [Elasticsearch translog 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-translog.html)
- [PostgreSQL 全文搜索文档](https://www.postgresql.org/docs/current/textsearch.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的索引模态与事务分层，本机制给出五条 agent 工程启示。

**其一，索引插件要声明能力。** `hasRangeQuerySupport` 让规划器按能力下发算子；agent 的工具注册也应声明能力标签，路由器才知道什么能委派。

**其二，事务内读写用叠加视图。** `OLuceneTxChanges` 在未提交变更上叠加过滤，让读看到自己的写；agent 的草稿状态同理应在提交前对读可见。

**其三，第三方索引的提交时点要显式管理。** Lucene 提交与 WAL 分离是共识风险；agent 接外部服务时同样要定义「什么时候算落盘」。

**其四，条件翻译要收敛在一处。** `OLuceneQueryBuilder` 把 OrientDB 条件变成 Lucene Query；agent 的工具参数适配层也应集中，避免每个工具各自解析用户意图。

**其五，默认方法给最小实现。** `OLuceneTxChanges` 的 `numDocs`/`getDeletedDocs` 返回空，让简单实现零成本；agent 的接口设计也应提供安全默认。

**而有一处主核明显更强：** 主核所有模态共享单一事务与 WAL 时间线，OrientDB 的全文索引靠事务增量层补丁式对齐——agent 系统接多个外部索引时，应优先统一提交协议而不是逐个打补丁。
