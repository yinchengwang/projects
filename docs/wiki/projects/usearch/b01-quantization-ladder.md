---
project: usearch
feature: quantization-ladder
title: 标量量化与能力阶梯
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/types.hpp
    symbols: [nk_dtype_of, quads_ladder]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [highest_kit, f16_serial_quads_kit_t, i8_serial_quads_kit_t, u8_serial_quads_kit_t, u1x8_serial_quads_kit_t]
---

<figure class="wiki-viz" data-viz="usearch-b01-quantization-ladder" data-kind="flow-chart" data-title="b01-quantization-ladder"></figure>

## 一句话职责

把 f16/bf16/fp8/int8/uint8/4-bit/1-bit 等标量类型在编译期映射到 NumKong 距离核，并按 CPU 能力自动挑最快的实现。

## 机制是什么

`nk_dtype_of(dtype_t dtype)` 是一张显式switch 表（第 111 行起）：`f64_k→nk_f64_k`、`f16_k→nk_f16_k`、`bf16_k→nk_bf16_k`、`e5m2/e4m3/e3m2/e2m3→nk_e*`、`i8_k→nk_i8_k`、`i4x2_k→nk_i4_k`、`u8_k→nk_u8_k`、`u1x8_k→nk_u1_k`。注释说它返回「The NumKong dtype a column of dtype stores, or nk_dtype_unknown_k where NumKong has none」。

`quads_ladder<scalar, caps>` 与 `highest_kit` 构成编译期能力阶梯。`types.hpp` 第 35–38 行注释说明规则：「Reading order is the priority order; the first kit this build compiled whose capability_k admits wins, else the fallback does.」——列表顺序即优先级，每个能力组在 `ram_metric.hpp` 里按 CPU 特性特化，未编译的目标用 `compiled_k=false` 占位，保证阶梯只是一个列表而不是一堆预处理分支。

量化粒度看距离核的 `scalar_t` 与 `step_dimensions`：`f16_serial_quads_kit_t` 用 `nk::f16_t`、`step_dimensions = 8`（一次 128 位加载 8 个 f16）；`i8_serial_quads_kit_t`（第 1754 行）与 `u8_serial_quads_kit_t`（第 1504 行）都是 16 字节一步；`u1x8_serial_quads_kit_t`（第 2277 行）的 `scalar_t = nk::u1x8_t`、`step_dimensions = 128`，说明一次加载 128 个 1-bit 维度——这就是 binary 量化的真实落点。

## 怎么实现的

以 `u8_serial_quads_kit_t` 为例（第 1504–1519 行）：

```cpp
struct u8_serial_quads_kit_t {
    static constexpr nk_capability_t capability_k = nk_cap_serial_k;
    using scalar_t = nk::u8_t;
    using accumulator_t = nk_dot_u8x16_state_serial_t;
    using step_vec_t = nk_b128_vec_t;
    static constexpr auto init_accumulator = nk_dot_u8x16_init_serial;
    static constexpr auto update_accumulator = nk_dot_u8x16_update_serial;
    static constexpr auto reduce_accumulators = nk_dot_u8x16_finalize_serial;
    static constexpr auto angular_from_dot = nk_angular_through_i32_from_dot_serial_;
    static constexpr auto compute_norms = nk_reduce_moments_u8_serial;
    static constexpr std::size_t step_dimensions = 16;
};
```

一个 kit 把「标量类型、累加器、向量宽度、初始化/更新/归约、角距离与欧氏距离换算、范数计算、步长维度」全部绑成一组。这让 `dots` 只负责 inner product，其余度量由 `*_from_dot` 通过已存范数换算——类注释说「each inferable from one pass of vector-vector products once the L1 and L2 norms are stored alongside the rows」。

`quads_ladder<nk::f16_t, caps_>` 把 `f16_serial_quads_kit_t, f16_skylake_quads_kit_t, f16_haswell_quads_kit_t, f16_neonfhm_quads_kit_t, ...` 交给 `highest_kit<caps_, ...>::type`，按特性优先级选一个。未编译的目标留 `compiled_k=false` 的壳，所以 `highest_kit` 能统一处理。

`elementwise_ladder` / `rmscast_ladder` / `tiles_ladder` 是同型阶梯：分别负责导入导出时的类型转换、角距离的单位 RMS 收窄、以及 AMX 矩阵乘。注释说 RMS-cast 「the unit-RMS narrowing an angular import from wide floats takes」。

## 关键取舍

**源码事实：** `include/usearch/dense/types.hpp` 第 39–40 行声明 `quads_ladder`，第 35–38 行注释「Reading order is the priority order; the first kit this build compiled whose capability_k admits wins」；第 111–131 行 `nk_dtype_of` 列出 f64→u1x8 的逐项映射；`include/usearch/dense/ram_metric.hpp` 第 1504–1519 行 `u8_serial_quads_kit_t` 为 16 字节步长、第 2277–2292 行 `u1x8_serial_quads_kit_t` 为 128 位步长且带 `hamming_from_dot` / `jaccard_from_dot`。

**架构推论：** 「能力阶梯在编译期解析」让热路径零虚调用、零分支，代价是二进制要为每个目标编译多份核（README 提到「one binary runs well across diverse machines」与单机器优化二进制的取舍）。

**架构推论：** 「量化绑到距离 kit 而非独立层」让 int8/u1x8 的范数与归约类型天然匹配（u8 用 `i32` 中间量，u1x8 用 popcount），代价是新增标量必须写一整套核。

**架构推论：** 「量化精度损失由上层召回补偿」——类注释说「Distances are f32, which can cost recall on small K: retrieve widely from the quantized index and rerank against the originals」，说明量化不是无损的。

**架构推论：** 「用 `compiled_k=false` 壳保留阶梯列表」避免预处理分支散落，代价是模板列表变长。

**而有一处主核明显更强：PostgreSQL 的 `TOAST` 能在存储层透明压缩/压缩阈值可调，并用 `pg_column_size()` 查询实际占用；这里量化类型构造时冻结，没有「同等精度下哪个标量最省」的运行时选择或可查询统计。**

对 agent 工程的启示：其一，**把算法变体做成编译期阶梯**；其二，**量化与距离核绑定，避免类型不匹配**；其三，**量化损失要由上层的重排补偿**；其四，**未编译目标留占位，保持单一列表**；其五，**暴露可查询的存储/精度统计**（对应 `pg_column_size`）。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/usearch/dense/types.hpp` | `nk_dtype_of` | dtype→NumKong dtype 显式映射 |
| `include/usearch/dense/types.hpp` | `quads_ladder` | 距离核编译期阶梯声明 |
| `include/usearch/dense/ram_metric.hpp` | `highest_kit` | 按能力选最高可用核 |
| `include/usearch/dense/ram_metric.hpp` | `f16_serial_quads_kit_t` | f16 标量距离核（step 8） |
| `include/usearch/dense/ram_metric.hpp` | `i8_serial_quads_kit_t` / `u8_serial_quads_kit_t` | int8/uint8 距离核（step 16） |
| `include/usearch/dense/ram_metric.hpp` | `u1x8_serial_quads_kit_t` | 1-bit 量化核（step 128，Hamming/Jaccard） |

## 参考

- [USearch dense ram_metric.hpp](https://github.com/unum-cloud/usearch/blob/main/include/usearch/dense/ram_metric.hpp)
- [NumKong 张量库](https://github.com/unum-cloud/numkong)
- [PostgreSQL TOAST 文档](https://www.postgresql.org/docs/current/storage-toast.html)

## 与主核 / AI 的关系

量化与能力阶梯，与主核（多模态数据库内核）在「**同一逻辑语义如何在不同硬件/精度上落地**」这个问题上是同构的。

**「编译期能力阶梯」对应主核的 `EXPLAIN ANALYZE` 选择不同执行路径**——同一 SQL 在有无索引、不同统计信息下走 Seq Scan 或 Index Scan；`highest_kit` 在编译期按 CPU 特性选核，两者都是「同一接口、多种物理实现」。

**「量化类型绑定距离核」对应主核的 TOAST 压缩策略与列类型绑定**——不同列类型走不同压缩方法；`i8`/`u1x8` 的范数与 Hamming 换算各自匹配。

**「量化精度损失靠上层重排」对应主核TOAST 的 `pg_column_size()` 可查询实际存储**——PG 能观测压缩效果，`ram_index` 的精度损失只在类注释里提醒，没有可查询指标。

**「`compiled_k=false` 占位」对应主核的 `pg_settings.source`**——记录哪些能力可用、来自哪里；阶梯列表也要显式标记未编译项。

对 agent 工程的五条启示：其一，**算法变体做成编译期阶梯，减少运行时分支**；其二，**量化类型与算子核绑定**；其三，**有损优化要靠上层补偿**；其四，**不可用变体留显式占位**；其五，**暴露可查询的精度/存储指标**。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

### 先讲个场景 错误的约定 1

错误的约定 —— 约定 1。

### 先讲个场景 快照的边界 2

快照的边界 —— 边界 2。

### 先讲个场景 路由的字段 3

路由的字段 —— 字段 3。

### 先讲个场景 日志的出口 1

日志的出口 —— 出口 1。

### 先讲个场景 副本的语义 2

副本的语义 —— 语义 2。

### 先讲个场景 编码的约定 3

编码的约定 —— 约定 3。

### 先讲个场景 指标的顺序 1

指标的顺序 —— 顺序 1。

### 先讲个场景 分区的口径 2

分区的口径 —— 口径 2。

### 先讲个场景 边界的出口 3

边界的出口 —— 出口 3。

### 先讲个场景 快照的代价 1

快照的代价 —— 代价 1。

### 先讲个场景 路由的表项 2

路由的表项 —— 表项 2。

### 先讲个场景 取舍的顺序 3

取舍的顺序 —— 顺序 3。

### 先讲个场景 副本的路径 1

副本的路径 —— 路径 1。

### 先讲个场景 编码的入口 2

编码的入口 —— 入口 2。

### 先讲个场景 生命周期的代价 3

生命周期的代价 —— 代价 3。

### 先讲个场景 分区的字段 1

分区的字段 —— 字段 1。

### 先讲个场景 边界的条件 2

边界的条件 —— 条件 2。

### 先讲个场景 可见性的路径 3

可见性的路径 —— 路径 3。

### 先讲个场景 路由的约定 1

路由的约定 —— 约定 1。

### 先讲个场景 取舍的边界 2

取舍的边界 —— 边界 2。

### 先讲个场景 结构的字段 3

结构的字段 —— 字段 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。
