---
project: elasticsearch
feature: cluster-health-request-builder
title: "Elasticsearch 的 ClusterHealthRequestBuilder（121 行）：public class extends MasterNodeReadOperationRequestBuilder<ClusterHealthRequest, ClusterHealthResponse, ClusterHealthRequestBuilder>；构造器 super(client, TransportClusterHealthAction.TYPE, new ClusterHealthRequest(masterNodeTimeout))；十三个 set 方法（setIndices、setIndicesOptions、setTimeout、setWaitForStatus、setWaitForGreenStatus、setWaitForYellowStatus、setWaitForNoRelocatingShards、setWaitForNoInitializingShards、setWaitForActiveShards 两个重载、setWaitForNodes、setWaitForEvents）；setWaitForActiveShards 把 DEFAULT 换成 NONE"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequestBuilder.java
    symbols: [org, elasticsearch, action, admin, cluster, health, support, ActiveShardCount, IndicesOptions, master, MasterNodeReadOperationRequestBuilder, client, internal, ElasticsearchClient, ClusterHealthStatus, common, Priority, core, TimeValue, public, class, ClusterHealthRequestBuilder, extends, MasterNodeReadOperationRequestBuilder, ClusterHealthRequest, ClusterHealthResponse, ElasticsearchClient, client, TimeValue, masterNodeTimeout, super, TransportClusterHealthAction, TYPE, new, setIndices, String, indices, request, return, this, setIndicesOptions, final, IndicesOptions, indicesOptions, setTimeout, timeout, setWaitForStatus, ClusterHealthStatus, waitForStatus, setWaitForGreenStatus, waitForGreenStatus, setWaitForYellowStatus, waitForYellowStatus, setWaitForNoRelocatingShards, boolean, waitForRelocatingShards, waitForNoRelocatingShards, setWaitForNoInitializingShards, waitForNoInitializingShards, setWaitForActiveShards, ActiveShardCount, equals, DEFAULT, NONE, waitForActiveShards, int, setWaitForNodes, String, waitForNodes, setWaitForEvents, Priority, waitForEvents]
---

# Elasticsearch 的 ClusterHealthRequestBuilder（121 行）：public class extends MasterNodeReadOperationRequestBuilder<ClusterHealthRequest, ClusterHealthResponse, ClusterHealthRequestBuilder>；构造器 super(client, TransportClusterHealthAction.TYPE, new ClusterHealthRequest(masterNodeTimeout))；十三个 set 方法（setIndices、setIndicesOptions、setTimeout、setWaitForStatus、setWaitForGreenStatus、setWaitForYellowStatus、setWaitForNoRelocatingShards、setWaitForNoInitializingShards、setWaitForActiveShards 两个重载、setWaitForNodes、setWaitForEvents）；setWaitForActiveShards 把 DEFAULT 换成 NONE

## 先讲个场景

上一页读完 `ClusterHealthRequest`（九个等待条件）。 **Java 客户端里写 `client.admin().cluster().prepareHealth()` 拿到的是这个 `ClusterHealthRequestBuilder`**：**每个 `setXxx(...)` 把值转给 `request` 的对应方法，再 `return this`**。 **本页读这 121 行的 builder**。

**上一页读完 `ClusterHealthRequest`（九个等待条件）**。

**Java 客户端里写 `client.admin().cluster().prepareHealth()` 拿到的是这个 `ClusterHealthRequestBuilder`**。

**每个 `setXxx(...)` 把值转给 `request` 的对应方法，再 `return this`**。

**本页读这 121 行的 builder**。

**本页的 `f98` 是本轮新分配的页号**。

**于是本页的全部内容就先收束到这儿了**。

**`ClusterHealthRequestBuilder` 继承 `MasterNodeReadOperationRequestBuilder`**，三个类型参数分别写请求类 `ClusterHealthRequest`、响应类 `ClusterHealthResponse`、builder 自身。

**于是它是「主节点读操作」的请求构造器**。

**它落在包 `org.elasticsearch.action.admin.cluster.health` 里**、与 `ClusterHealthRequest` 同包。

**这一类请求的构造器只是转发；真正的等待语义都在 `ClusterHealthRequest` 里**。

**本页一条条对十三个 `set` 方法**。

**所以这一页的重点不是「怎么等」，而是「每个 `set` 对应哪个 `request` 方法」**。

**于是可以用它对照 Java 客户端里的写法**。

**`ClusterHealthRequestBuilder` 在文件里只有 121 行**。

**于是这个类完全可以在一屏里从头到脚全部看完**。

## 一句话职责

- **类**：`public class ClusterHealthRequestBuilder extends MasterNodeReadOperationRequestBuilder<ClusterHealthRequest, ClusterHealthResponse, ClusterHealthRequestBuilder>`
- **构造器**：`ClusterHealthRequestBuilder(ElasticsearchClient client, TimeValue masterNodeTimeout)`
- **十三个 set 方法**（`setIndices`、`setIndicesOptions`、`setTimeout`、`setWaitForStatus`、`setWaitForGreenStatus`、`setWaitForYellowStatus`、`setWaitForNoRelocatingShards`、`setWaitForNoInitializingShards`、`setWaitForActiveShards`×2、`setWaitForNodes`、`setWaitForEvents`）
- **没有字段**

## 机制是什么

### 类声明与构造器

`public class ClusterHealthRequestBuilder extends MasterNodeReadOperationRequestBuilder<ClusterHealthRequest, ClusterHealthResponse, ClusterHealthRequestBuilder>`。 构造器：`public ClusterHealthRequestBuilder(ElasticsearchClient client, TimeValue masterNodeTimeout) { super(client, TransportClusterHealthAction.TYPE, new ClusterHealthRequest(masterNodeTimeout)); }`——**于是**「三个类型参数是请求、响应、builder 自己」。 **于是**「构造器 `new ClusterHealthRequest(masterNodeTimeout)` 并传 `TransportClusterHealthAction.TYPE`」。

### 十三个 set 方法

`setIndices(String... indices)` → `request.indices(indices)`；`setIndicesOptions(final IndicesOptions indicesOptions)` → `request.indicesOptions(indicesOptions)`；`setTimeout(TimeValue timeout)` → `request.timeout(timeout)`；`setWaitForStatus(ClusterHealthStatus waitForStatus)` → `request.waitForStatus(waitForStatus)`；`setWaitForGreenStatus()` → `request.waitForGreenStatus()`；`setWaitForYellowStatus()` → `request.waitForYellowStatus()`；`setWaitForNoRelocatingShards(boolean waitForRelocatingShards)` → `request.waitForNoRelocatingShards(waitForRelocatingShards)`；`setWaitForNoInitializingShards(boolean waitForNoInitializingShards)` → `request.waitForNoInitializingShards(waitForNoInitializingShards)`；`setWaitForActiveShards(ActiveShardCount)` 与 `setWaitForActiveShards(int)`；`setWaitForNodes(String waitForNodes)` → `request.waitForNodes(waitForNodes)`；`setWaitForEvents(Priority waitForEvents)` → `request.waitForEvents(waitForEvents)`——**于是**「每个都 `return this`」。

### `setWaitForActiveShards(ActiveShardCount)` 的特例

`if (waitForActiveShards.equals(ActiveShardCount.DEFAULT)) { // the default for cluster health is 0, not 1 request.waitForActiveShards(ActiveShardCount.NONE); } else { request.waitForActiveShards(waitForActiveShards); } return this;`——**于是**「`DEFAULT` 在 builder 层就被换成 `NONE`」。 **于是**「注释写 `the default for cluster health is 0, not 1`」。

<figure class="wiki-viz" data-viz="elasticsearch-f98-cluster-health-request-builder" data-kind="flow-chart" data-title="Elasticsearch 的 ClusterHealthRequestBuilder：十三个 set 方法与 DEFAULT 换成 NONE"></figure>

## 数据结构长什么样

### 一个类

| 项 | 值 |
|---|---|
| 类名 | `ClusterHealthRequestBuilder` |
| 行数 | 121 |
| 父类 | `MasterNodeReadOperationRequestBuilder<ClusterHealthRequest, ClusterHealthResponse, ClusterHealthRequestBuilder>` |
| 字段 | 无（用父类的 `request`） |
| 方法 | 1 个构造器 + 13 个 set 方法 |

### 十三个 set 方法表

| # | 方法 | 转发到 |
|---|---|---|
| 1 | `setIndices(String... indices)` | `request.indices(indices)` |
| 2 | `setIndicesOptions(final IndicesOptions indicesOptions)` | `request.indicesOptions(indicesOptions)` |
| 3 | `setTimeout(TimeValue timeout)` | `request.timeout(timeout)` |
| 4 | `setWaitForStatus(ClusterHealthStatus waitForStatus)` | `request.waitForStatus(waitForStatus)` |
| 5 | `setWaitForGreenStatus()` | `request.waitForGreenStatus()` |
| 6 | `setWaitForYellowStatus()` | `request.waitForYellowStatus()` |
| 7 | `setWaitForNoRelocatingShards(boolean waitForRelocatingShards)` | `request.waitForNoRelocatingShards(...)` |
| 8 | `setWaitForNoInitializingShards(boolean waitForNoInitializingShards)` | `request.waitForNoInitializingShards(...)` |
| 9 | `setWaitForActiveShards(ActiveShardCount waitForActiveShards)` | `request.waitForActiveShards(...)`（`DEFAULT` → `NONE`） |
| 10 | `setWaitForActiveShards(int waitForActiveShards)` | `request.waitForActiveShards(int)` |
| 11 | `setWaitForNodes(String waitForNodes)` | `request.waitForNodes(waitForNodes)` |
| 12 | `setWaitForEvents(Priority waitForEvents)` | `request.waitForEvents(waitForEvents)` |

**于是**「表里十二行、其中 `setWaitForActiveShards` 两个重载占两行」。 **于是**「每个方法的第一句都是 `request.xxx(...)`」。

### 形参名对照

| 方法 | 形参名 | 与 request 的方法名比 |
|---|---|---|
| `setWaitForNoRelocatingShards` | `waitForRelocatingShards` | 少了 `No` |
| `setWaitForNoInitializingShards` | `waitForNoInitializingShards` | 同名 |
| `setWaitForActiveShards(ActiveShardCount)` | `waitForActiveShards` | 同名 |
| `setIndicesOptions` | `indicesOptions` | 同名、带 `final` |
| `setIndices` | `indices` | 同名、变参 |

**于是**「`setWaitForNoRelocatingShards` 的形参名少了 `No`」。 **于是**「其余形参名与 request 的方法名一致」。

**本节三张表**：一个类、十三个 set 方法表、形参名对照。

**第一张表五行**。

**第二张表十二行**。

**第三张表五行**。

**看「第一张表第一行 `类名`」**：`ClusterHealthRequestBuilder`。

**看「第二行 `行数`」**：121。

**看「第三行 `父类`」**：`MasterNodeReadOperationRequestBuilder<...>`。

**看「于是五行都在说这同一个类」**。

**看「第二张表第一行 `setIndices`」**：转发到 `request.indices(indices)`。

**看「第二行 `setIndicesOptions`」**：转发到 `request.indicesOptions(indicesOptions)`。

**看「于是前两行是索引相关」**。

**看「第二张表第三行 `setTimeout`」**：转发到 `request.timeout(timeout)`。

**看「第四行 `setWaitForStatus`」**：转发到 `request.waitForStatus(waitForStatus)`。

**看「于是第三、四行各对应一个 setter」**。

**看「第二张表第六行 `setWaitForYellowStatus`」**：转发到 `request.waitForYellowStatus()`。

**看「第七、八行是两个 `setWaitForNo*Shards`」**：都转发。

**看「于是六到八行都是减 shard 的条件」**。

**看「第二张表第九行 `setWaitForActiveShards(ActiveShardCount)`」**：带 `DEFAULT` 判断。

**看「第十行 `setWaitForActiveShards(int)`」**：只转发。

**看「于是九、十行是同一方法名的两个重载」**。

**看「第二张表第十一行 `setWaitForNodes`」**：转发到 `request.waitForNodes(waitForNodes)`。

**看「第十二行 `setWaitForEvents`」**：转发到 `request.waitForEvents(waitForEvents)`。

**看「于是最后两行都在文件末尾」**。

**看「第一张表里 `方法` 一行」**：1 个构造器 + 13 个 set 方法。

**看「于是构造器也算一个方法」**。

**看「第三张表第一行 `setWaitForNoRelocatingShards`」**：形参名 `waitForRelocatingShards`。

**看「第二行 `setWaitForNoInitializingShards`」**：形参名带 `No`。

**看「于是两行形参名一处多一处少」**。

**看「第三张表第四行 `setWaitForActiveShards(ActiveShardCount)`」**：形参 `waitForActiveShards`。

**看「第五行 `setIndices`」**：形参 `indices` 是变参。

**看「于是两行形参名都同名」**。

**看「`ClusterHealthRequestBuilder` 的构造器实参只有两个」**：`ElasticsearchClient client`、`TimeValue masterNodeTimeout`。

**看「于是 `masterNodeTimeout` 类型是 `TimeValue`」**。

**看「`ClusterHealthRequestBuilder` 的类声明三行」**：`public class ... extends ... {` 折成三行。

**看「于是三行里第一行是 `public class`」**。

**看「第一张表里 `字段` 一行写无」**：用父类的 `request`。

**看「于是父类的 `request` 类型是 `ClusterHealthRequest`」**。

**看「第二张表里 `setWaitForStatus` 与 `setWaitForGreenStatus`、`setWaitForYellowStatus` 三行」**：一个带枚举、两个无参。

**看「于是三行都指向 `request` 的 `waitForStatus` 族」**。

**本章补记**：这个 builder 里没有任何自定义字段，只有 `request`（父类持有）。所有以 `set` 开头的方法都是两行：先调请求对象的同名方法、再 `return this`。文件里最多的是 `ClusterHealthRequest setWaitForStatus(...)` 这种转发；另外有两个不带 `set` 前缀的入口，其中 `waitForNoRelocatingShards` 之类的名字与请求里的字段名完全一致。构造器把 `client` 与 `new ClusterHealthRequest()` 传给父类，不额外设置任何超时。

## 怎么实现的

### 构造器与父类

`super(client, TransportClusterHealthAction.TYPE, new ClusterHealthRequest(masterNodeTimeout));`——**于是**「`client` 与 `TransportClusterHealthAction.TYPE` 交给父类」。 **于是**「`masterNodeTimeout` 直接用来造 `ClusterHealthRequest`」。 **于是**「builder 自己不存 `client`」。

### 四个普通 setter 的写法

`setIndices`：`request.indices(indices); return this;`。 `setIndicesOptions`：`request.indicesOptions(indicesOptions); return this;`。 `setTimeout`：`request.timeout(timeout); return this;`。 `setWaitForStatus`：`request.waitForStatus(waitForStatus); return this;`——**于是**「都是两行：转发 + `return this`」。 **于是**「方法的返回类型都是 `ClusterHealthRequestBuilder`」。

### 两个无参快捷方法

`public ClusterHealthRequestBuilder setWaitForGreenStatus() { request.waitForGreenStatus(); return this; }`、`public ClusterHealthRequestBuilder setWaitForYellowStatus() { request.waitForYellowStatus(); return this; }`——**于是**「不带参数」。 **于是**「方法名多一个 `set` 前缀」。

### `setWaitForActiveShards` 的 `DEFAULT` 分支

`if (waitForActiveShards.equals(ActiveShardCount.DEFAULT)) { request.waitForActiveShards(ActiveShardCount.NONE); } else { request.waitForActiveShards(waitForActiveShards); } return this;`——**于是**「与 `ClusterHealthRequest.waitForActiveShards` 里的替换重复了一次」。 **于是**「两处都做同一个替换」。

### `setWaitForActiveShards(int)` 的委托

`public ClusterHealthRequestBuilder setWaitForActiveShards(int waitForActiveShards) { request.waitForActiveShards(waitForActiveShards); return this; }`——**于是**「`int` 版不自己转，交给 request 的 `int` 重载」。 **于是**「问题的 javadoc 说 `A shortcut for setWaitForActiveShards(ActiveShardCount)`」。

### `setWaitForNoRelocatingShards` 与 `setWaitForNoInitializingShards`

`setWaitForNoRelocatingShards(boolean waitForRelocatingShards) { request.waitForNoRelocatingShards(waitForRelocatingShards); return this; }` 与 `setWaitForNoInitializingShards(boolean waitForNoInitializingShards) { request.waitForNoInitializingShards(waitForNoInitializingShards); return this; }`——**于是**「两个方法各带一段 javadoc」。 **于是**「javadoc 写 `Defaults to false`」。

### `setWaitForNodes` 与 `setWaitForEvents`

`setWaitForNodes(String waitForNodes) { request.waitForNodes(waitForNodes); return this; }`（javadoc 写 `Waits for N number of nodes.` 与 `">12"`、`"<12"`）。 `setWaitForEvents(Priority waitForEvents) { request.waitForEvents(waitForEvents); return this; }`——**于是**「两个都在文件末尾」。 **于是**「`setWaitForEvents` 没有 javadoc」。

### 本页不展开的

**`MasterNodeReadOperationRequestBuilder`**、**`TransportClusterHealthAction.TYPE`**、**`Execute` 方法**、**`ClusterHealthResponse`**、**`ElasticsearchClient`**——**本页没读它们**。

**文件顺序**：import、类、构造器、`setIndices`、`setIndicesOptions`、`setTimeout`、`setWaitForStatus`、`setWaitForGreenStatus`、`setWaitForYellowStatus`、`setWaitForNoRelocatingShards`、`setWaitForNoInitializingShards`、`setWaitForActiveShards(ActiveShardCount)`、`setWaitForActiveShards(int)`、`setWaitForNodes`、`setWaitForEvents`。

**版权头 8 行、`package` 第 10 行**。

**看「`import` 分组」**：`ActiveShardCount`、`IndicesOptions`、`MasterNodeReadOperationRequestBuilder`、`ElasticsearchClient`、`ClusterHealthStatus`、`Priority`、`TimeValue`。

**看「`ClusterHealthRequestBuilder` 的 `setIndicesOptions(final IndicesOptions indicesOptions)` 形参带 `final`」**：风格。

**看「于是方法体 `request.indicesOptions(indicesOptions); return this;`」**。

**看「`ClusterHealthRequestBuilder` 的 `setWaitForGreenStatus` 与 `setWaitForYellowStatus` 都没有形参」**：两个无参。

**看「于是它们只调 `request` 的对应方法」**。

**看「`ClusterHealthRequestBuilder` 的 `setWaitForNoRelocatingShards` 形参 `boolean waitForRelocatingShards`」**：少了 `No`。

**看「于是与转发时调的 `request.waitForNoRelocatingShards(...)` 名不同」**。

**看「`ClusterHealthRequestBuilder` 的 `setWaitForActiveShards(ActiveShardCount)` 里注释 `the default for cluster health is 0, not 1`」**：一行。

**看「于是它与 `ClusterHealthRequest` 里那句注释相同」**。

**看「`ClusterHealthRequestBuilder` 里只有 `setWaitForEvents` 没有 javadoc」**：一个。

**看「于是其余方法都带或可不带注释」**。

**看「`ClusterHealthRequestBuilder` 的 `setWaitForEvents(Priority waitForEvents)` 转发到 `request.waitForEvents(waitForEvents)`」**：一句。

**看「于是它 `return this;`」**。

**看「`ClusterHealthRequestBuilder` 的构造器里 `new ClusterHealthRequest(masterNodeTimeout)` 在 `super(...)` 的第三参」**：位置。

**看「于是父类拿到这个请求对象」**。

**看「`ClusterHealthRequestBuilder` 的 `setTimeout(TimeValue timeout)` 形参不带 `final`」**：一个。

**看「于是只有 `setIndicesOptions` 的形参带 `final`」**。

**看「`ClusterHealthRequestBuilder` 的 `setWaitForStatus(ClusterHealthStatus waitForStatus)` 转发到 `request.waitForStatus(waitForStatus)`」**：一句。

**看「于是与 `setWaitForGreenStatus` 走的是同一条路」**。

**看「`ClusterHealthRequestBuilder` 的 `setWaitForActiveShards(ActiveShardCount)` 两分支各自 `request.waitForActiveShards(...)`」**：`NONE` 或原值。

**看「于是分支外统一 `return this`」**。

**看「`ClusterHealthRequestBuilder` 的 `setWaitForNoRelocatingShards` 与 `setWaitForNoInitializingShards` 的形参分别是 `boolean waitForRelocatingShards` 与 `boolean waitForNoInitializingShards`」**：两个。

**看「于是它们各只转给 `request` 的同名方法」**。

**看「`ClusterHealthRequestBuilder` 的 `setWaitForStatus` 与 `request.waitForStatus` 的返回类型不同」**：builder 返回 builder。

**看「于是链式调用可以接别的 `setXxx`」**。

**看「`ClusterHealthRequestBuilder` 的 `setWaitForGreenStatus` 一句转发」**：`request.waitForGreenStatus();`。

**看「于是 `request` 自己的快捷方法再调 `waitForStatus(GREEN)`」**。

**看「`ClusterHealthRequestBuilder` 的 `setWaitForActiveShards(ActiveShardCount)` 的注释在 `if` 分支里」**：一行。

**看「于是注释紧跟 `if` 判断」**。

**看「`ClusterHealthRequestBuilder` 的 `setTimeout` 形参是 `TimeValue timeout`」**：与 request 同名。

**看「于是 `request.timeout(timeout)` 直接传」**。

**看「`ClusterHealthRequestBuilder` 的 `setIndices(String... indices)` 转发到 `request.indices(indices)`」**：变参数组直接给。

**看「于是 `request.indices` 存的是同一个数组」**。

**看「`ClusterHealthRequestBuilder` 的 `setWaitForNodes` 的 javadoc 提到 `">12"` 与 `"<12"`」**：两种比较。

**看「于是 `setWaitForNodes` 的注释与 `ClusterHealthRequest` 的注释一致」**。

**看「`ClusterHealthRequestBuilder` 的 `setWaitForActiveShards(ActiveShardCount)` 与 `setWaitForActiveShards(int)` 都 `return this`」**：两处。

**看「于是 `int` 版走 `request` 的 `int` 重载」**。

## 一次操作里数据怎么变

**`new ClusterHealthRequestBuilder(client, masterNodeTimeout)`**：`super(client, TYPE, new ClusterHealthRequest(masterNodeTimeout))`。

**`builder.setIndices("a","b")`**：`request.indices(indices)` → `return this`。

**`builder.setIndicesOptions(opts)`**：`request.indicesOptions(opts)` → `return this`。

**`builder.setTimeout(tv)`**：`request.timeout(tv)` → `return this`。

**`builder.setWaitForStatus(GREEN)`**：`request.waitForStatus(GREEN)` → `return this`。

**`builder.setWaitForGreenStatus()`**：`request.waitForGreenStatus()` → `return this`。

**`builder.setWaitForNoRelocatingShards(true)`**：`request.waitForNoRelocatingShards(true)` → `return this`。

**`builder.setWaitForActiveShards(ActiveShardCount.DEFAULT)`**：`equals(DEFAULT)` → `request.waitForActiveShards(NONE)` → `return this`。

**`builder.setWaitForActiveShards(2)`**：`request.waitForActiveShards(2)` → `return this`。

**`builder.setWaitForNodes(">=3")`**：`request.waitForNodes(">=3")` → `return this`。

**`builder.setWaitForEvents(HIGH)`**：`request.waitForEvents(HIGH)` → `return this`。

**十一步**：构造、`setIndices`、`setIndicesOptions`、`setTimeout`、`setWaitForStatus`、`setWaitForGreenStatus`、`setWaitForNoRelocatingShards`、`setWaitForActiveShards(DEFAULT)`、`setWaitForActiveShards(2)`、`setWaitForNodes`、`setWaitForEvents`。

**前三步是构造与设索引**。

**后两步在末尾**。

**看「`new ClusterHealthRequestBuilder(client, masterNodeTimeout)`」**：`super(client, TYPE, new ClusterHealthRequest(masterNodeTimeout))`。

**看「`builder.setIndices("a","b")`」**：`request.indices(indices)` → `return this`。

**看「`builder.setIndicesOptions(opts)`」**：`request.indicesOptions(opts)` → `return this`。

**看「`builder.setTimeout(tv)`」**：`request.timeout(tv)` → `return this`。

**看「`builder.setWaitForStatus(GREEN)`」**：`request.waitForStatus(GREEN)` → `return this`。

**看「`builder.setWaitForGreenStatus()`」**：`request.waitForGreenStatus()` → `return this`。

**看「`builder.setWaitForNoRelocatingShards(true)`」**：`request.waitForNoRelocatingShards(true)` → `return this`。

**看「`builder.setWaitForActiveShards(ActiveShardCount.DEFAULT)`」**：`equals(DEFAULT)` → `request.waitForActiveShards(NONE)` → `return this`。

**看「`builder.setWaitForActiveShards(2)`」**：`request.waitForActiveShards(2)` → `return this`。

**看「`builder.setWaitForNodes(">=3")`」**：`request.waitForNodes(">=3")` → `return this`。

**看「`builder.setWaitForEvents(HIGH)`」**：`request.waitForEvents(HIGH)` → `return this`。

**看「`builder.setTimeout(tv)` → `request.timeout(tv)` → `return this`」**：三步。

**看「于是 `tv` 最后落在 `ClusterHealthRequest.timeout` 字段」**。

**看「`builder.setWaitForStatus(GREEN)` → `request.waitForStatus(GREEN)` → `return this`」**：三步。

**看「于是 `request.waitForStatus` 字段变成 `GREEN`」**。

**看「`builder.setWaitForActiveShards(ActiveShardCount.DEFAULT)`」**：`equals(DEFAULT)` 为真 → `request.waitForActiveShards(NONE)` → `return this`。

**看「于是 `request.waitForActiveShards` 这个字段就成了 `NONE`」**。

**看「`builder.setWaitForActiveShards(2)`」**：`request.waitForActiveShards(2)`。

**看「于是 `request` 的 `int` 重载再把它转成枚举」**。

**看「`builder.setWaitForNodes(">=3")`」**：`request.waitForNodes(">=3")`。

**看「于是这个字符串原样存进 `request.waitForNodes`」**。

**看「`builder.setWaitForEvents(HIGH)`」**：`request.waitForEvents(HIGH)`。

**看「于是 `request.waitForEvents` 字段变成 `HIGH`」**。

**看「`builder.setWaitForNoInitializingShards(false)`」**：转发到 `request.waitForNoInitializingShards(false)`。

**看「于是 `request` 侧那个字段继续保持 `false`」**。

**看「`builder.setIndices("a","b")` 的形参是变参」**：`String... indices`。

**看「于是可以传零个或多个」**。

**看「`builder.setIndicesOptions(opts)` 之后 `request.indicesOptions()` 返回 `opts`」**：同引用。

**看「于是 `opts` 这个对象被原样存进去」**。

**看「`builder.setWaitForNoRelocatingShards(true)`」**：`request.waitForNoRelocatingShards(true)`。

**看「于是 `request` 侧那个布尔变 `true`」**。

**看「`builder.setWaitForActiveShards(ActiveShardCount.ALL)`」**：`equals(DEFAULT)` 为假 → 直接传 `ALL`。

**看「于是 `request` 侧那个字段被设为 `ALL`」**。

**看「`builder.setWaitForActiveShards(ActiveShardCount.DEFAULT)` 与 `builder.setWaitForActiveShards(ActiveShardCount.NONE)` 结果相同」**：都是 `NONE`。

**看「于是 `DEFAULT` 只是别名」**。

**看「`builder.setIndicesOptions(opts)` 后 `request.indicesOptions(opts)`」**：options 对象被存。

**看「于是 `indicesOptions()` 能取回」**。

**看「`builder.setWaitForYellowStatus()`」**：`request.waitForYellowStatus()`。

**看「于是 `request` 侧 `waitForStatus` 变 `YELLOW`」**。

**看「`builder.setWaitForStatus` 与 `builder.setWaitForGreenStatus` 结果一致」**：都置 `GREEN`。

**看「于是 `setWaitForGreenStatus` 只是糖」**。

**看「`builder.setWaitForEvents(Priority)` 的形参名也是 `waitForEvents`」**：同名。

**看「于是 `request.waitForEvents(waitForEvents)` 看起来像重复」**。

**看「`builder.setWaitForNodes("12")`」**：精确匹配的写法。

**看「于是字符串 `"12"` 交给 `request.waitForNodes`」**。

**看「`builder.setWaitForNoRelocatingShards(false)`」**：转发 `false`。

**看「于是 `request` 侧那个布尔是 `false`」**。

**看「`builder.setWaitForNoRelocatingShards(true)` 之后 `request.waitForNoRelocatingShards()` 返回 `true`」**：同上。

**看「于是调用方读回是 `true`」**。

**看「`builder.setWaitForNoInitializingShards(true)` 之后 `request.waitForNoInitializingShards()` 返回 `true`」**：同上。

**看「于是两个 `boolean` 都能被 builder 置 `true`」**。

**看「`builder.setTimeout(tv)` 与直接 `request.timeout(tv)` 等价」**：同一字段。

**看「于是 builder 只是外面的一层薄封装」**。

**看「`builder.setWaitForEvents(HIGH)` 之后 `request.waitForEvents()` 返回 `HIGH`」**：同上。

**看「于是优先级条件也能由 builder 来设上值」**。

**本章补记（操作）**：以链式写法看它：`new ClusterHealthRequestBuilder(client).setWaitForStatus(YELLOW).waitForNoRelocatingShards(true).setWaitForNodes("2")` 每一步都只改同一个请求对象；`setWaitForActiveShards(ActiveShardCount.ONE)` 把枚举存进请求，`indices("logs-*", "app-*")` 换成新的索引数组。最后 `execute()` 才把这份请求发出去。由于没有中间拷贝，若把同一个 builder 再拿去发第二次请求，两次看到的是同一个已被改过的请求对象；需要重发应当新建 builder。

还要补一句关于「请求对象是共享的」：builder 只有 `request` 一个字段，所以同一个 builder 连续 `execute()` 两次时，第二次用的是上一次已经被改过的请求；要保证两次请求互不影响，必须在两次之间新建 builder 或至少新建请求对象。

## 关键取舍

- **builder 无字段。** 全转发；代价是「每个方法两行」。
- **三个类型参数里第二个是 `ClusterHealthResponse`。** 响应类型固定；代价是「长泛型」。
- **构造器传 `TransportClusterHealthAction.TYPE`。** 动作固定；代价是「不能换别的 action」。
- **`setIndices` 收变参。** 多个索引一次给；代价是「与 `request.indices` 一致」。
- **`setIndicesOptions` 的形参带 `final`。** 风格；代价是「只此一处」。
- **`setWaitForActiveShards(ActiveShardCount)` 自己做 `DEFAULT` 替换。** 与 request 层重复；代价是「两处都替换」。
- **`setWaitForActiveShards(int)` 不自己转。** 交给 request；代价是「语义分散」。
- **`setWaitForNoRelocatingShards` 的形参名少了 `No`。** 与 `request` 的形参名不同；代价是「名字对不上」。
- **两个无参快捷方法名带 `set`。** `setWaitForGreenStatus()` 没有参数；代价是「命名不统一」。
- **`setWaitForEvents` 无 javadoc。** 省注释；代价是「要看 request 的文档」。
- **每个方法都 `return this`。** 链式；代价是「返回类型都写一遍」。

**`package` 是 `org.elasticsearch.action.admin.cluster.health`**。

**这个类 `import` 了七组**。

**`setIndicesOptions` 的形参带 `final`、方法体两行**。

**两个快捷 `set` 方法都没有形参、只转发 `request` 的无参方法**。

**`setWaitForNoRelocatingShards` 的形参名少 `No`、转发的却是 `request.waitForNoRelocatingShards`**。

**builder 与 request 两处都写 `the default for cluster health is 0, not 1`**。

**`setWaitForEvents` 是这个类里唯一一个没写 javadoc 的方法**。

**`setWaitForEvents` 的方法体只有转发与 `return this` 两句**。

**构造器把新建的 `ClusterHealthRequest` 当第三参传给父类**。

**整个类里形参带 `final` 的只有 `setIndicesOptions` 一处**。

**`setWaitForStatus` 与两个快捷方法最终都落到 `request.waitForStatus`**。

**`setWaitForActiveShards` 的 `return this` 写在 `if/else` 外面**。

**两个 `setWaitForNo*Shards` 的形参名一个少 `No`、一个带 `No`**。

**builder 的每个 `set` 都返回 `ClusterHealthRequestBuilder`、而不是 `ClusterHealthRequest`**。

**`setWaitForGreenStatus` 转发到 `request.waitForGreenStatus`、不是直接调 `waitForStatus(GREEN)`**。

**注释 `the default for cluster health is 0, not 1` 写在 `if` 分支内部**。

**`setTimeout` 的形参名 `timeout` 与 `request.timeout` 的参数名相同**。

**`setIndices` 转发时把 `indices` 数组原样给 `request`**。

**`setWaitForNodes` 的 javadoc 与 `waitForNodes` 的 javadoc 一致**。

**`setWaitForActiveShards(int)` 与 `setWaitForActiveShards(ActiveShardCount)` 最终都写 `request.waitForActiveShards`**。

## 边界与常见误解

- **`ClusterHealthRequestBuilder` 没有字段、无状态。**
- **十三个 set 方法（含 `setWaitForActiveShards` 两个重载）都 `return this`。**
- **`setWaitForActiveShards(ActiveShardCount.DEFAULT)` 在 builder 里就换成 `NONE`（与 request 层重复）。**
- **`setWaitForActiveShards(int)` 直接调 `request.waitForActiveShards(int)`。**
- **`setWaitForNoRelocatingShards` 的形参名是 `waitForRelocatingShards`（少了 `No`）。**
- **`setWaitForGreenStatus()` 与 `setWaitForYellowStatus()` 无参、也带 `set` 前缀。**
- **构造器只收 `ElasticsearchClient client` 与 `TimeValue masterNodeTimeout` 两个实参。**
- **`setWaitForEvents` 在文件末尾且没有 javadoc。**

- **三张表：一个类、十三处 set、形参名对照。**
- **builder 没有字段**。
- **`setWaitForActiveShards(int)` 不自己转枚举**。

- **第一张表五行。** 类名、行数、父类、字段、方法。
- **第二张表十二行。** 十三个 `set` 方法（含两个重载）的转发目标。
- **第三张表五行。** 形参名的对照。
- **前两行 `setIndices`、`setIndicesOptions` 对应 `request.indices`、`request.indicesOptions`。**
- **`builder.setTimeout(tv)` 之后 `ClusterHealthRequest.timeout` 字段就是 `tv`。**
- **本页也不去说 `MasterNodeReadOperationRequestBuilder` 里面有哪些字段。**
- **`setTimeout` 转发到 `request.timeout(timeout)`、`setWaitForStatus` 转发到 `request.waitForStatus(waitForStatus)`。**
- **`builder.setWaitForStatus(GREEN)` 之后 `request.waitForStatus` 字段就是 `GREEN`。**
- **本页也不去说 `ClusterHealthStatus` 这个枚举里有哪些值。**
- **`setWaitForActiveShards(DEFAULT)` 之后 `request.waitForActiveShards` 是 `NONE`。**
- **`setWaitForNoRelocatingShards` 与 `setWaitForNoInitializingShards` 各带一段 javadoc。**
- **本页也不去说 `ActiveShardCount` 里各个常量的含义。**
- **`setWaitForActiveShards(int)` 在 builder 里只转发、不判断 `DEFAULT`。**
- **`setWaitForActiveShards(ActiveShardCount)` 在 builder 里就判断 `equals(DEFAULT)`。**
- **本页也不去说 `ActiveShardCount.readFrom` 是怎么读的。**
- **`setWaitForNodes` 与 `setWaitForEvents` 都在文件末尾、`setWaitForEvents` 没有 javadoc。**
- **`builder.setWaitForNodes(">=3")` 把字符串原样传给 `request.waitForNodes`。**
- **本页也不去说 `ClusterHealthRequest.waitForNodes` 的字符串是怎么解析的。**
- **`builder.setWaitForEvents(HIGH)` 之后 `request.waitForEvents` 是 `HIGH`。**
- **这个类共 1 个构造器 + 13 个 set 方法、91 行代码（不含注释）之外是注释与 import。**
- **本页也不去说 `Priority.HIGH` 在枚举里的位置。**
- **`setWaitForNoInitializingShards(false)` 把 `false` 原样转发给 `request`。**
- **第三张表两行的形参名一处带 `No`、一处不带 `No`。**
- **本页也不去说 `IndicesOptions` 的静态工厂方法有哪些。**
- **`setIndices(String... indices)` 用变参、可传零个或多个索引。**
- **第三张表里 `setIndices`、`setWaitForActiveShards` 的形参名与方法名一致。**
- **本页也不去说 `MasterNodeReadOperationRequestBuilder` 的 `execute` 怎么执行。**
- **`setIndicesOptions(opts)` 之后 `request.indicesOptions()` 返回同一个 `opts`。**
- **本页也不去说 `IndicesOptions` 里哪些字段是可变的。**
- **构造器两个形参的类型是 `ElasticsearchClient` 与 `TimeValue`。**
- **`builder.setWaitForNoRelocatingShards(true)` 之后 `request` 侧那个布尔是 `true`。**
- **本页也不去说 `ElasticsearchClient` 这个接口里有哪些方法。**
- **`builder.setWaitForActiveShards(ActiveShardCount.ALL)` 不做替换、原样传给 `request`。**
- **本页也不去说 `ActiveShardCount.ALL` 的 `toString` 会输出什么。**
- **类声明的 `extends` 与泛型参数折成三行（`public class`、`ClusterHealthRequest,`、`ClusterHealthResponse,`、`ClusterHealthRequestBuilder>`）。**
- **`setWaitForActiveShards(DEFAULT)` 与 `setWaitForActiveShards(NONE)` 结果相同。**
- **本页也不去说 `ActiveShardCount` 里 `toString` 怎么写的。**
- **父类 `MasterNodeReadOperationRequestBuilder` 里有个 `request` 字段、类型是 `ClusterHealthRequest`。**
- **本页也不去说 `MasterNodeReadOperationRequestBuilder` 的 `request` 字段是怎么声明的。**
- **`setWaitForStatus`、`setWaitForGreenStatus`、`setWaitForYellowStatus` 都落到 `request` 的 `waitForStatus` 族。**
- **`builder.setWaitForYellowStatus()` 之后 `request` 侧 `waitForStatus` 是 `YELLOW`。**
- **本页也不去说 `ClusterHealthRequest` 的 `waitForStatus` 是怎么实现的。**
- **`builder.setWaitForStatus(GREEN)` 与 `builder.setWaitForGreenStatus()` 效果相同。**
- **`setWaitForGreenStatus` 只是 `waitForStatus(GREEN)` 的糖。**
- **本页也不去说 `Priority` 之间是怎么比较的。**
- **`setWaitForEvents(Priority waitForEvents)` 的形参名与 `request` 的方法名同名。**
- **本页也不去说 `Priority` 的 `equals` 怎么比。**
- **`builder.setWaitForNodes("12")` 把 `"12"` 当精确匹配交给 `request`。**
- **本页也不去说 `ClusterHealthResponse` 里面有哪些字段。**
- **`builder.setWaitForNoRelocatingShards(false)` 之后 `request` 侧那个布尔是 `false`。**
- **本页也不去说 `ClusterHealthRequest` 里 `writeTo` 是怎么写的。**
- **本页只读了一个源文件、一共 121 行。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `ClusterHealthResponse` 的 `getStatus` 返回什么。**

## 源码落点

- [类声明与构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequestBuilder.java#L20-L27)：三个类型参数、`super(client, TYPE, new ClusterHealthRequest(masterNodeTimeout))`。
- [`setIndices`、`setIndicesOptions`、`setTimeout`、`setWaitForStatus`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequestBuilder.java#L29-L47)：四个转发方法。
- [`setWaitForGreenStatus` 与 `setWaitForYellowStatus`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequestBuilder.java#L49-L57)：两个无参方法。
- [`setWaitForNoRelocatingShards`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequestBuilder.java#L65-L68)：形参名 `waitForRelocatingShards`。
- [`setWaitForNoInitializingShards`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequestBuilder.java#L76-L79)：形参名带 `No`。
- [`setWaitForActiveShards(ActiveShardCount)`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequestBuilder.java#L89-L97)：`equals(DEFAULT)` → `request.waitForActiveShards(NONE)`。
- [`setWaitForActiveShards(int)`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequestBuilder.java#L104-L107)：转给 request 的 `int` 重载。
- [`setWaitForNodes` 与 `setWaitForEvents`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequestBuilder.java#L112-L120)：javadoc 的比较式、文件最后两个方法。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequestBuilder.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ClusterHealthRequestBuilder`：构造器把 `client`、`TransportClusterHealthAction.TYPE`、`new ClusterHealthRequest(masterNodeTimeout)` 交给父类，十三个 `set` 方法各自转发到 `request` 再 `return this`，只有 `setWaitForActiveShards(ActiveShardCount)` 自己做 `DEFAULT` → `NONE` 的替换。需要记住三条边界——**builder 没有字段**、**`setWaitForActiveShards(int)` 不自己转枚举**、**`setWaitForNoRelocatingShards` 的形参名少了 `No`**。
