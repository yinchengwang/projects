---
project: janusgraph
feature: transaction-tx
title: 事务对象里的新增关系与分层提交
page_type: feature
schema_version: 1
refs:
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/transaction/StandardJanusGraphTx.java
    symbols: [StandardJanusGraphTx, addVertex, addEdge, makePropertyKey, getVertices]
  - path: janusgraph-core/src/main/java/org/janusgraph/diskstorage/BackendTransaction.java
    symbols: [BackendTransaction, getStoreTransaction, commitIndexes, rollback]
---

## 一句话职责

在图事务里暂存新增/删除的关系、把读己之写在内存中合并到查询结果，并在提交时把存储事务与多个索引事务按层次分别提交。

## 机制是什么

`StandardJanusGraphTx` 有 2277 行，是 JanusGraph 图语义的「大脑」。它同时实现 `TypeInspector`、`SchemaInspector`、`VertexFactory`，并继承 TinkerPop 的 `JanusGraphBlueprintsTransaction`——这意味着它**既是一个 TinkerPop 事务，也是类型检查器、模式检查器和顶点工厂**。

它的字段布局直接反映了「事务里有什么」：

- `vertexCache`：已加载顶点，"Cannot release vertices with added relations"；
- `addedRelations`：本事务新增的所有关系，同样不可释放；
- `deletedRelations`：被删除的关系（volatile Map）；
- `indexCache`：索引调用结果缓存，溢出就丢，因为「结果总可以从 IndexProvider 再取」；
- `addedPropertyIndex`：本事务新增的属性，用来让图查询看到「未提交但已在索引中缺失」的顶点；
- `uniqueLocks`、`newTypeCache`：唯一性锁与新类型缓存。

这种布局体现的是**「写缓冲 + 读叠加」**，而不是行式数据库的「页内就地改 + undo/WAL」。所有改动都攒在事务对象里，直到 `commit()` 才一次性刷给 `graph.commit(...)`。

事务里有两个容易忽视的常量：`LOCK_TIMEOUT = 5 秒`，以及 `MIN_VERTEX_CACHE_SIZE = 100`。后者的注释是一个真实 bug 的 workaround（issue #893）：**缓存尺寸相对线程并行度过小，会在同一事务里产生同一顶点的多个副本**——这是「缓存与身份」耦合的经典坑。

## 怎么实现的

**addVertex / addEdge 不直接写后端。** 它们构造 `StandardVertex` / `StandardEdge` 对象，注册进 `addedRelations`，并分配临时 ID。`getVertices(ids)` 查询时，`QueryProcessor` 会把 `executor.getNew(query)`（事务内新增）与后端结果合并：源码注释明确写「An element which this transaction changed may come from the backend of a graph query as well as among the new elements」——同一元素可能来自两处，所以要按 ID 去重。

**makePropertyKey 是模式写入。** 它创建 `StandardPropertyKeyMaker`，`make()` 时校验数据类型、基数，然后写一颗「模式顶点」图（属性键本身也是顶点！）。这使模式变更复用同一套图事务与索引机制，而不是单独一套 DDL 路径。

**提交是「图层 → 后端层」的两段式。** `commit()` 的方法体很干净：若有修改就调 `graph.commit(addedRelations.getAllUnsafe(), deletedRelations.values(), this)`，否则直接 `txHandle.commit()`；任何异常都先 `txHandle.rollback()` 再抛 `JanusGraphException`。成功后 `releaseTransaction()` 把 vertexCache/indexCache/addedRelations/deletedRelations/uniqueLocks/addedPropertyIndex/newTypeCache **全部换成 Empty 单例**——这不是优化，而是「事务关闭后不能再访问任何缓存数据」的强制隔离。

**后端事务层再做一次分层提交。** `BackendTransaction` 用 `CacheTransaction storeTx` 管主存储，用 `Map<String, IndexTransaction> indexTx` 管每个索引后端。`commit()` 先 `storeTx.commit()` 再逐个 `itx.commit()`；`rollback()` 则是**先回滚所有索引，再回滚存储**，且「rollback must not get cut short by exceptions」——收集所有异常，存储异常优先抛出。这个顺序与异常处理策略，是「多后端无法分布式原子提交」时的现实选择。

**并行后端操作有阈值。** `BackendTransaction.MIN_TASKS_TO_PARALLELIZE = 2`，配合 `Backend` 层的 `PARALLEL_BACKEND_OPS` 配置，决定批量读是否走线程池。

## 关键取舍

**源码事实：** `StandardJanusGraphTx.java` 字段 `AddedRelationsContainer addedRelations`、`volatile Map<Long, InternalRelation> deletedRelations`、`SubqueryCache indexCache`、`IndexCache addedPropertyIndex`，常量 `LOCK_TIMEOUT = Duration.ofMillis(5000L)`、`MIN_VERTEX_CACHE_SIZE = 100L`（注释指向 issue #893：小缓存 + 高并行度会产生重复顶点副本）；`commit()` 有修改时调 `graph.commit(...)`，否则 `txHandle.commit()`，异常时先 rollback 再抛；`BackendTransaction.commit()` 先存储后索引，`rollback()` 先索引后存储且收集异常。

**架构推论：** **「读己之写」靠内存叠加，而不是靠后端读你未提交的写。** 这让后端无需提供读未提交能力，但事务内的临时 ID / 临时关系必须与最终 ID 有清晰的转换路径。

**架构推论：** **事务关闭时把缓存换成 Empty 单例，是一种「失败安全」的资源释放。** 比逐字段置 null 更彻底，也防止关闭后的误用。

**架构推论：** **模式也是图数据，这是图数据库最漂亮的统一。** 属性键/边标签都是顶点，DDL 走 DML 路径，索引和事务语义自动复用。

**架构推论：** **多后端提交顺序是「尽力而为」，不是分布式事务。** 存储先提交、索引后提交，中间崩溃会造成索引与图不一致——JanusGraph 用 `IndexRepairJob` / `MixedIndexStaleEntryRemover` 等 OLAP 作业事后修复。

**而有一处主核明显更强：** 主核 `engine/db/` 的 `txn/mvcc.c` 用 `Snapshot`（xmin/xmax/xip）给出**全局一致的读视图**，WAL 用单一 LSN 序列保证提交原子性；JanusGraph 的事务是「内存写缓冲 + 多后端分散提交」，**没有跨存储与索引的原子提交**，只能靠顺序与修复任务逼近一致。主核在单进程内的正确性边界更硬，代价是扩展性不如多后端方案。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/transaction/StandardJanusGraphTx.java` | `StandardJanusGraphTx` | 图事务主体：写缓冲、读叠加、提交 |
| 同上 | `addVertex` / `addEdge` | 注册新增元素到 `addedRelations` |
| 同上 | `makePropertyKey` | 走模式顶点路径定义属性键 |
| 同上 | `getVertices` | 合并事务内新增与后端结果 |
| `janusgraph-core/src/main/java/org/janusgraph/diskstorage/BackendTransaction.java` | `BackendTransaction` | 存储事务 + 多索引事务的捆绑器 |
| 同上 | `getStoreTransaction` | 取底层 `CacheTransaction` |
| 同上 | `commitIndexes` | 逐索引提交，返回异常映射 |
| 同上 | `rollback` | 先索引后存储，收集所有异常 |

## 参考

- [JanusGraph 事务配置文档](https://docs.janusgraph.org/basics/transactions/)
- [JanusGraph 源码仓库](https://github.com/JanusGraph/janusgraph)
- [TinkerPop Transactions 文档](https://tinkerpop.apache.org/docs/current/reference/#transactions)

## 与主核 / AI 的关系

**其一，读己之写 vs MVCC 快照。** 主核 `txn/mvcc.c` 对每行做 `(xmin_version, xmax_version)` 可见性判定，读视图由 Snapshot 统一给出；JanusGraph 在事务对象里用 `addedRelations` / `deletedRelations` 叠加，后端只看到已提交数据。**后者把一致性成本从存储层搬到了事务对象**。

**其二，两段提交 vs 单一 WAL。** `BackendTransaction` 的「存储先提交、索引后提交」是现实的妥协；主核用 WAL 的 LSN 把一次提交的改动串成原子序列。

**其三，模式即数据 vs catalog 层级。** 主核 `catalog/catalog.c` 在 L2 单独管 schema，与数据路径分离；JanusGraph 把属性键做成顶点，模式变更走图事务。前者查询快、约束硬；后者扩展灵活、无独立 DDL 引擎。

**其四，关闭即清空 vs 连接复用。** `releaseTransaction()` 全部换成 Empty 单例，比主核的连接池复用更「一次性」。

**其五，缓存最小尺寸是正确性约束。** `MIN_VERTEX_CACHE_SIZE` 的 issue #893 说明「性能参数可能影响正确性」；主核的 buffer pool 大小只影响性能，不影响页身份。

对 agent 工程有五条启示：

**一，把改动攒在事务对象里再提交**，比逐步写外部系统更容易回滚。

**二，「关闭后不可用」用 Empty 单例强制**，比靠调用方纪律可靠。

**三，模式与数据共用一条路径**（如图数据库把 schema 当顶点）能大幅减少代码分叉。

**四，多目标写入要设计顺序与修复任务**，`commitIndexes` 的异常映射与 JanusGraph 的修复作业是范例。

**五，小缓存可能改变身份语义**——agent 的上下文窗口若太小，也可能重复加载同一实体，要像 #893 一样显式设下限。
