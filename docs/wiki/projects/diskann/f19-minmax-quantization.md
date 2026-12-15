---
project: diskann
feature: minmax-quantization
title: MinMax 量化：逐向量自算最小最大值，无需训练的流式压缩
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/minmax/mod.rs
    symbols: [MinMaxQuantizer, MinMaxCompensation, MinMaxIP, MinMaxL2Squared, MinMaxCosine, MinMaxCosineNormalized]
  - path: diskann-quantization/src/minmax/quantizer.rs
    symbols: [MinMaxQuantizer, new, get_range, compress, grid_scale, L2Loss, DeserializationError]
  - path: diskann-quantization/src/minmax/vectors.rs
    symbols: [MinMaxCompensation, Coefficients, compensate_inner_product, Data, FullQueryMeta, decompress_into]
  - path: diskann-quantization/src/minmax/recompress.rs
    symbols: [Recompressor, RecompressError, grid_scale]
  - path: diskann-quantization/src/scalar/mod.rs
    symbols: [bit_scale, inverse_bit_scale]
  - path: diskann-quantization/src/algorithms/transforms/mod.rs
    symbols: [Transform, TransformKind, NullTransform]
---

# MinMax 量化：逐向量自算最小最大值，无需训练的流式压缩

## 先讲个场景

标量量化 f13 要先扫一遍训练数据，逐维算出均值、方差与缩放步长，把这套参数固化进 `ScalarQuantizer` 才能压缩新向量。这在数据集稳定时没问题，但流式建库场景里，数据是一条一条涌进来的——你还没看完样本，第一条就已经要落盘了；更麻烦的是分布可能随时间漂移，上个月训练出的步长放到今天已经失准。MinMax 量化给出的答案是：**每条向量自己算自己的最小值和最大值**，用这两个数当场定缩放与平移，不需要任何跨样本的统计量。

DiskANN 的实现叫 `MinMaxQuantizer`，它只持有两个字段：一个可选的保距 `Transform`（常用 `NullTransform` 直接透传），一个正的 `grid_scale`（网格缩放系数，源码建议 0.8 到 1）。压缩一条向量时，它先把向量过一遍变换，再按公式 `code = round((x - s) / inverse_scale)` 把值映射到 `[0, 2^NBITS-1]` 的无符号区间，`s` 与 `inverse_scale` 由这条向量自己的 min/max 算出；同时把 `a`（等于 `inverse_scale`）、`b`（等于 `min`）、`n`（缩放后的码和）、`norm_squared`（重建范数平方）写进 `MinMaxCompensation` 元数据。距离函子用这些补偿项直接从码算内积与平方距离。

这一页要讲清楚三件事：逐向量 min/max 怎么算出缩放区间、1 位为什么要用「均值上下两组」代替真正的 min/max、以及这种免训练的设计在分布漂移下为什么稳。

<figure class="wiki-viz" data-viz="diskann-minmax-scale-diff" data-kind="state-diff" data-title="全局缩放与逐向量缩放在同一向量上的编码差异"></figure>

## 一句话职责

`MinMaxQuantizer` 不训练：每条向量独立用 `get_range` 从自身 min/max 算出 `s=c`（经 `grid_scale` 缩放），按 `bit_scale::<NBITS>()` 量化到无符号码，并把 `a/b/n/norm_squared/dim` 存进 `MinMaxCompensation`；`MinMaxIP` / `MinMaxL2Squared` / `MinMaxCosine` / `MinMaxCosineNormalized` 用补偿项直接在码上算距离。

## 机制是什么

### 与标量量化的本质差别

f13 的 `ScalarQuantizer` 拿着训练期算出的 `scale` 与 `shift`，对所有向量用同一组参数——这是全局缩放。MinMax 的 `MinMaxQuantizer` 没有 `train` 方法，只有 `new(transform, grid_scale)`。对每条输入向量，它都重新算一遍 min 与 max，因此 `s` 与 `c` 是逐向量变化的。模块文档明确点出：这种编码类似标量量化，但因为 `s` 和 `c` 都是逐向量算的，可以用在**流式场景**，这是它与标量量化「本质不同」的地方。换来的是每条向量都要多存一份 20 字节的元数据，代价是码长之外的固定开销。

### min/max 怎么变成缩放参数

对 NBITS > 1，`get_range` 用 `f32::NAN` 作为初值做 `min`/`max` 折叠（因为 `core::f32::min` 遇到 NaN 会返回另一个值），扫出 `min` 与 `max`；再算半宽 `width = (max-min)/2`、中点 `mid = min+width`，最后返回 `mid ± width * grid_scale`。源码给出的等价写法是 `s = m - w*g`、`c = 2*w*g`，其中 `m=(max+min)/2`、`w=(max-min)/2`、`g` 是 `grid_scale`。`grid_scale` 小于 1 会把区间收窄一点，让极值向量被 clamp 到边界码，从而对离群值更鲁棒。压缩时实际用的 `inverse_scale = max(1e-8, max-min) / bit_scale::<NBITS>()`——那个 1e-8 下限是专门防止「全同值向量」除零成 NaN。

### 1 位路径为什么不用真正的 min/max

NBITS = 1 时，如果直接取 min/max，一个极端离群点就会把整个缩放区间拉宽，其余分量全被压成同一码。源码为此做了特殊处理：先算向量均值 `mean`，把小于 `mean` 的分量归到一组、大于等于的归到另一组，分别求平均，再取 `min = min(低组均值, mean)`、`max = max(高组均值, mean)`。这样离群值被平均值稀释，只有真正「整体偏高」的向量才会把区间推高。随后仍走统一的 `mid ± width*grid_scale` 收口。这一个分支是 MinMax 1 位量化能扛住离群值的结构性原因。

### 量化公式与重建公式

模块文档给出编码 `X' = round((X - s) * (2^n - 1) / c).clamp(0, 2^n - 1)`，解码 `X = X' * c/(2^n - 1) + s`。在代码里 `c` 被吸收进 `inverse_scale`（即 `a`），`s` 就是 `b`，于是重建简化成 `x = code * a + b`。`bit_scale::<NBITS>()` 返回 `2^NBITS - 1`（例如 8 位是 255，4 位是 15），`inverse_bit_scale` 是它的倒数。`compress` 循环里先算 `code = ((v - min)/inverse_scale).clamp(domain_min, domain_max).round()`，再算重建值 `v_r = code * inverse_scale + min`，用它累加 `norm_squared` 与 `loss = (v_r - v)²`。返回的 `L2Loss` 就是本次量化的均方误差估计，调用方可以据此判断压缩质量——这是其它量化器少见的「自报误差」能力。

### 补偿项怎么把码还原成距离

`MinMaxCompensation` 有五个 f32 字段：`dim`（逻辑维度）、`b`（shift）、`n`（缩放后的码和）、`a`（缩放系数）、`norm_squared`（重建向量范数平方）。`Coefficients<T>` 把 `a/b/n` 抽出来，`compensate_inner_product` 用公式 `((a_x·a_y)·dot + n_x·b_y) + n_y·b_x + (b_x·b_y)·dim` 把码上的整数点积还原为原始向量的内积——`n` 在这里充当「码和」的角色，避免每次重扫一遍码。`MinMaxL2Squared` 复用内积结果，用 `|X|² + |Y|² - 2⟨X,Y⟩` 展开；`MinMaxCosine` 与 `MinMaxCosineNormalized` 再套一层归一化。距离函子通过 `AsFunctor` trait 从 quantizer 取得，是零状态的 unit struct。

## 数据结构长什么样

### quantizer 只有两个字段

<figure class="wiki-viz" data-viz="diskann-minmax-comp-struct" data-kind="struct-layout" data-title="MinMax 压缩码与 20 字节补偿元数据的字段排布"></figure>

| 字段 | 类型 | 作用 |
|---|---|---|
| `transform` | `Transform<GlobalAllocator>` | 可选的保距预变换，常用 `NullTransform` |
| `grid_scale` | `Positive<f32>` | 把 min/max 区间按 0.8–1 收窄，抗离群 |

构造入口 `new(transform, grid_scale)` 不校验数据、不分配码本；`dim()` 与 `output_dim()` 分别返回变换前后的维度——输出维可能不同，压缩缓冲要按 `output_dim()` 分配。开启 `flatbuffers` 时 `serialize` 把变换与 `grid_scale` 一起落盘，`try_deserialize` 读回并检查 `grid_scale` 为正（否则 `GridScaleNotPositive`），并检查 flatbuffer 文件标识符。这意味着序列化后的 quantizer 仍然只是「变换 + 一个标量」，不含任何训练统计量。

### 一条码：NBITS 位/维 + 20 字节元数据

`Data<NBITS>` / `DataRef<'a, NBITS>` / `DataMutRef<'a, NBITS>` 是 `meta::Vector` 的三个形态，底层是 `Unsigned` + `Dense` 排列的位片，每维 NBITS 位。元数据 `MinMaxCompensation` 是 `#[repr(C)]` + `Pod` 的 20 字节结构（5 个 f32）：`dim: u32` 占 4 字节，`b/n/a/norm_squared` 各 4 字节。源码专门定义 `META_BYTES = size_of::<MinMaxCompensation>()` 并注释「will be 5×4 = 20 bytes」。`read_dimension(bytes)` 只解析前 4 字节就能拿到维度，用于在反序列化时不做完整解码就判断缓冲是否合法；长度不足 20 字节报 `MetaParseError::NotCanonical(size)`。

### 全精度查询的元数据

`FullQueryMeta` 与球形量化的同名结构不同，只有 `sum` 与 `norm_squared` 两个 f32。`compress_into` 到 `FullQueryMut` 的路径只做变换不做量化，写完向量后累加 `norm_squared = Σx²` 与 `sum = Σx`。文档给出的内积公式是 `⟨ax·X' + bx, Y⟩ = ax·⟨X',Y⟩ + bx·ΣY`——整数-浮点点积加上常量偏移项，平方距离公式同理复用。因为查询侧不做量化，它不需要 `a/b/n`，只需要原向量的和用于补偿数据侧的非零 `b`。

从类型别名看，`FullQuery<A>` 是 `slice::PolySlice<f32, FullQueryMeta, A>`，把 f32 数据缓冲与元数据绑在一起；`FullQueryRef<'a>` 与 `FullQueryMut<'a>` 是对应的借用视图 `slice::SliceRef` / `slice::SliceMut`。这与数据侧 `Data<NBITS>` 用 `meta::Vector`（位片 + 元数据）形成对照：查询保留全精度浮点缓冲，数据走 Dense 位片，两者通过各自的元数据在同一套距离公式里相遇。`decompress_into(&mut [f32])` 提供反向通道，按 `x = code * a + b` 把码还原成 f32，长度不符返回 `DecompressError::LengthMismatch(src, dst)`——这是调试与导出时用的入口，正常距离计算不会走它。

### 重压缩：码可以在不同位数间降级

`minmax::recompress` 提供 `Recompressor`，把已在 N 位码搬成 M 位码（N > M）。它同样只持一个 `grid_scale`：1.0 保留原重建区间，小于 1 收窄区间（更多分辨率给内部值、极值被裁剪），大于 1 放宽区间（步长更粗但不裁剪）。当前只支持 8→4、8→2、4→2 三种转换，维度不符返回 `RecompressError::DimensionMismatch`。这条路径说明 MinMax 的「每条向量自描述」元数据还能在位数降级时复用——不需要原始数据就能重定标，这对流式索引的分层存储很有用。

### 多向量扩展

`minmax::multi` 模块提供 `MinMaxMeta<NBITS>`、`MinMaxKernel`、`MinMaxKernelFactory`、`MinMaxMaxSim` 与 `build_minmax_max_sim`，把同一套逐向量量化扩展到多向量表示（用于 ColBERT 风格的 MaxSim / Chamfer 距离）。模块文档示例里，查询与文档各自是一批向量，用 `Mat<MinMaxMeta<NBITS>>` 存量化结果，`MaxSim::new(&mut scores).evaluate(...)` 逐查询向量算与所有文档向量的最大相似度。这部分复用同一 quantizer，只是把「一条向量」换成「一批向量」的批处理。

## 怎么实现的

### 第一步：构造 quantizer，不需要 train

`MinMaxQuantizer::new(transform, grid_scale)` 只是把两个字段存下来。没有训练方法、没有码本、没有全局统计量——这是它与 f13 SQ 与 f15 PQ 最大的结构差异。对调用方而言，这意味着可以在收到第一条向量之前就构造好 quantizer，真正做到流式写入。

### 第二步：变换输入向量

`compress::<NBITS, T>` 先把输入 `from`（任意 `Copy + Into<f32>` 类型，可以是 f32/i8/u8）收集成 `Vec<f32>`，再调 `transform.transform_into(&mut vec, &from_f32, ScopedAllocator::global())`。常用 `Transform::Null(NullTransform::new(dim))` 直接拷贝，也可以用 `DoubleHadamard` 等保距变换均衡各维误差。变换后维度是 `output_dim()`，后续 min/max 与编码都基于变换后的向量。

### 第三步：逐向量算区间 get_range

`get_range::<NBITS>(&vec)` 按位数分支：1 位走「均值上下两组平均」，多位走 NaN 初值的 min/max 折叠。然后统一算 `width = (max-min)/2`、`mid = min+width`，返回 `(mid - width*grid_scale, mid + width*grid_scale)`。这两个返回值直接成为压缩循环里的 `min` 与 `max`。注意这里的 `grid_scale` 是可配置的正数，源码注释说一般 0.8 到 1 效果不错——它让区间略窄于真实极值，牺牲一点极值精度换离群鲁棒性。

### 第四步：量化并累加误差

`inverse_scale = max(max-min, 1e-8) / bit_scale::<NBITS>()`。循环里对每个分量算 `code`，clamp 到 `Unsigned` 域后用 `set_unchecked(i, code as u8)` 写进位片；同时算重建值 `v_r`，累加 `norm_squared += v_r²`、`code_sum += code`、`loss += (v_r-v)²`。循环末尾若发现任何 NaN 返回 `InputContainsNaN`，否则把 `loss` 包成 `L2Loss::Zero` 或 `L2Loss::Positive` 返回。`code_sum` 随后乘 `inverse_scale` 变成元数据里的 `n`。

### 第五步：写补偿元数据

`MinMaxCompensation { dim: output_dim as u32, b: min, a: inverse_scale, n: inverse_scale * code_sum, norm_squared }` 一次写进 `into.set_meta(meta)`。这五个值让距离函子无需访问原向量就能还原内积与范数：`a` 是缩放、`b` 是平移、`n` 是码和（省去重扫）、`norm_squared` 直接给 |X|²、`dim` 给常数项的维数。

### 第六步：全精度查询路径

对 `FullQueryMut` 的 `compress_into` 不做量化：检查尺寸、把输入转成 f32、检测 NaN、调同一 `transform.transform_into`，然后写 `FullQueryMeta { norm_squared, sum }`。因此查询可以是全精度的，数据是量化的——距离公式里那一项 `bx·ΣY` 正好用查询的 `sum` 补上数据侧的平移常量。benchmark 的 `MinMaxQuery` 枚举还允许 `SameAsData`、`FullPrecision`、`EightBit` 三种查询布局，其中 `EightBit` 用 8 位量化查询对低位数据，属于「查询也量化」的选项。

### 第七步：距离函子怎么消费补偿项

四个距离函子都是 unit struct，通过 `impl_functor!` 宏从 quantizer 拿到。`MinMaxIP` 取两侧的 `Coefficients`，把码上的整数点积 `dot` 交给 `compensate_inner_product` 还原成浮点内积；`MinMaxL2Squared` 用两侧 `norm_squared` 与还原的内积算平方距离；`MinMaxCosine` 与 `MinMaxCosineNormalized` 在内积基础上做范数归一化，后者假设原向量已归一化。由于所有补偿项都在元数据里，距离计算只访问码与元数据，不碰原向量。

### 第八步：1 位分支的离群保护

1 位 `get_range` 的两组平均实现值得单独看：`min += m*x; min_count += m; max += (1-m)*x; max_count += 1-m`，其中 `m = (x < mean) as u8`。若所有值都小于 `mean`（不可能，因为 `mean` 是它们的均值）或都大于，分母为零会得到 NaN，因此最后用 `.min(mean)` / `.max(mean)` 兜底，保证区间至少包含均值。这一步确保 `inverse_scale` 不会退化成零或 NaN。

### 第九步：序列化把状态压到最小

`serialize` 只写 `transform` 与 `grid_scale`，`try_deserialize` 读回后检查标识符、`grid_scale` 正性与 flatbuffer 合法性。与球形量化要存整份变换矩阵不同，MinMax 的 quantizer 状态极小——这呼应了「无需训练」的主题：没有训出来的参数，自然没多少东西要持久化。每条向量自己的 `MinMaxCompensation` 才是真正的「模型」，它随向量一起存。

<figure class="wiki-viz" data-viz="diskann-minmax-write-step" data-kind="step-machine" data-title="写入一条向量时算最值、定标、编码与写元数据的推进"></figure>

## 一次操作里数据怎么变

下面把「一条向量从全精度到落盘、再到被查询命中」的完整数据流逐阶段列出。

| 阶段 | 输入 | 中间态 | 输出 |
|---|---|---|---|
| 构造 | transform + grid_scale | 无 | `MinMaxQuantizer`（两个字段） |
| 变换 | 原始向量 | `Vec<f32>`（变换后） | 同维或变维的浮点向量 |
| 定标 | 变换后向量 | `min/max/mid/width` | `(min, max)` 区间 |
| 量化 | 区间 + 每维值 | `code`、`v_r`、`loss` | NBITS 码 + 累加器 |
| 落盘 | 累加器 | `code_sum × inverse_scale` | `MinMaxCompensation`（20B） |
| 查询 | 全精度查询 | 变换后 `sum/norm_squared` | `FullQueryMeta` |
| 距离 | 两侧码与元数据 | 码上整数点积 | 浮点内积 / 平方距离 |

构造阶段没有任何训练动作，quantizer 可以在系统启动时就准备好。变换阶段把输入搬到适合量化的坐标系——用 `NullTransform` 时就是原样拷贝，用 Hadamard 类变换时则把能量摊匀，让逐向量 min/max 更有代表性。

定标与量化阶段是每条向量都要跑的热路径：`get_range` 扫一遍向量拿 min/max，再扫一遍算码与重建值，两遍扫描都是 O(dim)。`inverse_scale` 的 1e-8 下限与 `code` 的 clamp 保证即使向量全同值或含极端离群点也不会产生 NaN。返回的 `L2Loss` 让调用方能在写入时监控压缩误差——流式为数据管线里，这是比「训练后统一评估」更及时的反馈。

查询与距离阶段的关键在于两侧信息的分工：数据侧带着 `a/b/n/norm_squared`，查询侧带着 `sum/norm_squared`。整数点积在码上算，`compensate_inner_product` 把它还原成浮点内积，平方距离再用数据侧的 `norm_squared` 展开。整个过程不重建向量，因此查询只用到码与两份定长元数据——这正是「压缩后直接在码上算距离」的收益。

额外的重压缩阶段发生在索引需要降精度时：`Recompressor::compress_into` 直接接受 `DataRef<'a, N>` 与 `DataMutRef<'b, M>`，不需要 f32 原向量。它读取源码的 `a/b` 元数据重建区间，按目标位数重算步长并写新码——整个过程仍是「码 + 元数据 → 新码 + 新元数据」的闭环。这让一条已经流式写入的 8 位向量可以在后续被降级成 4 位或 2 位，而无需回查原始数据。

### 一个 8 位例子

设某条 8 维向量变换后的值为 `[0.1, -0.5, 0.8, -0.2, 0.3, -0.7, 0.6, -0.1]`，min=-0.7、max=0.8，`grid_scale=1.0` 时区间就是 [-0.7, 0.8]，`width=0.75`、`mid=0.05`。8 位的 `bit_scale=255`，`inverse_scale = 1.5/255 ≈ 0.00588`。分量 0.8 的码是 `round((0.8+0.7)/0.00588)=255`，重建 `255×0.00588-0.7 ≈ 0.8`；分量 -0.7 的码是 0。元数据里 `b=-0.7`、`a≈0.00588`、`n=a×Σcode`、`norm_squared=Σv_r²`。另一条向量若压缩到 4 位，`bit_scale=15`，同样的区间下步长变成 0.1，码只有 0–15，误差更大但内存减半——这就是位数与精度的直接交易。

## 关键取舍

**免训练 vs 元数据开销。** MinMax 不需要扫全库，代价是每条向量多 20 字节元数据。对 8 位、768 维向量，码占 768 字节、元数据占 20 字节，尚可接受；对 1 位、128 维向量，码只有 16 字节，元数据反而更大——低维场景要仔细算这笔账。

**逐向量定标 vs 全局定标。** 逐向量 min/max 吃满每条向量自己的动态范围，对分布漂移天然免疫；但也意味着不同向量的码不可直接比较尺度，必须靠元数据里的 `a/b` 各自还原后再算距离。

**离群鲁棒 vs 精度。** `grid_scale` 把区间收窄、1 位用组内平均代替极值，都是拿极值精度换整体稳定。对极值本身承载语义的数据（如某些异常检测场景），这套设计会系统性低估离群点。

**查询也量化 vs 查询全精度。** benchmark 允许 `EightBit` 查询与 `SameAsData` 查询。全精度查询用 `sum` 补偿，最准；量化查询省内存但要额外元数据。这与球形量化的 `QueryLayout` 取舍同构。

## 边界与常见误解

**误解一：以为 MinMax 需要训练。** 不需要。quantizer 只有 `transform` 与 `grid_scale` 两个字段，`new` 之后可以直接压缩任意向量。

**误解二：以为 `grid_scale` 是量化步长。** 不是。它是把 `[min,max]` 区间收窄的比例因子，真正的步长是 `inverse_scale = max(max-min,1e-8)/bit_scale::<NBITS>()`，逐向量计算。

**误解三：以为 1 位也用真正的 min/max。** 不是。1 位用「均值以下组平均」与「均值以上组平均」来确定区间，专门防离群点拉宽范围。

**误解四：以为元数据里的 `n` 是范数。** 不是。`n = inverse_scale * code_sum` 是缩放后的码和，用于在补偿公式里代替重扫码；范数平方单独存在 `norm_squared` 字段里。

**误解五：以为全精度查询也要量化。** 不用。`FullQueryMut` 路径只做变换与写 `FullQueryMeta { sum, norm_squared }`，不写码。`SameAsData` / `EightBit` 才是量化查询。

**误解六：以为 `MinMaxCompensation` 会随度量变化。** 不会。它的五个字段是通用的；度量差异体现在选择 `MinMaxIP` / `MinMaxL2Squared` / `MinMaxCosine` 哪个距离函子，以及余弦归一化函子对原向量是否已归一化的假设。

**误解七：以为全同值向量会触发 NaN。** 不会。`inverse_scale` 有 `max(..., 1e-8)` 下限，`code` 再 clamp 到域内，这正是源码注释「ONLY possible if the vector is all the same value」那条防线。

**误解八：以为码一旦写入就不能改位数。** 可以。`Recompressor` 支持 8→4、8→2、4→2 的码到码降级，不用回查 f32 原向量；`grid_scale` 决定降级时区间是保持、收窄还是放宽。

**误解九：以为 20 字节元数据在所有场景都划算。** 不。对 1 位、低维向量，元数据可能比码本身还大；这类场景要么选球形量化那种把补偿项压进 f16 的方案，要么接受元数据开销换来的流式能力。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann-quantization/src/minmax/mod.rs` | `MinMaxQuantizer` / `MinMaxCompensation` / 四个距离函子 | 模块契约与流式定位 |
| `diskann-quantization/src/minmax/quantizer.rs` | `get_range` / `compress` / `grid_scale` | 逐向量定标与量化主循环 |
| `diskann-quantization/src/minmax/vectors.rs` | `MinMaxCompensation` / `Coefficients` / `decompress_into` | 元数据字段与距离补偿公式 |
| `diskann-quantization/src/minmax/recompress.rs` | `Recompressor` / `RecompressError` | 码到位数的降级压缩 |
| `diskann-quantization/src/scalar/mod.rs` | `bit_scale` / `inverse_bit_scale` | 无符号码域的缩放常数 |
| `diskann-quantization/src/algorithms/transforms/mod.rs` | `Transform` / `NullTransform` | 可选的保距预变换 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：DiskANN3 Rust workspace 上游，MinMax 量化实现出处。
- [Product Quantization 原始论文（Jégou et al., TPAMI 2011）](https://ieeexplore.ieee.org/document/5946605)：无监督向量量化的背景对照。
- [向量量化概念（Wikipedia）](https://en.wikipedia.org/wiki/Vector_quantization)：把浮点向量映射到有限码本的通用概念，可作 MinMax 与 PQ 的对照背景。

## 与主核 / AI 的关系

MinMax 量化给主核（多模态数据库内核 `engine/db/`）与 AI 工程带来的启示集中在五条。

1. **流式场景要避免跨样本统计。** MinMax 每条向量自带缩放参数，不需要全局训练。主核的在线写入路径若引入向量量化，也应当优先选「每条自描述」的编码，否则就得维护一份训练状态与版本——那会让流式插入变成批处理。

2. **把误差反馈做成返回值。** `compress` 返回 `L2Loss`，调用方写入时就能知道这条向量量化得多差。主核的索引维护与 agent 的知识写入都该有类似的「本次操作质量」回传，而不是只在离线评估时看召回。

3. **离群保护要写进编码分支。** 1 位走组内平均而不是真 min/max，是用代码结构表达对离群值的态度。agent 系统给 embeddings 做二值化或低比特量化时，同样要决定「离群点是信号还是噪声」，并把这个决定固化在编码路径里。

4. **元数据与码一起存。** `MinMaxCompensation` 随向量落盘，`read_dimension` 还能只读前 4 字节就解析维度。主核的索引页若存压缩表示，也应把「解释这份压缩所需的参数」放在同一页或紧邻位置，避免码与参数分离后无法还原。

5. **查询与数据可以不同精度。** benchmark 的 `EightBit` 查询对低位数据、全精度查询 `sum` 补偿，说明「写入侧与查询侧的解剖结构不必对称」。agent 的记忆检索可以把存储压到极低比特、查询保留较高精度，只要距离公式两侧都有足够的补偿项——这与主核「索引用于找、堆表用于用」的分层是同一思想。
