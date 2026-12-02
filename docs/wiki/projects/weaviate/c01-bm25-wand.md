---
project: weaviate
feature: bm25-wand
title: BM25 全文检索
page_type: feature
schema_version: 1
refs:
  - path: adapters/repos/db/inverted/bm25_searcher.go
    symbols: [BM25Searcher, BM25F, generateQueryTermsAndStats, queryStats, pinnedSearchableBuckets]
  - path: adapters/repos/db/inverted/bm25_searcher_block.go
    symbols: [wandBlock, createBlockTerm, SegmentBlockMax]
  - path: adapters/repos/db/inverted/new_prop_length_tracker.go
    symbols: [JsonShardMetaData]
---
## 一句话职责

对文本属性做 BM25F 打分：把查询按 tokenization 展开成词项，在 BlockMax WAND 与传统 WAND 两条路径间选择并取 TopK。

## 机制是什么

`adapters/repos/db/inverted/bm25_searcher.go`（996 行）的 `BM25Searcher` 持有 `config schema.BM25Config`（k1/b）、`store *lsmkv.Store`、`propLenTracker`、`stopwordProvider`、以及两个迁移相关 resolver：`tokResolver`（tokenization 覆盖）与 `bucketPinResolver`（「one consistent (tokenization, bucket) snapshot, pinned for the whole query」）。

`BM25F` 入口（160 行）：

1. 先检查每个 `keywordRanking.Properties` 必须 `PropertyHasSearchableIndex`，否则返回 `MissingSearchableIndexError`（注释「WEAVIATE-471」）；
2. 按 `os.Getenv("USE_BLOCKMAX_WAND") == "false"` 选择 `wand()` 或 `wandBlock()`——**环境变量是 TODO（注释「move this to the global config」）**；
3. 用 `AnnotateSlowQueryLog` 记 `kwd_filter_size` / `kwd_method` / `kwd_time`；
4. 两条路径都失败时 `errors.Wrap(err, method)`。

`queryStats` 结构的关键字段 `allBucketsAreInverted`：注释明确「false when any searched bucket is non-inverted, which forces the legacy WAND path instead of BlockMaxWAND」。`n` 是集合文档总数（BM25 的 N），来自 `objectsBucket.CountApproximate()`——**近似值，但 `terms.Idf` 会 clamp 保证不出现负 idf**。

`pinnedSearchableBuckets` 是 per-query 的：`byProp` map 与 `releases` 列表，`release()` 幂等且 nil-safe；生成失败时 defer 立即释放，成功时调用方负责释放。**注释说它「Per-query, never stored on the shared BM25Searcher」**——避免共享状态竞态。

## 怎么实现的

`generateQueryTermsAndStats`（241 行）两遍扫描：第一遍确定需要哪些 tokenization key（「avoids eagerly tokenizing the query for all possible tokenizations」），第二遍按属性组生成 `queryTermsByTokenization` / `duplicateBoostsByTokenization` / `propertyBoosts`，处理 `SearchOperatorAndCross` 的 `crossPropQueryTerms`（仅当所有属性 tokenization 一致时生效）。

`bm25_searcher_block.go`（584 行）的 `createBlockTerm` 为每个属性创建 `[][]*lsmkv.SegmentBlockMax`，`wandBlock` 在 block 粒度用 `SegmentBlockMax` 的上界剪枝；`combineResults` / `combineResultsForMultiProp` 处理多属性聚合（`aggregate func(float32,float32) float32`），`sortResultsByScore` / `sortResultsByExternalId` 双排序稳定输出。

`JsonShardMetaData`（`new_prop_length_tracker.go`）替代旧的 PropertyLengthTracker，注释说「fixes a bug and provides a simpler, easier to maintain implementation. The format is future-proofed」。结构 `ShardMetaData{BucketedData, SumData, CountData, ObjectCount}` 按 64 个 bucket 分桶统计属性长度，`PropertyMean` 供 BM25 的 averagePropLength，`dirty`/`unsynced` 区分「写到文件」与「fsync」——**只有 Close 做 fsync**。

## 关键取舍

**源码事实：** `adapters/repos/db/inverted/bm25_searcher.go`（996 行）`BM25F` 用 `USE_BLOCKMAX_WAND=="false"` 切路径（TODO 移到全局配置），`queryStats` 注释「allBucketsAreInverted is false...forces the legacy WAND path」，`n` 来自 `CountApproximate` 且「terms.Idf clamps so an undercount cannot yield a negative idf」。`pinnedSearchableBuckets` 注释「Per-query, never stored on the shared BM25Searcher」。`adapters/repos/db/inverted/new_prop_length_tracker.go` `MAX_BUCKETS=64`，注释「Only Close fsyncs」。

**架构推论：** 「双 WAND 路径」让新倒排格式可灰度，代价是两条路径都要维护、查询时要判断桶策略。

**架构推论：** 「近似 N + clamp」用少量精度换免全表计数，保证分数不为负。

**架构推论：** 「per-query pin」避免共享搜索器的竞态，代价是每次查询的分配与释放开销。

**架构推论：** 「分桶长度统计 + future-proof JSON」让统计文件可演进，代价是 fsync 只在 Close——**崩溃时统计可能落后**。

**而有一处主核明显更强：执行计划与统计可查询。** PG 有 `EXPLAIN ANALYZE` 显示实际行数、`pg_statistic` 保存直方图、`pg_class.reltuples` 提供近似 N；Weaviate 的 N 与 averagePropLength 只在内存 tracker，慢查询日志是唯一近似视图。

对 agent 的五条启示：其一，检索算法要有可回退的旧路径；其二，近似统计要 clamp 保证不变量；其三，查询状态禁止放共享对象；其四，全文打分依赖长度统计需持久化；其五，慢查询注解是最小可观测性。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/repos/db/inverted/bm25_searcher.go` | `BM25Searcher` | 全文搜索器 |
| `adapters/repos/db/inverted/bm25_searcher.go` | `BM25F` | BM25F 入口与双路径切换 |
| `adapters/repos/db/inverted/bm25_searcher.go` | `generateQueryTermsAndStats` | 词项/统计生成 |
| `adapters/repos/db/inverted/bm25_searcher.go` | `queryStats` | N/平均长度/桶兼容性 |
| `adapters/repos/db/inverted/bm25_searcher.go` | `pinnedSearchableBuckets` | per-query bucket 固定 |
| `adapters/repos/db/inverted/bm25_searcher_block.go` | `wandBlock` | BlockMax WAND 路径 |
| `adapters/repos/db/inverted/bm25_searcher_block.go` | `createBlockTerm` | 创建 SegmentBlockMax |
| `adapters/repos/db/inverted/bm25_searcher_block.go` | `SegmentBlockMax` | 块级上界剪枝 |
| `adapters/repos/db/inverted/new_prop_length_tracker.go` | `JsonShardMetaData` | 属性长度分桶统计 |

## 参考

- [Weaviate 源码：inverted/bm25_searcher.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/inverted/bm25_searcher.go)
- [Weaviate 源码：inverted/bm25_searcher_block.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/inverted/bm25_searcher_block.go)
- [BlockMax WAND 论文](https://www.cs.otago.ac.nz/homepages/andrew/papers/2016-2.pdf)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

BM25 搜索器与主核（多模态数据库内核 `engine/db/`）在「**统计信息驱动的近似检索**」这个问题上同构。

**其一，倒排桶 vs GIN 索引。** `StrategyInverted` 词项桶对应 PG 的 GIN tsvector 索引——**词→文档列表**的倒排结构。

**其二，平均属性长度 vs `pg_statistic`。** `JsonShardMetaData.PropertyMean` 对应 PG 的统计直方图，都是 planner/打分器的输入。

**其三，近似 N vs `reltuples`。** `CountApproximate()` 对应 PG 的 `pg_class.reltuples` 与 `ANALYZE` 采样估算。

**其四，双 WAND 路径 vs 算子回退。** `allBucketsAreInverted` 决定走 BlockMax 还是旧 WAND，对应 planner 按索引能力选择算子。

**其五，慢查询注解 vs `EXPLAIN ANALYZE`。** `AnnotateSlowQueryLog` 的 `kwd_method`/`kwd_time` 对应执行计划的实际耗时输出，但粒度更粗。

**而有一处主核明显更强：执行统计可查询。** PG 的 `pg_stat_user_tables`、`EXPLAIN (ANALYZE, BUFFERS)`、`pg_statistic` 提供可 SQL 查询的完整视图；Weaviate 只有慢查询日志。

对 agent 的五条启示：其一，检索算法留回退路径；其二，近似统计要 clamp；其三，查询状态不共享；其四，全文打分依赖持久统计；其五，提供慢查询注解。
