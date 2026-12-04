---
project: opensearch
feature: cluster-state-and-election
title: 带 term 的选主与两阶段状态发布
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/opensearch/cluster/coordination/Coordinator.java
    symbols: [Coordinator, startElection, becomeLeader, becomeCandidate, becomeFollower, localNodeMayWinElection]
  - path: server/src/main/java/org/opensearch/cluster/coordination/CoordinationState.java
    symbols: [CoordinationState, handleStartJoin, handlePublishRequest, handlePublishResponse, isPublishQuorum]
  - path: server/src/main/java/org/opensearch/cluster/coordination/Publication.java
    symbols: [Publication, isPublishQuorum, sendApplyCommit]
  - path: server/src/main/java/org/opensearch/cluster/coordination/PreVoteCollector.java
    symbols: [PreVoteCollector]
  - path: server/src/main/java/org/opensearch/cluster/coordination/JoinHelper.java
    symbols: [JoinHelper, sendStartJoinRequest]
  - path: server/src/main/java/org/opensearch/cluster/coordination/ElectionStrategy.java
    symbols: [ElectionStrategy, isElectionQuorum]
  - path: server/src/main/java/org/opensearch/cluster/service/ClusterApplierService.java
    symbols: [ClusterApplierService, setInitialState, runTask, addListener]
  - path: server/src/main/java/org/opensearch/cluster/service/ClusterManagerService.java
    symbols: [ClusterManagerService, submitStateUpdateTask, calculateTaskOutputs]
  - path: server/src/main/java/org/opensearch/cluster/coordination/CoordinationMetadata.java
    symbols: [CoordinationMetadata, lastCommittedConfiguration, getLastAcceptedConfiguration]
  - path: server/src/main/java/org/opensearch/cluster/coordination/Reconfigurator.java
    symbols: [Reconfigurator]
---
## 一句话职责

用带 term 的多数派协议选出一个 cluster-manager，再把每次状态更新走「先发布、后提交」两阶段广播出去，并保证任何时刻最多一个 term 的 leader 在写。

## 机制是什么

**OpenSearch 的选主是 Raft 思路的工程化版本，不是 Paxos。** `Coordinator` 里三个模式：`CANDIDATE` / `LEADER` / `FOLLOWER`，`mode` 是唯一状态变量，所有转移都在 `synchronized (mutex)` 里。`term` 单调递增，存在 `CoordinationState` 里并持久化。

**选举走「先预投、再真投」两段。** `PreVoteCollector` 的注释一句话：「Collects information prior to a promotion vote」，action 名 `internal:cluster/request_pre_vote`。预投的目的是「先确认自己有可能赢再抬 term」——否则一个落后节点反复抬 term 会让集群一直无法收敛。`startElection()` 里第一步就是 `localNodeMayWinElection(getLastAcceptedState())` 的短路。

**投的是 `StartJoinRequest`，一份请求同时表达「请把 term 抬到 N」与「我参选」。** `startElection` 构造 `new StartJoinRequest(getLocalNode(), Math.max(getCurrentTerm(), maxTermSeen) + 1)` 然后对每个发现节点 `joinHelper.sendStartJoinRequest`。收方 `CoordinationState.handleStartJoin` 的第一条就是「term 不比我大就拒绝」，然后本地落 `setCurrentTerm`、重置 `lastPublishedVersion` / `lastPublishedConfiguration` / `electionWon` / `joinVotes` / `publishVotes`，返回一个 `Join`。

**发布是两阶段：publish → apply-commit。** `Publication` 的字段只有三类：`publishRequest`（要发什么）、`publicationTargets`（发给谁）、`applyCommitRequest`（`Optional`，一旦非空就表示已提交）。`start(faultyNodes)` 先处理已知坏节点、再 `onPossibleCommitFailure()` 判一次「剩下的还能凑够 quorum 吗」，然后对每个 target `sendPublishRequest`。

**quorum 的判据分散在两层。** `CoordinationState.isPublishQuorum(VoteCollection)` 判「这些票够不够多数」，`ElectionStrategy.isElectionQuorum(...)` 判「这次选举的票够不够」（可被子类改成「带权」或「考虑节点健康」的策略）。`Publication.isPublishQuorum` 是抽象方法，由 `Coordinator` 的内部实现桥到 `CoordinationState`。

**状态更新只有一条入口：`ClusterManagerService.submitStateUpdateTask`。** 它把任务入队、按 executor 批量执行 `calculateTaskOutputs`、再交给 `ClusterStatePublisher`（实际就是 `Coordinator.publish`）。回执路径独立：`ClusterApplierService` 在**每个节点**上把收到的状态应用给本地 listener。

**两套 service 分工明确，且类名已从 upstream 的 `MasterService` 改成 `ClusterManagerService`。** `ClusterManagerService` 只在 leader 上跑（算状态），`ClusterApplierService` 在每个节点上跑（用状态）。

## 怎么实现的

`Coordinator.startElection` 有个不显眼但关键的前置：`if (mode == Mode.CANDIDATE)`。注释解释了为什么必须再查一次：「The preVoteCollector is only active while we are candidate, but it does not call this method with synchronisation」，也就是预投回调不带锁。

`updateMaxTermSeen` 处理「听到更大的 term」：`maxTermSeen = Math.max(maxTermSeen, term)`，若自己还是 leader 且 `maxTermSeen > currentTerm`，则**先看有没有在飞的发布**——有就只记日志、等发布收尾再抬（注释：「doing so would cancel the publication」），没有就 `ensureTermAtLeast` + `startElection`。

`becomeLeader` 的收尾清单能看出「成为 leader 要归还哪些资源」：`mode = Mode.LEADER`、`joinAccumulator.close` 并换成 `LeaderJoinAccumulator`、`peerFinder.deactivate`、`clusterFormationFailureHelper.stop()`、`closePrevoting()`、`preVoteCollector.update(getPreVoteResponse(), getLocalNode())`、断言 `leaderChecker.leader() == null`、`followersChecker.updateFastResponseState`。`becomeFollower` 对称，多一步 `cancelActivePublication("become follower: " + method)` —— **掉成 follower 必须取消在飞发布**，否则会出现「已经不是 leader 了还在推状态」。

`nodeMayWinElection` 的三条或条件值得单独说：在 last-committed 配置里、在 last-accepted 配置里、或不在 `votingConfigExclusions` 里，任一满足即可参选。这是为了让「刚被加进集群但还没被提交进配置」的节点也能参选。

`Publication.onPossibleCommitFailure` 是这套协议最漂亮的一段：把所有「还有可能提交」的 target 收成 `VoteCollection`，如果它们凑不成 quorum，就立刻把所有还活着的 target 标失败并 `onPossibleCompletion()`。注释：「non-failed nodes {} do not form a quorum, so {} cannot succeed」。这让「注定失败」的发布立刻收敛，而不是等每个 target 超时。

`CoordinationState.handleStartJoin` 维护 `lastPublishedConfiguration = getLastAcceptedConfiguration()`，并把 `lastPublishedVersion` 归零。这两个字段在发布阶段判 quorum 时被读，归零意味着「新 term 里还没有任何发布」。

`ClusterManagerService.submitStateUpdateTask` 有两个重载：单任务的（不批量）与带 `ClusterStateTaskExecutor` 的（同 executor 的任务会合成一批）。批量的意义在于「多个更新合成一次发布」，`calculateTaskOutputs` 里负责跑 executor 并收集 `TaskResult`，`patchVersions` / `incrementVersion` 负责给路由表与元数据各自 +1。

`ClusterApplierService` 的对偶是按优先级分三段注册的 applier（`highPriorityStateAppliers` / `normalPriorityStateAppliers` / `lowPriorityStateAppliers`，`callClusterStateAppliers` 依次跑完再通知 listener），`setInitialState` 在 `lifecycle.started()` 之后调用会抛 `IllegalStateException`，并用 `assert state.get() == null` 保证只设一次。`runTask` / `updateClusterState` 把应用动作投到 `clusterApplierService` 自己的单线程 executor 上，保证「状态按版本顺序应用」。

## 关键取舍

**源码事实：** `Coordinator.startElection` 的 `Math.max(getCurrentTerm(), maxTermSeen) + 1`；`updateMaxTermSeen` 里「if there is a publication in flight then doing so would cancel the publication, so don't do that」；`becomeFollower` 的 `cancelActivePublication`；`nodeMayWinElection` 的三条或条件；`PreVoteCollector.REQUEST_PRE_VOTE_ACTION_NAME = "internal:cluster/request_pre_vote"` 与类注释「Collects information prior to a promotion vote」；`Publication.onPossibleCommitFailure` 的「non-failed nodes do not form a quorum」；`handleStartJoin` 的「term provided is not greater than current term」拒绝；类名是 `ClusterManagerService` 而不是 `MasterService`。

**架构推论：** 预投（pre-vote）是「避免无效抬 term」的唯一手段。没有它，一个网络分区里的落后节点会不断自增 term，回到集群后把健康的 leader 顶掉，然后自己又因为日志不全而无法提交 —— 集群在「选主—失败—再选主」之间循环。这个机制的成本是多一轮 RPC。

**架构推论：** 把「发布」与「提交」拆成两个 RPC，是因为两件事的失败语义不同：发布失败说明「有人没收到状态」，提交失败说明「状态已经写进多数派但没能确认」。前者可以直接重发，后者必须保证不出现「两个 leader 各自提交了不同状态」。`applyCommitRequest` 只发一次、且发完就不再变更，是这个不变量的实现。

**架构推论：** 「掉成 follower 就取消在飞发布」把「身份」与「权限」绑在一起：发布权来自 leader 身份，身份丢了就立刻停手，而不是让一个已经在飞的请求自然结束。这让「term 切换」成为一个硬边界。

**而有一处主核明显更强：** 主核 `engine/db/` 没有分布式选主问题，但它有等价物：`catalog_lock.c` 的元数据锁与 `txn` 层的事务边界，都是**单机内可判定**的临界区，出错时能靠 `db_recover.c` 重放回一致状态。OpenSearch 的选主与发布是**跨机、靠时间与消息顺序**保证的，正确性依赖「term 单调 + quorum 不相交」这类证明而非可执行检查。一旦出现时钟漂移或分区，只能靠日志与 `_cluster/state` 反推，没有「重放到一致」的兜底路径。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `cluster/coordination/Coordinator.java` | `startElection` | 预投后的正式参选 |
| `cluster/coordination/Coordinator.java` | `becomeLeader` / `becomeFollower` | 身份切换的资源归还清单 |
| `cluster/coordination/CoordinationState.java` | `handleStartJoin` | 抬 term 并重置发布状态 |
| `cluster/coordination/CoordinationState.java` | `isPublishQuorum` | 发布阶段的多数派判据 |
| `cluster/coordination/Publication.java` | `onPossibleCommitFailure` | 注定失败的发布立刻收敛 |
| `cluster/coordination/PreVoteCollector.java` | `PreVoteCollector` | 预投（避免无效抬 term） |
| `cluster/coordination/ElectionStrategy.java` | `isElectionQuorum` | 可替换的选举 quorum 策略 |
| `cluster/service/ClusterManagerService.java` | `submitStateUpdateTask` | 状态更新的唯一入口 |
| `cluster/service/ClusterApplierService.java` | `runTask` | 每节点按序应用状态 |
| `cluster/coordination/CoordinationMetadata.java` | `lastCommittedConfiguration` | 投票配置的两个版本 |

## 参考

- [OpenSearch 官方文档：Cluster manager 与投票配置](https://docs.opensearch.org/latest/tuning-your-cluster/cluster/)
- [OpenSearch 官方文档：Cluster state 相关的 cluster 设置](https://docs.opensearch.org/latest/api-reference/cluster-api/cluster-settings/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)
- [Raft 论文（选主与日志复制的原始设计）](https://raft.github.io/raft.pdf)

## 与主核 / AI 的关系

对照主核 `engine/db/`：主核的并发控制是「显式锁 + 事务 + WAL 顺序」，所有临界区都在一个进程内，出错可以重放；OpenSearch 的并发控制是「term + quorum + 两阶段发布」，正确性靠协议而不是锁。主核的 catalog 变更是一条 WAL 记录，OpenSearch 的元数据变更是「一次发布 + 每节点各自 apply」。主核的 `catalog_lock.c` 与 `txn` 只服务单机，OpenSearch 必须处理「两个 leader 同时认为自己在任」。

对 agent 工程的启示：其一，**先证伪再行动**（pre-vote 的教训：任何「提升自己地位」的动作前，先花一轮确认自己有可能成功，否则反复失败会拖垮整个系统）；其二，**把「注定失败」尽早收敛**（`onPossibleCommitFailure` 在不构成 quorum 时立刻全员失败，而不是等超时，agent 做批量任务时同理）；其三，**身份变化要立刻切断在飞动作**（`becomeFollower` 的 `cancelActivePublication`，比让请求自然结束更安全）；其四，**入口唯一化**（`submitStateUpdateTask` 是唯一状态写入口，agent 排查「谁改了配置」时只需盯一个函数）；其五，**不可判定系统要留可读证据**（分布式协议无法「重放到一致」，所以日志与 state API 必须能回答「当时谁是 leader、term 多少」，这是 agent 自主诊断的前提）。
