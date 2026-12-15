---
project: chroma
feature: distance-function-simd-dispatch
title: DistanceFunction 距离与 SIMD 分派：同一套打分，四种 CPU 内核
page_type: feature
schema_version: 2
refs:
  - path: rust/distance/src/types.rs
    symbols: [DistanceFunction, distance, DistanceFunctionError, TryFrom, Space]
  - path: rust/distance/src/lib.rs
    symbols: [normalize, distance_avx, distance_avx512, distance_neon, distance_sse]
  - path: rust/distance/src/distance_avx.rs
    symbols: [cosine_distance, inner_product, euclidean_distance, hsum256_ps_avx]
  - path: rust/distance/src/distance.rs
    symbols: [euclidean_distance_scalar, cosine_distance_scalar, inner_product_scalar]
---

# DistanceFunction 距离与 SIMD 分派：同一套打分，四种 CPU 内核

## 先讲个场景

一个向量数据库每秒要算上亿次「查询向量与候选向量的距离」。同一份代码要跑在开发者的笔记本（x86_64，可能带 AVX2/FMA，也可能只有 SSE）、云上的 x86 服务器（可能带 AVX-512）、以及 ARM 机器上（aarch64 + NEON）。如果为每种 CPU 各写一套调用代码，上层索引就要知道自己跑在什么芯片上——HNSW 游走、SPANN 簇搜索、稀疏打分都得塞进一堆条件编译，维护灾难。

Chroma 的做法是把这件事收进一个枚举：`DistanceFunction` 只有 `Euclidean`、`Cosine`、`InnerProduct` 三个变体，`distance(&self, a, b)` 一个方法。调用方只管传两个 `&[f32]`，枚举内部按「架构 + 运行时特性检测」选一条实现路径。编译期用 `#[cfg]` 决定哪些内核编进二进制，运行期用 `is_x86_feature_detected!` / `is_aarch64_feature_detected!` 决定实际走哪条——同一份源码在不同 CPU 上得到**数学上相同、数值上极接近**的结果，但吞吐可以差数倍。

这一页沿 `distance/types.rs` 的真实分派代码讲清楚三件事：三种距离各自的定义与向量化方式、四种内核（AVX-512 / AVX / SSE / NEON）的优先级、以及为什么「结果一致」与「速度不同」可以同时成立。

## 一句话职责

`DistanceFunction` 把 L2、余弦、内积三种距离统一成一个枚举方法 `distance`，方法内按编译期 `target_feature` 与运行期 CPU 特性检测，把调用分派到 `distance_avx512` / `distance_avx` / `distance_sse` / `distance_neon` 中最高可用的一条内核，全部不可用时退回 `distance.rs` 的标量循环。

## 机制是什么

### 三个变体与它们之间的换算

`DistanceFunction` 定义在 `rust/distance/src/types.rs`，三个变体的语义写在文档注释里：`Euclidean` 是 L2 距离，`Cosine` 是 1 减余弦相似度，`InnerProduct` 是 1 减内积。`impl From<Space>` 把公开的空间枚举映射进来：`Space::L2 → Euclidean`、`Space::Cosine → Cosine`、`Space::Ip → InnerProduct`。反向的 `TryFrom<&str>` 认 `"l2"` / `"cosine"` / `"ip"` 三个字符串，未知值返回 `DistanceFunctionError::InvalidDistanceFunction`；`From<DistanceFunction> for String` 再映射回去。这三个字符串就是集合配置里 distance 字段的合法值——错一个字母建不了集合。

注意余弦与内积在标量回退里**公式相同**：都是 `1.0 - sum(a[i]*b[i])`。注释解释原因是「索引假设向量已归一化」——既然模长已被 `normalize` 消掉，余弦相似度就等于内积，两个变体只在语义标签上不同。AVX/SSE/NEON 内核里 `cosine_distance` 与 `inner_product` 的实现也几乎逐字相同，都以 `1.0 - result` 收尾。

### 分派的三层结构

`distance` 方法里每个变体重复同一套分派骨架，以 Euclidean 为例：先检查 `#[cfg(all(target_arch = "aarch64", target_feature = "neon"))]`，编译进来了就调 `is_aarch64_feature_detected!("neon")`，命中即 `return unsafe { distance_neon::euclidean_distance(a,b) }`。接着是 x86_64 上的 AVX-512：要求编译期有 `avx512f/avx512dq/avx512bw/avx512vl/fma` 五个特性，运行期同样五项全检通过，才走 `distance_avx512::euclidean_distance`。再往下是 AVX + FMA，然后是 SSE，最后落到标量循环。

三个变体的分派顺序一致，但调用的目标函数不同：`Euclidean → euclidean_distance`、`Cosine → cosine_distance`、`InnerProduct → inner_product`。也就是说内核模块各自导出三个函数，`types.rs` 负责「选哪个模块 + 选哪个函数」的二维查表。

### 编译期与运行期两道闸

两层判断缺一不可。`#[cfg]` 决定这份二进制里**有没有**这段代码：如果在不支持 AVX-512 的机器上编译，`distance_avx512` 那段整个被裁掉，不会编进二进制；`lib.rs` 的 `pub use distance_avx512::*` 也挂在同样的 `#[cfg]` 之后。运行期检测则处理「编译时 targeting 通用 x86_64，但实际 CPU 支持 AVX2」的情况——二进制里有代码，但要确认当前 CPU 真的能跑才调用，否则会触发非法指令。两条防线合起来支持「一次编译、多种机器部署」。

### lib.rs 的模块与再导出

`rust/distance/src/lib.rs` 有六个 `pub mod`：`distance`（标量）、`distance_avx`、`distance_avx512`、`distance_neon`、`distance_sse`、`types`。再导出按特性分层：AVX-512 五项全齐导出 avx512；AVX + FMA 导出 avx；NEON 导出 neon；`sse` 且**非** avx 才导出 sse——这个 `not(target_feature = "avx")` 避免同名函数重复导出。最后无条件 `pub use types::*`，把 `DistanceFunction` 抬到 crate 根。这种写法让调用方可以只依赖 `chroma_distance::DistanceFunction`，不必知道内部有四个内核模块。

<figure class="wiki-viz" data-viz="chroma-df-diff" data-kind="state-diff" data-title="同一对向量在标量回退与 AVX 内核下逐字节的计算路径差异"></figure>

## 数据结构长什么样

### DistanceFunction 本身几乎没有数据

这个枚举只有三个无载荷变体，derive `Clone, Debug, PartialEq`。它不缓存任何向量、不持有预计算的范数、也不存 CPU 特性——每次 `distance` 调用都重新走一遍分派。好处是枚举值可以随便 clone、跨线程传递，没有隐藏状态；代价是每次调用都有几次 `is_x86_feature_detected!`（这些检测在 std 里缓存，成本很低但不是零）。

### 一个 f32 切片的两种视角

所有内核的签名都是 `fn(&[f32], &[f32]) -> f32`，入参是两个等长 f32 切片。四个内核都先把 n 截到各自的宽度倍数，再开四个累加器并行推进：AVX-512 用 `m = n - (n%64)`、四个 `__m512`（`sum512_1..4`），每轮推进 64 个元素；AVX 用 `m = n - (n%32)`、四个 `__m256`（`sum256_1..4`），每轮推进 32 个；SSE 用 `m = n - (n%16)`、四个 `__m128`（`sum128_1..4`），每轮推进 16 个；NEON 同样 `m = n - (n%16)`、四个 `vdupq_n_f32` 累加器配 `vld1q_f32` / `vfmaq_f32`，每轮推进 16 个。四个内核都是「四个累加器 × 每轮各取一段」的结构，宽度依次为 64/32/16/16。尾部不足一个整轮的元素由标量循环补齐——代码里的 `for i in 0..n - m` 就是这段尾巴。

### 四个累加器与水平求和

AVX 的 `cosine_distance` 开了四个 `__m256` 累加器，用 `_mm256_fmadd_ps` 把「乘加」合成一条指令。循环里四个累加器分别处理指针偏移 0/8/16/24，每轮两个指针各推进 32 个元素。循环结束后四个累加器经 `hsum256_ps_avx` 各自水平求和再相加：`_mm256_extractf128_ps` 抽出高 128 位与低 128 位相加，`_mm_movehl_ps` 把高 64 位搬到低位，`_mm_shuffle_ps(...,0x55)` 选出第 2 个 f32，`_mm_cvtss_f32` 转回标量。AVX-512 同样用四个 `__m512` 累加器配 `_mm512_fmadd_ps` 与 `_mm512_loadu_ps`，但水平折叠用 `_mm512_reduce_add_ps` 一步完成，比 AVX 的四步 shuffle 简洁。SSE 用 `hsum128_ps_sse`、NEON 用 `vaddvq_f32` 各自折叠四个累加器——四个内核的折叠方式不同，思路一致：**先按向量宽度累加，最后一次水平折叠**，把逐元素加的串行链拆成多路并行。

### 标量回退的四行循环

`distance.rs` 里的 `euclidean_distance_scalar` / `cosine_distance_scalar` / `inner_product_scalar` 是最直白的实现：L2 是 `sum += (a[i]-b[i]).powi(2)`，余弦与内积是 `sum += a[i]*b[i]` 再 `1.0 - sum`。`types.rs` 里的回退其实没调这三个函数，而是直接内联了同样的循环——注释写着「TODO: Figure out why the compiler is not auto vectorizing these by default」，说明作者试过靠编译器自动向量化，没成功，才写了显式 SIMD 内核。`distance.rs` 的标量函数主要给测试或对照用。

### normalize 的前置角色

`lib.rs` 末尾的 `normalize(vector: &[f32]) -> Vec<f32>` 先算平方和开根，再每个元素除以 `norm + 1e-32`。余弦与内积内核都假设调用方已经归一化，否则「1 减内积」不是余弦距离。这个函数不是 `distance` 的一部分——它在建索引前由上层调用，把向量预处理成单位长度。把归一化与距离计算分开，是为了同一份归一化向量能被多个距离函数复用，也避免每次距离计算都重算模长。

### 分派代码为什么重复三遍

三个距离变体各自重复一套四段 `#[cfg]` 分派，而不是抽成一个「选内核函数指针」的公共层。原因是每个内核模块导出的三个函数名字不同、且都是 `unsafe fn`——要统一就得先定义一个函数指针类型，再对每个变体构造三份指针表，最后通过指针调用。这样既丢失了内联机会，又让 `unsafe` 边界更隐蔽。现在虽然 `types.rs` 里三段代码长得几乎一样，但每段都直接 `return unsafe { kernel::func(a,b) }`，编译器能清楚看到目标，读者也能一眼核对该变体到底调了哪个函数。这是「重复但直白」胜于「抽象但绕弯」的一处取舍。

<figure class="wiki-viz" data-viz="chroma-df-state" data-kind="collection-state" data-title="同一集合里三个距离变体与四个 SIMD 内核此刻各装了哪些元素"></figure>

## 怎么实现的

### 分派代码的嵌套顺序

每个变体内部是四段 `#[cfg]` 块顺序下探，每段的结构都是「编译期有条件 → 运行期检测 → unsafe 调用并 return」。以 x86_64 的 AVX-512 段为例，编译期条件是 `target_arch = "x86_64"` 加上五个 `target_feature`，运行期是五个 `is_x86_feature_detected!` 用 `&&` 连起来，全部为真才 `return unsafe { distance_avx512::cosine_distance(a,b) }`。因为每段都 `return`，后面的段自然成为「前一段不可用时的回退」，不需要 if-else 链。NEON 段放在最前面，是因为 aarch64 与 x86_64 的 `#[cfg]` 互斥，顺序其实不影响正确性，只影响代码阅读。

### 为什么调用是 unsafe

四个内核函数都标了 `pub unsafe fn`，内部用 `_mm256_loadu_ps` 等非安全 intrinsic 直接读裸指针。调用方必须保证 CPU 支持对应指令集，这正是运行期检测的职责——检测通过才进入 `unsafe` 块。编译期 `#[cfg]` 保证函数本身只会在支持该指令集的目标上被编译，运行期检测保证运行时 CPU 与编译目标匹配。两层加起来构成 unsafe 调用的安全论据；缺任何一层都可能 SIGILL。

### AVX 内核的主循环

以 `distance_avx.rs::cosine_distance` 为例：`m = n - n%32` 先截断到 32 的倍数，四个 `__m256` 累加器从零开始。循环里 `_mm256_loadu_ps(ptr1)` 与 `ptr2` 各取 8 个 f32，`_mm256_fmadd_ps(..., sum)` 做乘加，四个累加器分别处理偏移 0/8/16/24，然后两个指针各 `add(32)`、`i += 32`。循环退出后水平求和四个累加器，尾部 `n-m` 个元素用普通浮点乘法补上，最后 `1.0_f32 - result`。`inner_product` 除了最后一行，主体与 cosine 几乎逐字相同；`euclidean_distance` 把 fmadd 换成 `_mm256_sub_ps` 再自乘累加。

### SSE 与 NEON 的同构实现

`distance_sse.rs` 用 `__m128`、`_mm_add_ps` / `_mm_mul_ps`、`hsum128_ps_sse`，主循环每轮推进 16 个元素；`distance_neon.rs` 用 `vdupq_n_f32` 初始化累加器、`vld1q_f32` 装载、`vfmaq_f32` 做乘加、`vaddvq_f32` 水平求和，同样每轮推进 16 个。它们与 AVX 的差异只在向量宽度与 intrinsic 名字，骨架完全一样：`m = n - (n % 宽度)`、四累加器、水平求和折叠、尾部标量补齐。这就是为什么四个内核能放在四个文件里各自独立维护——它们对 `types.rs` 的契约只有三个同名函数签名。

### 数值一致性的边界

所有内核做同一组浮点运算，但结合顺序不同：标量按 `a[0]*b[0] + a[1]*b[1] + ...` 左折叠，AVX 先把 32 个乘积分成 4 路各累加再合并。浮点加法不满足结合律，所以结果会有末位差异。源码里 `test_distance_function_l2sqr` 用 `assert_eq!` 对照标量与枚举结果，是因为测试向量只有 3 个元素，走的是尾部标量路径，没有触发 SIMD 差异；真正跨内核一致性靠各内核自身的对照测试保证。理解这一点很重要：**「结果一致」是数学意义上的一致，不是逐位 bit-identical**。索引的排序对末位差异不敏感，所以这种精度差可以接受。

### 回退路径与自适应的代价

若 CPU 只有 SSE2 没有 AVX，分派走到 SSE 段；若连 SSE 都没有（编译目标太老），落到标量循环。注意 `types.rs` 里的标量回退是内联循环而不是调 `distance.rs` 的 `*_scalar` 函数——两条路径代码重复，但行为一致。每次距离计算都会重新做一遍检测链，不过 `is_x86_feature_detected!` 展开成 std 的缓存查询，不是 CPUID 指令，开销可忽略。真正昂贵的分支是「选错内核」：如果编译目标带 AVX 但运行日期望回退，检测会挡住；如果检测漏了一项（比如 AVX-512 少检 fma），就会在只用 FMA 的内核上崩——这也是 AVX-512 段要同时检五个特性的原因。

<figure class="wiki-viz" data-viz="chroma-df-flow" data-kind="flow-chart" data-title="distance 方法从架构判定到具体内核的四级分叉"></figure>

## 一次操作里数据怎么变

设查询向量 `a = [0.6, 0.8]`（已归一化），候选向量 `b = [1.0, 0.0]`，距离函数取 `Cosine`，运行在支持 AVX+FMA 的 x86_64 机器上。

1. 调用 `DistanceFunction::Cosine.distance(a, b)`。枚举匹配进入 Cosine 分支。
2. NEON 段：`#[cfg(all(target_arch="aarch64", ...))]` 在 x86_64 编译下为假，整段不存在。
3. AVX-512 段：编译期五个 target_feature 不全为真，段被裁掉；即使编进来了，运行期 `is_x86_feature_detected!("avx512f")` 等在普通 AVX 机器上为假，也不会进入。
4. AVX+FMA 段：编译期 `avx` + `fma` 为真（二进制里编进了这段代码），运行期两项检测都为真，进入 `unsafe { distance_avx::cosine_distance(a, b) }`。
5. AVX 内核：`n=2`、`m = 2 - 2%32 = 0`，主循环一次都不进；四个 `__m256` 累加器都是零，`hsum256_ps_avx` 折叠后全得 0；尾部循环 `i in 0..2` 算 `0.6*1.0 + 0.8*0.0 = 0.6`。返回 `1.0 - 0.6 = 0.4`。
6. 同一对向量在 ARM NEON 机器上：第 2 步命中，`distance_neon::cosine_distance` 走 `vfmaq_f32` / `vaddvq_f32` 的同类循环，尾部同样算 0.6，返回 0.4。在只有 SSE 的机器上返回 0.4；在标量回退里也是 `1.0 - (0.6*1.0 + 0.8*0.0) = 0.4`。

四个内核给出同一个 0.4，因为向量长度 2 小于所有向量宽度，四条路径都只走尾部标量循环。换成 64 维向量，各内核会按 16/8/4 的宽度分路累加，末位浮点差异开始出现，但排序不受影响。

再看 AVX 内核里 64 维向量的累加布局：`m=64`，四个累加器每轮吃掉 32 个元素，共两轮。`sum256_1` 累加每轮偏移 0..8，`sum256_2` 累加 8..16，`sum256_3` 累加 16..24，`sum256_4` 累加 24..32。两轮后四个寄存器分别持有两组 8 路部分和，经 `hsum256_ps_avx` 折叠成四个标量再相加，最后加上尾部（这里为 0）。与标量顺序累加相比，加法树深度从 64 降到约 6，既提高指令级并行，也改变舍入路径——这正是速度差异与末位差异的共同来源。

三点不变式：**内核选择只读架构与特性，不读数据**；**三个距离变体的分派结构一致，只有目标函数不同**；**归一化是调用方的前置职责**，`distance` 不检查向量模长。

把维度再推大一层，能看清分派成本被摊薄的过程。一次距离计算里，四段特性检测是固定开销，与向量长度无关；主循环的乘加次数正比于维度。维度为 2 时检测与循环的比例最差，所以测试里的短向量几乎全部走尾部标量路径；维度到 768（常见 embedding 维度）时，AVX 内核主循环推进 24 轮、每轮 4 路 fmadd，检测开销完全被淹没。这就是为什么这套设计在向量很长时收益最大，而短向量场景几乎看不出 SIMD 优势——不是分派失效，而是摊薄基数太小。

还要明确「结果一致」在索引层面的含义。HNSW 与 SPANN 用距离值做邻居排序与剪枝，末位浮点差异只在两个候选分数极其接近时才可能翻转顺序；而这种情况本身就在算法近似容差内。真正需要 bit-exact 的场景（跨语言结果对齐、回归基线）应该固定用标量路径或固定同一种内核，而不是假设四个内核逐位相同。这也解释了为什么源码测试用 3 元素向量刻意绕开向量化——测试要的是确定性，不是性能。

## 关键取舍

**编译期裁减换部署灵活性。** `#[cfg]` 让不支持的内核完全不进二进制，避免为 ARM 机器背上 AVX-512 代码；运行期检测让同一份通用二进制在高端 CPU 上自动加速。代价是同一段分派逻辑在三个变体里重复了三遍，改一处要改三处。

**显式 SIMD 换可维护性。** 作者注释坦承编译器没自动向量化标量循环，所以写了四个内核文件。这换来确定的吞吐，代价是四份几乎同构的代码与 unsafe 边界，任何 intrinsic 升级都要同步四处。

**归一化前置换距离复用。** `normalize` 独立于 `distance`，让 Cosine 与 InnerProduct 在归一化向量上退化为同一个公式，内核实现得以共用。代价是调用方必须保证传入向量已归一化，否则「1 减内积」不再是余弦距离，而 `distance` 本身不会校验。

**四路累加器换精度确定性。** 多累加器把加法链拆短、提高并行，但改变浮点结合顺序，导致跨内核末位差异。对于 top-k 排序这种只关心相对顺序的场景，这个差异可以接受；若要做 bit-exact 复现，就得固定内核或统一用标量路径。

## 边界与常见误解

**误解一：以为 Cosine 与 InnerProduct 是完全不同的算法。** 不是。在归一化前提下两者公式相同（`1 - sum`），源码注释明确写「索引假设向量已归一化」。变体区分的是语义与配置入口，不是计算过程；未归一化向量上传时，余弦距离会算错。

**误解二：以为运行期检测能绕过编译期裁减。** 不能。若编译时目标没有 avx512f，那段代码根本不在二进制里，运行期 CPU 支持也调不到。`#[cfg]` 和运行期检测是两道串联的闸，缺前者后者无意义。

**误解三：以为 `lib.rs` 的 `pub use distance_sse::*` 无条件生效。** 不是。它挂在 `#[cfg(all(target_feature="sse", not(target_feature="avx")))]` 之后，AVX 目标上不会导出 SSE 模块的函数——这是为了避免与 AVX 模块的同名函数冲突。分派发生在 `types.rs`，不依赖这些再导出。

**误解四：以为四个内核结果逐位相同。** 不是。向量宽度不同、累加器数量不同，浮点加法结合顺序不同，末位会有差异。测试里用 3 元素向量走尾部标量路径才敢用 `assert_eq!`；长向量的跨内核一致性是数学意义而非 bit-exact 意义。

**误解五：以为 `distance.rs` 的 `*_scalar` 函数是回退路径。** 不是。`types.rs` 的回退是内联循环，没有调用它们；`distance.rs` 的三个标量函数主要用于对照测试。两条路径代码重复但行为一致，别把测试辅助函数当成生产回退。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/distance/src/types.rs` | `DistanceFunction` / `distance` | 三变体统一入口与四层分派骨架 |
| `rust/distance/src/types.rs` | `TryFrom<&str>` / `From<Space>` | 配置字符串与公开空间到枚举的映射 |
| `rust/distance/src/lib.rs` | `normalize` / 条件 `pub use` | 归一化前置与按特性的模块再导出 |
| `rust/distance/src/distance_avx.rs` | `cosine_distance` / `hsum256_ps_avx` | AVX 四累加器乘加与水平求和 |
| `rust/distance/src/distance.rs` | `euclidean_distance_scalar` 等 | 标量对照实现与测试基准 |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/distance/src/` 下的 types、lib 与四个内核文件是本页分派逻辑与 intrinsic 用法的出处。
- [Rust `std::arch` 文档](https://doc.rust-lang.org/std/arch/index.html)：`is_x86_feature_detected!`、`is_aarch64_feature_detected!` 与 `#[target_feature]` 的语义说明。
- [Intel Intrinsics Guide](https://www.intel.com/content/www/us/en/docs/intrinsics-guide/index.html)：`_mm256_fmadd_ps`、`_mm256_loadu_ps` 等 AVX intrinsic 的权威定义。

## 与主核 / AI 的关系

主核若要支持多平台向量检索，这一页最值得借鉴的是**把平台差异收进一个无状态枚举**：上层索引只传 `&[f32]`，不知道自己跑在哪种 CPU 上；分派逻辑集中在 `distance` 一处，新增距离函数只需在四个内核里加同名函数再在枚举里加一个分支。这种「一个契约、多份实现、运行时选择」的结构对任何需要 SIMD 的算子都适用。其次是**编译期裁减 + 运行期检测的双闸**：它让「一次编译多机部署」与「 unsafe intrinsic 调用安全」同时成立，是系统层代码值得照搬的模式。

对 AI 应用而言，距离函数是召回质量的最后一道算式：选错距离（比如未归一化向量上用 Cosine）不会报错，只会让排序静默偏移。时分派带来的末位浮点差异通常无关紧要，但做跨引擎结果对齐或回归测试时，要意识到同一批向量在 x86 与 ARM 上可能给出末位不同的分数——top-k 边界上的文档顺序因此可能对调。工程上应当把归一化放在写入侧固定下来，并在配置层校验 distance 字符串，让这三个变体不过早暴露给终端用户。
