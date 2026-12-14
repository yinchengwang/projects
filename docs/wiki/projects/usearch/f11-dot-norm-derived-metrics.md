---
project: usearch
feature: dot-norm-derived-metrics
title: 内积、角距与欧氏：从点积与范数推导
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [convert_to_distances, inner_product_distance_, a_quads_kit, quads_compensated, invoke_dense_norms_, norms, kernel_supported, vector_norms, nk_kernel_dot_k, nk_kernel_angular_k, nk_kernel_euclidean_k]
  - path: include/usearch/dense/types.hpp
    symbols: [vector_norms, dot_result_type_]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [kernel_, kernel, stores_norms, norms, norm_for, norm_ref_for, memory_usage, padded_row_values, geometry_, search]
  - path: include/usearch/dense/vram_nvidia_metric.cuh
    symbols: [cuda_angular_through_dot, cuda_distance, query_sumsq]
  - path: include/usearch/utilities/types.hpp
    symbols: [status_code_t, config_mismatch_k]
---

# 内积、角距与欧氏：从点积与范数推导

## 先讲个场景

一个图索引里有上百万个向量，游走每一步都要拿查询向量和若干候选算距离。最朴素的实现是把每种距离写成独立的循环：角距要开方、归一化、再点积；欧氏要逐维做差、平方、求和。两种公式各扫一遍向量，算术量都是每个维度好几次操作。更糟的是向量往往存成 bf16、i8 甚至 1-bit——每次算距离都要把压缩值升回浮点、做一堆标量运算， SIMD 核的批量优势全被重复的标量收尾吃掉。

usearch 走的是另一条路：所有距离都从**同一趟点积**出发。点积核把查询对一批候选的内积一次算出来，角距用「1 − 点积 × 两范数平方根的倒数」收尾，欧氏用「查询平方和 + 候选平方和 − 2×点积」收尾，内积本身则用「1 − 点积」收尾。每个向量平方和（以及补偿用的和）在建索引时算一次存进范数列，此后每次距离都只读这一列，不再扫原向量。源码的设计目标写得很直白：这样每距离只需 **2×D** 次算术，而不是 **6×D**——代价是每向量多存一个范数值。这一页就把这三条推导路径、范数从哪来、以及那一列额外内存买到了什么讲清楚。

<figure class="wiki-viz" data-viz="usearch-dot-norm-derivation" data-kind="flow-chart" data-title="一条点积内核通向三种距离的收尾分叉"></figure>

## 一句话职责

`convert_to_distances` 把点积核的输出与查询/候选的预存范数收束成距离：内积走 `1 − dot`，角距走 `angular_from_dot`（点积除以两范数后夹紧），欧氏走 `euclidean_from_dot`（平方和相加减两倍点积）；范数由 `invoke_dense_norms_` 在建索引时算好存进 `vector_norms` 列，`stores_norms` 决定哪些 kernel 需要这一列，使一个 kit 服务全部度量而热路径算术从 6×D 降到 2×D。

## 机制是什么

### 它解决什么

**一条内核服务多种距离。** `a_quads_kit` 概念要求每个 kit 提供 `compute_norms`、`angular_from_dot`、`euclidean_from_dot`（或位度量的 `hamming_from_dot` / `jaccard_from_dot`）。`convert_to_distances` 只做一次 switch：角距调 `angular_from_dot`，欧氏调 `euclidean_from_dot`，默认走 `inner_product_distance_`。度量是运行时值、内核是编译期选定的 kit——所以换距离不用换内核，同一个 SIMD 点积结果能被三种收尾复用。

**把每维算术从六次压到两次。** 直接算角距要对每个维度做「乘、加、再开方归一化」，直接算欧氏要做「减、平方、加」；而先算点积、再查预存范数，每维只需点积的「乘、加」两次，收尾是常数次。源码注释把这个决定列为设计目标第 2 条：Euclidean 与 Angular 都能从内积推出，只要范数已知——「2-by-D arithmetic operations per distance instead of 6-by-D on the hot path, by precomputing and storing one extra norm value per vector」。

**让量化向量的升精度只发生一次。** 注释第 3 条进一步指出：查询对 M 个邻居算角距时，若每个候选单独升精度，会把 mini-float 升成 f32 做 2×M 次；把范数预存并用 1-to-4 的点积核一次升四个候选，就能摊薄寄存器压力。范数列在这里不只是省算术，还是批量升精度策略的一部分。

### 它不解决什么

它不替代最近邻搜索的排序：`convert_to_distances` 只把点积收尾成距离，排序仍由 frontier/results 完成。它不改变 kernel 的合法性判定——`kernel_supported` 在增长前检查 kernel 是否被当前 kit 支持，不支持直接拒绝。它不保证所有 kernel 都存范数：纯 dot 且在非补偿 kit 上 `stores_norms()` 为假，范数列保持为空，检查点也不写这一列。它也不处理位度量（Hamming/Jaccard）的范数推导——那走 `a_bits_kit` 的另一组 through 函数，不在本页范围。

### 上下游是谁

- **范数结构**：`dense/types.hpp` 的 `vector_norms<dot_result_type_>` 只有 `sum` 与 `sumsq` 两个值——`sum` 用于补偿收尾，`sumsq` 是 L2 平方范数，角距与欧氏都靠它。
- **范数计算**：`dense/ram_metric.hpp` 的 `invoke_dense_norms_` 用 NumKong 的 `nk_reduce_moments_*` 在插入时算一次；`norms(vec)` / `norm_for(location)` 是读出口。
- **收尾分派**：`convert_to_distances` 是唯一的度量收尾处，CPU 的 `angular_from_dot` / `euclidean_from_dot` 与 GPU 的 `cuda_distance` 分别实现同一公式。
- **存储决策**：`stores_norms()` 由 `kernel_ != nk_kernel_dot_k || quads_compensated<quads_kit_t>` 决定，控制 `create_next_chunk` 是否 cover 范数列、`memory_usage` 是否把它计入、`save/load` 是否带范数柱。
- **合法性**：`kernel_supported` 检查 kernel 与 kit 的兼容；`vet_growth_` 在第一次增长时调用它。

<figure class="wiki-viz" data-viz="usearch-dot-norm-norms-column" data-kind="state-diff" data-title="存不存范数时的每距离算术次数与内存对照"></figure>

## 数据结构长什么样

`vector_norms` 定义在 `dense/types.hpp`，是两个同宽值的结构：

| 字段 | 类型 | 含义 |
|---|---|---|
| `sum` | `dot_result_type_` | 向量各元素之和，供补偿式 finalize 扣除行和 |
| `sumsq` | `dot_result_type_` | 平方和（L2 平方范数），角距与欧氏收尾都读它 |

它按向量存一行，宽度与点积结果类型相同（float 标量为 f32、整数标量为 narrowing 后的 i32/u32）。`invoke_dense_norms_` 用 `nk_reduce_moments` 在插入时算出 `{sum, sumsq}` 并 narrowing 到这个宽度，源码注释称「对任意合理的 embedding 尺寸都安全」。范数列与向量列、邻居列同按分块增长、同按 `location_t` 定位，只是每个节点占一行而不是一整条定宽向量行——因此它的字节账是 `rows * sizeof(vector_norms)`，在 `memory_usage` 里与向量、邻居三项相加。

三条收尾公式（CPU 由 kit 的 through 函数实现，这里用数学式表达）：

- 内积：`distance = 1 − dot`（`inner_product_distance_` 对 f32/i32 的逐 lane 实现）。
- 角距：`distance = max(0, 1 − dot × rsqrtf(query.sumsq) × rsqrtf(target.sumsq))`，两侧平方和为零时退化为 `dot == 0 ? 0 : 1`。GPU 版 `cuda_angular_through_dot` 就是这个公式，`rsqrtf` 可提到循环外。
- 欧氏：`distance = query.sumsq + target.sumsq − 2 × dot`（游走按**平方欧氏**排序，省掉开方，排序结果一致）。GPU 版 `cuda_distance` 的 default 分支正是这一式。

```cpp
struct vector_norms {
    dot_result_type_ sum;
    dot_result_type_ sumsq;
};

// convert_to_distances 的分派骨架：
// case nk_kernel_angular_k:   kit::angular_from_dot(&dots, query_sumsq, &sumsqs, &distances);
// case nk_kernel_euclidean_k: kit::euclidean_from_dot(&dots, query_sumsq, &sumsqs, &distances);
// default:                    inner_product_distance_(&dots, query_sumsq, &sumsqs, &distances);
```

为什么不直接存单位化向量、让距离退化成普通点积？因为量化标量（i8、bf16、1-bit）的本意就是省内存，把每个向量再升精度存一份单位化浮点会抵消这份收益；而 `{sum,sumsq}` 与标量类型同宽，代价只是一列窄值。更重要的是，平方和是标量，与维度无关地浓缩了「向量有多长」这一信息——收尾只需两次 `rsqrtf` 或一次加法，就能把点积还原成角距或欧氏。这正是「用一列中间量换多次逐维运算」的典型取舍：存的不是冗余结果，而是无法从点积反推的缺失信息。

### 为什么是「平方欧氏」而不是真欧氏

收尾式给出的是平方距离。最近邻排序对距离单调，平方与开方不改变顺序，所以游走全程按平方欧氏比较，省掉每个候选一次开方。需要真实距离时由调用方自己开方——库把「排序用单调量、展示用精确量」分开，这是热路径上常见的取舍。

### 零范数与数值安全

角距公式在两侧平方和都为零时会出现 `0 × ∞`。源码专门处理：`cuda_angular_through_dot` 检查 `query_sumsq > 0 && target_sumsq > 0`，否则返回 `dot == 0 ? 0 : 1`——两个零向量角距视为零，零向量与非零向量视为一。CPU 的 `nk_angular_through_*_from_dot_*` 也带夹紧，保证结果不为负。欧氏式没有除零问题，平方和相加减两倍点积恒非负（数值误差由运行时类型承受）。

### 为什么角距要夹紧到零

`1 − dot·rsqrtf(q)·rsqrtf(t)` 在浮点误差下可能略小于零（两个完全相同的向量本应角距为零）。`fmaxf(..., 0.0f)` / CPU through 的夹紧把这种负噪声压回零，既避免负距离破坏堆序，也让「完全相同的向量角距恰好为零」成为可依赖的性质。这类数值防护藏在通过函数里，图代码拿到的一直是合法距离。

## 怎么实现的

### 第一步：插入时算一次范数

`norms(vec)` 在 `stores_norms()` 为真时调 `dense::norms<quads_kit_t>(vec)`，否则返回零值结构。底层 `invoke_dense_norms_` 调 NumKong 的 moments 归约，一次同时算出 sum 与 sumsq。这个过程发生在插入路径（新向量 `new_norms = norms(owned_vector)`）与加载路径（从列读入或从到达的行推导），不在每次查询时重算。

### 第二步：范数列按分块增长

`create_next_chunk` 在 cover 向量块之后，若 `stores_norms()` 为真则 `norms_.cover(covered_rows)`，再 cover 邻居与键列。范数因此和向量、邻居、键同块同寿，按同一个 `location_t` 定位。检查点保存时也只在索引确实存范数时才写 norms 柱，加载时若给出 norms 列但索引不存范数会返回 `config_mismatch_k`。

### 第三步：点积核产出 dots 与 sumsqs

每个 kit 的 `invoke_scores_` 把一批候选的点积累进向量寄存器，同时从候选的预存范数取出 sumsqs，查询的 sumsq 由 `query_norms.sumsq` 提供。`convert_to_distances(kernel, dots, query_sumsq, sumsqs)` 接收这三者，是度量唯一触达的收尾点——一个 kit 因此能服务它支持的所有 numeric 度量。

### 第四步：kernel 的运行时分派

`convert_to_distances` 对 numeric kit 做 switch：角距、欧氏各调对应 through，其余落到 `inner_product_distance_`。位度量 kit（`a_bits_kit`）走 Hamming/Jaccard 分支。因为 kernel 是运行时值，同一份编译代码能对一批候选里的每个 kernel 取值分派；但 `kernel_supported` 保证运行时值一定在 kit 支持集合内，所以 default 分支实际只会是内积或欧氏。

### 第五步：查询范数也预取

游走开始时 `query_norms = norms(query_vector)` 算一次查询的平方和，之后所有候选复用。scan 路径把每个查询的范数算进 `query_norms` 缓冲；refine 路径从 `norm_for(location)` 读已存的行范数。查询侧与候选侧走同一套 `{sum,sumsq}` 结构，收尾函数不用区分它们来自插入时还是查询时。

### 第六步：补偿式 dot 的特殊处理

`stores_norms()` 有一条附加条件：`kernel_ != nk_kernel_dot_k || quads_compensated<quads_kit_t>`。也就是说即便选了内积，若所用 kit 的 finalize 是补偿式的（会扣除行和 `sum`），范数列仍要存——因为补偿需要每行的 `sum`。`convert_to_distances` 上游的 finalize 在补偿 kit 上读 `candidates_norms[lane].sum`，这正是 `vector_norms` 同时保留 `sum` 与 `sumsq` 的原因：一个结构同时服务角距/欧氏的 `sumsq` 与补偿点积的 `sum`。

### 第七步：GPU 上同一公式不同写法

`cuda_distance` 在设备端实现同样的三分支：dot 返回 `1 − dot`，angular 调 `cuda_angular_through_dot`，default 返回 `q.sumsq + t.sumsq − 2 × dot`。CPU 通过 `convert_to_distances` 的 through 函数、GPU 通过 `cuda_distance`，共享同一数学定义——所以 CPU 图游走与 GPU 扫描排出的顺序一致。注释明确写「CPU norms 的 signed {sum,sumsq} 布局」在 i8 上保持一致，跨驻留搬运范数柱时布局不变。

### 第八步：为什么算术量减半

直接算欧氏要逐维做减、平方、加三件事，角距还要逐维乘、加再整体开方与除法；这些操作随维度 D 线性增长且每维多次。改从点积推导后，逐维只剩点积的乘与加（或 SIMD 的一条 FMA），收尾的 `1 − dot`、`1 − dot·rsqrtf·rsqrtf`、`q + t − 2·dot` 都是**每距离常数次**，与 D 无关。源码把这两条合计写成「2-by-D vs 6-by-D」，并把「每向量多存一个范数值」列为代价。

### 第九步：范数何时不存

纯 dot 且非补偿 kit 上，`stores_norms()` 为假：范数列不 cover、`memory_usage` 不加范数字节、检查点不写 norms 柱。此时 `convert_to_distances` 走默认内积分支，收尾不需要 `sumsq`；`inner_product_distance_` 的签名虽接收范数参数，但参数被注释为 unused。这个条件分支让不需要范数的场景一点额外内存都不付。

### 第十步：合法性在增长前判定

`kernel_supported<quads_kit_t>(kernel)` 在 `vet_growth_` 与 reshard/scan 的入口检查：numeric kit 支持 dot/angular/euclidean，bits kit 支持 dot/hamming/jaccard。不支持的 kernel 以 `unknown_kind_k` 返回，不会进入点积核。范数推导的前提是 kernel 合法——这条检查保证收尾分派不会落到未实现的分支。

### 第十一步：索引层把范数当一等列

`geometry_` 冻结行宽，`stores_norms()` 决定是否有范数列，`norm_ref_for(location)` 让插入者在发布前写入该行的范数，`norm_for(location)` 给游走读取。范数不是临时算在缓冲里的副产品，而是和向量、邻居并列的持久列——这正是「存一列换算术减半」在存储层的落点。

<figure class="wiki-viz" data-viz="usearch-dot-norm-iso-curves" data-kind="curve-plot" data-title="等距面上角距与平方欧氏的曲线差异"></figure>

## 一次操作里数据怎么变

以「插入一个 4 维向量 (1,2,3,4)、用角距度量、连通度无关」为例：

| 步 | 数据 | 发生了什么 |
|---|---|---|
| 0 | 向量 (1,2,3,4) | `insert` 入口校验维度通过，`claim` 认领行 |
| 1 | `norms(vec)` → `{sum=10, sumsq=30}` | `invoke_dense_norms_` 一次归约算出和与平方和 |
| 2 | `norm_ref_for(new_location) = new_norms` | 写入范数列对应行，与向量同块发布 |
| 3 | 查询 q=(0,0,0,1)，`query_norms={sum=1, sumsq=1}` | 查询侧也算一次，全程复用 |
| 4 | 点积核产出 `dot = 4` | SIMD 一次算查询对候选的内积 |
| 5 | `angular_from_dot(4, 1, 30)` | 收尾算 `max(0, 1 − 4·1·rsqrtf(30)) ≈ 0.269` |
| 6 | 写入 `staged_distances` | fold 按距离决定候选是否入 frontier |

整次查询里，候选向量只被点积核扫一遍，收尾是常数次算术；范数在第 1 步付过一次，之后每次查询都读缓存。若换成欧氏度量，第 5 步变为 `1 + 30 − 2×4 = 23`（平方欧氏），同样不重扫向量。

值得强调的是，第 1 步的成本被**一次插入、多次查询**摊薄：一个向量可能在上百万次查询里反复充当候选，它的 `sumsq` 只算一次。随着查询次数增长，预存范数的边际成本趋近于零，而每次省下的 4×D 算术持续累积——这是「预存换计算」在向量检索场景如此有效的根本原因。

范数列的写入也走发布协议：`norm_ref_for(new_location)` 只在节点尚未发布时由持有者写，发布后只读，读者通过水印看到节点时，范数已经与向量、邻居一起就位。因此收尾读到的 `sumsq` 与点积核读到的向量行来自同一版本，不会出现「范数是旧的、向量是新的」错配。

### 若换成纯 dot 且非补偿 kit

第 1 步不发生：`stores_norms()` 为假，`norm_ref_for` 不会被调用，范数列保持空。第 5 步走 `inner_product_distance_`，收尾算 `1 − 4 = −3`（库按 1−dot 排名，值可负）——这里 `sumsqs` 参数虽被传入却被标为 unused，因为纯点积收尾不需要范数。代价是省了范数列，收益是角距/欧氏在这里不可用：调用方若传 angular kernel 而 kit 不支持，会在增长前被 `kernel_supported` 以 `unknown_kind_k` 拒绝，不会等到收尾才发现。

### 若范数值读到零

角距查询遇到 `sumsq` 为零的候选，`cuda_angular_through_dot` 返回 `dot == 0 ? 0 : 1`；CPU 侧的 through 同样夹紧。零向量不会被误算成除零结果，也不会排到不该在的位置。

## 关键取舍

**一条点积内核 vs 每条距离一份内核。** 前者让量化、SIMD 升精度、tiles 打包只实现一次，所有 numeric 度量共享；代价是收尾必须能从点积数学上推导，不支持任意距离（要新距离就得给 kit 加 through 函数）。Hamming/Jaccard 就走了另一组 through，说明这条边界是真实的。

**存范数列 vs 每次重算。** 多存一列 `{sum,sumsq}` 换来每距离 2×D 而非 6×D，在百万级向量、每步多候选取的场景收益远大于一列内存；但对纯 dot 场景范数无用，`stores_norms()` 用条件把它完全省掉。

**平方欧氏 vs 真欧氏。** 排序用单调的平方量省掉开方，展示时由调用方开方；代价是 API 返回的是平方距离，调用方要知道自己拿到的是什么。

**运行时 kernel switch vs 编译期专用路径。** `convert_to_distances` 在一次 finalize 里 switch，换来「一个 kit 服务多度量」的通用性；代价是每次 finalize 有一次分支（可预测、被批量摊薄），而不是为每个 kernel 生成一份专用内核。

**CPU through 与 GPU cuda_distance 双实现。** 两端各写一遍同样公式，换来驻留层各自内联到目标 ISA；代价是公式要在两处保持一致，靠注释与测试约束。

## 边界与常见误解

**误解一：以为欧氏距离返回的是真欧氏。** 不是。游走按平方欧氏 `q + t − 2·dot` 排序，省掉开方；需要真实距离要调用方自己开方。

**误解二：以为所有 kernel 都存范数。** 不是。纯 dot 且非补偿 kit 上 `stores_norms()` 为假，范数列不分配、检查点不写这一柱。

**误解三：以为 dot 度量不需要 `sum`。** 补偿式 finalize 的 kit 需要每行的 `sum` 来扣除行和，所以 dot 也可能存范数——这正是 `vector_norms` 同时有 `sum` 和 `sumsq` 的原因。

**误解四：以为角距会在零向量上除零。** 不会。两侧平方和为短期走零值分支（`dot == 0 ? 0 : 1`），CPU through 也夹紧到非负。

**误解五：以为范数是查询时算的。** 不是。查询侧算一次复用、候选侧插入时算好存进列；收尾只读 `sumsq`，不重扫向量。

**误解六：以为 CPU 与 GPU 排序算法不同。** 不是。两端 `convert_to_distances` 与 `cuda_distance` 实现同一公式，同一 kernel 在两处排出相同顺序。

**误解七：以为范数列只服务于查询时的收尾。** 不止。`sum` 还服务于补偿式点积的行和扣除，所以即便度量选的是 dot，只要 kit 是补偿式的，范数列仍必须存——它同时是「补偿算术的中间量」与「角距/欧氏的中间量」。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/dense/ram_metric.hpp` | `convert_to_distances` / `inner_product_distance_` | 点积到三种距离的收尾分派 |
| `include/usearch/dense/ram_metric.hpp` | `a_quads_kit` / `quads_compensated` / `kernel_supported` | kit 的 through 约定、补偿与合法性 |
| `include/usearch/dense/ram_metric.hpp` | `invoke_dense_norms_` / `norms` | 插入时一次归约算范数 |
| `include/usearch/dense/types.hpp` | `vector_norms` / `dot_result_type_` | `{sum,sumsq}` 结构与宽度 |
| `include/usearch/dense/ram_index.hpp` | `kernel_` / `stores_norms` / `norm_for` / `norm_ref_for` | 度量选择、列存储决策与读写口 |
| `include/usearch/dense/ram_index.hpp` | `memory_usage` / `padded_row_values` / `geometry_` | 范数列的字节记账 |
| `include/usearch/dense/vram_nvidia_metric.cuh` | `cuda_angular_through_dot` / `cuda_distance` | GPU 端同公式实现 |
| `include/usearch/utilities/types.hpp` | `nk_kernel_dot_k` / `nk_kernel_angular_k` / `nk_kernel_euclidean_k` | 三种 numeric kernel 常量 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`dense/ram_metric.hpp` 的 `convert_to_distances` / `invoke_dense_norms_` 与文件头 Design Goals。
- [USearch README](https://github.com/unum-cloud/usearch/blob/main/README.md)：支持的度量列表与「retrieve widely, rerank against originals」的召回补偿说明。
- [Cosine similarity 与欧氏距离关系](https://en.wikipedia.org/wiki/Cosine_similarity)：归一化点积与平方欧氏的代数推导背景。
- [NumKong 张量库](https://github.com/unum-cloud/numkong)：`nk_reduce_moments` 与 `nk_*_through_*_from_dot_*` 的定义处。

## 与主核 / AI 的关系

主核的排序、评分与列存同样面对「一次扫描多种派生量」的问题。对照这一页，五条工程启示：

1. **共享昂贵内核、廉价收尾分派。** 一条点积内核加常数次收尾服务三种距离；把代价高的原语收敛成一条，差异留在末端的窄分派里。
2. **为多个派生量预存一份中间量。** 多存一列范数换每距离算术减半；当多个上层指标都从同一中间量推导时，预存它通常划算。
3. **排序用单调量。** 平方欧氏省掉开方、结果顺序不变；排序路径上优先保留单调变换，精确值留给展示层。
4. **按需持久化中间量。** `stores_norms()` 让不需要范数的场景零成本；可选列要由度量/算法决定，而不是一律存。
5. **CPU 与加速器共享数学定义。** 两端不同实现但同一公式，才能跨驻留得到一致排名——执行器移植时要盯住公式一致性，不只是代码形状。
