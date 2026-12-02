---
project: qdrant
feature: distance-metric
title: 距离度量与 SIMD 分派
page_type: feature
schema_version: 1
refs:
  - path: lib/segment/src/spaces/metric.rs
    symbols: [Metric, MetricPostProcessing]
  - path: lib/segment/src/spaces/simple.rs
    symbols: [EuclidMetric, CosineMetric, MIN_DIM_SIZE_AVX]
---
## 一句话职责

用 `Metric` trait 统一四种距离的定义与预处理，并在运行时按 CPU 特性与维度选择标量/AVX/SSE/NEON 实现。

## 机制是什么

`lib/segment/src/spaces/` 是距离度量的家。`metric.rs`（22 行）定义两个 trait：

- **`Metric<T>`**：`distance() -> Distance`（返回枚举）、`similarity(v1, v2) -> ScoreType`（**值越大越近**）、`preprocess(vector) -> DenseVector`（入库前变换，如归一化）；
- **`MetricPostProcessing`**：`postprocess(score)` 把内部相似度转成展示分数（如欧氏距离要 `abs().sqrt()`）。

**关键约定：「similarity 越大越近」而非「距离越小越近」**。所以 `euclid_similarity` 返回 `-Σ(a-b)²`（负平方距离），`manhattan_similarity` 返回负绝对差和。这样所有排序代码只需统一的 max-heap，不必为每种距离反转比较方向。

`simple.rs`（278 行）实现四种度量对应的结构体：`DotProductMetric`、`CosineMetric`、`EuclidMetric`、`ManhattanMetric`。此外有 `metric_f16`（半精度）与 `metric_uint`（uint8）两个子模块，各自都有 simple / avx / sse / neon 实现——同一套接口适配三种向量元素类型。

**SIMD 分派是运行时 + 编译期双层**：`#[cfg(target_arch = "x86_64")]` 决定代码是否存在，`is_x86_feature_detected!("avx")` 决定运行时是否走它；还要 `v1.len() >= MIN_DIM_SIZE_AVX`（32）或 `>= MIN_DIM_SIZE_SIMD`（16），短向量用标量版更快（避免 SIMD 启动开销）。

## 怎么实现的

**欧氏距离的 `similarity`** 依次判断：AVX+FMA 且维度 ≥32 → `euclid_similarity_avx`；SSE 且 ≥16 → `euclid_similarity_sse`；NEON（aarch64）→ neon 版；否则 `euclid_similarity`（`-Σ(a-b)²`）。每个分支都用 `unsafe` 调用 intrinsic，因为 CPU 特性已确认。

**余弦距离的实现方式是「预归一化 + 点积」**：`CosineMetric::similarity` 直接转发 `DotProductMetric::similarity`；真正的归一化在 `preprocess` 里做——`cosine_preprocess` 先算 `length = Σx²`，若 `is_length_zero_or_normalized(length)` 就原样返回，否则 `length.sqrt()` 后逐元素除。

**`is_length_zero_or_normalized` 的幂等设计**（`tools.rs`）：判断 `length < f32::EPSILON || (length - 1.0).abs() <= 1e-6`。docstring 解释「we don't check exactly 1.0 but close enough. It prevents multiple normalization iterations from being unstable due to floating point errors」。`test_cosine_stable_preprocessing` 用 100 次随机向量验证二次归一化结果不变——这是「预处理幂等」的明确契约。

**`MetricPostProcessing` 的欧氏实现** `score.abs().sqrt()`：因为相似度是负平方距离，`abs()` 去掉符号、`sqrt()` 还原为真实距离。曼哈顿返回 `score.abs()`，点积/余弦直接返回 score。

**预处理发生在入库时**（trait 注释：「Necessary vector transformations performed before adding it to the collection」），所以查询向量也必须经过同样的 `preprocess`——这是使用方契约，不是 trait 自动完成的。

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
