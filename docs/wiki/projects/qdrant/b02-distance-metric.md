---
project: qdrant
feature: distance-metric
title: 距离度量与 SIMD 分派
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/spaces/metric.rs
    symbols: [Metric, MetricPostProcessing]
  - path: lib/segment/src/spaces/simple.rs
    symbols: [EuclidMetric, CosineMetric, MIN_DIM_SIZE_AVX]
---

<figure class="wiki-viz" data-viz="qdrant-b02-distance-metric" data-kind="flow-chart" data-title="Qdrant 距离度量与 SIMD 分派：Metric trait、四种度量与归一化幂等"></figure>

## 一句话职责

用 `Metric` trait 统一四种距离的定义与预处理，并在运行时按 CPU 特性与维度选择标量/AVX/SSE/NEON 实现。

## 机制是什么

`lib/segment/src/spaces/` 是距离度量的家。`metric.rs`（22 行）定义两个 trait：

- **`Metric<T>`**：`distance() -> Distance`（返回枚举）、`similarity(v1, v2) -> ScoreType`（**值越大越近**）、`preprocess(vector) -> DenseVector`（入库前变换，如归一化）；
- **`MetricPostProcessing`**：`postprocess(score)` 把内部相似度转成展示分数（如欧氏距离要 `abs().sqrt()`）。

**关键约定：「similarity 越大越近」而非「距离越小越近」**。所以 `euclid_similarity` 返回 `-Σ(a-b)²`（负平方距离），`manhattan_similarity` 返回负绝对差和。这样所有排序代码只需统一的 max-heap，不必为每种距离反转比较方向。

`simple.rs`（278 行）实现四种度量对应的结构体：`DotProductMetric`、`CosineMetric`、`EuclidMetric`、`ManhattanMetric`。此外有 `metric_f16`（半精度）与 `metric_uint`（uint8）两个子模块，各自都有 simple / avx / sse / neon 实现——同一套接口适配三种向量元素类型。

**SIMD 分派是运行时 + 编译期双层**：`#[cfg(target_arch = "x86_64")]` 决定代码是否存在，`is_x86_feature_detected!("avx")` 决定运行时是否走它；还要 `v1.len() >= MIN_DIM_SIZE_AVX`（32）或 `>= MIN_DIM_SIZE_SIMD`（16），短向量用标量版更快（避免 SIMD 启动开销）。

### 为什么统一成越大越近

搜索层的堆、阈值与排序只写一种方向 —— 用表示约定换掉一整类分支。

### 为什么预处理要幂等

重复入库或 WAL 重放时向量会被反复归一化 —— 幂等是恢复正确性的前提。

### 为什么 postprocess 要单独一层

相似度与展示分数语义不同：排序用相似度、展示用距离 —— 两层各司其职。

### 为什么预处理放在 Metric 里

不同度量的预处理不同：余弦要归一化，其他不 —— 由 trait 统一。

### 为什么用 trait 而不是函数指针

四种度量是编译期选择的泛型 —— trait 让实现可静态分派。

### 为什么曼哈顿也用负号

同样是为了统一方向 —— 大小越近分数越高。

### 为什么 unsafe 需要注释

每个 unsafe 依赖 CPU 特性检查的结果 —— 安全检查在前、unsafe 在后。

## 怎么实现的

**欧氏距离的 `similarity`** 依次判断：AVX+FMA 且维度 ≥32 → `euclid_similarity_avx`；SSE 且 ≥16 → `euclid_similarity_sse`；NEON（aarch64）→ neon 版；否则 `euclid_similarity`（`-Σ(a-b)²`）。每个分支都用 `unsafe` 调用 intrinsic，因为 CPU 特性已确认。

**余弦距离的实现方式是「预归一化 + 点积」**：`CosineMetric::similarity` 直接转发 `DotProductMetric::similarity`；真正的归一化在 `preprocess` 里做——`cosine_preprocess` 先算 `length = Σx²`，若 `is_length_zero_or_normalized(length)` 就原样返回，否则 `length.sqrt()` 后逐元素除。

**`is_length_zero_or_normalized` 的幂等设计**（`tools.rs`）：判断 `length < f32::EPSILON || (length - 1.0).abs() <= 1e-6`。docstring 解释「we don't check exactly 1.0 but close enough. It prevents multiple normalization iterations from being unstable due to floating point errors」。`test_cosine_stable_preprocessing` 用 100 次随机向量验证二次归一化结果不变——这是「预处理幂等」的明确契约。

**`MetricPostProcessing` 的欧氏实现** `score.abs().sqrt()`：因为相似度是负平方距离，`abs()` 去掉符号、`sqrt()` 还原为真实距离。曼哈顿返回 `score.abs()`，点积/余弦直接返回 score。

**预处理发生在入库时**（trait 注释：「Necessary vector transformations performed before adding it to the collection」），所以查询向量也必须经过同样的 `preprocess`——这是使用方契约，不是 trait 自动完成的。

### 为什么简单实现先写

simple.rs 是标量回退与可读参考 —— SIMD 版本只是它的加速。

### 为什么有 f16 与 uint8 子模块

向量元素类型不止 f32 —— 接口相同、实现各异。

### 为什么测试要跑 100 次

拍卖幂等性要反复验证 —— 随机向量上二次归一化结果不变。

### 为什么 euclid_similarity 也是 unsafe

它调用 SSE intrinsic —— 特性已确认是前提。

### 为什么常量放在 simple.rs

SIMD 阈值常量与四个结构体在一起 —— 调用时直接引用。

### 为什么向量要经过预处理

点积度量不需要、余弦需要 —— 预处理是度量的一部分。

## 关键取舍

**源码事实：** `lib/segment/src/spaces/metric.rs`（22 行）定义 `Metric<T>` 与 `MetricPostProcessing`，`similarity` 的 docstring 是「Greater the value - closer the vectors」，`preprocess` 的注释指明变换发生在「before adding it to the collection」。`lib/segment/src/spaces/simple.rs`（278 行）中 `MIN_DIM_SIZE_AVX = 32`、`MIN_DIM_SIZE_SIMD = 16`，`EuclidMetric::similarity` 按 AVX+FMA → SSE → NEON → 标量的顺序分派；`CosineMetric::similarity` 直接转发 `DotProductMetric::similarity`，归一化只在 `preprocess` 做。`tools.rs` 的 `is_length_zero_or_normalized` 阈值是 `1e-6`，注释强调防止多次归一化不稳定。

**架构推论：** 「similarity 统一为越大越近」让搜索层只需一种排序原语——**用表示约定换掉一整类分支**。

**架构推论：** 「预处理幂等」避免重复入库或 WAL 重放时向量被反复归一化——**幂等是恢复正确性的前提**。

**架构推论：** 「AVX 阈值 32、SSE 阈值 16」是**微基准驱动的阈值**：短向量 SIMD 启动开销大于收益，分派本身也是分支成本。

**架构推论：** 「三元素类型 × 四架构 × 四度量」的组合爆炸靠宏与模块分层管理——**用目录结构换代码可读性**。

**而有一处主核明显更强：「执行路径要能被解释」。** PG 有 `EXPLAIN ANALYZE` 展示 planner 选了哪种扫描；qdrant 的 SIMD 分派是运行时静默选择的，没有类似 `pg_stat` 的「本次查询用了 AVX 还是标量」的可观测性——**「实际走了哪条路径」在主核里可查，在 qdrant 里只能靠 CPU 特性推断。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/segment/src/spaces/metric.rs` | `Metric` / `MetricPostProcessing` | 距离 trait（22 行） |
| `lib/segment/src/spaces/simple.rs` | `EuclidMetric` / `CosineMetric` | 欧氏/余弦实现 |
| `lib/segment/src/spaces/simple.rs` | `MIN_DIM_SIZE_AVX` / `MIN_DIM_SIZE_SIMD` | SIMD 维度阈值 |
| `lib/segment/src/spaces/tools.rs` | `is_length_zero_or_normalized` | 幂等归一化判定 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [Qdrant 文档：距离度量](https://qdrant.tech/documentation/concepts/vectors/#distance-metrics)
- [SIMD -distance 计算综述](https://en.wikipedia.org/wiki/Single_instruction,_multiple_data)

## 与主核 / AI 的关系

距离度量对应主核的**算子实现层与执行路径选择**。

**`Metric` trait 的四种实现**对应 PG 的 `amdistance` / 操作符类（operator class）——**同一索引结构配上不同运算符，语义不同**。qdrant 用泛型 `Metric<T>` 在编译期绑定，PG 用 operator class 在 catalog 中登记。

**「similarity 越大越近」的统一约定**对应 PG 的排序方向标准化：planner 把 `ORDER BY col DESC` 与索引的反向扫描统一成一个方向 flag，避免比较器分叉。

**AVX/SSE/NEON 运行时分派**对应 PG 的 JIT（`LLVM` 编译表达式）与 CPU 相关优化——**同一语义多种机器码，运行时按能力选择**。

**`preprocess` 在入库时归一化**对应 PG 的 `CHECK` 约束 / generated column 在写入时物化派生值——**把不变式在写入端一次性保证**，读取端就不必重复计算。

**「执行路径不可观测」的差距**对应 PG 的 `EXPLAIN ANALYZE` / `pg_stat_statements`——**实际走了哪条路径、花了多久，主核可查**。

对 agent 工程最直接的价值有五条。其一，**「统一方向约定」**——agent 的打分函数统一为越大越好，减少比较分支。其二，**「预处理幂等」**——agent 的归一化要可重复执行。其三，**「运行时能力探测 + 阈值分派」**——agent 的加速路径要按实际硬件与数据规模选择。其四，**「不变式在写入端保证」**——agent 的数据规范在入库时校验。其五，**「执行路径要可观测」**——agent 要记录本次检索用了哪种实现与耗时。

## 先讲个场景

### 场景一：统一的方向约定

similarity 越大越近 —— euclid_similarity 返回负平方距离，manhattan 返回负绝对差和，排序只需一种 max-heap。

### 场景二：四种度量

DotProductMetric、CosineMetric、EuclidMetric、ManhattanMetric —— simple.rs 里四个结构体。

### 场景三：短向量走标量

维度小于 32 不满足 AVX、小于 16 不满足 SSE —— 标量版更快，避免 SIMD 启动开销。

### 场景四：归一化是幂等的

is_length_zero_or_normalized 判断长度接近 1 就原样返回 —— 多次归一化结果不变。

### 场景五：编译期与运行时双层

#[cfg(target_arch = "x86_64")] 决定代码是否存在，is_x86_feature_detected! 决定运行时是否走它 —— 两层都要过。

### 场景六：COSINE 的相似度

CosineMetric::similarity 直接转发 DotProductMetric::similarity —— 余弦相似度就是归一化后的点积。

### 场景七：两种情况都算归一化

长度小于 EPSILON（零向量）或长度接近 1（已归一化）—— 都原样返回。

### 场景八：Manhattan 的负绝对差和

manhattan_similarity 返回负绝对差和 —— 与欧氏同样用「越大越近」表示。

### 场景九：Distance 枚举

distance() 返回 Distance 枚举 —— 四种度量的对外表示。

### 场景十：预处理在入库前

preprocess 的 trait 注释明说发生在 before adding it to the collection —— 入库时做，查询时也做。

## 数据结构长什么样

### Metric<T> 的三个方法

distance() 返回 Distance 枚举；similarity(v1, v2) 返回 ScoreType；preprocess(vector) 返回 DenseVector —— 定义在 metric.rs。

### MetricPostProcessing

postprocess(score) —— 欧氏用 score.abs().sqrt()、曼哈顿 score.abs()、点积与余弦原样返回。

### 四类度量结构的成员

四种度量是零大小结构体；同一套 trait 由 metric_f16（半精度）与 metric_uint（uint8）子模块复用。

### 分派常量

MIN_DIM_SIZE_AVX = 32、MIN_DIM_SIZE_SIMD = 16 —— 短向量走标量的阈值。

### 三种向量元素类型

metric.rs（f32）、metric_f16（半精度）与 metric_uint（uint8）—— 各有一套 simple 与 SIMD 实现。

### Metric trait 的返回类型

Distance 枚举与 ScoreType —— 内部相似度用 ScoreType，对外包装成 Distance。

### 预处理前后的形状

preprocess 把 DenseVector 变成新的 DenseVector —— 长度不变，值被归一化。

### 阈值常量的含义

MIN_DIM_SIZE_AVX = 32 与 MIN_DIM_SIZE_SIMD = 16 —— 低于阈值的向量走标量版。

### 两种度量对 score 的符号

欧氏与曼哈顿的 similarity 是负数 —— postprocess 里用 abs 还原。

### ScoreType 的精度

ScoreType 是 f32 —— SIMD 计算的累加精度会影响分数。

### 四种度量的 trait 对象

Metric 是泛型 trait（Metric<T>）—— 也可以当 trait 对象用。

### postprocess 的三种表现

欧氏 sqrt、曼哈顿 abs、点积与余弦原样 —— 展示分数与内部相似度的差异。

### 为什么 SIMD 阈值固定

32 与 16 是实测出来的边界 —— 低于它 SIMD 的启动开销得不偿失。

### score 的范围

ScoreType 的分数可正可负 —— 欧氏与曼哈顿为负、点积可正可负。

### 为什么 DenseVector

preprocess 得到 DenseVector —— 稠密向量（不是稀疏）。

### 两种相似度的数值范围

点积无界、余弦在 -1 到 1 —— 由定义决定。

### 为什么 euclid 返回负平方

负号让「越大越近」成立 —— 平方距离的不开到 postprocess 才做。

### simple.rs 的四个结构体

DotProductMetric、CosineMetric、EuclidMetric、ManhattanMetric —— 都在 simple.rs（278 行）里。

### metric_f16 与 metric_uint 的模块

同为四种度量、三种实现（simple、avx、sse、neon）—— 由元素类型分开。

### 为什么不放 trait 默认方法

默认实现会抹掉分支 —— 每个度量必须自己实现 similarity 与 preprocess。

### 为什么度量是零大小结构体

四种度量不存数据 —— 行为只在 trait 方法里，实例只是标签。

### distance() 与 similarity() 的关系

distance 给枚举、similarity 给分数 —— 两个接口并存，调用方按需要选。

### MetricPostProcessing 的职责边界

只做展示分数的转换，不做排序 —— 排序用 similarity 原始值。


### 结构小结

两个 trait 加四种度量结构，再加三个阈值常量 —— 度量层的全部数据结构就这些。


### strategy 与度量

度量决定走哪个实现：Metric 的实现类型决定 similarity 的代码路径 —— 无虚表。


### 为什么 trait 没有默认实现

四种度量的公式各不相同 —— 默认会掩盖差异，每个实现自己写。


### 结构收尾

度量层的结构很薄：trait、结构体与常量 —— 重的是实现。

## 一次操作里数据怎么变

### 一次 euclid_similarity

AVX+FMA 且维度 >=32 → euclid_similarity_avx；SSE 且 >=16 → euclid_similarity_sse；NEON（aarch64）→ neon 版；否则标量 — 都返回 -Σ(a-b)²。

### 一次 cosine_preprocess

先算 length = Σx²，若 is_length_zero_or_normalized 就原样返回，否则 length.sqrt() 后逐元素除。

### 一次 is_length_zero_or_normalized

length < f32::EPSILON 或 (length - 1.0).abs() <= 1e-6 即认为归一化 —— docstring 说不要检查精确 1.0。

### 一次 test_cosine_stable_preprocessing

100 次随机向量验证二次归一化结果不变 —— 幂等有测试。

### 一次 postprocess 的欧氏

score 是负平方距离：abs() 去符号、sqrt() 还原成真实距离 —— 展示层拿到的是可理解的值。

### 一次查询向量的预处理

查询向量也必须经过同样的 preprocess —— trait 注释说是必要变换，使用方契约。

### 一次 similarity 的调用链

高层调 Metric::similarity 得到 ScoreType，排序后再调 MetricPostProcessing::postprocess 转成展示分数。

### 一次 AVX+FMA 的判断

is_x86_feature_detected!("avx") 与 FMA —— 两个特性都要有才走 avx 分支。

### 一次余弦归一化的分支

长度为零或已归一化就返回原向量 —— 否则 sqrt 后逐元素除。

### 一次 DotProductMetric 的 similarity

点积越大越相似 —— 直接返回内积。

### 一次 NEON 分支

#[cfg(target_arch = "aarch64")] 里的 neon 实现 —— 其他平台没有这段。

### 一次 unsafe intrinsic

每个分支都用 unsafe 调 intrinsic —— CPU 特性已确认是前提。

### 一次 EPSILON 常量

f32::EPSILON 是最小可表示正数 —— 判断零向量的阈值。

### 一次 1e-6 的容差

长度与 1 的差不超过 1e-6 就认为已归一化 —— 浮点误差的让步。

### 一次 CosineMetric::similarity

直接转发 DotProductMetric::similarity —— 因为向量已归一化。

### 一次 cosine_preprocess 的两步

先算 length = Σx²，再判断是否归一化 —— 然后才 sqrt 与逐元素除。

### 一次 MetricPostProcessing 的调用

排序之后调 postprocess(score) —— 把相似度转成展示分数。

### 一次 manhattan 的累加

负绝对差和 |a-b| 累加 —— 与欧氏同构但用 L1。

### 一次 avx 的维度检查

v1.len() >= MIN_DIM_SIZE_AVX（32）与 is_x86_feature_detected!("avx") —— 两个条件同时成立。

### 一次测试的名字

test_cosine_stable_preprocessing —— 幂等性的回归测试，在 tools.rs 里。

### 一次 f16 的 SIMD

半精度有自己的一套 avx 与 sse —— 不是套 f32 的。

### 一次 norm 退化

零向量的 length 为 0 小于 EPSILON —— 原样返回不会产生 NaN。

### 一次 AVX 与 FMA

两个特性都要 is_x86_feature_detected! 通过才走 —— FMA 是乘加一体指令。

### 一次 NEON 的 cfg

#[cfg(target_arch = "aarch64")] —— 编译期决定这段是否存在。

### 一次点积的负值

点积本身可负 —— 与欧氏的负平方不同，负值不代表「更远」。

## 边界与常见误解

- 「距离越小越近」：约定反过来，similarity 越大越近 —— 欧氏返回负平方距离。
- 「余弦要在 similarity 里归一化」：不，归一化只在 preprocess 里做，CosineMetric::similarity 直接转发点积。
- 「归一化检查精确等于 1」：检查 <= 1e-6 —— 防止浮点误差让多次归一化不稳定。
- 「AVX 对所有维度都快」：短于 32 维走标量更快 —— 避免 SIMD 启动开销。
- 「预处理只对入库做就行」：查询向量也要做同样的 preprocess —— 否则点积语义不对。
- 「NEON 在所有 ARM 上都用」：NEON 是 aarch64 的分支 —— 其他平台走标量。
- 「unsafe 没有前提」：每个分支的 unsafe 都建立在 CPU 特性已确认之上。
- 「postprocess 对每种度量一样」：欧氏与曼哈顿要还原，点积与余弦原样返回。
- 「三种元素类型共用一套实现」：bit 精度不同，metric_f16 与 metric_uint 各有自己的 SIMD 版本。

- 为什么负号：把「越小越近」的距离映射成「越大越近」的相似度 —— 排序方向统一。
- 为什么检查 EPSILON：零向量或未归一化向量不能做归一化 —— 否则除零。

- 三个分支的优先级：先 AVX+FMA、再 SSE、再 NEON，最后标量 —— 顺序不能乱。
- 为什么不用 exact 1.0：浮点计算的长度不可能恰好为 1 —— 用容差判断。
