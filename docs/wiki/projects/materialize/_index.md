---
project: materialize
page_type: overview
display_name: materialize
repo: https://github.com/MaterializeInc/materialize
license: NOASSERTION
language: Rust
stars: 6409
stars_as_of: 2026-11-22
refs:
  - path: src/adapter/src/coord/sequencer/inner.rs
    symbols: [handle_spawn]
  - path: src/adapter/src/coord/sequencer/inner/create_materialized_view.rs
    symbols: [validity]
  - path: src/adapter/src/peek_sequencing.rs
    symbols: [try_peek_inner]
  - path: src/adapter/src/catalog/transact.rs
    symbols: [to_object_id]
---

# materialize

## 一句话职责

materialize 的机制参考页：覆盖它在 8 个机制分组里的 102 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（102 篇 / 8 组）

### A SQL 前端与物化视图生命周期

- [sequence_create_materialized_view 的视图校验与下发](a01-sequence-create-materialized-view.md)
- [select_timestamps 的双 as_of 选择](a02-select-timestamps-as-of.md)
- [REFRESH 调度与 until 边界](a03-r-e-f-r-e-s-h-until.md)
- [CREATE INDEX 的 dataflow 描述生成](a04-c-r-e-a-t-e-i-n-d-e-x.md)
- [explain_materialized_view 的视图解释路径](a05-explain-materialized-view.md)
- [DROP VIEW 的级联失效](a06-d-r-o-p-v-i-e-w.md)
- [catalog apply 的目录落地](a07-catalog-apply.md)
- [物化视图读路径的索引命中](a08-topic08.md)
- [peek 的排序与结果返回](a09-peek.md)
- [事务边界与 read hold](a10-read-hold.md)
- [权限与对象归属校验](a11-topic11.md)
- [物化视图的持久化元数据](a12-topic12.md)
- [前端到 controller 的命令下发](a13-controller.md)

### B timely/differential 渲染与算子

- [build_compute_dataflow 的装配](a14-build-compute-dataflow.md)
- [render_plan 的 let 绑定](a15-render-plan-let.md)
- [render_letfree_plan 的拓扑序](a16-render-letfree-plan.md)
- [render_plan_expr 的 oks/errs 双树](a17-render-plan-expr-oks.md)
- [CollectionBundle 的三种形态](a18-collection-bundle.md)
- [Get 的三种取数计划](a19-get.md)
- [Mfp 的 filter-map-project 合并](a20-mfp-filter.md)
- [FlatMap 与表函数展开](a21-flat-map.md)
- [Join 的 linear 与 delta 两条路径](a22-join-linear.md)
- [reduce 的 monoid 与分层聚合](a23-reduce-monoid.md)
- [TopK 的分层裁剪](a24-top-k.md)
- [Union、Negate 与 Threshold](a25-union-negate.md)
- [ArrangeBy 的键集与策略](a26-arrange-by.md)
- [列存批与 consolidate](b01-consolidate.md)

### C 增量视图维护与纠错

- [差分集合的 (data, time, diff) 语义](b02-data-time.md)
- [撤回与重复删除](b03-topic29.md)
- [accumulation 与 Monoid](b04-accumulation-monoid.md)
- [get_monoid 与 ReductionMonoid](b05-get-monoid-reduction-monoid.md)
- [HierarchicalPlan 的层次化 min/max](b06-hierarchical-plan-min.md)
- [纠错输入与持久化快照](b07-topic33.md)
- [persist_sink 的自纠正回路](b08-persist-sink.md)
- [Correction 缓冲与 consolidate_before](b09-correction-consolidate-before.md)
- [maybe_mint_batch_description 的时机](b10-maybe-mint-batch-description.md)
- [上界、since 与 desired frontier](b11-since-desired.md)
- [as_of 与 hydration](b12-as-of-hydration.md)
- [dataflow 到期与 until 求交](b13-dataflow-until.md)
- [错误流与 DataflowError](b14-dataflow-error.md)

### D 时间与前沿

- [Antichain 与偏序推进](b15-antichain.md)
- [timely 与 differential 的双层时间](b16-timely-differential.md)
- [reclock 的 remap 绑定](b17-reclock-remap.md)
- [reclocked_source_frontier 与 since 降级](b18-reclocked-source-frontier-since.md)
- [外部时间到内部时间的对齐](b19-topic45.md)
- [BatchingTimestampOracle 的批量分配](b20-batching-timestamp-oracle.md)
- [write_ts、read_ts 与 apply_write](b21-write-ts-read-ts.md)
- [frontier 上报与 FrontiersResponse](b22-frontier-frontiers-response.md)
- [allow_compaction 与 since 推进](b23-allow-compaction-since.md)
- [REFRESH 的 round_up_timestamp](b24-r-e-f-r-e-s-h-round-up-timestamp.md)
- [TEMPORAL_BUCKETING_SUMMARY 的时间桶](b25-t-e-m-p-o-r-a-l--b-u-c-k-e-t-i-n-g--s-u-m-m-a-r-y.md)
- [reclock 绑定的持久化](b26-reclock.md)

### E persist 状态机与读写句柄

- [shard 与 Machine 状态机](c01-shard-machine.md)
- [Machine 与 Applier 的分工](c02-machine-applier.md)
- [compare_and_append 主循环](c03-compare-and-append.md)
- [幂等令牌与 Indeterminate 错误](c04-indeterminate.md)
- [UpperMismatch 与 fetch_and_update_state](c05-upper-mismatch-fetch-and-update-state.md)
- [AlreadyCommitted 与 InlineBackpressure](c06-already-committed-inline-backpressure.md)
- [HollowBatch 的内存布局](c07-hollow-batch.md)
- [WriterId、LeasedReaderId 与 CriticalReaderId](c08-writer-id-leased-reader-id.md)
- [ReadHandle 与 WriteHandle 的构建](c09-read-handle-write-handle.md)
- [Listen 与 Subscribe 的订阅](c10-listen-subscribe.md)
- [schema 注册与 CaESchema](c11-schema-ca-e-schema.md)
- [SeqNo 与 Consensus::compare_and_set](c12-seq-no-consensus.md)
- [StateDiff 的增量编码](c13-state-diff.md)
- [StateVersions 与 rollup](c14-state-versions-rollup.md)
- [租约过期与 expire_writer](c15-expire-writer.md)

### F 批、压缩与回收

- [BatchBuilder 与批零件](c16-batch-builder.md)
- [内联写与背压](c17-topic69.md)
- [Trace spine 与 push_batch](c18-trace-spine.md)
- [FueledMergeReq 与 exert](c19-fueled-merge-req-exert.md)
- [apply_merge_res_checked 的合并确认](c20-apply-merge-res-checked.md)
- [CompactReq 与 Compactor](c21-compact-req-compactor.md)
- [since 降级与 trace 裁剪](c22-since-trace.md)
- [读路径 snapshot 与 since 检查](c23-snapshot-since.md)
- [GC 与 truncate_diffs](c24-truncate-diffs.md)
- [rollup 的写入与加载](c25-rollup.md)
- [S3Blob 的分段上传](c26-s3-blob.md)
- [hedge 与多后端选择](d01-hedge.md)

### G 源与汇聚

- [RunIngestion 与内部命令](d02-run-ingestion.md)
- [CreateIngestionDataflow 的协调](d03-create-ingestion-dataflow.md)
- [Kafka 源 reader 与 resume upper](d04-kafka-reader.md)
- [Postgres 复制槽与快照](d05-postgres.md)
- [persist_source 与快照模式](d06-persist-source.md)
- [RunSink 与导出](d07-run-sink.md)
- [健康状态与 SuspendAndRestart](d08-suspend-and-restart.md)
- [oneshot ingestion 的一次性读取](d09-oneshot-ingestion.md)
- [源时间点对齐与 reclock](d10-reclock-2.md)
- [Iceberg 汇聚与目标提交](d11-iceberg.md)

### H 集群与执行

- [clusterd 进程角色](d12-clusterd.md)
- [ComputeInstanceContext 与角色](d13-compute-instance-context.md)
- [ClusterController 的 reconcile](d14-cluster-controller-reconcile.md)
- [Strategy 与 desired_replicas](d15-strategy-desired-replicas.md)
- [GracefulReconfiguration 的平滑切换](d16-graceful-reconfiguration.md)
- [OnRefreshStrategy 的窗口决策](d17-on-refresh-strategy.md)
- [ReplicaAllocation 与 workers](d18-replica-allocation-workers.md)
- [命令通道与 ResponseSender](d19-response-sender.md)
- [StartSignal 与 suspension](d20-start-signal-suspension.md)
- [CollectionState 与 hydration](d21-collection-state-hydration.md)
- [内存限制与背压](d22-topic100.md)
- [日志与指标](d23-topic101.md)
- [进程 ordinal 与主机名](d24-ordinal.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/MaterializeInc/materialize`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [materialize 源码仓库](https://github.com/MaterializeInc/materialize)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。materialize 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
