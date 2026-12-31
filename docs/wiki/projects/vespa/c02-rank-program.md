---
project: vespa
feature: rank-program
title: 分阶段排名程序与依赖解析
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/fef/rank_program.h
    symbols: [RankProgram, BlueprintResolver, get_seeds, get_all_features, LazyValue, FeatureResolver, setup]
  - path: searchlib/src/vespa/searchlib/fef/ranksetup.h
    symbols: [RankSetup, SortSelection, MutateOperation, _first_phase_resolver, _second_phase_resolver, configure]
---

<figure class="wiki-viz" data-viz="vespa-c02-rank-program" data-kind="flow-chart" data-title="c02-rank-program"></figure>

## 一句话职责

把命名特征的依赖图编译成惰性执行的 `RankProgram`，并为初排、精排、摘要、dump 各建一个解析器与程序。

## 机制是什么

`rank_program.h`（97 行）docstring 把 `RankProgram` 定义为「able to lazily calculate a set of feature values」——输出被包装成 `LazyValue`，只有对某个 docid 真正取值时才计算。它持有 `BlueprintResolver::SP _resolver`、`Stash _hot_stash` / `_cold_stash`、`std::vector<FeatureExecutor*> _executors`、`MappedValues _unboxed_seeds`、`ValueSet _is_const`。**常量特征在 setup 阶段一次算完**，非常量才按文档执行。

`ranksetup.h`（521 行）docstring 说 `RankSetup`「contains information about how initial and final rank should be calculated ... resolves dependencies between named features and also acts as a factory for RankContext objects」。它持有五个 resolver：`_first_phase_resolver` / `_second_phase_resolver` / `_match_resolver` / `_summary_resolver` / `_dumpResolver`，外加 `_sort_resolver`——**每个阶段一棵独立的特征依赖树**。

## 怎么实现的

`RankProgram::setup(md, queryEnv, featureOverrides, profiler)` 按注释「creating the needed feature executors and wiring them together ... pre-calculate all constant features」：先由 resolver 决定执行器集合，用 `check_const` / `run_const` 把常量部分提前算掉，再 `unbox` seed。`get_seeds()` 返回 `FeatureResolver`，docstring 说明排名阶段的程序只有一个 seed，而 summary/dump 程序有多个 seed。`get_all_features()` 仅用于调试测试。

`RankSetup` 把大量排序策略做成字段：两阶段分数上限 `_first_phase_rank_score_drop_limit` / `_second_phase_rank_score_drop_limit`、`_heapSize` / `_arraySize` / `_estimatePoint` / `_estimateLimit`、退化控制 `_degradationAttribute` / `_degradationMaxHits` / `_degradationSamplePercentage` / `_degradationPostFilterMultiplier`、多样性 `_diversityAttribute` / `_diversityMinGroups` / `_diversityCutoffFactor`、软超时 `_softTimeoutEnabled` / `_softTimeoutTailCost`、以及过滤优先相关的 `_global_filter_lower_limit` / `_filter_first_upper_limit` / `_filter_first_exploration` / `_exploration_slack`。`SortSelection` 结构把「本次查询选了哪些 sort 特征、每个在 seed 里的下标」打包，`MutateOperation`（attribute + operation）允许在 match / first-phase / second-phase / summary 四个点做属性变更。

## 关键取舍

**源码事实：** `searchlib/src/vespa/searchlib/fef/rank_program.h`（97 行）docstring「lazily calculate a set of feature values ... wrapped in a LazyValue ... need unpack any relevant posting information into the MatchData」；字段 `_hot_stash` / `_cold_stash` / `_is_const`，方法 `check_const` / `run_const` / `unbox` / `get_seeds` / `get_all_features`；注释「Programs for ranking phases will only have a single seed while programs used for summary features or scraping will have multiple seeds」。`ranksetup.h`（521 行）有 `_first_phase_resolver` / `_second_phase_resolver` / `_match_resolver` / `_summary_resolver` / `_dumpResolver` / `_sort_resolver`，以及 `SortSelection` / `MutateOperation` / `_softTimeoutEnabled` / `_diversityAttribute` / `_filter_first_exploration` 等字段。

**架构推论：** 常量特征在 setup 期一次算完，把「与文档无关的计算」移出每文档热路径——**惰性计算 + 常量折叠**。

**架构推论：** 每个阶段独立 resolver，让初排用轻量特征、精排用重特征（如 ONNX）——**两阶段排序的经典分治**。

**架构推论：** seed 数量差异（排名一个、摘要多个）说明**同一套执行器图能服务不同输出需求**。

**架构推论：** 退化/多样性/软超时都做成 RankSetup 字段，说明**排序策略是配置驱动的**，不是写死在代码里。

**而有一处主核明显更强：** 主核有 `EXPLAIN ANALYZE` 与 `pg_stat_statements`，能看到每步算子的实际行数/耗时和慢查询模式；Vespa 的 `ExecutionProfiler` 虽然存在（`setup` 参数），**但没有「按查询持久化的执行画像」可查询**。

对 agent 的启示有五条。其一，**惰性求值 + 常量折叠**是打分热路径的标配。其二，**多阶段排序**用轻量召回、重量精排。其三，**一套执行图服务多种输出**（排序/摘要/解释）。其四，**排序策略配置化**，便于 A/B。其五，**执行画像要可持久化查询**，否则优化没有数据支撑。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `searchlib/src/vespa/searchlib/fef/rank_program.h` | `RankProgram` | 惰性特征程序（97 行） |
| `searchlib/src/vespa/searchlib/fef/rank_program.h` | `BlueprintResolver` / `FeatureResolver` | 依赖解析与 seed 定位 |
| `searchlib/src/vespa/searchlib/fef/rank_program.h` | `LazyValue` / `get_seeds` / `get_all_features` | 惰性取值与多 seed 输出 |
| `searchlib/src/vespa/searchlib/fef/rank_program.h` | `setup` / `_is_const` / `_hot_stash` | 执行器装配与常量折叠 |
| `searchlib/src/vespa/searchlib/fef/ranksetup.h` | `RankSetup` | 两阶段排序总配置（521 行） |
| `searchlib/src/vespa/searchlib/fef/ranksetup.h` | `SortSelection` / `MutateOperation` | 排序特征选择与阶段属性变更 |
| `searchlib/src/vespa/searchlib/fef/ranksetup.h` | `_first_phase_resolver` / `_second_phase_resolver` | 初排/精排独立依赖树 |
| `searchlib/src/vespa/searchlib/fef/ranksetup.h` | `configure` / `_diversityAttribute` / `_softTimeoutEnabled` | 配置入口与策略字段 |

## 参考

- [Vespa 源码仓库](https://github.com/vespa-engine/vespa)
- [Vespa 排名框架文档](https://docs.vespa.ai/en/ranking.html)
- [PostgreSQL EXPLAIN ANALYZE 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

RankProgram 与主核的执行器在「**依赖图如何变成可复用执行计划**」这个问题上同构——前者是特征 DAG，后者是算子树。

**特征 DAG vs 执行算子树：** `BlueprintResolver` 解析命名特征依赖，和主核 planner 解析表达式/函数依赖同构——**声明式依赖、命令式执行**。

**常量折叠 vs 常量表达式预计算：** `check_const` / `run_const` 在 setup 期算常量，主核 planner 会把 `1+2` 折叠成 3——**同一优化思路**。

**两阶段排序 vs 自底向上 vs 顶 N：** 初排轻量、精排重量，对应主核先走索引缩小候选再做精确排序/Top-N——**把昂贵计算推迟到最小候选集**。

**SortSelection vs ORDER BY 列绑定：** 它把公共特征名映射到 seed 下标，和主核把排序键绑定到 targetlist 槽位同构——**名字到物理位置的映射**。

**而有一处主核明显更强：** 主核 `EXPLAIN (ANALYZE, BUFFERS)` 给出每节点实际行数与耗时；Vespa 的 profiler 只是可选调试参数，**没有把执行画像持久化为可查询记录**。

对 agent 的启示有五条。其一，**依赖图要编译而非解释执行**。其二，**常量折叠要在装配期**。其三，**两阶段排序省钱**。其四，**策略字段化便于 A/B**。其五，**执行画像要落盘可查**。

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
