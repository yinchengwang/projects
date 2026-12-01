---
project: fastgpt
feature: dag-queue
title: 有环 DAG 队列与循环识别
page_type: feature
schema_version: 1
refs:
  - path: packages/service/core/workflow/dispatch/queue.ts
    symbols: [WorkflowQueue, buildEdgeIndex, checkNodeCanRun]
  - path: packages/service/core/workflow/utils/tarjan.ts
    symbols: [findSCCs, classifyEdgesByDFS, isNodeInCycle, getEdgeType]
---
## 一句话职责

用回调驱动的并发队列执行工作流节点，并用 Tarjan SCC 加 DFS 边分类识别循环，使有环 DAG 也能按分支正确调度。

## 机制是什么

FastGPT 的工作流允许「循环」节点——用户可以把节点连成环。传统拓扑排序无法处理有环图，所以 `WorkflowQueue` 没有用递归 DFS，而是按类注释里的方案：「采用回调的方式，避免深度递归」「使用 activeRunQueue 记录待运行检查的节点（可能可以运行），并控制并发数量」。每次加入新节点或节点运行结束都触发 `processActiveNode`；`checkNodeCanRun` 检查节点状态：未满足条件就跳出，满足条件就执行并把 target 节点加入队列，跳过时则传播 skip。

**识别循环是队列正确性的前提。** `buildNodeEdgeGroupsMap` 的注释给出三步：「1. 使用 DFS 边分类识别回边（循环边）；2. 使用 Tarjan SCC 判断节点是否在循环中；3. 根据节点是否在循环中决定是否按 branchHandle 分组」。为什么需要两套算法？因为回边要区分「真正的循环边」与「跨边/前向边」，而 SCC 回答「这个节点是否属于一个环」。两者互补：`isNodeInCycle` 用 `sccSizes.get(sccId) > 1` 判断，`getEdgeType` 从 DFS 边类型 Map 查询 `back`。

分组的意义在于「同一分支的节点按 branchHandle 分开计数」：非循环节点按分支来源分组，循环节点则不分组，避免回边把不同轮次的节点混进同一组，导致 `checkNodeCanRun` 误判节点满足运行条件。

## 怎么实现的

`WorkflowQueue` 构造时做三件预处理：把 `runtimeNodes` 转为 `runtimeNodesMap`（`Map<nodeId, node>`），调用 `buildEdgeIndex` 构建 `{ bySource, byTarget }` 双向边索引（一次性 O(m)），再调用 `buildNodeEdgeGroupsMap` 预构建分组 Map。边索引用 `filterWorkflowEdges` 先过滤无效边；分组 Map 的构建顺序是：先 `classifyEdgesByDFS(runtimeNodes, edgeIndex)` 得到 `edgeTypes: Map<edgeKey, EdgeType>`，再 `findSCCs` 得到 `nodeToSCC`/`sccSizes`，最后对每个 target 节点收集 `byTarget` 入边，按 `getEdgeType(edge, edgeTypes) === 'back'` 分成 `backEdges` 与 `nonBackEdges`。

`classifyEdgesByDFS` 用经典四色标记：`visited`、`inStack`、`discoveryTime`、`finishTime`。DFS 中目标未访问记为 `tree`，在 `inStack` 中记为 `back`（注释「回边（循环边）」），否则按发现时间判断 `forward`（祖先→后代）或 `cross`（跨子树）。边 key 用 `${source}-${target}-${sourceHandle || 'default'}`，因此同一对节点不同 handle 的边能区分。`findSCCs` 是标准 Tarjan：`discoveryTime`/`lowLink`/栈/`inStack`，当 `lowLink === discoveryTime` 弹栈形成一个 SCC，`sccSizes.set(sccId, sccNodes.length)`。

队列字段体现了并发控制纪律：`activeRunQueue: Set<string>` 是待检查节点，`skipNodeQueue: Map<string, { node, skippedNodeIdList }>` 管理跳过，`maxConcurrency = 10` 默认并发上限，`processingActive` 防重入，`closed` 标记收尾后封锁迟到副作用。`checkNodeCanRun` 内的 `pushStore` 是结果归集中心：`this.workflowRunTimes += runTimes`、`this.runtimeControl.maxRunTimes -= runTimes`（预算在这里扣），合并 `memoryContext`、累积 `customFeedbackList`、`toolRunResponse` 与 `chatAssistantResponse`。注释特别提到「用户可能在正文开始前停止工作流；reasoning-only 也要落历史」，所以即使没有 `assistantResponses` 只要有 `answerText`/`reasoningText` 也写入历史。

`isStopping()` 统一用 `isStopRequested({ stopSignal, checkIsStopping })`；队列同时保留 `leafStopGraceMs`（默认 `LEAF_STOP_GRACE_MS`）与 `raceWithLeafStopGrace`，处理叶子节点停止宽限。skip 传播由 `addSkipNode`/`processSkipNodes`/`nodeRunWithSkip` 完成；交互节点触发后「需要跳过所有 skip 节点，避免后续执行了 skipNode」。

## 关键取舍

**源码事实：** `packages/service/core/workflow/dispatch/queue.ts`（1716 行）`WorkflowQueue` 类注释列出「特点：1. 可以控制一个 team 下，并发 run 的节点数量。2. 每个节点，同时只会执行一个……3. 都会返回 resolve，不存在 reject 状态」，方案是「采用回调的方式，避免深度递归」。`buildNodeEdgeGroupsMap`（第 247 行）的注释三步骤明确「DFS 边分类识别回边」「Tarjan SCC 判断节点是否在循环中」「根据节点是否在循环中决定是否按 branchHandle 分组」。`checkNodeCanRun`（第 1330 行）的 `pushStore` 中 `this.runtimeControl.maxRunTimes -= runTimes`。`packages/service/core/workflow/utils/tarjan.ts`（176 行）`classifyEdgesByDFS` 把 `inStack` 命中标为 `'back'`，`isNodeInCycle` 用 `size > 1` 判定。

**架构推论：** 「回调队列替代递归」避免深链路爆栈，代价是控制流分散在多个私有方法中，阅读成本高。

**架构推论：** 「DFS 边分类 + SCC 双算法」比单一算法更稳健：回边识别保证边级语义，`sccSizes > 1` 保证节点级语义。

**架构推论：** 「预算在结果归集处扣减」保证只有真正执行完成的节点扣账，未运行/跳过的节点不计费。

**架构推论：** `closed` 标记与停止宽限期为异步副作用提供「迟到保护」，但只覆盖队列内部，不覆盖节点自己启动的游离 Promise。

而有一处主核明显更强：**环的检测与处理要能被解释和验证**。Tarjan 结果只存在于运行期内存，`getDebugResponse` 只输出 skipNodeQueue 与节点响应；PG 的 `CYCLE` 子句能声明式检测递归 CTE 的环，`pg_locks` 能显示死锁等待图，`EXPLAIN ANALYZE` 能给出实际执行行数。**「图结构异常要可诊断」是主核更强的方面。**

对 agent 工程最直接的价值有五条。其一，**「回调队列替代递归」**：复杂 agent 编排用事件循环而非深层 await 链。其二，**「循环识别要双算法互补」**：边级与节点级语义分开判断。其三，**「预算在执行完成处扣减」**：避免为未运行步骤计费。其四，**「迟到副作用闸门」**：收尾后阻断孤儿输出。其五，**「停止宽限期」**：给正在进行的叶子工具调用一个优雅退场窗口。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `packages/service/core/workflow/dispatch/queue.ts` | `WorkflowQueue` | 回调驱动的并发调度队列（1716 行） |
| `packages/service/core/workflow/dispatch/queue.ts` | `buildEdgeIndex` | 构建 bySource/byTarget 双向边索引 |
| `packages/service/core/workflow/dispatch/queue.ts` | `checkNodeCanRun` | 判断可运行性并归集结果、扣减预算 |
| `packages/service/core/workflow/utils/tarjan.ts` | `findSCCs` | Tarjan 强连通分量 |
| `packages/service/core/workflow/utils/tarjan.ts` | `classifyEdgesByDFS` | DFS 边分类（tree/back/forward/cross） |
| `packages/service/core/workflow/utils/tarjan.ts` | `isNodeInCycle` | 判断节点是否在环中 |
| `packages/service/core/workflow/utils/tarjan.ts` | `getEdgeType` | 查询单条边类型 |

## 参考

- [FastGPT 工作流队列源码](https://github.com/labring/FastGPT/blob/main/packages/service/core/workflow/dispatch/queue.ts)
- [Tarjan 强连通分量算法](https://en.wikipedia.org/wiki/Tarjan%27s_strongly_connected_components_algorithm)
- [深度优先搜索边分类](https://en.wikipedia.org/wiki/Depth-first_search)
- [PostgreSQL 递归 CTE 的 CYCLE 子句](https://www.postgresql.org/docs/current/queries-with.html)

## 与主核 / AI 的关系

FastGPT 的有环 DAG 调度与主核（多模态数据库内核）在「**如何在有环依赖中保持正确性和性能**」这个问题上同构——PG 的死锁检测与执行计划就是答案。

**「tarjan SCC 识别环」在主核里有精确对应：PG 的死锁检测。** PG 的 `pg_locks` 与等待图用类似的有向环检测判断死锁；FastGPT 用 `sccSizes > 1` 判断节点是否在循环中——**两者都在问「这张依赖图有没有不可拓扑排序的部分」**。

**「DFS 边分类」在主核里有对应：执行计划的 `EXPLAIN ANALYZE`。** `back` 边对应计划里的循环节点（Nested Loop），`cross` 边对应并行的独立子树；PG 把执行结构暴露给使用者，FastGPT 只把边类型留在运行期内存。

**「回调队列避免深度递归」在主核里有对应：PG 的并行执行。** 并行 Hash Join 由后台 worker 协作而非单一递归调用栈；FastGPT 用 `activeRunQueue` + `maxConcurrency` 实现类似的有界并发。

**「预算在 pushStore 扣减」在主核里有对应：PG 的 `statement_timeout` 与成本估算。** 两者都把「资源额度」与「实际完成的工作」绑定。

**「跳过传播」在主核里有对照：PG 的 `EXPLAIN` 中过滤条件提前剪枝。** 不满足条件的分支不执行其下游，等价于 skipNode 传播。

而有一处成熟度差距值得警惕：**PG 能把等待图与执行路径暴露为系统视图（`pg_locks`、`pg_stat_activity`、`EXPLAIN ANALYZE`），FastGPT 的环检测与边分类结果只存在于方法局部变量中**。**「图算法的结果要可观测」是 agent 编排系统值得补的一课。**

对 agent 工程最直接的价值有五条。其一，**「回调队列替代递归」**：复杂编排用有界队列。其二，**「双算法互补识别环」**：边级回边 + 节点级 SCC。其三，**「预算在完成处扣减」**：避免为空转计费。其四，**「迟到副作用闸门」**：`closed` 标记阻断孤儿事件。其五，**「停止宽限期」**：给叶子工具调用优雅退场窗口。
