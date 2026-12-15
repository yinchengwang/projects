---
project: faiss
feature: index-lattice
title: IndexLattice 格点量化：子向量先定方向、再定尺度
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexLattice.h
    symbols: [IndexLattice, nsq, dsq, zn_sphere_codec, scale_nbit, lattice_nbit, trained, sa_code_size, sa_encode, sa_decode]
  - path: faiss/IndexLattice.cpp
    symbols: [train, sa_encode, sa_decode, BitstringWriter, BitstringReader, fvec_norm_L2sqr, is_trained, code_size]
  - path: faiss/impl/lattice_Zn.h
    symbols: [ZnSphereSearch, EnumeratedVectors, ZnSphereCodec, ZnSphereCodecAlt, CodeSegment, Repeats]
  - path: faiss/impl/lattice_Zn.cpp
    symbols: [ZnSphereSearch, ZnSphereCodec, sum_of_sq, natom, search_and_encode, use_rec]
  - path: faiss/utils/hamming.h
    symbols: [BitstringWriter, BitstringReader]
---

# IndexLattice 格点量化：子向量先定方向、再定尺度

## 先讲个场景

你已经熟悉 `IndexPQ` 的路子：把一条向量切成 M 段，每段各自学一个码本，用子中心编号拼成码。现在有人告诉你，有一类数据根本不需要「学」码本——格点（lattice）是数学上提前定义好的规则点集，比如整数格 `Z^n` 或球面格 `Z^n` 在某个半径上的点。你只要把向量吸附到最近的格点，就能得到一个短码。你想当然地以为实现会像「每个维度独立四舍五入到最近整数」那样简单，于是打开 `IndexLattice.cpp`，却发现里面一行 k-means 都没有，取而代之的是 `ZnSphereCodecAlt`、`fvec_norm_L2sqr` 和 `BitstringWriter` 这几个陌生名字。

更让你困惑的是：`nsq` 个子向量里，每个子向量居然写进码里的不是「各维坐标」，而是「一段尺度位 + 一段格点编号」。`sa_encode` 先算子向量的模长、压成一个 `scale_nbit` 位的小整数，再把归一化后的方向交给 `zn_sphere_codec.encode` 编成 `lattice_nbit` 位。也就是说，格点量化在这一版实现里不是逐维吸附，而是**把一个子块的方向吸附到球面格点、把它的长度单独量化**。

这一页就讲清这件事：格点码本从哪来（不需要训练出中心，但要训练出每个子块的模长范围）、位宽怎么算出来、编解码为什么不需要一张显式码表、以及 `r2` 这个半径参数为什么同时牵动码长和误差。`IndexLattice` 是 faiss 里少数「训练只统计范围、不迭代聚类」的索引，读懂它对理解「量化不等于 k-means」很有帮助。

## 一句话职责

`IndexLattice` 把每条 `d` 维向量切成 `nsq` 个等长子块，每块用「`scale_nbit` 位尺度 + `lattice_nbit` 位球面格点编号」编码，码长 `code_size = ceil((scale_nbit + lattice_nbit) * nsq / 8)`，训练阶段只统计各子块模长的 `min`/`max`，查询沿用 `IndexFlatCodes` 的解码后精确距离计算。

## 机制是什么

### 格点码本不需要「学」，但要定半径

普通 PQ 的码本是 k-means 从数据里学出来的 `M × 2^nbits` 个子中心；格点量化的码本是**解析定义的点集**，构造时就确定了。`IndexLattice` 构造函数里 `zn_sphere_codec(static_cast<int>(dsq), r2)` 这一句，用子块维度 `dsq` 和半径平方 `r2` 造出一个 `ZnSphereCodecAlt`。底层 `ZnSphereSearch` 的构造函数先做两句硬校验：`dim > 0 && dim <= 64`，`r2 >= 0 && r2 <= 512`，理由是 `sum_of_sq` 的枚举量不能爆炸。然后用 `sum_of_sq(r2, ...)` 枚举出所有「平方和等于 r2 的整数坐标组合」，得到一张 `voc` 表，`natom = voc.size() / dim` 就是「原子」个数。

所谓「原子」，是球面格点的基本模板：所有格点都是某个原子向量经过坐标置换和符号翻转得到的。搜索时只需要在 `natom` 个原子里找和查询向量内积最大的那个，再把符号和排列还原回去——这就是 `ZnSphereSearch::search` 的全部逻辑：先对 `|x|` 做降序 argsort，再逐个原子算 `fvec_inner_product`，最后按排序把原子坐标写回原位置并用 `copysignf` 恢复符号。

### 为什么先归一化、再编码方向

`ZnSphereCodec` 编的是**固定半径的球面点**，它要求输入向量的模长正好是 `sqrt(r2)`。可真实子块向量模长五花八门，不可能都落在球面上。faiss 的办法是把模长和方向拆开：`sa_encode` 里先算 `sqrt(fvec_norm_L2sqr(xi, dsq))`，把它线性映射到 `0 .. 2^scale_nbit - 1` 的整数 `nj`，用 `BitstringWriter` 写 `scale_nbit` 位；再把原始子向量 `xi` 直接交给 `zn_sphere_codec.encode`——这一步内部只对方向和符号敏感，模长差一点不影响编出来的格点编号。

解码是严格对称的：`sa_decode` 先读 `scale_nbit` 位得到量化尺度，按 `(读出的整数 + 0.5) * (maxs[j] - mins[j]) / sc + mins[j]` 还原成模长，再除以 `r = sqrt(r2)` 变成单位半径下的长度；然后从 `lattice_nbit` 位里解出球面格点方向，逐维乘上这个长度。这里 `+ 0.5` 是取量化区间的中点，是有损还原的通用做法。

### 训练只统计范围，不迭代

`train` 函数短得惊人：`trained.resize(nsq * 2)`，前 `nsq` 个存 `mins`、后 `nsq` 个存 `maxs`；在 `with_simd_level` 里遍历训练向量，对每个子块算 `fvec_norm_L2sqr`，更新该块的极值；最后对每个极值开平方，置 `is_trained = true`。**没有质心迭代，没有 Lloyd 循环，没有 `niter`**。这就是格点量化与 PQ 最大的结构性差异：码本固定，唯一要从数据里学的只是「每个子块的模长落在什么区间」，用来把尺度位用满、又不越界。

<figure class="wiki-viz" data-viz="faiss-lattice-encode-grid" data-kind="matrix-grid" data-title="IndexLattice 每个子块的编码判定：模长落入哪个尺度区间、方向吸附到哪个球面格点"></figure>

### 它在索引族里的位置

`IndexLattice` 继承 `IndexFlatCodes`，所以 `add`、`search`、`reset` 都走那一套家族实现：码存在连续 `codes` 缓冲里，`search` 解码后精确算距离。它自己只重写三件事：`train`、`sa_code_size`、`sa_encode`/`sa_decode`——正好是 `IndexFlatCodes` 留给子类的编码插槽。这一点和 `IndexScalarQuantizer`、`IndexPQ` 完全同构，区别只在编码器换成格点。

<figure class="wiki-viz" data-viz="faiss-lattice-code-segments" data-kind="array-segments" data-title="一条码的位段布局：每个子块先写 scale_nbit 位尺度、再写 lattice_nbit 位格点编号"></figure>

## 数据结构长什么样

### 成员字段一览

```cpp
struct IndexLattice : IndexFlatCodes {
    int nsq;                       // 子向量个数
    size_t dsq;                    // 每个子向量的维度 = d / nsq
    ZnSphereCodecAlt zn_sphere_codec;
    int scale_nbit, lattice_nbit;  // 尺度位宽 / 格点位宽
    std::vector<float> trained;    // 长度 nsq*2：前半 mins，后半 maxs
};
```

| 字段 | 类型 | 由谁决定 | 语义 |
|---|---|---|---|
| `nsq` | `int` | 构造参数 | 把一条向量切成几段 |
| `dsq` | `size_t` | `d / nsq` | 每段维度，构造时校验 `d % nsq == 0` |
| `zn_sphere_codec` | `ZnSphereCodecAlt` | `dsq` 与 `r2` | 球面格点的编码/解码器 |
| `scale_nbit` | `int` | 构造参数 | 模长量化用几位 |
| `lattice_nbit` | `int` | 由 `nv` 反推 | 格点编号需要几位 |
| `trained` | `std::vector<float>` | `train` 填充 | `nsq` 个最小模长 + `nsq` 个最大模长 |
| `code_size` | `size_t` | 构造时算 | 每条码的字节数 |

除了上表列出的成员，`IndexLattice` 还从 `IndexFlatCodes` 继承了 `codes`（`MaybeOwnedVector<uint8_t>`，存放 `ntotal * code_size` 字节的连续缓冲）、`ntotal`、`d` 与 `metric_type`。这些继承字段决定了它在索引族里的行为：`add` 直接复用 `IndexFlatCodes::add`——先 `FAISS_THROW_IF_NOT(is_trained)`，再把 `codes` 扩到 `(ntotal+n)*code_size`，调 `sa_encode` 把新码写到 `codes.data() + ntotal*code_size`，最后累加 `ntotal`。`IndexLattice` 自己一行 `add` 都不写，说明它把自己严格定位成「换编码器的 flat 索引」。

把成员之间的关系画成一条数据流会更清楚：构造期由 `d`、`nsq` 定 `dsq`，由 `dsq`、`r2` 定 `zn_sphere_codec`，由 codec 的 `nv` 定 `lattice_nbit`，由 `lattice_nbit` 与 `scale_nbit` 定 `code_size`；训练期由训练集定 `trained`（模长区间）；入库期 `trained` 与 codec 一起定每条码的内容。前半是结构、后半是数据，二者通过 `sa_encode` 接口衔接。

### 为什么 `trained` 用裸数组而不是结构体

`trained` 只是一个 `std::vector<float>`，作者用 `mins = trained.data()` 与 `maxs = trained.data() + nsq` 两个指针把一块连续内存切成前后两半。这样做的好处是 `sa_encode`/`sa_decode` 取第 j 个块的上下界时只是一次数组下标，缓存局部性好、没有结构体对齐浪费。代价是可读性：`trained.size()` 必须是 `2 * nsq`，`maxs[j]` 实际落在 `trained[nsq + j]`，读代码时得自己在脑子里把两段拼回去。凡是看到 `std::vector<float> trained` 这种「用长度约定代替类型」的设计，都要先确认写入方（这里是 `train` 里的 `resize(nsq*2)`）和读取方（三处 `mins`/`maxs` 指针）对长度的约定一致，否则极易越界。

### `lattice_nbit` 是怎么算出来的

构造函数里没有直接传入格点位宽，而是用一个 while 循环反推：

```cpp
lattice_nbit = 0;
while (!(((uint64_t)1 << lattice_nbit) >= zn_sphere_codec.nv)) {
    lattice_nbit++;
    FAISS_THROW_IF_NOT_FMT(lattice_nbit < 64, ...);
}
```

`nv` 是格点总数（所有原子、所有符号与排列的数量和）。循环找的是**刚好能装下 `nv` 个编号的最小位宽**。接着 `total_nbit = (lattice_nbit + scale_nbit) * nsq`，`code_size = (total_nbit + 7) / 8`——八位对齐向上取整。这意味着改 `r2` 会改 `nv`，进而改 `lattice_nbit` 和 `code_size`，是一连锁反应。

### 码的位段排布

`sa_encode` 对每条向量建一个 `BitstringWriter wr(bytes + i * code_size, code_size)`，然后按子块顺序循环：

1. 写 `scale_nbit` 位：把归一化后的模长 `nj` 用 `wr.write((int64_t)nj, scale_nbit)` 写入。
2. 写 `lattice_nbit` 位：把 `zn_sphere_codec.encode(xi)` 的结果用 `wr.write(..., lattice_nbit)` 写入。
3. `xi += dsq`，进入下一个子块。

所以一条码就是 `[尺度0 | 格点0 | 尺度1 | 格点1 | ...]` 的连续位串，没有任何分隔标记。`sa_decode` 用 `BitstringReader` 按完全相同的顺序读，这就是「解码不需要查表」的由来：格点编号本身就能解析还原出方向。

### `trained` 数组的双段结构

`trained` 是一个长度为 `nsq * 2` 的浮点数组，不是结构体数组。`mins = trained.data()`，而 `maxs = trained.data() + nsq`——前一半全是下界，后一半全是上界。`train` 先把 `mins[sq]` 初始化成 `HUGE_VAL`、`maxs[sq]` 初始化成 `-1`，遍历完训练集再统一开平方。这个布局让 `sa_encode` 里 `mins[j]` 和 `maxs[j]` 只差一个指针偏移，访存极其便宜，但也要求调用者自己去记「第 j 个下界在 `mins[j]`、上界在 `maxs[j]`」这种分段约定。

<figure class="wiki-viz" data-viz="faiss-lattice-r2-curve" data-kind="curve-plot" data-title="半径 r2 增大时格点总数、码长与重建误差的权衡曲线"></figure>

## 怎么实现的

### 构造函数：三个校验与一次反推

`IndexLattice(d, nsq, scale_nbit, r2)` 进来先调 `IndexFlatCodes(0, d, METRIC_L2)`——注意第一个参数是 `0`，码长之后才算出来。然后 `FAISS_THROW_IF_NOT(d % nsq == 0)` 保证切块整除。接着构造 `zn_sphere_codec(dsq, r2)`，再反推 `lattice_nbit`、算 `code_size`，最后把 `is_trained` 置回 `false`。这一步顺序很关键：必须先有 codec 的 `nv`，才知道格点编号要几位；必须先知道总位宽，才能定 `code_size`。

### `ZnSphereCodecAlt` 的两条分支

这个 codec 有个 `use_rec` 开关，判据是 `(dim & (dim - 1)) == 0`——即 `dsq` 是不是 2 的幂。是的话用递归 codec `znc_rec`，否则退回普通 `ZnSphereCodec`。`ZnSphereCodecAlt::encode` 里若是递归分支，先调基类的 `ZnSphereSearch` 找到最近质心，再把质心交给 `znc_rec.encode`；若不是，直接 `ZnSphereCodec::encode(x)`。两条路编出来的码**不兼容**——头文件注释明写 `ZnSphereCodecRec` 的码与 `ZnSphereCodec` 不同。所以 `dsq` 变一下，整个码的语义就变，序列化后的索引不能跨不同 `dsq` 混读。

### `search_and_encode` 的四步

`ZnSphereCodec::encode` 只是一层壳，真正在 `search_and_encode` 里：

1. 调 `search` 得到最近原子编号 `ano` 和还原后的格点 `c`，并附带算出每个非零坐标的符号。
2. 遍历维度，把 `c[i]` 的绝对值放进 `cabs`，同时把负号按非零坐标的出现顺序压进一个 `signs` 位串。
3. 用 `ano` 取到对应的 `CodeSegment cs`（内含起始编号 `c0`、`signbits` 等）。
4. 组合：`code = cs.c0 + signs`，再加上 `cs.encode(cabs.data()) << cs.signbits`。

`cs.c0` 是这个原子在全局编号空间里的起点，`cs.encode(cabs)` 编码的是「哪些位置非零、各自的重复次数」，左移 `signbits` 位给符号让出空间。三者相加就是最终格点编号——全程只有整数位运算，没有一次浮点查表。

### `train`：SIMD 分派下的极值扫描

`train` 用 `with_simd_level([&]<SIMDLevel SL>() { ... })` 包住双重循环，内层调模板函数 `fvec_norm_L2sqr<SL>`。这样同一段代码会按当前 CPU 的 SIMD 等级实例化多个版本，运行时挑最快的。循环按 `nsq` 分块扫 `x + i * d + sq * dsq`，这正是「每个子块独立统计模长范围」的实现。`#pragma omp` 没有出现在这里，但 PQ 的训练有——因为这里只是扫极值，代价低，不需要并行切片。

### `sa_encode` 的裁剪与写入

模长映射 `nj = (sqrt(norm2) - mins[j]) * sc / (maxs[j] - mins[j])` 里，`sc = 1 << scale_nbit`。结果可能越界，所以有两行裁剪：`if (nj < 0) nj = 0;`、`if (nj >= sc) nj = sc - 1;`。为什么可能越界？因为 `train` 用的是训练集极值，入库向量模长超出训练集范围时，线性映射会跑到 `[0, sc)` 之外；裁剪把它压回端点，等价于饱和量化。注意 `maxs[j] - mins[j]` 作分母，训练集中若某子块所有模长完全相同，分母为零，结果未定义——这是使用上的隐性前提。

整个 `sa_encode` 也用 `with_simd_level` 包着，内层 `#pragma omp parallel for` 按向量并行；`BitstringWriter` 每条向量一个，写指针是 `bytes + i * code_size`，天然无冲突。

### `sa_decode` 的还原顺序

解码对称但要小心顺序：`rd.read(scale_nbit)` 先读尺度，`zn_sphere_codec.decode(rd.read(lattice_nbit), xi)` 再读格点编号并还原方向，最后 `for (size_t l = 0; l < dsq; l++) xi[l] *= norm`。这里 `norm` 已经除过 `r`，是「相对单位半径的倍数」。由于格点本身模长正好是 `r`，乘上 `norm` 后得到的向量模长就接近原始子块模长。解码不求精确还原——量化必然有损——但方向严格落在格点上。

### 距离怎么算

`IndexLattice` 没有自己的 `search`，走 `IndexFlatCodes::search`：把每条码 `sa_decode` 回浮点向量，再算精确 L2 距离、维护最大堆取 Top-K。这意味着格点量化的查询代价是「解码 + 暴力扫」，没有 IVF 的粗筛，也没有 PQ 的 ADC 查表加速。它适合的是**数据规模不大、但想省内存**的场景，不适合亿级库。

## 一次操作里数据怎么变

拿一个具体例子：`d = 8`、`nsq = 2`、`scale_nbit = 4`、`r2 = 2`。子块维度 `dsq = 4`，每个子块编 `4 + lattice_nbit` 位。假设 `dsq = 4`、`r2 = 2` 时球面格点有 24 个（正负号与排列组合），`lattice_nbit` 反推为 `ceil(log2(24)) = 5`，于是每块 9 位、两条共 18 位，`code_size = ceil(18/8) = 3` 字节。相较原始 `8 × 4 = 32` 字节，压缩了十倍多。

| 步骤 | 动作 | `trained` 变化 | `is_trained` | `codes` 变化 |
|---|---|---|---|---|
| 0 | 构造 | 空 | `false` | 空 |
| 1 | `train(n, x)` 扫极值 | `mins`/`maxs` 各填 2 个值并开方 | 仍 `false` | 空 |
| 2 | `train` 收尾 | 不变 | **`true`** | 空 |
| 3 | `add` 进 `IndexFlatCodes::add` | 不变 | `true` | 扩到 `ntotal * 3` 字节并逐条写入 |
| 4 | `search` 解码还原 | 不变 | `true` | 只读 |

### 三条向量各自的码

取三条向量，只盯第一个子块（4 维）的尺度位：

| 子块模长 | `mins[0]=1`、`maxs[0]=5` 下的 `nj` | 4 位尺度 | 说明 |
|---|---|---|---|
| `1.0` | `0` | `0000` | 落在下界，饱和到底 |
| `3.0` | `(3-1)*16/(5-1) = 8` | `1000` | 区间中点，用满精度 |
| `7.0` | `24` → 裁剪为 `15` | `1111` | 超出上界，饱和到顶 |

第三条是关键：`train` 只在训练集上统计到上界 `5`，入库时来了个模长 `7` 的向量，映射值 `24` 超过 `sc-1 = 15`，被 `nj >= sc` 那行裁成 `15`。解码出来的模长会明显偏小——这是有损量化的真实代价，不是 bug。饱和发生在编码端，而解码端无从知道这个码原本是「真的落在上界」还是「越界后被压到上界」，信息一旦丢弃就再也找不回来。

这也解释了为什么训练样本的代表性对格点量化格外重要：PQ 越界的向量还能靠最近子中心近似，而这里的尺度位是线性映射，越界就直接用端点。实际使用时通常会在训练集里留一点余量——比如刻意让极值略大于典型数据的最大模长，或者选更大的 `scale_nbit` 提高分辨率——否则入库数据一分布偏移，尺度位就大面积饱和。

### 从码到向量的往返

解码第一个子块时，`rd.read(4)` 得到 `8`（或饱和后的 `15`），按 `(8 + 0.5) * (5-1)/16 + 1 = 3.125` 还原模长；`rd.read(5)` 得到格点编号，解出单位方向；把方向每维乘以 `3.125 / sqrt(2)`，得到还原向量。这里 `3.125` 和原始的 `3.0` 有 0.125 的偏差，正是 `scale_nbit = 4` 带来的分辨率损失——想缩小它只能加大 `scale_nbit`，代价是码变长。

## 关键取舍

**取舍一：解析格点换掉学习码本。** PQ 用 k-means 学出贴合数据分布的子中心，IndexLattice 用规则格点，省掉了训练时的迭代与 `niter` 调参，换来的是码本形状固定、不一定贴合真实分布。当数据本身近似均匀分布在球面上时格点很高效；数据聚成几个团时，PQ 的码本更划算。**用「零训练的确定性」换掉了「对分布的适应能力」。**

**取舍二：方向/尺度分离，而不是联合量化。** 如果把模长也编码进格点，格点数会随半径连续增长、无法枚举。拆成两段后，格点表只覆盖单位球面（有限个），尺度用极小的位宽线性逼近。**用「两段独立量化」换掉了「一个统一的码本」**，代价是解码时要做一次乘法还原，且尺度分辨率与方向精度要分别调。

**取舍三：`r2` 同时控制精度与码长。** `r2` 越大，`sum_of_sq` 枚举出的格点越多，`nv` 越大，`lattice_nbit` 跟着涨，`code_size` 变长；但格点在球面上更密，方向量化误差更小。这是一条单调的权衡曲线，没有免费的甜点，只能按内存预算选点。

**取舍四：解码后精确距离，不做查表加速。** 走 `IndexFlatCodes` 意味着每次查询都要把码还原成浮点再算 L2。好处是距离精确（相对于还原后的向量）、实现简单；坏处是查询复杂度线性于 `ntotal`。它把节省留在了存储侧，没有留在计算侧。

## 边界与常见误解

**误解一：以为 IndexLattice 是「每维独立吸附到最近整数格点」。** 源码不是这样。它是把每个子块的**方向**吸附到固定半径的球面格点、把**模长**单独线性量化，二者拼成码。清单里「逐维可算」的说法只在「子块拆分逐块处理」这层成立，不能理解成坐标逐维取整。

**误解二：以为 `zn_sphere_codec` 的 `dsq` 可以随便取。** `ZnSphereSearch` 硬校验 `dim <= 64`。所以 `dsq` 必须不超过 64，否则构造直接抛异常。而 `dsq = d / nsq`，维度很大时必须切更多子块才能满足这条限制。

**误解三：以为 `train` 会学出格点中心。** 不会。格点在构造 codec 时就由 `r2` 解析枚举好了，`train` 只统计子块模长的极值写进 `trained`。可以把它理解成「训练一个尺度标定器」，不是「训练码本」。

**误解四：以为不同 `dsq` 的索引码格式兼容。** 不兼容。`ZnSphereCodecAlt` 在 `dsq` 是 2 的幂时走递归 codec，否则走普通 codec，两者注释明说码不兼容；再加上 `lattice_nbit` 随 `nv` 变化，`code_size` 也跟着变。跨配置读码会得到错误向量。

**误解五：以为裁剪只是保险、平时不会触发。** 只要入库向量模长超出训练集范围，`nj` 就会饱和到 `0` 或 `sc-1`。训练集不具代表性时这是常态，不是异常。

**误解六：以为 `code_size = (total_nbit + 7) / 8` 意味着每条码一定用满 8 位对齐。** 位段是紧挨着写的，最后一条码的高位可能补零。`BitstringWriter` 按位写、按字节存，跨子块的位段可以跨字节边界——尺度位和格点位不保证落在同一个字节里。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IndexLattice.h` | `IndexLattice` | 类声明与全部成员字段 |
| `faiss/IndexLattice.h` | `zn_sphere_codec` | 球面格点编码器，构造时按 `dsq`/`r2` 定 |
| `faiss/IndexLattice.cpp` | `train` | 只统计子块模长极值并开方 |
| `faiss/IndexLattice.cpp` | `sa_encode` | 尺度位与格点位的位串写入 |
| `faiss/IndexLattice.cpp` | `sa_decode` | 尺度与方向的对称还原 |
| `faiss/impl/lattice_Zn.cpp` | `ZnSphereSearch` | 原子搜索：argsort + 内积取最大 |
| `faiss/impl/lattice_Zn.cpp` | `search_and_encode` | 符号、重复次数、起点编号拼成格点码 |
| `faiss/impl/lattice_Zn.h` | `ZnSphereCodecAlt` | 按 `dsq` 是否为 2 的幂分流两种 codec |
| `faiss/utils/hamming.h` | `BitstringWriter` | 按位写码的工具 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`IndexLattice` 与 `lattice_Zn` 的原始实现，本页所有符号的出处。
- [Lattice quantization 论文（Creative Compression of Visual Data）](https://arxiv.org/abs/1509.03538)：Zn 球面格点量化的数学背景，解释为何格点能提高量化效率。
- [faiss C++ API 文档](https://faiss.ai/cpp_api/)：`IndexFlatCodes` 的 `sa_encode`/`sa_decode` 插槽契约。

## 与主核 / AI 的关系

主核的向量索引走的是「训练量化器 → 入库编码 → 查询解码」的通用路径，格点量化提供了一个反例：码本可以是解析结构，训练退化成标定。对 agent 设计有几条直接启示：

1. **能解析定义的结构就别学。** 格点表由 `r2` 枚举得出，省掉一整套训练流程。当先验结构明确时，把「学习」压缩成「标定」能大幅简化系统。
2. **拆维度要拆到正交的量上。** 方向和模长近似正交，所以才能分开量化与分别调参；若两个量强耦合，强拆会引入无法补偿的误差。
3. **饱和是隐性误差源。** `nj` 裁剪让越界样本静默失真，训练集的代表性因此成了硬前提——这类「越界不报错、只是悄悄变差」的路径最值得在测试里专门覆盖。
4. **一个参数牵动多处时要画权衡曲线。** `r2` 同时决定码长与方向精度，改一处影响全链路。给 agent 暴露这种旋钮时，应当把连锁影响显式建模，而不是让它散落在构造函数里。
