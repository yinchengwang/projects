---
project: prometheus
feature: wal
title: 预写日志
page_type: feature
schema_version: 1
refs:
  - path: ./tsdb/head_wal.go
    symbols: [WAL, wal]
---
## 一句话职责

把已进入内存的样本先以追加日志的形式持久化，让进程崩溃后能从日志重放出 `Head` 的状态；同时承担 OOO 样本的 WBL（write-behind log）重放与 chunk snapshot 的辅助恢复。`tsdb/head_wal.go` 本身没有 WAL 类型定义，真正的日志容器在 `tsdb/wlog/wlog.go` 的 `WL`；这一页讲的是 `Head` 如何**消费**日志：`loadWAL` / `loadWBL` 在启动时把磁盘记录重新变成内存 series、样本、tombstone、exemplar 与 histogram。它不负责压缩、不负责查询，也不负责决定样本是否合法——它忠实回放历史，并对「引用了未知 series」这类异常计数告警。

## 机制是什么

Prometheus 的 WAL 是**按 series ref 分区的并发重放管道**。`loadWAL(r *wlog.Reader, syms *labels.SymbolTable, multiRef map[...], mmappedChunks, oooMmappedChunks ..., lastMmapRef ...)` 一开始就声明 `unknownSeriesRefs := &seriesRefSet{...}` 和一组 `unknownSampleRefs`、`unknownExemplarRefs`、`unknownHistogramRefs`、`unknownMetadataRefs`、`unknownTombstoneRefs` 原子计数器，专门统计「记录引用了一个不存在的 series」。并发度来自 `concurrency = h.opts.WALReplayConcurrency`（默认 `runtime.GOMAXPROCS(0)`），构造 `processors = make([]walSubsetProcessor, concurrency)`，每个 processor 按 `uint64(ref) % uint64(concurrency)` 认领一部分 series ID 空间。

解码与重放被拆成流水线：一个 goroutine 遍历 `r.Next()`，按 `record.Series` / `record.Samples` / `record.Tombstones` / `record.Exemplars` / `record.HistogramSamples` / `record.Metadata` 分别用 `record.NewDecoder` 解码，任何失败都包成 `wlog.CorruptionErr{Segment, Offset}` 放进 `decodeErr`；未知记录类型直接忽略，源码原话是「Unknown records are ignored, enabling users to roll back」。解码结果通过 `decoded chan any`（缓冲 10）交给主循环，主循环「The records are always replayed from the oldest to the newest」，按类型分派：series 记录走 `getOrCreateWithOptionalID` 并推进 `lastSeriesID`；样本记录按 5000 个一批切分（注释解释「With O(300 * #cores) in-flight sample batches, large scrapes could otherwise cause thousands of very large in flight buffers occupying large amounts of unused memory」）并按 ref 取模分派给 processor。

WAL 的磁盘层在 `tsdb/wlog/wlog.go`：`WL` 的文档注释写明「Segments are written to in pages of 32KB, with records possibly split across page boundaries. Records are never split across segments to allow full segments to be safely truncated. It also ensures that torn writes never corrupt records beyond the most recent segment.」默认段大小 `DefaultSegmentSize = 128 * 1024 * 1024`。`Head.truncateWAL(mint)` 会 `NextSegment()` 开新段，然后取 `first + (last-first)*2/3` 作为 checkpoint 终点，注释说明「With the default 2h blocks, this will keeping up to around 3h worth of WAL segments」，再 `wlog.Checkpoint(...)` + `Truncate(last+1)` + `DeleteCheckpoints(...)`。

<!--CONT-->

## 怎么实现的

`walSubsetProcessor` 的输入输出通道都在 `setup()` 里以容量 300 创建，`closeAndDrain()` 负责按顺序关 input、排空 output/histogramsOutput；`reuseBuf()` / `reuseHistogramBuf()` 从 output 通道里拿回已消费的切片复用，构成闭环的缓冲回收。主循环结束时先 `close(exemplarsInput)` 等 exemplar worker 退出（「The exemplar worker forwards deletions to the processors, so it must exit first」），再逐个 `closeAndDrain()`，最后 `wg.Wait()`；如果发生 `wlog.CorruptionErr` 或 series 创建错误，defer 里也按同样顺序收尾，避免 goroutine 泄漏。

processor 的 `processWALSamples()` 是实际回放点：对每个 float 样本先 `ms := h.series.getByID(s.Ref)`，找不到就 `unknownSampleRefs++` 并记入 `missingSeries`；`if s.T <= ms.mmMaxTime { continue }` 跳过已经被 mmap 覆盖的样本；否则 `h.appendWALFloat(ms, s, appendChunkOpts)`。重放时不是被动建 chunk：`appendChunkAndMmap()` 注释写明「appends a sample to ms via appendFn and, if a new head chunk was created, immediately mmaps the now-completed predecessors. Used by WAL replay paths to keep memory bounded by mmapping eagerly rather than waiting for the periodic mmapHeadChunks pass」。回放中如果 chunk 数从 `>= 2` 掉到 `< 2`，还会 `h.series.decMmapReady(ms.ref)` 维护 per-stripe 计数不变式。

OOO 走 `loadWBL`（`tsdb/head_wal.go`），结构与 `loadWAL` 平行：`wblSubsetProcessor`、`unknownSeriesRefs`、同样的 `concurrency = h.opts.WALReplayConcurrency`、同样的按 ref 取模分片；WBL 里的 series ref 通过 `multiRef` 映射到 Head 里不同的 ref，注释说明「must stay in the WAL after the next checkpoint. See pinWBLSeriesRefs」。异常计数在两处回放末尾都会汇总成一条 Warn 日志（`h.logger.Warn("Unknown series references", "series", ..., "samples", ..., "histograms", ...)`）并写入 `walReplayUnknownRefsTotal` / `wblReplayUnknownRefsTotal`。

`Head.ChunkSnapshot()` 是 WAL 之外的一条加速通道：`h.wal.LastSegmentAndOffset()` 拿到 `wlast, woffset`，若上次快照之后没有新写入就跳过；否则用 `wlog.New(...)` 写临时 checkpoint，把 series 的 chunk 快照编码进 `chunkSnapshotRecord`（`encodeToSnapshotRecord` / `decodeSeriesFromChunkSnapshot`），加载时 `loadChunkSnapshot()` 在 `concurrency = h.opts.WALReplayConcurrency` 下重建 series。

## 关键取舍

**源码事实：** `tsdb/head_wal.go`（2149 行）的 `loadWAL` 原话「Track number of missing series records that were referenced by other records.」「Start workers that each process samples for a partition of the series ID space.」「The records are always replayed from the oldest to the newest.」「Unknown records are ignored, enabling users to roll back.」「We split up the samples into chunks of 5000 samples or less. With O(300 * #cores) in-flight sample batches, large scrapes could otherwise cause thousands of very large in flight buffers occupying large amounts of unused memory.」；末尾 Warn 含 `"Unknown series references"` 与 `walReplayUnknownRefsTotal`。`wlog.walSubsetProcessor.setup()` 用 `make(chan ..., 300)` 建三个通道；`processWALSamples()` 的 `if s.T <= ms.mmMaxTime { continue }` 跳过已 mmap 样本；`appendChunkAndMmap()` 注释要求「keep memory bounded by mmapping eagerly rather than waiting for the periodic mmapHeadChunks pass」。`loadWBL()` 复用同样的并发结构，并注释 WBL ref「must stay in the WAL after the next checkpoint」。

**源码事实：** 底层 `tsdb/wlog/wlog.go`（1049 行）的 `type WL struct` 注释原话「Segments are written to in pages of 32KB, with records possibly split across page boundaries. Records are never split across segments to allow full segments to be safely truncated.」`DefaultSegmentSize = 128 * 1024 * 1024`。`tsdb/head.go` 的 `truncateWAL()` 原话「The lower two thirds of segments should contain mostly obsolete samples. If we have less than two segments, it's not worth checkpointing yet. With the default 2h blocks, this will keeping up to around 3h worth of WAL segments.」

**架构推论：** 其一，「解码单线程、回放多 worker」把顺序 I/O 与 CPU 密集的样本追加解耦，同时保证跨记录的顺序语义。其二，「按 series ref 取模分片」让同一 series 的样本严格落在同一个 processor，避免乱序写同一个 chunk。其三，「边回放边 mmap」把启动时的内存峰值压住，否则长时间运行的 WAL 会把全量样本撑进内存。其四，「未知引用分类计数」把损坏或截断的 WAL 变成可度量的信号而非Panic。其五，「WBL 单独维护 pinned ref」说明乱序支持需要额外的引用生命周期管理。

而有一处主核明显更强：**主核的 WAL 有严格的 LSN、组提交与基于检查点的恢复协议**（`pg_lsn`、`pg_control`、checkpoint 完成记录），恢复时能精确定位一致点；Prometheus 的 `loadWAL` 对未知引用只是累加计数并 Warn，对坏记录包成 `CorruptionErr` 后整体失败，缺少「恢复到某个一致 LSN」的粒度控制——这是可恢复性上的差距。

对 agent 工程最直接的价值有五条。其一，**「解码与重放分管道」**：agent 的事件流要先单线程解码再按实体分片重放。其二，**「按实体 ID 取模分片」**：同一会话的消息必须落到同一 worker，保证顺序。其三，**「回放时及时冷化」**：长历史回放要边处理边落盘，避免内存爆炸。其四，**「异常引用分类计数」**：agent 的消息引用缺失要按类型计数告警。其五，**「未知字段忽略以兼容回滚」**：agent 的事件协议要允许旧版本消费者跳过新字段。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `tsdb/head_wal.go` | `loadWAL` | WAL 并发重放主入口 |
| `tsdb/head_wal.go` | `unknownSeriesRefs` | 未知 series 引用集合与计数 |
| `tsdb/head_wal.go` | `walSubsetProcessor` | 按 series ref 分片的回放 worker |
| `tsdb/head_wal.go` | `processWALSamples` | float/histogram 样本落 chunk |
| `tsdb/head_wal.go` | `appendChunkAndMmap` | 回放时边追加边 mmap |
| `tsdb/head_wal.go` | `loadWBL` | OOO 写后日志回放 |
| `tsdb/head_wal.go` | `ChunkSnapshot` / `loadChunkSnapshot` | chunk 快照加速恢复 |
| `tsdb/wlog/wlog.go` | `WL` | 底层分段 WAL 容器 |

## 参考

- [Prometheus 源码：tsdb/head_wal.go](https://github.com/prometheus/prometheus/blob/main/tsdb/head_wal.go)
- [Prometheus 源码：tsdb/wlog/wlog.go](https://github.com/prometheus/prometheus/blob/main/tsdb/wlog/wlog.go)
- [Prometheus 存储格式：WAL 与 checkpoint](https://prometheus.io/docs/prometheus/latest/storage/)
- [Write-Ahead Logging（PostgreSQL 文档）](https://www.postgresql.org/docs/current/wal-intro.html)

## 与主核 / AI 的关系

Prometheus 的 `loadWAL` 对应主核的 **WAL 恢复路径**：`WALReplayConcurrency` 个 worker 按 series ref 分片，类比主核 checkpoint 后的 redo 并行应用；`unknownSeriesRefs` 类比主核 redo 时遇到的无效 block 引用检查。主核的 `pg_stat_recovery_prefetch` 与 `pg_control` 能让运维看到「恢复到哪个 LSN、是否一致」，而 Prometheus 只有 `walReplayUnknownRefsTotal` 计数器与 `WAL checkpoint complete` 日志，缺少进度与一致点视图。

**具体对照**：`truncateWAL` 的 2/3 checkpoint 策略 ≈ 主核 `CHECKPOINT` + WAL 回收；`wlog.WL` 的 128MB segment ≈ 主核 WAL segment 文件；`ChunkSnapshot()` ≈ 主核的 base backup + 增量 WAL；`mmapOverlappingChunks` ≈ 主核恢复时发现页的 LSN 不一致。**主核更强的一处是恢复粒度的可观测性**：主核可以 `pg_controldata` 精确读到 checkpoint LSN，Prometheus 的 WAL 恢复只能「从头重放到尾」，没有「恢复到时间 T」的细粒度接口。

对 agent 工程的启示有五条。其一，**「事件流按实体分片重放」**：同一会话的消息送同一 worker。其二，**「未知引用计数而非崩溃」**：agent 重建上下文时遇到悬空引用要计数。其三，**「恢复时冷化历史」**：像 appendChunkAndMmap 一样边回放边归档。其四，**「协议兼容回滚」**：忽略未知记录让旧消费者能读新日志。其五，**「恢复进度与一致点要可见」**：agent 的状态回放需要 checkpoint LSN 式的进度标识。
