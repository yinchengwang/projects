---
project: weaviate
feature: aggregation-filters
title: 聚合与过滤器
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/aggregator/aggregator.go
    symbols: [Aggregator, Do, vectorIndex, propLenTracker]
  - path: entities/filters/filters.go
    symbols: [LocalFilter, Clause, Operator, Value]
---

<figure class="wiki-viz" data-viz="weaviate-e02-aggregation-filters" data-kind="flow-chart" data-title="e02-aggregation-filters"></figure>

## 一句话职责

把 where 过滤器/向量搜索命中的 docID 集合交给聚合器，按属性类型做统计并合并结果，支持 grouped/unfiltered/filtered/hybrid 四种模式。

## 机制是什么

`adapters/repos/db/aggregator/aggregator.go`（188 行）的 `Aggregator` 是 shard 级聚合入口，持有 `store`、`params aggregation.Params`、`propIndices`（geo 过滤）、`classSearcher`（引用过滤）、`vectorIndex`、`propLenTracker`（BM25 属性长度）、`bitmapFactory`、`modules`、`defaultLimit` 等。它自己定义了 `vectorIndex` / `vectorIndexMulti` 两个最小接口（`SearchByVector` / `SearchByVectorDistance` 与多向量版），**聚合器只依赖这两个能力，不绑定 HNSW/Flat 实现**。

`Do(ctx)`（139 行）是清晰的三路分派：

```go
if a.params.GroupBy != nil { return newGroupedAggregator(a).Do(ctx) }
isVectorEmpty, err := dto.IsVectorEmpty(a.params.SearchVector)
if a.params.Filters != nil || !isVectorEmpty || a.params.Hybrid != nil {
    return newFilteredAggregator(a).Do(ctx)
}
return newUnfilteredAggregator(a).Do(ctx)
```

`aggTypeOfProperty`（156 行）按 schema 数据类型决定聚合方式：`Int/Number(Array)` → Numerical，`Boolean(Array)` → Boolean，`Text(Array)` → Text，`Date(Array)` → Date，引用类型 → Reference；`GeoCoordinates` / `PhoneNumber` 明确报错「can't be aggregated」——**类型系统拒绝不可聚合属性**。

`entities/filters/filters.go`（170 行）定义过滤表达：`Operator`（`OnValue()`/`Name()`/`IsContains()`）、`LocalFilter{Clause, Filters, Operator}`、`Clause{Path, Operator, Value, ValueType}`、`Value{Type, Value}`，以及 `GeoRange`。过滤器先转成 allowList（`helpers.AllowList`），再驱动倒排/位图索引取 docID 集合。

## 怎么实现的

`filtered.go` 的 `filteredAggregator.Do`（38 行）再分两路：有 `Hybrid` 走 `hybrid()`，否则 `filtered()`。

`hybrid()`（46 行）注释很关键：「Both legs need the allow list: fusion unions their results without intersecting them, so an unfiltered leg contributes objects the filter excludes」——**融合是并集，所以必须在两路都施加过滤**。它构造 sparse/dense 两个闭包（sparse 走 `bm25Objects`，dense 走 `objectVectorSearch`），调 `hybrid.Search` 复用与查询路径相同的融合逻辑，再把结果 docID 交给 `prepareResult`。

`filtered()`（99 行）先 `buildAllowList`，若有 SearchVector 则 `vectorSearch(ctx, allowList, searchVector)` 得候选，否则走倒排过滤；最终都汇到 `prepareResult(ctx, ids)` 逐属性统计。

`propLenTracker`（`JsonShardMetaData`）被传给 BM25Searcher 供 hybrid 腿使用；`tokResolver`/`bucketPinResolver` 保持与全文检索一致的迁移语义。grouped/unfiltered 等实现分布在 `grouped.go` / `unfiltered.go` / `numerical.go` / `text.go` / `date.go` / `boolean.go` 等文件，`shard_combiner.go` 负责跨 shard 合并。

## 关键取舍

**源码事实：** `adapters/repos/db/aggregator/aggregator.go`（188 行）`Do` 三路分派 GroupBy / filtered / unfiltered，`aggTypeOfProperty` 对 `GeoCoordinates`/`PhoneNumber` 返回「can't be aggregated」。`adapters/repos/db/aggregator/filtered.go`（463 行）`hybrid()` 注释「fusion unions their results without intersecting them, so an unfiltered leg contributes objects the filter excludes」。聚合器定义 `vectorIndex`/`vectorIndexMulti` 最小接口，`New` 接收 `propLenTracker`/`modules`/`defaultLimit` 等完整依赖。`entities/filters/filters.go`（170 行）`Operator` 有 `OnValue()`/`IsContains()` 方法。

**架构推论：** 「按类型分派聚合算法」让数值用 sum/min/max、文本用频次统计，代价是新增类型要改 switch。

**架构推论：** 「过滤在融合前施加」修正了并集语义导致的越权结果——**这是正确的过滤下推位置**。

**架构推论：** 「最小 vectorIndex 接口」让聚合不依赖具体索引实现，代价是接口要随索引能力演进（多向量版另开接口）。

**架构推论：** 「拒绝不可聚合类型」把语义限制前置到类型系统，优于运行期返回空值。

**而有一处主核明显更强：聚合执行计划与统计可查询。** PG 有 `EXPLAIN ANALYZE` 展示 Aggregate 节点、`pg_statistic` 支撑估算；Weaviate 的聚合路径选择只在代码分派里，没有执行视图。

对 agent 的五条启示：其一，统计按类型分派算法；其二，过滤要在融合前下推；其三，依赖最小接口便于替换；其四，不支持的类型显式报错；其五，聚合执行路径要可解释。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/repos/db/aggregator/aggregator.go` | `Aggregator` | shard 级聚合器 |
| `adapters/repos/db/aggregator/aggregator.go` | `Do` | grouped/filtered/unfiltered 三路分派 |
| `adapters/repos/db/aggregator/aggregator.go` | `vectorIndex` | 聚合依赖的最小向量接口 |
| `adapters/repos/db/aggregator/aggregator.go` | `propLenTracker` | 聚合里的 BM25 长度统计 |
| `entities/filters/filters.go` | `LocalFilter` | 本地过滤树 |
| `entities/filters/filters.go` | `Clause` | 过滤子句（Path/Op/Value） |
| `entities/filters/filters.go` | `Operator` | 比较操作符 |
| `entities/filters/filters.go` | `Value` | 过滤值 |

## 参考

- [Weaviate 源码：adapters/repos/db/aggregator/aggregator.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/aggregator/aggregator.go)
- [Weaviate 源码：adapters/repos/db/aggregator/filtered.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/aggregator/filtered.go)
- [Weaviate 文档：Aggregations](https://docs.weaviate.io/weaviate/graphql/aggregations)
- [PostgreSQL Aggregate 文档](https://www.postgresql.org/docs/current/sql-expressions.html#SQL-SYNTAX-AGGREGATES)

## 与主核 / AI 的关系

聚合与过滤器与主核（多模态数据库内核 `engine/db/`）在「**候选集如何变成统计结果**」这个问题上同构。

**其一，filtered/unfiltered vs Seq Scan vs Index Scan。** `Do` 的过滤分派对应 planner 按谓词选扫描方式，代价模型不同。

**其二，allowList vs Bitmap Index Scan。** 过滤先生成 allowList docID 集合，对应 PG 的 Bitmap Heap Scan。

**其三，按类型聚合 vs 聚合函数重载。** `aggTypeOfProperty` 按 schema 数据类型选算法，对应 PG 的 `avg(int)`/`avg(float)` 函数重载。

**其四，过滤下推 vs WHERE 谓词下推。** hybrid 两路都施加 allowList 对应 PG 把 WHERE 下推到 Append 的每个子计划。

**其五，shard_combiner vs Partial Aggregate + Finalize Aggregate。** 跨 shard 合并对应 PG 的 `Partial Aggregate`/`Finalize Aggregate` 两阶段。

**而有一处主核明显更强：聚合执行计划可查询。** PG 的 `EXPLAIN ANALYZE` 展示 Aggregate 节点与行数；Weaviate 的聚合路径只在代码分派里。

对 agent 的五条启示：其一，统计按类型分派算法；其二，过滤在融合前下推；其三，依赖最小接口；其四，不支持类型显式报错；其五，聚合路径可解释。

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
