---
project: diskann
feature: sq-scale-shift
title: 标量量化 SQ 的缩放与平移：逐维平移把数据搬进无符号整数区间
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/scalar/train.rs
    symbols: [ScalarQuantizationParameters, train, standard_deviations, DEFAULT_STDEV]
  - path: diskann-quantization/src/scalar/quantizer.rs
    symbols: [ScalarQuantizer, new, scale, shift, shift_square_norm, mean_norm, rescale, compress, InputContainsNaN, MeanNormMissing]
  - path: diskann-quantization/src/scalar/mod.rs
    symbols: [bit_scale, inverse_bit_scale]
  - path: diskann-quantization/src/utils.rs
    symbols: [compute_means_and_average_norm, compute_variances]
  - path: diskann-quantization/src/bits/slice.rs
    symbols: [Unsigned, domain_const, Representation]
---

# 标量量化 SQ 的缩放与平移：逐维平移把数据搬进无符号整数区间

## 先讲个场景

你手上有一批 128 维的浮点向量，每个分量大致落在 -3 到 +3 之间，但各维的均值并不相同：第 0 维中心在 +50，第 1 维中心在 -20，其余维在 0 附近。你想把每条向量从 128 × 4 = 512 字节压到 128 字节（8 位标量量化），于是很自然地想到"把浮点乘个系数再取整"。问题马上出现：无符号 8 位整数只能表示 0 到 255，而你的数据里有负数；如果直接截断，负值会被 clamp 成 0，一半信息当场丢失。于是你想到加一个平移量把整体搬成正数——但如果只用**一个全局标量**平移，为了同时容纳第 0 维的 +50 和第 1 维的 -20，这 70 的跨度会把其余维挤进很窄的码区间，量化步长被迫放大，本来±3 的小抖动全被抹平。你盯着这两个数想了半天：到底是先乘后减，还是先减后乘？减掉的基准是每维各算一个，还是全向量共用一个？这两个问题的答案，决定了后面编码、解码和求距的所有细节。再往深一层想，你还会担心第三件事：把这些数据压成 8 位码之后，查询时到底要不要先把码解压回浮点才能算距离？如果每条候选都得解压一遍，量化省下的内存会被解压开销吃掉大半。DiskANN 的后半段答案（补偿距离）恰恰建立在前面这套缩放平移的代数结构上——正因为变换是"每维一个加法平移 + 全局一个乘法缩放"，内积和平方距离才能在整数域里直接算出来，再乘一个标量修正。所以这里的每一个设计选择都不是孤立的，它们共同决定了整条检索链路能否全程待在压缩态。

DiskANN 的标量量化给出的答案是：**缩放系数用全局的，平移量却是逐维的向量**。训练时先算出数据集的逐维均值与逐维方差，取所有维里最大的标准差 `s`，再据此定出全局动态范围 `dyn = 2 × 标准差倍数 × s`；但平移量是 `shift[i] = mean[i] - p`，也就是说每一维都先被搬到自己的均值附近，再统一减掉一个公共的 `p`，把区间端点对齐到无符号整数的起点。这样第 0 维围着 +50 抖动、第 1 维围着 -20 抖动，两者减完平移后都落进同一个 `[0, dyn]` 的公共窗口，再用同一个步长切成 256 级——**逐维平移压住动态范围，全局缩放保证步长统一**。这一个设计决定了后面所有事：编码、解码、补偿距离、内积校正全都要围着这两个量转。这一页就把 `ScalarQuantizationParameters::train` 怎么算出 `scale` 与 `shift`、`ScalarQuantizer::compress` 怎么逐维把浮点变成整数码、以及还原误差为什么集中在少数大幅值维上讲清楚。

至于具体成本，训练一遍数据只做两次线性扫描、内存按维度增长，而且源码明确标注单线程，所以即使上亿条向量，训练本身也不是建图流程里的瓶颈。真正决定好坏的是 `standard_deviations` 这一个旋钮：它同时控制离群值覆盖率与典型精度。默认值 2.0 是个折中——覆盖约两个标准差，把绝大多数正常值留在区间内，同时让步长不至于太粗。如果你拿到的是已经归一化的嵌入向量，可以把倍数调到 1.5 换更细的编码；如果数据有长尾，就调到 2.5 或 3.0 减少被 clamp 的离群值。理解这个旋钮与 `scale`/`shift` 的关系，才算真正掌握了标量量化，而不是只记住了公式。

<figure class="wiki-viz" data-viz="diskann-sq-quantizer-fields" data-kind="struct-layout" data-title="量化器里缩放系数、平移数组与均值范数字段的排布"></figure>

## 一句话职责

`ScalarQuantizationParameters::train` 从训练数据算出逐维均值与方差，取最大标准差 `s` 得到全局动态范围 `dyn = 2 × standard_deviations × s` 与逐维平移 `shift[i] = mean[i] - standard_deviations × s`，把它们连同 `shift_square_norm` 与 `mean_norm` 装进 `ScalarQuantizer`；编码时 `compress` 逐维按 `code = round((x - shift[i]) × (2^nbits - 1) / scale)` 取整并 clamp 到 `[0, 2^nbits - 1]`，字段 `scale` 存的是整个动态范围而非单步步长。

## 机制是什么

### 为什么平移必须是逐维向量而不是标量

标量量化的目标是把每个浮点分量映射成一个 `NBITS` 位无符号整数。无符号整数的表示区间是 `[0, 2^n - 1]`，永远是正的，所以任何负值都必须先被搬过去。搬的方式是 `x'` = `x` 减去某个基准，再乘上步长取近似整数。

如果基准是一个全局标量，它必须覆盖所有维里的最小值与最大值之差。数据的逐维均值差异越大，这个跨度越大，而可用码级数固定是 `2^n`，于是步长 `dyn / (2^n - 1)` 被撑大，每维的有效精度下降。反过来，如果每维先减掉自己的均值，剩余抖动幅度在各维之间往往接近（这正是方差统计要捕捉的东西），此时用一个全局动态范围就够，步长可以压得很小。源码注释把意图说得直白：`For datasets that have components with non-zero mean, this can greatly improve the quality of quantization by decreasing the observed dynamic range across all vector component, but this shift must be applied regardless of whether or not the mean is calculated`。

所以 `shift` 是一个 `Vec<f32>`，长度等于维度，而不是一个 `f32`。`ScalarQuantizer::dim()` 直接返回 `self.shift.len()`——**平移数组的长度就是量化器的维度**，这是整份实现里最朴素也最关键的等式。

### 动态范围为什么取"最大标准差"而不是逐维标准差

理论上每维可以按自己的标准差定独立步长，精度更高。DiskANN 没有这么做：`train` 算出 `variances`（逐维方差）后，用 `variances.iter().fold(0.0, |max, &x| max.max(x)).sqrt()` 取**最大的**方差再开方得到 `s`，然后 `p = s × standard_deviations`，`scale = 2 × p` 对所有维共用。原因是距离计算：`CompensatedSquaredL2` 与 `CompensatedIP` 都用一个全局 `scale_squared = scale × scale` 把整数域距离还原回原尺度（f14 会展开）。如果每维步长不同，整数域的内积和平方距离就无法用一个标量还原，补偿公式会退化成一堆逐维加权和。所以这里选择**全局统一步长、逐维只做平移**，把"精度"让一点给"距离计算能保持简单"。这是一个非常明确的工程取舍：量化质量不是唯一目标，量化域里能直接算距离同样重要。

### `standard_deviations` 是可配的"覆盖几个标准差"

`ScalarQuantizationParameters` 只有一个字段 `standard_deviations: Positive<f64>`。`Positive<f64>` 是 crate 里的正数包装类型，构造时必须为正，所以"覆盖几个标准差"这个倍数不能是 0 或负数。文档说 `A good starting value is generally 2.0`，默认值 `DEFAULT_STDEV` 也是 2.0——用 `Positive::new_unchecked(2.0)` 在常量上下文里构造，注释标明 `SAFETY: 2.0 is greater than 0.0`。

倍数越大，`p` 越大、动态范围越宽、被 clamp 的离群值越少，但步长也越大、典型值的量化误差越粗。反之倍数小则精度高、但更多极端值被夹到端点。这个单旋钮把"覆盖率 vs 精度"的取舍压缩成一个数。`train` 的复杂度文档写得很清楚：对行数与列数都是线性的，分配量与维度同阶，且 `This function is single threaded`——训练不并行，因为只扫一遍数据、开销相对建图很小。

### 均值范数 `mean_norm` 是给查询侧用的

`compute_means_and_average_norm` 除了逐维均值，还顺手算了每行范数（各分量平方和开方）的平均值 `mean_norm`。它被存进 `ScalarQuantizer::mean_norm: Option<f32>`，与编码本身无关，而是给内积/余弦场景里的**查询向量重缩放**用的：`rescale(&self, x: &mut [f32])` 用 `rescale(x, mean_norm)` 把查询向量的范数拉伸到训练集的平均值，训练时没算（或是手工构造的量化器没给）就返回 `MeanNormMissing`。源码注释写明适用条件：`This is only applicable when InnerProduct and Cosine are used, but serves to move the query into the dynamic range of the quantization`。因为量化区间是按训练集范数分布定的，一个范数差几个数量级的查询向量落进去会被大面积 clamp，重缩放能缓解这一点。

### 它不解决什么

- **不决定位数。** `train` 只产出 `scale`、`shift`、`shift_square_norm`、`mean_norm`，不含 `NBITS`。位数由 `compress::<NBITS>` 的泛型参数在编码时指定，所以同一个量化器可以按 4 位、8 位甚至混合位宽编码——源码注释：`This function allows the ScalarQuantizer to compress to bit-widths other than the one assigned to the quantizer`。
- **不保存量化后的码。** `ScalarQuantizer` 只持参数，不持数据；压缩结果写进调用方给的 `MutBitSlice` 或 `MutCompensatedVectorRef`。
- **不处理 NaN 以外的异常值。** NaN 会让 `compress` 返回 `InputContainsNaN`；超出动态范围的有限值不报错，直接 clamp 到端点。无穷值会被 clamp，但源码没有单独检查。
- **不做线程并行。** `train` 单线程，注释里专门列了 `Parallelism` 一节说明。

### 上下游是谁

- **上游**：训练数据以 `diskann_utils::views::rowmajor::Ref<T>` 传入，`T: Copy + Into<f64> + Into<f32>`，所以 f32/f64/整型都能训练。调用方常见写法是 `ScalarQuantizationParameters::new(Positive::new(2.0).unwrap())` 或直接用 `default()`。
- **下游**：`ScalarQuantizer` 通过 `AsFunctor` 产出 `CompensatedSquaredL2` / `CompensatedIP` / `CompensatedCosineNormalized`（f14 的主题），通过 `CompressInto` 把向量压成码。
- **邻居**：`bit_scale::<NBITS>() = 2^n - 1` 与 `inverse_bit_scale::<NBITS>() = 1 / (2^n - 1)` 定义在 `scalar/mod.rs`，是编码与距离还原共用的常量函数；`Unsigned::domain_const::<NBITS>()` 给出整数域 `[0, 2^n - 1]`。

<figure class="wiki-viz" data-viz="diskann-sq-encode-step" data-kind="step-machine" data-title="一个向量从原始浮点到整数码的逐维推进"></figure>

## 数据结构长什么样

### ScalarQuantizationParameters：一个正数字段

```rust
pub struct ScalarQuantizationParameters {
    standard_deviations: Positive<f64>,
}
```

`new(standard_deviations: Positive<f64>)` 是唯一构造入口，`standard_deviations()` getter 把它取回。`Default` 实现返回 `DEFAULT_STDEV = 2.0`。整个训练的全部可调项就这一个数，没有分位点列表、没有码本、没有迭代轮数——这是标量量化相对 PQ 轻量得多的根本原因。

### ScalarQuantizer：四个字段各司其职

```rust
pub struct ScalarQuantizer {
    scale: f32,               // 整个动态范围 dyn = 2 × S × s
    shift: Vec<f32>,          // 逐维平移量，长度 = 维度
    shift_square_norm: f32,   // <shift, shift>，构造时算好
    mean_norm: Option<f32>,   // 训练集平均范数，可选
}
```

| 字段 | 类型 | 训练时怎么来 | 谁读它 |
|---|---|---|---|
| `scale` | `f32` | `2 × standard_deviations × max_std` | `compress` 算步长、`AsFunctor` 算 `scale_squared` |
| `shift` | `Vec<f32>` | `mean[i] - p`，`p = standard_deviations × max_std` | `compress` 逐维减、`dim()` 取长度 |
| `shift_square_norm` | `f32` | `InnerProduct::evaluate(shift, shift)` | `CompensatedIP::new` 的常量项 |
| `mean_norm` | `Option<f32>` | 每行范数平均值 | `rescale` 给查询重缩放 |

注意 `scale` 的语义容易被名字误导：它**不是**编码公式里的单步长度 `a`，而是整个动态范围 `dyn`。真正的步长是 `a = dyn / (2^n - 1) = scale × inverse_bit_scale::<NBITS>()`。`mod.rs` 的模块文档把公式写成 `X' = round((X - B) / a)`，其中 `B` 是 shift 向量、`a` 是 scaling 参数，并给出 `a = (2 × S × stdmax) / (2^n - 1)` 与 `B = M - S × stdmax`。代码里 `scale` 存的是分子 `2 × S × stdmax`，除以 `2^n - 1` 的动作发生在 `compress` 里。读代码时把这两个量分开，后面所有公式就顺了。

### `shift_square_norm` 为什么在构造时就算

`ScalarQuantizer::new(scale, shift, mean_norm)` 做的第一件事是 `diskann_vector::distance::InnerProduct::evaluate(&*shift, &*shift)`，把结果转成 `MathematicalValue<f32>` 再 `into_inner()` 存进 `shift_square_norm`。这个值正是补偿内积公式里的常量项 `<B, B>`（f14 展开）。它是 `shift` 的确定函数，提前算好可以避免每次求距都做一次 `O(d)` 的自内积——图搜索里距离计算是热点，这个预计算很值。`compare` 方法逐字段比对两个量化器时也检查它，确保两个量化器真的来自同一份参数。

### `bit_scale` 与 `Unsigned::domain_const`

`bit_scale::<NBITS>() = (2_usize.pow(NBITS as u32) - 1) as f32`，`inverse_bit_scale::<NBITS>() = 1.0 / bit_scale::<NBITS>()`。`Unsigned::domain_const::<NBITS>()` 返回 `0..=2i64.pow(NBITS as u32) - 1`——这就是编码区间。两者必须一致：编码用 `domain_const` 定 clamp 边界，步长用 `bit_scale` 定分母，距离还原再乘一次 `inverse_bit_scale`。任何一处不一致都会让还原距离尺度错掉。`Representation` trait 还定义了 `encode`/`decode`/`check`/`domain` 等方法，但标量量化的 `compress` 直接算码值再用 `set_unchecked` 写入，跳过了通用 `encode` 的逐值检查——因为 clamp 已经保证码值落在域内，注释用 `SAFETY` 说明了这一点。

### `compute_means_and_average_norm` 与 `compute_variances`

`utils.rs` 的两个函数都是一遍流式扫描。`compute_means_and_average_norm` 同时累加每维之和与每行范数平方和开方，最后 `means[i] /= nrows`、`mean_norm = norm_sum / nrows`。`compute_variances` 用已经算好的均值，累加每维的 `(r - mean[i])²`，最后除以 `nrows`——是**总体方差**（除以 n 而非 n-1）。训练代码里对最大方差开方得到 `max_std`，所以倍数 S 的语义是"最大标准差覆盖 S 倍"，而不是"方差的 S 倍"。

### 误差类型：`InputContainsNaN` 与 `MeanNormMissing`

两个零大小错误类型，都由 `thiserror::Error` 派生。`InputContainsNaN` 从 `compress` 返回，只要任一输入分量是 NaN 就置 `nan_check = true`，但注意它是在逐维循环里累积、循环结束后才返回——所有维都会先被处理一遍。`MeanNormMissing` 从 `rescale` 返回，表示量化器没有 `mean_norm`。这三个类型都不带数据，上层只能按类型区分，不能拿到出错的维号——这是它"轻量"的另一个侧面。

<figure class="wiki-viz" data-viz="diskann-sq-error-statediff" data-kind="state-diff" data-title="编码前后的同一条向量与还原误差对比"></figure>

## 怎么实现的

### 第一步：`new` 只校验正数，训练参数收进结构体

`ScalarQuantizationParameters::new(standard_deviations: Positive<f64>)` 只是把参数存进字段；正数约束由 `Positive<T>` 类型本身保证，所以 `new` 里没有任何 `if`。默认值 `DEFAULT_STDEV` 是 `unsafe { Positive::new_unchecked(2.0) }`，用 `new_unchecked` 是因为常量函数里不能调用可能 panic 的构造函数，紧跟着的 `SAFETY` 注释说明 2.0 确实大于 0。这意味着调用方想改倍数，必须自己构造 `Positive`（`Positive::new(x).unwrap()`），多一层手续换掉"负数倍数"这一类非法配置——和 PiPNN 用 `NonZeroUsize` 把合法性塞进类型里是同一种思路（见 f12）。

### 第二步：`train` 先算均值、平均范数与方差

`train<T>(&self, data: rowmajor::Ref<T>) -> ScalarQuantizer` 的前两行是 `let (means, mean_norm) = compute_means_and_average_norm(data);` 与 `let variances = compute_variances(data, &means);`。`compute_means_and_average_norm` 一次遍历同时累加逐维和与逐行范数（用 f64 累加，避免逐行 f32 求和的误差积累），最后除以行数得到 `Vec<f64>` 均值与一个 f64 平均范数。`compute_variances` 再遍历一次，用均值算逐维平方偏差并除以行数。两次遍历、O(rows × dims) 时间、O(dims) 额外空间，与文档里的 `Complexity` / `Allocates` 两节完全对应。

### 第三步：取最大标准差，算出全局 `p`

`let max_std = variances.iter().fold(0.0f64, |max, &x| max.max(x)).sqrt();` 先取最大方差再开方，等价于取最大标准差 `s`。`let p = max_std * self.standard_deviations.into_inner();` 把倍数乘上去得到 `p = S × s`。这个 `p` 就是"围绕均值向两边各留 P 的动态范围"中的半宽：某维的表示区间是 `[mean[i] - p, mean[i] + p]`。因为 `p` 对所有维相同，各维的抖动幅度相近时精度就相近；某维方差远大于其他维时，那维主导 `p`，其余维被"过覆盖"——这正是误差集中在少数大幅值维的反面：多数维因为 p 偏大而步进偏粗，只有最大方差那维刚好用满范围。

### 第四步：`scale = 2 × p` 是动态范围，不是步长

`let scale = 2.0 * p;` 把半宽翻倍成全宽。这个 `scale` 直接存进 `ScalarQuantizer::scale`。理解这一点是理解整份代码的分水岭：如果把它当成步长，就会困惑为什么 `compress` 里还要乘 `inverse_bit_scale`。实际上真正的步长是 `a = scale / (2^n - 1)`，而 `scale` 存的是 `dyn = 2 × S × s`。`mod.rs` 文档里的 `a = (2 × S × stdmax) / (2^n - 1)` 两段式写法与此完全一致：分子是 `scale`，分母由 `bit_scale` 提供。把 `scale` 命名成 `dyn` 会清楚得多，但字段名已经固定，读代码时心里做这个替换即可。

### 第五步：`shift[i] = mean[i] - p`，逐维均值减去公共半宽

`let shift = means.into_iter().map(|i| (i - p) as f32).collect();` 把每个均值减去 `p`，得到长度为维度的 `Vec<f32>`。这一步同时完成两件事：减去均值让各维围绕 0，再减去 `p` 把区间左端从 `-p` 搬到 0，正好对齐无符号整数的起点。`mod.rs` 文档把 `B = M - S × stdmax` 写成公式，这里 `M` 是逐维均值向量、`S × stdmax` 就是 `p`。至此每条原始向量 `x` 的表示区间 `[mean - p, mean + p]` 被映射成 `[0, 2p] = [0, scale]`，再按步长切成 `2^n` 级。

### 第六步：把四个量装进 `ScalarQuantizer`

`ScalarQuantizer::new(scale as f32, shift, Some(mean_norm as f32))` 收尾。这里有个类型收窄：训练全程用 f64 累加，最后转成 f32 存字段——量化目标本来就是低精度，f32 足够。构造时顺手算出 `shift_square_norm`。值得注意的是 `mean_norm` 被包成 `Some(...)`，所以训练出来的量化器永远带平均范数；只有手工用 `new` 构造（比如测试里）才可能传 `None`，此时 `rescale` 会报 `MeanNormMissing`。`train` 返回的量化器不含训练数据本身，也不含位数，是一份纯粹的"参数包"。

### 第七步：`compress` 逐维计算码值

`fn compress<const NBITS: usize, T, F, Perm>(&self, from: &[T], into: MutBitSlice<'_, NBITS, Unsigned, Perm>, callback: F)` 是编码内核。它先取 `let len = self.shift.len()`，assert `from.len() == len` 且 `into.len() == len`——维度不匹配直接 panic，这是调用契约。然后 `let domain = Unsigned::domain_const::<NBITS>()`，`min = 0`、`max = 2^n - 1`，`let inverse_scale = bit_scale::<NBITS>() / (self.scale)`。关键一行在逐维循环里：

```rust
let code: f32 = ((f - s) * inverse_scale).clamp(min, max).round();
callback(code, i);
unsafe { into.set_unchecked(i, code as u8) };
```

把维度 i 的输入 `f` 减去平移 `s = shift[i]`，乘步长倒数（即乘 `bit_scale / dyn`），clamp 到无符号域，四舍五入成整数，写进位切片。**先乘、再 clamp、最后 round** 的顺序很重要：先 clamp 保证 round 后仍在整数域内；如果先 round 再 clamp，极端值可能溢出域边界。

### 第八步：NaN 检查与 `InputContainsNaN`

逐维循环里 `nan_check |= f.is_nan();`，收尾 `if nan_check { Err(InputContainsNaN) } else { Ok(()) }`。NaN 会被 `(f - s) * inverse_scale` 传播成 NaN，`clamp(NaN, min, max)` 在 Rust 里仍返回 NaN，`round()` 也是 NaN，`code as u8` 对 NaN 会饱和成 0——所以 NaN 输入实际写出的是 0 码，但函数用错误类型把它报告出来，调用方可以选择丢弃这条向量。注意 code 是 f32，`as u8` 的转换建立在 clamp 已保证 `code ∈ [0, 2^n - 1] ≤ 255` 的前提上，注释用 `SAFETY` 说明。8 位以上（如 16 位）的位宽不能用 u8 单槽表示，这里的 `set_unchecked` 收 `u8` 说明实现面向 `NBITS ≤ 8` 的场景。

### 第九步：两种 `CompressInto` 实现，区别只在补偿回调

`ScalarQuantizer` 对 `MutBitSlice` 与 `MutCompensatedVectorRef` 各实现一次 `CompressInto`。前者传空回调 `|_, _| {}`，文档明说 `This method does not compute compensation coefficients required for fast inner product computations. If only L2 distances is desired, this method can be slightly faster`。后者在回调里做 `dot = code.mul_add(self.shift[index], dot)`，循环结束后 `into.set_meta(Compensation(self.scale * inverse_bit_scale::<NBITS>() * dot))`——把 `<X', B>` 乘上步长 `a` 存进元数据，供内积补偿使用（f14 展开）。两条路径共用同一个 `compress` 内核，只是回调不同，这是模板方法模式在 Rust 泛型上的一次干净应用。

### 第十步：`rescale` 把查询搬进量化区间

`pub fn rescale(&self, x: &mut [f32]) -> Result<(), MeanNormMissing>` 匹配 `self.mean_norm`：`Some(mean_norm)` 调自由函数 `rescale(x, mean_norm)`，`None` 返回 `MeanNormMissing`。自由函数 `rescale` 先算 `norm = sqrt(InnerProduct::evaluate(x, x))`，范数为 0 就直接返回（避免除零），否则 `scale = to_norm / norm`，逐分量乘上去。源码注释说明用途：`When processing queries, it may be beneficial to modify the query norm to match the dataset norm`，只对 `InnerProduct` 和 `Cosine` 有意义。这一步是"查询与训练分布对齐"的显式入口，调用方自己决定要不要调——库不强制。

### 第十一步：`reverse` 分解：解码就是缩放加法

`compress` 没有对应的 `decompress` 方法，但逆变换可以从公式直接写出：`original ≈ shift[i] + code[i] × (scale / bit_scale::<NBITS>())`，即 `x ≈ a × code + shift[i]`。这条式子解释了三件事：其一，为什么 `shift` 必须是逐维向量——还原时每维都要加回自己的基准；其二，为什么 `scale` 存的是全宽——乘 `inverse_bit_scale` 才是步长；其三，为什么补偿公式里 `X = a × X' + B` 用 `B = shift`（见 `vectors.rs` 的文档注释）——`B` 就是这里的逐维平移。注意这个还原是有损的：round 带来的误差最大半个步长，clamp 带来的误差可能更大。

### 第十二步：`compare` 保证两个量化器同参

`ScalarQuantizer::compare(&self, other)` 逐字段比对：先比 `scale`，再比 `shift` 长度与每个元素（不一致返回 `SQComparisonError::ShiftElement { index, a, b }`），再比 `shift_square_norm`，最后比 `mean_norm` 的 `Some`/`None` 与值。为什么要这么细？因为距离函子的有效性前提是"两个向量和函子属于同一个量化器"（`vectors.rs` 的 `Validity` 段逐字写明）。把量化器相等性做成显式方法，上层可以在合并索引、加载持久化参数时先校验，而不是等到距离算错再排查。这个设计把 f14 的"压缩态直接求距"的前提条件落地成了一个可调用的检查。

### 第十二步：`compare` 保证两个量化器同参

`ScalarQuantizer::compare(&self, other)` 逐字段比对：先比 `scale`，再比 `shift` 长度与每个元素（不一致返回 `SQComparisonError::ShiftElement { index, a, b }`），再比 `shift_square_norm`，最后比 `mean_norm` 的 `Some`/`None` 与值。为什么要这么细？因为距离函子的有效性前提是"两个向量和函子属于同一个量化器"（`vectors.rs` 的 `Validity` 段逐字写明）。把量化器相等性做成显式方法，上层可以在合并索引、加载持久化参数时先校验，而不是等到距离算错再排查。这个设计把 f14 的"压缩态直接求距"的前提条件落地成了一个可调用的检查。

## 一次操作里数据怎么变

拿一条具体的向量走一遍编码：维度 4，`S = 2.0`，训练集算出的逐维均值是 `[50.0, -20.0, 0.0, 0.0]`，逐维方差是 `[4.0, 1.0, 0.25, 0.25]`，待编码向量是 `x = [52.0, -19.0, 0.6, -0.6]`，用 8 位（NBITS=8，`2^8 - 1 = 255`）。

| 步 | 量 | 值 | 来源 |
|---|---|---|---|
| 1 | 逐维方差 | `[4.0, 1.0, 0.25, 0.25]` | `compute_variances` |
| 2 | `max_std = s` | `2.0`（4.0 开方） | `variances.iter().fold(max).sqrt()` |
| 3 | `p = S × s` | `4.0` | `max_std × 2.0` |
| 4 | `scale = 2p` | `8.0` | 全动态范围 |
| 5 | `shift = mean - p` | `[46.0, -24.0, -4.0, -4.0]` | 逐维均值减公共 p |
| 6 | 步长 `a = scale / 255` | `≈0.03137` | `bit_scale` |
| 7 | 各维码值 | `[191, 159, 148, 108]` | `round((x - shift) × 255 / 8)` |
| 8 | 还原 `a × code + shift` | `≈[51.99, -19.01, 0.645, -0.613]` | 逆公式 |

### 每一步的校验

第 2 步取的是最大方差 4.0 而不是 0.25，所以 `p = 4.0` 远大于后两维实际需要的范围（它们的标准差只有 0.5）。后果在第 7、8 步显现：前两维的码值 191、159 接近区间中部、还原误差在 0.01 量级；后两维的码值 148、108 离中点 128 不远，但步长 0.03137 对它们来说太粗，`0.6` 被还原成 `0.645`，误差 0.045，相对误差 7.5%——**误差确实集中在小方差维上**。反过来说，如果把 `S` 调小，`p` 变小、步长变细，小方差维的精度会改善，但第 0 维的价值 `|52 - 50| = 2` 距离 `p` 边界更近，离群值更容易被 clamp。这就是 `standard_deviations` 单旋钮的调节方向。

第 5 步的 `shift` 逐维差异很大（46 vs -24），如果只用全局标量平移，为了同时容纳第 0 维的 +50 和第 1 维的 -20，`p` 至少要 50，步长会变成 `100 / 255 ≈ 0.39`，后两维的 `0.6` 直接被量化成 1 或 2 级——逐维平移的价值在这个例子里一目了然。

### `shift_square_norm` 与补偿项的数值

构造时 `shift_square_norm = 46² + (-24)² + (-4)² + (-4)² = 2116 + 576 + 16 + 16 = 2724`。这个常量会在 f14 的内积补偿公式里作为 `<B, B>` 出现。编码这条向量时若走 `MutCompensatedVectorRef` 路径，回调会算出 `dot = <code, shift> = 191×46 + 159×(-24) + 148×(-4) + 108×(-4) = 8786 - 3816 - 592 - 432 = 3946`，再乘步长得到 `Compensation(3946 × 8 / 255) ≈ 123.77`。这两个数在 f14 求距时直接参与，不需要原向量。

### 码值怎么落进位切片

`compress` 最后一行是 `into.set_unchecked(i, code as u8)`——它把整数码写进 `MutBitSlice<'_, NBITS, Unsigned, Perm>` 的第 i 个槽位。若 `NBITS = 8`，一个维度正好占一个字节，本例的 4 维向量落成 `[191, 159, 148, 108]` 四个字节，从原来的 16 字节（4 个 f32）压到 4 字节。若 `NBITS = 4`，两个维度打包进一个字节：源码 `vectors.rs` 的示例把 4 个 4 位值 `[1, 2, 3, 4]` 写进 2 字节缓冲得到 `&[0x21, 0x43]`，即低半字节在前、高半字节在后。打包顺序由 `PermutationStrategy` 决定，默认 `Dense` 就是这种紧凑排布。`set_unchecked` 跳过边界检查之所以安全，是因为前面的 clamp 已把 code 限制在 `Unsigned::domain_const::<NBITS>()` 内，转成 u8 不会溢出——这也是为什么当前实现只支持 `NBITS ≤ 8`：超过 8 位的码无法塞进单个 u8 槽位。

### clamp 边界发生了什么

如果待编码向量某维是 `x[0] = 100`，远超表示区间上界 `mean[0] + p = 54`，那么 `(100 - 46) × 31.875 = 1721.25` 会被 clamp 到 255，还原出来是 `46 + 255 × 8 / 255 = 54`，与原值 100 相差 46——**这个误差不是半个步长，而是整个超出量**。这就是 `standard_deviations` 旋钮的实际代价：倍数太小、区间太窄时，离群值被夹到端点，误差从"量化噪声"变成"截断偏差"。注意 `compress` 对这种情况不报错，只有 NaN 才返回 `InputContainsNaN`；无穷值同样被静默 clamp。调用方若想知道有多少条向量越界，只能自己在编码回调里数——库里没有计数器。这一层可观测性的缺失在 f14 求距时同样存在：距离函子只校验长度一致，不会告诉你两端向量是否来自同一量化器，那个检查要靠 `ScalarQuantizer::compare` 由调用方主动发起。

## 关键取舍

### 取舍一：逐维平移 + 全局步长，而不是逐维步长

逐维步长能把每维的量化精度都调到最优，但会让整数域的距离无法用一个标量还原。DiskANN 选了全局步长：平移逐维、步长全局，换来 `CompensatedSquaredL2` 只需 `scale_squared` 一个标量、`CompensatedIP` 只需 `scale_squared` 加 `shift_square_norm` 两个标量就能把整数域距离还原。代价是非主导方差维被过覆盖、精度浪费。这是"量化质量向距离可算性让路"的典型例子——因为整个库的目标是搜索，不是压缩存储本身。

### 取舍二：用最大标准差而不是分位数

训练用 `max × S` 覆盖动态范围，简单、单遍、线性时间；缺点是对离群值敏感，一个异常大的方差会撑大所有维的步长。用分位数（比如 99.5% 绝对偏差）会稳健得多，但要排序或直方图、多一遍扫描、多一份状态。源码明确 `single threaded` 与 `linear in rows and columns`，说明作者把训练成本压到了最低，把稳健性留给了调用方通过数据清洗解决。

### 取舍三：`Positive<f64>` 把合法性塞进类型

倍数必须为正，这个约束由 `Positive` 类型在构造时保证，训练函数里没有一个 `if`。好处是非法配置根本无法表达；代价是调用方要写 `Positive::new(2.0).unwrap()` 这种啰嗦的构造，默认值也只能靠 `new_unchecked` 加 `SAFETY` 注释在常量上下文里造出来。和 PiPNN 的 `NonZeroUsize`/`NonZeroU16` 一脉相承：**DiskANN 的量化和建图层普遍偏好用类型消掉整类错误**，而不是在运行时检查。

### 取舍四：位数在编码时指定，量化器与位数解耦

`train` 不产位数，`compress::<NBITS>` 才定。好处是同一份参数可以按 4/8 位编码、可以混用位宽、训练成本只付一次；代价是 `scale`/`shift` 的语义必须与位数无关，所以 `scale` 只能是"全宽"而不是"步长"，否则换位数就要重训。这也解释了为什么 `compensate` 回调里要乘 `inverse_bit_scale::<NBITS>()`——把与位数无关的参数折算到当前位数的步长。

### 取舍五：NaN 报错但无穷值静默 clamp

`compress` 只检查 NaN，无穷值经过 clamp 会落到端点，不报错。这让实现简单（一个布尔标志），但调用方如果数据里有 `f32::INFINITY`，会静默得到端点码而不是被告知数据异常。对照主核，这种"部分异常显式、部分异常静默"的处理正是可观测性差距的缩影——索引层没有"多少条向量被 clamp、多少条含 NaN"的计数器，调用方拿不到量化质量的统计。

## 边界与常见误解

**误解一：以为 `ScalarQuantizer::scale` 是编码步长。** 它是整个动态范围 `dyn = 2 × S × s`。真正的步长是 `scale × inverse_bit_scale::<NBITS>()`。把 `scale` 当步长会完全算错码值和还原距离。

**误解二：以为 `shift` 是标量。** 它是 `Vec<f32>`，长度等于维度，`dim()` 直接返回它的长度。逐维平移是压住动态范围的关键，用标量平移会把不同质心的维挤在一起。

**误解三：以为 `shift[i] = mean[i]`。** 实际是 `mean[i] - p`，额外减去的 `p` 是把区间左端搬到 0，适配无符号整数。源代码和测试都验证了这一点：`train` 的测试逐维断言 `shift == mean - S × std_max`。

**误解四：以为 `variances` 是样本方差（除以 n-1）。** `compute_variances` 除以的是 `nrows`，是总体方差。样本数很小时两者有差异，复现实验时要注意。

**误解五：以为训练会保存量化后的码或决定位数。** 两样都不做。`train` 只产出四个参数；位数由 `compress::<NBITS>` 在编码时指定，同一个量化器可以编成不同位数。

**误解六：以为 `compress` 对 `MutBitSlice` 也会算补偿项。** 不会。只有写进 `MutCompensatedVectorRef` 的重载才在回调里算 `<X', B>`。只做 L2 距离时用前者更快，做内积时必须用后者，否则 `CompensatedIP` 读到的元数据是 0。

**误解七：以为输入 NaN 会静默写成 0 码。** 实际写出 0 码（NaN 经 `as u8` 饱和），但函数最终返回 `InputContainsNaN`。调用方若忽略返回值，确实会静默接受这条错误数据——这是接口给了信号但不强制检查的例子。

**误解八：以为 `mean_norm` 影响编码。** 它完全不进 `compress`，只在 `rescale` 里用于查询向量重缩放，且只对内积/余弦有用。手工构造的量化器可以没有它（`None`），训练出来的一定带 `Some`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann-quantization/src/scalar/train.rs` | `ScalarQuantizationParameters` | 单字段训练参数，正数倍数 |
| `diskann-quantization/src/scalar/train.rs` | `train` | 四步训练：均值/方差 → max_std → p → scale/shift |
| `diskann-quantization/src/scalar/train.rs` | `DEFAULT_STDEV` | 默认覆盖 2 个标准差 |
| `diskann-quantization/src/scalar/quantizer.rs` | `ScalarQuantizer` | 四字段参数包与 `dim()` |
| `diskann-quantization/src/scalar/quantizer.rs` | `new` / `shift_square_norm` | 构造时预计算平移自内积 |
| `diskann-quantization/src/scalar/quantizer.rs` | `compress` | 逐维缩放、平移、clamp、round 内核 |
| `diskann-quantization/src/scalar/quantizer.rs` | `rescale` / `MeanNormMissing` | 查询向量范数对齐 |
| `diskann-quantization/src/scalar/mod.rs` | `bit_scale` / `inverse_bit_scale` | `2^n - 1` 与倒数，编码和还原共用 |
| `diskann-quantization/src/utils.rs` | `compute_means_and_average_norm` / `compute_variances` | 逐维均值、平均范数与总体方差 |
| `diskann-quantization/src/bits/slice.rs` | `Unsigned` / `domain_const` | 无符号整数域 `[0, 2^n - 1]` |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：DiskANN3 Rust workspace 的上游项目，`diskann-quantization` crate 标量量化实现的出处。
- [DiskANN 项目 Wiki（论文与机制总览）](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)：产品量化与标量量化在 DiskANN 体系中的位置与磁盘索引量化背景。
- [标量量化的信号处理背景](https://en.wikipedia.org/wiki/Scalar_quantization)：步长、clamp 与量化误差的通用信号处理概念。
- [Product Quantization 论文（Jégou et al.）](https://hal.inria.fr/inria-00514462v1/document)：AGMINE 之外 DiskANN PQ 训练与标量量化在压缩检索里的对照背景。

## 与主核 / AI 的关系

SQ 的缩放平移与主核（多模态数据库内核 `engine/db/`）的数据编码在"用参数化变换把数据装进定长存储"这件事上同构，但参数可观测性差别明显。五条启示如下：

1. **把合法性塞进类型，比运行时检查更可靠。** `Positive<f64>`、`NonZeroUsize` 让"倍数非正""位数为零"这类配置在构造期就无法表达。给 agent 写参数对象时，应优先用新类型包装约束条件，把错误挡在编译期或构造期，而不是散落在每个函数入口的 `if`。

2. **一步变换要拆清"范围参数"与"步长参数"。** `scale` 存范围、编码时现算步长，这个分离让同一份参数能适配多种位数。agent 系统里的归一化/编码管线同样应当把"与位数无关的参数"和"与实现相关的换算"分开，避免一个配置改了要重训全链路。

3. **统计口径要写进文档。** `compute_variances` 除以 n 而不是 n-1，`max_std` 取最大维而非平均每维——这些口径直接决定复现实验能否对上。给 agent 生成统计代码时，样本/总体、最大值/均值的口径必须显式标注，否则同一份数据会得出不同参数。

4. **错误信号要给得完整。** NaN 有 `InputContainsNaN`、缺失范数有 `MeanNormMissing`，但无穷值静默 clamp、被 clamp 的条数无计数。对照主核的系统视图，索引层缺"这次量化有多少条越界、参数来自哪次训练"的可查询记录。agent 知识库的编码质量必须可观测，不能只靠调用方自觉。

5. **量化与距离计算要一起设计。** 逐维平移+全局步长不是压缩最优解，却是"压缩态能用一个标量还原距离"的前提。给 agent 设计压缩记忆时，要先把"下游要做什么运算"定下来，再决定压缩格式——否则压得再小，查询时全量解压就抵消了收益。这一点正是 f14 补偿距离的引子。
