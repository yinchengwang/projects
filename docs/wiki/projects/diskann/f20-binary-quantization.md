---
project: diskann
feature: binary-quantization
title: 二值量化与位距离：一位码按字对齐，距离退化成异或后计数
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/binary/mod.rs
    symbols: [BinaryQuantizer]
  - path: diskann-quantization/src/binary/quantizer.rs
    symbols: [BinaryQuantizer, compress_into, as_functor]
  - path: diskann-quantization/src/bits/slice.rs
    symbols: [Binary, BitSlice, MutBitSlice, BoxedBitSlice, Representation, encode_unchecked, decode, Dense]
  - path: diskann-quantization/src/bits/distances.rs
    symbols: [Hamming, bitvector_op, BitVectorOp, SquaredL2, InnerProduct]
  - path: diskann-quantization/src/distances.rs
    symbols: [Hamming, SquaredL2, InnerProduct, MathematicalResult]
  - path: diskann-wide/src/traits.rs
    symbols: [SIMDPopcount, popcount_simd]
  - path: diskann-wide/src/emulated.rs
    symbols: [Emulated]
---

# 二值量化与位距离：一位码按字对齐，距离退化成异或后计数

## 先讲个场景

前面几页的量化方案再多，每条向量至少还得占几个字节。二值量化把这件事推到极限：每个维度只用 **1 位**——大于零记 1，否则记 -1（编码成 0/1）。768 维的 embedding 从 3072 字节（f32）压到 96 字节，压缩比 32 倍。更要紧的是距离计算：在这种表示下，平方 L2 距离等价于两份码做按位异或再数 1 的个数（popcount），内积等价于按位与再数 1 的个数。原本需要几百次浮点乘加的运算，变成几条整数指令加一次计数。

DiskANN 的实现分两层：`binary::BinaryQuantizer` 负责把 `&[T]` 压进 `MutBitSlice<'_, 1, Binary>`，`bits::distances` 里的 `Hamming` / `SquaredL2` / `InnerProduct` 负责在 `BitSlice<1, Binary>` 上算距离。掩码处理藏在位片内部——`Dense` 排列把每维压到 1 位，末尾不足一个字节的部分补零，距离循环读完整个字节后用掩码 `(1 << (len - 8*i)) - 1` 把填充位掩掉。这一页讲清楚三件事：一位码怎么在内存里排布、异或计数怎么走、以及「有硬件 popcount 指令就用、没有就退回标量」的分派在哪里发生。

<figure class="wiki-viz" data-viz="diskann-binary-bit-layout" data-kind="struct-layout" data-title="一位码按字节对齐与末字节填充的位布局"></figure>

## 一句话职责

`BinaryQuantizer` 用 `v > T::default()` 把每个分量编成 1 位写进 `MutBitSlice<1, Binary>`，距离侧由 `Hamming`（异或后 `count_ones()`）或按 `SquaredL2` / `InnerProduct` 语义的位运算直接得到整数距离，末字节的填充位靠掩码剔除，popcount 则由 `diskann-wide` 的 `SIMDPopcount` 按架构分派到原生指令或 `Emulated` 标量回退。

## 机制是什么

### 一位码只有两种取值

`Binary` 是 `bits::slice` 里的表示类型，编码域是 `{-1, 1}`，但底层存储只有 1 位：`encode_unchecked(-1)` 用 `clamp(0,1)` 映射到 0，`encode_unchecked(1)` 映射到 1；`decode(raw)` 用 `(raw << 1) - 1` 把 0/1 还原成 -1/1。这与 `Unsigned<1>` 不同——后者的域是 `[0,1]`，语义是「无符号整数 0 和 1」，而 `Binary` 的语义是「符号 -1 和 1」。两者都占 1 位，但距离公式不同：`Unsigned<1>` 的内积是 `(x & y).count_ones()`（0 乘任何值为 0），`Binary` 的汉明距离是 `(x ^ y).count_ones()`。

### 压缩就是一次阈值比较

`BinaryQuantizer` 是一个零大小类型（unit struct），`compress_into` 先 `assert_eq!(from.len(), into.len())`，然后逐分量判断 `v > T::default()`：大于零写 `Binary::encode_unchecked(1)`，否则写 `encode_unchecked(-1)`，用 `set_unchecked(i, v)` 直接落到位片。返回类型是 `Infallible`——没有错误分支，因为阈值比较对任何 `PartialOrd + Default` 类型都成立。源码注释明确「BinaryQuantizer works by compressing negative values to -1 (encoded as bit 0) and positive values to 1」。`as_functor` 返回 `Hamming`，让它能像其它量化器一样通过 `AsFunctor` trait 接入统一距离接口。

### 位片按字对齐，尾部补零

`BoxedBitSlice::<1, Binary>::new_boxed(len)` 分配 `Dense::bytes::<1>(len) = ceil(1×len/8)` 个字节——每 8 个维度占 1 字节，末尾不足 8 个维度的部分留空。`Dense` 排列的 `pack` 用 `bitaddress = NBITS * i` 算出逻辑位的字节位置与位偏移，同一字节内的多位用 `pack_u8` 合并，跨字节时读两个字节用 `pack_u16` 处理。位片不存逻辑长度在字节里——长度是 `BitSlice` 类型的一部分，距离计算时通过 `check_lengths!` 校验两侧等长。这就是「末字里有效位之外还有填充」的来历：距离计算必须先掩掉这些位，否则填充的零会被当成额外的「同号维度」计入。

### 异或计数怎么算距离

`bits/distances.rs` 把 1 位距离抽象成 `BitVectorOp<Repr>` trait，两个方法 `on_u64(x,y)` 与 `on_u8(x,y)` 分别处理 64 位块与 8 位尾巴。`SquaredL2` 对 `Unsigned` 与 `Hamming` 对 `Binary` 的实现都是 `(x ^ y).count_ones()`；`InnerProduct` 对 `Unsigned` 是 `(x & y).count_ones()`。`bitvector_op` 函数先把 `x` 与 `y` 的指针 cast 成 `*const u64`，以 8 字节为一块循环，调 `Op::on_u64`；再以 1 字节为一块处理剩下的部分，调 `Op::on_u8`；最后若还有不足 1 字节的尾位，用掩码 `m = (0x01u8 << (len - 8*i)) - 1` 把高位填充掩掉再算。整个循环没有浮点运算，返回的 `MathematicalValue<u32>` 就是差异位数（平方距离）或相同位数（内积）。

### popcount 的架构分派

`count_ones()` 在 Rust 层会映射到目标架构的 popcount 指令；当编译目标较老但需要运行时选择新指令时，`diskann-wide` 提供 `SIMDPopcount` trait 与架构分派。`SIMDPopcount::popcount_simd()` 只在有原生 popcount 支持的向量/架构对上实现——x86-64 V4 的 `_mm512_popcnt_epi8` / `_mm_popcnt_epi64` 等 intrinsic，aarch64 Neon 的 `vcntq_u8` / `vcnt_s8`，V4 还要求 CPU 同时具备 `avx512vpopcntdq` 等特性才会被 `resolve_architecture` 选中。没有原生支持时，`Emulated<T,N,A>::popcount_simd()` 用标量 `expected_popcount_()` 逐 lane 算。这就是「有指令就一条、没有就循环」的运行时分叉：架构探测选 V4/V3/Neon 走硬件指令，退回 `Scalar` 或 `Emulated` 就走标量循环。

<figure class="wiki-viz" data-viz="diskann-binary-dist-branch" data-kind="flow-chart" data-title="位距离计算走硬件 popcount 还是标量循环的分叉"></figure>

### 与其它量化的关系

二值量化可以单独用，也可以作为粗筛层：先把候选压到 1 位用 `Hamming` 快速筛，再对少量候选取全精度重排。源码在 `binary/mod.rs` 注释里提示 `diskann_quantization::bits::SquaredL2` 与 `bits::InnerProduct` 也可以配合 `Binary` 使用，但要正确区分 similarity score 与 mathematical value 的后处理。与球形量化的 1 位路径相比，这里的 1 位是纯符号、没有 `DataMeta` 补偿项，因此距离是精确的位距离而非近似内积——代价是它完全丢弃了幅度信息，召回通常低于带补偿的球形量化。

## 数据结构长什么样

### 一个零大小 quantizer + 一段位片

| 对象 | 类型 | 内容 |
|---|---|---|
| 量化器 | `BinaryQuantizer` | 无字段，仅实现 `CompressInto` 与 `AsFunctor<Hamming>` |
| 码 | `BoxedBitSlice<1, Binary>` / `BitSlice<1, Binary>` | 每维 1 位，按字节打包 |
| 可变视图 | `MutBitSlice<'_, 1, Binary>` | 压缩写入目标 |
| 距离 | `Hamming` / `SquaredL2` / `InnerProduct` | unit struct，返回 `MathematicalValue<u32>` |

`BitSlice` 的三个泛型参数分别是位数、表示类型与排列策略：`BitSlice<1, Binary, Dense>` 是常见的二值码，`BitSlice<1, Unsigned, Dense>` 是无符号一位码，`BitSlice<4, Unsigned, BitTranspose>` 是四位转置布局。`Binary` 只实现 `Representation<1>`，不存在 2/4/8 位的 `Binary`——二值量化就是 1 位这一档。

### 末字节的填充位

设维度 13：`Dense::bytes::<1>(13) = ceil(13/8) = 2` 字节。前 8 位占满第 0 字节，第 1 字节只有低 5 位有效，高 3 位是填充零。`bitvector_op` 的收尾分支用 `m = (1 << (13 - 8*1)) - 1 = 0x1f` 掩掉高位，只比较有效位。若不掩掉，填充的零会让两条向量在填充区永远「同号」，人为抬高内积、压低汉明距离——这就是选题里「距离计算为什么要先掩掉尾位」的答案。

### 距离的返回类型

`Hamming::evaluate` 返回 `MathematicalResult<u32>`，即 `Result<MathematicalValue<u32>, UnequalLengths>`。`MathematicalValue` 包装原始整数，配合 `check_lengths!` 宏在两侧长度不等时返回错误而不是静默算出垃圾。通过 `auto_distance_function!` 宏，`Hamming` / `SquaredL2` / `InnerProduct` 同时实现 `PureDistanceFunction` 与 `DistanceFunction`，因此既能静态调用 `Hamming::evaluate(a,b)`，也能通过 `as_functor()` 拿到统一接口——后者是二值量化接入通用搜索路径的关键。

### 位片的两条排列路径

`PermutationStrategy` 决定逻辑位怎么映射到字节：`Dense` 是恒等排列，第 i 个值就落在第 `i*NBITS` 位附近，跨字节时用 `pack_u16` 处理；`BitTranspose` 是 4 位专用的转置布局，把 64 个值的第 0 位放进第 0 个 64 位字、第 1 位放进第 1 个字，依次类推，每块 32 字节（`64×4/8`）。二值量化用 `Dense`，因为 1 位不需要转置就能按整字读；球形量化的 `FourBitTransposed` 查询布局才用 `BitTranspose`。`BitTranspose` 的 `bytes(count) = 32 × ceil(count/64)` 按块分配，部分填充的块用低位——这与 `Dense` 的 `ceil(count/8)` 字节完全不同。理解这两条路径，才知道「按字对齐」在这里指的是 Dense 路径每 8 维对齐到一个字节，而不是 64 维对齐到一个字。

### 填充位的处理责任

`BitSlice` 本身不把逻辑长度写进字节流，长度是类型参数的一部分（`BitSlice<'a, 1, Binary, Dense>` 里的 `1` 与 `Dense` 决定解释方式，`len` 由构造时记录）。这意味着单独把字节片传出去，接收方若不携带长度就无法区分「13 维」与「16 维」——后者恰好把填充位也当成有效数据。`check_lengths!` 宏在距离入口校验的是两个 `BitSlice` 的逻辑长度相等，而不是字节数相等；填充位因此永远只出现在最后不足一个字节的地方，由 `bitvector_op` 的收尾分支统一处理。把长度语义放在类型与构造期、把填充处理放在读取期，是这套位片设计的核心纪律。

### 架构探测状态

`diskann-wide` 用全局原子量 `ARCH_NUMBER` 缓存探测结果：`resolve_architecture` 只在首次调用时跑 `arch_number()`，之后直接读缓存。x86-64 上必须同时检测到 `avx512f/bw/cd/dq/vl/vnni/bitalg/vpopcntdq/vbmi` 才会选 V4，否则 V3；非 x86-64 或非 aarch64 落到 Scalar。popcount intrinsic 按向量宽度分文件实现（`u8x64_` 用 `_mm512_popcnt_epi8`、`u64x8_` 用 `_mm512_popcnt_epi64` 等），每个都有对应的 `test_popcount!` 单元测试对照 `count_ones()` 参考值。

## 怎么实现的

### 第一步：分配位片缓冲

调用方先按维度分配 `BoxedBitSlice::<1, Binary>::new_boxed(len)`。`Dense::bytes` 算出字节数 `ceil(len/8)`，缓冲按字节对齐，`BitSlice` 本身只持有字节片与逻辑长度。`ReborrowMut` 让调用方能反复 `reborrow_mut()` 把同一个缓冲传给多次压缩，不必重新分配。

### 第二步：阈值比较写入

`compress_into` 对每个 `v: T` 判断 `v > T::default()`：`T = f32` 时就是大于 0，`T = i8/u8` 时是与 0 比较。结果经 `Binary::encode_unchecked` 变成 0/1 字节，再由 `set_unchecked(i, v)` 写到位片。因为 `Binary` 的 `encode_unchecked` 用 `clamp(0,1)`，0 与 -1 都映到 0，只有正数映到 1——这与「大于零写 1，否则写 -1」的语义一致。`Infallible` 错误类型意味着压缩永不失败，唯一的前置条件是长度相等（否则 panic）。

### 第三步：距离入口选操作

`Hamming::evaluate` 直接调 `bitvector_op::<Hamming, Binary>(x, y)`；`SquaredL2` 对 `BitSlice<1, Unsigned>` 走 `bitvector_op::<SquaredL2, Unsigned>`；`InnerProduct` 同理。选择哪个操作由调用方决定：压缩用 `Binary` 表示时配 `Hamming`，压缩用 `Unsigned<1>` 表示时配 `SquaredL2` / `InnerProduct`。`BitVectorOp` trait 把「按位做什么」与「怎么分块扫描」解耦——前者是 `(x^y).count_ones()` 或 `(x&y).count_ones()`，后者是 `bitvector_op` 的通用循环。

### 第四步：按 64 位块扫描

`bitvector_op` 把指针 cast 成 `*const u64`，以 `blocks = len / 64` 为界循环，每轮 `read_unaligned()` 读两侧各 8 字节，调 `Op::on_u64(vx, vy)` 累加。用非对齐读取是为了兼容任意起始地址；`while i < blocks` 的循环展开由编译器处理，`#[inline(always)]` 确保调用方的 target-features 能继承进内核——源码注释特别强调这一点。

### 第五步：按字节处理尾巴

64 位循环结束后，`i *= 8` 转成字节下标，再以 `blocks = len / 8` 循环读单字节调 `Op::on_u8`。最后如果 `i*8 != len`，说明还有不足 1 字节的尾位：读两侧最后一个字节，用 `m = (0x01u8 << (len - 8*i)) - 1` 生成低位掩码，两侧都 `& m` 后再算。这一步把填充位归零，是得到正确距离的最后一道闸。

### 第六步：popcount 指令与标量回退

`count_ones()` 本身会编译成 popcount 指令（x86 的 POPCNT/AVX512-VPOPCNTDQ、ARM 的 VCNT），但运行时选哪条路径由 `diskann-wide` 决定。`SIMDPopcount` trait 声明 `popcount_simd()`，V4/Neon 的具体向量类型用 intrinsic 实现（`_mm512_popcnt_epi8`、`vcntq_u8` 等）；`Emulated` 实现则逐 lane 调 `expected_popcount_()`（内部就是 `count_ones()`）。`resolve_architecture` 通过 `is_x86_feature_detected!` 检查一串 AVX-512 特性，缺任何一个就退到 V3 或 Scalar。因此同一份位距离代码，在新 CPU 上一次 intrinsic 完成，在老 CPU 上走标量循环——这就是选题里「按位计数走硬件指令还是退回标量的分叉」在源码里的位置。

### 第七步：把结果交给上层

`bitvector_op` 返回 `Ok(MV::new(s))`，`s` 是累计的差异位数。`Hamming` 的 `evaluate` 直接把这个结果暴露给调用方；通过 `AsFunctor<Hamming>`，量化器可以把 `Hamming` 作为 `DistanceFunction` 交给搜索路径。对粗筛场景，调用方拿 `u32` 差异数排序即可——数值越小越相似；对需要 similarity score 的场景，`auto_distance_function!` 保证 `Hamming` 同时满足两种接口，只是解释方向不同。

<figure class="wiki-viz" data-viz="diskann-binary-recall-curve" data-kind="curve-plot" data-title="位宽从一位升到四位时召回与内存的权衡曲线"></figure>

## 一次操作里数据怎么变

下面把「一批向量从 f32 到位码、再到距离排序」的数据流逐阶段列出。

| 阶段 | 输入 | 中间态 | 输出 |
|---|---|---|---|
| 分配 | 维度 len | `ceil(len/8)` 字节缓冲 | `BoxedBitSlice<1, Binary>` |
| 压缩 | `&[T]` + 阈值 | `v > T::default()` 判定 | 每维 1 位的码 |
| 填充 | 末字节 | 高 `(8 - len%8)` 位留零 | 按字对齐的完整字节 |
| 距离 | 两份码 | 64 位块异或 + popcount | 差异位数 `u32` |
| 掩码 | 末字节 | `m = (1<<(len%8))-1` | 剔除填充位后的正确计数 |
| 排序 | 距离数组 | `u32` 升序 | Top-k 候选 |

分配阶段只按维度算字节数，不依赖数据内容——这与需要训码本的 PQ 完全不同，二进制量化器可以在系统启动前就准备好缓冲池。

压缩阶段是最轻的路径：一次比较、一次位写入，没有浮点运算、没有分配、没有错误分支。对 `T = f32`，阈值就是 0；对 `T = i8/u8`，阈值也是 0，但输入本身已是整数。源码的单元测试覆盖长度 1 到 16 的向量，用随机打乱的 `[-10,-1,0,1,10]` 验证每个分量编码正确，是典型的边界覆盖。

距离阶段把两次浮点向量比较降成整数位运算：先按 64 位块读，再按字节读，最后掩码收尾。返回的是整数差异数，排序方向与自然相似度相反（差异越小越近）。整条链路没有补偿元数据、没有反量化——这是二值量化最省的地方，也是它精度最低的地方：一旦幅度被丢掉，任何「同号但幅度悬殊」的向量对都会被视为完全相似。

排序阶段通常由上层搜索路径完成：`Hamming` 通过 `AsFunctor` 实现 `DistanceFunction`，可以直接塞进图搜索的优先级队列；也可用 `PureDistanceFunction::evaluate` 静态调用做穷举筛选。因为返回的是 `u32`，排序只需整数比较，比浮点距离链更快。若业务需要 similarity score 而非「差异数」，调用方自己做 `max - distance` 的换算即可——库刻意不替你做这层语义转换，避免把 mathematical value 与 similarity score 混在一起。

### 把 1 位放进粗筛-重排管线

典型用法是两阶段：`BinaryQuantizer` 把全库压成 1 位码，用 `Hamming` 在候选池上做一次快速穷举，取 Top-N；再对这 N 个 id 回查全精度向量，用原度量重排得到最终 Top-k。这样绝大多数内存访问落在 1 位码上，只有少量走全精度。`Hamming` 的 `u32` 结果直接按升序取最小即可，不需要反量化——这正是 `decompress_into` 这类反向通道在正常查询路径里不被调用的原因。相比球形量化 1 位（带 `DataMeta` 补偿）的近似距离，纯位距离虽然更糙，但连补偿项的 load 都省了，适合候选池极大的第一遍筛选。

## 关键取舍

**32 倍压缩 vs 幅度全丢。** 768 维 f32 压到 96 字节，内存与带宽收益巨大；但两条同号向量不管幅度差多少，位码都一样。适合粗筛、重排前缩小候选集，不适合单独作为最终排序依据。

**位运算快 vs 召回塌得快。** 异或加 popcount 只需几条指令，延迟极低；但 1 位的信息量太少，高维数据上随机向量对的汉明距离集中在均值附近，区分度差。源码把它定位为「simple, training-free」的基线而非高精度方案。

**精确位距离 vs 近似内积。** 这里的 `Hamming` 对位码是精确的（数出来的就是差异位数），不需要球形量化那种 `DataMeta` 补偿。换来的是它只能表达符号一致性，无法还原原始内积。

**硬件分派 vs 可移植性。** V4 的 `_mm512_popcnt_epi8` 一次处理 64 字节，`Emulated` 逐 lane 循环；同一份逻辑靠 trait 分派适配不同 CPU，代价是多一层间接与一份 intrinsics 维护负担。

## 边界与常见误解

**误解一：以为二值量化会存两个浮点值。** 不会。`BinaryQuantizer` 只写 0/1 到位片，没有补偿元数据，也不重建向量。

**误解二：以为 `Binary` 与 `Unsigned<1>` 是一回事。** 不是。`Binary` 的语义是 `{-1, 1}`，域检查只接受 -1/1；`Unsigned<1>` 的域是 `[0,1]`，是普通无符号整数。两者都占 1 位，但距离公式不同。

**误解三：以为末字节的填充位不影响距离。** 会影响。若不用掩码 `(1<<(len%8))-1` 掩掉，填充的零会让所有向量在尾部「同号」，人为抬高相似度。`bitvector_op` 的最后一段就是干这件事。

**误解四：以为 popcount 一定走硬件指令。** 不一定。`diskann-wide` 探测 CPU 特性：V4 需要 `avx512vpopcntdq` 等一整套特性，缺一个就退到 V3 或 Scalar；`Emulated` 走标量循环。编译进指令不代表运行时一定选中。

**误解五：以为 `BinaryQuantizer` 的压缩会失败。** 不会。错误类型是 `Infallible`；唯一的前置条件是 `from.len() == into.len()`，不等时 panic 而不是返回 Err。

**误解六：以为 `SquaredL2` 对 `Binary` 位片也用异或计数。** 用异或计数的是 `Hamming`；`bits::SquaredL2` 配 `Unsigned<1>` 时也是异或计数（因为无符号 0/1 的差平方等于异或），但配 `Binary` 时语义不同——源码推荐 `Binary` 配 `Hamming`。

**误解七：以为 1 位就是全部。** 不是。quantization crate 还支持 2/3/4/8 位的 `Unsigned` 码，位数越高召回越好、内存越大。1 位是极端压缩点，只适合粗筛。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann-quantization/src/binary/quantizer.rs` | `BinaryQuantizer` / `compress_into` / `as_functor` | 阈值比较写入位片与距离函子 |
| `diskann-quantization/src/bits/slice.rs` | `Binary` / `BitSlice` / `Dense` / `encode_unchecked` | 一位码的表示与按字打包 |
| `diskann-quantization/src/bits/distances.rs` | `Hamming` / `bitvector_op` / `BitVectorOp` | 异或计数、分块扫描与尾位掩码 |
| `diskann-quantization/src/distances.rs` | `Hamming` / `MathematicalResult` | 距离 trait 与返回类型 |
| `diskann-wide/src/traits.rs` | `SIMDPopcount` / `popcount_simd` | popcount 的架构无关接口 |
| `diskann-wide/src/emulated.rs` | `Emulated` | 无原生指令时的标量回退 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：DiskANN3 Rust workspace 上游，二值量化与位距离实现出处。
- [Hamming distance（Wikipedia）](https://en.wikipedia.org/wiki/Hamming_distance)：异或后计数的距离定义与性质。
- [Intel Intrinsics 指南](https://www.intel.com/content/www/us/en/docs/intrinsics-guide/index.html)：`_mm_popcnt_epi8` / `_mm512_popcnt_epi64` 等硬件计数指令语义。

## 与主核 / AI 的关系

二值量化给主核（多模态数据库内核 `engine/db/`）与 AI 工程带来的启示集中在五条。

1. **极限压缩适合粗筛层，不适合终排。** 1 位码省 32 倍内存、距离只需整数运算，但丢了幅度。主核的多模态检索可以用它做第一遍候选收敛，再用全精度或高比特表示重排——「便宜的筛、昂贵的排」是分层索引的通用模式。

2. **把填充位的处理固化在距离核里。** 尾位掩码不是调用方的责任，而是 `bitvector_op` 的最后一段。主核的页内定长记录、agent 批量请求的 padding 都该遵循同一原则：布局产生的空洞由读取方统一处理，不给每个调用点留坑。

3. **运行时分派要有统一 trait 契约。** `SIMDPopcount` 让 V4/Neon/Emulated 实现同一接口，架构探测只在一个地方做。主核的执行器若要支持不同 CPU 的向量指令，也应当把分派集中到一个构造点，避免特性检测散落在热路径里。

4. **零状态组件最易复用。** `BinaryQuantizer` 没有字段、`compress_into` 没有错误分支，任何调用方拿它就能用。agent 系统里大量预处理步骤都可以做成这种「零配置、无失败」的纯函数组件，降低管线复杂度。

5. **已知边界要写进注释与测试。** `Infallible` 错误类型、填充位掩码、架构特性清单都在源码里有明确说明与单元测试。主核靠系统视图回答「当前状态如何」，DiskANN 靠类型系统与 intrinsics 注释回答「哪条路径在什么硬件上跑」；agent 平台两者都需要：既能观察运行时选择，也能在代码里追溯设计边界。
