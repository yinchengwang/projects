---
project: qdrant
feature: scalar-quantization
title: 标量量化 ScalarQuantization：逐维分档近似
page_type: feature
schema_version: 2
refs:
  - path: lib/quantization/src/encoded_vectors_u8.rs
    symbols: [EncodedVectorsU8, ScalarParameters, MetadataInt8, encode, encode_value, alpha_offset_from_min_max, get_shift, score_point_simple, impl_score_dot, impl_score_l1, ALIGNMENT, ADDITIONAL_CONSTANT_SIZE]
  - path: lib/quantization/src/quantile.rs
    symbols: [find_min_max_from_iter, find_quantile_interval, take_random_vectors, SAMPLE_SIZE]
  - path: lib/segment/src/types.rs
    symbols: [ScalarQuantizationConfig, ScalarQuantization, ScalarType, mismatch_requires_rebuild, memory_placement]
  - path: lib/segment/src/vector_storage/quantized/quantized_vectors/scalar/create.rs
    symbols: [create_scalar, create_scalar_multi, convert_scalar_encoding, QuantizedVectorsStorageType]
  - path: lib/segment/src/vector_storage/quantized/quantized_query_scorer.rs
    symbols: [QuantizedQueryScorer, score_stored_batch, quantization_preprocess]
  - path: lib/segment/src/index/vector_index_search_common.rs
    symbols: [is_quantized_search, get_oversampled_top, postprocess_search_result]
---

# 标量量化 ScalarQuantization：逐维分档近似

## 先讲个场景

你有一个千万级、768 维的向量集合，原始存储是 f32：每条向量 768×4 = 3072 字节，一千万条就是 30 GB 裸向量，加上索引和图，内存吃紧。你想把向量压缩到原来的四分之一左右，同时还能接受"先粗排、再用原始向量精排"的两级检索。qdrant 的标量量化把每个浮点维度映成一个字节码存起来：查询时把查询向量也编码成字节，用整数点积在码上快速累加出近似分，捞出比 TopK 多若干倍的候选，再用原始向量重打分纠偏。

这里有一个几乎所有人都记错的细节：**qdrant 的 int8 标量量化实际把值映到 0 到 127，不是 0 到 255**。`MetadataInt8::encode_value` 的核心一行是 `i.clamp(0.0, 127.0).round() as u8`——虽然码存进 `u8`（0 到 255 都能表示），但有效码宽只有 7 位（128 档）。缩放步长 `alpha = (max - min) / 127`。这一页按源码实情写，不复述"0 到 255 的字节码"这个常见但不准确的说法。

第二个容易低估的问题是分位截断。`ScalarQuantizationConfig.quantile` 取值在 0.5 到 1.0，设了之后先用随机采样估出分位区间，拿区间的 min/max 而不是全集 min/max 来定 `alpha` 与 `offset`——离群点被截掉，编码分辨率集中在主体的值域上。第三个问题是量化误差怎么补回：`get_oversampled_top` 先把候选数乘上过采样倍数，`postprocess_search_result` 再用原始向量重打分并截断。这一页从编码公式出发，一路拆到训练扫描、码布局、打分内核与重打分恢复。

<figure class="wiki-viz" data-viz="qdrant-scalar-value-bins" data-kind="array-segments" data-title="值域切档与档位中点：每维值被映成 0 到 127 的码"></figure>

## 一句话职责

`EncodedVectorsU8` 是 int8 标量量化的编码器与打分器：训练期用 `find_min_max_from_iter` 或 `find_quantile_interval` 定出值域上下限，算 `alpha = (max-min)/127`、`offset = min`，`encode_value` 把每维映到 0..127 的码；查询期 `encode_int8_query` 把查询也编码，打分用整数点积/绝对差内核累加，`postprocess_score` 乘回 `alpha²` 或 `alpha` 并加偏移常数还原近似分；存储体积约为原来的四分之一（每维一字节加一个 f32 偏移常数头）。

## 机制是什么

### 它解决什么

**第一，把浮点向量压成字节码。** 原始 f32 每维 4 字节，标量量化每维 1 字节（再加一个 4 字节的向量级偏移常数）。`get_quantized_vector_size` 返回 `actual_dim + ADDITIONAL_CONSTANT_SIZE`，其中 `actual_dim` 是把维度补齐到 `ALIGNMENT`（16）的倍数后的值。所以实际体积比是 `(actual_dim + 4) / (dim × 4)`——略大于严格的四分之一，因为补齐和头部有额外开销。对 768 维，`actual_dim = 768`（已是 16 的倍数），每条 772 字节，约是 3072 字节的 25.1%。

**第二，用整数累加替代浮点乘加。** 打分内核 `impl_score_dot` 与 `impl_score_l1` 用 `i32` 累加器逐维做 `i32::from(*q_ptr.add(i)) * i32::from(*v_ptr.add(i))` 与 `abs_diff`。字节码让 SIMD 一次能处理更多元素——源码还有 AVX-VNNI、AVX、SSE、NEON 的多份实现（如 `impl_score_dot_avx512_vnni`、`impl_score_dot_avx`），用整数点积指令吞下整段码。这是量化加速的真正来源：不只是省内存，更是省算力。

**第三，用分位截断抗离群点。** 若直接取全集 min/max，一个极端离群值会把值域撑得很大，主体数据的码全挤在少数几档里，分辨率浪费在尾部。设了 `quantile` 后，`find_quantile_interval` 随机采样，用 `select_nth_unstable_by` 找出两端分位点的值作为 min/max。源码注释解释了为什么采样就够：分位估计的方差只取决于样本数 R，与总体 count 无关——读完所有 count 条只增加 IO 和算力，不提升精度。

### 它不解决什么

- **不是无损压缩。** 一步量化必然丢精度：一个值 `x` 被映成 `round((x - offset)/alpha)`，再还原时用 `alpha·c + offset`，中间损失落在半档以内。
- **不保留原始向量。** 量化副本是"另一个文件"，原始向量存储仍在；重打分必须回取原始向量。量化段关闭后原始向量还在。
- **不可变。** `create_scalar` 开头就拒绝 `!storage_type.is_immutable()`：`Mutable scalar quantization is not supported`。量化码只在段优化时一次性构建，写入期不增量维护。
- **不统一所有距离的还原公式。** `multiplier` 按 `DistanceType` 分支：Dot/Cosine 是 `alpha²`，L1 是 `alpha`，L2 是 `-2·alpha²`；再加上向量级偏移常数与 `get_shift()` 的补偿，公式随度量走。

### 上下游是谁

- **上游**：集合配置的 `QuantizationConfig::Scalar(ScalarQuantizationConfig)` 声明 `type`、`quantile`、`memory`；段优化器把原始向量迭代器和 `keep` 标志（标记哪些点是真实的、哪些是删除占位）交给 `create_scalar`。
- **下游**：`QuantizedQueryScorer` 用 `encode_query` 把查询编码成 `EncodedQueryU8`，打分时调 `score_point_simple`；`get_oversampled_top` 决定多捞多少候选，`postprocess_search_result` 用原始向量重打分。
- **邻居**：多向量有 `create_scalar_multi`，它把每点的多条内层向量都编码，再配一份 `MultivectorOffset`；量化库侧的 `VectorParameters` 携带 `distance_type` 与 `invert` 开关，决定还原公式的符号。

## 数据结构长什么样

### 配置：ScalarQuantizationConfig

```rust
pub struct ScalarQuantizationConfig {
    pub r#type: ScalarType,              // 目前只有 Int8
    pub quantile: Option<f32>,           // [0.5, 1.0]，None 表示用全集值域
    pub always_ram: Option<bool>,        // 已废弃，用 memory 代替
    pub memory: Option<Memory>,          // 量化码放内存还是磁盘
}
```

`ScalarType` 目前只有 `Int8` 一个变体且是默认值。`quantile` 带 `#[validate(range(min = 0.5, max = 1.0))]`，序列化为 snake_case。`memory_placement` 用 `Memory::resolve(self.memory, legacy_always_ram_placement(self.always_ram))` 把新参数与废弃的 `always_ram` 合并：`always_ram=true` 映射到 `Memory::Pinned`（常驻内存），`false` 或未设表示跟随原始向量存储的放置策略。`mismatch_requires_rebuild` 目前就是 `self != other`——任何配置差异都要求重建量化副本。

### 码本参数：ScalarParameters 与 MetadataInt8

```rust
pub struct ScalarParameters {
    pub actual_dim: usize,
    pub alpha: f32,
    pub offset: f32,
    pub multiplier: f32,
}

struct MetadataInt8 {
    actual_dim: usize, alpha: f32, offset: f32,
    multiplier: f32, vector_parameters: VectorParameters,
}
```

`ScalarParameters` 是公开的四个参数，`MetadataInt8` 是多一份 `vector_parameters` 的落盘版本（序列化到元数据 JSON）。`alpha` 是档宽、`offset` 是值域下界、`multiplier` 是把整数分还原成浮点分的缩放系数、`actual_dim` 是补齐后的维度。`parameters()` 与 `from_parameters()` 让同一份码能在别处用同样的参数重新装配——这是远程建图只传量化码的场景所需要的能力。

### 码布局：一字节一档 + 四字节头

每条编码向量由 `actual_dim + 4` 字节组成：前 4 字节（`ADDITIONAL_CONSTANT_SIZE = size_of::<f32>()`）存一个 f32 的向量级偏移常数 `vector_offset`，后面 `actual_dim` 个字节是每维一个码。`parse_vec_data` 用 `read_unaligned` 把头 4 字节读成 f32，剩下的字节片作码。补齐发生在尾部：若 `dim` 不是 16 的倍数，追加 `ALIGNMENT - dim % ALIGNMENT` 个占位码——Dot/Cosine 填 0 对应的码，L1/L2 填 `offset` 对应的码，让占位维度对距离的贡献归零。

<figure class="wiki-viz" data-viz="qdrant-scalar-code-layout" data-kind="array-segments" data-title="一条编码向量的字节布局：4 字节偏移常数头加逐维一字节码"></figure>

### 分位区间：按值而非按维统计

`find_min_max_from_iter` 遍历所有向量的所有标量值取全局 min/max——注意这是跨所有维度、所有向量的一个全局区间，不是每维一套 `(alpha, offset)`。`find_quantile_interval` 同样在打平的值上做分位：`take_random_vectors` 随机采样若干向量，把它们的所有值拼进 `data_slice`，用两次 `select_nth_unstable_by` 找出第 `cut_index` 小与第 `len - cut_index` 大的值，再取这段的 min/max。`cut_index = max(1, min((len-1)/2, (count·(1-quantile)/2) as usize))`——quantile 越接近 1，切掉的尾部越少。采样数由 `SAMPLE_SIZE` 决定，与向量总数无关。

### 打分器与过采样参数

`QuantizedQueryScorer` 持有 `query: TEncodedVectors::EncodedQuery`（即 `EncodedQueryU8`，含 `offset` 与字节码）、`quantized_data` 引用与 `HwScale` 记账器。`SearchParams.quantization` 里带 `rescore`、`oversampling`、`ignore` 三个开关：`is_quantized_search` 要求有量化存储、`ignore` 为假、`exact` 为假；`get_oversampled_top` 在量化启用且 `oversampling > 1.0` 时把 `top` 放大成 `(oversampling × top) as usize`。

### 落盘文件组与内存、mmap 两种后端

量化副本在段目录里是独立的一组文件：元数据 JSON 记录 `Metadata`（Int8 变体含 `actual_dim`、`alpha`、`offset`、`multiplier`、`vector_parameters`），数据文件按后端不同用 `QuantizedRamStorageBuilder` 或 `QuantizedStorageBuilder` 构建。`QuantizedVectorStorage` 枚举有 `ScalarRam` 与 `ScalarMmap` 两支——前者把码读进内存便于高速随机访问，后者走 mmap 让操作系统按需调页。`is_ram(memory_placement(), cold_vector_storage)` 决定走哪支：`Memory::Pinned` 强制内存，`Cold` 走 mmap，未设时跟随原始向量存储的冷热属性。加载时 `EncodedVectorsU8::load` 读回元数据后立刻 `validate_storage_vector_size`，校验码文件的每条长度等于 `quantized_vector_size()`——这个一次性校验让热路径的 `score_bytes` 可以信任尺寸不变式，省掉每次读的边界判断。

## 怎么实现的

### 第一步：建段时接住量化配置

标量量化不是写入期维护的，而是段优化时一次性构建。`create_scalar` 接收原始向量迭代器、`keep` 迭代器（标记真实点，删除占位点为 false）、`VectorParameters`、`vectors_count`、`ScalarQuantizationConfig`、存储类型、路径与停止标志。它先检查 `storage_type.is_immutable()`——量化码不可变，所以在可追加段上直接报 `Mutable scalar quantization is not supported`。`encoding = Self::convert_scalar_encoding(scalar_config.r#type)` 把配置里的 `ScalarType` 转成量化库的编码枚举。`keep` 的存在很关键：训练 `alpha/offset` 时只看 `keep` 为真的向量，删除占位的垃圾值不会污染值域估计；但源码也会对所有向量编码（包括占位），只是它们不参与定标。

### 第二步：决定码放内存还是 mmap

`in_ram = Self::is_ram(scalar_config.memory_placement(), cold_vector_storage)` 决定存储后端。`memory_placement()` 把新 `memory` 参数与废弃 `always_ram` 合并成 `Memory` 枚举；`is_ram` 再结合原始存储是否 cold 判断。走内存分支用 `QuantizedRamStorageBuilder`，走磁盘分支用 `QuantizedStorageBuilder`，两者都按 `quantized_vector_size = get_quantized_vector_size(vector_parameters)` 预留每条的字节数。最终产出 `QuantizedVectorStorage::ScalarRam` 或 `ScalarMmap`。`meta_path` 是元数据 JSON，记录 `alpha/offset/multiplier/actual_dim/vector_parameters`，重启加载时按它重建 `MetadataInt8`，并 `validate_storage_vector_size` 校验码长与元数据一致——这个校验让热路径 `score_bytes` 可以不带逐次尺寸检查。

### 第三步：训练扫描定值域

`EncodedVectorsU8::encode` 先取 `actual_dim = get_actual_dim(vector_parameters)`，再把 `orig_data` 与 `keep` 成对送进 `calibration_vectors`，得到 `(calibration_data, calibration_count)`——只保留真实点的向量作校准集。若校准集为空，`alpha/offset/multiplier` 全置 0，直接写一份零范围元数据返回（此时库里没有可打分的真实向量）。否则默认调 `find_alpha_offset_size_dim(calibration_data)`，它内部就是 `find_min_max_from_iter` 加 `alpha_offset_from_min_max`：`alpha = (max - min) / 127.0`，`offset = min`。注意除数是 127 而不是 255——这是"0 到 127"说法的源头，也是本页最重要的源码事实。

### 第四步：分位截断覆盖默认值

若 `quantile` 有值，用 `find_quantile_interval(calibration_data, dim, calibration_count, quantile, stopped)` 重新定区间。这个函数有两个短路：`count < 127` 或 `quantile >= 1.0` 时返回 `None`，退回默认的 min/max。否则 `take_random_vectors` 随机采样，把采样向量的值打平进 `data_slice`，用 `select_nth_unstable_by` 两次定位分位点，取中间段的 min/max，再 `alpha_offset_from_min_max` 算新参数。源码注释点明了采样理论：分位估计的方差只与样本数 R 有关，读完整个数据集不提升精度——所以 `SAMPLE_SIZE` 是精度与 IO 的旋钮，不是 `count`。`stopped` 标志在采样与打平循环里反复检查，让长时间训练能被取消。

### 第五步：算还原系数 multiplier

`multiplier` 按 `DistanceType` 分支，每一支都带推导注释。Dot/Cosine：`(αx-o)(αy-o) = α²xy - αo(x+y) + o²`，点积内核只算 `xy` 项，所以乘 `alpha²`。L1：`|(αx-o)-(αy-o)| = α|x-y|`，乘 `alpha`。L2：`(αx-o-αy+o)² = α²(x-y)² = α²x² - 2α²xy + α²y²`，点积内核算的是 `xy`，系数是 `-2α²` 再用 `vector_offset` 补上 `x²/y²` 项。最后若 `vector_parameters.invert` 为真，整个 multiplier 取反——`invert` 是量化库用来统一"越大越好/越小越好"的开关。这段把浮点度量的语义压缩成一个系数加一个偏移常数。

### 第六步：逐向量编码并计算偏移常数

主循环遍历每条原始向量：先查 `stopped`，再 `Vec::with_capacity(actual_dim + ADDITIONAL_CONSTANT_SIZE)`，写入一个 f32 占位（稍后回填偏移常数），然后逐维 `metadata.encode_value(value)` 压成字节追加。`encode_value` 是 `(value - offset) / alpha`，`clamp(0.0, 127.0)` 后 `round()` 成 u8——clamp 把超出值域的离群值压到端点，这正是分位截断"抗离群"的最后一道。补齐维度后算 `vector_offset`：Dot/Cosine 是所有码之和乘 `alpha·offset`，L1 是 0，L2 是码平方和乘 `alpha²`；`invert` 时取反，再加 `get_shift()`。最后把这个 f32 写回头 4 字节，`storage_builder.push_vector_data` 落盘。`get_shift()` 对 Dot/Cosine 返回 `actual_dim × offset²`（补回展开式里的 `o²` 项），对 L1/L2 返回 0（L2 的公共偏移在平方前抵消，不能加绝对偏移平方）。

### 第七步：查询向量走同样的编码

`encode_int8_query` 对查询的每一维 `encode_value`，补齐维度，然后按度量算查询侧偏移常数：Dot/Cosine 是查询码之和乘 `alpha·offset`，L2 是查询码平方和乘 `alpha²`，L1 是 0，`invert` 取反。`QuantizedQueryScorer::new` 在编码前先做 `TMetric::preprocess(raw_query)`（Cosine 归一化），再用 `TElement::quantization_preprocess(quantization_config, TMetric::distance(), original_query)` 把查询转到量化域，最后 `encode_query`。查询侧与库内向量用同一套 `alpha/offset/quantile`，所以两者在同一编码空间里可比——任何一侧漏做 preprocess 都会让近似分失真。

### 第八步：整数内核累加近似分

`score_point_simple` 取出向量头里的 `vector_offset` 和码片，按 `DistanceType` 选内核：Dot/Cosine/L2 走 `impl_score_dot`，L1 走 `impl_score_l1`。两者都用 `i32` 累加器逐维处理字节码——u8 转 i32 后相乘或取绝对差，累加进 i32 不会溢出（128×128=16384，768 维约 1.2e7，远小于 i32 上限）。x86_64 上若 CPU 支持 AVX-VNNI 或 AVX、或支持 SSE，会切到对应的 SIMD 实现（`impl_score_dot_avx512_vnni` 等），一次处理多段码；aarch64 有 NEON 版。累加完后 `postprocess_score(score, query.offset, vector_offset)` 用 `multiplier × score + query_offset + vector_offset` 把整数分还原成浮点近似分。

### 第九步：对称打分与内部打分

`SymmetricVectors::symmetric_vector` 把码按 `alpha·c + offset` 逐个还原成浮点，供需要对称视图的调用方用；`duplicate_key` 用码字节本身作重复检测的键。`score_point_simple_internal` 取两条库内向量各自的头与码，走同样的点积/绝对差内核，再用 `postprocess_internal_score` 还原——它先把 `vector_1_offset - get_shift()` 当作 query_offset，修正"两条都是库内向量"与"一条是查询"之间偏移常数的差异。建 HNSW 图时点间距离就靠这个内部打分，因此图结构是按量化近似分建的。

### 第十步：搜索期先过采样再重打分

`is_quantized_search` 判断本次搜索是否走量化：有量化存储、`ignore` 假、`exact` 假。`get_oversampled_top` 把 TopK 放大：`oversampling × top`，只有 `oversampling > 1.0` 才放大，否则就是原 top。图搜索或全扫描在这个放大的候选数上用量化码粗排。收尾 `postprocess_search_result` 判断 `rescore`：量化启用且 `SearchParams.quantization.rescore` 为真（未设时用 `default_rescoring()`）。若重打分，建一个 `FilteredScorer::new(query, vector_storage, None::<&Q>, ...)`——注意传的是 `None` 量化存储，即强制用原始向量打分——对所有候选重算精确分，`sort_unstable` 后 `reverse`，最后 `truncate(top)` 截回用户要的条数。这条链路把量化误差关在"候选召回"阶段，最终结果由原始向量矫正。

### 第十一步：多向量与远程建图的特化

`create_scalar_multi` 把多向量点的每条内层向量都编码，再配一份 `MultivectorOffset` 偏移表，产出 `ScalarRamMulti` 或 `ScalarMmapMulti`——量化空间里同样保留"一点多条向量"的变长布局。远程建图场景用 `parameters()` 与 `from_parameters()`：核心侧把码流给索引服务时不必传元数据，索引器用同一份 `ScalarParameters` 重新装配编码器就能打分。这要求 `from_parameters` 校验 `actual_dim` 与 `vector_parameters.dim` 一致，否则报错——防止用错参数解读码字节。

### 第十二步：配置变更触发重建

`mismatch_requires_rebuild` 在配置对比时判断是否需要重建量化副本。改 `quantile` 会改变 `alpha/offset`，旧码全部失效必须重训；改 `memory` 只是换存放位置，理论上不必重编码，但当前实现用 `self != other` 一刀切——任何字段变化都重建。重建由后台优化器完成：新段按新配置编码，换段后查询才走新码。这解释了"改量化配置为什么慢一拍生效"：配置立刻写入集合元数据，但物理码要等优化器产出新段。

<figure class="wiki-viz" data-viz="qdrant-scalar-rescore-curve" data-kind="curve-plot" data-title="过采样倍数增加时召回恢复曲线：候选越多越接近精确排序"></figure>

## 一次操作里数据怎么变

拿一个 4 维向量走一遍标量量化，假设校准集里全局 min = -2、max = 6（无分位截断）。

| 步 | 动作 | 数据状态 | 值 |
|---|---|---|---|
| 0 | 校准扫描 | 收集真实点各维值 | min=-2, max=6 |
| 1 | 算档宽 | `alpha = (max-min)/127` | 8/127 ≈ 0.0630 |
| 2 | 定下界 | `offset = min` | -2 |
| 3 | 算系数（Dot） | `multiplier = alpha²` | ≈ 0.00397 |
| 4 | 编码 `x=[1,3,5,-1]` | `round((x+2)/alpha)` | `[48, 79, 111, 16]` |
| 5 | 算向量偏移常数 | `sum(codes)·alpha·offset + dim·offset²` | 见下 |
| 6 | 组装编码向量 | 头 4 字节 f32 + 4 字节码 | 8 字节 |
| 7 | 查询编码 | 同样 encode_value | 查询码 |
| 8 | 打分 | 整数点积 × multiplier + 两偏移 | 近似分 |
| 9 | 过采样重打分 | 多捞候选后原始向量精排 | TopK |

第 3 步的系数随度量变：若是 L1，`multiplier = alpha ≈ 0.0630`；若是 L2，`multiplier = -2·alpha² ≈ -0.00794`，并靠 `vector_offset` 补回平方项。第 4 步能看到量化误差：`x=1` 映成码 48，还原 `alpha·48 + offset ≈ 1.024`，误差约 0.024，落在半档（alpha/2 ≈ 0.0315）以内。这正是标量量化的精度上限——档宽越小误差越小，但档数固定 128，所以只能靠缩窄值域（分位截断）来减小 alpha。

第 5 步的偏移常数把展开式里被丢掉的项补回来：Dot 下 `vector_offset = sum(codes)·alpha·offset + dim·offset²`，其中第二项就是 `get_shift()`。查询侧 `encode_int8_query` 算自己的 `query.offset`，打分时 `postprocess_score` 把 `multiplier·score + query_offset + vector_offset` 合起来还原。若少了任何一项，还原出的近似分就会有系统性偏差——排序可能仍大致正确，但阈值判断会整体偏移。这也解释了为什么元数据必须和码一起持久化：换一台机器、换一个段，只要 `alpha/offset/multiplier` 一致，同一份码就能被正确解读。

### 分位截断如何减小误差

若校准集里有一个离群值 100，全集 max 从 6 跳到 100，`alpha` 变成 102/127 ≈ 0.803，主体数据的码全挤在低位——误差一下子放大十几倍。设 `quantile = 0.99` 后，`find_quantile_interval` 采样，把 100 当作尾部切掉，用约 6 作 max，`alpha` 回到 0.063。所以分位参数不是"精度旋钮"而是"离群免疫旋钮"：它牺牲尾部极值点的编码精度（它们会被 clamp 到端点），换主体数据的分辨率。

### 过采样与重打分的召回恢复

量化粗排的近似分与精确分不完全同序：两个候选的近似分可能因量化误差而错位，真正的最优候选可能排在粗排第 K+1 名。`get_oversampled_top` 把候选数放大到 `oversampling × K`，让真正的最优候选有机会进入候选池；`postprocess_search_result` 再用原始向量精排，把错位的候选纠正回来。倍数越大，召回越接近精确排序，代价是重打分要读更多原始向量、算更多精确距离——这是一条可以用 `oversampling` 旋钮调节的召回/成本曲线。

## 关键取舍

**128 档而非 256 档。** `encode_value` clamp 到 127，有效码宽 7 位。这牺牲了半档精度（相比 256 档），换来的是编码值落在 u8 的正半区，点积累加永远非负、不会因符号位产生溢出差异，AVX-VNNI 等无符号整数点积指令可以直接用。源码没有解释这个选择的动机，但 `clamp(0.0, 127.0)` 是确凿事实——任何说"0 到 255"的描述都与源码不符。

**全局一套参数，而非每维一套。** `alpha/offset` 是所有维度共享的标量，不是每维一个。好处是元数据只有四个数、打分内核不需要按维查表；代价是各维值域差异大时，窄值域的维度分辨率被浪费、宽值域的维度误差偏大。用 TurboQuant 的旋转把能量摊匀可以缓解这一点，但那是另一条量化路径。

**量化码不可变，靠换段重建。** `create_scalar` 拒绝可变存储，量化码在段优化期一次性算好。这让热路径的码布局可以紧凑且只读（便于 mmap 和 SIMD），代价是改配置或新增向量都要等后台优化器重建新段——量化段本身不承接写入。

**粗排用码、精排用原向量。** 两级检索把量化误差关在候选召回阶段，最终结果由原始向量矫正。代价是原始向量存储不能丢，内存节省只体现在索引扫描阶段而非全库。

## 边界与常见误解

- **以为码是 0 到 255。** 错。`encode_value` 用 `clamp(0.0, 127.0)`，有效码是 0 到 127 共 128 档，尽管容器是 u8。
- **以为体积严格降到四分之一。** 实际是 `(actual_dim + 4)/(dim × 4)`：维度补齐到 16 的倍数，再加 4 字节偏移常数头，略高于 25%。
- **以为每维有自己的 alpha/offset。** 不是。标量量化对全库所有维的值用一个全局 `alpha/offset`；每维一套参数是乘积量化等路径的事。
- **以为设了 quantile 就能无损。** 分位截断只把离群值 clamp 到端点（丢失其精确值），牺牲尾部换主体分辨率，仍然有半档误差。
- **以为量化段不再需要原始向量。** 需要。重打分 `postprocess_search_result` 用 `FilteredScorer` 传 `None` 量化存储强制回原始向量精排，原始向量文件是纠偏的前提。
- **以为改 `memory` 不用重建码。** 当前 `mismatch_requires_rebuild` 就是 `self != other`，任何字段变化（含放置策略）都要求重建。
- **以为量化码能随写入增量更新。** 不能。`create_scalar` 明确拒绝可变存储，量化只在段优化期构建。
- **以为 `quantile` 设了就立刻生效。** 配置立刻写入，但码要等优化器重建新段后才换成新参数。
- **以为量化误差只影响分数不影响排序。** 会影响排序：两个候选的近似分可能因半档误差而错位，真正的最优候选可能落到粗排第 K+1 名。这正是需要过采样把候选池放大、再用原始向量重打分纠正的原因。
- **以为补回偏移常数是可选优化。** 不是。`vector_offset` 与 `get_shift()` 补回的是展开式里的 `alpha·offset` 交叉项和 `offset²` 常数项；少一项还原分就有系统性偏差，语义上相当于用错误的度量在打分。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/quantization/src/encoded_vectors_u8.rs` | `EncodedVectorsU8::encode` | 训练定标、逐向量编码、偏移常数回填 |
| `lib/quantization/src/encoded_vectors_u8.rs` | `encode_value` | `(x-offset)/alpha` clamp 到 0..127 后取整 |
| `lib/quantization/src/encoded_vectors_u8.rs` | `alpha_offset_from_min_max` | `alpha=(max-min)/127`、`offset=min` |
| `lib/quantization/src/encoded_vectors_u8.rs` | `impl_score_dot` / `impl_score_l1` | 整数点积/绝对差打分内核 |
| `lib/quantization/src/quantile.rs` | `find_quantile_interval` | 随机采样按分位点定截断区间 |
| `lib/segment/src/types.rs` | `ScalarQuantizationConfig` | `type`/`quantile`/`memory` 配置与重建判定 |
| `lib/segment/src/vector_storage/quantized/quantized_vectors/scalar/create.rs` | `create_scalar` | 段优化期构建不可变量化副本 |
| `lib/segment/src/vector_storage/quantized/quantized_query_scorer.rs` | `QuantizedQueryScorer` | 查询编码与量化打分入口 |
| `lib/segment/src/index/vector_index_search_common.rs` | `postprocess_search_result` | 原始向量重打分截断纠偏 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`encoded_vectors_u8.rs`、`quantile.rs`、`scalar/create.rs` 的直接出处。
- [Product Quantization 论文（arXiv:1704.03865）](https://arxiv.org/abs/1704.03865)：向量量化压缩与重打分的经典背景。
- [Qdrant 量化文档](https://qdrant.tech/documentation/guides/quantization/)：标量量化的用户侧配置与 `quantile`/`oversampling` 说明。

## 与主核 / AI 的关系

主核（`engine/db/`）若要实现标量量化，这一页提供四条可迁移的经验。

1. **先查清真实码宽再写文档。** `encode_value` 的 `clamp(0.0, 127.0)` 说明有效码是 7 位而非 8 位——给 agent 写技术文档时，任何" Reduce to 1/4""0-255"这类断言都要回源码逐字核，否则以讹传讹。
2. **定标数据要排除占位点。** `keep` 迭代器把删除占位的垃圾值挡在 `alpha/offset` 训练之外。给 agent 写训练管线时，先想清楚哪些数据算"真实样本"，别让墓碑值污染统计量。
3. **分位截断是抗离群而不是提精度。** 采样估分位省 IO、截尾部保主体分辨率。给 agent 设计定标流程时，把"抗离群旋钮"和"精度旋钮"分开命名，避免误调。
4. **两级检索把误差关进候选阶段。** 量化粗排、原始向量精排，`oversampling` 是召回/成本的显式旋钮。给 agent 写近似检索时，不要指望单一近似分既准又快，分层纠偏才是可控方案。
