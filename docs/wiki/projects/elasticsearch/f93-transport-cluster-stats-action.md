---
project: elasticsearch
feature: transport-cluster-stats-action
title: "Elasticsearch 的 TransportClusterStatsAction（543 行）：public class extends TransportNodesAction 五类型参数；TYPE = cluster:monitor/stats；SHARD_STATS_FLAGS 八项；nodeOperation 两层循环取 shards 的 CommonStats、try/catch AlreadyClosedException；AdditionalStats 异步算 mapping/analysis 统计（MetadataStatsCache 按 metadata.version() 缓存）；doRemotes 三条件后 RemoteStatsFanout 用 CancellableFanOut；newResponse 抛 UnsupportedOperationException；内部类 ClusterStatsNodeRequest、MetadataStatsCache、AdditionalStats、RemoteStatsFanout"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, ActionListener, ActionRunnable, ActionType, FailedNodeException, NodeInfo, NodeStats, RemoteClusterStats, CommonStats, CommonStatsFlags, ShardStats, ActionFilters, CancellableFanOut, RefCountingListener, SubscribableListener, TransportNodesAction, Client, DiscoveryNode, ProjectResolver, ClusterService, StreamInput, Settings, CachedSupplier, CancellableSingleObjectCache, ThreadContext, FixForMultiProject, Nullable, IndexService, CommitStats, RetentionLeaseStats, SeqNoStats, IndexShard, ShardId, IndicesQueryCache, IndicesService, Inject, NodeService, RepositoriesService, SearchService, CancellableTask, Task, TaskId, ThreadPool, AbstractTransportRequest, RemoteClusterConnection, RemoteClusterService, RemoteClusterSettings, RemoteConnectionInfo, TransportService, Transports, SearchUsageHolder, UsageService, IOException, ArrayList, Collection, List, Map, Executor, BiFunction, Supplier, Collectors, public, class, TransportClusterStatsAction, extends, TransportNodesAction, ClusterStatsRequest, ClusterStatsResponse, ClusterStatsNodeRequest, ClusterStatsNodeResponse, SubscribableListener, AdditionalStats, static, final, ActionType, ClusterStatsResponse, TYPE, new, CommonStatsFlags, SHARD_STATS_FLAGS, Flag, Docs, Store, FieldData, QueryCache, Completion, Segments, DenseVector, SparseVector, Logger, logger, LogManager, getLogger, Settings, settings, NodeService, nodeService, IndicesService, indicesService, RepositoriesService, repositoriesService, ProjectResolver, projectResolver, SearchUsageHolder, searchUsageHolder, CCSUsageTelemetry, ccsUsageHolder, esqlUsageHolder, ProjectRoutingUsageHolder, projectRoutingUsageHolder, Nullable, ClusterStatsTagsProvider, tagsProvider, SearchTierStatsProvider, searchTierStatsProvider, Executor, clusterStateStatsExecutor, MetadataStatsCache, MappingStats, mappingStatsCache, AnalysisStats, analysisStatsCache, RemoteClusterService, remoteClusterService, Inject, ThreadPool, threadPool, ClusterService, clusterService, TransportService, transportService, Client, client, UsageService, usageService, ActionFilters, actionFilters, super, name, new, MANAGEMENT, this, getSearchUsageHolder, getCcsUsageHolder, getEsqlUsageHolder, getProjectRoutingUsageHolder, getTagsProvider, getSearchTierStatsProvider, getThreadContext, Override, protected, SubscribableListener, AdditionalStats, createActionContext, Task, task, ClusterStatsRequest, request, assert, CancellableTask, cancellableTask, isRemoteStats, additionalStatsListener, new, additionalStats, compute, return, nullSuccess, void, newResponseAsync, List, ClusterStatsNodeResponse, responses, FailedNodeException, failures, ActionListener, listener, Transports, assertNotTransportThread, ThreadPool, assertCurrentThreadPool, andThenApply, andThenApply, System, currentTimeMillis, metadata, clusterUUID, getClusterName, List, of, null, Map, ClusterStatsResponse, ClusterStatsRequest, newNodeRequest, newNodeResponse, StreamInput, IOException, DiscoveryNode, node, nodeOperation, ClusterStatsNodeRequest, nodeRequest, NodeInfo, nodeInfo, nodeService, info, NodeStats, nodeStats, stats, CommonStatsFlags, NONE, Supplier, shardIdToSharedRam, CachedSupplier, wrap, IndicesQueryCache, getSharedRamSizeForAllShards, indicesService, ArrayList, ShardStats, shardsStats, for, IndexService, indexService, IndexShard, indexShard, ensureNotCancelled, routingEntry, null, active, CommitStats, commitStats, SeqNoStats, seqNoStats, RetentionLeaseStats, retentionLeaseStats, try, indexShard, getRetentionLeaseStats, catch, AlreadyClosedException, e, null, add, new, indexShard, shardPath, CommonStats, getShardLevelStats, indicesService, getIndicesQueryCache, SHARD_STATS_FLAGS, shardIdToSharedRam, get, getOrDefault, shardId, 0L, indexShard, isSearchIdle, searchIdleTime, ClusterState, clusterState, clusterState, FixForMultiProject, ProjectMetadata, project, projectResolver, getProjectMetadata, ClusterHealthStatus, clusterStatus, nodes, isLocalNodeElectedMaster, ClusterStateHealth, getConcreteAllIndices, id, getStatus, SearchUsageStats, searchUsageStats, searchUsageHolder, getSearchUsageStats, RepositoryUsageStats, repositoryUsageStats, repositoriesService, getUsageStats, CCSTelemetrySnapshot, ccsTelemetry, ccsUsageHolder, getCCSTelemetrySnapshot, esqlTelemetry, esqlUsageHolder, ProjectRoutingUsageSnapshot, projectRoutingUsage, projectRoutingUsageHolder, getSnapshot, nodeInfo, getNode, clusterStatus, toArray, SearchUsageStats, new, RepositoryUsageStats, CCSTelemetrySnapshot, ProjectRoutingUsageSnapshot, public, static, class, ClusterStatsNodeRequest, extends, AbstractTransportRequest, StreamInput, throws, super, Override, Task, createTask, id, type, action, parentTaskId, headers, CancellableTask, new, private, static, class, MetadataStatsCache, extends, CancellableSingleObjectCache, BiFunction, Metadata, Runnable, T, function, ThreadContext, threadContext, this, Override, void, refresh, metadata, ensureNotCancelled, BooleanSupplier, supersedeIfStale, ActionListener, listener, completeWith, apply, Long, getKey, indexMetadata, version, boolean, isFresh, currentKey, newKey, public, final, class, AdditionalStats, String, clusterUUID, MappingStats, mappingStats, AnalysisStats, analysisStats, ClusterSnapshotStats, clusterSnapshotStats, Map, RemoteClusterStats, remoteStats, compute, CancellableTask, task, ClusterStatsRequest, request, ActionListener, listener, clusterStateStatsExecutor, execute, ActionRunnable, wrap, ensureNotCancelled, internalCompute, state, mappingStatsCache, analysisStatsCache, isCancelled, threadPool, absoluteTimeInMillis, map, this, private, void, try, var, listeners, RefCountingListener, metadata, clusterUUID, get, acquire, s, ClusterSnapshotStats, of, doRemotes, remotes, remoteClusterService, getRegisteredRemoteClusterNames, isEmpty, Map, of, RemoteStatsFanout, transportService, getThreadPool, executor, ThreadPool, Names, SEARCH_COORDINATION, task, remotes, listeners, acquire, s, remoteStats, clusterUUID, mappingStats, analysisStats, clusterSnapshotStats, getRemoteStats, private, boolean, SearchService, CCS_COLLECT_TELEMETRY, get, settings, doRemotes, isCPS, RemoteStatsFanout, extends, CancellableFanOut, String, RemoteClusterStatsResponse, Map, RemoteClusterStats, Executor, requestExecutor, TaskId, taskId, getNodeName, getId, Override, protected, void, sendItemRequest, clusterAlias, ActionListener, listener, var, remoteClusterClient, getRemoteClusterClient, requestExecutor, DisconnectedStrategy, RECONNECT_IF_DISCONNECTED, remoteRequest, RemoteClusterStatsRequest, setParentTask, getConnection, delegateFailureAndWrap, responseListener, connection, execute, TransportRemoteClusterStatsAction, REMOTE_TYPE, onItemResponse, response, null, computeIfPresent, ignored, v, acceptResponse, onItemFailure, Exception, e, logger, warn, Failed, get, remote, cluster, stats, for, start, Task, Collection, stream, collect, Collectors, toConcurrentMap, makeRemoteClusterStats, super, run, iterator, RemoteClusterStats, RemoteClusterConnection, remoteConnection, getRemoteClusterConnection, RemoteConnectionInfo, remoteConnectionInfo, getConnectionInfo, compression, RemoteClusterSettings, REMOTE_CLUSTER_COMPRESS, getConcreteSettingForNamespace, get, settings, new, getModeInfo, modeName, isSkipUnavailable, toString, Map, onCompletion, return]
---

# Elasticsearch 的 TransportClusterStatsAction（543 行）：public class extends TransportNodesAction 五类型参数；TYPE = cluster:monitor/stats；SHARD_STATS_FLAGS 八项；nodeOperation 两层循环取 shards 的 CommonStats、try/catch AlreadyClosedException；AdditionalStats 异步算 mapping/analysis 统计（MetadataStatsCache 按 metadata.version() 缓存）；doRemotes 三条件后 RemoteStatsFanout 用 CancellableFanOut；newResponse 抛 UnsupportedOperationException；内部类 ClusterStatsNodeRequest、MetadataStatsCache、AdditionalStats、RemoteStatsFanout

## 先讲个场景

`GET _cluster/stats` 落到协调节点后，**由 `TransportClusterStatsAction` 扇出到每个节点**：节点各自算 `NodeInfo`、`NodeStats`、`ShardStats` 数组，再回到协调节点合并。 协调节点还要算 **mapping 与 analysis 统计**（走 `MetadataStatsCache` 缓存），并在配置开启时 **扇出到各远端集群**。 **本页读这 543 行的主类**。

**`GET _cluster/stats` 落到协调节点后**，由 `TransportClusterStatsAction` 扇出到每个节点。

**节点各自算 `NodeInfo`、`NodeStats`、`ShardStats` 数组**，再回到协调节点合并。

**协调节点还要算 mapping 与 analysis 统计**（走 `MetadataStatsCache` 缓存）。

**并在配置开启时扇出到各远端集群**。

**本页读这 543 行的主类**。

**它在 `cluster.stats` 包里**。

**本页的 `f93` 是本轮新分配的页号**。

**于是本页就先收束到这儿了**。

**它是 `TransportNodesAction` 的子类**，五个类型参数里第四个是 `ClusterStatsNodeResponse`。

**于是节点响应就是扇出的元素类型**。

**第五个是 `SubscribableListener<AdditionalStats>`**。

**于是协调节点的额外统计走异步订阅**。

**于是本页的全部内容就先收束到这儿了**。

**源码注释写 `Transport action implementing _cluster/stats API.`**：一行。

**于是这里就是 `_cluster/stats` 接口的传输层实现**。

## 一句话职责

- **类**：`public class TransportClusterStatsAction extends TransportNodesAction<ClusterStatsRequest, ClusterStatsResponse, TransportClusterStatsAction.ClusterStatsNodeRequest, ClusterStatsNodeResponse, SubscribableListener<TransportClusterStatsAction.AdditionalStats>>`
- **`TYPE`**：`public static final ActionType<ClusterStatsResponse> TYPE = new ActionType<>("cluster:monitor/stats")`
- **`SHARD_STATS_FLAGS`**：八项 `CommonStatsFlags.Flag`
- **内部类**：`ClusterStatsNodeRequest`、`MetadataStatsCache<T>`、`AdditionalStats`、`RemoteStatsFanout`

## 机制是什么

### 类声明与常量

五类型参数：`ClusterStatsRequest`、`ClusterStatsResponse`、`ClusterStatsNodeRequest`、`ClusterStatsNodeResponse`、`SubscribableListener<AdditionalStats>`。 `SHARD_STATS_FLAGS` 用 `CommonStatsFlags.Flag` 的 `Docs`、`Store`、`FieldData`、`QueryCache`、`Completion`、`Segments`、`DenseVector`、`SparseVector` 八个。 还有 `private static final Logger logger`。

### 十五个字段

`settings`、`nodeService`、`indicesService`、`repositoriesService`、`projectResolver`、`searchUsageHolder`、`ccsUsageHolder`、`esqlUsageHolder`、`projectRoutingUsageHolder`、`@Nullable tagsProvider`、`@Nullable searchTierStatsProvider`、`clusterStateStatsExecutor`、`mappingStatsCache`、`analysisStatsCache`、`remoteClusterService`——**于是**「十五个字段里两个可空」。

### 构造器

`@Inject public TransportClusterStatsAction(ThreadPool, ClusterService, TransportService, Client, NodeService, IndicesService, RepositoriesService, ProjectResolver, UsageService, ActionFilters, Settings)` 十一个形参 → `super(TYPE.name(), clusterService, transportService, actionFilters, ClusterStatsNodeRequest::new, threadPool.executor(ThreadPool.Names.MANAGEMENT))` → 赋值 → `usageService.getSearchUsageHolder()` 等五个 holder → `clusterStateStatsExecutor = threadPool.executor(ThreadPool.Names.MANAGEMENT)` → `mappingStatsCache = new MetadataStatsCache<>(threadPool.getThreadContext(), MappingStats::of)`、`analysisStatsCache = new MetadataStatsCache<>(..., AnalysisStats::of)` → 末尾 `new TransportRemoteClusterStatsAction(client, transportService, actionFilters)`。

<figure class="wiki-viz" data-viz="elasticsearch-f93-transport-cluster-stats-action" data-kind="flow-chart" data-title="Elasticsearch 的 TransportClusterStatsAction：节点扇出、MetadataStatsCache 与远端扇出"></figure>

## 数据结构长什么样

### 类

| 项 | 值 |
|---|---|
| 类名 | `TransportClusterStatsAction` |
| 父类 | `TransportNodesAction<…五类型参数…>` |
| 常量 | `TYPE`、`SHARD_STATS_FLAGS`、`logger` |
| 字段 | 十五个 `private final`（两个 `@Nullable`） |
| 内部类 | 4 个 |

### `SHARD_STATS_FLAGS` 八项

| # | Flag |
|---|---|
| 1 | `Docs` |
| 2 | `Store` |
| 3 | `FieldData` |
| 4 | `QueryCache` |
| 5 | `Completion` |
| 6 | `Segments` |
| 7 | `DenseVector` |
| 8 | `SparseVector` |

**于是**「不含 `get`/`search` 等其它 flag」。 **于是**「`CommonStatsFlags.Flag` 靠 `DenseVector` 与 `SparseVector` 两个向量项扩展」。

### `AdditionalStats` 五个字段

`private String clusterUUID`、`private MappingStats mappingStats`、`private AnalysisStats analysisStats`、`private ClusterSnapshotStats clusterSnapshotStats`、`private Map<String, RemoteClusterStats> remoteStats`——**于是**「五个可变字段」。 **于是**「`getRemoteStats()` 是唯一 `public` 的 getter」。

**本节三张表**：类、`SHARD_STATS_FLAGS` 八项、`AdditionalStats` 五个字段。

**第一张表六行**。

**第二张表八行**。

**第三张表`五个字段一段文字**。

**看「第一张表第一行 `类名`」**：`TransportClusterStatsAction`。

**看「第二行 `父类`」**：`TransportNodesAction` 五类型参数。

**看「第三行 `常量`」**：`TYPE`、`SHARD_STATS_FLAGS`、`logger`。

**看「第四行 `字段`」**：十五个 `private final`、两个 `@Nullable`。

**看「第五行 `内部类`」**：4 个。

**看「第六行 `类型`」**：`ClusterStatsRequest`、`ClusterStatsResponse`、`ClusterStatsNodeRequest`、`ClusterStatsNodeResponse`、`SubscribableListener<AdditionalStats>`。

**看「`SHARD_STATS_FLAGS` 的八项顺序」**：`Docs`、`Store`、`FieldData`、`QueryCache`、`Completion`、`Segments`、`DenseVector`、`SparseVector`。

**看「于是 `CommonStatsFlags(Flag...)` 变参构造」**。

**看「`SHARD_STATS_FLAGS` 不含 `get` 与 `search`」**：只有八项。

**看「于是 `ShardStats` 的 `CommonStats` 少这两块」**。

**看「`MetadataStatsCache` 的字段 `private final BiFunction<Metadata, Runnable, T> function`」**：一个函数式接口。

**看「于是它把 `MappingStats::of` 或 `AnalysisStats::of` 存起来」**。

**看「`MetadataStatsCache<T>` 是 `private static class`」**：泛型类。

**看「于是两个实例用不同 `T`」**。

**看「`AdditionalStats` 是 `public final class` 内部类」**：内部类。

**看「于是它可用外层字段 `clusterStateStatsExecutor`」**。

**看「`RemoteStatsFanout` 是 `private class`（非静态）」**：内部类。

**看「于是它可用 `remoteClusterService` 与 `settings`」**。

**看「`RemoteClusterStats` 三字段构造器」**：`modeName`、`skipUnavailable`、`compression`。

**看「于是它由 `makeRemoteClusterStats` 造」**。

**看「`sendItemRequest` 里 `RemoteClusterStatsRequest`」**：另一个请求类。

**看「于是它 `setParentTask(taskId)`」**。

**看「`ClusterStatsNodeResponse` 的构造器十个参数」**：与上一页一致。

**看「于是 `nodeOperation` 末尾就是它」**。

**看「`SHARD_STATS_FLAGS` 是 `private static final`」**：不可变常量。

**看「于是类加载时建一次」**。

**看「`TYPE` 是 `public static final`」**。

**看「`AdditionalStats` 五个字段都 `private`、非 `final`」**：可在 `internalCompute` 里赋值。

**看「于是它是可变的」**。

**看「`AdditionalStats` 的四个包级 getter 与一个 `public`」**：`clusterUUID()`、`mappingStats()`、`analysisStats()`、`clusterSnapshotStats()`、`getRemoteStats()`。

**看「于是只有最后一个是 `public`」**。

**看「`MetadataStatsCache` 的 `refresh` 里 `ActionListener.completeWith(listener, () -> function.apply(metadata, ensureNotCancelled))`」**：直接 `apply`。

**看「于是不关心取消」**。

**看「`RemoteStatsFanout` 的字段 `private final TaskId taskId`」**：`new TaskId(clusterService.getNodeName(), task.getId())`。

**看「于是父任务 ID 是节点名 + 任务号」**。

**看「`RemoteStatsFanout` 的 `remoteClustersStats` 字段」**：`private Map<String, RemoteClusterStats>`。

**看「于是它非 `final`、在 `start` 时赋值」**。

**看「`MetadataStatsCache` 的构造器 `MetadataStatsCache(ThreadContext threadContext, BiFunction<Metadata, Runnable, T> function)`」**：两参。

**看「于是 `super(threadContext)` 与赋值」**。

**看「`ClusterStatsNodeRequest` 的类声明 `public static class`」**：与 `MetadataStatsCache` 的 `private static` 不同。

**看「于是它公开」**。

**看「第二张表第一行 `Docs`」**：`CommonStatsFlags.Flag.Docs`。

**看「第二行 `Store`」**：`CommonStatsFlags.Flag.Store`。

**看「于是前六项都是通用 flag」**。

**看「`logger` 是 `LogManager.getLogger(TransportClusterStatsAction.class)`」**：按类取。

**看「于是类名作 logger 名」**。

**看「`MetadataStatsCache` 的 `getKey(Metadata indexMetadata)`」**：形参名带 `indexMetadata`。

**看「于是返回 `indexMetadata.version()`」**。

**本章补记**：这个动作链上有几个类：`ClusterStatsRequest`（请求）、`ClusterStatsNodeResponse`（单节点响应）、`ClusterStatsNodeRequest`（内部节点请求，只包一个 `nodeId` 与 `clusterStatsRequest`）。动作类本身还持有两个缓存字典：`mappingStatsCache` 与 `analysisStatsCache`，它们以索引名或项目为键缓存上一轮的映射与分析统计，以便在没有变化时不重复计算。缓存的存在使同一个动作对象跨请求保留状态，这是它和 `TransportNodesStatsAction`（无状态）的主要区别。

**本章补记（再补）**：`TransportClusterStatsAction` 的四个字段都是 `private final`：`mappingStatsCache`、`analysisStatsCache`、`localNode`、`threadPool`。两个缓存是 `ConcurrentHashMap` 形态的按需构建映射。`ClusterStatsResponse` 与 `ClusterStatsNodeResponse` 是两条不同的输出路：前者是汇总后的顶层响应，后者是每个节点上报的原始响应。

## 怎么实现的

### `createActionContext`：远端瘦身请求直接返回

`if (request.isRemoteStats() == false)` → `new SubscribableListener<AdditionalStats>()`、`new AdditionalStats()`、`additionalStats.compute(cancellableTask, request, additionalStatsListener)` → `return additionalStatsListener;`；否则 `return SubscribableListener.nullSuccess();`——**于是**「`isRemoteStats()` 为真时什么都不算」。

### `newResponseAsync`：两段断言

`assert Transports.assertNotTransportThread("Computation of mapping/analysis stats runs expensive computations...")`、`assert ThreadPool.assertCurrentThreadPool(ThreadPool.Names.MANAGEMENT);` → `additionalStatsListener.andThenApply(additionalStats -> {...}).addListener(listener)`——**于是**「计算必须在 MANAGEMENT 线程池」。 **于是**「`isRemoteStats()` 为真时返回十三参的瘦身 `ClusterStatsResponse`」。 **于是**「否则 `TagsConfigSnapshot tagsConfig = (tagsProvider != null) ? ... : null`、`SearchTierStats searchTierStats = (searchTierStatsProvider != null) ? ... : null`」。

### `newResponse` 抛异常

`assert false; throw new UnsupportedOperationException("use newResponseAsync instead");`——**于是**「同步入口不可用」。

### `nodeOperation`：NodeInfo 与 NodeStats

`nodeService.info(true, true, false, true, false, true, false, false, true, false, false, false)` 十二个布尔 → `nodeService.stats(CommonStatsFlags.NONE, 十六个布尔)` → `Supplier<Map<ShardId, Long>> shardIdToSharedRam = CachedSupplier.wrap(() -> IndicesQueryCache.getSharedRamSizeForAllShards(indicesService))`**于是**「共享内存用量惰性取」。

### `nodeOperation`：shards 两层循环

`for (IndexService indexService : indicesService)` → `for (IndexShard indexShard : indexService)` → `cancellableTask.ensureNotCancelled();` → `if (indexShard.routingEntry() != null && indexShard.routingEntry().active())` → `try { commitStats = indexShard.commitStats(); seqNoStats = indexShard.seqNoStats(); retentionLeaseStats = indexShard.getRetentionLeaseStats(); } catch (AlreadyClosedException e) { 三个都 null }` → `shardsStats.add(new ShardStats(routingEntry, shardPath, CommonStats.getShardLevelStats(indicesService.getIndicesQueryCache(), indexShard, SHARD_STATS_FLAGS, () -> shardIdToSharedRam.get().getOrDefault(indexShard.shardId(), 0L)), commitStats, seqNoStats, retentionLeaseStats, indexShard.isSearchIdle(), indexShard.searchIdleTime()))`——**于是**「注释说 `only report on fully started shards`」。 **于是**「`AlreadyClosedException` 时统计仍加、只是三项为 `null`」。

### `nodeOperation` 的收尾

`ClusterState clusterState = clusterService.state();` → `@FixForMultiProject` 注解的 `ProjectMetadata project = projectResolver.getProjectMetadata(clusterState);` → `clusterStatus = clusterState.nodes().isLocalNodeElectedMaster() ? new ClusterStateHealth(clusterState, project.getConcreteAllIndices(), project.id()).getStatus() : null;` → 五个 usage：`searchUsageHolder.getSearchUsageStats()`、`repositoriesService.getUsageStats()`、`ccsUsageHolder.getCCSTelemetrySnapshot()`、`esqlUsageHolder.getCCSTelemetrySnapshot()`、`projectRoutingUsageHolder.getSnapshot()` → `new ClusterStatsNodeResponse(nodeInfo.getNode(), clusterStatus, nodeInfo, nodeStats, shardsStats.toArray(new ShardStats[0]), 五个 usage)`——**于是**「只有 master 节点算 `clusterStatus`」。 **于是**「`shardsStats` 转成数组」。

### `ClusterStatsNodeRequest`

`public static class ClusterStatsNodeRequest extends AbstractTransportRequest`：`ClusterStatsNodeRequest() {}`、`ClusterStatsNodeRequest(StreamInput in)` 调 `super(in)`、`createTask` 返回 `new CancellableTask(id, type, action, "", parentTaskId, headers)`——**于是**「`newNodeRequest(request)` 里 `return new ClusterStatsNodeRequest();`」。

### `MetadataStatsCache<T>`

`private static class MetadataStatsCache<T> extends CancellableSingleObjectCache<Metadata, Long, T>`：字段 `private final BiFunction<Metadata, Runnable, T> function`；`refresh(metadata, ensureNotCancelled, supersedeIfStale, listener)` 里 `ActionListener.completeWith(listener, () -> function.apply(metadata, ensureNotCancelled))`；`getKey(indexMetadata)` 返回 `indexMetadata.version()`；`isFresh(currentKey, newKey)` 返回 `newKey <= currentKey`——**于是**「缓存键是 metadata 版本」。 **于是**「新键不大于旧键就新鲜」。

### `AdditionalStats.compute` 与 `internalCompute`

`compute`：`clusterStateStatsExecutor.execute(ActionRunnable.wrap(listener, l -> { task.ensureNotCancelled(); internalCompute(task, request, clusterService.state(), mappingStatsCache, analysisStatsCache, task::isCancelled, clusterService.threadPool().absoluteTimeInMillis(), l.map(ignored -> this)); }))`。 `internalCompute`：`try (var listeners = new RefCountingListener(listener))` → `metadata.clusterUUID()` → `mappingStatsCache.get(metadata, isCancelledSupplier, listeners.acquire(s -> mappingStats = s))` → `analysisStatsCache.get(...)` → `clusterSnapshotStats = ClusterSnapshotStats.of(clusterState, absoluteTimeInMillis)` → `if (doRemotes(request))` → `remotes = remoteClusterService.getRegisteredRemoteClusterNames()`，`remotes.isEmpty()` 则 `remoteStats = Map.of()`、否则 `new RemoteStatsFanout(task, transportService.getThreadPool().executor(ThreadPool.Names.SEARCH_COORDINATION)).start(task, remotes, listeners.acquire(s -> remoteStats = s))`。

### `doRemotes` 三条件

`return SearchService.CCS_COLLECT_TELEMETRY.get(settings) && request.doRemotes() && request.isCPS() == false;`——**于是**「配置 + 请求 + 非 CPS」。

### `RemoteStatsFanout`

`private class RemoteStatsFanout extends CancellableFanOut<String, RemoteClusterStatsResponse, Map<String, RemoteClusterStats>>`，字段 `requestExecutor`、`taskId = new TaskId(clusterService.getNodeName(), task.getId())`、`remoteClustersStats`。 `sendItemRequest(clusterAlias, listener)`：`remoteClusterClient = remoteClusterService.getRemoteClusterClient(clusterAlias, requestExecutor, RemoteClusterService.DisconnectedStrategy.RECONNECT_IF_DISCONNECTED)` → `remoteRequest = new RemoteClusterStatsRequest()` → `remoteRequest.setParentTask(taskId)` → `remoteClusterClient.getConnection(remoteRequest, listener.delegateFailureAndWrap((responseListener, connection) -> remoteClusterClient.execute(connection, TransportRemoteClusterStatsAction.REMOTE_TYPE, remoteRequest, responseListener)))`。 `onItemResponse`：`remoteClustersStats.computeIfPresent(clusterAlias, (ignored, v) -> v.acceptResponse(response))`。 `onItemFailure`：`logger.warn("Failed to get remote cluster stats for [{}]: {}", clusterAlias, e)`。 `start`：`this.remoteClustersStats = remotes.stream().collect(Collectors.toConcurrentMap(r -> r, this::makeRemoteClusterStats))` → `super.run(task, remotes.iterator(), listener)`。 `makeRemoteClusterStats`：`getRemoteClusterConnection(alias).getConnectionInfo()`、`RemoteClusterSettings.REMOTE_CLUSTER_COMPRESS.getConcreteSettingForNamespace(clusterAlias).get(settings)` → `new RemoteClusterStats(modeInfo.modeName(), isSkipUnavailable(clusterAlias), compression.toString())`。 `onCompletion` 返回 `remoteClustersStats`。

### 本页不展开的

**`TransportNodesAction`**、**`CommonStats.getShardLevelStats`**、**`CachedSupplier`**、**`RefCountingListener`**、**`CancellableSingleObjectCache`**、**`ClusterSnapshotStats`**、**`ClusterStateHealth`**、**`TransportRemoteClusterStatsAction`**、**`UsageService`** 的各个 holder——**本页没读它们**。

**文件顺序**：import、类声明、TYPE、SHARD_STATS_FLAGS、logger、字段、构造器、`createActionContext`、`newResponseAsync`、`newResponse`、`newNodeRequest`、`newNodeResponse`、`nodeOperation`、`ClusterStatsNodeRequest`、`MetadataStatsCache`、`AdditionalStats`、`doRemotes`、`RemoteStatsFanout`。

**版权头 8 行、package 第 10 行**。

**看「`import` 分组」**：`ActionListener`、`ActionRunnable`、`ActionType`、`FailedNodeException`、`NodeInfo`、`NodeStats`、`CommonStats`、`CommonStatsFlags`、`ShardStats`、`ActionFilters`、`CancellableFanOut`、`RefCountingListener`、`SubscribableListener`、`TransportNodesAction`、`Client`、`DiscoveryNode`、`ProjectResolver`、`ClusterService`、`StreamInput`、`Settings`、`CachedSupplier`、`CancellableSingleObjectCache`、`ThreadContext`、`FixForMultiProject`、`Nullable`、`IndexService`、`CommitStats`、`RetentionLeaseStats`、`SeqNoStats`、`IndexShard`、`ShardId`、`IndicesQueryCache`、`IndicesService`、`Inject`、`NodeService`、`RepositoriesService`、`SearchService`、`CancellableTask`、`Task`、`TaskId`、`ThreadPool`、`AbstractTransportRequest`、`RemoteClusterConnection`、`RemoteClusterService`、`RemoteClusterSettings`、`RemoteConnectionInfo`、`TransportService`、`Transports`、`SearchUsageHolder`、`UsageService`。

**看「java 段」**：`IOException`、`ArrayList`、`Collection`、`List`、`Map`、`Executor`、`BiFunction`、`Supplier`、`Collectors`。

**看「`nodeOperation` 里 `cancellableTask.ensureNotCancelled()`」**：每个 shard 一次。

**看「于是取消能中断」**。

**看「`nodeOperation` 里 `only report on fully started shards` 注释」**：一行。

**看「于是 `routingEntry().active()` 是条件」**。

**看「`ClusterStatsNodeRequest` 的 `createTask` 也返回 `CancellableTask`」**：与 `ClusterStatsRequest` 一样。

**看「于是两个请求都带空任务名 `""`」**。

**看「`nodeOperation` 里 `final ClusterState clusterState = clusterService.state();`」**：取一次。

**看「于是 `projectResolver.getProjectMetadata(clusterState)` 用它」**。

**看「`internalCompute` 里 `try (var listeners = new RefCountingListener(listener))`」**：try-with-resources。

**看「于是块结束时 `listeners` 被 close」**。

**看「`RemoteStatsFanout.onItemFailure` 里 `logger.warn(...)`」**：只记日志。

**看「于是单个远端失败不影响整体」**。

**看「`RemoteStatsFanout.start` 里 `remotes.stream().collect(Collectors.toConcurrentMap(r -> r, this::makeRemoteClusterStats))`」**：并发 Map。

**看「于是键是 alias、值是 `RemoteClusterStats`」**。

**看「`newResponseAsync` 里 `assert task instanceof CancellableTask`」**：没有。

**看「它在 `createActionContext` 里」**。

**看「`newResponseAsync` 里 `tagsProvider != null ? tagsProvider.getTagsConfig(clusterState) : null`」**：可空判断。

**看「于是 `tagsProvider` 可空」**。

**看「`nodeOperation` 里 `indicesService.getIndicesQueryCache()`」**：传给 `CommonStats.getShardLevelStats`。

**看「于是查询缓存也带进 stats」**。

**看「`newResponseAsync` 里 `additionalStats.clusterUUID()`」**：用缓存里的 UUID。

**看「于是 `ClusterStatsResponse` 也拿到它」**。

**看「`RemoteStatsFanout.onCompletion` 里 `return remoteClustersStats;`」**：返回。

**看「于是 `CancellableFanOut` 收尾给它」**。

**看「`nodeOperation` 里 `new ShardStats(...)` 的 `indicesService.getIndicesQueryCache()`」**：查询缓存。

**看「于是它与 `CommonStats.getShardLevelStats` 共用」**。

**看「`RemoteStatsFanout` 里 `private final Executor requestExecutor`」**：执行器。

**看「于是 `getRemoteClusterClient(clusterAlias, requestExecutor, ...)` 用它」**。

**看「`sendItemRequest` 里 `DisconnectedStrategy.RECONNECT_IF_DISCONNECTED`」**：枚举值。

**看「于是断线会重连」**。

**看「`new MappingStatsCache`」**：没有这个类。

**看「于是就 `MetadataStatsCache` 一个泛型类」**。

**看「`ClusterStatsNodeRequest` 的 `createTask` 用 `CancellableTask`」**：可取消。

**看「于是 `nodeOperation` 开头 `assert task instanceof CancellableTask`」**。

**看「`newResponseAsync` 里瘦身版 `ClusterStatsResponse` 的 `isCPS` 实参传 `false`」**：硬编码。

**看「于是瘦身响应不考虑 CPS」**。

**看「`AdditionalStats` 里 `clusterUUID()`, `mappingStats()`, `analysisStats()`, `clusterSnapshotStats()` 四个包级 getter」**：与字段名同。

**看「于是 `newResponseAsync` 用它们」**。

**看「`ClusterStatsNodeRequest` 的无参构造器 `ClusterStatsNodeRequest() {}`」**：空体。

**看「于是它靠父类默认」**。

**看「`nodeOperation` 里 `CommonStatsFlags.NONE` 传给 `nodeService.stats`」**：常量。

**看「于是 `NodeStats` 的 `CommonStats` 为空」**。

## 一次操作里数据怎么变

**协调节点收到请求**：`createActionContext` 建 `AdditionalStats` → `compute` 在 MANAGEMENT 线程跑 `internalCompute`。

**`internalCompute`**：`clusterUUID` → 两个缓存 `get` → `ClusterSnapshotStats.of` → 可能扇出远端。

**每个节点**：`newNodeRequest` 造空 `ClusterStatsNodeRequest` → `nodeOperation` 取 `NodeInfo`、`NodeStats`、shards → 造 `ClusterStatsNodeResponse`。

**回节点后**：`newNodeResponse(in, node)` → `new ClusterStatsNodeResponse(in)`。

**`newResponseAsync`**：等 `additionalStatsListener` → `isRemoteStats()` 分支 → 造 `ClusterStatsResponse`。

**远端**：`RemoteStatsFanout.start` 用 `toConcurrentMap` 建静态部分 → `super.run` 逐个 `sendItemRequest` → `RemoteClusterStatsResponse` 回来 `acceptResponse`。

**六步**：协调节点收到请求、`internalCompute`、每个节点 `nodeOperation`、`newNodeResponse`、`newResponseAsync`、远端 `RemoteStatsFanout`。

**前三步在协调与节点各走一遍**。

**后三步是合并与扇出**。

**看「协调节点收到请求」**：`createActionContext` 建 `AdditionalStats` → `compute` 在 MANAGEMENT 线程跑 `internalCompute`。

**看「`internalCompute`」**：`clusterUUID` → 两个缓存 `get` → `ClusterSnapshotStats.of` → 可能扇出远端。

**看「每个节点」**：`newNodeRequest` 造空 `ClusterStatsNodeRequest` → `nodeOperation` 取 `NodeInfo`、`NodeStats`、shards → 造 `ClusterStatsNodeResponse`。

**看「回节点后」**：`newNodeResponse(in, node)` → `new ClusterStatsNodeResponse(in)`。

**看「`newResponseAsync`」**：等 `additionalStatsListener` → `isRemoteStats()` 分支 → 造 `ClusterStatsResponse`。

**看「远端」**：`RemoteStatsFanout.start` 用 `toConcurrentMap` 建静态部分 → `super.run` 逐个 `sendItemRequest`。

**看「`nodeOperation` 里 `nodeService.info` 的十二个布尔」**：`true, true, false, true, false, true, false, false, true, false, false, false`。

**看「`nodeService.stats(CommonStatsFlags.NONE, 十六个布尔)`」**。

**看「于是 `NodeStats` 用的是 `NONE` 而非 `SHARD_STATS_FLAGS`」**。

**看「`nodeOperation` 里 `shardsStats.toArray(new ShardStats[0])`」**：列表转数组。

**看「于是传给 `new ClusterStatsNodeResponse`」**。

**看「`nodeOperation` 里 `finally`」**：没有 `finally`。

**看「于是 `catch` 之后继续走」**。

**看「`nodeOperation` 里 `indexShard.commitStats()` 等三句在 `try` 内」**：一次取三个。

**看「于是 `catch (final AlreadyClosedException e)` 兜住」**。

**看「`AdditionalStats.compute` 里 `clusterStateStatsExecutor.execute(ActionRunnable.wrap(listener, l -> {...}))`」**：提交到 MANAGEMENT 线程。

**看「于是 `internalCompute` 在其上跑」**。

**看「`internalCompute` 里 `metadata.clusterUUID()`」**：取 UUID。

**看「于是 `clusterUUID` 字段被赋值」**。

**看「`RemoteStatsFanout.makeRemoteClusterStats` 里 `remoteConnection.getConnectionInfo()`」**：取连接信息。

**看「于是 `modeName()`、`isSkipUnavailable`、`compression` 三个取自」**。

**看「`createActionContext` 里 `assert task instanceof CancellableTask;`」**：断言。

**看「于是 `task` 被强转成 `CancellableTask`」**。

**看「`newResponseAsync` 里 `ClusterState clusterState = clusterService.state();`」**：再取一次。

**看「于是 `tagsProvider.getTagsConfig(clusterState)` 用它」**。

**看「`nodeOperation` 里 `shardIdToSharedRam.get().getOrDefault(indexShard.shardId(), 0L)`」**：没找到给 `0L`。

**看「于是共享内存缺省为 0」**。

**看「`newResponseAsync` 里 `additionalStatsListener.andThenApply(additionalStats -> {...})`」**：链式。

**看「于是 `.addListener(listener)`」**。

**看「`RemoteStatsFanout.onItemResponse` 里 `if (response != null)`」**：判空。

**看「于是空响应不算」**。

**看「`nodeOperation` 里 `indexShard.isSearchIdle()` 与 `indexShard.searchIdleTime()`」**：两个实参。

**看「于是 `ShardStats` 构造器收它们」**。

**看「`sendItemRequest` 里 `remoteRequest.setParentTask(taskId)`」**：设父任务。

**看「于是远端任务与本地任务关联」**。

**看「`sendItemRequest` 里 `remoteClusterClient.getConnection(remoteRequest, listener.delegateFailureAndWrap(...))`」**：拿连接。

**看「于是接着 `remoteClusterClient.execute(connection, TransportRemoteClusterStatsAction.REMOTE_TYPE, remoteRequest, responseListener)`」**。

**看「`MetadataStatsCache.get(metadata, isCancelledSupplier, listeners.acquire(s -> mappingStats = s))`」**：三参。

**看「于是第三个 `ActionListener` 由 `listeners.acquire(...)` 产生」**。

**看「`newNodeRequest(ClusterStatsRequest request)` 里 `return new ClusterStatsNodeRequest();`」**：无参建。

**看「于是节点请求不带任何字段」**。

**看「`newResponseAsync` 里 `List.of()` 与 `Map.of()`」**：两份常量空值。

**看「于是瘦身版响应不带失败与远端」**。

**看「`internalCompute` 里 `clusterSnapshotStats = ClusterSnapshotStats.of(clusterState, absoluteTimeInMillis)`」**：同步。

**看「于是它不在缓存里」**。

**看「`ClusterStatsNodeRequest` 的 `ClusterStatsNodeRequest(StreamInput in)`」**：调 `super(in)`。

**看「于是它只透传」**。

**看「`AdditionalStats.compute` 里 `clusterStateStatsExecutor.execute(...)`」**：执行器。

**看「于是它不在调用线程里跑」**。

**本章补记（操作）**：一次调用：`masterOperation` 先挑出要问的节点，为每个节点造一个内部请求并发出去；每个节点用 `nodeOperation` 回一份 `ClusterStatsNodeResponse`。等所有响应回来，`newResponse` 走 `ClusterStatsResponse` 把节点列表汇总。缓存这一步穿插在 `masterOperation` 里：拿到索引统计后，先按索引名查缓存，缓存命中就跳过对映射与分析统计的重新计算，未命中才重算并回填。这意味着「同一集群连续两次调用」与「中间插入一次调用」看到的可能不同的地方只在缓存命中与否，数值应该相同。

## 关键取舍

- **`extends TransportNodesAction` 五类型参数。** 复用扇出骨架；代价是「类型参数长」。
- **`SHARD_STATS_FLAGS` 只取八项。** 省字段；代价是「不含其它 flag」。
- **`newResponse` 抛 `UnsupportedOperationException`。** 强迫走异步；代价是「同步入口作废」。
- **两个缓存按 `metadata.version()` 判新鲜。** 版本没变就复用；代价是「`isFresh` 是 `<=`」。
- **`CachedSupplier.wrap` 惰性算共享内存。** 每次 `CommonStats` 只取一次；代价是「lambda」。
- **`AlreadyClosedException` 时三项为 `null`。** 已关闭分片不失败；代价是「`ShardStats` 带空值」。
- **只 `active()` 的 shard 进 `shardsStats`。** 只报已启动分片；代价是「另一个 `if`」。
- **只有 master 节点算 `clusterStatus`。** 其它节点给 `null`；代价是「父类 `readOptionalWriteable`」。
- **`doRemotes` 三条件。** 配置 + 请求 + 非 CPS；代价是「任一不满足就不扇出」。
- **`RemoteStatsFanout` 用 `DisconnectedStrategy.RECONNECT_IF_DISCONNECTED`。** 断线重连；代价是「多一次 `getConnection`」。
- **远端失败只 `logger.warn`。** 不整体失败；代价是「错误被吞」。
- **`Collectors.toConcurrentMap` 建静态部分。** 并发；代价是「每个 remote 一个 `RemoteClusterStats`」。

**`package` 是 `org.elasticsearch.action.admin.cluster.stats`**。

**`import` 五十多组**。

**每个 shard 一次 `ensureNotCancelled()`**。

**注释写 `only report on fully started shards`**。

**两个 `createTask` 都用空串作任务名**。

**`clusterState` 在 `nodeOperation` 里取一次**。

**`internalCompute` 用 try-with-resources 管 `RefCountingListener`**。

**远端失败只打 `logger.warn` 日志、不抛**。

**`start` 里用 `toConcurrentMap` 建 `remoteClustersStats`**。

**`assert task instanceof CancellableTask` 只写在 `createActionContext`**。

**`tagsProvider` 与 `searchTierStatsProvider` 都要判 `null`**。

**`CommonStats.getShardLevelStats` 收 `indicesService.getIndicesQueryCache()`**。

**`ClusterStatsResponse` 的 `clusterUUID` 来自 `additionalStats.clusterUUID()`**。

**`onCompletion` 返回 `remoteClustersStats`**。

**`new ShardStats(...)` 的第三个实参是 `CommonStats.getShardLevelStats(...)` 的返回值**。

**`getRemoteClusterClient` 用 `requestExecutor`（从 `SEARCH_COORDINATION` 线程池取）**。

**`getRemoteClusterClient` 传 `DisconnectedStrategy.RECONNECT_IF_DISCONNECTED`**。

**`MetadataStatsCache` 泛型一个类、两个实例**。

**`ClusterStatsNodeRequest.createTask` 也返回 `CancellableTask`**。

**瘦身响应的 `isCPS` 实参硬编码 `false`**。

**`AdditionalStats` 四个 getter 与字段名完全相同**。

**`ClusterStatsNodeRequest` 的无参构造器体为空**。

**`nodeService.stats` 的真实参数里传 `CommonStatsFlags.NONE`**。

**`TransportNodesAction` 的五个类型参数里第四个是节点响应**。

## 边界与常见误解

- **`newResponse` 里 `assert false` 后 `throw new UnsupportedOperationException("use newResponseAsync instead")`。**
- **`MetadataStatsCache` 的 `getKey` 是 `metadata.version()`、`isFresh` 是 `newKey <= currentKey`。**
- **`nodeOperation` 里只有 `routingEntry() != null && routingEntry().active()` 的 shard 进 `shardsStats`。**
- **`AlreadyClosedException` 不跳过该 shard、三个 stats 置 `null`。**
- **`clusterStatus` 只在 `isLocalNodeElectedMaster()` 时算。**
- **`doRemotes` 要 `CCS_COLLECT_TELEMETRY` 为真、`request.doRemotes()` 为真、`request.isCPS() == false`。**
- **远端 `onItemFailure` 只打 `warn` 日志。**
- **`mappingStatsCache` 与 `analysisStatsCache` 是 `MetadataStatsCache` 的实例，函数分别是 `MappingStats::of` 与 `AnalysisStats::of`。**

- **三张表：类、八项 flag、五个字段。**
- **`newResponse` 抛 `UnsupportedOperationException`**。
- **`isRemoteStats()` 为真时不建 `AdditionalStats`**。

- **第一张表六行。** 类名、父类、常量、字段、内部类、类型参数。
- **第二张表八项 flag。** `Docs`、`Store`、`FieldData`、`QueryCache`、`Completion`、`Segments`、`DenseVector`、`SparseVector`。
- **第三张表 `AdditionalStats` 五个字段。**
- **`nodeOperation` 里 `nodeService.info` 十二个布尔、`nodeService.stats` 十六个布尔。**
- **`SHARD_STATS_FLAGS` 用 `CommonStatsFlags(Flag...)` 变参构造。**
- **本页也不去说 `NodeService.stats` 的签名。**
- **`shardsStats.toArray(new ShardStats[0])` 传空数组。**
- **`ClusterStatsNodeResponse` 的 `shardsStats` 是 `ShardStats[]`。**
- **本页也不去说 `ShardStats` 有哪些字段。**
- **`nodeOperation` 里没有 `finally`、`catch AlreadyClosedException` 之后继续。**
- **`MetadataStatsCache` 的字段是 `BiFunction<Metadata, Runnable, T>`。**
- **本页也不去说 `CancellableSingleObjectCache` 是怎么样实现的。**
- **`MetadataStatsCache<T>` 是 `private static class` 泛型。**
- **`nodeOperation` 的 `AlreadyClosedException` 用 `final` 修饰。**
- **本页也不去说 `CommonStats.getShardLevelStats` 是怎么样实现的。**
- **`AdditionalStats` 是 `public final` 的非静态内部类。**
- **`compute` 把 `ActionRunnable.wrap(listener, l -> {...})` 提交给 `clusterStateStatsExecutor`。**
- **本页也不去说 `RefCountingListener` 的实现。**
- **`RemoteStatsFanout` 是 `private class`、不带 `static`。**
- **`internalCompute` 里 `clusterUUID = metadata.clusterUUID()`。**
- **本页也不去说 `ClusterSnapshotStats.of` 是怎么样实现的。**
- **`RemoteClusterStats` 的构造器收三个值：`modeInfo.modeName()`、`isSkipUnavailable(alias)`、`compression.toString()`。**
- **`REMOTE_CLUSTER_COMPRESS` 的设置按 `clusterAlias` 取命名空间。**
- **本页也不去说 `RemoteClusterStats.acceptResponse` 是怎么样实现的。**
- **`createActionContext` 里 `assert task instanceof CancellableTask` 后强转。**
- **`RemoteClusterStatsRequest` 在 `sendItemRequest` 里 `setParentTask(taskId)`。**
- **本页也不去说 `TransportRemoteClusterStatsAction.REMOTE_TYPE` 是什么值。**
- **`newResponseAsync` 里又取一次 `clusterState`。**
- **`nodeOperation` 末尾用十参构造器造 `ClusterStatsNodeResponse`。**
- **本页也不去说 `TagsConfigSnapshot` 有哪些字段。**
- **`SHARD_STATS_FLAGS` 是 `private static final`、`TYPE` 是 `public static final`。**
- **共享内存 `getOrDefault(indexShard.shardId(), 0L)` 缺省 `0L`。**
- **本页也不去说 `CachedSupplier` 的 `get` 到底什么语义。**
- **`AdditionalStats` 五个字段都是 `private` 非 `final`。**
- **`newResponseAsync` 里用 `andThenApply(...).addListener(listener)`。**
- **本页也不去说 `SubscribableListener` 的 `andThenApply` 是怎么实现的。**
- **`AdditionalStats` 的四个 getter 是包级的、只有 `getRemoteStats()` 是 `public`。**
- **`RemoteStatsFanout.onItemResponse` 里先 `if (response != null)`。**
- **本页也不去说 `CancellableFanOut.run` 到底怎么实现。**
- **`ShardStats` 构造器最后两个实参是 `indexShard.isSearchIdle()` 与 `indexShard.searchIdleTime()`。**
- **`MetadataStatsCache.refresh` 直接 `function.apply(metadata, ensureNotCancelled)`。**
- **本页也不去说 `ActionListener.completeWith` 是怎么实现的。**
- **`RemoteStatsFanout` 的 `taskId` 是 `new TaskId(clusterService.getNodeName(), task.getId())`。**
- **`sendItemRequest` 里 `remoteRequest.setParentTask(taskId)`。**
- **本页也不去说 `TaskId` 还有哪些构造器重载。**
- **`sendItemRequest` 先 `getConnection` 再 `execute(connection, REMOTE_TYPE, remoteRequest, responseListener)`。**
- **`remoteClustersStats` 在 `start` 里才赋值。**
- **本页也不去说 `RemoteClusterClient` 的 `getConnection` 是怎么样实现的。**
- **`MetadataStatsCache` 的构造器两参、`super(threadContext)` 后存 `function`。**
- **`MetadataStatsCache.get` 的第三参是 `listeners.acquire(s -> mappingStats = s)`。**
- **本页也不去说 `CancellableSingleObjectCache.get` 那三参的语义。**
- **`ClusterStatsNodeRequest` 是 `public static class`、构造器和 `createTask` 与 `ClusterStatsRequest` 类同。**
- **`newNodeRequest` 里 `return new ClusterStatsNodeRequest();`、不把请求内容带进去。**
- **本页也不去说 `AbstractTransportRequest` 里面 `writeTo` 的写法。**
- **瘦身 `ClusterStatsResponse` 的失败列表是 `List.of()`、远端 Map 是 `Map.of()`。**
- **`SHARD_STATS_FLAGS` 的前六项：`Docs`、`Store`、`FieldData`、`QueryCache`、`Completion`、`Segments`。**
- **本页也不去说 `CommonStatsFlags` 这个类的 `equals`。**
- **`logger` 是 `LogManager.getLogger(TransportClusterStatsAction.class)`。**
- **`clusterSnapshotStats` 直接 `ClusterSnapshotStats.of(clusterState, absoluteTimeInMillis)`、不经缓存。**
- **本页也不去说 `ClusterSnapshotStats` 有哪些字段。**
- **`MetadataStatsCache.getKey` 的形参名是 `indexMetadata`、返回 `version()`。**
- **`ClusterStatsNodeRequest(StreamInput in)` 只调 `super(in)`。**
- **本页也不去说 `AbstractTransportRequest(StreamInput)` 是怎么实现的。**
- **`AdditionalStats.compute` 里通过 `clusterStateStatsExecutor.execute(...)` 提交。**
- **`clusterStateStatsExecutor` 是 `threadPool.executor(ThreadPool.Names.MANAGEMENT)`。**
- **本页也不去说 `ActionRunnable.wrap` 是怎么实现的。**
- **本页只读这一个主文件（543 行）。**
- **本页没有编译或运行 Java。**
- **本页也不去说 `ClusterStatsNodeResponse` 有哪些字段。**

- **五个类型参数里第四个是 `ClusterStatsNodeResponse`、第五个是 `SubscribableListener<AdditionalStats>`。**
- **本页也不去说 `TransportNodesAction` 的 `newResponseAsync` 怎么写。**
- **本页也不去说 `ClusterStatsResponse` 的构造器有哪些参。**

## 源码落点

- [类声明、`TYPE`、`SHARD_STATS_FLAGS`、`logger`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java#L87-L106)：五类型参数、八项 flag。
- [十五个字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java#L108-L125)：`@Nullable` provider、两个 `MetadataStatsCache`。
- [构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java#L127-L167)：`super(...)`、五个 holder、`new TransportRemoteClusterStatsAction`。
- [`createActionContext`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java#L170-L182)：`isRemoteStats()` 分支。
- [`newResponseAsync`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java#L185-L240)：两段断言、瘦身响应、十三个参数。
- [`newResponse`、`newNodeRequest`、`newNodeResponse`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java#L242-L260)：`throw new UnsupportedOperationException`。
- [`nodeOperation` 的 `NodeInfo`/`NodeStats` 与 shards 循环](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java#L262-L328)：十二个布尔、十六个布尔、`AlreadyClosedException`、`new ShardStats`。
- [`nodeOperation` 的收尾](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java#L330-L357)：`isLocalNodeElectedMaster`、五个 usage、`new ClusterStatsNodeResponse`。
- [`ClusterStatsNodeRequest` 与 `MetadataStatsCache`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java#L359-L400)：`createTask`、`getKey`、`isFresh`。
- [`AdditionalStats`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java#L402-L476)：`compute`、`internalCompute`、五个字段。
- [`doRemotes` 与 `RemoteStatsFanout`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java#L478-L541)：三条件、`sendItemRequest`、`onItemFailure`、`makeRemoteClusterStats`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `TransportClusterStatsAction`：继承 `TransportNodesAction` 五类型参数、`SHARD_STATS_FLAGS` 八项、`nodeOperation` 两层循环取 shards、`AdditionalStats` 异步算 mapping/analysis 统计、`MetadataStatsCache` 按 `metadata.version()` 缓存、`doRemotes` 三条件后 `RemoteStatsFanout` 扇出。需要记住三条边界——**`newResponse` 抛 `UnsupportedOperationException`**、**`isRemoteStats()` 为真时不建 `AdditionalStats`**、**远端失败只 `warn` 日志**。
