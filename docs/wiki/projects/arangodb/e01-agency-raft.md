---
project: arangodb
feature: agency-raft
title: Agency RAFT 日志与提交
page_type: feature
schema_version: 1
refs:
  - path: arangod/Agency/Agent.cpp
    symbols: [Agent, recvAppendEntriesRPC, sendAppendEntriesRPC]
  - path: arangod/Agency/State.cpp
    symbols: [logLeaderSingle, buildAppendEntriesPayload]
  - path: arangod/Agency/Store.cpp
    symbols: [Store]
---
## 一句话职责

用 RAFT 共识维护集群的 Enable/Supervision/Live 配置与计划规格，把配置变更变成有序日志条目，并通过 AppendEntriesRPC 在三个 Agent 之间复制与提交。

## 机制是什么

**Agency 是 ArangoDB 集群的「配置大脑」。** `Agent`（`arangod/Agency/Agent.cpp`）继承 `ServerThread` 与 `AgentInterface`，内部持有 `Constituent`（选主）、`State`（RAFT 日志与状态机）、`Store`（配置树）。`Agent.h` 里明确写了 `_commitIndex` 的双重语义：leader 是「已说服多数派写入日志」的位置，follower 是 leader 告知的 lastApplied；注释还说明可以在不加锁时用 `sendEmptyAppendEntriesRPC` 读它。**「配置一致性用 RAFT，数据一致性交给各 DBserver」是集群分工的基线**。

**写操作先成为日志，再应用到状态机。** `State::logLeaderSingle(slice, term, clientId)`（`arangod/Agency/State.cpp`）持 `_logLock`（注释「log entries must stay in order」），取 `_log.back().index + 1` 调 `logNonBlocking(...)`。`logNonBlocking` 记录 leader/client/index/term/data 日志，按是否 reconfiguration 选 `persistConf` 或 `persist`；持久化失败直接 `FATAL_ERROR_EXIT()`（注释「log to disk or die」）。`logLeaderMulti` 处理事务数组，校验每项格式为 `[queries, preconditions, clientId]`，只把 `applicable[j] == APPLIED` 的项写日志。**「先持久化再应用」让崩溃后能重放，且配置变更失败即终止节点**。

**AppendEntries 接收端做三层校验。** `Agent::recvAppendEntriesRPC(term, leaderId, prevIndex, prevTerm, leaderCommitIndex, payload)` 先检查 `ready()` 与 payload 是否为数组；若收到压缩状态（`payload[0].get("readDB")` 非 None）则把 prevIndex/prevTerm 归零（「new world」）；再用 `_constituent.checkLeader(term, leaderId, prevIndex, prevTerm)` 做领导者合法性检查。空 AppendEntries 只在本地 `lastIndex() > 0` 时回成功；非空则 `_state.logFollower(payload)`，若尾部 index 未全部写入则 `ok=false`。最后在 `_outputLock` 下用 `max(ci, min(leaderCommitIndex, lastIndex))` 单调推进 `_commitIndex`。**「空洞由 commitIndex 的 min/max 夹逼」是 RAFT 日志与状态机之间的缓冲**。

**领导者定期向 follower 发心跳/复制。** `sendAppendEntriesRPC()` 与 `sendEmptyAppendEntriesRPC(followerId)` 分别做带数据与空心跳；`State::buildAppendEntriesPayload(lastConfirmed, ...)` 构造要发送的条目。Agent.h 注释说明 follower 的回答到达 leader 后更新 `_confirmed`；`challengeLeadership()` 在很多操作前调用，检查当前节点是否仍为 leader。**「读写请求前先 challengeLeadership」避免脑裂期的陈旧 leader 接受写**。

**配置树由 Store 承载。** `arangod/Agency/Store.cpp` 实现配置节点树与事务应用，`Node.h`/`Store.h` 提供路径表达；Supervision 模块（Supervision.cpp）周期性检查健康、执行 FailedLeader/MoveShard/CleanOutServer 等 Job。**「RAFT 只保证配置日志一致，Supervision 负责把目标状态收敛」是 ArangoDB 高可用架构的关键分层**。

## 怎么实现的

**Commit index 的单调推进。** `recvAppendEntriesRPC` 在 WRITE_LOCKER 下计算 `tmp = max(ci, min(leaderCommitIndex, lastIndex))`，只有 `tmp > ci` 才 `logsForTrigger()`，然后 `_commitIndex = tmp`。多个RPC乱序到达时不会倒退。**「提交点只前进」是状态机安全的前提**。

**日志序号的分配。`logLeaderSingle` 用 `_log.back().index + 1`，`logLeaderMulti` 同样；`logNonBlocking` 的 `_logLock` 保证多写并发下 index 不重复。时间戳用 `duration_cast<milliseconds>(system_clock::now().time_since_epoch()).count()`，与 clientId 一起持久化。**「index + term + timestamp + clientId」构成可追溯的配置变更记录**。

**Reconfiguration 单独持久化。** `persistConf` 与 `persist` 分开，注释表明 reconfiguration 有独立的持久化路径（涉及集群成员变化）。**「成员变更与普通配置变更分离」避免配置日志被成员变更破坏**。

**指标与可观测性。** Agent.cpp 开头声明 `DECLARE_HISTOGRAM(arangodb_agency_append_hist, ...)`（`Agency write histogram [ms]`）、`arangodb_agency_commit_hist`（`Agency RAFT commit histogram [ms]`）、`arangodb_agency_compaction_hist`、`DECLARE_GAUGE(arangodb_agency_local_commit_index, ...)`、`DECLARE_COUNTER(arangodb_agency_write_no_leader_total, ...)`。**「写、提交、压缩、提交点、无 leader 拒绝量都有指标」——这是配置服务可运维的基础**。

**`State` 的 compaction。** `_nextCompactionAfter` / `_lastCompactionAt` 成员与 `Compactor` 文件表明日志会周期性压缩，压缩也走 RAFT 提交。**「日志无限增长不可接受」让压缩成为必要机制，但压缩本身也要达成共识**。

## 关键取舍

**源码事实：** `Agent.cpp` 的 `recvAppendEntriesRPC` 依次做 `ready()` 检查、`payload.type()` 检查、`readDB` 压缩状态检测、`_constituent.checkLeader(...)`、`_state.logFollower(payload)`、`max(ci, min(leaderCommitIndex, lastIndex))` 提交点推进；`State::logLeaderSingle` 持 `_logLock` 取 `_log.back().index + 1`；`logNonBlocking` 用 `persistConf`/`persist`，失败 `FATAL_ERROR_EXIT`；Agent.h 注释明确 `_commitIndex` 在 leader/follower 上的双重语义。

**架构推论：** 「配置日志先持久化再应用」让崩溃恢复可重放，代价是每次配置写都要落盘。

**架构推论：** 「commitIndex 单调夹逼」让乱序 RPC 不影响状态机安全。

**架构推论：** 「读写前 challengeLeadership」用少量检查换脑裂期的安全性。

**架构推论：** 「配置一致性与数据一致性分层」让 Agency 保持轻量，不参与文档读写。

**而有一处主核明显更强：「catalog 的集中式 schema 与显式 xid」。** 主核 `engine/db/` 的 `catalog/catalog.c` 在 `catalog_create_table_locked` / `catalog_create_index_locked` 中用显式 xid 注册对象，`catalog_lock.c` 的 `catalog_find_table` 在锁保护下读取；ArangoDB 的 Agency 用 VelocyPack 节点树 + RAFT 日志表达配置，灵活但需要 Supervision 任务把目标状态收敛到实际节点。**主核「配置变更也带事务 ID 且单一 catalog 入口」比「配置树 + 一堆 Job」更容易审计**——agent 的长期配置变更同样需要显式版本号与收敛状态。

对 agent 工程的直接价值有五条：**其一，「配置变更先持久化再生效」**——agent 的策略更新要有事件日志；**其二，「提交点单调」**——多来源的状态更新不能倒退；**其三，「操作前检查领导者身份」**——多实例 agent 要避免陈旧实例接受任务；**其四，「目标状态与实际状态分离」**——Supervision 模式适合 agent 的自愈与重平衡；**其五，「关键指标内置」**——写、提交、拒绝量都要有计数器。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `arangod/Agency/Agent.cpp` | `Agent / recvAppendEntriesRPC / sendAppendEntriesRPC` | RAFT 消息处理 |
| `arangod/Agency/State.cpp` | `logLeaderSingle / buildAppendEntriesPayload` | 配置日志与复制载荷 |
| `arangod/Agency/Store.cpp` | `Store` | 配置状态机 |
| `arangod/Agency/Constituent.cpp` | `Constituent` | 选主与领导者合法性 |
| `arangod/Agency/Supervision.cpp` | `Supervision` | 目标状态收敛 |

## 参考

- [ArangoDB 源码仓库](https://github.com/arangodb/arangodb)
- [ArangoDB 官方文档](https://docs.arangodb.com)
- [ArangoDB Agency 文档](https://docs.arangodb.com/stable/architecture/deployment-modes/active-failover/)
- [Raft 论文](https://raft.github.io/raft.pdf)

## 与主核 / AI 的关系

Agency 的 RAFT 配置日志与主核 `engine/db/` 的 catalog 对照。

**其一，配置一致性。** 主核 catalog 用显式 xid 注册对象，Agency 用 RAFT 日志与 VelocyPack 节点树。

**其二，提交语义。** 主核 `wal_group_durable` 一次提交，`_commitIndex` 由 min/max 夹逼推进。

**其三，事务边界。** 主核 xid 显式传参，Agency 的 clientId 与 term 记录在日志条目里。

**其四，收敛。** 主核无对应层，Supervision 把目标状态收敛到节点。

**其五，指标。** 主核有 lockstat，Agency 内置 append/commit/compaction 直方图。

**对 agent 的启示：** 配置变更要先持久化再生效，提交点单调，操作前检查领导者身份，并把目标状态与实际状态分离。
