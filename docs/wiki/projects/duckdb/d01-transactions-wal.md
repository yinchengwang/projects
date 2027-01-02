---
project: duckdb
feature: transactions-wal
title: 撤销缓冲与预写日志
page_type: feature
schema_version: 2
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
<figure class="wiki-viz" data-viz="duckdb-d01-transactions-wal" data-kind="flow-chart" data-title="撤销缓冲与预写日志：UndoBuffer 的三种消费与 WAL 的 size/checksum/data 记录"></figure>

## 一句话职责


`DuckTransaction` 把事务状态、`UndoBuffer` 与 `WriteAheadLog` 串成提交/回滚协议，撤销条目同时服务回滚与 WAL 记录。

DuckDB 单文件数据库的事务层：每个战斗持有 UndoBuffer，更新/删除时把旧版本记成撤销条目，它同时服务回滚恢复、并发读者的版本可见性与旧版本的回收边界；提交时 DuckTransaction::Commit 依次做存储层提交、把变更作为 size+checksum+data 记录写进 WAL、消费撤销条目；WAL 头写版本、header_id 与 checkpoint iteration 且刻意不做校验和以便旧读取器解析版本。

## 先讲个场景

你打开一个单文件的 DuckDB 数据库，开始一个事务：先往表里插入几千行，再更新其中几行，然后执行一条 `ROLLBACK`。数据库必须做到：这些改动对别的连接从未可见；回滚之后表的数据与事务开始前完全一样。如果改成 `COMMIT`，那些改动就该在进程崩溃后仍然通过日志重放回来。

DuckDB 是单文件嵌入式数据库，没有独立的后台进程，事务的实现比 PostgreSQL 轻。它的做法是：每个事务持有一个撤销缓冲（undo buffer），写一行时把「这次变更之前的状态」作为一条撤销条目记下来；提交时把变更写进预写日志（WAL），并让撤销缓冲里那些只为回滚而存在的旧版本尽快可以回收；回滚时倒着走一遍撤销条目，把旧版本恢复回去。事务的并发靠 MVCC（多版本）：读者看到的是它开始时的版本，写者留下的旧版本由别的事务的撤销条目保护着，直到所有可能需要它的读者都结束。

这一页讲两件事：`UndoBuffer` 这条「一次记录、三种用途」的链，以及 `WriteAheadLog` 怎样用「长度、校验和、负载」的记录格式与三种头部标识符来持久化并回放。

## 数据结构长什么样


### `UndoBuffer` 的成员与条目

`UndoBuffer`（`src/include/duckdb/transaction/undo_buffer.hpp`）的成员：`DuckTransaction &transaction`、`UndoBufferAllocator allocator`（成块分配撤销条目，不逐条 `new`）、`ActiveTransactionState active_transaction_state`、`idx_t cleaned_up_entries`（已清理条目数，部分清理失败后可继续）。它提供 `struct IteratorState { BufferHandle handle; optional_ptr<UndoBufferEntry> current; data_ptr_t start; data_ptr_t end; bool started; }` 用于遍历。

一条撤销条目由 `CreateEntry(UndoFlags type, idx_t len)` 分配：头部记 `type`（`UNDO_INSERT`、`UNDO_DELETE`、`UNDO_UPDATE`、`UNDO_CATALOG`、`UNDO_ATTACH` 等）与长度，后面是负载（旧版本的元组数据或操作参数）。`UndoFlags` 枚举在 `include/duckdb/common/enums/undo_flags.hpp`。

### `UndoBufferProperties` 与 `ChangesMade`

`struct UndoBufferProperties { idx_t estimated_size; bool has_updates, has_deletes, has_catalog_changes, has_dropped_entries; }` 由 `GetProperties()` 返回。`ChangesMade()` 判断本事务是否有任何变更（`!ChangesMade()` 时 `Commit` 直接返回）。

### WAL 的记录与头

`WriteAheadLog`（`write_ahead_log.hpp`）有 `Initialize`、`WriteHeader`，以及 `WriteCreateTable`、`WriteDropTable`、`WriteCreateView`、`WriteInsert`、`WriteDelete`、`WriteUpdate` 等写入方法与静态 `Replay(Context&, StorageManager&, path)`。WAL 文件的头部由 `WriteHeader` 写三项：WAL 版本、与数据库文件匹配的 `header_id`、与数据库文件匹配的 `checkpoint iteration`。每条记录是 `uint64_t size`、`uint64_t checksum`、再跟 `size` 字节的数据；数据先序列化到 `memory_stream`，再 `Checksum(data, size)` 算校验和。

### 撤销条目里的负载长什么样

撤销缓冲里的每一条记录由头部与负载组成。头部很短：一个字节量级的类型标记，说明这条记录对应的是插入、删除、更新、目录变更还是附加数据库等操作；紧接着是该条目的长度，方便遍历时跳过不认识的类型或快速走到下一条。负载的内容由类型决定：更新类条目要能恢复旧值，于是它至少保留旧版本的元组字节、以及它原来属于哪个事务、什么时候被改的；删除类条目保留被删行的旧版本；插入类条目通常只需记下行标识，因为回滚的做法就是把这一行重新删掉。所有这些条目由同一个分配器按块划出，块随事务结束或清理一并释放，因此单条撤销条目不需要单独申请内存，也没有逐条释放的开销。

### 三种遍历方向

对这条条目链的消费有三种方向。提交时按正向遍历：把每一条翻译成对应的日志写入调用（插入写成日志的插入记录、删除写成删除记录、目录变更写成建表删表等），并为已提交版本打上可见性标记。回滚时逆序遍历：后记的条目先撤销，这样对同一行的多次修改就会先撤最近的一次、再撤更早的一次，逐步恢复到事务开始前的样子。清理时再一次按正向遍历：按给定的最低可见边界判断每条旧版本是否还需要保留，不需要的释放其内存并递增已清理条目的计数，这样一次清理中途失败时下次可以从断点继续，而不是从头再扫。

## 机制是什么


DuckDB 是单文件嵌入式数据库，事务实现比 PG 轻，但仍有清晰的提交面。`DuckTransaction` 持有 `transaction_id` / `commit_id` 与 `UndoBuffer`；`Commit` 先调用 `storage->Commit(context, commit_state)`，成功后再 `undo_buffer.Commit(iterator_state, commit_info)`；`Rollback` 先 `storage->Rollback()` 再 `undo_buffer.Rollback()`。`Commit` 开头若 `!ChangesMade()` 就直接返回空错误——没有变更的事务不做任何刷盘。

`UndoBuffer` 是这套机制的枢纽。`CreateEntry(UndoFlags type, idx_t len)` 分配一条撤销记录；`WriteToWAL(WriteAheadLog &wal, ...)` 把同一批条目写进 WAL；`Commit`/`Rollback` 是同一链表的两种消费方式；`Cleanup(lowest_visibility_bound)` 在没有更早事务需要看见旧版本时回收。注释层面的语义是「写日志、提交、回滚共享条目」，避免维护两份独立数据结构。

`WriteAheadLog` 负责持久化：头文件声明 `Initialize`、`WriteHeader`、大量 `WriteCreateTable`/`WriteDropTable`/`WriteCreateView` 等目录变更方法，以及 `Replay(Context&, StorageManager&, path)` 静态回放入口。

### 为什么单文件数据库也必须有 MVCC

DuckDB 常被嵌入到同一进程里的多个线程或连接共享使用。若写者在改一行时直接覆盖旧版本，任何正在读这一行的读者要么看到半改的值，要么阻塞。MVCC 让每个事务看到它开始时的快照：写者生成新版本、旧版本由撤销条目保存；读者按自己的事务开始时间选择可见版本。由于写与读在不同版本上进行，二者互不阻塞。撤销条目同时承担了三件事：它是回滚的依据、是并发读者看旧版本的依据、也是「哪些内存可以回收」的判断依据。

## 怎么实现的



`DuckTransaction::Commit`（`:278`）设置 `commit_id = commit_info.commit_id`，构造 `CommitDropState drop_state(block_manager)` 并挂到 `commit_info.drop_state`，然后在 try 块里依次 `storage->Commit(...)` 与 `undo_buffer.Commit(...)`；若 `debug_force_commit_failure` 打开则抛异常，验证失败路径。提交失败时 `ErrorData` 被返回给上层，transaction 状态不会误标为已提交。

`WriteAheadLog` 的记录格式在 `write_ahead_log.cpp` 附近：序列化到 `memory_stream` 后，`auto checksum = Checksum(data, size)`，然后写入 `uint64_t size`、`uint64_t checksum`，最后写数据；加密数据库走 `FlushEncrypted()`，额外写 nonce 并把 checksum 放进临时缓冲一起加密。**先长度、再校验和、再负载**的格式让回放时能跳过损坏记录。

`WriteHeader`（`:247`）明确写三步：版本标记、匹配数据库文件的 `header_id`、匹配数据库文件的 `checkpoint iteration`。注释特意说「we explicitly do not checksum the header, as it contains the version entry」——版本头必须能被不依赖旧版本校验算法的读取器解析。

`UndoBuffer::WriteToWAL` 把 undo entry 转成 WAL 记录，因此目录变更（`CatalogSet::CreateEntry` 里把旧 entry 压入事务 undo buffer）也能通过同一 WAL 恢复。

### 写路径上的 undo 与 WAL

更新一行时，存储层的更新函数在写入新版本之前先 `UndoBuffer::CreateEntry(UNDO_UPDATE, ...)` 得到一块条目空间，把旧值（以及行标识、所属事务等）写进去；删除一行类似（条目类型 `UNDO_DELETE`，保存被删的旧版本）；插入一行则记 `UNDO_INSERT`（记录本事务插入了这一行，回滚时删掉）。这些条目被追加到 undo 缓冲的条目链上。提交时 `WriteToWAL(wal, commit_state)` 遍历这些条目，把它们翻译成 WAL 记录：插入对应 `WriteInsert`、删除对应 `WriteDelete`、更新可能写成删除加插入或专用记录，目录变更加 `WriteCreateTable` 等。然后 `Commit(iterator_state, info)` 再遍历一次，把已经提交的事务状态标记进旧版本头部，使其他读者可以据此判断可见性，并把不再需要的条目留给 `Cleanup`。

### 事务管理器如何决定可见性边界

事务开始时从全局事务标识计数器领一个编号，同时记下当时的时间（或等价的事务编号），此后它读某个版本时先比较该版本的所属事务是否已提交、提交时间是否不晚于自己的开始。全局最低可见边界的计算方式是：所有活跃事务的开始时间中最小的那个（以及已提交事务的编号）；任何早于这个边界的旧版本都不可能被任何仍活跃或未来开始的事务看到，因此可以被清理。事务管理器在每次提交或回滚后重新计算这个边界，并通知各事务对象的撤销缓冲做清理。这一机制与 PostgreSQL 的 xmin/xmax 思路相近，但由于 DuckDB 把旧版本放在 undo 缓冲而不是堆表里，清理的对象是 undo 条目及其持有的旧元组内存。

## 一次操作里数据怎么变


### 一次 UPDATE 从写道 COMMIT 的状态变化

事务 T 开始时记录开始时间。执行 `UPDATE t SET v = 2 WHERE id = 1`：

1. 存储层定位到 `id = 1` 的元组（旧值 `v = 1`），写出新版本 `v = 2`；同时通过 `UndoBuffer::CreateEntry` 记下一条撤销条目，内容是恢复旧版本所需的信息（旧值及其所属事务）。
2. 此时 T 自己读 `id = 1` 看到 `v = 2`（本事务未提交写优先）；其他事务的读者根据版本的提交时间判断，看到的仍是旧版本。旧版本的内存由 undo 条目保护，不能被回收。
3. `COMMIT`：`DuckTransaction::Commit` 设 `commit_id`、准备 `CommitDropState`；`storage->Commit` 完成存储层提交；`undo_buffer.WriteToWAL` 把这次变更写成 WAL 的一条记录（`size + checksum + data`）；`undo_buffer.Commit` 让旧版本可以按可见性边界回收。提交时间戳写入后，其他新开始的事务读到 `v = 2`。
4. 若改为 `ROLLBACK`：`storage->Rollback` 与 `undo_buffer.Rollback` 逆序撤销 undo 条目——把 `id = 1` 恢复为旧值 `v = 1`；undo 条目作废，数据库回到事务前状态。

### 崩溃后重放时数据一步步变成什么样

进程在若干事务已提交但还没检查点之前崩溃，数据库文件里只有较早检查点时的数据。重启打开数据库时先读 WAL：读头部三项，确认 WAL 版本，核对 header identifier 与数据库文件相同，并看记录的检查点迭代号是否与数据库文件一致——若 WAL 属于更早的检查点，它就与现在文件不匹配、应被忽略。检查通过后，从头逐条读记录：读长度、读校验和、读同样长度的数据并核算校验和，通过则把这条变更应用到存储层：建表记录恢复目录项，插入记录把行写回对应的列段，删除记录把行标记删除，等等。遇到损坏或截断的记录就停下，已经成功应用的记录保留；一条事务的原子性由记录内容与重放顺序保证。全部回放完后数据回到崩溃前最后一次提交的状态，随后可以执行一个新的检查点把变更合并进主文件并截断 WAL。

## 边界与常见误解


1. **「DuckDB 的事务就是写 WAL」——不是。** WAL 负责崩溃恢复的持久性；原子性、隔离性靠 undo 缓冲与 MVCC 可见性；回滚根本不写 WAL。
2. **「没有变更的事务也会写一条 WAL 记录」——不会。** `Commit` 开头 `!ChangesMade()` 就直接返回。
3. **「WAL 头部有校验和」——没有。** 注释明说头不校验和，因为头里包含版本号，必须能被不依赖正确版本解析算法的读取器读出来；校验只在每条记录级别做。
4. **「WAL 记录是先数据后长度」——是先长度、再校验和、再负载。** `size` 与 `checksum` 各 8 字节在前，数据在后。
5. **「回滚靠重写旧值到表」——是通过撤销条目逆序恢复。** `Rollback` 调 `storage->Rollback` 与 `undo_buffer.Rollback`，由 undo 条目驱动。
6. **「已提交的旧版本马上就能释放」——不一定。** 只要还有更早开始的事务可能需要看到旧版本（可见性边界之内），旧版本与 undo 条目就必须保留，由 `Cleanup(lowest_visibility_bound)` 决定何时回收。

7. **「检查点只是把内存刷盘」——它还负责截断 WAL。** 检查点把数据合并进数据库主文件后，旧 WAL 里对应的变更不再需要重放；检查点迭代号随之递增，新 WAL 头里记的就是新的迭代号，回放时据此判断 WAL 是否仍属于当前检查点之后。
8. **「WAL 记录可以没有校验和」——每条记录都有。** 八字节长度之后紧跟八字节校验和，再后才是负载；只有文件头刻意不校验，因为它要能被不依赖正确版本解析算法的旧读取器读出版本号后决定是否继续。

## 关键取舍


**源码事实：** `src/transaction/duck_transaction.cpp` 的 `if (!ChangesMade())` 注释「no need to flush anything if we made no changes」；`:297` 先 `storage->Commit(...)` 再 `undo_buffer.Commit(...)`；`:342` 的 `Rollback` 先 `storage->Rollback()` 再 `undo_buffer.Rollback()`。`src/storage/write_ahead_log.cpp` 起写「checksum over the entry」再写 `uint64_t size`、`uint64_t checksum`；`:254` 注释列出 WAL 头部包含的三项，并说「we explicitly do not checksum the header, as it contains the version entry」。

**架构推论：** undo 条目同时驱动提交、回滚、WAL，减少结构重复，但要求三个消费者严格按同一顺序遍历；任何一处顺序错误都会破坏可恢复性。**空事务短路**避免无谓 WAL 写入，对嵌入式短事务很关键。

**架构推论：** WAL 头不校验是版本兼容的刻意选择——读取器必须先能读版本才能知道用什么校验；这是一种「自描述前置」的协议设计。

**而有一处主核明显更强：事务可观测与隔离级别。** 主核 `src/txn/mvcc.c` 提供 `mvcc_snapshot` / `mvcc_visible`，`wal.c` 有 `wal_flushed_lsn`、`wal_truncate`、`wal_group.c` 的组提交，且 xid 显式传参（CLAUDE.md 规定「xid 必须显式传参」）。DuckDB 的 WAL/undo 是嵌入式单文件风格，没有暴露等价的 LSN/快照诊断接口。

### 撤销缓冲 vs 版本链：把旧版本放哪里

PostgreSQL 把旧版本留在堆表里、靠 VACUUM 清理；DuckDB 是列式存储，原地覆盖或追加到列段时会把旧值单独记在 undo 缓冲里。前者读者沿元组链回溯，后者读者通过「本地存储 + undo」判断该行是否被本事务改过、否则读存储中的版本。列式存储的代价是更新不便宜（要改写列段），所以 undo 缓冲承担了回滚与并发可见性的主要负担；换来的是扫描路径可以直接按段读列、无需沿版本链逐条回溯，向量化扫描的效率得以保持。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/transaction/duck_transaction.hpp` | `DuckTransaction` | 事务状态 |
| `src/transaction/duck_transaction.cpp` | `Commit` / `Rollback` | 提交与回滚 |
| `src/include/duckdb/transaction/undo_buffer.hpp` | `UndoBuffer` | 撤销条目链表 |
| `src/include/duckdb/storage/write_ahead_log.hpp` | `WriteAheadLog` | WAL 写入与回放 |

### 符号与文件对应

- `src/include/duckdb/transaction/duck_transaction.hpp`、`src/transaction/duck_transaction.cpp`：`DuckTransaction`、`Commit`、`Rollback`。
- `src/include/duckdb/transaction/undo_buffer.hpp`、`src/transaction/undo_buffer.cpp`：`UndoBuffer`、`CreateEntry`、`WriteToWAL`、`Commit`、`Rollback`、`Cleanup`、`RevertCommit`。
- `src/include/duckdb/storage/write_ahead_log.hpp`、`src/storage/write_ahead_log.cpp`：`WriteAheadLog`、`Initialize`、`WriteHeader`、`Replay`、各 `Write*` 方法、`FlushEncrypted`。
- `src/include/duckdb/transaction/transaction_manager.hpp`：`TransactionManager` 的提交、可见性与清理逻辑。

## 参考



- [DuckDB 源码：duck_transaction.cpp](https://github.com/duckdb/duckdb/blob/main/src/transaction/duck_transaction.cpp)
- [DuckDB 源码：write_ahead_log.cpp](https://github.com/duckdb/duckdb/blob/main/src/storage/write_ahead_log.cpp)
- [DuckDB 源码：undo_buffer.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/transaction/undo_buffer.hpp)
- [PostgreSQL WAL 文档](https://www.postgresql.org/docs/current/wal-internals.html)

- [DuckDB 文档：事务与并发控制概述](https://duckdb.org/docs/stable/connect/concurrency)
- [DuckDB 源码：duck_transaction.cpp](https://github.com/duckdb/duckdb/blob/main/src/transaction/duck_transaction.cpp)
- [DuckDB 源码：write_ahead_log.cpp](https://github.com/duckdb/duckdb/blob/main/src/storage/write_ahead_log.cpp)

- [DuckDB 文档：并发控制与事务隔离说明](https://duckdb.org/docs/stable/connect/concurrency)
- [DuckDB 源码：undo_buffer.hpp 的 UndoBuffer 接口](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/transaction/undo_buffer.hpp)
- [DuckDB 源码：write_ahead_log.cpp](https://github.com/duckdb/duckdb/blob/main/src/storage/write_ahead_log.cpp)

## 与主核 / AI 的关系

主核 `engine/db/` 的事务与 WAL 明显更接近 PostgreSQL：`src/wal/wal.c` 提供 `wal_append_xid(w, type, xid, page_id, slot, ...)`、`wal_fsync`、`wal_flushed_lsn`、`wal_truncate`，`src/wal/wal_group.c` 有 `WAL_GROUP_COMMIT_MAX 128` 的组提交；`src/txn/mvcc.c` 的 `mvcc_snapshot` / `mvcc_visible` 给出快照可见性，且 CLAUDE.md 规定「xid 必须显式传参，不得藏进共享对象」。DuckDB 的 `UndoBuffer` 把提交、回滚、WAL 统一到同一条条目链表，结构紧凑，但可观测面窄——没有等价的 LSN 查询、快照诊断接口，也没有 `pg_locks` 风格的活动事务视图。

**有一处主核明显更强：事务可诊断。** 主核的 `wal_nrecords`、`wal_last_lsn`、`wal_flushed_lsn` 让 agent 能回答「日志刷到哪了」；DuckDB 的 `WriteAheadLog::GetTotalWritten()` 只有字节数，缺少语义级 LSN。另一方面，DuckDB 的 WAL 头部「版本头不校验」与「长度+校验和+负载」格式是自描述协议的范例，主核的 WAL 记录格式更偏向页级物理日志。PG 的 `pg_stat_activity` 能查活动事务，两者都没有完整对应。

对 agent 工程最直接的价值有五条。其一，**日志格式要自描述**：版本头必须能被不知道旧校验算法的读取器解析。其二，**提交与回滚顺序必须对称**：先 storage 后 undo，两侧步调一致。其三，**空事务要短路**：`!ChangesMade()` 直接返回，避免无谓刷盘。其四，**LSN/快照要能查询**：agent 的持久化流水线需要「刷到哪一步」的语义级进度。其五，**内置错误注入点**：`debug_force_commit_failure` 让恢复路径可测，agent 的关键事务流程也应有可控失败点。
