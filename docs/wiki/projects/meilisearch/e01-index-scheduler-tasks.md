---
project: meilisearch
feature: index-scheduler-tasks
title: 任务队列与调度 tick
page_type: feature
schema_version: 1
refs:
  - path: crates/index-scheduler/src/lib.rs
    symbols: [IndexScheduler, TickOutcome, register]
  - path: crates/index-scheduler/src/scheduler/mod.rs
    symbols: [Scheduler, tick]
  - path: crates/index-scheduler/src/scheduler/create_batch.rs
    symbols: [Batch, IndexOperation]
---
## 一句话职责

所有写请求先变成任务落盘，再由一个独立线程的 `tick` 循环把它们合成批次、执行、回写状态；读请求永远不排队。

## 机制是什么

Meilisearch 的写路径是彻底的异步任务模型。`IndexScheduler` 有两条队列（`queue::tasks::TaskQueue` 与 `queue::batches::BatchQueue`），`register` 把请求变成一个 `Task` 落盘并唤醒调度线程：

```rust
pub fn register(&self, kind: KindWithContent) -> Result<Task> {
    self.register_with_custom_metadata_and_network(kind, None, None, None)
}
```

`register_with_custom_metadata_and_network` 里有三道门：

1. **队列水位门**：

```rust
if !matches!(&kind, KindWithContent::TaskDeletion { tasks, .. } | KindWithContent::TaskCancelation { tasks, .. } if !tasks.is_empty())
    && (self.used_size_with_txn(&wtxn)? * 100) / self.env.info().map_size as u64
        > TASK_SCHEDULER_SIZE_THRESHOLD_PERCENT_INT
{
    return Err(Error::NoSpaceLeftInTaskQueue);
}
```

`TASK_SCHEDULER_SIZE_THRESHOLD_PERCENT_INT = 40`——任务库用量超过 40% 就拒绝新任务，但**删除与取消任务永远放行**，否则用户无法自救（删任务本身要写库）。

2. **失败清理门**：提交失败时 `self.queue.delete_persisted_task_data(&task)`，注释说「If it fails and data was associated with the task, it tries to delete the associated data」——文档数据先于任务落盘，提交失败必须回滚那些数据。

3. **唤醒门**：成功后 `self.scheduler.waker.send(ModifiedTasks::Some { ids: ... })`。调度线程阻塞在 `wake_up.blocking_recv()` 上，收到信号才 tick。

`TickOutcome` 只有三态，注释把每个的含义写死：

```rust
pub enum TickOutcome {
    /// The scheduler should immediately attempt another `tick`.
    TickAgain(u64),
    /// The scheduler should wait for an external signal before attempting another `tick`.
    WaitForSignal,
    /// The scheduler exits the run-loop and will never process tasks again
    StopProcessingForever,
}
```

而 `run` 的循环体对这些三态各有处理，并且**用 `catch_unwind` 包住 `tick`**：

```rust
match catch_unwind(AssertUnwindSafe(|| run.tick())) {
    Ok(Ok(TickOutcome::TickAgain(_))) => (),
    Ok(Ok(TickOutcome::WaitForSignal)) => match run.scheduler.wake_up.blocking_recv() { ... }
    Ok(Ok(TickOutcome::StopProcessingForever)) => break,
    Ok(Err(e)) => { if !e.is_recoverable() { std::thread::sleep(Duration::from_secs(10)); } }
    Err(_panic) => { tracing::error!("Internal error: Unexpected panic in the `IndexScheduler::run` method."); }
}
```

`RecvError::Lagged(_)` 分支特别值得读：注释说「The receiver lost messages as it was lagging behind the senders. We definitely received a message in this case, so we will tick again.」——广播通道丢消息是**继续 tick** 而不是报错，因为 tick 自己会追赶。

`Scheduler` 结构体本身是一包配置：`autobatching_enabled`、`max_number_of_batched_tasks`、`batched_tasks_size_limit`、`must_stop_processing`、`wake_up` / `waker`。它的 `new` 里有一行关键初始化：

```rust
// we want to start the loop right away in case meilisearch was ctrl+Ced while processing things
let _ = waker.send(ModifiedTasks::StartProcessing).unwrap();
```

——**启动即发一条信号**，让崩溃后残留的 processing 任务能被重新拾起。

## 怎么实现的

`tick` 的文档注释把六个步骤列成编号列表，实现与之一一对应：

```rust
/// 1. See if we need to cleanup the task queue
/// 2. Find the next batch of tasks to be processed.
/// 3. Update the information of these tasks following the start of their processing.
/// 4. Update the in-memory list of processed tasks accordingly.
/// 5. Process the batch:
///    - perform the actions of each batched task
///    - update the information of each batched task following the end of their processing.
/// 6. Reset the in-memory list of processed tasks.
```

实现上先起写事务做 `cleanup_task_queue`（把已完成的旧任务挪走），提交后再开读事务 `create_next_batch`。若没批次可做，就把 `previous_processing_batch` 放回并返回 `WaitForSignal`——**这一步保证「没有进展的批次不会被持久化」**。

有批次时，处理跑在一个**scoped 线程**里，且把 panic 转成错误：

```rust
let handle = std::thread::Builder::new()
    .name(String::from("batch-operation"))
    .spawn_scoped(s, move || cloned_index_scheduler.process_batch(batch, processing_batch, p, &self.network()))
    .unwrap();
match handle.join() {
    Ok(ret) => ...,
    Err(panic) => Err(Error::ProcessBatchPanicked(msg.to_string())),
}
```

panic 的载荷被 `downcast_ref::<&'static str>()` / `downcast_ref::<String>()` 逐级尝试还原消息，兜底是 `"Box<dyn Any>"`。这样**批次里的 panic 不会杀掉调度线程**，只是把这一批标记失败。

三种非正常结局各有专门分支：

- `AbortedIndexation` / `AbortedTask`：`wtxn.abort()` 后 `return Ok(TickOutcome::TickAgain(0))`，并**故意不调 `stop_processing`**，注释解释是为了保留 `started_at` 与 `processings`，让取消任务能带正确的开始时间；
- `MaxDatabaseSizeReached`：调 `self.index_mapper.resize_index(...)` 扩容后 `TickAgain(0)`；
- `Error::DatabaseUpgrade(_)`：置 `stop_scheduler_forever = true`，注释警告「tasks won't be processed until the following issue is fixed」。

「批次是否算有进展」的判定也写成了显式变量：

```rust
// if a batch did not make progress, it means that all of its tasks are waiting on the scheduler to make progress,
// and so we must wait for new tasks. Such a batch is not persisted to DB, and is resumed on the next tick.
let mut batch_made_progress = false;
```

`Batch` 与 `IndexOperation` 在 `create_batch.rs`：`Batch` 携带 `ids`、`index_uid`、`details` 与 `operation`，`AutobatchKind` / `BatchKind` 两层枚举决定能合并的形态（`DocumentImport`、`DocumentEdition`、`DocumentDeletion`、`ClearAndSettings`、`Settings`……）。`autobatcher.rs` 的模块注释一句话概括职责：「The autobatcher is responsible for combining the next enqueued tasks affecting a single index into a batch.」

## 关键取舍

**源码事实：** `lib.rs` 里 `TASK_SCHEDULER_SIZE_THRESHOLD_PERCENT_INT: u64 = 40`，水位检查对 `TaskDeletion` / `TaskCancelation` 显式豁免；`run` 用 `catch_unwind(AssertUnwindSafe(|| run.tick()))` 并区分 `TickOutcome` 三态、对不可恢复错误 `sleep(Duration::from_secs(10))`；`RecvError::Lagged(_) => continue` 的注释说明「skip older messages」；`Scheduler::new` 里 `waker.send(ModifiedTasks::StartProcessing)` 的注释是「we want to start the loop right away in case meilisearch was ctrl+Ced」；`tick` 的 doc comment 列了 6 步，并且在失败分支里专门注释 `AbortedIndexation` 不调 `stop_processing` 的理由。

**架构推论：** 写路径全异步让读路径保持只读快照——检索永远不会因为一次大批导入而阻塞；代价是所有写操作的可见性都由「任务成功」决定，调用方要轮询任务。

**架构推论：** 40% 水位 + 删除/取消豁免，是「拒绝新写但保留自救通道」的经典设计；代价是水位逼近时用户只能感知到 `NoSpaceLeftInTaskQueue`，反馈信息不含「该删哪些任务」。

**架构推论：** `catch_unwind` + scoped thread 把「批次级失败」与「进程级失败」隔开，批次 panic 只降级成一条 Failed 任务；代价是 panic 载荷还原是尽力而为，`"Box<dyn Any>"` 这类兜底会丢失根因。

**架构推论：** 「无进展批次不持久化、下个 tick 重试」让等待型依赖不会把状态写脏；代价是 `started_at` 这类时间字段必须跨 tick 手工保住，代码里为此写了两段注释。

**而有一处主核明显更强：** 主核 `engine/db/` 的写路径是事务式的（`db_ft_txn_rollback`、WAL 的 redo/undo），一次写入的成败由提交点决定，失败即回滚，不需要「任务 + 批次 + 进度」这套状态机；它也没有 40% 水位这类「拒绝写入」的机制，因为空间不足由 pager 在分配时报错并在事务内回滚。meilisearch 的任务队列把「异步」「可取消」「可观测」三件事做到了位，但代价是引入了一套需要自己维护的状态机与水位策略——`is_recoverable`、`StopProcessingForever`、`Lagged` 这些分支都是这套状态机的税。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `crates/index-scheduler/src/lib.rs` | `IndexScheduler` | 任务与批次两条队列的门面 |
| `crates/index-scheduler/src/lib.rs` | `register` | 登记任务、水位检查、失败清理与唤醒 |
| `crates/index-scheduler/src/lib.rs` | `TickOutcome` | tick 的三态结局 |
| `crates/index-scheduler/src/lib.rs` | `TASK_SCHEDULER_SIZE_THRESHOLD_PERCENT_INT` | 任务库 40% 水位 |
| `crates/index-scheduler/src/scheduler/mod.rs` | `Scheduler` | 调度配置与广播唤醒通道 |
| `crates/index-scheduler/src/scheduler/mod.rs` | `tick` | 六步状态迁移与结局分支 |
| `crates/index-scheduler/src/scheduler/create_batch.rs` | `Batch` | 一批任务及其索引操作 |
| `crates/index-scheduler/src/scheduler/create_batch.rs` | `IndexOperation` | 批次内针对单个索引的操作 |
| `crates/index-scheduler/src/scheduler/autobatcher.rs` | `autobatch` | 相邻任务合成批次的规则 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)
- [Meilisearch 文档：异步任务](https://www.meilisearch.com/docs/learn/async/working_with_tasks)
- [Meilisearch 博客：批处理与索引调度](https://www.meilisearch.com/blog/inside-meilisearch)
- [tokio broadcast 通道语义](https://docs.rs/tokio/latest/tokio/sync/broadcast/index.html)

## 与主核 / AI 的关系

主核（`engine/db/`）的写入是同步事务，meilisearch 的写入是异步任务队列——这是两种对「写延迟」的根本不同回答。

**「任务落盘再 tick」对应主核的 WAL。** 主核的 WAL 保证「提交即持久」，`xid` 显式传参、回滚走 undo;meilisearch 的持久化对象是「任务」而非「数据」，真正的数据变更发生在 tick 里，因此崩溃后要重放的是任务状态而不是数据页。

**「40% 水位 + 删除豁免」对应主核的空间不足处理。** 主核在分配页时失败并在事务内回滚；meilisearch 用百分比水位提前拒绝，并保留删除/取消通道。

**「catch_unwind 包住 tick」对应主核的 `setjmp` 式恢复。** 主核的恢复是崩溃后从 WAL 重放；meilisearch 是在同一进程内把 panic 隔离成一条失败任务。

**「无进展批次不持久化」对应主核的事务不提交。** 主核一次事务要么提交要么回滚，没有中间态；meilisearch 的批次可以「什么都不做就返回」，靠下一次 tick 重试。

对 agent 工程最直接的五条启示：其一，**异步写要有「拒绝策略」和「自救通道」两件套**，只拒绝不留活路会锁死用户；其二，**panic 隔离要用 `catch_unwind` 这类机制显式做**，靠 `join` 的 `Err` 分支顺手处理是不够的；其三，**「没有进展」必须是一个显式结局**，否则每轮重试都会写脏状态；其四，**广播通道的 `Lagged` 要当作「继续」而非错误**，追赶语义比精确投递更适合调度；其五，**启动时主动发一条唤醒信号**，让崩溃残留的中间态有机会被重新拾起。
