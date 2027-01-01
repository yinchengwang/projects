---
project: postgres
feature: autovacuum-launcher
page_type: feature
schema_version: 2
refs:
  - path: src/backend/postmaster/autovacuum.c
    symbols: [AutoVacLauncherMain, do_start_worker, AutoVacWorkerMain, do_autovacuum]
---

# autovacuum 调度

<figure class="wiki-viz" data-viz="postgres-j07-autovacuum-launcher" data-kind="flow-chart" data-title="autovacuum 调度"></figure>

## 一句话职责


autovacuum launcher 周期性挑选数据库并请求 postmaster 启动 worker；worker 在单个数据库内挑出需要维护的关系，避免维护需求积累到 XID/MultiXact 环回风险。

讲 autovacuum 的调度：launcher 的 DatabaseList 与 naptime 派发、free/running/starting worker 槽位与互斥、do_start_worker 的选库策略、worker 的起手与 do_autovacuum 的库内挑表。

## 先讲个场景


PostgreSQL 里被删掉或更新掉的行版本不会立即消失，而是留下「死元组」；如果一直不清理，表会膨胀、事务 ID（XID）可能回卷、统计信息也会过时。autovacuum 就是自动做这件事的机制：它周期性地为每个数据库拉起一个后台 worker，worker 连到该库、找出需要 VACUUM 或 ANALYZE 的表，然后执行维护。这个机制由两个角色组成：**launcher**（常驻的调度者）和 **worker**（实际干活的进程）。

launcher（`AutoVacLauncherMain`）不属于任何一个数据库，它维护一张按「下次可运行时间」排序的数据库列表（`DatabaseList`），根据 `autovacuum_naptime`、空闲的 worker 槽位与启动互斥状态决定何时请求启动一个 worker。有一点很关键：launcher **不直接 fork**，而是发一个信号 `PMSIGNAL_START_AUTOVAC_WORKER` 给 postmaster，由 postmaster 来创建 worker 进程（因为 fork 与子进程管理是 postmaster 的职责，见 j01/j06）。worker（`AutoVacWorkerMain`）被选中后先在共享状态里把自已从「正在启动」登记到「正在运行」，然后连到目标数据库，进入 `do_autovacuum`：扫描 `pg_class` 两次、按多个维度（vacuum、analyze、freeze urgency）给候选表评分、排序，并协调多个 worker 不要同时处理同一张表，最后执行 `VACUUM`/`ANALYZE`。

本页讲这套调度：launcher 的数据库列表与派发、worker 槽位（free/running/starting）与互斥、`do_start_worker` 的选库策略、worker 的启手与库内挑表。它不负责单张表的 VACUUM 算法、死元组回收、冻结规则的细节（C 组），也不负责 checkpointer。

## 数据结构长什么样



### launcher 的 `DatabaseList`

launcher 维护一个数据库列表（`DatabaseInfo` 的数组/链表）：每个数据库一项，字段如 `adl_datid`（数据库 OID）、`adl_next_worker`（下次可以运行的时间戳）、`adl_score` 等。该列表按 `adl_next_worker` 排序（最远到最近），于是「最早到期的库」就在尾部，检查尾部即可；启动一个 worker 后把该库的 `adl_next_worker` 设为「当前时间 + `autovacuum_naptime`」并把它移到队头。列表会定期重建（`rebuild_database_list`）来反映数据库的新增/删除与统计变化。launcher 每轮用 `launcher_determine_sleep` 算出下一次该醒来的时间，然后 `WaitLatch` 睡到那时（或被信号唤醒）。

### 共享内存里的 worker 信息

autovacuum 在共享内存里维护若干 worker 槽：`av_freeWorkers`（空闲的 `WorkerInfo` 链表）、`av_runningWorkers`（正在运行的）、`av_startingWorker`（正在启动的那个，全局唯一）。`WorkerInfo` 里记录该 worker 的 `wi_proc`（关联的 `PGPROC`）、`wi_database`（处理哪个库）、`wi_tableoid`（当前正在处理的表，用于互相避让）、`wi_include_pgstat`、`wi_did_vacuum` 等。启动 worker 时从 `av_freeWorkers` 取一个槽放到 `av_startingWorker`；worker 开始后把它从 starting 移到 running；结束时经 `FreeWorkerInfo` 回调归还到 free。这一切都在 `AutovacuumLock`（LWLock）保护下；还有一个 `AutovacuumScheduleLock` 用于协调「哪个 worker 在何时处理哪个表」。另外 `av_signal[AutoVacForkFailed]` 等共享标志用来把 postmaster 的 fork 失败回报给 launcher。

### `WorkerInfo` 与 `WorkerInfoData`

每个 autovacuum worker 在共享内存里有一个 `WorkerInfo`（`WorkerInfoData`）：`wi_proc`（对应的 `PGPROC` 指针，worker 注册后会填上）、`wi_database`（它服务的数据库 OID）、`wi_tableoid`（当前正在 VACUUM/ANALYZE 的表 OID，供其他 worker 避让）、`wi_launched_by`（启动它的 launcher）、`wi_include_pgstat`（是否计入统计）、`wi_did_vacuum` 之类的标志，以及一些「这个 worker 是否已经就绪/正在处理哪张表」的状态。这些结构放在共享内存的静态数组里，空闲时通过 `av_freeWorkers`（一个 `dlist`）串起来。`av_runningWorkers` 是另一个链表，放着已经启动并正在运行的 worker；`av_startingWorker` 是单个指针，指向那个「被 launcher 选中、postmaster 已收到请求但 worker 尚未完成注册」的槽位。`AutovacuumLock`（LWLock）保护对这三个链/指针的操作；`AutovacuumScheduleLock` 则是另一把锁，用来在「决定由谁处理哪张表」时做互斥。

### `DatabaseInfo` 与 `launcher_determine_sleep`

`DatabaseInfo`（在 launcher 的进程内内存里，不共享）有 `adl_datid`、`adl_next_worker`、`adl_score` 等；launcher 把它们按 `adl_next_worker` 排序，并用 `launcher_determine_sleep` 算出到「最近一次到期」还剩多少时间作为 `WaitLatch` 的超时。`av_signal[]` 是一个共享的标志数组，其中一个位置是 `AutoVacForkFailed`（postmaster 用来告诉 launcher「刚才那次 fork 失败了」），另有 `AutoVacWorkerFailed` 之类的通用提示。

### 候选表的数据：`VacuumRelation` 与评分

在 `do_autovacuum` 里，worker 为每张候选表记下一份信息：表的 OID、它的 `VacuumRelation`（v 扫描要用的关系与列）、对该表的 `vacuum`/`analyze` 需求与 `score`。评分来源于 `relation_needs_vacanalyze`：它结合该表的 reloptions（如 `autovacuum_vacuum_scale_factor`、`autovacuum_vacuum_threshold`、`autovacuum_analyze_scale_factor` 等）、`pgstat` 的统计（`n_dead_tup`、`n_mod_since_analyze`、`n_ins_since_vacuum` 等）以及 freeze 相关参数（`age`、`vacuum_freeze_min_age` 等）计算出一个 urgency 分数。worker 按这些分数排序后依次处理（全零权重意味着关闭了某些维度，这时会跳过相应的排序）。另外 worker 还使用 `BAS_VACUUM` 的 buffer access strategy（`GetAccessStrategy`），用一个小环形缓冲进行大表扫描以避免污染共享缓存；这一策略对象也保存在 worker 的本地状态里。

## 机制是什么


launcher 与 worker 分工：`AutoVacLauncherMain` 常驻但不常驻某个数据库，它维护按下次可运行时间排序的 `DatabaseList`，基于 `autovacuum_naptime`、空闲 worker 槽数与启动 worker 的互斥状态决定何时请求派发。真正 fork 仍由 postmaster 执行；launcher 调 `SendPostmasterSignal(PMSIGNAL_START_AUTOVAC_WORKER)`，postmaster 的启动失败会通过共享 `av_signal[AutoVacForkFailed]` 回报，launcher 等待后重发。

worker 注册时由 `do_start_worker` 从数据库列表中选择一个当前有维护需求或最接近 freeze 截止的数据库，依据统计与配置形成候选；启动时在共享 `AutovacuumLock` 下从 `av_freeWorkers` 移一个 `WorkerInfo` 至唯一 `av_startingWorker`，postmaster 收到请求后按一个 worker child slot 起进程。worker 进入 `AutoVacWorkerMain` 后必须先在共享锁下把自身从 starting 改登记到 `av_runningWorkers`、清空 `av_startingWorker`，再连接数据库；这样 launcher 能在本 worker 启动阶段结束后继续安排其他数据库。

该机制负责“什么时候启动谁、启动失败如何重试、worker 在库内收集候选并串行/并行维护”；不负责单张表的 VACUUM 算法、死 tuple 回收、冻结规则细节，也不负责 checkpointer。特别是 `do_autovacuum` 只是基于 reloptions/pgstat 对候选做筛选、排序、协调 worker 重叠并发出 VACUUM/ANALYZE，具体 heap 维护过程见 C 组。

autovacuum 的调度可以拆成「为哪个数据库起 worker」与「在数据库里挑哪些表」两层。**上层（launcher）**：它有一张按 `adl_next_worker`（下次可运行时间）排序的数据库列表，`autovacuum_naptime` 决定每个库多久可以被尝试一次；每轮它睡到最近一个到期时间，到期时检查有没有空闲 worker 槽、有没有正在进行中的启动（`av_startingWorker`），然后通过 `do_start_worker` 选库、占槽、请求 postmaster fork。**下层（worker）**：`do_autovacuum` 扫描 `pg_class`，依据 `reloptions`、`pgstat` 统计与 freeze 截止算出每张表的 urgency 评分（vacuum、analyze、freeze），排序后逐表执行，同时用共享的 `wi_tableoid` 避免与其它 worker 撞表。两层之间的接口是共享内存里的 worker 槽位（free/running/starting）与信号（launcher → postmaster 的 `PMSIGNAL_START_AUTOVAC_WORKER`、失败的 `AutoVacForkFailed`、worker 退出时给 launcher 的 `SIGUSR2`）。

## 怎么实现的


1. `AutoVacLauncherMain` 作为 auxiliary process 建立 `PGPROC`、`InitPostgres` 后装入独立 memory context，用 `sigsetjmp` 提供 launcher 自己的错误恢复；发生 ERROR 时输出错误、abort transaction、释放 LWLock/buffer/file 等遗留资源、重置 context，并至少 sleep 后再继续，避免错误循环刷日志。它把 `search_path` 设空、禁用危险 damaged-page 选项及维护会被阻碍的 session timeouts，并强制 READ COMMITTED 与新鲜统计读取。
2. launcher 首先 `rebuild_database_list(InvalidOid)`，列表按 `adl_next_worker` 排序；每轮先 `launcher_determine_sleep` 得睡眠间隔，再 `WaitLatch(WL_LATCH_SET | WL_TIMEOUT | WL_EXIT_ON_PM_DEATH)`。唤醒后处理配置重载、关停、屏障和信号。SIGUSR2 表示 worker 退出/失败：可能要在排他 `AutovacuumLock` 下重平衡 cost limit，fork 失败时 sleep 后重发 postmaster signal。
3. 启动前在共享 `AutovacuumLock` 下调用 `av_worker_available()`：必须有 free worker slot、且没有 `av_startingWorker` 长时间未完成；若超时则清理 starting entry 回收至 free list 并记录 warning。若没有 worker slot 或另一个 worker 仍在连接期，直接睡眠，不再派发。
4. `DatabaseList` 为空时按 naptime 限制立即尝试一个数据库；否则因列表从最远时间到最近时间排序，检查尾元素 `adl_next_worker` 到期才 `launch_worker(current_time)`。一次启动后把该 DB 下次时间设为当前时间加 `autovacuum_naptime`，移到队头；数据库列表定期重建，以反映新增/删除 DB 与统计改变。
5. `do_start_worker` 在启动选择前先快速检查 worker slot，再以临时 memory context 获取数据库列表；读取当前 XID/MultiXact 及 freeze force limit，优先选可能 wraparound 数据库（XID 风险优先于 MultiXact），否则从 pgstat 中找最久未做 autovacuum 的数据库。若当前 worker 配置与 slot 数受限，按可用容量/权重进行派发和 cost limit 平衡，选中 DB 后在 `AutovacuumLock` 下把 worker info 登记到 `av_startingWorker` 并通过 postmaster signal 请求 fork。
6. `AutoVacWorkerMain` 安装信号：SIGINT 只取消当前表的 vacuum，SIGTERM 正常清理退出，SIGQUIT 放弃进程；`InitProcess` 后把 search_path 清空、关闭会阻碍 maintenance 的 timeout、必要时把 synchronous_commit 降到 local。它在 `AutovacuumLock` 排他锁下读取 `av_startingWorker`、填 `wi_proc` 并移到 `av_runningWorkers`，清空 starting 指针、注册 `FreeWorkerInfo` 为 shmem-exit callback，再唤醒 launcher；无 worker entry 则 warning 后退出。
7. worker 在 `InitPostgres` 之前调用 `pgstat_report_autovac(dbid)` 记录本次启动时间，避免连接失败的数据库被反复挑中；连接到目标库后读 XID/MultiXact，进入 `do_autovacuum`。若该 worker 遇到 ERROR，不像 launcher 一样继续循环：记录错误后 `proc_exit(0)`，由 launcher 稍后重启替代。
8. `do_autovacuum` 建 worker 长生命周期 memory context，启动事务，读取 `pg_database` 决定 freeze 参数；扫描 `pg_class` 两遍，第一遍收集普通表/物化视图的 `reloptions`、TOAST 对应关系并运行 `relation_needs_vacanalyze`，记录待处理 OID 与 score，同时记下 orphan temp table；第二遍独立处理 TOAST 表，并把未显式设置的 TOAST options 从主表合并。其他 backend 的 temp relation 不可安全处理，活跃 temp namespace 跳过，确认 idle 的 orphan relation 后才另取 AccessExclusiveLock 与 namespace AccessShareLock 并重新核验，再单独 transaction DROP。
9. 候选表按 vacuum、analyze、freeze urgency 等 score 排序（全零权重时跳过排序），复用 `BAS_VACUUM` buffer access strategy 限制共享缓存污染。逐表前检查 `ConfigReloadPending` 与 interrupts，拿 `AutovacuumScheduleLock` 排他锁及 `AutovacuumLock` 共享锁扫描 `av_runningWorkers`，避开同库/共享表上已被别的 worker 处理的关系；获准后登记当前 `wi_tableoid`，release schedule lock 再执行 VACUUM/ANALYZE，完成后清理该 worker 的表占用标记。

实现里几个细节。**launcher 的错误恢复**：launcher 用 `sigsetjmp` 捕获 ERROR，出错后输出错误、中止事务、释放锁/缓冲/文件等资源、重置内存上下文，并且至少睡眠一会儿再继续 —— 避免陷入错误循环刷日志。**worker 的简洁性**：worker 不这样做，它遇到错误就记录并退出，等 launcher 重启一个新的 —— 因为 worker 的状态相对简单，重建成本低。**`pgstat_report_autovac`**：worker 在 `InitPostgres` 之前先报告「我要对 dbid 做 autovacuum 了」，这样即便它连不上数据库而退出，统计里也记下了这次尝试时间，`do_start_worker` 就不会立刻又选它（避免对一个坏库反复尝试）。**cost limit 的平衡**：当 `autovacuum_vacuum_cost_limit` 等是自动（-1）且同时有多个 worker 在跑时，launcher 会按活跃 worker 数重新计算每个 worker 实际使用的 cost limit，并在 `SIGUSR2` 收到后重平衡。**`BAS_VACUUM`**：worker 做 VACUUM 时使用这种 buffer access strategy，用小的环形缓冲而不是把大表扫描的页面塞进共享缓存，从而不污染其他会话的缓存命中。**孤儿临时表**：扫描 `pg_class` 时会记下属于已死 backend 的临时表（temp namespace 已空闲），确认后单独用一个事务 DROP 掉（其他后端还在用的 temp relation 不能动）。

## 一次操作里数据怎么变


看一轮调度的实际流程。

launcher 启动后先 `rebuild_database_list(InvalidOid)`，把每个数据库加入列表并给出初始的 `adl_next_worker`。然后进入循环：`launcher_determine_sleep` 算出要睡多久（基于列表里最近到期时间与 `autovacuum_naptime`），`WaitLatch` 睡去。被唤醒后（可能是超时、也可能是收到信号），它先处理配置重载/关停/信号，再决定要不要启动 worker：如果列表为空但可以立即尝试一个库；否则看列表尾部那个库的 `adl_next_worker` 是否已到期。

到期时它先调 `av_worker_available()`（在 `AutovacuumLock` 下）：要有一个空闲的 worker 槽、且没有另一个 `av_startingWorker` 正卡在启动中（若卡得太久，会清理它并告警）。如果都不满足，就继续睡。满足时进入 `do_start_worker`：它读当前 XID 与 MultiXact、freeze 相关的截止，选出候选数据库（优先后防 XID wraparound 的库；否则从 `pgstat` 数据里找「最久没做 autovacuum」的库），然后加锁把空闲的 `WorkerInfo` 移到 `av_startingWorker`，记录目标库，最后 `SendPostmasterSignal(PMSIGNAL_START_AUTOVAC_WORKER)` 通知 postmaster。launcher 自己继续等，并且会通过共享的 `av_signal` 得知 fork 成功或失败 —— 失败时稍等再试。

postmaster 收到通知后启动一个 worker 子进程（通过 `StartBackgroundWorker`/child slot 机制）。worker 进入 `AutoVacWorkerMain`：装信号（SIGINT 取消当前表的 vacuum，SIGTERM 正常退出，SIGQUIT 放弃）、`InitProcess`、在 `AutovacuumLock` 排他锁下读 `av_startingWorker`、把自己的 `wi_proc` 填上、把它从 starting 移到 `av_runningWorkers`、清空 starting 指针、注册 `FreeWorkerInfo` 退出回调，并唤醒 launcher（告诉它「我起起来了，你可以继续派发别的」）。在连库之前它先 `pgstat_report_autovac(dbid)` 记录本次启动时间（以免一个连不上的库一直被反复选中）。然后 `InitPostgres` 连接目标库，读 XID/MultiXact，进入 `do_autovacuum`：在那里它扫描 `pg_class` 两次、计算候选表与评分、按 urgency 排序、并利用 `AutovacuumScheduleLock`/`av_runningWorkers` 避开已经在处理同一张表的其它 worker；每处理一个表前检查中断与配置重载，获得许可后登记 `wi_tableoid`，执行 VACUUM/ANALYZE，完成后清除标记。结束或出错退出时，`FreeWorkerInfo` 把它归还到空闲槽，并给 launcher 发 `SIGUSR2` 通知（launcher 可能在此时重平衡 cost limit）。

### 一个需要知道的细节：cost limit 的动态平衡

当 `autovacuum_vacuum_cost_limit` 设为 -1（自动）时，PostgreSQL 让**所有**正在运行的 autovacuum worker 共享一个总的 cost limit（默认的值由 GUC 给出），即每个 worker 实际可用的限额 = 总限额 / 活跃 worker 数。这个再平衡发生在 launcher 里：当有 worker 启动、退出（收到 `SIGUSR2`）或配置变化时，launcher 在 `AutovacuumLock` 排他锁下重新计算并写进共享状态（对每个运行中的 `WorkerInfo` 设置它的 `wi_cost_limit`/`wi_cost_delay` 等）。所以「启动/退出一个 worker」不仅改变了并发数，还会改变其它 worker 的速率 —— 这是 launcher 里一个不那么显眼但重要的职责。

## 边界与常见误解


- **误解：launcher 会自己 fork 出 worker 进程。** 不会。launcher 只发 `PMSIGNAL_START_AUTOVAC_WORKER` 给 postmaster，由 postmaster 执行 fork 并管理 child slot；启动失败也是 postmaster 通过共享的 `av_signal` 回报，launcher 再重试。这样进程创建集中在 postmaster，不会出现「双重所有者」。
- **误解：可以有多个 worker 同时处在「正在启动」状态。** 共享内存里只有一个 `av_startingWorker`。这保证「fork 出来的 worker 还没完成连库准备」这个短暂状态只有一个，不会被当作可并发的空闲槽而超额启动；超时后 launcher 会清理它并告警。
- **误解：autovacuum 只做 `VACUUM`。** 它还做 `ANALYZE`、冻结（freeze）相关的维护、以及清理由异常退出的后端遗留下来的孤儿临时表（orphan temp table）。
- **误解：多个 worker 可以同时处理同一张共享表。** `do_autovacuum` 在执行每个表前会检查其它运行中 worker 的 `wi_tableoid`（配合调度锁），如果那张表正被别人处理就跳过它。
- **误解：worker 遇到错误会像 launcher 一样捕获并继续。** 不是。worker 在遇到 ERROR 时记录错误然后退出（`proc_exit`），由 launcher 之后重启一个新的 worker 来替代；launcher 自己才用 `sigsetjmp` 捕获错误并继续循环。
- **误解：worker 的槽位不受限制。** 受 `autovacuum_max_workers`（以及内部的 `autovacuum_worker_slots`）限制；没有空闲槽时 launcher 不会再派发。
- **边界**：本页讲调度——launcher 与 worker 的启动、选择与互斥。单张表的 VACUUM 算法、死元组回收、冻结规则细节、checkpointer 都不在本页。`do_autovacuum` 也只在「挑表、排序、协调」这一层：具体 heap 维护过程见 C 组。

## 关键取舍

- 源码事实：launcher 不直接 fork，而是用 `PMSIGNAL_START_AUTOVAC_WORKER` 请求 postmaster；全局只允许一个 `av_startingWorker`，worker 在完成数据库连接准备前仍占该入口，超时后 launcher 回收并记录 warning。架构推论：把 OS 进程创建集中在 postmaster，并在“启动中”与“运行中”区分状态，避免 worker fork 瞬间把空闲 slot 当成可并发启动；若 launcher 自己 fork，postmaster 的 child-slot 管理与关停/崩溃重启会出现双重所有者。
- 源码事实：`do_start_worker` 在 worker slot 不足时立即返回 InvalidOid；launcher 在 worker slot/starting lock 检查后不再启动，配置同时检查 `autovacuum_max_workers` 与 `autovacuum_worker_slots`。架构推论：以维护延迟换取资源上限与可控并发；若超出可用 slots 仍并发启动，shared worker info 与 proc slots 会越界或压迫正常 backend。
- 源码事实：launcher 的 `AutoVacForkFailed` 分支 sleep 1 秒后重发 postmaster signal；worker ERROR 则清理并退出，launcher 后续再派生替代者。架构推论：短暂 fork 资源故障采用限速重试，避免 busy loop；worker 自身状态复杂时不试图在部分失败状态恢复，而是用进程重启隔离故障，代价是该次收集候选工作丢失。
- 源码事实：`do_autovacuum` 遍历候选表前通过 `AutovacuumScheduleLock` + `AutovacuumLock` 检查其它 `av_runningWorkers` 的 `wi_tableoid`，跳过同时维护的关系；temp table 先检查 owner namespace 状态并在删 orphan 前重新加锁、复核。架构推论：用调度级锁而非每张表一个全局队列，维护成本更低，但每个 worker 的扫描仍可能重复读共享状态；删除 orphan 则宁愿漏过本轮也不冒并发删活表风险。
- 源码事实：launcher 强制维护进程的 search_path 为空、关掉若干用户可设 timeout，并令 stats fetch consistency 为 none；worker 也把 synchronous_commit 降至 local（若原来要求更高）。架构推论：维护任务不应被会话用户设置的路径注入、timeout 或同步备库等待拖住；代价是该后台会话故意不继承普通用户会话的一部分运行配置。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/postmaster/autovacuum.c` | `AutoVacLauncherMain` | 常驻调度循环：建 DB 时间表、处理信号/重载、检查 slot 与 starting 状态后请求 worker，并在 launcher 自身 ERROR 后回收上下文。 |
| `src/backend/postmaster/autovacuum.c` | `do_start_worker` | 对 DB 列表做 wraparound 与统计优先级选择，预留共享 WorkerInfo 并通知 postmaster 派发。 |
| `src/backend/postmaster/autovacuum.c` | `AutoVacWorkerMain` | worker 启动时把 starting entry 变成 running entry、连接选定 DB，并在 ERROR 时清理退出。 |
| `src/backend/postmaster/autovacuum.c` | `do_autovacuum` | 扫 pg_class 收集需维护 relation、过滤孤儿/并发项，排序候选并执行 VACUUM/ANALYZE 命令。 |

- `src/backend/postmaster/autovacuum.c`：`AutoVacLauncherMain`、`AutoVacWorkerMain`、`rebuild_database_list`、`launcher_determine_sleep`、`do_start_worker`、`av_worker_available`、`do_autovacuum`、`FreeWorkerInfo`。
- `src/include/postmaster/autovacuum.h`：autovacuum 的对外接口与共享状态定义。
- `src/backend/postmaster/postmaster.c`：处理 `PMSIGNAL_START_AUTOVAC_WORKER` 并启动 worker 的路径。
- `src/backend/postmaster/pgstat.c`：`pgstat_report_autovac` 等统计。

## 与主核 / AI 的关系


主核没有 PostgreSQL launcher/worker 组成的自动维护调度，也没有按 database/table stat 周期安排 vacuum/analyze 的对应机制。可借鉴把“发现/调度”与“单对象维护”拆成后台 worker 的模式，以及对 XID 风险设置比普通统计更高的优先级；不要将它描述为主核已有的对象回收器。

autovacuum 的调度是「后台自我维护」的一个典型设计：它要周期性地照料每个数据库，但又不让维护本身拖垮正常负载。于是有了「按最久未处理优先」的数据库列表、「一次只允许一个正在启动的 worker」的互斥、多 worker 之间的撞表避让、以及 cost limit 的动态平衡。对自研内核的启发是：后台维护任务往往既有「该做但可以等」的宽限（naptime），又有「必须做否则出危险」的紧迫（XID wraparound 优先于 MultiXact）；调度器要能表达这两种优先级，同时把进程创建集中到单一的监督者（postmaster）那里。

## 参考


- [PostgreSQL 文档：自动清理](https://www.postgresql.org/docs/current/routine-vacuuming.html) —— 说明 autovacuum 的维护目的、冻结与统计收集背景。
- [PostgreSQL 文档：自动清理配置](https://www.postgresql.org/docs/current/runtime-config-autovacuum.html) —— 说明 launcher/worker 的启用、worker 上限与调度配置。
- [PostgreSQL 官方源码：autovacuum launcher 与 worker](https://github.com/postgres/postgres/blob/master/src/backend/postmaster/autovacuum.c) —— 支撑数据库选择、worker slot 登记与候选表处理路径。

- [PostgreSQL 源码：autovacuum.c](https://github.com/postgres/postgres/blob/master/src/backend/postmaster/autovacuum.c)
- [PostgreSQL 文档：routine vacuuming](https://www.postgresql.org/docs/current/routine-vacuuming.html)
- [PostgreSQL 文档：autovacuum 配置](https://www.postgresql.org/docs/current/runtime-config-autovacuum.html)

