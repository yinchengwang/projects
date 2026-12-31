---
project: bleve
feature: scorch-persist
title: 快照持久化与回滚点
page_type: feature
schema_version: 2
refs:
  - path: index/scorch/persister.go
    symbols: [persisterLoop, persistSnapshot, persistSnapshotMaybeMerge, loadFromBolt, removeOldBoltSnapshots, purgeOldData, zapFileName, prepareBoltSnapshot]
  - path: index/scorch/rollback.go
    symbols: [RollbackPoint, RollbackPoints, Rollback]
---

<figure class="wiki-viz" data-viz="bleve-c01-scorch-persist" data-kind="flow-chart" data-title="Bleve Scorch 持久化：zap 段文件 + root.bolt 快照谱系"></figure>

## 一句话职责

把内存里的段写成不可变的 .zap 文件、把「这个纪元由哪些段组成」写进 root.bolt，并按时间间隔保留若干个可回滚的历史快照、清理不再被任何快照引用的文件。

场景一：一次批写后落盘 —— 新段 .zap + root.bolt 里新增一个纪元 bucket。

场景二：重启 —— loadFromBolt 读回快照谱系，重建根快照。

场景三：回滚到某纪元 —— 删掉之后纪元的 bucket，段文件不动。

这一页讲三件事：段文件与元数据库（机制）、persistSnapshot 两条路（实现）、以及回滚与清理（取舍）。

## 先讲个场景

### 为什么是段文件加一个元数据库

.zap 段文件是自包含的倒排与存储（由 zapx 插件写）—— Scorch 不需要理解它的内部格式。而「哪些段属于哪个快照」的谱系很薄，放 bbolt 里，按纪元建 bucket。组成可回滚，段文件只读不写。

### 回滚点是什么

RollbackPoints 是一组按纪元排序的快照（RollbackPoint）。Rollback(epoch) 把之后的 bucket 删掉，让根快照回退 —— 段文件不动，只是不再被引用。

### 场景四：崩溃后重启

进程在落盘中途崩溃 —— 启动时 loadFromBolt 遍历 snapshots bucket，只看写完整的 epoch；半写的那个 .zap 不被任何 bucket 引用，purge 时会被删掉。

### 场景五：按时间点回滚

用户要回滚到 N 个快照之前：RollbackPoints 按新纪元在前的顺序给出列表，选一个 epoch 调 Rollback —— 只删 root.bolt 里比它新的 bucket。

### 场景六：大量小批写入后整理

内存里积了很多未落盘小段：persistSnapshotMaybeMerge 先在内存里合并成一个段再落一个 .zap，文件数大幅减少。

## 数据结构长什么样

Scorch 的持久化是「段文件 + 单一元数据库」的组合，而不是自描述日志：.zap 由段插件（zapx）写，内容对 Scorch 不可见；root.bolt（bbolt）里保存快照谱系。

root.bolt 结构：snapshots bucket 下按纪元建子 bucket，每个子 bucket 里三块 —— meta（段类型、段版本、文件读写器 id、写入时间戳）、internal（SetInternal 写的键值 + 累计写入字节数）、每个段一个子 bucket（段文件名、删除位图等）。

文件名 zapFileName 返回 %012x.zap（纪元十六进制零填充）—— 排序天然等于时间排序。

### root.bolt 的 bucket 结构

root.bolt 是 bbolt 的嵌套 bucket：top bucket 下的 snapshots bucket，每个纪元一个子 bucket（key 是纪元号的十六进制），里面三个子 bucket：meta、internal、以及每个段一个子 bucket。

### 每个纪元的三块内容

meta 存段类型（zap 的 key 版本）、段版本、文件读写器 id、写入时间戳；internal 存用户的 SetInternal 键值 + 累计写入字节数；每个段子 bucket 存段文件名与删除位图。

### 段文件名的规则

zapFileName(epoch) → %012x.zap：12 位十六进制零填充 —— 按字符串排序就是按时间排序。

### RollbackPoint 的定义

RollbackPoint 是 epoch + 该快照的段集合 —— RollbackPoints 把它从 bbolt 里读出来，按时间倒序（新的在前）。

### bbolt 的事务性

bbolt 是一个单写者的事务型 KV 库（B+ 树），每次 Update 是一个事务 —— root.bolt 里对快照谱系的修改是原子的。这才是「一个元数据库」的优点：谱系不会写一半。

### 元数据里的版本信息

meta 带段类型（zap 的 key）与版本（v11~v17）：打开时按版本选段插件（chooseSegmentPlugin）。

### 已落盘段的记录

PersistedSegment 之类的记录：段 id → 文件名、大小；existsOnDisk 标志。决定 purge 是否可删。

### snapshot 的回滚元数据

每个快照里持久化的还有「能否回滚」「相关段的 id」—— Rollback 时据此判断哪些 bucket 可删。

### internal bucket 的键

internal bucket 里的键是用户调 SetInternal 时给的 key（如 util.MappingInternalKey）；同时有一项记录累计写入字节数。

### 段大小在元数据里

段 bucket 里可以存文件大小、删除位图 —— 重建快照时靠它们重建 SegmentSnapshot。

### root 与 root.bolt

root 是当前快照的入口；root.bolt 是持久化的根。启动时 loadFromBolt 把后者变成前者。

### 删除位图的持久化

每个段 bucket 里存一份删除位图（roaring 序列化）—— 这份位图是段里哪些文档已删的权威副本。

### 段版本与兼容

meta 里的段版本号决定用哪个 zapx 解析器；旧版本段可以被新版本读、但新段旧版本读不了。

### 写入时间戳的用途

meta 带时间戳 —— 用于「保留最近 N 个快照」的判定与日志。

## 一次操作里数据怎么变

持久化的工作单元是一个 IndexSnapshot。persistSnapshot 有一道分岔：若 NumEventsBlocking() 小于 MemoryPressurePauseThreshold（默认 math.MaxUint64，几乎不触发），先试 persistSnapshotMaybeMerge —— 把多个未落盘的内存段先在内存里合并再落一个文件；否则或合并失败走 persistSnapshotDirect —— 逐段直落。

persisterLoop 是后台循环：收 persists 通道的请求、persistSnapshot 落盘、persistSnapshotMaybeMerge 触发合并。

loadFromBolt 启动时把 root.bolt 的快照谱系读回来。

### 一次 persistSnapshot 的落盘

persistSnapshot 的输入是 snapshot 与它的持久化状态：准备写入的段文件（prepareBoltSnapshot 生成 bucket 结构）→ 写 .zap → 写 root.bolt 的纪元 bucket → 更新内存里哪些段已落盘的标记。

### 一次 persistSnapshotMaybeMerge

当内存里积了很多未落盘的内存段、且没有阻塞事件时，先在内存里合并成一个段，再落一个文件 —— 减少文件数。失败则回退到 Direct。

### 一次 loadFromBolt

启动时遍历 snapshots bucket：每个纪元读 meta/段表 → 重建段引用（检查段文件存在）→ 建立当前根快照与可回滚点集合。

### 一次 removeOldBoltSnapshots

删除太老的 bucket（按纪元），保留最近若干个 —— 保留的个数由时间间隔决定。

### 一次 persistSnapshot 与引入的配合

persist 写完后，段引用必须在内存快照里可见；写盘与换根的先后顺序由 persister 与 introducer 协调（新段先落盘、后引入）。

### 一次内存压力时的分支

NumEventsBlocking() 是等待中的事件数 —— 太多就不做内存合并（怕拖慢）直接直落；默认阈值是 MaxUint64，几乎不走这条。

### 一次 purgeOldData

扫描所有 epoch，收集被引用的段 id 集；目录里存在但不在其中的 .zap 文件就删掉。

### 一次回滚后的释放

Rollback 后旧 epoch 的 bucket 没了 → 被它们引用但别处不引用的段变得可删 → purgeOldData 清掉。

### 一次内存压力下的直落

persistSnapshotDirect：不合并、逐段写 zap 文件 + 一个 epoch bucket。

### 一次 close 时的收尾

关闭时把尚未落盘的段写盘（flush），释放 bbolt 句柄。

### 一次 rollback 的点选

用户给一个 epoch（或最近的 rollback point）→ Rollback 遍历 snapshots bucket 删掉 epoch 更大的 bucket。

### 一次持久化失败的代价

.zap 已写但 epoch bucket 没写 → 这个段在启动时不会被引用，purge 时会被删。

## 边界与常见误解

回滚机制（rollback.go）：RollbackPoints 列举所有可回滚点（新纪元在前）；Rollback 把目标纪元之后的快照 bucket 全删掉。两者都只操作 root.bolt，不动段文件。

清理：removeOldBoltSnapshots 删太老的 bucket；purgeOldData 清理不再被任何快照引用的段文件。

判据是「是否被引用」，不是「是否太老」—— 一段文件可能被多个纪元引用。

- 回滚不动段文件

Rollback 只删 root.bolt 里目标纪元之后的 bucket；段文件是否删除由引用计数决定（被别的快照引用就保留）。

- 段文件不归 Scorch 解释

.zap 的格式归段插件（zapx）；Scorch 只记这个文件的 key 是 zap v17。所以换插件=换格式版本。

- ZAP 文件名是纪元号而非时间戳

%012x.zap 是纪元（单调递增计数），不是墙钟时间 —— 但排序与时间一致。

- rollback 只动元数据；数据文件的物理删除靠 purge。
- 一个 epoch bucket 引用的段可以被多个 epoch 共享（段的复用）。

- 版本号是「元数据的版本」，不是「数据的版本」—— 段的兼容靠段插件。

- 持久化不会做重新分析：段文件的 token 流是写入时已经生成的。
- root.bolt 损坏时，光有 .zap 文件无法重建「哪些段属于当前快照」—— 谱系是必要的。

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
