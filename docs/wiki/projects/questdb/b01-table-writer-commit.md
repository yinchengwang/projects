---
project: questdb
feature: table-writer-commit
title: TableWriter 与 commit 协议
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/io/questdb/cairo/TableWriter.java
    symbols: [TableWriter, o3Commit, commit00, enforceTtl, reconcileOptimisticPartitions]
  - path: core/src/main/java/io/questdb/cairo/TxWriter.java
    symbols: [TxWriter, TX_OFFSET_TXN_64, setPartitionParquet, commitPartitionRange]
  - path: core/src/main/java/io/questdb/cairo/CommitMode.java
    symbols: [CommitMode, ASYNC, SYNC, NOSYNC, ADAPTIVE, appliesColumnSync]
  - path: core/src/main/java/io/questdb/cairo/TxnScoreboard.java
    symbols: [TxnScoreboard, acquireTxn, getMinSeqTxn, releaseTxn]
  - path: core/src/main/java/io/questdb/cairo/O3PartitionJob.java
    symbols: [O3PartitionJob, processPartition, partitionUpdateSinkAddr]
---
## 一句话职责

`TableWriter` 是一张表的**唯一写者**：它在内存里持有各列的追加游标、当前分区边界与未提交行数，`commit()` 时把内存段刷进列文件、更新列版本、最后发布一个新的 `_txn` 事务号——这一刻之前读者看不到新行，这一刻之后所有新读者都能看到。它不决定数据先落 WAL 还是直接落表（那是 `WalWriter` 与表类型的事），也不决定去重（那是 `cairo/DedupColumnCommitAddresses` 与 C++ dedup 例程的事）。它只回答一个问题：**「一批已追加的行，怎么在崩溃安全的约束下变成读者可见的一个新版本」。**

## 机制是什么

**写入是「先追加、后提交」两段。** 追加期只动内存映射游标与未提交计数，不碰 `_txn`；`commit()` 才把游标位置、分区行数、最小/最大时间戳写进 `_txn`，并把 `txn` 自增（`putLong(TX_OFFSET_TXN_64, ++txn)`）。所以「未提交」在这一层不是 MVCC 版本链，而是**文件里已经写入但元数据还没指过去的一段尾巴**。

**事务文件有快慢两条提交路径。** `TxWriter.commit` 里有个显式优化：当 `prevRecordStructureVersion == recordStructureVersion && prevRecordBaseOffset > 0`，即「本次只是往最后一个分区追加行」时，只需要改 `TX_OFFSET_MAX_TIMESTAMP_64` 与 `TX_OFFSET_TRANSIENT_ROW_COUNT_64` 两个字段并自增 txn；否则走 `commitFullRecord` 重写整个记录（含分区表、列版本、symbol count 等）。这条快路径把常见情形的元数据写量从「重写一整块」降到「改三个字」。

**乱序写入（O3）是一条独立路径。** `commit0` 先看 `hasO3()`：有乱序段就调 `o3Commit(o3MaxLag)`，它可能返回 `true`（noop，只把 `committedMasterRef` 前移）或走 `O3PartitionJob` 的合并流程。`o3MaxLag` 是「这段乱序数据允许滞留多久」的上界，滞留在内存 lag 里的行不算提交。

**四种 commit mode 决定刷盘强度。** `CommitMode` 里 `ASYNC = 0`、`SYNC = 1`、`NOSYNC = 2`、`ADAPTIVE = 3`，默认值是 `NOSYNC`。`appliesColumnSync(commitMode)` 只在 `SYNC` 或 `ASYNC` 时返回真——注释写得很清楚：`SYNC` 阻塞到持久、`ASYNC` 发 `msync(MS_ASYNC)`、`NOSYNC` 从不刷；而 `ADAPTIVE` 返回假，因为「它的 WAL 是持久的，durable epoch 加 `(epoch.seqTxn, frontier]` 的重放会在崩溃后重建已应用文件」。

**读者保护靠 TxnScoreboard 而不是引用计数。** `TxnScoreboard` 是「每表一本读者登记簿」：读者活跃时 `acquireTxn` 占一个槽，写者与清理作业用 `getMinSeqTxn` 问出「还在被用的最老事务」，从而判断哪些旧分区目录可以删。接口里还有两个特殊槽 `EPOCH_ID_A` / `EPOCH_ID_B` 交替钉住两个 save point 代，保证 O3 重写留下的旧版本在被回收前始终有人保护。

## 怎么实现的

**`commit0` 的骨架是一条「先检查前提交状态」的直线。** 依次：`checkDistressed()`（写者是否已进入不可恢复状态）、重置物理写入计数、若 `o3InError` 直接 `rollback()` 返回、若有半行（`masterRef & 1`）就 `rowCancel()`；然后若 `inTransaction()`：有 O3 就先 `o3Commit`，并在 `o3MaxLag > 0` 时调 `reconcileOptimisticPartitions()` 修正「刚建的分区其实在倒数第二个」这种边界；之后算出 `committedRowCount` 与 `rowsAdded`，`commit00(commitMode)`，再 `housekeep(wallClockMicros)` 做 TTL 清理与统计。

**`commit00` 是「发布」这一步的全部内容。** 顺序是固定的五步：`updateIndexes()`（把本事务新增行补进索引）→ `syncColumns(commitMode)`（按 commit mode 刷列文件）→ `columnVersionWriter.commit()` → `txWriter.setColumnVersion(...)` → `commitTxWriterAndPublishPendingPostingSealPurges(commitMode)`。之后还有一段注释解释为什么要在 flag 真的翻转时才 `publishHasParquetPartitions()`：元数据缓存写锁是全局的，每次提交都抢会与每个查询的元数据读串行化。

**索引与数据的刷盘是分开的但不脱节。** 索引在 `updateIndexes()` 阶段先更新，刷盘时 `BitmapIndexWriter.commit()` 跟着 `indexCommitMode` 走 `CommitMode.appliesColumnSync` 判断——`ADAPTIVE` 下「发布但不刷盘」，与列文件同一档。这保证「索引说有这行」与「数据有这行」不会一个持久一个不持久。

**失败要能被下一次调用发现，而不是静默吞掉。** `commit(long o3MaxLag, int commitMode)` 的外层 catch 在 `engine.isDataSyncFailureFatal(failure)` 为真时把 `distressed` 置位并交给引擎处理，然后 `CairoException.rethrowCleanupFailure` 抛出。同一文件另一处注释把这个设计说透了：命令队列会吞异常、失败的 O3 提交只会置 `o3InError`，如果不置 `distressed`，「属主的下一次 `commit()` 会无声地回滚掉它，行丢了而 commit 却报成功」——所以进入 distressed 后，属主的下一次调用必须失败。

**TTL 与分区删除在提交尾巴上做。** `enforceTtl()` 与 `housekeep` 用提交时刻的墙钟去比分区时间边界，超期的分区被整个删掉——这一步能安全执行的前提正是 `TxnScoreboard` 已经告诉我们「没有读者还钉在那些旧事务上」。

## 关键取舍

**源码事实：** `TxWriter.commit` 有「只改两个 offset」的快路径，`commit0` 的 O3 分支通过 `o3Commit(o3MaxLag)` 的返回值区分 noop 与真提交；`CommitMode.DEFAULT = NOSYNC`，`appliesColumnSync` 只认 `SYNC`/`ASYNC`，`ADAPTIVE` 明确不刷已应用文件；`commit00` 的五步顺序固定，`publishHasParquetPartitions()` 只在 flag 翻转时抢全局元数据锁；`TxnScoreboard` 用 `EPOCH_ID_A`/`EPOCH_ID_B` 两个槽交替钉住 save point 代。

**架构推论：**
- **「未提交 = 文件尾巴 + 元数据指针未前移」是极简的原子性方案。** 不需要 undo log：提交失败只要不写 `_txn`，那段尾巴就永远不可见（后续写入会覆盖它）。代价是读者不能读「最新」——它只能读到某个事务号对应的状态。
- **快路径把元数据写量降到常数，但要求结构版本没变。** 这是典型的「用一个前置条件换一条指令路径」，判断条件（`prevRecordStructureVersion`）本身必须被每次结构变更正确维护，否则快路径会漏写。
- **commit mode 是四档而不是两档。** 之所以需要 `ADAPTIVE`，是因为 WAL 表可以把「持久性」转移到 WAL 段上，表本身可以不刷；`appliesColumnSync` 这一个布尔函数就承载了这个设计判断。
- **读者保护选用「登记簿 + 最小事务」而不是引用计数。** 登记簿的槽位是固定数组，读者只需占位不需维护每文件的计数，写者问一次最小即可；代价是 `getMinSeqTxn` 需要一次扫描，且必须在一个稳定的 `_txn` 视图上调用（接口注释明确要求）。
- **distressed 是一次性熔断。** 一旦进入就不再接受写入，避免「半数落盘」被后续提交掩盖。

**而有一处主核明显更强：** 主核 `engine/db/` 的事务在 `txn/mvcc.c` 与 `txn/txn.c` 里是**显式 xid + 可见性判定**：每个元组（或页）带 xid，可见性由「已提交区间」判断，回滚由 `txn/vacuum.c` 清理——一条写入从 BEGIN 到 COMMIT 的状态机写在同一层，读者能读到自己的写（read-your-writes）也有明确规则。QuestDB 的 `_txn` 是「文件指针快照」，读者只能看到某个已发布的整体版本，**没有事务内可见性、没有回滚到指定 save point 的语义**（`TxnScoreboard` 的两个 EPOCH 槽只是保护物理文件不被删，不是事务回滚点）。此外主核有 `wal/wal.c` + `wal/recovery.c` 的通用重放，而 QuestDB 的直写表路径没有 redo——它靠「未提交尾巴不可见」这一条就不需要了，但也失去了「部分提交后继续」的能力。

## 源码落点

- `core/src/main/java/io/questdb/cairo/TableWriter.java` —— `commit()` 公有入口、`commit(long, int)` 的 distressed 熔断、`commit0` 的分支骨架（`o3InError` / `masterRef & 1` / `hasO3()` / `reconcileOptimisticPartitions` / `housekeep`）、`commit00` 的五步发布顺序、`o3Commit(long o3MaxLag)` 的返回语义、`enforceTtl`、`updateIndexes`。
- `core/src/main/java/io/questdb/cairo/TxWriter.java` —— `commit(int, ObjList)` 的快路径（只改 `TX_OFFSET_MAX_TIMESTAMP_64` 与 `TX_OFFSET_TRANSIENT_ROW_COUNT_64`）、`commitFullRecord`、`commitPartitionRange`、`setPartitionParquet` / `setPartitionParquetFileSize`、`TX_OFFSET_TXN_64` 的自增写。
- `core/src/main/java/io/questdb/cairo/CommitMode.java` —— `ASYNC` / `SYNC` / `NOSYNC` / `ADAPTIVE` 四档、`DEFAULT = NOSYNC`、`appliesColumnSync`、`structuralCommitMode`。
- `core/src/main/java/io/questdb/cairo/TxnScoreboard.java` —— `acquireTxn` / `releaseTxn` / `getMinSeqTxn` / `hasEarlierTxnLocks` / `copyReaderSeqTxns`、`EPOCH_ID_A` / `EPOCH_ID_B` / `CHECKPOINT_ID` 三个特殊槽、`RANGE_FREE` / `RANGE_HELD_BY_EPOCH` / `RANGE_HELD_BY_OTHER` 三态。
- `core/src/main/java/io/questdb/cairo/O3PartitionJob.java` —— `processPartition` 的长参数表（`srcOooLo` / `srcOooHi` / `o3TimestampMin` / `srcDataMax` / `partitionUpdateSinkAddr` 等）、parquet 分支的 `munmap` 生命周期、`Vect.mergeTwoLongIndexesAsc` 的调用点。

## 参考

- [QuestDB 官方文档：提交延迟与 WAL](https://questdb.com/docs/concept/wal/)
- [GitHub：questdb/questdb](https://github.com/questdb/questdb)
- [QuestDB 官方文档：乱序写入与 O3](https://questdb.com/docs/concept/out-of-order-commit/)

## 与主核 / AI 的关系

主核 `engine/db/` 的提交是一条显式状态机（xid → 可见性 → vacuum），QuestDB 的提交是「文件尾巴 + 元数据指针前移」。这个对照给 agent 五条工程启示：

1. **「不发布即不可见」是最省的原子性方案，但它要求读者只认元数据。** QuestDB 靠不写 `_txn` 让半截数据不可见；主核 `txn/mvcc.c` 靠 xid 比对达到同样效果但能支持更复杂的可见性。若 agent 要在主核里加新写入路径，务必确认「读者是否可能绕过元数据看到尾巴」——这是这条方案的唯一裂缝。
2. **熔断标志必须比异常更持久。** `TableWriter` 的 `distressed` 存在的原因很具体：命令队列吞异常、O3 失败只置 `o3InError`，所以必须有一个**跨调用存活**的标志来否掉后续提交。主核里对应的位置是 `db_internal.h` 的错误传播路径，同样要保证「一次致命失败后，这个句柄不再接受写入」。
3. **快路径的前置条件要能被证伪。** `TxWriter.commit` 的快路径靠 `prevRecordStructureVersion` 判断「结构没变」；这个字段一旦维护错，快路径会漏写分区表。给主核加类似优化时，前置条件应当是**可从状态推导**的，而不是靠调用方自觉。
4. **持久性等级要能落到 syscall 上，而不是一个枚举。** `appliesColumnSync` 把四档 mode 直接映射到「刷 / 不刷」，`ADAPTIVE` 的不刷理由写在注释里（WAL 持久 + epoch 重放）。主核 `wal/` 若引入类似的「惰性应用」模式，必须同时给出重放区间，否则不刷盘就没有兜底。
5. **删旧文件前要问「还有谁在用」。** `TxnScoreboard.getMinSeqTxn` 是这一问的实现，且接口注释要求调用方「从同一个稳定的 `_txn` 视图读出 `currentTableTxn` 与 `currentSeqTxn`」。主核 `txn/vacuum.c` 的清理同样依赖「最老活跃事务」，agent 在改清理逻辑时最容易漏的正是「这一问的读是否原子」。
