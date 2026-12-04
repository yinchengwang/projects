---
project: solr
feature: shard-leader-election-and-recovery
title: 分片选主与副本恢复
page_type: feature
schema_version: 1
refs:
  - path: solr/core/src/java/org/apache/solr/cloud/LeaderElector.java
    symbols: [LeaderElector, joinElection, checkIfIamLeader, runIamLeaderProcess, getSeq]
  - path: solr/core/src/java/org/apache/solr/cloud/ElectionContext.java
    symbols: [ElectionContext, runLeaderProcess, cancelElection, electionPath, leaderSeqPath]
  - path: solr/core/src/java/org/apache/solr/cloud/ShardLeaderElectionContext.java
    symbols: [ShardLeaderElectionContext, runLeaderProcess, cancelElection]
  - path: solr/core/src/java/org/apache/solr/cloud/ShardTerms.java
    symbols: [ShardTerms, canBecomeLeader, increaseTerms, setHighestTerms]
  - path: solr/core/src/java/org/apache/solr/cloud/ZkShardTerms.java
    symbols: [ZkShardTerms, canBecomeLeader, registered, ensureTermsIsHigher]
  - path: solr/core/src/java/org/apache/solr/cloud/RecoveryStrategy.java
    symbols: [RecoveryStrategy, doRecovery, doSyncOrReplicateRecovery, doReplicateOnlyRecovery, replay]
  - path: solr/core/src/java/org/apache/solr/update/PeerSync.java
    symbols: [PeerSync, sync, PeerSyncResult]
  - path: solr/core/src/java/org/apache/solr/update/PeerSyncWithLeader.java
    symbols: [PeerSyncWithLeader, sync]
  - path: solr/core/src/java/org/apache/solr/handler/ReplicationHandler.java
    symbols: [ReplicationHandler, handleRequestBody, fetchIndex, doFetch, CMD_FETCH_INDEX]
  - path: solr/core/src/java/org/apache/solr/cloud/ReplicateFromLeader.java
    symbols: [ReplicateFromLeader, startReplication, stopReplication]
---
## 一句话职责

分片 leader 由 ZooKeeper 顺序节点选举产生（最小的 `n_` 序号当主），但能否真正当主还要过 `ShardTerms.canBecomeLeader` 这道「term 必须等于最大值」的闸；副本落后时先试 peer-sync 补差量，不行再走全量复制。

## 机制是什么

两层。第一层是经典 ZooKeeper 选举配方，`LeaderElector` 的类注释直接点明：「creating an ephemeral, sequential node for each candidate and then looking at the set of such nodes - if the created node is the lowest sequential node, the candidate that created the node is the leader」、「If not, the candidate puts a watch on the next lowest node it finds」。相关常量：`ELECTION_NODE = "/election"`，`LEADER_SEQ = Pattern.compile(".*?/?.*?-n_(\\d+)")`。

第二层是 term 值。`ShardTerms` 的类注释写 "Hold values of terms, this class is immutable. Create a new instance for every mutation"，`canBecomeLeader(coreNodeName)` 的返回是 `values.getOrDefault(coreNodeName, 0L) == maxTerm` —— **只有 term 等于当前最大值的副本才有资格**。`ZkShardTerms` 是它在 ZooKeeper 上的驻留形态，znode 路径由 `ZkStateReader.COLLECTIONS_ZKNODE + "/" + collection + "/terms/" + shard` 拼成，内容是一张 `replicaNodeName -> term` 的 JSON 表。

`ZkShardTerms` 的类注释把 term 的变更规则限制成三条，这是整个机制最精炼的一段：「A replica sets its term equals to leader's term」「The leader increase its term and some other replicas by 1」「A subset of replicas can be set to a higher term than the leader, if the collection is in read-only mode」。第三条还解释为什么要求只读：「The read-only check ensures that updates cannot be distributed while this term update is taking place. Therefore, there is no concern around updates being handled by a replica that is no longer leader-eligible before that replica gets the ZkShardTerms updates and realizes that it should give-up leadership.」——**只读是一道屏障，用来保证「term 变更」与「旧的 leader 还在接写」这两个事件不会重叠**。注释末尾还有一句生命周期约束："This class should not be reused after Expired event"。

第三层是恢复。`RecoveryStrategy.doRecovery` 只按副本类型分两路：`if (this.coreDescriptor.getCloudDescriptor().getReplicaType().requireTransactionLog)` 走 `doSyncOrReplicateRecovery`，否则走 `doReplicateOnlyRecovery` —— **有 tlog 才能补差量，没 tlog 只能整份拷**。

## 怎么实现的

选举第一跳在 `ElectionContext`。它持有 `electionPath`、`leaderProps`、`id`、`leaderPath` 与 `volatile String leaderSeqPath`，`cancelElection()` 就是 `zkClient.delete(leaderSeqPath, -1)` 并容忍 `NoNodeException`；`runLeaderProcess(boolean weAreReplacement)` 是抽象方法，由 `ShardLeaderElectionContext` 等子类实现。

第二跳在 `LeaderElector.joinElection(context, replacement, joinAtHead)`。它算出 `id = sessionId + "-" + context.id`，然后两条建节点路径：`joinAtHead` 为真时先看队列长度，若已有 ≥2 个节点就用 `nodes.get(1)` 的序号拼出一个「插队」路径并 `CreateMode.EPHEMERAL`；否则常规 `CreateMode.EPHEMERAL_SEQUENTIAL`。异常处理有两种：`ConnectionLossException` 时**不确定节点建没建成**，于是重新 `getChildren` 检查自己的 sessionId 是否已存在，不存在才重试，`tries++ > 20` 才放弃；`NoNodeException` 说明父节点还没建好，同样重试。最后 `checkIfIamLeader(context, replacement)`。

第三跳在 `checkIfIamLeader`。它 `sortSeqs(seqs)` 后取 `leaderSeqName`，若自己不在 `seqs` 里就 `log.warn("Our node is no longer in line to be leader")` 并返回。还有一段清理逻辑：把自己重复注册的节点（前缀 `zkClient.getZkSessionId() + "-" + context.id + "-"`）删掉，注释写 "If any double-registrations exist for me, remove all but this latest one!" 并配了个 TODO 怀疑这种状态能否出现。若 `leaderSeqNodeName.equals(seqs.get(0))` 就当主、`runIamLeaderProcess`；否则从队首遍历到自己的前一个节点作为 `toWatch`，`zkClient.getData(watchedNode, watcher = new ElectionWatcher(...), null)` —— **只 watch 前一个，不是 watch 全部**。遇到 `NoNodeException` 就直接递归 `checkIfIamLeader(context, true)`。

第四跳是当主前的资格校验，在 `ShardLeaderElectionContext.runLeaderProcess`。它先 `lt.minimumWaitBetweenActions()` 做限流，然后若该 shard 有多个 leader-eligible 副本就先在集群状态里「清掉 leader」（`SliceSetShardLeader` 或 `overseer.getStateUpdateQueue().offer(m)`）；非 replacement 时 `waitForReplicasToComeUp(leaderVoteWait)`；再取 `ZkShardTerms zkShardTerms = zkController.getShardTerms(collection, shardId)`，若 `zkShardTerms.registered(coreNodeName) && !zkShardTerms.canBecomeLeader(coreNodeName)` 就 `waitForEligibleBecomeLeaderAfterTimeout` 或 `rejoinLeaderElection` —— **当选了但因 term 不够仍要让位**。replacement 分支还额外 `Thread.sleep(2500)` 等「浮动更新」落地。最后 `syncStrategy.sync(...)`。

第五跳是恢复。`doSyncOrReplicateRecovery` 先 `ulog.bufferUpdates()` 把新更新转缓冲，`zkController.publish(coreDescriptor, Replica.State.RECOVERING)` 公告状态，`sendPrepRecoveryCmd` 通知 leader 准备，然后 `new PeerSyncWithLeader(core, leader.getCoreUrl(), ulog.getNumRecordsToKeep())` 并 `sync(recentVersions)`；失败才「PeerSync Recovery was not successful - trying replication」。成功后 `replay(core)` 回放缓冲并 `publish(... ACTIVE)`。`PeerSync.sync()` 开头还有个快路：`if (doFingerprint && alreadyInSync()) return PeerSyncResult.success();` —— 用段指纹判「已经完全一致」，省掉逐版本比对。

## 关键取舍

**源码事实：** `LeaderElector.ELECTION_NODE = "/election"`、`LEADER_SEQ` 正则 `".*?/?.*?-n_(\\d+)"`；`joinElection` 对 `ConnectionLossException` 的注释是 "we don't know if we made our node or not..."，重试上限 `tries++ > 20`；`checkIfIamLeader` 的日志 "Our node is no longer in line to be leader"；`ShardTerms.canBecomeLeader` 是 `values.getOrDefault(coreNodeName, 0L) == maxTerm`；`ShardLeaderElectionContext.runLeaderProcess` 里 replacement 分支 `Thread.sleep(2500)`；`RecoveryStrategy.doRecovery` 按 `requireTransactionLog` 分两路；`PeerSyncWithLeader` 失败后才走 replication。

**架构推论：** 「ZK 顺序节点决定谁当主」保证唯一性，「term 决定谁够格」保证正确性，两层叠加意味着选举结果可能被否决——宁可让 shard 暂时无主，也不让落后的副本当主。

**架构推论：** 只 watch 前驱而不是 watch 全部候选，把「羊群效应」压到每次只有一个 watcher 被触发，代价是选举推进是逐跳的、不是一次性的。

**架构推论：** tlog 决定恢复方式，等于把「能不能补差量」这件事编码进了副本类型（NRT/TLOG 有 tlog，PULL 没有）；这是用配置约束换取实现简化——两套代码路径各自都能独立正确。

**架构推论：** 把 term 抬高限制在「只读模式」下进行，是用一个外部状态（集合只读）来保证两个动作互斥，避免引入分布式锁；这条设计的代价是切换期间写入不可用，收益是 term 变更不需要两阶段提交。

**架构推论：** 恢复路径里 `ulog.bufferUpdates()` 先于 `sendPrepRecoveryCmd` 执行，是为了让「我开始同步」与「新更新进缓冲」之间没有缝隙——顺序反了就会丢那段时间的更新。这类「先开缓冲再通知对方」的顺序在恢复代码里是硬要求，靠注释与顺序本身维持。

**架构推论：** 选举与 term 两套机制都不依赖「所有节点时钟一致」这类假设：ZK 顺序节点用服务端序号定序，term 用整数比大小，唯一涉及时间的地方是 `leaderVoteWait` 与那个 `Thread.sleep(2500)` 的等待，而它们只影响「等多久」不影响「谁当主」——把决定性因素与可调参数分离是这个设计最稳的地方。

**架构推论：** `PeerSync` 与 `PeerSyncWithLeader` 分成两个类而不是给一个类加分支，说明「和一组副本比」与「和唯一 leader 比」的算法差异大到不值得合并：前者要处理「多数派是否已包含我的版本」，后者只需比对 leader 的版本区间。代价是两套相似的区间比对逻辑并存，任何版本相关 bug 要改两处。

**而有一处主核明显更强：** 主核 `engine/db/` 的崩溃恢复是单一机制：`src/wal/recovery.c` 重放 WAL 到一致点，无需「判断能不能补差量」的分支；Solr 的恢复要先判副本类型、再判指纹、再试 peer-sync、失败退全量，**四条路径各自维护正确性，也没有统一的「恢复到一致点」定义**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/cloud/LeaderElector.java` | `LeaderElector` | ZK 顺序节点选举的执行者 |
| `solr/core/src/java/org/apache/solr/cloud/LeaderElector.java` | `joinElection` | 建 EPHEMERAL_SEQUENTIAL 节点并重试 |
| `solr/core/src/java/org/apache/solr/cloud/LeaderElector.java` | `checkIfIamLeader` | 判是否队首，否则 watch 前驱 |
| `solr/core/src/java/org/apache/solr/cloud/LeaderElector.java` | `runIamLeaderProcess` | 当选后交给 context 执行 |
| `solr/core/src/java/org/apache/solr/cloud/LeaderElector.java` | `getSeq` | 从 `n_` 后缀解析序号 |
| `solr/core/src/java/org/apache/solr/cloud/ElectionContext.java` | `ElectionContext` | 选举参数与 znode 路径的载体 |
| `solr/core/src/java/org/apache/solr/cloud/ElectionContext.java` | `cancelElection` | 删自己的选举节点退出竞选 |
| `solr/core/src/java/org/apache/solr/cloud/ElectionContext.java` | `runLeaderProcess` | 子类实现的实际当主流程 |
| `solr/core/src/java/org/apache/solr/cloud/ShardLeaderElectionContext.java` | `runLeaderProcess` | 清旧 leader、等副本、校验 term、触发 sync |
| `solr/core/src/java/org/apache/solr/cloud/ShardTerms.java` | `ShardTerms` | 不可变的 term 表 |
| `solr/core/src/java/org/apache/solr/cloud/ShardTerms.java` | `canBecomeLeader` | term 等于 maxTerm 才够格 |
| `solr/core/src/java/org/apache/solr/cloud/ShardTerms.java` | `increaseTerms` | 把 leader 的 term 抬过待恢复副本 |
| `solr/core/src/java/org/apache/solr/cloud/ShardTerms.java` | `setHighestTerms` | 强制指定哪些副本拥有最高 term |
| `solr/core/src/java/org/apache/solr/cloud/ZkShardTerms.java` | `ZkShardTerms` | term 的 ZooKeeper 驻留形态 |
| `solr/core/src/java/org/apache/solr/cloud/ZkShardTerms.java` | `ensureTermsIsHigher` | 用 CAS 版本写回抬高后的 term |
| `solr/core/src/java/org/apache/solr/cloud/RecoveryStrategy.java` | `doRecovery` | 按副本类型分派恢复路径 |
| `solr/core/src/java/org/apache/solr/cloud/RecoveryStrategy.java` | `doSyncOrReplicateRecovery` | buffer + peer-sync + 失败转 replication |
| `solr/core/src/java/org/apache/solr/cloud/RecoveryStrategy.java` | `doReplicateOnlyRecovery` | 无 tlog 副本的整份复制 |
| `solr/core/src/java/org/apache/solr/cloud/RecoveryStrategy.java` | `replay` | 回放恢复期缓冲的更新 |
| `solr/core/src/java/org/apache/solr/update/PeerSync.java` | `PeerSync` | 多副本场景的版本区间比对 |
| `solr/core/src/java/org/apache/solr/update/PeerSyncWithLeader.java` | `sync` | 单 leader 场景的差量同步 |
| `solr/core/src/java/org/apache/solr/handler/ReplicationHandler.java` | `fetchIndex` | 全量拷贝索引文件的入口 |
| `solr/core/src/java/org/apache/solr/handler/ReplicationHandler.java` | `CMD_FETCH_INDEX` | 触发 fetch 的命令字面量 |
| `solr/core/src/java/org/apache/solr/cloud/ReplicateFromLeader.java` | `startReplication` | 从 leader 持续拉新段的后台线程 |

## 参考

- [SolrCloud 分片与 leader 选举](https://solr.apache.org/guide/solr/latest/deployment-guide/solrcloud.html)
- [Solr 副本类型与恢复](https://solr.apache.org/guide/solr/latest/configuration-guide/replica-types.html)
- [ZooKeeper 选举配方](https://zookeeper.apache.org/doc/current/recipes.html)
- [Apache Solr 源码仓库](https://github.com/apache/solr)

## 与主核 / AI 的关系

对照主核 `engine/db/`：那边根本没有「选主」问题——单机内核的一致性靠 WAL 与锁；Solr 因为是多副本，必须引入选举与 term。两者都在维护「谁是当前权威」，主核靠事务序，Solr 靠 ZK 顺序节点加 term 值。

**其一，资格与当选要分开。** ZK 顺序节点给出唯一当选者，`canBecomeLeader` 再判资格，落后者当选也要让位。agent 的「抢到锁」与「有权执行」也应是两个判断，别把拿到锁当成有资格。

**其二，只 watch 下一个。** 每个候选只看前驱，避免羊群。agent 的等待队列同理，别让所有等待者同时被唤醒去抢同一个资源。

**其三，不确定就查而不是猜。** `joinElection` 遇 `ConnectionLossException` 时重新列子节点确认自己是否已注册。agent 的网络重试也应先核对服务端状态，而不是盲目重发。

**其四，恢复要分级。** 先指纹判等、再差量同步、最后全量复制。agent 的状态修复同样应有「已一致就跳过 / 补差量 / 全量重建」三级，而不是一上来就全量。

**其五，改 term 与改状态绑在一起。** `startRecovering` / `doneRecovering` 由 publish 触发，避免两个真相源漂移。agent 的多处状态标记应保证同源更新，别让「状态字段」与「真实进度」各说各话。

**而有一处主核明显更强：** 主核的恢复定义是唯一的——「WAL 重放到一致点」，任何崩溃场景都走同一条路；Solr 有 peer-sync、replication、replicate-only、fingerprint 四条路径，**没有单一的可验证「一致点」定义，正确性靠四条路径各自成立**。
