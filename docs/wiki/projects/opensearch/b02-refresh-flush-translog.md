---
project: opensearch
feature: refresh-flush-translog
title: 刷新、flush 与 translog 代际
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [refresh, maybeRefresh, shouldPeriodicallyFlush, flush, lastRefreshedCheckpointListener]
  - path: server/src/main/java/org/opensearch/index/shard/IndexShard.java
    symbols: [refresh, AsyncShardRefreshTask, AsyncShardFlushTask]
  - path: server/src/main/java/org/opensearch/index/shard/RefreshListeners.java
    symbols: [RefreshListeners, addOrNotify]
  - path: server/src/main/java/org/opensearch/index/translog/Translog.java
    symbols: [Translog, TRANSLOG_FILE_PREFIX, CHECKPOINT_FILE_NAME]
  - path: server/src/main/java/org/opensearch/index/translog/LocalTranslog.java
    symbols: [LocalTranslog, ensureSynced]
  - path: server/src/main/java/org/opensearch/index/translog/TranslogWriter.java
    symbols: [TranslogWriter, syncNeeded, syncUpTo]
  - path: server/src/main/java/org/opensearch/index/translog/InternalTranslogManager.java
    symbols: [InternalTranslogManager, trimUnreferencedReaders, shouldPeriodicallyFlush]
  - path: server/src/main/java/org/opensearch/index/engine/CombinedDeletionPolicy.java
    symbols: [CombinedDeletionPolicy, indexOfKeptCommits, updateRetentionPolicy]
---
## 一句话职责

回答三个时间点问题：写进去的文档何时能被搜到（refresh）、何时落成 Lucene 提交点（flush）、以及崩溃后靠哪段 translog 追回来（代际 + 安全提交点）。

## 机制是什么

**refresh 不写盘，只换 reader。** `InternalEngine.refresh(source, scope, block)` 的核心是 `referenceManager.maybeRefreshBlocking()` 或 `maybeRefresh()`，注释写明「even though we maintain 2 managers we really do the heavy-lifting only once」。它先 `store.tryIncRef()` 护住 store 不被关，再刷新，最后 `lastRefreshedCheckpointListener.updateRefreshedCheckpoint(localCheckpointBeforeRefresh)`。

**两个 reader manager：internal 与 external。** `SearcherScope` 只有 `INTERNAL` / `EXTERNAL` 两值，`refresh(String)` 走 `EXTERNAL` 且 `block=true`，`maybeRefresh` 走 `EXTERNAL` 且 `block=false`。注释明确「it is intentional that we never refresh both internal / external together」——内部刷新（给 translog / seqno 用的近似视图）与外部刷新（给搜索用的）刻意分开，只有 context-aware 模式下强制阻塞。

**flush 是「提交点 + 换 translog 代」。** `InternalEngine.flush(force, waitIfOngoing)` 先拿 `readLock`，再 `flushLock.tryLock()`（拿不到且不等待就直接 return），然后判断四个条件之一成立才真 flush：有未提交文档、`force`、`shouldPeriodicallyFlush()`、或处理后本地检查点已超过上次提交记录的值。真 flush 的动作用三句话概括：`translogManager.rollTranslogGeneration()` 换新代、`commitIndexWriter(...)` 写提交点、更新 `lastCommittedSegmentInfos`。

**周期性 flush 判据是「未提交 translog 体积超过阈值」。** `InternalEngine.shouldPeriodicallyFlush()` 依次看三个条件：`shouldPeriodicallyFlushAfterBigMerge`、`shouldFlushOnUncommittedSegmentBytes()`（远端存储路径专有）、以及 `translogManager.shouldPeriodicallyFlush(localCheckpointOfLastCommit, flushThreshold)`。第三层实现里先看 `translog.shouldFlush()`，再算出「translog 里最老的那一代」，如果 `sizeInBytesByMinGen(...) < flushThreshold` 就返回 false。注释里有一段很关键的自我约束：flush 之后未提交体积不一定就降到阈值以下，为了避免无限 flush，这个条件必须能在一次 flush 后失效。

**translog 是「按代分文件的追加日志 + 一个 checkpoint 文件」。** `Translog` 的常量定义了文件名：`TRANSLOG_FILE_PREFIX = "translog-"`、`TRANSLOG_FILE_SUFFIX = ".tlog"`、`CHECKPOINT_SUFFIX = ".ckp"`、`CHECKPOINT_FILE_NAME = "translog" + CHECKPOINT_SUFFIX`。每个 `.tlog` 头部有 codec 头 + UUID + （新版本）primary term + checksum，`DEFAULT_HEADER_SIZE_IN_BYTES` 就是按随机 UUID 现算的。`TranslogHeader.read` 先校验 checksum 再比 UUID —— 注释写明顺序理由：「verify UUID only after checksum, to ensure that UUID is not corrupted」。

**安全提交点把「Lucene 提交」与「translog 可从哪代开始」绑在一起。** `CombinedDeletionPolicy` 是 `IndexDeletionPolicy`，注释一句话定义：删掉那些 `max_seqno` 不大于当前 global checkpoint 的提交点，**但保留其中 max_seqno 最高的那个**。这个被保留的就是 safe commit，`updateRetentionPolicy` 把它的 local checkpoint 同时喂给 `SoftDeletesPolicy` 与 `TranslogDeletionPolicy`，于是「哪些 translog 代可以删」与「哪些 Lucene 提交可以删」由同一个数决定。

## 怎么实现的

`InternalEngine.refresh` 的顺序有讲究：先 `flushActiveTranslogBatches()` 把远端段复制路径下延迟的 translog 位置排空，再取 `localCheckpointTracker.getProcessedCheckpoint()` 作为「本次刷新覆盖到哪」。注释解释为什么不用持 `readLock`：「refresh does not need to hold readLock as ReferenceManager can handle correctly if the engine is closed in mid-way」。刷成功就 `updateRefreshedCheckpoint(localCheckpointBeforeRefresh)`，失败走 `failOnTragicEvent`。

`LastRefreshedCheckpointListener` 是 `ReferenceManager.RefreshListener`，两个 `AtomicLong`：`refreshedCheckpoint` 与 `pendingCheckpoint`。`beforeRefresh` 用 `Math.max` 抬高 pending，`afterRefresh(didRefresh)` 只在真刷了才提交。这保证了「refresh 期间新进来的写不会把水位标错」。

`IndexShard.refresh(source)` 只做三件事：`verifyNotClosed()`、trace 日志、`getIndexer().refresh(source)`。真正异步化在 `AsyncShardRefreshTask` / `AsyncShardFlushTask` 两个内部类里，它们把 refresh / flush 从调用线程挪到线程池，避免一个慢 refresh 卡住网络线程。

`TranslogWriter.syncUpTo(offset)` 用了双重检查：先无锁看 `lastSyncedCheckpoint.offset < offset && syncNeeded()`，进 `syncLock` 后再看一遍（注释「double checked locking - we don't want to fsync unless we have to」）。拿到锁后取 `writeLock`，`getCheckpoint()` 快照 + `pollOpsToWrite()` 把内存 buffer 摘走 + 清空 `nonFsyncedSequenceNumbers`（换成容量 64 的新表），然后 `writeAndReleaseOps` 按 `DiskIoBufferPool` 的 IO buffer 分块写，最后 fsync。

`writeAndReleaseOps` 里有一个容易被忽略的细节：`translogCheckedContainer.updateFromBytes(...)` 在写盘前对每个分片做校验和累积，所以 checksum 是流式计算而不是写完再读。

`LocalTranslog.ensureSynced(Location)` 是「按位置同步」的入口：只有 `location.generation == current.getGeneration()` 才需同步（新一代本身已同步），否则 `current.syncUpTo(location.translogLocation + location.size)`。`TranslogWriter.syncNeeded()` 的三个判据是 offset、global checkpoint、minTranslogGeneration —— 三者任一变化都需要落盘，因为 ckp 文件里同时记这三样。

`CombinedDeletionPolicy.onCommit` 里 `indexOfKeptCommits(commits, globalCheckpointSupplier.getAsLong())` 算出保留位置，把它之前的提交点（未被 snapshot 持有的）逐个 `deleteCommit`，再 `updateRetentionPolicy()`。`maxSeqNoOfNextSafeCommit` 的存在是为了回答「下一次能安全推进到哪」，`keptPosition == commits.size() - 1` 时置为 `Long.MAX_VALUE`。

## 关键取舍

**源码事实：** `InternalEngine.refresh` 的注释「it is intentional that we never refresh both internal / external together」「refresh does not need to hold readLock」；`flush` 的四个触发条件与 `wait_if_ongoing must be true for a force flush` 断言；`InternalTranslogManager.shouldPeriodicallyFlush` 的「To avoid getting into an endless loop of flushing」；`Translog` 的 `TRANSLOG_FILE_PREFIX` / `CHECKPOINT_FILE_NAME` / `DEFAULT_HEADER_SIZE_IN_BYTES`；`TranslogHeader.read` 的「verify UUID only after checksum」；`CombinedDeletionPolicy` 的类注释「delete index commits whose max sequence number is at most the current global checkpoint except the index commit which has the highest max sequence number among those」。

**架构推论：** 「refresh 只换 reader、flush 才写提交点」把「可见性」与「持久性」彻底分开。这带来一个直接后果：进程崩溃时，最后一次 flush 之后的文档只能靠 translog 重放回来，所以 translog 的 fsync 策略（`index.translog.durability` / `sync_interval`）才是真正的持久性开关，而 refresh_interval 只影响延迟。

**架构推论：** 两个 reader manager 分开维护，是为了让「内部消费者」（translog 保留、seqno、软删除）不必等外部搜索刷新，反之亦然。代价是同一时刻索引存在两个「当前视图」，任何依赖「我看到的就是最新的」的代码都必须显式指定 scope。

**架构推论：** 让 `CombinedDeletionPolicy` 同时驱动软删除与 translog 删除，是把「恢复点」变成单一真相源。这样「预留多少历史」只需调一个量（安全提交点的 local checkpoint），而不必分别调 translog 保留与 Lucene 提交保留，避免了两个策略互相打脸。

**而有一处主核明显更强：** 主核 `engine/db/` 的 WAL 是**显式 LSN + 段文件 + 检查点**（`wal.c` / `wal_group.c` / `wal_hdr.c` / `recovery.c`），且 WAL 记录带 CRC 与长度前缀，恢复时能逐条判断「这条完整吗」并就地截断；OpenSearch 的 translog 虽然也有 checksum 与 `TruncatedTranslogException`，但「哪一代可以删」依赖 `TranslogDeletionPolicy` 与安全提交点的联动，配置面（`retention_size` / `retention_age` / `generation_threshold`）比主核多得多，运维上更容易配出「历史留太多导致恢复变慢」的状态。主核的 `db_ckpt.c` 把检查点做成了一份可读的元数据，OpenSearch 的 `.ckp` 是二进制且只有 `TranslogStats` 能给个大概。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `index/engine/InternalEngine.java` | `refresh` | 双 reader manager 的刷新入口 |
| `index/engine/InternalEngine.java` | `shouldPeriodicallyFlush` | 周期性 flush 的三层判据 |
| `index/shard/RefreshListeners.java` | `addOrNotify` | 「refresh 后再返回」的等待队列 |
| `index/shard/IndexShard.java` | `AsyncShardRefreshTask` | refresh 的异步化 |
| `index/translog/TranslogWriter.java` | `syncUpTo` | 双重检查 + 分块写 + fsync |
| `index/translog/LocalTranslog.java` | `ensureSynced` | 按 translog 位置同步 |
| `index/translog/InternalTranslogManager.java` | `shouldPeriodicallyFlush` | 未提交体积换算 |
| `index/engine/CombinedDeletionPolicy.java` | `indexOfKeptCommits` | 安全提交点的选取 |

## 参考

- [OpenSearch 官方文档：Refresh 与 Flush](https://docs.opensearch.org/latest/index-modules/translog/)
- [OpenSearch 官方文档：Index 设置（refresh_interval）](https://docs.opensearch.org/latest/index-modules/index-settings/)
- [Lucene 的 IndexDeletionPolicy](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/index/IndexDeletionPolicy.html)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)

## 与主核 / AI 的关系

对照主核 `engine/db/`：主核的写入路径是「WAL 先行 + 页缓存脏化 + 检查点刷新」（`wal.c` / `pager.c` / `db_ckpt.c`），持久性靠 WAL 的 LSN 与 fsync，可见性靠事务快照（MVCC）；OpenSearch 是「translog 先行 + Lucene 内存 buffer + refresh 换 reader」，持久性靠 translog 的 checkpoint 文件，可见性靠 reader 刷新。主核的「提交」是一次事务边界，OpenSearch 的 flush 是后台的物理事件。

对 agent 工程的启示：其一，**把「可见性」与「持久性」做成两个独立旋钮**，agent 才能按场景取舍（日志类可以牺牲持久性换吞吐，账单类反之）；其二，**异步入口必须留同步后门**（`RefreshListeners.addOrNotify` 让「写完立刻读」可用，否则 agent 只能 sleep 重试）；其三，**周期性动作的触发条件必须能自我失效**（`shouldPeriodicallyFlush` 那段注释值得背下来，任何「达到阈值就做」的机制都要回答「做完之后会不会立刻又满足」）；其四，**校验顺序有语义**（先 checksum 后 UUID，先证明数据没坏再证明身份对，反之会给出误导性错误）；其五，**把「可以删什么」收敛到单一水位**（安全提交点驱动两类删除，agent 不必同时调整两个策略）。
