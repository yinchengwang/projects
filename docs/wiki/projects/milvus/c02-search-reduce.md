---
project: milvus
feature: search-reduce
title: 检索结果归并
page_type: feature
schema_version: 1
refs:
  - path: ./internal/querynodev2/segments/search_reduce.go
    symbols: [SearchReduce, SearchCommonReduce, SearchGroupByReduce, ReduceSearchResultData, getSearchResultDedupKey]
  - path: ./internal/querynodev2/segments/reducer.go
    symbols: [TimestampedRetrieveResult, NewTimestampedRetrieveResult]
---
## 一句话职责

`SearchReduce` 把多段返回的 `SearchResultData` 归并成一个 top-k 结果：按距离做多路选择、按主键去重、按元素级命中保持 key 一致，并在溢出输出上限时直接报错。

## 机制是什么

归并的输入是“每个段各自返回的局部 top-k”，输出是“每个查询一条全局 top-k”。`SearchReduce` 只有一个方法 `ReduceSearchResultData(ctx, searchResultData, info)`，`reduce.ResultInfo` 提供 `Nq`、`TopK`、`GroupSize` 与 `GroupByFieldIds`。`InitSearchReducer` 根据 `info.HasGroupBy()` 选择实现：普通检索用 `SearchCommonReduce`，group by 用 `SearchGroupByReduce`。

`SearchCommonReduce` 维护三类状态：每个输入结果的 `resultOffsets`（把 `Topks` 前缀和存进共享 backing array，避免每个查询重新计算）、每个结果的 `FieldDataIdxComputer`（把字段数据索引计算缓存起来）、以及每查询的 `dedupSet`。选择下一个候选由 `SelectSearchResultData` 承担：比较各段当前 offset 的 score，取最大；分数相等时用 `ComparePK` 决定先后，并对 `distance == -maxFloat32` 这类“knowhere 误返回”的情况打 warn。

`getSearchResultDedupKey` 决定“什么算重复”。没有元素索引时直接返回 PK；有元素索引时返回 `elementSearchResultKey{pk, elementIndex}`，并在索引越界时返回 `element-level search result missing element index at offset %d`。因此文档级检索按 PK 去重，元素级检索按 (PK, element) 去重，同一文档的多个向量元素可以同时入结果。

`SearchGroupByReduce` 在归并之上加“每组最多 groupSize 条、最多 topK 组”的约束。单字段 group by 用 `map[any]int64` 直接计数，多字段用 `map[uint64][]*reduceGroupEntry` 加值比较链，因为 `[]any` 不能作为 map key；注释把这一点写得很清楚。

## 怎么实现的

`ReduceSearchResultData` 先处理空输入，构造带 `Ids: &schemapb.IDs{}` 的空结果，保证下游 proto 不为 nil。然后计算 `rowCap` 并预分配 `FieldsData`、`Scores`、`Topks`：`reduceFieldsData` 在 `rowCap == 0` 时调用 `typeutil.PrepareResultFieldData(sources[i], 0)`，注释说明“No row will be appended to initialize the columns. Preserve their metadata so downstream reranking can still find the primary field”。

元素级一致性检查是显式的：只要任一结果含 `ElementIndices`，所有结果都必须有；若某段 0 命中，C++ 侧构造的空 `LongArray` 会被 proto3 序列化成缺失，Go 侧就补 `&schemapb.LongArray{}`；若该段实际有数据却缺索引，直接返回 `inconsistent element-level flag` 错误。这是“宁可失败也不悄悄丢行”的边界。

主循环对每个查询 `i`：反复 `SelectSearchResultData` 取当前最优 `sel`，算出全局 `idx`，取 PK/score，算 dedup key；未见过就 `AppendFieldData`、`AppendPKs`、追加 score 与元素索引，`j++`；重复则 `skipDupCnt++`，只推进 `offsets[sel]`。每查询结束追加 `ret.Topks = append(ret.Topks, j)`，并以累计 `retSize` 对比 `QuotaConfig.MaxOutputSize`，超限返回 `search results exceed the maxOutputSize Limit %d`。

group by 版本先校验 `ValidateGroupByFieldsPresent`，再按 `groupBound = topk*groupSize` 循环。单字段热循环用 `groupCounts[val]`：`!exists && len >= topK` 或 `exists && cnt >= groupSize` 都计入 `filtered`；多字段用哈希桶加 `findReduceGroupEntry` 线性比较。结束后 `writeGroupByOutput` 统一写 group 字段值；若过滤比例超过 30%，打 `GroupBy reduce filtered too many results` 警告。

`reducer.go` 提供检索侧的配套类型 `TimestampedRetrieveResult[T]`：包装任意实现 `typeutil.ResultWithID` 的结果，额外带 `Timestamps []int64`。`NewTimestampedRetrieveResult` 从 `FieldsData` 找 `common.TimeStampField`，缺失报 `RetrieveResult does not have timestamp field`；再比较时间戳长度与 ID 数量，不等报 `id length is not equal to timestamp length`。这让按 PK 合并时能以时间戳判新旧，而不是只按 PK 排序。

## 关键取舍

**源码事实：** `internal/querynodev2/segments/search_reduce.go`（522 行）的 `SelectSearchResultData` 在同分时用 `typeutil.ComparePK` 并在 `distance == maxDistance && sel == -1` 时打印“a bad distance is found”；`getSearchResultDedupKey` 原文为“element-level search result missing element index at offset %d”；group by 注释写“N=1 uses a typed Go map keyed by the raw value; N>=2 uses a uint64 hash map with values-equality chain (because []any is not a map key)”。`reducer.go`（53 行）的 `NewTimestampedRetrieveResult` 校验时间戳字段存在与长度一致。

**架构推论：**

- 多路选择 + 每段偏移让归并只需比较表头，复杂度与段数乘 top-k 相关，而不是重扫全部候选。
- 去重键包含 element index，使元素级检索语义正确；代价是结果多一个 `LongArray` 且必须全网一致。
- 预分配与共享 offset backing array 减少分配，但要求 `Topks` 长度不小于 `nq`，否则提前失败。
- group by 的两种键结构分别优化 N=1 与 N>1，避免为单字段也付出哈希链成本。

而有一处主核明显更强：`engine/db/` 的并行计划能用 `EXPLAIN ANALYZE` 报出每节点行数与耗时；这里的归并只记录 `skipDupCnt`/`filteredCount`，无法解释“哪一段贡献了多少行、为何被去重”。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/querynodev2/segments/search_reduce.go` | `SearchReduce` | 归并接口 |
| `internal/querynodev2/segments/search_reduce.go` | `SearchCommonReduce` | 普通 top-k 归并 |
| `internal/querynodev2/segments/search_reduce.go` | `SearchGroupByReduce` | 分组归并 |
| `internal/querynodev2/segments/search_reduce.go` | `getSearchResultDedupKey` | 构造去重键 |
| `internal/querynodev2/segments/reducer.go` | `TimestampedRetrieveResult` | 带时间戳的检索结果包装 |

## 参考

- [Milvus search reduce 源码](https://github.com/milvus-io/milvus/blob/master/internal/querynodev2/segments/search_reduce.go)
- [Milvus reducer 源码](https://github.com/milvus-io/milvus/blob/master/internal/querynodev2/segments/reducer.go)
- [Milvus 搜索结果归并说明](https://milvus.io/docs/search.md)

## 与主核 / AI 的关系

归并与 `engine/db/` 的并行 Hash Join / Merge Append 的 final merge 同一族：把多个子节点的有序结果合成一个有序流，并用确定性 tie-break。主核有 `EXPLAIN ANALYZE` 的每节点 actual rows，归并只统计总跳过数；主核的 MVCC 快照决定可见行，归并的去重键决定可见候选。

`TimestampedRetrieveResult` 对应主核按 `xmin/xmax` 判定版本新旧；这里用时间戳字段比较，缺字段或长度不齐即报错，类似 TOAST/系统列缺失时的硬失败。group by 的两种键结构类似主核对单列/多列分组的差异化实现。

给 agent 的启示：

1. 归并前先统一结构，元素级标记不一致就失败，不要静默降级。
2. 去重键要与查询语义一致，文档级和元素级不能共用 PK 键。
3. 用共享 backing array 与预分配控制高频路径的分配成本。
4. 对输出大小设硬上限，避免一次查询把内存打满。
5. 统计跳过/过滤比例，并对异常比例告警，补上可解释的归并视图。
