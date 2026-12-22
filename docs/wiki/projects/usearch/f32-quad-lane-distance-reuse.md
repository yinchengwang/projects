---
project: usearch
feature: quad-lane-distance-reuse
title: 1-to-4 距离核：一次加载四次复用
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [invoke_scores_, scores_loop_, scores, score_step_loop, convert_to_distances, quad_lanes_k, load_step, update_accumulator, reduce_accumulators]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [quads_scorer, score, block_rows_, scan_rows_, dots_]
  - path: include/usearch/dense/types.hpp
    symbols: [vector_norms]
---
# 1-to-4 距离核：一次加载四次复用

## 先讲个场景

一次图遍历走到一个新节点，邻接表里有四条边。你想知道这四条候选里哪一条更近，最直白的写法是循环调用四次「一个查询对一个候选」的距离函数。每次调用都从同一块查询内存读出一组分量，把它载进向量寄存器，再读一个候选、乘加、再收拢成一个点积。

这里真正浪费的不是乘法，而是重复的准备动作：查询的每一步加载做四遍，内层循环每次还要从零开始累加同一批分量。低维嵌入只有几十个数，内核刚开始就结束，准备动作反而占了大头。于是 USearch 把「一条查询、四个候选」做成独立入口：查询段与四个候选段一一对齐，查询段只加载一次，四个累加器各自吃进一个候选。另一类入口是矩阵扫描：一个存储行对四个查询，也复用这四个槽位。这一页沿着一个维度的迭代看这四个累加器怎样填满、怎样归约，以及为什么它适合图游走里「一小批随机候选」的形态。

<figure class="wiki-viz" data-viz="usearch-quad-lane-segments" data-kind="array-segments" data-title="一次 1-to-4 内核调用里查询段与四个候选段的对应"></figure>

## 一句话职责

`invoke_scores_<fan_out_, kit_>` 是 1-to-1 与 1-to-4 共用的一套距离内核模板：它规定怎么按 `step_dimensions` 切片、怎样加载和累加，四个槽位分别对应一条候选的原始点积；`scores` 与 `scores_loop_` 只负责在调用方给定的 CPU 目标下调用它，`convert_to_distances` 再把点积和预存范数一起换成距离或相似度。

## 机制是什么

### 这里算的是什么

内核没有直接算欧氏距离或余弦距离，它先给每条候选算出原始点积，再在最后一步用查询与候选的范数列把点积转换成对外的距离。`vector_norms` 带有 `sum` 与 `sumsq` 两个量，查询份和候选份都由调用方传进来。这样做把「乘加主循环」与「运行时才知道的度量种类」拆开了：加载和累加只与存储标量有关，`kernel` 直到收尾才被拿来分支。

### 四路不是四条独立指令流

`accumulators` 是一个四元素数组，每个元素是该 kit 的 `accumulator_t`。对同一份 `query_step_vec`，循环体内依次加载第一、第二、第三、第四个候选的同一段，交给 `update_accumulator` 写到各自槽位。查询寄存器在四次累加之间保持不变；候选寄存器可以复用同一个变量，因为上一次的结果已经进了累加器。这是单个线程里的数据复用，并不要求四个候选在内存里相邻。

### 哪些标量走这条路

`ram_metric.hpp` 的 kit 表与阶梯为 bf16、f16、不同位宽的浮点与整数存储类型声明了各自的能力级；f32 与 f64 保留原生宽度参与向量运算和转换，并不在 `quads_ladder` 的特化表里。`f32` 是 dict/内存里的常见源向量，查询要先转换为索引的存储标量再进入这套内核。下面讨论的步骤大小都以具体 kit 的常量为准，而不是所有类型统一的数字。

## 数据结构长什么样

内核的输入不需要任何新容器，调用方很快就把候选表示成四个独立的 `vector_view` 和一份对应的范数数组。`invoke_scores_` 的参数正是这种形态：`query` 是单个视图，`candidates` 是长度为 `fan_out_` 的 `std::array`，每个元素指向候选行自己的起始地址和逻辑维数；`candidates_norms` 与它同索引。另有 `next_candidates` 与 `prefetcher`，仅用来给下一组可能访问的候选发预取提示，不会改变当前累加。

内核内部逐位置使用的是一对 `step_vec_t`：`query_step_vec` 和 `candidate_step_vec`，都按 64 字节对齐。步进按维度而不是按字节计：`passed_dimensions` 每轮增加 `step_dimensions`，寄存器接收区实际要读多少存储值由 `dims_per_value` 换算。比如整数按位打包时，一字节装着不止一个逻辑维度，这个换算保证指针落在正确的存储值上。不同的 kit 有自己的步长，SoA 或更宽的向量寄存器能一次吃下更多分量，参与计算的始终是同一个 fanout 形状。

输出是 `scores_result<dot_result_t, fan_out_>`。它先留出 `dots` 和 `distances` 两个四项数组，然后只把调用方要求的 `fan_out_` 个槽从归约结果拷出来。即使一次只给一个候选，内部仍有四个累加器，四个槽都在归约前初始化完毕。

| 名字 | 形状 | 谁填、谁读 |
|---|---|---|
| `query_step_vec`、`candidate_step_vec` | 一对当轮寄存器 | 从各自视图加载；查询对一个候选循环共用 |
| `accumulators` | 四个累加器，64 字节对齐 | 每个槽由 `init_accumulator` 清零，由同一份查询累加 |
| `dot_products_vec`、`distances` | 分解后的四通道向量 | `reduce_accumulators` 写点积；`convert_to_distances` 写距离 |
| `scores_result` | 两项数组，各四项 | 调用方按 fanout 批量领取点积与度量后的分数 |

视图里的有效宽度通常就是查询的维度；底层存储行为了按步长加载可能会做填充，进入内核的视图按逻辑宽度构造。寄存器中仅保留当前步的查询或候选数据，尾步会把不足一个全步的部分同样装载到向量中，但传的是尾长度，内核不会把填充当真实分量。归约后保存四个标量的空间之所以叫 `finalized_vec_t`，是因为同一个类型还要在度量换算时承载四个平方和；它不是向量内存中的原始候选值，也不回写索引的行存储。调用方还可能给同一对空闲寄存器提供预取器，它只提供指向未来片段的提示，既不把提示数据算作候选，也不改变这里的槽位编号。

<figure class="wiki-viz" data-viz="usearch-quad-lane-finalize" data-kind="flow-chart" data-title="四条流水线共享初值后，分别进入归约与度量换算"></figure>

## 怎么实现的

### 编译期 fanout 决定循环上限

`invoke_scores_` 的第一个模板参数不是运行参数。`static_assert` 只允许一比一或一比四，所以查询的加载、内层的 `for (std::size_t lane = 0; lane != fan_out_; ++lane)`、候选参数数组的长度都在编译期确定。编译器可以把小循环展开；当 fanout 为一，多出的三个候选加载与累加根本不会被生成。同一份函数体因此能服务图游走搜索时的四个候选，也可以服务需要单独重算某个节点距离的路径。

### 初始化是为了满足归约的接口

源码注释交代得很明白：NumKong 的 `reduce_accumulators` 是带固定四拨的批量原语，调用契约是读取四个槽，不比选长度。`invoke_scores_` 因而在进入任何主循环前，无条件用 `init_accumulator` 清空所有四个槽。对 fanout 为四的调用这本来就是必要工作；对一比一调用，多出的三笔清零仍然发出，换来的是所有 fanout 共用一套归约接口而无需在模板里再处理一个标量归约分支。

### 一整步加尾部

主体循环的继续条件为 `passed_dimensions + kit_::step_dimensions <= total_dimensions`。每轮先算出 `value_offset = passed_dimensions / dims_per_value`，用 `kit_::load_step` 把查询的一段装进 `query_step_vec`。内层再对每条候选执行同样的加载，调用 `update_accumulator` 更新那个槽位，传给它的既是两个步长向量，也带上当前 `passed_dimensions` 与步长，让具体内核知道自己在整条向量里的位置。

余下不满一步的维度不会丢：循环结束后如果有 `tail_dimensions`，入口改用 `kit_::load_tail`，把当前偏移开始的有效尾段装进同一组向量变量，仍按候选逐个调用 `update_accumulator`，这一次传入的是尾段长度。尾段只在最后发生一次，它在主循环之外，因此不会让每一轮都多做边界判断。

### 预取什么时候只做一次准备

循环里若 `prefetcher_type_::prefetches_k`，它会看当前 `value_offset` 对应的字节偏移是否落在 `default_alignment_k` 所定义的一行起点。对每个满足条件的搬移位置，给每条候选的 `next_candidates[lane]` 发出该行的预取。预取指针和当前向量是两个不同数组；提示体验上，读者可把它理解为让下一组的开始更早进缓存，而本轮计算不受它影响。无提示的 kit 或调用场景里这整段不会产生访存。

### 归约要把四个槽再合成一条尺度

累加结束后，`dot_products_vec` 是一块能装四个标量结果的存储。补偿型整数 kit 需要 `quads_compensated<kit_>` 分支：先从候选范数取出各自的 `sum`，和 `total_dimensions`、`query_norms.sum` 一道交给 `reduce_accumulators`。这里的总长度是逻辑维度，不是字节数，也不是主循环轮数。普通浮点路径传的是长度与四个累加器，没有补偿参数。两条分支写进的都是同一个 `finalized_vec_t`，后续不再按 kit 类型走不同的读取路径。

### `convert_to_distances` 集中处理度量

`convert_to_distances` 是模板，但 `if constexpr` 让位型 kit 与数值型 kit 各自只保留相关分支。对位型 `a_bits_kit<kit_>`，`switch (kernel)` 在 `nk_kernel_hamming_k` 走 `hamming_from_dot`，将点积和两侧的平方和转成无符号整数距离；在 `nk_kernel_jaccard_k` 走 `jaccard_from_dot`，输出单精度分数。数值型 kit 则只在这里匹配 `nk_kernel_angular_k` 和 `nk_kernel_euclidean_k`，分别调用 kit 提供的 `angular_from_dot`、`euclidean_from_dot`，输出都按 `nk_f32_t` 读取。

默认分支不丢弃点积，交给 `inner_product_distance_`：查询的 `query_norms.sumsq` 仍作为同一个入口参数，与候选平方和一起帮助低层把内积变成距离。返回类型依赖 `dot_result_t` 是否整数：整数做 `nk_i32_t`，浮点做 `nk_f32_t`。同一份 `distances` 的存储随后经 `distances_of_` 展成 `quad<lane_type>`；返回类型并不因为位型分支被编译而改变。

### 从自由函数到扫描的实际入口

单候选与四候选 `scores` 都只把输入视图、范数和所用 prefetcher 聚齐。四候选入口传 `scores_loop_<quad_lanes_k>`；`scores_loop_` 把 fanout 从运行参数改为模板实参，并在 `invoke` 里再调用 `invoke_scores_`。kit 的 `capability_k` 决定 `invoke_under_target_` 选哪个目标重载：serial、Haswell、Skylake 等各有一份在对应指令集下编译的入口，而非运行时每个分量都判断一次 CPU 标志。预取器也作为参数贯穿两条入口。

另一个例子是 `quads_scorer` 利用同一入口服务扫描。它的 `score` 把当前任务行和最多一个整块查询交给 `score_step_loop`；后者按行遍历任务，每行取四条查询，调用 `invoke_scores_<quad_lanes_k, kit_>`，未凑齐的槽重复最后一条查询，写完只拷贝有效的通道。因此「一查询对四候选」与页末扫描里的「一存储行对四查询」最后合到同一处，区别只是哪一边放查询变量、哪一边放进候选槽。

<figure class="wiki-viz" data-viz="usearch-quad-lane-throughput" data-kind="curve-plot" data-title="不同维度下四路复用带来的算术侧速度比（示意，非实测）"></figure>

## 一次操作里数据怎么变

假设一个维度为三十二步的 kit 正在处理维数为一百。测试调用 `scores` 的四候选重载，四份候选视图都非空，查询范数已算好（数值只是用来说明过程的示例）。

1. 五个数组就位。查询占一份视图，候选数组有四个视图，范数是两个四元数组。进入 `invoke_scores_` 后先清零四个累加器；此时还没读任何向量数据。
2. 三个整步先做。对于第一步，加载查询的第三十二个分量，再依次加载四个候选的同段，各写一个槽；第二步的偏移加一整个步长，重复同样的动作，第三个整步也一样。每一步的查询加载只有一次，四次更新共享这份寄存器。
3. 一百减去九十六等于四，最后一个尾段到来。加尾段之后，四个槽分别保存各自候选与学生成的部分点积和，这个和还没有变成度量距离。
4. `reduce_accumulators` 接收四槽与总长度，把它们变成四条点积，每条占 `dot_products_vec` 的一个位置。补偿 kit 在这里多搬了 `sum`；普通浮点 kit 直接拿到未解释的原始点积。
5. `convert_to_distances` 按查询范数、四个候选范数的平方和，把点积合成距离。`scores_result` 只拷贝四条分数和点积，返回给调用者。调用方若之后再把 `dots_` 的结果写进外部数组，也只是搬拷贝，不改任何索引数据。四路视图和中间缓冲的完整形状见上方表格；不同调用路径的加载量见下面的机械计数。

若改用四个一比一调用来算同一件事，每条流都仍然先初始化四个槽，再单独走完三个整步和尾段。最末只拿槽零。点积之间的代数关系没变，变的是查询加载次数、四份候选视图进入同一个内核的次数，以及短维数下归约工作在被摊到的候选数上如何分配。

<figure class="wiki-viz" data-viz="usearch-quad-lane-load-counts" data-kind="state-diff" data-title="一比一四次与一比四一次的加载、更新、归约动作对比"></figure>

## 关键取舍

**四路换来的不是四倍速度。** 这一设计复用显式的分组加载，并靠编译期 fanout 让短循环更容易展开；实际增益依标量、编译器、指令集、内存和预取共同决定。真正的算术吞吐由每一步的容量与累加器数量共同决定，四路不能替代这个限制。

**四候选入口要求调用方一次准备齐。** `scores` 只吃四个已经给出的视图。四个候选如果在图里不是同时已知的，调用方仍要等能够一次拿齐四条边时再用；海量独立查询若每行只有两条有效邻居，填充剩余槽位不会凭空提供更多近邻。别把四路理解成每个节点的邻居必须恰好是四条。

**短向量还要付归约成本。** 四个累加器都有初值，归约不随节点多少而免费；一比四可以缩短时间，仍有一个下限。具体阈值应测。所以这里适合稀疏图访问一小组候选的建连、重排等场合，不能直接替代为矩阵寻址服务的分块计算核。

**加载次数是代码层面的加载调用次数。** 一次 `load_step` 可能是一条 SIMD 装载加零条或几条扩宽转换，怎样落到指令取决于 kit。一个独立的一比一调用与一比四调用中的同一候选加载也不必更宽。

## 边界与常见误解

- **它不保证所有 kit 都能直接处理 f32。** f32 常是存入索引前或取出后的源数据，参与四个重载的具体标量由 kit 决定，并以声明于 `ram_metric.hpp` 的能力阶梯为准。
- **它不是四个候选同时各起一个线程，或并行喂进四份图游走上下文。** 四个槽都在同一次调用、同一线程内推进；并发由上层遍历上下文和线程池决定。四路是单次内核内的数据并行，不把一条查询拆到四个线程。
- **距离并非只由点积决定。** 角距和欧氏需要范数，最后是由 `convert_to_distances` 根据 `kernel` 得分数；裸点积用于相似度。即使已取到向量分数也不代表答案已排好序，图游走与扫描还各自保留候选选择和阈值判断。
- **扇出是编译期一次选定的。** 2 或 3 在 `static_assert` 处被排除，不会自动圆成 4；1 被支持，但只取一路，不会变成一条查询对四个连续候选。
- **图名中的曲线只是机制示意。** 本页没有附某机型上的实测曲线，不把示意速度比用于容量规划；如需数字请在目标编译产物上跑 benchmark。

## 源码落点

1. `include/usearch/dense/ram_metric.hpp`：`invoke_scores_`（加载、四槽累加、尾段、归约）；`scores_loop_`、`scores`（调度与 free function）；`convert_to_distances`（距离/相似度收尾）；`score_step_loop`（扫描的行×查询进入同内核）。
2. `include/usearch/dense/ram_index.hpp`：`quads_scorer::score` 与 `block_rows_`；`dots_` 把节点排成四路再调用同一内核。
3. `include/usearch/dense/types.hpp`：`vector_norms` 的字段是范数补偿与换算的输入。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`invoke_scores_`、`scores`、`convert_to_distances` 与 `quads_scorer`。
- [NumKong 张量库](https://github.com/ashvardanian/NumKong)：能力 kit 内所调用的加载、更新、归约与度量换算原语；这些 kernel 不在本仓库实现。
- [Usearch README](https://github.com/unum-cloud/usearch/blob/main/README.md)：构建和量化指标的总览。

## 与主核 / AI 的关系

嵌入式向量检索里，AI 应用每一条自然语言或图像查询先变成一条嵌入向量，再在图上走许多小步。四候选核降低的是一步内重复搬运查询的工作，最终距离再由向量范数补偿；推理模型本身与这是不同阶段，不能从内核加速推断出召回提升。对本仓而言，这是检索底座里能用微基准验证的最小内核单元，也解释了为什么页后扫描评分器需要在最后仍回到同一组度量换算。
