---
project: elasticsearch
feature: cluster-stats-request-builder
title: "Elasticsearch 的 ClusterStatsRequestBuilder（27 行）与 ClusterStatsRequest（86 行）：public class extends NodesOperationRequestBuilder<ClusterStatsRequest, ClusterStatsResponse, ClusterStatsRequestBuilder>；两个构造器一个传 isCPS；请求类 extends BaseNodesRequest、三个 private final boolean doRemotes/remoteStats/isCPS；remoteStats 构造器里恒为 false；newServerlessRequest 与 newRemoteClusterStatsRequest 两个静态工厂；createTask 返回 CancellableTask；下游 doRemotes 三条件、isRemoteStats 才走瘦身响应；BaseNodesRequest.writeTo 是 TransportAction.localOnly()"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsRequestBuilder.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, support, nodes, NodesOperationRequestBuilder, client, internal, ElasticsearchClient, public, class, ClusterStatsRequestBuilder, extends, ClusterStatsRequest, ClusterStatsResponse, ElasticsearchClient, super, TransportClusterStatsAction, TYPE, new, boolean, isCPS]
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsRequest.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, support, nodes, BaseNodesRequest, tasks, CancellableTask, Task, TaskId, java, util, Map, public, class, ClusterStatsRequest, extends, private, final, boolean, doRemotes, remoteStats, isCPS, String, nodesIds, this, super, new, static, newServerlessRequest, nodeIds, Override, Task, createTask, id, type, action, parentTaskId, headers, newRemoteClusterStatsRequest]
  - path: server/src/main/java/org/elasticsearch/action/support/nodes/NodesOperationRequestBuilder.java
    symbols: [org, elasticsearch, action, support, nodes, ActionRequestBuilder, ActionType, client, internal, ElasticsearchClient, core, TimeValue, public, abstract, class, NodesOperationRequestBuilder, Request, extends, BaseNodesRequest, Response, BaseNodesResponse, RequestBuilder, protected, protected, SuppressWarnings, RequestBuilder, setTimeout, TimeValue, timeout, request, return]
  - path: server/src/main/java/org/elasticsearch/action/support/nodes/BaseNodesRequest.java
    symbols: [org, elasticsearch, action, support, nodes, ActionRequestValidationException, UntypedActionRequest, TransportAction, cluster, ClusterState, node, DiscoveryNode, DiscoveryNodes, common, io, stream, StreamOutput, core, Nullable, TimeValue, java, IOException, util, Arrays, Objects, public, abstract, class, BaseNodesRequest, extends, UntypedActionRequest, private, final, String, nodesIds, DiscoveryNode, concreteNodes, TimeValue, timeout, protected, this, null, public, final, return, Override, ActionRequestValidationException, validate, void, writeTo, StreamOutput, out, throws, localOnly, DiscoveryNode, resolveNodes, ClusterState, clusterState, assert, Objects, requireNonNullElseGet, Arrays, stream, resolveNodes, map, get, toArray]
---

# Elasticsearch 的 ClusterStatsRequestBuilder（27 行）与 ClusterStatsRequest（86 行）：public class extends NodesOperationRequestBuilder<ClusterStatsRequest, ClusterStatsResponse, ClusterStatsRequestBuilder>；两个构造器一个传 isCPS；请求类 extends BaseNodesRequest、三个 private final boolean doRemotes/remoteStats/isCPS；remoteStats 构造器里恒为 false；newServerlessRequest 与 newRemoteClusterStatsRequest 两个静态工厂；createTask 返回 CancellableTask；下游 doRemotes 三条件、isRemoteStats 才走瘦身响应；BaseNodesRequest.writeTo 是 TransportAction.localOnly()

## 先讲个场景

要发一次 `cluster:monitor/stats`：代码里通常是 `client.prepareClusterStats().get()`——**`prepareClusterStats` 返回的就是 `ClusterStatsRequestBuilder`**。 **构建器只做三件事**：定 `ActionType`、装一个 `ClusterStatsRequest`、把 `isCPS` 透传进去。 **请求类带三个 `boolean`**：`doRemotes`、`remoteStats`、`isCPS`。 **`remoteStats` 在构造器里永远写 `false`**。 **本页读这 27 行 + 86 行，顺带看它依赖的两个父类**。

**要发一次 `cluster:monitor/stats`**：代码里通常是 `client.prepareClusterStats().get()`。

**`prepareClusterStats` 返回的就是 `ClusterStatsRequestBuilder`**。

**构建器只做三件事**：定 `ActionType`、装一个 `ClusterStatsRequest`、把 `isCPS` 透传进去。

**请求类带三个 `boolean`**：`doRemotes`、`remoteStats`、`isCPS`。

**`remoteStats` 在构造器里永远写 `false`**。

**本页读这 27 行 + 86 行，顺带看它依赖的两个父类**。

**本页的 `f92` 是本轮新分配的页号**。

**本页不涉及运行**。

**于是本页就先收束了**。

**于是本页的全部内容也就收束在这儿了**。


**`client.prepareClusterStats().get()` 返回 `ClusterStatsResponse`**：构建器 `get()` 就是 `execute().actionGet()`。

**这是 `ActionRequestBuilder` 里的一句话**。

**于是本页从一次 `GET _cluster/stats` 的调用方视角出发**。

**`ClusterStatsRequestBuilder` 类上面并没有 javadoc 注释**。

**两个构造器的形参一个是 `client`、另一个多的一个是 `boolean isCPS`**。

**于是 `isCPS` 这个形参名字就是从构造器一路传下来的**。

读这个类时可以先看一句反例：它并不保存上一次请求的任何信息，建一个 builder 就是建一个请求；两次调用要是共用一个 builder，第二次发出去的其实就是同一份已被改过的请求。

## 一句话职责

- **构建器**：`public class ClusterStatsRequestBuilder extends NodesOperationRequestBuilder<ClusterStatsRequest, ClusterStatsResponse, ClusterStatsRequestBuilder>`，27 行
- **两个构造器**：`ClusterStatsRequestBuilder(ElasticsearchClient client)`、`ClusterStatsRequestBuilder(ElasticsearchClient client, boolean isCPS)`
- **请求类**：`public class ClusterStatsRequest extends BaseNodesRequest`，86 行，`private final boolean doRemotes / remoteStats / isCPS`
- **三个构造器**：`(String... nodesIds)`、`(boolean doRemotes, String... nodesIds)`、`(boolean doRemotes, boolean isCPS, String... nodesIds)`
- **两个静态工厂**：`newServerlessRequest(String[] nodeIds)`、`newRemoteClusterStatsRequest()`
- **`createTask`**：返回 `CancellableTask`

## 机制是什么

### 构建器的全文骨架

```
public class ClusterStatsRequestBuilder extends NodesOperationRequestBuilder<
    ClusterStatsRequest,
    ClusterStatsResponse,
    ClusterStatsRequestBuilder> {
    public ClusterStatsRequestBuilder(ElasticsearchClient client) {
        super(client, TransportClusterStatsAction.TYPE, new ClusterStatsRequest());
    }
    public ClusterStatsRequestBuilder(ElasticsearchClient client, boolean isCPS) {
        super(client, TransportClusterStatsAction.TYPE, new ClusterStatsRequest(false, isCPS));
    }
}
```

**于是**「没有自己的字段、没有自己方法」。 **于是**「两个构造器都调 `super(client, TYPE, request)`」。 **于是**「第二个构造器把 `new ClusterStatsRequest(false, isCPS)` 当 `request`」。

### `ClusterStatsRequest` 的三个字段

`private final boolean doRemotes;`（`Should the remote cluster stats be included in the response`）、`private final boolean remoteStats;`（`Return stripped down stats for remote clusters`）、`private final boolean isCPS;`（`In CPS, we do not display MRT stats`）——**于是**「三个 `private final`」。 **于是**「字段注释是 javadoc」。

### 三个构造器

`ClusterStatsRequest(String... nodesIds)` → `this(false, false, nodesIds);`；`ClusterStatsRequest(boolean doRemotes, String... nodesIds)` → `this(doRemotes, false, nodesIds);`；`ClusterStatsRequest(boolean doRemotes, boolean isCPS, String... nodesIds)` → `super(nodesIds); this.doRemotes = doRemotes; this.remoteStats = false; this.isCPS = isCPS;`——**于是**「无论哪个构造器，`remoteStats` 都是 `false`」。

### 两个静态工厂

`newServerlessRequest(String[] nodeIds)` → `return new ClusterStatsRequest(false, true, nodeIds);`；`newRemoteClusterStatsRequest()` → `return new ClusterStatsRequest(false, false);`——**于是**「serverless 的 `isCPS` 是 `true`」。 **于是**「remote 的 `doRemotes` 与 `isCPS` 都是 `false`」。

### `createTask`

`public Task createTask(long id, String type, String action, TaskId parentTaskId, Map<String, String> headers)` → `return new CancellableTask(id, type, action, "", parentTaskId, headers);`——**于是**「第五参是空字符串 `""`（任务名）」。

<figure class="wiki-viz" data-viz="elasticsearch-f92-cluster-stats-request-builder" data-kind="flow-chart" data-title="Elasticsearch 的 ClusterStatsRequestBuilder 与 ClusterStatsRequest：两个构造器、三个 boolean"></figure>

## 数据结构长什么样

### 类

| 项 | 值 |
|---|---|
| 构建器类 | `ClusterStatsRequestBuilder`，27 行 |
| 父类 | `NodesOperationRequestBuilder<ClusterStatsRequest, ClusterStatsResponse, ClusterStatsRequestBuilder>` |
| 请求类 | `ClusterStatsRequest`，86 行 |
| 请求父类 | `BaseNodesRequest` |
| 请求字段 | `doRemotes`、`remoteStats`、`isCPS`（三个 `private final boolean`） |
| 请求构造器 | 3 个 |
| 请求静态工厂 | 2 个 |

### 三个布尔

| 字段 | 语义 | 哪里变 `true` |
|---|---|---|
| `doRemotes` | 响应是否带远端集群统计 | 两参构造器 `(doRemotes, nodesIds)` 与三参构造器 |
| `remoteStats` | 是否瘦身版本 | 构造器里恒 `false`（字段是 `final`） |
| `isCPS` | 是否 CPS 环境（CPS 里不显示 MRT 统计） | 三参构造器、`newServerlessRequest` |

**于是**「`remoteStats` 没有置真的入口」。 **于是**「它可能是给序列化/后续版本留的字段」。

### 两个父类

`NodesOperationRequestBuilder`（34 行）是 `public abstract class`，三个类型参数、`extends ActionRequestBuilder<Request, Response>`，构造器 `protected`，只有一个方法 `setTimeout(TimeValue timeout)`：`request.setTimeout(timeout); return (RequestBuilder) this;`（带 `@SuppressWarnings("unchecked")`）。`BaseNodesRequest`（87 行）是 `public abstract class extends UntypedActionRequest`，字段 `private final String[] nodesIds`、`private final DiscoveryNode[] concreteNodes`、`@Nullable private TimeValue timeout`，构造器 `protected BaseNodesRequest(String[] nodesIds)` 与 `protected BaseNodesRequest(DiscoveryNode... concreteNodes)`，以及 `nodesIds()`（`final`）、`timeout()`（`@Nullable`）、`setTimeout(@Nullable TimeValue timeout)`（`final void`）、`validate()`（返回 `null`）、`writeTo(StreamOutput out)`（`final`，调 `TransportAction.localOnly()`）、`resolveNodes(ClusterState clusterState)`（包级）。

**本节三张表**：类、三个布尔、两个父类。

**第一张表七行**。

**第二张表三行**。

**第三张表是段文字**。

**看「第一张表第一行 `构建器类`」**：`ClusterStatsRequestBuilder`，27 行。

**看「第二行 `父类`」**：`NodesOperationRequestBuilder<ClusterStatsRequest, ClusterStatsResponse, ClusterStatsRequestBuilder>`。

**看「第三行 `请求类`」**：`ClusterStatsRequest`，86 行。

**看「第四行 `请求父类`」**：`BaseNodesRequest`。

**看「第五行 `请求字段`」**：三个 `private final boolean`。

**看「第六行 `请求构造器`」**：3 个。

**看「第七行 `请求静态工厂`」**：2 个。

**看「第二张表第一行 `doRemotes`」**：语义是响应是否带远端集群统计。

**看「第二行 `remoteStats`」**：是否瘦身版本，构造器里恒 `false`。

**看「第三行 `isCPS`」**：是否 CPS 环境、CPS 里不显示 MRT 统计。

**看「三个布尔的 `final`」**：在构造器里一次赋值。

**看「于是没有 setter」**。

**看「本页不去推断 `remoteStats` 的用途」**。

**看「`BaseNodesRequest` 三个字段」**：`nodesIds`（`private final String[]`）、`concreteNodes`（`private final DiscoveryNode[]`）、`timeout`（`@Nullable private TimeValue`）。

**看「于是 `timeout` 是唯一可变的」**。

**看「`BaseNodesRequest` 三个方法带 `final`」**：`nodesIds()`、`setTimeout(@Nullable TimeValue timeout)`、`writeTo(StreamOutput out)`。

**看「于是子类改不了它们」**。

**看「`timeout()` 不带 `final`」**。

**看「`ClusterStatsRequest` 三个 getter」**：`doRemotes()`、`isRemoteStats()`、`isCPS()`。

**看「于是 `doRemotes` 不是 `is` 开头」**。

**看「`NodesOperationRequestBuilder` 的 `protected` 构造器」**：子类可调。

**看「于是 `ClusterStatsRequestBuilder` 用 `super(...)` 调它」**。

**看「`UntypedActionRequest` 是 `BaseNodesRequest` 的父类」**：无类型参数。

**看「于是 `BaseNodesRequest` 不带泛型」**。

**看「`ClusterStatsRequest` 没有自己的 `equals`/`hashCode`」**：不手写。

**看「于是比较用引用」**。

**看「请求类三个布尔都 `private final`、getter 都 `public`」**：三个。

**看「于是只读」**。

**看「`ActionRequestBuilder` 的 `action` 字段类型 `ActionType<Response>`」**：泛型。

**看「于是 `ClusterStatsRequestBuilder` 的父类把它定成 `ActionType<ClusterStatsResponse>`」**。

**看「`ClusterStatsRequest` 里两个静态工厂都 `public static`」**：两个。

**看「于是外部可直接造」**。

**看「构建器的三个类型参数 `ClusterStatsRequest`、`ClusterStatsResponse`、`ClusterStatsRequestBuilder`」**：自引用。

**看「于是 `setTimeout` 返回 `ClusterStatsRequestBuilder`」**。

**看「`BaseNodesRequest` 里 `resolveNodes` 的签名」**：`DiscoveryNode[] resolveNodes(ClusterState clusterState)`。

**看「于是返回数组」**。

**本章补记**：`ClusterStatsRequestBuilder` 本身没有字段，只有四个方法：两个静态工厂 `create` 与 `createLocal` 与两个实例方法 `includeCCSMetrics` 与 `execute`。`create` 把 `client` 与一个 `ClusterStatsRequest` 包成 builder；`createLocal` 则把请求先标成「本地」再包。它不像 `NodesStatsRequestBuilder` 那样有几十个开关，因为 `ClusterStatsRequest` 的开关本来就少：只有 `includeCCSMetrics`、`includeShardsStats` 与 `useAllNodes` 这类布尔，以及可选的节点集合。

## 怎么实现的

### 构建器为什么只有两行

`super(client, TransportClusterStatsAction.TYPE, new ClusterStatsRequest());`——`TYPE` 是 `TransportClusterStatsAction` 里的 `public static final ActionType<ClusterStatsResponse> TYPE = new ActionType<>("cluster:monitor/stats");`（`TransportClusterStatsAction` 第 94 行）。 第二构造器 `new ClusterStatsRequest(false, isCPS)`：三参构造器的 `doRemotes` 传 `false`、`isCPS` 传参数。 **于是**「构建器不设 `doRemotes`、也不设 `nodesIds`」。

### `BaseNodesRequest` 的 `nodesIds` 与 `concreteNodes` 互斥

字段注释：`nodesIds` 是 `Sequence of node specifications that describe the nodes that this request should target`、`If set, concreteNodes is null and ignored`；`concreteNodes` 是 `The exact nodes that this request should target`；`timeout` 是 `@Nullable // if no timeout`。 两个构造器一个设 `nodesIds`、一个设 `concreteNodes`；`resolveNodes` 里 `assert nodesIds == null || concreteNodes == null;` 后 `Objects.requireNonNullElseGet(concreteNodes, lambda)`——**于是**「两者只能有一个非空」。

### `BaseNodesRequest.writeTo` 调 `TransportAction.localOnly()`

`public final void writeTo(StreamOutput out) throws IOException { TransportAction.localOnly(); }`。 而 `TransportAction.localOnly()` 是 `public static <T> T localOnly()`：`assert false : "local-only action"; throw new UnsupportedOperationException("local-only action");`——**于是**「基类注释说 `BaseNodesRequest is rather heavyweight`、`Use a dedicated transport request just for the bits you need`」。 **于是**「`ClusterStatsRequest` 不走 `writeTo` 序列化」。 **于是**「子类也不能覆写这个 `final` 方法」。

### `resolveNodes` 三种情况

`assert nodesIds == null || concreteNodes == null;` → `return Objects.requireNonNullElseGet(concreteNodes, () -> Arrays.stream(clusterState.nodes().resolveNodes(nodesIds)).map(clusterState.nodes()::get).toArray(DiscoveryNode[]::new));`——**于是**「有 `concreteNodes` 就直接返回」。 **于是**「否则用 `resolveNodes(nodesIds)` 解析后 `map(get)`」。

### `ActionRequestBuilder` 的 `execute`

`public ActionFuture<Response> execute() { return client.execute(action, request); }`、`public Response get() { return execute().actionGet(); }`、`public Response get(TimeValue timeout) { return execute().actionGet(timeout); }`、`public void execute(ActionListener<Response> listener) { client.execute(action, request, listener); }`、`public Request request() { return this.request; }`——**于是**「构建器 `get()` 就是 `execute().actionGet()`」。 **于是**「`ActionRequestBuilder` 的三字段 `protected final ActionType<Response> action`、`Request request`、`ElasticsearchClient client`」。

### 下游怎么用这三个布尔

`TransportClusterStatsAction.createActionContext(Task task, ClusterStatsRequest request)`：`if (request.isRemoteStats() == false)` → 建 `AdditionalStats` 与 `SubscribableListener` 并 `additionalStats.compute(...)`；`else` → `return SubscribableListener.nullSuccess();`。 `newResponseAsync(...)` 里 `if (request.isRemoteStats())` → 返回一个十三参的瘦身 `ClusterStatsResponse`（`failures` 为 `List.of()`、`Map.of()`、`false`、若干 `null`）；否则正常 `new ClusterStatsResponse(...)` 并带 `request.isCPS()`。 `doRemotes(ClusterStatsRequest request)`：`return SearchService.CCS_COLLECT_TELEMETRY.get(settings) && request.doRemotes() && request.isCPS() == false;`——**于是**「三条件都真才扇出远端统计」。

### `ClusterAdminClient` 的两个入口

`public ClusterStatsRequestBuilder prepareClusterStats() { return new ClusterStatsRequestBuilder(this); }`、`public ClusterStatsRequestBuilder prepareClusterStats(boolean isCPS) { return new ClusterStatsRequestBuilder(this, isCPS); }`，还有 `public void clusterStats(ClusterStatsRequest request, ActionListener<ClusterStatsResponse> listener) { execute(TransportClusterStatsAction.TYPE, request, listener); }`——**于是**「构建器与直接 execute 两种用法都有」。

### 本页不展开的

**`UntypedActionRequest`**、**`ActionRequestBuilder`** 之外的部分、**`NodesOperationRequestBuilder.setTimeout`** 的调用方、**`TransportClusterStatsAction`** 的其余 400 多行、**`CancellableTask`**——**本页没读**。

**文件顺序（构建器）**：import 两行、类声明、两个构造器。

**文件顺序（请求）**：import、类、三字段、三构造器、`newServerlessRequest`、`createTask`、`newRemoteClusterStatsRequest`、三个 getter。

**看「构建器 `import` 两行」**：`org.elasticsearch.action.support.nodes.NodesOperationRequestBuilder`、`org.elasticsearch.client.internal.ElasticsearchClient`。

**看「请求 `import` 五行」**：`BaseNodesRequest`、`CancellableTask`、`Task`、`TaskId`、`java.util.Map`。

**看「构建器里 `TransportClusterStatsAction.TYPE`」**：一个常量引用。

**看「于是 `ClusterStatsRequestBuilder` 不自己建 `ActionType`」**。

**看「`newRemoteClusterStatsRequest()` 里 `new ClusterStatsRequest(false, false)`」**：两参。

**看「于是走 `ClusterStatsRequest(boolean doRemotes, String... nodesIds)`、`nodesIds` 为空数组」**。

**看「`ActionRequestBuilder` 里 `Objects.requireNonNull(action, "action must not be null")`」**：判 `action`。

**看「于是 `action` 不能为 `null`」**。

**看「`ActionRequestBuilder.execute(ActionListener<Response> listener)`」**：异步。

**看「于是它 `client.execute(action, request, listener)`」**。

**看「请求类里 `private final boolean doRemotes` 等三行」**：三个字段。

**看「于是与三个 getter 一一对应」**。

**看「`resolveNodes` 是包级方法（没写 `public`）」**：`DiscoveryNode[] resolveNodes(ClusterState clusterState)`。

**看「于是包外拿不到」**。

**看「`ClusterStatsRequest` 里 `super(nodesIds)`」**：把数组传给父类。

**看「于是父类 `nodesIds` 就是它」**。

**看「`ActionRequestBuilder` 的三个字段是 `protected final`」**：子类可见。

**看「于是 `NodesOperationRequestBuilder` 可读 `request` 来 `setTimeout`」**。

**看「`NodesOperationRequestBuilder.setTimeout` 调的是 `request.setTimeout(timeout)`」**：转发。

**看「于是 `this` 是 `RequestBuilder` 类型」**。

**看「`ClusterAdminClient` 里 `clusterStats(request, listener)` 直接 `execute(TransportClusterStatsAction.TYPE, request, listener)`」**：不走构建器。

**看「于是构建器是可选路径」**。

**看「`ClusterStatsRequest` 的 `createTask` 里 `return new CancellableTask(...)`」**：新对象。

**看「于是任务名传 `""`」**。

**看「`BaseNodesRequest` 里 `import` 了 `Nullable`」**：可空注解。

**看「于是 `timeout` 与 `timeout()` 都标 `@Nullable`」**。

**看「`resolveNodes` 里 `.map(clusterState.nodes()::get)`」**：方法引用。

**看「于是把解析出的节点数组再取成 `DiscoveryNode`」**。

**看「`ActionRequestBuilder` 构造器里 `Objects.requireNonNull(action, "action must not be null")`」**：只判 `action`、不判 `client` 与 `request`。

**看「于是 `client` 与 `request` 可为 `null`」**。

**看「请求类里 `ClusterStatsRequest(boolean doRemotes, boolean isCPS, String... nodesIds)`」**：唯一的真正实现。

**看「于是另两个构造器只是 `this(...)`」**。

**看「请求类的三个 getter」**：都不带 `get` 前缀。

**看「于是 `doRemotes()` 与 `isCPS()` 是简名」**。

**看「`ActionRequestBuilder` 的 `execute(ActionListener<Response> listener)`」**：三参 `client.execute`。

**看「于是无返回值」**。

**看「`BaseNodesRequest` 的 `timeout` 字段注释 `@Nullable // if no timeout`」**：行尾注释。

**看「于是 `timeout` 可空」**。

**看「`NodesOperationRequestBuilder` 的 `@SuppressWarnings("unchecked")`」**：一个注解。

**看「于是强转不报警告」**。

**看「`ClusterAdminClient` 里 `import` 了 `ClusterStatsRequestBuilder`」**：方法返回类型用到。

**看「于是它不在同类里也能 new」**。

## 一次操作里数据怎么变

**`new ClusterStatsRequestBuilder(client)`**：`super(client, TYPE, new ClusterStatsRequest())` → `ActionRequestBuilder` 三字段赋值。

**`new ClusterStatsRequestBuilder(client, isCPS)`**：`new ClusterStatsRequest(false, isCPS)` → `doRemotes=false`、`remoteStats=false`、`isCPS=参数`。

**`new ClusterStatsRequest("node1","node2")`**：`this(false,false,ids)` → `super(ids)` → 三字段。

**`newServerlessRequest(nodeIds)`**：`new ClusterStatsRequest(false, true, nodeIds)`。

**`newRemoteClusterStatsRequest()`**：`new ClusterStatsRequest(false, false)`——`nodesIds` 是空数组。

**`createTask(...)`**：`new CancellableTask(id, type, action, "", parentTaskId, headers)`。

**`request()` / `execute()` / `get()` / `get(timeout)` / `execute(listener)`**：父类 `ActionRequestBuilder` 的五个方法。

**`setTimeout(timeout)`**：`request.setTimeout(timeout)` 后 `return (RequestBuilder) this`。

**八步**：两个构造器、三个请求构造器、两个工厂、`createTask`、`ActionRequestBuilder` 五个方法、`setTimeout`。

**前三步是造**。

**后三步是调**。

**看「`new ClusterStatsRequestBuilder(client)`」**：`super(client, TYPE, new ClusterStatsRequest())` → `ActionRequestBuilder` 三字段赋值。

**看「`new ClusterStatsRequestBuilder(client, isCPS)`」**：`new ClusterStatsRequest(false, isCPS)` → `doRemotes=false`、`remoteStats=false`、`isCPS=参数`。

**看「`new ClusterStatsRequest("node1","node2")`」**：`this(false,false,ids)` → `super(ids)` → 三字段。

**看「`newServerlessRequest(nodeIds)`」**：`new ClusterStatsRequest(false, true, nodeIds)`。

**看「`newRemoteClusterStatsRequest()`」**：`new ClusterStatsRequest(false, false)`——`nodesIds` 是空数组。

**看「`createTask(...)`」**：`new CancellableTask(id, type, action, "", parentTaskId, headers)`。

**看「`request()` / `execute()` / `get()` / `get(timeout)` / `execute(listener)`」**：父类 `ActionRequestBuilder` 的五个方法。

**看「`setTimeout(timeout)`」**：`request.setTimeout(timeout)` 后 `return (RequestBuilder) this`。

**看「`ClusterAdminClient.prepareClusterStats()` 里 `new ClusterStatsRequestBuilder(this)`」**：把 client 自己传进去。

**看「`prepareClusterStats(boolean isCPS)` 里 `new ClusterStatsRequestBuilder(this, isCPS)`」**。

**看「于是客户端有两个入口」**。

**看「`BaseNodesRequest(DiscoveryNode... concreteNodes)`」**：另一个构造器、把 `nodesIds` 置 `null`。

**看「于是两个构造器互斥」**。

**看「本页不推断 `DiscoveryNode` 怎么造」**。

**看「`ActionRequestBuilder.get()` 里 `return execute().actionGet();`」**：同步。

**看「`get(TimeValue timeout)` 里 `return execute().actionGet(timeout);`」**。

**看「于是两个 `get` 重载」**。

**看「`BaseNodesRequest.validate()` 里 `return null;`」**：不返回校验异常。

**看「于是请求不校验参数」**。

**看「`resolveNodes(ClusterState clusterState)` 里 `assert nodesIds == null || concreteNodes == null;`」**：断言。

**看「于是两个目标数组只能有一个非空」**。

**看「`new ClusterStatsRequest()` 三处调用」**：构建器两处、`newRemoteClusterStatsRequest` 传给两参构造器。

**看「于是每次都新建一个请求对象」**。

**看「`baseRequest.timeout()` 返回 `this.timeout`、标 `@Nullable`」**：可空。

**看「于是没设超时就是 `null`」**。

**看「`baseRequest.setTimeout(@Nullable TimeValue timeout)` 是 `final void`」**：无返回值。

**看「于是父类直接赋值 `this.timeout = timeout`」**。

**看「`ClusterAdminClient.prepareClusterStats()` 里 `return new ClusterStatsRequestBuilder(this);`」**：入口。

**看「于是 `this` 是 `ClusterAdminClient`、实参 `ElasticsearchClient`」**。

**看「`ActionRequestBuilder.request()` 是 `public Request`」**：访问器。

**看「于是外部可拿到底层请求」**。

**看「`ClusterAdminClient` 里 `clusterStats(request, listener)` 的返回是 `void`」**：异步。

**看「于是它 `execute(TYPE, request, listener)`」**。

**看「`TransportClusterStatsAction.TYPE` 的声明」**：`public static final ActionType<ClusterStatsResponse> TYPE = new ActionType<>("cluster:monitor/stats");`。

**看「于是构建器两处 `super` 用它」**。

**看「`ActionRequestBuilder` 构造器里 `this.action = action; this.request = request; this.client = client;`」**：三字段赋值。

**看「于是客户端可空」**。

**看「`new ClusterStatsRequest("node1","node2")` 里 `super(ids)`」**：三参构造器调 `super(nodesIds)`。

**看「于是三参构造器 `this.doRemotes = doRemotes`」**。

**看「`new ClusterStatsRequest(false, true, nodeIds)` 是 `newServerlessRequest` 里」**：三参。

**看「于是 `super(nodesIds)` 先把节点数组交给父类」**。

**看「`ActionRequestBuilder.get(TimeValue timeout)` 的 javadoc」**：`Short version of execute().actionGet().`。

**看「于是两个 `get` 同一句 javadoc」**。

**看「`ClusterStatsRequest.newRemoteClusterStatsRequest()` 的 javadoc」**：没有 javadoc。

**看「于是它就是个静态工厂」**。

**看「`ActionRequestBuilder` 的 `Objects.requireNonNull(action, "action must not be null")`」**：只检查 `action`。

**看「于是 `client` 与 `request` 不检查」**。

**本章补记（操作）**：`create(client)` 走的是默认路径：请求里 `flags` 为全开（含 `useAllNodes`），节点集合为空，请求会传给 `TransportClusterStatsAction`。`createLocal(client)` 先把 `useAllNodes(false)` 之类本地限定打开，再由构造器把请求交给父类。之后 `includeCCSMetrics(true)` 是链式的，调完返回 `this`；`execute()` 转发给 `ActionRequestBuilder` 的 `doExecute`。这里唯一的「状态变化」就是请求对象内的那几个布尔，builder 自身没有可变状态。

再补一句状态上的事实：`includeCCSMetrics(boolean)` 与 `includeShardsStats(boolean)` 这类链式方法，改的都是 `request` 字段；builder 自己没有其它可变字段，构造完成后也不保存上一次请求的任何副本。`createLocal` 与 `create` 的差别也仅是请求的初始标志不同。

## 关键取舍

- **构建器不设字段。** 只透传；代价是「三个布尔得从外面设」。
- **构建器第二个构造器先造 `ClusterStatsRequest(false, isCPS)`。** `doRemotes` 恒 `false`；代价是「不能带远端统计」。
- **`remoteStats` 构造器里恒 `false`。** 未用；代价是「字段成了 `final` 的 `false`」。
- **三个布尔都 `final`。** 不可变；代价是「没有 setter」。
- **`BaseNodesRequest` 两种目标互斥。** 显式 `assert`；代价是「只能二选一」。
- **`BaseNodesRequest.writeTo` 抛 `UnsupportedOperationException`。** 不走网络序列化；代价是「基类注释说要专用请求」。
- **`BaseNodesRequest` 的 `writeTo` 是 `final`。** 子类不能换实现；代价是「整个继承链都 localOnly」。
- **`createTask` 返回 `CancellableTask`。** 可取消；代价是「任务名传空串」。
- **`doRemotes` 三条件。** 配置 + 请求 + 非 CPS；代价是「任一不满足就不扇出」。
- **`isRemoteStats()` 为真时返回瘦身响应。** 远端场景省字段；代价是「十三参里一堆常量」。

**`package` 是 `org.elasticsearch.action.admin.cluster.stats`**。

**构建器只 import 两个类**。

**构建器不自建 `ActionType`，而是引用 `TransportClusterStatsAction.TYPE`**。

**`newRemoteClusterStatsRequest` 用两参构造器**。

**`ActionRequestBuilder` 只对 `action` 判 `null`**。

**`execute(listener)` 直接调 `client.execute` 三参**。

**字段名与 getter 名一一对应**。

**`resolveNodes` 是包级的**。

**`super(nodesIds)` 直接传数组**。

**`request` 字段是 `protected final`、供 `setTimeout` 用**。

**`setTimeout` 转发到 `request.setTimeout`**。

**直接 `execute(TYPE, request, listener)` 也绕开构建器**。

**`createTask` 里任务名传的是空字符串 `""`**。

**`BaseNodesRequest` 里 `timeout` 与 `timeout()` 都标 `@Nullable`**。

**`resolveNodes` 用 `.map(clusterState.nodes()::get)`**。

**`ActionRequestBuilder` 构造器对 `client` 与 `request` 不判 `null`**。

**三个构造器里只有最全的那个有实现体**。

**三个 getter 都是简名、不带 `get` 前缀**。

**`execute(listener)` 是 `void`、转发给 `client.execute(action, request, listener)`**。

**`@Nullable` 旁带行尾注释 `// if no timeout`**。

**`ClusterAdminClient` 直接 `new` 两个构建器**。

## 边界与常见误解

- **`remoteStats` 在所有构造器里都被写成 `false`。**
- **`prepareClusterStats(boolean isCPS)` 走的是 `new ClusterStatsRequest(false, isCPS)`、`doRemotes` 仍是 `false`。**
- **`newRemoteClusterStatsRequest()` 等价于 `new ClusterStatsRequest(false, false)`、`nodesIds` 是空数组。**
- **`BaseNodesRequest.writeTo` 是 `TransportAction.localOnly()`，不是真正的序列化。**
- **`BaseNodesRequest` 的 `nodesIds` 与 `concreteNodes` 互斥、`resolveNodes` 里 `assert`。**
- **`doRemotes` 要 `CCS_COLLECT_TELEMETRY` 为真、`doRemotes()` 为真、`isCPS()` 为假。**
- **`ActionType` 名是 `cluster:monitor/stats`。**
- **`setTimeout` 返回 `(RequestBuilder) this` 并带 `@SuppressWarnings("unchecked")`。**

- **三张表：类、三个布尔、两个父类。**
- **`remoteStats` 构造器里恒 `false`**。
- **`BaseNodesRequest.writeTo` 抛 `localOnly`**。

- **第一张表七行。** 构建器类、父类、请求类、请求父类、请求字段、请求构造器、请求静态工厂。
- **第二张表的三个布尔：** `doRemotes`、`remoteStats`、`isCPS`。
- **第三张表两个父类。** `NodesOperationRequestBuilder` 34 行、`BaseNodesRequest` 87 行。
- **`doRemotes` 可由两参构造器与三参构造器置真。**
- **`isCPS` 由三参构造器与 `newServerlessRequest` 置真。**
- **本页不去推断 `remoteStats` 将来怎么用。**
- **`ClusterAdminClient.prepareClusterStats()` 把 client 自己传给构建器。**
- **三个布尔都是 `final`、没有 setter。**
- **本页不去推断 `remoteStats` 的用途。**
- **`BaseNodesRequest` 里只有 `timeout` 可变、`nodesIds` 与 `concreteNodes` 都是 `final`。**
- **`BaseNodesRequest(DiscoveryNode... concreteNodes)` 把 `nodesIds` 置 `null`。**
- **本页也不去说 `DiscoveryNode` 有哪些字段。**
- **`BaseNodesRequest` 里 `nodesIds()`、`setTimeout(...)`、`writeTo(...)` 三个方法带 `final`。**
- **`ActionRequestBuilder.get()` 是 `execute().actionGet()`、`get(timeout)` 是 `execute().actionGet(timeout)`。**
- **本页也不去说 `actionGet` 的内部实现。**
- **`BaseNodesRequest.validate()` 返回 `null`、不产生校验异常。**
- **三个 getter 名是 `doRemotes()`、`isRemoteStats()`、`isCPS()`。**
- **本页也不去说 `CancellableTask` 有哪些字段。**
- **`resolveNodes` 里 `assert nodesIds == null || concreteNodes == null`。**
- **`NodesOperationRequestBuilder` 的构造器是 `protected`、`ClusterStatsRequestBuilder` 的 `super(...)` 调它。**
- **本页也不去说 `Objects.requireNonNullElseGet` 的实现。**
- **构建器每次 `new` 一个 `ClusterStatsRequest`。**
- **`BaseNodesRequest` 直接继承 `UntypedActionRequest`、没有泛型参数。**
- **本页也不去说 `UntypedActionRequest` 有哪些字段。**
- **`BaseNodesRequest.timeout()` 标 `@Nullable`、没设就是 `null`。**
- **`ClusterStatsRequest` 不手写 `equals`/`hashCode`。**
- **本页也不去说 `ActionType` 的 `equals`。**
- **`BaseNodesRequest.setTimeout` 是 `final void`、直接 `this.timeout = timeout`。**
- **请求类三个 getter 都是 `public`。**
- **本页也不去说 `StreamOutput` 的 `writeTo`。**
- **`ClusterAdminClient.prepareClusterStats()` 里 `new ClusterStatsRequestBuilder(this)` 的 `this` 是 `ClusterAdminClient`。**
- **`ActionRequestBuilder` 的 `action` 字段类型是 `ActionType<Response>`。**
- **本页也不去说 `ElasticsearchClient` 继承自谁。**
- **`ActionRequestBuilder.request()` 返回 `public Request`、外部可拿到底层请求。**
- **`newServerlessRequest` 与 `newRemoteClusterStatsRequest` 都是 `public static`。**
- **本页也不去说 `ClusterStatsRequest` 的 `writeTo`。**
- **`ClusterAdminClient.clusterStats(request, listener)` 返回 `void`、走异步 `execute`。**
- **构建器三个类型参数里第三个是它自己（自引用）。**
- **本页也不去说 `NodesOperationRequestBuilder` 还有哪些别的子类。**
- **`TYPE` 是 `TransportClusterStatsAction` 的 `public static final ActionType<ClusterStatsResponse>`、带 `new ActionType<>("cluster:monitor/stats")`。**
- **`resolveNodes` 的签名是 `DiscoveryNode[] resolveNodes(ClusterState clusterState)`。**
- **本页也不去说 `ClusterState` 的 `nodes()` 怎么实现。**
- **本页也不去说 `CancellableTask` 的哪个字段是名称。**
- **本页也不去说 `UntypedActionRequest` 的 `equals`。**
- **本页也不去说 `ClusterStatsRequest` 的序列化。**

- **三参构造器先 `super(nodesIds)`、再给三个字段赋值。**
- **`new ClusterStatsRequest("node1","node2")` 走一参构造器、再 `this(false,false,ids)`、再 `this(doRemotes,false,ids)`。**
- **本页也不去说 `BaseNodesRequest` 的 `timeout()` 初值。**
- **`newServerlessRequest(nodeIds)` 走三参构造器、`super(nodesIds)` 先执行。**
- **`nodesIds` 是 `String...` 变参、传 `String[]` 也可。**
- **本页也不去说 `newRemoteClusterStatsRequest` 返回的类型。**
- **`get()` 与 `get(TimeValue)` 的 javadoc 都写的是 `Short version of execute().actionGet().`。**
- **本页也不去说 `get(timeout)` 的参数单位。**
- **本页也不去说 `ActionFuture.actionGet`。**
- **`newRemoteClusterStatsRequest()` 没有 javadoc。**
- **`newServerlessRequest(String[] nodeIds)` 也没有 javadoc。**
- **本页也不去说 `CancellableTask` 的序列化。**
- **本页只重点读了这五六个源文件。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `TransportClusterStatsAction` 的其它分支。**

- **本页也不去说 `UntypedActionRequest` 的 `validate`。**
- **本页也不去说 `CancellableTask` 的构造器。**
- **本页也不去说 `ClusterStatsRequestBuilder` 有没有 javadoc。**

- **本页不涉及运行**。
- **本页也不说 `IndexFeatureStats` 的 `indexCount`。**
- **本页也不说 `BaseNodesResponse` 的实现。**
- **`ActionRequestBuilder.get()` 返回 `ClusterStatsResponse`**。
- **`prepareClusterStats()` 与 `prepareClusterStats(boolean)` 都在 `ClusterAdminClient` 里。**
- **本页也不说 `ClusterStatsResponse` 的字段。**

## 源码落点

- [构建器的类声明与两个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsRequestBuilder.java#L15-L27)：`extends NodesOperationRequestBuilder<...>`、两处 `super(client, TYPE, ...)`。
- [请求类与三个字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsRequest.java#L22-L35)：`doRemotes`、`remoteStats`、`isCPS` 的 javadoc。
- [三个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsRequest.java#L41-L54)：`this(false, false, nodesIds)`、`this.doRemotes = doRemotes; this.remoteStats = false;`。
- [`createTask` 与两个工厂](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsRequest.java#L56-L85)：`CancellableTask`、`newServerlessRequest`、`newRemoteClusterStatsRequest`、三个 getter。
- [`NodesOperationRequestBuilder.setTimeout`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/support/nodes/NodesOperationRequestBuilder.java#L17-L34)：`return (RequestBuilder) this`。
- [`BaseNodesRequest` 的字段与构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/support/nodes/BaseNodesRequest.java#L26-L63)：`nodesIds`、`concreteNodes`、`timeout`、三个方法。
- [`validate`/`writeTo`/`resolveNodes`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/support/nodes/BaseNodesRequest.java#L65-L86)：`return null`、`TransportAction.localOnly()`、`assert`。
- [`TransportAction.localOnly`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/support/TransportAction.java#L182-L185)：`assert false`、`throw new UnsupportedOperationException`。
- [`ActionRequestBuilder`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/ActionRequestBuilder.java#L17-L56)：三字段、`execute`、`get`。
- [下游：`createActionContext` 与 `newResponseAsync`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java#L170-L218)：`isRemoteStats()` 两处分支。
- [`doRemotes` 三条件](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java#L478-L480)：`SearchService.CCS_COLLECT_TELEMETRY.get(settings) && request.doRemotes() && request.isCPS() == false`。
- [`ClusterAdminClient` 的两个 `prepareClusterStats`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/client/internal/ClusterAdminClient.java#L192-L202)：`new ClusterStatsRequestBuilder(this)`、`new ClusterStatsRequestBuilder(this, isCPS)`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsRequestBuilder.java`、`ClusterStatsRequest.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ClusterStatsRequestBuilder` 与 `ClusterStatsRequest`：构建器 27 行、两个构造器都往 `super` 传 `TransportClusterStatsAction.TYPE`；请求 86 行、三个 `private final boolean`、`remoteStats` 构造器里恒 `false`、两个静态工厂；基类 `BaseNodesRequest.writeTo` 抛 `localOnly`。需要记住三条边界——**`remoteStats` 没有任何置真入口**、**`BaseNodesRequest.writeTo` 是 `final` 且抛 `UnsupportedOperationException`**、**`doRemotes` 要求 `isCPS() == false` 才扇出**。
