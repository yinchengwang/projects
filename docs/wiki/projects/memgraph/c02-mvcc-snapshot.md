---
project: memgraph
feature: mvcc-snapshot
title: MVCC 可见性与事务快照
page_type: feature
schema_version: 1
refs:
  - path: src/storage/v2/mvcc.hpp
    symbols: [ApplyDeltasForRead, PrepareForWrite, PrepareForNonSequentialWrite, WriteResult, IsolationLevel]
  - path: src/storage/v2/transaction.hpp
    symbols: [Transaction, CommitCallbacks, AbortCallbacks, AsyncIndexHelper]
---
## 一句话职责

沿对象的 delta 链按事务隔离级别判定「当前事务此刻能看到哪个版本」，并在写入前检查 head delta 是否属于别的未提交事务，从而在不阻塞读的情况下实现可串行化写冲突检测。

## 机制是什么

`src/storage/v2/mvcc.hpp` 的 `ApplyDeltasForRead(transaction, delta, view, callback)` 是整个读路径的可见性判定器。开头两行短路：没有 delta，或 `IsolationLevel::READ_UNCOMMITTED`，直接返回 0。随后它取一个关键值 `commit_timestamp`——若事务已提交就用 `commit_info->timestamp`，否则用 `transaction_id`；注释说这样事务即使已提交也能看到自己的改动。

while 循环沿 `delta->next` 逐条走。对每条 delta 读 `ts = delta->commit_info->timestamp` 和 `is_delta_non_sequential = IsDeltaNonSequential(*delta)`，然后按隔离级别判断：`SNAPSHOT_ISOLATION` 用 `transaction->CommittedBeforeSnapshot(ts)`，`READ_COMMITTED` 用 `ts < kTransactionInitialId`——注释解释事务 ID 总高于开始/提交时间戳，所以低于初始值就说明已提交。满足可见条件时，如果 delta 是非顺序的就继续走链，否则 break。

接着处理视图语义：`View::NEW` 下不撤销本事务最新改动（`ts == commit_timestamp && cid <= command_id` 就停）；`View::OLD` 下不撤销本事务较老改动（`cid < command_id`，或磁盘存储中同命令但属于 `DELETE_DESERIALIZED_OBJECT`）。真正需要撤销的 delta 才调用 `callback(*delta)`，并累加 `n_processed`。返回值是处理过的 delta 数，调用方据此决定如何重建版本。

## 怎么实现的

写路径由 `PrepareForWrite` 把关。它先看 `object->delta()` 的 `ts`：等于本事务 ID 时，若 head 是非顺序 delta 就置 `has_serialization_error = true` 并返回 false；否则允许写。若 `CommittedBeforeSnapshot(ts)` 成立，还要检查 `has_uncommitted_non_sequential_deltas()`，有则同样报序列化错误。其他情况——head 属于别的未提交事务——直接判冲突。这就是「第一提交者获胜」的乐观并发控制。

`PrepareForNonSequentialWrite` 是为边创建开的特殊通道。它返回 `WriteResult::{SUCCESS, NON_SEQUENTIAL, SERIALIZATION_ERROR}` 三态：当 head 是别的事务的未提交边创建链时，只要上游全是 `REMOVE_IN_EDGE` / `REMOVE_OUT_EDGE` 类型，就允许追加非顺序 delta；遇到阻塞型 delta 就报冲突。注释解释了优化点：一旦遇到非顺序 delta 就可以提前 break，因为阻塞 delta 只可能出现在它之前。

`transaction.hpp` 的 `Transaction` 结构体把所有事务本地状态打包：`start_timestamp`、`original_start_timestamp`、`command_id`、`deltas`、`md_deltas`、`isolation_level`、`has_serialization_error`，以及 `active_constraints_` / `constraint_verification_info`。配套的 `CommitCallbacks` 与 `AbortCallbacks` 是成对的——注释明确「每个加 commit_callback 的地方通常都加一个撤销同一 eager mutation 的 abort_callback；commit 跑前者丢弃后者，abort 反过来」。`AsyncIndexHelper::Track(LabelId)` 则用 `existing_` / `requested_` 两个集合做去重，把索引创建请求延迟到提交时再派发。

## 关键取舍

**源码事实：** `ApplyDeltasForRead` 对 `READ_UNCOMMITTED` 直接返回；`PrepareForWrite` 在 head 属于别的事务时置 `has_serialization_error`；`CommitCallbacks` / `AbortCallbacks` 必须成对登记。

**架构推论：**

- 读不阻塞、写靠冲突检测，是典型乐观并发；适合读多写少的图查询负载。
- 非顺序 delta 专门放宽边创建的冲突条件，因为批量建边时同一顶点会被多事务同时追加入边。
- `View::OLD` / `NEW` 的双视图让同一查询的不同阶段能看到不同快照，支持「读自己刚写的」与「读事务开始时的状态」并存。
- 提交/回滚回调成对设计，把 eager mutation 的撤销责任显式化，减少「提交失败但索引已建」的不一致窗口。
- `AsyncIndexHelper` 的 requested/existing 去重把重复索引请求收敛为一次提交后派发。

**而有一处主核明显更强：** `engine/db/` 的 MVCC 由 `txn/` 层统一管理，xid 显式传参、闩锁成对获取释放，事务边界由统一入口把关；Memgraph 的 `Transaction` 把大量状态塞在一个结构里，回调成对靠约定而非强制，agent 扩展时更容易漏配 abort 回调——主核在「制度化的事务纪律」上更稳。

## 源码落点

- `src/storage/v2/mvcc.hpp`：`ApplyDeltasForRead`、`PrepareForWrite`、`PrepareForNonSequentialWrite`、`WriteResult` 与全部可见性分支。
- `src/storage/v2/transaction.hpp`：`Transaction`、`CommitCallbacks` / `AbortCallbacks` 的成对注释、`AsyncIndexHelper`。
- `src/storage/v2/isolation_level.hpp`：隔离级别枚举。
- `src/storage/v2/delta.hpp`：delta 动作类型与 `DeltaChainState::FORCED_SEQUENTIAL`。

## 参考

- [MVCC 原理与快照隔离](https://en.wikipedia.org/wiki/Multiversion_concurrency_control)
- [Memgraph 事务文档](https://memgraph.com/docs/transactions)

## 与主核 / AI 的关系

1. **读路径显式传上下文**：`ApplyDeltasForRead` 强制传 transaction/view/callback；agent 查询数据时也应显式传隔离级别与快照上下文，而不是隐式用「最新状态」。
2. **乐观写要检测而非阻塞**：`PrepareForWrite` 的冲突标志提醒 agent，多任务并发修改共享状态时要在提交点校验，而不是一开始就加锁排队。
3. **特殊场景开窄通道**：非顺序 delta 只放宽边创建，不放宽通用写；agent 为性能开例外时，也应把例外范围收窄到有证据的场景。
4. **成对回调是纪律**：commit/abort 回调必须对称登记；主核用成对 `latch_lock/latch_unlock` 强制同类纪律，agent 写补偿逻辑时应把 register 与 undo 放在同一个函数里。
5. **对照 `engine/db/`**：主核把 xid 显式传参、闩锁成对作为门禁规则；Memgraph 靠代码约定，agent 在主核上改动有自动检查兜底，在 Memgraph 上要自己更小心。
