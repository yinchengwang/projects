---
project: diskann
feature: hadamard-rotation-preprocess
title: 哈达玛变换与随机旋转预处理：量化前把能量摊平到各维
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/algorithms/transforms/mod.rs
    symbols: [TransformKind, Transform, TargetDim, NewTransformError, TransformError, preserves_norms, transform_into, PaddingHadamard, DoubleHadamard, NullTransform, RandomRotation]
  - path: diskann-quantization/src/algorithms/hadamard.rs
    symbols: [hadamard_transform, HadamardTransform, HadamardTransformOuter, HadamardTransformRecursive, micro_kernel_64, HADAMARD_8, NotPowerOfTwo]
  - path: diskann-quantization/src/algorithms/transforms/padding_hadamard.rs
    symbols: [PaddingHadamard, copy_and_flip_signs, padded_dim, subsample, signs, PaddingHadamardError, try_from_parts]
  - path: diskann-quantization/src/algorithms/transforms/double_hadamard.rs
    symbols: [DoubleHadamard, transform_full, signs0, signs1, intermediate_dim, DoubleHadamardError]
  - path: diskann-quantization/src/algorithms/transforms/random_rotation.rs
    symbols: [RandomRotation, random_distance_preserving_matrix, sgemm, preserves_norms]
  - path: diskann-quantization/src/algorithms/transforms/null.rs
    symbols: [NullTransform, preserves_norms]
  - path: diskann-quantization/src/algorithms/transforms/utils.rs
    symbols: [TransformFailed, check_dims, subsample_indices, is_sign]
---

# 哈达玛变换与随机旋转预处理：量化前把能量摊平到各维

## 先讲个场景

一个从大模型出来的 1536 维嵌入，看起来每一维都有数值，但能量往往高度倾斜：前几十维的绝对值可能是后面维的几十倍。量化器要把这些浮点压成几位整数，就得选一个缩放步长。标量量化用全局步长时，那几个尖峰维逼着步长变大，其余大部分维的值挤在零点附近，分到同一个整数桶里——本来就不多的比特，全浪费在已经很精确的维度上，真正决定相似度的方向反而被抹平。乘积量化按段训练码本时，能量倾斜会让某几段的簇心拉得很开、其余段几乎重合，码本利用率同样打折。

解法不是造更复杂的量化器，而是在量化之前先做一次保距的线性变换，把集中在一小撮维度上的能量摊到全部维度上。DiskANN 的量化 crate 把这件事做成一个独立的可组合部件：`algorithms::transforms` 里的 `TransformKind` / `Transform`。它提供四种选择——不做变换的 `Null`、补零到 2 的幂后做哈达玛的 `PaddingHadamard`、对头尾两段分别做哈达玛的 `DoubleHadamard`、以及物化整张随机正交矩阵的 `RandomRotation`。调用方先决定「要不要变换、用哪一种、输出几维」，再由 `Transform::new` 统一构造，最后用同一个 `transform_into` 把源向量写进目标缓冲。这一页要讲清楚：变换为什么能保住内积与范数；补零与降采样怎么由 `TargetDim` 决定；以及四种变换在什么条件下会退化成恒等或走不同的快速路径。

<figure class="wiki-viz" data-viz="diskann-hadamard-energy-scale" data-kind="space-scale" data-title="变换前后各维能量占比的条形对比"></figure>

## 一句话职责

`TransformKind` 描述「空变换 / 单哈达玛 / 双哈达玛 / 随机旋转」及目标维度，`Transform::new` 按种类构造带随机符号的变换器，`transform_into` 在量化前把向量做一次保距旋转，把能量摊平到各维，从而减小个别维独大带来的量化误差。

## 机制是什么

### 变换是一个可组合的正交算子族

`TransformKind` 是一个 `#[non_exhaustive]` 的枚举，四个变体分别是 `PaddingHadamard { target_dim }`、`DoubleHadamard { target_dim }`、`Null` 和受 `linalg` feature 保护的 `RandomRotation { target_dim }`。与之对应的 `Transform<A>` 枚举持有四种具体实现：`PaddingHadamard<A>`、`DoubleHadamard<A>`、`NullTransform` 和 `RandomRotation`。两者一一对应，但职责不同：`TransformKind` 是给调用方填的「配方」，只带目标维度；`Transform` 是构造好的「机器」，里面已经装好了随机符号、补齐维度和降采样索引。这种拆分让序列化很干净——flatbuffers 里存的是 kind 加各实现的字段，`try_unpack` 按 union 分派还原成具体 `Transform`。

### 保距来自正交性与一除以根号 n 的缩放

`PaddingHadamard` 与 `DoubleHadamard` 的文档都给出同一个数学式子 `HDx / sqrt(n)`：`H` 是哈达玛矩阵，`D` 是对角线上取 `+1/-1` 的随机对角矩阵，`x` 是输入，`n` 是输出维度。哈达玛矩阵各行两两正交，乘以 `1/sqrt(n)` 后变成正交矩阵；对角符号矩阵 `D` 也是正交的；正交变换保范数、保内积，所以变换前后两条向量的距离和相似度不变。量化器看到的是同一个几何结构，只是能量被重新分配到各维——这正是「保距但更好压」的关键。随机符号 `D` 不参与几何保距的必要性，它的作用是让变换带随机性：不同批次的量化不会因为某几维恰好同号而系统性地偏移。

### 哈达玛用分治蝶形代替矩阵乘法

`hadamard_transform` 接受 `&mut [f32]`，就地变换、不分配内存，唯一前提是长度必须是 2 的幂，否则返回 `NotPowerOfTwo`。`HadamardTransformOuter::run` 先查这个前提，长度为 1 直接返回，然后调 `HadamardTransformRecursive` 做蝶形，最后乘上 `1/sqrt(len)` 完成归一化。递归的核心极短：长度为 2 时把 `(l, r)` 变成 `(l+r, l-r)`；更长时 `split_at_mut(len/2)` 分成左右两半分别递归，再逐对做同样的加减。整个变换是 O(n log n) 次加减，没有一次通用矩阵乘法——这是它在高维上远快于随机旋转的原因。

### 补齐与降采样由 TargetDim 决定

`TargetDim` 有三种取值。`Same` 保持输出维度等于输入维度；当输入不是 2 的幂时，补零到下一个 2 的幂做变换，再从结果里采样回原维度。`Natural` 让 `PaddingHadamard` 输出补齐后的 2 的幂，精度通常更好但压缩比变差；对 `DoubleHadamard` 和 `RandomRotation` 而言 `Natural` 就等于 `Same`。`Override(NonZeroUsize)` 强制指定输出维度，可以小于输入（降采样）也可以大于输入（补零升维）。源码测试里 `(15, 16, Natural)`、`(100, 128, Override)`、`(1000, 999, Same)` 这些组合，正是这三条路径的落点。

### 随机旋转走真正的矩阵乘法

`RandomRotation` 是另一个极端：它物化一张 `target_dim × input_dim` 的稠密矩阵，用 `diskann_linalg::sgemm` 做一次矩阵乘向量。`new` 先通过 `random_distance_preserving_matrix` 生成 `matrix_dim × matrix_dim` 的正交矩阵，再按目标维度裁剪：目标小于输入时随机取若干行并乘 `sqrt(dim/target_dim)` 缩放；目标大于输入时取前 `dim` 列，等价于先把输入补零再乘整张矩阵。它同样保距，但高维下 O(n²) 的矩阵乘法使它明显慢于哈达玛路径，因此被 feature gate 关在 `linalg` 后面。

<figure class="wiki-viz" data-viz="diskann-hadamard-pad-matrix" data-kind="matrix-grid" data-title="变换矩阵在维度非 2 的幂时的补齐方式"></figure>

## 数据结构长什么样

### TransformKind 的四个分支

`TransformKind` 的四个变体都带 `#[non_exhaustive]`，意味着将来可以加新变换而不破坏调用方。`PaddingHadamard` 与 `DoubleHadamard` 带 `target_dim`，`RandomRotation` 同样带 `target_dim` 但只在 `linalg` feature 下存在，`Null` 什么参数都没有。`NewTransformError` 只有两个来源：缺 rng（`RngMissing(TransformKind)`）和分配失败（`AllocatorError`）。源码注释明确列出需要 rng 的三种变换——`RandomRotation`、`PaddingHadamard`、`DoubleHadamard`——而 `NullTransform` 不需要，这解释了为什么 `Transform::new` 的 `rng: Option<&mut dyn RngCore>` 对 `Null` 分支可以直接忽略。

### PaddingHadamard 的三个字段

`PaddingHadamard<A>` 持有 `signs: Poly<[u32], A>`、`padded_dim: usize` 和 `subsample: Option<Poly<[u32], A>>`。`signs` 不是 `Vec<bool>`，而是每个元素只取 `0` 或 `0x8000_0000` 的 `u32`——后者正好是 `f32` 负号的位模式。于是「翻符号」变成一次整数异或 `*dst = f32::from_bits(src.to_bits() ^ sign)`，源码注释给出理由：x86 上向量化异或延迟 1、每周期 0.333 条指令，而 `f32` 乘法延迟 4、每周期 0.5 条。`padded_dim` 恒为 2 的幂且不小于 `signs.len()`；`subsample` 是升序的采样下标，为 `None` 时表示不降采样。

### DoubleHadamard 的两级符号

`DoubleHadamard<A>` 有 `signs0`、`signs1` 两级符号和 `target_dim`、`subsample`。`signs0` 长度等于输入维度，`signs1` 长度等于中间维度 `o = max(n, m)`。两级符号对应文档里的 `D0` 与 `D1`：第一级在补零前翻符号，第二级在头段哈达玛之后、尾段哈达玛之前再翻一次，保证第二次变换不会把第一次抵消掉。`try_from_parts` 校验 `signs0` 非空、`signs1.len() >= signs0.len()`、两级符号都合法、降采样下标严格单调且最后一个小于 `signs1.len()`。

### RandomRotation 的稠密矩阵

`RandomRotation` 只有一个字段 `transform: diskann_utils::views::rowmajor::Owned<f32>`，并用一个不变式约束它必须是方阵或目标维乘输入维的矩阵。构造时先得到 `matrix_dim × matrix_dim` 的随机正交矩阵，再按目标维度裁剪成 `target_dim × input_dim`。`input_dim()` 返回列数、`output_dim()` 返回行数，`preserves_norms()` 判定条件是 `output_dim() >= input_dim()`——降采样会丢掉一部分能量，所以不再保范数。

### TargetDim 三态决定输入输出维度

对 `PaddingHadamard::new`：`Same` 得到 `(dim, next_power_of_two)` 的补齐维度和 `dim` 的输出；`Natural` 得到 `(next, next)`；`Override(t)` 得到 `(max(t, dim).next_power_of_two(), t)`。对 `DoubleHadamard::new`：`Same` 与 `Natural` 都得到 `(dim, dim)`，`Override(t)` 得到 `(dim, t)`。对 `RandomRotation::new`：`Same` 与 `Natural` 得到 `(dim, dim)`，`Override(t)` 按 `t` 与 `dim` 的大小决定裁行还是裁列。三种实现的 `preserves_norms()` 都归结为同一件事：有没有发生降采样。

### 错误类型与序列化形态

`TransformFailed` 把变换期可能出的四类问题收进一个枚举：输入长度不符的 `SourceMismatch`、输出长度不符的 `DestinationMismatch`、分配失败的 `AllocatorError`、以及 `linalg` 下矩阵乘失败的 `SgemmError`。构造期的错误则是另一套：`NewTransformError` 管缺 rng 与分配失败；`PaddingHadamardError`、`DoubleHadamardError` 管符号编码非法、维度非 2 的幂、降采样下标非单调或越界。这个分层让读者一眼分清「配置错了」与「运行时数据错了」。序列化侧 `Transform::pack` 把具体变体写成 kind 加 union 值，`try_unpack` 按 `transform_as_padding_hadamard` / `transform_as_double_hadamard` / `transform_as_null_transform` / `transform_as_random_rotation` 依次尝试还原，任一步 `try_from_parts` 校验不过就返回对应错误——结构存在磁盘上时，合法性是在加载而不是读取时验的。

## 怎么实现的

### 第一步：new 按种类分派并要求 rng

`Transform::new` 是一个纯分派：`PaddingHadamard` 分支先 `rng.ok_or(NewTransformError::RngMissing(transform_kind))?` 再调 `PaddingHadamard::new(dim, target_dim, rng, allocator)`；`DoubleHadamard` 同理；`RandomRotation` 在 `linalg` feature 下同理；`Null` 直接 `NullTransform::new(dim)`。`input_dim`、`output_dim`、`preserves_norms`、`transform_into` 四个方法都是同构的 match，把调用转发到具体变体。这种「枚举外壳 + match 转发」的写法，让调用方只面对一个类型，却能在编译期把不用的实现裁掉。

### 第二步：copy_and_flip_signs 用异或翻符号并补零

`PaddingHadamard::copy_and_flip_signs` 把 `src` 前 `input_dim()` 个元素逐个与 `signs` 异或写进 `dst`，剩余位置补 `0.0`。注意它要求 `dst.len() == padded_dim` 而不是输出维度——因为哈达玛必须在 2 的幂长度上做。源码用两个 `debug_assert_eq!` 固定这个前提，release 下靠调用方保证。`DoubleHadamard::transform_full` 也做同样的事，只是符号数组换成 `signs0`。把随机符号前置，等价于乘 `D0`；由于符号只有正负一，这一步只改符号位，不动尾数，数值误差为零。

### 第三步：hadamard_transform 分治蝶形

`hadamard_transform` 通过 `diskann_wide::arch::dispatch1_no_features` 做架构分派：`Scalar` 走递归实现，x86_64 的 `V3` 走微内核，`V4` 通过 `arch.retarget()` 退回 `V3`（源码注释说明没有更好的 V4 实现），aarch64 的 `Neon` 也 retarget。递归函数对长度 2 直接做 `(l+r, l-r)`，否则对半递归再逐对蝶形。归一化放在最外层：算 `m = 1.0 / sqrt(x.len())`，对所有元素 `*i *= m`。顺序很重要——先蝶形后缩放，避免每一层递归都做一次开方。

### 第四步：微内核 64 用 8×8 常数矩阵加 SIMD

x86_64 上，只要当前切片能转成 `&mut [f32; 64]`，就走 `micro_kernel_64`。它用常量 `HADAMARD_8`（8×8 的 ±1 矩阵）和八个 `f32x8` 累加器 `d0..d7`，`process_patch` 对 `offset = 0,2,4,6` 各做一轮 `mul_add_simd`，先算出八个 8 维变换；再用加减把 8 个 8 维结果依次拼成四个 16 维、两个 32 维，最后写回完整的 64 维结果。测试 `test_hadamard_8` 用 Sylvester 构造的矩阵核对常量，`test_micro_kernel_64` 用朴素矩阵乘核对相对误差小于 `5e-6`。这个微内核是哈达玛路径快过随机旋转的硬件基础。

### 第五步：降采样时 rescale 补偿能量

`PaddingHadamard::transform_into` 在无降采样时直接把 `dst` 当临时缓冲：翻符号、补零、哈达玛，一步到位。有降采样时先用 `Poly::broadcast(0.0f32, padded_dim, allocator)` 分配临时缓冲，变换完成后算 `rescale = sqrt(tmp.len() / indices.len())`，再按升序下标 `*d = tmp[*i as usize] * rescale` 采样到 `dst`。这个缩放把被丢掉维度的能量按比例补回来，使得降采样后范数的期望不变。测试里降采样组合的误差界明显放宽（`norm`/`l2` 用 `absrel(0, 1e-1)`，`ip` 直接跳过），说明作者承认采样会引入方差——这也是 `DoubleHadamard` 文档说「同维非 2 的幂时经验上召回更好」的由来。

### 第六步：DoubleHadamard 分头尾两段各做一次

`DoubleHadamard::transform_full` 先用 `signs0` 翻符号写进 `tmp`，再算 `split = 1usize << (usize::BITS - intermediate_dim.leading_zeros() - 1)`，即不超过中间维度的最大 2 的幂。接着对 `tmp[..split]` 做哈达玛，用 `signs1` 再翻一次符号，然后对 `tmp[intermediate_dim - split..]` 做第二次哈达玛。当中间维度本身是 2 的幂时两段起点相同，等价于对整段做两次带中间符号翻转的变换；否则前段与尾段各覆盖一部分，拼起来仍是保距的块对角变换。`transform_into` 在有降采样时同样分配临时缓冲并 rescale，无降采样时直接把 `dst` 尾部补零后原地变换。

### 第七步：RandomRotation 走 sgemm

`RandomRotation::transform_into` 先 `check_dims` 校验，然后调 `diskann_linalg::sgemm(Transpose::None, Transpose::None, output_dim, 1, input_dim, 1.0, transform.as_slice(), src, None, dst)`。注意 `m` 是输出维、`n` 是 1（一条向量）、`k` 是输入维，标量 `alpha = 1.0`，没有 beta 累加。与哈达玛路径不同，这里每次变换都要读完整张矩阵，高维下内存带宽成为瓶颈——这也是它被 feature gate 隔离的直接原因。

### 第八步：check_dims 在入口挡住错配

`utils::check_dims` 检查两件事：`src.len() != input_dim` 返回 `TransformFailed::SourceMismatch { expected, found }`，`dst.len() != output_dim` 返回 `DestinationMismatch`。`TransformFailed` 还带 `AllocatorError` 和 `linalg` 下的 `SgemmError` 两个透明变体，把底层失败统一成一个错误类型。`is_sign` 只在 `try_from_parts` 里用，判断 `u32` 是不是 `0` 或 `0x8000_0000`；`subsample_indices` 调 `rand::seq::index::sample` 后排序，保证读内存时顺序友好。

<figure class="wiki-viz" data-viz="diskann-hadamard-transform-branch" data-kind="flow-chart" data-title="按维度与特性选择空变换、单哈达玛还是双哈达玛的分叉"></figure>

## 一次操作里数据怎么变

下面以输入维度 14、`TargetDim::Same`、`PaddingHadamard` 为例，把一次 `transform_into` 的数据流逐阶段列出。

| 阶段 | 输入 | 中间态 | 输出 |
|---|---|---|---|
| 构造 | dim=14、Same | `padded_dim = 14.next_power_of_two() = 16` | `signs` 14 个、`subsample` 采样回 14 个 |
| 翻符号 | `src[0..14]` | `dst[i] = f32::from_bits(src[i].to_bits() ^ signs[i])` | 14 个带随机符号的值 |
| 补零 | `dst[14..16]` | 两个 `0.0` | 长度 16 的缓冲 |
| 蝶形 | `dst[0..16]` | `HadamardTransformRecursive` 分治加减 | 未归一化的 16 个值 |
| 归一化 | `len = 16` | `m = 1 / sqrt(16) = 0.25` | 每个值乘 0.25 |
| 补偿 | `tmp.len()=16`、14 个下标 | `rescale = sqrt(16/14) ≈ 1.069` | 能量按比例补回 |
| 采样 | `tmp[indices[i]]` | `*d = tmp[i] * rescale` | `dst` 长度 14，交给量化器 |

关键变化只有三类：符号位被异或翻转、尾部补了两个零、数值经蝶形与缩放重新分布。向量长度从 14 变成 16 再变回 14，但范数与内积在理论上保持不变；真正变的是「能量集中在哪几维」——尖峰被摊开，量化器的全局步长不再被极端值绑架。

再看不降采样的 `(15, 16, Natural)`：输入 15 维，补一个零变成 16，`subsample` 为 `None`，`preserves_norms()` 返回 true，`transform_into` 直接在目标缓冲上完成翻符号、补零、蝶形与缩放，一次分配都不做。而 `(16, 64, Override)` 会把 16 维向量补到 64 维，输出维度翻了四倍，压缩比变差但能量摊得更薄——这是用存储空间换量化精度的典型取舍。

再走一遍 `DoubleHadamard` 的同维非 2 的幂路径，差异会更清楚。设输入维度 15、`TargetDim::Same`，则 `target_dim = 15`、`intermediate_dim = max(15,15) = 15`，`split` 是不超过 15 的最大 2 的幂即 8。第一阶段把 `tmp[0..15]` 用 `signs0` 翻符号，接着对 `tmp[0..8]` 做 8 维哈达玛、对 `tmp[7..15]` 做 8 维哈达玛——注意这两段在下标 7 处重叠一格，正好覆盖整个 15 维而不需要额外补零。随后用 `signs1` 在中间结果上再翻一次符号，使第二次变换不抵消第一次。输出仍是 15 维、`subsample` 为 `None`、`preserves_norms()` 为 true，把结果交给量化器时不必再做补偿。这正是文档声称「同维非 2 的幂时经验召回优于 PaddingHadamard 降采样」的结构原因：它既满足了哈达玛对 2 的幂的要求，又没有丢掉任何维度。

从缓冲区的角度看，四条路径的目标缓冲长度都由 `output_dim()` 决定，而它只依赖构造期固定下来的 `signs` / `signs1` / `transform` 行数，`transform_into` 里不再有任何按数据分支的分配。唯一的分配发生在降采样路径上——`PaddingHadamard` 与 `DoubleHadamard` 各用 `Poly::broadcast(0.0, intermediate_dim, allocator)` 借一次作用域分配器，`RandomRotation` 的矩阵则在 `new` 时一次性建好。把分配从热路径挪到构造期，是这套设计对在线量化延迟的直接贡献。

## 关键取舍

**补零单哈达玛 vs 双哈达玛。** `PaddingHadamard` 在高维且需要升到 2 的幂时路径最短，但降采样会引入范数方差，源码测试干脆跳过内积误差检查。`DoubleHadamard` 对任意维度都能保距，文档称在同维非 2 的幂场景下经验召回更好，代价是两级符号和两次哈达玛。

**哈达玛 vs 随机旋转。** 哈达玛是隐式矩阵乘，O(n log n) 且 SIMD 友好；随机旋转物化稠密矩阵，O(n²) 且受内存带宽限制。前者是默认路径，后者只在确实需要真正随机正交矩阵时启用，并被 `linalg` feature gate 保护。

**Natural vs Same。** `Natural` 把输出抬到 2 的幂，保距且精度高，但后续量化要处理更多维；`Same` 保持原维度，压缩比不变，却必须通过降采样把能量重新压回去，范数不再严格保持。

**随机符号的异或技巧 vs 通用乘法。** `signs` 存 `u32` 位模式而不是布尔，把每次翻符号压成一条异或指令，热路径里没有分支、没有浮点乘法。这是「用位模式承载语义」的典型优化，代价是合法性要靠 `try_from_parts` 或 `is_sign` 单独校验。

## 边界与常见误解

**误解一：以为变换会改变向量相似度。** 不会。`H/sqrt(n)` 与对角 ±1 都是正交变换，范数和内积都保持不变；变的是能量在各维的分布，不是几何关系。

**误解二：以为 `Null` 分支也需要 rng。** 不需要。`Transform::new` 对 `Null` 直接构造 `NullTransform`，只有另外三种才在缺 rng 时返回 `RngMissing`。

**误解三：以为哈达玛能处理任意维度。** 不能。`hadamard_transform` 遇到非 2 的幂长度返回 `NotPowerOfTwo`；补齐工作由上层 `PaddingHadamard` / `DoubleHadamard` 负责，测试用 3、31、33、40、63、65、100、127、129 把这些错误情形钉死。

**误解四：以为降采样后还保范数。** 不保。`preserves_norms()` 的实现就是 `subsample.is_none()`；一旦降采样，测试就把误差界从 ULP 放宽到 `absrel(0, 1e-1)` 并跳过内积检查。

**误解五：以为 `DoubleHadamard` 的两段互不重叠。** 当中间维度是 2 的幂时，`split == intermediate_dim`，两段起点都是 0，覆盖同一整段。代码注释说这是「只做一次变换」的情形，但实际是对整段做两次带中间符号翻转的哈达玛，读代码时不要按「头一段尾一段各一次」去套所有维度。

**误解六：以为 `RandomRotation` 和 `PaddingHadamard` 只是速度不同。** 不止。前者物化稠密矩阵并走 `sgemm`，后者用隐式蝶形；前者受 `linalg` feature 控制，后者始终可用；前者构造时裁剪矩阵行列，后者构造时生成符号与采样下标。

**误解七：以为 `signs` 里存的是布尔。** 存的是 `u32`，合法值只有 `0` 与 `0x8000_0000`。序列化时才用 `sign_to_bool` / `bool_to_sign` 转成布尔向量，`try_unpack` 再用 `is_sign` 校验还原后的合法性。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann-quantization/src/algorithms/transforms/mod.rs` | `TransformKind` / `Transform` / `TargetDim` | 四种变换的配方、外壳与目标维度三态 |
| `diskann-quantization/src/algorithms/hadamard.rs` | `hadamard_transform` / `micro_kernel_64` / `HADAMARD_8` | 分治蝶形与 x86 微内核 |
| `diskann-quantization/src/algorithms/transforms/padding_hadamard.rs` | `PaddingHadamard` / `copy_and_flip_signs` / `subsample` | 补零、随机符号与降采样补偿 |
| `diskann-quantization/src/algorithms/transforms/double_hadamard.rs` | `DoubleHadamard` / `transform_full` | 两级符号与头尾双段变换 |
| `diskann-quantization/src/algorithms/transforms/random_rotation.rs` | `RandomRotation` / `sgemm` | 稠密正交矩阵与矩阵乘 |
| `diskann-quantization/src/algorithms/transforms/null.rs` | `NullTransform` | 恒等变换与保距兜底 |
| `diskann-quantization/src/algorithms/transforms/utils.rs` | `check_dims` / `subsample_indices` / `is_sign` | 维度校验、采样排序与符号合法性 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：DiskANN3 Rust workspace 上游，变换模块出处。
- [Hadamard matrix（Wikipedia）](https://en.wikipedia.org/wiki/Hadamard_matrix)：正交哈达玛矩阵与 Sylvester 构造法。
- [RabitQ / 量化前旋转预处理背景](https://arxiv.org/abs/2401.08281)：旋转归一化对量化精度的作用。

## 与主核 / AI 的关系

哈达玛预处理给主核（多模态数据库内核 `engine/db/`）与 AI 工程带来四条可迁移的做法。

1. **在入口做一次归一，而不是在每个算子补救。** 变换把能量摊平这件事集中发生在量化前，后续所有量化器都受益。主核处理多模态向量时，也应把归一化、去中心化这类前置变换做成独立阶段，而不是让每种距离函数各自兼容脏数据。

2. **用位模式承载不变量。** `signs` 用 `0x8000_0000` 表示符号位，把翻符号压成异或。主核的位图、标志位、向量量化码同样可以把语义编码进位模式，再用专门的校验函数守住合法值域。

3. **可选部件要有恒等实现。** `NullTransform` 让「强制要求变换」的量化器也能表达「不做变换」，避免调用方到处写 Option 分支。agent 的记忆预处理链也应提供显式的 no-op 实现，让开关成为配置而不是代码路径分叉。

4. **保距变换的元数据必须随数据一起走。** 随机符号、目标维度、是否降采样决定了能否还原语义，这些都在 `Transform` 里并被序列化。主核与 agent 平台缓存压缩向量时，必须把变换参数作为元数据保存，否则换一个变换实例解码出来的方向就错了——这正是系统视图相对于裸字节流的价值。
