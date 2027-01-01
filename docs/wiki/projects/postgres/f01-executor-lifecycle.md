---
project: postgres
feature: executor-lifecycle
page_type: feature
schema_version: 2
refs:
  - path: src/backend/executor/execMain.c
    symbols: [ExecutorStart, ExecutorRun, ExecutorFinish, ExecutorEnd]
---

# 执行器生命周期

<figure class="wiki-viz" data-viz="postgres-f01-executor-lifecycle" data-kind="flow-chart" data-title="执行器生命周期：Start、Run、Finish 与 End"></figure>

## 一句话职责


执行器生命周期把已规划语句包装为可初始化、分批拉取结果、完成语句级副作用并最终释放的 `QueryDesc` 执行过程。

执行器对外是四个按协议调用的动作：`ExecutorStart` 校验快照/只读并建 `EState`、经 `InitPlan` 做权限检查与 range table/行标记初始化并用 `ExecInitNode` 建 `PlanState` 树；`ExecutorRun` 经 `ExecutePlan` 按方向与 count 循环调用根 `ExecProcNode` 把元组交给 `DestReceiver`（可多次调用、完整请求才可进入并行模式）；`ExecutorFinish` 使修改节点完成并触发 AFTER 触发器；`ExecutorEnd` 递归 `ExecEndNode`、关关系、注销快照、删查询上下文并清空 `QueryDesc` 的运行期指针。

## 先讲个场景


一条查询被解析、分析、优化之后，得到一棵 `PlannedStmt`（里面有执行的计划树）。接下来，执行器（executor）接手：它要把这棵树「跑起来」，把结果元组交出去，并完成所有该做的修改与副作用。
执行器对外的接口非常短，就是**四个动作**，按顺序调用：
1. `ExecutorStart(queryDesc, eflags)`：准备执行。校验（快照、只读约束等）、建立执行状态 `EState`、检查权限、打开计划里用到的关系、把 `Plan` 树变成与之一一对应的 `PlanState`（带运行状态的节点）树。
2. `ExecutorRun(queryDesc, direction, count, execute_once)`：取数据。按方向和条数从根节点拉元组，交给结果接收器（`DestReceiver`）。它可以被调用多次：游标每次取一小批、或者一次取完，都是这同一个动作。
3. `ExecutorFinish(queryDesc)`：收尾。把还没完成的修改做掉，触发排队的 AFTER 触发器（外键检查等）。这一步在「取数结束」之后、「清理」之前。
4. `ExecutorEnd(queryDesc)`：清理。关节点、关关系、释放元组槽位、注销快照、删除查询级内存上下文。
这四步是**调用者的协议**（Portal、SPI、扩展都要遵守）：`ExecutorEnd` 要求 `Start` 成功；普通执行还要求先 `Finish`；`EXPLAIN ONLY` 是 `Finish` 的例外。而承载这一切的上下文是 `QueryDesc`：它装着「要执行什么（计划、操作类型）」「在什么下执行（快照、参数）」「结果交给谁（接收器）」以及执行器回填的「运行状态（EState、根 PlanState、结果描述）」。
这一页讲这四个动作各自做了什么、`QueryDesc`/`EState`/`PlanState` 的关系、`InitPlan` 如何把计划树变成状态树、`ExecutePlan` 的取数循环与方向/count 的含义、`ExecutorFinish` 的作用，以及 `ExecutorEnd` 的资源清理。

## 数据结构长什么样


### `QueryDesc`

`QueryDesc`（`executor.h` 里的结构）有：
- 输入：`plannedstmt`（`PlannedStmt *`）、`operation`（`CmdType`：SELECT/INSERT/UPDATE/DELETE/MERGE/UTILITY/NOTHING）、`eflags`（执行标志：`EXEC_FLAG_EXPLAIN_ONLY`、`EXEC_FLAG_BACKWARD`、`EXEC_FLAG_REWIND` 等）、`snapshot`（执行用快照，已 push 为 active 的）、`crosscheck_snapshot`（用于串行化冲突检查的额外快照）、`dest`（`DestReceiver *` 结果接收器）、`params`（`ParamListInfo`，`PARAM_EXTERN` 的值）、`queryEnvironment`、`instrument_options`、`queryId`、`sourceText`、`queryEnv`。
- 输出（执行器回填）：`estate`（`EState *`）、`planstate`（根 `PlanState *`）、`tupDesc`（结果元组描述）、`es_processed`（处理的行数，由执行器填）。
`DestReceiver` 是一个「接收元组」的回调接口：`rStartup`、`receiveSlot`、`rShutdown`（还有 `rDestroy`）。不同的调用者有不同的接收器：Portal 的 tuplestore 接收器（把结果存起来供 FETCH）、SPI 的元组收集器、`explain` 的计数接收器、`Copy` 的写出接收器。执行器只管把元组交给这个接口。

### `EState`（执行状态）

`EState`（executor.h）是「一次执行」的全局状态，由 `CreateExecutorState` 建立：`es_queryEnv`、`es_query_cxt`（查询级内存上下文）、`es_tupleTable`（元组表：所有槽位）、`es_processed`（已处理的元组数）、`es_total_processed`、`es_output_cid`（当前命令 ID）、`es_opened_result_relations`（已打开的结果关系列表）、`es_range_table` 与 `es_rte_perminfo`（执行期的 range table 与权限信息）、`es_snapshot`（执行快照）、`es_crosscheck_snapshot`、`es_plannedstmt`、`es_parallelMode`、`es_finished`、`es_top_eflags` 等，以及各种「子系统状态」（`es_rowmarks`、`es_exprcontexts`、`es_typedef`、`es_param_list_info`、`es_param_exec_vals`（PARAM_EXEC 的值数组））。它还容纳了分区裁剪等运行期状态。

### `PlanState`（执行节点）

每个 `Plan` 节点在执行时对应一个 `PlanState`：`ExecInitNode` 按节点类型分派到 `ExecInitSeqScan`/`ExecInitHashJoin`/`ExecInitAgg`……构造它，填上「执行所需的表达式状态（`ExprState`）、子节点的 `PlanState` 指针、结果的 `TupleTableSlot`」等。`PlanState` 的公共部分有 `plan`（对应 Plan）、`state`（EState）、`parallel_aware`、`plan_left_union`、以及执行器的三个方法：`ExecProcNode`（取下一行）、`ExecReScan`（重扫）、`ExecEndNode`（收尾）。它通过 `ExecProcNode` 的宏指向具体类型的执行函数（如 `ExecSeqScan`、`ExecNestLoop`）。

### 槽位与表达式状态

`TupleTableSlot`（`TupleTableSlot` 的某个实现：`VirtualTupleTableSlot`、`HeapTupleTableSlot`、`BufferHeapTupleTableSlot` 等）是一行数据在内存中的载体。`ExprContext` 提供表达式求值的临时空间（每条元组重置的 per-tuple context）。执行节点有 `ExecQual`/`ExecProject` 等执行器工具，用 `ExprState`（已编译的表达式）对槽位求值。这些结构是运行时数据流的基础。

### 元组表、槽位与表达式上下文

`EState.es_tupleTable` 是一个「元组表」（`TupleTable`），它统一管理执行期间分配的所有 `TupleTableSlot`：节点在初始化时向它申请槽位（`ExecInitResultSlot`、`ExecInitScanTupleSlot` 等），在 `ExecutorEnd` 时一并释放。槽位是「一行工作数据」的容器，有多种类型（`TTSOpsBufferHeapTuple` 直接引用共享缓冲区中的堆元组、`TTSOpsHeapTuple` 是复制出来的堆元组、`TTSOpsMinimalTuple` 是用于排序/哈希的紧凑格式、`TTSOpsVirtual` 是各列由 `Datum`/`isnull` 数组直接给出的虚拟元组）。`TupleTableSlot` 有 `tts_tupleDescriptor`、`tts_values[]`、`tts_isnull[]`、`tts_ops`（一个操作函数表，定义取列、清空、物化、复制等操作）。槽位让不同的节点用统一的方式交出/接收一行，而不必知道对方是堆元组还是虚拟元组 —— 这是执行器内数据流的「通用货币」。

`ExprContext` 是表达式求值的临时上下文（它的 `ecxt_scantuple`、`ecxt_outertuple`、`ecxt_innertuple`、`ecxt_per_tuple_memory` 内存上下文、参数 `ecxt_param_list_info` 与 `ecxt_param_exec_vals`）：`ExecQual`/`ExecProject` 求值一个 `ExprState` 时，会把当前的外层/内层/扫描元组放进 `ExprContext` 的这几个字段，表达式里的 `Var`（带 `OUTER_VAR`/`INNER_VAR`）据此取列。每处理一行会 `ResetExprContext` 清空 per-tuple 内存。

### `DestReceiver`：结果接收器

`DestReceiver` 是一个带函数指针的结构：`rStartup(DestReceiver *, int operation, TupleDesc tupDesc)`（开始，告诉它操作类型与输出的元组描述）、`receiveSlot(TupleTableSlot *, DestReceiver *)`（收到一行）、`rShutdown(DestReceiver *)`（结束）、`rDestroy`（销毁自身）。常见实现：`tstoreReceiver`（把行写进 `Tuplestorestate`：Portal 的结果缓存）、`spi` 的 SPITupleTable 收集器、`printtup`（给客户端发消息，即 libpq 的行输出）、`Explain` 的计数接收器、`copy` 的 `CopyOutState` 接收器。执行器通过 `dest->receiveSlot` 把每行交出去，而结果去哪里、以什么形式（是否缓存）由接收器决定。

## 机制是什么



`QueryDesc` 是 executor 的入口载体，保存 planned statement、操作类型、输入 snapshot、结果接收器以及运行期产生的 `EState`、plan state 和输出描述符。`ExecutorStart` 完成权限与只读约束检查、建立 `EState`、登记 snapshot 并初始化 PlanState 树；`ExecutorRun` 可多次调用，每次按方向和 tuple count 拉取输出；`ExecutorFinish` 收尾仍需执行的修改节点并触发 AFTER trigger；`ExecutorEnd` 关闭节点/关系、释放 slot pins 与 snapshot 引用，清空 QueryDesc 的运行期指针。

四阶段是调用者负责遵循的协议：`ExecutorEnd` 要求 `ExecutorStart` 已成功，普通执行还要求先调用 `ExecutorFinish`；EXPLAIN-only 是 Finish 例外。Run 的 count 只限制顶层取出的 tuple 数，不保证底层修改节点只处理同样数量。本页不讲 SQL 解析/优化，也不讲节点内部扫描算法；它描述这些节点的生命周期边界与 QueryDesc 上下文。

执行器是「拉取式（pull-based）的迭代模型」：`ExecutorRun` 从根 PlanState 调 `ExecProcNode` 要下一个元组，根节点再向子节点要 —— 一个元组沿着计划树自下而上被拉出来。但围绕这个拉取循环，有一整套「生命周期」：准备（EState/PlanState/权限/关系）、执行（按方向与 count、可能并行）、收尾（修改的剩余工作与触发器）、清理（资源与快照）。这四步与节点内部的算法无关，是「一次执行」的边界。

执行器是「拉取式（pull-based）的迭代模型」：`ExecutorRun` 从根 PlanState 调 `ExecProcNode` 要下一个元组，根节点再向子节点要 —— 一个元组沿着计划树自下而上被拉出来。但围绕这个拉取循环，有一整套「生命周期」：准备（EState/PlanState/权限/关系）、执行（按方向与 count、可能并行）、收尾（修改的剩余工作与触发器）、清理（资源与快照）。这四步与节点内部的算法无关，是「一次执行」的边界。

另外一个理解方式是「执行器 = 数据流的引擎 + 控制流的协议」：`ExecProcNode` 的递归调用构成数据流（从下向上拉），而 `ExecutorStart/Run/Finish/End` 构成控制流（外层的调用者掌控何时开始、取多少、何时收尾）。绝大多数执行器复杂度在节点内部（每个节点的 ExecProcNode 如何拼出结果），但生命周期的四个接口是所有节点共享的入口，也是「一次查询执行」与「可中断、可分批、可清理的资源」之间的边界。

## 怎么实现的



1. `ExecutorStart` 先交给 hook 或标准实现。标准实现验证 QueryDesc 尚未启动且 active snapshot 与传入快照相同；只读事务或 parallel mode 下检查计划是否有不允许的写操作。随后创建 `EState`，进入 per-query memory context，装载参数、命令 ID、source text/query environment、instrumentation 与 registered snapshot。
2. `InitPlan` 对 range-table permission info 做权限检查、初始化 range table 与行标记，执行初始分区裁剪并通过 `ExecInitNode` 构建与 Plan 平行的 PlanState 树；结果 tuple descriptor 与 `planstate` 回填到 QueryDesc。权限失败会在计划真正执行前报错。
3. `ExecutorRun` 每次进入 EState 的 query context，启动 receiver/instrumentation，按方向设置执行状态后由 `ExecutePlan` 重复调用根 PlanState 的 `ExecProcNode`。收到空 slot 或达到 count 即结束本次；Run 之间累计 `es_total_processed`，如允许 backward scan 则保留节点状态，否则可 shutdown 节点。
4. 若单次请求完整执行计划且计划需要 parallel mode，ExecutePlan 进入 parallel mode；若已经部分执行或请求有 count 上限，则以非并行方式运行。`NoMovement` 方向只启动/关闭 receiver，不拉取节点 tuple。
5. 最后一次取数后，调用者仍须执行 `ExecutorFinish`：它让辅助 ModifyTable 节点跑到完成并触发 queued AFTER triggers（若未 skip），再标记 `es_finished`。这是独立阶段，使 EXPLAIN ANALYZE 可将 trigger 等尾部工作计入运行时间。
6. `ExecutorEnd` 检查 Finish 已完成（EXPLAIN-only 除外），调用 `ExecEndPlan` 释放节点资源、tuple table 引用与打开关系，注销 EState 注册的 snapshots，再经 `FreeExecutorState` 删除 query context，并把 QueryDesc 的 estate/planstate 等字段置空。

实现上，`QueryDesc` 是调用者（Portal、SPI）与执行器的唯一接口对象：调用者填好计划、快照、参数、接收器；执行器回填 estate、planstate、tupDesc。`EState` 是执行期的「全局状态」：内存上下文、range table、参数值数组、快照引用、元组表。`PlanState` 则是每个节点自己的「运行实例」：它对应一个 `Plan`，用 `ExecProcNode` 方法取出下一行。`ExecutorStart` 中的 `InitPlan` 是把 `Plan` 树翻译成 `PlanState` 树（`ExecInitNode` 按节点类型分派），这与规划里「`create_plan` 把 Path 树翻译成 Plan 树」是同一类「编译→实例」的关系。

另一个值得注意的机制是「接收器」：执行器不决定结果去哪里，只通过 `DestReceiver` 接口（`rStartup`/`receiveSlot`/`rShutdown`）把元组交出去。Portal 用的接收器把结果写进 tuplestore（用于 FETCH / 多次取），SPI 用的接收器把结果收集成内存元组，EXPLAIN 用的接收器只计数 —— 同一个执行器服务多种调用场景，这就是接口解耦的收益。

实现上，`QueryDesc` 是调用者（Portal、SPI）与执行器的唯一接口对象：调用者填好计划、快照、参数、接收器；执行器回填 estate、planstate、tupDesc。`EState` 是执行期的「全局状态」：内存上下文、range table、参数值数组、快照引用、元组表。`PlanState` 则是每个节点自己的「运行实例」：它对应一个 `Plan`，用 `ExecProcNode` 方法取出下一行。`ExecutorStart` 中的 `InitPlan` 是把 `Plan` 树翻译成 `PlanState` 树（`ExecInitNode` 按节点类型分派），这与规划里「`create_plan` 把 Path 树翻译成 Plan 树」是同一类「编译→实例」的关系。

另一个值得注意的机制是「接收器」：执行器不决定结果去哪里，只通过 `DestReceiver` 接口（`rStartup`/`receiveSlot`/`rShutdown`）把元组交出去。Portal 用的接收器把结果写进 tuplestore（用于 FETCH / 多次取），SPI 用的接收器把结果收集成内存元组，EXPLAIN 用的接收器只计数 —— 同一个执行器服务多种调用场景，这就是接口解耦的收益。

实现上还有一处与「并行」相关的细节：`ExecutorRun` 在进入并行模式时调用 `EnterParallelMode`（在事务层面切换到并行模式），完成后退出；并行执行期间，某些操作（如 `LISTEN`、某些写）被禁止。`ExecutePlan` 会依据 `queryDesc->plannedstmt->parallelModeNeeded` 与本次是否是「完整执行」来决定。另外，执行期间的取消是通过 `CHECK_FOR_INTERRUPTS()` 实现的（在取数循环里定期检查），查询被取消会抛出错误，走错误路径（不经过正常 Finish/End，由事务清理）。

## 一次操作里数据怎么变


### `standard_ExecutorStart`

`ExecutorStart` 就是调 `planner_hook`之外的执行器 hook（`ExecutorStart_hook`）或 `standard_ExecutorStart(queryDesc, eflags)`。标准流程：
1. **校验**：`Assert(queryDesc != NULL)`；检查 `queryDesc->estate == NULL`（尚未启动）。要求调用者已经 `PushActiveSnapshot(queryDesc->snapshot)`，并且 `GetActiveSnapshot() == queryDesc->snapshot`（执行快照与活动快照一致，否则报错）。
2. **只读与并行检查**：若在只读事务（`XactReadOnly`）里，或 `eflags` 表明并行——用 `ExecutorCheckReadOnly` 遍历计划检查有没有不允许的写操作（`ModifyTable`、写 CTE 的用法、某些不能并行的操作）。
3. **建立 EState**：`estate = CreateExecutorState()`；把 `queryDesc` 的信息填进去：`es_plannedstmt = queryDesc->plannedstmt`、`es_processed = 0`、`es_queryEnv`、`es_param_list_info = queryDesc->params`、`es_output_cid`、`es_rowMarks` 等；用 `eflags` 存 `es_top_eflags`。`CreateExecutorState` 建立一个 `EState` 及其查询级内存上下文（`es_query_cxt`）。`eflags` 的 `EXEC_FLAG_EXPLAIN_ONLY` 之类会让执行器不真正做某些工作（例如不执行的修改）。
4. **在查询上下文中调 `InitPlan(queryDesc, eflags)`**（见下）。它回填 `queryDesc->planstate`、`queryDesc->tupDesc`；把 `estate` 写进 `queryDesc->estate`。
5. 如果任何一步失败，报错；`estate` 的清理由内存上下文/事务资源清理兜底。

### `InitPlan`

1. `ExecCheckPermissions(queryDesc->plannedstmt->rtable, queryDesc->plannedstmt->rteperminfos, ...)`：对计划使用的每个关系检查权限（`ACL_SELECT` / `ACL_INSERT` / `ACL_UPDATE` / `ACL_DELETE` 等，取决于 `operation` 与计划里用到的操作）并记录「若失败则报错」。这是在**执行之前**做的：即使查询只取一行，也要先通过权限检查。
2. 建立 `EState` 的 range table：`ExecInitRangeTable(estate, rtable, permInfos)` —— 逐个 RTE 处理（准备关系打开所需的信息、设置 `es_relations` 等）。
3. `ExecInitRowMark`/`ExecRowMark`：为 `FOR UPDATE`/`FOR SHARE` 等行标记建立状态（`es_rowmarks`）。
4. 分区裁剪的运行时准备：`ExecInitPartitionInfo`/`ExecSetupPartitionTupleRouting` 等（对 `insert` 的分区路由与运行期裁剪，需要先准备）。
5. `state = ExecInitNode(plan, estate, eflags)`：递归地为每个 `Plan` 节点创建对应的 `PlanState`（由节点类型分派到 `ExecInitSeqScan` 等），建立各节点的子 `PlanState`、表达式状态（`ExecInitExpr` 编译表达式为 `ExprState`）、结果槽位（`ExecInitResultSlot` 等）。这是把「计划树」变成「执行机器」的关键一步。
6. `queryDesc->tupDesc = ExecGetResultType(state)`（根节点的输出元组类型，执行器建的结果描述）；
7. `queryDesc->planstate = state`；返回。

### `ExecutorRun` 与 `ExecutePlan`

`static void standard_ExecutorRun(QueryDesc *queryDesc, ScanDirection direction, uint64 count, bool execute_once)`：
- 切到 `estate->es_query_cxt` 内存上下文；
- `dest->rStartup(dest, operation, tupDesc)`（若 `sendTuples`）；开始 `InstrStartNode` 等（计时）；
- `estate->es_processed = 0`；设 `ExecutePlan` 的输入：`direction`、`count`、`sendTuples = (operation == CMD_SELECT 或某些 RETURNING 情形)`，`execute_once`；
- `ExecutePlan(queryDesc, direction, count, execute_once)`：
  1. 若 `queryDesc->plannedstmt->parallelModeNeeded` 且 `execute_once` 且 `count` 为 0（或没有限制）：`EnterParallelMode`，`estate->es_parallelMode = true`，执行；最后恢复。
  2. `for (;;)`：调用 `slot = ExecProcNode(planstate)`。若 `TupIsNull(slot)` 则跳出；否则若 `sendTuples` 则 `dest->receiveSlot(slot, dest)`；计数；若 `count > 0 && es_processed >= count` 则跳出。每轮 `CHECK_FOR_INTERRUPTS`。
  3. 若 `execute_once`：本次是「完整执行」→ `dest->rShutdown(dest)`（若 sendTuples），退出并行模式。
  4. 否则（部分执行）：保留节点状态（后续可继续），或在节点不能保留状态时关闭它们（`ExecShutdownNode`）。
- 结束：`estate->es_total_processed += es_processed`；恢复内存上下文；报告 instrumentation。

多次 Run 之间：节点状态保留（若可保留）；下一次从上次位置继续。对不可重扫的节点（如某些并行节点），只能在首次完整执行时用并行，后续继续以非并行方式（`already_executed` 标志）。

### `ExecutorFinish`

`standard_ExecutorFinish`：若 `EXEC_FLAG_EXPLAIN_ONLY`，可以直接返回；否则：
1. 要求 `estate->es_finished` 还未置；切换内存上下文；`ExecPostprocessPlan(estate)`：若根是 `ModifyTable` 或其它修改节点，调 `ExecProcNode` 直到返回 NULL（把剩余的修改阶段做完）；然后触发 queued AFTER 触发器（`AfterTriggerEndQuery`）。
2. `estate->es_finished = true`。
这段时间（Finish 阶段）被单独计时，`EXPLAIN ANALYZE` 会把它计入「Trigger」/「Execution」时间的一部分，从而把「取数」与「副作用」的开销分开。若查询没有修改节点也没有触发器，这一段几乎不做工作。

### `ExecutorEnd`

`standard_ExecutorEnd`：
1. 要求 `estate->es_finished` 为真（除非 `EXEC_FLAG_EXPLAIN_ONLY`）；否则 `Assert`。
2. `ExecEndPlan(queryDesc->planstate, estate)`：递归地 `ExecEndNode` 每个节点 —— 各节点释放自己的资源：释放槽位、关闭其打开的索引/关系（如有）、结束并行 worker（Gather）、清空哈希表/排序临时文件、释放 `ExprState` 等。
3. `ExecCloseRangeTableRelations(estate)`：关闭执行期间打开的 range table 关系（`es_relations` 中 `rel != NULL` 的项）。
4. `ExecCloseResultRelations`/`ExecCloseTrigTargetRelations`：关闭目标关系（修改节点的）。
5. `UnregisterSnapshot(estate->es_snapshot)`（及 crosscheck snapshot 若有）—— 执行器持有的快照引用释放；`estate` 中的参数值（PARAM_EXEC）等由内存上下文回收。
6. `FreeExecutorState(estate)`：删除查询级内存上下文、释放 EState 的链表结构。
7. 清空 `queryDesc` 的运行期字段：`queryDesc->estate = NULL`、`planstate = NULL`、`tupDesc = NULL`。之后 `QueryDesc` 可被再次 `ExecutorStart`（新的执行）。
说明：错误路径（执行中报错）不会走这些正常调用 —— 由事务/资源清理（ResourceOwner、MemoryContext 的删除）负责清理打开的关系与内存。

## 边界与常见误解


- 以为只要调用 `ExecutorRun` 一次就完事：不 —— 生命周期是四步（Start/Run/Finish/End），`Finish` 与 `End` 由调用者负责，不能省（`EXPLAIN ONLY` 是例外）。
- 以为 `ExecutorFinish` 只是可选的收尾：不 —— 它要完成剩余的修改工作并触发 AFTER 触发器；若跳过，外键/触发器的副作用不会发生（End 的断言也会抓到）。
- 以为 `ExecutorRun` 的 `count` 限制「所有工作量」：不 —— 它只限制顶层从计划取出的元组数；修改节点（ModifyTable）在取数过程中可能一次处理多于 count 的行。
- 以为 `Run` 只能调用一次：不 —— 可以多次（游标分批取、正反向）；每次从上次状态继续。但部分执行之后不能再走并行模式。
- 以为查询总是可以并行执行：不 —— 只有 `execute_once` 且无 count 限制（完整请求）并且计划 `parallelModeNeeded` 时才进入并行模式；分批取数的游标不走并行。
- 以为 `ExecutorStart` 只是「初始化」，不做检查：它有校验（未启动、active snapshot 一致）、只读事务/并行安全检查和权限检查；权限检查发生在真正执行之前。
- 以为快照由执行器管理生命周期：不 —— 调用者传入并已 Push；执行器用 `RegisterSnapshot` 持有自己的引用，End 时注销。调用者要保证 `active snapshot` 与 QueryDesc 的快照一致。
- 以为 `ExecutorEnd` 可以不做而等事务结束：不 —— 正常路径必须调用来释放节点/关系/快照；只有错误路径由资源清理兜底。
- 以为 `InitPlan` 只是「建 EState」：不是 —— 它才是把 `Plan` 树变成 `PlanState` 树（ExecInitNode）、做权限检查、初始化 range table 与行标记、分区路由/裁剪的地方。
- 以为并行模式由执行器自己决定：不 —— 它依据计划里的 `parallelModeNeeded`，也要看是否完整执行（execute_once 且无 count），并从 GUC/计划来的 worker 数执行。

## 关键取舍


- **把 Finish 与 End 分开，而不是在 Run 结束时立刻触发所有副作用。** 源码注释说明 Finish 需要执行 AFTER trigger，分开后 EXPLAIN ANALYZE 能把这些工作纳入统计；代价是调用者要维护多一步协议，并且 End 用断言检查该步骤。`pquery.c` 的 portal 执行路径是实际 caller：结束 portal 执行时依次调用 Finish 与 End。
- **Run 支持分批与方向控制，但有限制时禁用 parallel mode。** 源码事实是 `ExecutePlan` 根据 `already_executed` 和 `numberTuples` 决定并行模式；部分执行后再并行执行难以正确协调。放弃在所有 fetch batch 上并行启动/继续 worker 的能力，换取 portal/游标按批取行的稳定状态语义。
- **query descriptor 保存快照借用关系，EState 注册自己的引用。** Start 要求调用者已 push 对应 active snapshot，并用 `RegisterSnapshot` 在 EState 生命周期内持有引用；End 再注销。这避免 QueryDesc 生命周期和事务外部 snapshot owner 的释放时机耦合。错误调用顺序或 snapshot 不匹配会触发断言/执行错误，不由 executor 静默修复。

- **四阶段协议（Start/Run/Finish/End）**：把准备、执行、副作用收尾、清理分开，使 `EXPLAIN ANALYZE` 能分别统计「取数」与「触发器收尾」的时间；代价是调用者必须遵守顺序（少调一步会有断言或错误）。
- **`ExecutorRun` 可多次调用**：支持游标的分批取与方向扫描；代价是节点要能在多次调用间保持状态，并且部分执行后不能再用并行模式。
- **并行只用于完整请求**：**在完整执行的场景下**才启动并行 worker，避免在分批取数时难以协调 worker 状态；代价是游标类查询享受不到并行的好处。
- **`ExecutorFinish` 独立**：把副作用与取数分开，`EXPLAIN ANALYZE` 可分别观测；代价是多一个必须调用的阶段。
- **`QueryDesc` 作为接口对象**：调用者与执行器解耦（portal、SPI、扩展都能用同一套）；代价是调用者要负责管理快照的 push/pop 与 QueryDesc 的创建/释放。
- **`DestReceiver` 接收器抽象**：执行器不关心结果去哪儿；代价是多一层回调，但换来了 tuplestore/SPI/EXPLAIN 等多场景的复用。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/executor/execMain.c` | `ExecutorStart` | 提供可 hook 的启动入口并转入标准初始化 |
| `src/backend/executor/execMain.c` | `ExecutorRun` | 提供可 hook 的执行入口，允许按 fetch count/方向分批驱动计划 |
| `src/backend/executor/execMain.c` | `ExecutorFinish` | 驱动尾部修改节点与语句级 AFTER-trigger 收尾 |
| `src/backend/executor/execMain.c` | `ExecutorEnd` | 清理计划、snapshot 与 EState，并重置 QueryDesc 运行期字段 |
| `src/backend/executor/execMain.c` | `ExecutePlan` | 根节点拉取循环、顶层 count 限制及 parallel mode 选择 |
| `src/backend/tcop/pquery.c` | `PortalRun` | 真实调用方，管理 portal 分次 Run 与完成后的 Finish/End 次序 |

- `src/backend/executor/execMain.c`：`ExecutorStart`、`standard_ExecutorStart`、`InitPlan`、`ExecutorRun`、`standard_ExecutorRun`、`ExecutePlan`、`ExecutorFinish`、`standard_ExecutorFinish`、`ExecutorEnd`、`standard_ExecutorEnd`、`InitPlan`、`ExecCheckPermissions`、`ExecEndPlan`、`ExecCloseRangeTableRelations`。
- `src/backend/executor/execUtils.c`：`CreateExecutorState`、`FreeExecutorState`、`CreateExprContext`、`ExecInitExpr`（表达式状态的初始化在 `execExpr.c`）。
- `src/backend/executor/execExpr.c`：`ExecInitExpr`、`ExecEvalExpr`（表达式的编译与求值）。
- `src/backend/executor/execProcnode.c`：`ExecInitNode`、`ExecEndNode`、`ExecReScan`、`ExecShutdownNode`。
- `src/backend/executor/execParallel.c`：并行执行的启动（`ExecInitParallelPlan` 等）。
- `src/include/executor/executor.h`：`QueryDesc`、`EState`；`src/include/executor/tuplestore.h`、`tstoreReceiver.h`：`DestReceiver` 与 tuplestore 接收器。
- `src/backend/tcop/pquery.c`：Portal 如何调用这四个动作（`PortalRunSelect` 等，Portal 的 `ExecutorStart/Run/Finish/End`）。

- `src/backend/executor/execMain.c`：`ExecutorStart`、`standard_ExecutorStart`、`InitPlan`、`ExecutorRun`、`standard_ExecutorRun`、`ExecutePlan`、`ExecutorFinish`、`standard_ExecutorFinish`、`ExecutorEnd`、`standard_ExecutorEnd`、`ExecCheckPermissions`、`ExecEndPlan`、`ExecCloseRangeTableRelations`。
- `src/backend/executor/execUtils.c`：`CreateExecutorState`、`FreeExecutorState`、`CreateExprContext`。
- `src/backend/executor/execProcnode.c`：`ExecInitNode`、`ExecEndNode`、`ExecReScan`、`ExecShutdownNode`。
- `src/backend/executor/execExpr.c`：`ExecInitExpr`、`ExecEvalExpr`。
- `src/backend/executor/execParallel.c`：并行执行的启动（`ExecInitParallelPlan` 等）。
- `src/include/executor/executor.h`：`QueryDesc`、`EState`；`src/include/executor/tstoreReceiver.h`：`DestReceiver` 与 tuplestore 接收器。
- `src/backend/tcop/pquery.c`：Portal 如何调用这四个动作（`PortalRunSelect` 等）。

## 与主核 / AI 的关系


暂无直接对应。理解执行过程时要区分单次 `ExecutorRun` 的 fetch 边界与整条语句的 Finish/End 生命周期；到达当前批次上限不代表修改节点或语句级 trigger 工作已全部收尾。

执行器生命周期的「Start → Run（可多次）→ Finish → End」模式与许多「流式任务」框架相似：先是准备与校验（权限、资源、并行设置），再是按需求拉取数据（可暂停、可分页），然后是「完成副作用」的收尾阶段，最后是清理。把「取得结果」与「完成副作用」分开、把下次可继续的状态与不可继续的状态区分开，是做「流水线/流式处理」系统的通用经验：这类系统里，状态保持（可在多次拉取间延续）与完成语义（何时必须收尾）往往比单次吞吐更难处理。

## 参考


- [PostgreSQL 官方源码：executor 生命周期](https://github.com/postgres/postgres/blob/master/src/backend/executor/execMain.c) —— 支撑 QueryDesc 初始化、拉取、收尾和释放顺序
- [PostgreSQL 官方源码：portal 执行协议](https://github.com/postgres/postgres/blob/master/src/backend/tcop/pquery.c) —— 支撑门户调用方如何分批驱动 executor

- [PostgreSQL 源码：execMain.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/execMain.c)
- [PostgreSQL 源码：execProcnode.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/execProcnode.c)
- [PostgreSQL 源码：execUtils.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/execUtils.c)
- [PostgreSQL 文档：EXPLAIN 与执行器](https://www.postgresql.org/docs/current/using-explain.html)

