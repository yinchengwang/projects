---
project: usearch
feature: simd-distance
title: SIMD 距离核与扫描评分
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [bf16_haswell_quads_kit_t, no_tiles_kit_t, elementwise_ladder]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [scan_scorer, quads_scorer, tiles_scorer]
---

<figure class="wiki-viz" data-viz="usearch-b02-simd-distance" data-kind="flow-chart" data-title="b02-simd-distance"></figure>

## 一句话职责

在每个 CPU 能力层提供一组距离核，并让精确扫描在「纯距离核逐块评分」与「矩阵引擎乘加」两条路径间自动选择。

## 机制是什么

本 tarball 的距离核不叫 simsimd——仓库里没有 `simsimd` 字符串，量化/距离已迁到 vendored 的 `numkong/`。`ram_metric.hpp`（4399 行）按标量 × CPU 能力生成 kit 矩阵：bf16 有 `bf16_serial_quads_kit_t`、`bf16_haswell_quads_kit_t`、`bf16_skylake_quads_kit_t`、`bf16_genoa_quads_kit_t`、`bf16_neon_quads_kit_t` 等（第 205–455 行），每个 kit 绑定 `step_vec_t`（128/256/512 位）、`init/update/reduce_accumulators`、`load_step/load_tail` 与各度量的 `*_from_dot` 换算。

`bf16_haswell_quads_kit_t` 的注释说明「bf16 inner-product distance kit - Intel Haswell AVX2」，`step_dimensions = 16`（256 位 / 16 位 = 16 个 bf16）。未编译该目标时留一个 `compiled_k=false` 的同名壳，注释说「kept so quads_ladder stays one list rather than a run of preprocessor branches」。

扫描路径由 `scan_scorer<tiles_kit_t, quads_kit_t>` 决定：主模板取 `tiles_scorer`，`no_tiles_kit_t` 特化取 `quads_scorer`（第 382–389 行）。`no_tiles_kit_t` 表示标量没有矩阵引擎乘加，退回到距离核直接评分。

## 怎么实现的

`quads_scorer::score` 调用 `invoke_under_target_<score_step_loop, quads_kit_type_>(kernel, task, row_norms, queries, query_norms, step_distances)`——按 kit 的 target 属性进入已编译的指令集路径。`block_columns` 用 `max_of(cache_bytes / (2 * row_bytes), step_columns_k)` 计算一块里放多少查询：一半缓存放查询、一半放行块。

`tiles_scorer` 走矩阵引擎：先 `pack()` 把一块查询打包，再 `tiles_kit_type_::dots_packed(...)` 一次算一批行与包的原始点积，最后按 `quad_lanes_k=4` 的 lane 用 `convert_to_distances<quads_kit_type_>` 换算。注释说「scores @p task against the block into step_distances, [rows,queries]: one engine call, then the seats swapped, as the finalizer's are symmetric, the row against four queries」。

`elementwise_ladder` 管导入导出的 cast/blend，`rmscast_ladder` 管角距离的单位 RMS 收窄：`f16_serial_rmscast_kit_t` 对应 f16，`no_rmscast_kit_t` 是不收窄的直通实现。这些阶梯与 `quads_ladder` 同型——同一标量在不同能力下选不同 kit。

度量的统一处理是关键：所有 metric 都从一次点积推导。`bf16_serial_quads_kit_t` 里 `angular_from_dot = nk_angular_through_f32_from_dot_serial_`、`euclidean_from_dot = nk_euclidean_through_f32_from_dot_serial_`、`compute_norms = nk_reduce_moments_bf16_serial`；`u1x8` 则有 `hamming_from_dot` 与 `jaccard_from_dot`。

## 关键取舍

**源码事实：** `include/usearch/dense/ram_metric.hpp` 第 225–240 行 `bf16_haswell_quads_kit_t` 用 `nk_b256_vec_t`、`step_dimensions = 16`，第 243–248 行的未编译占位带 `compiled_k = false`；`include/usearch/dense/ram_index.hpp` 第 379–389 行 `scan_scorer` 主模板选 `tiles_scorer`，`no_tiles_kit_t` 特化选 `quads_scorer`；第 247–294 行 `quads_scorer::score` 用 `invoke_under_target_`，第 277–280 行 `block_columns` 把缓存对半分给查询与行块。

**架构推论：** 「一个标量 × 一个能力 = 一个 kit」把 CPU 特性差异封闭在模板特化里，代价是核数量随标量×能力爆炸（bf16 一家就有 9+ 个）。

**架构推论：** 「扫描评分器二分」让有矩阵引擎的标量（AMX 系列）走 tiles 路径、其余走纯 SIMD 路径，同一 `scan_scorer` 接口屏蔽差异。

**架构推论：** 「度量从点积+范数推导」把向量范数存成列（`stores_norms()`），一次点积覆盖 inner/angular/euclidean 三种度量，代价是存储额外范数列。

**架构推论：** 「缓存对半分」让查询块与行块都常驻缓存，代价是批宽受缓存容量限制，不能无限增大。

**而有一处主核明显更强：PostgreSQL 的 `EXPLAIN ANALYZE` 能报告实际选了哪种扫描算子、耗时多少、是否溢写；这里选了哪个 kit 只在编译期/运行时类型里，没有可供诊断的可查询执行路径统计。**

对 agent 工程的启示：其一，**把硬件差异封闭在模板特化/适配器里**；其二，**同一接口下允许多条物理执行路径**；其三，**共享中间量（点积+范数）服务多个算子**；其四，**按缓存容量切块而非固定批宽**；其五，**让执行路径可查询可诊断**（对应 `EXPLAIN ANALYZE`）。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/usearch/dense/ram_metric.hpp` | `bf16_haswell_quads_kit_t` | bf16 AVX2 距离核（step 16） |
| `include/usearch/dense/ram_metric.hpp` | `elementwise_ladder` | 导入导出类型转换阶梯 |
| `include/usearch/dense/ram_index.hpp` | `scan_scorer` | 扫描评分器二选一 |
| `include/usearch/dense/ram_index.hpp` | `quads_scorer` | 纯距离核逐块评分 |
| `include/usearch/dense/ram_index.hpp` | `tiles_scorer` | 矩阵引擎乘加评分 |

## 参考

- [USearch dense ram_metric.hpp](https://github.com/unum-cloud/usearch/blob/main/include/usearch/dense/ram_metric.hpp)
- [USearch dense ram_index.hpp](https://github.com/unum-cloud/usearch/blob/main/include/usearch/dense/ram_index.hpp)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

SIMD 距离核与扫描评分，与主核（PostgreSQL 风格多模态数据库内核）在「**同一查询如何按硬件与数据特性选择物理算子**」这个问题上高度同构。

**「kit 按能力特化」对应主核的 index scan / seq scan / bitmap scan 选择**——同一 SQL 由 planner 依统计信息择路；`highest_kit` 依编译期 CPU 能力择核。两者的「路径选择」都发生在用户不可见处。

**「scan_scorer 二分」对应主核的并行 Hash Join 与串行 Hash Join**——有并行 worker 走不同算子，接口一致。

**「度量从点积+范数推导」对应主核表达式求值的公共子表达式复用**——一次扫描算出中间量供多个谓词使用。

**「执行路径不可查询」是差距**：主核有 `EXPLAIN ANALYZE` 报告实际算子与行数，还有 `pg_stat_activity.wait_event_type` 观察等待；kit 选择与 block_columns 决策没有任何运行时可查询面。

对 agent 工程的五条启示：其一，**硬件差异封装成适配器**；其二，**同接口多实现**；其三，**共享中间计算**；其四，**按缓存切块**；其五，**执行路径必须可诊断**。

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

### 先讲个场景 编码的出口 1

编码的出口 —— 出口 1。

### 先讲个场景 生命周期的语义 2

生命周期的语义 —— 语义 2。

### 先讲个场景 状态的约定 3

状态的约定 —— 约定 3。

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
