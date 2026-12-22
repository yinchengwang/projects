---
project: usearch
feature: cross-isa-same-source
title: 跨指令集的同一份源码：一份流程，多个目标编译域
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [invoke_under_target_, invoke_scores_, scores_loop_, bf16_haswell_quads_kit_t, bf16_skylake_quads_kit_t, bf16_serial_quads_kit_t, u32_skylake_visits_hash_set_kit_t, a_quads_kit, distances_of_]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [quads_kit_t, score_step_loop, invoke_under_target_, exp2_loop_]
  - path: include/usearch/utilities/types.hpp
    symbols: [quad_lanes_k, highest_kit]
  - path: src/dense_kits.hpp
    symbols: [quads_kit_of]
  - path: src/dense/ram_variants_intel_skylake.cpp
    symbols: [dense_class_tables]
  - path: src/CMakeLists.txt
    symbols: [usearch_cpu_class, usearch_variants]
---

## 先讲个场景

同一套服务要跑在三代 Intel 机器上：Haswell 只有 AVX2，Skylake 多了 AVX-512，Ice Lake 再带 VNNI。若给每代各写一份“加载向量的一步、累加、处理尾块、定型并换算成距离”的循环，那么任何一处数值修正都要改三四遍，三份实现还会慢慢漂移，最后很难确认线上某一台机器到底走的哪份逻辑。如果改用一个运行期的条件分支去挑指令，又会把判断塞进最热的循环里，编译器也无法把每代内核内联成一段紧凑的机器码。

USearch 的做法是流程只写一份：`ram_metric.hpp` 里的 `invoke_scores_` 写“先加载一步、再累加、尾块怎么补、最后怎么定型”，而每一步实际调用哪个函数由 kit 类型决定；每个指令集代际对应一个 kit、一个目标编译域，编译器根据函数级属性决定这份源码在哪种指令集下生成机器码。对读者而言，真正要弄明白的是三件事：条件编译宏管的是什么，能力位约束管的是什么，代码生成的目标属性又管的是什么。

<figure class="wiki-viz" data-viz="usearch-f44-target-layers" data-kind="arch-layers" data-title="流程源码、目标域入口与变体单元的三层关系"></figure>

<figure class="wiki-viz" data-viz="usearch-f44-target-matrix" data-kind="matrix-grid" data-title="能力位、编译目标与重载打开条件的对应矩阵"></figure>

## 一句话职责

`ram_metric.hpp` 只有一个 `invoke_scores_` 写完全部算术编排；每个 kit 类型声明自己用的是哪代指令；`invoke_under_target_` 的每个重载用能力位相等选中自己，并把转发体包在相应 `target` 属性里，让 `invoke_scores_` 及其调用的 NumKong 内核在同一个指令域里内联。`#if NUMKONG_TARGET_*` 只决定哪些重载存在，不决定单条指令。

## 机制是什么

### 条件编译只决定“哪些目标存在”

`ram_metric.hpp` 里确有 `#if NUMKONG_TARGET_HASWELL`、`#if NUMKONG_TARGET_SKYLAKE` 等宏，但它们管的是 kit 是否完整、重载是否注册：宏关闭时，一个档位的 kit 退化为只带 `capability_k` 与 `compiled_k = false` 的桩，`invoke_under_target_` 的对应重载整块不写，`highest_kit` 据此把它跳过。宏由 NumKong 头文件按编译时的目标参数定义；它不开时，对应域连一个函数都不存在，谈“指令没启用”已经无从谈起。

### kit 是域的说明书

每个 kit 是标题下的一组常量：`capability_k`、`init_accumulator`、`update_accumulator`、`load_step`、`load_tail`、`reduce_accumulators`、`angular_from_dot`、`euclidean_from_dot`、`compute_norms`、`step_dimensions`。`bf16_haswell_quads_kit_t` 用 `nk_cap_haswell_k` 和 `..._haswell` 系的函数，一步 16 维；`bf16_skylake_quads_kit_t` 用 `nk_cap_skylake_k`，一步 32 维。编排代码引用的是这些成员名，不出现 `_mm256_`、`_mm512_` 等内建函数。

### 一处重载，一行约束

`invoke_under_target_` 的定义长这样：`requires(kit_::capability_k == nk_cap_haswell_k)` 的重载被 `#pragma clang attribute push(__attribute__((target("avx2,f16c,fma,bmi,bmi2"))))` 或 `#pragma GCC push_options` 与 `#pragma GCC target("avx2", "f16c", "fma", "bmi", "bmi2")` 包住，随后 `#pragma pop` 复位。调用 `invoke_under_target_<scores_loop_<N>, kit_>` 时，模板实参一给定，能力位就是常量，恰好一个重载参与重载决议。没有运行期的 if、没有函数指针表。

### 特例：自带域的非模板内核

并非所有机器码都走重载这条路。`u32_skylake_visits_hash_set_kit_t::locate_slot` 是一个普通静态成员函数，函数体前直接 `push` AVX-512F 的 target，函数内手写 `_mm512_cmpeq_epi32_mask` 等指令，函数结束后立刻 `pop`。注释写明它自带指令集，任何单元无论编译选项都能编它。`ram_index.hpp` 的 `tiles_scorer::score`、`exp2_loop_` 也都经由 `invoke_under_target_` 进入；模板域入口与这些带属性的具名函数是同一原则的两种写法。

<figure class="wiki-viz" data-viz="usearch-f44-inline-fallback" data-kind="flow-chart" data-title="域内内联与退化跨域调用两条路线"></figure>

### 为什么不用 intrinsics 宏分叉

NumKong 与 ForkUnion 各自维护了同一代的实现，USearch 的 kit 只是把它们按代际重新打包。真正变量化的是两件事：场里用哪组函数、哪个域里生成代码。模板参数携带能力位，目标属性携带指令集合，两者在编译期对齐；若按 `_mm256`、`_mm512` 分叉，每代每操作都要一个 `#if`，循环体本身会变成宏拼贴。

## 数据结构长什么样

内存里没有为“指令集”另建的结构。所有编译期事实都落在 kit 的静态常量与函数指针常量上：`capability_k` 是 `nk_capability_t` 枚举值，`step_dimensions` 是 `std::size_t`，`update_accumulator` 等是 `constexpr auto` 指向的 NumKong 函数，`accumulator_t`、`step_vec_t`、`finalized_vec_t` 等类型别名决定栈上向量宽度。kit 本身永不实例化，只是模板实参的载体。编译域并非常量成员：它只存在于函数属性中，不进入普通存储。

`invoke_under_target_` 的每个重载签名相同：`template <typename loop_type_, typename kit_, typename... arguments_types_> auto invoke_under_target_(arguments_types_&&...) noexcept;`，靠 `requires` 互相排斥。`requires` 只读 `kit_::capability_k`，因此重载决议纯编译期。编译后每个调用点只剩一条直接调用指令；同一模板在不同 kit 下各不相同，不会合并。另一个类型 `scores_loop_<fan_out_>` 只是把 `invoke_scores_` 包成 `always_inline` 的静态 `invoke`，没有数据成员，也无虚函数。

栈上的临时量也由 kit 的类型别名决定：`accumulator_t` 是几条独立的点积累加状态，`step_vec_t` 是一次载入所用的向量寄存器宽度（Haswell 的 bf16 是 `nk_b256_vec_t`，Skylake 是 `nk_b512_vec_t`），`finalized_vec_t` 是四路定型后写出的向量，`quad_lanes_k` 固定为四，所以定型结果按四路 `dot_result_t` 解释。`invoke_scores_` 里那份 `alignas(64) accumulator_t accumulators[quad_lanes_k]` 与两个 `alignas(64) step_vec_t` 局部变量就是这样被类型别名声明的。它们不进堆，也不跨调用保留：每次进入函数都重新初始化，离开即释放。执行流的带目标属性重载不持有任何状态，因此它本身没有可被并发访问的数据；真正共享的输入是调用方传入的只读向量视图和范数。

把两种形态放在一起看：有向量寄存器的硬件上，`step_vec_t` 与累加器都直接落在向量寄存器里，载入步是一次宽向量读，更新是一串乘加；在串行档上，同一个别名展开成标量的 b128 向量类型，`step_dimensions` 仍是 8 维一步。无论哪种，`scores_result` 都是两个定长小数组，`dots` 与 `distances` 各带 `fan_out_` 个元素，把原生点积与换算后的度量同时带回调用方。`invoke_under_target_` 对 kit 的约束只经过 `capability_k` 这一枚常量，其余成员是否存在由概念 `a_quads_kit` 另行检查；所以“能否进这个域”和“这个 kit 是否写全”是两道独立的编译期检查，报错信息也落在不同位置。

还有一个容易被忽略的存放位置：hash 集合的槽数组数组布局里，槽位按十六槽一组对齐到缓存行，`u32_skylake_visits_hash_set_kit_t` 的组扫描正是利用这一点一次读入十六个槽位。这种对齐要求写在数据结构分配处，而访问方式写在带目标属性的静态函数里；两者分开之后，数据布局不随指令集改动，指令集也不决定数组在内存里的形状。

## 怎么实现的

### 一个入口，多个属性块

`ram_metric.hpp` 的 “Targeted Entries” 区域（约第 3173 行起）先给出 serial 版本，接着每代 CPU 一段：先 `#if NUMKONG_TARGET_<TARGET>` 判断该目标是否被构建启用，再根据编译器 `__clang__`/`__GNUC__` 选属性写法，随后定义带 `requires(kit_::capability_k == nk_cap_xxx_k)` 的重载，最后 `pop`。x86 的 Haswell 到 Diamond Rapids 与 Alder、Sierra、Sapphire 共用这骨架，只是 target 串不同：Haswell 是 `avx2,f16c,fma,bmi,bmi2`，Skylake 是 `avx2,avx512f,avx512vl,avx512bw,avx512dq,f16c,fma,bmi,bmi2`，Ice Lake 再叠 `avx512vnni,avx512vbmi,avx512vpopcntdq`。Arm 侧写 `arch=armv8-a+simd`、`arch=armv8.2-a+simd+bf16`、`arch=armv8.2-a+dotprod` 与 FP16/FP8 扩展；WASM 是 `simd128` 与 `relaxed-simd`；POWER 是 `power9-vector`；RISC-V 是 `arch=+v`。同一份算法在这些字符串下生成不同宽度与不同指令的机器码。

### 编译器差异如何消解

Clang 用 `#pragma clang attribute push(__attribute__((target(...))), apply_to = function)` 把属性作用到随后定义的函数上；GCC 用 `#pragma GCC push_options` 加 `#pragma GCC target(...)` 再在新版本恢复旧设置。没有这套 pragma 的编译器（如 MSVC）会看到体为空的重载；宏 `NUMKONG_TARGET_*` 在这种构建下不会打开对应块，因此不产生缺失。也就是说，“条件编译”主要是在屏蔽工具链差异，不是在屏蔽指令选择。

### `requires` 与 `target` 为什么要同时满足

只有 `target` 没有 `requires`，多个域会各自声明同名模板，给定 kit 时多个重载同时可匹配而报错；只有 `requires` 没有 `target`，编译器在以旧指令集为基线的翻译单元里看不到启用的 AVX-512 内建函数，会直接报错。代码里每一块都同时写这两样：域约束住模板候选，`target` 约束住代码生成。两者只能一起理解。

### 为什么把 `invoke_scores_` 标成 always_inline

`invoke_scores_` 与 `scores_loop_::invoke` 都带 `[[gnu::always_inline]]`，目的不只是省一次调用：让整条链在同一 `target` 属性下展开，避免“外层在 AVX-512 域、内层函数因属性不同被拒绝内联”的情况。注释写得很直白：各 loop 在自己的 kit 目标下运行，以便 kit 的内核内联进循环，单元本身则以最低基线编译。调用点包括 `distance`、`distances`、`scores` 与 `ram_index::score`，它们都经由 `invoke_under_target_<scores_loop_...>` 进入。

### 函数指针上的门：谁保证不会调错域

`invoke_under_target_` 接到的是 `kit_` 模板实参，而非运行期 CPU 类。运行时选中的 CPU 类在 `pick_cpu_variant` 里筛过，并把选中的类做成一个变体单元；这个单元里的 kit 常量与入口都按同一代编译，由此保证“域与指令集匹配”。从外部不得把 AVX-512 的 `kit_` 传进以旧代目标编译的函数；这属于违反模板用法约定，编译器与库都不负责检查。

### 对新增一代要改什么

新增代数至少涉及几处：在 `ram_metric.hpp` 里为需要的 kit 增加 `#if NUMKONG_TARGET_<NEW>` 支或桩；在 “Targeted Entries” 区增加一条对应 `requires` 和 `target` 串的重载；在 `sku` 侧让 `quads_ladder` 的新分支持有该 kit；在 CMake 的 `usearch_cpu_class` 系列里登记它的 flags 和父档；`pick_cpu_variant` 才会在它能运行时可选中它。漏掉重载，`invoke_under_target_` 会因无匹配重载而报错；漏掉 `requires`，会因歧义报错；漏掉 `target`，在低基线翻译单元里直接编译失败；漏掉 CMake 登记，则该档不进入变体表。

### 模板实例化与翻译单元

`src/dense/ram_variants_intel_skylake.cpp` 仅含 `#include "dense_specializations.cuh"` 加一行 `template struct dense_class_tables<ram_k, cpu_class_t::intel_skylake_k>`。这个 TU 显式实例化该类的全部表；`dense_specializations.cuh` 里的别名 `ram_indexes` 把 `quads_kit_of<dtype, class>` 等 kit 别名装进 `dense::ram_indexes`，以及 `waiter_of`、`atomic_ref_for_cpu_class`、`cache_hints_for_cpu_class` 等类型。按 CMake 的 `usearch_cpu_class` 与 `usearch_variants` 约定，每个类单元只编译它自己的 dtype 集合，`USEARCH_TARGET_<CLASS>` 的 0/1 决定它是否被生成。由此，同一份源码被编译成多个目标文件：Haswell 一份、Skylake 一份、serial floor 一份。符号名因模板实参里的 `intel_skylake_k` 等而不同，链接时不冲突。

### 与 trampoline 的分工

`invoke_scores_` 是流程 trampoline：它规定“加载、累加、尾处理、定型、换算”的次序。`invoke_under_target_` 是目标 trampoline：它保证进入流程的编译上下文对了，函数体转发给带模板参数的 `loop_type_::invoke`；调用点由编译器展开，运行时没有额外间接调用。两者叠在一起，calling convention 兼容，使“一个域内函数从另一个域调用”合法。调用方的目标属性只决定调用方自己生成的机器码，不改变被调用函数的指令集；所以即使内联没有发生、变成跨域调用，结果仍然正确。反过来，若在旧指令基线函数里内联了含 AVX-512 的循环，就会让不含该指令的 CPU 执行非法指令；`target` 属性正是防这一点的。

## 一次操作里数据怎么变

一次具体调用如下，看“查询与四个候选比距离”这条路径。调用方手里已有查询向量 [`query`] 的 `vector_view`、四个候选的视图与各自的范数 `vector_norms`，这些数据在调用全过程中只读，不会被写入。进入 `invoke_under_target_<scores_loop_<4>, kit_>` 后，若 `kit_` 是 `bf16_haswell_quads_kit_t`，重载决议选中带 `requires(kit_::capability_k == nk_cap_haswell_k)` 的那个函数；这一步本身不改任何数据，只是转发参数。重载体的目标属性会让随后的内联链都在同一域里展开：`scores_loop_<4>::invoke<kit_>` 调进 `invoke_scores_<4, kit_>`，在栈上建出四个 `accumulator_t`（Haswell 下为 `nk_dot_bf16x16_state_haswell_t`，按 64 字节对齐）并逐个初始化为零。

随后进入维循环。每一轮从查询和四个候选的同一偏移处各载入一步长度（16 个 bf16 元素）的数据到 `query_step_vec` 与 `candidate_step_vec`，再由 `update_accumulator` 把这一步的乘积累进对应槽位；四个槽只收到各自候选的贡献，互不混合。循环尾部若不足一步，用 `load_tail` 读入剩余元素再走同一条累加函数。过程中可能按对齐条件对下一组候选发起预取，这只会改变缓存状态，不改任何向量。维循环结束后，`reduce_accumulators` 一次读出四槽的部分和并写成一份定型向量；`convert_to_distances` 再按运行期的 kernel 选角距、欧距或点积公式，借助查询与候选的范数把定型结果变成四个距离，最后由 `distances_of_` 以 `f32_t` 形式写进结果对象。整个过程中没有任何运行期分支去判断“这是哪代 CPU”；累加器宽度、步长与内核函数全由 kit 的常量在编译期定死。返回对象按值交给调用方，栈上的四槽与两个 step 向量随函数返回消失。

如果同一个查询走的 kit 换成 `bf16_skylake_quads_kit_t`，数据流形状与上面完全相同：仍是四个槽，仍是一步载入后累加，只是每步变成 32 维、`step_vec_t` 由 256 位变宽为 512 位、实际调用的内核换成 `..._skylake` 那一组。末位舍入可能与 Haswell 不同，但数值语义一致。这正说明“一份源码”是同一段编排：变化只发生在 kit 类型与目标编译域，而不是另一份手写的循环。

## 关键取舍

主要取舍是“用编译器属性换一份模板流程”：好处是流程只有一份，代数差异全在 kit 和目标串两张表里；代价是对编译器的 function target 支持有依赖，MSVC 等不走这条路时对应重载缺失，域必须在宏层屏蔽掉。再有就是每代一个重载的写法使 `ram_metric.hpp` 变得很长，不过它只是“千行同构代码”，新增代数照抄即可。

另一取舍是不把能力位做成运行期枚举去 switch：那样会失去模板内联和静态类型，且每个循环都多一击分支。用模板实参承载代际，代价是编译期类型数量与代数相乘，收益是所有分支被消解在生成机器码之前。

## 边界与常见误解

- “一份源码”只指流程源码，不等于仓库里没有重复。每个域都有一个重载，每代都有一组 kit 常量，这些就是与代际绑定的部分；流程里的加载、累加、尾块、换算顺序各代共用。新增一代时也要顺着这三处各改一笔。
- `NUMKONG_TARGET_*` 是构建期开关，并不等于运行期能力探测。运行时能否选到某一档由变体表在机器掩码上筛出，而宏只影响哪些域被编进这份二进制；即便宏打开，机器不支持那一代时，运行期也不会选中它。
- `target(...)` 只对 GCC 与 Clang 系列有效。没有这套 pragma 的编译器会看到一个函数体为空的重载，因此对应宏必须关闭；不能假定 MSVC 构建的产物也按这组属性分域。
- `requires(kit_::capability_k == ...)` 匹配的是编译期常量，不是“运行期当前 CPU 类”。把一个不属于该域的组合传进来属于违反模板用法的用法，语言层面不保证结果；库通过只在构建时保留下来的变体中挑选来避免这种情况。
- `invoke_under_target_` 不修改任何业务数据，是纯转发入口；累加、变换只发生在 kit 常量指向的内核里。同样，内联只是代码生成层面的展开，不是把行为搬到调用方执行。
- `invoke_scores_` 标成 `always_inline` 也不保证整条链百分百展开：编译器对内联预算有最终决定权。本文依赖的正确性前提是“没有内联时退化为跨域调用依然成立”，而不是“内联一定成功”。

## 源码落点

1. `include/usearch/dense/ram_metric.hpp`：kit 定义（如 `bf16_haswell_quads_kit_t`、`bf16_skylake_quads_kit_t`、`bf16_serial_quads_kit_t`、`u32_skylake_visits_hash_set_kit_t`），`invoke_scores_`、`scores_loop_`、`invoke_under_target_` 的全部目标重载。
2. `include/usearch/dense/ram_index.hpp`：`quads_kit_t`、`score_step_loop` 与经由 `invoke_under_target_` 的调用路径。
3. `include/usearch/utilities/types.hpp`：`quad_lanes_k`、`highest_kit`（与宏配合跳过未编译的档）；`src/dense_kits.hpp`：`quads_kit_of` 等 kit 别名。
4. `src/dense/ram_variants_intel_skylake.cpp` 与 `src/CMakeLists.txt` 的 `usearch_cpu_class`、`usearch_variants`：每个类一个显式实例化单元与每条变体的编译开关。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`include/usearch/dense/ram_metric.hpp` 的 Targeted Entries 段；`src/dense_kits.hpp`；`src/CMakeLists.txt`。
- [NumKong 张量库](https://github.com/ashvardanian/NumKong)：`nk_capability_t` 与各代 `nk_dot_*`、`nk_load_b*` 内核；`NUMKONG_TARGET_*` 宏。
- [USearch README](https://github.com/unum-cloud/usearch/blob/main/README.md)、`src/README.md` 关于多版本与单版本构建的说明。

## 与主核 / AI 的关系

对需要跨多代硬件部署的推理与检索代码，这段源码给出一种把“算法流程”与“指令集合”解耦的做法：流程留在模板里，代际差异沉到类型和属性层。借鉴到其他在线核时要注意三点：函数级 `target` 只对 GCC/Clang 有效；一个模板实例必须只有一个明确的目标域；若希望“内联失败仍正确”，前提是外层入口已经处在正确目标域中，否则跨代调用会陷入未定义行为。测试对比应显式指定 CPU 上限类，否则同一份二进制在不同主机上挑选域的结果不同，容易把性能差异当成回归。
