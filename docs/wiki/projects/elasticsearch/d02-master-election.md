---
project: elasticsearch
feature: master-election
title: 主节点选举与状态持久化
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/elasticsearch/cluster/coordination/Coordinator.java
    symbols: [startElection, becomeLeader, joinLeaderInTerm, getPreVoteResponse]
  - path: server/src/main/java/org/elasticsearch/cluster/coordination/PreVoteCollector.java
    symbols: [PreVoteCollector, start, update]
  - path: server/src/main/java/org/elasticsearch/cluster/coordination/ElectionStrategy.java
    symbols: [ElectionStrategy]
  - path: server/src/main/java/org/elasticsearch/gateway/GatewayMetaState.java
    symbols: [GatewayMetaState]
  - path: server/src/main/java/org/elasticsearch/gateway/MetaStateService.java
    symbols: [MetaStateService]
  - path: server/src/main/java/org/elasticsearch/gateway/PersistedClusterStateService.java
    symbols: [PersistedClusterStateService]
  - path: server/src/main/java/org/elasticsearch/cluster/metadata/Metadata.java
    symbols: [Metadata]
---
## 一句话职责

`Coordinator` 用「预备投票 → term 递增 → 收集 Join → 成为 leader」这条链选主，`GatewayMetaState` 与 `PersistedClusterStateService` 负责把最后一版接受的状态落到磁盘、重启后加载回来。

## 机制是什么

选举不是「大家一起投票」那么简单，它分了两轮：**pre-vote 与 vote**。

`PreVoteCollector` 的存在就是为了第一轮。它是个抽象类，状态只有一个 `volatile Tuple<DiscoveryNode, PreVoteResponse> state`，注释写「DiscoveryNode component is null if there is currently no known leader」。`update(preVoteResponse, leader)` 无条件覆盖，`start(clusterState, broadcastNodes)` 是抽象的——具体实现负责把 `PreVoteRequest` 广播出去并收集响应。

为什么要多这一轮？看 `getPreVoteResponse` 就明白：

```java
return new PreVoteResponse(
    getCurrentTerm(),
    coordinationState.get().getLastAcceptedTerm(),
    coordinationState.get().getLastAcceptedState().version()
);
```

它返回三个数：当前 term、最后接受的 term、最后接受状态的版本。**pre-vote 探的是「我如果参选，会不会赢」，而不是真的把 term 抬高**。如果发现别人的 term 或状态比自己新，就放弃，不去搅局。这避免了「一个落后的节点反复发起选举、每次把 term 抬高、把健康的 leader 赶下台」这种经典故障。

真正的 term 选择是 `getTermForNewElection()`：`Math.max(getCurrentTerm(), maxTermSeen) + 1`。**在「我见过的最大 term」与「我当前的 term」中取大者再加一**，`maxTermSeen` 的存在说明本节点可能还没正式接受过别人的 term，但已经在消息里见过。

`startElection` 的第一道门是资格：`localNodeMayWinElection(getLastAcceptedState(), electionStrategy)` 返回的 `NodeEligibility` 若 `mayWin() == false`，直接 return，注释写「skip election as local node may not win it」并把 `nodeEligibility.reason()` 记进 trace 日志。资格判定由 `ElectionStrategy` 负责，它的类注释说「Allows plugging in a custom election strategy, restricting the notion of an election quorum」，并提供一个 `DEFAULT_INSTANCE` 作为默认实现。

`joinLeaderInTerm(startJoinRequest)` 是「跟随某个候选者」的入口：`coordinationState.get().handleStartJoin(startJoinRequest)` 产出一个 `Join`，`lastJoin = Optional.of(join)` 记下来，`peerFinder.setCurrentTerm(getCurrentTerm())` 让发现层知道当前任期，然后若自己不是 candidate 就 `becomeCandidate("joinLeaderInTerm")`。注意最后那个字符串——**模式切换总是带着理由**，日志里因此能看到「为什么我变成了候选者」。

`becomeLeader` 被一堆前置断言围住：`assert Thread.holdsLock(mutex)`、`assert mode == Mode.CANDIDATE`、`assert getLocalNode().isMasterNode()`。真正切换只做几件事：`mode = Mode.LEADER`、换 `joinAccumulator`、`lastKnownLeader = Optional.of(getLocalNode())`、`peerFinder.deactivate(getLocalNode())`、`clusterFormationFailureHelper.stop()`、`closePrevotingRound()`、`preVoteCollector.update(getPreVoteResponse(), getLocalNode())`，然后启动 `leaderHeartbeatService` 用心跳维持任期。

持久化侧。`GatewayMetaState` 的类注释有一句关键的免责声明：「Note that the state being loaded when constructing the instance of this class is not necessarily the state that will be used as `ClusterState#metadata()` because it might be stale or incomplete. Master-eligible nodes must perform an election to find a complete and non-stale state, and master-ineligible nodes receive the real cluster state from the elected master after joining the cluster.」——**磁盘上的状态只是「可能有用」，只有选举产出的才是权威**。

`STALE_STATE_CONFIG_NODE_ID = "STALE_STATE_CONFIG"` 这个常量把这个思想推到了极端。注释写：「Fake node ID for a voting configuration written by a master-ineligible data node to indicate that its on-disk state is potentially stale (since it is written asynchronously after application, rather than before acceptance). This node ID means that if the node is restarted as a master-eligible node then it does not win any elections until it has received a fresh cluster state.」——**一个伪造的节点 id 塞进投票配置里，让这台机器重启后永远不可能靠本地状态赢选举**。这是「用不可能满足的 quorum 表达不信任」的绝妙写法。

`PersistedClusterStateService` 的类注释描述了落盘载体：「Stores cluster metadata in a bare Lucene index (per data path) split across a number of documents. This is used by master-eligible nodes to record the last-accepted cluster state during publication. The metadata is written incrementally where possible, leaving alone any documents that have not changed.」然后给出一张字段表：`type`（`global` / `index` / `mapping`）、`ID`、`data`（SMILE 格式的二进制）、`page`、`last_page`。

注意「written incrementally where possible, leaving alone any documents that have not changed」——**用 Lucene 索引当 KV 存储**，好处是天然支持「只改变化的那部分」，坏处是要维护一个索引。提交上的 user data 也有表格：`current_term`、`last_accepted_version`、`node_id`、`node_version`、`cluster_uuid`、`cluster_uuid_committed`，注释补一句「the last-accepted term is recorded in Metadata → CoordinationMetadata so does not need repeating here」——**同一份事实只存一处**。

## 怎么实现的

状态机只有三态，`Coordinator.Mode` 枚举就是 `CANDIDATE`、`LEADER`、`FOLLOWER`——**没有单独的「pre-voting」状态**，pre-vote 是 `CANDIDATE` 态内部的一轮子流程。切换入口都带理由字符串，比如 `becomeCandidate("joinLeaderInTerm")`、`becomeCandidate("publication context creation")`、`becomeCandidate("leaderHeartbeatService")`——**每个切换点都记一笔「因为什么」**，于是 `_cluster/state` 出问题时的日志能连成一条线。

`startElection` 的执行体很短：

```java
final var nodeEligibility = localNodeMayWinElection(getLastAcceptedState(), electionStrategy);
if (nodeEligibility.mayWin() == false) { ... return; }
final var electionTerm = getTermForNewElection();
broadcastStartJoinRequest(getLocalNode(), electionTerm, getDiscoveredNodes());
```

它只在 `mode == Mode.CANDIDATE` 时动作，注释说明原因是 preVoteCollector 调用它时不持锁。广播 `StartJoinRequest` 之后，收到请求的节点走 `handleStartJoin`：校验 `startJoinRequest.getTerm() <= getCurrentTerm()` 就拒（`CoordinationStateRejectedException("incoming term ... not greater than current term ...")`），否则把 `persistedState.setCurrentTerm(...)`、清空 `joinVotes` / `publishVotes`、`electionWon = false`、`lastPublishedVersion = 0`，返回一个 `Join` 携带自己最后接受的 term 与 version。**每个节点在投票时都会把自己的「知识水位」报出来**，这既是投票也是状态交换。

收集到 quorum 的 `Join` 后 `becomeLeader()` 执行。它启用 `leaderHeartbeatService` 并注册一个回调：`newTerm > leaderTerm` 就把 `updateMaxTermSeen(newTerm)`，失败则 `becomeCandidate`。后者注释写「TODO tests for heartbeat failures」——**已知的测试缺口被留在代码里而不是藏起来**。

随后是 `publish` 的两阶段（详见集群状态那一页）。`handleApplyCommit` 是 commit 阶段在本节点的落地；`CoordinationState.handleCommit` 只做 `persistedState.markLastAcceptedStateAsCommitted()`，因为 accept 阶段已经把状态写过了。

持久化路径。`GatewayMetaState.start(...)` 是唯一的初始化入口，用 `SetOnce<PersistedState>` 收口并 `assert persistedState.get() == null : "should only start once, but already have ..."`。它把 `settings`、`transportService`、`clusterService`、`metaStateService`、`indexMetadataVerifier`、`metadataUpgrader`、`persistedClusterStateService`、`clusterCoordinationPlugins`、`compatibilityVersions` 全传进去，由 `createPersistedState` 决定用哪种实现：主节点用 `PersistedClusterStateService`，非主节点甚至可以走 `InMemoryPersistedState`（`import` 列表里有这个类）。

`PersistedClusterStateService` 落盘的粒度是**文档级**：`global` 一条、每个索引的 `index` 与 `mapping` 各一条，大文档按 `page` / `last_page` 切页。类注释的字段表把三者对齐得很清楚，值一律是 SMILE 格式的二进制。选择裸 Lucene 索引的代价被注释承认了——它需要维护一个真正的索引、需要 commit；收益是「written incrementally where possible, leaving alone any documents that have not changed」，即**改一个索引的设置不会重写整个集群状态**。

`MetaStateService` 是更老的一代实现（按 `nodes/<n>/indices/...` 目录结构写文件），保留着为了读旧格式；两条路径在同一份注释里被区分：新的走 `PersistedClusterStateService`，旧的走 `MetaStateService` 与 `MetadataStateFormat`。`GatewayMetaState` 的 `import` 同时引了 `IndexMetadataVerifier` 与 `MetadataUpgrader`，说明**加载期还要做版本校验与升级**，而不是读出来直接用。

`ElectionStrategy` 把 quorum 的定义做成可插拔：`isElectionQuorum` 与 `isPublishQuorum` 分开，`satisfiesAdditionalQuorumConstraints(localNode, localCurrentTerm, localAcceptedTerm, localAcceptedVersion, ...)` 是扩展点，`beforeCommit` 是提交前钩子，`isInvalidReconfiguration(...)` 用来挡住「配置变更还没结束就再改一次」。`DEFAULT_INSTANCE` 是一个匿名子类，把额外约束实现成「没有额外约束」。

## 关键取舍

**源码事实：** `PreVoteCollector` 的状态是 `volatile Tuple<DiscoveryNode, PreVoteResponse> state`，注释写「DiscoveryNode component is null if there is currently no known leader」；`getPreVoteResponse()` 返回 `new PreVoteResponse(getCurrentTerm(), coordinationState.get().getLastAcceptedTerm(), coordinationState.get().getLastAcceptedState().version())`。`getTermForNewElection()` 是 `Math.max(getCurrentTerm(), maxTermSeen) + 1`。`startElection` 在 `nodeEligibility.mayWin() == false` 时直接 return。`joinLeaderInTerm` 里 `becomeCandidate("joinLeaderInTerm")` 的注释写「updates followersChecker and preVoteCollector」。`becomeLeader` 有 `assert Thread.holdsLock(mutex)`、`assert mode == Mode.CANDIDATE`、`assert getLocalNode().isMasterNode()` 三条断言，并把心跳失败回调里的 TODO 留着。`Coordinator.Mode` 只有 `CANDIDATE`、`LEADER`、`FOLLOWER`。`GatewayMetaState.STALE_STATE_CONFIG_NODE_ID = "STALE_STATE_CONFIG"`，注释说明它让重启后的节点「does not win any elections until it has received a fresh cluster state」。`PersistedClusterStateService` 注释写「written incrementally where possible, leaving alone any documents that have not changed」。

**架构推论：** pre-vote 是「先问再动」。没有它，落后节点会反复抬高 term，把健康的 leader 赶下来，而自己又选不上——集群陷入无限选举。**试探性请求必须能失败而不留副作用**。

**架构推论：** `getTermForNewElection` 取 `max(currentTerm, maxTermSeen) + 1`，把「见过但未接受」的信息也算进来。**本地状态的权威性弱于观察到的外部事实**。

**架构推论：** `STALE_STATE_CONFIG` 是一个「用数据表达策略」的极端例子：不改任何代码路径，只在投票配置里塞一个不可能存在的节点 id，就让这台机器永远凑不齐选举 quorum。

**架构推论：** 用 Lucene 索引存集群状态，是把「增量写」的复杂度转嫁给已有的索引层。**能借现成的写放大控制就不自己造**，代价是必须维护一条 Lucene 的写入路径。

**而有一处主核明显更强：** 主核的 checkpoint 是显式的 `db_ckpt` 控制流（`src/db_ckpt.c`）加 WAL 记录，恢复时能精确知道「从哪条 LSN 开始重放、哪些页是脏的」。Elasticsearch 的持久化只有「last accepted state」一个快照点，中间过程不落盘——**它有快照，主核有账本**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/cluster/coordination/Coordinator.java` | `startElection` | 资格判定后广播 StartJoinRequest |
| `server/src/main/java/org/elasticsearch/cluster/coordination/Coordinator.java` | `joinLeaderInTerm` / `getPreVoteResponse` | 跟随候选者与 pre-vote 应答内容 |
| `server/src/main/java/org/elasticsearch/cluster/coordination/Coordinator.java` | `becomeLeader` | 三态切换、心跳启动与 prevote 更新 |
| `server/src/main/java/org/elasticsearch/cluster/coordination/PreVoteCollector.java` | `PreVoteCollector` / `start` / `update` | 预备投票的状态与广播入口 |
| `server/src/main/java/org/elasticsearch/cluster/coordination/ElectionStrategy.java` | `ElectionStrategy` | quorum 定义的可插拔实现 |
| `server/src/main/java/org/elasticsearch/gateway/GatewayMetaState.java` | `GatewayMetaState` | 启动期加载/升级元数据 |
| `server/src/main/java/org/elasticsearch/gateway/MetaStateService.java` | `MetaStateService` | 旧格式元数据读写 |
| `server/src/main/java/org/elasticsearch/gateway/PersistedClusterStateService.java` | `PersistedClusterStateService` | 裸 Lucene 索引形式的增量持久化 |
| `server/src/main/java/org/elasticsearch/cluster/metadata/Metadata.java` | `Metadata` | 真正落盘的那部分集群状态 |

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)
- [集群协调与选主](https://www.elastic.co/guide/en/elasticsearch/reference/current/modules-discovery.html)
- [投票配置与主节点选举设置](https://www.elastic.co/guide/en/elasticsearch/reference/current/modules-discovery-voting.html)
- [ZenWithTerms 形式化模型](https://github.com/elastic/elasticsearch-formal-models)

## 与主核 / AI 的关系

主核 `engine/db/` 是单进程内核对，没有选主问题；它的对应物是「检查点与恢复点」——`src/db_ckpt.c` 决定从哪开始、`src/wal/recovery.c` 负责重放。Elasticsearch 的选主是一套独立的多节点共识协议。

**其一，试探要无副作用。** pre-vote 只问不承诺，失败了不留痕迹。**agent 的重试与探测应当先发「只读探针」**，别一上来就改状态。

**其二，本地状态的权威性要低于观察到的外部事实。** `maxTermSeen` 参与 term 计算。**agent 的本地缓存不该盖过刚观测到的远端事实**。

**其三，用数据表达不信任。** `STALE_STATE_CONFIG` 不改代码路径，只在配置里塞一个不可能节点。**agent 也可以用一个哨兵值表达「这份数据不许参与决策」**，比加一层 if 更稳。

**其四，增量写优于全量重写。** `PersistedClusterStateService` 只改变化的文档。**agent 的长期记忆应当按条目存储并增量更新**，一次改一条不该重写整库。

**而有一处主核明显更强：** 主核的恢复点由 checkpoint 与 WAL 双向校准，能回答「哪些改动还没落盘」；Elasticsearch 只有「最后接受状态」一个点，中间的选举过程、投票记录都不落盘。**agent 的关键决策过程要留过程日志，只留最终快照会丢掉可解释性**。
