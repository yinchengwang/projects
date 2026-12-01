---
project: prometheus
feature: tsdb-head
title: 时序存储头
page_type: feature
schema_version: 1
refs:
  - path: ./tsdb/head.go
    symbols: [Head, append]
  - path: ./tsdb/db.go
    symbols: [DB, Head, Open]
---
## 一句话职责

`Head` 是 Prometheus TSDB 的**内存头**：它接收最近一段时间的样本写入，并在内存中提供查询，是把「拉取到的样本」变成「可查询的时间序列」的第一站。源码里的定义非常克制——`tsdb/head.go` 的注释原话是「`Head handles reads and writes of time series data within a time window.`」，也就是「在一个时间窗口内处理时序数据的读写」。它只负责「窗口内」的数据：一旦数据越过窗口边界，就会被冻结成不可变块交给 `Block`，所以 `Head` 的生命周期是「写入热数据、被压缩、再被截断」的循环。它不负责落盘块格式（那是 `Block`），不负责后台合并调度（那是 `Compactor`），也不负责查询语法（那是 PromQL）。从 `DB` 的视角看，`Head` 与 `blocks []*Block` 并列构成「当前能查到的全部数据」，二者的可见性边界由 `DB` 统一管理。

## 机制是什么

`Head` 的本质是**按 series（标签集哈希）组织、按时间追加的内存容器**。`tsdb/head.go` 的 `type Head struct` 里有一批原子字段刻画窗口状态：`chunkRange atomic.Int64` 是当前块时间跨度，`numSeries atomic.Uint64` 与 `numStaleSeries atomic.Uint64` 统计序列数，native histogram 的两个计数器 `numNativeHistogramSeries` / `numNativeHistogramBuckets` 跟踪「最近一个顺序样本是 native histogram 的序列数」与「这些序列的桶总数」。时间边界由 `minOOOTime, maxOOOTime atomic.Int64`、`minTime, maxTime atomic.Int64`、`minValidTime atomic.Int64` 共同刻画；注释特别提醒 `minTime != math.MaxInt64` 用来判断 head 是否初始化，「care must be taken that the initialized state only changes after maxTime is already updated」。截断水位是 `lastWALTruncationTime` 与 `lastMemoryTruncationTime`。

内存里同一个 series 的样本链成「最新的 head chunk → prev 指针 → 更早的 head chunk → mmappedChunks」，`headChunks *memSeries` 注释写明这是链表且 `headChunkCount` 必须与链表长度同步。序列索引是 `series *stripeSeries`（分条带降低锁竞争），倒排是 `postings *index.MemPostings`，删除用 `tombstones *tombstones.MemTombstones`，读隔离用 `iso *isolation` 与 `oooIso *oooIsolation`。`wal, wbl *wlog.WL` 分别承担顺序样本与乱序样本（WBL）的持久化。为压低分配开销，`Head` 里塞满了对象池：`seriesRecordCandidatesPool`、`floatsPool`、`histogramsPool`、`metadataPool` 等 `zeropool.Pool`，以及 `memChunkPool sync.Pool`；WAL/WBL 重放专用池在 `resetWLReplayResources()` 里统一重置。

<!--CONT-->

## 怎么实现的

真正的样本入口在 `tsdb/head_append.go`（`head.go` 里 `append` 一词也大量作 Go 内建切片操作出现，主逻辑在同包的 append 文件）。`headAppenderBase` 持有 `head *Head`、`minValidTime int64`（注释「No samples below this timestamp are allowed」）、`headMaxt int64`（「We track it here to not take the lock for every sample appended」）、`oooTimeWindow int64`，以及批量缓冲 `batches []*appendBatch` 与 `typesInBatch map[chunks.HeadSeriesRef]sampleType`。`headAppender.Append()` 的路径是：先用 `if a.oooTimeWindow == 0 && t < a.minValidTime` 快速拒绝并返回 `storage.ErrOutOfBounds`；再 `a.head.series.getByID(...)`，找不到就 `getOrCreate(lset)`；遇到 `value.IsStaleNaN(v)` 时按 `a.typesInBatch[s.ref]` 把 stale float 转成对应的 stale histogram；然后 `a.lockForAppend(s)` 加锁——这个函数的注释很关键：「Appending to such a series succeeds but the samples are unreachable from the head, i.e. they are silently lost」，所以它会在 series 已被 GC 时循环 `getOrCreate` 重建。

核心判定在 `memSeries.appendable(t, v, headMaxt, minValidTime, oooTimeWindow, head)`：`if t >= minValidTime` 时，新 series（`headChunks == nil && len(mmappedChunks) == 0`）或 `t > msMaxt` 可直接顺序追加；`t == msMaxt` 时调用 `s.lastInOrderSample(head)` 做重复检测，注释说明「We are allowing exact duplicates as we can encounter them in valid cases like federation and erroring out at that time would be extremely noisy」，只有 ts 与值都相同才静默返回 nil；否则若是乱序窗口内（`oooTimeWindow > 0 && t >= headMaxt-oooTimeWindow`）返回 `isOOO=true` 与 `oooDelta = headMaxt - t`；太旧则 `ErrTooOldSample`，超出 minValidTime 则 `ErrOutOfBounds`，否则 `ErrOutOfOrderSample`。样本本身不立刻写 chunk，而是先记进 `b.floats = append(b.floats, record.RefSample{Ref, T, V})`，由 `Commit()` 统一 `log()` 到 WAL 再 `commitFloats()` 落到 chunk，因此一次 appender 内多 series 共享一批。

`Head` 的选项由 `DefaultHeadOptions()` 给出：`ChunkRange: DefaultBlockDuration`（`db.go` 定义 `DefaultBlockDuration = int64(2 * time.Hour / time.Millisecond)`）、`SamplesPerChunk: DefaultSamplesPerChunk`（120）、`StripeSize: DefaultStripeSize`、`WALReplayConcurrency: defaultWALReplayConcurrency`（`runtime.GOMAXPROCS(0)`），`FloatChunkEncoding` 默认 `chunkenc.EncXOR`。`compactable()` 的条件是 `h.MaxTime()-h.MinTime() > h.chunkRange.Load()/2*3`，也就是超过 1.5 个块跨度才允许切块；`Truncate(mint)` 则走 `truncateMemory` / `truncateWAL` / `truncateSeriesAndChunkDiskMapper`，并用 `lastMemoryTruncationTime.Store(mint)` 与 `lastWALTruncationTime.Store(mint)` 推进水位。

## 关键取舍

**源码事实：** `tsdb/head.go`（3621 行）定义 `type Head struct`（「Head handles reads and writes of time series data within a time window.」，字段 `chunkRange atomic.Int64`、`numSeries atomic.Uint64`、`numNativeHistogramSeries/Buckets`、`minOOOTime/maxOOOTime`、`minTime/maxTime/minValidTime`、`lastWALTruncationTime/lastMemoryTruncationTime`、`wal, wbl *wlog.WL`、`memChunkPool sync.Pool`、`series *stripeSeries`、`postings *index.MemPostings`、`tombstones *tombstones.MemTombstones`）；`DefaultHeadOptions()` 里 `ChunkRange: DefaultBlockDuration`、`SamplesPerChunk: DefaultSamplesPerChunk`、`WALReplayConcurrency: defaultWALReplayConcurrency`；`compactable()` 返回 `h.MaxTime()-h.MinTime() > h.chunkRange.Load()/2*3`。`tsdb/db.go`（2977 行）定义 `type DB struct`（`blocks []*Block`、`head *Head`、`compactor Compactor`、`mtx/autoCompactMtx/retentionMtx`、`compactc/donec/stopc`、`oooWasEnabled atomic.Bool`），`DefaultBlockDuration = int64(2 * time.Hour / time.Millisecond)`，`Open(dir, l, r, opts, stats)` 最终调用 `open()` 初始化 WAL/WBL、compactor 与 Head。`tsdb/head_append.go`（2608 行）的 `headAppenderBase.Append()` 原话「Fail fast if OOO is disabled and the sample is out of bounds.」，`lockForAppend` 注释承认 GC 竞态下样本「silently lost」，`memSeries.appendable()` 原话「We are allowing exact duplicates as we can encounter them in valid cases like federation」。

**架构推论：** 其一，「先批量记日志、Commit 再落 chunk」让一次 scrape 的数百个样本共享一次 WAL 写与一次锁获取，是吞吐的关键。其二，「minValidTime + oooTimeWindow 双边界」把时间语义变成策略参数，OOO 不是异常而是受窗口约束的一等公民。其三，「stripeSeries + 每 series 锁 + pendingCommit 标记」把并发控制拆到 series 粒度，避免全局 append 锁。其四，「对象池几乎覆盖所有热路径结构」说明 Prometheus 把 GC 压力当作写入路径的一等约束。其五，「重复样本只与最新顺序样本比对」是「federation 场景宁可多收不可报错」的工程取舍。

**架构推论：** 从 `DB` 看，`Head` 是「尚未冻结的一段窗口」，`DB.blocks` 是「已冻结的历史」，前者可变、后者不可变，查询层必须同时读两边——这是 LSM 思路在时序场景的变体。

而有一处主核明显更强：**主核的写入有完整的事务可见性语义**（MVCC snapshot、xid、锁管理器，`pg_locks` / `pg_stat_activity.wait_event_type` 可以观测谁在等什么），而 `Head` 的隔离只服务于「读时不看到正在截断的 series」，注释里甚至坦承 GC 竞态下样本会「silently lost」，没有事务回滚与行级可见性判断——代价是极简，代价也是在异常竞态下的可诊断性弱于主核。

对 agent 工程最直接的价值有五条。其一，**「批量先记日志、提交时落地」**：agent 的批量工具调用/记忆写入应先批量暂存再原子提交。其二，**「双时间边界参数化」**：agent 的消息回放要让「最早可接受时间」与「乱序容忍窗口」可配。其三，**「按主体分片的锁」**：agent 的共享会话状态应按 session 分片而非全局锁。其四，**「热路径对象池」**：agent 高频构造的上下文片段应复用缓冲。其五，**「异常要计数而非静默」**：agent 的丢弃消息必须像 `outOfOrderSamples` 一样显式计数。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `tsdb/head.go` | `Head` | 内存头结构体（3621 行） |
| `tsdb/head.go` | `compactable` | 1.5 倍 `chunkRange` 才允许切块 |
| `tsdb/head.go` | `Truncate` / `truncateWAL` | 推进截断水位并 checkpoint |
| `tsdb/head.go` | `DefaultHeadOptions` | 默认 chunkRange / samplesPerChunk / 编码 |
| `tsdb/db.go` | `DB` / `Open` | 顶层 TSDB 与打开流程 |
| `tsdb/db.go` | `DefaultBlockDuration` | 2 小时块跨度常量 |
| `tsdb/head_append.go` | `headAppenderBase.Append` | 样本写入主路径 |
| `tsdb/head_append.go` | `memSeries.appendable` | 顺序/乱序/重复判定 |
| `tsdb/head_append.go` | `lockForAppend` | GC 竞态下的 series 重建 |

## 参考

- [Prometheus 源码：tsdb/head.go](https://github.com/prometheus/prometheus/blob/main/tsdb/head.go)
- [Prometheus 存储格式设计文档](https://prometheus.io/docs/prometheus/latest/storage/)
- [Prometheus TSDB 设计与实现（Fabian Reinartz）](https://fabianreinartz.com/posts/prometheus-tsdb-design)
- [Prometheus 源码：tsdb/head_append.go](https://github.com/prometheus/prometheus/blob/main/tsdb/head_append.go)

## 与主核 / AI 的关系

Prometheus 的 `Head` 对应主核 `engine/db/` 的 **buffer pool + 活跃事务工作区**：`Head` 里正在写的 `headChunks` 相当于 buffer pool 中被钉住的脏页，WAL 相当于 `engine/db/wal/`，`minValidTime` 与 OOO 窗口相当于事务可见性边界的简化版。主核的 buffer pool 页有 `pg_buffercache` 可查「哪个页被谁 pin 住」，`pg_locks` 能列出锁等待；`Head` 只有 `stripeSeries` 与每 series 锁，没有对外暴露「哪个 series 正被哪个 appender 持有」的查询接口。主核的 `EXPLAIN ANALYZE` 能看到执行路径，`Head` 的 `append` 路径只能靠 prometheus 自己暴露的 `outOfOrderSamples` / `tooOldSamples` 计数器间接推断。

**具体对照**：`Head.chunkRange` ≈ `pg_settings` 里可调的段大小；`Head` 的 `zeropool.Pool` ≈ 主核内存上下文（memory context）的复用；`Head` 的 `tombstones *tombstones.MemTombstones` ≈ 主核的 MVCC 删除标记，但粒度不同（series×时间段 vs 行×事务）。**主核更强的一处是组提交与可见性**：主核 WAL 可以 group commit、事务提交后读者立刻看到新版本；`Head` 的 `lockForAppend` 注释承认 GC 竞态下「samples are unreachable from the head, i.e. they are silently lost」，这是可诊断性上的差距。

对 agent 工程直接的启示有五条。其一，**「热数据放内存并先写日志」**：agent 的工作记忆要先落 append-only 日志。其二，**「按主体分片锁」**：会话状态按 session 分片。其三，**「批量提交降低锁频率」**：一次工具调用的结果批量写入。其四，**「丢弃要计数」**：像 `outOfBoundSamples` 一样记录被拒消息。其五，**「可见性边界要显式」**：agent 的最新上下文与已归档记忆要有明确分界，避免读到半写的状态。
