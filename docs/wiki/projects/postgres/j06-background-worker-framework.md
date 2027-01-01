---
project: postgres
feature: background-worker-framework
schema_version: 2
page_type: feature
refs:
  - path: src/backend/postmaster/bgworker.c
    symbols: [RegisterBackgroundWorker, RegisterDynamicBackgroundWorker, BackgroundWorkerMain, BackgroundWorkerStateChange]
---

# 后台 worker 框架

<figure class="wiki-viz" data-viz="postgres-j06-background-worker-framework" data-kind="flow-chart" data-title="后台 worker 框架"></figure>

## 一句话职责


后台 worker 框架提供一套受 postmaster 监管的常驻子进程机制：worker 把自己注册进共享内存槽位，postmaster 认领并 fork 它们，子进程再按需连接数据库并进入用户代码。

讲后台 worker 框架：静态与动态注册、共享内存的 BackgroundWorkerArray/Slot、generation 与内存屏障、postmaster 的认领与校验、启动与重启以及子进程侧初始化。

## 先讲个场景


数据库里有许多「不是用户会话、但要一直跑」的工作：并行查询要先拉起几个 worker 分头扫描；逻辑复制要有 apply worker 持续接收变更；autovacuum 要周期性清理旧行版本；还有并行校验和、分区同步等等。这些进程就是**后台 worker**。它们与普通后端的区别是：普通后端由客户端连接触发，连接结束进程也结束；而 worker 由 postmaster 拉起，它的运行由一份注册记录规定 —— 什么时候可以启动、崩溃后要不要重启、启动时执行哪个函数。

PostgreSQL 的后台 worker 框架（`bgworker.c`）把「注册 — 认领 — fork — 初始化 — 退出通知」这条生命周期做成了一套骨架。注册有两条路径：**静态注册**（`RegisterBackgroundWorker`）只在 postmaster 里、在加载 `shared_preload_libraries` 时、在共享内存初始化之前进行 —— 用于那些随实例启动就存在的扩展 worker；**动态注册**（`RegisterDynamicBackgroundWorker`）由普通后端在运行时发起，在共享内存里占一个槽位 —— 并行查询、逻辑复制、autovacuum worker 都走这条路。框架本身不管 worker 内部做什么（那是各模块的事），也不管 postmaster 的 fork 与信号框架（那是 postmaster 页）。

## 数据结构长什么样



### `BackgroundWorker` 描述符

一个 worker 的所有「注册信息」都在 `BackgroundWorker`（`postmaster/bgworker.h`）里：`bgw_name`（名字，用于显示）、`bgw_type`（类别名，同类 worker 共享一个类型）、`bgw_flags`（标志：`BGWORKER_SHMEM_ACCESS` 需要共享内存访问、`BGWORKER_BACKEND_DATABASE_CONNECTION` 需要数据库连接、`BGWORKER_CLASS_PARALLEL` 属于并行配额）、`bgw_start_time`（最早允许启动的 postmaster 状态：`BgWorkerStart_PostmasterStart`、`BgWorkerStart_ConsistentState`、`BgWorkerStart_RecoveryFinished`）、`bgw_restart_time`（崩溃后多久重启，`BGW_NEVER_RESTART` 或秒数）、`bgw_library_name` 与 `bgw_function_name`（入口函数所在的库与名字）、`bgw_main_arg`（一个 `Datum` 参数）、`bgw_extra`（一段固定长度的扩展数据）、`bgw_notify_pid`（当这个 worker 状态变化时通知哪个后端——它会收到 `SIGUSR1`）。

### 共享数组与 `BackgroundWorkerSlot`

共享内存里有 `BackgroundWorkerArray`：`total_slots`（等于 `max_worker_processes`）和一个变长数组 `slot[]`，每个 `BackgroundWorkerSlot` 有 `in_use`、`terminate`、`pid`（`InvalidPid` 未启动，0 表示已死）、`generation`（槽位每次被回收/复用就自增）以及内嵌的 `BackgroundWorker` 描述符。postmaster 自己还维护一个私有的 worker 链表（在共享内存建立之前静态注册的 worker 就在里面）。`BackgroundWorkerShmemInit` 负责在共享内存建立时把这些私有 worker 复制进共享数组并对应好槽位。`BackgroundWorkerHandle` 是调用方（如 `RegisterDynamicBackgroundWorker` 的调用者）拿到的一个句柄：里面记着 `slot` 与 `generation`，用来在之后查询这个 worker 是否仍是自己注册的那一个（`generation` 若变了说明槽位已被复用）。

### `BackgroundWorkerSlot` 与握手用的几样东西

`BackgroundWorkerSlot` 的 `generation` 是一个「代数」：每次一个槽位被回收或复用时它自增。这样调用方持有的 `BackgroundWorkerHandle`（里面就是 `slot` 指针与 `generation`）就能判断「我注册的那个 worker 是否还是当前占用这个槽位的那个」—— 如果 `generation` 变了，说明槽位已被回收给了别人。

另一个细节是 `terminate` 与 `pid` 的配合：调用方（或 postmaster）想终止一个 worker 时，把该槽的 `terminate` 设为真（对于已经启动的，postmaster 会 `kill(pid, SIGTERM)`；对于还没启动的，则把它当作已经死了来处理 —— 通知 `bgw_notify_pid`）。worker 自己要想「优雅退出」也会检查 `terminate` 标志（或某些情况下通过 `BackgroundWorkerUnblockSignals` 等接口让信号被处理）。`in_use` 为假表示槽位空闲；`pid == InvalidPid` 表示已注册但尚未被 postmaster 启动；`pid == 0` 表示该 worker 已经结束、槽位即将或已被回收。

### postmaster 私有的 worker 列表与几个辅助接口

在共享内存建立之前，postmaster 维护一个私有的 worker 列表（`BackgroundWorkerList`，`BackgroundWorker` 的 dlist 节点）：静态注册就是往这里加。`BackgroundWorkerShmemInit` 在共享内存建立时按顺序把它们复制到共享数组里，使私有列表的第 i 项对应共享数组的某个槽 —— 因此 postmaster 天然知道哪些槽是静态 worker 的（不需要像动态 worker 那样靠 `BackgroundWorkerStateChange` 去「发现」）。此后 postmaster 还维护一份自己的「已知 worker」记录（如 `rw->rw_worker`），记录每个已认领 worker 的 `BackgroundWorker` 描述、`rw_pid`、崩溃时间 `rw_crashed_at`、`rw_start_time`、是否正在重启等，用于 `maybe_start_bgworkers` 的调度。

提供给 worker 的辅助接口（`bgworker.h`）包括：`BackgroundWorkerInitializeConnection(dbname, username, flags)`（给需要数据库连接的 worker 建立到指定库/角色的连接，内部走 `InitPostgres` 的类似流程）、`BackgroundWorkerInitializeConnectionByOid`、`BackgroundWorkerUnblockSignals`/`BackgroundWorkerBlockSignals`（在需要不可中断的操作前后屏蔽/恢复信号）、`BackgroundWorkerCreateClientConnection`/`BackgroundWorkerReleaseClientConnection`（为需要与客户端来回通信的 worker 创建连接）、`BackgroundWorkerIsWorker`、以及 `GetBackgroundWorkerPid`/`BackgroundWorkerExists`（调用方通过 handle 查询某个 worker 的状态）。

## 机制是什么



这条框架服务的是「不是用户会话、但需要在实例内长期跑」的工作：并行查询的 worker、逻辑复制的 apply worker、autovacuum worker、分区同步 worker、校验和 worker。它们和普通后端的区别在于：普通后端由客户端连接驱动，生命周期与连接绑定；worker 由 postmaster 拉起，生命周期由注册记录和重启策略决定。

框架把「注册」拆成两条路径。**静态注册** `RegisterBackgroundWorker` 只能发生在 postmaster 进程里、必须在 `shared_preload_libraries` 加载期间、必须在共享内存初始化之前；它对应的是随实例启动就存在的 worker。**动态注册** `RegisterDynamicBackgroundWorker` 由普通后端在运行时发起，占用共享内存里的一个槽位；并行查询、逻辑复制 apply worker、autovacuum worker走的都是这条路径。

框架**不负责**：worker 内部做什么（那是 autovacuum、逻辑复制等各自的机制）、worker 的重启策略语义如何解释为具体行为、以及 postmaster 自身的 fork/信号框架（那是 j01 的范围）。它负责的是「注册—认领—fork—初始化—退出通知」这条生命周期的骨架，以及共享内存里槽位的分配、回收与并发安全。

这个框架的核心是「**一份共享内存里的注册表 + 一个 postmaster 的私有列表**」之间的同步。每个 worker 需要先在一张共享数组（`BackgroundWorkerArray`）里占到一个 `BackgroundWorkerSlot`：槽里有 `in_use`、`pid`、`generation`、`terminate` 和一份 `BackgroundWorker` 描述。普通后端（动态注册）或 postmaster（静态注册）把描述写进槽里；postmaster 在每个 `ServerLoop` 里都会调用 `BackgroundWorkerStateChange` 去「认领」新出现的槽、处理 `terminate` 请求、回收已经结束的槽。认领之后，postmaster 会在合适的时机（`maybe_start_bgworkers`，受 `bgw_start_time`、`bgw_restart_time`、资源与单次上限等约束）用 `StartBackgroundWorker` fork 一个子进程，子进程进入 `BackgroundWorkerMain`，做完初始化就调用描述符里指定的入口函数。所谓的 `generation` 是一个防「认错人」的机制：调用方拿着的 `BackgroundWorkerHandle` 里记着注册时的 `generation`，如果槽位之后被回收复用，`generation` 会变，调用方据此知道自己等待的 worker 已经不存在了。

### 与「普通后端」对比的一条：连接数据库的资格

普通后端在 `InitPostgres` 之后自然就拥有了数据库连接；后台 worker 则必须显式决定要不要连库（`bgw_flags` 里的 `BGWORKER_BACKEND_DATABASE_CONNECTION`），若需要就连在入口函数里自己调 `BackgroundWorkerInitializeConnection`。不连库的 worker 无法访问事务、表、SQL —— 它只能做一些与共享内存或操作系统相关的背景工作（例如检查点、归档、写日志等）。连库的 worker 在入口函数里连接某个数据库后，就拥有了事务系统、可以执行 SQL（有时甚至能跑用户查询），其行为受 `bgw_restart_time`、`bgw_start_time` 等约束。这个「是否连接数据库」的划分同样反映在信号处理上：连库的 worker 会处理 SIGINT（取消正在执行的查询）、SIGUSR1（procsignal，例如 `pg_cancel_backend` 之类需要发送的信号）等；不连库的则忽略它们。

## 怎么实现的


1. 共享内存里放的是 `BackgroundWorkerArray`：`total_slots` 等于 `max_worker_processes`，`slot[]` 是变长数组，每个元素是 `BackgroundWorkerSlot`，字段包括 `in_use`（槽位是否被占用）、`terminate`（是否要求终止）、`pid`（`InvalidPid` 表示还没启动，0 表示已死）、`generation`（槽位回收时自增，用来识别槽位是否被复用）以及内嵌的 `BackgroundWorker` 描述符。`BackgroundWorkerShmemInit` 把 postmaster 私有链表里的 worker 逐条拷进共享数组，保证私有链表与共享数组槽位一一对应；剩余槽位标记为未使用。
2. `BackgroundWorker` 描述符（`src/include/postmaster/bgworker.h`）的内容包括 `bgw_name`、`bgw_type`、`bgw_flags`、`bgw_start_time`（允许启动的最早 postmaster 状态）、`bgw_restart_time`（崩溃后重启等待秒数，`BGW_NEVER_RESTART` 表示不重启）、`bgw_library_name`、`bgw_function_name`、`bgw_main_arg`（一个 `Datum` 传参）、`bgw_extra`（固定长度扩展字段）和 `bgw_notify_pid`（状态变化时向谁发 SIGUSR1）。标志位里 `BGWORKER_SHMEM_ACCESS` 表示要连共享内存，`BGWORKER_BACKEND_DATABASE_CONNECTION` 表示需要数据库连接，`BGWORKER_CLASS_PARALLEL` 表示属于并行 worker 配额。
3. `RegisterBackgroundWorker`（静态）的前置检查很硬：`IsUnderPostmaster` 为假且 `IsPostmasterEnvironment` 为真时，说明处在 EXEC_BACKEND 或单用户模式，若正在加载 `shared_preload_libraries` 就直接静默返回，否则记 LOG 级错误说明「必须在 shared_preload_libraries 中注册」；`BackgroundWorkerData != NULL` 说明共享内存已初始化，此时 `elog(ERROR)` 拒绝。静态 worker 不允许设 `bgw_notify_pid`（只有动态 worker 能请求通知）。注册数受 `max_worker_processes` 限制，源码明确承认这个限制「过于严格」——不连共享内存的 worker 本来不必计入 `MAX_BACKENDS`。
4. `RegisterDynamicBackgroundWorker`（动态）先判断 `IsUnderPostmaster`，为假直接返回 false（postmaster 里不能再注册，单后端环境也没有第二个进程可起）。随后取 `BackgroundWorkerLock` 排他锁：若 worker 带 `BGWORKER_CLASS_PARALLEL` 且 `parallel_register_count - parallel_terminate_count` 已达 `max_parallel_workers`，释放锁并返回 false。然后扫描空槽位，`memcpy` 整个描述符、置 `slot->pid = InvalidPid`、`slot->generation++`、清 `terminate`；并行类还要 `parallel_register_count++`。关键次序是 `pg_write_barrier()` 之后才置 `slot->in_use = true`，保证 postmaster 不会先看到「已占用」再看到内容。
5. 释放锁后若成功，`SendPostmasterSignal(PMSIGNAL_BACKGROUND_WORKER_CHANGE)` 叫醒 postmaster；若调用方给了 `BackgroundWorkerHandle`，则把 `slot` 与 `generation` 填进去——`generation` 是用来识别「我等的那个 worker 的槽位是不是已经被别人复用了」的判据。
6. postmaster 收到信号后调 `BackgroundWorkerStateChange(allow_new_workers)`。源码开头就点明这里运行在 postmaster 里，「必须非常小心不假设共享内存内容是合理的，否则一个恶意后端就能搞垮 postmaster」。它先核对 `max_worker_processes` 与 `total_slots` 是否一致，不一致就记 LOG 并直接返回；随后逐槽 `pg_read_barrier()` 再读内容。
7. `BackgroundWorkerStateChange` 对已知 worker 只处理 `terminate` 标志：置位后如果进程已启动就 `kill(pid, SIGTERM)`，如果还没启动则调 `ReportBackgroundWorkerPID` 把它当成已死的上报。对未知 worker，若 `allow_new_workers` 为假就立刻 `slot->terminate = true`——源码解释这样是为了「确保任何等待该 worker 的进程都会被唤醒，尽管它永远不会真正运行」。已标终止的槽位直接回收：并行类 `parallel_terminate_count++`、`slot->pid = 0`、`pg_memory_barrier()` 后清 `in_use`，再给 `bgw_notify_pid` 发 SIGUSR1。
8. 新 worker 的登记同样谨慎：字符串用 `ascii_safe_strlcpy` 防御性拷贝，源码说明「如果共享内存被破坏，源数据可能连 NUL 结尾都没有」；`bgw_flags`、`bgw_start_time`、`bgw_restart_time` 直接赋值，源码注明这些即使被破坏也不会造成大碍，其余字段只被子进程看，崩了也连累不到 postmaster。`bgw_notify_pid` 要经 `PostmasterMarkPIDForWorkerNotify` 校验是活着的后端才保留。
9. postmaster 的启动调度在 `maybe_start_bgworkers`（`src/backend/postmaster/postmaster.c`）：跳过已在运行的；已标终止的直接注销；崩溃过的 worker 若 `bgw_restart_time == BGW_NEVER_RESTART` 就注销，否则要等距上次崩溃超过 `bgw_restart_time` 秒才重启。真正启动前用 `bgworker_should_start_now` 判断 postmaster 当前状态是否满足 `bgw_start_time`（`BgWorkerStart_PostmasterStart`、`BgWorkerStart_ConsistentState`、`BgWorkerStart_RecoveryFinished` 分别对应不同阶段）。单次调用最多启动 `MAX_BGWORKERS_TO_LAUNCH` 个，超出就置 `StartWorkerNeeded`，让 `ServerLoop` 立刻再调一次。
10. `StartBackgroundWorker` 先 `AssignPostmasterChildSlot(B_BG_WORKER)` 预留子进程槽位，失败时按「worker 崩溃」处理并记 `rw_crashed_at`，源码解释这样稍后重试不会立刻再撞上同样的资源耗尽；随后 `postmaster_child_launch` fork 子进程，把 `BackgroundWorker` 结构作为启动数据传过去，成功后把 PID 写回 `rw->rw_pid` 并调 `ReportBackgroundWorkerPID` 写进共享槽位、通知 `bgw_notify_pid`。
11. 子进程侧 `BackgroundWorkerMain` 把启动数据拷进自己的 `BackgroundWorker`（分配在 `TopMemoryContext`），删掉继承来的 `PostmasterContext`，设置 `MyBgworkerEntry` 与 `init_ps_display`。信号处理按标志分岔：带 `BGWORKER_BACKEND_DATABASE_CONNECTION` 的 worker 装上 SIGINT（取消当前动作）、SIGUSR1（procsignal）、SIGFPE（浮点异常）处理器，不带的把这三个信号全部忽略；SIGTERM 用 `die`，SIGHUP/SIGPIPE/SIGUSR2 忽略，`InitializeTimeouts()` 建立 SIGALRM 处理器。
12. `BackgroundWorkerMain` 用 `sigsetjmp` 而不是 `PG_TRY` 建立错误处理点：出错时手工清 `error_context_stack`、`HOLD_INTERRUPTS`、`BackgroundWorkerUnblockSignals`、调 `EmitErrorReport` 上报，然后 `proc_exit(1)`。正常路径上先 `InitProcess()` 建立共享内存里的 `PGPROC`（在此之前不能用 LWLocks 和共享内存），再 `BaseInit()`，然后用 `LookupBackgroundWorkerFunction` 找入口：库名是 `postgres` 就在 `InternalBGWorkers[]` 表里查（并行 worker、apply worker、表同步 worker 等），否则用 `load_external_function` 从外部扩展动态加载。
13. 关键设计：worker **不**在启动时调 `InitPostgres`——源码说「对 worker 而言我们还不知道要连哪个数据库，所以要等用户代码通过 `BackgroundWorkerInitializeConnection` 来做」。该函数会检查 `bgw_flags` 里必须有 `BGWORKER_BACKEND_DATABASE_CONNECTION`，否则以 FATAL 结束；连上之后 `SetProcessingMode(NormalProcessing)` 才算进入正常处理模式。

实现里对**并发安全**非常讲究，因为共享数组同时被后端起（注册）、postmaster 读（认领/终止/回收）。几个关键手法：注册时先 `memcpy` 描述符、设 `pid = InvalidPid`、`generation++`，做 `pg_write_barrier()`，**最后**才把 `in_use` 置真 —— 这样 postmaster 只要看到 `in_use` 为真，就能确定描述符已经写完。postmaster 侧则先 `pg_read_barrier()` 再读槽内容。回收时把 `pid` 置 0，做 `pg_memory_barrier()`，再清 `in_use`。`BackgroundWorkerStateChange` 里对未知 worker 的字符串用 `ascii_safe_strlcpy` 做防御性拷贝（即使共享内存被破坏、字符串没有 NUL 结尾也不会越界），只把 `bgw_notify_pid` 经 `PostmasterMarkPIDForWorkerNotify` 校验为活着的后端才保留 —— 这是「postmaster 不能被共享内存的损坏内容搞垮」的防御。并行 worker 的配额用 `parallel_register_count` 与 `parallel_terminate_count` 的差来计数。

## 一次操作里数据怎么变


以「并行查询运行时向后端注册一个并行 worker」为例。

并行查询的 leader 进程（一个普通后端）在需要额外 worker 时，会填好一个 `BackgroundWorker` 描述符（`bgw_main` 是一个 worker 入口函数，`bgw_flags` 包含 `BGWORKER_SHMEM_ACCESS | BGWORKER_BACKEND_DATABASE_CONNECTION | BGWORKER_CLASS_PARALLEL`，`bgw_start_time = BgWorkerStart_ConsistentState`、`bgw_restart_time = BGW_NEVER_RESTART`、`bgw_notify_pid = 自己的 PID`），然后调用 `RegisterDynamicBackgroundWorker`。它先确认自己在 `postmaster` 下（`IsUnderPostmaster` 为真）；取 `BackgroundWorkerLock` 排他锁；检查并行配额（`parallel_register_count - parallel_terminate_count < max_parallel_workers`）；然后扫描共享数组找一个 `in_use` 为假的槽，把整个描述符 `memcpy` 进去，置 `pid = InvalidPid`、`generation++`、清 `terminate`，做 `pg_write_barrier()`，最后才把 `in_use = true`。释放锁后它发信号 `PMSIGNAL_BACKGROUND_WORKER_CHANGE` 叫醒 postmaster。

postmaster 在 `ServerLoop` 中处理这个 pmsignal（在 `BackgroundWorkerStateChange` 里）：它先校验 `max_worker_processes` 与 `total_slots` 一致，然后逐槽读（`pg_read_barrier()`）发现一个新占用的槽（`in_use = true` 且描述符与 postmaster 已知的列表不匹配），确认 `allow_new_workers` 为真后把这个 worker 登记进它的私有列表（做防御性拷贝、校验 `bgw_notify_pid` 是活着后端）。接着在 `maybe_start_bgworkers` 里，因为 `pmState` 满足 `bgw_start_time`、且 `bgw_restart_time = BGW_NEVER_RESTART` 对首次启动无影响，它调用 `StartBackgroundWorker`：先 `AssignPostmasterChildSlot(B_BG_WORKER)` 预留一个子进程槽位（若资源耗尽，按 worker 崩溃处理并记 `rw_crashed_at`），再 `postmaster_child_launch` fork 一个子进程，把 `BackgroundWorker` 结构作为启动数据传进去。成功后把 PID 写进共享槽位（`ReportBackgroundWorkerPID`），若 `bgw_notify_pid` 有效就给它发 `SIGUSR1` 通知「你的 worker 已启动」。

子进程进入 `BackgroundWorkerMain`：它把启动数据拷进自己的 `BackgroundWorker`（分配在 `TopMemoryContext`），删掉继承来的 `PostmasterContext`，设置 `MyBgworkerEntry` 和进程标题，按 `bgw_flags` 安装信号处理（有数据库连接的 worker 会处理 SIGINT 等，没有的则忽略），调用 `InitializeTimeouts()`，最后调用描述符指定的入口函数（`bgw_main`）开始干活。

### 再看一种情况：autovacuum worker 的注册与退出

autovacuum worker 是典型走动态注册的机制之一：autovacuum launcher 决定为某个数据库启动一个 worker 时，会填一个 `BackgroundWorker` 描述（入口函数 `AutoVacWorkerMain`、`bgw_flags` 包含 `BGWORKER_SHMEM_ACCESS | BGWORKER_BACKEND_DATABASE_CONNECTION`、`bgw_start_time = BgWorkerStart_ConsistentState`、`bgw_restart_time = BGW_NEVER_RESTART`、`bgw_notify_pid = launcher 的 PID`）；注册成功后它用 `BackgroundWorkerHandle` 记住这个 worker，并在 worker 完成（或因故退出、被终止）时由 postmaster 通过 `bgw_notify_pid` 的 `SIGUSR1` 通知 launcher，后者再决定下一个。worker 结束时，postmaster 的 `process_pm_child_exit` 会发现它退出了（回收 `PMChild` 槽），同时共享数组里的槽位会在 `BackgroundWorkerStateChange` 里被标终止或由 `BackgroundWorkerStateChange`/`ForgetBackgroundWorker` 之类回收 —— 这样 launcher 下次扫描时看到该槽可用（generation 变了），可以再注册新的 worker。

## 边界与常见误解


- **误解：任何后端都能静态注册后台 worker。** 不是。`RegisterBackgroundWorker` 只能在 postmaster 进程里、在加载 `shared_preload_libraries` 期间、且在共享内存初始化之前调用；否则会被记录日志或 `elog(ERROR)` 拒绝。
- **误解：动态注册返回成功就意味着 worker 已经启动。** 注册只是占了一个槽、置 `in_use` 并叫醒 postmaster。真正的 fork 发生在 postmaster 的 `maybe_start_bgworkers` 里，而且还要满足启动时机（`bgw_start_time` 对应的 pmState）、配额、以及资源可用（child slot 等）。
- **误解：postmaster 信任共享内存里的 worker 描述。** 恰恰相反，源码在 `BackgroundWorkerStateChange` 开头就强调它必须「不假设共享内存内容是合理的」，因为一个恶意后端可能破坏它。postmaster 对字符串做防御性拷贝（`ascii_safe_strlcpy`），校验数组长度，校验 notify pid 是否存活，并做内存屏障。
- **误解：worker 崩溃后一定会被重启。** 取决于 `bgw_restart_time`：如果是 `BGW_NEVER_RESTART` 就不再重启；否则要等距上次崩溃超过该秒数、且启动时机满足，才会重启。另外单次只启动最多 `MAX_BGWORKERS_TO_LAUNCH` 个，其余的下一轮再起。
- **误解：不连数据库的 worker 也能被取消（收到 SIGINT）。** 它会把 SIGINT、SIGUSR1、SIGFPE 等信号全部忽略 —— 因为它没有事务/查询概念，这些信号对它没有意义。
- **误解：并行 worker 不占用 `max_worker_processes` 的配额。** 它们既占共享数组的槽位，也另有 `max_parallel_workers` 的配额限制（`BGWORKER_CLASS_PARALLEL` 的注册与终止计数）。
- **边界**：框架负责注册、认领、fork、初始化、退出通知以及共享槽位的分配回收与并发安全。worker 内部做什么、重启策略的具体语义、postmaster 自身的 fork/信号框架，都不在本页。

## 关键取舍

- 源码事实：静态注册被限制在 postmaster 进程、共享内存初始化之前，源码承认在 EXEC_BACKEND/单用户模式下「处理有点随意，但出于历史原因我们容忍」。架构推论：把静态 worker 的生命周期锚定在实例启动期，换取 postmaster 私有链表与共享内存槽位的一一对应（`BackgroundWorkerShmemInit` 的注释明确写了这个对应关系）；替代方案（允许运行时追加静态 worker）会让两份列表失去对应，postmaster 认领槽位时无从判断某个槽位对应谁。
- 源码事实：并行 worker 的配额用两个无锁计数器实现——`parallel_register_count` 由后端在 `BackgroundWorkerLock` 下修改，`parallel_terminate_count` 只由 postmaster 修改；源码明说「postmaster 不能取锁，内存屏障也保证不了任何有用的事」，因此计数视图可能略陈旧。架构推论：接受计数的近似性，换取 postmaster 永不阻塞；替代方案（postmaster 取 `BackgroundWorkerLock`）会让 postmaster 有被拖死的风险。
- 源码事实：postmaster 侧对共享内存内容做防御性处理——字符串用 `ascii_safe_strlcpy`，固定字段直接赋值并注明「即使损坏也不会有大碍」。架构推论：放弃「共享内存必然可信」的假设，换取一个后端的恶意写入不能搞垮 postmaster；代价是每轮认领都要额外拷贝字符串。
- 源码事实：动态注册失败返回 false 而不是报错。真实 caller 是并行查询的 worker 启动路径（`src/backend/access/transam/parallel.c` 中调用 `RegisterDynamicBackgroundWorker`），该处的注释写明「调用方必须能容忍启动的 worker 少于预期，所以注册失败不需要报错；反正注册成功也不保证 worker 真能启动并初始化成功」。架构推论：把「配额不足」降级为「少几个 worker」而不是失败，换取并行查询在资源紧张时仍能跑；一旦某次注册失败，后续注册也大概率失败，代码置 `any_registrations_failed` 直接跳过剩余注册，同时必须把已分配的 error queue 拆掉，否则会等一个永远不会启动的 worker。
- 源码事实：`maybe_start_bgworkers` 单次最多启动 `MAX_BGWORKERS_TO_LAUNCH` 个，源码注释说明是为了「避免消耗 postmaster 太多注意力」，超出就置 `StartWorkerNeeded` 让 `ServerLoop` 马上再调。架构推论：放弃一次拉起全部待启动 worker，换取 postmaster 主循环对信号与子进程退出的及时响应；代价是需要多转一圈。
- 源码事实：崩溃过的 worker 要等 `bgw_restart_time` 秒才重启，`BGW_NEVER_RESTART` 则直接注销。架构推论：放弃崩溃后立刻重启，换取「崩溃—重启」循环不会打爆机器；替代方案（立即重启）在 worker 有系统性缺陷时会把 CPU 和日志刷满。
- 源码事实：静态 worker 的注册数受 `max_worker_processes` 限制，源码自评这个限制「过于严格」，理由是不连共享内存的 worker 不该计入 `MAX_BACKENDS` 限制。架构推论：用统一的槽位上限简化配额管理，接受少量浪费；替代方案（按是否连共享内存分设两套配额）会让槽位分配与并行 worker 计数两套逻辑交织。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/postmaster/bgworker.c` | `RegisterBackgroundWorker` | 静态注册入口：校验只能在 postmaster 的 `shared_preload_libraries` 阶段注册、拒绝 shmem 初始化后注册、拒绝静态 worker 设 `bgw_notify_pid`、受 `max_worker_processes` 限制，最后把记录压入 postmaster 私有链表。 |
| `src/backend/postmaster/bgworker.c` | `RegisterDynamicBackgroundWorker` | 动态注册入口：拒绝在 postmaster 中调用、在 `BackgroundWorkerLock` 排他锁下检查并行 worker 配额、扫描空槽位填入描述符并自增 `generation`、用写屏障保证 postmaster 看到一致内容，随后发 `PMSIGNAL_BACKGROUND_WORKER_CHANGE` 通知 postmaster。 |
| `src/backend/postmaster/bgworker.c` | `BackgroundWorkerMain` | worker 子进程入口：接管启动数据、按标志配置信号处理、用 `sigsetjmp` 建立错误上报点、`InitProcess`/`BaseInit` 初始化、查表或动态加载找到入口函数并调用；不自行连库，等用户代码调 `BackgroundWorkerInitializeConnection`。 |
| `src/backend/postmaster/bgworker.c` | `BackgroundWorkerStateChange` | postmaster 侧认领逻辑：核对槽位总数一致性、按读屏障逐槽扫描、只对已知 worker 处理终止标志、对未知 worker 按 `allow_new_workers` 决定拒绝或登记、用防御性字符串拷贝防止共享内存损坏危及 postmaster，并管理 `notify_pid` 的 SIGUSR1 通知。 |

- `src/backend/postmaster/bgworker.c`：`RegisterBackgroundWorker`、`RegisterDynamicBackgroundWorker`、`BackgroundWorkerShmemInit`、`BackgroundWorkerStateChange`、`BackgroundWorkerMain`、`bgworker_should_start_now`、`ReportBackgroundWorkerPID`、`BackgroundWorkerReady`。
- `src/include/postmaster/bgworker.h`：`BackgroundWorker`、`BackgroundWorkerHandle`、标志与启动时机枚举、`BackgroundWorkerInitializeConnection` 等接口。
- `src/backend/postmaster/postmaster.c`：`maybe_start_bgworkers`、`StartBackgroundWorker`、`postmaster_child_launch`。
- `src/backend/postmaster/bgworker_internals.h`：`BackgroundWorkerSlot`、`BackgroundWorkerArray`。

## 与主核 / AI 的关系


主核 `engine/db` 是单进程多线程结构，没有 postmaster、没有 fork 出来的常驻子进程，也没有「注册—认领—fork—通知」这条链路，因此本机制在主核里没有直接对应物。可借鉴的是两点：一是把「谁在运行、谁已死、槽位是否被复用」编码进共享内存槽位并用 `generation` 识别复用；二是 worker 子进程不预知要连的库，把连接时机交给 worker 自己的代码决定。若主核将来需要常驻后台任务（校验和、物化视图刷新），更接近的对应物是线程池的常驻线程加任务队列，而不是本套 fork 机制；不要把 `BackgroundWorker` 描述符的字段布局、`bgw_start_time` 的状态机或 SIGUSR1 通知协议当作主核已有的抽象。

后台 worker 框架是「插拔式后台任务」的基础：扩展（如并行查询的各个 worker、逻辑复制、autovacuum 的多个 worker）只需填一份描述符、在需要时动态注册即可获得一个独立的进程。这套「共享槽位 + postmaster 监督 + 代际号 + 内存屏障」的设计，也是在多进程共享内存环境里安全地做「动态任务注册」的范例：写者先写内容后置标志，读者先读标志后读内容，并且 postmaster 永远假设共享内存可能被破坏。对任何需要在运行时动态创建受管子进程的系统都有借鉴意义。

## 参考


- [PostgreSQL 文档：后台工作者](https://www.postgresql.org/docs/current/bgworker.html) —— 说明后台工作者的注册方式、标志位语义与重启参数，对应本页的静态与动态两条注册路径。
- [PostgreSQL 文档：配置参数 max_worker_processes](https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-MAX-WORKER-PROCESSES) —— 说明 worker 槽位总数与并行 worker 配额的配置来源。
- [PostgreSQL 官方源码：后台 worker 框架实现](https://github.com/postgres/postgres/blob/master/src/backend/postmaster/bgworker.c) —— 支撑共享内存槽位结构、注册前置条件与 postmaster 认领逻辑的事实。

- [PostgreSQL 源码：bgworker.c](https://github.com/postgres/postgres/blob/master/src/backend/postmaster/bgworker.c)
- [PostgreSQL 文档：后台工作进程](https://www.postgresql.org/docs/current/bgworker.html)
- [PostgreSQL 源码：bgworker.h](https://github.com/postgres/postgres/blob/master/src/include/postmaster/bgworker.h)

