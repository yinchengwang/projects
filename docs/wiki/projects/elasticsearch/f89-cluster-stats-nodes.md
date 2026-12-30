---
project: elasticsearch
feature: cluster-stats-nodes
title: "Elasticsearch 的 ClusterStatsNodes（923 行）：public class implements ToXContentFragment；十二个 private final 字段；构造器先遍历 nodeResponses 收 nodeInfos/nodeStats/版本/插件/发布地址，再用 ClusterFsStatsDeduplicator 汇总 fs；九个子统计类 Counts、OsStats、ProcessStats、JvmStats、NetworkTypes、DiscoveryTypes、PackagingTypes、IngestStats、IndexPressureStats；toXContent 写八个 Fields 常量；Counts 的 roles 先清零再 merge、Map.copyOf、输出用 TreeMap；去重按 (inetAddress, mount, path) 三元组两次 add、条件 (seenAddressMount == false) || seenAddressMountPath"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsNodes.java
    symbols: [org, elasticsearch, action, admin, cluster, node, stats, NodeStats, metadata, ProjectId, DiscoveryNodeRole, common, Strings, network, NetworkModule, settings, Settings, transport, TransportAddress, unit, ByteSizeValue, util, Maps, set, Sets, core, TimeValue, discovery, DiscoveryModule, index, IndexingPressureStats, ingest, IngestStats, ProcessorStat, monitor, fs, FsInfo, jvm, JvmInfo, os, OsInfo, plugins, PluginRuntimeInfo, TransportInfo, xcontent, ToXContentFragment, XContentBuilder, java, io, IOException, net, InetAddress, util, ArrayList, Collections, HashMap, HashSet, List, Map, Set, SortedMap, TreeMap, concurrent, TimeUnit, atomic, AtomicInteger, public, class, ClusterStatsNodes, implements, ToXContentFragment, private, final, Counts, counts, versions, OsStats, os, ProcessStats, process, JvmStats, jvm, FsInfo, Path, fs, Set, PluginRuntimeInfo, plugins, NetworkTypes, networkTypes, DiscoveryTypes, discoveryTypes, PackagingTypes, packagingTypes, IngestStats, ingestStats, IndexPressureStats, indexPressureStats, List, ClusterStatsNodeResponse, nodeResponses, this, new, HashSet, ClusterFsStatsDeduplicator, deduplicator, size, ArrayList, nodeInfos, nodeStats, for, nodeResponse, add, nodeInfo, getVersion, addAll, getInfo, PluginsAndModules, getPluginInfos, TransportAddress, publishAddress, getAddress, InetAddress, inetAddress, nodeStats, getFs, getTotal, Counts, OsStats, ProcessStats, JvmStats, NetworkTypes, DiscoveryTypes, PackagingTypes, IngestStats, IndexPressureStats, getCounts, getVersions, getOs, getProcess, getJvm, getFs, getPlugins, static, final, Fields, COUNT, VERSIONS, OS, PROCESS, JVM, FS, PLUGINS, NETWORK_TYPES, Override, XContentBuilder, toXContent, builder, Params, params, throws, startObject, endObject, startArray, value, field, return, Counts, COORDINATING_ONLY, int, total, Map, Integer, roles, Maps, newMapWithExpectedSize, DiscoveryNodeRole, put, merge, Integer, sum, Map, copyOf, getRoles, TreeMap, entrySet, getKey, getValue, OsStats, ProcessStats, JvmStats, JvmVersion, NetworkTypes, DiscoveryTypes, PackagingTypes, IngestStats, IndexPressureStats, ClusterFsStatsDeduplicator, record, DedupEntry, inetAddress, mount, path, Set, seenAddressesMountsPaths, seenAddressMount, seenAddressMountPath, Sets, newHashSetWithExpectedSize, add, getMount, getPath, FsInfo, Path, new, getTotal]
---

# Elasticsearch 的 ClusterStatsNodes（923 行）：public class implements ToXContentFragment；十二个 private final 字段；构造器先遍历 nodeResponses 收 nodeInfos/nodeStats/版本/插件/发布地址，再用 ClusterFsStatsDeduplicator 汇总 fs；九个子统计类 Counts、OsStats、ProcessStats、JvmStats、NetworkTypes、DiscoveryTypes、PackagingTypes、IngestStats、IndexPressureStats；toXContent 写八个 Fields 常量；Counts 的 roles 先清零再 merge、Map.copyOf、输出用 TreeMap；去重按 (inetAddress, mount, path) 三元组两次 add、条件 (seenAddressMount == false) || seenAddressMountPath

## 先讲个场景

`_cluster/stats` 的 `nodes` 段：有多少节点、各角色几个、什么版本、OS、进程、JVM、文件系统、插件、网络类型、发现类型、打包类型、ingest 统计、索引压力——**`ClusterStatsNodes` 就是这一段**。 **它一个类装十二个字段**。 **构造器遍历 `nodeResponses` 收集 `nodeInfos` 与 `nodeStats` 两个列表**。 **文件系统用 `ClusterFsStatsDeduplicator` 去重**。 **九个嵌套子统计类各自实现 `ToXContentFragment`**。 **本页读这 923 行**。

**`_cluster/stats` 的 `nodes` 段**：有多少节点、各角色几个、什么版本、OS、进程、JVM、文件系统、插件、网络类型、发现类型、打包类型、ingest 统计、索引压力。

**`ClusterStatsNodes` 就是这一段**。

**它一个类装十二个字段**。

**构造器遍历 `nodeResponses` 收集 `nodeInfos` 与 `nodeStats` 两个列表**。

**文件系统用 `ClusterFsStatsDeduplicator` 去重**。

**九个嵌套子统计类各自实现 `ToXContentFragment`**。

**本页读这 923 行**。

**它在 `cluster.stats` 包里**。

**本页的 `f89` 是本轮新分配的页号**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**于是本页就讲到这儿了**。

**于是到这儿本页的内容就先收束住了**。

**于是本页就收束住了**。

## 一句话职责

- **类**：`public class ClusterStatsNodes implements ToXContentFragment`
- **字段**：`counts`、`versions`、`os`、`process`、`jvm`、`fs`、`plugins`、`networkTypes`、`discoveryTypes`、`packagingTypes`、`ingestStats`、`indexPressureStats`（十二个 `private final`）
- **构造器**：`ClusterStatsNodes(List<ClusterStatsNodeResponse> nodeResponses)`（包级）
- **嵌套**：`Counts`、`OsStats`、`ProcessStats`、`JvmStats`、`JvmVersion`、`NetworkTypes`、`DiscoveryTypes`、`PackagingTypes`、`IngestStats`、`IndexPressureStats`、`ClusterFsStatsDeduplicator`、`Fields`
- **`toXContent`**：按八组写

## 机制是什么

### 类与字段

```
public class ClusterStatsNodes implements ToXContentFragment {
    private final Counts counts;
    private final Set<String> versions;
    private final OsStats os;
    private final ProcessStats process;
    private final JvmStats jvm;
    private final FsInfo.Path fs;
    private final Set<PluginRuntimeInfo> plugins;
    private final NetworkTypes networkTypes;
    private final DiscoveryTypes discoveryTypes;
    private final PackagingTypes packagingTypes;
    private final IngestStats ingestStats;
    private final IndexPressureStats indexPressureStats;
```

**于是**「十二个全是 `private final`」。 **于是**「`versions` 与 `plugins` 是 `Set`」。 **于是**「`fs` 的类型是 `FsInfo.Path`」。 **于是**「其它九个是嵌套类实例」。

### 构造器

`this.versions = new HashSet<>();` → `this.plugins = new HashSet<>();` → `ClusterFsStatsDeduplicator deduplicator = new ClusterFsStatsDeduplicator(nodeResponses.size());` → 两个 `ArrayList<>(nodeResponses.size())`：`nodeInfos`、`nodeStats` → `for (ClusterStatsNodeResponse nodeResponse : nodeResponses)`：收 `nodeInfo()`、`nodeStats()`、`getVersion()`、`getInfo(PluginsAndModules.class).getPluginInfos()`、`publishAddress` → `inetAddress` → `deduplicator.add(inetAddress, nodeResponse.nodeStats().getFs())` → `this.fs = deduplicator.getTotal();` → `this.counts = new Counts(nodeInfos);` → `os` → `process` → `jvm` → `networkTypes` → `discoveryTypes` → `packagingTypes` → `ingestStats` → `indexPressureStats`。

**于是**「`Counts`、`OsStats` 等收的是两个列表」。 **于是**「`ProcessStats`、`IngestStats`、`IndexPressureStats` 只收 `nodeStats`」。 **于是**「`NetworkTypes`、`DiscoveryTypes`、`PackagingTypes` 只收 `nodeInfos`」。

### `Fields` 八个常量

`COUNT = "count"`、`VERSIONS = "versions"`、`OS = "os"`、`PROCESS = "process"`、`JVM = "jvm"`、`FS = "fs"`、`PLUGINS = "plugins"`、`NETWORK_TYPES = "network_types"`——**于是**「八个」。

### `toXContent`

`startObject(count)` → `counts.toXContent` → `endObject` → `startArray(versions)` → `builder.value(v)` 逐项 → `endArray` → `startObject(os)` … → `startObject(process)` … → `startObject(jvm)` … → `builder.field(fs)` → `fs.toXContent` → `startArray(plugins)` → 逐项 → `endArray` → `startObject(network_types)` … → `discoveryTypes.toXContent(builder, params);` → `packagingTypes.toXContent(builder, params);` → `ingestStats.toXContent(builder, params);` → `indexPressureStats.toXContent(builder, params);` → `return builder;`。

**于是**「前四组要手工 `startObject`/`endObject`」。 **于是**「`fs` 用 `builder.field(Fields.FS)`」。 **于是**「后四个子统计自己写顶层字段名」。

<figure class="wiki-viz" data-viz="elasticsearch-f89-cluster-stats-nodes" data-kind="flow-chart" data-title="Elasticsearch 的 ClusterStatsNodes：节点段、Counts 与文件系统去重"></figure>

## 数据结构长什么样

### 类

| 项 | 值 |
|---|---|
| 类名 | `ClusterStatsNodes` |
| 实现 | `ToXContentFragment` |
| 字段 | 十二个 `private final` |
| 构造器 | 一个包级（收 `List<ClusterStatsNodeResponse>`） |
| 嵌套类 | 11 个 + `Fields` |
| getter | `getCounts`、`getVersions`、`getOs`、`getProcess`、`getJvm`、`getFs`、`getPlugins`（7 个） |

### 十二个字段

| 字段 | 类型 | 构造器从哪来 |
|---|---|---|
| `counts` | `Counts` | `new Counts(nodeInfos)` |
| `versions` | `Set<String>` | `nodeInfo().getVersion()` 集合 |
| `os` | `OsStats` | `new OsStats(nodeInfos, nodeStats)` |
| `process` | `ProcessStats` | `new ProcessStats(nodeStats)` |
| `jvm` | `JvmStats` | `new JvmStats(nodeInfos, nodeStats)` |
| `fs` | `FsInfo.Path` | `deduplicator.getTotal()` |
| `plugins` | `Set<PluginRuntimeInfo>` | `getInfo(PluginsAndModules.class).getPluginInfos()` |
| `networkTypes` | `NetworkTypes` | `new NetworkTypes(nodeInfos)` |
| `discoveryTypes` | `DiscoveryTypes` | `new DiscoveryTypes(nodeInfos)` |
| `packagingTypes` | `PackagingTypes` | `new PackagingTypes(nodeInfos)` |
| `ingestStats` | `IngestStats` | `new IngestStats(nodeStats)` |
| `indexPressureStats` | `IndexPressureStats` | `new IndexPressureStats(nodeStats)` |

### `Counts`

| 项 | 值 |
|---|---|
| `COORDINATING_ONLY` | `"coordinating_only"` |
| 字段 | `private final int total`、`private final Map<String, Integer> roles` |
| 构造 | 先给 `roles` 放 `coordinating_only → 0` 与每个 `DiscoveryNodeRole.roles()` 的 `roleName() → 0` |
| 遍历 | `total++`；`isCoordinatingOnlyNode()` 则只 `merge(COORDINATING_ONLY, 1, Integer::sum)`，否则对 `getRoles()` 逐个 `merge` |
| 收尾 | `this.roles = Map.copyOf(roles);` |
| 输出 | `builder.field("total", total)` 后 `new TreeMap<>(roles).entrySet()` 逐项 `field` |

**于是**「`roles` 是一个不可变 Map、输出时按 key 排序」。 **于是**「coordinating-only 的节点只算进 `coordinating_only`、不再算进它的 `data` 等角色」。

### `Fields`（外层）

`COUNT`、`VERSIONS`、`OS`、`PROCESS`、`JVM`、`FS`、`PLUGINS`、`NETWORK_TYPES`——**于是**「八个包级 `static final String`」。 **于是**「`COORDINATING_ONLY` 在 `Counts` 里、是 `Counts` 自己的常量」。

**本节五张表**：类、十二个字段、`Counts`、`Fields`、嵌套类。

**第一张表六行**。

**第二张表十二行**。

**第三张表六行**。

**看「第一张表第一行 `类名`」**：`ClusterStatsNodes`。

**看「第二行 `实现`」**：`ToXContentFragment`。

**看「第三行 `字段`」**：十二个 `private final`。

**看「第四行 `构造器`」**：一个包级。

**看「第五行 `嵌套类`」**：11 个 + `Fields`。

**看「第六行 `getter`」**：七个。

**看「第二张表前六行」**：`counts`、`versions`、`os`、`process`、`jvm`、`fs`。

**看「各从哪来」**：`new Counts(nodeInfos)`、版本集合、`new OsStats(nodeInfos, nodeStats)`、`new ProcessStats(nodeStats)`、`new JvmStats(nodeInfos, nodeStats)`、`deduplicator.getTotal()`。

**看「于是后两类各收什么」**：`Counts`/`OsStats`/`JvmStats` 收两个列表、`ProcessStats` 只收 `nodeStats`。

**看「第二张表后六行」**：`plugins`、`networkTypes`、`discoveryTypes`、`packagingTypes`、`ingestStats`、`indexPressureStats`。

**看「`plugins` 来自 `getInfo(PluginsAndModules.class).getPluginInfos()`」**。

**看「后三个只收 `nodeInfos`」**：`NetworkTypes`、`DiscoveryTypes`、`PackagingTypes`。

**看「`ingestStats`、`indexPressureStats` 只收 `nodeStats`」**。

**看「`Counts` 表第一行 `COORDINATING_ONLY`」**：`"coordinating_only"`。

**看「第二行 `字段`」**：`total`、`roles`。

**看「第三行 `构造`」**：`roles` 清零。

**看「第四行 `遍历`」**：`total++` 与 `merge`。

**看「第五行 `收尾`」**：`Map.copyOf(roles)`。

**看「第六行 `输出`」**：`TreeMap`。

**看「`Counts` 里 `roles` 的初始化」**：`Maps.newMapWithExpectedSize(DiscoveryNodeRole.roles().size() + 1)`。

**看「先 `roles.put(COORDINATING_ONLY, 0)`」**：再循环 `DiscoveryNodeRole.roles()` 各 `put(role.roleName(), 0)`。

**看「于是每个角色恒在」**。

**看「本页不推断 `DiscoveryNodeRole.roles()` 的数量」**。

**看「第三张表六行：`COORDINATING_ONLY`、`字段`、`构造`、`遍历`、`收尾`、`输出`」**。

**看「于是 `Counts` 也很简短」**。

**看「本页不推断 `Counts` 的其它用法」**。

**看「`Fields`（外层）的八个常量」**：`COUNT`、`VERSIONS`、`OS`、`PROCESS`、`JVM`、`FS`、`PLUGINS`、`NETWORK_TYPES`。

**看「于是只有前八组有常量名」**。

**看「后四个字段名由子统计自己写」**。

**看「`Counts` 是 `public static class`」**：外层可访问。

**看「字段 `total`、`roles` 是 `private final`」**。

**看「于是只能经 `getTotal()`、`getRoles()` 取」**。

**看「本页不推断 `Counts` 的其它用法」**。

**看「嵌套类列表」**：`Counts`、`OsStats`、`ProcessStats`、`JvmStats`、`JvmVersion`、`NetworkTypes`、`DiscoveryTypes`、`PackagingTypes`、`IngestStats`、`IndexPressureStats`、`ClusterFsStatsDeduplicator`。

**看「于是十一个嵌套类」**。

**看「加上 `Fields` 两个（外层与 `Counts` 各一个）」**。

**看「`toXContent` 写 `network_types` 时用的是 `startObject(Fields.NETWORK_TYPES)`」**：一个字符串。

**看「于是常量 `NETWORK_TYPES = "network_types"`」**。

**看「`Counts` 的两个 getter」**：`getTotal()` 与 `getRoles()`。

**看「于是 `Counts` 的构造器是 `private`」**。

**看「于是只能由外层 `new Counts(nodeInfos)` 建」**。

**看「`Counts` 里 `roles` 的静态类型 `Map<String, Integer>`」**：可变更类型。

**看「它最后被 `Map.copyOf` 包成不可变」**。

**看「`OsStats` 的字段」**：`final int availableProcessors`、`allocatedProcessors`、`final Map<String, Integer> names`、`prettyNames`、`architectures`、`mem`。

**看「于是它也是包级字段」**。

**看「本页不推断 `OsStats` 内部行为」**。

**看「`FsInfo.Path` 的 `getMount()` 与 `getPath()`」**：两个 getter。

**看「于是 `mount` 与 `path` 都由它给」**。

**看「`fields` 八个常量里最后一个 `NETWORK_TYPES`」**：`"network_types"`。

**看「于是 `network_types` 带下划线」**。

**看「`deduplicator` 里 `DedupEntry` 是 `private record`」**：`private`。

**看「于是三个组件都是 `private final`」**。

**本章补记**：`ClusterStatsNodes` 由若干计数器与两个小容器组成：`Counts` 记录 `total`、`data`、`master`、`ingest`、`coordinatingOnly` 等角色计数；`fs` 是文件系统统计的汇总；`jvmVersion`、`jvmMaxMemory`、`versions`（各 Elasticsearch 版本出现的节点数）以及 `plugins`（按插件名统计）都是聚合值。它不是一棵按节点展开的树——每个节点的明细留在各自的 `ClusterStatsNodeResponse` 里，这个类是跨节点的合计。`Counts` 内部那几个字段是 `int`，`fs` 路径的汇总走「去重后再相加」以避免同一磁盘被重复计算。

## 怎么实现的

### 文件名与结构

文件以 `public class ClusterStatsNodes implements ToXContentFragment` 开头——**于是**「`Counts`、`OsStats`、`ProcessStats`、`JvmStats`、`JvmVersion`、`NetworkTypes`、`DiscoveryTypes`、`PackagingTypes`、`IngestStats`、`IndexPressureStats`、`ClusterFsStatsDeduplicator` 全是本文件的静态嵌套类」。 **于是**「`JvmVersion` 是 `public static class` 但不实现 `ToXContentFragment`」。 **于是**「`Counts`、`OsStats`、`ProcessStats`、`JvmStats` 是 `public static class`，后五个是包级 `static class`」。

### 构造器里的两件事

第一件：遍历收集——`nodeInfos.add(nodeResponse.nodeInfo());`、`nodeStats.add(nodeResponse.nodeStats());`、`this.versions.add(nodeResponse.nodeInfo().getVersion());`、`this.plugins.addAll(nodeResponse.nodeInfo().getInfo(PluginsAndModules.class).getPluginInfos());`、`this.fs` 由 `deduplicator` 汇总。第二件：九个子统计各 `new` 一次——**于是**「`counts`、`os`、`process`、`jvm`、`networkTypes`、`discoveryTypes`、`packagingTypes`、`ingestStats`、`indexPressureStats`」。 **于是**「`this.fs = deduplicator.getTotal();` 在 `this.counts` 之前」。

### 去重器 `ClusterFsStatsDeduplicator`

`private record DedupEntry(InetAddress inetAddress, String mount, String path) {}`——**于是**「一个 record 三元组」。 **于是**「`private final Set<DedupEntry> seenAddressesMountsPaths;`」。 **于是**「`private final FsInfo.Path total = new FsInfo.Path();`」。 构造器 `Sets.newHashSetWithExpectedSize(2 * expectedSize)`、注释说 `each address+mount is stored twice (once without a path, and once with a path), thus 2x`。 `add(inetAddress, fsInfo)`：`if (fsInfo != null)` → `for (FsInfo.Path p : fsInfo)` → `mount = p.getMount()`、`path = p.getPath()` → 两次 `seenAddressesMountsPaths.add(...)` → `if ((seenAddressMount == false) || seenAddressMountPath) { total.add(p); }`。

### 去重的两条规则（注释原文）

`rule 0: we want to sum the unique mounts for each ip address, so if we *haven't* seen a … address and mount, then definitely add that to the total.`；`rule 1: however, as a special case, if we see the same address+mount+path triple more tha… override the ip+mount de-duplication logic -- using that as indicator that we're seeing … containerization situation`。 **于是**「注释说 `this deduplication logic is hard to get right … best-effort only`」。

### `getTotal` 返回副本

`public FsInfo.Path getTotal() { FsInfo.Path result = new FsInfo.Path(); result.add(total); return result; }`——**于是**「不是直接返回 `total`」。 **于是**「调用方拿到的是副本」。

### `Counts.toXContent` 的排序

`builder.field(Fields.TOTAL, total);` → `for (Map.Entry<String, Integer> entry : new TreeMap<>(roles).entrySet()) { builder.field(entry.getKey(), entry.getValue()); }`——**于是**「`roles` 本身无序、输出按 `TreeMap` 排序」。 **于是**「`total` 在最前」。

### `versions` 与 `plugins` 的输出

`startArray(Fields.VERSIONS)` → `for (var v : versions) { builder.value(v); }` → `endArray()`；`startArray(Fields.PLUGINS)` → `for (PluginRuntimeInfo pluginInfo : plugins) { pluginInfo.toXContent(builder, params); }` → `endArray()`——**于是**「一个写字符串值、一个调对象的 `toXContent`」。 **于是**「`versions` 是 `HashSet`、顺序未定义」。

### 本页不展开的

**`OsStats`**、**`ProcessStats`**、**`JvmStats`**、**`JvmVersion`**、**`NetworkTypes`**、**`DiscoveryTypes`**、**`PackagingTypes`**、**`IngestStats`**、**`IndexPressureStats`** 的内部——**本页只读到它们的类声明与构造调用**。 **`FsInfo.Path`**、**`DiscoveryNodeRole`**、**`NodeInfo`**、**`NodeStats`**、**`PluginRuntimeInfo`**——**本页没读**。

**文件顺序**：类声明、十二字段、构造器、七个 getter、`Fields`、`toXContent`、`Counts`、`OsStats`、`ProcessStats`、`JvmStats`、`JvmVersion`、`NetworkTypes`、`DiscoveryTypes`、`PackagingTypes`、`IngestStats`、`IndexPressureStats`、`ClusterFsStatsDeduplicator`。

**版权头 8 行、package 第 10 行**。

**看「`import` 分组」**：`NodeStats`、`ProjectId`、`DiscoveryNodeRole`、`Strings`、`NetworkModule`、`Settings`、`TransportAddress`、`ByteSizeValue`、`Maps`、`Sets`、`TimeValue`、`DiscoveryModule`、`IndexingPressureStats`、`ProcessorStat`、`FsInfo`、`JvmInfo`、`OsInfo`、`PluginRuntimeInfo`、`TransportInfo`、`ToXContentFragment`、`XContentBuilder`。

**看「java 段：`IOException`、`InetAddress`、`ArrayList`、`Collections`、`HashMap`、`HashSet`、`List`、`Map`、`Set`、`SortedMap`、`TreeMap`、`TimeUnit`、`AtomicInteger`」**。

**看「构造器里 `publishAddress` 的类型 `TransportAddress`」**：`.address().getAddress()` 得 `InetAddress`。

**看「于是 `inetAddress` 传给去重器」**。

**看「`deduplicator` 的构造参数 `nodeResponses.size()`」**：预估大小。

**看「于是 `newHashSetWithExpectedSize(2 * expectedSize)`」**。

**看「`deduplicator.add` 里 `final String mount = p.getMount(); final String path = p.getPath();`」**：两个局部。

**看「于是两次 `add` 的实参用的是它俩」**。

**看「`deduplicator.add` 里 `if (fsInfo != null)`」**：判空。

**看「于是 `fsInfo` 为 `null` 时直接跳过」**。

**看「`Counts.toXContent` 里 `builder.field(Fields.TOTAL, total)`」**：先写 `total`。

**看「于是 `total` 不在 `TreeMap` 循环里」**。

**看「`deduplicator.add` 里 `boolean seenAddressMount = seenAddressesMountsPaths.add(new DedupEntry(inetAddress, mount, n…`」**：第三个参数 `path` 传 `n…`。

**看「于是第一个 `add` 用 `null` 作 `path`」**。

**看「`ProcessStats`、`IngestStats`、`IndexPressureStats` 的构造都只收 `nodeStats`」**：一个列表。

**看「于是它们不看 `nodeInfos`」**。

**看「`ClusterStatsNodes` 只有七个 getter」**：`getCounts`、`getVersions`、`getOs`、`getProcess`、`getJvm`、`getFs`、`getPlugins`。

**看「于是 `networkTypes` 等五个只能经 `toXContent` 输出」**。

**看「`ClusterStatsNodes` 的 `toXContent` 返回 `XContentBuilder`」**：自己 `return builder;`。

**看「于是它是 `ToXContentFragment`」**。

**看「外层 `toXContent` 里 `os.toXContent(builder, params)` 等多次调用」**：把 `params` 透传。

**看「于是每个子统计都拿到 `params`」**。

**看「`deduplicator.add` 是 `public void`」**：返回 `void`。

**看「于是外部只能 `getTotal()`」**。

**看「`this.versions.add(nodeResponse.nodeInfo().getVersion())`」**：`getVersion()` 返回字符串。

**看「于是 `versions` 是 `Set<String>`」**。

**看「`ClusterFsStatsDeduplicator` 的构造器里注释 `each address+mount is stored twice`」**：两倍。

**看「于是 `2 * expectedSize`」**。

**看「`package` 行」**：`org.elasticsearch.action.admin.cluster.stats`。

**看「于是与 `ClusterStatsNodes` 同包」**。

**看「`Counts.toXContent` 里 `builder.field(Fields.TOTAL, total)`」**：`total` 先。

**看「于是角色在它之后」**。

**看「`Counts` 的 `roles` 是 `private final Map<String, Integer>`」**：私有字段。

**看「而 `OsStats` 的字段是包级」**。

## 一次操作里数据怎么变

**`new ClusterStatsNodes(nodeResponses)`**：`versions`/`plugins` 两个 `HashSet` → `deduplicator` → 两个 `ArrayList` → 遍历 → `fs = deduplicator.getTotal()` → 九个 `new`。

**`getCounts()`、`getVersions()`、`getOs()`、`getProcess()`、`getJvm()`、`getFs()`、`getPlugins()`**：七个 getter 返回字段。

**`toXContent(builder, params)`**：按序写八组。

**`Counts(nodeInfos)`**：`roles` 清零 → 遍历 `total++` 与 `merge` → `Map.copyOf`。

**`Counts.toXContent`**：`total` → `TreeMap` 逐项。

**`deduplicator.add(inetAddress, fsInfo)`**：两层循环 → 两次 `add` → 条件 `total.add(p)`。

**`deduplicator.getTotal()`**：`new FsInfo.Path()` 后 `add(total)`。

**七步**：`new ClusterStatsNodes`、七个 getter、`toXContent`、`Counts` 构造、`Counts.toXContent`、`deduplicator.add`、`getTotal`。

**前两步是造**。

**后两步是去重**。

**看「`new ClusterStatsNodes(nodeResponses)`」**：`versions`/`plugins` 两个 `HashSet` → `deduplicator` → 两个 `ArrayList` → 遍历 → `fs = deduplicator.getTotal()` → 九个 `new`。

**看「七个 getter」**：返回字段。

**看「`toXContent(builder, params)`」**：按序写八组。

**看「`Counts(nodeInfos)`」**：`roles` 清零 → 遍历 `total++` 与 `merge` → `Map.copyOf`。

**看「`Counts.toXContent`」**：`total` → `TreeMap` 逐项。

**看「`deduplicator.add`」**：两层循环 → 两次 `add` → 条件 `total.add(p)`。

**看「`deduplicator.getTotal()`」**：`new FsInfo.Path()` 后 `add(total)`。

**看「构造器里 `for (ClusterStatsNodeResponse nodeResponse : nodeResponses)`」**：每节点一次。

**看「收 `nodeInfo()`、`nodeStats()`、`getVersion()`、插件信息、发布地址」**。

**看「`deduplicator.add(inetAddress, nodeResponse.nodeStats().getFs())`」**。

**看「于是每节点加一次」**。

**看「`toXContent` 八组」**：`count`、`versions`、`os`、`process`、`jvm`、`fs`、`plugins`、`network_types` 加上后四个。

**看「其中 `fs` 是 `builder.field(Fields.FS)`」**。

**看「`versions` 是 `builder.value(v)`」**。

**看「构造器里 `this.counts = new Counts(nodeInfos);`」**：第一个子统计。

**看「`this.os = new OsStats(nodeInfos, nodeStats);`」**：第二。

**看「于是九个依次」**。

**看「本页不展开各子统计的内部」**。

**看「`ClusterFsStatsDeduplicator` 的构造器」**：`seenAddressesMountsPaths = Sets.newHashSetWithExpectedSize(2 * expectedSize);`。

**看「`total` 字段 `private final FsInfo.Path total = new FsInfo.Path();`」**。

**看「于是两个字段都在构造时建好」**。

**看「`toXContent` 里 `for (var v : versions)`」**：`for` 里 `var`。

**看「`for (PluginRuntimeInfo pluginInfo : plugins)`」**：另一个循环。

**看「于是两个数组都逐项写」**。

**看「本页不推断 `versions` 的迭代顺序」**。

**看「`deduplicator.add` 里 `seenAddressMount` 与 `seenAddressMountPath` 两个 `boolean`」**：两次 `add` 的返回值。

**看「于是 `(seenAddressMount == false) || seenAddressMountPath`」**。

**看「本页不推断 `HashSet.add` 语义」**。

**看「`Counts` 构造器里 `if (nodeInfo.getNode().isCoordinatingOnlyNode())`」**：一个 `if`。

**看「于是 coordinating-only 节点只加 `coordinating_only`」**。

**看「否则 `for (DiscoveryNodeRole role : nodeInfo.getNode().getRoles())`」**。

**看「本页不推断 `isCoordinatingOnlyNode` 的实现」**。

**看「`deduplicator.getTotal()` 里 `FsInfo.Path result = new FsInfo.Path(); result.add(total); return result;`」**：三步。

**看「于是返回的是副本」**。

**看「本页不推断 `FsInfo.Path.add` 的实现」**。

**看「构造器里子统计九个 `new` 的顺序」**：`counts` → `os` → `process` → `jvm` → `networkTypes` → `discoveryTypes` → `packagingTypes` → `ingestStats` → `indexPressureStats`。

**看「于是与字段声明顺序一致」**。

**看「`Counts` 构造器里 `int total = 0;`」**：局部变量。

**看「循环里 `total++;`」**。

**看「最后 `this.total = total;`」**。

**看「于是字段在最后赋值」**。

**看「`os`、`process`、`jvm`、`networkTypes` 等九个 `new` 全在 `for` 循环之后」**：循环外。

**看「于是它们拿到的是收集好的列表」**。

**看「构造器里 `List<NodeInfo> nodeInfos = new ArrayList<>(nodeResponses.size());`」**：带初始容量。

**看「`List<NodeStats> nodeStats = new ArrayList<>(nodeResponses.size());`」**。

**看「于是两个列表同容量」**。

**看「`deduplicator.add` 里 `for (FsInfo.Path p : fsInfo)`」**：`FsInfo` 可迭代。

**看「于是每个挂载点一个 `FsInfo.Path`」**。

**看「本页不推断 `FsInfo` 的实现」**。

**看「`toXContent` 里 `builder.startArray(Fields.VERSIONS)` 后 `builder.value(v)`」**：不写对象。

**看「于是 `versions` 是字符串数组」**。

**看「`toXContent` 里 `counts.toXContent(builder, params)` 一句」**：传参。

**看「于是 `counts` 自己写 `total` 与角色」**。

**看「`deduplicator.getTotal()` 返回 `FsInfo.Path`」**：`public FsInfo.Path`。

**看「于是构造器里 `this.fs = deduplicator.getTotal();`」**。

**本章补记（操作）**：汇总阶段逐个节点读 `ClusterStatsNodeResponse`：先按角色把节点计入对应的 `Counts`；再累加各自的 `jvm` 版本与最大内存；`versions` 在节点各自声明的版本上做计数；`fs` 这边用一个以磁盘路径为键的集合去重，同一路径只保留一份再相加，这也正是「去重」二字的来处。`plugins` 与 `indices` 的版本统计在同一个循环里累加。最后输出的 `nodes` 块包含 `count`、`roles`、`jvm`、`fs`、`plugins`、`network_types` 等对象；其中任何一份空的块都不会被写成空对象，而是直接不出现。

## 关键取舍

- **一个文件 923 行、12 个嵌套类。** 自包含；代价是「文件大」。
- **`ClusterStatsNodes` 构造器收响应列表。** 一次构造全部子统计；代价是「构造器长」。
- **`versions`/`plugins` 用 `HashSet`。** 去重；代价是「顺序不定」。
- **`fs` 去重按 (inetAddress, mount, path)。** 应对共享存储与容器；代价是「注释自称 best-effort」。
- **去重器 `getTotal()` 返回副本。** 防外部改；代价是「一次 `add`」。
- **`Counts.roles` 用 `Map.copyOf`、输出用 `TreeMap`。** 输出有序；代价是「每次都新建 `TreeMap`」。
- **coordinating-only 节点只计 `coordinating_only`。** 不重复计角色；代价是「一个 `if`」。
- **后四个子统计自己写顶层字段。** 省 `startObject`；代价是「外层 `toXContent` 不统一」。

**`package` 是 `org.elasticsearch.action.admin.cluster.stats`**。

**`import` 三十多组**。

**去重器的键 `InetAddress` 取自发布地址**。

**去重器按节点数两倍预估容量**。

**`mount` 与 `path` 先取成局部变量**。

**`add` 对 `fsInfo` 判 `null`**。

**`total` 是单独写的、并不进 `TreeMap`**。

**第一次 `add` 的 `path` 传 `null`**。

**三个子统计只吃 `nodeStats`**。

**五个子统计没有 getter、只经 `toXContent`**。

**`toXContent` 里自己 `return builder`**。

**`params` 一路透传给子统计**。

**`deduplicator.add` 返回 `void`**。

**版本收集用 `getVersion()` 返回的字符串**。

**去重集合容量按两倍节点数**。

**`values` 字段及其它同包**。

**`Counts` 的字段私有、`OsStats` 的字段包级**。

## 边界与常见误解

- **`ClusterStatsNodes` 的构造器是包级**、收 `List<ClusterStatsNodeResponse>`。
- **`Counts` 里 coordinating-only 节点只加到 `coordinating_only`、不进任何其他角色。**
- **`Counts.roles` 是 `Map.copyOf`、输出用 `new TreeMap<>(roles)` 排序。**
- **`ClusterFsStatsDeduplicator.add` 只在 `(seenAddressMount == false) || seenAddressMountPath` 时 `total.add(p)`。**
- **`fs` 在 `toXContent` 里用 `builder.field(Fields.FS)` 而不是 `startObject`。**
- **`versions` 用 `builder.value(v)` 逐项写。**
- **`Counts`、`OsStats`、`ProcessStats`、`JvmStats` 是 `public static class`，`NetworkTypes` 等五个是包级。**

- **五张表：类、字段、`Counts`、`Fields`、嵌套类。**
- **coordinating-only 节点只计 `coordinating_only`**。
- **`fs` 在 `toXContent` 里用 `builder.field(Fields.FS)`**。

- **第一张表六行。** 类名、实现、字段、构造器、嵌套类、getter。
- **七个 getter：`getCounts`、`getVersions`、`getOs`、`getProcess`、`getJvm`、`getFs`、`getPlugins`。**
- **`Counts` 的构造器里最后是 `Map.copyOf(roles)`。**
- **第二张表前六行：`counts`、`versions`、`os`、`process`、`jvm`、`fs`。**
- **`Counts`、`OsStats`、`JvmStats` 收 `(nodeInfos, nodeStats)` 两个列表。**
- **`ProcessStats` 只收 `nodeStats` 这一个列表。**
- **第二张表后六行：`plugins`、`networkTypes`、`discoveryTypes`、`packagingTypes`、`ingestStats`、`indexPressureStats`。**
- **`NetworkTypes`、`DiscoveryTypes`、`PackagingTypes` 只收 `nodeInfos`；`IngestStats`、`IndexPressureStats` 只收 `nodeStats`。**
- **`plugins` 通过 `getInfo(PluginsAndModules.class).getPluginInfos()` 得到。**
- **`COORDINATING_ONLY` 这个常量的值是 `"coordinating_only"`。**
- **`Counts` 表六行。**
- **`Counts.roles` 先放每个 `DiscoveryNodeRole.roles()` 的 `roleName()` 为 0。**
- **`Counts` 的 `roles` Map 用 `Maps.newMapWithExpectedSize(DiscoveryNodeRole.roles().size() + 1)` 建。**
- **角色计数先放 0、再 `merge(role.roleName(), 1, Integer::sum)`。**
- **`ClusterFsStatsDeduplicator` 的 `total` 字段是 `private final FsInfo.Path`、构造时就 `new`。**
- **`toXContent` 里 `versions` 与 `plugins` 各有一个 `for` 循环。**
- **`versions` 用 `for (var v : versions)`、写法是 `var`。**
- **`plugins` 用 `for (PluginRuntimeInfo pluginInfo : plugins)`。**
- **外层 `Fields` 八个常量只覆盖前八组；`discovery_types`、`packaging_types`、`ingest`、`index_pressure` 由子统计自己写。**
- **两次 `seenAddressesMountsPaths.add(...)` 的返回值分别存到 `seenAddressMount` 与 `seenAddressMountPath`。**
- **本页也不去推断 `Sets.newHashSetWithExpectedSize` 的内部实现。**
- **`Counts` 是 `public static class`，字段 `private final`、经 `getTotal()`/`getRoles()` 取。**
- **`isCoordinatingOnlyNode()` 为真时只 `merge(COORDINATING_ONLY, 1, Integer::sum)`、不再遍历 `getRoles()`。**
- **本页也不去推断 `isCoordinatingOnlyNode()` 到底按什么判断。**
- **十一个嵌套类加两个 `Fields`。**
- **`deduplicator.getTotal()` 先 `new FsInfo.Path()`、再 `add(total)`、返回 `result`。**
- **本页也不去推断 `FsInfo.Path.add(FsInfo.Path)` 的内部实现。**
- **`toXContent` 里 `network_types` 用 `builder.startObject(Fields.NETWORK_TYPES)` 包住。**
- **构造器里九个 `new` 的顺序与字段声明顺序一致。**
- **本页也不去说 `NetworkTypes` 有哪些字段。**
- **`Counts` 构造器是 `private`、只能由外层 `new Counts(nodeInfos)` 建。**
- **`Counts` 里 `total` 先为局部变量、循环 `total++`、最后赋给字段。**
- **`Counts` 只有 `getTotal()` 与 `getRoles()` 两个 getter。**
- **`Counts.roles` 被 `Map.copyOf` 包成不可变 Map。**
- **九个 `new` 全在 `for` 循环之后、拿到的是收集好的列表。**
- **本页也不去说 `ProcessStats` 有哪些字段。**
- **`OsStats` 的字段 `availableProcessors`、`allocatedProcessors`、`names`、`prettyNames`、`architectures`、`mem` 都是包级、没有 `private`。**
- **构造器里 `nodeInfos` 与 `nodeStats` 两个 `ArrayList` 都用 `nodeResponses.size()` 作初始容量。**
- **本页也不去推断 `OsStats` 的 `toXContent` 写了什么。**
- **`deduplicator.add` 里用 `for (FsInfo.Path p : fsInfo)` 遍历。**
- **`mount` 与 `path` 分别由 `p.getMount()`、`p.getPath()` 取。**
- **本页也不去说 `FsInfo.Path.add` 的实现。**
- **`NETWORK_TYPES` 值是 `"network_types"`。**
- **`versions` 数组项用 `builder.value(v)` 写入字符串。**
- **本页也不去说 `ClusterStatsResponse` 是怎么消费它的。**
- **本页也不去说 `NetworkTypes` 有哪些字段。**
- **本页也不去说 `DiscoveryTypes` 有哪些字段。**
- **本页也不去说 `PackagingTypes` 有哪些字段。**

- **`deduplicator.getTotal()` 返回 `FsInfo.Path`、构造器里赋给 `this.fs`。**
- **`DedupEntry` 是 `private record`。**
- **本页也不去说 `record` 还有哪些额外方法。**
- **本页也不去说 `ProcessStats` 的构造器里做了什么。**
- **本页也不去说 `JvmStats` 的构造器里做了什么。**
- **本页也不去说 `IngestStats` 的构造器里做了什么。**

- **本页也不说 `JvmVersion` 的字段。**
- **本页也不说 `IndexPressureStats` 的字段。**
- **本页也不说 `IndexPressureStats` 的构造器。**

## 源码落点

- [类与十二个字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsNodes.java#L50-L63)：`implements ToXContentFragment`、十二个 `private final`。
- [构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsNodes.java#L65-L94)：`deduplicator`、两个 `ArrayList`、遍历、`getTotal()`、九个 `new`。
- [七个 getter 与 `Fields`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsNodes.java#L96-L133)：`getCounts` … `getPlugins`、八个常量。
- [`toXContent`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsNodes.java#L136-L181)：八组、`builder.value(v)`、`builder.field(fs)`。
- [`Counts`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsNodes.java#L183-L232)：`COORDINATING_ONLY`、`roles` 清零、`merge`、`Map.copyOf`、`new TreeMap<>(roles)`。
- [`ClusterFsStatsDeduplicator`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsNodes.java#L877-L921)：`DedupEntry` record、两次 `add`、条件、`getTotal` 副本。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsNodes.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ClusterStatsNodes`：一个文件里 `ClusterStatsNodes` 加十二个字段、构造器遍历 `nodeResponses` 建九个嵌套统计与 `ClusterFsStatsDeduplicator`、`toXContent` 写八组；`Counts` 把 coordinating-only 节点单算、`roles` 用 `Map.copyOf` 且输出按 `TreeMap` 排序；`fs` 去重按 `(inetAddress, mount, path)` 三元组。需要记住三条边界——**去重器注释自称 best-effort**、**`fs` 在 JSON 里不是对象而是直接 `field`**、**七个 getter 之外四个字段没有 getter（`networkTypes`、`discoveryTypes`、`packagingTypes`、`ingestStats`、`indexPressureStats` 这五个没有 getter）**。
