---
project: usearch
feature: i8-i32-compensation
title: i8 整数量化与 i32 累加补偿
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [i8_serial_quads_kit_t, i8_haswell_quads_kit_t, i8_icelake_quads_kit_t, accumulator_t, step_dimensions, quads_compensated, reduce_accumulators, import_row, invoke_scores_]
  - path: include/usearch/dense/types.hpp
    symbols: [vector_norms, packed_bytes]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [stores_norms, norms, norm_for]
  - path: src/dense_kits.hpp
    symbols: [elementwise_kit_of, rmscast_kit_of]
---

# i8 整数量化与 i32 累加补偿

## 先讲个场景

一个 embedding 服务要把上亿条浮点向量塞进有限内存。f32 每维四字节，128 维一行就是 512 字节；如果把每维乘一个缩放因子再取整到 8 位有符号整数，一行只剩 128 字节，内存直接降到四分之一。问题是点积不能在 8 位里累加——两个 8 位数相乘就得 16 位，128 项相加最多能到 22 位，用 8 位或 16 位累加器会溢出，结果彻底失真。USearch 的 i8 路径把存储精度与算术精度分开：行里存 i8，点积在更宽的整型状态里累加，最后再把结果还原成 f32 距离。更微妙的是，Ice Lake 的 VNNI `VPDPBUSD` 指令在累加时引入了有符号偏差，需要把每行预先算好的"元素和"在定型阶段减掉，才能得到正确的内积。这一页讲清楚 i8 行、i32 累加、补偿项与距离换算这四件事怎么串起来，以及为什么补偿项对内积也必不可少。理解了这条链路，就理解了 USearch 的整条有损量化路径：省内存靠存储宽度，正确性靠累加宽度与偏差补偿，召回靠上层重排——三者各司其职。

## 一句话职责

i8 路径用 8 位有符号整数存储行，用 `nk_dot_i8x*_state_*` 这类 32 位整型状态累加点积；`vector_norms` 为每行预存 sum 与 sumsq，`quads_compensated` 检测到 finalize 需要偏差修正时把 sum 传进去减掉，最后按度量把整型点积定型成 f32 距离。

## 机制是什么

### 存储宽度与算术宽度分离

i8 路径的第一条纪律是"存得窄、算得宽"。`i8_serial_quads_kit_t` 的 `scalar_t = nk::i8_t`，但它的累加器是 `nk_dot_i8x16_state_serial_t`——名字里的 i8x16 指一次处理 16 个 8 位输入，状态本身用更宽的单位存中间结果。Haswell 档换成 `nk_dot_i8x16_state_haswell_t`，Ice Lake 档进一步用 `nk_dot_i8x64_state_icelake_t`，一轮覆盖 64 个维度，配合 512 位向量。换句话说，标量类型只决定行里怎么存、加载函数怎么读，累加精度由 kit 的累加器类型独立决定。这种分离让"内存省四倍"与"点积不溢出"同时成立——省的是存储，不省算术。

### 每行缩放由导入阶段完成

源码里没有"给每行存一个 scale 字段"的结构——`vector_norms` 只有 sum 与 sumsq 两列。缩放发生在取数阶段：`import_row` 把源行的 dtype 与目标标量比较，不同就调 `elementwise_kit_type_::cast` 做转换；角距场景还会先经 `rmscast_kit_type_::rmscast` 按单位 RMS 收窄。也就是说，浮点向量到 i8 的量化在写入索引前由转换核完成，写进去的是已经量化好的 i8 字节；索引内部所有行都是同一标量，不再逐行存缩放因子。距离换算的"缩放还原"由度量的定型函数按同一约定处理——因此简述说的"乘缩放因子存成整数、按缩放还原"在这个实现里拆成了"导入时转换"与"定型时换算"两步，而不是在行结构里挂一个 per-row scale。

### 补偿项来源于 VNNI 的偏差

Ice Lake 档的注释写得很直白：`i8_icelake_quads_kit_t` 是"Intel Ice Lake AVX-512 + VNNI VPDPBUSD compensation"。VNNI 的点积指令把 8 位输入当作无符号处理再施加符号修正，累加结果里会留下一个与被加数之和相关的偏差。`quads_compensated` 这个编译期 trait 根据 `reduce_accumulators` 的函数签名判断某个 kit 的 finalize 是否需要这个修正——若它能接受"候选行元素和"这个额外参数，就认为该 kit 是补偿型的。于是补偿不是运行时开关，而是从函数指针签名推出来的类型属性。

### sum 与 sumsq 一起预存

`vector_norms` 是一个只有两个成员的模板结构：`sum` 与 `sumsq`，类型都是点积结果类型。文件注释说它"在补偿型 finalize 中被减掉、并由 norms 列持久化"。`invoke_dense_norms_` 在插入时通过 `compute_norms`（i8 档绑定到 `nk_reduce_moments_i8_serial` / `nk_reduce_moments_i8_icelake`）一次算出这一行的两个矩，并把 NumKong 的原生 i64/u64 结果收窄到 i32/u32——注释明确说"对整型标量，把 nk_reduce_moments 的原生 i64/u64 输出收窄到 i32/u32"。一行存 8 字节的范数记录，换来点积补偿与角距/欧氏定型两个用途。

### 定型把整型点积变成距离

`convert_to_distances` 按度量分派：角距走 `kit_::angular_from_dot`，欧氏走 `kit_::euclidean_from_dot`，内积走 `inner_product_distance_`。i8 的 through 函数统一带 `through_i32` 字样，如 `nk_angular_through_i32_from_dot_serial_`，说明它们都按 i32 点积定型。内积路径 `inner_product_distance_` 对整型结果计算 `1 - dot`——它接受 query 的 sumsq 与候选的 sumsq 参数，但函数体把它们标成"unused"，说明内积本身不需要平方范数；真正需要平方范数的是角距与欧氏。

<figure class="wiki-viz" data-viz="usearch-i8-i32-row-layout" data-kind="struct-layout" data-title="i8 行数据、范数列与累加器的布局关系"></figure>

## 数据结构长什么样

### 三列并排

从索引视角看，一个节点关联三段数据：向量行是量化后的 i8 字节，按 `packed_bytes(nk_i8_k, dims)` 计算行宽——128 维就是 128 字节，且 packing 家族的行在 `rows_view_t` 里按 `stride` 字节间隔；范数列每个节点一条 `vector_norms<dot_result_t>`，即 sum 与 sumsq 各一个 i32，共 8 字节；邻接表存邻居 ID。范数列按节点 ID 索引，与向量行一一对应，通过 chunked 列存分块增长，随节点一起扩容、一起搬迁。

三段数据的生命周期也一致。插入时先量化行、再算范数、最后接线；reserve 与 reshard 时三段按同一批节点 ID 一起搬运；checkpoint 保存时向量行走 `vectors` 列、范数走 `norms` 列、邻接走 `neighbors` 列，三者写进同一个 SafeGraphs 分片，共享同一份节点编号。把范数当作"附属元数据"随便丢掉，会让补偿型 kit 的内积查询失真——它是与向量行平级的状态，不是可重建的缓存。

### 累加器比输入宽

累加器的宽度由 kit 决定。串行档一轮处理 16 维，Haswell 档也是 16 维但用 AVX2 指令，Ice Lake 档一轮 64 维、用 512 位寄存器。无论哪档，累加状态的位宽都足以容纳 16 或 64 个 i8×i8 乘积之和：16 个 127×127 约为 2.6×10^5，64 个约为 1×10^6，都在 i32 范围内。这正是"i32 累加"的算术依据——不是随便选个宽类型，而是按步长上界算出来的。

### 定型函数是一组零件

每个 i8 kit 都捆绑同一组函数：`init_accumulator` / `update_accumulator` / `reduce_accumulators` 三步做点积，`load_step` / `load_tail` 处理整步与尾巴，`angular_from_dot` / `euclidean_from_dot` 把点积定型成距离，`compute_norms` 算范数。不同档只换实现，不换形状——这正是 `a_quads_kit` 概念强制的统一接口。补偿型 kit 的 `reduce_accumulators` 多两个参数（query sum 与候选 sums），`quads_compensated` 据此识别它。串行档 `step_dimensions = 16`、`finalized_vec_t = nk_b128_vec_t`，Haswell 档同样 16 维但加载走 AVX2，Ice Lake 档把步长拉到 64、用 512 位加载，累加器换成 `nk_dot_i8x64_state_icelake_t`。不同的只是零件规格，编排它们的 `invoke_scores_` 是一个模板函数——一套代码服务全部档位。

### 量化损失在哪一步

i8 路径的精度损失只发生在导入阶段：浮点行经 cast 变成 i8 时丢弃小数与超出范围的值。之后点积在 i32 里累加，不会再有量化误差——8 位整数乘法在 32 位累加器里是精确的。补偿项修的是 VNNI 指令的算术偏差，不是量化误差。这个区分很关键：很多人把"补偿"理解成"补回量化丢掉的精度"，实际上它补的是指令实现引入的偏差，跟量化误差是两回事。

| 阶段 | 数据形态 | 宽度 | 误差来源 |
|---|---|---|---|
| 导入 | f32/f64 → i8 | 每维 8 位 | 量化取整 |
| 累加 | i8×i8 → i32 状态 | 每轮 16/64 维 | 无（精确），VNNI 偏差需补偿 |
| 定型 | i32 + norms → f32 距离 | 每候选 4 个 lane | f32 舍入 |

## 怎么实现的

### 第一步：构造期选标量并确认 i8 可用

索引构造时，标量身份经 `dtype_named` 与 `nk_dtype_of` 确定，`quads_ladder<nk::i8_t, caps_>` 按 CPU class 的能力掩码选出 i8 的 kit。清单顺序是 Ice Lake → Sierra → Alder → Haswell → NEON → V128 → PowerVSX，floor 是 `i8_serial_quads_kit_t`。选核只看掩码，不探测机器——这一点上一页已经讲透，i8 路径直接复用。

### 第二步：导入阶段把浮点行量化成 i8

`import_row` 拿到 `rows_view_t` 源行与目标标量类型。若 `source.dtype == scalar_type_::dtype()`，说明行已经是 i8，直接 `std::memcpy` 搬字节；否则调 `elementwise_kit_type_::cast` 把源标量转成 i8。角距场景若本构建有 rmscast kit，先按单位 RMS 收窄再转换——因为角距只关心方向，窄浮点不该把指数范围浪费在模长上。转换完成后，写入索引的行就是紧凑的 i8 字节。

### 第三步：插入时预存范数

`norms(vec)` 调 `invoke_scores_` 之前先算范数：`dense::norms<quads_kit_t>(vec)` 按 kit 的 `compute_norms` 调 NumKong 的 `nk_reduce_moments_i8_*`，一次得到 sum 与 sumsq，收窄到 i32。结果写进 `norms_` 列。`stores_norms()` 的判断是 `kernel_ != nk_kernel_dot_k || quads_compensated<quads_kit_t>`——只要度量不是纯内积、或者 kit 是补偿型的，就必须存范数。i8 的 Ice Lake 档即使只算内积也满足第二个条件，所以范数列一定会分配。

### 第四步：查询时装载四个候选

`invoke_scores_` 是唯一的加载-累加-定型编排处。查询经 `import_rows` 变成 i8 向量，查询范数经 `norms()` 得到。循环以 `fan_out_` 为单位（1-to-1 或 1-to-4），把查询与候选行按 `kit_::step_dimensions` 切成整步加尾巴：整步用 `load_step` 加载向量，调 `update_accumulator` 累进状态；尾巴用 `load_tail` 加载剩余维度，同样累进。累加器数组按 lane 分开，四个候选各有一个状态。

### 第五步：定型前做偏差补偿

整步与尾巴都累加完后，进入 finalize 分叉。`quads_compensated<kit_>` 为真时，代码把四个候选的 `norms[lane].sum` 收进一个 `quad<dot_result_t>`，调用八参数版 `reduce_accumulators`——额外传入 query sum 与候选 sums 数组，让 finalize 在内部把 VNNI 偏差减掉；为假时调用六参数版，只传累加器与总维度。这个分叉由编译期 trait 决定，运行时不判分支。

<figure class="wiki-viz" data-viz="usearch-i8-i32-compensation-flow" data-kind="flow-chart" data-title="整点积累加后经补偿还原为距离的换算流程"></figure>

### 第六步：按度量定型成 f32

补偿后的点积还是一个 `finalized_vec_t` 向量。`convert_to_distances` 按运行时度量分派：角距与欧氏走各自的 through 函数，传入 query sumsq 与候选 sumsqs 数组，用点积与两个平方范数算出距离；内积走 `inner_product_distance_`，对整型结果算 `1 - dot`。最终 `distances_of_` 把整型 lane 转成 f32 距离数组。注意角距/欧氏的 through 函数需要 sumsq，内积不需要——但 i8 补偿型 kit 的 finalize 仍需要 sum，所以两类信息都要预存。

### 第七步：为什么补偿对内积也重要

`stores_norms()` 的条件把"补偿型 kit 的内积"也拉进必须存范数的集合。原因是 VNNI 偏差与度量无关——它发生在点积指令本身，角距与欧氏只是把点积进一步变形，偏差已经在点积里了。如果只在角距/欧氏时补偿，纯内积查询会返回一个带系统偏差的分数，排序结果与真实内积不一致。实现把补偿绑定在 finalize 上而非距离定型上，正是为了让所有度量共享同一份修正。

### 第八步：收窄为什么安全

`invoke_dense_norms_` 把 NumKong 的 i64/u64 原生矩收窄到 i32/u32。注释给出的理由是"对任何合理嵌入维度都安全"：即使 128 维每维最大 127，平方和也约 2×10^6，远低于 i32 上限。这个收窄让范数列只有 8 字节，与 i8 行形成配套——若范数仍用 i64，每节点多存 8 字节，量化省的 384 字节会被吃掉一小截，但更重要的是统一了下游定型函数的输入宽度。

### 第九步：checkpoint 也带范数列

范数列是索引状态的一部分，保存检查点时也会被写出。`shard_checkpoints.hpp` 里 `shard_norms_dtype` 按 `stores_norms()` 返回范数的 dtype 或 `unknown_k`，`norms_column_name_k` 与 `norms_column_shape_k` 把范数列登记进 SafeGraphs 头部。加载时按列名找回范数列，与向量行一起恢复。这意味着一个 i8 补偿型索引的持久化布局比纯 f32 内积索引多一列——但这一列是正确性的前提，不能省。

### 第十步：量化与重排的分工

i8 减少了四倍内存，但引入了取整误差。类注释给出的用法是"从量化索引里大范围取回，再对原始向量重排"——量化负责召回阶段的容量，重排负责把精度补回来。补偿项修的是算术偏差，不修量化误差；两者职责不同，缺一不可。这个分工解释了为什么 USearch 把 i8 做成索引标量而不是透明压缩：调用方必须知道存的是有损量化，才能在上层安排重排。

<figure class="wiki-viz" data-viz="usearch-i8-i32-recall-curve" data-kind="curve-plot" data-title="i8 与 f32 在同一数据集上的召回差距趋势"></figure>

## 一次操作里数据怎么变

设一个 128 维内积索引，原本存 f32，现在改成 i8 + Ice Lake 补偿档。一行 f32 是 512 字节，改成 i8 是 128 字节；同时每个节点多一条 `vector_norms`，8 字节。净省 512 - 128 - 8 = 376 字节每行，一百万行约省 358 MiB。

**插入一行。** 源行是 f32，`import_row` 判 `source.dtype != nk_i8_k`，调 cast 把每个 f32 乘缩放后取整到 i8，写进 `vectors_` 列。`norms()` 对量化后的 i8 行算 sum 与 sumsq：sum 是本行 128 个 i8 值之和，落入 i32；sumsq 是平方和，也落入 i32。两者写进 `norms_` 列对应节点的位置。

**查询一次。** 查询行同样经 `import_row` 量化成 i8，查询范数经 `norms()` 得到。图游走每到一个候选，把查询 i8 行与候选 i8 行按 `step_dimensions = 64` 切成两轮整步，每轮用 `load_step` 加载 512 位，`update_accumulator` 累进 `nk_dot_i8x64_state_icelake_t`；没有尾巴。两轮后 `quads_compensated` 为真，把查询 sum 与四个候选 sum 传给八参数版 `reduce_accumulators`，减掉 VNNI 偏差，得到四个 i32 点积。

**定型。** 请求的是内积，`inner_product_distance_` 对每个 lane 算 `1 - dot`，`distances_of_` 转成 f32。四个距离进入 best-first 优先队列，参与本轮展开决策。整个过程里 f32 只在最后一步出现——之前的存储、累加、补偿全在整型域完成。

| 步骤 | f32 路径 | i8 补偿路径 |
|---|---|---|
| 每行字节（128 维） | 512 | 128 + 8（范数） |
| 累加器 | f32 向量 | i32 整型状态 |
| 偏差补偿 | 无 | finalize 减 sum |
| 距离定型 | f32 点积 | 整型点积 → f32 |

现在换一个场景：请求是角距而不是内积。同样的点积与补偿照做，但定型走 `nk_angular_through_i32_from_dot_haswell_`，还要传入 query sumsq 与候选 sumsqs——这些值就在同一条 `vector_norms` 记录里。也就是说，一条范数记录同时供养"内积的偏差补偿"与"角距/欧氏的范数定型"两个用途，这就是为什么 `stores_norms()` 用一个 `||` 把两个条件合起来。

再看尾巴处理。128 维正好是 64 的两倍，Ice Lake 档两轮整步走完，不留尾巴；若维度是 130，两轮整步处理 128 维后还剩 2 维，`load_tail` 会按部分加载读进最后两个 i8 值，`update_accumulator` 用 `passed_dimensions` 与 `tail_dimensions` 把这部分也累进同一状态。尾巴路径的存在让 i8 索引不要求维度是步长的整数倍——但 packing 家族另有 `refuses_geometry` 的对齐检查，u1x8 要求维度是 8 的倍数，i8 本身每维一个字节，没有这个限制。两处约束来源不同：一处是加载函数的尾巴能力，一处是打包行的字节对齐，不要混为一谈。

最后看导出。保存检查点时，`shard_norms_dtype` 按 `stores_norms()` 把范数列的 dtype 登记成 i32，加载时按 `norms_column_name_k` 找回这一列。若一个 i8 补偿型索引的范数列在搬运中丢了，恢复后的内积查询会退回无补偿的 finalize，结果带系统偏差——所以范数列不是可选的缓存，而是索引语义的一部分，必须和向量行同生共死。

## 关键取舍

**内存换精度，再用重排补回来。** i8 把行宽压到 f32 的四分之一，代价是导入时的取整误差。这不是"无损压缩"——类注释明确建议从量化索引大范围取回、再对原始向量重排。补偿项修的是算术偏差，不修量化误差，两者不能互相替代。

**整型累加换更快吞吐。** i8 点积在整数单元上跑，Ice Lake 的 VNNI 一轮能吃 64 个维度，吞吐远高于 f32 路径。但整数累加需要更宽的累加器与额外的偏差补偿逻辑——最终代码是"用一点定型复杂度换存储带宽与计算吞吐"。

**预存范数换定型灵活。** 每行多 8 字节的 `vector_norms`，让内积补偿、角距、欧氏三种定型都能从同一条记录取值。若只存 sum 不存 sumsq，角距就得多扫一遍行；若什么都不存，补偿就做不了。8 字节是这三件事的共同成本。

**收窄到 i32 换统一宽度。** 把 NumKong 的 i64/u64 原生矩收窄到 i32，让范数列、累加器结果、定型函数输入全部同一宽度。代价是极端大维度（远超常规嵌入尺寸）可能溢出，但注释判定"合理嵌入维度"下安全——这是工程判断，不是数学保证。

## 边界与常见误解

**误解一：以为每行存了一个缩放因子。** 没有。源码里每行只有 i8 字节，范数列存 sum 与 sumsq，没有 per-row scale 字段。量化时的缩放发生在导入阶段的 cast/rmscast 里，写进索引的已经是量化后的值。

**误解二：以为补偿项是在补回量化丢失的精度。** 不是。补偿修的是 VNNI `VPDPBUSD` 指令引入的算术偏差，与量化取整误差无关。量化误差要靠上层重排补，补偿项做不到。

**误解三：以为内积查询不需要范数。** 对 i8 补偿型 kit 是需要的。`stores_norms()` 把 `quads_compensated<quads_kit_t>` 单独列为条件，即使度量是内积，补偿 finalize 也要读候选的 sum。

**误解四：以为 i8 累加器也是 8 位。** 不是。标量是 i8，累加器是 `nk_dot_i8x*_state_*`，位宽足以容纳 16 或 64 个乘积之和。用 8 位累加会在第一轮就溢出。

**误解五：以为角距与内积走同一条定型函数。** 不是。角距走 `angular_from_dot`，欧氏走 `euclidean_from_dot`，内积走 `inner_product_distance_`。前两者需要 sumsq，后者不需要；但 i8 补偿型 kit 的 finalize 仍需要 sum，所以范数列对三者都是必需的。

**误解六：以为所有 i8 档都需要补偿。** 不是。补偿由 `quads_compensated` 从 `reduce_accumulators` 的签名推出来，只有像 Ice Lake VNNI 这样 finalize 接受额外 sum 参数的 kit 才是补偿型。串行与 Haswell 档的 finalize 是六参数版，不进入补偿分支。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/usearch/dense/ram_metric.hpp` | `i8_serial_quads_kit_t` / `i8_icelake_quads_kit_t` | i8 各档的标量、累加器与函数零件 |
| `include/usearch/dense/ram_metric.hpp` | `quads_compensated` / `invoke_scores_` | 补偿判定与整步累加编排 |
| `include/usearch/dense/types.hpp` | `vector_norms` | sum 与 sumsq 的预存结构 |
| `include/usearch/dense/ram_index.hpp` | `stores_norms` / `norms` | 范数列的分配时机与计算入口 |
| `include/usearch/dense/ram_metric.hpp` | `import_row` | 浮点行到 i8 的导入转换 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：i8 kit、`vector_norms`、`invoke_scores_` 的实现出处。
- [NumKong 张量库](https://github.com/unum-cloud/numkong)：`nk_dot_i8x*_state_*` 与 `nk_reduce_moments_i8_*` 的定义处。
- [Intel VNNI 指令说明（Intel 官方文档）](https://www.intel.com/content/www/us/en/docs/intrinsics-guide/index.html)：`VPDPBUSD` 的累加语义与偏差来源。

## 与主核 / AI 的关系

**量化不是无损压缩。** i8 行丢了小数精度，必须配上层重排才能把召回补回来。任何做向量检索的系统，只要用了有损量化，就要在架构里给"粗取 + 精排"留出位置——这是 USearch 类注释反复强调的纪律。

**算术精度与存储精度要分开设计。** 存得窄、算得宽、定型再收窄到 f32，这条链路让内存与吞吐同时受益。把两者绑在一起（用 8 位累加）会溢出，用 f32 累加又浪费吞吐——分开设计才能两头兼顾。

**指令级偏差要在抽象层修掉。** VNNI 的偏差是硬件指令的实现细节，但 USearch 把它收敛在 kit 的 finalize 里，通过 `quads_compensated` 自动识别、自动补偿，上层度量代码完全不知道这件事。这种"把平台特定修正封装在抽象层、让调用方看到统一语义"的做法，与agent 工程里屏蔽底层差异的接口设计同构——好的抽象让使用者不必知道底层有个坑。
