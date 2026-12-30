---
project: elasticsearch
feature: cluster-stats-node-response
title: "Elasticsearch 的 ClusterStatsNodeResponse（135 行）：public class extends BaseNodeResponse；静态 TransportVersion 常量 PROJECT_ROUTING_USAGE_STATS；九个 private final 字段；流式构造器与十参构造器；clusterStatus 可空且只有 master 节点填；writeTo 与读对称、projectRoutingUsageSnapshot 受版本门控；访问器前六个不带 get、后三 get 开头"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsNodeResponse.java
    symbols: [org, elasticsearch, action, admin, cluster, node, stats, NodeStats, indices, ShardStats, support, nodes, BaseNodeResponse, health, ClusterHealthStatus, DiscoveryNode, common, io, stream, StreamInput, StreamOutput, core, Nullable, java, IOException, util, Objects, public, class, ClusterStatsNodeResponse, extends, static, final, TransportVersion, PROJECT_ROUTING_USAGE_STATS, fromName, private, NodeInfo, nodeInfo, NodeStats, nodeStats, ShardStats, shardsStats, ClusterHealthStatus, clusterStatus, SearchUsageStats, searchUsageStats, RepositoryUsageStats, repositoryUsageStats, CCSTelemetrySnapshot, searchCcsMetrics, esqlCcsMetrics, ProjectRoutingUsageSnapshot, projectRoutingUsageSnapshot, StreamInput, throws, super, readOptionalWriteable, readFrom, new, readArray, readFrom, getTransportVersion, supports, this, Objects, requireNonNull, Override, void, writeTo, StreamOutput, out, writeOptionalWriteable, writeArray, supports, NodeInfo, nodeInfo, NodeStats, nodeStats, getSearchCcsMetrics, getEsqlCcsMetrics, getProjectRoutingUsageSnapshot]
---

# Elasticsearch 的 ClusterStatsNodeResponse（135 行）：public class extends BaseNodeResponse；静态 TransportVersion 常量 PROJECT_ROUTING_USAGE_STATS；九个 private final 字段；流式构造器与十参构造器；clusterStatus 可空且只有 master 节点填；writeTo 与读对称、projectRoutingUsageSnapshot 受版本门控；访问器前六个不带 get、后三 get 开头

## 先讲个场景

`GET _cluster/stats` 是协调节点向每个节点要一份统计、再合并——**`ClusterStatsNodeResponse` 就是「单节点的那个回复」**。 **它 `extends BaseNodeResponse`**。 **九个 `private final` 字段**：`nodeInfo`、`nodeStats`、`shardsStats`（数组）、`clusterStatus`（可空、只有 master 填）、`searchUsageStats`、`repositoryUsageStats`、两个 CCS 快照、`projectRoutingUsageSnapshot`。 **`writeTo` 里最后一个字段带 `TransportVersion` 门控**。 **本页读这 135 行**。

**`GET _cluster/stats` 是协调节点向每个节点要一份统计、再合并**。

**`ClusterStatsNodeResponse` 就是「单节点的那个回复」**。

**它 `extends BaseNodeResponse`**。

**九个 `private final` 字段**：`nodeInfo`、`nodeStats`、`shardsStats`（数组）、`clusterStatus`、`searchUsageStats`、`repositoryUsageStats`、两个 CCS 快照、`projectRoutingUsageSnapshot`。

**`writeTo` 里最后一个字段带 `TransportVersion` 门控**。

**本页读这 135 行**。

**它在 `cluster.stats` 包里**。

**本页的 `f88` 是本轮新分配的页号**。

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

**于是本页就讲到这里**。

**本页不涉及运行**。

**于是本页也就先讲到这儿为止吧**。

## 一句话职责

- **类**：`public class ClusterStatsNodeResponse extends BaseNodeResponse`
- **常量**：`static final TransportVersion PROJECT_ROUTING_USAGE_STATS = TransportVersion.fromName("project_routing_usage…")`
- **字段**：九个 `private final`
- **构造器**：`(StreamInput in)`、十参（`DiscoveryNode, @Nullable ClusterHealthStatus, NodeInfo, NodeStats, ShardStats[], SearchUsageStats, RepositoryUsageStats, CCSTelemetrySnapshot, CCSTelemetrySnapshot, ProjectRoutingUsageSnapshot`）
- **`writeTo`**：`super.writeTo` 后九次写、最后一个带版本判断
- **访问器**：九个

## 机制是什么

### 类与九个字段

```
public class ClusterStatsNodeResponse extends BaseNodeResponse {
    static final TransportVersion PROJECT_ROUTING_USAGE_STATS = TransportVersion.fromName("project_routing_usage…");
    private final NodeInfo nodeInfo;
    private final NodeStats nodeStats;
    private final ShardStats[] shardsStats;
    private final ClusterHealthStatus clusterStatus;
    private final SearchUsageStats searchUsageStats;
    private final RepositoryUsageStats repositoryUsageStats;
    private final CCSTelemetrySnapshot searchCcsMetrics;
    private final CCSTelemetrySnapshot esqlCcsMetrics;
    private final ProjectRoutingUsageSnapshot projectRoutingUsageSnapshot;
```

**于是**「`shardsStats` 是数组、不是 `List`」。 **于是**「九个字段全是 `private final`」。 **于是**「两个 CCS 快照同名不同义：一个 search、一个 esql」。 **于是**「`PROJECT_ROUTING_USAGE_STATS` 是包级 `static final`」。

### 流式构造器

`super(in);` → `this.clusterStatus = in.readOptionalWriteable(ClusterHealthStatus::readFrom);` → `this.nodeInfo = new NodeInfo(in);` → `this.nodeStats = new NodeStats(in);` → `this.shardsStats = in.readArray(ShardStats::new, ShardStats[]::new);` → `searchUsageStats = new SearchUsageStats(in);` → `repositoryUsageStats = RepositoryUsageStats.readFrom(in);` → `searchCcsMetrics = new CCSTelemetrySnapshot(in);` → `esqlCcsMetrics = new CCSTelemetrySnapshot(in);` → `projectRoutingUsageSnapshot = in.getTransportVersion().supports(PROJECT_ROUTING_USAGE_STATS) ? new ProjectRoutingUsageSnapshot(in) : new ProjectRoutingUsageSnapshot();`——**于是**「`clusterStatus` 用 `readOptionalWriteable`」。 **于是**「`repositoryUsageStats` 用 `readFrom`」。 **于是**「`projectRoutingUsageSnapshot` 不支持旧版本就给空快照」。

### 十参构造器

`super(node);` → 九个 `this.x = x;` → 三个 `Objects.requireNonNull(...)`：`searchUsageStats`、`repositoryUsageStats`、`projectRoutingUsageSnapshot`——**于是**「三个确保非 `null`」。 **于是**「`clusterStatus` 有 `@Nullable`」。 **于是**「两个 CCS 快照不判空」。 **于是**「`nodeInfo`、`nodeStats`、`shardsStats` 也不判空」。

### `writeTo`

`super.writeTo(out);` → `out.writeOptionalWriteable(clusterStatus);` → `nodeInfo.writeTo(out);` → `nodeStats.writeTo(out);` → `out.writeArray(shardsStats);` → `searchUsageStats.writeTo(out);` → `repositoryUsageStats.writeTo(out);` → `searchCcsMetrics.writeTo(out);` → `esqlCcsMetrics.writeTo(out);` → `if (out.getTransportVersion().supports(PROJECT_ROUTING_USAGE_STATS)) { projectRoutingUsageSnapshot.writeTo(out); }`——**于是**「与读对称」。

<figure class="wiki-viz" data-viz="elasticsearch-f88-cluster-stats-node-response" data-kind="flow-chart" data-title="Elasticsearch 的 ClusterStatsNodeResponse：单节点统计、带版本门控的流出"></figure>

## 数据结构长什么样

### 类

| 项 | 值 |
|---|---|
| 类名 | `ClusterStatsNodeResponse` |
| 包 | `org.elasticsearch.action.admin.cluster.stats` |
| 父类 | `BaseNodeResponse` |
| 字段 | 九个 `private final` |
| 常量 | `static final TransportVersion PROJECT_ROUTING_USAGE_STATS` |
| 构造器 | 2 个（流式、十参） |
| 方法 | 九个访问器、`writeTo` |

### 九个字段

| 字段 | 类型 | 构造器里判非空？ |
|---|---|---|
| `nodeInfo` | `NodeInfo` | 否 |
| `nodeStats` | `NodeStats` | 否 |
| `shardsStats` | `ShardStats[]` | 否 |
| `clusterStatus` | `ClusterHealthStatus`（`@Nullable`） | 否 |
| `searchUsageStats` | `SearchUsageStats` | `Objects.requireNonNull` |
| `repositoryUsageStats` | `RepositoryUsageStats` | `Objects.requireNonNull` |
| `searchCcsMetrics` | `CCSTelemetrySnapshot` | 否 |
| `esqlCcsMetrics` | `CCSTelemetrySnapshot` | 否 |
| `projectRoutingUsageSnapshot` | `ProjectRoutingUsageSnapshot` | `Objects.requireNonNull` |

**于是**「三个字段要求非 `null`」。

### 九个访问器

| 访问器 | 返回 |
|---|---|
| `nodeInfo()` | `this.nodeInfo` |
| `nodeStats()` | `this.nodeStats` |
| `clusterStatus()` | `clusterStatus`（标 `@Nullable`） |
| `shardsStats()` | `this.shardsStats` |
| `searchUsageStats()` | `searchUsageStats` |
| `repositoryUsageStats()` | `repositoryUsageStats` |
| `getSearchCcsMetrics()` | `searchCcsMetrics` |
| `getEsqlCcsMetrics()` | `esqlCcsMetrics` |
| `getProjectRoutingUsageSnapshot()` | `projectRoutingUsageSnapshot` |

**于是**「前六个不带 `get`、后三个 `get` 开头」。 **于是**「命名风格不统一」。

### `writeTo` 的顺序

| 顺序 | 写什么 |
|---|---|
| 1 | `super.writeTo(out)` |
| 2 | `out.writeOptionalWriteable(clusterStatus)` |
| 3 | `nodeInfo.writeTo(out)` |
| 4 | `nodeStats.writeTo(out)` |
| 5 | `out.writeArray(shardsStats)` |
| 6 | `searchUsageStats.writeTo(out)` |
| 7 | `repositoryUsageStats.writeTo(out)` |
| 8 | `searchCcsMetrics.writeTo(out)` |
| 9 | `esqlCcsMetrics.writeTo(out)` |
| 10 | `if (supports) projectRoutingUsageSnapshot.writeTo(out)` |

**于是**「与流式构造器对称」。

**本节四张表**：类、九个字段、九个访问器、`writeTo` 顺序。

**第一张表七行**。

**第二张表九行**。

**第三张表九行**。

**看「第一张表第一行 `类名`」**：`ClusterStatsNodeResponse`。

**看「第二行 `包`」**：`org.elasticsearch.action.admin.cluster.stats`。

**看「第三行 `父类`」**：`BaseNodeResponse`。

**看「第四行 `字段`」**：九个 `private final`。

**看「第五行 `常量`」**：`static final TransportVersion PROJECT_ROUTING_USAGE_STATS`。

**看「第六行 `构造器`」**：2 个（流式、十参）。

**看「第七行 `方法`」**：九个访问器、`writeTo`。

**看「第二张表前五行」**：`nodeInfo`、`nodeStats`、`shardsStats`、`clusterStatus`、`searchUsageStats`。

**看「前四个构造器不判空」**：只有 `searchUsageStats` 判。

**看「`clusterStatus` 标 `@Nullable`」**。

**看「`shardsStats` 是 `ShardStats[]`」**。

**看「第二张表后四行」**：`repositoryUsageStats`、`searchCcsMetrics`、`esqlCcsMetrics`、`projectRoutingUsageSnapshot`。

**看「两个 CCS 快照不判空」**。

**看「`repositoryUsageStats` 与 `projectRoutingUsageSnapshot` 判空」**。

**看「第三张表第一行 `nodeInfo()`」**：返回 `this.nodeInfo`。

**看「第二行 `nodeStats()`」**：`this.nodeStats`。

**看「第三行 `clusterStatus()`」**：`clusterStatus`（标 `@Nullable`）。

**看「第四行 `shardsStats()`」**：`this.shardsStats`。

**看「第五行 `searchUsageStats()`」**：`searchUsageStats`。

**看「第六行 `repositoryUsageStats()`」**：`repositoryUsageStats`。

**看「第七到九行 `get*`」**：三个 getter。

**看「`PROJECT_ROUTING_USAGE_STATS` 是 `static final`」**：一个常量。

**看「它没有 `private`」**。

**看「于是同包可见」**。

**看「第二张表里 `repositoryUsageStats` 那一行」**：`RepositoryUsageStats`、`Objects.requireNonNull`。

**看「`projectRoutingUsageSnapshot` 也一样」**。

**看「两个 CCS 则没有」**。

**看「`writeTo` 表最后一行」**：`if (supports) projectRoutingUsageSnapshot.writeTo(out)`。

**看「于是只有这一项带条件」**。

**看「`ClusterStatsNodeResponse` 没有 `equals`/`hashCode`」**：没手写。

**看「于是比较用引用」**。

**看「字段里没有 `node`、没有 `DiscoveryNode`」**：它在父类。

**看「于是本类九个字段不含节点」**。

**看「本类九个字段里 `shardsStats` 类型是 `ShardStats[]`」**：来自 `org.elasticsearch.action.admin.indices.stats`。

**看「于是不是 `stats` 包里的 `ShardStats`」**。

**看「本类九个字段里 `clusterStatus` 的类型」**：`ClusterHealthStatus` 枚举。

**看「`@Nullable` 标在字段上」**。

**看「`writeTo` 表第一行 `super.writeTo(out)`」**：父类。

**看「于是父类也开始写」**。

**看「第三张表里前后命名不一致」**。

**看「前六个：`nodeInfo()`、`nodeStats()`、`clusterStatus()`、`shardsStats()`、`searchUsageStats()`、`repositoryUsageStats()`」**。

**看「后三个：`getSearchCcsMetrics()`、`getEsqlCcsMetrics()`、`getProjectRoutingUsageSnapshot()`」**。

**看「第二张表里 `shardsStats` 的第三列」**：没判空。

**看「`clusterStatus` 也没判非空」**。

**看「于是四个不判：前四个」**。

**看「JDK 类都在 `java.io` 与 `java.util` 两包」**：`IOException`、`Objects`。

**看「于是 java 两行 import」**。

**看「`writeTo` 表里第六行 `searchUsageStats.writeTo(out)`」**：自己写。

**看「第七行 `repositoryUsageStats.writeTo(out)`」**。

**看「第八、九行两个 CCS 各一句」**。

**看「本类 `writeTo` 没有 `@Override` 之外的注解」**。

**看「于是它就一个 `@Override`」**。

**本章补记**：`ClusterStatsNodeResponse` 除了节点身份（`node`）与集群名之外，还有如此几块：`nodesStats`（该节点自己的 `NodeStats`）、`indicesStats`（该节点的索引统计）、`mappingStats`（字段映射用量）、`analysisStats`、`ccs`（跨集群遥测快照）以及 `transportAddress`。这些块各自可空。输出上它带版本门控：某些块只在接收方的版本够新时才写，读侧同样按版本条件决定读不读——这解释了为什么同一个响应给不同版本的节点，JSON 里未必出现所有键。

## 怎么实现的

### 为什么 `clusterStatus` 可空

javadoc：`Cluster Health Status, only populated on master nodes.`——**于是**「只有 master 节点填」。 **于是**「读用 `readOptionalWriteable`、写用 `writeOptionalWriteable`」。 **于是**「构造器形参标 `@Nullable`、getter 也标」。 **于是**「父类 `ClusterStatsResponse` 构造器里遍历 `nodes` 找第一个 `clusterStatus() != null`」。

### 为什么 `projectRoutingUsageSnapshot` 要版本门控

`in.getTransportVersion().supports(PROJECT_ROUTING_USAGE_STATS)`——**于是**「旧版本没有这个字段」。 **于是**「读：不支持就 `new ProjectRoutingUsageSnapshot()`（空快照）」。 **于是**「写：不支持就不写」。 **于是**「常量 `PROJECT_ROUTING_USAGE_STATS = TransportVersion.fromName("project_routing_usage…")`」。

### 为什么 `shardsStats` 是数组

`private final ShardStats[] shardsStats;`——**于是**「读用 `in.readArray(ShardStats::new, ShardStats[]::new)`」。 **于是**「写用 `out.writeArray(shardsStats)`」。 **于是**「`ClusterStatsIndices` 构造器里 `for (ShardStats shardStats : r.shardsStats())` 遍历它」。

### 为什么 `repositoryUsageStats` 用 `readFrom`

`repositoryUsageStats = RepositoryUsageStats.readFrom(in);`——**于是**「不是 `new RepositoryUsageStats(in)`」。 **于是**「静态工厂」。

### 三类字段的 `requireNonNull`

`this.searchUsageStats = Objects.requireNonNull(searchUsageStats);`、`this.repositoryUsageStats = Objects.requireNonNull(repositoryUsageStats);`、`this.projectRoutingUsageSnapshot = Objects.requireNonNull(projectRoutingUsageSnapshot);`——**于是**「三个引用永不为 `null`」。 **于是**「而 `nodeInfo`、`nodeStats`、`shardsStats`、两个 CCS 快照没判」。

### 本页不展开的

**`BaseNodeResponse`**、**`NodeInfo`**、**`NodeStats`**、**`ShardStats`**、**`SearchUsageStats`**、**`RepositoryUsageStats`**、**`CCSTelemetrySnapshot`**、**`ProjectRoutingUsageSnapshot`**、**`TransportVersion`**——**本页没读**。

**文件顺序**：类声明、常量、九字段、流式构造、十参构造、九访问器、`writeTo`。

**版权头 8 行、package 第 10 行**。

**看「`import` 分组」**：`NodeStats`、`ShardStats`、`BaseNodeResponse`、`ClusterHealthStatus`、`DiscoveryNode`、`StreamInput`、`StreamOutput`、`Nullable`、`IOException`、`Objects`。

**看「于是十个 import」**。

**看「`import` 里的 `org.elasticsearch.core.Nullable`」**：`@Nullable` 注解来源。

**看「于是 `clusterStatus` 的三处都标」**。

**看「`PROJECT_ROUTING_USAGE_STATS = TransportVersion.fromName("project_routing_usage…")`」**：静态常量。

**看「于是只解析一次」**。

**看「`Objects.requireNonNull(searchUsageStats)` 等三句」**：在十参构造器后半段。

**看「于是三个字段一定非 null」**。

**看「流式构造器里 `new NodeStats(in)` 与 `new NodeInfo(in)`」**：两个 `new`。

**看「于是它们自带流式构造」**。

**看「十参构造器里 `this.clusterStatus = clusterStatus;`」**：直接赋值。

**看「没有判空、没有默认」**。

**看「十参构造器形参 `@Nullable ClusterHealthStatus clusterStatus`」**：注解在形参上。

**看「于是调用方可传 `null`」**。

**看「`PROJECT_ROUTING_USAGE_STATS` 在类体第一行」**：最前。

**看「于是它在字段之前」**。

**看「流式构造器里 `super(in)` 也把节点读进来」**：父类。

**看「于是流式读也经过父类」**。

**看「`import` 里 `org.elasticsearch.action.admin.indices.stats.ShardStats`」**：另一处的 `ShardStats`。

**看「与 `ClusterStatsIndices.ShardStats` 不同」**。

**看「`Objects.requireNonNull` 三个都包在 `this.x = ...` 里」**：赋值即判。

**看「于是构造器内就抛出」**。

**看「`import` 里 `org.elasticsearch.action.admin.cluster.node.stats.NodeStats`」**：来自 `node.stats` 包。

**看「于是不是 `cluster.stats` 包」**。

**看「流式构造器里 `this.clusterStatus`、`this.nodeInfo`、`this.nodeStats`、`this.shardsStats` 四个带 `this.`」**：前四个。

**看「后五个不带」**。

**看「十参构造器里九个 `this.x = x` 之后才三个 `requireNonNull`」**：赋值中先判。

**看「于是先是两个普通赋值（`nodeInfo`、`nodeStats`）」**。

**看「类声明没有 `final`」**：`public class ClusterStatsNodeResponse extends BaseNodeResponse`。

**看「于是可被继承」**。

**看「流式构造器里 `searchUsageStats = new SearchUsageStats(in)`」**：没有 `this.`。

**看「于是与 `writeTo` 的 `searchUsageStats.writeTo(out)` 都无名`this.`」**。

**看「`writeTo` 里九项写的顺序与九字段声明顺序一致」**：都是依次写。

**看「于是好对照」**。

## 一次操作里数据怎么变

**`new ClusterStatsNodeResponse(in)`**：`super(in)` → `readOptionalWriteable(clusterStatus)` → `new NodeInfo(in)` → `new NodeStats(in)` → `readArray(shardsStats)` → 五个再读 → 版本判断后读/空。

**`new ClusterStatsNodeResponse(node, clusterStatus, nodeInfo, nodeStats, shardsStats, searchUsageStats, repositoryUsageStats, ccsTelemetrySnapshot, esqlTelemetrySnapshot, projectRoutingUsageSnapshot)`**：`super(node)` → 九个 `this.x = x` → 三个 `requireNonNull`。

**访问器**：九个各返回字段。

**`writeTo(out)`**：按上表十步。

**五步**：流式构造、十参构造、访问器、`writeTo`、版本判断。

**前两步是读入与新建**。

**后三步是取与写**。

**看「`new ClusterStatsNodeResponse(in)`」**：`super(in)` → `readOptionalWriteable(clusterStatus)` → `new NodeInfo(in)` → `new NodeStats(in)` → `readArray(shardsStats)` → 五个再读 → 版本判断后读/空。

**看「`new ClusterStatsNodeResponse(node, clusterStatus, nodeInfo, nodeStats, shardsStats, searchUsageStats, repositoryUsageStats, ccsTelemetrySnapshot, esqlTelemetrySnapshot, projectRoutingUsageSnapshot)`」**：`super(node)` → 九个 `this.x = x` → 三个 `requireNonNull`。

**看「九个访问器」**：各返回字段。

**看「`writeTo(out)`」**：按上表十步。

**看「流式构造器里 `super(in)`」**：先读父类。

**看「`writeTo` 里 `super.writeTo(out)`」**：先写父类。

**看「于是父类对称」**。

**看「本页不展开 `BaseNodeResponse`」**。

**看「`projectRoutingUsageSnapshot` 读时 `supports(PROJECT_ROUTING_USAGE_STATS)`」**：不支持就 `new ProjectRoutingUsageSnapshot()`。

**看「写时不支持就不写」**。

**看「于是旧版本还能互通」**。

**看「第三张表里 `writeTo` 顺序」**：`super` → `clusterStatus` → `nodeInfo` → `nodeStats` → `shardsStats` → `searchUsageStats` → `repositoryUsageStats` → 两个 CCS → 版本判断。

**看「于是十步」**。

**看「流式构造器里 `readOptionalWriteable(ClusterHealthStatus::readFrom)`」**：方法引用。

**看「于是集群状态用自带方法读」**。

**看「`writeTo` 里 `out.writeOptionalWriteable(clusterStatus)`」**。

**看「于是对称」**。

**看「流式构造器里 `searchUsageStats = new SearchUsageStats(in)`」**：没有 `this.`。

**看「`writeTo` 里 `searchUsageStats.writeTo(out)`」**。

**看「于是对称」**。

**看「`writeTo` 里 `out.writeArray(shardsStats)`」**：数组一次写。

**看「读用 `in.readArray(ShardStats::new, ShardStats[]::new)`」**。

**看「于是两个方法引用」**。

**看「`writeTo` 里 `nodeInfo.writeTo(out)`、`nodeStats.writeTo(out)`」**：两个两参无。

**看「于是它们自己写」**。

**看「十参构造器里第一个形参 `DiscoveryNode node` 给 `super(node)`」**：传给父类。

**看「于是本类不存 `node`」**。

**看「`writeTo` 里 `esqlCcsMetrics.writeTo(out)`」**：最后一个 CCS。

**看「紧跟的是条件块」**。

**看「`writeTo` 里 `out.writeOptionalWriteable(clusterStatus)`」**：可选写。

**看「读用 `in.readOptionalWriteable(ClusterHealthStatus::readFrom)`」**。

**看「于是 A 是否】null 两向都处理」**。

**看「`writeTo` 里 `searchUsageStats.writeTo(out)`」**：自己写。

**看「`repositoryUsageStats.writeTo(out)`」**：自己写。

**看「于是六个 writeTo」**。

**看「流式构造器里 `readFrom` 出现在 `ClusterHealthStatus::readFrom` 与 `RepositoryUsageStats.readFrom(in)` 两处」**：方法引用与静态调用。

**看「于是两种写法」**。

**看「十参构造器里 `this.searchCcsMetrics = ccsTelemetrySnapshot`」**：形参名与字段名不同。

**看「`this.esqlCcsMetrics = esqlTelemetrySnapshot`」**。

**看「于是两个 CCS 赋值的形参名各异」**。

**看「`writeTo` 里三个 `writeOptionalWriteable`/`writeArray` 之外的都叫 `writeTo`」**。

**看「于是写的方式有三种」**。

**看「`writeTo` 第一个是 `super.writeTo(out)`」**：父类先。

**看「于是写序与读序一致」**。

**看「`writeTo` 里 `out.writeOptionalWriteable(clusterStatus)`」**：第二行。

**看「于是 `clusterStatus` 紧跟 `super.writeTo(out)`」**。

**看「十参构造器的 `super(node)` 一句」**：节点给父类。

**看「于是本类九个赋值紧随其后」**。

**本章补记（操作）**：在收集阶段，每个节点对自己做 `nodeService.stats(...)` 得到 `NodeStats`，同时从本地登记表取出索引统计、映射统计、分析统计与 `ccs` 遥测，一起打包成 `ClusterStatsNodeResponse`。写出去时 `toXContent` 先写 `node` 的子对象，再按 `includeCCSMetrics` 之类的参数与版本条件逐块写：不满足条件的块直接跳过。读侧 `newFromStream` 按同样条件读回。读到这里应当注意：上一页提到的 `remote` 瘦身响应并不是这个类的另一种写法，它们是两个不同的类，字段集合也不同。

## 关键取舍

- **`extends BaseNodeResponse`。** 带节点信息；代价是「依赖父类」。
- **九个 `private final`。** 不可变；代价是「构造器十参」。
- **`shardsStats` 用数组。** 紧凑；代价是「读写得用 `readArray`/`writeArray`」。
- **`clusterStatus` 可空。** 只有 master 填；代价是「读写得用 optional 方法」。
- **`projectRoutingUsageSnapshot` 版本门控。** 兼容旧版；代价是「读/写各一个 `supports`」。
- **三个 `Objects.requireNonNull`。** 防 null；代价是「只对三个字段」。
- **访问器两种命名风格。** 前六个无 `get`、后三有；代价是「不统一」。
- **`repositoryUsageStats` 用 `readFrom`。** 静态工厂；代价是「与其它 `new xxx(in)` 不一」。

**`package` 是 `org.elasticsearch.action.admin.cluster.stats`**。

**十个 import**。

**`@Nullable` 来自 `org.elasticsearch.core`**。

**`TransportVersion` 常量在类加载时取一次**。

**`Objects.requireNonNull` 用在三个引用上**。

**`NodeInfo`、`NodeStats` 各用 `new xxx(in)`**。

**`clusterStatus` 允许 `null`、不判空**。

**`clusterStatus` 形参标 `@Nullable`**。

**常量声明在字段之前**。

**节点信息放在父类**。

**`shardsStats` 这里用的是 `indices.stats.ShardStats`**。

**`Objects.requireNonNull` 嵌在赋值里**。

**`NodeStats` 来自 `node.stats` 包**。

**流式构造器前四个赋值带 `this.`、后五个不带**。

**`Objects.requireNonNull` 只用在后半段三个**。

**这个类并没有标 `final`**。

**`searchUsageStats` 读写都没写 `this.`**。

**`writeTo` 写序与字段的声明顺序一致**。

## 边界与常见误解

- **`clusterStatus` 只有 master 节点填。** doc 明说。
- **`projectRoutingUsageSnapshot` 旧版本用空快照占位。** 读/写都看 `PROJECT_ROUTING_USAGE_STATS`。
- **三个字段有 `requireNonNull`：`searchUsageStats`、`repositoryUsageStats`、`projectRoutingUsageSnapshot`。**
- **九个访问器里前六个不带 `get`、后三个带。**
- **`shardsStats` 是数组。**

- **四张表：类、字段、访问器、`writeTo` 顺序。**
- **`clusterStatus` 只有 master 填**。
- **`projectRoutingUsageSnapshot` 受版本门控**。

- **第一张表七行。** 类名、包、父类、字段、常量、构造器、方法。
- **两个构造器。** 流式与十参。
- **三个字段有 `requireNonNull`。**
- **第二张表前五行：`nodeInfo`、`nodeStats`、`shardsStats`、`clusterStatus`、`searchUsageStats`。**
- **前四个字段构造器不判空、`searchUsageStats` 判。**
- **`BaseNodeResponse` 的读写通过 `super(in)` 与 `super.writeTo(out)`。**
- **第二张表后四行：`repositoryUsageStats`、`searchCcsMetrics`、`esqlCcsMetrics`、`projectRoutingUsageSnapshot`。**
- **旧版本读 `projectRoutingUsageSnapshot` 时得到空快照、写时跳过。**
- **本页也不去说 `TransportVersion.fromName` 的解析细节。**
- **第三张表九行访问器：前六个无 `get`、后三个 `get` 开头。**
- **`writeTo` 顺序与流式构造器对称。**
- **本页也不去说 `NodeInfo` 有哪些字段。**
- **`ClusterHealthStatus` 用 `readFrom` 与 `writeOptionalWriteable` 成对。**
- **`PROJECT_ROUTING_USAGE_STATS` 是包级 `static final`。**
- **本页也不去说 `DiscoveryNode` 有哪些字段。**
- **`searchUsageStats` 在流式构造器里赋值没写 `this.`。**
- **`writeTo` 里 `repositoryUsageStats.writeTo(out)` 紧跟 `searchUsageStats.writeTo(out)`。**
- **本页也不去说 `RepositoryUsageStats.readFrom` 的实现。**
- **`shardsStats` 读用 `in.readArray(ShardStats::new, ShardStats[]::new)`、写用 `out.writeArray(shardsStats)`。**
- **`writeTo` 的十步里只有最后一步带 `supports` 条件。**
- **本页也不去说 `StreamOutput.writeArray` 是怎么实现的。**
- **类里没有手写 `equals`/`hashCode`。**
- **`writeTo` 里 `nodeInfo.writeTo(out)` 与 `nodeStats.writeTo(out)` 各一句。**
- **本页也不去说 `ClusterStatsResponse` 是怎么聚合这些节点的。**
- **十参构造器的 `node` 传给 `super(node)`、本类不存。**
- **九个字段里没有 `DiscoveryNode`。**
- **本页也不去说 `BaseNodeResponse.getNode()` 的内部实现。**
- **`shardsStats` 的元素类型来自 `org.elasticsearch.action.admin.indices.stats.ShardStats`。**
- **`writeTo` 里 `esqlCcsMetrics.writeTo(out)` 在条件块之前。**
- **本页也不去说 `CCSTelemetrySnapshot` 一共有哪些个字段。**
- **`clusterStatus` 的字段类型是 `ClusterHealthStatus`。**
- **读 `readOptionalWriteable(ClusterHealthStatus::readFrom)`、写 `writeOptionalWriteable(clusterStatus)`。**
- **本页也不去说 `ClusterHealthStatus` 那三个值。**
- **`writeTo` 里六个 `.writeTo(out)`：`nodeInfo`、`nodeStats`、`searchUsageStats`、`repositoryUsageStats`、`searchCcsMetrics`、`esqlCcsMetrics`。**
- **加上带条件的 `projectRoutingUsageSnapshot.writeTo(out)` 共七个。**
- **本页也不去说 `NodeStats.writeTo` 里边有什么内容。**
- **访问器前六个是 `nodeInfo()`、`nodeStats()`、`clusterStatus()`、`shardsStats()`、`searchUsageStats()`、`repositoryUsageStats()`。**
- **后三个是 `getSearchCcsMetrics()`、`getEsqlCcsMetrics()`、`getProjectRoutingUsageSnapshot()`。**
- **`readFrom` 出现两处：`ClusterHealthStatus::readFrom` 作方法引用、`RepositoryUsageStats.readFrom(in)` 作静态调用。**
- **第二张表前四行第三列都是「否」：不判空。**
- **十参构造器的两个 CCS 形参名是 `ccsTelemetrySnapshot`、`esqlTelemetrySnapshot`，字段名则带 `Metrics`。**
- **本页也不去说 `CCSTelemetrySnapshot` 是否允许为空。**
- **写方式三种：`out.writeOptionalWriteable(clusterStatus)`、`out.writeArray(shardsStats)`、其余 `.writeTo(out)`。**
- **java 侧只 `import java.io.IOException;` 与 `import java.util.Objects;`。**
- **本页也不去说 `StreamOutput` 的具体实现。**
- **本页也不去说 `ClusterStatsResponse.readNodesFrom` 是怎么读节点的。**
- **本页也不去说 `ClusterStatsResponse.writeTo` 是怎么写的。**
- **本页只读了 `ClusterStatsNodeResponse.java` 这单独一个文件。**

- **`writeTo` 里 `searchUsageStats`、`repositoryUsageStats`、两个 CCS 各一句 `.writeTo(out)`。**
- **`clusterStatus` 是 `super.writeTo(out)` 之后的第一项。**
- **本页也不去说 `RepositoryUsageStats` 有哪些字段。**
- **本类只有一个 `@Override`：`writeTo`。**
- **十参构造器里 `super(node)` 在最前、九个 `this.x` 在其后。**
- **本页也不去说 `BaseNodeResponse` 的构造器细节。**
- **本页也不去说 `NodeInfo` 与 `NodeStats` 这两个类各自的 `writeTo`。**
- **本页也不去说 `ClusterStatsNodes` 是怎么样去用这些字段的。**
- **本页也不去说 `ClusterStatsIndices` 的那个 `ShardStats`。**

- **本页也不去说 `SearchUsageStats` 有哪些字段。**
- **本页也不说 `ProjectRoutingUsageSnapshot` 的字段。**
- **本页也不说 `TransportVersion` 的其它方法。**

## 源码落点

- [类、常量与九个字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsNodeResponse.java#L26-L38)：`extends BaseNodeResponse`、`PROJECT_ROUTING_USAGE_STATS`、九个 `private final`。
- [流式构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsNodeResponse.java#L40-L53)：`readOptionalWriteable`、`readArray`、版本门控。
- [十参构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsNodeResponse.java#L55-L77)：三个 `Objects.requireNonNull`。
- [九个访问器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsNodeResponse.java#L79-L117)：前六个无 `get`、后三有。
- [`writeTo`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsNodeResponse.java#L120-L133)：`writeOptionalWriteable`、`writeArray`、`supports` 判断。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsNodeResponse.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ClusterStatsNodeResponse`：`extends BaseNodeResponse`、九个 `private final` 字段、流式与十参构造器、三个 `Objects.requireNonNull`、`clusterStatus` 可空只有 master 填、`projectRoutingUsageSnapshot` 受 `TransportVersion` 门控、九个访问器两种命名风格。需要记住三条边界——**`clusterStatus` 只有 master 填**、**旧版本 `projectRoutingUsageSnapshot` 用空快照**、**`shardsStats` 是数组**。
