---
project: diskann
feature: spherical-quantization
title: 球形量化：旋转投影后按角度编码，范数另存补偿项
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/spherical/quantizer.rs
    symbols: [SphericalQuantizer, train, generate, preprocess, PreScale, compress_into_with, maximize_cosine_similarity, rescale]
  - path: diskann-quantization/src/spherical/iface.rs
    symbols: [Quantizer, QueryLayout, QueryComputer, DistanceComputer, Impl, supports]
  - path: diskann-quantization/src/spherical/vectors.rs
    symbols: [DataMeta, DataMetaF32, CompensatedSquaredL2, CompensatedIP, CompensatedCosine, SupportedMetric]
  - path: diskann-quantization/src/algorithms/transforms/mod.rs
    symbols: [TransformKind, Transform, TargetDim, PaddingHadamard, DoubleHadamard, RandomRotation]
  - path: diskann-quantization/src/algorithms/transforms/random_rotation.rs
    symbols: [RandomRotation, preserves_norms, transform_into]
  - path: diskann-quantization/src/utils.rs
    symbols: [compute_means_and_average_norm, compute_normalized_means]
---

# 球形量化：旋转投影后按角度编码，范数另存补偿项

## 先讲个场景

前面 f13 到 f17 讲的 SQ / PQ 都是「把每一维或每一段的值量化成整数」，重建出来的向量还保留着原始坐标的形状。球形量化走了一条完全不同的路：它先把向量挪到以训练集均值为原点的坐标系，做一个保距变换，再把变换后的向量**归一化到单位球面**，最后只编码「指向哪个方向」，把「原来有多长」这件事单独存成一个标量补偿项。这样做的关键收益在于，方向可以用极少的比特刻画——1 位时就是每个分量的正负号，多位时是在一组以零为中心的格点上找与它夹角最小的那个点；而长度信息本来就是一个数，用 f16 存下来几乎不花钱。对高维向量，方向比幅度更「扛压缩」：把向量整体放大或缩小不会改变它 nearest neighbor 的方向排序，真正影响召回的是夹角。

DiskANN 的实现把这套思路封装成 `SphericalQuantizer`。训练阶段只做三件事：算一个平移向量 `shift`（数据集均值）、算一个近似平均范数 `mean_norm`、选一个保距变换 `Transform`。压缩阶段每条向量都重复同一套流水线——减均值、按度量缩放、归一化、变换、再编码。查询阶段也必须走**同一套变换**，否则方向和长度的对不上，距离就全错了。这一页要讲清楚的就是这条从训练到压缩再到查询的链路，以及为什么码里「只有角度」、补偿项里却藏着长度。

<figure class="wiki-viz" data-viz="diskann-spherical-layer" data-kind="layer-graph" data-title="原始向量经中心化、保距变换与归一化后落在同一层球面"></figure>

## 一句话职责

`SphericalQuantizer` 用 `shift` 把向量中心化、用 `Transform`（`PaddingHadamard` / `DoubleHadamard` / `RandomRotation` / `Null`）做保距旋转，再把归一化后的方向编码成 1/2/3/4/8 位码，长度与内积修正塞进 `DataMeta`；查询侧通过同一个 quantizer 的 `QueryComputer` 或 `DistanceComputer` 走相同变换，配合 `CompensatedSquaredL2` / `CompensatedIP` / `CompensatedCosine` 在压缩码上直接算距离。

## 机制是什么

### 训练只产出一个变换器，不产码本

`SphericalQuantizer::train` 的入参是一份全精度数据、一个 `TransformKind`、一个 `SupportedMetric`、一个 `PreScale` 选择器和一个随机数生成器。它不像 PQ 那样跑 kmeans 训中心，而是调用 `compute_means_and_average_norm`（平方 L2 与内积）或 `compute_normalized_means`（余弦）算出平移向量和平均范数，再交给 `generate`。`generate` 用 `Transform::new` 按 `TransformKind` 造出具体的保距变换，并把 `shift`、`transform`、`metric`、`mean_norm`、`pre_scale` 五个字段装进 quantizer。换句话说，训练成本几乎只是一次遍历求均值——这正是它能用于「边写边训」场景的原因之一。

### 保距变换是可选插件，不是固定旋转

`TransformKind` 有四个分支：`PaddingHadamard` 把向量补零到 2 的幂再做 Hadamard 乘积，`DoubleHadamard` 对头尾各做一次 Hadamard、不要求输入维是 2 的幂，`RandomRotation` 用一个随机采样的正交矩阵做矩阵乘法（需要 `linalg` feature），`Null` 是原样拷贝。三者都通过 `Transform::new` 统一构造，并通过 `preserves_norms` 报告是否保范数。`TargetDim` 让调用方指定输出维：`Same` 保持输入维、`Natural` 用变换的自然维（可能变长）、`Override` 强行指定。输出维可能与输入维不同，因此 `output_dim()` 才是压缩码真正的维度。

### 归一化把幅度问题变成角度问题

`preprocess` 先按度量决定缩放系数：余弦把向量除以其 L2 范数（零范数用 1.0 兜底），平方 L2 与内积乘 `pre_scale`；然后逐维减去 `shift`，得到中心化向量 `shifted`，并算出它的范数 `shifted_norm`。压缩路径接着把 `shifted` 除以 `shifted_norm`，得到单位方向。这一步是「球形」的来历：所有输入不管原来多长，进入编码器的都是同一个单位球上的点。长度的丢失不是 bug，而是被 `shifted_norm` 这个标量记住了。

### 距离靠补偿项还原，不是靠重建向量

`SquaredL2` 的距离可以写成 `|X|² + |Y|² - 2|X||Y|⟨x,y⟩`：两侧范数各存一份，夹角靠码算出。内积类似，还要加上中心化带来的 `<X,C>` 修正项。为此 `DataMeta` 存了三个数：`inner_product_correction`（即 `|X|·a/⟨x',x⟩` 的整体修正因子）、`metric_specific`（平方 L2 时是 `|X|²`，内积与余弦时是 `<X,C>`）、`bit_sum`（编码里 1 的个数）。距离函子 `CompensatedSquaredL2` / `CompensatedIP` / `CompensatedCosine` 用这些补偿项直接从码算距离，不重建浮点向量。

### 运行时只有一层间接

`iface` 模块把「位数 × 查询布局 × 度量 × 微架构」四个维度的分派压到**一层动态分派**：`Impl<NBITS>` 里持有一个 `Poly<dyn DynDistanceComputer>`，由 `dispatch2_no_features` 结合 `ComputerDispatcher` 在构造时按当前架构选好内核。调用方拿到的是 `DistanceComputer` 或 `QueryComputer`，它们内部用 `Reify` 把类型擦除的 `Opaque` 字节片还原成 `DataRef` / `QueryRef` / `FullQueryRef`，再调用基础距离函子。`QueryLayout` 有 `SameAsData`、`FourBitTransposed`、`ScalarQuantized`、`FullPrecision` 四种，但兼容性表是硬约束——1 位数据不支持 `ScalarQuantized` 查询，2/3/4/8 位数据不支持 `FourBitTransposed` 查询，`Impl::supports` 与 benchmark 侧的 `check_compatibility` 都会拒绝非法组合。

## 数据结构长什么样

### quantizer 的五个字段

`SphericalQuantizer` 持有：`shift: Poly<[f32], A>` 是每个维度的平移量，兼做「数据中心化」与「把值搬进无符号可编码范围」两个职责；`transform: Transform<A>` 是保距变换；`metric: SupportedMetric` 决定补偿项语义与距离函子选择；`mean_norm: Positive<f32>` 是训练数据的近似平均范数，只在内积与余弦下用于把查询挪进量化动态范围；`pre_scale: Positive<f32>` 在压缩前统一缩放数据，让补偿项落进 f16 可表示区间，余弦度量会忽略它。`input_dim()` 返回 `shift.len()`，`output_dim()` 返回 `transform.output_dim()`，两者可能不等。

### 一份码：方向位 + 三个补偿标量

<figure class="wiki-viz" data-viz="diskann-spherical-meta-struct" data-kind="struct-layout" data-title="球面压缩码与 DataMeta 补偿字段的内存排布"></figure>

| 字段 | 类型 | 含义 |
|---|---|---|
| 码向量 | `DataRef<'a, NBITS>` / `DataMut<'a, NBITS>` | 每维 NBITS 位，编码方向分量，共 `output_dim()` 个 |
| `inner_product_correction` | `f16` | `|X|·a/⟨x',x⟩`，整体缩放修正 |
| `metric_specific` | `f16` | 平方 L2 为 `|X|²`，内积/余弦为 `<X,C>` |
| `bit_sum` | `u16` | 编码中 1 的个数，`bit_sum` |

`DataMeta` 是 `#[repr(C)]` + `Pod` 的定长结构，三个域分别是 f16、f16、u16；`DataMetaF32` 是它展开成 f32 后的计算形态。`offset_term::<NBITS>()` 给出无符号编码的中点 `(2^NBITS - 1)/2`，让编码围绕 0 对称——这正是「格点取值 `±0.5, ±1.5, …`」的由来。`DataMeta::new` 会把 f32 补偿项转成 f16，若溢出返回 `DataMetaError`，这意味着极端动态范围的数据需要先调 `pre_scale`。

### 查询侧的三种表示

`QueryLayout` 决定了查询量化走哪条路：`SameAsData` 用和数据完全相同的 `QueryMut<NBITS, Perm>`；`ScalarQuantized` 也走 `QueryMut`，但配合 `Dense` 排列；`FourBitTransposed` 是 1 位数据专用的 4 位转置查询；`FullPrecision` 则把查询写成 `FullQueryMut`。`QueryMeta` 存 `inner_product_correction`、`bit_sum`、`offset`、`metric_specific`，`FullQueryMeta` 存 `sum`、`shifted_norm`、`metric_specific`。三条路径共享同一个 `preprocess` 与 `transform`，差别只在最终落进哪种字节布局。

### 查询表示与数据表示的字段差异

`QueryMeta` 与 `DataMeta` 同为 `#[repr(C)]` + `Pod`，但字段语义不同：它是 `inner_product_correction`、`bit_sum`、`offset`、`metric_specific` 四个 f32。多出来的 `offset` 是查询特有的——查询压缩用逐维 `min/max` 定标，偏移无法像数据那样由位数推导，必须显式带着。查询类型有三个别名：`Query<NBITS, Perm, A>` 是拥有缓冲的版本，`QueryRef<'a, NBITS, Perm>` 与 `QueryMut<'a, NBITS, Perm>` 是借用视图；`Perm` 可以是 `Dense` 或 `BitTranspose`，后者只用于 4 位转置布局。

`FullQueryMeta` 更简洁，只有 `sum`、`shifted_norm`、`metric_specific` 三个 f32：`sum` 是变换后各分量之和，`shifted_norm` 是中心化向量的范数，`metric_specific` 与 `DataMeta` 同义。`FullQuery` 把变换后的浮点数据放在 `Poly<[f32], A>` 里连同这份元数据一起持有。全精度查询不做位编码，因此它不需要 `bit_sum` 与 `offset`，但查询缓冲必须按 `QueryBufferDescription::bytes()` 与 `align()` 分配——`Impl` 会对传入的 `OpaqueMut` 做规范性检查，长度或对齐不符会返回 `QueryCompressionError::NotCanonical`。

### 编码域与偏移常数

`Unsigned::domain_const::<NBITS>()` 返回 `0..=2^NBITS - 1`，是 1 到 8 位无符号码的统一域；`Binary` 的域则是 `{-1, 1}`，通过 `encode_unchecked` 把 -1 映到 0、1 映到 1，解码时用 `(raw << 1) - 1` 还原。`DataMeta::offset_term::<NBITS>()` 给出 `(2^NBITS - 1)/2`，这是无符号编码的中心，让格点取值围绕 0 对称（`±0.5, ±1.5, …`）；压缩时先加这个偏移再 clamp、round，距离计算时靠 `bit_sum` 把它减回来。这两处常数解释了为什么码里看不到负数，却仍能算内积。

### 错误与边界类型

训练期错误包括 `DimCannotBeZero`、`DataCannotBeEmpty`、`PrescaleNotPositive`、`NormNotPositive`、`NormNotFinite`、`ReciprocalNormNotFinite`；压缩期 `CompressionError` 包括 `InputContainsNaN`、`SourceDimensionMismatch`、`DestinationDimensionMismatch`、`EncodingError`、`AllocatorError`；距离计算期还有 `DistanceError` / `QueryDistanceError` 两类，分别处理两侧 `Opaque` 还原失败或长度不等。类型分得细是为了让调用方区分「输入脏」「尺寸错」「分配失败」三种完全不同的故障。

## 怎么实现的

### 第一步：train 计算均值与平均范数

`SphericalQuantizer::train` 先检查 `data.ncols() != 0`，否则返回 `DimCannotBeZero`。随后按度量分流：平方 L2 与内积调 `compute_means_and_average_norm(data)` 拿到 `f64` 的均值向量与平均范数；余弦调 `compute_normalized_means(data)`，它先归一化每条向量再求均值，空数据用 `CannotBeEmpty` 映射成 `DataCannotBeEmpty`，并把平均范数钉成 1.0。这一步同时完成「把数据搬到以均值为原点」所需的全部统计量，之后不再看训练数据。

### 第二步：pre_scale 的三种模式

`PreScale` 枚举有 `None`、`Some(Positive<f32>)`、`ReciprocalMeanNorm` 三档。`None` 用常量 1.0；`Some(v)` 必须为正，否则 `PrescaleNotPositive`；`ReciprocalMeanNorm` 用 `1.0 / mean_norm` 作为缩放，且必须再检查一次有限性，否则报 `ReciprocalNormNotFinite`——因为 `compute_means_and_average_norm` 用 f64 算出的 `mean_norm` 转成 f32 后可能是次正规数，取倒数会溢出成无穷。这一步的意义是把数据的动态范围压进 f16 补偿项能表达的窗口。

### 第三步：generate 构造变换并固化参数

`generate` 接收已经算好的 `centroid`、`mean_norm`、`transform: TransformKind`、`metric`、`pre_scale`、随机数生成器与分配器。它先把 `centroid` 装进 `Poly`，对非零维度建 `Transform::new`；这里必须传 `rng`，随机旋转与两种 Hadamard 都需要它采样符号矩阵，缺了会报 `RngMissing`（在 `train` 路径里属于不可达分支）。若度量不是余弦，`generate` 会把 `centroid` 每个分量乘上 `pre_scale`，然后组装 `SphericalQuantizer`。余弦跳过这一步，因为后面的逐条归一化会把缩放约掉。

### 第四步：preprocess 做中心化与缩放

压缩入口先调 `preprocess(from, allocator)`。它算出 `mul`：余弦是 `1/norm`（零范数退化为 1.0），平方 L2 与内积是 `pre_scale`；再按 `shifted[i] = mul * from[i] - shift[i]` 生成中心化向量，并用 `FastL2Norm` 求 `shifted_norm`，非有限值直接报 `InputContainsNaN`。对内积与余弦，它额外算 `InnerProduct::evaluate(shifted, shift)` 存进 `inner_product_with_centroid`；平方 L2 留空。`metric_specific()` 在内积/余弦下返回这个内积，在平方 L2 下返回 `shifted_norm²`——这就是距离公式里那一项。

### 第五步：把中心化向量投影到单位球

拿到 `Preprocessed` 后，1 位数据路径在原地做 `shifted /= shifted_norm`，把向量变成单位方向；多位数据路径则分配一个 `Poly::broadcast(0.0, output_dim, allocator)` 的 `transformed` 缓冲，再归一化并调用 `transform.transform_into(&mut transformed, &shifted, transform)`。变换失败只可能是分配器出错，尺寸不匹配被当作逻辑错误直接 panic——因为入口的 `check_dims` 已经核对过输入维与输出维。若 `shifted_norm == 0`，说明输入正好等于训练中心，压缩路径直接填零码与默认元数据返回，避免除零。

### 第六步：保距变换的三种实现

`Transform` 是一个枚举，逐分支转发 `transform_into`、`output_dim`、`preserves_norms`。`NullTransform` 原样拷贝，`preserves_norms` 恒为真；`PaddingHadamard` 把输入补零到下一个 2 的幂，乘上随机符号对角阵后做 Hadamard 乘积，按 `TargetDim` 决定截取或保留；`DoubleHadamard` 对头尾分别做 Hadamard，避免补零浪费，源码注释说在输出维等于输入维且维数不是 2 的幂时召回更好；`RandomRotation` 用 `random_distance_preserving_matrix` 生成正交矩阵再做一次 `sgemm`，输出维小于输入维时会按 `sqrt(dim/target)` 缩放采样子行。保范数与否由 `preserves_norms()` 报告，多头/子采样时它为假。

### 第七步：1 位编码只写符号

`FinishCompressing for DataMut<'_, 1>` 是最快的一条路径：遍历变换后的每个分量，符号大于零写 1，否则写 0，用 `set_unchecked` 直接塞进位片；同时累加绝对值和 `quant_raw_inner_product` 与 `bit_sum`。源码里给出推导：`quant_raw_inner_product = ⟨x',x⟩·√D`，内积修正项 `2|X|/⟨x',x⟩·√D` 化简成 `2·transformed_norm·shifted_norm / quant_raw_inner_product`。最后 `DataMeta::new` 把修正项、`metric_specific()` 和 `bit_sum` 转成 f16/u16 存下。可以看到码里没有任何幅度信息，长度全靠这三个标量恢复。

### 第八步：多位编码用最大余弦格点

2/3/4/8 位走 `compress_via_maximum_cosine`：先调 `maximize_cosine_similarity(transformed, NBITS, allocator)` 找一个最优缩放 `optimal_scale`，再按 `v = (t·optimal_scale + offset).clamp(min, max).round()` 把每个分量映到以 0 为中心的格点，格点间距由 `Unsigned::domain_const::<NBITS>()` 给出。这里 `offset = max/2` 是域上界的一半，使编码围绕零点对称。循环里用 `mul_add` 累加 `self_inner_product`，修正项取 `(transformed_norm·shifted_norm)/self_inner_product`。多位码比 1 位贵，但它保留了方向的细粒度。

### 第九步：最大余弦搜索怎么 incremental 地做

`maximize_cosine_similarity` 不暴力枚举所有缩放。它把「哪个分量在缩放增大时下一个跨越格点边界」当作临界值，用 `Pair { value, position }` 装进 `SliceHeap` 做小根堆（通过反转 `Ord` 实现）。初始内积是 `0.5·Σ|v|`、初始平方范数是 `0.25·D`，`rounded` 全是 1；每次弹出堆顶，把对应分量加 1、更新内积与平方范数（增量分别是 `|v_p|` 与 `2·old_r`），算一次余弦相似度并刷新最优缩放；再把该分量的下一个临界值压回堆。循环直到所有临界值变成 `f32::MAX` 哨兵，最多处理 `D·2^(NBITS-1)` 个缩放点。这一步对应 RabitQ 论文的 algorithm 1。

### 第十步：查询压缩复用同一变换

`compress_into_with` 对 `QueryMut<NBITS, Perm>` 的实现同样先 `check_dims` 与 `preprocess`，归一化、变换后不写码位，而是找变换向量的逐维 `min/max`，用 `scale = (max-min)/hi` 把值压到 `[lo, hi]` 域，逐分量写 `QueryMeta`。关键点是它调的是**同一个 quantizer 的 `transform.transform_into`**——训练时用什么 Hadamard 掩码、什么随机旋转矩阵，查询时就用什么。换一个变换或换一个种子，方向空间就旋转了，码与查询就对不上。这就是「变换参数必须与建库时一致」在代码里的体现。

### 第十一步：距离在计算机里怎么合起来

`iface` 的 `Reify` 把 `Opaque` 字节还原成具体类型后，调用基础距离函子。`CompensatedSquaredL2` 用 `DataMeta` / `QueryMeta` 的修正项把码上的内积换算回有量纲的平方距离；`CompensatedIP` 额外用 `shift` 与 `<X,C>` 项；`CompensatedCosine` 在 `CompensatedIP` 外面再包一层归一化。架构分派表为标量、x86-64-v3、x86-64-v4 与 Neon 分别注册内核，V4 在很多组合上通过 `downcast_to_v3` 复用 V3 实现。由于 `QueryComputer` 把查询连同布局一起 curry 进去，调用方不会再传错查询布局；`distance_computer` 则固定用 `SameAsData`。

### 第十二步：序列化把五个字段一起落盘

开启 `flatbuffers` feature 时，`SphericalQuantizer::pack` 把 `shift`、`transform`、`metric`、`mean_norm`、`pre_scale` 一起写进 flatbuffer；`try_unpack` 读回后会检查 `shift.len() == transform.input_dim()`，不一致报 `DimMismatch`，并检查范数与缩放是否为正。这意味着变换矩阵与平移量是一份不可拆的「模型」——单独存码、不存 quantizer，恢复出来的距离没有意义。`try_clone` 也逐字段深拷贝，保证克隆出的 quantizer 与原 quantizer 共用同一变换参数。

<figure class="wiki-viz" data-viz="diskann-spherical-query-step" data-kind="step-machine" data-title="查询侧从中心化、变换到补偿距离计算的推进"></figure>

## 一次操作里数据怎么变

下面用一条 f32 向量走完「训练 → 压缩 → 查询」的完整数据流，重点看每个阶段哪些量被保存、哪些被丢弃。

| 阶段 | 输入 | 中间量 | 持久输出 |
|---|---|---|---|
| 训练 | 一批全精度向量 | 均值、平均范数、随机符号矩阵 | `shift` / `mean_norm` / `transform` / `pre_scale` |
| 压缩 1 位 | 一条向量 + quantizer | `shifted`、`shifted_norm`、符号位、`bit_sum` | 位码 + `DataMeta` |
| 压缩多位 | 一条向量 + quantizer | `transformed`、`optimal_scale`、格点值 | NBITS 码 + `DataMeta` |
| 查询压缩 | 一条查询 + quantizer | `min/max`、`scale`、`offset` | `QueryMeta` + 查询码 |
| 距离计算 | 查询计算机 + 数据码 | 还原的 `Opaque`、位内积、补偿项 | f32 距离 |

训练阶段只遍历数据一次：`compute_means_and_average_norm` 累加所有行的分量与范数，得到 f64 精度的均值与平均范数；`generate` 把均值按 `pre_scale` 缩放后变成 `shift`，同时用 `rng` 采样出变换矩阵。此后训练数据可以丢掉，quantizer 的五个字段就是全部模型。

压缩阶段是每条向量都重复的热路径。`preprocess` 把 `mul·x - shift` 算出来并求出范数，随后除以范数得到单位方向；变换把它映射到输出空间；1 位路径直接取符号，多位路径额外跑一遍最大余弦搜索。无论哪条路径，原始幅度都被压缩成一个 `shifted_norm`，连同度量相关项与位和写进 `DataMeta`——这就是「只编码方向、范数另存」的完整过程。

查询阶段的关键在于「同源」。查询向量经过同一个 `preprocess`（余弦时还会被归一化），同一个 `transform`，再根据 `QueryLayout` 落到不同的字节布局。`FullPrecision` 查询不压缩，只记录 `sum` 与 `shifted_norm`；`SameAsData` / `ScalarQuantized` 查询走逐维 min-max 编码，写 `inner_product_correction`、`bit_sum`、`offset`、`metric_specific` 四个元数据；`FourBitTransposed` 是 1 位数据专属的 4 位转置布局。距离计算时 `Reify` 按布局把字节还原成正确类型，基础距离函子用补偿项把码上的整数内积还原为浮点距离。

值得注意的是整条链路没有「重建向量」这一步：压缩产物与查询产物始终以位片或 f32 变换向量的形式存在，距离函子直接在这一层做乘加与归约。代价是距离是近似值——`⟨x,y⟩ ≈ ⟨x',y'⟩/(⟨x',x⟩⟨y',y⟩)` 这个补偿公式本身是 RabitQ 的近似，源码注释还承认它对「向量与自身求距」会给出略大于 1 的内积估计，但经验上比不补偿的召回更好，所以保留。理解这一点，就不会把球形量化当成无损压缩或精确距离。

## 关键取舍

**方向优先 vs 幅度优先。** 球形量化把主要比特预算给方向，幅度只留一个标量。对高维数据，这比逐维量化更省内存；但它假设「夹角排序」与真实距离排序相近，对范数差异极大且内积度量敏感的数据要配 `rescale` 把查询挪进动态范围。

**保距变换的成本。** `RandomRotation` 是完整的矩阵乘法，高维下很慢；`PaddingHadamard` 与 `DoubleHadamard` 用隐式 Hadamard 结构把复杂度压到对数级，但前者要求补零到 2 的幂，后者在源码注释里被经验性地认为召回更好。`Null` 最快，但不对各维误差做均衡。

** f16 补偿项的动态范围。** `DataMeta` 把修正项压进 f16，换取每张码只多 6 字节的开销；代价是极端数据会触发 `DataMetaError`，需要用 `pre_scale` 或 `ReciprocalMeanNorm` 先缩放。这是典型的「用一次训练期缩放换查询期小内存」。

**一层动态分派 vs 泛型爆炸。** `iface` 用 `Impl<NBITS>` 加一个函数指针把组合压成一层间接，调用方不必为每种架构写一套类型；代价是每次距离计算多一次间接调用。源码明确说直接使用泛型类型能更快，但 dyn 接口胜在可控。

## 边界与常见误解

**误解一：以为球形量化会重建向量。** 不会。`compress_into_with` 只写码与 `DataMeta`，距离函子直接在码上算，不还原 f32 向量。

**误解二：以为 `output_dim()` 等于 `input_dim()`。** 不一定。`TargetDim::Natural` 会把 `PaddingHadamard` 的输入补到 2 的幂，`Override` 可以任意指定；压缩缓冲必须按 `output_dim()` 分配。

**误解三：以为查询可以随便换变换。** 不行。`shift` 与 `transform` 是同一份模型，训练时用的随机种子与变换类型必须原样复用，换一个方向空间就对不上。

**误解四：以为 1 位数据可以用标量量化查询。** 兼容性表明确禁止：1 位只支持 `SameAsData`、`FourBitTransposed`、`FullPrecision`；`ScalarQuantized` 查询要用 `FourBitTransposed` 替代。

**误解五：以为余弦度量会受 `pre_scale` 影响。** 不会。`train` 阶段余弦跳过质心预缩放，`preprocess` 阶段余弦把向量归一化，缩放被约掉；`pre_scale` 只作用于平方 L2 与内积。

**误解六：以为 `bit_sum` 是校验和。** 不是。它是编码中 1 的个数，参与距离补偿公式里的 offset 项（`⟨a(bx+b), c(by+d)⟩` 展开后的两个 bit sum 项）。

**误解七：以为 `shifted_norm == 0` 是错误。** 不是。它表示输入恰好等于训练质心，压缩路径直接填零码与默认元数据，是合法边界。

**误解八：以为 `RandomRotation` 在 `preserves_norms()` 上永远为真。** 子采样时（输出维小于输入维）它为假，因为删除行会改变范数；此时 `transformed_norm` 需要重新用 `FastL2Norm` 计算。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann-quantization/src/spherical/quantizer.rs` | `SphericalQuantizer` / `train` / `generate` | 训练统计量与 quantizer 构造 |
| `diskann-quantization/src/spherical/quantizer.rs` | `preprocess` / `compress_into_with` / `maximize_cosine_similarity` | 中心化、投影与 1/多位编码 |
| `diskann-quantization/src/spherical/vectors.rs` | `DataMeta` / `CompensatedSquaredL2` / `CompensatedIP` | 补偿字段与距离函子 |
| `diskann-quantization/src/spherical/iface.rs` | `Quantizer` / `QueryLayout` / `Impl` / `supports` | 类型擦除接口与布局兼容表 |
| `diskann-quantization/src/algorithms/transforms/mod.rs` | `TransformKind` / `Transform` / `TargetDim` | 保距变换插件与输出维策略 |
| `diskann-quantization/src/algorithms/transforms/random_rotation.rs` | `RandomRotation` / `preserves_norms` | 正交矩阵变换与保范数报告 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：DiskANN3 Rust workspace 上游，球形量化实现出处。
- [RabitQ 论文（arXiv:2409.09913）](https://arxiv.org/abs/2409.09913)：最大余弦格点量化与补偿距离的理论来源。
- [Hadamard 变换说明（Wikipedia）](https://en.wikipedia.org/wiki/Hadamard_transform)：`PaddingHadamard` / `DoubleHadamard` 所用的隐式矩阵结构。

## 与主核 / AI 的关系

球形量化给主核（多模态数据库内核 `engine/db/`）与 AI 工程带来的启示集中在五条。

1. **同一份数据可以拆成「方向 + 标量」两层存。** 主核的向量索引若只用于排序召回，可以把幅度抽成单独的窄列，方向进位码；这与索引键与堆表分离是同一思路——「用于找的数据」和「用于算的数据」允许不同精度。

2. **模型参数必须和码一起版本化。** `shift` 与 `transform` 缺一不可，序列化时一起落盘。主核的索引页若引用自定义算子或量化模型，也必须把模型标识写进元数据并检查版本，否则重建出来的距离不可信。

3. **把动态范围问题前置到训练期。** `pre_scale` 与 `ReciprocalMeanNorm` 用一次缩放换掉 f16 溢出风险。agent 系统给 embeddings 做量化前，同样该先统计范数分布并固化缩放，而不是在查询期补救。

4. **一层动态分派是可控复杂度。** `iface` 用一层间接吃掉位数、布局、度量、架构四维组合。主核的执行器若支持多种索引算子，也应当把分派集中在一个构造点，而不是散落在每个调用点。

5. **已知边界要写进兼容性表。** 1 位不支持标量查询、子采样不保范数、余弦忽略预缩放——这些都以表格或注释留在源码里。主核靠系统视图回答「当前状态如何」，DiskANN 靠类型系统与源码注释回答「哪组参数合法」；agent 平台两者都需要：既能查询当前配置来源，也能在编译期挡住非法组合。
