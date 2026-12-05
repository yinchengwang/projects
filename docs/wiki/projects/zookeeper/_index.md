---
project: zookeeper
page_type: overview
display_name: Apache ZooKeeper
repo: https://github.com/apache/zookeeper
license: Apache-2.0
language: Java
stars: 12837
stars_as_of: 2026-11-29
refs:
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/FastLeaderElection.java
    symbols: [FastLeaderElection, lookForLeader]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/DataTree.java
    symbols: [DataTree, processTxn]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/SessionTrackerImpl.java
    symbols: [SessionTrackerImpl, touchSession]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/watch/WatchManager.java
    symbols: [WatchManager, triggerWatch]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/ZooKeeperServer.java
    symbols: [checkACL, processPacket]
---
## 一句话职责

Apache ZooKeeper 是分布式系统里的协调服务：它对外提供一棵 znode 树（类似文件系统，但每个节点最多存 1MB 数据）、一套 watch 订阅机制、以及基于 Zab 协议的强一致复制。它自己不存业务数据，存的是「谁该当 leader」「配置是什么」「某把锁归谁」这类**小体量高价值**的元信息。

## 机制是什么

ZooKeeper 的机制可以按五条主线切分，本目录的 10 篇机制页正好一一对应：

**A 选主与成员。** Zab 协议的第 0 阶段是选主，实现在 `FastLeaderElection` 里 —— 它不是 Paxos 的提案-接受循环，而是一次「单调不增的最大投票」收敛：每个对等体先投自己，收到更大的投票就改投，因为比较关系是全序且单调的，必然收敛且不会震荡。`Vote` 只携带 `id`、`zxid`、`peerEpoch` 三个字段，比较规则由 `totalOrderPredicate` 定义。成员管理则围绕 `QuorumVerifier` 展开，动态配置变更时有 `JOIN` / `LEAVE` / `NOTIFICATION` 三阶段与「联合共识」的过渡态。

**B 请求链与广播。** 一条写请求要经过四段处理链：`PrepRequestProcessor`（生成事务头与记录）、`ProposalRequestProcessor`（广播提案）、`CommitProcessor`（等法定确认）、`FinalRequestProcessor`（应用到内存树并响应）。**这四段的顺序不能变**，因为 ACL 检查必须在提案生成前（否则未授权事务已进日志）、watch 触发必须在内存树更新后（否则通知早于数据）。

**C 持久化与恢复。** 事务日志由 `FileTxnLog` 追加写入，采用「预分配 + 双文件轮转」；快照由 `FileSnap` 序列化整棵 `DataTree`。**两者的关系是：日志是权威、快照是加速** —— 恢复时先加载最新快照，再重放该快照 zxid 之后的所有日志。日志文件名里的 zxid 与快照文件名里的 zxid 共同构成一致点。

**D 数据树与会话。** `DataTree` 用扁平哈希表（`NodeHashMap`）存全部 znode，键是完整路径、值是 `DataNode`（数据 + stat + 子节点集合）；层级关系靠 `children` 集合表达而非真正的树结构。`lastProcessedZxid` 一个字段承担全部「一致性水位」语义。会话侧 `SessionTrackerImpl` 用分桶 `ExpiryQueue` 做过期检测 —— 把时间轴切成 tick 宽度的桶，每个桶挂一个会话集合，续约是把人从旧桶挪到新桶。

**E 订阅与鉴权。** watch 是**一次性**的：`triggerWatch` 先删条目再发通知，客户端的契约是「没收到就不算注册成功」。两套实现并存 —— `WatchManager` 用双向 map（路径→watcher、watcher→路径），`WatchManagerOptimized` 用位图（路径→`BitSet`）。鉴权侧认证与授权分离：`ProviderRegistry` 按 scheme 注册 `digest` / `ip` / `world` / `sasl`，ACL 是「scheme + id + perms」三元组列表，判定规则是**任一匹配且含所需位即通过**。

**盘点范围**：仓库 1667 个文件，Java 源码在 `zookeeper-server/src/main/java`、`zookeeper-jute/src/main/java`（自动生成的序列化类）、`zookeeper-client/`。本目录 10 篇只覆盖 `zookeeper-server` 的核心路径；`zookeeper-metrics-providers`、`zookeeper-prometheus-metrics`、`zookeeper-contrib` 不单独建页。

## 怎么实现的

10 篇机制页按 5 组组织，每组 2 篇：

- **A-选主与成员**：`a01-fast-leader-election`（Zab 快速选主与投票比较）、`a02-quorum-membership`（集群成员、角色与法定人数）
- **B-请求链与广播**：`b01-request-processor-pipeline`（请求处理链与四段式流水线）、`b02-proposal-broadcast-commit`（提案广播、法定确认与提交）
- **C-持久化与恢复**：`c01-txnlog-wal`（事务日志追加与预分配）、`c02-snapshot-recovery`（快照序列化与恢复回放）
- **D-数据树与会话**：`d01-datatree-znode`（数据树、znode 与提交点）、`d02-session-expiry`（会话跟踪与分桶过期）
- **E-订阅与鉴权**：`e01-watch-manager`（watch 注册、触发与清理）、`e02-acl-auth`（ACL 校验与认证提供者）

**读的顺序建议**：先读 A 组理解「谁说了算」（协议层），再读 B 组看「一次写怎么走完全流程」（这是全局骨架），C 组解释「崩溃后怎么恢复」；D 与 E 是两条业务线，分别回答「数据存在哪」与「谁能看见/改动」——它们可以独立阅读，但都需要 B 组的上下文。

**为什么这 10 个机制最可验证**：每篇的 refs 都指向有明确类名与方法的 Java 文件，且符号在正文里被真实解释。`FastLeaderElection` 的 `lookForLeader` / `totalOrderPredicate`、`DataTree` 的 `processTxn` / `lastProcessedZxid`、`SessionTrackerImpl` 的 `touchSession` 返回值语义、`WatchManager` 的 `watchTable` / `watch2Paths` 双向索引、`ZooKeeperServer` 的 `checkACL` / `skipACL` —— 全部可在源码中直接对照。

## 关键取舍

**源码事实：** `FastLeaderElection` 的投票比较是「单调不增的最大投票」（全序、必然收敛）；`DataTree` 用扁平 `NodeHashMap` 而非树结构存节点，层级靠 `DataNode.children` 表达；`lastProcessedZxid` 一个 volatile 字段承担一致性水位；`SessionTrackerImpl` 用分桶 `ExpiryQueue`，续约是把会话从旧桶挪到新桶；`WatchManager` 用 `watchTable` 与 `watch2Paths` 双向索引且全部方法 `synchronized`，`triggerWatch` 先删后发；`checkACL` 先看 `skipACL`，再逐条比对，任一匹配即通过；ACL 检查在 `PrepRequestProcessor`（提案生成前），不在 `FinalRequestProcessor`。

**架构推论：**

- **ZooKeeper 的整个设计都在为「小数据、高一致、低频写」这一个场景优化。** 1MB 节点上限、扁平哈希表、一次性 watch、四段串行处理链 —— 每一个选择在「高频大数据」场景下都是错的，但在「配置中心、选主、分布式锁」场景下是最优的。**理解这一点，才能理解为什么它不能当数据库用**。
- **「日志是权威、快照是加速」的顺序决定了恢复语义。** 先加载快照再重放日志，意味着**日志必须完整覆盖快照之后的所有事务**。若日志被截断或损坏，恢复只能停在能重放到的位置。这个模型比「快照是权威」简单得多，但要求日志写入必须 fsync（`forceSync` 配置为 `yes` 时）。
- **四段处理链的顺序是不可交换的正确性依赖。** ACL 检查在提案前、watch 触发在内存树更新后、响应在提交后 —— 每一段的位置都有明确的失败模式作为理由。**这是全篇最值得 agent 记住的一点**：改这类代码前必须先问「换顺序会破坏什么」。
- **一次性 watch 是「不做状态管理」的选择。** 服务端不需要维护「已通知未确认」的状态，也不需要处理「客户端慢消费」的背压；代价是客户端必须每次重新注册。**如果事件频率高，这个模型会立刻崩掉** —— 这也是 ZooKeeper 不适合做「变更事件流」的根本原因。
- **分桶过期是 O(1) 续约换精度损失。** `ExpiryQueue` 把时间切成 tick 桶，续约只改两张 map；代价是到期检测精度退化到一个 tick（默认 2 秒）。**若场景要求亚秒级会话超时，这个结构必须换掉**。
- **每个「不可以」都有显式机制，而不是文档约定。** `makeSureNoOldRegion` 式的检查、`WatcherMode` 类型、`CompactionPriority` 枚举、`skipACL` 开关 —— 都是把规则编码进结构。
- **`synchronized` 全包住 watch 操作是正确的，但有天花板。** watch 注册是纯内存微秒级操作，但十万级 watch 全部串行化后单核吞吐约几十万 QPS。`WatchManagerOptimized` 的位图是在同一把锁下减少单次成本，而不是突破锁本身。

**而有一处主核明显更强：** 主核 `engine/db/` 是**单进程、单套 latch、单套 WAL、单套 MVCC 事务**的数据库内核：`latch_lock()/latch_unlock()` 成对、xid 显式传参、catalog 与数据页在同一个 pager 下、可见性判断集中在 `txn/` 一处，**一条写入从拿到 latch 到返回可以在一个函数栈里读完**。ZooKeeper 把同一条路径拆成：`PrepRequestProcessor` 生成事务 → `ProposalRequestProcessor` 广播 → follower 落 `FileTxnLog` → 法定确认 → `CommitProcessor` → `FinalRequestProcessor` 调 `DataTree.processTxn` → 内存树更新 → watch 触发 → 响应；**「这次写是否生效」的问题在主核里读一个 `txn/` 目录，在 ZooKeeper 里要读六个类并理解它们之间的异步时序**。这是分布式共识的固有代价 —— 但也意味着在单机场景下，主核的调试成本与改错概率都显著更低。ZooKeeper 的选型前提是「必须多机容错」，若没有这个前提，它的复杂度全是净负担。

## 源码落点

盘点与选择依据（路径均在 `.cache/repos/zookeeper` 下）：

- `zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/` —— 共识层。`FastLeaderElection.java`（选主）、`QuorumPeer.java`（对等体主类）、`QuorumVerifier.java` / `QuorumMaj.java` / `QuorumHierarchical.java`（法定人数计算）、`Leader.java` / `Follower.java` / `Learner.java`（角色实现）、`ProposalRequestProcessor.java`、`SyncedLearnerTracker.java`、`Vote.java`。
- `zookeeper-server/src/main/java/org/apache/zookeeper/server/` —— 请求链与数据面。`PrepRequestProcessor.java`、`CommitProcessor.java`、`FinalRequestProcessor.java`、`DataTree.java`、`DataNode.java`、`NodeHashMap.java`、`SessionTrackerImpl.java`、`ExpiryQueue.java`、`ZooKeeperServer.java`。
- `zookeeper-server/src/main/java/org/apache/zookeeper/server/persistence/` —— 持久化。`FileTxnLog.java`（事务日志）、`FileSnap.java`（快照）、`TxnLog.java` / `Snapshot.java`（接口）。
- `zookeeper-server/src/main/java/org/apache/zookeeper/server/watch/` —— 订阅子系统。`WatchManager.java`、`WatchManagerOptimized.java`、`PathParentIterator.java`、`IWatchManager.java`。
- `zookeeper-server/src/main/java/org/apache/zookeeper/server/auth/` —— 认证。`ProviderRegistry.java`、`DigestAuthenticationProvider.java`、`IPAuthenticationProvider.java`、`WorldAuthenticationProvider.java`、`SASLAuthenticationProvider.java`。
- `zookeeper-server/src/main/java/org/apache/zookeeper/server/txn/` —— 事务类型定义，`TxnHeader` 与各类 `Record`。

未建页但作为上下文引用的模块：`zookeeper-jute/src/main/java/`（自动生成的序列化类，`ACL` / `Id` / `Stat` 的数据结构定义）、`zookeeper-client/`（客户端库）、`zookeeper-metrics-providers/`（指标）。

## 参考

- [Apache ZooKeeper 官方文档](https://zookeeper.apache.org/doc/current/)
- [ZooKeeper Programmer's Guide](https://zookeeper.apache.org/doc/current/zookeeperProgrammers.html)
- [ZooKeeper Internals（Zab 与请求处理）](https://zookeeper.apache.org/doc/current/zookeeperInternals.html)
- [Apache ZooKeeper GitHub 仓库](https://github.com/apache/zookeeper)
- [Zab: A Simple Totally Ordered Broadcast Protocol](https://zookeeper.apache.org/doc/current/zookeeperInternals.html)

## 与主核 / AI 的关系

主核 `engine/db/` 与 ZooKeeper 代表两种截然不同的系统定位：**单进程事务内核**与**分布式协调服务**。对照两者，给 agent 五条工程启示：

1. **先确定「一致性靠什么保证」，再谈其它一切。** 主核靠单进程 latch 与 WAL，ZooKeeper 靠法定人数投票。定了这一点，请求链、持久化、恢复、可见性全都跟着定。agent 接手陌生分布式代码时，第一步该找的是「法定人数在哪里算、投票在哪里比」，而不是入口函数。
2. **四段处理链的顺序是不可交换的。** ACL 检查在提案前、watch 触发在内存树更新后 —— 每段位置都有失败模式作为理由。主核若引入任何"检查 + 执行"的分阶段设计，必须能说出"换顺序会破坏什么"。
3. **"日志权威 + 快照加速"是恢复语义的基石。** 先加载快照再重放日志，要求日志完整覆盖快照之后的事务。主核的 WAL 与 checkpoint 是同一模型，任何改动都要保证「日志不丢、快照不超前」。
4. **一次性语义能大幅简化服务端。** ZooKeeper 的 watch 不做状态管理、不需要背压，代价全在客户端。主核若设计任何订阅/回调机制，先问"是否必须可靠"——可靠事件的成本高一个量级。
5. **每个常量背后都有场景假设。** 1MB 节点上限、`tickTime` 2 秒、分桶过期、`synchronized` 全包 —— 每一个都对应「小数据、低频、单机可预测」的场景假设。**场景一变，这些常量全部失效**。主核的 `#define` 同样应标注它服务的前提。
