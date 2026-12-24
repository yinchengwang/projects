---
project: diskann
feature: distance-families-similarity-semantics
title: "距离函数族与相似度语义：相同两向量可给出不同值，数学值不等于图搜索的排序分值"
page_type: feature
schema_version: 2
refs:
  - path: diskann-vector/src/distance/metric.rs
    symbols: [Metric, Cosine, InnerProduct, L2, CosineNormalized, as_str, TryFromMetricError, ParseMetricError]
  - path: diskann-vector/src/distance/implementations.rs
    symbols: [SquaredL2, FullL2, InnerProduct, Cosine, CosineNormalized, PostOp, Specialize, fail_length_check, architecture_hook, PureDistanceFunction]
  - path: diskann-vector/src/value.rs
    symbols: [SimilarityScore, MathematicalValue, into_inner]
  - path: diskann-vector/src/distance/simd.rs
    symbols: [FullCosineAccumulator, ResumableL2, ResumableIP, CosineStateless, L2, IP]
  - path: diskann-vector/src/lib.rs
    symbols: [SimilarityScore, MathematicalValue, PureDistanceFunction]
---
## 先讲个场景

准备一次代价很高的向量评估，可以先拿两个小向量核对工具的输出。取左侧是首两个坐标为一、末坐标为零，右侧是首末坐标为一、中间为零。二者平方欧式差为十，点积为二，双方范数平方均为五，数学余弦为五分之二。经搜索后代分数，点积可换成负二，余弦可换成五分之三。这些差别来自数学定义和排序约定，不能因输入相同就要求直接输出一致。归一化余弦还要求调用者保证输入已归一；图配置的欧式标签抹去开根那一步。要分清单条公式、内部包装与最终评分，下面的例子才不会被误读。平方欧式差为十，点积为二，双方范数平方均为五，数学余弦为五分之二；搜索分数的后两项可取负二和五分之三。这些差异来自数学定义与排序约定，不能因为同一对输入就认定结果应相同。归一化余弦又要求调用者先保证输入已归一；图配置的 l2 则是平方欧式，实际欧式长度需另取根。以下看定义、包装与运算，确认数值究竟表示什么。

## 一句话职责

`Metric` 是图配置可识别的算法标签；`SquaredL2`、`FullL2`、`InnerProduct`、`Cosine`、`CosineNormalized` 给出可由不同后端实现的计算对象，再用 `SimilarityScore` 或 `MathematicalValue` 声明输出语义；搜索调用方负责对具体标签选对分数方向。

## 机制是什么

先确认两个接口报的是数学值还是搜索分值，再看排序方向。使用数值之前，先确定是距离、内积还是偏移后的余弦，并核对目标排序要小的还是大的。**再比大小。** 两个接口分别返回十和约三点一六时，可能一个报平方欧式、一个报开方后长度，输入并不需不同。前者常越小越近，负点积却让相似大的变负以小优先。若排序偏好较大值，正余弦分数会使较近排在后面，而负内积使较大值可能更远；能否比较不由绝对值决定。这里还要核对输入类型与相应实现，再看向量值如何变换。

`Metric` 只有 `Cosine`、`InnerProduct`、`L2`、`CosineNormalized` 四项。文本 `as_str` 分别为 `"cosine"`、`"innerproduct"`、`"l2"`、`"cosinenormalized"`，解析先小写化，没有额外空白裁剪，不合即 `ParseMetricError`；整数代码为 0、1、2、3，越界会返回保留原数字的 `TryFromMetricError`，不能当成另一个默认度量。这里的 `L2` 在图配置中对应平方欧式；`FullL2` 是另列的全欧式计算对象，带有缺的平方根。本文件的枚举没有列出 Hamming、Minkowski。

**从数学运算到搜索值有后处理。** `InnerProduct` 的 `SimilarityScore` 是数学点积的相反数，`MathematicalValue` 与原始 `f32` 是未取反的点积。`Cosine` 的分数是 `1−cos`，数学形式则保留余弦；`CosineNormalized` 先取与原余弦同样适用的假设，跳过归一化算式，只乘后取 `1−内积`，并不再次检查向量已经归一。`SquaredL2` 与 `FullL2` 数学值都为欧式度量，只是后者为平方根后的版本。同一 functor 对 `f32` 的返回同样按数学值或搜索分值运行；名称无法替你确定它负责哪一种变换。

**不同输入类型会走同一标签下不同定义或实现。** `InnerProduct` 和 `Cosine` 在当前 functor 上通过 `use_simd_implementation!` 接到多种具体输入，如 `f32/f32`、`f32/Half`、`i8/i8`；调用方对整数输入须核对允许类型和转换、范数计算，不因函数名相同就自动当浮点。配置枚举的字符串相等也不比实现调用相同；尤其硬编码 `FullL2` 并不是 `Metric::L2` 的替身。需求是磁盘索引、某个图搜索算法、一个简单数学工具还是数据去重，先确定要哪一类反身性和处理规则。


## 数据结构长什么样

`SimilarityScore<T>(T)` 与 `MathematicalValue<T>(T)` 都保存一个 `Copy` 值，能构造和 `into_inner`。包装没有提供非负、三角不等式或排序性质，应结合填入方法理解。转换成普通浮点前，要确认数值来自原始内积还是以最小化排序用的搜索分数，不能仅以类型名猜正负。两个对象分别用于数学对拍与图搜索，帮助辨别不同的读数。

数学值是定义域内计算的读数，后端不同会影响舍入，却不能替代定义。手算取三宽浮点向量。输入相等时，平方欧式应零；输入只有缩放差异时，归一余弦不变而内积变化。`x=[1,2,0]`、`y=[2,0,1]` 的点积为 2，逐坐标差的平方相加为十，双方范数平方也各为 5。余弦为 2/5=0.4，归一化假设下相同。若取 `z=[2,4,0]`，它与 `x` 同向而更长，内积增加而余弦不变。实际元素类型也须一并看；整型路径经过不同的转换和累加，验证浮点路径不足以证明其他实现。

这两类对象以不同名义承载一个值。数学对象只规定运算，返回值仍是元素类型上的数值。有些路径先用更宽的元素算累计量，再转回输出表示；这不同于直接从一个较窄类型归约。比例、零范数与舍入要按具体方法检查。

标量包装之外不携带邻居地址、维数或原始向量。遇到 NaN 时，包装顺序不会自动定义它与普通数的总序；若在归约后出现特殊值，不能把更小简单当最佳。零范数由具体算法的门槛和分支出判断，不能仅凭余弦值与零的关系。累加对象保留运算量，`SimilarityScore` 更接近对外的单值读数。

**一处值算完不代表所有后端都同意到最后一比特。** 三项分别存进对象：`FullCosineAccumulator` 的 `normx`、`normy`、`xy`。累加的分块、整数到浮点的归约和求范数次序不同，会影响最终舍入；余弦还对极小范数有特殊处理。不同宽数、分派或元素类型可能使末位生微小变化，应按误差范围比较，不能要求逐比特相等。原算法用稳定排序或阈值时，这些差异对选择的影响也需在具体候选中核对。


## 怎么实现的

### 1. L2 的“距离”常常没有开根

`SquaredL2` 的 `PostOp` 对数学值原样返回，`FullL2` 才执行 `sqrt`。两者都接到 `simd::L2` 做低层平方和；因此函数名容易缩小读者以为一个更精确、一个略去了算法的精度。平方对有限非负误差保持排序，但对是否等于某种半径、是否满足三角不等式、是否可直接作注释中的实际长度有区别。搜索选择 `L2` 时，不应在其返回上了个 sqrt 后仍把它当与全欧式原生支持相同；归一化输入或距离阈值都可能改变。

### 2. 内积用搜索符号重排比较方向

`InnerProduct` 的数学读数就是点积，`SimilarityScore` 路径对低层 dot product 取相反数。对 `>=` 的点积排序被改到 `<=` 上，和平方 L2 作为类似量使用的图搜索习惯相配。负号只是符号选择，并未把值变为非负距离、自动排序候选，也不够处理实数上的溢出；`−0`、NaN、无穷和一般有限数值的排序须依调用方定义。CPU 的快速乘加实现可能减少中间的舍入，必须与明确的误差目标对照。

### 3. Cosine 和 CosineNormalized 不能互相冒充

`Cosine` 接 `simd::CosineStateless` 计算用量并施归一化；`CosineNormalized` 接 `simd::IP`，明确假设向量已归一，省去额外两范数与除法后直接做变换。把一般向量送给后者会在数值上得到其点积的 `1−x`，不是自动算回真正的余弦；先做归一化是调用方对数据的条件。即使归一化，浮点表示与精确 1 范数也可能不同，若需偏差界限应实测或显式检查，不当 IEEE 数学完全精确。

### 4. 输入类型与重算策略有实际分支

许多数学距离采用跨架构目标加低层 `SIMDSchema`，在 `i8/i8` 时用不同宽度，再决定累加器类型。比如当前 `CosineStateless` 的 `i8x32/V4` 配置先转 `i16`，再用若干 `dot_simd` 展开累积，最后归约。这不是可以对任意 `f32` 位模式直接转整数、一次点积就赋以 `u32` 的整数近似替代；转换注册、输入范围和类型签名要一并满足。函数对象对某些组合实现的是相似度分数，另一些组合仅见数学值，需查实际 impl 表。

### 5. 固定长度提示不是任意长度适配器

`Specialize<N,F>` 约束 `F` 对 `UnalignedSlice` 的两参数目标接口，并在实际调用同时要求左右长度恰为 N；长度不合 `fail_length_check` 会 panic。它是供已知固定维度把编译期常量暴露给生成的实现层，不是会截断或补齐到 N 的通用函数。一般运行时长度直接用 functor；允许宽度不同的两参数时须注意各自 `SIMDSchema` 的匹配。对应的纯函数入口有切片/定长数组静态分发，也不会把缺元素的短切片自动填零。

### 6. 可续值的对拍不完全等同调用一次

`ResumableL2` 和 `ResumableIP` 提供 `ResumableSIMDSchema`，可先保存部分累加器，后 `combine_with` 或按实现补齐，以支持不一次打完的数据处理。它需要输入的向量布局、后端和未完成部分有相容语义；不是可直接把彼此的累加器当作同一个数值相加。仅 `Value` 一样不能证明组合值完全一样，`FullCosineAccumulator` 等内部的累计量还需按所用算法的约定收尾。实际调用前仍要看切片的长度、元素类型与性能假设。

### 7. 余弦零范数和搜索顺序不能凭名称保证

余弦实现中 `normx` 或 `normy` 低于 `f32::MIN_POSITIVE` 的路径返回零相似度，并先把某些中间量求出来，避免分母的抵消影响决定。这与用零向量联想“没有任何重合对象”存在业务选择差异；真实向量若范数极小而不是精确零，也按同一实现规则。单独取乘带来的类似和读取纯 f32 不同，如数学值要走单独但不 clamp 的分支。最终删选、阈值过滤和返回条数可能让一个更差的排序扩展图，图邻居排序与两点距离大小不能简单等同。

## 一次操作里数据怎么变

求平方欧式前，先在每个位置把两个分量相减并平方，结果项同原分量对应。设 `x=[1,2,0]`、`y=[2,0,1]`，三个位置差是 −1、2、−1，平方和为 10。`SquaredL2` 的数学读数就停在十，`FullL2` 再求平方根得到约 3.1623，两者名称接近却影响了尺度。数学点积是 2，经 `InnerProduct` 取搜索分数变为 −2；与平方欧式放在一个排行榜，必须核对标签和方向。换用别的度量索引时，不能只靠同值的输入沿用原有意义。

检查时，可用易手算向量对核对平方与开根、点积与取负，再以非零缩放观察余弦不变而内积改变；极小范数则检验算法规定的分支。每步保留实际标签、元素类型和分数方向。不能因几个点通过就保证全部实现正确，参考公式的对拍也应按容差检查。

余弦路径比只看内积多收集双方范数。两向量的范数平方均为五，分子是二。分母要由两个平方根合并，然后相除、并按实现夹住；不是直接把两平方相加。用 `Cosine` 取数学值可为 0.4，搜索分数为 0.6；`CosineNormalized` 只需内积，不会纠正未归一数据。若所需范数低于适用门槛，会进入余弦零分支，而非普通比值。该门限决定是否用除法，常规输入才能使比值有意义。这两种量对同一相似关系的读数不同。另一应用不能不经翻译就使用。对整数输入先检查各自转换和累加宽度，不以相同数学定义要求不同后端数值一致。点积与两个范数也必须匹配同一元素类型和架构，不能把一个后端的分子配到另一个后端的分支。要得到常规余弦，先准备满足前提的输入，核对正确运算路径，才能解释这些数。

## 关键取舍

平方欧式不需要开平方，与最小化排序相配，却不能直接作为实际欧氏长度。余弦需要更多范数累积并处理特殊范数，却适合按方向比较；对输入预先归一的场景可另走以点积实现的路径，但必须真实满足其前提。内积在报告制与近邻制中也可用不同符号，连输出约定一样都不能推出不同度量等价。反映数学值的包装方便与手算结果对拍，搜索分数便于图算法统一比较。底层各输入、宽度、累加次序使其末位可能不同，需要保留误差范围和对照测试，而不能以越小一定越快或一次通过当作性能结论。



## 边界与常见误解

- **不是 `Metric::L2` 叫了 L2 就开平方。** `SquaredL2` 与索引的 `L2` 是平方欧式；真实欧式长度由 `FullL2` 的 sqrt 得到。余弦距离、平方欧式、实际欧式单位不同，阈值或复杂度不能简单互换。
- **不是内积取负、余弦转 `1−x` 改变了几何定义。** 它们只是分数语义的变换以使最小化对较相似。数学值要与报告语义一致，且配置 `Metric` 映射到具体工具需查日志和实现表；同一名不总有相同正负。
- **不是 CosineNormalized 会替你归一化。** 它采用的优化假定输入已归一；未归一的值仅是内积途径。余弦范数近零另有门槛，归一后也仍需合理浮点误差要求。
- **不是 i8、f16 等输入会把“距离函数族”变成无条件的同一数学值。** 每个 functor 是实际 impl 实现的组合；输入范围和算子可能经过转换，范数和舍入随宽度、顺序与架构。参考公式能核对合理误差，不能要求所有路径位级复制。
- **不是固定长度与通用维度调用等价。** `Specialize<N,F>` 只提供定长调度，不合则触发 panic；运行时分派也可按数据宽度选择不同算法。缓存、多个累加值及是否开平方都可能显著影响性能，本页只举算例，没有编造某度量必然更快。

## 源码落点

| 位置 | 符号 | 观察点 |
|---|---|---|
| `diskann-vector/src/distance/metric.rs` | `Metric`、`TryFrom<i32>`、`FromStr` | 索引支持的名称与整数代码 |
| `diskann-vector/src/value.rs` | `SimilarityScore`、`MathematicalValue` | 数学值、搜索分值两种包装 |
| `diskann-vector/src/distance/implementations.rs` | `SquaredL2`、`FullL2`、`InnerProduct`、`Cosine`、`CosineNormalized` | 各自开根、取负或 `1−x` 的后处理 |
| `diskann-vector/src/distance/simd.rs` | `FullCosineAccumulator`、`ResumableL2`、`ResumableIP` | 三个内积量、范数检查、可组合部分累加器 |
| `diskann-vector/src/distance/implementations.rs` | `Specialize`、`fail_length_check` | 定长调用约束、守恒的运行时长度检查 |

## 参考

- [DiskANN 源码](https://github.com/microsoft/DiskANN)：`diskann-vector` 的数学实现、距离和相似度分值及各项测试。
- [Rust 浮点类型](https://doc.rust-lang.org/std/primitive.f32.html)：有限与特殊浮点值的语言含义，不构成 DiskANN 对每条索引路径的全部数值保证。

## 与主核 / AI 的关系

主核选择图索引的度量时，要分清检索排名、距离阈值、数据去重或模型计算各自的数值意义。同样两向量算出的分数若方向反了，召回可能骤降而程序并没有报警。AI 实际上经常使用归一化嵌入，因此余弦归一化路径可能符合前处理，但需要模型或后处理提供这项条件；原始内积对一个向量的缩放敏感，不适合无提示称为同一余弦值。对小规模工具可以核对数学值、图分数和代表范围是否一致，对大规模服务保留测试向量、容差和配置方向，才能诊断问题是在算法标签、输入还是最终排序约定中产生的。

<figure class="wiki-viz" data-viz="diskann-f81-metric-scale" data-kind="space-scale" data-title="同一组三宽向量的几种读数：从数学值到较小即更相似的分数，不是同一列"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f81-metric-scale.html" title="同一组三宽向量的几种读数：从数学值到较小即更相似的分数，不是同一列" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f81-metric-branches" data-kind="flow-chart" data-title="读数先穿越几道翻译：配置标签、计算函数、输入类型和最后要数学值还是搜索分数"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f81-metric-branches.html" title="读数先穿越几道翻译：配置标签、计算函数、输入类型和最后要数学值还是搜索分数" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f81-cosines-accum" data-kind="struct-layout" data-title="余弦要保留双方范数和一个内积，不能只算点积；再归约、处理零范数和算出最终值"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f81-cosines-accum.html" title="余弦要保留双方范数和一个内积，不能只算点积；再归约、处理零范数和算出最终值" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>
