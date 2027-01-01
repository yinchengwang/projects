---
project: postgres
feature: parallel-query-dsm
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/parallel.c
    symbols: [CreateParallelContext, InitializeParallelDSM, LaunchParallelWorkers]
---

# 并行查询 DSM 基础设施

<figure class="wiki-viz" data-viz="postgres-a19-parallel-query-dsm" data-kind="flow-chart" data-title="并行查询 DSM：ParallelContext 与带键 TOC"></figure>

## 一句话职责


并行上下文把 worker 所需的共享状态打包到动态共享内存中，并协调其启动与回收。

并行上下文把 worker 所需的共享状态打包到动态共享内存中，并协调其启动与回收。它是一套「把 leader 的状态序列化进 DSM 的带键目录，再按句柄把 worker 拉起来」的基础设施。

## 先讲个场景


一条查询被 planner 决定可以并行执行。执行器要让若干个 worker 进程各自去扫一段表、各自做一部分聚合，然后把结果交回 leader。但 worker 不是线程 —— 它们是**新的进程**，只继承了 postmaster 的那份主共享内存，leader 自己的内存里有什么（当前事务的事务快照、GUC 设置值、已加载的库、已分配的 combo CID、relmapper 映射、临时命名空间…）全都看不到。
于是 `parallel.c` 干的活就清楚了：leader 在并行模式里建一个 `ParallelContext`，用一批 `Estimate*Space` 估出要多少共享内存，建一段 DSM，把上述状态一块一块序列化进去，每块在目录里挂一个键。然后注册若干个后台工作进程，每个进程只拿到**一个 32 位句柄** —— 它自己 `dsm_attach` 到同一段内存，按同样的键把状态取回来、反序列化，最后调入口函数开始干活。
这页讲的就是这条「打包 → 分配 → 附上 → 启动 → 等待 → 清理」的流水线。它不关心并行计划长什么样，也不管 Gather 怎么收集结果；它只管保证 worker 能看到它该看到的那份状态。

## 数据结构长什么样


### `ParallelContext`（leader 私有）

`dlist_node node`（挂在 `pcxt_list` 上）、`SubTransactionId subid`、`int nworkers`（最多允许多少）、`int nworkers_to_launch`（这次要启多少个）、`int nworkers_launched`（实际登记成功多少）、`char *library_name` / `char *function_name`（入口）、`ErrorContextCallback *error_context_stack`、`shm_toc_estimator estimator`、`dsm_segment *seg`、`void *private_memory`、`shm_toc *toc`、`ParallelWorkerInfo *worker`、`int nknown_attached_workers`、`bool *known_attached_workers`。

`ParallelWorkerInfo` 每个 worker 一项，存 `error_mqh`（`shm_mq_handle *`，接收错误消息的队列句柄）和 `bgwhandle`（`BackgroundWorkerHandle *`）。

### `FixedParallelState`（放在共享段里）

字段：`database_id`、`authenticated_user_id`、`session_user_id`、`outer_user_id`、`current_user_id`、`temp_namespace_id`、`temp_toast_namespace_id`、`sec_context`、`session_user_is_superuser`、`role_is_superuser`、`PGPROC *parallel_leader_pgproc`、`pid_t parallel_leader_pid`、`ProcNumber parallel_leader_proc_number`、`TimestampTz xact_ts`、`TimestampTz stmt_ts`、`SerializableXactHandle serializable_xact_handle`、`pg_atomic_uint64 last_xlog_end`。

注意里面的 `parallel_leader_pgproc` 是一个**指针** —— 但它是主共享内存里的地址，所有进程映射位置一致，所以可以跨进程用。DSM 里其他内容都是字节块，不是指针。

### TOC 与键

`PARALLEL_MAGIC = 0x50477c7c`。键是一组 64 位常量：`PARALLEL_KEY_FIXED`（0xFFFFFFFFFFFF0001）到 `PARALLEL_KEY_CLIENTCONNINFO`（0xFFFFFFFFFFFF000F），共 15 个。注释说这些是给本模块留的「很大的值」，上层调用方应当用更小的键。另有一组 `PARALLEL_ERROR_QUEUE`、`PARALLEL_KEY_ENTRYPOINT`。入口块是一片字符：`library_name` 后跟一个 `'\0'` 再跟 `function_name`。

### 错误队列

每个 worker 一条 `shm_mq`，长度 `PARALLEL_ERROR_QUEUE_SIZE = 16384` 字节。leader 在 `InitializeParallelDSM` 里 `shm_mq_create` + `shm_mq_set_receiver(mq, MyProc)` + `shm_mq_attach(mq, pcxt->seg, NULL)`。注释限定这些队列只用于传 ErrorResponse、NoticeResponse、NotifyResponse 这类协议消息，不是大体量的元组流。### 为什么叫「带键目录」而不是「一个结构体」

如果并行状态全塞进一个大结构，每加一种要共享的东西就得改结构体、改大小、改所有使用它的地方。用目录就不一样：每个子系统自己估一块空间，自己在里面序列化，然后往目录里插一个键；读取方按键取。加东西只要多一个键和一对估算/序列化/恢复函数，别处不动。代价是要在创建之前把所有块的大小估出来，一次数组就能装下 —— 这也是为什么先跑一遍「估算」阶段再真正分配。

### 目录本身长什么样

它是共享内存里的一张表：一个魔数、总大小、已用的条目数、一批「键到偏移」的条目。因为整片是连续的、所有条目在**同一段共享内存**里，所以取出来的偏移就指向同一段里的实际对象。这一点很关键：它意味着目录里的东西不能是任意的指针（比如 malloc 的地址），只能是「在这块内存里的位置」。

### 三类东西的区别

第一类是固定状态，一个结构体、一堆身份与时间字段，一次分配一块；第二类是各种序列化块，每块字节数随负载变（GUC 设置多了就大、快照的并发行多就大），先估再填；第三类是按 worker 重复的结构 —— 错误队列就是这种，每个 worker 一条，大小固定，按 worker 数乘出来。这三类都在同一个目录里，只是键不同。

## 机制是什么


本页聚焦 `parallel.c` 中的通用并行上下文与 DSM 基础设施：创建 `ParallelContext`，估算并分配 DSM 段，以带键目录（TOC）组织状态，序列化 leader 上下文，并请求启动登记的 worker 入口。worker 可通过句柄附加同一共享段，读取状态块或与 leader 使用共享通信结构。

它不是查询执行器节点、计划并行度决策或 Gather/Gather Merge 的结果汇集协议；这些由执行器层机制处理。本基础设施也不把任意后端私有指针变成跨进程有效指针，数据必须明确序列化或放入共享段。DSM 分配失败或没有请求 worker 时，初始化代码可在本地内存建立供 leader 使用的基础 TOC，并将 worker 数设为零；该 TOC 仅保证基础设施及 leader bookkeeping 可用，不保证调用方所需共享状态都能单进程使用。worker 注册/启动不足时，具体 caller 决定是否、以及如何退化；调用方不能假定并行执行必然发生。

本页聚焦 `parallel.c` 中的通用并行上下文与 DSM 基础设施：创建 `ParallelContext`，估算并分配 DSM 段，以带键目录（TOC）组织状态，序列化 leader 上下文，并请求启动登记的 worker 入口。worker 可通过句柄附加同一共享段，读取状态块或与 leader 使用共享通信结构。

它不是查询执行器节点、计划并行度决策或 Gather/Gather Merge 的结果汇集协议；这些由执行器层机制处理。本基础设施也不把任意后端私有指针变成跨进程有效指针，数据必须明确序列化或放入共享段。DSM 分配失败或没有请求 worker 时，初始化代码可在本地内存建立供 leader 使用的基础 TOC，并将 worker 数设为零；该 TOC 仅保证基础设施及 leader bookkeeping 可用，不保证调用方所需共享状态都能单进程使用。worker 注册/启动不足时，具体 caller 决定是否、以及如何退化；调用方不能假定并行执行必然发生。

它还有两个隐含契约：worker 必须加入 leader 的锁组（否则死锁检测会把一个组内部的等待误判），以及 worker 的错误输出要能回传（每个 worker 有一条 `shm_mq` 错误队列）。

## 怎么实现的



`CreateParallelContext` 要求已进入并行模式，将上下文放入顶层事务上下文，记录子事务归属、worker 数、库名和函数名，并初始化 `shm_toc` 空间估算器。此生命周期约束让错误恢复与子事务结束时能识别需要清理的上下文。

`InitializeParallelDSM` 汇总固定状态、错误队列和各子系统共享状态所需空间，包括用户/角色、时间戳、快照、事务状态、GUC、已加载库信息、会话 DSM 句柄及若干目录或同步状态。它先估算 chunk 与 key 数，再尝试 `dsm_create`；成功时将 TOC 建在 DSM 地址上，失败或无需 worker 时则使用 backend-private memory，且将 worker 数降为零。

共享对象通过稳定的键插入 `shm_toc`，消费者按键查找，不依赖分配顺序。固定结构保存 leader 进程信息和原子 WAL 末端等；非固定部分按各子系统序列化接口复制，不能直接跨进程传递函数指针，因此入口以库名和函数名表示。每个 worker 有独立错误消息队列，使用 `shm_mq`；注释限定它传递错误/通知协议消息，不应当作任意大型 tuple 流。

`LaunchParallelWorkers` 依据上下文准备情况注册并启动 worker，并记录实际启动数；并行 worker 入口附加 DSM、从 TOC 恢复状态并调用所指定函数。上下文销毁时要等待或处理 worker 退出，释放 DSM attach/segment 与本地 bookkeeping。跨进程共享的生命周期必须覆盖所有 worker 使用期，具体 worker 可用性还受系统资源与启动限制影响。

`CreateParallelContext` 要求已进入并行模式，将上下文放入顶层事务上下文，记录子事务归属、worker 数、库名和函数名，并初始化 `shm_toc` 空间估算器。此生命周期约束让错误恢复与子事务结束时能识别需要清理的上下文。

`InitializeParallelDSM` 汇总固定状态、错误队列和各子系统共享状态所需空间，包括用户/角色、时间戳、快照、事务状态、GUC、已加载库信息、会话 DSM 句柄及若干目录或同步状态。它先估算 chunk 与 key 数，再尝试 `dsm_create`；成功时将 TOC 建在 DSM 地址上，失败或无需 worker 时则使用 backend-private memory，且将 worker 数降为零。

共享对象通过稳定的键插入 `shm_toc`，消费者按键查找，不依赖分配顺序。固定结构保存 leader 进程信息和原子 WAL 末端等；非固定部分按各子系统序列化接口复制，不能直接跨进程传递函数指针，因此入口以库名和函数名表示。每个 worker 有独立错误消息队列，使用 `shm_mq`；注释限定它传递错误/通知协议消息，不应当作任意大型 tuple 流。

`LaunchParallelWorkers` 依据上下文准备情况注册并启动 worker，并记录实际启动数；并行 worker 入口附加 DSM、从 TOC 恢复状态并调用所指定函数。上下文销毁时要等待或处理 worker 退出，释放 DSM attach/segment 与本地 bookkeeping。跨进程共享的生命周期必须覆盖所有 worker 使用期，具体 worker 可用性还受系统资源与启动限制影响。

再补两点实现细节。其一，`ReinitializeParallelDSM` 与 `ReinitializeParallelWorkers` 允许同一份上下文被重新装配：重复使用同一次并行的 DSM，只改 worker 数量再启一轮。其二，`DestroyParallelContext` 会先把还在跑的 worker 等掉，再解除对 DSM 的映射与释放段 —— 顺序反了就容易出现「段没了、worker 还在写」的悬空访问。

另外，每个 `*Serialize*` 函数都有一个对应的 `Estimate*Space`，两者必须对得上：估算偏小会让序列化越界，偏大只是浪费一点共享内存。这种「先量尺寸再填」的成对接口，是这类一次分配、不可扩容的共享内存设计里的常态。

## 一次操作里数据怎么变


### 一次 `InitializeParallelDSM` 的两种结局

正常路径：估算完 `segsize = shm_toc_estimate(&pcxt->estimator)` 后，若 `nworkers > 0` 就 `dsm_create(segsize, DSM_CREATE_NULL_IF_MAXSEGMENTS)`；成功则 `shm_toc_create(PARALLEL_MAGIC, dsm_segment_address(pcxt->seg), segsize)`。然后 `shm_toc_allocate` 一块放 `FixedParallelState`，填好身份、时间、leader 的 PGPROC 与 PID，插到 `PARALLEL_KEY_FIXED`。接下来逐个 `*Estimate*Space` 出来的块：分配、序列化、插入键。最后建错误队列、写入口字符串。

降级路径：`pcxt->seg` 为 NULL，于是 `pcxt->nworkers = 0`、`pcxt->private_memory = MemoryContextAlloc(TopMemoryContext, segsize)`、`toc = shm_toc_create(PARALLEL_MAGIC, private_memory, segsize)`。也就是说 **TOC 结构不变、只是肉在私有内存里**，而且只做固定状态那一块。函数末尾 `pcxt->nworkers_to_launch = pcxt->nworkers`。

### 一次 `LaunchParallelWorkers`

若 `nworkers == 0 || nworkers_to_launch == 0` 直接返回；然后 `BecomeLockGroupLeader()`（leader 必须先是一个锁组的头，worker 才能加入）。填 `BackgroundWorker`：`bgw_flags = BGWORKER_SHMEM_ACCESS | BGWORKER_BACKEND_DATABASE_CONNECTION | BGWORKER_CLASS_PARALLEL`、`bgw_start_time = BgWorkerStart_ConsistentState`、`bgw_restart_time = BGW_NEVER_RESTART`、`bgw_main_arg = UInt32GetDatum(dsm_segment_handle(pcxt->seg))`、`bgw_notify_pid = MyProcPid`。循环 `RegisterDynamicBackgroundWorker`：成功就 `shm_mq_set_handle` 并 `nworkers_launched++`；一旦某个失败，置 `any_registrations_failed`，后面不再尝试登记，但对剩下的槽位仍要 `shm_mq_detach` 掉它们各自的错误队列（否则会等一个永远不会来的 worker）。

### 一次 `ParallelWorkerMain`

`dsm_attach(DatumGetUInt32(main_arg))` → `shm_toc_attach(PARALLEL_MAGIC, dsm_segment_address(seg))` → `shm_toc_lookup(toc, PARALLEL_KEY_FIXED, false)` 得 `FixedParallelState`。接着按 `ParallelWorkerNumber` 找到自己的那条错误队列，`shm_mq_set_sender`、`shm_mq_attach`、`pq_redirect_to_shm_mq` —— 从此这个 worker 的错误输出会流到 leader。然后 `BecomeLockGroupMember`（加入 leader 的锁组）、`SetParallelStartTimestamps`，再恢复库、GUC、快照、事务状态……最后按入口名找到函数并调用。### 谁先动、谁后动

初始化阶段的顺序有讲究。先给固定状态留够估算空间（它总得占地方），然后才可能根据「要不要 worker」决定其他块要不要估。判断里有一条容易被忽略：如果当前进程此刻不能处理中断，那就绝不能起 worker —— 因为 worker 发来的错误要由 leader 接，而 leader 连中断都不处理就会挂住。还有一种情况是拿不到会话级的共享段句柄，注释里说那样 worker 之间交换元组时行类型不兼容，所以也不起。

真正分配时，先看要不要 worker：要才尝试创建一段 DSM；创建失败并不报错，而是悄悄把 worker 数清零、改用私有内存建同样的目录。这样上层拿到的依然是一个能用的上下文 —— 只是没有 worker 会来。启动阶段也一样，登记 worker 失败不报错，只是记下成功了多少个；但失败后必须把剩下那些已建好的错误队列关掉，否则等它们附上来会永远等不到。

### 关掉之后的承诺

等待函数分两层：一层只保证「它们附上了错误队列」，另一层才保证「它们真的结束了」。只有前者通过，才敢说之前记下的启动数是可信的；因为进程可能在 fork 后还没附上就失败了，那时只知道「登记成功」是不够的。这也是注释里为什么反复提醒调用方：尽量先干自己的活，别急着等。

## 边界与常见误解


- 以为 `InitializeParallelDSM` 失败会报错：不会。三种情况都会把 worker 数悄悄置 0 —— 无法处理中断、没有 session DSM 句柄、`dsm_create` 失败。
- 以为 `nworkers` 就是实际启动数：它是上限；要看 `nworkers_launched`，而且这个数在没调 `WaitForParallelWorkersToAttach` 之前也未必可靠（可能启动失败）。
- 以为 `RegisterDynamicBackgroundWorker` 失败会抛错：只是让 `any_registrations_failed` 为真、剩余槽位不再登记。
- 以为 DSM 里的指针随处可用：只有主共享内存里的地址跨进程一样。DSM 里的状态必须序列化，入口传名字而不是函数指针。
- 以为错误队列可以传输元组：它只传 ErrorResponse / NoticeResponse / NotifyResponse 这类协议消息。
- 以为 worker 启动成功就一定能运行到底：`WaitForParallelWorkersToAttach` 只保证它们附上了队列；后续是否还在跑取决于它们收到的任务。
- 以为 leader 可以随时销毁上下文：要等 worker 退出（`WaitForParallelWorkersToFinish`），否则 DSM 被解除映射而 worker 还在读。
- 以为上下文可以跨子事务：`pcxt->subid` 记的是创建时的子事务号，`AtEOSubXact_Parallel` 按它找该清理的上下文。
- 以为 worker 与 leader 是各自独立的锁组：worker 必须 `BecomeLockGroupMember` 加入 leader 的组，否则会出现误检的死锁。
- 以为降级后整个目录就空了：固定状态和目录本身仍然在，而且照常可用；只是没有按 worker 计的那些块（错误队列、入口之外的序列化项）。

## 关键取舍


**源码事实：**`InitializeParallelDSM` 在三种情况下把 `pcxt->nworkers` 直接置 0 而不是报错：当前进程无法处理中断（`INTERRUPTS_CAN_BE_PROCESSED()` 为假）、拿不到 per-session DSM segment handle（`session_dsm_handle == DSM_HANDLE_INVALID`）、以及 `dsm_create` 返回 NULL（已达 `max_dynamic_shared_memory` 上限）。第三种情况下它把 `private_memory` 分配在 `TopMemoryContext` 并用 `shm_toc_create` 在这块进程私有内存上建同一个 TOC，于是**整个并行上下文的 TOC 结构不变，只是没有 worker 可启动**。**源码事实：**`LaunchParallelWorkers` 的注释明确要求调用方必须能容忍实际启动数少于请求数（worker 注册失败或 slot 不足时不报错，只记 `nworkers_launched`）。**架构推论：**DSM 加 TOC 以显式分块和键值定位换取跨进程共享与可扩展的状态组合，代价是空间预估、序列化与严格生命周期管理；若直接复制 leader 地址空间，普通进程模型下指针、锁与资源所有权都不可移植；若把所有状态塞进一个固定 C 结构，扩展新子系统就会造成结构耦合。这里选择「降级为 0 worker 但保留 TOC」而不是直接失败，是把「能否并行」降级成性能问题而非正确性问题；代价是上层必须自己判断`nworkers_launched == 0` 并继续按串行路径执行，否则会拿到一个没有 worker 的计划。

**源码事实：**`InitializeParallelDSM` 在三种情况下把 `pcxt->nworkers` 直接置 0 而不是报错：当前进程无法处理中断（`INTERRUPTS_CAN_BE_PROCESSED()` 为假）、拿不到 per-session DSM segment handle（`session_dsm_handle == DSM_HANDLE_INVALID`）、以及 `dsm_create` 返回 NULL（已达 `max_dynamic_shared_memory` 上限）。第三种情况下它把 `private_memory` 分配在 `TopMemoryContext` 并用 `shm_toc_create` 在这块进程私有内存上建同一个 TOC，于是**整个并行上下文的 TOC 结构不变，只是没有 worker 可启动**。**源码事实：**`LaunchParallelWorkers` 的注释明确要求调用方必须能容忍实际启动数少于请求数（worker 注册失败或 slot 不足时不报错，只记 `nworkers_launched`）。**架构推论：**DSM 加 TOC 以显式分块和键值定位换取跨进程共享与可扩展的状态组合，代价是空间预估、序列化与严格生命周期管理；若直接复制 leader 地址空间，普通进程模型下指针、锁与资源所有权都不可移植；若把所有状态塞进一个固定 C 结构，扩展新子系统就会造成结构耦合。这里选择「降级为 0 worker 但保留 TOC」而不是直接失败，是把「能否并行」降级成性能问题而非正确性问题；代价是上层必须自己判断 `nworkers_launched == 0` 并继续按串行路径执行，否则会拿到一个没有 worker 的计划。

- **入口用名字而不是函数指针**：跨进程地址不可依赖，代价是每次要查表或 dlopen。
- **错误走 shm_mq 而不是共享信号**：能带着完整的 ErrorResponse 字段，代价是每个 worker 要分 16KB 队列。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/access/transam/parallel.c` | `CreateParallelContext` | 建立事务作用域内的并行上下文 |
| `src/backend/access/transam/parallel.c` | `InitializeParallelDSM` | 估算、创建 DSM 并装配 TOC 状态块 |
| `src/backend/access/transam/parallel.c` | `LaunchParallelWorkers` | 请求启动 worker 并收集实际启动情况 |
| `src/backend/access/transam/parallel.c` | `DestroyParallelContext` | 协调上下文及共享资源回收 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/access/transam/parallel.c` | `CreateParallelContext` | 建立事务作用域内的并行上下文 |
| `src/backend/access/transam/parallel.c` | `InitializeParallelDSM` | 估算、创建 DSM 并装配 TOC 状态块 |
| `src/backend/access/transam/parallel.c` | `LaunchParallelWorkers` | 请求启动 worker 并收集实际启动情况 |
| `src/backend/access/transam/parallel.c` | `WaitForParallelWorkersToAttach` | 等 worker 附上错误队列 |
| `src/backend/access/transam/parallel.c` | `WaitForParallelWorkersToFinish` | 等全部 worker 结束 |
| `src/backend/access/transam/parallel.c` | `ParallelWorkerMain` | worker 入口：attach DSM、恢复状态、调入口 |
| `src/backend/access/transam/parallel.c` | `DestroyParallelContext` | 释放段与上下文 |
| `src/include/access/parallel.h` | `ParallelContext` | leader 侧的上下文结构 |

## 参考



- [PostgreSQL 官方文档：动态共享内存配置](https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-MAX-DYNAMIC-SHARED-MEMORY-TYPES)
- [PostgreSQL 官方文档：并行计划](https://www.postgresql.org/docs/current/how-parallel-query-works.html)

- [PostgreSQL 官方文档：并行查询](https://www.postgresql.org/docs/current/parallel-query.html)
- [PostgreSQL 官方文档：后台工作进程](https://www.postgresql.org/docs/current/bgworker.html)
- [PostgreSQL 源码：parallel.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/parallel.c)
- [PostgreSQL 源码：parallel.h](https://github.com/postgres/postgres/blob/master/src/include/access/parallel.h)

- [PostgreSQL 源码：parallel.c 的错误队列与入口查找](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/parallel.c)
- [PostgreSQL 官方文档：max_parallel_workers](https://www.postgresql.org/docs/current/runtime-config-resource.html)

## 与主核 / AI 的关系


DSM 是主核进程间共享状态的运行时基础，不代表共享内容具有持久性或自动同步语义。AI 解释时应将状态序列化、DSM/TOC 的存储、worker 启停与执行器结果合并分层，不要把本篇扩大为 Gather 执行语义。

这是一次典型的「状态打包＋按句柄接管」：发起方把一个进程内的上下文序列化成键值目录，执行者用一个句柄附上并取回。它提醒我们并行不是免费的：跨进程就没了共享地址，能传的只有字节；而一切降级（拿不到段、启动不了 worker）都必须由上层决定怎么退回串行。

