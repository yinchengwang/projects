---
project: opensearch
feature: shard-allocation-and-rebalance
title: 分片分配与均衡决策
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/opensearch/cluster/routing/allocation/AllocationService.java
    symbols: [AllocationService, reroute, allocateExistingUnassignedShards, disassociateDeadNodes, explainUnassignedShardAllocation]
  - path: server/src/main/java/org/opensearch/cluster/routing/allocation/RoutingAllocation.java
    symbols: [RoutingAllocation, debugDecision, ignoreDisable, routingNodesChanged]
  - path: server/src/main/java/org/opensearch/cluster/routing/allocation/allocator/BalancedShardsAllocator.java
    symbols: [BalancedShardsAllocator, allocate, LocalShardsBalancer, RemoteShardsBalancer, THRESHOLD_SETTING]
  - path: server/src/main/java/org/opensearch/cluster/routing/allocation/allocator/LocalShardsBalancer.java
    symbols: [LocalShardsBalancer, allocateUnassigned, moveShards, balance, tryRelocateShard]
  - path: server/src/main/java/org/opensearch/cluster/routing/allocation/decider/AllocationDeciders.java
    symbols: [AllocationDeciders, canAllocate, canRemain, canRebalance]
  - path: server/src/main/java/org/opensearch/cluster/routing/allocation/decider/Decision.java
    symbols: [Decision, Type]
  - path: server/src/main/java/org/opensearch/gateway/GatewayAllocator.java
    symbols: [GatewayAllocator, allocateUnassigned, beforeAllocation, fetchData]
  - path: server/src/main/java/org/opensearch/gateway/PrimaryShardAllocator.java
    symbols: [PrimaryShardAllocator, buildNodesToAllocate, makeAllocationDecision]
  - path: server/src/main/java/org/opensearch/gateway/ShardsBatchGatewayAllocator.java
    symbols: [ShardsBatchGatewayAllocator]
  - path: server/src/main/java/org/opensearch/gateway/ReplicaShardAllocator.java
    symbols: [ReplicaShardAllocator, canPerformOperationBasedRecovery, hasMatchingSyncId]
---
## 一句话职责

把「哪些分片该落在哪些节点、要不要搬家」算成一串 `RoutingNode` 上的移动，并把每一步的理由记下来，供 `_cluster/allocation/explain` 回答「为什么这个分片没分配」。

## 机制是什么

**分配是四段流水线，不是一次决策。** `AllocationService.reroute(ClusterState, reason)` 的骨架是：`adaptAutoExpandReplicas` 调整副本数 → `getMutableRoutingNodes` 建可变视图 → `unassigned().shuffle()` 打乱未分配（注释：「just so we won't have things like poison failed shards」）→ 构造 `RoutingAllocation` → 调私有的 `reroute(allocation)`。私有版本里的顺序固定为 `removeDelayMarkers` → `allocateExistingUnassignedShards`（先把已有副本的分片捞回来）→ `shardsAllocator.allocate`（再分配剩余 + 搬家 + 均衡）→ 断言分片统计自洽。

**decider 是一组「每个节点 × 每个分片」的投票器，只有三种票。** `Decision.Type` 只有 `YES(1)` / `THROTTLE(2)` / `NO(0)`，且带一个 `higherThan` 偏序与 `canPreemptivelyReturn`（`NO` 与 `THROTTLE` 可以提前返回，`YES` 必须问完所有 decider）。`AllocationDeciders` 把 `canAllocate` / `canRemain` / `canRebalance` 三个问题分发给子 decider，取最差的那一票。

**均衡是「权重 + 阈值」，不是「平均分」。** `BalancedShardsAllocator` 的类注释给了四个参数：`cluster.routing.allocation.balance.shard`（默认 0.45f）、`cluster.routing.allocation.balance.index`（默认 0.55f）、`cluster.routing.allocation.balance.threshold`（默认 1.0f）、以及 `prefer_primary`。权重函数把「节点上的总分片数」与「每索引维度上的分片数」加权成一个标量，`threshold` 决定「多小的改进不值得搬」。

**本地分片与远端分片走两条独立的均衡路径。** `allocate` 里先 `new LocalShardsBalancer(...)` 依次 `allocateUnassigned` / `moveShards` / `balance`，再 `new RemoteShardsBalancer(logger, allocation)` 重复三步。这是 OpenSearch 为「远端存储 / 可搜索快照」加的分叉，上游没有。

**gateway 负责「已有副本」的预热，且 OpenSearch 加了批量版本。** `GatewayAllocator` 持有 `PrimaryShardAllocator` 与 `ReplicaShardAllocator`，各自用 `AsyncShardFetch` 异步拉节点上的分片元数据；`ShardsBatchGatewayAllocator` 是另一套实现（`ALLOCATOR_NAME = "shards_batch_gateway_allocator"`，`DEFAULT_SHARD_BATCH_SIZE = 2000`），把「逐分片拉」换成「按批拉」，这是 OpenSearch 相对上游的增量。

## 怎么实现的

`RoutingAllocation` 不是一个纯数据对象，它带三个开关：`debugDecision(true)` 让 decider 不做短路、记录完整解释；`ignoreDisable(true)` 让显式 reroute 命令无视「关闭分配」的总开关；`hasPendingAsyncFetch` 标记「还有异步拉取在飞，先别下结论」。

`LocalShardsBalancer.allocateUnassigned` 的排序器值得细看。第一优先级是 `primary` 优先；同索引内如果一个是 search-only 副本，普通副本排前面（注释解释：「the logic that moves all replicas to unassigned when a replica cannot be allocated relies on this comparator」）；再按 `shardId`；跨索引才用 `PriorityComparator`（更贵）。它用两个数组做「同组分片要么全成、要么全退」：给某个分片分配失败时，把它的所有副本都移到 ignore 列表，避免「一半副本有家一半没家」。

`PrimaryShardAllocator.getAllocationDecision` 里 `shardState == null` 就 `allocation.setHasPendingAsyncFetch()` 并返回 `AllocationStatus.FETCHING_SHARD_DATA` —— 也就是「数据还没拉回来，这一轮先当没结论」，而不是当失败。

**强制分配是两次调用同一个方法。** 见到 `buildNodesToAllocate(allocation, candidates, shard, false)` 全 NO 且没有 throttle 时，会用 `true` 再调一次（`force`）。注释：「The deciders returned a NO decision for all nodes with shard copies, so we check if primary shard can be force-allocated to one of the nodes」。这就是 `allocate_primary` 手动命令与自动分配的区别。

`ReplicaShardAllocator.canPerformOperationBasedRecovery` 的判据只有两条：目标节点的 store 非空，且（sync_id 与主一致 或 主上为该节点持有的 retention lease 的 retaining seqno >= 0）。前者意味着「同一份历史」，后者意味着「历史还在保留期内」，满足任一条就能只补操作、不搬文件。`MatchingNode.COMPARATOR` 的排序键依次是 `isNoopRecovery`（无需恢复最优）→ `retainingSeqNo` → `matchingBytes`，`hasMatchingSyncId` 单独抽出来是因为「sync_id 相同」是比「lease 还在」更强的证据。

`AllocationService.explainShardAllocation` 是这套机制的对外出口：它先断言 `allocation.debugDecision()`，未分配分片走私有 `explainUnassignedShardAllocation`（再按 `isBatchModeEnabled` 选 `ShardsBatchGatewayAllocator.ALLOCATOR_NAME` 或 `EXISTING_SHARDS_ALLOCATOR_SETTING` 指定的分配器），已分配的走 `shardsAllocator.decideShardAllocation`，两边都要求「决策必须已作出」（`isDecisionTaken`）才返回，否则回 `NOT_TAKEN`。**分配器必须自己解释自己**，这是 `_cluster/allocation/explain` 能给出逐节点理由的原因。

## 关键取舍

**源码事实：** `BalancedShardsAllocator` 的 `INDEX_BALANCE_FACTOR_SETTING` 默认 `0.55f`、`SHARD_BALANCE_FACTOR_SETTING` 默认 `0.45f`、`THRESHOLD_SETTING` 默认 `1.0f`、`PRIMARY_CONSTRAINT_THRESHOLD_SETTING` 默认 `10`、`MIN_ALLOCATOR_TIMEOUT = 20s`；`Decision.Type` 的 `YES(1)/THROTTLE(2)/NO(0)` 与 `canPreemptivelyReturn`；`AllocationService.reroute` 的 `unassigned().shuffle()` 与那句 poison failed shards 注释；`ShardsBatchGatewayAllocator` 的 `DEFAULT_SHARD_BATCH_SIZE = 2000`；`LocalShardsBalancer.allocateUnassigned` 里对 search-only 副本排序的解释；`PrimaryShardAllocator` 的 `FETCHING_SHARD_DATA` 与 force 二次调用。

**架构推论：** 三值决策（YES / THROTTLE / NO）比布尔值多的那一维非常关键：`THROTTLE` 表达「现在不行但等一会儿可能行」，于是「节点太忙」与「节点永远不该放」被区分开，前者可以重试，后者重试也没用。分配器因此不需要自己判断「该不该重试」。

**架构推论：** 均衡用「权重 + 阈值」而不是「最小方差」，是为了让决策稳定：阈值 1.0 意味着「搬过去只能降不到 1 分就别搬」。这让集群在轻微不均衡时保持静止，避免反复搬家（抖动）。代价是「永远差一点点」的状态会一直存在。

**架构推论：** 把 gateway 预热与均衡拆成两层（`ExistingShardsAllocator` 与 `ShardsAllocator`），意味着「先把已有的捞回来」和「把剩下的摆匀」可以分别替换。`ShardsBatchGatewayAllocator` 就是只换前者的产物。

**而有一处主核明显更强：** 主核 `engine/db/` 的页分配是**确定性、可审计**的：`freelist.c` + `pager_free.c` 决定「哪些页可以复用」，`gstore.c` 管大对象的页外存储，每个页的归属都能从元数据推出且可离线校验。OpenSearch 的分片分配是**启发式 + 随时间演化**的：同一份集群状态在不同版本、不同参数、不同到达顺序下可能得到不同布局，且没有「分配决策历史」的持久记录，只有内存里的 `explain` 与日志。迁移一个集群时，主核能证明「目标库的页布局与源库一致」，OpenSearch 不能。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `cluster/routing/allocation/AllocationService.java` | `reroute` | 四段流水线的总控 |
| `cluster/routing/allocation/AllocationService.java` | `explainUnassignedShardAllocation` | 分配决策的对外解释 |
| `cluster/routing/allocation/RoutingAllocation.java` | `debugDecision` | 关闭 decider 短路的开关 |
| `cluster/routing/allocation/allocator/BalancedShardsAllocator.java` | `allocate` | 本地 + 远端两条均衡路径 |
| `cluster/routing/allocation/allocator/LocalShardsBalancer.java` | `allocateUnassigned` | 主优先 + 同组全成或全退 |
| `cluster/routing/allocation/decider/Decision.java` | `Type` | 三值投票 |
| `gateway/PrimaryShardAllocator.java` | `buildNodesToAllocate` | 自动 / 强制两次尝试 |
| `gateway/ReplicaShardAllocator.java` | `canPerformOperationBasedRecovery` | 操作级恢复的两条判据 |
| `gateway/ShardsBatchGatewayAllocator.java` | `ShardsBatchGatewayAllocator` | 批量拉取（OpenSearch 增量） |

## 参考

- [OpenSearch 官方文档：集群级分片分配设置](https://docs.opensearch.org/latest/install-and-configure/configuring-opensearch/cluster-settings/)
- [OpenSearch 官方文档：Cluster allocation explain](https://docs.opensearch.org/latest/api-reference/cluster-api/cluster-allocation-explain/)
- [OpenSearch 官方文档：Shard allocation awareness](https://docs.opensearch.org/latest/tuning-your-cluster/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)

## 与主核 / AI 的关系

对照主核 `engine/db/`：主核的「分配」是页级、单机、确定性的（freelist 复用 + pager 换入换出），没有「多副本」概念；OpenSearch 的分配是分片级、跨节点、启发式的，核心矛盾是「副本放哪才能同时满足容灾、负载与恢复代价」。主核的 B-tree 分裂/合并是结构驱动的，OpenSearch 的 rebalance 是代价驱动的。

对 agent 工程的启示：其一，**决策要能自解释**（`explain` 把每个 decider 的票原样吐出，agent 才能自主定位「为什么红」；只有 yes/no 的系统必须靠人猜）；其二，**三值优于二值**（`THROTTLE` 让「等等再试」与「永远不行」分开，避免 agent 无脑重试）；其三，**加阈值抑制抖动**（1.0 的阈值把「微小改进」定义成「不值得做」，任何自动优化循环都需要这种刹车）；其四，**「数据还没到」不是「失败」**（`FETCHING_SHARD_DATA` 明确区分两者，否则 agent 会把「还没准备好」误判成「坏了」）；其五，**把「先捞回已有」与「再摆匀」拆成两个可替换阶段**（`ShardsBatchGatewayAllocator` 只换了前者，这种可演进性来自分层而不是抽象）。
