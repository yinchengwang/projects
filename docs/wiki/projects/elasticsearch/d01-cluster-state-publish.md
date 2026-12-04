---
project: elasticsearch
feature: cluster-state-publish
title: 集群状态与两阶段发布
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/elasticsearch/cluster/ClusterState.java
    symbols: [ClusterState, stateUUID, supersedes, diff, routingTable]
  - path: server/src/main/java/org/elasticsearch/cluster/coordination/Coordinator.java
    symbols: [Coordinator, publish, getClusterFormationState, handleApplyCommit]
  - path: server/src/main/java/org/elasticsearch/cluster/coordination/CoordinationState.java
    symbols: [CoordinationState, handlePublishRequest, handleCommit, handleClientValue]
  - path: server/src/main/java/org/elasticsearch/cluster/service/MasterService.java
    symbols: [MasterService]
  - path: server/src/main/java/org/elasticsearch/cluster/ClusterStateTaskExecutor.java
    symbols: [ClusterStateTaskExecutor]
---
## 一句话职责

`ClusterState` 提供不可变、带 term 与 version 的集群快照，`MasterService` 把更新任务批量执行成新状态，`Coordinator` 再把它广播给所有节点、拿到 quorum 后才 commit。

## 机制是什么

`ClusterState` 的类注释把它的定位与生命周期讲完了：「Represents the state of the cluster, held in memory on all nodes in the cluster with updates coordinated by the elected master. Conceptually immutable, but in practice it has a few components like `RoutingNodes` which are pure functions of the immutable state but are expensive to compute so they are built on-demand if needed.」

**「概念上不可变、实际有按需计算的惰性组件」**是这份状态最重要的性质。它带来两个直接后果：一是任何更新都产出一个新对象，旧对象永远不会被原地修改；二是 `RoutingNodes` 这类派生结构要等真用的时候才建。

持久性的分工也写在注释里：「The `Metadata` portion is written to disk on each update so it persists across full-cluster restarts. The rest of this data is maintained only in-memory and resets back to its initial state on a full-cluster restart, but it is held on all nodes so it persists across master elections (and therefore is preserved in a rolling restart).」——**只有 Metadata 落盘，路由表只在内存里**，但因为每个节点都有一份，选举与滚动重启期间不丢。这条设计解释了为什么全集群重启后 `_cat/shards` 会短暂空白：路由表本来就不该从磁盘恢复。

版本语义有三件事：`term`、`version`、`stateUUID`。`supersedes(other)` 的实现把「新」定义得很严格：

```java
return this.nodes().getMasterNodeId() != null
    && this.nodes().getMasterNodeId().equals(other.nodes().getMasterNodeId())
    && this.version() > other.version();
```

要求同时满足：本地有主节点 id、两边的 masterNodeId 相同、版本号更大。**换了主就不存在「更新」关系**——这是 term 隔离在版本比较上的投影。

`diff` 是发布优化的地基：`return new ClusterStateDiff(previousState, this)`。发布时不传整份状态，只传差异；接收端用 `fromDiff` 重建。所以「一个状态是不是另一状态的后续」不仅靠版本号判，还能靠 diff 能否成立来验。

`Coordinator.publish` 的三道前置检查对应三件事：`mode != Mode.LEADER || getCurrentTerm() != ...getNewState().term()` 抛 `NotMasterException("node is no longer master for term ...")`；`currentPublication.isPresent()` 说明有发布在飞（注释「If there is another publication in progress then we are not the master node」）；`assertPreviousStateConsistency` 用序列化后比较确认旧状态就是当前 accepted 状态（注释交代「there is no equals on cluster state, so we just serialize it to XContent and compare Maps deserialized from the resulting JSON」）。

`CoordinationState` 的类注释点明它有形式化模型撑着：「The core class of the cluster state coordination algorithm, directly implementing the formal model」，链接指向 `elasticsearch-formal-models` 的 `ZenWithTerms.tla`。**核心算法有 TLA+ 模型并写在类注释里**，这在分布式系统里不是常态。

`MasterService` 是更新任务的唯一执行点。`ClusterStateTaskExecutor` 的接口注释给了三条关键约束：「Return `batchExecutionContext.initialState()` to avoid publishing any update」、「If this method throws an exception then the cluster state is unchanged and every task's `onFailure` method is called」、「A common implementation pattern is to iterate through the tasks, constructing a new and updated `ClusterState` for each one. This works ok but beware that constructing a whole new `ClusterState` can be somewhat expensive」。还有一条更细的警告贴在 no-op 快路径上：「this fast-path exposes APIs to the risk of stale reads in the vicinity of a master failover: a node N that handles such a no-op task batch does not verify with its peers that it's still the master」。**优化路径的代价被写在它自己的注释里**。

## 怎么实现的

更新的发起端在 `MasterService`。它维护一个**带优先级的任务队列**（`createTaskQueue` 出来的），主节点上的 `TransportMasterNodeAction` 把请求提交进去，批量取出执行。`ClusterState.execute` 的返回值决定「要不要发布」——返回 `batchExecutionContext.initialState()` 就是 no-op。注释还提醒了批处理规模：「there may sometimes be surprisingly many tasks to process in the batch. If it's possible to accumulate the effects of the tasks at a lower level then you should do that instead」。另外 `ClusterStateTaskExecutor` 有一个 `runOnlyOnMaster()` 默认返回 true，以及 `clusterStatePublished(newClusterState)` 回调，注释写明「this method is not invoked if the cluster state was not updated」并且「will be executed using system context」。

发起方拿到新状态后进 `Coordinator.publish`。它的执行顺序是：在 `mutex` 下校验身份与并发 → `publicationHandler.newPublicationContext(clusterStatePublicationEvent)` 建发布上下文（失败则 `becomeCandidate("publication context creation")` 并抛 `NotMasterException`，**建上下文失败就主动降级**）→ `coordinationState.get().handleClientValue(clusterState)` 拿到 `PublishRequest` → 构造 `CoordinatorPublication` 并 `publication.start(followersChecker.getFaultyNodes())`。最后一步把已知故障节点传进去，让发布逻辑别白等它们。

`handleClientValue` 是「能不能发」的全部判据，五条检查依次是：`electionWon == false` → 拒（「election not won」）；`lastPublishedVersion != getLastAcceptedVersion()` → 拒（「cannot start publishing next value before accepting previous one」，**上一版还没被接受就不许发下一版**）；`clusterState.term() != getCurrentTerm()` → 拒；`clusterState.version() <= lastPublishedVersion` → 拒；`electionStrategy.isInvalidReconfiguration(...)` → 拒；最后还要 `joinVotesHaveQuorumFor(clusterState.getLastAcceptedConfiguration())`。前四条是版本/任期单调性，后两条是配置变更的额外门槛。

接收端在 `CoordinationState.handlePublishRequest`，只做两件事：校验 term 与 version 都比当前新，然后 `persistedState.setLastAcceptedState(clusterState)`。注意它**只 accept 不 commit**——这是两阶段的核心。反例校验很清楚：term 不等抛 `CoordinationStateRejectedException("incoming term ... does not match current term ...")`，term 相同但 version 不大于抛「incoming version ... lower or equal to current version ...」。

第二阶段的入口是 `handleCommit(ApplyCommitRequest)`，它把三道门槛都收紧了：`applyCommit.getTerm() != getCurrentTerm()` 拒、`applyCommit.getTerm() != getLastAcceptedTerm()` 拒、`applyCommit.getVersion() != getLastAcceptedVersion()` 拒——注意第三道是**必须相等**而不是「不小于」。通过后只调一句 `persistedState.markLastAcceptedStateAsCommitted()`。所以两个阶段的差别是：**accept 是「我收下了」，commit 是「我知道大家都收下了」**，本地状态机在 accept 阶段就已经能读，但对外承诺要等 commit。

quorum 判定收敛在最内层：`isQuorum(VotingConfiguration configuration)` 就是 `configuration.hasQuorum(nodes.keySet())`，其中 `nodes` 是收到的投票者集合。`CoordinationState` 里另有 `isElectionQuorum` 与 `isPublishQuorum` 两个不同的开销版本——选举与发布对 quorum 的要求不同（发布必须覆盖 last-accepted 配置与 last-committed 配置的并集），这一点由 `ElectionStrategy` 的可插拔实现决定。

广播用的 `Publication` 与 `PublicationTransportHandler` 承担序列化与 diff 复用：对每个目标节点，若能找到上一次已发送的状态作为基准，就发 `diff`，否则发全量。接收端 `handleApplyCommit` 后等所有节点回 ack，主节点才 `sendApplyCommit` 进入 commit 阶段。

`Coordinator.getClusterFormationState` 是失败的可见面：它把 `settings`、`clusterFormationClusterStateView`、`peerFinder.getLastResolvedAddresses()`、已知节点列表、`peerFinder.getMastersOfPeers()`、`electionStrategy`、`nodeHealthService.getHealth()`、`joinHelper.getInFlightJoinStatuses()` 全部收集成一个 `ClusterFormationState`。注释里那句值得单列：「Uses a possibly outdated cluster state so that the health reporting is not blocked on the mutex」——**诊断输出宁可读到旧状态，也不肯阻塞主流程**。这条取舍直接决定了「集群起不来」时用户能不能及时拿到 `_cluster/health` 的解释。

## 关键取舍

**源码事实：** `ClusterState` 类注释写「Conceptually immutable, but in practice it has a few components like RoutingNodes which are pure functions of the immutable state but are expensive to compute so they are built on-demand if needed」，并写「The Metadata portion is written to disk on each update... The rest of this data is maintained only in-memory」。`supersedes` 要求 masterNodeId 相同且 version 更大。`publish` 前置检查里有 `currentPublication.isPresent()` 的 `assert false` 与注释「If there is another publication in progress then we are not the master node」。`handlePublishRequest` 校验 term 相等且 version 更大；`handleCommit` 要求 term 与 version 三者**全等**。`isQuorum` 是 `configuration.hasQuorum(nodes.keySet())`。`getClusterFormationState` 注释写「Uses a possibly outdated cluster state so that the health reporting is not blocked on the mutex」。`ClusterStateTaskExecutor` 注释写 no-op 快路径「exposes APIs to the risk of stale reads in the vicinity of a master failover」。

**架构推论：** accept 与 commit 分开，是让「本地可读」与「对外承诺」解耦。accept 之后该节点已经能回答读请求，commit 之后才敢对客户端说「成功了」。**两种「已完成」必须分开命名，否则调用方分不清。**

**架构推论：** `supersedes` 把「masterNodeId 相同」当作可比较的前提，等于说**跨任期没有版本先后，只有任期新旧**。这条约束避免了「旧主的高版本覆盖新主的低版本」这类事故。

**架构推论：** 只有 Metadata 落盘、路由表纯内存，是用「每个节点都有一份」换掉「每次更新都写磁盘」。代价是全集群冷启动时路由要重建；收益是热路径上状态更新不必等磁盘。

**架构推论：** 诊断读旧状态而不抢锁，是把可用性排在一致性之前——**可观测性不允许被主流程阻塞**。

**而有一处主核明显更强：** 主核 `engine/db/src/catalog/` 的元数据有事务保护（`catalog_write.c` 与 `cv` 校验），且 `src/wal/wal.h` 的 `WAL_PAGEDATA` 会给元数据页留整页镜像，所以元数据更新是**可回滚、可校验**的。Elasticsearch 的集群状态更新只有「接受/提交」两档，**没有「撤销这次更新」的概念**——一次错误的 `put-mapping` 只能靠再写一次正确 mapping 去覆盖。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/cluster/ClusterState.java` | `ClusterState` | 不可变集群快照 |
| `server/src/main/java/org/elasticsearch/cluster/ClusterState.java` | `stateUUID` / `supersedes` / `diff` / `routingTable` | 身份、偏序、增量序列化与路由表 |
| `server/src/main/java/org/elasticsearch/cluster/coordination/Coordinator.java` | `Coordinator` / `publish` | 主节点侧的发布编排 |
| `server/src/main/java/org/elasticsearch/cluster/coordination/Coordinator.java` | `getClusterFormationState` / `handleApplyCommit` | 组集群诊断与提交回调 |
| `server/src/main/java/org/elasticsearch/cluster/coordination/CoordinationState.java` | `CoordinationState` / `handleClientValue` | 形式化状态机与发布前六道检查 |
| `server/src/main/java/org/elasticsearch/cluster/coordination/CoordinationState.java` | `handlePublishRequest` / `handleCommit` | 两阶段的接受与提交 |
| `server/src/main/java/org/elasticsearch/cluster/service/MasterService.java` | `MasterService` | 批量执行更新任务的唯一入口 |
| `server/src/main/java/org/elasticsearch/cluster/ClusterStateTaskExecutor.java` | `ClusterStateTaskExecutor` | 任务执行契约与 no-op 快路径 |

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)
- [集群状态与 master 节点](https://www.elastic.co/guide/en/elasticsearch/reference/current/cluster-state.html)
- [ZenWithTerms 形式化模型](https://github.com/elastic/elasticsearch-formal-models)
- [Raft 论文（两阶段提交的对照）](https://raft.github.io/raft.pdf)

## 与主核 / AI 的关系

主核 `engine/db/` 里对应「全局元数据一致性」的是 catalog 加 WAL：`src/catalog/catalog_write.c` 改元数据、`src/wal/wal.c` 保证可重放、`src/txn/mvcc.c` 保证快照可见性。Elasticsearch 的集群状态是另一条路线：不可变对象 + 两阶段发布。

**其一，两种「完成」要分开。** accept 与 commit 分离，让节点能立刻读、但只在该承诺时才承诺。**agent 的任务状态也该有 `accepted` 与 `committed` 两档**，否则上层无法判断「能不能当它已经成功」。

**其二，版本比较要先判身份。** `supersedes` 要求 masterNodeId 相同。**agent 的多源状态合并要先对齐「同一个写入者」再比版本**，否则会拿别的源的旧版本盖掉本源的新的。

**其三，no-op 快路径要写清代价。** `ClusterStateTaskExecutor` 注释主动交代快路径在选主切换附近可能读到旧状态。**agent 的缓存快路径也必须标出「什么情况下会读到旧值」**，让调用方自己决定能不能接受。

**其四，诊断不许阻塞主流程。** `getClusterFormationState` 宁可读旧状态。**agent 的健康检查要有独立的、不抢主锁的读取路径**。

**而有一处主核明显更强：** 主核的元数据更新在事务里，失败可回滚、页镜像可校验；Elasticsearch 的集群状态是**只增不改的历史**，改错了只能再改一次。**agent 处理配置类写操作时，应当先落一份可回滚的前像，而不是靠「再写一次正确值」**。
