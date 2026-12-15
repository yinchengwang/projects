---
project: usearch
feature: u1x8-bit-packing
title: u1x8 位量化：128 维一步的打包距离
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [u1x8_serial_quads_kit_t, u1x8_haswell_quads_kit_t, u1x8_icelake_quads_kit_t, a_bits_kit, step_dimensions, hamming_from_dot, jaccard_from_dot, compute_norms]
  - path: include/usearch/dense/types.hpp
    symbols: [packed_bytes, vector_norms]
  - path: include/usearch/utilities/types.hpp
    symbols: [dtype_bits, u1x8_k]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [convert_to_distances, kernel_supported, invoke_dense_norms_]
---

# u1x8 位量化：128 维一步的打包距离

## 先讲个场景

一个十亿级的二值特征库，每个向量只有"某个词是否出现""某个像素是否超过阈值"这类是非判断。用 f32 存，128 维一行 512 字节，十亿行要 512 GB——单机根本放不下。如果把每一维压到一位，一个字节装八个维度，128 维只要 16 字节，同样十亿行降到约 15 GB，一台机器就能装下。更妙的是距离计算：二值向量的内积退化为"逐位与再数 1 的个数"，汉明距离退化为"逐位异或再数 1 的个数"，全是位运算加位计数，没有一次浮点乘法。USearch 的 u1x8 标量就是把这条路径做成一等公民：行按位打包，距离核按 128 维一组推进，`step_dimensions = 128` 与 128 位寄存器宽度对齐。这一页讲清楚位向量怎么打包、位距离怎么算、容量收益怎么算，以及为什么位量化必须与重排配套。这条路径把"标量身份决定可用度量族""步长对齐寄存器宽度""粗筛换精排"三条纪律集中在一起，是理解 USearch 有损量化阶梯的最后一环。

## 一句话职责

u1x8 把每维压成一位、每字节装八维，让 128 维行只占 16 字节；距离核用按位布尔运算加位计数替代浮点乘加，以 `step_dimensions = 128` 为一步推进，并把汉明与 Jaccard 作为位标量专属的度量族。

## 机制是什么

### 一位一维，一字节八维

`dtype_bits(u1x8_k)` 返回 1，明确告诉调用方这一档每维只占一位。`packed_bytes(dtype, count)` 的公式是把"每元素位数 × 元素数"向上取整到整字节：128 × 1 = 128 位，除以 8 得 16 字节。128 恰好是 8 的整数倍，没有尾部浪费。f32 同样维度要 512 字节，u1x8 正好是它的三十二分之一。这不是近似值——`packed_bytes` 是索引内部真实用来算行跨度的函数，容量规划可以直接拿它复算，不必实跑。

### 128 维对齐寄存器宽度

u1x8 各档的 `step_dimensions` 主要是 128：串行档、Haswell 档、NEON 档、V128 档、PowerVSX 档都用 128 位向量 `nk_b128_vec_t`，一轮正好吃 16 字节、128 个打包维度。Ice Lake 档用 512 位向量，`step_dimensions = 512`，一轮吃 64 字节。这个步长不是拍脑袋定的：位量化的算术极轻，若每轮只处理几十维，加载与循环控制开销会盖过计算本身；把步长顶到寄存器宽度，才能让每轮加载都换算成足够多的距离贡献。选取"128"还带来一个附带好处——16 字节的行宽天然对齐常见缓存线与向量寄存器边界。

### 距离只剩布尔运算与位计数

位标量的内积就是两个位串按位与之后的置位数。`u1x8_serial_quads_kit_t` 的 `update_accumulator = nk_dot_u1x128_update_serial_`，`reduce_accumulators = nk_dot_u1x128_finalize_serial`——点积状态里累计的是"共同置位的维度数"。汉明距离可由点积与两个范数推出：`|a XOR b| = |a| + |b| - 2 × |a AND b|`，`hamming_from_dot` 正是用点积与查询、候选的平方范数做这件事。Jaccard 是交集除并集：`|a AND b| / (|a| + |b| - |a AND b|)`，`jaccard_from_dot` 按同一约定定型。三者共享一次按位累加，只在定型处分叉——这是位量化速度来自"运算种类"而非并行度的关键。

### 位标量专属的度量族

`a_bits_kit` 概念只要求 `hamming_from_dot` 与 `jaccard_from_dot`，与常规 kit 要求的 `angular_from_dot` / `euclidean_from_dot` 并列互斥。`kernel_supported` 对位 kit 只放行 dot、hamming、jaccard 三种度量，角距与欧氏直接判为不支持。原因很直观：位向量只有 0 与 1，"方向夹角"与"欧氏距离"没有信息量——所有非零向量的方向都落在同一正交卦限里。给 u1x8 请求角距会在构造期被拒绝，而不是算出一个看似正常的值。

### 范数仍要算，但可以来自串行核

位距离的推导需要每行的置位数，`compute_norms` 绑定到 `nk_reduce_moments_u1_serial`、`nk_reduce_moments_u1_haswell` 或 `nk_reduce_moments_u1_skylake`。值得注意的是 V128 与 PowerVSX 档的注释明确写"NumKong 没有这一档的二值范数核，所以范数来自串行核"——`u1x8_v128_quads_kit_t::compute_norms = nk_reduce_moments_u1_serial`。范数计算是一次性的插入期成本，复用串行版本不影响查询热路径的位并行度。这种"点积走本档、范数回落到串行"的搭配，是位量化在低端 ISA 上仍能工作的原因。

<figure class="wiki-viz" data-viz="usearch-u1x8-bit-pack-layout" data-kind="struct-layout" data-title="位向量按字节打包与 128 维一组的布局"></figure>

## 数据结构长什么样

### 一行的字节布局

128 维 u1x8 行是 16 个连续字节。字节 0 承载维度 0–7，最低位对应维度 0、最高位对应维度 7；字节 1 承载维度 8–15，依此类推；字节 15 承载维度 120–127。`rows_view_t` 里每行 `stride` 字节，打包行的 `columns` 记的是逻辑维度数 128 而不是字节数 16——所有上层 API 看到的是"128 维"，只有内核知道实际读了 16 字节。这个"逻辑维度 / 物理字节"的分离贯穿整个打包家族。

### 范数列与点积状态

每个节点仍有一条 `vector_norms<dot_result_t>`，存 sum 与 sumsq。对位向量而言，sum 就是置位数，sumsq 因每位平方等于自身也等于置位数——两列在这种情况下数值相同但仍分开存，为的是让定型函数的签名在所有标量上统一。点积累加状态是 `nk_dot_u1x128_state_serial_t`（或 haswell / neon / v128 / 512 位的 icelake 版本），一步覆盖 128（或 512）维。四个候选各有独立状态，对应 `invoke_scores_` 的 1-to-4 扇出。

### 阶梯清单

`quads_ladder<nk::u1x8_t, caps_>` 把 `u1x8_serial_quads_kit_t` 放在 floor，候选按 icelake → haswell → neon → v128 → powervsx 排列。相比 i8 的九档清单，位标量只有五档——因为支持按位累加与位计数的 ISA 组合本就少。未编译的档同样留成只含 `capability_k` 与 `compiled_k = false` 的空壳，选核逻辑与上一页讲的完全一致。清单短并不降低可测试性：测试按 `cpu_ladder_t` 枚举，空壳保证任一档都能被点名而不编译失败。Ice Lake 档虽然步长最大（512），但只有当掩码含 icelake 位且本构建编了该档时才会被选中；否则 Haswell 档的 128 位步长成为实际上限——步长不是越大越好，而是"掩码允许的范围内最宽的那档"。

### 打包行与上层视图的边界

`rows_view_t` 同时记录逻辑维度数、物理行字节与 dtype 三件事。对 u1x8 行，`columns = 128` 而 `row_bytes = 16`，`stride` 默认等于行字节。上层 API 用逻辑维度检查几何、决定遍历次数，内核用物理字节决定加载宽度——两者通过 `packed_bytes` 这个唯一换算函数衔接。改标量时只动 dtype，逻辑维度不变，物理字节随之改变；这让"换量化精度"成为一次配置变更，而不是重写索引结构。打包家族的这一性质是 f20 页标量阶梯与本节位量化共用的基础。

### 与 f32 行的对照

f32 行 128 维 512 字节，每个维度一个独立的 32 位槽，读取时直接取浮点数；u1x8 行 16 字节，每个字节要拆成八位再参与布尔运算。同样一百万行，f32 约 488 MiB，u1x8 约 15.3 MiB——差 32 倍。代价是信息量：f32 能表达连续强度，u1x8 只剩是非。这个取舍决定了位量化适合二值特征（出生词、one-hot 桶、二值化 embedding），不适合需要保留幅度的场景。

| 项目 | f32 | u1x8 |
|---|---|---|
| `dtype_bits` | 32 | 1 |
| 128 维每行字节 | 512 | 16 |
| 一百万行占用 | ≈488 MiB | ≈15.3 MiB |
| 一轮步长 | 标量/f16 为 8 等 | 128（Ice Lake 512） |
| 可用度量 | dot / angular / euclidean | dot / hamming / jaccard |

## 怎么实现的

### 第一步：标量身份确定为 u1x8

构造时，字符串经 `dtype_named` 得到 `u1x8_k`，`nk_dtype_of` 映射到对应的 NumKong dtype。几何预校验要求维度能被每元素的维度数整除——`dimensions_per_value<scalar_t>()` 对 u1x8 是 8，125 维会被挡下，128 维通过。`packed_bytes` 随后算出每行 16 字节。这一步与 f20 页讲的标量阶梯共用同一套机制，位量化没有另起一套配置入口。

### 第二步：按能力掩码选出位核

`quads_ladder<nk::u1x8_t, caps_>` 收到调用方声明的能力掩码，`highest_kit` 从 icelake 档开始逐档问：本构建编译了吗、掩码含这一档的能力位吗。全不命中时落到 `u1x8_serial_quads_kit_t`。注意位标量的清单里没有 sierra、alder 等档——那些 ISA 的加速点不在按位累加上，写了也是空转。清单本身就是"哪些 ISA 真正支持位距离"的可读答案。

### 第三步：导入阶段把浮点行二值化

`import_row` 把源行转成目标标量。若源已经是 u1x8，直接按字节搬；否则调 `elementwise_kit_type_::cast` 做转换，把浮点值按约定阈值压成 0 或 1 并打包进字节。角距场景的 RMS 收窄路径在这里不适用——位标量不支持角距，`kernel_supported` 在更早的构造期就把它拒了。写进索引的行因此只有两种取值，且已经按八维一字节排好。

### 第四步：插入时预存置位数

`norms()` 通过 kit 的 `compute_norms` 调 NumKong 的 `nk_reduce_moments_u1_*`，一次算出这一行的置位数并写进 `vector_norms` 列。Ice Lake 档用 `nk_reduce_moments_u1_skylake`，V128 与 PowerVSX 档按注释回落串行核。这一步只在插入时发生，查询时直接读预存值。对位向量而言 sum 与 sumsq 数值相等，但结构保持一致，让下游定型函数不必为位标量写特例签名。

### 第五步：查询行同样二值化并算范数

查询向量经 `import_row` 变成打包位串，查询范数经 `norms()` 得到置位数。至此查询与候选都只剩位信息——任何幅度差异都已在导入阶段丢失。这就是简述强调的"运算种类而非并行度"：接下来的每一步都只在布尔域进行，连乘法都没有。

### 第六步：整步加载 128 维

`invoke_scores_` 按 `step_dimensions = 128` 把总维度切分。整步循环里，`load_step` 从查询与候选行各加载一个 128 位向量——串行、Haswell、NEON、V128 档都是 16 字节，Ice Lake 档用 `nk_load_b512_skylake_` 一次加载 64 字节、覆盖 512 维。`update_accumulator` 把按位运算的结果累进 `nk_dot_u1x128_state_*`（或 512 版）状态。一轮加载对应 128 维距离贡献，这是"一步算一百多维"的字面含义。

### 第七步：位内积的算术内核

对二值向量，内积 = 共同置位的维度数 = popcount(a AND b)。实现把它封装在 `nk_dot_u1x128_update_*` 与 `nk_dot_u1x128_finalize_*` 里：更新阶段按位与并累加位计数，定型阶段把各 lane 的状态归约成 `finalized_vec_t`。调用方看不到 AND 或 POPCNT 指令，只看到 kit 的三个函数零件——平台差异被封在 NumKong 内核里，这正是 kit 抽象的用途。

### 第八步：尾巴处理不满一步的维度

若总维度不是 128 的倍数，余下维度由 `load_tail` 部分加载。各档的 `load_tail` 大多是 `nk_partial_load_b1x128_serial_`，Ice Lake 档是 `nk_partial_load_b1x512_skylake_`。不过位打包本身要求维度是 8 的倍数，所以尾巴只可能是 8 的倍数个维度——不会落到"半个字节"。整步与尾巴共用同一个累加器状态，走完才做归约。

### 第九步：汉明与 Jaccard 从同一次点积推出

`convert_to_distances` 对位 kit 走 `if constexpr (a_bits_kit<kit_>)` 分支：请求 hamming 就调 `kit_::hamming_from_dot`，请求 jaccard 就调 `kit_::jaccard_from_dot`，两者都复用已算好的点积与预存范数。汉明按 `|a| + |b| - 2 × dot` 推出置位差异数，Jaccard 按 `dot / (|a| + |b| - dot)` 推出交并比。也就是说，一次按位累加支撑三种度量，额外的只是定型阶段的几次整数运算——这是位量化最划算的地方。

### 第十步：内积仍走统一路径

请求 dot 时，`convert_to_distances` 落到 `inner_product_distance_`，对整型点积算 `1 - dot`，再经 `distances_of_` 转成 f32。位标量的内积 lane 是整型，因此走的是整型分支。角距与欧氏在 `kernel_supported` 处就被判为不支持，不会走到这里——构造期拒绝比运行期 substitution 失败更可诊断。

<figure class="wiki-viz" data-viz="usearch-u1x8-bit-distance-flow" data-kind="flow-chart" data-title="按位与、按位异或与位计数三步的距离流程"></figure>

### 第十一步：为什么步长定在 128

回到最初的问题：位运算本身只要一条指令，真正拖慢吞吐的是加载与循环控制。`step_dimensions = 128` 让一轮 128 位加载对应 128 维距离贡献，把固定开销摊到最薄。Ice Lake 档把步长拉到 512，是因为 512 位寄存器能一次装入 64 字节。步长与 `step_vec_t` 的宽度一一对应，不是独立参数——代码中串行档 `step_vec_t = nk_b128_vec_t` 配 128，Ice Lake 档用 512 位向量配 512。修改步长必须同步改加载函数，二者是一体的。

### 第十二步：容量收益如何换成召回

16 字节一行的直接后果是同样内存能放 32 倍的条目。类注释给出的用法是"从量化索引里大范围取回，再对原始向量重排"：位索引负责在海量候选里快速粗筛，重排阶段用原始 f32 向量对粗筛结果精算。粗筛候选数越大，真正近邻被包含的概率越高，召回随之回升——代价是重排计算量。这个"容量换召回、召回换算力"的链条是位量化落地的必要条件，不是可选项。

### 第十三步：为什么不支持角距

位向量只有 0/1，平方范数等于置位数，任意两个非零位向量的夹角只由交集大小决定——角距退化为 Jaccard 的单调函数，没有独立信息。欧氏距离的平方也同样由置位数与交集决定，等价于汉明距离。所以 USearch 干脆只放行 dot/hamming/jaccard，避免调用方误以为角距在这里有额外区分力。这是"标量身份决定可用度量族"这条纪律在位标量上的又一次落点。

### 第十四步：与 i8 路径的分工

i8 保留 256 级强度，每维一字节，用 VNNI 做整型点积并补偿偏差；u1x8 只保留是非，每维一位，用布尔运算与位计数。前者适合"强度有用但精度可让"的浮点 embedding，后者适合天然二值的特征。两者共用同一套 `quads_ladder` / `highest_kit` 选核骨架、同一套 `invoke_scores_` 编排、同一套范数列结构——差别只在 kit 里装的是哪类算术内核。理解了 i8 页的骨架，位量化只需替换"点积引擎"这一个零件。

<figure class="wiki-viz" data-viz="usearch-u1x8-bit-space-scale" data-kind="space-scale" data-title="同样内存下 u1x8 与 f32 能存的条目数对比"></figure>

## 一次操作里数据怎么变

设一个 128 维二值特征索引，一亿行。f32 行长 512 字节，一亿行约 47.7 GiB；u1x8 行长 16 字节，一亿行约 1.49 GiB，外加每节点 8 字节范数列约 0.74 GiB，合计约 2.23 GiB——仍是 f32 的二十二分之一。换成十亿行，f32 约 477 GiB 单机放不下，u1x8 约 22.3 GiB 可以放进一台大内存机器。

**插入一行。** 源行可能是 f32 的 0/1 值，`import_row` 调转换核把它压成 16 字节位串，每字节装八维。`norms()` 数出置位数写进范数列。图接线照常进行——邻居表与向量行的关联不因标量改变而变化。

**查询一次。** 查询行同样压成 16 字节。`invoke_scores_` 按 128 维一轮加载查询与候选的位串，`update_accumulator` 做按位与并累计置位数。128 维正好一轮，没有尾巴。归约后得到四个 lane 的点积。

**定型。** 请求 hamming，`hamming_from_dot` 用查询置位数、候选置位数与点积算出四个汉明距离；`distances_of_<nk_u32_t>` 把它们转成 f32 进优先队列。整个过程没有浮点乘法，只有位运算、整数加减与一次转型。

| 步骤 | f32 | u1x8 |
|---|---|---|
| 每行字节（128 维） | 512 | 16 + 8（范数） |
| 一轮覆盖维度 | 依标量而定 | 128（Ice Lake 512） |
| 距离算术 | 浮点乘加 | 按位与 + 位计数 |
| 可用度量 | dot / angular / euclidean | dot / hamming / jaccard |

现在换一个场景：请求 jaccard。同一次按位累加照做，定型改走 `jaccard_from_dot`，用交集除并集得到相似度再转成距离。注意 Jaccard 是相似度而非距离，`convert_to_distances` 里的 through 函数负责把它变成可排序的距离值。再看维度改成 130：`dimensions_per_value<scalar_t>()` 对 u1x8 是 8，130 % 8 = 2，几何预校验会直接拒绝，根本走不到算字节这一步——所以"尾巴只可能是 8 的倍数个维度"在 u1x8 上实际不会发生， packed 家族要求维度先对齐到 8。`load_tail` 的存在服务的是那些每元素 1 维但步长不从 8 起的标量；对位标量而言，130 维的索引从一开始就不合法。这个边界再次说明"步长与打包对齐是两件事"：前者允许任意尾巴，后者在构造期就把不对齐的维度挡在门外。

再看一次完整的汉明查询。查询行压成 16 字节后置位数为 43，候选行置位数为 51，一轮按位累加得到的点积（共同置位数）是 37。汉明定型算 `43 + 51 - 2 × 37 = 20`，即有 20 个维度上两位取值不同；Jaccard 定型算 `37 / (43 + 51 - 37) = 37/57 ≈ 0.649`，转成距离后进队列。同一份点积 37 支撑了两种度量——这正是"距离只剩布尔运算与位计数"的含义：复杂逻辑集中在定型阶段的几次整数运算，扫描阶段只有 AND 与位计数。

最后看容量换算的另一面。若把 128 维 bfloat16 行（256 字节）与 u1x8（16 字节）比，倍数是 16 而不是 32；倍数取决于基线精度。用 `packed_bytes` 复算只需一行：f32 是 512、bf16 是 256、i8 是 128、u1x8 是 16。把这张表与机器内存一乘，就能得出"某规模索引能不能单机放下"的答案——量化选型本质上是容量规划，不是精度信仰。

## 关键取舍

**容量换信息量。** 每维从 32 位压到 1 位，内存降 32 倍，但幅度信息全部丢失。这不是"更省的同一种索引"，而是"针对不同数据形态的另一种索引"——只有天然二值的特征才适合。

**运算种类换吞吐。** 位距离没有乘法，只有布尔运算与位计数；速度优势来自运算本身变轻，而非更多地并行。Ice Lake 档的 512 位向量进一步放大这个优势，但低端 ISA 用 128 位也能跑——这是位量化普适性的来源。

**粗筛换精排。** 32 倍容量让海量候选能放进内存，代价是单点精度。必须用"大范围粗取 + 原始向量重排"把召回补回来；不配重排的位索引，召回差距在高维会非常明显。

**短清单换低维护面。** 位标量只有五档候选，支持矩阵一眼可读；代价是某些 ISA 上只能回落到串行档，拿不到该平台的全部加速。这是"只列出真正有意义的档"带来的简洁性。

## 边界与常见误解

**误解一：以为 u1x8 是"更省的 f32"。** 不是。它把每维压成一位，只保留是非，不能表达幅度。适合二值特征，不适合连续 embedding。

**误解二：以为位距离靠并行度取胜。** 不是。速度主要来自运算种类——按位与与位计数替代浮点乘加。并行度只决定一步吃多少维，128 与 512 的差别是量的差别。

**误解三：以为位标量支持角距与欧氏。** 不支持。`kernel_supported` 对位 kit 只放行 dot、hamming、jaccard，其余度量在构造期被拒。角距与欧氏对位向量也没有独立信息量。

**误解四：以为 128 维一行是 128 字节。** 是 16 字节。每字节装八维，`packed_bytes(u1, 128) = 16`。范数列另加 8 字节，合计 24 字节每节点。

**误解五：以为范数列对位标量可以省。** 不能。汉明与 Jaccard 的定型都要用置位数（sumsq），VNNI 式补偿虽不适用，但范数是距离推导的输入。

**误解六：以为低端 ISA 的范数也走本档核。** 不一定。V128 与 PowerVSX 档的注释明确说 NumKong 没有对应的二值范数核，`compute_norms` 回落到串行版本。

**误解七：以为不用重排也能保召回。** 错。位量化丢掉的幅度信息无法在索引内部补回，必须靠上层用原始向量对粗筛候选重排，这是类注释明确给出的用法。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/usearch/dense/ram_metric.hpp` | `u1x8_serial_quads_kit_t` / `u1x8_icelake_quads_kit_t` | 位距离核的零件束与步长 |
| `include/usearch/dense/ram_metric.hpp` | `a_bits_kit` / `hamming_from_dot` / `jaccard_from_dot` | 位标量专属度量族与定型 |
| `include/usearch/dense/types.hpp` | `packed_bytes` | 打包行的字节跨度计算 |
| `include/usearch/utilities/types.hpp` | `dtype_bits` | 每维位数（u1x8 为 1） |
| `include/usearch/dense/ram_metric.hpp` | `convert_to_distances` / `kernel_supported` | 度量分派与可用族约束 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：u1x8 kit、位度量 through 与打包行布局的实现出处。
- [NumKong 张量库](https://github.com/unum-cloud/numkong)：`nk_dot_u1x128_*` 与 `nk_reduce_moments_u1_*` 的定义处。
- [Jaccard 指数（Wikipedia）](https://en.wikipedia.org/wiki/Jaccard_index)：交并比相似度与位集合距离的关系。

## 与主核 / AI 的关系

**二值化是容量工程，不是精度工程。** 把每维压到一位，换来 32 倍容量与更轻的算术，但必须配重排。任何做大规模二值检索的系统都要把"粗筛候选数"当成一个可调旋钮——它直接决定召回与重排算力的分配。

**度量族要跟着标量走。** 位标量只有 dot/hamming/jaccard，构造期就拒绝角距与欧氏。把"标量身份决定可用操作"做成编译期约束，比运行时才发现不支持要可靠得多——这与主核对列类型与可用算子的约束同构。

**抽象层屏蔽指令差异。** 按位与、位计数、POPCNT 这些平台细节全封在 kit 的更新与定型函数里，上层只看到统一的距离入口。工具链越复杂，越需要这种"一个零件束打包一套平台实现"的接口设计——使用者不必知道底层有几档 ISA，也不必知道低档 ISA 的范数来自串行核。
