---
project: faiss
feature: simd-dispatch-cpu-detect
title: SIMD 分派与 CPU 特性检测：一份源码、多档内核、运行时选路
page_type: feature
schema_version: 2
refs:
  - path: faiss/utils/simd_levels.h
    symbols: [SIMDLevel, SIMDConfig, supported_simd_levels, auto_detect_simd_level, get_level, set_level, simd_width]
  - path: faiss/utils/simd_levels.cpp
    symbols: [SIMDConfig, auto_detect_simd_level, cpuid_count, xgetbv0, detect_x86_uarch_flags]
  - path: faiss/impl/simd_dispatch.h
    symbols: [with_selected_simd_levels, with_simd_level, get_simd_fallback, AVAILABLE_SIMD_LEVELS_BASE, with_simd_level_fallback]
  - path: faiss/utils/distances_dispatch.h
    symbols: [fvec_L2sqr_dispatch, fvec_inner_product_dispatch, fvec_L1_dispatch, AVAILABLE_SIMD_LEVELS_BASE_WITH_SVE]
  - path: faiss/IndexPQ.cpp
    symbols: [get_FlatCodesDistanceComputer, with_simd_level]
  - path: faiss/impl/pq_code_distance/PQDistanceComputer_impl.h
    symbols: [PQDistanceComputer, symmetric_dis, get_PQFlatCodesDistanceComputer]
---

# SIMD 分派与 CPU 特性检测：一份源码、多档内核、运行时选路

## 先讲个场景

你把同一个 faiss 二进制拷到两台机器上：一台是三年前的笔记本，只有 AVX2；另一台是新的 Sapphire Rapids 服务器，带 AVX-512 FP16 与 VPOPCNTDQ。你没有为它们编译两个版本，也没有在启动脚本里写任何架构判断，只是调了同一句 `index.search(n, x, k, distances, labels)`。结果两台机器都跑出了**逐位一致的距离值**，但服务器那台快了不止一倍。

这不是编译器帮你做了自动向量化——那段距离循环在源码里带一个模板参数 `SIMDLevel SL`，同一份模板会在多个翻译单元里被实例化成不同指令集的版本。真正决定走哪一档的，是程序启动时的一次 CPU 特性检测，加上每次调用入口处的一层模板分派。

更微妙的是三件事，第一次读这块代码的人几乎都会踩：第一，CPU 支持某一档**不等于**这一档会被选中，因为二进制里未必编进了对应的实现；第二，选档失败不是报错，而是沿着一条预定义的回退链一路退到标量实现，安静地慢下来；第三，有些档位还要看 `xgetbv0` 返回的操作系统寄存器状态，光看 CPUID 的位会误判。这一页按源码把「检测—选档—回退—实例化—数值一致性」这条链讲透。

## 一句话职责

`SIMDConfig` 在进程启动时用 CPUID/XGETBV 检测当前 CPU 与操作系统支持的指令集，把结果存进 `SIMDConfig::level` 与 `supported_simd_levels`；`with_selected_simd_levels` 把这个运行时等级当作编译期模板参数 `SIMDLevel SL` 注入回调，让同一份源码落到对应档位的实现上；不支持的档位沿 `get_simd_fallback` 定义的链逐档退到 `SIMDLevel::NONE`。三者和 `Available levels` 位掩码一起，构成「同一份源码在不同机器上自动走 AVX2/AVX512 或标量」的完整机制。

## 机制是什么

### 档位是一个枚举，不是一组布尔开关

`faiss/utils/simd_levels.h` 里的 `SIMDLevel` 枚举定义了所有可选档位：`NONE`、`AVX2`、`AVX512`、`AVX512_SPR`、`ARM_NEON`、`ARM_SVE`、`RISCV_RVV`，以及追加在末尾以保持既有枚举数值不变的 `AVX512_VPOPCNT`，最后一项 `COUNT` 只用于计数。`AVX512_SPR` 的注释写明它是 Sapphire Rapids 的完整特性集（VPOPCNT + BF16 + FP16 + VNNI），而 `AVX512_VPOPCNT` 只要求 AVX-512 核心加上 VPOPCNTDQ 与 BITALG——两个档位不是包含关系，而是「轻量子集」与「完整超集」并列。

把档位做成枚举而不是 `has_avx2`、`has_avx512f` 这样的布尔，带来两个直接好处：一是「当前选了哪一档」只有一个值，不需要在多个布尔之间解歧；二是它能作为模板非类型参数传给内核，让编译器把档位当成编译期常量，从而把指令选择提前到编译期。副作用是枚举值一旦发布就不能重排，所以 `AVX512_VPOPCNT` 被特意追加在末尾，注释写得很清楚。

### 位掩码把「函数有哪些实现」和「机器支持哪些档」分开

`faiss/impl/simd_dispatch.h` 定义了一组 `constexpr int` 掩码：`AVAILABLE_SIMD_LEVELS_NONE` 只有 `NONE`；`AVAILABLE_SIMD_LEVELS_AVX2_NEON` 在它之上加 `AVX2` 与 `ARM_NEON`；`AVAILABLE_SIMD_LEVELS_BASE` 再加 `AVX512` 与 `RISCV_RVV`；还有 `BASE_NO_AVX512`、`BASE_WITH_VPOPCNT`、`BASE_WITH_SPR`、`BASE_WITH_SVE` 几个变体，以及 `AVAILABLE_SIMD_LEVELS_ALL = -1`。

掩码的每一位由 `1 << int(SIMDLevel::XXX)` 生成，因此「某个函数实现了哪几档」是一个编译期常量表达式，可以直接传给模板。它和 `SIMDConfig::supported_simd_levels`（运行时检测出来的机器能力）是两个独立维度：前者是「这个二进制里有什么」，后者是「这台机器能吃什么」。真正选中某一档的前提是两者同时成立——这正是分派模板里 `if constexpr` 检查掩码、`switch` 检查运行时等级两道关卡的原因。

### 回退链是一张显式的有向图

`constexpr SIMDLevel get_simd_fallback(SIMDLevel level)` 用一张 switch 表写出回退目标：`AVX512_SPR → AVX512_VPOPCNT → AVX512 → AVX2 → NONE`；`ARM_SVE → ARM_NEON → NONE`；`AVX2`、`ARM_NEON`、`RISCV_RVV` 都直接落到 `NONE`。默认分支也返回 `NONE`。

这张表是整条机制里最容易被低估的部分。它决定了「AVX-512 机器上一个只有 AVX2 实现的函数怎么办」——答案不是报错，也不是停在 AVX-512 档用 AVX2 实现，而是先退到 AVX2 档再执行。两条信息被它编码进一行函数：档位之间有先后，且不同架构族的链互不交叉。

### 分派发生在循环外，不在每次距离计算处

`faiss/impl/simd_dispatch.h` 的注释用一段例子说明设计意图：`with_simd_level([&]<SIMDLevel level>() { for (...) distances[i] = fvec_L2sqr<level>(...); })`。回调是一个带 `SIMDLevel` 模板参数的泛型 lambda，分派只做一次，循环体在已经确定的档位上运行，没有「每次距离计算都判断 CPU」的开销。这是 faiss 能把「运行时选路」和「编译期 specialization」同时拿到的关键——代价是同一份源码要在多个翻译单元里重复实例化。

<figure class="wiki-viz" data-viz="faiss-simd-level-matrix" data-kind="matrix-grid" data-title="SIMD 档位、可用掩码与机器能力三维对照：哪一格才真正可执行"></figure>

## 数据结构长什么样

### `SIMDLevel` 枚举与静态/动态两种运行模式

`SIMDConfig` 的注释把两种构建模式讲得很清楚。开 `FAISS_ENABLE_DD`（Dynamic Dispatch）时，`SIMDConfig::level` 是运行时变量，构造期由 `auto_detect_simd_level()` 或环境变量决定；`supported_simd_levels` 是编译进去的档位集合加 `NONE`。静态模式下，`level` 就等于编译期确定的 `SINGLE_SIMD_LEVEL`，`set_level` 只允许设成同一个值。

`SINGLE_SIMD_LEVEL` 本身是按 `COMPILE_SIMD_*` 宏的优先级选出来的：`AVX512_SPR` > `AVX512_VPOPCNT` > `AVX512` > `AVX2` > `ARM_SVE` > `ARM_NEON` > `RISCV_RVV` > `NONE`。DD 模式下它退化成 `NONE` 或 ARM 上的 `ARM_NEON`，注释坦白说这是「迁移脚手架，不是永久 API」——老代码用它做无 SL 上下文的兜底，逐步迁移到显式 SL 分派。

### `SIMDConfig` 的字段与职责

| 字段/方法 | 形态 | 作用 |
|---|---|---|
| `level` | 静态 `SIMDLevel` | 当前选中的档位，DD 下可变 |
| `supported_simd_levels` | 静态 `uint64_t` 位掩码 | 本机+本二进制可用的档位集合 |
| `avx512_split` | 静态 `bool` | AMD Zen 4 上 512 位指令走 256 位数据通路，标记后 fast-scan 选 256 位内核 |
| `scalar_gather` | 静态 `bool` | Zen 3/4/5 上标量查表快于 gather，8 位 PQ 码距走标量路径 |
| `sq_avx512_4_accumulators` | 静态 `bool` | 同样 CPU 上大 d 的 SQ 内积循环用四累加器 |
| `auto_detect_simd_level()` | 静态方法 | 用 CPUID/XGETBV 检测档位 |
| `set_level()` / `get_level()` | 静态方法 | 覆盖与读取当前档位 |
| `get_dispatched_level()` | 静态方法 | 实际经过分派机制返回档位，用于验证 `get_level()` 是否生效 |

三个 bool 字段值得单独记：它们不是档位，而是「同一档位内部的微架构补丁」。档位回答「用 AVX2 还是 AVX512」，这些字段回答「这台 AVX512 机器其实更适合 256 位内核吗」。它们由 `detect_x86_uarch_flags()` 根据 CPU 家族号填好，并在 `distances_dispatch.h` 等处参与二次选择。

### CPU 特性检测读的三组寄存器位

`faiss/utils/simd_levels.cpp` 的 `auto_detect_simd_level()` 从 `detected_level = NONE` 起步，按架构分支检测。x86 路径先 `cpuid_count(1, 0, regs)`：ECX 第 28 位是 AVX，第 26/27 位必须同时是 XSAVE/OSXSAVE，再用 `xgetbv0() & 6 == 6` 确认操作系统真的开启了 YMM 状态保存。只有这三关都过，才继续 `cpuid_count(7, 0, regs)`。

第二组位在 leaf 7 subleaf 0：EBX 第 5 位是 AVX2、第 8 位是 BMI2（AVX2 档要求两者同时成立）；EBX 第 16 位是 AVX512F，配合 `xcr0 & 0xE0 == 0xE0` 的 OS 支持判断；再要求 EBX 的 28/31/17/30 位（CD/VL/DQ/BW）全中才认定 AVX512。ECX 第 11 位是 VNNI、第 14 位是 VPOPCNTDQ、第 12 位是 BITALG；EDX 第 23 位是 AVX512_FP16。SPR 档还要 `cpuid_count(7, 1, regs)` 读 EAX 第 5 位的 BF16，五者齐备才算。

ARM 路径简单得多：`ARM_NEON` 在 aarch64 上默认可用；`ARM_SVE` 再查 `has_sve()`。RISC-V 路径的注释直接说 `rv64gcv_zvfhmin` 是本二进制的最低运行要求，因此 RVV 不需要运行时检查。

### `Available levels` 掩码三兄弟的实际覆盖

| 掩码 | 含 NONE | 含 AVX2/NEON | 含 AVX512 | 含可选档 | 典型调用者 |
|---|---|---|---|---|---|
| `AVAILABLE_SIMD_LEVELS_AVX2_NEON` | 是 | 是 | 否 | 无 | `with_simd_level_256bit` |
| `AVAILABLE_SIMD_LEVELS_BASE` | 是 | 是 | 是 | 无（含 RVV） | `with_simd_level` |
| `BASE_NO_AVX512` | 是 | 是 | **否** | 无 | `distances_dispatch.h` 里没有 AVX512 实现的函数 |
| `BASE_WITH_SVE` | 是 | 是 | 是 | SVE | `fvec_L2sqr_dispatch` 等距离入口 |
| `BASE_WITH_VPOPCNT` | 是 | 是 | 是 | VPOPCNT | `with_simd_level_with_vpopcnt` |
| `BASE_WITH_SPR` | 是 | 是 | 是 | SPR | 需要完整 SPR 特性集的核 |

最容易读错的一行是「`with_simd_level()` 用 BASE，它不含可选档」。注释明说：调用点必须显式 opt-in，否则那个档位的特化根本不会被实例化。所以「CPU 支持 AVX512_SPR」与「某个用 `with_simd_level` 的函数能跑到 SPR 档」是两件事——后者要求该函数显式用 `with_selected_simd_levels<BASE_WITH_SPR>` 或对应包装。

### 距离族的分派入口长什么样

`faiss/utils/distances_dispatch.h` 里的公开距离函数（`fvec_L2sqr`、`fvec_inner_product` 等）在 `distances.cpp` 里是普通 extern 函数，函数体转调同名的 `_dispatch` 内联包装。`fvec_L2sqr_dispatch` 只有一句 `with_selected_simd_levels<AVAILABLE_SIMD_LEVELS_BASE_WITH_SVE>([&]<SIMDLevel SL>() { return fvec_L2sqr<SL>(x, y, d); })`。批量版 `fvec_L2sqr_batch_4_dispatch`、`fvec_inner_product_batch_4_dispatch` 同构，只是回调体换成分派到对应的 batch 模板。

这一层包装的存在理由是「内部调用者想内联」：头文件本身是私有头，注释明确写「不要放进公开 API 或用户代码」，内部模块 include 它之后直接调 `_dispatch` 变体，省掉一次 extern 函数调用。

<figure class="wiki-viz" data-viz="faiss-simd-dispatch-fork" data-kind="flow-chart" data-title="一次距离调用的分派判定链：从 SIMDConfig::level 到具体内核再到 NONE 回退"></figure>

## 怎么实现的

### 第一步：进程启动时做一次 CPU 检测并固定档位

`SIMDConfig` 有一个静态初始化器 `static SIMDConfig simd_config_initializer;`，注释写明「在加载时运行构造函数」。构造函数先看环境变量：DD 模式下读 `getenv("FAISS_SIMD_LEVEL")`，没有就调 `auto_detect_simd_level()`。这段代码支持依赖注入用于测试——构造函数的参数是 `const char** faiss_simd_level_env`，测试可以传自己的环境值而不污染进程环境。

环境变量走的是另一条校验路：先 `detect_x86_uarch_flags()`，再 `to_simd_level(env_var)` 把字符串转成枚举，然后**向下走回退链**，直到找到一个被编译进本二进制的档位：`while (((compiled >> static_cast<int>(level)) & 1) == 0) level = get_simd_fallback(level);`。如果绕了一圈发现档位被改了，会往 stderr 打印一条「FAISS_SIMD_LEVEL=xxx is not compiled into this build, using yyy instead」。最后把 `supported_simd_levels` 设为只有选中档位加 `NONE`——**强制档位会让其他档位在本进程内不可用**。

### 第二步：CPUID 与 XGETBV 联手判定 OS 是否保存向量寄存器

`auto_detect_simd_level()` 里 AVX 判定要同时满足三个条件：CPUID leaf 1 的 ECX bit 28 置位（CPU 支持 AVX）、bit 26 与 bit 27 都置位（XSAVE 与 OSXSAVE）、`xgetbv0() & 6 == 6`（XCR0 的 SSE 与 YMM 位都被操作系统开启）。缺任何一条都直接停在 `NONE`，后续 AVX512 判定根本不会进入。这不是多余的谨慎：早期操作系统在上下文切换时不保存 YMM 寄存器，此时用 AVX 指令会静默破坏其他进程的数据。

AVX512 档同样有 OS 关卡：`bool os_supports_avx512 = (xcr0 & 0xE0) == 0xE0;` 要求 opmask、ZMM_Hi256、Hi16_ZMM 三组状态都被保存。再加上 `has_bmi2` 这个前置条件（AVX2/AVX512 翻译单元都用 `-mbmi2` 编译），才进到子特性检查。把「CPU 声称支持」和「操作系统能用」分开判，是这段检测代码最有工程价值的部分。

### 第三步：`with_selected_simd_levels` 把运行时等级变成编译期参数

这是整个机制的核心模板，有两个分支。DD 分支对 `SIMDConfig::level` 做 `switch`，按从高到低的顺序检查每个档位，而且每个 case 都包在对应的 `#ifdef COMPILE_SIMD_XXX` 里——没有编进来的档位连 case 都不存在。每个 case 内还有一层 `if constexpr (available_levels & (1 << int(SIMDLevel::XXX)))`，函数没实现这一档就直接 `[[fallthrough]]` 往下走。静态分支没有 switch，改成 `dispatch_with_fallback<available_levels, SINGLE_SIMD_LEVEL>`，用编译期递归沿 `get_simd_fallback` 找第一个落在掩码里的档位。

两层检查缺一不可：`#ifdef` 保证二进制里有这份代码，`if constexpr` 保证当前函数写了这份实现。只做前者会在调用未实现的特化时链接失败，只做后者会在运行时跳到不存在的 case。最终两路都落到 `action.template operator()<SIMDLevel::NONE>()` 作为终点。

### 第四步：回退模板把「失败」翻译成「降档重试」

`dispatch_with_fallback<available_levels, current_level>` 用 `if constexpr` 递归：当前档位在掩码里就直接 `action<current_level>()`；不在且当前档位不是 `NONE`，就用 `get_simd_fallback(current_level)` 作为下一层参数递归；到 `NONE` 时无条件执行。整个过程都是编译期展开，运行时只剩一次直接调用，没有递归开销。

`dispatch_simd_level_or_lower` 是它的「可拒绝」变体，给会返回空指针的工厂用：`if (auto result = action<current_level>()) return result;` 只有拿到非空结果才停，否则继续降档。`with_simd_level_fallback` 把两者串起来——先由 `with_selected_simd_levels` 选出当前档，再允许工厂在这一档返回空、继续往下试。注释举的例子是「AVX-512 要求 `d % 16 == 0`」：维度不满足时这家工厂拒绝这一档，自动退到 AVX2 而不是报错。

### 第五步：包装函数按函数族选掩码

`with_simd_level` 固定用 `AVAILABLE_SIMD_LEVELS_BASE`，`with_simd_level_256bit` 固定用 `AVAILABLE_SIMD_LEVELS_AVX2_NEON`，`with_simd_level_with_sve` 加 SVE，`with_simd_level_with_vpopcnt` 加 VPOPCNT。调用方不能自己传掩码给前四个包装——要传就得直接调 `with_selected_simd_levels<掩码>`。这个限制是有意的：它把「哪些档位可用」的决定权收拢在少数几个名字里，避免每个调用点各写各的掩码导致行为漂移。

`simd256_level_selector` 与 `simd512_level_selector` 处理另一类降档：256 位 SIMD 类型（`simd16uint16`、`simd32uint8`）没有 AVX512 特化，所以把 `AVX512`/`AVX512_VPOPCNT`/`AVX512_SPR` 统一映射到 `AVX2`，把 `ARM_SVE` 映射到 `ARM_NEON`，把 `RISCV_RVV` 映射到 `NONE`；512 位类型则把 SPR/VPOPCNT 映射回普通 `AVX512`。`simd_width<SL>()` 进一步给出各档的 float32 通道数：AVX512 系是 16，AVX2/NEON 是 8，`NONE` 是 1——SVE 与 RVV 因为宽度可变，显式 `static_assert` 禁止调用。

### 第六步：距离族把档位注入模板化的内核

`IndexPQ::get_FlatCodesDistanceComputer()` 的实现是 `return with_simd_level([&]<SIMDLevel SL>() { return pq_code_distance::get_PQFlatCodesDistanceComputer<SL>(*this); });`。工厂 `get_PQFlatCodesDistanceComputer<SL>` 再按 `nbits` 分三路：8 位且 `use_scalar_8bit_kernel<SL>(M)` 成立时走标量 8 位核，否则走 `PQCodeDistance<PQDecoder8, SL>`；16 位走 `PQDecoder16`；其余走 `PQDecoderGeneric`。这里能看到「档位」与「微架构补丁」的叠加：SL 决定向量宽度，`scalar_gather` 那个 bool 决定 8 位码是否放弃 gather 改用标量查表。

`PQDistanceComputer` 的 `set_query` 把查询向量交给 `pq.compute_distance_table` 或 `pq.compute_inner_prod_table` 生成预计算表，`distance_to_code` 只调 `PQCodeDist::distance_single_code(pq.M, pq.nbits, precomputed_table.data(), code)`。分派结果是一个**对象类型**，不是一次函数调用：上层拿到 `FlatCodesDistanceComputer*` 后，后续每次 `distance_to_code` 都是对具体 SL 特化的虚调用，档位信息已经固化在对象里。

### 第七步：`symmetric_dis` 走的是另一张表

`PQDistanceComputer::symmetric_dis(i, j)` 不查 `precomputed_table`（那是「查询到子中心」的表，不适用于两条库码之间），而是要求 `pq.sdc_table.size() == pq.ksub * pq.ksub * pq.M`，否则 `FAISS_THROW_IF_NOT(sdc)` 直接抛异常。它用 `PQDecoder codei/codej` 逐段解码两个码，累加 `sdci[codei.decode() + (codej.decode() << codei.nbits)]`，并把表指针推进 `1 << (2 * nbits)`。

这解释了一个常被忽略的事实：图索引建图时要算「两条库向量之间的距离」，用的是 `symmetric_dis` 这条路；查询时算「查询与库向量距离」，用的是 `distance_to_code` 那条路。两条路都要经过 SIMD 分派，但查的表不同、前置条件不同。一个索引若没有预计算 SDC 表，图构建会在这里抛异常，而搜索不受影响。

### 第八步：环境变量与运行时覆盖的边界

DD 模式下 `SIMDConfig::set_level(l)` 只检查 `is_simd_level_available(l)`，通过了就直接改 `level`。由于强制环境变量会把 `supported_simd_levels` 收窄到单档加 `NONE`，用环境变量固定档位后 `set_level` 基本只能设回同一档或 `NONE`。`get_dispatched_level()` 则实际跑一次分派机制返回档位，文档说它「用于验证 `get_level()` 是否生效」——两者不一致就说明分派链上还有一层掩码把当前档过滤掉了。

### 第九步：静态构建下没有运行时选择

不开 `FAISS_ENABLE_DD` 时，`with_selected_simd_levels` 的 switch 分支整个不存在，走 `dispatch_with_fallback<available_levels, SINGLE_SIMD_LEVEL>`。`SINGLE_SIMD_LEVEL` 是编译期常量，由 `COMPILE_SIMD_*` 宏的优先级决定；同一条回退链现在在编译期走完。这意味着同一个源码在静态构建下也可能「降档」——例如编了 AVX512_SPR 但某个函数只有 AVX2 实现，编译期递归会选到 AVX2。运行时 `SIMDConfig::level` 仍然是那个常量，但真正执行的内核档位可能更低。

### 第十步：把「分派」与「数值正确」解耦

所有档位共享同一个数学定义：`fvec_L2sqr<SL>` 的 AVX2 版用 8 个 lanes 累加，AVX512 版用 16 个，标量版用 1 个；结果都是平方欧氏距离。累加顺序不同会带来浮点舍入的末位差异，faiss 的约定是「数值一致到可接受精度」，而不是逐位相同。所以 `state-diff` 图里两条路径的柱状高度几乎一样，差异只在最末几位——这正是「分派对正确性透明」的真实含义，不要把它读成「逐位完全相同」。

### 第十一步：`compiled_simd_levels` 必须与分派 case 镜像

`faiss/utils/simd_levels.cpp` 里 `compiled_simd_levels()` 用一组 `#ifdef COMPILE_SIMD_XXX` 逐位构造掩码，注释写着「必须与 `with_selected_simd_levels` 里的 case 标签镜像」。它不只是为静态模式服务——即使在 DD 模式，强制环境变量那条路也靠它判断「请求的档位是否编进了本二进制」。注释解释静态构建会为**每个**编了源码的档位定义宏，而不只是 `SINGLE_SIMD_LEVEL`，所以这个函数在两种模式下都返回正确的集合，而不是单一档位。这条镜像约束是维护时最易踩的坑：给分派器加一个新档位的 case，却忘了在 `compiled_simd_levels` 里加对应的 `#ifdef`，强制该档位时就会被误判成「没编进去」而回退。

### 第十二步：微架构标记用原始 cpuid 读厂商字符串

`detect_x86_uarch_flags()` 在任何指令集编译等级下都能安全运行，因为它只用原始 `cpuid`。先 `cpuid_count(0, 0, regs)` 读厂商字符串——判断 `regs[1] == 0x68747541u`（"Auth"）、`regs[3] == 0x69746e65u`（"enti"）、`regs[2] == 0x444d4163u`（"cAMD"）三者同时成立来识别 AuthenticAMD。再 `cpuid_count(1, 0, regs)` 读 EAX 的 base family 与 extended family，算出 display family。Zen 4（family 0x19）把 AVX512 拆成两条 256 位通路，于是 `avx512_split = is_amd && display_family == 0x19u`；Zen 5（family 0x1A）有原生 512 位通路，被显式排除。`scalar_gather` 在 Milan、Bergamo(0x19)、Turin(0x1A) 上实测标量查表更快，于是对 0x19/0x1A 置位；`sq_avx512_4_accumulators` 直接赋成 `scalar_gather`。三个标记都来自实测而非推断，注释把测试机型号写进代码，这类信息对后来调参的人价值极高。

### 第十三步：字符串与枚举的双向映射

`to_string(SIMDLevel)` 用一个穷举 switch 把每个枚举值转成大写字符串，`COUNT` 与非法值抛 `FaissException("Invalid SIMDLevel")`。`to_simd_level(const std::string&)` 做反向解析，供环境变量路径使用——`FAISS_SIMD_LEVEL` 必须是 "AVX512_SPR"、"AVX2" 这类精确字符串，写成小写 "avx2" 会解析失败。这也解释了上一节为什么强调环境变量要在进程启动前设好：解析发生在 `SIMDConfig` 构造期，而构造期由静态初始化器在库加载时就跑完了。

### 第十四步：`get_dispatched_level` 实际跑一次分派来自检

`SIMDConfig::get_dispatched_level()` 的实现是 `with_selected_simd_levels<AVAILABLE_SIMD_LEVELS_ALL>([&]<SIMDLevel SL>() { return get_dispatched_level_impl<SL>(); })`，`get_dispatched_level_impl<Level>` 直接返回模板参数 Level。它用 `ALL = -1` 掩码把当前运行时等级走一遍完整分派链，返回真正会被执行的档位。文档把它定位成「验证 `get_level()` 是否生效」的工具：DD 模式下 `get_level()` 可能因掩码过滤而在实际调用里落到更低档，两者不一致就说明有函数把当前档排除在外。静态模式下它直接 `return get_level()`，因为没有运行时分派可跑。

### 第十五步：公开 API 与内联分派入口的分层

`faiss/utils/distances_dispatch.h` 的注释把这一层的分工写得很清楚：公开距离函数（`fvec_L2sqr`、`fvec_inner_product` 等）在 `distances.cpp` 里是普通 extern 函数，函数体转调同名 `_dispatch` 内联包装；内部热点模块 include 这个私有头后直接调 `_dispatch` 变体，省掉一次函数调用。`fvec_L1_dispatch`、`fvec_norm_L2sqr_dispatch`、`fvec_L2sqr_dispatch`、`fvec_inner_product_dispatch` 都用 `AVAILABLE_SIMD_LEVELS_BASE_WITH_SVE`；而同一头文件后半部分的几个函数用 `BASE_NO_AVX512`——因为它们没有 AVX512 特化，若错误地包含 AVX512 档，分派器会把 AVX512 机器降回 AVX2。文件末尾还有一个 `dsub2_mask`，按子维度把掩码进一步收窄。同一套距离库里不同函数挑不同掩码，正是「可选档 opt-in」纪律的落地：掩码不是全局配置，而是这个函数实现集合的编译期描述。

### 第十六步：三条容易踩的维护纪律

把前面十几步收束成维护层面的三条规则。第一，新增一个 `SIMDLevel` 枚举值时，必须同时做四件事：在 `to_string` / `to_simd_level` 里加映射、在 `get_simd_fallback` 里定回退目标、在 `compiled_simd_levels` 里加编译检测、在需要的分派包装里 opt-in 掩码——漏任何一处都会让该档「检测到了却走不到」。第二，给某个距离函数写新特化时，要确认它所在的翻译单元真的用对应 `-m` 标志编译（`FAISS_SIMD_TU(AVX512)` 这类宏就是干这个的），否则 `if constexpr` 认为档位可用、链接期却没有符号。第三，改累加顺序（例如把 8 个 lanes 换成 4 个累加器）必须同步更新跨档数值一致性测试，否则「分派对正确性透明」这条契约会被悄悄破坏。faiss 把这套纪律写进注释和常量，而不是靠人记住——这正是这份机制能跨 11 年架构演进仍保持可用的原因。

<figure class="wiki-viz" data-viz="faiss-simd-path-consistency" data-kind="state-diff" data-title="同一距离函数在 AVX512 与 NONE 两条路径上的结果对照：数值一致、只差通道数与吞吐"></figure>

## 一次操作里数据怎么变

拿一台 AVX2 机器上的 `IndexPQ`（`d = 128`、`M = 8`、`nbits = 8`），看一次 `search` 从进程加载到结果返回经过哪些与分派相关的状态。

| 步 | 动作 | `SIMDConfig::level` | 参与选择的掩码 | 实际内核 |
|---|---|---|---|---|
| 0 | 动态库加载 | `NONE` 初值 | — | 尚未分派 |
| 1 | 静态初始化器构造 `SIMDConfig` | `AVX2` | `supported_simd_levels` 写入 AVX2 与 NONE | — |
| 2 | 构造 `IndexPQ`，`train` 出码本 | `AVX2` | — | k-means 内部也用 `with_simd_level` |
| 3 | `search` 调 `get_FlatCodesDistanceComputer()` | `AVX2` | `AVAILABLE_SIMD_LEVELS_BASE` | 选 AVX2 工厂 |
| 4 | 工厂按 `nbits=8` 选解码器 | `AVX2` | `scalar_gather` 微架构 bool | `PQCodeDistance<PQDecoder8, AVX2>` 或标量 8 位核 |
| 5 | `set_query(q)` 生成距离表 | `AVX2` | — | `compute_distance_table<AVX2>` |
| 6 | 扫全库逐码算距 | `AVX2` | — | `distance_single_code<AVX2>` 复用一张表 |
| 7 | 图索引若调 `symmetric_dis` | `AVX2` | `sdc_table` 是否非空 | SDC 查表核或未实现则抛异常 |

第 1 步是关键：档位在**进程加载期**就固定了，之后每次 `search` 不再重新检测 CPU。环境变量 `FAISS_SIMD_LEVEL` 若在第 0 步之后才被设置，对 `SIMDConfig` 的构造已经无效——所以要强制档位必须在进程启动前设好。

第 3、4 步说明「选档」和「选核」是两次决定：模板分派只把你送到 AVX2 这一档，档内还有 `nbits` 分支和微架构 bool 的二次选择。第 5 步的距离表只在 `set_query` 时算一次，第 6 步扫全库只查表——SIMD 的收益主要落在第 6 步，而第 5 步的表本身也是按档生成的。换句话说，档位一旦在加载期定下，后面每一步都只是把它往下游传递，不会重新检测，也不会在中途换档。

### 强制档位失败时的实际走向

若在第 0 步设 `FAISS_SIMD_LEVEL=AVX512_SPR` 但二进制没编 SPR：`compiled_simd_levels()` 的掩码里没有该位，`while` 循环沿回退链走到 `AVX512_VPOPCNT`，再看有没有编；没有就继续到 `AVX512`、`AVX2`，直到命中。stderr 会打印替代关系，`supported_simd_levels` 被收窄到命中档加 `NONE`。之后所有 `with_simd_level` 调用都只能走命中档，即便机器本身支持更高档——**强制是「上限锁死」而不是「能用就用」**。

### 构造失败时的兜底

如果 `auto_detect_simd_level()` 因为 CPU 太老或 OS 没开 YMM 状态而返回 `NONE`，`SIMDConfig::level` 就是 `NONE`。所有 `with_selected_simd_levels` 的 switch 落到 default：`action<NONE>()`。此时同一份源码走标量模板实例化，`simd_width<NONE>() == 1`，每条距离循环一次只处理一个 float。正确性不变，吞吐显著下降——这是设计里刻意保留的最低保障。

## 关键取舍

### 取舍一：模板档位 + 运行时分派，而不是运行时分支

另一种做法是在距离循环里写 `if (has_avx512f) ... else if (has_avx2) ...`。faiss 选了模板实例化，好处是循环体内没有分支、编译器能把档位当常量展开、向量宽度在编译期确定；代价是同一份源码要编多份，`COMPILE_SIMD_*` 宏与 per-ISA 翻译单元都要维护，二进制体积变大。**用二进制体积和构建复杂度换运行期零分支开销**。

### 取舍二：回退而不是报错

档位不匹配时 `with_selected_simd_levels` 静默降档，只在强制环境变量那条路打印一行 stderr。这让同一个二进制可以在任何机器上跑，包括十年前的标量机器；代价是「性能悄悄退化」很难被发现——需要主动调 `get_dispatched_level()` 对比 `get_level()` 才能察觉。**用可观测性换可移植性**，这也是为什么文档专门提供 `get_dispatched_level()` 做验证。

### 取舍三：枚举档位 vs 微架构 bool 双层

`avx512_split`、`scalar_gather`、`sq_avx512_4_accumulators` 三个 bool 把「同一指令集内部的性能微调」从档位里剥出来。好处是档位数量不会因微架构差异爆炸；代价是选核逻辑分散到多个调用点，读一个函数要同时看 SL 模板参数和这几个 bool 才能确定走哪条路。**用概念清晰换局部可读性**。

### 取舍四：公开 API 是 extern 函数，分派头是私有的

`distances.h` 里的 `fvec_L2sqr` 是普通函数，定义在 `distances.cpp`，函数体调 `_dispatch` 包装；`distances_dispatch.h` 明确标注「私有头，不要放进公开 API 或用户代码」。这样 ABI 稳定、外部调用者不需要看到模板，内部热点可以内联。**用一层薄转发换 ABI 稳定性与内部性能兼得**。

### 取舍五：静态构建保留但标注为脚手架

`SINGLE_SIMD_LEVEL` 在静态模式下是编译期常量，在 DD 模式下降为 `NONE`/`ARM_NEON`，注释直接称它是迁移脚手架。保留它是为了兼容还没改成显式 SL 分派的老代码；代价是这类代码在 DD 构建下永远跑标量。**用兼容性换一致性**，直到迁移完成。

## 边界与常见误解

**误解一：以为 CPU 支持 AVX512 就一定会走 AVX512 档。** 还要过两关：本二进制编进了该档（`COMPILE_SIMD_AVX512` 且 case 存在），且调用的函数用 `with_selected_simd_levels<掩码>` 把该档包含在掩码里。`with_simd_level` 用 BASE 确实含 AVX512，但 `AVX512_SPR`/`AVX512_VPOPCNT` 是可选档，必须显式 opt-in。

**误解二：以为 `set_level()` 能把档位调到任意支持的值。** 它只检查 `is_simd_level_available(l)`。用环境变量强制档位后，`supported_simd_levels` 被收窄到单档加 `NONE`，此时 `set_level` 到别的档会抛 `SIMDConfig::set_level: level xxx is not available`。

**误解三：以为 AVX 检测只看 CPUID。** 必须同时满足 ECX bit 28、XSAVE+OSXSAVE 两位、`xgetbv0() & 6 == 6` 三关；AVX512 还要 `xcr0 & 0xE0 == 0xE0`。缺 OS 支持时即便 CPUID 声称支持，档位也停在更低一档。

**误解四：以为回退链是运行时 if-else。** `get_simd_fallback` 是 `constexpr` 函数，`dispatch_with_fallback` 用 `if constexpr` 递归，整条链在编译期展开。运行时只看到一次对最终档位模板的调用，没有逐层判断的开销。

**误解五：以为 `symmetric_dis` 和 `distance_to_code` 查同一张表。** 前者查 `pq.sdc_table`（两条库码之间），后者查 `precomputed_table`（查询到子中心）。`PQDistanceComputer::symmetric_dis` 在 `sdc` 为空时抛异常，而 `distance_to_code` 正常工作。图索引建图走前者，查询走后者。

**误解六：以为各档结果逐位相同。** 累加顺序不同导致浮点末位舍入差异，faiss 保证的是数值等价而非逐位一致。写测试时不要用 `==` 比较跨档距离，应有容差。

**误解七：以为静态构建没有降档。** 静态模式下 `dispatch_with_fallback` 沿 `SINGLE_SIMD_LEVEL` 的回退链在编译期选档，函数若没实现最高档仍会落到低档；只是这件事发生在编译时而非运行时。

**误解八：以为 `simd_width<ARM_SVE>()` 能拿到一个数字。** SVE 是变宽（128–2048 位），`simd_width` 对它和 `RISCV_RVV` 都有 `static_assert` 直接禁止调用，强行使用会编译失败。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/utils/simd_levels.h` | `SIMDLevel` | 档位枚举，含末尾追加的 `AVX512_VPOPCNT` |
| `faiss/utils/simd_levels.h` | `SIMDConfig` | 运行时等级、可用掩码、三个微架构 bool 与检测/覆盖方法 |
| `faiss/utils/simd_levels.cpp` | `auto_detect_simd_level` | CPUID/XGETBV 检测的 x86/ARM/RISC-V 分架构实现 |
| `faiss/utils/simd_levels.cpp` | `detect_x86_uarch_flags` | 填 `avx512_split` / `scalar_gather` 等微架构标记 |
| `faiss/impl/simd_dispatch.h` | `get_simd_fallback` | 各架构的降档链 switch 表 |
| `faiss/impl/simd_dispatch.h` | `with_selected_simd_levels` | 运行时等级 → 编译期模板参数的核心分派器 |
| `faiss/impl/simd_dispatch.h` | `with_simd_level_fallback` | 允许工厂返回空并继续降档的变体 |
| `faiss/utils/distances_dispatch.h` | `fvec_L2sqr_dispatch` | 公开距离函数的私有内联分派入口 |
| `faiss/IndexPQ.cpp` | `get_FlatCodesDistanceComputer` | 用 `with_simd_level` 注入 SL 的典型调用点 |
| `faiss/impl/pq_code_distance/PQDistanceComputer_impl.h` | `PQDistanceComputer` | 分派后被实例化的具体距离计算机，含两条查表路径 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`simd_levels.h`、`simd_dispatch.h`、`distances_dispatch.h` 的出处，本页所有符号的来源。
- [SIMDLevel 与动态分派设计说明（faiss PR #4209 讨论）](https://github.com/facebookresearch/faiss/pull/4209)：档位枚举、可选档 opt-in 与 DD 构建的由来。
- [Intel Intrinsics Guide](https://www.intel.com/content/www/us/en/docs/intrinsics-guide/index.html)：AVX2/AVX-512/VPOPCNTDQ 指令与 CPUID 位含义的权威参考。
- [ARM NEON 与 SVE 官方文档](https://developer.arm.com/Architectures/Neon)：NEON/SVE 的向量宽度与特性检测说明。

## 与主核 / AI 的关系

主核对向量距离的实现同样要做架构适配，但通常把「选哪条实现」交给编译期开关或运行时函数指针表。对照这一页，五条工程启示：

1. **档位要显式，不要藏在布尔堆里。** faiss 用单一 `SIMDLevel` 枚举加一张 `get_simd_fallback` 表表达「档位之间有先后」，比散落的布尔开关更容易推理。给 agent 设计可替换实现时，优先给出排序明确的能力等级，而不是散落的开关。

2. **把「机器能力」与「本二进制能力」分开。** `supported_simd_levels` 与 `Available levels` 掩码是两个维度，选档要求两者同时成立。少一个维度就会在「CPU 支持但代码没编进去」时崩溃，或在「代码有但 CPU 不支持」时非法指令。

3. **失败要降档，但降级必须可观测。** 回退链保证老机器能跑，代价是性能悄悄掉下去；`get_dispatched_level()` 就是为此留的自检钩子。任何「自动选择」机制都该配对一个「实际选了什么」的查询接口。

4. **分派放在循环外。** `with_simd_level` 的泛型 lambda 只调一次，循环体在固定档位上跑。把判断挪进最内层循环是常见性能事故，agent 生成热点代码时应把策略选择提到循环外。

5. **正确性语义要写清楚。** 「两条路径数值一致」和「逐位相同」是两件事，浮点累加顺序决定了后者不成立。在接口契约里写明容差要求，比让调用方自己猜要安全得多。
