---
project: arangodb
feature: aql-execution-pipeline
title: AQL 执行引擎与拉式块流水线
page_type: feature
schema_version: 1
refs:
  - path: arangod/Aql/ExecutionEngine.cpp
    symbols: [ExecutionEngine, instantiateFromPlan, createBlocks]
  - path: arangod/Aql/ExecutionBlockImpl.h
    symbols: [ExecutionBlockImpl]
  - path: arangod/Aql/AqlItemBlock.cpp
    symbols: [AqlItemBlock]
---
## 一句话职责

把优化后的执行计划树实例化为执行块树，用拉式（pull）`AqlCallStack` 协议逐块产生 `AqlItemBlock`，在单服务器与集群片段上以统一方式驱动查询执行。

## 机制是什么

**执行引擎是「计划树到运行时块树」的编译器。** `ExecutionEngine::instantiateFromPlan`（`arangod/Aql/ExecutionEngine.cpp`）先 `plan.findVarUsage()`，`planRegisters()`、`findCollectionAccessVariables()`，再按服务器角色分两条路：coordinator 用 `DistributedQueryInstanciator` 把计划切成 snippets，DBserver/单机用 `SingleServerQueryInstanciator` 构造本地 `ExecutionEngine`。两条路最终都调用 `setupEngineRoot(*root)`。**「同一计划、两种实例化」是 AQL 分布式执行的核心抽象**。

**运行时的基本单位是 `ExecutionBlockImpl<Executor>`。** `arangod/Aql/ExecutionBlockImpl.h` 把执行器模板化：每个执行节点（`ExecutionNode` 子类）的 `makeExecutionBlock()` 返回一个 `ExecutionBlockImpl<XxxExecutor>`。例如 `FilterNode` 返回 `ExecutionBlockImpl<FilterExecutor>`，`CollectNode` 根据收集方式返回 `HashedCollectExecutor`/`SortedCollectExecutor`/`CountCollectExecutor`/`DistinctCollectExecutor` 之一，`GatherNode` 返回 `SortingGatherExecutor` 或 `UnsortedGatherExecutor`。**「节点决定执行器类型，块统一承载状态机」让执行器实现与节点语义解耦**。

**拉式协议用 `AqlCallStack` 表达「上层要多少」。** `ExecutionEngine::execute(AqlCallStack const& stack)` 与 `executeForClient` 是执行入口；`AqlCallStack` 携带多层调用参数（如 LIMIT、跳过量、子查询边界），每层执行块消费自己那层、把剩余参数下传。`ExecutionState` 状态机有 `HAS_MORE`、`DONE`、`WAITING`（异步预取时用）等状态。**「需求向下传、数据向上返」让 LIMIT 能自然下推到索引扫描层，而不是在顶层做无用过滤**。

**`AqlItemBlock` 是列式寄存器块。** `arangod/Aql/AqlItemBlock.cpp` 定义的块按 `RegisterId` 组织 `AqlValue`，一行由多个寄存器值组成；`AqlItemBlockManager` 用内存资源监控池化分配与回收。执行器从输入范围（`AqlItemBlockInputRange`）取块，在输出行（`OutputAqlItemRow`）写入结果寄存器。**「块 + 寄存器」让表达式求值与数据搬运分离**：`CalculationExecutor` 只计算表达式，`ReturnExecutor` 只投影输出寄存器。

**异步预取是拉式协议的重要扩展。** `AsyncExecutor` 用 `ExecutionBlockImpl<AsyncExecutor>` 的特化，把下游调用变成可挂起任务；`ExecutionEngine` 通过 `leaseAsyncPrefetchSlots(plan.asyncPrefetchNodes())` 预定预取槽位，避免大查询无限排队。**「预取额度是可计量的资源」让异步不变成无界并发**。

**集群执行靠 Scatter/Gather/Remote 节点拼接。** `DistributedQueryInstanciator` 在 coordinator 上生成多个 snippet：coordinator 片段含 `ScatterNode`/`GatherNode`/`RemoteNode`，DBserver 片段含 `DistributeNode` 与本地扫描。`ExecutionEngine::createBlocks` 按节点列表构造块，`addBlock` 连接父子关系，`setupEngineRoot` 对 RETURN 节点做「直接返回继承结果」优化以避免复制。**「网络边界也是执行节点」让分布式与本地共用一套拉式协议**。

## 怎么实现的

**`instantiateFromPlan` 的角色分派。** coordinator 分支走 `DistributedQueryInstanciator` 的 `flatWalk(inst, true)` 与 `co_await inst.buildEngines()`；本地分支构造 `ExecutionEngine(eId, query, mgr, sharedState)`，用 `SingleServerQueryInstanciator` 的 `walk(inst)` 建块。注释明确：每个 engine 必须拥有自己的 `SharedQueryState`，因为不同 snippet 可并发运行、各自需要唤醒回调。**共享状态按 engine 隔离，而不是按查询全局共享**。

**寄存器规划先行。** `plan.planRegisters()` 给节点分配寄存器，`initializeConstValueBlock(plan, query.bindParameters(), mgr)` 把绑定参数与常量预置进常量块。这样执行期表达式只按 `RegisterId` 取值，不再查 AST。**「编译期绑定参数、运行期只读寄存器」减少每行上的名字查找**。

**执行块的状态机由模板统一。** `ExecutionBlockImpl` 里 `execute(stack)` 调用执行器的 `execute` 特化；执行器通过 `Fetcher`（如 `ConstFetcher`、`CursorFetcher`）从上游拉数据，`fetchAll`/`fetchSome` 对应 `AqlCall` 的 `fullCount`/`softLimit` 语义。`AqlItemBlockInputRange` 把多块输入拼成连续范围，`skipSome` 支持跳过而不断开数据。**「取数器 + 调用栈」让 LIMIT/OFFSET 不必在每个执行器里重写**。

**收集算子的多实现选择。** `CollectNode::makeExecutionBlock()` 按 `CollectOptions` 与排序状态选择 `HashedCollectExecutor`（哈希聚合）、`SortedCollectExecutor`（排序后流式聚合）、`CountCollectExecutor`（只计数）、`DistinctCollectExecutor`（去重）。**「同一语义、多种物理实现」由优化器决定，执行层只负责实现**。

**`AqlItemBlockManager` 的池化管理。** 块从管理器借出、用完后归还；`AqlItemBlock` 内部 `AqlValue` 的析构要归还其持有的 VelocyPack buffer 或字符串。注释与调试模式还追踪块数量，避免泄漏。**「块复用」是高吞吐的关键，也要求 `AqlValue` 的所有权语义严格**。

**故障注入点。** `ExecutionEngine::execute` 里有 `TRI_IF_FAILURE("ExecutionEngine::directKillBeforeAQLQueryExecute")` 与 `AfterAQLQueryExecute`，`initializeCursor` 也有对应注入点。**测试用故障注入点显式编码在热路径里，而不是靠外部 mock**。

## 关键取舍

**源码事实：** `ExecutionEngine::instantiateFromPlan` 在 `arangod/Aql/ExecutionEngine.cpp` 中按角色走 `DistributedQueryInstanciator` 或 `SingleServerQueryInstanciator`，调用 `planRegisters()`、`findCollectionAccessVariables()`、`initializeConstValueBlock()`、`leaseAsyncPrefetchSlots()`，最后 `setupEngineRoot(*root)`；`execute(AqlCallStack const&)` 是执行入口。`ExecutionBlockImpl` 在 `arangod/Aql/ExecutionBlockImpl.h` 中是模板类，`ExecutionNode` 子类的 `makeExecutionBlock()` 选择具体执行器；`AqlItemBlock` 在 `arangod/Aql/AqlItemBlock.cpp` 中实现寄存器块。

**架构推论：** 「拉式调用栈」让 LIMIT 与子查询边界成为一等参数，避免顶层过滤造成的无效计算。

**架构推论：** 「节点决定执行器」让物理实现可替换（哈希/排序收集），优化器与执行器职责清晰。

**架构推论：** 「网络边界即执行节点」让 coordinator/DBserver 复用同一套块协议，代价是 Scatter/Gather 节点本身要处理序列化与背压。

**架构推论：** 「预取槽位计量」把异步并发变成可审计资源，避免无界任务排队。

**而有一处主核明显更强：「执行路径的可解释与批处理双路径」。** 主核 `engine/db/` 的 `query/exec_batch.c` 同时提供 `fill_batch_via_am` 与 `fill_batch_rowwise` 两条路径，`exec_explain.c` 把计划决策打印成可读文本，`exec_internal.h` 明确「EXPLAIN 与真正执行共用同一份 plan_push」。ArangoDB 的执行器模板体系更庞大、更可扩展，但单条查询的执行轨迹需要靠 `ExecutionStats` 与日志拼装；主核的「同一决策既执行又解释」对 agent 的调试与成本归因更直接。**agent 的每一步执行都应同时产出结果和「为什么这样执行」的证据**。

对 agent 工程的直接价值有五条：**其一，「需求向下传」**——工具调用的限制（条数、超时）应作为参数逐层传递，而不是在顶层丢弃多余结果；**其二，「节点决定执行器」**——规划与执行分离，便于替换策略；**其三，「块复用与池化」**——高吞吐 agent 的中间结果应池化而非逐条分配；**其四，「异步额度可计量」**——并发任务要有配额与背压；**其五，「故障注入点内置」**——在关键路径预留可控失败点，便于验证重试与恢复。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `arangod/Aql/ExecutionEngine.cpp` | `ExecutionEngine / instantiateFromPlan / execute` | 实例化、执行入口与角色分派 |
| `arangod/Aql/ExecutionBlockImpl.h` | `ExecutionBlockImpl` | 模板化执行块状态机 |
| `arangod/Aql/AqlItemBlock.cpp` | `AqlItemBlock` | 寄存器块与内存池 |
| `arangod/Aql/Executor/FilterExecutor.cpp` | `FilterExecutor` | 拉式过滤执行器 |
| `arangod/Aql/ExecutionNode/CollectNode.cpp` | `HashedCollectExecutor 等` | 多种收集物理实现 |

## 参考

- [ArangoDB 源码仓库](https://github.com/arangodb/arangodb)
- [ArangoDB 官方文档](https://docs.arangodb.com)
- [AQL 执行与优化](https://docs.arangodb.com/stable/aql/execution-and-performance/)
- [ExecutionEngine 源码](https://github.com/arangodb/arangodb/blob/devel/arangod/Aql/ExecutionEngine.cpp)

## 与主核 / AI 的关系

拉式块流水线与主核 `engine/db/` 的火山式执行器对照鲜明。

**其一，拉式协议与主核 scan 接口。** 主核 `query/exec_batch.c` 用 `scan_begin`/`scan_next`/`scan_end` 拉取行，`AqlCallStack` 把需求参数逐层下传；两者都是「需求向下、数据向上」。

**其二，节点决定执行器与主核 AM 抽象。** `spi/registry.c` 的 `scan_begin` 等回调让同一 query 走不同存储，`ExecutionNode::makeExecutionBlock` 让同一节点走不同执行器。

**其三，批处理双路径。** 主核有 `fill_batch_via_am`/`fill_batch_rowwise`，ArangoDB 用 `AsyncExecutor` 与预取槽位；都是「快路径 + 保底路径」的取舍。

**其四，分布式节点。** Scatter/Gather/Remote 对应主核没有的集群层，代价是背压与序列化复杂度。

**其五，可解释性。** 主核 `EXPLAIN` 与执行共用 plan_push，ArangoDB 的执行统计需要额外拼装。

**对 agent 的启示：** agent 的流式执行应把限制参数逐层传递，并把并发额度做成可计量的槽位；每一步执行都要能同时产出结果与执行证据。
