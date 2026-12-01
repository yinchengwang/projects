---
project: duckdb
feature: transactions-wal
title: 撤销缓冲与预写日志
page_type: feature
schema_version: 1
refs:
  - path: src/include/duckdb/transaction/duck_transaction.hpp
    symbols: [DuckTransaction, Commit, Rollback]
  - path: src/transaction/duck_transaction.cpp
    symbols: [DuckTransaction, Commit, Rollback]
  - path: src/include/duckdb/transaction/undo_buffer.hpp
    symbols: [UndoBuffer, CreateEntry, WriteToWAL, Rollback]
  - path: src/include/duckdb/storage/write_ahead_log.hpp
    symbols: [WriteAheadLog, WriteHeader, Initialize]
---
## 一句话职责

`DuckTransaction` 把事务状态、`UndoBuffer` 与 `WriteAheadLog` 串成提交/回滚协议，撤销条目同时服务回滚与 WAL 记录。

## 机制是什么

DuckDB 是单文件嵌入式数据库，事务实现比 PG 轻，但仍有清晰的提交面。`DuckTransaction` 持有 `transaction_id` / `commit_id` 与 `UndoBuffer`；`Commit` 先调用 `storage->Commit(context, commit_state)`，成功后再 `undo_buffer.Commit(iterator_state, commit_info)`；`Rollback` 先 `storage->Rollback()` 再 `undo_buffer.Rollback()`。`Commit` 开头若 `!ChangesMade()` 就直接返回空错误——没有变更的事务不做任何刷盘。

`UndoBuffer` 是这套机制的枢纽。`CreateEntry(UndoFlags type, idx_t len)` 分配一条撤销记录；`WriteToWAL(WriteAheadLog &wal, ...)` 把同一批条目写进 WAL；`Commit`/`Rollback` 是同一链表的两种消费方式；`Cleanup(lowest_visibility_bound)` 在没有更早事务需要看见旧版本时回收。注释层面的语义是「写日志、提交、回滚共享条目」，避免维护两份独立数据结构。

`WriteAheadLog` 负责持久化：头文件声明 `Initialize`、`WriteHeader`、大量 `WriteCreateTable`/`WriteDropTable`/`WriteCreateView` 等目录变更方法，以及 `Replay(Context&, StorageManager&, path)` 静态回放入口。

## 怎么实现的

`DuckTransaction::Commit`（`:278`）设置 `commit_id = commit_info.commit_id`，构造 `CommitDropState drop_state(block_manager)` 并挂到 `commit_info.drop_state`，然后在 try 块里依次 `storage->Commit(...)` 与 `undo_buffer.Commit(...)`；若 `debug_force_commit_failure` 打开则抛异常，验证失败路径。提交失败时 `ErrorData` 被返回给上层，transaction 状态不会误标为已提交。

`WriteAheadLog` 的记录格式在 `write_ahead_log.cpp` 附近：序列化到 `memory_stream` 后，`auto checksum = Checksum(data, size)`，然后写入 `uint64_t size`、`uint64_t checksum`，最后写数据；加密数据库走 `FlushEncrypted()`，额外写 nonce 并把 checksum 放进临时缓冲一起加密。**先长度、再校验和、再负载**的格式让回放时能跳过损坏记录。

`WriteHeader`（`:247`）明确写三步：版本标记、匹配数据库文件的 `header_id`、匹配数据库文件的 `checkpoint iteration`。注释特意说「we explicitly do not checksum the header, as it contains the version entry」——版本头必须能被不依赖旧版本校验算法的读取器解析。

`UndoBuffer::WriteToWAL` 把 undo entry 转成 WAL 记录，因此目录变更（`CatalogSet::CreateEntry` 里把旧 entry 压入事务 undo buffer）也能通过同一 WAL 恢复。

## 关键取舍

**源码事实：** `src/transaction/duck_transaction.cpp` 的 `if (!ChangesMade())` 注释「no need to flush anything if we made no changes」；`:297` 先 `storage->Commit(...)` 再 `undo_buffer.Commit(...)`；`:342` 的 `Rollback` 先 `storage->Rollback()` 再 `undo_buffer.Rollback()`。`src/storage/write_ahead_log.cpp` 起写「checksum over the entry」再写 `uint64_t size`、`uint64_t checksum`；`:254` 注释列出 WAL 头部包含的三项，并说「we explicitly do not checksum the header, as it contains the version entry」。

**架构推论：** undo 条目同时驱动提交、回滚、WAL，减少结构重复，但要求三个消费者严格按同一顺序遍历；任何一处顺序错误都会破坏可恢复性。**空事务短路**避免无谓 WAL 写入，对嵌入式短事务很关键。

**架构推论：** WAL 头不校验是版本兼容的刻意选择——读取器必须先能读版本才能知道用什么校验；这是一种「自描述前置」的协议设计。

**而有一处主核明显更强：事务可观测与隔离级别。** 主核 `src/txn/mvcc.c` 提供 `mvcc_snapshot` / `mvcc_visible`，`wal.c` 有 `wal_flushed_lsn`、`wal_truncate`、`wal_group.c` 的组提交，且 xid 显式传参（CLAUDE.md 规定「xid 必须显式传参」）。DuckDB 的 WAL/undo 是嵌入式单文件风格，没有暴露等价的 LSN/快照诊断接口。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/transaction/duck_transaction.hpp` | `DuckTransaction` | 事务状态 |
| `src/transaction/duck_transaction.cpp` | `Commit` / `Rollback` | 提交与回滚 |
| `src/include/duckdb/transaction/undo_buffer.hpp` | `UndoBuffer` | 撤销条目链表 |
| `src/include/duckdb/storage/write_ahead_log.hpp` | `WriteAheadLog` | WAL 写入与回放 |

## 参考

- [DuckDB 源码：duck_transaction.cpp](https://github.com/duckdb/duckdb/blob/main/src/transaction/duck_transaction.cpp)
- [DuckDB 源码：write_ahead_log.cpp](https://github.com/duckdb/duckdb/blob/main/src/storage/write_ahead_log.cpp)
- [DuckDB 源码：undo_buffer.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/transaction/undo_buffer.hpp)
- [PostgreSQL WAL 文档](https://www.postgresql.org/docs/current/wal-internals.html)

## 与主核 / AI 的关系

主核 `engine/db/` 的事务与 WAL 明显更接近 PostgreSQL：`src/wal/wal.c` 提供 `wal_append_xid(w, type, xid, page_id, slot, ...)`、`wal_fsync`、`wal_flushed_lsn`、`wal_truncate`，`src/wal/wal_group.c` 有 `WAL_GROUP_COMMIT_MAX 128` 的组提交；`src/txn/mvcc.c` 的 `mvcc_snapshot` / `mvcc_visible` 给出快照可见性，且 CLAUDE.md 规定「xid 必须显式传参，不得藏进共享对象」。DuckDB 的 `UndoBuffer` 把提交、回滚、WAL 统一到同一条条目链表，结构紧凑，但可观测面窄——没有等价的 LSN 查询、快照诊断接口，也没有 `pg_locks` 风格的活动事务视图。

**有一处主核明显更强：事务可诊断。** 主核的 `wal_nrecords`、`wal_last_lsn`、`wal_flushed_lsn` 让 agent 能回答「日志刷到哪了」；DuckDB 的 `WriteAheadLog::GetTotalWritten()` 只有字节数，缺少语义级 LSN。另一方面，DuckDB 的 WAL 头部「版本头不校验」与「长度+校验和+负载」格式是自描述协议的范例，主核的 WAL 记录格式更偏向页级物理日志。PG 的 `pg_stat_activity` 能查活动事务，两者都没有完整对应。

对 agent 工程最直接的价值有五条。其一，**日志格式要自描述**：版本头必须能被不知道旧校验算法的读取器解析。其二，**提交与回滚顺序必须对称**：先 storage 后 undo，两侧步调一致。其三，**空事务要短路**：`!ChangesMade()` 直接返回，避免无谓刷盘。其四，**LSN/快照要能查询**：agent 的持久化流水线需要「刷到哪一步」的语义级进度。其五，**内置错误注入点**：`debug_force_commit_failure` 让恢复路径可测，agent 的关键事务流程也应有可控失败点。
