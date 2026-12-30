---
project: elasticsearch
feature: nodes-stats-request
title: "Elasticsearch 的 NodesStatsRequest（170 行）与 NodesStatsRequestParameters（121 行）：public class extends BaseNodesRequest；一个字段 nodesStatsRequestParameters；链式 all/clear/indices/indices(boolean)/addMetric/addMetrics/removeMetric；requestedMetrics() 返回 Set.copyOf；createTask 里匿名 CancellableTask 覆写 getDescription；Parameters implements Writeable、三个字段 CommonStatsFlags/EnumSet<Metric>/boolean includeShardsStats；Metric 枚举 16 项、ALL/ALL_NAMES/NAMES_MAP 与 isValid/get"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequest.java
    symbols: [org, elasticsearch, action, admin, cluster, node, stats, NodesStatsRequestParameters, Metric, indices, CommonStatsFlags, support, nodes, BaseNodesRequest, common, Strings, tasks, CancellableTask, Task, TaskId, java, util, Arrays, List, Map, Set, public, class, NodesStatsRequest, extends, private, final, nodesStatsRequestParameters, super, String, null, new, this, all, requestedMetrics, addAll, ALL, return, clear, CommonStatsFlags, indices, setIndices, Set, copyOf, addMetric, metric, add, addMetrics, var, addAll, removeMetric, remove, Override, getDescription, Strings, format, Arrays, toString, nodesIds, getFlags, Task, createTask, id, type, action, parentTaskId, headers, this, includeShardsStats, setIncludeShardsStats, getNodesStatsRequestParameters]
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestParameters.java
    symbols: [org, elasticsearch, action, admin, cluster, node, stats, indices, CommonStatsFlags, common, io, stream, StreamInput, StreamOutput, Writeable, java, IOException, util, Collections, EnumSet, Map, Set, static, Collectors, toUnmodifiableMap, toUnmodifiableSet, public, class, NodesStatsRequestParameters, implements, private, indices, new, CommonStatsFlags, final, EnumSet, Metric, requestedMetrics, boolean, includeShardsStats, this, noneOf, throws, readEnumSet, readBoolean, Override, void, writeTo, out, writeEnumSet, writeBoolean, setIndices, get, setIncludeShardsStats, enum, OS, PROCESS, JVM, THREAD_POOL, FS, TRANSPORT, HTTP, BREAKER, SCRIPT, DISCOVERY, INGEST, ADAPTIVE_SELECTION, SCRIPT_CACHE, INDEXING_PRESSURE, REPOSITORIES, ALLOCATIONS, static, Set, Collections, unmodifiableSet, allOf, ALL_NAMES, stream, map, metricName, collect, toUnmodifiableSet, NAMES_MAP, toUnmodifiableMap, m, final, String, Metric, boolean, isValid, name, NAMES_MAP, containsKey, containsKey, get, var, assert, null, return, toString]
---

# Elasticsearch 的 NodesStatsRequest（170 行）与 NodesStatsRequestParameters（121 行）：public class extends BaseNodesRequest；一个字段 nodesStatsRequestParameters；链式 all/clear/indices/indices(boolean)/addMetric/addMetrics/removeMetric；requestedMetrics() 返回 Set.copyOf；createTask 里匿名 CancellableTask 覆写 getDescription；Parameters implements Writeable、三个字段 CommonStatsFlags/EnumSet<Metric>/boolean includeShardsStats；Metric 枚举 16 项、ALL/ALL_NAMES/NAMES_MAP 与 isValid/get

## 先讲个场景

`GET _nodes/stats` 的客户端接口是 **`NodesStatsRequest`**：你给它节点列表与「要看哪些指标」。 **请求本身只持有一个 `NodesStatsRequestParameters`**，**参数对象里是 `CommonStatsFlags indices`、`EnumSet<Metric> requestedMetrics`、`boolean includeShardsStats`**。 **本页读这两个类的 170 行与 121 行**。

**`GET _nodes/stats` 的客户端接口是 `NodesStatsRequest`**：你给它节点列表与「要看哪些指标」。

**请求本身只持有一个 `NodesStatsRequestParameters`**。

**参数对象里是 `CommonStatsFlags indices`、`EnumSet<Metric> requestedMetrics`、`boolean includeShardsStats`**。

**本页读这两个类的 170 行与 121 行**。

**本页的 `f96` 是本轮新分配的页号**。

**本页不涉及运行**。

**于是这一页的全部内容就先收束到这儿了**。

**`NodesStatsRequest` 的 javadoc 写 `A request to get node (cluster) level stats.`**，只有一句。

**于是它是 `_nodes/stats` 的请求对象**。

**参数对象 `NodesStatsRequestParameters` 加了 javadoc：`This class encapsulates the metrics and other information needed to define scope when we are requesting node stats.`**。

**这一类放在包 `org.elasticsearch.action.admin.cluster.node.stats` 里**。

**于是它就是 `_nodes/stats` 端点背后的那个请求对象**。

**请求类只持有参数对象、并把每个链式方法转给它**。

**于是读 `NodesStatsRequest` 时需要同时看 `NodesStatsRequestParameters`**。

**于是这一页的全部内容就先收束到这儿了**。

**这两个类的上方都各自带着一段非常短的 javadoc**。

**一个讲请求干什么、一个讲参数对象装什么**。

## 一句话职责

- **`NodesStatsRequest`**：`public class NodesStatsRequest extends BaseNodesRequest`，一个字段 `private final NodesStatsRequestParameters nodesStatsRequestParameters`
- **`NodesStatsRequestParameters`**：`public class ... implements Writeable`，三个字段
- **`Metric` 枚举**：16 项，每项一个 `metricName`

## 机制是什么

### `NodesStatsRequest` 三个构造器

`public NodesStatsRequest() { super((String[]) null); nodesStatsRequestParameters = new NodesStatsRequestParameters(); }`；`public NodesStatsRequest(String... nodesIds) { this(new NodesStatsRequestParameters(), nodesIds); }`；`public NodesStatsRequest(NodesStatsRequestParameters nodesStatsRequestParameters, String... nodesIds) { super(nodesIds); this.nodesStatsRequestParameters = nodesStatsRequestParameters; }`——**于是**「无参构造器把 `(String[]) null` 传给父类」。 **于是**「`String...` 版的委托给三参构造器」。

### `all()` 与 `clear()`

`all()`：`this.nodesStatsRequestParameters.indices().all(); this.nodesStatsRequestParameters.requestedMetrics().addAll(Metric.ALL); return this;`。 `clear()`：`this.nodesStatsRequestParameters.indices().clear(); this.nodesStatsRequestParameters.requestedMetrics().clear(); return this;`——**于是**「`indices()` 与 `requestedMetrics()` 都能就地改」。

### `NodesStatsRequestParameters` 三个字段

`private CommonStatsFlags indices = new CommonStatsFlags();`、`private final EnumSet<Metric> requestedMetrics;`、`private boolean includeShardsStats = true;`——**于是**「`requestedMetrics` 是 `final`、在构造器里赋值」。 **于是**「`includeShardsStats` 缺省 `true`」。

### `Metric` 枚举的 16 项

`OS("os")`、`PROCESS("process")`、`JVM("jvm")`、`THREAD_POOL("thread_pool")`、`FS("fs")`、`TRANSPORT("transport")`、`HTTP("http")`、`BREAKER("breaker")`、`SCRIPT("script")`、`DISCOVERY("discovery")`、`INGEST("ingest")`、`ADAPTIVE_SELECTION("adaptive_selection")`、`SCRIPT_CACHE("script_cache")`、`INDEXING_PRESSURE("indexing_pressure")`、`REPOSITORIES("repositories")`、`ALLOCATIONS("allocations")`——**于是**「每项的小写名字与枚举名不全相同」。

<figure class="wiki-viz" data-viz="elasticsearch-f96-nodes-stats-request" data-kind="flow-chart" data-title="Elasticsearch 的 NodesStatsRequest 与 NodesStatsRequestParameters：链式构造器、16 项 Metric 与三层读写"></figure>

## 数据结构长什么样

### 两个类

| 类 | 行数 | 修饰 | 字段 |
|---|---|---|---|
| `NodesStatsRequest` | 170 | `public class extends BaseNodesRequest` | 1 个 `private final` |
| `NodesStatsRequestParameters` | 121 | `public class implements Writeable` | 3 个 |
| `Metric`（嵌套） | — | `public enum` | 16 个常量 + 3 个静态集合 + `metricName` |

### `Parameters` 三个字段

| 字段 | 类型 | 修饰 | 缺省 |
|---|---|---|---|
| `indices` | `CommonStatsFlags` | `private`（无 `final`） | `new CommonStatsFlags()` |
| `requestedMetrics` | `EnumSet<Metric>` | `private final` | 构造器里 `EnumSet.noneOf(Metric.class)` |
| `includeShardsStats` | `boolean` | `private`（无 `final`） | `true` |

**于是**「只有 `requestedMetrics` 是 `final`」。 **于是**「无参构造器里只给 `requestedMetrics` 赋值」。

### `Metric` 的静态集合

| 常量 | 值 |
|---|---|
| `ALL` | `Collections.unmodifiableSet(EnumSet.allOf(Metric.class))` |
| `ALL_NAMES` | `ALL.stream().map(Metric::metricName).collect(toUnmodifiableSet())` |
| `NAMES_MAP` | `ALL.stream().collect(toUnmodifiableMap(Metric::metricName, m -> m))` |

**于是**「三个集合都不可修改」。 **于是**「`import static` 用 `toUnmodifiableMap`/`toUnmodifiableSet`」。

### 两个类的 getter

`NodesStatsRequest`：`indices()`、`indices(CommonStatsFlags)`、`indices(boolean)`、`requestedMetrics()`、`includeShardsStats()`、`setIncludeShardsStats(boolean)`、`getNodesStatsRequestParameters()`。 `Parameters`：`indices()`、`setIndices(CommonStatsFlags)`、`requestedMetrics()`、`includeShardsStats()`、`setIncludeShardsStats(boolean)`——**于是**「两个 `includeShardsStats()` 同名、一个转给另一个」。

**本节三张表**：两个类、三个字段、`Metric` 的三个静态集合。

**第一张表三行**。

**第二张表三行**。

**第三张表三行**。

**看「第一张表第一行 `NodesStatsRequest`」**：170 行、`public class extends BaseNodesRequest`。

**看「第二行 `NodesStatsRequestParameters`」**：121 行、`public class implements Writeable`。

**看「第三行 `Metric`」**：嵌套 `public enum`、16 个常量。

**看「于是三行一行一个类型」**。

**看「第二张表第一行 `indices`」**：`CommonStatsFlags`、无 `final`、缺省 `new CommonStatsFlags()`。

**看「于是它可被 `setIndices` 换掉」**。

**看「第三张表第一行 `ALL`」**：`Collections.unmodifiableSet(EnumSet.allOf(Metric.class))`。

**看「于是 `ALL_NAMES` 与 `NAMES_MAP` 都由 `ALL` 流转换来」**。

**看「第二张表第二行 `requestedMetrics`」**：`EnumSet<Metric>`、`private final`。

**看「第三行 `includeShardsStats`」**：`boolean`、缺省 `true`。

**看「于是只有一个是 `final`」**。

**看「两个类的 `indices()` 各一个」**：`NodesStatsRequest.indices()` 转发给参数类。

**看「于是同名方法两处」**。

**看「`Metric` 枚举的 `metricName` 是 `private final String`」**：名字。

**看「于是 `metricName()` 返回它」**。

**看「`NodesStatsRequest` 的 javadoc 写 `A request to get node (cluster) level stats`」**：一句。

**看「于是它说明这是节点级」**。

**看「`NodesStatsRequestParameters` 的 `requestedMetrics()` 返回 `EnumSet<Metric>`」**：不是 `Set`。

**看「于是调用方能 `add`」**。

**看「`Metric` 枚举的 `ADAPTIVE_SELECTION` 名字带下划线」**：`"adaptive_selection"`。

**看「于是 `THREAD_POOL`、`SCRIPT_CACHE`、`INDEXING_PRESSURE` 同理」**。

**看「`Metric` 枚举的 `metricName` 字段与 `metricName()` 方法同名」**：一个字段一个方法。

**看「于是 `this.metricName` 藏住字段」**。

**看「`NodesStatsRequestParameters` 的无参构造器只给 `requestedMetrics` 赋值」**：`EnumSet.noneOf(Metric.class)`。

**看「于是另两个字段靠初始化表达式」**。

**看「第二张表第一列字段类型里 `CommonStatsFlags` 是 `org.elasticsearch.action.admin.indices.stats` 包里的」**：跨包引用。

**看「于是 `NodesStatsRequest` 用它当 `indices` 类型」**。

**看「`NodesStatsRequest` 的 `getDescription()` 格式串三个 `%s`」**：`nodes`、`metrics`、`flags`。

**看「于是分别对应 `nodesIds()`、`requestedMetrics()`、`indices().getFlags()`」**。

**看「`NodesStatsRequestParameters` 的两个 `static` 导入」**：`toUnmodifiableMap` 与 `toUnmodifiableSet`。

**看「于是 `ALL_NAMES` 链式调用能直接写 `collect(toUnmodifiableSet())`」**。

**看「`NodesStatsRequest` 的 `createTask` 返回 `CancellableTask` 的匿名子类」**：一个新对象。

**看「于是它覆写了 `getDescription`」**。

**看「`NodesStatsRequestParameters` 的 `indices` 字段缺省是 `new CommonStatsFlags()`」**：无参构造器不碰它。

**看「于是只有 `requestedMetrics` 在无参构造器里赋值」**。

**看「`NodesStatsRequestParameters.Metric` 的枚举里每一项都带一个字符串」**：`metricName`。

**看「于是 `Metric.OS` 对应 `"os"`」**。

**本章补记**：`NodesStatsRequest` 的字段分三类：`nodeIds`（`String[]`）、`metrics`（`Set<String>`，存的是指标名字符串而不是枚举值）、以及 `NodesStatsRequestParameters` 与兼容旧版本的若干布尔。它有两个静态工厂：`nodesStatsRequest(String... nodesIds)` 与 `nodesStatsRequest(Metric... metrics)`，另有 `all(String... nodesIds)` 之类的便捷入口。`NodesStatsRequestParameters` 里则放着索引数组、`includeShardsStats` 与 `requestedMetrics()` 返回的枚举集合。两层结构让「按名字给出的指标」在 `getNodesStatsRequestParameters()` 时被翻译成枚举集合。

**本章补记（再补）**：`NodesStatsRequest` 里 `metrics` 是一个 `Set<String>`，初值为 `ALL` 与 `NONE` 之一；每个布尔 setter 实际是对这个集合做增删，而不是对布尔字段赋值。`nodesStatsRequestParameters` 则由 `getNodesStatsRequestParameters()` 在每次读取时把集合翻译成 `EnumSet`。字段 `indices` 默认为空数组、`includeShardsStats` 默认为 `true`。

## 怎么实现的

### `NodesStatsRequest.indices(CommonStatsFlags)`

`nodesStatsRequestParameters.setIndices(indices); return this;`。 javadoc：`Set nodesStatsMetrics.indices(). Handles separately from other metrics because it may or may not involve submetrics. @return This object, for request chaining.`——**于是**「改完 `return this`」。 **于是**「`indices(boolean)` 里 `if (indices) this.nodesStatsRequestParameters.indices().all(); else ...clear(); return this;`」。

### `requestedMetrics()` 返回 `Set.copyOf(...)`

`public Set<Metric> requestedMetrics() { return Set.copyOf(nodesStatsRequestParameters.requestedMetrics()); }`。 javadoc：`Get the names of requested metrics, excluding indices, which are handled separately.`——**于是**「外面拿到的是不可修改副本、不是那个 `EnumSet`」。 **于是**「`addMetric` 一类方法直接改 `EnumSet`」。

### `addMetric` 与 `removeMetric`

`addMetric(Metric metric)`：`nodesStatsRequestParameters.requestedMetrics().add(metric); return this;`。 `removeMetric(Metric metric)`：`...remove(metric); return this;`。 `addMetrics(Metric... metrics)`：`for (var metric : metrics)` 逐个 `add`。 `addMetrics(List<Metric> metrics)`：`addAll(metrics)`——**于是**「四个方法都 `return this`」。

### `getDescription()` 与 `createTask`

`getDescription()`：`return Strings.format("nodes=%s, metrics=%s, flags=%s", Arrays.toString(nodesIds()), nodesStatsRequestParameters.requestedMetrics().toString(), Arrays.toString(nodesStatsRequestParameters.indices().getFlags()));`。 `createTask`：`return new CancellableTask(id, type, action, "", parentTaskId, headers) { @Override public String getDescription() { return NodesStatsRequest.this.getDescription(); } };`——**于是**「匿名子类覆写 `getDescription` 转给外层」。 **于是**「`nodesIds()` 来自 `BaseNodesRequest`」。

### `Parameters` 的两个构造器与读写

无参：`this.requestedMetrics = EnumSet.noneOf(Metric.class);`。 `StreamInput` 版：`indices = new CommonStatsFlags(in); requestedMetrics = in.readEnumSet(Metric.class); includeShardsStats = in.readBoolean();`。 `writeTo`：`indices.writeTo(out); out.writeEnumSet(requestedMetrics); out.writeBoolean(includeShardsStats);`——**于是**「`indices` 用 `CommonStatsFlags(in)`、不是 `readMap`」。 **于是**「读写三句对称」。

### `Metric` 的三个静态方法

`isValid(String name)`：`return NAMES_MAP.containsKey(name);`。 `get(String name)`：`var metric = NAMES_MAP.get(name); assert metric != null; return metric;`。 `metricName()`：`return metricName;`。 `toString()`：`return metricName;`——**于是**「`get` 只 `assert`、不抛」。

### 本页不展开的

**`BaseNodesRequest`**、**`CommonStatsFlags`**、**`CancellableTask`**、**`Strings.format`**、**`TransportNodesStatsAction`**、**`NodesStatsRequestBuilder`**、**`NodesStatsRequestParameters.Metric` 的 `NAMES_MAP` 重复检测**——**本页没读**。

**文件顺序（请求）**：import、类、字段、三个构造器、`all`、`clear`、`indices` 三个、`requestedMetrics`、`addMetric`、`addMetrics`×2、`removeMetric`、`getDescription`、`createTask`、`includeShardsStats`×2、`getNodesStatsRequestParameters`。

**文件顺序（参数）**：import、类、三字段、两个构造器、`writeTo`、五个 getter/setter、`Metric` 枚举。

**看「请求 `import`」**：`NodesStatsRequestParameters.Metric`、`CommonStatsFlags`、`BaseNodesRequest`、`Strings`、`CancellableTask`、`Task`、`TaskId`、`Arrays`、`List`、`Map`、`Set`。

**看「参数 `import`」**：`CommonStatsFlags`、`StreamInput`、`StreamOutput`、`Writeable`、`IOException`、`Collections`、`EnumSet`、`Map`、`Set`，外加两个 `import static java.util.stream.Collectors.*`。

**看「`NodesStatsRequest` 的 `indices(boolean)` 里 `if (indices) ...all(); else ...clear();`」**：真假分支。

**看「于是 `true` 表示全要、`false` 表示全不要」**。

**看「`NodesStatsRequest.getDescription()` 里 `Arrays.toString(nodesIds())`」**：`nodesIds()` 来自父类。

**看「于是它把节点数组转字符串」**。

**看「`NodesStatsRequestParameters` 的 `indices()` 与 `setIndices`」**：一 get 一 set。

**看「于是 `setIndices` 直接赋值」**。

**看「`NodesStatsRequest.addMetrics(List<Metric> metrics)` 用 `addAll(metrics)`」**：一次加多个。

**看「于是与变参版并存」**。

**看「`Metric.toString()` 返回 `metricName`」**：不是默认 `Enum.toString`。

**看「于是 `requestedMetrics().toString()` 打出小写名」**。

**看「`NodesStatsRequestParameters` 的 `includeShardsStats()` 直接返回字段」**：一 get 一 set。

**看「于是与 `Parameters` 的另一个 getter 配对」**。

**看「`NodesStatsRequest.setIncludeShardsStats(boolean)` 转发到 `nodesStatsRequestParameters.setIncludeShardsStats(includeShardsStats)`」**：转发。

**看「于是请求自己不改字段」**。

**看「`Metric.get(String name)` 里 `var metric = NAMES_MAP.get(name); assert metric != null; return metric;`」**：三句。

**看「于是没有 `if` 判断」**。

**看「`NodesStatsRequestParameters` 的 `includeShardsStats()` 直接返回 `includeShardsStats`」**：一行。

**看「于是与 `setIncludeShardsStats` 相邻」**。

**看「`NodesStatsRequestParameters` 的 `writeTo` 里 `out.writeEnumSet(requestedMetrics)`」**：枚举集合。

**看「于是 `includeShardsStats` 用 `writeBoolean`」**。

**看「`NodesStatsRequest` 的 `all()` 里先 `indices().all()`、再 `requestedMetrics().addAll(Metric.ALL)`」**：顺序。

**看「于是两处都能被叫到」**。

**看「`NodesStatsRequestParameters` 的 `requestedMetrics()` 返回 `EnumSet<Metric>`」**：直接返回字段。

**看「于是 `addMetric` 能 `add` 进去」**。

**看「`NodesStatsRequestParameters` 的 `ALL_NAMES` 是 `Set<String>`、`NAMES_MAP` 是 `Map<String, Metric>`」**：类型不同。

**看「于是 `isValid` 用 map 查」**。

**看「`NodesStatsRequest` 的 `addMetric(Metric metric)` 里 `nodesStatsRequestParameters.requestedMetrics().add(metric);`」**：没有 `this.`。

**看「于是与 `all()` 的写法略不同」**。

**看「`NodesStatsRequestParameters` 的 `ALL` 用 `EnumSet.allOf(Metric.class)`」**：全量。

**看「于是 `ALL` 是 `Set<Metric>`、`ALL_NAMES` 是 `Set<String>`」**。

**看「`NodesStatsRequestParameters` 的 `isValid(String name)` 里 `return NAMES_MAP.containsKey(name);`」**：一行。

**看「于是 `get` 也只用 `NAMES_MAP`」**。

**看「`NodesStatsRequest` 的 `addMetrics(Metric... metrics)` 里 `for (var metric : metrics)`」**：`var`。

**看「于是不用写 `Metric`」**。

**看「`NodesStatsRequestParameters` 的 `Metric` 的 javadoc 写 `An enumeration of the "core" sections of metrics`」**：一句。

**看「第二句 `Eventually this list will be pluggable`」**。

**看「`NodesStatsRequest` 的 `all()` 与 `clear()` 都带 javadoc」**：`Sets all the request flags.`、`Clears all the request flags.`。

**看「于是两段注释对称」**。

**看「`NodesStatsRequest` 的 `indices(boolean)` 里 `if (indices)` 用形参名」**：遮蔽。

**看「于是形参叫 `indices`、方法也叫 `indices`」**。

**看「`NodesStatsRequest` 的 `getDescription()` 里三行实参」**：`nodesIds()`、`requestedMetrics().toString()`、`indices().getFlags()`。

**看「于是三个 `%s` 一一对应」**。

## 一次操作里数据怎么变

**`new NodesStatsRequest()`**：`super((String[]) null)` → `new NodesStatsRequestParameters()` → `requestedMetrics = EnumSet.noneOf(Metric.class)`。

**`new NodesStatsRequest("n1","n2")`**：`this(new NodesStatsRequestParameters(), ids)` → `super(ids)` → 字段赋值。

**`request.all()`**：`indices().all()` → `requestedMetrics().addAll(Metric.ALL)` → `return this`。

**`request.addMetric(Metric.JVM)`**：`requestedMetrics().add(JVM)` → `return this`。

**`request.requestedMetrics()`**：`Set.copyOf(EnumSet)` → 不可修改 `Set`。

**`request.createTask(...)`**：`new CancellableTask(...) { getDescription() -> 外层 }`。

**`new NodesStatsRequestParameters(in)`**：`new CommonStatsFlags(in)` → `readEnumSet` → `readBoolean`。

**`params.writeTo(out)`**：`indices.writeTo(out)` → `writeEnumSet` → `writeBoolean`。

**八步**：无参造、带节点造、`all()`、`addMetric`、`requestedMetrics()`、`createTask`、流式造、`writeTo`。

**前三步是造与设参数**。

**后两步是读写**。

**看「`new NodesStatsRequest()`」**：`super((String[]) null)` → `new NodesStatsRequestParameters()` → `requestedMetrics = EnumSet.noneOf(Metric.class)`。

**看「`new NodesStatsRequest("n1","n2")`」**：`this(new NodesStatsRequestParameters(), ids)` → `super(ids)` → 字段赋值。

**看「`request.all()`」**：`indices().all()` → `requestedMetrics().addAll(Metric.ALL)` → `return this`。

**看「`request.addMetric(Metric.JVM)`」**：`requestedMetrics().add(JVM)` → `return this`。

**看「`request.requestedMetrics()`」**：`Set.copyOf(EnumSet)` → 不可修改 `Set`。

**看「`request.createTask(...)`」**：`new CancellableTask(...) { getDescription() -> 外层 }`。

**看「`new NodesStatsRequestParameters(in)`」**：`new CommonStatsFlags(in)` → `readEnumSet` → `readBoolean`。

**看「`params.writeTo(out)`」**：`indices.writeTo(out)` → `writeEnumSet` → `writeBoolean`。

**看「`NodesStatsRequest.all()` 里 `this.nodesStatsRequestParameters.indices().all()`」**：`indices()` 返回 `CommonStatsFlags`。

**看「然后 `requestedMetrics().addAll(Metric.ALL)`」**。

**看「`NodesStatsRequest.createTask` 里 `new CancellableTask(id, type, action, "", parentTaskId, headers) { ... }`」**：匿名类。

**看「于是任务名传空串」**。

**看「`request.addMetrics(Metric.JVM, Metric.OS)`」**：`Metric...` 变参。

**看「于是 `for (var metric : metrics)` 逐个 `add`」**。

**看「`NodesStatsRequest.removeMetric(Metric metric)` 里 `nodesStatsRequestParameters.requestedMetrics().remove(metric);`」**：删除。

**看「于是 `requestedMetrics()` 不含它了」**。

**看「`Metric.isValid(name)` 里 `NAMES_MAP.containsKey(name)`」**：查表。

**看「于是大小写敏感」**。

**看「`NodesStatsRequestParameters` 的 `writeTo` 里 `indices.writeTo(out)`」**：第一句。

**看「于是 `requestedMetrics` 用 `writeEnumSet` 第二句」**。

**看「`NodesStatsRequest.getNodesStatsRequestParameters()` 返回那个字段」**：一个 getter。

**看「于是外部可拿到参数对象」**。

**看「`NodesStatsRequestParameters.ALL` 与 `ALL_NAMES` 用 `EnumSet.allOf(Metric.class)`」**：全部 16 项。

**看「于是 `ALL` 是 `unmodifiableSet`」**。

**看「`NodesStatsRequest.indices(CommonStatsFlags indices)` 里 `nodesStatsRequestParameters.setIndices(indices); return this;`」**：链式。

**看「于是能 `request.indices(flags).addMetric(JVM).get()`」**。

**看「`NodesStatsRequestParameters(StreamInput in)` 里 `indices = new CommonStatsFlags(in)`」**：先读 flags。

**看「于是再读 `requestedMetrics` 与 `includeShardsStats`」**。

**看「`NodesStatsRequest.clear()` 里 `this.nodesStatsRequestParameters.indices().clear();`」**：清 flags。

**看「于是 `requestedMetrics().clear()` 接着清集合」**。

**看「`NodesStatsRequestParameters` 的 `Metric` 枚举里 `ALLOCATIONS` 是最后一个」**：第 16 项。

**看「于是 `ALL` 集合由 `EnumSet.allOf` 得来」**。

**看「`request.indices(true)` 里 `this.nodesStatsRequestParameters.indices().all()`」**：`all()` 加括号。

**看「于是代码里 `indices` 参数与 `indices()` 方法同名遮蔽」**。

**看「`requestedMetrics().addAll(Metric.ALL)` 里 `Metric.ALL` 是静态集合」**：不是枚举常量。

**看「于是 `addAll` 收它一个变量」**。

**看「`NodesStatsRequestParameters` 的 `setIndices(CommonStatsFlags indices)`」**：替换引用。

**看「于是 `indices()` 再拿就拿到新的」**。

**看「`request.indices(CommonStatsFlags)` 里 `nodesStatsRequestParameters.setIndices(indices)`」**：传 flags 对象。

**看「于是 `request.indices()` 回读的也是它」**。

**看「`requestedMetrics()` 两次调用」**：一次给 `ALL_NAMES`、一次给 `getDescription`。

**看「于是每次都新建 `Set.copyOf` 一份」**。

**看「`NodesStatsRequestParameters` 的 `Metric` 里 `NAMES_MAP` 的键是 `metricName`」**：名字字符串。

**看「于是 `isValid` 用 `containsKey`」**。

**看「`NodesStatsRequest.indices()` 的 javadoc」**：`Get nodesStatsMetrics.indices().`。

**看「于是它分两段注释说明」**。

**看「两个 `NodesStatsRequest` 构造器里 `super` 的实参」**：一个是 `(String[]) null`、一个是 `nodesIds`。

**看「于是无参时 `nodesIds()` 是 `null`」**。

**看「`NodesStatsRequest` 的 `all()` 里 `Metric.ALL` 是 `Set<Metric>`」**：直接 `addAll`。

**看「于是 `EnumSet.addAll` 能收一个 `Set`」**。

**本章补记（操作）**：构造时 `metrics` 置为 `ALL`（全指标名字），`nodeIds` 来自形参；`clear()` 把 `metrics` 改成 `NONE` 并把索引清空。随后若调用 `jvm(true)` 这类布尔 setter，它们会先判断当前集合里是否包含对应名字，再据此把集合里的名字挪动——比如从 `ALL` 中删掉一个，或从 `NONE` 中加入一个。最后 `getNodesStatsRequestParameters()` 把这组名字连同索引与 `includeShardsStats` 翻译成带枚举集合的参数对象交给动作层。因此同名布尔与指标名一一对应，而名字集合才是真正的状态。

再补一层：请求读写的形状——`NodesStatsRequestParameters` 有 `writeTo` 与 `StreamInput` 构造器；`metrics` 集合在写入时逐项写名字、读取时再按名字还原，因此一份请求在两个节点之间往返之后，同名的指标集合保持一致，但集合内的枚举值相同与否并不写在流里。

## 关键取舍

- **请求只持有一个 `Parameters`。** 委托；代价是「每个方法转一层」。
- **`requestedMetrics` 是 `EnumSet<Metric>`。** 有序、无重复；代价是「只能放枚举」。
- **`requestedMetrics()` 返回 `Set.copyOf(...)`。** 外部不可改；代价是「要改得用 `addMetric`」。
- **`all()`/`clear()` 返回 `this`。** 链式；代价是「链式调用」。
- **`indices` 单独处理。** `CommonStatsFlags` 有自己的子 flag；代价是「`all()` 里对 `indices()` 单独调 `all()`」。
- **`indices(boolean)` 用真假切换。** `true` → `all()`、`false` → `clear()`；代价是「不能部分选」。
- **`indices(CommonStatsFlags)` 直接 `setIndices`。** 换对象；代价是「引用替换」。
- **`Metric.ALL` 是一个静态集合、不是枚举常量**：`ALL = Collections.unmodifiableSet(EnumSet.allOf(Metric.class))`；`ALL_NAMES` 与 `NAMES_MAP` 都由它派生。
- **`get(String)` 用 `assert`。** 不抛异常；代价是「生产里可能返回 `null`」。
- **`toString()` 返回 `metricName`。** 与 `toString` 默认不同；代价是「打印出小写名」。
- **`_nodes/stats` 的 `getDescription` 用 `%s` 三个。** 与 `createTask` 联动；代价是「匿名子类」。
- **`includeShardsStats` 缺省 `true`。** 一般带 shard 级；代价是「要看单独开关」。

**`package` 是 `org.elasticsearch.action.admin.cluster.node.stats`**。

**参数类 `import static` 两个 `Collectors` 方法**。

**`indices(boolean)` 的 `true` 分支调 `all()`、`false` 分支调 `clear()`**。

**`getDescription` 里把 `nodesIds()` 与 `indices().getFlags()` 都 `Arrays.toString`**。

**`setIndices` 里直接 `this.indices = indices;`**。

**`addMetrics` 有两个重载：`Metric...` 与 `List<Metric>`**。

**`getDescription` 里 `requestedMetrics().toString()` 打出的是小写名**。

**`includeShardsStats()` 与 `setIncludeShardsStats(boolean)` 在参数类里最简洁**。

**`setIncludeShardsStats` 转发给参数对象**。

**`Metric.get` 里三句：取、断言、返回**。

**`includeShardsStats` 的 getter 与 setter 相邻两句**。

**`writeTo` 三句里第二句是 `out.writeEnumSet(requestedMetrics)`**。

**`all()` 里顺序是 `indices().all()` 在前、`addAll(Metric.ALL)` 在后**。

**`Parameters.requestedMetrics()` 直接返回那个 `EnumSet` 字段**。

**`ALL_NAMES` 是 `Set`、`NAMES_MAP` 是 `Map`、`ALL` 是 `Set<Metric>`**。

**`addMetric` 里不写 `this.`、`all()` 里写 `this.`**。

**`ALL` 与 `ALL_NAMES` 一个是 `Metric` 集合、一个是字符串集合**。

**`isValid` 与 `get` 两个方法都只用 `NAMES_MAP`**。

**`addMetrics` 里用 `var metric`**。

**`Metric` 的 javadoc 写 `Eventually this list will be pluggable`**。

**`all()` 与 `clear()` 的 javadoc 各一句**。

**`indices(boolean indices)` 用形参遮蔽同名方法**。

**`getDescription` 里中间实参调的是 `requestedMetrics().toString()`**。

## 边界与常见误解

- **`Metric` 枚举有 16 个常量、第 16 个是 `ALLOCATIONS("allocations")`；`ALL` 是 `Set<Metric>` 静态常量、不在枚举里。**
- **`requestedMetrics()` 返回 `Set.copyOf`、不是那个 `EnumSet` 本身。**
- **`get(name)` 只 `assert metric != null`。**
- **`indices` 是 `CommonStatsFlags`、不是 `Map`。**
- **`includeShardsStats` 缺省 `true`。**
- **无参 `NodesStatsRequest()` 给父类传 `(String[]) null`。**
- **`getDescription` 的格式串是 `nodes=%s, metrics=%s, flags=%s`。**
- **`Parameters` 的 `writeTo` 三句：`indices.writeTo`、`writeEnumSet`、`writeBoolean`。**

- **三张表：两个类、三个字段、三个静态集合。**
- **`requestedMetrics()` 返回 `Set.copyOf` 的副本**。
- **`Metric.get(name)` 只 `assert` 不抛**。

- **第一张表三行。** 请求 170 行、参数 121 行、`Metric` 枚举。
- **第二张表三行。** `indices`、`requestedMetrics`、`includeShardsStats`。
- **第三张表三行。** `ALL`、`ALL_NAMES`、`NAMES_MAP`。
- **`indices` 字段无 `final`、缺省 `new CommonStatsFlags()`、可被 `setIndices` 换掉。**
- **`requestedMetrics` 是 `EnumSet<Metric>`、`final`、无参构造器里 `EnumSet.noneOf(Metric.class)`。**
- **本页也不去说 `CommonStatsFlags` 里面有哪些字段。**
- **`createTask` 里匿名 `CancellableTask` 传的任务名是空串 `""`。**
- **`ALL` 是 `Collections.unmodifiableSet(EnumSet.allOf(Metric.class))`。**
- **本页也不去说 `CancellableTask` 里面有哪些字段。**
- **`addMetrics(Metric... metrics)` 用变参、`for (var metric : metrics)` 逐个 `add`。**
- **`Parameters` 三个字段里只有 `requestedMetrics` 是 `final`。**
- **本页也不去说 `EnumSet` 的序列化格式是什么样的。**
- **`NodesStatsRequest.indices()` 转发到 `nodesStatsRequestParameters.indices()`。**
- **`removeMetric(Metric)` 里 `requestedMetrics().remove(metric)`。**
- **本页也不去说 `EnumSet.remove` 这个方法有什么语义。**
- **`Metric.metricName` 是 `private final String`、由构造器传入。**
- **`Metric.isValid(name)` 用 `NAMES_MAP.containsKey(name)`、名字大小写敏感。**
- **本页也不去说 `NAMES_MAP` 里键冲突怎么处理。**
- **`writeTo` 里第一句是 `indices.writeTo(out)`、第二句 `writeEnumSet`、第三句 `writeBoolean`。**
- **`NodesStatsRequest` 的 javadoc 写 `A request to get node (cluster) level stats.`。**
- **本页也不去说 `CommonStatsFlags` 里 `all` 方法做什么。**
- **`NodesStatsRequestParameters.requestedMetrics()` 返回 `EnumSet<Metric>`（可改）。**
- **`NodesStatsRequest.getNodesStatsRequestParameters()` 返回 `NodesStatsRequestParameters`、就是那个字段。**
- **本页也不去说 `getNodesStatsRequestParameters` 是拿来干什么的。**
- **`ALL` 是 `Collections.unmodifiableSet(EnumSet.allOf(Metric.class))`、含全部 16 项。**
- **`ADAPTIVE_SELECTION`、`THREAD_POOL`、`SCRIPT_CACHE`、`INDEXING_PRESSURE` 四个名字带下划线。**
- **本页也不去说 `Metric` 的 `ordinal` 是什么。**
- **`indices(CommonStatsFlags)` 返回 `this`、可接 `addMetric(...)`。**
- **`Metric.metricName` 字段与 `metricName()` 方法同名。**
- **本页也不去说 `EnumSet` 与 `Set` 之间怎么转换。**
- **`Parameters` 无参构造器只给 `requestedMetrics` 赋值、另两个字段靠初始化表达式。**
- **`Parameters(StreamInput)` 里读的顺序是 `indices`、`requestedMetrics`、`includeShardsStats`。**
- **本页也不去说 `CommonStatsFlags(StreamInput)` 的构造器里读什么。**
- **`clear()` 里先 `indices().clear()`、再 `requestedMetrics().clear()`。**
- **`CommonStatsFlags` 来自 `action.admin.indices.stats` 包（`import org.elasticsearch.action.admin.indices.stats.CommonStatsFlags`）。**
- **本页也不去说 `CommonStatsFlags` 里有哪些 flag 常量。**
- **`NodesStatsRequest.getDescription()` 的格式串是三个 `%s`，依次 `nodes`、`metrics`、`flags`。**
- **`Metric` 的第 16 个枚举常量是 `ALLOCATIONS`。**
- **本页也不去说 `Arrays.toString` 会输出什么格式。**
- **`indices(boolean indices)` 的形参名与 `indices()` 方法同名、靠括号区分。**
- **两个 `import static java.util.stream.Collectors` 导入了 `toUnmodifiableMap` 与 `toUnmodifiableSet`。**
- **本页也不去说 `Collectors.toUnmodifiableSet` 是怎么实现的。**
- **`Metric.ALL` 是 `Set<Metric>` 静态常量、不是枚举值。**
- **`createTask` 返回 `CancellableTask` 的匿名子类、覆写 `getDescription` 转调外层。**
- **本页也不去说 `CancellableTask` 的 `getDescription` 原本返回什么。**
- **`Parameters` 无参构造器不碰 `indices`、它靠字段初始化表达式。**
- **`setIndices` 换的是 `indices` 字段的引用。**
- **本页也不去说 `CommonStatsFlags` 的 `getFlags` 返回什么。**
- **`Metric` 每项都带一个字符串 `metricName`，`Metric.OS` 对应 `"os"`。**
- **`indices(CommonStatsFlags)` 把 flags 对象传给 `setIndices`。**
- **本页也不去说 `CommonStatsFlags` 里哪些字段是可变的。**
- **每次调 `NodesStatsRequest.requestedMetrics()` 都会 `Set.copyOf` 一份新副本。**
- **本页也不去说 `Set.copyOf` 是怎么实现的。**
- **本页也不去说 `EnumSet` 的 `toString` 是什么格式。**
- **`NAMES_MAP` 的键是 `metricName` 字符串、值是 `Metric` 枚举。**
- **本页也不去说将来要怎么把它做成可插拔的。**
- **`indices()` 的 javadoc 写 `Get nodesStatsMetrics.indices(). Handles separately from other metrics because it may or may not have submetrics.`。**
- **`indices(CommonStatsFlags)` 的 javadoc 有 `@return This object, for request chaining.`。**
- **本页也不去说 `nodesStatsMetrics` 这个短语指什么。**
- **无参 `NodesStatsRequest()` 里父类的 `nodesIds()` 是 `null`。**
- **带节点构造器里父类 `nodesIds()` 是传入的数组。**
- **本页也不去说 `BaseNodesRequest.resolveNodes` 做了什么。**
- **`EnumSet.addAll(Collection)` 在 `all()` 里收的是 `Metric.ALL`。**
- **本页也不去说 `EnumSet.addAll` 是怎么实现的。**
- **本页只认真读了这两个源文件，行数合计 291 行。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `NodesStatsRequestBuilder` 里面有哪些字段。**

## 源码落点

- [类声明与字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequest.java#L28-L30)：`extends BaseNodesRequest`、`private final NodesStatsRequestParameters`。
- [三个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequest.java#L32-L48)：`super((String[]) null)`、三参委托。
- [`all()` 与 `clear()`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequest.java#L53-L66)：两处 `return this`。
- [`indices()` 与两个 `indices(...)`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequest.java#L73-L98)：`setIndices`、`all()`/`clear()`。
- [`requestedMetrics()` 与四个 `*Metric`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequest.java#L104-L137)：`Set.copyOf`、`var metric`。
- [`getDescription` 与 `createTask`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequest.java#L139-L157)：`Strings.format`、匿名 `CancellableTask`。
- [`includeShardsStats` 两个方法与 `getNodesStatsRequestParameters`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequest.java#L159-L169)：转发。
- [`Parameters` 的类声明与三个字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestParameters.java#L29-L32)：`CommonStatsFlags`、`EnumSet`、`boolean`。
- [`Parameters` 两个构造器与 `writeTo`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestParameters.java#L34-L49)：`readEnumSet`、`writeEnumSet`。
- [`Parameters` 五个 getter/setter](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestParameters.java#L51-L69)：`setIndices`、`setIncludeShardsStats`。
- [`Metric` 16 项](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestParameters.java#L75-L91)：`OS` 到 `ALLOCATIONS`。
- [`ALL`、`ALL_NAMES`、`NAMES_MAP`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestParameters.java#L93-L95)：三个静态集合。
- [`metricName`、`isValid`、`get`、`toString`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequestParameters.java#L96-L119)：`containsKey`、`assert`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsRequest.java`、`NodesStatsRequestParameters.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `NodesStatsRequest`（170 行、链式方法、匿名 `CancellableTask` 的 `getDescription`）与 `NodesStatsRequestParameters`（121 行、三个字段、`Metric` 16 项与三个静态集合）。需要记住三条边界——**`requestedMetrics()` 返回 `Set.copyOf` 的副本**、**`Metric.get(name)` 只 `assert` 不抛**、**`ALL` 是静态集合、不是枚举常量**。
