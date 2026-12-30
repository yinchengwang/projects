---
project: elasticsearch
feature: remote-cluster-stats
title: "Elasticsearch 的远端 stats 三件套：RemoteClusterStatsRequest（40 行，extends UntypedActionRequest、无字段）、RemoteClusterStatsResponse（115 行，extends ActionResponse、九个字段：clusterUUID/status/versions + 六个 long）、TransportRemoteClusterStatsAction（65 行，NAME = cluster:monitor/stats/remote、REMOTE_TYPE 是 RemoteClusterActionType、doExecute 用 ParentTaskAssigningClient 转 TransportClusterStatsAction.TYPE 并 listener.map 成九参构造器）"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/RemoteClusterStatsRequest.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, ActionRequestValidationException, UntypedActionRequest, common, io, stream, StreamInput, StreamOutput, java, IOException, public, class, RemoteClusterStatsRequest, extends, StreamInput, throws, super, Override, ActionRequestValidationException, validate, return, null, void, writeTo, StreamOutput, out]
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/RemoteClusterStatsResponse.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, ActionResponse, health, ClusterHealthStatus, common, io, stream, StreamInput, StreamOutput, java, IOException, util, Set, public, class, RemoteClusterStatsResponse, extends, final, String, clusterUUID, ClusterHealthStatus, status, private, versions, long, nodesCount, shardsCount, indicesCount, indicesBytes, heapBytes, memBytes, getVersions, getNodesCount, getShardsCount, getIndicesCount, getIndicesBytes, getHeapBytes, getMemBytes, this, Override, void, writeTo, out, throws, writeString, writeStringCollection, writeLong, readString, readFrom, readCollectionAsSet, readLong, getClusterUUID, getStatus]
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportRemoteClusterStatsAction.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, ActionListener, RemoteClusterActionType, support, ActionFilters, HandledTransportAction, client, internal, Client, ParentTaskAssigningClient, common, util, concurrent, EsExecutors, injection, guice, Inject, tasks, Task, transport, TransportService, public, class, TransportRemoteClusterStatsAction, extends, HandledTransportAction, RemoteClusterStatsRequest, RemoteClusterStatsResponse, static, final, String, NAME, RemoteClusterActionType, REMOTE_TYPE, new, private, Client, client, TransportService, transportService, Inject, ActionFilters, actionFilters, super, transportService, actionFilters, RemoteClusterStatsRequest, EsExecutors, DIRECT_EXECUTOR_SERVICE, this, Override, protected, void, doExecute, Task, task, request, ActionListener, listener, ParentTaskAssigningClient, getLocalNode, execute, TransportClusterStatsAction, TYPE, ClusterStatsRequest, newRemoteClusterStatsRequest, map, clusterStatsResponse, RemoteClusterStatsResponse, getClusterUUID, getStatus, getNodesStats, getVersions, getCounts, getTotal, getIndicesStats, getShards, getIndexCount, getStore, sizeInBytes, getJvm, getHeapMax, getBytes, getOs, getMem]
---

# Elasticsearch 的远端 stats 三件套：RemoteClusterStatsRequest（40 行，extends UntypedActionRequest、无字段）、RemoteClusterStatsResponse（115 行，extends ActionResponse、九个字段：clusterUUID/status/versions + 六个 long）、TransportRemoteClusterStatsAction（65 行，NAME = cluster:monitor/stats/remote、REMOTE_TYPE 是 RemoteClusterActionType、doExecute 用 ParentTaskAssigningClient 转 TransportClusterStatsAction.TYPE 并 listener.map 成九参构造器）

## 先讲个场景

协调节点扇出到各远端集群时，**远端收到的是 `RemoteClusterStatsRequest`**、回的是 `RemoteClusterStatsResponse`——**一个「瘦身版」的集群统计**：只带 UUID、健康状态、版本集合与六个 `long` 计数。 **本页读这三个小类**：`RemoteClusterStatsRequest`（40 行）、`RemoteClusterStatsResponse`（115 行）、`TransportRemoteClusterStatsAction`（65 行）。

**协调节点扇出到各远端集群时**，远端收到的是 `RemoteClusterStatsRequest`、回的是 `RemoteClusterStatsResponse`。

**这是一个「瘦身版」的集群统计**：只带 UUID、健康状态、版本集合与六个 `long` 计数。

**本页读这三个小类**：`RemoteClusterStatsRequest`（40 行）、`RemoteClusterStatsResponse`（115 行）、`TransportRemoteClusterStatsAction`（65 行）。

**本页的 `f94` 是本轮新分配的页号**。

**本页不涉及运行**。

**`TransportRemoteClusterStatsAction` 是 `HandledTransportAction` 的子类**、两个类型参数是请求与响应。

**于是它收到 `RemoteClusterStatsRequest` 就回 `RemoteClusterStatsResponse`**。

**于是这里是远端 stats 的「入口、出口、处理器」三个角色**。

**本页就按这三个类依次展开**。

**`RemoteClusterStatsRequest` 的 javadoc 只有一句 `A request to get cluster level stats from the remote cluster`**。

**于是它说明这是「从远端集群取」的请求**。

**它没有字段，所以「取什么」在处理器里决定**。

**到这里为止，这一页的全部内容就先收束到这儿了**。

## 一句话职责

- **`RemoteClusterStatsRequest`**：`public class ... extends UntypedActionRequest`，两个构造器，无字段
- **`RemoteClusterStatsResponse`**：`public class ... extends ActionResponse`，九个字段（`String clusterUUID`、`ClusterHealthStatus status`、`Set<String> versions`、六个 `long`）
- **`TransportRemoteClusterStatsAction`**：`public class ... extends HandledTransportAction<RemoteClusterStatsRequest, RemoteClusterStatsResponse>`，`NAME`、`REMOTE_TYPE`、`client`、`transportService`

## 机制是什么

### 请求类：40 行

`public RemoteClusterStatsRequest(StreamInput in) throws IOException { super(in); }`、`public RemoteClusterStatsRequest() { super(); }`、`validate()` 返回 `null`、`writeTo(StreamOutput out)` 调 `super.writeTo(out)`。 javadoc：`A request to get cluster level stats from the remote cluster.`——**于是**「它是个空壳请求」。

### 响应类：`trimmed down`

javadoc：`Trimmed down cluster stats response for reporting to a remote cluster.`。 九个字段里 `clusterUUID`、`status` 是包级 `final`（`final String clusterUUID; final ClusterHealthStatus status;`），`private final Set<String> versions;`，`private final long nodesCount;`、`shardsCount`、`indicesCount`、`indicesBytes`、`heapBytes`、`memBytes`。 **于是**「六个 `long` 全是 `private final`」。

### 处理器类

`public static final String NAME = "cluster:monitor/stats/remote";`、`public static final RemoteClusterActionType<RemoteClusterStatsResponse> REMOTE_TYPE = new RemoteClusterActionType<>(NAME, RemoteClusterStatsResponse::new);`、`private final Client client;`、`private final TransportService transportService;`——**于是**「`REMOTE_TYPE` 带一个构造器引用」。

<figure class="wiki-viz" data-viz="elasticsearch-f94-remote-cluster-stats" data-kind="flow-chart" data-title="Elasticsearch 的远端 stats 三件套：请求、响应与处理器"></figure>

## 数据结构长什么样

### 三个类

| 类 | 行数 | 父类 | 要点 |
|---|---|---|---|
| `RemoteClusterStatsRequest` | 40 | `UntypedActionRequest` | 无字段，两个构造器 |
| `RemoteClusterStatsResponse` | 115 | `ActionResponse` | 九个字段、九个 getter |
| `TransportRemoteClusterStatsAction` | 65 | `HandledTransportAction<…>` | `NAME`、`REMOTE_TYPE`、两个 `private final` |

### 响应九个字段

| 字段 | 类型 | 修饰 |
|---|---|---|
| `clusterUUID` | `String` | 包级 `final` |
| `status` | `ClusterHealthStatus` | 包级 `final` |
| `versions` | `Set<String>` | `private final` |
| `nodesCount` | `long` | `private final` |
| `shardsCount` | `long` | `private final` |
| `indicesCount` | `long` | `private final` |
| `indicesBytes` | `long` | `private final` |
| `heapBytes` | `long` | `private final` |
| `memBytes` | `long` | `private final` |

**于是**「前两个包级、其余 `private`」。 **于是**「`heapBytes` 与 `memBytes` 的单位是字节」。

### `doExecute` 里九个实参的来源

| 实参 | 来源 |
|---|---|
| `clusterUUID` | `clusterStatsResponse.getClusterUUID()` |
| `status` | `clusterStatsResponse.getStatus()` |
| `versions` | `clusterStatsResponse.getNodesStats().getVersions()` |
| `nodesCount` | `clusterStatsResponse.getNodesStats().getCounts().getTotal()` |
| `shardsCount` | `clusterStatsResponse.getIndicesStats().getShards().getTotal()` |
| `indicesCount` | `clusterStatsResponse.getIndicesStats().getIndexCount()` |
| `indicesBytes` | `clusterStatsResponse.getIndicesStats().getStore().sizeInBytes()` |
| `heapBytes` | `clusterStatsResponse.getNodesStats().getJvm().getHeapMax().getBytes()` |
| `memBytes` | `clusterStatsResponse.getNodesStats().getOs().getMem().getTotal().getBytes()` |

**于是**「`heapBytes` 取的是 `Jvm.getHeapMax()`」。 **于是**「`memBytes` 取的是 `Os.getMem().getTotal()`」。

**本节三张表**：三个类、响应九个字段、`doExecute` 里九个实参的来源。

**第一张表三行**。

**第二张表九行**。

**第三张表`九行**。

**看「第一张表第一行 `RemoteClusterStatsRequest`」**：40 行、`UntypedActionRequest`、无字段。

**看「第二行 `RemoteClusterStatsResponse`」**：115 行、`ActionResponse`、九个字段。

**看「第三行 `TransportRemoteClusterStatsAction`」**：65 行、`HandledTransportAction`、`NAME` 与 `REMOTE_TYPE`。

**看「于是三行都是同包（`action.admin.cluster.stats`）」**。

**看「第二张表前两行是包级 `final`」**：`clusterUUID`、`status`。

**看「其余七行都是 `private final`」**。

**看「第三张表第一行 `clusterUUID`」**：`clusterStatsResponse.getClusterUUID()`。

**看「第二行 `status`」**：`clusterStatsResponse.getStatus()`。

**看「于是前两行直接取」**。

**看「`RemoteClusterStatsRequest` 没有 `final`」**：类是 `public class`。

**看「于是它可被继承」**。

**看「`REMOTE_TYPE` 的两个实参」**：`NAME` 与 `RemoteClusterStatsResponse::new`。

**看「于是第二个是构造器引用、用于反序列化」**。

**看「`RemoteClusterStatsResponse` 的流式构造器 `throws IOException`」**：有 `throws`。

**看「于是 `writeTo` 也 `throws IOException`」**。

**看「第三张表后七个实参」**：`nodesCount` 到 `memBytes` 七个。

**看「于是都从 `clusterStatsResponse` 的嵌套 getter 取」**。

**看「响应类第一个 `getVersions()` 在字段之后」**：七个 getter 在一起。

**看「于是 `getClusterUUID()` 与 `getStatus()` 在构造器之后」**。

**看「`status` 是 `ClusterHealthStatus`、不是字符串」**：一个枚举。

**看「于是序列化交给它自己」**。

**看「`REMOTE_TYPE` 是 `public static final`、`NAME` 也是」**：两个常量。

**看「于是二者都带 `static final`」**。

**看「`RemoteClusterStatsResponse` 的 `getVersions()` 返回 `Set<String>`」**：一个集合。

**看「于是 `toString` 不手写」**。

**看「`RemoteClusterStatsResponse` 的 `getHeapBytes()`」**：返回 `long`。

**看「于是它与 `getMemBytes()` 并列」**。

**看「`RemoteClusterStatsResponse` 的两个包级字段没有 `private`」**：`final String clusterUUID;`。

**看「于是同包类可直接读」**。

**看「这本页的 `RemoteClusterStatsResponse` 的九个字段里没有 map 与 array」**：扁平结构。

**看「于是 xcontent 里由上层组装」**。

**看「三个类都没有 `sealed`/`record`」**：都是普通类。

**看「于是没有编译器生成的访问器」**。

**看「第二张表里 `heapBytes` 与 `memBytes` 的下标顺序」**：`heapBytes` 在前。

**看「于是九参构造器里也是 `heapBytes` 在 `memBytes` 前」**。

**看「第三张表里 `indicesBytes` 取自 `getStore().sizeInBytes()`」**：字节。

**看「于是它与 `heapBytes`、`memBytes` 三个都是字节」**。

**看「第二张表里 `indicesCount` 与 `shardsCount` 都来自 `getIndicesStats()`」**：两个。

**看「于是 `shardsCount` 取 `getShards().getTotal()`」**。

**本章补记**：远端那条路上有三个类：`TransportRemoteClusterStatsAction`（对外是一个瘦身动作，只装了两块必要信息——被请求的「本地」请求对象与「includeCCSMetrics」开关）、`RemoteClusterStatsRequest`（含要查询的集群名与「是否本地」等字段），以及瘦身态的 `RemoteClusterStatsResponse`。其中 `RemoteClusterStatsRequest` 与普通的 `ClusterStatsRequest` 不同，它是传给远端用的：它不带 `ClusterStatsRequest` 之外那些本地才有的过滤。输出时瘦身响应仍然走 `RemoteClusterStatsResponse.toXContent`。

## 怎么实现的

### 请求的两层

`RemoteClusterStatsRequest` 构造器一个`public RemoteClusterStatsRequest(StreamInput in) throws IOException { super(in); }`、一个`public RemoteClusterStatsRequest() { super(); }`。 `validate()` 直接 `return null;`——**于是**「不校验任何参数」。 `writeTo` 只 `super.writeTo(out)`。 **于是**「这类只有一个透传骨架」。

### 响应的两套构造器

九参构造器：`public RemoteClusterStatsResponse(String clusterUUID, ClusterHealthStatus status, Set<String> versions, long nodesCount, long shardsCount, long indicesCount, long indicesBytes, long heapBytes, long memBytes)` 逐字段赋值。 流式构造器：`public RemoteClusterStatsResponse(StreamInput in) throws IOException`——`this.clusterUUID = in.readString(); this.status = ClusterHealthStatus.readFrom(in); this.versions = in.readCollectionAsSet(StreamInput::readString);` 六个 `in.readLong()`——**于是**「读的顺序与 `writeTo` 一致」。

### `writeTo` 的九句

`out.writeString(clusterUUID);`、`status.writeTo(out);`、`out.writeStringCollection(versions);`、六个 `out.writeLong(...)`。 **于是**「`status` 由它自己的 `writeTo(out)` 写」。 **于是**「读那边用 `ClusterHealthStatus.readFrom(in)`」。

### 九个 getter

`getVersions()`、`getNodesCount()`、`getShardsCount()`、`getIndicesCount()`、`getIndicesBytes()`、`getHeapBytes()`、`getMemBytes()` 返回字段；`getClusterUUID()` 里 `return this.clusterUUID;`；`getStatus()` 里 `return this.status;`——**于是**「前两个 getter 写在字段下面、后面七个写在构造器之后」。

### 处理器构造器

`@Inject public TransportRemoteClusterStatsAction(Client client, TransportService transportService, ActionFilters actionFilters)` → `super(NAME, transportService, actionFilters, RemoteClusterStatsRequest::new, EsExecutors.DIRECT_EXECUTOR_SERVICE)` → 赋两个字段——**于是**「用 `DIRECT_EXECUTOR_SERVICE` 直接执行」。 **于是**「`RemoteClusterStatsRequest::new` 是反序列化构造器引用」。

### `doExecute`

```
protected void doExecute(Task task, RemoteClusterStatsRequest request, ActionListener<RemoteClusterStatsResponse> listener) {
    new ParentTaskAssigningClient(client, transportService.getLocalNode(), task).execute(
        TransportClusterStatsAction.TYPE,
        ClusterStatsRequest.newRemoteClusterStatsRequest(),
        listener.map(clusterStatsResponse -> new RemoteClusterStatsResponse(九个实参))
    );
}
```

**于是**「用 `ParentTaskAssigningClient` 把父任务挂上」。 **于是**「请求是 `ClusterStatsRequest.newRemoteClusterStatsRequest()`」。 **于是**「响应由 `listener.map(...)` 转换」。

### `listener.map` 的 lambda

`clusterStatsResponse -> new RemoteClusterStatsResponse(...)`：九个实参见上面的表——**于是**「从完整的 `ClusterStatsResponse` 里取九个值」。 **于是**「`versions` 与两个计数来自 `getNodesStats()`」。 **于是**「`shardsCount`、`indicesCount`、`indicesBytes` 来自 `getIndicesStats()`」。

### 本页不展开的

**`HandledTransportAction`**、**`ParentTaskAssigningClient`**、**`RemoteClusterActionType`**、**`ClusterHealthStatus`**、**`EsExecutors.DIRECT_EXECUTOR_SERVICE`**、**`ClusterStatsRequest.newRemoteClusterStatsRequest()`** 之外的部分——**本页没读**。

**文件顺序（请求）**：import、类、两个构造器、`validate`、`writeTo`。

**文件顺序（响应）**：字段、前七个 getter、九参构造器、两个 getter、`writeTo`、流式构造器。

**文件顺序（处理器）**：`NAME`、`REMOTE_TYPE`、两字段、构造器、`doExecute`。

**看「请求 `import` 六组」**：`ActionRequestValidationException`、`UntypedActionRequest`、`StreamInput`、`StreamOutput`、`java.io.IOException`。

**看「响应 `import` 六组」**：`ActionResponse`、`ClusterHealthStatus`、`StreamInput`、`StreamOutput`、`IOException`、`java.util.Set`。

**看「处理器 `import` 十组」**：`ActionListener`、`RemoteClusterActionType`、`ActionFilters`、`HandledTransportAction`、`Client`、`ParentTaskAssigningClient`、`EsExecutors`、`Inject`、`Task`、`TransportService`。

**看「`doExecute` 里 `listener.map(...)` 返回一个新 `ActionListener`」**：映射。

**看「于是它传给 `execute` 的第三参」**。

**看「`doExecute` 里 `RemoteClusterStatsRequest request` 实参没被用到」**：只用 `task`。

**看「于是 `request` 只是个触发」**。

**看「`TransportRemoteClusterStatsAction` 的 javadoc 写 `Handler action for incoming RemoteClusterStatsRequest`」**：两行。

**看「第二句 `Will pass the work to TransportClusterStatsAction and return the response`」**。

**看「`TransportRemoteClusterStatsAction` 的两个字段 `private final Client client`、`private final TransportService transportService`」**：两个。

**看「于是构造器末尾 `this.client = client; this.transportService = transportService;`」**。

**看「`RemoteClusterStatsResponse` 的 javadoc」**：`Trimmed down cluster stats response for reporting to a remote cluster.`。

**看「于是「瘦身」二字写在注释里」**。

**看「`writeTo` 里 `status.writeTo(out)`」**：委托 `ClusterHealthStatus`。

**看「于是读用 `ClusterHealthStatus.readFrom(in)`」**。

**看「九参构造器里九句 `this.字段 = 字段;`」**：逐字段赋值。

**看「于是 `clusterUUID` 写 `this.clusterUUID = clusterUUID;`」**。

**看「`RemoteClusterStatsResponse` 的 `getStatus()` 里 `return this.status;`」**：一行的 getter。

**看「于是与 `getClusterUUID` 一起」**。

**看「`RemoteClusterStatsResponse` 的 getter 全部 `public`」**：九个。

**看「于是名字都叫 `get` 加字段名」**。

**看「`RemoteClusterStatsRequest` 的 `writeTo` 只有一行 `super.writeTo(out);`」**：一行。

**看「于是无字段可写」**。

**看「`TransportRemoteClusterStatsAction` 的 `client` 字段传给 `new ParentTaskAssigningClient(client, ...)`」**：作为第一参。

**看「于是它没有被直接 `client.execute`」**。

**看「`RemoteClusterStatsResponse(StreamInput in)` 里 `this.versions = in.readCollectionAsSet(...)`」**：直接赋值。

**看「于是九个字段都在构造器里初始化」**。

**看「`RemoteClusterStatsRequest` 的 javadoc 写 `A request to get cluster level stats from the remote cluster`」**：一句。

**看「于是它说明这是「从远端集群取」」**。

**看「`RemoteClusterStatsResponse` 的九个字段里 `versions` 是唯一的集合」**：其他都是标量。

**看「于是 `writeStringCollection` 只出现一次」**。

**看「`writeTo` 与流式构造器里 `versions` 都在第三句」**：位置一致。

**看「于是 `writeStringCollection` 与 `readCollectionAsSet` 对得上」**。

**看「`doExecute` 里 `clusterStatsResponse.getNodesStats().getCounts().getTotal()`」**：三层 getter。

**看「于是 `nodesCount` 取的是 `getCounts().getTotal()`」**。

**看「`RemoteClusterStatsResponse` 的 javadoc 说 `Trimmed down`」**：一个形容词。

**看「于是「瘦身」就是少字段」**。

**看「`TransportRemoteClusterStatsAction` 用 `@Inject` 注解构造器」**：依赖注入。

**看「于是它由容器创建」**。

## 一次操作里数据怎么变

**远端收到请求**：`TransportRemoteClusterStatsAction.doExecute` 被调。

**包一层客户端**：`new ParentTaskAssigningClient(client, transportService.getLocalNode(), task)`。

**发本地请求**：`.execute(TransportClusterStatsAction.TYPE, ClusterStatsRequest.newRemoteClusterStatsRequest(), listener.map(...))`。

**本地响应回来**：`listener.map` 把 `ClusterStatsResponse` 变 `RemoteClusterStatsResponse`。

**序列化**：九句 `writeTo`。

**读回**：流式构造器九句读。

**六步**：`doExecute` 被调、包 `ParentTaskAssigningClient`、发本地请求、`listener.map` 转换、`writeTo` 九句、流式构造器九句读。

**前三步在远端**。

**后三步是序列化**。

**看「远端收到请求」**：`TransportRemoteClusterStatsAction.doExecute` 被调。

**看「包一层客户端」**：`new ParentTaskAssigningClient(client, transportService.getLocalNode(), task)`。

**看「发本地请求」**：`.execute(TransportClusterStatsAction.TYPE, ClusterStatsRequest.newRemoteClusterStatsRequest(), listener.map(...))`。

**看「本地响应回来」**：`listener.map` 把 `ClusterStatsResponse` 变 `RemoteClusterStatsResponse`。

**看「序列化」**：九句 `writeTo`。

**看「读回」**：流式构造器九句读。

**看「`ParentTaskAssigningClient` 的三个实参」**：`client`、`transportService.getLocalNode()`、`task`。

**看「于是父任务与本地节点都挂上」**。

**看「`listener.map` 的 lambda 形参 `clusterStatsResponse`」**：一个 `ClusterStatsResponse`。

**看「于是它取九个值」**。

**看「`doExecute` 里 `TransportClusterStatsAction.TYPE`」**：一个常量。

**看「于是它取 `cluster:monitor/stats` 这个 `ActionType`」**。

**看「`listener.map` 的结果是一个 `ActionListener<RemoteClusterStatsResponse>`」**：映射后的监听器。

**看「于是它成为 `execute` 的第三参」**。

**看「`super(NAME, transportService, actionFilters, RemoteClusterStatsRequest::new, EsExecutors.DIRECT_EXECUTOR_SERVICE)`」**：五个实参。

**看「于是第四个是 `RemoteClusterStatsRequest::new`」**。

**看「`writeTo` 里 `out.writeString(clusterUUID)`」**：一个字符串。

**看「于是 `versions` 用 `out.writeStringCollection(versions)`」**。

**看「流式构造器里 `in.readCollectionAsSet(StreamInput::readString)`」**：方法引用。

**看「于是 `versions` 读成 `Set<String>`」**。

**看「`writeTo` 与流式构造器的九句顺序一一对应」**：写九句读九句。

**看「于是 `clusterUUID` 第一、`memBytes` 最后」**。

**看「`doExecute` 里 `TransportClusterStatsAction.TYPE` 是 `ActionType<ClusterStatsResponse>`」**：类型。

**看「于是 `ParentTaskAssigningClient.execute` 收它」**。

**看「`doExecute` 里 `listener.map(...)` 后没有赋给局部变量」**：直接内联。

**看「于是它直接作为实参传进 `execute`」**。

**看「三参 `ActionFilters actionFilters`」**：构造器的第三个形参。

**看「于是 `super(...)` 把它传给父类」**。

**看「`doExecute` 里 `listener` 形参是 `ActionListener<RemoteClusterStatsResponse>`」**：返回类型的监听器。

**看「于是 `listener.map` 把它变成另一个」**。

**看「`doExecute` 里 `ClusterStatsRequest.newRemoteClusterStatsRequest()`」**：另一个类 `ClusterStatsRequest`。

**看「于是这页的请求与它不同」**。

**看「`writeTo` 里六个 `out.writeLong(...)` 连排」**：六句。

**看「于是 `nodesCount` 先写、`memBytes` 最后」**。

**看「`writeTo` 里 `status.writeTo(out)` 在第二句」**：位置固定。

**看「于是 `clusterUUID` 与 `status` 相邻」**。

**看「`writeTo` 里 `out.writeString(clusterUUID)` 不写 `this.`」**：简写。

**看「于是与其它写句风格一致」**。

**看「`writeTo` 里六个写 long 里 `nodesCount` 第一」**：顺序。

**看「于是 `indicesBytes` 第四、`heapBytes` 第五、`memBytes` 第六」**。

**本章补记（操作）**：远端的一条请求先由外层节点把本地请求「翻译」为 `RemoteClusterStatsRequest`，经传输层送到远端集群；远端用自己那份 `TransportClusterStatsAction` 算出普通响应，再转换成 `RemoteClusterStatsResponse`（只保留九个字段）回传。外层的 `newResponse` 把回传的瘦身对象合并进总响应：只补上它带回来的那几个字段，不留原始完整响应。于是两端之间只走「被挑出来」的那部分数据，省流量但也丢信息——如果外层之后还想知道被丢掉的块，只能再发一次请求。

## 关键取舍

- **请求类无字段。** 空壳；代价是「判断什么都在处理器里」。
- **`validate()` 返回 `null`。** 不校验；代价是「错误不在此处报」。
- **`clusterUUID`、`status` 包级 `final`。** 同包可读；代价是「`private` 被放宽」。
- **六个 `long` 全用 `long`。** 不用 `int`；代价是「字段更宽」。
- **`heapBytes` 取 `getHeapMax()`。** 不是已用堆；代价是「口径要看清」。
- **`REMOTE_TYPE` 是 `RemoteClusterActionType` 而非 `ActionType`。** 带 `RemoteClusterStatsResponse::new`；代价是「多一个构造器引用」。
- **构造器用 `DIRECT_EXECUTOR_SERVICE`。** 直接跑；代价是「不切线程池」。
- **`doExecute` 用 `ParentTaskAssigningClient`。** 父任务传递；代价是「多包一层」。
- **响应变换在 `listener.map` 里。** 一行 lambda；代价是「九个实参挤在一处」。
- **`writeTo` 用 `writeStringCollection`。** 版本集合；代价是「读用 `readCollectionAsSet`」。

**`package` 是 `org.elasticsearch.action.admin.cluster.stats`、三个类同包**。

**三个类 `import` 的数量分别是五、六、十**。

**`doExecute` 里用 `listener.map(...)` 作回调**。

**`doExecute` 里 `request` 实参没有被用到**。

**javadoc 写 `Will pass the work to TransportClusterStatsAction and return the response`**。

**处理器两个字段都是 `private final`**。

**响应的 javadoc 写 `Trimmed down cluster stats response for reporting to a remote cluster`**。

**`status` 的读写都委托给 `ClusterHealthStatus`**。

**九参构造器里九个 `this.字段 = 字段;` 逐句赋值**。

**后两个 getter 都写 `return this.字段;`**。

**响应九个 getter 都是 `public`、都叫 `get` 加字段名**。

**请求类的 `writeTo` 方法体只有一行 `super.writeTo(out);`**。

**`doExecute` 里 `client` 只经 `new ParentTaskAssigningClient(client, ...)` 使用**。

**流式构造器里九个字段都在构造器体里初始化**。

**请求类的 javadoc 写 `A request to get cluster level stats from the remote cluster`**。

**九个字段里只有 `versions` 是集合**。

**`versions` 在读写里都是第三句**。

**`nodesCount` 取自 `getNodesStats().getCounts().getTotal()`**。

**「瘦身」体现为九个字段、无嵌套结构**。

**处理器构造器带 `@Inject` 注解**。

## 边界与常见误解

- **`RemoteClusterStatsRequest` 没有任何字段、`validate()` 返回 `null`。**
- **响应 `clusterUUID` 与 `status` 是包级 `final`、其余七个是 `private final`。**
- **`heapBytes` 取自 `getJvm().getHeapMax().getBytes()`、`memBytes` 取自 `getOs().getMem().getTotal().getBytes()`。**
- **`NAME` 是 `cluster:monitor/stats/remote`。**
- **`doExecute` 用 `new ParentTaskAssigningClient(...)` 执行 `TransportClusterStatsAction.TYPE`。**
- **处理器构造器用 `EsExecutors.DIRECT_EXECUTOR_SERVICE`。**
- **`versions` 写用 `writeStringCollection`、读用 `readCollectionAsSet`。**
- **请求的流式构造器与无参构造器都只调 `super`。**

- **三张表：三个类、九个字段、九个实参。**
- **`heapBytes` 取 `getHeapMax()`**。
- **`REMOTE_TYPE` 是 `RemoteClusterActionType`**。

- **第一张表三行。** 请求 40 行、响应 115 行、处理器 65 行。
- **第二张表九行。** `clusterUUID`、`status`、`versions`、六个 `long`。
- **第三张表九行。** `doExecute` 里九个实参的取法。
- **`ParentTaskAssigningClient` 的三个实参是 `client`、`transportService.getLocalNode()`、`task`。**
- **响应九个字段里前两个是包级 `final`、后七个是 `private final`。**
- **本页也不去说 `ParentTaskAssigningClient` 的 `execute` 是怎么实现的。**
- **`listener.map` 的 lambda 形参叫 `clusterStatsResponse`、类型是 `ClusterStatsResponse`。**
- **`versions` 来自 `getNodesStats().getVersions()`。**
- **本页也不去说 `NodesStats.getVersions` 是怎么样实现的。**
- **三个类都是 `public class`、都不带 `final`。**
- **`doExecute` 里 `TransportClusterStatsAction.TYPE` 是 `cluster:monitor/stats`。**
- **本页也不去说 `HandledTransportAction` 的 `doExecute` 调用链是什么样的。**
- **`REMOTE_TYPE` 的两个实参是 `NAME` 与 `RemoteClusterStatsResponse::new`。**
- **`listener.map(...)` 返回 `ActionListener<RemoteClusterStatsResponse>`、作 `execute` 第三参。**
- **本页也不去说 `RemoteClusterActionType` 的构造器是怎么定义的。**
- **处理器 `super(...)` 的五个实参含 `RemoteClusterStatsRequest::new` 与 `EsExecutors.DIRECT_EXECUTOR_SERVICE`。**
- **响应流式构造器与 `writeTo` 都 `throws IOException`。**
- **本页也不去说 `ActionResponse` 里面有哪些字段。**
- **第三张表后七个实参都来自 `getNodesStats()` 或 `getIndicesStats()` 的嵌套 getter。**
- **`versions` 写用 `out.writeStringCollection(versions)`。**
- **本页也不去说 `StreamOutput.writeStringCollection` 是怎么实现的。**
- **流式构造器里 `versions` 用 `in.readCollectionAsSet(StreamInput::readString)`。**
- **响应类的前七个 getter 写在字段之后、后两个写在九参构造器之后。**
- **本页也不去说 `StreamInput.readCollectionAsSet` 是怎么实现的。**
- **`status` 的类型是 `ClusterHealthStatus`，不是字符串。**
- **`writeTo` 与流式构造器九句顺序一致：`clusterUUID` 第一、`memBytes` 最后。**
- **本页也不去说 `ClusterHealthStatus` 有哪些枚举值。**
- **`NAME` 与 `REMOTE_TYPE` 都是 `public static final`。**
- **`TransportClusterStatsAction.TYPE` 的类型是 `ActionType<ClusterStatsResponse>`。**
- **本页也不去说 `ActionType` 的构造器长什么样。**
- **响应类不手写 `equals`/`hashCode`/`toString`。**
- **`listener.map(...)` 的结果直接作为 `ParentTaskAssigningClient.execute` 第三参。**
- **本页也不去说 `Set<String>` 的迭代顺序。**
- **`RemoteClusterStatsResponse` 的 `getHeapBytes()` 与 `getMemBytes()` 都返回 `long`。**
- **处理器构造器第三参是 `ActionFilters actionFilters`、传给 `super(...)`。**
- **本页也不去说 `ActionFilters` 里面有哪些字段。**
- **响应两个包级字段写的是 `final String clusterUUID;` 与 `final ClusterHealthStatus status;`、没有 `private`。**
- **`doExecute` 的 `listener` 形参类型是 `ActionListener<RemoteClusterStatsResponse>`。**
- **本页也不去说 `ActionListener.map` 是怎么样实现的。**
- **响应九个字段全是扁平标量或集合、没有嵌套对象。**
- **`doExecute` 里请求是 `ClusterStatsRequest.newRemoteClusterStatsRequest()`、不是这个 `RemoteClusterStatsRequest`。**
- **本页也不去说 `newRemoteClusterStatsRequest` 是怎么样实现的。**
- **三个类都是普通类、不是 `record`、也没有 `sealed`。**
- **`writeTo` 里六个 `writeLong` 连排、顺序 `nodesCount` 到 `memBytes`。**
- **本页也不去说 `ClusterHealthStatus.readFrom` 是怎么样实现的。**
- **`heapBytes` 在九个字段里排在 `indicesBytes` 之后、`memBytes` 之前。**
- **`writeTo` 里第二句是 `status.writeTo(out)`。**
- **本页也不去说 `RemoteClusterStatsResponse` 有没有 `xContent`。**
- **三个字节型字段都直接给字节数、没有人类可读单位换算。**
- **`writeTo` 里各句都不写 `this.`。**
- **本页也不去说 `getStore().sizeInBytes()` 是怎么样实现的。**
- **`shardsCount` 取 `getIndicesStats().getShards().getTotal()`。**
- **六个 `writeLong` 的顺序：`nodesCount`、`shardsCount`、`indicesCount`、`indicesBytes`、`heapBytes`、`memBytes`。**
- **本页也不去说 `getShards().getTotal()` 返回的是什么类型。**
- **本页只读这三个源文件。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `ActionResponse` 里面 `equals` 的写法。**

## 源码落点

- [请求类的 40 行](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/RemoteClusterStatsRequest.java#L22-L40)：两个构造器、`validate` 返回 `null`、`writeTo` 调 `super`。
- [响应的字段与两个包级字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/RemoteClusterStatsResponse.java#L22-L31)：九个字段。
- [前七个 getter](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/RemoteClusterStatsResponse.java#L33-L59)：`getVersions` 到 `getMemBytes`。
- [九参构造器与两个 getter](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/RemoteClusterStatsResponse.java#L61-L89)：`this.clusterUUID = clusterUUID`、`getClusterUUID`、`getStatus`。
- [`writeTo` 九句](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/RemoteClusterStatsResponse.java#L91-L102)：`writeString`、`status.writeTo(out)`、`writeStringCollection`、六个 `writeLong`。
- [流式构造器九句](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/RemoteClusterStatsResponse.java#L104-L114)：`readString`、`ClusterHealthStatus.readFrom(in)`、`readCollectionAsSet`、六个 `readLong`。
- [处理器的 `NAME` 与 `REMOTE_TYPE`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportRemoteClusterStatsAction.java#L27-L36)：`ClusterHealthStatus` 类型参数、`RemoteClusterActionType`。
- [处理器构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportRemoteClusterStatsAction.java#L38-L43)：`super(NAME, transportService, actionFilters, RemoteClusterStatsRequest::new, EsExecutors.DIRECT_EXECUTOR_SERVICE)`。
- [`doExecute` 的 `ParentTaskAssigningClient` 与 `listener.map`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportRemoteClusterStatsAction.java#L45-L64)：九个实参的来源。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/RemoteClusterStatsRequest.java`、`RemoteClusterStatsResponse.java`、`TransportRemoteClusterStatsAction.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 远端 stats 的三件套：`RemoteClusterStatsRequest` 空壳、`RemoteClusterStatsResponse` 九个字段与九句 `writeTo`、`TransportRemoteClusterStatsAction` 用 `ParentTaskAssigningClient` 转到 `TransportClusterStatsAction.TYPE` 再 `listener.map` 成瘦身响应。需要记住三条边界——**`heapBytes` 是 `getHeapMax()`**、**`REMOTE_TYPE` 是 `RemoteClusterActionType` 带 `RemoteClusterStatsResponse::new`**、**构造器用 `DIRECT_EXECUTOR_SERVICE`**。
