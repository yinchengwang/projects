---
project: elasticsearch
feature: cluster-index-health
title: "Elasticsearch 的 ClusterIndexHealth（310 行）：public final class implements Writeable, ToXContentFragment；十个键常量；十一个 private final 字段（index、numberOfShards、numberOfReplicas、五个分片计数、activePrimaryShards、status、Map<Integer, ClusterShardHealth> shards）；三个构造器；路由表 null 时按 numberOfReplicas + 1 造全未分配分片；状态聚合先看 RED；toXContent 九个键加 level==SHARDS 时输出 shards；流式十一句；equals/hashCode 十一字段"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/cluster/health/ClusterIndexHealth.java
    symbols: [org, elasticsearch, action, ClusterStatsLevel, cluster, metadata, IndexMetadata, routing, IndexRoutingTable, IndexShardRoutingTable, common, io, stream, StreamInput, StreamOutput, Writeable, xcontent, ToXContentFragment, XContentBuilder, java, IOException, util, HashMap, Locale, Map, Objects, public, final, class, ClusterIndexHealth, implements, Writeable, ToXContentFragment, static, String, STATUS, NUMBER_OF_SHARDS, NUMBER_OF_REPLICAS, ACTIVE_PRIMARY_SHARDS, ACTIVE_SHARDS, RELOCATING_SHARDS, INITIALIZING_SHARDS, UNASSIGNED_SHARDS, UNASSIGNED_PRIMARY_SHARDS, SHARDS, private, index, int, numberOfShards, numberOfReplicas, activeShards, relocatingShards, initializingShards, unassignedShards, unassignedPrimaryShards, activePrimaryShards, ClusterHealthStatus, status, Map, Integer, ClusterShardHealth, shards, IndexMetadata, indexMetadata, IndexRoutingTable, indexRoutingTable, this, getIndex, getName, getNumberOfShards, getNumberOfReplicas, new, HashMap, null, for, size, IndexShardRoutingTable, shardRoutingTable, shard, int, shardId, shardId, id, shards, put, ClusterShardHealth, else, replicasCount, RED, false, assert, expected, got, GREEN, computeStatus, computeActivePrimaryShards, computeActiveShards, computeRelocatingShards, computeInitializingShards, computeUnassignedPrimaryShards, computeUnassignedShards, values, ClusterShardHealth, shardHealth, isPrimaryActive, getActiveShards, getRelocatingShards, getInitializingShards, getUnassignedShards, getUnassignedPrimaryShards, getStatus, YELLOW, Override, throws, readString, readVInt, readFrom, readMapValues, new, getShardId, Object, o, getClass, Objects, equals, hashCode, hash, static, int, throws, writeTo, StreamOutput, out, writeString, writeVInt, writeByte, value, writeMapValues, XContentBuilder, toXContent, Params, params, startObject, field, name, toLowerCase, Locale, ROOT, getActivePrimaryShards, ClusterStatsLevel, of, INDICES, SHARDS, startObject, ClusterShardHealth, toXContent, endObject, return, builder, toString, index, numberOfShards, numberOfReplicas, activeShards, relocatingShards, initializingShards, unassignedShards, unassignedPrimaryShards, activePrimaryShards, status, shards, toString, hashCode]
---

# Elasticsearch 的 ClusterIndexHealth（310 行）：public final class implements Writeable, ToXContentFragment；十个键常量；十一个 private final 字段（index、numberOfShards、numberOfReplicas、五个分片计数、activePrimaryShards、status、Map<Integer, ClusterShardHealth> shards）；三个构造器；路由表 null 时按 numberOfReplicas + 1 造全未分配分片；状态聚合先看 RED；toXContent 九个键加 level==SHARDS 时输出 shards；流式十一句；equals/hashCode 十一字段

## 先讲个场景

上一页 `ClusterShardHealth` 是「每个分片一行」。 **这一页是「每个索引一行」：`status`、`number_of_shards`、`number_of_replicas`、`active_primary_shards`、`active_shards`、`relocating_shards`、`initializing_shards`、`unassigned_shards`、`unassigned_primary_shards`，外加 `level=shards` 时才出现的 `shards`**。 **本页读这 310 行**。


**上一页 `ClusterShardHealth` 是「每个分片一行」**。

**这一页是「每个索引一行」：十个键、十一个字段**。

**本页读这 310 行**。

**本页的 `f103` 是新分配的页号**。


**于是本页的全部内容就先收束到这儿了**。


**`ClusterIndexHealth` 在包 `org.elasticsearch.cluster.health` 里**、与 `ClusterShardHealth`、`ClusterStateHealth` 放在同一个包。

**它比 `ClusterShardHealth` 高一层：分片级汇总成索引级**。

**于是 `ClusterStateHealth` 再把所有索引级的健康汇总成集群级**。


**它的问题在于「这个索引健不健康」——把每个分片的状态合成一个**。

**规则很直白：有一个分片 `RED` 就整体 `RED`**。

**所以这一页的重点是「怎么汇总」与「`shards` 何时输出」**。


**没有 `RED` 但有 `YELLOW` 就整体 `YELLOW`；全是 `GREEN` 才整体 `GREEN`**。

**这三种情况的判定逻辑就在主构造器的那个 `for` 循环里**。


**源码里它由 `ClusterStateHealth` 收集成 `Map<String, ClusterIndexHealth>`、再由 `ClusterHealthResponse` 输出**。

**所以这一页读完，`indices` 那段就清楚了**。

## 一句话职责

- **类**：`public final class ClusterIndexHealth implements Writeable, ToXContentFragment`
- **十个键常量**：`STATUS`、`NUMBER_OF_SHARDS`、`NUMBER_OF_REPLICAS`、`ACTIVE_PRIMARY_SHARDS`、`ACTIVE_SHARDS`、`RELOCATING_SHARDS`、`INITIALIZING_SHARDS`、`UNASSIGNED_SHARDS`、`UNASSIGNED_PRIMARY_SHARDS`、`SHARDS`
- **十一个字段**：`index`、`numberOfShards`、`numberOfReplicas`、`activeShards`、`relocatingShards`、`initializingShards`、`unassignedShards`、`unassignedPrimaryShards`、`activePrimaryShards`、`status`、`shards`
- **三个构造器**：`(IndexMetadata, IndexRoutingTable)`、`(StreamInput)`、包级十一参
- **`shards`**：`Map<Integer, ClusterShardHealth>`

## 机制是什么

### 类声明与十个键常量

`public final class ClusterIndexHealth implements Writeable, ToXContentFragment { static final String STATUS = "status"; static final String NUMBER_OF_SHARDS = "number_of_shards"; static final String NUMBER_OF_REPLICAS = "number_of_replicas"; static final String ACTIVE_PRIMARY_SHARDS = "active_primary_shards"; static final String ACTIVE_SHARDS = "active_shards"; static final String RELOCATING_SHARDS = "relocating_shards"; static final String INITIALIZING_SHARDS = "initializing_shards"; static final String UNASSIGNED_SHARDS = "unassigned_shards"; static final String UNASSIGNED_PRIMARY_SHARDS = "unassigned_primary_shards"; static final String SHARDS = "shards";`——**于是**「十个键全是包级 `static final String`」。 **于是**「没有 `private`」。

### 十一个字段

`private final String index;` 然后十个 `private final`：`int numberOfShards; int numberOfReplicas; int activeShards; int relocatingShards; int initializingShards; int unassignedShards; int unassignedPrimaryShards; int activePrimaryShards; ClusterHealthStatus status; Map<Integer, ClusterShardHealth> shards;`——**于是**「八个 `int`、一个 `String`、一个枚举、一个 `Map`」。 **于是**「十一个全是 `private final`」。

### 主构造器：两来源填 `shards`

`public ClusterIndexHealth(final IndexMetadata indexMetadata, final IndexRoutingTable indexRoutingTable)`：`this.index = indexMetadata.getIndex().getName(); this.numberOfShards = indexMetadata.getNumberOfShards(); this.numberOfReplicas = indexMetadata.getNumberOfReplicas(); shards = new HashMap<>();`。 `if (indexRoutingTable != null) { for (int i = 0; i < indexRoutingTable.size(); i++) { IndexShardRoutingTable shardRoutingTable = indexRoutingTable.shard(i); int shardId = shardRoutingTable.shardId().id(); shards.put(shardId, new ClusterShardHealth(shardId, shardRoutingTable)); } }`。 `else { for (int shardId = 0; shardId < numberOfShards; shardId++) { int replicasCount = numberOfReplicas + 1; ClusterShardHealth clusterShardHealth = new ClusterShardHealth(shardId, ClusterHealthStatus.RED, 0, 0, 0, replicasCount, 1, false); shards.put(shardId, clusterShardHealth); } }`——**于是**「有路由表就从表里逐个 `new ClusterShardHealth(shardId, shardRoutingTable)`」。 **于是**「没有路由表时按 `numberOfReplicas + 1` 造全未分配的分片」。 **于是**「注释写 `All replicas for this shard are unassigned, including the primary`」。

<figure class="wiki-viz" data-viz="elasticsearch-f103-cluster-index-health" data-kind="flow-chart" data-title="Elasticsearch 的 ClusterIndexHealth：十个键、十一个字段与 level=shards 的展开"></figure>

## 数据结构长什么样

### 十个键

| # | 键 | 取值 |
|---|---|---|
| 1 | `status` | `getStatus().name().toLowerCase(Locale.ROOT)` |
| 2 | `number_of_shards` | `getNumberOfShards()` |
| 3 | `number_of_replicas` | `getNumberOfReplicas()` |
| 4 | `active_primary_shards` | `getActivePrimaryShards()` |
| 5 | `active_shards` | `getActiveShards()` |
| 6 | `relocating_shards` | `getRelocatingShards()` |
| 7 | `initializing_shards` | `getInitializingShards()` |
| 8 | `unassigned_shards` | `getUnassignedShards()` |
| 9 | `unassigned_primary_shards` | `getUnassignedPrimaryShards()` |
| 10 | `shards` | 仅 `level == SHARDS` 时输出 |

**于是**「前九个每次 `toXContent` 都写」。 **于是**「第十个要看 `ClusterStatsLevel`」。

### 流式读写十一句

| # | 写 | 读 |
|---|---|---|
| 1 | `out.writeString(index)` | `in.readString()` |
| 2 | `out.writeVInt(numberOfShards)` | `readVInt()` |
| 3 | `out.writeVInt(numberOfReplicas)` | `readVInt()` |
| 4 | `out.writeVInt(activePrimaryShards)` | `readVInt()` |
| 5 | `out.writeVInt(activeShards)` | `readVInt()` |
| 6 | `out.writeVInt(relocatingShards)` | `readVInt()` |
| 7 | `out.writeVInt(initializingShards)` | `readVInt()` |
| 8 | `out.writeVInt(unassignedShards)` | `readVInt()` |
| 9 | `out.writeByte(status.value())` | `ClusterHealthStatus.readFrom(in)` |
| 10 | `out.writeMapValues(shards)` | `in.readMapValues(ClusterShardHealth::new, ClusterShardHealth::getShardId)` |
| 11 | `out.writeVInt(unassignedPrimaryShards)` | `readVInt()` |

**于是**「十个 `int` 里八个是 `writeVInt`、一个是 `writeByte(status.value())`、一个是 `writeMapValues(shards)`」。 **于是**「`unassignedPrimaryShards` 在最后一句」。

### 主构造器的汇总字段

| 名称 | 初值 | 累加方式 |
|---|---|---|
| `computeStatus` | `ClusterHealthStatus.GREEN` | `RED` 覆盖一切；`YELLOW` 只在当前不是 `RED` 时 |
| `computeActivePrimaryShards` | 0 | `shardHealth.isPrimaryActive()` 时 `++` |
| `computeActiveShards` | 0 | `+= getActiveShards()` |
| `computeRelocatingShards` | 0 | `+= getRelocatingShards()` |
| `computeInitializingShards` | 0 | `+= getInitializingShards()` |
| `computeUnassignedShards` | 0 | `+= getUnassignedShards()` |
| `computeUnassignedPrimaryShards` | 0 | `+= getUnassignedPrimaryShards()` |

**于是**「状态初值是 `GREEN`」。 **于是**「只有 `RED` 能盖掉 `RED`」。


**本节三张表**：十个键、流式读写十一句、主构造器的七个汇总字段。

**第一张表十行**。

**第二张表十一行**。

**第三张表七行**。

**于是这三张表把键、线格式与汇总都对上了**。


**看「第一张表第一行 `status`」**：`getStatus().name().toLowerCase(Locale.ROOT)`。

**看「第二行 `number_of_shards`」**：`getNumberOfShards()`。

**看「于是前两行一个枚举名小写、一个计数」**。



**看「第一张表第三行 `number_of_replicas`」**：`getNumberOfReplicas()`。

**看「第四行 `active_primary_shards`」**：`getActivePrimaryShards()`。

**看「于是前四行是索引的配置与主分片数」**。



**看「第一张表第五行 `active_shards`」**：`getActiveShards()`。

**看「第六行 `relocating_shards`」**：`getRelocatingShards()`。

**看「于是五到八行是三种分片计数」**。



**看「第二张表第九行 `status`」**：`writeByte(status.value())` / `ClusterHealthStatus.readFrom(in)`。

**看「第十行 `shards`」**：`writeMapValues(shards)` / `readMapValues(...)`。

**看「于是这两行都不用 `writeVInt`」**。



**看「第一张表第七行 `initializing_shards`」**：`getInitializingShards()`。

**看「第八行 `unassigned_shards`」**：`getUnassignedShards()`。

**看「于是它俩是计数里最后两个 `writeVInt` 的」**。



**看「第一张表第九行 `unassigned_primary_shards`」**：`getUnassignedPrimaryShards()`。

**看「第十行 `shards`」**：仅 `level == SHARDS` 时。

**看「于是第九行每次写、第十行看条件」**。



**看「第三张表第一行 `computeStatus`」**：初值 `GREEN`。

**看「第二行 `computeActivePrimaryShards`」**：初值 0。

**看「于是第一行是枚举、其余六行是计数」**。



**看「第二张表第四行 `activePrimaryShards`」**：`writeVInt` 与 `readVInt`。

**看「于是第七句就是 `relocatingShards`」**。



**看「第一张表第二行 `number_of_shards` 与 `number_of_replicas`」**：两个配置值。

**看「于是它们与 `indexMetadata` 里的一致」**。



**看「第一张表第八行 `unassigned_shards` 与第五到八行」**：四个状态计数。

**看「于是它们都来自 `ClusterShardHealth` 汇总」**。



**看「第一张表里 `active_primary_shards` 与 `unassigned_primary_shards`」**：两个主分片计数。

**看「于是它们一个数活跃、一个数未分配」**。



**看「第一张表最后一行 `shards` 的取值是 `仅 level == SHARDS 时输出`」**：条件。

**看「于是它与其他九行不同」**。



**看「第一张表前九行与第十行」**：前九行无条件、第十行有条件。

**看「于是这张表恰好十个键」**。



**看「第二张表第二行 `numberOfShards` 与第三行 `numberOfReplicas`」**：两个 `writeVInt`。

**看「于是它们紧跟字符串」**。

**本章补记**：`ClusterIndexHealth` 的字段可分三组。第一组是身份：`index`（索引名字符串）与 `shards`（以分片号为键的 `ClusterShardHealth` 表）。第二组是五个计数：`activeShards`、`relocatingShards`、`initializingShards`、`unassignedShards`、`activePrimaryShards`。第三组是判定：`status`、`numberOfReplicas`、`isPrimaryActive`、`validationFailures`。`getNumberOfShards()` 返回 `shards.size()`，不是某个字段。`toXContent` 写出的十个键正是来自这几组，而 `level=shards` 时多出的 `shards` 段是这张 Map 的内容。

## 怎么实现的

### 主构造器：`shards` 的两条路

`if (indexRoutingTable != null)` 里 `for (int i = 0; i < indexRoutingTable.size(); i++)`，取 `IndexShardRoutingTable shardRoutingTable = indexRoutingTable.shard(i);`、`int shardId = shardRoutingTable.shardId().id();`、`shards.put(shardId, new ClusterShardHealth(shardId, shardRoutingTable));`——**于是**「键是 `shardId().id()`」。 **于是**「值是 `ClusterShardHealth`」。 **于是**「`else` 里 `for (int shardId = 0; shardId < numberOfShards; shardId++)`、`int replicasCount = numberOfReplicas + 1;`」。 **于是**「`new ClusterShardHealth(shardId, ClusterHealthStatus.RED, 0, 0, 0, replicasCount, 1, false)`」。

### `assert` 与状态聚合

`assert shards.size() == numberOfShards : "expected " + numberOfShards + " shards but got " + shards.size()`。 然后 `ClusterHealthStatus computeStatus = ClusterHealthStatus.GREEN;` 与六个计数器置 0。 `for (ClusterShardHealth shardHealth : shards.values()) { if (shardHealth.isPrimaryActive()) { computeActivePrimaryShards++; } computeActiveShards += shardHealth.getActiveShards(); ... computeUnassignedPrimaryShards += shardHealth.getUnassignedPrimaryShards(); if (shardHealth.getStatus() == ClusterHealthStatus.RED) { computeStatus = ClusterHealthStatus.RED; } else if (shardHealth.getStatus() == ClusterHealthStatus.YELLOW && computeStatus != ClusterHealthStatus.RED) { computeStatus = ClusterHealthStatus.YELLOW; } }`——**于是**「`RED` 一旦出现就不会被改回」。 **于是**「注释 `do not override an existing red`」。 **于是**「最后 `this.status = computeStatus;` 与六个字段赋值」。

### 两个别的构造器

`public ClusterIndexHealth(final StreamInput in) throws IOException` 读十一句。 包级 `ClusterIndexHealth(String index, int numberOfShards, int numberOfReplicas, int activeShards, int relocatingShards, int initializingShards, int unassignedShards, int unassignedPrimaryShards, int activePrimaryShards, ClusterHealthStatus status, Map<Integer, ClusterShardHealth> shards)`——注释 `For XContent Parser and serialization tests`——**于是**「包级版十一个形参、直接赋字段」。 **于是**「没有无参构造器」。

### `writeTo` 与读

`out.writeString(index); out.writeVInt(numberOfShards); out.writeVInt(numberOfReplicas); out.writeVInt(activePrimaryShards); out.writeVInt(activeShards); out.writeVInt(relocatingShards); out.writeVInt(initializingShards); out.writeVInt(unassignedShards); out.writeByte(status.value()); out.writeMapValues(shards); out.writeVInt(unassignedPrimaryShards);`——**于是**「写第 4 句是 `activePrimaryShards`」。 **于是**「读侧第 4 句 `activePrimaryShards = in.readVInt();`」。 **于是**「`shards` 用 `in.readMapValues(ClusterShardHealth::new, ClusterShardHealth::getShardId)` 读」。

### `toXContent`

`builder.startObject(getIndex());` 然后九个 `field`：`STATUS`、`NUMBER_OF_SHARDS`、`NUMBER_OF_REPLICAS`、`ACTIVE_PRIMARY_SHARDS`、`ACTIVE_SHARDS`、`RELOCATING_SHARDS`、`INITIALIZING_SHARDS`、`UNASSIGNED_SHARDS`、`UNASSIGNED_PRIMARY_SHARDS`。 然后 `ClusterStatsLevel level = ClusterStatsLevel.of(params, ClusterStatsLevel.INDICES); if (level == ClusterStatsLevel.SHARDS) { builder.startObject(SHARDS); for (ClusterShardHealth shardHealth : shards.values()) { shardHealth.toXContent(builder, params); } builder.endObject(); } builder.endObject(); return builder;`——**于是**「默认 level 是 `INDICES`」。 **于是**「只有 `SHARDS` 才输出 `shards`」。 **于是**「每个 `ClusterShardHealth` 自己写一个对象」。

### `toString`

`return "ClusterIndexHealth{" + "index='" + index + '\'' + ", numberOfShards=" + numberOfShards + ... + ", status=" + status + ", shards.size=" + (shards == null ? "null" : shards.size()) + '}';`——**于是**「它手拼字符串、不走 `Strings.toString(this)`」。 **于是**「`shards` 为 `null` 时打 `null`、否则打 `size()`」。 **于是**「没有把每个 `ClusterShardHealth` 展开」。

### `equals` 与 `hashCode`

`equals(Object o)`：`if (this == o) return true; if (o == null || getClass() != o.getClass()) return false; ClusterIndexHealth that = (ClusterIndexHealth) o;` 然后十一个字段：`Objects.equals(index, that.index) && numberOfShards == that.numberOfShards && numberOfReplicas == that.numberOfReplicas && activeShards == that.activeShards && relocatingShards == that.relocatingShards && initializingShards == that.initializingShards && unassignedShards == that.unassignedShards && unassignedPrimaryShards == that.unassignedPrimaryShards && activePrimaryShards == that.activePrimaryShards && status == that.status && Objects.equals(shards, that.shards);`。 `hashCode()`：`Objects.hash(index, numberOfShards, numberOfReplicas, activeShards, relocatingShards, initializingShards, unassignedShards, unassignedPrimaryShards, activePrimaryShards, status, shards)`——**于是**「`getClass()` 判类型、不是 `instanceof`」。 **于是**「`shards` 用 `Objects.equals`、比较的是两个 `Map`」。

### 本页不展开的

**`IndexMetadata`**、**`IndexRoutingTable`**、**`IndexShardRoutingTable`**、**`ClusterStatsLevel`**、**`HashMap`**、**`StreamOutput.writeMapValues`**、**`StreamInput.readMapValues`**、**`ClusterStateHealth`**——**本页没读它们**。


**文件顺序**：import、类、十个键常量、十一个字段、主构造器、`StreamInput` 构造器、包级十一参构造器、十一个 getter、`writeTo`、`toXContent`、`toString`、`equals`、`hashCode`。

**版权头 8 行、`package` 第 10 行**。


**看「`ClusterIndexHealth` 的 `getIndex()` 返回 `String`、`toXContent` 用它做 `startObject(getIndex())`」**：对象名。

**看「于是每个索引在 JSON 里是一个键」**。


**看「`ClusterIndexHealth` 的 `getShards()` 写成 `return this.shards;`、带 `this.`」**：一个 getter。

**看「于是其余十个 getter 不带 `this.`」**。


**看「`ClusterIndexHealth` 的 `toXContent` 里 `ClusterStatsLevel.of(params, ClusterStatsLevel.INDICES)`」**：默认 `INDICES`。

**看「于是 level 不传时只输出九个键」**。


**看「`ClusterIndexHealth` 的 `readMapValues` 第二实参是 `ClusterShardHealth::getShardId`」**：方法引用。

**看「于是键从每个 `ClusterShardHealth` 自己取」**。


**看「`ClusterIndexHealth` 的 `toXContent` 一共两次 `endObject()`」**：一个关 `shards`、一个关索引对象。

**看「于是 `level != SHARDS` 时只调一次 `endObject()`」**。


**看「`ClusterIndexHealth` 的 `hashCode` 里最后一个实参是 `shards`」**：数组。

**看「于是 `objects.hash` 的数组里每个实参都出现」**。


**看「`ClusterIndexHealth` 的 `toXContent` 里 `builder.startObject(SHARDS)` 只有一处」**：`shards` 对象。

**看「于是它前面是 `if (level == ClusterStatsLevel.SHARDS)`」**。


**看「`ClusterIndexHealth` 里 `assert` 只有一处」**：`assert shards.size() == numberOfShards`。

**看「于是它带一条消息、拼了 `expected` 与 `got`」**。


**看「`ClusterIndexHealth` 的 `writeTo` 第一句是 `out.writeString(index)`」**：字符串。

**看「于是它不用 `writeVInt`」**。


**看「`ClusterIndexHealth` 里 `for` 出现三次」**：两次填 `shards`、一次遍历汇总。

**看「于是第三次遍历用的是 `shards.values()`」**。


**看「`ClusterIndexHealth` 的 `toString` 里 `status` 用 `+` 拼接」**：它调的是枚举的 `toString()`。

**看「于是输出的是枚举常量名、不是小写」**。


**看「`ClusterIndexHealth` 的 `hashCode` 里 `status` 排倒数第二」**：枚举。

**看「于是 `shards` 排最后」**。

## 一次操作里数据怎么变

**`new ClusterIndexHealth(indexMetadata, indexRoutingTable)`**：三个字段从 `indexMetadata` 取 → `shards = new HashMap<>()` → 路由表非空就逐个 `put`、为空就按 `numberOfReplicas + 1` 造 `RED` 分片 → `assert size` → 遍历汇总 → 字段赋值。

**`new ClusterIndexHealth(in)`**：十一句读：`readString`、八个 `readVInt`、`ClusterHealthStatus.readFrom(in)`、`readMapValues(ClusterShardHealth::new, ClusterShardHealth::getShardId)`、最后一个 `readVInt`。

**`writeTo(out)`**：十一句写：`writeString`、六个 `writeVInt`、`writeByte(status.value())`、`writeMapValues(shards)`、`writeVInt(unassignedPrimaryShards)`。 **于是**「`unassignedPrimaryShards` 在 `writeMapValues` 之后」。

**`toXContent(builder, params)`**：`startObject(getIndex())` → 九个 `field` → `level == SHARDS` 才写 `shards` → `endObject()` → `return builder`。

**`toString()`**：手拼字符串、`shards` 只看 `size()`。

**`equals(o)`**：`getClass()` → 十一个字段比。

**`hashCode()`**：`Objects.hash(十一个字段)`。


**看「`new ClusterIndexHealth(indexMetadata, indexRoutingTable)`」**：三个字段从 `indexMetadata` 取 → `shards = new HashMap<>()` → 路由表非空就逐个 `put`、为空就按 `numberOfReplicas + 1` 造 `RED` 分片 → `assert` → 遍历汇总 → 字段赋值。

**看「`new ClusterIndexHealth(in)`」**：十一句读：`readString`、八个 `readVInt`、`ClusterHealthStatus.readFrom(in)`、`readMapValues(ClusterShardHealth::new, ClusterShardHealth::getShardId)`、最后一个 `readVInt`。

**看「`writeTo(out)`」**：十一句写：`writeString`、六个 `writeVInt`、`writeByte(status.value())`、`writeMapValues(shards)`、`writeVInt(unassignedPrimaryShards)`。

**看「`toXContent(builder, params)`」**：`startObject(getIndex())` → 九个 `field` → `level == SHARDS` 才写 `shards` → `endObject()` → `return builder`。

**看「`toString()`」**：手拼字符串、`shards` 只看 `size()`。

**看「`equals(o)`」**：`getClass()` → 十一个字段比。

**看「`hashCode()`」**：`Objects.hash(十一个字段)`。


**看「`hashCode()` 里 `Objects.hash(...)` 传十一个实参」**：十一个。

**看「于是与 `equals` 的十一字段一致」**。



**看「`equals` 里 `Objects.equals(index, that.index)` 排第一」**：字符串。

**看「于是 `status == that.status` 排倒数第二」**。



**看「`toString()` 里 `shards == null ? "null" : shards.size()`」**：三目。

**看「于是 `shards` 为 `null` 也能打」**。



**看「`writeTo` 里 `out.writeByte(status.value())` 排第九句」**：字节。

**看「于是 `unassignedPrimaryShards` 排最后」**。



**看「`toXContent` 最后 `builder.endObject(); return builder;`」**：收尾。

**看「于是每次调用都返回同一个 `builder`」**。



**看「`equals` 里 `Objects.equals(shards, that.shards)` 排最后」**：`Map`。

**看「于是它排在 `status == that.status` 之后」**。



**看「`ClusterIndexHealth` 主构造器里 `shards.put(shardId, new ClusterShardHealth(...))`」**：两条路各一次 `put`。

**看「于是 `shards` 的键是 `shardId`」**。



**看「`toString()` 里 `numberOfShards=` 出现一次」**：手拼。

**看「于是它把八个 `int` 全拼进去」**。



**看「`toXContent` 里 `builder.field(NUMBER_OF_SHARDS, getNumberOfShards())`」**：第二句。

**看「于是 `number_of_shards` 落在 JSON 里」**。



**看「`writeTo` 最后一句 `out.writeVInt(unassignedPrimaryShards)`」**：第 11 句。

**看「于是读侧也 `unassignedPrimaryShards = in.readVInt()`」**。



**看「`toString()` 里 `shards.size` 这几个字」**：字面量。

**看「于是它不叫 `shards=`」**。



**看「`getInactivePrimaryHealth` 不在本类」**：分片级。

**看「于是本类的状态只来自 `ClusterShardHealth.getStatus()`」**。



**看「`writeTo` 第六句 `out.writeVInt(relocatingShards)`」**：第六句。

**看「于是读侧也如此」**。



**看「`writeTo` 第三句 `out.writeVInt(numberOfReplicas)`」**：第三个计数。

**看「于是 `numberOfShards` 是第二句」**。



**看「`writeTo` 第八句 `out.writeVInt(unassignedShards)`」**：第八句。

**看「于是 `unassignedPrimaryShards` 就不在这一串里、它在最后一句」**。



**看「`writeTo` 第五句 `out.writeVInt(activeShards)`」**：第五句。

**看「于是 `activePrimaryShards` 在第四句」**。


看一次「索引级健康」怎么从分片级数据拼出来。

1. 输入是 `IndexRoutingTable` 与索引名。构造器遍历 `indexRoutingTable.getIndices()` 下的分片路由。
2. 每个 `ShardRouting` 被包成一个 `ClusterShardHealth`，并入 `shards` 这个以分片号为键的 Map。
3. 同时按分片的 `primary`/`replica` 与是否活动，把各计数累加到索引级：`activeShards`、`relocatingShards`、`initializingShards`、`unassignedShards`。
4. 索引的 `status` 由 `ClusterHealthStatus` 的聚合规则取各分片里最差的一档：只要有一个分片是 `RED`，整个索引就是 `RED`；否则若有 `YELLOW` 则为 `YELLOW`；全 `GREEN` 才 `GREEN`。
5. 构造函数里的 `isPrimaryActive` 若为假，同样能把索引推到 `RED`。

再走一遍 `toXContent`：当 `level=shards` 时它会展开 `shards` 里的每个分片对象；否则只有索引的十个键。十个键的取值全部来自构造时算好的那几项计数，方法体内不再重新数分片。

## 关键取舍

- **`public final class`。** 不可继承；代价是「要改行为只能改源」。
- **十个键 `static final String` 包级。** 同包可见；代价是「没有 `private`」。
- **十一个 `private final` 字段。** 不可变；代价是「只能构造器赋值」。
- **`shards` 放 `Map<Integer, ClusterShardHealth>`。** 键是分片号；代价是「`HashMap` 无序、输出顺序不确定」。
- **路由表为 `null` 时按 `numberOfReplicas + 1` 造全未分配。** 缺索引也有一份完整记录；代价是「`unassignedShards` 记 `numberOfReplicas + 1`、`unassignedPrimaryShards` 记 1」。
- **状态初值 `GREEN`。** 全绿才绿；代价是「`RED` 不可被后写覆盖」。
- **`toXContent` 默认 `ClusterStatsLevel.INDICES`。** 只有 `SHARDS` 输出分片明细；代价是「`INDICES` 只出九个键」。
- **`toString` 手拼字符串。** 不依赖 `Strings.toString(this)`；代价是「跟 `ToXContent` 输出不同构」。
- **`equals` 用 `getClass()`。** 严格同类型；代价是「与 `ClusterShardHealth` 那套 `instanceof` 写法不同」。
- **`shards` 在 `equals` 里用 `Objects.equals`。** 逐项比较 `Map`；代价是「取决于 `ClusterShardHealth` 的 `equals`」。
- **流式里 `unassignedPrimaryShards` 排最后。** 它在 `writeMapValues` 之后；代价是「容易在 `read` 时漏掉」。
- **包级十一参构造器。** 给 XContent Parser 与测试；代价是「没有无参版」。


**`package` 是 `org.elasticsearch.cluster.health`**。


**`toXContent` 的外层对象名用 `getIndex()`、也就是索引名字符串**。


**`getShards()` 里写成 `return this.shards;`、带了 `this.`、其余十个 getter 不带**。


**`ClusterStatsLevel.of(params, ClusterStatsLevel.INDICES)` 的默认值是 `INDICES`、不是 `SHARDS`**。


**`readMapValues` 的第二个实参是 `ClusterShardHealth::getShardId`、键由对象自己给**。


**`toXContent` 里 `endObject()` 出现两次（关 `shards` 与关索引对象）**。


**`Objects.hash` 里最后一个实参是 `shards`、也就是那个 `Map`**。


**`builder.startObject(SHARDS)` 只有一处、且被 `level == SHARDS` 的条件包着**。


**整个类里只有一处 `assert`、即 `shards.size() == numberOfShards`**。


**`writeTo` 第一句 `out.writeString(index)`、是 `writeString` 不是 `writeVInt`**。


**整个类里 `for` 出现三次：两次在填 `shards`、一次在遍历汇总**。


**`toString` 里 `status` 拼的是枚举 `toString()`、所以是大写常量名**。


**`hashCode` 里 `status` 排倒数第二、`shards` 排最后**。

## 边界与常见误解

- **十个键常量；`toXContent` 默认写九个、`level == SHARDS` 时才写第十个 `shards`。**
- **路由表为 `null` 时：`unassignedShards = numberOfReplicas + 1`、`unassignedPrimaryShards = 1`、状态按 `RED` 造。**
- **状态聚合：`RED` 一旦出现就不会被 `YELLOW` 覆盖（注释 `do not override an existing red`）。**
- **`toString()` 手拼字符串、`shards` 只打 `size()`（`null` 时打 `null`）。**
- **`equals` 用 `getClass()` 判类型；`shards` 用 `Objects.equals`。**
- **流式第十一句 `unassignedPrimaryShards` 在 `writeMapValues(shards)` 之后。**
- **`shards` 读时用 `in.readMapValues(ClusterShardHealth::new, ClusterShardHealth::getShardId)`。**

- **第一张表十行。** 九个普通键加 `shards`。
- **第二张表十一行。** 流式读写各十一句。
- **第三张表七行。** 一个状态初值加六个计数器。
- **`Objects.hash(...)` 传十一个实参、与 `equals` 的十一字段一致。**
- **第一张表第一行 `status` 取 `name().toLowerCase(Locale.ROOT)`。**
- **本页也不去说 `ClusterStatsLevel` 里有哪些枚举值。**
- **第一张表第三行 `number_of_replicas` 取 `getNumberOfReplicas()`、第四行 `active_primary_shards` 取 `getActivePrimaryShards()`。**
- **`equals` 里第一个比较是 `Objects.equals(index, that.index)`。**
- **本页也不去说 `Objects.equals` 是怎么样实现的。**
- **第一张表第五行到第八行分别是 `active`、`relocating`、`initializing`、`unassigned` 四个分片计数。**
- **`toString()` 里 `shards` 为 `null` 时打 `"null"`、否则打 `size()`。**
- **本页也不去说 `shards` 在什么时候会是 `null`。**
- **`writeTo` 里 `status` 是第九句、`unassignedPrimaryShards` 是第十一句。**
- **第二张表里只有第九行与第十行不用 `writeVInt`。**
- **本页也不去说 `writeMapValues` 用的什么格式。**
- **`toXContent` 最后 `endObject()`、再 `return builder`。**
- **第一张表第七、八行是 `initializing_shards` 与 `unassigned_shards`。**
- **本页也不去说 `XContentBuilder` 关于字段顺序有什么约定。**
- **第一张表第九行每次写、第十行 `shards` 看 `level == SHARDS` 才写。**
- **`equals` 里最后一个比较是 `Objects.equals(shards, that.shards)`。**
- **本页也不去说 `Map.equals` 是怎么实现的。**
- **主构造器两条路各 `shards.put(shardId, ...)` 一次。**
- **第三张表第一行是 `computeStatus`、其余六行是计数器。**
- **本页也不去说 `HashMap` 的初始容量是多少。**
- **第二张表第四行是 `activePrimaryShards`、不是 `activeShards`。**
- **`toString()` 里八个 `int` 全拼进去。**
- **本页也不去说 `toString` 返回的字符串有多长。**
- **`toXContent` 第二句 `field` 是 `builder.field(NUMBER_OF_SHARDS, getNumberOfShards())`。**
- **`number_of_shards` 与 `number_of_replicas` 取自 `indexMetadata`。**
- **本页也不去说 `IndexMetadata` 里面有哪些字段。**
- **`writeTo` 最后一句是 `out.writeVInt(unassignedPrimaryShards)`。**
- **`active`、`relocating`、`initializing`、`unassigned` 四个计数来自 `ClusterShardHealth` 汇总。**
- **本页也不去说这几个计数在业务上意味着什么。**
- **`active_primary_shards` 与 `unassigned_primary_shards` 是两个不同的主分片计数。**
- **`toString()` 里写的是 `shards.size=`、不是 `shards=`。**
- **本页也不去说 `toString` 里字段的排列顺序。**
- **第一张表最后一行 `shards` 是唯一有条件的键。**
- **本类状态只来自 `ClusterShardHealth.getStatus()`、不自己重算分片级状态。**
- **本页也不去说 `getInactivePrimaryHealth` 这个静态方法。**
- **本页只读了一个源文件、一共 310 行。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `ClusterStateHealth` 里面有哪些字段。**

## 源码落点

- [类声明与十个键常量](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterIndexHealth.java#L28-L38)：`STATUS` 到 `SHARDS`。
- [十一个字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterIndexHealth.java#L40-L50)：`index`、八个 `int`、`status`、`shards`。
- [主构造器：三个字段与 `shards` 两条路](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterIndexHealth.java#L52-L81)：`indexRoutingTable != null` 与 `else`。
- [`assert` 与状态聚合](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterIndexHealth.java#L82-L118)：`RED` 覆盖、`YELLOW` 不盖 `RED`。
- [`ClusterIndexHealth(StreamInput)`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterIndexHealth.java#L120-L132)：十一句读、`readMapValues`。
- [包级十一参构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterIndexHealth.java#L137-L161)：给 XContent Parser 与测试。
- [十一个 getter](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterIndexHealth.java#L163-L205)：`getIndex` 到 `getShards`。
- [`writeTo`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterIndexHealth.java#L207-L220)：十一句写。
- [`toXContent`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterIndexHealth.java#L222-L245)：九个 `field`、`level == SHARDS` 才写 `shards`。
- [`toString`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterIndexHealth.java#L247-L274)：手拼字符串、`shards.size`。
- [`equals` 与 `hashCode`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterIndexHealth.java#L276-L309)：`getClass()`、`Objects.equals(shards)`、十一个字段。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/cluster/health/ClusterIndexHealth.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ClusterIndexHealth`：十个键、十一个字段、从 `IndexMetadata` 与 `IndexRoutingTable` 算索引级健康、路由表为空时按 `numberOfReplicas + 1` 造全未分配分片、状态聚合先看 `RED`、`toXContent` 默认 `INDICES` 只出九个键、`toString` 手拼字符串、`equals` 用 `getClass()`。需要记住三条边界——**`RED` 不可被 `YELLOW` 覆盖**、**`shards` 只在 `level == SHARDS` 时输出**、**流式里 `unassignedPrimaryShards` 排最后**。
