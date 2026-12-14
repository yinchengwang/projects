---
project: diskann
feature: sq-compensated-distance
title: 标量量化的补偿距离：直接在两份压缩码上求距，误差靠预存补偿项修正
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/scalar/vectors.rs
    symbols: [Compensation, CompensatedVector, CompensatedVectorRef, MutCompensatedVectorRef, CompensatedSquaredL2, CompensatedIP, CompensatedCosineNormalized, evaluate_similarity]
  - path: diskann-quantization/src/scalar/quantizer.rs
    symbols: [ScalarQuantizer, AsFunctor, compress_into]
  - path: diskann-quantization/src/scalar/mod.rs
    symbols: [bit_scale, inverse_bit_scale, CompensatedIP, CompensatedSquaredL2]
  - path: diskann-quantization/src/distances.rs
    symbols: [check_lengths, UnequalLengths, MathematicalResult, Result]
---

# 标量量化的补偿距离：直接在两份压缩码上求距，误差靠预存补偿项修正

## 先讲个场景

你已经用 f13 的标量量化把上亿条向量从每维 4 字节压到了每维 1 字节，内存省下四分之三。现在要查一条查询向量的近邻。最天真的做法是：把每条候选的码解压回浮点向量，再算内积或平方距离。但解压要先做一次乘法加法、分配一块临时缓冲，而且每条候选都要做一遍——图搜索里一次查询要评估几千到几万个候选，解压开销会把量化省下来的内存收益全吃掉，延迟反而比不量化还高。

真正的问题在于平移：量化把原始向量变成了 `X ≈ a × X' + B`，这里 `X'` 是整数码、`B` 是逐维平移向量、`a` 是步长。如果你直接拿两份整数码 `X'`、`Y'` 算内积，得到的是 `a²<X',Y'>`，缺了 `a<X',B>`、`a<Y',B>`、`<B,B>` 三项——这三项既不是常数（前两项依赖具体向量），又不能忽略（它们和内积同量级）。平方距离倒是好办：`(X-Y)² = a²(X'-Y')²`，平移 `B` 相减时直接抵消，所以平方距离只需在整数码上算完再乘一个 `a²`。

DiskANN 的做法是**把补偿项在压缩时就算好、存进每条向量旁边**，求距时只需读码和一个预存的标量。内积公式变成"整数码点积 × a² + shift_square_norm + 两条向量各自的补偿项"；平方距离只需"整数码平方距离 × a²"，根本不用补偿项。这一页就讲清楚三种补偿函子怎么从量化器的参数构造出来、补偿系数怎么在压缩时算好、以及为什么求距必须按度量选函子。

<figure class="wiki-viz" data-viz="diskann-sq-comp-relate" data-kind="graph-relate" data-title="补偿函子与量化码、平移范数之间的依赖关系"></figure>

## 一句话职责

`ScalarQuantizer` 通过 `AsFunctor` 产出 `CompensatedSquaredL2`（只需 `scale²`）、`CompensatedIP`（`scale²` + `shift_square_norm`）与 `CompensatedCosineNormalized`（只需 `scale²`）三种距离函子，它们在 `CompensatedVectorRef` 的**整数码**上算距离，其中内积靠压缩时存进 `Compensation` 的 `a·<X',B>` 与量化器常量 `<B,B>` 修正，平方距离靠 `B` 相消只需乘 `a²`，结果用 `check_lengths!` 校验长度后返回。

## 机制是什么

### 补偿项从哪里来：压缩时顺手算的内积

f13 讲过 `ScalarQuantizer` 有两个 `CompressInto` 实现。写进普通 `MutBitSlice` 的那个不算补偿；写进 `MutCompensatedVectorRef` 的那个在 `compress` 的逐维回调里多做一件事：`dot = code.mul_add(self.shift[index], dot)`，把 `X'` 与 `B` 的逐维乘积累加，循环结束后 `into.set_meta(Compensation(self.scale * inverse_bit_scale::<NBITS>() * dot))`。因为 `scale × inverse_bit_scale::<NBITS>() = dyn / (2^n-1) = a`，这个元数据存的正是 `a·<X',B>`——**内积公式里那条依赖具体向量的补偿项，在压缩那一刻就算好了**。求距时不必回头读原向量，只要读码和这个标量。

### 三条公式与它们的常量

`vectors.rs` 的模块文档把代数写得很清楚。设 `X = a×X' + B`、`Y = a×Y' + B`：

| 度量 | 整数域运算 | 补偿/常量 | 还原公式 |
|---|---|---|---|
| 平方 L2 | `<X',Y'>` 之差的平方和 `Σ(X'-Y')²` | 只需 `a²` | `a² · Σ(X'-Y')²` |
| 内积 | 整数点积 `<X',Y'>` | `a²`、` <B,B>`、两条 `a<X',B>` | `a²<X',Y'> + <B,B> + a<X',B> + a<Y',B>` |
| 归一化余弦 | 整数平方距离 `Σ(X'-Y')²` | 只需 `a²`，再假设单位范数 | `1 - a²Σ(X'-Y')² / 2` |

平方距离之所以不需要补偿项，是因为平移 `B` 在相减时抵消：
`(aX'+B) - (aY'+B) = a(X'-Y')`,平方后 `a²(X'-Y')²`。内积之所以麻烦，是因为展开后 `B` 以乘积形式留下三项。归一化余弦再进一步：单位向量下 `<X,Y> = 1 - 距离²/2`，所以平方距离本身就排序等价，源码注释明说 `squared L2 may serves as a stand-in for cosine normalized as ordering is preserved`。

### 它不解决什么

- **不校验量化器一致性。** 三个函子的 `Validity` 段都写"结果只在 x、y 和 Self 属于同一量化器时有意义"，但函子自己查不了这件事。跨量化器的向量混用会得到数值上合法、语义上错误的距离——`ScalarQuantizer::compare`（f13）是给调用方主动校验用的。
- **不解压。** 任何函子都不把码还原成浮点，`CompensatedVector` 里只有位切片加一个 `Compensation` 标量。
- **不处理长度不一致以外的错误。** `check_lengths!` 只查 `x.len() == y.len()`，失败返回 `UnequalLengths`；它不查量纲、不查位宽是否匹配——那是类型系统（泛型 `NBITS`）的事。
- **不统一相似度符号。** 内积的 `MathematicalResult` 返回数学内积，但 `Result<f32>` 实现返回它的**负值**（因为相似度分数是内积的相反数）。余弦反过来：`MathematicalResult` 返回相似度，`Result` 返回 `1 - similarity` 的距离。调用方要看清用的是哪个返回类型。

### 上下游是谁

- **上游**：`ScalarQuantizer::as_functor()` 按目标类型构造函子；`CompressInto` 把向量压成 `CompensatedVector<NBITS>` 并写好 `Compensation`。
- **下游**：`DiskANNIndex` 的图搜索用这些函子评估候选距离；`diskann-disk` 的 PQ scratch 与磁盘搜索也走同一套距离抽象。
- **邻居**：`diskann-quantization/src/distances.rs` 提供 `SquaredL2`、`InnerProduct`、`Cosine`、`Hamming` 的位切片实现与 `check_lengths!`；`diskann-vector` 提供 `PureDistanceFunction` / `DistanceFunction` trait 与 `MathematicalValue` 包装。

## 数据结构长什么样

### Compensation：一个 f32 元数据

```rust
#[repr(transparent)]
pub struct Compensation(pub f32);
```

它是 `bytemuck::Pod`/`Zeroable` 的零大小包装，值是 `a·<X',B>`。`CompensatedVector<NBITS>` 本质上是 `meta::Vector<NBITS, Unsigned, Compensation>`——位切片加一个元数据标量。`CompensatedVectorRef<'a, NBITS>` 与 `MutCompensatedVectorRef<'a, NBITS>` 是对应的借用视图，它们保留底层指针，可以在不改分配的前提下改码或改补偿值。源码示例演示：把一个 4 位补偿向量的第 0 位设为 10、元数据设为 `Compensation(1.0)`，原分配同步可见。

### 三个函子的字段

| 函子 | 字段 | 由 `AsFunctor` 怎么填 |
|---|---|---|
| `CompensatedSquaredL2` | `scale_squared: f32` | `scale × scale` |
| `CompensatedIP` | `scale_squared`、`shift_square_norm: f32` | `scale²` 与量化器的 `shift_square_norm()` |
| `CompensatedCosineNormalized` | `scale_squared: f32` | `scale × scale` |

三个都能用 `::new(...)` 手工构造——源码测试里就是直接 `CompensatedIP::new(alpha*alpha, beta.iter().map(|&i| i*i).sum())`，绕开量化器做代数正确性验证。这 handy 的一点是：函子只依赖两个标量，不需要量化器对象本身，所以可以被 `Copy` 到热循环里按值传递。

### 两个返回类型：`MathematicalResult` 与 `Result`

`distances.rs` 定义 `MathematicalResult<T> = Result<MathematicalValue<T>, UnequalLengths>` 与 `Result<T> = Result<T, UnequalLengths>`。每个函子都实现两版 `evaluate_similarity`：`MathematicalResult` 版返回带 `MathematicalValue` 包装的"数学值"，`Result` 版调用前者再做一次符号/翻转处理返回裸 f32。以 `CompensatedIP` 为例，`Result` 版是 `Ok(-v.into_inner())`；`CompensatedCosineNormalized` 的 `Result` 版是 `Ok(1.0 - v.into_inner())`。

### `check_lengths!`：长度校验宏

`check_lengths!(x, y)` 展开成"取 x.len()，若与 y.len() 不等返回 `Err(UnequalLengths)`，否则返回长度"。它是每个函子 `evaluate_similarity` 的第一行，把维度不匹配的 panic 变成可恢复的 `UnequalLengths` 错误。源码注释把它标为 `Upcoming return type for distance functions to allow graceful failure instead of panicking`——这是从"越界 panic"向"显式错误"迁移的一步。

### VectorBase：位切片与元数据的统一容器

`meta/vector.rs` 里的 `VectorBase<NBITS, Repr, Ptr, T, Perm>` 是三种持有形态的共同底座，只有两个字段：`bits: BitSliceBase<NBITS, Repr, Ptr, Perm>` 与 `meta: T`。`len()` 返回 `self.bits.len()`，即维度数；`vector()` 借出只读的 `BitSlice`，`vector_mut()` 借出可写的 `MutBitSlice`；`meta()` 读出元数据，`set_meta()` 写入。三种别名都是这个底座的特化：`CompensatedVector` 用 owned 指针自己分配、`CompensatedVectorRef` 用借用指针只读参考、`MutCompensatedVectorRef` 用借用指针可写参考。`new_boxed(len)` 只在 owned 版本上定义——它调 `BitSliceBase::new_boxed(len)` 分配字节、把元数据用 `T::default()`（即 `Compensation(0.0)`）初始化。

这个结构解释了两件事。其一，`check_lengths!` 查的 `.len()` 来自位切片，与元数据无关，所以两条向量维度相同但补偿值不同仍可求距。其二，`reborrow()` / `reborrow_mut()` 保留底层指针——源码测试显式断言 `v_ref.vector().as_ptr() == ptr`，即借用视图和原向量共享同一块内存。所以 `MutCompensatedVectorRef` 里改了码或 `set_meta`，原 `CompensatedVector` 立刻可见；压缩函数正是靠这一点把补偿值写进调用方传入的借用视图。

### `canonical_bytes`：持久化布局

`VectorBase::canonical_bytes(count)` 返回 `slice_bytes(count) + size_of::<T::Target>()`：码位切片所需字节数加上一个元数据的大小。对 `CompensatedVector<8>` 来说就是每维 1 字节再加 4 字节补偿。这个方法是 `VectorRef::from_canonical_back` / `VectorMut::from_canonical_back_mut` 的逆运算——把一段连续字节按"码在前、元数据在后"的规范布局解释成向量。它让压缩态能被原样写盘或跨进程传递而不丢补偿项：读回来时码和 `a<X',B>` 一起恢复，求距公式的四个分量仍然齐全。这一点对磁盘索引尤其重要——搜索期从 SSD 读出的就是这种规范字节流，函子直接在其上算距离。

<figure class="wiki-viz" data-viz="diskann-sq-comp-branch" data-kind="flow-chart" data-title="内积与平方距离两条补偿公式的分叉"></figure>

## 怎么实现的

### 第一步：三个 `AsFunctor` 实现把量化器变成函子

`ScalarQuantizer` 对三个函子各实现一次 `AsFunctor`。`CompensatedSquaredL2` 与 `CompensatedCosineNormalized` 只需 `scale * scale`；`CompensatedIP` 额外传 `self.shift_square_norm()`。这个构造很轻，只有标量乘法，所以图搜索每次查询前调一次、然后按值复用即可。`shift_square_norm` 在 f13 的 `ScalarQuantizer::new` 里就算好了，这里只是读字段。

### 第二步：平方距离函子在整数码上算，再乘 `a²`

`CompensatedSquaredL2` 的 `MathematicalResult` 实现先 `check_lengths!`，再 `SquaredL2::evaluate(x.vector(), y.vector())`——注意传的是 `x.vector()`，即位切片形式的整数码，不是浮点向量。得到 `u32` 的平方距离后，`let bit_scale = inverse_bit_scale::<NBITS>() * inverse_bit_scale::<NBITS>()`，最后 `result = bit_scale * self.scale_squared * squared_l2`。这就是 `a² · Σ(X'-Y')²`，平移 `B` 完全不参与。注释说 `This should constant-propagate`：两个 `inverse_bit_scale` 都是编译期常量，编译器会把乘积折成一个常数，运行时只剩一次乘法。

### 第三步：内积函子把三项补偿合在一次 `mul_add` 里

`CompensatedIP` 的实现先算整数点积 `<X'_int, Y'_int>`（返回 `u32`），同样算出 `bit_scale = inverse_bit_scale²`。关键一行：

```rust
let result = (bit_scale * self.scale_squared)
    .mul_add(product as f32, self.shift_square_norm)
    + (y.meta().0 + x.meta().0);
```

`(bit_scale × scale²)` 就是 `a²`；`mul_add(product, shift_square_norm)` 一次完成 `a²<X',Y'> + <B,B>`；再加两条向量的 `meta().0`（各自的 `a<X',B>`），得到完整内积。设计上刻意用 `mul_add` 把乘法和加法合成一次浮点运算，减少一次舍入。整个表达式只读码、两个函子标量、一个共享常量和两条元数据——**全程不碰原向量**。

### 第四步：符号翻转把数学内积变成相似度距离

`CompensatedIP` 的 `Result<f32>` 实现调用 `MathematicalResult` 版，然后 `Ok(-v.into_inner())`。为什么要取负？DiskANN 的距离约定是"值越小越近"，而内积越大表示越相似，所以把内积取负当距离。模块文档里端到端示例验证：两条 `[-1,-1,-1,-1,-1]` 与 `[1,1,1,1,1]` 的 8 位压缩向量，内积函子的数学结果应该是 5.0（示例断言 `|distance - 5.0| < 0.00001`），而 `Result` 版给的是 -5.0。调用方必须清楚自己拿到的是哪一个。

### 第五步：余弦函子借用平方距离的排序

`CompensatedCosineNormalized` 的实现只用 `SquaredL2::evaluate(x.vector(), y.vector())`，`l2 = bit_scale × scale² × squared_l2`，最后 `result = 1.0 - l2 / 2.0`。源码注释推导：单位向量下 `p = ||X||² + ||Y||² - 2<X,Y> = 2 - 2<X,Y>`，于是 `<X,Y> = 1 - p/2`。这个函子默认向量已归一化（这正是 `CosineNormalized` 度量的前提），不额外做除法。`Result` 版再翻成 `1 - similarity`。测试里把它和"重建向量的平方距离 → `1 - l2/2`"对照，验证误差在容差内。

### 第六步：长度校验先于任何计算

三个函子的 `MathematicalResult` 实现第一行都是 `check_lengths!(x, y)?`。若两条向量维度不同，直接返回 `UnequalLengths`，不做任何位切片读取。这避免了维度不匹配时的越界读取或 garbage 结果。注意它查的是 `CompensatedVectorRef` 的 `.len()`，也就是码长（维度），与位宽无关——位宽由泛型 `NBITS` 在编译期固定，两条向量若 `NBITS` 不同根本无法传进同一个函子调用（类型不匹配）。

### 第七步：测试怎么证明补偿是对的

`vectors.rs` 的测试 `test_unsigned_compensated` 用随机生成的 `alpha`（模拟 `a`）、`beta`（模拟 `B`）、整数码 `X'`/`Y'`，先按 `x = alpha × xp × inverse_bit_scale + beta` 重建全精度向量，再把"在全精度向量上算出的距离"与"补偿函子在码上算出的距离"对比，要求相对误差或绝对误差小于容差。关键的三处对照：平方距离用 `CompensatedSquaredL2::new(alpha*alpha)`，内积用 `CompensatedIP::new(alpha*alpha, sum(beta²))`，余弦用 `CompensatedCosineNormalized::new(alpha*alpha)`。测试还断言 `MathematicalResult` 与 `Result` 版的关系（内积互为相反数、余弦满足 `1 - v`）。这套测试把代数公式钉死在代码里，是改补偿逻辑时的护栏。

<figure class="wiki-viz" data-viz="diskann-sq-comp-error-curve" data-kind="curve-plot" data-title="位数下降时补偿距离与原距离的偏差曲线"></figure>

## 一次操作里数据怎么变

沿用 f13 的例子：量化器 `scale = 8`、`shift = [46, -24, -4, -4]`、`shift_square_norm = 2724`、`S = 2.0`。两条向量 `x = [52, -19, 0.6, -0.6]`、`y = [50, -20, 0.5, -0.5]`，8 位码分别是 `X' = [191, 159, 148, 108]`、`Y' = [128, 128, 142, 113]`（按 `round((v - shift) × 255 / 8)` 算出）。

| 步 | 读什么 | 算出什么 |
|---|---|---|
| 1 | 两条码的位切片 | 整数平方距离 `Σ(X'-Y')²`、整数点积 `<X',Y'>` |
| 2 | `x.meta().0 = a<X',B>`、`y.meta().0 = a<Y',B>` | 各自的补偿标量 |
| 3 | 函子常量 `a² = (8/255)²`、` <B,B> = 2724` | 还原系数 |
| 4 | `CompensatedSquaredL2` | `a² · Σ(X'-Y')²` |
| 5 | `CompensatedIP`（数学值） | `a²<X',Y'> + <B,B> + x.meta().0 + y.meta().0` |
| 6 | `Result<f32>` 版 | 内积取负、余弦取 `1 - sim` |

### 补偿项怎么把内积拉回正确值

先算 `a = 8/255 ≈ 0.03137`。`meta_x = a·<X',B> = 0.03137 × 3946 ≈ 123.77`（f13 已算出 `<X',B> = 3946`）。`meta_y` 同理按 `Y'` 与 `B` 算。整数点积 `<X',Y'> = 191×128 + 159×128 + 148×142 + 108×113 = 24448 + 20352 + 21016 + 12204 = 78020`。于是 `a²<X',Y'> ≈ 0.000984 × 78020 ≈ 76.8`，加上 `<B,B> = 2724` 与两条补偿项，得到还原后的内积。关键是这四项加起来的量级与原向量直接算内积相当——如果漏掉补偿项，只剩 76.8，与真实值差了三个数量级，排序完全错乱。这解释了为什么"直接拿整数码算内积"是错的，也解释了为什么补偿必须存进每条向量。

### `mul_add` 为什么能省一次舍入

`(bit_scale × scale²).mul_add(product, shift_square_norm)` 把 `a² × 整数点积 + <B,B>` 合成一次浮点乘加。普通写法要先把乘积舍入成 f32、再加 `<B,B>` 再舍入一次；`mul_add` 用一次舍入完成，误差更小。这在补偿公式里尤其重要：`<B,B>` 往往比 `a²×点积` 大两三个数量级（本例 2724 vs 76.8），先舍入乘积再加常数会丢掉乘积低位，而 `mul_add` 保住了它。两条补偿项最后用普通加法接上，因为它们的量级与 `<B,B>` 相当，低位丢失影响很小。

### 从码到距离的完整数据流

把整条链串起来看：压缩时 `compress_into` 逐维算码、在回调里累加 `<X',B>`、乘 `a` 存进 `Compensation`；求距时函子读两条位切片算整数点积、读函子里的 `scale²` 与 `shift_square_norm`、读两条元数据，几次标量运算就得到还原距离。中间没有任何一次对原向量的访问，也没有一次堆分配。这正是"压缩态直接参与图搜索"的完整含义——索引驻留的是码和元数据，候选评估全在整数域完成。对照 f13 的训练与编码，三步（训练出参数、编码存码与元数据、求距读码用函子）各自独立，参数只在训练时算一次，之后全程复用。

### 符号翻转的实际影响

`Result<f32>` 版把数学内积取负当距离，意味着内积越大的候选距离值越负。图搜索的优先队列按"距离小者近"排序，所以负得越多的排得越前——这与余弦距离的"越小越近"约定一致。但如果上层直接把 `Result` 值当"相似度"用（以为越大越近），排序会完全反过来。`MathematicalResult` 版保留数学内积正值，更适合做代数验证与测试对照；测试里两套都断言（`assert_eq!(got.into_inner(), got_f32)` 对平方距离、`assert_eq!(-got.into_inner(), got_f32)` 对内积），把符号关系钉死。调用方选哪个返回类型，本质上是在选"数学内积"还是"索引距离"，这一步没有自动转换。

### 平方距离为什么只要一个乘法

`Σ(X'-Y')² = (191-128)² + (159-128)² + (148-142)² + (108-113)² = 3969 + 961 + 36 + 25 = 4991`。乘 `a² ≈ 0.000984` 得约 4.91，这就是还原后的平方距离。平移 `B` 在相减时抵消，所以不需要任何补偿项——这也是为什么只做 L2 距离时可以用 f13 那个不算补偿的 `CompressInto` 重载，省掉压缩时的点积累加。选择哪个重载，取决于下游要算内积还是平方距离：这个决定必须在压缩时就做对，因为补偿项无法事后补算（除非回头读原向量）。

## 关键取舍

### 取舍一：存补偿项 vs 压缩时全精度解压

每条向量多存一个 f32 补偿值，相对每维 1 字节的码，维度 128 时只多 4 字节（约 3% 开销）。换来的是求距时零解压——只读码和标量。如果选择不存补偿、求距时临时解压，虽然省了这 3%，但每次距离计算要做 O(d) 次乘加和一次内存分配，在几万候选的搜索里完全不可接受。这是**用极小存储换巨大查询收益**的典型。

### 校验代价可以忽略

`check_lengths!` 每次求距只做一次整数比较，相对整数点积或平方距离的 O(d/word) 位运算可以忽略。它把维度不匹配从"越界读位切片"变成 `Err(UnequalLengths)`——后者是可恢复错误，查询线程可以继续服务下一条请求。在在线检索服务里，这个差别决定了一条坏查询是拖垮整个进程还是只返回一条错误。

### 位宽错误在编译期就被挡住

`CompensatedVector<NBITS>` 的 `NBITS` 是类型参数，不同位宽的向量是不同类型，传进同一个 `evaluate_similarity` 会因类型不匹配直接编译失败。这意味着"4 位码和 8 位码混算"这类事故根本无法发生——它不需要运行时检查，也不是靠注释提醒。这是 DiskANN 在量化层最彻底的一次"用类型消错误"，与 f13 的 `Positive<f64>`、PiPNN 的 `NonZeroUsize` 一脉相承。代价是位宽必须在编译期确定，运行时按数据动态选位宽需要泛型分发或枚举包装。

### 取舍二：全局 `a²` vs 逐维还原

补偿公式能用 `a²` 一个标量还原，前提是 f13 选择了"逐维平移 + 全局步长"。如果当初选了逐维步长，这里就得用一堆逐维权重，补偿项也会变成向量。f13 把量化质量让了一点给距离可算性，f14 这里把这个决定的收益兑现了——两页合起来才能看清这个跨页取舍的全貌。

### 取舍三：内积存元数据，平方距离不存

`CompressInto` 的两个重载刻意分开：只做 L2 时用普通位切片、不算补偿，压缩更快；做内积时用补偿向量、多算一个点积。把"要不要补偿"做成编译期重载而不是运行时开关，让不需要补偿的路径零开销。代价是调用方必须提前知道下游度量——这在图索引里通常成立（度量在建索引时固定）。

### 取舍四：`MathematicalValue` 包装与符号约定

`MathematicalResult` 用 `MathematicalValue<T>` 包装"数学值"，`Result` 给"相似度距离值"，两者符号相反。这保留了代数公式的清晰（文档里的推导都是数学内积），同时满足索引"越小越近"的约定。代价是调用方要分清两个返回类型——选错会拿到符号相反的距离，排序完全颠倒。这是把"语义正确性"交给类型系统的又一次尝试，但两个类型都叫 `evaluate_similarity`，区分只能靠返回类型标注，仍有踩坑空间。

## 边界与常见误解

**误解一：以为补偿函子会解压码。** 不会。三个函子全程只操作整数位切片与标量常量，`vectors.rs` 里没有任何 `decompress`。补偿项在压缩时算好存进元数据，求距直接读。

**误解二：以为平方距离也需要补偿项。** 不需要。`B` 在相减时抵消，只需 `a² × 整数平方距离`。只有内积才需要 `<B,B>` 与两条 `a<X',B>`。

**误解三：以为 `<B,B>` 是每条向量各存一份。** 不是。它是量化器的全局常量 `shift_square_norm`，通过 `CompensatedIP` 函子持有，所有向量共用。每条向量只存自己的 `a<X',B>`。

**误解四：以为 `Compensation` 存的是 `<X',B>`。** 它存的是 `a × <X',B>`——`quantizer.rs` 的回调乘了 `scale × inverse_bit_scale::<NBITS>() = a`。少了这个 `a`，补偿项量级不对。

**误解五：以为三个函子的 `Result` 返回值方向一致。** 不一致。内积的 `Result` 是数学内积取负（相似度越大、距离值越负）；余弦的 `Result` 是 `1 - similarity`。要看清 `MathematicalResult` 与 `Result` 两版的差别。

**误解六：以为函子会检查两条向量来自同一量化器。** 不会。`Validity` 段只声明"结果仅在同一量化器下有意义"，实际校验要靠调用方主动调 `ScalarQuantizer::compare`。混用会得到数值合法、语义错误的结果。

**误解七：以为 `check_lengths!` 查位宽。** 它只查码长（维度）。位宽由泛型 `NBITS` 在编译期固定，不同位宽的向量类型不同，根本传不进同一个函子——这是类型系统查的，不是运行时宏查的。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann-quantization/src/scalar/vectors.rs` | `Compensation` | 存 `a<X',B>` 的 f32 元数据 |
| `diskann-quantization/src/scalar/vectors.rs` | `CompensatedVector` / `CompensatedVectorRef` / `MutCompensatedVectorRef` | 码位切片加元数据的三种持有形态 |
| `diskann-quantization/src/scalar/vectors.rs` | `CompensatedSquaredL2` | `a² × 整数平方距离`，无补偿项 |
| `diskann-quantization/src/scalar/vectors.rs` | `CompensatedIP` | `a²<X',Y'> + <B,B> + 两条补偿` |
| `diskann-quantization/src/scalar/vectors.rs` | `CompensatedCosineNormalized` | `1 - a²·整数平方距离/2` |
| `diskann-quantization/src/scalar/quantizer.rs` | `AsFunctor` | 三个函子的构造入口 |
| `diskann-quantization/src/scalar/quantizer.rs` | `compress_into` | 补偿版重载在压缩时算 `<X',B>` |
| `diskann-quantization/src/distances.rs` | `check_lengths` / `UnequalLengths` | 长度校验与可恢复错误 |
| `diskann-quantization/src/scalar/mod.rs` | `bit_scale` / `inverse_bit_scale` | 整数域与还原系数的常量换算 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：DiskANN3 Rust workspace 的上游项目，`diskann-quantization` 补偿距离实现的出处。
- [DiskANN 项目 Wiki（论文与机制总览）](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)：压缩态搜索与磁盘索引量化背景。
- [DiskANN 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)：PQ/标量压缩态下近似距离搜索的原始论文。
- [标量量化的信号处理背景](https://en.wikipedia.org/wiki/Scalar_quantization)：量化误差与步长还原的通用概念。

## 与主核 / AI 的关系

补偿距离与主核（多模态数据库内核 `engine/db/`）的"在压缩态直接运算"在思路上同构，但可观测性与契约校验的落点仍差一截。五条启示如下：

1. **把运算下沉到压缩态要有代数支撑。** DiskANN 能全程不解压，是因为 f13 的变换是"加法平移 + 乘法缩放"这种可分解形式，内积才能拆成整数点积加三个补偿项。给 agent 设计压缩记忆时，先确认目标运算（内积/距离）在压缩域里是否有闭式还原，否则压缩省的内存会被解压吃回去。

2. **预计算常量要放在正确的层级。** `<B,B>` 是量化器级常量、经函子共享；`a<X',B>` 是向量级元数据、随码存储。把常量放对层级，求距时才只需一次乘法加两个标量加法。agent 系统里的缓存与索引元数据也应按"共享 vs 逐项"分层，而不是一律塞进对象或一律全局。

3. **契约正确性不能只靠注释。** 三个函子的 `Validity` 段写明"仅同一量化器有效"，但代码不校验，靠调用方主动调 `compare`。对照主核的系统视图，这种"靠调用方自觉"的契约在 agent 平台里尤其危险——跨批次加载的向量混用量化器是真实事故源，应当把量化器身份编进类型或索引元数据强制校验。

4. **错误要可恢复而不是 panic。** `check_lengths!` 把维度不匹配从 panic 变成 `UnequalLengths`，这是从"崩掉查询线程"向"返回可处理错误"的迁移。给 agent 写检索服务时，任何来自外部输入的维度/参数错配都应走可恢复错误路径，而不是让一次坏查询拖垮整个服务。

5. **符号约定要写进类型或文档。** `MathematicalResult` 与 `Result` 两版方向相反，选错会排序颠倒。这是两页连续暴露出的模式：DiskANN 在"类型安全"上做了很多努力（`Positive`、`NonZeroUsize`、泛型位宽），但在"语义方向"这类容易混淆的约定上仍靠调用方记牢。agent 系统里凡是"越小越好 vs 越大越好"混用的地方，都应当用新类型或命名把方向钉死，而不是靠注释提醒。
