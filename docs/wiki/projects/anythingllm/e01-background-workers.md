---
project: anythingllm
feature: background-workers
title: 后台任务与定时执行
page_type: feature
schema_version: 1
refs:
  - path: server/utils/BackgroundWorkers/index.js
    symbols: [BackgroundService, boot, jobs, enqueueScheduledJob, addScheduledJob, removeScheduledJob, syncScheduledJob, spawnWorker]
---
## 一句话职责

统一管理定时后台任务：把 cron 调度与子进程执行解耦，用 PQueue 控制并发，并确保每个任务同时只有一个在途运行。

## 机制是什么

`BackgroundService`（478 行）是 AnythingLLM 的后台任务单例。它管理两类工作：

1. **Bree 常驻任务**：`#alwaysRunJobs` 有三个（清理孤儿文档 12hr、清理生成文件 8hr、清理生成图片 9hr）；`#memoryJobs`（extract-memories，默认 3hr）和 `#documentSyncJobs`（sync-watched-documents，1hr）按设置开关；
2. **ScheduledJob 定时任务**：来自数据库的 `scheduled_jobs`，用 `later.setInterval` 的进程内 cron 定时器 + `PQueue` 并发控制 + Bree worker 子进程执行。

关键设计在 251–269 行的长注释里：**Bree 把调度与 worker 生成紧耦合——cron 一触发就直接 `run()` 派生子进程，无法拦截**。所以他们自己用 `later.setInterval` 管理定时，把任务先放进 `PQueue` 做全局并发控制，再派生 worker。per-job 去重不放在进程内存，而是放在数据库：`scheduled_job_runs` 里任何非终态（queued/running）行都表示有在途运行，`ScheduledJobRun.start()` 原子地检查+插入 `queued` 行。

`later.date.UTC()` 强制 UTC 解释 cron，注释说这保证容器环境下时区一致。

## 怎么实现的

`boot()` 先查 `DocumentSyncQueue.enabled()` 与 `SystemSettings.autoMemoriesEnabled()` 决定常驻任务集合，再 `ScheduledJobRun.failOrphanedRuns()` 把上次崩溃遗留的运行标记失败，然后构造 Bree 与 Graceful 并启动。

`#bootScheduledJobs()` 只在单用户模式注册定时任务（`if (await SystemSettings.isMultiUserMode()) return`），对每个 enabled job 调 `ScheduledJob.recomputeNextRunAt(job.id)` 再 `addScheduledJob(job)`。

`addScheduledJob(job)` 先 `removeScheduledJob(job.id)` 清旧 timer，再 `later.setInterval(() => this.enqueueScheduledJob(job.id), ScheduledJob.parseCron(job.schedule))`。`syncScheduledJob(jobId)` 处理更新：递增 `#scheduledJobVersions` 版本号、`removeScheduledJob`（会杀掉在途 worker）、`ScheduledJobRun.cancelQueuedForJob` 取消排队运行、再二次 `removeScheduledJob`（防止取消期间有 worker 启动），最后按新配置重新 add。

`enqueueScheduledJob(jobId)` 是并发安全的核心：先检查 `stale()`（版本号是否变化）、检查多用户模式、`ScheduledJobRun.start(jobId)` 原子占位（null 表示已有在途运行，直接跳过），再检查一次 stale，最后 `this.#scheduledJobQueue.add(async () => {...})`。队列任务里若 stale 则 `ScheduledJobRun.kill(run.id)`；否则 `#runScheduledJobWorker` 派生 worker 并等待退出，异常时 `failIfNotTerminal`。

`spawnWorker(scriptPath)` 用 `bree.add({name: jobId, path})` + `bree.run(jobId)`，jobId 是 `${basename}-${Date.now()}`。`#runScheduledJobWorker` 通过 `worker.send({ jobId, runId })` 传 payload，监听 exit：SIGTERM 视为正常退出并 `ScheduledJobRun.kill(runId)`（注释解释 Windows 不跑 SIGTERM handler，所以在父进程 finalize）。

## 关键取舍

**源码事实：** `server/utils/BackgroundWorkers/index.js`（478 行）的 `BackgroundService`；`later.date.UTC()` 注释「Use UTC time for cron interpretation... regardless of server timezone (e.g., when running in containers)」；251–269 行注释「Bree tightly couples scheduling with worker spawning... We manage our own cron timers (via later.setInterval) to decouple scheduling from execution so we can route jobs through p-queue for global concurrency control」；「Per-job dedup lives in the database, not in process memory」；`#bootScheduledJobs` 注释「Scheduled jobs are only available in single-user mode」；`syncScheduledJob` 里二次 `removeScheduledJob` 注释「A waiting worker may have started while cancellation was in flight」；`#runScheduledJobWorker` 里 SIGTERM 处理注释「Windows terminates the child without running its SIGTERM handler, so finalize the run here」。

**架构推论：** 「调度与执行解耦」绕开 Bree 的限制，换来并发控制与去重，代价是要自己管理定时器、版本与 worker 生命周期。

**架构推论：** 「去重放数据库」让多实例部署也能保证 per-job 单飞，比进程内存 Map 更可靠。

**架构推论：** 「版本号 stale 检查」防止配置更新后旧定时器派生的 worker 写脏数据，是对异步竞态的仔细防御。

**架构推论：** 「SIGTERM 父进程 finalize」是对跨平台差异的迁就，把清理责任放在可靠的一侧。

**而有一处主核明显更强：「后台任务状态要可查询」。** 这里用 `PQueue`、私有 Map、数据库行管理状态，但没有像 PG `pg_stat_activity` / `pg_locks` 那样的统一视图回答「现在有哪些任务在跑、等什么、锁在哪」——**agent 的运行态可观测性不足**。

对 agent 工程最直接的价值有五条。其一，**「调度与执行解耦」**：agent 的任务排队要可控。其二，**「去重放持久层」**：agent 的长任务要跨实例单飞。其三，**「并发控制显式化」**：agent 的并行调用要有限流。其四，**「配置更新失效在途任务」**：agent 的任务变更要安全。其五，**「运行状态可查询」**：agent 的后台执行要可观测。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/utils/BackgroundWorkers/index.js` | `BackgroundService` | 后台任务单例（478 行） |
| `server/utils/BackgroundWorkers/index.js` | `boot` / `jobs` | 启动与任务集合装配 |
| `server/utils/BackgroundWorkers/index.js` | `addScheduledJob` / `syncScheduledJob` | cron 注册与更新失效 |
| `server/utils/BackgroundWorkers/index.js` | `enqueueScheduledJob` | 原子占位与队列入队 |
| `server/utils/BackgroundWorkers/index.js` | `removeScheduledJob` / `spawnWorker` | 取消与子进程派生 |

## 参考

- [AnythingLLM 源码仓库](https://github.com/Mintplex-Labs/anything-llm)
- [后台任务源码](https://github.com/Mintplex-Labs/anything-llm/blob/master/server/utils/BackgroundWorkers/index.js)
- [Bree 任务调度器](https://github.com/breejs/bree)
- [PostgreSQL pg_stat_activity 文档](https://www.postgresql.org/docs/current/monitoring-stats.html#MONITORING-PG-STAT-ACTIVITY-VIEW)

## 与主核 / AI 的关系

`BackgroundService` 与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**后台执行如何调度、去重、并保证一致性**」这个问题上同构。

**「调度与执行解耦」对应 PG 的 `Postmaster` 与 `Backend`。** postmaster 只负责派生后端进程，不执行查询；这里 `later.setInterval` 只负责触发，PQueue + Bree worker 负责执行——**「触发器不做重活」**同构。

**「数据库去重」对应 PG 的咨询锁与 `pg_locks`。** `ScheduledJobRun.start()` 原子占位等价于 `pg_try_advisory_lock`：多个实例竞争同一个锁，只有一个成功——**「单飞要落在共享状态上」**。

**「PQueue 并发控制」对应 PG 的 `max_parallel_workers`。** 两者都限制并行执行量，避免资源耗尽。

**「版本 stale 检查」对应 PG 的 `snapshot` 与 MVCC 可见性。** 配置更新后旧快照不能写回，与 MVCC 保证事务看到一致视图同构。

**「运行状态不可查询」是差距。** PG 有 `pg_stat_activity.wait_event_type`、`pg_locks`、`pg_stat_progress_*` 视图；这里只有日志与数据库行，缺统一运行态视图。

对 agent 工程的价值：其一，**「调度执行解耦」**：排队可控。其二，**「去重放持久层」**：跨实例单飞。其三，**「并发显式限流」**：并行调用可控。其四，**「变更失效在途」**：配置更新安全。其五，**「运行态可查询」**：后台执行可观测。
