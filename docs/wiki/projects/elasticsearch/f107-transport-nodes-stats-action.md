---
project: elasticsearch
feature: transport-nodes-stats-action
title: "Elasticsearch 的 TransportNodesStatsAction（218 行）：public class extends TransportNodesAction<NodesStatsRequest, NodesStatsResponse, NodeStatsRequest, NodeStats, SubscribableListener<TransportGetAllocationStatsAction.Response>>；TYPE = new ActionType<>(\"cluster:monitor/nodes/stats\")；两个字段 nodeService 与 client；createActionContext 在 metrics 含 FS 或 ALLOCATIONS 时向 master 发 TransportGetAllocationStatsAction、否则 l.onResponse(null)；newResponse 抛 UnsupportedOperationException；newResponseAsync 用 merge 按节点 id 合并 NodeAllocationStats；nodeOperation 把十六个布尔里的十五个交给 nodeService.stats；内部类 NodeStatsRequest"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/TransportNodesStatsAction.java
    symbols: [org, elasticsearch, action, ActionListener, ActionType, FailedNodeException, admin, cluster, allocation, TransportGetAllocationStatsAction, node, stats, NodesStatsRequestParameters, Metric, support, ActionFilters, SubscribableListener, nodes, TransportNodesAction, client, internal, ParentTaskAssigningClient, NodeClient, DiscoveryNode, routing, allocation, DiskThresholdSettings, NodeAllocationStats, service, ClusterService, common, Strings, io, stream, StreamInput, StreamOutput, injection, guice, Inject, node, NodeService, rest, RestUtils, tasks, CancellableTask, Task, TaskId, threadpool, ThreadPool, transport, AbstractTransportRequest, TransportService, Transports, java, IOException, util, Arrays, List, Map, Objects, public, class, TransportNodesStatsAction, extends, TransportNodesAction, NodesStatsRequest, NodesStatsResponse, TransportGetAllocationStatsAction, Response, static, final, ActionType, TYPE, new, private, NodeService, nodeService, NodeClient, client, Inject, ThreadPool, threadPool, ClusterService, clusterService, TransportService, transportService, ActionFilters, actionFilters, NodeClient, super, name, ThreadPool, Names, MANAGEMENT, this, nodeService, Override, protected, NodesStatsResponse, newResponse, List, NodeStats, responses, FailedNodeException, failures, assert, false, throw, UnsupportedOperationException, use, newResponseAsync, instead, SubscribableListener, createActionContext, Task, task, NodesStatsRequest, request, return, newForked, l, var, metrics, getNodesStatsRequestParameters, requestedMetrics, contains, Metric, FS, ALLOCATIONS, new, ParentTaskAssigningClient, client, clusterService, localNode, execute, TYPE, Objects, requireNonNullElse, timeout, RestUtils, REST_MASTER_TIMEOUT_DEFAULT, TaskId, getId, else, onResponse, null, void, newResponseAsync, actionContext, ActionListener, listener, andThenApply, getAllocationStatsResponse, NodesStatsResponse, getClusterName, merge, getNodeAllocationStats, getDiskThresholdSettings, failures, addListener, private, static, merge, Map, String, NodeAllocationStats, allocationStats, DiskThresholdSettings, masterThresholdSettings, stream, map, response, withNodeAllocationStats, getNode, getId, toList, newNodeRequest, NodeStatsRequest, newNodeResponse, StreamInput, in, DiscoveryNode, node, throws, IOException, assert, Transports, assertNotTransportThread, NodeStats, nodeOperation, CancellableTask, instanceof, getNodesStatsRequestParameters, nodesStatsRequestParameters, final, var, nodeService, stats, indices, includeShardsStats, contains, OS, PROCESS, JVM, THREAD_POOL, FS, TRANSPORT, HTTP, BREAKER, SCRIPT, DISCOVERY, INGEST, ADAPTIVE_SELECTION, SCRIPT_CACHE, INDEXING_PRESSURE, REPOSITORIES, class, AbstractTransportRequest, private, final, NodesStatsRequestParameters, super, createTask, id, type, action, TaskId, parentTaskId, String, headers, new, parentTaskId, headers, Override, getDescription, return, Strings, format, flags, toString, Arrays, getFlags, writeTo, StreamOutput, out, super, getNodesStatsRequestParameters]
---

# Elasticsearch 的 TransportNodesStatsAction（218 行）：public class extends TransportNodesAction<NodesStatsRequest, NodesStatsResponse, NodeStatsRequest, NodeStats, SubscribableListener<TransportGetAllocationStatsAction.Response>>；TYPE = new ActionType<>("cluster:monitor/nodes/stats")；两个字段 nodeService 与 client；createActionContext 在 metrics 含 FS 或 ALLOCATIONS 时向 master 发 TransportGetAllocationStatsAction、否则 l.onResponse(null)；newResponse 抛 UnsupportedOperationException；newResponseAsync 用 merge 按节点 id 合并 NodeAllocationStats；nodeOperation 把十六个布尔里的十五个交给 nodeService.stats；内部类 NodeStatsRequest

## 先讲个场景

`NodesStatsRequest` 里有一个 `ALLOCATIONS` 指标，它的数据不在数据节点本地、而在 master 手里。 **于是 `TransportNodesStatsAction` 的做法是：先异步问一次 master、拿到 `TransportGetAllocationStatsAction.Response`，再把结果按节点 id 合并进每个 `NodeStats`**。 **本页读这 218 行**。 **本页的 `f107` 是新分配的页号**。


**`NodesStatsRequest` 里有一个 `ALLOCATIONS` 指标，它的数据不在数据节点本地、而在 master 手里**。

**于是 `TransportNodesStatsAction` 的做法是：先异步问一次 master、拿到 `TransportGetAllocationStatsAction.Response`**。

**本页读这 218 行**。

**本页的 `f107` 是新分配的页号**。

**于是这一页的重点是「先问 master 再合并」这条异步链路**。


**读完这一页就能对照 218 行源码**。

**它最主要的看点是「先问 master 再合并」这条链**。

**以及「只传十五个布尔」这个细节**。


**`TransportNodesStatsAction` 在包 `org.elasticsearch.action.admin.cluster.node.stats` 里**、与 `NodesStatsRequest`、`NodesStatsResponse`、`NodeStats`、`NodesStatsRequestBuilder` 同包。

**它的父类 `TransportNodesAction` 是「节点操作」的公共基类**；五个类型实参里的第四个是 `NodeStats`、第五个是异步上下文 `SubscribableListener<TransportGetAllocationStatsAction.Response>`。

**于是这一页读的就是这个动作怎么调度「先问 master 再合并」**。


**如果两个指标都不在请求里，这段逻辑就走 `else` 分支、直接 `l.onResponse(null)`**。

**于是 `newResponseAsync` 里那个三目会把 `null` 上下文当成「没有分配统计」**。

**这一页就讲这些实现细节**。

## 一句话职责

- **类**：`public class TransportNodesStatsAction extends TransportNodesAction<NodesStatsRequest, NodesStatsResponse, NodeStatsRequest, NodeStats, SubscribableListener<TransportGetAllocationStatsAction.Response>>`
- **动作名**：`TYPE = new ActionType<>("cluster:monitor/nodes/stats")`
- **两个字段**：`nodeService`、`client`
- **前置请求**：`createActionContext` 里按 `FS` 或 `ALLOCATIONS` 决定要不要问 master
- **合并**：`newResponseAsync` 里 `merge(responses, getNodeAllocationStats(), getDiskThresholdSettings())`
- **节点侧**：`nodeOperation` 把参数转成十六个布尔里的十五个

## 机制是什么

### 类声明、动作名与字段

`public class TransportNodesStatsAction extends TransportNodesAction<NodesStatsRequest, NodesStatsResponse, TransportNodesStatsAction.NodeStatsRequest, NodeStats, SubscribableListener<TransportGetAllocationStatsAction.Response>> { public static final ActionType<NodesStatsResponse> TYPE = new ActionType<>("cluster:monitor/nodes/stats"); private final NodeService nodeService; private final NodeClient client;`——**于是**「五个类型实参分别是请求、响应、节点内请求、节点结果、异步上下文」。 **于是**「`TYPE` 是 `public static final`」。 **于是**「两个字段都是 `private final`」。

### 构造器

`@Inject public TransportNodesStatsAction(ThreadPool threadPool, ClusterService clusterService, TransportService transportService, ActionFilters actionFilters, NodeService nodeService, NodeClient client) { super(TYPE.name(), clusterService, transportService, actionFilters, NodeStatsRequest::new, threadPool.executor(ThreadPool.Names.MANAGEMENT)); this.nodeService = nodeService; this.client = client; }`——**于是**「六个形参里有四个直接传给 `super`」。 **于是**「`NodeStatsRequest::new` 是方法引用」。 **于是**「执行器用 `ThreadPool.Names.MANAGEMENT`」。

### `createActionContext`：先问 master

`@Override protected SubscribableListener<TransportGetAllocationStatsAction.Response> createActionContext(Task task, NodesStatsRequest request) { return SubscribableListener.newForked(l -> { var metrics = request.getNodesStatsRequestParameters().requestedMetrics(); if (metrics.contains(Metric.FS) || metrics.contains(Metric.ALLOCATIONS)) { new ParentTaskAssigningClient(client, clusterService.localNode(), task).execute(TransportGetAllocationStatsAction.TYPE, new TransportGetAllocationStatsAction.Request(Objects.requireNonNullElse(request.timeout(), RestUtils.REST_MASTER_TIMEOUT_DEFAULT), new TaskId(clusterService.localNode().getId(), task.getId()), metrics), l); } else { l.onResponse(null); } }); }`——**于是**「`FS` 或 `ALLOCATIONS` 任一出现就发请求」。 **于是**「`timeout` 为 `null` 时用 `RestUtils.REST_MASTER_TIMEOUT_DEFAULT`」。 **于是**「`else` 分支直接 `l.onResponse(null)`」。

### `newResponse` 禁用

`@Override protected NodesStatsResponse newResponse(NodesStatsRequest request, List<NodeStats> responses, List<FailedNodeException> failures) { assert false; throw new UnsupportedOperationException("use newResponseAsync instead"); }`——**于是**「同步版直接抛异常」。 **于是**「消息是 `use newResponseAsync instead`」。 **于是**「前面还有一句 `assert false`」。

<figure class="wiki-viz" data-viz="elasticsearch-f107-transport-nodes-stats-action" data-kind="flow-chart" data-title="Elasticsearch 的 TransportNodesStatsAction：先拿 master 的分配统计再合并"></figure>

## 数据结构长什么样

### 十六个 `Metric` 里 `nodeOperation` 传了几个

| # | `Metric` | 是否传给 `nodeService.stats` |
|---|---|---|
| 1 | `OS` | 是 |
| 2 | `PROCESS` | 是 |
| 3 | `JVM` | 是 |
| 4 | `THREAD_POOL` | 是 |
| 5 | `FS` | 是 |
| 6 | `TRANSPORT` | 是 |
| 7 | `HTTP` | 是 |
| 8 | `BREAKER` | 是 |
| 9 | `SCRIPT` | 是 |
| 10 | `DISCOVERY` | 是 |
| 11 | `INGEST` | 是 |
| 12 | `ADAPTIVE_SELECTION` | 是 |
| 13 | `SCRIPT_CACHE` | 是 |
| 14 | `INDEXING_PRESSURE` | 是 |
| 15 | `REPOSITORIES` | 是 |
| 16 | `ALLOCATIONS` | 否 |

**于是**「`nodeOperation` 里 `metrics.contains(...)` 一共十五个」。 **于是**「少了 `ALLOCATIONS`——它不在节点本地算、而在 `createActionContext` 那边问 master」。

### `nodeService.stats` 的实参顺序

| 位置 | 实参 |
|---|---|
| 1 | `nodesStatsRequestParameters.indices()` |
| 2 | `nodesStatsRequestParameters.includeShardsStats()` |
| 3 | `metrics.contains(Metric.OS)` |
| 4 | `metrics.contains(Metric.PROCESS)` |
| 5 | `metrics.contains(Metric.JVM)` |
| 6 | `metrics.contains(Metric.THREAD_POOL)` |
| 7 | `metrics.contains(Metric.FS)` |
| 8 | `metrics.contains(Metric.TRANSPORT)` |
| 9 | `metrics.contains(Metric.HTTP)` |
| 10 | `metrics.contains(Metric.BREAKER)` |
| 11 | `metrics.contains(Metric.SCRIPT)` |
| 12 | `metrics.contains(Metric.DISCOVERY)` |
| 13 | `metrics.contains(Metric.INGEST)` |
| 14 | `metrics.contains(Metric.ADAPTIVE_SELECTION)` |
| 15 | `metrics.contains(Metric.SCRIPT_CACHE)` |
| 16 | `metrics.contains(Metric.INDEXING_PRESSURE)` |
| 17 | `metrics.contains(Metric.REPOSITORIES)` |

**于是**「前两个实参不从 `Metric` 来」。 **于是**「后十五个全是 `metrics.contains(...)`」。

### 本类的成员

| 成员 | 修饰 |
|---|---|
| `TYPE` | `public static final` |
| `nodeService` | `private final` |
| `client` | `private final` |
| 构造器 | `@Inject public` |
| `newResponse` | `@Override protected` |
| `createActionContext` | `@Override protected` |
| `newResponseAsync` | `@Override protected` |
| `merge` | `private static` |
| `newNodeRequest`、`newNodeResponse`、`nodeOperation` | `@Override protected` |
| `NodeStatsRequest` | `public static` 内部类 |

**于是**「本类一共十一个成员（含构造器）」。 **于是**「还有一个静态内部类 `NodeStatsRequest`」。


**本节三张表**：`nodeOperation` 传了哪十五个 `Metric`、`nodeService.stats` 的实参顺序、本类的成员。

**第一张表十六行**。

**第二张表十七行**。

**第三张表十一行**。

**于是这三张表就把这 218 行说完了**。


**看「第一张表第一行 `OS`」**：是。

**看「第二行 `PROCESS`」**：是。

**看「于是前十二行都是「是」」**。



**看「第一张表第十六行 `ALLOCATIONS`」**：否。

**看「于是它是唯一一个「否」」**。



**看「第二张表第一行 `indices()`」**：第 1 个实参。

**看「第二行 `includeShardsStats()`」**：第 2 个实参。

**看「于是前两行不是 `metrics.contains`」**。



**看「第二张表最后一行 `REPOSITORIES`」**：第 17 个实参。

**看「于是它是 `nodeService.stats` 的最后一个形参」**。



**看「第三张表里 `merge` 是 `private static`」**：唯一一个静态方法。

**看「于是其他方法都是实例方法」**。



**看「第三张表里 `TYPE` 与两个字段」**：三个状态。

**看「于是它是 `public static final` 加两个 `private final`」**。



**看「第一张表里 `BREAKER` 排第八」**：是。

**看「`SCRIPT` 排第九」**：是。

**看「于是它们都在「是」那一类里」**。



**看「第二张表第三行 `OS`」**：第 3 个实参。

**看「第四行 `PROCESS`」**：第 4 个实参。

**看「于是从第三行起全是 `metrics.contains`」**。



**看「第二张表第四行之后」**：全是 `metrics.contains(...)`。

**看「于是 3 到 17 行一共十五行」**。



**看「第一张表里 `FS` 排第五」**：是。

**看「`TRANSPORT` 排第六」**：是。

**看「于是它俩都在「是」那一类里」**。



**看「第二张表前两行」**：`indices()` 与 `includeShardsStats()`。

**看「于是它们也叫实参但不叫布尔」**。



**看「第二张表与第一张表对照」**：第二张表比第一张表多一行（17 对 16）。

**看「于是它多出的是 `indices()` 与 `includeShardsStats()` 那两行」**。



**看「第二张表最后一行」**：`REPOSITORIES`。

**看「于是它之后没有别的实参」**。



**看「第三张表里 `NodeStatsRequest` 是内部类」**：`public static`。

**看「于是它在类末以 `public static class` 的形式出现」**。



**看「第三张表里有两个字段 `nodeService` 与 `client`」**：两个。

**看「于是它们都 `private final`」**。

**本章补记**：这条动作线的状态都在几个对象里：`NodesStatsRequestParameters` 承载指标集合与索引参数，`NodeStats` 承载单节点的十四个统计块，`NodesStatsResponse` 把 `List<NodeStats>` 与 `failures` 一起包住。动作类本身不存这些值，它只是把请求参数从外层搬到内层、再把两路结果合并。`NodeStatsRequest` 这个内部类只有三个字段：`nodesStatsRequestParameters`、以及从父类继承来的节点 id 与超时相关项。

## 怎么实现的

### `newResponseAsync`

`@Override protected void newResponseAsync(Task task, NodesStatsRequest request, SubscribableListener<TransportGetAllocationStatsAction.Response> actionContext, List<NodeStats> responses, List<FailedNodeException> failures, ActionListener<NodesStatsResponse> listener)`：`actionContext.andThenApply(getAllocationStatsResponse -> new NodesStatsResponse(clusterService.getClusterName(), getAllocationStatsResponse == null ? responses : merge(responses, getAllocationStatsResponse.getNodeAllocationStats(), getAllocationStatsResponse.getDiskThresholdSettings()), failures)).addListener(listener);`——**于是**「`getAllocationStatsResponse` 为 `null` 时直接用 `responses`」。 **于是**「否则 `merge` 三个实参」。 **于是**「结果通过 `addListener(listener)` 交回」。

### `merge`

`private static List<NodeStats> merge(List<NodeStats> responses, Map<String, NodeAllocationStats> allocationStats, DiskThresholdSettings masterThresholdSettings) { return responses.stream().map(response -> response.withNodeAllocationStats(allocationStats.get(response.getNode().getId()), masterThresholdSettings)).toList(); }`——**于是**「`merge` 是 `private static`」。 **于是**「按 `response.getNode().getId()` 去 `allocationStats` 里取」。 **于是**「取不到就是 `null`——`withNodeAllocationStats` 怎么处理 `null` 本页不展开」。

### `newNodeRequest` 与 `newNodeResponse`

`@Override protected NodeStatsRequest newNodeRequest(NodesStatsRequest request) { return new NodeStatsRequest(request); }`、`@Override protected NodeStats newNodeResponse(StreamInput in, DiscoveryNode node) throws IOException { assert Transports.assertNotTransportThread("deserializing node stats is too expensive for a transport thread"); return new NodeStats(in); }`——**于是**「前者只 `new`」。 **于是**「后者先断言不在 transport 线程上」。 **于是**「断言消息讲「反序列化太重」」。

### `nodeOperation`

`@Override protected NodeStats nodeOperation(NodeStatsRequest request, Task task) { assert task instanceof CancellableTask; final var nodesStatsRequestParameters = request.getNodesStatsRequestParameters(); final var metrics = nodesStatsRequestParameters.requestedMetrics(); return nodeService.stats(nodesStatsRequestParameters.indices(), nodesStatsRequestParameters.includeShardsStats(), metrics.contains(Metric.OS), ... metrics.contains(Metric.REPOSITORIES)); }`——**于是**「第一个 `assert` 要求 `task` 是 `CancellableTask`」。 **于是**「两个 `final var`」。 **于是**「返回值直接是 `nodeService.stats(...)`」。

### 内部类 `NodeStatsRequest`

`public static class NodeStatsRequest extends AbstractTransportRequest { private final NodesStatsRequestParameters nodesStatsRequestParameters; public NodeStatsRequest(StreamInput in) throws IOException { super(in); this.nodesStatsRequestParameters = new NodesStatsRequestParameters(in); } NodeStatsRequest(NodesStatsRequest request) { this.nodesStatsRequestParameters = request.getNodesStatsRequestParameters(); }`——**于是**「只有一个字段 `nodesStatsRequestParameters`」。 **于是**「一个 `public` 的 `StreamInput` 构造器与一个包级的 `NodesStatsRequest` 构造器」。 **于是**「后者直接拿 `request.getNodesStatsRequestParameters()`、不拷贝」。

### 内部类：`createTask`、`writeTo`、getter

`@Override public Task createTask(long id, String type, String action, TaskId parentTaskId, Map<String, String> headers) { return new CancellableTask(id, type, action, "", parentTaskId, headers) { @Override public String getDescription() { return Strings.format("metrics=%s, flags=%s", nodesStatsRequestParameters.requestedMetrics().toString(), Arrays.toString(nodesStatsRequestParameters.indices().getFlags())); } }; }`。 `@Override public void writeTo(StreamOutput out) throws IOException { super.writeTo(out); nodesStatsRequestParameters.writeTo(out); }`。 `public NodesStatsRequestParameters getNodesStatsRequestParameters() { return nodesStatsRequestParameters; }`——**于是**「`createTask` 返回一个匿名 `CancellableTask`」。 **于是**「描述里 `metrics` 用 `toString()`、`flags` 用 `Arrays.toString(...getFlags())`」。

### 本页不展开的

**`TransportNodesAction`**、**`SubscribableListener`**、**`TransportGetAllocationStatsAction`**、**`ParentTaskAssigningClient`**、**`NodeService.stats`**、**`NodeStats.withNodeAllocationStats`**、**`DiskThresholdSettings`**、**`Transports.assertNotTransportThread`**——**本页没读它们**。


**文件顺序**：import、类、`TYPE`、两个字段、构造器、`newResponse`、`createActionContext`、`newResponseAsync`、`merge`、`newNodeRequest`、`newNodeResponse`、`nodeOperation`、内部类 `NodeStatsRequest`。

**版权头 8 行、`package` 第 10 行**。


**看「`TransportNodesStatsAction` 的 `TYPE` 名字是 `"cluster:monitor/nodes/stats"`」**：字符串。

**看「于是构造器里用 `TYPE.name()` 传给 `super`」**。


**看「`TransportNodesStatsAction` 里没有任何标记语言的东西」**：纯 Java 源码。

**看「于是它只有普通的 Java 代码」**。


**看「`TransportNodesStatsAction` 里 `var` 出现三次」**：`createActionContext` 里一次、`nodeOperation` 里两次。

**看「于是 `metrics` 与 `nodesStatsRequestParameters` 各用一次 `var`」**。


**看「`TransportNodesStatsAction` 里 `@Override` 出现九次」**：本类六处、匿名 `CancellableTask` 一处、内部类两处。

**看「于是每个覆写都带着它」**。


**看「`TransportNodesStatsAction` 的 `merge` 用法里 `allocationStats.get(...)` 传的是 `response.getNode().getId()`」**：取值。

**看「于是每个 `NodeStats` 各自对应一条 `NodeAllocationStats`」**。



**看「`TransportNodesStatsAction` 的构造器里 `ThreadPool.Names.MANAGEMENT`」**：常量。

**看「于是它传进 `executor`」**。



**看「`TransportNodesStatsAction` 的 `merge` 里 `.toList()` 收尾」**：最后一步。

**看「于是它返回 `List<NodeStats>`」**。



**看「`TransportNodesStatsAction` 的 `newNodeResponse` 里 `assert` 后面紧跟 `return new NodeStats(in)`」**：先断言。

**看「于是失败时抛 `AssertionError`」**。



**看「`TransportNodesStatsAction` 的 `NodeStatsRequest(StreamInput in)` 先 `super(in)`」**：先父类。

**看「于是 `new NodesStatsRequestParameters(in)` 跟在后面」**。



**看「`TransportNodesStatsAction` 的 `merge` 里 `.map(...)` 是一行 lambda」**：一行。

**看「于是它没有用大的晴天/雨循环」**。



**看「`TransportNodesStatsAction` 里 `response.getNode().getId()` 出现一次」**：在 `merge` 里。

**看「于是每次对每个 `NodeStats` 取一次 id」**。


## 一次操作里数据怎么变

**构造**：`super(TYPE.name(), clusterService, transportService, actionFilters, NodeStatsRequest::new, threadPool.executor(ThreadPool.Names.MANAGEMENT))` → 两个字段赋值。

**`createActionContext(task, request)`**：取 `requestedMetrics()` → 含 `FS` 或 `ALLOCATIONS` → `new ParentTaskAssigningClient(...)` + `execute(TransportGetAllocationStatsAction.TYPE, new Request(...), l)`；否则 `l.onResponse(null)`。

**`newResponseAsync(...)`**：`actionContext.andThenApply(...)` → 上下文为 `null` 用 `responses`、否则 `merge(...)` → `new NodesStatsResponse(clusterService.getClusterName(), ..., failures)` → `addListener(listener)`。

**`merge`**：`responses.stream().map(r -> r.withNodeAllocationStats(allocationStats.get(r.getNode().getId()), masterThresholdSettings)).toList()`。

**`nodeOperation(request, task)`**：`assert task instanceof CancellableTask` → 取 `requestedMetrics()` → `nodeService.stats(17 个实参)`。

**`newNodeResponse(in, node)`**：`assert Transports.assertNotTransportThread(...)` → `new NodeStats(in)`。

**`NodeStatsRequest(request)`**：只存 `request.getNodesStatsRequestParameters()`。

**`NodeStatsRequest.createTask(...)`**：返回匿名 `CancellableTask`、`getDescription` 用 `Strings.format("metrics=%s, flags=%s", ...)`。


**看「构造」**：`super(TYPE.name(), clusterService, transportService, actionFilters, NodeStatsRequest::new, threadPool.executor(ThreadPool.Names.MANAGEMENT))` → 两个字段赋值。

**看「`createActionContext(task, request)`」**：取 `requestedMetrics()` → 含 `FS` 或 `ALLOCATIONS` → `new ParentTaskAssigningClient(...)` + `execute(TransportGetAllocationStatsAction.TYPE, new Request(...), l)`；否则 `l.onResponse(null)`。

**看「`newResponseAsync(...)`」**：`actionContext.andThenApply(...)` → 上下文为 `null` 用 `responses`、否则 `merge(...)` → `new NodesStatsResponse(clusterService.getClusterName(), ..., failures)` → `addListener(listener)`。

**看「`merge`」**：`responses.stream().map(r -> r.withNodeAllocationStats(allocationStats.get(r.getNode().getId()), masterThresholdSettings)).toList()`。

**看「`nodeOperation(request, task)`」**：`assert task instanceof CancellableTask` → 取 `requestedMetrics()` → `nodeService.stats(17 个实参)`。

**看「`newNodeResponse(in, node)`」**：`assert Transports.assertNotTransportThread(...)` → `new NodeStats(in)`。

**看「`NodeStatsRequest(request)` 这个包级构造器」**：只存 `request.getNodesStatsRequestParameters()`。

**看「`NodeStatsRequest.createTask(...)`」**：返回一个匿名 `CancellableTask`、`getDescription` 用 `Strings.format("metrics=%s, flags=%s", ...)` 拼描述。


**看「`createActionContext` 里 `metrics.contains(Metric.FS) || metrics.contains(Metric.ALLOCATIONS)`」**：或。

**看「于是任一命中就发请求」**。



**看「`RestUtils.REST_MASTER_TIMEOUT_DEFAULT` 作为兜底值」**：缺少时用它。

**看「于是 `Objects.requireNonNullElse` 把 `null` 变成默认值」**。



**看「`new TaskId(clusterService.localNode().getId(), task.getId())`」**：两个实参。

**看「于是 `TaskId` 由节点 id 与任务 id 拼成」**。



**看「`SubscribableListener.newForked(l -> {...})`」**：建 fork。

**看「于是 lambda 里的 `l` 是回调、最后被 `execute` 或 `onResponse` 用」**。



**看「`new NodesStatsResponse(clusterService.getClusterName(), ..., failures)`」**：三实参。

**看「于是 `failures` 原样透传」**。



**看「`andThenApply(getAllocationStatsResponse -> new NodesStatsResponse(...))`」**：链式。

**看「于是它在拿到上下文结果后才构造响应」**。



**看「`.addListener(listener)` 挂在 `andThenApply` 之后」**：最后一个调用。

**看「于是结果通过 `listener` 交回调用方」**。



**看「`NodeStatsRequest.createTask` 里匿名 `CancellableTask` 的描述实参是空串 `""`」**：空串。

**看「于是描述不在构造时给、而是由 `getDescription` 动态拼」**。



**看「`writeTo` 先把 `super.writeTo(out)` 调了」**：先父类。

**看「于是 `nodesStatsRequestParameters.writeTo(out)` 跟在后面」**。



**看「`ParentTaskAssigningClient` 的构造器收三个实参」**：`client`、`clusterService.localNode()`、`task`。

**看「于是父任务被指派到这个子客户端」**。



**看「`.execute(TransportGetAllocationStatsAction.TYPE, new Request(...), l)`」**：三个实参。

**看「于是它把 `l` 当回调传进去」**。



**看「`if (metrics.contains(Metric.FS) || metrics.contains(Metric.ALLOCATIONS))`」**：条件。

**看「于是这个 `if` 决定发不发问 master 的请求」**。



**看「`createActionContext` 里 `final` 类修饰符在返回值里出现」**：泛型。

**看「于是返回类型是 `SubscribableListener<TransportGetAllocationStatsAction.Response>`」**。



**看「`new ParentTaskAssigningClient(client, clusterService.localNode(), task)`」**：三参。

**看「于是它只在这一处构造」**。



**看「`NodeStatsRequest` 的 `getNodesStatsRequestParameters()` 返回 `nodesStatsRequestParameters` 字段」**：一共一个 getter。

**看「于是 `nodeOperation` 就用它拿到指标」**。



**看「`nodeService.stats(...)` 的返回值直接用 `return` 返回」**：没有中间变量。

**看「于是 `nodeOperation` 里就只有一句 `return`」**。


看一次完整的「先取分配统计、再合并」路径：请求里打开了 `FS` 与 `ALLOCATIONS`。

1. `nodeOperation` 在每个节点上跑：它读 `nodesStatsRequestParameters.requestedMetrics()`，把十六个 `metrics.contains(...)` 布尔交给 `nodeService.stats(...)`，得到这个节点自己的 `NodeStats`（各块按开关决定是不是 `null`）。
2. `createActionContext` 同时发起第二件事：只要指标里含 `FS` 或 `ALLOCATIONS`，就通过 `ParentTaskAssigningClient` 向 `TransportGetAllocationStatsAction.TYPE` 发一次请求，拿到 `Response`；否则直接 `l.onResponse(null)`。
3. `newResponseAsync` 等两件事都回来。它看 `actionContext`：是 `null` 就直接用原来那组 `responses`；非 `null` 就走 `merge`。
4. `merge` 对每个 `NodeStats` 调 `withNodeAllocationStats(allocationStats.get(response.getNode().getId()), masterThresholdSettings)`：按节点 id 从 Map 里取该节点的分配统计，并把主节点那套磁盘水位设置带进去重算 `fs` 的生效水位。取不到时该参数就是 `null`，`NodeStats` 内部按缺省处理。
5. `NodesStatsResponse` 用合并后的列表与 `failures` 构造出来，交给 `addListener(listener)`。

顺带一提：`newNodeResponse` 里有一句断言，说明在传输线程上反序列化节点统计太贵，所以读侧总会换到其它线程去。

`nodeOperation` 内部则按 `request` 的十四个布尔逐个 `if` 调 `nodeService.stats(...)`，没开的块是 `null`。同步的 `nodeOperation` 才是真正的实现，`nodeOperationAsync` 不存在在这里。

## 关键取舍

- **`public class`、五个类型实参。** 最后一个实参是 `SubscribableListener<TransportGetAllocationStatsAction.Response>`；代价是「泛型声明很长」。
- **`TYPE` 是 `new ActionType<>("cluster:monitor/nodes/stats")`。** 动作名固定；代价是「字面量写死」。
- **两个字段都 `private final`。** 构造器赋值；代价是「本页看不到别的状态」。
- **构造器 `@Inject`、六参。** 四个传 `super`、两个存字段；代价是「`NodeStatsRequest::new` 以方法引用传入」。
- **执行器用 `MANAGEMENT` 名字的线程池。** 与「管理类」请求同池；代价是「本页不解释为何选它」。
- **`createActionContext` 先看 `FS` 或 `ALLOCATIONS`。** 任一出现就问 master；代价是「`FS` 也触发一次远端调用」。
- **`timeout` 用 `Objects.requireNonNullElse(request.timeout(), RestUtils.REST_MASTER_TIMEOUT_DEFAULT)`。** 缺省值兜底；代价是「依赖 `RestUtils` 的常量」。
- **无指标时 `l.onResponse(null)`。** 下游要判 `null`；代价是「`newResponseAsync` 里有三目」。
- **`newResponse` 直接抛异常。** 强制走异步版；代价是「同步方法名还在」。
- **`merge` 是 `private static`。** 无状态、按 id 取值；代价是「取不到是 `null`、由 `withNodeAllocationStats` 决定」。
- **`newNodeResponse` 先断言不在 transport 线程。** 反序列化太重；代价是「依赖 `Transports.assertNotTransportThread`」。
- **`nodeOperation` 只传十五个 `contains`。** `ALLOCATIONS` 不在本地算；代价是「要对照 `createActionContext` 才明白」。
- **内部类 `NodeStatsRequest` 的包级构造器直接持有原参数对象。** 不拷贝；代价是「两个构造器一个 `public` 一个包级」。


**`package` 是 `org.elasticsearch.action.admin.cluster.node.stats`**。


**`TYPE` 的动作名是 `"cluster:monitor/nodes/stats"`、构造器里传 `TYPE.name()`**。


**这个类里没有奇怪的标记、只有普通的 Java 写法**。


**`var` 在这个类里出现三次：`createActionContext` 里一次、`nodeOperation` 里两次**。


**`@Override` 在文件里出现九次：本类六处、匿名 `CancellableTask` 一处、内部类 `NodeStatsRequest` 两处（`createTask` 与 `writeTo`）**。


**`merge` 里 `allocationStats.get(...)` 的键是 `response.getNode().getId()`**。


**构造器里用的是 `threadPool.executor(ThreadPool.Names.MANAGEMENT)`、选的就是 `MANAGEMENT` 这个线程池**。


**`merge` 最后一步是 `.toList()`、它返回的是不可变列表**。


**`newNodeResponse` 先 `assert Transports.assertNotTransportThread(...)`、然后再 `return new NodeStats(in)`**。


**`NodeStatsRequest` 的 `StreamInput` 构造器先 `super(in)`、然后再建 `new NodesStatsRequestParameters(in)`**。


**`merge` 里那个 `.map(...)` 是一行 lambda、没用 `for` 循环**。


**`response.getNode().getId()` 仅在 `merge` 那一处出现、它对每个 `NodeStats` 各取一次**。

## 边界与常见误解

- **`createActionContext` 在 `metrics.contains(Metric.FS) || metrics.contains(Metric.ALLOCATIONS)` 时才执行远端请求；否则 `l.onResponse(null)`。**
- **`newResponse` 抛 `UnsupportedOperationException("use newResponseAsync instead")`。**
- **`merge` 按 `response.getNode().getId()` 去 `allocationStats` 里取 `NodeAllocationStats`、再把 `masterThresholdSettings` 一起交给 `withNodeAllocationStats`。**
- **`nodeOperation` 里 `metrics.contains(...)` 一共十五个、`ALLOCATIONS` 不在内。**
- **`newNodeResponse` 的断言是 `Transports.assertNotTransportThread("deserializing node stats is too expensive for a transport thread")`。**
- **`nodeOperation` 的断言是 `assert task instanceof CancellableTask`。**
- **内部类 `NodeStatsRequest` 的 `createTask` 里描述格式是 `"metrics=%s, flags=%s"`。**
- **`NodeStatsRequest` 的包级构造器直接存 `request.getNodesStatsRequestParameters()`、不拷贝。**

- **第一张表十六行、第二张表十七行、第三张表十一行。**
- **`nodeService.stats` 的实参是 17 个：`indices()`、`includeShardsStats()` 加十五个 `metrics.contains(...)`。**
- **构造器里 `threadPool.executor(ThreadPool.Names.MANAGEMENT)` 作为 `super` 的第六个实参。**
- **第一张表第十二行 `ADAPTIVE_SELECTION` 也传了。**
- **`FS` 与 `ALLOCATIONS` 是「或」的关系、任一命中就 `execute`。**
- **本页也不去说 `ParentTaskAssigningClient` 到底起什么作用。**
- **第一张表第十六行 `ALLOCATIONS` 是唯一一个「否」；其余十五个都是「是」。**
- **`request.timeout()` 为 `null` 时用 `RestUtils.REST_MASTER_TIMEOUT_DEFAULT`。**
- **本页也不去说 `REST_MASTER_TIMEOUT_DEFAULT` 这个常量的数值。**
- **第二张表前两行是 `indices()` 与 `includeShardsStats()`、不是布尔。**
- **`TaskId` 的两个实参是 `clusterService.localNode().getId()` 与 `task.getId()`。**
- **本页也不去说 `TaskId` 的构造器长什么样子。**
- **`createActionContext` 用 `SubscribableListener.newForked(l -> ...)` 建一个 fork、lambda 里最后调 `execute(..., l)` 或 `l.onResponse(null)`。**
- **第二张表最后一行 `REPOSITORIES` 是 `nodeService.stats` 的第 17 个实参。**
- **本页也不去说 `SubscribableListener.newForked` 的实现。**
- **`merge` 是本类唯一的 `private static` 方法。**
- **`new NodesStatsResponse(...)` 的三个实参是 `clusterService.getClusterName()`、合并后的节点列表、`failures`。**
- **本页也不去说 `getClusterName()` 到底返回什么。**
- **`newResponseAsync` 里响应的构造是在 `andThenApply` 的 lambda 里做的。**
- **`TYPE` 是 `public static final`、`nodeService` 与 `client` 是 `private final`。**
- **本页也不去说 `ActionType` 的构造器有哪几个参数。**
- **`newResponseAsync` 的整条链以 `.addListener(listener)` 收尾。**
- **第一张表第八、九行是 `BREAKER` 与 `SCRIPT`、都是「是」。**
- **本页也不去说 `ActionListener` 的回调有什么约定。**
- **匿名 `CancellableTask` 的 `getDescription()` 在每次调用时才拼字符串。**
- **第二张表第三行起是 `OS`、`PROCESS` 等十五个 `contains`。**
- **本页也不去说 `CancellableTask` 的构造器各实参都是什么意思。**
- **`NodeStatsRequest.writeTo` 先 `super.writeTo(out)`、再 `nodesStatsRequestParameters.writeTo(out)`。**
- **第二张表第 3 到第 17 行一共十五行、全是 `metrics.contains(...)`。**
- **本页也不去说 `AbstractTransportRequest.writeTo` 具体做了些什么。**
- **第一张表第五、六行是 `FS` 与 `TRANSPORT`、都是「是」。**
- **`new ParentTaskAssigningClient(client, clusterService.localNode(), task)` 的三个实参依次是客户端、本地节点、任务。**
- **本页也不去说 `ParentTaskAssigningClient` 的其它方法。**
- **`ParentTaskAssigningClient.execute` 的最后一个实参是 `l`（回调）。**
- **本页也不去说 `execute` 这个方法的返回类型是什么。**
- **本页读了 `TransportNodesStatsAction` 这一个类。**

## 源码落点

- [类声明、`TYPE` 与两个字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/TransportNodesStatsAction.java#L46-L56)：五个类型实参。
- [构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/TransportNodesStatsAction.java#L58-L77)：`@Inject`、六个形参、`super(...)`。
- [`newResponse`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/TransportNodesStatsAction.java#L79-L83)：`assert false` 与 `UnsupportedOperationException`。
- [`createActionContext`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/TransportNodesStatsAction.java#L85-L103)：`newForked`、`FS`/`ALLOCATIONS` 判断、`l.onResponse(null)`。
- [`newResponseAsync`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/TransportNodesStatsAction.java#L105-L130)：`andThenApply`、三目、`addListener`。
- [`merge`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/TransportNodesStatsAction.java#L132-L140)：`private static`、`withNodeAllocationStats`。
- [`newNodeRequest` 与 `newNodeResponse`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/TransportNodesStatsAction.java#L142-L151)：`assert Transports.assertNotTransportThread(...)`。
- [`nodeOperation`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/TransportNodesStatsAction.java#L153-L179)：`assert task instanceof CancellableTask`、十五个 `contains`。
- [内部类 `NodeStatsRequest` 的字段与两个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/TransportNodesStatsAction.java#L181-L192)：`AbstractTransportRequest` 子类。
- [`createTask`、`writeTo`、getter](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/TransportNodesStatsAction.java#L194-L216)：匿名 `CancellableTask`、`getDescription`、委托 `writeTo`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/TransportNodesStatsAction.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `TransportNodesStatsAction`：218 行、五个类型实参、`FS`/`ALLOCATIONS` 触发先问 master、`newResponseAsync` 合并分配统计、`nodeOperation` 只传十五个布尔、`newNodeResponse` 先断言不在 transport 线程。需要记住三条边界——**`newResponse` 抛异常、只能走异步版**、**`merge` 取不到分配统计时传 `null`、怎么处理看 `withNodeAllocationStats`**、**内部类 `NodeStatsRequest` 的包级构造器不拷贝参数对象**。
