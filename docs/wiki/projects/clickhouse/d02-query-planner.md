---
project: clickhouse
feature: query-planner
title: 从查询树到 QueryPlan 的规划
page_type: feature
schema_version: 1
refs:
  - path: src/Planner/Planner.h
    symbols: [Planner, buildQueryPlanIfNeeded, buildPlanForQueryNode, buildPlanForUnionNode, getQueryPlan]
  - path: src/Planner/Planner.cpp
    symbols: [buildQueryPlanIfNeeded, extendQueryContextAndStoragesLifetime, query_plan_build_depth]
  - path: src/Planner/PlannerSteps.h
    symbols: [addAggregationStep, addMergingAggregatedStep, addFilterStep]
---


## 一句话职责

把语义分析后的**查询树**翻译成一张「带步骤的 QueryPlan」——每一步都是 `IQueryPlanStep`，负责声明「我要接哪些列、产出哪些列」，以及执行期如何被降级成 processor。

## 机制是什么

ClickHouse 有两套规划器（历史上的 `InterpreterSelectQuery` 与新版 `Planner`），新版的分析式流水线是：**AST → QueryTree（语义分析后的树）→ QueryPlan（步骤图）→ processor 图（执行）**。

`Planner` 是第二跳的主人。它的输入是 `QueryTreeNodePtr query_tree`，输出是 `QueryPlan & getQueryPlan()`。它**不是一次性算完的**，而是懒计算：

```cpp
void buildQueryPlanIfNeeded();
```

第一次调用时若 `query_plan.isInitialized()` 为真就直接返回——**同一个 `Planner` 对象可以被多个消费者反复询问计划，只有第一问会真的构建**。这是必要的，因为计划可能被多次查询（例如「这个查询能不能用并行副本」的判断会先问一遍计划）。

**第一个核心概念是「步骤（step），不是函数。** 一个 `QueryPlan` 由若干 `IQueryPlanStep` 组成，每个步骤：

- 声明它的输入/输出头部（列名 + 类型）；
- 声明它的名字与描述（用于 `EXPLAIN`）；
- 提供「怎么降级成一个 processor」的方法（执行期才调用）。

这层抽象让 `EXPLAIN` 不需要跑查询就能打印出完整计划，也让「计划改写的优化」可以在不碰执行代码的情况下做。

**第二个核心概念是「按子句顺序落步骤」。** `PlannerSteps.h` 里每个 `addXxxStep` 自由函数对应一个 SQL 子句：`addFilterStep`（WHERE）、`addAggregationStep`（GROUP BY）、`addMergingAggregatedStep`（合并各线程的本地聚合结果）、`addDistinctStep`、`addSortingStep`（ORDER BY）、`addShuffleStep`（分发）。**规划器的工作就是按正确的顺序调用这些函数**——而顺序由 SQL 语义决定，不由实现决定。

**第三个核心概念是「计数器与生命周期要显式延长」。** `extendQueryContextAndStoragesLifetime` 这个函数名的意思是：**计划生成完之后，把计划里用到的 `Context` 与 `Storage` 对象的生命周期延长到计划的寿命**。它做的事包括 `query_plan.addInterpreterContext(...)`、`addDistributedPlanDecisionContext(...)`、`addStorageHolder(table_node->getStorage())`、`addTableLock(table_node->getStorageLock())`。

为什么必须这么做？因为计划是「延迟执行」的——生成计划时 `Context` 可能属于一个即将结束的请求，而计划里的步骤还持有指向它的指针。**这是 C++ 手动内存管理在「延迟执行」场景下必然要付的税**，代码把它集中在一个函数里，而不是散落在各处。

**第四个核心概念是「计划构建的耗时必须只计一次」。** 

```cpp
static thread_local size_t query_plan_build_depth = 0;
...
if (query_plan_build_depth == 0)
    plan_build_time_watch.emplace(ProfileEvents::QueryPlanBuildMicroseconds);
++query_plan_build_depth;
SCOPE_EXIT({ --query_plan_build_depth; });
```

注释说得很清楚：`buildQueryPlanIfNeeded` 会**在同一线程上通过嵌套 planner（union 分支、子查询、CTE）递归**，如果不加 guard，每个嵌套构建都会往同一个事件上加时间，并且重复计数子计划——最后这个 ProfileEvent 可能超过真实的建计划墙钟时间。**「用 thread_local 深度计数保证只计最外层」是观测正确性的常见陷阱**，这里把它写成了显式代码。

## 怎么实现的

**构造函数有三个重载，对应三种上下文来源。**

```cpp
Planner(const QueryTreeNodePtr & query_tree_, SelectQueryOptions & select_query_options_, const ActionsDAG * post_filter_ = nullptr);
Planner(const QueryTreeNodePtr & query_tree_, SelectQueryOptions & select_query_options_, GlobalPlannerContextPtr global_planner_context_);
Planner(const QueryTreeNodePtr & query_tree_, SelectQueryOptions & select_query_options_, PlannerContextPtr planner_context_);
```

第一版自建 context，第二版接收一个「全局 context」（跨多个子查询共享），第三版接收一个已存在的 per-query context。**这三种形态对应三个真实场景**：单查询、分布式查询（需要所有子计划共享一个全局上下文）、以及「我已经有一个 context，顺便规划一下」。

**建计划只有两个分支。**

```cpp
if (query_tree->getNodeType() == QueryTreeNodeType::UNION)
    buildPlanForUnionNode();
else
    buildPlanForQueryNode();
```

**UNION 之所以单独一条路径，是因为它的语义不是「一个查询」而是「多个查询的组合」**——每个分支要各自规划，再合并。注释里还提到 `UNION` 分支可以有自己的 `use_query_cache` 设置，因此「外层是否传播查询缓存」这个决定必须特别处理（`disableQueryCacheForSubqueriesPropagation()` 就是为此存在的）。**「集合运算的分支是它自己」**这句注释点出了规划器里一个很微妙的语义问题。

**规划与执行之间有严格的「可查询」约定。** `Planner.h` 暴露了 `getQueryNodeToPlanStepMapping()`：

```cpp
/// We support mapping QueryNode -> QueryPlanStep (the last step added to plan from this query)
/// It is useful for parallel replicas analysis.
using QueryNodeToPlanStepMapping = std::unordered_map<const QueryNode *, const QueryPlan::Node *>;
```

**「查询树节点 → 计划节点」的双向可查**，是「某个子树到底变成了哪些步骤」这个问题的答案。并行副本分析靠它判断「这个子树能不能放到远端」。

**`addAggregationStep` 与 `addMergingAggregatedStep` 是两个步骤。** 这是 b02 那个机制在计划层的投影：本地聚合（每线程一份哈希表）与跨线程合并是两件事，**因此必须是两个步骤**。规划器把它们按顺序加进计划；执行期前者降级成 `AggregatingTransform`，后者降级成 `MergingAggregatedTransform`。

**步骤函数是自由函数，不是成员。** `void addFilterStep(const PlannerContextPtr & planner_context, QueryPlan & query_plan, FilterAnalysisResult & filter_analysis_result, ...)` —— **规划逻辑被拆成「分析结果 → 步骤」的无状态函数**，`Planner` 自己只负责调用顺序与上下文持有。这让测试可以单独测每个 `addXxxStep`，不必构造完整 Planner。

## 关键取舍

**源码事实：** `src/Planner/Planner.h`（102 行）第 23 行 `class Planner`，第 56 行 `void buildQueryPlanIfNeeded();`，第 86 行 `void buildPlanForUnionNode();`、第 88 行 `void buildPlanForQueryNode();`，第 72–73 行 `using QueryNodeToPlanStepMapping = std::unordered_map<const QueryNode *, const QueryPlan::Node *>;`。`src/Planner/Planner.cpp`（1700 行）第 349 行 `void Planner::buildQueryPlanIfNeeded()`、第 351 行 `if (query_plan.isInitialized()) return;`、第 358 行 `static thread_local size_t query_plan_build_depth = 0;`、第 361 行 `ProfileEvents::QueryPlanBuildMicroseconds`、第 372–374 行 UNION 与普通查询两分支、第 376 行 `extendQueryContextAndStoragesLifetime(query_plan, planner_context);`、第 205 行该函数定义。`src/Planner/PlannerSteps.h`（160 行）第 28 行 `addFilterStep`、第 36 行 `addAggregationStep`、第 44 行 `addMergingAggregatedStep`、第 64 行 `addDistinctStep`、第 72 行 `addSortingStep`。

**架构推论：** **「步骤」比「函数调用」更适合表达查询计划。** 函数调用一旦写死就不可枚举、不可打印、不可部分改写；步骤对象可以被遍历、被插拔、被 `EXPLAIN`。代价是每个步骤要显式声明输入/输出 schema，因此「schema 推导」成了规划器的主要工作量。

**架构推论：** **懒计算让「一问计划」变成零成本。** 很多路径只是想知道「有没有计划」，不关心内容；`isInitialized()` 短路让这些路径不必付代价。

**架构推论：** **生命周期延长必须集中处理。** 在「计划持有指向上下文对象的裸指针」这个事实不变的前提下，把延长做成一个函数是唯一可控的做法——否则每条新步骤的构造函数都可能忘记。

**架构推论：** **观测的「只计最外层」是必须显式设计的。** 递归调用的耗时统计、缓存的命中统计，都会有「嵌套重复计数」问题；thread_local 深度是通用解。

**架构推论：** **`QueryNodeToPlanStepMapping` 是「规划的可解释性基础设施」。** 有了它，才能回答「这段 SQL 变成了哪些步骤」「这个步骤来自哪个子句」。

**而有一处主核明显更强：** ClickHouse 的规划器产出的是**可枚举、可打印、可逐步检查的 `QueryPlan`**，且每一步都带 `EXPLAIN` 用的名字与描述；主核 `engine/db/` 的 `query/exec_explain.c` 采用完全不同的策略——注释明确写「`plan_push()` 与执行是**同一个函数**」，理由是「否则 EXPLAIN 说自己用了索引、实际却全表扫，用户看不出来」。**主核用「同一段代码生成计划文本与执行」来保证一致性，ClickHouse 用「独立步骤对象 + `EXPLAIN` 专门遍历」来保证可枚举性。** 前者保证「说的和做的完全一样」，后者保证「能列出所有可选方案」。主核若要支持「多方案 + 代价比较」，就必须补出可枚举的计划对象。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/Planner/Planner.h` | `Planner` | 查询树 → QueryPlan 的规划器 |
| `src/Planner/Planner.h` | `buildQueryPlanIfNeeded` | 懒构建入口，已构建则短路 |
| `src/Planner/Planner.h` | `buildPlanForQueryNode` | 普通查询的建计划路径 |
| `src/Planner/Planner.h` | `buildPlanForUnionNode` | UNION / INTERSECT / EXCEPT 的分支式建计划 |
| `src/Planner/Planner.h` | `getQueryPlan` | 取出已构建的计划（供执行与 EXPLAIN） |
| `src/Planner/Planner.cpp` | `extendQueryContextAndStoragesLifetime` | 延长 Context / Storage / 表锁的生命周期到计划寿命 |
| `src/Planner/Planner.cpp` | `query_plan_build_depth` | thread_local 深度守卫，保证建计划耗时只计最外层 |
| `src/Planner/PlannerSteps.h` | `addFilterStep` | WHERE 子句落步骤 |
| `src/Planner/PlannerSteps.h` | `addAggregationStep` | GROUP BY 本地聚合步骤 |
| `src/Planner/PlannerSteps.h` | `addMergingAggregatedStep` | 跨线程合并聚合结果的独立步骤 |

## 参考

- [ClickHouse 源码仓库](https://github.com/ClickHouse/ClickHouse)
- [ClickHouse Analyzer 与查询规划文档](https://clickhouse.com/docs/guides/developer/understanding-query-execution-with-the-analyzer)
- [Volcano/Cascades 优化器框架（Graefe, 1995）](https://dl.acm.org/doi/10.1145/568271.223812)
- [EXPLAIN 输出格式文档](https://clickhouse.com/docs/sql-reference/statements/explain)

## 与主核 / AI 的关系

ClickHouse 的 `Planner` 与主核 `engine/db/` 的 `plan_push`，代表两种完全不同的「可解释性」策略。

**其一，计划对象 vs 计划文本。** ClickHouse 产出 `QueryPlan`——一张可枚举的步骤图，每一步有名字、描述、输入输出 schema，`EXPLAIN` 只是遍历它的一种消费者；主核 `query/exec_explain.c` 的做法是**「`plan_push()` 与执行是同一个函数」**，注释说「否则 EXPLAIN 说自己用了索引、实际却全表扫，用户看不出来」。主核输出的是**文本**：

```
Seq Scan on bench_t
  rows_est = 100000
  Index Cond: (val >= 900)  ← 有可用索引谓词时
  Cost: seq = 100000.00   idx = 40004.00   sel = 0.3333
  Decision: seq scan   (cost_idx >= cost_seq)
```

**这段输出里同时给出了「两个方案的代价」与「选了哪个、为什么」**——这恰好是 ClickHouse `EXPLAIN` 默认不直接给的东西（ClickHouse 给的是最终计划，要看候选方案需要 `EXPLAIN PLAN` 之类不同变体）。**主核在这点上确实更强：它把「被否决的方案」也报了。**

**其二，CBO 的有无。** 主核的 `exec_cost.c` / `exec_explain.c` 里已经有一个**极小的代价模型**（`cost_seq` vs `cost_idx` + `sel` 选择率），并且注释写「CBO 的最小内核，每次改动可解释」；ClickHouse 的规划器大量依赖启发式（`query_plan_max_limit_for_top_k_optimization`、`addMergingAggregatedStep` 的必要性判断），**代价模型存在但不作为计划的主要驱动**。两者都在「代价 vs 启发式」之间选了不同的重心。

**其三，懒计算。** ClickHouse 的 `buildQueryPlanIfNeeded` 用 `isInitialized()` 短路，允许「问而不建」；主核的 `plan_push` 是即时求值，没有缓存概念。**前者的模式适合「计划可能被多个消费者询问」，后者适合「一次规划一次执行」。**

**其四，生命周期。** ClickHouse 需要 `extendQueryContextAndStoragesLifetime`，因为计划是延迟执行的、持有裸指针；主核的计划文本是即时输出的字符串，**根本没有生命周期问题**——这是主核用「牺牲可枚举性」换来的简化。

**其五，集合运算的语义。** ClickHouse 为 `UNION` 单开一条 `buildPlanForUnionNode`，并特别处理「分支自己也有 `use_query_cache` 设置」这种嵌套语义；主核的 `Stmt` 结构里没有集合运算，所以这类问题在结构上不存在。

对 agent 工程有五条直接可用的启示。

**其一，「计划 = 可枚举的步骤对象」让观测、改写、解释三件事同时可行。** agent 的任务编排若只产出「一段代码」，就只能靠日志观察；若产出「步骤列表」，就能在每一步前后插观测、做重试、生成解释。

**其二，「懒计算 + 已构建短路」是查询式接口的标配。** agent 的「预估成本」「能不能做」这类询问，不应该强制触发真正的构建。

**其三，「生命周期延长集中一处」。** 只要存在「结构持有裸指针、延迟使用」的模式，就必须有一个地方统一延长，否则必然漏。

**其四，「把被否决的方案也报出来」。** 主核的 `Decision: seq scan (cost_idx >= cost_seq)` 比「最终用了 seq scan」信息量大得多。agent 的决策日志同理：报告「我考虑了 A/B/C，选了 B，因为 B 的代价更低」。

**其五，「深度守卫」用于嵌套计时。** 递归构建、递归调用链上的耗时统计，都需要「只计最外层」，否则观测数字本身会误导决策。
