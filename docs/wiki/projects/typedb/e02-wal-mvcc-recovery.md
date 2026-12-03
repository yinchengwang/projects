---
project: typedb
feature: wal-mvcc-recovery
page_type: feature
schema_version: 1
refs:
  - path: durability/wal.rs
    symbols: [WAL, FsyncThread, sequenced_write, MAX_WAL_FILE_SIZE, RecordIterator]
  - path: storage/isolation_manager.rs
    symbols: [IsolationManager, Timeline, validate_commit, ValidatedCommit, watermark]
  - path: storage/write_batches.rs
    symbols: [WriteBatches, WriteBatch, from_operations]
  - path: storage/recovery/commit_recovery.rs
    symbols: [load_commit_data_from, RecoveryCommitStatus, StatusRecord]
---
## 一句话职责

`WAL` 给每个提交记录分配序号并批量 fsync，`IsolationManager` 在 timeline 上验证并发冲突，`WriteBatches` 把已验证的写集转成 RocksDB 批量写，`load_commit_data_from` 在崩溃后重放提交与状态记录；它不负责查询执行与 schema 定义。

## 机制是什么

`WAL` 持有 `registered_types`、`next_sequence_number: AtomicU64`、`files: Arc<RwLock<Files>>`、`FsyncThread` 与 `FsyncMetrics`。`create`/`load` 都会扫描已有 `RecordIterator` 找到最后一条记录的序号并 `next()`，确保重启后序号连续。`sequenced_write` 先 `increment()` 拿号，再构造 `RawRecord { sequence_number, record_type, bytes }` 写入 files；`unsequenced_write` 复用 `previous()` 的号，用于与已编号记录配套的状态记录。`MAX_WAL_FILE_SIZE = 16 * 1024 * 1024` 限制单文件大小，`request_sync` 则把 fsync 调度给独立线程，允许调用方选择是否等待同步完成。

`IsolationManager` 的核心是 `Timeline`：每个序号对应一个窗口，状态在 Pending/Validated/Applied/Aborted 间迁移。`validate_commit` 把提交记录插入窗口，调用 `validate_all_concurrent` 检查与并发事务的冲突；无冲突则 `set_validated` 并返回 `ValidatedCommit::Write(WriteBatches::from_operations(...), commit_record)`，有冲突则 `set_aborted` 并返回 `ValidatedCommit::Conflict`。`watermark` 只在前缀窗口都完成后推进，保证可见性前沿连续。

`WriteBatches::from_operations` 为每个 keyspace 建一个 `rocksdb::WriteBatch`，把 `Write::Insert`/`Write::Put` 编码成带 `SequenceNumber` 的 `StorageOperation::Insert` 键，`Write::Delete` 编码成 `StorageOperation::Delete` 键；`PutAction::Nop` 与 `DeleteAction::Nop` 会被跳过。键里带序号是 MVCC 多版本落盘的关键：同一逻辑键的不同版本在 RocksDB 中物理隔离。

## 怎么实现的

恢复入口 `load_commit_data_from` 从给定序号开始顺序扫描 durability 记录。`LegacyCommitRecordV1::RECORD_TYPE` 与 `CommitRecord::RECORD_TYPE` 都被解析成 `RecoveryCommitStatus::Pending(commit_record)`；`StatusRecord::RECORD_TYPE` 解出 `commit_record_sequence_number` 与 `was_committed`，若对应提交不存在则跳过，存在则把 Pending 改成 Validated 或 Rejected。首条记录序号必须等于 `start`，否则报 `DurabilityRecordsMissing`，防止从错误的 WAL 位置恢复。

`load_validated`/`load_aborted` 把恢复出的状态灌回 `IsolationManager`，随后 `applied` 在真正落盘后把窗口标为 Applied 并推进 watermark。`fail_point` 宏在 WAL 空目录、部分头、未 flush 记录及恢复部分写等位置埋点，说明恢复路径是用故障注入测试的。

## 关键取舍

**源码事实：** WAL 单文件上限 16 MiB；fsync 交给独立线程；冲突提交返回 `ValidatedCommit::Conflict` 而非阻塞等待；写集按 keyspace 分批；恢复时首条记录序号必须与起点一致；状态记录可以缺席（未配对提交被忽略）。

**架构推论：**

- 冲突即中止让写事务无需等待前驱，代价是调用方必须重试。
- 键内嵌序号使 RocksDB 只承担有序存储，不承担可见性判断。
- 状态记录与提交记录分离，允许「提交已写但状态未写」的崩溃窗口，由恢复逻辑判定为丢弃。

**而有一处主核明显更强：** `engine/db/` 的 `wal_group.c` 有 `wal_group_durable` 明确等待目标 LSN，`db_ckpt.c` 用 `db_wal_all_committed` 与 `catalog_checkpoint_lsn` 建立检查点屏障；TypeDB 的 fsync 由线程调度、是否等待取决于 `request_sync` 参数。主核在「持久化屏障的显式性」上更强，TypeDB 用异步同步换吞吐。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `durability/wal.rs` | `WAL` | WAL 记录写入与序号分配 |
| `durability/wal.rs` | `FsyncThread` | 后台同步线程 |
| `durability/wal.rs` | `sequenced_write` | 带序号记录写入 |
| `durability/wal.rs` | `MAX_WAL_FILE_SIZE` | 单文件 16 MiB 上限 |
| `durability/wal.rs` | `RecordIterator` | WAL 记录顺序迭代 |
| `storage/isolation_manager.rs` | `IsolationManager` | 提交验证与窗口管理 |
| `storage/isolation_manager.rs` | `Timeline` | 序号窗口与状态迁移 |
| `storage/isolation_manager.rs` | `validate_commit` | 冲突检测与验证 |
| `storage/isolation_manager.rs` | `ValidatedCommit` | 验证结果二态 |
| `storage/isolation_manager.rs` | `watermark` | 可见性前沿 |
| `storage/write_batches.rs` | `WriteBatches` | 按 keyspace 的 RocksDB 批量写 |
| `storage/write_batches.rs` | `WriteBatch` | RocksDB 原生批处理 |
| `storage/write_batches.rs` | `from_operations` | 写缓冲到批量写转换 |
| `storage/recovery/commit_recovery.rs` | `load_commit_data_from` | WAL 重放入口 |
| `storage/recovery/commit_recovery.rs` | `RecoveryCommitStatus` | 恢复中的提交状态 |
| `storage/recovery/commit_recovery.rs` | `StatusRecord` | 提交结果状态记录 |

## 参考

- [TypeDB 文档：持久化与事务](https://typedb.com/docs/typedb/concepts/transactions)
- [TypeDB 官方仓库：WAL 实现](https://github.com/typedb/typedb/blob/master/durability/wal.rs)

## 与主核 / AI 的关系

对 agent 工程有五点启示：把序号分配与 fsync 解耦，并让调用方选择是否等待，能兼顾吞吐与确认语义；冲突就中止并让上层重试，比隐式阻塞更容易形成可观测的重试策略；用带序号的物理键实现多版本，可以把可见性判断留给上层快照；提交记录与状态记录分离时要显式定义「未配对」的恢复语义；恢复入口必须校验起始序号，防止从错误位点重放。对照 `engine/db/` 的 `wal_group_durable` 与检查点 LSN 屏障，TypeDB 更异步；agent 若维护可重放日志，应在两者之间按「是否需要强确认」做选择，而不是默认异步。
