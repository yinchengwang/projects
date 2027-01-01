---
project: postgres
feature: checkpointer-process
page_type: feature
schema_version: 2
refs:
  - path: src/backend/postmaster/checkpointer.c
    symbols: [CheckpointerMain, ExecCheckpoint, RequestCheckpoint]
---

# checkpointer 进程

<figure class="wiki-viz" data-viz="postgres-j08-checkpointer-process" data-kind="flow-chart" data-title="checkpointer 进程"></figure>

## 一句话职责


checkpointer 是常驻后台进程，决定“何时该做 checkpoint 或 restartpoint”，在后台把 checkpoint 请求统一排队执行并做写速率节流，同时承担若干不适合分散给普通后端的维护动作。

讲 checkpointer 进程：它是 checkpoint/restartpoint 的唯一执行者，负责请求的排队与等待、写延迟节流、fsync 请求吸收、共享内存配置发布、统计与关停收尾。

## 先讲个场景


checkpoint 是把共享缓冲区内所有脏页刷到磁盘、并记录一个可以从此开始恢复的位置的过程。它要写很多页、可能耗时几十秒，如果每个后端都自己去做（或在各自的查询里顺带做），就会难以协调、互相干扰。PostgreSQL 的做法是集中的：**只有一个进程执行 checkpoint**，那就是 checkpointer。别人（后端、WAL 写入路径、用户执行 `CHECKPOINT` 的会话）都只是把请求标志写进共享内存并唤醒它的 latch；checkpointer 醒来后决定是否以及何时执行，执行时对写盘节奏进行节流。

checkpointer 一轮循环由四类事件驱动：显式请求（`CHECKPOINT_REQUESTED`、`CHECKPOINT_FAST`、`CHECKPOINT_FORCE` 等标志）、`CheckPointTimeout` 到期（时间驱动）、恢复期需要做 restartpoint（与 checkpoint 类似但用于恢复期间）、以及 `XLogArchiveTimeout` 到期需要强制切换 WAL 段。它还要负责一些「必须有人定时做」的杂事：吸收 fsync 请求（`AbsorbSyncRequests`）、把共享内存里的配置主副本更新（因为它是最后退出的进程）、逻辑解码的定期禁用检查、统计上报等。

本页讲的是 checkpointer 这个进程的职责边界：触发判定、请求的排队与等待、写延迟节流、fsync 请求队列的托管、配置发布、以及关停时的收尾顺序。**checkpoint 内部的 WAL 屏障与刷盘语义**（redo 点如何确定、`CreateCheckPoint` 的写盘顺序、`max_wal_size` 如何触发）属于 WAL/checkpoint 机制页，不在这里；bgwriter 的脏页写出策略也不在本页。

## 数据结构长什么样



### `CheckpointerShmem`：请求标志与进度

checkpointer 与其它进程通过一个共享内存结构交互：`CheckpointerShmem`（在 `checkpointer.c` 里定义）。它包含 `ckpt_flags`（一组请求标志：`CHECKPOINT_REQUESTED`、`CHECKPOINT_FAST`、`CHECKPOINT_FORCE`、`CHECKPOINT_CAUSE_XLOG`、`CHECKPOINT_CAUSE_TIME`、`CHECKPOINT_END_OF_RECOVERY` 等）、`ckpt_started`（已开始执行的 checkpoint 计数）、`ckpt_done`（已结束的计数）、`ckpt_failed`（失败计数）、`ckpt_start_recptr`（本次开始的 WAL 位置）、`ckpt_start_time`（开始时间）、`ckpt_active`（当前是否在 checkpoint 中）、`ckpt_cv`/`start_cv`/`done_cv`（条件变量，供请求者等待开始/完成）、`checkpointer_pid`、`ckpt_lck`（自旋锁，保护这些字段）。还有一个 `PendingCheckpointerStats`（待上报的统计计数，按时间/请求分别计 checkpoint 与 restartpoint 的次数）。另外 `CheckpointerShmem` 里也有供 `AbsorbSyncRequests` 用的 fsync 请求队列与 `CheckpointerShmem->sync_requests`。

### 进程私有状态与信号

checkpointer 进程内有自己的 `checkpointer_context` 内存上下文（每轮工作用它，循环结束后重置），异常恢复的落点是 `sigsetjmp` 保存的跳转点。`last_checkpoint_time` 记录上一次（时间驱动或显式请求）checkpoint 的**开始**时间（源码特意记开始而非结束，使时间驱动的间隔可预测）。信号由 `CheckpointerMain` 安装：SIGHUP（配置重载）、SIGINT（`ReqShutdownXLOG`：置 `ShutdownXLOGPending` 并设置 latch）、SIGTERM（显式忽略）、SIGUSR1（procsignal）、SIGUSR2（`SignalHandlerForShutdownRequest`）。

### 请求标志的语义与 `RequestCheckpoint` 的参数

`ckpt_flags` 里的标志不只是「要不要做」，还说明「以什么方式做」与「为什么做」：`CHECKPOINT_FAST`（跳过写延迟节流，尽快完成）、`CHECKPOINT_FORCE`（即使没有脏页/没有新 WAL 也要做，推进 checkpoint 位置）、`CHECKPOINT_CAUSE_XLOG`（因为 WAL 填充触发的）、`CHECKPOINT_CAUSE_TIME`（时间到期触发的）、`CHECKPOINT_END_OF_RECOVERY`（恢复结束时做真正的 checkpoint）、`CHECKPOINT_WAIT`（请求者要等待它完成）。`RequestCheckpoint(flags)` 会把这些标志或入 `ckpt_flags`（在 `ckpt_lck` 自旋锁下）、唤醒 checkpointer 的 latch，并根据 `CHECKPOINT_WAIT`（以及 `CHECKPOINT_WAIT` 下的等待方式）决定是否在条件变量上等它完成。函数的注释还给出 `CHECKPOINT_WAIT` 的两种等待方式：等待请求被看到（`ckpt_started` 增加）与等待完成（`ckpt_done` 追上）。

### `ConditionVariable` 在其中的角色

`CheckpointerShmem` 里的 `start_cv`、`done_cv`（如存在；由 `ConditionVariable` 提供）让请求者可以睡在它们上面：在 `ckpt_lck` 下检查条件（`ckpt_started`/`ckpt_done` 是否达到期望）不满足就 `ConditionVariableSleep`（内部使用 wait event 与 latch），被广播时醒来重查。因为 `ckpt_flags` 是在自旋锁下取的，条件变量/等待需要一个允许睡眠的同步原语 —— 这就是为什么用条件变量而不是忙等。

### 等待者如何观测 checkpoint 的进度

由于 `ckpt_started`、`ckpt_done`、`ckpt_failed` 都是共享内存里的计数器，任何进程都能读取它们（例如在 `pg_stat_activity` 里看到一个后端正在等待 checkpoint 时可以结合这些计数了解进度）。请求者的典型等待模式是：记下当前的 `ckpt_started`，调用 `RequestCheckpoint(flags | CHECKPOINT_WAIT)`，然后在条件变量上等到 `ckpt_done` 追上它开始时的那个值（或某次失败）。这要求 checkpointer 在开始执行时先把 `ckpt_started` 加到那个请求之后（并在取走标志时完成），执行完成（无论成功失败）后把 `ckpt_done` 设为 `ckpt_started` 并广播。这种「计数 + 条件变量」的握手比「一个布尔标志」更稳妥：它能区分「一次 checkpoint 结束」与「请求被看到」，也能记录失败次数。

### `ckpt_flags` 与 `last_checkpoint_time` 的关系

`last_checkpoint_time` 是进程私有的变量（不是共享的），记录上一次「非恢复期的 checkpoint」的**开始**时间。它只在显式请求或时间到期触发的 checkpoint 完成后（准确说，在执行之后）才更新 —— 而 `CHECKPOINT_CAUSE_XLOG`（WAL 填充触发）与恢复期的 restartpoint 不更新它（源码中对此有明确的条件）。这样「时间驱动」的间隔（`CheckPointTimeout`）不会因为频繁的 WAL 填充触发而被不断重置，从而保证定期 checkpoint 的节奏是可预测的。

## 机制是什么


普通后端、WAL 写入路径与用户在 SQL 里执行 `CHECKPOINT` 都**不自己做 checkpoint**：它们只把请求标志写进共享内存 `CheckpointerShmem->ckpt_flags` 并唤醒 checkpointer 的 latch。checkpointer 是唯一执行者，因此 checkpoint 的触发源可以统一排队、合并与限速，且崩溃后进度可以用共享计数器观测。

checkpointer 的一轮循环由四类事件驱动：共享标志里的显式请求（`CHECKPOINT_REQUESTED`/`CHECKPOINT_FAST`/`CHECKPOINT_FORCE` 等）、`CheckPointTimeout` 到期的时间驱动、恢复期需要做 restartpoint、以及 `XLogArchiveTimeout` 到期需要强制切换 WAL 段。前两类做完才更新 `last_checkpoint_time`（源码特意记开始时间而非结束时间，使时间驱动间隔可预测）；restartpoint 未能真正执行时把下次尝试提前到 15 秒后。

本页只讲进程侧的职责边界：触发判定、请求排队与等待、写延迟节流、fsync 请求队列托管、shared memory 配置发布和关停阶段的收尾顺序。**checkpoint 内部的 WAL 屏障与刷盘语义（redo 点、`CreateCheckPoint` 的写盘顺序、`max_wal_size` 如何触发）属于 WAL/checkpoint 机制页**，本页不解释其算法，也不讨论 bgwriter 的脏页写出策略。

把 checkpoint 集中到一个进程，好处是**统一与可控**：所有的触发源（显式 `CHECKPOINT`、`CheckPointTimeout`、WAL 填充到 `max_wal_size`、恢复期）都折成一个「标志位」交给 checkpointer；它每次执行时可以先宣告开始、再按进度节流地刷页、最后宣告完成。请求者（例如一个等待 checkpoint 完成的后端）通过共享计数器（`ckpt_started`/`ckpt_done`）与条件变量来等待。另一个要点是**职责外包**：一些「必须有人定时做」而普通后端不做的琐事交给了 checkpointer，比如把共享内存的配置主副本更新（因为它是最后退出的进程）、吸收 fsync 请求（`AbsorbSyncRequests`）、检查归档超时并切 WAL 段、以及（SIGUSR2 到达时）执行 shutdown checkpoint。

## 怎么实现的


1. `CheckpointerMain` 先 `AuxiliaryProcessMainCommon()` 并把 `checkpointer_pid` 写进 `CheckpointerShmem`。信号安装有明确取舍：SIGHUP 走配置重载、SIGINT 是 `ReqShutdownXLOG`（置 `ShutdownXLOGPending` 并 `SetLatch`）、**SIGTERM 被显式忽略**（系统关机时 init 会同时 SIGTERM 所有进程，这里要等 postmaster 用 SIGUSR2 才真正退出）、SIGUSR1 走 `procsignal_sigusr1_handler`、SIGUSR2 走 `SignalHandlerForShutdownRequest`。
2. 它注册 `before_shmem_exit(pgstat_before_server_shutdown, 0)`，因为 checkpointer 是所有进程里最后退出的一个：等 shutdown checkpoint 写完、且所有可能上报统计的进程（含 walsender）都退出后，才轮到它做统计落盘。
3. 建立私有 `checkpointer_context` 供每轮工作使用，并用 `sigsetjmp` 作为异常恢复的落点。错误路径只做 `AbortTransaction()` 的最小等价集：`LWLockReleaseAll()`、`ConditionVariableCancelSleep()`、`pgstat_report_wait_end()`、`pgaio_error_cleanup()`、`UnlockBuffers()`、`ReleaseAuxProcessResources`、`AtEOXact_Buffers/SMgr/Files/HashTables`；若 `ckpt_active` 仍为真，则在 `ckpt_lck` 下递增 `ckpt_failed` 并把 `ckpt_done` 对齐到 `ckpt_started`，再 `ConditionVariableBroadcast(&done_cv)`，让所有等待中的后端立刻收到“本次 checkpoint 失败”，而不是一直挂住。
4. 进入主循环前 `UpdateSharedMemoryConfig()`：由于 checkpointer 最后退出，源码把“把 SIGHUP 改动后的配置同步到共享内存主副本”也交给它做；`ProcessCheckpointerInterrupts` 在每次配置重载后重复这一步。
5. 主循环每轮先 `ResetLatch`、`AbsorbSyncRequests()`、`ProcessCheckpointerInterrupts()`；若 `ShutdownXLOGPending || ShutdownRequestPending` 则跳出。随后检查 `ckpt_flags` 是否非零（读该字不需要 `ckpt_lck`），再比 `time(NULL) - last_checkpoint_time >= CheckPointTimeout` 是否到期；时间到期即使没有显式请求也做，并置 `CHECKPOINT_CAUSE_TIME`。
6. 真正开始前在 `ckpt_lck` 下把 `ckpt_flags` 原子取走并清零、`ckpt_started++`，然后 `ConditionVariableBroadcast(&start_cv)` —— 顺序上先“宣告开始”再执行，等待者据此区分“我这一请求已被看到”。`RecoveryInProgress()` 决定走 restartpoint，`CHECKPOINT_END_OF_RECOVERY` 例外为真正的 checkpoint。
7. 统计与告警也在这里分流：时间触发与显式请求分别计入 `PendingCheckpointerStats` 的 timed/requested、restartpoints_timed/requested；若本次由 WAL 填充触发（`CHECKPOINT_CAUSE_XLOG`）且距上次不足 `CheckPointWarning`，记 log 并提示增大 `max_wal_size`。随后置 `ckpt_active = true`、记录 `ckpt_start_recptr`（正常取 `GetInsertRecPtr()`，恢复取 `GetXLogReplayRecPtr()`）与 `ckpt_start_time`，再 `CreateCheckPoint(flags)` 或 `CreateRestartPoint(flags)`。
8. 无论成功失败，执行完都 `smgrdestroyall()`：checkpointer 不处理共享失效消息、也不调用 `AtEOXact_SMgr()`，不主动销毁 smgr 对象则被删关系的 smgr 永不释放。完成后再在 `ckpt_lck` 下 `ckpt_done = ckpt_started` 并广播 `done_cv`，等待方据此结束。
9. 每轮末尾还做三件与 checkpoint 无直接关系但“必须有人定时做”的事：`DisableLogicalDecodingIfNecessary()`（避免逻辑解码长期占用资源）、`CheckArchiveTimeout()`（`XLogArchiveTimeout` 到期时用 `RequestXLogSwitch(true)` 切段，但只在 `GetLastImportantRecPtr()` 超过上次切段点时才切，避免把仅含不重要记录的空段归档）、以及 `pgstat_report_checkpointer()` / `pgstat_report_wal(true)` 上报统计。若 `ckpt_flags` 又有新请求则立刻重跑一轮不睡。
10. 睡眠时长不是固定值：取 `CheckPointTimeout` 剩余与 `XLogArchiveTimeout` 剩余（仅在非恢复期且该参数大于零）的较小者，再用 `WaitLatch(WL_LATCH_SET | WL_TIMEOUT | WL_EXIT_ON_PM_DEATH)`；两者都已到期则不睡直接 continue。
11. 写延迟节流由 `CheckpointWriteDelay` 完成，它被 `BufferSync` 每写完一页调用一次：若 `!(flags & CHECKPOINT_FAST)`、没有关停/快速请求、且 `IsCheckpointOnSchedule(progress)` 为真，就短暂 `WaitLatch(..., 100, WAIT_EVENT_CHECKPOINT_WRITE_DELAY)` 顺带吸收 fsync 请求；`IsCheckpointOnSchedule` 把 `progress` 乘以 `CheckPointCompletionTarget`，分别与“已写 WAL 段占 `CheckPointSegments` 的比例”和“已耗时间占 `CheckPointTimeout` 的比例”比较，并缓存上次算出的 elapsed 以避免重复开销。落后时不等，而是把每 `WRITES_PER_ABSORB` 次写盘做一次 `AbsorbSyncRequests()`，防止 fsync 请求队列溢出。
12. 请求侧：`RequestCheckpoint(flags)` 在独立后端模式下直接 `CreateCheckPoint(flags | CHECKPOINT_FAST)` 并 `smgrdestroyall()`（standalone 没有别的后端可被打扰，不需要慢速节流）。在 postmaster 环境下，它在 `ckpt_lck` 下取 `ckpt_failed`/`ckpt_started` 快照并 `ckpt_flags |= (flags | CHECKPOINT_REQUESTED)`——用 OR 而非赋值，避免覆盖别的后端设过的“更强”请求。然后最多 `MAX_SIGNAL_TRIES`（600 次、每次 100ms）尝试读到 `checkpointerProc` 并 `SetLatch`；未设 `CHECKPOINT_WAIT` 时通知失败只记 LOG。
13. 设了 `CHECKPOINT_WAIT` 时用两个条件变量等完：先 `start_cv` 等到 `ckpt_started != old_started`（确认自己那次已被看见），再 `done_cv` 等到 `ckpt_done - ckpt_started >= 0`（模意义下的完成）；若 `ckpt_failed != old_failed` 则 `ERROR` “checkpoint request failed” 并提示查日志。
14. 用户入口 `ExecCheckpoint` 只做参数解析与权限校验后转调：`mode` 支持 `fast`/`spread`（`spread` 即不带 `CHECKPOINT_FAST`，按 `checkpoint_completion_target` 摊开写）、`flush_unlogged` 映射 `CHECKPOINT_FLUSH_UNLOGGED`；必须有 `pg_checkpoint` 角色权限；最后拼出 `CHECKPOINT_WAIT` + 可选 FAST/FLUSH_UNLOGGED + 非恢复期时的 `CHECKPOINT_FORCE`（保证无 WAL 活动也真的做）。
15. 关停阶段：跳出主循环后 `ExitOnAnyError = true`，此后 `elog(ERROR)` 直接退出而不回到 sigsetjmp。若 `ShutdownXLOGPending` 则计入一次 requested、`ShutdownXLOG` 写关停 checkpoint、上报统计、`SendPostmasterSignal(PMSIGNAL_XLOG_IS_SHUTDOWN)`。之后进入第二个循环只等 `ShutdownRequestPending` —— 把“写关停 checkpoint”和“进程退出”刻意分开，好让 checkpointer 继续做越晚越好的统计落盘。

实现上的细节：**请求/完成的计数与条件变量**：`ckpt_started` 在 checkpointer 取走请求标志时递增，`ckpt_done` 在完成后追上 `ckpt_started`；等待者用条件变量睡在 `start_cv`/`done_cv` 上。**错误路径**：checkpointer 用 `sigsetjmp`，错误时做最小限度的清理（释放锁、取消条件变量等待、结束等待事件、清理 buffer 与资源），然后把 `ckpt_failed` 递增、`ckpt_done` 对齐到 `ckpt_started` 并广播 —— 否则等待者会永远等下去。**节流**：`CheckpointWriteDelay(flags, progress)` 由 `BufferSync` 每写完一页调用；若允许等待（非 FAST、无关停请求）且 `IsCheckpointOnSchedule(progress)` 为真，就小睡 100ms；`IsCheckpointOnSchedule` 把 `progress` 乘以 `CheckPointCompletionTarget` 再与「已写 WAL 段占 `CheckPointSegments` 的比例」及「已耗时间占 `CheckPointTimeout` 的比例」比较（并缓存上次算的 elapsed）。**fsync 吸收**：`AbsorbSyncRequests` 把其它进程提交的 fsync 请求合并起来批量执行，降低 fsync 次数；落后时每 `WRITES_PER_ABSORB` 次写盘也调一次以防队列溢出。**配置发布**：`UpdateSharedMemoryConfig` 在进入主循环前与每次配置重载后运行。

## 一次操作里数据怎么变


看一次「用户执行 `CHECKPOINT`」的完整路径。

用户在某个后端执行 `CHECKPOINT` 命令（一个 utility 语句），它最终调用 `RequestCheckpoint`：把 `CHECKPOINT_REQUESTED`（或相应的 flags）或进 `CheckpointerShmem->ckpt_flags` 并唤醒 checkpointer 的 latch。如果这个后端希望等它完成（取决于调用的 flag，如 `CHECKPOINT_WAIT`），它会在 `start_cv`/`done_cv` 条件变量上等待：等 `ckpt_started` 增加（说明请求被 checkpointer 看到并开始执行），再等 `ckpt_done` 追上。

checkpointer 被 latch 唤醒后进入循环：`ResetLatch`、`AbsorbSyncRequests`（把其它进程登记要做的 fsync 请求收集起来一起做）、`ProcessCheckpointerInterrupts`。它检查退出条件（关机 pending 之类）、看 `ckpt_flags` 非零、决定执行。开始前它先在 `ckpt_lck` 下把 `ckpt_flags` 原子取走并清零、`ckpt_started++`，然后 `ConditionVariableBroadcast(&start_cv)` —— 等待的后端由此知道「已经开始」。接着它记录 `ckpt_start_recptr`（正常取 `GetInsertRecPtr()`，恢复期取 `GetXLogReplayRecPtr()`）与 `ckpt_start_time`，置 `ckpt_active = true`，然后调用 `CreateCheckPoint(flags)`（或恢复期调 `CreateRestartPoint`）。

在 `CreateCheckPoint` 内部（属于 WAL/checkpoint 机制页），它会做 WAL 屏障、刷脏页（`BufferSync`）、写 checkpoint WAL 记录等。**在刷页的过程中，它每写完一页会调用 `CheckpointWriteDelay`**：如果这次不是 `CHECKPOINT_FAST`、没有关停/快速请求，并且 `IsCheckpointOnSchedule(progress)` 为真（即当前进度按目标折算还跟得上），它就短暂 `WaitLatch` 约 100ms，顺便吸收 fsync 请求；如果落后了，就不等待，只每写若干页调用一次 `AbsorbSyncRequests()` 以防 fsync 请求队列溢出。

完成后执行 `smgrdestroyall()`（因为 checkpointer 不处理共享失效消息，不主动销毁 smgr 对象，被删关系的 smgr 就不会释放），然后在 `ckpt_lck` 下把 `ckpt_done = ckpt_started` 并广播 `done_cv`。等待的后端因此醒来。随后 checkpointer 做每轮末尾的杂事（禁用不必要的逻辑解码、检查归档超时并可能切 WAL 段、上报统计），如果此时 `ckpt_flags` 又被置了新请求，则立刻再跑一轮不睡；否则计算下次睡眠时长（`CheckPointTimeout` 剩余与 `XLogArchiveTimeout` 剩余取较小）并 `WaitLatch` 睡去。

### 还有一种情况：`CheckCheckpoint` 的节流进度计算

`IsCheckpointOnSchedule(progress)` 的具体计算可以用一个例子说明：假设 `CheckPointCompletionTarget` 为 0.5、已写页数占总页数的比例（`progress`）为 0.2，那么 `progress * target = 0.1`；若已耗时间占 `CheckPointTimeout` 的比例为 0.05，则时间维度上「还来得及」—— 可以小睡；若已耗时间占到 0.15（大于 0.1），说明进度落后于时间，就不再等待而与正常速度刷页。它还把它与「已写的 WAL 段数量占 `CheckPointSegments` 的比例」比较（因为 checkpoint 越晚完成，需要回收/保留的 WAL 段越多），取较宽松或较严格取决于 `IsCheckpointOnSchedule` 的实现。源码注释提到它会缓存上次计算出的 elapsed 以避免每次调用都去取时间。

## 边界与常见误解


- **误解：用户执行 `CHECKPOINT` 时，这个后端自己就会把 checkpoint 完成。** 它只是把请求标志写进共享内存并唤醒 checkpointer；真正的执行由 checkpointer 完成（如果调用带等待标志，它会等待 `ckpt_done` 追上）。
- **误解：checkpointer 收到 SIGTERM 就退出。** 它显式忽略了 SIGTERM：关机时 init 系统会同时向所有进程发 SIGTERM，而 checkpointer 要先完成 shutdown checkpoint；它等待的是 postmaster 通过 SIGUSR2 发来的退出请求。
- **误解：恢复期也做普通 checkpoint。** 恢复期（`RecoveryInProgress()` 为真）它做的是 restartpoint；只有 `CHECKPOINT_END_OF_RECOVERY` 是例外（做真正的 checkpoint）。
- **误解：checkpointer 会像普通后端那样处理缓存失效消息。** 不会。所以它需要自己 `smgrdestroyall()` 来释放 smgr 对象，否则被删关系的句柄会一直存在。
- **误解：写入延迟是固定睡眠。** `CheckpointWriteDelay` 根据进度与目标（`CheckPointCompletionTarget` 乘以进度、和已写的 WAL 段比例、已耗时间比例比较）决定是否小睡；落后时反而会加快。
- **误解：checkpoint 失败后等待它的后端会一直挂住。** 错误路径里如果 `ckpt_active` 还为真，会把 `ckpt_failed` 增加、`ckpt_done` 对齐到 `ckpt_started` 并广播 `done_cv`，等待者立刻知道本次失败。
- **误解：归档超时一到就切段。** `CheckArchiveTimeout` 只在最后一条重要记录的位置超过上次切段点时才切，避免把只含不重要记录的空段归档。
- **边界**：本页只讲 checkpointer 进程的调度、请求、节流、收尾。checkpoint 的内部算法（redo 点的确定、写盘顺序、`max_wal_size` 触发）属于 WAL/checkpoint 机制页；bgwriter 的脏页写出策略也不在本页。

## 关键取舍

- 源码事实：checkpointer 显式 `pqsignal(SIGTERM, PG_SIG_IGN)`，退出只认 SIGUSR2；且关停被拆成“先写 shutdown checkpoint 并发 `PMSIGNAL_XLOG_IS_SHUTDOWN`，再等 SIGUSR2 才 `proc_exit`”。架构推论：系统关机时 init 会朝所有进程一起发 SIGTERM，若 checkpointer 跟随退出就没人写关停 checkpoint；拆成两段则能在最晚点做统计落盘。代价是 postmaster 的关停状态机多一个必须等的阶段（`PM_WAIT_XLOG_SHUTDOWN` 转到 `PM_WAIT_IO_WORKERS` 之后才向 checkpointer 发 SIGUSR2）。
- 源码事实：`RequestCheckpoint` 用 `ckpt_flags |= ...` 而不是赋值，并在 latch 未送达时重试 600 次×100ms；仅当调用方要求 `CHECKPOINT_WAIT` 时把“通知不到”升级为 ERROR。架构推论：多个后端与 WAL 触发点会并发请求同一轮 checkpoint，OR 语义让“快速/强制/恢复结束”等更强需求不被后来的弱需求抹掉；而“发起即返回”的调用方（如 WAL 填充触发）不应因为 checkpointer 尚未就绪就让写入路径失败。
- 源码事实：`CheckpointerMain` 在错误路径里若 `ckpt_active` 为真就递增 `ckpt_failed` 并把 `ckpt_done` 对齐 `ckpt_started` 再广播 `done_cv`。架构推论：等待方靠 `ckpt_done >= ckpt_started` 判定结束，若不主动“宣告失败完成”，所有 `CHECKPOINT_WAIT` 调用者会永久阻塞；代价是错误恢复代码必须知道共享计数器的语义，而非只做本地清理。
- 源码事实：`CheckpointWriteDelay` 只在“不在 `CHECKPOINT_FAST`、无关停/快速请求、且 `IsCheckpointOnSchedule` 为真”时才睡 100ms，落后就走每 `WRITES_PER_ABSORB` 次写盘吸收一次 fsync 请求的分支。架构推论：把节流做成“能跟上就摊平、跟不上就全速”的自适应行为，避免慢速 checkpoint 在写高峰反而拖长总时间；代价是节流效果依赖进度估算，`IsCheckpointOnSchedule` 用 WAL 段与时间两种估算并缓存结果。
- 源码事实：`CheckpointWriteDelay` 里对 `ConfigReloadPending` 的处理是重读配置并 `UpdateSharedMemoryConfig()`，`ForwardSyncRequest` 在队列过半时就 `SetLatch` 唤醒 checkpointer。架构推论：checkpointer 结束得太晚，很多“必须由某个常驻进程周期性做”的事情被并到它的循环里，减少额外进程；代价是这些职责（配置发布、archive_timeout、fsync 队列）与 checkpoint 的调度互相影响，错误处理里必须一并清理。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/postmaster/checkpointer.c` | `CheckpointerMain` | 进程主体：信号语义、异常恢复与失败广播、按请求/超时/恢复判定是否做 checkpoint 或 restartpoint、关停两阶段收尾，并顺带做配置发布与 archive_timeout。 |
| `src/backend/postmaster/checkpointer.c` | `ExecCheckpoint` | SQL `CHECKPOINT` 的入口：解析 `mode`/`flush_unlogged`、校验 `pg_checkpoint` 权限，然后把带 `CHECKPOINT_WAIT` 的请求交给 `RequestCheckpoint`。 |
| `src/backend/postmaster/checkpointer.c` | `RequestCheckpoint` | 后端/各触发点的请求协议：OR 进 `ckpt_flags`、按 `checkpointerProc` 唤醒 latch，按需用 `start_cv`/`done_cv` 等待起止并把失败转成错误。 |

- `src/backend/postmaster/checkpointer.c`：`CheckpointerMain`、`RequestCheckpoint`、`CheckpointWriteDelay`、`IsCheckpointOnSchedule`、`AbsorbSyncRequests`、`UpdateSharedMemoryConfig`、`ProcessCheckpointerInterrupts`、`CheckArchiveTimeout`、`ReqShutdownXLOG`、`ExecCheckpoint`。
- `src/backend/postmaster/checkpointer.c` 内的 `CreateCheckPoint`/`CreateRestartPoint` 调用（具体算法在 `xlog.c`）。
- `src/include/storage/checkpointer_shmem.h`（或 `checkpointer.c` 内的共享结构）：`CheckpointerShmem` 的定义。

## 与主核 / AI 的关系


主核没有独立的 checkpointer 进程，也没有“后端只置共享标志、由唯一后台进程执行并限速”的 checkpoint 请求协议。可借鉴的是把开销大的周期性维护集中到单一执行者并用共享计数器向等待方暴露起止状态；不要把 `ckpt_flags` 或 `CHECKPOINT_WAIT` 的等待语义当作主核已有能力。

checkpointer 是一个「后台周期任务 + 请求扇入」的典型实现：别人只提请求，一个进程负责合并与执行；执行过程既可以受请求驱动，也可以受时间驱动；并且有节流来控制对前台的影响。它还展示了几个在多进程数据库里常见的问题：怎么宣告「开始」与「完成」（计数 + 条件变量）、出错时如何不让等待者挂死、以及为什么把某些「只有最后退出的进程能做」的事（配置主副本发布、统计落盘）交给它。对自研内核的启发是：后台的重活应交由一个专门进程统一调度，并提供「请求—开始—完成」的同步原语。

## 参考


- [PostgreSQL 文档：checkpoint 相关配置](https://www.postgresql.org/docs/current/runtime-config-wal.html) —— 说明 `checkpoint_timeout`、`checkpoint_completion_target`、`max_wal_size` 等参数含义。
- [PostgreSQL 文档：CHECKPOINT 命令](https://www.postgresql.org/docs/current/sql-checkpoint.html) —— 说明手工 checkpoint 命令及 `pg_checkpoint` 权限要求。
- [PostgreSQL 官方源码：checkpointer 实现](https://github.com/postgres/postgres/blob/master/src/backend/postmaster/checkpointer.c) —— 支撑请求排队、写延迟节流与关停顺序的事实。

- [PostgreSQL 源码：checkpointer.c](https://github.com/postgres/postgres/blob/master/src/backend/postmaster/checkpointer.c)
- [PostgreSQL 文档：WAL 配置](https://www.postgresql.org/docs/current/runtime-config-wal.html)
- [PostgreSQL 文档：checkpoint](https://www.postgresql.org/docs/current/wal-configuration.html)

