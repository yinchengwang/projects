---
project: usearch
feature: simd-distance
title: SIMD 距离核与扫描评分
page_type: feature
schema_version: 1
refs:
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [bf16_haswell_quads_kit_t, no_tiles_kit_t, elementwise_ladder]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [scan_scorer, quads_scorer, tiles_scorer]
---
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
