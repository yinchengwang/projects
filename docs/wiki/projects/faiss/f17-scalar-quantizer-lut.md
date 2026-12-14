---
project: faiss
feature: scalar-quantizer-lut
title: ScalarQuantizer 标量量化与标量距离查找表
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/ScalarQuantizer.h
    symbols: [ScalarQuantizer, QuantizerType, RangeStat, RS_minmax, trained, SQDistanceComputer]
  - path: faiss/impl/ScalarQuantizer.cpp
    symbols: [set_derived_sizes, train, compute_codes, select_quantizer, get_distance_computer]
  - path: faiss/impl/scalar_quantizer/training.cpp
    symbols: [train_Uniform, train_NonUniform, RS_minmax, RS_optim]
  - path: faiss/impl/scalar_quantizer/training.h
    symbols: [train_Uniform, train_NonUniform]
  - path: faiss/impl/DistanceComputer.h
    symbols: [FlatCodesDistanceComputer, distance_to_code]
  - path: faiss/IndexScalarQuantizer.cpp
    symbols: [IndexScalarQuantizer, sa_encode, select_InvertedListScanner]
---

# ScalarQuantizer 标量量化与标量距离查找表

## 先讲个场景

你有一批 float32 向量，每个分量都是 32 位浮点数。你想把内存压下来，但不想像 PQ 那样把维度切成子段——你希望**每一维各自独立**压缩，解码时每一维还能对得上原维度。最直接的想法是：把每一维的浮点值量化成若干档，比如 8 位就是 256 档、4 位就是 16 档，存一个档位编号而不是原始浮点。

于是问题变成三连。第一，档位的边界从哪来？你可以对训练数据每维统计一个最小值和最大值，把 `[vmin, vmax]` 等距切成 256 档——但如果某一维有一个远离群体的异常值，整个区间被撑大，绝大多数正常值挤在少数几档里，量化误差反而变大。第二，解码时一个档位该还原成什么值？用档位中点，还是用训练出来的最优代表点？第三，搜索时怎么快速算「查询向量到一条已量化库向量的距离」？如果每次都把库向量解码回浮点再算 d 维距离，压缩省下的内存就被解码开销吃掉了。

faiss 的 `ScalarQuantizer` 对这三个问题给出了成体系的答案：范围统计有 `RS_minmax` / `RS_meanstd` / `RS_quantiles` / `RS_optim` 四种；代表值按档位中点还原（或用预置的 Lloyd-Max 最优码本）；搜索时把「查询每维到各档的距离」预计算成查找表，扫库向量时逐维查表累加。这一页讲清楚这条从值域切档到查表估距的完整链路。

## 一句话职责

`ScalarQuantizer` 把每一维独立量化成 `bits` 位档位（QT_8bit 每维一字节、QT_4bit 每半字节一档），训练时统计每维的取值范围 `vmin`/`vmax` 写进 `trained`，编码时把浮点值映射到最近档并以档位代表值近似；搜索时通过 `get_distance_computer` 得到 `SQDistanceComputer`，对查询逐维预计算到各档的距离表，扫库向量时逐维查表累加得到近似距离。

## 机制是什么

### 逐维独立量化：把「向量量化」降维成「d 个标量量化」

PQ 把向量切成 M 段、每段联合量化；标量量化（SQ）反过来，**每一维单独量化，维与维之间完全独立**。一条 d 维向量编码后变成 d 个档位编号（或更紧凑的位打包），解码时第 j 个编号只还原第 j 维。这个独立性带来两个直接后果：码长与维度线性相关（`code_size` 由 d 和 bits 决定），而且各维可以用各自的取值范围（非均匀模式）或共享一个范围（uniform 模式）。

### 范围 → 档位中点：误差来自哪里

训练阶段为每一维确定 `[vmin, vmax]`，编码阶段把落在这个区间的值等距切成 `2^bits` 档。编码一个值 x 时，先算出它落在哪一档，存档号；解码时用该档的代表值（区间中点，或 Lloyd-Max 码本里的代表点）还原。原值与代表值之差就是量化误差。误差的大小由两个因素决定：档数越少（bits 越小）档越宽，误差越大；范围越宽（区间被异常值撑大）每档覆盖的真实值越多，误差也越大。这就是「异常值拉大整体误差」的根源——一个远离群体的极值会让 `RS_minmax` 把区间撑到很远，正常值全部挤在少数档里。

### 四种范围统计

`RangeStat` 枚举给出四种确定范围的办法，默认 `RS_minmax`：

- `RS_minmax`：扫一遍训练数据取全局最小最大，再按 `rs_arg` 向两侧各扩 `(vmax-vmin)*rs_arg`。最省事，但对异常值最敏感。
- `RS_meanstd`：算均值与标准差，取 `[mean - std*rs_arg, mean + std*rs_arg]`。对异常值鲁棒一些。
- `RS_quantiles`：复制一份数据，用 `nth_element` 取分位数 `Q(rs_arg)` 与 `Q(1-rs_arg)`。直接截掉两端尾部。
- `RS_optim`：以 minmax 为初值，最多迭代 2000 轮，反复「按当前范围量化 → 用量化结果反推更优范围」，误差连续 16 轮不变就早停。最贵但最准。

### 均匀 vs 非均匀：范围共享还是逐维独立

`train` 按 qtype 分两条主路：`QT_4bit_uniform` / `QT_8bit_uniform` 走 `train_Uniform`，把整个训练集当一维（`n*d` 个数）统计一个共享范围，`trained` 只存 2 个数（vmin 与 vdiff）；`QT_4bit` / `QT_8bit` / `QT_6bit` 走 `train_NonUniform`，逐维统计，`trained` 存 `2*d` 个数（前 d 个 vmin、后 d 个 vdiff）。共享范围省内存、对分布相近的维度够用；逐维范围更精细、能适应各维量纲不同的数据。

### 搜索期：查询逐维预计算距离表，扫库逐维查表累加

`ScalarQuantizer` 不直接算 d 维浮点距离，而是由 `get_distance_computer` 返回一个 `SQDistanceComputer`。这类对象在拿到查询后，为每一维、每一档预计算「查询该维值到该档代表值的距离」，形成一张 `d × 2^bits` 的查找表。之后每扫一条库向量，`query_to_code` 逐维取出档位编号、查表、累加，得到近似距离。`query_to_codes_batch_4` 还能一次算四条码，把 d 维内层循环跨四个累加器展开，暴露指令级并行。这让扫描阶段的成本从「d 维浮点运算」降到「d 次查表加法」。

### 不需要训练的类型

`QT_fp16` / `QT_bf16` / `QT_8bit_direct` / `QT_8bit_direct_signed` 在 `train` 里直接跳过（注释「no training necessary」）——它们是把浮点位模式直接截断或重解释，没有学出来的范围。`QT_0bit` 更极端，`train` 直接 return、`code_size = 0`，是「只存中心、不存载荷」的中心距离模式。EDEN 与 TurboQuant 系列则调用 `populate_lloyd_max_trained` 用预置的最优码本填充，不扫训练数据。

> 自审更正：特性清单图 2 写的是「QT_4bit 到 QT_fp32」，但源码枚举里**没有 `QT_fp32`**，真实类型是 `QT_4bit` / `QT_8bit` / `QT_6bit` / `QT_fp16` / `QT_bf16` / `QT_8bit_direct` 等。本页一律使用源码中的真实类型名。

<figure class="wiki-viz" data-viz="faiss-sq-lut-array-segments" data-kind="array-segments" data-title="一维值域切档与档位中点的分段布局：误差从哪里来"></figure>

## 数据结构长什么样

### 核心字段

```cpp
struct ScalarQuantizer : Quantizer {
    enum QuantizerType { QT_8bit, QT_4bit, QT_8bit_uniform, QT_4bit_uniform,
                         QT_fp16, QT_8bit_direct, QT_6bit, QT_bf16,
                         QT_8bit_direct_signed, QT_0bit, ... };
    enum RangeStat { RS_minmax, RS_meanstd, RS_quantiles, RS_optim };
    QuantizerType qtype = QT_8bit;
    RangeStat rangestat = RS_minmax;
    float rangestat_arg = 0;
    size_t bits = 0;
    std::vector<float> trained;   // 训练出的范围参数
};
```

| 字段 | 作用 |
|---|---|
| `qtype` | 量化类型，决定 bits、码长与是否需要训练 |
| `rangestat` | 范围统计方法，四种之一 |
| `rangestat_arg` | 统计方法的参数（minmax 的扩张系数、分位点等） |
| `bits` | 每维位数，由 `set_derived_sizes` 按 qtype 设定 |
| `trained` | 训练产物：uniform 存 2 个数，非均匀存 2*d 个数，Lloyd-Max 存码本 |

### 码宽矩阵：qtype 决定的 bits 与 code_size

`set_derived_sizes` 是一张从 qtype 到（bits, code_size）的映射表：

| qtype | bits | code_size | 是否需要训练 |
|---|---|---|---|
| `QT_8bit` / `QT_8bit_uniform` | 8 | `d` | 是（统计范围） |
| `QT_4bit` / `QT_4bit_uniform` | 4 | `(d+1)/2` | 是（统计范围） |
| `QT_6bit` | 6 | `(d*6+7)/8` | 是（统计范围） |
| `QT_fp16` / `QT_bf16` | 16 | `d*2` | 否 |
| `QT_8bit_direct` / `QT_8bit_direct_signed` | 8 | `d` | 否 |
| `QT_0bit` | 0 | 0 | 否（只算中心距离） |
| `QT_*_eden` / `QT_*_tqmse` | 1–8 | 按位向上取整 | 用预置 Lloyd-Max 码本 |

`code_size` 的公式体现了位打包：8 位每维正好一字节，4 位两维挤一字节（`(d+1)/2`，奇数维向上取整），6 位用 `(d*6+7)/8`。fp16/bf16 是 16 位每维两字节，且不需要训练——它们保留浮点精度，只是把 32 位截成 16 位。

<figure class="wiki-viz" data-viz="faiss-sq-lut-qtype-matrix" data-kind="matrix-grid" data-title="标量量化类型矩阵：从 QT_4bit 到 QT_fp16 的档数、码宽与训练代价"></figure>

### `trained` 的内容随模式变化

uniform 模式下 `train_Uniform` 把 `trained` resize 成 2：`trained[0] = vmin`，`trained[1] = vmax - vmin`（注意末尾那句 `vmax -= vmin`，存的是范围差而非上界）。非均匀模式下 `train_NonUniform` resize 成 `2*d`：前 d 个是每维 vmin，后 d 个是每维 vdiff。Lloyd-Max 类型则由 `populate_lloyd_max_trained` 填入预置的码本表（`kLloydMaxCentroids1` 到 `kLloydMaxCentroids8`）。这个向量是量化器的全部「知识」——序列化和反序列化只要带上它就能复原量化行为。

### `SQDistanceComputer` 的接口

```cpp
struct SQDistanceComputer : FlatCodesDistanceComputer {
    virtual float query_to_code(const uint8_t* code) const = 0;
    virtual void query_to_codes_batch_4(const uint8_t* c0, ..., float& d0, ...) const;
    float distance_to_code(const uint8_t* code) final { return query_to_code(code); }
};
```

`distance_to_code` 是 final，直接转发到 `query_to_code`——所有具体距离计算机只需实现「一条码的近似距离」。`query_to_codes_batch_4` 默认循环四次 `query_to_code`，但 SIMD 特化会跨四条码展开内层维度循环，复用查询状态、暴露四个独立累加器。`select_quantizer` 用 `with_simd_level_fallback` 按可用 SIMD 等级选实现，等级不兼容时回退到更低一级（AVX-512 → AVX2 → scalar）。

### 量化过程在 encoded 与 decoded 两段的闭环

标量量化的完整闭环只有两步：`encode_vector` 把浮点向量变成档位编号流，`decode_vector` 把编号流还原成浮点向量。不像 PQ 需要「子中心表」来解释每个编号，SQ 的编号含义完全由 `trained` 里的范围决定——第 j 维第 c 档的代表值就是 `vmin[j] + (c + 0.5) * vdiff[j] / 2^bits`（uniform 模式所有维共享同一对 vmin/vdiff）。这个公式是查表距离与解码重构共用的唯一来源：搜索时查表用的「查询到档位的距离」和解码用的「档位代表值」来自同一个中点定义，因此近似距离与重构向量是自洽的。

### `SQuantizer` 的具体实现族

`select_quantizer` 返回的具体编码器按 qtype 分成几族：8 位非均匀（`QT_8bit`，每维独立范围）、4 位非均匀（`QT_4bit`，两个 4 位编号挤一字节）、uniform 版（共享范围）、direct 版（`QT_8bit_direct` 直接取 uint8 的低 8 位、signed 版取 int8）、fp16/bf16（位截断）。每族又按 SIMD 等级有多份实现，由工厂按 `d` 与机器能力分派。这个「一个接口、多份实现」的结构意味着：**同一份 qtype 在不同机器上跑的是不同代码**，但对外语义一致——`encode_vector` / `decode_vector` / `query_to_code` 三个方法定义了稳定契约。

## 怎么实现的

### 第一步：`set_derived_sizes` 推导 bits 与 code_size

构造函数/反序列化后调用它，按 qtype 的 switch 设定 `bits` 与 `code_size`。这一步决定了每条码占多少字节、每维几位，是后续所有编码与查表布局的基础。QT_0bit 特殊：`code_size = 0`，编码什么也不写。

### 第二步：`train` 按类型分派

`QT_0bit` 直接 return；uniform 与非均匀两类分别调 `train_Uniform` / `train_NonUniform`，传入 `rangestat`、`rangestat_arg`、维度与 `1 << bit_per_dim`（档数）；fp16/bf16/direct 类跳过训练；EDEN/TurboQuant 类用预置 Lloyd-Max 码本。这条分派表说明：SQ 的「训练」不是学一个复杂模型，而主要是**确定每维的取值范围**，或选一个预置码本。

### 第三步：`train_Uniform` / `train_NonUniform` 统计范围

两者都先按 `RangeStat` 分支确定 vmin/vmax：

- `RS_minmax`（默认）：初始化 vmin=+∞、vmax=-∞，扫一遍取极值，再按 `rs_arg` 向两侧扩张。uniform 版扫 `n*d` 个数得一个范围；非均匀版按维扫，得 d 对范围。
- `RS_meanstd`：累加 sum 与 sum2，算均值与方差，取 `[mean-std*arg, mean+std*arg]`，方差非正时 std 兜底为 1。
- `RS_quantiles`：复制数据，`nth_element` 两次取两端分位数，直接忽略尾部极值。
- `RS_optim`（仅 uniform）：从 minmax 初值出发迭代，每轮把每个值量化到最近档、累加误差，用最小二乘解反推更优的 (a, b)（a 是步长、b 是起点），误差连续 16 轮不变或跑满 2000 轮就停，最后 `vmin=b, vmax=b+a*(k-1)`。

收尾统一把范围归一化成 `vmin` 与 `vdiff = vmax - vmin` 两个数存进 `trained`。这个「先极值、后扩张、再归一化」的流程是理解异常值影响的关键：minmax 完全由两个极值决定，一个离群点就能改变整条范围。

### 第四步：编码把值映射到档

`compute_codes` 先检查 `code_size == 0`（QT_0bit 直接返回），再由 `select_quantizer` 选出具体的 `SQuantizer`，逐向量调 `encode_vector`。编码器把每个浮点值按 `(x - vmin) / vdiff` 归一到 `[0,1]`，乘上档数取整得到档号，按 bits 位打包进码。`nbits` 非 8 的倍数时用位打包跨字节拼接，这和 PQ 的 `PQEncoderGeneric` 是同一类技巧。解码时取档号、用档位中点（或 Lloyd-Max 代表值）还原浮点值——**这一中点还原就是误差的直接来源**。

### 第五步：搜索时构造查询距离查找表

`get_distance_computer` 返回的具体 `SQDistanceComputer` 内部持有查询向量。它在接到查询后，对每一维 j、每一档 c，预计算「查询第 j 维值到该档代表值的距离」，形成查找表。之后 `query_to_code(code)` 逐维取出码里的档号，查表取距离、累加得到整条码的近似距离。这一步把「d 维浮点距离」降成「d 次表查找 + d 次加法」。`query_to_codes_batch_4` 进一步把四条码的累加并列，让 SIMD 能同时处理四个独立累加器。`select_InvertedListScanner` 则把这套距离计算复用进 IVF 的倒排扫描路径——IVF-SQ 组合索引靠它逐桶估距。

### 第六步：查找表为什么比解码再算更快

如果搜索时先把每条码解码回 d 维浮点再算 L2，每条码要做 d 次还原 + d 次减法平方，而且 d 维浮点运算无法复用。查找表把「查询到各档的距离」预先算好（成本 `d × 2^bits`，一次查询一次性付），扫 N 条码时每条只需 d 次索引加 d 次加法。当 N 很大时预计算成本被摊薄，扫描成本与维度线性但常数极小。这是 SQ 索引全库扫描仍然可用的根本原因。

<figure class="wiki-viz" data-viz="faiss-sq-lut-step-machine" data-kind="step-machine" data-title="训练时统计最值并生成码本的推进过程：异常值如何拉大整体误差"></figure>

## 一次操作里数据怎么变

拿 `d = 4`、`QT_4bit`、`RS_minmax` 看一次完整流程，盯住 `trained` 与一条向量。

| 步 | 动作 | `trained` 内容 | 一条向量的表示 |
|---|---|---|---|
| 0 | 构造 | 空 | 4 个 float32 |
| 1 | `set_derived_sizes` | 空 | 不变（bits=4, code_size=2） |
| 2 | `train` 扫最值 | 4 个 vmin + 4 个 vdiff | 不变 |
| 3 | `compute_codes` | 不变 | 2 字节，8 个 4 位档号 |
| 4 | 搜索建查找表 | 不变 | 查询每维 16 档的距离表 |
| 5 | `query_to_code` | 不变 | 取 4 个档号、查表累加 4 次 |

第 2 步是分水岭：`trained` 从空变成 8 个数（4 维各一对 vmin/vdiff）。这 8 个数定义了 4 个独立的一维量化器。第 3 步把 4 个 float 压成 2 字节——16 倍压缩。第 4 步的表大小是 `4 × 16 = 64` 个距离，一次查询算好。整条链路里 `trained` 从第 2 步起就不再变化——编码、建表、查表全部只读这 8 个范围参数，所以量化器训练完成后可以安全地只读共享给多个查询线程。

### 一次训练中的两个数据集层次

SQ 训练面对两个层次的数据：uniform 模式把所有向量的所有维度打平成一维流（`n*d` 个数），只统计一个范围；非均匀模式保留二维结构（`n` 行 `d` 列），逐维统计范围。这个层次差异直接写进 `train` 的分派——uniform 分支把 `n*d` 传给 `train_Uniform`，非均匀分支把 `n`、`d` 分开传给 `train_NonUniform`。同一个 `rangestat` 在两种模式下扫的数据形状不同：uniform 扫一个长数组，非均匀扫 n 行里的每一列。理解这一点才能解释为什么 uniform 的 `trained` 是 2 个数、非均匀是 `2*d` 个。

### 一个异常值的具体影响

假设第 0 维正常值范围是 `[0, 1]`，训练集中混入一个异常值 100。`RS_minmax` 会把第 0 维范围定成约 `[0, 100]`，16 档每档宽 6.25；而所有正常值都落在 `[0, 1]`，只占第 0 档——等于这一维对正常数据几乎没有分辨率。换成 `RS_quantiles` 取 5% 与 95% 分位，范围仍近似 `[0, 1]`，正常值能铺满 16 档。这就是「范围统计方法决定量化精度」的直观例子，也是为什么有四种 `RangeStat` 可选。

### `rs_arg` 的双刃剑

`RS_minmax` 里 `vmin -= (vmax-vmin)*rs_arg`、`vmax += ...`（注意源码是先扩张、末尾再 `vmax -= vmin` 归一）。设置 `rs_arg > 0` 能把范围向两侧撑开一点，避免训练集中没见过的边界值在查询/入库时被截断到端点档；但撑得太宽又会降低正常值的分辨率。默认 `rangestat_arg = 0`，即严格用 minmax 边界。

## 关键取舍

### 取舍一：逐维独立换可解释性与线性码长

SQ 让每维独立量化，解码后每维对得上原维度，码长与维度线性。好处是简单、可解释、编码解码极快；代价是丢掉维间相关性，同等码长下重构质量通常不如 PQ（PQ 能在子空间里学联合结构）。SQ 适合「各维量纲不同、需要独立控制」的场景，PQ 适合「高维但可以假设子空间独立」的场景。

### 取舍二：四种范围统计换鲁棒性与成本

`RS_minmax` 最快但对异常值敏感，`RS_quantiles` / `RS_meanstd` 鲁棒但要多扫或排序，`RS_optim` 最准但要迭代最多 2000 轮。faiss 把选择交给用户，默认最便宜的 minmax。**用可调的统计方法换对不同数据分布的适应性**，代价是用户得知道自己的数据有没有离群点。

### 取舍三：查找表换扫描速度

预计算查询距离表付一次 `d × 2^bits` 的成本，换取扫库时每条码只做查表加法。当库很小（N 少）时预计算占比高、未必划算；库越大越划算。这与 ADC「表算一次、扫 N 条复用」是同一个权衡模式。

### 取舍四：不训练的 fp16/direct 换零成本

fp16/bf16/direct 类跳过训练，直接用——省掉了训练步骤，但它们是「截断精度」而非「学码本」，压缩比有限（fp16 只压一半）。需要更高压缩比就得用要训练的 4/8 位类型。用户按「愿意付多少训练成本」和「需要多少压缩比」来选。

## 边界与常见误解

**误解一：以为 SQ 会学一个复杂的码本。** 大多数 qtype 的「训练」只是统计每维的取值范围（vmin/vdiff），不是学聚类中心。只有 EDEN/TurboQuant 系列用预置的 Lloyd-Max 码本，那也是查表填入、不扫数据。

**误解二：以为 `QT_fp32` 是合法类型。** 不是。源码枚举里没有 `QT_fp32`，浮点类型是 `QT_fp16` / `QT_bf16`（16 位）以及 `QT_8bit_direct` 系列。特性清单图 2 的写法不准确，本页已更正。

**误解三：以为均匀模式和非均匀模式的 `trained` 一样长。** 不一样。uniform 存 2 个数（全数据一个共享范围），非均匀存 `2*d` 个数（每维一对范围）。

**误解四：以为异常值对默认模式没影响。** 恰恰相反，默认 `RS_minmax` 完全由两个极值决定范围，一个离群点就能撑大整段区间、把正常值挤进少数档。要抗离群得换 `RS_quantiles` / `RS_meanstd`。

**误解五：以为搜索时把码解码回浮点再算距离。** 不是。`SQDistanceComputer` 预计算查询到各档的距离表，`query_to_code` 逐维查表累加。解码只用于 `reconstruct`，不用于搜索距离。

**误解六：以为所有 qtype 都要训练。** 不是。`QT_0bit` 直接 return、`QT_fp16` / `QT_bf16` / `QT_8bit_direct` / `QT_8bit_direct_signed` 注释写明 no training necessary，EDEN 系列用预置码本。真正统计范围的是 4/6/8 位类型。

**误解七：以为搜索距离与解码重构用不同的档位值。** 用同一个。查表距离里的「查询到档位的距离」与解码时的「档位代表值」都来自 `vmin + (c+0.5)*vdiff/2^bits` 这个中点定义——近似距离与重构向量是自洽的，这也意味着改了码本必须同时影响两条路径。

**误解八：以为 SIMD 实现只有一份。** `select_quantizer` 按机器可用的 SIMD 等级（AVX-512 / AVX2 / scalar）选不同实现，等级不兼容时逐级回退。同一 qtype 在不同 CPU 上跑的是不同代码，但三个虚方法（encode/decode/query_to_code）的语义一致——性能会变，结果不会变。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/ScalarQuantizer.h` | `ScalarQuantizer` | qtype / rangestat / trained 字段与类型枚举 |
| `faiss/impl/ScalarQuantizer.h` | `SQDistanceComputer` | query_to_code 与四路批量接口 |
| `faiss/impl/ScalarQuantizer.cpp` | `set_derived_sizes` | qtype → bits / code_size 映射 |
| `faiss/impl/ScalarQuantizer.cpp` | `train` | 按类型分派：范围统计 / 跳过 / 预置码本 |
| `faiss/impl/ScalarQuantizer.cpp` | `select_quantizer` / `get_distance_computer` | 按 SIMD 等级选距离计算机 |
| `faiss/impl/scalar_quantizer/training.cpp` | `train_Uniform` / `train_NonUniform` | 四种 RangeStat 的范围统计实现 |
| `faiss/impl/DistanceComputer.h` | `FlatCodesDistanceComputer` | 距离计算机基类 |
| `faiss/IndexScalarQuantizer.cpp` | `select_InvertedListScanner` | 把 SQ 距离复用进 IVF 倒排扫描 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`ScalarQuantizer` 与 `scalar_quantizer/training.cpp` 的定义与实现出处。
- [faiss wiki: Lower memory footprint](https://github.com/facebookresearch/faiss/wiki/Lower-memory-footprint)：标量量化码宽选择与压缩比建议。
- [Scalar Quantization 综述（Gray & Neuhoff）](https://ieeexplore.ieee.org/document/29144)：标量量化与 Lloyd-Max 最优码本的理论基础。

## 与主核 / AI 的关系

主核把浮点向量原样存在定长 `vstore` 里以保留精度，SQ 则用有损换空间——两者在「定长记录换算术寻址」上同构，但精度策略相反。五条工程启示：

1. **范围统计方法是对异常值的显式立场。** `RS_minmax` 与 `RS_quantiles` 对同一个数据的结果可能天差地别。给 agent 做归一化/量化时，不能默认「取最大最小」，要显式声明对离群点的处理方式。

2. **预计算表是「一次付、多次省」的通用模式。** 查询距离表算一次、扫 N 条复用。agent 系统里凡是重复出现的算距离/相似度，都应先问「能不能预处理成表或索引」。

3. **非 8 倍数编码有隐藏成本。** 4 位/6 位要位打包、没有 8 位的快路径。选压缩参数时不能只看位数，还要看实现是否为该配置优化了路径——理论压缩比和实测速度可能脱节。

4. **不要把清单里的标识符当真值。** 特性清单写了 `QT_fp32`，源码里并不存在。让 agent 基于文档生成代码前，必须回源码核对每个类型名与符号——这是「文档会漂移、源码是唯一真值」的鲜活例子。

5. **能力边界要在类型系统里表达。** `QT_0bit` 的 `code_size = 0`、`train` 直接 return，这类「无效但合法」的配置容易误用。给系统暴露选项时，应把「哪些类型要训练、哪些不需要」做成可查询的元数据，而不是藏进 switch 的 default 分支。
