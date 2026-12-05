---
project: zookeeper
feature: proposal-broadcast-commit
title: 提案广播、法定确认与提交
page_type: feature
schema_version: 1
refs:
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/Leader.java
    symbols: [propose, processAck, tryToCommit, outstandingProposals, commit, sendPacket]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/LearnerHandler.java
    symbols: [LearnerHandler, syncFollower, sendPackets, queueCommittedProposals, packetToString]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/AckRequestProcessor.java
    symbols: [AckRequestProcessor, processRequest]
---
## 一句话职责

把已定序的写请求以 PROPOSAL 广播给所有 learner、收齐法定 ACK 后下发 COMMIT，并在新 follower 加入时决定用 DIFF、TRUNC 还是 SNAP 把它拉齐；它不负责选主，也不负责日志与快照的磁盘格式。

## 机制是什么

**Zab 的广播阶段只有两种报文在飞：PROPOSAL 与 COMMIT**（另有 DIFF/TRUNC/SNAP 用于同步）。leader 收到一条已定序的写请求后，把它包成 `QuorumPacket(Leader.PROPOSAL, zxid, data, null)` 发给所有 learner；每个 learner 落盘后回一条 ACK；leader 收齐法定人数的 ACK 就发 `QuorumPacket(Leader.COMMIT, zxid, null, null)`。**「提议—确认—提交」两阶段，中间没有 prepare/abort 分支**——因为定序权已经由选主阶段唯一确定，广播阶段只需确认「多数已持久化」。

**「已定序」这件事由 zxid 承担，而 zxid 是一个复合数**：高 32 位是 epoch（leader 任期），低 32 位是计数器。`Leader.propose` 里有一条极短的保护：`if ((request.zxid & 0xffffffffL) == 0xffffffffL)` 就 `shutdown` 并抛 `XidRolloverException`——**低 32 位用到 0xffffffff 意味着计数器即将回卷到下一 epoch 的 0，只能强制重选**。这条检查把「一个不可能的算术边界」变成了「一次可解释的重新选主」。

**`outstandingProposals` 是一张 zxid → Proposal 的有序映射**，它同时承担三个职责：待确认提案的登记簿、乱序 ACK 的匹配表、以及「哪些 zxid 还欠确认」的视图。`propose` 里在 `synchronized (this)` 内做 `outstandingProposals.put(lastProposed, p)` 再 `sendPacket(pp)`，**把「登记」放在「发送」之前**，这样即使 ACK 比发送返回得更快也不会丢匹配。

**法定人数的判定不是「数够了几票」，而是「每个必要配置下都够票」**。`Proposal` 通过 `addQuorumVerifier` 持有若干个 verifier，`hasAllQuorums()` 要求每个 verifier 都满足 `containsQuorum`。`propose` 里显式做了这件事：先 `p.addQuorumVerifier(self.getQuorumVerifier())`，若 `request.getHdr().getType() == OpCode.reconfig` 则 `self.setLastSeenQuorumVerifier(request.qv, true)`，随后若「当前配置版本 < 最新已知版本」则再 `p.addQuorumVerifier(self.getLastSeenQuorumVerifier())`。**结果是：reconfig 期间的提案必须新旧两个配置都过半数**。

**提交顺序被一道「前一个还在不在」的检查硬性保证**：`tryToCommit` 的第一句是 `if (outstandingProposals.containsKey(zxid - 1)) return false;`。**这行代码的含义是「只要前一个 zxid 还没提交，后面的都不许提交」**，即使它已经收齐了票。注释解释了为什么在 reconfig 场景下这条检查是必需的：不同操作可能等待不同的确认集合，若允许乱序提交就会出现「后一个先可见」。

**`processAck` 里有一段专门的 reconfig 追平逻辑**：`hasCommitted && p.request != null && p.request.getHdr().getType() == OpCode.reconfig` 时，用 `while (allowedToCommit && hasCommitted && p != null)` 从 `curZxid++` 继续往下试提交。注释说明「目前只允许一个未完成的 reconfig，所以不可能出现『后面的够了前面的没够』；但将来若允许多个并发 reconfig，就需要这段」。**这是把「当前约束下的不必要代码」写成了「未来约束下的必要注释」**。

**新 follower 加入时的同步是一个三选一的判决**。`syncFollower(peerLastZxid, learnerMaster)` 先取 `maxCommittedLog`、`minCommittedLog`、`lastProcessedZxid` 三个边界，然后按五个分支走：强制快照（仅测试，`zookeeper.forceSnapshotSync`）、已同步（发空 DIFF）、`peerLastZxid > maxCommittedLog && !isPeerNewEpochZxid`（发 TRUNC 让对端回退）、落在 `[minCommittedLog, maxCommittedLog]` 区间（从内存 `committedLog` 发 DIFF）、落后到 `minCommittedLog` 之前（先试磁盘 txnlog + committedLog，失败则发 SNAP）。**`isPeerNewEpochZxid` 的判据是 `(peerLastZxid & 0xffffffffL) == 0`**——新 epoch 的第一个 zxid 不对应任何真实事务，因此不能对它做 TRUNC。

**`queueCommittedProposals` 是这段判决的执行体**，它遍历提案迭代器、逐条 `queueOpPacket(Leader.PROPOSAL, ...)` 塞进该 learner 的发送队列，并在跨 epoch 边界时拒绝 TRUNC（日志原文：「Cannot send TRUNC to peer sid: ... peer zxid is from different epoch」）。**「TRUNC 不能跨 epoch」是 Zab 安全性的硬约束**：跨 epoch 回退意味着否定上一任 leader 已提交的事实。

## 怎么实现的

**propose 侧的全部工作在 `synchronized (this)` 内完成**：`byte[] data = request.getSerializeData()` 取已序列化字节（`proposalStats.setLastBufferSize(data.length)` 记指标），构造 `QuorumPacket(Leader.PROPOSAL, request.zxid, data, null)` 与 `Proposal(request, pp)`，挂上 verifier，`lastProposed = p.packet.getZxid()`，`outstandingProposals.put(lastProposed, p)`，然后 `sendPacket(pp)`。**`sendPacket` 对每个已注册的 `LearnerHandler` 做一次 `queuePacket`**——广播是「向所有 learner 的发送队列各塞一份」，不做任何过滤；observer 走另一条 `sendObserverPacket(Leader.INFORM, ...)`，因为 observer 不投票、只需知道结果，用 INFORM 而非 PROPOSAL 省掉 ACK 往返。

**ack 侧的入口是 `processAck(sid, zxid, followerAddr)`，它是一串保镖式的守卫**：`!allowedToCommit` 直接返回（上一次操作是 leader 变更，此后新 leader 才该提交）；`(zxid & 0xffffffffL) == 0` 直接返回（epoch 首个 zxid 不对应提案，learner 收到 UPTODATE 后仍会回一条 ACK，这里忽略）；`outstandingProposals.size() == 0` 返回；`lastCommitted >= zxid` 返回（已提交过）；`p == null` 打印「Trying to commit future proposal」并返回。守卫全过才 `p.addAck(sid)` 与 `tryToCommit(p, zxid, followerAddr)`。

**`tryToCommit` 的返回布尔值被 `processAck` 用来驱动 reconfig 追平**。它返回前做四件事：`outstandingProposals.remove(zxid)`、若 `p.request != null` 则 `toBeApplied.add(p)`、按类型处理（reconfig 特殊分支）、`commit(zxid)`。`commit` 本身极简：`synchronized (this) { lastCommitted = zxid; }` 再 `sendPacket(new QuorumPacket(Leader.COMMIT, zxid, null, null))` 加一条 `COMMIT_COUNT` 指标。**「提交」在 leader 侧就是推进 `lastCommitted` 并发一条报文**——它自己的内存树早就由 prep/final 链应用过了，不需要再应用一次。

**`AckRequestProcessor` 是 leader 自己给自己回 ACK 的那一环**。它是 `ProposalRequestProcessor` 构造时挂在 `SyncRequestProcessor` 后面的下游：`syncProcessor = new SyncRequestProcessor(zks, ackProcessor)`。当 leader 把一条提案写进自己的日志并 flush 后，`AckRequestProcessor.processRequest` 调 `leader.processAck(leader.getSid(), request.zxid, null)`——**leader 把自己当作一个 learner 参与确认**，这样法定人数的算术在单机视角下是一致的（N 节点需要 N/2+1 票，其中一票来自 leader 自己）。

**learner 侧的接收循环在 `LearnerHandler.run()` 里，它的握手是分阶段的**：第一包必须是 `FOLLOWERINFO` 或 `OBSERVERINFO`（否则报错退出）；包里的 `learnerInfoData` 按长度逐段解——`>= 8` 字节取 `sid`、`>= 12` 字节取协议版本、`>= 20` 字节取 `configVersion`，若对端配置版本高于本地则抛 `IOException("Follower is ahead of the leader (has a later activated configuration)")`。**「对端配置更新就拒绝」防止了一个危险状态：leader 用旧配置给新配置的 follower 发提案**。

**握手后是 epoch 协商**：`learnerMaster.getEpochToPropose(sid, lastAcceptedEpoch)` 阻塞直到 leader 凑齐法定人数同意新 epoch；若对端协议版本 `>= 0x10000` 则发 `LEADERINFO` 并等 `ACKEPOCH`，否则按老协议从 zxid 里推 epoch 并构造假的 `StateSummary` 走同一条路径。**这段代码同时承载了三个协议版本的兼容**，靠的是「协议版本号 + 分支判断 + 统一收敛到 `StateSummary`」。

**发送是独立线程 `sendPackets()`**：`queuedPackets.poll()` 拿不到就 `bufferedOutput.flush()` 再 `queuedPackets.take()` 阻塞等——**「先 poll 后 flush」的顺序保证队列空时把已有输出刷出去，避免小批量提案被缓冲吃掉**。取到包后先处理 `MarkerQuorumPacket`（纯测量用，直接 continue 不发出），再 `queuedPacketsSize.addAndGet(-packetSize(p))` 维护在途字节数，遇到 `proposalOfDeath` 就 break，否则 `oa.writeRecord(p, "packet")` 并累加 `packetsSent`。

**同步阶段的目标是「让对端拥有与我一致的已提交前缀」**，因此 `syncFollower` 返回的布尔值是「要不要发快照」。返回 `false` 的所有分支都已经把 DIFF 或 TRUNC 或者逐条 PROPOSAL 塞进队列（`needOpPacket = false` 表示「不要再补那个默认的 op packet」），返回 `true` 的路径才走 `Leader.SNAP` 报文并流式传快照文件。**「用返回值而非异常表达分支结果」让这段多路判断可以被单测直接覆盖**。

## 关键取舍

**源码事实：** `Leader.propose` 里有一行强保护：`if ((request.zxid & 0xffffffffL) == 0xffffffffL)` 就 `shutdown(msg)` 并抛 `XidRolloverException`，字段名与异常名都在同一文件内定义。`tryToCommit` 的第一句是 `if (outstandingProposals.containsKey(zxid - 1)) return false;`，随后才是 `if (!p.hasAllQuorums()) return false;`，且 `if (zxid != lastCommitted + 1)` 只打 `LOG.warn` 而不阻断。`processAck` 对 `(zxid & 0xffffffffL) == 0` 的处理是静默 `return`，注释写「We no longer process NEWLEADER ack with this method」。`LearnerHandler.syncFollower` 的五个分支按顺序是：`forceSnapSync`（系统属性 `zookeeper.forceSnapshotSync`）、`lastProcessedZxid == peerLastZxid`（发空 DIFF）、`peerLastZxid > maxCommittedLog && !isPeerNewEpochZxid`（发 TRUNC）、`maxCommittedLog >= peerLastZxid && minCommittedLog <= peerLastZxid`（走 `committedLog`）、`peerLastZxid < minCommittedLog && txnLogSyncEnabled`（走磁盘 txnlog），判据 `isPeerNewEpochZxid = (peerLastZxid & 0xffffffffL) == 0`。`syncFollower` 的日志原文包含「Cannot send TRUNC to peer sid: ... peer zxid is from different epoch」。

**架构推论：**

- **「提交必须按 zxid 连续」用一道 map 查询实现，而不是用有序队列**：`outstandingProposals.containsKey(zxid - 1)` 只查一个邻居，代价 O(1)。**代价是这是「局部正确性」而非「全局不变式」**——它只保证「前一个不提交我就不提交」，并未强制 `lastCommitted` 单调推进的完整证明；因此下一句 `zxid != lastCommitted + 1` 只能 warn 不能抛。
- **leader 通过 `AckRequestProcessor` 把自己算进法定人数**，这让「N 节点需 N/2+1 票」的算术在所有角色上统一。**代价是 leader 的日志落盘成为提交关键路径的一环**，leader 磁盘慢会直接拖慢整个集群的写延迟。
- **observer 用 INFORM 而非 PROPOSAL**，省掉 ACK 往返。**这是一个干净的「只读跟随者」语义对齐**：不投票就不需要被确认，只要最终一致。
- **`zxid` 低 32 位用尽时强制重选**是一个显式的「拒绝降级」：不做计数器回卷、不复用 epoch。**代价是一次计划外的选举**，收益是「epoch 单调」这条不变式永远成立。
- **`syncFollower` 用「先内存 committedLog、再磁盘 txnlog、最后快照」的降级顺序**，把三种代价不同的同步方式排成瀑布。**这体现的判断是：能走内存就别碰磁盘，能增量就别传全量**；最后的快照是兜底而非首选。

**而有一处主核明显更强：** 主核 `engine/db/` 没有「向多数派广播并等待确认」这一层，它的提交是本地 `txn/txn.c` 的 `txn_commit` 配合 `wal/wal_group.c` 的组提交——**一次 `wal_group_durable` 调用就完成「这批事务的所有记录都已落盘」的确认**，没有网络、没有投票、没有乱序风险。因此主核可以把「提交顺序」直接表达为 **LSN 单调**，一整条 `wal_append_xid` → `wal_fsync` → 可见性推进的链路都是本地顺序执行。ZooKeeper 则必须在 `outstandingProposals` 里维护「哪些 zxid 还欠确认」这张动态表，并且要用 `tryToCommit` 里那种「查前一个」的局部检查来近似顺序。**更关键的是主核有 `wal_truncate(w, keep_lsn)` 与 `db_ckpt.c` 的 `db_checkpoint` 配套的显式截断点**，而 ZooKeeper 的 `FileTxnLog.truncate(zxid)` 只在 `syncFollower` 的 TRUNC 路径与恢复路径被调用，**没有「安全截断到哪个位置」的统一判定入口**——它依赖 `LearnerHandler` 与 `FileTxnSnapLog` 两处各自的判断。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/Leader.java` | `propose` | 构造 PROPOSAL、登记 `outstandingProposals`、广播 |
| 同上 | `processAck` / `tryToCommit` | ACK 守卫、法定人数判定、按序提交 |
| 同上 | `commit` / `sendPacket` | 推进 `lastCommitted`、下发 COMMIT |
| 同上 | `outstandingProposals` | zxid → 待确认提案的有序登记簿 |
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/LearnerHandler.java` | `syncFollower` | DIFF/TRUNC/SNAP 三选一判决 |
| 同上 | `sendPackets` / `queueCommittedProposals` / `packetToString` | 发送线程、逐条追平、报文类型名 |
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/AckRequestProcessor.java` | `AckRequestProcessor` / `processRequest` | leader 自投一票 |

## 参考

- [ZooKeeper 内部原理](https://zookeeper.apache.org/doc/current/zookeeperInternals.html)
- [ZooKeeper 源码：Leader](https://github.com/apache/zookeeper/blob/master/zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/Leader.java)
- [Zab: High-performance broadcast for primary-backup systems](https://ieeexplore.ieee.org/document/5958223)
- [Apache ZooKeeper 官方站点](https://zookeeper.apache.org/)

## 与主核 / AI 的关系

Zab 的广播提交与主核（`engine/db/`）的本地提交是「同一语义在不同故障模型下的两种实现」，对照它们能看清「分布式」到底加了哪些成本。

**「按序提交」在主核里是免费的，在 ZooKeeper 里要显式检查。** 主核的 `wal_append_xid` 顺序写入、`wal_last_lsn` 单调递增，提交顺序天然等于 LSN 顺序。ZooKeeper 因为 ACK 从网络乱序到达，必须用 `outstandingProposals.containsKey(zxid - 1)` 兜住乱序。**agent 在多路并发获取结果时也面临同一问题：结果的到达顺序不等于逻辑顺序，必须显式判定「前置是否就绪」而不能靠到达顺序**。

**「法定确认」对应主核的 `wal_group_durable`。** 主核一次组提交就把一批事务标成 durable，语义是「这批之后可恢复」；ZooKeeper 的 `hasAllQuorums` 语义是「这个 zxid 之后不会因 leader 换届而丢失」。**前者是单机持久性，后者是分布式持久性**，但两者都在回答「从哪一刻起可以对外承诺」。

**「leader 自投一票」是一个值得借鉴的对称性设计。** `AckRequestProcessor` 让 leader 走与 follower 完全相同的「落盘后回 ACK」路径，从而让法定人数算术在所有角色上统一。**agent 编排里，若协调者需要与执行者走不同的路径，就必然要写两套判定；让协调者走执行者同一条路径往往能消掉一整类不一致**。

**「三种同步方式瀑布」是一条通用的成本分级纪律。** 内存增量 → 磁盘增量 → 全量快照，与主核 `pager/pager.c` 的「命中缓存 → 命中页 → 回表」是同一个思路。**agent 取数据也应先查自己已有的上下文，再查可增量补齐的来源，最后才全量重取**。

**「epoch 边界禁止 TRUNC」提醒 agent 注意「跨版本回退」的危险。** 主核的 `mvcc_is_dead` 同样不允许「已提交的版本被后来的事务抹掉」——只是它用的是 xid 下界而非 epoch。**凡是有「任期/版本」概念的系统，跨界的回退都必须是硬禁止而非尽量避免**。
