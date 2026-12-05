---
project: zookeeper
feature: fast-leader-election
title: Zab 快速选主与投票比较
page_type: feature
schema_version: 1
refs:
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/FastLeaderElection.java
    symbols: [FastLeaderElection, lookForLeader, totalOrderPredicate, getVoteTracker, checkLeader, recvqueue, logicalclock]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/Vote.java
    symbols: [Vote, getId, getZxid, getElectionEpoch, getPeerEpoch]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/SyncedLearnerTracker.java
    symbols: [SyncedLearnerTracker, addQuorumVerifier, hasAllQuorums]
---
## 一句话职责

让 ensemble 里所有处于 `LOOKING` 状态的对等体通过交换「我选谁」的投票，在有限轮内收敛到唯一 leader，并确定新 leader 从哪个 epoch 开始发号；它只负责「谁当 leader」，不负责数据搬运与请求执行。

## 机制是什么

**ZooKeeper 的选主是 Zab 协议的 Phase 0**，实现落在 `FastLeaderElection`。它的核心不是 Paxos 式的提案-接受循环，而是**一次单调不增的「最大投票」收敛**：每个对等体先在本地把自己投给自己（用自己最后一条日志的 zxid 与已知 epoch），然后向所有投票成员广播这条投票；收到别人的投票时，只在新投票「更大」时才改投。**因为比较关系是全序且单调的，收敛必然发生，且不会在两个候选间来回震荡**。

**投票的内容被压缩成一个可全序比较的三元组**：`Vote` 里只有 `id`（serverId）、`zxid`（该候选最后一条已提交日志）、`peerEpoch`（该候选所属的 epoch），加上 `electionEpoch`（本轮选举的逻辑时钟）。`totalOrderPredicate` 的比较规则写得很直白——**先比 `peerEpoch`，再比 `zxid`，最后比 serverId**。这个顺序不是随意排的：`peerEpoch` 更大意味着该候选见过更新的配置轮次，`zxid` 更大意味着它持有更多已提交日志，而 serverId 只是最后的**确定性打破平局**（tie-breaker），保证同样的输入在所有节点算出同样的赢家。

**两个集合承担了「本轮」与「跨轮」的区分**。`lookForLeader` 里的 `recvset` 只收 `electionEpoch` 等于本地 `logicalclock` 的投票，用于判定「本轮是否已有法定人数支持我的提议」；`outofelection` 收 `FOLLOWING`/`LEADING` 状态的投票（即已经选出 leader 的节点发来的通告），让一个慢到的节点能通过 `checkLeader` 直接接受既成事实而不必重开一轮。**「迟到者不重开选举」是 ZooKeeper 选主比教科书 Paxos 少一轮 RTT 的关键**。

**法定人数判定与 membership 版本正交**：`getVoteTracker` 先 `addQuorumVerifier(self.getQuorumVerifier())`，若 `lastSeenQuorumVerifier` 版本更大则再 `addQuorumVerifier` 一次。也就是说**选举结果必须同时在新旧两个配置下都过半数**——这正是动态 reconfig 期间不会选出「旧配置认可、新配置否决」的 leader 的原因。`hasAllQuorums` 是这套双集合判定的唯一出口。

**超时策略是一段显式的指数退避**：`notTimeout` 从 `minNotificationInterval`（默认等于 `finalizeWait`，200 毫秒）开始，每轮空转 `notTimeout << 1`，上限 `maxNotificationInterval`（60 秒）。两个值都能用系统属性覆盖（`zookeeper.fastleader.minNotificationInterval` / `zookeeper.fastleader.maxNotificationInterval`）。**「先快后慢」让正常情况下的选举在几百毫秒内完成，而长时间网络分区后不会把 CPU 烧在空转上**。

## 怎么实现的

**入口是 `lookForLeader`，它是一个 while 循环**：条件是 `self.getPeerState() == ServerState.LOOKING && !stop`。进循环前先 `logicalclock.incrementAndGet()` 并用 `updateProposal(getInitId(), getInitLastLoggedZxid(), getPeerEpoch())` 把自己设为首选，然后 `sendNotifications()` 把投票发给 `self.getCurrentAndNextConfigVoters()` 里的每个投票成员。

**`sendNotifications` 构造的是 `ToSend`，其 `mType` 枚举有四个值**：`crequest`、`challenge`、`notification`、`ack`。选举通告固定用 `notification`，携带 `proposedLeader`、`proposedZxid`、`logicalclock.get()`、`QuorumPeer.ServerState.LOOKING` 以及当前配置的 `qv.toString().getBytes(UTF_8)`——**配置随投票一起流动**，这是让节点在选举期就知道新配置的原因。消息放进 `sendqueue`，由 `Messenger` 的 `WorkerSender` 线程投给 `QuorumCnxManager.toSend`。

**收侧是 `recvqueue.poll(notTimeout, MILLISECONDS)`**。返回 `null` 时进入退避分支：先看 `manager.haveDelivered()`——有投递过就重发投票，没投递过就 `manager.connectAll()` 主动建连；然后 `notTimeout = Math.min(notTimeout << 1, maxNotificationInterval)`。这里还藏了一条 Oracle 分支：若 `getQuorumVerifier()` 是 `QuorumOracleMaj` 且 `revalidateVoteset(voteSet, ...)` 为真，则直接认账结束选举——**这是为两节点部署准备的后门**，因为 2 节点配置下过半数是 2，一个节点恢复后无法靠自己凑出多数。

**非空分支先过两道过滤**：`validVoter(n.sid) && validVoter(n.leader)`，只接受「发送者与候选者都在当前或下一投票视图里」的通告，防止旧配置的落伍节点干扰。

**`LOOKING` 分支是主判定**。`getInitLastLoggedZxid() == -1` 或 `n.zxid == -1` 的通告被直接丢弃（刚启动、尚无日志的节点不参与表态）。接着三种情况：`n.electionEpoch > logicalclock`（别人开了新一轮）→ `logicalclock.set(...)`、`recvset.clear()`、按 `totalOrderPredicate` 决定是否改投、`sendNotifications()`；`n.electionEpoch < logicalclock`（别人的轮次落伍）→ 丢弃；相等 → 只在新投票更大时 `updateProposal` 并重发。之后把投票写进 `recvset`：`recvset.put(n.sid, new Vote(n.leader, n.zxid, n.electionEpoch, n.peerEpoch))`。

**`getVoteTracker(recvset, ...)` 算出 `SyncedLearnerTracker`，`hasAllQuorums()` 为真时还有一道 200 毫秒的确认窗口**：`while ((n = recvqueue.poll(finalizeWait, MILLISECONDS)) != null)` 里若出现更大的投票就 `recvqueue.put(n)` 塞回队列并 break，重新开始判定；只有 `n == null`（窗口内没等到更优者）才 `setPeerState(proposedLeader, voteSet)`、构造 `endVote`、`leaveInstance(endVote)` 并返回。**这 200 毫秒的作用不是性能而是安全性**：防止「几乎同时到达的两个更强投票」被截断成一次错误宣布。

**`setPeerState` 决定角色**：`proposedLeader == self.getMyId()` 时为 `LEADING`，否则走 `learningState()`——`LearnerType.PARTICIPANT` 返回 `FOLLOWING`，`OBSERVER` 返回 `OBSERVING`。`checkLeader` 处理 `outofelection` 路径：leader 不是我时，要求 `votes.get(leader)` 存在且其状态为 `LEADING`；leader 是我自己时，要求 `logicalclock.get() == electionEpoch`。

## 关键取舍

**源码事实：** `FastLeaderElection` 把「谁当 leader」压成一个四元组比较：`Vote` 只携带 `id`/`zxid`/`electionEpoch`/`peerEpoch` 四个 long 加一个 `ServerState`，`totalOrderPredicate(newId, newZxid, newEpoch, curId, curZxid, curEpoch)` 的返回值是一个纯布尔表达式——`newEpoch > curEpoch || (newEpoch == curEpoch && (newZxid > curZxid || (newZxid == curZxid && newId > curId)))`。函数开头还有一道 `getQuorumVerifier().getWeight(newId) == 0` 的短路：权重为 0 的成员（observer）永远不可能被投票通过。`recvset` 与 `outofelection` 的分工写在 `lookForLeader` 的注释里：`recvset` 只收 `v.electionEpoch == logicalclock` 的投票，`outofelection` 只收 `FOLLOWING`/`LEADING` 状态的通告。超时参数是三个具名常量：`finalizeWait = 200`、`maxNotificationInterval = 60000`、`minNotificationInterval = finalizeWait`，后者可被 `zookeeper.fastleader.minNotificationInterval` 覆盖。

**架构推论：**

- **「比较关系单调」换来了「收敛可证明」**：因为 `totalOrderPredicate` 是一个严格全序，每个节点只会朝更大的投票移动，`proposedLeader` 在整轮选举里单调不降，所以「所有节点最终收敛到全局最大投票」是这套实现的结果而不是假设。**代价是每轮选举至少一轮全网通告 + 200 毫秒确认窗口**，比 Raft 的 pre-vote 单轮多一次固定开销。
- **`outofelection` 是「带外学习」通道**：它让落伍节点不必重开一轮就能加入既成事实。**这是一条纯粹的性能优化，但它引入了额外状态机**——`checkLeader` 里那两个分支（leader 是不是我）就是为了防止「我以为大家选我，其实大家选了别人」。
- **双 `QuorumVerifier` 判定把 reconfig 的一致性压进选举期**：`getVoteTracker` 同时装旧配置与新配置，等价于要求「交集多数」。**这避免了一个经典反例**：配置从 {1,2,3} 扩到 {1,2,3,4,5} 时，旧配置下的多数可能不含新配置下的多数。
- **`QuorumOracleMaj` 是显式的工程妥协**：注释直说「选举算法不提供在 2 节点配置下从单实例选出 leader 的能力」，Oracle 是外挂的裁决者。**它把一个不可解的拓扑问题转成一个可配置的部署约束**。
- **把配置塞进每个投票通告**（`qv.toString().getBytes(UTF_8)`）是带宽换正确性的选择：选举期不需要额外一轮配置协商，但每条通告都携带完整配置串。

**而有一处主核明显更强：** 主核 `engine/db/` 根本没有 leader 选举——它是单进程嵌入式内核，并发控制全靠 `txn/txn.c` 的 `txn_begin`/`txn_commit` 与 `txn/mvcc.c` 的 `mvcc_visible` 做 MVCC 可见性判定，事务号由 `txn_table_bump_xid` 单调分配，**不存在「谁来定序」这个问题**。换句话说，ZooKeeper 用一整套选举协议解决的「定序权归属」问题，在主核里被「单写者 + 全局 xid」直接消掉了。但主核在另一个方向明显更强：它有一套完整的 **WAL 组提交**（`wal/wal_group.c` 的 `wal_group_durable`）与**检查点截断**（`db_ckpt.c` 的 `db_checkpoint` 配合 `wal_truncate`），而 ZooKeeper 的日志截断只有 `FileTxnLog.truncate` 一条窄路径，且没有「已提交位置」的持久化元数据——它的提交点靠「日志里最后一条 zxid」隐式表达。**主核把提交点、活跃事务下界、检查点位置都做成了显式可查的状态，ZooKeeper 则把这些信息分散在 `lastProcessedZxid`、`lastCommitted`、`FileTxnSnapLog` 三处。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/FastLeaderElection.java` | `FastLeaderElection` | 选主主类，`lookForLeader` 是状态机入口 |
| 同上 | `totalOrderPredicate` | 三元组全序比较（epoch > zxid > sid） |
| 同上 | `getVoteTracker` / `recvqueue` / `logicalclock` | 法定人数集合构造、通告队列、选举逻辑时钟 |
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/Vote.java` | `Vote` / `getId` / `getZxid` / `getElectionEpoch` / `getPeerEpoch` | 投票载体与四个比较维度 |
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/SyncedLearnerTracker.java` | `SyncedLearnerTracker` / `addQuorumVerifier` / `hasAllQuorums` | 多配置下的法定人数判定 |
| 同上 | `checkLeader` | `outofelection` 路径的既成事实确认 |

## 参考

- [Apache ZooKeeper 官方站点](https://zookeeper.apache.org/)
- [ZooKeeper 源码：FastLeaderElection](https://github.com/apache/zookeeper/blob/master/zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/FastLeaderElection.java)
- [Zab: High-performance broadcast for primary-backup systems](https://ieeexplore.ieee.org/document/5958223)
- [ZooKeeper 管理员指南：集群配置](https://zookeeper.apache.org/doc/current/zookeeperAdmin.html)

## 与主核 / AI 的关系

ZooKeeper 的选主与主核（`engine/db/`）的定序机制回答的是同一个问题的两个极端：**「谁有权给操作发号」**。ZooKeeper 用分布式选举产生单点写者，主核用 `txn/txn.c` 的 `txn_table_bump_xid` 在单进程内单调发号。

**「三元组全序比较」在主核里有同构物：`mvcc.c` 的 xid 比较。** 主核判定版本可见性靠 `mvcc_visible` 比较 `xmin`/`xmax` 与快照边界，规则同样是「先比大类（已提交/未提交），再比数值」。**两者的共同纪律是：比较函数必须是全序且无副作用，否则状态机会震荡**。

**「法定人数」在主核里没有对应概念，但「多数可写」有近似物：`catalog/catalog.h` 的 `catalog_write_lock`。** 主核用排他写锁表达「此刻只有一个写者」，ZooKeeper 用法定人数表达「此刻只有一个多数认可的写者」。**这是单机与分布式在同一个抽象上的退化关系**。

**「配置随投票流动」对应主核的 `catalog` 版本化。** 主核 DDL 变更走 `catalog_create_table` 并推进元数据版本，ZooKeeper 把 `QuorumVerifier` 的版本塞进每条选举通告。**共同点是：配置变更必须与数据变更共用同一套版本推进机制，否则会出现「用旧配置解释新数据」**。

**「200 毫秒确认窗口」对 agent 是一条直接可搬的教训。** agent 在多候选方案之间做选择时，若在「刚凑够票」的瞬间就锁定，很容易被稍后到达的更优证据推翻。**ZooKeeper 的做法是「凑够票后再等一个固定窗口，窗口内出现更优者就作废重来」——这个模式可以直接用于 agent 的多方案投票收敛**。

**「Oracle 后门」提醒 agent 不要为退化拓扑发明隐式补丁。** 两节点场景下多数派恒为 2，ZooKeeper 没有偷偷改成「1 也算多数」，而是引入显式的 `QuorumOracleMaj` 并在日志里标注。**agent 处理边界条件时也应把例外做成显式可配置项，而不是在正常路径里插一个 if**。
