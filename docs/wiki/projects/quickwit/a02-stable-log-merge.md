---
project: quickwit
feature: stable-log-merge
title: 对数分级合并策略与 split 成熟度
page_type: feature
schema_version: 1
refs:
  - path: quickwit/quickwit-indexing/src/merge_policy/stable_log_merge_policy.rs
    symbols: [StableLogMergePolicy, build_split_levels, merge_candidate_from_level, MergeCandidateSize]
  - path: quickwit/quickwit-indexing/src/merge_policy/mod.rs
    symbols: [MergePolicy, MergeOperation, compute_merge_score, MergeTask]
  - path: quickwit/quickwit-config/src/merge_policy_config.rs
    symbols: [StableLogMergePolicyConfig, default_merge_factor, default_maturation_period]
  - path: quickwit/quickwit-indexing/src/actors/merge_planner.rs
    symbols: [MergePlanner, MergePartition, known_split_ids]
  - path: quickwit/quickwit-indexing/src/actors/merge_scheduler_service.rs
    symbols: [MergeSchedulerService, schedule_merge, MergePermit]
---
## 一句话职责

在已发布的 split 中按文档数对数分级挑出可合并的组，给出每个 split 的成熟度，并把合并作业按「省 split 多、搬字节少」的分数排进一个带并发上限的调度器。

## 机制是什么

Quickwit 的合并策略不是 tantivy 的 `LogMergePolicy` 直接复用，而是重写的一版 `StableLogMergePolicy`，它的文档注释把设计目标讲得很直白：「optimized for splits produced by a rather stable stream of splits, with incoming documents ordered more or less as expected time, so that splits are time pruning is efficient out of the box.」

**分级依据是文档数，间隔按 3 倍增长。** 策略先把所有可合并 split 按 `time_range.end` 倒序排（最近的在前），然后切分成若干连续区间：Level 0 的上界是 `num_docs(splits[0]) * 3` 与配置 `min_level_num_docs` 取大；之后每当遇到一个 split 的 `num_docs` 超过当前上界，就闭合上一层并以 `3 * split.num_docs` 作为新上界。注释里的公式写作 `l_N = min(num_docs(split_l_{N_1}) * 3, self.split_num_docs_target)`，即「每层区间至少比上一层大 3 倍，形成文档数上的对数刻度」。

**成熟度把 split 分成「还值得合并」与「就此冻结」两档。** `split_maturity` 的判据是 `split_num_docs >= split_num_docs_target` 直接给 `Mature`，否则给 `Immature { maturation_period }`。`merge_operations` 一开始就先把已成熟的 split 从候选池里摘出去——`remove_matching_items(splits, |split| split.is_mature(OffsetDateTime::now_utc()))`——最后再塞回去，保证「成熟」是不可逆的终态。

**「一个 split 不许单独合并」是硬规矩。** `merge_candidate_size` 的第一个分支就是 `splits.len() <= 1` 返回 `TooSmall`，注释写着「We don't perform merge with a single segment. We may relax this in the future in order to compact deletes.」——这也解释了为什么删除后的空间回收走的是另一条 `DeleteAndMerge` 路径。

**候选的三态判定是策略的核心函数。** `MergeCandidateSize` 只有三个值：`TooSmall`（文档数没到 target，或组内 split 数少于 `merge_factor`）、`ValidSplit`（可以合并）、`OneMoreSplitWouldBeTooBig`（组内已到 `max_merge_factor`，或再加就把总文档数推过 `split_num_docs_target`）。`merge_candidate_from_level` 从层的尾部往前扩，一撞到 `OneMoreSplitWouldBeTooBig` 就停，再判定是否 `TooSmall`——于是候选总是「尽可能大但不越界」的那一段。

**默认参数全部收在一个 config 里。** `StableLogMergePolicyConfig` 的默认值分别是 `min_level_num_docs = 100_000`、`merge_factor = 10`、`max_merge_factor = 12`、`maturation_period = 48 小时`；`split_num_docs_target` 不属于该 config，而属于 `IndexingSettings`，默认 1000 万文档。

**优先级是「减少 split 数」除以「搬多少字节」。** `compute_merge_score(num_splits, total_num_bytes)` 的注释是「A good merge operation: strongly reduces the number of splits, is light.」，实现把 `delta_num_splits = num_splits - 1` 左移 48 位再整除总字节数，用整数算术避开浮点不可比的问题；注释还交代了用整数除法的理由——「Integer arithmetic to avoid `f64 are not ordered` silliness.」

## 怎么实现的

**规划器只持有「年轻 split」。** `MergePlanner` 的字段 `partitioned_young_splits: HashMap<MergePartition, Vec<SplitMetadata>>`，键是 `MergePartition { partition_id, doc_mapping_uid }`——同一分区且同一 doc mapping 的 split 才会被放在一起考虑，这与 `SplitMetadata` 里 `doc_mapping_uid` 的注释「This split may only be merged with other splits using the same doc mapping UID.」一致。

**重复消息靠一个只增的 id 集合挡掉。** `known_split_ids` 记录「已确认收到」的 split id，注释解释了为什么会有重复：「Complex scenarii that can result in the reemission of such messages are described in #3627.」，并且这个集合每 100 次规划才整体重建一回（`recompute_known_splits_if_necessary`），重建频率写死在代码里而不是配置里。

**规划器自己不做排序。** `send_merge_ops` 把算出来的 `MergeOperation` 逐个用 `ongoing_merge_operations_inventory.track(...)` 包成 `TrackedObject`，再调 `schedule_merge` 交给 `MergeSchedulerService`；注释说明了理由：「The merge scheduler has the merit of knowing about merge operations from other index as well.」——跨索引的全局优先级必须在一个单点决定。

**调度器用二叉堆加信号量实现「按分数优先 + 并发上限」。** `MergeSchedulerService` 持有 `pending_merge_queue: BinaryHeap<ScheduledMerge>` 和 `merge_semaphore: Arc<Semaphore>`，`schedule_pending_merges` 循环里 `try_acquire_owned` 拿不到许可就 break，拿到就把堆顶弹出、包成 `MergeTask` 发往 `MergeSplitDownloader`。`MergePermit` 的 `Drop` 会向调度器发 `PermitReleased`，把「归还许可」这个动作挂到 RAII 上，杜绝忘记归还。

**调度器有一条硬约束写在文档里。** 它的类型注释明说「This actor is not supervised and should stay as simple as possible. In particular, - the `ScheduleMerge` handler should reply in microseconds. - the task should never be dropped before reaching its `split_downloader_mailbox` destination as it would break the consistency of `MergePlanner` with the metastore (ie: several splits will never be merged).」——这段注释把一个隐蔽的一致性坑显式记下来了。

**Tie-break 靠一个自增 id。** `ScheduledMerge::order_key` 返回 `(score, Reverse(id))`，id 在每次入堆时自增，保证同分作业的顺序稳定可复现。

**测试里能看到分数的实际效果。** 单测按 400 万、300 万、500 万、200 万、100 万字节各排一个合并，断言出队顺序是 400 万、300 万，然后（并发上限用完之后）是 100 万、200 万、500 万——即分数相同时按分数与字节数的比值决定先后。

## 关键取舍

**源码事实：** `StableLogMergePolicy` 的头注释「optimized for splits produced by a rather stable stream of splits」；`merge_candidate_size` 的「We don't perform merge with a single segment. We may relax this in the future in order to compact deletes.」；`compute_merge_score` 的「strongly reduces the number of splits, is light.」与「Integer arithmetic to avoid `f64 are not ordered` silliness.」；`StableLogMergePolicyConfig` 的四个默认值（100_000 / 10 / 12 / 48 小时）；`MergePlanner::known_split_ids` 的「#3627」与「每 100 次重建」；`MergeSchedulerService` 的「not supervised」「should never be dropped」。

**架构推论：** 成熟度把「永远可合并」变成本地可判定的终态，于是合并规划不需要看全局历史，只需要看每个 split 自己的 `create_timestamp` 与 `num_docs`。

**架构推论：** 把优先级从规划器剥离到调度器，代价是多一次消息跳转，收益是跨索引的并发预算只有一个真源，不会出现「每个索引各开 3 路合并把磁盘打满」。

**架构推论：** 用 `TrackedObject` 包 `MergeOperation`，把「这段 split 正在被谁用」挂到 tantivy 的 inventory 上；`MergePermit` 的 `Drop` 又保证了许可一定归还——两处都是把生命周期交给类型而不是交给调用者。

**而有一处主核明显更强：回收空间的闭环。** 主核 `engine/db/` 的 vacuum 能在页级判定并回收死元组，删除留下的空洞会被确定性清理；Quickwit 的 `TooSmall` 分支明确把「单个 split 内部的空洞」排除在合并之外，只能等后续有足够多的年轻 split 同时到期，才可能顺带覆盖——空间回收的时机与环境有关，不是单 split 可控的。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `quickwit/quickwit-indexing/src/merge_policy/stable_log_merge_policy.rs` | `StableLogMergePolicy` | 按文档数对数分级选候选 |
| `quickwit/quickwit-indexing/src/merge_policy/stable_log_merge_policy.rs` | `build_split_levels` | 按 3 倍增长切分层区间 |
| `quickwit/quickwit-indexing/src/merge_policy/stable_log_merge_policy.rs` | `merge_candidate_from_level` | 从层尾向前扩候选 |
| `quickwit/quickwit-indexing/src/merge_policy/stable_log_merge_policy.rs` | `MergeCandidateSize` | TooSmall / ValidSplit / OneMoreSplitWouldBeTooBig |
| `quickwit/quickwit-indexing/src/merge_policy/mod.rs` | `MergePolicy` | 策略 trait：operations / finalize_operations / split_maturity |
| `quickwit/quickwit-indexing/src/merge_policy/mod.rs` | `MergeOperation` | 一次合并的输入 split 集合与类型 |
| `quickwit/quickwit-indexing/src/merge_policy/mod.rs` | `compute_merge_score` | (Δsplit 数 << 48) / 总字节数 |
| `quickwit/quickwit-indexing/src/merge_policy/mod.rs` | `MergeTask` | 带 RAII 许可的合并任务 |
| `quickwit/quickwit-config/src/merge_policy_config.rs` | `StableLogMergePolicyConfig` | 分级下限、合并因子、成熟期 |
| `quickwit/quickwit-indexing/src/actors/merge_planner.rs` | `MergePlanner` | 按分区攒年轻 split 并产出作业 |
| `quickwit/quickwit-indexing/src/actors/merge_planner.rs` | `MergePartition` | (partition_id, doc_mapping_uid) 分组键 |
| `quickwit/quickwit-indexing/src/actors/merge_planner.rs` | `known_split_ids` | 去重用的已确认集合 |
| `quickwit/quickwit-indexing/src/actors/merge_scheduler_service.rs` | `MergeSchedulerService` | 全节点合并优先级与并发预算 |
| `quickwit/quickwit-indexing/src/actors/merge_scheduler_service.rs` | `MergePermit` | Drop 时归还许可 |

## 参考

- [Quickwit 源码：stable_log_merge_policy.rs](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-indexing/src/merge_policy/stable_log_merge_policy.rs)
- [Quickwit 源码：merge_policy 模块](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-indexing/src/merge_policy/mod.rs)
- [Quickwit 索引配置文档（merge_policy 一节）](https://quickwit.io/docs/configuration/index-config)
- [Lucene 的 LogMergePolicy 说明](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/index/LogMergePolicy.html)

## 与主核 / AI 的关系

Quickwit 的合并策略与主核 `engine/db/` 的空间回收都在回答「怎样把碎片重新拢成整块」，但一个面向不可变 split 的批量归并，一个面向可更新页的在线清扫。

**其一，对数分级 vs 页回收。** `build_split_levels` 用 3 倍增长的区间把 split 归堆，一次合并就把 k 个变 1 个；主核的 freelist 是逐页回收，粒度小、可原地复用，但不会「重写数据」。

**其二，成熟度 vs 可见性阈值。** `SplitMaturity` 是一维时间加文档数判据，只有两档；主核的 vacuum 要同时看 xmin/xmax 与最老快照，能回收「对所有人不可见」的行，语义精细得多。

**其三，跨索引全局调度 vs 单实例单队列。** `MergeSchedulerService` 汇总所有索引的合并作业，用 `Semaphore` 卡并发；主核没有跨库的全局回收器，清理成本由各自的触发者承担。

**其四，`compute_merge_score` vs 代价模型。** 前者的分数只由「省几个 split」与「搬多少字节」决定，没有 IO 位置与缓存命中的概念；主核的 `exec_cost` 会区分顺序扫描与随机访问，粒度更细。

**其五，`TooSmall` 的显式拒绝 vs 无空洞可回收。** Quickwit 明说「不做单 split 合并」，因此单 split 内部的删除空洞会被长期保留；主核的 sqlite 风格 freelist 加上 vacuum 能把空页真正还回去。

对 agent 工程的 5 条启示：其一，**把「不做」写成枚举值**，`MergeCandidateSize::TooSmall` 比一句注释更难被误改；其二，**优先级算法要避开浮点**，`<< 48` 加整数除法是可复现排序的低成本做法；其三，**并发许可用 RAII 归还**，`MergePermit::drop` 让「忘记 release」在类型层面不可能；其四，**去重集合的维护成本要写清**，`known_split_ids` 每 100 次重建的注释解释了为什么不每次重建；其五，**把一个隐蔽的一致性坑钉在类型注释里**，`MergeSchedulerService` 那句「task should never be dropped」是后人改动前的最后一道提醒。
