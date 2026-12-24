---
project: diskann
feature: cross-arch-simd-dispatch
title: "跨架构 SIMD 抽象与运行时分派：一个后端证书决定能发什么指令，按编译目标选当前型"
page_type: feature
schema_version: 2
refs:
  - path: diskann-wide/src/lib.rs
    symbols: [Architecture, SIMDVector, SIMDMask, Current, Scalar, ARCH, alias, cast_f32_to_f16]
  - path: diskann-wide/src/arch/mod.rs
    symbols: [Architecture, Level, Current, dispatch, dispatch2, run_with, Target, Target2, FTarget2, Dispatched2, hide, AddLifetime]
  - path: diskann-wide/src/arch/x86_64/mod.rs
    symbols: [ARCH_NUMBER, arch_number, resolve_architecture, get_or_set_architecture, impl_dispatch, V3, V4]
  - path: diskann-wide/src/arch/x86_64/v3/mod.rs
    symbols: [new, new_checked, new_checked_with, v3_features, retarget]
  - path: diskann-wide/src/arch/aarch64/mod.rs
    symbols: [Neon, new_checked, dispatch, dispatch_no_features, Current]
  - path: diskann-wide/src/arch/aarch64/mod.rs
    symbols: [target_feature]
  - path: diskann-wide/src/traits.rs
    symbols: [SIMDVector, SIMDMask, get_unchecked, keep_first, from_fn, BitMaskType]
  - path: diskann-wide/src/arch/x86_64/macros.rs
    symbols: [x86_define_register]
---
## 先讲个场景

同一份构建可能以标量循环执行一个向量算子，也可能在另一台机器上调用 AVX‑512 实现。若每个算法都手写几套循环，条件会散落各处；若整个构建只允许最高指令，部署到旧机器就可能无法执行。`diskann-wide` 因此分别保存跨架构算法、具体向量后端和机器选择入口。同一个加法既可编译时选定，也可在支持多后端的构建里按当前 CPU 分派。调用还可当场执行，或保存为函数指针。算法以泛型架构参数写出，后端提供具体向量；编译目标与运行时检测也不是同一步。要分清这些前提，才明白一个后端能安全发什么代码、尾元素怎么处理，以及什么时候值得保存函数指针。

<figure class="wiki-viz" data-viz="diskann-f80-compile-layers" data-kind="arch-layers" data-title="编译目标、运行时出证、算法目标、机器指令：几个不同的选择点不要画成同一把开关"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f80-compile-layers.html" title="编译目标、运行时出证、算法目标、机器指令：几个不同的选择点不要画成同一把开关" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

为同一算法提供可跨微架构实现的向量与掩码 trait、能携带安全实例的架构 witness，以及每次调用或生成函数指针时选择可用后端的机制；静态 `Current` 和标量 `Scalar` 是不同用途的入口。

## 机制是什么

`diskann-wide` 的 `Architecture` trait 既管理向量和掩码，也用 `run*` 让目标算法进入具体的架构。`Target<A,R>`、`Target1..3` 让闭包或零大小类型面向泛型 `A: Architecture` 编译；`dispatch`/`dispatch1..3` 对人元参数选择后端，宏展开的算法实例只需满足每个候选后端的 trait。`FTarget1..3` 则配合 `Architecture::dispatch*` 生成 `Dispatched1..3`，用于不必每次都查表的指针调用。这里的数字是增量参数，不是通道划分，也不是并行线程数。

**三种层次不能混写。** `ARCH`、`Current::current()` 由 `#[cfg(target_feature=...)]` 选择：它信任编译器目标，不是运行时探测还没有结束的结果。`x86_64::Current` 在编译目标满足 V4 时为 V4，满足 V3 且非 doc 时为 V3，其他情况为标量；static 的 `ARCH_NUMBER` 才为运行时检测缓存。一个编译为兼容标量目标的程序仍可能 `dispatch` 到 V4；一个编译 V4 的二进制也不能在缺这些能力的机器上安全执行。`Scalar` 是显式保守后端，不是“另一份在运行时伪造 v4 的操作”。

**架构实例是安全能力的一部分。** `V3::new`、V4、Neon 的不检查构造是 unsafe，调用者承担硬件前提；安全 `new_checked()` 才检查得到 `Option<Self>`。v3 带目标特征的实现 `run_with*` 用对应特化调用 `F::run`，普通 `run*` 也可能让编译器把闭包内联到正确上下文；用 `*_no_features` 不重新加目标特征，适合不需要该标记的分派，不是省略 CPU 安全性检查。`run_inline` 的提示不保证真正内联，不能把机器码外观当成通用 API 契约。


## 数据结构长什么样

一个泛型 `Target2` 的 `A` 指定具体后端；动态 dispatch 才枚举 V4、V3、Scalar 等候选实现。`Architecture` 为计算提供相关类型，而 `Level` 是可比较的能力等级。`Current` 是编译目标对应的架构实例，`Scalar` 是显式安全后端，`ARCH_NUMBER` 则是 x86 已探测能力的运行时记录。它们描述同一套机器，却不是同一个时间得到的结论。

**泛型算法得到的是具体的入口，还是一个能力标签？** `Target2<A,...>` 的 `A: Architecture` 是一个具体后端类型。算法代码能用该后端的关联向量做同组计算，但仅看到 A 并不知道它包含哪台机器的功能；调用动态 dispatcher 才会枚举可用的 V4、V3、Scalar 等实现。`Architecture::dispatch2` 是对此实例显式返回一个函数指针，与全局 `dispatch2` 的即时调用不是同一种操控。安全代码可持有 `Current` 或通过 `new_checked` 获得实例，只有测试或已知硬件的手写构造才用 `unsafe`；这些方法决定谁可以令某条机器路径被调用。

当算法保存向量值、临时掩码或传递一个归约结果时，类型系统会携带其架构证据；已构造的合法值在某目标上安全释放，并不授予把不经检查的任意机器码加载进来的权限。、标量 `Scalar`、底层 `Underlying`、`LANES`、常量域 `ConstLanes` 与掩码 `Mask`。`SIMDMask` 也关联具体架构、`BitMask` 和 `Underlying`，提供逐 lane 的关系、位掩码、`count` 等操作。`Const<N>`、`SupportedLaneCount` 和 `BitMaskType` 一类中间类型把 lane 数带到类型域，便于在泛型里约束关联掩码。`Emulated<T,N>` 提供软件表达；架构上的具体向量可由这种模拟值转换而来，不意味着硬件实现都采用同一存储。

**各后端不是单纯从宽到窄的替代品。** 架构表的条目包括不同 lane 的 `f16`/浮点、整数和有符号/无符号类型，并可另带 `SIMDFloat`、`SIMDSumTree`、类型转换甚至从另一种向量的 `From`。后端可有不同实际支持宽度，编译目标与体系决定能合法使用哪些入口；一个类型被泛型枚举不等于在任何机器上都可用。实际表现也不是由 lane 数唯一决定，其他实现仍需按数据形状和后端工作。

**缓存数字和标记层次。** x86 源中 `ARCH_UNINITIALIZED=0`、`ARCH_SCALAR=1`、`ARCH_V3=2`、`ARCH_V4=3`，`Level` 全序让 `V3::new_checked()` 可在已确认的至少 V3 缓存上出证。不检查宏调用路径里，`resolve_architecture` 连原参数一起转给同签名慢路径，再递归进热函数；外层主分支因而不为初次前奏多准备可析构参数。`Dispatched*` 是保存隐藏函数指针的薄包装，创建时仍须由知道 CPU 的构造过程证明安全；`call` 本身安全不是可无条件把任意函数指针传进去。


## 怎么实现的

### 1. 编译器选静态型与运行时查实际特征

`x86_64/mod.rs` 用完整符号能力簇判断 `arch_number`，不是仅看到 AVX2 就放进 V4。`arch_number` 中先要求 AVX2 及一组特征；满足后再看 AVX‑512 的 F/BW/CD/DQ/VL/VNNI/BITALG/VPOPCNTDQ/VBMI 等，缺一项就另有逻辑选 V3，而非只测一个标志。AArch64 `Neon` 的文档及 `new_checked` 也要求 `neon`、`dotprod`、`fhm` 同时在编译条件下，与仅提到 Neon 带宽的简称不同。桌面平台、编译特性和微架构实现决定所有允许集合；页中不编造其他平台没给出的等级。

### 2. 为什么 x86 的热路径只需加载并分支

`get_or_set_architecture!` 加载 relaxed 原子值，0 时先调用 `resolve_architecture`。它探测一次、将结果 store。缓存之后普通 `dispatch` 只读 arch 值，分支到 V4、V3、Scalar 并实例化可信 witness。注释表述是至多一次检测加一次原子 load 与分支，并非严格排除竞争；初次并发可能多次检测，不能因此把不同版本的缓存简单相加或当分布式共享。`new_checked()` 重用同样编号条件；单独调用 `new_checked_uncached()` 是测试中强制再看实际的特别路径，产品热调用不默认每次遍历探测全部标志。

### 3. 统一算法不等于所有模式都动态路由

不同目标参数个数由 `Target`, `Target1`, `Target2`, `Target3` 等区分，函数展开主体只需要调用 `f.run(arch,...)` 或对于指针式亦调用对应 `FTarget`。同一种目标不必显式传硬件类型，实现内可又由 `A` 关联类型操作 `SIMDVector`。静态 `Current` 分支忽略运行时缓存，它把编译器已打开的指令作为比动态要求更早的选择结果；动态 dispatcher 则按 CPU 特点找更高实现。两条结果可不同，却都应在符合其前提的环境用同一语义测试，不以两者机器码完全相同证明等价。

### 4. 一个 `#[target_feature]` 不等于整条调用链已加速

`v3_features!` 给 `run_with*` 主体加目标特征。带特征的函数不能无条件被不兼容调用者内联；文档特别说明有一定大小的参数需经栈传递，会有准备工作。变参 `Target` 让跳转路径有机会避免一层包装，有效果仍取决于编译器和目标。带 `target_feature` 的标量语义函数与用向量 intrinsic 优化的算法是两件事，编译器可选自动向量化，但这里并未承诺每个 `f.run` 都会生成同样的指令。`target_feature` 允许安全使用特定指令，并不替代 `V3::new` 的调用前提。若一个普通包装没有这套条件，就不要只凭其函数带指令特征而报出可广泛调用。

### 5. `dispatch` 当下调用与预生成指针不是一样

`dispatch(Add,dst,src)` 每次函数调用走调度；要保存可复用的优化实现，可用 `Architecture::dispatch2` 返回带隐私函数指针的 `Dispatched2`。隐藏架构参数必须通过 `hide` 的尺寸为 0、对齐 1 断言以及后端的 CPU 前提，不能随意替代，否则不能把其 transmute 当通用 ABI 技巧。对可捕获的引用，函数指针接口受 `AddLifetime` 限制：参数至多一个非静态生命周期、生命周期互不重叠、不能返回借用。用更多 flex 保存短命参数会出错或不能表达，遇到不必缓存只需一次执行的简单路径。

### 6. 分层的测试不能把跳过当运行成功

`WIDE_TEST_MIN_ARCH=all` 用于要求某类硬件测试必须真运行，否则不支持当前加载机的测试会跳过；它不做人工仿造运行时 CPU 或改变产品 dispatcher。x86 测试可以强制 `ARCH_NUMBER` 到 V3、V4、Scalar 并清回未初始化，独立测试强制值，这要求编译包含对应入口和 CPU 真正支持；不要为了曝光覆盖率而向生产全局变量随意写。测试具体后端时要确认加载器允许所需指令。测试不崩溃不等于没运行过的解释器模拟版本正确，还需单独验证参考标量、掩码、读取和跨宽度转换。

### 7. 指令安全与语言借用安全是两条线

`V3::new`/unsafe helper 只解决当前 CPU 是否支持代码的指令要求。即使拿到正确的架构证明，输入切片仍不能越界，可写切片不能和另一引用别名，load/store 指针要初始化为合法元素。`SIMDVector::load_simd*` 本身列有 unsafe，传入由目标实例和调用契约共同保证。`to_array/from_array` 的 bitcast 靠表示类型和平台布局约束，不同数值表示的转换例如到有符号整型由 `cast_f32_to_f16` 一类语义转换提供，与位解释不同。调度只替你保证一种能力，不进行全部有效性检查。

### 8. 泛型函数和它的后端混合演练

设想要写 `fn apply<A: Architecture>(arch: A, ...)`：循环、遮罩边界与算术的组织可只写一次，实际类型由 A 的关联向量决定。对当前型可直接用 `apply(current(), ...)`；对动态路径需在支持的目标族里枚举实现，再派发至 `apply(V3::new(), ...)` 等。`V3::new()` 在这里不是告诉编译器“假装是 V3”，而是已经由前缀探测证明可调用。若把各后端都用自动向量化生成，就算指令集选择不同，算法文本也不一定含一个显式 intrinsic。因此同样的函数、掩码与余数处理要先在 Scalar 对拍，再看硬件执行；不能假定宽后端自然继承尾数。

### 9. 掩码与尾元素决定 SIMD 语义

`SIMDMask` 是逐 lane 的 boleans，可化成紧凑 `BitMask`，`SIMDMask::count` 是命中 lane 数而非所有输入元素、也不必是候选去重结果。x86 AVX2 掩码是有符号顶层位的 SIMD 寄存器，AVX512 的掩码则可是寄存器外面的位型，`SIMDVector::Mask` 协助抽象，而低层操作仍需相应架构实例。`keep_first` 保留前若干 lane，`get_unchecked` 超出 LANES 给 false 仍安全，不提供业务侧的长度报错；普通 `get` 则给 Option。对结果做水平求和和尾部置遮蔽，必须仍按 lane 对应计算，不能按掩码物理大小单推原数组长度。

## 一次操作里数据怎么变

先把分层落到一个确定输入。两数组各含三个浮点数，例如左是 `[1,1,1]`、右是 `[2,3,4]`，逐元素相加会得到 `[3,4,5]`。机器若选择一次四宽的计算，它只能直接填满三个入槽，余槽要与随后的存储范围区分；不能因最后也得到这三数就断言余槽参与了对外结果。真实算法还要设置遮罩或按小尾宽回退，以免读出未初始化的余槽。本例只是说明输出范围与机器宽度不是等号，与此工具中哪条数据路径专门处理尾块不是同一实例。

算法把常见向量加法提交给 `dispatch2(Add,dst,src)`。第一次运行时若 x86 缓存还是 0，先在带特征所需的后端解析微架构，把编号写进共享 atom，递归的后续调用对 V4 或 V3 取可信实例；它不会把一组参数任意送入任意向量类型。第二次缓存已写，调用读到 3 或 2，选对应后端的标记函数，传入同形状的可写数组和只读数组，最终在每一元素进行配对相加。普通编译路径可直接用静态 Current 选择宽度，也可能由编译器生成别的代码。同一份源码的编译结果和实际支持的范围是不同前提，需要分别测试；仅凭最后两数相加不能反推用了哪一种指令。

如果想一次准备、反复执行，则可用 `Architecture::dispatch2` 存下 `Dispatched2`。初始化会按已证实的架构选择实现，后续调用同一指针减少入口分派，函数内仍进行算术。并非任何 Rust 闭包都能这样保存：`AddLifetime` 限制非静态生命期至多一个、互不重叠、返回类型不能带借用。一次关心临时的加没有必要为了保存对象增加接口；若有返回借用或两个独立生命期，则应停止这种设计或转为即时 dispatch。这些情况说明，SIMD 支持不只是“有某个向量宽度”的一段布尔值。

## 关键取舍

统一 trait 让算法不写架构 `cfg` 散落各处，代价是关联类型与函数指针适配、特征控制和文档约束增加；类型证明减少手写错分支，但不能凭空证明 CPU 或数值索引合法。静态 Current 少运行时选择，但可执行平台仍有限定；动态 dispatch 会为更高级后端付出选择与调用代价。即时 dispatch 避免持有函数指针的复杂生命期与指针存储，持久指针能减少重复入口负担，却需要保留 `unsafe` 后端前提、固定参数个数与借用限制。测试强制架构常便于覆盖普通机器不能执行的路径，不保证当前机器能实际执行它，故仍要匹配实际平台。

## 边界与常见误解

- **不是 Current 表示检测到当前机器最高指令。** 它按编译目标的条件编译选型；`dispatch` 的运行时编号才按 CPU 探测选择。两者命名接近，不能互换，也不能宣称一次动态探测会把静态类型改变。
- **不是强调 Neon 就只能假定 Neon 是动态最高扩展。** 此快照的 AArch64 `Current` 检查 `neon`、`dotprod`、`fhm` 的编译条件，`Neon::new_checked` 也按这些条件判断；`dispatch*_no_features` 在该后端委托同序号 `dispatch*`。这不等于已提供像 x86 一样任意功能缺选的动态回退树。
- **不是 `new_checked` 返回 Some 就证明业务操作安全。** 它证明架构标记对应的所需能力；越界、错误指针或生命周期/别名等仍需各自检查，架构安全与内存安全不是同一条条件。
- **不是 `dispatch` 就动态生成全部特化机器码。** 本 crate 用编译期实例、带跨架构目标的函数和运行分支；源码中测试常量与特性支持决定实际路径，没有把一次 dispatch 说成运行时编译算法。机器码是否走相同实现需看反汇编，不靠此页猜。
- **不是用更高的一种向量宽度或不用 `_no_features` 就一定更快。** 架构特征可改善某些代码生成，也存在尾块、栈参数与调度代价。本页无实机 run 统计，不提供“V4 永远优于 V3”的曲线。

## 源码落点

| 位置 | 符号 | 实际用途 |
|---|---|---|
| `diskann-wide/src/lib.rs` | `Architecture`、`SIMDVector`、`SIMDMask`、`ARCH` | 公共抽象、关联掩码与静态架构 |
| `diskann-wide/src/arch/mod.rs` | `dispatch*`、`Target*`、`Dispatched*`、`run*` | 泛型算法和选定后端的入口 |
| `diskann-wide/src/arch/x86_64/mod.rs` | `ARCH_NUMBER`、`arch_number`、`impl_dispatch` | 完整功能簇检测、缓存与热路径 |
| `diskann-wide/src/arch/x86_64/v3/mod.rs` | `new_checked`、`new_checked_with`、`v3_features!` | 架构验证与带目标特征的后端任务 |
| `diskann-wide/src/arch/aarch64/mod.rs` | `Neon::new_checked`、`dispatch*` | 当前 Arm 编译条件及简化分派 |
| `diskann-wide/src/traits.rs` | `SIMDVector`、`SIMDMask` | 架构参数、掩码与 lane 操作 |

## 参考

- [DiskANN 源码](https://github.com/microsoft/DiskANN)：`diskann-wide` 的 trait、架构模块、dispatcher 以及测试基础设施；本页均以那里的实现为准。
- [Rust `target_feature`](https://doc.rust-lang.org/reference/attributes/codegen.html#the-target_feature-attribute)：编译与代码生成属性的背景，不替代本项目探测条件。
- [Rust 函数指针参考](https://doc.rust-lang.org/reference/types/function-pointer.html)：ABI 和函数指针的类型语义，不代替 `AddLifetime` 的项目限制。

## 与主核 / AI 的关系
<figure class="wiki-viz" data-viz="diskann-f80-resolve-sequence" data-kind="flow-chart" data-title="x86运行时分叉：未初始化才探测并缓存；热调用读值，再选有机器前提的实现"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f80-resolve-sequence.html" title="x86运行时分叉：未初始化才探测并缓存；热调用读值，再选有机器前提的实现" loading="lazy" style="width:100%;min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f80-backend-matrix" data-kind="matrix-grid" data-title="架构、已存指令能力与算法目标的组合：不同入口有不同保证，不是一份性能表"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f80-backend-matrix.html" title="架构、已存指令能力与算法目标的组合：不同入口有不同保证，不是一份性能表" loading="lazy" style="width:100%;min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f80-vector-lane" data-kind="struct-layout" data-title="SIMD向量与尾槽示意：四个槽的运行宽并不等于这次切片的有效元素数"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f80-vector-lane.html" title="SIMD向量与尾槽示意：四个槽的运行宽并不等于这次切片的有效元素数" loading="lazy" style="width:100%;min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>
