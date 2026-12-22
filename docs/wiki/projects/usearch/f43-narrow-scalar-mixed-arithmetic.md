---
project: usearch
feature: narrow-scalar-mixed-arithmetic
title: i4x2 与 u4x2：两个四位数装进一个字节
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [i4x2_serial_quads_kit_t, u4x2_serial_quads_kit_t, i4x2_haswell_quads_kit_t, u4x2_haswell_quads_kit_t, i4x2_icelake_quads_kit_t, u4x2_icelake_quads_kit_t, i4x2_neonsdot_quads_kit_t, u4x2_neonsdot_quads_kit_t, i4x2_v128relaxed_quads_kit_t, u4x2_v128relaxed_quads_kit_t, quads_ladder, invoke_scores_, a_quads_kit]
  - path: include/usearch/utilities/types.hpp
    symbols: [dtype_t, dtype_bits, dtype_bytes, i4x2_k, u4x2_k]
  - path: include/usearch/dense/types.hpp
    symbols: [dtype_of, nk_i4_k, nk_u4_k]
  - path: c/usearch/types.h
    symbols: [usearch_scalar_i4x2_k, usearch_scalar_u4x2_k]
  - path: test/dense/ram_u4.cpp
    symbols: [test_ram_metric]
---

# i4x2 与 u4x2：两个四位数装进一个字节

## 先讲个场景

一个一百二十八维的嵌入向量存成 `f32` 要 512 字节，存成 `bf16` 要 256 字节。可当库的规模大到内存放不下、带宽成了瓶颈，有人就会想：每个维度其实只需要十六个档位，四位就够用了——于是把两个维度塞进同一个字节，一个字节的低四位与高四位各管一个维度。`i4x2` 与 `u4x2` 就是这两种极端压缩的标量。它们不是 USearch 独创的原料，而是 NumKong 提供的标量；USearch 做的是把它们接进自己的 dtype 词表、档位阶梯与打分核，并在每个档位上给出一份把“载入、累加、定型、换距离”绑在一起的结构体，每个成员只是一个指回 NumKong 的仿函数指针。一组这样的绑定就是一档套件。下面先看一个字节的位布局，再顺着一次打分看这两类标量为什么省内存、又为什么更费算术，以及到哪一步就把位宽还给三十二位。

<figure class="wiki-viz" data-viz="usearch-f43-nibble-layout" data-kind="struct-layout" data-title="四位数成对打包：一个字节里的两个维度"></figure>

## 一句话职责

`i4x2` 与 `u4x2` 是四位数成对标量：一个字节里有“两个逻辑维度”，最低四位一个、最高四位一个；USearch 在 `dtype_t` 里分别叫 `i4x2_k` 与 `u4x2_k`，在 C ABI 里是 `usearch_scalar_i4x2_k` 与 `usearch_scalar_u4x2_k`。`ram_metric.hpp` 为两者各给出一套 `*_quads_kit_t`（串行、Haswell、Ice Lake、Arm UDOT、WebAssembly relaxed），每个套件只是把 NumKong 的 `nk_dot_*` 仿函数与载入、尾部、规范化、换距离函数绑在一起；解包与累加的实际算术由 NumKong 完成。

## 机制是什么

### 一个元素、一个字节，不是同义词

`dtype_bits` 对 `i4x2_k`、`u4x2_k` 返回 4，对 `i8_k`、`u8_k` 返回 8，对 `bf16_k`、`f16_k`、`u16_k` 返回 16。是“每条逻辑维度占几位”，不是字节宽。`dtype_bytes` 只在位数是 8 的整数倍时给结果，四位家族拿到 0——因为它们没有独占整字节。命名的 `x2` 对应字节内的两个半字节；[utilities/types.hpp 的分类注释](<D:/opensource-repos/vector/usearch/include/usearch/utilities/types.hpp#L783>)把它归入“packed families”。

### 两类标量的唯一差别是符号

布局完全一样：一个字节 = 低四位 + 高四位，两个值各自作为一个四位数。无符号时值域 0..15；有符号时最高位是符号位，值域 −8..7。因此 `i4x2` 的 0xF 是 −1，而 `u4x2` 的 0xF 是 15；同一个字节在两类之间切换时，位都不变、解释变了。USearch 不去写这两套解释，而是在 `dense/types.hpp` 里把 usearch 的 `dtype_t` 映射到 NumKong 的 dtype：`i4x2_k` 对应 `nk_i4_k`、`u4x2_k` 对应 `nk_u4_k`；之后一切按 `nk::i4x2_t` 与 `nk::u4x2_t` 的套件走。

### 五个档位，各自是套件

`quads_ladder<nk::i4x2_t, caps_>` 与 `quads_ladder<nk::u4x2_t, caps_>` 是两份候选列表，各列五个套件，与 `i8`、`f16` 等标量的写法一样：串行参考、Ice Lake、Haswell、Arm NEON dot-product、WebAssembly relaxed SIMD。每个套件就是一组 `static constexpr` 成员：

```cpp
struct i4x2_serial_quads_kit_t {
    static constexpr nk_capability_t capability_k = nk_cap_serial_k;
    using scalar_t = nk::i4x2_t;
    using accumulator_t = nk_dot_i4x16_state_serial_t;
    using step_vec_t = nk_b64_vec_t;
    using finalized_vec_t = nk_b128_vec_t;
    static constexpr auto init_accumulator = nk_dot_i4x16_init_serial;
    static constexpr auto update_accumulator = nk_dot_i4x16_update_serial;
    static constexpr auto load_step = nk_load_b64_serial_;
    static constexpr auto load_tail = nk_partial_load_b4x16_serial_;
    static constexpr auto reduce_accumulators = nk_dot_i4x16_finalize_serial;
    static constexpr auto angular_from_dot = nk_angular_through_i32_from_dot_serial_;
    static constexpr auto euclidean_from_dot = nk_euclidean_through_i32_from_dot_serial_;
    static constexpr auto compute_norms = nk_reduce_moments_i4_serial;
    static constexpr std::size_t step_dimensions = 16;
};
```

整段结构体内容就是一张“把哪些 NumKong 仿函数接到哪些槽位”的配线表，没有一行自己算。`switch` 挑档由 `highest_kit` 完成，之后 `invoke_scores_` 只需面对 `kit_` 这一份统一形状。

### `step_dimensions` 是步长，不是标量宽度

串行 i4x2 套件 `step_vec_t = nk_b64_vec_t`（64 位，一个标量单元 8 位、含两个半字节）、`step_dimensions = 16`：16 个四位维度正好 64 位，所以 `load_step` 是 `nk_load_b64_serial_` 一次载一个字。Haswell 是 `step_vec_t = nk_b128_vec_t`、`step_dimensions = 32`；Ice Lake 是 `nk_b512_vec_t`、`step_dimensions = 128`；NEON UDOT 是 `nk_b128_vec_t`、`step_dimensions = 32`；WebAssembly relaxed 是 `nk_b128_vec_t`、`step_dimensions = 32`。`step_dimensions` 由“向量宽度 ÷ 每位占 4 位”得出，直接决定 `invoke_scores_` 的循环按多宽推进，以及循环余下的位数怎么走 `load_tail`（`nk_partial_load_b4x16_serial_` 或对应宽度版本）。u4x2 套件的成员与之对称：同样 `step_dimensions`，只是换成 `nk_dot_u4x*` 系列的仿函数与 `nk_reduce_moments_u4_*`。

## 数据结构长什么样

把一个 i4x2 向量想象成字节流。它没有逐维度的对齐边界，四位的元素与四位的元素紧邻，每两个才共用一个存储单元。下图把这个映射按“每 8 位一个字节、每个字节拆高低两个半字节”摆出来：

```text
字节流（128 维 → 64 字节）：
  byte[0] = (d1 << 4) | d0        字节内的位: [d1:4][d0:4]
  byte[1] = (d3 << 4) | d2
  ...
  byte[63] = (d127 << 4) | d126
   每个 d_i 是 4 位位模式：u4x2 里它是 0..15；i4x2 里最高位为符号位，值域 -8..7
```

换一个角度看同一条布局会更容易：`dtype_bits` 给出的是“每条维度让出多少位”，`values_per_element<u4x2_t> = 2` 给出的是“一个标量对象里有多少个值”。两个量合起来就是“一字节两个维度”的全部。索引里的行宽因此是 `ceil(dimensions × 4 / 8)`，即 128 维得到 64 字节：

```text
按 dtype_bits 算的紧排行宽（128 维）：
  bf16 / f16 / i16   16 位 → 256 B
  i8  / u8            8 位 → 128 B
  i4x2 / u4x2         4 位 →  64 B
```

这张图里的条是按字节等比例画的，不是真实数据。由 `dtype_bits` 还能看出每档的“档位数”：4 位给 16 级，8 位给 256 级，16 位给 65,536 级——同一条向量，位数每退一档，能表示的取值数就少一个数量级。这正是下面“关键取舍”要展开的代价的根源。另有一个容易混的尺寸量：`step_vec_t` 是“一次载入几个标量单元”，对串行四位套件是一个 `nk_b64_vec_t`，即 8 个标量单元 = 16 个逻辑维度；对 Haswell 是一个 `nk_b128_vec_t`，即 16 个标量单元 = 32 个逻辑维度。字节数除以位宽，再按每单元两个维度换算，就是 `step_dimensions`。也就是说，一次载入涉及的一个“字”不是一维，而是一组紧邻的维度：串行档一次八个字节、十六个维度，AVX2 档一次十六个字节、三十二个维度，冰湖档一次六十四字节、一百二十八个维度。

还有一层是累加器的形状：`accumulator_t` 的实例不是一个整数，而是 `nk_dot_i4x16_state_serial_t` 这类“状态型”，它要在若干次载入与累加之间保留中间值，直到 `reduce_accumulators` 才收成点积。“一步载入、一步累加、最后收口”这三层状态分别活在 `step_vec_t`、`*_state_*_t`、`finalized_vec_t` 里，读者若把它们当成同一个变量，就会误解一次调用里到底变了什么。

标量单位与这套行宽账之间还差一层“补齐”：索引里的行并不是按四位精确紧排的，而是补齐到每个套件的 `step_dimensions` 的整数倍，好让 SIMD 一次载入整个步长。于是 128 维在串行档（步长 16）下正好 8 个步长、没有多余；在 Haswell 档（步长 32）下正好 4 个；在冰湖档（步长 128）下正好 1 个。维度只要不是步长的整倍，最后一步就要走 `load_tail` 载入不足一个步长的尾部，并把实际维度数一起传给 `update_accumulator`，由 NumKong 决定尾部怎么算。这个“紧排多少字节”与“补齐到几步”的分离，是理解这段行宽算术的关键。

## 怎么实现的

### USearch 侧的接线：命名、映射、档位、收尾

先从名字走一遍。`dtype_t` 里两个成员 `i4x2_k` 与 `u4x2_k` 声明在 [utilities/types.hpp](<D:/opensource-repos/vector/usearch/include/usearch/utilities/types.hpp#L695>)；`dtype_bits` 把它们与其他“四位家族”一起归到 `return 4;`；`dtype_named` 按名字析出，`c/*/types.h` 的枚举 `usearch_scalar_i4x2_k` 与 `usearch_scalar_u4x2_k` 则给 C API 用。`dense/types.hpp` 的 `dtype_of` 把 `nk_i4_k` 映射成 `i4x2_k`、`nk_u4_k` 映射成 `u4x2_k`——也就是说，NumKong 里叫 `i4` 的标量，在 USearch 的对外词表里统一写作 `i4x2`，提示读者它每字节含两个值。

再往上，`ram_metric.hpp` 就是接线：`i4x2_serial_quads_kit_t`、`i4x2_haswell_quads_kit_t`、`i4x2_icelake_quads_kit_t`、`i4x2_neonsdot_quads_kit_t`、`i4x2_v128relaxed_quads_kit_t` 及其 u4x2 对应物，都在 `#if NUMKONG_TARGET_*` 的守卫下定义。每个套件的成员我之前已经列过。一个 USearch 未曾额外做的事情是：这些 target 宏关闭时，套件仍有定义，但只留 `capability_k` 与 `compiled_k = false`——`quads_ladder` 的候选列表因此保持一份，不必散落条件编译。

套件之上是 `quads_ladder<nk::i4x2_t, caps_>`（caps 得有 CPU 能力位）与 `quads_ladder<nk::u4x2_t, caps_>`，各自用 `highest_kit<caps_, 五个套件…>::type` 挑出当前构建里可用且最高档的套件。这与 f22 讲的整条阶梯同形，没有为四位标量单开一条路。

### `invoke_scores_` 怎样用这份配线

`invoke_scores_` 对任何 `a_quads_kit` 一视同仁。逐步读它对四位的用法：

```cpp
std::size_t const total_dimensions = query.size();
std::size_t const tail_dimensions = total_dimensions % kit_::step_dimensions;
std::size_t passed_dimensions = 0;
for (; passed_dimensions + kit_::step_dimensions <= total_dimensions;
     passed_dimensions += kit_::step_dimensions) {
    std::size_t const value_offset = passed_dimensions / dims_per_value;
    kit_::load_step(query_base + value_offset, &query_step_vec);
    for (std::size_t lane = 0; lane != fan_out_; ++lane) {
        kit_::load_step(candidates[lane].data() + value_offset, &candidate_step_vec);
        kit_::update_accumulator(&accumulators[lane], query_step_vec, candidate_step_vec,
                                 passed_dimensions, kit_::step_dimensions);
    }
}
```

`dims_per_value` 取 `nk::dimensions_per_value<scalar_t>()`，对四位标量是 2；`total_dimensions` 是逻辑维度数（这儿是 128 这种），`step_dimensions` 对串行套件是 16。里层每次走 `step_dimensions` 个维度，`value_offset` 是把维度换算成标量单元后的偏移。**载入与更新分开**：`load_step` 把一块维度搬到向量寄存器型的 `step_vec_t`，`update_accumulator` 把它累加到 `accumulators[lane]`，还带上当前已经走过的维度数与这一步的宽度——最后这两个参数是为了让 NumKong 知道在尾部如何处理。这种“往返都只经这两个仿函数”的安排，正是 `invoke_scores_` 无需为每种标量分支的根因。

循环结束后：

```cpp
if (tail_dimensions) {
    std::size_t const value_offset = passed_dimensions / dims_per_value;
    kit_::load_tail(query_base + value_offset, &query_step_vec, tail_dimensions);
    ...
}
kit_::reduce_accumulators(&accumulators[0], &accumulators[1], &accumulators[2], &accumulators[3],
                          total_dimensions, &dot_products_vec);
```

`load_tail` 走了另一组仿函数：i4x2 各档的尾部是 `nk_partial_load_b4x16_serial_`（或相应宽度版本），它负责当 `tail_dimensions` 不是 `step_dimensions` 的整倍时补齐最后那一段。`reduce_accumulators` 把四格累加器收成一个 `finalized_vec_t` 的点积向量。u4x2 的 `.dtype` 虽然是 `nk_u4`，但注释明言点积 lanes 仍最终落成 `i32`，因为乘积要带号（详见下一节）。

### `accumulators` 为什么是 i32 而不是 4 位

`quads_compensated` 对 u4x2 与 i4x2 是假——它们没有像 i8 的点积那种补偿项。真正决定累加器宽的是数值范围：单个四位乘积最大 12×12 = 144（无符号四个值 15×15=225），累加 128 维就到几千，任何 4 位或 8 位类型都装不下。`i4x2_icelake_quads_kit_t` 的累加器是 `nk_dot_i4x128_state_icelake_t`，`reduce_accumulators` 的最终 `finalized_vec_t` 是 `nk_b128_vec_t`——一个 128 位的向量里装若干 i32。所以“极致压缩”只在**存储与载入**这一段成立，**运算**这一段升回了 32 位。

### 有符号四位的“符号扩展”：谁在做

这是本页最容易被误读的一点。选题清单说“解包、符号扩展到更宽整型、累加的三步流程”。但从 USearch 源码看，**没有一行手写的符号扩展**：`i4x2_serial_quads_kit_t::load_step` 指向的是 `nk_load_b64_serial_`，`update_accumulator` 指向 `nk_dot_i4x16_update_serial`；真正的半字节解包、把有符号半字节的符号位铺满高位、再乘加，全部发生在 NumKong 的这两个函数里。USearch 侧能核到的只是这些名字与类型（`nk::i4x2_t`、`nk_dot_i4x16_state_serial_t` 等）——NumKong 的源码不在本仓共享目录里，本页不引用它的实现细节。

因此有符号比无符号“贵一点”的直觉是对的、但落点在别处：编译器拼出的解包/累加指令不同（要处理符号位），而不是 USearch 的模板里多一次整形扩展——后者由参数 `scalar_t` 决定是否走到那条指令。

两组套件的差别不是计算顺序，而是每个函数的“硬件语义”换了：Haswell 与 Ice Lake 的 `nk_dot_i4x32_update_*`、`nk_dot_i4x128_update_*` 在更宽的 SIMD 向量上做同一件半字节乘积与累加，Arm 用 `nk_dot_i4x32_update_neonsdot`（UDOT 指令族），WebAssembly 用 `nk_dot_i4x32_update_v128relaxed`。`settle`（收尾）之前，各档的累加器状态规模不同（i4x16 / i4x32 / i4x128），到 `reduce_accumulators` 之后统一成一个 `finalized_vec_t`，再统一换距离。套件名称里 `i4x16`、`i4x32`、`i4x128` 的后缀说的就是这个位宽：16 位是 64 位向量的一个 i4 块，32 是 128 位向量、128 是 512 位向量。

档位之上还有一层“哪个套件能用”的筛选：`highest_kit` 在候选列表里挑出本构建已编译、且能力位在当前 `caps_` 里被接受的那个。源码在 `quads_ladder` 的注释里把这个优先次序与“rdtsc 之类的运行时探测不参与”说得很清楚：每个构建的指令集合由编译期能力位决定，没有运行期的 if-else。`caps_` 像是“这机器允许用什么”，候选列表的次序是“能用就优先用哪个”；`highest_kit` 的递归写法是取第一个 `kit_compiled<head_>` 为真且 `caps_` 与 `head_::capability_k` 有交集的类型，找不到就退到 `floor_`。四位标量在这里没有特殊待遇，与 `i8`、`f16` 等共用同一套 `highest_kit` 机制。

### i8/u8 的对比：为什么只有四位最贵

作为对照，`i8` 家族走 `nk_dot_i8_*`，其累加器同样 i32，但 8 位元素每条已是一个字节，没有半字节的拆分；`u1x8` 家族的思路则是用二进制 AND + popcount 直接把乘积变为计位（f25 讲）。四位正卡在两者之间：比八位多一次解包（每字节拆两半），比一位多真正的乘法（不是计位）。这就是为何 `quads_ladder` 为四位标量也准备了一整套 Haswell/Ice Lake/NEON/WebAssembly 分支，而不是让它们走普通整数路线。

### 三档存储的对照

<figure class="wiki-viz" data-viz="usearch-f43-narrow-scale" data-kind="space-scale" data-title="四位数、八位数、十六位数：同一向量的内存份额"></figure>

## 一次操作里数据怎么变

用 1 路 16 维点积，串行 i4x2，两个向量都是 8 字节。先从“值”的角度看（每个维度是 −8..7 的有符号数）：

```text
维度   0    1    2    3   …   15
query  -3    7    ...                   （0xD7 的低半字节 0x7=7、高半字节 0xD=-3）
cand   -4    4    ...                   （0xC4 的低半字节 4、高半字节 −4）
```

1. **载入**：`load_step` 一次把 8 字节读入 64 位的 `step_vec_t`（`nk_b64_vec_t`）。这一步没有任何算术，只是搬位；两个向量各一次。
2. **更新**：`update_accumulator` 拿到 query 与 candidate 的 64 位，把每个字节的两个半字节解出来。无符号路径直接把两个半字节当 0..15；有符号路径把半字节的最高位认作符号，并在更宽的单位里做有符号乘加。对 0xD7 与 0xC4 而言，两个半字节的解是 (−3, 7) 与 (−4, 4)，乘积 12 与 28。
3. **累加**：该维度对的乘积相加得 40，进入四路累加器之一（`nk_dot_i4x16_state_serial_t`，每 lane 一个 i32 量级）。16 维全算完，这一路的总和是一个 i32。
4. **收尾**：`reduce_accumulators` 把四格收成 `dot_products_vec`；随后 `convert_to_distances` 通过 `angular_from_dot`（即 `nk_angular_through_i32_from_dot_serial_`）或 `euclidean_from_dot`（`nk_euclidean_through_i32_from_dot_serial_`）把 i32 点积换成 f32 距离。`invoke_scores_` 返回 `scores_result`，`dots` 与 `distances` 各四格。

图里把这条链串起来：

<figure class="wiki-viz" data-viz="usearch-f43-nibble-flow" data-kind="flow-chart" data-title="解包、扩展、累加：一个 i4x2 块的串行三步"></figure>

若把标量改成 `u4x2`，第 2 步的半字节解释换成 0..15（0xD7 = (13, 7)，0xC4 = (12, 4)），点积变 13×12 + 7×4 = 156 + 28 = 184；其余步骤不变，套件换成 `nk_dot_u4x16_state_serial_t` 一族。**数据本身一个字都不变，变的是怎么读它。** 若换成无符号但要算欧氏距离，还需要各自的 `compute_norms`（`nk_reduce_moments_u4_serial`）与 `euclidean_from_dot`，把点积换算成 `||a−b||² = ||a||² + ||b||² − 2·a·b`；这一步在 `invoke_scores_` 里统一由 `convert_to_distances` 完成。换距离需要两个范数——所以在 `stores_norms()` 为真的度量下，索引还会为每个节点额外存一份 `vector_norms_t`（含 sum 与 sumsq）。这也是为什么四位标量省下的是“向量行”的字节，范数那一列另算：它每节点固定一个值，不随 `dtype_bits` 缩水。读到这里可以算一笔账：对一条补齐后 64 字节的 i4x2 行，范数那列若每节点占 8 字节，则总占用是每节点 72 字节而不是 64 字节；纯内存账要按实际存了哪些列加总，不能只拿行宽乘节点数。 整条数据链上只有存放的字节与最后返回的 `distances` 是可见的，中间 `step_vec_t`、`accumulators`、`dot_products_vec` 都只是寄存器里过客：它们不进任何索引结构，不参与持久化，也不随结果带出，能看到的只有两个 `scores_result` 的成员数组。这也是为何同一段 `invoke_scores_` 循环体可以为五种指令档位共用：它看不到“四位长什么样”，只看到每次往 `update_accumulator` 递一个向量型与两个计数。

## 关键取舍

- **极致压缩换来的是解析成本。** 128 维 4 位是 64 字节，只有 ssd 或内存里 `bf16` 的 1/4。代价是每个维度只 16 个值，需要量化；且每条维度都要从半字节里拆出、符号扩展、升宽到能累加的类型。`step_dimensions` 往往较长（串行 16、AVX2 32、Ice Lake 128），正是因为“一次解包得多”才好摊薄固定成本。
- **累加与定型用宽类型。** 无论 4 位还是 8 位标量，点积都落到 i32（`nk_b128_vec_t` 装若干 i32），再由 i32 点积换成 f32 距离。窄只发生在读取与存放，不发生在加法上。
- **u4 与 i4 的代价不对称。** 无符号的半字节天生是 0..15，不需要符号扩展；有符号的要看最高位。两者布局相同、位数相同、内存相同，但解包那一段的指令不同。
- **能力档位是逐标量各自展开的。** `i4x2` 与 `u4x2` 都各有五档；但个别档位的范数核算不齐——例如 `i4x2_v128relaxed_quads_kit_t` 的 `compute_norms` 用了 `nk_reduce_moments_i4_serial`（注释明说 NumKong 在该档没有 4 位 moments 内核）。代价是 WebAssembly 上算范数时这一段没有对应 SIMD。
- **`step_dimensions` 是每档套件的属性，不是一个可调的调用参数。** `invoke_scores_` 从 `kit_::step_dimensions` 读出它，循环按它推进。把它改小并不会更省内存，只会让一次载入的位数不足；把它改大则可能超出 `step_vec_t`。所以选用哪个档位是编译期的事，运行期只能选“哪一档可用”，不能“改一步的宽度”。
- **“混合精度”中的混合不在一条指令里。** 四位标量、更宽的累加器、f32 输出这三者不是同一个类型。它们是沿着一次操作依次出现的三层，而非一条算术式里三种位宽混用；把 `i4x2` 的标量读成四位、累加读成三十二位、结果为单精度浮点，这三件事分别发生在解包前、乘法后与换距离时。
- **累加的位宽是最大值的约束，不是精度要求。** 128 维的 u4 最大乘积为 15×15×128 = 28,800，16 位有符号最大 32,767 已几乎顶满，再多维度就溢出；i32 是下限。这就是为什么 `dot_result_t` 在部分路径是 u32 而 `accumulators` 状态是 i32：中间态必须有符号、足够宽。

## 边界与常见误解

- **`i4x2` 与 `u4x2` 只是“两种位宽”吗？不是。** 它们的位布局完全一样，区别只在四位值的解释（一个是 −8..7，一个是 0..15）。USearch 的 `dtype_bits` 对两者都返回 4，`values_per_element` 对两者都是 2。
- **“解包、符号扩展、累加三步”是 NumKong 内部的步骤，不是 USearch 里的三条语句。** USearch 的 `i4x2_serial_quads_kit_t` 只做仿函数绑定：`load_step`、`update_accumulator`、`reduce_accumulators` 分别指向 `nk_load_b64_serial_`、`nk_dot_i4x16_update_serial`、`nk_dot_i4x16_finalize_serial`。本页不能从 USearch 源码里核实 NumKong 那些函数里的移位与掩码具体怎么写——共享仓库里 NumKong 以子模块引用（`cmake/usearch_siblings.cmake` 的 FetchContent），本地未拉取，本页的移位/符号扩展说明只作概念解释。
- **`dtype_bytes` 对四位标量返回 0 不是 bug。** 单个四位值没有独占整字节，所以字节数只能按行算：`ceil(dimensions × bits / 8)`。引用行宽请用 `packed_bytes` 一类的按位计算，而不是 `dtype_bytes`。
- **u4x2 的累加器不是无符号。** 注释里写得很明白：u4x2 的点积 lane 最终以 i32 收束（“even though dot_result_t is unsigned”），因为要留出与 i4 一致的最终类型且防溢出。不要把“无符号标量”误推到“无符号累加”。
- **内存省到 1/4 不等于速度也刚好四倍。** 实际省的是内存占用与带宽；每字节要拆两半、且没有 NVIDIA/AMX 的 4 位专用矩阵引擎（`tiles_ladder` 里四位只剩 `i4x2_sme_tiles_kit_t` 与 `u4x2_sme_tiles_kit_t`，是 Arm SME 档）。在 x86 上 4 位退回 quads 路径。
- **量化误差要另算。** 4 位只有 16 级，对 128 维的浮点向量做量化后，近邻排序会变；USearch 并没有因此自动补偿，是否重排要看调用方的 refine 配置。

## 源码落点

1. [类型与位宽](<D:/opensource-repos/vector/usearch/include/usearch/utilities/types.hpp#L783-L823>)：`dtype_bits` 对 `i4x2_k`/`u4x2_k` 返回 4、`dtype_bytes` 返回 0；同文件做着从名字到枚举、从枚举到名字的双向映射。
2. [NumKong 映射](<D:/opensource-repos/vector/usearch/include/usearch/dense/types.hpp#L140-L160>)：`dtype_of` 把 `nk_i4_k` 归到 `i4x2_k`，`nk_u4_k` 归到 `u4x2_k`。
3. [四个套件](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_metric.hpp#L2004-L2274>)：`u4x2_serial_quads_kit_t`、`u4x2_haswell_quads_kit_t`、`u4x2_icelake_quads_kit_t`、`u4x2_neonsdot_quads_kit_t`、`u4x2_v128relaxed_quads_kit_t` 与五份 `i4x2_*`，每份都只绑 NumKong 仿函数与常量。
4. [档位阶梯](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_metric.hpp#L2652-L2680>)：`quads_ladder<nk::u4x2_t, caps_>` 与 `quads_ladder<nk::i4x2_t, caps_>` 的五档候选列表。
5. [打分核](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_metric.hpp#L3607-L3696>)：`invoke_scores_` 的载入、更新、尾部、收尾、换距离，`step_dimensions` 与 `dims_per_value` 的用法。
6. [测试入口](<D:/opensource-repos/vector/usearch/test/dense/ram_u4.cpp>)：`test_ram_metric<nk::u4x2_t>` 验证 u4x2 的度量；`ram_i4.cpp` 是 i4x2 的同一套。

## 参考

- [USearch 源码](https://github.com/unum-cloud/usearch)：上述头文件与测试的出处。
- [NumKong](https://github.com/ashvardanian/NumKong)：`nk::i4x2_t`/`nk::u4x2_t` 及其 `nk_dot_i4x*`/`nk_dot_u4x*` 系列仿函数的实现所在；由 `cmake/usearch_siblings.cmake` 的 FetchContent 拉取。
- [Arm SME 与 Intel VNNI 的整数点积](https://arm-software.github.io/acle/main/acle.html)：解释四位/八位标量为何能借硬件点积累加来提速。
- [k-quants 与低比特量化的背景](https://arxiv.org/abs/2101.05693)：四位量化常见取值区间与误差来源。

## 与主核 / AI 的关系

大模型时代的向量库在做一个反直觉的取舍：精度不要最高，内存尽量少。`i4x2`/`u4x2` 就是把每维压到 4 位、每字节放两个维度的极致档。对像 ML 特征那样的向量，量化到 16 个值是可行的——它的原始精度本就不高，或后续会用原始向量重排。USearch 的贡献不是发明四位标量，而是在自己的量化阶梯里给这个档位留出位置：它能选中、能持久化、能打分，退而由调用方决定是否用 refine 弥补精度。

这给检索系统设计者的提示是：压缩档位的成本不在“算”，而在“解包与扩宽”——把半字节拆开、符号位铺满、升至能累加的类型，最后再降回 f32 距离。理解这条链，才能判断某个负载该采 `i4x2` 还是 `u4x2`（有符号 vs 无符号，内存相同、指令不同），以及为什么 `step_dimensions` 的选择与 SIMD 宽度、尾部处理是同一个权衡。在 AI 推理里，这对应权重的四位量化；在检索里，它对应“内存里先放一张不大准但极小的图，找到候选再用原始精度重排”。
