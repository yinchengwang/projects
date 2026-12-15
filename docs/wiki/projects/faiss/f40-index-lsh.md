---
project: faiss
feature: index-lsh
title: IndexLSH 随机投影哈希：每个超平面决定签名的一位
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexLSH.h
    symbols: [IndexLSH, nbits, rotate_data, train_thresholds, rrot, thresholds, apply_preprocess, transfer_thresholds, sa_encode, sa_decode]
  - path: faiss/IndexLSH.cpp
    symbols: [train, search, apply_preprocess, sa_encode, sa_decode, fvecs2bitvecs, hammings_knn_hc, int_maxheap_array_t, is_trained]
  - path: faiss/VectorTransform.cpp
    symbols: [RandomRotationMatrix, init, reverse_transform, matrix_qr]
  - path: faiss/utils/hamming.cpp
    symbols: [fvec2bitvec, fvecs2bitvecs, hammings_knn_hc, hamming_batch_size]
  - path: faiss/utils/hamming.h
    symbols: [BitstringWriter, BitstringReader]
---

# IndexLSH 随机投影哈希：每个超平面决定签名的一位

## 先讲个场景

你有一个高维向量库，想用最短的码做一次「差不多准」的近邻搜索。PQ 要训码本，IVF 要聚类，HNSW 要建图——这些都太重了。你想起一个古老而朴素的想法：随便找一组随机超平面，把空间切成两半，向量落在哪一半就记一位 `0` 或 `1`；找 `nbits` 个超平面，就得到一个 `nbits` 位的签名。两个向量离得近，它们大概率被同一组超平面切到同一侧，签名相同或只差几位——这就是局部敏感哈希最直觉的版本。

你打开 `IndexLSH.cpp`，发现实现比你想象的还要紧凑：整个签名过程就是 `fvecs2bitvecs` 一次调用，把浮点数逐分量和阈值比较、大于等于就置一位；搜索则是 `hammings_knn_hc` 一把扫过所有码、用汉明距离维护 Top-K。但三个细节会绊住你：第一，默认构造会用一个 `RandomRotationMatrix` 先把数据随机旋转一遍，直接对原坐标取符号效果很差；第二，`train` 默认什么都不学，`is_trained` 一开始就是 `true`，只有显式打开 `train_thresholds` 才去做中位数划分；第三，查询根本不建桶——它照样把所有码扫一遍，只是用位运算代替浮点乘加。

这一页就把这三点讲透：随机旋转从哪来、签名每一位是怎么生成的、`nbits` 增大时为什么候选集变小而漏检变多。理解这页之后你会明白，faiss 的 `IndexLSH` 不是「哈希桶索引」，而是「用汉明距离替代浮点距离的紧凑编码索引」。

## 一句话职责

`IndexLSH` 把每条向量先随机旋转（可选）、再逐位和阈值比较压成 `nbits` 位二进制签名，签名存在 `IndexFlatCodes` 风格的代码数组里，查询时用 `hammings_knn_hc` 按汉明距离做全扫描 Top-K，从而用位运算换掉浮点距离计算、把内存压到 `ceil(nbits/8)` 字节一条。

## 机制是什么

### 随机超平面来自一次 QR 分解

`IndexLSH` 的默认构造把 `rotate_data` 设为 `true`，并在构造函数里 `rrot.init(5)`——5 是随机种子。`RandomRotationMatrix::init` 先按 `d_out × d_in` 生成高斯随机矩阵 `float_randn`，再调 `matrix_qr` 做 QR 分解取正交基；如果输出维度大于输入维度，还走「tight-frame」分支，先做方阵 QR 再丢列。结果是一个正交（或紧框架）矩阵 `A`，`is_orthonormal` 与 `is_trained` 都置 `true`。

这一步就是「随机超平面」的来源：正交矩阵每一行定义一个投影方向，向量乘上它之后取符号，等价于判断向量落在哪个随机半空间。为什么不能直接对原坐标取符号？因为真实数据的各维常常相关、量纲不同，某些维度几乎恒正或恒负，取符号会浪费大量位；随机旋转把信息均匀摊到各维，符号位才接近等概率、才有区分度。

### 签名生成：一次比较就是一位

`fvec2bitvec` 的循环异常简单：每 8 个分量装一个字节，第 `j` 位在 `x[i+j] >= 0` 时置 `1`，否则留 `0`；尾字节不足 8 个分量时只写有效的 `nj = d - i` 位，高位补零。`fvecs2bitvecs` 对它做 `#pragma omp parallel for if (n > 100000)` 的批量包装。`IndexLSH::sa_encode` 先 `apply_preprocess`，再把结果交给 `fvecs2bitvecs`，于是编码就是「旋转后逐分量判符号」，没有距离表、没有质心。

若 `train_thresholds` 为真，`apply_preprocess` 会在旋转之后逐维减去 `thresholds[j]`——比较不再是和 0 比，而是和一个学出来的中位数比。这让签名位在数据各维分布偏移时仍然接近均衡。

### 查询不做哈希桶，做汉明全扫描

`IndexLSH::search` 的流程是：检查 `params` 为空、`k > 0`、`is_trained`；`apply_preprocess` 处理查询向量；`fvecs2bitvecs` 把查询也编成签名；建一个 `int_maxheap_array_t res`；调 `hammings_knn_hc(&res, qcodes, codes.data(), ntotal, code_size, true)`；最后把堆里的 `int` 距离转成 `float` 输出。这里**没有散列表、没有桶指针**——所谓「哈希」只是把浮点向量变成位串，检索仍是对全库的位并行扫描，只是每位比较变成一次异或加 popcount，代价远低于浮点距离。

<figure class="wiki-viz" data-viz="faiss-lsh-sign-step" data-kind="step-machine" data-title="一条向量经过随机旋转、阈值比较、位序拼装生成 nbits 位签名的推进过程"></figure>

### 它在索引族里的位置

`IndexLSH` 和 `IndexLattice`、`IndexPQ`、`IndexScalarQuantizer` 一样继承 `IndexFlatCodes`，只实现编码插槽，存储与搜索骨架复用家族代码。区别是它重写了 `search`——因为汉明距离不能用 `IndexFlatCodes` 的解码后 L2 路径，必须走 `hammings_knn_hc`。它也是 faiss 里少数「默认不需要训练」的索引：构造函数直接 `is_trained = !train_thresholds_in`，只有显式要求学阈值才需要 `train`。

<figure class="wiki-viz" data-viz="faiss-lsh-bucket-state" data-kind="collection-state" data-title="相同签名的向量共享同一组位模式、不同签名分开：哈希只减少比较量不减少比较对象"></figure>

## 数据结构长什么样

### 成员字段一览

```cpp
struct IndexLSH : IndexFlatCodes {
    int nbits;              // 签名位数
    bool rotate_data;       // 是否先做随机旋转
    bool train_thresholds;  // 是否学习逐位阈值
    RandomRotationMatrix rrot;
    std::vector<float> thresholds;
};
```

| 字段 | 类型 | 默认值 | 语义 |
|---|---|---|---|
| `nbits` | `int` | 构造参数 | 签名位数，决定码长与区分度 |
| `rotate_data` | `bool` | `true` | 构造时是否 `rrot.init(5)` 做随机旋转 |
| `train_thresholds` | `bool` | `false` | 是否逐维学中位数作为比较阈值 |
| `rrot` | `RandomRotationMatrix` | 按 `d`、`nbits` 构造 | 随机正交投影矩阵 |
| `thresholds` | `std::vector<float>` | 空 | 长度 `nbits` 的逐位阈值 |
| `code_size` | 继承字段 | `(nbits+7)/8` | 每条签名占的字节数 |
| `codes` | 继承字段 | 空 | `ntotal * code_size` 的连续位串缓冲 |

这张表有三处值得展开。第一，`code_size` 与 `nbits` 是严格的ceil关系，所以内存用量可以按「条数 × ceil(nbits/8)」精确估算——这是 LSH 相对 PQ 最大的优势：不需要存 `M × 2^nbits` 的码本，只存每条向量的签名。第二，`codes` 是 `IndexFlatCodes` 的 `MaybeOwnedVector<uint8_t>`，序列化时可指向 mmap 映射的页而不复制，于是「签名库」可以整块放在磁盘上按需换入。第三，`thresholds` 在 `transfer_thresholds` 之后会被清空，此时 `train_thresholds` 变回 false，签名逻辑回落成「和 0 比较」，但减阈值的动作已经固化进前一个 `LinearTransform` 的 bias——同一个逻辑换了承载位置。

把构造期、训练期、查询期的数据流串起来会更清楚：构造期由 `d`、`nbits` 定 `rrot` 与 `code_size`；训练期（可选）由训练集定 `thresholds`；入库期 `apply_preprocess` 与 `fvecs2bitvec` 把每条向量变成签名写进 `codes`；查询期同样的两步把查询向量变成签名，再交给汉明扫描。四段里只有训练期是可选的，其余三段对所有查询都必走。

### `rrot` 的维度关系

`RandomRotationMatrix rrot(d_in, nbits)` 里输入是 `d`、输出是 `nbits`。当 `rotate_data` 为真时走 `init(5)`，内部按 `d_out <= d_in` 与否分两路，都保证输出 `nbits` 维；当 `rotate_data` 为假时，构造函数硬校验 `d >= nbits`——因为不旋转时只能取原向量的前 `nbits` 个分量，位不够就没法编。这也解释了为什么 `nbits` 通常不大于 `d`：它本质是把 `d` 维压缩成 `nbits` 位，每位对应一个投影方向。

### 签名的位序与字节布局

`fvec2bitvec` 里 `uint8_t mask = 1`，第 `j` 次循环后 `mask <<= 1`，所以分量 0 落在最低位、分量 7 落在最高位，字节之间按向量顺序连续排列。`nbits` 不是 8 的倍数时，最后一个字节的高位补零。`BitstringWriter`/`BitstringReader` 也遵循同样的位序约定——这保证了 `sa_encode` 写出的码和 `BitstringReader` 读出的位能在同一套工具下互通。

### `thresholds` 的双段语义

`thresholds` 是长度 `nbits` 的浮点数组，每个元素对应一个投影维度的比较阈值。训练时用 `std::nth_element` 找中位数——注释明说这是为了用 O(n) 替代 `O(n log n)` 的排序。偶数 `n` 时取两个中间值的平均：`median = (median + xi[n/2-1]) / 2`。学完之后 `apply_preprocess` 逐维减掉它，于是「和 0 比较」变成「和中位数比较」，签名位接近各占一半。

`transfer_thresholds` 提供另一条路：把阈值搬进一个 `LinearTransform` 的 bias 里，然后清空 `thresholds`、关掉 `train_thresholds`。搬完之后预处理阶段就能用变换链统一处理，不必每次再减一次——这是组合层常见的「把运行时状态固化进前一阶段」手法。

<figure class="wiki-viz" data-viz="faiss-lsh-width-curve" data-kind="curve-plot" data-title="签名位宽 nbits 增加时桶内候选数下降、碰撞概率与漏检代价上升的曲线"></figure>

## 怎么实现的

### 构造函数：两条分支与一个训练开关

`IndexLSH(d, nbits, rotate_data, train_thresholds)` 先调 `IndexFlatCodes((nbits+7)/8, d)`，把码长固定下来；再赋 `nbits`、`rotate_data`、`train_thresholds`，构造 `rrot(d, nbits)`；然后 `is_trained = !train_thresholds_in`。若 `rotate_data` 为真就 `rrot.init(5)`——注意种子写死为 5，所有用默认参数构造的 `IndexLSH` 共享同一组随机方向，这不是 bug，而是让索引可复现；若为假则校验 `d >= nbits`，因为此时直接用原坐标前 `nbits` 维。

默认对象 `IndexLSH()` 把 `nbits` 设为 0、`rotate_data`/`train_thresholds` 都设为 false，是为反序列化准备的空壳。读入索引时先造这个空壳，再按文件里的字段逐个回填，所以构造期那些「写死种子 5」的动作不会在反序列化路径上重复执行——旋转矩阵 `A` 是从文件里读出来的，不是重新随机的。这一点对可复现性很关键：同一种子构造出的投影和序列化后恢复的投影必须逐位一致，否则签名全对不上。

`nbits` 与 `d` 的取值还影响 tight-frame 分支。当 `nbits > d` 且 `rotate_data` 为真时，`init` 先做 `nbits × nbits` 的方阵 QR，再截取前 `d` 列组成 `A`，此时投影不再是严格正交而是紧框架，能保留能量但会引入冗余。签名位之间因此不完全独立，前面「每位近似等概率」的估算会偏乐观。

### `apply_preprocess`：三段可叠加的预处理

这个函数按顺序做三件独立的事，每段都可能分配临时缓冲：

1. `rotate_data` 为真：`xt = rrot.apply(n, x)`，旋转并（若有 bias）平移。
2. 否则若 `d != nbits`：校验 `nbits < d`，分配 `new float[nbits*n]`，逐条复制前 `nbits` 个分量。
3. `train_thresholds` 为真：若前两步没分配缓冲就新分配一块并 `memcpy`，然后逐分量减去 `thresholds[j]`。

返回 `xt ? xt : x`——没任何预处理时直接返回原指针，调用方用 `unique_ptr` 的 `xt == x ? nullptr : xt` 判断是否需要释放。这个「返回可能是输入本身」的约定要求调用方小心，不能无条件 `delete`。

### `train`：只在需要时学中位数

`train` 第一步判断 `if (train_thresholds)`，默认为假时整个函数只剩 `is_trained = true` 一行。为真时先把 `train_thresholds` 临时置 false 再调 `apply_preprocess`——这是为了避免在这一次预处理里又减一次旧的阈值；拿到预处理结果后立刻恢复 true。接着把数据转置成 `transposed_x[j*n+i]`，让第 j 个投影维度的所有样本连续，再用两次 `nth_element` 取中位数写进 `thresholds[i]`。收尾 `is_trained = true`。

转置这一步是必要的：`apply_preprocess` 输出是 row-major `n × nbits`，而第 j 位的中位数需要把 n 个样本的第 j 个分量集中到连续内存，`nth_element` 才能在 O(n) 时间内跑完。

### `search`：参数拒绝、汉明堆与距离转换

`search` 开头三道检查的顺序值得记：`FAISS_THROW_IF_MSG(params, "search params not supported for this index")` 先拒绝任何 `SearchParameters`——LSH 没有可调的查询预算；再查 `k > 0`；再查 `is_trained`。然后 `apply_preprocess`、`fvecs2bitvecs` 编查询码，建 `int_maxheap_array_t res = {n, k, labels, idistances.get()}`，调 `hammings_knn_hc` 填充堆，最后把 `int` 距离逐个写进 `float* distances`。距离输出是整数汉明距转成浮点，不是 L2，也不是概率——调用方若拿它和 L2 距离混用会得到无意义的结果。

### `hammings_knn_hc` 的批量与堆

`hammings_knn_hc` 内部按 `with_simd_level_with_vpopcnt` 分派到不同 SIMD 等级，再按 `hamming_batch_size = 65536` 分批处理，避免一次性分配过大的中间距离矩阵。堆路径用最大堆维护当前最优的 k 个汉明距，所以复杂度是「候选数 × 码长 × popcount 吞吐」。注意它仍然访问了 `ntotal` 条码——位运算让它快，但没有把它变成亚线性查找。

### `sa_encode`/`sa_decode` 的 ±1 约定

头文件注释特别说明：解码出来的是 `+1`/`-1`，不是 `0`/`1`。`bitvecs2fvecs` 调 `binary_to_real` 把位还原成符号值；若 `train_thresholds` 为真还要加回阈值；若 `rotate_data` 为真则 `rrot.reverse_transform` 逆旋转回原空间；若 `nbits != d` 则只把前 `nbits` 个分量拷回 `x + i*d`，其余留原样。这个 ±1 约定意味着解码向量不是原向量的近似幅值，只是符号方向——LSH 的码本质上丢弃了幅值信息。

## 一次操作里数据怎么变

拿 `d = 128`、`nbits = 64`、`rotate_data = true`、`train_thresholds = false` 走一遍。构造后 `rrot.init(5)` 生成一个 64×128 的正交矩阵，`code_size = (64+7)/8 = 8` 字节，`is_trained = true`。

| 步骤 | 动作 | `is_trained` | `codes` 变化 | 查询比较量 |
|---|---|---|---|---|
| 0 | 构造 | `true` | 空 | — |
| 1 | `add(1000, x)`：`sa_encode` 旋转+判符号 | `true` | 扩到 8000 字节，写 1000 条 8 字节签名 | — |
| 2 | `search(1, q, 10)`：`apply_preprocess` 旋转查询 | `true` | 只读 | 1000 条 × 8 字节 |
| 3 | `fvecs2bitvecs` 编查询签名 | `true` | 只读 | 8 字节 |
| 4 | `hammings_knn_hc` 扫全部码、堆取 Top-10 | `true` | 只读 | 1000 次 popcount |

注意第 1 步与第 2 步是两次独立的编码：入库时对 1000 条向量各旋转一次，查询时对 1 条查询向量旋转一次。两次都用同一个 `rrot`（种子 5 生成的固定矩阵），否则签名空间不一致、汉明距没有意义。这也是为什么反序列化必须恢复原矩阵而不是重新随机——前面提过，构造期的 `init(5)` 只在新建时跑。

第 4 步的「1000 次 popcount」是按每条向量一次扫描算的。若 `nbits = 64`，每条 8 字节，`hammings_knn_hc` 在 AVX2 路径上一次能比较多个 64 位字，所以实际吞吐远高于 1000 次标量 popcount；但比较的对象仍是全部 1000 条，没有一条被哈希桶跳过。

### 一位的生成过程

取查询向量某个旋转后的分量 `xt[3] = 0.02`：

| 条件 | 结果位 | 说明 |
|---|---|---|
| `train_thresholds = false` | `1` | `0.02 >= 0`，直接判正 |
| `thresholds[3] = 0.05` | `0` | 减阈值后 `-0.03 < 0`，判负 |

同一个人为构造的例子展示了阈值的威力：没有阈值时一位被「恒正」的微小分量占满，有了中位数阈值后这位重新变得均衡。

### 位宽与候选集

假设真实近邻的签名和查询签名平均只差 `e` 位，而随机无关向量平均差 `nbits/2` 位。把接受半径设成 `r`：

| `nbits` | 随机向量落入半径 r=8 的概率 | 含义 |
|---|---|---|
| 32 | 约 20% | 桶很大，候选多、比较量大 |
| 64 | 约 2% | 候选锐减，比较量小 |
| 128 | 约 0.02% | 候选极少，但真近邻更容易被漏掉 |

这几行数字来自二项分布的直观估算：把 `nbits` 个独立伯努利位里「差异位不超过 8」的概率算出来，位越多这个概率越低。它说明位宽同时影响两件事——随机向量撞进小半径的机会（决定区分度）和真近邻落在小半径内的机会（决定召回）。实际系统里没有独立的「半径」旋钮，`hammings_knn_hc` 直接按汉明距排序取 Top-K，但这两股力量的权衡仍然通过 `nbits` 体现。

位宽的代价还体现在编码端：`rrot.apply` 的输出维度就是 `nbits`，位越宽矩阵乘法越贵；`fvec2bitvec` 每 8 位装一个字节，位越宽签名越长、扫描时的 popcount 次数也越多。所以 `nbits` 不是「越大越好」——它同时抬高了旋转成本、存储成本和召回风险，只在区分度上带来收益。

## 关键取舍

**取舍一：随机旋转换掉了坐标偏倚。** 不旋转时签名位由原坐标符号决定，相关维度会浪费位；旋转把信息摊匀，让每位接近等概率。代价是多一次 `d × nbits` 的矩阵乘法，以及一个写死种子 5 的固定随机方向——数据分布极端时这组方向不一定最优，但换来可复现性。

**取舍二：位运算换掉了浮点距离。** 汉明距离用异或加 popcount，比 `d` 次浮点乘加便宜一个数量级；代价是丢掉幅值信息，距离语义从「欧氏远近」变成「符号是否一致」。所以 LSH 适合二值化后仍有区分度的场景，不适合幅度本身携带关键信息的场景。

**取舍三：全扫描换掉了哈希桶。** 很多教科书里的 LSH 会建散列表，只比同桶向量；faiss 的 `IndexLSH` 直接扫全库位串。好处是实现简单、无桶膨胀与冲突链表管理；坏处是复杂度仍线性于 `ntotal`，只是常数小。**用「实现简单」换掉了「亚线性查询」。**

**取舍四：默认不训练换掉了逐位自适应。** `train_thresholds` 默认 false，`is_trained` 默认 true，开箱即用；打开后能学到中位数阈值、提升位均衡度，但多一遍 O(n) 的 `nth_element` 与一次转置。faiss 把选择权交给调用方，代价是「默认配置对偏移数据不够好」这个坑要自己发现。

## 边界与常见误解

**误解一：以为 `IndexLSH` 会建哈希桶、只比较同签名向量。** 不会。它把签名存进 `codes` 数组，查询时用 `hammings_knn_hc` 扫全部 `ntotal` 条码，只是把浮点距离换成汉明距离。所谓「哈希」只发生在编码阶段。

**误解二：以为不训练就不能查。** 默认 `train_thresholds = false` 时 `is_trained` 构造即为 `true`，直接 `add` 就能查。只有显式要求学阈值才需要 `train`，此时 `is_trained` 先被置 false、训练完再置回 true。

**误解三：以为 `search` 能传 `SearchParameters` 调 `nprobe` 之类的预算。** 第一行就 `FAISS_THROW_IF_MSG(params, "search params not supported for this index")`，任何非空参数都被拒绝。LSH 查询没有可调旋钮。

**误解四：以为解码出来是 0/1。** 头文件明写解码成 `+1/-1`。`bitvecs2fvecs` 还原的是符号值，不是原始幅值，因此 `reconstruct` 得到的向量只有方向没有大小。

**误解五：以为 `nbits` 可以超过 `d`。** 当 `rotate_data = false` 时构造函数硬校验 `d >= nbits`，因为不旋转时只取前 `nbits` 个原坐标，位不够直接抛异常。旋转分支虽不校验这条，但输出维度 `nbits` 大于输入时走 tight-frame 分支，语义已不是纯正交投影。

**误解六：以为随机种子随实例变化。** 默认构造走 `rrot.init(5)`，种子写死。所有默认 `IndexLSH` 共享同一组随机方向——这保证了序列化后跨进程一致，但也意味着你无法通过换实例得到不同投影。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IndexLSH.h` | `IndexLSH` | 类声明、四个核心字段与预处理接口 |
| `faiss/IndexLSH.cpp` | `apply_preprocess` | 旋转、截断、减阈值三段预处理 |
| `faiss/IndexLSH.cpp` | `train` | 转置后用 `nth_element` 学逐位中位数 |
| `faiss/IndexLSH.cpp` | `search` | 拒绝参数、编查询签名、汉明堆取 Top-K |
| `faiss/VectorTransform.cpp` | `RandomRotationMatrix` | `init` 用 QR 生成随机正交投影 |
| `faiss/utils/hamming.cpp` | `fvec2bitvec` | 逐分量判符号、每 8 位装一字节 |
| `faiss/utils/hamming.cpp` | `hammings_knn_hc` | 按SIMD分派、分批量扫描的汉明 Top-K |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`IndexLSH` 与 `hamming` 工具的原始实现，本页所有符号的出处。
- [Locality-Sensitive Hashing 原始论文（Gionis et al.）](https://www.cs.princeton.edu/courses/archive/spring13/cos598B/bio/papers/lsh.pdf)：随机超平面签名的理论基础，解释为何近邻更可能共享签名。
- [faiss wiki: Guidelines to choose an index](https://github.com/facebookresearch/faiss/wiki/Guidelines-to-choose-an-index)：LSH 在 faiss 索引谱系中的定位与适用规模。

## 与主核 / AI 的关系

主核的向量检索以浮点距离为主，LSH 提供了一条「把距离计算降到位运算」的旁路。对 agent 设计有五条启示：

1. **降维要保留区分度。** 随机旋转把相关维度摊匀，才让每一位都携带信息。给 agent 做特征压缩时，先检查各维是否相关，别直接对原始坐标做粗暴降维。
2. **默认配置要问「对不对」，不只是「能不能」。** `is_trained = true` 让 LSH 开箱可用，但默认阈值 0 对偏移数据并不均衡。可用与最优是两回事，接口应当把这一点暴露给调用方。
3. **算法名不等于数据结构。** 叫「哈希」却没有哈希表，叫「索引」却仍全扫描。理解系统要看实际执行路径，不能被名字带偏。
4. **位运算的收益是常数级的。** 汉明扫描比浮点快一个数量级，但复杂度依然是 O(n)。真正想要亚线性就要换数据结构，而不是换距离公式。
5. **距离语义一变，调用契约就变。** LSH 返回的是整数汉明距，和 L2 不可混用。凡是把一种度量替换成另一种，都要同步检查上游的比较、阈值与排序逻辑是否还成立。
