---
project: arangodb
feature: rocksdb-transaction
title: RocksDB 事务状态与提交回滚
page_type: feature
schema_version: 1
refs:
  - path: arangod/RocksDBEngine/RocksDBTransactionState.cpp
    symbols: [RocksDBTransactionState, beginTransaction, commitTransaction, abortTransaction]
  - path: arangod/StorageEngine/TransactionState.cpp
    symbols: [TransactionState, useCollections]
---
## 一句话职责

把 AQL/REST 层的写事务绑定到 RocksDB 的事务方法上，用 begin/useCollections/commit/abort 四段状态机协调锁、缓存事务、统计与 WAL 写入。

## 机制是什么

**事务状态是 ArangoDB 写路径的总控。** `RocksDBTransactionState`（`arangod/RocksDBEngine/RocksDBTransactionState.cpp`）继承通用 `TransactionState`，`beginTransaction(hints)` 先把 hints 保存（注释明确「set hints before useCollections」），再 `co_await useCollections()`：只读事务直接调用且不计时，写事务用 `TRI_microtime()` 统计锁等待时间到 `stats._lockTimeMicros` 与 `_lockTimes`。失败则 `updateStatus(ABORTED)`，成功则 `RUNNING` 并累加读写事务计数。**「读路径省掉时钟调用」是热路径上的精细优化**。

**事务启动还绑定三类外部资源。** 一是 `_manager.registerTransaction(id(), isReadOnlyTransaction(), isFollowerTransaction())` 返回 `_counterGuard`，用于全局事务计数；二是 maintainer 模式下 `_manager.history().insert(*this)` 记录事务历史供测试；三是 `manager->beginTransaction(_cacheTx, isReadOnlyTransaction())` 开启缓存事务，`_cacheTx.term` 必须是 `kInvalidTerm`。**「事务 ID + 历史 + 缓存 term 三者一起建立」保证后续提交/回滚能对称清理**。

**提交是异步 thenValue 链。** `commitTransaction(activeTrx)` 断言状态为 RUNNING 且是主事务，经 `TRI_IF_FAILURE("TransactionWriteCommitMarker")` 故障注入后 `doCommit()`，成功后 `updateStatus(COMMITTED)`、`cleanupTransaction()`（删除事务）、累加提交计数；失败则自动 `abortTransaction(activeTrx)`。源码注释坦诚地留了一个 TODO：已经提交了部分 follower 后再 abort 并不能真正回滚（尤其 IResearch 无法 abort 已提交事务）。**「提交失败后的补偿不是银弹」——这段注释是分布式事务复杂性的诚实记录**。

**abort 做完整清理。** `abortTransaction` 用 `basics::catchToResult([&]{ return doAbort(); })` 捕获异常转成 Result，`cleanupTransaction()` 后 `updateStatus(ABORTED)`；若 `hasOperations()` 则 `clearQueryCache()`，因为事务里可能查过随后被回滚的数据。最后断言 `_cacheTx.term == kInvalidTerm` 并累加回滚计数。**「回滚后清查询缓存」避免缓存脏读**。

**`useCollections` 在通用层。** `arangod/StorageEngine/TransactionState.cpp` 的 `TransactionState::useCollections()` 负责为每个集合获取 `RocksDBTransactionCollection` 并加独占/读锁，`Hints` 携带 `allowImplicit`、`skipInaccessibleCollections` 等标志。**「集合锁在事务启动时一次性获取」避免执行期死锁**。

**事务方法按集合路由。** `rocksdbMethods(cid)` 为每个集合返回 `RocksDBTrxMethods`/`RocksDBBatchedMethods`/`RocksDBSingleOperationTrxMethods` 等实现；`prepareOperation(cid, rid, operationType)`、`addOperation(...)` 在写前登记，`iteratorMustCheckBounds(cid, readOwnWrites)` 决定迭代时是否额外检查边界。**「同一事务内读自己的写」靠方法层的 readOwnWrites 语义实现**。

## 怎么实现的

**begin 的锁计时与统计。** `beginTransaction` 用 `AccessMode::typeString(_type)` 打日志，`stats._lockTimes.count(diff)` 把本次加锁耗时记入直方图；只读事务注释「there will be no locking, so we will not even call TRI_microtime() to save some cycles」。**「锁等待是可观测指标」——这些统计最终暴露到事务状态与监控接口**。

**cleanup 的缓存闭环。** `cleanupTransaction()` 若 `_cacheTx.term` 有效则 `manager->endTransaction(_cacheTx)`，然后在 `RECURSIVE_READ_LOCKER(_collectionsLock, ...)` 下对每个 `RocksDBTransactionCollection` 调 `handleIndexCacheRefills()`，并用 try/catch 吞掉所有异常（注释：事务已提交，缓存回填必须中性）。**「提交后的缓存副作用绝不能改变事务结果」是这条 try/catch 的设计意图**。

**commit 的状态一致性。** `doCommit()` 是底层实现（RocksDB TransactionDB 的 commit 或 batched write）；`thenValue` 回调里先检查 `res.ok()` 再改状态，保证 `COMMITTED` 状态与底层提交一致。失败路径调用 `abortTransaction` 但保留原始 `res` 返回。**「状态跟随底层结果，不提前宣布成功」**。

**读自己写的迭代边界。** `iteratorMustCheckBounds(DataSourceId, ReadOwnWrites)` 把判断委托给 `rocksdbMethods(cid)->iteratorMustCheckBounds(readOwnWrites)`：注释明确所有基于事务内 in-flight writes 的迭代器都要额外检查边界，只读事务永远不需要。**「写事务的迭代器要同时看快照和未提交写」是两个数据源合并的结果**。

**savepoint 与事务操作登记。** `prepareOperation`/`addOperation` 把 `(cid, revisionId, operationType)` 交给事务方法，WAL 里 `wal_append_xid` 记录 xid 与操作类型；`RocksDBLogValue::TrackedDocumentInsert/Remove` 记录文档级追踪。**「xid 贯穿 API → 事务方法 → WAL log value」是原子性的证据链**。

## 关键取舍

**源码事实：** `RocksDBTransactionState.cpp` 的 `beginTransaction` 先设 hints 再 `co_await useCollections()`，写事务用 `TRI_microtime()` 统计锁时间，随后 `registerTransaction`、`beginTransaction(_cacheTx, ...)`；`commitTransaction` 用 `doCommit().thenValue(...)` 成功时 `COMMITTED` + `cleanupTransaction()`，失败时 `abortTransaction` 并留 TODO；`abortTransaction` 用 `catchToResult`、`clearQueryCache()`；`iteratorMustCheckBounds` 委托给 `rocksdbMethods(cid)`。

**架构推论：** 「读事务跳过锁计时」把常见路径的成本压到最低。

**架构推论：** 「事务状态只在底层成功后更新」避免监控与真实结果不一致。

**架构推论：** 「提交后缓存回填异常被吞掉」把加速装置排除在事务正确性之外。

**架构推论：** 「集合锁启动时一次获取」用较粗的锁粒度换死锁免疫。

**而有一处主核明显更强：「xid 显式传参 + WAL 组提交的可审计性」。** 主核 `engine/db/` 的 `wal/wal.c` 中 `wal_append_xid(inst->wal, type, xid, page_id, slot, slot_off, ...)` 把 xid 显式写进每条 WAL 记录，`wal/wal_group.c` 的 `wal_group_durable(w, target)` 做组提交，`txn/txn.c` 用显式 xid 管理事务边界。ArangoDB 的 xid 藏在 `transaction::Methods` 与 `RocksDBTransactionState` 内部，日志靠 `RocksDBLogValue` 编码。**主核「xid 必须显式传参，不得藏进共享对象」的纪律让 WAL 重放与跨进程分析都能直接看到事务边界**——agent 的多步工具调用同样需要显式链路 ID。

对 agent 工程的直接价值有五条：**其一，「事务 ID 显式贯穿」**——多步 agent 操作要带同一个显式 ID，而不是靠上下文隐含；**其二，「读路径零计时开销」**——只在需要统计的分支加测量；**其三，「状态跟随底层结果」**——不要在提交完成前宣布成功；**其四，「提交后副作用异常隔离」**——缓存/通知失败不能改变主结果；**其五，「回滚后清理派生缓存」**——避免 agent 读过的数据在回滚后变成脏记忆。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `arangod/RocksDBEngine/RocksDBTransactionState.cpp` | `RocksDBTransactionState / beginTransaction / commitTransaction / abortTransaction` | 事务状态机 |
| `arangod/StorageEngine/TransactionState.cpp` | `TransactionState / useCollections` | 通用集合锁获取 |
| `arangod/Transaction/Manager.cpp` | `Manager` | 事务注册与历史 |
| `arangod/RocksDBEngine/RocksDBTransactionMethods.cpp` | `RocksDBTransactionMethods` | 写操作底层路由 |

## 参考

- [ArangoDB 源码仓库](https://github.com/arangodb/arangodb)
- [ArangoDB 官方文档](https://docs.arangodb.com)
- [ArangoDB 事务文档](https://docs.arangodb.com/stable/transactions/)
- [RocksDB Transactions](https://github.com/facebook/rocksdb/wiki/Transactions)

## 与主核 / AI 的关系

事务状态机与主核 `engine/db/` 的 txn 层对照。

**其一，显式 xid。** 主核 `txn/txn.c` 与 `wal/wal.c` 的 `wal_append_xid` 把 xid 贯穿 WAL；ArangoDB 把 xid 藏在事务对象中。

**其二，组提交。** 主核 `wal/wal_group.c` 的 `wal_group_durable` 有明确提交语义，ArangoDB 委托 RocksDB TransactionDB。

**其三，锁获取。** 主核 `txn/txn.c` 与 latch 纪律，ArangoDB 在 `useCollections` 一次性获取集合锁。

**其四，缓存副作用。** 主核提交后由 vacuum 处理，ArangoDB 用 `handleIndexCacheRefills` 吞异常。

**其五，可观测性。** 主核有 clog 与事务状态视图，ArangoDB 有 history 与统计但需组合。

**对 agent 的启示：** 多步工具调用要绑显式链路 ID，状态跟随底层结果更新，提交后的通知/缓存失败不能改变主结果。
