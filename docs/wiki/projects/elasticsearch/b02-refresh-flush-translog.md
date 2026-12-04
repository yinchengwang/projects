---
project: elasticsearch
feature: refresh-flush-translog
title: 刷新、提交与事务日志
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [refresh, flushHoldingLock, shouldPeriodicallyFlush, rollTranslogGeneration, trimUnreferencedTranslogFiles]
  - path: server/src/main/java/org/elasticsearch/index/shard/RefreshListeners.java
    symbols: [RefreshListeners, addOrNotify, beforeRefresh, afterRefresh, fireListeners]
  - path: server/src/main/java/org/elasticsearch/index/shard/IndexShard.java
    symbols: [IndexShard, refresh, refreshListeners]
  - path: server/src/main/java/org/elasticsearch/index/translog/Translog.java
    symbols: [Translog, shouldRollGeneration, syncNeeded, acquireRetentionLock, newSnapshot]
  - path: server/src/main/java/org/elasticsearch/index/translog/TranslogWriter.java
    symbols: [TranslogWriter, sync, syncUpTo]
  - path: server/src/main/java/org/elasticsearch/index/engine/CombinedDeletionPolicy.java
    symbols: [CombinedDeletionPolicy, findSafeCommitPoint, getSafeCommitInfo]
---
## 一句话职责

`InternalEngine` 用 refresh 让写入变成可搜索、用 flush 造出一个安全提交点、用 `Translog` 保证提交点之后的写入不丢，三者靠 `CombinedDeletionPolicy` 把 Lucene 提交与 translog 代际绑在一起。

## 机制是什么

三个动作各管一段时间窗口。**refresh**：把内存缓冲刷成新的段并打开新 reader，写入从这里起对搜索可见，但不保证落盘。**flush**：调 `indexWriter.commit()` 造一个提交点，同时滚动 translog 代际，让「从这个提交点开始重放」成为可能。**translog**：逐条记录所有未提交操作，分代写入，每次 fsync 把 `translog.ckp` 一起更新。

`Translog` 的类注释把最后这点讲得最细：「Each Translog has only one translog file open for writes at any time referenced by a translog generation ID. This ID is written to a `translog.ckp` file that is designed to fit in a single disk block such that a write of the file is atomic. The checkpoint file is written on each fsync operation of the translog and records the number of operations written, the current translog's file generation, its fsynced offset in bytes, and other important statistics.」

注意最后那个设计理由——**checkpoint 文件小于一个磁盘块，所以写它是原子的**。这一句解释了为什么需要一个独立的 `.ckp` 而不是把元数据塞在日志文件尾部：追加写无法原子地更新文件头，而「小于一个块」的独立小文件可以。

代际滚动的触发条件写在注释里：「When the current translog file reaches a certain size (`INDEX_TRANSLOG_GENERATION_THRESHOLD_SIZE_SETTING`), or when a clear separation between old and new operations (upon change in primary term), the current file is reopened for read only and a new write only file is created.」两个条件：**体积阈值**与**主分片任期变化**。任期变化也滚，是因为换了主之后操作的语义边界清楚了，旧代可以更早被裁掉。

还有一个防止「错配引擎」的机制：从 2.0 起每个提交里都记 `TRANSLOG_UUID_KEY`，注释写「This UUID is used to prevent accidental recovery from a transaction log that belongs to a different engine.」——**恢复时不看文件名看 UUID**，这是数据目录被手工拷贝过之后仍然安全的唯一办法。

## 怎么实现的

写路径。`Translog.add(Operation)` 先 `writeHeaderWithSize(out, operation)` 拿到头字节，然后用 `Serialized.create(header, source, new CRC32())` 组一条带校验和的记录；进 `readLock` 后校验 `operation.primaryTerm() > current.getPrimaryTerm()` 直接抛 `IllegalArgumentException`（**任期只能单调不减**），再委托 `current.add(serialized, operation.seqNo())`。`TranslogWriter.add` 转调 `addRecord`：**先检查 `bufferedBytes >= forceWriteThreshold` 就地 `writeBufferedOps`**，再进同步块把字节写进 `RecyclerBytesStreamOutputStream` 缓冲、累加 `totalOffset`、更新 `minSeqNo` / `maxSeqNo`、把 seqNo 加进 `nonFsyncedSequenceNumbers`，最后返回 `new Translog.Location(generation, offset, operation.length())`。所以「写入」这一步只是**进缓冲**，落盘是另一件事。

落盘路径。`TranslogWriter.sync()` 只有一行 `syncUpTo(Long.MAX_VALUE, SequenceNumbers.UNASSIGNED_SEQ_NO)`，注释写「any exception during the sync process will be interpreted as a tragic exception and the writer will be closed before raising the exception」。`syncNeeded()` 判三件事全部相同才算不用同步：`totalOffset != lastSyncedCheckpoint.offset`、`globalCheckpointSupplier.getAsLong() != lastSyncedCheckpoint.globalCheckpoint`、`minTranslogGenerationSupplier.getAsLong() != lastSyncedCheckpoint.minTranslogGeneration`。**全局检查点与最小代际也是同步内容**——不只是字节，还有元数据。

`Translog.newSnapshot(fromSeqNo, toSeqNo)` 在 `readLock` 下做三件事：收集所有满足 `reader.getCheckpoint().minSeqNo <= toSeqNo && fromSeqNo <= reader.getCheckpoint().maxEffectiveSeqNo()` 的读者，各自 `newSnapshot()`，再包成 `MultiSnapshot` 并最终套一层 `SeqNoFilterSnapshot`。`newMultiSnapshot` 里有个关键动作：`onClose = acquireTranslogGenFromDeletionPolicy(snapshots[0].generation)`——**快照一建立就锁住最小代际，防止用着用着文件被裁掉**。`acquireRetentionLock()` 是同一件事的显式版本，注释直白：「Acquires a lock on the translog files, preventing them from being trimmed」，释放时顺手 `trimUnreferencedReaders()` 与 `closeFilesIfNoPendingRetentionLocks()`。

refresh。`InternalEngine.refresh(source)` 转发到 `refresh(source, SearcherScope.EXTERNAL, true)`；`maybeRefresh` 走同一个三参数版本但 `block=false`。三参数版本的注释交代了两件事：「both refresh types will result in an internal refresh but only the external will also pass the new reader reference to the external reader manager」、「even though we maintain 2 managers we really do the heavy-lifting only once. the second refresh will only do the extra work we have to do for warming caches etc.」——**两个 reader manager 共用一次重活**。锁顺序也有讲究：先拿 `engineResetLock` 的读锁，再拿 refresh 锁，注释解释是为了避免等待写锁的线程被 refresh 监听器阻塞。

flush。`flushHoldingLock` 的门槛是四选一：`hasUncommittedChanges()` 为真、`force` 为真、`shouldPeriodicallyFlush()` 为真、或 `getProcessedLocalCheckpoint()` 大于上个提交里记的 `LOCAL_CHECKPOINT_KEY`。第四条注释解释：「the local checkpoint information in the last commit is stale, which slows down future recoveries」——**即使没有新文档，检查点过期也要提交**。真正干活是顺序的：`translog.rollGeneration()` → `commitIndexWriter` → `refresh("version_table_flush", SearcherScope.INTERNAL, true)` → `translog.trimUnreferencedReaders()`。roll 在 commit 之前，因为提交里要写下新的 translog 代际；refresh 在 commit 之后，因为「we need to refresh in order to clear older version values」。

`shouldPeriodicallyFlush` 两个条件：`getFlushThresholdSize(totalDiskSpace)` 与 `getFlushThresholdAge()`。前者是**按磁盘总量算的相对阈值**而不是固定值——大盘小盘自动适配。

安全提交点的选择在 `CombinedDeletionPolicy`，类注释说「this policy will delete index commits whose max sequence number is at most the current global checkpoint except the index commit which has the highest max sequence number among those」。实现是 `indexOfKeptCommits`：从最新提交往前扫，`expectedTranslogUUID` 与提交里记的 `TRANSLOG_UUID_KEY` 不一致就 `return i + 1`（UUID 变了说明再往前不属于同一份日志）；`maxSeqNoFromCommit <= globalCheckpoint` 就 `return i`；扫到底返回 0，注释补充「If an index was created before 6.2 or recovered from remote, we might not have a safe commit」。

`RefreshListeners` 是 refresh 的「按需触发」入口。`addOrNotify(location, listener)` 先看 `lastRefreshedLocation != null && lastRefreshedLocation.compareTo(location) >= 0`——**已经可见就当场回调**。否则进同步块：若没有 `refreshForcers` 且 `roomForListener` 允许，就把监听器挂进 `locationRefreshListeners` 返回 false；否则「No free slot so force a refresh and call the listener in this thread」，直接 `forceRefresh.run()` 并回调 true。所以「等刷新」永远不会无限排队——**排不下就自己触发一次**。`afterRefresh` 里把候选分成两组：`location.compareTo(currentRefreshLocation) <= 0` 的立刻 fire，其余在锁内塞回列表（若已关闭则强行 fire），最后 `fireListeners` / `fireCheckpointListeners` / `failCheckpointListeners`。

## 关键取舍

**源码事实：** `Translog` 类注释写明 checkpoint 文件「is designed to fit in a single disk block such that a write of the file is atomic」，并引入 `TRANSLOG_UUID_KEY` 防「recovery from a transaction log that belongs to a different engine」。`TranslogWriter.addRecord` 在 `bufferedBytesBeforeAdd >= forceWriteThreshold` 时就地写缓冲；`syncNeeded` 比较 offset、globalCheckpoint、minTranslogGeneration 三项。`Translog.newSnapshot` 的 `MultiSnapshot` 关闭回调来自 `acquireTranslogGenFromDeletionPolicy`。`InternalEngine.refresh` 有三参数版本，注释说明「we really do the heavy-lifting only once」。`flushHoldingLock` 的四条件判断与 `rollGeneration → commit → refresh → trimUnreferencedReaders` 顺序都在方法体内。`CombinedDeletionPolicy.indexOfKeptCommits` 从末尾倒扫并在 UUID 不匹配时 `return i + 1`。

**架构推论：** 独立的 `.ckp` 小文件是「用原子单块写换掉文件头原地更新」——**能靠结构保证的一致，不要靠协议保证**。

**架构推论：** 同步判据包含 globalCheckpoint 与 minTranslogGeneration，说明「持久化」的对象不只是字节，**还包括被别人观测的元数据**。少同步其中一项，恢复时 checkpoint 就会说谎。

**架构推论：** `addOrNotify` 在没空位时直接强制刷新，是把「队列满」从错误变成退路。**有界的等待队列必须以「自己做一次」作为兜底**，否则就是延迟炸弹。

**架构推论：** flush 门槛把「本地检查点过期」算作理由，是把「未来恢复要重放多少」的代价前移成当前的写放大。**这笔账要算给读者而不是自己**。

**而有一处主核明显更强：** 主核的 WAL 每条记录带 `lsn`/`prev_lsn`/`xid`/`before`+`after` 双镜像与 crc32，且 `src/wal/wal.h` 明确区分 `WAL_ABORT`（回滚还没做）与 `WAL_ABORT_DONE`（前像已用掉、这份可以扔），日志截断的前提就建立在这条区分上。Elasticsearch 的 translog 记录的是**前滚操作**（index/delete 的源），没有前像、没有 undo 链，所以它只能「重放」不能「回滚」——主核那套在支持事务回滚上明显更强。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `refresh` / `shouldPeriodicallyFlush` | 可见性切换与周期提交判据 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `flushHoldingLock` | 四条件门槛与 roll→commit→refresh→trim 顺序 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `rollTranslogGeneration` / `trimUnreferencedTranslogFiles` | 代际滚动与无用代回收 |
| `server/src/main/java/org/elasticsearch/index/shard/RefreshListeners.java` | `RefreshListeners` / `addOrNotify` | 按需刷新与监听器排队/兜底 |
| `server/src/main/java/org/elasticsearch/index/shard/RefreshListeners.java` | `beforeRefresh` / `afterRefresh` / `fireListeners` | 刷新前后快照与分组回调 |
| `server/src/main/java/org/elasticsearch/index/shard/IndexShard.java` | `IndexShard` / `refresh` / `refreshListeners` | 分片级刷新入口与监听器持有 |
| `server/src/main/java/org/elasticsearch/index/translog/Translog.java` | `Translog` / `shouldRollGeneration` | 代际滚动阈值判定 |
| `server/src/main/java/org/elasticsearch/index/translog/Translog.java` | `syncNeeded` / `acquireRetentionLock` / `newSnapshot` | 同步判据、保留锁与范围快照 |
| `server/src/main/java/org/elasticsearch/index/translog/TranslogWriter.java` | `TranslogWriter` / `sync` / `syncUpTo` | 缓冲写与 fsync 落地 |
| `server/src/main/java/org/elasticsearch/index/engine/CombinedDeletionPolicy.java` | `CombinedDeletionPolicy` / `findSafeCommitPoint` / `getSafeCommitInfo` | 安全提交点选择与对外暴露 |

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)
- [Near real-time search 与 refresh](https://www.elastic.co/guide/en/elasticsearch/reference/current/near-real-time.html)
- [Translog 索引设置](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-translog.html)
- [Lucene IndexDeletionPolicy](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/IndexDeletionPolicy.html)

## 与主核 / AI 的关系

主核 `engine/db/` 的耐久性链条是 `src/wal/wal.c` + `wal_hdr.c` + `wal_group.c` + `src/wal/recovery.c` + `src/storage/pager.h` 的 `rec_lsn`；Elasticsearch 是 translog + Lucene commit + `CombinedDeletionPolicy`。两边都在回答「崩溃之后从哪里接着来」。

**其一，检查点要能被原子写。** 主核页头 `H_LSN` 只有 4 字节、`Pager` 用 `rec_lsn` 区分「最后一次改动」与「自上次刷盘以来第一次改动」；Elasticsearch 用单块 `.ckp`。**agent 的断点续传状态也该落成一个能一次性写清的小文件**，而不是散在多个大文件尾部。

**其二，让快照持有「不许删」的证据。** `MultiSnapshot` 关闭时才释放代际引用，`acquireRetentionLock` 是同一思路的显式版。**agent 读长文档/长表时要先拿到保留凭证**，否则并发清理会让读到一半的数据消失。

**其三，等待要有兜底。** `addOrNotify` 排不进队列就自己触发刷新。**agent 的限流队列满时应当同步降级执行**，而不是抛「忙」。

**其四，把「可见」与「耐久」分成两个开关。** refresh 管可见、flush 管耐久，两者频率差两个数量级。**agent 的写缓存也该分两层**：一层让人看得见、一层保证不丢。

**而有一处主核明显更强：** 主核 WAL 带 `before` 镜像，能在恢复期把未提交事务**回滚**掉（靠 `WAL_ABORT_DONE` 区分状态）；Elasticsearch 的 translog 只有前滚操作，所以副本恢复只能重放、不能撤销。**agent 的写操作日志若要支持「撤销一次错误工具调用」，就必须留前像**。
