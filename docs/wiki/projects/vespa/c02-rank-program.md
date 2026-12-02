---
project: vespa
feature: rank-program
title: 分阶段排名程序与依赖解析
page_type: feature
schema_version: 1
refs:
  - path: searchlib/src/vespa/searchlib/fef/rank_program.h
    symbols: [RankProgram, BlueprintResolver, get_seeds, get_all_features, LazyValue, FeatureResolver, setup]
  - path: searchlib/src/vespa/searchlib/fef/ranksetup.h
    symbols: [RankSetup, SortSelection, MutateOperation, _first_phase_resolver, _second_phase_resolver, configure]
---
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
