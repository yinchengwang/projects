---
project: usearch
feature: kernel-trampoline
title: 内核 trampoline：加载、更新、定型三步编排
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [invoke_under_target_, invoke_scores_, scores_loop_, score_step_loop, quads_compensated, convert_to_distances, a_quads_kit, step_dimensions]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [scan_scorer, quads_scorer, tiles_scorer, quads_kit_t]
  - path: include/usearch/dense/types.hpp
    symbols: [vector_norms]
  - path: include/usearch/utilities/types.hpp
    symbols: [default_alignment_k, object_prefetcher, highest_kit, quad_lanes_k]
  - path: src/dense_kits.hpp
    symbols: [quads_kit_of, tiles_kit_of]
  - path: src/dense_specializations.cuh
    symbols: [dense_variants_of, dense_class_tables]
---

## 先讲个场景

一个查询在图上走了很多跳，每次都要把查询向量和几个候选比出距离。这些候选可能来自 Haswell、Skylake、Genoa、NEON。各代的向量寄存器宽度、点乘指令、整数补偿方式都不同；若每条微架构路径各写一遍循环，加载、尾部处理、范数修正、预取和度量换算会重复五六遍，改一处口径就要改五处。USearch 把这些会变的东西收进「kit」：kit 只声明一组具体指令和少量常量，真正的流程只有 `invoke_scores_` 一份。写料要看懂的是这唯一一份流程的步骤顺序，以及套在它外面的那层 `invoke_under_target_` 如何让编译器愿意把 kit 里的 inline 函数进一步内联进循环。否则同一份流程在各个 kit 下不会真的展开为一段紧凑的机器码，调用点也只能在函数边界来回跳。这样一来，即使 kit 写对了，每次比较仍然要走函数调用的入口和出口，循环中的寄存器也会被保存和恢复。

<figure class="wiki-viz" data-viz="usearch-f36-trampoline-sequence" data-kind="sequence-diagram" data-title="一次内核调用里加载、累加、定型、换算的编排时序"></figure>

## 一句话职责

`invoke_scores_` 是 load、update、finalize、through（度量通过）、prefetch（及 demote）这一组步骤唯一的编排地。`invoke_under_target_` 是按 kit 的 `capability_k` 选定的编译目标域入口，它在同一份源码里用函数级 target 属性把编排包进特定的指令域，使内联可行；它不分配状态、不改数据，也不在运行时做任何查表。两者合起来构成“内核 trampoline”：调用点只传类型与视图，流程和指令选择由这一层收拢。

## 机制是什么

### kit 是内核档，不是完整距离函数

先看它读什么。`a_quads_kit` 概念规定了模板常量必须暴露的成员：`scalar_t`、`accumulator_t`、`step_vec_t`、`finalized_vec_t`，以及 `init_accumulator`、`update_accumulator`、`load_step`、`load_tail`、`reduce_accumulators`、`compute_norms` 和 `step_dimensions`；若是二值或低位宽的 bits kit，还要 `hamming_from_dot`、`jaccard_from_dot`，其余情况则要 `angular_from_dot`、`euclidean_from_dot`。这些成员大多是指向 NumKong 内核的 `constexpr auto` 静态成员，不是运行时函数指针表。举个真实的 kit：`bf16_skylake_quads_kit_t` 有 `step_dimensions = 32`、累加器 `nk_dot_bf16x32_state_skylake_t`，`load_step` 取 `nk_load_b512_skylake_`，`reduce_accumulators` 取 `nk_dot_bf16x32_finalize_skylake`；`bf16_genoa_quads_kit_t` 同样 32 维一步，`capability_k` 是 `nk_cap_genoa_k`。这两个 kit 在流程眼里是同一形状：都是四槽 Accumulator、一次读 512 位输入；数值语义的差异留在最终的 `angular_from_dot` / `euclidean_from_dot` 上。

因此 kit 的职责不是提供 `distance()`，而是给编排提供“怎么加载、怎么累加、怎么定型、怎么把内积变成度量”的零件。编排为何能只写一次？因为这些成员的签名被预先约定，`invoke_scores_` 只用这些固定接口。阶梯 `quads_ladder<scalar, caps>::kit_t` 由 `highest_kit` 在编译时挑一个具体 kit 类型；同一个 dtypes 的各个档只不过是选择列表里不同位置的候选。未被构建编译的档是带有 `capability_k` 和 `compiled_k = false` 的桩，递归跳过后落到下一档，最底是 serial。

### 五件事在一段流程里

在 `invoke_scores_<fan_out_, kit_, prefetcher_type_>` 里，顺序是固定的，且每一步的实现属于 kit：

1. 准备四槽累加器：`alignas(64) accumulator_t accumulators[quad_lanes_k]`，对四槽各调 `kit_::init_accumulator(&accumulator)`；哪怕 `fan_out_ = 1`，四个槽也全部初始化，因为 NumKong 的 `reduce_accumulators` 的 ABI 固定读四份状态，只有零号槽的结果被返回。
2. 对齐维循环：用 `total_dimensions % kit_::step_dimensions` 得到尾长，主循环按 `passed_dimensions += kit_::step_dimensions` 推进。每次先 `kit_::load_step(query_base + value_offset, &query_step_vec)` 装入查询的一步，再对 `lane` 从 0 到 `fan_out_` 的每个候选装入它的一步并调 `kit_::update_accumulator(&accumulators[lane], query_step_vec, candidate_step_vec, passed_dimensions, kit_::step_dimensions)`。`value_offset` 由逻辑维除 `dims_per_value` 得来，所以对一位多值的打包 dtype 也成立。
3. 预取属于下一步：循环后段检查 `prefetcher_type_::prefetches_k`，只在 `value_offset * sizeof(scalar_t) % default_alignment_k == 0` 时对 `next_candidates[lane]` 的对应地址调 `prefetcher.prefetch(..., default_alignment_k)`。也就是预取的是“下一组要评分的候选”，不是当前的；这是流水线提前量。
4. 尾块：若 `tail_dimensions` 非零，用 `kit_::load_tail` 读不足一步的查询和候选，再把原 `passed_dimensions` 与 `tail_dimensions` 传给 `update_accumulator`。尾块不是另写一套乘积，而借用同一个 kit 的尾加载函数与累加函数。
5. 四槽定型与度量换算：四个累加器一起交给 `reduce_accumulators` 产出 `dot_products_vec`；若 `quads_compensated<kit_>` 则归约签名多带 `query_norms.sum` 和候选 `sum` 的四个 `dot_result_t`；再填候选 `sumsq` 和查询 `sumsq`，`convert_to_distances(kernel, dot_products_vec, query_norms.sumsq, candidates_sumsqs)` 按运行时的 `kernel` 选角度、欧氏或点积；最后只把前 `fan_out_` 个有效通道复制入 `scores_result` 的 `dots` 与 `distances`。demote 不在主循环里；这个函数本身不做缓存降级，缓存提示另由走图或扫描调用点按行预取或别名复用去处理。

## 数据结构长什么样

先看流程要用到的数据。它们都是很小的栈对象或视图，没有为调度另建的结构：四槽累加器数组承载并行部分和，两个 step 向量是每次循环加载数据的暂存，一个 finalized_vec_t 存放四路点积，scores_result 把结果带回调用方。

`accumulators` 的槽数是 `quad_lanes_k` 常量，布局不是“一条候选一份独立结果”，而是每个候选一个累加器对象：候选 0 的累加器占槽 0，候选 3 占槽 3；NumKong 的 intrinsics 在这个对象内并行处理多个向量通道，每路只放独立的部分和。查询步 `query_step_vec` 与候选步 `candidate_step_vec` 是局部变量，依次载入该候选对应位置的数据并喂给 update；它们不复用候选的存储，所以候选的视图必须足够大以容纳一次 `load_step`，这也解释了前页行布局把填充尾清零的意义。

`step_vec_t` 的宽度由 kit 决定：`nk::b512` 比 `nk::b256` 更宽，但循环只认 `step_dimensions` 与 `load_step`，不需要在文件名或流程里区分 AVX-512 还是 NEON。定型结果放在 `dot_products_vec`，其字节数必须是 `quad_lanes_k × sizeof(dot_result_t)`；这一条是编译期静态断言，因为归约后的值与四个槽一一对应，流程会把它 reinterpret 成 `quad<dot_result_t>` 来取点积，同时把同样的四个位置交给 `convert_to_distances` 以整向量完成度量。最终返回的 `scores_result` 有两个等长小数组：`dots`（`fan_out_` 个 `dot_result_type_`）和 `distances`（`fan_out_` 个 `f32_t`），可以同时保留原生点积与度量转换值，供测试比对或以后重排。

`prefetcher_type_` 是另一个模板参数，`prefetches_k` 决定循环后段是否生成预取指令。`object_prefetcher<cache_hints_type_>` 按 `line_bytes` 步进传出地址并调用 tags 的 `prefetch`；当一个实例用默认的 dummy tags 构造时，`prefetches_k` 为假，流程中与预取相关的分支整个被 `if constexpr` 剔除。没有预取器就不能把它的调用塞进流程，但能通过模板类型表达“这版调用不需要”。这也让同一个 `invoke_scores_` 服务于带下一跳的走图、不带下一跳的直接 `scores`，以及 tile 扫描：`score_step_loop` 给每行取一组查询、每四列调用一次 `invoke_scores_<quad_lanes_k, kit_>`，作为查询的下一组是它自己（不预取），空范数用 `dummy_cache_hints_t` 构造的预取器代表。

在内存寿命上，四槽累加器、两个 step 向量、定型向量都在栈里，以 64 或 16 字节对齐；返回的 `scores_result` 是小结构值复制。`invoke_scores_` 不动态分配，也不写回查询或候选的存储。范数 `query_norms` 来自 `vector_norms<dot_result_t>`，里面只有 `sum` 与 `sumsq`，输入不改。修正是读取所需范数，不把累计偏差写回运行状态。

## 怎么实现的

### trampoline 重载为何长这样

`invoke_under_target_` 不是 `function<...>`，也不是带 switch 的调度。它是一组以 `template <typename loop_type_, typename kit_, typename... arguments_types_>` 开头的重载，每个重载都对 kit 的 `capability_k` 加以 `requires` 限制，并在固定编译域中转发 `loop_type_::template invoke<kit_>(...)`。串行版在通用域直接转发；Haswell 版的外层有 `#pragma clang attribute push(__attribute__((target("avx2,f16c,fma,bmi,bmi2"))), apply_to = function)` 或 GCC 的 `#pragma GCC push_options` 加 `#pragma GCC target("avx2","f16c","fma","bmi","bmi2")`；Skylake 版的清单再多 `avx512f,avx512vl,avx512bw,avx512dq`；Genoa、NEON、NEON 扩展、NEON 的 FP16 和 FP8 变体、SIMD128、Relaxed SIMD、POWER VSX、RVV 各有一块只在对应 `NUMKONG_TARGET_*` 宏打开时编译的同样结构。每个块结束处 `attribute pop` / `pop_options` 恢复调用方的目标设置。因为 `requires` 只依赖 `kit_::capability_k` 这个编译期常量，编译时的重载决议直接选中一个，运行时没有多态指针比较，也不会进到其它指令域的函数体。

### 为何这股 pragma 仍能被内联

<figure class="wiki-viz" data-viz="usearch-f36-trampoline-layers" data-kind="arch-layers" data-title="trampoline、内核档与调用点三层关系"></figure>

通常 `__attribute__((target(...)))` 的函数不能跨目标域内联进入未启用该指令的调用者。这里 `scores_loop_::invoke` 是 `[[gnu::always_inline]]` 的静态模板；它的调用点正处在与 kit 目标一致的 `invoke_under_target_` 中。所以内联不是期望编译器碰巧做到，而是让整个内联链在域内展开：从外层 `invoke_under_target_` 进入 `scores_loop_<N>::invoke`，再到 `invoke_scores_<N, kit, prefetcher>`，再到 kit 的 `load_step` 等沿用的 NumKong 函数。只要中间任何一段不在同一个域内，就可能出现内联失败或调用不安全的指令（当外层目标不足时）；把 pragma 放在这个最外层入口，保证了整条链的每一层都有相同或更宽的目标。

同样的方法还被用于 `exp2_loop_` 等元素级操作：在 `ram_index.hpp` 里，两处使用都会通过 `invoke_under_target_<exp2_loop_, elementwise_kit_type_>` 进入。`tiles_scorer::score` 的入口也调用 `invoke_under_target_<score_step_loop, quads_kit_type_>`，而 `score_step_loop::invoke` 里面每四列调 `invoke_scores_`，从内层再次展开。因此同一个四槽编排在棋盘式的几层调用之间得到复用，而目标属性的数量只与 kit 数目相关、不与调用点数成正比。

### 非域内入口与测试入口

<figure class="wiki-viz" data-viz="usearch-f36-trampoline-domains" data-kind="flow-chart" data-title="目标指令集编译域内联与跨域调用的分叉"></figure>

`distance`、`distances`、`scores` 三个自由函数模板接收 `kit_` 为模板实参，进入时同样调用 `invoke_under_target_<scores_loop_<N>, kit_>`，所以它们也不需要在头文件外开启 AVX 选项。对于带下一跳的走图版本，`scores` 的重载多出 `next_candidates` 与 `prefetcher_type_ const&` 两个参数，调用点传递 `next_candidates` 与包住实际缓存提示的 `object_prefetcher`；`ram_index` 里的一条 `score` 函数把 `next_candidates` 透传进来，如果它的预取指针有效，就能在计算当前四候选的同时为即将访问的候选发起预取。`score_step_loop` 直接 `invoke_scores_<quad_lanes_k, kit_>`，省略了外层的 target 重载，因为它自己就处于 `invoke_under_target_<score_step_loop, quads_kit_type_>` 的域里；如果把它换成普通函数，就可能失去目标上下文。

### 数值口径的两条分支

`quads_compensated<kit_>` 由 `std::is_invocable_v` 对 `reduce_accumulators` 的函数指针类型与带额外参数的调用签名判定。它不需要 kit 再提供布尔常量，也不通过 `if constexpr` 依赖私有字段，只看调用表达式是否成立。普通浮点 kit 的 `reduce_accumulators` 签名为四槽、`total_dimensions` 与输出；低位宽整数 kit 还接受 query 的 `sum` 与候选 `sum` 数组，用累积和修正点积的偏差。`invoke_scores_` 在进入归约前，如果该表达式成立，就从 `candidates_norms` 复制每个候选的 `sum` 到局部 `candidates_sums_array`，并把 `query_norms.sum` 传给归约。度量换算的 `convert_to_distances` 是独立一步：如果 kit 满足 `a_bits_kit`，运行时的 `kernel` 在 `nk_kernel_hamming_k` 与 `nk_kernel_jaccard_k` 两项里选择与位有关的 `*_from_dot`；否则在 `angular` 与 `euclidean` 里选择合适的 through；若它既不是位 kernel 也不是 angle 或欧氏，则回退 `inner_product_distance_`。这套 switch 每个 `quad` 做一次，比开头按流式遍历分门别类化代码更省 instance 数；编译时是否附带 bit 计算由 `if constexpr` 决定。

### 为什么名字里叫 trampoline

在一般程序设计中 trampoline 是跳板：调用落到一个入口，再跳往实际函数。这里跳的是编译展开：调用者把 `kit_` 与 `loop_type_` 当模板参数传入，经由 `invoke_under_target_` 的重载；运行时没有函数指针可查，也没有额外的间接调用层——`invoke_under_target_` 是一次内联函数调用。用这个词的好处是提醒读者：它不承担计算本身，只保证“合适的执行环境”以及“正确的入口签名”；脏活都在 `invoke_scores_` 与 kit 里。读熟后可以直接把它当作 `loop_type_::invoke<kit_>` 的一个带编译域版本入口。

## 一次操作里数据怎么变

下面按一次 `fan_out_ = 4` 的 `invoke_scores_` 走，查询在 `query`、四个候选在 `candidates[0..3]`，每个候选带一份 `vector_norms`。调用者先通过 `invoke_under_target_<scores_loop_<4>, kit, prefetcher>` 进入，这一步没有数据变更：所有参数只是被转发。进入 `invoke_scores_` 后，首先在栈上建出 `alignas(64) accumulator_t accumulators[4]`，并分别 `init_accumulator` 清零四组点积状态；此时 `dot_products_vec` 尚未存在。随后用 `query_base` 和 `value_offset` 指向各段开头，维循环开始。

第一轮取 `[0, step_dimensions)`：查询加载入 `query_step_vec`，依次加载四个候选的一步，并分别把它和查询步更新进 `accumulators[0..3]`；四个累加器只收到各自候选的贡献。如果预取器有效且 `value_offset * sizeof(scalar_t)` 是 `default_alignment_k` 的倍数，就在本轮末尾为四个 `next_candidates` 的对应偏移各预取一段对齐行，不改变任何候选内容。第二轮再移到此后 `step_dimensions` 起的位置，重复加载与更新，但允许预取器指向下一组候选。到 `total_dimensions % step_dimensions != 0` 时，用 `load_tail` 读小于一步的尾块，load 之后经过 `update_accumulator` 把尾段纳入四个槽，并传 `passed_dimensions` 与 `tail_dimensions`，确保 lane 的坐标和总长度处理正确。

循环完后，定型步骤把四槽的结果一起计算到 `dot_products_vec`：对补偿 kit 还会传 `query_norms.sum` 和四个 `candidates_norms[i].sum`。接着局部变量 `candidates_sumsqs_array[4]` 收集四个候选各自的 `sumsq`；`convert_to_distances` 用 `kernel`、定型点积、`query_norms.sumsq` 和这些 `sumsq` 算出四条结果；然后构造 `scores_result`，把 `dot_products_vec` 的四份定性点积分成 `dots[0..3]`，把对应距离写入 `distances[0..3]`。最终对象按值返回；四槽、两个 step 向量和定型向量都是栈变量，离开后释放。

一次图搜索的每一步会重复这个完整的局部序列，但不会保留状态：`ram_index::score` 里把 `prefetcher_` 和 `next_candidates` 传入 `scores_loop_`，里面的 `prefetcher` 是个持有配置的引用，不拥有这些向量。对 `fan_out_ = 1`，流程只读一个候选、把结果放在 `accumulators[0]`，但其余槽仍初始化给四槽归约；返回对象只保留 1 个 lane。预取器是 `dummy_cache_hints_t` 时，`prefetches_k` 为假，`if constexpr` 整块不生成，因此地址检查和 `prefetch` 调用都不出现。`score_step_loop` 的每条存储行会在此前再取一组四路 query（少于四条时重复最后一个有效 query），调用后只 `memcpy` 前 `lanes` 个结果，不会覆盖该行结果列的尾部。

## 关键取舍

一份编排、多份 kit 能内联，代价是接口概念更严格：kit 需要提供规定的静态成员、参数顺序、累加器与定型向量宽度关系，以及 `step_dimensions`。任何新的指令集只要满足 `a_quads_kit`，就可以进 `quads_ladder`，不需要改 `scores_loop_`、`invoke_scores_` 或调用点；但若并行宽度不等于 `quad_lanes_k` 的定型结果、或缺少 `convert_to_distances` 所需的成员，就会在编译期概念约束处失败。`static_assert(sizeof(finalized_vec_t) == quad_lanes_k * sizeof(dot_result_t))` 也在提醒，定型接口本质上是一份 4 lane 的 ABI，不能用“多路并行时每路产出不同数量”的 kit。选用固定四路是干净的，但它不自动支持 8 路 fan-out 等，源码明确只支持 1 与 4。

对四槽始终初始化、在 `fan_out_ = 1` 也浪费三份状态的选择，代码在注释里给了理性：NumKong 提供的归约接口固定接收四份累计器，没有给 1-to-1 的累加器专写一套，避免了分支与更多代码；省下的空白操作由对齐良好的栈槽和寄存器分摊。它换来的是 `invoke_scores_` 的模板参数只有 fan_out 一个可变宽度，不随 kit 增加组合爆炸。另一方面，把目标属性用 pragma 铺在入口函数上面，而非整个编译单元的全局 flags，保证同一二进制里各个 kit 可以共存；代价是每个域的代码需要编译器识别相应的 function target 属性，MSVC 不在该 pragma 路径覆盖之内，非 GCC 兼容的编译环境可能要换另一种 target 代码生成机制。

`invoke_under_target_` 做编译时选择也改变了可诊断性：kit 不匹配时是重载解析错误，不打印一句运行时日志。为了避免把后一种误当默认路径，kit 的选择在 `quads_ladder` 的 `highest_kit` 中明确约束 `caps_` 与 CPU 位，而 `pick_cpu_variant` 会记录实际档；这两条路径给出的信息比隐式回落更可追查。这里也不存在“运行时动态加 SIMD 兼容性回退”：如果二进制里没有编译这个 Kit，它就没有该 `invoke_under_target_` 重载，模板不能凭空内联一个不存在的分支。

## 边界与常见误解

- `invoke_scores_` 并不实现数学公式；它只约定“干哪些事、按什么顺序、读哪个 kit 成员”。点积的舍入方式、合并步骤、补偿算法属于每个 kit 中绑定的 NumKong 函数。换一个 kit 之后，精确度量相同，但浮点末位不承诺逐位相同。

- `quads_compensated<kit_>` 是检查归约函数可否被带补偿参数调用，而非在运行时有没有偏差；它不是“有没有 AVX-512”或“是不是有符号整数”的判断。二进制 kit 的签名不同，所以走不同分支。

- `invoke_under_target_` 不是函数指针，也不接收运行期 CPU 类；它是模板重载。选择发生编译时，且 kit 模板本身，只由内核档决定。若同一进程将要跑在旧 CPU 上，要确保负责编译或选档的二进制没有放入不合适的档，并在运行时不要构造选到该档的句柄。

- 预取在此流程中并不保证命中，更不参与距离计算。`prefetch` 可能是 no-op（当 `prefetches_k` 为假），也可能在对象边界按 `default_alignment_k` 切大量行；命中“下一条”由硬件处理。在没有下一组候选或下一组本来就是当前组时，调用方把 dummy 预取器传入而不是在 `invoke_scores_` 内判断地址是否存在。

- “定型”和“换算”是两件事。`reduce_accumulators` 只把多轮部分和合成四个点积（对有补偿的整数还会用范数修正）；`convert_to_distances` 才根据 `nk_kernel_kind_t` 把点积变成角距、欧距或 1-dot 等。不能用 normalization 后的距离反推原生点积数组；`scores_result` 的两个数组是分开提供的。

- 尾部不等于填充。`tail_dimensions` 是逻辑维的剩余；实际存储的行由上一页的 `padded_row_values` 补齐到 `step_dimensions`。`invoke_scores_` 的 `total_dimensions` 来自 `query.size()`，所以长度控制读多长；补零填充只是让整步 `load_step` 不越界且多读的通道计算为零。

## 源码落点

1. `include/usearch/dense/ram_metric.hpp`：`a_quads_kit` 概念；`invoke_scores_` 的加载、尾处理、预取、四槽定型与 `convert_to_distances`；`scores_loop_`、`score_step_loop`；`invoke_under_target_` 各目标域重载。
2. `include/usearch/dense/ram_index.hpp`：`quads_kit_t`、`scan_scorer_t`、`ram_index::score` 对 `next_candidates`、`prefetcher_` 的传参路径；`exp2_loop_` 使用同一入口。
3. `include/usearch/dense/types.hpp`：`vector_norms`（`sum`、`sumsq`）与 `quad_lanes_k`；`include/usearch/utilities/types.hpp` 给出 `highest_kit` 编译期阶梯选择、`object_prefetcher` 与 `default_alignment_k`。
4. `src/dense_kits.hpp`：`quads_kit_of`、`tiles_kit_of` 等别名；`src/dense_specializations.cuh`：`dense_variants_of`、`dense_class_tables` 把类变成带 kit 的索引类型。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`include/usearch/dense/ram_metric.hpp` 的 trampoline 段，`include/usearch/dense/ram_index.hpp` 的调用点，`src/dense_kits.hpp` 的 kit 别名。
- [NumKong 张量库](https://github.com/ashvardanian/NumKong)：四路点积累加器、finalize、load、through 函数；`nk_capability_t` 及 target 宏。
- [ForkUnion](https://github.com/ashvardanian/ForkUnion)：等待与原子；[StringZilla](https://github.com/ashvardanian/StringZilla)：字符串内核能力位。

## 与主核 / AI 的关系

对 AI 的检索与推理服务来说，trampoline 是把“调度策略”与“算子实现”分开的模板例子：上层只写遍历与候选管理，内层只写指令与数值；在并行算子里切换线宽或硬件代数，不需要重写任务分派。主核的查询计划和执行器也可理解成类似层次，但主核暴露的是可检查的计划与观测；USearch 的 trampoline 发生在编译期且不向外暴露切换点。实践中做性能分析，应把 CPU 类挑选、trampoline 的内联和 kit 内的内核分开检查：前者回答用了哪套指令，中间回答关键循环有没有真正内联进去，后者才回答数值内核本身的成本。将这三者混在一起，会导致把一次未内联的 pragma 边界误判成 SIMD 算力不足。
