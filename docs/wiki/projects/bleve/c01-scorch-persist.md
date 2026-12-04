---
project: bleve
feature: scorch-persist
title: 快照持久化与回滚点
page_type: feature
schema_version: 1
refs:
  - path: index/scorch/persister.go
    symbols: [persisterLoop, persistSnapshot, persistSnapshotMaybeMerge, loadFromBolt, removeOldBoltSnapshots, purgeOldData, zapFileName, prepareBoltSnapshot]
  - path: index/scorch/rollback.go
    symbols: [RollbackPoint, RollbackPoints, Rollback]
---
## 一句话职责

把内存里的段写成不可变的 `.zap` 文件、把「这个纪元由哪些段组成」写进 root.bolt，并按时间间隔保留若干个可回滚的历史快照、清理不再被任何快照引用的文件。

## 机制是什么

Scorch 的持久化是「**段文件 + 单一元数据库**」的组合，而不是一个自描述的日志。`.zap` 文件由段插件（zapx）负责写，内容对 Scorch 不可见；`root.bolt`（bbolt）里保存的是**快照谱系**：一个 `snapshots` bucket 下按「纪元」建子 bucket，每个子 bucket 里再分三块——`meta`（段类型、段版本、文件读写器 id、写入时间戳）、`internal`（用户通过 `SetInternal` 写的键值 + 累计写入字节数）、以及每个段一个子 bucket（段文件名、删除位图等）。也就是说**「索引由哪些段构成」这件事本身是可回滚的**，而不是只有一个当前状态。

文件名是纪元的十六进制零填充：`zapFileName` 返回 `%012x.zap`。这让文件排序天然等于时间排序，也让「哪些文件是老的」可以从文件名直接判断。

持久化的工作单元是一个 `IndexSnapshot`。`persistSnapshot` 有一道分岔：若当前阻塞事件数 `NumEventsBlocking()` 小于 `MemoryPressurePauseThreshold`（默认 `math.MaxUint64`，即几乎不触发），先试 `persistSnapshotMaybeMerge`——把多个未落盘的内存段**先在内存里合并再落一个文件**，从而减少文件数；否则或合并失败就走 `persistSnapshotDirect`——逐段直落。

回滚机制由 `rollback.go` 提供：`RollbackPoints` 列举所有可回滚点（新纪元在前），`Rollback` 把目标纪元之后的快照 bucket 全删掉。两者都只操作 root.bolt，不动段文件。

还有两组状态必须一起讲。其一是**删除禁令**：`ineligibleForRemoval` 是一个文件名集合，合并刚生成的新文件、在线拷贝正在读的段文件都必须先 `markIneligibleForRemoval` 登记，用完再 `unmarkIneligibleForRemoval` 解除；`copyScheduled` 更细，它是一个「文件名 → 拷贝排期计数」的 map，计数非零期间该文件不会被清理。这两层构成了「引用保护」——不是靠操作系统的文件句柄，而是靠进程内的名字登记。

其二是**检查点**：`checkPoints []*snapshotMetaData` 在每个保留快照上都留一个时间戳记录，`loadFromBolt` 结束时用 `rootBoltSnapshotMetaData` 重新初始化它。之所以需要这层，是因为「保留哪些历史快照」这个决策必须基于**时间轴**而不是「最近 N 次落盘」——写密集时最近 N 次可能只覆盖几秒钟。

## 怎么实现的

`persisterLoop` 是一个与 introducer、merger 对称的事件循环：`select` 三个来源（`closeCh`、`persisterNotifier` 收 `epochWatcher`、`purgeRequestCh` 触发清理），进主体前先调 `pausePersisterForMergerCatchUp`——若 merger 落后太多（磁盘文件数超过 `PersisterNapUnderNumFiles`），persister 会**主动睡 `PersisterNapTimeMSec` 让合并追上**，代码注释说明这是为了「让 introducer–persister–merger 三角保持松散同步」以得到更健康的索引。随后取当前根快照，若有未持久化的变化就落盘，落完 `notifyMergeWatchers` 关掉所有 `epoch <= 已落盘纪元` 的 watcher 通道。

`persistSnapshotDirect` 的顺序严格：开 bolt 写事务 → `prepareBoltSnapshot`（在事务里建好快照 bucket 并把每个内存段写成文件）→ 若有新段路径就逐个 `segPlugin.OpenUsing` 打开 → 构造 `persistIntroduction` 送进 `s.persists` 通道并**阻塞等 `applied` 关闭**（让 introducer 把内存段替换成文件段）→ `tx.Commit()` → `rootBolt.Sync()` → 在 `rootLock` 下把刚落盘的源文件名从 `ineligibleForRemoval` 里删掉。注意 `Sync()` 放在 commit 之后，这是「先写日志再刷盘」的正确顺序。

`prepareBoltSnapshot` 处理的是元数据细节：段类型与段版本分别存进 `meta` bucket（版本用 4 字节大端）；`BoltMetaDataFileWriterIDKey` 存文件读写器标识——如果配置了加密或压缩类的文件读写器，标识会被记录下来，打开时用同一个 reader 解码；时间戳用 `MarshalText` 存，注释说明「存时间戳是为了按时间而不是按连续纪元来选择保留哪些快照」；`internal` 里的键值逐条写入；还额外写一个 `TotBytesWrittenKey` 累计写入字节数。

`loadFromBolt` 是持久化的逆过程，也是「崩溃恢复」的全部逻辑。它倒序遍历 snapshots bucket（`c.Last()` 再 `Prev()`），**第一个能成功加载的快照就是当前根**，其后所有更老的纪元统统 `AddEligibleForRemoval`。加载成功时设 `nextSnapshotEpoch = 该纪元 + 1`、`nextSegmentID = 磁盘上最大段号 + 1`。这个「从新往旧试，第一个成功即用」的策略把「磁盘上留了一个半写快照」这类损坏降到「退回到上一个快照」，而不是整库打不开。最后读一次全部快照元数据初始化 `checkPoints`。

`purgeOldData` 有前置事件钩子 `EventKindPurgerCheck`（返回 false 就不清理，便于外部在备份进行中阻止 GC），然后 `removeOldData` 做两件事：`removeOldBoltSnapshots` 与 `removeOldZapFiles`。前者先取存活快照列表，用 `getProtectedSnapshots` 算出要保留的纪元集合——它调 `getTimeSeriesSnapshots(numSnapshotsToKeep-1, rollbackSamplingInterval, liveSnapshots)` 在时间轴上按间隔采样，**并且无条件保留最新那个**（注释解释：不保留最新会误删 bolt 条目、还会和 purger 打架）——把 `eligibleForRemoval` 里不在保护集的纪元删掉 bucket。后者扫目录，把所有不在根 bolt 里的 `.zap` 文件删掉。

`ineligibleForRemoval` 是「删除禁令」：合并生成新文件、在线拷贝读段文件时都要先 `markIneligibleForRemoval`，写完或拷完才 `unmark`。`copyScheduled` 另有一份引用计数，专供在线备份。

## 关键取舍

**源码事实：** `zapFileName` 用 `%012x` 把纪元格式化成文件名，所以段文件名 = 生成它的纪元号。**源码事实：** `prepareBoltSnapshot` 把写入时间戳写进每个快照的 meta bucket，`getTimeSeriesSnapshots` 用它在时间轴上等间隔采样保留点。**源码事实：** `getProtectedSnapshots` 里有一句注释明确说明「必须始终保留最新快照，否则会误删 bolt 条目并被 purger 清理」。**源码事实：** `loadFromBolt` 对每个加载失败的快照只 `log.Printf` 一句然后 `AddEligibleForRemoval`，不让单个坏快照阻断打开。**源码事实：** `persistSnapshotDirect` 里 `tx.Commit()` 与 `rootBolt.Sync()` 是两次独立调用，且都在与 introducer 同步之后。**源码事实：** `purgeOldData` 的前置事件可以让外部完全阻止本次清理。

**架构推论：** 「元数据在 bolt、数据在独立文件」的分工让段文件成为纯不可变对象，可以被 mmap、可以被复制、可以被多进程只读；代价是「文件与 bolt 的一致性」必须靠 GC 兜底，而不是靠事务。

**架构推论：** 按时间采样保留回滚点，而不是保留最近 N 个纪元，是为了让回滚窗口的**时长**可预期（例如「总能回滚到 1 小时前的某个点」），而不是在写密集时窗口塌缩成几秒。

**架构推论：** 「从新往旧试」的恢复策略把可用性放在完整性之前：宁可用旧快照启动，也不要因为一个坏快照就拒绝服务；代价是需要额外的孤儿文件清理来兜住不一致。

**架构推论：** persister 主动 nap 让 merger 追赶，是一个反直觉但有明确注释支撑的调度决策：文件数暴涨会拖慢合并并耗尽文件句柄，短暂的写延迟比长期的不健康更划算。

**而有一处主核明显更强：WAL 与原子提交。** 主核 `engine/db/` 的 WAL 保证「日志落盘即事务已提交」，页刷盘前断言 WAL 已落盘，崩溃后按 LSN 重放；Scorch 没有预写日志——它只有「快照谱系」，一次落盘是「写一批文件 + 一次 bolt 提交」，中途崩溃会留下孤儿 `.zap`（靠 GC 清）与半写快照（靠回退跳），没有任何重放机制，因此**已确认的写入可能丢失（退回到上一个快照）**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `index/scorch/persister.go` | `persisterLoop` | 落盘协程：nap 让合并追赶 → 落盘 → 通知 watcher → 处理清理请求 |
| `index/scorch/persister.go` | `persistSnapshot` | 分岔：内存压力低就先内存合并再落，否则直落 |
| `index/scorch/persister.go` | `persistSnapshotMaybeMerge` | 把多个未落盘内存段合并后落一个文件，减少文件数 |
| `index/scorch/persister.go` | `prepareBoltSnapshot` | 在 bolt 事务里写段类型/版本/时间戳/internal/每段 bucket |
| `index/scorch/persister.go` | `loadFromBolt` | 恢复：倒序试快照，第一个成功即当前根，其余标可删 |
| `index/scorch/persister.go` | `removeOldBoltSnapshots` | 按保护集删除老快照 bucket |
| `index/scorch/persister.go` | `purgeOldData` | 带外部事件钩子的清理入口 |
| `index/scorch/persister.go` | `zapFileName` | `%012x` 把纪元变成段文件名 |
| `index/scorch/rollback.go` | `RollbackPoints` | 列举可回滚点，新纪元在前 |
| `index/scorch/rollback.go` | `RollbackPoint` | 一个回滚点：纪元 + 内部键值快照 |
| `index/scorch/rollback.go` | `Rollback` | 删掉目标纪元之后的所有快照 bucket |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)
- [bbolt 事务模型](https://github.com/etcd-io/bbolt)
- [Bleve 文档：索引路径结构](https://blevesearch.com/docs/Index-Mapping/)
- [zapx 段格式](https://github.com/blevesearch/zapx)

## 与主核 / AI 的关系

主核 `engine/db/` 用 WAL 保证「提交即持久」，Scorch 用快照谱系保证「能退回到某个自洽状态」。这两种语义在 agent 的场景里对应两件不同的事：一件是「写进去别丢」，另一件是「搞坏了能回滚」。

**其一，先想清楚是「不丢」还是「能退」。** Scorch 的崩溃恢复会把状态退回到上一个成功加载的快照，已确认的写入丢失是**设计内**的。agent 的记忆写入如果要求不丢，就必须自己做预写日志；如果只要求「最终一致、可回滚」，快照谱系足够。

**其二，文件名承载语义。** `%012x.zap` 让文件名即纪元、排序即时间序，孤儿文件清理、断点续拷、按时间查找全都省事。**凡是落盘产物，都应让文件名自带「什么时候、什么东西」**，别只在数据库里记。

**其三，用时间采样而不是计数采样。** 「保留最近 5 个快照」在写密集时会退化成几秒的窗口；按时间间隔采样才能给出确定的时间跨度保证。**agent 的记忆快照、上下文检查点同理：按时间保留，别按次数。**

**其四，必须无条件保护最新点。** 注释里那句「不保留最新快照会误删 bolt 条目」是一条踩过坑的记录。**任何保留策略都要有一条无条件兜底规则**，并且写下来。

**其五，GC 要有外部闸门。** `EventKindPurgerCheck` 让备份/拷贝期间可以拒绝清理。**删除类操作必须能被外部暂时禁用**，否则一定会在「正在读取老文件」时被清理掉。
