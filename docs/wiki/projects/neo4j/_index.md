---
project: neo4j
page_type: overview
display_name: Neo4j
repo: https://github.com/neo4j/neo4j
license: GPL-3.0
language: Java
stars: 17480
stars_as_of: 2026-11-23
refs:
  - path: community/cypher/cypher-logical-plans/src/main/scala/org/neo4j/cypher/internal/logical/plans/LogicalPlan.scala
    symbols: [LogicalPlan, NodeByLabelScan, AllNodesScan]
  - path: community/bolt/src/main/java/org/neo4j/bolt/protocol/BoltProtocolRegistry.java
    symbols: [BoltProtocolRegistry, versionsAvailable, getLatest]
  - path: community/record-storage-engine/src/main/java/org/neo4j/kernel/impl/store/RecordStore.java
    symbols: [RecordStore, getRecordByCursor, newRecord]
  - path: community/index/src/main/java/org/neo4j/index/internal/gbptree/GBPTree.java
    symbols: [GBPTree, seek, writer]
  - path: community/kernel/src/main/java/org/neo4j/kernel/impl/api/state/TxState.java
    symbols: [TxState, nodeState, relationshipState]
---
## 一句话职责

Neo4j 是一套用 Cypher 查询的属性图数据库：把图元素存成记录、用 B+tree 索引与标签位图加速访问，通过 Bolt 协议对外服务，并以 WAL 与锁保证事务的持久与隔离。

## 机制是什么

本页是 `neo4j` 项目的总览，串起十篇机制页。快照来自默认分支 2026.10 的 tarball，共 13738 文件、9185 个 `.java` 与 3335 个 `.scala`。该快照只有 `community/` 顶层目录，没有 `enterprise/` 与 `causal-clustering`，所以所有 refs 的 `--src-prefix` 统一为 `community/`。

Neo4j 的架构可以沿一条查询路径理解。**入口是 Bolt**：`community/bolt` 模块实现协议版本协商（`BoltProtocolRegistry`）与 PackStream 编码（`TypeMarker` / `ChunkFrameEncoder`），把驱动发来的二进制消息转成内部请求。**接着是 Cypher 编译**：`community/cypher` 的 front-end 做预解析、ANTLR 解析与语义检查，planner 用 `LogicalPlanningContext` 结合统计与代价模型产出 `LogicalPlan`。**再往下是执行与事务**：`kernel` 的 `TxState` 缓存事务本地增量，`lock` 模块的 `LockManager` 按六级粒度加锁，变更先进 WAL（`LogFile` / `CheckPointer`）。**最底层是存储**：`record-storage-engine` 把节点/关系/属性映射成定长记录，`io/pagecache` 提供 `PageCache` / `PagedFile` 缓冲池，`index` 模块用 `GBPTree` 建索引，`kernel` 的 `TokenScan*` 用位图做标签扫描。

十篇机制页分五组，每组两篇：A 组讲 Cypher 预解析与 AST→语义→逻辑计划；B 组讲 Bolt 协议协商与 PackStream 分帧；C 组讲记录页布局与页缓存缓冲池；D 组讲 GBPTree 的 crab latching 与 token scan 位图；E 组讲 TxState/锁与 WAL/checkpoint。每页都只写能在源码里用词边界正则验证的符号，不猜测。

## 怎么实现的

从模块依赖看，Neo4j 是一条分层流水线。`bolt` 依赖 `bolt-messages` 与 `packstream`（都在 bolt 模块内），通过 `BoltProtocolRegistry` 选中具体版本处理器，再由 Netty 连接器把字节送进 `Connection`。`cypher` 的 planner 依赖 `cypher-logical-plans` 的算子树与 `kernel-api` 的 `PlanContext`，后者提供索引与统计信息。

`kernel` 是中枢：`TxState` 把事务内改动记成 DiffSet，`LockManager` 管理资源锁，`CheckPointer` 周期性写 checkpoint。存储侧，`record-storage-engine` 的 `RecordStore` 系列通过 `PageCursor` 读写定长记录；属性存储用 14 种类型的位布局编码；`index` 的 `GBPTree` 用 generation-safe 指针与 crab latching 实现崩溃安全的 B+tree；标签扫描把 `(tokenId, entityId/64)` 作为 key、64 位位集作为 value 存进同一棵 B+tree。

WAL 路径上，`LogFile.getTransactionLogWriter()` 产出 `LogWriter`，把事务表示追加到日志；`CheckPointer.checkPointIfNeeded(TriggerInfo)` 在阈值满足时刷盘并写检查点，返回的 append index 是崩溃恢复的起点。集群场景下 `forceCheckPoint` 还带 `consensusIndex`，与 Raft 日志对齐。

## 关键取舍

**源码事实：** 该 tarball 只有 `community/`，没有 `enterprise/` 与因果集群源码；Java 9185 文件、Scala 3335 文件。`PageCache.PAGE_SIZE = 8192`；`TokenScanLayout.KEY_SIZE = Integer.BYTES + 6`；`ChunkFrameEncoder.MAX_CHUNK_LENGTH = (1 << 16) - 1`；`TxState` 的 Javadoc 自承 `very large` 且是 `gathering point`；`checkPointIfNeeded` 注释断言 `does NOT handle concurrency since there should be only one check point thread running`。

**架构推论：** 「社区版快照」让我们只能验证 community 层的真实机制，Raft/因果集群无法在此快照中取证，因此不写相关机制页——**没有源码就不编造**。

**架构推论：** 「Cypher 编译多阶段」把语法、语义、规划分开，每层只处理一种关注点——**编译链的清晰度来自阶段边界**。

**架构推论：** 「存储格式位级编码」把空间效率推到极致，代价是格式自描述性下降——**紧凑与可解释需要权衡**。

**架构推论：** 「页锁与事务锁分层」让并发控制各司其职：页级防淘汰、事务级防冲突——**一级锁解决一个问题**。

**而有一处主核明显更强：** 主核 `engine/db/` 把 catalog、WAL、MVCC、buffer pool、B-tree、图模态收敛在一个内核内，分层由 `check_deps.sh` 强制；Neo4j 的机制分散在 community 下多个 Maven 模块，一致性不变量多处靠注释约定。**对 agent 工程而言，「机制集中 + 门禁强制」比「模块分散 + 文档约定」更可靠**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `community/cypher/.../LogicalPlan.scala` | `LogicalPlan` | Cypher 逻辑计划算子树 |
| `community/bolt/.../BoltProtocolRegistry.java` | `BoltProtocolRegistry` | Bolt 协议版本注册与查找 |
| `community/record-storage-engine/.../RecordStore.java` | `RecordStore` | 记录存储读写接口 |
| `community/index/.../GBPTree.java` | `GBPTree` | B+tree 索引门面 |
| `community/kernel/.../TxState.java` | `TxState` | 事务本地叠加态 |

## 参考

- [Neo4j 官方文档](https://neo4j.com/docs/)
- [Neo4j GitHub 仓库](https://github.com/neo4j/neo4j)
- [Cypher 查询语言参考](https://neo4j.com/docs/cypher-manual/current/)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的多模态内核，Neo4j 给 agent 工程五条总体启示。

**「分层流水线」对应主核的 L0-L4 分层。** 主核用 `check_deps.sh` 强制依赖方向；Neo4j 的 bolt→cypher→kernel→storage 是自然分层。**agent 系统应明确每层职责，禁止跨层反向依赖。**

**「符号先验证再写」对应主核的门禁纪律。** 主核编译要求零警告、依赖门禁零失败；本项目每页符号都经词边界正则验证。**agent 写文档/代码时也要「先验证再陈述」，避免幻觉。**

**「机制集中 vs 分散」对应主核的内核收敛。** 主核把 catalog/WAL/MVCC/buffer pool 收在一个内核；Neo4j 散在多个 Maven 模块。**agent 的关键能力应收敛到少数模块，便于审计与维护。**

**「格式可解释性」对应主核的 catalog 类型定义。** 主核把类型集中在 catalog；Neo4j 的位布局格式紧凑但难自动解析。**agent 的中间格式要兼顾紧凑与自描述。**

**「不变量由结构保证」对应主核的显式 xid 与成对 latch。** 主核用代码结构固化不变量；Neo4j 多处靠注释约定单线程等前提。**agent 应把关键约束写进代码结构，而不是依赖文档。**
