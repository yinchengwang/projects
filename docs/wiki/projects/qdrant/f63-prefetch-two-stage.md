---
project: qdrant
feature: prefetch-two-stage
title: Prefetch 预取子查询：粗查再精查两段
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/query/mod.rs
    symbols: [ShardQueryRequest, ShardPrefetch, prefetches_depth, ShardQueryResponse]
  - path: lib/shard/src/query/planned_query.rs
    symbols: [PlannedQuery, recurse_prefetches, MAX_PREFETCH_DEPTH, MergePlan, Source, RootPlan, RescoreStages]
  - path: lib/collection/src/collection/query.rs
    symbols: [FusionInternal, rrf_scoring, score_fusion]
  - path: lib/shard/src/query/validation.rs
    symbols: [validate_fusion, validate_weights_len]
---

# Prefetch 预取子查询：粗查再精查两段

## 先讲个场景

你要在一个几百万点的集合里做一次"先广后精"的检索：先用 HNSW 图快速捞出一批语义相近的候选，再用一个更精确但更贵的打分方式（比如多向量 MaxSim、MMR 去冗余、或按公式重排）在这批候选里挑出最终的前十。朴素做法是让那个精确打分器直接扫全库——代价高到不可接受。

qdrant 的做法是把一次查询拆成两段：子查询（prefetch）按自己的参数先粗查，返回一组候选；上层查询（root query）以这组候选为输入再精查。上层不再碰全库，只在子查询捞出的一小撮点上打分。更妙的是子查询本身可以再嵌子查询，形成一棵查询树——但无论嵌套多少层，最终都被压平成一批叶子搜索，交给段去执行。

理解这一页要抓住四件事：请求在内部长什么样（prefetch 与 root 的父子结构）、查询计划怎么把这棵树压平、两段之间候选集如何传递、以及子查询的 `limit` 为什么是召回上限的旋钮。这四件事合起来，就是"粗查再精查"在 qdrant 里的完整实现。

## 一句话职责

让一个查询携带若干子查询（prefetch），子查询先按自身参数粗查并返回候选，上层查询只在这些候选上精查，从而降低上层搜索的扫描规模；嵌套 prefetch 由查询计划递归压平成叶子搜索批次。

## 机制是什么

### 两段查询的内部形态

用户-facing 的 REST 请求经转换后变成内部的 `ShardQueryRequest`。这个结构有两个关键字段：`prefetches: Vec<ShardPrefetch>`——一组子查询；`query: Option<ScoringQuery>`——上层查询。两者构成父子关系：每个 `ShardPrefetch` 又自带 `prefetches`、`query`、`limit`、`params`、`filter`、`score_threshold`，所以子查询可以递归嵌套。

源码注释点明了中间结果的类型：`pub type ShardQueryResponse = Vec<Vec<ScoredPoint>>`——"Capable of returning multiple intermediate results if needed, like the case of RRF"。这行注释解释了为什么响应不是单层 `Vec<ScoredPoint>`：多路 prefetch 各返回一组，必须分组保留，才能让上层融合器知道哪一路来自哪个子查询。

### 粗查段与精查段的分工

子查询是叶子时，`leaf_source_from_scoring_query` 把它变成一个叶子搜索源，直接交给段执行——这就是"粗查"，用子查询自己的 `limit`、`params`、`filter`。上层查询收到这些候选后，按 `ScoringQuery` 的类型决定重打分放在哪一级：`Vector`、`OrderBy`、`Formula`、`Sample`、`Text` 走 `shard_level`（分片级），`Fusion` 走 `collection_level`（集合级），因为融合分数相互依赖、必须等所有分片的中间结果聚齐。

这个分工是"省扫描"的关键：精查（重打分）只作用在候选集上，候选集由子查询的 limit 界定。上层查询不再访问全库索引，只读这些候选点的向量与 payload。

### 查询计划把树压平

`PlannedQuery::add` 接收 `ShardQueryRequest`，先检查 `prefetches_depth()` 是否超过 `MAX_PREFETCH_DEPTH = 64`，超限直接报 validation error。然后按 `prefetches` 是否为空分两条路：空则 `root_plan_without_prefetches`，非空则 `root_plan_with_prefetches`。后者调用 `recurse_prefetches` 递归遍历子查询树，把每个叶子搜索塞进 `self.searches`、每个叶子滚动塞进 `self.scrolls`、每个 BM25 查询塞进 `self.texts`，同时构造一棵 `MergePlan` 描述"这些源如何合并"。

一个关键约束写在 `root_plan_with_prefetches` 开头：有 prefetch 却没有上层 `query` 会直接报 "cannot have prefetches without a query"——两段结构不允许只有粗查没有精查。

### 过滤条件向叶子传播

`recurse_prefetches` 在递归时把全局过滤与子查询自己的过滤用 `Filter::merge_opts` 合并，并把合并后的过滤传到每一层叶子。这意味着过滤条件是在粗查阶段就生效的——被过滤掉的点根本不会进入候选集，也就不可能在精查阶段出现。这是一个重要的正确性保证：两段式查询的过滤语义等价于在完整数据集上过滤后再精查。

<figure class="wiki-viz" data-viz="qdrant-prefetch-coarse-fine-sequence" data-kind="sequence-diagram" data-title="子查询粗查再上层精查的时序往返图"></figure>

## 数据结构长什么样

### ShardPrefetch 的七个字段

```rust
pub struct ShardPrefetch {
    pub prefetches: Vec<ShardPrefetch>,
    pub query: Option<ScoringQuery>,
    pub limit: usize,
    pub params: Option<SearchParams>,
    pub filter: Option<Filter>,
    pub score_threshold: Option<OrderedFloat<ScoreType>>,
}
```

一个 prefetch 就是一个"小查询"：有自己的 query、自己的 limit、自己的搜索参数、自己的过滤与阈值，还可以嵌套更深的子查询。这种自相似结构让 prefetch 树可以任意深（受 64 层上限约束），每一层都能独立配置粗查策略。七个字段里，`query`、`limit`、`params` 是检索行为的三要素——查什么、取多少、怎么查；`filter` 与 `score_threshold` 是两道约束；`prefetches` 是递归的钩子。整个结构派生 `Clone`、`Debug`、`Hash`、`Serialize`，说明它会作为查询计划的一部分被哈希与序列化——这是分布式执行的前提。`Hash` 尤其关键：查询计划要在分片间分派，同一份 prefetch 结构必须能稳定哈希，才能按计划身份去重与缓存；`Serialize` 则让请求能跨节点传到每个分片的执行器。

再看字段之间的配对：`score_threshold` 是粗查阶段的第一道剪枝——低于阈值的点根本进不了候选集，与 `filter` 的结构化过滤叠加成两道闸。`params` 里最常见的是 `hnsw_ef`，它只影响这一层叶子搜索的图探索宽度。七个字段各管一个维度，互不越界，这正是"每层独立配置粗查策略"的结构基础。

值得强调的是 `query: Option<ScoringQuery>` 用 `Option` 而非必填：这是为了表达"只有嵌套子进程、没有自身打分"的中间节点。这类节点只负责把下层结果聚合并往下传，自己不产生分数。叶子节点则必须给出 query，否则 `leaf_source_from_scoring_query` 无从下手。这个 Option 的语义在递归函数里有明确分支：有子 prefetch 的节点若没有 query 会报 validation error，因为它需要 query 来构造 rescore 阶段。

### ShardQueryRequest 的父子结构

`ShardQueryRequest` 持有 `prefetches` 与 `query`，外加 root 级的 `limit`、`offset`、`score_threshold`、`params`、`with_vector`、`with_payload`。注意 `params` 的注释写明"Search params for when there is no prefetch"——有 prefetch 时，root 级 params 不用于叶子搜索，叶子各用自己的 params。这避免了一个常见误解：以为在 root 调 `hnsw_ef` 能影响 prefetch 的粗查精度——实际上要调的是 prefetch 自己的 params。

`prefetches_depth()` 返回所有子树深度的最大值，用来在 `PlannedQuery::add` 里做 64 层上限校验。测试 `test_prefetches_depth` 覆盖了 0 层、3 层、64 层与 65 层（超限）的情形。

### PlannedQuery 的压平结果

```rust
pub struct PlannedQuery {
    pub root_plans: Vec<RootPlan>,
    pub searches: Vec<CoreSearchRequest>,
    pub scrolls: Vec<QueryScrollRequestInternal>,
    pub texts: Vec<TextSearchRequestInternal>,
}
```

一棵查询树被拆成四部分：每个 root 一个 `RootPlan`（描述合并方式），所有叶子搜索、滚动、BM25 查询各自进一个大列表。`Source` 枚举用下标引用这些列表——`SearchesIdx`、`ScrollsIdx`、`TextsIdx`，以及 `Prefetch(Box<MergePlan>)` 表示嵌套。这样执行层只需按索引批量调度叶子搜索，不需要理解树结构。

### MergePlan 与 RescoreStages

`MergePlan` 包含 `sources`（要 gather 的所有源）与 `rescore_stages: Option<RescoreStages>`。`RescoreStages` 有两级：`shard_level` 在分片合并前重打分（适用于分数与点无关的场景，如向量重排），`collection_level` 在所有分片结果聚齐后重打分（适用于分数相互依赖的场景，如 Fusion）。`RescoreParams` 则打包了 `rescore`（重打分查询）、`limit`、`score_threshold`、`params`。

一个微妙但重要的规则写在 `recurse_prefetches` 里：嵌套 prefetch 内部的融合只能在分片级做——源码注释说 "we can't forward the inner results to the collection level without materializing them first"。只有 root 级融合才能享受集合级的完整信息；嵌套层的融合先把中间结果物化，再在分片内完成。

<figure class="wiki-viz" data-viz="qdrant-prefetch-candidate-set-state" data-kind="collection-state" data-title="子查询回送候选集此刻装的点集合状态"></figure>

## 怎么实现的

### 深度校验与入口分派

`PlannedQuery::add` 第一件事是校验深度：`request.prefetches_depth()` 超过 `MAX_PREFETCH_DEPTH`（64）就返回 validation error，错误信息带实际深度与上限。接着用 `limit.saturating_add(offset)` 调整 limit——因为 offset 会在更高层裁掉，必须多取一些候选才够分页；`saturating_add` 防止用户传入极大值导致溢出（debug panic 或 release wraparound）。

然后按 `prefetches.is_empty()` 分派：无子查询走 `root_plan_without_prefetches`，有子查询走 `root_plan_with_prefetches`。前者对 Fusion 查询返回 `None` rescore（注释 "Expect fusion to have prefetches"），因为融合必须有输入源。

### 递归压平子查询树

`recurse_prefetches` 遍历每个 prefetch：先合并过滤，再判断它是否还有子 prefetch。叶子直接调用 `leaf_source_from_scoring_query` 生成一个源；非叶子则递归下去，拿到 `inner_sources` 后构造 `MergePlan`，并在其上套一层 `shard_level` 重打分。返回值是 `Vec<Source>`，交给上一层继续合并。

这个过程把"树"变成"一批叶子搜索 + 一棵合并计划"。执行时，段只需要跑那批叶子搜索，然后按 `MergePlan` 逐级归并、重打分、截断。上层查询不需要知道候选来自哪个段——它看到的是一组已经合并的点。

### 重打分级别的判定

有 prefetch 时，root 查询类型决定 rescore 级别：`Mmr` 特殊——它先在分片级用 nearest 重排选出候选，再在集合级做 MMR 去冗余，两级都用；`Vector`/`OrderBy`/`Formula`/`Sample`/`Text` 走分片级；`Fusion` 走集合级。这个判定的依据是"分数是否与点相互独立"：独立的可以在分片里各算各的，依赖的必须等全局结果。

### 候选集如何传到上层

叶子搜索返回的点进入中间结果列表，经过 `MergePlan` 归并后成为上层的输入。`ShardQueryResponse = Vec<Vec<ScoredPoint>>` 这种双层结构一路保持到集合层——多路 prefetch 的结果分组传递，不提前拍平。这样融合器才能按路做名次或分布归一化，也才能按路应用权重。

### limit 决定候选规模

每个 prefetch 的 `limit` 是它返回给上层的候选数量上限。子查询 `limit` 取多了，上层精查的样本更全、召回更高，但粗查与上层打分的开销都涨；取少了，候选不足，上层在小集合里挑不出真正的最优——召回上限被 limit 卡死。`limit.saturating_add(offset)` 的 root 级调整保证了分页不会因 offset 而缺候选，但 prefetch 自身的 limit 仍需开发者按召回需求设定。

<figure class="wiki-viz" data-viz="qdrant-prefetch-limit-fork" data-kind="flow-chart" data-title="子查询limit决定候选规模的分叉判定流程"></figure>

## 一次操作里数据怎么变

### 用户发起两段查询

请求带一个 prefetch：稠密向量 nearest，limit=50，params 里设 `hnsw_ef=128`；root 查询是 MMR，limit=10。转换后得到 `ShardQueryRequest { prefetches: [ShardPrefetch{...}], query: Some(Mmr), ... }`。在 REST 到内部的转换里，用户写的 `prefetch` 数组逐项映射成 `ShardPrefetch`，root 的 `q` 映射成 `ScoringQuery`，`limit`/`offset`/`with_vector`/`with_payload` 原样保留——这一步没有语义加工，是纯结构搬运。

### 查询计划压平

`PlannedQuery::add` 检查深度为 1（≤64），走 `root_plan_with_prefetches`。`recurse_prefetches` 把那个 prefetch 作为叶子塞进 `searches`，生成 `MergePlan { sources: [SearchesIdx(0)], rescore_stages: Some(Mmr 两级重打分) }`。root_plan 入列。此刻数据形态从"用户请求"变成"计划对象"：`searches` 是一个待执行叶子搜索的列表，`MergePlan` 描述这些叶子结果后续怎么合并，`RootPlan` 记录最终输出参数。执行器只读这三样，不再解析原始请求。

### 粗查阶段

段执行 `CoreSearchRequest`：用 prefetch 自己的 `hnsw_ef=128` 在 HNSW 图上搜，返回 50 个点。这 50 个点带着稠密相似度分，构成候选集。全库其余点在这一步没有被上层触碰。若 prefetch 还带 filter，段在遍历图节点时就把不命中的点挡在候选外——剪枝发生在进入候选集之前，而不是事后过滤。

### 精查阶段

分片级先用 nearest 重排这 50 个点、选出 MMR 的候选池（candidates_limit）；集合级聚齐所有分片的候选后做 MMR 去冗余，按 lambda 平衡相关性与多样性，取前 10。最终结果的 score 是 MMR 分，不再是原始余弦相似度。

### 换成融合查询

若 root 查询改为 `Fusion::Rrf`，则 rescore 级别变成 `collection_level`：各路 prefetch（如稠密一路、稀疏一路）各返回自己的候选，集合层拿到全部中间结果后按名次融合。这也是为什么 Fusion 必须有 prefetch——没有输入源就无法融合。

### 嵌套 prefetch 的实际执行顺序

考虑三层查询：root 是 Fusion，下面挂两个 prefetch，其中一个又嵌套了两个子 prefetch。压平时，`recurse_prefetches` 先递归到最深的四个叶子，把它们依次塞进 `searches`；然后为那个嵌套节点构造 `MergePlan`，套上 `shard_level` 重打分；最后 root 的 `MergePlan` 把这三路源（一个嵌套合并结果 + 两个直接叶子）聚合起来，套上 `collection_level` 的 Fusion 重打分。执行时先并行跑四个叶子搜索，再自底向上逐级归并、重打分、截断。整棵树在一次请求里完成，用户看到的是最终一份结果。

## 关键取舍

**粗查快 vs 精查准。** 两段式的全部价值在于把贵的精查限制在小候选集上。粗查用近似索引（HNSW）快速缩小范围，精查用精确打分挑最优。代价是两段的参数要分别调：粗查的 limit 与 ef 决定召回上限，精查的参数决定最终排序质量。任何一段调错都会拖累整体。

**分片级重打分 vs 集合级。** 分数与点无关的变换放分片级，能并行、省通信；Fusion 这类相互依赖的放集合级，保证全局一致。嵌套 prefetch 内部的融合只能在分片级做——这是"能物化才融合"的工程约束，不是语义选择。

**递归嵌套 vs 64 层上限。** 自相似的 ShardPrefetch 让查询树可以任意深，但 `MAX_PREFETCH_DEPTH = 64` 划了一条硬线，防止恶意或手误的深嵌套把查询计划构造拖垮。校验在计划阶段就拒绝，不会等到执行期才发现。

**offset 的 saturating_add。** root limit 加上 offset 再截断，保证分页所需候选不缺；用 `saturating_add` 而非普通加法，是为了防止极大输入在 debug 下 panic、在 release 下回绕成极小 limit——这是安全边界，不是性能优化。

## 边界与常见误解

- **误解：root 的 params 能控制 prefetch 的粗查。** 不能。源码注释写明 `params` 是 "for when there is no prefetch"。要调粗查精度，必须在 prefetch 自己的 params 里设 `hnsw_ef` 等参数。

- **误解：prefetch 可以没有上层查询。** 不行。`root_plan_with_prefetches` 开头就检查 `query`，缺失时报 "cannot have prefetches without a query"。两段结构要求粗查后必须有精查。

- **误解：嵌套层的融合也在集合级做。** 不是。`recurse_prefetches` 注释明确嵌套层的融合只能在分片级执行，因为无法在不物化中间结果的情况下把内层结果转发到集合级。只有 root 级融合享受集合级完整信息。

- **误解：root limit 就是精查实际取的数量。** 不完全是。计划阶段用 `limit.saturating_add(offset)` 扩大候选，offset 在更高层才裁掉。真正限制粗查召回的是每个 prefetch 自己的 limit。

- **边界：嵌套深度上限 64。** `prefetches_depth()` 超过 `MAX_PREFETCH_DEPTH` 会在计划阶段被拒，错误信息带实际深度。测试覆盖了 64 与 65 的边界。

- **边界：过滤在叶子阶段生效。** `Filter::merge_opts` 把全局过滤与 prefetch 过滤合并后传到叶子，被过滤掉的点不会进入候选集——这保证了两段查询与"先过滤后精查"的语义等价。

- **误解：Fusion 的权重数组长度可以随意。** `validate_fusion` 与 `validate_weights_len` 在计划阶段校验权重数量必须与输入路数一致；数量对不上直接报验证错误，不会等到融合时才 panic。这是两段式查询在入口处就封死的另一类边界。

- **边界：score_threshold 在粗查阶段生效。** 它是 prefetch 自己的阈值，低于阈值的点进不了候选集，也就不可能出现在上层精查结果里。想在精查后再设阈值，要用 root 级的 `score_threshold`——两者作用阶段不同，不可混为一谈。

## 源码落点

| 职责 | 路径 | 关键符号 |
|---|---|---|
| 请求与子查询结构 | `lib/shard/src/query/mod.rs` | `ShardQueryRequest`、`ShardPrefetch`、`prefetches_depth`、`ShardQueryResponse` |
| 查询计划压平 | `lib/shard/src/query/planned_query.rs` | `PlannedQuery`、`recurse_prefetches`、`MAX_PREFETCH_DEPTH`、`MergePlan`、`Source` |
| 重打分级别 | `lib/shard/src/query/planned_query.rs` | `RescoreStages`、`RootPlan` |
| 集合级融合 | `lib/collection/src/collection/query.rs` | `FusionInternal`、`rrf_scoring`、`score_fusion` |
| 融合参数校验 | `lib/shard/src/query/validation.rs` | `validate_fusion`、`validate_weights_len` |

## 参考

- [Qdrant 官方文档：查询 API 与 Prefetch](https://qdrant.tech/documentation/concepts/querying/)
- [Qdrant 官方文档：混合查询](https://qdrant.tech/documentation/concepts/hybrid-queries/)
- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [Qdrant 文档：MMR 重排](https://qdrant.tech/documentation/concepts/querying/#mmr)

## 与主核 / AI 的关系

这一页对应主核里"查询计划编译"的思路：把用户写的嵌套查询树编译成一批发性叶子操作加一棵合并计划，执行层只需按计划调度，不理解语义。对 AI 工程而言，两段式查询是控制检索成本的核心手段——先用便宜的近似索引缩小候选，再用贵的精排模型（cross-encoder、MMR、多向量 MaxSim）在候选里挑最优。要留意 limit 的双重角色：它既是粗查的召回上限，也是精查的成本上限，调参时必须在召回与延迟之间找平衡点；root params 不影响粗查这一点尤其容易被忽略，会导致"调了 hnsw_ef 却没效果"的困惑。
