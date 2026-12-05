---
project: zookeeper
feature: quorum-membership
title: 集群成员、角色与法定人数
page_type: feature
schema_version: 1
refs:
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/QuorumPeer.java
    symbols: [QuorumPeer, ServerState, startLeaderElection, setCurrentVote, getQuorumVerifier]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/flexible/QuorumMaj.java
    symbols: [QuorumMaj, containsQuorum, getVotingMembers, getObservingMembers]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/flexible/QuorumVerifier.java
    symbols: [QuorumVerifier, containsQuorum, getWeight]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/QuorumCnxManager.java
    symbols: [QuorumCnxManager, Listener, SendWorker, RecvWorker, toSend]
---
## 一句话职责

定义「谁是成员、每个成员是什么角色、多少个成员表态才算通过」，并给出成员之间互相建连的传输层；它不决定投谁的票，也不参与请求在服务端处理器链上的执行。

## 机制是什么

**ZooKeeper 的成员模型是全仓最干净的一处抽象**：`QuorumVerifier` 是接口，`QuorumMaj`（多数派）与 `QuorumHierarchical`（分层权重）是两个实现，配置版本号 `version` 是它们之间唯一的排序依据。**「成员集合」与「判定规则」被拆成两层**，所以动态 reconfig 只需推一个新版本的 verifier，而不必改协议。

**角色是一个四值状态机**：`QuorumPeer.ServerState` 的 `LOOKING`、`FOLLOWING`、`LEADING`、`OBSERVING`。**`QuorumPeer` 是每个节点的顶层容器**，它持有 `tickTime`、`initLimit`、`syncLimit`、`myid`、`QuorumCnxManager`、当前 `currentVote` 与当前 `QuorumVerifier`。`startLeaderElection` 只做两件事：若当前是 `LOOKING` 就构造 `currentVote = new Vote(myid, getLastLoggedZxid(), getCurrentEpoch())`，然后 `createElectionAlgorithm(electionType)` 造出选举器。**投票初始化必须先读本地日志的末尾 zxid**——这是 Zab 保证「新 leader 一定持有全部已提交日志」的起点。

**法定人数的算术被预先算好**。`QuorumMaj` 的构造函数里有一行 `half = votingMembers.size() / 2`，`containsQuorum(Set<Long> ackSet)` 的唯一实现是 `ackSet.size() > half`。**整数除法向下取整让「严格大于 half」自动等于「至少 floor(n/2)+1」，即严格多数**：3 节点 half=1，需要 2 票；4 节点 half=2，需要 3 票；5 节点 half=2，需要 3 票。**这个式子也顺带解释了为什么偶数节点不划算**：4 节点与 5 节点同样需要 3 票，但前者多一个可能同时故障的成员。

**投票成员与观察成员被物理分开**。构造函数遍历 `allMembers`，按 `qs.type == LearnerType.PARTICIPANT` 分别塞进 `votingMembers` 与 `observingMembers`，`half` 只按投票成员算。**observer 因此能线性扩展读吞吐而不影响写可用性**——它收全量数据但不投票、不计入多数。`getWeight` 默认返回 1，只有 `QuorumHierarchical` 会让它按 group 权重变化，而 `totalOrderPredicate` 开头那道 `getWeight(newId) == 0` 短路正是「权重为 0 者永不当选」的表达。

**成员间的传输层是 `QuorumCnxManager`，它的设计处处体现「选举期必须极端省资源」**：`RECV_CAPACITY = 100`、`SEND_CAPACITY = 1`（注释写得很直接：初始化为 1 是为了防止向对等体发送过期通告）、`PACKETMAXSIZE = 1024 * 512`、读缓冲 `maxBuffer = 2048`、连接超时 `cnxTO = 5000`。**发送队列容量 1 意味着「新投票直接覆盖旧投票」**，这是选举场景的正确语义：过期的投票没有保留价值，留着只会让收敛变慢。

**peer 之间的连接是单向且由 sid 大的一方发起的**。协议版本用负数表达以兼容旧版：`PROTOCOL_VERSION_V1 = -65536L`（3.5.0 起，ZOOKEEPER-107）、`PROTOCOL_VERSION_V2 = -65535L`（3.6.0 起，ZOOKEEPER-3188 引入多地址）。**「负数协议号」是兼容性设计**：老版本读到不认识的负数会按 V1 处理，不会误判为合法正数 sid。observer 的 sid 从 `observerCounter = new AtomicLong(-1)` 开始递减分配，**负数 sid 让「非投票成员」在 sid 空间里就可辨识**。

## 怎么实现的

**`QuorumPeer` 的构造把 verifier 与传输层一起建起来**：单测用构造函数显式传入 `new QuorumMaj(quorumPeers)`，生产路径从配置文件读 `server.N` 前缀的条目，`QuorumMaj(Properties)` 逐条解析 `server.<sid>=host:port:...` 并同时填 `allMembers` / `votingMembers` / `observingMembers`，最后算 `half`。

**`startLeaderElection` 之后进入主循环**：节点在 `LOOKING` 时反复调 `electionAlg.lookForLeader()`；选出结果后 `setCurrentVote(endVote)`，再按 `endVote.getId()` 与自身 `myid` 的关系切换角色。**角色切换不是直接赋值，而是经由 `currentVote` 这个中间态**——这保证了「我接受的 leader」与「我扮演的角色」永远一致。

**`QuorumCnxManager` 的 Listener 是接受侧的单一入口**。`Listener` 绑定选举端口，`portBindMaxRetry` 默认 3 次（可用 `zookeeper.electionPortBindRetry` 覆盖，`0` 表示无限重试），绑不上就 `ServiceUtils.requestSystemExit`——**选举端口是硬需求，绑不上宁可退出也不降级**。接到的 socket 走 `receiveConnection`（同步）或 `receiveConnectionAsync`（丢进 `connectionExecutor` 线程池，并把 `connectionThreadCnt` 加一）。

**每对 peer 之间是一组双向 worker**：`SendWorker` 从 `toSend` 队列取 `ByteBuffer` 写出，`RecvWorker` 从 socket 读 `QuorumPacket` 并投递到目标节点的 `recvQueue`。`addToSendQueue` 的注释与实现都极简——`queue.offer(buffer)` 失败就抛 `RuntimeException`，因为容量 1 的队列 offer 失败意味着「上一次投递还没被消费」，这本身就是错误状态。**连接断开后由 `SendWorker` 负责重建**，这也是 `FastLeaderElection` 空转分支里 `manager.connectAll()` 的落点。

**法定人数判定被复用在三个地方**：选举（`SyncedLearnerTracker.hasAllQuorums`）、leader 提交（`Leader.tryToCommit` 里的 `p.hasAllQuorums()`）、以及 `QuorumPeer` 自身判断「我是否还能服务」。三处都收敛到 `QuorumVerifier.containsQuorum(Set<Long>)` 这一个方法。**「一套算术、三处复用」让「多数」的定义只可能有一处出错**。

## 关键取舍

**源码事实：** `QuorumMaj.containsQuorum(Set<Long> ackSet)` 的整个方法体只有一行 `return (ackSet.size() > half);`，而 `half` 在构造时就被算成 `votingMembers.size() / 2`，注释写的是「Defines a majority to avoid computing it every time」。`QuorumCnxManager` 的队列容量是硬编码常量：`RECV_CAPACITY = 100`、`SEND_CAPACITY = 1`、`PACKETMAXSIZE = 1024 * 512`、`maxBuffer = 2048`、`cnxTO = 5000`；`SEND_CAPACITY = 1` 上方的注释是「Initialized to 1 to prevent sending stale notifications to peers」。协议号是负数常量 `PROTOCOL_VERSION_V1 = -65536L` 与 `PROTOCOL_VERSION_V2 = -65535L`，注释说明「must be a negative number for backward compatibility reasons」。observer 的 sid 从 `observerCounter = new AtomicLong(-1)` 递减。`Listener` 的端口绑定重试常量是 `ELECTION_PORT_BIND_RETRY = "zookeeper.electionPortBindRetry"`、`DEFAULT_PORT_BIND_MAX_RETRY = 3`，绑定失败默认动作是 `ServiceUtils.requestSystemExit(ExitCode.UNABLE_TO_BIND_QUORUM_PORT.getValue())`。

**架构推论：**

- **`half` 预计算是「用不可变性换热路径零成本」**：`containsQuorum` 在 commit 路径上每条提案都要调一次，算除法是不可接受的。**代价是 verifier 必须不可变**——所有 setter 只有 `version`，成员集合在构造后不能再改，任何 reconfig 都必须造一个新对象。
- **`SEND_CAPACITY = 1` 是一个语义选择而非优化**：它把「发送队列」变成了「最新投票槽」。**这带来一个真实约束：选举通告不能丢，只能被更新覆盖**；因此发送侧必须保证「覆盖前的那条已经写出」，这正是 `addToSendQueue` 在 offer 失败时直接抛异常的原因。
- **负数协议号与负数 sid 是同一套思路的两次应用**：**用符号位编码「这是一个特殊值」**，让新老版本在同一个字段里各自安全。**代价是任何比较都必须显式处理符号**，不能简单比大小。
- **选举端口绑定失败即退出是「宁可不可用也不要假可用」**：一个绑不上选举端口的节点如果继续以 follower 身份服务客户端，会对集群造成「看起来正常但永远无法参与选主」的隐患。**这是可用性让位于正确性的显式取舍**。

**而有一处主核明显更强：** 主核 `engine/db/` 的「成员」概念退化成一个进程里的多个页与索引。它的 `pager/pager.c` 用 `pager_frames_used`、`pager_unique_pages`、`pager_physical_reads` 这些计数器把「当前有多少资源在用」做成可观测状态，而 ZooKeeper 的 `QuorumPeer` 只有 `toString` 式的 dump，**运行期的成员健康度指标分散在 `ServerStats` 与 JMX bean 两处**。更关键的是主核有一门 ZooKeeper 完全没有的东西：**`common/latch.h` 的锁顺序检查**——`latch_order_acquire`、`latch_order_held`、`latch_set_violation_handler` 把「谁先锁谁后锁」变成了可验证的运行时约束。ZooKeeper 的 `QuorumPeer` 里 `synchronized(this)` 与 `synchronized(learners)` 的嵌套顺序完全靠人工纪律维持，**没有任何机制在跑测试时抓出反序加锁**。这是主核在并发正确性工程化上明显更强的一处。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/QuorumPeer.java` | `QuorumPeer` / `ServerState` | 节点顶层容器与四值角色状态机 |
| 同上 | `startLeaderElection` / `setCurrentVote` / `getQuorumVerifier` | 选举启动、投票落地、配置读取 |
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/flexible/QuorumMaj.java` | `QuorumMaj` / `containsQuorum` | 多数派实现，`half` 预计算 |
| 同上 | `getVotingMembers` / `getObservingMembers` | 投票成员与观察成员分离 |
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/flexible/QuorumVerifier.java` | `QuorumVerifier` / `containsQuorum` / `getWeight` | 判定规则的接口与权重入口 |
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/QuorumCnxManager.java` | `QuorumCnxManager` / `Listener` / `SendWorker` / `RecvWorker` / `toSend` | peer 间传输层与选举端口监听 |

## 参考

- [ZooKeeper 管理员指南：集群配置](https://zookeeper.apache.org/doc/current/zookeeperAdmin.html)
- [ZooKeeper 源码：QuorumCnxManager](https://github.com/apache/zookeeper/blob/master/zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/QuorumCnxManager.java)
- [ZooKeeper 动态重配置设计](https://zookeeper.apache.org/doc/current/zookeeperReconfig.html)
- [ZooKeeper 官方站点](https://zookeeper.apache.org/)

## 与主核 / AI 的关系

主核（`engine/db/`）没有「集群」这个概念，但它的资源治理比 ZooKeeper 的成员治理更细致，这一对照对 agent 编排很有参考价值。

**「多数派算术集中在一处」在主核里对应 `catalog/catalog.h` 的单一元数据入口。** 主核把所有表定义收敛到 `catalog_find_table` 背后的一份 catalog，ZooKeeper 把「多少算多数」收敛到 `containsQuorum`。**共同纪律是：凡是会被多处引用的判定，必须只有一个实现**——否则选举、提交、服务判断三处的「多数」定义一旦漂移，集群会进入「能选主但不能提交」的死锁态。

**「成员类型决定权重」对应主核的 `index_am.h` 与 `storage_am.h` 双接口。** 主核用接口把「索引访问方法」与「存储访问方法」的职责切开，不同实现（`btree_am`、`heap_am`）各自承担不同成本。ZooKeeper 用 `LearnerType.PARTICIPANT` 与 `OBSERVER` 把「参与投票」与「只读跟随」切开。**共同点是：把能力差异做成类型差异，而不是运行期 if 判断**。

**「队列容量即语义」这一课对 agent 尤其重要。** `SEND_CAPACITY = 1` 让队列从「缓冲」变成「最新值槽」，直接决定了「过期消息自动被覆盖」这一行为。**agent 的任务队列若也设计成容量 1，语义就天然变成「只保留最新意图」，不需要额外的去重逻辑**。反过来，若要保证每条消息都被处理，就必须用无界或带背压的队列，且显式处理满了怎么办。

**「用符号位编码特殊值」是一条可复用的编码纪律。** 负数协议号与负数 sid 都靠符号位把「特殊成员」挤进同一个字段。**agent 在多版本协议兼容上也常需要这种技巧，但代价是所有比较都要显式处理边界**，这正是 ZooKeeper 里 `validVoter`、`isPeerNewEpochZxid` 这类小函数存在的理由。

**「绑不上关键端口就退出」是一条关于降级的判断。** 主核的 `latch_lock` 一旦检测到顺序违规就调 `latch_set_violation_handler`，默认动作同样是快速失败而不是继续跑。**两者共享的判断是：涉及正确性的基础设施失败，不允许静默降级**。
