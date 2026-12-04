---
project: quickwit
feature: delete-task-opstamp
title: 删除任务的 opstamp 传播与 stale split 清扫
page_type: feature
schema_version: 1
refs:
  - path: quickwit/quickwit-janitor/src/actors/delete_task_planner.rs
    symbols: [DeleteTaskPlanner, NUM_STALE_SPLITS_TO_FETCH, ongoing_delete_operations_inventory]
  - path: quickwit/quickwit-janitor/src/actors/delete_task_pipeline.rs
    symbols: [DeleteTaskPipeline]
  - path: quickwit/quickwit-indexing/src/actors/merge_executor.rs
    symbols: [MergeExecutor, MergeOperationType, process_merge]
  - path: quickwit/quickwit-index-management/src/garbage_collection.rs
    symbols: [run_garbage_collect, delete_splits_from_storage_and_metastore, DELETE_SPLITS_BATCH_SIZE]
  - path: quickwit/quickwit-proto/protos/quickwit/metastore.proto
    symbols: [LastDeleteOpstamp, UpdateSplitsDeleteOpstamp]
---
## 一句话职责

把「删除一批符合条件的文档」表达成一个带单调递增 opstamp 的任务，让每个 split 记录自己已应用到哪个 opstamp，只对落后的 split 做检索确认与重写，最后由 GC 回收被替换的文件。

## 机制是什么

Quickwit 的删除既不是行内标记，也不是立即重写；它是一套「任务 + 水位线 + 重写」的最终一致流程。`metastore.proto` 在 `MetastoreService` 的注释里用一整段（II. Delete tasks management）讲清了机制：「On creation of a delete task, we give to the task a monotically increasing opstamp (uniqueness and monotonically increasing must be true at the index level).」以及「When a delete task is executed on a split … we update the split's `delete_opstamp` to the value of the task's opstamp. This marks the split as "up-to-date" regarding this delete task.」

**水位线是 split 级的一个 u64，不是全局计数。** `SplitMetadata.delete_opstamp` 单独存在，语义是「这个 split 已经处理到哪个删除任务」。于是「哪些 split 需要处理」这个问题变成一次比较：`delete_opstamp < last_delete_opstamp`。同一段注释还交代了新数据的处理：「For splits created after a given delete task, Quickwit's indexing ensures that these splits are created with a `delete_opstamp` equal the latest opstamp of the task of the corresponding index.」——新 split 天生就是「已处理」状态，不需要被回头扫。

**「落后」不等于「有东西要删」。** 一个 split 落后于最新 opstamp，只说明它可能漏了删除任务；有些删除查询根本匹配不到它（时间范围不重叠、tag 不匹配、或者匹配但文档为空）。派发前必须先区分，否则每次删除都会重写全部历史 split。

**两个 RPC 承担水位线的读与写。** 读是 `LastDeleteOpstamp`（返回该索引的最新 opstamp），写是 `UpdateSplitsDeleteOpstamp`（把一批 split 的 `delete_opstamp` 直接推进到给定值）。注意到「推进水位线」与「重写数据」是两条独立路径：前者是廉价的元数据更新，后者才动数据。

**重写复用合并管线，只是多了一个操作类型。** `MergeOperationType` 只有 `Merge` 与 `DeleteAndMerge` 两档；`DeleteAndMerge` 的构造是 `MergeOperation::new_delete_and_merge_operation(split)`，`splits` 里只放一个元素——`MergeExecutor` 里有一句断言把这个前提钉住：「Delete tasks can be applied only on one split.」

**垃圾回收分两段宽限期。** `run_garbage_collect` 的注释写明两个参数：「`staged_grace_period` - Threshold period after which a staged split can be safely garbage collected.」「`deletion_grace_period` - Threshold period after which a marked as deleted split can be safely deleted.」前者处理「上传到一半就崩了」的残留，后者保证「正在跑的查询还能读完文件」。

## 怎么实现的

**规划器是个自循环 actor，每分钟跑一轮。** `DeleteTaskPlanner` 的 `initialize` 里 `self.handle(PlanDeleteLoop, ctx)`，`PlanDeleteLoop` 的处理逻辑是「跑一遍 `PlanDeleteOperations` 然后 `ctx.schedule_self_msg(PLANNER_REFRESH_INTERVAL, PlanDeleteLoop)`」，`PLANNER_REFRESH_INTERVAL` 是 1 分钟。队列容量声明为 `QueueCapacity::Bounded(0)`。

**主循环是「一直捞到没有落后 split」为止。** `send_delete_operations` 里 `loop { ... }`：先取 `LastDeleteOpstamp`，再 `get_relevant_stale_splits(..., last_delete_opstamp, ...)`，为空就 break——一次触发会把当前积压清干净，而不是每轮只处理一批。

**落后 split 的获取带了三个过滤。** `get_relevant_stale_splits` 先发 `ListStaleSplitsRequest { index_uid, delete_opstamp, num_splits: NUM_STALE_SPLITS_TO_FETCH }`（`NUM_STALE_SPLITS_TO_FETCH = 1000`），再把「已在 `ongoing_delete_operations_inventory` 里的 split」滤掉，过滤代码里还留了一句断言说明前置条件：「This is safe as we know for sure that an operation is on one split.」注释同时点明了一处已知限制：「the metastore has no knowledge about the merge policy … If there are more than `N` immature stale splits, the planner will plan no operations.」并链到 issue 2147。

**逐 split 的判定分两步：先剪元数据，再真的搜一次。** `partition_splits_by_deletes` 对每个落后 split 发 `ListDeleteTasksRequest::new(index_uid, split.delete_opstamp)` 拿到待办任务，再用 `split_time_range_filter` 与 `split_tag_filter` 按 split 自己的 `time_range` 与 `tags` 剪掉不可能匹配的任务；剪完为空就直接归入 `splits_without_deletes`。仍有候选时调 `has_split_docs_to_delete`：为每个删除任务构造一个最小 `SearchRequest`，经 `SearchJobPlacer::assign_job` 选一个 leaf，`jobs_to_leaf_request(&search_request, &search_indexes_metas, vec![search_job])` 后 `search_client.leaf_search(...)`，只要 `response.num_hits > 0` 立刻返回 `true`——即「命中一个就够了」，不做全量计数。

**两类 split 走两条收尾路径。** `splits_without_deletes` 的 split id 收集起来发 `UpdateSplitsDeleteOpstampRequest { index_uid, split_ids, delete_opstamp: last_delete_opstamp }`，一次性推进水位线；`splits_with_deletes` 的每个 split 构造 `MergeOperation::new_delete_and_merge_operation(split_metadata)`，用 `ongoing_delete_operations_inventory.track(...)` 包成 `TrackedObject`，再 `schedule_merge(...)` 交给合并调度器。

**重写在 `MergeExecutor` 里靠目录叠加完成。** `merge_split_directories` 里 `create_shadowing_meta_json_directory(union_index_meta)` 造一个只含合并后 `meta.json` 的内存目录，再 `UnionDirectory::union_of([output_directory, shadowing_meta_json_directory, ...split_directories])`——`meta.json` 由影子目录遮蔽，其余文件从原 split 目录读。有删除任务时 `index_writer.delete_query(query)` 后 `commit()`；两条早退路径写得很具体：`num_delete_tasks == 0 && segment_ids.len() <= 1` 直接返回（「A merge is useless if there is no delete and only one segment.」），`num_delete_tasks != 0 && segment_ids.is_empty()` 也直接返回（「If after deletion there is no longer any document, don't try to merge.」）。

**替换 split 的元数据是就地合成的。** `merge_split_attrs` 把 `replaced_split_ids` 设为所有输入 split id，`delete_opstamp` 取输入的 **min**（不是 max），`num_merge_ops` 取 `max_merge_ops(splits) + 1`，`partition_id` 用 `combine_partition_ids`（排序去重后逐个 `combine_two_hashes`，算法注释是「Following Boost's hash_combine.」），时间范围是各输入的并集并把秒边界夹紧到纳秒可表示范围。

**GC 的两段宽限期各管一类残留。** `run_garbage_collect` 里先用 `with_split_state(SplitState::Staged).with_update_timestamp_lte(grace_period_timestamp)` 找出「暂存超期」的 split 并 `mark_splits_for_deletion`，再调 `delete_splits_marked_for_deletion_several_indexes(updated_before_timestamp, ...)` 删掉「标记删除且更新超期」的；`dry_run` 分支只把候选 `as_split_info()` 返回，不做任何写入。真正的删除由 `delete_splits_from_storage_and_metastore` 完成，按索引并发（`get_index_gc_concurrency().unwrap_or(10)`），批量大小 `DELETE_SPLITS_BATCH_SIZE = 10_000`。

## 关键取舍

**源码事实：** `metastore.proto` 的「monotically increasing opstamp」与「we update the split's `delete_opstamp` to the value of the task's opstamp」以及「splits created after a given delete task … with a `delete_opstamp` equal the latest opstamp」；`delete_task_planner.rs` 的 `PLANNER_REFRESH_INTERVAL = 1 分钟`、`NUM_STALE_SPLITS_TO_FETCH = 1000`、`QueueCapacity::Bounded(0)`、注释里「If there are more than `N` immature stale splits, the planner will plan no operations」与 issue 2147、`has_split_docs_to_delete` 里「命中即返回 true」；`merge_executor.rs` 的 `assert_eq!(merge_operation.splits.len(), 1, "Delete tasks can be applied only on one split.")`、两条早退注释、`merge_split_attrs` 里 `delete_opstamp` 取 min 与「Following Boost's hash_combine.」；`garbage_collection.rs` 的 `DELETE_SPLITS_BATCH_SIZE = 10_000` 与两段 grace period 的参数说明。

**架构推论：** 用 opstamp 水位线代替「每个 split 记录已应用任务集合」，把状态压成一个 u64，代价是删除任务必须按 opstamp 严格有序下发；一旦乱序，min/max 的取法就会让某些任务被静默跳过。

**架构推论：** 「先搜一次确认有命中，再决定是否重写」把重写次数压到与真实命中相关，代价是删除延迟取决于规划器轮询周期与检索耗时。

**架构推论：** 删除复用合并管线，让「重写 split」只有一条代码路径；`DeleteAndMerge` 与 `Merge` 的差别只在「是否先 `delete_query`」，于是打包、上传、发布、血缘全部继承。

**而有一处主核明显更强：删除的即时性与空间回收的确定性。** 主核 `engine/db/` 的删除写一条新版本，对后续事务立即可见，vacuum 按最老快照确定性地回收；Quickwit 的删除必须等规划器轮询、等检索确认、等重写与发布，期间旧数据仍可被搜到——「删除可见」与「空间释放」两件事都不在同一时间尺度上。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `quickwit/quickwit-janitor/src/actors/delete_task_planner.rs` | `DeleteTaskPlanner` | 每分钟轮询落后 split 并派发删除重写 |
| `quickwit/quickwit-janitor/src/actors/delete_task_planner.rs` | `NUM_STALE_SPLITS_TO_FETCH` | 单轮最多取多少个落后 split（1000） |
| `quickwit/quickwit-janitor/src/actors/delete_task_planner.rs` | `ongoing_delete_operations_inventory` | 去重用的进行中操作清单 |
| `quickwit/quickwit-janitor/src/actors/delete_task_pipeline.rs` | `DeleteTaskPipeline` | 规划器 + 下载 + 执行 + 打包 + 上传 + 发布 |
| `quickwit/quickwit-indexing/src/actors/merge_executor.rs` | `MergeExecutor` | 承载 Merge 与 DeleteAndMerge 两类重写 |
| `quickwit/quickwit-indexing/src/actors/merge_executor.rs` | `MergeOperationType` | Merge / DeleteAndMerge 二分 |
| `quickwit/quickwit-indexing/src/actors/merge_executor.rs` | `process_merge` | 目录叠加 + 可选 delete_query + 段合并 |
| `quickwit/quickwit-index-management/src/garbage_collection.rs` | `run_garbage_collect` | 两段宽限期的残留回收 |
| `quickwit/quickwit-index-management/src/garbage_collection.rs` | `delete_splits_from_storage_and_metastore` | 存储与元数据两侧一起删 |
| `quickwit/quickwit-index-management/src/garbage_collection.rs` | `DELETE_SPLITS_BATCH_SIZE` | 每批删除的 split 数（10000） |
| `quickwit/quickwit-proto/protos/quickwit/metastore.proto` | `LastDeleteOpstamp` | 读该索引的最新删除 opstamp |
| `quickwit/quickwit-proto/protos/quickwit/metastore.proto` | `UpdateSplitsDeleteOpstamp` | 批量推进 split 的删除水位线 |

## 参考

- [Quickwit 源码：delete_task_planner.rs](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-janitor/src/actors/delete_task_planner.rs)
- [Quickwit 源码：garbage_collection.rs](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-index-management/src/garbage_collection.rs)
- [Quickwit 关于删除的文档](https://github.com/quickwit-oss/quickwit/blob/main/docs/overview/concepts/deletes.md)
- [Quickwit 的 REST API 参考（删除任务接口）](https://quickwit.io/docs/reference/rest-api)

## 与主核 / AI 的关系

Quickwit 的 delete task 与主核 `engine/db/` 的删除在目标上一致——「让数据看不见并最终释放空间」——但一个走异步水位线加整 split 重写，一个走版本标记加页级回收。

**其一，opstamp 水位线 vs xid 版本链。** 前者用一个 u64 表达「处理到哪」，前提是任务严格有序；后者每个元组带 xmin/xmax，能表达「谁删的、什么时候删的、对哪个快照可见」。

**其二，整 split 重写 vs 原地标记。** `DeleteAndMerge` 重写整个 split，代价与 split 大小成正比；主核只写一个删除标记，代价与行数成正比。

**其三，两段宽限期 vs 最老快照。** Quickwit 用固定时长兜住「正在跑的查询」，是一刀切；主核按最老活跃快照判定可回收，精度更高但要维护快照集合。

**其四，复用合并管线 vs 独立 vacuum 进程。** 前者让删除与合并共享代码路径，减少分叉；后者让回收有独立节奏与独立的资源配额。

**其五，`delete_opstamp` 取 min vs LSN 单调。** `merge_split_attrs` 里取 min 是为了让合并后的 split 仍会被后续任务覆盖，代价是合并会把水位线「倒退」——这在主核的 LSN 单调语义里是不可想象的。

对 agent 工程的 5 条启示：其一，**把「水位线」显式建模成每对象一个标量**，比记事件集合更省空间也更好推理；其二，**推进水位线与改数据要分成两条动作**，廉价的元数据更新能挡住绝大多数无用重写；其三，**判定要分「便宜剪枝」与「昂贵确认」两级**，先用元数据剪、再搜一次；其四，**已知限制要连着 issue 号写进注释**，`N` 个未成熟 split 会饿死规划器这条就写在代码里；其五，**复用一条重写路径而不是新写一条**，`DeleteAndMerge` 只加一个预置动作就完成了整套删除。
