---
project: neo4j
feature: txstate-locks
title: TxState 事务本地状态与锁客户端
page_type: feature
schema_version: 1
refs:
  - path: community/kernel/src/main/java/org/neo4j/kernel/impl/api/state/TxState.java
    symbols: [TxState, nodeState, relationshipState, TransactionState]
  - path: community/kernel-api/src/main/java/org/neo4j/internal/kernel/api/Locks.java
    symbols: [Locks, acquireExclusiveNodeLock, acquireSharedLabelLock, acquireSharedSchemaLock]
  - path: community/lock/src/main/java/org/neo4j/kernel/impl/locking/LockManager.java
    symbols: [LockManager, ResourceLocker, leaseClient, INVALID_TRANSACTION_ID]
---
## 一句话职责

在事务内缓存节点/关系/属性的增量变更，让读操作看到「已提交状态 + 本事务改动」，并按实体、标签、schema 粒度加锁，提交时把增量转成物理变更集。

## 机制是什么

`TxState` 的 Javadoc 把职责讲得很完整：`This class contains transaction-local changes to the graph. These changes can then be used to augment reads from the committed state ... At commit 时 a visitor is sent into this class to convert the end result of the tx changes into a physical change-set`。**它是「已提交状态」之上的一层叠加态（overlay）**，而不是直接改底层记录。

Javadoc 还坦诚 `This class is very large, as it has been used as a gathering point to consolidate all transaction state knowledge into one component`。字段列表印证了这一点：`nodeStatesMap`、`relationshipStatesMap`、`labelStatesMap`、`relationshipTypeStatesMap`、`createdLabelTokens`、`createdPropertyKeyTokens`、`indexChanges`、`constraintsChanges`、`indexUpdates` 等十几类状态。**事务一致性需要同时跟踪的实体种类很多，这是图数据库相对 KV 的固有复杂度**。

`nodeState(id)` / `relationshipState(id)` 是查询入口，返回 `NodeStateImpl` / `RelationshipStateImpl`。`RemovalsCountingDiffSets nodes` 与 `ChangeCountingDiffSet relationships` 分别统计删除与变更数量——**DiffSet 抽象让「本事务改了哪些实体」可以高效回答，用于提交时的冲突检测**。

`CollectionsFactory collectionsFactory` 的注释强调 `must be used only for creating collections representing internal state that doesn't leak outside this class`——集合工厂创建的容器不泄漏到类外，让内存追踪（`ScopedMemoryTracker stateMemoryTracker`）能准确核算事务状态占用。`HeapEstimator.shallowSizeOfInstance(TxState.class)` 计算浅堆大小，用于内存记账。

锁侧分两层接口。`Locks`（kernel-api）是面向执行器的细粒度锁 API：`acquireExclusiveNodeLock(long... ids)`、`acquireSharedNodeLock`、`acquireSharedLabelLock`、`acquireSharedRelationshipTypeLock`、`acquireSharedSchemaLock(SchemaDescriptorSupplier)`、`acquireSharedIndexEntryLock`、`acquireExclusiveIndexEntryLock` 等。**锁粒度细到节点、关系、标签、关系类型、schema、索引项六种**。

`LockManager`（lock 模块）是锁管理器接口，文档描述的升级/降级语义值得注意：`Shared locks allow upgrading, and exclusive locks allow downgrading. To upgrade a held shared lock to an exclusive lock, simply acquire an exclusive lock and then release the shared lock`。还有 `Lock stacking`：同一锁 acquire 多次要 release 同样多次。`Client` 接口有 `INVALID_TRANSACTION_ID = -1` 与 `NO_LOCK_SESSION_ID = -1` 两个哨兵，`initialize(LeaseClient, long transactionId, MemoryTracker, Config)` 必须在加锁前调用——**锁客户端与事务生命周期绑定，lease 失效可以中途中止事务**。

## 怎么实现的

一次写事务的典型流程：执行器通过 `KernelTransactionImplementation` 开始事务，创建 `TxState`。读节点时先查 `TxState.nodeState(id)`，若该节点在本事务有改动则返回 `NodeStateImpl` 的叠加视图，否则回到底层 store。写节点时把变更记入 `nodeStatesMap`，并按 `Locks.acquireExclusiveNodeLock(id)` 取排他锁。

涉及标签时取 `acquireSharedLabelLock`（读）或更细的资源锁；创建索引/约束时取 `acquireSharedSchemaLock`。**锁与 TxState 记录是两条并行线： TxState 负责「改了什么」，锁负责「谁能同时改」**。

`TxState` 用 `RemovalsCountingDiffSets` 与 `ChangeCountingDiffSet` 跟踪节点/关系的变更集合，提交时 `TxStateVisitor` 被送进 TxState 遍历所有增量，转换成物理 changeset 交给 WAL 与存储层。分块事务（`ChunkedTransactionSink chunkWriter`, `isMultiChunk`, `isFinalChunk`）支持大事务拆分提交。`revision` 与 `dataRevision` 两个版本号追踪状态版本。

`LockManager.Client` 的 `initialize` 接收 `LeaseClient`——租约到期可以让长时间运行的事务被中止。`prepare()` 方法（注释提到 `two-phase locking palace`）标志着事务进入提交准备阶段，此后原则上不再获取新锁，开始释放。**两阶段锁语义是串行化保证的基础**。

`Locks` 接口的锁方法都接受可变参数 `long... ids`，允许一次锁多个资源，减少调用次数。`acquireExclusiveIndexEntryLock(long... indexEntries)` 表明 Neo4j 对索引项也做了细粒度加锁。

## 关键取舍

**源码事实：** `TxState implements TransactionState`，Javadoc 自承 `very large` 且是 `gathering point`，字段含 `nodeStatesMap` / `relationshipStatesMap` / `indexUpdates` 等十余类状态。`Locks` 接口有 16 个方法覆盖节点、关系、标签、关系类型、schema、索引项六级粒度。`LockManager` 文档定义共享锁升级/排他锁降级与 `Lock stacking`，`Client.INVALID_TRANSACTION_ID = -1`，`initialize` 接受 `LeaseClient`。

**架构推论：** 「叠加态而非直写」让事务内读无需加锁查底层——**读自己写的数据走内存，只有提交才碰物理层**。

**架构推论：** 「十余类状态集中在一个类」换来了提交时一次遍历生成变更集——**集中化简化提交协议，代价是类膨胀**。

**架构推论：** 「六级锁粒度」让不同操作冲突面最小化——**锁粒度是与并发度直接挂钩的设计参数**。

**架构推论：** 「lease + 两阶段锁」让长事务可中止、提交过程确定——**事务生命周期要有显式边界**。

**而有一处主核明显更强：** 主核 `engine/db/` 的 `txn/txn.c` 用显式 xid 与快照隔离，事务状态与锁管理器职责分离得更清晰；Neo4j 的 `TxState` 承担了过多职责（Javadoc 自己承认需要重构）。**对 agent 工程而言，「事务状态」与「并发控制」应分成两个可独立演进的组件，而不是堆成一个大类**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `community/kernel/.../api/state/TxState.java` | `TxState` | 事务本地叠加态与 DiffSet 跟踪 |
| `community/kernel-api/.../api/Locks.java` | `Locks` | 六级粒度的锁获取接口 |
| `community/lock/.../locking/LockManager.java` | `LockManager` | 锁管理、升级/降级与租约 |

## 参考

- [Neo4j 事务管理文档](https://neo4j.com/docs/java-manual/current/transactions/)
- [Neo4j 源码：kernel 事务状态](https://github.com/neo4j/neo4j/tree/2026.10/community/kernel/src/main/java/org/neo4j/kernel/impl/api/state)
- [两阶段锁协议](https://en.wikipedia.org/wiki/Two-phase_locking)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 `txn/txn.c` 与 `wal/wal.c`，事务状态与锁给 agent 工程五条启示。

**「叠加态读」对应主核的 MVCC 快照。** 主核用快照让读事务看到一致视图；Neo4j 的 `TxState` 让本事务读到自己的未提交改动。**agent 的多步工具链也应有「本地草稿 + 已提交状态」两层，避免每步都落盘。**

**「DiffSet 跟踪变更」对应主核的 xid 显式传参。** 主核用 xid 标识事务边界；Neo4j 用 DiffSet 精确记录「改了哪些实体」，供提交与冲突检测。**agent 批量操作要维护明确的变更清单，便于回滚与审计。**

**「六级锁粒度」对应主核的 latch 分层。** 主核区分结构 latch 与事务锁；Neo4j 把锁细化到节点/标签/schema/索引项。**agent 共享状态要按资源粒度加锁，而不是一锁全局。**

**「lease + 两阶段锁」对应主核的显式生命周期纪律。** 主核要求 xid 显式传参、latch 成对；Neo4j 用 `LeaseClient` 让长事务可中止。**agent 的长时间任务要有租约超时，避免僵尸会话占用资源。**

**主核更强的一点：** 主核的事务状态与锁管理职责分离、xid 全程显式；Neo4j 的 `TxState` 自承过大且需重构。**agent 应把「状态累积」与「并发控制」拆成两个组件，别让一个类承担所有事务知识。**
