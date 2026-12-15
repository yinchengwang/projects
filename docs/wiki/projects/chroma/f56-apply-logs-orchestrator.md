---
project: chroma
feature: apply-logs-orchestrator
title: ApplyLogsOrchestrator：把日志逐条应用到段，旧段留作回滚
page_type: feature
schema_version: 2
refs:
  - path: rust/worker/src/execution/orchestration/apply_logs_orchestrator.rs
    symbols: [ApplyLogsOrchestrator, ApplyLogsOrchestratorResponse, ApplyLogsOrchestratorError, ExecutionState, initial_tasks, finish_materialized_output]
  - path: rust/worker/src/execution/orchestration/compact.rs
    symbols: [ExecutionState, CollectionCompactInfo, CompactionContext, CompactWriters, run_apply_logs]
  - path: rust/worker/src/execution/operators/apply_log_to_segment_writer.rs
    symbols: [ApplyLogToSegmentWriterOperator, ApplyLogToSegmentWriterInput, ApplyLogToSegmentWriterOutput]
  - path: rust/worker/src/execution/operators/commit_segment_writer.rs
    symbols: [CommitSegmentWriterOperator, CommitSegmentWriterInput, CommitSegmentWriterOutput]
  - path: rust/worker/src/execution/operators/flush_segment_writer.rs
    symbols: [FlushSegmentWriterOperator, FlushSegmentWriterInput, FlushSegmentWriterOutput]
  - path: rust/worker/src/execution/operators/seal_operator.rs
    symbols: [SealOperator, SealInput, SealOutput]
  - path: rust/types/src/flush.rs
    symbols: [SegmentFlushInfo, CollectionFlushInfo]
---

# ApplyLogsOrchestrator：把日志逐条应用到段，旧段留作回滚

## 先讲个场景

合拢（compaction）是 chroma 把「日志里的新数据」并进「段里的旧数据」的过程。日志服务里的记录是按位点排好的操作序列，段里的记录是不可变的列式文件；合拢要做的事，就是把位点区间里的每条日志按 offset id 顺序应用到对应的段 writer 上，再把 writer 提交、刷盘，最后拿新文件的清单去目录注册。

这一步最怕的是「中途失败」。假设有三类段：记录段、元数据段、向量段，它们各自有一份 writer。如果应用日志时直接改正在被读者使用的那份段文件，一旦某类段写到一半出错，读者就会读到半新半旧的损坏数据。chroma 的做法不是原地改文件，而是让 `ApplyLogsOrchestrator` 把日志写出一套全新的段文件，旧文件原封不动留在原地——直到新的版本文件被注册成功，旧文件始终是查询可以回退的目标。

这一页就沿着 `apply_logs_orchestrator.rs` 把这件事讲透：一个 orchestrator 怎样把一批已经物化的日志，拆成发给三类段 writer 的并行任务、怎样用一张按 `SegmentUuid` 计数的表等齐所有任务、怎样按「apply → commit → flush」的阶段链推进、以及每一步失败时为什么不会破坏正在被读的旧段。

## 一句话职责

`ApplyLogsOrchestrator` 接收 `LogFetchOrchestrator` 物化好的 `MaterializeLogOutput` 列表，按段 scope 把每批日志派给记录/元数据/向量三类 `ApplyLogToSegmentWriterOperator` 并发应用，用 `ExecutionState` 状态机串起 apply、commit、flush，收齐各段 `SegmentFlushInfo` 后通过响应交给上层注册，全程只写新段文件、不碰旧段。

## 机制是什么

### 它由合拢上下文构造，不是一个人在战斗

`ApplyLogsOrchestrator::new` 只接两样东西：一个 `CompactionContext` 的引用和一份 `Option<Vec<MaterializeLogOutput>>`。上下文克隆进 orchestrator，里面装着 `log`、`sysdb`、`blockfile_provider`、`hnsw_provider`、`spann_provider`、`dispatcher` 以及一批合拢参数（`fetch_log_batch_size`、`shard_size`、`rebuild_info` 等）。物化日志是 `LogFetchOrchestrator` 已经准备好的——这一步之前，原始日志已经按段分片、同一 id 的多次操作已经折叠成带状态的记录。

构造时 `state` 被直接置为 `ExecutionState::MaterializeApplyCommitFlush`。这个枚举在 `compact.rs` 里定义，只有四个变体：`Pending`、`Partition`、`MaterializeApplyCommitFlush`、`Register`。也就是说 orchestrator 自己并不从 `Pending` 起步——分区、拉日志、物化都在上游完成了，它接手的是状态机的第三段；跑完自己的活，把 `state` 翻到 `Register` 就收尾。上层 `CompactOrchestrator::run_apply_logs` 拿到响应后，才走 `run_register` 把新段登记进目录。职责切得很干净：这个 orchestrator 只负责「把日志写进新段」，不负责「让新段生效」。

### 一次响应装着什么

`ApplyLogsOrchestratorResponse` 有五个字段：`job_id`（就是 `CollectionUuid` 转过来的 `JobId`）、`total_records_post_compaction`（合拢后的记录总数）、`flush_results: Vec<SegmentFlushInfo>`（本次刷出的所有段文件清单）、`collection_logical_size_bytes`（逻辑字节数）和 `schema`（可能被元数据段更新过的新 schema）。这套响应是上层注册的输入——`run_register` 拿着 `flush_results` 去写版本文件、更新目录。

如果日志本来就是空的，`run_apply_logs` 不会构造 orchestrator，而是直接返回 `new_with_empty_results`：记录数与字节数沿用集合里的旧值，`flush_results` 为空。这是一个重要的短路——没有新数据就没有新段，注册阶段看到空清单会跳过版本更新。

### 任务的粒度：按集合活跃 scope 分三类

`create_apply_log_to_segment_writer_tasks` 是任务派发的核心。它对一份 `PartitionedMaterializeLogsResult`（已经分好片的物化日志）做三道独立的 `if`，分别检查 `SegmentScope::RECORD`、`METADATA`、`VECTOR` 是否 active：

- 记录段：`ChromaSegmentWriter::RecordSegment`，`ApplyLogToSegmentWriterInput` 带上 `record_writer`、克隆的物化日志、`record_reader`，schema 传 `None`。
- 元数据段：`ChromaSegmentWriter::MetadataSegment`，输入里额外带上当前集合的 `schema`，因为写元数据可能改变 schema。
- 向量段：`ChromaSegmentWriter::VectorSegment`，输入同样带 `record_reader`，schema 也为 `None`。

每派一个任务，就往 `num_uncompleted_tasks_by_segment: HashMap<SegmentUuid, usize>` 里给对应 writer 的 id 加一。这张表是整页最关键的计数器——后面每个任务回来就减一，减到零才触发 commit。注意它按 **SegmentUuid** 计数而不是按 scope：同一类段可能有多个分片 writer，每个分片单独计。

三类任务各自包成 `ApplyLogToSegmentWriterOperator` 的 `TaskMessage`，用 `wrap` 包上取消令牌后返回给 `initial_tasks`，由 `Orchestrator::run` 统一送进 dispatcher。三类 writer 拿的是同一份物化日志的克隆——记录段、元数据段、向量段各取自己需要的字段。

### 状态推进的相位链

单个分段写完后，orchestrator 经由 `Handler<TaskResult<ApplyLogToSegmentWriterOutput, ...>>` 收到结果。它先做两件事：如果回来的是 `MetadataSegmentWriter` 且消息里带 `schema_update`，就把新 schema 合并进 `CollectionCompactInfo.schema`（合并失败以 `ApplyMaterializedLogError::Schema` 终止整个编排）；然后把该 `segment_id` 的未完成任务数减一。

当某个段的任务数降到零、且 `num_uncompleted_materialization_tasks` 也为零时，取出对应的 `segment_writer`，派一个 `CommitSegmentWriterOperator` 任务。commit 回来后，如果是 `RecordSegmentFlusher`，就把它的 `count()` 写回 `collection.total_records_post_compaction`；然后立刻派 `FlushSegmentWriterOperator` 任务。flush 回来后，把 `flush_info` 压进 `flush_results`，从计数表里移除该段；当表空了，调用 `finish_materialized_output` 收尾。这就是「apply → commit → flush」的三段相位链——每一段都是独立任务，失败经 `ok_or_terminate` 冒泡成 `ApplyLogsOrchestratorError` 终止整个编排，不会留下半提交的段。

### 失败为什么不会损坏旧段

答案是三个不变量叠在一起。第一，writer 写的是新建的 shard（`CompactWriters::create_new_shard`），不是旧段文件；old 段的路径还在目录里指向旧文件。第二，`flush` 产出的 `SegmentFlushInfo` 只是「新文件在哪」的清单，它先攒在响应里，不写目录；真正让新文件生效的是上层 `RegisterOrchestrator` 写版本文件那一步。第三，任何一个任务出错都走 `terminate_with_result(Err(...))`，响应根本不会进入注册阶段。因此中途失败时，读者继续按旧版本文件读旧段——新段文件可能留下孤儿，但那是 GC 的事，不影响读路径。

<figure class="wiki-viz" data-viz="chroma-alo-relate" data-kind="graph-relate" data-title="ApplyLogsOrchestrator 的指向关系"></figure>

## 数据结构长什么样

### orchestrator 自己持有的字段

`ApplyLogsOrchestrator` 结构体有十来个字段，可以分成四组。第一组是上下文与通信：`context: CompactionContext`、`result_channel: Option<Sender<Result<ApplyLogsOrchestratorResponse, ApplyLogsOrchestratorError>>>`。`result_channel` 是一个 oneshot sender，`terminate_with_result` 把最终结果（成功或失败）通过它送回 `run` 的调用方。

第二组是进度计数：`num_uncompleted_materialization_tasks: usize` 与 `num_uncompleted_tasks_by_segment: HashMap<SegmentUuid, usize>`。前者记还在跑的物化任务数，后者按段 id 记还在跑的 apply 任务数。第三组是产物与状态：`flush_results: Vec<SegmentFlushInfo>`、`state: ExecutionState`、`materialized_log_data: Option<Vec<MaterializeLogOutput>>`。`materialized_log_data` 在 `initial_tasks` 里被 `take()` 出来——只能取一次，取完就是 `None`，这是防止重复派发的一个重要保护。

第四组是统计与追踪：`collection_logical_size_delta_bytes: i64`（逻辑字节数的增量，可正可负）、`num_materialized_logs: u64`（应用到刷盘的总日志条数，最后报给 `CompactionMetrics::total_logs_applied_flushed`）、`segment_spans: HashMap<SegmentUuid, Span>`（每类段一个 OTel span，把同一段的任务归到一条 trace 上）、`metrics: CompactionMetrics`。

把这些字段按生命周期排一遍会更清楚。`context` 与 `metrics` 从构造到结束一直在；`materialized_log_data` 只在开头出现，被 `take()` 之后就退出舞台；`num_uncompleted_tasks_by_segment` 从第一份任务派发开始记账，随着 apply 回来逐步减一、随着 flush 回来逐步删键，直到表空；`flush_results` 从第一个 flush 回来开始增长，收尾时整个被 `std::mem::take` 走、装进响应。`result_channel` 是最后的出口，只在 `terminate_with_result` 里用一次。读懂这个生命周期，就读懂了 orchestrator 的整条主线——它本质上是在把一份日志列表，经过四组字段的接力，变成一份文件清单。

### 相位状态只有四态

`ExecutionState` 定义在 `compact.rs`：`Pending`、`Partition`、`MaterializeApplyCommitFlush`、`Register`。合拢的完整流程会依次经过这四态，但 `ApplyLogsOrchestrator` 只负责其中一态：构造时直接置为 `MaterializeApplyCommitFlush`，收尾时翻到 `Register`。`Pending` 与 `Partition` 属于更上游的合拢调度，`Register` 属于更下游的注册编排。这种「一个 orchestrator 占一个相位」的切法，让每个 phase 的失败都能定位到具体的编排器，而不用在一大坨状态里找是哪一步出了问题。

### 错误枚举是一张故障地图

`ApplyLogsOrchestratorError` 有近二十个变体，几乎每个都对应相位链上的一步：`ApplyLog`、`Commit`、`Flush`、`Seal` 对应四个算子的失败；`HnswSegment`、`MetadataSegment`、`RecordSegmentReaderShard`、`RecordSegmentWriterShard`、`SpannSegment` 对应创建各类 writer 的失败；`Channel` 对应 dispatcher 投递失败；`Result` 对应 oneshot 接收失败；`Panic` 对应任务 panic；`InvariantViolation` 对应内部不变量（比如物化数据没设置、任务计数找不到）；`Aborted` 是唯一被映射成 `ErrorCodes::Aborted` 的变体——`code()` 方法里只有它走 `Aborted`，其余全是 `Internal`。`should_trace_error()` 则细分：`Aborted` 恒真，其余委托给内部错误自己的判断。这张枚举读下来，就是整条合拢路径的故障清单。

### 三张图读什么

本节配的三张图分别看三个切面。`graph-relate` 看 orchestrator 与上下文、writer、算子任务、响应之间的持有关系——谁持有谁，答案直接决定失败时谁受影响。`step-machine` 把 `ExecutionState` 的四态推进做成逐步动画，每步只改一个字段，看清「apply 完哪个字段变、commit 完哪个字段变」。`collection-state` 展示计数表 `num_uncompleted_tasks_by_segment` 此刻装着哪些段 id、每个还剩几个任务——这是理解「为什么表空了才算完成」的直接方式。

<figure class="wiki-viz" data-viz="chroma-alo-steps" data-kind="step-machine" data-title="ApplyLogsOrchestrator 的逐步状态变化"></figure>

<figure class="wiki-viz" data-viz="chroma-alo-state" data-kind="collection-state" data-title="ApplyLogsOrchestrator 此刻的集合状态"></figure>

## 怎么实现的

### 第一步：接收物化输出，决定要不要封段

`initial_tasks` 是 `Orchestrator` trait 的入口。它先 `take()` 出 `materialized_log_data`——如果还是 `None`，直接以 `InvariantViolation("Materialized log data should have been set")` 终止。这说明上游必须设置好数据，orchestrator 不会自己造。

接着遇到分叉：如果 `context.shard_size` 是 `Some` 且不等于零、且当前不是 rebuild（`is_rebuild()` 为假），就走封段路径。它从上下文拿到 writers 和 collection，累加所有输出的 `collection_logical_size_delta`，然后派一个 `SealOperator` 任务就返回——不再直接派 apply 任务。`SealInput` 里装着 writers、所有物化输出、`shard_size`、collection 以及三个 provider。封段算子会把活跃分片切成新分片，把物化输出按 offset id 拆成多份（`split_materialized_outputs`），产出 `SealOutput`（含 `sealed_writers` 与 `split_materialized_outputs`）。rebuild 时跳过封段，是因为重建不需要把旧分片封起来——注释写得很清楚："No sealing required during rebuild operations"。

不走封段路径时，把 `collection_logical_size_delta_bytes` 归零（或从各输出累加，看是否在 rebuild 分支），然后遍历每个 `MaterializeLogOutput`：如果 `result.is_empty()` 就终止（不允许应用空输出），否则累加逻辑大小增量，调 `create_apply_log_to_segment_writer_tasks` 生成任务并追加进待派发列表。

### 第二步：按 scope 派发并行 apply 任务

`create_apply_log_to_segment_writer_tasks` 前面已经说过三路 `if`。这里补几个细节。首先它一进来就把这批日志的长度累加进 `num_materialized_logs`——统计口径是「应用了多少条日志」。然后 `context.get_segment_writers()?` 拿到 `CompactWriters`（含 `record_reader`、`metadata_writer`、`record_writer`、`vector_writer`）。注意读的是 `record_writer` 与 `record_reader`：元数据段与向量段的 apply 任务都带 `record_reader`，因为它们要按 offset id 查记录内容来定位要改的文档和向量。

每路任务都用 `wrap(operator, input, ctx.receiver(), cancellation_token)` 包成 `TaskMessage`，与一个 span 一起推入 `Vec<(TaskMessage, Option<Span>)>`。`wrap` 把取消令牌传进去，意味着上游一取消，所有 apply 任务一起停。任务不带 span 的情况只有封段任务（`tasks.push((task, None))`），因为封段还没进入具体段的处理。

### 第三步：apply 回收与 schema 合并

`Handler<TaskResult<ApplyLogToSegmentWriterOutput, ApplyLogToSegmentWriterOperatorError>>` 处理 apply 回来的结果。第一步 `ok_or_terminate(message.into_inner(), ctx)`——任务失败就终止。

然后是一个特殊分支：如果 `message.segment_type == "MetadataSegmentWriter"` 且带 `schema_update`，就走 schema 合并。它从 `context.get_collection_info_mut()` 拿可变的 `CollectionCompactInfo`，`schema.take()` 出旧 schema，调 `existing.merge(&update)`。合并成功写回，失败则构造 `ApplyLogsOrchestratorError::ApplyLog(ApplyMaterializedLogError::Schema(err))` 终止；如果根本没有旧 schema，报 `SchemaError::InvalidSchema { reason: "schema not found" }`。为什么要在这里合并？因为元数据列可以随日志写入新增 key，schema 必须跟着长——schema 是元数据段的产物，只有它写的时候才知道有没有新字段。

接着减计数：`num_uncompleted_tasks_by_segment.entry(segment_id).and_modify(|v| *v -= 1)`。然后读剩余数，如果找不到对应条目就 `InvariantViolation("segment writer task count not found")` 终止。当 `num_tasks_left == 0 && num_uncompleted_materialization_tasks == 0` 时，说明这个段的所有 apply 任务都完成了，取出 writer 派 commit。

### 第四步：commit 回收与记录计数

`Handler<TaskResult<CommitSegmentWriterOutput, CommitSegmentWriterOperatorError>>` 相对简单。先 `ok_or_terminate` 过一遍错误。然后判断 flusher 类型：如果是 `ChromaSegmentFlusher::RecordSegment`，就拿 `record_segment_flusher.count()` 写到 `collection.total_records_post_compaction`——记录段的 flusher 知道自己刷了多少条，这是合拢后记录数的权威来源。最后无条件派 `FlushSegmentWriterOperator` 任务，把 commit 产出的 flusher 交给它。commit 与 flush 分开，是因为 commit 把 writer 转成不可变 flusher、flush 才真正把文件写到对象存储——两步失败的影响面不同，分开才能分别报告。

### 第五步：flush 回收与收尾

`Handler<TaskResult<FlushSegmentWriterOutput, FlushSegmentWriterOperatorError>>` 是最后一道回收。`ok_or_terminate` 后，从消息里取 `flush_info.segment_id`，移除对应的 OTel span（注释说 "Drops the span so that the end timestamp is accurate"——让 span 在这里结束，时间戳才准）。然后把 `flush_info` 压进 `flush_results`，从 `num_uncompleted_tasks_by_segment` 移除该段。当表空了，调用 `finish_materialized_output`。

`finish_materialized_output` 做四件事：把 `num_materialized_logs` 累加进 `CompactionMetrics`；把 `state` 翻到 `ExecutionState::Register`；取集合信息，算 `collection_logical_size_bytes = size_bytes_post_compaction.saturating_add_signed(collection_logical_size_delta_bytes)`（用饱和加法防止溢出取负）；最后组装 `ApplyLogsOrchestratorResponse` 送进结果通道。注意这里有一个选择性重建的细节：如果 `rebuild_info.segment_scopes` 非空，说明有些段没参与本次重建、它们的 `flush_info` 不在 `flush_results` 里，于是从 `original_segment_flush_infos` 把那些段补进清单——这样版本文件才会包含所有段，不会漏掉未重建的段。

### 第六步：封段回来的分支

前面说过封段路径派了 `SealOperator` 就返回。`Handler<TaskResult<SealOutput, SealOperatorError>>` 处理它。这里错误分类更细：`Seal` 变体本身包 `TaskError::TaskFailed`，而 `Panic` 与 `Aborted` 被转成 `InvariantViolation("Seal task failed")`——因为封段不该 panic 或被中止，出现了就是内部不变量被破坏。

成功后，把 `seal_output.sealed_writers` 写回 `collection_info.writers`（下次 create 就基于新分片）。然后遍历 `seal_output.split_materialized_outputs`：每份如果 `shards.is_empty()` 就终止，否则调 `create_apply_log_to_segment_writer_tasks` 生成任务，并立即逐个送进 dispatcher——注意这里是立刻 dispatch，不像初始路径那样攒成列表返回。这条分支把「封段 → 按新分片拆日志 → 并行 apply」串成一条链，是分片合拢的核心。

## 一次操作里数据怎么变

把一次普通的三段合拢摊开看（无分片、有非空日志）：

1. **起点**：`state = MaterializeApplyCommitFlush`，`flush_results = []`，`num_uncompleted_tasks_by_segment = {}`，`num_materialized_logs = 0`。`materialized_log_data` 装着上游物化的若干输出。集合的版本文件指向旧段文件。
2. **`initial_tasks`**：`take()` 出物化数据；无 `shard_size` 走直接路径。对每份输出累加字节增量、统计日志条数、调 `create_apply_log_to_segment_writer_tasks`——三类 scope 各派一个任务，计数表变成 `{record_id: 1, metadata_id: 1, vector_id: 1}`，返回三个 apply 任务。
3. **apply 回来（第一次）**：元数据段任务先回，带 `schema_update`，`CollectionCompactInfo.schema` 合并成新 schema；该段计数减到 0，派它的 commit 任务。计数表 `{record:1, metadata:0, vector:1}`。
4. **apply 回来（其余）**：记录段与向量段也陆续回到 0，各自派 commit。计数表三个键都还在，值都是 0。
5. **commit 回来（记录段先）**：flusher 是 `RecordSegment`，`total_records_post_compaction` 更新成 flusher.count()；派 flush 任务。
6. **flush 回来**：`flush_info` 压进 `flush_results`，该段从计数表移除。三段都走完后表空。
7. **`finish_materialized_output`**：`state` 翻到 `Register`，算出新的逻辑字节数，组装 `ApplyLogsOrchestratorResponse` 送回。此刻 `flush_results` 有三条 `SegmentFlushInfo`，但目录里的版本文件还指向旧段。
8. **上层注册**：`run_register` 拿响应写新版本文件、更新目录。只有这一步成功，读者才切到新段；在此之前，一切失败都让旧段继续服务。

这条链上最关键的一行是第 6 步的「表空」判断——它是「所有段都刷完」的唯一信号。少一个 flush 回来，orchestrator 就永远停在等待态，不会提前把半成品交给注册阶段。

再看两个变量的跨步骤变化。`collection_logical_size_delta_bytes` 在第 2 步从各物化输出累加得到，第 7 步才用饱和加法并进 `collection.size_bytes_post_compaction`——中间几步它只是个旁观者，不会边写边改集合大小。`total_records_post_compaction` 则相反，在第 5 步记录段的 commit 回来时就被 `flusher.count()` 覆盖，属于「边做边更新」。两个变量的更新时机不同，是因为前者要等所有段都确认才能算总量，后者只认记录段这个权威来源。

schema 的变化也发生在中间：第 3 步元数据段 apply 回来时，如果带 `schema_update`，集合的 schema 当场合并。这意味着一次合拢里 schema 可能在「写元数据段」这一步悄悄长大，等到响应返回时，`ApplyLogsOrchestratorResponse.schema` 已经是合并后的新版本——上层注册阶段拿到的正是这个新 schema。

## 关键取舍

**写新段而不原地改。** 这是整页的核心取舍。代价是每次合拢都要多写一套完整段文件、多一次对象存储上传；收益是合拢中途失败时旧段完好无损，读者无感。这个取舍和 WAL3 的不可变 fragment、版本文件的谱系是一脉相承的——chroma 整个存储栈都建立在「新版本另写、旧版本保留、靠清单切换」的模型上。

**按 SegmentUuid 计数而不是按 scope。** 一个 scope 可能有多个分片 writer（尤其封段之后），按 uuid 计数才能知道每个具体 writer 什么时候可以 commit。代价是计数表更复杂，收益是分片合拢时不同分片互不阻塞。

**apply、commit、flush 拆成三个算子任务。** 三步走让每一步的失败边界清晰：apply 失败只是内存 writer 的状态不对，commit 失败是 writer 没能变成不可变 flusher，flush 失败才是对象存储写失败。若合成一步，上层只能看到一个笼统的「写段失败」，无法判断该重试哪一段。

**schema 合并放在 apply 回收里。** 元数据段的任务完成后才知道有没有新 metadata key，schema 必须在这里合并；放在开头拿不到，放在注册阶段又太晚。代价是 apply 回收逻辑里混入了一段 schema 处理，职责略重。

**封段路径立即 dispatch、普通路径攒列表。** 普通路径把任务列表返回给 `Orchestrator::run` 统一投递，封段路径在 handler 里立刻 send——因为封段输出是多份的，要边拆边发，攒起来反而丢失「按分片顺序处理」的语义。

## 边界与常见误解

- **误解：orchestrator 自己应用日志。** 不。它只派任务、收结果、推进状态；真正把物化记录写进 writer 的是 `ApplyLogToSegmentWriterOperator`。orchestrator 是编排者，不是执行者。
- **误解：三段都 active 时任务数是三。** 不一定。任务数按 `SegmentUuid` 计，封段后同一 scope 可能有多个分片 writer，每个分片各自加一；只有 `scope_is_active` 为真的段才派任务，选择性重建时某些 scope 根本不参与。
- **误解：中途失败要手动回滚旧段。** 不。旧段从未被碰过，目录里的版本文件仍指向它；失败走 `terminate_with_result(Err(...))`，响应不会进注册阶段，自然无需回滚。
- **误解：`state = Register` 时新段已经生效。** 不。`Register` 只是响应准备就绪的状态，`flush_results` 还是内存里的清单；真正让新段生效的是上层 `RegisterOrchestrator` 写版本文件那一步。
- **误解：三段 flush 完就可以结束，不必等物化任务。** 不。判断条件是 `num_tasks_left == 0 && num_uncompleted_materialization_tasks == 0` 双条件，少一个都不触发 commit。
- **误解：rebuild 时也要封段。** 不。`shard_size` 存在且非零时还要看 `!is_rebuild()`；rebuild 明确跳过封段，注释写得很直接。
- **误解：空日志也会构造 orchestrator。** 不。`run_apply_logs` 在 `log_fetch_records.is_empty()` 时直接返回 `new_with_empty_results`，连 orchestrator 都不 new。
- **误解：中途失败会留下半写的段被读到。** 不。新段写入的是新建 shard，目录仍指向旧版本文件；失败走 `terminate_with_result(Err(...))`，根本不会进注册阶段。新文件若留下孤儿是 GC 后续处理的事。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/worker/src/execution/orchestration/apply_logs_orchestrator.rs` | `ApplyLogsOrchestrator` | 应用日志的编排主体与四态状态机 |
| `rust/worker/src/execution/orchestration/compact.rs` | `ExecutionState`、`run_apply_logs` | 状态枚举与合拢上下文的调用入口 |
| `rust/worker/src/execution/operators/apply_log_to_segment_writer.rs` | `ApplyLogToSegmentWriterOperator` | 把物化记录写进段 writer 的算子 |
| `rust/worker/src/execution/operators/commit_segment_writer.rs` | `CommitSegmentWriterOperator` | 把 writer 提交成不可变 flusher |
| `rust/worker/src/execution/operators/flush_segment_writer.rs` | `FlushSegmentWriterOperator` | 把 flusher 刷成新段文件并产出 flush_info |
| `rust/worker/src/execution/operators/seal_operator.rs` | `SealOperator` | 封活跃分片并按 offset id 拆物化输出 |
| `rust/types/src/flush.rs` | `SegmentFlushInfo` | 新段文件清单，注册阶段的输入 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)
- [Chroma 官方文档：Compaction](https://docs.trychroma.com/docs/concepts)
- [Rust tokio oneshot 通道文档](https://docs.rs/tokio/latest/tokio/sync/oneshot/index.html)

## 与主核 / AI 的关系

与主核（多模态数据库内核 `engine/db/`）相比，`ApplyLogsOrchestrator` 体现的是「编排层承担一致性」的思路：主核把事务边界放在 `txn/` 与 WAL 的 LSN 里，而这里把一致性放在「状态机 + 段 uuid 计数 + 版本文件延迟切换」三件事上。两者都在解决「中途失败不损坏读者看到的数据」，但主核靠锁和 MVCC，chroma 靠不可变文件与清单切换。

对 agent 工程的启示有三条。其一，**破坏性更新要先写新版本再切指针**——agent 修改长期状态时，永远不要原地覆盖正在被读取的版本。其二，**多分支任务要有显式的完成信号**（这里的 `num_uncompleted_tasks_by_segment` 表），不能靠「大概都回来了」的直觉。其三，**失败要分类到具体相位**（apply/commit/flush/注册各自一个错误变体），agent 才能决定重试哪一步而不是全盘重来。
