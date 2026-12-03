---
project: arangodb
page_type: overview
display_name: ArangoDB
repo: https://github.com/arangodb/arangodb
license: NOASSERTION
language: C++
stars: 14302
stars_as_of: 2026-11-23
refs:
  - path: arangod/Aql/ExecutionPlan.cpp
    symbols: [instantiateFromAst, fromNode]
  - path: arangod/Aql/ExecutionEngine.cpp
    symbols: [ExecutionEngine, instantiateFromPlan]
  - path: arangod/RocksDBEngine/RocksDBCollection.cpp
    symbols: [RocksDBCollection, insertDocument]
  - path: arangod/RocksDBEngine/RocksDBEdgeIndex.cpp
    symbols: [RocksDBEdgeIndex]
  - path: arangod/Graph/Enumerators/TwoSidedEnumerator.cpp
    symbols: [TwoSidedEnumerator]
  - path: arangod/Graph/Queues/WeightedQueue.h
    symbols: [WeightedQueue]
  - path: arangod/RocksDBEngine/RocksDBTransactionState.cpp
    symbols: [RocksDBTransactionState, commitTransaction]
  - path: arangod/RocksDBEngine/RocksDBWalAccess.cpp
    symbols: [RocksDBWalAccess, tail]
  - path: arangod/Agency/Agent.cpp
    symbols: [Agent, recvAppendEntriesRPC]
  - path: arangod/Replication2/ReplicatedLog/Algorithms.cpp
    symbols: [calculateCommitIndex, ParticipantState]
---

## 一句话职责

ArangoDB 是多模型数据库：同一套内核同时提供文档、图与键值访问，用 AQL 作为统一查询语言，以 RocksDB 作为本地存储引擎，并通过 Agency（RAFT）与 Replication2 组成分布式集群。

## 机制是什么

**ArangoDB 不是「文档库外面套一层图」，而是图与文档共用存储与事务。** `LogicalCollection` 同时承载文档集合与边集合；边索引由系统自动创建（`EdgeIndexDefinition::normalize` 在用户创建时返回 forbidden），图的 `_from`/`_to` 就是文档里的两个属性。`RocksDBEdgeIndex` 把方向编码进 RocksDB key，双向邻接查询都是前缀扫描。**「图是文档的一种视图」让多模型不必维护两套存储**。

**统一查询语言 AQL 负责把四种模型接到同一执行栈。** `Parser` 把查询串变成 AST，`ExecutionPlan::instantiateFromAst` 把 AST 翻译成节点树，`Optimizer` 生成候选计划，`ExecutionEngine::instantiateFromPlan` 再按服务器角色实例化成执行块树。单机与集群共用 `ExecutionBlockImpl` 拉式协议；Scatter/Gather/Remote 节点把网络边界变成计划节点。**「同一计划、多种实例化」是分布式 AQL 的核心抽象**。

**本地存储层按用途分 RocksDB 列族。** `RocksDBColumnFamilyManager` 管理 Documents、PrimaryIndex、EdgeIndex、VPackIndex、GeoIndex、FulltextIndex、ReplicatedLogs、MdiIndex、VectorIndex 等 11 个列族，共享一个 WAL。`RocksDBCollection::insertDocument` 与 `lookupDocumentVPack` 用 `LocalDocumentId` + `RevisionId` 完成文档读写；写操作经 savepoint 同时更新索引和事务追踪。**「多列族共享 WAL」让跨索引写入保持原子，同时允许每类索引独立调优**。

**事务与 WAL 是写路径的 spine。** `RocksDBTransactionState::beginTransaction` 获取集合锁并开启缓存事务，`commitTransaction` 走 `doCommit().thenValue(...)`，`abortTransaction` 清理并清查询缓存。`RocksDBWalAccess::tail` 让复制 follower 按 sequence 拉增量；`RocksDBRecoveryManager` 用 `WBReader` 重放同一份 WAL 恢复本机状态。**「一份日志两种消费者」把复制与恢复统一在同一时间轴上**。

**集群有两条共识/复制链路。** Agency 用 RAFT 维护配置树（Supervision 负责把目标状态收敛）；Replication2 用复制日志复制集合变更，`calculateCommitIndex` 按 write concern 与参与者状态算提交点，文档状态机把日志应用成集合操作。**「配置共识与数据复制分层」让每层保持简单**。

**扩展面由 V8/JavaScript 与 Foxx 提供。** AqlFunctionFeature 注册内建函数与用户函数，V8 执行 UDF；FoxxFeature 把 JavaScript 服务挂到 HTTP 路由，v8-actions.cpp 把请求/响应在 C++ 与 V8 对象间转换。**「C++ 内核 + JS 扩展」让应用逻辑与存储引擎解耦**。

## 怎么实现的

本文按 **5 组 × 2 篇 = 10 个机制页**组织：**A AQL 解析与执行**、**B 文档与索引**、**C 图遍历**、**D 事务与 WAL**、**E 集群与扩展**。

**A 组讲「查询如何跑」。** `a01` 讲 Parser/Ast/ExecutionPlan 的解析与计划构造、`configureWriteQuery` 在解析期登记写集合、计划可 VelocyPack 序列化以便下发；`a02` 讲 `ExecutionEngine::instantiateFromPlan` 的角色分派、`ExecutionBlockImpl<Executor>` 模板、`AqlCallStack` 拉式协议与 `AqlItemBlock` 寄存器块。

**B 组讲「数据如何落盘」。** `b01` 讲 11 个列族的分工、`LocalDocumentId`/`RevisionId` 双标识、`GetForUpdate`/`PutUntracked`/`SingleDelete` 与 savepoint；`b02` 讲边索引禁止用户创建、方向进 key、值用 LZ4 且只在省 25% 时压缩、事务性边缓存。

**C 组讲「图如何走」。** `c01` 讲 `TwoSidedEnumerator::Ball` 双向扩展、`PathValidator` 编译期唯一性策略、`TraverserOptions` 对非法组合早拒绝、Provider 屏蔽单机/集群；`c02` 讲 FIFO/LIFO/加权堆队列与 `ResourceUsageScope` 的 RAII 记账。

**D 组讲「写入如何持久」。** `d01` 讲事务 begin/commit/abort 状态机、锁计时、`registerTransaction` 与缓存 term 绑定；`d02` 讲 `tail` 按 batch 不切断 chunk、`WBReader` 恢复进度与 `ReplayHandler` 索引重建。

**E 组讲「多机如何协同」。** `e01` 讲 Agency 的 `logLeaderSingle`、`recvAppendEntriesRPC`、commitIndex 单调推进与 RAFT 指标；`e02` 讲 `AppendEntriesManager` 的拒绝分支、`calculateCommitIndex` 的 eligible/forced 判定与文档状态机。

**盘点范围**：排除 `3rdParty/` 后，`*.c`/`*.cc`/`*.cpp`/`*.h`/`*.hpp` 共约 11690 个文件；其中 `arangod/` 2514 文件（约 51.4 万行）、`lib/` 1166 文件（约 67.6 万行）、`tests/` 2768 文件、`js/` 4268 文件。核心机制目录为 `arangod/Aql/`（679 文件）、`arangod/Graph/`（109）、`arangod/Indexes/`（38）、`arangod/Transaction/`（42）、`arangod/RocksDBEngine/`（185）、`arangod/Replication2/`（244）、`arangod/Agency/`（70）、`arangod/V8Server/`（53）。`--src-prefix` 取 `arangod,lib`。

## 关键取舍

**源码事实：** `EdgeIndexDefinition::normalize` 对用户建边索引返回 `TRI_ERROR_FORBIDDEN`；`RocksDBColumnFamilyManager` 固定 11 个列族名；`TraverserOptions` 拒绝 `uniqueEdges=global` 与负权；`RocksDBWalAccess::tail` 注释明确不切断 WriteBatch；`logNonBlocking` 持久化失败即 `FATAL_ERROR_EXIT`。

**架构推论：** 「图即文档视图」让多模型共用一套事务与 WAL，但边索引必须系统托管。

**架构推论：** 「拉式块协议」让 LIMIT 下推与分布式片段复用同一执行栈，代价是调用栈复杂度上升。

**架构推论：** 「一份 WAL 服务复制与恢复」让时间轴统一，但逻辑语义需塞进 log value，解析逻辑分散。

**架构推论：** 「配置共识与数据复制分层」让 Agency 保持轻量，但需要 Supervision 做目标状态收敛。

**而有一处主核明显更强：「可观测性与显式事务 ID」。** 主核 `engine/db/` 的 `wal_append_xid` 把 xid 显式写进每条日志，`wal_group_durable` 有明确提交点，`catalog/catalog.c` 集中管理 schema，`exec_explain.c` 让 EXPLAIN 与执行共用 plan_push，`common/lockstat.c` 记录锁等待。ArangoDB 的能力更广（多模型、分布式、JS 扩展），但可观测信息散落在 `ExecutionStats`、RAFT 指标、WAL log value 与 RecoveryManager 日志里。**对 agent 运行时而言，「每一步做了什么、依据什么决策、事务边界在哪里」必须可查询，这正是主核的强项**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `arangod/Aql/Parser/Parser.cpp` | `Parser` / `parseWithDetails` | AQL 解析与 AST 序列化 |
| `arangod/Aql/ExecutionPlan.cpp` | `instantiateFromAst` / `fromNode` | AST 到执行计划 |
| `arangod/Aql/ExecutionEngine.cpp` | `ExecutionEngine` / `instantiateFromPlan` | 执行引擎实例化 |
| `arangod/RocksDBEngine/RocksDBCollection.cpp` | `RocksDBCollection` | 文档 CRUD |
| `arangod/RocksDBEngine/RocksDBEdgeIndex.cpp` | `RocksDBEdgeIndex` | 边索引与邻接缓存 |
| `arangod/Graph/Enumerators/TwoSidedEnumerator.cpp` | `TwoSidedEnumerator` | 双向图遍历 |
| `arangod/Graph/Queues/WeightedQueue.h` | `WeightedQueue` | 加权遍历队列 |
| `arangod/RocksDBEngine/RocksDBTransactionState.cpp` | `RocksDBTransactionState` | 事务状态机 |
| `arangod/RocksDBEngine/RocksDBWalAccess.cpp` | `RocksDBWalAccess` / `tail` | WAL 尾部读取 |
| `arangod/Agency/Agent.cpp` | `Agent` / `recvAppendEntriesRPC` | RAFT 配置共识 |
| `arangod/Replication2/ReplicatedLog/Algorithms.cpp` | `calculateCommitIndex` | 复制提交点计算 |

## 参考

- [ArangoDB 源码仓库](https://github.com/arangodb/arangodb)
- [ArangoDB 官方文档](https://docs.arangodb.com)
- [AQL 文档](https://docs.arangodb.com/stable/aql/)
- [图文档](https://docs.arangodb.com/stable/graphs/)
- [事务文档](https://docs.arangodb.com/stable/transactions/)
- [RocksDB Wiki](https://github.com/facebook/rocksdb/wiki)

## 与主核 / AI 的关系

ArangoDB 与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「多模态如何共存」上是两种答案：前者把图、文档、向量都压到 RocksDB 列族与 AQL 之下，后者用 catalog / WAL / MVCC / graph modality 的分层显式表达每种模态。

**其一，模型接入方式。** 主核 `spi/registry.c` 用 AM 接口统一 heap/btree/graph/vector，`modalities/graph/graph_am.c` 显式实现图访问；ArangoDB 用边索引 key 编码让图走同一 RocksDB。**前者接口清晰，后者存储紧凑**。

**其二，事务与可见性。** 主核 `txn/mvcc.c` 用 xmin/xmax 与 clog 判断可见性，`wal/wal.c` 显式 xid；ArangoDB 把可见性交给 RocksDB snapshot 与 `ReadOwnWrites`。**主核的显式 xid 更利于 agent 长链路追踪**。

**其三，WAL 与恢复。** 主核 `wal/recovery.c` 按记录类型重放，ArangoDB 用 WBReader/ReplayHandler/MyWALDumper 三个 handler 消费同一 WAL。**单一重放路径更容易验证**。

**其四，配置与 schema。** 主核 `catalog/catalog.c` 集中注册对象，ArangoDB 用 Agency 的 VelocyPack 配置树 + Supervision 收敛。**catalog 的单一入口更利于变更前校验**。

**其五，可观测性。** 主核能用 `EXPLAIN ANALYZE`、`pg_locks` 风格的等待统计、`pg_settings.source` 风格的配置来源；ArangoDB 需组合多套指标。**agent 运行时最需要的就是这种统一系统视图**。

**对 agent 工程的 5 条启示：** 1）多模态能力要共用一套事务与日志，而不是各建一套；2）查询计划要可序列化、可解释、可反向重建；3）写操作绑显式逻辑 ID，便于快照与回滚；4）加速结构（缓存/索引）必须共享主存储的一致性边界；5）每一步执行都要产出可查询的证据，而不是只产出结果。
