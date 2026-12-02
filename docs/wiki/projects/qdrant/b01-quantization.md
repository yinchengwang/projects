---
project: qdrant
feature: quantization
title: 标量/乘积/二值量化
page_type: feature
schema_version: 1
refs:
  - path: lib/quantization/src/encoded_vectors_u8.rs
    symbols: [EncodedVectorsU8, ScalarParameters, encode_value]
  - path: lib/quantization/src/encoded_vectors_pq.rs
    symbols: [EncodedVectorsPQ, CENTROIDS_COUNT]
  - path: lib/quantization/src/encoded_vectors_binary.rs
    symbols: [EncodedVectorsBin, Encoding]
---
## 一句话职责

把浮点向量编码成 int8 / 乘积量化 / 1~2 bit 的紧凑表示，并在打分后用校准参数把近似分数还原到可与原始向量比较的尺度。

## 机制是什么

`lib/quantization/`（crate）提供三种编码，`lib.rs` 一次性 re-export：`EncodedVectorsU8`（标量量化）、`EncodedVectorsPQ`（乘积量化）、`EncodedVectorsBin`（二值量化），外加 `turboquant`（ TurboQuant 多角度编码）与 `kmeans`、`quantile`、`symmetric_vectors` 等支撑模块。

**标量量化（int8）** 把每个 float 映射到 0..127 的 u8。核心是 `MetadataInt8` 的三个校准量：`offset`（最小值偏移）、`alpha`（区间宽度）、`multiplier`（分数还原系数）。`encode_value(value) = clamp((value - offset) / alpha, 0, 127).round()`。每个编码向量开头还额外存一个 `f32`（`ADDITIONAL_CONSTANT_SIZE`）作为该向量的 offset，用于还原分数。

**乘积量化（PQ）** 把 dim 维向量切成若干连续 chunk，每个 chunk 独立做 k-means，用 256 个质心（`CENTROIDS_COUNT = 256`）的索引代替原始值——一个 chunk 只需 1 字节。查询时 `EncodedQueryPQ` 预计算每个 chunk 到 256 个质心的距离表（LUT），打分变成查表相加。`KMEANS_SAMPLE_SIZE = 10_000`、`KMEANS_MAX_ITERATIONS = 100`、`KMEANS_ACCURACY = 1e-5` 是训练常数。

**二值量化（BQ）** 更激进：`Encoding` 枚举有 `OneBit` / `TwoBits` / `OneAndHalfBits` 三值；`encode_one_bit_vector` 只看 `v > 0.0`（注释说「It's expected that the vector value is in range [-1; 1]」），把符号位存成 1 bit。`QueryEncoding` 允许查询端用 `SameAsStorage` / `Scalar4bits` / `Scalar8bits`——存储 1 bit 但查询用 4/8 bit，是精度与速度的第三档旋钮。

## 怎么实现的

**标量量化的分数还原**是整页最关键的代码。`MetadataInt8::postprocess_score(score, query_offset, vector_offset) = multiplier * score + query_offset + vector_offset`。但点积量化后 `(x-a)(y-a) = xy - ax - ay + a²`，多出一个 `a²`——`get_shift()` 用 `match distance_type` 处理：`Dot | Cosine` 时返回 `actual_dim as f32 * offset * offset`，`L1 | L2` 时返回 `0.0`（注释说 L2 从平方差算，公共 offset 相减后抵消，加绝对 offset² 反而会让分数随平移变化）。最后按 `invert` 决定取正还是取负。

**PQ 的元数据校验**（`Metadata::validate`）是防御式编程的范例：注释明确「the scoring hot path does not bounds check it」——每个存储字节是 LUT 行的索引，**必须保证恰好 256 个质心**，任何 u8 索引才不会越界。`vector_division` 必须是 `0..dim` 的连续非空切分，否则 GPU shader 用第一个质心长度当 stride 会越界。校验失败在加载时报错，而不是等到搜索时崩。

**`EncodedVectorsPQ::encode` 的 docstring** 说：「Every vector of `data` is encoded, but the centroids are fitted only on the vectors whose flag in `keep` is set」——训练样本与编码样本可以不同（用 `keep` 位图挑选），避免让待索引数据污染质心。

**二值量化的 `EncodedBinVector::encode`** 按 `Encoding` 分派到三个函数：`encode_one_bit_vector`（符号位）、`encode_two_bits_vector`（结合 `VectorStats`）、`encode_one_and_half_bits_vector`。`QueryEncoding` 的三档让查询向量可以用更高精度编码，是「存储省空间、查询保精度」的分离。

**`SymmetricVectors` / `DuplicateKey`** 用于去重存储相同向量，`calibration_vectors` 用校准集决定量化误差的补偿——这些都是让近似分数「可用」的辅助机制。

## 关键取舍

**源码事实：** `lib/quantization/src/encoded_vectors_u8.rs`（1225 行）中 `ScalarQuantizationMethod` 枚举只有 `Int8` 一值，注释「Future methods can be added here」；`get_shift()` 对 `DistanceType::Dot | Cosine` 与 `DistanceType::L1 | L2` 分别返回 `dim * offset²` 与 `0.0`，并说明 L2 加绝对偏移会破坏平移不变性。`encoded_vectors_pq.rs`（789 行）中 `CENTROIDS_COUNT = 256`、`validate()` 的注释指出「the scoring hot path does not bounds check it」。encoded_vectors_binary.rs（1347 行）的 `encode_one_bit_vector` 注释写「flag is true if the value is positive / It's expected that the vector value is in range [-1; 1]」。

**架构推论：** 「int8 的 0..127 而非 0..255」是为有符号表示留余地——`alpha` 与 `offset` 的线性映射需要对称区间。

**架构推论：** 「按距离类型分别处理 offset²」说明量化不是纯压缩，而是**与度量耦合的数值重建**：换距离函数必须改校准公式。

**架构推论：** 「PQ 强制 256 质心」是**用格式约束换热路径零边界检查**——把风险前移到加载期校验。

**架构推论：** 「BQ 查询编码可高于存储编码」是**存储与查询的非对称量化**：索引省空间，查询保精度，是召回率与内存的主动调节。

**而有一处主核明显更强：「近似误差要能被量化与解释」。** qdrant 的量化分数是校准公式还原的近似值，没有类似 PG `EXPLAIN ANALYZE` 那种「估计 vs 实际」的误差可观测性——**「这个近似结果偏了多少」在主核里是可查询的执行统计，在 qdrant 里只有校准常量。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/quantization/src/encoded_vectors_u8.rs` | `EncodedVectorsU8` | int8 标量量化（1225 行） |
| `lib/quantization/src/encoded_vectors_u8.rs` | `ScalarParameters` / `encode_value` | offset/alpha 映射 |
| `lib/quantization/src/encoded_vectors_pq.rs` | `EncodedVectorsPQ` / `CENTROIDS_COUNT` | 256 质心乘积量化 |
| `lib/quantization/src/encoded_vectors_binary.rs` | `EncodedVectorsBin` / `Encoding` | 1/1.5/2 bit 二值量化 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [Qdrant 文档：量化](https://qdrant.tech/documentation/guides/quantization/)
- [Product Quantization 论文（IEEE TPAMI）](https://ieeexplore.ieee.org/document/5432202)

## 与主核 / AI 的关系

量化对应主核的**压缩与近似索引**能力，如 TOAST 压缩与 pgvector 的半精度存储。

**int8 的 offset/alpha/multiplier 校准**对应 PG 的 `EXPLAIN ANALYZE` 的 estimated vs actual rows：都是**对真实值的近似估计 + 还原系数**。区别在于 PG 的估计误差在执行后可观测，qdrant 的量化误差只在构建期校准。

**PQ 的 256 质心与 LUT**对应 PG 的BRIN 索引：用粗粒度摘要（每页的 min/max）代替精确值，查询时先筛摘要再回表——PQ 用质心索引代替原始向量，都是「摘要换空间」。

**BQ 的 1 bit 符号位存储**对应 PG TOAST 的位图压缩：把高精度值压成近似表示，牺牲精度换容量。

**`Metadata::validate` 的加载期校验**对应 PG 的 `pg_index.indisvalid`：数据在可用前先验证格式正确性——**「加载即校验」避免运行期崩溃**。

**「按距离类型分别处理 offset²」**对应 PG planner 对不同算子用不同 selectivity 估计公式——**近似策略必须与语义（距离函数 / 操作符）耦合**。

对 agent 工程最直接的价值有五条。其一，**「量化要与度量耦合」**——agent 换距离函数时必须重做校准。其二，**「格式约束换热路径零检查」**——agent 的高频路径要把校验前移到加载期。其三，**「非对称量化」**——agent 可让索引存储与查询编码用不同精度。其四，**「近似误差要可观测」**——agent 要记录检索召回的估计与实际差距。其五，**「加载即校验」**——agent 加载模型/索引数据时要先验证元数据不变量。
