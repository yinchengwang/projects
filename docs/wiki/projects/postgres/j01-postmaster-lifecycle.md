---
project: postgres
feature: postmaster-lifecycle
page_type: feature
schema_version: 2
refs:
  - path: src/backend/postmaster/postmaster.c
    symbols: [PostmasterMain, ServerLoop, StartChildProcess, PostmasterStateMachine]
---

# postmaster 与子进程管理

<figure class="wiki-viz" data-viz="postgres-j01-postmaster-lifecycle" data-kind="flow-chart" data-title="postmaster 与子进程管理"></figure>

## 一句话职责


postmaster 是服务端唯一长期存活的父进程：它完成进程级别的启动、监听客户端连接、按需 fork 各类子进程，并在崩溃或关停时把「哪些子进程应存在」重新调度回一致状态。

讲 postmaster 的启动、ServerLoop 事件循环、子进程的分配/fork/监控/崩溃处理，以及控制关停与崩溃重启的 PostmasterStateMachine。

## 先讲个场景


启动 PostgreSQL 时，你敲下 `pg_ctl start`（或 `postgres`）之后实际发生的事：一个进程先建立共享内存、打开监听端口，然后 fork 出若干个「辅助进程」（checkpointer、bgwriter、walwriter、logger、archiver、autovacuum launcher……）；每当有客户端连进来，它就再 fork 一个「后端进程」专门处理这个连接。这个「母体」进程就是 **postmaster**。它自己不执行任何 SQL、不读任何事务数据 —— 它全部的职责是**进程管理**：启动、监听、拉起子进程、监控子进程的生死、在关停时按顺序让它们退出、在某个子进程异常崩溃时把整个集簇重启。

这个职责听起来简单，实际却相当微妙。postmaster 要同时处理很多事件：监听 socket 上有新连接、某个子进程退出了、收到了 SIGHUP（重载配置）、SIGTERM（关停）或 SIGQUIT（立即关停）；还要维护一个「数据库正处于什么阶段」的状态（正常运行？恢复中？热备？正在关停？等）。PostgreSQL 的设计把这两件事**分开**：`ServerLoop` 负责**事件驱动**（把发生的事收下来、置标志），`PostmasterStateMachine` 负责**状态驱动**（按当前状态决定该启动谁、该向谁发什么信号、何时退出）；两者在每次循环里交替执行。本页讲的就是 postmaster 的启动、事件循环、拉起与监控子进程、以及关停/崩溃重启的状态机。单个会话如何解析启动包并执行 SQL（后端协议页）、bgworker 的注册与重启策略（bgworker 页）、checkpoint 与恢复算法都是别的页。

## 数据结构长什么样



### `PMChild` 与 `ActiveChildList`

postmaster 在共享内存里维护一张子进程表：`ActiveChildList` 是一个数组（或链表）的实现，每个 `PMChild` 记录了这个子进程的信息 —— 它占用哪个 child slot（`child_slot`）、进程号 `pid`、进程类型 `bkend_type`（`BackendType`：`B_BACKEND`、`B_CHECKPOINTER`、`B_BG_WRITER`、`B_WAL_WRITER`、`B_AUTOVAC_LAUNCHER`、`B_ARCHIVER`、`B_STARTUP`、`B_LOGGER`、`B_IO_WORKER` 等）。child slot 的数量在启动时按 `max_connections` 与各类辅助进程的需求算出来（`InitPostmasterChildSlots`）。子进程启动时先 `AssignPostmasterChildSlot(type)` 抢占一个 slot，退出时释放；slot 耗尽时不同调用者的行为不同（后端连接会降级为 dead-end）。

### `pmState`：状态机的状态

`pmState` 是一个枚举，描述 postmaster 当前所处的阶段：`PM_INIT`、`PM_STARTUP`、`PM_RECOVERY`、`PM_HOT_STANDBY`、`PM_RUN`、`PM_STOP_BACKENDS`、`PM_WAIT_BACKENDS`、`PM_WAIT_XLOG_SHUTDOWN`、`PM_WAIT_XLOG_ARCHIVAL`、`PM_WAIT_IO_WORKERS`、`PM_WAIT_CHECKPOINTER`、`PM_WAIT_DEAD_END`、`PM_NO_CHILDREN` 等。配合它的还有一组全局标志：`FatalError`（是否发生了崩溃）、`Shutdown`（请求的关停级别：`NoShutdown`/`SmartShutdown`/`FastShutdown`/`ImmediateShutdown`）、`connsAllowed`（当前是否接受新连接）、`StartupStatus`（`STARTUP_RUNNING`/`STARTUP_CRASHED` 等）、`pending_pm_child_exit`、`pending_pm_shutdown_request`、`pending_pm_reload_request`、`pending_pm_pmsignal` 等「待办」标志。信号处理函数只是把这些标志置位，实际处理由状态机/循环做。

### `PMChild`、child slot 与 `BackendType`

`PMChild` 是 postmaster 用来描述一个子进程的共享结构：它有 `child_slot`（槽号，在数组中的下标）、`pid`、`bkend_type`（`BackendType` 枚举：`B_BACKEND`、`B_CHECKPOINTER`、`B_BG_WRITER`、`B_WAL_WRITER`、`B_AUTOVAC_LAUNCHER`、`B_AUTOVAC_WORKER`、`B_ARCHIVER`、`B_STARTUP`、`B_LOGGER`、`B_IO_WORKER`、`B_WAL_SENDER` 等）以及一些标志（如是否已启动、是否在做紧急终止）。`child_slots` 数组大小在启动时由 `InitPostmasterChildSlots` 按 `MaxBackends` 与各类辅助进程数量算出。一个 slot 从 `AssignPostmasterChildSlot` 被占用，到子进程退出并被回收时释放。`ActiveChildList`（一个 `dlist`）则是在运行中收集的「当前活着的子进程」的 `PMChild` 指针，供遍历发信号、计数、判断何时可以进入下一状态。

### 状态变量与待办标志

除了 `pmState` 与几个全局变量（`FatalError`、`Shutdown`、`connsAllowed`、`StartupStatus`、`promote_triggered`），postmaster 还维护一组由信号处理设置的标志位：`pending_pm_shutdown_request`、`pending_pm_reload_request`、`pending_pm_child_exit`、`pending_pm_pmsignal` 等（按版本可能是位掩码或布尔）。信号处理函数只做 `pending_... = true; SetLatch(MyLatch)`，真正的处理都在 `ServerLoop`/`process_pm_*` 里。此外 `postmaster_alive_fds`（一对 pipe）用于检测 postmaster 死亡（子进程通过它感知 postmaster 是否还活着）；`pmState` 之外还有 `StartupStatus`（`STARTUP_RUNNING`/`STARTUP_CRASHED`/`STARTUP_NOT_RUNNING`，表示 startup 进程处于什么阶段），以及 `ShutdownRequestPending` 之类的辅助量。

### `WaitEventSet`、latch 与超时

`ServerLoop` 的「等」是用一个 `WaitEventSet` 做的：它初始包含三样东西 —— postmaster 自己的 `MyLatch`（一个进程内的 latch，任何进程（比如信号处理或后端）可以通过写它的管道或置位来唤醒 postmaster）、监听 socket（可读表示有新连接要 accept），以及子进程死亡通知所用的机制（或通过 `SIGCHLD` 的 latch 唤醒）。`WaitEventSetWait` 返回本次唤醒了哪些事件，`ServerLoop` 再逐一处理。`DetermineSleepTime` 计算超时：如果有一些定时的事情要做（例如 `checkpointer` 相关的超时、或者某个子进程的启动期限），就返回一个较短的超时；否则返回较长的超时等待事件。每次循环结束前，各种「待办标志」（`pending_pm_child_exit`、`pending_pm_shutdown_request`、`pending_pm_reload_request`、`pending_pm_pmsignal`）都会被无条件检查 —— 因为信号可能在进入等待前已经到达。

### `PMSIGNAL`：子进程给 postmaster 的异步通知

除了信号，子进程还可以通过 `PMSIGNAL` 一类的共享标志/函数把它想告诉 postmaster 的事记下来，例如 `PMSIGNAL_BEGIN_HOT_STANDBY`（启动进程告知已进入热备，可以接受只读连接了）、`PMSIGNAL_RECOVERY_STARTED`、`PMSIGNAL_RECOVERY_CONSISTENT`、`PMSIGNAL_PASSWORD_CHANGE`、`PMSIGNAL_WAKEN_ARCHIVER`（请求唤醒 archiver 检查有没有待归档的 WAL）、`PMSIGNAL_XLOG_IS_SHUTDOWN` 等。`process_pm_pmsignal` 读出并清掉这些标志，然后做对应的处理（例如把 `pmState` 推进到 `PM_HOT_STANDBY`、唤醒 archiver、推进关停状态）。这些通知机制让子进程可以在不直接操作 postmaster 内存的前提下，把「需要它采取的动作」传过去。

## 机制是什么


`PostmasterMain` 建立 clonable 的进程环境（数据目录锁、监听 socket、共享内存、信号处理），随后把控制权交给 `ServerLoop` 的事件循环。它自己**不执行任何 SQL、不读任何事务数据**：所有实际工作由子进程承担，postmaster 只维护一张 `ActiveChildList`（每项一个 `PMChild`，记录 child slot、PID 与 `BackendType`）并统计数据目录锁文件状态。

postmaster 的两条核心职责是分离的：`ServerLoop` 负责**事件驱动**（监听 socket 可读、子进程退出、pmsignal、关停/重载请求），`PostmasterStateMachine` 负责**状态驱动**（在 `pmState` 之间推进，按当前状态决定该启动谁、该向谁发什么信号、何时退出或重新初始化）。二者在每次循环里交替执行：任何可能改变子进程集合或关停进度的事件都只置标志，再由状态机统一推进，避免在信号处理上下文里做 fork 或复杂判定。

本页只讲进程级生命周期与调度，不讲单个会话如何解析启动包与执行查询（后端协议页）、不讲 bgworker 的注册/重启策略细节（bgworker 页）、也不讲 checkpoint 与恢复算法（各自页面）。子进程自身退出时的资源清理语义属于子进程侧，postmaster 只依据退出状态做决策。

postmaster 的核心思想是「事件收集」与「决策推进」分离。`ServerLoop` 是一个事件循环：它用 `WaitEventSetWait` 等待 latch 与监听 socket（带超时），醒来后处理那些「待办标志」（关停请求、重载请求、子进程退出、pmsignal），再接受新连接并 fork 后端，最后调用 `LaunchMissingBackgroundProcesses` 按当前状态补齐缺失的后台进程。`PostmasterStateMachine` 则是另一段独立的逻辑：它只看 `pmState` 和那些标志，据此决定下一步 —— 是否需要向某类子进程发信号、是否需要等它们退出、是否可以进入下一个状态、是否该退出或重启。这两件事分开的好处是：信号处理只需要把事件记成一个标志（不 fork、不做复杂判断），而所有「由于某个事件而需要改变进程状态」的决策都集中在一个地方，按状态机的方式逐步推进。还有一个要点是：postmaster **不执行 SQL、不读事务数据**，它只维护子进程表（`ActiveChildList`）和数据目录锁等「进程级」的东西。

## 怎么实现的


1. `PostmasterMain` 先设置最严格的 umask、建立 `PostmasterContext`（可被子进程复用的分配区）、安装 postmaster 专用信号处理（SIGHUP/SIGINT/SIGQUIT/SIGTERM/SIGUSR1/SIGCHLD 等）并解除信号阻塞，然后解析 `-D`、`-B`、`-c name=value` 等命令行选项、`SelectConfigFiles` 读配置。`-C guc` 在合适的时机打印配置值后直接退出。
2. 启动序列按依赖顺序推进：`process_shared_preload_libraries` 让扩展先注册 GUC 与 shmem 需求，`InitializeMaxBackends` + `InitPostmasterChildSlots` 计算并分配 child slot 数组，`InitializeFastPathLocks`，再 `process_shmem_requests`、`ShmemCallRequestCallbacks`、`InitializeShmemGUCs`、`InitializeWalConsistencyChecking`，最后 `CreateSharedMemoryAndSemaphores`；接着 `set_max_safe_fds`、`InitPostmasterDeathWatchHandle`，并建立监听 socket。
3. 进入服务前先 `UpdatePMState(PM_STARTUP)`、`maybe_start_io_workers()`，然后并行启动 checkpointer 与 bgwriter（它们能在恢复期协助），再启动 `B_STARTUP`（启动/恢复进程）并置 `StartupStatus = STARTUP_RUNNING`；`maybe_start_bgworkers()` 处理此刻已到启动时刻的 worker，之后进入 `ServerLoop`。若 `ServerLoop` 意外返回则 `ExitPostmaster`。
4. `ServerLoop` 用 `WaitEventSetWait` 等 latch 与监听 socket，`DetermineSleepTime` 决定超时。每次唤醒后：无条件处理 `pending_pm_shutdown_request`、`pending_pm_reload_request`、`pending_pm_child_exit`、`pending_pm_pmsignal`（即使没看到 latch 也处理，保证关停/重载不被事件顺序拖延）；对 `WL_SOCKET_ACCEPT` 调 `AcceptConnection` 与 `BackendStartup`，并在父进程中关闭已交给子进程的 socket。
5. 事件处理之后调用 `LaunchMissingBackgroundProcesses`：按 `pmState` 补齐当前状态应存在的进程——syslogger、io workers、PM_RUN/PM_RECOVERY/PM_HOT_STANDBY/PM_STARTUP 下的 checkpointer 与 bgwriter、PM_RUN 下的 walwriter、autovac launcher（受 `AutoVacuumingActive`/二进制升级抑制）、archiver（受 `XLogArchivingActive`/`XLogArchivingAlways` 与 `PgArchCanRestart` 约束），必要时才 fork，避免每次都创建。
6. `StartChildProcess` 是所有辅助进程的统一 fork 入口：先 `AssignPostmasterChildSlot(type)` 抢占 child slot（失败时按类型区分日志，autovac worker 属正常资源上限），再 `postmaster_child_launch` 实际 fork/exec；fork 失败要释放 slot 并记日志，且**仅当类型是 `B_STARTUP` 时视为致命**（`ExitPostmaster(1)`），其它辅助进程失败只是返回 NULL 让状态机后续重试。
7. `BackendStartup` 是客户端连接入口：用 `canAcceptConnections(B_BACKEND)` 判定当前是否接受连接；能接受就分配 `B_BACKEND` slot，slot 耗尽则降级为 `CAC_TOOMANY` 并 `AllocDeadEndChild`（该子进程只负责向客户端报错后退出，不进入正常后端）；fork 失败时以 V2 协议错误包尽力通知客户端。成功则把 PID 记入 `ActiveChildList`。
8. 子进程异常退出由 `process_pm_child_exit` 收集，`HandleChildCrash` 在非 `FatalError`/非立即关停时记日志并转 `HandleFatalError(PMQUIT_FOR_CRASH, …)`：置 `FatalError`、向其余子进程发信号。`PostmasterStateMachine` 遂按崩溃路径推进。
9. 状态机按 `pmState` 分段推进：`PM_RUN`/`PM_HOT_STANDBY` 且 `!connsAllowed`（智能关停）在普通后端归零后转 `PM_STOP_BACKENDS`；`PM_STOP_BACKENDS` 先 `ForgetUnstartedBackgroundWorkers()`，再对目标掩码发 SIGTERM（崩溃时改走 `HandleFatalError(PMQUIT_FOR_STOP)`）并转 `PM_WAIT_BACKENDS`；目标进程归零后，立即关停或崩溃直接转 `PM_WAIT_DEAD_END` 并 SIGQUIT dead-end 子进程，正常关停则确保 checkpointer 存在并发 SIGINT 让它写关停 checkpoint，转 `PM_WAIT_XLOG_SHUTDOWN`。
10. 后续阶段依次是 `PM_WAIT_XLOG_ARCHIVAL`（等 walsender/archiver 退出，转 `PM_WAIT_IO_WORKERS` 并发 SIGUSR2）、`PM_WAIT_IO_WORKERS`（`io_worker_count == 0` 后转 `PM_WAIT_CHECKPOINTER` 并向 checkpointer 发 SIGUSR2）、`PM_WAIT_DEAD_END`（只剩 logger 时转 `PM_NO_CHILDREN`）；其中 XLOG_SHUTDOWN → XLOG_ARCHIVAL 的跳转发生在 `process_pm_pmsignal` 收到 `PMSIGNAL_XLOG_IS_SHUTDOWN` 时，不在状态机内。
11. `PM_NO_CHILDREN` 是决策收敛点：`Shutdown > NoShutdown` 时按 `FatalError` 决定 `ExitPostmaster(1)`（记 "abnormal database system shutdown"）或 `ExitPostmaster(0)`；`StartupStatus == STARTUP_CRASHED` 或 `restart_after_crash` 关闭时直接退出；否则若 `FatalError`，则按需清理临时文件、`ResetBackgroundWorkerCrashTimes()`、`shmem_exit(1)`、重读控制文件、`ResetShmemAllocator` + 重新建共享内存、回到 `PM_STARTUP` 并重启 `B_STARTUP`，再把监听 socket 加回 waitset——即崩溃自动重启。
12. `ServerLoop` 的周期性兜底独立于状态机：对 `Shutdown >= ImmediateShutdown || FatalError` 且已发过优雅关停超过 `SIGKILL_CHILDREN_AFTER_SECS` 的子进程补发 SIGKILL/SIGABRT；每分钟校验 `postmaster.pid` 是否被删除或篡改，失效则自杀式立即关停；每 58 分钟 touch Unix socket 与锁文件，避免被 /tmp 清理器误删。

实现上的一些关键点：**child slot 的分配与归还**：`AssignPostmasterChildSlot(type)` 在启动子进程前先占一个 slot，子进程通过环境变量或共享内存得知自己的 slot 号；退出时 `process_pm_child_exit` 把它归还。slot 数量按 `max_connections` 与辅助进程需求算好。**fork 的统一入口**：`StartChildProcess` 用于辅助进程，`BackendStartup` 用于客户端连接；两者都最终调用 `postmaster_child_launch` 完成 fork/exec。**启动顺序**：`PostmasterMain` 里先做共享内存与 child slot 的初始化，再启动 checkpointer、bgwriter、startup 进程，最后才进 `ServerLoop`。**信号与标志**：postmaster 安装的各类信号处理（SIGHUP → `pending_pm_reload_request`；SIGTERM → `pending_pm_shutdown_request` 等）只是置位，处理在主循环。**状态机的收敛**：`PM_NO_CHILDREN` 是最终决策点，它根据 `Shutdown`、`FatalError`、`StartupStatus`、`restart_after_crash` 决定退出还是重启。**只读与写之间的安全**：在启动恢复（`PM_STARTUP`）阶段，只有启动进程（startup）和检查点等允许存在，普通连接被拒绝（`connsAllowed` 为假），直到恢复完成进入 `PM_RUN` 或热备。

## 一次操作里数据怎么变


以「一次崩溃后的自动重启」为例，看状态如何流转。

某个 backend 进程因为段错误或致命错误而退出。内核向 postmaster 发 `SIGCHLD`，postmaster 的信号处理函数把 `pending_pm_child_exit` 置位。`ServerLoop` 醒来后调用 `process_pm_child_exit`（通过 `waitpid` 回收子进程、把它从 `ActiveChildList` 移除、释放它的 child slot）。如果这个子进程是非正常退出（退出码非零或被杀），`HandleChildCrash` 被调用：它记日志、置 `FatalError`（并把 `Shutdown` 置为 `ImmediateShutdown` 相关）、然后向所有其它子进程发送信号让它们退出。

随后 `PostmasterStateMachine` 按崩溃路径推进：它先进入 `PM_STOP_BACKENDS`（向所有子进程——后端与辅助进程——发 SIGTERM），再进入 `PM_WAIT_BACKENDS`，等着这些子进程一个个退出（`CountChildren` 之类的计数降到零），然后进入 `PM_WAIT_DEAD_END`（如果有 dead-end 子进程就 SIGQUIT 它们）。此时只剩 syslogger（如果启用了）时进入 `PM_NO_CHILDREN`。在这个「决策收敛点」上，因为它是由崩溃引发的（`FatalError` 已置），并且 `restart_after_crash` 没被关闭，postmaster 会做一次清理与重建：清掉临时文件、重启 bgworker 的崩溃时间记录（`ResetBackgroundWorkerCrashTimes`）、`shmem_exit(1)`（调用共享内存各子系统的退出钩子）、重读控制文件、`ResetShmemAllocator` 并重新创建共享内存与信号量，然后把 `pmState` 设回 `PM_STARTUP`、重新启动 `B_STARTUP`（启动/恢复进程）并再走一遍恢复与就绪 —— 监听 socket 重新加入 `WaitEventSet`。从外部看，就是数据库「自动重启」了。

### 一次「正常（快速）关停」的状态流转

假设管理员执行 `pg_ctl stop -m fast`（或者 postmaster 收到 SIGTERM）。postmaster 收到 SIGTERM，信号处理把 `pending_pm_shutdown_request` 置位并唤醒 latch；`ServerLoop` 醒来后经 `process_pm_shutdown_request`（或状态机调用的关停设置）把 `Shutdown` 置为 `FastShutdown`、`connsAllowed` 置假。`PostmasterStateMachine` 于是从 `PM_RUN` 走到 `PM_STOP_BACKENDS`：它先 `ForgetUnstartedBackgroundWorkers()`（不让新的 bgworker 被启动），然后向所有子进程发 `SIGTERM`（让它们快速退出），再进入 `PM_WAIT_BACKENDS` 等待这些进程退出（它们退出时 `process_pm_child_exit` 会回收并把对应的 child slot 归还；当活着的子进程数降到零，状态机继续推进）。接下来是「正常关停」的路径：它确保 checkpointer 还在运行，并给它发 `SIGINT`（让它写一个 shutdown checkpoint 并随后退出），进入 `PM_WAIT_XLOG_SHUTDOWN`；checkpointer 完成后会通过 pmsignal 发 `PMSIGNAL_XLOG_IS_SHUTDOWN`，`process_pm_pmsignal` 收到后把状态推进到 `PM_WAIT_XLOG_ARCHIVAL`；等 walsender/archiver 退出后转 `PM_WAIT_IO_WORKERS`（并发 SIGUSR2 给 io workers），等 `io_worker_count == 0` 后转 `PM_WAIT_CHECKPOINTER` 并向 checkpointer 发 `SIGUSR2`；最后 `PM_WAIT_DEAD_END`（只剩 logger 时）进入 `PM_NO_CHILDREN`。在这个收敛点上因为 `Shutdown != NoShutdown`，`ExitPostmaster(0)` 正常退出。整个过程中，各种「待办标志」的检查点保证即便某个信号在等待中到来，也不会被漏掉。

## 边界与常见误解


- **误解：postmaster 也执行查询。** 不。它不读任何事务数据，所有 SQL 都在后端子进程中执行；postmaster 只负责进程的管理。
- **误解：某个 backend 崩溃只影响那一个连接。** 不是。子进程的异常退出会被 `HandleChildCrash` 视为一次致命错误，postmaster 会让所有子进程退出并重启集簇（因为共享内存可能已被破坏，继续运行不安全）。
- **误解：关停就是立刻给所有进程发信号杀掉。** 不是。智能关停会先停止接受新连接、让普通后端完成并退出，然后才给 checkpointer 发信号让它写 shutdown checkpoint，再依次等 walsender/archiver、io workers、checkpointer 退出，最后是 logger。
- **误解：辅助进程起不来都无所谓。** 启动/恢复进程（`B_STARTUP`）的启动失败被视为致命（`ExitPostmaster(1)`），因为数据库根本无法就绪；其它辅助进程的 fork 失败只是返回 NULL，由状态机在后续循环里重试。
- **误解：崩溃重启会重新初始化数据目录。** 不会。它清理临时文件、重建共享内存、重读控制文件，然后从 `PM_STARTUP` 重新走启动/恢复流程；数据目录本身保持不变。
- **误解：在信号处理函数里做决策/做 fork。** PostgreSQL 的信号处理只设置「待办标志」或写 pipe，真正的处理（包括 fork）都在主循环/状态机里完成。
- **边界**：本页只讲进程级生命周期与调度。单个会话如何解析启动包、执行查询（后端协议页），bgworker 的注册与重启策略（bgworker 页），checkpoint 与恢复算法都不在本页；子进程自己的资源清理语义属于子进程侧。

## 关键取舍

- 源码事实：所有状态推进集中在 `PostmasterStateMachine`，信号处理器只置 `pending_*` 标志，`ServerLoop` 在主循环里统一处理。架构推论：把 fork、信号群发、退出判定放在非信号上下文，避免在异步信号处理中触碰锁/内存分配这些不安全操作；若在处理器内直接 fork 或判定状态，重入与半完成状态会让崩溃恢复路径不可预测。
- 源码事实：只有 `B_STARTUP` fork 失败被视为致命并 `ExitPostmaster(1)`，其它辅助进程 fork 失败只记日志并返回 NULL。架构推论：启动/恢复进程缺位就无法进入可用状态，而 checkpointer/bgwriter/walwriter 等可在后续 `LaunchMissingBackgroundProcesses` 重试，接受短暂能力降级换取 postmaster 不在资源瞬时不足时整体退出。
- 源码事实：`BackendStartup` 在 slot 耗尽时降级为 dead-end 子进程（`CAC_TOOMANY`），而不是拒绝连接或无限等待；子进程只在关停末段被 SIGQUIT。架构推论：让超限客户端收到明确的服务器错误而非连接超时，代价是仍需 fork 一个轻量进程；若直接 close socket，客户端只能看到连接被重置，错误信息不可解释。
- 源码事实：崩溃恢复不重建 postmaster 自身，而是 `shmem_exit(1)` 后重读控制文件、`ResetShmemAllocator`、重新 `CreateSharedMemoryAndSemaphores`，再重启 `B_STARTUP`；`RegisterBuiltinShmemCallbacks` 不再重复调用，保留旧注册。架构推论：复用父进程可以省掉重新初始化 GUC/预加载库的成本，代价是共享内存布局必须可重入地重建，且扩展无法在崩溃路径重新注册 shmem 钩子。
- 源码事实：`restart_after_crash` 为 off 或 `StartupStatus == STARTUP_CRASHED` 时，即使仍是 `PM_NO_CHILDREN` 也直接退出而不自动重启。架构推论：把"恢复进程本身失败"与"普通子进程崩溃"分开，避免对必然失败的启动循环做无意义重启风暴。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/postmaster/postmaster.c` | `PostmasterMain` | 进程级启动编排：锁数据目录、算 `MaxBackends` 与 child slots、建共享内存与监听 socket，然后启动首批子进程并进入 `ServerLoop`。 |
| `src/backend/postmaster/postmaster.c` | `ServerLoop` | 事件循环：等 latch/socket，消费 pending 标志、接受连接、补齐缺失后台进程，并做 SIGKILL 超时、锁文件复核与 socket touch 的周期兜底。 |
| `src/backend/postmaster/postmaster.c` | `StartChildProcess` | 辅助进程统一 fork 入口：先占 child slot 再 fork，失败时释放 slot，只有 `B_STARTUP` 失败升级为致命。 |
| `src/backend/postmaster/postmaster.c` | `PostmasterStateMachine` | 依据 `pmState` 与存活子进程集合推进关停/崩溃/重启：发信号、等各阶段清零、在 `PM_NO_CHILDREN` 决定退出或重新初始化。 |

- `src/backend/postmaster/postmaster.c`：`PostmasterMain`、`ServerLoop`、`DetermineSleepTime`、`process_pm_child_exit`、`process_pm_pmsignal`、`LaunchMissingBackgroundProcesses`、`StartChildProcess`、`BackendStartup`、`HandleChildCrash`、`HandleFatalError`、`PostmasterStateMachine`、`ExitPostmaster`。
- `src/include/postmaster/postmaster.h`：`BackendType`、`pmState` 等类型与常量。
- `src/backend/postmaster/launch_backend.c`：`postmaster_child_launch`、`AssignPostmasterChildSlot`、`ReleasePostmasterChildSlot` 等。

## 与主核 / AI 的关系


主核没有 PostgreSQL 这种由单一 postmaster 通过 fork 与信号状态机管理全部子进程生命周期的结构。可借鉴的是把「事件收集」与「状态推进」分成两层、把 child slot 抢占放在 fork 之前以便干净处理失败；不要把 postmaster 的 `pmState` 或 SIGQUIT/SIGKILL 阶梯当成主核已有的进程管理语义。

postmaster 是 PostgreSQL 多进程模型的「根」：每个连接、每个后台任务都是一个独立进程，由 postmaster 创建与监督。这种架构的好处是隔离（一个后端崩溃不会直接污染别的后端的私有内存、可以利用多核）、代价是共享状态（缓冲区、锁表）需要放在共享内存里、以及进程崩溃时需要整体重启。对自研内核的启发是：如果你选择多进程而非多线程，就需要一个类似 postmaster 的监督者来管理子进程；而「事件收集与决策推进分离」的设计（信号里只置标志、状态机统一推进）在涉及信号与异步退出时尤其值得借鉴。

## 参考


- [PostgreSQL 文档：服务器进程与启动](https://www.postgresql.org/docs/current/runtime-config-connection.html) —— 说明监听地址、端口与连接相关配置入口。
- [PostgreSQL 文档：pg_ctl](https://www.postgresql.org/docs/current/server-start.html) —— 说明智能/快速/立即三种关停方式及其信号语义。
- [PostgreSQL 官方源码：postmaster 实现](https://github.com/postgres/postgres/blob/master/src/backend/postmaster/postmaster.c) —— 支撑启动序列、事件循环与状态机事实。

- [PostgreSQL 源码：postmaster.c](https://github.com/postgres/postgres/blob/master/src/backend/postmaster/postmaster.c)
- [PostgreSQL 文档：pg_ctl](https://www.postgresql.org/docs/current/app-pg-ctl.html)
- [PostgreSQL 源码：launch_backend.c](https://github.com/postgres/postgres/blob/master/src/backend/postmaster/launch_backend.c)

