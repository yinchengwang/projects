---
project: vespa
feature: blueprint-queryeval
title: 查询蓝图计划树
page_type: feature
schema_version: 1
refs:
  - path: searchlib/src/vespa/searchlib/queryeval/blueprint.h
    symbols: [Blueprint, HitEstimate, OptimizePass, State, FieldSpecBaseList, GlobalFilterLimits]
  - path: searchlib/src/vespa/searchlib/queryeval/intermediate_blueprints.h
    symbols: [AndBlueprint, OrBlueprint, WeakAndBlueprint, RankBlueprint, NearBlueprint, IntermediateBlueprint]
---
## 一句话职责

用 `Blueprint` 把查询表示成带命中估计与代价等级的迭代器工厂树，先优化排序再生成真正的搜索迭代器。

## 机制是什么

Vespa 的查询执行有**两层 IR**：用户查询先变成 `Blueprint` 树，优化后才变成 `SearchIterator` 树。源码 docstring 把 Blueprint 定义为「an intermediate representation of a search ... a tree of search iterator factories annotated with meta-data about the fields to be searched, how match information is to be exposed to the ranking framework and estimates for the number of results」。它携带三类元数据：字段规格 `FieldSpecBaseList`、命中估计 `HitEstimate(estHits, empty)`、代价等级 `cost_tier`（`COST_TIER_NORMAL=1` / `COST_TIER_EXPENSIVE=2` / `COST_TIER_MAX=255`）。

这个中间层存在的意义是**在昂贵迭代器创建之前做代价决策**：`Blueprint::Options` 有 `sort_by_cost`、`allow_force_strict`、`keep_order`、`preserve_children` 四个开关，通过线程局部 `bind_opts` 影响规划期的 `optimize`/`sort`。注释明确：「thread local Options are used during query planning (calculate_flow_stats/sort)」。

## 怎么实现的

`blueprint.h`（590 行）里 `State` 用位域压缩元数据：`uint32_t _tree_size : 20`、`bool _estimateEmpty : 1`、`bool _allow_termwise_eval : 1`、`uint8_t _cost_tier`。`HitEstimate` 的 `operator<` 把空估计排在非空之前，相同空性下按 `estHits` 排——**规划器可以直接对估计排序**。`GlobalFilterLimits` 用两个 `std::optional<double>` 表示过滤的上下界。

`intermediate_blueprints.h`（233 行）定义可优化的中间节点：`AndBlueprint` / `OrBlueprint` / `WeakAndBlueprint` / `RankBlueprint` / `NearBlueprint` / `ONearBlueprint` / `AndNotBlueprint` / `SourceBlenderBlueprint`。每个都实现 `calculate_flow_stats`、`combine`（合并孩子命中估计）、`exposeFields`、`optimize_self`、`sort`、`createIntermediateSearch`。`WeakAndBlueprint` 额外维护 `WeakAndPriorityQueue _scores`、`_n`、`StopWordStrategy _stop_word_strategy`、`_weights`、`MatchingPhase _matching_phase`——**WeakAnd 的「取前 n 个 term 的最低分门槛」被显式建模为计划节点状态**。`RankBlueprint::isRank()` 返回 true，`calculate_cost_tier()` 取第一个孩子的代价等级——**代价沿树传播**。

## 关键取舍

**源码事实：** `searchlib/src/vespa/searchlib/queryeval/blueprint.h`（590 行）docstring「A Blueprint is an intermediate representation of a search ... a tree of search iterator factories annotated with ... estimates for the number of results」；`State` 用 `uint32_t _tree_size : 20` 等位域压缩，`COST_TIER_NORMAL=1` / `COST_TIER_EXPENSIVE=2` / `COST_TIER_MAX=255`；`Options` 含 `sort_by_cost` / `allow_force_strict` / `keep_order` / `preserve_children`，注释写「thread local Options are used during query planning」。`intermediate_blueprints.h`（233 行）中 `WeakAndBlueprint` 持 `_scores` / `_n` / `_weights` / `_stop_word_strategy` / `_matching_phase`，`RankBlueprint::isRank()` 返回 true。

**架构推论：** 把「计划」与「执行」分成两棵树，让代价决策发生在昂贵迭代器创建之前——**这是一条经典的数据库式规划边界**。

**架构推论：** 位域压缩元数据让每个节点很小，查询树可以有上千节点仍缓存友好——**规划数据结构本身也要省内存**。

**架构推论：** 代价沿孩子传播（`calculate_cost_tier` 取第一个孩子），意味着计划器知道「排序阶段会放大代价」——**代价模型是结构化的，不是单点打分**。

**架构推论：** `bind_opts` 用线程局部状态而非参数传递，说明**规划选项横切整棵树**，代价是代码可读性。

**而有一处主核明显更强：** 主核有 `EXPLAIN ANALYZE` 能把估计行数与实际行数逐节点对照，还能查 `pg_stat` 看缓存命中；Vespa 的 `HitEstimate` 只有规划期估计，**没有执行后回灌的实际命中统计可查询**。

对 agent 的启示有五条。其一，**复杂检索要先规划再执行**，别边解析边开游标。其二，**计划节点要携带代价与基数估计**，否则无法选 WeakAnd 还是 And。其三，**元数据要压缩**，计划树本身也会很大。其四，**规划选项横切时可用上下文对象**，但要隔离到线程局部。其五，**估计要能和执行后实测对照**，这是优化器进步的反馈回路。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `searchlib/src/vespa/searchlib/queryeval/blueprint.h` | `Blueprint` | 带元数据的迭代器工厂树（590 行） |
| `searchlib/src/vespa/searchlib/queryeval/blueprint.h` | `HitEstimate` / `State` | 命中估计与压缩元数据位域 |
| `searchlib/src/vespa/searchlib/queryeval/blueprint.h` | `OptimizePass` / `Options` / `bind_opts` | 优化轮次与线程局部规划选项 |
| `searchlib/src/vespa/searchlib/queryeval/blueprint.h` | `FieldSpecBaseList` / `GlobalFilterLimits` | 字段规格与过滤界限 |
| `searchlib/src/vespa/searchlib/queryeval/intermediate_blueprints.h` | `AndBlueprint` / `OrBlueprint` / `WeakAndBlueprint` | 布尔与弱与中间节点 |
| `searchlib/src/vespa/searchlib/queryeval/intermediate_blueprints.h` | `RankBlueprint` / `NearBlueprint` / `IntermediateBlueprint` | 排序、邻近与中间节点基类 |

## 参考

- [Vespa 源码仓库](https://github.com/vespa-engine/vespa)
- [Vespa 查询执行文档](https://docs.vespa.ai/en/query-execution.html)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

Blueprint 与主核的 planner 在「**逻辑关系树如何变成物理执行树**」这个问题上同构——前者是 `Blueprint → SearchIterator`，后者是 `Query → Plan → Executor`。

**命中估计 vs planner 行数估算：** `HitEstimate(estHits, empty)` 和 `pg_class.reltuples` / `pg_stats` 的估算同构——**都基于统计而非精确扫描**。

**代价等级 vs `EXPLAIN` 的 cost：** `State::cost_tier` 是粗粒度三档（normal/expensive/max），主核给出浮点 cost 与启动/总代价两列——**粒度不同，方向一致**。

**优化轮次 vs planner GUC：** `OptimizePass::FIRST/LAST` + 线程局部 `Options` 对应主核的 `enable_seqscan` 等 planner 开关——**规划策略可切换但要限制作用域**。

**WeakAnd 节点 vs 位图/.top-N 算子：** `WeakAndBlueprint` 用 `_n` / `_weights` 表达「按权重取 top-N 阈值」，与主核的 `BitmapAnd` / Top-N 排序节点同构——**召回阶段用近似、精排阶段用精确**。

**而有一处主核明显更强：** 主核 `EXPLAIN (ANALYZE, BUFFERS)` 会给出每节点实际行数、循环次数、命中/脏块数；Vespa 的估计**没有对应的执行后回灌视图**，优化只能靠离线压测。

对 agent 的启示有五条。其一，**规划与执行分层**是复杂检索系统的必备边界。其二，**基数估计要显式挂在节点上**。其三，**代价要沿树传播**而非局部计算。其四，**规划开关要线程隔离**。其五，**必须有估计 vs 实际的反馈回路**，否则优化器永远靠猜。
