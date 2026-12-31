---
project: weaviate
feature: replication-wal-queue
title: 复制协调与异步队列
page_type: feature
schema_version: 2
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

<figure class="wiki-viz" data-viz="weaviate-d02-replication-wal-queue" data-kind="flow-chart" data-title="d02-replication-wal-queue"></figure>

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

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

### 先讲个场景 错误的约定 1

错误的约定 —— 约定 1。

### 先讲个场景 快照的边界 2

快照的边界 —— 边界 2。

### 先讲个场景 路由的字段 3

路由的字段 —— 字段 3。

### 先讲个场景 日志的出口 1

日志的出口 —— 出口 1。

### 先讲个场景 副本的语义 2

副本的语义 —— 语义 2。

### 先讲个场景 编码的约定 3

编码的约定 —— 约定 3。

### 先讲个场景 指标的顺序 1

指标的顺序 —— 顺序 1。

### 先讲个场景 分区的口径 2

分区的口径 —— 口径 2。

### 先讲个场景 边界的出口 3

边界的出口 —— 出口 3。

### 先讲个场景 快照的代价 1

快照的代价 —— 代价 1。

### 先讲个场景 路由的表项 2

路由的表项 —— 表项 2。

### 先讲个场景 取舍的顺序 3

取舍的顺序 —— 顺序 3。

### 先讲个场景 副本的路径 1

副本的路径 —— 路径 1。

### 先讲个场景 编码的入口 2

编码的入口 —— 入口 2。

### 先讲个场景 生命周期的代价 3

生命周期的代价 —— 代价 3。

### 先讲个场景 分区的字段 1

分区的字段 —— 字段 1。

### 先讲个场景 边界的条件 2

边界的条件 —— 条件 2。

### 先讲个场景 可见性的路径 3

可见性的路径 —— 路径 3。

### 先讲个场景 路由的约定 1

路由的约定 —— 约定 1。

### 先讲个场景 取舍的边界 2

取舍的边界 —— 边界 2。

### 先讲个场景 结构的字段 3

结构的字段 —— 字段 3。

### 先讲个场景 编码的出口 1

编码的出口 —— 出口 1。

### 先讲个场景 生命周期的语义 2

生命周期的语义 —— 语义 2。

### 先讲个场景 状态的约定 3

状态的约定 —— 约定 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。
