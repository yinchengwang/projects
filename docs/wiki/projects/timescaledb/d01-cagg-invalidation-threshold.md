---
project: timescaledb
feature: cagg-invalidation-threshold
title: 连续聚合的失效日志与失效阈值
page_type: feature
schema_version: 1
refs:
  - path: tsl/src/continuous_aggs/invalidation.h
    symbols: [Invalidation, INVAL_POS_INFINITY, InternalTimeRange]
  - path: tsl/src/continuous_aggs/invalidation.c
    symbols: [invalidation_expand_to_bucket_boundaries, cut_invalidation_along_refresh_window, process_cagg_invalidations_for_refresh, invalidation_entry_try_merge, continuous_agg_invalidate_raw_ht, invalidation_hyper_log_add_entry]
  - path: tsl/src/continuous_aggs/invalidation_threshold.c
    symbols: [invalidation_threshold_set_or_get, invalidation_threshold_compute]
  - path: tsl/src/continuous_aggs/materialize.c
    symbols: [continuous_agg_update_materialization, create_materialization_plan, execute_materialization_plan, continuous_agg_update_watermark]
  - path: tsl/src/continuous_aggs/refresh.c
    symbols: [continuous_agg_refresh_execute, process_cagg_invalidations_and_refresh_txn2, compute_inscribed_bucketed_refresh_window, continuous_agg_refresh_internal]
---
## 一句话职责

把源表的每一次变更登记成一段「可能已过期」的时间区间，在刷新时按刷新窗口把这段区间切开，并用一条阈值控制哪些新数据不再记日志。

## 机制是什么

连续聚合不是「物化视图 + 定时全量重算」。`tsl/src/continuous_aggs/README.md` 把它的核心设定写得很清楚：

> Unlike a regular materialized view, a continuous aggregate doesn't require complete re-materialization on every refresh. Instead, it is possible to refresh a subset of the continuous aggregate at relatively low cost.

> To enable continuous aggregation, a continuous aggregate stores partial aggregations for every time bucket in an internal hypertable.

两个关键词：**partial aggregation（部分聚合状态）** 与 **per-bucket（按桶）**。内部物化超表存的不是 `avg` 的结果，而是 `sum` 和 `count` 的二进制状态——README 明说「in case of an average, each bucket stores the sum and count in an internal binary form」。这样单个桶可以独立重算，多个部分聚合也可以再合并成更粗的桶。

围绕这个设定，整个子系统有 8 个对象（README 逐条列出）：用户视图、partial 视图、direct 视图、内部物化超表、失效阈值、源表上的触发器、hypertable 失效日志、materialization 失效日志。**两层日志**是关键设计：源表变更写进「hypertable 失效日志」（一条变更影响该超表下所有 cagg），刷新时把它转成「materialization 失效日志」（一条变更变成每个 cagg 各一条）。

**失效阈值（invalidation threshold）是写入放大的闸门。** README 的解释是：

> However, invalidations are not written after the *invalidation threshold*, which tracks the latest bucket materialized thus far. This threshold allows write amplification to be kept to a minimum by not writing invalidations for "hot" time buckets that are assumed to still have data being written to them.

也就是说，新写入的「热」时段不记失效——因为它反正要重算，记了也是白记。阈值之前的区间才记日志。这个取舍直接决定了系统的写入开销上限。

**失效区间本身被压缩成一条。** README 写：

> To reduce the extra writes by invalidations, only one invalidation range (lowest and highest modified value) is written at the end of a mutating transaction. As a result, a refresh might materialize more data than necessary, but the insert incurs a smaller overhead instead.

一个事务里的所有变更只写一条 `[lowest_modified_value, greatest_modified_value]`。代价是可能多算，收益是插入开销恒定。`invalidation_entry_try_merge` 与 `invalidations_can_be_merged` 进一步把相邻区间合并，`invalidation_entry_try_merge` 在合并失败时保留原条目。

**失效区间会被「扩到桶边界」。** `invalidation_expand_to_bucket_boundaries` 的注释说明理由：

> Since a refresh always materializes full buckets, we can safely expand an invalidation to bucket boundaries and in the process merge a lot more invalidations.

这又是一个「宁可多算，换更强的合并能力」的取舍。它分两支：变长桶（`bucket_fixed_interval == false`，比如按月）用 `ts_cagg_variable_current_bucket_start` / `ts_cagg_variable_next_bucket_start` 扩，且 `greatest_modified_value` 要减 1（注释「Since invalidations are inclusive at both ends, subtract 1 to get the last value of the current bucket」）；定长桶则用 `bucket_width` 与 `ts_time_bucket_by_type` 算出时间类型的第一桶与最后一桶边界，注释里逐句解释了「min value must be at the start of the first bucket or somewhere in the bucket」与「Either the max value is already the last value of the last bucket, or we need to return the last value of the previous full bucket」。

**刷新窗口是「内切」的。** `compute_inscribed_bucketed_refresh_window` 把用户给的刷新窗口收缩到桶边界内（inscribed = 内切），因为「只物化完整的桶」。但下一段代码承认这跟并发策略有冲突：

```
If there is no other policy defined after this, the inscribed bucket calculated above
is correct. However, in the case of concurrent policies, if this isn't the last
policy defined then we should extend the end of the window to include the partial
bucket. This is done to ensure concurrent policies that are 'adjacent' don't skip a
bucket.
```

于是有了 `apply_extend` 参数与 `cagg_next_bucket_start` 的「外扩」修正——两个相邻策略各内切一次，中间那个半桶就谁都不管了，所以要让前一个策略多算半桶。

## 怎么实现的

`continuous_agg_invalidate_raw_ht(raw_ht, start, end)` 是写入侧入口，它只调 `invalidation_hyper_log_add_entry(raw_ht->fd.id, start, end, 0)`；`continuous_agg_invalidate_mat_ht` 则调 `invalidation_cagg_log_add_entry`。两条日志的分工在这一层就分清了。写日志时有一个细节：

```c
/* seqnum 0 means untracked and is stored as SQL NULL. */
```

`seqnum` 是租户追踪用的序号，0 表示「未追踪」并落成 SQL NULL——用 NULL 而不是 0 表达「没有」，让 `WHERE seqnum IS NULL` 这类查询语义正确。

`invalidation_threshold_set_or_get` 是阈值侧最值得读的函数，因为它的注释解释了**为什么必须换快照**：

```c
/* We update the threshold value using this scanner. Since the scanner uses SnapshotSelf
 * per default, the updated tuple would become immediately visible to the scanner (the
 * snapshot includes "changes made by the current command") and ts_scanner_scan_one()
 * would fail due to the second found tuple. A normal MVCC snapshot is used to prevent
 * the update is immediately seen by the scanner. */
.snapshot = GetActiveSnapshot(),
```

`ts_scanner_scan_one` 的契约是「恰好一行」，而「扫描 + 更新同一行」在 `SnapshotSelf` 下会看到两份（旧版与新版），于是必须显式传一个普通 MVCC 快照。这种坑在 PG 扩展里非常典型：**默认快照的可见性语义决定了你的扫描器能不能安全地边扫边改**。

阈值更新本身很直接：在 `invalidation_threshold_scan_update` 回调里调 `invalidation_threshold_compute` 算出新值，只有 `computed_invalidation_threshold > current_invalidation_threshold` 时才 `heap_modify_tuple` + `ts_catalog_update`；否则打一条 `DEBUG1` 日志并把结果回退成旧值——**阈值只增不减**，这是它能当「水位线」用的前提。

`cut_invalidation_along_refresh_window` 是刷新侧的核心。它的注释把三种结局写清了：

> If an invalidation entry overlaps with the refresh window, it needs additional processing: it is either cut, deleted, or left unmodified. The part(s) of the invalidation that are outside the refresh window after the cut will remain in the log. The part of the invalidation that fits within the window is returned as the "inner range".

判定用的是 `[start, end)` 语义（注释「Note that the refresh window is exclusive in the end while invalidations are inclusive」），所以边界比较里到处是 `refresh_window->start - 1` 与 `MIN(refresh_window->end - 1, ...)`。三种结局对应 `InvalidationResult` 的三个值：`INVAL_NOMATCH`、`INVAL_FULLY_MATCH`、`INVAL_CUT`。代码里用 ASCII 图画出了每种情况：

```
[---------------)      [------)         [------)
    [+++++]            [++++++]         [++]  [++]
```

`process_cagg_invalidations_for_refresh` 把这条逻辑套在整个失效列表上：遍历全部失效条目，对每条调 `cut_invalidation_along_refresh_window`，把落在窗口内的部分累积起来，把窗口外的部分写回日志。

`continuous_agg_refresh_internal` 是调度层，它的注释把**三事务协议**讲得最完整：

> The first transaction registers the refresh window in the concurrent-refresh tracking table to detect overlapping concurrent refreshes, then moves the invalidation threshold (if needed). It copies invalidations from the hypertable log to the cagg invalidation log (only once per refresh, NOT every batch).
>
> The second transaction cuts the cagg invalidation log entries so that they either fit entirely within the refresh window or are disjoint from it. It serializes around a lock on the materialized hypertable to prevent concurrent refreshes of the same cagg from cutting the log simultaneously.
>
> The third transaction performs the actual materialization, then removes the processed invalidation log entries and the refresh window registration.

为什么必须三事务？README 给了理由：「mutations in the refreshed region can also happen concurrently with the refresh, so, in order to not lose any invalidations, the invalidation threshold must be moved in its own transaction before the new region is materialized.」**阈值必须在物化之前独立提交**，否则刷新期间的并发写入会落在阈值之后而不被记录，永久丢失。

物化本身走 `continuous_agg_update_materialization` → `create_materialization_plan` → `execute_materialization_plan`。它把物化表达成一个 SQL 计划（`INSERT ... SELECT` 或 `MERGE`），而不是直接写堆——这样能复用 PG 的 executor 与触发器，也带来了 `RestrictSearchPath()`（注释「Lock down search_path」）这类安全措施。计划类型有 `create_materialization_insert_statement` / `_delete_statement` / `_exists_statement` / `_merge_statement` 多个分支，说明「插入新桶」「覆盖旧桶」「租户级部分刷新」都有专门形态。

## 关键取舍

**源码事实：** `tsl/src/continuous_aggs/README.md` 明确写「only one invalidation range (lowest and highest modified value) is written at the end of a mutating transaction」与「invalidations are not written after the *invalidation threshold*」；`invalidation_expand_to_bucket_boundaries` 注释写「Since a refresh always materializes full buckets, we can safely expand an invalidation to bucket boundaries」；`invalidation_threshold_set_or_get` 里有整段注释解释为何改用 `GetActiveSnapshot()`；`continuous_agg_refresh_internal` 的注释列出三事务协议；`cut_invalidation_along_refresh_window` 注释写「the refresh window is exclusive in the end while invalidations are inclusive」。

**架构推论：** 「一条区间代替 N 条」与「扩到桶边界」是两个方向相反但目标一致的取舍：前者压缩写入、后者压缩刷新次数。两者都以「可能多算」为代价，说明这个子系统的优化目标是**让不确定的成本发生在可预测的地方**（刷新）而不是不可预测的地方（写入延迟）。

**架构推论：** 失效阈值只增不减，是一个**单调水位线**。单调性的价值在于：它让「哪些数据已经被物化」这个问题有一个 O(1) 的答案，也让「阈值之后不记日志」这条规则永远成立。如果允许回退，整个写入放大的设计就崩了。

**架构推论：** 三事务协议的本质是「先把账记上，再干活」。如果阈值移动与物化在同一个事务里，刷新期间的新写入会被算进阈值之前而被记日志（好）或者被算进之后而丢失（坏），取决于时序。拆成三个事务后，第一个事务的提交点成为一条硬边界，后续行为确定。

**架构推论：** 物化走 SQL 计划（`create_materialization_plan`）而不是直接堆写，是「用通用机制换开发成本」的典型。代价是每次刷新都要走一遍 parser/planner/executor，收益是不用自己处理权限、触发器、约束、并行。

**而有一处主核明显更强：** 物化的原子性有原生事务兜底。。 主核 `engine/db/` 的 `txn/` 与 `wal/` 是自持的，`wal_append_xid` + `mvcc_visible` 让「写入 + 目录更新」在同一个 WAL 事务里原子生效，不需要三事务拆分——因为它可以自己决定「哪些副作用同生共死」。TimescaleDB 之所以要把刷新拆成三个事务，恰恰因为它是扩展：它无法把「日志搬运 + 切分 + 物化 + 清理」塞进一个可控的原子单元，只能靠「按顺序提交、每步都可恢复」来保证最终正确。这是**「不能改变事务边界」带来的结构性复杂度**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `tsl/src/continuous_aggs/invalidation.h` | `Invalidation` | 区间 + 所属超表 + seqnum 的失效条目 |
| `tsl/src/continuous_aggs/invalidation.h` | `INVAL_POS_INFINITY` | 正无穷哨兵，扩张到桶边界时保留不调整 |
| `tsl/src/continuous_aggs/invalidation.h` | `InternalTimeRange` | 内部 int64 时间区间（刷新窗口用它） |
| `tsl/src/continuous_aggs/invalidation.c` | `continuous_agg_invalidate_raw_ht` | 写 hypertable 失效日志 |
| `tsl/src/continuous_aggs/invalidation.c` | `invalidation_hyper_log_add_entry` | 失效条目的实际插入（seqnum=0 落 NULL） |
| `tsl/src/continuous_aggs/invalidation.c` | `invalidation_entry_try_merge` | 相邻区间合并 |
| `tsl/src/continuous_aggs/invalidation.c` | `invalidation_expand_to_bucket_boundaries` | 按定长/变长桶扩张区间 |
| `tsl/src/continuous_aggs/invalidation.c` | `cut_invalidation_along_refresh_window` | 按 `[start,end)` 窗口切分失效 |
| `tsl/src/continuous_aggs/invalidation.c` | `process_cagg_invalidations_for_refresh` | 迭代全部失效并累积窗口内部分 |
| `tsl/src/continuous_aggs/invalidation_threshold.c` | `invalidation_threshold_compute` | 算出不超过「最后有数据的桶」的新阈值 |
| `tsl/src/continuous_aggs/invalidation_threshold.c` | `invalidation_threshold_set_or_get` | 单调更新阈值（含快照修正） |
| `tsl/src/continuous_aggs/materialize.c` | `continuous_agg_update_materialization` | 物化主入口 |
| `tsl/src/continuous_aggs/materialize.c` | `create_materialization_plan` | 造 INSERT/DELETE/MERGE 物化计划 |
| `tsl/src/continuous_aggs/materialize.c` | `execute_materialization_plan` | 执行物化计划 |
| `tsl/src/continuous_aggs/materialize.c` | `continuous_agg_update_watermark` | 推进物化水位 |
| `tsl/src/continuous_aggs/refresh.c` | `continuous_agg_refresh_internal` | 三事务刷新协议 |
| `tsl/src/continuous_aggs/refresh.c` | `continuous_agg_refresh_execute` | 对外刷新入口 |
| `tsl/src/continuous_aggs/refresh.c` | `process_cagg_invalidations_and_refresh_txn2` | 第二事务：切分失效日志 |
| `tsl/src/continuous_aggs/refresh.c` | `compute_inscribed_bucketed_refresh_window` | 刷新窗口内切到桶边界 |

## 参考

- [TimescaleDB 源码：continuous_aggs README](https://github.com/timescale/timescaledb/blob/main/tsl/src/continuous_aggs/README.md)
- [TimescaleDB 源码：invalidation.c](https://github.com/timescale/timescaledb/blob/main/tsl/src/continuous_aggs/invalidation.c)
- [TimescaleDB 源码：refresh.c](https://github.com/timescale/timescaledb/blob/main/tsl/src/continuous_aggs/refresh.c)
- [TimescaleDB 官方文档：Continuous aggregates](https://docs.timescale.com/use-timescale/latest/continuous-aggregates/)
- [TimescaleDB 官方文档：关于连续聚合的刷新策略](https://docs.timescale.com/use-timescale/latest/continuous-aggregates/refresh-policies/)

## 与主核 / AI 的关系

**扩展式时序 vs 自研内核：连续聚合是「不能改事务边界」这一约束体现得最尖锐的机制。**

TimescaleDB 的刷新必须拆成三个事务（注册窗口并搬阈值 → 切分失效日志 → 物化并清理），原因是它**无法让「搬日志 + 切分 + 物化 + 删日志」在一个原子单元里完成**：物化要通过 SPI 执行一个 SQL 计划，计划里可能触发用户触发器、可能被并发 DDL 影响、可能耗时很久；把所有东西塞进一个事务会让锁持有时间不可接受，也会让失败回滚代价巨大。于是它选了「按顺序提交、每步可恢复」：第一步提交后边界就定了，第二步的切分是幂等的，第三步失败也能重跑。

主核 `engine/db/` 有自持的 `txn/` 与 `wal/`，`wal_append_xid` 加 `mvcc_visible` 让「数据页 + 目录页」在同一个 WAL 事务里原子生效。所以主核的时序模态做「物化」时可以自己决定副作用的粒度——想让它原子就原子，想让它分批就分批，不需要靠「三个事务 + 每步幂等」来凑。这是**结构性优势，不是实现细节差异**。

**第二处差别在「部分聚合状态」的存储。** TimescaleDB 把 `sum`/`count` 存成内部二进制（`internal` 类型 datum），这要求物化表能存 PG 的 `internal` 类型、且最终化（finalize）在查询时做——`finalize.c` 专门处理老格式。主核的时序模态没有连续聚合这一层，`ts_column` 存的是列式页里的原始数值，聚合由 `query/exec_agg.c` 在查询时算。前者「写时算一半、读时算另一半」，后者「写时不算、读时全算」——前者适合高频写入 + 高频查询，后者适合低频查询。

**第三处差别在「失效追踪」的有无。** 主核没有失效日志，因为它没有物化——没有物化就没有失效。这不是主核「弱」，而是**它选择了不同的功能边界**。

**第四处差别在「可观测性」。** TimescaleDB 的失效阈值、失效日志条数、刷新窗口都只能通过 `_timescaledb_catalog` 内部表或 `timescaledb_information` 视图看，`invalidation_threshold_set_or_get` 里的回退分支只打 `DEBUG1` 日志（默认不可见）。主核的 `catalog_stats.c` 让统计信息可以被查询，`exec_explain` 能显示执行路径——这一面主核更整齐。

对 agent 工程的启示有五条。其一，**先把不可原子化的部分识别出来**：三事务之所以正确，是因为每一步都幂等且可重跑。其二，**单向水位线是廉价的正确性工具**：阈值只增不减，一句比较就换来确定的语义。其三，**压缩写放大要有上限**：一条区间代替 N 条、阈后不记日志，都是在给写入开销设硬上限。其四，**窗口语义的端点归属必须写进注释**：`[start, end)` 与 `[start, end]` 的混用是这类 bug 的第一来源，代码里到处 `- 1` / `MIN(... - 1, ...)` 就是这个代价。其五，**扫描器边扫边改要显式选快照**：默认快照可能让你看到自己刚写的版本，`SnapshotSelf` 与 MVCC 快照的差别是 PG 扩展的必答题。
