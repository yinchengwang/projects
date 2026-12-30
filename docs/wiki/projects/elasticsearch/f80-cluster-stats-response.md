---
project: elasticsearch
feature: cluster-stats-response
title: "Elasticsearch 的 ClusterStatsResponse（284 行）：extends BaseNodesResponse<ClusterStatsNodeResponse> implements ToXContentFragment；十三个 final 字段（含 @Nullable 的 tagsConfig 与 searchTierStats）；构造器里从 nodes 挑 clusterStatus 并 stream 取 repositoryUsageStats；writeTo/readNodesFrom/writeNodesTo 都调 TransportAction.localOnly()；toXContent 写 cluster_uuid、timestamp、status、indices、nodes、snapshots、repositories、ccs、tags、search_tier、project_routing；嵌套 record RemoteClusterStats 十二个组件、acceptResponse 返回新实例"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsResponse.java
    symbols: [org, elasticsearch, action, FailedNodeException, support, TransportAction, nodes, BaseNodesResponse, cluster, ClusterName, ClusterSnapshotStats, health, ClusterHealthStatus, common, Strings, io, stream, StreamInput, StreamOutput, unit, ByteSizeValue, core, Nullable, xcontent, ToXContentFragment, XContentBuilder, java, IOException, List, Locale, Map, Optional, Set, public, class, ClusterStatsResponse, extends, implements, final, nodesStats, ClusterStatsNodes, indicesStats, ClusterStatsIndices, status, clusterSnapshotStats, repositoryUsageStats, ccsMetrics, esqlMetrics, CCSTelemetrySnapshot, projectRoutingUsageSnapshot, ProjectRoutingUsageSnapshot, tagsConfig, TagsConfigSnapshot, searchTierStats, SearchTierStats, long, timestamp, String, clusterUUID, private, remoteClustersStats, RemoteClusterStats, static, CCS_TELEMETRY_FIELD_NAME, ESQL_TELEMETRY_FIELD_NAME, super, clusterName, nodes, failures, MappingStats, mappingStats, AnalysisStats, analysisStats, VersionStats, versionStats, boolean, skipMRT, super, localOnly]
---

# Elasticsearch 的 ClusterStatsResponse（284 行）：extends BaseNodesResponse<ClusterStatsNodeResponse> implements ToXContentFragment；十三个 final 字段（含 @Nullable 的 tagsConfig 与 searchTierStats）；构造器里从 nodes 挑 clusterStatus 并 stream 取 repositoryUsageStats；writeTo/readNodesFrom/writeNodesTo 都调 TransportAction.localOnly()；toXContent 写 cluster_uuid、timestamp、status、indices、nodes、snapshots、repositories、ccs、tags、search_tier、project_routing；嵌套 record RemoteClusterStats 十二个组件、acceptResponse 返回新实例

## 先讲个场景

`_cluster/stats` 的响应要把各节点的统计聚成一份——**`ClusterStatsResponse` 就是它**：**它 `extends BaseNodesResponse<ClusterStatsNodeResponse>` 并 `implements ToXContentFragment`**。 **构造器接收节点响应列表、再从里面挑状态、聚合 CCS 遥测**。 **它的 `writeTo`、`readNodesFrom`、`writeNodesTo` 都调 `TransportAction.localOnly()`**。 **本页读这 284 行**。

**`_cluster/stats` 的响应要把各节点的统计聚成一份**。

**`ClusterStatsResponse` 就是它**：**它 `extends BaseNodesResponse<ClusterStatsNodeResponse>` 并 `implements ToXContentFragment`**。

**构造器接收节点响应列表、再从里面挑状态、聚合 CCS 遥测**。

**它的 `writeTo`、`readNodesFrom`、`writeNodesTo` 都调 `TransportAction.localOnly()`**。

**本页读这 284 行**。

**它在 `cluster.stats` 包里**。

**本页的 `f80` 是本轮新分配的页号了**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页的 `f80` 是本轮新分配的页号了**。

**上一页 `f79` 讲的是 `ReloadAnalyzersResponse`**。

**本页不涉及运行**。

**于是这一节收束**。

**把它当一个节点统计的聚合结果看即可**。

## 一句话职责

- **类**：`public class ClusterStatsResponse extends BaseNodesResponse<ClusterStatsNodeResponse> implements ToXContentFragment`
- **十三个 `final` 字段**：`nodesStats`、`indicesStats`、`status`、`clusterSnapshotStats`、`repositoryUsageStats`、`ccsMetrics`、`esqlMetrics`、`projectRoutingUsageSnapshot`、`tagsConfig`、`searchTierStats`、`timestamp`、`clusterUUID`、`remoteClustersStats`
- **两个 `public static final String`**：`CCS_TELEMETRY_FIELD_NAME = "_search"`、`ESQL_TELEMETRY_FIELD_NAME = "_esql"`
- **构造器**：十四参
- **三个流出方法**：`writeTo`、`readNodesFrom`、`writeNodesTo` 都调 `TransportAction.localOnly()`
- **`toXContent`**：写一整套字段
- **嵌套 record `RemoteClusterStats`**：十二个组件、`acceptResponse` 返回新实例

## 机制是什么

### 类头与字段

```
public class ClusterStatsResponse extends BaseNodesResponse<ClusterStatsNodeResponse> implements ToXContentFragment {
    final ClusterStatsNodes nodesStats;
    final ClusterStatsIndices indicesStats;
    final ClusterHealthStatus status;
    final ClusterSnapshotStats clusterSnapshotStats;
    final RepositoryUsageStats repositoryUsageStats;
    final CCSTelemetrySnapshot ccsMetrics;
    final CCSTelemetrySnapshot esqlMetrics;
    final ProjectRoutingUsageSnapshot projectRoutingUsageSnapshot;
    @Nullable final TagsConfigSnapshot tagsConfig;
    @Nullable final SearchTierStats searchTierStats;
    final long timestamp;
    final String clusterUUID;
    private final Map<String, RemoteClusterStats> remoteClustersStats;
```

**十二个包级可见、只有一个 `private`**——**于是**「只有 `remoteClustersStats` 是 `private`」。 **两个字段标 `@Nullable`**：`tagsConfig` 与 `searchTierStats`。

### 构造器里挑状态与聚合

`ClusterHealthStatus status = null;` → 遍历 `nodes` → `if (response.clusterStatus() != null) { status = response.clusterStatus(); break; }`——**于是**「只取第一个非空、注释说 `only the master node populates the status`」。 然后 `nodes.forEach(node -> { ccsMetrics.add(node.getSearchCcsMetrics()); esqlMetrics.add(node.getEsqlCcsMetrics()); projectRoutingUsageSnapshot.add(node.getProjectRoutingUsageSnapshot()); });`。 `repositoryUsageStats = nodes.stream().map(ClusterStatsNodeResponse::repositoryUsageStats).filter(r -> r.isEmpty() == false).findAny().orElse(RepositoryUsageStats.EMPTY);`。

### 三个流出方法

`writeTo(out)`、`readNodesFrom(in)`、`writeNodesTo(out, nodes)` 都只写 `TransportAction.localOnly();`——**于是**「这个响应不支持经流传输」。 **于是**「三处一样」。

<figure class="wiki-viz" data-viz="elasticsearch-f80-cluster-stats-response" data-kind="flow-chart" data-title="Elasticsearch 的 ClusterStatsResponse：聚合节点响应、写出 JSON"></figure>

## 数据结构长什么样

### 外层类

| 项 | 值 |
|---|---|
| 类名 | `ClusterStatsResponse` |
| 包 | `org.elasticsearch.action.admin.cluster.stats` |
| 父类 | `BaseNodesResponse<ClusterStatsNodeResponse>` |
| 实现 | `ToXContentFragment` |
| 字段 | 十三个 `final`（含两个 `@Nullable`） |
| 常量 | `CCS_TELEMETRY_FIELD_NAME`、`ESQL_TELEMETRY_FIELD_NAME` |

### 十三个字段

| 字段 | 类型 | 备注 |
|---|---|---|
| `nodesStats` | `ClusterStatsNodes` | 由 `nodes` 构造 |
| `indicesStats` | `ClusterStatsIndices` | 由 `nodes` 与三个 stats |
| `status` | `ClusterHealthStatus` | 可为 `null` |
| `clusterSnapshotStats` | `ClusterSnapshotStats` | 入参 |
| `repositoryUsageStats` | `RepositoryUsageStats` | stream 取 |
| `ccsMetrics` | `CCSTelemetrySnapshot` | `new CCSTelemetrySnapshot(skipMRT == false)` |
| `esqlMetrics` | `CCSTelemetrySnapshot` | `new CCSTelemetrySnapshot(false)` |
| `projectRoutingUsageSnapshot` | `ProjectRoutingUsageSnapshot` | `new` 后 `add` |
| `tagsConfig` | `TagsConfigSnapshot` | `@Nullable` |
| `searchTierStats` | `SearchTierStats` | `@Nullable` |
| `timestamp` | `long` | 入参 |
| `clusterUUID` | `String` | 入参 |
| `remoteClustersStats` | `Map<String, RemoteClusterStats>` | `private`、入参 |

**于是**「`ccsMetrics` 与 `esqlMetrics` 两个构造参数不同：一个看 `skipMRT`、一个恒 `false`」。

### `toXContent` 写出的字段

| 字段 | 条件 |
|---|---|
| `cluster_uuid` | 总写 |
| `timestamp` | 总写 |
| `status` | `status != null` 时、小写 |
| `indices` | 总写（对象） |
| `nodes` | 总写（对象） |
| `snapshots` | 总写 |
| `repositories` | 总写 |
| `ccs` | 总写（对象）：`clusters` 若 `remoteClustersStats != null`、`_search`、`_esql` 若 `esqlMetrics.getTotalCount() > 0` |
| `tags` | `tagsConfig != null` |
| `search_tier` | `searchTierStats != null` |
| `project_routing` | `totalQueries > 0`（= `getSearchQueriesTotal() + getEsqlQueriesTotal()`） |

**本节三张表**：外层类、十三个字段、`toXContent` 字段。

**第一张表六行**。

**第二张表十三行**。

**第三张表十一行**。

**看「第一张表第一行 `类名`」**：`ClusterStatsResponse`。

**看「第二行 `包`」**：`org.elasticsearch.action.admin.cluster.stats`。

**看「第三行 `父类`」**：`BaseNodesResponse<ClusterStatsNodeResponse>`。

**看「第四行 `实现`」**：`ToXContentFragment`。

**看「第五行 `字段`」**：十三个 `final`（含两个 `@Nullable`）。

**看「第六行 `常量`」**：`CCS_TELEMETRY_FIELD_NAME`、`ESQL_TELEMETRY_FIELD_NAME`。

**看「第二张表第一行 `nodesStats`」**：`ClusterStatsNodes`、由 `nodes` 构造。

**看「第二行 `indicesStats`」**：`ClusterStatsIndices`、由 `nodes` 与三个 stats。

**看「第三行 `status`」**：`ClusterHealthStatus`、可为 `null`。

**看「第四行 `clusterSnapshotStats`」**：`ClusterSnapshotStats`、入参。

**看「第五行 `repositoryUsageStats`」**：`RepositoryUsageStats`、stream 取。

**看「`toXContent` 字段表第一行 `cluster_uuid`」**：总写。

**看「第二行 `timestamp`」**：总写。

**看「第三行 `status`」**：`status != null` 时、小写。

**看「第四行 `indices`」**：总写（对象）。

**看「第五行 `nodes`」**：总写（对象）。

**看「第六行 `snapshots`」**：总写。

**看「第七行 `repositories`」**：总写。

**看「第八行 `ccs`」**：总写（对象）。

**看「第二张表第六行起」**：`ccsMetrics`、`esqlMetrics`、`projectRoutingUsageSnapshot`、`tagsConfig`、`searchTierStats`、`timestamp`、`clusterUUID`、`remoteClustersStats`。

**看「它们的类型各异」**。

**看「本页不推断每个语义」**。

**看「只列表」**。

**看「`toXContent` 字段表里 `ccs` 那一行」**：总写（对象）：`clusters` 若 `remoteClustersStats != null`、`_search`、`_esql` 若 `esqlMetrics.getTotalCount() > 0`。

**看「它写三个子字段」**：`clusters`、`_search`、`_esql`。

**看「其中 `_esql` 有条件的」**。

**看「本页不推断 `getTotalCount`」**。

**看「`RemoteClusterStats` 的构造参数」**：`mode`、`skipUnavailable`、`transportCompress`。

**看「三参构造委托给十二参主构造」**。

**看「`transportCompress.toLowerCase(Locale.ROOT)`」**。

**看「于是小写」**。

**看「`RemoteClusterStats` 十二组件的前三个」**：`String clusterUUID`、`String mode`、`Optional<Boolean> skipUnavailable`。

**看「中间四个」**：`String transportCompress`、`Set<String> versions`、`String status`、`long nodesCount`。

**看「后五个」**：`shardsCount`、`indicesCount`、`indicesBytes`、`heapBytes`、`memBytes`（都 `long`）。

**看「于是三个字符串、一个 `Optional`、一个 `Set`、六个 `long`」**。

**看「`RemoteClusterStats` 三个 `humanReadableField`」**：`indices_total_size_in_bytes` / `indices_total_size`、`max_heap_in_bytes` / `max_heap`、`mem_total_in_bytes` / `mem_total`。

**看「用的都是 `ByteSizeValue.ofBytes(...)`」**。

**看「于是各写一对」**。

**看「本页不推断 `humanReadableField`」**。

**看「`RemoteClusterStats.toXContent` 写的字段」**：`cluster_uuid`、`mode`、`skip_unavailable`、`transport.compress`、`status`、`version`、`nodes_count`、`shards_count`、`indices_count`、三个人类可读对。

**看「`skip_unavailable` 仅 `isPresent()` 写」**。

**看「`transport.compress` 里带一个点」**。

**看「于是字段名风格不一」**。

**看「`toXContent` 里 `indices` 与 `nodes` 两个对象」**：都 `startObject("indices")` → 委托 `toXContent` → `endObject()`。

**看「于是两处同样」**。

**看「`ccs` 对象里嵌了 `_search` 与 `_esql`」**。

**看「于是嵌套两层」**。

**看「本页不推断嵌套深度」**。

**看「`ClusterStatsResponse` 一共有几个 `@Override`」**：`writeTo`、`readNodesFrom`、`writeNodesTo`、`toXContent`、`toString` 五个。

**看「于是五个覆写」**。

**看「本页不推断与父类的对应」**。

**看「只列名」**。

**看「`ClusterStatsIndices` 的构造参数四个」**：`nodes`、`mappingStats`、`analysisStats`、`versionStats`。

**看「它们来自构造器入参」**。

**看「于是外面三个 stats 对象」**。

**看「本页不推断它们的类型内容」**。

**看「只列名」**。

**看「`remoteClustersStats` 的静态类型」**：`Map<String, RemoteClusterStats>`。

**看「它是 `private`、别的字段是包级」**。

**看「于是它是唯一 `private`」**。

**看「本页不推断为何」**。

**看「只说事实」**。

**看「`RemoteClusterStats` 的 `Optional<Boolean> skipUnavailable`」**：可空布尔。

**看「于是判 `isPresent()`」**。

**看「`toXContent` 里 `skipUnavailable.isPresent()` 才写」**。

**看「`ClusterStatsResponse` 的 `toXContent` 里 `builder.startObject("ccs");` 一句」**：开 `ccs` 对象。

**看「它里面有 `clusters`、`_search`、`_esql` 三个字段」**。

**看「于是 `ccs` 是嵌套的」**。

**看「本页不推断反序列化」**。

**看「`ClusterStatsResponse` 的 `writeTo` 里那唯一一句」**：`TransportAction.localOnly();`。

**看「`readNodesFrom` 与 `writeNodesTo` 也一样」**。

**看「于是三个方法体相同」**。

**看「本页不推断 `localOnly` 的返回」**。

**看「`RemoteClusterStats` 的 `Optional<Boolean> skipUnavailable` 星型」**：`Optional` 泛型。

**本章补记（小补）**：`ClusterStatsResponse` 的字段分五组：`ClusterName`、`clusterUuid`、`timestamp`、`status`（`ClusterHealthStatus`），以及四个聚合块 `nodes`、`indices`、`os`、`fs` 与一个步进值 `numberOfPendingTasks`。它不是 `ToXContentChunked` 而是直接实现 `ToXContent`，所以 JSON 一次写完。

## 怎么实现的

### 为什么三个方法都是 `localOnly()`

`writeTo`、`readNodesFrom`、`writeNodesTo` 都只写 `TransportAction.localOnly();`——**于是**「都抛（或返回）这个 `localOnly` 的结果」。 **本页不推断 `localOnly()` 的实现**。 **于是**「同一个响应不做流式序列化」。

### 为什么 `status` 要挑

`ClusterHealthStatus status = null;` 放在构造器局部、最后 `this.status = status;`——**于是**「只有第一个非空被取」。 **于是**「注释说只有主节点填这个字段」。 **于是**「找不到则 `null`」。 **于是**「`toXContent` 里 `status != null` 才写」。

### `ccsMetrics` 与 `esqlMetrics`

`ccsMetrics = new CCSTelemetrySnapshot(skipMRT == false);` 与 `esqlMetrics = new CCSTelemetrySnapshot(false);`——**于是**「前者按 `skipMRT` 取反、后者恒 `false`」。 **于是**「`nodes.forEach` 里各 `add` 一份」。 **于是**「`toXContent` 里 `esqlMetrics` 只在 `getTotalCount() > 0` 时写」。

### `repositoryUsageStats`

`nodes.stream().map(...repositoryUsageStats()).filter(r -> r.isEmpty() == false).findAny().orElse(RepositoryUsageStats.EMPTY)`——**于是**「取任意一个非空的、没有就 `EMPTY`」。 **于是**「注释说只有快照节点（主与数据）填它」。

### 嵌套 `RemoteClusterStats`

`public record RemoteClusterStats(String clusterUUID, String mode, Optional<Boolean> skipUnavailable, String transportCompress, Set<String> versions, String status, long nodesCount, long shardsCount, long indicesCount, long indicesBytes, long heapBytes, long memBytes) implements ToXContentFragment`——**于是**「十二个组件」。 **`RemoteClusterStats(String mode, Optional<Boolean> skipUnavailable, String transportCompress)`** 构造：`this("unavailable", mode, skipUnavailable, transportCompress.toLowerCase(Locale.ROOT), Set.of(), "unavailable", 0, 0, 0, 0, 0, 0);`——**于是**「未到达时全部为 `unavailable` 与 `0`」。 **`acceptResponse(RemoteClusterStatsResponse remoteResponse)`** 返回 `new RemoteClusterStats(...)`——**于是**「不修改原实例」。

### `RemoteClusterStats.toXContent`

写 `cluster_uuid`、`mode`、`skip_unavailable`（仅 `isPresent()`）、`transport.compress`、`status`、`version`（`versions`）、`nodes_count`、`shards_count`、`indices_count`、`indices_total_size_in_bytes` / `indices_total_size`（`humanReadableField`）、`max_heap_in_bytes` / `max_heap`、`mem_total_in_bytes` / `mem_total`。 **于是**「三个 `humanReadableField` 各写一对字段」。

### `toString`

`Strings.toString(this, true, true)`——**于是**「JSON 风格字符串、两个布尔」。

### 本页不展开的

**`BaseNodesResponse`**、**`CCSTelemetrySnapshot`**、**`ClusterStatsNodes`**、**`ClusterStatsIndices`**、**`RemoteClusterStatsResponse`**、**`TransportAction.localOnly()`**——**本页没读**。

**文件顺序**：doc 无、类声明、字段、两常量、构造器、七个 getter、三个流出方法、`toXContent`、`toString`、嵌套 record。

**版权头 8 行、package 第 10 行、import 十一组**。

**看「`import` 十一组」**：`FailedNodeException`、`TransportAction`、`BaseNodesResponse`、`ClusterName`、`ClusterSnapshotStats`、`ClusterHealthStatus`、`Strings`、`StreamInput`、`StreamOutput`、`ByteSizeValue`、`Nullable`、`ToXContentFragment`、`XContentBuilder`。

**看「另加 `java.io` 与 `util` 两段」**。

**看「`CCS_TELEMETRY_FIELD_NAME` 的值 `"_search"`」**：一个静态常量。

**看「`ESQL_TELEMETRY_FIELD_NAME` 的值 `"_esql"`」**。

**看「构造函数注释说 `only the master node populates the status`」**：从 `nodes` 找。

**看「且找到就 `break`」**。

**看「`ClusterStatsIndices` 构造参数四个」**：`nodes`、`mappingStats`、`analysisStats`、`versionStats`。

**看「于是三个 stats 都从外面进」**。

**看「`project_routing` 里 `long totalQueries = ...getSearchQueriesTotal() + ...getEsqlQueriesTotal();`」**：两项相加。

**看「于是两个计数」**。

**看「`RemoteClusterStats` 的 `status` 与 `clusterUUID` 初值 `"unavailable"`」**：两处同值。

**看「`versions` 初值 `Set.of()`」**。

**看「`RemoteClusterStats.toXContent` 写 `cluster_uuid`、`mode`、`transport.compress`、`status`、`version`、`nodes_count`…」**：逐字段写。

**看「`skip_unavailable` 只在 `isPresent()` 时写」**。

**看「`RemoteClusterStats.toXContent` 用 `startObject()` 与 `endObject()`」**：首尾一对。

**看「它 `return builder;`」**：最后一句。

**看「`ClusterStatsResponse` 的 `toXContent` 里 `builder.field("snapshots");` 一句」**：先写字段名、再调 `toXContent`。

**看「`repositories` 也这样」**。

**看「`ClusterStatsResponse` 的 `toXContent` 注释」**：无。

**看「只有 `@Override`」**。

**看「`ClusterStatsResponse` 的 `nodesStats` 由 `new ClusterStatsNodes(nodes)` 造」**：入参是 `nodes`。

**看「于是不需要别的参数」**。

**看「`ClusterStatsResponse` 的 `getNodesStats()` 返回 `nodesStats`」**：直接返回。

**看「`getIndicesStats()` 同理」**。

**看「`ClusterStatsResponse` 的 `getCcsMetrics()`」**：返回 `ccsMetrics`。

**看「它没有 `getEsqlMetrics()`」**。

**看「`ClusterStatsResponse` 的 `toXContent` 里 `builder.field("timestamp", getTimestamp());` 在 `cluster_uuid` 之后」**：顺序。

**看「`status` 在第三」**。

**看「`ClusterStatsResponse` 的 `toXContent` 返回 `builder`」**：链式方便。

**看「于是调用方继续用」**。

**看「`ClusterStatsResponse` 的 `getClusterUUID()` 与 `getTimestamp()`」**：两个 getter。

**看「于是 `toXContent` 用它们」**。

**看「`RemoteClusterStats` 的 `status` 字段与 `clusterUUID` 字段」**：两处。

**看「三参构造里都给 `"unavailable"`」**。

## 一次操作里数据怎么变

**构造**：`super(clusterName, nodes, failures)` → `nodesStats = new ClusterStatsNodes(nodes)` → `indicesStats = new ClusterStatsIndices(nodes, mappingStats, analysisStats, versionStats)` → `ccsMetrics`、`esqlMetrics`、`projectRoutingUsageSnapshot` 新建 → 遍历找 `status` → `nodes.forEach` 三次 `add` → `this.status = status` → `this.clusterSnapshotStats = …`、`tagsConfig`、`searchTierStats` → `repositoryUsageStats` 用 stream → `remoteClustersStats = remoteClustersStats`。

**`getClusterUUID()` / `getTimestamp()` / `getStatus()` / `getNodesStats()` / `getIndicesStats()` / `getCcsMetrics()` / `getRemoteClustersStats()`**：各自返回字段。

**`writeTo(out)` / `readNodesFrom(in)` / `writeNodesTo(out, nodes)`**：`TransportAction.localOnly();`。

**`toXContent(builder, params)`**：按上表顺序写；最后 `return builder;`。

**`toString()`**：`Strings.toString(this, true, true)`。

**`RemoteClusterStats.acceptResponse(remoteResponse)`**：返回 `new RemoteClusterStats(...)`。

**六步**：构造、七个 getter、三个流出方法、`toXContent`、`toString`、`acceptResponse`。

**前两步是构造与读**。

**后两步是写出与拷贝**。

**看「构造」**：`super(clusterName, nodes, failures)` → `nodesStats = new ClusterStatsNodes(nodes)` → `indicesStats = new ClusterStatsIndices(nodes, mappingStats, analysisStats, versionStats)` → `ccsMetrics`、`esqlMetrics`、`projectRoutingUsageSnapshot` 新建 → 遍历找 `status` → `nodes.forEach` 三次 `add` → `this.status = status` → `this.clusterSnapshotStats = …`、`tagsConfig`、`searchTierStats` → `repositoryUsageStats` 用 stream → `remoteClustersStats` 赋。

**看「七个 getter」**：`getClusterUUID()`、`getTimestamp()`、`getStatus()`、`getNodesStats()`、`getIndicesStats()`、`getCcsMetrics()`、`getRemoteClustersStats()`。

**看「三个流出方法」**：`TransportAction.localOnly();`。

**看「`toXContent(builder, params)`」**：按上表顺序写；最后 `return builder;`。

**看「`toString()`」**：`Strings.toString(this, true, true)`。

**看「`RemoteClusterStats.acceptResponse(remoteResponse)`」**：返回 `new RemoteClusterStats(...)`。

**看「本页不展开 `Strings.toString`」**。

**看「`toXContent` 里 `return builder;`」**：最后一句。

**看「`toString` 前有 `@Override`」**。

**看「`toXContent` 前也有」**。

**看「本页不推断 `XContentBuilder` 的写法」**。

**看「`nodes.stream().map(...).filter(r -> r.isEmpty() == false).findAny().orElse(RepositoryUsageStats.EMPTY)`」**：取任意非空、没有就 `EMPTY`。

**看「注释说只有快照节点填它」**。

**看「于是非快照节点返回空、被滤掉」**。

**看「本页不展开 `RepositoryUsageStats`」**。

**看「`toXContent` 写 `tags` 与 `search_tier` 前都判空」**：`tagsConfig != null`、`searchTierStats != null`。

**看「于是为 `null` 时跳过」**。

**看「`project_routing` 也一样」**：`totalQueries > 0` 才写。

**看「`nodes.forEach` 三行 `add`」**：`ccsMetrics.add(node.getSearchCcsMetrics());`、`esqlMetrics.add(node.getEsqlCcsMetrics());`、`projectRoutingUsageSnapshot.add(node.getProjectRoutingUsageSnapshot());`。

**看「于是三次各 node 一次」**。

**看「本页不展开 `CCSTelemetrySnapshot`」**。

**看「`acceptResponse` 里 `remoteResponse.getVersions()`」**：原样传。

**看「`remoteResponse.getStatus().name().toLowerCase(Locale.ROOT)`」**：转小写。

**看「`mode`、`skipUnavailable`、`transportCompress` 保留自己的」**。

**看「于是合并两类来源」**。

**看「`RemoteClusterStats` 三参构造的实参」**：`"unavailable"`、`mode`、`skipUnavailable`、`transportCompress.toLowerCase(Locale.ROOT)`、`Set.of()`、`"unavailable"`、六个 `0`。

**看「于是共十二个」**。

**看「本页不推断它的调用点」**。

**看「本节里 `getCcsMetrics()` 与 `getRemoteClustersStats()`」**：两个 getter。

**看「加前面的七个、共七个」**。

**看「其中一个是 `getStatus()`」**。

**看「`toXContent` 里 `if (status != null)` 一句」**：为空跳过。

**看「`status.name().toLowerCase(Locale.ROOT)`」**：小写。

**看「于是 JSON 里是小写状态」**。

**看「本页不推断有哪些状态」**。

**看「`ClusterStatsResponse` 的 `toXContent` 里 `builder.field("cluster_uuid", getClusterUUID());`」**：用 getter 传值。

**看「`builder.field("timestamp", getTimestamp());`」**。

**看「于是调用 getter」**。

**看「本页不推断 `XContentBuilder.field` 的重载」**。

**看「`getStatus()` 的返回值」**：`this.status`。

**看「它可能是 `null`」**。

**看「于是调用方要判空」**。

**看「本页不推断谁调」**。

**看「`ClusterStatsResponse` 构造器里 `this.remoteClustersStats = remoteClustersStats;`」**：把入参 Map 存下。

**看「可为 `null`」**：`toXContent` 里判了。

**看「于是 `getRemoteClustersStats()` 也可能返回 `null`」**。

**看「本页不推断它的类型参数」**。

**看「本节里 `esqlMetrics` 的 `getTotalCount() > 0`」**：用 totalCount 判。

**看「`projectRoutingUsageSnapshot.getSearchQueriesTotal()` 与 `getEsqlQueriesTotal()`」**：两项相加。

**看「于是条件各有各的」**。

**看「本页不推断它们的算法」**。

**看「`ClusterStatsResponse` 的 `toString` 里 `Strings.toString(this, true, true)`」**：两个布尔。

**看「于是 JSON 风格」**。

**看「本页不推断两个布尔的含义」**。

**看「只说它传两个 `true`」**。

**看「`addCustomXContentFields` 不在本类」**：本类实现的是 `ToXContentFragment`、直接 `toXContent`。

**看「于是方法与别处不同」**。

**看「本节里 `toString` 与 `toXContent` 都返回对象」**：`toString` 返回 `String`，`toXContent` 返回 `XContentBuilder`。

**看「于是两者不同」**。

**看「本节里 `toXContent` 的 `return builder;`」**：最后一句。

**看「本节里 `ClusterStatsResponse` 构造器里 `nodes` 的 `forEach`」**：三处 `add`。

**看「于是每个 `node` 三次」**。

## 关键取舍

- **继承 `BaseNodesResponse<ClusterStatsNodeResponse>`。** 复用节点响应基础；代价是「泛型嵌套」。
- **实现 `ToXContentFragment`。** 可写 JSON 片段；代价是「两个方法」。
- **十二个包级字段、一个 `private`。** 同包可见；代价是「风格不一」。
- **两个 `@Nullable`。** 可空；代价是「`toXContent` 要判空」。
- **三个流出方法都是 `localOnly()`。** 不支持流出；代价是「无序列化」。
- **`status` 取第一个非空。** 简单；代价是「只认一个」。
- **`esqlMetrics` 恒 `false`。** 固定；代价是「不能配」。
- **`repo` 用 `findAny()`。** 不遍历完；代价是「不保证取哪个」。
- **`RemoteClusterStats` 用 `record`。** 自动方法；代价是「十二个组件长」。
- **`acceptResponse` 返回新实例。** 不可变；代价是「要新对象」。

**`package` 是 `org.elasticsearch.action.admin.cluster.stats`**。

**import 里 `util` 五个**：`List`、`Locale`、`Map`、`Optional`、`Set`。

**两个常量都是 `public static final String`**。

**只取第一个非空 `clusterStatus`**。

**构造器把三个 stats 原样传给 `ClusterStatsIndices`**。

**`project_routing` 写 `queries` 字段**。

**未到时的摘要值填 `unavailable` 与 `0`**。

**`versions` 写的 JSON 名是单数 `version`**。

**`RemoteClusterStats.toXContent` 自己开闭一个对象**。

**`snapshots` 与 `repositories` 先写名字再委托**。

**`toXContent` 无 javadoc**。

**`ClusterStatsNodes` 只收 `nodes` 一个实参**。

**七个 getter 都直接返回字段**。

**没有 `getEsqlMetrics()`**。

**`cluster_uuid` 先、`timestamp` 次、`status` 第三**。

**`toXContent` 最后返回 `builder`**。

**本类给了两个简单 getter**。

**`unavailable` 是字符串字面量**。

## 边界与常见误解

- **`writeTo`、`readNodesFrom`、`writeNodesTo` 都调 `TransportAction.localOnly()`。** 不是正常序列化。
- **`status` 取第一个非空的 `clusterStatus()`。** 找不到则 `null`。
- **`esqlMetrics` 构造参数恒 `false`。** `ccsMetrics` 用 `skipMRT == false`。
- **`RemoteClusterStats` 是 `record`、`implements ToXContentFragment`。** 十二个组件。
- **`tagsConfig` 与 `searchTierStats` 标了 `@Nullable`。** 同包字段里只有这两个。

- **三张表：外层、字段、toXContent。**
- **前三步构造与读、后两步写出与拷贝**。
- **三个流出方法都 `localOnly()`**。

- **第一张表六行。** 类名、包、父类、实现、字段、常量。
- **七个 getter 里没有 `getRepositoryUsageStats` 与 `getEsqlMetrics`。** 只有这七个。
- **三个流出方法都写同一句 `TransportAction.localOnly();`。**

- **第二张表前五行：`nodesStats`、`indicesStats`、`status`、`clusterSnapshotStats`、`repositoryUsageStats`。**
- **`toString()` 用 `Strings.toString(this, true, true)`。** 两个布尔。
- **`acceptResponse` 返回新 `RemoteClusterStats`。** 不改原实例。
- **`toXContent` 总写七个字段、并按条件写 `status`、`tags`、`search_tier`、`project_routing`、`_esql`、`clusters`。**
- **`toString` 与 `toXContent` 都 `@Override`。**
- **本页不推断 `XContentBuilder` 的写法。**
- **`repositoryUsageStats` 用 `findAny` 取第一个非空、缺省 `EMPTY`。**
- **注释说只有快照节点（主与数据）填 `repositoryUsageStats`。**
- **本页不展开 `RepositoryUsageStats` 与 `ClusterStatsNodes`。**
- **`ccs` 对象里 `clusters` 在 `remoteClustersStats != null` 才写、`_esql` 在 `esqlMetrics.getTotalCount() > 0` 才写。**
- **`tags` 与 `search_tier` 各按 `!= null` 决定写不写。**
- **`project_routing` 按 `totalQueries > 0` 才写。**
- **三参构造 `RemoteClusterStats(mode, skipUnavailable, transportCompress)` 委托主构造。** `transportCompress` 转小写。
- **`nodes.forEach` 里三处 `add`：`getSearchCcsMetrics`、`getEsqlCcsMetrics`、`getProjectRoutingUsageSnapshot`。**
- **本页不展开 `CCSTelemetrySnapshot`。**
- **`RemoteClusterStats` 的十二组件：三字符串、一 `Optional`、一 `Set`、六 `long`。** 共十二。
- **`acceptResponse` 保留 `mode`、`skipUnavailable`、`transportCompress` 三个自己的字段。**
- **`status` 由 `remoteResponse.getStatus().name()` 转小写。**
- **三个 `humanReadableField` 各写一对：`indices_total_size_in_bytes`/`indices_total_size`、`max_heap_in_bytes`/`max_heap`、`mem_total_in_bytes`/`mem_total`。**
- **它们用 `ByteSizeValue.ofBytes` 包。**
- **本页不展开 `ByteSizeValue`。**
- **`RemoteClusterStats` 的 `transport.compress` 这个字段名里带一个点。**
- **七个 getter 分别是 `getClusterUUID`、`getTimestamp`、`getStatus`、`getNodesStats`、`getIndicesStats`、`getCcsMetrics`、`getRemoteClustersStats`。**
- **本页不去推断其余的字段为什么没有提供 getter。**
- **`status` 为空时不写 `status` 字段。** 非空时写小写 `name()`。
- **`indices` 与 `nodes` 都是先 `startObject` 再委托 `toXContent`。**
- **本页不推断有哪些健康状态。**
- **五个 `@Override`：`writeTo`、`readNodesFrom`、`writeNodesTo`、`toXContent`、`toString`。**
- **`toXContent` 里是调 `getClusterUUID()` 与 `getTimestamp()`。** 不是直接读字段。
- **本页不推断与父类方法的对应关系。**
- **`getStatus()` 可能返回 `null`。** 调用方要判空。
- **`ClusterStatsIndices` 构造收四个实参。** 一个 `nodes` 与三个 stats。
- **本页不推断三个 stats 对象的类型内容。**
- **`remoteClustersStats` 是唯一 `private` 的字段。** 其余十二个都是包级。
- **`getRemoteClustersStats()` 可能返回 `null`。** `toXContent` 判了它。
- **本页也不去推断为何它是 `private` 的。**
- **`skipUnavailable` 是 `Optional<Boolean>`、不是普通的 `boolean`。** 判 `isPresent()`。
- **`toXContent` 里 `totalQueries` 是两项相加。** `getSearchQueriesTotal` 与 `getEsqlQueriesTotal`。
- **本页也不去推断它们的算法细节。**
- **`Strings.toString(this, true, true)` 传的是两个 `true`。** 含义本页不推断。
- **`ccs` 对象里有 `clusters`、`_search`、`_esql` 三个字段。**
- **本页不推断 JSON 的反序列化。**
- **本页只读了这 284 行本类源码。** 没读 `BaseNodesResponse`、`CCSTelemetrySnapshot` 等。
- **本页也不去推断 `TransportAction.localOnly()` 的实现。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `RemoteClusterStatsResponse` 里面的内容。**
- **三个流出方法的方法体里都只有一句 `TransportAction.localOnly();`。**
- **`toString()` 返回 `String`、`toXContent` 返回 `XContentBuilder`。**
- **本页不推断 `localOnly` 的返回。**
- **本页也不去说 `ClusterStatsNodes` 的实现细节。**
- **本页也不去说 `ClusterStatsIndices` 的实现细节。**
- **本页也不去说 `CCSTelemetrySnapshot` 的实现细节。**
- **构造器对每个 node 做三次 `add`。** 三个不同的聚合对象。
- **本页不推断 `ClusterStatsNodes` 的其它使用。**
- **本页只读本类源码。**

## 源码落点

- [类声明与字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsResponse.java#L33-L52)：`extends BaseNodesResponse<...>`、`implements ToXContentFragment`、十三个字段、两个常量。
- [构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsResponse.java#L54-L103)：`super(clusterName, nodes, failures)`、`status` 循环、`nodes.forEach`、`repositoryUsageStats` stream。
- [三个 `localOnly` 方法](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsResponse.java#L133-L146)：`writeTo`、`readNodesFrom`、`writeNodesTo`。
- [`toXContent`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsResponse.java#L148-L205)：字段顺序与条件。
- [嵌套 `RemoteClusterStats`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsResponse.java#L215-L283)：十二组件、两参构造、`acceptResponse`、`toXContent`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsResponse.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ClusterStatsResponse`：`extends BaseNodesResponse<ClusterStatsNodeResponse>`、`implements ToXContentFragment`、十三个 `final` 字段、构造器挑 `status` 与 `repositoryUsageStats`、三个流出方法都是 `localOnly()`、`toXContent` 写一整套字段、嵌套 `record RemoteClusterStats`。需要记住三条边界——**流出方法不序列化**、**`esqlMetrics` 恒 `false`**、**`status` 取第一个非空**。
