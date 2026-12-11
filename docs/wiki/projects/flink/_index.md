---
project: flink
page_type: overview
display_name: flink
repo: https://github.com/apache/flink
license: Apache-2.0
language: Java
stars: 26489
stars_as_of: 2026-11-22
refs:
  - path: flink-runtime/src/main/java/org/apache/flink/runtime/checkpoint/CheckpointCoordinator.java
    symbols: [CheckpointCanceller]
  - path: flink-runtime/src/main/java/org/apache/flink/runtime/checkpoint/PendingCheckpoint.java
    symbols: [PendingCheckpoint]
  - path: flink-runtime/src/main/java/org/apache/flink/streaming/runtime/tasks/StreamTask.java
    symbols: [ResumeWrapper]
  - path: flink-runtime/src/main/java/org/apache/flink/streaming/runtime/tasks/SubtaskCheckpointCoordinatorImpl.java
    symbols: [SubtaskCheckpointCoordinatorImpl]
---

# flink

## 一句话职责

flink 的机制参考页：覆盖它在 8 个机制分组里的 104 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（104 篇 / 8 组）

### A 作业图与流批统一

- [StreamGraph 到 JobGraph 的编译](a01-stream-graph-job-graph.md)
- [StreamNode 的算子链合并条件](a02-stream-node.md)
- [ResultPartitionType 的批流分区语义](a03-result-partition-type.md)
- [HYBRID_FULL 的可重消费快照](a04-h-y-b-r-i-d--f-u-l-l.md)
- [BatchExecutionStateBackend 的排序键后端](a05-batch-execution-state-backend.md)
- [NonCheckpointingStorageAccess 的批作业存储](a06-non-checkpointing-storage-access.md)
- [BatchExecutionInternalTimeService 的定时器队列](a07-batch-execution-internal-time-service.md)
- [StreamExecutionEnvironment 的执行模式入口](a08-stream-execution-environment.md)
- [ExecutionPlan 的物理执行计划](a09-execution-plan.md)
- [OperatorChain 的 barrier 广播](a10-operator-chain-barrier.md)
- [slot 共享与并行子任务放置](a11-slot.md)
- [JobGraph 的 checkpoint 设置传递](a12-job-graph-checkpoint.md)
- [流批统一的用户可见承诺](a13-topic13.md)

### B Checkpoint 协调器：触发与提交

- [CheckpointCoordinator 的 triggerCheckpoint 请求选择](a14-checkpoint-coordinator-trigger-checkpoint.md)
- [startTriggeringCheckpoint 的异步触发链](a15-start-triggering-checkpoint.md)
- [CheckpointPlan 的三类任务集合](a16-checkpoint-plan.md)
- [CheckpointTriggerRequest 的排队与取消](a17-checkpoint-trigger-request.md)
- [createPendingCheckpoint 的 id 分配与锁外调用](a18-create-pending-checkpoint.md)
- [initializeCheckpointLocation 的存储位置解析](a19-initialize-checkpoint-location.md)
- [receiveAcknowledgeMessage 的四态确认分派](a20-receive-acknowledge-message.md)
- [acknowledgeTask 的 notYetAcknowledgedTasks 移交](a21-acknowledge-task-not-yet-acknowledged-tasks.md)
- [completePendingCheckpoint 的 finalize 与 subsume](a22-complete-pending-checkpoint-finalize.md)
- [CheckpointCanceller 的超时中止](a23-checkpoint-canceller.md)
- [abortPendingCheckpoints 的批量失败](a24-abort-pending-checkpoints.md)
- [CheckpointFailureManager 的容错计数](a25-checkpoint-failure-manager.md)
- [sendAcknowledgeMessages 的提交通知](a26-send-acknowledge-messages.md)

### C Barrier：注入、序列化与对齐

- [CheckpointBarrier 的字段与 withOptions](b01-checkpoint-barrier-with-options.md)
- [EventSerializer 的 barrier 事件编码](b02-event-serializer-barrier.md)
- [deserializeCheckpointBarrier 的类型码分派](b03-deserialize-checkpoint-barrier.md)
- [CheckpointOptions 的对齐模式切换](b04-checkpoint-options.md)
- [SingleCheckpointBarrierHandler 的到达过滤](b05-single-checkpoint-barrier-handler.md)
- [markCheckpointAlignedAndTransformState 的对齐推进](b06-mark-checkpoint-aligned-and-transform-state.md)
- [WaitingForFirstBarrier 到 CollectingBarriers 的状态跃迁](b07-waiting-for-first-barrier-collecting-barriers.md)
- [Alternating 模式的双向 barrier 收集](b08-alternating-barrier.md)
- [CheckpointedInputGate 的事件分流](b09-checkpointed-input-gate.md)
- [processPriorityEvents 的优先事件抢队](b10-process-priority-events.md)
- [unaligned 通道状态 spill 与 channelStateWriter](b11-unaligned-spill.md)
- [RecoveryCheckpointBarrier 的恢复栅栏](b12-recovery-checkpoint-barrier.md)
- [barrier 序号与序列号的校验](b13-barrier.md)

### D Task 侧快照与通道状态

- [StreamTask 的 mailbox 触发入口](b14-stream-task-mailbox.md)
- [triggerUnfinishedChannelsCheckpoint 的注入](b15-trigger-unfinished-channels-checkpoint.md)
- [performCheckpoint 的运行态分叉](b16-perform-checkpoint.md)
- [checkpointState 的六步推进](b17-checkpoint-state.md)
- [checkAndClearAbortedStatus 的迟到中止](b18-check-and-clear-aborted-status.md)
- [takeSnapshotSync 的同步阶段与看门狗](b19-take-snapshot-sync.md)
- [CachingCheckpointStorageWorkerView 的流复用](b20-caching-checkpoint-storage-worker-view.md)
- [finishAndReportAsync 的异步收尾](b21-finish-and-report-async.md)
- [notifyCheckpointComplete 的操作符通知](b22-notify-checkpoint-complete.md)
- [abortCheckpointOnBarrier 的取消处理](b23-abort-checkpoint-on-barrier.md)
- [operatorChain.prepareSnapshotPreBarrier 的预屏障钩子](b24-operator-chain-prepare-snapshot-pre-barrier.md)
- [SubtaskCheckpointCoordinator 的接口契约](b25-subtask-checkpoint-coordinator.md)
- [fileMergingSnapshotManager 的目录生命周期](b26-file-merging-snapshot-manager.md)

### E 状态后端与键组快照

- [StateBackend 的工厂式创建](c01-state-backend.md)
- [HashMapStateBackend 的堆内存工作态](c02-hash-map-state-backend.md)
- [HeapKeyedStateBackend 的 StateTable 布局](c03-heap-keyed-state-backend-state-table.md)
- [DefaultOperatorStateBackend 的算子状态快照](c04-default-operator-state-backend.md)
- [KeyGroupRangeAssignment 的键组哈希](c05-key-group-range-assignment.md)
- [KeyGroupRangeOffsets 的偏移数组](c06-key-group-range-offsets.md)
- [KeyGroupsStateHandle 的键组交集](c07-key-groups-state-handle.md)
- [SnapshotResult 的句柄封装](c08-snapshot-result.md)
- [RocksDBSnapshotStrategyBase 的本地快照准备](c09-rocks-d-b-snapshot-strategy-base.md)
- [PreviousSnapshot 的 sst 复用裁剪](c10-previous-snapshot-sst.md)
- [IncrementalRemoteKeyedStateHandle 的基线共享](c11-incremental-remote-keyed-state-handle.md)
- [ChangelogKeyedStateBackend 的物化状态](c12-changelog-keyed-state-backend.md)
- [ChangelogTruncateHelper 的日志截断](c13-changelog-truncate-helper.md)
- [BatchExecutionKeyedStateBackend 的排序键复用](c14-batch-execution-keyed-state-backend.md)

### F Watermark、事件时间与窗口

- [BoundedOutOfOrdernessWatermarks 的延迟上界](c15-bounded-out-of-orderness-watermarks.md)
- [WatermarkStrategy 的构造与组合](c16-watermark-strategy.md)
- [WatermarkOutputMultiplexer 的多路合并](c17-watermark-output-multiplexer.md)
- [CombinedWatermarkStatus 的聚合判定](c18-combined-watermark-status.md)
- [StatusWatermarkValve 的活跃子分区最小水位](c19-status-watermark-valve.md)
- [IDLE 到 ACTIVE 的阀门切换](c20-i-d-l-e-a-c-t-i-v-e.md)
- [InternalWatermark 与子分区索引](c21-internal-watermark.md)
- [InternalTimerServiceImpl 的双队列](c22-internal-timer-service-impl.md)
- [advanceWatermark 的定时器触发](c23-advance-watermark.md)
- [WatermarkGauge 与指标暴露](c24-watermark-gauge.md)
- [窗口触发器的时间推进](c25-topic77.md)
- [WatermarkAlignmentParams 的对齐配置](c26-watermark-alignment-params.md)

### G 网络栈与 credit 流控

- [CreditBasedPartitionRequestClientHandler 的信用通知](d01-credit-based-partition-request-client-handler.md)
- [RemoteInputChannel 的 initialCredit 与浮动缓冲](d02-remote-input-channel-initial-credit.md)
- [onBuffer 的背压回流与回收](d03-on-buffer.md)
- [SingleInputGate 的按通道公平队列](d04-single-input-gate.md)
- [PrioritizedDeque 的优先通道调度](d05-prioritized-deque.md)
- [BufferManager 的浮动缓冲申请](d06-buffer-manager.md)
- [ResultPartition 的子分区视图](d07-result-partition.md)
- [ResultPartitionType 的批流分区语义补充](d08-result-partition-type-2.md)
- [NettyShuffleEnvironment 的资源装配](d09-netty-shuffle-environment.md)
- [checkpointStarted 的通道状态持久化](d10-checkpoint-started.md)
- [insertRecoveryCheckpointBarrierIfInRecovery](d11-insert-recovery-checkpoint-barrier-if-in-recovery.md)
- [resumeConsumption 与背压解除](d12-resume-consumption.md)
- [EndOfPartition 与输入门收口](d13-end-of-partition.md)

### H 调度、故障转移与恢复

- [DefaultScheduler 的失败重调度](d14-default-scheduler.md)
- [ExecutionFailureHandler 的故障范围判定](d15-execution-failure-handler.md)
- [restartTasksWithDelay 的取消再重启](d16-restart-tasks-with-delay.md)
- [cancelAllPendingSlotRequestsForVertex 的槽位清理](d17-cancel-all-pending-slot-requests-for-vertex.md)
- [stopReserveAllocation 的槽位释放](d18-stop-reserve-allocation.md)
- [AdaptiveScheduler 的状态机迁移](d19-adaptive-scheduler.md)
- [CreatingExecutionGraph 的并行的确定](d20-creating-execution-graph.md)
- [tryRestoreExecutionGraphFromSavepoint 的恢复入口](d21-try-restore-execution-graph-from-savepoint.md)
- [restoreLatestCheckpointedStateInternal 的恢复与 claim 模式](d22-restore-latest-checkpointed-state-internal-claim.md)
- [Task 的部署到运行态迁移](d23-task.md)
- [notifyCheckpointComplete 的任务侧回调](d24-notify-checkpoint-complete-2.md)
- [StandaloneCompletedCheckpointStore 的内存存储](d25-standalone-completed-checkpoint-store.md)
- [FailureEnricher 的失败标签](d26-failure-enricher.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/apache/flink`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [flink 源码仓库](https://github.com/apache/flink)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。flink 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
