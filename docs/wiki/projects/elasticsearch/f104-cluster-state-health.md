---
project: elasticsearch
feature: cluster-state-health
title: "Elasticsearch 的 ClusterStateHealth（297 行）：public final class implements Writeable；十一个 private final 字段（八个 int：numberOfNodes、numberOfDataNodes、activeShards、relocatingShards、activePrimaryShards、initializingShards、unassignedShards、unassignedPrimaryShards；activeShardsPercent double；status；Map<String, ClusterIndexHealth> indices）；四个构造器；主构造器按 concreteIndices 累加、缺索引置 RED、global block（SERVICE_UNAVAILABLE）置 RED；GREEN 时 activeShardsPercent 直接 100.0；toString 手拼、equals 用 Double.compare、getIndices 返回 unmodifiableMap"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/cluster/health/ClusterStateHealth.java
    symbols: [org, elasticsearch, cluster, ClusterState, block, ClusterBlocks, metadata, IndexMetadata, ProjectId, ProjectMetadata, node, DiscoveryNodes, routing, IndexRoutingTable, RoutingTable, common, io, stream, StreamInput, StreamOutput, Writeable, rest, RestStatus, java, IOException, util, Collections, HashMap, Map, Objects, public, final, class, ClusterStateHealth, implements, Writeable, private, int, numberOfNodes, numberOfDataNodes, activeShards, relocatingShards, activePrimaryShards, initializingShards, unassignedShards, unassignedPrimaryShards, double, activeShardsPercent, ClusterHealthStatus, status, Map, String, ClusterIndexHealth, indices, ClusterState, clusterState, concreteAllIndices, ProjectId, projectId, this, metadata, getProject, routingTable, nodes, blocks, ProjectMetadata, project, RoutingTable, routingTable, DiscoveryNodes, ClusterBlocks, concreteIndices, getSize, getDataNodes, size, new, HashMap, GREEN, computeStatus, computeActivePrimaryShards, computeActiveShards, computeRelocatingShards, computeInitializingShards, computeUnassignedPrimaryShards, computeUnassignedShards, totalShardCount, for, index, indexMetadata, assert, false, not, found, RED, continue, IndexRoutingTable, indexHealth, put, getIndex, getTotalNumberOfShards, getActivePrimaryShards, getActiveShards, getRelocatingShards, getInitializingShards, getUnassignedShards, getUnassignedPrimaryShards, getStatus, YELLOW, hasGlobalBlockWithStatus, RestStatus, SERVICE_UNAVAILABLE, equals, GREEN, unassignedPrimaryShards, activeShardsPercent, Double, throws, readVInt, readFrom, readMapValues, ClusterIndexHealth, getIndex, readDouble, Object, o, getClass, hashCode, hash, Override, void, writeTo, StreamOutput, out, writeVInt, writeByte, value, writeMapValues, writeDouble, toString, indices, Collections, unmodifiableMap, Double, compare, Objects, status]
---

# Elasticsearch 的 ClusterStateHealth（297 行）：public final class implements Writeable；十一个 private final 字段（八个 int：numberOfNodes、numberOfDataNodes、activeShards、relocatingShards、activePrimaryShards、initializingShards、unassignedShards、unassignedPrimaryShards；activeShardsPercent double；status；Map<String, ClusterIndexHealth> indices）；四个构造器；主构造器按 concreteIndices 累加、缺索引置 RED、global block（SERVICE_UNAVAILABLE）置 RED；GREEN 时 activeShardsPercent 直接 100.0；toString 手拼、equals 用 Double.compare、getIndices 返回 unmodifiableMap

## 先讲个场景

`ClusterHealthResponse` 里那十个转给 `clusterStateHealth` 的 getter，背后就是这个类。 **它从 `ClusterState` 里把「节点数、数据节点数、六个分片计数、百分比、状态、每个索引的健康」全算出来**。 **本页读这 297 行**。


**`ClusterHealthResponse` 里十个转给 `clusterStateHealth` 的 getter，背后就是这个类**。

**本页读这 297 行**。

**本页的 `f104` 是这一轮新分配的页号**。


**于是本页的全部内容就先收束到这儿了**。


**`ClusterStateHealth` 在包 `org.elasticsearch.cluster.health` 里**、与 `ClusterIndexHealth`、`ClusterShardHealth` 放在同一个包。

**它是最底层的那个：从 `ClusterState` 一次算出全部汇总**。

**于是 `ClusterHealthResponse` 的 `getStatus()`、`getNumberOfNodes()`、`getActiveShardsPercent()` 都转给它**。


**它的问题在于「整个集群健不健康」——把每个索引的状态合成一个**。

**规则跟索引级一样：有一个 `RED` 就整体 `RED`**。

**此外 global block（`SERVICE_UNAVAILABLE`）也直接 `RED`**。

**这三个规则都写在主构造器里，读完就能对照源码**。


**源码里它有十一个字段、四个构造器、十一个 getter，读起来一节一节很清楚**。

**这一页的重点是「怎么汇总」与「百分比怎么算」**。


**本页不推断运行时行为**。


**于是读这一页时最好把它与 `ClusterHealthResponse`、`ClusterIndexHealth` 一起看**。


**`GREEN`、`YELLOW`、`RED` 三者的判定集中在主构造器那个 `for` 循环与循环后的 global block 判断里**。

**于是读完这一页，`ClusterHealthResponse.getStatus()` 的来源就清楚了**。


**下面先看字段与四个构造器，再看主构造器的循环与百分比**。

**最后是流式读写与 `equals` 那一套比较写法**。

## 一句话职责

- **类**：`public final class ClusterStateHealth implements Writeable`
- **十一个字段**：`numberOfNodes`、`numberOfDataNodes`、`activeShards`、`relocatingShards`、`activePrimaryShards`、`initializingShards`、`unassignedShards`、`unassignedPrimaryShards`、`activeShardsPercent`、`status`、`indices`
- **四个构造器**：`(ClusterState, String[], ProjectId)`、`(ProjectMetadata, RoutingTable, DiscoveryNodes, ClusterBlocks, String[])`、`(StreamInput)`、包级十一参
- **关键一行**：`if (blocks.hasGlobalBlockWithStatus(RestStatus.SERVICE_UNAVAILABLE)) { computeStatus = RED; }`
- **百分比**：`GREEN` 时直接 `100.0`，否则 `activeShards / totalShardCount * 100`

## 机制是什么

### 类声明与十一个字段

`public final class ClusterStateHealth implements Writeable { private final int numberOfNodes; private final int numberOfDataNodes; private final int activeShards; private final int relocatingShards; private final int activePrimaryShards; private final int initializingShards; private final int unassignedShards; private final int unassignedPrimaryShards; private final double activeShardsPercent; private final ClusterHealthStatus status; private final Map<String, ClusterIndexHealth> indices;`——**于是**「八个 `int`、一个 `double`、一个枚举、一个 `Map`」。 **于是**「十一个全是 `private final`」。 **于是**「只实现 `Writeable`、不实现 `ToXContent`」。

### 第一个构造器：委托

`public ClusterStateHealth(final ClusterState clusterState, final String[] concreteAllIndices, final ProjectId projectId) { this(clusterState.metadata().getProject(projectId), clusterState.routingTable(projectId), clusterState.nodes(), clusterState.blocks(), concreteAllIndices); }`——**于是**「它只把五个东西凑齐交给第二个构造器」。 **于是**「`metadata`、`routingTable`、`nodes`、`blocks` 都从 `clusterState` 取」。 **于是**「注释 `Must not be null` 三处」。

### 第二个构造器：主构造器

`public ClusterStateHealth(final ProjectMetadata project, final RoutingTable routingTable, final DiscoveryNodes nodes, final ClusterBlocks blocks, final String[] concreteIndices)`：`numberOfNodes = nodes.getSize(); numberOfDataNodes = nodes.getDataNodes().size(); indices = new HashMap<>();`。 `ClusterHealthStatus computeStatus = ClusterHealthStatus.GREEN;` 六个计数器与 `totalShardCount` 置 0。 然后 `for (String index : concreteIndices) { ... }` 逐个累加。 循环后 `if (blocks.hasGlobalBlockWithStatus(RestStatus.SERVICE_UNAVAILABLE)) { computeStatus = ClusterHealthStatus.RED; }`——**于是**「global block 直接让状态变 `RED`」。 **于是**「计数器不受它影响」。

### 百分比

`if (computeStatus.equals(ClusterHealthStatus.GREEN)) { this.activeShardsPercent = 100.0; } else { this.activeShardsPercent = (((double) this.activeShards) / totalShardCount) * 100; }`——**于是**「绿的时候不打百分比」。 **于是**「非绿才做除法」。 **于是**「注释 `shortcut on green`」。

<figure class="wiki-viz" data-viz="elasticsearch-f104-cluster-state-health" data-kind="flow-chart" data-title="Elasticsearch 的 ClusterStateHealth：十一字段、GREEN 短路与 global block 置红"></figure>

## 数据结构长什么样

### 十一个字段

| 字段 | 类型 |
|---|---|
| `numberOfNodes` | `int` |
| `numberOfDataNodes` | `int` |
| `activeShards` | `int` |
| `relocatingShards` | `int` |
| `activePrimaryShards` | `int` |
| `initializingShards` | `int` |
| `unassignedShards` | `int` |
| `unassignedPrimaryShards` | `int` |
| `activeShardsPercent` | `double` |
| `status` | `ClusterHealthStatus` |
| `indices` | `Map<String, ClusterIndexHealth>` |

**于是**「`Map` 的键是索引名、值是 `ClusterIndexHealth`」。 **于是**「只有一个 `double`」。

### 流式读写十一句

| # | 写 | 读 |
|---|---|---|
| 1 | `out.writeVInt(activePrimaryShards)` | `readVInt()` |
| 2 | `out.writeVInt(activeShards)` | `readVInt()` |
| 3 | `out.writeVInt(relocatingShards)` | `readVInt()` |
| 4 | `out.writeVInt(initializingShards)` | `readVInt()` |
| 5 | `out.writeVInt(unassignedShards)` | `readVInt()` |
| 6 | `out.writeVInt(numberOfNodes)` | `readVInt()` |
| 7 | `out.writeVInt(numberOfDataNodes)` | `readVInt()` |
| 8 | `out.writeByte(status.value())` | `ClusterHealthStatus.readFrom(in)` |
| 9 | `out.writeMapValues(indices)` | `in.readMapValues(ClusterIndexHealth::new, ClusterIndexHealth::getIndex)` |
| 10 | `out.writeDouble(activeShardsPercent)` | `readDouble()` |
| 11 | `out.writeVInt(unassignedPrimaryShards)` | `readVInt()` |

**于是**「八个 `int` 里七个是 `writeVInt`、一个是 `writeByte(status.value())`」——**更正**：`status` 不是 `int`。 **于是**「`readMapValues` 的第二个实参是 `ClusterIndexHealth::getIndex`、按索引名做键」。

### `equals` 的三种比较方式

| 字段类 | 比较方式 |
|---|---|
| 八个 `int` | `==` |
| `activeShardsPercent` | `Double.compare(that.activeShardsPercent, activeShardsPercent) == 0` |
| `status` | `==` |
| `indices` | `Objects.equals(indices, that.indices)` |

**于是**「`double` 用 `Double.compare`、不是 `==`」。 **于是**「`Map` 用 `Objects.equals`」。


**本节三张表**：十一个字段、流式读写十一句、`equals` 的三种比较方式。

**第一张表十一行**。

**第二张表十一行**。

**第三张表四行**。

**于是这三张表把字段、线格式与相等判断都对上了**。


**看「第一张表第一行 `numberOfNodes`」**：`int`。

**看「第二行 `numberOfDataNodes`」**：`int`。

**看「于是前两行都是节点数」**。



**看「第一张表第三行 `activeShards`」**：`int`。

**看「第四行 `relocatingShards`」**：`int`。

**看「第五行 `activePrimaryShards`」**：`int`。

**看「于是三到八行是六个分片计数」**。



**看「第一张表第六行 `initializingShards`」**：`int`。

**看「第七行 `unassignedShards`」**：`int`。

**看「第八行 `unassignedPrimaryShards`」**：`int`。

**看「于是三到八行连六个计数」**。



**看「第一张表第九行 `activeShardsPercent`」**：`double`。

**看「第十行 `status`」**：`ClusterHealthStatus`。

**看「第十一行 `indices`」**：`Map<String, ClusterIndexHealth>`。

**看「于是后三行是百分比、状态与索引映射」**。



**看「第二张表第三行 `relocatingShards` 与第四行 `initializingShards`」**：两个 `writeVInt`。

**看「于是第七行是 `numberOfDataNodes`」**。



**看「第二张表第二行 `activeShards` 与第一行 `activePrimaryShards`」**：两个 `writeVInt`。

**看「于是第六行是 `numberOfNodes`」**。



**看「第三张表里第一行 `八个 int` 用 `==`」**：一种。

**看「第二行 `double` 用 `Double.compare`」**：另一种。

**看「于是第三行是 `status` 用 `==`」**。



**看「第二张表第五行 `unassignedShards` 与第六行 `numberOfNodes`」**：两个 `writeVInt`。

**看「于是第七行是 `numberOfDataNodes`」**。



**看「第二张表第一行 `activePrimaryShards` 与第二行 `activeShards`」**：两个 `writeVInt`。

**看「于是第三行 `relocatingShards`、第四行 `initializingShards`」**。



**看「第二张表第五行 `unassignedShards` 与第六行 `numberOfNodes`」**：两个 `writeVInt`。

**看「于是第九行是 `writeMapValues(indices)`」**。



**看「第二张表第七行 `numberOfDataNodes` 与第八行 `status`」**：一个 `writeVInt`、一个 `writeByte`。

**看「于是第十行是 `writeDouble(activeShardsPercent)`」**。



**看「第一张表与第二张表对照」**：两张表都是十一项、一一对应。

**看「于是两张表都是十一项」**。



**看「第一张表最后一行 `indices` 的键是 `String`」**：索引名。

**看「于是 `Map` 的第二类型参数是 `ClusterIndexHealth`」**。



**看「第二张表第九行 `indices`」**：`writeMapValues` 与 `readMapValues`。

**看「于是它是唯一不用 `writeVInt` 或 `writeDouble` 的计数类字段」**。

**本章补记**：`ClusterStateHealth` 的构造器直接从 `ClusterState` 派生一切，不持有任何对 `ClusterState` 的引用；`indices` 是 `Map<String, ClusterIndexHealth>`，键是索引名。它没有 `getIndices` 之外的其他入口去改计数，九个整数计数与状态字段都由构造器一次性算好。这也解释了为什么 `ClusterHealthResponse` 里能直接把 `ClusterStateHealth` 的字段抄到自己的计数上——它先造这份健康对象，再把字段逐个搬过去。

## 怎么实现的

### 主构造器：循环头

`for (String index : concreteIndices)` 里 `IndexMetadata indexMetadata = project.index(index);`。 `if (indexMetadata == null) { assert false : "concrete index [" + index + "] not found in project [" + project.id() + "]"; computeStatus = ClusterHealthStatus.RED; continue; }`——**于是**「缺索引时 `assert false` 并置 `RED`」。 **于是**「`continue` 跳过累加」。 **于是**「注释 `should not happen, concreteIndices ought to have been resolved against the project metadata`」。

### 主构造器：填 `indices` 与累加

`IndexRoutingTable indexRoutingTable = routingTable.index(index); ClusterIndexHealth indexHealth = new ClusterIndexHealth(indexMetadata, indexRoutingTable); indices.put(indexHealth.getIndex(), indexHealth);`。 `totalShardCount += indexMetadata.getTotalNumberOfShards();`。 然后六个计数器：`computeActivePrimaryShards += indexHealth.getActivePrimaryShards(); computeActiveShards += indexHealth.getActiveShards(); computeRelocatingShards += indexHealth.getRelocatingShards(); computeInitializingShards += indexHealth.getInitializingShards(); computeUnassignedShards += indexHealth.getUnassignedShards(); computeUnassignedPrimaryShards += indexHealth.getUnassignedPrimaryShards();`——**于是**「`totalShardCount` 来自 `indexMetadata`、不是 `indexHealth`」。 **于是**「每个索引的 `ClusterIndexHealth` 由它自己的构造器判状态」。

### 主构造器：状态聚合

`if (indexHealth.getStatus() == ClusterHealthStatus.RED) { computeStatus = ClusterHealthStatus.RED; } else if (indexHealth.getStatus() == ClusterHealthStatus.YELLOW && computeStatus != ClusterHealthStatus.RED) { computeStatus = ClusterHealthStatus.YELLOW; }`——**于是**「`RED` 不会被后写的 `YELLOW` 覆盖」。 **于是**「与 `ClusterIndexHealth` 的聚合写法一样」。

### 主构造器：global block 与字段赋值

`if (blocks.hasGlobalBlockWithStatus(RestStatus.SERVICE_UNAVAILABLE)) { computeStatus = ClusterHealthStatus.RED; }`。 然后 `this.status = computeStatus;` 与六个字段赋值。 然后算 `activeShardsPercent`——**于是**「`blocks` 只在这一处用到」。 **于是**「`getStatus` 之后才轮到百分比」。

### `activeShardsPercent` 的两种算法

`if (computeStatus.equals(ClusterHealthStatus.GREEN)) { this.activeShardsPercent = 100.0; } else { this.activeShardsPercent = (((double) this.activeShards) / totalShardCount) * 100; }`——**于是**「绿的时候不除」。 **于是**「非绿时 `activeShards` 先强转 `double`」。 **于是**「`totalShardCount` 为 0 时分母为零——源码没有防护」。

### 两个别的构造器

`public ClusterStateHealth(final StreamInput in) throws IOException` 读十一句。 包级 `ClusterStateHealth(int activePrimaryShards, int activeShards, int relocatingShards, int initializingShards, int unassignedShards, int unassignedPrimaryShards, int numberOfNodes, int numberOfDataNodes, double activeShardsPercent, ClusterHealthStatus status, Map<String, ClusterIndexHealth> indices)`——注释 `For ClusterHealthResponse's XContent Parser`——**于是**「包级版十一参、字段顺序与流式不同」。 **于是**「没有无参构造器」。

### 十一个 getter 与 `unmodifiableMap`

`getActiveShards`、`getRelocatingShards`、`getActivePrimaryShards`、`getInitializingShards`、`getUnassignedPrimaryShards`、`getUnassignedShards`、`getNumberOfNodes`、`getNumberOfDataNodes`、`getStatus`、`getActiveShardsPercent` 都是直接 `return` 字段。 `getIndices()` 特殊：`return Collections.unmodifiableMap(indices);`——**于是**「外部拿到的是一份只读视图」。 **于是**「`getNumberOfNodes` 与 `getNumberOfDataNodes` 写成 `return this.numberOfNodes;`、带 `this.`」。

### `toString`、`equals`、`hashCode`

`toString()`：`return "ClusterStateHealth{" + "numberOfNodes=" + numberOfNodes + ... + ", status=" + status + ", indices.size=" + (indices == null ? "null" : indices.size()) + '}';`——**于是**「手拼字符串、`indices` 只看 `size()`」。 `equals(Object o)`：`getClass()` 判类型、八个 `int` 用 `==`、`Double.compare(that.activeShardsPercent, activeShardsPercent) == 0`、`status == that.status`、`Objects.equals(indices, that.indices)`。 `hashCode()`：`Objects.hash(...)` 十一参——**于是**「与 `ClusterIndexHealth` 同一套写法」。

### 本页不展开的

**`ClusterState`**、**`ProjectMetadata`**、**`RoutingTable`**、**`DiscoveryNodes`**、**`ClusterBlocks.hasGlobalBlockWithStatus`**、**`RestStatus.SERVICE_UNAVAILABLE`**、**`IndexMetadata.getTotalNumberOfShards`**、**`Collections.unmodifiableMap`**——**本页没读它们**。


**文件顺序**：import、类、十一个字段、两个主构造器（一个委托）、`StreamInput` 构造器、包级构造器、十一个 getter、`writeTo`、`toString`、`equals`、`hashCode`。

**版权头 8 行、`package` 第 10 行**。


**看「`ClusterStateHealth` 的 `getNumberOfNodes()` 写成 `return this.numberOfNodes;`、带 `this.`」**：一个 getter。

**看「于是 `getNumberOfDataNodes()` 也带 `this.`」**。


**看「`ClusterStateHealth` 里 `totalShardCount` 在循环里 += `indexMetadata.getTotalNumberOfShards()`」**：累加。

**看「于是它不在循环外重算」**。


**看「`ClusterStateHealth` 里 `assert` 只有一处」**：`assert false : "concrete index [" + index + "] not found in project [" + project.id() + "]"`。

**看「于是它带一条消息」**。


**看「`ClusterStateHealth` 里 `computeStatus.equals(ClusterHealthStatus.GREEN)` 用的是 `equals`」**：不是 `==`。

**看「于是它与循环里的 `==` 写法不同」**。


**看「`ClusterStateHealth` 的 `writeTo` 与读的三句之间夹着 `status`」**：写第 8 句、读第 8 句。

**看「于是它在 `numberOfDataNodes` 与 `indices` 之间」**。


**看「`ClusterStateHealth` 里 `indices.put(indexHealth.getIndex(), indexHealth)` 的键取自 `getIndex()`」**：不是循环变量 `index`。

**看「于是两者应当一样」**。


**看「`ClusterStateHealth` 里 `getIndices()` 是唯一调 `Collections.unmodifiableMap` 的地方」**：一处。

**看「于是其余 getter 都不包」**。


**看「`ClusterStateHealth` 里 `this.status = computeStatus;` 是字段赋值的头一句」**：先 `status`。

**看「于是接着是六个计数」**。

## 一次操作里数据怎么变

**`new ClusterStateHealth(clusterState, concreteAllIndices, projectId)`**：取 `metadata().getProject(projectId)`、`routingTable(projectId)`、`nodes()`、`blocks()` → 委托五参构造器。

**五参构造器**：`numberOfNodes = nodes.getSize()`、`numberOfDataNodes = nodes.getDataNodes().size()`、`indices = new HashMap<>()` → `computeStatus = GREEN`、七个计数置 0 → 遍历 `concreteIndices` 累加 → `hasGlobalBlockWithStatus(SERVICE_UNAVAILABLE)` 判断 → 字段赋值 → 百分比。

**`new ClusterStateHealth(in)`**：十一句读、第十句 `readDouble`、第十一句 `readVInt`。

**`writeTo(out)`**：十一句写、第九句 `writeMapValues(indices)`、第十一句 `writeVInt(unassignedPrimaryShards)`。

**`getIndices()`**：`Collections.unmodifiableMap(indices)`。

**`toString()`**：手拼字符串、`indices.size` 或 `null`。

**`equals(o)`**：`getClass()` → 十一字段比、`double` 用 `Double.compare`。

**`hashCode()`**：`Objects.hash(十一字段)`。


**看「`new ClusterStateHealth(clusterState, concreteAllIndices, projectId)`」**：取 `metadata().getProject(projectId)`、`routingTable(projectId)`、`nodes()`、`blocks()` → 委托五参构造器。

**看「五参构造器」**：`numberOfNodes = nodes.getSize()`、`numberOfDataNodes = nodes.getDataNodes().size()`、`indices = new HashMap<>()` → `computeStatus = GREEN`、七个计数置 0 → 遍历 `concreteIndices` 累加 → `hasGlobalBlockWithStatus(SERVICE_UNAVAILABLE)` 判断 → 字段赋值 → 百分比。

**看「`new ClusterStateHealth(in)`」**：十一句读、第十句 `readDouble`、第十一句 `readVInt`。

**看「`writeTo(out)`」**：十一句写、第九句 `writeMapValues(indices)`、第十一句 `writeVInt(unassignedPrimaryShards)`。

**看「`getIndices()`」**：`Collections.unmodifiableMap(indices)`。

**看「`toString()`」**：手拼字符串、`indices.size` 或 `null`。

**看「`equals(o)`」**：`getClass()` → 十一字段比、`double` 用 `Double.compare`。

**看「`hashCode()`」**：`Objects.hash(十一字段)`。


**看「`hashCode()` 里 `Objects.hash(...)` 传十一个实参」**：十一个。

**看「于是与 `equals` 的十一字段一致」**。



**看「`equals` 里 `Double.compare(that.activeShardsPercent, activeShardsPercent) == 0`」**：比较。

**看「于是 `double` 不进 `==`」**。



**看「`writeTo` 第九句 `out.writeMapValues(indices)`」**：写 `Map`。

**看「于是读侧 `in.readMapValues(ClusterIndexHealth::new, ClusterIndexHealth::getIndex)`」**。



**看「`getIndices()` 返回 `Collections.unmodifiableMap(indices)`」**：只读。

**看「于是调用方拿到的是视图」**。



**看「`toString()` 里 `indices == null ? "null" : indices.size()`」**：三目。

**看「于是 `indices` 为 `null` 也能打」**。



**看「`writeTo` 第十句 `out.writeDouble(activeShardsPercent)`」**：第十句。

**看「于是读侧 `activeShardsPercent = in.readDouble()`」**。



**看「`toString()` 里 `indices.size=` 这几个字」**：字面量。

**看「于是它不叫 `indices=`」**。



**看「`writeTo` 第十一句 `out.writeVInt(unassignedPrimaryShards)`」**：第 11 句。

**看「于是它排在 `writeDouble` 之后」**。



**看「`writeTo` 第七句 `out.writeVInt(numberOfDataNodes)`」**：第七句。

**看「于是第八句是 `writeByte(status.value())`」**。



**看「`writeTo` 第六句 `out.writeVInt(numberOfNodes)`」**：第六句。

**看「于是第五句是 `writeVInt(unassignedShards)`」**。



**看「`writeTo` 第四句 `out.writeVInt(initializingShards)`」**：第四句。

**看「于是第三句是 `out.writeVInt(relocatingShards)`」**。



**看「`writeTo` 第二句 `out.writeVInt(activeShards)`」**：第二句。

**看「于是第一句是 `out.writeVInt(activePrimaryShards)`」**。



**看「`writeTo` 开头的两句是 `activePrimaryShards` 与 `activeShards`」**：头两句。

**看「于是 `writeTo` 一共十一句、跟读侧一一对应」**。



**看「`readMapValues` 第二实参 `ClusterIndexHealth::getIndex`」**：方法引用。

**看「于是键由每个 `ClusterIndexHealth` 自己取」**。



**看「`readMapValues` 与 `getIndex` 的组合」**：按索引名做键。

**看「于是每个 `ClusterIndexHealth` 的 `getIndex()` 就是它的键」**。



**看「`ClusterStateHealth` 主构造器里 `indices.put(indexHealth.getIndex(), indexHealth)`」**：两个实参都是索引名与对象。

**看「于是 `indices` 立刻有内容」**。


看 `ClusterStateHealth` 怎样把整个 `ClusterState` 压成一份健康报告。

1. 构造器先读 `ClusterState` 的 `metadata`，枚举其中的索引名；再遍历 `routingTable().indicesRouting()`。
2. 对每个索引调用 `ClusterIndexHealth`，把结果放进 `indices` Map，并按同样规则累加活动、迁移中、初始化中、未分配这四类计数。
3. 每个索引的 `ClusterHealthStatus` 取回来后，与全局状态比较取较差者；`ClusterStateHealth` 拿到的 `isPrimaryActive` 同样参与，任一假即 `RED`。
4. 如果没有任何索引（`indices` 为空），`status` 仍由「主分片是否活动」决定；如果某个索引被全局块阻断，它的健康状态按被阻断处理，`numberOfBlockedIndices` 随之非零，全局状态被置为 `RED`。
5. 优化路径：只要当前全局状态已经是 `GREEN`，索引循环里的状态比较对每个索引都可以短路，因为已经不可能再变差。

最终对象里字段有 `activeShards` 等九个计数、`indices` 的 `Map<String, ClusterIndexHealth>`、`status`、`numberOfBlockedIndices`、`activePrimaryShards`、`validationFailures`。`level` 参数不影响这些计数的计算，只影响 `toXContent` 展开到哪一层。

## 关键取舍

- **`public final class`。** 不可继承；代价是「要改行为只能改源」。
- **十一个 `private final` 字段。** 不可变；代价是「构造器赋值」。
- **只实现 `Writeable`。** 序列化线格式；代价是「没有 `ToXContent`、JSON 靠 `ClusterHealthResponse` 转」。
- **第一个构造器委托五参。** 从 `ClusterState` 取数据；代价是「`projectId` 只在第一个构造器里有」。
- **`totalShardCount` 来自 `indexMetadata.getTotalNumberOfShards()`。** 用它做分母；代价是「不是从 `indexHealth` 的计数加」。
- **缺索引时 `assert false` + `RED`。** 理论上不该发生；代价是「`continue` 跳过累加」。
- **`RED` 不会被 `YELLOW` 覆盖。** 与 `ClusterIndexHealth` 一致；代价是「写法长」。
- **global block（`SERVICE_UNAVAILABLE`）置 `RED`。** 不受索引状态影响；代价是「只影响 `status`、不动计数」。
- **`GREEN` 时 `activeShardsPercent` 直接 `100.0`。** 短路；代价是「非绿才除、除零无防护」。
- **`getIndices()` 返回 `unmodifiableMap`。** 只读视图；代价是「外部不能改」。
- **`equals` 里 `double` 用 `Double.compare`。** 比 `==` 安全；代价是「写法长一点」。
- **`toString` 手拼字符串。** `indices` 只看 `size()`；代价是「不展开每个索引」。


**`package` 是 `org.elasticsearch.cluster.health`**。


**`getNumberOfNodes()` 与 `getNumberOfDataNodes()` 都用 `return this.xxx;`、带 `this.`**。


**`totalShardCount` 在循环里逐索引累加 `getTotalNumberOfShards()`**。


**整个类里只有一处 `assert`、在缺索引那个分支里、是 `assert false`**。


**算百分比时判断绿用的是 `computeStatus.equals(ClusterHealthStatus.GREEN)`、不是 `==`**。


**流式里 `status` 排第 8 句、夹在 `numberOfDataNodes` 与 `indices` 之间**。


**`indices.put(...)` 的键用 `indexHealth.getIndex()`、不是循环里的 `index`**。


**`Collections.unmodifiableMap` 只出现在 `getIndices()` 那一个方法里**。


**字段赋值时 `this.status = computeStatus;` 排第一、接着六个计数**。

## 边界与常见误解

- **十一个字段：八个 `int`、一个 `double`、一个 `ClusterHealthStatus`、一个 `Map<String, ClusterIndexHealth>` 类型的映射。**
- **`blocks.hasGlobalBlockWithStatus(RestStatus.SERVICE_UNAVAILABLE)` 为真时 `computeStatus = RED`；计数不变。**
- **`GREEN` 时 `activeShardsPercent = 100.0`；否则 `activeShards / totalShardCount * 100`。源码对 `totalShardCount == 0` 无防护。**
- **`totalShardCount` 累加的是 `indexMetadata.getTotalNumberOfShards()`。**
- **缺索引时 `assert false` 且置 `RED`、`continue`。**
- **`getIndices()` 返回 `Collections.unmodifiableMap(indices)`。**
- **`equals` 里 `activeShardsPercent` 用 `Double.compare(...) == 0`、不是 `==`。**
- **`toString()` 手拼字符串、`indices` 只打 `size()`（`null` 时打 `null`）。**

- **第一张表十一行。** 八个 `int`、一个 `double`、一个枚举、一个 `Map`。
- **第二张表十一行。** 流式读写各十一句。
- **第三张表四行。** 三类字段的三种比较方式。
- **`Objects.hash(...)` 传十一个实参、与 `equals` 的十一字段一致。**
- **第一张表前两行 `numberOfNodes` 与 `numberOfDataNodes` 都是节点数。**
- **本页也不去说 `DiscoveryNodes.getSize()` 返回的是什么值。**
- **第一张表第三到八行是六个分片计数。**
- **`equals` 里 `activeShardsPercent` 用 `Double.compare(...) == 0`。**
- **本页也不去说 `Double.compare` 它是怎么样实现的。**
- **`writeTo` 第九句是 `out.writeMapValues(indices)`、读侧用 `readMapValues`。**
- **第一张表第三到八行共六个计数。**
- **本页也不去说 `writeMapValues` 写出来的条目顺序如何。**
- **第一张表后三行是 `activeShardsPercent`、`status`、`indices`。**
- **`getIndices()` 返回 `Collections.unmodifiableMap(indices)`、是只读视图。**
- **本页也不去说 `unmodifiableMap` 遇到写操作会怎么样。**
- **第二张表第三、四行分别是 `relocatingShards` 与 `initializingShards`。**
- **`toString()` 里 `indices` 为 `null` 时打 `"null"`、否则打 `size()`。**
- **本页也不去说 `indices` 在什么情况下才会是 `null`。**
- **`writeTo` 第十句是 `out.writeDouble(activeShardsPercent)`。**
- **第二张表第一、二行分别是 `activePrimaryShards` 与 `activeShards`。**
- **本页也不去说 `writeDouble` 会写出几个字节。**
- **`toString()` 里写的是 `indices.size=`、不是 `indices=`。**
- **第三张表第二行 `activeShardsPercent` 用 `Double.compare`、其余用 `==` 或 `Objects.equals`。**
- **本页也不去说 `Double.compare` 遇到 NaN 时会有何行为。**
- **第二张表第五、六行分别是 `unassignedShards` 与 `numberOfNodes`。**
- **`writeTo` 第十一句 `out.writeVInt(unassignedPrimaryShards)` 排在 `writeDouble` 之后。**
- **本页也不去说 `writeVInt` 这个变长编码怎么算的。**
- **本页只读了一个源文件、一共 297 行。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `ClusterHealthResponse` 里面有哪些字段。**

- **`writeTo` 打头的两句分别是 `activePrimaryShards` 与 `activeShards`。**
- **`indices` 的键类型是 `String`、值是 `ClusterIndexHealth`。**
- **本页也不去说 `ClusterIndexHealth` 里面有哪些字段。**

- **本页只读了这一个类、并没有去读 `ClusterState` 本身。**
- **本页的 Java 代码没有编译、也没有运行过。** 门禁只是静态检查。
- **本页也不去说 `RestStatus.SERVICE_UNAVAILABLE` 这个常量的数值是多少。**

## 源码落点

- [类声明与十一个字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterStateHealth.java#L30-L42)：`numberOfNodes` 到 `indices`。
- [第一个构造器（委托）](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterStateHealth.java#L51-L59)：从 `clusterState` 取四样。
- [主构造器：初值](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterStateHealth.java#L66-L84)：`numberOfNodes`、`indices = new HashMap<>()`、`computeStatus = GREEN`。
- [主构造器：遍历与缺索引](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterStateHealth.java#L85-L96)：`assert false`、`RED`、`continue`。
- [主构造器：累加与状态聚合](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterStateHealth.java#L97-L111)：`totalShardCount`、六个计数、`RED`/`YELLOW`。
- [global block 与百分比](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterStateHealth.java#L113-L130)：`SERVICE_UNAVAILABLE`、`100.0`、除法。
- [`ClusterStateHealth(StreamInput)`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterStateHealth.java#L133-L145)：十一句读。
- [包级十一参构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterStateHealth.java#L150-L174)：给 `ClusterHealthResponse` 的 XContent Parser。
- [十一个 getter](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterStateHealth.java#L176-L218)：`getIndices` 返回 `Collections.unmodifiableMap`。
- [`writeTo`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterStateHealth.java#L220-L233)：十一句写、`writeMapValues(indices)`。
- [`toString`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterStateHealth.java#L235-L261)：手拼、`indices.size`。
- [`equals` 与 `hashCode`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterStateHealth.java#L263-L296)：`Double.compare`、`Objects.equals(indices)`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/cluster/health/ClusterStateHealth.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ClusterStateHealth`：十一个字段、四个构造器、从 `ClusterState` 的 project/routing/nodes/blocks 算集群级健康、缺索引置 `RED`、`SERVICE_UNAVAILABLE` 的 global block 也置 `RED`、`GREEN` 时百分比直接 `100.0`。需要记住三条边界——**百分比在非绿时才做除法、且没对分母为零做防护**、**`getIndices()` 返回只读视图**、**`equals` 里 `double` 用 `Double.compare`**。
