---
project: usearch
feature: quads-ladder
title: 量化阶梯 quads_ladder：读取顺序即优先级
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/types.hpp
    symbols: [quads_ladder, tiles_ladder, elementwise_ladder, nk_dtype_of]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [quads_ladder, a_quads_kit, bf16_serial_quads_kit_t, bf16_haswell_quads_kit_t, u1x8_serial_quads_kit_t, step_dimensions, a_quads_adapted_scalar, a_quads_supported_kernel]
  - path: include/usearch/utilities/types.hpp
    symbols: [highest_kit, kit_compiled]
  - path: src/classes.hpp
    symbols: [cpu_class_t, numkong_capabilities_of, cpu_ladder_t, cpu_ladder_floor_k, cpu_class_compiled]
  - path: src/dense_kits.hpp
    symbols: [quads_kit_of, dense_ladder_dtypes_t, dense_dtypes_t]
---

# 量化阶梯 quads_ladder：读取顺序即优先级

## 先讲个场景

同一份 bf16 索引源码，编译一次能跑在带 AVX-512 的服务器上，也能跑在只有标量指令的老机器上，还能跑在 ARM NEON 的苹果芯片上。距离核针对不同 CPU 各写了一份：串行档、Haswell 档、Skylake 档、Genoa 档、NEON 档……问题是——索引构造时怎么知道该用哪一份？靠运行时一串 `if` 判断指令集，热路径每次调用都要分派；靠编译期一个宏，又没法让同一份二进制在不同机器上自动选核。

USearch 的答案很干脆：为每个标量列一张**有序候选清单**，把各能力档的内核按"从强到弱"排好，另配一个串行内核作兜底，再用一个编译期模板 `highest_kit` 顺着候选清单往下找，挑出第一份"本构建编译了、且调用方声明的能力掩码容纳得下"的 kit。清单的读取顺序就是优先级，不需要额外的优先级字段。没编译进来的档不从清单里删掉，而是留成一个只报"能力位是什么、编译标记是 false"的空壳——清单形状在所有构建里保持一致，新增一档只是加一行加一个空壳，选核代码一行不改。这一页讲清楚这张阶梯怎么排、怎么选、为什么兜底一定落在串行档，以及"编译时包含与不包含某档"如何同时影响二进制体积与支持档位。

## 一句话职责

`quads_ladder<scalar, caps>` 为每个标量把各 CPU 能力档的距离核按从强到弱排成有序候选清单，另把串行档作为 `floor_` 兜底；`highest_kit` 从头到尾挑出第一份"编译了且 `caps` 的能力位覆盖它"的 kit 作为 `kit_t`，一份都不命中才回落到串行档——优先级来自候选的读取顺序，兜底来自那个固定的串行 floor。

## 机制是什么

### 声明与实现分在两处

`quads_ladder` 的声明在 `include/usearch/dense/types.hpp`：一个模板 `template <nk::a_numeric_dtype scalar_, nk_capability_t caps_> struct quads_ladder;`，只有前向声明。注释写明了它是"每个标量的能力级联，被所有度量共享"，每个能力组（CPU 的在 `ram_metric.hpp`，NVIDIA 的在 `vram_nvidia_metric.cuh`）在某个约束下特化它。真正按标量列清单的特化在 `dense/ram_metric.hpp`——那里有 bf16、f16、四种 FP8、i8、u8、u4x2、i4x2、u1x8 共十一份 `quads_ladder<...>::kit_t`。这种分离让"阶梯的形状"与"阶梯的内容"解耦：types.hpp 只承诺"有这张表"，ram_metric.hpp 决定表里装什么。

### 一份阶梯 = 一个 floor + 一串候选

以 bf16 为例，它的特化是把六个模板实参交给 `highest_kit`：第一个实参 `bf16_serial_quads_kit_t` 是**兜底 floor_**，后面八个 `bf16_genoa_quads_kit_t`、`bf16_skylake_quads_kit_t`、`bf16_haswell_quads_kit_t`、`bf16_neonbfdot_quads_kit_t`、`bf16_neon_quads_kit_t`、`bf16_v128relaxed_quads_kit_t`、`bf16_v128_quads_kit_t`、`bf16_powervsx_quads_kit_t` 才是**按从强到弱排列的候选**。u1x8 的候选清单短得多：icelake、haswell、neon、v128、powervsx，floor 同样是 `u1x8_serial_quads_kit_t`。每个标量的候选组合不同——FP8 家族有 diamond、genoa、neonfp8 等专属档，半字节家族只有五档。清单不是统一模板填不同参数，而是每个标量各自写死的一组 kit 类型，因为哪些档真正支持某种算术取决于数据格式本身。

这里最容易读错：floor 写在第一个实参位置，但它是"全不命中时的回落"，不参与"第一个命中"的竞争。候选从第二个实参开始，越靠前优先级越高。文件头注释把这件事说得很清楚："picks the first kit this build compiled whose capability_k the caps admit, else the fallback"。

### 一份 kit 打包整套内核零件

每个 kit 不只是一个函数指针，而是一束类型与函数：以 `bf16_serial_quads_kit_t` 为例，它有 `capability_k = nk_cap_serial_k`（能力位）、`scalar_t = nk::bf16_t`（标量类型）、`accumulator_t = nk_dot_bf16x8_state_serial_t`（累加器状态）、`step_vec_t` 与 `finalized_vec_t`（加载与定型向量类型）、`init_accumulator` / `update_accumulator` / `reduce_accumulators`（三步点积）、`load_step` / `load_tail`（整步与尾巴加载）、`angular_from_dot` / `euclidean_from_dot`（从点积推导距离的 through 函数）、`compute_norms`，以及 `step_dimensions = 8`（一次走几维）。注释说得很清楚：一个 kit 捆住"内部点积引擎的全部零件"，度量只是到达 `convert_to_distances` 的运行时值，所以一份 kit 服务该标量的所有度量，`a_quads_kit` 概念强制这束形状统一。

### 能力位由调用方给出，不由内核自己探测

候选清单里每档都声明 `capability_k`，但选核时看的不是机器实际支持什么，而是调用方传进来的模板参数 `caps_`。这个掩码来自 `src/classes.hpp` 的 `numkong_capabilities_of(cpu_class_t)`：例如 `intel_haswell_k` 返回 `nk_cap_serial_k | nk_cap_haswell_k`，`intel_skylake_k` 在 haswell 基础上再或上 `nk_cap_skylake_k`，`amd_genoa_k` 继承 icelake 再或上 `nk_cap_genoa_k`。这些返回值是**累积**的——每个新 class 把父 class 的能力位全带上，再追加自己那一档。ARM 那边 `aws_g2_k` 是 serial|neon，`apple_m2_k` 再或上 neonsdot/neonbfdot 等。选核时 `caps_ & kit::capability_k != 0` 问的是"调用方声明的能力里有没有这一档"，而不是"当前 CPU 到底支不支持"——这让测试可以显式指定要验证哪一档，不依赖真机特性。

### highest_kit：两个特化就是全部选择逻辑

`include/usearch/utilities/types.hpp` 里的 `highest_kit` 只有两个特化。基例 `highest_kit<caps_, floor_>`（零个候选）直接 `using type = floor_`。递归例 `highest_kit<caps_, floor_, head_, tail_...>` 用一句 `std::conditional_t<kit_compiled<head_> && (caps_ & head_::capability_k) != 0, head_, typename highest_kit<caps_, floor_, tail_...>::type>` 判断首候选：编译了且掩码覆盖就选它，否则把首候选去掉、对剩下的递归。没有循环、没有运行时分支——整条候选清单的选择在编译期展开成一次类型推导。注释把 contract 写得很明白："挑出本构建编译了且 caps_ 能跑的第一份，否则 floor_"。

### 空壳 kit 让清单形状恒定

当某档因为 `NUMKONG_TARGET_*` 宏没打开而没编译时，源码不会把那一行从候选清单里删掉，而是在 `#else` 分支里留一个同名结构，只有两个成员：`capability_k = nk_cap_*_k` 与 `compiled_k = false`。例如 bf16 的 Haswell 档在没编进来时就是这个空壳。选核 helper `kit_compiled` 定义为 `!requires { requires !kit_::compiled_k; }`——没有 `compiled_k` 成员（正常 kit）就是 true，有且为 false（空壳）就是 false。所以空壳能被清单点名、能提供能力位参与比较，但永远不会被选中。好处是清单在所有构建里行数一致、顺序一致，新增一档只动一处。

### 兜底为什么必然落在串行档

每份阶梯的 `floor_` 都是串行 kit，且串行档的 `capability_k = nk_cap_serial_k`。`highest_kit` 只在**候选**（floor 之后的那些）里找第一个命中；候选全不命中时基例返回 floor。所有 class 的能力掩码都含 serial 位——`numkong_capabilities_of` 的每个 `case` 要么直接返回 `nk_cap_serial_k`，要么在某个已含 serial 的父 class 上追加。串行档也没有 `#if NUMKONG_TARGET_*` 保护（它是所有目标都能编的），所以作为 floor 它在任何构建、任何掩码下都是一个合法的回落类型。注意 floor 不经过 `kit_compiled` 判定——基例直接 `using type = floor_`，串行档被选中不需要"命中"，而是"其他都不命中时的结果"。

<figure class="wiki-viz" data-viz="usearch-quads-ladder-layers" data-kind="arch-layers" data-title="一份标量下 floor 与各能力档候选的阶梯分层"></figure>

## 数据结构长什么样

### 阶梯清单的层级

从上往下看有四层。最上层是标量身份——"这一份阶梯服务哪个 dtype"，由 `quads_ladder<scalar_, caps_>` 的第一个模板参数固定。第二层是能力掩码 `caps_`，由 `numkong_capabilities_of(cpu_class)` 从调用方给的 CPU class 推导。第三层是一张"floor + 有序候选"的清单，floor 是全不命中时的回落，候选按从强到弱排列。第四层是 kit 内部的零件束——累加器状态、加载函数、定型函数、through 函数、步长常量等。选核只在第三层发生，第二层提供判定，第一层决定用哪张清单，第四层被选中后才被实例化。四层各司其职，改一层不牵动其他层。

### kit 的零件束

把 kit 摊开，零件分五组。能力组只有 `capability_k` 与可选的 `compiled_k`。标量组是 `scalar_t` 与 `dot_result_t` 的载体。累加组是 `accumulator_t` 加 `init_accumulator` / `update_accumulator` / `reduce_accumulators` 三个函数，对应"初始化状态—逐维累加—归约定型"三步。加载组是 `load_step` 与 `load_tail`，处理整步与尾巴不对齐的维度；`step_dimensions` 告诉调用者一轮走几维。定型组是 `angular_from_dot` / `euclidean_from_dot` 一类 through 函数，把点积按度量收敛为距离；`compute_norms` 负责范数列。五组零件都在 `a_quads_kit` 概念的约束下保持同形，所以调用点可以统一写 `distance<quads_kit_t>(metric, ...)`，不必知道具体是哪一档。

### 串行档与各 SIMD 档的差别

同一标量的不同档，标量类型相同、累加器类型与向量宽度不同。bf16 串行档用 `nk_dot_bf16x8_state_serial_t`、`nk_b128_vec_t`、`step_dimensions = 8`；Haswell 档换成 `nk_dot_bf16x16_state_haswell_t`、`nk_b256_vec_t`、`step_dimensions = 16`；Skylake 与 Genoa 档继续加大向量宽度与步长。u1x8 串行档的 `step_dimensions = 128`，因为它一个字节装八位，一轮要处理足够多的打包维度才能摊薄解包开销。注意 `step_dimensions` 不是"维度上限"而是"一轮步进的维度数"，`invoke_scores_` 用它把总维度切成整步加尾巴：`tail_dimensions = total_dimensions % kit::step_dimensions`，整步循环按步长推进，尾巴交给 `load_tail`。

### CPU class 的能力位表

`src/classes.hpp` 的 `cpu_class_t` 枚举了 serial、intel_haswell、intel_sierra、intel_skylake、intel_icelake、amd_genoa、intel_sapphire、intel_granite、intel_diamond、aws_g2、apple_m2、apple_m4、aws_g5、nvidia_vera、alibaba_c930、ibm_power10、wasm32_v128、wasm64_extended、monoversioned 等 class。每个 class 对应一组累积能力位。`cpu_ladder_t` 把这些 class 按从新到旧排成有序清单，`cpu_ladder_floor_k = cpu_class_t::serial_k` 是它的兜底。`parent_class_of` 给出父子关系。`cpu_class_compiled(class)` 逐 class 报本构建是否编了对应变体——monoversioned 用 `nk_capabilities_compiled_cpu_mask()` 直接问 NumKong 编进了哪些能力。这张表与标量阶梯正交：一张管"哪个 class"，一张管"哪个标量"，两者交叉才定位到一份 kit。

### 交叉点的 quads_kit_of

`src/dense_kits.hpp` 把两张维度交叉起来：`quads_kit_of<dtype_, cpu_class_>` 定义为 `quads_ladder<typename nk::type_for<dtype_>::type, numkong_capabilities_of(cpu_class_)>::kit_t`。前半从 dtype 拿到标量类型，后半从 class 拿到能力位，交给对应标量的阶梯选出 kit。文件头注释明确写："src 为每个 dtype 与 CPU class 各爬一次阶梯，把选出的 kit 交给各 dense 引擎，所以没有引擎自己从能力掩码推导选核。"这句话是理解整块设计的钥匙——选核只在一处发生，引擎只接收结果。同一套机制还选出 tiles kit、elementwise kit、rmscast kit、visits kit，它们各有自己的阶梯，但共用 `highest_kit` 这一种选法。

<figure class="wiki-viz" data-viz="usearch-quads-ladder-capability-matrix" data-kind="matrix-grid" data-title="能力掩码与内核候选档位的对应矩阵"></figure>

## 怎么实现的

选核这件事之所以能全部放在编译期，是因为 `highest_kit` 的递归在类型层面完成：每一层 `std::conditional_t` 的两个分支都是合法类型，只有被选中的那个成为最终结果。设计者把"哪档能用"拆成两个编译期可答的问题——本构建是否编了这档（`kit_compiled`）、调用方掩码是否覆盖这档（`(caps_ & capability_k) != 0`）——于是运行时连一次比较都不需要做。

### 第一步：构造期先定标量，再定 CPU class

索引构造走 `src/dense_index.cuh` 的 `with_variant`。标量在前面几关已经确定：字符串经 `dtype_named` 到 `dtype_t`，`nk_dtype_of` 到 `nk_dtype_t`，`dense_dtypes_t` 清单确认本构建编译了它。CPU class 则来自调用方给的执行选项——`cpu_class_of(usearch_cpu_class_t)` 先把 C ABI 的 class 值映射到内部 `cpu_class_t`，不在清单里就回落到 `serial_k`。两个身份都定了，才能查交叉表。这一步不碰距离核，只做身份归一化：把外部传来的字符串与枚举收敛成两个内部身份。

### 第二步：从 class 算出能力掩码

`numkong_capabilities_of(cpu_class)` 把 class 转成 `nk_capability_t` 位集。它的实现是级联的：`intel_haswell_k` 返回 serial|haswell；`intel_skylake_k` 在 haswell 基础上或上 skylake；`intel_icelake_k` 在 skylake 基础上或上 icelake；`amd_genoa_k` 在 icelake 基础上或上 genoa；`intel_sapphire_k` 在 genoa 基础上或上 sapphire 与 sapphireamx。这样"强 class"自动隐含"弱 class 的所有档位"。ARM 与 RISC-V 分支另起一串：aws_g2 是 serial|neon，apple_m2 在它上面追加 neonsdot/neonbfdot，alibaba_c930 是 serial|rvv|rvvbb，ibm_power10 是 serial|powervsx|powermma。WASM 分支用 v128 与 v128relaxed。`monoversioned_k` 特殊，直接读 `nk_capabilities_compiled_cpu_mask()`，即"这份二进制编进了哪些能力"——用于单一变体的构建。default 返回 serial，保证任何未知 class 都至少一个档可用。

### 第三步：按标量实例化对应的阶梯特化

拿到掩码后，编译期要选 `quads_ladder<scalar, caps>` 的哪份特化。每份特化都带一个约束 `requires((caps_ & nk_cap_cpus_k) != 0)`——只有掩码含 CPU 能力位时才实例化这份 CPU 阶梯；GPU 侧另有自己的特化。标量类型由 `nk::type_for<dtype_>::type` 给出：u1x8 对应 `nk::u1x8_t`、bf16 对应 `nk::bf16_t`。于是 `<nk::u1x8_t, caps_>` 命中 u1x8 那份特化，`<nk::bf16_t, caps_>` 命中 bf16 那份，其余标量各有各的清单。这一步完全在编译期展开——选择哪份特化属于模板重载决议，不是运行时 if。

### 第四步：highest_kit 在候选里递归筛第一个命中

`highest_kit<caps_, floor_, head_, tail_...>` 对首候选问两个问题。第一问：`kit_compiled<head_>`——正常 kit 没有 `compiled_k` 成员，requires 表达式为 false，取反得 true；空壳 kit 有 `compiled_k = false`，requires 表达式为 true，取反得 false。第二问：`(caps_ & head_::capability_k) != 0`——调用方掩码是否包含这一档的能力位。两问都是 true 就选 head_，否则把 head_ 从候选里去掉、对 tail_ 递归。递归到候选为空时命中基例 `using type = floor_`。`std::conditional_t` 的两个分支都会被实例化成类型，但只有被选中的那个成为 `type`，未选中的 kit 只被"点名"，不会被要求满足完整概念——这正是空壳能待在候选清单里的原因。

### 第五步：串行档为什么是兜底而不是首选

串行 kit 作为 `floor_` 是第一个模板实参，但它不参与候选筛选——`highest_kit` 的递归只处理 floor 之后的 head/tail。筛的是 genoa、skylake、haswell 等 SIMD 候选：掩码含哪档的能力位、且那档编译了，就选那档；一路都不命中才返回 floor。例如 class=serial 的掩码只有 serial 位，bf16 的所有 SIMD 候选都不含 serial 位（`nk_cap_genoa_k`、`nk_cap_haswell_k` 等都不是 serial），逐一落空后返回 floor=bf16_serial；class=intel_haswell 的掩码含 haswell 位，genoa/skylake 不命中、haswell 命中，选 bf16_haswell。所以"兜底落在串行档"是结构性的：floor 恒为串行 kit，它只在全不命中时现身，而不是靠某个掩码判定胜出。

### 第六步：kit 被交给引擎，热路径不再选核

`quads_kit_of<dtype_, cpu_class_>` 的产物由 src 层收集、打包、传给各 dense 引擎。引擎拿到的 `quads_kit_t` 是一个具体类型，所有距离计算写成 `distance<quads_kit_t>(metric, ...)` 与 `scores<quads_kit_t>(...)` 这样的模板调用。`invoke_scores_` 从这个 kit 上读 `scalar_t`、`step_vec_t`、`reduce_accumulators` 等零件，按 `step_dimensions` 把维度切成整步与尾巴，四路 lane 共享查询加载，最后交给 `convert_to_distances` 按运行时度量定型。整条热路径没有任何能力判断、没有函数指针间接调用——选核在构造期完成，之后整段都在同一变体内。这就是"避免调用开销"设计目标的实现方式。

### 第七步：未编译档留下的空壳如何工作

以 bf16 Haswell 档为例。当 `NUMKONG_TARGET_HASWELL` 未定义时，源码走 `#else`：`struct bf16_haswell_quads_kit_t { static constexpr nk_capability_t capability_k = nk_cap_haswell_k; static constexpr bool compiled_k = false; };`。它没有 `scalar_t`、没有累加器、没有加载函数。候选清单仍点名它，`highest_kit` 递归到它时 `kit_compiled` 为 false，跳过它继续看后面的候选；若后面的候选也都不命中，最终返回 floor 串行档。空壳从未被实例化成完整 kit，也就不会因为没有 `scalar_t` 而编译失败。注释把这个意图写得直白："留成一张清单而不是一串预处理分支。"

### 第八步：同一机制推广到其他阶梯

`quads_ladder` 不是孤例。`tiles_ladder<scalar, caps>` 为扫描选矩阵引擎 kit，没有合适引擎的标量回落到 `no_tiles_kit_t`；`elementwise_ladder<caps>`、`rmscast_ladder<scalar, caps>`、`visits_hash_set_ladder<caps>` 都用同一个 `highest_kit` 挑选。`src/dense_kits.hpp` 的 `tiles_kit_of` / `elementwise_kit_of` / `rmscast_kit_of` / `visits_kit_of` 与 `quads_kit_of` 并列，每个都是"标量×能力"到 kit 的一次查询。理解其中一个就理解了全部——差别只在候选清单里装的是哪类内核。`a_quads_supported_kernel` 概念把"阶梯适配该标量"与"该 kit 支持请求的 kernel"两个判断合成一个，供构造期检查某个 (标量, 度量) 组合有没有内核可用。

### 第九步：新增一档要动哪些地方

为某个标量加一个新 ISA 档，需要：在 `ram_metric.hpp` 里用 `NUMKONG_TARGET_*` 保护写一份完整 kit；在 `#else` 里留一个只报 `capability_k` 与 `compiled_k = false` 的空壳；在该标量的 `quads_ladder` 候选清单里按优先级插入一行。三处都在同一个文件里，不需要改 `highest_kit`、不需要改引擎、不需要改 `a_quads_kit` 概念。反过来，如果某个标量彻底不支持某个 ISA，它的候选清单里干脆没有那一行——"Unsupported scalars simply have no specialization"。清单的可读性因此直接等于支持矩阵的可读性：读一张候选清单就知道这个标量在本构建能跑哪些档。

### 第十步：为什么优先级就是读取顺序

传统做法给每个候选打一个数字分数，选核时比分数。这里不用分数——候选清单的排列顺序本身就是分数。`highest_kit` 从头递归、第一个命中即返回，所以写清单的人通过"把谁写在前面"来决定优先级。bf16 候选清单把 genoa 放在 skylake 前面、skylake 放在 haswell 前面，因为新 ISA 的宽向量内核在支持的机器上更快；u1x8 候选清单把 icelake 放在 haswell 前面，同理。代价是优先级与顺序耦合——调换两行的位置就改变行为，读代码时必须意识到这一点。收益是不用维护第二份优先级数据，也不会出现"分数写错但顺序对"的不一致。

### 第十一步：从点积到距离的定型路径

选出的 kit 不直接算距离，而是先算内积再按度量定型。`invoke_scores_` 把维度切成整步与尾巴，按 `step_vec_t` 每步加载一个查询向量与最多四个候选，用 `update_accumulator` 累加进四个独立的 `accumulator_t` 状态——四个 accumulator 始终全部初始化，因为 NumKong 的 `reduce_accumulators` 是按四路 ABI 写的，即使 1-to-1 调用也读四个槽。归约时若 `quads_compensated` 为真（整数点积需要 DPBUSD 偏置补偿），额外把四个候选的 `sum` 传进去；否则走普通归约分支。归约后的四路点积交给 `convert_to_distances`，它按运行时 `kernel` 参数选择 through 函数：`nk_kernel_dot_k` 直接用点积，`nk_kernel_angular_k` 与 `nk_kernel_euclidean_k` 用点积加预存范数推导，位标量的 `nk_kernel_hamming_k` / `nk_kernel_jaccard_k` 走各自通过函数。`a_quads_kit` 概念要求 kit 要么提供数值 through（`angular_from_dot` / `euclidean_from_dot`），要么提供位 through（`hamming_from_dot` / `jaccard_from_dot`），`kernel_supported` 据此判断某 kit 支持哪些度量。这条路径把"选哪套算术"与"算哪种距离"彻底分开：前者编译期定死在 kit 上，后者是运行时一个参数。

### 第十二步：构造期的 kernel 组合校验

`a_quads_adapted_scalar<scalar_, caps_>` 检查 `quads_ladder<scalar_, caps_>::kit_t` 是否存在——没有特化的标量在这里就判为不适配；`a_quads_supported_kernel<kernel_, scalar_, caps_>` 再在该 kit 上问 `kernel_supported`，确认它的 through 能定型请求的 kernel。这两个概念让构造期能提前回答"这个标量配这个度量有没有内核"，而不是等到热路径里 substitution 失败。位标量 u1x8 的 kit 提供 hamming/jaccard through，但没有 angular/euclidean，所以给位标量请求角距会在这一层被 `with_variant` 的 switch 挡住——这与上一页讲到的"标量身份决定可用距离族"是同一条纪律的两处落点。

### 第十三步：预取与步长的配合

`invoke_scores_` 的整步循环里还有一处与选核无关但依赖 kit 的优化：每处理完一个步长的点积，若 `prefetcher_type_::prefetches_k` 为真且当前 `value_offset * sizeof(scalar_t)` 刚好落在一行的起点，就按 `default_alignment_k` 预取下一组候选的那一行。预取深度正是当前四路候选已经走到的位置，所以取下一行时它已在缓存里。这里的 `sizeof(scalar_t)` 来自 kit 的 `scalar_t`，`step_dimensions` 决定何时跨过一行——两件都是 kit 提供的零件，进一步说明"选出一个 kit 就等于选定整套取数与预取策略"。

### 第十四步：把一次查询串成一条链

把三次构造与一次查询串起来看，完整链路是：标识符 `dtype_t` → `nk_dtype_t` → 本构建清单确认 → CPU class → 累积掩码 → `quads_ladder` 特化 → `highest_kit` 在候选里选第一个命中 → 全不命中时用 floor → 得到 `quads_kit_t` → src 把 kit 交给引擎 → 引擎调 `invoke_scores_<kit>` → 按 kit 的步长与加载函数做点积 → `convert_to_distances` 按度量定型 → 得到距离。这条链上只有两个"决策点"：标量身份与 class 身份，都由调用方在构造期给一次；其余全是机械推导。理解这一点，就理解了为什么选核逻辑值得写得这么克制——它处在整条热路径的入口，任何运行时分支都会被放大到每个候选、每轮游走。

### 第十五步：短阶梯如何体现格式约束

对比 bf16 的八档候选与 u1x8 的五档候选，能看出"清单内容由数据格式决定"这条原则。bf16 有 neonbfdot 这样专门的点积档——因为 bf16 的脑浮点乘加在 NEON 上有原生指令；u1x8 没有这一档，取而代之的是 neon 与 v128 这类能按位打包加载的档。u1x8 串行档的 `step_dimensions = 128`，远大于 bf16 串行档的 8，正是因为它一次要解包 128 个一位维度才能摊薄开销。候选清单的长度与步长一起编码了"这种标量在哪类硬件上、以什么粒度才算划算"。这也解释了为什么阶梯不能做成一份统一模板参数表——不同标量支持的能力档集合与步长都不同，硬塞进一张通用表只会把格式差异抹平。把差异留在各自的 `quads_ladder` 特化里，选核代码反而最简单：它不需要知道标量是什么，只负责"按给定顺序问第一个命中"。

### 第十六步：从 kit 到tiles扫描的同构选择

值得注意的是扫描路径复用了完全相同的选法。`tiles_ladder<scalar, caps>` 的候选是一串矩阵引擎 kit，没有合适引擎时回落到 `no_tiles_kit_t`；`has_tiles_k` 判定决定这次扫描能不能走 tiled 路径。批量查询走 tiles、图游走走 quads，两条路径最后都用同一标量的 quads kit 做距离定型，所以结果能对齐。这一层同构意味着：为某个标量新增一个能力档时，quads 与 tiles 两张清单各自按自己的优先级插入，但"按顺序问第一个命中、全不命中回落到无操作档"这套动作是共享的。理解 `highest_kit` 一个模板，就等于理解了整个距离核族的选核骨架——本页把这套骨架讲透，后续遇到 tiles、elementwise、rmscast 各阶梯时不必重学。

<figure class="wiki-viz" data-viz="usearch-quads-ladder-selection-flow" data-kind="flow-chart" data-title="逐候选试探直到第一个命中的选择流程"></figure>

## 一次操作里数据怎么变

设索引存 bf16，调用方声明 CPU class 依次取 serial、intel_haswell_k、amd_genoa_k，看同一张 bf16 阶梯怎么选出不同 kit。bf16 的 floor 是 `bf16_serial_quads_kit_t`，候选顺序是 genoa → skylake → haswell → neonbfdot → neon → v128relaxed → v128 → powervsx。

**class = serial_k。** 掩码 `nk_cap_serial_k`。第一个候选 genoa：`kit_compiled` 为真（假设本构建编了 genoa），但 `caps_ & nk_cap_genoa_k == 0`，不命中；skylake、haswell、neon 等候选同样因为掩码不含对应位而逐个落空。候选耗尽，命中基例，返回 floor = `bf16_serial_quads_kit_t`——`step_dimensions = 8`，每轮用 128 位向量加载八个 bf16。

**class = intel_haswell_k。** 掩码 `nk_cap_serial_k | nk_cap_haswell_k`。genoa 不命中（无 genoa 位）、skylake 不命中（无 skylake 位）、haswell 命中（有 haswell 位且编译了），返回 `bf16_haswell_quads_kit_t`——`step_dimensions = 16`，用 256 位向量。后面的 neon、v128 档根本不会被看到。

**class = amd_genoa_k。** 掩码在 icelake 基础上追加 genoa 位。第一个候选 genoa 就命中，返回 `bf16_genoa_quads_kit_t`——这是清单里优先级最高的候选，一次命中即停，不再看 skylake/haswell。

| class | 掩码（节选） | 首个命中候选 | kit_t |
|---|---|---|---|
| serial_k | serial | 无，候选耗尽 | bf16_serial（floor） |
| intel_haswell_k | serial\|haswell | haswell | bf16_haswell |
| intel_skylake_k | serial\|haswell\|skylake | skylake | bf16_skylake |
| amd_genoa_k | …\|icelake\|genoa | genoa | bf16_genoa |

注意掩码是累积的：`intel_skylake_k` 同时含 haswell 位，但因为 skylake 候选排在 haswell 前面，先命中 skylake。这正是"从强到弱、第一个命中"的含义——不是"挑掩码里最强的那一位"，而是"按清单顺序问，第一个满足的就选"。

### 编译期包含与不包含某档的差异

把 `NUMKONG_TARGET_GENOA` 关掉再编一次。genoa 候选从完整实现变成空壳：`capability_k` 还在、`compiled_k = false`，没有 `scalar_t` 与累加器。`highest_kit` 递归到它时第一问 `kit_compiled` 就为 false，跳过；哪怕调用方声明了 genoa 掩码，也选不中空壳，继续看 skylake。选核结果因此从"genoa kit"降到"skylake kit 或更低"。差异体现在两个地方：一是二进制体积——完整 genoa kit 的函数体不再编进来，空壳只占几个字节的类型定义；二是 `cpu_class_compiled(amd_genoa_k)` 一类登记——本构建是否声称支持某个 class 由 `USEARCH_CPU_.*` 宏与 `nk_capabilities_compiled_cpu_mask()` 决定，与 kit 是否完整是两条独立信息。换句话说，"清单形状恒定"让选核代码不随构建变化，"kit 内容随宏变化"让二进制体积与支持档位一起被决定。

### 一张标量 × 一张清单 × 一种选法

把三次构造并排看：标量决定用哪份 `quads_ladder` 特化，class 决定 `caps_` 掩码，`highest_kit` 在候选里决定哪一项成为 `kit_t`，全不命中时用 floor。四者之外没有第四个变量。引擎拿到 kit 后只调用 `distance<kit>` 与 `scores<kit>`，不知道 class 是什么、也不知道掩码有几位。这种"选核集中在一处、消费分散在各处"的结构，是本页反复强调的主线。

## 关键取舍

**顺序即优先级。** 候选清单的排列顺序就是优先级，不需要额外的分数或比较函数。好处是没有第二份数据要维护，坏处是调换两行就改变行为，读代码必须带着"顺序有意义"的意识。

**空壳保留清单形状。** 未编译档留成只报能力位与 `compiled_k = false` 的壳，让选核逻辑在所有构建里形状一致。代价是源码里每个档都有两份定义（`#if` 与 `#else`），读起来长；收益是新增一档只动三处、选核逻辑永不改变。

**选核集中在构造期。** src 层为每个 dtype 与 class 爬一次阶梯，把 kit 交给引擎；热路径零分派。代价是同一标量的多份内核都要编进二进制，编译时间与体积上升——这与"二进制体积与支持档位一起决定"互为两面。

**能力掩码是声明而非探测。** `caps_` 来自调用方给的 class，不来自运行时 CPUID 探测。这让测试能显式指定要验证哪一档、同一份二进制可限定验证某档，代价是调用方必须正确声明 class——声明错了选出来的核可能与机器不匹配。`monoversioned_k` 用编译期能力掩码缓解了这一点。

**串行档是结构性的兜底。** 串行 kit 是每份阶梯的 `floor_`，只在所有候选都不命中时返回。它是稳健性的最后一道保障，但不参与"第一个命中"的竞争——读这段代码时不要把它当第一个候选，也不要按"高档靠掩码自动胜出"的直觉反推顺序。

## 边界与常见误解

**误解一：以为选核在运行时按 CPUID 探测。** 不是。`caps_` 是调用方声明的 class 经 `numkong_capabilities_of` 算出的编译期常量，选核是模板递归，运行热路径没有探测。

**误解二：以为清单里没编译的档会被删掉。** 不会。它们以空壳形式留在候选清单里，只提供 `capability_k` 与 `compiled_k = false`，`kit_compiled` 会把它们淘汰。

**误解三：以为串行档是第一个候选、总被最先命中。** 不是。`bf16_serial_quads_kit_t` 是传给 `highest_kit` 的 `floor_`（第一个模板实参），不参与候选筛选；真正的候选从第二个实参开始，按 genoa→skylake→haswell 由强到弱排列。串行档只在候选全不命中时作为基例返回。

**误解四：以为 `step_dimensions` 是维度上限。** 不是。它是一轮步进的维度数，`invoke_scores_` 用它把总维度切成整步与尾巴，尾巴由 `load_tail` 处理。

**误解五：以为一份 kit 只服务一种度量。** 不是。kit 捆住点积引擎与 through 函数，度量是运行时值，只在 `convert_to_distances` 处生效。一份 kit 服务该标量的 inner、angular、euclidean 全部度量。

**误解六：以为 `quads_ladder` 在 dense/types.hpp 里有完整定义。** 那里只有前向声明。所有按标量列候选清单的特化在 `dense/ram_metric.hpp`，GPU 侧另在 `vram_nvidia_metric.cuh`。

**误解七：以为加一档要改选核代码。** 不用。写一份 kit、留一个空壳、在候选清单里插一行即可，`highest_kit` 与引擎都不动。

**误解八：以为 `tiles_ladder` 与 `quads_ladder` 是两套选法。** 不是。它们装的内核不同，但都用 `highest_kit` 这一种递归筛选。

**误解九：以为掩码含 haswell 位就会选 haswell 档。** 不一定。候选按清单顺序问，先命中者胜；`intel_skylake_k` 同时含 haswell 位，但 skylake 候选排在前面，所以选 skylake。是"顺序优先"，不是"最强位优先"。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/dense/types.hpp` | `quads_ladder` / `tiles_ladder` | 阶梯的前向声明与"读取顺序即优先级"的约定 |
| `include/usearch/dense/ram_metric.hpp` | `quads_ladder` 各特化 | 每份标量的 floor 与按强弱排列的候选清单 |
| `include/usearch/dense/ram_metric.hpp` | `bf16_serial_quads_kit_t` / `bf16_haswell_quads_kit_t` | floor 串行 kit 与完整/空壳两态的 haswell kit |
| `include/usearch/utilities/types.hpp` | `highest_kit` / `kit_compiled` | 递归筛选与空壳淘汰的全部逻辑 |
| `src/classes.hpp` | `cpu_class_t` / `numkong_capabilities_of` / `cpu_ladder_t` | class 到累积能力掩码的级联与 class 顺序 |
| `src/dense_kits.hpp` | `quads_kit_of` / `dense_ladder_dtypes_t` | 标量×class 的交叉选核入口 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`ram_metric.hpp` 中 `quads_ladder` 特化与 `utilities/types.hpp` 中 `highest_kit` 的实现，本页所有符号出处。
- [NumKong 数值内核库](https://github.com/unum-cloud/numkong)：`nk_capability_t` 能力位与 `NUMKONG_TARGET_*` 编译宏的定义来源。
- [SIMD 指令集演进（Wikipedia）](https://en.wikipedia.org/wiki/SIMD)：Haswell/Skylake/AVX-512 等 CPU 档位的能力背景。
- [C++ 模板元编程与 std::conditional_t（cppreference）](https://en.cppreference.com/w/cpp/types/conditional)：`highest_kit` 递归筛选所依赖的编译期条件类型机制。

## 与主核 / AI 的关系

主核要为同一份数据在不同硬件上自动选核时，这一页给出三条可迁移的约束。

**第一，把优先级编码进顺序，而不是分数。** 一张有序候选清单加"从头取第一个命中"的递归，就能表达完整的优先级策略。给 agent 设计工具选择、模型路由、策略链时，有序列表比散落的权重更可读——调优先级就是调顺序，不必维护第二套数字。

**第二，未启用的选项留空壳，不删行。** 没编译的档留成只报能力位的壳，让选核逻辑在所有构建里形状一致。给 agent 设计插件注册时同理：未安装的插件至少要能报出自己需要什么能力，而不是从清单里消失——这样调用方看到的是一份稳定的选项空间。

**第三，集中选择、分散消费。** 选核只在构造期一处发生，热路径只消费结果。给 agent 设计多后端执行时，把"选哪个后端"放在入口一次做完，内层循环只面对一个后端接口——性能与正确性都更好把控。同时要分清"候选"与"兜底"：`floor` 是全不命中时的最后保障，不是参与竞争的选项，写清单时别把它和第一个候选混为一谈。
