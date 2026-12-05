---
project: zookeeper
feature: request-processor-pipeline
title: 请求处理链与四段式流水线
page_type: feature
schema_version: 1
refs:
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/RequestProcessor.java
    symbols: [RequestProcessor, processRequest, shutdown]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/LeaderZooKeeperServer.java
    symbols: [LeaderZooKeeperServer, setupRequestProcessors, CommitProcessor, ProposalRequestProcessor, LeaderRequestProcessor]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/PrepRequestProcessor.java
    symbols: [PrepRequestProcessor, submittedRequests, pRequest2Txn, processRequest]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/SyncRequestProcessor.java
    symbols: [SyncRequestProcessor, toFlush, shouldFlush, flush, snapCount]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/FinalRequestProcessor.java
    symbols: [FinalRequestProcessor, processRequest]
---
## 一句话职责

把一条客户端请求在服务端串过「权限与语义校验 → 定序并广播 → 落盘 → 应用到内存树并回包」四段，同时把读请求从这条串行路径里择出去；它不决定 peer 之间谁定序，也不定义 znode 的磁盘格式。

## 机制是什么

**ZooKeeper 的服务端全貌就是一条 `RequestProcessor` 责任链**，接口只有两个方法：`processRequest(Request)` 与 `shutdown()`。链条在 `setupRequestProcessors` 里一次性接好，此后每条请求只是沿链往下传。**这个接口的极简性是有意的**：链上的每一环只需知道「把请求交给下一个」，不必知道自己是第几环。

**链条形状随角色而变，这是这套设计的核心洞察**。三种角色的 `setupRequestProcessors` 各接一份不同的链：

- **Leader**（`LeaderZooKeeperServer`）：`LeaderRequestProcessor → PrepRequestProcessor → ProposalRequestProcessor → CommitProcessor → Leader.ToBeAppliedRequestProcessor → FinalRequestProcessor`。
- **Follower**（`FollowerZooKeeperServer`）：`FollowerRequestProcessor → CommitProcessor → FinalRequestProcessor`，另有一条 `SyncRequestProcessor → SendAckRequestProcessor` 的落盘并回 ACK 支路。
- **Observer**（`ObserverZooKeeperServer`）：形状与 Follower 几乎相同，注释直说「Currently, they behave almost exactly the same as followers」。

**「同一套接口、三种拓扑」是这里最值得学的一点**：请求的本质没变（读还是写、要不要定序），变的是「定序权在谁手上、ACK 从哪里回来」。**用责任链表达拓扑差异，比为每种角色写一套 if-else 分支干净得多**。

**Leader 的多出一环 `LeaderRequestProcessor`，它做两件 prep 之前的事**：`authWriteRequest(request)` 先把 quorum 请求按 ACL 筛一遍（读请求不在这里筛，因为读不需要定序、不需要所有节点都同意），然后 `checkUpgradeSession(request)` 处理「本地会话创建临时节点」这一特殊场景——若本地会话要创建临时节点而该会话尚未在 quorum 中登记，就额外造一条 `upgradeRequest` 先推进链。**「在链的最前面把会话生命周期问题解决掉」避免了它渗透到后面的每一环**。

## 怎么实现的

**`PrepRequestProcessor` 是唯一把请求变成事务的地方**。它把 `processRequest` 降级成「入队」（`submittedRequests.add(request)` 加一行 queue-time 指标），真正的活儿在独立线程 `run()` 里做：`submittedRequests.take()` 取一条，`pRequest(request)` 处理。**「提交与执行分离」让校验成为一个单线程串行区**，这正是 ZK 能保证「同一 zxid 的语义在所有节点一致」的前提。

**`pRequest2Txn` 负责把请求翻译成 txn 记录**：读路径只填 `ChangeRecord` 与 `outstandingChanges`，写路径生成 `CreateTxn`/`SetDataTxn`/`DeleteTxn` 等并分配 zxid。`getRecordForPath` 是它读状态的唯一入口——**先看 `zks.outstandingChangesForPath`，命中就用未提交的最新值，否则才落到 `ZKDatabase.getNode`**。这个「先看自己的未提交缓冲，再看已提交树」的顺序是保证「同一 session 连续写看到自己的前一次写」的关键。

**`SyncRequestProcessor` 用一次组提交把「落盘」和「快照」都做了**。它的 `run()` 循环里先 `queuedRequests.poll(pollTime, MILLISECONDS)`，`pollTime` 取 `Math.min(zks.getMaxWriteQueuePollTime(), getRemainingDelay())`——**这是刻意的批量化等待**：宁可多等一点也要把多条写攒成一次 fsync。超时后 `flush()` 立即刷；拿到请求则 `zks.getZKDatabase().append(si)` 追加日志，再 `shouldFlush()` 决定是否刷。**`shouldSnapshot()` 为真时先 `rollLog()` 再起一个 `Snapshot Thread` 异步 `takeSnapshot()`，并用 `snapThreadMutex.tryAcquire()` 保证同一时刻只有一个快照在跑——拿不到就 `LOG.warn("Too busy to snap, skipping")` 直接跳过**。

**读请求有一条「不必落盘」的快车道**：`else if (toFlush.isEmpty())` 分支里，若这条是读（或限流请求）且当前没有待刷的写，就直接 `nextProcessor.processRequest(si)` 并 `flush()` 下游。注释写的是「optimization for read heavy workloads」。**这条快车道只在「没有积压写」时才开**，因此它不会破坏「写必须先落盘再做后续动作」的因果，只是避免了读被无谓地排在一次 fsync 后面。

**`FinalRequestProcessor` 是收口**：先 `zks.processTxn(request)` 把事务应用到 `DataTree`，再 `zks.decInProcess()` 与 `zks.requestFinished(request)` 归还限流配额，最后按 `request.cnxn` 是否为空决定要不要回包——**空 cnxn 意味着这条请求是从 follower 转发来的，不需要回包**。

## 关键取舍

**源码事实：** `RequestProcessor` 接口只有 `processRequest(Request)` 与 `shutdown()` 两个方法。`LeaderZooKeeperServer.setupRequestProcessors` 按固定顺序 new 出 `FinalRequestProcessor` → `Leader.ToBeAppliedRequestProcessor` → `CommitProcessor`（构造参数里有 `Long.toString(getServerId())` 与一个布尔 `false`）→ `ProposalRequestProcessor`（随后 `initialize()`）→ `PrepRequestProcessor`（随后 `start()`）→ `LeaderRequestProcessor`，最后 `setupContainerManager()`。`FollowerZooKeeperServer` 的链是 `FollowerRequestProcessor → CommitProcessor`（布尔参数为 `true`），另接 `SyncRequestProcessor(this, new SendAckRequestProcessor(getFollower()))`。`PrepRequestProcessor.processRequest` 方法体只有 `request.prepQueueStartTime = Time.currentElapsedTime(); submittedRequests.add(request);` 加一行指标，实际处理在 `run()` 里的 `pRequest(request)`。`SyncRequestProcessor` 的 `snapCount` 与 `snapSizeInBytes` 是 `static` 字段，`snapThreadMutex` 是 `Semaphore(1)`，`toFlush` 是容量为 `zks.getMaxBatchSize()` 的 `ArrayDeque`，快照线程拿不到锁时打的日志原文是「Too busy to snap, skipping」。

**架构推论：**

- **「接口只有两个方法」让拓扑可自由重接**：任何一环被替换或跳过，其余环完全无感。**代价是链上无法传递结构化上下文**——所有信息都得塞进 `Request` 对象，于是 `Request` 长成了 20 多个字段的胖对象。这是「接口极简」必然换来的「数据载体膨胀」。
- **`PrepRequestProcessor` 把 `processRequest` 做成入队而非同步执行，是一个重要的角色分工**：它让「校验」成为单线程串行区，从而让 `outstandingChanges` 这类未提交缓冲无需细粒度锁。**代价是每条写请求多一次队列延迟**，且这条队列成了吞吐上限。
- **`snapCount`/`snapSizeInBytes` 是 `static` 字段**，注释写「used by tests to check for changing snapcounts」。**这暴露了一个真实耦合：快照频率是 JVM 级配置而非服务器实例级配置**——同一 JVM 里跑多个 `ZooKeeperServer`（测试场景）时它们共享同一个阈值。
- **「读请求快车道」的正确性依赖「无积压写」这一前置条件**：只有 `toFlush.isEmpty()` 时才绕过 fsync。**这个条件保证了「读可能看到旧值，但绝不会看到尚未落盘的写」**——后者会破坏「已回复的写必然可恢复」这一契约。
- **快照跳过而非排队**是一个显式的可用性优先选择：宁可这一次不快照（下个周期再试），也不让同步线程被快照阻塞。**代价是快照可能长时间不落，让恢复时间变长**。

**而有一处主核明显更强：** 主核 `engine/db/` 的请求链不是一条 Java 对象链，而是一次函数调用栈：`query/exec.c` → `exec_write.c` → `txn/txn.c` → `wal/wal.c` → `storage/pager.c`，每一层都有明确的错误码返回（`E_*` 内部码映射为 `DB_E_*`）。**这条调用栈的关键优势是「没有队列」**：延迟可预测、没有中间态泄漏、失败可以沿栈回滚。ZooKeeper 的链上每一环之间都是队列（`submittedRequests`、`queuedRequests`、`committedRequests`、`toFlush`），一条请求可能同时在四个队列里排队，**没有任何单点能看到它的全链路延迟**——这也是 `Request` 里塞满 `prepQueueStartTime`、`prepStartTime`、`syncQueueStartTime` 这类时间戳的原因。更具体地说，主核有 `db_ckpt.c` 的 `db_checkpoint_maybe` 做「按累积 WAL 量决定是否检查点」，而 ZooKeeper 的对应逻辑是 `SyncRequestProcessor.shouldSnapshot` 里一段基于随机数的阈值抖动——**主核用可累加的字节数做判据，ZooKeeper 用随机抖动避免集群同时快照**，后者解决的是分布式问题但让单机的检查点时机不可解释。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/RequestProcessor.java` | `RequestProcessor` / `processRequest` / `shutdown` | 责任链接口，全仓最简契约 |
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/LeaderZooKeeperServer.java` | `setupRequestProcessors` | Leader 版链条装配（六环） |
| 同上 | `CommitProcessor` / `ProposalRequestProcessor` / `LeaderRequestProcessor` | 提交等待、提案广播、会话升级 |
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/PrepRequestProcessor.java` | `submittedRequests` / `pRequest2Txn` | 校验串行区与请求→事务翻译 |
| 同上 | `processRequest` | 降级为入队，实际处理在独立线程 |
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/SyncRequestProcessor.java` | `toFlush` / `shouldFlush` / `flush` / `snapCount` | 组提交、批量刷盘、快照触发 |
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/FinalRequestProcessor.java` | `FinalRequestProcessor` / `processRequest` | 应用事务、归还配额、回包 |

## 参考

- [ZooKeeper 源码：LeaderZooKeeperServer](https://github.com/apache/zookeeper/blob/master/zookeeper-server/src/main/java/org/apache/zookeeper/server/quorum/LeaderZooKeeperServer.java)
- [ZooKeeper 程序员指南](https://zookeeper.apache.org/doc/current/zookeeperProgrammers.html)
- [ZooKeeper 内部原理：请求处理](https://zookeeper.apache.org/doc/current/zookeeperInternals.html)
- [Apache ZooKeeper 官方站点](https://zookeeper.apache.org/)

## 与主核 / AI 的关系

这条责任链与主核（`engine/db/`）的执行栈是「同一件事的两种工程形态」，两者的差异集中在「队列 vs 调用栈」这一个选择上。

**「责任链每环只依赖下一个」在主核里对应分层铁律。** 主核的分层由 `tools/check_deps.sh` 强制：L0 `common/` 不依赖任何层、L1 `storage/` 与 `wal/` 只依赖 `common`、L2 不得依赖 `query`/`spi`/`modalities`。**ZooKeeper 的链是「运行期装配」，主核的分层是「编译期约束」**——前者灵活但只能在启动时看出拓扑，后者僵硬但任何越界依赖都编译不过。**agent 在处理复杂系统时应当优先选编译期/静态可验证的那种**。

**「队列让延迟不可见」这一坑，主核用 `latch`/`lockstat` 部分补偿。** 主核的 `common/latch.c` 有 `latch_depth` 与违规回调，`lockstat.c` 记录锁等待，因此「卡在哪一把锁」是可查的。ZooKeeper 的四个队列只有入队出队时间戳，**没有「队列长度—等待时间」的联合视图**。**对 agent 的直接启示：任何流水线都应记录「进入时刻 + 离开时刻」成对数据，而不是只记一个进出时间戳散落在不同类里**。

**「入队即返回」的 prep 模式对 agent 很有借鉴意义。** 把「校验」做成单线程串行区，可以让校验逻辑完全不需要考虑并发——**这正是 agent 编排里「先串行规划、再并行执行」的同构做法**。

**「读快车道的前置条件」是一条可迁移的正确性纪律。** `toFlush.isEmpty()` 保证读不会跨过未落盘的写，这个条件本质是「只有在不违反因果时才抄近路」。**agent 的缓存与快捷路径也必须显式声明它的因果前置条件**，否则会在积压时给出过期结果。

**「快照跳过而非阻塞」提醒 agent 区分「必须完成」与「可以推迟」。** 主核的 `db_checkpoint_maybe` 同样是「攒够再做」，但它的判据（累积 WAL 字节数）可解释、可调优；ZooKeeper 的随机抖动只解决分布式同步问题，**在单机语义上是不可解释的**。**agent 做限流/降级时，判据应当选可累加、可复算的量**。
