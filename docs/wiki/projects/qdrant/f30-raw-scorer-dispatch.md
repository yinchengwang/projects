---
project: qdrant
feature: raw-scorer-dispatch
title: 打分分工：RawScorer 统一入口与 MetricQueryScorer 原始距
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/vector_storage/raw_scorer.rs
    symbols: [RawScorer, RawScorerImpl, new_raw_scorer, raw_scorer_impl, new_scorer_with_metric, raw_scorer_from_query_scorer]
  - path: lib/segment/src/vector_storage/query_scorer/mod.rs
    symbols: [QueryScorer, QueryScorerBytes, QueryScorerBytesImpl]
  - path: lib/segment/src/vector_storage/query_scorer/metric_query_scorer.rs
    symbols: [MetricQueryScorer, score_stored_batch, score_internal, score_bytes]
  - path: lib/segment/src/vector_storage/query_scorer/sparse_metric_query_scorer.rs
    symbols: [SparseMetricQueryScorer, score_sparse]
  - path: lib/segment/src/vector_storage/quantized/quantized_scorer_builder.rs
    symbols: [QuantizedScorerBuilder, build_quantized_raw_scorer, QuantizedScorerDispatch]
  - path: lib/segment/src/index/hnsw_index/point_scorer.rs
    symbols: [FilteredScorer, score_points_unfiltered, raw_scorer]
  - path: lib/segment/src/index/vector_index_search_common.rs
    symbols: [postprocess_search_result, is_quantized_search]
---

# 打分分工：RawScorer 统一入口与 MetricQueryScorer 原始距

## 先讲个场景

同一个集合里声明了三种向量：一个浮点稠密向量（Cosine 距离）、一个稀疏向量（词项权重）、一个带标量量化的稠密向量。客户端发来一条带 payload 过滤的查询，图搜索每轮从邻居表里取出一批点号，要立刻知道"这些点离查询向量多远"。问题来了：稠密浮点向量要读原始 `f32` 算余弦相似度；稀疏向量只比对非零下标交集；量化向量存的是码字，要查码表算近似距离——三种算距方式的数据布局、SIMD 路径、甚至失败语义都不一样。如果图搜索代码直接调某一种打分函数，就得为每种存储写一份游走逻辑。

qdrant 的答案是把"取距离"这件事收进一个统一接口 `RawScorer`：图搜索、全扫、负样本重排、建图时的内部打分，全都只拿到一个 `Box<dyn RawScorer>`，调用 `score_points(ids, scores)` 就完事。真正决定"怎么算"的是 `new_raw_scorer` 这层分派：它先看存储枚举 `VectorStorageEnum` 选大类（稠密/稀疏/多向量/Turbo/空），再看 `Distance` 选度量，最后看 `QueryVector` 的变体选具体 query scorer。`MetricQueryScorer` 只是其中一条支路——专管浮点稠密向量的原始距离。这一页讲清这个两层分派怎么工作、`MetricQueryScorer` 具体算了什么、以及重打分为什么必须切回原始打分器。

## 一句话职责

`RawScorer` 是段内打分统一抽象，四个方法 `score_points` / `score_point` / `score_internal` / `scorer_bytes` 覆盖"查询对多点""查询对一点""两存点互算""直接对码字节算"四种调用；`RawScorerImpl<TQueryScorer>` 把任意 `QueryScorer` 包装成它；`new_raw_scorer` 按存储类型与查询形态分派出 `MetricQueryScorer`（浮点原始距）、`CustomQueryScorer`（复杂查询）、量化/稀疏/Turbo 各支；`MetricQueryScorer` 在构造期预处理查询并算好硬件预算，批量打分时按 `for_each_in_dense_batch` 逐点调 `TMetric::similarity`。

## 机制是什么

### 分派层只选打分器，不算距离

`new_raw_scorer(query, vector_storage)` 的第一层是一个覆盖 `VectorStorageEnum` 所有变体的 `match`。稠密类（`DenseVolatile`、`DenseMemmap`、`DenseMemmapByte`、`DenseMemmapHalf`、`DenseGraphInline`、`DenseAppendableMemmap`，以及 Linux 下的 `DenseUring`）统一进 `raw_scorer_impl`；Turbo 类进 `raw_turbo_scorer_impl`；稀疏类进 `raw_sparse_scorer_volatile` 或 `raw_sparse_scorer_impl`；多向量类进 `raw_multi_scorer_impl`；`EmptyDense` / `EmptySparse` 按是否带多向量配置再分一次。这个 `match` 里没有一行向量算术——它只是根据存储类型把查询交给对应的构造函数。这就是"换量化存储调用方无感"的原因：调用方始终拿着同一个 trait 对象。

### 第二层：度量与查询形态的笛卡尔分派

`raw_scorer_impl` 按 `vector_storage.distance()` 分四个度量：`CosineMetric`、`EuclidMetric`、`DotProductMetric`、`ManhattanMetric`。每个度量再进 `new_scorer_with_metric`，后者按 `QueryVector` 的变体分派：`Nearest` 用 `MetricQueryScorer`，`RecommendBestScore` / `RecommendSumScores` / `Discover` / `Context` / `FeedbackNaive` 用 `CustomQueryScorer`。也就是说"原始距打分器"只服务最近邻查询；推荐、探索、上下文这些复杂查询形态在 `TMetric` 相同的前提下换的是另一套 query scorer。度量类型与查询形态是两个正交维度，各管一层。

### RawScorer 的四个方法各管一种调用

`score_points(points, scores)` 是主入口：给一批点号，把分数写进等长切片；图搜索每轮拿邻居就是走它。`score_point` 有默认实现——开一个长度为 1 的数组转调 `score_points`，注释说明"打分器按批读存储，单点也走批以统一失败语义"。`score_internal(a, b)` 算两个**已存点**之间的距离，建图启发式（如 `GraphLayersHealer` 补链）靠它；它不像批量接口那样报"读取失败"，文档明确说越界会 panic。`scorer_bytes()` 返回一个可选的 `QueryScorerBytes`，让调用方在已经把向量字节取到手时跳过存储读取——能否支持由 query scorer 的类型级 `SupportsBytes` 决定。

### 调用方拿到的是包装后的 trait 对象

`raw_scorer_from_query_scorer` 把任意 `QueryScorer` 塞进 `RawScorerImpl { query_scorer }` 并装箱成 `Box<dyn RawScorer + 'a>`。`RawScorerImpl` 自己是薄薄一层：`score_points` 转发给 `query_scorer.score_stored_batch`，`score_internal` 转发给同名方法，`scorer_bytes` 用 `QueryScorerBytesImpl::new(&self.query_scorer)` 做类型级判定——`SupportsBytes = True` 的才有 `Some`。`HwScale` 硬件计数器也在这一层累加：`cpu(n)` 记向量算术量，`vector_io_read(n)` 记冷存储的读取量，量化与 Turbo 打分器各自按自己的数据宽度记账。

### MetricQueryScorer 专算浮点原始距

`MetricQueryScorer<'a, TElement, TMetric, TVectorStorage>` 有四个字段：`hw: HwScale`、`vector_storage`、`query: TypedDenseVector<TElement>`、`metric: PhantomData<TMetric>`。构造期做两件事：调 `TMetric::preprocess(query)`（余弦把查询归一化、其它度量原样返回），再把预处理后的浮点查询转成元素类型（`f32`/`f16`/`u8`）并记下"一次打分 = dim × sizeof(element)"的 CPU 预算。`score` 只有一行 `TMetric::similarity(&self.query, v2)`，SIMD 分派发生在 `spaces::simple` 里：x86_64 上按 CPU 特性选 AVX+FMA 或 SSE，aarch64 上选 NEON，都不满足才走标量实现。

### 量化/稀疏/Turbo 走各自的 query scorer

量化存储由 `QuantizedVectors::raw_scorer` 调 `build_quantized_raw_scorer`，后者构造 `QuantizedScorerBuilder`：先按 `VectorStorageDatatype` 分（Float32、Turbo4/8/16 按 f32 预处理，Uint8、Float16 各有自己的元素类型），再按距离分度量，最后按 `QueryVector` 变体产出 `QuantizedQueryScorer` 或 `QuantizedCustomQueryScorer`——底层是查码表算近似距。稀疏分支的 `SparseMetricQueryScorer` 只服务 volatile 存储的 `Nearest`，`score_sparse` 统计两次交集比较次数后调 `SparseVector::score`；`SupportsBytes = False`，因为稀疏向量无法用固定字节布局表达。Turbo 分支的 `TurboQueryScorer` 在构造期预旋转并 SIMD 编码查询（`EncodedQueryTQ`），打分时把开销 delegating 给存储的 `score_query_batch`。

### 它不解决什么

它不负责过滤——payload 与删除检查在 `FilteredScorer` 里，打分器只看点号；它不决定用不用量化——那是 `is_quantized_search` 按 `quantization.ignore` 与 `exact` 判的；它不排序、不截断——`score_points` 按传入顺序写分，结果整理交给上层；它不管生命周期之外的缓存——打分器只借用存储，返回的 `Box<dyn RawScorer + 'a>` 生命周期绑在存储引用上。

<figure class="wiki-viz" data-viz="qdrant-scorer-dispatch-layers" data-kind="arch-layers" data-title="RawScorer 分派层到各类 query scorer 的架构分层"></figure>

### 上下游是谁

上游是三个构造入口：`new_raw_scorer`（按存储枚举分派，给图搜索与建图用）、`RawScorerBuilder::build_raw_scorer`（读写存储通用入口）、`QuantizedVectors::raw_scorer`（量化存储入口）。下游是 `FilteredScorer`（先过滤再 `score_points_unfiltered`）、`BatchFilteredSearcher`（全扫批量打分）、`GraphLayersHealer`（建图期 `score_internal`）与 `postprocess_search_result`（重打分）。邻居是 `QueryScorerBytes` / `QueryScorerBytesImpl`：图内联向量场景把字节直接喂给打分器，省掉一次存储读取。

## 数据结构长什么样

### RawScorer trait 的四个方法

| 方法 | 签名要点 | 语义 | 失败行为 |
|---|---|---|---|
| `score_points` | `(&self, &[PointOffsetType], &mut [ScoreType]) -> OperationResult<()>` | 查询向量对一批存点打分，分数按下标写回 | 可失败（远端存储读失败） |
| `score_point` | 默认实现，长度 1 的批量 | 查询对单点打分 | 同批量 |
| `score_internal` | `(&self, a, b) -> ScoreType` | 两个存点互算距离 | 越界 panic，不返 Result |
| `scorer_bytes` | `-> Option<&dyn QueryScorerBytes>` | 是否支持直接对码字节打分 | 不支持返回 `None` |

`score_point` 的注释点出了设计意图：所有打分器按批读存储，单点只是长度一的批——这样"读失败"在所有调用形态里语义一致。而 `score_internal` 偏偏不走这条，因为它面向建图期的可信点号，走 Result 会给每次启发式比较加错误处理开销。

### MetricQueryScorer 的四个字段

```rust
pub struct MetricQueryScorer<'a, TElement, TMetric, TVectorStorage> {
    hw: HwScale,
    vector_storage: &'a TVectorStorage,
    query: TypedDenseVector<TElement>,
    metric: PhantomData<TMetric>,
}
```

`hw` 记硬件预算：构造时 `cpu = dim * size_of::<TElement>()`，`vector_io_read` 在 `vector_storage.is_cold()` 时同样记一份、否则为零。`query` 存的是**预处理后**的查询：余弦度量在这里归一化，后续每次 `similarity` 不再重复归一。`metric` 只是类型标记——没有运行时字段，度量选择靠泛型单态化，SIMD 分派在 `similarity` 内部按 CPU 特性做。`vector_storage` 是借用，所以打分器不能活得比存储久。

### 四种 query scorer 的能力矩阵

| 打分器 | 服务存储 | 查询形态 | `SupportsBytes` | 算术落点 |
|---|---|---|---|---|
| `MetricQueryScorer` | 稠密原始存储 | `Nearest` | `True` | `TMetric::similarity` 直接算浮点距 |
| `CustomQueryScorer` | 稠密原始存储 | 推荐/探索/上下文/反馈 | 视实现 | 按查询组合多个向量算距 |
| `QuantizedQueryScorer` | 量化存储 | `Nearest` | 视量化编码 | 查码表算近似距 |
| `SparseMetricQueryScorer` | volatile 稀疏存储 | `Nearest` | `False` | `SparseVector::score` 只比交集 |

这张表解释了"换量化存储为什么调用方无感"：所有行都被 `RawScorerImpl` 包成同一个 trait；差异只在 `score_stored_batch` 内部走哪条算术。也解释了重打分为何能切回原始打分器——`postprocess_search_result` 在 rescore 分支里构造 `FilteredScorer` 时传 `None::<&Q>` 作为量化存储，于是 `new_scorer_with_metric` 重新走 `MetricQueryScorer` 这条路。

### QueryScorer 与 QueryScorerBytes 的类型级开关

`QueryScorer` 有四个要求：`score_stored_batch`、`score_internal`、`type SupportsBytes: TBool`、`score_bytes(self, enabled: Self::SupportsBytes, bytes)`。`SupportsBytes` 不是运行时布尔而是类型：`True` 的实现有 `score_bytes` 真实现，`False` 的实现写 `match enabled {}`（不可达分支）来满足穷尽性。`QueryScorerBytesImpl<T>` 用 `#[repr(transparent)]` 包住 `TOption<TQueryScorer>`，只有 `True` 时 `new` 才返回 `Some`——`RawScorerImpl::scorer_bytes()` 直接复用这个判定。这让"这个打分器能不能对裸字节打分"成为编译期事实，而不是运行时 if。

### FilteredScorer 的包装结构

`FilteredScorer` 持有 `raw_scorer: Box<dyn RawScorer>`、`filters: ScorerFilters` 与复用的 `scores_buffer`。它的 `score_points` 先 `check_batched(..., Select::Matches, Rest::Discard)` 原地筛掉不合格点，按 `limit` 截断，再交给 `score_points_unfiltered`——后者扩容缓冲后调 `self.raw_scorer.score_points`。`raw_scorer()` 访问器把底层打分器借出来，供 `GraphLayersHealer` 这类需要 `score_internal` 的调用方使用。打分器对过滤完全无感：它拿到的永远是"已经筛过的点号"。

<figure class="wiki-viz" data-viz="qdrant-scorer-roundtrip" data-kind="sequence-diagram" data-title="一次搜索经 RawScorer 取打分器并反复打分的往返时序"></figure>

## 怎么实现的

### 第一步：入口按存储枚举选大类

`new_raw_scorer` 是函数而不是 trait 方法，参数只有 `query: QueryVector` 与 `vector_storage: &VectorStorageEnum`。它对每个枚举变体调对应的构造：稠密原始类进 `raw_scorer_impl(query, vs)`，Turbo 类进 `raw_turbo_scorer_impl`，稀疏 volatile 类进 `raw_sparse_scorer_volatile`，稀疏 mmap 类进 `raw_sparse_scorer_impl`，多向量类进 `raw_multi_scorer_impl`。测试专用的 `DenseVolatileByte` / `DenseVolatileHalf` 用 `#[cfg(test)]` 挂在稠密分支，Linux 专有的 `DenseUring` 三个变体用 `#[cfg(target_os = "linux")]` 挂在稠密分支——同一份代码在不同平台上编译出的分派表不同，但调用方看到的 trait 完全一致。

### 第二步：稠密类再按距离选度量

`raw_scorer_impl` 的泛型约束要求 `CosineMetric` / `EuclidMetric` / `DotProductMetric` / `ManhattanMetric` 都实现 `Metric<TElement>`。它读 `vector_storage.distance()`，四个 `Distance` 变体分别调 `new_scorer_with_metric::<TElement, CosineMetric, _>` 等。这里做的是"运行时距离枚举 → 泛型类型参数"的转换：一旦选定 `TMetric`，后续所有打分都是单态化的直接调用，虚调用只发生在最外层 `dyn RawScorer`。多向量类有平行的 `raw_multi_scorer_impl` → `new_multi_scorer_with_metric`，差别只在用 `MultiDenseVectorInternal` 与 `MultiVectorStorageRead`。

### 第三步：按查询形态选 query scorer

`new_scorer_with_metric` 的 `match query` 有六个分支。`Nearest(vector)` 最简单：`vector.try_into()?` 转成 `DenseVector`，交给 `MetricQueryScorer::new`，再 `raw_scorer_from_query_scorer` 装箱。其余五个分支先把查询转成对应的强类型（`RecoQuery<DenseVector>`、`DiscoverQuery<DenseVector>`、`ContextQuery<DenseVector>`、`NaiveFeedbackQuery<DenseVector>`），再从 `RecoBestScoreQuery` / `RecoSumScoresQuery` 等构造 `CustomQueryScorer`。`FeedbackNaive` 还要先 `.into_query()` 转成统一查询形态。任何一步的类型转换失败都以 `OperationError` 返回——所以 `new_raw_scorer` 本身是 fallible 的。

### 第四步：MetricQueryScorer 构造期预处理查询

`MetricQueryScorer::new(query, vector_storage)` 先算 `dim = query.len()`，再 `TMetric::preprocess(query)`。余弦度量的 `preprocess` 把向量归一化，这样后续 `similarity` 只需点积；欧氏、曼哈顿、点积度量原样返回。预处理后的 `DenseVector<f32>` 经 `TElement::slice_from_float_cow(Cow::from(...))` 转成目标元素类型——`f32` 直接借用，`f16`/`u8` 要转换。`hw` 同时记下 `cpu = dim * size_of::<TElement>()`：`TElement` 不同，同一维向量的算术预算按字节宽度缩放。构造完成后打分器是不可变的，`&self` 方法天然并发安全。

### 第五步：批量打分走存储批处理接口

`score_stored_batch(ids, scores)` 先 `debug_assert_eq!(ids.len(), scores.len())`，再 `hw.cpu(ids.len())` 与 `hw.vector_io_read(ids.len())` 记账，最后 `self.vector_storage.for_each_in_dense_batch(ids, |idx, vector| { scores[idx] = TMetric::similarity(&self.query, vector); })`。下标映射很讲究：`scores[idx]` 用的是点号本身而不是批内序号，所以调用方传入的 `scores` 切片必须按点号空间定长（在图搜索里这就是复用缓冲的长度）。`for_each_in_dense_batch` 让存储层有机会批量预取——冷存储（mmap/uring）在这里才真正付费，热存储把 `vector_io_read` 记零正是这个意思。

### 第六步：单点、内部与字节三条旁路

`score_point` 是 `RawScorer` 的默认方法：开 `[0.0]` 数组调 `score_points(&[point], ...)`，返回 `score[0]`。`score_internal(a, b)` 在 `MetricQueryScorer` 里读两条存向量 `get_dense::<Random>(point_a/b)` 再 `TMetric::similarity(&v1, &v2)`——`Random` 是访问类型标记，表示随机读而非顺序扫描。`score_bytes(enabled, bytes)` 只在 `SupportsBytes = True` 时可调用，用 `zerocopy::FromBytes` 的 `<[TElement]>::ref_from_bytes(bytes).unwrap()` 把字节当元素切片看，再调 `score`；调用方已经持有字节时省掉存储读取。`scorer_bytes()` 由 `RawScorerImpl` 通过 `QueryScorerBytesImpl::new` 类型级判定后返回——稀疏与多向量打分器返回 `None`，图内联向量路径就走不到这条快路。

### 第七步：量化与稀疏分派为何不同

量化侧 `QuantizedVectors::raw_scorer` 把 `storage_impl`、`quantization_config`、`distance`、`datatype` 一起交给 `build_quantized_raw_scorer`，后者构造 `QuantizedScorerBuilder` 并按 datatype × distance 两层分派到 `build_with_metric`，再由 `QuantizedScorerDispatch::build_metric_scorer` 按存储枚举变体选出 `QuantizedQueryScorer` 或量化 custom 打分器。注意 datatype 里的 Turbo4/8/16 被归到 f32 一组——源码注释说 TurboQuant 源在重量化前已反量化成 f32，所以查询按 `VectorElementType` 预处理。稀疏侧则没有 datatype 这一维，`SparseMetricQueryScorer::new` 只记 `cpu: 1, vector_io_read: 1`，因为 volatile 存储永远在内存；`score_sparse` 按 `min(a.len(), b.len())` 记比较次数后调 `a.score(b).unwrap_or_default()`——交集为空时给默认分，这是稀疏打分独有的失败语义。

### 第八步：重打分切回原始打分器

`postprocess_search_result` 是量化搜索的收尾：先 `is_quantized_search(quantized_vectors, params)` 判断有没有真的启用量化（量化存储存在、`ignore` 为假、`exact` 为假）；`rescore` 取请求里的 `quantization.rescore`，没给就用存储侧 `default_rescoring()`。若为真，它构造一个新的 `FilteredScorer`，注意第四个参数是 `None::<&Q>`——**不传量化存储**，于是底层 `RawScorerBuilder::build_raw_scorer` 会走原始向量存储，重新用 `MetricQueryScorer` 按浮点距给候选打分；随后按分数排序、截断到 `top`。这就是"一边算浮点距一边查码表"的差异所在：量化阶段查码表换速度，重打分阶段回到原始打分器换精度，两次打分通过同一个 `RawScorer` 接口完成，上层只看到一个开关。

<figure class="wiki-viz" data-viz="qdrant-scorer-rescore-diff" data-kind="state-diff" data-title="量化打分与重打分切回原始打分器的差异"></figure>

## 一次操作里数据怎么变

跟踪一次 Cosine、768 维、f32 稠密存储、带量化的搜索：客户端发 `Nearest(q)`，图搜索跑 16 轮，最后 rescore。

| 阶段 | 打分器形态 | 分数来源 | 谁在调用 |
|---|---|---|---|
| 构造 | `new_raw_scorer` → `raw_scorer_impl` → `MetricQueryScorer<CosineMetric>` | 无 | 搜索入口 |
| 预处理 | `query = CosineMetric::preprocess(q)`，`hw.cpu = 768 × 4` | 无 | `MetricQueryScorer::new` |
| 量化搜索 | 量化存储生成 `QuantizedQueryScorer` | 码表近似距 | `FilteredScorer::score_points` 每轮 |
| 候选收集 | `nearest` 里攒下 oversampling 倍的候选 | 近似距排序 | `get_oversampled_top` 定倍数 |
| 重打分 | 新 `FilteredScorer`，量化存储传 `None` → `MetricQueryScorer` | 原始 f32 余弦距 | `postprocess_search_result` |
| 定型 | 按原始距重排、截断到 `top` | 原始距 | `search_result.sort_unstable()` |

关键在三处。第一，`hw.cpu` 记的是"字节量"不是"点数"：`dim × size_of::<TElement>()` 在 f16 存储上自动减半，这让不同数据类型的算力预算可比。第二，同一条查询在量化搜索与重打分里被预处理了两次——一次给量化打分器，一次给原始打分器——但查询向量本身不变，两次结果可对照。第三，`score_point` 的"批量为一"保证稀疏 volatile 存储上找不到向量时会返回 `OperationResult` 错误（源码测试 `score_point(3)` 断言 `is_err()`），而不是 panic——这与 `score_internal` 的 panic 语义形成有意对照。

### 图搜索为什么把它当热路径

图搜索每轮从 `candidates` 弹一个候选、收集未访问邻居、`FilteredScorer::score_points` 打分，一轮一次，`ef_construct` 轮就是几十次。每次都先经过 `dyn RawScorer` 的一次虚调用，再进 `score_stored_batch` 的单态化实现（被量化时不只一次——可能经 `QuantizedQueryScorer` 查表）。代价是虚调用无法内联进游走循环，收益是同一份游走代码适配所有存储；`score_bytes` 快路则让图内联向量场景把已取到的字节直接喂进打分器，省一次存储读。

### 硬件计数器的归属

`HwScale` 在三个地方累加：构造期记"一次打分的基准成本"，`score_stored_batch` 按批长乘一次，`score_internal` 与 `score_bytes` 各记一次。稀疏分支不记 `vector_io_read`（volatile 常驻内存，源码注释说若将来支持磁盘稀疏存储会补上），Turbo 分支按 `quantized_vector_size()` 记。这些计数不是日志，而是反馈给查询调度器的资源账本——同一节点上并发查询按 `cpu` 预算做准入，打分器是这份预算的计量点。

## 关键取舍

### 取舍一：trait 对象而非泛型贯穿全集

打分器以 `Box<dyn RawScorer>` 形式在调用链里传递，虚调用开销换来"存储类型对游走代码完全透明"。若把 `TQueryScorer` 一路泛型化，`GraphLayers`、`BatchFilteredSearcher`、`postprocess_search_result` 都要变成泛型函数，单态化后代码体积随组合数爆炸。代价是热路径上一次无法内联的间接跳转——qdrant 用批量接口把一次虚调用的开销摊到几十个点的打分上。

### 取舍二：两层分派而不是一张大 match

存储类型 × 距离 × 查询形态是三维组合，写成一个大 `match` 会有几十个分支。现在拆成"存储大类 → 度量 → 查询形态"三层，每层只管一个维度，新增度量只改 `raw_scorer_impl` 与量化 builder 的对应分支。代价是调用链变长——排障时要顺着三层找到底是哪一层选错了打分器。

### 取舍三：`SupportsBytes` 用类型级开关

"能不能对字节打分"做成 `TBool` 类型参数，`False` 分支的 `score_bytes` 写不可达 `match enabled {}`，编译期保证不会误调。若做成运行时 bool，每次调用都要判一次、且 `None` 分支要写错误处理。代价是 `QueryScorerBytesImpl` 这套透明包装与 `TOption` 类型体操增加了阅读门槛。

### 取舍四：重打分用新打分器而不是复用量化打分器

`postprocess_search_result` 不试图让量化打分器"算精确值"，而是构造一个全新的、明确不传量化存储的 `FilteredScorer`。这让"近似召回"与"精确重排"两个阶段完全隔离，互不污染状态；代价是候选向量被读两遍、查询被预处理两次。`rescore` 与 `oversampling` 两个旋钮让用户按召回/延迟需求自行取舍。

## 边界与常见误解

- **以为 `RawScorer` 自己算距离。** 它是接口，四个方法都不含算术（除默认 `score_point` 的批处理包装）；真正算距的是 `MetricQueryScorer`、`QuantizedQueryScorer` 等 query scorer。
- **以为 `MetricQueryScorer` 服务所有查询。** 它只服务 `QueryVector::Nearest`；推荐、探索、上下文、反馈这些形态在 `new_scorer_with_metric` 里走 `CustomQueryScorer`。
- **以为 `score_point` 和 `score_internal` 语义相同。** 前者是"查询对存点"、按批量接口走、读失败返回 `OperationResult`；后者是"两个存点互算"、越界直接 panic。
- **以为打分器会做 payload 过滤。** 不会。过滤在 `FilteredScorer` 的 `check_batched` 里，打分器只拿到已经筛过的点号。
- **以为 `scorer_bytes()` 对所有打分器都返回 `Some`。** 只有 `SupportsBytes = True` 的才有；稀疏与多向量打分器返回 `None`，这是类型级判定而非运行时开关。
- **以为量化搜索和重打分用同一个打分器。** 不是。重打分新建 `FilteredScorer` 且量化存储传 `None`，刻意切回原始 `MetricQueryScorer` 算浮点距。
- **以为 `hw.cpu` 记的是打点数。** 记的是字节量 `dim × sizeof(element)`，乘上批长才是这批打分的算术预算；不同元素类型因此可比。
- **以为打分器只服务在线查询。** 建图期同样要用它：`GraphLayersHealer` 在补链时通过 `FilteredScorer::raw_scorer()` 借到底层打分器，用 `score_internal` 算两个存点之间的距离；这条路径没有 payload 过滤、也不写 `scores` 数组，是同一抽象的另一类消费者。
- **以为 `RawScorerImpl` 是空壳。** 它除了转发 `score_points` / `score_internal`，还在 `scorer_bytes()` 里用 `QueryScorerBytesImpl::new(&self.query_scorer)` 做类型级判定：`SupportsBytes = True` 的实现返回 `Some`，其余返回 `None`。这层适配把编译期能力信息带到了运行时的 trait 对象上。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/vector_storage/raw_scorer.rs` | `RawScorer` | 四方法统一抽象与 `score_point` 默认实现 |
| `lib/segment/src/vector_storage/raw_scorer.rs` | `new_raw_scorer` | 按 `VectorStorageEnum` 分派到稠密/稀疏/多向量/Turbo 各支 |
| `lib/segment/src/vector_storage/raw_scorer.rs` | `new_scorer_with_metric` | 按距离与 `QueryVector` 变体选 query scorer |
| `lib/segment/src/vector_storage/query_scorer/mod.rs` | `QueryScorer` | 四个要求与 `SupportsBytes` 类型级开关 |
| `lib/segment/src/vector_storage/query_scorer/metric_query_scorer.rs` | `MetricQueryScorer` | 浮点原始距、构造期预处理与批量打分 |
| `lib/segment/src/vector_storage/query_scorer/sparse_metric_query_scorer.rs` | `SparseMetricQueryScorer` | 稀疏交集打分，`SupportsBytes = False` |
| `lib/segment/src/vector_storage/quantized/quantized_scorer_builder.rs` | `QuantizedScorerBuilder` | 量化 datatype × distance 两层分派 |
| `lib/segment/src/index/hnsw_index/point_scorer.rs` | `FilteredScorer` | 过滤前置与 `score_points_unfiltered` 转发 |
| `lib/segment/src/index/vector_index_search_common.rs` | `postprocess_search_result` | 重打分切回原始打分器 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`raw_scorer.rs`、`metric_query_scorer.rs`、`quantized_scorer_builder.rs` 的直接出处。
- [Qdrant 量化文档](https://qdrant.tech/documentation/guides/quantization/)：量化搜索、`rescore` 与 `oversampling` 的产品说明。
- [Rust 类型级编程模式（typestate）](https://rust-lang.github.io/rfcs/0334-typestate.html)：`SupportsBytes` 用类型参数表达能力背景资料。

## 与主核 / AI 的关系

主核（`engine/db/`）的向量检索若要支持多种存储布局，这一页提供四条可迁移的经验。

1. **统一入口用 trait，分派放到工厂函数。** `RawScorer` 让调用方与存储类型解耦，`new_raw_scorer` 把三维组合收敛到一处。给 agent 设计多后端组件时，把"选哪个实现"集中到工厂，而不是散落在每个调用点。
2. **能力差异做成类型级事实。** `SupportsBytes` 让"能否对裸字节打分"在编译期确定，避免运行时分支与错误处理。给 agent 写可插拔组件时，优先用类型参数表达能力，而不是运行时 bool。
3. **粗排与精排要隔离状态。** 重打分新建一个不含量化存储的打分器，而不是让量化打分器"算精确值"。给 agent 设计两阶段检索时，把近似召回与精确重排做成两个独立构造的对象，阶段之间只传候选点号。
4. **硬件预算要跟着数据宽度走。** `hw.cpu` 按 `dim × sizeof(element)` 记，f16 自动减半。给 agent 写资源账本时，计量单位要用实际字节量而不是逻辑点数，否则不同数据类型的预算不可比。
