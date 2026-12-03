---
project: arangodb
feature: graph-traversal
title: 图遍历双向枚举器与路径校验
page_type: feature
schema_version: 1
refs:
  - path: arangod/Graph/Enumerators/TwoSidedEnumerator.cpp
    symbols: [TwoSidedEnumerator]
  - path: arangod/Graph/PathManagement/PathValidator.cpp
    symbols: [PathValidator]
  - path: arangod/Graph/TraverserOptions.cpp
    symbols: [TraverserOptions]
---
## 一句话职责

用左右两只「球」（Ball）从起点和终点双向扩展路径，配合 PathValidator 的唯一性/条件过滤与队列状态机，在单机或集群上完成最短路径、k 短路径与全部路径遍历。

## 机制是什么

**图遍历的核心是「双向扩展 + 中途会合」。** `TwoSidedEnumerator<ProviderType, PathValidator>`（`arangod/Graph/Enumerators/TwoSidedEnumerator.cpp`）内嵌 `Ball` 类，每只球持有自己的 `Provider`（数据访问）、`Queue`（待扩展步）、`PathStore`（路径状态）、`PathValidator`（校验器）与 `shell`（当前深度的结果边界）。`Ball` 构造时接收方向 `Direction::FORWARD` 或 `BACKWARD`，`_minDepth` 来自 `GraphOptions`。**「两只球各自扩展、在 shell 中会合」让最短路径不必展开整张图**。

**每一步扩展分五小步。** `computeNeighbourhoodOfNextVertex(Ball& other, ResultList& results)` 先检查 `isKilled()`；若队列没有可处理元素就 `getLooseEnds()` 并调 `_provider.fetch(looseEnds).waitAndGet()` 预取缺失顶点；然后 `_queue.pop()` 取出一步，`_interior.append(step)` 加入内部路径存储；接着 `_provider.expand(step, previous, lambda)` 展开邻居；每个邻居若不可处理就同步 fetch，然后 `_validator.validatePath(n)`；若深度和达到 `_minDepth` 且未被过滤，就调用 `other.matchResultsInShell(n, results, _validator)` 尝试与另一只球会合；未被 prune 的邻居放进 `_shell`。**「展开 → 校验 → 会合 → 入壳」是每一步的固定流水线**。

**`PathValidator` 用模板参数编码唯一性策略。** `arangod/Graph/PathManagement/PathValidator.cpp` 的类模板带 `vertexUniqueness`、`edgeUniqueness` 两个编译期枚举；`checkPathUniqueness` 按 `Path`/`Global`/`None` 走不同分支，`visitReversePath` 沿路径反查重复顶点，`_uniqueVertices.emplace(step.getVertex())` 的布尔结果决定是否排除路径。还有 `evaluateVertexCondition`、`evaluateVertexRestriction` 与 `createPruneEvaluator` 产生的剪枝表达式。**「唯一性策略编译进类型」避免运行期分支，且不同策略的实例互不干扰**。

**`TraverserOptions` 是遍历语义的集中配置。** `arangod/Graph/TraverserOptions.cpp` 的构造函数从 VelocyPack 读取 `minDepth`/`maxDepth`、`order`（DFS/BFS/WEIGHTED）、`uniqueVertices`、`uniqueEdges`、`weightAttribute`、`defaultWeight`，并对非法组合抛错：`uniqueVertices=global` 只允许 BFS 或 WEIGHTED（`TRI_ERROR_BAD_PARAMETER`），`uniqueEdges=global` 一律禁止，`negative default weight` 抛 `TRI_ERROR_GRAPH_NEGATIVE_EDGE_WEIGHT`。**「语义约束在选项解析期就拒绝」让遍历器内部只面对合法组合**。

**Provider 抽象屏蔽单机/集群差异。** `Providers/SingleServerProvider.cpp` 与 `ClusterProvider.cpp` 实现同一接口：`fetch(looseEnds)` 预取顶点文档，`expand(step, previous, callback)` 展开邻居。集群版把预取变成网络 batch 请求，单机版直接读本地文档。`Steps/SingleServerProviderStep.h` 与 `ClusterProviderStep.h` 分别定义步类型，`PathValidator` 用 `if constexpr (std::is_same_v<ClusterProviderStep, Step>)` 处理差异。**「同一算法、不同 Provider」让图遍历在两种部署形态下复用**。

## 怎么实现的

**Queue 与 shell 的交替。** `Ball::startNextDepth()` 断言 `_queue.isEmpty()`，把 `_shell` 中的步逐个 `_queue.append()`，清空 shell 并 `_depth++`。`doneWithDepth()` 检查深度是否结束，`noPathLeft()` 检查队列与 shell 是否都空。**「queue 是当前层、shell 是下一层」的双缓冲让 BFS 的层边界显式化**。

**会合逻辑。** `matchResultsInShell(step, results, validator)` 在另一只球的 shell 中找匹配顶点；对 GLOBAL 唯一性，第一次匹配就加入结果并清空两侧（源码注释明确「This will give the shortest path」）。`buildPath()` 从两只球的内部路径拼出完整路径。`testDepthZero()` 处理起终点相同的深度 0 情况。**「按唯一性策略决定会合后是否继续」让 shortest/k-shortest/all 三种语义共用一套会合代码**。

**预取是显式同步点。** `fetchResults` 与 `computeNeighbourhoodOfNextVertex` 都在 `looseEnds` 上 `waitAndGet()`；注释坦承这是 blocking 的，并留下 TODO 讨论「batch limit」与「prefetching of paths」。**「先正确性、后批量优化」在这一段源码里非常直白**。

**`TraverserOptions::buildEngineInfo` / `toVelocyPackIndexes`** 把遍历选项与所需索引信息下发给 DBserver；`getEdgeExpression`/`evaluateEdgeExpression` 处理边条件，`initializeIndexConditions`/`calculateIndexExpressions` 让边索引查询尽可能走索引。集群遍历的 shard 映射由 `setCollectionToShard` 注入。**「选项可序列化」是集群遍历下发的前提**。

**服务端游标。** `arangod/Graph/Cursors/DBServerIndexCursor.cpp` 提供基于边索引的增量游标，`ServerSideCursor` 相关文件（Graph/Cursors 目录）支持批量拉取。AQL 的 `EnumeratePathsNode` 根据 `TraverserOptions` 选择 `KPathEnumerator`、`AllShortestPathsEnumerator`、`YenEnumeratorWithProvider` 或 `KShortestPathsEnumerator`。**「遍历算法是模板实例，由选项在节点构造时选定」是 AQL 与图模块的连接点**。

## 关键取舍

**源码事实：** `TwoSidedEnumerator.cpp` 中 `Ball::startNextDepth` 把 shell 倒入 queue 并 `_depth++`；`computeNeighbourhoodOfNextVertex` 依次做 `fetch(looseEnds).waitAndGet()`、`_queue.pop()`、`_interior.append`、`_provider.expand(...)`、`_validator.validatePath(n)`、`other.matchResultsInShell(...)`；`PathValidator.cpp` 用编译期 `vertexUniqueness`/`edgeUniqueness` 分支；`TraverserOptions.cpp` 拒绝 `uniqueEdges=global` 与负权，限制 `uniqueVertices=global` 为 BFS/WEIGHTED。

**架构推论：** 「双向扩展」把搜索空间从指数级压到两侧深度之积，是图查询可实用的关键。

**架构推论：** 「唯一性策略编译进类型」让热路径无虚调用，但组合数量随策略增长。

**架构推论：** 「Provider 抽象」让同一算法跨单机/集群复用，代价是 fetch 必须显式同步。

**架构推论：** 「选项解析期拒绝非法组合」把错误挡在执行之前，避免运行时才发现语义不确定。

**而有一处主核明显更强：「显式 xid 的图事务与可回放遍历」。** 主核 `engine/db/` 的 `db_graph.c` 里 `db_graph_add_edge` 调用 `graph_add_edge(g, 0, src, dst, ...)`，xid 显式传递；`modalities/graph/graph_walk.c` 与 `storage/gstore_cursor.c` 把遍历游标与事务可见性绑定，WAL 中 `wal_append_xid` 记录图操作。`graph_add_edge` 内部检查端点存在，失败时由事务回滚。**ArangoDB 的 Provider::fetch 虽然绑定事务，但 xid 藏在 `transaction::Methods` 里；主核「xid 必须显式传参」的纪律让日志、恢复、跨进程分析都能直接看到事务边界**——这是 agent 长链路图推理最需要的可观测性。

对 agent 工程的直接价值有五条：**其一，「双向搜索」**——agent 的目标推理可从目标反向扩展，与正向事实会合；**其二，「唯一性策略显式配置」**——路径去重规则要在查询入口就定义清楚，而不是靠事后过滤；**其三，「非法组合早拒绝」**——参数校验放在选项解析期；**其四，「Provider 抽象」**——同一推理算法可在本地与远程执行；**其五，「会合即终止」**——对 shortest 语义，首次会合就是答案，不要继续扩展。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `arangod/Graph/Enumerators/TwoSidedEnumerator.cpp` | `TwoSidedEnumerator / Ball` | 双向扩展与会合 |
| `arangod/Graph/PathManagement/PathValidator.cpp` | `PathValidator / validatePath` | 唯一性与条件校验 |
| `arangod/Graph/TraverserOptions.cpp` | `TraverserOptions` | 遍历参数解析与约束 |
| `arangod/Graph/Providers/SingleServerProvider.cpp` | `SingleServerProvider` | 单机邻接口 |
| `arangod/Graph/Providers/ClusterProvider.cpp` | `ClusterProvider` | 集群邻接接口 |

## 参考

- [ArangoDB 源码仓库](https://github.com/arangodb/arangodb)
- [ArangoDB 官方文档](https://docs.arangodb.com)
- [ArangoDB 图遍历文档](https://docs.arangodb.com/stable/aql/graphs/)
- [TwoSidedEnumerator 源码](https://github.com/arangodb/arangodb/blob/devel/arangod/Graph/Enumerators/TwoSidedEnumerator.cpp)

## 与主核 / AI 的关系

图遍历算法与主核 `engine/db/` 的 graph modality 对照。

**其一，显式 xid。** 主核 `db_graph.c` 的 `db_graph_add_edge` 与 `graph_add_edge` 显式传 xid；ArangoDB 的 xid 藏在 `transaction::Methods` 中。

**其二，算法与属性分离。** 主核 `graph_walk.c`/`graph_prop.c` 分开，ArangoDB 的 Provider 统一 fetch/expand。

**其三，唯一性策略。** ArangoDB 用编译期枚举，主核在 `graph_am.c` 用运行时参数；前者更快，后者更灵活。

**其四，集群 Provider。** 主核没有对应层，ArangoDB 用同一算法跨单机/集群复用。

**其五，可观测性。** 主核图操作进 WAL 且可 EXPLAIN，ArangoDB 遍历路径靠 ExecutionStats 观测。

**对 agent 的启示：** 目标推理可双向搜索，去重规则在入口定义，非法参数早拒绝，首次会合即可终止 shortest 查询。
