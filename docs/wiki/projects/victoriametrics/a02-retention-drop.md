---
project: victoriametrics
feature: retention-drop
title: 保留期水位与分区丢弃
page_type: feature
schema_version: 1
refs:
  - path: lib/storage/table.go
    symbols: [retentionWatcher, startRetentionWatcher, getMinMaxRetentionTimestamps, getMinMaxIngestionTimestamps, partitionWrapper, scheduleToDrop]
  - path: lib/storage/storage.go
    symbols: [retentionMsecs, futureRetentionMsecs, maxBackfillAgeMsecs]
---
## 一句话职责

保留期机制回答两个不同的问题：**「多老的数据不该再被查询」**与**「多老的数据可以整块丢掉」**。`table` 上跑着一个每分钟触发一次的 `retentionWatcher`，它把每个分区的 `tr` 与两条水位比较，命中的分区走 `partitionWrapper.scheduleToDrop()` 打上待删标记，等引用计数归零后再真正删目录。它不负责分区内部的合并、不负责索引清理细节——索引跟着分区目录一起消失。

## 机制是什么

关键在于**三条不同用途的时间水位**，都存在 `Storage` 上：`retentionMsecs` 是配置的保留时长（`-retentionPeriod`），`futureRetentionMsecs` 是允许写入未来的时长（`-futureRetention`），`maxBackfillAgeMsecs` 是允许回填的最老时间（`-maxBackfillAge`）。`table` 用两个函数把它们变成区间：`getMinMaxRetentionTimestamps()` 调 `getMinMaxTimestampsForAge(tb.s.retentionMsecs)`，注释说明它用于「checking whether the given time range is fully covered by the retention, e.g. for `-denyQueriesOutsideRetention`」；`getMinMaxIngestionTimestamps()` 调 `getMinMaxTimestampsForAge(tb.s.maxBackfillAgeMsecs)`，注释点明「The minimum timestamp is bound by `-maxBackfillAge` instead of `-retentionPeriod`, since `-maxBackfillAge` can be configured to reject backfilled rows with historical timestamps stricter than the full `-retentionPeriod` window」。

`getMinMaxTimestampsForAge` 的实现只有几行但有两处夹取：`minTimestamp = now - minAgeMsecs`，若小于 `minUnixMilli` 就夹到最小值；`maxTimestamp = maxUnixMilli`，若「max 与 now 的差」超过 `futureRetentionMsecs` 就改成 `now + futureRetentionMsecs`。也就是说同一个函数既算「过去的下界」也算「未来的上界」，两种用途共用一套夹取规则。

还有一处容易被忽略：**「保留期完全覆盖」与「允许写入」用的是同一个区间计算函数，但语义不同**。`getMinMaxRetentionTimestamps` 的返回值被 `checkTimeRange` 用来判断「用户查的时间范围是否落在保留期内」，配合 `-denyQueriesOutsideRetention` 可以直接拒绝越界查询；`getMinMaxIngestionTimestamps` 的返回值被 `Storage.add` 用来在写入时逐行丢弃越界样本。同一份区间，一处决定「报错」，一处决定「静默丢弃」。

三个参数在打开存储时还会被**夹取**一遍，这段逻辑同样值得记：`MustOpenStorage` 里 `retention` 若 `<= 0` 或大于 `retentionMax` 就取 `retentionMax`；`futureRetention := max(opts.FutureRetention, retention2Days)`——未来保留期至少两天；`maxBackfillAge` 若 `<= 0` 或大于 `retention` 就退化成 `retention`。也就是说「回填年龄比保留期更宽」这种配置不会生效，会被静默收窄。

**丢弃不是删除数据行，而是删除时间桶。** 这与 prometheus 的保留策略形态相近（都是按块丢），但 prometheus 的 `Compactor` 在删除时还要重写块索引、处理 tombstone；VM 因为分区是独立目录且索引 `idb` 挂在分区里，丢弃一个分区只影响这个目录自身。

## 怎么实现的

`retentionWatcher` 是个带抖动的分钟级 ticker：`d := timeutil.AddJitterToDuration(time.Minute)`。抖动量本身有明确定义——`lib/timeutil` 里该函数注释写「adds up to 10% random jitter to d」，且「The maximum jitter is limited by 10 seconds」，实现是 `dv := min(d/10, 10*time.Second)` 再乘一个 `fastrand.Uint32()` 归一化随机数。所以这里的 ticker 周期是 60–66 秒之间的随机值。每 tick 算 `nowMsecs`、`minTimestamp = nowMsecs - tb.s.retentionMsecs`、`maxTimestamp = nowMsecs + tb.s.futureRetentionMsecs`，然后持 `tb.ptwsLock` 遍历 `tb.ptws`，把满足 `ptw.pt.tr.MaxTimestamp < minTimestamp || ptw.pt.tr.MinTimestamp > maxTimestamp` 的分区收进 `ptwsDrop`——注意这是**或**条件：既丢「太老」也丢「太未来」。

真正的删除由 `partitionWrapper` 的引用计数接管，这是整个机制里最需要小心的地方。`decRef()` 里先 `refCount.Add(-1)`，若 `n < 0` 直接 `logger.Panicf("BUG: pts.refCount must be positive; got %d", n)`；`n > 0` 就返回；归零时才 `ptw.pt.MustClose()`，之后再看 `mustDrop`：为假就把 `ptw.pt = nil` 只关不删，为真就 `ptw.pt.Drop()` 删目录。`scheduleToDrop()` 只做一件事：`ptw.mustDrop.Store(true)`。这套设计让「正在被查询的分区」永远不会被删——查询方持着 ref，`decRef` 归零前删除不会发生。

`table` 侧还有 `startRetentionWatcher()` 把 `tb.retentionWatcher` 挂到 `retentionWatcherWG` 上，保证 `MustClose` 能等它退出。

另有一个 `historicalMergeWatcher` 与 `retentionWatcher` 并列，说明「历史区间合并」与「过期丢弃」是两条独立的后台线。它的第一行就是 `if !isDedupEnabled() { return }`，注释「Deduplication and retentionFilters are disabled.」——**没有配置去重区间就根本不启动这条线**。之后 `f()` 里逐个分区判断：`if ptw.pt.name == currentPartitionName { continue }`，注释解释「Do not run force merge for the current month. For the current month, the samples are continuously deduplicated and retention filters applied by the background in-memory, small, and big part merge tasks」，并列出三个真正干活的地方（`partition.mergeParts()`、`Block.deduplicateSamplesDuringMerge()`、`blockStreamMerger.getRetentionDeadline()`）。只有非当前月且 `ptw.pt.isFinalDedupNeeded()` 为真的分区才会被 `ptw.pt.isDedupScheduled.Store(true)` 标记并入队。

这段注释把「保留期」与「合并」两条线的分工说清了：**当前月靠常规合并顺带做过滤，历史月才需要专门的重写**。这也解释了为什么 `retentionWatcher` 只能整月丢弃——真正按样本级执行保留期裁剪的是 `mergeBlockStreams` 里的 `retentionDeadline`，而不是丢弃看门狗。

## 关键取舍

**源码事实：** `lib/storage/table.go` 的 `retentionWatcher` 用 `timeutil.AddJitterToDuration(time.Minute)` 做 ticker，判定条件是 `ptw.pt.tr.MaxTimestamp < minTimestamp || ptw.pt.tr.MinTimestamp > maxTimestamp`；`partitionWrapper.decRef` 在 `n < 0` 时 panic，归零后先 `MustClose` 再按 `mustDrop` 决定是否 `Drop`；`scheduleToDrop` 只置 `mustDrop`。`getMinMaxTimestampsForAge` 对下界夹 `minUnixMilli`、对上界夹 `now + tb.s.futureRetentionMsecs`。`lib/storage/storage.go` 的 `Storage` 同时持有 `retentionMsecs`、`futureRetentionMsecs`、`maxBackfillAgeMsecs` 与 `denyQueriesOutsideRetention`。

**架构推论：** 其一，**「查询水位」与「写入水位」分开**是关键决定——`-maxBackfillAge` 可以比 `-retentionPeriod` 更严，于是「历史数据搬过层之后拒绝再回填」成为可能，而不是只能靠保留期兜。其二，**丢弃单位是目录而非行**，所以删除成本与分区大小无关，只与目录树深度有关，这是分区设计最直接的收益。其三，**引用计数而非垃圾回收**，让「正在查询」与「该删除」之间不需要全局暂停。其四，**未来水位也要夹**，否则一条时间戳在 2100 年的样本会造出一个永不满足保留条件的分区。其五，**抖动**说明这是多实例部署下的防共振设计。

**而有一处主核明显更强：** 主核 `engine/db/` 的删除是**事务的一部分**——`db_vec`/`db_ts` 之类的模态层可以精确删某一行、某一段，且删除与 MVCC 快照交互，读到旧快照的事务仍能看到已删行。VM 的丢弃粒度是**整整一个月**，且没有「删除后可回滚」的概念，`scheduleToDrop` 一旦置位就不可撤销。主核在删除的精度与可回滚性上明显更强。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/storage/table.go` | `retentionWatcher` | 分钟级扫描并挑出待丢分区 |
| `lib/storage/table.go` | `startRetentionWatcher` | 挂到 waitgroup 以便优雅退出 |
| `lib/storage/table.go` | `getMinMaxRetentionTimestamps` | 查询侧水位（保留期） |
| `lib/storage/table.go` | `getMinMaxIngestionTimestamps` | 写入侧水位（回填年龄） |
| `lib/storage/table.go` | `partitionWrapper` / `scheduleToDrop` | 引用计数与待删标记 |
| `lib/storage/storage.go` | `retentionMsecs` / `futureRetentionMsecs` / `maxBackfillAgeMsecs` | 三个时间参数 |

## 参考

- [VictoriaMetrics 保留期文档](https://docs.victoriametrics.com/victoriametrics/single-server-victoriametrics/#retention)
- [VictoriaMetrics 源码：lib/storage/table.go](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/lib/storage/table.go)
- [Prometheus 存储保留策略文档](https://prometheus.io/docs/prometheus/latest/storage/)

## 与主核 / AI 的关系

主核 `engine/db/` 的保留概念是 **VACUUM / 段回收**：删除标记留在页里，回收靠后台 vacuum 重写页面；VM 的保留是**目录级删除**，没有回收期、没有空间复用。主核的 `pg_class.relfilenode` 与 vacuum 进度可以观测「多少页待回收」，VM 的 `vm_rows_deleted_total` 与分区目录数只能间接反映「丢了几个月」。

**具体对照**：`tr TimeRange` 的月粒度 ≈ 主核表分区的 `FOR VALUES FROM/TO` 边界，主核可以做到日甚至小时；`partitionWrapper.refCount` ≈ 主核 buffer pin 计数，但主核 pin 的是页、VM pin 的是整月；`mustDrop` ≈ 主核的 `DROP TABLE` 而非 `DELETE`，没有 MVCC 保护；`AddJitterToDuration(time.Minute)` ≈ 主核 autovacuum 的 `autovacuum_naptime` 抖动，动机完全一样。

对 agent 工程直接的启示有五条。其一，**「过期就用桶级删除」**：agent 的日志/记忆归档应是目录级而非逐条扫描。其二，**「读水位与写水位分离」**：允许读的窗口和允许写的窗口是两条策略，别合成一个参数。其三，**「删除前先摘引用」**：任何后台清理都要先确认无读者持引用。其四，**「未来时间戳必须夹紧」**：agent 接受外部时间输入时一律夹到合理上界。其五，**「定时扫描加抖动」**：多实例同时清理会共振。
