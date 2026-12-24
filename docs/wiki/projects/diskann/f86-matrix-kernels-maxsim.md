---
project: diskann
feature: matrix-kernels-maxsim
title: "矩阵核与 MaxSim 分块：GEMM-lite 只输出每行最大点积，已有核不另存 m×n 中间表"
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/matrix_kernels/mod.rs
    symbols: [Cache, detect, from_cache_sizes, FALLBACK]
  - path: diskann-quantization/src/matrix_kernels/cache.rs
    symbols: [HardwareCache, CacheLevel, detect_uncached, update_min]
  - path: diskann-quantization/src/matrix_kernels/driver.rs
    symbols: [Drive, PanelKernel, MicroKernel]
  - path: diskann-quantization/src/matrix_kernels/maxsim/mod.rs
    symbols: [packed_f32_x_unpacked_f32, packed_f32_x_unpacked_f16, packed_i8_x_unpacked_i8, packed_minmax_x_unpacked_minmax]
  - path: diskann-quantization/src/matrix_kernels/maxsim/packed_f32_x_unpacked_f32.rs
    symbols: [Params, new, Driver, drive, PanelKernel, panel_kernel, MicroKernel, micro_kernel, ExtraWide, mul_add_splat, max_into, test_micro_kernel, test_panel_kernel]
  - path: diskann-quantization/src/matrix_kernels/maxsim/test.rs
    symbols: [generate_f32, generate_i8, TestDims, packed_x_unpacked_test_dims]
---
## 先讲个场景

多向量检索要把一条查询的每个子向量与一条文档的子向量比较。这里把子向量写成矩阵的行和列。应为每个查询子向量保留最好的匹配，而不是同时留下所有配比的得分。这个实现按分块矩阵式计算，但只给每行最大值，不把各行相加，也不创建完整的每对子向量分数表。它对应内积版 MaxSim，其他元素组合由各自实现决定。内核之外还可再接多向量距离约定。

一条查询可能有数条向量，一个候选文档也可能有数条；文档是否入选取决于把它们配比后的总分。若先对每一对查询分量和文档分量各自算点积，再对每个查询分量取它所匹配文档分量中的最高分，最后把各查询分量相加，就得到 MaxSim 的一项分数。这样会有 m×n 个中间数，但真实输出只有 m 个分数。这里的 GEMM-lite 把矩阵形状约定为 `A[M×K]`、`B[K×N]`，每一小块算点积即取最大，不再另存整个 m×n 表。这项实现不是泛用 GEMM 库替代品，也不能据某一种元素配对概括所有组合。


## 一句话职责

`matrix_kernels` 按 `C[i]=max_j sum_k A[i,k]*B[k,j]` 为一组点积执行 GEMM-like 运算。驱动按预算安排 A 和 B 的较大块、panels 和微核，微核直接累加后取最大并写回分数片段；后续归约和查询文档的全部分数求和有各自接口。

## 机制是什么

源码 `matrix_kernels/mod.rs` 明称这是进行中的工作，还列有待补的一般 GEMM、量化和沿 K 维分块等。现有 A 的 M、K 行和 B 的 K、N 列对应；MR 是 A 一次处理的物理块行数，NR 是 B 的一次小块列数，K 是抽调求和的维度。K 部分已经乘完才能取最大，因为乘另一向量还会追加内积；把不同 K 段各自的 max 拿来再加上并不等于完整内积的 max。这来自模块当前状态声明，不是硬件强制规律；不沿 K 切块是这张实现尚未做该项优化。

`Driver<A,MR,NR>` 的私有字段保存架构 A、打包的 A 视图、未打包的 B 视图、C 的可写切片、K 和预算参数。其 `drive` 先以负无穷填满输出区分槽和有效尾项，再按 A 的若干大块访问，对每个 B 分段、A 的 panel 调用 `PanelKernel`。Panel 按 NR 宽的 B panel 发起微核，尾部使用声明过的更小块；`micro_kernel` 对 A 一行成分加载一段宽向量，把各 B 列对应分量广播为常量、乘加到独立累加数组，最后对每组累加取 max 并合并进 C。从数据结构上只有读入 A、B 和写出 C，没有 m×n 中间结果的分配。

目前 `maxsim` 模块中的同类内核还有 f32×f16、i8×i8 和 packed MinMax 的配对，各有自己的存储与计算方式。这里以相同 f32 的 packed／unpacked 说明骨架；不能把它在 f32 中的逻辑概括成每种元素、每个后端、每个完整查询都一样支持。Grid 的 N 是单个矩阵核的列数，不是整个文档库或一个向量集的总数；多个文档的处理需由上层安排。


## 数据结构长什么样

`blocks::packed` 和 `blocks::unpacked` 提供两类视图，packed 把一组 MR 行装成内部块，unpacked 仍按列面板选择。`DimK` 是经检查的非零收缩长度，`Params` 只有 `a_panels_in_l2` 与 `b_cols_in_l1` 两个非零数。前者以 L2 预算除一个 A 组的字节数；后者先用 L1 预算减去一个 A 组的字节，按 NR 与单个 B 列字节数计算可容纳的组数，结果下取到 NR 的倍数，并至少保留一组。没有足够空间时仍给一组，是至少能运行的选择，不能解读成全块必然驻在缓存。

`packed` 把每 MR 行安排成内部块，`unpacked` 在 B 的列方向上选择分块。每次处理一个 A 组和若干 B 列，两者作为视图读取，没有打包出另一份打分表；C 在调用者手中保存。多个 B 列的结果要统一更新同一位置，外层先填负无穷，再让乘加结果与已有最高分比较。若程序员错把负无穷当真实分数，就会把未参与计算的行、列与实际结果混同。

`Driver` 的 C 是 `&mut [f32]`。完整 MR 槽可用 `[f32;MR]`，真实最后一行数更少时可只在已有数组的尾部存取，而不尝试扩展合法切片。静态规则要求 C 每 MR 个元素形成一个 A 块：`c.len().div_ceil(MR)==a.blocks()`；最后块可以物理够大而有效长度较少。微核接受 `packed::Panel`、对应宽度的 `unpacked::Panel` 和可写的 `[f32;MR]`，使用每种后端的具体 wide 类型、标量 `Scalar` 或 x86 V3/V4、ARM Neon。`ExtraWide<MR>` 是加载和算术封装，不是另一个量化策略；有哪些宽数组类型由目标决定。

缓存预算 `Cache` 用 L1d 的百分之七十五和 L2 的百分之五十，各以有余数情况下得整，或至少一份，带 `NonZeroUsize` 的预算类型。检测在全进程只做一次，包括失败结果；先尝试 OS 提供信息，不完整时可由 x86 CPUID 探测，失败才用默认。`HardwareCache` 保留两级容量和已知逻辑共享者数；逐级选择最小容量，同容量优先更多已知共享者，用于避免按大核配置把小块预算设在更小核无法容纳的位置。缓存预算不是保证单个内核热套必落入 L1/L2，也不是性能实测图。

缓存预算的大小不说明当前实际命中了哪些字节，也不把整个查询的图像语境一起装入。每个 Panel 的局部 C 是来自调用者结果的片段；当微核改成切片入口时，仍只有最后一个合法前缀被写回。否则把“一个整套矩阵槽”当真实向量数，可能多发读或把输出数组扩展到原来的边界之外。


## 怎么实现的

### 1. 驱动先算一个邻块的最大，不直接加所有列

示例取 `A=[[1,2],[3,4]]`、`B=[[5,6],[7,8]]`。按 GEMM 原式，C 的四项会是十九、二十二、四十三、五十。但 MaxSim 在每行对这几项取最大，最终为二十二和五十：查询第一路与 B 的第二列更匹配，第二路仍与第二列匹配。不能先把列五、六排成一起再用一个总算。如果某一行以后在另一顶部块里发现更高内积，也不能把该最大加进旧的 m×n 最大值再补算，需看新内积本身。

### 2. 外层准备 C，驱动选分块

`drive` 首先对实际 C 切片填 `f32::NEG_INFINITY`，使 C 初始值不参与真实分数的比较。当 `c.len()%MR` 非零，仅在最后一个块记录物理到最后槽的空位，核只回填有效前缀长度。每一 A panel 取 `MR` 个输出槽（尾块取 remainder 个），在多次访问 B 和 A panel 时都维护这个 C 数组：内部微核是原地 max update，而非重新从负无穷开始。只有外层访问完分组，最终结果才完整。

### 3. 分块的账按字节而非项数估

`Params::new(cache,a_panel,b_col,nr)` 以 L2 预算除以单个 A panel 字节数得每轮 A panel 数；每轮每组 B 列则用 L1 预算减去一个 A panel 的字节，至少留一份可用，再按 `NR*b_col` 换算可放的列组数并乘回 NR。这是实现选择，不证明 B、A、累加器加在一起刚好等于预算；还要看布局、微核寄存器以及硬件实际容量。别忽略向下取整为 `usize` 的除法：预算少不能给零，至少一份面板才能做计算。

### 4. 用 panel 的尾宽保证不是只剩整块

`PanelKernel` 遍历完整 B panels 后，对于尾部用 `try_as_panel::<ns>` 依次匹配每个较小宽度，至多进入一次对应的微核。声明如 [6,5,4,3,2,1]、标量 [1] 或 Neon 的更窄列表，给尾列按实际可用宽度处理，不靠读取越界填满 NR。每个微核都要 A.k、B.k 和参数 k 一致；拼接的 B 列不是查询维度。此项不把 K 缩到能整除向量宽，所以大 K 可能仍占更多遍历工作。

### 5. 微核用寄存器累加，最后才最大归约

`micro_kernel` 初始化 NR 个 wide 累加器，按 k 的每一项取 packed A panel 对应槽，并以 A 的宽元素乘 B 当前列对应分量，调用 `mul_add_splat` 累加。这里的 B 标量广播给 A 中并行的若干行，所以读取的分量可能属于不同查询分量，不是把不同查询的结果混加。互不混的累加器各自完成内积；结束时由 `max_into` 读已有 C，把各个候选列的最大纳入，并写回 C。若按每条 B column 分别真正算完再将最大值带回，语义相同，不以另外形成一个完整大矩阵为必需。

### 6. 宽 SIMD 后端与标量封装保持同类公式

x86 V3 的 f32x8、V4 的 f32x16 或两组交替的数组都能承载 MR 槽；Scalar 自己用 f32x4 组实现 ExtraWide。`mul_add_splat` 在内核接口上为每种表示定型，最大归约和载写所经的底层函数会按类型分派。即使一次可以乘更多数，固定的 MR 与 NR 和 A/B 视图权限仍由调用接口决定。它没有把所有向量都按某一平台的寄存器量作通用维度，也没有从此证明完整多向量查询的性能或精度。

### 7. 为什么尾部 C 可直接覆盖，不先乱写越界

构造时要求 A 与 B 的 K、打包块数和 C 的 ceil 长度正确。整块可以传递 `[f32;MR]`，最后几个槽对切片作 `LoadStore` 存取，小于 MR 也不超出 C 的声明长度。在 Panel 内先解除 C 为数组，完成多列 max 更新后写回，不同微核之间共享同一个局部数组，不是同时各写一份互不可见的副本。小数组初始值必须来自当前对 C 的读取，调用者不能把它每次都置零，否则会丢掉前面的块结果。

### 8. 测得的是核实现，不是这种表示的唯一结论

f32 测试从简单的标量参考生成 A、B，不仅有整除大小，还覆盖不足一 MR/NR、尾部几列、拆分的 A/B 和 K=1、2、5、8。微核测试先运行一次，再把已有 C 改得更大，确认不是覆盖先前结果；Panel 测试随多个块数及余列检查。整数 i8 参考积累积在 i32 上，而 f32 使用浮点乘法/加法与相应 max 归约；从同一个符号 C 的命名不能假定两种都有同一累加宽度。整数指导不是近似的压缩猜测，参考公式要按其元素计算规则建立。

## 一次操作里数据怎么变

只走 C 的一行：最初 C 为 `NEG_INFINITY`；若先处理 B 的两列且列点积是十九、二十二，累计器分别算出两数，max 比较后 C 只留下二十二。后面另一次请求取不同块，某列点积为十七，不能因十七大于旧 C 的某些值就把十七与二十二相加；它只与当前候选的最大二十二比较，不替代更优列。最终所有候选列看完，C 这一项就是这个 max。

所有被放进一个块的 A 行仍可参与对应列的内积累加，而写入输出时须受真实切片长度限制。

数值累加次序与独立标量参考可能不同，因而极小浮点差不应用逐位相等当无条件前提。尾部余数不是任务减少维度，例如七列做完两组 NR=4 以后，余下的三列必须仍参与该行最大值，不能因小于一组而丢掉。

如果 MR 的物理槽有八而最后只有三行真实查询，落在 C 切片内的那三槽参与存储，物理空位不被当成实际查询行；切片长度限制其可写范围。换成一个更细粒度的实现，先处理每组 B，局部累计不同，也可能仍得到相同答案；没有取整维度依赖才能保证全部内积已乘完。上层若要把多行输出组成一条查询的最终分数，仍要知道每行属于哪个子向量，再给权重或求和。核自身只负责获得各行的最大。

另一个必须保留的边界是“列宽尚未填满”。假设每 NR 六列一组，而物理槽是六、有效只有两列，如果微核仍假定可以读后四个，它就从同数组末后乱取。当前尾部使用更小的 ns 型面板，并把最后可写的输出前缀限制在原切片内。对最终评测而言，高列恰好被布局保护填充也不能当额外真实文档列，因那会改变最大应交付的答案。反过来，已给出三列仍必须都参与取最大，不是尾列一律省掉。

对任一计算的中间步骤，真正的依赖始终包括某种列是否已遍历完。源码当前说明未沿 K 分块，因此整的内积可通过同一微核循环完成；设计一个做 K 切片的版本时，应另存未取最大的部分和，不能在这里的 C 上每次求局部最大后就假装日后的积分结果不变。这是实现维护者要补的功能，不能从现有或者普通 GEMM 的说明来推定已有。

## 关键取舍

按面板复用 B、每多列比较一个分数，减少保留 m×n 中间结果的容量开销；代价是只适合每次求值都能用 max 合并的运算，并且当前没有沿 K 维的分块，本段 K 很大就不能只算一部分。硬件预算用于保住新鲜可计算块，生长大数组、跨缓存搬运、微核调用与归约仍花时间。源码直接说该模块仍在建设中，所以更不能把理想缓存预算当真实吞吐曲线，尤其没有逐一比较消费者下的小块变大块会怎样拖慢。

## 边界与常见误解

- **不是累积成完整相似度矩阵再取 max。** 输出 C 是每行各候选列最大内积；没有把行权重相加成最终文档的总分数，也不报告是哪一个 B 列胜出的索引。上层要 ID 或求和时要另做。
- **不是沿 K 分块后可任意合并最大值。** 部分点积的 max 不是整段点积的 max，不是先加两次局部最大就能复原。源码说明 K 尚未分块，不能凭名字当实现了所有 GEMM 优化。
- **不是 MR、NR 是数据维度总和。** A 的物理内部块为 MR 行，微核一次处理 NR 列（尾块可达 NR 以下），总 M、N 可以更大。至少一份参数同时由预算和尾数检查，任何零值不能作有效 DimK。
- **不是每次微核重填负无穷。** 外层的负无穷用于区分没有参与计算的输出，微核通过读取旧 C 与新各列最大值更新。测试增大旧值后再算，正是确认历史最大要保留。
- **不是 L1/L2 探测一定真实可依赖实测。** 多核缓存份额、异步探测失败或 Miri 下都可回退；预算运算用容量字节并不证明指令热套已全在其中。测试验证数学形状、循环和尾，未在本页运行全后端性能对比。

## 源码落点

| 位置 | 符号 | 观察点 |
|---|---|---|
| `diskann-quantization/src/matrix_kernels/mod.rs` | `Cache`、`detect` | 缓存预算与建设中的模块范围 |
| `diskann-quantization/src/matrix_kernels/cache.rs` | `HardwareCache`、`update_min` | OS/CPUID 探测、最小容量选择 |
| `diskann-quantization/src/matrix_kernels/maxsim/mod.rs` | `maxsim` | C 的 max 定义和多种元素配对 |
| `diskann-quantization/src/matrix_kernels/maxsim/packed_f32_x_unpacked_f32.rs` | `Params`、`Driver`、`PanelKernel`、`micro_kernel` | 两层循环、宽累加、尾项和原地更新 |
| `diskann-quantization/src/matrix_kernels/maxsim/test.rs` | `generate_f32`、`generate_i8`、`packed_x_unpacked_test_dims` | 标量参考、i32 累加和尾情形 |

## 参考

- [DiskANN 源码](https://github.com/microsoft/DiskANN)：`diskann-quantization` 的 `matrix_kernels`、f16/f32/整数及 MinMax 的 MaxSim 变体。
- [Rust `Layout`](https://doc.rust-lang.org/std/alloc/struct.Layout.html)：元素大小与内存布局的语言基础，用来区分面板项数和字节预算，不能把其当缓存性能证明。

## 与主核 / AI 的关系

多向量文档检索里，查询和文档都可能有多个嵌入。核能加速或减少中间表，但文档每路的匹配已取最大，后续如何把查询各路配成文档总分是上层问题。用独立的小矩阵点积与逐个 max 做基准，实测查询/候选规模和硬件；当前项目只覆盖末端核及其分块，不会自动给模型选好匹配规则或取得完整检索收益。





<figure class="wiki-viz" data-viz="diskann-f86-maxsim-grid" data-kind="matrix-grid" data-title="A 的两行乘 B 的两列：完整点积后每行取最大，留下两个结果"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f86-maxsim-grid.html" title="A 的两行乘 B 的两列：完整点积后每行取最大，留下两个结果" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f86-query-doc-blocking" data-kind="graph-relate" data-title="查询向量的行、候选向量的列与后续归约：单次核输出不等于整条文档最终总分"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f86-query-doc-blocking.html" title="查询向量的行、候选向量的列与后续归约：单次核输出不等于整条文档最终总分" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f86-budget-panels" data-kind="struct-layout" data-title="分组的逐层进入：A组和B列组是较大的扫描单位，一份A面板和NR宽微核共用累加与最大归约"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f86-budget-panels.html" title="分组的逐层进入：A组和B列组是较大的扫描单位，一份A面板和NR宽微核共用累加与最大归约" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>
