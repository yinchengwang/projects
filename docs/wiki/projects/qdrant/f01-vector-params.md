---
project: qdrant
feature: vector-params
title: 集合创建：VectorParams 声明维度与距离
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/operations/types.rs
    symbols: [VectorParams, VectorsConfig, Datatype, VectorParamsDiff]
  - path: lib/segment/src/types.rs
    symbols: [Distance, Order, VectorDataConfig, VectorStorageType, MultiVectorConfig]
  - path: lib/segment/src/common/mod.rs
    symbols: [check_vector, check_named_vectors, check_vector_against_config, WrongVectorDimension]
  - path: lib/segment/src/spaces/simple.rs
    symbols: [CosineMetric, EuclidMetric, cosine_preprocess]
  - path: lib/collection/src/config.rs
    symbols: [CollectionParams, to_base_vector_data, get_distance]
  - path: lib/segment/src/segment/entry.rs
    symbols: [upsert_point, check_named_vectors]
---

# 集合创建：VectorParams 声明维度与距离

## 先讲个场景

你按官方快速入门敲下去第一条建集合命令，`PUT /collections/docs`，body 里只有两个字段：`size: 768`、`distance: "Cosine"`。集合建成了，灌了十万条 768 维向量，检索一切正常。

然后一周后你要给同一套数据加一条新通道——图像向量，512 维，想用欧氏距离。你在同一个集合里加了第二个具名向量 `image`，两个规格并排住着，谁都不干扰谁。这一步很顺，顺到你以为 `vectors` 就是一个数组。

直到某天你的 embedding 服务换了模型，输出从 768 变成 1024，而灌库的脚本没跟着改。批量写入返回的不是「维度不匹配」，而是 `Bad request`，附带一句 `Vector dimension error: expected dim: 768, got 1024`。你回头看错误码，发现它被归到了 `BadInput` 而不是 `ServiceError`——服务端认为这是你的输入错了，不是它自己坏了。

三个疑问接着冒出来。第一，维度这件事到底在哪个环节被拦？是 JSON 反序列化时就不认，还是写进了存储才炸？第二，为什么当初建集合时写下的 `768` 之后再也改不了——`PATCH /collections/docs` 里根本没有 `size` 字段？第三，为什么 `Cosine` 和 `Euclid` 在返回结果里都是「分数越大越靠前」，可一个是余弦相似度、一个是欧氏距离，这两件事的数值方向明明是反的？

这三个问题的答案都在同一份东西里：`VectorParams`。它不是「建集合时填的一个表单」，而是整个集合生命周期内所有点位共享的一份规格声明——维度、度量、存储形式、是否多向量，全部钉死在这份声明里，点自己什么都不带。

## 一句话职责

`VectorParams` 是 qdrant 里「一个向量槽位的规格声明」：`size` 定维度、`distance` 定度量、其余字段（`hnsw_config`、`quantization_config`、`memory`、`datatype`、`multivector_config`）定这个槽位怎么存怎么索引。它被 `VectorsConfig` 包成「单向量」或「具名向量表」两种形态，随集合元数据一起走共识、落盘，然后被降维成 segment 侧的 `VectorDataConfig`；此后每一条写入都要拿自己的长度去和这份声明里的 `size` 对一次，对不上就在进存储之前被拒。

## 机制是什么

### 一份声明，两个名字：`VectorParams` 与 `VectorDataConfig`

理解这一页的关键是分清两个结构体。`VectorParams` 是**用户面**的规格，住在 `lib/collection/src/operations/types.rs`，它承载 API 语义（`on_disk` 这种历史参数、`quantization` 这个别名、`turbo4` 这种压缩数据类型都在这一层）。`VectorDataConfig` 是**引擎面**的规格，住在 `lib/segment/src/types.rs`，它承载存储语义（`storage_type` 是 `VectorStorageType` 枚举，`index` 是 `Indexes`，量化配置已经是解析后的形态）。

两者之间是一次单向投影，代码在 `CollectionParams::to_base_vector_data` 里。这次投影做的不是逐字段搬运，而是**语义降解**：

- `size` 是 `NonZeroU64`，投影时 `size.get() as usize`——用户层用非零整数类型保证不会传 0，引擎层用普通 `usize` 省掉包装。
- `index` 一律填 `Indexes::Plain {}`，也就是「不建索引，全表扫」。这是有意的：刚建出来的集合还没有 HNSW，索引是后台优化器后来加上去的。
- `storage_type` 由 `memory` 反过来推：`memory` 先和废弃的 `on_disk` 合并成最终的内存位置（`Memory::resolve`），再走 `VectorStorageType::appendable_from_memory` 映射成可追加的存储类型（`ChunkedMmap` 或 `InRamChunkedMmap`）。
- `datatype` 从 collection 侧的 `Datatype` 换成 segment 侧的 `VectorStorageDatatype`，两者取值一一对应但类型不同——这是分层边界上的类型隔离。

所以「用户写的 `VectorParams`」和「引擎读的 `VectorDataConfig`」不是同一份数据，是两次序列化之间的一次翻译。这也解释了为什么有些字段只能在用户层出现：`on_disk` 在 1.19 之后被 `memory` 取代并标了 `deprecated`，但引擎侧的 `VectorStorageType` 里从来没有 `on_disk` 这个概念，它只有 `Memory`/`Mmap`/`ChunkedMmap`/`InRamChunkedMmap`/`InRamMmap`/`GraphInline` 这六种实际存储形态。

### 维度不是数组长度，是集合级常量

`size` 的类型是 `NonZeroU64`，配一条自定义校验 `validate_nonzerou64_range_min_1_max_65536`，合法区间 `[1, 65536]`。这个上限不是随手写的：`lib/api/build.rs` 在生成 gRPC 校验时也把 `VectorParams.size` 声明成 `range(min = 1, max = 65536)`，REST 与 gRPC 两条入口共用同一组边界。

关键在于这个数字的**作用域**。它不住在点上，住在集合的 `CollectionParams.vectors` 里；一条点进来时只带自己的 `Vec<f32>`，长度是多少完全由调用方决定，服务端只做一件事——拿这个长度和声明里的 `size` 比。比得过就进存储，比不过就报 `WrongVectorDimension`。

这就把「维度」从一条数据的属性提升成了**整个集合的不变式**。你没法在同一个向量槽位里混装 768 和 1024，不是因为存储格式排不下（底层是 chunked mmap，定长切片，混装只会错位），而是因为声明层根本不给你这个表达能力：`size` 是单值，不是区间，不是 `Option`，也不能在集合创建后被改。

### `Distance` 的四个取值与两种排序方向

`Distance` 枚举只有四个成员：`Cosine`、`Euclid`、`Dot`、`Manhattan`。定义在 `lib/segment/src/types.rs`，用户面和引擎面共用同一个枚举——collection 侧的 `lib/collection/src/operations/types.rs` 是 `use segment::types::Distance` 把它引进来的，不是另立一份。

真正的信息量在它的三个方法上：

- `preprocess_vector`：写入前对向量做的预变换。
- `postprocess_score`：返回给用户之前对分数做的后处理。
- `distance_order`：**这个度量下「更好」是更大还是更小**。

第三个方法是整页机制的枢纽。它返回 `Order` 枚举，取值 `LargeBetter` 或 `SmallBetter`：

| 度量 | `distance_order()` | 语义 |
|---|---|---|
| `Cosine` | `LargeBetter` | 余弦相似度，越接近 1 越相似 |
| `Dot` | `LargeBetter` | 点积，越大越相似 |
| `Euclid` | `SmallBetter` | 欧氏距离，越小越近 |
| `Manhattan` | `SmallBetter` | 曼哈顿距离，越小越近 |

`Order` 自己带两个方法把方向差异吃干净：`is_ordered(left, right)` 判断两个分数是否已经按方向排好（`LargeBetter` 用 `>=`，`SmallBetter` 用 `<=`），`check_threshold(score, threshold)` 判断分数是否满足阈值（`LargeBetter` 用 `>`，`SmallBetter` 用 `<`）。于是「同一份排序代码处理两种方向」不是靠 if 散落在各处，而是靠把这个 if 收进一个四行的 `match`，再由调用方按 `Order` 分叉。

这条分叉在代码里到处都能看到。`lib/collection/src/collection/search.rs` 的 `merge_from_shards` 拿 `distance_order()` 之后分两支写 `kmerge_by`：`LargeBetter` 走 `Either::Left`，`SmallBetter` 走 `Either::Right`。`lib/shard/src/query/query_enum.rs` 的 `score_order` 则区分「按距离打分的查询」和「自定义打分的查询」——前者问 `distance_order()`，后者一律 `LargeBetter`，因为推荐、发现、上下文这些查询算出来的已经不是距离而是相似度了。

<figure class="wiki-viz" data-viz="qdrant-vector-params-order-matrix" data-kind="matrix-grid" data-title="四种 Distance 的三个方面对照：similarity 的符号、postprocess 的变换、distance_order 的方向"></figure>

### 度量的数值方向被 `similarity` 的符号约定统一了

如果只看到 `distance_order`，你会以为 `Cosine` 返回的分数和 `Euclid` 返回的分数是不同的东西。其实它们在引擎内部**已经被统一成「越大越好」**了。

`lib/segment/src/spaces/metric.rs` 的 `Metric` trait 把 `similarity` 的约定写在了注释里：`Greater the value - closer the vectors`。也就是每一个度量的 `similarity` 都必须返回「越大越近」的数。于是：

- `DotProductMetric::similarity` 直接返回点积，本来就是越大越近。
- `EuclidMetric::similarity` 返回的是**负的平方距离**——`-v1.iter().zip(v2).map(|(a, b)| (a - b).powi(2)).sum::<ScoreType>()`。取负号就是为了让「距离小」变成「数值大」。
- `ManhattanMetric::similarity` 同理，返回负的绝对差之和。
- `CosineMetric::similarity` 干脆复用 `DotProductMetric::similarity`，因为归一化已经在 `preprocess` 里做过了。

那么在存储和 HNSW 图里，一切比较都是「越大越好」，压根没有两种方向。两方向只出现在**边界**：写进集合时的 `preprocess`，和吐出结果时的 `postprocess`。`EuclidMetric` 的 `postprocess` 是 `score.abs().sqrt()`——把负的平方距离翻回正的真距离；`ManhattanMetric` 是 `score.abs()`；`CosineMetric` 和 `DotProductMetric` 的 `postprocess` 是恒等，不做任何事。

后处理只在 `QueryEnum::Nearest` 上跑，位置在 `lib/collection/src/shards/local_shard/search.rs`：拿 `distance.postprocess_score(scored_point.score)` 覆写分数，注释明写 `Don't post-process if we are dealing with custom scoring`。所以推荐类查询的分数恒为「越大越好」，不需要也不应该被度量后处理。

这一层设计的结果是：**排序方向是嵌套在两个地方的，不是一处**。引擎内部永远 `LargeBetter`；对外呈现的方向由 `distance_order()` 告诉调用方。这也解释了为什么 `Order::SmallBetter` 分支能在合并、分组、阈值裁切里都出现——它们的输入是已经 `postprocess` 过的分数，方向已经翻回去了。

### 归一化是 `preprocess` 的全部内容，也是 Cosine 与 Dot 的唯一区别

`CosineMetric` 的 `preprocess` 内部调 `cosine_preprocess`：先算平方和，然后判断「长度是零或已经归一化」，是就原样返回，否则除以模长。

`is_length_zero_or_normalized` 的阈值在 `lib/segment/src/spaces/tools.rs`：`length < f32::EPSILON || (length - 1.0).abs() <= 1.0e-6`。注释解释了为什么用 `1e-6` 而不是严格等于 1：多次归一化迭代会因浮点误差不稳定，留一点余量能让重复归一化幂等。零向量被短路掉，是因为除零会污染整个向量。

所以 `Cosine` 就是「写入时归一化 + 点积」，而 `Dot` 是「不归一化 + 点积」。两者共享同一份 `similarity` 实现，差别只有 `preprocess` 那一次除法。这个设计带来一个直接后果：**同一个集合的 `Cosine` 槽位里存的不是原始向量，是归一化后的向量**。如果你后来通过 `retrieve` 把向量取出来，拿到的是模长已经为 1 的那一版，而不是你当初传进去的数值。

`preprocess` 的调用点只有一个：`NamedVectors::preprocess`，它在 `SegmentEntry::upsert_point` 里紧跟维度检查之后被调用，传入一个闭包 `|name| self.config().vector_data.get(name).unwrap()` 用来按名字取到该槽位的 `VectorDataConfig`。也就是说，变形是逐槽位按各自度量做的——同一个点上的 `Cosine` 槽位被归一化，`Euclid` 槽位原样不动。

归一化的实现还分 `preprocess_dense_vector` 的四条分支：`Float32`/`None` 走 `VectorElementType`（f32），`Uint8` 走 `VectorElementTypeByte`，`Float16` 走 `VectorElementTypeHalf`，三种 Turbo 压缩类型走 f32（注释说 `Turbo only needs normal preprocessing`）。`datatype` 不是存储层的私事，它能让度量预变换选到不同的数值类型。

### 多向量与 `MultiVectorConfig`

`VectorParams.multivector_config` 是 `Option<MultiVectorConfig>`，而对端的 `MultiVectorConfig` 只有一个字段：`comparator: MultiVectorComparator`，目前唯一取值是 `MaxSim`（默认值）。

`MaxSim` 就是 ColBERT 风格的多向量打分：一条点存一排向量，查询也是一排向量，每个查询向量去和所有文档向量取最大相似度，再把这些最大值加起来。这解释了为什么 `multivector_config` 挂在规格而非点上——它是「这个槽位怎么比较」的规则，是槽位级的。

维度检查对多向量多了层循环：`check_vector_against_config` 在 `VectorRef::MultiDense` 分支里遍历 `multi_vectors()`，每一个子向量都要等于 `size`。所以多向量槽位的 `size` 约束的是**每个子向量的维度**，不是子向量个数——子向量个数是每条点自己的事，不进声明。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="qdrant-vector-params-layers" data-kind="arch-layers" data-title="Collection 的规格分层：VectorParams 声明维度与度量，VectorsConfig 承载单向量/具名向量两种形态，点只带数据"></figure>

### `VectorParams` 的完整字段表

`VectorParams` 的真实字段（顺序与声明一致）：

| 字段 | 类型 | 默认 | 作用 | 可否建集合后修改 |
|---|---|---|---|---|
| `size` | `NonZeroU64` | 必填 | 向量维度，校验区间 `[1, 65536]` | **否** |
| `distance` | `Distance` | 必填 | 距离度量 | **否** |
| `hnsw_config` | `Option<HnswConfigDiff>` | `None` | 槽位级 HNSW 覆盖，`None` 表示用集合配置 | 是 |
| `quantization_config` | `Option<QuantizationConfig>` | `None` | 槽位级量化覆盖，serde 别名 `quantization` | 是 |
| `on_disk` | `Option<bool>` | `None` | 已废弃（1.19.0 起），改用 `memory` | 是 |
| `memory` | `Option<Memory>` | `None` | 原始向量存储的内存位置，缺省 `cached` | 是 |
| `datatype` | `Option<Datatype>` | `None`（等价 `Float32`） | 存储元素类型 | 否（引擎侧 `check_compatible` 会拦） |
| `multivector_config` | `Option<MultiVectorConfig>` | `None` | 是否多向量、怎么比较 | 否（兼容性检查会拦） |

这张表最有意思的一列是最后一列。「可否修改」不是靠文档约定的，而是靠两个不同的结构体实现的：

`VectorParamsDiff` 只有四个字段：`hnsw_config`、`quantization_config`、`on_disk`、`memory`。**没有 `size`，没有 `distance`，没有 `datatype`，没有 `multivector_config`**。`PATCH /collections/{name}` 走的是这个结构，所以「改维度」这件事在 API 类型层面就不存在——不是运行时报错，是根本没有这个字段可填。

而 `VectorParamsBase` 是另一个私有结构，只有两个字段 `size: usize` 和 `distance: Distance`，它的 `check_compatibility` 专门比这两个，任一不等就返回 `CollectionError::bad_input`，消息形如 `Vectors configuration is not compatible: origin vector {name} size: {}, while other vector size: {}`。这个方法用在 `VectorsConfig::check_compatible_with_segment_config` 里，是集合元数据与磁盘上已有 segment 对账时的守卫。

两个结构体一正一反，把「进去能改什么」和「什么必须一致」划得很清楚。

### `VectorsConfig` 的两条路径

`VectorsConfig` 是一个 `#[serde(untagged)]` 的枚举，两个变体：

```rust
pub enum VectorsConfig {
    Single(VectorParams),
    Multi(BTreeMap<VectorNameBuf, VectorParams>),
}
```

`untagged` 意味着反序列化时按顺序试：能解析成 `VectorParams` 就是 `Single`，否则试 `Multi`。所以 body 里 `{"size": 128, "distance": "Cosine"}` 得到 `Single`，而 `{"default": {"size": 128, "distance": "Cosine"}}` 得到 `Multi`。

这两条路径的差别不在于存了什么，而在于**有没有名字**。`Single` 没有用户给的名字，它的隐含名字是常量 `DEFAULT_VECTOR_NAME`——`lib/segment/src/data_types/vectors.rs` 里定义成空字符串 `""`。所有取参数的方法都遵守这条约定：

- `get_params(name)`：`Single` 只在 `name == DEFAULT_VECTOR_NAME` 时返回 `Some`，否则 `None`。
- `params_iter()`：`Single` 迭代出恰好一项 `(DEFAULT_VECTOR_NAME, params)`；`Multi` 迭代出 `BTreeMap` 的全部键值。
- `insert(name, params)`：如果当前是 `Single`，先把它转成 `Multi`（把原参数以 `DEFAULT_VECTOR_NAME` 为键塞进去），再插入新键。这就是「先单后多」的迁移路径。

因为 `DEFAULT_VECTOR_NAME` 是空字符串，REST 里更新单向量槽位用的也是空名字——`UpdateCollection` 的文档注释写着「To update parameters in a collection having a single unnamed vector, use an empty string as name」。

`Multi` 用 `BTreeMap` 而不是 `HashMap`，是有意的：`BTreeMap` 保证键序稳定，于是集合元数据序列化出来的 JSON 字段顺序稳定，签名、快照、测试断言都不会因为哈希随机而抖动。

### `VectorDataConfig` 的引擎面字段

降维之后的 `VectorDataConfig`：

| 字段 | 类型 | 来源 |
|---|---|---|
| `size` | `usize` | `VectorParams.size` 解包 |
| `distance` | `Distance` | 原样 |
| `storage_type` | `VectorStorageType` | 由 `memory`/`on_disk` 推出 |
| `index` | `Indexes` | 建集合时固定 `Plain {}`，后台优化器后改 |
| `quantization_config` | `Option<QuantizationConfig>` | 槽位配置优先，否则回落集合级 |
| `multivector_config` | `Option<MultiVectorConfig>` | 原样 |
| `datatype` | `Option<VectorStorageDatatype>` | `Datatype` 转换而来 |

`VectorDataConfig` 上挂着两个方法论了整个分层的边界：

- `is_appendable()`：索引必须是 `Plain`、存储类型必须是 `Memory`/`ChunkedMmap`/`InRamChunkedMmap` 之一，两者都成立才可追加。这条决定了新点能塞进哪个 segment。
- `check_compatible(other)`：只比 `size`、`distance`、`datatype`（`None` 视为 `Float32`）、`multivector_config` 四项。注释明写 `Storage type, index and quantization config can be different.`——即**规格的四项是不变式，存储与索引是可变的**。这条规则是 segment 合并不丢信息的前提。

### `Order` 与 `ScoredPoint` 的排序契约

`Order` 只有两个变体，方法也很薄，但它是全链路方向信息的载体。与之配套的排序约定在 `ScoredPoint` 上：`ScoredPoint` 的 `Ord` 实现按 `order_value`（如果有）优先、否则按 `score` 的 `OrderedFloat` 比较，且是**自然序（越大越前）**。

于是所有「小者优先」的场景必须显式反转：`lib/collection/src/collection/query.rs` 的 `get_best_last_shard_result` 里 `Order::SmallBetter => ScoredPointTies(a).cmp(&ScoredPointTies(b)).reverse()`；`lib/shard/src/grouping/aggregator.rs` 里 `Some(Order::SmallBetter) => (*other_score).cmp(point)`——把操作数顺序颠倒来换方向。

这套约定的好处是底层容器只需要一种序。`FixedLengthPriorityQueue` 内部是 `BinaryHeap<Reverse<T>>`，注释说 `This is a MinHeap by default - it will keep the largest elements, pop smallest`。它永远保留最大的那些，而「最大」在引擎内永远等价于「最好」。想取最小，就包一层 `Reverse` 再翻回来——`peek_top_smallest_iterable` 干的就是这件事，`peek_top_largest_iterable` 则什么都不做。分组聚合的 `distill` 就按 `Order` 在这两个函数之间分叉。

## 怎么实现的

### 第一步：建集合先过校验，再进共识

REST 入口在 `src/actix/api/collections_api.rs`，路由是 `PUT /collections/{collection_name}`，处理函数把 body 转成 `CreateCollection`，然后交给 `CreateCollectionOperation::new`。

这一步是 qdrant 有意设置的**公共卡点**。`CreateCollectionOperation::new` 里先跑 `create_collection.validate()`，再跑 `validate_vector_names()`。注释说明了为什么放在这里：

> Run the derived `Validate` checks here instead of relying on the API layer: only the REST extractor validates the deserialized request, while gRPC validates the proto message, whose constraints can lag behind the internal ones.

也就是 REST 与 gRPC 两条入口的校验能力不同步，所以把校验挪到 `new` 这个两者都会经过的地方。`validate()` 沿 `#[validate(nested)]` 链往里走：`CreateCollection.vectors` 进到 `VectorsConfig`（它有一份手写的 `impl Validate`，`Single` 转发给那一个参数、`Multi` 用 `validate_iter` 遍历所有值），再到 `VectorParams.size` 的 `[1, 65536]` 自定义校验器、`memory` 的 `validate_dense_vector_memory`（拒绝 `Pinned`）、以及 `hnsw_config` 与 `quantization_config` 的嵌套校验。

`validate_vector_names()` 是补充的一步。原因写在注释里：`Validate` 派生只走 `BTreeMap` 的**值**，不走**键**，所以具名向量的名字必须手工遍历校验——上限 200 字节（`lib/common/common/src/validation.rs` 的 `validate_vector_name` 里写死 `MAX_LEN = 200`），且不能含文件系统不安全字符。这也顺带说明了 `Single` 路径为什么豁免：它的键是空字符串常量，没有用户输入可校验。

校验通过之后，操作才被提交给共识层。这一顺序意味着：**规格非法的集合连元数据都不会写下**，不会出现「写了一半」的中间态。

<figure class="wiki-viz" data-viz="qdrant-vector-params-dim-guard" data-kind="flow-chart" data-title="维度不符的写入在哪一层被拒：API 空向量校验、segment 的 check_named_vectors、存储层断言三道关卡"></figure>

### 第二步：声明随元数据落盘，再投影成引擎配置

集合创建成功后，`VectorParams` 作为 `CollectionParams.vectors` 的一部分进入集合元数据，跟集合配置一起持久化。它不随点存，一份声明管住整个集合。

真正的引擎侧生效点是 segment 构造时：`CollectionParams::to_base_vector_data` 产出的 `HashMap<VectorNameBuf, VectorDataConfig>` 被塞进 `SegmentConfig.vector_data`。这次投影有一处细节值得单独看——`quantization_fn` 闭包：

```rust
quantization_config
    .or(collection_quantization)
    .filter(|c| c.supports_appendable())
    .cloned()
```

槽位级配置优先于集合级，但两侧都要过 `supports_appendable()` 这个过滤器。所以「我在集合级开了标量量化」不等于「追加段里立刻有量化」，不支持的量化类型在追加段阶段会被丢掉，留给后台优化器在不可追加段里建。`feature_flags().appendable_quantization` 又是这道门的总开关。

### 第三步：维度在 `check_named_vectors` 里被拒，早于任何写入

这是本页必须讲准的一点。维度不符**不是**在 JSON 反序列化时被拒的，也**不是**在落盘时被拒的。真正的关卡在 `lib/segment/src/common/mod.rs`。

调用链是这样：`SegmentEntry::upsert_point`（在 `lib/segment/src/segment/entry.rs`）一进来就调 `check_named_vectors(&vectors, &self.segment_config)?`，然后才 `vectors.preprocess(...)`，再往后才是找内部 id、插新向量。同一个检查在 `lib/segment/src/segment/segment_ops.rs` 里还有三处：`replace_all_vectors`、`update_vectors`、`insert_new_vectors`；`segment/entry.rs` 的 `update_vectors` 与 `upsert_moved_point` 各有一次，`segment/update_only/appendable/mod.rs` 的整批写入路径再补一次。也就是说每一条会改向量的写入路径，都在**动存储之前**先验维度。

`check_named_vectors` 遍历 `NamedVectors` 的每一项，调 `check_vector`，后者先按名字取到 `VectorDataConfig`，再走 `check_vector_against_config`。核心就三行：

```rust
let dim = vector_config.size;
if vector.len() != dim {
    return Err(OperationError::WrongVectorDimension {
        expected_dim: dim,
        received_dim: vector.len(),
    });
}
```

`WrongVectorDimension` 的错误文案是 `Vector dimension error: expected dim: {expected_dim}, got {received_dim}`。它被 `CollectionError` 的 `From<OperationError>` 实现显式映射成 `BadInput`：

```rust
OperationError::WrongVectorDimension { .. } => Self::BadInput {
    description: err.to_string(),
},
```

这条映射是契约的一部分：**维度错是用户错，不是服务错**。同一个 `match` 里 `MalformedVectorBlob` 和 `MalformedPayloadBlob` 也被归进 `BadInput`，注释给的理由是从 peer 来的坏数据在 replay 时应当被跳过而不是让恢复陷入崩溃循环。所以你在客户端看到的 400 而不是 500，来源就是这个 `match` 分支。

三条分支在同一个函数里：`VectorRef::Dense` 比一次，`VectorRef::MultiDense` 对每个子向量比一次，`VectorRef::Sparse` 直接返回 `WrongSparse`（走错了槽位类型）。所以「稀疏向量塞进稠密槽位」报的是 `WrongSparse`，不是维度错——两条不同的失败理由，不能混。

那存储层的断言呢？`lib/segment/src/vector_storage/chunked_vectors/write_ops.rs` 的 `insert_many` 里有 `assert_eq!(vectors.len(), count * self.inner.config.dim, "Vector size mismatch")`，`volatile_chunked_vectors.rs` 里也有同款。这些是 `assert_eq!`，不是 `Result`——它们是**不变量断言**，不是用户错误处理。正常路径上永远走不到，因为 `check_named_vectors` 已经在外面拦住了。它们存在是为了在内部代码写错时立刻 panic，而不是把错数据写进 chunk 造成静默错位。

### 第四步：API 层只拦「空向量」，不拦维度

`lib/api/src/rest/schema.rs` 里有 `validate_non_empty_dense`，拒绝长度为零的稠密向量。它的注释把两件事的边界写得非常清楚：

> Without this check, `wait=false` upserts silently enqueue empty vectors that later get discarded by the segment dimension check, and can also reach code that asserts on non-zero length and panics.

也就是**空向量**在 API 层就被拦，因为它后面会触发 `assert!` 而 panic；但**非空且维度不对**的向量不在 API 层拦，放它进去由 segment 的检查按 `BadInput` 拒。这个分工不是随手定的：API 层能拦的只有「与配置无关的绝对非法」（长度 0），而「维度是否等于 768」需要拿到集合配置，那只有 segment 手里有。

`VectorParams.size` 的区间校验也在 API 生成的 schema 里（`lib/api/build.rs`），但那管的是「维度声明是否合法」，和「数据是否匹配声明」是两个完全不同的问题。

### 第五步：`Distance` 的四路 `match` 与 `Order` 的消费点

`Distance` 的三个方法都是四路 `match`，一个不落：`preprocess_vector`、`postprocess_score`、`distance_order`。前两个各自转发到对应的 metric 类型（`CosineMetric`、`EuclidMetric`、`DotProductMetric`、`ManhattanMetric`），第三个直接返回字面量。

`distance_order()` 的消费点分布在四层：

- **集合层合并**：`lib/collection/src/collection/search.rs` 的 `merge_from_shards` 用 `collection_params.get_distance(name)?.distance_order()`，再决定 `kmerge_by` 的大于还是小于。
- **shard 层查询**：`lib/shard/src/query/query_enum.rs` 的 `score_order(distance)`，只有 `QueryEnum::Nearest` 问 `distance_order()`，其余一律 `LargeBetter`。
- **shard 层结果顺序**：`lib/shard/src/query/mod.rs` 的 `query_result_order` 更全，还要处理 fusion（RRF、DBSF）、formula、order-by、sample、MMR、text 这些查询类型；`OrderBy` 走 `Order::from(order_by.direction())`，`Sample(Random)` 返回 `None`（随机采样不需要序）。
- **分组聚合**：`lib/shard/src/grouping/aggregator.rs` 用 `self.order` 在 `LargeBetter`/`SmallBetter` 之间分叉，比组内最佳分数、排组顺序、裁每组命中都用它。

`collection_params.get_distance` 本身也有一条容易忽略的回落：具名稠密向量取 `params.distance`；找不到就查稀疏向量的名字，**稀疏向量一律返回 `Distance::Dot`**，因为它只有点积一种语义；两处都没有才报 `missing_vector_error`。所以 `get_distance` 的返回类型虽然是 `Distance`，但对稀疏槽位它是一个常量。

### 第六步：`preprocess` 与维度检查的顺序不可交换

`upsert_point` 里两行的先后是：先 `check_named_vectors`，再 `vectors.preprocess(...)`。这个顺序不能反。

原因在 `Cosine`：如果先归一化再查维度，那么一个 1024 维的向量会被先做一次除法（算平方和、开方、逐元素除），然后才被拒——白跑一遍浮点运算，而且错误信息里 `received_dim` 依然对，只是浪费。更重要的是 `preprocess` 会重写向量内容，如果让它先跑，任何后续读取原值的路径都会拿到归一化后的版本，排障时容易误判。

反过来，`preprocess` 也不能省略去换性能。因为存储层存的**就是**归一化后的向量：`Cosine` 槽位的 `similarity` 是裸点积，没有归一化就没有正确的余弦相似度。这一点在 `upsert_point_raw` 的文档注释里也确认了——raw 字节路径「The bytes are inserted as-is, without preprocessing — they were already preprocessed (e.g. cosine-normalized) when first ingested.」也就是预变换被视作入库契约的一部分，raw 路径要求调用方自己保证。

## 一次操作里数据怎么变

拿一个新建的集合举例：`size = 4`、`distance = Cosine`，单向量路径（`VectorsConfig::Single`）。看四个状态量：`vector_data` 的键数、`size`、`distance`、以及第一条点进来时是否被接纳。

| 步 | 动作 | `vector_data` 键 | `size` | `distance` | 结果 |
|---|---|---|---|---|---|
| 0 | `PUT /collections/docs`，body 只给 `size`/`distance` | 1（键是空字符串） | 4 | `Cosine` | 集合创建成功 |
| 1 | 反序列化 `vectors` | 1 | 4 | `Cosine` | 命中 `VectorsConfig::Single` |
| 2 | `CreateCollectionOperation::new` | 1 | 4 | `Cosine` | `validate()` + `validate_vector_names()` 通过 |
| 3 | segment 构造，投影成 `VectorDataConfig` | 1 | 4 | `Cosine` | `index = Plain{}`，`storage_type = InRamChunkedMmap` |
| 4 | upsert `[1.0, 0.0, 0.0, 0.0]` | 1 | 4 | `Cosine` | `check_named_vectors` 通过；`preprocess` 后仍是单位向量 |
| 5 | upsert `[1.0, 1.0, 1.0, 1.0]` | 1 | 4 | `Cosine` | 通过；`preprocess` 把它除以 2，存成 `[0.5, 0.5, 0.5, 0.5]` |
| 6 | upsert `[1.0, 0.0]`（2 维） | 1 | 4 | `Cosine` | `WrongVectorDimension`，`BadInput`，点没进去 |
| 7 | `PATCH` 想改 `size` 为 8 | 1 | 4 | `Cosine` | 编译期就不可能：`VectorParamsDiff` 里没有 `size` |

第 5 步是这一页里最容易被忽略的一步：写入成功了，但**存下来的不是用户传的那个数组**。`[1,1,1,1]` 的模长是 2，归一化后是 `[0.5,0.5,0.5,0.5]`。如果你之后用 `retrieve` 带 `with_vector` 取回来，拿到的就是这个值。这也解释了为什么在 `Cosine` 集合里自己再手动归一化一次不会出错——`is_length_zero_or_normalized` 认得出已经归一化，直接短路返回。

第 6 步的报错发生在第 4 步同样的位置，但它的 `expected_dim` 来自 `VectorDataConfig.size`，而那个值就是第 3 步从 `VectorParams.size` 投影下来的。整条链上 `size` 只被读，从未被写——它是这份声明里唯一真正不可变的数字。

### 具名向量路径下的另一次数据变化

如果走 `Multi`，第 3 步的键数就变成用户给的名字集合。此时第 6 步的错误还会多一个前置分支：如果名字对不上，报的是 `VectorNameNotExists` 而不是维度错。`check_vector` 的顺序是先取配置再比维度，取不到就直接返回名字错误：

```rust
let vector_config = get_vector_config_or_error(vector_name, segment_config);
if vector_config.is_ok() {
    check_query_vector(query_vector, vector_config?)
} else {
    let sparse_vector_config = get_sparse_vector_config_or_error(vector_name, segment_config)?;
    check_query_sparse_vector(query_vector, sparse_vector_config)
}
```

所以「名字写错」和「维度写错」是两条不同的报错路径，且名字错误在前。排障时看到 `WrongVectorDimension` 就可以确定名字是对的、槽位类型是对的，只是长度不对。

### `Single` 转 `Multi` 的那一次搬迁

`VectorsConfig::insert` 在 `Single` 上调用时会发生一次就地迁移：先用 `std::mem::replace(self, VectorsConfig::empty())` 把原值换出来，把原参数以 `DEFAULT_VECTOR_NAME` 为键塞进新建的 `BTreeMap`，再插入新键，最后把 `Multi` 写回 `self`。

这次迁移对 `VectorParams` 里的每个字段都是原样搬运，不做任何校验——它只是数据形状的变化。所以「原来那个空名字槽位的 `size` 和 `distance` 不受影响」，只是它现在有了一个显式的键 `""`。后面 `remove(DEFAULT_VECTOR_NAME)` 又会把 `Single` 变回空 `Multi`。这组对称操作让单向量与具名向量在存储格式上可以互相演化，而不需要额外的迁移代码。

## 关键取舍

### 取舍一：维度绑在集合上，而不是绑在点上

把 `size` 放在 `VectorParams` 而不是 `PointStruct` 上，换来的是三件事：存储可以是定长切片（`chunked_vectors` 的 `dim` 是构造时定的常量，`insert_many` 只需乘一下就能算出字节偏移）、HNSW 图可以在同一空间里比较任意两点、以及维度错误可以被归类成用户错误而不是数据损坏。

代价是灵活性：想在同一个集合里混装不同维度的向量，只能开不同的具名槽位，而每个槽位又各有一份完整的规格。想用一个槽位兼容多模型输出，做不到。

**用「集合级不变式」换掉了「逐点灵活性」**，因为向量检索的前提就是所有向量同处一个度量空间——不同维度的向量之间没有距离可言，允许混装只会把错误推迟到检索时才暴露。

### 取舍二：`Order` 是显式的，而不是靠约定

`distance_order()` 返回一个枚举，而不是让上层直接假设「分数越大越好」。这让合并、分组、阈值裁切这些地方必须显式处理两个方向，代码里因此到处出现 `Either::Left` / `Either::Right` 和 `match order { ... }`。

如果只保留「越大越好」一种约定，把欧氏距离在 `postprocess` 之后就翻成相似度，那这些分叉都能删掉。但那样会带来另一个问题：用户在响应里看到的分数不再是「距离」，而是某种未定义的相似度，与 API 文档里 `score` 的语义不符。**用「上层显式处理两种方向」换掉了「对外分数的语义漂移」**，代价是每个消费点都得记得 `match`。

### 取舍三：改不了 `size`/`distance`，靠类型而不是靠检查

`VectorParamsDiff` 里不放 `size` 和 `distance`，比「放进来然后在运行时拒绝」更强：前者在序列化层面就不可表达，客户端写错字段会得到「unknown field」而不是一个业务错误。

代价是演化时的僵化。想在原集合上换模型（768 → 1024），唯一的路是新建集合并重新灌数据。qdrant 没有「原地改维度」的迁移能力，这是有意不做的——真要支持就得对每个 segment 重写全部向量，代价与重建相同，却多了一堆中间态。

### 取舍四：`on_disk` 保留为废弃字段，而不是删掉

`VectorParams.on_disk` 从 1.19.0 起被 `memory` 取代并标了 `deprecated`，但字段还在，还带 `#[allow(deprecated)]` 的处理。`Memory::resolve` 会把两者合并：`memory` 显式给了就优先，没给就由 `on_disk` 推出 `Cold`/`Cached`。

保留旧字段让老客户端的请求继续能解析，不需要用户在一次升级里改完所有配置。代价是「一份语义两个入口」，且两者同时出现时必须有一条优先级规则——`memory` 赢。这是兼容性优先的典型做法，也是为什么 `to_base_vector_data` 里要先 `Memory::resolve` 再映射存储类型，而不是直接读 `on_disk`。

## 边界与常见误解

**误解一：以为维度错误在 JSON 反序列化时就被拒。** 反序列化只检查类型（是不是数字、是不是数组），不检查数组长度对不对——长度要对的是集合配置，而反序列化阶段还没有集合。真正的检查在 `check_named_vectors`，由 `SegmentEntry::upsert_point` 在改存储之前调用。

**误解二：以为维度错误会落到存储层的 `assert_eq!`。** 存储层确实有 `assert_eq!(vectors.len(), count * self.inner.config.dim, "Vector size mismatch")`，但那是内部不变量断言，正常路径走不到。如果你真的看到这个 panic，说明有内部代码绕过了 `check_named_vectors`，那是 bug 而不是用户错误。

**误解三：以为 `size` 的上限是 `u64::MAX`。** 它是 65536，REST（`validate_nonzerou64_range_min_1_max_65536`）和 gRPC（`lib/api/build.rs` 生成的 `range(min = 1, max = 65536)`）两侧一致。下限 1 由 `NonZeroU64` 类型本身保证——传 0 反序列化就失败。

**误解四：以为 `Cosine` 存的就是你传的原始向量。** `CosineMetric::preprocess` 会做归一化，`NamedVectors::preprocess` 在 `upsert_point` 里逐槽位调用它，所以存进去的已经是除以模长之后的向量。取回来看到的也是归一化版本。

**误解五：以为 `Cosine` 和 `Dot` 的排序方向不同。** 两者都是 `LargeBetter`。真正的方向分界线在「相似度型」与「距离型」之间：`Cosine`/`Dot` 越大越好，`Euclid`/`Manhattan` 越小越好。而且引擎内部一律按「越大越好」处理——`EuclidMetric::similarity` 返回负平方距离，`postprocess` 再翻回真距离。

**误解六：以为 `Multi` 和 `Single` 是两种不同的存储格式。** 它们在引擎侧完全同构，都投影成 `HashMap<VectorNameBuf, VectorDataConfig>`。差别只在「键从哪来」：`Single` 的键是常量空字符串 `DEFAULT_VECTOR_NAME`，`Multi` 的键是用户给的名字。`params_iter` 把前者包装成迭代一项，上层代码无需分叉。

**误解七：以为 `size` 会成为稀疏向量的约束。** 稀疏向量的规格走 `SparseVectorParams`，和 `VectorParams` 是两个完全不同的类型。稀疏槽位甚至没有维度概念（只有索引与值的列表），`get_distance` 对稀疏槽位固定返回 `Distance::Dot`。

**误解八：以为 `datatype` 只是省内存。** 它还会影响 `preprocess` 选哪个数值类型：`Float32`/`None` 走 f32、`Uint8` 走 u8、`Float16` 走 f16，三种 Turbo 压缩类型走 f32 且注释写明「only needs normal preprocessing」。所以换 `datatype` 会换掉归一化算子的数值精度，不只是存储宽度。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/collection/src/operations/types.rs` | `VectorParams` | 用户面规格：八个字段，`size` 与 `distance` 必填 |
| `lib/collection/src/operations/types.rs` | `VectorsConfig` | `Single`/`Multi` 两形态，`untagged`，`params_iter` 统一迭代 |
| `lib/collection/src/operations/types.rs` | `Datatype` | 用户面数据类型枚举，六个取值 |
| `lib/collection/src/operations/types.rs` | `VectorParamsDiff` | 可修改子集：只有 `hnsw_config`/`quantization_config`/`on_disk`/`memory` |
| `lib/segment/src/types.rs` | `Distance` | 四路 `match`：`preprocess_vector`、`postprocess_score`、`distance_order` |
| `lib/segment/src/types.rs` | `Order` | `LargeBetter`/`SmallBetter`，带 `is_ordered` 与 `check_threshold` |
| `lib/segment/src/types.rs` | `VectorDataConfig` | 引擎面规格，`is_appendable` 与 `check_compatible` 的定义处 |
| `lib/segment/src/types.rs` | `VectorStorageType` | 六种存储形态，`appendable_from_memory` 做投影 |
| `lib/segment/src/types.rs` | `MultiVectorConfig` | 只有 `comparator` 一个字段，唯一取值 `MaxSim` |
| `lib/segment/src/common/mod.rs` | `check_named_vectors` | 四条写入路径共用的维度关卡入口 |
| `lib/segment/src/common/mod.rs` | `check_vector_against_config` | 真正的 `len != dim` 比较，三分支处理稠密/多值/稀疏 |
| `lib/segment/src/common/operation_error.rs` | `WrongVectorDimension` | 错误文案 `expected dim` / `got` |
| `lib/segment/src/spaces/simple.rs` | `CosineMetric` | `similarity` 复用点积，`preprocess` 归一化 |
| `lib/segment/src/spaces/simple.rs` | `EuclidMetric` | `similarity` 返回负平方距离，`postprocess` 开方翻正 |
| `lib/segment/src/spaces/simple.rs` | `cosine_preprocess` | 除模长；零或已归一化则短路 |
| `lib/collection/src/config.rs` | `CollectionParams` | 承载 `VectorsConfig` 的集合级参数 |
| `lib/collection/src/config.rs` | `to_base_vector_data` | `VectorParams` → `VectorDataConfig` 的单向投影 |
| `lib/collection/src/config.rs` | `get_distance` | 具名向量取度量；稀疏槽位固定 `Dot` |
| `lib/segment/src/segment/entry.rs` | `upsert_point` | 先 `check_named_vectors` 再 `preprocess` |

## 参考

- [qdrant 官方仓库](https://github.com/qdrant/qdrant)：`VectorParams`、`VectorsConfig`、`Distance` 与 `Order` 的实现，本页所有符号的出处。
- [qdrant 文档：Collections](https://qdrant.tech/documentation/concepts/collections/)：`vectors` 配置的单向量与具名向量两种写法，以及 `size`/`distance` 的用法。
- [qdrant 文档：Search](https://qdrant.tech/documentation/concepts/search/)：不同度量下 `score` 的语义与大小方向，与本页 `Order` 一节的对照。
- [qdrant 文档：Configure collections](https://qdrant.tech/documentation/guides/configuration/)：量化、HNSW、`memory`/`on_disk` 这些槽位级配置的取值与影响。

## 与主核 / AI 的关系

主核的向量索引层同样需要一份「维度 + 度量」的规格声明，但把这件事实现在了两处不同的位置：维度散落在各索引的构造参数里，度量散落在距离函数的选型里。对照这一页，四条工程启示：

1. **规格要有一个名字，且只有一个。** qdrant 把「向量怎么存怎么算」收进 `VectorParams`，再单向投影成 `VectorDataConfig`，中间不产生第三份真值。凡是同一份规格在多处手写的地方，迟早会出现两处不一致。

2. **不变式写进类型，比写进检查更可靠。** `VectorParamsDiff` 没有 `size` 字段，于是「改维度」不是运行时被拒，而是根本写不出来。给 agent 设计配置接口时，把不该变的字段从前端类型里去掉，比在服务端加一条校验更省事，也更不可能被绕过。

3. **方向这类元信息要能被查询。** `distance_order()` 让上层不必假设「分数越大越好」。任何「同一段代码要处理两种约定」的场景，都应该把这个约定做成可取值的函数，而不是靠注释约定。

4. **用户错误与服务错误要分得开。** `WrongVectorDimension` 被显式映射成 `BadInput`，客户端看到 400 而不是 500，排障方向立刻明确。这个映射只有三行，但它决定了运维看到告警时先查客户端还是先查服务端。
