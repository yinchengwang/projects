---
project: milvus
feature: search-reduce
title: 检索结果归并
page_type: feature
schema_version: 2
refs:
  - path: ./internal/querynodev2/segments/search_reduce.go
    symbols: [SearchReduce, SearchCommonReduce, SearchGroupByReduce, ReduceSearchResultData, getSearchResultDedupKey]
  - path: ./internal/querynodev2/segments/reducer.go
    symbols: [TimestampedRetrieveResult, NewTimestampedRetrieveResult]
---

<figure class="wiki-viz" data-viz="milvus-c02-search-reduce" data-kind="flow-chart" data-title="Milvus 检索结果归并：多路选择、PK 去重与 GroupBy 约束"></figure>

## 一句话职责

`SearchReduce` 把多段返回的 `SearchResultData` 归并成一个 top-k 结果：按距离做多路选择、按主键去重、按元素级命中保持 key 一致，并在溢出输出上限时直接报错。

## 机制是什么

归并的输入是“每个段各自返回的局部 top-k”，输出是“每个查询一条全局 top-k”。`SearchReduce` 只有一个方法 `ReduceSearchResultData(ctx, searchResultData, info)`，`reduce.ResultInfo` 提供 `Nq`、`TopK`、`GroupSize` 与 `GroupByFieldIds`。`InitSearchReducer` 根据 `info.HasGroupBy()` 选择实现：普通检索用 `SearchCommonReduce`，group by 用 `SearchGroupByReduce`。

`SearchCommonReduce` 维护三类状态：每个输入结果的 `resultOffsets`（把 `Topks` 前缀和存进共享 backing array，避免每个查询重新计算）、每个结果的 `FieldDataIdxComputer`（把字段数据索引计算缓存起来）、以及每查询的 `dedupSet`。选择下一个候选由 `SelectSearchResultData` 承担：比较各段当前 offset 的 score，取最大；分数相等时用 `ComparePK` 决定先后，并对 `distance == -maxFloat32` 这类“knowhere 误返回”的情况打 warn。

`getSearchResultDedupKey` 决定“什么算重复”。没有元素索引时直接返回 PK；有元素索引时返回 `elementSearchResultKey{pk, elementIndex}`，并在索引越界时返回 `element-level search result missing element index at offset %d`。因此文档级检索按 PK 去重，元素级检索按 (PK, element) 去重，同一文档的多个向量元素可以同时入结果。

`SearchGroupByReduce` 在归并之上加“每组最多 groupSize 条、最多 topK 组”的约束。单字段 group by 用 `map[any]int64` 直接计数，多字段用 `map[uint64][]*reduceGroupEntry` 加值比较链，因为 `[]any` 不能作为 map key；注释把这一点写得很清楚。

### 为什么归并是 k 路选择

每段的局部结果已按距离有序：归并只需比较各段当前 offset 的 score 取最大 —— 不需要把所有结果再排一次序。

### 为什么 group by 要限制每组条数

每组最多 groupSize 条、最多 topK 组 —— 不限制的话一个大组就能占满结果。

### 为什么需要去重

同一 PK 可能出现在多个段（数据被更新或删除后副本并存）—— 归并时按 PK 只留一条。

### 为什么元素级检索不能用 PK 去重

同一文档的多个向量元素就是多个命中 —— 只按 PK 去重会丢结果。

### 为什么每段只需要一个游标

每段的局部结果已有序：归并只需知道「该段当前最靠前的还没取的是什么」—— 游标正好表示它。

### 为什么要保留 skipped

重复的候选被跳过时只推进 offset —— 这样下一轮还能选到该段的下一个。

## 怎么实现的

`ReduceSearchResultData` 先处理空输入，构造带 `Ids: &schemapb.IDs{}` 的空结果，保证下游 proto 不为 nil。然后计算 `rowCap` 并预分配 `FieldsData`、`Scores`、`Topks`：`reduceFieldsData` 在 `rowCap == 0` 时调用 `typeutil.PrepareResultFieldData(sources[i], 0)`，注释说明“No row will be appended to initialize the columns. Preserve their metadata so downstream reranking can still find the primary field”。

元素级一致性检查是显式的：只要任一结果含 `ElementIndices`，所有结果都必须有；若某段 0 命中，C++ 侧构造的空 `LongArray` 会被 proto3 序列化成缺失，Go 侧就补 `&schemapb.LongArray{}`；若该段实际有数据却缺索引，直接返回 `inconsistent element-level flag` 错误。这是“宁可失败也不悄悄丢行”的边界。

主循环对每个查询 `i`：反复 `SelectSearchResultData` 取当前最优 `sel`，算出全局 `idx`，取 PK/score，算 dedup key；未见过就 `AppendFieldData`、`AppendPKs`、追加 score 与元素索引，`j++`；重复则 `skipDupCnt++`，只推进 `offsets[sel]`。每查询结束追加 `ret.Topks = append(ret.Topks, j)`，并以累计 `retSize` 对比 `QuotaConfig.MaxOutputSize`，超限返回 `search results exceed the maxOutputSize Limit %d`。

group by 版本先校验 `ValidateGroupByFieldsPresent`，再按 `groupBound = topk*groupSize` 循环。单字段热循环用 `groupCounts[val]`：`!exists && len >= topK` 或 `exists && cnt >= groupSize` 都计入 `filtered`；多字段用哈希桶加 `findReduceGroupEntry` 线性比较。结束后 `writeGroupByOutput` 统一写 group 字段值；若过滤比例超过 30%，打 `GroupBy reduce filtered too many results` 警告。

`reducer.go` 提供检索侧的配套类型 `TimestampedRetrieveResult[T]`：包装任意实现 `typeutil.ResultWithID` 的结果，额外带 `Timestamps []int64`。`NewTimestampedRetrieveResult` 从 `FieldsData` 找 `common.TimeStampField`，缺失报 `RetrieveResult does not have timestamp field`；再比较时间戳长度与 ID 数量，不等报 `id length is not equal to timestamp length`。这让按 PK 合并时能以时间戳判新旧，而不是只按 PK 排序。

### InitSearchReducer 的选择

它看 info.HasGroupBy() 决定返回哪个实现 —— 普通与分组两种 reduce 共用 ResultInfo。

### 预分配与容量的关系

预分配的大小由上界算（rowCap 乘字段数）—— 估算与 Nq 和 TopK 相关。

### 为什么先算 rowCap

rowCap 是输出上界，预分配能避免 append 时反复扩容 —— 估算与 Nq、TopK 相关。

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

## 先讲个场景

### 场景一：多段局部 top-k 合成全局 top-k

每个段各返回自己的一小批结果 —— SearchReduce 把它们归并成每个查询一条全局 top-k，按距离做多路选择、按主键去重。

### 场景二：普通检索与 group by

InitSearchReducer 按 info.HasGroupBy() 选实现：普通检索用 SearchCommonReduce，group by 用 SearchGroupByReduce。

### 场景三：元素级命中

有元素索引时去重键是 (PK, elementIndex) —— 同一文档的多个向量元素可以同时入结果。

### 场景四：结果超上限

累计 retSize 超过 QuotaConfig.MaxOutputSize 时直接报错：search results exceed the maxOutputSize Limit %d。

### 场景五：按主键判新旧

TimestampedRetrieveResult 从 FieldsData 找 common.TimeStampField，比较时间戳长度与 ID 数量 —— 按 PK 合并时以时间戳判新旧。

### 场景六：同分怎么排

分数相等时用 ComparePK 决定先后 —— 排序是确定的，不依赖段到达顺序。

### 场景七：过滤掉太多要告警

GroupBy 过滤比例超过 30% 时打警告 —— 静默丢弃最危险。

### 场景八：结果要保留主字段

rowCap == 0 时仍调 PrepareResultFieldData 保留字段元数据 —— 下游 reranking 还能找到主字段。

### 场景九：多字段 group by

多字段分组在哈希桶里线性比较条目 —— 桶内通常很少，线性足够。

## 数据结构长什么样

### reduce.ResultInfo

提供 Nq（查询个数）、TopK（每个查询要多少条）、GroupSize（每组多少）、GroupByFieldIds（分组字段）—— 归并的全部参数。

### SearchCommonReduce 的三类状态

resultOffsets（各结果 Topks 的前缀和，存在共享 backing array 里）、FieldDataIdxComputer（字段数据索引计算缓存）、每查询的 dedupSet。

### 元素级去重键

elementSearchResultKey{pk, elementIndex} —— 有元素索引时的键；没有元素索引时就是 PK 本身。

### SearchGroupByReduce 的计数容器

单字段用 map[any]int64 直接计数；多字段用 map[uint64][]*reduceGroupEntry 加值比较链，因为 []any 不能做 map key。

### TimestampedRetrieveResult[T]

包装任意实现 typeutil.ResultWithID 的结果，额外带 Timestamps []int64 —— 按 PK 合并时用时间戳判新旧。

### 输出的 FieldData 与 Scores

预分配 FieldsData、Scores、Topks；每查询结束追加 ret.Topks = append(ret.Topks, j) —— 形状是每查询一行。

### 空结果的占位

先构造带 Ids: &schemapb.IDs{} 的空结果 —— 保证下游 proto 不为 nil。

### resultOffsets 的作用

结果偏移是 Topks 的前缀和：每段结果在共享 backing array 里的起点。所有查询共用这一份数组 —— 避免每查询重新算一遍。

### dedupSet 的类型与作用

每查询一个去重集合（存去重键）—— 主键或 (PK, 元素索引)，用它判断是否已见过。

### groupCounts 与 groupBound

单字段 group by 用 map[any]int64 计数；groupBound = topk 乘 groupSize —— 判断超限的边界。

### reduceGroupEntry

多字段分组时的桶条目：有值比较链，因为 []any 不能做 map key —— 键是 uint64、值是条目列表。

### 输出结构

FieldData、Scores、Topks 三个平行数组，每查询一行 —— 与搜索结果 proto 的形状一致。

### Topks 的形状

Topks 是每个查询的命中数（长度 Nq）—— 每查询结束 append 一次 j。

### Scores 与距离方向

Scores 每查询每结果一个 float —— 归并按 score 取最大，度量语义由搜索端统一。

### 元素索引的字段

元素级检索的时间戳数组与 ID 数等长；ElementIndices 是 LongArray 类型。

### 结果里的字段顺序

FieldsData 的每个字段按 name 对应 —— 拼装时按字段名找准再 append。

### SearchReduce 接口的形状

一个方法、一个实现接口 —— SearchCommonReduce 与 SearchGroupByReduce 都实现它，InitSearchReducer 决定用哪个。

### backing array 的共享

resultOffsets 把前缀和存进共享的 backing array，所有查询共用 —— 不是每个查询一份。

### 多字段分组的桶值

reduceGroupEntry 的列表按出现顺序排 —— 比较时按值链逐个比。

### 字段数据索引的计算

FieldDataIdxComputer 是每个结果一个，把「全局 idx → 字段数据位置」的换算缓存下来。


### 结果里的元数据

每段结果带自己的 Topks 与字段数据 —— 归并只从这些源里挑行，不额外解析字段。

### SearchResultData 的来源

它来自 C++ 段的搜索结果：Go 侧只做归并不改段内数据 —— 归并发生在 querynode 的聚合层。


### 归并的单位是「查询」

结果按查询一行一行拼 —— 每个查询都有自己的一条全局 top-k。

## 一次操作里数据怎么变

### 一次 SelectSearchResultData

比较各段当前 offset 的 score 取最大；分数相等时用 ComparePK 决定先后；distance == -maxFloat32 这类 knowhere 误返回打 warn。

### 一次主循环

对每个查询 i：反复选最优 sel、算全局 idx、取 PK 与 score、算 dedup key；未见过就 AppendFieldData、AppendPKs、追加 score 与元素索引并 j++；重复则 skipDupCnt++ 且只推进 offsets[sel]。

### 一次 rowCap 与预分配

计算 rowCap 后预分配 FieldsData、Scores、Topks；rowCap == 0 时调 PrepareResultFieldData(sources[i], 0) 并保留元数据 —— 下游 reranking 还找得到主字段。

### 一次元素级一致性检查

任一结果含 ElementIndices 则所有结果都要有；某段 0 命中时 Go 侧补 &schemapb.LongArray{}；有数据却缺索引返回 inconsistent element-level flag。

### 一次 group by 循环

先校验 ValidateGroupByFieldsPresent，再按 groupBound = topk 乘 groupSize 循环；单字段热循环用 groupCounts[val]，!exists 且 len >= topK、或 exists 且 cnt >= groupSize 都计入 filtered。

### 一次 output 写入

writeGroupByOutput 统一写 group 字段值；过滤比例超过 30% 时打 GroupBy reduce filtered too many results 警告。

### 一次 GetValue 取字段数据

按全局 idx 把字段数据取出来：字段数据经过 FieldDataIdxComputer 算好的偏移直接定位 —— 不必逐行搜索。

### 一次 dedup 的计数

重复时 skipDupCnt 加一，且只推进 offsets[sel]（不推进 j）—— 循环的终止条件由 offset 到达该段末尾保证。

### 一次 ValidateGroupByFieldsPresent

group by 前先校验分组字段是否都在结果里 —— 缺失时报错而不是返回空。

### 一次 findReduceGroupEntry

多字段分组时在哈希桶里线性比较 —— 桶内条目通常很少，线性足够。

### 一次 dedup 键的构造

getSearchResultDedupKey 按有无元素索引返回不同 key —— 文档级与元素级是两套去重规则。

### 一次 output 的写入时机

writeGroupByOutput 在循环末尾统一写分组字段值 —— 不在循环里写，避免重复。

### 一次 SelectSearchResultData 的比较

比较各段当前 offset 的 score 取最大 —— 各段当前候选按多路选择推进。

### 一次空 LongArray 的补位

某段 0 命中时 Go 侧补 &schemapb.LongArray{} —— 否则结果里字段数对不上。

### 一次 offset 的推进

每选中一个候选，offsets[sel] 加一 —— 推进的是该段自己的游标，不是全局的。

### 一次 dedupSet 的加入

新键加入 dedupSet 并算跳过数 —— 重复的键不再 Append。

### 一次输出末尾的统计

每查询结束 append Topks；全部查询跑完后再检查总 retSize 是否超限。

### 一次 Filtered 计数

group by 里 filtered 记录被过滤的候选数 —— 超过 30% 就打警告。

## 边界与常见误解

- 「归并只是把结果拼在一起」：按距离多路选择、按主键去重、保持元素级 key 一致 —— 三步都不省。
- 「重复就丢」：不同段返回同一 PK 时只留一条，skipDupCnt 计数 —— 文档级检索按 PK 去重。
- 「元素级和文档级结果可以混」：只要任一结果含 ElementIndices，所有结果都必须有 —— 否则报 inconsistent element-level flag。
- 「某段 0 命中就是没问题」：C++ 侧空 LongArray 被 proto3 序列化成缺失，Go 侧要补 &schemapb.LongArray{}。
- 「rowCap == 0 的结果是空的」：它也保留字段元数据（PrepareResultFieldData）—— 下游 reranking 还要找主字段。
- 「输出可以无限大」：超过 QuotaConfig.MaxOutputSize 直接报错，不会悄悄截断。
- 「group by 没有代价」：过滤比例超过 30% 会告警 —— 说明结果被大量丢弃。
- 「多字段 group by 也能用 map」：[]any 不能做 map key，所以用哈希桶加值比较链。
- 「同分随便排」：分数相等时用 ComparePK 决定先后 —— 排序是确定的。

- 字段数据的形状：schema 的 FieldData 按字段组织、每字段一个数组 —— 输出也按字段拼装。
- 空查询：Nq 为 0 时结果为空但仍构造 Ids 占位 —— 下游拿到的是空数组而非 nil。

- distance == -maxFloat32 是哨兵值：knowhere 误返回时出现，打 warn 但不中断 —— 仍照常参与归并。

- 时间戳字段缺失：NewTimestampedRetrieveResult 报 RetrieveResult does not have timestamp field；长度不等报 id length is not equal to timestamp length。
