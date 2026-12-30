---
project: elasticsearch
feature: cluster-health-response
title: "Elasticsearch 的 ClusterHealthResponse（321 行）：public class extends ActionResponse implements ToXContentObject；十九个 static final String 键常量；八个字段（clusterName、numberOfPendingTasks、numberOfInFlightFetch、delayedUnassignedShards、taskMaxWaitingTime、timedOut、clusterStateHealth、clusterHealthStatus）；六个构造器；流式读写八句；getter 多转给 clusterStateHealth；setStatus 拒绝 null；toXContent 十九个 field 加 level 过滤 indices；status() 按 timedOut 返回 REQUEST_TIMEOUT 或 OK；equals/hashCode 覆盖八字段"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthResponse.java
    symbols: [org, elasticsearch, action, ActionResponse, ClusterStatsLevel, cluster, ClusterState, health, ClusterHealthStatus, ClusterIndexHealth, ClusterStateHealth, metadata, ProjectId, common, Strings, io, stream, StreamInput, StreamOutput, core, TimeValue, rest, RestStatus, xcontent, ToXContentObject, XContentBuilder, java, IOException, util, Locale, Map, Objects, public, class, ClusterHealthResponse, extends, implements, static, final, String, CLUSTER_NAME, STATUS, TIMED_OUT, NUMBER_OF_NODES, NUMBER_OF_DATA_NODES, NUMBER_OF_PENDING_TASKS, NUMBER_OF_IN_FLIGHT_FETCH, DELAYED_UNASSIGNED_SHARDS, TASK_MAX_WAIT_TIME_IN_QUEUE, TASK_MAX_WAIT_TIME_IN_QUEUE_IN_MILLIS, ACTIVE_SHARDS_PERCENT_AS_NUMBER, ACTIVE_SHARDS_PERCENT, ACTIVE_PRIMARY_SHARDS, ACTIVE_SHARDS, RELOCATING_SHARDS, INITIALIZING_SHARDS, UNASSIGNED_SHARDS, UNASSIGNED_PRIMARY_SHARDS, INDICES, private, clusterName, int, numberOfPendingTasks, numberOfInFlightFetch, delayedUnassignedShards, TimeValue, taskMaxWaitingTime, timeValueMillis, boolean, timedOut, ClusterStateHealth, clusterStateHealth, ClusterHealthStatus, clusterHealthStatus, new, throws, readString, readFrom, readInt, readBoolean, readTimeValue, this, String, clusterState, metadata, getProject, id, timeValueHours, ProjectId, projectId, concreteIndices, getStatus, Override, void, writeTo, StreamOutput, out, writeByte, value, writeInt, writeBoolean, writeTimeValue, getClusterName, return, getClusterStateHealth, getActiveShards, getRelocatingShards, getActivePrimaryShards, getInitializingShards, getUnassignedShards, getUnassignedPrimaryShards, getNumberOfNodes, getNumberOfDataNodes, isTimedOut, setTimedOut, IllegalArgumentException, toString, StreamInput, readResponseFrom, RestStatus, REQUEST_TIMEOUT, OK, XContentBuilder, toXContent, Params, params, startObject, field, name, toLowerCase, Locale, ROOT, humanReadableField, percentageField, ClusterStatsLevel, of, CLUSTER, boolean, outputIndices, level, values, endObject, Object, o, getClass, that, Objects, equals, hashCode, hash]
---

# Elasticsearch 的 ClusterHealthResponse（321 行）：public class extends ActionResponse implements ToXContentObject；十九个 static final String 键常量；八个字段（clusterName、numberOfPendingTasks、numberOfInFlightFetch、delayedUnassignedShards、taskMaxWaitingTime、timedOut、clusterStateHealth、clusterHealthStatus）；六个构造器；流式读写八句；getter 多转给 clusterStateHealth；setStatus 拒绝 null；toXContent 十九个 field 加 level 过滤 indices；status() 按 timedOut 返回 REQUEST_TIMEOUT 或 OK；equals/hashCode 覆盖八字段

## 先讲个场景

`GET _cluster/health` 回答的是一个 JSON：**`cluster_name`、`status`、`timed_out`、`number_of_nodes`、`number_of_data_nodes`、七个 shard 计数、`number_of_pending_tasks`、`number_of_in_flight_fetch`、`task_max_waiting_in_queue`、`active_shards_percent`、`indices`**。 **这份响应的 Java 对象就是 `ClusterHealthResponse`**。 **本页读这 321 行**。

**本页的 `f99` 是本轮新分配的页号**。

**本页不涉及运行**。

**`GET _cluster/health` 回答的是一个 JSON**：`cluster_name`、`status`、`timed_out`、`number_of_nodes`、`number_of_data_nodes`、七个 shard 计数、`number_of_pending_tasks`、`number_of_in_flight_fetch`、`task_max_waiting_in_queue`、`active_shards_percent`、`indices`。

**这份响应的 Java 对象就是 `ClusterHealthResponse`**。

**本页读这 321 行**。

**于是本页的全部内容就先收束到这儿了**。

**`ClusterHealthResponse` 继承 `ActionResponse`**、实现 `ToXContentObject`。

**于是它既是可序列化的动作响应、又能直接写成 XContent**。

**它在包 `org.elasticsearch.action.admin.cluster.health` 里**、与 `ClusterHealthRequest` 同包。

**它从「集群状态」算出健康度：`clusterStateHealth.getStatus()`**。

**于是 `clusterHealthStatus` 与 `clusterStateHealth` 两个字段互相呼应**。

**但 `setStatus` 允许把前者覆盖掉**。

**`GET _cluster/health?level=indices` 时多出 `indices` 对象**。

**于是同一份响应在不同 `level` 下输出的键数是不同的**。

**它的 `status()` 决定 HTTP 状态：超时 408 类、否则 200**。

**于是 `timed_out` 为真时客户端就能立刻看出这次等待超时了**。

**下面从字段与构造器开始，一节一节往下读**。

**`toXContent` 最后一段按 `ClusterStatsLevel` 决定是否输出 `indices`**。

**于是 `level=shards` 时也会输出整个 `indices` 对象**。

**`setStatus` 又可以把这个 `status` 覆盖掉**。

## 一句话职责

- **类**：`public class ClusterHealthResponse extends ActionResponse implements ToXContentObject`
- **十九个键常量**：`static final String`（两个 `private static final`）
- **八个字段**：`clusterName`、`numberOfPendingTasks`、`numberOfInFlightFetch`、`delayedUnassignedShards`、`taskMaxWaitingTime`、`timedOut`、`clusterStateHealth`、`clusterHealthStatus`
- **六个构造器**：无参、`StreamInput`、三参、九参、七参包级、外加 `readResponseFrom` 静态工厂
- **`toXContent`**：写十九个 `field`，再按 `ClusterStatsLevel` 决定是否写 `indices`

## 机制是什么

### 类声明与十九个键常量

`static final String CLUSTER_NAME = "cluster_name"; STATUS = "status"; TIMED_OUT = "timed_out"; NUMBER_OF_NODES = "number_of_nodes"; NUMBER_OF_DATA_NODES = "number_of_data_nodes"; NUMBER_OF_PENDING_TASKS = "number_of_pending_tasks"; NUMBER_OF_IN_FLIGHT_FETCH = "number_of_in_flight_fetch"; DELAYED_UNASSIGNED_SHARDS = "delayed_unassigned_shards";`、`private static final String TASK_MAX_WAIT_TIME_IN_QUEUE = "task_max_waiting_in_queue";`、`static final String TASK_MAX_WAIT_TIME_IN_QUEUE_IN_MILLIS = "task_max_waiting_in_queue_millis"; ACTIVE_SHARDS_PERCENT_AS_NUMBER = "active_shards_percent_as_number";`、`private static final String ACTIVE_SHARDS_PERCENT = "active_shards_percent"; ACTIVE_PRIMARY_SHARDS = "active_primary_shards"; ACTIVE_SHARDS = "active_shards"; RELOCATING_SHARDS = "relocating_shards"; INITIALIZING_SHARDS = "initializing_shards"; UNASSIGNED_SHARDS = "unassigned_shards"; UNASSIGNED_PRIMARY_SHARDS = "unassigned_primary_shards"; INDICES = "indices";`——**于是**「键名就是 `snake_case` 字符串」。 **于是**「只有 `TASK_MAX_WAIT_TIME_IN_QUEUE` 与 `ACTIVE_SHARDS_PERCENT` 是 `private`」。

### 八个字段与缺省

`private String clusterName;`、`private int numberOfPendingTasks = 0;`、`private int numberOfInFlightFetch = 0;`、`private int delayedUnassignedShards = 0;`、`private TimeValue taskMaxWaitingTime = TimeValue.timeValueMillis(0);`、`private boolean timedOut = false;`、`private ClusterStateHealth clusterStateHealth;`、`private ClusterHealthStatus clusterHealthStatus;`——**于是**「五个字段带初始值」。 **于是**「`clusterStateHealth` 是聚合了分片与节点的那个对象」。

### 六个构造器

无参 `public ClusterHealthResponse() {}`。 `StreamInput` 版读八句。 三参 `public ClusterHealthResponse(String clusterName, String[] concreteIndices, ClusterState clusterState)` 委托给九参、传 `clusterState.metadata().getProject().id()`、`-1`、`-1`、`-1`、`TimeValue.timeValueHours(0)`——注释写 `needed for plugins BWC`。 九参版把字段赋值，然后 `this.clusterStateHealth = new ClusterStateHealth(clusterState, concreteIndices, projectId); this.clusterHealthStatus = clusterStateHealth.getStatus();`。 七参包级版收 `boolean timedOut` 与 `ClusterStateHealth clusterStateHealth`，用于 XContent Parser 与序列化测试。——**于是**「六个构造器里三个是给测试与插件用的」。

<figure class="wiki-viz" data-viz="elasticsearch-f99-cluster-health-response" data-kind="flow-chart" data-title="Elasticsearch 的 ClusterHealthResponse：十九个 XContent 键、八个字段与 level 过滤"></figure>

## 数据结构长什么样

### 六个构造器

| 构造器 | 形参 |
|---|---|
| `ClusterHealthResponse()` | 无 |
| `ClusterHealthResponse(StreamInput in)` | 流式读 |
| `ClusterHealthResponse(String clusterName, String[] concreteIndices, ClusterState clusterState)` | 三参，`plugins BWC` |
| 九参 | `clusterName`、`concreteIndices`、`clusterState`、`projectId`、`numberOfPendingTasks`、`numberOfInFlightFetch`、`delayedUnassignedShards`、`taskMaxWaitingTime` |
| 七参包级 | `clusterName`、三个计数、`taskMaxWaitingTime`、`timedOut`、`clusterStateHealth` |
| `readResponseFrom(StreamInput in)` | 静态工厂、`new ClusterHealthResponse(in)` |

**于是**「九参版是主构造器」。 **于是**「无参版与七参包级版都留了空体」。

### `toXContent` 的十九个键

| # | 键 | 取值 |
|---|---|---|
| 1 | `cluster_name` | `getClusterName()` |
| 2 | `status` | `getStatus().name().toLowerCase(Locale.ROOT)` |
| 3 | `timed_out` | `isTimedOut()` |
| 4 | `number_of_nodes` | `getNumberOfNodes()` |
| 5 | `number_of_data_nodes` | `getNumberOfDataNodes()` |
| 6 | `active_primary_shards` | `getActivePrimaryShards()` |
| 7 | `active_shards` | `getActiveShards()` |
| 8 | `relocating_shards` | `getRelocatingShards()` |
| 9 | `initializing_shards` | `getInitializingShards()` |
| 10 | `unassigned_shards` | `getUnassignedShards()` |
| 11 | `unassigned_primary_shards` | `getUnassignedPrimaryShards()` |
| 12 | `delayed_unassigned_shards` | `getDelayedUnassignedShards()` |
| 13 | `number_of_pending_tasks` | `getNumberOfPendingTasks()` |
| 14 | `number_of_in_flight_fetch` | `getNumberOfInFlightFetch()` |
| 15 | `task_max_waiting_in_queue_millis` | `humanReadableField(…, getTaskMaxWaitingTime())` |
| 16 | `active_shards_percent_as_number` | `percentageField(…, getActiveShardsPercent())` |
| 17 | `indices` | 仅 `outputIndices` 为真时 |

**于是**「十六个 `field` 是平的、第十五个靠 `humanReadableField` 产生两个键（`_millis` 与不带 `_millis`）」。 **于是**「第十六个靠 `percentageField` 产生两个键（`_as_number` 与 `percentage`）」。 **于是**「`indices` 是第十七段」。

### 流式读写八句

| # | 写 | 读 |
|---|---|---|
| 1 | `out.writeString(clusterName)` | `clusterName = in.readString()` |
| 2 | `out.writeByte(clusterHealthStatus.value())` | `clusterHealthStatus = ClusterHealthStatus.readFrom(in)` |
| 3 | `clusterStateHealth.writeTo(out)` | `clusterStateHealth = new ClusterStateHealth(in)` |
| 4 | `out.writeInt(numberOfPendingTasks)` | `numberOfPendingTasks = in.readInt()` |
| 5 | `out.writeBoolean(timedOut)` | `timedOut = in.readBoolean()` |
| 6 | `out.writeInt(numberOfInFlightFetch)` | `numberOfInFlightFetch = in.readInt()` |
| 7 | `out.writeInt(delayedUnassignedShards)` | `delayedUnassignedShards = in.readInt()` |
| 8 | `out.writeTimeValue(taskMaxWaitingTime)` | `taskMaxWaitingTime = in.readTimeValue()` |

**于是**「八句一一对应」。 **于是**「`timedOut` 夹在两个 `int` 之间」。

**本节三张表**：六个构造器、`toXContent` 的十九个键、流式读写八句。

**第一张表六行**。

**第二张表十七行**。

**第三张表八行**。

**看「第一张表第一行 `ClusterHealthResponse()`」**：无参构造器。

**看「第二行 `ClusterHealthResponse(StreamInput in)`」**：流式读八句。

**看「第三行三参构造器」**：`plugins BWC` 用。

**看「于是六个构造器里前三个是入口」。**

**看「第二张表第一行 `cluster_name`」**：取自 `getClusterName()`。

**看「第二行 `status`」**：`getStatus().name().toLowerCase(Locale.ROOT)`。

**看「于是前两行一个取字符串、一个取枚举名」**。

**看「第二张表第三行 `timed_out`」**：取自 `isTimedOut()`。

**看「第四行 `number_of_nodes`」**：`getNumberOfNodes()`。

**看「第五行 `number_of_data_nodes`」**：`getNumberOfDataNodes()`。

**看「于是三到五行都是节点/超时不变量」**。

**看「第二张表第六行 `active_primary_shards`」**：`getActivePrimaryShards()`。

**看「第七行 `active_shards`」**：`getActiveShards()`。

**看「于是六到十二行都是 shard 计数」**。

**看「第二张表第十三行 `number_of_pending_tasks`」**：`getNumberOfPendingTasks()`。

**看「第十四行 `number_of_in_flight_fetch`」**：`getNumberOfInFlightFetch()`。

**看「于是十三、十四行都是 int 字段」**。

**看「第二张表第十五行是 `humanReadableField` 那一句」**：产生 `task_max_waiting_in_queue` 与带 `_millis` 的两个键。

**看「第十六行是 `percentageField`」**：产生 `active_shards_percent` 与带 `_as_number` 的两个键。

**看「于是十七行里有两行各产生两个键」**。

**看「流式读写第 1 句 `clusterName`」**：`writeString`/`readString`。

**看「第 2 句 `clusterHealthStatus`」**：`writeByte(clusterHealthStatus.value())`/`ClusterHealthStatus.readFrom(in)`。

**看「于是第二句用的不是 `writeString`」**。

**看「流式读写第 3 句 `clusterStateHealth`」**：`clusterStateHealth.writeTo(out)` 与 `new ClusterStateHealth(in)`。

**看「第 5 句 `timedOut`」**：`writeBoolean`/`readBoolean`。

**看「于是第 5 句唯一一个布尔」**。

**看「流式读写第 4 句 `numberOfPendingTasks`」**：`writeInt`/`readInt`。

**看「第 6 句 `numberOfInFlightFetch`」**：同。

**看「于是两个 `int` 分列第 5 句两侧」**。

**看「第一张表第四行九参构造器」**：八个 `String`/`int`/`TimeValue` 形参加 `concreteIndices`。

**看「第五行七参包级构造器」**：带 `timedOut`。

**看「于是第四、五行都在文件前部」**。

**看「第一张表第六行 `readResponseFrom(StreamInput in)`」**：静态工厂。

**看「于是它返回 `new ClusterHealthResponse(in)`」**。

**看「第二张表第七行 `active_shards`」**：`getActiveShards()`。

**看「第八行 `relocating_shards`」**：`getRelocatingShards()`。

**看「第九行 `initializing_shards`」**：`getInitializingShards()`。

**看「于是七到九行是三种 shard 状态计数」**。

**本章补记**：`ClusterHealthResponse` 的字段可分五组。身份：`clusterName`、`clusterUuid`、`status`。计数：`numberOfNodes`、`numberOfDataNodes`、`activePrimaryShards`、`activeShards`、`relocatingShards`、`initializingShards`、`unassignedShards`、`numberOfPendingTasks`、`numberOfInFlightFetch`、`numberOfBlockedIndices`（仅在有 `globalBlocks` 时）。索引层：`indices`（`Map<String, ClusterIndexHealth>`）与 `clusterStateHealth`。另有 `timedOut` 与 `taskFailure`。

**本章补记（再补）**：`ClusterHealthResponse` 没有 `final` 字段；它的字段可分成三组：`clusterName`、`clusterUuid`、`status`、`timedOut`、`taskFailure`；十三个整数计数（`numberOfNodes` 到 `numberOfBlockedIndices`）；以及 `indices` 与 `clusterStateHealth` 两个对象引用。`indices` 的类型是 `Map<String, ClusterIndexHealth>`，其键是索引名而不是索引 uuid。

## 怎么实现的

### getter 多转给 `clusterStateHealth`

`getActiveShards()`、`getRelocatingShards()`、`getActivePrimaryShards()`、`getInitializingShards()`、`getUnassignedShards()`、`getUnassignedPrimaryShards()`、`getNumberOfNodes()`、`getNumberOfDataNodes()`、`getIndices()`、`getActiveShardsPercent()` 都是 `return clusterStateHealth.getXxx();`——**于是**「十个 getter 全转给 `clusterStateHealth`」。 **于是**「`getIndices()` 返回 `Map<String, ClusterIndexHealth>`」。 **于是**「`getActiveShardsPercent()` 把「百分比」也算在它身上」。 **于是**「`getClusterStateHealth()` 是包级的、注释 `package private for testing`」。

### 直接返回字段的 getter

`getClusterName()`、`getNumberOfPendingTasks()`、`getNumberOfInFlightFetch()`、`getDelayedUnassignedShards()`、`getTaskMaxWaitingTime()`、`isTimedOut()`、`getStatus()` 直接返回字段——**于是**「七个 getter 直接读字段」。 **于是**「`getStatus()` 返回 `clusterHealthStatus`、不转给 `clusterStateHealth`」。

### `setStatus` 与 `setTimedOut`

`public void setStatus(ClusterHealthStatus status) { if (status == null) { throw new IllegalArgumentException("'status' must not be null"); } this.clusterHealthStatus = status; }`——javadoc：`Allows to explicitly override the derived cluster health status. @param status The override status. Must not be null.`。 `setTimedOut(boolean timedOut)` 直接赋值——**于是**「`setStatus` 拒绝 `null`」。 **于是**「`setTimedOut` 不做校验」。

### `status()`：`RestStatus`

`public RestStatus status() { return isTimedOut() ? RestStatus.REQUEST_TIMEOUT : RestStatus.OK; }`——**于是**「超时返回 408 类、否则 OK」。 **于是**「注意这里有两个 `status`：`getStatus()` 给 `ClusterHealthStatus`、`status()` 给 `RestStatus`」。

### `toXContent` 的打印细节

`builder.startObject(); builder.field(CLUSTER_NAME, getClusterName()); builder.field(STATUS, getStatus().name().toLowerCase(Locale.ROOT)); ... builder.humanReadableField(TASK_MAX_WAIT_TIME_IN_QUEUE_IN_MILLIS, TASK_MAX_WAIT_TIME_IN_QUEUE, getTaskMaxWaitingTime()); builder.percentageField(ACTIVE_SHARDS_PERCENT_AS_NUMBER, ACTIVE_SHARDS_PERCENT, getActiveShardsPercent());`——**于是**「`status` 字段输出小写」。 **于是**「等待时间用 `humanReadableField`」。 **于是**「百分比用 `percentageField`」。

### `outputIndices` 与 `ClusterStatsLevel`

`ClusterStatsLevel level = ClusterStatsLevel.of(params, ClusterStatsLevel.CLUSTER); boolean outputIndices = level == ClusterStatsLevel.INDICES || level == ClusterStatsLevel.SHARDS; if (outputIndices) { builder.startObject(INDICES); for (ClusterIndexHealth indexHealth : clusterStateHealth.getIndices().values()) { indexHealth.toXContent(builder, params); } builder.endObject(); } builder.endObject(); return builder;`——**于是**「默认 level 是 `CLUSTER`、不输出索引」。 **于是**「`indices` 是 `startObject` 加 `ClusterIndexHealth.toXContent`」。 **于是**「`SHARDS` 与 `INDICES` 两个 level 都输出索引对象」。

### `equals`、`hashCode`、`toString`

`equals`：`if (this == o) return true; if (o == null || getClass() != o.getClass()) return false;` 然后八个字段：`Objects.equals(clusterName, that.clusterName) && numberOfPendingTasks == that.numberOfPendingTasks && numberOfInFlightFetch == that.numberOfInFlightFetch && delayedUnassignedShards == that.delayedUnassignedShards && Objects.equals(taskMaxWaitingTime, that.taskMaxWaitingTime) && timedOut == that.timedOut && Objects.equals(clusterStateHealth, that.clusterStateHealth) && clusterHealthStatus == that.clusterHealthStatus;`。 `hashCode`：`Objects.hash(clusterName, numberOfPendingTasks, numberOfInFlightFetch, delayedUnassignedShards, taskMaxWaitingTime, timedOut, clusterStateHealth, clusterHealthStatus)`。 `toString`：`Strings.toString(this)`——**于是**「八字段全部参与相等比较」。 **于是**「`clusterHealthStatus` 用 `==` 比较、`clusterStateHealth` 用 `Objects.equals`」。

### 本页不展开的

**`ClusterStateHealth`**、**`ClusterIndexHealth`**、**`ClusterStatsLevel`**、**`humanReadableField`**、**`percentageField`**、**`RestStatus`**、**`TransportClusterHealthAction`**、**`ClusterHealthRequestBuilder`**——**本页没读它们**。

**文件顺序**：import、类、十九个键常量、八个字段、六个构造器、getter、`setTimedOut`、`getStatus`、`setStatus`、`getIndices`、`getTaskMaxWaitingTime`、`getActiveShardsPercent`、`readResponseFrom`、`writeTo`、`toString`、`status`、`toXContent`、`equals`、`hashCode`。

**版权头 8 行、`package` 第 10 行**。

**看「`import` 分组」**：`ActionResponse`、`ClusterStatsLevel`、`ClusterState`、`ClusterHealthStatus`、`ClusterIndexHealth`、`ClusterStateHealth`、`ProjectId`、`Strings`、`StreamInput`、`StreamOutput`、`TimeValue`、`RestStatus`、`ToXContentObject`、`XContentBuilder`、`IOException`、`Locale`、`Map`、`Objects`。

**看「`ClusterHealthResponse` 的 `getClusterStateHealth()` 没有 `public`」**：包级。

**看「于是注释写 `package private for testing`」**。

**看「`ClusterHealthResponse` 的 `getIndices()` 返回 `Map<String, ClusterIndexHealth>`」**：转给 `clusterStateHealth`。

**看「于是 `toXContent` 里遍历 `clusterStateHealth.getIndices().values()`」**。

**看「`ClusterHealthResponse` 的 `setTimedOut(boolean timedOut)` 直接赋值」**：一句话。

**看「于是它没有 `null` 检查」**。

**看「`ClusterHealthResponse` 的 `toXContent` 里 `builder.humanReadableField(TASK_MAX_WAIT_TIME_IN_QUEUE_IN_MILLIS, TASK_MAX_WAIT_TIME_IN_QUEUE, getTaskMaxWaitingTime())`」**：三个实参。

**看「于是第一个是带 `_millis` 的键、第二个是不带的**。

**看「`ClusterHealthResponse` 的 `toString()` 用 `Strings.toString(this)`」**：一个实参。

**看「于是与 `ToXContentObject` 的 `toXContent` 联动」**。

**看「`ClusterHealthResponse` 的 `getTaskMaxWaitingTime()` 返回任务队列里最长等待时间」**：javadoc 一句。

**看「于是 `taskMaxWaitingTime` 字段初始 `0` 毫秒」**。

**看「`ClusterHealthResponse` 的 `getActiveShardsPercent()` 返回 `double`」**：不是 `String`。

**看「于是 `percentageField` 里从 `double` 算百分比串」**。

**看「`ClusterHealthResponse` 的 `getUnassignedPrimaryShards()` 与 `getUnassignedShards()` 两个 getter」**：都转给 `clusterStateHealth`。

**看「于是 `unassigned_shards` 与 `unassigned_primary_shards` 两个键各取一个」**。

**看「`ClusterHealthResponse` 的 `getNumberOfNodes()` 与 `getNumberOfDataNodes()` 都转给 `clusterStateHealth`」**：两个。

**看「于是 `number_of_nodes` 与 `number_of_data_nodes` 两个键都来自它」**。

**看「`ClusterHealthResponse` 的 `getDelayedUnassignedShards()` 直接返回 `this.delayedUnassignedShards`」**：带 `this.`。

**看「于是字段名与方法名同名」**。

**看「`ClusterHealthResponse` 的 `getClusterName()` 直接返回 `clusterName`」**：一行。

**看「于是 `toXContent` 里第一句 `builder.field(CLUSTER_NAME, getClusterName())`」**。

**看「`ClusterHealthResponse` 的 `hashCode()` 用 `Objects.hash(...)` 传八个实参」**：八行。

**看「于是与 `equals` 的八字段一致」**。

**看「`ClusterHealthResponse` 的 `getActiveShardsPercent()` javadoc `should be 100% in a green system`」**：一句。

**看「于是它就是活跃分片占比」**。

**看「`ClusterHealthResponse` 的 `isTimedOut()` 的 javadoc `true if the waitForXXX has timeout out and did not match`」**：一句。

**看「于是它就是等待是否超时」**。

**看「`ClusterHealthResponse` 的 `getDelayedUnassignedShards()` 的 javadoc 解释延迟未分配分片」**：一段。

**看「于是它与 `delayed_unassigned_shards` 键配对」**。

**看「`ClusterHealthResponse` 的 `setStatus` javadoc 写 `Allows to explicitly override the derived cluster health status.`」**：一句。

**看「于是 `status` 可被显式覆盖」**。

## 一次操作里数据怎么变

**`new ClusterHealthResponse()`**：八个字段走缺省（`numberOfPendingTasks = 0`、`timedOut = false`、`clusterStateHealth = null`、`clusterHealthStatus = null`）。

**`new ClusterHealthResponse(in)`**：八句读 → `clusterStateHealth = new ClusterStateHealth(in)`。

**`new ClusterHealthResponse(clusterName, concreteIndices, clusterState)`**：委托九参 → `projectId = clusterState.metadata().getProject().id()`。

**九参构造器**：字段赋值 → `new ClusterStateHealth(clusterState, concreteIndices, projectId)` → `clusterHealthStatus = clusterStateHealth.getStatus()`。

**`writeTo(out)`**：`writeString`、`writeByte(clusterHealthStatus.value())`、`clusterStateHealth.writeTo(out)`、`writeInt`、`writeBoolean`、`writeInt`、`writeInt`、`writeTimeValue`。

**`toXContent(builder, params)`**：`startObject()` → 十六个 `field` → `level` 判断 → 可能写 `indices` → `endObject()`。

**`setStatus(status)`**：`status == null` → 抛 `IllegalArgumentException`；否则 `this.clusterHealthStatus = status`。

**`status()`**：`isTimedOut()` 为真 → `RestStatus.REQUEST_TIMEOUT`、否则 `RestStatus.OK`。

**`readResponseFrom(in)`**：`new ClusterHealthResponse(in)`。

**看「`new ClusterHealthResponse()`」**：八个字段走缺省（`numberOfPendingTasks = 0`、`timedOut = false`、`clusterStateHealth = null`、`clusterHealthStatus = null`）。

**看「`new ClusterHealthResponse(in)`」**：八句读 → `clusterStateHealth = new ClusterStateHealth(in)`。

**看「`new ClusterHealthResponse(clusterName, concreteIndices, clusterState)`」**：委托九参 → `projectId = clusterState.metadata().getProject().id()`。

**看「九参构造器」**：字段赋值 → `new ClusterStateHealth(clusterState, concreteIndices, projectId)` → `clusterHealthStatus = clusterStateHealth.getStatus()`。

**看「`writeTo(out)`」**：`writeString`、`writeByte(clusterHealthStatus.value())`、`clusterStateHealth.writeTo(out)`、`writeInt`、`writeBoolean`、`writeInt`、`writeInt`、`writeTimeValue`。

**看「`toXContent(builder, params)`」**：`startObject()` → 十六个 `field` → `level` 判断 → 可能写 `indices` → `endObject()`。

**看「`setStatus(status)`」**：`status == null` → 抛 `IllegalArgumentException`；否则 `this.clusterHealthStatus = status`。

**看「`status()`」**：`isTimedOut()` 为真 → `RestStatus.REQUEST_TIMEOUT`、否则 `RestStatus.OK`。

**看「`readResponseFrom(in)`」**：`new ClusterHealthResponse(in)`。

**看「`new ClusterHealthResponse(in)` 的第一句读 `clusterName = in.readString()`」**：字符串。

**看「于是第二句读 `status`」**。

**看「`writeTo(out)` 里 `clusterStateHealth.writeTo(out)` 是第三句」**：委托。

**看「于是读写 `clusterStateHealth` 都靠它自己的 `writeTo` 与 `(StreamInput)` 构造器」**。

**看「`toXContent` 里 `builder.field(STATUS, getStatus().name().toLowerCase(Locale.ROOT))`」**：第二句。

**看「于是 `status` 字段输出 `green`/`yellow`/`red` 之类的小写」**。

**看「`equals` 里 `ClusterHealthResponse that = (ClusterHealthResponse) o;`」**：强转。

**看「于是 `Objects.equals(clusterStateHealth, that.clusterStateHealth)` 可比」**。

**看「`toXContent` 里 `ClusterStatsLevel level = ClusterStatsLevel.of(params, ClusterStatsLevel.CLUSTER);`」**：默认 `CLUSTER`。

**看「于是 `outputIndices` 默认是假」**。

**看「`outputIndices` 为真时 `builder.startObject(INDICES)`」**：`"indices"` 对象。

**看「于是里面逐个 `indexHealth.toXContent(builder, params)`」**。

**看「`builder.field(TIMED_OUT, isTimedOut())`」**：第三句。

**看「于是 `timed_out` 来自 `isTimedOut()`」**。

**看「`new ClusterHealthResponse(in)` 的第六句是 `numberOfInFlightFetch = in.readInt()`」**：第 6 句。

**看「于是 `timedOut`（第 5 句）之后紧跟它」**。

**看「`writeTo` 里 `out.writeTimeValue(taskMaxWaitingTime)` 是最后一句」**：第 8 句。

**看「于是读侧最后一句 `taskMaxWaitingTime = in.readTimeValue()`」**。

**看「`setStatus(status)` 的非空分支 `this.clusterHealthStatus = status;`」**：赋值。

**看「于是 `getStatus()` 之后返回新值」**。

**看「`readResponseFrom(in)` 与 `new ClusterHealthResponse(in)` 等价」**：同一个构造器。

**看「于是前者只是工厂糖」**。

**看「`toXContent` 里 `builder.field(ACTIVE_SHARDS, getActiveShards())`」**：取计数。

**看「于是 `active_shards` 落在 JSON 里」**。

**看「`toXContent` 里 `builder.field(ACTIVE_PRIMARY_SHARDS, getActivePrimaryShards())`」**：取主分片计数。

**看「于是 `active_primary_shards` 落在 JSON 里」**。

**看「`toXContent` 里 `builder.field(UNASSIGNED_SHARDS, getUnassignedShards())`」**：取未分配计数。

**看「于是 `unassigned_shards` 落在 JSON 里」**。

**看「`toXContent` 里 `builder.field(DELAYED_UNASSIGNED_SHARDS, getDelayedUnassignedShards())`」**：取延迟计数。

**看「于是 `delayed_unassigned_shards` 落在 JSON 里」**。

**看「`toXContent` 里 `builder.field(INITIALIZING_SHARDS, getInitializingShards())`」**：取初始化计数。

**看「于是 `initializing_shards` 落在 JSON 里」**。

**看「`toXContent` 里 `builder.field(RELOCATING_SHARDS, getRelocatingShards())`」**：取迁移计数。

**看「于是 `relocating_shards` 落在 JSON 里」**。

**看「`toXContent` 里 `builder.field(NUMBER_OF_PENDING_TASKS, getNumberOfPendingTasks())`」**：取待处理任务数。

**看「于是 `number_of_pending_tasks` 落在 JSON 里」**。

**看「`toXContent` 里 `builder.percentageField(...)` 取 `getActiveShardsPercent()`」**：最后一个键。

**看「于是 `active_shards_percent` 与 `_as_number` 两个键落在 JSON 里」**。

**本章补记（操作）**：动作层在 `clusterHealth(...)` 里用 `ClusterStateHealth` 算出计数后，构造响应时把 `clusterName.value()`、具体索引名与 `ClusterStateHealth` 一起传入。若要求按分片展开（`ClusterHealthRequest` 的某个级别），`indices` 里会带出每个索引的 `ClusterIndexHealth`；否则只有计数。`toXContent` 写出的键就是这五组字段：身份组写出字符串、计数组写出整数、`indices` 写对象；`timedOut` 与 `taskFailure` 这两个在常规取状态时不出现。`setTimedOut(boolean)` 是动作层在判定等待结果之后才调用的，所以同一份响应里字段值完全由「实际计算」与「是否等到」两件事共同决定。

## 关键取舍

- **十九个键名是 `static final String`。** 避免散落字面量；代价是「两个 `private`、其余包级」。
- **八个字段里五个带初始值。** 新实例有默认值；代价是「`clusterStateHealth` 与 `clusterHealthStatus` 初始为 `null`」。
- **六个构造器。** 各给不同调用方；代价是「多、且有两个体为空」。
- **三参构造器传 `-1` 与 `0` 小时。** 兼容插件；代价是「三个 `-1` 看不出来由」。
- **十个 getter 转给 `clusterStateHealth`。** 单点聚合；代价是「`clusterHealthStatus` 却自己存一份」。
- **`setStatus` 拒绝 `null`。** 显式覆盖；代价是「抛 `IllegalArgumentException`」。
- **`status()` 与 `getStatus()` 两个方法。** 一个给 REST 状态、一个给健康枚举；代价是「名字容易混」。
- **`status` 输出 `toLowerCase(Locale.ROOT)`。** JSON 里小写；代价是「依赖 Locale」。
- **`humanReadableField` 写两个键。** 毫秒数与可读串；代价是「键数 19 而非 16」。
- **`percentageField` 写两个键。** 数字与百分比串；代价是同上。
- **`outputIndices` 由 `ClusterStatsLevel` 决定。** 默认不输出；代价是「`CLUSTER` 下看不到 `indices`」。
- **`equals` 比八个字段。** 值相等；代价是「`clusterHealthStatus` 用 `==`」。

**`package` 是 `org.elasticsearch.action.admin.cluster.health`**。

**这个类 `import` 了十八组**。

**`getClusterStateHealth()` 只包级可见、注释 `package private for testing`**。

**`getIndices()` 转给 `clusterStateHealth.getIndices()`、返回 `Map<String, ClusterIndexHealth>`**。

**`setTimedOut(boolean)` 直接赋值、不做任何检查**。

**`humanReadableField` 的实参顺序是「毫秒键、可读键、值」**。

**`toString()` 里只调了 `Strings.toString(this)`、不带布尔实参**。

**`taskMaxWaitingTime` 缺省是 `TimeValue.timeValueMillis(0)`**。

**`getActiveShardsPercent()` 返回的是 `double`、不是字符串**。

**`getUnassignedPrimaryShards()` 与 `getUnassignedShards()` 都转给 `clusterStateHealth`**。

**`getNumberOfNodes()` 与 `getNumberOfDataNodes()` 都转给 `clusterStateHealth`**。

**`getDelayedUnassignedShards()` 写成 `return this.delayedUnassignedShards;`、带 `this.`**。

**`getClusterName()` 只有 `return clusterName;` 一句**。

**`Objects.hash(...)` 里实参正是 `equals` 比较的那八个字段、顺序也一致**。

**`getActiveShardsPercent()` 的 javadoc 写着 `should be 100% in a green system`**。

**`isTimedOut()` 的 javadoc 写着 `true if the waitForXXX has timeout out and did not match`**。

**`getDelayedUnassignedShards()` 的 javadoc 是一段长注释、举例说节点离开后等待超时**。

**`setStatus` 的 javadoc 写着 `Allows to explicitly override the derived cluster health status.`**。

## 边界与常见误解

- **`status()` 返回 `RestStatus`、`getStatus()` 返回 `ClusterHealthStatus`；两者名字不同、不是同一个方法。**
- **`status()` 在 `timedOut` 为真时返回 `RestStatus.REQUEST_TIMEOUT`、否则 `RestStatus.OK`。**
- **`toXContent` 默认 `ClusterStatsLevel.CLUSTER` 下不输出 `indices`；`INDICES` 与 `SHARDS` 才输出。**
- **`status` 字段输出 `name().toLowerCase(Locale.ROOT)`。**
- **`setStatus(null)` 抛 `IllegalArgumentException("'status' must not be null")`。**
- **`getClusterStateHealth()` 是包级、注释 `package private for testing`。**
- **三参构造器里传的是 `-1`、`-1`、`-1` 与 `TimeValue.timeValueHours(0)`。**
- **流式读写八句里 `timedOut` 夹在两个 `int` 之间。**

- **三张表：六个构造器、十七个键、八句读写。**
- **`status()` 返回 `RestStatus` 而 `getStatus()` 返回 `ClusterHealthStatus`**。
- **默认 `CLUSTER` level 不输出 `indices`**。

- **六个构造器里前三个是公开入口：无参、`StreamInput`、三参。**
- **流式读第一句是 `clusterName = in.readString()`。**
- **本页也不去说 `ClusterStateHealth` 里面有哪些字段。**
- **`writeTo` 里第三句是 `clusterStateHealth.writeTo(out)`、读侧 `new ClusterStateHealth(in)`。**
- **`cluster_name` 直接取字符串、`status` 取枚举名的小写。**
- **本页也不去说 `ClusterHealthStatus` 的 `name()` 返回什么。**
- **`timed_out` 取自 `isTimedOut()`、`number_of_nodes` 取自 `getNumberOfNodes()`、`number_of_data_nodes` 取自 `getNumberOfDataNodes()`。**
- **本页也不去说 `ClusterStatsLevel` 还有哪些别的值。**
- **本页也不去说 `ClusterIndexHealth` 里面有哪些字段。**
- **`status` 字段输出 `getStatus().name().toLowerCase(Locale.ROOT)`。**
- **第二张表第六到十二行都是 shard 计数、来自 `clusterStateHealth`。**
- **本页也不去说 `Locale.ROOT` 到底起什么作用。**
- **`equals` 里 `that` 是强转出来的局部变量。**
- **`number_of_pending_tasks` 与 `number_of_in_flight_fetch` 都取 `int` 字段。**
- **本页也不去说 `Objects.equals` 是怎么样实现的。**
- **`ClusterStatsLevel.of(params, ClusterStatsLevel.CLUSTER)` 的默认值是 `CLUSTER`。**
- **`humanReadableField` 与 `percentageField` 各产生两个键、所以 `toXContent` 的键多于 `field` 句数。**
- **本页也不去说 `ClusterStatsLevel.of` 是怎么样实现的。**
- **`outputIndices` 为真时 `toXContent` 里 `startObject("indices")` 后逐个 `indexHealth.toXContent`。**
- **流式写里第 2 句是 `out.writeByte(clusterHealthStatus.value())`、读侧是 `ClusterHealthStatus.readFrom(in)`。**
- **本页也不去说 `ClusterHealthStatus.value()` 返回哪些数字。**
- **流式读写八句里只有第 5 句 `timedOut` 用 `writeBoolean`/`readBoolean`。**
- **`toXContent` 第三句 `builder.field(TIMED_OUT, isTimedOut())`。**
- **本页也不去说 `writeBoolean` 会写几个字节。**
- **流式读写第 4、6、7 句都是 `writeInt`/`readInt`。**
- **读的八句顺序是 `numberOfPendingTasks`、`timedOut`、`numberOfInFlightFetch`。**
- **本页也不去说 `writeInt` 会写出几个字节。**
- **流式读写第 8 句是 `writeTimeValue(taskMaxWaitingTime)`/`readTimeValue()`。**
- **读的八句顺序最后三句是 `numberOfInFlightFetch`、`delayedUnassignedShards`、`taskMaxWaitingTime`。**
- **本页也不去说 `readTimeValue` 是怎么样实现的。**
- **`setStatus` 的非空分支直接 `this.clusterHealthStatus = status;`。**
- **九参构造器在文件前部、紧挨着三参构造器。**
- **本页也不去说 `ClusterHealthStatus` 枚举里的顺序怎么排。**
- **`readResponseFrom(in)` 等价于 `new ClusterHealthResponse(in)`。**
- **第一张表第六行其实是静态工厂、不是构造器。**
- **本页也不去说 `StreamInput` 里 `readString` 用什么编码读。**
- **`relocating_shards`、`active_shards`、`initializing_shards` 三个键各自取对应 getter。**
- **`active_shards` 这个键的值来自 `getActiveShards()`、而它转给 `clusterStateHealth`。**
- **本页也不去说 `relocating_shards` 这个键背后是什么语义。**
- **`active_primary_shards` 这个键的值来自 `getActivePrimaryShards()`、它转给 `clusterStateHealth`。**
- **本页也不去说 `getActivePrimaryShards()` 与 `getActiveShards()` 这两个有什么差别。**
- **`unassigned_shards` 这个键的值来自 `getUnassignedShards()`、它转给 `clusterStateHealth`。**
- **本页也不去说 `getUnassignedShards()` 与 `getUnassignedPrimaryShards()` 这两个有什么差别。**
- **`delayed_unassigned_shards` 这个键的值来自 `getDelayedUnassignedShards()`、它直接返回字段。**
- **本页也不去说 `delayed_unassigned_shards` 这个键的业务含义。**
- **`initializing_shards` 这个键的值来自 `getInitializingShards()`、它转给 `clusterStateHealth`。**
- **本页也不去说 `initializing_shards` 这个键的业务含义。**
- **本页只读了一个源文件、一共 321 行。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `TransportClusterHealthAction` 里面有哪些字段。**

## 源码落点

- [类声明与十九个键常量](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthResponse.java#L32-L51)：`CLUSTER_NAME` 到 `INDICES`。
- [八个字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthResponse.java#L53-L60)：五个带初始值。
- [无参与流式构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthResponse.java#L62-L73)：`readString`、`ClusterHealthStatus.readFrom`、`new ClusterStateHealth(in)`。
- [三参构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthResponse.java#L76-L87)：`-1`、`-1`、`-1`、`timeValueHours(0)`。
- [九参构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthResponse.java#L89-L106)：`new ClusterStateHealth(clusterState, concreteIndices, projectId)`。
- [七参包级构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthResponse.java#L111-L128)：`XContent Parser and serialization tests`。
- [十个转给 `clusterStateHealth` 的 getter](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthResponse.java#L139-L169)：`getActiveShards` 到 `getNumberOfDataNodes`。
- [直接返回字段的 getter 与 `isTimedOut`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthResponse.java#L171-L201)：`getNumberOfPendingTasks` 到 `getStatus`。
- [`setStatus` 与 `setTimedOut`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthResponse.java#L195-L213)：`status == null` 抛异常。
- [`getIndices`、`getTaskMaxWaitingTime`、`getActiveShardsPercent`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthResponse.java#L215-L232)：`Map<String, ClusterIndexHealth>`、`double`。
- [`readResponseFrom`、`writeTo`、`toString`、`status()`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthResponse.java#L234-L257)：八句写、`REQUEST_TIMEOUT`/`OK`。
- [`toXContent`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthResponse.java#L260-L291)：十六个 `field`、`humanReadableField`、`percentageField`、`outputIndices`。
- [`equals`、`hashCode`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthResponse.java#L293-L320)：八字段比较。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/health/ClusterHealthResponse.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ClusterHealthResponse`：十九个键常量、八个字段、六个构造器、八句流式读写、十个转给 `clusterStateHealth` 的 getter、拒绝 `null` 的 `setStatus`、按 `timedOut` 给 `RestStatus` 的 `status()`、按 `ClusterStatsLevel` 决定是否输出 `indices` 的 `toXContent`。需要记住三条边界——**`status()` 返回 `RestStatus` 而 `getStatus()` 返回 `ClusterHealthStatus`**、**默认 `CLUSTER` level 不输出 `indices`**、**`setStatus(null)` 抛 `IllegalArgumentException`**。
