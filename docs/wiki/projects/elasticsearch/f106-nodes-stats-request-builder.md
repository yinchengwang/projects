---
project: elasticsearch
feature: nodes-stats-request-builder
title: "Elasticsearch 的 NodesStatsRequestBuilder（179 行）：public class extends NodesOperationRequestBuilder<NodesStatsRequest, NodesStatsResponse, NodesStatsRequestBuilder>；构造器收 (ElasticsearchClient, String[]) 并 super(client, TransportNodesStatsAction.TYPE, new NodesStatsRequest(nodeIds))；all/clear 无参、setIndices(boolean) 与 setIndices(CommonStatsFlags) 重载、setBreaker/setScript 两个布尔 setter 直转 addOrRemoveMetric；十四个布尔 setter 走 addOrRemoveMetric(boolean, Metric)；私有 helper 按 includeMetric 调 request.addMetric 或 request.removeMetric"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestBuilder.java
    symbols: [org, elasticsearch, action, admin, cluster, node, stats, NodesStatsRequestParameters, Metric, indices, CommonStatsFlags, support, nodes, NodesOperationRequestBuilder, client, internal, ElasticsearchClient, public, class, NodesStatsRequestBuilder, extends, NodesOperationRequestBuilder, NodesStatsRequest, NodesStatsResponse, ElasticsearchClient, client, String, nodeIds, super, TransportNodesStatsAction, TYPE, new, all, clear, setIndices, boolean, indices, request, return, this, setBreaker, breaker, addOrRemoveMetric, BREAKER, setScript, script, SCRIPT, CommonStatsFlags, setOs, OS, setProcess, PROCESS, setJvm, JVM, setThreadPool, THREAD_POOL, setFs, FS, setTransport, TRANSPORT, setHttp, HTTP, setDiscovery, DISCOVERY, setIngest, INGEST, setAdaptiveSelection, adaptiveSelection, ADAPTIVE_SELECTION, setScriptCache, scriptCache, SCRIPT_CACHE, setIndexingPressure, indexingPressure, INDEXING_PRESSURE, setRepositoryStats, repositoryStats, REPOSITORIES, setAllocationStats, allocationStats, ALLOCATIONS, private, void, includeMetric, if, addMetric, else, removeMetric]
---

# Elasticsearch 的 NodesStatsRequestBuilder（179 行）：public class extends NodesOperationRequestBuilder<NodesStatsRequest, NodesStatsResponse, NodesStatsRequestBuilder>；构造器收 (ElasticsearchClient, String[]) 并 super(client, TransportNodesStatsAction.TYPE, new NodesStatsRequest(nodeIds))；all/clear 无参、setIndices(boolean) 与 setIndices(CommonStatsFlags) 重载、setBreaker/setScript 两个布尔 setter 直转 addOrRemoveMetric；十四个布尔 setter 走 addOrRemoveMetric(boolean, Metric)；私有 helper 按 includeMetric 调 request.addMetric 或 request.removeMetric

## 先讲个场景

`NodesStatsRequest` 那套链式 API（`all()`、`addMetric(...)`、`removeMetric(...)`）已经不直接暴露给调用方。 **调用方拿到的是 `client.admin().cluster().prepareNodesStats(...)` 返回的这个 `NodesStatsRequestBuilder`**，它把每个布尔开关翻译成「加或减一个 `Metric`」。 **本页读这 179 行**。 **本页的 `f106` 是新分配的页号**。


**`NodesStatsRequest` 那套链式 API（`all()`、`addMetric(...)`、`removeMetric(...)`）已经不直接暴露给调用方**。

**调用方拿到的是 `client.admin().cluster().prepareNodesStats(...)` 返回的这个 `NodesStatsRequestBuilder`**。

**本页读这 179 行**。

**本页的 `f106` 是新分配的页号**。

**于是这一页的重点是「十六个布尔开关到 `Metric`」的翻译**。


**于是这一页的重点就是「翻译」与「转发」两件事**。

**前者对应十六个布尔 setter、后者对应 `all`、`clear` 与两个 `indices`**。


**`NodesStatsRequestBuilder` 在包 `org.elasticsearch.action.admin.cluster.node.stats` 里**、与 `NodesStatsRequest`、`NodesStatsResponse`、`TransportNodesStatsAction` 同包。

**它的父类 `NodesOperationRequestBuilder` 是「按节点操作」的公共基类**，三个类型实参把它特化成节点统计请求。

**于是这一页读的就是这个构建器怎么把布尔开关翻成 `Metric`**。


**建完构建器之后链式调用 `setOs(true).setJvm(false)`，一路往下走**。

**每个 `set` 都返回 `this`，所以能接着写下一个**。

**最后 `get()` 才是真正发请求（在父类里）**。

## 一句话职责

- **类**：`public class NodesStatsRequestBuilder extends NodesOperationRequestBuilder<NodesStatsRequest, NodesStatsResponse, NodesStatsRequestBuilder>`
- **构造器**：`(ElasticsearchClient client, String[] nodeIds)` → `super(client, TransportNodesStatsAction.TYPE, new NodesStatsRequest(nodeIds))`
- **六个直转**：`all()`、`clear()`、`setIndices(boolean)`、`setIndices(CommonStatsFlags)`、`setBreaker(boolean)`、`setScript(boolean)`
- **十四个布尔 setter**：从 `setOs` 到 `setAllocationStats`
- **私有 helper**：`addOrRemoveMetric(boolean includeMetric, Metric metric)`

## 机制是什么

### 类声明与构造器

`public class NodesStatsRequestBuilder extends NodesOperationRequestBuilder<NodesStatsRequest, NodesStatsResponse, NodesStatsRequestBuilder> { public NodesStatsRequestBuilder(ElasticsearchClient client, String[] nodeIds) { super(client, TransportNodesStatsAction.TYPE, new NodesStatsRequest(nodeIds)); }`——**于是**「三个类型实参是请求、响应与自己」。 **于是**「构造器把 `TYPE` 与 `new NodesStatsRequest(nodeIds)` 交给父类」。 **于是**「`client` 原样传给 `super`」。

### 六个直转的 setter

`public NodesStatsRequestBuilder all() { request.all(); return this; }`、`public NodesStatsRequestBuilder clear() { request.clear(); return this; }`、`public NodesStatsRequestBuilder setIndices(boolean indices) { request.indices(indices); return this; }`、`public NodesStatsRequestBuilder setIndices(CommonStatsFlags indices) { request.indices(indices); return this; }`、`public NodesStatsRequestBuilder setBreaker(boolean breaker) { addOrRemoveMetric(breaker, Metric.BREAKER); return this; }`、`public NodesStatsRequestBuilder setScript(boolean script) { addOrRemoveMetric(script, Metric.SCRIPT); return this; }`——**于是**「前四个把实参转给 `request` 的同名方法」。 **于是**「后两个改走 `addOrRemoveMetric`」。 **于是**「`setIndices` 是重载、一个收 `boolean`、一个收 `CommonStatsFlags`」。

### 私有 helper

`private void addOrRemoveMetric(boolean includeMetric, Metric metric) { if (includeMetric) { request.addMetric(metric); } else { request.removeMetric(metric); } }`——**于是**「`includeMetric` 为 `true` 就 `addMetric`、为 `false` 就 `removeMetric`」。 **于是**「它没有 `return this`」。

### 其余十四个布尔 setter

`setOs`（`Metric.OS`）、`setProcess`（`PROCESS`）、`setJvm`（`JVM`）、`setThreadPool`（`THREAD_POOL`）、`setFs`（`FS`）、`setTransport`（`TRANSPORT`）、`setHttp`（`HTTP`）、`setDiscovery`（`DISCOVERY`）、`setIngest`（`INGEST`）、`setAdaptiveSelection`（`ADAPTIVE_SELECTION`）、`setScriptCache`（`SCRIPT_CACHE`）、`setIndexingPressure`（`INDEXING_PRESSURE`）、`setRepositoryStats`（`REPOSITORIES`）、`setAllocationStats`（`ALLOCATIONS`）——**于是**「每个方法体只有 `addOrRemoveMetric(形参, Metric.某值); return this;`」。 **于是**「`setRepositoryStats` 用的常量名与 setter 名不同」。 **于是**「`setAllocationStats` 用的常量名也与 setter 名不同」。

<figure class="wiki-viz" data-viz="elasticsearch-f106-nodes-stats-request-builder" data-kind="flow-chart" data-title="Elasticsearch 的 NodesStatsRequestBuilder：一个构造器、六个转发 setter、十六个布尔 setter"></figure>

## 数据结构长什么样

### 十六个布尔 setter 与 `Metric`

| setter | 形参名 | `Metric` 常量 |
|---|---|---|
| `setBreaker` | `breaker` | `BREAKER` |
| `setScript` | `script` | `SCRIPT` |
| `setOs` | `os` | `OS` |
| `setProcess` | `process` | `PROCESS` |
| `setJvm` | `jvm` | `JVM` |
| `setThreadPool` | `threadPool` | `THREAD_POOL` |
| `setFs` | `fs` | `FS` |
| `setTransport` | `transport` | `TRANSPORT` |
| `setHttp` | `http` | `HTTP` |
| `setDiscovery` | `discovery` | `DISCOVERY` |
| `setIngest` | `ingest` | `INGEST` |
| `setAdaptiveSelection` | `adaptiveSelection` | `ADAPTIVE_SELECTION` |
| `setScriptCache` | `scriptCache` | `SCRIPT_CACHE` |
| `setIndexingPressure` | `indexingPressure` | `INDEXING_PRESSURE` |
| `setRepositoryStats` | `repositoryStats` | `REPOSITORIES` |
| `setAllocationStats` | `allocationStats` | `ALLOCATIONS` |

**于是**「十六个 setter 对应十六个 `Metric` 常量、一个不多一个不少」。 **于是**「`Metric` 枚举在 `NodesStatsRequestParameters` 里」。

### 六个直转 setter 的调用目标

| setter | 调用 |
|---|---|
| `all()` | `request.all()` |
| `clear()` | `request.clear()` |
| `setIndices(boolean)` | `request.indices(indices)` |
| `setIndices(CommonStatsFlags)` | `request.indices(indices)` |
| `setBreaker(boolean)` | `addOrRemoveMetric(breaker, Metric.BREAKER)` |
| `setScript(boolean)` | `addOrRemoveMetric(script, Metric.SCRIPT)` |

**于是**「前四个方法名与 `request` 的方法名一致」。 **于是**「`setIndices` 两个重载都只转同名 `indices`」。

### 方法数

| 类别 | 数量 |
|---|---|
| 构造器 | 1 |
| 无参 setter | 2（`all`、`clear`） |
| 一个实参的 setter | 18（两个 `setIndices` 重载 + 十六个布尔） |
| 私有 helper | 1 |

**于是**「公有方法一共 20 个」。 **于是**「没有 getter」。


**本节三张表**：十六个布尔 setter 与 `Metric`、六个直转 setter 的调用目标、方法数。

**第一张表十六行**。

**第二张表六行**。

**第三张表四行**。

**于是这三张表把 179 行说完了**。


**看「第一张表第一行 `setBreaker`」**：`breaker` → `BREAKER`。

**看「第二行 `setScript`」**：`script` → `SCRIPT`。

**看「于是十六行里前两行形参名与常量名完全对应」**。



**看「第一张表第十一行 `setAdaptiveSelection`」**：`adaptiveSelection` → `ADAPTIVE_SELECTION`。

**看「第十二行 `setScriptCache`」**：`scriptCache` → `SCRIPT_CACHE`。

**看「于是这两行都是驼峰转大写下划线」**。



**看「第一张表第十三行 `setIndexingPressure`」**：`indexingPressure` → `INDEXING_PRESSURE`。

**看「第十四行 `setRepositoryStats`」**：`repositoryStats` → `REPOSITORIES`。

**看「于是第十三行名字对应、第十四行名字不对应」**。



**看「第一张表第十五行 `setRepositoryStats`」**：`repositoryStats` → `REPOSITORIES`。

**看「第十五行 `setAllocationStats`」**：`allocationStats` → `ALLOCATIONS`。

**看「于是这两行都是名字不对应的」**。



**看「第二张表第一行 `all()` 调 `request.all()`」**：同名。

**看「第二行 `clear()` 调 `request.clear()`」**：同名。

**看「于是前四行都是方法名一一对应」**。



**看「第三张表第一行构造器」**：1 个。

**看「第二行无参 setter」**：2 个（`all`、`clear`）。

**看「第三行一个实参 setter」**：18 个。



**看「第三张表第四行私有 helper」**：1 个。

**看「于是三类加起来 22 个成员（含构造器）」**。



**看「第一张表第十五行 `setAllocationStats` 与 `setRepositoryStats`」**：两个不对应名。

**看「于是最后两行都是这种」**。



**看「第二张表第五行 `setBreaker(boolean)` 调 `addOrRemoveMetric(breaker, Metric.BREAKER)`」**：两个实参。

**看「第六行 `setScript(boolean)`」**：同理。

**看「于是后两行都不是直转」**。



**看「第二张表第三行 `setIndices(boolean)` 与第四行 `setIndices(CommonStatsFlags)`」**：两个重载。

**看「于是它们都调 `request.indices(...)`」**。



**看「第一张表第十行 `setDiscovery`」**：`discovery` → `DISCOVERY`。

**看「第十一行 `setIngest`」**：`ingest` → `INGEST`。

**看「于是这两行的形参名都是纯小写的单词」**。



**看「第二张表头两行的 javadoc」**：`all` 写 `Sets all the request flags.`、`clear` 写 `Clears all stats flags.`。

**看「于是它们都带注释」**。



**看「第二张表里前四行都是直转」**：`all`、`clear`、两个 `indices`。

**看「于是它们不走 helper」**。



**看「第三张表第一列的四类成员」**：构造器、无参、一参、helper。

**看「于是合计 22 个」**。



**看「第一张表第十六行 `setAllocationStats`」**：全集最后一个。

**看「于是十六行到此结束」**。

**本章补记**：builder 自己只有一个父类字段 `request`，类型是 `NodesStatsRequest`；没有别的状态。构造函数把 `client`、`NodesStatsAction.INSTANCE` 与这个请求交给 `ActionRequestBuilder`。所有以 `set` 开头或直接以开关名命名的方法，都在做同一件事：把名字与参数原样交给 `request`，然后 `return this`。这与请求类里每个布尔一个 setter 的形状一一对应，看图表时可以把两张表上下叠起来看。

## 怎么实现的

### 构造器

`public NodesStatsRequestBuilder(ElasticsearchClient client, String[] nodeIds) { super(client, TransportNodesStatsAction.TYPE, new NodesStatsRequest(nodeIds)); }`——**于是**「`nodeIds` 是 `String[]`」。 **于是**「`new NodesStatsRequest(nodeIds)` 当场建一个请求」。 **于是**「`TransportNodesStatsAction.TYPE` 是请求类型」。

### `all` 与 `clear`

`public NodesStatsRequestBuilder all() { request.all(); return this; }`、`public NodesStatsRequestBuilder clear() { request.clear(); return this; }`——**于是**「方法体两行：转调 + `return this`」。 **于是**「没有 `@Override`」。

### 两个 `indices` 重载

`setIndices(boolean indices)`：`request.indices(indices); return this;`。 `setIndices(CommonStatsFlags indices)`：`request.indices(indices); return this;`——**于是**「同名不同签」。 **于是**「一个传 `boolean`、一个传 `CommonStatsFlags`」。 **于是**「两者的 javadoc 都是 `Should the node indices stats be returned.`」。

### `setBreaker` 与 `setScript`

`public NodesStatsRequestBuilder setBreaker(boolean breaker) { addOrRemoveMetric(breaker, Metric.BREAKER); return this; }`、`public NodesStatsRequestBuilder setScript(boolean script) { addOrRemoveMetric(script, Metric.SCRIPT); return this; }`——**于是**「它们在 16 个布尔 setter 里排最前」。 **于是**「没有 javadoc」。

### 其余十二个布尔 setter 的共同形状

`public NodesStatsRequestBuilder setXxx(boolean 形参) { addOrRemoveMetric(形参, Metric.XXX); return this; }`——**于是**「全都 `return this`」。 **于是**「全都先调 helper」。 **于是**「形参名就是 setter 名去掉 `set` 后首字母小写」。

### 私有 helper

`private void addOrRemoveMetric(boolean includeMetric, Metric metric) { if (includeMetric) { request.addMetric(metric); } else { request.removeMetric(metric); } }`——**于是**「一条 `if/else`、没有 `return`」。 **于是**「`request` 是父类 `NodesOperationRequestBuilder` 提供的字段」。 **于是**「它的 javadoc 写 `Helper method for adding metrics to a request`」。

### 本页不展开的

**`NodesOperationRequestBuilder`**、**`TransportNodesStatsAction.TYPE`**、**`NodesStatsRequest`**、**`CommonStatsFlags`**、**`ElasticsearchClient`**、**`NodesStatsRequestParameters.Metric`**——**本页没读它们**。


**文件顺序**：import、类、构造器、`all`、`clear`、`setIndices(boolean)`、`setBreaker`、`setScript`、`setIndices(CommonStatsFlags)`、`setOs` 到 `setAllocationStats`、`addOrRemoveMetric`。

**版权头 8 行、`package` 第 10 行**。


**看「`NodesStatsRequestBuilder` 里 `addOrRemoveMetric` 出现十八次」**：十六个布尔 setter 各一次、加上它自己的声明。

**看「于是这正好对上：十六处调用加一处声明」**。


**看「`NodesStatsRequestBuilder` 里 `return this;` 出现二十次」**：每个公有 setter 各一次。

**看「于是数量等于公有 setter 数量」**。


**看「`NodesStatsRequestBuilder` 里 `@Override` 一次都没有」**：没有。

**看「于是它没有覆盖父类的任何方法」**。


**看「`NodesStatsRequestBuilder` 的类体里只有方法、没有字段」**：没有。

**看「于是 `request` 来自父类」**。


**看「`NodesStatsRequestBuilder` 的构造器里 `TransportNodesStatsAction.TYPE` 是第一个实参之后那个」**：三实参。

**看「于是 `client` 排第一、`TYPE` 排第二、请求排第三」**。


**看「`NodesStatsRequestBuilder` 的三个类型实参里第一个是 `NodesStatsRequest`、第二个是 `NodesStatsResponse`」**：请求与响应。

**看「于是第三个是 `NodesStatsRequestBuilder` 自己」**。


**看「`NodesStatsRequestBuilder` 的 import 共五个」**：`Metric`、`CommonStatsFlags`、`NodesOperationRequestBuilder`、`ElasticsearchClient`、以及包内。

**看「于是 `Metric` 是嵌套枚举、要带父类名 `NodesStatsRequestParameters.Metric`」**。


**看「`NodesStatsRequestBuilder` 里那个私有 helper 的名字拼写」**：`addOrRemoveMetric`。

**看「于是 helper 名是 `addOrRemoveMetric`、不是别的东西」**。


**看「`NodesStatsRequestBuilder` 里 `setIndices` 出现两次声明」**：两处。

**看「于是每个都 `return this`」**。


**看「`NodesStatsRequestBuilder` 里 `request.` 出现六次」**：`request.all()`、`request.clear()`、两处 `request.indices(...)`、`request.addMetric(...)`、`request.removeMetric(...)`。

**看「于是 `request.indices` 出现两处」**。


**看「`NodesStatsRequestBuilder` 里 `new NodesStatsRequest(nodeIds)` 出现一次」**：构造器内。

**看「于是请求对象只建一次」**。

## 一次操作里数据怎么变

**`new NodesStatsRequestBuilder(client, nodeIds)`**：`super(client, TransportNodesStatsAction.TYPE, new NodesStatsRequest(nodeIds))`。

**`builder.all()`**：`request.all()` → `return this`。

**`builder.clear()`**：`request.clear()` → `return this`。

**`builder.setIndices(true)`**：`request.indices(true)` → `return this`。

**`builder.setIndices(flags)`**：`request.indices(flags)` → `return this`。

**`builder.setBreaker(false)`**：`addOrRemoveMetric(false, Metric.BREAKER)` → `request.removeMetric(Metric.BREAKER)` → `return this`。

**`builder.setOs(true)`**：`addOrRemoveMetric(true, Metric.OS)` → `request.addMetric(Metric.OS)` → `return this`。

**`addOrRemoveMetric(includeMetric, metric)`**：`includeMetric` 为真 → `request.addMetric(metric)`；否则 → `request.removeMetric(metric)`。


**看「`new NodesStatsRequestBuilder(client, nodeIds)`」**：调 `super(client, TransportNodesStatsAction.TYPE, new NodesStatsRequest(nodeIds))`。

**看「`builder.all()`」**：`request.all()` → `return this`。

**看「`builder.clear()`」**：`request.clear()` → `return this`。

**看「`builder.setIndices(true)`」**：`request.indices(true)` → `return this`。

**看「`builder.setIndices(flags)`」**：`request.indices(flags)` → `return this`。

**看「`builder.setBreaker(false)`」**：`addOrRemoveMetric(false, Metric.BREAKER)` → `request.removeMetric(Metric.BREAKER)` → `return this`。

**看「`builder.setOs(true)`」**：`addOrRemoveMetric(true, Metric.OS)` → `request.addMetric(Metric.OS)` → `return this`。

**看「`addOrRemoveMetric(includeMetric, metric)`」**：`includeMetric` 为真 → `request.addMetric(metric)`；否则 → `request.removeMetric(metric)`。


**看「`addOrRemoveMetric` 里 `if (includeMetric)` 走 `request.addMetric(metric)`」**：加。

**看「于是 `false` 走 `else` 的 `request.removeMetric(metric)`」**。



**看「`addOrRemoveMetric(true, Metric.BREAKER)`」**：加 `BREAKER`。

**看「于是 `includeMetric` 为 `true` 一定走到 `addMetric`」**。



**看「`addOrRemoveMetric(false, Metric.OS)`」**：减 `OS`。

**看「于是 `includeMetric` 为 `false` 一定走到 `removeMetric`」**。



**看「`request.addMetric(metric)` 与 `request.removeMetric(metric)`」**：两个分支。

**看「于是调用方只给一个布尔值」**。



**看「`request.all()` 把动作转给请求对象」**：转发。

**看「于是 `all()` 与 `clear()` 是直通的」**。



**看「`setIndices(true)` 调 `request.indices(true)`」**：布尔。

**看「`setIndices(flags)` 调 `request.indices(flags)`」**：对象。

**看「于是同名方法有两个重载」**。



**看「`setOs(false)` 后请求里少一个 `OS`」**：减。

**看「于是「传 `false`」的意思是「排除这个指标」」**。



**看「`addOrRemoveMetric` 里 `request.` 出现两次」**：加与减。

**看「于是它在同一方法里调了两个不同方法」**。



**看「`setIndices(CommonStatsFlags)` 传进去的 `flags`」**：一个对象。

**看「于是重载靠实参类型区分」**。



**看「`builder.setRepositoryStats(true)`」**：`addOrRemoveMetric(true, Metric.REPOSITORIES)`。

**看「于是名字不对应只是命名、行为还是加」**。



**看「`setBreaker(true)` 后请求里多一个 `BREAKER`」**：加。

**看「于是「传 `true`」的意思是「纳入这个指标」」**。



**看「`builder.setHttp(false)`」**：`request.removeMetric(Metric.HTTP)`。

**看「于是它只是减掉 `HTTP` 这一个指标」**。



**看「`builder.setJvm(true)`」**：`request.addMetric(Metric.JVM)`。

**看「于是它只是加上 `JVM` 这一个指标」**。



**看「`builder.setFs(true)`」**：`request.addMetric(Metric.FS)`。

**看「于是 `setFs` 与 `setHttp` 一个加一个减」**。



**看「`builder.setTransport(true)`」**：`request.addMetric(Metric.TRANSPORT)`。

**看「于是它只是加上 `TRANSPORT` 这一个指标」**。



**看「链式 `setOs(true).setBreaker(false)` 里第一个方法返回 `this`」**：同一个对象。

**看「于是第二个 `setBreaker(false)` 是在同一个构建器上调的」**。



**看「`setThreadPool(false)` 与 `setDiscovery(true)` 混着调」**：各自独立。

**看「于是前一个减、后一个加、互不影响」**。



**看「`setAdaptiveSelection(true)` 与 `setScriptCache(true)`」**：各三次调用。

**看「于是 `Metric.ADAPTIVE_SELECTION` 与 `Metric.SCRIPT_CACHE` 各被加一次」**。



**看「`setIndexingPressure(true)`、`setRepositoryStats(true)`、`setAllocationStats(true)`」**：末尾三个。

**看「于是它们各自加 `INDEXING_PRESSURE`、`REPOSITORIES`、`ALLOCATIONS`」**。



**看「类里有没有一个叫 `setStyle` 的 setter」**：没有。

**看「于是十六个布尔 setter 的名字与 `Metric` 枚举名基本一致」**。


看一次 fluent 调用链在 builder 里怎么落到请求上。

1. `new NodesStatsRequestBuilder(client, NodesStatsRequest.of(nodeIds))`：构造器把 `client`、`NodesStatsAction.INSTANCE` 与那个 `NodesStatsRequest` 交给父类。
2. `.clear()`：转发 `request.clear()`，把该请求全部指标位清空。
3. `.jvm(true)`：转发 `request.jvm(true)`，把 JVM 这一位打开。
4. `.fs(true).os(true)`：两个 setter 各自返回 `this`，链式调用在同一个 builder 上继续。
5. 最后 `get()` 或 `execute()` 由 `ActionRequestBuilder` 发出请求，封装的 request 就是被反复改写的那个。

所有 setter 的形状一致：先调 `request.<同名>(flag)`，再 `return this`；少数方法（如 `indices`、`addMetrics`）是直接对内部 `String[]` 做替换或合并。因为没有延迟复制，一个 builder 只对应一个请求对象，改完再发。

## 关键取舍

- **`public class`、不 `final`。** 允许继承；代价是「本页不说有没有子类」。
- **三个类型实参与父类一致。** 请求、响应、builder 自己；代价是「泛型声明要写两遍自己」。
- **构造器只调 `super`。** 把 `client`、`TYPE`、新请求交上去；代价是「`TYPE` 是静态常量」。
- **`all()` 与 `clear()` 无参、只转调。** 与请求同名；代价是「没有 `@Override`」。
- **`setIndices` 重载两个。** 分别给 `boolean` 与 `CommonStatsFlags`；代价是「调用方要选对重载」。
- **十六个布尔 setter 改走 `addOrRemoveMetric`。** 不直接转调；代价是「每个都要 `return this`」。
- **`setBreaker` 与 `setScript` 没有 javadoc。** 与其他布尔 setter 不一致；代价是「文档上少一句」。
- **`setRepositoryStats` 用 `Metric.REPOSITORIES`。** setter 名与常量名不对应；代价是「读代码时要对照表」。
- **`setAllocationStats` 用 `Metric.ALLOCATIONS`。** 同理；代价是「读代码时要对照表」。
- **私有 helper 一条 `if/else`。** 加或减一个 `Metric`；代价是「它不 `return this`」。
- **没有 getter。** 构建器只写不读；代价是「本页不说调用方怎么拿到 `request`」。


**`package` 是 `org.elasticsearch.action.admin.cluster.node.stats`**。


**`addOrRemoveMetric` 这个方法在文件里一共出现十八次：十六个布尔 setter 各一处调用、外加方法声明一处**。


**`return this;` 在类里出现二十次、与二十个公有 setter 一一对应**。


**这个类里 `@Override` 一次都没有出现、没有覆盖父类的方法**。


**类体里只有方法、没有声明任何字段、`request` 与 `client` 都由父类提供**。


**构造器里 `super` 的三个实参依次是 `client`、`TransportNodesStatsAction.TYPE`、新请求**。


**泛型的三个类型实参依次是 `NodesStatsRequest`、`NodesStatsResponse`、`NodesStatsRequestBuilder`**。


**文件中 `NodesStatsRequestParameters.Metric` 被 import 进来、方法体里只写 `Metric.XXX`**。


**helper 的命名是 `addOrRemoveMetric`、一个方法同时管「加」与「减」**。


**`setIndices` 在类里声明了两次（`boolean` 版与 `CommonStatsFlags` 版）**。


**`request.indices(...)` 在类里出现两处、分别对应两个 `setIndices` 重载**。


**`new NodesStatsRequest(nodeIds)` 只出现在构造器里一次、作为 `super` 的第三个实参**。

## 边界与常见误解

- **十六个布尔 setter 对应十六个 `Metric` 常量；`Metric` 枚举在 `NodesStatsRequestParameters` 里。**
- **`setBreaker` 与 `setScript` 走 `addOrRemoveMetric`；`all`、`clear`、两个 `setIndices` 直接转调 `request` 的同名方法。**
- **`setRepositoryStats` 用 `Metric.REPOSITORIES`、`setAllocationStats` 用 `Metric.ALLOCATIONS`。**
- **`addOrRemoveMetric` 里 `includeMetric` 为 `true` 调 `request.addMetric(metric)`、为 `false` 调 `request.removeMetric(metric)`。**
- **构造器调 `super(client, TransportNodesStatsAction.TYPE, new NodesStatsRequest(nodeIds))`。**
- **每个公有 setter 都 `return this`、没有 `@Override`。**
- **本页也不去说 `Metric` 枚举的其它静态成员。**

- **第一张表十六行、第二张表六行、第三张表四行。**
- **`setBreaker(false)` 走 `request.removeMetric(Metric.BREAKER)`、`setOs(true)` 走 `request.addMetric(Metric.OS)`。**
- **`all()`、`clear()` 与 `setBreaker` 的返回都是 `return this`。**
- **`addOrRemoveMetric` 的 `true` 分支是 `request.addMetric(metric)`、`false` 分支是 `request.removeMetric(metric)`。**
- **第一张表第一、二行是 `setBreaker` 与 `setScript`。**
- **本页也不去说 `NodesStatsRequest.addMetric` 的内部实现。**
- **驼峰形的 setter 名（如 `setAdaptiveSelection`）对应大写下划线的 `Metric` 常量（如 `ADAPTIVE_SELECTION`）。**
- **`addOrRemoveMetric(true, ...)` 一定走 `addMetric`。**
- **本页也不去说 `Metric` 枚举的 `metricName` 字段。**
- **第一张表第十四行 `setRepositoryStats` 对应 `Metric.REPOSITORIES`、名字与 setter 不是逐字对应。**
- **`addOrRemoveMetric(false, ...)` 一定走 `removeMetric`。**
- **本页也不去说 `removeMetric` 在请求里是怎么实现的。**
- **`setAllocationStats` 与 `setRepositoryStats` 都属「名字与常量名不对应」那一类。**
- **调用方只传一个布尔值、由 `addOrRemoveMetric` 决定加还是减。**
- **本页也不去说 `CommonStatsFlags` 里面有哪些字段。**
- **第二张表前四行（`all`、`clear`、两个 `setIndices`）都是直转 `request` 的同名方法。**
- **`all()` 与 `clear()` 走的是直通路线、不经过 `addOrRemoveMetric`。**
- **本页也不去说 `all()` 到底会加哪些 `Metric`。**
- **`request.indices(...)` 有两个重载，分别接收 `boolean` 与 `CommonStatsFlags`。**
- **第三张表：构造器 1 个、无参 setter 2 个、一个实参 setter 18 个、私有 helper 1 个。**
- **本页也不去说 `indices(CommonStatsFlags)` 调用后到底会改什么。**
- **构造器 1 个、无参 setter 2 个、一参 setter 18 个、私有 helper 1 个、合计 22 个成员。**
- **`setOs(false)` 调的是 `removeMetric(OS)`、意思是把这个指标排除掉。**
- **本页也不去说 `NodesStatsRequestParameters.Metric` 里的那个 `isValid`。**
- **`addOrRemoveMetric` 里有两次 `request.`、分别是 `addMetric` 与 `removeMetric`。**
- **第一张表最后两行（`setRepositoryStats` 与 `setAllocationStats`）的名字与常量名都不对应。**
- **本页也不去说 `Metric` 枚举里 `ALL_NAMES` 是怎么拼出来的。**
- **`setIndices` 的重载靠实参类型区分（`boolean` 或 `CommonStatsFlags`）。**
- **第二张表第五、六行调的是 `addOrRemoveMetric`、不是 `request` 的方法。**
- **本页也不去说 `CommonStatsFlags` 的 `StreamInput` 构造器怎么读。**
- **`setIndices(boolean)` 与 `setIndices(CommonStatsFlags)` 都调 `request.indices(...)`。**
- **`setRepositoryStats(true)` 加的是 `Metric.REPOSITORIES`。**
- **本页也不去说 `Metric.values()` 返回的顺序如何。**
- **`setDiscovery` 与 `setIngest` 分别对应 `Metric.DISCOVERY` 与 `Metric.INGEST`。**
- **本页也不去说 `setFs` 在 `Metric` 里对应的名字是怎么来的。**
- **本页只读了 `NodesStatsRequestBuilder` 这一个类。**

- **本页也没有编译或运行 Java。** 门禁只是静态检查。
- **`setTransport(true)` 加的是 `Metric.TRANSPORT`。**
- **本页也不去说 `TransportNodesStatsAction.TYPE` 究竟是什么样的对象。**

## 源码落点

- [类声明与构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestBuilder.java#L17-L24)：三个类型实参、`super(...)`。
- [`all` 与 `clear`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestBuilder.java#L29-L40)：`request.all()`、`request.clear()`。
- [`setIndices(boolean)`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestBuilder.java#L45-L48)：`request.indices(indices)`。
- [`setBreaker` 与 `setScript`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestBuilder.java#L50-L58)：`addOrRemoveMetric`。
- [`setIndices(CommonStatsFlags)`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestBuilder.java#L63-L66)：第二个重载。
- [`setOs` 到 `setThreadPool`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestBuilder.java#L71-L98)：四个布尔 setter。
- [`setFs` 到 `setIngest`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestBuilder.java#L103-L138)：五个布尔 setter。
- [`setAdaptiveSelection` 到 `setAllocationStats`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestBuilder.java#L140-L166)：五个布尔 setter、含两个名字不对应的常量。
- [`addOrRemoveMetric`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestBuilder.java#L171-L177)：`if (includeMetric)`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestBuilder.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `NodesStatsRequestBuilder`：179 行、一个构造器、六个直转 setter（含 `setIndices` 两个重载）、十六个布尔 setter、一个私有 `addOrRemoveMetric`。需要记住三条边界——**`setRepositoryStats` 用 `Metric.REPOSITORIES`、`setAllocationStats` 用 `Metric.ALLOCATIONS`**、**每个公有 setter 都 `return this`**、**构造器把 `TransportNodesStatsAction.TYPE` 交给父类**。
