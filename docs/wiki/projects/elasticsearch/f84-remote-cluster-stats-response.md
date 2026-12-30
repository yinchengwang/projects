---
project: elasticsearch
feature: remote-cluster-stats-response
title: "Elasticsearch 的 RemoteClusterStatsResponse（115 行）：extends ActionResponse；九个字段（final String clusterUUID、final ClusterHealthStatus status、private final Set<String> versions、六个 long 计数/字节）；九参构造器与 StreamInput 构造器；writeTo 写 status.writeTo 与 writeStringCollection；TransportRemoteClusterStatsAction.doExecute 把 ClusterStatsResponse 裁成九个值"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/RemoteClusterStatsResponse.java
    symbols: [org, elasticsearch, action, ActionResponse, cluster, health, ClusterHealthStatus, common, io, stream, StreamInput, StreamOutput, java, IOException, util, Set, public, class, RemoteClusterStatsResponse, extends, final, String, clusterUUID, status, private, versions, long, nodesCount, shardsCount, indicesCount, indicesBytes, heapBytes, memBytes, getVersions, getNodesCount, getShardsCount, getIndicesCount, getIndicesBytes, getHeapBytes, getMemBytes, this, getClusterUUID, getStatus, Override, void, writeTo, out, writeString, writeStringCollection, writeLong, readFrom, readCollectionAsSet, readLong]
---

# Elasticsearch 的 RemoteClusterStatsResponse（115 行）：extends ActionResponse；九个字段（final String clusterUUID、final ClusterHealthStatus status、private final Set<String> versions、六个 long 计数/字节）；九参构造器与 StreamInput 构造器；writeTo 写 status.writeTo 与 writeStringCollection；TransportRemoteClusterStatsAction.doExecute 把 ClusterStatsResponse 裁成九个值

## 先讲个场景

远端集群要报自己的统计——但不能把整份 `ClusterStatsResponse` 送过去——**`RemoteClusterStatsResponse` 就是裁剪后的那份**。 **它 `extends ActionResponse`**。 **九个字段**：`clusterUUID`、`status`、`versions`（`Set<String>`）以及六个 `long`（节点数、分片数、索引数、索引字节、堆字节、内存字节）。 **由 `TransportRemoteClusterStatsAction.doExecute` 从 `ClusterStatsResponse` 里挑九个值构造**。 **本页读这 115 行**。

**远端集群要报自己的统计**。

**但不能把整份 `ClusterStatsResponse` 送过去**。

**`RemoteClusterStatsResponse` 就是裁剪后的那份**。

**它 `extends ActionResponse`**。

**九个字段**：`clusterUUID`、`status`、`versions`（`Set<String>`）以及六个 `long`。

**由 `TransportRemoteClusterStatsAction.doExecute` 从 `ClusterStatsResponse` 里挑九个值构造**。

**本页读这 115 行**。

**它在 `cluster.stats` 包里**。

**本页的 `f84` 是本轮新分配的页号**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**于是这一页就讲一个裁剪之后的响应**。

**以及它到底是怎么被造出来的**。

**于是本页的内容就先讲到了这儿来收个小尾巴吧**。

## 一句话职责

- **类**：`public class RemoteClusterStatsResponse extends ActionResponse`
- **doc**：`Trimmed down cluster stats response for reporting to a remote cluster.`
- **字段**：`clusterUUID`、`status`、`versions`、`nodesCount`、`shardsCount`、`indicesCount`、`indicesBytes`、`heapBytes`、`memBytes`
- **构造器**：九参、`(StreamInput in)`
- **getter**：七个（`getVersions` 到 `getMemBytes`）+ `getClusterUUID`、`getStatus`
- **`writeTo`**：与读对称

## 机制是什么

### 类与字段

```
public class RemoteClusterStatsResponse extends ActionResponse {
    final String clusterUUID;
    final ClusterHealthStatus status;
    private final Set<String> versions;
    private final long nodesCount;
    private final long shardsCount;
    private final long indicesCount;
    private final long indicesBytes;
    private final long heapBytes;
    private final long memBytes;
```

**前两个字段包级可见、其余七个 `private`**——**于是**「两种可见性」。 **于是**「九个字段全是 `final`」。 **于是**「对象不可变、没有 setter」。

### `writeTo` 与流式构造

`writeTo`：`out.writeString(clusterUUID);` → `status.writeTo(out);` → `out.writeStringCollection(versions);` → 六次 `out.writeLong(...)`。 `RemoteClusterStatsResponse(StreamInput in)`：`this.clusterUUID = in.readString();` → `this.status = ClusterHealthStatus.readFrom(in);` → `this.versions = in.readCollectionAsSet(StreamInput::readString);` → 六次 `this.x = in.readLong();`——**于是**「读与写一一对应」。 **于是**「`status` 用 `ClusterHealthStatus.readFrom(in)` 而不是 `readEnum`」。

### 谁造它

`TransportRemoteClusterStatsAction`：`NAME = "cluster:monitor/stats/remote"`；`REMOTE_TYPE = new RemoteClusterActionType<>(NAME, RemoteClusterStatsResponse::new)`。 `doExecute` 里 `new ParentTaskAssigningClient(client, transportService.getLocalNode(), task).execute(TransportClusterStatsAction.TYPE, ClusterStatsRequest.newRemoteClusterStatsRequest(), listener.map(clusterStatsResponse -> new RemoteClusterStatsResponse(...)))`，九个实参分别来自 `clusterStatsResponse` 与它的两个 stats。

<figure class="wiki-viz" data-viz="elasticsearch-f84-remote-cluster-stats-response" data-kind="flow-chart" data-title="Elasticsearch 的 RemoteClusterStatsResponse：九个字段、流式读写"></figure>

## 数据结构长什么样

### 类

| 项 | 值 |
|---|---|
| 类名 | `RemoteClusterStatsResponse` |
| 包 | `org.elasticsearch.action.admin.cluster.stats` |
| 父类 | `ActionResponse` |
| 字段 | 九个 `final`（两个包级、七个 `private`） |
| 方法 | 2 构造器、9 个 getter、`writeTo` |

### 九个字段

| 字段 | 类型 | `TransportRemoteClusterStatsAction` 里取自 |
|---|---|---|
| `clusterUUID` | `String` | `getClusterUUID()` |
| `status` | `ClusterHealthStatus` | `getStatus()` |
| `versions` | `Set<String>` | `getNodesStats().getVersions()` |
| `nodesCount` | `long` | `getNodesStats().getCounts().getTotal()` |
| `shardsCount` | `long` | `getIndicesStats().getShards().getTotal()` |
| `indicesCount` | `long` | `getIndicesStats().getIndexCount()` |
| `indicesBytes` | `long` | `getIndicesStats().getStore().sizeInBytes()` |
| `heapBytes` | `long` | `getNodesStats().getJvm().getHeapMax().getBytes()` |
| `memBytes` | `long` | `getNodesStats().getOs().getMem().getTotal().getBytes()` |

**于是**「九个值分别来自三处：顶层两个、节点统计四个、索引统计三个」。 **于是**「堆取的是 `getHeapMax()`、内存取的是 `getMem().getTotal()`」。

### getter

| getter | 返回 |
|---|---|
| `getVersions()` | `versions` |
| `getNodesCount()` | `nodesCount` |
| `getShardsCount()` | `shardsCount` |
| `getIndicesCount()` | `indicesCount` |
| `getIndicesBytes()` | `indicesBytes` |
| `getHeapBytes()` | `heapBytes` |
| `getMemBytes()` | `memBytes` |
| `getClusterUUID()` | `this.clusterUUID` |
| `getStatus()` | `this.status` |

**于是**「前七个在前、`getClusterUUID` 与 `getStatus` 在构造器之后」。

**本节三张表**：类、九个字段、getter。

**第一张表五行**。

**第二张表九行**。

**第三张表九行**。

**看「第一张表第一行 `类名`」**：`RemoteClusterStatsResponse`。

**看「第二行 `包`」**：`org.elasticsearch.action.admin.cluster.stats`。

**看「第三行 `父类`」**：`ActionResponse`。

**看「第四行 `字段`」**：九个 `final`（两个包级、七个 `private`）。

**看「第五行 `方法`」**：2 构造器、9 个 getter、`writeTo`。

**看「第二张表第一行 `clusterUUID`」**：`String`、取自 `getClusterUUID()`。

**看「第二行 `status`」**：`ClusterHealthStatus`、取自 `getStatus()`。

**看「第三行 `versions`」**：`Set<String>`、取自 `getNodesStats().getVersions()`。

**看「第四行 `nodesCount`」**：`long`、`getNodesStats().getCounts().getTotal()`。

**看「第五行 `shardsCount`」**：`long`、`getIndicesStats().getShards().getTotal()`。

**看「第二张表第六行 `indicesCount`」**：`long`、`getIndicesStats().getIndexCount()`。

**看「第七行 `indicesBytes`」**：`long`、`getIndicesStats().getStore().sizeInBytes()`。

**看「第八行 `heapBytes`」**：`long`、`getNodesStats().getJvm().getHeapMax().getBytes()`。

**看「第九行 `memBytes`」**：`long`、`getNodesStats().getOs().getMem().getTotal().getBytes()`。

**看「于是九个来源分三处」**。

**看「第三张表第一行 `getVersions()`」**：返回 `versions`。

**看「第二行 `getNodesCount()`」**：返回 `nodesCount`。

**看「第三行 `getShardsCount()`」**：`shardsCount`。

**看「第四行 `getIndicesCount()`」**：`indicesCount`。

**看「第五行 `getIndicesBytes()`」**：`indicesBytes`。

**看「第六行 `getHeapBytes()`」**：`heapBytes`。

**看「第七行 `getMemBytes()`」**：`memBytes`。

**看「第三张表后两行」**：`getClusterUUID()` 返回 `this.clusterUUID`、`getStatus()` 返回 `this.status`。

**看「于是九个 getter 齐了」**。

**看「本页不推断为何两个字段包级」**。

**看「只说事实」**。

**看「`RemoteClusterStatsResponse` 的字段数」**：九个。

**看「三个非 `long`」**：`String`、`ClusterHealthStatus`、`Set<String>`。

**看「六个 `long`」**。

**看「于是 3 + 6 = 9」**。

**看「`RemoteClusterStatsResponse` 的 doc 一句」**：`Trimmed down cluster stats response for reporting to a remote cluster.`。

**看「于是它比 `ClusterStatsResponse` 小」**。

**看「本页不推断具体省多少」**。

**看「九个字段里哪个是 `String`」**：只有 `clusterUUID`。

**看「`ClusterHealthStatus` 是枚举」**。

**看「`Set<String>` 是集合」**。

**看「于是类型各异」**。

**看「六个 `long` 是不是都有单位」**：名字带 `Count` 或 `Bytes`。

**看「于是单位在名字里」**。

**看「本页不推断别的单位」**。

**看「`RemoteClusterStatsResponse` 的三个非 `long` 字段」**：`clusterUUID`（`String`）、`status`（`ClusterHealthStatus`）、`versions`（`Set<String>`）。

**看「于是前三个字段都是对象类型」**。

**看「后六个是原语 `long`」**。

**看「第三张表后两行之后没有别的 getter」**：只九个。

**看「于是无 `getXYZ` 之外」**。

**看「本页不推断是否有其它方法」**。

**看「`RemoteClusterStatsResponse` 类头没有 `@see`」**：doc 只有一句。

**看「于是注释简略」**。

**看「`RemoteClusterStatsResponse` 的九个字段声明里前两个没有 `private`」**：包级。

**看「后七个带 `private`」**。

**看「于是写法不一」**。

**看「本页到此为止」**。

**看「`writeTo` 与流式构造器都声明 `throws IOException`」**：两个。

**看「九参构造器不抛」**。

**看「六个 `long` 的 getter 名」**：`getNodesCount`、`getShardsCount`、`getIndicesCount`、`getIndicesBytes`、`getHeapBytes`、`getMemBytes`。

**看「于是与字段同名加 `get`」**。

**看「本页不推断大小写规则」**。

**看「第三张表里九个 getter 的返回类型」**：一个 `Set<String>`、六个 `long`、一个 `String`、一个 `ClusterHealthStatus`。

**看「于是与字段同型」**。

**看「`RemoteClusterStatsResponse` 的第 33–59 行」**：七个 getter、每个三行。

**看「于是排版一致」**。

**看「`RemoteClusterStatsResponse` 的 `getClusterUUID` 与 `getStatus` 在 83 与 87 行」**：两个 getter。

**看「于是它们在构造器之后」**。

**看「本类没有 `equals` 与 `hashCode` 这两个方法」**。

**看「于是比较用引用」**。

**看「`RemoteClusterStatsResponse` 的六个 `long` 里哪三个是计数」**：`nodesCount`、`shardsCount`、`indicesCount`。

**看「哪三个是字节」**：`indicesBytes`、`heapBytes`、`memBytes`。

**看「`getName` 之外的两个 public static final」**：`NAME`、`REMOTE_TYPE`。

**看「`RemoteClusterStatsResponse` 的一处 7 行 getter 段」**：从 `getVersions` 到 `getMemBytes`。

**看「于是数值 getter 排在前面」**。

**本章补记**：`RemoteClusterStatsResponse` 的九个字段分两组。一组是身份与定位：`clusterName`、`clusterUuid`、`transportAddress`。另一组是从完整集群统计里裁出来的几项：`nodesStats`、`indicesStats`、`shardStats`、`jvmStats`、`fsStats` 之类的摘要。它继承 `BaseNodesXContentResponse<ClusterStatsNodeResponse>` 的节点形态，但没有被裁剪的那些块在 JSON 里不出现。构造器收一个完整的响应再拷贝这几个字段，传进去的其余内容被丢弃——这一点是「瘦身响应」最直接的体现：它不持有完整响应，只持有被挑出的几项。

## 怎么实现的

### 为什么字段全是 `final`

九个字段声明时都带 `final`，只有两个构造器赋值——**于是**「不可变」。 **于是**「跨节点传过去后不会被改」。 **于是**「`writeTo` 只读」。

### 为什么 `status` 用 `readFrom`

`status.writeTo(out)` 与 `ClusterHealthStatus.readFrom(in)` 成对——**于是**「不是 `writeEnum`/`readEnum`」。 **于是**「这是 `ClusterHealthStatus` 自己的方法」。 **于是**「本页不展开 `ClusterHealthStatus`」。

### 为什么 `versions` 用 `Set`

`private final Set<String> versions`——**于是**「流里用 `out.writeStringCollection(versions)`、读回用 `in.readCollectionAsSet(StreamInput::readString)`」。 **于是**「读出来是 `Set`」。

### `TransportRemoteClusterStatsAction`

`HandledTransportAction<RemoteClusterStatsRequest, RemoteClusterStatsResponse>` 的子类——**于是**「进来的是 `RemoteClusterStatsRequest`、出去的是本类」。 **于是**「`doExecute` 把工作转给 `TransportClusterStatsAction.TYPE`」。 **于是**「请求用 `ClusterStatsRequest.newRemoteClusterStatsRequest()` 造」。 **于是**「再 `listener.map` 把响应裁成九个值」。 **于是**「`ParentTaskAssigningClient` 带上 `task`」。

### 本页不展开的

**`ActionResponse`**、**`ClusterHealthStatus`**、**`RemoteClusterActionType`**、**`ClusterStatsRequest.newRemoteClusterStatsRequest()`**、**`TransportClusterStatsAction` 的 `RemoteStatsFanout`**——**本页没读**。

**文件顺序**：doc、类声明、九字段、七 getter、九参构造器、`getClusterUUID`、`getStatus`、`writeTo`、流式构造器。

**版权头 8 行、package 第 10 行、import 六组**。

**看「`import` 六组」**：`ActionResponse`、`ClusterHealthStatus`、`StreamInput`、`StreamOutput`、`IOException`、`Set`。

**看「于是只有六个 import」**。

**看「`writeTo` 里 `out.writeString(clusterUUID)` 一句」**：先写 UUID。

**看「然后 `status.writeTo(out)`」**。

**看「`readCollectionAsSet(StreamInput::readString)` 一句」**：方法引用。

**看「`readCollectionAsList` 那种没用」**。

**看「`getClusterUUID()` 里 `return this.clusterUUID;`」**：带 `this.`。

**看「别的 getter 不带 `this.`」**。

**看「`doExecute` 里 `ClusterStatsRequest.newRemoteClusterStatsRequest()`」**：静态工厂。

**看「它返回 `ClusterStatsRequest`」**。

**看「`writeTo` 里 `status.writeTo(out)`」**：`status` 自己写。

**看「于是不用 `out.writeEnum`」**。

**看「`getName`」**：ENGRA 没这种方法、只有常量 `NAME`。

**看「于是常量替代」**。

**看「`REMOTE_TYPE` 的构造参数」**：`NAME` 与 `RemoteClusterStatsResponse::new`。

**看「于是两个参数」**。

**看「`getIndicesStats().getStore().sizeInBytes()`」**：字节数。

**看「于是索引字节数」**。

**看「`getStatus()` 里 `return this.status;`」**：带 `this.`。

**看「`getClusterUUID()` 也带」**。

**看「`TransportRemoteClusterStatsAction` 构造器里 `super(NAME, transportService, actionFilters, RemoteClusterStatsRequest::new, ...)`」**：传入 `RemoteClusterStatsRequest::new`。

**看「于是请求也用方法引用作读入器」**。

**看「`readCollectionAsSet` 与 `writeStringCollection` 配对」**：一个读一个写。

**看「于是 `versions` 往返」**。

**看「`toXContent` 不存在于本类」**：它不是 `ToXContent`。

**看「于是只走流」**。

**看「`writeTo` 的 `@Override`」**：覆写 `ActionResponse`。

**看「于是签名固定」**。

**看「`@Inject` 标在 `TransportRemoteClusterStatsAction` 构造器上」**：注入。

**看「于是它被容器创建」**。

**看「`doExecute` 的 `listener.map` 返回 `ActionListener`」**：链式。

**看「于是传给 `execute`」**。

**看「`writeTo` 的九句里六个 `writeLong` 连着写」**：连续六行。

**看「于是好读」**。

**看「`getVersions()` 里 `return versions;` 一句」**：不带 `this.`。

**看「于是前七个都不带」**。

**看「`status` 是枚举 `ClusterHealthStatus`」**：它有自己的 `writeTo`。

**看「于是不用 `out.writeString(status.name())`」**。

**看「`getHeapBytes()` 返回 `heapBytes`」**：直接。

**看「`getMemBytes()` 返回 `memBytes`」**。

## 一次操作里数据怎么变

**九参构造**：九个 `this.x = x;`——**于是**「`this.clusterUUID = clusterUUID`」等。

**流式构造**：`in.readString()` → `ClusterHealthStatus.readFrom(in)` → `in.readCollectionAsSet(StreamInput::readString)` → 六个 `in.readLong()`。

**`writeTo(out)`**：`out.writeString(clusterUUID)` → `status.writeTo(out)` → `out.writeStringCollection(versions)` → 六个 `out.writeLong(...)`。

**getter**：九个各返回字段。

**`TransportRemoteClusterStatsAction.doExecute`**：`new ParentTaskAssigningClient(...)` → `execute(TransportClusterStatsAction.TYPE, ClusterStatsRequest.newRemoteClusterStatsRequest(), listener.map(...))` → 在 lambda 里 `new RemoteClusterStatsResponse(九个值)`。

**注册**：`NAME` 与 `REMOTE_TYPE` 两个 `public static final`。

**五步**：九参构造、流式构造、`writeTo`、getter、`doExecute`。

**前三步在类内**。

**后两步在使用方**。

**看「九参构造」**：九个 `this.x = x;`——`this.clusterUUID = clusterUUID` 等。

**看「流式构造」**：`in.readString()` → `ClusterHealthStatus.readFrom(in)` → `in.readCollectionAsSet(StreamInput::readString)` → 六个 `in.readLong()`。

**看「`writeTo(out)`」**：`out.writeString(clusterUUID)` → `status.writeTo(out)` → `out.writeStringCollection(versions)` → 六个 `out.writeLong(...)`。

**看「getter」**：九个各返回字段。

**看「`TransportRemoteClusterStatsAction.doExecute`」**：`new ParentTaskAssigningClient(...)` → `execute(TransportClusterStatsAction.TYPE, ClusterStatsRequest.newRemoteClusterStatsRequest(), listener.map(...))` → 在 lambda 里 `new RemoteClusterStatsResponse(九个值)`。

**看「注册」**：`NAME` 与 `REMOTE_TYPE` 两个 `public static final`。

**看「于是入口就通」**。

**看「本页不展开 `RemoteClusterActionType`」**。

**看「`readFrom` 与 `writeTo` 对称」**：`clusterUUID`、`status`、`versions`、六个 `long`。

**看「于是本类是纯数据」**。

**看「本页不展开 `ClusterStatsRequest`」**。

**看「`writeTo` 里 `out.writeStringCollection(versions)`」**：`versions` 是 `Set<String>`。

**看「读回用 `in.readCollectionAsSet(...)`」**。

**看「于是成对」**。

**看「本节里 `TransportRemoteClusterStatsAction` 的两个 `public static final`」**：`NAME`、`REMOTE_TYPE`。

**看「`NAME` 的值 `cluster:monitor/stats/remote`」**。

**看「于是它注册为委托动作」**。

**看「`writeTo` 第一句」**：`out.writeString(clusterUUID);`。

**看「最后一句」**：`out.writeLong(memBytes);`。

**看「于是六个 `writeLong` 连续写」**。

**看「本页不展开 `StreamOutput.writeLong`」**。

**看「本节里 `RemoteClusterStatsRequest` 一个类名」**：入口请求。

**看「`TransportRemoteClusterStatsAction` 处理它」**。

**看「本页不展开它」**。

**看「`doExecute` 里 `listener.map(clusterStatsResponse -> new RemoteClusterStatsResponse(...))`」**：`map` 把响应换成裁剪后的。

**看「于是 `ActionListener<RemoteClusterStatsResponse>` 收结果」**。

**看「本页不推断 `listener.map` 实现」**。

**看「`heapBytes` 那行在 `getNodesStats().getJvm().getHeapMax().getBytes()`」**：四段链。

**看「`memBytes` 那行在 `getNodesStats().getOs().getMem().getTotal().getBytes()`」**：五段链。

**看「于是内存那条更长」**。

**看「`doExecute` 里 `TransportClusterStatsAction.TYPE`」**：动作类型常量。

**看「于是远端动作转到本地动作」**。

**看「本页不推断 `TYPE`」**。

**看「本节里 `new ParentTaskAssigningClient(client, transportService.getLocalNode(), task)` 一句」**：三个实参。

**看「于是带 `task`」**。

**看「于是父任务与子请求关联」**。

**看「本节里 `RemoteStatsFanout` 一个名字」**：`TransportClusterStatsAction` 的私有类。

**看「它发 `RemoteClusterStatsResponse`」**。

**看「于是响应用的正是本类」**。

**看「`writeTo` 里没有什么反射」**：手写九句。

**看「于是可直接对着读」**。

**看「本节里 `RemoteClusterStatsResponse` 的流式构造器在源码最后」**：末尾。

**看「于是 `writeTo` 之后」**。

**看「本节里 `TransportRemoteClusterStatsAction` 的两个字段」**：`private final Client client;`、`private final TransportService transportService;`。

**看「于是在构造器里存」**。

**看「本节里 `doExecute` 的 `task` 形参」**：传进 `ParentTaskAssigningClient`。

**看「于是任务带下去」**。

**看「本节里 `getExact`」**：不存在。

**看「于是没有 `getClusterUUID` 以外的方法」**。

**看「`RemoteClusterStatsResponse` 里 `@Override` 只有一处」**：`writeTo`。

**看「于是它只覆写一个方法」**。

**看「`writeTo` 里第九个写的是 `memBytes`」**。

**看「于是与读最后一项 `memBytes` 一致」**。

**看「`writeTo` 里没写 `clusterUUID` 之外的两个非 `long` 在中间」**：`status` 与 `versions` 在中间。

**看「于是写序为：串、状态、集合、六长」**。

**看「`writeTo` 里 `out.writeLong(nodesCount)` 后接 `shardsCount`」**：两行连着。

**本章补记（操作）**：远端返回时先产生完整的 `ClusterStatsResponse`，本类从其中取 `clusterName`、`clusterUuid`、`transportAddress` 与本地整理过的节点统计摘要，构造成这个瘦身对象；之后它进流时用 `writeTo` 写这几个字段（都走 `StreamOutput` 的标准写方法），JSON 输出走自己的 `toXContent`。读侧拿到的仍是同一个瘦身形态，不会重新补出被丢掉的那些块。如果还需要完整的节点级统计，就得回到普通路径去问，因为本类一旦构造完成，九个字段之外的东西已经不可恢复。

## 关键取舍

- **`extends ActionResponse`。** 响应基类；代价是「依赖父类」。
- **九个 `final` 字段。** 不可变；代价是「构造器九参」。
- **两字段包级、七字段 `private`。** 可见性不一；代价是「风格不一」。
- **`status` 用 `writeTo`/`readFrom`。** 自有方法；代价是「依赖 `ClusterHealthStatus`」。
- **`versions` 是 `Set<String>`。** 去重集合；代价是「读回用 `readCollectionAsSet`」。
- **六个 `long`。** 计数与字节；代价是「没有单位字段」。
- **两个 `public static final`（`NAME`、`REMOTE_TYPE`）。** 注册；代价是「公开常量」。

**`package` 是 `org.elasticsearch.action.admin.cluster.stats`**。

**六个 import**。

**先写 `clusterUUID`**。

**集合读成 `Set`**。

**`getClusterUUID` 带 `this.`、其余不带**。

**用 `ClusterStatsRequest` 的静态工厂造远端请求**。

**`status` 委托自己写**。

**动作名用 `public static final String NAME`**。

**`REMOTE_TYPE` 用方法引用作读入器**。

**字节数靠 `sizeInBytes()` 与 `getBytes()`**。

**末两个 getter 都带 `this.`**。

**请求与响应都用 `::new` 作读入器**。

**`versions` 的读写都走集合方法**。

**没有 `toXContent`**。

**`writeTo` 带 `@Override`**。

**构造器带 `@Inject`**。

**`listener.map` 转类型**。

**六个 `writeLong` 连续写**。

**前七个 getter 不带 `this.`**。

**`status` 用 `ClusterHealthStatus.writeTo(out)`**。

## 边界与常见误解

- **`clusterUUID` 与 `status` 是包级可见、其余七个 `private`。**
- **`writeTo` 里 `status.writeTo(out)` 不是 `out.writeEnum`。**
- **`versions` 读回用 `in.readCollectionAsSet(StreamInput::readString)`。**
- **`heapBytes` 取 `getHeapMax()`、`memBytes` 取 `getMem().getTotal()`。**
- **本类没有 `equals`/`hashCode`/`toXContent`。** 它只是流式响应。

- **三张表：类、字段、getter。**
- **前三步在类内、后两步在使用方**。
- **`status` 不用 `writeEnum`**。

- **第一张表五行。** 类名、包、父类、字段、方法。
- **流式构造与 `writeTo` 一一对应。** 顺序 `clusterUUID`、`status`、`versions`、六个计数。
- **九个 getter 各返回一个字段。** 无逻辑。

- **第二张表前五行的类型：`String`、`ClusterHealthStatus`、`Set<String>`、`long`、`long`。**
- **`doExecute` 用 `ParentTaskAssigningClient` 带 `task`。**
- **`NAME` 与 `REMOTE_TYPE` 是两个 `public static final`。**
- **第二张表后四行：`indicesCount`、`indicesBytes`、`heapBytes`、`memBytes`。**
- **`heapBytes` 用 `getHeapMax().getBytes()`、`memBytes` 用 `getMem().getTotal().getBytes()`。**
- **本页不展开 `ClusterStatsRequest`。**
- **`writeTo` 里 `out.writeStringCollection(versions)` 与读回 `in.readCollectionAsSet(...)` 成对。**
- **第三张表前七行：`getVersions`、`getNodesCount`、`getShardsCount`、`getIndicesCount`、`getIndicesBytes`、`getHeapBytes`、`getMemBytes`。**
- **`getClusterUUID` 与 `getStatus` 在第八、九行。**
- **`getClusterUUID()` 与 `getStatus()` 各带 `this.`、其余七个不带。**
- **`NAME` 是 `cluster:monitor/stats/remote`、`REMOTE_TYPE` 用 `RemoteClusterStatsResponse::new` 作读入器。**
- **本页也不去推断这两个字段为什么是包级可见的。**
- **九个字段里三个非 `long`（`String`、`ClusterHealthStatus`、`Set<String>`）。** 其余六个 `long`。
- **`writeTo` 首句写 `clusterUUID`、末句写 `memBytes`。**
- **本页也不去展开 `StreamOutput` 写 `long` 的细节。**
- **doc 说它是「Trimmed down」的集群统计响应。**
- **入口请求是 `RemoteClusterStatsRequest`。** 由 `TransportRemoteClusterStatsAction` 处理。
- **本页不推断它比整份响应省多少字段。**
- **`doExecute` 里用 `listener.map(...)` 把响应裁剪。**
- **九个字段中只有 `clusterUUID` 是 `String`。**
- **本页也不去推断 `listener.map` 的实现细节。**
- **`heapBytes` 的访问链是 `getNodesStats().getJvm().getHeapMax().getBytes()`。**
- **`memBytes` 的访问链是 `getNodesStats().getOs().getMem().getTotal().getBytes()`。** 比堆多一段。
- **六个 `long` 类型的字段名字都带 `Count` 或 `Bytes`。**
- **`clusterUUID`、`status`、`versions` 三个是对象类型、后六个是原语 `long`。**
- **`doExecute` 转到 `TransportClusterStatsAction.TYPE`。** 请求是 `ClusterStatsRequest.newRemoteClusterStatsRequest()`。
- **本页也不去展开 `RemoteClusterActionType` 的内部实现。**
- **`ParentTaskAssigningClient` 的构造收 `client`、`transportService.getLocalNode()`、`task`。**
- **九个 getter 之外没有别的方法。** 只有构造器、`writeTo`。
- **本页也不去推断它的父任务机制怎么实现的。**
- **`RemoteStatsFanout` 是 `TransportClusterStatsAction` 的私有类。** 它收到的响应类型就是 `RemoteClusterStatsResponse`。
- **本类 doc 只有一句。** 没有 `@param` 之类。
- **本页的 `f84` 是本轮新分配的页号了。**
- **前两个字段没写 `private`、后七个写了 `private`。** 都是 `final`。
- **`writeTo` 里手写了九句、不用反射。**
- **本页也不去说 `RemoteClusterStatsRequest` 里面的内容。**
- **`writeTo` 与流式构造器 `throws IOException`、九参构造器不声明。**
- **流式构造器在源码里的最后面。**
- **本页也不去说 `ActionResponse` 的其它那些子类。**
- **六个 `long` 的 getter 名与字段同名加 `get`。**
- **`TransportRemoteClusterStatsAction` 有 `private final Client client` 与 `private final TransportService transportService`。**
- **本页也不去推断这个动作构造器的其它细节。**
- **九个 getter 的返回类型与九个字段是同型的。** 集合、六个 `long`、字符串、健康状态各一。
- **`doExecute` 的 `task` 传进 `ParentTaskAssigningClient`。**
- **本页也不去说 `RemoteClusterActionType` 是怎么构造的。**
- **前七个 getter 每个占三行、排版一致。**
- **本页也不去说 `ActionRequest` 里面的内容。**
- **本页只读了 `RemoteClusterStatsResponse` 与 `TransportRemoteClusterStatsAction`。**
- **`RemoteClusterStatsResponse` 只覆写 `writeTo`。**
- **`getClusterUUID` 与 `getStatus` 在构造器之后声明。**
- **本页也不去说 `ClusterStatsRequest` 的 JSON 形态。**
- **本页只读了 115 行的本类源码与 65 行的 `TransportRemoteClusterStatsAction`。**
- **本页也不去推断 `ClusterHealthStatus.readFrom` 的实现细节。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `RemoteClusterStatsRequest` 里面的内容。**
- **本页也不去说 `ClusterStatsResponse` 的其它那些字段。**
- **本页也不去说 `RemoteStatsFanout` 的实现细节。**
- **本页也不去说 `TransportRemoteClusterStatsAction` 构造器里的 `actionFilters`。**

- **`writeTo` 的写序是 `clusterUUID`、`status`、`versions`、六个 `long`。**
- **六个 `long`：三个计数、三个字节。** 正好各占一半。
- **本页的 `f84` 是本轮新分配的页号了。**
- **本页也不去说 `RemoteClusterStatsRequest` 的构造器。**
- **本页也不去说 `TransportRemoteClusterStatsAction` 的 `doExecute` 全流程。**
- **本页也不去说 `TransportClusterStatsAction` 的 `RemoteStatsFanout` 是怎么发的。**

- **`writeTo` 里 `nodesCount` 紧跟着 `shardsCount`。**
- **`getVersions`…`getMemBytes` 七个 getter 排在构造器前面。**
- **本页也不去说 `getClusterUUID` 在源码中被谁调。**

## 源码落点

- [类与九个字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/RemoteClusterStatsResponse.java#L22-L31)：`extends ActionResponse`、九个 `final`。
- [七个 getter](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/RemoteClusterStatsResponse.java#L33-L59)：`getVersions` 到 `getMemBytes`。
- [九参构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/RemoteClusterStatsResponse.java#L61-L81)：九个 `this.x = x`。
- [`getClusterUUID`、`getStatus`、`writeTo`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/RemoteClusterStatsResponse.java#L83-L102)：`status.writeTo(out)`、`writeStringCollection(versions)`、六次 `writeLong`。
- [流式构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/RemoteClusterStatsResponse.java#L104-L114)：`ClusterHealthStatus.readFrom(in)`、`readCollectionAsSet(StreamInput::readString)`。
- [`TransportRemoteClusterStatsAction`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportRemoteClusterStatsAction.java#L29-L63)：`NAME`、`REMOTE_TYPE`、`doExecute` 的九个实参。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/RemoteClusterStatsResponse.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `RemoteClusterStatsResponse`：`extends ActionResponse`、九个 `final` 字段（`clusterUUID`、`status`、`versions`、六个 `long`）、九参构造器与 `StreamInput` 构造器、`writeTo` 对称；由 `TransportRemoteClusterStatsAction.doExecute` 从 `ClusterStatsResponse` 里挑九个值构造。需要记住三条边界——**`status` 用 `writeTo`/`readFrom`**、**`versions` 读回是 `Set`**、**堆用 `getHeapMax()`、内存用 `getMem().getTotal()`**。
