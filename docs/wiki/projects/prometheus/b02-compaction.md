---
project: prometheus
feature: compaction
title: 后台压缩
page_type: feature
schema_version: 1
refs:
  - path: ./tsdb/compact.go
    symbols: [Compactor, compact]
---
## 一句话职责

后台压缩把多个时间相邻或互相重叠的 Prometheus TSDB 块合并为更大的块，同时执行 tombstone 清理、保留策略与 OOO 数据归并。它的接口是 `Compactor`：`Plan` 选择输入目录，`Write` 把一个 reader 写成新块，`Compact` 读取多个块并产出一个新块。压缩不是写入路径的一部分，`DB.run` 通过 `compactc` channel 异步触发；这样 scrape 写入不会被大块 I/O 卡住。`Compactor` 还把失败状态写回源块的 `meta.json`，避免反复选择同一个坏块。

## 机制是什么

`LeveledCompactor` 的核心是**按时间层级 + overlap 检测的计划器**。`ExponentialBlockRanges(minSize, steps, stepSize)` 从最小块跨度开始乘以 `stepSize` 生成层级；`planClass` 先按 `MinTime` 排序，优先 `selectOverlappingDirs`，再按层级 `selectDirs`，最后检查 tombstone 比例。若启用重叠压缩且 `d.meta.MinTime < globalMaxt`，就把相交区间的所有目录放进一次 vertical compaction；若没有重叠，`selectDirs` 只选在某个完整 range 内至少两个块，且跳过最新块，让新块有一段备份窗口。tombstone 触发条件是 `NumTombstones / (NumSeries+1) > 0.05`，或「全删」块 `NumTombstones >= NumSeries`。

计划器还维护三类 partial-view hint：`from-stale-series`、`from-selected-series`、普通块。`plan()` 明确说明不能混合这些类别，否则 hint 会丢失并错误推进 WAL replay cutoff；因此它按 class 独立规划，并「prefer regular (no-hint) compaction over partial-view compaction so regular compaction is not starved」。OOO hint 则相反：必须与重叠 in-order 块共同压缩以解决 overlap，只有所有输入都 OOO 时才在 `CompactBlockMetas` 里保留 hint。

写入过程在 `CompactWithBlockPopulator`：读取或复用已打开的 Block，生成新 ULID，`CompactBlockMetas` 合并元信息，再调用 `c.write`。`DefaultBlockPopulator.PopulateBlock` 对每个 reader 打开 index/chunks/tombstones，检查 `b.Meta().MinTime < globalMaxt` 以记录 overlap，构造 `NewBlockChunkSeriesSet(..., meta.MinTime, meta.MaxTime-1, false)`，合并 symbol iterator 和 sorted postings，最后让 `BlockPopulator` 填充 chunk/index writer。写临时目录后显式 close writer、写 `meta.json` 与空 tombstones 文件、`df.Sync()`，最后 `fileutil.Replace(tmp, dir)` 原子发布。若结果 `NumSamples == 0`，源块标记 `Deletable=true` 而不发布空块；若失败则每个源块 `setCompactionFailed()`。

<!--CONT-->

## 怎么实现的

触发侧在 `tsdb/db.go`：`DB.run()` 在 `blockReloadTick` 上尝试向 `compactc` 发送信号；`case <-db.compactc` 里 `db.metrics.compactionsTriggered.Inc()`，在 `autoCompactMtx` 下调用 `db.Compact(ctx)`，失败则 `backoff = exponential(backoff, 1*time.Second, 1*time.Minute)`。`DB.Compact()` 优先在 `cmtx.Lock()` 下把 Head 切成块：`db.head.compactable()` 为真时取 `mint := db.head.MinTime()` 与 `maxt := rangeForTimestamp(mint, db.head.chunkRange.Load())`，注释解释「We remove 1 millisecond from maxt because block intervals are half-open: [b.MinTime, b.MaxTime). But chunk intervals are closed: [c.MinTime, c.MaxTime]」，然后 `NewRangeHeadWithIsolationDisabled(...)`、`db.head.WaitForAppendersOverlapping(rh.MaxTime())` 等旧 appender 退出，再 `db.compactHead(rh)`；成功后 `lastBlockMaxt = maxt` 用于末尾 `truncateWAL`。若压缩耗时超过 `chunkRange`，日志明确警告「compactions are falling behind and won't be able to catch up」。

块到块的压缩走 `db.compactBlocks()` → `db.compactor.Plan(db.dir)` → `db.compactor.Compact(...)`，再 `reloadBlocks()` 让新块对查询可见；删除由 `DefaultBlocksToDelete` / `BeyondTimeRetention` 等按 `RetentionDuration` / `MaxBytes` / `MaxPercentage` 决定，这些配置在 `ApplyConfig()` 里受 `retentionMtx` 保护，注释说明「retentionMtx protects access to retention configuration values that can be updated at runtime through config file changes」。

`Compactor` 接口的三方法职责很清楚：`Plan(dir)` 的注释「returns a set of directories that can be compacted concurrently. The directories can be overlapping.」；`Write` 的注释「No Block is written when resulting Block has 0 samples and returns an empty slice.」；`Compact` 的注释「Must only be called concurrently with results of Plan()」。指标方面 `CompactorMetrics` 暴露 `Ran`、`PopulatingBlocks`、`OverlappingBlocks`、`Duration`、`ChunkSize`、`ChunkSamples`、`ChunkRange` 七个观测量，其中 `prometheus_tsdb_vertical_compactions_total` 专门统计 vertical compaction。

## 关键取舍

**源码事实：** `tsdb/compact.go`（1045 行）定义 `type Compactor interface`（`Plan` / `Write` / `Compact`），注释原话「Plan returns a set of directories that can be compacted concurrently. The directories can be overlapping.」「No Block is written when resulting Block has 0 samples and returns an empty slice.」「Must only be called concurrently with results of Plan().」`ExponentialBlockRanges` 按 `curRange *= stepSize` 生成层级；`planClass` 用 `if d.meta.MinTime < globalMaxt` 检测 overlap，tombstone 条件 `float64(meta.Stats.NumTombstones)/float64(meta.Stats.NumSeries+1) > 0.05`；`selectDirs` 里跳过失败块 `if dm.meta.Compaction.Failed { continue Outer }`，并要求 `(maxt-mint == iv || maxt <= highTime) && len(p) > 1`。`CompactBlockMetas` 注释详述 hint 传播（「Dropping any of these hints would let the merged block wrongly advance the WAL-replay cutoff. See #18379.」）。`write()` 在临时目录写入后 `df.Sync()` + `fileutil.Replace(tmp, dir)` 原子发布；空结果时源块 `Deletable = true`。`PopulateBlock` 里 `NewBlockChunkSeriesSet(..., meta.MinTime, meta.MaxTime-1, false)` 使用半开区间。

**源码事实：** `tsdb/db.go`（2977 行）的 `DB.Compact()` 原话「Check whether we have pending head blocks that are ready to be persisted. They have the highest priority.」「Compaction runs with isolation disabled, because head.compactable() ensures that maxt is more than chunkRange/2 back from now」，以及警告「compactions are falling behind and won't be able to catch up」。`DB.run()` 在失败时用 `exponential(backoff, 1*time.Second, 1*time.Minute)` 退避；`retentionMtx` 注释「protects access to retention configuration values that can be updated at runtime through config file changes」。

**架构推论：** 其一，「先压缩 Head、再压缩块」保证新数据尽快落盘，WAL 才能被截断。其二，「Plan 与 Compact 分离」让执行可以并行且输入计划可审计。其三，「临时目录 + 原子 rename」避免压缩中途失败留下半块。其四，「hint 分类隔离」保证 partial-view 数据不会被混合后错误推进 WAL 截断水位。其五，「退避 + 落后告警」把后台任务失控变成可观测信号。

而有一处主核明显更强：**主核的 `pg_stat_progress_vacuum` / `pg_stat_progress_create_index` 能实时报告后台维护任务进行到哪个阶段、处理了多少页**，而 `Compactor` 只有 `Ran` / `Duration` 这类结束后的计数直方图，`PopulatingBlocks` 是 0/1 标志，没有「当前合并第几个块、完成百分比」的进度视图——这直接影响大块压缩卡住时的可诊断性。

对 agent 工程最直接的价值有五条。其一，**「写入与后台整理解耦」**：agent 的记忆整理走独立后台任务。其二，**「计划与执行分离」**：agent 的批量维护先生成可审计的输入清单。其三，**「临时目录 + 原子发布」**：agent 批量改写文件避免半状态。其四，**「hint 隔离」**：agent 的不同来源记忆不能混写后丢失来源标记。其五，**「后台任务要有进度视图」**：agent 的长任务要像 `pg_stat_progress_*` 一样报告阶段与百分比。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `tsdb/compact.go` | `Compactor` | 压缩接口（1045 行） |
| `tsdb/compact.go` | `LeveledCompactor` | 分层压缩实现 |
| `tsdb/compact.go` | `ExponentialBlockRanges` | 层级跨度生成 |
| `tsdb/compact.go` | `planClass` / `selectOverlappingDirs` | overlap 与层级选择 |
| `tsdb/compact.go` | `CompactBlockMetas` | 合并元信息与 hint 传播 |
| `tsdb/compact.go` | `CompactWithBlockPopulator` | 压缩执行主路径 |
| `tsdb/compact.go` | `DefaultBlockPopulator.PopulateBlock` | 填充 chunk/index |
| `tsdb/db.go` | `Compact` / `compactBlocks` | 触发与调度 |
| `tsdb/db.go` | `retentionMtx` | 运行时保留配置保护 |

## 参考

- [Prometheus 源码：tsdb/compact.go](https://github.com/prometheus/prometheus/blob/main/tsdb/compact.go)
- [Prometheus 源码：tsdb/db.go](https://github.com/prometheus/prometheus/blob/main/tsdb/db.go)
- [LSM 树压缩策略综述](https://www.cs.umb.edu/~poneil/lsmtree.pdf)
- [PostgreSQL pg_stat_progress_vacuum 文档](https://www.postgresql.org/docs/current/progress-reporting.html)

## 与主核 / AI 的关系

Prometheus 的 `LeveledCompactor` 对应主核的 **后台 vacuum + 段合并**：`Plan` 选输入 ≈ dead tuple 阈值判断，`Compact` 重写块 ≈ `VACUUM FULL`，`Deletable` 标记 ≈ 旧段文件可回收。主核的 `VACUUM` 有 `pg_stat_progress_vacuum` 阶段报告、`maintenance_work_mem` 限制内存；`Compactor` 只有 `PopulatingBlocks` 0/1 与结束后的 histogram。主核的 `COPY` / 并行 Hash Join 有执行计划可查，Prometheus 的压缩没有 `EXPLAIN` 式的输入计划暴露，只能从 `Plan` 返回的目录列表间接推断。

**具体对照**：`ExponentialBlockRanges` ≈ 主核段文件按大小分级；`selectOverlappingDirs` ≈ 主核检测范围重叠后做 merge join；`CompactBlockMetas.Sources/Parents` ≈ 主核 WAL 的 LSN 血缘；`retentionMtx` ≈ `pg_settings.source` 的运行时配置保护。**主核更强的一处是后台任务的进度与资源上限**：主核可以 `EXPLAIN (ANALYZE, BUFFERS)` 看到每个节点的实际处理量与缓冲命中，Prometheus 压缩只有粗粒度指标。

对 agent 工程的启示有五条。其一，**「后台整理独立调度」**：agent 的记忆压缩不阻塞主流程。其二，**「计划可审计」**：agent 批量维护先输出输入清单。其三，**「原子发布」**：批量文件改写用临时目录 + rename。其四，**「来源 hint 必须传播」**：合并多源记忆保留来源标记。其五，**「长任务进度视图」**：agent 后台任务报告阶段与完成度。
