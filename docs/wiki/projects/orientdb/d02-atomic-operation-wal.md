---
project: orientdb
feature: atomic-operation-wal
title: 原子操作与写前日志 LSN
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/atomicoperations/OAtomicOperationsManager.java
    symbols: [OAtomicOperationsManager, executeInsideAtomicOperation, startAtomicOperation, endAtomicOperation, getCurrentOperation, acquireReadLock, releaseReadLock]
  - path: core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/atomicoperations/OAtomicOperation.java
    symbols: [OAtomicOperation, getOperationUnitId, loadPageForWrite, loadPageForRead, addDeletedRidBag, commitChanges, rollbackInProgress]
  - path: core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/wal/OWriteAheadLog.java
    symbols: [OWriteAheadLog, MASTER_RECORD_EXTENSION, WAL_SEGMENT_EXTENSION, logAtomicOperationStartRecord, logAtomicOperationEndRecord, cutTill, addCutTillLimit, getFlushedLsn, begin, end]
  - path: core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/wal/OLogSequenceNumber.java
    symbols: [OLogSequenceNumber, getSegment, getPosition, compareTo]
  - path: core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/wal/OAtomicUnitStartRecord.java
    symbols: [OAtomicUnitStartRecord, isRollbackSupported, serializedSize, getId]
---
## 一句话职责

把一组页修改包进原子单元（atomic operation），用 WAL 记录开始/结束与页更新，并以 LSN 追踪刷盘点与可裁剪边界；不解释 SQL、不做事务投票、不生成查询计划。

## 机制是什么

OrientDB 的本地 paginated 存储有两层持久性机制：上层乐观事务协调记录与索引变更，下层原子操作保证一批页修改要么全落盘要么全回滚。`OAtomicOperationsManager` 是入口：`startAtomicOperation` 开始一个单元，`endAtomicOperation` 结束，`executeInsideAtomicOperation` 自动包装回调，`getCurrentOperation` 暴露当前线程的操作；`acquireReadLock`/`releaseReadLock` 与 `freezeAtomicOperations` 控制并发。

`OAtomicOperation` 是单元的接口，能力面很宽：`getOperationUnitId` 给单元编号，`loadPageForWrite`/`loadPageForRead` 在单元上下文里取页，`addDeletedRidBag` 记录删除的 ridbag，`addFile`/`deleteFile`/`truncateFile` 管文件生命周期，`addLockedObject`/`lockedObjects` 收集锁，`rollbackInProgress`/`commitChanges` 决定最终走向，`addDeletedRecordPosition`/`getBookedRecordPositions` 处理页内槽位预留。接口方法多说明原子单元不只是 WAL 包装，还是页与文件操作的上下文对象。

WAL 侧 `OWriteAheadLog` 定义日志格式：`MASTER_RECORD_EXTENSION = ".wmr"`、`WAL_SEGMENT_EXTENSION = ".wal"`，`begin`/`end` 取 LSN 边界，`logAtomicOperationStartRecord`/`logAtomicOperationEndRecord` 写单元首尾，`log(WriteableWALRecord record)` 写任意记录，`flush` 落盘，`getFlushedLsn` 返回已刷 LSN。`cutTill`、`addCutTillLimit`、`removeCutTillLimit` 控制裁剪：`cutTill(lsn)` 的注释明确「in many cases smaller portion of WAL may be cut」，且受 protected part 限制。

`OLogSequenceNumber` 把位置表示为 (segment, position) 二元组，`getSegment`/`getPosition`/`compareTo` 让 LSN 可比较。`OAtomicUnitStartRecord` 有 `isRollbackSupported`、`serializedSize`、`getId`，说明 WAL 记录自身知道自己是否支持回滚。

## 怎么实现的

`OAtomicOperationsManager.executeInsideAtomicOperation` 是模板方法：开始单元 → 执行回调 → 成功则 `endAtomicOperation`，异常则回滚。这保证了索引分裂、页分配等复合修改不会半途留下不一致页。`startAtomicOperation` 把新单元放进线程上下文，`getCurrentOperation` 让下层组件（如 SBTree、`OPaginatedClusterV2`）拿到同一个单元并把它持有的页变更累计进去。

`OAtomicOperation.commitChanges(OWriteAheadLog writeAheadLog)` 是提交终点：它把单元内的页变更写成 WAL 记录并返回结束 LSN。`rollbackInProgress()` 标记回滚状态，配合 `addLockedObject`/`lockedObjects` 在结束时释放锁。`loadPageForWrite` 把取到的页登记进单元，确保修改被 WAL 跟踪；`releasePageFromWrite` 在单元结束时统一处理。

`OWriteAheadLog` 的裁剪纪律值得注意：`addCutTillLimit` 可以注册多个保护 LSN，取最小值作为上限，防止 checkpoint 未完成时裁掉仍需要的日志；`getFlushedLsn` 让恢复逻辑知道从哪里开始重放。`OAtomicUnitStartRecord.isRollbackSupported` 则让某些不可回滚的操作在 WAL 里显式标记，恢复时采取不同策略。

## 关键取舍

**源码事实：** `OAtomicOperationsManager` 提供 `executeInsideAtomicOperation`/`startAtomicOperation`/`endAtomicOperation`/`getCurrentOperation`/`acquireReadLock`；`OAtomicOperation` 接口有 `getOperationUnitId`、`loadPageForWrite`/`loadPageForRead`、`addDeletedRidBag`、`commitChanges`、`rollbackInProgress`。`OWriteAheadLog` 定义 `.wmr`/`.wal` 扩展名、`logAtomicOperationStartRecord`/`EndRecord`、`cutTill`/`addCutTillLimit`/`getFlushedLsn`；`OLogSequenceNumber` 用 segment+position 表示 LSN；`OAtomicUnitStartRecord` 有 `isRollbackSupported`。

**架构推论：** 原子单元作为页操作的上下文对象，让 WAL 记录与页变更在同一处归集，避免散落各组件。

**架构推论：** 保护 LSN 机制把「日志可裁」与「checkpoint 进度」解耦，恢复安全由显式下限保证。

**架构推论：** `isRollbackSupported` 让 WAL 记录携带能力位，恢复策略可按记录类型分派。

**而有一处主核明显更强：** 主核 `engine/db/` 的 wal 层只依赖 common，且编译门禁是 `-Werror` 零警告；OrientDB 的 WAL 与原子操作深嵌 storage，接口虽清晰但缺少独立分层门禁。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/atomicoperations/OAtomicOperationsManager.java` | `OAtomicOperationsManager` | 原子单元生命周期管理 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/atomicoperations/OAtomicOperationsManager.java` | `executeInsideAtomicOperation` / `getCurrentOperation` | 模板包装与上下文暴露 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/atomicoperations/OAtomicOperation.java` | `OAtomicOperation` | 单元接口 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/atomicoperations/OAtomicOperation.java` | `loadPageForWrite` / `commitChanges` / `rollbackInProgress` | 页登记、提交、回滚 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/wal/OWriteAheadLog.java` | `OWriteAheadLog` / `WAL_SEGMENT_EXTENSION` | WAL 接口与文件扩展名 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/wal/OWriteAheadLog.java` | `cutTill` / `addCutTillLimit` / `getFlushedLsn` | 裁剪与刷盘水位 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/wal/OLogSequenceNumber.java` | `OLogSequenceNumber` / `compareTo` | LSN 表示与比较 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/wal/OAtomicUnitStartRecord.java` | `OAtomicUnitStartRecord` / `isRollbackSupported` | 单元起始记录与回滚能力 |

## 参考

- [Write-ahead logging 维基百科](https://en.wikipedia.org/wiki/Write-ahead_logging)
- [SQLite WAL 模式文档](https://www.sqlite.org/wal.html)
- [PostgreSQL WAL 文档](https://www.postgresql.org/docs/current/wal-intro.html)
- [OrientDB 存储 internals 文档](https://orientdb.com/docs/3.2/internals/Storage)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 wal/txn 分层，本机制给出五条 agent 工程启示。

**其一，用模板方法包住复合修改。** `executeInsideAtomicOperation` 保证页修改不会半途落盘；agent 的多步工具调用也应包在统一事务上下文里。

**其二，日志裁剪要有显式保护水位。** `addCutTillLimit` 取多个下限的最小值；agent 的日志压缩同样要防止删掉仍被回放需要的片段。

**其三，LSN 用 (segment, position) 可比较结构。** `OLogSequenceNumber.compareTo` 让恢复顺序明确；agent 的事件序号也应全局可比较。

**其四，能力位写进记录本身。** `isRollbackSupported` 让恢复策略按记录类型分派；agent 的事件也应携带可重试/可回滚标记。

**其五，分层门禁要可执行。** 主核的 wal 层只依赖 common，OrientDB 的 WAL 深嵌 storage；agent 系统应把日志抽象独立出来，便于替换实现。

**而有一处主核明显更强：** 主核的 wal 层有独立分层与 `-Werror` 编译门禁，OrientDB 的原子操作/WAL 虽设计完整但与 storage 强耦合，改动正确性更依赖人工审查。
