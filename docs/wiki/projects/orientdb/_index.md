---
project: orientdb
page_type: overview
display_name: OrientDB
repo: https://github.com/orientechnologies/orientdb
license: Apache-2.0
language: Java
stars: 5003
stars_as_of: 2026-11-29
refs:
  - path: core/src/main/java/com/orientechnologies/orient/core/sql/parser/OStatementCache.java
    symbols: [OStatementCache, LinkedHashMap, removeEldestEntry, getStatement, parse]
  - path: core/src/main/java/com/orientechnologies/orient/core/storage/cluster/OClusterPage.java
    symbols: [OClusterPage, PAGE_SIZE, MARKED_AS_DELETED_FLAG, appendRecord, deleteRecord]
  - path: core/src/main/java/com/orientechnologies/orient/core/storage/index/sbtree/local/v2/OSBTreeV2.java
    symbols: [OSBTreeV2, validatedPut, iterateEntriesBetween, keyStream, fetchNextCachePortion]
  - path: core/src/main/java/com/orientechnologies/orient/core/tx/OTransactionOptimistic.java
    symbols: [OTransactionOptimistic, allEntries, indexEntries, updatedRids, commit]
  - path: core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/wal/OWriteAheadLog.java
    symbols: [OWriteAheadLog, WAL_SEGMENT_EXTENSION, logAtomicOperationStartRecord, cutTill, getFlushedLsn]
  - path: distributed/src/main/java/com/orientechnologies/orient/server/distributed/impl/ODistributedTxCoordinator.java
    symbols: [ODistributedTxCoordinator, tryCommit, createTxPhase1Task, createTxPhase2Task, LOCAL_RESULT_SUCCESS]
---
## 一句话职责

OrientDB 是一个 Java 编写的多模型数据库：文档、图、对象与 SQL 查询共用同一套存储、索引、事务与分布式复制内核，用 RID 把记录定位、图边与索引条目串在一起。

## 机制是什么

盘点范围：默认分支 develop 的 codeload tarball 共 5116 文件；Java 源码行数/文件数为 core/src 435734/2213、distributed/src 50656/388、server/src 36761/270、lucene/src 30060/246、client/src 23898/221。真实包根是 `<module>/src/main/java/com/orientechnologies/...`，所以 refs 前缀取 `core/src,distributed/src,lucene/src` 三前缀。

**五组十篇**：A SQL 解析与查询计划（语句 LRU 缓存、SELECT 规划器与索引步骤）；B Cluster 页与记录定位（页内布局与位置映射、RID 与一级缓存）；C 索引（SBTree 桶分裂与引擎、Lucene 全文增量）；D 事务与 WAL（乐观事务索引变更、原子操作与 LSN）；E 图遍历与分布式（MATCH/BFS、两阶段事务与 quorum）。

## 怎么实现的

源码呈现的核心链路是：SQL 文本经 `OrientSql` → `OStatementCache` → `OSelectExecutionPlanner` 变成步骤链；步骤通过 `FetchFromIndexStep` 或 `FetchFromCluster` 读数据；记录的物理落点在 `OClusterPage` 与 `OClusterPositionMapV2`，外部引用是 RID；写路径先由 `OTransactionOptimistic` 暂存记录与索引变更，再由 `OAtomicOperationsManager` 包成原子单元写 `OWriteAheadLog`；图查询由 `OMatchExecutionPlanner` 与 `MatchEdgeTraverser` 在步骤框架内逐边推进；多节点写由 `ODistributedTxCoordinator` 做两阶段协调。

## 关键取舍

**源码事实：** `OStatementCache` 用 LinkedHashMap + `removeEldestEntry` 做有界 LRU；`OClusterPage` 的 `MARKED_AS_DELETED_FLAG = 1 << 16`、`POSITION_MASK = 0xFFFF` 把删除标志与槽位打包；`OSBTreeV2` 注释明确空桶复用与非叶桶邻居链接；`OTransactionOptimistic` 用 `allEntries`/`indexEntries`/`updatedRids` 三套暂存；`OWriteAheadLog` 用 `cutTill`/`addCutTillLimit` 控制裁剪；`ODistributedTxCoordinator` 用 phase1/phase2 任务类协调提交。

**架构推论：** 多模型统一在一份 RID 与一套页/事务机制之上，是 OrientDB 相对「文档库 + 图库拼装」的根本优势。

**架构推论：** 缓存分层（语句/计划/一级记录/页）与失效钩子把不同维度的正确性分开管理。

**架构推论：** 写路径的乐观暂存 + WAL 原子单元 + 分布式两阶段是逐层加严的一致性栈。

**而有一处主核明显更强：** 主核 `engine/db/` 用 `check_deps.sh` 把 L0–L4 依赖方向做成可执行门禁、`-Werror` 零警告是编译硬要求；OrientDB 的 storage 包内页、索引、WAL、事务相互耦合，边界主要靠代码组织与人工审查，没有等价的自动分层门禁。

## 源码落点

| 路径 | 作用 |
|---|---|
| `core/src/main/java/com/orientechnologies/orient/core/sql/parser/` | SQL 解析与语句缓存 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/executor/` | 查询规划与执行步骤 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/cluster/` | Cluster 页与位置映射 |
| `core/src/main/java/com/orientechnologies/orient/core/id/` | RID 编址 |
| `core/src/main/java/com/orientechnologies/orient/core/cache/` | 一级记录缓存 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/index/` | SBTree 与索引引擎 |
| `lucene/src/main/java/com/orientechnologies/lucene/` | 全文索引插件 |
| `core/src/main/java/com/orientechnologies/orient/core/tx/` | 乐观事务 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/` | 原子操作与 WAL |
| `distributed/src/main/java/com/orientechnologies/orient/server/distributed/impl/` | 分布式事务与 quorum |

## 参考

- [OrientDB 官方文档](https://orientdb.com/docs/3.2/)
- [OrientDB 源码仓库](https://github.com/orientechnologies/orientdb)
- [OrientDB 分布式文档](https://orientdb.com/docs/3.2/distributed/Distributed-Architecture)
- [B+tree 维基百科](https://en.wikipedia.org/wiki/B%2Btree)

## 与主核 / AI 的关系

本项目的十篇机制页把「多模型数据库怎么在一套内核里统一文档、图与 SQL」拆开呈现，供 agent 在检索、改写与对照时使用。

**其一，解析—计划—执行三段分离**对应主核 query 层，`agent` 应复用分层而不是把理解与执行混写。

**其二，稳定 RID 与缓存分层**对应主核 catalog/buffer pool，agent 的记忆引用也应稳定且可缓存。

**其三，SBTree 与 Lucene 两类索引并存**对应主核索引模态，agent 应为结构化与文本检索分别建模。

**其四，乐观事务 + WAL + 两阶段提交**对应主核 txn/wal，agent 的多步操作也应有暂存、提交与恢复语义。

**其五，图遍历在 SQL 步骤框架内实现**对应主核 graph modality，agent 的图推理应作为可替换模块而非散落在查询里。

**而有一处主核明显更强：** 主核的 L0–L4 依赖门禁与 `-Werror` 把架构纪律固化到工具链；OrientDB 依赖源码约定与人工审查——agent 项目应把「分层不可越界」写成门禁脚本，而非只写在文档里。
