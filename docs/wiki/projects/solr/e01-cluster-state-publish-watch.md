---
project: solr
feature: cluster-state-publish-watch
title: 集群状态的发布与监听
page_type: feature
schema_version: 1
refs:
  - path: solr/core/src/java/org/apache/solr/cloud/ZkController.java
    symbols: [ZkController, register, publish, publishAndWaitForDownStates, publishNodeAsDown, joinElection]
  - path: solr/solrj-zookeeper/src/java/org/apache/solr/common/cloud/ZkStateReader.java
    symbols: [ZkStateReader, getClusterState, createClusterStateWatchersAndUpdate, getLeaderRetry]
  - path: solr/solrj/src/java/org/apache/solr/common/cloud/ClusterState.java
    symbols: [ClusterState, getCollectionOrNull, getLiveNodes, copyWith]
  - path: solr/core/src/java/org/apache/solr/cloud/Overseer.java
    symbols: [Overseer, getStateUpdateQueue, processMessage]
  - path: solr/core/src/java/org/apache/solr/cloud/DistributedClusterStateUpdater.java
    symbols: [DistributedClusterStateUpdater, doSingleStateUpdate, isDistributedStateUpdate, MutatingCommand]
---
## 一句话职责

副本把自身状态打包成一条 `state` 消息投进 ZooKeeper 上的 Overseer 队列或直接走分布式状态更新，Overseer 读队列、算出一批写命令落到 `/collections/*/state.json`，客户端侧的 `ZkStateReader` 用 watcher 把这份 JSON 重建成内存里的 `ClusterState`。

## 机制是什么

`ClusterState` 是只读快照。它的方法面很小：`getCollectionOrNull(name)`、`getCollection(name)`（不存在就抛）、`getLiveNodes()`、`copyWith(collectionName, collection)`。`copyWith` 的存在说明它是不可变的——更新靠造新对象而不是就地改，与 A1 页的 ConfigSet 是同一个套路。

`ZkStateReader` 负责把 ZooKeeper 的目录结构翻译成 ClusterState。`createClusterStateWatchersAndUpdate()` 里依次做五件事：`loadClusterProperties()`、`refreshLiveNodes(new LiveNodeWatcher())`、`refreshCollections()`、`refreshCollectionList(new CollectionsChildWatcher())`、`refreshAliases(aliasesManager)`。注释点明「on reconnect of SolrZkClient force refresh and re-add watches」——**重连后必须重新挂 watcher，因为旧 watcher 已经随会话失效**。`ZkStateReader` 的常量里 `STATE_PROP = "state"`、`CORE_NAME_PROP = "core"`、`COLLECTION_PROP = "collection"`、`BASE_URL_PROP = "base_url"`、`NODE_NAME_PROP = "node_name"`、`CORE_NODE_NAME_PROP = "core_node_name"` 就是消息字段名。

发布侧有两个实现，由 `DistributedClusterStateUpdater.isDistributedStateUpdate()` 分岔。老路径是 `overseerJobQueue.offer(m)`——消息进 ZooKeeper 队列，由唯一的 Overseer 串行消费；新路径是 `distributedClusterStateUpdater.doSingleStateUpdate(MutatingCommand.ReplicaSetState, new ZkNodeProps(m), ...)`——直接由当前节点算写命令并 CAS 落盘。

`Overseer` 是队列消费者。它持 `ZkDistributedQueue stateUpdateQueue`，主循环用 `stateUpdateQueue.peekElements(1000, 3000L, (x) -> true)` 一次取最多 1000 条或等 3000 毫秒（**批量化是吞吐的关键**），逐条 `processQueueItem(...)` 得到新的 `ClusterState`，把处理过的 znode 记进 `processedNodes`，最后靠 `zkStateWriter.writePendingUpdates()` 一次性刷盘。它的注释还给出一条重要承诺：「We do not need to filter any nodes here cause all processed nodes are removed once we flush clusterstate」——**删除发生在刷盘之后**，所以中途崩溃不会丢消息，只会重复处理。

代码里还有一个 `fallbackQueueSize` 的降级分支。它处理的是「上一轮出错、消息还留在队列里」的情形，此时逐条 `poll()` 且每条都强制刷盘（注释写 "force flush to ZK (enableBatching == false) after each message because there is no fallback if items are removed from the queue but fail to be written to ZK"）。坏消息的判定靠 `isBadMessage(e)`，判真就 `log.warn(... "consider as bad message and poll out from the queue")` 并踢出队列——**毒消息必须被踢掉，否则队列永远卡在它上面**。

## 怎么实现的

第一跳是 `ZkController.publish(cd, state, updateLastState, forcePublish)`。它先按 `forcePublish` 决定是否检查 core 是否已关（`if (core == null || core.isClosed()) return;`），然后用一个 `MapWriter` 把消息体拼出来：`QUEUE_OPERATION = OverseerAction.STATE.toLower()`、`STATE_PROP`、`CORE_NAME_PROP`、`NODE_NAME_PROP`、`BASE_URL_PROP`、`SHARD_ID_PROP`、`COLLECTION_PROP`、`REPLICA_TYPE`、`FORCE_SET_STATE_PROP = "false"`，以及可选的 `CORE_NODE_NAME_PROP`。

发布前的两个副作用值得单列。其一，若 `state == ACTIVE` 就 `ensureRegisteredSearcher(core)` —— **没有可用 searcher 的副本不允许宣布 ACTIVE**（源码里那条日志写 "waiting until a searcher is registered before publishing as active"）。其二，`state == RECOVERING` 且副本可当 leader 时 `getShardTerms(collection, shardId).startRecovering(coreNodeName)`，`state == ACTIVE` 时 `doneRecovering(coreNodeName)` —— 状态发布与 term 变更绑定在一起，所以「恢复中」这个状态对外可观测。

落盘有三种分支。若 collection 是 per-replica-state 形态（`coll.isPerReplicaState()`），先 `PerReplicaStatesOps.fetch` 再 `flipState(coreNodeName, state, perReplicaStates).persist(coll.getZNode(), zkClient)`——每个副本自己一个 znode，写自己那个，天然无争用。否则走 `updateStateDotJson(coll, coreNodeName)` 判断，再按 `isDistributedStateUpdate()` 二选一：真相是 `doSingleStateUpdate` 或 `overseerJobQueue.offer(m)`。

第二跳是 Overseer 消费。`processMessage` 返回 `List<ZkWriteCommand>`，`Overseer` 把它们按批写入，失败则靠 `stateUpdateQueue.peekElements(...)` 重新取未处理的节点。这条「peek → 处理 → remove」的三段式是 ZooKeeper 队列的经典做法：处理过程中崩溃会重新投递，因此**每个写命令必须是幂等的**。

第三跳是客户端重建。`ZkStateReader.constructState(changedCollections)` 从 `collectionWatches.watchedCollectionEntries()` 逐个取 `currentState` 填进 `Map<String, CollectionRef>`；注释写 "Must hold getUpdateLock() before calling this"。于是 `getClusterState()` 返回的是一份组装好的新快照，读侧不需要加锁。

## 关键取舍

**源码事实：** `ZkController.publish` 在 `state == Replica.State.ACTIVE` 时调 `ensureRegisteredSearcher(core)`；`RECOVERING` 调 `terms.startRecovering`，`ACTIVE` 调 `terms.doneRecovering`；落盘分 `PerReplicaStatesOps.flipState` 与 `doSingleStateUpdate` / `overseerJobQueue.offer` 三路；`ZkStateReader.createClusterStateWatchersAndUpdate` 的注释写 "on reconnect of SolrZkClient force refresh and re-add watches"；`constructState` 的注释写 "Must hold getUpdateLock() before calling this"；`ClusterState.copyWith` 证明快照不可变；`Overseer` 的队列操作是 `peek` → `processMessage` → `remove(processedNodes)`。

**架构推论：** 把「发布状态」与「变更 term」绑在一处，让两套状态（cluster state 与 shard terms）在语义上同步推进，代价是发布路径承担了两份副作用，任一失败都得整体重试。

**架构推论：** per-replica-state 让每个副本写自己的 znode，消除了全局 state.json 的写争用；老模式的 `overseerJobQueue` 是单点串行，吞吐受 Overseer 限制。两条路径并存说明这是一次未完成的迁移。

**架构推论：** 队列「peek → 处理 → remove」要求写命令幂等；这条隐式约束没有类型系统保护，只能靠代码审查与测试维持。

**架构推论：** 批量化（1000 条 / 3000ms）+ 末尾一次刷盘，把「每条消息一次 ZooKeeper 写」压成「一批一次写」，吞吐提升明显；代价是延迟变大且刷盘前崩溃会重复处理整批，所以幂等是前提而不是优化。

**架构推论：** 毒消息靠 `isBadMessage` 判真后踢出，说明这套系统选择「跳过坏消息继续服务」而不是「停下等人工介入」；这让集群在个别损坏消息下仍可用，但也意味着错误可能被静默吞掉，只剩一条 warn 日志。

**架构推论：** 客户端侧用「不可变快照 + watcher 重建」而不是「增量应用变更」，每次刷新都要重新组装整份 `ClusterState`（`constructState` 遍历所有 watched collection）；这让读侧零锁、状态永不自相矛盾，代价是集群大时每次刷新的组装成本可观。

**架构推论：** `publish` 里有三处「先做副动作再落状态」：`ensureRegisteredSearcher`、`terms.startRecovering`、`PerReplicaStatesOps.flipState`。前两者让「状态」与「能力/term」保持同步，第三个在 per-replica-state 模式下先写自己的 znode 再走通用路径——这种「一个方法里多条写入通道」的写法让状态收敛快，但任一条失败都会留下局部不一致，只能靠下一轮发布修正。

**而有一处主核明显更强：** 主核 `engine/db/` 的元数据变更走 catalog + WAL（`src/catalog/catalog_write.c` 配合 `src/wal/wal.c`），一次变更要么整体前滚要么整体回滚；Solr 的集群状态更新是「多条独立写命令」，**没有跨命令的原子性，中途失败只能靠重放幂等命令收敛**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/cloud/ZkController.java` | `ZkController` | 本节点与 ZooKeeper 的会话门面 |
| `solr/core/src/java/org/apache/solr/cloud/ZkController.java` | `register` | core 注册进集群的入口，内部会 joinElection |
| `solr/core/src/java/org/apache/solr/cloud/ZkController.java` | `publish` | 按状态拼消息并落盘 |
| `solr/core/src/java/org/apache/solr/cloud/ZkController.java` | `publishAndWaitForDownStates` | 关闭时等所有副本被标记 DOWN |
| `solr/core/src/java/org/apache/solr/cloud/ZkController.java` | `publishNodeAsDown` | 整节点级别的 DOWN 广播 |
| `solr/solrj-zookeeper/src/java/org/apache/solr/common/cloud/ZkStateReader.java` | `ZkStateReader` | 客户端侧的集群状态镜像 |
| `solr/solrj-zookeeper/src/java/org/apache/solr/common/cloud/ZkStateReader.java` | `createClusterStateWatchersAndUpdate` | 重连后重建全部 watcher |
| `solr/solrj-zookeeper/src/java/org/apache/solr/common/cloud/ZkStateReader.java` | `getClusterState` | 返回组装好的不可变快照 |
| `solr/solrj-zookeeper/src/java/org/apache/solr/common/cloud/ZkStateReader.java` | `getLeaderRetry` | 带超时重试地取某分片的 leader |
| `solr/solrj/src/java/org/apache/solr/common/cloud/ClusterState.java` | `ClusterState` | 只读快照，含 live nodes 与 collection 表 |
| `solr/solrj/src/java/org/apache/solr/common/cloud/ClusterState.java` | `getCollectionOrNull` | 不存在返回 null 的取法 |
| `solr/solrj/src/java/org/apache/solr/common/cloud/ClusterState.java` | `copyWith` | 造新快照，证其不可变 |
| `solr/core/src/java/org/apache/solr/cloud/Overseer.java` | `Overseer` | 队列的唯一消费者 |
| `solr/core/src/java/org/apache/solr/cloud/Overseer.java` | `processMessage` | 一条消息翻成一批 ZkWriteCommand |
| `solr/core/src/java/org/apache/solr/cloud/DistributedClusterStateUpdater.java` | `doSingleStateUpdate` | 不经 Overseer 的直接写路径 |
| `solr/core/src/java/org/apache/solr/cloud/DistributedClusterStateUpdater.java` | `MutatingCommand` | 可被直接执行的写命令枚举 |

## 参考

- [SolrCloud 集群状态与 ZooKeeper](https://solr.apache.org/guide/solr/latest/deployment-guide/solrcloud.html)
- [Solr 集合 API 与集群状态](https://solr.apache.org/guide/solr/latest/configuration-guide/collections-api.html)
- [ZooKeeper Watcher 语义](https://zookeeper.apache.org/doc/current/zookeeperProgrammers.html)
- [Apache Solr 源码仓库](https://github.com/apache/solr)

## 与主核 / AI 的关系

对照主核 `engine/db/`：那边的元数据变更是一次事务里的多页写，靠 WAL 保证全有或全无；这边的集群状态是若干条独立写命令，靠幂等重放收敛。两者都在维护「谁在哪、状态如何」这份共享视图，一个靠事务，一个靠收敛。

**其一，状态发布要带前置条件。** `publish` 在宣布 ACTIVE 前先 `ensureRegisteredSearcher`，避免「说我健康但其实还不能服务」。agent 的健康上报同样应有前置检查，别让「进程活着」冒充「功能可用」。

**其二，重连要重建订阅。** `createClusterStateWatchersAndUpdate` 在重连后把所有 watcher 重新挂一遍。agent 的长连接、事件订阅在断连重连后必须重注册，否则会静默收不到更新。

**其三，不可变快照优于加锁共享。** `ClusterState.copyWith` 让读侧无需锁。agent 的全局配置、工具清单这类被广泛读取的数据，用「造新快照」比「加读写锁」更简单。

**其四，队列消费必须幂等。** `peek → process → remove` 三段式意味着同一条消息可能被处理两次。agent 的任务队列也应假设「至少一次投递」，把每一步设计成可重复执行。

**其五，让热点数据分片。** per-replica-state 把全局 state.json 拆成每副本一个 znode，消除了写争用。agent 的高频共享状态同样应按 key 拆分，而不是所有写者抢一个文件。

**而有一处主核明显更强：** 主核的 catalog 变更是事务内的多页原子写（`catalog_write.c` + `wal.c`），一批改动要么全生效要么全不生效；Solr 的 `processMessage` 返回的是「一批写命令」，逐条落地，**没有跨命令的原子边界，失败后只能靠重放补齐**。
