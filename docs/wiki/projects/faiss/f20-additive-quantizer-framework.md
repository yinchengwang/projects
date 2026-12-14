---
project: faiss
feature: additive-quantizer-framework
title: AdditiveQuantizer 加性量化框架：多层码本叠加、贪心与束搜索编码
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/AdditiveQuantizer.h
    symbols: [AdditiveQuantizer, codebooks, nbits, codebook_offsets, tot_bits, Search_type_t]
  - path: faiss/impl/AdditiveQuantizer.cpp
    symbols: [set_derived_values, decode, decode_unpacked, compute_codebook_tables, compute_LUT, pack_codes]
  - path: faiss/impl/ResidualQuantizer.h
    symbols: [ResidualQuantizer, max_beam_size, train_type, Train_progressive_dim, Train_top_beam]
  - path: faiss/impl/ResidualQuantizer.cpp
    symbols: [train, compute_codes_add_centroids, refine_beam, beam_search_encode_step]
  - path: faiss/impl/LocalSearchQuantizer.h
    symbols: [LocalSearchQuantizer, train_iters, train_ils_iters, icm_encode]
  - path: faiss/impl/LocalSearchQuantizer.cpp
    symbols: [train, compute_codes_add_centroids, icm_encode]
---

# AdditiveQuantizer 加性量化框架：多层码本叠加、贪心与束搜索编码

## 先讲个场景

你已经熟悉 PQ：把向量切成 M 段，每段各自量化，解码时把 M 段**拼接**起来。现在有一种看似相近、实则不同的想法：把向量表示成 M 个分量之**和**——每一层码本贡献一个增量向量，M 层加起来逼近原向量。残差量化就是最直观的一例：第一层用码本近似原向量，算出残差；第二层用另一张码本近似这个残差，再算新残差；如此逐层推进，残差越来越小。

问题来了。第一层选哪个码字容易——找最近的即可；第二层该选哪个？如果第一层选错了，后面的层都在为一个错误的残差做补偿。逐层贪心（每层只求当前残差最优）实现简单但会锁死在局部最优；保留多个候选、走完所有层再回溯选全局最优（束搜索）精度更高，但编码慢得多。两套编码策略、多种量化变体（残差量化 RQ、局部搜索量化 LSQ、乘积加性量化 PAQ）如果各写各的，重复代码会淹没差异。

faiss 用 `AdditiveQuantizer` 把这个共性抽成一个框架：统一的码本存储、统一的解码公式、统一的派生量推导，把「怎么编码」留成纯虚函数 `compute_codes_add_centroids`。这一页讲这个框架的数据布局、逐层叠加的解码数学、贪心与束搜索两条编码路线，以及它们各自的代价。

## 一句话职责

`AdditiveQuantizer` 是 faiss 里所有「解码结果等于 M 个码本向量之和」的量化器的抽象基类：它用 `codebooks` 存 M 层码本、`nbits` 存每层位宽、`codebook_offsets` 划分各层边界，把解码实现成「逐层取码本向量累加」，并把编码委托给子类的 `compute_codes_add_centroids`——残差量化用束搜索逐层减残差，局部搜索量化用 ICM 迭代优化，两者共享这份框架。

## 机制是什么

### 加性与乘积的根本区别

`AdditiveQuantizer.h` 开头写得明白：PQ 的解码是 M 个子向量**拼接**（concatenation），加性量化器的解码是 M 个子向量**求和**（sum）。设第 m 层码本是 `C_m`，码字编号是 `i_m`，则解码向量是 `x_hat = Σ_m C_m[i_m]`。每一层的码本都在完整的 d 维空间里，贡献的是一个「增量向量」，而不是某个子空间的一段。

这个区别带来两个后果。其一，加性量化的表达能力更强——M 层叠加能组合出 `∏(2^nbits[m])` 个点，而这些点不是笛卡尔积网格，而是更灵活的叠加结构。其二，编码更难——PQ 各段独立、每段各自找最近中心即可；加性量化各层耦合，第 m 层的最优选择依赖前面所有层的选择。这正是贪心与束搜索两种编码策略存在的理由。

### 码本存储：一张大表 + 偏移数组

框架不存 M 张独立码本，而是把全部码本向量塞进一张 `codebooks` 大表，用 `codebook_offsets` 划界。第 m 层的码本占 `codebook_offsets[m]` 到 `codebook_offsets[m+1]` 行，每行 d 个 float。`set_derived_values` 计算这些偏移：`codebook_offsets[0] = 0`，每层 `codebook_offsets[m+1] = codebook_offsets[m] + 2^nbits[m]`，同时累加 `tot_bits = Σ nbits[m]`，最后 `total_codebook_size = codebook_offsets[M]`。

位宽每层可以不同——`nbits` 是一个 `std::vector<size_t>`。这比 PQ 的全局统一 nbits 更灵活：残差量化可以让第一层 8 位、后续层各 4 位，因为越往后残差越小、需要的精度越低。`set_derived_values` 还检查每层 nbits 在 0–31 之间，用 `add_no_overflow` 防止偏移累加溢出。

### 解码公式：第一层复制，后续层累加

`decode` 的实现直白得近乎朴素：对每条码，`BitstringReader` 按 `nbits[m]` 逐层读出码字编号 `idx`，取 `codebooks.data() + d*(codebook_offsets[m]+idx)` 指向的 d 维向量；m=0 时 `memcpy` 到输出，m>0 时 `fvec_add(d, xi, c, xi)` 累加进去。`decode_unpacked` 与 `decode_64bit` 是同一公式的两种输入形态——前者码字是未打包的 int32 数组，后者从一个 64 位整数里按位取各层编号。

这条公式是加性框架的「契约」：任何子类只要按这个布局填 `codebooks`，解码就自动成立。编码可以千差万别，解码只有一种——这正是抽象的价值。

### 编码留白：纯虚的 compute_codes_add_centroids

`compute_codes` 有实现，直接转调 `compute_codes_add_centroids(x, codes, n, nullptr)`；后者是纯虚，签名带一个可选的 `centroids` 参数（要加到 x 上的中心，用于 IVF 残差场景）。三个已知实现分别来自 `ResidualQuantizer`、`LocalSearchQuantizer`、`ProductAdditiveQuantizer`。框架不规定怎么选码字，只规定码字怎么打包：`pack_codes` 用 `BitstringWriter` 按 `nbits[m]` 把各层编号写进位紧凑的 `code_size = (tot_bits + 7)/8` 字节。

### 残差量化：逐层减残差 + 束搜索

`ResidualQuantizer::train` 是最典型的逐层实现。它维护一组残差向量 `residuals`（初始就是训练数据），第 m 层对当前残差跑 k-means 得到 `cur_codebooks`，写进大表的对应位置；然后用 `beam_search_encode_step` 对残差编码，把每层码字与剩余残差交给下一层。`cur_beam_size` 逐层扩大：`new_beam_size = min(cur_beam_size * K, max_beam_size)`，K 是本层码本大小（`1 << nbits[m]`），`max_beam_size` 默认 5。

这里就是贪心与束搜索的分界：`cur_beam_size = 1` 时每层只保一个最优候选，等价于逐层贪心；`cur_beam_size > 1` 时每层保留多个候选分支，展开后再取最优，即束搜索。`train_type` 的 `Train_top_beam` 标志还能让训练只看束的第一个元素（更快但更不准）。`Train_progressive_dim` 是默认的渐进维度聚类，`Train_refine_codebook` 则在首轮之后追加码本精修迭代。

### 局部搜索量化：ICM 迭代优化

`LocalSearchQuantizer` 走另一条路：它不逐层贪心，而是用 ICM（迭代条件模式）反复优化所有层的码字组合。`train` 跑 `train_iters` 轮（默认 25），每轮用 `icm_encode` 编码、更新码本，`train_ils_iters`（默认 8）控制局部搜索的迭代次数。编码时 `compute_codes_add_centroids` 同样调用 `icm_encode`——对一个码字，固定其他层，选使总误差最小的那个，逐层轮流优化直到收敛。这是「坐标下降」思路，与 RQ 的逐层残差推进是不同的优化路径。

### 搜索类型：norm 的去留

`Search_type_t` 枚举了多种搜索模式：`ST_decompress` 直接解压码再算距离，`ST_LUT_nonorm` 用查找表但不管范数（适合内积或归一化向量），`ST_norm_float` / `ST_norm_qint8` / `ST_norm_qint4` / `ST_norm_cqint8` / `ST_norm_cqint4` / `ST_norm_lsq2x4` / `ST_norm_rq2x4` 则把向量范数额外存进码（占 `norm_bits` 位），用不同的量化方式。`set_derived_values` 按 search_type 定 `norm_bits`，并把它累加进 `tot_bits`——所以范数位也算进 `code_size`。`compute_LUT` 用 `sgemm_` 一次算出查询与所有码本条目的内积表，是快速距离计算的基础。

<figure class="wiki-viz" data-viz="faiss-aq-codebook-layers" data-kind="layer-graph" data-title="M 层码本逐层叠加近似原向量：每层贡献一份增量，层数越多误差越小"></figure>

## 数据结构长什么样

### AdditiveQuantizer 的字段

```cpp
struct AdditiveQuantizer : Quantizer {
    size_t M;                          // 码本层数
    std::vector<size_t> nbits;         // 每层位宽
    std::vector<float> codebooks;      // 全部码本向量，连续存放
    std::vector<uint64_t> codebook_offsets; // 每层在大表里的起止行
    size_t tot_bits = 0;               // 各层位数之和（含范数位）
    size_t norm_bits = 0;              // 范数占用位数
    size_t total_codebook_size = 0;    // 码本向量总行数
    bool only_8bit = false;            // 是否全是 8 位（可用快解码）
    Search_type_t search_type;         // 搜索/范数模式
    bool is_trained = false;
    size_t max_mem_distances = 5 * (size_t(1) << 30); // 束搜索内存上限
};
```

| 字段 | 作用 |
|---|---|
| `codebooks` | M 层码本拼成的一张大表，`total_codebook_size × d` 个 float |
| `nbits` | 每层位宽向量，长度等于 M，各层可不同 |
| `codebook_offsets` | 长度 M+1，第 m 层的码本占 `[offset[m], offset[m+1])` 行 |
| `tot_bits` | `Σ nbits[m] + norm_bits`，决定 `code_size` |
| `only_8bit` | 各层都是 8 位时可用更快解码（nbits=0 不计入） |
| `max_mem_distances` | 束搜索的距离表内存上限，控制分块大小 |

### 一张码本大表的布局

设 `d = 8`、`M = 3`、`nbits = [8, 4, 4]`，则 `codebook_offsets = [0, 256, 272, 288]`，`total_codebook_size = 288`，`tot_bits = 16`，`code_size = 2` 字节。`codebooks` 是一块 `288 × 8 = 2304` 个 float 的连续缓冲：

| 层 m | 行区间 | 行数 | 每行维度 | 含义 |
|---|---|---|---|---|
| 0 | `[0, 256)` | 256 | 8 | 第一层码本，近似原向量 |
| 1 | `[256, 272)` | 16 | 8 | 第二层码本，近似第一层残差 |
| 2 | `[272, 288)` | 16 | 8 | 第三层码本，近似第二层残差 |

解码一条码时，从 2 字节里按位读出三个编号 `i0`（8 位）、`i1`（4 位）、`i2`（4 位），取三行向量相加：`C_0[i0] + C_1[i1] + C_2[i2]`。

### 一条码的位打包

`pack_codes` 用 `BitstringWriter` 按层顺序写：`bsw.write(codes1[m], nbits[m])`，各层编号按位拼接；若 `norm_bits != 0`，末尾再写 `encode_norm(norms[i])`。`code_size = (tot_bits + 7) / 8` 向上取整。上例 16 位正好 2 字节；若 nbits 不是 8 的倍数，编号会跨字节边界——`BitstringReader` 按相反顺序读出来，保证编解码对称。

nbits=0 的层不占位数、码本只有 1 行（因为 `2^0 = 1`），相当于该层贡献一个固定向量。`set_derived_values` 里 `only_8bit` 的判定跳过 nbits=0 的层——只有所有非零层都是 8 位时才走快解码路径。

### 从码本条目派生出的两张表

`compute_codebook_tables` 为搜索加速预计算两张表：`centroid_norms`（每个码本条目的 L2 范数平方）与 `codebook_cross_products`（第 m 层条目与前面所有层码本的内积）。后者用 `sgemm_` 批量算，大小是 `Σ_m (2^nbits[m] × codebook_offsets[m])`。这两张表服务于 `ST_norm_from_LUT` 等模式——用查表代替逐条解码算范数，代价是额外的内存（框架用 `max_mem_distances` 控制上限）。

### 三个子类的分化

| 子类 | 编码方式 | 关键旋钮 |
|---|---|---|
| `ResidualQuantizer` | 逐层减残差 + 束搜索 | `max_beam_size`、`train_type`、`use_beam_LUT` |
| `LocalSearchQuantizer` | ICM 坐标下降迭代 | `train_iters`、`train_ils_iters` |
| `ProductAdditiveQuantizer` | 多级乘积结构 | 子量化器配置 |

三者共享 `AdditiveQuantizer` 的码本布局与解码公式，只在 `compute_codes_add_centroids` 上分道扬镳。这是「一个接口、多种优化策略」的典型结构。

### codebook_cross_products 的维度推导

`compute_codebook_tables` 预计算的交叉内积表不是规则矩阵——它按层变长。对第 m 层（m≥1），表的那一段有 `2^nbits[m] × codebook_offsets[m]` 个元素：行是本层码字编号，列是「前面所有层码本拼起来」的条目编号。以上例 nbits=[8,4,4] 看：

| m | 本层码字数 2^nbits[m] | 前面层数 codebook_offsets[m] | 交叉表段大小 |
|---|---|---|---|
| 1 | 16 | 256 | 16 × 256 = 4096 |
| 2 | 16 | 272 | 16 × 272 = 4352 |

整张表 8448 个 float，约 33 KB。它用 `sgemm_` 一次算出（源码里的 `sgemm_("Transposed","Not transposed",...)`），服务于「查询到码字的距离需要扣掉层间内积」这类计算——两层码本向量不正交时，单纯累加各层与查询的内积会重复计算交叉项，交叉表用来修正它。`centroid_norms` 则是每个码本条目的范数平方，供 L2 距离用 `||q||² - 2·q·x + ||x||²` 展开时取最后一项。

### 派生量的溢出防线

`set_derived_values` 里每个累加都走 `add_no_overflow`、`mul_no_overflow`，`compute_codebook_tables` 里也逐段检查 `codebooks.size() >= total_codebook_size * d`。这不是多余的谨慎：nbits 上限 31，`2^31` 已经是二十亿行，再乘 d 很容易越过 size_t 或 32 位 FINTEGER 的边界。框架在推导阶段就把溢出挡住，而不是等 `sgemm_` 拿到非法维度才崩——这与 f18 看到的多义模式入口守卫是同一类「前置拒绝」纪律。

<figure class="wiki-viz" data-viz="faiss-aq-greedy-beam-steps" data-kind="step-machine" data-title="残差量化逐层选码减残差的推进过程"></figure>

## 怎么实现的

### 第一步：构造推导派生量

`AdditiveQuantizer(d, nbits, search_type)` 的初始化列表设 `M = nbits.size()`、`nbits = nbits_in`、`search_type`，函数体调 `set_derived_values`。后者逐层算 `codebook_offsets`、累加 `tot_bits`、按 search_type 定 `norm_bits`、最后得 `code_size`。这一步不碰数据，只算布局——之后的码本填充、编码、解码都依赖这张派生表。

### 第二步：训练填码本，各子类不同

框架的 `train` 是纯虚（在 `Quantizer` 基类里）。`ResidualQuantizer::train` 逐层跑 k-means：`cur_beam_size` 从 1 起，每层对本层残差聚类得 `cur_codebooks`，拷进 `codebooks` 的对应偏移，再用 `beam_search_encode_step` 产生下一层的残差与码字。`LocalSearchQuantizer::train` 跑 `train_iters` 轮 ICM，每轮编码 + 更新码本。两者收尾都置 `is_trained = true`，再按需 `train_norm` 与 `compute_codebook_tables`。

### 第三步：编码委托给纯虚函数

`compute_codes` 转调 `compute_codes_add_centroids`，后者由子类实现。`ResidualQuantizer` 的实现按 `use_beam_LUT` 选 `compute_codes_add_centroids_mp_lut0` 或 `lut1`，按 `max_mem_distances / memory_per_point()` 算批大小分块处理，避免束搜索的距离表撑爆内存。`LocalSearchQuantizer` 的实现走 `icm_encode`，迭代优化各层码字。

### 第四步：解码统一为累加

`decode` 按位读码、逐层取码本向量累加——第一层 `memcpy`，后续层 `fvec_add`。`FAISS_THROW_IF_NOT_MSG(is_trained, "The additive quantizer is not trained yet.")` 守卫在最前面。这条公式对三个子类完全一致，是框架最稳定的部分。

### 第五步：束搜索与贪心的编码差异

RQ 训练里 `new_beam_size = min(cur_beam_size * K, max_beam_size)` 是束宽推进的核心。贪心路径 `cur_beam_size = 1`，每层只留一个候选，选当前残差最近的码字就往下走——局部最优，但编码成本 O(M×K)。束搜索路径保留多个候选，每层把每个候选展开 K 个分支、取距离最小的 `max_beam_size` 个继续——编码成本 O(M×K×beam)，换来全局更优的码字组合。

### 第六步：搜索时的 LUT 与范数

`compute_LUT` 用 `sgemm_` 算查询与所有码本条目的内积表，`compute_inner_prod_with_LUT` 把它按层累加得到所有虚拟码字的内积。`knn_centroids_inner_product` / `knn_centroids_L2` 在这张表上做精确搜索——但码字总数是 `2^tot_bits`，只在位数不多时可行。`compute_centroid_norms` 用 `decode_64bit` 解码每个虚拟码字再算范数，是 `ST_norm_from_LUT` 模式的预处理。

<figure class="wiki-viz" data-viz="faiss-aq-greedy-vs-beam" data-kind="state-diff" data-title="贪心编码与束搜索编码的码字选择差异"></figure>

## 一次操作里数据怎么变

拿 `d = 8`、`M = 3`、`nbits = [8,4,4]`、`ResidualQuantizer`、`max_beam_size = 4`、一条向量走完整流程。

| 步 | 动作 | `codebook_offsets` | 残差 | 束宽 | 一条码 |
|---|---|---|---|---|---|
| 0 | 构造 | `[0,256,272,288]` | 无 | 1 | 未编码 |
| 1 | 第 0 层聚类 | 填 `[0,256)` | 原向量 − C0[i0] | 1→4 | i0 定 |
| 2 | 第 1 层聚类 | 填 `[256,272)` | 上一步残差 − C1[i1] | 4→4 | i0,i1 定 |
| 3 | 第 2 层聚类 | 填 `[272,288)` | 新残差 − C2[i2] | 4→4 | i0,i1,i2 定 |
| 4 | `pack_codes` | 不变 | 不变 | — | 2 字节码 |
| 5 | `decode` | 只读 | 不用 | — | C0[i0]+C1[i1]+C2[i2] |

第 1 步束宽从 1 扩到 4（min(1×256, 4)），之后保持 4（min(4×16, 4)）。`max_beam_size = 4` 封顶了束宽——这是精度与编码成本的旋钮。第 4 步把三个编号按 8/4/4 位打包进 2 字节。第 5 步解码只读 `codebooks`，把三行向量加起来重建近似。

### 束宽的两条路线对照

同一配置把 `max_beam_size` 改成 1，束宽永远停在 1——每层只保一个候选，退化为逐层贪心。差异在第 1 层就出现：贪心选「当前残差最近」的唯一码字，束搜索保留 4 个候选，第 2 层从这 4 个分支各展开 16 个子候选、取全局最近的 4 个继续。层数越多，贪心的局部最优累积越明显；束搜索用 4 倍编码成本换取更低的总体误差。

### 内存上限如何限制束搜索

`ResidualQuantizer::compute_codes_add_centroids` 先算 `bs = max_mem_distances / memory_per_point()`，`memory_per_point` 按束宽估算每条向量要占的残差与距离表内存。批大小本机算不出来就把 bs 兜底为 1，逐条编码。这保证束搜索的内存可控——`max_mem_distances` 默认 5 GB，束宽或 d 很大时自动切小块，代价是并行度下降。

### 与残差量化同构的 LSQ 路径

`LocalSearchQuantizer` 不走逐层残差，而是 `icm_encode` 反复扫各层：固定其他层，为第 m 层选使总误差最小的码字，逐层轮转。`train_iters = 25` 控制训练轮数，`train_ils_iters = 8` 控制每轮局部搜索的深度。它和 RQ 共享解码公式与码本布局，区别只在编码时的优化策略——这正是框架抽象的价值：换算法不换存储。

### 范数编码的四条分支

`encode_norm` 按 search_type 把浮点范数压进 `norm_bits`：`ST_norm_float` 用 `memcpy` 取 float 的 32 位模式（无损但占 4 字节）；`ST_norm_qint8` / `ST_norm_qint4` 按 `norm_min`/`norm_max` 线性量化到 8/4 位；`ST_norm_cqint8` / `ST_norm_cqint4` 用 `qnorm.assign` 做非均匀标量量化；`ST_norm_lsq2x4` / `ST_norm_rq2x4` 用 2 层 4 位 RQ/LSQ 量化范数，码本展平成 256 项存进 `norm_tabs`。`decode_qcint` 从 `qnorm.get_xb()[c]` 取回代表值。四条分支的码长与精度各不相同，但都只占 `code_size` 尾部的那几位——解码时框架按同样布局读出来，不影响 M 层码本的累加公式。

## 关键取舍

### 取舍一：叠加换表达能力，换来获取最优的编码难题

加性量化能组合出比笛卡尔积更灵活的码字集合，同等码长下重构质量通常优于 PQ；代价是各层耦合，编码必须做贪心近似或束搜索，没有 PQ 那种「各段独立取最近」的廉价编码。faiss 把两种策略都实现出来，让用户按精度/速度需求选。

### 取舍二：束宽是精度旋钮，也是成本旋钮

`max_beam_size` 从 1（贪心）加到 5（默认）再到更大，编码成本线性上升，重构误差下降。训练阶段 `cur_beam_size` 逐层翻倍直到触顶，反映「浅层对误差贡献大、值得多探索」的直觉。faiss 默认 5 是在大量实验后的折中——它不是越大越好，因为束宽超过一定值后精度增益趋平。

### 取舍三：各层独立位宽换精细控制

PQ 所有子量化器共享 nbits，加性框架允许每层不同。这让「浅层高精度、深层低精度」成为可能——残差逐层变小，后层不需要那么多位。`set_derived_values` 逐层算偏移、累加位数，天然支持这种非均匀配置；代价是布局更复杂，位打包要按每层 nbits 逐段写。

### 取舍四：范数作为可选项挂在码尾

`ST_decompress` 不存范数、码最短；`ST_norm_*` 系列把范数按不同位数量化后追加在码尾，让搜索能用 LUT 算近似距离而不必完全解码。这是「要不要为搜索速度多付几位」的权衡——范数位增加码长，但省掉每次距离的解码开销。

## 边界与常见误解

**误解一：以为加性量化就是 PQ 换了个名字。** 不是。PQ 解码是 M 段**拼接**，加性量化解码是 M 层**求和**。一个在子空间里独立量化，一个在完整空间里叠加增量，编码难度完全不同。

**误解二：以为 `max_beam_size = 5` 是编码成本的上限。** 它是束宽上限，但编码成本还受层数 M、每层码本大小 K 与 batch 切分影响。`memory_per_point` 与 `max_mem_distances` 控制的是内存，不是时间。

**误解三：以为逐层贪心等于残差量化的标准做法。** RQ 默认 `max_beam_size = 5`，训练时 `cur_beam_size` 会扩到 5——默认就是束搜索，不是贪心。要贪心得显式把 `max_beam_size` 设成 1。

**误解四：以为 `nbits` 必须各层相同。** 不。`nbits` 是 `std::vector<size_t>`，每层独立设置；`codebook_offsets` 与 `tot_bits` 都逐层推导。只有 PQ 才要求全局统一 nbits。

**误解五：以为 `compute_LUT` 能对所有码字做精确搜索。** 只在 `2^tot_bits` 不大时可行。`knn_centroids_*` 枚举所有虚拟码字——层数多、位宽大时这个数是天文数字，必须走 IVF 分桶或近似路径。

**误解六：以为 `is_trained` 由框架统一置位。** 不。`AdditiveQuantizer` 的 `is_trained` 只是字段，置位由各子类的 `train` 收尾完成（`ResidualQuantizer::train`、`LocalSearchQuantizer::train` 各自写）。解码前的守卫检查的是子类写好的值。

**误解七：以为 `decode` 与 `compute_codes` 都由子类实现。** 只有编码（`compute_codes_add_centroids`）是纯虚。解码在基类里统一实现——逐层取码本向量累加，三个子类共享。这是框架最核心的复用点。

**误解八：以为范数位不算进码长。** 算。`set_derived_values` 把 `norm_bits` 累加进 `tot_bits`，`code_size = (tot_bits + 7) / 8` 包含范数位。`ST_norm_float` 的 32 位范数会让码长额外增加 4 字节。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/AdditiveQuantizer.h` | `AdditiveQuantizer` | 框架基类：码本大表、派生量、搜索类型枚举 |
| `faiss/impl/AdditiveQuantizer.cpp` | `set_derived_values` | 逐层算偏移、累加位数、推导 code_size |
| `faiss/impl/AdditiveQuantizer.cpp` | `decode` | 逐层取码本向量累加的统一解码公式 |
| `faiss/impl/AdditiveQuantizer.cpp` | `compute_codebook_tables` | 预计算范数与层间内积表 |
| `faiss/impl/ResidualQuantizer.cpp` | `train` | 逐层 k-means + 束搜索推进残差 |
| `faiss/impl/ResidualQuantizer.h` | `max_beam_size` | 束宽上限，贪心/束搜索的切换旋钮 |
| `faiss/impl/LocalSearchQuantizer.h` | `train_iters` | ICM 迭代轮数与局部搜索深度 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`AdditiveQuantizer` 与三个子类的定义与实现出处。
- [Residual Quantization 论文](https://arxiv.org/abs/2106.00882)：残差量化与加性量化框架的理论背景。
- [Local Search Quantization 论文](https://arxiv.org/abs/1906.03707)：ICM 局部搜索量化的方法与实验。

## 与主核 / AI 的关系

主核用定长 `vstore` 保留 fp32 精度，加性量化用多层码本叠加换空间——两者在「定长记录换算术寻址」上同构，但一个有损一个无损。五条工程启示：

1. **把共性做成基类、把差异做成纯虚。** `AdditiveQuantizer` 统一了码本布局与解码，`compute_codes_add_centroids` 留给子类。给 agent 设计多种算法共用一套存储时，先找出「唯一不变的那一步」（这里是解码累加），把它固定在基类，其余留给实现。

2. **精度旋钮要显式且可解释。** `max_beam_size` 从 1 到 5 是贪心到束搜索的连续谱，`nbits` 逐层可调。给 agent 暴露参数时，要让它理解每个旋钮对应哪种算法路径，而不是一个黑盒数字。

3. **内存上限要内建在算法里。** `max_mem_distances` 让束搜索自动分块，避免爆内存。给 agent 写搜索/优化算法时，把内存预算做成一等参数，而不是寄希望于调用方估算。

4. **同一份存储可以承载多种算法。** RQ 与 LSQ 码本布局、解码公式完全一致，只换编码策略。这种「存储与算法解耦」让系统能平滑替换实现——agent 系统里也应当把数据布局与计算策略分开。

5. **不要照抄清单里的机制名。** 清单说「残差量化是其特例、框架统一贪心与束搜索」，源码里默认是束搜索（`max_beam_size = 5`），贪心要显式设成 1。文档描述与源码默认值可能有落差——让 agent 基于文档生成代码前，必须回源码核对默认配置。
