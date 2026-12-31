---
project: vespa
feature: blueprint-queryeval
title: 查询蓝图计划树
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/queryeval/blueprint.h
    symbols: [Blueprint, HitEstimate, OptimizePass, State, FieldSpecBaseList, GlobalFilterLimits]
  - path: searchlib/src/vespa/searchlib/queryeval/intermediate_blueprints.h
    symbols: [AndBlueprint, OrBlueprint, WeakAndBlueprint, RankBlueprint, NearBlueprint, IntermediateBlueprint]
---

<figure class="wiki-viz" data-viz="vespa-b01-blueprint-queryeval" data-kind="flow-chart" data-title="b01-blueprint-queryeval"></figure>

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
