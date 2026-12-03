---
project: nebula
feature: raft-replication
title: Raft 副本组与日志复制
page_type: feature
schema_version: 1
refs:
  - path: src/kvstore/raftex/RaftPart.cpp
    symbols: [RaftPart, appendLogAsync, appendLogsInternal, processAppendLogResponses, needToStartElection, leaderElection, updateQuorum]
  - path: src/kvstore/raftex/Host.cpp
    symbols: [Host, canAppendLog, sendAppendLogRequest, askForVote, sendHeartbeatRequest]
  - path: src/kvstore/Part.cpp
    symbols: [Part, asyncAppendBatch, asyncMultiPut, commitLogs, onElected]
  - path: src/interface/raftex.thrift
    symbols: [AppendLogRequest, AppendLogResponse, AskForVoteRequest, HeartbeatRequest]
---

## 一句话职责

以分区为单位维护 Raft 副本组，完成 Leader 选举、日志批处理复制与多数派提交，并把已提交日志应用到本地 KV 状态机。

## 机制是什么

**NebulaGraph 用 Raft 而非 Paxos 做副本复制**。`src/kvstore/raftex/` 是独立的 Raft 实现：`RaftPart` 代表一个分区的 Raft 状态机，`Host` 代表一个远端副本的客户端，`RaftexService` 是接收 AppendLog / Vote / Heartbeat 的 thrift 服务，`RaftLogIterator` 与 `SnapshotManager` 负责日志与快照。`src/interface/raftex.thrift` 定义 `AppendLogRequest` / `AppendLogResponse` / `AskForVoteRequest` / `HeartbeatRequest` 等消息。**每个 storage 分区是一条独立的 Raft 日志流**，分区之间不共享顺序。

**`Part` 同时是 Raft 参与者与 KV 分区**。`src/kvstore/Part.cpp` 中 `Part` 继承 `RaftPart`，构造函数传入 clusterId、spaceId、partId、walPath、engine 与 vIdLen。它把上层 KV 操作（`asyncPut`、`asyncMultiPut`、`asyncAppendBatch`、`asyncRemove`）包装成 Raft 日志；`commitLogs` 在日志提交后应用到 KV 引擎；`onElected` / `onLostLeadership` 处理角色变化。**「复制单元 = 分片单元」让故障切换简单：一个分区换 Leader，不影响其它分区**。

**日志批处理有精细的合并语义**。`src/kvstore/raftex/RaftPart.cpp` 文件头注释定义 `MergeAbleCode` 枚举：`NO_MERGE`、`MERGE_NEXT`、`MERGE_PREV`、`MERGE_BOTH`，并说明「普通日志与心跳总是 MERGE_BOTH，Command 总是 MERGE_PREV，ATOMIC_OP 根据是否读了写集合中的 key 决定 MERGE_NEXT 或 MERGE_BOTH」。`max_batch_size` 默认 256 条日志一批。`AppendLogsIterator` 在持锁状态下遍历日志缓存，把可合并的日志打包成一个 AppendLogRequest——**这是吞吐优化：把数百次 KV 写合成一次 RPC**。

**选举与心跳是独立路径**。`raft_heartbeat_interval_secs` 默认 5 秒；`needToStartElection` 判断选举超时，`prepareElectionRequest` 构造投票请求，`leaderElection` 发起选举，`processAskForVoteRequest` 处理收到的投票请求，`processElectionResponses` / `handleElectionResponses` 统计票数。`Host::askForVote` 发送投票 RPC，`Host::sendHeartbeatRequest` 发送心跳。`updateQuorum` 根据当前成员数更新多数派阈值。**选主、复制、快照三条路径在 `RaftPart` 内并存**。

**成员变更有专门协议**。`addPeer` / `removePeer` / `addLearner` / `addListenerPeer` / `removeListenerPeer` 配合 `preProcessTransLeader` / `commitTransLeader`、`preProcessRemovePeer` / `commitRemovePeer`，用两阶段方式变更成员组。`canAppendLogs` 在成员变更期间暂停日志追加，避免配置切换期出现分裂。**成员变更是分布式系统最容易出错的路径，代码用 prepare/commit 两段式表达**。

## 怎么实现的

**写请求到复制的流程**：`Part::asyncAppendBatch(batch)` → `RaftPart::appendLogAsync` → `appendLogsInternal` 写 `FileBasedWal` → 通过各 `Host::sendAppendLogRequest` 并发复制到副本 → `processAppendLogResponses` 收集 ACK → 达到 `updateQuorum` 计算的多数派后提交 → `Part::commitLogs` 应用到 RocksDB。**只有多数派确认的日志才会影响状态机**。

**`Host` 是每副本一个的管道**。`src/kvstore/raftex/Host.cpp` 定义 `max_outstanding_requests` 默认 1024、`raft_rpc_timeout_ms` 默认 1000、`max_appendlog_batch_size`，用 `SharedPromise<AppendLogResponse>` 与 `cachingPromise_` 聚合多个请求。`canAppendLog` / `canSendHBOrVote` 控制发送节奏，`sendSnapshot` 用于落后副本追赶。**每个副本独立流水线，避免慢副本阻塞其它副本**。

**Leader 切换的处理**：`onElected` 标记分区可写，`onLostLeadership` 停止写入，`registerOnLeaderReady` / `registerOnLeaderLost` 让上层注册回调。storage 侧 `BaseProcessor::handleLeaderChanged` 把 `E_LEADER_CHANGED` 与新 Leader 地址返回 graphd，客户端重试。

**快照与清理**：`needToCleanupSnapshot` / `cleanupSnapshot` 管理快照，`raft_snapshot_timeout` 默认 300 秒，`needToCleanWal` 配合 WAL TTL 清理已提交日志。落后副本若需要的日志已被清理，Leader 改发快照。**日志复制与快照复制是互补的两条追赶路径**。

## 关键取舍

**源码事实：** `src/kvstore/raftex/RaftPart.cpp` 定义 `raft_heartbeat_interval_secs=5`、`raft_snapshot_timeout=300`、`max_batch_size=256`、`trace_raft=false`，注释详细描述 `MergeAbleCode` 的四种合并语义；`Host.cpp` 定义 `max_outstanding_requests=1024`、`raft_rpc_timeout_ms=1000`；`RaftPart` 有 `appendLogAsync`、`appendLogsInternal`、`processAppendLogResponses`、`needToStartElection`、`leaderElection`、`updateQuorum`；`Part.cpp` 有 `asyncAppendBatch`、`commitLogs`、`onElected`。

**架构推论：** 「每分区独立 Raft 组」让负载分散到多组 Leader，避免单点瓶颈；代价是跨分区事务无法获得单一顺序。

**架构推论：** 「日志合并批处理」用合并状态机把吞吐提上去，但正确性依赖 `MergeAbleCode` 的正确标注——**性能优化一旦侵入语义，就必须有详尽注释与测试**。

**架构推论：** 「成员变更两阶段」用 prepare/commit 防止配置分裂，是共识实现的必备复杂度。

**架构推论：** 「快照兜底落后副本」说明日志保留期有限，恢复路径必须双轨。

**而有一处主核明显更强：** 主核 `engine/db/` 的 WAL 与 MVCC 在同一进程内提交，事务原子性由本地锁与 xid 保证；NebulaGraph 的写要跨网络达成多数派，`E_LEADER_CHANGED` 与重试是常态而非异常。对 agent 工程而言，**「共识边界内的操作」与「跨边界的操作」要用不同的错误模型对待**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/kvstore/raftex/RaftPart.cpp` | `RaftPart` / `appendLogAsync` | 分区 Raft 状态机与日志追加 |
| `src/kvstore/raftex/RaftPart.cpp` | `processAppendLogResponses` / `updateQuorum` | ACK 汇总与多数派判定 |
| `src/kvstore/raftex/Host.cpp` | `Host` / `sendAppendLogRequest` | 每副本复制管道 |
| `src/kvstore/Part.cpp` | `Part` / `commitLogs` / `onElected` | KV 分区与 Raft 状态机结合 |
| `src/interface/raftex.thrift` | `AppendLogRequest` / `AskForVoteRequest` | Raft RPC 消息 |

## 参考

- [NebulaGraph 官方仓库](https://github.com/vesoft-inc/nebula)
- [Raft 论文](https://raft.github.io/raft.pdf)
- [NebulaGraph Raft 实现源码](https://github.com/vesoft-inc/nebula/tree/master/src/kvstore/raftex)

## 与主核 / AI 的关系

主核 `engine/db/` 用本地 WAL 与 MVCC 保证单进程事务；NebulaGraph 用 Raft 把一致性扩展到多节点。

**第一，分片即共识边界。** `Part` 同时是分片与 Raft 组；agent 把上下文分片给多个 worker 时，也要明确每个分片的提交边界。

**第二，批处理要保留语义标记。** `MergeAbleCode` 告诉系统哪些日志可合并；agent 合并多个工具调用时必须知道哪些步骤有副作用、不能随意批处理。

**第三，Leader 变更是常态。** `E_LEADER_CHANGED` 要求调用方重试；agent 调用外部工具时也应把「目标已迁移」设计成可恢复错误，而非失败。

**第四，追赶要有双路径。** 日志复制 + 快照对应 agent 的「增量更新 + 全量重建」，两者缺一不可。

**第五，主核的一致性成本更低。** 主核同进程内提交无需网络共识；agent 架构决定是否引入多副本时，也要先衡量是否真的需要跨节点一致性。
