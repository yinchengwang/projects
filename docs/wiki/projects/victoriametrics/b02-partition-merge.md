---
project: victoriametrics
feature: partition-merge
title: 分区内的三段式后台合并
page_type: feature
schema_version: 1
refs:
  - path: lib/storage/partition.go
    symbols: [smallPartsMerger, bigPartsMerger, inmemoryPartsMerger, appendPartsToMerge, minMergeMultiplier, mergeParts, getPartsToMerge, mustCreateInmemoryPart]
  - path: lib/storage/merge.go
    symbols: [mergeBlockStreams, appendRows]
---
## 一句话职责

分区内部跑着三组彼此独立的后台合并器——`inmemoryPartsMerger`、`smallPartsMerger`、`bigPartsMerger`——它们各自循环「挑一批 part → 合并成一个新 part → 替换旧 part」。这套机制负责把「写入产生的大量小 part」收敛成少量大 part，并在这个过程中控制**写放大**（合并写了多少字节）与**读放大**（查询要打开多少 part）。它不管保留期（那是 `retentionWatcher`），不管索引合并（那是 `idb` 自己的 mergeset），也不管 part 内部格式（那是 `blockStreamWriter`）。

## 机制是什么

三段式不是「按大小排序后依次合并」，而是**三种不同的触发条件与并发预算**。`inmemoryPartsMerger` 在内存 part 数量或总大小超阈值时触发，合并产物可能仍在内存；`smallPartsMerger` 只碰 `smallParts`，`maxOutBytes` 取自 `pt.getMaxBigPartSize()`，即**允许合并出大 part**，脚本注释里说这是「把小块一路合并上去」；`bigPartsMerger` 只碰 `bigParts`，用同一套挑选逻辑但只在大 part 之间合并。

挑选算法在 `appendPartsToMerge(dst, src, maxPartsToMerge, maxOutBytes)`，这是整个机制里最需要精读的一段。第一步过滤：`maxInPartBytes := uint64(float64(maxOutBytes) / minMergeMultiplier)`，注释说「Filter out too big parts. This should reduce N for O(N^2) algorithm below」。第二步 `sortPartsForOptimalMerge(src)`，按大小与「反向时间戳」排序。第三步定搜索区间：`maxSrcParts := min(maxPartsToMerge, len(src))`、`minSrcParts := max((maxSrcParts+1)/2, 2)`。第四步是暴力搜索最优组合，内层有两道剪枝：`if a[0].p.size*uint64(len(a)) < a[len(a)-1].p.size { continue }`（注释：大小差异太大导致合并不平衡）、`if outSize > maxOutBytes { break }`（更大的组合无需再试）。第五步用「放大倍数」判定是否值得：`m := float64(outSize) / float64(a[len(a)-1].p.size)`；`minM := float64(maxPartsToMerge) / 2`，并夹到不低于 `minMergeMultiplier`；`if maxM < minM { return dst }`——注释说「There is no sense in merging parts with too small m, since this leads to high disk write IO」。

`minMergeMultiplier = 1.7` 的注释是整个取舍的核心陈述：「Higher value reduces write amplification (disk write IO induced by the merge), while increases the number of unmerged parts. The 1.7 is good enough for production workloads.」

**与 prometheus 的对照**：prometheus 的 `Compactor` 按**时间块边界**合并（2h → 6h → 18h…），合并单位是整块、目标是减少块数，块之间不重叠；VM 的合并按**大小**合并，part 之间的时间范围可以重叠，所以合并时必须做时间序归并（`mergeBlockStreams` 本身就是多路归并）。

## 怎么实现的

`smallPartsMerger` 的循环结构很典型：先查 `pt.s.isReadOnly.Load()` 为真就 return（只读模式停止合并），然后取 `maxOutBytes := pt.getMaxBigPartSize()`，在 `pt.partsLock` 内调 `getPartsToMerge(pt.smallParts, maxOutBytes)` 拿到一批，解锁；若返回空就 return；否则 `smallPartsConcurrencyCh <- struct{}{}` 抢并发令牌，调 `pt.mergeParts(pws, pt.stopCh, false, false)`，释放令牌；`err == nil` 就 `continue` 继续找下一批，`errors.Is(err, errForciblyStopped)` 就 return，其他错误直接 `logger.Panicf("FATAL: unrecoverable error when merging small parts at %q: %s", ...)`。这种「成功就继续、被停止就退出、其他一律 panic」的三分支是 VM 后台 worker 的统一写法。

`mergeParts` 的职责是「建立输出 part、并发跑归并、原子替换」。它先在 `partsLock` 内把待合并的 part 标上 `isInMerge`（`assertIsInMerge` / 清理时 `pw.isInMerge = false`，见 `removeParts`），避免同一批 part 被两个合并器同时选中。真正的字节搬运交给 `lib/storage/merge.go` 的 `mergeBlockStreams`，它由 `appendRows` 之外的路径驱动：打开每个输入 part 的 `blockStreamReader`，用堆做多路归并，输出到 `blockStreamWriter`，每写满一块就 `WriteExternalBlock` 并累加 `rowsMerged`。`mustCreateInmemoryPart` 则负责另一条路——把 `rawRow` 批次转成内存 part，并在 `mp.ph.MinTimestamp > mp.ph.MaxTimestamp`、早于/晚于分区边界时 panic，是分区时间约束的最后一道断言。

合并完成后要处理「旧 part 何时可删」：`removeParts` 在锁内清 `isInMerge`、递减引用计数，`removeStaleParts` 与 `startStalePartsRemover` 负责异步清理磁盘上被替换掉的目录。`getPartsForOptimalMerge` 被 `mergeInmemoryPartsToFiles` 用来把一批内存 part 切成若干可并行的小组。

## 关键取舍

**源码事实：** `lib/storage/partition.go` 的 `minMergeMultiplier = 1.7` 注释原文「Higher value reduces write amplification (disk write IO induced by the merge), while increases the number of unmerged parts. The 1.7 is good enough for production workloads.」；`appendPartsToMerge` 内有 `if a[0].p.size*uint64(len(a)) < a[len(a)-1].p.size` 的平衡剪枝与 `m := float64(outSize) / float64(a[len(a)-1].p.size)` 的放大倍数判定，注释「There is no sense in merging parts with too small m」。`smallPartsMerger` / `bigPartsMerger` / `inmemoryPartsMerger` 都以 `pt.s.isReadOnly.Load()` 作为停止条件，并把非 `errForciblyStopped` 的错误 `logger.Panicf`。`mergeParts` 通过 `isInMerge` 标记 + `assertIsInMerge` 防止同一 part 被两个合并器同时选中。`lib/storage/merge.go` 的 `mergeBlockStreams` / `appendRows` 承担实际的块流归并。

**架构推论：** 其一，**「按大小合并」而非「按时间合并」**，使 VM 能容忍 part 时间范围重叠，从而不需要「等时间窗口关闭」才能合并，写入更平滑。其二，**放大倍数阈值**是把「合并一次值不值」量化的关键，`minMergeMultiplier` 与 `maxM` 的比较就是「新 part 至少要比最大的输入大 1.7 倍」才动手。其三，**三层各自独立循环**，让不同规模的 part 走不同的并发预算，避免大合并阻塞小合并。其四，**`isInMerge` 标记**解决了「同一 part 被多方争抢」这个在并发合并里最容易出错的地方。其五，**后台 worker 对未知错误 panic**，说明 VM 认为合并失败不可恢复——宁可快速失败也不带病继续写。

**而有一处主核明显更强：** 主核 `engine/db/` 的 B+ 树没有「合并」这件事——页内空闲空间靠 `VACUUM`/页分裂回收，删除后的空间可以原地复用，写放大是**常数级**而非「每次合并重写整份数据」。VM 的每次 part 合并都把输入全部重写一遍，长期运行的写放大是 O(log N) 级别。主核在写放大这一点上结构性更强。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/storage/partition.go` | `inmemoryPartsMerger` | 内存 part 合并循环 |
| `lib/storage/partition.go` | `smallPartsMerger` | 小文件 part 合并循环 |
| `lib/storage/partition.go` | `bigPartsMerger` | 大文件 part 合并循环 |
| `lib/storage/partition.go` | `appendPartsToMerge` | 组合选择 + 放大倍数判定 |
| `lib/storage/partition.go` | `minMergeMultiplier` | 1.7 倍的下限常量 |
| `lib/storage/partition.go` | `getPartsToMerge` | 锁内取候选快照 |
| `lib/storage/partition.go` | `mergeParts` / `mustCreateInmemoryPart` | 合并执行与内存 part 构造 |
| `lib/storage/merge.go` | `mergeBlockStreams` / `appendRows` | 块流多路归并 |

## 参考

- [VictoriaMetrics 源码：lib/storage/partition.go](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/lib/storage/partition.go)
- [VictoriaMetrics 源码：lib/storage/merge.go](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/lib/storage/merge.go)
- [VictoriaMetrics 合并与写放大讨论](https://docs.victoriametrics.com/victoriametrics/single-server-victoriametrics/)

## 与主核 / AI 的关系

主核 `engine/db/` 没有「后台合并」这个机制，对应的工作由 `VACUUM` 与页内空闲空间管理分担；VM 把「数据整理」做成了常驻后台服务。主核的 `storage/heap.c` 用 `pd_lower/pd_upper` 之间的空隙容纳新行，删掉的行留下死元组等 vacuum 回收；VM 的 part 一旦写出就完全不可变，任何「整理」都等于「重写」。

**具体对照**：`appendPartsToMerge` 的组合选择 ≈ 主核 autovacuum 的「哪些表值得 vacuum」判定，两者都在权衡「做这件事的收益 vs 全量重写的代价」；`isInMerge` 标记 ≈ 主核的页级 `BM_IO_IN_PROGRESS` 标志，都是防止同一对象被两个后台动作同时处理；`smallPartsConcurrencyCh` / `bigPartsConcurrencyCh` ≈ 主核 `max_parallel_maintenance_workers`，都是给后台任务划并发配额；`errForciblyStopped` 的优雅退出 ≈ 主核 `ProcSignal` 里 `PROCSIG_CATCHUP_INTERRUPT` 式的「收到停止就停」。**主核更强的一处**是空间复用：主核删行后空间可被新行复用，VM 的 part 只能整份重写。

对 agent 工程直接的启示有五条。其一，**「合并要有'值不值'的量化判据」**：像 `minMergeMultiplier` 那样定一个放大倍数下限，而不是「能合就合」。其二，**「标脏防重入」**：任何后台整理动作开始前先给对象打标记，避免两个 worker 撞同一份数据。其三，**「后台任务分级并发」**：小任务与大任务用不同的并发令牌，防止大合并饿死小合并。其四，**「不可恢复错误立刻失败」**：整理逻辑出错继续跑只会污染数据。其五，**「合并产物要能追溯」**：旧 part 待删目录与引用计数让「谁还在读旧数据」可查。
