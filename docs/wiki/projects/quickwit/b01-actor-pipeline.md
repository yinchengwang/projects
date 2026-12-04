---
project: quickwit
feature: actor-pipeline
title: Actor 邮件箱驱动索引流水线
page_type: feature
schema_version: 1
refs:
  - path: quickwit/quickwit-actors/src/actor.rs
    symbols: [Actor, Handler, ActorExitStatus]
  - path: quickwit/quickwit-actors/src/mailbox.rs
    symbols: [Mailbox, QueueCapacity]
  - path: quickwit/quickwit-actors/src/supervisor.rs
    symbols: [Supervisor, SupervisorState]
  - path: quickwit/quickwit-actors/src/lib.rs
    symbols: [HEARTBEAT]
  - path: quickwit/quickwit-indexing/src/actors/indexing_pipeline.rs
    symbols: [IndexingPipeline, IndexingPipelineHandles, SPAWN_PIPELINE_SEMAPHORE]
---
## 一句话职责

用一套极简 actor 框架（邮件箱 + 退出状态 + 心跳监督）把「源 → 解析 → 索引 → 序列化 → 打包 → 上传 → 定序 → 发布」八个阶段串成一条可观测、可重启、可背压的索引流水线。

## 机制是什么

Quickwit 没有用 actor 库，而是自己写了 `quickwit-actors`（约 6000 行）。它的 lib 文档把动机列成四条：「have sync and async tasks communicate together / make these task observable / make these task modular and testable / detect when some task is stuck and does not progress anymore」。第四点是关键：这套框架的一等公民不是「消息传递」而是「卡住检测」。

**`Actor` 只要求两件东西：一个可观测状态、一组消息处理器。** trait 里 `type ObservableState: fmt::Debug + serde::Serialize + Send + Sync + Clone`，以及 `fn observable_state(&self) -> Self::ObservableState`；文档对它只有一句要求「This function should return quickly.」其余全是带默认实现的可选钩子：`initialize`、`on_drained_messages`、`finalize`、`queue_capacity`、`yield_after_each_message`、`runtime_handle`。注释特别指出 `on_drained_messages` 是「a great place to have the actor "sleep"」，并点名「Quickwit's Indexer actor for instance use `on_drained_messages` to schedule indexing in such a way that an indexer drains all of its available messages and sleeps for some amount of time.」

**退出状态刻意模仿进程退出码。** `ActorExitStatus` 的六个变体各自标注了等价信号：`Success` 等价 0、`Quit` 等价 130（SIGINT）、`DownstreamClosed` 等价 141（SIGPIPE）、`Killed` 等价 137（SIGKILL），另有 `Failure(Arc<anyhow::Error>)` 与 `Panicked`。`Success` 的注释还说明它有两种来源：所有邮件箱被丢弃后队列耗尽（框架触发），或 `process_message` 自己返回 `Err(Success)`。

**邮件箱分高低两个优先级信道。** `Mailbox` 的文档写明「The mailbox can receive high priority and low priority messages. Commands are typically sent as high priority messages」「Whenever a high priority message is available, it is processed before low priority messages.」队列容量由 `QueueCapacity` 表达，只有 `Bounded(usize)` 与 `Unbounded` 两档——这一档之差就是背压开关：有界队列写满时 `send_message` 会 await，无界则永不阻塞。

**最后一个邮件箱被丢弃时自动发一条 Nudge。** `Drop for Mailbox` 里 `ref_count.fetch_sub` 后判 `old_val == 2` 就发 `Command::Nudge`，注释解释了为什么不用 `Arc::strong_count`：「We want to make sure the processing of the `Nudge` message happens AFTER we decrement the refcount.」——于是「下游全死」能被上游准确感知，退出语义收敛到 `DownstreamClosed`。

**心跳是全局常量，可用环境变量覆盖。** `HEARTBEAT` 是 `LazyLock<Duration>`，非测试环境默认 30 秒，测试环境 500 毫秒（注释说明是为了让「等 pipeline 终止」的单测不必等半分钟），并支持 `QW_ACTOR_HEARTBEAT_SECS` 覆盖。

**索引流水线是一条固定的八段链。** `IndexingPipelineHandles` 的字段就是拓扑：`source_mailbox`/`source_handle`、`doc_processor`、`indexer`、`index_serializer`、`packager`、`uploader`、`sequencer`、`publisher`。`IndexingPipeline` 本身也是一个 actor，其 `initialize` 里先 `self.handle(Spawn::default(), ctx)` 再 `self.handle(SuperviseLoop, ctx)`——即「先拉起来，再开始盯着」。

## 怎么实现的

**监督是「聚合健康检查 + 指数退避重启」。** `IndexingPipeline::healthcheck` 遍历 `supervisables()` 里八个 handle，把结果归成三类；只要有一个 `FailureOrUnhealthy` 就整体判失败，全部 `Success` 才判成功，否则 `Healthy`。失败时 `perform_health_check` 调 `self.terminate()` 然后 `ctx.schedule_self_msg(wait_duration_before_retry(0), Spawn { retry_count: 0 })` 重新拉起，`statistics.generation` 自增，`num_spawn_attempts` 也自增。

**退避曲线有个注释与常量不一致的细节。** `wait_duration_before_retry` 上方的表格写「>=8 → 5mn」，实现是 `Duration::from_secs(2u32.pow(retry_count)).min(MAX_RETRY_DELAY)`，而 `MAX_RETRY_DELAY` 是 `Duration::from_mins(10)`；到第 8 次是 256 秒，要到第 9 次才被 10 分钟封顶。也就是说注释停留在旧常量上，代码已经放宽到 10 分钟——这是可以复现的文档漂移。

**拉管道本身有全局并发闸门。** `SPAWN_PIPELINE_SEMAPHORE: Semaphore = Semaphore::const_new(10)`，注释解释了为什么：「Spawning an indexing pipeline puts a lot of pressure on the file system, metastore, etc.」，并链到 issue 1638。

**每个 actor 都挂同一个 kill switch，但父级另有一把。** `spawn_pipeline` 里 `self.kill_switch = ctx.kill_switch().child()`，之后每个子 actor 都 `.set_kill_switch(self.kill_switch.clone())`；字段注释特意澄清「Killswitch used for the actors in the pipeline. This is not the supervisor killswitch.」

**心跳超时会被判成故障并主动 kill。** `Supervisor` 每 `*crate::HEARTBEAT` 调度一次 `SuperviseLoop`，`supervise` 里调 `handle_ref.check_health(true)`；`check_health` 在进度未更新时执行 `kill_switch().kill_with_fault(anyhow!("{} stopped reporting progress", ...))` 并返回 `FailureOrUnhealthy`。`SupervisorState` 记录 `num_panics`/`num_errors`/`num_kills` 三个计数与上一份观测。

**索引器这条 `on_drained_messages` 用得很具体。** `Indexer::on_drained_messages` 取走 `cooperative_indexing_period`、按本轮未压缩字节数算 `end_of_work`，然后 `send_to_serializer(CommitTrigger::Drained)`，若需要休眠就 `ctx.pause()` 加 `schedule_self_msg(Command::Resume)`——这正是 lib 文档点名的那种用法。

## 关键取舍

**源码事实：** `quickwit-actors/src/lib.rs` 的四条动机与「stopped reporting progress」的 kill 语义；`actor.rs` 里 `ActorExitStatus` 六个变体对标 0/130/141/137 的注释；`mailbox.rs` 的「high priority … processed before low priority」与 `Drop` 里 `old_val == 2` 才发 `Nudge`；`HEARTBEAT` 的 30s/500ms 双默认与 `QW_ACTOR_HEARTBEAT_SECS`；`indexing_pipeline.rs` 的 `SPAWN_PIPELINE_SEMAPHORE = Semaphore::const_new(10)`、`wait_duration_before_retry` 注释「>=8 → 5mn」与 `MAX_RETRY_DELAY = Duration::from_mins(10)` 的不一致。

**架构推论：** 把「可观测状态」做成 trait 的关联类型，等于要求每个 actor 自带一份可在任意时刻拍摄的快照，运维面试图时不必暂停它。

**架构推论：** 用极小容量队列当「同步握手」的替代品——`IndexSerializer` 与 `DeleteTaskPlanner` 声明 `QueueCapacity::Bounded(0)`，`Packager` 与 `MergeExecutor` 声明 `Bounded(1)`；容量趋零意味着上游必须等下游收下才继续，天然把 CPU 密集段串成一条不堆积的链。

**架构推论：** 心跳检测把「卡住」与「报错」统一成一种失败，代价是无法区分「慢」与「死」；从 `check_health(true)` 会重置进度状态这点看，同一 actor 只能有一个周期性探针。

**而有一处主核明显更强：进程内的可观测性不是终态。** 主核 `engine/db/` 的 `EXPLAIN ANALYZE`、`pg_stat_*` 这类视图把运行期状态落成可 SQL 查询的结构；Quickwit 的 `ObservableState` 只活在进程内存里，`SupervisorState` 的计数也不持久化，重启后归零——跨重启的趋势只能靠外部 metrics 拼。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `quickwit/quickwit-actors/src/actor.rs` | `Actor` | 关联类型 ObservableState 与全部可选钩子 |
| `quickwit/quickwit-actors/src/actor.rs` | `Handler` | 消息到处理逻辑的绑定 |
| `quickwit/quickwit-actors/src/actor.rs` | `ActorExitStatus` | 六个退出状态（对标 0/130/141/137 等） |
| `quickwit/quickwit-actors/src/mailbox.rs` | `Mailbox` | 双优先级邮件箱，Drop 时发 Nudge |
| `quickwit/quickwit-actors/src/mailbox.rs` | `QueueCapacity` | Bounded(n) / Unbounded 两档背压开关 |
| `quickwit/quickwit-actors/src/supervisor.rs` | `Supervisor` | 每心跳检查一次健康并按需重启 |
| `quickwit/quickwit-actors/src/supervisor.rs` | `SupervisorState` | 重启计数与最近一次观测 |
| `quickwit/quickwit-actors/src/lib.rs` | `HEARTBEAT` | 30 秒 / 测试 500 毫秒的全局心跳 |
| `quickwit/quickwit-indexing/src/actors/indexing_pipeline.rs` | `IndexingPipeline` | 八段链的编排与聚合健康检查 |
| `quickwit/quickwit-indexing/src/actors/indexing_pipeline.rs` | `IndexingPipelineHandles` | 八段链的拓扑（source 到 publisher） |
| `quickwit/quickwit-indexing/src/actors/indexing_pipeline.rs` | `SPAWN_PIPELINE_SEMAPHORE` | 全局最多 10 条管道同时拉起 |

## 参考

- [Quickwit 源码：quickwit-actors 的 lib.rs](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-actors/src/lib.rs)
- [Quickwit 源码：actor.rs](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-actors/src/actor.rs)
- [Quickwit 源码：indexing_pipeline.rs](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-indexing/src/actors/indexing_pipeline.rs)
- [Tokio 关于任务取消与退出的说明](https://tokio.rs/tokio/topics/shutdown)

## 与主核 / AI 的关系

Quickwit 的 actor 框架与主核 `engine/db/` 的执行模型解决同一类问题——「一组互相等待的工作单元如何不互相拖死」——但一个用异步邮件箱与心跳，一个用 latch、锁与共享内存页。

**其一，邮件箱 vs 执行器队列。** `Mailbox` 的双优先级信道把「命令」插到「数据」前面；主核的查询执行走拉取式计划节点，中间结果在内存里流转，不存在「命令通道」。

**其二，心跳 vs 死锁检测。** Quickwit 靠「多久没有 `record_progress`」判活，会主动 kill 并让 supervisor 重启；主核靠 latch 的获取顺序与超时，一旦死锁只能整体诊断，没有自动重启的语义。

**其三，`ActorExitStatus` vs 错误码。** 前者把「成功退出」「被下游打断」「被杀」区分成三种正常结局，让重启决策不必解析错误文本；主核的错误码只表达失败原因，不表达「这是不是该重启」。

**其四，`Bounded(0)` vs 流水线级联。** Quickwit 用零容量队列实现同步交接；主核用 buffer pool 的 pin 加 latch 让多个操作者在页上串行，粒度更细但死锁面更大。

**其五，`ObservableState` vs `pg_stat_*`。** 前者是进程内快照，重启即失；后者是跨会话累积的统计视图，可被外部工具采样与对比。

对 agent 工程的 5 条启示：其一，**先定义「卡住」怎么算，再定义消息怎么传**，`HEARTBEAT` 与 `record_progress` 是整个框架的重心；其二，**给退出状态留出「正常退出」的多个变体**，`DownstreamClosed` 与 `Quit` 分开后重启策略才能写对；其三，**背压用容量为 0 的队列表达同步交接**，比在业务代码里加锁更直观；其四，**注释与常量会漂移**，`>=8 → 5mn` 对上 10 分钟常量这种不一致是门禁抓不到、只能靠人复核的缺陷类型；其五，**把可观测状态做成框架的必选关联类型**，而不是可选日志，运维接口才有稳定的数据源。
