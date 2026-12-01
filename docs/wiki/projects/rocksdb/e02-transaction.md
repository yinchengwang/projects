---
project: rocksdb
feature: transaction
title: 悲观事务与锁管理
page_type: feature
schema_version: 1
refs:
  - path: utilities/transactions/transaction_base.cc
    symbols: [TransactionBaseImpl, TryLock, GetForUpdate, Put]
  - path: utilities/transactions/pessimistic_transaction.cc
    symbols: [PessimisticTransaction, PessimisticTransactionDB, TryLock]
---

## 一句话职责

把一组写入包成带锁、带快照、带保存点的事务，逐步加锁并校验快照后再提交到 DB。

## 机制是什么

**RocksDB 核心是 KV 引擎，事务是可选的 `utilities/transactions/` 组件**。它定义在 `TransactionDB` 之上，提供 ACID 语义中的原子性、隔离性与（有限）持久性。

**分两层实现**：

- **`TransactionBaseImpl`**（`transaction_base.cc`）是策略无关的公共层：持有 `WriteBatchWithIndex`（写在事务私有索引里、未提交）、保存点栈、锁跟踪器 `tracked_locks_`、快照。它实现 `Put` / `Delete` / `Merge` / `Get` / `GetForUpdate` / `GetIterator`，这些方法都先 `TryLock` 再操作，并把写入追加到事务私有 batch。
- **`PessimisticTransaction`**（`pessimistic_transaction.cc`）在此之上加悲观锁、死锁检测、锁超时、prepare/commit 阶段。另外还有 `OptimisticTransaction` 与 `WritePreparedTxn` 变体。

**核心是「写自己的 batch，读自己的索引」**：事务对 key 的写入先进 `WriteBatchWithIndex`，读时先查自己 batch（未提交读自己的写）、再查 DB（带快照）。**这是事务语义在 KV 引擎上最自然的落地方式**。

**锁的粒度是「点锁」与「范围锁」**：`tracked_locks_->IsPointLockSupported()` 决定能否查点锁状态；否则退化为只记「是否加过锁」的近似。

**`TransactionOptions` 决定事务形态**：`lock_timeout`、`deadlock_detect`、`deadlock_detect_depth`、`max_write_batch_size`、`skip_concurrency_control`、`write_batch_track_timestamp_size`。`Initialize` 里 `lock_timeout_ = txn_options.lock_timeout * 1000`，未设置则回落到 DB 级默认；`deadlock_timeout_us_ = std::min(txn_options.deadlock_timeout_us, lock_timeout_)`——**注释「deadlock timeout should be lower than lock timeout」把「死锁检测必须先于锁超时触发」变成代码约束**。

**事务变体们共享公共层**：`OptimisticTransaction`、`WritePreparedTxn`、`WriteUnpreparedTxn` 都继承 `TransactionBaseImpl`，差异在锁策略与两阶段提交的实现方式。**「策略变体只覆盖差异」让公共层足够稳定**。

## 怎么实现的

**`PessimisticTransaction::Initialize`（`pessimistic_transaction.cc`（第 62 行））分配事务 ID**：如果配置的 lock manager 支持范围锁，就用 `reinterpret_cast<TransactionID>(this)`（**对象地址当 ID，因为范围锁管理器自己按对象身份索引**）；否则 `GenTxnID()` 用全局 `std::atomic<TransactionID> txn_id_counter_.fetch_add(1)`。**「两种 ID 来源」说明范围锁管理器与点锁管理器对 ID 的语义要求不同**。

**`TryLock`（第 1152 行）是锁逻辑的核心**，流程很讲究：

1. `assert(!assume_tracked || !do_validate)` —— 两个参数不能同时为真；
2. `if (UNLIKELY(skip_concurrency_control_)) return s;` —— 跳过并发控制时可完全不加锁；
3. 查已跟踪锁状态：`previously_locked = status.locked`，并计算 `lock_upgrade = previously_locked && exclusive && !status.exclusive`；
4. 只在「没加过锁」或「需要升级」时才真正 `txn_db_impl_->TryLock(this, cfh_id, key_str, exclusive)`；
5. `SetSnapshotIfNeeded()` 惰性取快照；
6. 若需要校验快照，调用 `ValidateSnapshot(column_family, key, &tracked_at_seq)`——**校验必须在锁之后**（注释明确「This must be done after we locked the key」），否则会漏掉加锁瞬间的并发写；
7. 校验失败要回滚刚加的锁：若是升级就降级回共享锁，否则 `UnLock`。

**「加锁 → 校验快照 → 失败回滚锁」这个三步顺序是悲观事务的正确性骨架**。`tracked_at_seq` 记录「已知该 key 未被修改的最早序号」，作为后续同 key 重复加锁的免检提示（注释说明这是 heuristic，「only as a hint to avoid actual check for conflicts」）。

**`TrackKey`（在 `transaction_base.cc` 中由 `Put` / `GetForUpdate` 间接调用）** 把 key 与 `tracked_at_seq` 记入 `tracked_locks_`，并统计加锁次数——**为了让 `RollbackToSavePoint` 能判断「这个锁是不是本保存点内加的、能否安全释放」**。

**`Prepare()` / `Commit()`（第 591 / 682 行）** 把事务私有 batch 转成一次底层 `WriteBatch` 提交。`CommitBatch`（第 542 行）负责把索引里的写入转成普通 batch；只有全部成功才把状态从 `STARTED` 推进。**两阶段的必要性在于：prepare 之后崩溃可以恢复已 prepare 的事务（WritePrepared 变体）**。

**保存点是栈**：`SetSavePoint` 压栈，`RollbackToSavePoint` 依据锁跟踪器的加锁计数撤销「本保存点内新增的锁」与写入。**「保存点与锁计数绑定」是回滚能精确到锁的原因**。

**`skip_concurrency_control_` 是一条捷径**：`TryLock` 首行 `if (UNLIKELY(skip_concurrency_control_)) return s;`——配置允许时完全不加锁，把并行控制交给调用方。**「把并发控制变成可关闭的能力」说明锁是可选组件而非内核必需**。

## 关键取舍

**源码事实：** `utilities/transactions/pessimistic_transaction.cc`（1383 行）第 32 行 `std::atomic<TransactionID> PessimisticTransaction::txn_id_counter_(1)`，第 34 行 `GenTxnID`，第 62 行 `Initialize` 在范围锁管理器下用 `reinterpret_cast<TransactionID>(this)` 否则 `GenTxnID()`，第 1152 行 `TryLock` 含 `assert(!assume_tracked || !do_validate)`、`UNLIKELY(skip_concurrency_control_)` 短路、`lock_upgrade` 计算、`SetSnapshotIfNeeded()`、`ValidateSnapshot`（注释「This must be done after we locked the key」）与失败时的锁回滚，第 542 行 `CommitBatch`、第 591 行 `Prepare`、第 682 行 `Commit`。`utilities/transactions/transaction_base.cc` 定义 `TransactionBaseImpl` 的 `TryLock` / `GetForUpdate` / `Put`。

**架构推论：** 「事务写私有 batch、读私有索引」把未提交写与已提交数据隔离，**隔离性来自数据结构而非锁粒度**。

**架构推论：** 「加锁后才校验快照」是悲观锁的正确顺序，**顺序一错就会出现写丢失**。

**架构推论：** 「范围锁用对象地址当 ID」说明锁管理器需要与事务生命周期绑定的身份，**ID 语义取决于锁管理器的索引方式**。

**架构推论：** 「保存点绑定锁计数」让回滚精确到锁，**副作用必须可逆登记**。

**而有一处主核明显更强：「事务可见性可查询与可裁决」。** 主核的 `txn/mvcc.c` 用 `xmin/xmax` 与事务快照表支撑可见性判断，并能通过系统视图回答「哪些事务在等锁、谁阻塞谁」；RocksDB 的锁跟踪是事务私有的，**全局等待图只在死锁检测时临时构造，没有常驻可查询的锁视图**（对比主核 `common/lockstat.c`）。

对 agent 工程最直接的价值有五条。其一，**「写私有缓冲、读合并视图」**：agent 的未提交计划与已生效状态分开。其二，**「先加锁后校验」**：并发修改要先获取互斥再验证版本。其三，**「失败要回滚已获取的资源」**：锁、租约、临时文件都要能撤销。其四，**「副作用可逆登记」**：回滚精确度来自登记粒度。其五，**「等待关系要可查询」**：agent 的多任务阻塞链要能可视化。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `utilities/transactions/transaction_base.cc` | `TransactionBaseImpl` | 策略无关的事务公共层 |
| `utilities/transactions/transaction_base.cc` | `TryLock` | 锁状态查询与加锁委托 |
| `utilities/transactions/transaction_base.cc` | `GetForUpdate` | 读并加写锁 |
| `utilities/transactions/transaction_base.cc` | `Put` | 写入事务私有 batch |
| `utilities/transactions/pessimistic_transaction.cc` | `PessimisticTransaction` | 悲观事务（锁 + 死锁检测） |
| `utilities/transactions/pessimistic_transaction.cc` | `PessimisticTransactionDB` | 事务型 DB 实现 |
| `utilities/transactions/pessimistic_transaction.cc` | `TryLock` | 加锁、快照校验与失败回滚 |

## 参考

- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [PessimisticTransaction 源码](https://github.com/facebook/rocksdb/blob/main/utilities/transactions/pessimistic_transaction.cc)
- [RocksDB Wiki: Transactions](https://github.com/facebook/rocksdb/wiki/Transactions)
- [PostgreSQL 事务隔离文档](https://www.postgresql.org/docs/current/transaction-iso.html)

## 与主核 / AI 的关系

RocksDB 的悲观事务与主核（多模态数据库内核 `engine/db/`）的 `txn/txn.c` + `txn/mvcc.c` + `common/latch.c` 在「**如何给一组操作加隔离与原子性**」上同构，但架构位置完全不同。

**「插件式事务 vs 内核内事务」是根本差异。** RocksDB 的事务在 `utilities/` 里，核心引擎甚至不知道事务的存在，事务靠「私有 WriteBatch + 锁跟踪器」模拟；主核的 MVCC 与 xid 是内核的一等公民，版本链与可见性判断在存储层内部。**插件式更灵活但语义受限，内核式更强但耦合更深**。

**「加锁后校验快照 vs MVCC 可见性判断」是第二种差异。** RocksDB 的 `TryLock` 必须在锁之后 `ValidateSnapshot`；主核不靠锁保证读已提交，而是靠版本链与 `xmin/xmax` 在读取时判断可见性——**前者是锁 + 校验，后者是无锁多版本**。

**「对象地址当事务 ID vs 显式 xid」是第三种差异。** RocksDB 在范围锁管理器下用 `reinterpret_cast<TransactionID>(this)`；主核显式传 xid 且要求「xid 必须显式传参，不得藏进共享对象」——**显式 ID 更利于日志、恢复与跨进程分析**。

**「保存点锁计数 vs 子事务/回滚点」是第四种差异。** 两者都要登记副作用，主核的纪律是「新入口必须成对 `latch_lock()` / `latch_unlock()`」，让锁生命周期可静态检查。

**而有一处主核明显更强：「全局锁与等待关系可查询」。** 主核有 `common/lockstat.c` 的锁等待统计与系统视图，能回答「谁在等谁、等了多久」；RocksDB 的锁跟踪是事务私有的，**全局等待图只在死锁检测时构造一次，不常驻、不可查询**——对 agent 而言这是关键差距：**多任务卡住时无法回答「谁阻塞了谁」**。

对 agent 工程最直接的价值有五条。其一，**「写私有缓冲、读合并视图」**：未提交计划与已生效状态分开。其二，**「先获取互斥后校验版本」**：并发修改的正确顺序。其三，**「失败回滚已获资源」**：锁、租约、临时文件可撤销。其四，**「副作用可逆登记」**：回滚精度来自登记粒度。其五，**「等待关系可查询」**：阻塞链要可可视化。
