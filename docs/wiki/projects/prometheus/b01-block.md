---
project: prometheus
feature: block
title: 不可变块
page_type: feature
schema_version: 1
refs:
  - path: ./tsdb/block.go
    symbols: [Block, blockChunkReader]
---
## 一句话职责

`Block` 是 Prometheus 的**不可变落盘块**：一个目录代表一段连续时间区间内的全部 series 数据，包含索引、chunk 数据、tombstone 与元信息。`tsdb/block.go` 的注释原话是「Block represents a directory of time series data covering a continuous time range.」一旦写成就不再修改，读多版本靠「多个块并存 + 查询合并」，删除靠 tombstone 标记而不改原始数据。它不负责内存写入（那是 `Head`），不负责压缩调度（那是 `Compactor`），也不负责把小块拼起来——它只提供「如何打开一个块、如何安全地读它、如何在关闭前等读者退出」的边界。

## 机制是什么

块的目录布局由几个常量决定：`indexFilename = "index"`、`metaFilename = "meta.json"`、`chunkDir(dir)` 返回 `filepath.Join(dir, "chunks")`；`OpenBlock()` 依次 `readMetaFile(dir)`、`chunks.NewDirReader(chunkDir(dir), pool)`、`index.NewFileReader(filepath.Join(dir, indexFilename), decoder)`、`tombstones.ReadTombstones(dir)`，把它们装进 `Block` 的 `chunkr / indexr / tombstones` 三个字段。元信息 `BlockMeta` 含 `ULID`（注释「Unique identifier for the block and its contents. Changes on compaction.」）、`MinTime/MaxTime`、`Stats`（`NumSamples/NumSeries/NumChunks/NumTombstones` 等）与 `Compaction`（`Level`、`Sources`、`Parents`、`Deletable`、`Failed`、`Hints`）。

`Block` 的关键结构不在数据字段，而在**读者生命周期管理**：`mtx sync.RWMutex`、`closing bool`、`pendingReaders sync.WaitGroup`。`startRead()` 在 RLock 下检查 `closing`，未关闭则 `pendingReaders.Add(1)`；`Index()` / `Chunks()` / `Tombstones()` 返回的包装 reader（`blockIndexReader` / `blockChunkReader` / `blockTombstoneReader`）各自在 `Close()` 里调用 `r.b.pendingReaders.Done()`。`Close()` 则先 `closing = true`，再 `pendingReaders.Wait()`，最后才关三个 reader——源码注释「It blocks as long as there are readers reading from the block.」。这是「不可变数据 + 读结束才能释放」纪律的代码化。

`blockChunkReader` 只是对底层 `ChunkReader` 的薄包装加一个 `b *Block` 反向引用，唯一职责就是 `Close()` 时递减读者计数；`blockIndexReader` 则更厚：它包装 `SortedLabelValues`、`LabelValues`、`LabelNames`、`Postings` 等方法，出错时用 `fmt.Errorf("block: %s: %w", r.b.Meta().ULID, err)` 把 ULID 带进错误消息——这让多块查询时能一眼看出是哪个块出错。块级 `Postings` 的注释明确说「The Postings here contain the offsets to the series inside the index. Found IDs are not strictly required to point to a valid Series, e.g. during background garbage collections.」这给并发删除留了余地。

<!--CONT-->

## 怎么实现的

删除走 `Block.Delete(ctx, mint, maxt, ms...)`：在 `mtx.Lock()` 下先检查 `pb.closing`，用 `PostingsForMatchers` 找出匹配 series，再对每个 series 的 chunk 列表判断 `chk.OverlapsClosedInterval(mint, maxt)`，命中后 `clampInterval(mint, maxt, chks[0].MinTime, chks[len(chks)-1].MaxTime)` 只把区间截断到「当前值的范围」并 `stones.AddInterval(...)`；源码注释「Delete only until the current values and not beyond.」。随后把已有 tombstone 也合并进新的 `stones`，替换 `pb.tombstones`，更新 `pb.meta.Stats.NumTombstones = pb.tombstones.Total()`，最后 `tombstones.WriteFile(...)` 与 `writeMetaFile(...)`。注意这里写的是 tombstone 文件与 meta，原始 chunk 文件一个字节都不改——这就是「不可变块」纪律的体现。

`CleanTombstones(dest, c Compactor)` 才真正物理重写：先统计 tombstone 数量，若为 0 直接返回；否则 `c.Write(dest, pb, pb.meta.MinTime, pb.meta.MaxTime, &meta)` 让 compactor 把「去掉 tombstone 覆盖样本」后的数据写成新块，返回新 ULID 与 `canDelete=true`。`OverlapsClosedInterval()` 的注释提醒「The block itself is a half-open interval [pb.meta.MinTime, pb.meta.MaxTime)」，所以判断是 `pb.meta.MinTime <= maxt && mint < pb.meta.MaxTime`。

`Block.Snapshot(dir)` 是备份友好的捷径：对 `meta.json`、`index`、`tombstones` 以及 chunks 目录下所有文件做 `os.Link` 硬链接，不复制数据。块失败路径由 `setCompactionFailed()` 处理——把 `pb.meta.Compaction.Failed = true` 写回 meta 文件，这样下次 `Plan()` 会跳过失败块（`compact.go` 的 `selectDirs()` 里 `if dm.meta.Compaction.Failed { continue Outer }`）。`BlockMetaCompaction` 的三个 hint（`from-out-of-order` / `from-stale-series` / `from-selected-series`）通过 `SetOutOfOrder()` / `FromOutOfOrder()` 等成对方法维护，且 `slices.Sort(bm.Hints)` 保证顺序稳定。

## 关键取舍

**源码事实：** `tsdb/block.go`（774 行）定义 `type Block struct`（字段 `mtx sync.RWMutex`、`closing bool`、`pendingReaders sync.WaitGroup`、`chunkr/indexr/tombstones`、`numBytesChunks/numBytesIndex/numBytesTombstone/numBytesMeta`）；`OpenBlock()` 依次 `readMetaFile` → `chunks.NewDirReader(chunkDir(dir), pool)` → `index.NewFileReader(..., decoder)` → `tombstones.ReadTombstones(dir)`；`startRead()` 注释对应 `Close()` 的「It blocks as long as there are readers reading from the block.」；`blockChunkReader.Close()` 只有 `r.b.pendingReaders.Done()` 一行。`BlockMeta` 注释「Unique identifier for the block and its contents. Changes on compaction.」；`Delete()` 原话「Delete only until the current values and not beyond.」；`OverlapsClosedInterval()` 原话「The block itself is a half-open interval [pb.meta.MinTime, pb.meta.MaxTime).」；`Snapshot()` 原话「Hardlink meta, index and tombstones」。

**源码事实：** `blockIndexReader` 的错误包装统一为 `fmt.Errorf("block: %s: %w", r.b.Meta().ULID, err)`；`IndexReader.Postings` 的注释原话「Found IDs are not strictly required to point to a valid Series, e.g. during background garbage collections.」`BlockMetaCompaction` 含 `Level`、`Sources`、`Parents`、`Deletable`、`Failed`、`Hints`，并定义 `CompactionHintFromOutOfOrder = "from-out-of-order"` 等三个 hint 常量。

**架构推论：** 其一，「不可变 chunk + tombstone 文件」把删除变成 O(匹配 series) 的标记操作，chunk 数据永不改写，读路径合并时过滤即可。其二，「pendingReaders WaitGroup」把块关闭变成 barrier，保证 mmap 文件不会在读者仍持有指针时被释放——这是 unsafe/mmap 场景的必备纪律。其三，「ULID + meta.json 记录血缘」让压缩的输入输出可追溯（`Sources` / `Parents` / `Level`）。其四，「Snapshot 用硬链接」让备份近乎零成本，前提是块不可变。其五，「hint 有序化并分类」让 OOO 块与普通块在压缩计划里能被区别对待。

而有一处主核明显更强：**主核的页有完整的 buffer pool 钉住/引用计数与 LSN 可见性**（`pg_buffercache` 可查询每条 buffer 的 pin 数、dirty 状态），而 `Block` 只有 `pendingReaders` 这一粗粒度计数，没有「哪个 reader 持有多久、在读写哪个 chunk」的视图——排查查询长期占着旧块时只能靠日志，主核则有 `pg_stat_activity` + `pg_locks` 可以定位。

对 agent 工程最直接的价值有五条。其一，**「不可变数据 + 墓碑标记」**：agent 的消息删除先标记再后台物理清理。其二，**「读者 barrier」**：归档记忆文件时等所有读者退出再释放。其三，**「硬链接快照」**：agent 的大型知识库快照优先用零拷贝链接。其四，**「血缘写进元信息」**：agent 的每条归档要记录来源与变换层级。其五，**「错误带上实体 ID」**：agent 的多源检索错误要标明是哪个源失败。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `tsdb/block.go` | `Block` | 不可变块结构体（774 行） |
| `tsdb/block.go` | `OpenBlock` | 打开 meta/index/chunks/tombstones |
| `tsdb/block.go` | `startRead` / `Close` | 读者计数与关闭 barrier |
| `tsdb/block.go` | `blockChunkReader` | chunk reader 的 Close → Done |
| `tsdb/block.go` | `blockIndexReader` | 索引读包装 + ULID 错误上下文 |
| `tsdb/block.go` | `Delete` | tombstone 标记而非原地改写 |
| `tsdb/block.go` | `CleanTombstones` | 重写物理块删除墓碑 |
| `tsdb/block.go` | `Snapshot` | 硬链接零拷贝备份 |
| `tsdb/block.go` | `BlockMetaCompaction` | 压缩血缘与 hint |

## 参考

- [Prometheus 源码：tsdb/block.go](https://github.com/prometheus/prometheus/blob/main/tsdb/block.go)
- [Prometheus 存储格式文档](https://prometheus.io/docs/prometheus/latest/storage/)
- [PostgreSQL VACUUM 文档](https://www.postgresql.org/docs/current/sql-vacuum.html)
- [ULID 规范](https://github.com/ulid/spec)

## 与主核 / AI 的关系

Prometheus 的 `Block` 对应主核的 **不可变段文件 + 空闲空间映射（FSM）** 的简化版：`Block` 的 tombstone 相当于主核的 dead tuple 标记，`CleanTombstones` 相当于 `VACUUM FULL` 的重写。主核的 heap 页可以被 HOT 更新原地修改，而 `Block` 一旦写好就完全不改，查询时通过「读块 + 过滤 tombstone」实现逻辑删除。主核的 `pg_stat_user_tables.n_dead_tup` 与 `pg_stat_progress_vacuum` 能精确观察死元组数与清理进度；`Block` 只有 `meta.Stats.NumTombstones` 静态计数，没有进度视图。

**具体对照**：`Block.pendingReaders` ≈ 主核 buffer pool 的 pin count，但粒度是块级而非页级；`Block.Snapshot()` 的硬链接 ≈ 主核基础备份的段文件复用；`BlockMetaCompaction.Sources/Parents` ≈ 主核 WAL 的 LSN 血缘；`blockIndexReader` 的 `Postings` ≈ 主核的索引扫描，且同样允许「指向正在被后台 GC 的无效项」。**主核更强的一处是细粒度可见性与在线整理**：主核的 `VACUUM` 可以在线回收页内空间，无需整表重写；Prometheus 必须重写整个块才能物理删除。

对 agent 工程的启示有五条。其一，**「不可变 + 墓碑」**：agent 的对话记录删除先标记。其二，**「读者 barrier」**：关闭归档文件前等读者结束。其三，**「血缘入 meta」**：agent 归档要记录来源块与变换层级。其四，**「零拷贝快照」**：大文件备份优先硬链接。其五，**「错误带实体 ID」**：多源失败的定位要靠 ULID 式标识。
