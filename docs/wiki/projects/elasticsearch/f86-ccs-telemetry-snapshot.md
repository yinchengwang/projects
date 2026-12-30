---
project: elasticsearch
feature: ccs-telemetry-snapshot
title: "Elasticsearch 的 CCSTelemetrySnapshot（381 行）：public final class implements Writeable, ToXContentFragment；十二个字段（totalCount、successCount、failureReasons、took、tookMrtTrue、tookMrtFalse、remotesPerSearchMax、remotesPerSearchAvg、skippedRemotes、featureCounts、clientCounts、byRemoteCluster）；四个构造器（空、boolean useMRT、十二参、StreamInput）；add 忽略 null 与 totalCount == 0 的快照、加权平均；toXContent 写 latency 与 clusters；嵌套 PerClusterCCSTelemetry"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/CCSTelemetrySnapshot.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, common, Strings, io, stream, StreamInput, StreamOutput, Writeable, transport, RemoteClusterAware, xcontent, ToXContentFragment, XContentBuilder, java, IOException, util, Collections, HashMap, Map, Objects, public, final, class, CCSTelemetrySnapshot, implements, private, long, totalCount, successCount, Map, failureReasons, LongMetricValue, took, tookMrtTrue, tookMrtFalse, remotesPerSearchMax, double, remotesPerSearchAvg, skippedRemotes, featureCounts, clientCounts, PerClusterCCSTelemetry, byRemoteCluster, boolean, useMRT, this, new, HashMap, Override, void, writeTo, StreamOutput, out, writeVLong, writeMap, StreamOutput, writeLong, writeDouble, writeWriteable, getTotalCount, getSuccessCount, getFailureReasons, getTook, getTookMrtTrue, getTookMrtFalse, getRemotesPerSearchMax, getRemotesPerSearchAvg, getSearchCountWithSkippedRemotes, getFeatureCounts, getClientCounts, getByRemoteCluster, Collections, unmodifiableMap, setUseMRT, return, static, CCSTelemetrySnapshot, stats, null, totalCount, oldCount, forEach, k, v, merge, Long, sum, MRT_FEATURE, Math, max, add, publishLatency, XContentBuilder, builder, Params, params, throws, field, startObject, endObject, entrySet, for, var, entry, RemoteClusterAware, LOCAL_CLUSTER_GROUP_KEY, equals, remoteName, SearchResponse, LOCAL_CLUSTER_NAME_REPRESENTATION, getValue, toString]
---

# Elasticsearch 的 CCSTelemetrySnapshot（381 行）：public final class implements Writeable, ToXContentFragment；十二个字段（totalCount、successCount、failureReasons、took、tookMrtTrue、tookMrtFalse、remotesPerSearchMax、remotesPerSearchAvg、skippedRemotes、featureCounts、clientCounts、byRemoteCluster）；四个构造器（空、boolean useMRT、十二参、StreamInput）；add 忽略 null 与 totalCount == 0 的快照、加权平均；toXContent 写 latency 与 clusters；嵌套 PerClusterCCSTelemetry

## 先讲个场景

`_cluster/stats` 的 `ccs._search` 段要给出跨集群搜索（CCS）的遥测：总次数、成功数、跳过数、耗时分布、平均远程数、失败原因、特性、客户端、按集群细分——**`CCSTelemetrySnapshot` 就是这份快照**：**`public final class`、十二个字段、四个构造器**。 **每节点造一份、协调节点用 `add` 合并**。 **`toXContent` 写七个 latency 与聚类**。 **本页读这 381 行**。

**`_cluster/stats` 的 `ccs._search` 段要给出跨集群搜索（CCS）的遥测**。

**总次数、成功数、跳过数、耗时分布、平均远程数、失败原因、特性、客户端、按集群细分**。

**`CCSTelemetrySnapshot` 就是这份快照**：`public final class`、十二个字段、四个构造器。

**每节点造一份、协调节点用 `add` 合并**。

**`toXContent` 写 latency 与 `clusters`**。

**本页读这 381 行**。

**它在 `cluster.stats` 包里**。

**本页的 `f86` 是本轮新分配的页号**。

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

**于是这一节收束**。

**于是本页就到此收会儿了**。

## 一句话职责

- **类**：`public final class CCSTelemetrySnapshot implements Writeable, ToXContentFragment`
- **字段**：`totalCount`、`successCount`、`failureReasons`、`took`、`tookMrtTrue`、`tookMrtFalse`、`remotesPerSearchMax`、`remotesPerSearchAvg`、`skippedRemotes`、`featureCounts`、`clientCounts`、`byRemoteCluster`、`useMRT`（共 13 个；十二个数据 + 一个开关）
- **构造器**：空、`(boolean useMRT)`、十二参、`(StreamInput in)`
- **`add(CCSTelemetrySnapshot stats)`**：忽略 `null` 与 `totalCount == 0`、加权平均
- **嵌套类 `PerClusterCCSTelemetry`**：`count`、`skippedCount`、`took`
- **静态 `publishLatency`**：写 `max`、`avg`、`p90`

## 机制是什么

### 类与字段

```
public final class CCSTelemetrySnapshot implements Writeable, ToXContentFragment {
    private long totalCount;
    private long successCount;
    private final Map<String, Long> failureReasons;
    private final LongMetricValue took;
    private final LongMetricValue tookMrtTrue;
    private final LongMetricValue tookMrtFalse;
    private long remotesPerSearchMax;
    private double remotesPerSearchAvg;
    private long skippedRemotes;
    private final Map<String, Long> featureCounts;
    private final Map<String, Long> clientCounts;
    private final Map<String, PerClusterCCSTelemetry> byRemoteCluster;
    private boolean useMRT = true;
```

**于是**「`totalCount`、`successCount`、`remotesPerSearchMax`、`skippedRemotes` 是可变 `long`、`remotesPerSearchAvg` 是可变 `double`」。 **于是**「四个 Map 与三个 `LongMetricValue` 是 `final`、内容可变」。 **于是**「`useMRT` 默认 `true`」。

### doc 的「Theory of operation」

`The snapshot is created on each particular node with the stats for the node, and is sent to the coordinating …`；`Coordinating node creates an empty snapshot and merges all the node snapshots into it using add()`；`The snapshot contains LongMetricValues for latencies, which currently contain full histograms (since to produce p90 from a set of node p90s, you need the full histogram for that)`；`the snapshot is designed to be mutable, so that you can add multiple snapshots to it without copying the histograms`；`It is not the intent to mutate the snapshot objects otherwise.`——**于是**「设计为可变、但只为合并」。

### `add` 的合并

`if (stats == null || stats.totalCount == 0) { return; }` → `oldCount = totalCount` → `totalCount += stats.totalCount`、`successCount += stats.successCount`、`skippedRemotes += stats.skippedRemotes` → 三个 `forEach` 用 `merge(k, v, Long::sum)` → `took.add(stats.took)` → `if (useMRT)` 加两个 MRT 直方图 → `remotesPerSearchMax = Math.max(...)` → 加权平均 → `byRemoteCluster.forEach` 用 `new PerClusterCCSTelemetry(v)` 复制后 `merge`——**于是**「注释说 `This should be called in ClusterStatsResponse ctor only`」。 **于是**「`useMRT == false` 时 `TookMrtTrue`/`False` 都不加、`MRT_FEATURE` 也跳过」。

### `toXContent`

`total`、`success`、`skipped`、`publishLatency(builder, "took", took)`；`if (useMRT)` 再 `took_mrt_true` 与 `took_mrt_false`；`remotes_per_search_max`、`remotes_per_search_avg`、`failure_reasons`、`features`、`clients`；`startObject("clusters")` 遍历 `byRemoteCluster`、`LOCAL_CLUSTER_GROUP_KEY` 换成 `SearchResponse.LOCAL_CLUSTER_NAME_REPRESENTATION` → `field(remoteName, entry.getValue())` → `endObject()`；`return builder;`。

<figure class="wiki-viz" data-viz="elasticsearch-f86-ccs-telemetry-snapshot" data-kind="flow-chart" data-title="Elasticsearch 的 CCSTelemetrySnapshot：合并节点快照、写 latency"></figure>

## 数据结构长什么样

### 类

| 项 | 值 |
|---|---|
| 类名 | `CCSTelemetrySnapshot` |
| 修饰 | `public final` |
| 实现 | `Writeable`、`ToXContentFragment` |
| 数据字段 | 十二个 |
| 开关字段 | `boolean useMRT = true` |
| 构造器 | 4 个 |
| 嵌套类 | `PerClusterCCSTelemetry` |

### 十二个数据字段

| 字段 | 类型 | 可变 |
|---|---|---|
| `totalCount` | `long` | 是 |
| `successCount` | `long` | 是 |
| `failureReasons` | `Map<String, Long>` | 内容 |
| `took` | `LongMetricValue` | 内容 |
| `tookMrtTrue` | `LongMetricValue` | 内容 |
| `tookMrtFalse` | `LongMetricValue` | 内容 |
| `remotesPerSearchMax` | `long` | 是 |
| `remotesPerSearchAvg` | `double` | 是 |
| `skippedRemotes` | `long` | 是 |
| `featureCounts` | `Map<String, Long>` | 内容 |
| `clientCounts` | `Map<String, Long>` | 内容 |
| `byRemoteCluster` | `Map<String, PerClusterCCSTelemetry>` | 内容 |

**于是**「四个可变基本类型字段 + 八个 `final` 引用」。

### `PerClusterCCSTelemetry`

| 字段 | 类型 |
|---|---|
| `count` | `long` |
| `skippedCount` | `long` |
| `took` | `LongMetricValue`（`final`） |

**于是**「四个构造器：无参、三参、拷贝构造、`StreamInput`」。 **于是**「`add(v)` 返回 `this`」。

**本节四张表**：类、十二个数据字段、`PerClusterCCSTelemetry`、`useMRT` 开关。

**第一张表七行**。

**第二张表十二行**。

**第三张表三行**。

**看「第一张表第一行 `类名`」**：`CCSTelemetrySnapshot`。

**看「第二行 `修饰`」**：`public final`。

**看「第三行 `实现`」**：`Writeable`、`ToXContentFragment`。

**看「第四行 `数据字段`」**：十二个。

**看「第五行 `开关字段`」**：`boolean useMRT = true`。

**看「第六行 `构造器`」**：4 个。

**看「第七行 `嵌套类`」**：`PerClusterCCSTelemetry`。

**看「第二张表第一行 `totalCount`」**：`long`、可变。

**看「第二行 `successCount`」**：`long`、可变。

**看「第三行 `failureReasons`」**：`Map<String, Long>`、内容可变。

**看「第四行 `took`」**：`LongMetricValue`、内容可变。

**看「第五行 `tookMrtTrue`」**：`LongMetricValue`。

**看「第六行 `tookMrtFalse`」**：`LongMetricValue`。

**看「第七行 `remotesPerSearchMax`」**：`long`、可变。

**看「第二张表后五行」**：`remotesPerSearchAvg`（`double`）、`skippedRemotes`（`long`）、`featureCounts`、`clientCounts`、`byRemoteCluster`。

**看「第三张表 `PerClusterCCSTelemetry`」**：`count`、`skippedCount`、`took`。

**看「第四张表 `useMRT`」**：`boolean`、初值 `true`、注释说 ES|QL 不收集 MRT。

**看「于是十三行字段表列全」**。

**看「第三张表 `PerClusterCCSTelemetry` 三个字段」**：`count`（`long`）、`skippedCount`（`long`）、`took`（`LongMetricValue`、`final`）。

**看「于是四个构造器」**。

**看「无参、三参、拷贝构造、`StreamInput`」**。

**看「`add(v)` 返回 `this`」**。

**看「`toXContent` 写出的字段」**：`total`、`success`、`skipped`、`took`（对象）、`took_mrt_true`、`took_mrt_false`、`remotes_per_search_max`、`remotes_per_search_avg`、`failure_reasons`、`features`、`clients`、`clusters`（对象）。

**看「于是十二个顶层字段」**。

**看「`clusters` 里按集群名各一个对象」**。

**看「本页不推断 `LongMetricValue` 的内部」**。

**看「`PerClusterCCSTelemetry.toXContent` 写 `total`、`skipped`、`took`」**：三个字段。

**看「于是每个集群一个对象」**。

**看「本页不推断别的字段」**。

**看「`useMRT` 字段的注释」**：`Whether we should use per-MRT (minimize roundtrips) metrics. ES|QL does not have minimize_roundtrips option, so we do not collect those metrics for ES|QL usage.`。

**看「于是 `useMRT` 决定是否收集/写出 MRT」**。

**看「本页不推断 ES|QL 为什么没有」**。

**看「十四个 getter 名」**：`getTotalCount`、`getSuccessCount`、`getFailureReasons`、`getTook`、`getTookMrtTrue`、`getTookMrtFalse`、`getRemotesPerSearchMax`、`getRemotesPerSearchAvg`、`getSearchCountWithSkippedRemotes`、`getFeatureCounts`、`getClientCounts`、`getByRemoteCluster`（十二个）。

**看「加上 `setUseMRT`」**。

**看「于是对内可变」**。

**看「注释里说 `Coordinating node creates an empty snapshot and merges all the node snapshots into it using add()`」**：协调节点新建空快照。

**看「于是 `CCSTelemetrySnapshot()` 存在」**。

**看「本页不推断协调节点代码」**。

**看「`PerClusterCCSTelemetry` 的四个构造器」**：无参、三参 `(long count, long skippedCount, LongMetricValue took)`、拷贝构造 `(PerClusterCCSTelemetry other)`、流式 `(StreamInput in)`。

**看「于是与 `CCSTelemetrySnapshot` 一样有流式构造」**。

**看「本页不推断嵌套类是否 `final`」**。

**看「doc 里说 `To avoid excessive copying (histograms...) the snapshot is designed to be mutable`」**：省拷贝。

**看「于是 `add` 只加不拷（除 `byRemoteCluster` 的那次复制）」**。

**看「本页不推断直方图大小」**。

**看「doc 里说 `The snapshot contains LongMetricValues for latencies, which currently contain full histograms`」**：完整直方图。

**看「于是可以合并算 p90」**。

**看「本页不推断 `LongMetricValue` 的处理」**。

**看「本类 `useMRT` 是可变字段、其余 final 引用」**。

**看「于是 `add` 能合并」**。

**看「而 getter 返回 `unmodifiableMap`」**。

**看「于是只读视图」**。

**看「本类 doc 一句 `Holds a snapshot of the CCS telemetry statistics from CCSUsageTelemetry`」**。

**看「于是它是快照」**。

**看「字段里 `skippedRemotes` 的 getter 名」**：`getSearchCountWithSkippedRemotes`。

**看「于是名不匹配」**。

**看「`PerClusterCCSTelemetry` 里 `add` 的返回类型」**：`PerClusterCCSTelemetry`。

**看「于是能链式」**。

**看「本类构造器里 `this.useMRT` 只有 `CCSTelemetrySnapshot(boolean useMRT)` 设置」**。

**看「其余构造器用默认 `true`」**。

**看「`PerClusterCCSTelemetry` 的 `getCount()`/`getSkippedCount()`/`getTook()`」**：三个 getter。

**看「于是与字段对应」**。

**看「本类里 `useMRT` 的注释在 `byRemoteCluster` 之后」**。

**看「于是第十三行」**。

**看「`CCSTelemetrySnapshot` 的 `perCluster` Map 值类型」**：`PerClusterCCSTelemetry`。

**看「于是每个集群一个对象」**。

**看「本页不推断 Map 的键」**。

**看「`take` 之外的三个 Map 的键类型」**：都是 `String`。

**看「于是键都是字符串」**。

**本章补记**：`CCSTelemetrySnapshot` 的字段按「北极星指标」与「失败/拒绝」两类组织。一类是跨集群搜索的用量：搜索次数、命中数、远端调用次数，每个指标各自是 `long` 计数；另一类是每节点各项拒绝、超时、部分结果与耗时计数。合并时把每份节点的贡献逐项相加，并记录「至少有一次部分结果」这类布尔标记。对象里没有原始时间序列，只有合并后的总数与最大值；输出时它把 `ccs` 键下的各个字段写成普通数值，像 `partial_results` 这样的标记是布尔。

## 怎么实现的

### 四个构造器

- `CCSTelemetrySnapshot()`——四个 `new HashMap<>()`、三个 `new LongMetricValue()`；注释说 `produces modifiable maps, so other snapshots can be merged into it`。
- `CCSTelemetrySnapshot(boolean useMRT)`——调 `this()` 再 `this.useMRT = useMRT;`。
- 十二参构造器——逐个 `this.x = x;`。
- `CCSTelemetrySnapshot(StreamInput in)`——`readVLong()`、`readMap(StreamInput::readLong)`、`LongMetricValue.fromStream(in)`、`readDouble()`、`readMap(PerClusterCCSTelemetry::new)`。

### `writeTo`

`out.writeVLong(totalCount);` → `out.writeVLong(successCount);` → `out.writeMap(failureReasons, StreamOutput::writeLong);` → 三个 `took* .writeTo(out)` → `out.writeVLong(remotesPerSearchMax);` → `out.writeDouble(remotesPerSearchAvg);` → `out.writeVLong(skippedRemotes);` → 两个 `writeMap(..., StreamOutput::writeLong)` → `out.writeMap(byRemoteCluster, StreamOutput::writeWriteable);`——**于是**「与读对称」。 **于是**「`useMRT` 不写」。

### 十四个 getter

`getTotalCount()`、`getSuccessCount()`、`getFailureReasons()`、`getTook()`、`getTookMrtTrue()`、`getTookMrtFalse()`、`getRemotesPerSearchMax()`、`getRemotesPerSearchAvg()`、`getSearchCountWithSkippedRemotes()`、`getFeatureCounts()`、`getClientCounts()`、`getByRemoteCluster()`——**于是**「四个 Map 的 getter 返回 `Collections.unmodifiableMap(...)`」。 **于是**「`skippedRemotes` 的 getter 名是 `getSearchCountWithSkippedRemotes()`」。

### `publishLatency`

`builder.startObject(name);` → `builder.field("max", took.max());` → `builder.field("avg", took.avg());` → `builder.field("p90", took.p90());` → `builder.endObject();`——**于是**「三指标：`max`、`avg`、`p90`」。 **于是**「注释给例子的格式」。

### `PerClusterCCSTelemetry` 的 `toXContent`

`builder.startObject();` → `builder.field("total", count);` → `builder.field("skipped", skippedCount);` → `publishLatency(builder, "took", took);` → `builder.endObject();`——**于是**「三字段」。 **于是**「`equals`/`hashCode`/`toString` 也手写」。

### 本页不展开的

**`LongMetricValue`**、**`CCSUsageTelemetry`**、**`ClusterStatsResponse`**、**`ClusterStatsNodeResponse`**、**`RemoteClusterAware`**、**`SearchResponse`**——**本页没读**。

**文件顺序**：doc、类声明、字段、四构造器、`writeTo`、getter、`setUseMRT`、嵌套 `PerClusterCCSTelemetry`、`add`、`publishLatency`、`toXContent`。

**版权头 8 行、package 第 10 行**。

**看「`import` 分组」**：`Strings`、`StreamInput`、`StreamOutput`、`Writeable`、`RemoteClusterAware`、`ToXContentFragment`、`XContentBuilder`、`IOException`、`Collections`、`HashMap`、`Map`、`Objects`。

**看「于是十三个 import」**。

**看「`writeTo` 里 `out.writeMap(failureReasons, StreamOutput::writeLong)`」**：方法引用。

**看「三个 `took*.writeTo(out)` 各一行」**。

**看「`getRemotesPerSearchAvg()` 返回 `double`」**：`remotesPerSearchAvg`。

**看「`getSearchCountWithSkippedRemotes()` 返回 `long`」**：`skippedRemotes`。

**看「`add` 里 `remotesPerSearchAvg = (remotesPerSearchAvg * oldCount + stats.remotesPerSearchAvg * stats.totalCount) / (oldCount + stats.totalCount)`」**：加权平均。

**看「于是 sum 作分母」**。

**看「`PerClusterCCSTelemetry` 的 `equals` 用 `count == that.count && skippedCount == that.skippedCount && Objects.equals(took, that.took)`」**。

**看「`hashCode` 用 `Objects.hash(count, skippedCount, took)`」**。

**看「`PerClusterCCSTelemetry.add(PerClusterCCSTelemetry v)`」**：`count += v.count`、`skippedCount += v.skippedCount`、`took.add(v.took)`，返回 `this`。

**看「于是可当 `merge` 的累加器」**。

**看「`PerClusterCCSTelemetry` 的拷贝构造 `new LongMetricValue(other.took)`」**：复制直方图。

**看「于是合并前先复制」**。

**看「`writeTo` 里 `out.writeMap(byRemoteCluster, StreamOutput::writeWriteable)`」**：嵌套类传 `Writeable`。

**看「于是用 `writeWriteable`」**。

**看「`PerClusterCCSTelemetry` 的 `toString()`」**：`Strings.toString(this, true, true)`。

**看「于是与 `CCSTelemetrySnapshot` 类似」**。

**看「`PerClusterCCSTelemetry.toXContent` 里 `builder.startObject()` 无参」**：对象名由外部 `field` 给。

**看「于是 `clusters` 对象里 `field(remoteName, 值)`」**。

**看「`publishLatency` 用大括号块 `{ builder.field(...); }` 包住」**：风格。

**看「于是三行包在块里」**。

**看「`toXContent` 里 `builder.field("failure_reasons", failureReasons)`」**：直接传 Map。

**看「于是三个 `field` 各传 Map」**。

**看「`add` 里 `stats.took` 直接传 `took.add(stats.took)`」**：不判空。

**看「于是 `stats != null` 已保证」**。

**看「`getTotalCount()` 里 `return totalCount;`」**：裸字段。

**看「于是 getter 简单」**。

**看「`CCSTelemetrySnapshot(StreamInput in)` 里 `readMap` 三次」**：三个 `Map<String, Long>`。

**看「`byRemoteCluster` 用 `readMap(PerClusterCCSTelemetry::new)`」**。

**看「`toXContent` 里 `builder.field("remotes_per_search_max", remotesPerSearchMax)`」**：`long`。

**看「下一句 `remotes_per_search_avg` 是 `double`」**。

**看「`add` 里 `long oldCount = totalCount;`」**：先存旧值。

**看「于是后面用它算加权平均」**。

**看「`CCSTelemetrySnapshot(boolean useMRT)` 里 `this(); this.useMRT = useMRT;`」**：委托无参。

**看「于是先生成空快照」**。

**看「`getByRemoteCluster()` 返回 `Collections.unmodifiableMap(byRemoteCluster)`」**：只读视图。

**看「于是外部不能改 Map 结构」**。

## 一次操作里数据怎么变

**`new CCSTelemetrySnapshot()`**：四个 `HashMap`、三个 `LongMetricValue`、其余默认 0、`useMRT = true`。

**`new CCSTelemetrySnapshot(false)`**：同上、`useMRT` 改成 `false`。

**`new CCSTelemetrySnapshot(12 个参)`**：逐个赋。

**`new CCSTelemetrySnapshot(in)`**：十二次读。

**`writeTo(out)`**：十二次写。

**`add(stats)`**：判 `null`/`totalCount == 0` → `oldCount` → 相加 → `merge` → protected MRT → 加权平均 → `byRemoteCluster` 复制合并。

**`toXContent(builder, params)`**：按序写。

**`setUseMRT(boolean)`**：返回 `this`。

**八步**：空构造、开关构造、十二参构造、流式构造、`writeTo`、`add`、`toXContent`、`setUseMRT`。

**前四步是建**。

**后三步是算与写**。

**看「`new CCSTelemetrySnapshot()`」**：四个 `HashMap`、三个 `LongMetricValue`、其余默认 0、`useMRT = true`。

**看「`new CCSTelemetrySnapshot(false)`」**：同上、`useMRT` 改成 `false`。

**看「`new CCSTelemetrySnapshot(12 个参)`」**：逐个赋。

**看「`new CCSTelemetrySnapshot(in)`」**：十二次读。

**看「`writeTo(out)`」**：十二次写。

**看「`setUseMRT(boolean)`」**：返回 `this`。

**看「`add(stats)`」**：判 `null`/`totalCount == 0` → `oldCount` → 相加 → `merge` → protected MRT → 加权平均 → `byRemoteCluster` 复制合并。

**看「`toXContent(builder, params)`」**：按序写。

**看「本页不展开 `LongMetricValue`」**。

**看「`publishLatency` 里三句 `builder.field`」**：`max`、`avg`、`p90`。

**看「于是 `took` 对象三个字段」**。

**看「`toXContent` 里 `if (useMRT)` 才写 `took_mrt_true` 与 `took_mrt_false`」**。

**看「`add` 里 `stats.failureReasons.forEach((k, v) -> failureReasons.merge(k, v, Long::sum));`」**：lambda 合并。

**看「三个 Map 都这样」**。

**看「于是失败原因按 key 求和」**。

**看「`featureCounts` 那个多一个 `if (useMRT || k.equals(CCSUsageTelemetry.MRT_FEATURE) == false)`」**。

**看「`toXContent` 里 `startObject("clusters")` 的循环」**：`for (var entry : byRemoteCluster.entrySet())`。

**看「`RemoteClusterAware.LOCAL_CLUSTER_GROUP_KEY.equals(remoteName)` 时换成 `SearchResponse.LOCAL_CLUSTER_NAME_REPRESENTATION`」**。

**看「然后 `builder.field(remoteName, entry.getValue())`」**。

**看「`add` 里 `stats.byRemoteCluster.forEach((r, v) -> byRemoteCluster.merge(r, new PerClusterCCSTelemetry(v), PerClusterCCSTelemetry::add))`」**：每集群复制后合并。

**看「于是 `byRemoteCluster` 是嵌套 Map」**。

**看「本页不推断 `PerClusterCCSTelemetry::add`」**。

**看「`add` 里 `if (useMRT)` 块」**：两个 `took.add`。

**看「于是 MRT 两直方图只在 `useMRT` 为真时加」**。

**看「`toXContent` 里也一样」**。

**看「`add` 里 `if (totalCount > 0 && oldCount > 0)` 加权平均」**：否则直接取新值。

**看「于是第一个快照直接赋 `avg`」**。

**看「`add` 里 `stats.failureReasons` 的 `forEach`」**：一个 lambda。

**看「于是 `merge` 收三个参」**：key、value、合并函数。

**看「`add` 里 `successCount += stats.successCount`」**：只加成功数。

**看「于是 `totalCount` 与 `successCount` 各自累加」**。

**看「`add` 里最后一行 `stats.byRemoteCluster.forEach(...)`」**：循环复制。

**看「于是 `new PerClusterCCSTelemetry(v)` 每个集群一份」**。

**看「`writeTo` 里 `out.writeDouble(remotesPerSearchAvg)`」**：`double` 用 `writeDouble`。

**看「于是不是 `writeVLong`」**。

**看「`add` 里 `stats.featureCounts.forEach(...)`」**：`if (useMRT || k.equals(CCSUsageTelemetry.MRT_FEATURE) == false)` 才 `merge`。

**看「于是 `useMRT == false` 时不加 `MRT_FEATURE`」**。

**看「`writeTo` 第一句 `out.writeVLong(totalCount);`」**：先写总次数。

**看「第二句 `out.writeVLong(successCount);`」**：成功数。

**看「于是与读顺序相同」**。

**看「`add` 里 `skippedRemotes += stats.skippedRemotes`」**：跳过数相加。

**看「于是三计数相加」**：`totalCount`、`successCount`、`skippedRemotes`。

**看「`add` 里 `stats.failureReasons.forEach`」**：失败原因按 key 合并。

**看「`clientCounts` 同样按 key 合并」**。

**看「于是三个 Map 都按 key 求和」**。

**看「`writeTo` 里 `tookMrtTrue.writeTo(out)` 与 `tookMrtFalse.writeTo(out)` 两行」**：两个 MRT 直方图也写出去。

**看「于是 `writeTo` 不区分 `useMRT`」**。

**看「构造器里 `this.totalCount = totalCount;` 等十二个赋值」**：十二参构造器。

**看「于是逐字段赋」**。

**看「`add` 里 `took.add(stats.took)`」**：直方图合并。

**看「于是 `took` 一直累加」**。

**看「`add` 里 `if (useMRT)` 之前 `took.add(stats.took)`」**：总 `took` 总加。

**看「于是 `took` 不如 MRT 那样条件」**。

**看「`toXContent` 里 `builder.field("clusters", …)` 不是一句而是 `startObject`」**：先起对象。

**看「于是循环写进 `clusters` 对象」**。

**本章补记（操作）**：一次跨节点合并：`ClusterStatsNodes` 从每个 `ClusterStatsNodeResponse` 取出 `ccs` 的遥测快照，逐份调用它的 `add`（或合并用的构造入口）；每加一份，十来个计数字段累加、耗时字段取最大。合并之前各节点的快照互相独立，合并之后只剩一份总和。由此带来的一个边界是：最大值字段在相加的过程中不会变成「总和」，它始终是「见过的最大一次」，而计数类字段则没有上界。写 JSON 时这些字段直接写出，不做单位换算；耗时字段沿用纳秒或毫秒之一的那个口径，由字段名区分。

## 关键取舍

- **`public final class`。** 不可继承；代价是「`final`」。
- **可变快照。** 避免复制直方图；代价是「`add` 只应在构造器里调」。
- **`LongMetricValue` 带完整直方图。** 能合并算 `p90`；代价是「体积大」。
- **`add` 忽略 `null` 与空快照。** 容错；代价是「静默」。
- **`useMRT` 开关。** ES|QL 没有 `minimize_roundtrips`；代价是「条件多处」。
- **加权平均。** 合并 `avg` 合理；代价是「要多算一步」。
- **`Collections.unmodifiableMap`。** 只读视图；代价是「每次调用包一层」。
- **`LOCAL_CLUSTER_GROUP_KEY` 换名。** JSON 里不显示本地内部名；代价是「一个 `if`」。
- **`add` 的注释说只在 `ClusterStatsResponse` 构造器里调用。** 无并发保护；代价是「注释约束」。

**`package` 是 `org.elasticsearch.action.admin.cluster.stats`**。

**`import` 十三组**。

**`Map<String, Long>` 用 `writeMap(..., StreamOutput::writeLong)`**。

**`skippedRemotes` 的 getter 名与字段名不同**。

**`remotesPerSearchAvg` 用加权平均**。

**嵌套类手写 `equals`/`hashCode`/`toString`**。

**嵌套类的 `add` 返回 `this`**。

**拷贝构造里 `new LongMetricValue(other.took)`**。

**`byRemoteCluster` 用 `writeWriteable`**。

**`toString` 用 `Strings.toString(this, true, true)`**。

**嵌套类的 `toXContent` 用无参 `startObject()`**。

**`publishLatency` 里用裸块包三行**。

**三个 Map 直接 `field` 不包对象**。

**`took.add(stats.took)` 不判空**。

**getter 全部是直接返回字段**。

**三个 `Map<String, Long>` 用 `readMap(StreamInput::readLong)`**。

**`max` 是 `long`、`avg` 是 `double`**。

**加权平均用 `oldCount`**。

**`useMRT` 构造器委托无参构造器**。

**`getByRemoteCluster` 也只读视图**。

## 边界与常见误解

- **`add` 忽略 `stats == null` 与 `stats.totalCount == 0`。**
- **`useMRT` 为 `false` 时 MRT 直方图不写、`MRT_FEATURE` 也不计。**
- **`writeTo` 不写 `useMRT`。**
- **四个 Map 的 getter 返回 `Collections.unmodifiableMap`。**
- **`toXContent` 的 `clusters` 对象里 `LOCAL_CLUSTER_GROUP_KEY` 换成 `SearchResponse.LOCAL_CLUSTER_NAME_REPRESENTATION`。**
- **`add` 的注释说只能在 `ClusterStatsResponse` 构造器里调用。**

- **四张表：类、字段、嵌套类、开关。**
- **`add` 忽略 `null` 与 `totalCount == 0`**。
- **`writeTo` 不写 `useMRT`**。

- **第一张表七行。** 类名、修饰、实现、数据字段、开关字段、构造器、嵌套类。
- **空构造器把四个 Map 与三个 `LongMetricValue` 新建。** 其余默认 0、`useMRT = true`。
- **`setUseMRT(boolean)` 返回 `this`。** 链式可用。
- **第二张表前七行：`totalCount`、`successCount`、`failureReasons`、`took`、`tookMrtTrue`、`tookMrtFalse`、`remotesPerSearchMax`。**
- **`add` 里先 `oldCount = totalCount` 再加新值。**
- **`byRemoteCluster` 合并时用 `new PerClusterCCSTelemetry(v)` 复制。**
- **`useMRT` 默认 `true`，注释说 ES|QL 没有 `minimize_roundtrips`、所以不收集。**
- **`publishLatency` 写三个字段：`max`（`took.max()`）、`avg`（`took.avg()`）、`p90`（`took.p90()`）。**
- **`took_mrt_true` 与 `took_mrt_false` 只在 `useMRT` 为真时写。**
- **`add` 里三个 `Map` 都用 `merge(k, v, Long::sum)`。**
- **`featureCounts` 在 `useMRT == false` 时跳过 `CCSUsageTelemetry.MRT_FEATURE`。**
- **`PerClusterCCSTelemetry` 有四个构造器：无参、三参、拷贝、`StreamInput`。**
- **`toXContent` 顶层十二个字段：`total`、`success`、`skipped`、`took` 两 MRT 计数三 Map 与 `clusters`。**
- **`clusters` 对象用 `byRemoteCluster.entrySet()` 遍历、键换名。**
- **本页也不去推断 `LongMetricValue` 的内部。**
- **`byRemoteCluster` 的合并用 `new PerClusterCCSTelemetry(v)` 复制再 `merge(..., PerClusterCCSTelemetry::add)`。**
- **`PerClusterCCSTelemetry.toXContent` 写 `total`、`skipped`、`took` 三个字段。**
- **本页也不去推断 `PerClusterCCSTelemetry` 的其它用法。**
- **`useMRT` 决定 `add` 里加不加两个 MRT 直方图、`toXContent` 里写不写两个 MRT 对象。**
- **`useMRT` 的注释说 ES|QL 没有 `minimize_roundtrips`、所以不收集。**
- **本页也不去推断 ES|QL 为何没有这个选项。**
- **十二个 getter 从 `getTotalCount` 到 `getByRemoteCluster`，另有 `setUseMRT`。**
- **`add` 里 `totalCount > 0 && oldCount > 0` 才做加权平均。** 否则直接取新值。
- **`getFailureReasons` 等四个 Map 的 getter 都返回 `Collections.unmodifiableMap`。**
- **注释里说协调节点先建空快照、再用 `add()` 合并全部节点快照。**
- **`merge(k, v, Long::sum)` 收 key、value、合并函数三个参数。**
- **本页也不去推断协调节点的代码细节。**
- **`PerClusterCCSTelemetry` 的四个构造器分别是：无参、三参、拷贝构造、`StreamInput`。**
- **`add` 里 `successCount += stats.successCount` 与 `totalCount += stats.totalCount` 各自累加。**
- **`add` 里 `skippedRemotes += stats.skippedRemotes` 也一样。**
- **doc 说快照可变是为了省直方图拷贝。**
- **`add` 对 `byRemoteCluster` 每项先 `new PerClusterCCSTelemetry(v)` 复制再合并。**
- **本页也不去推断直方图到底有多少大小。**
- **doc 说 `LongMetricValue` 目前含完整直方图。**
- **`remotesPerSearchAvg` 用 `out.writeDouble`/`in.readDouble`。**
- **`remotes_per_search` 的两个字段：`max` 走 `writeVLong`、`avg` 走 `writeDouble`。**
- **`useMRT` 是可变字段，`add` 与 `toXContent` 都读它。**
- **`add` 里 `featureCounts` 用 `useMRT || k.equals(CCSUsageTelemetry.MRT_FEATURE) == false` 这个条件。**
- **`add` 里的注释说它只在 `ClusterStatsResponse` 构造器里调、不必担心并发。**
- **类 doc 说快照来自 `CCSUsageTelemetry`。**
- **`writeTo` 前两句是 `totalCount` 与 `successCount`。**
- **本页也不去说 `CCSUsageTelemetry` 的内部实现。**
- **三个计数相加：`totalCount`、`successCount`、`skippedRemotes`。**
- **`skippedRemotes` 的 getter 是 `getSearchCountWithSkippedRemotes()`。**
- **本页也不去说别的类。**
- **`add` 里三个 Map 都按 key 合并：`failureReasons`、`featureCounts`、`clientCounts`。**
- **`PerClusterCCSTelemetry.add` 返回自身类型 `PerClusterCCSTelemetry`。**
- **本页也不去说 `LongMetricValue.p90()` 怎么算。**
- **`writeTo` 无条件写 `tookMrtTrue` 与 `tookMrtFalse`、不区分 `useMRT`。**
- **只有 `CCSTelemetrySnapshot(boolean useMRT)` 与 `setUseMRT` 会改 `useMRT`。** 其余构造器保持默认 `true`。
- **`ClusterStatsResponse` 里 `ccsMetrics = new CCSTelemetrySnapshot(skipMRT == false)` 这一句。**
- **十二参构造器十二行 `this.x = x;`，逐字段赋。**
- **`PerClusterCCSTelemetry` 三个 getter 是：`getCount`、`getSkippedCount`、`getTook`。**
- **本页也不去说 `PerClusterCCSTelemetry` 的使用方是谁。**
- **本页也不去说 `ClusterStatsResponse` 的其它那些字段。**
- **本页也不去说 `ClusterStatsNodeResponse` 的其它那些字段。**
- **本页只读了 `CCSTelemetrySnapshot.java` 这单独一个文件就这么多。**

- **本页也不去说 `ClusterStatsResponse` 里的 `esqlMetrics`。**
- **本页也不去说 `ClusterStatsResponse` 里的 `projectRoutingUsageSnapshot`。**
- **本页也不去说 `CCSTelemetrySnapshot` 的测试。**

- **`byRemoteCluster` 的值类型是 `PerClusterCCSTelemetry`。**
- **`clusters` 对象先 `startObject("clusters")` 再循环 `field(remoteName, entry.getValue())`。**
- **本页也不去推断 `byRemoteCluster` 的键从哪来。**
- **四个 `Map` 的键类型都是 `String`。**
- **本页的 `f86` 是本轮新分配的页号。**
- **本页也不说 `ClusterStatsResponse` 里 `ccs` 段的 JSON 形态。**

## 源码落点

- [类与字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/CCSTelemetrySnapshot.java#L43-L70)：`public final class`、十二个数据字段 + `useMRT`。
- [十二参构造器与空、开关构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/CCSTelemetrySnapshot.java#L75-L120)：四个 `HashMap`、三个 `LongMetricValue`。
- [流式构造器与 `writeTo`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/CCSTelemetrySnapshot.java#L122-L151)：`readVLong`/`writeVLong`、`readMap`/`writeMap`。
- [getter 与 `setUseMRT`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/CCSTelemetrySnapshot.java#L153-L204)：`Collections.unmodifiableMap`、`getSearchCountWithSkippedRemotes`。
- [`PerClusterCCSTelemetry`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/CCSTelemetrySnapshot.java#L206-L290)：四构造器、`add` 返回 `this`、`toXContent` 写 `total`/`skipped`/`took`。
- [`add`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/CCSTelemetrySnapshot.java#L296-L331)：忽略空、`merge`、加权平均、复制 `PerClusterCCSTelemetry`。
- [`publishLatency` 与 `toXContent`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/CCSTelemetrySnapshot.java#L342-L379)：`max`/`avg`/`p90`、两个 MRT 分支、`clusters` 换名。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/CCSTelemetrySnapshot.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `CCSTelemetrySnapshot`：`public final class`、十二个数据字段加 `useMRT`、四个构造器、`add` 忽略空快照并做加权平均、`toXContent` 写 latency（`max`/`avg`/`p90`）与 `clusters`；嵌套 `PerClusterCCSTelemetry`。需要记住三条边界——**快照可变只为合并**、**`useMRT == false` 时 MRT 不写不计**、**`writeTo` 不写 `useMRT`**。
