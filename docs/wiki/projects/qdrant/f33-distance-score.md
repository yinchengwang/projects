---
project: qdrant
feature: distance-score
title: 距离与分数：Distance 四度量与归一化
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/types.rs
    symbols: [Distance, postprocess_score, preprocess_vector, distance_order, Order]
  - path: lib/segment/src/spaces/simple.rs
    symbols: [EuclidMetric, ManhattanMetric, DotProductMetric, CosineMetric, euclid_similarity, manhattan_similarity, dot_similarity, cosine_preprocess]
  - path: lib/segment/src/spaces/metric.rs
    symbols: [Metric, MetricPostProcessing]
  - path: lib/segment/src/vector_storage/query_scorer/metric_query_scorer.rs
    symbols: [MetricQueryScorer, score_stored_batch, score_bytes]
  - path: lib/segment/src/vector_storage/raw_scorer.rs
    symbols: [new_scorer_with_metric, new_raw_scorer, raw_scorer_from_query_scorer]
  - path: lib/collection/src/collection/search.rs
    symbols: [distance_order, kmerge_by, Order]
  - path: lib/shard/src/query/text.rs
    symbols: [cut_at_threshold]
---

# 距离与分数：Distance 四度量与归一化

## 先讲个场景

你建了一个集合，声明 `Distance::Cosine`，灌进一批向量后搜索却拿到一堆带负分的点，分数看起来在 0 附近晃。你换成 `Distance::Dot`，同一批向量同样的查询，分数突然变成几十上百，排序也变了。你把 `score_threshold` 设成 0.5，在 Cosine 集合里能过滤掉一半结果，在 Dot 集合里几乎不过滤——因为 Dot 的分数根本不是 0 到 1 的量纲。更让人困惑的是 `Euclid` 集合：这里分数越小越近，设一个"分数至少 0.5"的阈值会把最相似的近邻全砍掉。

这背后不是 bug，而是 qdrant 把四种距离度量做成了同一套接口下的不同实例，并刻意保留了它们的原始量纲。`Distance` 枚举声明 Cosine、Euclid、Dot、Manhattan 四型；每型绑一个 `Metric` 实现，各有自己的 `similarity`、`preprocess`、`postprocess`；排序方向由 `distance_order()` 统一给出——Cosine 与 Dot 是 `LargeBetter`，Euclid 与 Manhattan 是 `SmallBetter`。Cosine 的"归一化"发生在写入/查询的 `preprocess`：把向量变成单位长度，之后打分退化成内积，不再在热路径里做除法。这一页把这四种度量的公式、符号、排序方向、阈值语义和跨分片合并讲清楚，重点回答"为什么选错度量是结果集错误而不是小误差"。

<figure class="wiki-viz" data-viz="qdrant-distance-order-matrix" data-kind="matrix-grid" data-title="四种 Distance 度量的排序方向、分数语义与阈值解释矩阵"></figure>

## 一句话职责

`Distance` 是集合级的度量声明：它通过 `preprocess_vector`、`postprocess_score` 与 `distance_order` 把四种度量统一成"算分 + 定方向"的契约；`Metric` trait 提供 `similarity`（内部原始分）、`preprocess`（入库/查询归一化）与 `postprocess`（Euclid 开方、Manhattan 取绝对值）；Cosine 用 preprocess 归一化后直接走 Dot 的内积，Dot 的分数即相似度，Euclid/Manhattan 的分数越小越近。

## 机制是什么

### 它解决什么

**第一，把四种度量收进一组方法契约。** `Metric` trait（`lib/segment/src/spaces/metric.rs`）只有三个静态方法：`distance() -> Distance` 回报自己对应的枚举变体、`similarity(v1, v2) -> ScoreType` 算内部原始分、`preprocess(vector) -> DenseVector` 在入库/查询前变换向量。注意 `postprocess` 不在 `Metric` 里，而在独立的 `MetricPostProcessing` trait 上——`Distance::postprocess_score` 需要 `CosineMetric: MetricPostProcessing` 这类约束才能调它。把"算分"和"对外显示"拆成两个 trait，是因为段内热路径只关心 `similarity`，`postprocess` 只在结果返回时走一次。`Distance` 枚举用 `preprocess_vector`、`postprocess_score` 把这几个方法按变体分派，上层（段内打分器、集合层搜索）只认 `Distance`，不需要知道具体公式。

**第二，用 preprocess 把 Cosine 归一化的成本前移。** `euclid_similarity` 算的是负平方和，`manhattan_similarity` 算的是负绝对差和，`dot_similarity` 是内积，`cosine_preprocess` 把向量除以自身的 L2 范数变成单位向量。Cosine 的 `similarity` 实现就是直接调 `DotProductMetric::similarity`——因为它旗下的向量在 preprocess 阶段已经归一化，余弦相似度 = 归一化后向量内积。这样热路径里省掉了每次打分的开方与除法，代价是向量在进入存储前就被改写。

**第三，把排序方向从度量里抽出来作为元信息。** `distance_order()` 返回 `Order` 枚举：`Cosine | Dot => LargeBetter`，`Euclid | Manhattan => SmallBetter`。这个方向不只用于段内排序，也用于跨分片结果归并——`collection/search.rs` 按 `distance_order()` 选 `kmerge_by(|a,b| a>b)` 还是 `a<b`，`collection/query.rs` 用它判断哪条分片尾部结果最好、是否发生欠采样。分数方向因此是贯穿段、分片、集合三层的元数据。

### 它不解决什么

- **不统一量纲。** Cosine 分数在 [-1,1]，Dot 分数是内积量纲（可正可负、无上界），Euclid 原始分是负平方和（`postprocess` 后是欧氏距离，非负），Manhattan 原始分是负绝对差和（`postprocess` 后非负）。同一个 `score_threshold` 数值在不同度量下含义完全不同。
- **不替你决定度量。** 度量在建集合时由 `VectorParams` 声明，之后所有点必须同维度同度量；改度量要重建集合/段，不是搜索参数。
- **不在每次打分里做 postprocess。** 段内打分器 `MetricQueryScorer` 存的是 `TMetric::similarity` 的原始分；`postprocess` 只在对外返回时对分数调用。所以段内排序与对外排序方向一致（postprocess 是单调的），但数值不同。
- **不处理稀疏/BM25 的特殊分数。** 稀疏向量与文本 BM25 有自己的评分路径，这里讲的四种 `Distance` 只管向量相似度。

### 上下游是谁

- **上游**：`VectorParams.distance` 在建集合时声明；`VectorDataConfig` 把度量传给段内存储；`RawScorerBuilder::build_raw_scorer` 按 `VectorStorageEnum` 与 `Distance` 选打分器。
- **下游**：`MetricQueryScorer` 用 `TMetric::similarity` 算原始分（经 SIMD 分派），`Distance::postprocess_score` 把它转成对外分数；`collection/search.rs` 用 `distance_order()` 归并多分片结果；`cut_at_threshold` 用阈值过滤。
- **邻居**：量化路径的 `EncodedVectors` 有自己的 `DistanceType`（Dot/Cosine/L2/L1），由 `impl From<Distance> for quantization::DistanceType` 映射；这个映射在量化打分器里决定码表用哪种距离公式，但排序方向仍由 `Distance::distance_order()` 定。

## 数据结构长什么样

### Distance 枚举与三个方法

```rust
pub enum Distance {
    Cosine,
    Euclid,
    Dot,
    Manhattan,
}

impl Distance {
    pub fn postprocess_score(&self, score: ScoreType) -> ScoreType;
    pub fn preprocess_vector<T: PrimitiveVectorElement>(&self, vector: DenseVector) -> DenseVector;
    pub fn distance_order(&self) -> Order;
}

pub enum Order { LargeBetter, SmallBetter }
```

`postprocess_score` 把 `score` 交给对应 Metric 的 `postprocess`，`preprocess_vector` 交给对应 Metric 的 `preprocess`，`distance_order` 返回排序方向。三个方法都是简单 match，没有额外状态。注意 `#[derive]` 里有 `EnumString`、`FromPrimitive`、`EnumIter`——度量可以从字符串解析、可以从数字转、可以遍历，这支撑了 REST/gRPC 的配置解析与校验。

### 四种 Metric 的公式与后处理

| 度量 | similarity（内部原始分） | preprocess | postprocess | 排序方向 |
|---|---|---|---|---|
| `EuclidMetric` | `euclid_similarity` = 负平方和 `-Σ(a-b)²` | 原样返回 | `score.abs().sqrt()` → 欧氏距离 | `SmallBetter` |
| `ManhattanMetric` | `manhattan_similarity` = 负绝对差和 `-Σ|a-b|` | 原样返回 | `score.abs()` → 曼哈顿距离 | `SmallBetter` |
| `DotProductMetric` | `dot_similarity` = `Σa·b` | 原样返回 | 原样返回 | `LargeBetter` |
| `CosineMetric` | 直接调 `DotProductMetric::similarity`（内积） | `cosine_preprocess`：除以 L2 范数 | 原样返回 | `LargeBetter` |

四个实现都在 `lib/segment/src/spaces/simple.rs` 里，并且每个 `similarity` 都按 CPU 特性分派：`x86_64` 上若支持 `avx`+`fma` 且维度达到 `MIN_DIM_SIZE_AVX`（源码常量是 32）走 AVX 版，否则若支持 `sse` 且维度达到 `MIN_DIM_SIZE_SIMD`（常量是 16）走 SSE 版，`aarch64` 上有 `neon` 版，最后兜底是标量实现。`preprocess` 里 Cosine 同样有 AVX/SSE/NEON 分派。所以"公式"是逻辑语义，实际算力走 SIMD 内核：低维向量（比如 8 维）达不到阈值，直接走标量逐元素乘加；到了 32 维以上且机器支持 AVX，一条指令能吞多个浮点，吞吐差出一个量级。这也解释了为什么调维度会影响查询延迟——不只是算多少，还决定能不能进 SIMD 内核。

### Cosine 归一化的稳定性保护

`cosine_preprocess` 不是无脑除以 L2 范数。它先算平方和 `length`，再用 `is_length_zero_or_normalized` 判断：若长度小于 `f32::EPSILON`（零向量）或与 1.0 的差不超过 `1.0e-6`（已经归一化），就原样返回，不做除法。源码注释说明这个阈值要"足够大以让重复归一化稳定，又足够小以不影响正常归一化"——因为浮点误差会让一个已归一化的向量反复除以略偏 1 的范数，每次微调一点。单测 `test_cosine_stable_preprocessing` 用 1500 维、100 次随机向量专门验证"二次 preprocess 结果逐位相等"。这意味着写入路径和查询路径如果都做 preprocess，一个已归一化的向量不会被改坏——等价关系在多次变换后仍成立。

### 原始分与对外分的差异

`euclid_similarity` 返回负平方和（例如两向量各差 1 共 3 维，得 -3），`postprocess` 取绝对值再开方得约 1.732——这才是欧氏距离。`manhattan_similarity` 返回 -3，`postprocess` 取绝对值得 3。Dot 与 Cosine 的 postprocess 是恒等，原始分即对外分。这个差异解释了"段内排序与对外排序一致但数值不同"：Euclid 的 -3 与 -12 排序上 -3 更近，对外 1.732 与 3.464 仍是 1.732 更近；单调变换不改变次序。

### 多分片归并把方向变成比较器

跨分片搜索时每个分片各自返回按本度量排好序的候选，集合层要把它们归并成全局 TopK。`collection/search.rs` 先判断查询是不是 distance-scored：是就用 `collection_params.get_distance(vector_name).distance_order()` 拿方向；不是（分数来自 RRF、公式重排等特殊处理）就固定 `Order::LargeBetter`。拿到方向后选归并发器：`LargeBetter` 用 `results_from_shards.kmerge_by(|a, b| a > b)`，`SmallBetter` 用 `kmerge_by(|a, b| a < b)`。也就是说，同一个 `Order` 枚举在段内决定优先队列的比较方向，在集合层决定 k 路归并的比较器——方向不是只影响一条排序语句，而是贯穿整个检索栈的全局元数据。归并后还要按 `seen_ids` 去重、跳 offset、取 limit；方向错了，这些后处理全建立在错误的有序序列上。

### 打分器持有度量类型

`MetricQueryScorer<'a, TElement, TMetric, TVectorStorage>` 把度量作为类型参数（不是运行时字段），在构造时由 `new_scorer_with_metric` 根据 `Distance` 选好。`RawScorerBuilder::build_raw_scorer` 按存储类型走 `new_scorer_with_metric::<_, EuclidMetric, _>` 之类，把 `TMetric` 固化进打分器类型。`new_raw_scorer` 的 match 覆盖稠密、多向量、稀疏、Turbo 等所有存储变体，每种都绑到对应的 `TMetric`。度量因此是编译期选择，不在热路径里做分支。

<figure class="wiki-viz" data-viz="qdrant-distance-normalize-curves" data-kind="curve-plot" data-title="归一化前后余弦与内积的排序曲线：归一化后两条曲线重合"></figure>

## 怎么实现的

### 第一步：建集合声明度量，全段共用

`VectorParams` 里的 `distance` 字段是集合级配置，同一向量字段的所有点共享。段构造时把 `Distance` 传给向量存储与打分器。`impl From<Distance> for quantization::DistanceType` 把 qdrant 的度量映射到量化库的度量：Cosine→Cosine、Euclid→L2、Dot→Dot、Manhattan→L1。源码注释特别说明这里用的是"真正的 Cosine 映射"，而旧量化器出于向后兼容把 Cosine 折进 Dot 是用显式 match 完成的——这段代码记录了一次历史取舍。

### 第二步：写入与查询各自做 preprocess

`Distance::preprocess_vector` 按变体调 Metric 的 `preprocess`。Euclid、Dot、Manhattan 都是原样返回；Cosine 调 `cosine_preprocess` 把向量归一化成单位长度。这一步发生在数据进入存储之前（写入路径）与查询构造之时（查询路径），不在每次比较时重复。`MetricQueryScorer` 与量化打分器 `QuantizedQueryScorer::new` 都在构造时用 `TMetric::preprocess(raw_query)` 预处理查询——所以查询和库内向量在比较前都处于同一变换域。

### 第三步：段内打分走 similarity 原始分

`MetricQueryScorer::score_stored_batch` 用 `vector_storage.for_each_vector` 逐点调 `score_point`；`score_point` 内部用 `TMetric::similarity(query, vector)` 得原始分。`score_bytes` 走 `TMetric::score_bytes`（若该度量支持字节打分），用于量化码的快速路径。打出来的分是 `similarity` 的返回值：Euclid 是负平方和、Dot 是内积、Cosine 是归一化内积、Manhattan 是负绝对差和。段内排序直接用这个原始分，方向由 `Order` 决定，不需要先 postprocess。

### 第四步：SIMD 分派在 similarity 内部完成

四个 `similarity` 实现都先探测 CPU 特性再选内核。以 `dot_similarity` 为例：若 `x86_64` 支持 avx+fma 且维度 ≥ `MIN_DIM_SIZE_AVX`，走 `dot_similarity_avx`；否则若支持 sse 且维度 ≥ `MIN_DIM_SIZE_SIMD`，走 SSE 版；aarch64 有 neon 版；最后兜底标量 `dot_similarity`。`cosine_preprocess` 同样有 avx/sse/neon 分派。所以"距离公式"这一层既定义了语义，又封装了硬件加速——调用方只看到 `TMetric::similarity`。

### 第五步：对外返回时做 postprocess

查询链路在把段内结果转成 `ScoredPoint` 时调用 `Distance::postprocess_score`，将原始分转成用户可见分数：Euclid 开方得距离，Manhattan 取绝对值得距离，Dot/Cosine 原样。由于 postprocess 单调，段内按原始分排出的 TopK 与对外按分数排出的顺序一致。但分数的量纲变了——这是"分数看起来像负数/没上界"的根源：内部用的是负距离，对外虽然取正，排序仍按距离小者优先。

### 第六步：排序方向驱动跨分片归并

`collection/search.rs` 在合并多分片结果时先算 `order`：若查询是 distance-scored，用 `collection_params.get_distance(vector_name).distance_order()`；否则（分数来自特殊处理，不再直接表示距离）固定 `Order::LargeBetter`。然后按 order 选归并比较器：`LargeBetter` 用 `kmerge_by(|a, b| a > b)`，`SmallBetter` 用 `kmerge_by(|a, b| a < b)`，再按 `seen_ids` 去重、跳 offset、取 limit。`collection/query.rs` 还用 `order` 比较各分片的尾部结果来检测欠采样——方向错了，归并出来就是错的 TopK。

### 第七步：score_threshold 按对外分过滤，方向在阈值实现里

阈值过滤发生在归并后的结果上。`cut_at_threshold`（`lib/shard/src/query/text.rs`）与 `collection/query.rs` 里的阈值判断都用 `point.score >= score_threshold`——即阈值语义固定为"分数至少 threshold"。但不同度量的分数方向不同：Cosine/Dot 是大者优，`>=` 符合直觉；Euclid/Manhattan 是小者优，`>= 0.5` 会保留距离大于等于 0.5 的远点、砍掉近邻。所以同一个阈值数值在不同度量下语义不同：在距离型度量里想保留近邻，要么用负阈值思路理解，要么改用 Postfilter/其他手段。这是"选错度量不是小误差而是结果集错误"的直接原因。

### 第八步：量化库里的距离映射

量化打分器 `QuantizedQueryScorer::new` 先把查询 preprocess，再用 `TElement::quantization_preprocess(quantization_config, TMetric::distance(), query)` 转成量化域，最后 `encode_query` 编码成查表结构。量化库侧 `EncodedVectorsU8` 按 `DistanceType` 决定打分公式：Dot/Cosine/L2 走点积内核，L1 走绝对差内核；并在 `postprocess_score` 里按度量乘回 `alpha²` 或 `alpha` 的缩放，再加 query/vector 的偏移常数。这段映射保证量化后的近似分与原始度量同序，但数值因量化误差而偏移——这正是重打分要纠正的部分。

<figure class="wiki-viz" data-viz="qdrant-distance-score-diff" data-kind="state-diff" data-title="同一查询在相似度型与距离型度量下的返回集差异"></figure>

## 一次操作里数据怎么变

拿一个三维查询 `q=[1,0,0]` 与两个点 `a=[1,0,0]`、`b=[0.5,0.866,0]`（b 与 q 夹角 60°）走四种度量：

| 度量 | preprocess 后 q | q·a 原始分 | q·b 原始分 | 方向 | Top1 |
|---|---|---|---|---|---|
| Cosine | `[1,0,0]`（已是单位） | 1.0 | 0.5 | LargeBetter | a |
| Dot | 原样 | 1.0 | 0.5 | LargeBetter | a |
| Euclid | 原样 | -0（距离 0） | -0.75（距离 ≈0.866） | SmallBetter | a |
| Manhattan | 原样 | -0（距离 0） | -0.5（距离 0.5） | SmallBetter | a |

这组数据里四种度量的 Top1 都是 a，但分数含义完全不同：Cosine 的 1.0 是夹角余弦，Dot 的 1.0 是内积量纲，Euclid 对外是距离 0，Manhattan 对外是距离 0。注意 q 已经是单位向量，所以 Dot 与 Cosine 在这个特例里分数相同——一旦库向量不是单位长度，两者立刻分道扬镳。Euclid 与 Manhattan 的内部分是负数，对外经 postprocess 才变成非负距离；段内优先队列按"分数大者优先"存放时，负平方和 -0.75 排在 -0 之后，恰好对应距离 0.866 大于 0，方向仍然正确。这说明内部表示虽然反直觉，但只要排序方向一致，TopK 结果就是对的——混乱只发生在用户拿内部数值当距离读，或者拿同一个阈值套到不同度量上的时候。

### 归一化为什么让 Cosine 退化为内积

把 b 换成 `[10, 0, 0]`（与 q 同方向但长度 10）：Cosine 下 preprocess 把 b 归一化成 `[1,0,0]`，内积得 1.0；Dot 下内积得 10。两者排序方向一致（都是 b 更"大"），但量纲差一个数量级。Cosine 的归一化发生在 preprocess，所以查询与库向量都被压到单位球面上，之后的 similarity 就是普通内积——这是"余弦等价内积的前提"。如果只归一化查询而不归一化库向量，等价不成立，所以源码在写入与查询两侧都做 preprocess。

### 阈值的方向陷阱

`score_threshold` 的实现统一是"保留 score >= threshold 的点"。在 Cosine/Dot 下这符合"相似度至少多少"的直觉；在 Euclid/Manhattan 下，分数是对外距离（越小越近），`>= 0.7` 实际保留的是距离大于等于 0.7 的远点。想在距离型度量里表达"距离不超过 0.7"，这个 API 语义并不直接支持——需要理解方向的反转。这就是"选错度量是结果集错误"的具体表现：不是排序差一点，而是整个返回集反过来了。

### 一次完整查询里度量的三处落点

把上面两点串起来看：写入时 `preprocess_vector` 把库向量变成对应度量的输入域（Cosine 归一化，其余原样）；查询构造时打分器对查询向量做同样预处理；段内打分用 `similarity` 得原始分并用 `distance_order()` 决定谁排前面；多分片归并再用同一个 `Order` 选比较器；最后对外 `postprocess_score` 把原始分变成用户读到的距离或相似度。同一份 `Distance` 配置在五个位置被读取，任何一处漏用或误用都会让排序或阈值出错——这也是为什么把方向和变换集中在 `Distance`/`Metric` 两个类型上，而不是散落在各调用点。

## 关键取舍

**Cosine 归一化前移，换掉热路径的除法。** 把 L2 归一化放进 preprocess，similarity 退化成内积，避免每次比较都开方。代价是向量在进入存储时被改写，外界拿到的不是原始向量；且写入与查询两侧都必须做 preprocess，漏一侧等价就不成立。

**保留四种度量的原始量纲，不强行统一。** 用户能读到"真正的"内积或距离，但必须自己理解每个度量的分数范围与方向。统一量纲（比如全转成 0-1 相似度）会让阈值语义一致，但会丢失度量的物理含义。qdrant 选择保留差异，把方向作为 `Order` 元数据贯穿各层。

**排序用原始分，输出才 postprocess。** postprocess 是单调变换，排序不变，所以段内可以更快；但对外分数与内部分数数值不同，排障时要区分"段内原始分"与"API 返回分"。

**SIMD 分派封装在 Metric 内部。** 四种公式各写标量/AVX/SSE/NEON 多份实现，调用方只看到 `TMetric::similarity`。代价是代码体量大，收益是热路径零分支、按机器能力取最快内核。

## 边界与常见误解

- **以为 Cosine 分数在 0 到 1。** 不对。`similarity` 是归一化内积，范围 [-1,1]，可以是负数（夹角 > 90°）；只有归一化后同方向才是 1。
- **以为 Dot 分数有固定上界。** 没有。内积量纲取决于向量模长，可以是几十上百，`score_threshold=0.5` 对 Dot 几乎不过滤。
- **以为 Euclid 的分数越大越近。** 反过来。内部是负平方和（越接近 0 越近），对外 postprocess 后是距离（越小越近），`distance_order()` 返回 `SmallBetter`。
- **以为 `score_threshold >= x` 在所有度量下都表示"至少多相似"。** 不是。距离型度量（Euclid/Manhattan）分数越小越近，`>=` 保留的是远点，语义反转。
- **以为 postprocess 在每次打分时都做。** 不是。段内排序用原始分，`postprocess` 只在对外返回时调用；两者数值不同但同序。
- **以为 Cosine 只归一化查询向量。** 两边都做。`preprocess_vector` 在写入与查询构造时都被调用，单边归一化不成立。
- **以为 Distance 映射进量化库后排序方向也变了。** 没有。`quantization::DistanceType` 只决定打分公式，`Order` 仍由 `Distance::distance_order()` 给出，两层各管各的。
- **以为 `distance_order()` 只用于段内排序。** 它同样驱动跨分片归并（`kmerge_by`）与欠采样检测，是贯穿段/分片/集合三层的元数据。
- **以为 `postprocess` 是 `Metric` trait 的一部分。** 不是。它在独立的 `MetricPostProcessing` trait 上，`Distance::postprocess_score` 要额外绑定 `CosineMetric: MetricPostProcessing` 这类约束才能调用；段内热路径只依赖 `Metric::similarity`，不碰显示层的变换。
- **以为归一化会被重复应用而漂移。** 不会。`cosine_preprocess` 用 `is_length_zero_or_normalized` 判断，零向量或已归一化（与 1.0 差 ≤ 1e-6）就原样返回；单测 `test_cosine_stable_preprocessing` 用 1500 维向量反复 preprocess 验证逐位稳定。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/types.rs` | `Distance` | 四度量枚举与 `postprocess_score`、`preprocess_vector`、`distance_order` |
| `lib/segment/src/types.rs` | `Order` | `LargeBetter`/`SmallBetter` 排序方向 |
| `lib/segment/src/spaces/simple.rs` | `CosineMetric` | preprocess 归一化、similarity 走内积 |
| `lib/segment/src/spaces/simple.rs` | `DotProductMetric` | 内积 similarity，恒等 postprocess |
| `lib/segment/src/spaces/simple.rs` | `EuclidMetric` | 负平方和 similarity，开方 postprocess |
| `lib/segment/src/spaces/simple.rs` | `ManhattanMetric` | 负绝对差和 similarity，取绝对值 postprocess |
| `lib/segment/src/spaces/metric.rs` | `Metric` | `similarity`/`preprocess`/`postprocess` 三方法契约 |
| `lib/segment/src/vector_storage/query_scorer/metric_query_scorer.rs` | `MetricQueryScorer` | 段内原始分打分器 |
| `lib/segment/src/vector_storage/raw_scorer.rs` | `new_scorer_with_metric` | 按 `Distance` 固化 `TMetric` 类型参数 |
| `lib/collection/src/collection/search.rs` | `distance_order` | 跨分片归并按方向选 `kmerge_by` |
| `lib/shard/src/query/text.rs` | `cut_at_threshold` | `score >= threshold` 的阈值过滤 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`types.rs`、`spaces/simple.rs`、`collection/search.rs` 的直接出处。
- [Qdrant 距离度量文档](https://qdrant.tech/documentation/concepts/vectors/#distance-metrics)：四度量的用户侧说明与选型建议。
- [Cosine similarity 与内积的关系（Wikipedia）](https://en.wikipedia.org/wiki/Cosine_similarity)：归一化后余弦等价内积的数学依据。

## 与主核 / AI 的关系

主核（`engine/db/`）若要实现向量检索，这一页提供四条可迁移的经验。

1. **把度量抽成"算分+预处理+方向"三件套。** `Distance` + `Metric` + `Order` 把公式、变换、排序分开，上层只认枚举。给 agent 写检索库时，别把距离公式和排序方向揉在一个函数里。
2. **能前移的变换就前移。** Cosine 的归一化放进 preprocess，让热路径 similarity 退化成内积。给 agent 优化热路径时，先找"每次都做但结果不变"的计算，挪到写入/构造期。
3. **排序方向与阈值语义要显式。** `score_threshold >= x` 在距离型度量下语义反转，这是最容易被误用的地方。给 agent 设计过滤 API 时，要么统一方向，要么让阈值语义随度量走并写进文档。
4. **原始分与对外分分开。** 段内用原始分排序、对外才 postprocess，单调变换保证次序一致。给 agent 写打分链路时，明确每层分数的量纲，避免"排障时发现两处分数对不上"。
