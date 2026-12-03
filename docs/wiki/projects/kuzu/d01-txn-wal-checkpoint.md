---
project: kuzu
feature: txn-wal-checkpoint
title: 事务、撤销缓冲与 WAL 检查点
page_type: feature
schema_version: 1
refs:
  - path: src/include/transaction/transaction.h
    symbols: [Transaction, START_TRANSACTION_ID, shouldLogToWAL, shouldAppendToUndoBuffer]
  - path: src/include/transaction/transaction_manager.h
    symbols: [TransactionManager, beginTransaction, checkpointNoLock]
  - path: src/include/storage/undo_buffer.h
    symbols: [UndoBuffer, UndoRecordType, createCatalogEntry, commit]
  - path: src/include/storage/wal/local_wal.h
    symbols: [LocalWAL, logTableInsertion, logCommit]
  - path: src/include/storage/wal/wal.h
    symbols: [WAL, logCommittedWAL, logAndFlushCheckpoint]
  - path: src/include/storage/checkpointer.h
    symbols: [Checkpointer, writeCheckpoint, logCheckpointAndApplyShadowPages]
---
## 一句话职责

用时间戳管理事务可见性，用撤销缓冲支持回滚，用本地→共享 WAL 与影子页检查点完成原子恢复。

## 机制是什么

Kùzu 的事务层只有 4 文件、450 行，是核心目录里最小的。但配合 `storage/wal/`（7 文件）与 `undo_buffer.h`，构成了完整的恢复链路。

`Transaction` 有五种类型：`READ_ONLY`、`WRITE`、`CHECKPOINT`、`DUMMY`、`RECOVERY`。常量 `DUMMY_TRANSACTION_ID = 0`、`DUMMY_START_TIMESTAMP = 0`、`START_TRANSACTION_ID = 1 << 63`——时间戳从高位起步，`TransactionManager` 注释说「Timestamp starts from 1. 0 is reserved for the dummy system transaction」。

事务的两个关键判定：`shouldAppendToUndoBuffer()` 只允许写事务与恢复事务追加撤销记录；`shouldLogToWAL()` 决定是否写 WAL。`commit(wal)` 与 `rollback(wal)` 是唯二的终态操作。

`UndoBuffer` 的 `UndoRecordType` 有五种：`CATALOG_ENTRY`、`SEQUENCE_ENTRY`、`UPDATE_INFO`、`INSERT_INFO`、`DELETE_INFO`。类注释明确「This class is not thread safe, as it is supposed to be accessed by a single thread」——撤销缓冲是事务本地的。`UndoBufferIterator` 提供 `iterate` 与 `reverseIterate`：提交正序处理，回滚反序撤销。

WAL 分两级：`LocalWAL` 是事务本地的内存 writer（`InMemFileWriter`），提供 `logTableInsertion`、`logNodeDeletion`、`logNodeUpdate`、`logRelUpdate`、`logCommit` 等；`WAL` 是共享的持久化 writer，`logCommittedWAL(localWAL, context)` 在提交时把本地记录刷入，`logAndFlushCheckpoint` 写检查点记录。`WALRecordType` 用枚举值编码记录类型（1=BEGIN，2=COMMIT，13=COPY，30=TABLE_INSERTION，254=CHECKPOINT），0 特意保留「to detect cases where we accidentally read from an empty buffer」。

`Checkpointer` 提供 `writeCheckpoint`、`readCheckpoint`、`serializeCatalogAndMetadata`、`logCheckpointAndApplyShadowPages`；`ShadowFile` 用 `shadowPagesMap` 把原始页映射到影子页，checkpoint 时再把影子页应用回主文件。

## 怎么实现的

`TransactionManager::beginTransaction(context, type)` 在 `lastTransactionID` 与 `lastTimestamp` 上分配号；`commit`/`rollback` 是公开入口，内部用 `mtxForSerializingPublicFunctionCalls` 串行化，另有 `mtxForStartingNewTransactions`。`checkpointNoLock` 前面调用 `stopNewTransactionsAndWaitUntilAllTransactionsLeave()` 拿一个 `UniqLock`——先挡新事务、再等活跃事务退出，最后才做检查点。

`UndoBuffer::createCatalogEntry` / `createInsertInfo` / `createDeleteInfo` 等往内存缓冲追加记录；`commit(commitTS)` 时正序应用版本信息，`rollback(context)` 时反序撤销。`UndoMemoryBuffer` 的初始容量是 `KUZU_PAGE_SIZE`，`canFit(size)` 检查剩余空间，满了再分配新 buffer。

`LocalWAL::addNewWALRecord` 把记录序列化进 `InMemFileWriter`；`WAL::logCommittedWAL` 在持有 mutex 的情况下 `addNewWALRecordNoLock` 再 `flushAndSyncNoLock`。注释解释为什么共享 WAL 走普通 writer 而只对 COMMIT/CHECKPOINT 记录单独做校验和：「most writes to the shared WAL will be flushing local WAL (which has its own checksums)」。

`WALReplayer::replay` 按记录类型分派到 `replayCreateCatalogEntryRecord`、`replayTableInsertionRecord`、`replayNodeDeletionRecord` 等十余个方法；`dryReplay` 只反序列化不应用，用于启动前探测 WAL 是否完整。恢复最后 `removeWALAndShadowFiles()` 清理日志与影子文件。

## 关键取舍

**源码事实：** `Transaction::START_TRANSACTION_ID = 1 << 63`；`UndoRecordType` 五种取值；`WALRecordType` 的 0 保留用于探测空缓冲；`WAL` 注释说明本地 WAL 已有校验和，所以共享 WAL 只对 COMMIT/CHECKPOINT 单独算校验和。

**架构推论：** 本地 WAL 让并发事务各写各的内存缓冲，提交时才串行刷入共享 WAL——用提交点串行替代事务全程串行，提高了写并发。

**架构推论：** 撤销缓冲按事务本地、单线程设计，换来无锁追加；`reverseIterate` 让回滚严格按逆序，符合嵌套操作的撤销语义。

**架构推论：** 影子页把「原地覆盖」变成「写新页再原子切换」，checkpoint 与 WAL 配合实现崩溃一致性；代价是主数据文件需要预留两组页组。

**而有一处主核明显更强：`engine/db/` 把 `wal_flushed_lsn`、事务快照与 `pg_locks` 风格锁视图都做成可查询状态，agent 能诊断卡住的事务与未刷盘日志；Kùzu 的 WAL 记录类型与事务状态只在 C++ 枚举里，外部无法查询。** Kùzu 的增益是本地 WAL + 影子页的高并发恢复路径，主核的增益是事务与日志状态可观测。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/transaction/transaction.h` | `Transaction` | 事务状态与终态判定 |
| `src/include/transaction/transaction_manager.h` | `TransactionManager` | 事务生命周期与检查点 |
| `src/include/storage/undo_buffer.h` | `UndoBuffer` | 撤销记录与回滚 |
| `src/include/storage/wal/local_wal.h` | `LocalWAL` | 事务本地日志 |
| `src/include/storage/wal/wal.h` | `WAL` | 共享持久化日志 |
| `src/include/storage/wal/wal_replayer.h` | `WALReplayer` | 恢复重放 |
| `src/include/storage/checkpointer.h` | `Checkpointer` | 检查点与影子页 |

## 参考

- [Kùzu 源码：wal_record.h](https://github.com/kuzudb/kuzu/blob/master/src/include/storage/wal/wal_record.h)
- [ARIES 恢复算法论文](https://dl.acm.org/doi/10.1145/318439.318445)
- [PostgreSQL WAL 文档](https://www.postgresql.org/docs/current/wal-intro.html)

## 与主核 / AI 的关系

对照 `engine/db/`：主核用 `wal_append_xid`+`mvcc_visible` 做可见性判定，并把 `wal_flushed_lsn`、事务快照、`pg_locks` 风格状态暴露为可查询面；Kùzu 用 `Transaction`+`UndoBuffer`+LocalWAL→WAL+影子页构成高并发恢复路径，但状态都封在 C++ 对象里。主核有一处明显更强：**事务可观测性**——agent 能查询卡住的事务与未刷盘日志；Kùzu 不行。

对 agent 工程的启示有五条。其一，**并发写各记各的日志**：本地 WAL 把串行点推迟到提交。其二，**撤销要严格逆序**：嵌套操作只能反序回滚。其三，**原子切换用影子页**：避免原地覆盖的半写状态。其四，**预留记录类型 0 探测空缓冲**：小设计能抓到大 bug。其五，**事务与日志状态要可查询**：主核的 `wal_flushed_lsn` 提醒我们，agent 的可靠性诊断依赖底层状态面。
