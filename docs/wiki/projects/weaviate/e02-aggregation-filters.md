---
project: weaviate
feature: aggregation-filters
title: 聚合与过滤器
page_type: feature
schema_version: 1
refs:
  - path: adapters/repos/db/aggregator/aggregator.go
    symbols: [Aggregator, Do, vectorIndex, propLenTracker]
  - path: entities/filters/filters.go
    symbols: [LocalFilter, Clause, Operator, Value]
---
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
