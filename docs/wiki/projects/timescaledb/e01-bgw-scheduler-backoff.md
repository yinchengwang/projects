---
project: timescaledb
feature: bgw-scheduler-backoff
title: 每库一个调度器与失败退避
page_type: feature
schema_version: 1
refs:
  - path: src/bgw/scheduler.c
    symbols: [ts_bgw_scheduler_process, start_scheduled_jobs, earliest_wakeup_to_start_next_job, check_for_stopped_and_timed_out_jobs, scheduled_ts_bgw_job_start]
  - path: src/bgw/job_stat.c
    symbols: [calculate_next_start_on_success, calculate_next_start_on_failure, calculate_next_start_on_crash, MAX_INTERVALS_BACKOFF, MAX_FAILURES_MULTIPLIER, ts_bgw_job_stat_mark_start, bgw_job_stat_tuple_mark_end]
  - path: src/bgw/timer.c
    symbols: [ts_timer_wait, ts_timer_get_current_timestamp]
  - path: src/bgw/job.c
    symbols: [ts_bgw_job_run_and_set_next_start, ts_bgw_job_execute]
---
## 一句话职责

每个数据库各起一个调度进程，按 `next_start` 排队启动后台工作进程，并在成功、失败、崩溃三种结局下分别算出下一次启动的时刻。

## 机制是什么

PostgreSQL 的扩展不能自己起线程，只能用 `background worker`（后台工作进程）。TimescaleDB 有大量需要周期性执行的事（压缩、retention、reorder、cagg 刷新），于是它自己造了一层「作业表 + 调度器」。

`src/bgw/README.md` 把设计讲清了：

> Each database in an instance runs it's own scheduler because different databases may run different TimescaleDB extension versions which may require different scheduler logic.

「每库一个调度器」是个关键决定，理由也被明说了：不同库可能装着不同版本的扩展，调度逻辑会因此不同，共享一个调度器就得处理版本并存。

调度器本身也是个后台作业——它是 `ts_bgw_scheduler_process` 里那个 `while` 循环，然后按需 spawn 新的 worker。

**两种时间语义并存**（README 的 Schedules 一节）：

> The scheduler allows you to set a `schedule_interval` for every job. That defines the interval the scheduler will wait after a job finishes to start it again, if the job is successful. If the job fails, the scheduler uses `retry_period` in an exponential backoff to decide when to run the job again.

成功时是「跑完之后等 `schedule_interval`」；失败时是「用 `retry_period` 做指数退避」。这背后有两套更细的分支，`job_stat.c` 里对应四个函数：`calculate_next_start_on_success` 又分 `_fixed` 与 `_drifting`，失败是 `calculate_next_start_on_failure`，崩溃是 `calculate_next_start_on_crash`。

`_fixed` 与 `_drifting` 的区别在于：`calculate_next_start_on_success_fixed` 调 `ts_get_next_scheduled_execution_slot(job, finish_time)`，把下次启动对齐到固定时间槽（适合「每小时整点」这种语义）；`calculate_next_start_on_success_drifting` 只是 `last_finish + schedule_interval`（适合「每小时跑一次、不关心整点」）。选哪个由 `job->fd.fixed_schedule` 决定。

**崩溃计数为什么是「多算」的**，README 专门解释了一段，这是全文最值得咀嚼的地方：

> Note that the number of crashes is an overestimate of the actual number of crashes for a job. This is so that we are conservative and never miss a crash and fail to use the appropriate backoff logic. There is some complexity in ensuring that all crashes are counted. A crash in Postgres causes *all* processes to quit immediately therefore we cannot write anything to the database once any process has crashed. Thus, we must be able to deduce that a crash occurred from a commit that happened before any crash. We accomplish this by committing a changes to the stats table before a job starts and undoing the change after it finishes. If a job crashed, it will be left in an intermediate state from which we deduce that it could have been the crashing process.

也就是说：**崩溃发生时不可能写库**（所有进程一起死），所以只能靠「启动前先提交一条『我开始了』、正常结束后再提交一条『我结束了』」来事后推断。中间状态残留 = 可能崩溃过。副作用是「可能把没崩的算成崩了」，作者认为这是可接受的保守偏差。

`scheduler.c` 里有一个显式的状态机（README 附了 ditaa 图）：

```
      +---------+         +--------+
+---> |SCHEDULED+-------> |DISABLED|
|     +----+----+         +--------+
|          |
|          v
|      +---+----+
+<-----+STARTING|
|      +---+----+
|          |
|          v
|      +---+-------+
+<-----+TERMINATING|
       +-----------+
```

`SCHEDULED` 是稳态，启动时进 `STARTING`（代码里叫 `JOB_STATE_STARTED`），超时则进 `TERMINATING`，worker 退出后回 `SCHEDULED`。`DISABLED` 是终态。

README 结尾诚实地列了两条限制：「The list of jobs to be run is read from the database when the scheduler is first started. We do not update this list if the jobs table changes.」「There is no prioritization for when to run jobs.」

## 怎么实现的

**主循环**是 `ts_bgw_scheduler_process(run_for_interval_ms, bgw_register)`。它的上方有一大段注释，讲的是**内存上下文纪律**，这段值得完整引用：

> The scheduler uses 2 memory contexts for its operation: scheduler_mctx for long-lived objects and scratch_mctx for short-lived objects. After every iteration of the scheduling main loop scratch_mctx gets reset.

> Special care needs to be taken in regards to memory contexts since StartTransactionCommand creates and switches to a transaction memory context which gets deleted on CommitTransactionCommand which switches CurrentMemoryContext back to TopMemoryContext. So operations wrapped in Start/CommitTransactionCommit will not happen in scratch_mctx but will get freed on CommitTransactionCommand.

这段话说的是一个极其容易踩的坑：**事务内存上下文会把你的分配悄悄挪走**。所以代码里每次提交事务后都要显式 `MemoryContextSwitchTo(scratch_mctx)`。

循环体做四件事，顺序固定：

```c
start_scheduled_jobs(bgw_register);
next_wakeup = least_timestamp(next_wakeup, earliest_wakeup_to_start_next_job());
next_wakeup = least_timestamp(next_wakeup, earliest_job_timeout());
pgstat_report_activity(STATE_IDLE, NULL);
ts_timer_wait(next_wakeup);
pgstat_report_activity(STATE_RUNNING, NULL);
CHECK_FOR_INTERRUPTS();
```

`pgstat_report_activity(STATE_IDLE/STATE_RUNNING)` 的两处调用让 `pg_stat_activity` 能显示调度器在等待还是干活——这是给运维的可观测面，成本极低。

退出条件有三个：`quit_time` 到、`ProcDiePending`（SIGTERM）、`ts_shutdown_bgw`。注释还提到 SIGTERM 的常规路径是 `CHECK_FOR_INTERRUPTS` 里的 `die()` 直接死掉，**子进程回收靠 `before_shmem_exit` 回调 `bgw_scheduler_before_shmem_exit_callback`**——这是 PG 的标准善后机制。

若 `ts_guc_restoring` 为真（数据库在恢复中），调度器直接 `terminate_all_jobs_and_release_workers()` 然后 `goto scheduler_exit`——**恢复期间不调度任何作业**，避免和恢复流程抢资源。

`start_scheduled_jobs` 的写法很讲究：`list_copy(scheduled_jobs)` 后 `list_sort(..., cmp_next_start)`，注释写「list_sort does in-place sort - so make a copy and sort that」；然后逐个判断 `sjob->state == JOB_STATE_SCHEDULED && (job_start_diff <= 0 || sjob->next_start == DT_NOBEGIN)`，`DT_NOBEGIN` 表示「尽快跑」（新建作业常见）。

`earliest_wakeup_to_start_next_job` 是「下次该醒在什么时候」的计算，它有一处细节：

```c
if (start < now)
{
    /* if the start is less than now, this means we tried and failed to start it already, so
     * use the retry period */
    start = TimestampTzPlusMilliseconds(now, START_RETRY_MS);
}
```

`START_RETRY_MS` 定义为 1 秒。这条分支防止「启动失败 → 立刻重试 → 又失败」的忙等。

`scheduled_ts_bgw_job_start` 有一段注释说明了为什么它不能在事务里跑：

> To correctly count crashes we need to mark the start of a job in a separate txn before we kick off the actual job. Thus this function cannot be run from within a transaction.

实现上它先 `scheduled_bgw_job_transition_state_to(sjob, JOB_STATE_STARTED)`（内部会 `ts_bgw_job_stat_mark_start` 并提交），再 `WaitForBackgroundWorkerStartup`；返回 `BGWH_STOPPED` 说明 worker 已经跑完了（极快的作业），于是直接 `scheduled_bgw_job_transition_state_to(sjob, JOB_STATE_SCHEDULED)` 回到稳态——**一个作业可能在同一轮里就被判定完成**。

`check_for_stopped_and_timed_out_jobs` 处理 worker 的三种归宿：`BGWH_POSTMASTER_DIED` 触发 `bgw_scheduler_on_postmaster_death`；`BGWH_STARTED` 时检查 `now >= sjob->timeout_at`，超时就打 `WARNING` / `"terminating background worker %s due to timeout"` 并转到 `JOB_STATE_TERMINATING`；`BGWH_STOPPED` 时开事务、标结束、清句柄。

`calculate_next_start_on_failure` 的退避公式值得逐行看：

```c
float8 multiplier = (consecutive_failures > MAX_FAILURES_MULTIPLIER ? MAX_FAILURES_MULTIPLIER : consecutive_failures);
ival = retry_period * multiplier;
ival_max = schedule_interval * MAX_INTERVALS_BACKOFF;
if (ival > ival_max) ival = ival_max;
ival = ival * (1.0 + jitter);
```

常量是 `MAX_INTERVALS_BACKOFF 5`、`MAX_FAILURES_MULTIPLIER 20`（`job_stat.c` 顶部的 `#define`）。注释说明了两个上限的理由：`MAX_INTERVALS_BACKOFF` 防止「把下次启动时间推到时间戳越界」，`MAX_FAILURES_MULTIPLIER` 防止「无限期拖延」。抖动来自 `calculate_jitter_percent`：`return ldexp((double)(16 - (int)(percent % 32)), -7);`，注释写「returns a number in the range [-0.125, 0.125]」，目的写在 `calculate_next_start_on_failure` 里——「Add some random jitter to prevent stampeding-herds, interval will be within about +-13%」。

失败计算里还有 `BeginInternalSubTransaction("next start on failure")` 加 `PG_TRY`，`volatile` 修饰那些要跨 `longjmp` 存活的局部变量——这是 PG 里处理「可能抛错的计算」的标准写法。

`ts_bgw_job_run_and_set_next_start` 是作业执行侧的包装：`mark` 为真时 `ts_bgw_job_stat_mark_start` / `mark_end`，`atomic` 为真时把整段包进一个事务。里面有一条注释提醒：「Note that setting next_start explicitly from this function will override any backoff calculation due to failure.」——优先级的语义写在调用点，而不是藏在日历计算里。

## 关键取舍

**源码事实：** `src/bgw/README.md` 写「Each database in an instance runs it's own scheduler」、写崩溃计数「is an overestimate of the actual number of crashes」并用「committing a changes to the stats table before a job starts and undoing the change after it finishes」来实现「事后推断」；`job_stat.c` 顶部 `#define MAX_INTERVALS_BACKOFF 5`、`#define MAX_FAILURES_MULTIPLIER 20`；`calculate_jitter_percent` 返回 `[-0.125, 0.125]`，注释写「to prevent stampeding-herds」；`scheduler.c` 的 `START_RETRY_MS` 是 1 秒，注释解释这是「tried and failed to start it already」的兜底；`ts_bgw_scheduler_process` 上方有大段注释解释 `StartTransactionCommand` 会切换内存上下文。

**架构推论：** 「启动前提交、结束后撤销」这套做法是把**不可原子的事实变成可推断的事实**。既然崩溃时不能写库，那就把「我开始了」这个事实提前写死；崩溃后从残留状态推断。这个模式在分布式系统里叫「租约」或「心跳」，这里是它的最小形态。

**架构推论：** 崩溃计数「宁可多算不可少算」是典型的**保守偏差**。多算的代价是失败作业退避得久一点；少算的代价是崩溃作业快速重启、可能反复崩。选前者是把「稳定性」排在「恢复速度」前面。

**架构推论：** 「每库一个调度器」用进程数换版本隔离。一个实例有 100 个装了扩展的库就是 100 个调度进程，每个都要维持自己的 `scheduled_jobs` 列表——内存成本线性增长，但避免了「不同版本调度逻辑共存」这个几乎无解的复杂度。

**架构推论：** 两条已知限制（不热更新作业列表、无优先级）说明这是**有意的最小实现**。不热更新意味着 DDL 改作业后要重启调度器；无优先级意味着所有作业平等竞争。两者都指向同一个取舍：先保证正确、再谈调度质量。

**而有一处主核明显更强：** 不存在「恢复期间不能写库」这条死路。。 主核 `engine/db/` 的 WAL 是自持的，`wal_append_xid` 与 `mvcc_visible` 让「作业状态」也能像普通数据一样先进 WAL；即使进程崩溃，恢复时能精确重放到「作业开始了但没结束」这条记录并做真正的判断，不需要靠「多算崩溃次数」这种保守估计。TimescaleDB 之所以只能靠推断，是因为它**不能在 PG 崩溃后写任何东西**——那是宿主的边界，不是设计的失误。这是「扩展式」与「自研内核」在崩溃一致性上最本质的差距：**自研内核可以把恢复语义写进 WAL，扩展只能把恢复语义写进事后推断。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/bgw/scheduler.c` | `ts_bgw_scheduler_process` | 调度主循环（双内存上下文 + 定时唤醒） |
| `src/bgw/scheduler.c` | `start_scheduled_jobs` | 按 next_start 排序后逐个启动 |
| `src/bgw/scheduler.c` | `earliest_wakeup_to_start_next_job` | 算下次唤醒时刻（含 1 秒重试兜底） |
| `src/bgw/scheduler.c` | `check_for_stopped_and_timed_out_jobs` | worker 归宿与超时终止 |
| `src/bgw/scheduler.c` | `scheduled_ts_bgw_job_start` | 启动单个作业（必须在事务外） |
| `src/bgw/job_stat.c` | `MAX_INTERVALS_BACKOFF` / `MAX_FAILURES_MULTIPLIER` | 退避的两个上限（5 与 20） |
| `src/bgw/job_stat.c` | `calculate_next_start_on_success` | 成功路径，分 fixed / drifting |
| `src/bgw/job_stat.c` | `calculate_next_start_on_failure` | 线性退避 + 上限 + 抖动 |
| `src/bgw/job_stat.c` | `calculate_next_start_on_crash` | 崩溃路径（依赖残留的中间状态） |
| `src/bgw/job_stat.c` | `ts_bgw_job_stat_mark_start` | 启动前提交「我开始了」 |
| `src/bgw/job_stat.c` | `bgw_job_stat_tuple_mark_end` | 结束时标记结局 |
| `src/bgw/timer.c` | `ts_timer_wait` | 单调时间等待（含 latch） |
| `src/bgw/timer.c` | `ts_timer_get_current_timestamp` | 当前时间戳 |
| `src/bgw/job.c` | `ts_bgw_job_run_and_set_next_start` | 执行包装（mark + atomic） |
| `src/bgw/job.c` | `ts_bgw_job_execute` | 作业执行入口与错误处理 |

## 参考

- [TimescaleDB 源码：bgw README](https://github.com/timescale/timescaledb/blob/main/src/bgw/README.md)
- [TimescaleDB 源码：scheduler.c](https://github.com/timescale/timescaledb/blob/main/src/bgw/scheduler.c)
- [TimescaleDB 源码：job_stat.c](https://github.com/timescale/timescaledb/blob/main/src/bgw/job_stat.c)
- [TimescaleDB 官方文档：自动化策略与作业](https://docs.timescale.com/use-timescale/latest/automation/)
- [PostgreSQL 文档：Background Worker Processes](https://www.postgresql.org/docs/current/bgworker.html)

## 与主核 / AI 的关系

**扩展式时序 vs 自研内核：崩溃一致性是这两类系统差距最大的一个维度。**

TimescaleDB 的调度器**不能在崩溃后写任何东西**——PG 崩了所有进程一起死，`_PG_init` 都没机会再跑。所以它只能靠「启动前提交一条记录」在事后推断。这个约束直接导致了 README 里那句「the number of crashes is an overestimate」——它不是一个实现缺陷，而是**在宿主边界内的最优解**。

主核 `engine/db/` 的 WAL 是自持的。一个作业的开始可以写成一条普通 WAL 记录（像 `wal_append_xid` 那样带 xid），恢复时精确重放，于是「这个作业开始了但没结束」是**确定的事实**而不是推断。这是真正的差距：**自研内核能把恢复语义写进 WAL，扩展只能把恢复语义写进启发式。**

**第二处差别在「进程模型」。** TimescaleDB 的调度器是一个 PG 后台工作进程，它 spawn 更多后台工作进程，全靠 PG 的 `background worker` 框架（`RegisterBackgroundWorker` / `WaitForBackgroundWorkerStartup` / `GetBackgroundWorkerPid`）。这套框架的好处是资源受 PG 管理（`max_worker_processes` 限制、`pg_stat_activity` 可见），坏处是**没有任何线程池**——每个作业一个进程，开销是进程级的。主核是嵌入式内核，作业可以用线程或者干脆在主循环里做（`ts_seal` 就可以在写路径上同步触发），没有进程开销。

**第三处差别在「调度语义的灵活性」。** TimescaleDB 用 `fixed_schedule` 布尔字段在「对齐时间槽」与「按完成时间漂移」之间二选一。主核的 `ts_ttl` / `ts_seal` 没有「调度」概念，它们是数据驱动的（写入触发封窗、读时触发过期检查）——**不需要调度器**，因为它们没有「按时间做某件事」的需求。

**第四处差别在「可观测」。** TimescaleDB 有 `job_stats` 表、`scheduled_bgw_job_transition_state_to` 的状态机、`pgstat_report_activity`，可观测面相当完整。主核不需要作业调度，自然也没有这一层——这里 TimescaleDB 更强，但它是为「必须做作业调度」付出的必要成本。

对 agent 工程的启示有五条。其一，**对不可原子的事实做保守推断**：既然崩溃时不能写库，就用「预留中间状态」代替，并接受偏差方向。其二，**偏差要选「安全的那一侧」**：多算崩溃只会退避久一点，少算会反复崩。其三，**上限是必须的**：`MAX_INTERVALS_BACKOFF` 与 `MAX_FAILURES_MULTIPLIER` 防止时间戳越界与无限拖延。其四，**抖动是低成本的保护**：`[-0.125, 0.125]` 的随机抖动几乎零代价，却能避免所有作业同时醒来。其五，**事务会偷走你的内存上下文**：`StartTransactionCommand` 之后必须显式 `MemoryContextSwitchTo`，这条坑在 PG 扩展里出现频率极高，值得写进注释与文档。
