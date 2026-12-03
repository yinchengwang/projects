---
project: orientdb
feature: optimistic-tx-index-changes
title: 乐观事务记录集与索引变更累积
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/com/orientechnologies/orient/core/tx/OTransactionOptimistic.java
    symbols: [OTransactionOptimistic, allEntries, indexEntries, updatedRids, txSerial, commit, rollback, addIndexEntry, getChangesForIndex, changedDocuments]
  - path: core/src/main/java/com/orientechnologies/orient/core/tx/OTransactionIndexChanges.java
    symbols: [OTransactionIndexChanges, OPERATION, getChangesPerKey, isClearIndex, getNullChanges, getChanges, getAssociatedIndex]
---
## 一句话职责

在会话层暂存乐观事务的记录操作与索引变更：`OTransactionOptimistic` 用 `allEntries`/`indexEntries`/`updatedRids` 追踪改动，`OTransactionIndexChanges` 按 key 累积索引更新；不负责页级原子性、WAL 落盘与网络投票。

## 机制是什么

OrientDB 的默认事务是乐观的：写操作先留在会话的事务对象里，commit 时才一次性提交。`OTransactionOptimistic` 继承 `OTransactionAbstract` 并实现 `OTransactionInternal`，核心字段把状态分得很清楚：`allEntries`（`Map<ORID, ORecordOperation>`）记录被操作的 RID，`indexEntries`（`Map<String, OTransactionIndexChanges>`）按索引名累积变更，`updatedRids`（`Map<ORID, ORID>`）记录新记录分配 ID 后的旧→新映射，`changedDocuments` 追踪事务内修改但未必保存的文档，`txSerial`/`id` 给事务编号。注释说明 `changedDocuments` 的用途：若文档变了但没保存，事务内所有变更要撤销。

`OTransactionIndexChanges` 是索引变更的容器：`OPERATION` 枚举描述 PUT/REMOVE/CLEAR 等操作，`getChangesPerKey` 按 key 取 `OTransactionIndexChangesPerKey`，`getNullChanges` 单独处理 null 键，`isClearIndex` 表示整索引清空，`getAssociatedIndex`/`resolveAssociatedIndex` 绑定真实索引，`getChanges` 返回有序 map。这套结构让索引更新在提交前可以合并、去重与按 key 排序。

`OTransactionOptimistic` 的方法面很完整：`begin`/`commit`/`rollback`/`internalRollback`，`saveRecord`/`loadRecord`/`deleteRecord`，`addRecord`/`addIndexEntry`/`getChangesForIndex`，还有 `prepareSerializedOperations`/`getSerializedOperations` 供分布式序列化，`setSentToServer`/`getSentToServer` 标记是否已发往服务端，`getNoTxLocks`/`setNoTxLocks` 关联无事务锁。

## 怎么实现的

提交路径 `doCommit` 是私有方法，`commit` 的几个重载最终都汇入它；`updateChangesIdentity` 在提交后把新记录的临时 RID 换成正式 RID，并同步更新 `updatedRids` 与索引变更里的引用。`checkTransactionValid` 在提交前校验事务状态，`resolveTracking` 处理 `changedDocuments` 的追踪修正。

索引变更的累积在 `addIndexEntry` 里完成：它按索引名找到或创建 `OTransactionIndexChanges`，再根据操作类型写入对应的 key 变更。由于 `indexEntries` 是 `LinkedHashMap`，遍历顺序稳定，提交时按索引逐个应用，避免同一索引的多次变更交错。

`getChangesForIndex` 返回 `SortedMap<String, OStorageTransactionIndexChanges>`，说明会话层变更最终要翻译成存储层变更格式；`getRecordChanges` 返回 `Collection<OStorageRecordOperation>`，对应记录操作。`prepareSerializedOperations` 把操作序列化成 `byte[]` 列表，供分布式 phase1 任务携带——这是乐观事务与分布式复制的接缝。

`txSerial` 是静态 `AtomicInteger`，每个事务构造时 `incrementAndGet()` 拿 id，保证会话内事务可区分。

## 关键取舍

**源码事实：** `OTransactionOptimistic` 持有 `allEntries`、`indexEntries`、`updatedRids`、`changedDocuments`、`txSerial`，构造时 `txSerial.incrementAndGet()`；方法含 `commit`/`rollback`/`internalRollback`/`addIndexEntry`/`getChangesForIndex`/`prepareSerializedOperations`/`updateChangesIdentity`/`checkTransactionValid`。`OTransactionIndexChanges` 有 `OPERATION`、`getChangesPerKey`、`getNullChanges`、`isClearIndex`、`getAssociatedIndex`、`getChanges`。

**架构推论：** 记录变更与索引变更分开暂存，让提交阶段可以先写记录再按索引应用变更，顺序可控。

**架构推论：** `updatedRids` 把「临时 ID→正式 ID」显式化，是新记录参与索引变更的前提。

**架构推论：** 索引变更按 key 排序，提交时能合并同 key 操作、减少索引写入次数。

**而有一处主核明显更强：** 主核 `engine/db/` 的 txn 层与 WAL/锁有明确 L2 边界并由依赖门禁强制；OrientDB 的乐观事务同时承担会话状态、索引累积与分布式序列化，`OTransactionOptimistic` 超过 1300 行，职责密度很高。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/main/java/com/orientechnologies/orient/core/tx/OTransactionOptimistic.java` | `OTransactionOptimistic` | 乐观事务主类 |
| `core/src/main/java/com/orientechnologies/orient/core/tx/OTransactionOptimistic.java` | `allEntries` / `indexEntries` / `updatedRids` | 记录、索引、RID 映射三套暂存 |
| `core/src/main/java/com/orientechnologies/orient/core/tx/OTransactionOptimistic.java` | `commit` / `rollback` / `internalRollback` | 提交与回滚 |
| `core/src/main/java/com/orientechnologies/orient/core/tx/OTransactionOptimistic.java` | `addIndexEntry` / `getChangesForIndex` | 索引变更累积与导出 |
| `core/src/main/java/com/orientechnologies/orient/core/tx/OTransactionOptimistic.java` | `prepareSerializedOperations` / `txSerial` | 分布式序列化与事务编号 |
| `core/src/main/java/com/orientechnologies/orient/core/tx/OTransactionIndexChanges.java` | `OTransactionIndexChanges` / `OPERATION` | 索引变更容器与操作枚举 |
| `core/src/main/java/com/orientechnologies/orient/core/tx/OTransactionIndexChanges.java` | `getChangesPerKey` / `getNullChanges` / `isClearIndex` | 按 key/null/清空分类 |

## 参考

- [OrientDB 事务文档](https://orientdb.com/docs/3.2/internals/Transactions)
- [乐观并发控制维基百科](https://en.wikipedia.org/wiki/Optimistic_concurrency_control)
- [PostgreSQL MVCC 文档](https://www.postgresql.org/docs/current/mvcc.html)
- [SQLite 事务文档](https://www.sqlite.org/lang_transaction.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 txn/MVCC 分层，本机制给出五条 agent 工程启示。

**其一，写入先暂存、提交再统一应用。** `allEntries`/`indexEntries` 分离让提交顺序可控；agent 的多工具调用也应先暂存副作用，确认后再执行。

**其二，新对象要有临时→正式 ID 映射。** `updatedRids` 保证新记录在索引变更里被正确替换；agent 创建的临时任务 ID 也需提交后重写。

**其三，索引变更按 key 合并。** 同 key 多次 PUT 可合并为一次，降低下游成本；agent 的批量工具调用也应先合并同参数调用。

**其四，序列化操作要可导出。** `prepareSerializedOperations` 让事务在网络间传递；agent 的跨平台工作流同样需要可序列化的操作日志。

**其五，追踪「改了但未保存」的状态。** `changedDocuments` 让回滚精确；agent 的中间草稿状态也应在取消时清理。

**而有一处主核明显更强：** 主核的 txn 层禁依赖 query/spi，职责边界由门禁守住；OrientDB 的乐观事务横跨会话、索引与分布式序列化，agent 系统应把「暂存、提交、传输」拆成独立模块以降低推理成本。
