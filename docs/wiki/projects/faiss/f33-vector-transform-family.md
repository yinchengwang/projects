---
project: faiss
feature: vector-transform-family
title: VectorTransform 变换家族：PCA 降维、ITQ 旋转与归一化
page_type: feature
schema_version: 2
refs:
  - path: faiss/VectorTransform.h
    symbols: [VectorTransform, LinearTransform, PCAMatrix, ITQMatrix, ITQTransform, NormalizationTransform, CenteringTransform, RemapDimensionsTransform, RandomRotationMatrix, OPQMatrix]
  - path: faiss/VectorTransform.cpp
    symbols: [VectorTransform, LinearTransform, PCAMatrix, prepare_Ab, eig, ITQMatrix, ITQTransform, NormalizationTransform, fvec_renorm_L2, apply_noalloc]
  - path: faiss/index_factory.cpp
    symbols: [parse_VectorTransform, index_factory_sub]
---

# VectorTransform 变换家族：PCA 降维、ITQ 旋转与归一化

## 先讲个场景

你手上有一批 768 维的浮点向量，准备用 PQ 压缩。直接切段量化，重构误差大得没法接受——因为相邻维度之间相关性强，能量集中在少数方向，均匀切段把能量摊薄到了每一段。你听说「先降维再量化」能救，于是想加一道 PCA。可 PCA 之后向量均值不在原点、尺度也变了，二值量化又要求各维方差接近，于是还得旋转、归一化。

faiss 把这类「建索引前的预处理」统一抽象成 `VectorTransform`：一个变换对象有输入维度 `d_in`、输出维度 `d_out`、一个 `is_trained` 标志和一组 `train` / `apply_noalloc` / `reverse_transform` 方法。PCA、ITQ、归一化、中心化、随机旋转、维度重排、OPQ 全都实现这套接口，还能用 `index_factory` 的 `PCA64,` 这类前缀字符串直接拼进索引。

问题是这几类变换并不正交：ITQ 内部就串了「归一化 → PCA → 旋转」三步，`PCAMatrix` 又能选白化与随机旋转，`NormalizationTransform` 只支持 L2 且不可逆。这一页讲清每个变换各自改变向量的什么、`train` 到底在算什么、以及串起来时顺序为什么敏感。

## 一句话职责

`VectorTransform` 是 faiss 的向量预处理抽象：`train` 从代表性样本里学出参数（`PCAMatrix` 学均值与主方向、`ITQMatrix` 用交替 SVD 学正交旋转、`NormalizationTransform` 无需训练），`apply_noalloc` 把 d_in 维输入映射成 d_out 维输出，`reverse_transform` 尝试还原；它由 `IndexPreTransform` 串成链，在 add 与 search 两个方向共用。

## 机制是什么

### 接口只有四个动作，责任分得很清

`VectorTransform` 的构造把 `is_trained` 初始化为 `true`——语义与 `Index` 一致：「默认不需要训练」。需要学参数的子类在自己的构造函数里改回 `false`：`CenteringTransform`、`ITQTransform` 都这么做，`PCAMatrix` 依赖基类默认（因为构造时还没决定是否要训练数据，实际 `train` 后才置 true）。`train` 的默认实现是空的，`apply` 分配输出缓冲再调纯虚的 `apply_noalloc`，`reverse_transform` 默认抛异常，注释明说「可能没实现或只返回近似结果」。

`check_identical` 是给索引合并用的：`IndexPreTransform` 合并两个索引时要确认它们的变换链相同，否则合并后同一条向量会被两种不同的方式解释。每个变换子类都要重写它，逐个字段比——`NormalizationTransform` 比 `norm`，`ITQTransform` 比 `mean` 与合并后的矩阵。

### 三种变换改变的不是同一件事

`PCAMatrix` 管**降维与去相关**：它把向量投影到协方差矩阵的前 d_out 个特征向量上，输出维度可以小于输入维度。`ITQMatrix` 管**旋转以适配二值量化**：它是 d 维到 d 维的正交变换，不改变维度，只重新安排各维的方差分布，让符号量化后的角度失真最小。`NormalizationTransform` 管**量纲统一**：把每个向量缩放到 L2 范数等于 2，不改变维度、不需要训练、且明确不可逆。

| 变换 | d_in → d_out | 需要训练 | 可逆 | 改变什么 |
|---|---|---|---|---|
| `PCAMatrix` | 可降维 | 是（`train` 求均值与主方向） | 正交时可逆 | 去均值、旋转到主轴、可白化 |
| `ITQMatrix` | d → d | 是（交替 SVD 最多 `max_iter` 轮） | 正交可逆 | 方差重新分配，利于符号量化 |
| `NormalizationTransform` | d → d | 否 | 否（注释称 identity 近似） | L2 范数统一到 `norm` |
| `CenteringTransform` | d → d | 是（学 `mean`） | 是 | 只减均值 |
| `RemapDimensionsTransform` | 任意 | 否 | 排列时可逆 | 重排维度、插零或截断 |

### 线性变换是共同骨架

`LinearTransform` 实现 `y = A * x + b`，`A` 是 `d_out × d_in` 的矩阵，`b` 是长度 d_out 的偏置。`PCAMatrix`、`ITQMatrix`、`RandomRotationMatrix`、`OPQMatrix` 都继承它，区别只在 `train` 怎么填 `A` 与 `b`。`is_orthonormal` 标志决定 `reverse_transform` 能否使用——只有 `A` 的行正交时才用 `A^T` 还原，`PCAMatrix::prepare_Ab` 在 `eigen_power == 0` 时把它置真。`transform_transpose` 计算 `x = A^T * (y - b)`，注释明确它「is reverse transform if A has orthonormal lines」。

<figure class="wiki-viz" data-viz="faiss-vt-family-matrix" data-kind="matrix-grid" data-title="各类 VectorTransform 与适用场景的对照矩阵：降维、二值、量纲各占一格"></figure>

## 数据结构长什么样

### `VectorTransform` 基类字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `d_in` | `int` | 输入维度 |
| `d_out` | `int` | 输出维度 |
| `is_trained` | `bool` | 默认 `true`，需要训练的子类构造时改回 `false` |

### `LinearTransform` 的矩阵与偏置

```cpp
struct LinearTransform : VectorTransform {
    bool have_bias;
    bool is_orthonormal;
    std::vector<float> A;   // d_out * d_in
    std::vector<float> b;   // d_out
};
```

`A` 按行存：第 i 行是输出第 i 维对全部输入维的权重。`apply_noalloc` 对每个输入向量算 `xt[i] = sum_j A[i][j] * x[j] + b[i]`，`have_bias` 为假时不加偏置。

### `PCAMatrix` 的状态

`mean`（长 d_in）、`eigenvalues`（协方差特征值）、`PCAMat`（d_in × d_in 的特征向量矩阵）、以及基类继承来的 `A`、`b`。四个旋钮：`eigen_power`（0 不白化，-0.5 完全白化，按 `eigenvalues^eigen_power` 缩放）、`epsilon`（白化时加到特征值上避免除零）、`random_rotation`（是否在 PCA 后再乘一个随机旋转）、`balanced_bins`（把输出特征向量按能量贪心分到若干箱，用于 PQ 子量化器能量均衡）、`max_points_per_d`（训练样本上限，按维度倍数计）。

### `ITQTransform` 的串联状态

`ITQTransform` 自己不是 `LinearTransform`，而是 `VectorTransform` 的子类，持有四个成员：`mean`、`do_pca`、`itq`（一个 `ITQMatrix`）、`pca_then_itq`（合并后的 `LinearTransform`）。构造时若 `do_pca == false` 就强制 `d_in == d_out`，否则抛「input and output dimensions must match when PCA is disabled」。训练结束后真正用于 `apply_noalloc` 的只有 `pca_then_itq`，它就是一条预合并好的线性变换。

### `NormalizationTransform` 与 `CenteringTransform`

`NormalizationTransform` 只有一个 `norm` 字段（默认 2.0），`apply_noalloc` 只支持 `norm == 2.0`：先 memcpy 输入到输出，再 `fvec_renorm_L2` 就地归一化，其他值抛「not implemented」。`reverse_transform` 也是 memcpy——注释写得很直白「Identity transform since norm is not revertible」，即还原只是复制，丢掉的范数回不来。默认构造把 `d_in`、`d_out`、`norm` 都设成 -1，是从序列化恢复时才用的占位。

`CenteringTransform` 持有一个 `mean`，构造时 `is_trained = false`，`train` 逐维求均值，`apply_noalloc` 减均值、`reverse_transform` 加均值——这是少数真正可逆的变换。

### 字段之间的维度约束

这些变换的字段不是各填各的，彼此有硬约束，错了就在训练或 apply 时抛异常。`LinearTransform::A` 的长度必须等于 `d_out * d_in`，`b` 的长度必须等于 `d_out`；`PCAMatrix::prepare_Ab` 开头就检查 `d_out * d_in <= PCAMat.size()`，不够就抛「PCA matrix cannot output %d dimensions from %d」。这意味着 `d_out` 不能比 `PCAMat` 装下的特征向量还多——训练样本少于维度时 `PCAMat` 只有 `d_in * n` 长，输出维度就受限在第 n 个主方向以内。

`balanced_bins` 要求 `d_out % balanced_bins == 0`，否则「output dimension must be divisible by balanced_bins」；它和 `random_rotation` 互斥，同时开抛「both balancing bins and applying a random rotation does not make sense」。`ITQTransform` 在 `do_pca == false` 时要求 `d_in == d_out`，否则「input and output dimensions must match when PCA is disabled」。`NormalizationTransform` 的 `norm` 只有 2.0 一条有效路径。这一长串约束说明：变换家族看似可随意组合，实际每个变换的旋钮都有依附条件，错误大多在训练期而非构造期暴露。

### 训练状态字段的一致性

`VectorTransform::is_trained` 是唯一跨全家族的状态字段，但各子类的写入时机不同。`NormalizationTransform` 与 `RandomRotationMatrix` 永远 `true`（后者 `train` 直接调 `init(seed)`）；`CenteringTransform` 与 `ITQTransform` 构造时置 `false`；`PCAMatrix` 依赖基类默认 `true`，但在 `train` 末尾与 `copy_from` 里都显式再置一次 `true`。`ITQTransform::train` 开头反过来检查 `is_trained` 为真就抛「has already been trained」，禁止重复训练——这与 `PCAMatrix` 允许反复 `train` 形成对比。

`check_identical` 把 `is_trained` 也纳入比较（`VectorTransform::check_identical` 先比它），所以「一个训练过、一个没训练」的两个同类型变换会被判为不同，无法合并。`ITQTransform` 还额外比 `mean` 与 `pca_then_itq`，`NormalizationTransform` 比 `norm`。这套逐字段比较是 `IndexPreTransform` 能安全合并分片索引的前提。

### 与 Index 字段的对照

把 `VectorTransform` 与 `Index` 并排看，字段设计是同构的：两者都有 `d`、`is_trained`，都把「是否就绪」压成一个 bool，都把训练责任下放给子类。`Index` 用 `ntotal` 记条目数，`VectorTransform` 用 `d_in`/`d_out` 记形状变化。区别在于 `Index` 的 `train` 是空虚函数、`apply` 这一侧没有对应物；`VectorTransform` 则把 `apply_noalloc` 设成纯虚，逼每个子类必须实现变换本体。这个差异解释了为什么「变换」比「索引」更容易组合——它的核心动作是纯虚的，每个子类都得给一个真实现，而不是靠默认抛异常表达「不支持」。

## 怎么实现的

### `apply` 与 `apply_noalloc` 的分工

`VectorTransform::apply` 分配一块 `n * d_out` 的 float 缓冲，调用纯虚的 `apply_noalloc(n, x, buf)`，返回这块缓冲的所有权给调用方。所有高性能路径（包括 `IndexPreTransform`）都走 `apply_noalloc`，避免在热路径里反复分配。`apply` 主要给测试和一次性调用用。这条分工意味着每个子类必须实现 `apply_noalloc`，而基类只提供「分配 + 委托」的糖。

### `PCAMatrix::train` 第一步：抽样与去均值

`train` 开头调 `fvecs_maybe_subsample(d_in, &n, max_points_per_d * d_in, x_in, verbose)`，把训练样本数压到上限内。然后按 `have_bias` 决定是否求均值：若求，就逐样本逐维累加后除以 n，结果放进 `mean`；若不求，`mean` 保持全零。这两个分支解释了 `ITQTransform` 为什么要显式设 `pca.have_bias = false`——它已经在外层单独做了去均值并归一化，PCA 这一步不能再减一次。

### `PCAMatrix::train` 第二步：样本够多时算协方差

当 `n >= d_in`，用 `PCAMat` 当作协方差缓冲：先写入 `-n * mean[i] * mean[j]` 的初值，再调 BLAS 的 `ssyrk_` 累加 `x * x^T`，得到去掉均值影响后的协方差矩阵（上三角）。随后转 double 调 `eig(d_in, covd, eigenvaluesd, verbose)` 做特征值分解，把特征向量写回 `PCAMat`、特征值写进 `eigenvalues`。这一步是标准 PCA：主轴就是协方差的特征向量，能量由特征值排序。

### `PCAMatrix::train` 第三步：样本不够时改算 Gram 矩阵

当 `n < d_in`，d_in × d_in 的协方差是奇异的，faiss 改走失败分支：先算出去均值后的 `xc`，再用 `ssyrk_` 的转置模式算 n × n 的 Gram 矩阵 `x_c * x_c^T`，对它做 `eig(n, ...)`，用 `sgemm_` 把 `PCAMat` 算成 `x_c' * v`（前 n 个特征向量），最后 `fvec_renorm_L2` 归一化。特征值数组仍开 d_in 长，但只对前 n 个赋值，其余补零。这一步保证「训练样本少于维度」也不会崩，代价是只保留前 n 个主方向。

### `PCAMatrix::prepare_Ab`：把 PCA 结果变成线性变换

`train` 末尾调 `prepare_Ab()`，它把 `PCAMat` 的前 d_out 行裁进 `A`（`A.resize(d_out * d_in)` 剥掉无用维度）。若 `eigen_power != 0`，每个输出维乘 `(eigenvalues[i] + epsilon)^eigen_power`——这就是白化开关，`-0.5` 时每维除以标准差。`balanced_bins != 0` 时做一次贪心重排：把输出特征向量按能量均衡分到若干箱，方便后续 PQ 分段。若 `random_rotation` 为真，则与种子固定的 `RandomRotationMatrix` 相乘；它与 `balanced_bins` 互斥，同时开抛异常。最后算偏置 `b[i] = -sum_j mean[j] * A[i][j]`，把「先减均值再乘 A」折进一次仿射变换。`is_orthonormal` 最终只在 `eigen_power == 0` 时为真。

<figure class="wiki-viz" data-viz="faiss-vt-pca-steps" data-kind="step-machine" data-title="PCAMatrix 训练的计算推进：抽样、去均值、求协方差或 Gram、特征分解、组装 A 与 b"></figure>

### `ITQMatrix::train`：交替做二值化与 SVD

`ITQMatrix::train` 先准备一个 d × d 的 `rotation`：若 `init_rotation` 尺寸正好是 d × d 就用它（调试用），否则用 `RandomRotationMatrix` 加 `seed` 初始化。然后进入最多 `max_iter` 轮（默认 50）的循环，每轮四步：用 `dgemm_` 算 `rotated_x = x * rotation`；把 `rotated_x` 每个元素按符号变成 -1 或 +1；算 `cov_mat = rotated_x^T * x`；对它做 LAPACK `dgesvd_` 得到 `u` 与 `vt`，再用 `dgemm_` 更新 `rotation = u * vt`。循环结束后把 rotation 转置写进 `A`（因为 faiss 的 `A` 按行存，而 BLAS 算出的 rotation 按列解释），置 `is_trained = true`。这轮交替的目的是找一个正交旋转，让二值化后的符号尽量保持原始向量的内积结构。

### `ITQTransform::train`：归一化 → PCA → ITQ 三段串接

`ITQTransform::train` 先拒绝重复训练（`FAISS_THROW_IF_MSG(is_trained, ...)`），再按 `max_train_per_dim` 与 32768 取样本上限做 `fvecs_maybe_subsample`。接着算 `mean`、逐维减掉、调 `fvec_renorm_L2` 把每条向量归一化。若 `do_pca`，构造 `PCAMatrix(d_in, d_out)`、设 `have_bias = false`、训练、再 `apply` 出 `x_pca`；否则直接用归一化后的向量。然后把 `x_pca` 交给 `itq.train`。

### `ITQTransform` 的矩阵合并

训练的最后一步是把 PCA 与 ITQ 两个线性变换合成一个 `pca_then_itq.A`：`do_pca` 时用 `sgemm_` 算 `pca.A * itq.A`，否则直接把 `itq.A` 拷进去。合并后 `apply_noalloc` 只需先去均值、L2 归一化，再走一次 `pca_then_itq.apply_noalloc`——两段线性变换复合仍是一段线性变换，这是它能预合并的前提。`apply_noalloc` 开头检查 `is_trained`，没训练就抛「Transformation not trained yet」。

### `NormalizationTransform::apply_noalloc` 的分支

`apply_noalloc` 对 `norm == 2.0` 走 memcpy + `fvec_renorm_L2`，其他值抛「not implemented」。这里有两个容易忽略的点：一是 `fvec_renorm_L2` 对零向量如何处理——源码在向量化内核里，本页不展开；二是 `norm` 默认 2.0 且 `reverse_transform` 只是 memcpy，意味着归一化丢失的范数永远回不来。这也是为什么它常被放在变换链的最末端、而不是中间。

### `CenteringTransform` 与 `RemapDimensionsTransform`

`CenteringTransform::train` 逐维求均值，`apply_noalloc` 减、`reverse_transform` 加，是真正可逆的一对。`RemapDimensionsTransform` 用 `map` 数组把输出维映射到输入维，`-1` 表示填 0；`uniform == true` 时均匀分布维度，否则取前 d_out 个。它故意不用矩阵乘法（注释说「strictly speaking this is also a linear transform but we don't want to compute it with matrix multiplies」），直接搬 float，省掉一次 O(d²) 的乘加。

### `RandomRotationMatrix` 与 `HadamardRotation`

`RandomRotationMatrix::init(seed)` 用固定种子填 `A`，`train` 忽略输入直接调 `init`，所以它是「无需数据的训练」。`HadamardRotation` 走另一条路：三轮随机符号翻转 + 快速 Walsh-Hadamard 变换，在 O(d log d) 时间内产生伪随机旋转，`d_out` 取 >= d_in 的最小 2 的幂，d_out 不是 2 的幂时改跑四轮。它的 `index_factory` 前缀是 `HR` 或 `HRk`（后接种子）。这两种旋转都不改变数据分布的核心结构，只做正交混合。

### `OPQMatrix`：为 PQ 分段而优化旋转

`OPQMatrix` 继承 `LinearTransform`，训练时反复调用 `pq` 的码本训练来优化旋转矩阵 `A`，让旋转后的各子段能量更均衡。`niter = 50`、`niter_pq = 4`、`niter_pq_0 = 40`、`max_train_points = 256*256` 这些参数控制外层迭代与内层 PQ 训练的轮数。它和 PCA 的区别在于：PCA 只最大化投影方差，OPQ 直接以「PQ 重构误差最小」为目标。

### 训练状态与变换链的一致性

`VectorTransform::check_identical` 基类先比 `d_in`、`d_out`、`is_trained`，各子类再比自己的字段。`ITQTransform` 还额外 `dynamic_cast` 成 `ITQTransform`，转不动就抛，再比 `pca_then_itq` 与 `mean`。这套检查是 `IndexPreTransform` 合并索引的前置条件——两个变换链不一致的索引不能合并，否则同一条向量在不同分片里会被解释成不同坐标。

<figure class="wiki-viz" data-viz="faiss-vt-pipeline-layers" data-kind="layer-graph" data-title="变换流水线逐级输出向量的层级图：每级吃上一级输出，顺序敏感"></figure>

## 一次操作里数据怎么变

拿一个 `ITQTransform(d_in = 128, d_out = 64, do_pca = true)` 走一遍，只看四个量：向量维度、L2 范数、均值是否为零、`is_trained`。

| 步 | 动作 | 维度 | L2 范数 | 均值 | `is_trained` |
|---|---|---|---|---|---|
| 0 | 构造完成 | 128 → 64 | — | — | `false` |
| 1 | `train(10000, x)` 抽样 | 128 | 原始 | 原始 | `false` |
| 2 | 求 `mean` 并去均值 | 128 | 变化 | 归零 | `false` |
| 3 | `fvec_renorm_L2` | 128 | 2 | 零 | `false` |
| 4 | PCA 映射到 64 维 | 64 | 变化 | 近零 | `false` |
| 5 | ITQ 旋转 | 64 | 不变 | 近零 | `false` |
| 6 | 合并 `pca_then_itq`、收尾 | 64 | — | — | `true` |
| 7 | `apply_noalloc` | 64 | 未归一化 | 零 | `true` |

第 3 步与第 7 步的对比最值得记：训练时特意做了 L2 归一化，但 `apply_noalloc` 里也做了同样的归一化，所以推理路径与训练路径一致。注意第 4 步 PCA 之后范数不再是 2——白化会改变尺度，这一步是故意的，为的是让 ITQ 看到方差被重新分配过的坐标。

顺序敏感体现在两处。其一，`CenteringTransform` 必须在 `NormalizationTransform` 之前：先减均值再归一化才有意义，反过来归一化会把均值信息揉进方向里。其二，PCA 与 ITQ 的顺序不能颠倒——PCA 降维到 64 维后 ITQ 才能在 64 维上学旋转；反过来先旋转 128 维再降维，旋转学到的方差分布会在降维时被丢掉一部分。`ITQTransform` 直接把「归一化 → PCA → ITQ」写死在 `train` 里，就是为了避免调用方排错顺序。

### 白化带来的尺度变化

`PCAMatrix` 的 `eigen_power = -0.5` 把每维除以标准差，让所有输出维方差接近 1。这对二值量化有利——各维权重相当，符号位的信息量均匀。但白化会放大低能量方向上的噪声（那些方向原本特征值很小，除以小特征值等于把噪声抬高）。`epsilon` 就是为此加的阻尼：它出现在 `(eigenvalues[i] + epsilon)^eigen_power` 里，避免除以零，也限制了放大倍数。

### `balanced_bins` 的能量均衡

当 `PCAMatrix` 后面接 PQ，`balanced_bins` 把输出特征向量按能量贪心分到若干箱：每轮挑当前累计能量最小、且还没装满的箱，把下一个特征向量放进去。这样每个 PQ 子量化器分到的总能量接近，避免某些段能量很集中、另一些段几乎全是噪声。它与 `random_rotation` 互斥——旋转会打乱能量在维度上的分布，和「按能量分箱」的目标冲突。

## 关键取舍

### 取舍一：`is_trained` 默认 `true`

与 `Index` 一致，`VectorTransform` 把「不需要训练」当默认，`CenteringTransform`、`ITQTransform` 这类需要学参数的子类必须自己改回 `false`。好处是不需要数据的变换（归一化、随机旋转、维度重排）零成本可用；坏处是忘了改的子类会带着 `true` 直接 `apply_noalloc`，读未初始化的矩阵。`check_identical` 里也包括 `is_trained`，比错会直接判两个变换不同。

### 取舍二：把多步变换预合并成一次线性变换

`ITQTransform` 训练末尾把 PCA 与 ITQ 合成 `pca_then_itq.A`，推理时只走一次矩阵乘。这是「训练期多花一次 `sgemm_`，换推理期少一次矩阵乘」的典型。代价是中间结果无法观测——你拿不到「PCA 之后、ITQ 之前」的向量，因为那一步在训练后就不存在了。

### 取舍三：归一化不可逆却仍提供 `reverse_transform`

`NormalizationTransform::reverse_transform` 只是 memcpy，注释明说它是 identity 近似。提供这个方法是为了满足 `VectorTransform` 接口的完整性——`IndexPreTransform` 在某些路径（如 `reconstruct`）会调它。选择「给一个近似实现」而不是「抛异常」，让组合索引的反向路径不因单个变换而断掉，代价是调用方可能误以为能还原原始范数。

### 取舍四：PCA 样本不足时切到 Gram 矩阵

`n < d_in` 时算 d×d 协方差会奇异，faiss 改算 n×n Gram 矩阵并用前 n 个特征向量。这避免了加正则项或报维度错误，让小样本场景仍可用，代价是主方向数量受限于样本数，且 `eigenvalues` 后半段补零——白化时这些零特征值会让 `epsilon` 起主要作用，输出接近零向量。

## 边界与常见误解

**误解一：以为所有变换都需要 `train`。** `NormalizationTransform`、`RandomRotationMatrix`、`HadamardRotation`、`RemapDimensionsTransform` 都不需要数据，`train` 是空实现或直接 `init`。它们的 `is_trained` 保持基类默认 `true`。

**误解二：以为 `PCAMatrix` 一定降维。** 它的 `d_out` 可以等于或小于 `d_in`，`prepare_Ab` 里 `A.resize(d_out * d_in)` 才截断行数。`d_out < d_in` 时确实丢掉了后面的主成分，`d_out == d_in` 时只是旋转（可选白化），不丢信息。

**误解三：以为 `NormalizationTransform` 支持任意范数。** `apply_noalloc` 只接受 `norm == 2.0`，其他值直接抛「not implemented」。构造时传 1.0 不会立刻报错，到 apply 才炸。

**误解四：以为 `reverse_transform` 都能精确还原。** 只有正交且 `is_orthonormal` 为真时 `LinearTransform` 才能还原；`NormalizationTransform` 的还原是 memcpy，丢掉的范数回不来；基类默认实现直接抛异常。

**误解五：以为 ITQ 只是「随机旋转」。** 它用最多 `max_iter` 轮「二值化 → 协方差 → SVD → 更新旋转」的交替优化，目标是让符号量化保持内积结构。随机旋转只是它的初始化。

**误解六：以为 PCA 与 ITQ 可以任意换位。** `ITQTransform` 把顺序写死在 `train` 里，且 `do_pca == false` 时要求 `d_in == d_out`。先降维再旋转与先旋转再降维，学到的方差分布不同。

**误解七：以为 `eigen_power = -0.5` 只是缩放、无损。** 白化会放大低能量方向的噪声，`epsilon` 是必要的阻尼。完全白化的 PCA 在噪声数据上可能比不白化更差。

**误解八：以为 `balanced_bins` 和 `random_rotation` 能叠加。** `prepare_Ab` 明确拒绝两者同时开启——旋转打乱能量分布，与按能量分箱的目标冲突。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/VectorTransform.h` | `VectorTransform` | `d_in` / `d_out` / `is_trained` 与四个虚方法 |
| `faiss/VectorTransform.h` | `LinearTransform` | `y = A*x + b` 骨架与 `is_orthonormal` |
| `faiss/VectorTransform.cpp` | `PCAMatrix::train` | 样本够多算协方差、不够算 Gram、`eig` 分解 |
| `faiss/VectorTransform.cpp` | `PCAMatrix::prepare_Ab` | 白化、均衡分箱、随机旋转、组装偏置 |
| `faiss/VectorTransform.cpp` | `ITQMatrix::train` | 交替二值化与 SVD 学正交旋转 |
| `faiss/VectorTransform.cpp` | `ITQTransform::train` | 归一化 → PCA → ITQ → 合并矩阵 |
| `faiss/VectorTransform.cpp` | `NormalizationTransform::apply_noalloc` | 只支持 L2，`fvec_renorm_L2` 归一化 |
| `faiss/VectorTransform.h` | `CenteringTransform` / `RemapDimensionsTransform` | 可逆去中心化与不乘矩阵的维度重排 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`faiss/VectorTransform.h` / `.cpp` 是本页全部符号的出处。
- [PCA 与白化（Wikipedia）](https://en.wikipedia.org/wiki/Principal_component_analysis)：特征值分解与白化的定义。
- [ITQ 原始论文（Gong et al., PAMI'12）](https://ieeexplore.ieee.org/document/6165309)：交替 SVD 学习二值量化旋转的方法。
- [faiss wiki: Guidelines to choose an index](https://github.com/facebookresearch/faiss/wiki/Guidelines-to-choose-an-index)：何时在索引前加 PCA / ITQ 变换。

## 与主核 / AI 的关系

主核的向量索引层也做降维与归一化，但把这些能力做成固定的存储格式（列式 `vstore` 保留 fp32、不提供可组合的变换链）。对照这一页，五条工程启示：

1. **预处理要能被组合，就得有统一接口。** faiss 用 `d_in`/`d_out`/`is_trained` 加四个虚方法，让 PCA、ITQ、归一化排成一条链，且 `index_factory` 能一行 DSL 拼出来。给 agent 设计数据变换时，先定「输入输出维度 + 训练状态 + 前后向方法」这三个契约。

2. **能预合并就别链式执行。** `ITQTransform` 把 PCA 与 ITQ 合成一次矩阵乘，省掉推理期的一次全量运算。凡是线性变换链，都值得在训练末尾合成一段。

3. **默认「不需要训练」要配合显式检查。** `is_trained` 默认 `true` 让无数据变换零成本，但也让「忘改标志」变成静默错误。用工厂或构造参数把「要不要训练」写进类型，比靠子类记得改布尔更稳。

4. **不可逆操作要诚实标注。** `NormalizationTransform` 的 `reverse_transform` 明说是 identity 近似，而不是假装能还原。给 agent 写数据管道时，每个变换都应声明「可逆/近似/不可逆」，避免下游误用。

5. **小样本退化路径要提前设计。** PCA 在 `n < d` 时切到 Gram 矩阵，而不是崩或报奇异。任何矩阵分解口都要想清楚样本不足时怎么办，并明确「哪些输出维度是补零的」。
