---
project: weaviate
feature: memtable-buffer-flush
title: Memtable 内存表：写入缓冲、尺寸账本与刷盘阈值
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/lsmkv/memtable.go
    symbols: [Memtable, memtable, put, setTombstone, Size, ActiveDuration, DirtyDuration, updateDirtyAt, netCount, writeWAL, incWriterCount, decWriterCount, commitlogSize]
  - path: adapters/repos/db/lsmkv/bucket.go
    symbols: [Bucket, FlushAfterDirtyDefault, flushAndSwitchIfThresholdsMet, shouldReuseWAL, memtableResizer, memtableThreshold, walThreshold, flushDirtyAfter, getActiveMemtableForWrite]
  - path: adapters/repos/db/lsmkv/memtable_flush.go
    symbols: [flush, flushWAL, writeSegmentTo, flushDataReplace, WriteIndexes, WriteChecksum]
  - path: adapters/repos/db/lsmkv/memtable_size_advisor.go
    symbols: [memtableSizeAdvisor, Initial, NextTarget, reasonableMemtableDefault]
  - path: adapters/repos/db/lsmkv/commitlogger.go
    symbols: [memtableCommitLogger, CommitTypeReplace]
  - path: adapters/repos/db/lsmkv/binary_search_tree.go
    symbols: [binarySearchTree, insert, setTombstone]
---

# Memtable 内存表：写入缓冲、尺寸账本与刷盘阈值

## 先讲个场景

你正在给一个高写入的 Collection 排查磁盘写放大。监控上有一个反直觉的现象：客户端每秒写进同一个分片的几千条对象，磁盘上的段文件数量却几乎不增长，`fsync` 的次数远低于写入次数。把写入速率突然调低再等一分钟，段文件才一个接一个冒出来。你打开 `lsmkv` 的实现，发现写对象时根本没有往 `.db` 文件里追加——对象只进了一棵内存里的红黑树，外加一条写进 `.wal` 的记录。

这引出三个必须回答的问题。第一，内存里这棵树到底攒了什么，它的「大小」是按字节算还是按条数算——因为刷盘阈值是拿这个大小去比的。第二，什么条件会触发整棵树刷成一个段？源码里不止一个阈值：memtable 大小、WAL 大小、距离第一次写入的时间，三者是什么关系，谁先满足谁说了算？第三，刷盘时写线程还在往里灌数据怎么办——凭什么保证刷出去的段是某个时刻的一致快照，不丢也不重复？

答案都在 `adapters/repos/db/lsmkv/memtable.go` 与 `bucket.go` 的阈值回调里。`Memtable` 不是「一个缓冲区」这么简单：它是`size` 字节账本、`netCountAdditions` 净增计数、`dirtyAt`/`createdAt` 双时钟、`writerCount` 写者计数、`size` 驱动的平衡二叉树与一个 commitlog 的组合体。这一页把它从一次 `put` 的写入一路拆到阈值触发、切表、刷段，讲清楚「攒着批量刷」到底省了什么、又付出了什么代价。

<figure class="wiki-viz" data-viz="weaviate-memtable-collection-state" data-kind="collection-state" data-title="内存表此刻攒着的键值集合、size 字节账本与写者计数状态"></figure>

## 一句话职责

`Memtable` 是 LSM 桶在磁盘段之前的可写缓冲：每条写入（由 `put`/`setTombstone` 等）先把节点写进 commitlog 再插入内存树，并同步累加 `size`、推进 `netCountAdditions`、打上 `dirtyAt`；`Bucket` 的周期回调 `flushAndSwitchIfThresholdsMet` 用 `Size()`、`commitlogSize()`、`DirtyDuration()` 三个量与 `memtableThreshold`/`walThreshold`/`flushDirtyAfter` 比较，任一超限就 `FlushAndSwitch`，靠 `writerCount` 等到写者归零后把整张表刷成不可变段，从而把逐条随机写换成一次整表顺序写。

## 机制是什么

### 一个桶两层内存表：active 与 flushing

`Bucket` 同时持有 `active` 与 `flushing` 两张 memtable。正常写入只落到 `active`；刷盘开始时 `atomicallySwitchMemtable` 把 `active` 和 `flushing` 互换指针、新建一张空 `active`，让新写入继续进新表，老的 `flushing` 在后台等写者归零后刷成段。读路径要同时查 active、flushing 与磁盘段组，才能看到「刚写进内存还没落段」的最新数据。这个两层设计是「写不阻塞」的关键：切换只是一次指针交换，耗时最长的 IO 发生在已经不再接收新写的 flushing 表上。

`memtableNames = [2]string{"active_memtable", "flushing_memtable"}` 这个数组用于指标与错误消息，点明了 memtable 在桶里就这两种角色。空表也不是没有成本：`newMemtable` 会创建一张带空树、空 commitlog 的表，但 commitlog 是 `lazyCommitLogger`，第一次真正写入才创建 `.wal` 文件，省掉「创建了却不写」的桶的一次文件创建系统调用。

### `size` 是增量账本，不是逐条重算

`Memtable.size` 字段是 `uint64`，`Size()` 在 `RLock` 下直接返回它——一次读就是一次原子级别的字段读取，不遍历树。它的更新发生在写方法里：`put` 用 `m.size += uint64(netAdditions)`，其中 `netAdditions` 来自 `binarySearchTree.insert` 的返回值——新键是净增（键长 + 值长 + 二级键），覆盖已有键只计入差值；`setTombstone` 用 `m.size += uint64(len(key)) + 1`，注释写明「1 byte for tombstone」。

这套增量账本的语义要记牢：`size` 近似「这张表相对下层 LSM 树新增的字节数」，不是「这张表的堆内存占用」。同一个键反复覆盖，账本只记净值；这条消息把 `Size()` 与刷盘阈值绑在一起——阈值比的是这个字节数，不是条目数，也不是真实 RSS。注释还专门区分 `netCountAdditions`（近似净存活键数，只在 Replace 策略有意义）与 `size`（字节）：前者更新时看 `wasLive`，覆盖一个曾存在的键不增加净计数，删除一个从未写过的键会让净计数变负。

### 双时钟：`createdAt` 与 `dirtyAt`

刷盘阈值里有一条「距离第一次写入多久」的时间线，靠两个时间字段支撑。`createdAt` 在 `newMemtable` 时设定，`ActiveDuration()` 返回 `time.Since(m.createdAt)`——这张表从创建到现在活了多久。`dirtyAt` 由 `updateDirtyAt()` 维护：只有第一次写时（ `dirtyAt.IsZero()` ）才置为当前时间，之后再写不更新时间；`DirtyDuration()` 返回 `time.Since(dirtyAt)`，干净表返回 0。

这个区分很关键：`flushAndSwitchIfThresholdsMet` 拿 `DirtyDuration()` 和 `flushDirtyAfter`（默认 `FlushAfterDirtyDefault = 60 * time.Second`）比，判的是「有未刷写入已经待了多久」，不是「这张表存在了多久」。一张创建了十分钟但从未写入的表，`DirtyDuration()` 是 0，永远不会因超时被刷。反过来，一张写了一条后一直没刷的表，60 秒后即使 `size` 远没到阈值也会被强制刷——这条兜底保证低写入量的分片里数据不会无限期只存在内存和 WAL 里。

### 三个阈值取或：谁先满足谁触发

`flushAndSwitchIfThresholdsMet` 是注册到周期回调里的刷盘判定函数。它在 `flushLock.RLock` 下读三个量并算三个布尔：

- `memtableTooLarge := b.active.Size() >= b.memtableThreshold`——内存表字节账本超限；
- `walTooLarge := uint64(commitLogSize) >= b.walThreshold`——WAL 字节数超限；
- `dirtyTooLong := b.active.DirtyDuration() >= b.flushDirtyAfter`——脏表待太久。

`shouldSwitch := memtableTooLarge || walTooLarge || dirtyTooLong`——三选一，任一成立就刷。默认值很有信息量：`defaultMemTableThreshold = 10 * 1024 * 1024`（10 MiB），`defaultWalThreshold = 1 GiB`，`FlushAfterDirtyDefault = 60s`。也就是说在默认配置下，真正主导刷盘频率的是 memtable 的 10 MiB，WAL 的 1 GiB 几乎是兜底（很少先到），时间阈值照顾低写入场景。这纠正了一个常见误解：「WAL 满了才刷」——WAL 阈值是三选一里最晚触发的那个。

还有两道前置分支。其一，若 `shouldSwitch` 成立但桶处于只读状态，`isReadOnly()` 为真，回调直接返回 false 不刷，并用 `haltedFlushTimer` 做限频告警——源码注释解释：分片进入不可变状态时桶应暂缓刷盘。其二，若 `shouldReuseWAL()` 为真（ `commitlogSize() <= minWalThreshold` ），回调不刷盘，只调 `getAndUpdateWritesSinceLastSync` 更新「自上次 fsync 后是否有写」的标志，让周期管理器知道还有活儿——这是 WAL 复用优化的入口，WAL 很小时不急着切表刷段。

### 刷盘阈值本身可以自适应

`memtableThreshold` 不是常量：桶可选地持有一个 `memtableResizer`（内部是 `memtableSizeAdvisor`）。`Initial()` 在没有配置时返回 `reasonableMemtableDefault = 10 * 1024 * 1024`。每次刷盘后，`flushAndSwitchIfThresholdsMet` 调 `NextTarget(previousTarget, cycleLength)`，其中 `cycleLength` 是刚被切走的 active 的 `ActiveDuration()`：如果两次刷盘间隔短于 `minDuration`，说明写得猛，阈值按 `stepSize` 增大（上限 `maxSize`）；间隔长于 `maxDuration`，说明写得轻，阈值按 `stepSize` 缩小（下限 `initial`）；落在中间则不变。这条自适应让高吞吐分片用更大的 memtable 摊薄刷盘次数，低吞吐分片用更小的 memtable 降低数据丢失窗口——阈值是「按观测到的刷盘节奏动态调整」的，不是写死在配置里的单一数字。

### 写者计数：刷盘与写入之间的桥

`writerCount atomic.Int64` 只跟踪写者，不跟踪读者。注释写明：读者靠一致性视图固定成员关系，不需要引用计数；写者必须计数，否则刷盘可能和正在进行的写撞车。路径是 `getActiveMemtableForWrite` 在 `flushLock.RLock` 下拿到 active 后调 `incWriterCount()`，随即释放 `flushLock`，写结束 `defer decWriterCount()`。刷盘侧 `waitForZeroWriters(b.flushing)` 等到老表写者归零才刷——因为切换后新写都去了新 active，老表的写者只会减少不会增加，等待必然终止。这把「写期间不刷」的约束从「持有整段锁」降级成「一个原子计数器 + 等待」，让写路径不必全程占着 `flushLock`。

<figure class="wiki-viz" data-viz="weaviate-memtable-write-flush-machine" data-kind="step-machine" data-title="一次写入进入内存表、攒到阈值触发切表与刷盘的推进过程"></figure>

## 数据结构长什么样

### `Memtable` 的字段分组

`Memtable` 结构体字段众多，可以分成六组来理解：

| 组 | 关键字段 | 作用 |
|---|---|---|
| 内存树 | `key`、`keyMulti`、`keyMap`、`keyInverted`、`primaryIndex`、`roaringSet`、`roaringSetRange` | 按策略存放键值；Replace 用 `binarySearchTree` |
| 账本 | `size`、`netCountAdditions`、`writesSinceLastSync` | 字节与净增计数、同步标志 |
| 时间 | `createdAt`、`dirtyAt` | `ActiveDuration()` 与 `DirtyDuration()` 的来源 |
| 并发 | 内嵌 `sync.RWMutex`、`writerCount`、`invMu` | 树读写锁、写者计数、倒排墓碑独立锁 |
| WAL | `commitlog`、`path`、`strategy` | 预写日志接口与策略 |
| 派生 | `averagePropLength`、`propLengthCount`、`tombstones` 等 | 倒排/BM25 特有的元数据 |

一把内嵌 `sync.RWMutex` 保护整棵树与账本字段；`invMu` 是倒排策略专用的独立锁，让 `SetTombstone` 不必和读 `getMap` 争同一把树锁。`tombstonesSnapshot` 是一个 `atomic.Pointer[sroar.Bitmap]`，发布后只读共享，读快路径一次原子加载，不碰 RWMutex——这些细节说明「内存表」内部已经按访问模式做了精细的锁拆分，不是一把大锁盖全表。

### `memtable` 接口的方法族

`memtable` 是一个接口，写方法覆盖所有策略：`put`（Replace 单值）、`setTombstone`/`setTombstoneWith`（带删除时间）、`append`（集合）、`appendMapSorted`（映射）、`appendInverted`（倒排）、`roaringSetAddOne`/`roaringSetAddList`/`roaringSetAddBitmap`（位图）、`roaringSetRangeAdd`（范围位图）。读方法有 `get`、`getCollection`、`getMap`、`getInverted`、`roaringSetGet` 等。生命周期方法有 `Size()`、`Path()`、`ActiveDuration()`、`DirtyDuration()`、`updateDirtyAt()`、`writeWAL()`、`flush()`、`flushAfterFailedFlush()`、`commitlogSize()`、`incWriterCount()`/`decWriterCount()`。

这一页聚焦 Replace 策略的 `put`/`setTombstone`——它们是字节账本 `size` 的两个主要写入点。其他策略方法各有自己的账本口径（例如 `roaringSetAdjustMeta` 修正位图元数据），但共享同一套阈值与切表机制。

### `segmentReplaceNode`：写进 WAL 与写进树的同一个节点

```go
node := segmentReplaceNode{
    primaryKey:          key,
    value:               value,
    secondaryIndexCount: m.secondaryIndices,
    secondaryKeys:       secondaryKeys,
    tombstone:           false,
}
```

这个节点先被序列化进 commitlog（`m.commitlog.put(node)`），再按主键插入红黑树（`m.key.insert`）。墓碑版 `setTombstone` 构造的节点 `value: nil`、`tombstone: true`，`setTombstoneWith` 则把带时间戳的 `tombstonedValue` 塞进 `value` 字段。同一个节点形态贯穿内存树、WAL 与刷出的段文件——WAL 重放时能按同一格式解析回来，段文件里也是一节点一记录的排布。这是「一次构造、三处复用」的关键结构。

### 一棵平衡二叉树，不是哈希表

`binarySearchTree` 用 `insert`/`get`/`setTombstone` 支持按主键定位与二级键反查，返回值带 `(netAdditions, previousKeys, wasLive)` 供账本更新。用树而非哈希的原因在刷盘侧：树能按 key 有序展开（`flattenInOrder`），刷出的段天然按键排序，稀疏索引与归并合并都依赖这个顺序；哈希则要在刷盘时额外排序。代价是单次插入 `O(log n)` 而非 `O(1)`——对 10 MiB 量级的 memtable 这是可接受的。

### 阈值配置的落点

| 量 | 字段 | 默认 | 可配 |
|---|---|---|---|
| memtable 大小 | `memtableThreshold` | `reasonableMemtableDefault` = 10 MiB | 可由 `memtableResizer` 自适应；`WithMemtableThreshold` 覆盖 |
| WAL 大小 | `walThreshold` | 1 GiB | `WithWalThreshold` 覆盖 |
| 脏表时长 | `flushDirtyAfter` | `FlushAfterDirtyDefault` = 60s | `WithDirtyThreshold` 覆盖 |
| WAL 复用下限 | `minWalThreshold` | 来自 `DefaultPersistenceMaxReuseWalSize` | `WithMinWalThreshold` 覆盖 |

四者分工明确：前三个决定「何时切表刷盘」，第四个决定「刷盘前是否先尝试复用 WAL 而不刷」。这张表把「阈值」这个词拆开——它不是单一开关，而是一组不同量纲的判据。

## 怎么实现的

### 第一步：写入的前半程——拿 active 并登记写者

`Bucket.Put` 记完指标后调 `getActiveMemtableForWrite`。后者先 `readOnlyErr()` 拒绝只读桶，再 `flushLock.RLock()` 拿到当前 `active`，`active.incWriterCount()` 让 `writerCount` 加一，随即释放 `flushLock`，返回 active。`defer active.decWriterCount()` 保证写入结束（无论成功失败）都减回去。注释解释这段设计的意图：切换 memtable 只换指针，真正刷盘会等写者计数归零，所以写路径不需要在整次写入期间持有 `flushLock`——这是「写不阻塞」与「刷不撞写」两个目标同时成立的支点。

### 第二步：`put`——先 WAL 后内存，再记账

`Memtable.put` 的完整顺序：`checkStrategy(StrategyReplace)` 守卫 → `createSecondaryKeys(opts)` 生成二级键 → 构造 `segmentReplaceNode` → `m.Lock()` → `m.commitlog.put(node)` 写 WAL → `m.key.insert(...)` 插入红黑树拿到 `(netAdditions, previousKeys, wasLive)` → `updateSecondaryToPrimary` 更新二级键反查 → 若 `!wasLive` 则 `netCountAdditions++` → `m.size += uint64(netAdditions)` → `observeSize(m.size)` 更新指标 → `updateDirtyAt()` 打首次写时间 → `writesSinceLastSync = true` → `m.Unlock()`。

顺序不可交换：`commitlog.put` 在树插入之前，保证崩溃后 WAL 里有的记录一定对应「曾经尝试写入」，重放能把内存状态补回来。若反过来，内存改了而 WAL 没写，崩溃就丢。`m.size` 在锁内更新，`Size()` 在 `RLock` 下读——账本与树在同一把锁下保持一致。

### 第三步：`setTombstone`——删除也走同一条账本

`Memtable.setTombstone` 与 `put` 同构：`checkStrategy` → 构造 `tombstone: true`、`value: nil` 的节点 → `commitlog.put` → `m.key.setTombstone(...)` → 若 `!wasTombstoned` 则 `netCountAdditions--` → `m.size += uint64(len(key)) + 1`（1 字节墓碑标记，值不占账本）。墓碑节点的 WAL 记录与正常 put 用同一个 `CommitTypeReplace`，靠节点里的 `tombstone` 位区分——重放时 `doReplace` 读到位后调 `setTombstone` 而不是 `put`。

`setTombstoneWith` 是带删除时间的变体，把 `tombstonedValue(deletionTime)` 塞进 `value` 字段，账本口径和 `setTombstone` 一样（`len(key)+1`），说明时间戳不计入 `size`——它服务于墓碑清理时的时间判定，不是用户数据。

### 第四步：周期回调读三个量

`flushAndSwitchIfThresholdsMet` 在 `flushLock.RLock` 下读 `commitLogSize := b.active.commitlogSize()`、`b.active.Size()`、`b.active.DirtyDuration()` 与 `b.active.ActiveDuration()`。为什么在读锁下？因为 `FlushAndSwitch` 从别处可能替换 `b.active`，读锁保证比较用的是同一个 active 对象的一致快照。`cycleLength` 也在锁内读——注释明写「read under the lock, a FlushAndSwitch from elsewhere replaces b.active」。这段是阈值判定的并发正确性基础：三个布尔用同一时刻的表状态算出。

### 第五步：只读拦截与 WAL 复用短路

若 `shouldSwitch` 为真但 `isReadOnly()` 为真，回调返回 false 不刷，用 `haltedFlushTimer` 做限频告警（每次告警后拉长间隔），避免刷盘日志刷屏。这是分片不可变状态下的有意暂缓。接着若 `shouldReuseWAL()` 为真（`commitlogSize() <= minWalThreshold`），回调 `defer b.flushLock.RUnlock()` 后只调 `getAndUpdateWritesSinceLastSync()`，把 `writesSinceLastSync` 标志回报给周期管理器——WAL 还小，先不刷，但告诉调度器「有写、别退避太久」。这两个分支都在真正 `FlushAndSwitch` 之前，把「不满足条件就别做重活」的短路做在前面。

### 第六步：触发后调 `FlushAndSwitch`

释放读锁后，若 `shouldSwitch` 仍成立：`haltedFlushTimer.Reset()`，调 `b.FlushAndSwitch()`。后者先 `readOnlyErr()`（双重保险），再 `flushAndSwitchMu.Lock()` 全程串行化，调 `flushAndSwitchLocked()`。三件事依次发生：`drainFailedFlush` 处理上次失败残留的 flushing 表；`atomicallySwitchMemtable(b.createNewActiveMemtable)` 切表；`flushFlushingLocked` 等写者归零并刷段，最后 `atomicallyAddDiskSegmentAndRemoveFlushing` 把段加入磁盘组。刷盘成功后，若 `memtableResizer != nil`，用 `NextTarget` 按 `cycleLength` 调整 `memtableThreshold`。

### 第七步：切表只是换指针

`atomicallySwitchMemtable` 的核心是把 `b.active` 换成 `b.createNewActiveMemtable()` 造出的新表，原 active 变成 `b.flushing`。若原 active 的 `Size() == 0`，不必切——这一分支直接返回不做 IO。切表在 `flushLock` 写锁下进行，保证切换瞬间没有写者正拿着 active（新写要么在切前进老表、被写者计数覆盖，要么在切后进新表）。切换完成后写者计数成为老表刷盘的唯一等待条件。

### 第八步：等写者归零再刷

`flushFlushingLocked` 第一步就是 `b.waitForZeroWriters(b.flushing)`。注释给出终止性证明：active 已经切走，新写都进新 active，老表的写者只会减不会加，所以等待必然结束。等归零后，倒排策略会先把磁盘组的平均属性长度灌进 `setAveragePropertyLength`（BM25 打分需要），再调 `b.flushing.flush()` 写段。这一步把 memtable 的写者计数与刷盘的一致性接起来：刷出去的段是「所有写者都结束后」的那份快照，不遗漏也不包含半写记录。

### 第九步：`flush()` 的写段与 WAL 删除顺序

`Memtable.flush()` 的顺序：先 `commitlog.close()`（同时强制 fsync，失败就直接返回不往下走）；若 `Size() == 0` 则只删 WAL 返回；否则 `writeSegmentTo(m.path, "")` 写段；写段成功后才 `commitlog.delete()`。注释钉死了这个顺序——commitlog 只在段文件成功落盘并 fsync 后才删，删早了会在段与 WAL 之间留下「两边都没有」的窗口。`writeSegmentTo` 内部先写 `.db.tmp`，按策略调 `flushDataReplace`/`flushDataSet` 等写数据区，再 `WriteIndexes` 写索引、`WriteChecksum` 写校验和、`f.Sync()`、`os.Rename(tmp, final)`、fsync 父目录——临时文件 + 改名保证崩溃时不会读到半截段。

### 第十步：`writeWAL` 与批量写入的语义

`writeWAL()` 只做一件事：`m.commitlog.flushBuffers()`，把 bufio 缓冲里的 WAL 记录冲到文件。注释很关键：WAL 用缓冲，攒到缓冲满或显式调用才真正落盘，这允许批量操作里只在最后调一次 write；**这不使批量原子化**，但保证「成功响应返回给用户之前，WAL 已经写出来」。换句话说，一次批量导入里多条记录的 WAL 可能共享一次 flush，崩溃点落在批量中间时，恢复出来的是前缀而非全有全无——`writeWAL` 提供的是「返回成功即持久」的下界，不是批量事务的原子性。

### 第十一步：自适应阈值的反馈环

`memtableSizeAdvisor.NextTarget(previousTarget, timeSinceFlush)` 的三分支已在机制节讲过。落到代码里，`cycleLength` 取的是被切走 active 的 `ActiveDuration()`——从创建到被切表的时长，恰好是「这张表从空到满经历了多久」。写得猛（间隔短于 `minDuration`）就增大目标，写得轻（间隔长于 `maxDuration`）就缩小。这是一个负反馈环：刷盘太频繁 → 阈值变大 → 下次攒得更满才刷；刷盘太少 → 阈值变小 → 数据更快落盘。它把「阈值该设多大」从静态配置变成按负载自适应，代价是阈值随时间漂移，监控刷盘频率时要同时看 `memtableThreshold` 的当前值。

### 第十二步：一次完整写的时间线

把十二步串起来：写请求进 `Put` → `getActiveMemtableForWrite` 拿 active、写者 +1 → `put` 守卫策略 → 构造节点、`m.Lock()` → `commitlog.put` 写 WAL → `key.insert` 入树、`size/netCountAdditions/dirtyAt` 更新 → 解锁、写者 −1 → 周期回调读三个阈值判定 → 任一超限且非只读、非 WAL 复用 → `FlushAndSwitch` → 切表（active→flushing、新建 active）→ `waitForZeroWriters` → `flush()` 写 `.db.tmp`、索引、校验和、fsync、改名 → 删 WAL → 段加入磁盘组 → `NextTarget` 调整阈值。每一步都有 owning 函数，出问题时可逐段定位。

<figure class="wiki-viz" data-viz="weaviate-memtable-flush-state-diff" data-kind="state-diff" data-title="刷盘前后 active 与 flushing 的交接：内存表清空、段数加一、WAL 删除"></figure>

## 一次操作里数据怎么变

以 Replace 桶写入三个对象、再触发一次刷盘为例，只看 `active.size`、`active.netCountAdditions`、`dirtyAt`、`writerCount`、`flushing`、`disk` 段数、WAL 记录数：

| 步 | 动作 | `active.size` | `netCountAdditions` | `writerCount` | `flushing` | 段数 | WAL 记录 |
|---|---|---|---|---|---|---|---|
| 0 | 桶创建，空 active | 0 | 0 | 0 | 空 | 0 | 0（lazy，未建文件） |
| 1 | `put(k1,v1)` 完成 | len(k1)+len(v1) | 1 | 0→1→0 | 空 | 0 | 1 |
| 2 | `put(k2,v2)` 完成 | 上一步+len(k2)+len(v2) | 2 | 0→1→0 | 空 | 0 | 2 |
| 3 | `put(k1,v3)` 覆盖 k1 | +len(v3)−len(v1) | 2（不变，wasLive=true） | 0→1→0 | 空 | 0 | 3 |
| 4 | `FlushAndSwitch` 切表 | 新表 size=0 | 新表 0 | 老表 0 | 持有原表 | 0 | 3（仍在） |
| 5 | `flush()` 落段 | 接收新写入 | 增长中 | 0 | 写 `.db.tmp`→改名 | 1 | close 后 delete |
| 6 | 段加入 disk | 持续增长 | 增长中 | 0 | 清空 | 1 | 0 |

第 3 步是最容易被账本记错的地方：覆盖一个已存在的键，`wasLive=true`，`netCountAdditions` 不增加；`size` 只记 value 长度的差（新值减旧值），不是把整个 k1/v3 再加一遍。这个「净值」语义贯穿刷盘与段计数：段里的 `countNetAdditions` 也是相对下层段的增量，合并时才能简单相加。

### 三个时刻的崩溃后果

把上表在中间态打断，能看清每层保住什么。第 2 步后崩溃：三条 WAL 记录都在、段还没生成，重启 `mayRecoverFromCommitLogs` 按 WAL 重放，把 k1/k2 灌回新 memtable。第 4 步后崩溃：切表完成但段还没写，数据同时在 WAL 与 flushing 表里，重放 WAL 兜底、`drainFailedFlush` 也能补刷残留 flushing 表，两条路都能恢复。第 5 步段改名完成但 WAL 未删时崩溃：段已经完整，重启会同时看到段与 WAL，WAL 重放出的 memtable 与段内容重复——但重复只是同键覆盖，读取最新，不丢数据；只有段 fsync 成功后才删 WAL，删早了才会出现「两边都没有」的真空窗口。

### 空表为什么也要处理 WAL

`flush()` 里 `Size() == 0` 的分支仍要 `commitlog.delete()`，注释解释：否则下次启动会试着从这条空 WAL 恢复，白跑一趟。同理 `flushWAL()` 里空表分支也删 WAL。这个细节说明「WAL 与 memtable 的生命周期必须同步」——删 WAL 不是刷盘成功的附带动作，而是无论表空不空都要完成的收尾。

### `writesSinceLastSync` 的两态

`put`/`setTombstone` 都把 `writesSinceLastSync = true`。`getAndUpdateWritesSinceLastSync` 在锁内读这个标志后把它清零并返回旧值：若本轮无写，返回 false，周期管理器可以退避——这是「WAL 复用短路」分支能安全让调度器休息的依据。它和 `dirtyAt` 是两套独立信号：前者是「自上次检查以来有没有写」，后者是「第一次写距今多久」，一个驱动调度退避，一个驱动超时刷盘。

## 关键取舍

### 取舍一：字节账本而非条目计数

`size` 按净增字节记账，覆盖只记差值。好处是刷盘阈值直接对应「攒了多少数据」，不同大小的对象对刷盘频率的影响符合直觉；代价是账本与真实内存占用脱节（树的节点开销、二级键副本都不完全计入），且覆盖历史的净值语义需要在 `insert` 返回值里传递 `wasLive` 才能正确维护。**用「贴近数据量的阈值」换掉了「精确内存计量」**——阈值管的是刷盘时机，不是内存预算。

### 取舍二：等写者归零，而非全程持锁

`writerCount` 让写路径在切表后立刻释放 `flushLock`、只在 `put` 期间持 memtable 自身的 `m.Lock()`。刷盘侧 `waitForZeroWriters` 等待，而不是拿一把大锁把整个刷盘期间的所有写都挡住。好处是刷盘的 IO 期间新写继续进新 active，写延迟平稳；代价是要维护计数器、等待逻辑与失败残留 `flushing` 的 `drainFailedFlush` 补刷路径。**用「状态 + 等待」换掉了「锁住整段时间」**，这是 LSM 写友好特性的直接来源。

### 取舍三：WAL 缓冲与「返回即持久」而非批量原子

`writeWAL` 允许一批写共享一次 `flushBuffers`，注释明确「这不使批量原子化」。换来的是批量导入省掉大量小 fsync；代价是崩溃恢复可能只拿到批次前缀，且 `writesSinceLastSync` 这类标志要额外维护。**用「前缀持久」换掉了「全有全无事务」**——对向量库的批量导入，少 fsync 的收益大于批次原子性的需求。

### 取舍四：阈值三选一 + 自适应，而非单一固定阈值

大小、WAL、时间三个阈值取或，再叠加 `memtableResizer` 的动态调整。好处是高/低吞吐分片各自得到合适的刷盘粒度，低写入量也不会因时间兜底而长期不落盘；代价是判定逻辑有多个分支、阈值会漂移，排障时要知道「当前是哪个阈值触发的」。**用「多维判据 + 反馈环」换掉了「一个数字的 predictability」**——这是工程系统在真实负载分布下的务实选择。

## 边界与常见误解

**误解一：以为 `size` 是表在内存里占的字节数。** 它是「相对下层 LSM 树的净增字节数」：覆盖键只记差值，删除键记 `len(key)+1`。树的节点开销、二级键副本不计入，所以 `Size()` 不等于 RSS，也不等于条目数乘平均长度。

**误解二：以为 WAL 满了才刷盘。** 事实是三个阈值取或，默认 memtable 的 10 MiB 远比 WAL 的 1 GiB 先到。WAL 阈值在默认配置下几乎不主导；时间阈值（60s）照顾的是「写了但一直没到 10 MiB」的低写入分片。

**误解三：以为 `dirtyAt` 是表的创建时间。** 它是第一次写入的时间，`updateDirtyAt` 只在 `dirtyAt.IsZero()` 时更新。`ActiveDuration()` 才用 `createdAt`。一张创建很久但没写过的表 `DirtyDuration()` 是 0，不会超时刷盘。

**误解四：以为 `writeWAL` 让批量写入原子化。** 注释明说「This does not make a batch atomic」——它只保证 `flushBuffers` 成功后返回的用户已写入的数据在 WAL 里。崩溃发生在批量中间时恢复出的是前缀，不是全有全无。

**误解五：以为刷盘时写路径被锁住。** 切表后新写进新 active，老 flushing 表只等 `writerCount` 归零。写路径只在 `getActiveMemtableForWrite` 期间短暂持 `flushLock.RLock`，不在整次 `put` 期间持锁。

**误解六：以为 `FlushAndSwitch` 能并发跑。** 不能。`flushAndSwitchMu` 全程串行化；两个并发调用会让第二个看到 `active.Size() == 0` 而提前返回，漏掉仍在 flushing 里的数据。这条不变量在 `bucket.go` 的注释里挂了 GH issue 链接。

**误解七：以为空表不需要处理 WAL。** `flush()`/`flushWAL()` 在 `Size() == 0` 时仍要 `commitlog.delete()`，否则下次启动会从残留的空 WAL 白跑一次恢复。

**误解八：以为 `netCountAdditions` 对所有策略都有意义。** 注释明写它只在 `StrategyReplace` 下维护——集合类策略一个键对应多值，净存活键数的语义不成立。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/lsmkv/memtable.go` | `Memtable` | 字段分组：树、账本、时间、锁、WAL |
| `adapters/repos/db/lsmkv/memtable.go` | `put` / `setTombstone` | 先 WAL 后内存，更新 `size`/`netCountAdditions`/`dirtyAt` |
| `adapters/repos/db/lsmkv/memtable.go` | `Size()` / `DirtyDuration()` / `ActiveDuration()` | 阈值判定读取的三个量 |
| `adapters/repos/db/lsmkv/memtable.go` | `writeWAL` | `flushBuffers`，返回即持久但不原子 |
| `adapters/repos/db/lsmkv/memtable.go` | `incWriterCount` / `decWriterCount` | 写者计数原子加减 |
| `adapters/repos/db/lsmkv/bucket.go` | `flushAndSwitchIfThresholdsMet` | 三阈值取或 + 只读/WAL 复用短路 |
| `adapters/repos/db/lsmkv/bucket.go` | `FlushAfterDirtyDefault` | 时间阈值默认 60 秒 |
| `adapters/repos/db/lsmkv/bucket.go` | `getActiveMemtableForWrite` | 拿 active、写者 +1、释放锁 |
| `adapters/repos/db/lsmkv/memtable_flush.go` | `flush` / `writeSegmentTo` | 写临时段、索引、校验和、改名、删 WAL |
| `adapters/repos/db/lsmkv/memtable_size_advisor.go` | `memtableSizeAdvisor` / `NextTarget` | 阈值自适应反馈环 |
| `adapters/repos/db/lsmkv/binary_search_tree.go` | `binarySearchTree` / `insert` | 有序树与 `netAdditions` 的来源 |
| `adapters/repos/db/lsmkv/commitlogger.go` | `memtableCommitLogger` | WAL 写入接口与懒初始化壳 |

## 参考

- [Weaviate 官方仓库：lsmkv 实现](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/lsmkv)：`Memtable`、`Bucket`、阈值回调与刷盘相关的全部源码。
- [Weaviate 文档：存储架构](https://docs.weaviate.io/weaviate/architecture/storage)：memtable、WAL、segment 分层与刷盘策略的对外说明。
- [LSM-tree 论文](https://www.cs.umb.edu/~poneil/lsmtree.pdf)：memtable 缓冲与批量刷盘把随机写变顺序写的理论基础。
- [RocksDB Wiki: MemTable](https://github.com/facebook/rocksdb/wiki/MemTable)：同类 LSM 实现的 memtable 大小控制与刷盘触发对照。

## 与主核 / AI 的关系

主核 `engine/db/` 用 WAL + 页缓存管理写缓冲，Weaviate 的 memtable 用「字节账本 + 三阈值 + 写者计数」实现同一目标。对照这一页，五条工程启示：

1. **阈值要定义清楚量纲。** `size` 是净增字节而非条目数或 RSS，三阈值分别量字节、WAL 字节与时间。给 agent 设计缓冲系统时，必须先说清「阈值比的是什么」，否则调参就是在猜。
2. **返回即持久不等于批量原子。** `writeWAL` 的注释坦白「批量不原子」——把保证写进注释，比让调用方误以为有事务更安全。
3. **等待写者归零避免全程持锁。** 用原子计数器 + 切表把 IO 与写路径解耦，是「写延迟平稳」的结构性来源，而不是靠调锁粒度碰运气。
4. **反馈环比固定阈值更适应负载。** `memtableSizeAdvisor` 按刷盘间隔动态调整阈值，让高低吞吐分片各自得到合适粒度——凡是负载分布未知的系统，静态参数都该留一条自适应出口。
5. **空表也要收尾。** 空 memtable 仍删 WAL，否则残留日志会在下次启动白跑恢复——边界分支的清理往往是最容易被漏掉的正确性细节。
