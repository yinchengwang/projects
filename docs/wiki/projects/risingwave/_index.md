---
project: risingwave
page_type: overview
display_name: risingwave
repo: https://github.com/risingwavelabs/risingwave
license: Apache-2.0
language: Rust
stars: 9425
stars_as_of: 2026-11-22
refs:
  - path: src/stream/src/executor/actor.rs
    symbols: [for_test]
  - path: src/stream/src/executor/barrier_align.rs
    symbols: [barrier_align]
  - path: src/stream/src/executor/dispatch.rs
    symbols: [deref]
  - path: src/stream/src/executor/mview/materialize.rs
    symbols: [is_refreshing]
---

# risingwave

## 一句话职责

risingwave 的机制参考页：覆盖它在 8 个机制分组里的 110 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（110 篇 / 8 组）

### A 执行单元与消息模型

- [ActorContext 的创建与 vnode_count 解析](a01-actor-context-vnode-count.md)
- [Actor::run 的子任务与消费者并发驱动](a02-actor-run.md)
- [run_consumer 的 barrier 消费循环](a03-run-consumer-barrier.md)
- [is_stop 与停止 barrier 的退出路径](a04-is-stop-barrier.md)
- [spawn_blocking_drop_stream 的异步销毁](a05-spawn-blocking-drop-stream.md)
- [store_mem_usage 的增量记账](a06-store-mem-usage.md)
- [MessageInner 的三类消息分型](a07-message-inner.md)
- [MessageBatchInner 的 barrier 批量化](a08-message-batch-inner-barrier.md)
- [StreamChunk 的 Op 与 visibility 语义](a09-stream-chunk-visibility.md)
- [首个 barrier 的等待与对齐](a10-barrier.md)
- [AlignedMessage 的双输入对齐分型](a11-aligned-message.md)
- [barrier_align 的随机优先 select](a12-barrier-align-select.md)

### B barrier 对齐与恢复协调

- [DynamicReceivers 的 active/blocked 双集合](a13-dynamic-receivers-active.md)
- [DynamicReceivers.poll_next 的阻塞与放行](a14-dynamic-receivers-poll-next.md)
- [handle_watermark 的按列缓冲查找](a15-handle-watermark.md)
- [BufferedWatermarks 的最小堆与暂存队列](a16-buffered-watermarks.md)
- [check_watermark_heap 的发射条件](a17-check-watermark-heap.md)
- [MAX_STAGED_WATERMARKS_PER_INPUT 的暂存上限](a18-m-a-x--s-t-a-g-e-d--w-a-t-e-r-m-a-r-k-s--p-e-r--i-n-p-u-t.md)
- [add_upstreams_from 的缓冲扩张](a19-add-upstreams-from.md)
- [remove_upstreams 的缓冲收缩](a20-remove-upstreams.md)
- [align_barrier 的 epoch 不一致报错](a21-align-barrier-epoch.md)
- [barrier_align_duration 的对齐耗时观测](a22-barrier-align-duration.md)
- [LocalBarrierManager 的事件桥](a23-local-barrier-manager.md)
- [LocalBarrierEvent 的变体分类](a24-local-barrier-event.md)
- [PartialGraphState.transform_to_issued](a25-partial-graph-state-transform-to-issued.md)
- [InflightActorState 的 in-flight 队列与 collect](a26-inflight-actor-state-flight.md)
- [ManagedBarrierStateInner 的 Issued 到 AllCollected 跃迁](b01-managed-barrier-state-inner-issued.md)
- [SuspendedPartialGraphState 的 reset](b02-suspended-partial-graph-state-reset.md)

### C Hummock 状态后端与 shared buffer

- [StateStoreImpl 的三后端分派](b03-state-store-impl.md)
- [HummockStorage 的单写者约束](b04-hummock-storage.md)
- [LocalHummockStorage 的字段布局](b05-local-hummock-storage.md)
- [init 的 epoch 等待与 InitEpoch 事件](b06-init-epoch.md)
- [flush 的 MemTable drain 与 sanity check](b07-flush-mem-table.md)
- [try_flush 的 spill 阈值](b08-try-flush-spill.md)
- [seal_current_epoch 的 Imm 上传](b09-seal-current-epoch-imm.md)
- [SharedBufferValue 的三态](b10-shared-buffer-value.md)
- [SharedBufferBatch 的只读快照](b11-shared-buffer-batch.md)
- [SharedBufferBatchOldValues 的引用归还](b12-shared-buffer-batch-old-values.md)
- [read_version 与 ReadVersionTuple](b13-read-version-read-version-tuple.md)
- [PinnedVersion 与 version_update_notifier_tx](b14-pinned-version-version-update-notifier-tx.md)
- [sstable 的 XOR filter 与 block 缓存](b15-sstable-x-o-r.md)
- [CompactionFilter 的 TTL 删除](b16-compaction-filter-t-t-l.md)

### D StateTable 与流表语义

- [StateTableInner 的字段布局](b17-state-table-inner.md)
- [StateTable 的 vnode 隔离](b18-state-table-vnode.md)
- [write_chunk 的 insert、delete、update](b19-write-chunk-insert.md)
- [get_row 的主键点查路径](b20-get-row.md)
- [init_epoch 与 commit 的 epoch 校验](b21-init-epoch-commit.md)
- [post_yield_barrier 的 vnode 更新](b22-post-yield-barrier-vnode.md)
- [VnodeStatistics 的读剪枝](b23-vnode-statistics.md)
- [prefix_hint_len 与前缀提示](b24-prefix-hint-len.md)
- [update_watermark 的 pending 与 committed](b25-update-watermark-pending.md)
- [iter_with_prefix_respecting_watermark](b26-iter-with-prefix-respecting-watermark.md)
- [op consistency level 的切换](c01-consistency-level.md)
- [flushed_snapshot_reader 的已提交读](c02-flushed-snapshot-reader.md)
- [StateCache 的同步协议](c03-state-cache.md)
- [ManagedLruCache 的 Evict 与 watermark_sequence](c04-managed-lru-cache-evict.md)

### E watermark 的生成与推进

- [Watermark 消息的列号与取值](c05-watermark.md)
- [WatermarkFilterExecutor 的逐 chunk 生成](c06-watermark-filter-executor-chunk.md)
- [read_global_max_watermark 的周期刷新](c07-read-global-max-watermark.md)
- [过滤事件上收到 watermark 的拒绝](c08-watermark-2.md)
- [HashAgg 的 emit_on_window_close](c09-hash-agg-emit-on-window-close.md)
- [SortBuffer 与水位收尾](c10-sort-buffer.md)
- [AppendOnlyDedupExecutor 的去重窗口](c11-append-only-dedup-executor.md)
- [HopWindowExecutor 的多窗口发射](c12-hop-window-executor.md)
- [AsOfJoin 的时间版本匹配](c13-as-of-join.md)
- [TemporalJoinExecutor 的历史快照查找](c14-temporal-join-executor.md)
- [DynamicFilterExecutor 的条件更新](c15-dynamic-filter-executor.md)
- [cleaned_by_ttl_watermark 的门控](c16-cleaned-by-ttl-watermark.md)
- [row_below_watermark 的缓存过滤](c17-row-below-watermark.md)
- [TtlCompactionFilter 的物理清理](c18-ttl-compaction-filter.md)

### F 并行执行、分发与背压

- [DispatchExecutor 的三类消息分发](c19-dispatch-executor.md)
- [DispatcherImpl 的四种实现](c20-dispatcher-impl.md)
- [HashDataDispatcher 的 vnode 计算](c21-hash-data-dispatcher-vnode.md)
- [哈希分发的可见性位图](c22-topic74.md)
- [Update 跨分布键的重写](c23-update.md)
- [broadcast_concurrent 的并发投递](c24-broadcast-concurrent.md)
- [add_outputs 与 remove_outputs 的动态拓扑](c25-add-outputs-remove-outputs.md)
- [DispatchOutputMapping.apply_watermark](c26-dispatch-output-mapping-apply-watermark.md)
- [RoundRobinDataDispatcher 的轮转投放](d01-round-robin-data-dispatcher.md)
- [Permits 的双信号量背压](d02-permits.md)
- [Sender.send 的 chunk 许可计算](d03-sender-send.md)
- [Receiver 的许可归还](d04-receiver.md)
- [LocalInput 与 RemoteInput 的统一](d05-local-input-remote-input.md)

### G 物化视图、流表与变更日志

- [MaterializeExecutor 的五态机](d06-materialize-executor.md)
- [NormalIngestion 的 chunk 处理](d07-normal-ingestion-chunk.md)
- [ConflictBehavior 的降级优化](d08-conflict-behavior.md)
- [MaterializeCache.handle_new](d09-materialize-cache-handle-new.md)
- [ChangeBuffer 的同键聚合](d10-change-buffer.md)
- [InconsistencyBehavior 的报告策略](d11-inconsistency-behavior.md)
- [into_chunk 的 retract 输出](d12-into-chunk-retract.md)
- [占位列的旧值替换](d13-topic91.md)
- [CommitAndYieldBarrier 的提交](d14-commit-and-yield-barrier.md)
- [post_yield_barrier 的缓存失效](d15-post-yield-barrier.md)
- [RefreshStart 与 LoadFinish 的握手](d16-refresh-start-load-finish.md)
- [staging_table 的双写](d17-staging-table.md)
- [RefreshProgressTable 的持久化进度](d18-refresh-progress-table.md)
- [ChangeLogExecutor 的两种模式](d19-change-log-executor.md)

### H 聚合、Join、Sink 与 Source backfill

- [HashAggExecutor 的 group_change_set](d20-hash-agg-executor-group-change-set.md)
- [intermediate_state_table 的中间状态](d21-intermediate-state-table.md)
- [distinct_dedup_tables 的去重状态](d22-distinct-dedup-tables.md)
- [extreme_cache_size 与脏组上限](d23-extreme-cache-size.md)
- [HashJoinExecutor 的状态与匹配](d24-hash-join-executor.md)
- [AsOfJoin 的方向与版本选择](d25-as-of-join-2.md)
- [TemporalJoinExecutor 的历史版本](d26-temporal-join-executor-2.md)
- [SinkExecutor 的 write log 路径](e01-sink-executor-write.md)
- [sink 的压缩与重排策略](e02-sink.md)
- [drop_deletes_of_reinserted_keys](e03-drop-deletes-of-reinserted-keys.md)
- [SourceStateTableHandler 的 offset 状态](e04-source-state-table-handler-offset.md)
- [SourceBackfillExecutor 的双流归并](e05-source-backfill-executor.md)
- [compare_kafka_offset 的追平判定](e06-compare-kafka-offset.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/risingwavelabs/risingwave`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [risingwave 源码仓库](https://github.com/risingwavelabs/risingwave)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。risingwave 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
