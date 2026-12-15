---
project: weaviate
feature: hybrid-alpha-fusion
title: 混合检索Hybrid：关键词与向量分数融合
page_type: feature
schema_version: 2
refs:
  - path: usecases/traverser/explorer_hybrid.go
    symbols: [Hybrid, sparseSearch, denseSearch, nearTextSubSearch, searchForTargets]
  - path: usecases/traverser/hybrid/searcher.go
    symbols: [Search, Params, sparseSearchFunc, denseSearchFunc, postProcFunc, processSparseSearch, processDenseSearch, performFusion, performAutocut, toSearchResults]
  - path: usecases/traverser/hybrid/hybrid_fusion.go
    symbols: [FusionRanked, FusionRelativeScore]
  - path: adapters/handlers/graphql/local/common_filters/hybrid.go
    symbols: [DefaultAlpha, HybridRankedFusion, HybridRelativeScoreFusion, HybridFusionDefault]
  - path: entities/searchparams/retrieval.go
    symbols: [HybridSearch, Alpha, FusionAlgorithm, WithDistance, Distance]
---

# 混合检索Hybrid：关键词与向量分数融合

## 先讲个场景

你在一个技术文档库里搜「vector database 的过滤怎么做」。纯 BM25 会把精确出现这个词组的文档排前面，但对「向量索引的筛选机制」这种换了好几个词的同义表述无能为力；纯向量近邻能召回语义相近的段落，却常常把真正包含精确 API 名的那一页挤到后面。用户想要的是「两路都查，然后合成一份结果」——这正是 Weaviate 的 hybrid 查询做的事：一路 BM25（sparse）出关键词候选，一路近邻（dense）出语义候选，两路各自取到足够深，再按 `alpha` 权重融合排序返回。

`alpha` 是唯一的权重旋钮：`alpha = 1` 只看向量，`alpha = 0` 只看关键词，中间值按 `alpha : 1-alpha` 给两路加权。Weaviate 默认 `DefaultAlpha = 0.75`，即偏重向量但保留关键词的直达命中。融合有两种算法：`FusionRanked`（RRF 风格，按名次倒数加权）与 `FusionRelativeScore`（先在各路内部把分数归一到 0..1 再按权重相加），默认 `HybridFusionDefault = HybridRelativeScoreFusion`。这一页沿 `Explorer.Hybrid` 入口逐段拆开：两路子搜索怎么取数、`alpha` 怎么决定权重、两种融合公式怎么算、以及 `SecondarySortValue`、`explainScore`、autocut、MMR 这些配套机制怎么嵌在同一条链路上。

<figure class="wiki-viz" data-viz="weaviate-hybrid-two-way-fuse" data-kind="graph-relate" data-title="BM25 与向量两路候选如何汇成一份融合结果"></figure>

## 一句话职责

`Explorer.Hybrid` 把 query 拆成 `sparseSearch`（BM25）与 `denseSearch`（近邻）两路并发执行，各路按 `alpha` / `1-alpha` 写入 `weights` 并把结果放进 `results`；`HybridCombiner` 调 `performFusion` 按 `FusionAlgorithm` 选 `FusionRanked`（`weight/(rank+60)`）或 `FusionRelativeScore`（各路内归一到 0..1 后乘权重求和），把同 docID 的分数相加、按分数排序、再经 autocut / SelectionFn(MMR) / postProc 裁页返回。

## 机制是什么

### 它解决什么

**第一，把「词法命中」与「语义相近」互补成一份列表。** 两路分别走各自的索引：sparse 路把 `HybridSearch.Query` 包装成 `KeywordRanking{Type: "bm25"}` 交给 `SparseObjectSearch`；dense 路在向量模块把 query 转成向量（或用调用方给的 `Vector`/`NearVector`/`NearText`）后交给近邻索引。两路结果用 `search.Result` 这个中间表示统一，`SecondarySortValue` 字段被赋成各路的「原生可比分数」——sparse 路是 BM25 分数，dense 路是 `1 - Dist`——为融合提供统一量纲。

**第二，`alpha` 一句话控制两路话语权。** `alpha` 决定 `resultsCount`：`alpha == 0` 或 `alpha == 1` 时只跑一路（`resultsCount = 1`），否则两路都跑（`resultsCount = 2`）；dense 路权重写 `weights[0] = alpha`，sparse 路权重写 `weights[last] = 1 - alpha`。源码注释明确两路是「unioned, never intersected」——只要一路给出文档就进入融合，不要求两路同时命中；这也意味着过滤条件必须由两路子搜索各自施加。

**第三，融合保留可解释性。** 两种融合都往 `AdditionalProperties` 写 `explainScore`，逐条记录「这条文档来自哪个 result set、原始分多少、贡献多少」；`FusionRanked` 还写 `rank_score` 与 `score`。这让调用方能追溯最终分数由哪几路拼成。

### 它不解决什么

- **不替子搜索施加过滤。** `hybrid.Search` 的注释写明两路结果取并集、`alpha` 可跳过任一路，所以「每个 search func 必须自己应用查询的过滤」。`Explorer.Hybrid` 是把同一份 `filters` 通过 `params` 传给两路子搜索来落实的。
- **不改变各路的召回。** hybrid 只在已召回的候选上融合排序；BM25 没召回的精确文档、向量没召回的语义文档，融合也变不出来。融合改善的是排序与去重，不是召回本身。
- **不做跨查询的分数校准。** `alpha` 与归一化只在单次查询的两路之间生效，不同查询之间分数不可比。
- **不替用户选出最终条数。** 融合产生一个有序长列表，分页（offset/limit）由 `postProcess` 在融合后裁切；autocut 与 MMR 是可选的后处理阶段。
- **不兼容三种向量输入同时出现。** `HybridCombiner` 显式拒绝 `Vector` + `NearVectorParams`、`Vector` + `NearTextParams`、`NearTextParams` + `NearVectorParams` 三种组合；`Explorer.Hybrid` 也在入口拒绝 nearText 与 nearVector 同时给。

### 上下游是谁

- **上游**：GraphQL `hybrid` 查询经 `common_filters.ExtractHybridSearch` 解析成 `searchparams.HybridSearch`（含 `Alpha`、`Query`、`Vector`、`TargetVectors`、`FusionAlgorithm`、`WithDistance` 等），默认 `Alpha = 0.75`、默认融合算法 `HybridRelativeScoreFusion`。
- **入口**：`Explorer.Hybrid(ctx, params dto.GetParams)` 是主编排；另有一条更简洁的 `hybrid.Search(ctx, params, ..., sparseSearch, denseSearch, ...)` 用闭包接收两路搜索函数，供不需要 Explorer 复杂参数的调用方使用。
- **子搜索**：`sparseSearch` → `SparseObjectSearch`；`denseSearch` → `searchForTargets` + `searchResultsToGetResponseWithType`；`nearTextSubSearch` 把 nearText 参数塞进 `ModuleParams["nearText"]` 再走同一条 `searchForTargets`。
- **下游**：融合结果经 `HybridCombiner` 的 autocut → SelectionFn(MMR/boost) → postProc 三段后返回 GraphQL 层。

<figure class="wiki-viz" data-viz="weaviate-hybrid-alpha-curve" data-kind="curve-plot" data-title="alpha 从 0 到 1 时两路权重的此消彼长"></figure>

## 数据结构长什么样

### `HybridSearch`：查询参数的载体

`entities/searchparams/retrieval.go` 的 `HybridSearch` 字段包括 `SubSearches`、`Type`、`Alpha`、`Query`、`Vector`、`Properties`、`TargetVectors`、`FusionAlgorithm`、`Distance`、`WithDistance`、`MinimumOrTokensMatch`、`SearchOperator`、`NearTextParams`、`NearVectorParams`。`Alpha` 与 `FusionAlgorithm` 是融合的直接输入；`WithDistance`/`Distance` 控制向量路的距离截断；`Query` 同时喂给 BM25 路与向量化模块。

### `search.Result` 与 `SecondarySortValue`

两路结果都被转成 `[]*search.Result`，关键字段是 `Score`（融合后被覆盖）、`Dist`（向量距离）、`SecondarySortValue`（融合用的原生分数）与 `AdditionalProperties`（写 `explainScore` 等）。sparse 路 `processSparseSearch`/`sparseSearch` 把 `SecondarySortValue` 设为 BM25 `Score`；dense 路 `processDenseSearch`/`denseSearch` 把它设为 `1 - Dist`。`FusionRelativeScore` 完全依赖这个字段做各路内归一化，`FusionRanked` 在分数接近时也用它做二级排序。

### `weights` / `results` / `names` 三条平行切片

`Explorer.Hybrid` 用三个等长切片承载两路：`results [][]*search.Result`（每路一份结果列表）、`weights []float64`（每路权重）、`names []string`（每路名字，如 `"keyword,bm25"`、`"vector,hybridVector"`）。`HybridCombiner` 开头就校验三者长度相等，否则报错——名字用于 `explainScore` 文本，权重用于融合公式，结果用于取数，三者必须一一对应。

### `FusionAlgorithm` 两个枚举

`common_filters/hybrid.go` 定义 `HybridRankedFusion = iota`（值 0）与 `HybridRelativeScoreFusion`（值 1），`HybridFusionDefault = HybridRelativeScoreFusion`。`performFusion` 按这个整数分派：0 → `FusionRanked`，1 → `FusionRelativeScore(..., true)`（降序），其它值报 `unknown ranking algorithm`。

### `belowCutoffSet`：距离截断的跨路约束

`WithDistance` 打开时，dense 路按距离升序扫结果，把 `Dist <= Distance` 的 ID 收进 `belowCutoffSet`，并在第一个超限处截断向量结果（`res = res[:maxFound+1]`）。融合前，sparse 路的结果被过滤成「只保留 ID 在 belowCutoffSet 里的那部分」——即 BM25 候选必须同时满足「离查询向量足够近」才留下。这是一处跨路的条件联动，让混合搜索支持「关键词相关且语义不超过阈值」的语义。

### `search.Result` 的融合相关字段逐一

`entities/search/result.go` 的 `Result` 有二十来个字段，融合真正依赖的只有五个。`ID`（`strfmt.UUID`）是跨路去重的键，`FusionRanked` 与 `FusionRelativeScore` 都用 `map[docID]*search.Result` 累加同 ID 的贡献；`DocID`（`*uint64`）是内部文档号，融合函数明确要求它非空，否则 `panic("doc id is nil")`；`Score`（`float32`）在融合前是各路原分，融合后被覆盖成合并分；`SecondarySortValue`（`float32`）是融合用的统一量纲——sparse 路存 BM25 分数、dense 路存 `1 - Dist`；`ExplainScore`（`string`）逐路追加贡献说明。其余字段（`Vector`、`Vectors`、`Certainty`、`Dims` 等）随对象一起搬运，融合本身不读它们。这个字段划分解释了为什么两路结果必须先转成 `search.Result` 才能进融合：sparse 路的对象带分数、dense 路的对象带距离，只有统一到同一结构、同一 `SecondarySortValue` 语义，融合公式才能一视同仁地处理两路。

### 两路结果为何用 `[]*search.Result` 而不是值切片

`results [][]*search.Result` 的外层按路索引、内层是指针切片。用指针的原因有两层：`processSparseSearch`/`processDenseSearch` 把对象转成结果后，融合函数要在同 ID 再次出现时读旧结果的 `Score` 再累加、写回 `ExplainScore`——指针让这些原地修改直接作用于同一个对象；其次，融合后 `toSearchResults` 才把 `[]*search.Result` 拷成值切片 `[]search.Result` 交给上层，避免在去重归并阶段反复复制结构体。这个「过程中用指针、出口转值」的安排把拷贝成本压到出口一次。

<figure class="wiki-viz" data-viz="weaviate-hybrid-result-overlap" data-kind="state-diff" data-title="纯向量与混合结果集的重合与混合补回的直达文档"></figure>

## 怎么实现的

### 第 1 步：入口解析与分页预检

`Explorer.Hybrid` 先拒绝 nearText 与 nearVector 同时出现，再检查 `offset + limit` 是否超过 `QueryMaximumResults`（若 boost 在场则用原始 offset/limit 检查，让报错带上客户端真正给的数）。随后把 `params.Pagination` 重建为只含 limit/offset/autocut 的新对象，并计算 `subSearchLimit`：若 `limit > 0 && offset > 0`，取 `offset + limit`（因为分页在融合后裁，两路子搜索要取到页尾）；若有 boost 或 MMR，用 `mmrFetchDepth` 把取数深度撑到重排深度，避免深度候选被提前截掉。

### 第 2 步：为两路准备独立参数

`vectorParams` 与 `keywordParams` 各自拿一份 pagination：`Limit = max(QueryHybridMaximumResults, subSearchLimit)`、`Offset = 0`、`Autocut = -1`——两路都从 0 开始取、取到足够深，不自己分页。两路的 `Properties` 都用 `withoutRefs` 去掉引用属性：子搜索只加载、不解析引用，引用解析留给融合后的返回页。

### 第 3 步：向量化与目标向量

`targetParamHelper.GetTargetVectorOrDefault` 解析目标向量列表。向量输入有三条路：给了 `NearTextParams` 走 `nearTextSubSearch`；给了 `NearVectorParams` 直接拿 `Vectors[0]`；否则用 `HybridSearch.Vector`（非空就用，空则按每个目标向量调 `VectorFromInput`/`MultiVectorFromInput` 把 query 转成向量）。向量化失败包成 `ErrQueryVectorization`，让 API 层能分类返回。`searchForTargets` 按目标向量逐个搜，`searchResultsToGetResponseWithType` 把局部结果汇成最终列表，传 `time.Time{}` 关闭混合搜索内部的时间过滤。

### 第 4 步：两路并发与权重赋值

`resultsCount` 在 `alpha` 为纯 0 或纯 1 时是 1，否则是 2；`errgroup` 以这个数并发。dense 路成功时把 `weights[0] = alpha`、`results[0] = res`、`names[0] = name`；sparse 路把 `weights[last] = 1 - alpha`、`results[last] = sparseResults`、`names[last] = "keyword,bm25"`。任一路失败，`eg.Wait()` 返回错误、整个查询失败——混合搜索不做「一路失败就降级成另一路」，因为那会悄悄改变结果语义。

### 第 5 步：sparseSearch 的内部动作

`sparseSearch` 把 `params.KeywordRanking` 设成 `{Type: "bm25", Query: HybridSearch.Query, Properties: HybridSearch.Properties}`，清掉 `Group`/`GroupBy`/`Boost`/`Selection`（这些只在融合后生效），把 `SearchOperator` 与 `MinimumOrTokensMatch` 透传。它把分页 limit 撑到 `Max(offset + QueryHybridMaximumResults, totalLimit)`，调 `SparseObjectSearch` 拿对象与 BM25 分数，再转成 `search.Result` 并把 `SecondarySortValue` 设为 `Score`。

### 第 6 步：denseSearch 的内部动作

`denseSearch` 把 `Offset` 归零、limit 撑到不小于 `QueryHybridMaximumResults`，同样清掉 group/boost/selection（注释特别说明 MMR 在融合后跑一次，逐路跑会被融合丢弃）。它调 `searchForTargets` 与各目标向量的近邻搜索，把结果的 `SecondarySortValue` 设为 `1 - Dist`，返回名字 `"vector,hybridVector"`（或 `"vector,nearVector"` / `"vector,nearText"`）。注意 BM25 分数越大越好、距离越小越好，二者方向相反，`1 - Dist` 把向量侧也翻成「越大越好」，才能与分数同向融合。

### 第 7 步：距离截断的跨路过滤

`WithDistance` 打开时，dense 路在返回前把 `Dist <= Distance` 的 ID 记进 `belowCutoffSet` 并截断向量结果；`eg.Wait()` 之后，sparse 路结果被过滤成「ID 在 belowCutoffSet 里」的子集。这个顺序很关键：截断阈值来自向量路的距离，但过滤对象是关键词路的结果——只有「既被 BM25 命中、又离查询向量足够近」的文档才保留。若只有一路（`alpha` 纯 0 或 1），`belowCutoffSet` 为 nil，过滤不发生。

### 第 8 步：HybridCombiner 的校验与编排

`HybridCombiner` 先做三组互斥校验（vector 与 nearVectorParams、vector 与 nearTextParams、nearTextParams 与 nearVectorParams 不能同给），再校验 `weights`、`resultSet`、`names` 三者长度一致。随后 `performFusion` 产出 `fused`。若有 `SelectionFn`（MMR 路），先跑 autocut（注释说明 autocut 必须在多样性选择之前，因为它依赖单调相关性序列），再跑 `SelectionFn`，最后 postProc；若无 SelectionFn，postProc 之后跑 autocut。顺序差异是刻意的：MMR 要在一个已截断、相关性单调的池子上做多样性挑选。

### 第 9 步：FusionRanked 的 RRF 公式

`FusionRanked` 遍历每路结果，用 docID 作 map 键去重累加。单条贡献是 `weight / (rank + 60)`——`rank` 是该路内的 0 基下标，`60` 是 RRF 的经典平滑常数，源码留了 TODO 想改成类可配。同一 ID 在多路出现时分数相加，并把各路贡献追加进 `explainScore`；`rank_score` 与 `score` 都被写成分数。排序是三级：分数降序 → `SecondarySortValue` 降序 → ID 升序；分数差平方小于 `1e-14` 视为相等再比下一级，避免浮点噪声造成不稳定排序。`docID == nil` 时直接 panic——调用方必须保证结果带内部 docID。

### 第 10 步：FusionRelativeScore 的归一化公式

`FusionRelativeScore` 先对每路求 `SecondarySortValue` 的 max/min，再把每条归一到 `(value - min) / (max - min)` 乘该路权重；若某路 `max == min`（所有分数相同，比如只有一条结果），直接给 `score = weight`。同一 ID 多路出现时分数相加，`explainScore` 记录原始分与归一分。源码注释给的直觉例子是 `[1, 8, 6, 11] → [0, 0.7, 0.5, 1]`：保序且保留相对距离，这正是它比 ranked fusion「保留更多信息」的理由。排序同样是分数降序 + 二级 `SecondarySortValue` + 三级 ID，只是升降序由 `descending` 参数控制（hybrid 路传 true）。

### 第 11 步：autocut、MMR 与 postProc 的收尾

`performAutocut` 取融合结果的 `Score` 序列交给 `autocut.Autocut(scores, autocutVal)`，用返回的切点截断列表——它假设输入按相关性单调下降，这也是为什么 autocut 必须紧跟融合、在 MMR 之前。`SelectionFn` 在 MMR 场景里先按 boost 深度截池、跑 `boostScoreAndSort`，再按用户页窗口分页，最后 `DiversifyResults` 做多样性挑选；向量属性被强制加载以支持 MMR，返回前再剥掉未请求的那个。`postProcess` 把融合结果按 `CalculateTotalLimit` 裁到最终页数。整条链路里，融合只做一次，分页/多样性/引用解析都在融合后完成。

## 一次操作里数据怎么变

一次 `alpha = 0.75`、默认 RRF 之外的融合（RelativeScore）、`limit = 10` 的 hybrid 查询：

| 阶段 | 数据结构 | 关键点 |
|---|---|---|
| 入口 | `HybridSearch{Alpha:0.75, Query:"filter", FusionAlgorithm:1}` | default alpha 0.75，算法 RelativeScore |
| 子搜索 | `results[0]`=10 条向量结果、`results[1]`=10 条 BM25 结果 | 两路并发，权重 0.75 / 0.25 |
| 原生分 | dense 的 `SecondarySortValue=1-Dist`、sparse 的 `=BM25 Score` | 两路都翻成「越大越好」 |
| 归一 | 各路内 `(v-min)/(max-min)` × 权重 | 最高分各得 0.75 / 0.25 |
| 融合 | 同 ID 分数相加，按分数降序 | 两路都命中的文档得到两份贡献 |
| 解释 | `explainScore` 记每路原始分与归一分 | 最终排名可追溯到两路各自贡献 |
| 后处理 | autocut → SelectionFn(MMR) → postProc 裁页 | 融合只做一次，分页在最后 |

### 两路结果在融合池里怎么合并

假设 BM25 路给 doc-A 打了 8.0 分（该路最高 10、最低 0），向量路给 doc-A 的 `Dist = 0.2`、归一后相似度 0.8（该路最高 0.9、最低 0.1）。在 `FusionRelativeScore` 里，BM25 路贡献 `0.25 × (8-0)/(10-0) = 0.20`，向量路贡献 `0.75 × (0.8-0.1)/(0.9-0.1) = 0.656`，doc-A 最终得分约 0.856，并把两行各自贡献写进 `explainScore`。若 doc-A 只被 BM25 命中，则只有 0.20 一份贡献——两路都命中`≈`拿到两份加权和，这正是「并集而非交集」在分数上的体现。

### 一个必须看清的数字

`alpha = 1` 时只有 dense 路跑、权重 1；`alpha = 0` 时只有 sparse 路跑、权重也写进 `weights[last] = 1`。`resultsCount` 从 2 降到 1，减少的是整整一路索引访问——所以如果用户明确只要一种检索，hybrid 的开销退化成单路，不会白跑另一路。

### 为什么 `SecondarySortValue` 要做 `1 - Dist`

BM25 分数越大越相关，向量距离越小越相关，二者方向相反。`FusionRelativeScore` 在每路内部做 min-max 归一，若把距离原样塞进去，最近的文档反而归一到 0、贡献最小。`1 - Dist` 把距离翻成相似度，才与分数同向。这一层翻转正是「两路可比」的前提。

### ranked 与 relative 的取舍

`FusionRanked` 只用名次（`rank+60`），不关心分差：第一名与第二名差 0.001 还是差 100，贡献相同——抗离群分、稳定，但丢了分数信息。`FusionRelativeScore` 用归一后的相对分差，保留「第一名明显更强」这类信息，代价是受极端值影响：某路里一个异常高分会把其它所有分数压到接近 0。Weaviate 默认选后者，源码注释称其「retains more information and should result in better results」。

### 距离截断为什么是跨路而不是单路

`WithDistance` 的语义是「结果必须离查询向量不超过阈值」，而 BM25 路本身没有距离概念。若只在 dense 路截断，BM25 仍可能带回语义很远的精确词命中。融合前用 `belowCutoffSet` 反过来过滤 sparse 路，等于把「语义距离」这道约束同时施加到两路——这是 hybrid 语义一致性的关键一步，也是 `alpha` 跳过 dense 路时不做该过滤的原因（没有距离信息可用）。

## 关键取舍

**取并集不取交集。** 两路结果 union，只要一路命中就进融合，这让混合能补回纯一路漏掉的文档；代价是必须两路各自施加过滤，而且融合前要按 docID 去重。

**alpha 两路互斥校验。** 三种向量输入组合被显式拒绝，避免「两路向量、到底用哪个」的歧义；代价是调用方必须先自己做互斥判断。

**默认 0.75 偏向量。** 默认 alpha 偏向语义路，保留 0.25 的关键词话语权——适合同义改写多的自然语言查询；需要强精确匹配的用户要自己把 alpha 调低。

**融合在分页之前。** 两路都取到 `offset+limit`（甚至 MMR 深度），融合成一个长列表后再裁页；这保证 Top-10 是从两路的合并池里挑的，而不是各自 Top-10 再合并——代价是子搜索取数更深。

**autocut 在 MMR 之前。** autocut 依赖单调相关性，MMR 会主动打乱相关性做多样性；先 autocut 后 MMR 才能两者都正确。

## 边界与常见误解

**误解一：以为 hybrid 会取两路的交集。** 源码注释明确「unioned, never intersected」；两路只要有一路命中就进融合，过滤由各路子搜索自己施加。

**误解二：以为 `alpha=0` 还会跑向量路。** `resultsCount` 在 alpha 为纯 0 或 1 时降到 1，只跑一路，另一路的取数完全省掉。

**误解三：以为 `FusionRanked` 用 BM25 分数算贡献。** 它只用路内名次算 `weight/(rank+60)`，分数信息被丢弃；只有 `FusionRelativeScore` 才用 `SecondarySortValue` 做归一。

**误解四：以为融合算法默认 ranked。** `HybridFusionDefault = HybridRelativeScoreFusion`，0 与 1 两个枚举里默认取后者。

**误解五：以为 `explainScore` 只在用户显式要求时写。** 两种融合都无条件往 `AdditionalProperties` 写逐路贡献说明，调用方不读也会生成这些字符串。

**误解六：以为 `WithDistance` 只截断向量路。** 它还把 belowCutoffSet 反向施加到 BM25 路，过滤掉语义距离超阈值的关键词命中；只跑一路时这道过滤不发生。

**误解七：以为 MMR 在两路子搜索里各跑一次。** `denseSearch`/`sparseSearch` 都清掉 `Selection`，MMR 只在融合后由 `SelectionFn` 跑一次，否则会被融合丢弃。

**误解八：以为分页在子搜索阶段完成。** 两路 pagination 的 offset 都是 0、limit 撑到页尾甚至 MMR 深度；分页由 `postProcess` 在融合后裁切。

**误解九：以为 `SecondarySortValue` 是多余的。** 它是两路可比的关键：BM25 路存分数、向量路存 `1-Dist`，融合算法靠它做归一与二级排序。

**误解十：以为一路失败可以降级成另一路。** `eg.Wait()` 遇任一路错误直接返回，不会静默降级——那会改变结果语义。

**误解十一：以为 ranked fusion 的 60 是可配参数。** 源码里它是写死的常数，TODO 注释写着将来想改成 class 配置。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `usecases/traverser/explorer_hybrid.go` | `Hybrid` | 主编排：两路并发、权重、距离截断、融合后处理 |
| `usecases/traverser/explorer_hybrid.go` | `sparseSearch` / `denseSearch` | BM25 路与近邻路的子搜索与 SecondarySortValue 赋值 |
| `usecases/traverser/hybrid/searcher.go` | `Search` / `HybridCombiner` | 闭包式入口与融合编排、校验、autocut/MMR |
| `usecases/traverser/hybrid/hybrid_fusion.go` | `FusionRanked` | RRF 风格 `weight/(rank+60)` 融合与三级排序 |
| `usecases/traverser/hybrid/hybrid_fusion.go` | `FusionRelativeScore` | min-max 归一后按权重求和的融合 |
| `adapters/handlers/graphql/local/common_filters/hybrid.go` | `DefaultAlpha` / `HybridFusionDefault` | 默认 0.75 与默认 RelativeScore 算法 |
| `entities/searchparams/retrieval.go` | `HybridSearch` | Alpha / FusionAlgorithm / WithDistance 等查询参数 |

## 参考

- [Weaviate 文档：Hybrid search](https://docs.weaviate.io/weaviate/search/hybrid)：从用户视角看 alpha、融合算法与查询写法。
- [RRF 论文：Reciprocal Rank Fusion](https://plg.uwaterloo.ca/~gvcormac/cormacksigir09-rrf.pdf)：`1/(k+rank)` 融合思想的来源。
- [Weaviate 源码：hybrid 包](https://github.com/weaviate/weaviate/tree/main/usecases/traverser/hybrid)：`HybridCombiner` 与两种融合函数的权威实现。

## 与主核 / AI 的关系

混合检索是 RAG 召回阶段最常用的组合拳：把精确词法命中与语义近邻按权重合成一份列表。这一页给 AI 工程三条可迁移经验。其一，**统一中间表示是融合的前提**——两路结果都变成 `search.Result`，并把原生分数统一到 `SecondarySortValue`（越大越好），否则分数方向相反就没法相加。其二，**权重参数要有明确端点语义**：`alpha=0/1` 不仅是权重极值，还直接省掉一路索引访问，调用方能用它做性能与召回的硬切换。其三，**保留可解释性**：`explainScore` 逐路记录贡献，让「为什么这条排前面」可追溯——这对需要溯源的 agent 检索尤其重要。主核的多路召回与重排同样遵循「先统一量纲、再融合、最后统一裁页」的骨架，差别只在 Weaviate 把融合放在 traverser 层、让底层索引保持可替换。
