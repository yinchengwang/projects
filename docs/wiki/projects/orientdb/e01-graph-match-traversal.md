---
project: orientdb
feature: graph-match-traversal
title: 图模式匹配与广度优先遍历
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/com/orientechnologies/orient/core/sql/executor/MatchEdgeTraverser.java
    symbols: [MatchEdgeTraverser, EdgeTraversal, executeTraversal, getEndpointAlias, getStartingPointAlias, depth, path, matchPath, OMatchPathItem]
  - path: core/src/main/java/com/orientechnologies/orient/core/sql/executor/OMatchExecutionPlanner.java
    symbols: [OMatchExecutionPlanner, createExecutionPlan, splitDisjointPatterns, buildPatterns, addPrefetchSteps, PatternNode, PatternEdge, assignDefaultAliases]
  - path: core/src/main/java/com/orientechnologies/orient/core/sql/executor/BreadthFirstTraverseStep.java
    symbols: [BreadthFirstTraverseStep, fetchNextEntryPoints, fetchNextResults, addNextEntryPoints, tryAddEntryPoint, prettyPrint]
---
## 一句话职责

把 MATCH 图模式拆成逐边遍历并生成结果：`OMatchExecutionPlanner` 拆模式与别名，`MatchEdgeTraverser` 沿边推进并把 `$depth`/`$matchPath` 元数据写进结果，`BreadthFirstTraverseStep` 提供 BFS 遍历；不负责顶点持久化、索引构建与分布式提交。

## 机制是什么

OrientDB 既是文档库也是图库，图查询有两条路径：MATCH 模式匹配与 TRAVERSE 遍历。`OMatchExecutionPlanner.createExecutionPlan` 把 `OMatchStatement` 变成步骤链；它先 `splitDisjointPatterns` 把不连通的模式拆开，`buildPatterns` 把 PatternNode/PatternEdge 组织成可遍历结构，`assignDefaultAliases` 给未命名节点补别名，`addPrefetchSteps` 加预取步骤减少随机读。

`MatchEdgeTraverser` 是逐边推进的执行器。它持有 `sourceRecord`、`edge`（`EdgeTraversal`）、`item`（`OMatchPathItem`）与 `downstream`。构造时从 edge 或 item 取路径项；`init` 延迟执行 `executeTraversal`，从 `sourceRecord` 的 `getStartingPointAlias()` 属性取起点，深度从 0 开始。`next` 拿到下游结果后，用 `getEndpointAlias()` 检查该别名是否已有值，若不一致返回 null（模式约束失败），否则把端点写进结果并附带 `$depth`/`$matchPath` 元数据。

`BreadthFirstTraverseStep` 是 BFS 步骤：`fetchNextEntryPoints` 取下一层入口，`addNextEntryPoints`/`tryAddEntryPoint` 把新发现的点加入队列，`fetchNextResults` 产出结果，`prettyPrint` 用于计划展示。BFS 与 MATCH 的分工是：BFS 管「按层推进」，MATCH 管「按模式约束过滤与绑定别名」。

`EdgeTraversal` 对象保存方向（`out`）、PatternEdge、leftClass/leftCluster/leftRid/leftFilter，说明边遍历可以从类、集群、具体 RID 或过滤条件出发。

## 怎么实现的

`MatchEdgeTraverser.next` 的关键逻辑是「别名绑定一致性」：`Object prevValue = sourceRecord.getProperty(endPointAlias)`，若 `prevValue != null && !equals(prevValue, nextElement)` 就返回 null。这实现了 MATCH 中同一别名必须指向同一元素的约束。随后它把 sourceRecord 的所有属性复制到新的 `OResultInternal`，再写端点别名；若路径项的 filter 定义了 `depthAlias`/`pathAlias`，就从下游结果的 `$depth`/`$matchPath` 复制到结果属性。

`executeTraversal` 接收 startingPoint、depth、pathToHere，构造 `OResult` 起点并取 `OWhereClause filter`，再递归推进。`init` 的延迟初始化让遍历器在 `hasNext`/`next` 第一次调用时才真正执行，避免规划阶段做 IO。

`OMatchExecutionPlanner` 的 `splitDisjointPatterns` 处理模式图不连通的情况：先拆成独立子问题，各自建步骤再合并；这是 MATCH 优化的关键一步，否则笛卡尔积会爆炸。`addPrefetchSteps` 在读边前预取数据，降低图遍历常见的随机读成本。

`BreadthFirstTraverseStep` 的 `tryAddEntryPoint` 负责去重与层级控制，防止 BFS 在环图上无限扩张。

## 关键取舍

**源码事实：** `OMatchExecutionPlanner` 有 `createExecutionPlan`、`splitDisjointPatterns`、`buildPatterns`、`addPrefetchSteps`、`assignDefaultAliases`，操作 `PatternNode`/`PatternEdge`；`MatchEdgeTraverser` 持有 `EdgeTraversal`/`OMatchPathItem`，`init` 调用 `executeTraversal`（从 `getStartingPointAlias()` 取起点、depth 从 0 开始），`next` 用 `getEndpointAlias()` 做别名一致性检查并写 `$depth`/`$matchPath`；`BreadthFirstTraverseStep` 有 `fetchNextEntryPoints`/`addNextEntryPoints`/`fetchNextResults`。

**架构推论：** 别名绑定一致性检查让 MATCH 的图同构约束在遍历时即时生效，无需事后比对整条路径。

**架构推论：** 拆不连通模式把指数级组合拆成多个子问题，是图查询规划的核心优化。

**架构推论：** 延迟 `init` 让规划阶段不触发 IO，遍历成本只在真正消费结果时发生。

**而有一处主核明显更强：** 主核 `engine/db/` 的 graph modality 与其它模态共享事务与缓冲池，并有分层门禁约束；OrientDB 的 MATCH/BFS 执行器与 SQL 步骤框架紧耦合，图遍历的元数据（`depth`/`matchPath`）是字符串键约定而非结构化类型。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/main/java/com/orientechnologies/orient/core/sql/executor/MatchEdgeTraverser.java` | `MatchEdgeTraverser` | 逐边匹配执行器 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/executor/MatchEdgeTraverser.java` | `executeTraversal` / `init` | 延迟遍历与起点解析 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/executor/MatchEdgeTraverser.java` | `getEndpointAlias` / `getStartingPointAlias` | 别名一致性检查 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/executor/MatchEdgeTraverser.java` | `depth` / `matchPath` / `OMatchPathItem` | 路径元数据与路径项 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/executor/OMatchExecutionPlanner.java` | `OMatchExecutionPlanner` | MATCH 规划器 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/executor/OMatchExecutionPlanner.java` | `splitDisjointPatterns` / `addPrefetchSteps` | 子问题拆分与预取 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/executor/BreadthFirstTraverseStep.java` | `BreadthFirstTraverseStep` | BFS 遍历步骤 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/executor/BreadthFirstTraverseStep.java` | `fetchNextEntryPoints` / `tryAddEntryPoint` | 层级推进与去重 |

## 参考

- [OrientDB MATCH 语句文档](https://orientdb.com/docs/3.2/sql/MATCH)
- [OrientDB TRAVERSE 语句文档](https://orientdb.com/docs/3.2/sql/TRAVERSE)
- [openCypher 规范](https://opencypher.org/resources/)
- [PostgreSQL 递归查询文档](https://www.postgresql.org/docs/current/queries-with.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 graph modality 与 query 层，本机制给出五条 agent 工程启示。

**其一，约束要在推进时即时检查。** 别名一致性在 `next` 里就地判断；agent 的多跳推理也应边走边校验约束，而不是最后统一过滤。

**其二，拆不连通子问题。** `splitDisjointPatterns` 把组合爆炸拆开；agent 的复杂任务图同样应先做连通分量分解。

**其三，延迟执行避免规划期 IO。** `MatchEdgeTraverser.init` 在首次 next 才真正遍历；agent 的工具调用也应延迟到执行阶段。

**其四，BFS 去重防环。** `tryAddEntryPoint` 防止环图无限扩张；agent 的递归检索必须有访问集合与深度上限。

**其五，路径元数据要随结果输出。** `$depth`/`$matchPath` 让调用方解释结果；agent 的推理链也应携带可追溯的路径信息。

**而有一处主核明显更强：** 主核的 graph modality 与其它模态共享事务与缓冲池，模态间禁互相 include；OrientDB 的图执行器深嵌 SQL 步骤框架，agent 系统应让图遍历成为独立可替换模块。
