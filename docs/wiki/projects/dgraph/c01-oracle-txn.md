---
project: dgraph
feature: oracle-txn
title: startTs/commitTs 与 Oracle 冲突裁决
page_type: feature
schema_version: 1
refs:
  - path: posting/oracle.go
    symbols: [NewTxn, RegisterStartTs, ProcessDelta]
  - path: worker/mutation.go
    symbols: [CommitOverNetwork]
---
## 一句话职责

用 Zero 分配的时间戳标识事务边界，由 alpha 本地 Oracle 跟踪待决事务、裁决提交/中止，并在提交时把增量写入 Badger。

## 机制是什么

Dgraph 的事务用两个时间戳描述：`StartTs` 由 Zero 分配，决定读视图；`commitTs` 在提交时确定，决定写版本。`posting/oracle.go` 的 `NewTxn(startTs)` 创建一个事务对象，携带 `StartTs`、冲突键集合 `conflicts`、最近更新时间与一个 `LocalCache`。所有待决事务由全局 `oracle` 管理：`pendingTxns` 是按 startTs 索引的事务表，`waiters` 是等待某个时间戳被裁决的通道表，`maxAssigned` 是见过的最大分配时间戳，用原子操作访问而不加锁。

`RegisterStartTs` 在锁内查找或创建事务并刷新 `lastUpdate`；`MinPendingStartTs` 返回最小待决 startTs，用于快照/GC 时不误删仍未裁决的版本；`TxnOlderThan` 按 `lastUpdate` 找出陈旧事务。`addToWaiters` 实现读等待：当请求的 startTs 大于 `maxAssigned` 时挂一个通道，否则立刻返回；这里做了“锁内二次检查”，因为 `waiters` 是串行处理的，可能在加锁前 `maxAssigned` 已越过该值。`WaitForTs` 用 `select` 同时等待通道关闭或 context 取消。

`ProcessDelta` 是裁决入口。它接收 `pb.OracleDelta`，对每条 txn 状态：若 `CommitTs > 0` 就把该事务的 delta key 送进 rollup 队列，然后从 `pendingTxns` 删除；接着若 `delta.MaxAssigned` 不小于当前最大值，就唤醒所有 startTs ≤ MaxAssigned 的等待者并原子更新 `maxAssigned`。`CommitOverNetwork` 是客户端侧的提交封装：调用 hooks 的 `CommitOrAbort`，若返回 `Aborted` 或 `commitTs == 0`，记录 abort 指标并返回 `dgo.ErrAborted`，成功则返回 commitTs。

## 怎么实现的

Oracle 的并发模型值得细看：`oracle` 内嵌 `x.SafeMutex`，但 `maxAssigned` 只用原子读写，注释明确要求“不要在它上面用 mutex”。`ProcessDelta` 同时持有锁并做原子 CAS 更新最大值，既保证 `pendingTxns`/`waiters` 的互斥，又让 `MaxAssigned()` 能被无锁高频读取。`addToWaiters` 的二次检查避免了一个典型竞态：第一次检查通过但加锁期间 `ProcessDelta` 已经推进了 `maxAssigned`，若不复查就会永远等一个已满足的条件。

事务本地缓存 `LocalCache` 保存该事务读到的 posting list 与 delta。提交时 `txn.Update()` 把 delta 合并进内存层，`txn.CommitToDisk(writer, commitTs)` 借助 `posting.TxnWriter` 把带版本的 KV 写入 Badger；`TxnWriter.SetAt` 对完整 posting 使用 `WithDiscard()`，让 Badger 丢弃更早版本。这一步在 `worker/draft.go` 的 `commitOrAbort` 中以指数重试包裹，并跳过 `badger.ErrBannedKey`。

读等待与写提案之间存在严格顺序：`grpcWorker.proposeAndWait` 在发起 Raft 提案前调用 `posting.Oracle().WaitForTs(ctx, m.StartTs)`，注释说明这是为了确保提案只在看到该 startTs 之前所有事务状态后才注册，否则计算索引时可能漏掉一个已提交的更新。于是 Oracle 不只是“提交计数器”，而是读写顺序的闸门。

## 关键取舍

**源码事实：**

- `oracle` 用锁保护 `pendingTxns`/`waiters`，但 `maxAssigned` 只用原子操作，注释明确禁止用 mutex。
- `addToWaiters` 在锁内二次检查 `maxAssigned`，防止等待已满足的条件。
- `ProcessDelta` 在提交时把 delta key 送 rollup，并唤醒 startTs ≤ MaxAssigned 的等待者。
- `grpcWorker.proposeAndWait` 在 Raft 提案前先 `WaitForTs`，保证索引计算看到完整历史。

**架构推论：**

- 时间戳由 Zero 全局分配、由 alpha 本地跟踪，兼顾全局顺序与本地判断效率。
- 读等待把“未见过的写”拦在提案前，避免静默产生错误索引。
- 提交路径与 rollup 解耦，提交只入队，整理异步完成。

**而有一处主核明显更强：** `engine/db/` 的事务层（`src/txn/txn.c`、`src/txn/mvcc.c`）把 xid 作为显式参数贯穿入口，并要求 `latch_lock`/`latch_unlock` 成对出现，事务状态机的作用域在代码里一眼可见；Dgraph 的 Oracle 用全局单例 + 大量隐式上下文，读等待、提交裁决、cache 更新分散在 `posting/oracle.go`、`worker/mutation.go` 与 `worker/draft.go` 三处。让 agent 维护事务语义时，主核的显式 xid 传参更不易出错。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `posting/oracle.go` | `NewTxn` | 按 startTs 创建事务与本地缓存 |
| `posting/oracle.go` | `RegisterStartTs` | 登记/刷新待决事务 |
| `posting/oracle.go` | `ProcessDelta` | 处理提交/中止裁决并唤醒等待者 |
| `worker/mutation.go` | `CommitOverNetwork` | 提交结果到 commitTs 的封装 |

## 参考

- [Dgraph 官方文档：Transactions](https://dgraph.io/docs/dql/transactions/)
- [Dgraph 源码：Oracle 状态机](https://github.com/dgraph-io/dgraph/blob/master/posting/oracle.go)
- [Dgraph 设计文档：Consensus 与事务](https://dgraph.io/docs/design/)

## 与主核 / AI 的关系

`engine/db/` 把事务 ID 显式传参、latch 成对约束写进纪律；Dgraph 的 Oracle 是全局单例，状态在多个包间隐式共享。主核的可审计性更适合让 agent 做并发改动。

给 agent 的启示：

1. 全局最大值用原子变量，复杂映射才用锁，减少热点竞争。
2. 等待条件要在锁内二次检查，否则“刚满足条件却永久等待”的竞态很难复现。
3. 提交与后台整理解耦：提交路径只入队，重活在异步线程做。
4. 写提案前必须确认读视图完整，否则索引计算会静默漏掉已提交更新。
5. 对照主核：事务标识显式传参比隐式全局状态更易测试和维护。
