---
project: usearch
feature: mask-capability
title: highest_kit 与能力掩码的选核
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/types.hpp
    symbols: [highest_kit, kit_compiled]
  - path: src/classes.hpp
    symbols: [cpu_class_t, numkong_capabilities_of, cpu_class_compiled, cpu_ladder_t, cpu_ladder_floor_k]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [quads_ladder, u1x8_serial_quads_kit_t, u1x8_icelake_quads_kit_t, capability_k, step_dimensions]
  - path: src/lib.hpp
    symbols: [pick_cpu_ceiling, cpu_rung_fits]
  - path: test/dense/ram_indexes.hpp
    symbols: [test_ram_scan_configuration, a_testable_dense_cell, dense_cell_admitted, needs_kit_target_k, needs_capabilities_k]
---

# highest_kit 与能力掩码的选核

## 先讲个场景

持续集成的 runners 是一批普通的 x86 虚拟机，没有 AVX-512，更没有 AMX 与 XPB 宽向量单元。但项目要为 Intel Ice Lake、AMD Genoa、Apple M2 等一长串 CPU 档各编一份距离核，并保证每一档的逻辑都正确。如果选核靠运行时 CPUID 探测，那么 CI 永远只能跑到串行档——那些昂贵的能力档内核一行都测不到，改正了错误也无人知晓。USearch 的处理方式是把"在哪一档上跑"变成一个显式输入：测试代码直接把一个 CPU class 写进模板参数，`numkong_capabilities_of` 把它翻译成能力掩码，`highest_kit` 只根据这个掩码挑核，从头到尾不碰机器。于是同一份二进制、同一段测试代码，换一个模板参数就能验证另一档内核，不需要那档硬件。这一页讲清楚这套"掩码驱动、与机器无关"的选核是怎么支撑可测试性的，以及它与真正上机探测的运行时路径怎样分工。

## 一句话职责

`highest_kit<caps_, floor_, kits_...>` 只依据调用方显式给出的能力掩码 `caps_` 与每档内核声明的 `capability_k` 选核，绝不探测机器；`src/classes.hpp` 独立提供 class 到掩码的翻译，让测试与基准能用模板参数指定要验证哪一档。

## 机制是什么

### 掩码是输入，不是探测结果

选核函数 `highest_kit` 有两个模板特化：基例把候选耗尽时的结果定为 `floor_`，递归例对首候选问两句——`kit_compiled<head_>` 判断本构建有没有编这一档，`(caps_ & head_::capability_k) != 0` 判断掩码是否覆盖这一档的能力位。两句都真就选它，否则去掉首候选继续递归。这里没有任何一处调用 CPUID，也没有读运行时状态：`caps_` 是调用方传进来的编译期常量。换句话说，"这台机器到底支持什么"这件事根本不进入选核函数——函数只回答"给定这个掩码，哪档内核合规"。

### 测试路径与运行时路径分开

源码把两件事刻意分在两处。`src/classes.hpp` 的文件头注释写明它"从不问机器，所以测试、基准与设备内核单元可以只 include 它"——class 枚举、class 到 NumKong/StringZilla 掩码的翻译、本构建编了哪些 class 的登记，全在这里，且全部是 `constexpr`。真正需要探测机器的部分，比如 `pick_cpu_ceiling` 调用 `nk_capabilities_detected_cpu` 读取本机能力、驱动探测、等待器类型，都留在 `src/lib.hpp`。测试只 include 前者，就获得了"不依赖真机也能枚举所有档位"的能力；运行时才走后者，把探测到的能力与目标 class 取交集。

### 能力位来自 class，且沿继承链累积

`numkong_capabilities_of(cpu_class_t)` 把每个 class 映射成一串按位或的能力位：`intel_haswell_k` 返回 `nk_cap_serial_k | nk_cap_haswell_k`；`intel_skylake_k` 在 haswell 的基础上再或上 `nk_cap_skylake_k`；`intel_icelake_k` 又在 skylake 基础上或上 `nk_cap_icelake_k`。ARM 与 RISC-V 另起一串，`aws_g2_k` 是 serial 加 neon，`apple_m2_k` 追加 neonsdot/neonbfdot，`alibaba_c930_k` 是 serial 加 rvv 与 rvvbb。每一档都把父档的位带上，于是"强 class 隐含所有弱档可用"。调用方只要点一个 class，就同时声明了一整串能力，阶梯上的候选逐位去对照即可。

### 空壳让缺席的档仍可被点名

当某档因为 `NUMKONG_TARGET_*` 宏没打开而没进这一构建时，源码让该档的 kit 变成一个空壳：只保留 `capability_k` 与 `compiled_k = false`，没有标量类型、累加器与加载函数。`kit_compiled` 用 `!requires { requires !kit_::compiled_k; }` 识别它——正常 kit 没有这个成员，表达式为 true；空壳有且为 false，表达式取反后为 false。这样候选清单在所有构建里行数一致，选核代码不随构建变；某档即使没编译，也仍能被测试点名，只是会被 `kit_compiled` 这一问淘汰。这是"可测试性"的另一半：测试可以放心地模板实例化任意档，不会因为该档没编进来而编译失败。

<figure class="wiki-viz" data-viz="usearch-mask-capability-state-diff" data-kind="state-diff" data-title="不指定与显式指定能力掩码时的选核结果对比"></figure>

## 数据结构长什么样

### 能力位是一个位集

`nk_capability_t` 是一组按位独立的能力标志：serial、haswell、skylake、icelake、genoa、neon、v128、powervsx 等各占一位或几位。选核时对候选的判定只有一种形状——把掩码与候选声明的 `capability_k` 按位与，结果非零即可用。这种形状让"多给一位就跳档"成为自然结果：掩码里一旦多出某档的位，按优先级排在该档的候选就会首个命中，后面的低档再也看不到。反过来，少给一位就把该档排除。

### class 是一张有序清单

`cpu_class_t` 枚举了 serial、monoversioned、intel_haswell、intel_sierra、intel_skylake、intel_icelake、amd_genoa、intel_sapphire、intel_granite、intel_diamond、aws_g2、apple_m2、apple_m4、aws_g5、nvidia_vera、alibaba_c930、ibm_power10、wasm32_v128、wasm64_extended 等 class。`cpu_ladder_t` 把它们排成从强到弱的有序清单，`cpu_ladder_floor_k` 是兜底 class。测试与基准按这张清单逐个实例化，就覆盖了所有档位。`cpu_class_compiled` 逐 class 报告本构建是否编了对应变体，monoversioned 构建用它直接读 `nk_capabilities_compiled_cpu_mask()`。

### 候选清单是 floor 加一串 kit

以位标量为例，`quads_ladder<nk::u1x8_t, caps_>` 把 `u1x8_serial_quads_kit_t` 放在 floor 位置，后面依次列 `u1x8_icelake_quads_kit_t`、`u1x8_haswell_quads_kit_t`、`u1x8_neon_quads_kit_t`、`u1x8_v128_quads_kit_t`、`u1x8_powervsx_quads_kit_t`。每档 kit 都声明 `capability_k`（该档运行所需的能力位）与 `step_dimensions`（一轮步进的维度数）。串行档 `step_dimensions = 128`，Haswell 档同样是 128，Ice Lake 档用 512 位向量。选核只在这张清单上发生，引擎拿到 `kit_t` 后直接用它的累加器与加载函数，不再知道 class 是什么。清单还带来一种一致性：同一标量的所有度量共享一份 kit，因为 kit 打包的是点积引擎零件，角距与欧氏只是在点积结果上做不同的定型；所以掩码决定的是"用哪套点积引擎"，不是"用哪种距离"。测试只要确认 kit 选对了，该标量全系列度量的算术路径就都随之确定。

### 一张交叉表定位到 kit

`src/dense_kits.hpp` 的 `quads_kit_of<dtype_, cpu_class_>` 把两张维度交叉：`quads_ladder<typename nk::type_for<dtype_>::type, numkong_capabilities_of(cpu_class_)>::kit_t`。前半从 dtype 拿标量类型，决定查哪张清单；后半从 class 拿掩码，决定清单里哪档胜出。`tiles_kit_of`、`elementwise_kit_of`、`rmscast_kit_of` 与它并列，各查自己的阶梯但共用 `highest_kit` 这一种选法。理解一张交叉表就理解了整套机制。交叉表的两个输入彼此正交：换标量只动前半、不动掩码；换 class 只动后半、不动标量。这种正交性让"给某个标量加一档"与"给某个 class 改能力"成为互不干扰的两类改动，测试矩阵也因此可以按两维分别铺开——固定标量枚举所有 class，或固定 class 枚举所有标量。

| 维度 | 数据来源 | 是否探测机器 |
|---|---|---|
| 标量类型 | `nk::type_for<dtype_>::type` | 否 |
| 能力掩码 | `numkong_capabilities_of(cpu_class_)` | 否 |
| 是否编译该档 | `kit_compiled`（看 `compiled_k`） | 否 |
| 探测与封顶 | `pick_cpu_ceiling` | 是（仅运行时） |

## 怎么实现的

### 第一步：测试侧只引入 class 层

测试样式在 `test/dense/ram_indexes.hpp`：行为单元用 `quads_kit_of<dtype_, cpu_class_>` 定义索引类型，`cpu_class_` 默认是 `cpu_class_t::serial_k`，但可以被显式覆盖成任意 class。这条路径只依赖 `src/classes.hpp` 与 `src/dense_kits.hpp` 的类型别名，不调用任何探测函数。文件头注释把这些单元称为"某个 class 的 kit 在一种等待器或原子下跑出来的行为单元"——class 是模板参数，不是运行时变量。

### 第二步：把 class 翻成掩码

`numkong_capabilities_of(cpu_class_)` 对 class 做 `switch`：每个 `case` 返回一串累积的按位或，`default` 返回 `nk_cap_serial_k`，保证未知 class 至少有一个串行档可用。这一步是纯 `constexpr`，在编译期完成。测试代码显式给一个 class，就等于显式给了一组能力位——这就是"指定要验证哪一档"的全部动作。

### 第三步：highest_kit 逐候选判定

递归例 `highest_kit<caps_, floor_, head_, tail_...>` 对首候选先问 `kit_compiled<head_>`，再问 `(caps_ & head_::capability_k) != 0`。两问皆真，`std::conditional_t` 取 `head_`；否则对 `tail_...` 递归。候选顺序即优先级，第一个命中者胜出。这里没有循环、没有运行时分支——整条清单的选择在类型层面展开。

### 第四步：空壳档被淘汰但不报错

若首候选是未编译档，`kit_compiled` 为 false，第二问甚至不会被依赖——`std::conditional_t` 的递归分支照样是合法类型。空壳因为只有 `capability_k` 与 `compiled_k` 两个成员，永远不会因为没有 `scalar_t` 或累加器而触发编译错误。测试可以放心地实例化任意档：没编进来的档自动跳过，落到下一档或 floor。

### 第五步：两道测试门禁分别挡两种失败

`test_ram_scan_configuration` 先算 `constexpr nk_capability_t caps_k = numkong_capabilities_of(cpu_class_)`，再用 `a_testable_dense_cell<dtype_, kernel_, caps_k>` 判断该 (标量, 度量, 掩码) 组合有没有可测的 kit，不成立就 `skipped(needs_kit_target_k)`；随后用 `dense_cell_admitted<caps_k, fu::standard_atomic_ref>()` 判断该掩码下的同步原语是否可用，不成立就 `skipped(needs_capabilities_k)`。两道门禁把"本构建没编这档"与"这档需要的机器能力我没有"分开报告，测试人员一眼知道该改构建选项还是该换机器。

<figure class="wiki-viz" data-viz="usearch-mask-capability-flow" data-kind="flow-chart" data-title="能力掩码逐位与候选档位匹配的判定流程"></figure>

### 第六步：运行时路径才探测并封顶

真正上机运行时走的是另一条路。`pick_cpu_ceiling(usearch_cpu_class_t)` 先调 `nk_capabilities_detected_cpu` 读本机 compute 能力、`sz_capabilities_detected_cpu` 读字符串能力、`fu::cpu_capabilities()` 读同步能力，合成一个 `cpu_ceiling_t`。若调用方给了一个具体的 class，`cpu_class_of` 把它转成内部 class，然后把 ceiling 的三组掩码逐一与该 class 的能力取交集——`ceiling.compute &= numkong_capabilities_of(capped)`，字符串与同步位同理。这一步是"探测结果 ∩ 调用方声明"，而不是二选一。

### 第七步：没有可用档就显式拒绝

封顶之后，`pick_cpu_ceiling` 用一段折叠表达式遍历 `cpu_ladder_t`，检查是否有任何 `cpu_class_compiled(classes_)` 且 `cpu_rung_fits(classes_, ceiling)` 的档位。`cpu_rung_fits` 要求 `numkong_capabilities_of(rung) & ~ceiling.compute == 0` 且字符串、同步两组同样为零——即该档需要的能力 ceiling 全都有。一个都没有就返回 `unsupported_k`，错误信息是"No compiled class fits the CPU ceiling"。这是显式拒绝，不是偷偷降级到串行档：monoversioned 构建在老 CPU 上会在这里被挡下，而不是选出一个跑不动的核。

### 第八步：describe 回报实际选中的 class

测试工具 `tools/abi.hpp` 的 `picked_class(executor, cpu_class_ceiling)` 建一个临时索引、调 `describe`、读回 `described.cpu_class`。这给了可测试性一个可观测出口：给定 ceiling，实际选中的 class 是什么能被查询，而不是藏在模板里。基准由此能先确认自己测的确实是指定的那一档，再记录吞吐数字。

### 第九步：同一份二进制跑多档测试

把上面几步串起来：同一份构建，测试代码按 `cpu_ladder_t` 逐个实例化 `test_ram_scan_configuration<dtype, kernel, class>`。每个实例的 `caps_k` 不同，`quads_kit_of` 因此选出不同 kit；`a_testable_dense_cell` 决定这一档是否跳过，`dense_cell_admitted` 决定同步是否可用。整个循环里没有一次 CPUID 调用——测试覆盖的是"给定掩码时选核逻辑是否正确"，而非"本机能不能跑"。这正是简述说的"测试与基准可以显式指定要验证哪一档，不必依赖真机特性"。

### 第十步：能力掩码与 ceiling 的分工

要区分两处用途。`numkong_capabilities_of` 产出的是**声明**：它回答"这一档理论需要哪些位"，用于编译期选核与测试。`pick_cpu_ceiling` 产出的是**可运行上限**：它回答"这台机器加上调用方封顶后还剩哪些位"，用于运行时准入。前者喂 `highest_kit`，后者喂 `cpu_rung_fits`。混用会出错——把探测结果直接当模板参数，测试就又依赖真机了；把声明当准入，就可能选出机器跑不动的核。

<figure class="wiki-viz" data-viz="usearch-mask-capability-throughput-curve" data-kind="curve-plot" data-title="各档内核在维度增长下的吞吐趋势示意"></figure>

## 一次操作里数据怎么变

设一份构建编进了 u1x8 的串行、Haswell 与 Ice Lake 三档，索引标量是 u1x8。现在让调用方依次指定三个 class，看 `quads_ladder<nk::u1x8_t, caps_>` 的选核怎么变。

**class = serial_k。** `caps_k = nk_cap_serial_k`。候选第一项 `u1x8_icelake_quads_kit_t` 声明 `capability_k = nk_cap_icelake_k`，掩码不含该位，不命中；Haswell 档同样不命中；清单耗尽，基例返回 floor `u1x8_serial_quads_kit_t`，其 `step_dimensions = 128`，每轮用 128 位向量加载十六字节。测试走这一档不需要任何特殊硬件。

**class = intel_haswell_k。** `caps_k = nk_cap_serial_k | nk_cap_haswell_k`。Ice Lake 档仍不命中；Haswell 档命中（假设本构建编了它），`u1x8_haswell_quads_kit_t` 胜出，`step_dimensions = 128`，但加载函数换成 AVX2 的 `nk_load_b128_haswell_`。掩码里多出的那一位让选核跳过了串行 floor。

**class = intel_icelake_k。** `caps_k` 在 Haswell 的基础上再含 icelake 位。第一候选 Ice Lake 档命中，`u1x8_icelake_quads_kit_t` 胜出，累加器换成 512 位状态、`step_dimensions` 相应更大，一轮覆盖更多维度。注意 Ice Lake 的掩码也含 haswell 位，但优先级由清单顺序决定，Haswell 档不会再被看到。三档的加载函数也各不相同：串行档用通用 128 位加载，Haswell 档换成 AVX2 加载，Ice Lake 档用 512 位加载并处理尾部。索引内部按 `kit_t::step_dimensions` 把总维度切成整步加尾巴，整步循环用 `load_step`，尾巴用 `load_tail`——所以选出来的 kit 不只是"一个更快的实现"，而是连同加载、累加、归约、定型整套零件一起被选中。掩码改变的是这一整套零件的组合，不是某个孤立的函数指针。

| 指定 class | 掩码含哪些位 | 首个命中候选 | 结果 kit |
|---|---|---|---|
| serial_k | serial | 无，候选耗尽 | u1x8_serial（floor） |
| intel_haswell_k | serial \| haswell | u1x8_haswell | u1x8_haswell |
| intel_icelake_k | serial \| haswell \| icelake | u1x8_icelake | u1x8_icelake |

现在换一个场景：同一份构建没编 Ice Lake 档（该档是 `compiled_k = false` 的空壳）。即使指定 `intel_icelake_k`，`kit_compiled` 第一问就把空壳淘汰，Haswell 档成为首个命中者。测试不会崩在缺少标量类型上，而是落到下一档——这正是空壳机制对可测试性的贡献。反过来看，如果这一构建连 Haswell 也没编，两个 SIMD 档都被淘汰，结果回到串行 floor。于是同一段测试代码、同一个 class 参数，在不同构建下会落到不同的档，而每次都能通过 `a_testable_dense_cell` 与 `dense_cell_admitted` 两道门禁给出"跳过"或"实测"的明确结果，不会出现半途 substitution 失败。把这三个 class × 两种构建状态的组合并排看，选核逻辑只有一条——问编译了没、问掩码含不含、命中就选、候选耗尽就用 floor——变化的只是输入，不是规则。这种"规则不变、输入变"的性质，正是把选核做成可测试机制的核心。

## 关键取舍

**可测试性换来声明正确性的负担。** 选核只看显式掩码，测试因此不需要真机；但代价是调用方必须正确声明 class。声明错了，选出来的核可能与机器不匹配——运行时路径用"探测 ∩ 声明"的封顶动作来兜底：声明的能力超过机器时，交集把多余位去掉，再靠 `cpu_rung_fits` 拒掉不合规的档。测试路径没有这层兜底，因为测试本来就不上机，声明错了只会测到错的档，不会崩。

**编译期决策换来零运行时开销。** `highest_kit` 的递归全在类型层面，热路径里一次比较都不做。代价是模板实例化数量随 class 数 × 标量数增长，编译时间显著上升。这是 USearch 一贯的取舍——用编译期成本换运行时零虚调用。

**显式拒绝优于静默降级。** `pick_cpu_ceiling` 在没有档位可用时返回 `unsupported_k`，而不是偷偷回落到串行。这让"我指定了 Ice Lake 但这构建没编、机器也不支持"变成一条显式的错误，调用方能立刻看到并修正配置。静默降级会给出一个结果看似正常、实际跑错档的索引，排查成本高得多。

**优先级与清单顺序耦合。** 没有独立的优先级字段，谁写在前面谁优先。好处是不用维护第二份数据、不会出现两份数据打架；代价是调换两行就改变行为，读代码时必须意识到清单顺序即语义。测试按 `cpu_ladder_t` 枚举档位时，也依赖这张清单的顺序来覆盖从强到弱的全部档。

## 边界与常见误解

**误解一：以为选核会探测 CPU。** 不会。`highest_kit` 只看 `caps_`，`caps_` 来自 `numkong_capabilities_of(cpu_class_)`，全程编译期常量。探测只发生在 `pick_cpu_ceiling` 的运行时路径，而且探测结果还要与调用方声明取交集后才生效。

**误解二：以为测试必须跑在对应硬件上。** 不必。测试用模板参数指定 class，`quads_kit_of` 直接实例化该档的 kit，不需要那档 CPU。这正是简述强调的可测试性——同一份二进制、同一段测试代码覆盖所有编进来的档。

**误解三：以为未编译的档会从候选清单里删掉。** 不会。它们以空壳留在清单里，只提供 `capability_k` 与 `compiled_k = false`，由 `kit_compiled` 淘汰。这样清单形状恒定，测试点名任意档都不会编译失败。

**误解四：以为 class 只对应一个档。** 不是。`numkong_capabilities_of` 的返回值沿继承链累积，一个强 class 隐含所有弱档的位。指定 `intel_icelake_k` 同时也声明了 haswell 与 serial 位——只是清单顺序让更强的档先命中。

**误解五：以为 `needs_kit_target_k` 与 `needs_capabilities_k` 是同一回事。** 不是。前者表示"本构建没编这一档或该 (标量,度量) 组合没 kit"，后者表示"该档需要的同步能力当前原子_ref 不满足"。测试分别报告，指向不同的修复动作。

**误解六：以为 `step_dimensions` 越大吞吐一定越高。** 不是。它只是一轮步进的维度数，实际吞吐还取决于向量宽度、解包开销与数据维度。宽向量档在高维更有优势，低维时加载与归约的固定开销可能吃掉收益，这正是吞吐曲线会在某个维度出现交叉的原因。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/usearch/utilities/types.hpp` | `highest_kit` / `kit_compiled` | 编译期逐候选筛选与空壳淘汰 |
| `src/classes.hpp` | `cpu_class_t` / `numkong_capabilities_of` / `cpu_class_compiled` | class 枚举、掩码翻译、编译登记 |
| `include/usearch/dense/ram_metric.hpp` | `quads_ladder` / `u1x8_icelake_quads_kit_t` | 候选清单与各档 kit 的能力位 |
| `src/lib.hpp` | `pick_cpu_ceiling` / `cpu_rung_fits` | 运行时探测、封顶与档位准入 |
| `test/dense/ram_indexes.hpp` | `test_ram_scan_configuration` | 显式 class 的可测试性样式 |
| `tools/abi.hpp` | `picked_class` | 回报实际选中的 class |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`highest_kit`、`numkong_capabilities_of` 与各档 kit 的实现出处。
- [NumKong 张量库](https://github.com/unum-cloud/numkong)：`nk_capability_t` 能力位与检测 API 的定义处。
- [C++ `std::conditional_t`（cppreference）](https://en.cppreference.com/w/cpp/types/conditional)：`highest_kit` 递归筛选依赖的编译期条件类型机制。

## 与主核 / AI 的关系

**对测试工程的价值**：把"在哪一档上跑"做成显式输入，CI 就能在没有昂贵硬件的情况下覆盖所有档位的内核逻辑。这种"能力声明与机器探测分离"的设计，是任何有多套 SIMD/加速内核的系统都值得借鉴的——否则边缘档位永远测不到。

**与主核的对照**：主核（多模态数据库内核）用 `EXPLAIN ANALYZE` 报告实际选了哪条执行路径，USearch 用 `describe` 回报实际选中的 class。两者都让"路径选择"可观测，但 USearch 的选择在编译期完成、运行时只是消费结果；主核的选择在运行时做出。前者省开销，后者更灵活——这是编译期分派与运行时分派的经典取舍。

**对 agent 工程的启示**：并行中间状态、执行路径与资源状态都要可观测；把声明与探测分开，既能脱离硬件做验证，又能在上机时用一个交集动作兜住"声明超过机器能力"的风险。两者缺一不可。
