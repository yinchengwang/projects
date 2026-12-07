---
project: m3
feature: shard-series
title: murmur3 分片集合与 shard 内 series 存储
page_type: feature
schema_version: 1
refs:
  - path: src/dbnode/sharding/shardset.go
    symbols: [NewShardSet, Lookup, NewHashFn, validateShards, DefaultHashFn, NewShards]
  - path: src/dbnode/sharding/types.go
    symbols: [ShardSet, HashFn, HashGen]
  - path: src/dbnode/storage/shard.go
    symbols: [dbShard, writeAndIndex, writableSeries, TryRetrieveSeriesAndIncrementReaderWriterCount]
  - path: src/dbnode/storage/shard_insert_queue.go
    symbols: [dbShardInsertQueue, insertLoop, Insert, dbShardInsertBatch, Rotate]
  - path: src/dbnode/storage/entry.go
    symbols: [Entry, NewEntry, NeedsIndexUpdate, SeriesRef]
  - path: src/cluster/shard/types.go
    symbols: [State, Shard, Initializing, Available, Leaving]
---
## 一句话职责

`ShardSet` 与 `dbShard` 一起回答 M3DB 最基础的两个问题：**一个 series 属于哪个 shard**（用 murmur3 把 series ID 折成 `uint32` 再对一个 shard 数取模），以及**这个 shard 里怎么存住成千上万个 series 并让并发写不互相踩**。前者是纯函数（`HashFn`），后者是一个带读写锁的哈希表加一条异步插入队列。它不决定 shard 归哪个节点（那是 placement），不决定数据怎么写进 commitlog 与 fileset（那是 persist/fs），也不负责索引内容（那是 storage/index）。

## 机制是什么

分片这一侧是**刻意做成无状态的**。`ShardSet` 接口只暴露 `All` / `AllIDs` / `Lookup` / `LookupShard` / `LookupStateByID` / `Min` / `Max` / `HashFn`，注释写明「allows for potentially out of order shard sets」——即它不假设 shard 号连续或有序，因为 placement 变更时节点可能只持有一段不连续的 shard。`HashFn` 的类型是 `func(id ident.ID) uint32`，`HashGen` 则是 `func(length int) HashFn`：**哈希函数本身依赖 shard 数量**，因为取模的除数是 shard 总数。`NewHashFn` 的实现就是 `murmur3.SeedSum32(seed, id.Bytes()) % uint32(length)`，`DefaultHashFn` 用 seed 0，`NewHashGenWithSeed` 允许换种子（多集群隔离用）。

shard 这一侧是一个有状态容器。`dbShard` 内嵌 `sync.RWMutex`，同时持有 `lookup *shardMap`（series ID 到 `*Entry` 的映射）、`list *list.List`（插入顺序链表，用于 tick 与过期淘汰）、`state dbShardState`（open / closing）、`bootstrapState BootstrapState`、`insertQueue *dbShardInsertQueue`、`reverseIndex NamespaceIndex`、`lastEntryIndex uint64` 与 `increasingIndex`。**series 对象与索引对象被同一条引用链拴住**：`Entry` 实现 `doc.OnIndexSeries`、`bootstrap.SeriesRef`、`bootstrap.SeriesRefResolver` 三个接口，所以一个 series 的「数据引用」和「索引状态」永远是同一份对象。

运行时那几个可调项被单独收进 `dbShardRuntimeOptions`（`writeNewSeriesAsync` / `tickSleepSeriesBatchSize` / `tickSleepPerSeries`），而它的结构体注释明确写着「does not contain its own mutex as some of the variables are needed each write which already at least acquires read lock from the shard mutex」——**为了省一次加锁，这些字段故意挂在 shard 自己的锁下**。`dbShard` 还并列持有一批函数字段（`newMergerFn` / `filesetsFn` / `filesetPathsBeforeFn` / `deleteFilesFn` / `snapshotFilesFn` / `newReaderFn` / `sleepFn`），全部为了在测试里替换成假实现；`tickWg` 与 `ticking` 则保证同一个 shard 不会被并发 tick。

`Entry` 内部有三类状态：`ReaderWriterCount` 引用计数（防止正在被读或写的 series 被 tick 淘汰）、`entryIndexState`（记录哪些 blockStart 已索引 / 已尝试）、以及 `UniqueIndex`（进程内单调递增的 series 号，commitlog 用它做去重与元数据复用）。

## 怎么实现的

**写路径先查表、再决定同步还是异步插入。** `writeAndIndex` 的第一步是 `TryRetrieveSeriesAndIncrementReaderWriterCount`：命中就直接把引用计数加一，未命中则看运行时开关 `WriteNewSeriesAsync`。开关关闭时**先入队再等**（`insertSeriesAsyncBatched` 后 `result.wg.Wait()`），注释写的是「Avoid double lookup by enqueueing insert immediately」——用一次入队等待换掉第二次查表。开关打开时，写会被包成 `dbShardPendingWrite`（含 timestamp / value / unit / annotation）随插入任务一起异步执行，annotation 必须用 `BytesPool` 克隆，因为它的生命周期要跨出调用函数。

**插入队列按 CPU 核分桶，再由单 goroutine 一次性合并插入。** `dbShardInsertQueue` 的核心字段是 `insertsByCPUCore []*dbShardInsertsByCPUCore`，每个核一个互斥锁加自己的 `inserts []dbShardInsert`；`Insert` 只锁自己那个桶（`q.coreFn()` 选桶），首个插入者才向 `notifyInsert` channel 发信号（非阻塞 `select ... default`，注释说「Loop busy, already ready to consume notification」）。`insertLoop` 被唤醒后调 `dbShardInsertBatch.Rotate` 原子换出整批，把各核的 slice 拼成 `allInserts`，再调一次 `insertEntryBatchFn`——**把 N 次 shard 锁竞争压成 1 次**。它还有两道限流：`insertPerSecondLimit` 按秒窗口用 CAS 换窗口再 `Inc` 计数（超限返回 `errNewSeriesInsertRateLimitExceeded`），以及 `insertBatchBackoff`：两次批量插入间隔不足时先 `sleepFn` 补足，避免新 series 涌入把 tick 饿死。

**内存回收靠三层保护，不靠 GC 猜。** 一是引用计数（`DecrementReaderWriterCount` 到 0 才可回收）；二是插入顺序链表 `list`，tick 从表头开始按插入时间淘汰；三是 `Entry.TryMarkIndexGarbageCollected` 这类「先标记、后回收」的两阶段接口，避免索引侧还持有引用时数据被清掉。批量遍历也有上限：`iterateBatchSize` 用 `shardIterateBatchPercent = 0.01`（1%）与 `shardIterateBatchMinSize = 16` 求一个批大小，让一次 tick 不会把整 shard 的 series 全部摸一遍。

**分片校验是拒绝式的。** `validateShards` 只做一件事：把 shard ID 塞进 map，重复就返回 `ErrDuplicateShards`；`LookupShard` 查不到返回 `ErrInvalidShardID`。**没有「修正」路径，只有「拒绝」路径**——一个 shard 集合要么可信要么构造失败。`cluster/shard` 侧给 shard 定了一台状态机：`Initializing`（刚分配、正在 bootstrap）→ `Available`（可服务）→ `Leaving`（待摘除），另外带 `CutoverNanos` / `CutoffNanos` / `SourceID` / `RedirectToShardID`，把「何时开始接流量」「何时彻底不接」「从谁那里搬来的」「写到哪去」都做成 shard 上的字段，而不是节点上的隐式约定。

## 关键取舍

**源码事实：** `NewHashFn` 的取模除数是 shard 总数 `length`，而 `HashGen` 的类型签名就是「按长度生成哈希函数」；`ShardSet` 的接口注释明说允许乱序 shard 集合；`dbShard` 把 `sync.RWMutex` 直接内嵌在结构体第一行；`insertLoop` 里对 `insertBatchBackoff` 的处理是先算差值再 `sleepFn`，并在批处理结束后统一 `batchWg.Done()`；`writeAndIndex` 里有一段注释解释「不把 series ID 还回池」是因为 commitlog 要长期持有引用；`Entry` 明确实现三个接口（`doc.OnIndexSeries` / `bootstrap.SeriesRef` / `bootstrap.SeriesRefResolver`）。

**架构推论：**
- **分片函数依赖 shard 数，所以「改 shard 数」等于「重新洗牌」。** 这是取模分片的固有代价，也是 M3DB 把 `HashGen` 而不是 `HashFn` 做成配置项的原因：placement 一变，节点必须用新的 length 重建 HashFn。这也解释了为什么 `ShardSet` 要容忍乱序——重分配期间节点持有的是一段拼接过的 shard。
- **新 series 插入是全系统最贵的写操作，因此被单独做了三级限流。** 每秒上限、批间退避、按核分桶，三者的目标一致：不能让「第一次见到某个 series」把已有 series 的写入延迟带崩。`WriteNewSeriesAsync` 这个开关的存在说明他们在延迟与「写成功即可见」之间留了一个可调点。
- **引用计数替代了「锁住整张表」。** `ReaderWriterCount` 让 tick 可以在不完全停写的前提下判断某个 series 是否能安全回收；代价是任何忘记 `DecrementReaderWriterCount` 的路径都会变成内存泄漏，所以代码里每个 `Increment` 后面都紧跟一条显式的注释或 defer。
- **shard 状态机把「搬迁」做成了数据字段。** `Initializing` / `Leaving` 加上 `RedirectToShardID`，让「写该往哪走」不依赖节点角色，而依赖 shard 自身的状态——这使 placement 变更多了一个可回滚的中间态。

**而有一处主核明显更强：** 主核 `engine/db/` 里「找一个 key 的数据」是两次确定性的查表：`catalog/` 解析表名拿到根页号，`index/btree.c` 从根页二分查找到叶子项，全程在一把 `latch_lock()` 保护的路径上，且 key 的比较规则由 `index_key.c` 一处定义。M3DB 这里要串三步：`HashFn` 算 shard（依赖 shard 数）、shard 的 `lookup` 哈希表找 `*Entry`（依赖该 series 是否已被插入）、`Entry` 再指向 buffer 与索引段。**同一个「这条数据在哪」，主核读两个文件就能确定，M3DB 要读 `shardset.go`、`shard.go`、`entry.go` 三处，而且其中有一步是异步的**——插入队列还没消费完时，写者只能 `wg.Wait()` 干等。主核的 `latch_lock()/latch_unlock()` 成对纪律也让「谁在持锁」可以静态审查，M3DB 的引用计数只能靠约定。

## 源码落点

- `src/dbnode/sharding/shardset.go` —— `NewShardSet` 的构造与校验、`newValidatedShardSet` 预建 `ids` 与 `shardMap`、`Lookup` 直接转调 `HashFn`、`validateShards` 的重复检测、`DefaultHashFn` / `NewHashFn` / `NewHashGenWithSeed` 三个哈希工厂、`NewShards(ids, state)`。文件头两个哨兵错误是 `ErrDuplicateShards` 与 `ErrInvalidShardID`。
- `src/dbnode/sharding/types.go` —— 只有三个声明：`HashGen`、`HashFn`、`ShardSet` 接口。接口注释强调「potentially out of order shard sets」。
- `src/dbnode/storage/shard.go` —— `dbShard` 结构体（`sync.RWMutex` / `lookup *shardMap` / `list *list.List` / `insertQueue` / `reverseIndex` / `lastEntryIndex` / `flushState`）、`writeAndIndex` 的同步/异步两分支、`writableSeries`、`newShardEntry`、`TryRetrieveSeriesAndIncrementReaderWriterCount`、`insertSeriesAsyncBatched`、`forEachShardEntryBatch` 与 `iterateBatchSize`。包级常量 `shardIterateBatchPercent = 0.01`、`shardIterateBatchMinSize = 16`；错误 `errShardEntryNotFound`、`errShardNotOpen`、`ErrDatabaseLoadLimitHit`。
- `src/dbnode/storage/shard_insert_queue.go` —— `dbShardInsertQueue`、`dbShardInsertsByCPUCore`、`dbShardInsertBatch.Rotate`、`insertLoop`、`Insert`（限流 + 分桶 + 通知）、`dbShardPendingWrite` / `dbShardPendingIndex`、`dbShardInsertQueueState`。
- `src/dbnode/storage/entry.go` —— `Entry` 与 `entryIndexState`、`NewEntry`、`ReaderWriterCount` / `IncrementReaderWriterCount` / `DecrementReaderWriterCount`、`NeedsIndexUpdate`、`indexedRangeWithRLock`、`TryMarkIndexGarbageCollected`、`SeriesRef` / `ReleaseRef`。
- `src/cluster/shard/types.go` —— `State` 四态（`Unknown` / `Initializing` / `Available` / `Leaving`）、`Shard` 接口（含 `CutoverNanos` / `CutoffNanos` / `SourceID` / `RedirectToShardID`）、`Shards` 集合接口、`DefaultShardCutoverNanos = 0` 与 `DefaultShardCutoffNanos = math.MaxInt64`。

## 参考

- [M3DB 官方文档：架构总览](https://m3db.io/docs/architecture/overview/)
- [M3DB 官方文档：集群与分片](https://m3db.io/docs/operational_guide/placement/)
- [MurmurHash3 算法说明](https://github.com/aappleby/smhasher)
- [m3db/m3 GitHub 仓库](https://github.com/m3db/m3)

## 与主核 / AI 的关系

主核 `engine/db/` 用 B-tree 定位数据，M3DB 用「哈希定 shard + shard 内哈希表定 series」。对照两者，给 agent 五条工程启示：

1. **哈希分片要把「分片数」做成显式参数，不能藏进常量。** `HashGen` 这个类型就是为了这件事存在的：改 shard 数必须重建哈希函数。主核若在 `storage/` 加一层哈希分区，同样要把除数做成参数并在启动期校验，否则重分区会静默错位。
2. **按核分桶是把锁竞争换成一次批处理的标准手法。** `dbShardInsertsByCPUCore` 每个核一把锁，再由单 goroutine 合并插入。主核若在 `spi/` 做批量写入，可以直接照这个形状：分桶收集 → 单点合并 → 一次加锁落地。
3. **引用计数必须有配套的「两阶段回收」。** `IncrementReaderWriterCount` 与 `TryMarkIndexGarbageCollected` 是成对设计：先标记「准备回收」，确认无人持有才真正释放。主核的 `catalog/` 与 `storage/` 若引入延迟释放，也要有这种中间态，否则只能靠全局停顿。
4. **把「搬迁中间态」写成数据结构，而不是写成注释。** shard 的 `Initializing` / `Leaving` / `RedirectToShardID` 让搬迁过程可观测、可回滚。主核若要支持表迁移或分片重组，同样需要在 catalog 里记录这类状态，而不是靠运维脚本保证顺序。
5. **限流要覆盖「最贵的写」而不是「平均的写」。** 新建 series 的三级限流说明他们把成本差异当一等公民。主核的 `wal/` 与 `heap.c` 里若有「首次分配」这类高成本路径，值得单独加一个窗口限流开关，而不是用统一的 QPS 上限。
