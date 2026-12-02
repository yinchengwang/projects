---
project: weaviate
feature: replication-wal-queue
title: 复制协调与异步队列
page_type: feature
schema_version: 1
refs:
  - path: usecases/replica/coordinator.go
    symbols: [coordinator, NewWriteCoordinator, NewReadCoordinator, broadcast, commitAll, Pull]
  - path: adapters/repos/db/queue/queue.go
    symbols: [DiskQueue, Push, DequeueBatch, chunkFilePattern]
  - path: adapters/repos/db/queue/scheduler.go
    symbols: [Scheduler, Schedule, dispatchQueue, compressTasks]
  - path: adapters/repos/db/queue/worker.go
    symbols: [Worker, isPermanent]
---
## 一句话职责

用两阶段 prepare/commit 协调跨副本写，并用磁盘持久化的 chunk 队列异步执行向量索引等后台任务。

## 机制是什么

`usecases/replica/coordinator.go`（636 行）的 `coordinator[T,R]` 是泛型复制协调器：持有 `Client`、`Router`、`Class`/`Shard`/`TxID`、退避参数。`NewWriteCoordinator` / `NewReadCoordinator` 分别给 replicator 与 finder 用。

写路径是**两阶段提交**：

- `broadcast`（112 行）注释「first phase of a two-phase commit」：向所有副本并发发 `readyOp`（`enterrors.GoWrapper` 包装 goroutine），按 `level`（一致性级别）计数，达到 level 后把缓存的 active 结果送出；若 `level > 0` 仍未达标，向所有节点发 `Abort`，返回 `prepareAbortError`（`NewNotEnoughReplicasErrorWithCounts(required, len(actives), errors.Join(replicaErrs...))`）。
- `commitAll`（198 行）注释「second phase of a two-phase commit」：对 prepare 成功的副本调 `commitOp`，用 `atomic.Int32` 计成功数、回调里带 `abortErr`。
- 读路径 `Pull` / `pull` 带退避：默认初始 250ms、最大 128s；`isLimitRefusal` / `limitFromRefusal` 把 usage-limit 拒绝与普通错误区分。

**异步队列在 `adapters/repos/db/queue/`**：包注释说「Queue package implements a queue system for background operations using disk storage...stores tasks in chunk files on disk, allowing for efficient handling of large volumes of tasks without consuming excessive memory」。这正是**异步向量索引**的落点：对象写入后立即返回，向量建索引任务落盘队列。

`DiskQueue`（`queue.go`，2157 行）用 `chunk-%d.bin`（`chunkFileFmt`）、magic `WV8Q`、`chunkHeaderSize = len(magic)+1+8`；`chunkFilePattern` 锚定正则避免 `.processed`/`.corrupt` 派生文件被误认。`Push` 写记录，`DequeueBatch` 读一个批次，`checkIfStale` 处理半满 chunk（默认 100ms 后调度）。

## 怎么实现的

`Scheduler`（`scheduler.go`，791 行）默认 worker 数是 `GOMAXPROCS(0)-1`，`ScheduleInterval` 默认 1s、`RetryInterval` 默认 5s（都可用 `QUEUE_SCHEDULER_INTERVAL` / `QUEUE_RETRY_INTERVAL` 环境变量覆盖，`intervalFromEnv` 严格校验非正/非法值）。`Schedule` 定期扫队列，`dispatchQueue` 出队，`sendToAvailableWorker` 分发，`compressTasks` 把同 docID 的多个操作压成一个（**异步索引的典型优化**）。

`Worker`（`worker.go`，112 行）的 `do` 有完整失败语义：

- panic 时 `recover()` 并 `batch.Cancel()`——注释说 worker goroutine 永不重启，不 cancel 会让 active tasks gauge 卡住、队列再也不会被调度；
- `isPermanent(err)` 为真时丢弃失败任务（记 `permanent errors, discarding...`），否则 `batch.Cancel()` 让整批在下一轮重放——「a failing queue does not hold the worker」。

`task.go` 定义 `Task` 接口（`Op()`/`Key()`/`Execute(ctx)`）、`Batch.Done()`/`Cancel()`。恢复测试覆盖 torn chunk、corrupt header、canceled batch replay 等场景。

## 关键取舍

**源码事实：** `usecases/replica/coordinator.go`（636 行）`broadcast` 注释「first phase of a two-phase commit」，`commitAll` 注释「second phase」，退避常量 `defaultBackOffInitialInterval=250ms` / `defaultBackOffMaxElapsedTime=128s`。`adapters/repos/db/queue/queue.go`（2157 行）`magicHeader="WV8Q"`、`chunkFilePattern` 锚定、默认 chunk 10MB / stale 100ms。`adapters/repos/db/queue/scheduler.go`（791 行）worker 默认 `GOMAXPROCS(0)-1`，间隔可环境变量覆盖。`adapters/repos/db/queue/worker.go`（112 行）panic 时 `batch.Cancel()` 注释说明 gauge 会卡死。

**架构推论：** 「两阶段提交 + 一致性级别」让 QUORUM/ONE/ALL 可配，代价是 prepare 阶段要缓存 active 列表并在失败时广播 Abort。

**架构推论：** 「磁盘队列」把异步索引从内存解耦，进程重启后可继续，代价是 chunk 恢复逻辑复杂（torn/corrupt/processed 三类）。

**架构推论：** 「compressTasks」合并重复 docID 操作减少索引工作量，代价是需要定义操作合并语义。

**架构推论：** 「可恢复错误整批重放」简化正确性，代价是重复执行——任务需幂等。

**而有一处主核明显更强：复制状态可查询。** PG 有 `pg_stat_replication.sent_lsn/replay_lsn`、`pg_stat_wal_receiver`、`pg_locks`；Weaviate 的副本协调与队列深度只有 Prometheus metrics，缺少 SQL 级状态视图。

对 agent 的五条启示：其一，跨节点写用 prepare/commit 两阶段；其二，后台任务落盘可重启恢复；其三，重复任务要幂等；其四，worker panic 必须释放批次；其五，队列深度与复制进度要可观测。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `usecases/replica/coordinator.go` | `coordinator` | 泛型复制协调器 |
| `usecases/replica/coordinator.go` | `NewWriteCoordinator` | 写协调器构造 |
| `usecases/replica/coordinator.go` | `NewReadCoordinator` | 读协调器构造 |
| `usecases/replica/coordinator.go` | `broadcast` | 两阶段提交第一阶段 |
| `usecases/replica/coordinator.go` | `commitAll` | 两阶段提交第二阶段 |
| `usecases/replica/coordinator.go` | `Pull` | 带退避的读修复 |
| `adapters/repos/db/queue/queue.go` | `DiskQueue` | 磁盘持久化任务队列 |
| `adapters/repos/db/queue/queue.go` | `Push` | 写任务记录 |
| `adapters/repos/db/queue/queue.go` | `DequeueBatch` | 出队一批任务 |
| `adapters/repos/db/queue/queue.go` | `chunkFilePattern` | chunk 文件锚定匹配 |
| `adapters/repos/db/queue/scheduler.go` | `Scheduler` | 调度器 |
| `adapters/repos/db/queue/scheduler.go` | `Schedule` | 周期扫描队列 |
| `adapters/repos/db/queue/scheduler.go` | `dispatchQueue` | 分派队列批次 |
| `adapters/repos/db/queue/scheduler.go` | `compressTasks` | 同 docID 任务压缩 |
| `adapters/repos/db/queue/worker.go` | `Worker` | 执行 worker |
| `adapters/repos/db/queue/worker.go` | `isPermanent` | 永久/可恢复错误分类 |

## 参考

- [Weaviate 源码：usecases/replica/coordinator.go](https://github.com/weaviate/weaviate/blob/main/usecases/replica/coordinator.go)
- [Weaviate 源码：adapters/repos/db/queue](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/queue)
- [两阶段提交协议概述](https://en.wikipedia.org/wiki/Two-phase_commit_protocol)
- [PostgreSQL 复制监控文档](https://www.postgresql.org/docs/current/monitoring-stats.html#MONITORING-PG-STAT-REPLICATION-VIEW)

## 与主核 / AI 的关系

复制协调与异步队列与主核（多模态数据库内核 `engine/db/`）在「**写如何安全到达多副本、后台任务如何可靠执行**」这个问题上同构。

**其一，两阶段提交 vs 2PC/同步复制。** `broadcast`/`commitAll` 对应 PG 的同步 standby 与 `synchronous_standby_names` 的 quorum 提交。

**其二，一致性级别 vs `synchronous_commit`。** `level` 参数对应 PG 的 `synchronous_commit=on/off/remote_apply` 语义。

**其三，磁盘队列 vs WAL + background worker。** `DiskQueue` 的 chunk 对应 PG 的 WAL 段 + `autovacuum` worker——**持久化任务再后台消费**。

**其四，批次重放 vs 事务回滚。** `batch.Cancel()` 整批重放对应 PG 的 `ROLLBACK` 后重试；需要幂等。

**其五，队列深度 vs `pg_stat_activity`。** Prometheus metrics 对应 PG 的 `pg_stat_activity.wait_event_type` 展示等待状态，但缺少 per-task 视图。

**而有一处主核明显更强：复制与等待状态可查询。** PG 的 `pg_stat_replication`、`pg_stat_activity.wait_event_type`、`pg_locks` 提供 SQL 级视图；Weaviate 只有 metrics 与日志。

对 agent 的五条启示：其一，跨节点写用两阶段；其二，后台任务落盘可恢复；其三，任务要幂等；其四，worker panic 要释放批次；其五，队列深度与复制进度可观测。
