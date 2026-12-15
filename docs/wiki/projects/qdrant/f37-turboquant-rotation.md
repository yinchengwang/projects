---
project: qdrant
feature: turboquant-rotation
title: TurboQuant 旋转量化：随机旋转加标量码
page_type: feature
schema_version: 2
refs:
  - path: lib/quantization/src/turboquant/mod.rs
    symbols: [TQBits, TQMode, TQRotation, grid_max, bit_size, sample_size, EncodedQueryTQ, EncodedQueryTQData]
  - path: lib/quantization/src/turboquant/rotation.rs
    symbols: [HadamardRotation, PERMUTATION_SEEDS, N_PERMUTATIONS, apply, apply_inverse, wht_and_gather_rounds, in_place_walsh_hadamard_transform]
  - path: lib/quantization/src/turboquant/quantization.rs
    symbols: [TurboQuantizer, ErrorCorrection, AngularCorrection, preprocess_into, quantize, quantize_impl, finish_quantize, score_symmetric, precompute_query, score_precomputed, stored_query]
  - path: lib/quantization/src/encoded_vectors_tq.rs
    symbols: [EncodedVectorsTQ, Metadata, TurboParameters, encode, get_quantized_vector_size, ErrorCorrectionMetadata]
  - path: lib/segment/src/types.rs
    symbols: [TurboQuantBitSize, TurboQuantQuantizationConfig, TurboQuantization, memory_placement]
  - path: lib/segment/src/vector_storage/quantized/quantized_vectors/turbo/create.rs
    symbols: [create_turbo]
---

# TurboQuant 旋转量化：随机旋转加标量码

## 先讲个场景

你有一个高维向量集合，想把它压到每位一到四个比特，又不想像乘积量化那样为每个子段训一本码本。问题在于：真实嵌入的能量往往集中在少数几个维度上——某些维的值域是另一些维的 100 倍。如果直接逐维量化，宽值域的维度吃掉全部精度预算，窄值域的维度全被压成同一个码，重构误差被少数"尖峰维度"主导。TurboQuant 的做法是先做一次**随机正交旋转**把能量摊匀：固定的三组随机置换交错 Walsh–Hadamard 变换，把集中在前几维的能量撒到全部坐标上，再逐坐标量化。旋转后的坐标近似服从标准正态分布，于是可以用一套通用的 Lloyd–Max 码本（1/1.5/2/4 位）或均匀格（8/16 位）逐维编码。

这里有一个顺序上不能换的事实：**旋转必须在量化之前完成**。`preprocess_into` 先把向量补零到 `padded_dim`、旋转、再按 `sqrt(padded_dim)/length` 重定标，让每坐标方差约为 1，然后才进 `quantize_impl`。源码测试 `hadamard_reduces_distortion` 用一组"前 5 维放大 100 倍、其余维 0.01 倍"的畸形向量验证：旋转前各维标准差的最大/最小比超过 1000，旋转后降到原来的 0.2% 以下。这个测试就是"能量摊匀"的量化证据，不是口号。

第二个容易踩的坑是位宽的"两副面孔"：量化内核的 `TQBits` 有六个变体（1、1.5、2、4、8、16 位），但集合配置暴露的 `TurboQuantBitSize` 只有五个（1、1.5、2、4、8），**没有 16 位**。16 位只存在于 TQ-as-datatype 的内部路径。把"配置支持 16 位"写进文档会与 segment API 不符。这一页从旋转的构造出发，一路拆到逐坐标量化、TQ+ 误差校正、查询打分与 SIMD 分派。

<figure class="wiki-viz" data-viz="qdrant-tq-rotate-quantize-layers" data-kind="layer-graph" data-title="先旋转后量化的两级分层：能量摊匀必须在编码前完成"></figure>

## 一句话职责

`TurboQuantizer` 把向量零填充、用固定随机置换加 Walsh–Hadamard 变换旋转并重定标到每坐标方差约 1，再按 `TQBits` 逐坐标用 Lloyd–Max 码本或均匀格量化；`TQMode::Plus` 先用采样分位数拟合每坐标 `shift`/`scale` 做误差校正，打分走对称或非对称两条路径，并按 CPU 特性分派 SSE/AVX2/AVX-512/NEON 内核。

## 机制是什么

### 它解决什么

**第一，用旋转摊匀能量。** `HadamardRotation` 在构造时把三组固定种子的随机置换具体化成索引映射表（`forward_maps`/`backward_maps`），`apply` 对每轮做"置换 gather + 归一化 WHT"。Walsh–Hadamard 变换是自反的正交变换，能把少数维的尖峰能量散射到全部坐标；置换让散射模式对不同输入足够随机。热路径用物化的索引表代替每次重放 Fisher–Yates 洗牌，输出与测试用的重放 oracle 逐位一致。

**第二，用一套通用码本替代逐段训练。** 旋转后坐标近似 N(0,1)，`TQBits` 中 1/1.5/2/4 位对应预计算的 Lloyd–Max 码本，源码注释给出 8/16 位走"每向量 scale 的均匀格"而非码本。这省掉了乘积量化那种逐子段 k-means 训练：码本是固定常量，量化只是"查边界、取下标、打包"。

**第三，用 TQ+ 预扫校正各坐标偏移。** 真实数据旋转后并非完美正态，某些坐标的分布会偏斜或后重尾。`TQMode::Plus` 先用采样向量跑一个流式预扫，用 P-square 估计器估每坐标分位数，推出 `shift` 与 `scale`，把坐标拉回码本设计区间再量化。注释给了各码宽的采样数：1/1.5 位用 2048、2 位用 4096、4/8/16 位用 8192——按锚点分位数的方差选 R，让绝对误差大致持平。

### 它不解决什么

- **不是无损压缩。** 逐坐标量化必然有舍入误差；旋转只让误差在各维间分布得更均匀，不消除误差。
- **旋转参数不可变。** `PERMUTATION_SEEDS` 与 `TQRotation` 的选择都写进码的语义：源码用大写警告"改动会让已有量化向量静默损坏"。换旋转方式必须重写全部码。
- **旋转不是任意角度矩阵。** 它是"置换 + Walsh–Hadamard + 归一化"，要求维度是 2 的幂分块（`in_place_walsh_hadamard_transform` 断言 `n.is_power_of_two()`），非 2 的幂维度按 `compute_chunk_sizes` 拆成若干 2 的幂块处理。
- **TQ+ 不为所有模式所用。** 8/16 位均匀格不支持 TQ+（`grid_max().is_some()` 与 error_correction 同时存在会报错）；Normal 模式根本不做预扫。
- **对称与不对称查询是两条路径。** `precompute_query` 产出 `Asymmetric` 查询，`stored_query` 产出 `Stored` 查询，两者打分公式不同，不能混用。
- **16 位不在集合配置里。** `TurboQuantBitSize` 只有五档；`TQBits::Bits16` 服务于内核与 TQ-as-datatype，用户建集合选不到。

### 上下游是谁

- **上游**：`TurboQuantQuantizationConfig` 提供 `bits`/`memory` 与废弃的 `always_ram`；`create_turbo` 把配置转成 `TQBits`、`TQMode`，并按 `TQRotation` 与 `input_already_rotated` 调用 `EncodedVectorsTQ::encode`。
- **下游**：`QuantizedVectorStorage` 的 `TQRam`/`TQMmap`/`TQChunkedMmap` 三支存码；`EncodedQueryTQ` 供打分，`score_precomputed` 走非对称路径、`score_symmetric` 走对称路径。
- **邻居**：L1 距离的非对称打分要反旋转并反量化向量（`AsymmetricQueryTQ` 保留原始查询的预旋转副本）；TQ-as-datatype 存储把向量以"已旋转"形态持久化，重编码时 `input_already_rotated=true` 跳过旋转。

## 数据结构长什么样

### 位宽：TQBits 与两副面孔

`TQBits` 有 `Bits8`、`Bits16`、`Bits4`、`Bits2`、`Bits1_5`、`Bits1` 六个变体。`grid_max()` 对 8 位返回 127.0、16 位返回 32767.0，其余返回 `None`——这正是"均匀格 vs 码本"的分界。`bit_size()` 把 1.5 位实现成 1 位加 1.5 倍维度填充：`Bits1_5` 与 `Bits1` 都返回 1，额外精度来自旋转进 x1.5 的零填充区。`sample_size()` 按码本锚点分位数选预扫样本数：1/1.5 位 2048、2 位 4096、4/8/16 位 8192。集合侧 `TurboQuantBitSize` 只暴露 `Bits1`/`Bits1_5`/`Bits2`/`Bits4`/`Bits8` 五档，默认 `Bits4`——注意没有 16 位。

### 旋转器：HadamardRotation

`HadamardRotation` 持有 `forward_maps` 与 `backward_maps` 两个 `[Vec<u32>; 3]`——三组随机置换的正反索引映射，以及原始 `dim`。`PERMUTATION_SEEDS` 是三个写死的 u64 种子，`N_PERMUTATIONS = 3`。构造时 `new_one_way` 生成置换、把 `0..dim` 打乱成 forward map，再逐位置反转得到 backward map。`apply(x)` 断言长度等于 `dim` 后调 `wht_and_gather_rounds`，`apply_inverse(y)` 用反向映射并 `.rev()` 逆序回放。测试用的 `random_vector_rotation` 每次重放 Fisher–Yates，作为独立 oracle 校验物化映射逐位一致。

### 量化器：TurboQuantizer

`TurboQuantizer` 聚合 `rotation`、`bits`、`mode`、`distance`、`padded_dim`、`error_correction`、`folded_factors`、`angular` 八个字段。`folded_factors` 仅 TQ+ 的 2/4 位在分块内核下启用，`angular` 仅 TQ+ 的 1/1.5 位在 Euclid 距离下启用——两者都是"特定位宽 × 特定模式 × 特定距离"的窄路径。`new` 里有两个 `debug_assert`：1.5 位必须配 `TQRotation::Padded`（否则一半码位空转），均匀格不能配误差校正（revert 看不到每向量 scale）。

### 误差校正：ErrorCorrection 与它的派生量

`ErrorCorrection` 存 `shift` 与 `scale` 两个向量，以及三个派生缓存：`d_prime_q15`（`D'_i = 1/scale_i` 的 Q15 定点）、`q15_scale`（全局定标因子）、`mm_const`（`Σ shift²`）。注释明确 `d_prime_q15` 与 `mm_const` 都是 `scale`/`shift` 的派生，不单独持久化——落盘只写 `shift`/`scale`，加载时重算，保持"单一事实源"。`apply` 把坐标 `x → (x + shift) · scale`，即 `(x − M)/D'`，其中 `M = −shift`、`D' = 1/scale`；`revert` 是精确逆。

### 查询与元数据

`EncodedQueryTQ` 是 `Asymmetric`（待搜索查询，旋转量化后配 `l2_norm` 与 TQ+ 的 `ec_correction`）与 `Stored`（库内向量当查询，含码、extra、可选的 fold 结果）两态。`EncodedQueryTQData` 按位宽分七个变体，每个包裹对应位宽的 SIMD 预计算；1 位在 TQ+ 下还有 `Bits1Wide`（16 位查询避免 8 位下界舍入噪声压过信号）。`Metadata` 存 `vector_parameters`、`bits`、`mode`、`error_correction`（仅 shift/scale）、`rotation`（默认 `Padded`），加载时校验 shift/scale 长度等于 `padded_dim`，防止截断的元数据被误读。

### padded_dim 与码长从哪来

`TurboQuantizer::padded_dim(dim, bits)` 决定缓冲长度：普通位宽就是原维度，1.5 位则补到 1.5 倍——额外精度正是靠这段 padding 承载。`get_quantized_vector_size(vector_parameters, bits, mode)` 是段侧与量化库共用的唯一码长来源：create、load、只读打开三条路径都调它，保证三方对每条记录的字节数不会分歧。`layout()` 据此构造内存布局，存储后端按它预留空间；`validate_storage_vector_size` 在加载时校验码文件每条记录长度与它一致，让打分热路径不必逐次查边界。这与 BQ、PQ 的做法同构——先把尺寸不变式集中到一处，再让热路径放心地按固定步长读码。

### 码本从 Lloyd–Max 迭代求出

1/1.5/2/4 位的码本不是手填常量，而是 `solve_lloyd_max(d, bits)` 迭代出来的：`d` 维正态分布下反复把样本按最近中心归簇、再更新中心，直到最大位移小于收敛阈值 `TOL`，然后固化成硬编码的 `centroids`。`TQBits::get_centroids()` 返回这份静态切片，`quantize` 用 `partition_point` 在有序边界上二分定位码下标。源码还有测试用 `solve_lloyd_max` 重算结果、逐位比对硬编码常量，防止码本被手改坏——这条测试把"固定码本"从约定变成可验证的不变式。最外层中心幅值 `c_outer` 同时是 TQ+ 分位数锚点的依据：码本设计与误差校正用的是同一个尺度。

<figure class="wiki-viz" data-viz="qdrant-tq-encode-pipeline-steps" data-kind="step-machine" data-title="向量经旋转矩阵再逐维取码：补零、旋转、重定标、量化、打包"></figure>

## 怎么实现的

### 第一步：建段时解析配置与旋转形态

`create_turbo` 是段侧入口。`convert_tq_bits(turbo_config.bits.unwrap_or_default())` 把五档配置枚举转成内核 `TQBits`（默认 Bits4），`tq_mode(bits)` 决定 Normal 还是 Plus。`get_quantized_vector_size(vector_parameters, bits, mode)` 按位宽与模式算出每条记录长度。旋转形态由参数 `rotation: TQRotation` 传入——普通建段用 `Padded`，重编码 TQ-as-datatype 时用 `Unpadded`；`input_already_rotated` 告诉编码阶段是否跳过旋转。后端按 `(in_ram, storage_type)` 三分支：`Mutable` 走 `TQChunkedMmap`，不可变且内存走 `TQRam`，不可变且冷存储走 `TQMmap`。

### 第二步：构造旋转器，物化三组置换映射

`HadamardRotation::new(rotation_dim)` 先断言维度能塞进 u32（映射元素类型是 u32，更大维度会静默回绕）。它对三组 `PERMUTATION_SEEDS` 各跑一次 `Permutation::new_one_way(seed, dim)`，把 `0..dim` 打乱得到 forward map，再反转出 backward map。源码强调物化映射是为了替换"每元素一次 LCG 步进加一次 64 位取模"的序列重放——旋转是编码与解码热路径，逐次重放洗牌太贵。构造期一次性付费，热路径只做扁平 gather。

### 第三步：理解旋转的合成顺序

`apply(x)` 调 `wht_and_gather_rounds(x, forward_maps.iter())`。这个函数先在 x 上做一次归一化 WHT，然后逐组映射做"gather 到 scratch + 再 WHT"，用 `std::mem::swap` 在 x 与 scratch 之间乒乓，避免每轮全量拷贝；奇数轮结束后把活数据拷回 x。所以一次旋转是"WHT → 置换 → WHT → 置换 → WHT → 置换 → WHT"的多轮复合（具体实现按分块做 `wht_normalized_chunks`）。`apply_inverse` 用 backward map 且 `.rev()` 逆序回放并做逆 WHT，注释保证与 `apply` 互逆。WHT 本身自反：`in_place_walsh_hadamard_transform` 调用两次恢复原数据（差一个缩放因子），缩放由外部归一化负责。

### 第四步：非 2 的幂维度按块处理

WHT 要求长度是 2 的幂，`in_place_walsh_hadamard_transform` 有 `debug_assert!(n.is_power_of_two())`。`compute_chunk_sizes` 把任意维度拆成若干 2 的幂块，`simd::hadamard::wht_dispatch_scaled` 按块分派 SSE/AVX2 内核。测试覆盖了 5、50、100、101、300、384、512、1024、1025、1536 等维度，验证非 2 的幂也能正确摊匀能量。这一层让"随机旋转"不局限于理想的 2 的幂向量维度。

### 第五步：补零、旋转、长度重定标

`preprocess_into(vec, buf, rotate)` 先把输入 f32 转成 f64 写进 `buf` 头部、尾部补零到 `padded_dim`。若 `rotate` 为真，只对 `buf[..rotation.dim()]` 施加旋转：Padded 模式转满 `padded_dim`（零填充也被卷进旋转，1.5 位的额外精度正是来自这里），Unpadded 模式只转原始 `dim`、零填充保持为零。然后 `compute_l2_length` 取旋转后长度，`length_scale = sqrt(padded_dim)/length` 把每坐标方差拉到约 1。零长度输入被特别保护：`0 · ∞ = NaN` 会污染打包（NaN 过不了 `partition_point`）与 TQ+ 的 Welford 统计，所以长度非正时直接跳过重定标。

### 第六步：Normal 模式直接逐坐标量化

`quantize_impl` 先跑 `preprocess_into`，然后在无误差校正、位宽有 `GridWidth`、CPU 有对应 `GridSimd` 时走 `finish_grid_simd`（8/16 位均匀格的快速路径），否则 `finish_quantize`。Normal 模式没有 `shift`/`scale`：码本宽度用 Lloyd–Max 边界把每坐标值映射成码，均匀格宽度用每向量自己的最大幅值算 `grid_scale = grid_max / abs_max` 把值缩到 `[−g, g]` 再量化。`scale` 在这里恒为 1.0，因为重定标已在 `preprocess_into` 完成。

### 第七步：TQ+ 的流式分位数预扫

Plus 模式多一道预扫。`encode` 先构造一个无误差校正的 `pre_quantizer`，算出 `padded_dim`；取最外层码本中心幅值 `c_outer`，用 `std_normal_cdf` 得到锚点概率 `p_outer`，再换算成对称区间分位参数 `2·p_outer − 1`（钳到 0.99999）。随后 `find_quantile_interval_per_coordinate_with_preprocess` 对校准集做流式预扫：均匀采样 `bits.sample_size()` 条，跑旋转 + 重定标 + f64→f32，把值直接推进每坐标的 P-square 估计器。源码强调无 reservoir、无中间 `Vec<Vec<f32>>`，只有一个固定大小批缓冲——`padded_dim = 1536` 时约 192–400 KB，与采样数 R 无关，墙钟时间近似线性于 R。

### 第八步：从分位数拟合 shift 与 scale

对每坐标估出的区间 `(q_lo, q_hi)`，`shift[i] = -(q_lo + q_hi)/2` 把区间中心搬到 0，`scale[i] = 2·c_outer/(q_hi − q_lo)` 把区间拉伸到 `[−c_outer, c_outer]`。常量 `MIN_QUANTILE_WIDTH = 1e-3` 是宽度下限：若区间太窄（坐标近乎常数但有浮点抖动），`scale` 会涨到约 1e5 量级、放大数值噪声压过码本；低于阈值就保留 `scale = 1`。注释算过 1e-3 对应每坐标 σ 小于约 3e-4（N(0,1) 单位），远低于码本能分辨的尺度，同时把最坏 scale 限制在约 5.5e3。得到的 `shift`/`scale` 经 `ErrorCorrection::new` 派生出 `d_prime_q15`、`q15_scale`、`mm_const`。

### 第九步：误差校正如何进入量化

`finish_quantize` 里，TQ+ 先算 `xm = ⟨X, M⟩ = -Σ X_i·shift_i`（在重定标后、加 EC 前的向量上算），存进 extra 供对称慢路径用；然后逐坐标施加 `v = (v + shift[i]) · scale[i]`，把坐标拉到 Lloyd–Max 的 N(0,1) 网格上。零向量特判：若重定标后平方和小于 1e-12（例如 Cosine 零向量），跳过 EC 并令 `xm = 0`——否则 `shift·scale` 注入每维会把量化噪声推到超过 `centroid_norm` 的测试容差。随后按位宽量化、打包，`centroid_norm` 用反变换后的码计算，让 Dot/L2 的距离还原带上正确的半径。

### 第十步：码本与均匀格的分派

码本宽度（1/1.5/2/4 位）的边界来自 `TQBits::get_centroids()`，底层由 `solve_lloyd_max(d, bits)` 迭代求硬编码常量；量化用 `boundaries.partition_point(|&b| scaled > b)` 找码下标。均匀格宽度（8/16 位）用 `GridSimd::detect()` 选 SIMD 实现，`simd.scale_encode(buf, grid_scale, width, write_back, out)` 一次把一段坐标编码进字节。两种路径最终都走 `pack_vector` 把码按位宽打包成紧凑字节流。1.5 位的实现是"1 位码 × 1.5 倍维度填充"：额外维度来自旋转进 padding 的那部分能量，而不是真的每位存 1.5 个信息单元。

### 第十一步：查询的非对称路径

`precompute_query(query)` 把查询也补零、旋转、重定标，但**不量化**：它保留旋转后的浮点值，按位宽做 SIMD 友好的整数量化预计算，包进 `EncodedQueryTQData`。对 Dot/L2 还存原始查询的 `l2_norm` 供所有距离计算复用；对 L1 则存预旋转副本，因为 L1 打分要反量化并逆旋转库内向量的码。TQ+ 的非对称路径先按 `D' = 1/scale` 预乘旋转查询，使 SIMD `raw_dot` 直接算出 `⟨Q·D', X+⟩`，再把 `ec_correction = -⟨rotated_q, shift⟩` 加回去，复用与 Normal 相同的分数公式。`score_precomputed(query, vec)` 与批量版 `score_precomputed_batch` 完成打分。

### 第十二步：查询的对称路径与库内比较

`stored_query(record)` 把一条库内记录拆成码与 extra，构造成 `StoredQueryTQ`，用于"库内向量当查询"的图建图等场景。`score_symmetric(v1, v2)` 调 `score_1bit_internal`（1/1.5 位）、`score_2bit_internal`（2 位）、`score_4bit_internal`（4 位）等内核，再按 TQ+ 的 `ErrorCorrection::symmetric` 公式还原：折叠码和 `Σ q_a·q_b` 乘 `CODEBOOK_SCALE²·(q15_scale/2¹⁵)²`，加上 `xm_a + xm_b − ⟨M,M⟩`。`AngularCorrection` 处理 TQ+ 1/1.5 位 + Euclid 的特殊情形：码存的是 `X−M` 的符号，符号一致度测的是中心化向量的夹角，需按半径还原成 Euclid 距离。`EncodedVectorsTQ::encode_internal_vector` 能返回 `Some` 正是因为码可直接当对称查询。

### 第十三步：SIMD 分派矩阵

打分内核按 CPU 特性层层分派：`score_1bit_internal` 在 x86 上依次探测 AVX-512 VPOPCNTDQ、AVX2、SSE4.1+SSSE3，aarch64 用 NEON，否则退回标量版 `score_1bit_internal_scalar`；2/4 位走 AVX-512 VNNI、AVX2、SSE，8/16 位有各自的 x64/arm 内核。`q15_scale` 与 `d_prime_q15` 让 TQ+ 的对称打分用 `pmulhrsw`/`vqrdmulh` 之类的舍入乘加把缩放后的码值保持在 i8 范围内，乘积携带 `D'_i²`。测试 `score_precomputed_dispatches_all_bit_widths` 覆盖每个位宽的分派，确保标量参考与各 SIMD 版本结果一致。

### 第十四步：落盘、加载与重建

`encode` 主循环逐向量 `quantize`，按 `push_vector_data` 落盘；元数据用 `atomic_save_json` 写出。`load` 读回 `Metadata` 后用 `new_turbo_quantizer_from_metadata` 重建量化器——`new_error_correction_from_metadata` 校验 shift/scale 长度是否等于 `padded_dim`，不符就拒绝加载。`validate_storage_vector_size` 再校验码文件每条长度等于 `get_quantized_vector_size()`，让热路径信任尺寸不变式。`parameters()`/`from_parameters()` 支持远程建图只传码不传元数据：核心侧把码流给索引器，索引器用同一份 `TurboParameters`（含 shift/scale）装配量化器即可打分。`files()`/`immutable_files()` 把元数据路径纳入清单，保证快照不漏。

### 第十五步：AngularCorrection 与 Euclid 的窄路径

TQ+ 的 1/1.5 位在 Euclid 距离下有一条专门的补全路径。码里存的是 `X − M` 的符号而非原始值，两条码的符号一致度测的是中心化向量的夹角，但 Euclid 要的是带半径的距离。`AngularCorrection` 用每向量的 `l2_length`、旋转填充半径与 `mm_const = Σ shift²` 把符号分数还原成 Euclid 距离；`angular()` 只在 `bits ∈ {Bits1, Bits1_5}` 且 `distance == L2` 且存在误差校正时构造，其余组合返回 `None`。这个窄路径说明 TQ 的"一套内核服务所有度量"不是句空话：度量差异被收进 extra 与专用校正器，最内层的 1 位打分内核仍是同一个 `score_1bit_internal`。

### 第十六步：旋转与量化顺序的实测证据

`hadamard_reduces_distortion` 测试是"先旋转后量化"最有力的证据。它构造 100、101、300、384、512、1024、1025、1586 维的向量，前 5 维放大 100 倍、其余维缩到 0.01 倍，先用 `VectorStats::build` 统计每维标准差的最大/最小比（`ratio_before > 1000`），再跑 `HadamardRotation::apply`，统计旋转后的比值。断言是 `ratio_after <= ratio_before × 0.002`——旋转把跨维尺度差异压掉 99.8%。另一个测试 `static_rotation_matches_struct_and_roundtrips` 验证物化映射与测试 oracle 逐位一致且 `apply ∘ apply_inverse` 是恒等变换。两条测试一起钉死了"旋转摊匀"与"旋转可逆"这两个量化正确性的前提，不是靠文档描述而是靠断言守着。

### 第十七步：Extra 字段如何承载还原信息

量化码之外，每条 TQ 记录还带一组 extra：`l2_length`（原向量长度，Dot/L2 还原用）、`centroid_norm`（码本中心向量长度，TQ+ 用）、`xm`（`⟨X, M⟩`，对称慢路径用）与 `scaling_factor`/`scale`。这些数不塞进码流，而是单独存在记录尾部，`TqVectorExtras` 在打包时写、在解码时读。`score_precomputed` 把码域点积乘 `values_a.scale × values_b.scale` 还原回原尺度；L2 再套 `l2_sq_a + l2_sq_b − 2·scale_a·scale_b·raw`。extra 的存在让码本身可以极窄（1 位就是 1 位），把"还原所需的连续量"集中到少量 f32 里——这正是 TQ 能在低位宽下仍保持打分语义的原因。

### 第十八步：SIMD 分派为何要两套查询内核

`Query{N}bitSimd` 对每个位宽预制了 x64 与 arm 两套实现：x86 路径在运行时依次探测 AVX-512（VNNI / VPOPCNTDQ）、AVX2、SSE4.1+SSSE3，aarch64 用 NEON，无匹配指令集时退回各模块内的标量参考 `score_*_internal_scalar`。测试用同一份输入分别跑标量与 SIMD 版本、断言结果一致，把"快路径不能改变语义"钉成回归门禁。值得注意 TQ+ 的 2/4 位在 x86 分块内核下启用 `folded_factors`：码值先按 Q15 因子折叠再点积，`pmulhrsw`/`vqrdmulh` 的舍入乘加让缩放后的值保持在 i8 范围。没有这种折叠，EC 的逐坐标 `D'_i` 就会把中间值推出向量寄存器能表示的范围——SIMD 分派与 TQ+ 校正是耦合设计的，不是两层独立优化。

### 第十九步：L1 距离的反旋转慢路径

非对称打分对 Dot/Cosine/L2 只需码域点积加 extra 还原，但 L1 例外：绝对距离要求先把库内码反量化回旋转空间，再逆旋转到原坐标，才能与查询逐维取绝对差。`AsymmetricQueryTQ` 为此保留 `query: Option<Vec<f32>>`——原始查询的预旋转副本，`score_precomputed_l1` 用它配合反量化向量算 L1。注释明确这条路径比 Dot/L2 慢，因为 `dequantize` 与 `apply_inverse` 都躲不开。代价换来的是 L1 语义的正确性：若在码域直接算绝对差，旋转打乱了坐标，绝对差不再对应原空间的 L1。这个例外提醒我们：TQ 的"码域打分"只在旋转不变的度量（点积类、由点积导出的 L2）上成立，L1 必须退回原空间。

<figure class="wiki-viz" data-viz="qdrant-tq-energy-spread-curve" data-kind="curve-plot" data-title="旋转维度与重构误差：能量越集中，旋转摊匀带来的误差下降越明显"></figure>

## 一次操作里数据怎么变

拿一个 8 维向量走一遍 4 位码本量化（为便于手算，假设 padded_dim = 8、已是 2 的幂、无需分块）。

| 步 | 动作 | 数据状态 | 结果 |
|---|---|---|---|
| 0 | 输入 | `x` 为 f32，长度 8 | 原始向量 |
| 1 | 补零 | 写入 `buf` 并补到 padded_dim | f64 缓冲 |
| 2 | 旋转 | `rotation.apply(buf)` | 能量摊匀的 8 坐标 |
| 3 | 定长 | `l2_length = ‖buf‖` | 原长度 |
| 4 | 重定标 | `× sqrt(8)/length` | 每坐标方差约 1 |
| 5 | 量化 | `partition_point` 查码本边界 | 8 个码 |
| 6 | 打包 | `pack_vector` 按 4 位装字节 | 4 字节 |
| 7 | 打分 | `score_4bit_internal` + extra | 近似距离 |
| 8 | 还原 | 按距离乘 scale、加 l2 项 | 配置语义分 |

第 2 步是整条链路的关键：原始向量若前 2 维能量占 99%，旋转后 8 个坐标的标准差会趋于接近；没有这一步，后 6 维的码会全部落在码本最低档。第 4 步的 `sqrt(8)/length` 让坐标尺度与 Lloyd–Max 的 N(0,1) 码本对齐——码本是通用常量，靠重定标适配任意幅值的输入。第 5 步的 `partition_point` 是有序边界上的二分查找，比逐码本中心扫快。第 8 步把"码域距离"还原成配置的距离语义：Dot/Cosine 用码域点积乘 scale，L2 用 `l2_sq_a + l2_sq_b − 2·scale_a·scale_b·raw`。

### 1.5 位的额外精度从哪来

`Bits1_5` 把维度补到 1.5 倍，用 `TQRotation::Padded` 把能量旋转进这段 padding，然后每位仍是 1 位码。结果是码长只有 1 位/原始维，但信息量介于 1 位与 2 位之间——多出来的坐标承载了旋转摊出的能量。这也是为什么源码强制 1.5 位必须配 Padded：`Unpadded` 会让那半段 padding 恒为零、码位空转。

### TQ+ 相对 Normal 的差别

Normal 模式直接用 `(0, 1)` 的隐式校正；Plus 模式按每坐标分位数拟合 `shift`/`scale`，把偏斜或重尾的坐标拉回码本设计区间。对理想 N(0,1) 数据，分位锚点估出的 `shift`/`scale` 会退化到 `(0, 1)`，所以 Plus 不会更差；对真实嵌入，它把"分布形状不匹配"造成的系统偏差削掉。代价是一道预扫：采样 2048 到 8192 条、每坐标维护 P-square 估计器，内存固定、时间线性于 R。

### 为什么旋转不能事后补

若先量化后旋转，量化误差已经在尖峰维度上产生，旋转只能把误差摊匀、不能减少它；更糟的是旋转会把量化格点映射到非格点位置，破坏打分内核依赖的"码值 × scale"还原公式。`preprocess_into` 把旋转放在编码之前，正是为了让量化发生在能量均匀的空间里——这就是"顺序不可换"的完整理由。

## 关键取舍

**固定码本 vs 逐段训练。** TQ 用预计算的 Lloyd–Max 码本，省掉 PQ 的 k-means；代价是完全依赖"旋转后近似 N(0,1)"这一假设，分布极端时靠 TQ+ 校正补。

**全维旋转 vs 分块近似。** WHT 要求 2 的幂，源码按块处理非 2 的幂维度；全维旋转摊匀效果最好，分块之间不交叉能量。

**Padded vs Unpadded 旋转。** Padded 把零填充卷进旋转（1.5 位必需），Unpadded 保持 padding 恒零（TQ-as-datatype 截断无损）。同一套码在两种模式下语义不同，所以旋转形态写进元数据、加载时沿用。

**Normal vs Plus。** Normal 零预扫、直接量化；Plus 多一道流式分位数预扫，换回对偏斜分布的鲁棒性。采样数按码宽固定，是精度与建段时间的显式旋钮。

**对称 vs 非对称打分。** Stored 查询只用码、快但近似；Asymmetric 查询保留旋转浮点值、准但要额外预计算。两条路径以 `EncodedQueryTQForm` 的两个变体表达，编译期就分开。

## 边界与常见误解

- **以为集合支持 16 位。** 错。内核 `TQBits` 有 `Bits16`，但集合侧 `TurboQuantBitSize` 只有五档，不含 16 位——16 位走 TQ-as-datatype 内部路径。
- **以为 1.5 位真的每维存 1.5 位。** 不是。`bit_size()` 返回 1，额外精度来自"旋转进 1.5 倍维度填充"，码仍是 1 位。
- **以为旋转可以换种子或换形态。** 不能。`PERMUTATION_SEEDS` 与 `TQRotation` 写进码的语义，源码用大写警告改动会静默损坏已有向量。
- **以为先量化后旋转也一样。** 错。旋转必须在量化前，否则误差已在尖峰维产生且还原公式失效。
- **以为 TQ+ 配 8/16 位能更准。** 不支持。`grid_max().is_some()` 与误差校正同时存在会直接报错——均匀格的每向量 scale 与 EC 的 revert 不兼容。
- **以为 1.5 位能用 Unpadded 旋转。** 不能。`new` 有 `debug_assert` 强制 `TQRotation::Padded`，否则一半码位恒零。
- **以为 TQ+ 存了派生的 Q15 因子。** 没有。`d_prime_q15`、`q15_scale`、`mm_const` 都是 `shift`/`scale` 的派生，落盘只写 shift/scale，加载时重算。
- **以为对称与非对称查询能混用。** 不能。`precompute_query` 与 `stored_query` 产出不同 form，打分公式不同。
- **以为任意维度都能直接 WHT。** 不能。WHT 内核断言 2 的幂长度，非 2 的幂由 `compute_chunk_sizes` 拆块处理。
- **以为旋转后坐标严格正态。** 只是"近似 N(0,1)"；真实分布的偏斜与重尾正是 TQ+ 分位数校正要修的东西。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/quantization/src/turboquant/mod.rs` | `TQBits` / `TQMode` / `TQRotation` | 位宽、模式、旋转形态与采样数定义 |
| `lib/quantization/src/turboquant/rotation.rs` | `HadamardRotation` | 三组置换映射与归一化 WHT 复合旋转 |
| `lib/quantization/src/turboquant/rotation.rs` | `in_place_walsh_hadamard_transform` | 自反的 Walsh–Hadamard 内核 |
| `lib/quantization/src/turboquant/quantization.rs` | `preprocess_into` | 补零、旋转、长度重定标 |
| `lib/quantization/src/turboquant/quantization.rs` | `ErrorCorrection` | TQ+ 每坐标 shift/scale 与派生 Q15 因子 |
| `lib/quantization/src/turboquant/quantization.rs` | `score_symmetric` / `precompute_query` | 对称与非对称两条打分路径 |
| `lib/quantization/src/encoded_vectors_tq.rs` | `EncodedVectorsTQ::encode` | TQ+ 预扫、逐向量量化与元数据落盘 |
| `lib/segment/src/types.rs` | `TurboQuantBitSize` | 集合侧五档位宽（不含 16 位） |
| `lib/segment/src/vector_storage/quantized/quantized_vectors/turbo/create.rs` | `create_turbo` | 三后端选取与段侧构建 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`turboquant/rotation.rs`、`quantization.rs`、`encoded_vectors_tq.rs` 的直接出处。
- [TurboQuant 论文（arXiv:2505.21318）](https://arxiv.org/abs/2505.21318)：随机旋转加标量量化的算法背景。
- [Walsh–Hadamard 变换](https://en.wikipedia.org/wiki/Walsh%E2%80%93Hadamard_transform)：正交变换与能量摊匀的数学基础。

## 与主核 / AI 的关系

主核（`engine/db/`）若要实现旋转量化，这一页提供四条可迁移的经验。

1. **先归一化到通用码本，再谈压缩。** TQ 把坐标重定标到 N(0,1) 再用固定 Lloyd–Max 码本，省掉逐段训练。给 agent 写量化管线时，先想清楚"能不能把数据变换到一个通用分布上"，再决定要不要训码本。
2. **不变式要写进元数据并在加载期校验。** 旋转种子、`TQRotation`、shift/scale 长度都是码语义的一部分，加载时逐项核对。给 agent 写存储格式时，把"决定了旧数据能否正确解读"的参数集中持久化并校验。
3. **单一事实源胜过冗余缓存。** `d_prime_q15`/`mm_const` 都由 shift/scale 派生，只存前者。给 agent 设计配置结构时，派生量运行时重算，避免缓存与主值不一致。
4. **能量摊匀要在损失发生前做。** 旋转排在量化之前，先让各维误差均匀再压缩。给 agent 设计有损管线时，把"改善分布"的步骤放在"不可逆损失"之前——顺序错了就补不回来。
