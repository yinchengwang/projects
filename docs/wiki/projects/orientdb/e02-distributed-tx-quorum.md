---
project: orientdb
feature: distributed-tx-quorum
title: 分布式事务协调与法定人数
page_type: feature
schema_version: 1
refs:
  - path: distributed/src/main/java/com/orientechnologies/orient/server/distributed/impl/ODistributedTxCoordinator.java
    symbols: [ODistributedTxCoordinator, LOCAL_RESULT_SUCCESS, tryCommit, sendPhase2Task, createTxPhase1Task, createTxPhase2Task, ODistributedRequestId, OTransactionIdPromise, commit]
  - path: distributed/src/main/java/com/orientechnologies/orient/server/distributed/impl/ODistributedDatabaseImpl.java
    symbols: [ODistributedDatabaseImpl, getLocalNodeName, registerTxContext, popTxContext, getTxContext, internalPocessRequest, execute, getActiveTxContexts]
  - path: distributed/src/main/java/com/orientechnologies/orient/server/distributed/impl/ODistributedMessageServiceImpl.java
    symbols: [ODistributedMessageServiceImpl, registerRequest, responsesByRequestIds, purgePendingMessages, handleUnreachableNode, getAverageResponseTime, updateLatency]
  - path: distributed/src/main/java/com/orientechnologies/orient/server/distributed/impl/ODefaultDistributedStrategy.java
    symbols: [ODefaultDistributedStrategy, validateConfiguration, getNodesConcurInQuorum, QUORUM_LOCAL_DC, QUORUM_TYPE]
---
## 一句话职责

在多节点间协调事务提交：`ODistributedTxCoordinator` 跑两阶段协议，`ODistributedMessageServiceImpl` 匹配请求与响应，`ODefaultDistributedStrategy` 决定哪些节点计入写法定人数；不负责本地页布局、WAL 编码与 SQL 计划生成。

## 机制是什么

OrientDB 的分布式模块在 `distributed/src`，核心包 `com.orientechnologies.orient.server.distributed.impl`。`ODistributedTxCoordinator` 是事务协调器：`commit` 接 `ODatabaseDocumentDistributed` 与 `OTransactionInternal`，先 `database.getContext().nextRequestId()` 拿 `ODistributedRequestId`，再向 `getTransactionSequence().next()` 申请 `OTransactionIdPromise`；拿到全局事务 id 后 `tryCommit`，否则按 `ORetryInfo` 的退避重试，超过 `maxRetries` 抛 `ODistributedOperationException("Reached limit of retry to commit")`。

两阶段协议体现在 `createTxPhase1Task`/`createTxPhase2Task` 与 `sendPhase2Task`：phase1 在各节点准备与锁资源，phase2 根据结果提交或回滚。`handleResponse`/`localOk`/`localKo` 处理本地与远端结果，`LOCAL_RESULT_SUCCESS = "OK"` 是哨兵字符串。

`ODistributedMessageServiceImpl` 是请求-响应匹配器。类注释说明「Each node creates own instance to talk with each others」：它用 `ConcurrentHashMap<Long, ODistributedResponseManager> responsesByRequestIds` 按请求 id 找等待者，`registerRequest` 注册，`purgePendingMessages` 由 TimerTask 定时清理超时请求，`handleUnreachableNode` 在节点失联时唤醒所有等待该节点的响应管理器；`getAverageResponseTime`/`updateLatency` 维护延迟指标。

`ODefaultDistributedStrategy.getNodesConcurInQuorum` 决定法定人数参与者：写操作（`QUORUM_TYPE.WRITE`/`WRITE_ALL_MASTERS`）只让 master 节点参与，非写操作让所有节点参与并加上本地节点；`validateConfiguration` 拒绝 CE 版本不支持的 data-center 与 `QUORUM_LOCAL_DC` 配置。

## 怎么实现的

`ODistributedTxCoordinator.commit` 的重试循环是真实代码：拿不到 `OTransactionIdPromise` 时，`retry.nextRetry()` 给出等待毫秒，`Thread.sleep` 后重试；中断时恢复中断标志并包装成 `OInterruptedException`。这把「全局事务序号暂时不可用」当成可重试的瞬态故障。

`ODistributedDatabaseImpl` 管理本地分布式上下文：`registerTxContext`/`popTxContext`/`getTxContext` 维护事务上下文栈，`internalPocessRequest`（源码里就是这个名字）处理进来的请求，`execute` 执行本地操作，`getActiveTxContexts` 暴露活跃事务，`startOperation`/`endOperation` 做计数，`getLocalNodeName` 返回本节点名。

`ODistributedMessageServiceImpl` 的构造函数创建 `asynchMessageManager` TimerTask，其 `run()` 调 `purgePendingMessages`；`responsesByRequestIds` 是并发 Map，配合 `handleUnreachableNode` 避免请求永久挂起。`updateLatency`/`getNodesLatencies` 把网络延迟纳入可观测面。

`ODefaultDistributedStrategy` 的 CE 限制很有意思：`QUORUM_LOCAL_DC` 与数据中心配置只在企业版支持，CE 下 `validateConfiguration` 直接抛 `OConfigurationException`。这说明 quorum 策略是分层授权的。

## 关键取舍

**源码事实：** `ODistributedTxCoordinator` 有 `commit`、`tryCommit`、`createTxPhase1Task`/`createTxPhase2Task`、`sendPhase2Task`、`LOCAL_RESULT_SUCCESS`，构造参数含 `maxRetries`/`retryDelay`，拿不到 `OTransactionIdPromise` 时按 `ORetryInfo` 退避重试。`ODistributedMessageServiceImpl` 用 `responsesByRequestIds: ConcurrentHashMap<Long, ODistributedResponseManager>`、`registerRequest`、`purgePendingMessages`、`handleUnreachableNode`。`ODefaultDistributedStrategy.getNodesConcurInQuorum` 对 WRITE/WRITE_ALL_MASTERS 只选 master，CE 下 `validateConfiguration` 拒绝 `QUORUM_LOCAL_DC`。

**架构推论：** 全局事务序号先于两阶段提交获取，让冲突检测有稳定顺序；请求 id 与事务 id 各自独立，分别用于网络匹配与排序。

**架构推论：** 节点失联时主动唤醒等待者，避免分布式等待 indefinite hang。

**架构推论：** quorum 参与者按操作类型分派，写操作只算 master 是可用性与一致性的折中；企业版才支持数据中心级 quorum。

**而有一处主核明显更强：** 主核 `engine/db/` 是单机内核，没有网络分区与法定人数问题；OrientDB 的分布式层把两阶段、重试、响应匹配与 quorum 策略放在多个 impl 类里协同，agent 系统若做多节点编排也需要同样的显式协议，而不是靠隐式重试。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `distributed/src/main/java/com/orientechnologies/orient/server/distributed/impl/ODistributedTxCoordinator.java` | `ODistributedTxCoordinator` | 两阶段事务协调器 |
| `distributed/src/main/java/com/orientechnologies/orient/server/distributed/impl/ODistributedTxCoordinator.java` | `tryCommit` / `createTxPhase1Task` / `createTxPhase2Task` / `sendPhase2Task` | 两阶段协议步骤 |
| `distributed/src/main/java/com/orientechnologies/orient/server/distributed/impl/ODistributedTxCoordinator.java` | `OTransactionIdPromise` / `ODistributedRequestId` / `LOCAL_RESULT_SUCCESS` | 事务序号、请求 id、结果哨兵 |
| `distributed/src/main/java/com/orientechnologies/orient/server/distributed/impl/ODistributedDatabaseImpl.java` | `ODistributedDatabaseImpl` | 本地分布式上下文 |
| `distributed/src/main/java/com/orientechnologies/orient/server/distributed/impl/ODistributedDatabaseImpl.java` | `registerTxContext` / `internalPocessRequest` / `getActiveTxContexts` | 上下文栈与请求处理 |
| `distributed/src/main/java/com/orientechnologies/orient/server/distributed/impl/ODistributedMessageServiceImpl.java` | `responsesByRequestIds` / `registerRequest` / `purgePendingMessages` | 响应匹配与超时清理 |
| `distributed/src/main/java/com/orientechnologies/orient/server/distributed/impl/ODefaultDistributedStrategy.java` | `getNodesConcurInQuorum` / `QUORUM_LOCAL_DC` | 法定人数与版本限制 |

## 参考

- [两阶段提交协议维基百科](https://en.wikipedia.org/wiki/Two-phase_commit_protocol)
- [OrientDB 分布式架构文档](https://orientdb.com/docs/3.2/distributed/Distributed-Architecture)
- [Raft 论文](https://raft.github.io/raft.pdf)
- [PostgreSQL 同步复制文档](https://www.postgresql.org/docs/current/warm-standby.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的单机事务与 WAL，本机制给出五条 agent 工程启示。

**其一，先拿全局序号再做两阶段。** `OTransactionIdPromise` 先于 phase1 获取，让冲突排序稳定；agent 的多节点任务也应先分配全局序号。

**其二，请求 id 与事务 id 分离。** `ODistributedRequestId` 用于网络匹配，事务序号用于排序；agent 的消息 id 与任务 id 同样不应混用。

**其三，失联要主动唤醒等待者。** `handleUnreachableNode` 避免永久挂起；agent 等待外部服务时也应有超时与主动失败通道。

**其四，法定人数按操作类型分派。** 写只算 master、读算全部节点；agent 的多数投票也应按操作语义选择参与者集合。

**其五，协议步骤显式化。** phase1/phase2 是两个独立任务类；agent 的编排也应把「准备」与「提交」拆开，而不是单次调用。

**而有一处主核明显更强：** 主核单机事务与 WAL 有单一时间线，推理简单；OrientDB 的分布式提交跨多个 impl 类协同——agent 系统做多节点编排时必须把协议状态机写清楚，否则重试与幂等很难保证。
