---
project: janusgraph
feature: gremlin-query-fold
title: Gremlin 步骤折叠与图中心查询执行
page_type: feature
schema_version: 1
refs:
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/tinkerpop/optimize/strategy/JanusGraphStepStrategy.java
    symbols: [JanusGraphStepStrategy, GraphStep, foldInIds, foldInHasContainer]
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/tinkerpop/optimize/step/JanusGraphStep.java
    symbols: [JanusGraphStep, buildGraphCentricQuery, executeGraphCentricQuery]
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/query/QueryProcessor.java
    symbols: [QueryProcessor, ResultMergeSortIterator, MAX_SORT_ITERATION]
---
## 一句话职责

把 TinkerPop 的 GraphStep/HasStep/order/limit 折叠成 JanusGraphStep，再编译成后端查询，并用归并叠放的多级迭代器把结果按序、限量返回。

## 机制是什么

Gremlin 遍历默认是「每步一个迭代器」的火山模型，`g.V().has('name','x').order().by('age').limit(10)` 会先扫全图再逐步过滤。JanusGraph 作为 Provider 用 `TraversalStrategy` 改写遍历：把能下推的步骤折进起点 GraphStep，变成一次索引查询。

`JanusGraphStepStrategy.apply()` 的流程很清晰：找到所有 `GraphStep`，若没有指定 id，就替换成 `JanusGraphStep`，然后依次 `HasStepFolder.foldInIds`（折入 hasId / has(T.id, within)）、`foldInHasContainer`（折入 has(key) / has(key,value)）、`foldInOrder`（折入 order().by(key)）、`foldInRange`（折入 limit / range）。注释特别说明：折入 id 之后要重新检查，若已有 id 就不再折入 order/range，让 TinkerPop 处理——**避免重复下推导致语义错乱**。`onGraphComputer(traversal)` 时直接返回——OLAP 遍历不折叠。

## 怎么实现的

**JanusGraphStep 把折叠的条件编译成查询。** 它实现 `HasStepFolder`、`Profiling`、`HasContainerHolder`，方法 `buildGraphCentricQuery` / `buildGlobalGraphCentricQuery` / `executeGraphCentricQuery` 把 `hasContainers` 交给 `GraphCentricQueryBuilder`。后者构造 `GraphCentricQuery`，持有 `condition`、`OrderList orders`、`JointIndexQuery indexQuery` 和 `resultType`，类注释说它「contains the condition, and only one sub-query JointIndexQuery」。

**QueryProcessor 是叠放的迭代器栈。** 类注释用了整段文字描述结构：`OuterIterator` 保证返回数量并实现 `remove()`；其下是「unfolded iterator」，把各子查询的 `getQuery(i)` 结果合并；若需要额外过滤就包 filter；若需要排序而子查询本身没排，就包 `PreSortingIterator`（注释说「much more expensive than exploiting existing sort orders」）；最后用 `ResultMergeSortIterator` 归并，且保留排序、去重。`MAX_SORT_ITERATION = 1000000` 是 `PreSortingIterator` 的兜底上限。

**排序感知是性能核心。** `getUnfoldedIterator()` 在查询有序且有新元素时，会算 `lastFirstOrderValueWithinLimit(sortedNew)`，再对每个已排序子查询调 `executor.withoutResultsAfter(query, backendQuery, lastValue)` 收窄后端查询。**「已经有序」的信息从后端一路传到归并器**，避免无谓的全量排序。

**多查询批处理是另一条优化线。** `JanusGraphMultiQueryStrategy` 把连续顶点的邻接读合并成 `MultiQueriableStep`，`MultiQueryPositions` 记录哪些位置可批量，配合 `VertexStepBatchFetcher` 等把多个顶点的属性/边一次性取回。

## 关键取舍

**源码事实：** `JanusGraphStepStrategy.apply()` 明确按 foldInIds → foldInHasContainer → foldInOrder → foldInRange 顺序，并在折入 id 后重新检查；`JanusGraphStep` 有 `buildGraphCentricQuery` / `executeGraphCentricQuery`；`GraphCentricQuery` 类注释说「only one sub-query JointIndexQuery」；`QueryProcessor` 注释描述 OuterIterator / unfolded / PreSortingIterator / ResultMergeSortIterator 栈，`MAX_SORT_ITERATION = 1000000`；`getUnfoldedIterator` 用 `withoutResultsAfter` 收窄已排序子查询。

**架构推论：** **优化策略是「改写遍历」而非「解释执行」**，保留了 TinkerPop 语义，同时让 Provider 下推条件。

**架构推论：** **排序信息比排序能力更值钱。** 能从后端拿到有序结果就绝不重排；`PreSortingIterator` 被注释标为昂贵。

**架构推论：** **多级迭代器栈是函数式组合的结果**，每一层只做一件事，代价是调试时栈很深。

**架构推论：** **「折入 id 后停止折入 order/range」说明优化器要防止过度下推**——不是越多越好。

**而有一处主核明显更强：** 主核 `query/exec_explain.c` 规定「`plan_push()` 与执行是同一个函数」，`EXPLAIN` 输出会打印被否决的候选与原因（如 `Decision: seq scan (cost_idx >= cost_seq)`）；JanusGraph 的 `QueryProfiler` 能观测实际执行，但**没有把「为什么没选某索引」作为一等输出**。主核的计划与执行同源保证「说的就是做的」，这是策略改写式优化器难做到的。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/tinkerpop/optimize/strategy/JanusGraphStepStrategy.java` | `JanusGraphStepStrategy` | Provider 优化策略：改写遍历 |
| 同上 | `GraphStep` / `foldInIds` / `foldInHasContainer` | 起点替换与条件下推 |
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/tinkerpop/optimize/step/JanusGraphStep.java` | `JanusGraphStep` | 承载折叠条件的自定义 Step |
| 同上 | `buildGraphCentricQuery` / `executeGraphCentricQuery` | 编译并执行后端查询 |
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/query/QueryProcessor.java` | `QueryProcessor` | 多级迭代器栈执行器 |
| 同上 | `ResultMergeSortIterator` / `MAX_SORT_ITERATION` | 归并去重与排序兜底 |

## 参考

- [JanusGraph Gremlin 查询文档](https://docs.janusgraph.org/basics/queries/)
- [TinkerPop TraversalStrategy 文档](https://tinkerpop.apache.org/docs/current/reference/#traversalstrategy)
- [JanusGraph 源码仓库](https://github.com/JanusGraph/janusgraph)

## 与主核 / AI 的关系

**其一，遍历改写 vs 编译期计划。** JanusGraph 用策略在运行时改写 Gremlin 遍历；主核的 `query/planner.c` 生成显式计划节点，`exec_explain.c` 与执行同源。

**其二，归并迭代器栈 vs 火山拉取。** `ResultMergeSortIterator` 逐层归并；主核用 1024 行批式列式拉取，减少调用次数。

**其三，排序信息传播 vs 显式排序节点。** JanusGraph 把 order 折进起点查询并保留 isOrdered 标记；主核由计划节点决定排序。

**其四，防过度下推 vs 成本选择。** 「折入 id 后停止折入 order/range」是一条保守规则；主核用成本模型挑选方案并打印否决原因。

对 agent 工程有五条启示：

**一，把可下推条件折叠到数据源**，避免全量拉取。

**二，保留「结果已有序」这类元信息**，能省掉昂贵的重排。

**三，优化器要有「停止条件」**，防止过度改写。

**四，迭代器分层让每步可测**，代价是栈深。

**五，把被否决的方案也记录下来**，才能让优化过程可解释。
