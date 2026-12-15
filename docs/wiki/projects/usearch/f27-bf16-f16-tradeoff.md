---
project: usearch
feature: bf16-f16-tradeoff
title: bf16 与 f16：指数与尾数的取舍
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/types.hpp
    symbols: [dtype_t, dtype_name, dtype_named, dtype_bits, bf16_k, f16_k]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [bf16_serial_quads_kit_t, f16_serial_quads_kit_t, f16_haswell_quads_kit_t, f16_skylake_quads_kit_t, bf16_powervsx_quads_kit_t, step_dimensions, compute_norms, quads_ladder]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [rmscast_ladder, no_rmscast_kit_t, f16_serial_rmscast_kit_t, import_row, import_rows]
  - path: c/usearch/types.h
    symbols: [usearch_scalar_t, usearch_scalar_bf16_k, usearch_scalar_f16_k]
---

# bf16 与 f16：指数与尾数的取舍

## 先讲个场景

一份从大模型导出的embedding有上亿条，每条 768 维。原始文件是 f32，一行 3072 字节，一亿行要 300 GB 以上——加载慢、内存吃紧、查询时带宽也吃不消。团队想把它们压成十六位：一行 1536 字节，容量直接减半。摆在选择面前的是两种十六位浮点：bf16 与 f16。它们同样是两字节一维度，但切法完全不同——bf16 把 f32 的指数原样保留、只砍尾数，所以一个几万量级的大数不会变成无穷；f16 把位让给尾数，小数区精度更高，但超过约 65504 就直接溢出。 embedding 的值通常集中在 ±1 附近，听起来 f16 的精度更诱人；可一旦某批向量带少量大值或者中间计算放大了量级，f16 就会悄悄把它们变成无穷，而角距、欧氏这类距离推导用到范数，一个无穷就能污染整条排序。USearch 把 bf16 定为默认存储标量，正是看中"范围比精度更容易出事"这条经验：丢几位尾数往往无感，丢整个量级却是灾难。这一页讲清楚两者怎么切位、截断发生在哪里、往返转换各丢什么，以及为什么默认选 bf16。它承接上一页 FP8 的位域取舍，把"指数换范围、尾数换精度"的同一条规律推到十六位。

## 一句话职责

bf16 与 f16 都是两字节浮点标量，前者保留 f32 的八位指数、牺牲尾数换范围，后者用更多尾数换精度但范围窄；USearch 默认存储标量取 bf16，因为范围溢出比精度损失更难补救。

## 机制是什么

### 同样是十六位，切法不同

`dtype_t` 里 `bf16_k` 与 `f16_k` 并列，`dtype_name` 分别给出 `"bf16"` 与 `"f16"`，`dtype_named` 做反向解析。`dtype_bits` 对两者都返回 16，`dtype_bytes` 都返回 2——`packed_bytes` 算出的 128 维行都是 256 字节，与 f32 的 512 字节相差一半。差别藏在十六位内部：bf16 保留 f32 的 8 位指数与符号位，只留 7 位尾数；f16 把指数缩到 5 位，腾出 10 位尾数。两者都不是打包格式，每维独占一个十六位槽，逻辑维度与物理槽数一一对应，不像 FP8 之后的整数档需要位级换算。理解这一层就理解了为什么选型只影响"怎么解释这两个字节"，不影响行跨度与容量规划。

### 指数与尾数的位移

八位指数能覆盖 f32 的全部量级，bf16 因此几乎不会因为数值太大而溢出——它能表示的量级与 f32 相同，只是每个量级里的刻度粗了。五位指数把量级上限压到约 2 的 15 次方，换算成十进制大约在 65504 附近，超过就变成无穷。十位尾数则让 f16 在同一量级内刻出更多不同值，相邻可表示值的相对间隔比 bf16 小得多。这是一次典型的固定预算分配：16 位减去 1 位符号，剩下 15 位由指数与尾数分，一方多一位，另一方就少一位。上一页 FP8 的四档切法是同一规律在八位上的极致表现，这一页把它推回十六位，只是预算宽松了许多。

### 每种标量有自己的一整套距离核

和 FP8 一样，USearch 没有把两种十六位浮点合并到一条通用路径，而是各自实例化整套 kit。`bf16_serial_quads_kit_t` 绑定 `nk::bf16_t`、累加状态 `nk_dot_bf16x8_state_serial_t`、`step_dimensions = 8`；`f16_serial_quads_kit_t` 绑定 `nk::f16_t`、`nk_dot_f16x8_state_serial_t`、同样是 8。两者都有 `angular_from_dot` 与 `euclidean_from_dot`，都能靠预存范数推角距与欧氏。标量身份在编译期就决定了走哪套内核，运行时不存在"先看是什么再决定怎么算"的分派。这延续了量化阶梯一贯的纪律：选标量即选距离核。

### 宽向量档对两种格式的处理不同

bf16 的高档能用原生 bf16 点积：genoa 档的 `bf16_genoa_quads_kit_t` 用 `nk_dot_bf16x32_state_genoa_t`，配合 VNNI BF16 累加。f16 的情况更曲折——源码注释明确写着 Haswell 档"there is no native f16 accumulator at this tier, so the loaders widen each step to f32 up front"，`f16_haswell_quads_kit_t` 因此用 `nk_load_f16x8_to_f32x8_haswell_` 先把 f16 升宽到 f32，再用通用的 through-f32 累加器算算术；Skylake 档同理，`f16_skylake_quads_kit_t` 用 `nk_load_f16x16_to_f32x16_skylake_`，`step_dimensions` 是 16。注释还点出 `step_vec_t` 比它装的八个 f16 宽一倍，因为 trampoline 按 `scalar_t` 寻址、源步长更窄，框架会正确处理。这说明"十六位"只是存储宽度，算术宽度由平台决定——f16 在老平台上要借 f32 累加器才能算，bf16 在新平台上能直接用专用累加器。

<figure class="wiki-viz" data-viz="usearch-bf16-f16-bitfield-matrix" data-kind="matrix-grid" data-title="bf16 与 f16 的位域切分对照矩阵"></figure>

## 数据结构长什么样

### 一行的十六位槽

bf16 与 f16 的 128 维行都是 256 字节，每个维度占一个十六位槽。`rows_view_t` 把逻辑维度记为 128、物理行字节记为 256，两者按每维两字节换算，没有打包家族那种"逻辑维度与物理字节分离"的复杂度。每节点另有一条范数列，存 sum 与 sumsq 两个标量，与向量行一起按块增长。范数列对两种标量语义相同——都是距离推导的输入，差别只在输入值已经被各自格式解释过。上层 API 看到的是"128 维向量"，内核看到的是"128 个十六位槽"，这个视图在两种标量上完全同构，切换标量不需要改任何遍历代码。

### 位域切分对照

| 标量 | 符号位 | 指数位 | 尾数位 | 行字节（128 维） | 侧重点 |
|---|---|---|---|---|---|
| bf16 | 1 | 8（同 f32） | 7 | 256 | 保范围，精度粗 |
| f16 | 1 | 5 | 10 | 256 | 保精度，范围窄 |

bf16 的八位指数与 f32 完全同宽，所以它继承 f32 的整个动态范围；f16 的五位指数是 f32 的三分之五不到，量级上限骤降。两者尾数分别是 7 位与 10 位，意味着 f16 在同一量级里能刻出约八倍于 bf16 的不同值。这张表是全部差异的源头：范围、精度、归一化策略、默认选择，都是从这一行位域分配推出来的。读表时记住上一页的规律——指数位决定"能跨多大量级"，尾数位决定"每个量级里刻多细"。

### 距离核零件束的差异

两种标量各有一组 kit 零件：`init_accumulator` 建状态、`load_step` / `load_tail` 取数、`update_accumulator` 累加、`reduce_accumulators` 归约，加 `angular_from_dot` 与 `euclidean_from_dot` 两个距离推导函数，`compute_norms` 算范数。串行档的 `step_dimensions` 都是 8，一轮吃 8 个维度、16 字节。bf16 的累加状态是 `nk_dot_bf16x8_state_serial_t`，f16 的是 `nk_dot_f16x8_state_serial_t`；两者到宽向量档才显出分歧——bf16 能走 genoa 的原生 bf16 累加，f16 要在 haswell / skylake 档升宽到 f32。四个候选各有独立累加状态，对应 1-to-4 扇出。上层只认零件名，平台差异被封在零件里。

### 阶梯清单与空壳档

bf16 的 `quads_ladder` 从 `bf16_serial_quads_kit_t` 起步，往上是 genoa、skylake、haswell、neonbfdot、neon、v128relaxed、v128、powervsx；f16 的从 `f16_serial_quads_kit_t` 起步，往上是 skylake、haswell、neonfhm、neon、v128relaxed、powervsx。没编译的档留成只含 `capability_k` 与 `compiled_k = false` 的空壳，让清单始终完整、可按档位点名测试。范数核有个细节：bf16 的 powervsx 档注释写着"NumKong has no bf16 moments kernel for this tier, so the norms come from the serial one"，`compute_norms` 落到 `nk_reduce_moments_bf16_serial`。这与上一页 FP8 Diamond 档范数回落到 skylake 是同一类设计——点积档与范数档可以解耦，范数是一次性插入成本。

### 归一化策略的分野

`rmscast_ladder` 把标量分成两类：有收窄核的走 serial / neon 等档，没有的落到 `no_rmscast_kit_t`。bf16 属于后者，因为它保留 f32 的指数范围，角距导入不需要把幅度归一——源码注释说得直白，no_rmscast 用于"a scalar without one"或"keeps f32's exponent range as bf16 does"。f16 属于前者，有 `f16_serial_rmscast_kit_t` 与 `f16_neon_rmscast_kit_t`，角距导入会按单位 RMS 收窄。这个分野是两种标量最容易被忽略的差异：不只是位宽与范围不同，连导入路径都不同。它直接呼应上一页 FP8 的第八步——窄浮点要做单位 RMS，保住 f32 范围的 bf16 不必做。对调用方而言，选 bf16 就省掉了这一步，代价是尾数精度较粗。

### 与相邻标量的位置

把两种十六位放进整条阶梯：f32 512 字节、bf16 与 f16 各 256 字节、四种 FP8 各 128 字节、i8/u8 各 128 字节、更窄的打包档更低。bf16 与 f16 是"保住浮点语义的最省档"——再往下走就得接受 FP8 的范围或精度损失。C 接口里 `usearch_scalar_t` 把 `usearch_scalar_bf16_k` 与 `usearch_scalar_f16_k` 列为两个并列枚举值；头文件注释说明构建默认编译的标量集合以 bf16 打头，印证了它作为默认存储标量的地位。选型时若值跨多个数量级、又不愿冒溢出风险，bf16 是稳妥的默认；若确定所有值都落在 f16 的安全区间且需要更细刻度，才换 f16。

<figure class="wiki-viz" data-viz="usearch-bf16-f16-clamp-curve" data-kind="curve-plot" data-title="两种格式在超大值与超小值处的截断曲线"></figure>

## 怎么实现的

### 第一步：构造期确定标量身份

调用方给出标量名，`dtype_named` 解析成 `bf16_k` 或 `f16_k`，`nk_dtype_of` 再映射到 NumKong 侧的 `nk_bf16_k` / `nk_f16_k`。这一步把用户字符串翻译成编译期类型，后面所有内核都随它走。`dtype_bits` 返回 16、`packed_bytes` 算出 128 维行 256 字节，几何校验接受任意维度（每维独占一槽，不像打包档要求整除）。至此两种标量的路径正式分开：选 bf16 走 bf16 的阶梯与归一化策略，选 f16 走 f16 的。C 接口把这两个标量做成 `usearch_scalar_bf16_k` 与 `usearch_scalar_f16_k` 两个枚举值，Python、Rust、JavaScript 绑定沿同一词表向上传达，保证跨语言选型语义一致。

### 第二步：按能力掩码选核

`quads_ladder<scalar, caps>` 收到掩码，`highest_kit` 从高档往低档逐档问：本构建编译了吗、掩码含该档能力位吗。bf16 的清单把 genoa 放在 skylake 之前，表示有 AMD VNNI BF16 的机器优先用它；f16 的清单以 skylake 打头，因为没有原生 f16 累加器的平台要升宽。全不命中时落到串行档这个 floor。未编译的档是空壳，测试可以显式传掩码点名验证某档而不依赖真机。这里选中的 kit 决定了后续每一步的实现——加载函数、累加状态、定型函数、范数核都从 kit 取，调用方不参与。

### 第三步：串行档逐槽解释十六位

`bf16_serial_quads_kit_t` 与 `f16_serial_quads_kit_t` 是最朴素的参考实现。它们用 `nk_load_b128_serial_` 一次加载 16 字节（8 个十六位槽），各自的 `update_accumulator` 按格式定义解释这些位再累加，`step_dimensions = 8`。串行档不需要任何半精度硬件指令——每个十六位值按位域解码成数值，算术在通用指令上完成。这是两种标量兼容性的底线：哪怕在没有 F16C、没有 BF16 指令的老机器上，也能算出正确点积。它也是调试参照——宽向量档的结果若有末位差异，串行档给出可对照的基准。

### 第四步：f16 在宽向量档升宽到 f32

`f16_haswell_quads_kit_t` 的注释点明关键：这一档没有原生 f16 累加器，于是加载阶段就用 `nk_load_f16x8_to_f32x8_haswell_` 把八个 f16 升成八个 f32，通用 through-f32 累加器随后做算术。`step_vec_t` 是 `nk_b256_vec_t`，比八个 f16 实际占的 16 字节宽一倍——注释解释 trampoline 按 `scalar_t` 寻址，所以源步长仍按 f16 的两字节算，不会被向量寄存器宽度带偏。Skylake 档同理，`f16_skylake_quads_kit_t` 用 `nk_load_f16x16_to_f32x16_skylake_`，一轮 16 维。这给出一个重要认识：f16 的"精度优势"只在存储与传输上，算术在多数平台仍借 f32 完成，不会因为用了 f16 就自动获得更快的半精度乘加。

### 第五步：bf16 在新平台用原生累加

bf16 的宽向量档走另一条路。`bf16_genoa_quads_kit_t` 的 `accumulator_t` 是 `nk_dot_bf16x32_state_genoa_t`，直接借 AVX-512 的 VNNI BF16 累加；`bf16_skylake_quads_kit_t` 用 `nk_dot_bf16x32_state_skylake_t`。这些档不需要升宽——bf16 的八位指数与 f32 同宽，硬件做 bf16 点积时可以直接累加到更宽的状态里。Haswell 档则回落到 `nk_dot_bf16x16_state_haswell_t`。两相对照，f16 因为在老平台缺原生累加器而要升宽，bf16 因为新平台有 VNNI BF16 而能直接算；标量选择会连带影响"算术在哪个宽度上进行"。

### 第六步：导入阶段决定要不要归一化

`import_row` 是标量真正生效的地方。源是 f32 或 f64 时，若标量相同就按字节搬；否则走 cast。角距场景有条特殊分支：仅当目标标量有收窄核（`rmscast_kit_type_` 不是 `no_rmscast_kit_t`）且源是 f32/f64 时，才先把 f64 降成 f32，再调 `rmscast` 按单位 RMS 缩放后窄化。f16 有 `f16_serial_rmscast_kit_t` 与 `f16_neon_rmscast_kit_t`，因此走这条分支；bf16 落到 `no_rmscast_kit_t`，分支被 `if constexpr` 整体裁掉，直接走普通 cast。这个差异源自位域：bf16 保住 f32 的指数范围，幅度信息不会因窄化而丢失到溢出，无需归一；f16 的五位指数范围窄，归一化能把有限刻度集中在方向上。选 bf16 因此少一次缩放运算，选 f16 则换来方向精度。

### 第七步：范数在插入期一次算好

`norms()` 调 kit 的 `compute_norms`，用 NumKong 的 `nk_reduce_moments_bf16_*` 或 `nk_reduce_moments_f16_*` 算出 sum 与 sumsq 写进范数列。bf16 的 powervsx 档没有本档范数核，`compute_norms` 回落到 `nk_reduce_moments_bf16_serial`——点积走本档、范数回落到串行档，这个搭配与上一页 FP8 的跨档回落同构。范数只在插入时算一次，查询时直接读。对两种标量而言范数列语义相同：角距用点积除两范数，欧氏用平方和减两倍点积。因为两种标量都保留合法范数，角距与欧氏都能算，不像位量化只放行三种度量。

### 第八步：查询行走同一导入路径

查询向量经 `import_row` 窄化成目标标量，f16 的角距查询同样先单位 RMS 收窄，bf16 直接 cast。这意味着查询精度等于存储精度——把查询留成 f32 并不能提升结果，因为算术必须与仓库里的十六位值在同一解释下进行。查询范数同样经 `compute_norms` 算出。至此查询与候选都是同一种十六位格式，后续只有纯算术。这一步延续了 FP8 页的纪律：查询端不享有额外精度，选型在入口一次性决定。

### 第九步：1-to-4 扇出与归约定型

`invoke_scores_` 按 `step_dimensions` 把维度切成整步与尾巴。整步里查询加载一次、四个候选各加载一次，四个累加状态并行推进；f16 的宽向量档在加载时升宽，升宽随查询只做一次并被四个候选摊薄。尾巴走 `load_tail` 部分加载，与整步共用状态。归约得到四个 lane 的点积后，`convert_to_distances` 按请求分派：内积直接推，角距走 `angular_from_dot`、欧氏走 `euclidean_from_dot`，这些函数都随 kit 选定。定型产出的 f32 距离进入优先队列。整条路径里"懂 bf16/f16"的只有加载解释与导入窄化两处，定型阶段看到的是普通数值。

### 第十步：截断如何发生

当源值超出目标标量的表示范围，cast 的结果不是原值。f16 的上限约在 2 的 15 次方附近，超过就变成无穷；bf16 与 f32 同范围，正常embedding值不会触顶。反过来在极小值端，两种格式都有次正规数区间，但 f16 因为尾数多，能保留更多小值细节，bf16 的 7 位尾数会把相近的小值合并到同一格。截断发生在导入这一刻，不可逆——之后所有算术都在已截断的值上进行。这正是"范围比精度更容易出事"的机制根源：精度损失通常是末尾几位的差异，排序影响有限；范围溢出把值变成无穷，范数随之爆炸，整条距离排序都被带偏。

### 第十一步：为什么默认是 bf16

默认标量要兼顾"不出错"与"够省"。bf16 保住 f32 范围，导入路径省掉单位 RMS，新平台还有原生 bf16 点积；代价是尾数只有 7 位。对embedding这类值集中但可能有离群点的数据，范围安全比尾数精细更重要——一个无穷值毁掉整条排序的风险，远大于几个末位精度差异。C 接口头文件把 bf16 列在默认编译标量集合的首位，正是这个判断的落点。f16 留给"确定所有值都在安全区间且要更细刻度"的场景，由调用方显式选择并自行承担溢出风险。默认不是"最精确"，而是"最不容易出错"。

### 第十二步：与 FP8 页的连续性

上一页 FP8 的四档切法把八位预算在指数与尾数间细切，这一页把同一规律推到十六位：bf16 相当于"指数拉满"的一端，f16 相当于"尾数更多"的一端。两页共用同一套机制——`dtype_t` 枚举、标量映射、按标量实例化的 `quads_ladder`、kit 零件束、导入窄化、单位 RMS 分支、范数列。差别只在预算宽度与具体档位。理解了"标量身份决定距离核"这条纪律，十六位只是把八位上看到的取舍放宽了一档：预算更宽，两端都不至于太极端，但"指数换范围、尾数换精度"的规律一字未改。

## 一次操作里数据怎么变

设一个 768 维的embedding索引，源向量是 f32。用 bf16 插入一行：源行 3072 字节，`import_row` 经 cast 窄化成 1536 字节 bf16；因为 bf16 落到 `no_rmscast_kit_t`，即使请求角距也不做单位 RMS，直接按位域截断尾数。`norms()` 算出 sum 与 sumsq 写进范数列。图接线照常，邻居表与行的关联不因标量改变。整行信息损失只在末尾几位尾数，量级不变。

换用 f16 插入同一行：源行同样 3072 字节，目标同样 1536 字节。若请求角距，`import_row` 先按单位 RMS 把整行缩放到合适量级，再经 `f16_serial_rmscast_kit_t` 窄化；请求内积或欧氏则走普通 cast。范数列同样写入。两种标量占用的字节完全相同，差别只在导入是否缩放、截断发生在哪个量级——这再次说明选型是精度工程，不是容量工程。

查询一次，请求角距：查询 f32 行先经同一 `import_row` 窄化成目标标量，bf16 直接 cast、f16 先收窄；查询范数算出。`invoke_scores_` 按 `step_dimensions = 8` 分轮，若选中的是 f16 haswell 档，加载时把 8 个 f16 升成 8 个 f32，四个候选并行累加；归约得四个点积，再用两行范数推角距，定型成 f32 距离进队列。查询只窄化一次、升宽被 1-to-4 摊薄，不会反复转。

| 步骤 | bf16 | f16 |
|---|---|---|
| 768 维每行字节 | 1536 | 1536 |
| 角距导入 | 直接 cast（no_rmscast） | 先单位 RMS 收窄 |
| 大值 70000 | 仍在范围内 | 溢出为无穷 |
| 宽向量档算术 | 原生 bf16 累加（genoa） | 升宽到 f32（haswell/skylake） |

再看一个边界场景：某条embedding里有个别分量达到 70000，其余在 ±1 附近。用 f16 插入时，70000 超过约 65504 的上限，cast 得到无穷；范数列的 sumsq 也随之变成无穷，之后任何与这行相关的角距、欧氏距离都失真。用 bf16 插入同一行，70000 在 f32 量级范围内，只是尾数被截短到 7 位，距离排序基本不受影响。同样的源数据、同样的行字节数，两种格式给出完全不同的鲁棒性——这就是"范围比精度更容易出事"的具体含义。

最后看往返转换。把 f32 行窄化成 bf16 再转回 f32，值只在尾数末位附近偏移，量级保持；把同一个 f32 行窄化成 f16 再转回，落在安全区的值尾数偏移更小，但超出上限的值已经变成无穷，转回仍是无穷，无法恢复。往返差异说明两件事：精度损失是局部的、可控的；范围溢出是全局的、不可逆的。默认选 bf16，就是把"不可逆"的风险挡在门外，把"可控"的损失留在可接受范围。

<figure class="wiki-viz" data-viz="usearch-bf16-f16-roundtrip-diff" data-kind="state-diff" data-title="同一向量两种格式往返转换后的差异"></figure>

## 关键取舍

**范围优先于精度。** bf16 用 7 位尾数换 f32 级范围，f16 用 5 位指数换 10 位尾数。embedding的离群点让范围安全比末位精度更重要，所以默认取 bf16。

**容量相同，语义不同。** 两者都是两字节一维度，128 维行都是 256 字节；差别只在位域解释与由此派生的归一化策略。选型不改变内存规划，只改变精度分布与鲁棒性。

**存储宽度不等于算术宽度。** f16 在 haswell / skylake 档要升宽到 f32 累加，bf16 在 genoa 档能用原生 bf16 累加。选 f16 不自动换来更快的半精度算术，只是更省存储。

**归一化跟着范围走。** bf16 保住 f32 范围，导入省掉单位 RMS；f16 范围窄，角距要先收窄。少一步缩放是 bf16 的隐性收益，不只是位域上的差别。

**范数可跨档回落。** 点积走本档、范数在无本档核时回落串行档（bf16 powervsx 即如此）。范数是一次性插入成本，回落不影响查询热路径，是正确的工程折中。

## 边界与常见误解

**误解一：以为 f16 比 bf16 先进所以更准。** 不是。f16 尾数多、小值精度高，但范围窄；超过约 65504 就溢出。精度高低要看数据分布，不存在全面更优的那一档。

**误解二：以为 bf16 是 f32 截断高 16 位。** 不完全是。bf16 保留 f32 的 8 位指数、只截尾数到 7 位，语义是独立格式，不是简单的位截断操作，转换经 `cast` 核完成。

**误解三：以为两种标量占的空间不同。** 相同。`dtype_bits` 都是 16、`dtype_bytes` 都是 2，128 维行都是 256 字节。差别在位域，不在行跨度。

**误解四：以为角距导入两者都要单位 RMS。** 不是。bf16 落到 `no_rmscast_kit_t` 直接 cast，f16 才有 `rmscast_ladder` 的收窄档。这是保住 f32 范围带来的隐性收益。

**误解五：以为用了 f16 就走半精度算术。** 不一定。haswell 档没有原生 f16 累加器，加载时升宽到 f32、用通用 through-f32 累加器算。存储省了，算术宽度由平台定。

**误解六：以为查询可以留 f32 提精度。** 不行。查询经同一 `import_row` 窄化到目标标量，算术在同一解释下进行；保留 f32 不会提升结果，反而要先解决对齐问题。

**误解七：以为范数核必须跟点积档一致。** 不必。bf16 powervsx 档的 `compute_norms` 回落到串行核，因为本档没有 bf16 范数核。两件事按各自需要选档。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/usearch/utilities/types.hpp` | `dtype_t` / `dtype_name` / `dtype_named` / `dtype_bits` | 两种十六位标量的枚举、字符串互转与位宽 |
| `include/usearch/dense/ram_metric.hpp` | `bf16_serial_quads_kit_t` / `f16_serial_quads_kit_t` | 两种标量的串行参考距离核 |
| `include/usearch/dense/ram_metric.hpp` | `f16_haswell_quads_kit_t` / `f16_skylake_quads_kit_t` | f16 升宽到 f32 的宽向量档 |
| `include/usearch/dense/ram_metric.hpp` | `bf16_genoa_quads_kit_t` / `bf16_powervsx_quads_kit_t` | bf16 原生累加档与范数回落档 |
| `include/usearch/dense/ram_metric.hpp` | `quads_ladder` / `compute_norms` / `step_dimensions` | 选核清单、范数核与步长 |
| `include/usearch/dense/ram_metric.hpp` | `rmscast_ladder` / `no_rmscast_kit_t` / `import_row` | 导入归一化策略与窄化路径 |
| `c/usearch/types.h` | `usearch_scalar_t` / `usearch_scalar_bf16_k` / `usearch_scalar_f16_k` | C 接口标量枚举与默认标量声明 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：两种十六位 kit、阶梯清单与导入路径的实现出处。
- [NumKong 张量库](https://github.com/unum-cloud/numkong)：`nk_dot_bf16x32_state_genoa_t`、`nk_load_f16x8_to_f32x8_haswell_` 与 `nk_each_rmscast_f16_serial` 的定义处。
- [BFloat16 格式说明（Wikipedia）](https://en.wikipedia.org/wiki/Bfloat16_floating-point_format)：与 f32 同指数的位域设计与范围优势背景。

## 与主核 / AI 的关系

**默认值是风险判断，不是精度竞赛。** bf16 被选为默认存储标量，是因为它把不可逆的溢出风险挡在门外、把可控的尾数损失留在可接受范围。做任何大规模embedding系统，默认选型都应先问"哪种错误不可恢复"，再问"哪种精度更高"。

**存储格式与算术格式要分开看。** f16 省下的是传输与驻留成本，算术仍可能借 f32 完成。评估量化收益时要分清"内存减半"与"计算加速"是两件事——这与主核对存储列类型与执行算子的区分同构。

**抽象层让选型成为配置。** 两种标量共用同一套枚举、映射、阶梯、kit 零件与导入路径，切换只改一个标量参数。工具链越复杂，越需要这种"一个标量身份打包一整套实现"的接口，使用者不必知道底层有没有 F16C 或 VNNI BF16。
