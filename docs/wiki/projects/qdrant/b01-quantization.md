---
project: qdrant
feature: quantization
title: 标量/乘积/二值量化
page_type: feature
schema_version: 2
refs:
  - path: lib/quantization/src/encoded_vectors_u8.rs
    symbols: [EncodedVectorsU8, ScalarParameters, encode_value]
  - path: lib/quantization/src/encoded_vectors_pq.rs
    symbols: [EncodedVectorsPQ, CENTROIDS_COUNT]
  - path: lib/quantization/src/encoded_vectors_binary.rs
    symbols: [EncodedVectorsBin, Encoding]
---

<figure class="wiki-viz" data-viz="qdrant-b01-quantization" data-kind="flow-chart" data-title="Qdrant 标量、乘积与二值量化：编码、LUT 与分数还原"></figure>

## 一句话职责

把浮点向量编码成 int8 / 乘积量化 / 1~2 bit 的紧凑表示，并在打分后用校准参数把近似分数还原到可与原始向量比较的尺度。

## 机制是什么

`lib/quantization/`（crate）提供三种编码，`lib.rs` 一次性 re-export：`EncodedVectorsU8`（标量量化）、`EncodedVectorsPQ`（乘积量化）、`EncodedVectorsBin`（二值量化），外加 `turboquant`（ TurboQuant 多角度编码）与 `kmeans`、`quantile`、`symmetric_vectors` 等支撑模块。

**标量量化（int8）** 把每个 float 映射到 0..127 的 u8。核心是 `MetadataInt8` 的三个校准量：`offset`（最小值偏移）、`alpha`（区间宽度）、`multiplier`（分数还原系数）。`encode_value(value) = clamp((value - offset) / alpha, 0, 127).round()`。每个编码向量开头还额外存一个 `f32`（`ADDITIONAL_CONSTANT_SIZE`）作为该向量的 offset，用于还原分数。

**乘积量化（PQ）** 把 dim 维向量切成若干连续 chunk，每个 chunk 独立做 k-means，用 256 个质心（`CENTROIDS_COUNT = 256`）的索引代替原始值——一个 chunk 只需 1 字节。查询时 `EncodedQueryPQ` 预计算每个 chunk 到 256 个质心的距离表（LUT），打分变成查表相加。`KMEANS_SAMPLE_SIZE = 10_000`、`KMEANS_MAX_ITERATIONS = 100`、`KMEANS_ACCURACY = 1e-5` 是训练常数。

**二值量化（BQ）** 更激进：`Encoding` 枚举有 `OneBit` / `TwoBits` / `OneAndHalfBits` 三值；`encode_one_bit_vector` 只看 `v > 0.0`（注释说「It's expected that the vector value is in range [-1; 1]」），把符号位存成 1 bit。`QueryEncoding` 允许查询端用 `SameAsStorage` / `Scalar4bits` / `Scalar8bits`——存储 1 bit 但查询用 4/8 bit，是精度与速度的第三档旋钮。

### 为什么饱和近似分数

原始分数与量化分数尺度不同 —— 用 multiplier、offset 还原到可比范围。

### 为什么离线校验

热路径不做边界检查 —— 所以质心数、切分的守恒在加载时一次校验掉。

### 为什么编码是 round 而不是 floor

取最近的量化级 —— clamp 之后四舍五入，误差最小。

### 为什么质心数固定 256

每个 chunk 的索引就是一个字节：256 个质心正好铺满 u8 的值域。

### 为什么提供三种量化

压缩比与精度的连续档位：int8、PQ 与二值。

### 为什么量化能省内存

每个 float 4 字节变成 u8 的 1 字节或更少 —— 内存小但分数要还原。

### 为什么用较小样本训练

KMEANS_SAMPLE_SIZE 万条 —— 质心不必看全量数据。

### 为什么存每向量 offset

各向量分布不同 —— 每向量一个偏移量让量化更准。

### 为什么两个偏移要分开加

查询与向量各自有自己的 offset —— 点积展开后两个交叉项。

## 怎么实现的

**标量量化的分数还原**是整页最关键的代码。`MetadataInt8::postprocess_score(score, query_offset, vector_offset) = multiplier * score + query_offset + vector_offset`。但点积量化后 `(x-a)(y-a) = xy - ax - ay + a²`，多出一个 `a²`——`get_shift()` 用 `match distance_type` 处理：`Dot | Cosine` 时返回 `actual_dim as f32 * offset * offset`，`L1 | L2` 时返回 `0.0`（注释说 L2 从平方差算，公共 offset 相减后抵消，加绝对 offset² 反而会让分数随平移变化）。最后按 `invert` 决定取正还是取负。

**PQ 的元数据校验**（`Metadata::validate`）是防御式编程的范例：注释明确「the scoring hot path does not bounds check it」——每个存储字节是 LUT 行的索引，**必须保证恰好 256 个质心**，任何 u8 索引才不会越界。`vector_division` 必须是 `0..dim` 的连续非空切分，否则 GPU shader 用第一个质心长度当 stride 会越界。校验失败在加载时报错，而不是等到搜索时崩。

**`EncodedVectorsPQ::encode` 的 docstring** 说：「Every vector of `data` is encoded, but the centroids are fitted only on the vectors whose flag in `keep` is set」——训练样本与编码样本可以不同（用 `keep` 位图挑选），避免让待索引数据污染质心。

**二值量化的 `EncodedBinVector::encode`** 按 `Encoding` 分派到三个函数：`encode_one_bit_vector`（符号位）、`encode_two_bits_vector`（结合 `VectorStats`）、`encode_one_and_half_bits_vector`。`QueryEncoding` 的三档让查询向量可以用更高精度编码，是「存储省空间、查询保精度」的分离。

**`SymmetricVectors` / `DuplicateKey`** 用于去重存储相同向量，`calibration_vectors` 用校准集决定量化误差的补偿——这些都是让近似分数「可用」的辅助机制。

### 为什么查询可以单独量化

存储与查询的精度解耦：QueryEncoding 让查询按更高精度编码 —— 不强制与存储一致。

### 为什么用 LUT

查询到质心的距离可以预计算：每个 chunk 一张 256 项的表 —— 打分变成查表相加。

### 为什么把常数写进元数据

KMEANS 的迭代次数与精度是训练参数 —— 量化后校验与还原要用。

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

## 先讲个场景

### 场景一：三种编码一个 crate

lib/quantization/ 提供 EncodedVectorsU8、EncodedVectorsPQ 与 EncodedVectorsBin —— lib.rs 一次性 re-export。

### 场景二：int8 的三个校准量

offset（最小值偏移）、alpha（区间宽度）、multiplier（分数还原系数）—— 编码是 clamp((value - offset) / alpha, 0, 127).round()。

### 场景三：查表加分

PQ 查询时 EncodedQueryPQ 预计算每个 chunk 到 256 个质心的距离表，打分变成查表相加。

### 场景四：存储 1 bit 查询 8 bit

QueryEncoding 允许查询端用 Scalar8bits，而存储用 OneBit —— 精度与速度的第三档旋钮。

### 场景五：校正误差的校准集

calibration_vectors 用校准集决定量化误差的补偿 —— 让近似分数「可用」。

### 场景六：重复向量只存一份

SymmetricVectors 与 DuplicateKey 用于去重存储相同向量 —— 省空间。

### 场景七：分数还原公式

postprocess_score(score, query_offset, vector_offset) = multiplier * score + query_offset + vector_offset。

### 场景八：三种编码共用一个 trait

EncodedVectors 是一套通用接口：编码、解码、打分与校准 —— 三个实现各自给。

### 场景九：L1 与 L2 的 shift 为 0

get_shift 对 L1 与 L2 返回 0.0 —— 注释说加绝对偏移会让分数随平移变化。

### 场景十：每向量一个 offset

编码向量开头存一个 f32 作为该向量的 offset —— 还原时用。

## 数据结构长什么样

### MetadataInt8

offset（最小值偏移）、alpha（区间宽度）、multiplier（分数还原系数）—— 三个校准量决定编码与还原。

### ScalarParameters

ScalarQuantizationMethod 枚举只有 Int8 一值（注释 Future methods can be added here）—— 参数里带量化方法。

### EncodedVectorsU8 的存储

每个编码向量开头额外存一个 f32（ADDITIONAL_CONSTANT_SIZE）作为该向量的 offset —— 用于还原分数。

### EncodedVectorsPQ 与常量

CENTROIDS_COUNT = 256；KMEANS_SAMPLE_SIZE = 10_000、KMEANS_MAX_ITERATIONS = 100、KMEANS_ACCURACY = 1e-5 —— 训练常数。

### PQ 的 vector_division

0..dim 的连续非空切分（每个 chunk 的长度）—— 校验要求它合法，否则 GPU shader 用第一个质心长度当 stride 会越界。

### 二值的 Encoding 枚举

OneBit、TwoBits、OneAndHalfBits —— 三种位宽。

### QueryEncoding

SameAsStorage、Scalar4bits、Scalar8bits —— 查询端的三档精度。

### EncodedBinVector 与 VectorStats

encode_two_bits_vector 结合 VectorStats —— 二值编码用到每维统计。

### EncodedVectorsPQ 的字段

centroids、vector_division 与编码数据 —— 加载时 validate 校验它们。

### LUT 表的大小

每个 chunk 256 个 float —— 预计算的距离表按 chunk 存。

### VectorStats 的内容

每维统计（如最大值）—— encode_two_bits_vector 用它定阈值。

### SymmetricVectors

存相同向量的去重结构 —— DuplicateKey 是它的键。

### turboquant 的模块

turboquant 是多角度编码 —— 与三种主编码并列的支撑模块。

### 两个 offset 的来源

query_offset 是查询编码时带的、vector_offset 是每个向量开头存的那个 f32 —— 两者都要加回去。

### 质心矩阵的形状

256 个质心乘 chunk 维 —— 每个质心是 normalize 后的向量。

### encoded_vectors_u8 的编码数组

u8 数组开头是 f32 offset、后面是 d 个 u8 —— 长度是 ADDITIONAL_CONSTANT_SIZE 加 d。

### alpha 的含义

区间宽度：值域除以 127 —— 把浮点范围压到 0..127。

### multiplier 的含义

分数还原系数 —— norm(alpha) 之类的量。

### ScalarQuantizationMethod 只有 Int8

枚举里只有 Int8 一值，注释 Future methods can be added here —— 为未来留位。

### 字节布局

编码向量开头一个 f32 offset、后面 d 个 u8 —— 长度 ADDITIONAL_CONSTANT_SIZE 加 d。

### 训练样本的 keep 位图

keep 是 bool 数组：为真的向量才参与质心拟合 —— 其余只被编码。

### PQ 码的形状

每个 chunk 一个 u8 —— 码长等于 chunk 数。

### 为什么 u8 不是 i8

映射到 0..127 的非负区间 —— 用 u8 存，不是有符号的 i8。

### 质心表的项数

256 个质心 —— 每个 chunk 的码就是一个 u8 索引。

### vector_division 的价值

切分告诉解码器每个 chunk 的维度 —— 也告诉 GPU shader 用哪个 stride。

### 三个实现类

EncodedVectorsU8（1225 行）、EncodedVectorsPQ（789 行）、EncodedVectorsBin（1347 行）—— 三个文件。

### 为什么每 chunk 1 字节

256 个质心的索引正好是 u8 范围 —— 一个字节。


### 结构小结

三个编码各有元数据与码数组 —— 校准量、码长相幂与训练常数是它们共同的三件套。


### 二值编码的位布局

OneBit 的码按位打包：每 8 维占一个字节 —— 与 u8 每个维度一个字节不同。

### OneAndHalfBits 的含义

介于 1 与 2 bit 之间 —— 用 3 个 2-bit 槽存 2 维的做法。


### 结构补记

turboquant、kmeans、quantile 与 symmetric_vectors 都是同一 crate 里的支撑模块 —— 与三个主编码并列。

## 一次操作里数据怎么变

### 一次标量编码

encode_value(value) = clamp((value - offset) / alpha, 0, 127).round() —— 每个 float 映射到 0..127 的 u8。

### 一次分数还原

MetadataInt8::postprocess_score(score, query_offset, vector_offset) = multiplier * score + query_offset + vector_offset。

### 一次 get_shift 的度量分支

Dot 与 Cosine 返回 actual_dim as f32 * offset * offset，L1 与 L2 返回 0.0 —— L2 从平方差算，公共 offset 相减后抵消。

### 一次 PQ 的 validate

检查质心恰好 256 个、vector_division 连续非空 —— 失败在加载时报错而不是等搜索时崩。

### 一次 PQ 训练样本

docstring：Every vector of data is encoded, but the centroids are fitted only on the vectors whose flag in keep is set —— 训练样本与编码样本可以不同。

### 一次二值编码的分派

EncodedBinVector::encode 按 Encoding 分派到 encode_one_bit_vector（v > 0.0 的符号位）、encode_two_bits_vector 与 encode_one_and_half_bits_vector。

### 一次 train 的常数

KMEANS_SAMPLE_SIZE = 10_000 训练样本数、KMEANS_MAX_ITERATIONS = 100、KMEANS_ACCURACY = 1e-5。

### 一次 LUT 构建

EncodedQueryPQ 对每个 chunk 算查询到 256 个质心的距离 —— 表建好之后每个向量只是查表。

### 一次 invert 的取反

postprocess_score 之后按 invert 决定取正还是取负 —— 距离方向由它统一。

### 一次 encode 的调用

EncodedVectorsPQ::encode 对 data 里每个向量编码，但质心只在 keep 为真的向量上拟合。

### 一次 encode_one_bit_vector

只看 v > 0.0 把符号位存成 1 bit —— 负数记 0。

### 一次 encode_two_bits_vector

结合 VectorStats 把每维分成四档 —— 2 bit 表示。

### 一次 one_and_half_bits

1.5 bit 的编码 —— 介于 1 bit 与 2 bit 之间。

### 一次 get_shift 的注释

L2 加绝对偏移会破坏平移不变性 —— 这就是 L1 与 L2 返回 0 的原因。

### 一次 clamp 的边界

(value - offset) / alpha 落在 0 到 127 之间 —— 超出的截断。

### 一次标量的 offset

每向量自己的 offset 存在码的开头 —— 还原分数时要读它。

### 一次 validate 的报错

质心数不对或切分连续 —— 加载时校验失败直接报错。

### 一次训练与编码的分开

encode 对每个向量编码，质心只在 keep 上拟合 —— 这是 docstring 说的。

### 一次 calibrate

用校准集算量化误差补偿 —— 写进校准参数。

### 一次 encoded query 的表

EncodedQueryPQ 建好 256 项的 LUT —— 打分时按码查表。

### 一次 validate 的检查项

质心个数、vector_division 连续非空 —— 两项。

### 一次 round 之后

四舍五入到最近的量化级 —— clamp 保证不越界。

### 一次 invert

postprocess_score 之后按 invert 取正或取负 —— 排序方向统一。

### 一次 distance_type 的分支

Dot 与 Cosine 走 offset²，L1 与 L2 走 0 —— 两类。

### 一次 postprocess 的输入

score 是量化分数、query_offset 与 vector_offset 两个偏移 —— 一起算出原分数。


### 一次训练常数一览

KMEANS_SAMPLE_SIZE、KMEANS_MAX_ITERATIONS 与 KMEANS_ACCURACY —— 三个训练旋钮。


### 一次 Calibrated

calibration_vectors 用校准集：算完量化误差补偿后写进校准参数 —— 还原分数时再用。

## 边界与常见误解

- 「int8 就是简单截断」：不，有 offset、alpha、multiplier 三个校准量，还有每向量一个 f32 的 offset。
- 「点积量化后直接还原就行」：(x-a)(y-a) = xy - ax - ay + a²，多出 a² —— get_shift 专门处理。
- 「L2 也要加 offset²」：不加，L2 从平方差算，加绝对 offset² 会让分数随平移变化。
- 「PQ 的质心个数可以随便」：必须恰好 256 个 —— 每个存储字节是 LUT 行的索引，热路径不做边界检查。
- 「vector_division 乱切也行」：必须是连续非空的，否则 GPU shader 的 stride 越界。
- 「二值量化只看 v > 0」：注释写 It's expected that the vector value is in range [-1; 1] —— 输入要先归一化。
- 「查询和存储必须同精度」：不必，QueryEncoding 可让查询用 Scalar4bits 或 Scalar8bits —— 存储省空间、查询保精度。
- 「训练与编码是同一批样本」：不是，用 keep 位图挑选，避免待索引数据污染质心。
- 「校准集只是可选项」：calibration_vectors 用校准集决定量化误差补偿 —— 它不是装饰。

- 三个校准量的顺序：先减去 offset 再除以 alpha —— 不是反过来。
- 每向量有自己的 offset：编码向量开头存一个 f32 的 offset —— 还原时要用它。

- Dot 与 Cosine 的 shift：返回 actual_dim as f32 * offset * offset —— 用实际维度算。
- 为什么 L1 与 L2 是 0：平方差里 (x-a)-(y-a) 的公共 a 被减掉了 —— 不需要额外移位。

- 量化分数的可比范围：还原后分数与原分数在尺度上可比，但仍有量化误差 —— 排序可能与原分数有出入。
- 去重与量化的顺序：SymmetricVectors 存相同向量 —— 去重发生在编码之外。
