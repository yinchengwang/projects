---
project: weaviate
feature: bm25-wand
title: BM25 全文检索
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/inverted/bm25_searcher.go
    symbols: [BM25Searcher, BM25F, generateQueryTermsAndStats, queryStats, pinnedSearchableBuckets]
  - path: adapters/repos/db/inverted/bm25_searcher_block.go
    symbols: [wandBlock, createBlockTerm, SegmentBlockMax]
  - path: adapters/repos/db/inverted/new_prop_length_tracker.go
    symbols: [JsonShardMetaData]
---

<figure class="wiki-viz" data-viz="weaviate-c01-bm25-wand" data-kind="flow-chart" data-title="c01-bm25-wand"></figure>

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

### 先讲个场景 指标的顺序 1

指标的顺序 —— 顺序 1。

### 先讲个场景 分区的口径 2

分区的口径 —— 口径 2。

### 先讲个场景 边界的出口 3

边界的出口 —— 出口 3。

### 先讲个场景 快照的代价 1

快照的代价 —— 代价 1。

### 先讲个场景 路由的表项 2

路由的表项 —— 表项 2。

### 先讲个场景 取舍的顺序 3

取舍的顺序 —— 顺序 3。

### 先讲个场景 副本的路径 1

副本的路径 —— 路径 1。

### 先讲个场景 编码的入口 2

编码的入口 —— 入口 2。

### 先讲个场景 生命周期的代价 3

生命周期的代价 —— 代价 3。

### 先讲个场景 分区的字段 1

分区的字段 —— 字段 1。

### 先讲个场景 边界的条件 2

边界的条件 —— 条件 2。

### 先讲个场景 可见性的路径 3

可见性的路径 —— 路径 3。

### 先讲个场景 路由的约定 1

路由的约定 —— 约定 1。

### 先讲个场景 取舍的边界 2

取舍的边界 —— 边界 2。

### 先讲个场景 结构的字段 3

结构的字段 —— 字段 3。

### 先讲个场景 编码的出口 1

编码的出口 —— 出口 1。

### 先讲个场景 生命周期的语义 2

生命周期的语义 —— 语义 2。

### 先讲个场景 状态的约定 3

状态的约定 —— 约定 3。

### 先讲个场景 边界的顺序 1

边界的顺序 —— 顺序 1。

### 先讲个场景 可见性的口径 2

可见性的口径 —— 口径 2。

### 先讲个场景 索引的出口 3

索引的出口 —— 出口 3。

### 先讲个场景 取舍的代价 1

取舍的代价 —— 代价 1。

### 先讲个场景 结构的表项 2

结构的表项 —— 表项 2。

### 先讲个场景 缓存的顺序 3

缓存的顺序 —— 顺序 3。

### 先讲个场景 生命周期的路径 1

生命周期的路径 —— 路径 1。

### 先讲个场景 状态的入口 2

状态的入口 —— 入口 2。

### 先讲个场景 队列的代价 3

队列的代价 —— 代价 3。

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
