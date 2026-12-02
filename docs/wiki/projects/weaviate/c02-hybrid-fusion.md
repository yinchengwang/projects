---
project: weaviate
feature: hybrid-fusion
title: 混合检索与融合
page_type: feature
schema_version: 1
refs:
  - path: usecases/traverser/hybrid/searcher.go
    symbols: [Search, HybridCombiner, performFusion, Params, postProcFunc]
  - path: usecases/traverser/hybrid/hybrid_fusion.go
    symbols: [FusionRanked, FusionRelativeScore]
  - path: usecases/traverser/explorer_hybrid.go
    symbols: [sparseSearch, denseSearch]
---
## 一句话职责

并行发起 BM25 稀疏检索与向量稠密检索，用 RRF 或归一化分数融合成单一排序，并支持 autocut 与 MMR 后处理。

## 机制是什么

`usecases/traverser/hybrid/` 把混合检索做成**与底层索引解耦的融合层**。`searcher.go` 的包注释说：任何想用混合检索的包都要提供 `sparseSearchFunc` / `denseSearchFunc` 闭包，「The weights are used in calculating the final scores of the result set」；`postProcFunc` 对融合结果做后处理。

`Params`（32 行）聚合查询参数；`Search` 函数（77 行）把稀疏、稠密两路闭包、融合算法、权重、modules、schemaGetter、targetVector helper 全部接进来。关键点是**稀疏与稠密两路各跑各的，分数口径不同，融合前必须归一化**。

`explorer_hybrid.go` 的两条腿：

- `sparseSearch` 构造 `KeywordRanking{Type: "bm25"}`，清空 Group/GroupBy/Boost/Selection，把 limit 提到 `QueryHybridMaximumResults`（enforcedMin），把每路结果的 `Score` 存进 `SecondarySortValue`——**注释「The results will be used in the hybrid algorithm」**；
- `denseSearch` 把 offset 归零、limit 提到 maximum results，也清空 Group/Boost；`SecondarySortValue = 1 - sr.Dist`（距离转相似度）；调用时传 `time.Time{}` 注释「Pass zero time to disable time-based filtering during hybrid search」；`Selection (MMR)` 注释「runs once post-fusion; a per-leg ANN pass would be discarded by fusion」——**故意不在单路做 MMR**。

## 怎么实现的

`hybrid_fusion.go` 提供两种融合：

1. `FusionRanked`（22 行，RRF 风格）：按 result set 遍历，第 i 名得分 `weights[set] / (i+60)`（TODO「replace 60 with a class configured variable」）。用 `map[strfmt.UUID]*search.Result` 按文档 ID 合并，重复出现的文档累加分数并写 `explainScore`（「Document %v contributed %v to the score」）。**排序有三级 tie-break**：分数差 < 1e-14 时比 `SecondarySortValue`，还相等就比 `ID`——保证确定性。
2. `FusionRelativeScore`（93 行）：注释说「retains more information than ranked fusion and should result in better results」。对每路取最大/最小 `SecondarySortValue`，把分数归一化到 [0,1]（`[1,8,6,11] => [0,0.7,0.5,1]`），再按权重相加。

`HybridCombiner`（158 行）串起整个流程，`performFusion`（312 行）按 `fusionAlgorithm` 分派，`performAutocut`（325 行）做自动截断，`compressTasks` 类似思想在 queue 层也出现。`processSparseSearch` / `processDenseSearch` 把底层对象转成 `search.Result`。`decideSearchVector` 处理 nearText/nearVector 的输入向量来源。

## 关键取舍

**源码事实：** `usecases/traverser/hybrid/hybrid_fusion.go`（182 行）`FusionRanked` 用 `score := float32(weights[resultSetIndex] / float64(i+60))`（TODO 把 60 变成可配），排序有三级 tie-break（1e-14 容差 + SecondarySortValue + ID）；`FusionRelativeScore` 注释「retains more information than ranked fusion」。`usecases/traverser/explorer_hybrid.go`（598 行）`denseSearch` 注释「Selection (MMR) runs once post-fusion; a per-leg ANN pass would be discarded by fusion」，传 `time.Time{}` 禁用时间过滤。`searcher.go` 包注释定义 sparse/dense/postProc 三个闭包契约。

**架构推论：** 「融合层不依赖具体索引」让 BM25/HNSW 可独立替换，代价是分数口径必须靠 SecondarySortValue 统一。

**架构推论：** 「MMR 只在融合后做」避免单路昂贵的 MMR 被融合丢弃——**后处理要放在正确的层级**。

**架构推论：** 「三级 tie-break」保证相同分数下结果稳定，对分页与缓存很关键。

**架构推论：** 「60 是硬编码常数」是 RRF 的经验值，TODO 说明作者知道应该可配——**这是明确的技术债**。

**而有一处主核明显更强：并行执行可视化。** PG 有 `EXPLAIN ANALYZE` 展示 Parallel Hash Join 的每个 worker 行数与 loops；Weaviate 的两路检索耗时与融合权重只在慢查询注解里，缺少结构化执行视图。

对 agent 的五条启示：其一，多来源结果先归一化再融合；其二，后处理放在融合之后；其三，排序要有确定性 tie-break；其四，融合权重可配并留解释字段；其五，检索各路耗时可观测。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `usecases/traverser/hybrid/searcher.go` | `Search` | 混合检索主入口 |
| `usecases/traverser/hybrid/searcher.go` | `HybridCombiner` | 融合编排 |
| `usecases/traverser/hybrid/searcher.go` | `performFusion` | 融合算法分派 |
| `usecases/traverser/hybrid/searcher.go` | `Params` | 混合检索参数 |
| `usecases/traverser/hybrid/searcher.go` | `postProcFunc` | 后处理闭包契约 |
| `usecases/traverser/hybrid/hybrid_fusion.go` | `FusionRanked` | RRF 风格排名融合 |
| `usecases/traverser/hybrid/hybrid_fusion.go` | `FusionRelativeScore` | 归一化相对分数融合 |
| `usecases/traverser/explorer_hybrid.go` | `sparseSearch` | BM25 稀疏腿 |
| `usecases/traverser/explorer_hybrid.go` | `denseSearch` | 向量稠密腿 |

## 参考

- [Weaviate 源码：usecases/traverser/hybrid/hybrid_fusion.go](https://github.com/weaviate/weaviate/blob/main/usecases/traverser/hybrid/hybrid_fusion.go)
- [Weaviate 文档：Hybrid search](https://docs.weaviate.io/weaviate/search/hybrid)
- [Reciprocal Rank Fusion 论文](https://plg.uwaterloo.ca/~gvcormac/cormacseminar/pdf/ReciprocalRankFusion.pdf)
- [PostgreSQL 并行查询文档](https://www.postgresql.org/docs/current/parallel-query.html)

## 与主核 / AI 的关系

混合检索融合层与主核（多模态数据库内核 `engine/db/`）在「**多执行路径结果如何合并**」这个问题上同构。

**其一，双路检索 vs Bitmap Heap Scan + Index Scan。** sparse/dense 两路对应 PG  planner 对不同谓词选择不同扫描方式，最终合并到执行器。

**其二，归一化 vs `ORDER BY` 统一排序键。** `SecondarySortValue` 把 BM25 分数与 1-dist 统一，对应 SQL 用同一排序键合并多路结果。

**其三，RRF vs 并行 Append 节点。** `FusionRanked` 累加各路排名分，对应 PG 的 `Append`/`Merge Append` 合并子计划输出。

**其四，post-fusion MMR vs 顶层 `DISTINCT`/`LIMIT`。** MMR 只在融合后做，对应 SQL 的去重/限制放在 combinator 之上。

**其五，explainScore vs `EXPLAIN ANALYZE`。** 每路贡献写进 `explainScore`，对应执行计划的逐节点 cost/rows 输出。

**而有一处主核明显更强：并行执行可视化。** PG 的 `EXPLAIN (ANALYZE, VERBOSE)` 展示每个 worker 的行数与 loops；Weaviate 的两路耗时与融合权重只有慢查询注解。

对 agent 的五条启示：其一，多源结果先归一化再融合；其二，后处理放融合之后；其三，排序确定性 tie-break；其四，融合权重可配且可解释；其五，各路耗时可观测。
