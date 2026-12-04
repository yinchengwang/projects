---
project: tantivy
feature: merge-policy
title: 对数分级合并策略与段重写
page_type: feature
schema_version: 1
refs:
  - path: src/indexer/log_merge_policy.rs
    symbols: [LogMergePolicy, compute_merge_candidates, DEFAULT_MIN_NUM_SEGMENTS_IN_MERGE, DEFAULT_LEVEL_LOG_SIZE, deletes_ratio]
  - path: src/indexer/merger.rs
    symbols: [IndexMerger, write, MAX_DOC_LIMIT]
  - path: src/indexer/segment_manager.rs
    symbols: [SegmentManager]
---
## 一句话职责

把「段太多、删除太多」翻译成「该合并哪几个段」，并在合并线程里把这些段重写成一份新段。

## 机制是什么

**默认策略是「按文档数取对数、按对数分级、每级够 8 个就整级合并」。** `LogMergePolicy` 的五个默认常量写在文件头：`DEFAULT_LEVEL_LOG_SIZE = 0.75`、`DEFAULT_MIN_LAYER_SIZE = 10_000`、`DEFAULT_MIN_NUM_SEGMENTS_IN_MERGE = 8`、`DEFAULT_MAX_DOCS_BEFORE_MERGE = 10_000_000`、`DEFAULT_DEL_DOCS_RATIO_BEFORE_MERGE = 1.0`。

**`del_docs_ratio_before_merge` 默认 1.0 是一段写在源码里的技术债。** 字节注释原文：「The default value of 1 means that deletes are not taken in account when identifying merge candidates. This is not a very sensible default: it was set like that for backward compatibility and might change in the near future.」——`deletes_ratio` 是 `num_deleted_docs / max_doc`，因为阈值是 1.0，任何段的删除比例都不超过它，所以默认配置下删除永远不会触发合并。

**分级不是等宽分桶，而是「相邻对数差 0.75 就另起一级」。** `compute_merge_candidates` 先把 `num_docs <= max_docs_before_merge` 的段按 `max_doc` 降序排，再用 `chunk_by` 逐段累算：`segment_log_size = log2(clip_min_size(num_docs))`，若比 `current_max_log_size - level_log_size` 还小就更新 `current_max_log_size`，否则归入当前组。`clip_min_size` 把小于 `min_layer_size` 的段全部抬成同一尺寸，所以小段天然聚到一组。

**入组的判据是「够数或有太多删除」。** `.filter(|level| level.len() >= self.min_num_segments || self.has_segment_above_deletes_threshold(level))`。注释点出后一种情况的价值：「If there is a single segment at a level, we effectively end up expunging deleted documents from it.」——删除比例超阈值时，哪怕该级只有一个段也会被合并，效果就是一次原地「压实」。

**合并本身是「开一个新段，把旧段重写进去」。** `IndexMerger` 持 `readers: Vec<SegmentReader>`、`max_doc`、`index_settings`、`schema`；`write(target_segment)` 先算 DocId 映射（若配了 `sort_by_field` 就按排序字段重排，否则按拼接顺序），再按插件顺序调用每个插件的 `merge`。

**为什么不许段无限大：`MAX_DOC_LIMIT = 1 << 31`。** 注释「Segment's max doc must be `< MAX_DOC_LIMIT`」，理由藏在紧凑 DocId 与 32 位编码里：块内文档号按位打包，块大小的整数运算要留余量。

**合并候选还要扣掉「正在合并的段」。** `MergePolicy` trait 的注释说明：「This call happens on the segment updater thread, and will block other segment updates, so all implementations should happen rapidly.」`SegmentUpdater::get_mergeable_segments` 先从 `merge_operations.segment_in_merge()` 拿到在用段集合，再让 `SegmentManager` 剔除。

## 怎么实现的

**候选计算在两路独立集合上各跑一遍。** `consider_merge_options` 拿到 `(committed_segments, uncommitted_segments)` 后先做单段短路：某一路只有 1 个段且 `num_deleted_docs() == 0` 就清空该路。注释解释为何分开：「Committed segments cannot be merged with uncommitted_segments. We therefore consider merges using these two sets of segments independently.」未提交段用 `self.stamper.stamp()` 当目标 opstamp，已提交段用 `load_meta().opstamp`——因为已提交段的可见删除边界只到上次提交。

**合并任务在独立线程池里跑，用 panic 兜底。** `start_merge` 先把 `MergeOperation` 移进 `merge_thread_pool.spawn` 的闭包，注释说明这个 move 是刻意的：「Its lifetime is used to track how many merging thread are currently running, as well as which segment is currently in merge and therefore should not be candidate for another merge.」闭包里 `catch_unwind(AssertUnwindSafe(...))` 包住 `merge(...)`，捕获到 panic 就发一条 `SystemError` 并把 panic 消息换成 `PANIC_CAUGHT` 再 `resume_unwind`。

**`MergeOperation` 用 inventory 做「段占用」登记。** 它内部是 `TrackedObject<InnerMergeOperation>`，`segment_in_merge()` 把所有在飞操作的段 ID 收成 `HashSet`。所以「别重复合并同一段」不是靠加锁，而是靠「对象还活着就代表段在用」。

**`merge` 先补删除再重写。** 自由函数 `merge` 里 `num_docs == 0` 直接返回 `None`（不产空段）；否则对每个 `segment_entry` 调 `advance_deletes(segment, segment_entry, target_opstamp)` 把删除推进到目标 opstamp，再用第一个 entry 的 `delete_cursor` 开 `IndexMerger::open`，最后 `merger.write(&merged_segment)` 返回新文档数。

**收尾要重新核对删除是否落后。** `end_merge` 里若发现 `delete_operation.opstamp < committed_opstamp`，注释直说「We are not up to date! Let's create a new tombstone file for our freshly create split.」，于是对新段再调一次 `advance_deletes`；失败则整次合并按取消处理——因为 `merge_operations` 是跟踪对象，drop 掉就自动把段放回可合并池。

**合并完立刻再评估一次并回收文件。** `end_merge` 末尾依次 `segment_updater.consider_merge_options()` 与 `garbage_collect_files(segment_updater)`。也就是说合并是级联的：一次合并可能立刻让上一级凑够 8 个段，从而触发下一轮。

**`SegmentManager` 只有两个寄存器。** `committed` 与 `uncommitted` 各一份 `SegmentRegister`；`end_merge` 按 `segments_status()` 判断本次改动属于哪一侧，从寄存器删旧段、加新段；`start_merge` 要求传入的段「全部在 uncommitted 或全部在 committed」，否则返回 `InvalidArgument`，错误文案是「Merge operation sent for segments that are not all uncommitted or committed.」

## 关键取舍

**源码事实：** `src/indexer/log_merge_policy.rs` 的 `DEFAULT_DEL_DOCS_RATIO_BEFORE_MERGE = 1.0f32` 带有「for backward compatibility and might change in the near future」的自述；`compute_merge_candidates` 用 `chunk_by` 累算 `current_max_log_size` 而非 `num_docs / bucket_size` 分桶；`src/indexer/merger.rs` 的 `MAX_DOC_LIMIT: u32 = 1 << 31`；`src/indexer/segment_updater.rs` 的 `consider_merge_options` 对单段且无删除的集合直接清空，`end_merge` 在删除落后时会重建 tombstone。

**架构推论：** 「分级 + 每级 8 个才动手」把合并从「每次提交都写一遍」压成「摊还到 log 次提交」，写放大从 O(n²) 降到 O(n log n) 量级。

**架构推论：** 把「删除比例」当第二种触发条件，等价于给「删除导致的空洞」一个独立的清理通道，不依赖新写入来凑数。

**架构推论：** 用 inventory 表达「段正在被合并」，比引入显式段锁更贴合 Rust 生命周期，也让「合并取消」变成一次自然的 drop。

**架构推论：** 合并线程与索引线程分离、且合并失败不致命（`warn!` 后返回），意味着 tantivy 把合并定位成「后台优化」而非「正确性依赖」——不合并也能搜，只是更慢、更占空间。

**而有一处主核明显更强：合并的进度与代价可见性。** 主核 `engine/db/` 的 B-tree 页分裂与 vacuum 都有明确的进度与统计口径，DBA 能查到「膨胀率、上次 vacuum 时间、阻塞了谁」；tantivy 的合并只在日志里留 `debug!`/`warn!`，`LOG` 级别不上调就完全看不见，也没有「当前有几个段、各多大、删除比例多少」的查询接口（只能自己读 meta.json 或用 `space_usage`）。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/indexer/log_merge_policy.rs` | `LogMergePolicy` | 五个参数 + 对数分级候选计算 |
| `src/indexer/log_merge_policy.rs` | `compute_merge_candidates` | `chunk_by` 累算级别并过滤 |
| `src/indexer/log_merge_policy.rs` | `DEFAULT_MIN_NUM_SEGMENTS_IN_MERGE` | 每级触发阈值 8 |
| `src/indexer/log_merge_policy.rs` | `DEFAULT_LEVEL_LOG_SIZE` | 相邻级的 log2 间距 0.75 |
| `src/indexer/log_merge_policy.rs` | `deletes_ratio` | 删除比例（阈值默认 1.0 时不生效） |
| `src/indexer/merger.rs` | `IndexMerger` | 多段重写为一段的视图 |
| `src/indexer/merger.rs` | `write` | 算 DocId 映射 + 按插件顺序 merge |
| `src/indexer/merger.rs` | `MAX_DOC_LIMIT` | 单段文档数上限 `1 << 31` |
| `src/indexer/segment_manager.rs` | `SegmentManager` | committed/uncommitted 双寄存器 |

## 参考

- [tantivy 源码：src/indexer/log_merge_policy.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/indexer/log_merge_policy.rs)
- [tantivy 源码：src/indexer/merger.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/indexer/merger.rs)
- [Lucene 的 LogMergePolicy 与 TieredMergePolicy](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/index/LogMergePolicy.html)
- [LSM 树写放大与分级合并的经典分析](https://www.cs.umb.edu/~poneil/lsmtree.pdf)
- [RocksDB 的 leveled compaction 文档](https://github.com/facebook/rocksdb/wiki/Leveled-Compaction)

## 与主核 / AI 的关系

tantivy 的段合并与主核 `engine/db/` 的「空间回收」是同一个问题的两套解法：一边是不可变段靠重写整段，一边是可变页靠原地整理。

**其一，分级合并 vs LSM 的 leveled compaction。** `LogMergePolicy` 用 log2 分档、每档 8 个为一轮，与 RocksDB 的 L0→L1 逐层合并同构；主核 B-tree 没有「层」的概念，靠页分裂与空闲空间管理维持局部性。

**其二，整段重写 vs 原地整理。** tantivy 合并的代价是「重写全部存活文档」，收益是「新段无空洞、无墓碑」；主核 vacuum 是标记-清扫式，可以只处理有死元组的页，但需要 MVCC 版本链支撑。

**其三，alive bitset 推进 vs 删除标记的可见性。** `advance_deletes` 按 opstamp 顺序把删除应用到目标提交点，语义上等价于「删除只影响它之前插入的文档」；主核用 xid 与快照做同一件事，但表达更细（同一事务内可见）。

**其四，`SegmentManager` 双寄存器 vs 事务的 committed/uncommitted 状态。** 主核把「未提交」放在事务对象里，tantivy 把它做成段的一级状态，因此「未提交段也能合并」变成合法操作。

**其五，`MAX_DOC_LIMIT` vs 页号宽度。** 段大小上限与主核页号/文件大小上限同源：都是为了让紧凑编码不溢出。

对 agent 工程的 5 条启示：其一，**策略实现要标注「默认值不合理但有历史原因」**，否则后任会把它当正确配置；其二，**把「正在进行的后台任务」做成可枚举对象**，比加锁表更好推理；其三，**后台优化失败要降级为 warn 而不是 abort**，但必须让人能看见；其四，**合并要级联触发**，一次合并可能刚好凑够上一级，重算一次几乎免费；其五，**给合并暴露统计**（段数、删除比例、合并耗时），否则自动运维只能靠猜。
