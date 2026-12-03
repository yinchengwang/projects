---
project: arangodb
feature: replication2-log
title: Replication2 复制日志与提交索引
page_type: feature
schema_version: 1
refs:
  - path: arangod/Replication2/ReplicatedLog/Components/AppendEntriesManager.cpp
    symbols: [AppendEntriesManager, appendEntries]
  - path: arangod/Replication2/ReplicatedLog/Algorithms.cpp
    symbols: [calculateCommitIndex, ParticipantState]
  - path: arangod/Replication2/StateMachines/Document/DocumentFollowerState.cpp
    symbols: [DocumentFollowerState]
---
## 一句话职责

用复制日志（ReplicatedLog）把文档级变更以日志条目形式复制到 follower，由 `calculateCommitIndex` 按 write concern 计算提交点，再由状态机把日志应用到集合。

## 机制是什么

**Replication2 是 ArangoDB 3.12 之后的下一代复制栈。** 与 Agency 的 RAFT 配置日志不同，它复制的是集合的文档变更。`AppendEntriesManager`（`arangod/Replication2/ReplicatedLog/Components/AppendEntriesManager.cpp`）处理 follower 发来的 `AppendEntriesRequest`：先记 `LOG_CTX("7f407", TRACE, ...) << "receiving append entries"`，若已有请求在飞行中则拒绝（「request in flight」）；检查 term 与 leader 身份，对不上就拒绝；`store->appendEntries(InMemoryLog{request.entries}, ...)` 写入内存日志；成功后记「append entries successful」。**「请求去重 + term/leader 校验 + 内存日志」是 follower 侧的三道门**。

**提交点由 write concern 与参与者状态共同决定。** `algorithms::calculateCommitIndex(participants, effectiveWriteConcern, currentCommitIndex, lastTermIndex, currentSyncCommitIndex)`（`arangod/Replication2/ReplicatedLog/Algorithms.cpp`）先筛 eligible 参与者：未被排除、快照可用、且 `lastTerm() == lastTermIndex.term`，注释明确「must never commit log entries from older terms」。若 WC 大于参与者数且都 eligible，则无法提交（返回 `withFewerParticipantsThanWriteConcern`）。再处理 forced 参与者：其 `lastIndex` 限制最小提交点；WC==0 直接返回 spearhead；否则取 eligible 按 lastIndex 排序的第 WC 个位置作为提交点。**「提交点计算把成员资格、任期、write concern 全部变成输入」让复制策略可配置且可审计**。

**文档状态机把日志变成集合操作。** `arangod/Replication2/StateMachines/Document/DocumentFollowerState.cpp` 是 follower 侧的状态机：开头注释「Get ready to replay the log」，`DocumentLeaderState::recoverEntries` 在 leader 恢复阶段重放日志；注释还提到「If we replayed a snapshot, we need to wait for views to…」。`DocumentStateErrorHandler.cpp` 处理 applyEntries/leader recovery 期间的错误（如重建索引不可能时的处理）。**「状态机把通用复制日志翻译成集合语义」是 Replication2 分层的核心**。

**组件化拆分提高可测性。** `ReplicatedLog/Components/` 下有 `AppendEntriesManager`、`InMemoryLogManager`、`StorageManager`、`CompactionManager`、`SnapshotManager`、`FollowerCommitManager`、`MessageIdManager`、`StateHandleManager` 等，各自有 `I*` 接口头。`LogFollower`/`LogLeader` 组合这些组件；`ReplicatedState` 再把状态机挂到日志上。**「每个复制职责一个组件 + 接口」让复杂协议可以做单元测试**。

**快照与日志压缩是必备能力。** `SnapshotManager.cpp`/`StorageManager.cpp` 负责把日志前缀固化成快照，`CompactionManager` 清理已提交日志；`ILogPersistor.h` 抽象持久化后端（RocksDB/WAL）。**「日志不能无限增长」在 Replication2 里通过快照 + 压缩解决**。

## 怎么实现的

**AppendEntries 的拒绝分支。** `AppendEntriesManager::appendEntries` 检查：请求在飞行中、term 不匹配、leader 不匹配、日志冲突（「log conflict - reason」），分别返回不同的拒绝原因。`MessageIdManager` 给请求编号避免重复应用。**「拒绝原因可区分」让 leader 能针对性重试或回退日志**。

**eligible 过滤的三个条件。** `isAllowedInQuorum()`（未被排除）、`isSnapshotAvailable()`（有可用快照）、`lastTerm() == lastTermIndex.term`。注释解释：被排除的服务器不能进入任何 quorum，旧 term 的条目绝不能提交。`ParticipantState` 还带 `isForced()`（强制参与者参与提交下限）。**「任期一致」是 Raft 类协议的安全底线，这里被显式编码进提交计算**。

**forced 参与者的下限约束。** `minForcedCommitIndex` 初始为 `spearhead`（`lastTermIndex.index`），每个 forced 参与者若 term 不匹配就直接返回 `withForcedParticipantNotInQuorum`，否则用其 `lastIndex` 取最小。**「强制副本落后就阻塞提交」比静默跳过更安全**。

**Actor 化的文档状态机。** `StateMachines/Document/Actor/` 下有 `ApplyEntries.cpp`、`Transaction.h` 等文件，把日志应用做成 actor 消息；`ActiveTransactionsQueue` 跟踪进行中的事务；`DocumentStateTransactionHandler.cpp` 处理事务边界。注释提到「during leader or follower recovery」的错误处理。**「日志应用是异步 actor 流」让状态机能与复制层解耦**。

**与 Agency 的分工。** `AgencyMethods.cpp` / `AgencyCollectionSpecification.cpp` 在 Agency 中维护 replicated log 的目标规格（Target/Plan），`CollectionGroupSupervision.cpp` 检查日志是否收敛，不满足则生成 `UpdateReplicatedLogConfig` 动作。**「Agency 决定要有几条日志、谁是 leader；Replication2 负责把日志复制好」是两层共识的分工**。

## 关键取舍

**源码事实：** `AppendEntriesManager.cpp` 的 `appendEntries` 检查「request in flight」、term/leader 匹配、日志冲突，成功后 `store->appendEntries(InMemoryLog{request.entries}, ...)`；`Algorithms.cpp` 的 `calculateCommitIndex` 按 `isAllowedInQuorum()`、`isSnapshotAvailable()`、`lastTerm()==lastTermIndex.term` 筛 eligible，按 WC 取第 N 个 lastIndex，处理 forced 参与者下限；`DocumentFollowerState.cpp` 与 `DocumentLeaderState.cpp` 负责日志重放与应用。

**架构推论：** 「写成组件 + 接口」让复制协议可分块测试，代价是组件间消息传递成本。

**架构推论：** 「提交点按 WC 计算」让一致性级别可配置，但 forced 副本会阻塞提交。

**架构推论：** 「任期一致作为硬条件」把安全性写成算法输入，而不是运行时检查。

**架构推论：** 「Agency 管规格、Replication2 管复制」让两层各自简单，但需要跨层协调。

**而有一处主核明显更强：「单一 WAL 与显式 LSN 的简单可审计性」。** 主核 `engine/db/` 只有一条 `wal/wal.c` + `wal/wal_group.c`，LSN 由 `wal_append_xid` 分配，`recovery.c` 按 checkpoint + LSN 重放；没有多组件、leader/follower 状态机、快照管理的复杂度。**Replication2 的能力更强（可配置 WC、快照、actor 化），但链路更长；主核「一条 WAL + 显式 LSN」更容易验证与调试**——agent 的可观测性同样要在「能力」与「可追踪」之间权衡。

对 agent 工程的直接价值有五条：**其一，「提交点可计算」**——多副本 agent 记忆的确认数应是显式函数，而不是感觉；**其二，「任期一致硬约束」**——旧 leader 的数据不能进入新 quorum；**其三，「拒绝原因可区分」**——重试策略要能区分「忙/term 错/leader 错/冲突」；**其四，「强制副本下限」**——关键节点落后时应阻塞而不是丢弃；**其五，「组件化 + 快照压缩」**——长链路 agent 状态要能固化日志并回收空间。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `arangod/Replication2/ReplicatedLog/Components/AppendEntriesManager.cpp` | `AppendEntriesManager / appendEntries` | follower 侧日志追加 |
| `arangod/Replication2/ReplicatedLog/Algorithms.cpp` | `calculateCommitIndex / ParticipantState` | 提交点计算 |
| `arangod/Replication2/StateMachines/Document/DocumentFollowerState.cpp` | `DocumentFollowerState` | 文档状态机应用 |
| `arangod/Replication2/ReplicatedState/ReplicatedState.h` | `ReplicatedState` | 日志与状态机绑定 |

## 参考

- [ArangoDB 源码仓库](https://github.com/arangodb/arangodb)
- [ArangoDB 官方文档](https://docs.arangodb.com)
- [ArangoDB Replication2 文档](https://docs.arangodb.com/stable/components/arangodb-server/replication/)
- [Replication2 源码](https://github.com/arangodb/arangodb/tree/devel/arangod/Replication2)

## 与主核 / AI 的关系

Replication2 与主核 `engine/db/` 的 WAL + 显式 LSN 对照。

**其一，日志复杂度。** 主核一条 WAL，Replication2 拆成多个组件 + 状态机 + 快照。

**其二，提交点。** 主核 `wal_group_durable(w, target)` 用 LSN，`calculateCommitIndex` 按 WC 与参与者状态计算。

**其三，任期一致。** 主核没有 term 概念，Replication2 把 `lastTerm()==lastTermIndex.term` 写进硬条件。

**其四，状态机。** 主核 WAL 重放直接改页，Replication2 经 actor 化的文档状态机。

**其五，可审计性。** 主核 LSN 链更短更易验证，Replication2 能力更强但链路更长。

**对 agent 的启示：** 多副本记忆的确认数应是显式可计算函数；拒绝原因要可区分；关键副本落后应阻塞提交。
