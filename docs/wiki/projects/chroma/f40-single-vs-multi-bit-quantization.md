---
project: chroma
feature: single-vs-multi-bit-quantization
title: 单比特与多比特 RaBitQ：位数是空间与召回之间最直接的旋钮
page_type: feature
schema_version: 2
refs:
  - path: rust/index/src/quantization/mod.rs
    symbols: [Code, rabitq_distance_query, rabitq_distance_code, QuantizedQuery]
  - path: rust/index/src/quantization/single_bit.rs
    symbols: [CodeHeader1Bit, quantize, distance_code, distance_quantized_query, packed_len, size, hamming_distance, padded_dim_1bit, signed_sum]
  - path: rust/index/src/quantization/multi_bit.rs
    symbols: [CodeHeader4Bit, quantize, distance_query, distance_code, packed_len, size, padded_dim_4bit, CEIL]
---

# 单比特与多比特 RaBitQ：位数是空间与召回之间最直接的旋钮

## 先讲个场景

同一个 1536 维向量，写进索引时可能被压成两种完全不同的东西。走单比特路径，它变成「每一位是残差的正负号」的一串比特，加上一个 16 字节头；走四比特路径，它变成「每个维度从八个网格点里挑一个」的打包码，加上一个 12 字节头。前者约 208 字节，后者约 780 字节，而未压缩的原始向量要 6144 字节。三个数字摆在一起，位数的意义就直观了：它不是抽象的精度参数，而是「一条记录到底占多少字节、一次距离计算要搬多少数据」。

但省下来的字节不是白来的。单比特只保留残差方向的正负，所有幅度信息都被扔进 `correction`、`norm`、`radial` 三个头字段里做统计估计；四比特把幅度切成八档，用一条射线搜索找最优网格点，幅度越精细，估计误差越小。于是查询时的距离计算也分了家：单比特能走 `simsimd::BinarySimilarity::hamming` 的位运算路径，用 Hamming 距离反推内积；四比特得先 `unpack_grid_from` 把码解回网格向量，再做一次浮点点积。

这一页把两条路径摊开对照：头字段差在哪、量化各怎么做、距离各怎么估、字节数随维度怎么变。读完之后应该能回答一个实际问题——给定一个维度与内存预算，为什么 1536 维下把位数从 4 降到 1，码长会从约 780 字节掉到约 208 字节，以及这个切换会让召回付出什么代价。

## 一句话职责

`Code<BITS, T>` 是 RaBitQ 编码的泛型容器，本仓只实例化两种：`Code<1>` 存残差符号位加 16 字节头（`correction/norm/radial/signed_sum`），可用 Hamming 位运算算距离；`Code<4>` 存四比特网格码加 12 字节头（`correction/norm/radial`），用射线搜索量化、解包后算浮点内积；两者共用 `rabitq_distance_query` 与 `rabitq_distance_code` 把内积估计还原成 Cosine/Euclidean/InnerProduct 距离。

## 机制是什么

### 通用骨架：头字段加打包码

两种码都是 `Code<const BITS: u8, T = Vec<u8>>(T)` 这个元组结构体的实例，字节缓冲 `T` 前面是定长头、后面是 packed 数据。`Code<1, T>` 的头是 `CodeHeader1Bit`（16 字节：三个 `f32` 加一个 `i32`），`Code<4, T>` 的头是 `CodeHeader4Bit`（12 字节：三个 `f32`）。`packed()` 都返回「跳过头之后的字节」，`header()` 都用 `bytemuck::pod_read_unaligned` 从头 12 或 16 字节读回结构体——`#[repr(C)]`、`Pod`、`Zeroable` 三个派生保证这段字节可以直接转结构体，无需序列化开销。

共用的数学全部在 `quantization/mod.rs` 的两个函数里。`rabitq_distance_query` 算「数据向量到查询向量」：`r_dot_r_q = norm * g_dot_r_q / correction`，再加 `c_dot_q` 与 `radial` 还原 `d_dot_q`，最后按 `DistanceFunction` 分三档公式。`rabitq_distance_code` 算「两条数据码之间」：先用 `g_a_dot_g_b / (correction_a * correction_b)` 还原归一化内积，再套同样的距离公式。两种码各自只负责提供 `g_dot_r_q` 或 `g_a_dot_g_b` 这一个内积核，其余公式完全共享。

### 单比特：只留符号，幅度交给统计

`Code<1, Vec<u8>>::quantize` 对残差 `r = embedding - centroid` 逐维取符号：`residual.to_bits() >> 31` 拿到浮点符号位，异或 1 后写入对应的 bit（bit=1 表示残差非负）。网格值 `g[i]` 因此是 `±0.5`，与残差同号，所以 `g[i]*r[i] = 0.5*|r[i]|`，这一恒等式让 `correction = 0.5 * sum_abs / norm` 可以纯统计地算出来，不必存每一维的幅度。

头里的 `signed_sum = 2 * ones - dim` 是预计算的符号和，查询时直接用它替代「逐维累加符号」。`quantize` 内部还做了向量化优化：把维度按 16 分块（64 字节、一条 cache line），用 `chain_a` 与 `chain_b` 两条独立浮点累加链交替推进，打破浮点加法的依赖链，让乱序核能流水线化；注释给出的实测是 `chunks_exact(16)` 在 M 系列上比逐元素循环快 3.7 倍。

`packed_len(dim) = padded_dim_1bit(dim) / 8`，而 `padded_dim_1bit` 把维度向上取整到 64 的倍数，为的是 u64 popcount 对齐。1536 本身就是 64 的倍数，所以 packed = 192 字节，加 16 字节头共 208 字节。

### 四比特：射线搜索找最优网格点

`Code<4, Vec<u8>>::quantize` 先把残差 `r` 与 `norm`、`radial` 算出来；若 `norm < EPSILON` 就写全零 packed 直接返回。否则进入射线搜索：网格点是 `{±0.5, ±1.5, …, ±7.5}`，对应 `CEIL = 8`（`1 << (BITS-1)`）与 `GRID_OFFSET = 0.5`。

算法把每一维的 `|r[i]|` 看成「射线走多远才会跨过下一个整数网格边界」，收集所有临界 t 值并排序，从 t=0（所有 `code[i]=0`，网格值为 `sign(r[i])*0.5`）开始沿射线走，每跨一个临界点就把对应维的 code 加一，并增量维护 `g_l2` 与 `g_dot_r`，记录余弦相似度最大的 t。走完之后按 `best_t` 重建每维的码：非负残差存 `g + CEIL`，负残差存 `CEIL - 1 - g`。

重建后算出网格向量 `g = code - (CEIL - GRID_OFFSET)`，用 `f32::dot(&g, &r) / norm` 得到 `correction`，再把 code 补齐到 `padded_dim_4bit(dim)`（256 的倍数）用 `BitPacker8x` 以 4 比特压缩。`packed_len = padded_dim_4bit(dim) * 4 / 8`，1536 维下是 768 字节，加 12 字节头共 780 字节。

### 两条距离路径

`Code<1>::distance_code` 先 `hamming_distance(self.packed(), other.packed())` 得到汉明距离，再算 `g_a_dot_g_b = 0.25 * (dim - 2 * hamming)`——因为两位相同贡献 `+0.25`、不同贡献 `-0.25`。`hamming_distance` 优先调 `simsimd::BinarySimilarity::hamming`，在 x86_64 上走 AVX-512 VPOPCNTDQ、ARM 上走 NEON CNT，不支持时回退到 u64 XOR 加 `count_ones`。

`Code<4>::distance_code` 则把两个码都 `unpack_grid_from` 解回网格向量，再 `f32::dot(&g_a, &g_b)`。`distance_query` 同理：解开自己的网格向量与查询残差 `r_q` 点积。也就是说，四比特路径的代价多了一次解包加一次浮点点积，换来的是八档幅度信息。

`Code<1>` 另有一条 `distance_quantized_query` 路径：把查询残差量化成 `B_q = 4` 位的位平面，用 `B_q` 轮 AND + popcount 算 `⟨packed, q_u⟩`，配合头里的 `signed_sum` 与 `QuantizedQuery` 的 `delta/v_l` 还原内积。这是 RaBitQ 论文里的位运算估计式，把每条码的打分彻底变成整数运算——代价是查询端要先构造 `QuantizedQuery`，一次构造、全簇复用。

<figure class="wiki-viz" data-viz="chroma-sbq-tree" data-kind="tree-ops" data-title="从 Code 泛型容器沿两条路径走到两种头字段与距离核的遍历"></figure>

## 数据结构长什么样

### 两种头的字段对照

| 头结构 | 字节 | 字段 | 谁写它 |
|---|---|---|---|
| `CodeHeader1Bit` | 16 | `correction` `norm` `radial` `signed_sum` | 1 比特 `quantize` |
| `CodeHeader4Bit` | 12 | `correction` `norm` `radial` | 4 比特 `quantize` |

前三个字段顺序必须一致：`rabitq_distance_query` 与 `rabitq_distance_code` 按位置读它们，所以 `CodeHeader1Bit` 的注释明确写「字段顺序必须以公共字段开头，以保持与泛型 Code 函数的兼容」。`signed_sum` 是单比特独有的第四个字段，四比特不需要——它在查询时提供 `Σ sign`，省掉逐维累加。

三个公共字段的语义固定：`norm = ‖r‖`（残差模长）、`radial = ⟨r, c⟩`（残差与中心的点积）、`correction = ⟨g, r⟩ / ‖r‖`（网格向量与残差的内积除以模长，即无偏估计的归一化因子）。单比特的 `correction` 由 `0.5 * sum_abs / norm` 直接算；四比特的 `correction` 由重建后的网格向量 `g` 与 `r` 点积再除以 `norm`。

### 字节数随维度怎么变

| 维度 | 1 比特 packed | 1 比特总长 | 4 比特 packed | 4 比特总长 | 原始 f32 |
|---|---|---|---|---|---|
| 256 | 32 | 48 | 128 | 140 | 1024 |
| 1024 | 128 | 144 | 512 | 524 | 4096 |
| 1536 | 192 | 208 | 768 | 780 | 6144 |
| 4096 | 512 | 528 | 2048 | 2060 | 16384 |

1 比特总长 = 16 + `ceil(dim/64)*64/8`；4 比特总长 = 12 + `ceil(dim/256)*256*4/8`。测试里直接断言了这些数：`packed_len(256)==32`、`packed_len(300)==40`、`packed_len(1024)==128`、`packed_len(4096)==512`（单比特）。四比特因为补齐到 256，1536 维恰好整除，不产生尾部浪费；若维度是 300，则补齐到 512，packed 变成 256 字节。

压缩比在 1536 维下是 6144/208 ≈ 29.5 倍（单比特）与 6144/780 ≈ 7.9 倍（四比特）。这两个倍数解释了为什么位数是「空间与召回之间最直接的旋钮」——它不改变向量维度、不改变索引结构，只改每维用几位表示，字节数就按位线性缩放。

### QuantizedQuery：查询端的临时对象

`QuantizedQuery` 定义在 `single_bit.rs`，字段包括 `delta`、`v_l`、`bit_planes` 等。构造时 `max_val = (1 << B_Q) - 1 = 15`，把查询残差量化成 4 位无符号整数，再拆成 `B_Q` 个字节平面（`bit_planes = vec![0u8; B_Q * padded_bytes]`）。它不随数据码存盘，只在一次簇扫描期间存在——构造一次，对簇里每条码复用。这与 `Code<4>` 每查一条都要 `unpack_grid_from` 形成鲜明对照：单比特把成本挪到查询端的一次预处理，四比特把成本摊在每条码的解包上。

### 两条路径在 crate 里的边界

`quantization/mod.rs` 只声明 `Code<const BITS, T>`、两个共享距离函数与 `pub use single_bit::QuantizedQuery`；`single_bit.rs` 与 `multi_bit.rs` 各自实现 `Code<1, T>` 与 `Code<4, T>` 的固有方法。 Rust 的泛型 specialization 在这里是关键：同一个 `Code<BITS>` 类型，靠常量泛型参数分派到不同 impl 块，调用方只要写 `Code::<1>::quantize(...)` 或 `Code::<4>::quantize(...)`，编译器就选对实现，不需要运行时分支。

这里有一个容易忽略的兼容约束：`CodeHeader1Bit` 的注释明确写「字段顺序必须以公共字段开头，以保持与泛型 Code 函数的兼容」。三个公共字段 `correction/norm/radial` 必须排在前 12 字节且顺序一致，因为 `rabitq_distance_query` 与 `rabitq_distance_code` 是按位置读头字段的，根本不知道调用方传的是 `Code<1>` 还是 `Code<4>`——它只收到四个散开的 `f32` 参数。换句话说，两种码能共用距离公式，靠的不是类型系统，而是一个「前 12 字节布局相同」的人工约定。任何一次给 `CodeHeader4Bit` 加字段、或调整单比特头里三个公共字段的顺序，都会让所有已有码的距离估计静默错位，而且编译器不会有任何提示。

再往下一层看，`packed()` 的实现也依赖这个约定：两条路径都是 `&self.0.as_ref()[size_of::<Header>()..]`，头长由各自 impl 里的 `size_of::<CodeHeader1Bit>()` 或 `size_of::<CodeHeader4Bit>()` 决定。若头长算错（比如把 `signed_sum` 的 4 字节漏掉），packed 的起点就会偏移 4 字节，Hamming 或 unpack 读到的全是错位数据。测试里因此对 `packed_len` 的几个边界值做了显式断言——`256→32`、`300→40`、`1024→128`、`4096→512` 字节——把「补齐到 64 的倍数」这条隐含规则固化下来。这些断言不是性能优化的注脚，而是防止头/packed 边界漂移的护栏。

<figure class="wiki-viz" data-viz="chroma-sbq-diff" data-kind="state-diff" data-title="同一向量走 1 比特与 4 比特编码前后的逐字段差异"></figure>

## 怎么实现的

### 1 比特量化怎么做

`quantize` 先分配 `Self::size(dim)` 字节，头长度 16，后面是 packed。主循环按 `as_chunks::<16>()` 把 embedding 与 centroid 切成 16 维一块，每块产出两个字节（`byte_lo`、`byte_hi`），逐维用 `residual.to_bits() >> 31` 取符号位写 bit。尾数部分按 8 维一组处理，不足 8 的尾部也逐维写。最后把 `sum_abs`、`norm`、`radial`、`signed_sum` 写进头。

值得注意的是它不调 simsimd 做 `dot`/`abs`——所有累加都是手写循环，原因是注释里说的「浮点加法不满足结合律，编译器会保持求值顺序」，于是用两条独立链分别累加前半段与后半段，让乱序核能并行。这是一段为 CPU 微架构手写的量化代码，不是朴素的数学翻译。

### 1 比特距离怎么估

`distance_code` 用 Hamming 距离反推 `g_a_dot_g_b`，再把两个头的 `correction/norm/radial` 交给 `rabitq_distance_code`。`distance_quantized_query` 则走位平面路径：对 `B_q` 轮取出查询的第 j 位平面，与 packed 做 AND 再 popcount，累加成 `signed_dot_qu`，再用 `0.5 * (delta * signed_dot_qu + v_l * signed_sum)` 得到 `g_dot_r_q`。两种路径的存在说明单比特既能「码对码」估距（建图时用），也能「码对查询」估距（查询时用），后者更省。

### 4 比特量化怎么做

`quantize` 先算残差与范数，近零残差直接返回全零码。否则收集临界 t：`r_abs` 每一维贡献 `1..=(max_t * val) as u8` 个临界点，每个点是 `(g/val, i)`，排序后沿射线走。射线过程增量维护 `g_l2`（网格向量模长平方）与 `g_dot_r`，每步算 `cosine = g_dot_r / sqrt(g_l2) / norm` 并记录最优 t。走完按 `best_t` 重建每维 code，算 correction，补齐到 256 的倍数，用 `BitPacker8x::compress` 压成 4 比特。

这条算法比单比特重得多：临界点数量随幅度增长，且要排序。它是「一次性写入成本」换「查询时更精细的幅度信息」——写入是一次性的，查询是反复的，这个不对称是四比特路径的立足点。

### 4 比特距离怎么估

`unpack_grid_from` 用 `BitPacker8x::decompress` 把 packed 解回 `u32` code，减去 `CEIL - GRID_OFFSET = 7.5` 得到网格值（范围 -7.5 到 +7.5）。`distance_query` 把网格向量与查询残差点积得 `g_dot_r_q`，再交给 `rabitq_distance_query`。`distance_code` 把两条码都解开点积，交给 `rabitq_distance_code`。测试里断言 `unpack_grid_from` 还原的网格值精确落在 `{±0.5, …, ±7.5}`，且 `distance_query` 在网格点上误差为零。

### 共享公式怎么把内积还原成距离

`rabitq_distance_query` 的三行推导是整个模块的核心：`r_dot_r_q = norm * g_dot_r_q / correction` 把量化内积放大回真实残差内积；`d_dot_q = c_dot_q + radial + r_dot_r_q` 还原数据向量与查询的内积；`d_norm_sq = c_norm² + 2*radial + norm²` 还原数据向量模长平方。最后按距离函数分三档：Cosine 是 `1 - d_dot_q/(sqrt(d_norm_sq)*q_norm)`，Euclidean 是 `d_norm_sq + q_norm² - 2*d_dot_q`，InnerProduct 是 `1 - d_dot_q`。`rabitq_distance_code` 用同样的展开处理两条数据码。

这两个函数是 `pub(crate)`，只在本 crate 内可见——两种码都必须通过它们算最终距离，不能各写一套，这是保证 1 比特与 4 比特距离可比的关键。

### 两条路径怎么选

选择发生在调用方：`Code::<1>::quantize` 与 `Code::<4>::quantize` 是两个不同的类型方法，编译期决定。当前 QuantizedSpann 的簇内打分硬编码 `Code::<4>`（`query_quantized_cluster` 里写死 `Code::<4, &[u8]>::size` 与 `Code::<4, &[u8]>::new`），所以四比特是实际服役路径；单比特的位运算路径虽已实现且带完整测试，但没有接进这段查询。这意味着「位数旋钮」在当前代码里更多是一个实现储备，而不是已经暴露给用户的配置——理解这一点能避免误以为改个参数就能在 1/4 比特间切换。

<figure class="wiki-viz" data-viz="chroma-sbq-curve" data-kind="curve-plot" data-title="位数增加时空间占用、量化误差与打分成本的取舍曲线"></figure>

## 一次操作里数据怎么变

拿一个 8 维向量 `d` 与中心 `c`，残差 `r = [2, -1, 3, -0.5, 1, -2, 0.5, 4]` 走两条路：

1. **1 比特**：逐维符号变成 bits `[1,0,1,0,1,0,1,1]`，packed 字节 `0b10101011`（补齐到 64 维时后面全零）。头里 `norm = ‖r‖`、`radial = ⟨r,c⟩`、`correction = 0.5*Σ|r|/norm`、`signed_sum = 2*5 - 64 = -54`（按补齐后的 64 维算）。总长 16 + 8 = 24 字节。
2. **4 比特**：对同一残差收集临界 t 并沿射线走，找到最优 grid 点后每维选出 `{±0.5, ±1.5, …, ±7.5}` 中的一档，压成 4 比特。头里没有 `signed_sum`，但 `correction` 由重建的 `g` 精确算出。总长 12 + padding 后的 packed。

查询时，1 比特码走 Hamming：`hamming(a,b)` 直接给内积估计的充分统计量；4 比特码走 unpack + dot：解出 `g` 再点积。两条路径最后都汇进 `rabitq_distance_query`，得到同一种距离语义。

三个值得记的数值不变式：**头字段的公共部分顺序一致**（否则共享公式读错位置）、**packed 长度是 8 的倍数**（Hamming 的分块前提）、**维度补齐到 64 或 256 的倍数**（位运算与 BitPacker8x 的块对齐前提）。三者任何一条被破坏，距离估计都会静默出错而不是报错。

把「一次操作」再延长到查询端，两条路径的成本差异会更清楚。假设一次簇扫描要比较 4096 条码与同一个查询：单比特若走 `distance_quantized_query`，先构造一次 `QuantizedQuery`（`B_q = 4` 个位平面，每个 `padded_bytes = 512` 字节，共 2048 字节），之后每条码做 4 轮 AND + popcount 得到 `signed_dot_qu`，再用 `0.5 * (delta * signed_dot_qu + v_l * signed_sum)` 还原内积——整个过程没有浮点乘法落在码上。四比特则对每条码 `unpack_grid_from`：用 `BitPacker8x::decompress` 把 4 位码解成 4096 个 `u32`，减去 7.5 得到网格值，再做一次 `f32::dot` 与查询残差点积。前者把成本集中在查询端的一次预处理，后者把成本摊在每条码上；当簇很大、复用同一查询时，位运算路径的优势才真正显现。

这也解释了为什么当前 QuantizedSpann 没有把单比特接进查询——不是因为位运算路径不成熟，而是它的收益依赖「一次查询扫很多码」这一前提，而量化 SPANN 的每个簇被 `split_threshold` 限制得比较短，预处理反而未必划算。位数旋钮在工程上不是「越低越好」，而是要看一次扫描的批量有多大。

## 关键取舍

**位数换空间。** 每维从 4 比特降到 1 比特，1536 维下码长从 780 降到 208 字节，压缩比 3.75 倍。这是最直接的旋钮：不动维度、不动索引结构，只改每维位数。代价是幅度分辨率从八档掉到一档，误差上界随之变大。

**查询预处理换逐条成本。** 单比特的 `distance_quantized_query` 要先构造 `QuantizedQuery`（B_q=4 的位平面），一次构造、全簇复用，把成本摊薄；四比特每条码都要 unpack，成本随簇长线性涨。哪种更划算取决于「一次查询扫多少条码」——码越多，单比特的预处理越值。

**写入成本换查询精度。** 四比特的射线搜索要排序临界 t，比单比特逐维取符号重得多。但写入一次、查询多次，所以这个成本可以接受。单比特的设计选择则相反：量化极轻，把复杂度挪到查询端的位平面。

**向量化手写换可维护性。** 单比特 `quantize` 用双累加链、16 维分块、位运算写 bit，这些是为 CPU 微架构手写的优化，注释里给出 3.7 倍的实测收益。代价是代码难读、难改，任何一次重构都可能破坏浮点求值顺序或位对齐。

## 边界与常见误解

**误解一：以为 `Code<1>` 与 `Code<4>` 是两个结构体。** 它们是同一个泛型 `Code<const BITS, T>` 的两个 impl 分支，靠常量泛型在编译期分派，没有运行时虚调用。头结构不同是因为各自 impl 里用了不同的头结构（`CodeHeader1Bit` 与 `CodeHeader4Bit`）。

**误解二：以为单比特路径完全不用浮点。** 量化时用 `residual.abs()` 累加 `sum_abs_a`、`sum_sq_a`、`dot_rc_a` 两条独立链算头字段，全是浮点；只有距离内积核（`hamming_distance`）与查询路径（`distance_quantized_query`）是位运算。头字段的浮点统计正是「无偏估计」的来源。

**误解三：以为四比特的码值就是残差幅度。** 码存的是网格点索引，真实网格值是 `code - 7.5`，范围 ±0.5 到 ±7.5；幅度信息经 `correction` 归一化后参与距离公式。直接把码当幅度会差一个 7.5 的偏移。

**误解四：以为两种码的字节数随维度连续增长。** 单比特补齐到 64 的倍数、四比特补齐到 256 的倍数，所以维度 300 与 256 的四比特 packed 都是 128 字节（补齐到 256 后 `256*4/8=128`）；维度 300 的单比特 packed 是 40 字节（补齐到 320 位）。补齐跳变点在测试里被明确断言。

**误解五：以为 QuantizedSpann 已经能在线选择位数。** 当前 `query_quantized_cluster` 硬编码 `Code::<4>`，单比特的位运算路径虽已实现但没有接进查询。把「位数」当成可配置旋钮会与源码现状不符——它是一个实现储备，不是一个已暴露的配置项。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/index/src/quantization/mod.rs` | `Code` | 泛型容器与 `BITS` 常量分派 |
| `rust/index/src/quantization/mod.rs` | `rabitq_distance_query` | 内积还原为数据到查询距离 |
| `rust/index/src/quantization/mod.rs` | `rabitq_distance_code` | 内积还原为两条数据码之间距离 |
| `rust/index/src/quantization/single_bit.rs` | `CodeHeader1Bit` | 16 字节头，含 `signed_sum` |
| `rust/index/src/quantization/single_bit.rs` | `quantize` | 逐维取符号位，双累加链向量化 |
| `rust/index/src/quantization/single_bit.rs` | `hamming_distance` | simsimd 位运算汉明距离与标量回退 |
| `rust/index/src/quantization/single_bit.rs` | `QuantizedQuery` | 查询端 B_q=4 位平面预处理 |
| `rust/index/src/quantization/multi_bit.rs` | `CodeHeader4Bit` | 12 字节头 |
| `rust/index/src/quantization/multi_bit.rs` | `quantize` | 射线搜索找最优网格点 |
| `rust/index/src/quantization/multi_bit.rs` | `padded_dim_4bit` | 维度补齐到 256 的倍数 |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/index/src/quantization/{mod,single_bit,multi_bit}.rs`，本页所有符号与测试断言的出处。
- [RaBitQ: Quantizing High-Dimensional Vectors for Efficient Approximate Nearest Neighbor Search](https://arxiv.org/abs/2405.12497)：单比特符号编码、四比特射线搜索与无偏距离估计的理论来源，对应本页的 `correction/norm/radial` 三个头字段。
- [simsimd: SIMD-accelerated similarity](https://github.com/ashvardanian/simsimd)：`hamming_distance` 在 AVX-512/NEON 上的位运算分派来源。

## 与主核 / AI 的关系

主核若要自研向量压缩，这一页给出的最关键经验是「把距离公式与编码核分离」：`rabitq_distance_query` 与 `rabitq_distance_code` 只认内积与三个头字段，编码核可以是位运算、可以是解包点积，交换不会破坏距离语义。这种分层让位数真正成为一个可替换的旋钮，而不是牵一发动全身的改写。

对 AI 应用来说，高维嵌入的存储与带宽常常是 RAG 召回的瓶颈。位数每降一档，索引内存与查询搬运量就按位线性下降，召回误差则随分辨率损失上升——这是一条可以直接量化的曲线。但要记住现状：当前 QuantizedSpann 只把四比特接入了查询路径，单比特仍是储备实现。给 agent 设计压缩接口时，应当把「位数」做成显式的编译期或配置期选择，并保证所有位数共享同一套距离还原公式，否则「换个位数试试」会变成一次危险的重写。
