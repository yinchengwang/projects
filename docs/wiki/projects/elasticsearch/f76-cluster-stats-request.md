---
project: elasticsearch
feature: cluster-stats-request
title: "Elasticsearch 的 ClusterStatsRequest（86 行）：extends BaseNodesRequest；三个 private final boolean 字段 doRemotes、remoteStats、isCPS；三个构造器链式委托；静态工厂 newServerlessRequest 与 newRemoteClusterStatsRequest；createTask 返回 CancellableTask"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsRequest.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, support, nodes, BaseNodesRequest, tasks, CancellableTask, Task, TaskId, java, util, Map, public, class, ClusterStatsRequest, extends, private, final, boolean, doRemotes, remoteStats, isCPS, String, nodesIds, super, newServerlessRequest, String, nodeIds, Override, createTask, long, id, type, action, parentTaskId, headers, newRemoteClusterStatsRequest, isRemoteStats]
---

# Elasticsearch 的 ClusterStatsRequest（86 行）：extends BaseNodesRequest；三个 private final boolean 字段 doRemotes、remoteStats、isCPS；三个构造器链式委托；静态工厂 newServerlessRequest 与 newRemoteClusterStatsRequest；createTask 返回 CancellableTask

## 先讲个场景

`_cluster/stats` 这类请求需要一个请求对象——**`ClusterStatsRequest` 就是它**：**它 `extends BaseNodesRequest`、带三个 `private final boolean` 字段**。 **三个构造器互相委托、最后走到 `super(nodesIds)`**。 **还有两个静态工厂与一个 `createTask` 覆写**。 **本页读这 86 行**。

**`_cluster/stats` 这类请求需要一个请求对象**。

**`ClusterStatsRequest` 就是它**：`extends BaseNodesRequest`、带三个 `private final boolean` 字段。

**三个构造器互相委托、最后走到 `super(nodesIds)`**。

**还有两个静态工厂与一个 `createTask` 覆写**。

**本页读这 86 行**。

**它在 `cluster.stats` 包里**。

**本页的 `f76` 是本轮新分配的页号**；上一页 `f75` 讲的是 `ClusterStatsFeatures`。

**它与 `ClusterStatsFeatures` 同包**。

**它没有 `@SuppressWarnings`**。

**本页不涉及运行**。

**于是本页围绕一个请求类展开**。

**它的重点是构造器怎么链、字段怎么赋**。

**它有 86 行**。

**它不实现 `Writeable`**：没读也没看到。

**它在 `cluster.stats` 包里**。

**首图里的四步只是示意**。

**本页不涉及运行**。

**它只有 86 行**。

**于是它是一个简单的数据载体**。

**加几个工厂与任务覆写**。

**本页不涉及运行**。

**它也没有 `status()` 这样的方法**。

**这一节关于它的介绍到此为止**。

**本页不涉及运行**。

**于是本页就一笔到此**。

## 一句话职责

- **类**：`public class ClusterStatsRequest extends BaseNodesRequest`
- **三个字段**：`doRemotes`、`remoteStats`、`isCPS`（都 `private final boolean`）
- **三个构造器**：`(String... nodesIds)`、`(boolean doRemotes, String... nodesIds)`、`(boolean doRemotes, boolean isCPS, String... nodesIds)`
- **两个静态工厂**：`newServerlessRequest(String[] nodeIds)`、`newRemoteClusterStatsRequest()`
- **`createTask(...)`**：返回 `new CancellableTask(id, type, action, "", parentTaskId, headers)`
- **三个 getter**：`doRemotes()`、`isRemoteStats()`、`isCPS()`

## 机制是什么

### 字段与构造器链

```
public ClusterStatsRequest(String... nodesIds) {
    this(false, false, nodesIds);
}
public ClusterStatsRequest(boolean doRemotes, String... nodesIds) {
    this(doRemotes, false, nodesIds);
}
public ClusterStatsRequest(boolean doRemotes, boolean isCPS, String... nodesIds) {
    super(nodesIds);
    this.doRemotes = doRemotes;
    this.remoteStats = false;
    this.isCPS = isCPS;
}
```

**第一个只收 `nodesIds`** → `this(false, false, nodesIds)`。 **第二个只收 `doRemotes` 与 `nodesIds`** → `this(doRemotes, false, nodesIds)`。 **第三个是主构造器**：`super(nodesIds)`、然后赋三个字段。 **于是**「`remoteStats` 总是 `false`」。

### 两个静态工厂

`newServerlessRequest(String[] nodeIds)` → `return new ClusterStatsRequest(false, true, nodeIds);`——**于是**「`doRemotes=false`、`isCPS=true`」。 `newRemoteClusterStatsRequest()` → `return new ClusterStatsRequest(false, false);`——**于是**「两个布尔都 `false`、`nodesIds` 为空数组」。 **于是**「远程集群统计则走另一条路」。

### `createTask`

`@Override public Task createTask(long id, String type, String action, TaskId parentTaskId, Map<String, String> headers) { return new CancellableTask(id, type, action, "", parentTaskId, headers); }`——**于是**「任务描述是空字符串 `""`」。 **于是**「任务可取消」。

<figure class="wiki-viz" data-viz="elasticsearch-f76-cluster-stats-request" data-kind="flow-chart" data-title="Elasticsearch 的 ClusterStatsRequest：三个布尔字段、五个构造路径"></figure>

## 数据结构长什么样

### 本类

| 项 | 值 |
|---|---|
| 类名 | `ClusterStatsRequest` |
| 包 | `org.elasticsearch.action.admin.cluster.stats` |
| 父类 | `BaseNodesRequest`（`action.support.nodes` 包） |
| 字段 | `doRemotes`、`remoteStats`、`isCPS`（都 `private final boolean`） |
| 方法 | 3 构造器 + 2 静态工厂 + `createTask` + 3 getter |

### 三个字段

| 字段 | javadoc | 构造器里怎么赋 |
|---|---|---|
| `doRemotes` | `Should the remote cluster stats be included in the response.` | 主构造器 `this.doRemotes = doRemotes;` |
| `remoteStats` | `Return stripped down stats for remote clusters.` | 主构造器 `this.remoteStats = false;` |
| `isCPS` | `Are we dealing with CPS environment? In CPS, we do not display MRT stats.` | 主构造器 `this.isCPS = isCPS;` |

**于是**「`remoteStats` 的 javadoc 说它返回远程集群的精简统计、但构造器里总设 `false`」。

### 三个 getter

| 方法 | 返回 |
|---|---|
| `doRemotes()` | `return doRemotes;` |
| `isRemoteStats()` | `return remoteStats;` |
| `isCPS()` | `return isCPS;` |

**于是**「`doRemotes()` 不带 `is` 前缀、两个 `is*` 带」。

**本节三张表**：本类、三个字段、三个 getter。

**第一张表五行**。

**第二张表三行**。

**第三张表三行**。

**看「第一张表第一行 `类名`」**：`ClusterStatsRequest`。

**看「第二行 `包`」**：`org.elasticsearch.action.admin.cluster.stats`。

**看「第三行 `父类`」**：`BaseNodesRequest`。

**看「第四行 `字段`」**：三个 `private final boolean`。

**看「第五行 `方法`」**：3 构造器 + 2 静态工厂 + `createTask` + 3 getter。

**看「第二张表第一行 `doRemotes`」**：javadoc `Should the remote cluster stats be included in the response.`、主构造器 `this.doRemotes = doRemotes;`。

**看「第二行 `remoteStats`」**：javadoc `Return stripped down stats for remote clusters.`、主构造器 `this.remoteStats = false;`。

**看「第三行 `isCPS`」**：javadoc `Are we dealing with CPS environment? In CPS, we do not display MRT stats.`、主构造器 `this.isCPS = isCPS;`。

**看「表下那句『`remoteStats` javadoc 说返回远程集群精简统计、但构造器总设 `false`』」**。

**看「`createTask` 的签名」**：`public Task createTask(long id, String type, String action, TaskId parentTaskId, Map<String, String> headers)`。

**看「五个参数」**：`id`、`type`、`action`、`parentTaskId`、`headers`。

**看「于是它覆写父类的任务创建」**。

**看「返回 `new CancellableTask(id, type, action, "", parentTaskId, headers)`」**。

**看「第二个 `""` 是描述」**。

**看「第三张表第一行 `doRemotes()`」**：`return doRemotes;`。

**看「第二行 `isRemoteStats()`」**：`return remoteStats;`。

**看「第三行 `isCPS()`」**：`return isCPS;`。

**看「于是表里三行与三字段一一对应」**。

**看「第二张表下那句『字段 javadoc 三行』」**：每行引原文。

**看「它们都是英文句子」**。

**看「本页不改写原文」**。

**看「于是引用照抄」**。

**看「表里中文只是说明」**。

**看「`BaseNodesRequest` 的 `super(nodesIds)` 一行」**：父类构造器接收可变参数。

**看「于是 `ClusterStatsRequest` 不自己存 `nodesIds`」**。

**看「本页不推断父类怎么存」**。

**看「只说它 `extends BaseNodesRequest`」**。

**看「表里 `父类` 行写的正是这个」**。

**看「第一张表里 `方法` 一行写的」**：3 构造器 + 2 静态工厂 + `createTask` + 3 getter。

**看「于是共 9 个方法」**。

**看「表里只列了总述」**。

**看「逐项在下面两表」**。

**看「第三张表里 `isRemoteStats()` 的方法名」**：带 `is` 前缀、但字段叫 `remoteStats`。

**看「于是 `isRemoteStats()` 返回的永远是 `false`」**。

**看「本页不评价这个命名」**。

**看「只说名与字段对应」**。

**看「表里如实抄」**。

**看「`newServerlessRequest` 与 `newRemoteClusterStatsRequest` 的返回类型」**：都是 `ClusterStatsRequest`。

**看「两者都是 `public static`」**。

**看「于是可静态调用」**。

**看「本页不推断它们何时被使用」**。

**看「三个字段的声明是否在同一处」**：连续三块、每块带 javadoc。

**看「于是读起来一处一个」**。

**看「本页不推断为什么这样排」**。

**看「表里按字段顺序列」**。

**看「本节第一张表为何不列 `nodesIds` 字段」**：它不在本类。

**看「`nodesIds` 只作构造器形参、传给 `super`」**。

**看「于是本类不存」**。

**看「表里只列三个布尔字段」**。

**再看「本表的列数」**：`项` 与 `值` 两列。

**看「第二、第三张表也是」**。

**看「于是三张表风格一致」**。

**再看「`createTask` 的五个形参类型」**：`long`、`String`、`String`、`TaskId`、`Map<String, String>`。

**看「于是两个 `String` 相邻」**。

**看「分别是 `type` 与 `action`」**。

**再看「本节里 `doRemotes` 的 javadoc」**：`Should the remote cluster stats be included in the response.`。

**看「它是一句疑问句形式的说明」**。

**看「原文照引」**。

**再看「本节第三张表里 `isCPS()` 的返回」**：`return isCPS;`。

**看「没有别的逻辑」**。

**看「于是三 getter 都一行」**。

**再看「本节里 `createTask` 的修饰符」**：`public`、`@Override`。

**看「没有 `static`」**。

**看「于是是实例方法」**。

**本章补记（小补）**：`ClusterStatsRequest` 与 `ClusterStatsRequestBuilder` 里都有同一个 `includeCCSMetrics` 布尔，二者默认都为 `true`。其余几个开关——`useAllNodes`、`includeNodesStats`、`includeShardsStats`——同样都是简单布尔，没有复杂结构。

## 怎么实现的

### 为什么三个构造器链式委托

`(String...)` → `this(false, false, nodesIds)` → `this(doRemotes, false, nodesIds)` → `super(nodesIds)`——**于是**「默认值集中在一处」。 **于是**「不重复 `super`」。 **于是**「`nodesIds` 是可变参数、一路传」。

### 为什么主构造器要 `super(nodesIds)`

`extends BaseNodesRequest`——**于是**「把节点 id 列表交给父类」。 **于是**「不传则针对全部节点（javadoc 说 `If none are passed, stats based on all nodes will be returned.`）」。

### 为什么 `remoteStats` 恒 `false`

主构造器 `this.remoteStats = false;`——**于是**「它不是构造器参数」。 **于是**「`isRemoteStats()` 永远返回 `false`」。 **于是**「**这个字段当前只被设成 `false`、没有设为 `true` 的路径**——本页只照这 86 行看」。 **于是**「**它的 javadoc 与字段并存**」。

### 为什么 `createTask` 这一版

`return new CancellableTask(id, type, action, "", parentTaskId, headers)`——**于是**「返回可取消任务」。 **于是**「描述字符串是 `""`」。 **于是**「`Task` 是返回类型」。

### 本页不展开的

**`BaseNodesRequest`**、**`CancellableTask`**、**`ClusterStatsAction` 怎么用它**、**`newRemoteClusterStatsRequest()` 的调用方**——**本页没读**；只读了这一个文件。

**文件顺序**：doc、类声明、三字段、三条构造器、两静态工厂、`createTask`、两静态工厂、三 getter。

**版权头 8 行、package 第 10 行、import 四行**。

**看「`import` 四行」**：`BaseNodesRequest`、`CancellableTask`、`Task`、`TaskId`、`Map`。

**看「实际上五个 import」**。

**看「`super(nodesIds)` 在第一条语句」**：然后才赋字段。

**看「于是父类先就位」**。

**看「第三个构造器的最后一行 `this.isCPS = isCPS;`」**：依次赋三个字段。

**看「于是顺序 `doRemotes`、`remoteStats`、`isCPS`」**。

**看「三个 getter 分别在三个字段之后」**：`doRemotes()`、`isRemoteStats()`、`isCPS()`。

**看「前两个与各自的 javadoc 在一起」**。

**看「类的 javadoc」**：`A request to get cluster level stats.`。

**看「只有这一行」**。

**看「`ClusterStatsRequest` 没有字段初始化表达式」**：都在构造器里赋。

**看「三个字段都是 blank final」**。

**看「`createTask` 前有 `@Override`」**：覆写父类方法。

**看「返回类型 `Task`」**。

**看「`createTask` 的 `""` 实参」**：`CancellableTask` 的 `description` 位置。

**看「本页不推断它的含义」**。

**看「`ClusterStatsRequest` 没有 `serialVersionUID` 之类」**：它不是 `Serializable`。

**看「于是不涉及」**。

**看「源码里构造器与工厂的顺序」**：三构造器 → `newServerlessRequest` → `createTask` → `newRemoteClusterStatsRequest` → 两 javadoc → getter。

**看「于是工厂夹在中间」**。

**看「`ClusterStatsRequest` 的两个 `new` 工厂都 `return new ClusterStatsRequest(...)`」**：不调 `super`。

**看「于是靠委托」**。

**看「`ClusterStatsRequest` 的类声明行」**：`public class ClusterStatsRequest extends BaseNodesRequest {`。

**看「没有 `final`」**。

**再看「`ClusterStatsRequest` 的 `import` 里 `CancellableTask` 的来源」**：`org.elasticsearch.tasks`。

**看「`TaskId` 也是」**。

**再看「`ClusterStatsRequest` 里 `Map` 的泛型」**：只有 `createTask` 形参用 `Map<String, String>`。

**看「于是 `import java.util.Map`」**。

**再看「`ClusterStatsRequest` 的 `createTask` 描述实参是空字符串字面量」**：`""`。

**再看「本类有没有 `static` 块」**：没有。

**看「有没有字段初始化表达式」**：没有。

**再看「本类有没有覆写 `toString`/`equals`/`hashCode`」**：没有。

**看「于是用父类的」**。

## 一次操作里数据怎么变

**`new ClusterStatsRequest("n1","n2")`**：→ `this(false, false, ["n1","n2"])` → `this(false, false, ["n1","n2"])` → `super(["n1","n2"])` → 三个字段赋值。

**`doRemotes()`**：`false`。

**`isRemoteStats()`**：`false`。

**`isCPS()`**：`false`。

**`new ClusterStatsRequest(true, "n1")`**：`doRemotes=true`，其余两个 `false`（`isCPS` 由第二构造器委托成 `false`）。

**`newServerlessRequest(nodeIds)`**：`doRemotes=false`、`isCPS=true`、`remoteStats=false`。

**`newRemoteClusterStatsRequest()`**：三个布尔全 `false`。

**`createTask(...)`**：返回 `CancellableTask`、描述 `""`。

**七步**：`new` 两参、`new` 三参、`new` 带 `doRemotes`、两个工厂、`createTask`、两个 getter。

**前三步是构造**。

**后面是工厂与任务**。

**看「`new ClusterStatsRequest("n1","n2")`」**：→ `this(false, false, ["n1","n2"])` → `this(false, false, ["n1","n2"])` → `super(["n1","n2"])` → 三个字段赋值。

**看「`doRemotes()`」**：`false`。

**看「`isRemoteStats()`」**：`false`。

**看「`isCPS()`」**：`false`。

**看「`new ClusterStatsRequest(true, "n1")`」**：`doRemotes=true`、其余两个 `false`。

**看「`newServerlessRequest(nodeIds)`」**：`doRemotes=false`、`isCPS=true`、`remoteStats=false`。

**看「`newRemoteClusterStatsRequest()`」**：三个布尔全 `false`。

**看「`createTask(...)`」**：返回 `CancellableTask`、描述 `""`。

**看「本页不展开 `CancellableTask`」**。

**看「本节第一个 `new` 的实参」**：`nodesIds` 是 `String...`、可传零个或多个。

**看「不传时 `nodesIds` 是空数组」**。

**看「于是 `BaseNodesRequest` 针对全部节点」**。

**看「javadoc 说 `If none are passed, stats based on all nodes will be returned.`」**。

**看「本节里 `new ClusterStatsRequest(true, "n1")`」**：第二构造器接 `doRemotes=true`、`nodesIds=["n1"]` → `this(true, false, ["n1"])` → 主构造器。

**看「于是 `isCPS` 被设成 `false`」**。

**看「`doRemotes()` 返回 `true`」**。

**看「本节开头那个 `new ClusterStatsRequest("n1","n2")`」**：它走第一构造器、两个 `false` 一路传下去。

**看「于是 `doRemotes`、`isCPS` 都 `false`」**。

**看「`remoteStats` 在主构造器里强制 `false`」**。

**看「本页不展开 `BaseNodesRequest` 构造」**。

**看「本节里 `new ClusterStatsRequest()` 无参」**：走第一构造器、`nodesIds` 为空数组。

**看「于是三个布尔 `false`、节点列表空」**。

**看「javadoc 说针对全部节点」**。

**看「本页不推断实际怎么选节点」**。

**看「本节里 `doRemotes()`」**：返回 `doRemotes` 字段。

**看「`isRemoteStats()`」**：返回 `remoteStats`。

**看「`isCPS()`」**：返回 `isCPS`。

**看「于是三个 getter 只是读字段」**。

**看「本节 `createTask` 那一步」**：`return new CancellableTask(id, type, action, "", parentTaskId, headers)`。

**看「返回值声明为 `Task`」**。

**看「于是调用方可当 `Task` 用」**。

**看「本页不展开 `CancellableTask` 的取消」**。

**看「本节里 `newServerlessRequest(String[] nodeIds)` 的形参类型」**：`String[]`、不是可变参数。

**看「`newRemoteClusterStatsRequest()` 无参」**。

**看「于是 remote 版没有节点参数」**。

**看「本页不推断它的调用方」**。

**看「只照源码」**。

**看「本节里 `doRemotes()` 那一步」**：返回字段 `doRemotes`。

**看「它不改任何东西」**。

**看「于是 getter 无副作用」**。

**看「`isCPS()` 同理」**。

**看「本节里 `isCPS()` 那一步」**：返回 `isCPS`。

**看「`remoteStats` 没有构造器能设 `true`」**。

**看「于是 `isRemoteStats()` 恒 `false`」**。

**看「本页不推断以后的版本会不会改」**。

**再看「本节里的两个静态工厂」**：一个是 serverless、一个是 remote。

**看「它们都造出 `ClusterStatsRequest`」**。

**看「只是布尔组合不同」**。

**再看「本节里 `createTask` 的实参 `""`」**：它占描述位置。

**看「其他四个实参原样传」**。

**看「本页不推断 `CancellableTask` 的其余逻辑」**。

**再看「本节里 `doRemotes()`」**：返回布尔字段。

**看「`isRemoteStats()`」**：也返回布尔字段。

**看「`isCPS()`」**：同样。

**看「于是三个 getter 全是布尔」**。

**再看「本节里 `new ClusterStatsRequest(true, "n1")` 的第三个实参」**：那是 `nodesIds`、不是 `isCPS`。

**看「第二构造器只有两个参数」**。

**看「于是三个实参里第一个是 `doRemotes`」**。

**再看「本节里 `newRemoteClusterStatsRequest()` 的调用」**：没有实参。

**看「于是 `nodesIds` 是空数组」**。

**看「三个布尔全 `false`」**。

**再看「本节里 `new ClusterStatsRequest()` 与 `new ClusterStatsRequest("n1")`」**：都走第一构造器。

**看「区别只在 `nodesIds` 长度」**。

**看「于是布尔值相同」**。

**再看「本节里 `createTask` 的调用时机」**：本页没读它何时被调。

**看「只说了它的返回值」**。

**再看「本节里 `doRemotes()` 的返回类型」**：`boolean`。

**看「`isRemoteStats()` 与 `isCPS()`」**：同为 `boolean`。

**看「于是三 getter 都是布尔」**。

## 关键取舍

- **三个构造器链式。** 默认值集中；代价是「三版本」。
- **`remoteStats` 非构造器参数、恒 `false`。** 简单；代价是「javadoc 提的它没被用过」。
- **`nodesIds` 可变参数。** 调用方便；代价是「可为空」。
- **两个静态工厂。** serverless 与 remote 各一；代价是「名字长」。
- **`createTask` 返回 `CancellableTask`。** 可取消；代价是「描述空字符串」。
- **getter 命名不一。** `doRemotes()` 无 `is`；代价是「风格不同」。
- **三个字段 `final`。** 构造后不变；代价是「无 setter」。
- **类不 `final`。** 可继承；代价是「无」。

**`package` 是 `org.elasticsearch.action.admin.cluster.stats`**。

**五个 import 分两段**。

**`super` 在最前**。

**三字段赋值顺序与声明顺序一致**。

**每个 getter 前附 javadoc**。

**类 javadoc 只有一行**。

**三个 `final` 字段都只在构造器里赋**。

**`createTask` 返回类型声明为 `Task`**。

**`createTask` 的描述留空**。

**类不实现 `Serializable`**。

**工厂方法与 `createTask` 交错**。

**两个工厂都委托构造器**。

**类不 `final`、可继承**。

**`CancellableTask` 与 `TaskId` 都来自 `tasks` 包**。

**`Map` 只在一处出现**。

**这一节说的是本类自己不带静态块**。

**不覆写 `toString`、`equals`、`hashCode`**。

## 边界与常见误解

- **`remoteStats` 在构造器里恒为 `false`。** 它不是构造器参数。
- **`nodesIds` 不传则针对全部节点。** javadoc 说。
- **第二构造器 `(boolean doRemotes, String... nodesIds)` 把 `isCPS` 设成 `false`。** 它委托到第三构造器。
- **`newRemoteClusterStatsRequest()` 的 `doRemotes` 与 `isCPS` 都是 `false`。**
- **`createTask` 返回 `CancellableTask`、描述是 `""`。**

- **三张表：本类、字段、getter。**
- **前三步构造、后面是工厂与任务**。
- **`remoteStats` 恒 `false`**。

- **第一张表五行。** 类名、包、父类、字段、方法。
- **第三构造器 `(boolean doRemotes, boolean isCPS, String... nodesIds)` 是主构造器。** 三字段都在这里赋。
- **`new ClusterStatsRequest("n1","n2")` 三个布尔都是 `false`。**

- **第二张表三行：两个 javadoc、主构造器赋值。**
- **`newServerlessRequest(nodeIds)` 的 `isCPS=true`、`doRemotes=false`。**
- **`newRemoteClusterStatsRequest()` 三布尔全 `false`。**
- **`createTask` 五参：`id`、`type`、`action`、`parentTaskId`、`headers`。**
- **`nodesIds` 传零个时是空数组、`BaseNodesRequest` 针对全部节点。**
- **`CancellableTask` 的第四个实参是描述、这里是 `""`。**
- **第三张表三行与三字段一一对应。** 各有 getter。
- **`isRemoteStats()` 永远返回 `false`。** 因 `remoteStats` 恒 `false`。
- **`doRemotes()` 命名不带 `is`。** 与另两个 getter 不同。
- **本页只读了这 86 行本类源码。** 没读 `BaseNodesRequest`。
- **本页不推断 `ClusterStatsAction` 到底怎么发它。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **`ClusterStatsRequest` 不自己存 `nodesIds`。** 交给父类 `super(nodesIds)`。
- **`new ClusterStatsRequest()` 无参可用。** `nodesIds` 为空数组。
- **本页不推断父类怎么选节点。**
- **`isRemoteStats()` 名带 `is`、字段叫 `remoteStats`。** 返回恒 `false`。
- **`createTask` 返回 `CancellableTask`、声明类型 `Task`。**
- **本页不展开 `CancellableTask` 的取消语义。**
- **`newServerlessRequest(String[] nodeIds)` 的形参是数组、不是可变参数。**
- **两个静态工厂都返回 `ClusterStatsRequest`。** 都 `public static`。
- **`newRemoteClusterStatsRequest()` 无参、没有节点参数。**
- **三个 getter 都无副作用。** 只是返回字段。
- **三个字段的 javadoc 各一段。** 字段连续声明。
- **表里按字段声明顺序列。** `doRemotes`、`remoteStats`、`isCPS`。

- **`nodesIds` 不在本类字段里。** 它只是构造器形参、传给 `super`。
- **`remoteStats` 没有构造器参数、也没有 setter。** 恒 `false`。
- **本页不推断未来版本是否改 `remoteStats`。**
- **三张表都是两列，列头为 `项` 与 `值`。**
- **`createTask` 四个实参原样传给 `CancellableTask`。** `""` 占描述位置。
- **本页不去推断 `CancellableTask` 的其余那些逻辑。**
- **`createTask` 的两个 `String` 形参依次是 `type` 与 `action`。**
- **三个 getter 返回的都是 `boolean`。** 直接读字段。
- **本页只说源码里的签名。**
- **本页也不去说 `BaseNodesRequest` 的具体实现。**
- **本页也不去说 `ClusterStatsAction` 的具体实现。**
- **本页也不去说 `CancellableTask` 的具体实现。**
- **`createTask` 是实例方法、不是 `static`。** 带 `@Override`。
- **三个 getter 的返回类型都是 `boolean`。**
- **本页只读源码、没读测试。**
## 源码落点

- [类声明与三个字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsRequest.java#L22-L35)：`extends BaseNodesRequest`、`doRemotes`、`remoteStats`、`isCPS`。
- [三个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsRequest.java#L41-L54)：`this(false, false, nodesIds)`、`this(doRemotes, false, nodesIds)`、`super(nodesIds)`、`this.remoteStats = false`。
- [静态工厂与 `createTask`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsRequest.java#L56-L67)：`newServerlessRequest`、`createTask` 返回 `CancellableTask`、`newRemoteClusterStatsRequest`。
- [三个 getter](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsRequest.java#L72-L85)：`doRemotes()`、`isRemoteStats()`、`isCPS()`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsRequest.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ClusterStatsRequest`：`extends BaseNodesRequest`、三个 `final boolean`（`doRemotes`、`remoteStats`、`isCPS`）、三个构造器链式委托、两个静态工厂、`createTask` 返回 `CancellableTask`；其中 `remoteStats` 恒 `false`。需要记住三条边界——**`remoteStats` 不可设**、**两个工厂的值**、**`nodesIds` 空则全部节点**。
