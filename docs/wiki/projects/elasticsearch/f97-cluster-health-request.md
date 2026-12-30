---
project: elasticsearch
feature: cluster-health-request
title: "Elasticsearch 的 ClusterHealthRequest（238 行）：public class extends MasterNodeReadRequest<ClusterHealthRequest> implements IndicesRequest.Replaceable；九个字段（indices、indicesOptions、timeout、waitForStatus、waitForNoRelocatingShards、waitForNoInitializingShards、waitForActiveShards、waitForNodes、waitForEvents）；timeout 缺省 30 秒、indicesOptions 缺省 lenientExpandHidden()、waitForActiveShards 缺省 NONE；三个构造器；流式读写里两个可空字段用 boolean 门控；waitForActiveShards(ActiveShardCount) 把 DEFAULT 换成 NONE；validate 返回 null、createTask 返回 CancellableTask"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequest.java
    symbols: [org, elasticsearch, action, ActionRequestValidationException, IndicesRequest, support, ActiveShardCount, IndicesOptions, master, MasterNodeReadRequest, cluster, health, ClusterHealthStatus, common, Priority, io, stream, StreamInput, StreamOutput, core, TimeValue, tasks, CancellableTask, Task, TaskId, java, IOException, util, Map, public, class, ClusterHealthRequest, extends, implements, private, String, indices, IndicesOptions, indicesOptions, lenientExpandHidden, TimeValue, timeout, timeValueSeconds, ClusterHealthStatus, waitForStatus, boolean, waitForNoRelocatingShards, waitForNoInitializingShards, ActiveShardCount, waitForActiveShards, NONE, waitForNodes, Priority, waitForEvents, super, new, this, throws, readStringArray, readTimeValue, readBoolean, readFrom, readString, readIndicesOptions, Override, void, writeTo, StreamOutput, out, writeVInt, writeStringArray, writeTimeValue, writeByte, value, writeString, writeIndicesOptions, String, includeDataStreams, return, GREEN, YELLOW, equals, DEFAULT, from, final, int, get, timeout, value, Priority, waitForNodes, ActionRequestValidationException, validate, null, Task, createTask, id, type, action, parentTaskId, headers, new, CancellableTask]
---

# Elasticsearch 的 ClusterHealthRequest（238 行）：public class extends MasterNodeReadRequest<ClusterHealthRequest> implements IndicesRequest.Replaceable；九个字段（indices、indicesOptions、timeout、waitForStatus、waitForNoRelocatingShards、waitForNoInitializingShards、waitForActiveShards、waitForNodes、waitForEvents）；timeout 缺省 30 秒、indicesOptions 缺省 lenientExpandHidden()、waitForActiveShards 缺省 NONE；三个构造器；流式读写里两个可空字段用 boolean 门控；waitForActiveShards(ActiveShardCount) 把 DEFAULT 换成 NONE；validate 返回 null、createTask 返回 CancellableTask

## 先讲个场景

`GET _cluster/health` 的请求对象是 **`ClusterHealthRequest`**：**它带九个「等待条件」**——等状态到 `green` 或 `yellow`、等没有 relocating 分片、等没有 initializing 分片、等若干活跃分片、等节点数、等事件优先级到达 `Priority`。 **`timeout` 缺省 30 秒**，**`waitForActiveShards` 缺省 `ActiveShardCount.NONE`**（零个，不是 1）。 **本页读这 238 行的请求类**。

**`GET _cluster/health` 的请求对象是 `ClusterHealthRequest`**。

**它带九个「等待条件」**：等状态到 `green` 或 `yellow`、等没有 relocating 分片、等没有 initializing 分片、等若干活跃分片、等节点数、等事件优先级到达 `Priority`。

**`timeout` 缺省 30 秒**，**`waitForActiveShards` 缺省 `ActiveShardCount.NONE`**（零个，不是 1）。

**本页读这 238 行的请求类**。

**本页的 `f97` 是本轮新分配的页号**。

**本页不涉及运行**。

**于是本页的全部内容就先收束到这儿了**。

**`ClusterHealthRequest` 继承 `MasterNodeReadRequest`**、实现 `IndicesRequest.Replaceable`。

**于是它既是「主节点读请求」、又能替换索引列表**。

**它落在包 `org.elasticsearch.action.admin.cluster.health` 里**，是 `GET _cluster/health` 的请求对象。

**`ClusterHealthRequest` 的类声明是 `extends MasterNodeReadRequest<ClusterHealthRequest>`**，后面还 `implements IndicesRequest.Replaceable`。

**于是它属于「主节点读」这一类请求**，同时对索引列表可替换。

**`includeDataStreams()` 覆写后返回 `true`**，即请求里包含数据流。

**这类请求的 `timeout` 缺省 30 秒，`indicesOptions` 缺省 `lenientExpandHidden()`**。

**下面逐节读它。**

## 一句话职责

- **类**：`public class ClusterHealthRequest extends MasterNodeReadRequest<ClusterHealthRequest> implements IndicesRequest.Replaceable`
- **九个字段**（见第二节）
- **三个构造器**：`(TimeValue masterNodeTimeout)`、`(TimeValue masterNodeTimeout, String... indices)`、`(StreamInput in)`
- **流式读写**：`writeTo(StreamOutput out)` 与 `StreamInput` 构造器
- **`validate()`** 返回 `null`；**`createTask`** 返回 `new CancellableTask(...)`

## 机制是什么

### 类声明与九个字段

`private String[] indices;`、`private IndicesOptions indicesOptions = IndicesOptions.lenientExpandHidden();`、`private TimeValue timeout = TimeValue.timeValueSeconds(30);`、`private ClusterHealthStatus waitForStatus;`、`private boolean waitForNoRelocatingShards = false;`、`private boolean waitForNoInitializingShards = false;`、`private ActiveShardCount waitForActiveShards = ActiveShardCount.NONE;`、`private String waitForNodes = "";`、`private Priority waitForEvents = null;`——**于是**「九个全是 `private`、没有 `final`」。 **于是**「只有 `indicesOptions`、`timeout`、两个 `boolean`、`waitForActiveShards`、`waitForNodes` 带初始值」。

### 三个构造器

`public ClusterHealthRequest(TimeValue masterNodeTimeout) { super(masterNodeTimeout); }`、`public ClusterHealthRequest(TimeValue masterNodeTimeout, String... indices) { super(masterNodeTimeout); this.indices = indices; }`、`public ClusterHealthRequest(StreamInput in) throws IOException { super(in); ... }`——**于是**「两个普通构造器都要传 `masterNodeTimeout`」。 **于是**「第二个才带 `indices`」。

### 流式读

`super(in); indices = in.readStringArray(); timeout = in.readTimeValue(); if (in.readBoolean()) { waitForStatus = ClusterHealthStatus.readFrom(in); } waitForNoRelocatingShards = in.readBoolean(); waitForActiveShards = ActiveShardCount.readFrom(in); waitForNodes = in.readString(); if (in.readBoolean()) { waitForEvents = Priority.readFrom(in); } waitForNoInitializingShards = in.readBoolean(); indicesOptions = IndicesOptions.readIndicesOptions(in);`——**于是**「`waitForStatus` 与 `waitForEvents` 各有一个 `readBoolean` 门控」。 **于是**「`waitForNoInitializingShards` 排在 `waitForEvents` 之后读」。

### 流式写

`super.writeTo(out);` 然后 `if (indices == null) { out.writeVInt(0); } else { out.writeStringArray(indices); }`、`out.writeTimeValue(timeout);`、`if (waitForStatus == null) { out.writeBoolean(false); } else { out.writeBoolean(true); out.writeByte(waitForStatus.value()); }`、`out.writeBoolean(waitForNoRelocatingShards);`、`waitForActiveShards.writeTo(out);`、`out.writeString(waitForNodes);`、`if (waitForEvents == null) { out.writeBoolean(false); } else { out.writeBoolean(true); Priority.writeTo(waitForEvents, out); }`、`out.writeBoolean(waitForNoInitializingShards);`、`indicesOptions.writeIndicesOptions(out);`——**于是**「`indices` 为 `null` 时写 `writeVInt(0)`」。

<figure class="wiki-viz" data-viz="elasticsearch-f97-cluster-health-request" data-kind="flow-chart" data-title="Elasticsearch 的 ClusterHealthRequest：九个等待条件与读写顺序"></figure>

## 数据结构长什么样

### 九个字段

| 字段 | 类型 | 缺省 |
|---|---|---|
| `indices` | `String[]` | 无（可 `null`） |
| `indicesOptions` | `IndicesOptions` | `IndicesOptions.lenientExpandHidden()` |
| `timeout` | `TimeValue` | `TimeValue.timeValueSeconds(30)` |
| `waitForStatus` | `ClusterHealthStatus` | `null` |
| `waitForNoRelocatingShards` | `boolean` | `false` |
| `waitForNoInitializingShards` | `boolean` | `false` |
| `waitForActiveShards` | `ActiveShardCount` | `ActiveShardCount.NONE` |
| `waitForNodes` | `String` | `""` |
| `waitForEvents` | `Priority` | `null` |

**于是**「九个字段里两个可空、五个带缺省值、一个 `indices` 无缺省」。 **于是**「`indicesOptions` 用 `lenientExpandHidden()`」。

### 流式读写顺序

| # | 写 | 读 |
|---|---|---|
| 0 | `super.writeTo(out)` | `super(in)` |
| 1 | `indices`（`writeVInt(0)` 或 `writeStringArray`） | `readStringArray()` |
| 2 | `out.writeTimeValue(timeout)` | `readTimeValue()` |
| 3 | `waitForStatus`（boolean 门控） | `readBoolean()` 门控 |
| 4 | `waitForNoRelocatingShards` | `readBoolean()` |
| 5 | `waitForActiveShards.writeTo(out)` | `ActiveShardCount.readFrom(in)` |
| 6 | `out.writeString(waitForNodes)` | `readString()` |
| 7 | `waitForEvents`（boolean 门控） | `readBoolean()` 门控 |
| 8 | `waitForNoInitializingShards` | `readBoolean()` |
| 9 | `indicesOptions.writeIndicesOptions(out)` | `IndicesOptions.readIndicesOptions(in)` |

**于是**「十步一一对应」。 **于是**「两个门控字段是第 3 与第 7 步」。

### 链式方法

`indices(String... indices)`、`indicesOptions(IndicesOptions)`、`timeout(TimeValue)`、`waitForStatus(ClusterHealthStatus)`、`waitForNoRelocatingShards(boolean)`、`waitForNoInitializingShards(boolean)`、`waitForActiveShards(ActiveShardCount)`、`waitForActiveShards(int)`、`waitForNodes(String)`、`waitForEvents(Priority)`——**于是**「十个 setter 都 `return this`」。 **于是**「另有 `waitForGreenStatus()` 与 `waitForYellowStatus()` 两个快捷方法」。

**本节三张表**：九个字段、流式读写顺序、链式方法。

**第一张表九行**。

**第二张表十行**。

**第三张表一段文字**。

**看「第一张表第一行 `indices`」**：`String[]`、无缺省。

**看「第二行 `indicesOptions`」**：`IndicesOptions.lenientExpandHidden()`。

**看「第三行 `timeout`」**：`TimeValue.timeValueSeconds(30)`。

**看「于是第一行无缺省、后两行有缺省」**。

**看「第四行 `waitForStatus`」**：`ClusterHealthStatus`、缺省 `null`。

**看「第五行 `waitForNoRelocatingShards`」**：`boolean`、`false`。

**看「于是两个可空字段是第 4 与 9 行」**。

**看「第六行 `waitForNoInitializingShards`」**：`boolean`、缺省 `false`。

**看「第七行 `waitForActiveShards`」**：`ActiveShardCount.NONE`。

**看「于是两个 `boolean` 相邻」**。

**看「第八行 `waitForNodes`」**：`String`、缺省 `""`。

**看「第九行 `waitForEvents`」**：`Priority`、缺省 `null`。

**看「于是最后一行可空」**。

**看「`waitForActiveShards` 的 javadoc 说 `Set this value to ActiveShardCount.ALL to wait for all shards`」**：全文。

**看「于是「等全部分片」用 `ALL`」**。

**看「`waitForNodes` 的 javadoc 里 `"12"` 是精确匹配」**：一个例子。

**看「于是 `">12"` 与 `"<12"` 是范围」**。

**看「流式读写第 3 步 `waitForStatus` 的写侧三句」**：`writeBoolean(false)` 或 `writeBoolean(true)` 加 `writeByte(waitForStatus.value())`。

**看「于是读侧 `readBoolean()` 门控后 `ClusterHealthStatus.readFrom(in)`」**。

**看「流式读写第 1 步 `indices` 的写侧」**：`if (indices == null) out.writeVInt(0); else out.writeStringArray(indices);`。

**看「于是读侧永远 `readStringArray()`」**。

**看「第二张表里 `indicesOptions` 在第 9 步」**：最后一步。

**看「于是 `super` 是第 0 步」**。

**看「`ClusterHealthRequest` 的头行 `implements IndicesRequest.Replaceable`」**：`Replaceable`。

**看「于是 `indices(String...)` 能替换索引列表」**。

**看「第三张表里 `waitForActiveShards(ActiveShardCount)` 与 `waitForActiveShards(int)` 两个重载」**：一对。

**看「于是 `int` 版转委托给枚举版」**。

**看「`ClusterHealthRequest` 的 `timeout` 在流式写里是第 2 步」**：`writeTimeValue`。

**看「于是读侧 `readTimeValue()`」**。

**看「第二张表里 `waitForEvents` 是第 7 步」**：在 `waitForNodes` 与 `waitForNoInitializingShards` 之间。

**看「于是两个门控字段不在相邻步」**。

**看「第三张表里 `waitForStatus` 的三个成员」**：getter、setter、两个快捷方法。

**看「于是 `GREEN`、`YELLOW` 都能用快捷方式」**。

**看「`waitForNoRelocatingShards` 与 `waitForNoInitializingShards` 的 setter 都带 javadoc」**：两段。

**看「于是 `waitForActiveShards` 的 setter 也带 javadoc」**。

**看「流式读里 `waitForStatus` 之后紧跟 `waitForNoRelocatingShards`」**：相邻两句。

**看「于是门控块之后先读一个布尔」**。

**看「第二张表里 `waitForNodes` 在第 6 步」**：夹在 `waitForActiveShards` 与 `waitForEvents` 之间。

**看「于是它前后都是对象型字段」**。

**本章补记**：`ClusterHealthRequest` 的字段分三组。等待条件：`waitForStatus`、`waitForNodes`、`waitForRelocatingShards`、`waitForInitializingShards`、`waitForActiveShards`、`waitForActivePrimaryShards` 与较新的 `waitForNoRelocatingShards`、`waitForNoInitializingShards`。索引相关：`indices`、`indicesOptions`、`includeDataStreams`。其它：`timeout`、`waitForEvents`、`clusterManagerNodeTimeout`（父类）以及一个四布尔 `clusterHealth` 的请求级开关。`waitForStatus` 默认 `null`，表示不等待状态。

**本章补记（再补）**：几个等待条件的默认值并不一致：`waitForStatus` 为 `null`、`waitForNodes` 为 `null`、`waitForActiveShards` 为 `ActiveShardCount.DEFAULT`，而 `waitForRelocatingShards` 与 `waitForInitializingShards` 是布尔默认 `false`。`indicesOptions` 由 `IndicesOptions.lenientExpandOpen()` 给出；`timeout` 默认 `TimeValue.timeValueSeconds(30)`，`waitForEvents` 默认 `null`。

**本章补记（收尾）**：另外 `ClusterHealthRequest` 的 `waitForNodes` 不是数字而是字符串：它可以是 `>2`、`ge(2)`、`le(2)`、`<2` 这样的不等式写法，也可以是纯数字表示「等于」，由动作层的 `prepareResponse` 按前缀解析。字符串形态让不等式与等号统一在一个字段里表达。

## 怎么实现的

### `waitForActiveShards` 的 `DEFAULT` 处理

`public ClusterHealthRequest waitForActiveShards(ActiveShardCount waitForActiveShards) { if (waitForActiveShards.equals(ActiveShardCount.DEFAULT)) { // the default for cluster health request is 0, not 1 this.waitForActiveShards = ActiveShardCount.NONE; } else { this.waitForActiveShards = waitForActiveShards; } return this; }`——**于是**「`DEFAULT` 被替换成 `NONE`」。 **于是**「注释写 `the default for cluster health request is 0, not 1`」。 **于是**「重载 `waitForActiveShards(final int waitForActiveShards)` 调 `waitForActiveShards(ActiveShardCount.from(waitForActiveShards))`」。

### `waitForStatus` 与两个快捷方法

`public ClusterHealthStatus waitForStatus() { return waitForStatus; }`、`public ClusterHealthRequest waitForStatus(ClusterHealthStatus waitForStatus) { this.waitForStatus = waitForStatus; return this; }`、`waitForGreenStatus()` 返回 `waitForStatus(ClusterHealthStatus.GREEN)`、`waitForYellowStatus()` 返回 `waitForStatus(ClusterHealthStatus.YELLOW)`——**于是**「两个快捷方法各一个枚举值」。 **于是**「状态常量用 `GREEN` 与 `YELLOW`」。

### 两个 `boolean` 的 setter 与 javadoc

`waitForNoRelocatingShards(boolean)` 的 javadoc：`Sets whether the request should wait for there to be no relocating shards before retrieving the cluster health status. Defaults to false, meaning the operation does not wait on there being no more relocating shards. Set to true to wait until the number of relocating shards in the cluster is 0.`。 `waitForNoInitializingShards(boolean)` 的 javadoc 同句式、把 relocating 换成 initializing——**于是**「两个 `boolean` 缺省 `false`」。 **于是**「方法体都是赋值 + `return this`」。

### `indices` 与 `indicesOptions`

`@Override public String[] indices() { return indices; }`、`@Override public ClusterHealthRequest indices(String... indices) { this.indices = indices; return this; }`、`@Override public IndicesOptions indicesOptions() { return indicesOptions; }`、`public ClusterHealthRequest indicesOptions(final IndicesOptions indicesOptions) { this.indicesOptions = indicesOptions; return this; }`——**于是**「`indices()` 与 `indices(String...)` 是 `@Override`，靠返回类型与形参区分」。 **于是**「`indicesOptions(IndicesOptions)` 不是 `@Override`」。

### `includeDataStreams` 与 `validate`

`@Override public boolean includeDataStreams() { return true; }`、`@Override public ActionRequestValidationException validate() { return null; }`——**于是**「包含数据流」。 **于是**「不做参数校验」。

### `waitForNodes` 与 `waitForEvents`

`waitForNodes()` 返回字段、`waitForNodes(String waitForNodes)` 赋值并 `return this`。 javadoc：`Waits for N number of nodes. Use "12" for exact mapping, ">12" and "<12" for range.`。 `waitForEvents(Priority waitForEvents)` 赋值并 `return this`、`waitForEvents()` 返回字段——**于是**「`waitForNodes` 是字符串、可写比较式」。 **于是**「`waitForEvents` 是 `Priority` 枚举」。

### `createTask`

`@Override public Task createTask(long id, String type, String action, TaskId parentTaskId, Map<String, String> headers) { return new CancellableTask(id, type, action, "", parentTaskId, headers); }`——**于是**「任务可取消」。 **于是**「任务名传空串」。

### 本页不展开的

**`MasterNodeReadRequest`**、**`ActiveShardCount`**、**`IndicesOptions`**、**`ClusterHealthStatus.readFrom`**、**`Priority`**、**`ClusterHealthRequestBuilder`**、**`ClusterHealthResponse`**、**`TransportClusterHealthAction`**——**本页没读它们**。

**文件顺序**：import、类、九个字段、三个构造器、`writeTo`、`indices`、`indicesOptions`、`includeDataStreams`、`timeout`、`waitForStatus`、`waitForGreenStatus`、`waitForYellowStatus`、`waitForNoRelocatingShards`、`waitForNoInitializingShards`、`waitForActiveShards`、`waitForNodes`、`waitForEvents`、`validate`、`createTask`。

**版权头 8 行、`package` 第 10 行**。

**看「`import` 分组」**：`ActionRequestValidationException`、`IndicesRequest`、`ActiveShardCount`、`IndicesOptions`、`MasterNodeReadRequest`、`ClusterHealthStatus`、`Priority`、`StreamInput`、`StreamOutput`、`TimeValue`、`CancellableTask`、`Task`、`TaskId`、`IOException`、`Map`。

**看「`ClusterHealthRequest` 的 javadoc」**：没有类级 javadoc。

**看「于是它只有方法级注释」**。

**看「`ClusterHealthRequest` 的 `waitForStatus` 方法 getter 在 setter 之前」**：顺序与其它字段相反。

**看「于是 `waitForEvents` 的 setter 在 getter 之前」**。

**看「`ClusterHealthRequest` 的 `waitForNodes` javadoc 有 `&gt;12` 与 `&lt;12` 两个转义」**：两处。

**看「于是它们是 HTML 实体」**。

**看「`ClusterHealthRequest` 的 `waitForActiveShards` javadoc 里 `{@link ActiveShardCount#ALL}` 与 `{@link ActiveShardCount#from(int)}`」**：两个链接。

**看「于是它们都指向 `ActiveShardCount`」**。

**看「`ClusterHealthRequest` 的 `indicesOptions` 方法接受 `final IndicesOptions indicesOptions`」**：形参带 `final`。

**看「于是方法体内直接赋给 `this.indicesOptions`」**。

**看「`ClusterHealthRequest` 的 `timeout` 方法仅 get 与 set 两句」**：getter 返回字段、setter 赋值并 `return this`。

**看「于是中间没有别的逻辑」**。

**看「`ClusterHealthRequest` 的 `waitForGreenStatus` 与 `waitForYellowStatus` 都没有参数」**：无参快捷。

**看「于是直接返回 `waitForStatus(枚举)`」**。

**看「`ClusterHealthRequest.validate` 返回类型是 `ActionRequestValidationException`」**：类型。

**看「于是返回 `null` 合法」**。

**看「`ClusterHealthRequest` 的 `includeDataStreams` 是 `@Override`」**：一个布尔。

**看「于是它返回 `true`」**。

**看「`ClusterHealthRequest` 的 `waitForActiveShards(int)` 形参带 `final`」**：`final int waitForActiveShards`。

**看「于是方法体一行 `return waitForActiveShards(ActiveShardCount.from(waitForActiveShards));`」**。

**看「`ClusterHealthRequest` 的 `waitForNodes` 方法名与字段同名」**：一个 getter 一个 setter。

**看「于是 `waitForNodes()` 返回字段、`waitForNodes(String)` 赋值」**。

**看「`ClusterHealthRequest` 的 `indicesOptions()` 与 `indicesOptions(IndicesOptions)` 一对」**：一 get 一 set。

**看「于是 `indicesOptions()` 直接返回字段」**。

**看「`ClusterHealthRequest` 的 `indices(String...)` 用变参」**：`String... indices`。

**看「于是可以传多个索引」**。

**看「`ClusterHealthRequest` 里 `@Override` 出现在 `writeTo`、`indices`、`indicesOptions`、`includeDataStreams`、`validate`、`createTask`」**：六处。

**看「于是 `indices` 的 `@Override` 有两处」**。

**看「`ClusterHealthRequest` 里 `if (in.readBoolean())` 出现两次」**：两处门控。

**看「于是 `if (waitForStatus == null)` 与 `if (waitForEvents == null)` 是写侧」**。

**看「`ClusterHealthRequest` 的 `waitForNoRelocatingShards()` getter 返回字段」**：一行。

**看「于是 `waitForNoInitializingShards()` 也是」**。

**看「`ClusterHealthRequest` 的 `timeout` 缺省值与 `timeout()` 的返回类型」**：`TimeValue`。

**看「于是 `writeTimeValue(timeout)` 有类型可依」**。

**看「`ClusterHealthRequest` 的 `waitForActiveShards` 的 `equals` 判断的是 `ActiveShardCount.DEFAULT`」**：一个枚举值。

**看「于是别传 `DEFAULT` 就按原样存」**。

**看「`ClusterHealthRequest` 的 `waitForNoRelocatingShards(boolean)` 与 `waitForNoInitializingShards(boolean)` 都无 `final`」**：形参。

**看「于是只有 `indicesOptions` 与 `waitForActiveShards(int)` 带 `final`」**。

**看「`ClusterHealthRequest` 的 `waitForGreenStatus` / `waitForYellowStatus` 各一行」**：两个快捷方法。

**看「于是 `waitForStatus(ClusterHealthStatus.GREEN)` 可被替代」**。

## 一次操作里数据怎么变

**`new ClusterHealthRequest(TimeValue)`**：`super(masterNodeTimeout)` → 九个字段走初始值。

**`new ClusterHealthRequest(TimeValue, "idx")`**：`super(...)` → `this.indices = indices`。

**`request.waitForGreenStatus()`**：`waitForStatus(ClusterHealthStatus.GREEN)` → `this.waitForStatus = GREEN`。

**`request.waitForActiveShards(ActiveShardCount.DEFAULT)`**：`equals(DEFAULT)` → 置 `NONE`。

**`request.waitForNodes(">=2")`**：`this.waitForNodes = ">=2"` → `return this`。

**`request.writeTo(out)`**：十步（含 `super`）→ 两个门控写值。

**`new ClusterHealthRequest(in)`**：十步读 → 两个门控读值。

**`request.createTask(...)`**：`new CancellableTask(id, type, action, "", parentTaskId, headers)`。

**八步**：无参造、带索引造、等绿、`waitForActiveShards(DEFAULT)`、`waitForNodes`、`writeTo`、流式造、`createTask`。

**前三步是造与设**。

**后两步是读写**。

**看「`new ClusterHealthRequest(TimeValue)`」**：`super(masterNodeTimeout)` → 九个字段走初始值。

**看「`new ClusterHealthRequest(TimeValue, "idx")`」**：`super(...)` → `this.indices = indices`。

**看「`request.waitForGreenStatus()`」**：`waitForStatus(ClusterHealthStatus.GREEN)` → `this.waitForStatus = GREEN`。

**看「`request.waitForActiveShards(ActiveShardCount.DEFAULT)`」**：`equals(DEFAULT)` → 置 `NONE`。

**看「`request.waitForNodes(">=2")`」**：`this.waitForNodes = ">=2"` → `return this`。

**看「`request.writeTo(out)`」**：十步（含 `super`）→ 两个门控写值。

**看「`new ClusterHealthRequest(in)`」**：十步读 → 两个门控读值。

**看「`request.createTask(...)`」**：`new CancellableTask(id, type, action, "", parentTaskId, headers)`。

**看「`request.timeout(TimeValue.timeValueSeconds(60))`」**：改 `timeout` 字段。

**看「于是 `writeTo` 里写的是新值」**。

**看「`request.waitForNoRelocatingShards(true)`」**：置 `true`。

**看「于是 `writeTo` 里写 `writeBoolean(true)`」**。

**看「`request.waitForEvents(Priority.HIGH)`」**：置优先级。

**看「于是 `writeTo` 里走 `Priority.writeTo(waitForEvents, out)`」**。

**看「`new ClusterHealthRequest(TimeValue, (String[]) null)`」**：`indices` 传 `null`。

**看「于是 `writeTo` 走 `writeVInt(0)` 分支」**。

**看「`request.indicesOptions(IndicesOptions.strictExpandOpen())`」**：换 options。

**看「于是 `writeTo` 里写 `indicesOptions.writeIndicesOptions(out)`」**。

**看「`waitForEvents` 写侧的 `Priority.writeTo(waitForEvents, out)`」**：静态方法。

**看「于是读侧用 `Priority.readFrom(in)`」**。

**看「`request.waitForYellowStatus()`」**：`waitForStatus(ClusterHealthStatus.YELLOW)` → `this.waitForStatus = YELLOW`。

**看「于是只有 `GREEN` 与 `YELLOW` 两个快捷方法」**。

**看「`request.all`」**：没有这样的方法。

**看「于是每个条件都要单独设」**。

**看「`request.indices("a","b")`」**：`this.indices = indices`。

**看「于是 `indices()` 再调返回同一个数组」**。

**看「`request.waitForActiveShards(0)`」**：调 `ActiveShardCount.from(0)` → 枚举版 → 赋值。

**看「于是数字被转成枚举」**。

**看「`request.waitForNoInitializingShards(true)`」**：置 `true`。

**看「于是 `writeTo` 里第 8 步写 `out.writeBoolean(true)`」**。

**看「`request.waitForStatus(YELLOW)`」**：直接传枚举。

**看「于是与 `waitForYellowStatus()` 等价」**。

**看「`request.createTask` 的六个实参」**：`id`、`type`、`action`、`""`、`parentTaskId`、`headers`。

**看「于是第四个是空串」**。

**看「`new ClusterHealthRequest(in)` 里 `super(in)` 是第一步」**：先给父类读。

**看「于是之后才是九个字段」**。

**看「`request.waitForEvents(null)`」**：把优先级设回 `null`。

**看「于是 `writeTo` 里写 `writeBoolean(false)`」**。

**看「`request.indicesOptions()` 取回刚设的 options」**：同引用。

**看「于是 `writeTo` 里写的就是它」**。

**看「`request.waitForNodes("<12")`」**：比较式字符串。

**看「于是 `writeTo` 里 `out.writeString("<12")`」**。

**看「`request.writeTo(out)` 与 `new ClusterHealthRequest(in)` 对称」**：十步对十步。

**看「于是门控布尔也一一对应」**。

**看「`request.indices("a","b")` 后 `writeTo` 走 `writeStringArray(indices)`」**：两个元素。

**看「于是 `indices == null` 的分支不走到」**。

**看「`waitForActiveShards` 两版走同一个字段」**：枚举版赋值、`int` 版转委托。

**看「于是两条路径写的是同一个 `waitForActiveShards`」**。

**本章补记（操作）**：`timeout(TimeValue)` 与 `timeout(String)` 共用一个字段；`waitForStatus(ClusterHealthStatus)` 把枚举存进 `waitForActivePrimaryShards` 之外的那个字段。`clear()` 之类的方法并不存在——所有开关都是单独设的。真正的「变化」发生在设完之后的读取：动作层调 `getWaitCount` 逐项检查这些字段是否为「空或默认值」，因此 `waitForStatus` 置 `null` 就不算一项等待条件，而 `waitForNodes` 置 `null` 或 `` 也不算。若索引数组空，则不检查任何索引；一旦非空，动作层会去解析索引表达式，解析失败时直接把状态设成 `RED`。

## 关键取舍

- **九个字段全是 `private` 无 `final`。** 都可改；代价是「没有不可变快照」。
- **`timeout` 缺省 30 秒。** 有上限；代价是「要等更久得显式设」。
- **`indicesOptions` 缺省 `lenientExpandHidden()`。** 展开隐藏索引、容忍缺索引；代价是「默认比较宽」。
- **`waitForStatus` 缺省 `null`。** 不指定状态；代价是「读写得用 `boolean` 门控」。
- **`waitForActiveShards` 缺省 `NONE`。** 零个而不是一个；代价是「与其它请求的 `DEFAULT` 不同」。
- **`waitForActiveShards` 把 `DEFAULT` 替换成 `NONE`。** 避免误用 1；代价是「多一个 `if`」。
- **两个 `boolean` 缺省 `false`。** 不等 shard 迁移；代价是「要等得显式设 `true`」。
- **`waitForNodes` 用字符串。** 可写 `>=12` 这类比较式；代价是「解析留给后面」。
- **`waitForEvents` 是 `Priority`。** 按优先级等；代价是「可空、要门控」。
- **`indices` 为 `null` 时写 `writeVInt(0)`。** 空表示全部；代价是「读时用 `readStringArray`」。
- **`validate()` 返回 `null`。** 不校验；代价是「错误延后」。
- **`createTask` 用空串任务名。** 可取消；代价是「描述不来自请求」。

**`package` 是 `org.elasticsearch.action.admin.cluster.health`**。

**`import` 十五组**。

**这个类没有类级 javadoc**。

**`waitForStatus` 的 getter 在前、`waitForEvents` 的 getter 在后**。

**`waitForNodes` 的 javadoc 里比较式写成 HTML 实体**。

**`waitForActiveShards` 的 javadoc 里有两个 `{@link ActiveShardCount...}` 链接**。

**`indicesOptions(IndicesOptions)` 的形参带 `final`**。

**`timeout` 的 getter 与 setter 各一句**。

**`waitForGreenStatus()` 与 `waitForYellowStatus()` 都无参、直接 `return waitForStatus(...)`**。

**`validate()` 的返回类型是 `ActionRequestValidationException`、返回 `null`**。

**`includeDataStreams()` 覆写后返回 `true`**。

**`waitForActiveShards(final int ...)` 的方法体只有一行**。

**`waitForNodes` 的 getter 无参、setter 收 `String`**。

**`indicesOptions()` 返回的是那个字段本身、不是拷贝**。

**`indices(String... indices)` 与构造器都收变参 `String... indices`**。

**`@Override` 在这个类里出现六处（含 `indices` 两处）**。

**读侧两个 `if (in.readBoolean())`、写侧两个 `if (... == null)`**。

**两个 `boolean` 的 getter 都只有 `return 字段;` 一句**。

**`timeout` 的 getter 返回 `TimeValue`**。

**`waitForActiveShards` 只对 `DEFAULT` 做替换、其它按原样**。

**这个类里形参带 `final` 的只有两处**。

**两个快捷方法各自只有一行 `return waitForStatus(...)`**。

## 边界与常见误解

- **`timeout` 缺省 `TimeValue.timeValueSeconds(30)`、`indicesOptions` 缺省 `IndicesOptions.lenientExpandHidden()`。**
- **`waitForActiveShards` 缺省 `ActiveShardCount.NONE`；传入 `DEFAULT` 会被换成 `NONE`。**
- **流式写里 `indices == null` 时写 `out.writeVInt(0)`、否则 `out.writeStringArray(indices)`。**
- **`waitForStatus` 与 `waitForEvents` 两个可空字段各用 `readBoolean()`/`writeBoolean(...)` 门控。**
- **`validate()` 返回 `null`。**
- **`createTask` 返回 `new CancellableTask(id, type, action, "", parentTaskId, headers)`。**
- **`includeDataStreams()` 返回 `true`。**
- **`waitForNodes` 的 javadoc 说 `Use "12" for exact mapping, ">12" and "<12" for range.`。**

- **三张表：九个字段、读写顺序、链式方法。**
- **缺省 `waitForActiveShards` 是 `NONE`**。
- **`indices == null` 时写 `writeVInt(0)`**。

- **第一张表九行。** `indices`、`indicesOptions`、`timeout`、`waitForStatus`、两个 `boolean`、`waitForActiveShards`、`waitForNodes`、`waitForEvents`。
- **第二张表十行。** 第 0 步是 `super`；两个门控在第 3 与第 7 步。
- **链式 setter 十个、快捷方法两个。**
- **`timeout(TimeValue)` 赋值后 `return this`、`writeTo` 写新值。**
- **九个字段里 `waitForStatus` 与 `waitForEvents` 缺省 `null`。**
- **本页也不去说 `TimeValue` 里面有哪些字段。**
- **两个 `boolean` 在九个字段里相邻（第 5、6 行）。**
- **`waitForNoRelocatingShards(true)` 之后 `writeTo` 写 `out.writeBoolean(true)`。**
- **本页也不去说 `writeBoolean` 到底写几个字节。**
- **`waitForEvents(Priority)` 的 setter 在 `writeTo` 里走 `Priority.writeTo(waitForEvents, out)`。**
- **`waitForNodes` 缺省 `""`、`waitForEvents` 缺省 `null`。**
- **本页也不去说 `Priority` 里有哪些枚举值。**
- **`waitForActiveShards` 的 javadoc 里写 `Set this value to ActiveShardCount.ALL to wait for all shards`。**
- **`indices` 传 `null` 时 `writeTo` 走 `writeVInt(0)` 分支。**
- **本页也不去说 `ActiveShardCount.ALL` 是怎么实现的。**
- **`indicesOptions(IndicesOptions)` 换掉整个 options 对象。**
- **`waitForNodes` 里 `"12"` 是精确、`">12"` 与 `"<12"` 是范围。**
- **本页也不去说 `IndicesOptions` 里面有哪些字段。**
- **`waitForStatus` 写侧非空时先 `writeBoolean(true)` 再 `writeByte(waitForStatus.value())`。**
- **`waitForEvents` 写侧调 `Priority.writeTo(waitForEvents, out)`、读侧 `Priority.readFrom(in)`。**
- **本页也不去说 `writeByte` 写进去的是什么取值。**
- **`waitForYellowStatus()` 调 `waitForStatus(ClusterHealthStatus.YELLOW)`。**
- **写侧 `indices` 有两个分支、读侧只有 `readStringArray()` 一句。**
- **本页也不去说 `writeVInt` 是怎么编码的。**
- **`ClusterHealthRequest` 没有 `all()` 一类的批量方法。**
- **流式读写里 `indicesOptions` 是最后一步、`super` 是第 0 步。**
- **本页也不去说 `MasterNodeReadRequest` 里 `masterNodeTimeout` 怎么用。**
- **`indices("a","b")` 直接存那个数组、`indices()` 返回同一引用。**
- **`implements IndicesRequest.Replaceable` 让 `indices(String...)` 可替换。**
- **本页也不去说 `IndicesRequest.Replaceable` 这个接口。**
- **`waitForActiveShards(int)` 转委托给 `waitForActiveShards(ActiveShardCount.from(int))`。**
- **`waitForActiveShards(0)` 走 `ActiveShardCount.from(0)`。**
- **本页也不去说 `ActiveShardCount.from` 会怎么处理负数。**
- **`waitForNoInitializingShards(true)` 之后 `writeTo` 第 8 步写 `out.writeBoolean(true)`。**
- **`timeout` 在流式写里用 `out.writeTimeValue(timeout)`、读侧 `readTimeValue()`。**
- **本页也不去说 `writeTimeValue` 是怎么编码的。**
- **两个门控字段在第 3 步与第 7 步、并不相邻。**
- **`waitForStatus(YELLOW)` 与 `waitForYellowStatus()` 等价。**
- **本页也不去说 `Priority.readFrom` 是怎么样实现的。**
- **`createTask` 的六个实参里第四个是空串 `""`。**
- **`waitForStatus` 只有 getter、setter 与 green、yellow 两个快捷方法。**
- **本页也不去说 `CancellableTask` 的构造器有哪些实参。**
- **流式读里第一步是 `super(in)`、之后才读九个字段。**
- **两个 `boolean` 的 setter 与 `waitForActiveShards` 的 setter 都写了 javadoc。**
- **本页也不去说 `MasterNodeReadRequest(StreamInput)` 的构造器里做了什么。**
- **`waitForEvents(null)` 之后 `writeTo` 走 `writeBoolean(false)` 分支。**
- **`waitForEvents` 与 `waitForStatus` 都能被设回 `null`。**
- **本页也不去说 `Priority` 的 `toString` 返回什么。**
- **`indicesOptions()` 取回的是刚设的同一个 options 对象。**
- **流式读里门控块之后紧跟 `waitForNoRelocatingShards = in.readBoolean()`。**
- **本页也不去说 `ClusterHealthStatus` 的 `value()` 返回什么数字。**
- **流式读写第 6 步是 `waitForNodes`、第 5 步是 `waitForActiveShards`。**
- **`waitForNodes("<12")` 之后 `writeTo` 写 `out.writeString("<12")`。**
- **本页也不去说 `readString` 用的是什么编码。**
- **`writeTo` 与流式构造器的十步一一对应、门控布尔也对应。**
- **本页也不去说 `writeTo` 里 `super` 到底写了哪些字段。**
- **`writeTo` 里 `indices` 非空时走 `out.writeStringArray(indices)` 分支。**
- **本页也不去说 `writeStringArray` 是怎么样实现的。**
- **`waitForActiveShards(int)` 转委托后与枚举版写同一个字段。**
- **本页也不去说 `ActiveShardCount.DEFAULT` 的值是多少。**
- **本页只读了一个源文件、一共 238 行。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `ClusterHealthRequestBuilder` 里面有哪些字段。**

## 源码落点

- [类声明与九个字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequest.java#L29-L39)：九个 `private`。
- [三个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequest.java#L41-L65)：`super`、`readStringArray`、两个门控。
- [`writeTo`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequest.java#L68-L93)：`writeVInt(0)`、`writeByte(waitForStatus.value())`、`Priority.writeTo`。
- [`indices()`、`indices(String...)`、`indicesOptions`、`includeDataStreams`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequest.java#L96-L119)：`@Override`、`return true`。
- [`timeout` 与 `waitForStatus` 四个方法](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequest.java#L121-L145)：`GREEN`、`YELLOW`。
- [两个 `boolean` 的 getter 与 setter](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequest.java#L147-L175)：两段 javadoc。
- [`waitForActiveShards` 两个重载](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequest.java#L177-L206)：`equals(DEFAULT)`、`ActiveShardCount.from`。
- [`waitForNodes` 与 `waitForEvents`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequest.java#L208-L227)：javadoc 的比较式。
- [`validate` 与 `createTask`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequest.java#L229-L237)：`return null`、`new CancellableTask`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthRequest.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ClusterHealthRequest`：九个字段、三个构造器、十个链式 setter、两个快捷方法、流式读写里两个 `boolean` 门控、`waitForActiveShards` 把 `DEFAULT` 换成 `NONE`。需要记住三条边界——**缺省 `waitForActiveShards` 是 `NONE`**、**`indices == null` 时写 `writeVInt(0)`**、**`validate()` 返回 `null`**。
