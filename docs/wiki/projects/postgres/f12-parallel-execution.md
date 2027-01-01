---
project: postgres
feature: parallel-execution
page_type: feature
schema_version: 2
refs:
  - path: src/backend/executor/nodeGather.c
    symbols: [ExecInitGather, gather_getnext]
  - path: src/backend/executor/nodeGatherMerge.c
    symbols: [ExecGatherMerge]
  - path: src/backend/executor/execParallel.c
    symbols: [ExecInitParallelPlan, ParallelQueryMain]
---

# 并行执行

<figure class="wiki-viz" data-viz="postgres-f12-parallel-execution" data-kind="flow-chart" data-title="并行执行：Gather、GatherMerge 与 worker 协调"></figure>

## 一句话职责


Gather 与 GatherMerge 管理并行计划 worker 的启动和元组汇聚，execParallel 则把计划、参数和执行环境交给 worker 并运行其计划副本。

并行执行的协调协议：`ExecInitGather` 只建 `GatherState` 与 child，`ExecGather` 首次取行时才 `ExecInitParallelPlan`（执行 initplan 参数、序列化 `PlannedStmt`、建 `ParallelContext` 与 DSM/toc、让 parallel-aware 节点建共享状态、建 tuple queues 与统计区）并 `LaunchParallelWorkers`，实际 worker 不足时设 `need_to_scan_locally`；`gather_getnext` 轮询 `TupleQueueReader`、等待 latch 或返回本地扫描；`ParallelQueryMain` 在 worker 里从共享内存读计划/参数、`ExecutorStart`、`ExecParallelInitializeWorker`、`ExecutorRun` 把元组写进队列；`GatherMerge` 用 `binaryheap` 归并每路有序输出；`ExecParallelFinish`/`ExecParallelCleanup` 收尾汇总统计与清理。

## 先讲个场景


对于大表扫描、大连接、大聚合这类查询，PostgreSQL 可以**并行执行**：启动若干个 worker 进程，它们各自执行计划的一部分（**partial plan**），把各自产生的元组通过**元组队列**（tuple queue）交给 **leader**（发起查询的那个进程）；leader 上的 `Gather`（或 `GatherMerge`）节点从这些队列读取元组，交给上层（例如再聚合/排序/返回给客户端）。
几点对于理解实现很重要：
- **worker 执行的是「部分计划」**：例如一个并行顺序扫描的 worker 只读它负责的那些页，产出的元组是「一部分」。规划器标记了哪些算子是 **parallel-aware**（每个 worker 共同执行并共享状态，如 HashJoin 的共享哈希表、Gather 的队列）与 **parallel-safe**（可在 worker 中运行，如只读的扫描、函数）。并行计划由规划器决定；执行器只负责按这个计划协调。
- **`Gather` 不保证顺序**：多个 worker 的结果交错到达，输出顺序不确定。**`GatherMerge`** 则用它要求「每一路（每个 worker 与 leader 本地）的输出已经有序」，然后用一个堆做多路归并 —— 于是全局有序。是否要顺序、是否用 GatherMerge 是规划器的事（例如 `ORDER BY` 可能对应 GatherMerge，或 Gather 之后加 Sort）。
- **worker 数可能不足**：并行上下文请求启动 N 个 worker，实际启动的可能少于 N，甚至为 0（系统繁忙、资源限制）。这时 `Gather` 可以在 **leader 本地**运行同一份 child 计划来补足（`need_to_scan_locally`）—— 所以一个并行计划几乎总能「退化」执行。
- **惰性启动**：`ExecInitGather` 初始化时**不**创建共享内存、不启动 worker；直到 `ExecGather` 第一次取数时才做（`ExecInitParallelPlan` → `LaunchParallelWorkers`）。如果这个计划从未被真正消费（例如上层提前结束），就不会付出启动 worker 的代价。
执行器在并行里负责协调：把**计划序列化**给 worker、传**参数**、建立**队列读取器**、投递任务、读取结果、等待、汇总统计、收尾清理（`ExecParallelFinish`/`ExecParallelCleanup`）。共享内存的分配布局与生命周期（DSM/DSA）、worker 进程如何启动（parallel context/bgworker）、哪些算子可并行（规划器）是别的层的事。这一页讲执行器的协调协议。

## 数据结构长什么样


### `GatherState` 与 `GatherMergeState`

`GatherState`（`nodeGather.c`）：`num_workers`（请求的 worker 数）、`nworkers_launched`（实际启动数）、`reader`（`TupleQueueReader **` 数组：每个 worker 一个）、`need_to_scan_locally`（leader 是否也执行 child）、`initialized`（是否已启动）、`funnel_slot`（结果槽位）、`ps` 公共部分（`qual`、`ps_ProjInfo` 等）。

`GatherMergeState`（`nodeGatherMerge.c`）：`num_workers`、`nworkers_launched`、`reader[]`、`need_to_scan_locally`、`initialized`、`gm_slots`（每个 participant 的当前槽位）、`gm_heap`（`binaryheap *`：按排序键比较 participant）、`gm_heap_size`、`gm_nkeys`、`gm_sortkeys`（`SortSupportData` 数组）、`gm_initialized`、`funnel_slot` 等。GatherMerge 的堆比较「每路的当前元组」的排序键，与 `MergeAppend` 的堆几乎一样，区别是「每路」是 worker 队列或 leader 的本地 child。

### 并行的共享结构（执行器视角）

`ParallelExecutorInfo`（`execParallel.h`）：挂在 `PlannedStmt`/EState 上，`pcxt`（`ParallelContext *`：并行上下文，含 DSM 段、worker 句柄）、`plan`（序列化的计划字符串）、`paramFlavor`/`paramSerializer`、`tqueue`（`TupleQueueDest **`：每个 worker 的结果队列的写入端）、`reader`（读取端）、`area`（DSA 区，动态共享内存，供并行节点分配）、`instrumentation`（共享的计时区）、`bufusage`、`walusage`、`worker_stats`（每个 worker 的统计）。`TupleQueueReader`/`TupleQueueDest` 是一对「队列读写端」：worker 的 `TupleQueueDest` 把元组序列化到共享内存的 ring 里；leader 的 `TupleQueueReader` 从中读出（`TupleQueueReaderNext` 非阻塞或带超时，`shm_mq` 的 `shm_mq_receive`）。`ExecGather` 的 `reader[]` 就是各 worker 的 `TupleQueueReader`。

### 共享的一段内存怎么组织：`shm_toc`

共享内存里有个 `shm_toc`（table of contents）：一张「键 → 偏移/大小」的表，供 leader 与所有 worker 按「键」找到共享区里的各个部分（诸如序列化计划、`ParamListInfo`、元组队列、各并行节点的共享状态、统计区等）。`ExecInitParallelPlan` 里在 `shm_toc_estimate` 阶段让各节点申报需要的共享空间（`ExecParallelEstimate` 递归遍历 `PlanState`，对 parallel-aware 节点调用其 `ExecParallelEstimate`）；然后 `shm_toc_allocate` 分配（或 `shm_toc_create`）。worker 的 `ParallelQueryMain` 就从 `toc` 里用固定的键取回这些指针。可以把它想成「共享内存的目录页」：它让分别编译、分别启动的进程侧代码能约定好「去哪读什么」。

### 元组队列（`shm_mq` / `TupleQueue`）

worker 的输出不是直接写到内存数组，而是经「元组队列」：`TupleQueueDest`（写端）与 `TupleQueueReader`（读端）基于 `shm_mq`（共享内存消息队列）。每个 worker 有一个队列；`TupleQueueDestSend`/`TupleQueueDestSendImmediate` 由 worker 的 `ParallelReceiver`（`DestReceiver` 的并行版本）把每个结果元组序列化（`nodeToString` 的简短形式或 `ExecSerializeTuple`）写进队列的共享环形缓冲；leader 的 `TupleQueueReaderNext` 从环里读、反序列化成 `TupleTableSlot`。队列有「长度限制」与流控（写端在队列满时等待、读端在空时等待或立即返回空）。Gather 的「轮询各队列、无人就绪时等 latch」就是基于这个队列接口。

### `Gather`/`GatherMerge` 在计划里的位置

在 `Plan` 树中，`Gather`（或 `GatherMerge`）节点层位于并行部分的上面、非并行部分的下面：它下面的子树可以在 worker 中执行（所以规划器只能把 parallel-safe 的节点放在它下面）；它自己只在 leader 上运行（它负责把 worker 的结果汇合）。`num_workers` 记录计划要请求的 worker 数；`workers` 用于某些「每个 worker 一份参数」的并行感知节点。`GatherMerge` 还带 `numCols`、`sortColIdx`、`sortOperators`、`sortCollations`、`sortNullsFirst`（要归并的排序键 —— 与 Sort 节点同样的排序信息）。

## 机制是什么



并行计划的 worker 执行 partial plan，各自输出 tuple 到 leader 可读取的 tuple queue；Gather 从多个队列和可选的 leader 本地执行路径取行，不保证跨 worker 的全局排序。GatherMerge 要求每路 child 输出满足相同排序规则，以 binary heap 合并队列头，保持顺序输出。若 worker 数量未能按请求启动，Gather 可在 leader 本地执行 child，计划仍能完成。

本文讨论执行节点的协调协议，不讲 DSM/DSA 的共享内存分配、布局与生命周期（见 A19）；此处只说明执行器如何序列化计划、传参、建立读取器、投递任务和等待结果。它不负责选择哪些算子可并行，也不负责 SQL 排序语义生成或 worker 进程启动策略本身；后者由 parallel context/runtime 协议承接。

并行执行的本质是「把一个计划拆成若干 partial plan 的执行 + 一个汇合点」：worker 各自处理一部分数据（共享表、分区式分配等，各节点自己的逻辑），产出元组流；Gather/GatherMerge 是 leader 上唯一的「汇合输入」，它把多路流合成一路。这带来三件必须处理的事：**初始化**（计划序列化、共享内存、worker 启动）、**数据传输**（元组队列 + 等待）、**收尾与统计汇总**。执行器负责这些；「哪些算子能并行」「是否并行」由规划器决定。

并行执行的本质是「把一个计划拆成若干 partial plan 的执行 + 一个汇合点」：worker 各自处理一部分数据（共享表、分区式分配等，各节点自己的逻辑），产出元组流；Gather/GatherMerge 是 leader 上唯一的「汇合输入」，它把多路流合成一路。这带来三件必须处理的事：**初始化**（计划序列化、共享内存、worker 启动）、**数据传输**（元组队列 + 等待）、**收尾与统计汇总**。执行器负责这些；「哪些算子能并行」「是否并行」由规划器决定。

并行执行里有一条隐含的分工线值得记住：**规划器决定「哪些可以并行、在哪里切开」**（在计划里插入 `Gather`/`GatherMerge`，其下为可并行的子树、其上为 leader 上的串行部分）；**执行器负责把这个「切开」变成现实**（把子树部署到 worker、用队列汇合、提供共享状态）。因此同一个计划形状，在 worker 数不足时仍能通过 leader 本地执行完成 —— 并行是「执行者可以怎么执行这个计划」的问题，而不是「计划换个样子」。

## 怎么实现的



1. `ExecInitGather` 建立 `GatherState` 与 child `PlanState`，初始化时不创建大共享段或启动 worker；真正进入 `ExecGather` 首次取行时才按 `num_workers`、`es_use_parallel_mode` 调用 `ExecInitParallelPlan`。
2. `ExecInitParallelPlan` 先执行需要传给 worker 的 initplan 参数，序列化 `PlannedStmt`，创建 `ParallelContext`，遍历 planstate 让 parallel-aware 节点估算共享需求并初始化其共享状态；随后建立 DSM/toc、序列化 query text 与 `ParamListInfo`，设置 tuple queues、BufferUsage/WalUsage 及必要的 instrumentation。
3. Gather 调 `LaunchParallelWorkers` 后记录实际启动数，为 worker 建 `TupleQueueReader`。worker 不足甚至为零时会设置 `need_to_scan_locally`；leader 可继续运行自己的 child 副本。执行器不会假定请求数等于实际启动数。
4. `gather_getnext` 轮询各 worker queue，取到 tuple 就放进 funnel slot 返回；轮询一圈都没结果且 leader 还需扫描时返回空指示给上层，由 `ExecGather` 主循环随后从 child 本地取行。没有本地工作时，leader 通过 latch 等待 queue 新数据或 worker 完成事件。
5. `ExecGatherMerge` 同样惰性初始化 worker，但由 `gather_merge_getnext` 首次从 leader/每个 worker 取首 tuple 建 heap；每次输出 heap 顶端 participant 的 tuple，再只推进该 participant 并更新 heap。worker tuple buffer 可用 nowait 预取，但全局顺序仍由堆顶比较器决定。
6. `ParallelQueryMain` 在 worker 中从 toc 取固定状态、receiver、serialized plan 和参数信息，挂接 DSA area，调用 `ExecutorStart`，恢复 `PARAM_EXEC` 值，调用 `ExecParallelInitializeWorker` 初始化并行感知节点，再按 tuple bound 执行 `ExecutorRun`，把结果送到队列。
7. worker 结束时向共享统计区汇报 buffer/WAL 使用与执行器 instrumentation；leader 在队列耗尽或节点关闭时 `ExecParallelFinish` 等待并收尾 worker，再 `ExecParallelCleanup` 释放 parallel context。Rescan 则先关闭旧 worker，再在下一次执行时重建或 reinitialize DSM 共享状态。

实现上由几个模块分工：`execParallel.c` 负责「leader 侧建立并行执行环境」（`ExecInitParallelPlan`、共享状态估算/初始化、`ParallelQueryMain` 与 `ExecParallelInitializeWorker`、`ExecParallelFinish`/Cleanup）；`parallel.c` 负责 `ParallelContext`（bgworker 的启动与等待、错误传播、GUC 设置）；`shm_mq` 是元组队列的底层（共享内存消息队列）；`nodeGather.c`/`nodeGatherMerge.c` 是节点侧的取数。理解这条分工线（执行器协调 / parallel context / 共享内存队列 / 节点取数）比逐个字段记更重要。

另一个细节是「序列化」：worker 是一个独立进程，它需要一个 `PlannedStmt` 才能 `ExecutorStart`；leader 因此用 `nodeToString` 把计划变成字符串放进共享内存，worker 用 `stringToNode` 读回来。参数（`PARAM_EXEC` 的值、`ParamListInfo`）也要传过去（或放在共享内存）。

实现上由几个模块分工：`execParallel.c` 负责「leader 侧建立并行执行环境」（`ExecInitParallelPlan`、共享状态估算/初始化、`ParallelQueryMain` 与 `ExecParallelInitializeWorker`、`ExecParallelFinish`/Cleanup）；`parallel.c` 负责 `ParallelContext`（bgworker 的启动与等待、错误传播、GUC 设置）；`shm_mq` 是元组队列的底层（共享内存消息队列）；`nodeGather.c`/`nodeGatherMerge.c` 是节点侧的取数。理解这条分工线（执行器协调 / parallel context / 共享内存队列 / 节点取数）比逐个字段记更重要。

另一个细节是「序列化」：worker 是一个独立进程，它需要一个 `PlannedStmt` 才能 `ExecutorStart`；leader 因此用 `nodeToString` 把计划变成字符串放进共享内存，worker 用 `stringToNode` 读回来。参数（`PARAM_EXEC` 的值、`ParamListInfo`）也要传过去（或放在共享内存）。

实现里还有个容易被忽略的点：**并行 worker 也是一次普通的执行器启动**。worker 的 `ParallelQueryMain` 调 `ExecutorStart`/`ExecutorRun`，走的是同一套执行器（同一个 `PlanState` 树、同一个四阶段）；只是它的 `EState` 里 `parallelMode` 为真、它的结果由 `ParallelReceiver` 写进队列。所以「并行」不是另写一套执行器，而是在原执行器上加「共享状态 + 队列 + 汇总」。另外，很多并行感知节点（如并行 HashJoin、并行 Aggregate）需要「每个 worker 与 leader 共享/合并状态」：它们通过 `ExecParallelEstimate/Init/InitializeWorker` 这三个钩子在共享内存里建立状态，再由自己的 `ExecProcNode` 在 worker 中读写（例如给哈希表分桶、对聚合转移状态加锁合并）。

## 一次操作里数据怎么变


### leader 侧：从 `ExecInitGather` 到 worker 启动

`ExecInitGather(Gather *node, EState *estate, int eflags)`：分配 `GatherState`，设置 `num_workers = node->num_workers`，`need_to_scan_locally = false`（暂时），初始化 `ps`（`ExecAssignExprContext`、`ExecInitQual(node->plan.qual)`、结果类型等），然后 `ExecInitNode(outerPlan)` 初始化 child 的 `PlanState`。这里**不**创建共享内存，也不启动 worker。
`ExecGather(GatherState *node)`：若 `!node->initialized`：
- 调用 `ExecInitParallelPlan(node->ps.plan, estate, node->num_workers, ...)`：它执行需要传给 worker 的 initplan 参数（把 `node->ps.state` 的 setParam 参数算好），序列化计划（`nodeToString`），创建 `ParallelContext`（`CreateParallelContext`），让各 parallel-aware 节点估算/初始化共享状态（`ExecParallelEstimate`/`ExecParallelInit`），建立 DSM/toc：把序列化的计划、`ParamListInfo`、元组队列（每个 worker 一个 `shm_mq`）等放入共享内存；设置 `shm_toc` 的键；准备每个 worker 的 `ParallelQueryMain` 入口参数。
- `LaunchParallelWorkers(pcxt)`：通过 bgworker 启动 worker；`pcxt->nworkers_launched` 记录实际启动数；`node->nworkers_launched = pcxt->nworkers_launched`。
- 为每个已启动的 worker 建立 `TupleQueueReader`：`node->reader[i] = CreateTupleQueueReader(...)`（读端的 `shm_mq`）。
- 若 `nworkers_launched < num_workers`：`node->need_to_scan_locally = true`（leader 要自己跑 child，补足并行度）。
- `node->initialized = true`。
之后进入 `gather_getnext` 的循环（见下）。

### worker 侧：`ParallelQueryMain`

`ParallelQueryMain(dsm_segment *seg, shm_toc *toc)`：
1. 从 `toc` 取出 `ParallelExecutorInfo` 与 `ParallelWorkerInfo`；挂接 `area`（DSA 共享区）。
2. 从共享内存读出序列化的计划（`stringToNode` → `PlannedStmt`）、参数信息（`ParamListInfo` 的序列化、`ParamExecTypes`）等。
3. `ExecutorStart(queryDesc, 0)`：在 worker 里建立执行器状态（`InitPlan` 会消费序列化的计划——注意 worker 会为每个 parallel-aware 节点调用其 `ExecParallelInit` 的 worker 侧部分）。
4. 恢复 `PARAM_EXEC` 的值（从 `ParallelExecutorInfo` 的参数区读）；调用 `ExecParallelInitializeWorker` 初始化并行节点的 worker 侧共享状态（例如 Hash 表、Agg 的 shared tuple 等）。
5. `ExecutorRun(queryDesc, ForwardScanDirection, count, true)`：执行 partial plan；结果元组经 `ParallelReceiver`（一个 `DestReceiver`）写入该 worker 的 `TupleQueueDest`（序列化到共享内存的 ring）。
6. 结束后把 worker 的统计（buffer/WAL 使用、instrumentation 计数、行数、错误状态）写到共享区；然后退出。

### `gather_getnext` 与 `ExecGather` 的主循环

`gather_getnext(GatherState *node)`：
- 遍历 `reader[i]`：`TupleQueueReaderNext(reader[i], false, &done, ...)`（非阻塞地看有没有元组）；若有 → 把它读进 `funnel_slot`，返回它（`ExecGather` 随后交给上层）。
- 若一个也没有：如果 `need_to_scan_locally` → 返回空指示（`&node->need_to_scan_locally`/由主循环处理），让 `ExecGather` 从 `child` 本地取一行。
- 否则：用 latch 等待（`TupleQueueReader` 挂到 `WaitEventSet`；`WaitEventSetWait` 等「有数据/worker 退出」事件），然后重试。
- 当所有 worker 队列都读到 EOF 且本地也已读完 → 返回 NULL。
`ExecGather` 的主循环：调用 `gather_getnext`；若它给了一个元组 → `ExecQual`/投影（若需要）并返回；若它返回「需要本地扫描」 → `slot = ExecProcNode(child)`；有元组 → 返回；空 → `need_to_scan_locally = false`（本地也耗尽）；直到全部耗尽返回 NULL。

### GatherMerge 的合并

`ExecGatherMerge(GatherMergeState *node)`：首次（`!node->initialized`）同样 `ExecInitParallelPlan`/`LaunchParallelWorkers`/建立 precursors（每个 worker 的 `TupleQueueReader`），并设 `need_to_scan_locally`（若需）。`gather_merge_getnext` 首次：对每个 participant（各 worker 队列、若 `need_to_scan_locally` 还有 leader 本地 child）取第一条元组 → 放进 `gm_heap`（按 `gm_sortkeys` 比较）；之后每次：取堆顶 participant 的元组输出，只推进该 participant（从它的队列或本地 child 取下一行）：有 → `binaryheap_replace_first`；无 → `binaryheap_remove_first`。若某 participant 暂时无数据（队列空）→ 等待 latch 或跳过（nowait 预取可减少等待）；全局顺序由堆顶比较决定。

### 收尾

- `ExecParallelFinish`：所有 worker 的队列都耗尽或 Gather 关闭时调用 —— 等待 worker 退出（由 `ParallelContext` 的 `WaitForParallelWorkersToFinish` 或 latch 等），从共享区收集 worker 的统计与 instrumentation（`instrumentation`、`bufusage`、`walusage`），累加到 leader 的 `EState`；最后 `DestroyParallelContext`（`ExecParallelCleanup`）释放 DSM、队列、DSA。
- `ExecReScanGather`：先 `ExecParallelFinish`（关闭旧 worker、清理共享状态），然后重新 `initialized = false`，下次执行时重建（`ExecInitParallelPlan` 再次建）。
- 错误处理：worker 中的错误（例如在某个执行函数里 `ereport`）会通过共享的 `shm_mq`/错误信息区域传播给 leader；leader 收到后中止并清理；取消（`pg_cancel_backend`）也会终止 worker（`TerminateParallelWorkers`）。

## 边界与常见误解


- 以为 worker 在 `ExecInitGather` 时就启动了：不 —— 是惰性的：直到 `ExecGather` 第一次取行才 `ExecInitParallelPlan` 并 `LaunchParallelWorkers`；如果计划从不被消费就不启动。
- 以为 Gather 的输出是有序的：不 —— 它从多个 worker 队列里取「先到先得」的元组，顺序不确定。要有序必须用 `GatherMerge`（每路有序 + 堆归并）或在 Gather 之上加 Sort。
- 以为 GatherMerge 自己排序：不 —— 它要求每个 worker（和 leader 本地）的 child 输出已按排序键有序；它只做多路归并（堆）。
- 以为请求的 worker 数一定会启动：不 —— 实际启动数可能更少甚至为 0；`nworkers_launched` 记录实际值，不足时 `need_to_scan_locally` 让 leader 自己执行 child（补足并行度），计划仍能完成。
- 以为 leader 不干数据处理的活：不 —— leader 既从 worker 队列读元组，也可能本地扫描（need_to_scan_locally），以及执行不并行的上层节点。
- 以为并行节点只由 worker 执行：不 —— 有些节点是 parallel-aware（每个 worker 与 leader 都参与并共享状态，如 HashJoin 的共享表、Gather 自己）；有些上层节点（Gather 之上的 Sort/Agg）只在 leader 上执行。
- 以为 worker 能直接读 leader 的内存：不 —— 计划要序列化（`nodeToString`）、参数要序列化/共享、共享状态要建在 DSM；worker 通过共享内存（DSM/DSA）与队列通信。
- 以为并行查询可以跨多次执行复用 worker/共享状态：不 —— Rescan 会先 finish/cleanup 旧 worker 再重建；共享状态（队列、共享哈希表等）是一次性的。
- 以为 EXPLAIN ANALYZE 的 worker 统计就是 worker 自己报的：不 —— worker 把 per-worker 的 instrumentation/buffer/WAL 使用写到共享区，leader 在 `ExecParallelFinish` 汇总（并做调整）。
- 以为并行执行的实现全在 `nodeGather.c`：不 —— 协调逻辑在 `execParallel.c`（共享内存、计划序列化、队列、worker 启动与结束），`parallel.c`（ParallelContext/bgworker），`shm_mq`（队列），`nodeGather.c`/`nodeGatherMerge.c` 是节点侧的取数；本文只讲执行器这一层。

## 关键取舍


- 源码事实：worker 与 leader 只在 Gather 节点首次取数时启动，而不在 `ExecInitGather` 时启动。这避免计划最终未被消费时创建进程和大共享段；代价是首行延迟包含 worker 初始化/启动时间。
- 源码事实：worker 启动数可少于请求数或为零，Gather 会转用 leader 本地 child。相比将 worker 不足当成查询失败，这使并行计划具备可回退执行能力；代价是实际并行度和 EXPLAIN 中的 worker 数可能低于计划预期。
- 源码事实：Gather 轮询 worker queue，轮空时若 leader 可参与就暂时回到本地执行，而不阻塞等待任一具体 worker；GatherMerge 则必须知道每个 participant 当前最小头部才能安全输出下一行，因此更强的等待/预取要求换取有序结果。
- 源码事实：`ExecInitParallelPlan` 先把 initplan 输出物化为可序列化参数，再把 PlannedStmt 和参数副本发送给 worker；worker 在独立 executor 中运行同一计划，而不是让 leader 把每个 tuple 当任务远程派发。这样保留并行计划树的执行语义，但要求计划节点与参数状态明确区分本地状态和可共享/可恢复状态。
- 源码事实：A19 负责 DSM 基础分配与同步原语；这里的 `ExecInitParallelPlan` 仅使用 ParallelContext/toc/DSA 来建立执行会话。把两页混写会把执行协作策略与底层共享内存机制混为同一层。

- **惰性启动（第一次取行时）**：没被消费的计划不付启动成本；代价是首行延迟包括 worker 启动。
- **worker 数不足时 leader 本地回退**：并行计划几乎总能完成（退化）；代价是并行度低于预期、计划不稳定（结果顺序等仍由计划保证）。
- **队列（shm_mq）传元组**：worker 与 leader 只需共享内存，无锁的环形缓冲、等待用 latch；代价是元组要序列化/反序列化或拷贝进队列缓冲。
- **Gather 无序 / GatherMerge 有序**：规划器按需求选择；GatherMerge 需要每路有序（多了排序要求），但能省掉上层 Sort。
- **共享状态（并行感知节点）**：HashJoin 共享哈希表、并行 Aggregate 共享转移状态等，需要复杂的共享内存布局与同步；代价是「不是所有算子都能并行」且实现各自复杂。
- **一次性 worker 与共享状态（Rescan 重建）**：worker 不跨多次执行复用；代价是 Rescan 时重新启动 worker（开销），但状态管理简单。
- **每 worker 的统计与 instrumentation**：EXPLAIN ANALYZE 要按 worker 汇总；代价是共享区的额外管理。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/executor/nodeGather.c` | `ExecInitGather` | 创建 Gather 状态并初始化 child，延迟 worker 实际启动到首次执行 |
| `src/backend/executor/nodeGather.c` | `gather_getnext` | 在 worker tuple queues 与 leader 本地 child 之间拉取结果 |
| `src/backend/executor/nodeGatherMerge.c` | `ExecGatherMerge` | 首次启动 worker 并建立有序汇聚所需状态 |
| `src/backend/executor/execParallel.c` | `ExecInitParallelPlan` | 序列化计划与参数、估算执行共享状态并创建 worker 通信上下文 |
| `src/backend/executor/execParallel.c` | `ParallelQueryMain` | worker 恢复计划/参数状态、初始化 worker 节点并执行计划 |

- `src/backend/executor/nodeGather.c`：`ExecInitGather`、`ExecGather`、`gather_getnext`、`ExecReScanGather`、`ExecEndGather`。
- `src/backend/executor/nodeGatherMerge.c`：`ExecInitGatherMerge`、`ExecGatherMerge`、`gather_merge_getnext`、`ExecReScanGatherMerge`。
- `src/backend/executor/execParallel.c`：`ExecInitParallelPlan`、`ExecParallelEstimate`、`ExecParallelInit`、`ExecParallelInitializeWorker`、`ParallelQueryMain`、`ExecParallelFinish`、`ExecParallelCleanup`。
- `src/backend/access/transam/parallel.c`：`CreateParallelContext`、`LaunchParallelWorkers`、`WaitForParallelWorkersToFinish`（`ParallelContext`）。
- `src/backend/storage/ipc/shm_mq.c`：`shm_mq` 与 `TupleQueueReader`/`TupleQueueDest`（`src/backend/lib/tqueue.c`）。
- `src/include/executor/nodeGather.h`、`nodeGatherMerge.h`、`execParallel.h`：状态结构。

- `src/backend/executor/nodeGather.c`：`ExecInitGather`、`ExecGather`、`gather_getnext`、`ExecReScanGather`、`ExecEndGather`。
- `src/backend/executor/nodeGatherMerge.c`：`ExecInitGatherMerge`、`ExecGatherMerge`、`gather_merge_getnext`、`ExecReScanGatherMerge`。
- `src/backend/executor/execParallel.c`：`ExecInitParallelPlan`、`ExecParallelEstimate`、`ExecParallelInit`、`ExecParallelInitializeWorker`、`ParallelQueryMain`、`ExecParallelFinish`、`ExecParallelCleanup`。
- `src/backend/access/transam/parallel.c`：`CreateParallelContext`、`LaunchParallelWorkers`、`WaitForParallelWorkersToFinish`。
- `src/backend/storage/ipc/shm_mq.c` 与 `src/backend/lib/tqueue.c`：`shm_mq`、`TupleQueueReader`/`TupleQueueDest`。
- `src/include/executor/nodeGather.h`、`nodeGatherMerge.h`、`execParallel.h`：状态结构。

## 参考


- [PostgreSQL 文档：并行查询](https://www.postgresql.org/docs/current/parallel-query.html) —— 说明 parallel plan、leader/worker 参与及结果汇聚。
- [PostgreSQL 文档：并行查询如何工作](https://www.postgresql.org/docs/current/how-parallel-query-works.html) —— 说明 Gather/GatherMerge 与 worker 数量、leader 工作的关系。
- [PostgreSQL 官方源码：Gather 节点](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeGather.c) —— 支撑队列读取与 leader fallback 流程。
- [PostgreSQL 官方源码：并行计划执行器](https://github.com/postgres/postgres/blob/master/src/backend/executor/execParallel.c) —— 支撑计划序列化、worker 初始化和执行过程。

- [PostgreSQL 源码：nodeGather.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeGather.c)
- [PostgreSQL 源码：nodeGatherMerge.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeGatherMerge.c)
- [PostgreSQL 源码：execParallel.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/execParallel.c)
- [PostgreSQL 源码：parallel.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/parallel.c)
- [PostgreSQL 文档：并行查询](https://www.postgresql.org/docs/current/parallel-query.html)

## 与主核 / AI 的关系


暂无直接对应。主核若采用并行执行，可复用“worker 执行 partial plan、leader funnel 行流、顺序汇聚用堆”的分层；DSM 分配与 worker 协议应仍与具体算子节点职责分开。

并行执行是「单进程执行器 → 多进程并行」的工程化改造样本：把计划序列化到共享内存、worker 独立启动执行器、结果经队列汇合、统计集中汇总、必要时 leader 本地补齐、Rescan 时重建。对任何「多 worker 协同」的系统（多线程推理、分布式检索）都能对照：控制面（谁启动、传什么、怎么收尾）、数据面（队列、共享表）、失败兜底（worker 不足本地执行）、顺序保证（Gather vs GatherMerge）、统计汇总。关键经验是：**并行化常常不是把原逻辑并行，而是加一层『计划序列化 + 汇合节点 + 共享内存』的协调层**。

