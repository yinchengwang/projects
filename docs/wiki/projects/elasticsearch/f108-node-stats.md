---
project: elasticsearch
feature: node-stats
title: "Elasticsearch 的 NodeStats（395 行）：public class NodeStats extends BaseNodeResponse implements ChunkedToXContent；一个 public static final 键 multi_project_enabled_node_stats；一个 long timestamp 与十七个 @Nullable 块字段（indices 是唯一非 final）；StreamInput 构造器先 readVLong 再逐块 readOptionalWriteable、scriptCacheStats 由 scriptStats 派生；十九参构造器；withNodeAllocationStats 调 FsInfo.setEffectiveWatermarks；writeTo 逐块 writeOptionalWriteable；toXContentChunked 用 ifPresent / singleChunkIfPresent 拼 chunk"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodeStats.java
    symbols: [org, elasticsearch, action, support, nodes, BaseNodeResponse, cluster, node, DiscoveryNode, DiscoveryNodeRole, routing, allocation, DiskThresholdSettings, NodeAllocationStats, common, collect, Iterators, io, stream, StreamInput, StreamOutput, xcontent, ChunkedToXContent, ChunkedToXContentHelper, core, Nullable, discovery, DiscoveryStats, http, HttpStats, index, stats, IndexingPressureStats, indices, NodeIndicesStats, breaker, AllCircuitBreakerStats, ingest, IngestStats, monitor, fs, FsInfo, jvm, JvmStats, os, OsStats, process, ProcessStats, AdaptiveSelectionStats, repositories, RepositoriesStats, script, ScriptCacheStats, ScriptStats, threadpool, ThreadPoolStats, transport, TransportStats, ToXContent, java, IOException, util, Collections, Iterator, Map, Objects, static, chunk, public, class, NodeStats, extends, BaseNodeResponse, implements, ChunkedToXContent, final, String, MULTI_PROJECT_ENABLED_XCONTENT_PARAM_KEY, multi_project_enabled_node_stats, private, long, timestamp, Nullable, NodeIndicesStats, indices, OsStats, os, ProcessStats, process, JvmStats, jvm, ThreadPoolStats, threadPool, FsInfo, fs, TransportStats, transport, HttpStats, http, AllCircuitBreakerStats, breaker, ScriptStats, scriptStats, ScriptCacheStats, scriptCacheStats, DiscoveryStats, discoveryStats, IngestStats, ingestStats, AdaptiveSelectionStats, adaptiveSelectionStats, IndexingPressureStats, indexingPressureStats, RepositoriesStats, repositoriesStats, NodeAllocationStats, nodeAllocationStats, StreamInput, in, throws, IOException, super, readVLong, readBoolean, new, readOptionalWriteable, OsStats, ProcessStats, JvmStats, ThreadPoolStats, FsInfo, TransportStats, HttpStats, AllCircuitBreakerStats, ScriptStats, read, scriptStats, toScriptCacheStats, null, DiscoveryStats, IngestStats, AdaptiveSelectionStats, IndexingPressureStats, RepositoriesStats, NodeAllocationStats, DiscoveryNode, node, this, os, process, jvm, threadPool, fs, transport, http, breaker, scriptStats, discoveryStats, ingestStats, adaptiveSelectionStats, scriptCacheStats, indexingPressureStats, repositoriesStats, nodeAllocationStats, withNodeAllocationStats, DiskThresholdSettings, masterThresholdSettings, return, new, getNode, FsInfo, setEffectiveWatermarks, isDedicatedFrozenNode, getTimestamp, String, getHostname, getHostName, getIndices, getOs, getProcess, getJvm, getThreadPool, getFs, getTransport, getHttp, getBreaker, getScriptStats, getDiscoveryStats, getIngestStats, getAdaptiveSelectionStats, getScriptCacheStats, getIndexingPressureStats, getRepositoriesStats, getNodeAllocationStats, Override, void, writeTo, StreamOutput, out, writeVLong, null, writeBoolean, false, true, writeOptionalWriteable, Iterator, toXContentChunked, Params, outerParams, Iterators, concat, chunk, builder, params, p, field, name, getName, transport_address, getAddress, toString, host, ip, startArray, roles, DiscoveryNodeRole, role, getRoles, value, roleName, endArray, getAttributes, isEmpty, startObject, attributes, Map, Entry, attrEntry, entrySet, getKey, getValue, endObject, return, ifPresent, getIndices, toXContentChunked, getOs, getProcess, getJvm, getThreadPool, getFs, singleChunkIfPresent, getTransport, getHttp, getBreaker, getScriptStats, getDiscoveryStats, getIngestStats, getAdaptiveSelectionStats, getScriptCacheStats, getIndexingPressureStats, getRepositoriesStats, getNodeAllocationStats, private, static, ChunkedToXContent, Nullable, Objects, requireNonNullElse, EMPTY, ToXContent, Iterator, toXContent, null, Collections, emptyIterator, ChunkedToXContentHelper]
---

# Elasticsearch 的 NodeStats（395 行）：public class NodeStats extends BaseNodeResponse implements ChunkedToXContent；一个 public static final 键 multi_project_enabled_node_stats；一个 long timestamp 与十七个 @Nullable 块字段（indices 是唯一非 final）；StreamInput 构造器先 readVLong 再逐块 readOptionalWriteable、scriptCacheStats 由 scriptStats 派生；十九参构造器；withNodeAllocationStats 调 FsInfo.setEffectiveWatermarks；writeTo 逐块 writeOptionalWriteable；toXContentChunked 用 ifPresent / singleChunkIfPresent 拼 chunk

## 先讲个场景

上一页 `NodesStatsResponse` 里每个节点调用的是 `nodeStats.toXContentChunked(finalOuterParams)`。 **这一页就读 `NodeStats` 本身：395 行、一个 `long` 时间戳、十七个可空的统计块、两个构造器、`withNodeAllocationStats`、`writeTo`、`toXContentChunked`**。 **本页的 `f108` 是新分配的页号**。 **它继承 `BaseNodeResponse`（父类提供 `getNode()`）、实现 `ChunkedToXContent`**。


**上一页 `NodesStatsResponse` 里每个节点调用的是 `nodeStats.toXContentChunked(finalOuterParams)`**。

**这一页就读 `NodeStats` 本身：395 行、一个 `long` 时间戳、十七个可空的统计块、两个构造器、`withNodeAllocationStats`、`writeTo`、`toXContentChunked`**。

**本页的 `f108` 是新分配的页号**。

**它继承 `BaseNodeResponse`（父类提供 `getNode()`）、实现 `ChunkedToXContent`**。

**于是这一页的重点是「十七个块怎么读写」与「怎么拼成 chunk」**。


**于是读这一页时最好把它和 `NodesStatsResponse`、`NodeService.stats` 一起看**。

**前者用它分块输出、后者用十六个布尔造出这些块**。


**`NodeStats` 在包 `org.elasticsearch.action.admin.cluster.node.stats` 里**、与 `NodesStatsResponse`、`NodesStatsRequest`、`NodeService` 同包。

**它是「节点级统计」的载体：一个节点一份 `NodeStats`、里面十七个可空的块**。

**父类 `BaseNodeResponse` 提供 `getNode()`；`ChunkedToXContent` 要求实现 `toXContentChunked(outerParams)`**。

**于是这一页读的就是这十七个块怎么从流里读出来、怎么写回去、怎么变成 JSON chunk**。


**每个块要么由 `Metric` 开关决定造不造、要么由 master 那边合并进来**。

**所以这一页的十七个块里，最后一个 `nodeAllocationStats` 就是 `withNodeAllocationStats` 填的**。

## 一句话职责

- **类**：`public class NodeStats extends BaseNodeResponse implements ChunkedToXContent`
- **常量**：`MULTI_PROJECT_ENABLED_XCONTENT_PARAM_KEY = "multi_project_enabled_node_stats"`
- **字段**：`long timestamp` + 十七个 `@Nullable` 块
- **两个构造器**：`NodeStats(StreamInput in)` 与十九参 `NodeStats(DiscoveryNode node, long timestamp, ...)`
- **`withNodeAllocationStats`**：`new NodeStats(...)` 重建一份、`fs` 走 `FsInfo.setEffectiveWatermarks`
- **`toXContentChunked`**：`Iterators.concat(...)` 里一堆 `chunk(...)`、`ifPresent(...).toXContentChunked(outerParams)` 与 `singleChunkIfPresent(...)`

## 机制是什么

### 类声明、常量与十七个块字段

`public class NodeStats extends BaseNodeResponse implements ChunkedToXContent { public static final String MULTI_PROJECT_ENABLED_XCONTENT_PARAM_KEY = "multi_project_enabled_node_stats"; private final long timestamp; @Nullable private NodeIndicesStats indices; @Nullable private final OsStats os; ... @Nullable private final NodeAllocationStats nodeAllocationStats;`——**于是**「`timestamp` 是 `private final long`」。 **于是**「`indices` 是唯一一个没有 `final` 的块字段」。 **于是**「其余十六个块字段都是 `@Nullable private final`」。

### 十七个块字段的名字

`indices`、`os`、`process`、`jvm`、`threadPool`、`fs`、`transport`、`http`、`breaker`、`scriptStats`、`scriptCacheStats`、`discoveryStats`、`ingestStats`、`adaptiveSelectionStats`、`indexingPressureStats`、`repositoriesStats`、`nodeAllocationStats`——**于是**「十七个块字段名与 getter 名并不完全对应」。 **于是**「`breaker` 的 getter 是 `getBreaker()`」。

### `StreamInput` 构造器

`public NodeStats(StreamInput in) throws IOException { super(in); timestamp = in.readVLong(); if (in.readBoolean()) { indices = new NodeIndicesStats(in); } os = in.readOptionalWriteable(OsStats::new); ... scriptStats = in.readOptionalWriteable(ScriptStats::read); scriptCacheStats = scriptStats != null ? scriptStats.toScriptCacheStats() : null; ... nodeAllocationStats = in.readOptionalWriteable(NodeAllocationStats::new); }`——**于是**「`indices` 读一个 `boolean` 再按需读」。 **于是**「`scriptCacheStats` 不读、由 `scriptStats.toScriptCacheStats()` 派生」。 **于是**「`readOptionalWriteable` 的构造器引用有两种：`X::new` 与 `X::read`」。

### `toXContentChunked`

`@Override public Iterator<? extends ToXContent> toXContentChunked(ToXContent.Params outerParams) { return Iterators.concat(chunk((builder, params) -> { ... }), ifPresent(getIndices()).toXContentChunked(outerParams), chunk((builder, p) -> builder.value(ifPresent(getOs()), p).value(ifPresent(getProcess()), p).value(ifPresent(getJvm()), p)), ... singleChunkIfPresent(getScriptCacheStats()), chunk((builder, p) -> builder.value(ifPresent(getIndexingPressureStats()), p).value(ifPresent(getRepositoriesStats()), p).value(ifPresent(getNodeAllocationStats()), p))); }`——**于是**「首块写节点身份」。 **于是**「中间是各种 `ifPresent(...).toXContentChunked(...)` 与 `singleChunkIfPresent(...)`」。 **于是**「最后一块把三个块拼在同一个 `chunk` 里」。

<figure class="wiki-viz" data-viz="elasticsearch-f108-node-stats" data-kind="flow-chart" data-title="Elasticsearch 的 NodeStats：十一个可空块与 toXContentChunked 的拼装"></figure>

## 数据结构长什么样

### 十七个块字段的类型

| 字段 | 类型 | 备注 |
|---|---|---|
| `indices` | `NodeIndicesStats` | 唯一非 `final` |
| `os` | `OsStats` | |
| `process` | `ProcessStats` | |
| `jvm` | `JvmStats` | |
| `threadPool` | `ThreadPoolStats` | |
| `fs` | `FsInfo` | |
| `transport` | `TransportStats` | |
| `http` | `HttpStats` | |
| `breaker` | `AllCircuitBreakerStats` | |
| `scriptStats` | `ScriptStats` | |
| `scriptCacheStats` | `ScriptCacheStats` | 读侧派生 |
| `discoveryStats` | `DiscoveryStats` | |
| `ingestStats` | `IngestStats` | |
| `adaptiveSelectionStats` | `AdaptiveSelectionStats` | |
| `indexingPressureStats` | `IndexingPressureStats` | |
| `repositoriesStats` | `RepositoriesStats` | |
| `nodeAllocationStats` | `NodeAllocationStats` | |

**于是**「十七个字段分属十七个不同的类型」。 **于是**「一个都不是 `int` 或 `String`」。

### 流式读写：`timestamp` 与 `indices` 特殊

| # | 写 | 读 |
|---|---|---|
| 1 | `out.writeVLong(timestamp)` | `timestamp = in.readVLong()` |
| 2 | `out.writeBoolean(indices == null ? false : true)` 再加 `indices.writeTo(out)` | `if (in.readBoolean()) indices = new NodeIndicesStats(in)` |
| 3–10 | `out.writeOptionalWriteable(os)` 等 | `in.readOptionalWriteable(OsStats::new)` 等 |

**于是**「`os` 到 `breaker` 一共八个 `writeOptionalWriteable`」。 **于是**「`scriptStats` 排第九个 `writeOptionalWriteable`」。 **于是**「`scriptCacheStats` 在 `writeTo` 里不单独写」。

### `toXContentChunked` 首块写的键

| 键 | 取值 |
|---|---|
| `name` | `getNode().getName()` |
| `transport_address` | `getNode().getAddress().toString()` |
| `host` | `getNode().getHostName()` |
| `ip` | `getNode().getAddress()` |
| `roles` | 数组、`role.roleName()` 逐个 |
| `attributes` | 仅当 `getNode().getAttributes().isEmpty() == false` |

**于是**「`roles` 用 `startArray("roles")` 与 `endArray()`」。 **于是**「`attributes` 是一个可选对象」。


**本节三张表**：十七个块字段的类型、流式读写、`toXContentChunked` 首块的键。

**第一张表十七行**。

**第二张表三行**。

**第三张表六行**。

**于是这三张表把 395 行的前半说完了**。


**看「第一张表第一行 `indices`」**：`NodeIndicesStats`、唯一非 `final`。

**看「第二行 `os`」**：`OsStats`。

**看「第三行 `process`」**：`ProcessStats`。

**表里前几行都是统计块。**

**到此为止。**


**看「第二张表第一行 `timestamp`」**：`out.writeVLong(timestamp)` / `timestamp = in.readVLong()`。

**看「第二行 `indices`」**：布尔分支。

**看「于是前两行都不走 `writeOptionalWriteable`」**。

**到此为止。**


**看「第二张表第三行起」**：`out.writeOptionalWriteable(os)` 等。

**看「于是这些块在流里都带一个「在不在」的标记」**。

**到此为止。**


**看「第三张表第一行 `name`」**：`getNode().getName()`。

**看「第二行 `transport_address`」**：`getNode().getAddress().toString()`。

**看「于是前两行都从 `getNode()` 取」**。

**到此为止。**


**看「第三张表第三行 `host`」**：`getNode().getHostName()`。

**看「第四行 `ip`」**：`getNode().getAddress()`。

**看「于是第三行是字符串、第四行是地址对象」**。

**到此为止。**


**看「第三张表第五行 `roles`」**：数组、`role.roleName()` 逐个。

**看「第六行 `attributes`」**：仅 `isEmpty() == false` 时。

**五行总是写、六行是可选的。**

**到此为止。**


**看「第一张表第六行 `fs`」**：`FsInfo`。

**看「第七行 `transport`」**：`TransportStats`。

**看「于是第六行在 `withNodeAllocationStats` 里被替换」**。

**到此为止。**


**看「第一张表第八行 `http`」**：`HttpStats`。

**看「第九行 `breaker`」**：`AllCircuitBreakerStats`。

**看「于是第九行对应的 getter 是 `getBreaker()`」**。

**到此为止。**


**看「第一张表第十行 `scriptStats`」**：`ScriptStats`。

**看「第十一行 `scriptCacheStats`」**：`ScriptCacheStats`、读侧派生。

**看「于是第十行是源、第十一行是它派生的」**。

**到此为止。**


**看「第一张表第十二行 `discoveryStats`」**：`DiscoveryStats`。

**看「第十三行 `ingestStats`」**：`IngestStats`。

**看「于是这两行在 `toXContentChunked` 里一个走 `singleChunkIfPresent`、一个走 `ifPresent(...).toXContentChunked`」**。

**到此为止。**


**看「第一张表第十四行 `adaptiveSelectionStats`」**：`AdaptiveSelectionStats`。

**看「第十五行 `indexingPressureStats`」**：`IndexingPressureStats`。

**看「于是第十四行走 `singleChunkIfPresent`、第十五行进最后一个 `chunk`」**。

**到此为止。**


**看「第一张表第十六行 `repositoriesStats`」**：`RepositoriesStats`。

**看「第十七行 `nodeAllocationStats`」**：`NodeAllocationStats`。

**看「于是最后两行都进最后一个 `chunk`」**。

**到此为止。**


**看「第二张表第三行「3–10」」**：`writeOptionalWriteable` 与 `readOptionalWriteable`。

**看「于是表里只写了 `os` 到 `breaker` 这一段作示例」**。

**到此为止。**


**看「第三张表最后一行 `attributes`」**：可选对象。

**看「于是它在 `isEmpty() == false` 时才出现」**。

**到此为止。**


**看「第三张表第五行 `roles`」**：每一项是 `role.roleName()`。

**数组里是字符串、不是对象。**

**到此为止。**


**第三张表第一行到第四行都由 `getNode()` 取值，第五行遍历角色、第六行遍历属性，所以首块只依赖节点对象本身。**

## 怎么实现的

### 十九参构造器

`public NodeStats(DiscoveryNode node, long timestamp, @Nullable NodeIndicesStats indices, @Nullable OsStats os, @Nullable ProcessStats process, @Nullable JvmStats jvm, @Nullable ThreadPoolStats threadPool, @Nullable FsInfo fs, @Nullable TransportStats transport, @Nullable HttpStats http, @Nullable AllCircuitBreakerStats breaker, @Nullable ScriptStats scriptStats, @Nullable DiscoveryStats discoveryStats, @Nullable IngestStats ingestStats, @Nullable AdaptiveSelectionStats adaptiveSelectionStats, @Nullable ScriptCacheStats scriptCacheStats, @Nullable IndexingPressureStats indexingPressureStats, @Nullable RepositoriesStats repositoriesStats, @Nullable NodeAllocationStats nodeAllocationStats)`：`super(node); this.timestamp = timestamp; ...`——**于是**「`node` 传给 `super`、`timestamp` 存字段」。 **于是**「十七个块都是 `this.x = x;`」。 **于是**「注意形参顺序里 `discoveryStats` 在 `ingestStats` 之前、而 `scriptCacheStats` 在 `adaptiveSelectionStats` 之后」。

### `withNodeAllocationStats`

`public NodeStats withNodeAllocationStats(@Nullable NodeAllocationStats nodeAllocationStats, @Nullable DiskThresholdSettings masterThresholdSettings) { return new NodeStats(getNode(), timestamp, indices, os, process, jvm, threadPool, FsInfo.setEffectiveWatermarks(fs, masterThresholdSettings, getNode().isDedicatedFrozenNode()), transport, http, breaker, scriptStats, discoveryStats, ingestStats, adaptiveSelectionStats, scriptCacheStats, indexingPressureStats, repositoriesStats, nodeAllocationStats); }`——**于是**「它返回一个新的 `NodeStats`」。 **于是**「`fs` 那个实参被 `FsInfo.setEffectiveWatermarks(...)` 替换」。 **于是**「原对象不变」。

### getter

`getTimestamp()`、`getHostname()`（`getNode().getHostName()`）、`getIndices()`、`getOs()`、`getProcess()`、`getJvm()`、`getThreadPool()`、`getFs()`、`getTransport()`、`getHttp()`、`getBreaker()`、`getScriptStats()`、`getDiscoveryStats()`、`getIngestStats()`、`getAdaptiveSelectionStats()`、`getScriptCacheStats()`、`getIndexingPressureStats()`、`getRepositoriesStats()`、`getNodeAllocationStats()`——**于是**「除 `getTimestamp` 与 `getHostname` 外都带 `@Nullable`」。 **于是**「`getTimestamp()` 写成 `return this.timestamp;`」。

### `writeTo`

`@Override public void writeTo(StreamOutput out) throws IOException { super.writeTo(out); out.writeVLong(timestamp); if (indices == null) { out.writeBoolean(false); } else { out.writeBoolean(true); indices.writeTo(out); } out.writeOptionalWriteable(os); ... out.writeOptionalWriteable(nodeAllocationStats); }`——**于是**「`indices` 用 `boolean` 分支、其余十四个（含 `scriptStats`）走 `writeOptionalWriteable`」。 **于是**「`scriptCacheStats` 不单独写」。

### `toXContentChunked` 首块

`chunk((builder, params) -> { builder.field("name", getNode().getName()); builder.field("transport_address", getNode().getAddress().toString()); builder.field("host", getNode().getHostName()); builder.field("ip", getNode().getAddress()); builder.startArray("roles"); for (DiscoveryNodeRole role : getNode().getRoles()) { builder.value(role.roleName()); } builder.endArray(); if (getNode().getAttributes().isEmpty() == false) { builder.startObject("attributes"); for (Map.Entry<String, String> attrEntry : getNode().getAttributes().entrySet()) { builder.field(attrEntry.getKey(), attrEntry.getValue()); } builder.endObject(); } return builder; })`——**于是**「首块用 `chunk((builder, params) -> {...})`」。 **于是**「`for` 遍历 `getRoles()` 与 `getAttributes().entrySet()`」。 **于是**「`attributes` 只在非空时才有」。

### `toXContentChunked` 其余块

`ifPresent(getIndices()).toXContentChunked(outerParams)`、`chunk((builder, p) -> builder.value(ifPresent(getOs()), p).value(ifPresent(getProcess()), p).value(ifPresent(getJvm()), p))`、`ifPresent(getThreadPool()).toXContentChunked(outerParams)`、`singleChunkIfPresent(getFs())`、`ifPresent(getTransport()).toXContentChunked(outerParams)`、`ifPresent(getHttp()).toXContentChunked(outerParams)`、`singleChunkIfPresent(getBreaker())`、`ifPresent(getScriptStats()).toXContentChunked(outerParams)`、`singleChunkIfPresent(getDiscoveryStats())`、`ifPresent(getIngestStats()).toXContentChunked(outerParams)`、`singleChunkIfPresent(getAdaptiveSelectionStats())`、`singleChunkIfPresent(getScriptCacheStats())`、`chunk((builder, p) -> builder.value(ifPresent(getIndexingPressureStats()), p).value(ifPresent(getRepositoriesStats()), p).value(ifPresent(getNodeAllocationStats()), p))`——**于是**「两种写法：`ifPresent(...).toXContentChunked(outerParams)` 与 `singleChunkIfPresent(...)`」。 **于是**「`os`/`process`/`jvm` 三个与末尾三个各自合在一个 `chunk` 里」。

### 三个私有 helper

`private static ChunkedToXContent ifPresent(@Nullable ChunkedToXContent chunkedToXContent) { return Objects.requireNonNullElse(chunkedToXContent, ChunkedToXContent.EMPTY); }`、`private static ToXContent ifPresent(@Nullable ToXContent toXContent) { return Objects.requireNonNullElse(toXContent, ToXContent.EMPTY); }`、`private static Iterator<ToXContent> singleChunkIfPresent(ToXContent toXContent) { return toXContent == null ? Collections.emptyIterator() : ChunkedToXContentHelper.chunk(toXContent); }`——**于是**「`ifPresent` 是两个重载」。 **于是**「`singleChunkIfPresent` 对 `null` 给空迭代器」。

### 本页不展开的

**`BaseNodeResponse`**、**`NodeIndicesStats`**、**`FsInfo.setEffectiveWatermarks`**、**`AllCircuitBreakerStats`**、**`ScriptStats.toScriptCacheStats`**、**`ChunkedToXContentHelper.chunk`**、**`Iterators.concat`**、**`ChunkedToXContent.EMPTY`**——**本页没读它们**。


**文件顺序**：import、类、常量、十七个块字段、`StreamInput` 构造器、十九参构造器、`withNodeAllocationStats`、getter、`writeTo`、`toXContentChunked`、三个私有 helper。

**版权头 8 行、`package` 第 10 行**。


**看「`NodeStats` 里 `@Nullable` 一共出现五十六次」**：字段十七、getter 十七、其余二十二。

**看「于是它分布在字段、构造器、getter 与三个私有 helper 里」**。


**看「`NodeStats` 的 `toXContentChunked` 返回 `Iterators.concat(...)`」**：拼接。

**看「于是里面每个实参都是一个 chunk 或一个迭代器」**。


**看「`NodeStats` 里 `readOptionalWriteable` 出现十五次」**：全部在 `StreamInput` 构造器里、从 `os` 到 `nodeAllocationStats`。

**看「于是它与写侧那十五个 `writeOptionalWriteable` 一一对应」**。


**看「`NodeStats` 里 `chunk(` 出现四次」**：首块、`os`/`process`/`jvm` 一块、末尾一块、`singleChunkIfPresent`。

**看「于是 `toXContentChunked` 里前三处、helper 里一处」**。


**看「`NodeStats` 里 `ifPresent(` 出现多次」**：`toXContentChunked` 里与 helper 声明。

**看「于是 `ifPresent` 有 `ChunkedToXContent` 与 `ToXContent` 两个重载」**。


**看「`NodeStats` 的 `getHostname()` 与 `getTimestamp()` 排最前」**：两个。

**看「于是其余十七个 getter 在它们之后」**。


**看「`NodeStats` 的 `writeTo` 里 `out.writeBoolean(false)` 与 `out.writeBoolean(true)` 各出现一次」**：一对。

**看「于是 `indices == null` 就走 `false` 那条」**。

**到此为止。**


**看「`NodeStats` 的 `getTimestamp()` 写成 `return this.timestamp;`」**：带 `this.`。

**看「于是 `getHostname()` 是 `return getNode().getHostName();`」**。

**到此为止。**


**看「`NodeStats` 的 `toXContentChunked` 里 `singleChunkIfPresent` 出现六次」**：`fs`、`breaker`、`discoveryStats`、`adaptiveSelectionStats`、`scriptCacheStats` 五处调用，加上它自己的声明共六处。

**看「于是其余走 `ifPresent(...).toXContentChunked(outerParams)`」**。

## 一次操作里数据怎么变

**`new NodeStats(in)`**：`super(in)` → `readVLong` → 读 `boolean` 决定读不读 `indices` → 十四个 `readOptionalWriteable` → `scriptCacheStats` 由 `scriptStats` 派生。

**`new NodeStats(node, timestamp, 十七个)`**：`super(node)` → 字段赋值。

**`withNodeAllocationStats(nodeAllocationStats, masterThresholdSettings)`**：`new NodeStats(getNode(), timestamp, indices, os, process, jvm, threadPool, FsInfo.setEffectiveWatermarks(fs, masterThresholdSettings, getNode().isDedicatedFrozenNode()), transport, http, breaker, scriptStats, discoveryStats, ingestStats, adaptiveSelectionStats, scriptCacheStats, indexingPressureStats, repositoriesStats, nodeAllocationStats)`。

**`writeTo(out)`**：`super.writeTo(out)` → `writeVLong(timestamp)` → `indices` 有无的 `boolean`（有则 `indices.writeTo(out)`）→ 十四个 `writeOptionalWriteable`。

**`toXContentChunked(outerParams)`**：首块写身份 → `getIndices()` 的 chunk → `os`/`process`/`jvm` 一块 → `threadPool` → `fs` → `transport` → `http` → `breaker` → `scriptStats` → `discoveryStats` → `ingestStats` → `adaptiveSelectionStats` → `scriptCacheStats` → 最后一块三个。


**看「`new NodeStats(in)`」**：`super(in)` → `readVLong` → 读 `boolean` 决定读不读 `indices` → 十四个 `readOptionalWriteable` → `scriptCacheStats` 由 `scriptStats` 派生。

**看「`new NodeStats(node, timestamp, 十七个)`」**：`super(node)` → 字段赋值。

**看「`withNodeAllocationStats(nodeAllocationStats, masterThresholdSettings)`」**：`new NodeStats(getNode(), timestamp, indices, os, process, jvm, threadPool, FsInfo.setEffectiveWatermarks(fs, masterThresholdSettings, getNode().isDedicatedFrozenNode()), transport, http, breaker, scriptStats, discoveryStats, ingestStats, adaptiveSelectionStats, scriptCacheStats, indexingPressureStats, repositoriesStats, nodeAllocationStats)`。

**看「`writeTo(out)`」**：`super.writeTo(out)` → `writeVLong(timestamp)` → `indices` 有无的 `boolean`（有则 `indices.writeTo(out)`）→ 十四个 `writeOptionalWriteable`。

**看「`toXContentChunked(outerParams)`」**：首块写身份 → `getIndices()` 的 chunk → `os`/`process`/`jvm` 一块 → `threadPool` → `fs` → `transport` → `http` → `breaker` → `scriptStats` → `discoveryStats` → `ingestStats` → `adaptiveSelectionStats` → `scriptCacheStats` → 最后一块三个。


**看「`new NodeStats(in)` 里 `super(in)` 排第一」**：父类先。

**看「于是 `timestamp = in.readVLong()` 紧跟其后」**。

**到此为止。**


**看「`new NodeStats(in)` 里 `if (in.readBoolean()) indices = new NodeIndicesStats(in)`」**：分支。

**看「于是 `indices` 读不读看那一位布尔」**。

**到此为止。**


**看「`scriptCacheStats = scriptStats != null ? scriptStats.toScriptCacheStats() : null`」**：派生。

**看「于是它不来自流、来自 `scriptStats`」**。

**到此为止。**


**看「`withNodeAllocationStats` 第一个实参 `getNode()`」**：从父类取。

**看「于是新对象与原对象共享同一个节点」**。

**到此为止。**


**看「`withNodeAllocationStats` 第二个实参 `timestamp`」**：原值。

**看「于是新对象保留原时间戳」**。

**到此为止。**


**看「`withNodeAllocationStats` 的 `fs` 实参 `FsInfo.setEffectiveWatermarks(fs, masterThresholdSettings, getNode().isDedicatedFrozenNode())`」**：三参。

**看「于是它顺带改了 `fs`」**。

**到此为止。**


**看「`withNodeAllocationStats` 的返回是个 `new NodeStats(...)`」**：新对象。

**看「于是它只读原对象的字段、不修改」**。

**到此为止。**


**看「`withNodeAllocationStats` 第一个实参 `nodeAllocationStats`」**：原样传给新对象。

**看「于是它不需要改变别的块」**。

**到此为止。**


**看「`withNodeAllocationStats` 的第三个实参起一路照抄」**：`transport`、`http`、`breaker` 等。

**看「于是只有 `fs` 与 `nodeAllocationStats` 两个实参不是原值」**。

**到此为止。**


**看「`toXContentChunked` 里 `getIndices()` 那一段走 `ifPresent(getIndices()).toXContentChunked(outerParams)`」**：一段。

**看「于是 `indices` 为 `null` 时给的是 `EMPTY` 的 `toXContentChunked`」**。

**到此为止。**


**看「`ifPresent(getTransport()).toXContentChunked(outerParams)`」**：一段。

**看「于是 `transport` 的块交给它自己去分块」**。

**到此为止。**


**看「`withNodeAllocationStats` 里 `FsInfo.setEffectiveWatermarks(fs, masterThresholdSettings, getNode().isDedicatedFrozenNode())` 用的 `fs` 是原字段值」**：原值。

**看「于是它不先改原对象的 `fs`」**。

**到此为止。**


**看「`withNodeAllocationStats` 传进 `new NodeStats(...)` 的第一个实参是 `getNode()`」**：父类。

**看「于是节点对象由 `getNode()` 给出」**。

**到此为止。**


**看「`withNodeAllocationStats` 用的是原 `timestamp` 而非 `System.currentTimeMillis()`」**：原值。

**看「于是新对象与原对象的时间戳相同」**。

**到此为止。**


**看「`new NodeStats(in)` 里 `os = in.readOptionalWriteable(OsStats::new)` 这类调用一共十四处」**：十四。

**看「于是 `scriptCacheStats` 不在其中」**。

**到此为止。**


**看「`readOptionalWriteable` 传的构造器引用有两类：`OsStats::new` 这类与 `ScriptStats::read` 这类」**：副产品。

**看「于是读侧对每个块都用同一把钥匙」**。

**到此为止。**


**`nodeOperation` 那边用十六个布尔拼出这些块，所以同一个请求里有的块是 `null`、有的不是，`toXContentChunked` 对 `null` 块一律用 `EMPTY` 顶替。**

**`merge` 那边只补 `nodeAllocationStats` 并把 `fs` 的生效水位移正，其余的块照抄原对象。**

## 关键取舍

- **`public class`。** 允许继承；代价是「本页不说有没有子类」。
- **`indices` 是唯一非 `final` 的块字段。** 可在读侧按需赋值；代价是「其他十六个都 `final`」。
- **`timestamp` 是 `long`、`writeVLong`。** 时间戳；代价是「变长编码」。
- **`indices` 在流里用 `boolean` + 分支读写。** 不用 `readOptionalWriteable`；代价是「写法长一点」。
- **`scriptCacheStats` 不单独写、由 `scriptStats.toScriptCacheStats()` 派生。** 少写一项；代价是「读侧要先有 `scriptStats`」。
- **`readOptionalWriteable` 的构造器引用有 `X::new` 与 `X::read` 两种。** `ScriptStats` 与 `IngestStats` 用 `::read`；代价是「读代码时要注意」。
- **`withNodeAllocationStats` 调 `FsInfo.setEffectiveWatermarks(fs, masterThresholdSettings, getNode().isDedicatedFrozenNode())`。** 顺带改 `fs`；代价是「不只合并分配统计」。
- **`toXContentChunked` 用 `ifPresent` 与 `singleChunkIfPresent`。** 可空块缺省时给 `EMPTY`；代价是「两种 helper」。
- **`os`/`process`/`jvm` 与末尾三个合在同一个 `chunk` 里。** 少建对象；代价是「一块里多个 `value`」。
- **`attributes` 只在 `isEmpty() == false` 时写。** 可选对象；代价是「空 map 时 JSON 里没有 `attributes` 这个键」。
- **`attributes` 的 `for` 用 `Map.Entry<String, String>`。** 字符串键值；代价是「只支持字符串属性」。
- **`getHostname()` 返回 `getNode().getHostName()`。** 一个便捷 getter；代价是「大小写 `name` 不同」。


**`package` 是 `org.elasticsearch.action.admin.cluster.node.stats`**。


**`@Nullable` 在文件里共出现五十六次：字段十七、getter 十七、`withNodeAllocationStats` 形参两处、十九参构造器形参十七处、`ifPresent` 重载与 `singleChunkIfPresent` 共三处**。


**`toXContentChunked` 直接把 `Iterators.concat(...)` 的结果 `return` 出去、没有中间变量**。


**`readOptionalWriteable` 与 `writeOptionalWriteable` 在文件里各出现十五次**。


**`ChunkedToXContentHelper.chunk(...)` 在文件里出现四次：`toXContentChunked` 里三处、`singleChunkIfPresent` 里一处**。


**`ifPresent` 的两个重载分别接 `ChunkedToXContent` 与 `ToXContent`、用 `EMPTY` 做 `null` 兜底**。


**getter 区从 `getTimestamp()` 与 `getHostname()` 这两个开始、再接十七个 `@Nullable` getter**。


**`writeTo` 里 `indices` 的 `null` 与「非 `null`」各由 `out.writeBoolean(false)` 与 `out.writeBoolean(true)` 表态**。


**`getTimestamp()` 那一句带 `this.`、`getHostname()` 那一句不带**。


**`singleChunkIfPresent` 五处调用（另加一处声明），`ifPresent(...).toXContentChunked(outerParams)` 六处**。


**`toXContentChunked` 里每个实参都是一个 `Iterator` 或一个 `chunk`**。

## 边界与常见误解

- **十七个块字段都是 `@Nullable`；`indices` 唯一不是 `final`。**
- **`scriptCacheStats` 在 `readFrom` 侧由 `scriptStats.toScriptCacheStats()` 派生、`null` 时也是 `null`；`writeTo` 不单独写它。**
- **`readOptionalWriteable` 的构造器引用里 `ScriptStats::read` 与 `IngestStats::read` 用的是 `::read`。**
- **`withNodeAllocationStats` 的 `fs` 实参是 `FsInfo.setEffectiveWatermarks(fs, masterThresholdSettings, getNode().isDedicatedFrozenNode())`。**
- **`toXContentChunked` 首块的键是 `name`、`transport_address`、`host`、`ip`、`roles`、可选 `attributes`。**
- **`singleChunkIfPresent` 对 `null` 返回 `Collections.emptyIterator()`。**
- **`ifPresent` 有两个重载：`ChunkedToXContent` 版与 `ToXContent` 版。**
- **`getTimestamp()` 返回 `long`、`getHostname()` 返回 `getNode().getHostName()`。**

- **第一张表十七行、第二张表三行、第三张表六行。**
- **`toXContentChunked` 首块写 `name`、`transport_address`、`host`、`ip`、`roles`、`attributes`。**
- **`singleChunkIfPresent` 对 `null` 返回 `Collections.emptyIterator()`。**
- **第一张表第一行 `indices` 是唯一非 `final` 的块字段。**
- **`NodeStats(StreamInput)` 先 `super(in)`、再 `timestamp = in.readVLong()`。**
- **本页也不去说 `BaseNodeResponse` 里面有哪些字段。**
- **第二张表第一行 `timestamp` 用 `writeVLong` 与 `readVLong`、第二行 `indices` 用布尔分支。**
- **`indices` 只在 `in.readBoolean()` 为 `true` 时才读一个 `NodeIndicesStats`。**
- **本页也不去说 `readVLong` 用的是什么样的编码。**
- **第二张表第三行起全是 `readOptionalWriteable` / `writeOptionalWriteable`。**
- **`scriptCacheStats` 来自 `scriptStats.toScriptCacheStats()`、`scriptStats` 为 `null` 时它也是 `null`。**
- **本页也不去说 `toScriptCacheStats` 这个方法是如何实现的。**
- **第三张表第一行 `name` 取 `getNode().getName()`、第二行 `transport_address` 取 `getNode().getAddress().toString()`。**
- **`withNodeAllocationStats` 返回的新 `NodeStats` 与原对象共享同一个 `getNode()`。**
- **本页也不去说 `DiscoveryNode.getName()` 到底返回什么。**
- **第三张表第三行 `host` 取 `getNode().getHostName()`、第四行 `ip` 取 `getNode().getAddress()`。**
- **`withNodeAllocationStats` 保留原 `timestamp`。**
- **本页也不去说 `getAddress()` 返回的是什么类型。**
- **第三张表第五行 `roles` 总是输出数组、第六行 `attributes` 是可选的。**
- **`FsInfo.setEffectiveWatermarks(fs, masterThresholdSettings, getNode().isDedicatedFrozenNode())` 有三个实参。**
- **本页也不去说 `setEffectiveWatermarks` 这个方法是如何实现的。**
- **`withNodeAllocationStats` 返回新的 `NodeStats`、原对象不变。**
- **第一张表第六行是 `fs`（`FsInfo`）、第七行是 `transport`（`TransportStats`）。**
- **本页也不去说 `FsInfo` 里面有哪些字段。**
- **第一张表第九行 `breaker` 的 getter 是 `getBreaker()`、不是 `getBreakerStats()`。**
- **`withNodeAllocationStats` 把 `nodeAllocationStats` 原样传给新 `NodeStats`。**
- **本页也不去说 `AllCircuitBreakerStats` 里面有哪些字段。**
- **第一张表第十一行 `scriptCacheStats` 是读侧由第十行 `scriptStats` 派生的。**
- **`withNodeAllocationStats` 的 `new NodeStats(...)` 里只有 `fs` 与 `nodeAllocationStats` 两个实参不是原值。**
- **本页也不去说 `ScriptStats` 里面有哪些字段。**
- **`ifPresent(...).toXContentChunked(outerParams)` 出现六次：`indices`、`threadPool`、`transport`、`http`、`scriptStats`、`ingestStats`。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页只读了 `NodeStats` 这一个类。**

- **`toXContentChunked` 的返回值直接就是那个 `Iterators.concat(...)` 的结果。**
- **`attributes` 是一个对象、`roles` 是字符串数组。**
- **本页也不去说 `ToXContent.EMPTY` 究竟是什么东西。**

- **`toXContentChunked` 里 `indices` 为 `null` 时 `ifPresent` 给的是 `ChunkedToXContent.EMPTY`、再调 `toXContentChunked(outerParams)` 拿到的就是空迭代器。**
- **`readOptionalWriteable` 的十五处全在 `StreamInput` 构造器里。**
- **本页只读了 `NodeStats` 这一个类、并没有去读 `BaseNodeResponse`。**

- **`merge` 只补 `nodeAllocationStats` 与 `fs` 的生效水位，别的块原样保留。**
- **`nodeOperation` 的十六个布尔里 `ALLOCATIONS` 不进 `nodeService.stats`，那个块要靠 `createActionContext` 先问 master。**

## 源码落点

- [类声明、常量与字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodeStats.java#L52-L107)：`MULTI_PROJECT_ENABLED_XCONTENT_PARAM_KEY`、`timestamp`、十七个块。
- [`NodeStats(StreamInput)`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodeStats.java#L109-L131)：`readVLong`、`readBoolean`、`readOptionalWriteable`、`toScriptCacheStats`。
- [十九参构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodeStats.java#L133-L173)：`super(node)`、十七个块赋值。
- [`withNodeAllocationStats`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodeStats.java#L175-L200)：`FsInfo.setEffectiveWatermarks`。
- [getter](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodeStats.java#L202-L312)：`getTimestamp`、`getHostname`、十七个 `@Nullable` getter。
- [`writeTo`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodeStats.java#L314-L339)：`writeVLong`、`indices` 分支、十四个 `writeOptionalWriteable`。
- [`toXContentChunked` 首块](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodeStats.java#L341-L363)：`name`、`transport_address`、`host`、`ip`、`roles`、`attributes`。
- [`toXContentChunked` 其余块](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodeStats.java#L364-L382)：`ifPresent(...).toXContentChunked(...)`、`singleChunkIfPresent(...)`。
- [三个私有 helper](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodeStats.java#L384-L394)：两个 `ifPresent` 重载与 `singleChunkIfPresent`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodeStats.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `NodeStats`：395 行、一个 `long` 时间戳、十七个 `@Nullable` 块字段、`indices` 唯一非 `final`、`scriptCacheStats` 读侧派生、`withNodeAllocationStats` 重建一份并顺带改 `fs`、`writeTo` 十四个 `writeOptionalWriteable`、`toXContentChunked` 用 `chunk`/`ifPresent`/`singleChunkIfPresent` 拼。需要记住三条边界——**`scriptCacheStats` 不单独写流**、**`attributes` 只在非空时输出**、**`os`/`process`/`jvm` 与末尾三个各合在一个 `chunk` 里**。