---
project: quickwit
feature: indexing-pipeline-actor-cascade
title: IndexingPipeline 的 actor 级联：一次启动派生八个子 actor 并自我监管
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-indexing/src/actors/indexing_pipeline.rs
    symbols: [IndexingPipeline, IndexingPipelineHandles, Spawn, SuperviseLoop, spawn_pipeline, supervisables, healthcheck, perform_health_check, AssignShards, SPAWN_PIPELINE_SEMAPHORE, wait_duration_before_retry, SUPERVISE_INTERVAL]
  - path: quickwit/quickwit-indexing/src/actors/indexing_service.rs
    symbols: [IndexingService, IndexingPipelineHandle, spawn_indexing_pipeline]
  - path: quickwit/quickwit-indexing/src/source/mod.rs
    symbols: [SourceActor, Assignment, AssignShards, Loop, emit_batches]
  - path: quickwit/quickwit-actors/src/actor_handle.rs
    symbols: [Supervisable, Health, check_health]
  - path: quickwit/quickwit-actors/src/actor.rs
    symbols: [Actor, ActorExitStatus]
  - path: quickwit/quickwit-common/src/kill_switch.rs
    symbols: [KillSwitch]
---

# IndexingPipeline 的 actor 级联：一次启动派生八个子 actor 并自我监管

## 先讲个场景

用户在 Quickwit 里配好一个 source，指向一批日志文件或一个 Kafka topic，然后开始写入。用户不会、也不需要去启动「解析器」「索引器」「打包器」「上传器」「发布器」——他只按下一次启动，文档就自动从 source 流到 metastore，变成一个可搜索的 split。这中间八段处理被串成一条流水线，每段是一个独立的 actor，各跑各的状态机、各有各的邮箱。

真正有意思的是「谁把它们串起来」。Quickwit 并没有一个外部编排器在每一步之间调度，而是有一个父 actor——`IndexingPipeline`——在收到一次 `Spawn` 消息后，按依赖顺序把八个子 actor 依次建出来、把下游邮箱塞进上游构造参数、给每个子 actor 挂上同一个 kill switch，然后每秒做一次健康检查。任何一段失败，父 actor 会杀掉整条链、按退避时间重新派生一代；单段的短暂故障因此不会让整条管道永久消失。

这一页讲清楚这套级联：八个句柄如何构成一条数据流、`Spawn` 消息如何按逆序把 actor 建起来、`AssignShards` 为什么能在不重启进程的情况下重绑分片、以及 `SuperviseLoop` 如何在父层统一处理失败与重启。读完你会明白：为什么用户只按一次启动，就能得到一条自愈的写入管道。

## 一句话职责

`IndexingPipeline` 是一个父 actor：收到 `Spawn` 后取全局信号量许可，按 `Publisher → Sequencer → Uploader → Packager → IndexSerializer → Indexer → DocProcessor → SourceActor` 的逆依赖顺序派生八个子 actor 并用邮箱串成数据流，再用每秒一次的 `SuperviseLoop` 做聚合健康检查，失败时杀掉整代并按 `wait_duration_before_retry` 退避重派生，`AssignShards` 则在不重建管道的前提下把新分片集转发给 source。

## 机制是什么

### 八段子 actor 构成一条数据流

`IndexingPipelineHandles` 结构体列出了八个子 actor 的句柄：`source_mailbox`、`source_handle`、`doc_processor`、`indexer`、`index_serializer`、`packager`、`uploader`、`sequencer`、`publisher`，外加一个 `next_check_for_progress` 时间戳。数据流的方向是从 source 到 publisher：source 拉到原始文档 → `DocProcessor` 转换 → `Indexer` 写入内存索引 → `IndexSerializer` 固化 → `Packager` 打包 → `Uploader` 上传 → `Sequencer` 排序 → `Publisher` 发布到 metastore。

注意句柄列表里没有「编排器」这一角色——父 actor 自己就是编排器，它持有全部子句柄，但消息不经过父 actor 转发。父子之间只有两类交互：初始化时的 `Spawn`，以及运行期的 `SuperviseLoop` / `AssignShards`。数据平面（文档流）与控制平面（监管）是分开的，这正是 actor 模型的典型形态：父只管生生死死，数据直接在子 actor 之间流动。

<figure class="wiki-viz" data-viz="quickwit-pipeline-actor-cascade-layers" data-kind="arch-layers" data-title="IndexingPipeline 启动的 actor 层级与消息方向"></figure>

### 父 actor 不是 supervisor 包装，而是自己实现监管

值得注意的是：quickwit 的 `IndexingPipeline` **没有**用 `quickwit-actors` 的 `Supervisor` 包装——它自己就是一个普通 actor，通过 `supervisables()` 返回八个 `&dyn Supervisable`，逐条调 `check_health`。这点与删除管道 `DeleteTaskPipeline` 用 supervisor 包 planner/executor 的做法不同。`Health` 枚举有三档：`Healthy`（还有 actor 在跑）、`FailureOrUnhealthy`（任一子 actor 失败）、`Success`（全部结束）。父 actor 的聚合规则写在 `healthcheck` 里：任何一个失败就返回 `FailureOrUnhealthy`；全部成功才返回 `Success`；否则 `Healthy`。

这个设计让父 actor 完全掌握重启决策——它能看到「哪些 actor 健康、哪些失败、哪些已成功」，还能保留上一代统计与分片信息。用一个通用 supervisor 包装会失去这种细粒度控制。

### Spawn 触发的级联构造

`Actor::initialize` 里先 `handle(Spawn::default())` 再 `handle(SuperviseLoop)`。`spawn_pipeline` 先获取全局信号量 `SPAWN_PIPELINE_SEMAPHORE`（容量 10），注释解释原因：派生管道会给文件系统、metastore 带来很大压力，所以要限流。拿到许可后递增 `num_spawn_attempts`、创建子 kill switch，然后按依赖顺序构造：先建 `Publisher`（持有 metastore、merge planner 邮箱、source 邮箱、publish token），再建 `Sequencer`（持有 publisher 邮箱），再 `Uploader`（持有 sequencer 邮箱），一路往上，最后建 `SourceActor`（持有 doc processor 邮箱）。

这个顺序是「逆数据流」的——因为每段的构造参数需要下游的邮箱。要建 `Sequencer` 得先有 `publisher_mailbox`；要建 `Indexer` 得先有 `index_serializer_mailbox`。所以从最下游往最上游建，正好满足依赖。所有子 actor 都 `.set_kill_switch(self.kill_switch.clone())`，共享父 actor 的子 kill switch——这是「杀一代」能一次生效的前提。

### AssignShards 的转发与重派生

`spawn_pipeline` 的最后一步是给刚建好的 source 发一条 `AssignShards(Assignment { shard_ids, indexing_plan_id })`。`Assignment` 定义在 `source/mod.rs`，包含 `shard_ids: BTreeSet<ShardId>` 与 `indexing_plan_id: String`（注释说明它是「originating indexing plan 的 ULID，用作重新获取分片时的 publish token」）。`Handler<AssignShards> for IndexingPipeline` 先更新自己的 `shard_ids` 与 `indexing_plan_id`，再在管道运行时把消息转发给 source；如果管道没在跑，就不转发——等下次重派生时，`spawn_pipeline` 会用保存的这两个字段重新发一次。

`Handler<AssignShards> for SourceActor` 收到后转给 `self.source.assign_shards(...)`。这让分片分配变化（控制面 rebalance）成为一条普通消息，不需要重建整条管道。源码注释还专门处理一个竞态：source 可能在上次监管后已经死了，邮箱已关闭，此时 `send_message` 会失败——代码只记一条 warn，因为分片集已经更新，下一次监管会杀掉死 source 并重派生，新一代会拿到新的分片。

<figure class="wiki-viz" data-viz="quickwit-pipeline-actor-cascade-spawn-sequence" data-kind="sequence-diagram" data-title="Spawn 消息触发各子 actor 依次启动的时序"></figure>

### 监管循环与失败处理

`Handler<SuperviseLoop>` 每 `SUPERVISE_INTERVAL`（1 秒）被调度一次：先 `perform_observe` 刷新观测，再 `perform_health_check`，最后 `ctx.schedule_self_msg(SUPERVISE_INTERVAL, supervise_loop_token)` 预约下一次。`perform_health_check` 里有个 `should_check_for_progress`：它用 `HEARTBEAT` 做节流，只有距上次检查超过一个心跳周期才把 `check_for_progress=true` 传给 `check_health`——这是为了避免每 1 秒都做「是否有进展」的昂贵检查。

一旦 `healthcheck` 返回 `FailureOrUnhealthy`，父 actor 先 `terminate()`：杀 kill switch、`tokio::join!` 等五个关键句柄退出；然后 `ctx.schedule_self_msg(wait_duration_before_retry(0), Spawn { retry_count: 0 })` 安排重派生。`Handler<Spawn>` 发现 `handles_opt.is_some()` 就直接返回（避免重复派生），失败则按 `wait_duration_before_retry` 退避：注释写「0→1s, 1→2s, 2→4s... >=8→5mn」，实现是 `2^min(retry_count,31)` 秒并 clamp 到 `MAX_RETRY_DELAY = 10 分钟`——注释与实现略有漂移，但量级一致。

### 观测与代际统计

`perform_observe` 刷新四个 actor 的观测（doc processor、indexer、uploader、publisher），把它们累加到 `previous_generations_statistics` 上，再加上当前代的 generation 与 spawn 次数。Gen 递增发生在 `spawn_pipeline` 成功末尾：`previous_generations_statistics = statistics.clone()` 后 `statistics.generation += 1`。这样重启后统计不会清零——上一代处理过的文档数会延续到新代，运维看到的累计进度是连续的。`perform_observe` 还无条件把 `params_fingerprint`、`shard_ids` 写进观测并 `ctx.observe(self)`，注释说明这是为了让分片分配通过 chitchat 上报给控制面。

### 一次启动里的完整时序

从用户角度看，一次启动只有「配置 source → IndexingService 调用 `spawn_indexing_pipeline` → 得到 `IndexingPipelineHandle`」三步。`IndexingService` 组装 `IndexingPipelineParams`（含 pipeline_id、metastore、storage、doc_mapper、indexing_directory、source_config 等十几项），`IndexingPipeline::new` 构造父 actor，`ctx.spawn_actor().spawn(pipeline)` 把它挂到 actor universe。父 actor 的 `initialize` 随即触发 `Spawn` 与 `SuperviseLoop`——用户拿到句柄的那一刻，八个子 actor 已经在后台按序建好并开始流动文档。

## 数据结构长什么样

### IndexingPipeline：父 actor 的状态

| 字段 | 类型 | 作用 |
|---|---|---|
| `params` | `IndexingPipelineParams` | 管道配置（metastore、doc_mapper、source_config 等） |
| `previous_generations_statistics` | `IndexingStatistics` | 历代累计统计，重启不清零 |
| `statistics` | `IndexingStatistics` | 当前统计（含 generation、spawn 次数） |
| `handles_opt` | `Option<IndexingPipelineHandles>` | 当前代子 actor 句柄，`None` 表示未派生 |
| `kill_switch` | `KillSwitch` | 子 actor 共享的「杀一代」开关 |
| `shard_ids` | `BTreeSet<ShardId>` | 当前分片集，重派生时重发 |
| `indexing_plan_id` | `IndexingPlanId` | 上次分配的计划 id，作 publish token |
| `publish_token` | `SharedPublishToken` | 在 source 与 publisher 间共享 |

`handles_opt` 的 `Option` 是关键：它同时充当「管道是否在运行」的标志。`Handler<Spawn>` 用它避免重复派生，`perform_health_check` 在 `None` 时直接返回，`terminate` 用 `take()` 一次性取走句柄并杀掉。这个单一字段让「未派生 / 运行中 / 正在关停」三种状态无需额外的布尔标记——`None` 覆盖前两种（派生由 Spawn 重试驱动），`take()` 之后到重派生之前都是 `None`。这与 quickwit 其他 actor 用显式 `ActorState` 枚举的做法不同，是 `IndexingPipeline` 自己管理生命周期的一个简化。

`IndexingPipelineParams` 是另一份关键结构，由 `IndexingService` 组装：`pipeline_id`（含 index_uid、source_id、pipeline_uid）、`metastore`、`storage`、`doc_mapper`、`indexing_directory`（临时目录）、`indexing_settings`、`source_config`、`split_store`、`max_concurrent_split_uploads_index`、`cooperative_indexing_permits`、`merge_policy`、`retention_policy`、`fingerprinter_opt`、`params_fingerprint`、`event_broker` 等十几项。父 actor 持有这份参数，八个子 actor 的构造全部从它派生——它相当于整条管道的「配置快照」，重启时不需要重读 metastore 配置。

### IndexingPipelineHandles：八句柄 + 心跳戳

结构体持九个字段：source 的 mailbox 与 handle、其余七个 handle，以及 `next_check_for_progress: Instant`。`should_check_for_progress` 用它做节流：当前时间超过戳时把戳推到 `now + *HEARTBEAT` 并返回 true。`SuperviseLoop` 每秒跑一次，但「是否有进展」的检查按心跳频率做——两个时间尺度被刻意分开。

### Assignment 与 AssignShards

`Assignment { shard_ids: BTreeSet<ShardId>, indexing_plan_id: String }` 是控制面对管道说的「你负责哪些分片」。`AssignShards(pub Assignment)` 是包了一层的消息类型。`indexing_plan_id` 不只是标签——source 重新获取分片时把它当 publish token，保证同一计划的领取是幂等的。

### Health 与 Supervisable

`Supervisable` trait 来自 `quickwit-actors`，提供 `check_health(check_for_progress) -> Health`。`Health` 的三档让父 actor 能区分「还在跑」「全成功了该退出」「有人失败了要重启」——这是 `IndexingPipeline` 不用通用 `Supervisor` 包装的原因：它需要聚合多个子 actor 的细粒度状态，而不是简单的「失败就重启单个」。`Supervisable` trait 定义在 `quickwit-actors` 的 `actor_handle.rs`，只有一个 `check_health(check_for_progress)` 方法；父 actor 把八个句柄都当 `&dyn Supervisable` 看待，逐条查询后汇总。每个 actor 句柄依据自己的 `ActorState` 返回结果：处于 Success 态返回 `Health::Success`，处于 Failure 态返回 `FailureOrUnhealthy`，其余按进展检查结果返回 `Healthy` 或 `FailureOrUnhealthy`。这种「把健康判定委托给句柄自己」的设计，让父 actor 不必了解每个子 actor 的内部状态机——它只认三档结果。

### Spawn 与重试计数

`Spawn { retry_count: usize }` 是可重复投递的消息。`initialize` 发 `Spawn::default()`（retry_count=0）；失败后 `Handler<Spawn>` 安排 `Spawn { retry_count: retry_count + 1 }`；成功后 `previous_generations_statistics.num_spawn_attempts = 1 + retry_count` 把尝试次数记进统计。所有重试消息共享同一个结构体类型，只是计数字段不同。

<figure class="wiki-viz" data-viz="quickwit-pipeline-actor-cascade-rebind-flow" data-kind="flow-chart" data-title="AssignShards 时管道重新绑定的分支"></figure>

## 怎么实现的

### 第一步：IndexingService 组装参数并派生父 actor

`IndexingService` 是索引节点的顶层服务，它持有 metastore、storage、split store、fingerprinter、cooperative indexing permits 等共享资源。`spawn_indexing_pipeline` 根据 `IndexingPipelineId`（含 index_uid、source_id、pipeline_uid）与索引配置，组装出十几项的 `IndexingPipelineParams`，再 `IndexingPipeline::new(params)` 并 `spawn`。父 actor 一挂到 universe，`initialize` 就立刻跑起来——不需要外部再发启动命令。这个「构造即启动」的形态，是 quickwit 里 actor 的常见用法。

### 第二步：initialize 触发 Spawn 与 SuperviseLoop

`Actor::initialize` 的实现只有两行：`handle(Spawn::default(), ctx).await?` 与 `handle(SuperviseLoop, ctx).await?`。先把管道派生出来，再启动监管循环。若 `Spawn` 失败（比如 metastore 暂时不可用），`Handler<Spawn>` 不会返回错误，而是安排一次延迟重试——于是 `initialize` 照常完成，父 actor 活着等下一次重试。这让「启动失败」变成一种可恢复状态，而不是让 actor 直接死掉。

### 第三步：拿全局信号量许可

`spawn_pipeline` 第一件事是 `SPAWN_PIPELINE_SEMAPHORE.acquire()`。这个静态信号量容量固定为 10，注释引用了 GitHub issue #1638：派生管道会给文件系统与 metastore 带来很大压力，必须限流。`protect_future` 把等待许可的过程置于 actor 的保护区——若 actor 在等待中被 kill switch 关闭，等待会被中断而不是挂死。许可用 `_spawn_pipeline_permit` 命名以下划线开头，表示它的作用仅是持有到函数结束（RAII 式释放）。

### 第四步：建子 kill switch 与递增尝试计数

拿到许可后，`num_spawn_attempts += 1`，`self.kill_switch = ctx.kill_switch().child()`。子 kill switch 从父 actor 的 kill switch 派生——这样两层关闭都能生效：父 actor 自己被关时，子 switch 跟着关；父 actor 主动 `terminate()` 时，只需杀这个子 switch 就能关掉整代子 actor，而不影响父 actor 自身继续重试。这是「杀一代但不杀父」的关键。

### 第五步：从最下游逆序构造八个子 actor

构造顺序严格由依赖决定：`Publisher`（持 metastore、merge planner 邮箱、source 邮箱、publish token）→ `Sequencer`（持 publisher 邮箱，队列容量 `max_concurrent_split_uploads_index`）→ `Uploader`（持 sequencer 邮箱）→ `Packager`（持 uploader 邮箱，tag fields 来自 doc mapper）→ `IndexSerializer`（持 packager 邮箱，带 IO 限速器）→ `Indexer`（持 index serializer 邮箱，带 doc mapper、pipeline id、索引目录）→ `DocProcessor`（持 indexer 邮箱，带 transform config 与 input format）→ `SourceActor`（持 doc processor 邮箱）。

每一步都先构造对象，再 `ctx.spawn_actor().set_kill_switch(...).spawn(actor)` 拿到 `(mailbox, handle)`，并把 mailbox 传给下一层。带背压计数的 actor（publisher、sequencer、uploader、indexer、doc processor）还会 `.set_backpressure_micros_counter(...)`，标签是各自的 `ACTOR_NAME`——这让每个邮箱的等待时间成为可观测指标。注意 `DocProcessor` 用 `try_new`（可能失败），source 用 `quickwit_supported_sources().load_source`（异步且可能失败）——这两处是派生过程中最容易失败的点，失败会被 `Handler<Spawn>` 捕获并转成退避重试。

### 第六步：创建 source 邮箱的细节

`SourceActor` 的邮箱与其他 actor 不同：它在构造子 actor 之前就先 `create_mailbox::<SourceActor>("SourceActor", QueueCapacity::Unbounded)`，拿到 `(source_mailbox, source_inbox)` 并存着。原因是 `Publisher::new` 需要 source 邮箱（把发布结果通知回 source），而 source 自己最后才被 spawn。`spawn` 时用 `.set_mailboxes(source_mailbox, source_inbox)` 把预先创建的邮箱塞回去。这个「先建邮箱、后建 actor」的顺序，解决了循环依赖：publisher 要知道 source 的地址，source 又要等 doc processor 建好才能建。

### 第七步：发 AssignShards 并封代

八个子 actor 全部建好后，`spawn_pipeline` 用保存的 `shard_ids` 与 `indexing_plan_id` 构造 `AssignShards` 发给 source 邮箱。这步在「确定不会有派生错误」之后——源码注释写明 generation 只在确认派生成功后才递增。`previous_generations_statistics = statistics.clone()` 保存上一代，`statistics.generation += 1` 开启新一代，`handles_opt = Some(...)` 记录全部句柄，`next_check_for_progress` 设为 `now + HEARTBEAT`。到这一步，一条完整的管道才开始处理数据。

### 第八步：SuperviseLoop 每秒聚合健康状态

`SuperviseLoop` 的 handler 做三件事：`perform_observe`、`perform_health_check`、`schedule_self_msg(SUPERVISE_INTERVAL)`。`perform_observe` 刷新四个 actor 的观测并 `ctx.observe(self)`，把累计统计、指纹、分片集暴露给外部。`perform_health_check` 用 `handles_opt` 的 `should_check_for_progress` 决定是否做进展检查，然后调 `healthcheck`。`healthcheck` 遍历 `supervisables()` 返回的八个子 actor，把每个 `check_health` 的结果分进 healthy / failure / success 三桶，按「任一失败 → 失败；全成功 → 成功；否则健康」的规则聚合。

### 第九步：失败时杀整代并退避重派生

`Health::FailureOrUnhealthy` 分支里，`terminate()` 先 `kill_switch.kill()`，再 `tokio::join!` 并发等五个关键句柄（source、indexer、packager、uploader、publisher）退出，并把 `handles_opt` 置回 `None`。然后 `ctx.schedule_self_msg(wait_duration_before_retry(0), Spawn { retry_count: 0 })` 安排重派生。`Handler<Spawn>` 收到后，因为 `handles_opt` 已是 `None`，会再走一遍 `spawn_pipeline`——拿新许可、建新 kill switch、从下游到上游重建八个 actor，并把保存的分片集重新发给新 source。整个恢复过程对文档流是透明的：失败期间的文档可能丢失或重放，取决于 source 的 checkpoint 语义，但管道本身自愈。

### 第十步：Spawn 失败的特殊处理

`Handler<Spawn>` 里有个值得注意的分支：若 `spawn_pipeline` 返回的错误能 downcast 成 `MetastoreError::NotFound`，就打一条 info（「index might have been deleted」）并返回 `Err(ActorExitStatus::Success)`——索引被删了，管道没必要重试，正常退出。其他错误才走退避重试。这个判断让「用户删了索引」与「metastore 暂时抖动」被区别对待：前者终止，后者重试。

### 第十一步：AssignShards 的三种落点

`Handler<AssignShards> for IndexingPipeline` 有三条路径：① 更新本地 `shard_ids` / `indexing_plan_id`；② 若 `handles_opt` 存在，转发给 source 邮箱；③ 若邮箱已关闭（source 死了），只 warn，等监管循环发现死 source 后重派生，新一代会用保存的分片集重新发。第三条路径是竞态保护——`test_assign_shards_to_dead_source_does_not_fail_pipeline` 专门测这个场景，确认向死 source 发 `AssignShards` 不会让管道失败。最后无论哪条路径，都 `perform_observe` 一次，确保分片变更被上报。

### 第十二步：面向多管道的并发视角

每个 `IndexingPipeline` 是独立的父 actor，持有自己的八个子 actor 与 kill switch。同一节点上可以同时跑多条管道（不同 index/source），它们的子 actor 在时间上重叠——全局只有 `SPAWN_PIPELINE_SEMAPHORE`（容量 10）限制同时派生的数量，派生完成后许可立即释放，不限制运行中的管道数。每条管道的监管循环各自每秒跑一次，互不干扰。这就是节点资源被多个索引任务共享的方式：不是共享 actor，而是共享线程池与信号量，逻辑上完全隔离。

<figure class="wiki-viz" data-viz="quickwit-pipeline-actor-cascade-timeline" data-kind="timeline-gantt" data-title="多个索引管道在同一节点上的并行时间轴"></figure>

### 第十三步：邮箱容量背后的背压设计

八段 actor 的邮箱容量并不统一。`SourceActor` 用 `QueueCapacity::Unbounded`——它拉取外部数据，不应因下游短暂慢下来就拒收；`Sequencer` 用 `QueueCapacity::Bounded(max_concurrent_split_uploads_index)`——它给 publisher 排队 split 更新，必须有上限，否则上传积压会无限占用内存。其他段的邮箱容量取各自默认值。带背压计数的 actor（publisher、sequencer、uploader、indexer、doc processor）在派生时都挂了 `set_backpressure_micros_counter`，标签用 `ACTOR_NAME` 区分。这些计数器记录消息在邮箱里等待的时长——当某段成为瓶颈时，它的背压指标会先于整体延迟上升，成为定位管道热点的最直接信号。父 actor 本身不读这些指标，它们由全局 metric 系统聚合，但派生阶段设置标签这件事发生在 `spawn_pipeline` 里——这是父 actor 为可观测性做的最后一件准备工作。

### 第十四步：terminate 为什么只 join 五个句柄

`terminate()` 里 `tokio::join!` 只等五个句柄退出：source、indexer、packager、uploader、publisher，而 doc processor、index serializer、sequencer 没有显式等待。原因不是遗漏，而是 kill switch 的树形传播：这八个子 actor 共享同一个子 kill switch，开关一杀，所有 actor 都会收到关闭信号；显式 join 的五个是「数据流主干」——它们关闭意味着不会再产生新消息。上游三段只做传递与转换，一旦主干停止，它们很快也会自然退出。`handles_opt.take()` 把全部句柄一次性丢弃，避免在等待期间再次被监管循环访问。这个「杀全靠 switch，等只等主干」的写法让关停既彻底又不阻塞——不需要逐个等八个 actor 的退出确认。

### 第十五步：protect_future 与派生期的中断安全

`spawn_pipeline` 里有两处用 `ctx.protect_future(...)` 包住异步操作：获取信号量许可 `SPAWN_PIPELINE_SEMAPHORE.acquire()`，以及加载 source `quickwit_supported_sources().load_source(source_runtime)`。前者可能因为信号量被占满而等待很久，后者可能因为网络或配置问题阻塞。`protect_future` 把等待置于 actor 的保护区——若父 actor 在等待期间被 kill switch 关闭，保护机制会让等待被中断而不是把 actor 卡死在不可取消的 future 上。这个细节保证了「关停一个正在派生的管道」不会留下悬挂任务。对比之下，`source_mailbox.send_message(assign_shards_message).await` 没有加保护——它是一次短消息投递，且邮箱刚创建、一定开着，不值得额外包一层。

### 第十六步：从测试看恢复的不变量

`indexing_pipeline.rs` 末尾的测试把恢复语义钉得很死。`test_indexing_pipeline_respawns_on_other_publish_errors` 验证除 token 撤销外的 publisher 错误都会触发重启；`test_assign_shards_to_dead_source_does_not_fail_pipeline` 验证向死 source 发分片不会让管道失败（对应第十一步的竞态）；多个 `pipeline_statistics` 断言确认 `num_spawn_attempts = 1 + retry_count`、`generation` 只在派生成功后加一。这些测试共同构成一组不变量：重启计数连续、代际单调递增、分片分配永不丢失、派生失败不等于管道死亡。它们也是理解这套级联的最好入口——若某天有人改动了监管逻辑，这些断言会先一步告诉你哪条不变量被打破。

### 第十七步：与 DeleteTaskPipeline 的监管风格对比

值得把本页的主角与 f07 讲过的 `DeleteTaskPipeline` 对照：后者用 `quickwit-actors` 的通用 `Supervisor` 包住 planner 与 executor，监管策略是标准的「失败就重启单个 actor」；前者自己实现 `SuperviseLoop`，聚合八个 actor 的健康、保留跨代统计、在失败时杀整代。两种风格并存于同一个仓，说明 quickwit 并没有把通用 supervisor 当银弹——当一条管道的各段紧耦合、需要整代一致性时，手写监管更合适；当两个 actor 职责独立、失败互不影响时，通用 supervisor 更省事。这个对比也解释了为什么 `Health` 三档与 `Supervisable` trait 既能被通用 supervisor 用，也能被 `IndexingPipeline` 自己用——它们是 actor 层提供的公共词汇，服务于两种不同的监管策略。

两者虽然风格不同，但都把「恢复」建模成持久化状态加幂等动作，而不是内存中的一次性标志：`IndexingPipeline` 靠 `shard_ids` 与 `indexing_plan_id`，`DeleteTaskPipeline` 靠 `delete_opstamp` 水位。这暗示了一条更普遍的原则——actor 系统的自愈能力，最终取决于「重启后从哪里继续」能否从持久化状态里重建，而不是取决于监管器本身有多聪明。

### 第十八步：为什么把监管放在父 actor 而不是每个子 actor

一种看似更简单的设计是让每个子 actor 自己检测失败并重启邻居。quickwit 没有这么做，原因藏在数据流的结构里：`DocProcessor` 失败时，`Indexer` 的邮箱里可能已经堆了半批文档，`Uploader` 可能正在上传上一批 split。此刻若让 `Indexer` 自己重启，它无法判断邮箱里哪些文档已被处理、哪些是孤儿。只有站在父 actor 的视角，才能同时看到「八个邮箱的状态 + 持久化的 publish token + 上一代统计」，做出「杀整代、重建、从 token 继续」的一致决策。监管权上移一层，换的是恢复决策的一致性。代价是父 actor 本身成为单点——若它崩溃，八个子 actor 的 kill switch 也会随之关闭（因为子 switch 是它的后代），整条管道消失。这意味着父 actor 必须足够简单、只处理三类控制消息，不能承载业务逻辑——这正是本页反复强调「父 actor 不转发文档」的原因：让它保持逻辑极简、失败率极低，才配当整条管道的监管者。

## 一次操作里数据怎么变

以「首次启动一条管道，随后控制面给它分配 shard-1，之后 indexer 短暂失败」为例：

| 步 | 触发 | 父 actor 状态 | 子 actor 状态 |
|---|---|---|---|
| 0 | `spawn_indexing_pipeline` | 父 actor 挂到 universe | — |
| 1 | `initialize` | `handles_opt=None` | — |
| 2 | `Spawn` | 拿信号量许可，建子 kill switch | 从 publisher 到 source 依次建出八个 |
| 3 | 派生末 | `generation=1`，`handles_opt=Some` | source 收到 `AssignShards(空集)` |
| 4 | 控制面 `AssignShards(shard-1)` | 更新本地 `shard_ids` | 转发给 source，source 领取分片 |
| 5 | 文档流入 | 每秒 observe | source → … → publisher 持续处理 |
| 6 | indexer 失败 | `healthcheck` 返回 Failure | 八个子 actor 被 kill |
| 7 | 退避 1s | 收到 `Spawn{retry_count:0}` | 重建八个子 actor |
| 8 | 派生末 | `generation=2` | source 收到 `AssignShards(shard-1)` |

第 8 步是关键：新 source 不需要控制面再发一次分配，父 actor 用保存的 `shard_ids` 就恢复了绑定。`indexing_plan_id` 也一并保留，作为 publish token 保证领取幂等。注意第 4 步与第 8 步 source 收到的 `AssignShards` 内容不同：前者是空集（首次启动时父 actor 还没有分片），后者是 `shard-1`（重派生时本地已保存）。source 对两次赋值都做同样的 `assign_shards` 调用——这是同一条消息在「首次」与「恢复」两种语境下的复用。

### 多个 source 的多条管道

若一个索引配了两个 source（比如 file + ingest v2），`IndexingService` 会为它们派生两条独立的 `IndexingPipeline`，各有自己的 `pipeline_id`、八个子 actor、kill switch 与监管循环。控制面发来的 `ApplyIndexingPlanRequest` 按 `PipelineUid` 分别给每条管道发 `AssignShards`——父 actor 的 `shard_ids` 字段作用域仅限自己那一条。这也是为什么 `IndexingService` 用 `HashMap<PipelineUid, IndexingPipelineHandle>` 管理所有管道：生命周期按 pipeline 粒度隔离，一条失败不影响另一条。

### kill switch 的两层作用域

第 6 步的 `terminate()` 杀的是「子 kill switch」——从 `ctx.kill_switch().child()` 派生，只作用于当前代的八个子 actor。父 actor 自己不受影响，所以能继续接收 `Spawn` 重试。若整个 `IndexingService` 被关停，父 actor 自己的 kill switch 被杀，子 switch 作为它的后代一并关闭——两层 switch 构成一个树，关停粒度从「一代」到「整个服务」连续覆盖。

### 监管循环里的两个时间尺度

第 5 步的「每秒 observe」其实是两个不同频率的叠加：`SuperviseLoop` 每 `SUPERVISE_INTERVAL`（1 秒）调度一次，但 `should_check_for_progress` 用 `*HEARTBEAT` 节流「是否有进展」的检查。也就是说，健康判定每秒做一次，而「actor 是否卡住」的判定按心跳周期做——后者更昂贵，所以频率更低。`next_check_for_progress` 这个 `Instant` 字段就是把两个频率解耦的开关：派生成功时初始化为 `now + HEARTBEAT`，之后每次真正检查再往后推一个心跳。这个细节解释了为什么短暂的 CPU 尖峰不会立刻触发重启——父 actor 要给子 actor 至少一个心跳周期的时间证明自己还在推进。

### 一代与下一代之间的统计连续性

第 6 步失败前，前一代已经处理过的文档数不会丢失：`spawn_pipeline` 成功末尾把当前 `statistics` 存进 `previous_generations_statistics`，新一代的 `perform_observe` 把它与新 actor 的计数相加。运维看到的 `num_docs` 是跨代累计值——这正是「单个子 actor 失败不让整条管道消失」在可观测性上的体现：进度连续、代际可查。

### 管道正常结束的路径

若 source 是有限输入（比如文件源读完了），八个子 actor 会陆续 `Success` 退出。`healthcheck` 发现 `healthy_actors` 为空且没有失败者，返回 `Health::Success`，`perform_health_check` 直接 `Err(ActorExitStatus::Success)`——父 actor 正常结束，不再重派生。这与「失败重启」形成对照：成功是终止条件，失败才是重启条件。

## 关键取舍

**父 actor 自己监管 vs 用通用 Supervisor 包装。** 通用 supervisor 只提供「失败就重启单个 actor」的简单策略；`IndexingPipeline` 需要聚合八个 actor 的健康、保留跨代统计、在失败时杀整代重建。自己实现 `SuperviseLoop` 换来细粒度控制，代价是要手写 `healthcheck`、`terminate`、退避逻辑——这段复杂度被集中在 `indexing_pipeline.rs` 一个文件里。

**逆依赖顺序构造 vs 先建上游再补下游邮箱。** 逆序构造让每段拿到的下游邮箱都是现成的，代价是 source 邮箱必须提前创建（因为 publisher 需要它）。`create_mailbox` 与 `set_mailboxes` 的组合解决了这个循环依赖，比「先建后补」更不容易出错。

**杀整代重建 vs 只重启失败的子 actor。** 八段是一条紧耦合的数据流——indexer 死了，doc processor 发往它的邮箱会阻塞，uploader 也拿不到新 split。只重启一段会留下邮箱状态不一致；杀整代重建保证八个 actor 的邮箱与 kill switch 全部一致。代价是短暂中断与重放，换来的是状态干净。

**退避重试 vs 立即重试。** `wait_duration_before_retry` 用 2 的幂递增到 10 分钟上限，避免 metastore 长时间不可用时疯狂重试。注释里的「>=8→5mn」与实现的 10 分钟上限有漂移，但指数退避的意图明确。

## 边界与常见误解

**误解一：以为父 actor 转发文档。** 不转发。文档在八个子 actor 之间按邮箱直传，父 actor 只处理 `Spawn`、`SuperviseLoop`、`AssignShards` 三类控制消息。

**误解二：以为用了 `Supervisor` 包装。** 没有。`IndexingPipeline` 自己遍历 `supervisables()` 做聚合健康检查，与 `DeleteTaskPipeline` 的 supervisor 包装是两种不同做法。

**误解三：以为子 actor 按数据流顺序启动。** 反了。它按逆依赖顺序启动——publisher 最先、source 最后——因为每个 actor 的构造参数需要下游邮箱。

**误解四：以为单个子 actor 失败只重启它自己。** 不是。任一失败触发 `terminate()` 杀整代，再重派生八个。这是为了避免邮箱状态不一致。

**误解五：以为 `AssignShards` 会重建管道。** 不会。运行中只转发给 source；只有管道不在运行时才等下次重派生时重发。分片变化本身不触发重启。

**误解六：以为重派生后分片分配丢了。** 不会。父 actor 保存 `shard_ids` 与 `indexing_plan_id`，`spawn_pipeline` 末尾重新发给新 source。

**误解七：以为 `SPAWN_PIPELINE_SEMAPHORE` 限制运行中的管道数。** 不是。它只在派生期间持有，容量 10 限制的是「同时派生」的管道数，派生完成即释放。

**误解八：以为 `generation` 是 actor 的 id。** 它是管道代数，每次成功派生递增；跨代统计累加到 `previous_generations_statistics`，让进度连续。

**误解九：以为索引被删会让管道无限重试。** 不会。`MetastoreError::NotFound` 被特判成 `ActorExitStatus::Success`，管道正常退出。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-indexing/src/actors/indexing_pipeline.rs` | `IndexingPipeline` / `IndexingPipelineHandles` | 父 actor 状态与八句柄 |
| 同上 | `spawn_pipeline` / `Spawn` | 逆序派生与全局信号量 |
| 同上 | `SuperviseLoop` / `healthcheck` / `perform_health_check` | 每秒聚合健康与失败重启 |
| 同上 | `AssignShards` / `SPAWN_PIPELINE_SEMAPHORE` | 分片转发与派生限流 |
| `quickwit/quickwit-indexing/src/actors/indexing_service.rs` | `IndexingService` / `IndexingPipelineHandle` | 父 actor 的组装与派生 |
| `quickwit/quickwit-indexing/src/source/mod.rs` | `Assignment` / `SourceActor` | 分片分配消息与 source 行为 |
| `quickwit/quickwit-actors/src/supervisor.rs` | `Supervisable` / `Health` | 健康状态三档判定 |

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit-indexing/actors/indexing_pipeline.rs` 的级联与监管实现。
- [Quickwit 架构文档](https://quickwit.io/docs/overview/architecture)：索引管道的组件分工。
- [Quickwit issue #1638](https://github.com/quickwit-oss/quickwit/issues/1638)：`SPAWN_PIPELINE_SEMAPHORE` 的限流背景。

## 与主核 / AI 的关系

主核用直接函数调用与事务串联写入步骤；quickwit 用 actor 级联与邮箱串联，父 actor 只做监管。三条启示：

1. **控制平面与数据平面要分开。** 父 actor 不碰文档，只在启动与失败时介入；数据直接在子 actor 之间流动。给 agent 设计管道时，把「编排」与「处理」拆成两类消息，可让两者独立扩展。
2. **紧耦合的流水线要整代重建。** 子 actor 之间通过邮箱持有状态，单段重启会留下不一致；杀整代、按逆依赖顺序重建、重放保存的绑定信息，是更安全的恢复策略。
3. **限流要放在「昂贵动作」的入口。** `SPAWN_PIPELINE_SEMAPHORE` 只包住派生过程，不限制运行中的管道——把约束放在真正消耗资源的位置，既保护了 metastore，又不牺牲并发。
