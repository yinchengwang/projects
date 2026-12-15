---
project: qdrant
feature: quantized-query-scorer
title: 量化打分器 QuantizedQueryScorer：查询预编码与码表累加近似距
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/vector_storage/quantized/quantized_query_scorer.rs
    symbols: [QuantizedQueryScorer, InternalScorerUnsupported, new_internal, score_stored_batch, score_internal, score_bytes, HwScale]
  - path: lib/segment/src/vector_storage/quantized/quantized_scorer_builder.rs
    symbols: [QuantizedScorerDispatch, internal_raw_scorer, build_quantized_raw_scorer, QuantizedScorerBuilder]
  - path: lib/quantization/src/encoded_vectors.rs
    symbols: [EncodedVectors, encode_query, score_points, score_bytes, encode_internal_vector, DistanceType]
  - path: lib/quantization/src/encoded_vectors_pq.rs
    symbols: [EncodedQueryPQ, lut, score_point_simple, encode_query]
  - path: lib/quantization/src/encoded_vectors_u8.rs
    symbols: [EncodedQueryU8, encode_int8_query, score_point_simple, postprocess_score]
  - path: lib/segment/src/index/vector_index_search_common.rs
    symbols: [is_quantized_search, get_oversampled_top, postprocess_search_result]
---

# 量化打分器 QuantizedQueryScorer：查询预编码与码表累加近似距

## 先讲个场景

你已经给集合建好了量化副本——标量量化把每维压成一个字节，乘积量化把向量切成若干子段、每段用一个中心编号代替。现在用户发来一次搜索。图索引要从入口点一路跳到候选邻居，每到一个点都要算"查询和这个点有多近"。如果这时还去读原始浮点向量、按 128 维做浮点乘加，量化的省内存省带宽就全白费了——打分又回到最贵的那条路。

qdrant 的做法是把"打分"这件事整个搬到码空间里做：`QuantizedQueryScorer` 在搜索开始前先把查询也编码成和码库同构的查表结构，之后图搜索每访问一个点，只调用一次 `score_stored_batch` 或 `score_bytes`，让量化存储扫一遍这个点的短码、累加出近似距。查询编码做一次，逐点打分反复用它；每个点的码随用随弃，不进任何长生命周期结构。等图搜索拿到 top-k，才用原始向量做一次精确重打分（`postprocess_search_result` 的 `rescore` 分支）纠偏。

这里有个关键分寸要把握：量化打分器**不是最终裁判**，它是图游走阶段的"廉价尺子"。它让搜索全程不碰原始向量，只在最后一步才付精确计算的钱。理解这个分工，才能解释"为什么量化搜索快"——省的不是最后一次打分，而是图搜索里成百上千次邻居打分。这一页从查询预编码出发，拆到逐点打分的调用轨迹、码表结构的段落布局、量化粗排与精确重打分的分叉，以及内部打分与多向量查询的边界。

<figure class="wiki-viz" data-viz="qdrant-qscore-call-trace" data-kind="trace-path" data-title="图搜索逐点调用量化打分器：一次游走中每次邻居评分的真实轨迹"></figure>

## 一句话职责

`QuantizedQueryScorer` 是量化存储的查询打分器：构造时把原始查询预编码成 `EncodedQuery`（标量是字节串加偏移、乘积是距离查找表），实现 `QueryScorer` 接口，让图搜索与全表扫描通过 `score_stored_batch`/`score_bytes` 反复用同一份预编码查询对短码累加近似距，只在必要时由上层用原始向量重打分。

## 机制是什么

### 它解决什么

**第一，把查询编码与逐点打分分离。** 构造 `QuantizedQueryScorer::new` 时，查询经过 `TMetric::preprocess`、`TElement::quantization_preprocess` 与 `quantized_data.encode_query` 三步，产出一个 `TEncodedVectors::EncodedQuery` 存在 scorer 里。这一步只做一次。之后无论图搜索访问多少点，都用这同一份查询去比对，不重复做预处理与编码。

**第二，让打分走统一的 `QueryScorer` 接口。** scorer 实现 `score_stored_batch`、`score_internal`、`score_bytes` 三个方法，底层全部委托给 `quantized_data` 的对应能力。图搜索的 `FilteredScorer`、`FilteredBytesScorer` 只认这个接口，不需要知道背后是标量、乘积、二值还是 Turbo——量化类型被封装在 `EncodedVectors` trait 后面。

**第三，用硬件计数把 I/O 账记准。** scorer 持有一个 `HwScale`，`cpu: 1`、`vector_io_read` 由 `quantized_data.is_cold()` 决定。`score_stored_batch` 每次按 `ids.len() * quantized_vector_size()` 累加 IO 读取量。这意味着码在冷存储（mmap）时，评分的 I/O 成本被如实计入硬件计量，而不是假装它免费。

### 它不解决什么

- **不做最终精确打分。** 量化分是近似的，精确纠偏在上层 `postprocess_search_result` 里用原始向量完成。
- **不管理图游走本身。** 候选池、访问标记、提前停止都在 `graph_layers` 的 `SearchContext` 里，scorer 只负责"给这批点打分"。
- **不决定用不用量化。** 是否量化由 `is_quantized_search` 判定，看的是段内有没有量化存储、查询参数 `ignore`/`exact` 有没有关掉它。
- **不保证所有量化都能做点到点打分。** `new_internal` 依赖 `encode_internal_vector`，乘积量化明确返回 `None`（码表反推会丢精度），因此内部打分对 PQ 不可用。
- **不改变多向量查询的聚合方式。** MaxSim 那套逐向量累加由 `QuantizedMultiQueryScorer` 负责，不在单向量 scorer 这一层。

### 上下游是谁

- **构造**：`QuantizedScorerBuilder::new(...).build(storage)` 经 `QuantizedScorerDispatch` 按存储变体分派，最终调 `QuantizedQueryScorer::new` 或 `new_internal`。
- **调用**：图搜索的 `FilteredScorer::new` 在 `quantized_vectors` 存在时选 `raw_scorer(query)`，否则退回原始向量 `build_raw_scorer`。
- **编码后端**：`EncodedVectors::encode_query` 按量化类型产出查表结构——`EncodedQueryU8` 是字节串加 offset，`EncodedQueryPQ` 是 `lut` 距离表。
- **收尾**：搜索结果交 `postprocess_search_result`，按 `rescore` 决定要不要用原始向量重打并截到 top。

## 数据结构长什么样

### QuantizedQueryScorer：三个字段的薄壳

`QuantizedQueryScorer` 只有三个字段：`hw: HwScale`、`query: TEncodedVectors::EncodedQuery`、`quantized_data: &'a TEncodedVectors`。它本身几乎不存状态——查询编码在构造期算好，量化数据是对段的借用，硬件计量是个计数器。这种"薄壳"设计让一个 scorer 可以在图搜索的整轮游走里被反复调用，而不用每次重新构造。

### 通用查询编码契约：`EncodedQuery` 关联类型

`EncodedVectors` trait 把查询形态抽象成关联类型 `EncodedQuery`，并提供 `encode_query(&self, query: &[f32]) -> Self::EncodedQuery`。trait 同时定义 `score`、`score_points`、`score_bytes`、`score_internal`、`encode_internal_vector` 等一系列方法，scorer 只是把它们透传出去。`score_points` 有默认实现——逐点 `for_each_batch` 再打——具体量化器可以覆盖成更猛的批量内核。这层抽象让 scorer 完全与量化算法解耦。

### 标量量化的查询形态：`EncodedQueryU8`

`EncodedQueryU8` 有两个字段：`offset: f32` 与 `encoded_query: Vec<u8>`。`encode_int8_query` 把查询每维用 `metadata.encode_value` 压成一个字节，维度不是对齐倍数时补占位字节；`offset` 按距离类型算——`Dot`/`Cosine` 用查询字节和乘 `alpha * offset`，`L1` 为零，`L2` 用平方和乘 `alpha * alpha`，最后按 `invert` 取负。打分走 `impl_score_dot` 或 `impl_score_l1` 的整数累加，再用 `postprocess_score` 乘 `multiplier` 加回两个 offset。查询这边多做一点代数，逐点打分就只剩整数点积。

### 乘积量化的查询形态：`EncodedQueryPQ`

`EncodedQueryPQ` 只有一个字段 `lut: Vec<f32>`。`encode_query` 按 `vector_division` 把查询切成子段，对每个子段、每个中心算一次子段距离，压成一个查找表——容量是 `vector_division.len() * centroids.len()`。打分时 `score_point_simple` 拿到一个点的码（每子段一个中心编号），逐个编号查 `lut` 里对应的距离并累加：`value = *lut.add(*centroids)`，然后 `lut` 指针前进一个 `centroids_count`。这就是"扫码累加子段距"的实物形态——逐点只做几十次查表加加法，再不做子空间内的浮点距离。

### 点到点打分的限制

`encode_internal_vector` 让 scorer 能从"某个已存点"造出查询（用于建图时的点到点打分）。标量量化能造——把该点的码还原成 `EncodedQueryU8`；乘积量化明确返回 `None`，注释说"无法在丢精度的情况从量化向量造出 PQ 查询"。于是 `new_internal` 对 PQ 返回 `InternalScorerUnsupported`，上层 `builds_from_codes` 据此判 false——远程建图那条路就知道 PQ 不能纯靠码建图。这是"近似打分有边界"的一个具体例证。

### 冷存储下的字节视图

图索引的"带向量图"路径会取 `scorer_bytes()`，让打分直接吃图边里内联的码字节，而不按点 ID 回表读。`QuantizedQueryScorer::score_bytes` 把 `(enabled, bytes)` 交给 `quantized_data.score_bytes(enabled, &self.query, bytes)`。字节视图绕开了按 ID 找码的间接层，代价是要求图文件格式里真的内联了码（`has_inline_vectors()` 为 true）。

### 两组量化器的查询形态差异

标量量化与乘积量化虽然都把查询编码成"查表结构"，但表的形状完全不同。`EncodedQueryU8` 是一段与点码等长的字节串加一个标量 `offset`——查询本身被量化成一个"伪向量"，打分是它与点码的整数点积。这与原始浮点点积同构，只是把每维从 4 字节压成 1 字节，把浮点乘加换成整数乘加。`EncodedQueryPQ` 则是一张二维距离表——查询从不被量化成码，而是对每个子段、每个中心预算距离，打分时把点码当索引去查。前者省在"更窄的数"，后者省在"子空间里的距离预算一次、反复查找"。理解这个差异，才能明白为什么 PQ 查询编码比标量贵，却能在高维下省下更多。

### 编码结构决定打分成本

查询编码的形态直接决定了逐点打分的内核形态。字节串型查询走 `impl_score_dot`/`impl_score_l1` 的向量化整数累加，成本与维度线性相关，但每条指令处理多个字节；查找表型查询走 `lut` 指针步进累加，成本与子段数线性相关，与原始维度弱相关。这正是"查询预编码"的经济学：把原本每个点都要做的浮点距离计算，提前到一次性的查询准备里，并把每个点的成本压到查表或整数运算级别。

<figure class="wiki-viz" data-viz="qdrant-qscore-query-lut-layout" data-kind="array-segments" data-title="查询编码的查找表布局：按子段分块、逐中心存距，打分时按段查表累加"></figure>

## 怎么实现的

### 第一步：构造期预编码

`QuantizedQueryScorer::new` 收原始查询、量化数据与配置。它先 `TMetric::preprocess` 做距离相关预处理（例如余弦归一化），再 `TElement::quantization_preprocess` 把浮点元素转成可量化形态，最后 `quantized_data.encode_query` 生成查表结构。三步都只在这里跑一次，结果进 scorer 的 `query` 字段。冷不冷由 `is_cold()` 记进 `HwScale`。

### 第二步：逐点批量打分

图搜索每弹出一个候选，收集未访问邻居，调用 `FilteredScorer::score_points`。它先按删除位图与过滤条件筛掉不合格点、按 `limit` 截断，再让底层 raw scorer 的 `score_stored_batch` 打分。`QuantizedQueryScorer::score_stored_batch` 先按 `ids.len() * quantized_vector_size()` 记 IO，再调 `quantized_data.score_points(&self.query, ids, scores)`——一次调用给整批邻居出分，而不是逐点往返。

### 第三步：查表累加的具体内核

标量路径走整数点积：`impl_score_dot` 对 `encoded_query` 与点码按 `actual_dim` 逐字节乘加，`postprocess_score` 把整数和还原成近似距离。乘积路径查 LUT：`lut` 按"子段 × 中心"排布，点码每字节是一个中心编号，指针每跳一格跨过一个 `centroids_count`，把该子段的距离取出来累加。两条路都不再碰原始浮点向量。

### 第四步：点到点打分走 internal 分支

建图期要算两个已存点的距离，`QuantizedScorerBuilder` 的 `internal_raw_scorer` 调 `new_internal`。它靠 `encode_internal_vector(point_id)` 把某点的码变成查询；若量化器不支持（PQ），返回 `InternalScorerUnsupported`，建图逻辑据此选择别的打分路径。这个失败是显式的类型，不是 panic。

### 第五步：量化粗排与精确重打分的分叉

`is_quantized_search` 在段有量化、查询没设 `ignore` 也不 `exact` 时返回 true，图搜索的 `construct_search_scorer` 就把量化存储塞进 `FilteredScorer`，全程用近似距游走。拿到结果后 `postprocess_search_result` 看 `rescore`：为真时构造一个 `quantized_vectors` 传 `None` 的 scorer，用原始向量对候选重新打分、排序、`truncate(top)`。加速就来自"游走阶段全程不打原始向量，只对最后 top-k 付一次精确钱"。

<figure class="wiki-viz" data-viz="qdrant-qscore-threshold-fork" data-kind="flow-chart" data-title="量化粗排与精确重打分的分叉：游走全程用码，收尾只对 top-k 打原始向量"></figure>

## 一次操作里数据怎么变

一次"对已量化段做 top-10 搜索"的量化打分链路：

| 步 | 动作 | 数据状态 | 结果 |
|---|---|---|---|
| 0 | 构造 scorer | 查询做完预处理与 `encode_query` | 查表结构就绪 |
| 1 | 图搜索弹候选 | 候选池与访问标记在 `SearchContext` | 待评分邻居集 |
| 2 | `score_points` 筛选 | 删除/过滤后的邻居 id | 合法点集 |
| 3 | `score_stored_batch` | 记 IO、调 `score_points` 扫码 | 每点近似距 |
| 4 | 加入候选池 | 打分点与 `lower_bound` 比较 | 图游走推进 |
| 5 | 出结果 | top-k 近似分 | 待重打分 |
| 6 | `rescore` | 原始向量对候选重打分 | 精确 top-10 |

第 3 步是唯一的"近似距"来源，第 6 步才把分换成精确值。若 `rescore` 关闭，第 6 步跳过，直接 `truncate(top)`——用户拿到的是近似排序结果，这也是 `ignore`/`rescore` 参数存在的意义。

### 关掉量化的路径

若查询设了 `ignore=true` 或 `exact=true`，`is_quantized_search` 返回 false，`construct_search_scorer` 把量化存储这一路断开，`FilteredScorer::new` 走 `vectors.build_raw_scorer`。整条游走都用原始浮点打分，结果精确但慢。量化副本还在盘上，只是这次查询不碰它。

### 带内联向量的图路径

若图文件内联了码（`has_inline_vectors()` 为真）且量化搜索开启，`search_with_vectors` 会走专门分支：邻居的码直接来自图边字节，`links_bytes` 用量化 scorer 的 `score_bytes` 打粗分，`base_bytes` 用原始向量 scorer 打精确分。候选的粗分跌破 `lower_bound` 时才用 base scorer 精确打一次——这是"迟到一步的精确打分"，和收尾 rescore 是两处不同的纠偏点。

### 一次打分里的字节账

把 128 维浮点向量压成 128 字节的标量码后，`score_stored_batch` 记 IO 时按 `ids.len() * quantized_vector_size()` 累加。原本每个邻居要读 128×4=512 字节，现在只读 128 字节——四分之一。乘积量化的码更短，每子段一个字节，压缩比由 `compression` 决定。图搜索每扩大一层就访问一批邻居，单批省下的字节乘以批数，才是量化加速的主体；查询编码的那一次预算相对这点省算可以忽略。

### 从结果回看哪个分被保留

游走到最后，`postprocess_search_result` 决定了用户看到哪种分。若 `rescore` 为真，候选里的近似分被原始向量分整体替换，排序重做；若为假，近似分就是最终分。这一点提醒调用方：量化搜索返回的 `score` 字段语义取决于查询参数，做阈值过滤或分数比较时不能默认它是精确的——它可能是码空间里的近似量，带有 `alpha`、`offset`、`multiplier` 还原后的量纲。

## 关键取舍

**一次预编码 vs 每次重算。** 查询编码只在构造期做，换来对每批点的零预处理开销；代价是 scorer 要持有查询结构，且冷数据下 `HwScale` 要把 IO 如实计入。

**近似打分 vs 精确重打分。** 游走全程用码省下大量浮点计算，收尾用原始向量纠偏；代价是近似分可能把真正的好点挤到候选池外——所以才有 `oversampling` 先把 top 放大。

**统一接口 vs 类型细节。** `QueryScorer` 让图搜索与量化算法解耦；代价是 scorer 无法表达"某次打分必须精确"这种语义，只能靠上层分叉。

**点到点打分可选 vs 强制。** `encode_internal_vector` 让标量能建图、PQ 不能，失败是显式 `InternalScorerUnsupported`；好处是不会用丢精度的查询造出错误的图边。

## 边界与常见误解

- **以为量化分就是最终分。** 不是。图游走用的是近似距，只有 `rescore` 为真才用原始向量重打；默认取值由 `default_rescoring` 决定。
- **以为每次打分都重新编码查询。** 不会。`encode_query` 只在 `new` 里做一次，结果随 scorer 复用整轮搜索。
- **以为 PQ 也能做点到点打分。** 不能。`EncodedVectorsPQ::encode_internal_vector` 返回 `None`，`new_internal` 报 `InternalScorerUnsupported`。
- **以为打分不读盘。** 冷存储下 `HwScale.vector_io_read` 会按码长累加 IO，量化省的是字节数，不是零读盘。
- **以为 `ignore=true` 只是忽略打分。** 它会让 `is_quantized_search` 返回 false，整条游走都走原始向量，量化副本被彻底旁路。
- **以为 `score_bytes` 和 `score_stored_batch` 是两条独立打分逻辑。** 它们最终都委托给量化存储的 `score_bytes`/`score_points`，只是入口形态不同（内联字节 vs 点 ID）。
- **以为近似分一定把好点排在后面。** 多数时候如此，但 oversampling 的存在正说明近似分也可能漏掉好点，需要放大候选再纠偏。
- **以为查询也被存成码字典。** 标量查询是字节串、乘积查询是距离查找表，两者都只在本次搜索内存活，搜索结束即释放，不写回段文件。
- **以为 scorer 持有原始向量。** 它只借量化数据 `&TEncodedVectors` 与一份查询编码；原始向量只在 rescore 时才由上层重新读取，两个世界是分开的。

## 源码落点

下表把本文提到的关键符号落到真实文件。读码时建议先看 scorer 本体的三个字段与两个构造入口，再看 `EncodedVectors` trait 如何把打分委托给各量化器，最后看搜索收尾的重打分分叉。`quantized_query_scorer.rs` 是主战场，其余文件提供编码与装配上下文。

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/vector_storage/quantized/quantized_query_scorer.rs` | `QuantizedQueryScorer` / `new_internal` / `score_stored_batch` | 查询预编码、逐点近似打分、internal 打分入口 |
| `lib/segment/src/vector_storage/quantized/quantized_scorer_builder.rs` | `QuantizedScorerBuilder` / `internal_raw_scorer` | 按存储变体装配 scorer、点到点打分分派 |
| `lib/quantization/src/encoded_vectors.rs` | `EncodedVectors` / `encode_query` / `score_points` | 通用查询编码与打分契约 |
| `lib/quantization/src/encoded_vectors_pq.rs` | `EncodedQueryPQ` / `lut` / `score_point_simple` | 子段距离查找表与按段查表累加 |
| `lib/quantization/src/encoded_vectors_u8.rs` | `EncodedQueryU8` / `encode_int8_query` / `postprocess_score` | 标量查询字节串与分数还原 |
| `lib/segment/src/index/vector_index_search_common.rs` | `is_quantized_search` / `postprocess_search_result` | 量化开关判定与精确重打分分叉 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`quantized_query_scorer.rs` 与各量化器编码实现的直接出处。
- [Qdrant 量化搜索文档](https://qdrant.tech/documentation/guides/quantization/)：`ignore`、`rescore`、`oversampling` 三个查询参数的用户侧语义。

## 与主核 / AI 的关系

主核（`engine/db/`）若要做"编码一次、反复打分、末端纠偏"的近似检索，这一页提供四条可迁移经验。

1. **查询编码与逐点打分分离。** 把贵的一次性变换放到构造期，把廉价的复用放到热路径；给 agent 写检索器时，明确哪些计算只做一次。
2. **抽象成统一打分接口。** `QueryScorer` 让调用方与量化算法解耦；给 agent 设计插件式打分器时，先定接口再接实现。
3. **近似与精确分层，且显式暴露纠偏开关。** 游走用近似分、收尾用精确分，`rescore` 让代价可见；给 agent 写检索流程时，把"哪一步牺牲精度"写成可配置项。
4. **能力不支持要显式报错。** `encode_internal_vector` 对 PQ 返回 `None` 而非硬造查询；给 agent 做能力探测时，让"不支持"成为一等公民，不要静默降级。
