---
project: typedb
feature: transaction-snapshot
page_type: feature
schema_version: 1
refs:
  - path: database/transaction.rs
    symbols: [TransactionRead, TransactionWrite, CommitIntent, TransactionId, open_with_concept_persistence_guarantees]
  - path: storage/snapshot/snapshot.rs
    symbols: [ReadableSnapshot, WritableSnapshot, SnapshotLookupMode, get_in_lookup_mode, visit_writes_in_range]
---
## 一句话职责

`TransactionRead`/`TransactionWrite` 把数据库、快照和四类 manager 组合成事务句柄；`ReadableSnapshot`/`WritableSnapshot` 定义快照的读取模式、写入缓冲与批量访问接口，为上层提供一致的键值视图。

## 机制是什么

`TransactionRead<D>` 持有 `Arc<ReadSnapshot<D>>`、`TypeManager`、`ThingManager`、`FunctionManager`、`QueryManager`、`DatabaseDropGuard<D>`、`TransactionOptions` 与 `TransactionProfile`。`open` 先读 `database.schema`，再调 `open_snapshot_read()`，把 schema 缓存里的 `type_cache`、`thing_statistics`、`function_cache` 分别注入三个 manager，随后释放 schema 读锁。这样事务从打开的一刻就绑定到固定的快照与 schema 视图。

`TransactionWrite<D>` 额外调用 `reserve_write_transaction(schema_lock_acquire_timeout_millis)` 才打开 `WriteSnapshot`，并允许传入 `ConceptPersistenceGuarantees`；其 `DatabaseDropGuard` 绑定 `Database::release_write_transaction`，事务 drop 时自动释放写事务名额。`TransactionId` 由 `snapshot.open_sequence_number()` 与 `snapshot.id()` 组成，事务标识同时编码了版本与快照身份。`CommitIntent` trait 要求 `database_name`、`has_changes`、`commit`，把提交协议抽象成可统一调度的一小段接口。

快照层的 `ReadableSnapshot` 有常量 `IMMUTABLE_SCHEMA`，并要求实现 `open_sequence_number`、`id`、`get`、`iterate_range`、`get_write`、`iterate_writes` 等。`SnapshotLookupMode` 三态 `BufferOnly`、`BufferAndStorage`、`StorageOnly` 让同一次读取可以明确选择只看写缓冲、两者合并或只看底层存储。`WritableSnapshot` 继承 `ReadableSnapshot`，提供 `operations()`/`operations_mut()`、`read_snapshot_before_writes()` 以及 `insert`、`uninsert`、`put`、`delete` 等写入原语；`visit_writes_in_range` 每次最多克隆 `WRITE_BUFFER_READ_LIMIT` 个缓冲写，按键顺序访问，避免一次性展开全部写集。

## 怎么实现的

写快照的 `put` 注释写明：若键已存在，标记为 preexisting insertion，以便在并发 Delete 时升级为 Insert——这正是写写冲突检测在缓冲层的落点。`Write::Insert`、`Write::Put`、`Write::Delete` 三种操作分别进入不同缓冲；`DeleteAction`/`PutAction` 用原子状态标记 Nop 与否，让冲突验证后可以把某些写降级为空操作。

`get_in_lookup_mode` 允许绕过缓冲直接查存储，或只看缓冲不查存储；`get_mapped_in_lookup_mode` 在其上加映射闭包。`iterate_writes_range_limited` 与 `visit_writes_in_range` 配合，用 `last_visited` 与 `RangeStart::ExcludePrefix` 逐块推进，保证缓冲写按键序遍历且内存有界。上层 `TypeManager`/`ThingManager` 所有 schema 与实例读写都通过这些接口落到快照，因此事务隔离的边界就是快照可见性边界。

## 关键取舍

**源码事实：** 写事务先 `reserve_write_transaction` 再开快照；`TransactionId` 由序列号与快照 ID 组成；`SnapshotLookupMode` 有三态；`visit_writes_in_range` 按 `WRITE_BUFFER_READ_LIMIT` 分块；`put` 在键已存在时升级为 preexisting insertion。

**架构推论：**

- 把 schema 缓存注入 manager 后再释放 schema 锁，使整个事务看到一致的类型视图而不长期持锁。
- 三态 lookup 模式让「读自己写」「读已提交」与纯存储诊断共用一套接口。
- 分块遍历写缓冲把内存上界交给常量，适合大事务。

**而有一处主核明显更强：** `engine/db/` 的 `txn.c` 以显式 `xid` 贯穿入口，`latch_lock`/`latch_unlock` 成对，并由 `test_lock_inversion.c` 做锁序门禁；TypeDB 的 `WritableSnapshot` 把 xid 藏在快照/序列机制里，写事务名额由 guard 隐式释放。主核在「锁生命周期与事务号的可审计性」上更强，TypeDB 用 RAII 与接口抽象换取一致性。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `database/transaction.rs` | `TransactionRead` | 只读事务句柄 |
| `database/transaction.rs` | `TransactionWrite` | 写事务句柄与名额预留 |
| `database/transaction.rs` | `CommitIntent` | 统一提交协议 |
| `database/transaction.rs` | `TransactionId` | 序列号 + 快照 ID |
| `database/transaction.rs` | `open_with_concept_persistence_guarantees` | 带保证的写事务打开 |
| `storage/snapshot/snapshot.rs` | `ReadableSnapshot` | 只读视图接口 |
| `storage/snapshot/snapshot.rs` | `WritableSnapshot` | 写缓冲与写入原语 |
| `storage/snapshot/snapshot.rs` | `SnapshotLookupMode` | 三态读取来源 |
| `storage/snapshot/snapshot.rs` | `get_in_lookup_mode` | 按模式读取 |
| `storage/snapshot/snapshot.rs` | `visit_writes_in_range` | 分块遍历缓冲写 |

## 参考

- [TypeDB 文档：事务与快照隔离](https://typedb.com/docs/typedb/concepts/transactions)
- [TypeDB 官方仓库：事务实现](https://github.com/typedb/typedb/blob/master/database/transaction.rs)

## 与主核 / AI 的关系

对 agent 工程有五点启示：事务句柄应集中持有 manager 与快照，避免下游各自打开视图；用 RAII guard 绑定名额释放，能降低忘记释放的风险，但仍需可审计日志；三态读取来源让调试与正常路径共用接口，适合排查写写冲突；按常量分块遍历大写集可控制内存；把提交协议抽成小 trait，便于统一调度不同事务类型。对照 `engine/db/` 显式 `xid` 与成对 latch，TypeDB 更依赖抽象边界；agent 若在长任务中维护多版本状态，应同时借鉴「显式事务标识」与「三态可见性」两种手段，避免只靠隐式的快照语义。
