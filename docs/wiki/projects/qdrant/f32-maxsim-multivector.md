---
project: qdrant
feature: maxsim-multivector
title: MaxSim 多向量搜索：MultiVector 逐向量聚合
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/vector_storage/query_scorer/mod.rs
    symbols: [score_max_similarity, score_multi, MultiVectorComparator, MultiVectorConfig]
  - path: lib/segment/src/types.rs
    symbols: [MultiVectorConfig, MultiVectorComparator, VectorDataConfig, check_compatible]
  - path: lib/segment/src/vector_storage/multi_dense/appendable_mmap_multi_dense_vector_storage.rs
    symbols: [AppendableMmapMultiDenseVectorStorage, MultivectorMmapOffset, insert_multi_native, read_multi_vector, flattened_to_multi_vector]
  - path: lib/segment/src/vector_storage/query_scorer/multi_metric_query_scorer.rs
    symbols: [MultiMetricQueryScorer, score_multi, score_ref, HwScale]
  - path: lib/segment/src/vector_storage/raw_scorer.rs
    symbols: [raw_multi_scorer_impl, new_multi_scorer_with_metric, RawScorerBuilder, raw_scorer_from_query_scorer]
  - path: lib/segment/src/vector_storage/vector_storage_base.rs
    symbols: [MultiVectorStorageRead, MultiVectorStorage, get_multi, with_multi_bytes_opt]
  - path: lib/segment/src/vector_storage/quantized/quantized_multivector_storage/mod.rs
    symbols: [QuantizedMultivectorStorage, for_each_in_multi_batch, score_vector_max_similarity, score_point_max_similarity]
---

# MaxSim 多向量搜索：MultiVector 逐向量聚合

## 先讲个场景

你为一个文档检索系统建集合。每篇文档不是一条向量，而是十几个 token 级向量——标题、每段首句、若干关键词各一条——这就是 ColBERT 式的"多向量表示"。查询同样被切成几条 token 向量。你想问的是"查询里每个词，能否在文档里找到一个很贴近的词"，再把所有词的匹配程度加起来，而不是把整篇文档压成一条向量直接算一次余弦。传统单向量搜索做不到这件事：它把文档的所有语义挤进一个点，细粒度的局部匹配会被平均掉。

qdrant 给这条路开了专门的口子：建集合时给向量配置声明 `multivector_config`，声明比较器是 `MultiVectorComparator::MaxSim`；写入时一个点带一组长度不定的向量；查询时对每条查询向量，在文档的那组向量里找相似度最大的一条，取这个最大值，最后把所有查询向量的最大值加总。这就是 MaxSim 打分——先逐条取最大，再跨条求和。

这里有三个容易被低估的问题。第一，打分不是一条公式而是一段双层循环：外层遍历查询向量、内层遍历文档向量，复杂度是两者条数之积，源码里甚至用 `HwScale` 记账这个乘积。第二，文档侧的点每条向量数不一样，`MultivectorMmapOffset` 用一条定长偏移记录描述"从第几条开始、有几条、预留多少容量"，所以变长多向量能变长索取而不浪费。第三，MaxSim 有原始存储和量化存储两份同名实现，图搜索里走的是量化码的近似 MaxSim，重打分才切回原始向量——但两者共享同一个比较器枚举。这一页从 `score_max_similarity` 的双层循环出发，一路拆到偏移表布局、打分器分派和量化版的同名实现。

<figure class="wiki-viz" data-viz="qdrant-maxsim-sim-matrix" data-kind="matrix-grid" data-title="查询向量与文档向量的两两相似矩阵：每行取最大列再求和"></figure>

## 一句话职责

`score_max_similarity` 是 `MultiVectorComparator::MaxSim` 的唯一打分实现：它接收两个 `TypedMultiDenseVectorRef`，对查询侧每条向量遍历文档侧所有向量，用 `TMetric::similarity` 求最大相似度（初值 `ScoreType::NEG_INFINITY`），再把每个查询向量的最大值累加成一个 `ScoreType`；`score_multi` 按 `MultiVectorConfig.comparator` 把它接到原始与量化两条打分路径上。

## 机制是什么

### 它解决什么

**第一，把"整体相似"换成"局部最佳匹配的求和"。** 单向量搜索算一次 similarity(query, doc)，多向量搜索算 sum over q of max over d of similarity(q_i, d_j)。这个改动让查询里的每个词都能独立在文档里找它的最佳落点：一个查询词哪怕只和文档里某一句强相关，也能贡献一个高分，而不会被文档里其他无关句子稀释。源码注释把它明确指向 ColBERT 论文（arXiv:2112.01488 的 figure 1）。

**第二，把变长序列变成可随机访问的平铺存储。** 一个点的多向量条数不固定，如果每点一个 Vec 会让 mmap 文件布局很难管理。qdrant 的做法是把所有点的所有内层向量按行平铺进一个 `ChunkedVectors`，再单独用一张偏移表 `BufferedOffsets` 存每个点的 `MultivectorMmapOffset`（`offset`、`count`、`capacity` 三个 u32）。读某个点时先查偏移表拿到起点和条数，再去平铺存储里 `get_many` 一段连续切片。变长索取因此变成两次定长查表。

**第三，让同一套比较器贯穿原始与量化两条路径。** `MultiVectorComparator` 目前只有一个变体 `MaxSim`（且是 `#[default]`），`score_multi` 按它分派，原始打分器 `MultiMetricQueryScorer` 和量化存储 `QuantizedMultivectorStorage` 都读同一个 `multi_vector_config`。这意味着"用哪种聚合规则"是配置层的决定，存储层只负责提供可遍历的向量集合。

### 它不解决什么

- **不等价于原版 ColBERT 的欧氏分数。** 源码注释明确写了免责声明：欧氏空间下这里不做 postprocess 步骤，score 数值与原版不同，但排序相同——这是出于性能和复杂排序顺序的考虑。所以拿 MaxSim 分数当绝对相似度阈值要小心。
- **不限制点数与每点向量数。** 打分是乘积级复杂度，一个查询向量数是 Q、文档点数 N、每点向量数 D，一次全扫描是 O(N·Q·D)。配置里没有给 Q 或 D 上限，成本由使用者自己承担。
- **不替你切分 token。** qdrant 只存你给的多向量，查询向量怎么来、文档向量怎么切，是上层模型的事。
- **不改变距离度量的排序方向。** MaxSim 内部用的是 `TMetric::similarity`，排序方向仍由 `Distance` 决定（详见距离度量页），MaxSim 只负责聚合，不负责方向。

### 上下游是谁

- **上游**：集合配置里的 `VectorParams.multivector_config`（`operations/types.rs` 中声明）与段内 `VectorDataConfig.multivector_config`，建段时把配置传给 `open_appendable_memmap_multi_vector_storage`；写入时一个点的多向量经 `insert_multi_native` 落进存储。
- **下游**：`RawScorerBuilder::build_raw_scorer` 按 `VectorStorageEnum` 的变体分派——多向量变体走 `raw_multi_scorer_impl`，再按 `Distance` 选 `TMetric`，按查询类型选 `MultiMetricQueryScorer` 或 `MultiCustomQueryScorer`。
- **邻居**：量化路径的 `QuantizedMultivectorStorage` 有 `score_vector_max_similarity` 与 `score_point_max_similarity` 两份定制实现；`QuantizedVectorsRead` 决定搜索时是否走量化码；`HwScale` 记录打分时的 CPU 与 IO 工作量。

## 数据结构长什么样

### 比较器配置：一个只有一个变体的枚举

```rust
pub struct MultiVectorConfig {
    pub comparator: MultiVectorComparator,
}

pub enum MultiVectorComparator {
    #[default]
    MaxSim,
}
```

`MultiVectorConfig` 只有 `comparator` 一个字段，`MultiVectorComparator` 目前只有 `MaxSim` 一个变体且是默认值。`check_compatible` 只检查一件事：两边的 comparator 是否相等，不等就返回带 `Incompatible configs` 的错误。这个枚举虽然只有一个变体，但它是扩展点——将来加第二种聚合规则时，`score_multi` 的 match 和存储侧的 match 都要跟着加分支。配置在 `types.rs` 里以 `#[serde(rename_all = "snake_case")]` 序列化，`VectorDataConfig.multivector_config` 是 `Option<MultiVectorConfig>`：空表示这是普通单向量，非空才走多向量路径。

### 偏移记录：三个 u32 描述一段变长向量

```rust
#[repr(C)]
pub struct MultivectorMmapOffset {
    pub offset: u32,
    pub count: u32,
    pub capacity: u32,
}
```

三个字段分别是：在平铺向量存储里的起始行号、当前实际向量条数、这次分配预留的容量。`#[repr(C)]` 加 `Pod`/`Zeroable` 让它可以原样落进 mmap 文件。`vectors` 与 `offsets` 是两组 `ChunkedVectors`，分别写到 `vectors/`、`offsets/` 子目录，删除标记放到 `deleted/`（`VECTORS_DIR_PATH`、`OFFSETS_DIR_PATH`、`DELETED_DIR_PATH` 三个常量）。读路径 `read_multi_vector` 和 `AppendableMmapMultiDenseVectorStorage::get_multi_opt` 都先取偏移记录，再用 `offset` 与 `count` 去平铺存储里取 `get_many`，最后用 `flattened_to_multi_vector` 包成带 `dim` 的引用。

<figure class="wiki-viz" data-viz="qdrant-maxsim-multivector-layout" data-kind="array-segments" data-title="一点多条向量的变长存储：偏移表切分平铺向量段"></figure>

### 平铺向量与视图：从字节片到多向量引用

`TypedMultiDenseVectorRef` 持有一个 `flattened_vectors: Cow<'_, [T]>` 和 `dim`，`multi_vectors()` 用定长分块迭代器把它切成一条条内层向量，`vectors_count()` 给出条数。`flattened_to_multi_vector` 根据传入的 `Cow` 是借用还是拥有，分别产出 `CowMultiVector::Borrowed` 或 `CowMultiVector::Owned`——这一点很关键：读 mmap 时走借用，零拷贝；查询向量预处理后走拥有。`MultiVectorStorageRead::with_multi_bytes_opt` 更进一步，用 `bytemuck::cast_slice` 把内层向量直接当原始字节片交给打分器，省掉逐维访问。

### 打分器的类型参数

`MultiMetricQueryScorer<'a, TElement, TMetric, TVectorStorage>` 有四个参数：元素类型（f32/u8/f16）、度量类型（四个 Metric 实现之一）、存储类型（实现 `MultiVectorStorageRead`）和生命周期。它持有三条数据：`query: TypedMultiDenseVector<TElement>`（已预处理的查询多向量）、`vector_storage` 引用、以及一个 `HwScale` 记账器。与之相对的 `MultiCustomQueryScorer` 处理 `RecoBestScore`、`RecoSumScores`、`Discover`、`Context` 这些非 Nearest 查询类型，最终都折回 `score_multi`。

### 量化副本的偏移表

`QuantizedMultivectorStorage` 自己也有一张偏移表。它的 `for_each_in_multi_batch` 把一批点的偏移展开成两个对齐数组：`sub_vector_offsets`（每个内层量化向量的存储偏移）和 `owners`（记录这个内层向量属于哪个点、该点一共几条）。源码注释说这是对批量读量的优化：一次批量 Pass 读完所有内层码，再按 `owner` 重新分组回每个点的多向量。它同样 `match self.multi_vector_config.comparator`，`MaxSim` 分支什么也不做——因为目前只有这一个变体，写这个 match 是为了将来扩展时编译期提醒。

### 三种存储变体共享同一份布局

`open_appendable_memmap_multi_vector_storage` 按 `VectorStorageDatatype` 分派到 f32、u8、f16 与 turbo 四种元素类型，但无论哪种，偏移表与平铺向量的两段式布局都不变。区别只在平铺数组里每个内层向量占多少字节、打分时走哪个 `Metric<TElement>` 实现。这意味着优化器把可追加段换成只读段、或者把元素类型从 f32 换成 u8 时，多向量的寻址代码一行都不用改：变的只是"取出来的一段字节怎么解释"。`VectorStorageEnum` 里那串 `MultiDense*` 变体（`MultiDenseVolatile`、`MultiDenseAppendableMemmap` 系列、`MultiDenseTurbo`）与带多向量配置的 `EmptyDense`，本质都是同一份布局的不同元素宽度与可写性组合。

## 怎么实现的

### 第一步：建集合时把比较器写进配置

多向量能力从配置层开始。`VectorParams`（在 `lib/collection/src/operations/types.rs`）带一个 `multivector_config: Option<MultiVectorConfig>`：非空时，这个向量字段按多向量解释，一个点要提供一组内层向量；为空则是普通稠密/稀疏向量。段内对应 `VectorDataConfig.multivector_config`。`MultiVectorConfig::check_compatible` 在写入与加载时校验比较器一致——目前只有一个变体，所以这条检查实际永远通过，但它把"比较器是配置的一部分"这件事固定了下来。

### 第二步：建段时按配置选存储实现

`open_appendable_memmap_multi_vector_storage` 接收 `storage_element_type`、`dim`、`distance`、`multi_vector_config`、`madvise`、`populate` 六个参数，按元素类型分派到 full（f32）、byte（u8）、half（f16）或 turbo 四个实现。四个实现都把 `multi_vector_config` 存进结构体，并挂上 `vectors`、`offsets`、`deleted` 三份结构。注意这里 `Distance` 与 `MultiVectorConfig` 是并列的两份信息：前者决定内层向量怎么算相似度，后者决定多条相似度怎么聚合。

### 第三步：写入一条多向量点

`insert_multi_native` 是写入核心。它先 `assert_eq!(multi_vector.dim, self.vectors.dim())` 确认内层维度一致——一个点里所有内层向量必须同维。然后取这个点当前的偏移记录（没有就 `unwrap_or_default` 成全零）。接着分两支：如果新向量的 `vectors_count()` 大于已有 `capacity`，就在平铺存储末尾追加一段，`offset` 设为旧的 `vectors.len()`，`count` 与 `capacity` 都设为新条数；否则复用原来的起点，只把 `count` 更新成新条数、保留 `capacity`。最后 `vectors.insert_many` 把平铺数据写到起点，`offsets.set` 写回偏移记录，`set_deleted(key, false)` 清除删除标记。"容量足够就原地写、不够才搬家"这条规则，让同一个点反复更新时只要条数不超上次容量，就不必重新分配平铺空间。

### 第四步：读取一条多向量点

`get_multi_opt` 先 `self.offsets.get::<P>(key)` 拿偏移记录（这里 `P: AccessPattern` 是 `Random` 或 `Sequential`，让 mmap 按访问模式选择预取策略），再用 `offset` 与 `count` 调 `vectors.get_many::<P>`，把连续切片交给 `flattened_to_multi_vector`。只读段里的 `read_multi_vector` 走完全相同的两步，只是从 `ReadOnlyChunkedVectors` 读——源码注释说明两种变体共享磁盘布局，只有可写性不同。这就是为什么优化器把可追加段换成只读段后，多向量读取代码不用改。

### 第五步：查询向量先逐条预处理

`MultiMetricQueryScorer::new` 遍历查询多向量的每一条内层向量，做 `TMetric::preprocess(slice.to_vec())`，把所有预处理结果拼进一个新的 `MultiDenseVectorInternal`，再用 `TElement::from_float_multivector` 转成目标元素类型。对 Cosine 来说，preprocess 就是归一化（见距离度量页），于是每条查询内层向量都变成单位向量。预处理只发生在查询构造期一次，不在打分热路径里重复。构造器还记录了 `HwScale`：`cpu` 是 `query.dim × size_of::<TElement>()`，`vector_io_read` 在存储是 cold 时才算一次向量读取量。

### 第六步：核心打分——双层循环取最大再求和

`score_max_similarity` 是整个机制的落点。它先 `debug_assert!` 两边都非空，然后 `let mut sum = 0.0`，进入外层循环 `for dense_a in multi_dense_a.multi_vectors()`：每条查询向量先把 `max_sim` 置为 `ScoreType::NEG_INFINITY`，内层 `for dense_b in multi_dense_b.multi_vectors()` 逐条算 `TMetric::similarity(dense_a, dense_b)`，比当前 `max_sim` 大就更新——源码注释写明这是"manual `max_by` for performance"， deliberately 不用迭代器的 `max_by` 以免闭包开销。内层结束后 `sum += max_sim`。外层结束返回 `sum`。整个函数没有额外的分支、没有提前退出，就是一个乘积级的嵌套循环。用 `NEG_INFINITY` 作初值是必要的：相似度可能是负数（例如内积），用 0 作初值会让"所有文档向量都比查询更差"的情况被算成 0，错误地抬高分数。

### 第七步：score_multi 按比较器分派

`score_multi` 是一个薄薄的 match：`match multi_vector_config.comparator`，`MultiVectorComparator::MaxSim` 分支调用 `score_max_similarity::<T, TMetric>`。它存在的意义是把"配置里的比较器"翻译成"具体的打分函数"，让调用方不需要知道用的是哪种聚合。今天只有一个分支，但这层抽象保留了未来加 `SumSim`、`MeanSim` 之类规则的位置。

### 第八步：按距离度量与查询类型搭打分器

`raw_multi_scorer_impl` 先 `match vector_storage.distance()`，四种 `Distance` 分别绑到 `CosineMetric`、`EuclidMetric`、`DotProductMetric`、`ManhattanMetric`；再进 `new_multi_scorer_with_metric`，按 `QueryVector` 的变体分派：`Nearest` 造 `MultiMetricQueryScorer`，`RecommendBestScore`、`RecommendSumScores`、`Discover`、`Context` 都造 `MultiCustomQueryScorer`。`new_multi_scorer_with_metric` 的泛型约束要求四种 Metric 都能作用于 `TElement`——这就是 f32/u8/f16 三种元素类型各自要为四种度量实现 `Metric` 的原因。最外层 `new_raw_scorer` 遇到 `VectorStorageEnum` 的多向量变体（包括 `MultiDenseAppendableMemmap` 系列、`MultiDenseTurbo`、以及带多向量配置的 `EmptyDense`）都调到这条路径。

### 第九步：批量打分与内部打分

实现 `QueryScorer` 时，`score_stored_batch` 用 `vector_storage.for_each_in_batch_multi(ids, ...)` 逐点回调，把 `score_ref` 的结果写进 `scores[idx]`；`score_internal` 则用 `get_multi::<Random>` 取两个点的多向量，直接 `score_multi` 比较——这是建 HNSW 图时"点与点距离"的来源。`score_ref` 把自己已预处理好的 query 当 `multi_dense_a`、把存储侧的向量当 `multi_dense_b`。`HwScale.cpu` 在 `score_multi` 之前累加 `a.vectors_count() * b.vectors_count()`，把这次比较的乘积级成本记进账本，供上层做代价统计。

### 第十步：量化路径的同名实现

`QuantizedMultivectorStorage` 不复用 `score_max_similarity`，而是自己实现两份：`score_vector_max_similarity`（对一段已取出的量化多向量打分）与 `score_point_max_similarity`（按 point_id 查偏移再打分）。两者都走 MaxSim 语义，但操作的是量化码的近似相似度。`score_points_batch_in_mem_like` 与 `score_points_batch_uring_like` 分别针对内存型与远程型存储：前者逐点调 `score_point_max_similarity` 并把读失败记进 `Cell` 延后返回，后者用 `for_each_in_multi_batch` 一次性批量读所有内层码再按 `owners` 分组。两条批量路径都先 `match self.multi_vector_config.comparator` 确认是 `MaxSim`——虽然当前是空操作，但它保证量化路径与原始路径读的是同一份比较器配置。

### 第十一步：图搜索与重打分各自取一条路径

搜索开始时，`RawScorerBuilder::build_raw_scorer` 根据是否启用量化决定用 `QuantizedQueryScorer` 还是原始 `MultiMetricQueryScorer`／`MultiCustomQueryScorer`。若 `is_quantized_search` 为真，图游走阶段用量化码算近似 MaxSim，一次能多捞候选；收尾重打分时，`postprocess_search_result` 用 `FilteredScorer::new` 建一个"无量化存储"的原始打分器，对候选点重算精确 MaxSim 再排序截断。于是同一个点在图搜索阶段拿到的是近似分、在重打分阶段拿到的是原始分，但两阶段的聚合规则都是 MaxSim——这正是比较器配置贯穿两条路径的价值。

<figure class="wiki-viz" data-viz="qdrant-maxsim-accumulate-steps" data-kind="step-machine" data-title="逐条查询向量找最佳文档向量并累加：分数偏向局部匹配"></figure>

## 一次操作里数据怎么变

拿一个三点集合走一遍 MaxSim：内层维度 4，查询两条向量 `[q1, q2]`，点 A 有三条内层 `[a1, a2, a3]`，点 B 有两条 `[b1, b2]`。为便于看清，假设相似度就是内积且已归一化。

| 步 | 动作 | 数据结构状态 | 分数 |
|---|---|---|---|
| 0 | 建集合声明 `multivector_config` | `VectorDataConfig.multivector_config = Some(MaxSim)` | — |
| 1 | 写入点 A（3 条） | 偏移表 A = `{offset:0, count:3, capacity:3}`，平铺向量 0..3 | — |
| 2 | 写入点 B（2 条） | 偏移表 B = `{offset:3, count:2, capacity:2}`，平铺向量 3..5 | — |
| 3 | 构造查询打分器 | `query = [q1, q2]` 各已 preprocess，`HwScale.cpu` 记 2×4 | — |
| 4 | q1 对 A 的内层循环 | max over a1,a2,a3 取最大，假设 a2 最佳 | max1 |
| 5 | q2 对 A 的内层循环 | max over a1,a2,a3 取最大，假设 a3 最佳 | max1+max2 |
| 6 | 对 B 重复 | 两条查询各取 b1/b2 中的最大 | A、B 各一个 sum |
| 7 | 排序截断 | 按 `Distance` 的 `Order` 排 TopK | 最终返回 |

第 1、2 步解释了变长存储：A 三条、B 两条，平铺到一个数组里，偏移表用 `offset` 与 `count` 切段。若后来把 A 更新成四条（超过 capacity 3），`insert_multi_native` 会把 A 搬到平铺数组末尾并给 capacity 4，旧空间留作空洞——这就是"变长索取"的代价：搬家会留洞，但读取永远只需一次偏移查表加一次连续取段。

第 4、5 步是 MaxSim 的精髓：q1 和 q2 各自独立挑最佳文档向量，q1 的最佳是 a2、q2 的最佳是 a3，两者从未比较过。这意味着分数偏向"每个查询词都至少有一句文档匹配得上"，而不是"文档整体朝向查询方向"。一个只在某一句强相关的查询词照样能贡献高分，这正是细粒度匹配的来源，也是它和单向量平均化的根本区别。

### 复杂度账：一次查询到底算多少次相似度

设查询 Q 条、文档点 N 个、每点平均 D 条内层向量，则一次全扫描是 N×Q×D 次 `similarity`，外加 N 次偏移查表。图搜索把 N 从"全库"压到"访问的候选点"，但每个候选点内部仍是 Q×D 次。量化路径把每次 `similarity` 从浮点逐维乘加换成码表累加，所以能承受更大的候选集，再靠重打分补精度。若 Q 或 D 很大（比如每点几十条 token 向量），这个乘积会迅速主导延迟——这是 MaxSim 最主要的成本来源。

### 量化与原始分数的差异

图搜索阶段用 `score_vector_max_similarity` 得到的是近似分，重打分用 `score_max_similarity` 得到的是精确分（欧氏空间下仍不做 postprocess，所以是"qdrant 版精确分"而非原版 ColBERT 分）。两者排序通常一致，但阈值比较要谨慎：如果用 `score_threshold` 卡近似分，可能和卡精确分得到不同集合；稳妥做法是让量化只负责召回候选，阈值判断放在重打分之后。

## 关键取舍

**取最大再求和，而不是求平均。** 最大值让每个查询向量只需一个好落点就能拿高分，契合"任一词匹配即可"的语义；平均会把单个强匹配摊薄。代价是对噪声词敏感：一个无关查询词若在文档里偶然找到一条相似向量，也会贡献满分。这是召回优先的设计。

**平铺存储加快照式偏移表，而不是每点一个 Vec。** 平铺数组让 mmap 顺序读高效、只读段与可追加段共享布局；偏移表用 `offset`/`count`/`capacity` 三元组把变长问题转成两次定长查表。代价是更新时若条数超过 capacity 就要搬家、留下空洞，长期反复更新会产生碎片。

**量化与原始各写一份 MaxSim，而不是共用一份。** 量化码的相似度算法与浮点不同（码表累加 vs 逐维乘加），共用一份就得在热路径里做类型判断。分开写让各自的内循环最紧，代价是两处都要读 `multi_vector_config`，配置改动必须同步到两边——这也是两边都保留 `match comparator` 的原因。

**不做 postprocess。** 源码明确说欧氏空间下跳过后处理，分数数值与原版 ColBERT 不同但排序相同。这是用"分数不可跨度量比较"换"排序路径简单、性能可控"。使用者因此不能拿这个分数当语义相似度绝对值。

## 边界与常见误解

- **以为 MaxSim 会把所有查询向量拼成一条再算一次相似度。** 不是。它逐条算、逐条取最大、再求和，源码的双层循环就是这个意思；拼成一条是另一种算法。
- **以为分数越高一定代表整体越相似，可以跨度量比较。** 欧氏空间下这里不做 postprocess，分数数值不等于原版 ColBERT 分数；不同 `Distance` 的分数范围与排序方向也不同，不能拿同一个阈值硬套。
- **以为一个点里各层向量维度可以不同。** 不行。`insert_multi_native` 第一行就 `assert_eq!(multi_vector.dim, self.vectors.dim())`，一个向量字段的 `dim` 是全字段统一的。
- **以为改点内向量条数会原地伸缩。** 只有不超过 `capacity` 才原地改 `count`；超过就搬到平铺数组末尾、扩大 capacity，旧位置留洞。
- **以为量化和原始走同一个 `score_max_similarity`。** 不是。量化路径有 `score_vector_max_similarity` 与 `score_point_max_similarity` 自己的实现，只是共享 `MultiVectorComparator::MaxSim` 配置。
- **以为 `MultiVectorComparator` 有多种聚合规则可选。** 当前只有一个 `MaxSim` 变体且是默认值；枚举和 `score_multi` 的 match 是为将来扩展预留的。
- **以为 `MultiCustomQueryScorer` 和 MaxSim 无关。** 有关。推荐、发现、上下文这些查询类型也走 `score_multi` 的 MaxSim 聚合，只是 query 的组合方式不同。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/vector_storage/query_scorer/mod.rs` | `score_max_similarity` | 双层循环：逐查询向量取最大相似度再求和 |
| `lib/segment/src/vector_storage/query_scorer/mod.rs` | `score_multi` | 按 `MultiVectorConfig.comparator` 分派到 MaxSim |
| `lib/segment/src/types.rs` | `MultiVectorComparator` | 比较器枚举，唯一变体 `MaxSim` 且为默认 |
| `lib/segment/src/types.rs` | `MultiVectorConfig` | 比较器配置载体与 `check_compatible` |
| `lib/segment/src/vector_storage/multi_dense/appendable_mmap_multi_dense_vector_storage.rs` | `MultivectorMmapOffset` | `offset`/`count`/`capacity` 三元组偏移记录 |
| `lib/segment/src/vector_storage/multi_dense/appendable_mmap_multi_dense_vector_storage.rs` | `insert_multi_native` | 写入：容量够则原地改 count，不够则搬家 |
| `lib/segment/src/vector_storage/multi_dense/appendable_mmap_multi_dense_vector_storage.rs` | `read_multi_vector` | 只读段按偏移取平铺切片并包装视图 |
| `lib/segment/src/vector_storage/query_scorer/multi_metric_query_scorer.rs` | `MultiMetricQueryScorer` | 查询逐条预处理、批量打分与复杂度记账 |
| `lib/segment/src/vector_storage/raw_scorer.rs` | `raw_multi_scorer_impl` | 按 `Distance` 选 TMetric、按查询类型选打分器 |
| `lib/segment/src/vector_storage/vector_storage_base.rs` | `MultiVectorStorageRead` | 多向量读取契约：`get_multi`、`with_multi_bytes_opt` |
| `lib/segment/src/vector_storage/quantized/quantized_multivector_storage/mod.rs` | `score_vector_max_similarity` | 量化码上的 MaxSim 近似实现 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`query_scorer/mod.rs`、`types.rs`、`appendable_mmap_multi_dense_vector_storage.rs` 的直接出处。
- [ColBERT 论文（arXiv:2112.01488）](https://arxiv.org/pdf/2112.01488.pdf)：`score_max_similarity` 注释引用的 MaxSim 原始定义（figure 1）。
- [Qdrant 向量类型文档](https://qdrant.tech/documentation/concepts/vectors/)：多向量字段与 `multivector_config` 的用户侧配置说明。

## 与主核 / AI 的关系

主核（`engine/db/`）若要做多向量检索，这一页提供四条可迁移的经验。

1. **聚合规则要是配置而不是硬编码。** `MultiVectorComparator` 只有一个变体却仍做成枚举，并在打分与量化两条路径都 `match` 它——给 agent 设计时，把"怎么聚合"抽成一个可注入的策略，未来加规则时不用改热路径。
2. **变长数据优先平铺加快照偏移表。** 两点各存一个 `Vec` 会让 mmap 布局复杂；平铺数组加 `offset/count/capacity` 让读取变成两次定长查表。给 agent 设计变长记录存储时，先把随机访问成本算清楚。
3. **近似与精确要共享语义、分开实现。** 量化与原始各写一份 MaxSim，但读同一份配置；重打分用精确版纠偏。给 agent 写两级检索时，让两级的聚合规则一致，只在计算精度上分层。
4. **热路径的循环不要藏着隐式成本。** `score_max_similarity` 用手动最大值循环、用 `HwScale` 记录乘积级复杂度，把代价摆在明面上。给 agent 写打分代码时，乘积级复杂度要么记进账本，要么设上限，不能默默跑。
