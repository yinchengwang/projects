---
project: bleve
feature: persistence-rollback
title: 持久化与回滚：bolt 谱系作为提交点，删桶而非删数据
page_type: feature
schema_version: 2
refs:
  - path: index/scorch/rollback.go
    symbols: [RollbackPoint, RollbackPoints, Rollback, GetInternal]
  - path: index/scorch/persister.go
    symbols: [persisterLoop, persistSnapshot, removeOldBoltSnapshots, removeOldZapFiles, getProtectedSnapshots]
  - path: index/scorch/scorch.go
    symbols: [AddEligibleForRemoval, markIneligibleForRemoval, unmarkIneligibleForRemoval, eligibleForRemoval, ineligibleForRemoval]
  - path: index/scorch/snapshot_index.go
    symbols: [DecRef, AddEligibleForRemoval]
---

# 持久化与回滚：bolt 谱系作为提交点，删桶而非删数据

## 先讲个场景

一批文档写进索引，写入方已经收到成功返回；紧接着进程崩溃、磁盘上只写了一半。重启后用户最想知道的是：索引会回到哪个状态？会不会留下一批「写了一半」的文档？Bleve 的 Scorch 给出的答案不是「重放日志到提交点」，而是「从 bolt 里最新的完整快照往回试，第一个能打开的就用」。段文件在写盘过程中可能留下残片，但只要 `root.bolt` 里没有某个快照的记录，这些残片就不会被任何快照引用——它们等于不存在。

这就是 Scorch 提交点的特殊之处：**提交发生在 bolt 事务里写入快照谱系的那一刻，而不是段文件写完的那一刻**。段文件是不可变的、可以先写；把它「纳入索引」的动作，是把它的文件名、删除位图与段版本写进 bolt 的一个快照桶，再提交这个事务。崩溃窗口因此被切成两段：段文件写一半只留下无人引用的残片；bolt 事务要么整体提交、要么整体回滚，不会留下半个快照。

回滚是同一套机制的反向操作。`RollbackPoints(path)` 列出 bolt 里所有可回退的快照，`Rollback(path, to)` 把比目标更新的快照桶从 bolt 里删掉。注意它删的是**谱系记录**，不是 `.zap` 文件——段文件留在磁盘上，由后续的清理逻辑按「没有任何快照引用」的条件回收。这就是「回滚只是不引入、而不是删数据」的字面含义：我们把时间轴往回拨，靠的是让新快照失去被引用资格，而不是物理抹除字节。

## 一句话职责

把「哪些段组成索引」的提交点放进 bolt 的快照谱系：崩溃后从新往旧试出第一个完整快照，回滚时删掉比目标更新的谱系桶，段文件留给清理器按引用情况回收。

## 机制是什么

### 提交点是 bolt 记录，不是文件写入

`persistSnapshotDirect` 的顺序决定了哪些状态算「已提交」。它先开 bolt 写事务 `s.rootBolt.Begin(true)`，在事务里 `prepareBoltSnapshot` 写好快照桶（meta、段路径、删除位图、统计），再把新写的文件段通过 `s.persists` 交给引入器换根，等 `<-persist.applied` 后才 `tx.Commit()` 与 `s.rootBolt.Sync()`。也就是说， bolt 事务提交是最后一步——只有走到 `Sync()` 成功，这个快照才算在磁盘上「落地」。

若中途崩溃：`defer` 里 `err != nil` 会 `tx.Rollback()`；即便进程被强杀来不及 defer，bolt 的写事务本身是原子的——事务没提交就不产生可见的桶。段文件可能已经在磁盘上，但 bolt 里没有它的引用记录，重启时不被任何快照加载。这两种情况对读者是同一结果：索引停在上一份已提交的快照。

### 恢复是从新往旧试

`loadFromBolt` 在重启时打开 `root.bolt` 的只读事务，用 `snapshots.Cursor()` 的 `c.Last()` 从最新 epoch 往回走。每个 epoch 尝试解码 key、取快照桶、调 `loadSnapshot`。第一个成功加载的快照成为根（`foundRoot = true`），更老的快照全部 `AddEligibleForRemoval`。任何一个 epoch 失败——key 解析不了、桶缺失、版本不对、段文件打不开——都打日志、标记可清理、继续试更老的。

这个策略有两个后果。其一，坏一个快照不会让整个索引打不开，可用性高。其二，**最新一次持久化可能丢失**：如果它写坏了或没提交，恢复会退回到更早的快照。这是「可用性优先于持久性」的明确选择——要求写入不丢的应用必须用 `persistedCallback` 等机制自己确认。

### 回滚是删 bolt 桶，不是删段文件

`Rollback(path, to)` 是包级函数，不是 `Scorch` 的方法——它直接以索引目录路径为参数打开 `root.bolt`，独立于正在运行的索引。它先用只读事务从最新 epoch 往回收集 `eligibleEpochs`，直到碰到目标 `to.epoch`（`found = true`）；目标 epoch 本身保留，比它新的全部收进列表。然后开写事务，对每个比目标新的 epoch 调 `snapshots.DeleteBucket(k)`，最后 `Commit` + `Sync`。`defer` 保证成功时提交并同步，失败时回滚。

段文件一个都不删。被删的是 bolt 里「这些 epoch 曾经存在」的记录。下次重启时，`loadFromBolt` 从剩下的最新 epoch 开始加载——也就是目标 epoch。那些变成孤儿的文件由 `removeOldZapFiles` 处理。

<figure class="wiki-viz" data-viz="bleve-rollback-file-diff" data-kind="state-diff" data-title="提交成功与中途失败后的文件清单：残片段文件无人引用，等于不存在"></figure>

## 数据结构长什么样

### RollbackPoint：可回退点

`RollbackPoint` 只有两个字段：`epoch uint64`（快照版本）与 `meta map[string][]byte`（快照的 internal 键值）。`GetInternal(key)` 从 meta 里取值，让应用能读出这个回滚点携带的内部状态（例如训练完成标记）。`RollbackPoints` 按 epoch 从高到低返回列表——`for k, _ := c1.Last(); k != nil; k, _ = c1.Prev()`——最新点排在最前。注意它只收集 internal，不展开段列表；回滚点是对「哪个 epoch」的引用，不是快照的完整拷贝。

### bolt 里的谱系桶

`root.bolt` 的 `snapshots` bucket 下，每个 key 是 epoch 的 uvarint 编码，value 是一个子桶。子桶里 `meta` 存段类型/版本、writer id、时间戳；`internal` 存内部键值；每个段一个以段 id 编码为 key 的桶，存 `path`、`deleted`、`stats`。`Rollback` 删除的就是这些 epoch 子桶——一个 `DeleteBucket(k)` 就把某个快照的全部谱系抹掉，段文件不动。

### 三层清理标记

`Scorch` 用三个结构决定 `.zap` 文件能不能删：`eligibleForRemoval []uint64`（已没有读者引用的 epoch，候选可清理）、`ineligibleForRemoval map[string]bool`（暂时不能删的文件名，例如正在被合并/持久化写盘）、`copyScheduled map[string]int`（正在做在线备份的文件，计数大于零时不能删）。`removeOldZapFiles` 扫描目录，对每个 `.zap` 文件检查：文件名不在 bolt 记录里、不在 `ineligibleForRemoval` 里、`copyScheduled[fname] <= 0`，三个条件同时满足才 `os.Remove`。这三层标记把「孤儿文件」与「暂时还不能删的活跃文件」区分开。任何一层被误置都会带来后果：把活跃文件当孤儿删会破坏正在服务的快照，把孤儿文件误留则泄漏磁盘空间——所以它们全部在 `rootLock` 的保护下读写。

### eligibleForRemoval 的入口

`AddEligibleForRemoval(epoch)` 是标记入口：它在 `rootLock` 写锁下检查「当前根不是这个 epoch」后才 append，避免把正在服务的根误标。调用方主要有两个：快照的 `DecRef` 在引用归零时异步调（`go i.parent.AddEligibleForRemoval(i.epoch)`），以及 `loadFromBolt` 在恢复时把「比可用根更老」的快照 epoch 标记掉（启动时就没有读者引用它们）。`unmarkIneligibleForRemoval(filename)` 则在引入器换根、把全删段或已替换段从新根里剔除时调用，放开对该段文件的保护。

### 检查点与保留策略

`checkPoints []*snapshotMetaData` 是应用可用的回滚点列表，由 `getProtectedSnapshots` 计算。它先用 `getTimeSeriesSnapshots(numSnapshotsToKeep-1, rollbackSamplingInterval, liveSnapshots)` 挑出按时间间隔分布的历史快照，再强制保护最新快照，不足数量就补最近的。`newCheckPoints` 按时间戳从新到旧排序。`rollbackRetentionFactor` 默认 0.5，用于 `getBoundaryCheckPoint` 计算保留边界——越老的检查点占比由它控制。这套策略让「保留多少个回滚点」既能按数量也能按时间跨度配置。

### persistedCallback 与失败重试

`persistIntroduction` 之外的 `rootPersisted []chan error` 与 `persistedCallbacks []index.BatchCallback` 挂在 `Scorch` 上。`persisterLoop` 取走快照时把这两个切片一并拿走（`s.rootPersisted = nil`、`s.persistedCallbacks = nil`）。若 `persistSnapshot` 失败，回调被收进 `unpersistedCallbacks`，等下次成功持久化时前置回 `ourPersistedCallbacks` 一起调用；每个 `rootPersisted` channel 收到错误或关闭。这保证「写入方等持久化完成的回调」在失败后不会丢，而是顺延到下一次成功。

## 怎么实现的

### 第一步：写入只保证可见，持久化另走一条链

`Scorch.Batch` 在默认路径下等 `<-introduction.persisted`，但那只是等持久化器接手，不等于 bolt 已 `Sync`。真正落盘的完成通知走 `persistedCallback`。persisterLoop 独占地把新 epoch 写进 bolt；多个写入批可以共享一次持久化——这是「批写快、持久化异步」的组合。

### 第二步：持久化器挑快照并写盘

`persisterLoop` 在 `s.root.epoch > lastPersistedEpoch` 时取当前根、`AddRef`，同时取走 `rootPersisted` 与 `persistedCallbacks`。`persistSnapshot` 尝试 `persistSnapshotMaybeMerge` 或直接 `persistSnapshotDirect`。写完后，成功则调用全部回调、更新 `LastPersistedEpoch`、关闭等待者的 `notifyCh`；失败则 `fireAsyncError(NewScorchError(persister, ..., ErrPersist))`，把回调留到下次重试，`continue OUTER`。

### 第三步：崩溃窗口在哪

写盘分三个时刻：段文件写入（可残留片）、bolt 事务提交（`tx.Commit()`）、磁盘同步（`Sync()`）。段文件写一半崩溃，bolt 里没有记录，残片成孤儿。事务提交后、Sync 前掉电，理论上 bolt 可能未持久化——所以 `Sync()` 才是「提交点真正稳固」的时刻。引入器换根发生在 Commit 之前（`persistSnapshotDirect` 先投 `persists` 等 applied），换根只改内存，不影响崩溃恢复视图。

### 第四步：恢复时从新往旧试

`loadFromBolt` 的 cursor 循环从 `c.Last()` 到 `c.Prev()`，逐 epoch 调 `loadSnapshot`。第一个成功者成为根；失败者 `AddEligibleForRemoval(snapshotEpoch)` 跳过。这意味着「最后一批写入是否还在」取决于 bolt 里是否有它成功的快照记录，而不是段文件是否存在。

### 第五步：列举回滚点

`RollbackPoints(path)` 以只读方式打开 bolt，从最新 epoch 往回扫，对每个快照读 meta 里的 `fileWriterID` 建 `FileReader`，再遍历 internal 桶填进 `meta map`。每解析出一个 epoch 就 append 一个 `RollbackPoint`。坏快照跳过、日志继续；meta bucket 缺失则直接返回错误。调用方拿到列表后按 epoch 选择目标。

### 第六步：执行回滚

`Rollback(path, to)` 先收集从最新到目标的 `eligibleEpochs`，找不到目标 epoch 就报 `target epoch %d not found in bolt`；epoch 列表全空报 `no persisted epochs found in bolt`。然后开写事务，从最新往回删：目标 epoch 时直接 `return nil`（保留它及更老的），其余 `snapshots.DeleteBucket(k)`。`ErrBucketNotFound` 当作成功。最后 `defer` 提交并 `Sync()`。

### 第七步：清理孤儿段文件

`purgeOldData` 通过 `purgeRequestCh` 通知持久化器，触发 `removeOldBoltSnapshots` 与 `removeOldZapFiles`。前者从 `eligibleForRemoval` 中剔除被保护的 epoch，删掉其余 bolt 快照桶；后者扫描目录删掉无人引用的 `.zap`。回滚删除的桶对应的段文件，会在下一次清理时因为没有 bolt 记录而被删——这是「回滚不删数据，清理才删」的两阶段设计。

### 第八步：回滚后重新写入

`Rollback` 是离线 API——它直接操作 bolt 文件，不通知正在运行的 `Scorch` 实例。正确用法是先关索引、执行回滚、再重新 `Open`。重启后的 `loadFromBolt` 从目标 epoch 开始加载，根快照回到那个状态。之后新的 `Batch` 从目标 epoch 的 `nextSnapshotEpoch` 继续自增——段 id 也从磁盘上最大的 `.zap` 编号继续（`maxSegmentIDOnDisk`），不会与回滚前的文件重名。

### 第九步：回滚尝试的错误分支

`Rollback` 有三条提前返回的错误路径：目标 `RollbackPoint` 为 nil 报 `Rollback: RollbackPoint is nil`；路径为空报 `Rollback: index path is empty`；bolt 里一个 epoch 都找不到报 `Rollback: no persisted epochs found in bolt`。最常见的误用是拿一个**别的索引**的回滚点来回滚当前索引——目标 epoch 在 bolt 里根本不存在，收集循环走到头都没 `found = true`，最后报 `target epoch %d not found in bolt`。`RollbackPoint` 里只有 epoch 与 internal 的 meta，没有索引身份标识，所以这个检查全靠 epoch 是否碰得到——调用方必须自己保证回滚点来自同一个索引路径（源码注释也明确写了 `Rollback() should only be passed a RollbackPoint that came from the same store`）。删除阶段若某个 `DeleteBucket` 返回 `bolt.ErrBucketNotFound`，当作成功忽略——多次回滚到同一个点是幂等的。

<figure class="wiki-viz" data-viz="bleve-rollback-step-machine" data-kind="step-machine" data-title="回滚的五个步骤：关索引、列点、删新桶、Sync、重开续写"></figure>

## 一次操作里数据怎么变

假设 bolt 里有 epoch 8、9、10 三个快照，`.zap` 文件有 `...08.zap`、`...09.zap`、`...10.zap`。应用决定回滚到 epoch 8。`RollbackPoints` 返回 `[epoch=10, epoch=9, epoch=8]`。调用 `Rollback(path, epoch8)`：收集到 `[10, 9, 8]`，`found=true`；写事务里先删 10、再删 9，遇到 8 时 `return nil`——8 保留。bolt 里只剩 epoch 8 的谱系。此刻磁盘上三个 `.zap` 文件都还在，但 bolt 只引用 8 的段。

重新 `Open` 后，`loadFromBolt` 的 `c.Last()` 拿到 epoch 8，`loadSnapshot` 成功，根回到 epoch 8 的状态。`removeOldZapFiles` 随后清理：`...09.zap` 与 `...10.zap` 不在 bolt 记录里，删掉。若此时又写入一批，`nextSegmentID` 从 `maxSegmentIDOnDisk()+1` 继续，新段文件名不会与已删的冲突；epoch 从 9 重新自增（因为 bolt 里最新是 8）。

| 阶段 | bolt 快照 | .zap 文件 | 重启后的根 |
|---|---|---|---|
| 回滚前 | 8、9、10 | 08、09、10 | epoch 10 |
| 删桶后 | 仅 8 | 08、09、10（09/10 成孤儿） | epoch 8 |
| 清理后 | 仅 8 | 仅 08 | epoch 8 |
| 重新写入后 | 8、9（新） | 08、新段 | epoch 9（新内容） |

<figure class="wiki-viz" data-viz="bleve-rollback-timeline" data-kind="timeline-gantt" data-title="persister 写盘与引入器换根的时间轴：崩溃窗口落在段写盘与 bolt Sync 之间"></figure>

### 崩溃在段写盘阶段

段文件写了一半，bolt 事务还没提交。重启后 bolt 里没有该 epoch，`loadFromBolt` 加载上一个完整快照。半成品 `.zap` 被 `removeOldZapFiles` 当作孤儿删除。结果：这批写入完全丢失，索引回到上一提交点——没有半批文档。

### 崩溃在换根之后、Commit 之前

内存里根已换成新快照（引用 mmap 段），但 bolt 事务未提交。进程崩溃后内存状态消失，磁盘上 bolt 仍是旧谱系。重启加载旧快照。段文件可能是完整的，但因为没有 bolt 记录而被清理。结果同样是回到上一提交点。

### 崩溃在 Commit 之后、Sync 之前

bolt 事务已提交，但数据可能还在操作系统缓存里未落盘。掉电后可能丢失这次提交——这是最窄的窗口，也是 `Sync()` 存在的原因。大多数持久化实现把 Commit+Sync 视为一个不可分割的「稳固提交」，Scorch 也一样。区分这三段窗口的意义在于：崩溃恢复后索引「回到哪」完全取决于哪一段之前掉的电——段写盘阶段丢一批、换根后未提交丢一批、提交后未 Sync 才可能丢最后一批，绝不会留下半批文档进入搜索结果。

### 重试路径下的状态一致性

若某次持久化失败，`persisterLoop` 不会把 `LastPersistedEpoch` 往前推，而是把回调收进 `unpersistedCallbacks`，下一轮取到更新的根后再一起调用。这意味着回调看到的「已持久化」语义是「某个后续快照成功落盘」，而不是「我这一批恰好落盘」——一批写可能随更大的快照一起被确认。对调用方来说，这是批写合并持久化的自然结果：等回调返回时，自己那批文档一定在已落盘的快照里，但可能不是单独一次提交。

## 关键取舍

### 取舍一：bolt 谱系当提交点，换恢复简单换写入可能丢

段文件与谱系分离，让「崩溃后回到哪个状态」变成读 bolt 的一个问题，不需要重放日志。代价是没有 WAL 那样的精确提交点——最后一次持久化可能没 Sync 就丢了。对检索索引这是可接受的；对要求不丢写的系统则不够。

### 取舍二：从新往旧试，换容错换语义模糊

坏快照被跳过、试更老的，索引总能打开。代价是「已确认写入」不保证还在——回滚点之间可能丢失一段写入。应用若要精确知道哪些写入持久化了，得自己用 `persistedCallback` 确认，而不是依赖 `Batch` 返回。

### 取舍三：回滚删谱系不删数据，换回滚轻量换延后清理

`Rollback` 只删 bolt 桶，几毫秒完成，与索引大小无关。代价是磁盘空间不会立刻释放——孤儿文件要等 `purgeOldData`。这把「快速回到旧状态」与「回收空间」解耦，两者可以按各自的节奏执行。

### 取舍四：回滚做成离线 API，换简单换需停服

`Rollback(path, to)` 直接操作文件，不需要 `Scorch` 实例。好处是它能在索引损坏、无法正常 Open 时执行；代价是不能对运行中的索引热回滚——必须先关闭，否则 bolt 被两个写者同时打开会冲突。

## 边界与常见误解

**误解一：以为回滚会删除 `.zap` 文件。** 不会。`Rollback` 只删 bolt 里的快照桶；段文件由 `removeOldZapFiles` 在后续清理时按引用情况删。

**误解二：以为 `Batch` 返回就等于写入已落盘。** 不一定。它等的是引入完成与持久化接手；真正落盘的确认走 `persistedCallback`。

**误解三：以为崩溃恢复会重放日志。** 不会。它从 bolt 最新的快照往回试，第一个加载成功的成为根，不重放任何写操作。

**误解四：以为最新快照坏掉索引就打不开。** 不会。`loadFromBolt` 会跳过它继续试更老的；代价是那批写入丢失。

**误解五：以为 `RollbackPoints` 返回完整快照。** 只返回 `epoch` 与 internal 的 `meta`，是对一个 epoch 的引用，不是快照副本。

**误解六：以为可以对运行中的索引直接调用 `Rollback`。** 不建议。它是包级函数、直接开 bolt 文件，可能与运行实例的写事务冲突；正确做法是关索引、回滚、重开。

**误解七：以为回滚后重新写入会产生重复文档。** 不会。重启后段 id 从磁盘最大编号继续、epoch 从 bolt 最大 epoch 继续，新写入是新段新文档号，不与旧段混淆。

**误解八：以为 `purgeOldData` 只清 bolt。** 它同时触发 `removeOldBoltSnapshots`（删旧快照桶）与 `removeOldZapFiles`（删孤儿段文件），并受 `ineligibleForRemoval` 与 `copyScheduled` 保护。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `index/scorch/rollback.go` | `RollbackPoints` | 列举 bolt 里可回退的 epoch 与 internal 状态 |
| `index/scorch/rollback.go` | `Rollback` | 删除比目标新的快照桶，保留目标及更老的 |
| `index/scorch/persister.go` | `persisterLoop` | 取快照写盘、失败重试与清空等待者 |
| `index/scorch/persister.go` | `removeOldZapFiles` | 删除无人引用且未受保护的孤儿 `.zap` |
| `index/scorch/scorch.go` | `AddEligibleForRemoval` | 快照最后一个读者退出时标记 epoch 可清理 |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`index/scorch/rollback.go` 与 `persister.go` 的全部符号出处。
- [bbolt 事务文档](https://pkg.go.dev/go.etcd.io/bbolt)：写事务原子性、`DeleteBucket` 与 `Sync` 的语义。
- [zapx 段格式实现](https://github.com/blevesearch/zapx)：`.zap` 段文件的物理格式（不在本仓）。

## 与主核 / AI 的关系

主核（`engine/db/`）用一条横切 WAL 定义提交点：页修改先记日志，恢复时按 LSN 重放，事务要么全提交要么全不提交，写入不丢。Scorch 把提交点放进 bolt 的快照谱系：段文件先写、谱系后提交、恢复从新往旧试。后者换来的是高可用（坏一个快照还能打开）与简单恢复，代价是「最后一次写入可能丢」。这提醒我们：**「已确认写入」的语义要看提交点定义在哪里**——是日志、是元数据事务，还是仅仅内存换根。

对 agent 记忆系统的三条启示：其一，**把「哪些数据属于当前状态」记在一个原子提交点里**，比让每个文件各自携带状态更容易做崩溃恢复。其二，**回滚做成「改谱系不改数据」**能让回退极快，回收空间可以延后异步做。其三，**明确写入确认的层次**——可见、已提交、已同步是三个不同的时刻，应用层要按自己的持久性需求选在哪一层确认，而不是把「函数返回」当成「数据已落地」。
