---
project: elasticsearch
feature: shard-routing-allocation
title: 分片路由与分配决策
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/elasticsearch/cluster/routing/OperationRouting.java
    symbols: [OperationRouting, getShards, searchShards, shardId]
  - path: server/src/main/java/org/elasticsearch/cluster/routing/IndexRouting.java
    symbols: [IndexRouting, getShard, effectiveRoutingToHash, shouldUseShardCountModRouting]
  - path: server/src/main/java/org/elasticsearch/cluster/routing/Murmur3HashFunction.java
    symbols: [Murmur3HashFunction, hash]
  - path: server/src/main/java/org/elasticsearch/cluster/routing/allocation/AllocationService.java
    symbols: [AllocationService, reroute, allocateUnassigned, applyStartedShards, applyFailedShards]
  - path: server/src/main/java/org/elasticsearch/gateway/GatewayAllocator.java
    symbols: [GatewayAllocator]
  - path: server/src/main/java/org/elasticsearch/gateway/PrimaryShardAllocator.java
    symbols: [PrimaryShardAllocator]
  - path: server/src/main/java/org/elasticsearch/gateway/ReplicaShardAllocator.java
    symbols: [ReplicaShardAllocator]
---
## 一句话职责

`IndexRouting` 把 (id, routing) 哈希成一个分片号，`OperationRouting` 再按 preference 从这张分片路由表里选出可读副本；`AllocationService` 则在集群状态变化后决定未分配分片落到哪些节点。

## 机制是什么

要分清**两种路由**，它们完全独立。

第一种是**文档到分片**的路由，纯函数、无状态：`IndexRouting.fromIndexMetadata(metadata)` 先按创建版本选路由函数——`shouldUseShardCountModRouting(creationVersion)` 为真（`creationVersion.onOrAfter(IndexVersions.MOD_ROUTING_FUNCTION)`）就用 `RoutingFunction.moduloNumberOfShards(numberOfShards)`，否则退回 `RoutingFunction.legacyRoutingNumberOfShards(routingNumShards, routingFactor)`。这两种函数的差别只有一行：新的是 `Math.floorMod(hash, numberOfShards)`，老的是 `Math.floorMod(hash, routingNumShards) / routingFactor`——**老的先取模再除，为的是让分片数可以在不改变映射的前提下按倍数扩**。

第二种是**请求到副本**的选择，有状态、看集群拓扑：`OperationRouting.preferenceActiveShardIterator` 拿 `preference` 参数决定挑哪个副本。`null` 或空串 → `shardRoutings(...)`；以 `_` 开头 → 解析成 `Preference` 枚举；否则当成一个任意字符串，参与哈希。

`Murmur3HashFunction` 的类注释只有一句但信息量够：「Hash function based on the Murmur3 algorithm, which is the default as of Elasticsearch 2.0.」选 Murmur3 的理由不在注释里，但从 `hash` 方法签名（返回 int、接受 String）能看出这是给「分片号 = 哈希 % 分片数」用的：要求**均匀、快、跨版本稳定**，不要求抗碰撞。类里还有个 `assertHashWithoutInformationLoss` 方法——名字已经说明了它的戒备：哈希前若对字符串做了截断/编码转换，两个不同 id 会撞成同一分片。

`Preference` 的枚举值给了一条清晰的「选择强度阶梯」：`_local`（优先本节点）、`_prefer_nodes:<ids>`（优先指定节点）、`_only_local`（只在本节点）、`_only_nodes:<attrs>`（只在满足属性的节点）、`_shards:<ids>`（限定分片，是前置过滤器而非选择策略）。剩下的「任意字符串」分支最有意思：`int routingHash = 31 * Murmur3HashFunction.hash(preference) + indexShard.shardId.hashCode()`，然后 `activeInitializingShardsIt(routingHash)`——**同一个 preference 字符串总是落到同一个副本**。这就是「会话粘性」的实现：把 session id 当 preference 传进来，同一会话的所有请求打同一副本，缓存命中率自然上来。

`AllocationService` 的类注释说明了另一半职责：「This service manages the node allocation of a cluster. For this reason the `AllocationService` keeps `AllocationDeciders` to choose nodes for shard allocation. This class also manages new nodes joining the cluster and rerouting of shards.」

`PrimaryShardAllocator` 的注释极精确地划出了它的责任边界：「The primary shard allocator allocates unassigned primary shards to nodes that hold valid copies of the unassigned primaries... Note that the PrimaryShardAllocator does *not* allocate primaries on index creation (see BalancedShardsAllocator), nor does it allocate primaries when a primary shard failed and there is a valid replica copy that can immediately be promoted to primary, as this takes place in `RoutingNodes#failShard`.」——**三类「未分配主分片」走三条不同代码路径**：新索引创建走均衡器、主分片失效且有可用副本走 `failShard`、其余（节点重启后找回本地数据）才走 `PrimaryShardAllocator`。

## 怎么实现的

写路径。`OperationRouting.shardId(projectMetadata, index, id, routing)` 是静态方法，三步：取 `IndexMetadata`、`IndexRouting.fromIndexMetadata(indexMetadata).getShard(id, routing)`、包成 `ShardId`。`IndexRouting` 是 `sealed abstract class`，四个实现：`Unpartitioned`、`Partitioned`、`ForRoutingPath`、`ForIndexDimensions`。`Unpartitioned.shardId` 一行：

```java
return routingFunction.shardNum(effectiveRoutingToHash(routing == null ? id : routing));
```

而 `effectiveRoutingToHash` 是 `Murmur3HashFunction.hash(effectiveRouting)`。所以规则是：**有 routing 用 routing 哈希，没 routing 用 id 哈希**。这条规则是用户可感知的契约——同一个文档永远拿到同一个分片号，除非分片数变了或者路由函数换了版本。

`Partitioned` 是时间序列索引用的变体，多一层：`routing` 变成必需（`routing == null` 即抛 `IllegalArgumentException`「A ... value is required for gets from a partitioned index」），分片号是 `floorMod(hash(id), routingPartitionSize)` 求 offset 再加上按 `routing` 算的基址——**同一个分区的文档物理相邻**，范围查询能少跳几个分片。

`rerouteWritesIfResharding` 与 `rerouteSearchIfResharding` 是 rehash 期间的兼容层：若分片正处于 split 的目标态且尚未到 `HANDOFF`（写）/`SPLIT`（读），把请求回退到源分片。两个方法只在**最低可接受状态**上不同——写要等到 `HANDOFF`，读只要到 `SPLIT` 就能并行读新旧两侧。

读路径。`OperationRouting.getShards(projectState, index, shardId, preference)` 与四参重载的差别只在于「分片号怎么来」：一个由调用方给，一个由 `indexRouting.getShard(id, routing)` 算。两者最后都走 `preferenceActiveShardIterator(indexShard, localNodeId, nodes, preference, null, null)`。

`preferenceActiveShardIterator` 是一个两层嵌套的判断结构。第一层：`preference.charAt(0) == '_'` 且解析为 `Preference.SHARDS` 时，先把分片号列表解出来，不含本分片就 `return null`（**这个分片不参与本次搜索**），若后面还有内容就截断再继续往下判。第二层：再次检查首字符 `_`，然后 `switch (preferenceType)` 分四路：`PREFER_NODES` → `preferNodeActiveInitializingShardsIt(nodesIds)`、`LOCAL` → `preferNodeActiveInitializingShardsIt(Collections.singleton(localNodeId))`、`ONLY_LOCAL` → `onlyNodeActiveInitializingShardsIt(localNodeId)`、`ONLY_NODES` → `onlyNodeSelectorActiveInitializingShardsIt(nodeAttributes.split(","), nodes)`，`default` 抛 `IllegalArgumentException("unknown preference [...]")`。

最后一档才是哈希粘性。`shardRoutings` 里有个自适应选择：`useAdaptiveReplicaSelection` 为真走 `activeInitializingShardsRankedIt(collectorService, nodeCounts)`（按收集到的响应耗时排序副本），否则 `activeInitializingShardsRandomIt()`（随机打散）。

`searchShards` 是多索引版本：先 `computeTargetedShards` 拿到所有目标分片，逐个算 iterator，`SearchShardRouting.fromShardIterator(ShardIterator.allSearchableShards(iterator), ...)` 包装，最后可选 `res.sort(SearchShardRouting::compareTo)` —— **排序让协调节点按同一顺序遍历分片**，减少两个请求打不同副本导致的抖动。

分配侧。`AllocationService.reroute(clusterState, reason)` 一行核心：`executeWithRoutingAllocation(clusterState, reason, routingAllocation -> shardsAllocator.allocate(routingAllocation, listener))`——**分配决策委托给 `ShardsAllocator`，`AllocationService` 只负责「在集群状态上执行并产出新的路由表」**。`applyStartedShards` 有一句值得抄的细节：`startedShards.sort(Comparator.comparing(ShardRouting::primary))` 并注释「as starting a primary relocation target can reinitialize replica shards, start replicas first」——**先起副本再起主，因为主分片的搬迁目标一启动会重置副本**。`applyFailedShards` 则把失败分片与 stale 分配 id 一起处理，最后统一走 `reroute`。

## 关键取舍

**源码事实：** `IndexRouting.fromIndexMetadata` 按 `shouldUseShardCountModRouting(metadata.getCreationVersion())` 分流到 `RoutingFunction.moduloNumberOfShards` 或 `RoutingFunction.legacyRoutingNumberOfShards`；`RoutingFunction.ModuloRoutingFunction.shardNum` 是 `Math.floorMod(hash, numberOfShards)`，`LegacyRoutingFunction.shardNum` 是 `Math.floorMod(hash, routingNumShards) / routingFactor`。`Unpartitioned.shardId` 是 `routingFunction.shardNum(effectiveRoutingToHash(routing == null ? id : routing))`。`preferenceActiveShardIterator` 对 `Preference.SHARDS` 不含本分片时 `return null`，对未知枚举值抛 `IllegalArgumentException`，对非下划线字符串用 `31 * Murmur3HashFunction.hash(preference) + indexShard.shardId.hashCode()`。`AllocationService.reroute` 只是 `executeWithRoutingAllocation(... shardsAllocator.allocate(...))`。`applyStartedShards` 排序后再应用，注释给出「start replicas first」。`PrimaryShardAllocator` 的类注释明确列出它**不**负责的两类场景。

**架构推论：** 老路由函数「先取模再除」是新函数「直接取模」的前身，两者不能互换——**同一个索引的历史分片号必须永远可复现**，所以路由函数跟着索引创建版本走，不跟着节点版本走。

**架构推论：** preference 的四档（偏好某节点 / 只本节点 / 只用某属性节点 / 任意字符串粘性）是从弱到强的选择约束阶梯；任意字符串那档最巧，**它用哈希把「同一会话」翻译成「同一副本」，不需要服务端存任何会话表**。

**架构推论：** `_shards` 是前置过滤器而非策略（不含本分片就返回 null），使它可与其他 preference 串联。**过滤与排序要能正交组合**。

**架构推论：** `AllocationService` 不做决策只做执行，决策在 `ShardsAllocator` 与一堆 `AllocationDecider`。**把「谁有资格」与「谁最合适」拆成两层，是让分配可解释的前提**（`explainShardAllocation` 才有内容可讲）。

**而有一处主核明显更强：** 主核 `engine/db/src/storage/freelist.c` 与 `page.c` 的页分配带持久化空闲表与页头校验，分配结果是**可持久、可重建**的；Elasticsearch 的分片分配完全是内存里的一次计算，`RoutingAllocation` 是临时的、结果只落在集群状态的路由表里。**主核的分配有"账本"，这边的分配只有"快照"**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/cluster/routing/OperationRouting.java` | `OperationRouting` / `getShards` / `shardId` | 请求到分片/副本的总入口 |
| `server/src/main/java/org/elasticsearch/cluster/routing/OperationRouting.java` | `searchShards` | 多索引搜索的目标分片集合与排序 |
| `server/src/main/java/org/elasticsearch/cluster/routing/IndexRouting.java` | `IndexRouting` / `getShard` | 文档到分片号的策略族 |
| `server/src/main/java/org/elasticsearch/cluster/routing/IndexRouting.java` | `effectiveRoutingToHash` / `shouldUseShardCountModRouting` | 哈希入口与新旧路由函数选择 |
| `server/src/main/java/org/elasticsearch/cluster/routing/Murmur3HashFunction.java` | `Murmur3HashFunction` / `hash` | 分片哈希函数 |
| `server/src/main/java/org/elasticsearch/cluster/routing/allocation/AllocationService.java` | `AllocationService` / `reroute` | 在集群状态上执行分配 |
| `server/src/main/java/org/elasticsearch/cluster/routing/allocation/AllocationService.java` | `applyStartedShards` / `applyFailedShards` / `allocateUnassigned` | 起停分片后的重算入口 |
| `server/src/main/java/org/elasticsearch/gateway/GatewayAllocator.java` | `GatewayAllocator` | 组合主/副本两个既有分片分配器 |
| `server/src/main/java/org/elasticsearch/gateway/PrimaryShardAllocator.java` | `PrimaryShardAllocator` | 从持有有效副本的节点里选主 |
| `server/src/main/java/org/elasticsearch/gateway/ReplicaShardAllocator.java` | `ReplicaShardAllocator` | 副本的既有数据分配 |

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)
- [分片与路由基础](https://www.elastic.co/guide/en/elasticsearch/reference/current/docs-index_.html)
- [search 的 preference 参数](https://www.elastic.co/guide/en/elasticsearch/reference/current/search-search.html)
- [集群级分片分配设置](https://www.elastic.co/guide/en/elasticsearch/reference/current/modules-cluster.html)

## 与主核 / AI 的关系

主核 `engine/db/` 的分片对应概念是「页与空闲表」：`src/storage/pager.c` 管页帧、`src/storage/freelist.c` 管空闲页、`src/storage/page.c` 管页内 slot。Elasticsearch 的分片是 Lucene 索引实例，路由靠哈希。两者在「如何在多个物理单元间摊数据」上给的是不同层次的答案。

**其一，哈希映射要冻结版本。** `shouldUseShardCountModRouting` 按索引创建版本选路由函数，`LegacyRoutingFunction` 永不被删。**agent 的分桶/分片函数一旦上线就不能改语义**，要改只能加新版本函数并按「数据创建时间」选。

**其二，粘性可以不靠会话表。** `31 * hash(preference) + shardId.hashCode()` 让同一个字符串恒定落同一副本。**agent 的多轮对话要复用缓存时，用「对话 id 的哈希」选后端**，比维护一张映射表便宜且无状态。

**其三，过滤器与排序正交。** `_shards` 只做裁剪（返回 null 即不参与），`_local` / `_prefer_nodes` 才做选择。**agent 的候选筛选也该分两阶段**：先裁掉不合格的，再在剩下的里排序。

**其四，执行与决策分开。** `AllocationService` 只执行，`ShardsAllocator` 与 `AllocationDecider` 才决策，因此 `explainShardAllocation` 能输出「为什么这个分片没分配」。**agent 的资源调度也要能回答「为什么没选它」**，否则调参全靠猜。

**而有一处主核明显更强：** 主核的空闲表与页头校验使分配状态**可持久、可重建、可校验**（`test_pager_free_rebuild.c` 就是这条的测试）；Elasticsearch 的路由表随集群状态重建，单机重启后完全靠重新计算。**agent 的分配结果应当有落盘账本，以便争议时可复盘**。
