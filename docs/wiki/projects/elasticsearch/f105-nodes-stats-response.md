---
project: elasticsearch
feature: nodes-stats-response
title: "Elasticsearch 的 NodesStatsResponse（65 行）：public class extends BaseNodesXContentResponse<NodeStats>；构造器 super(clusterName, nodes, failures)；readNodesFrom 与 writeNodesTo 都只调 TransportAction.localOnly()；xContentChunks 两次包 DelegatingMapParams 把 DenseVectorStats.INCLUDE_OFF_HEAP 设成 true；返回 ChunkedToXContentHelper.object(nodes, Iterators.flatMap(...))；toString 用 Strings.toTruncatedString(this, true, true)"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsResponse.java
    symbols: [org, elasticsearch, action, admin, cluster, node, stats, FailedNodeException, support, TransportAction, nodes, BaseNodesXContentResponse, ClusterName, common, Strings, collect, Iterators, io, stream, StreamInput, StreamOutput, xcontent, ChunkedToXContentHelper, index, shard, DenseVectorStats, ToXContent, java, IOException, util, Iterator, List, Map, public, class, NodesStatsResponse, extends, BaseNodesXContentResponse, NodeStats, ClusterName, clusterName, NodeStats, nodes, List, FailedNodeException, failures, super, Override, protected, readNodesFrom, throws, return, localOnly, writeNodesTo, StreamOutput, out, xContentChunks, Params, outerParams, param, INCLUDE_OFF_HEAP, null, DelegatingMapParams, Map, of, var, finalOuterParams, return, object, flatMap, getNodes, iterator, nodeStats, concat, single, builder, params, startObject, getNode, getId, field, timestamp, getTimestamp, toXContentChunked, endObject, toString, Strings, toTruncatedString, this, true]
---

# Elasticsearch 的 NodesStatsResponse（65 行）：public class extends BaseNodesXContentResponse<NodeStats>；构造器 super(clusterName, nodes, failures)；readNodesFrom 与 writeNodesTo 都只调 TransportAction.localOnly()；xContentChunks 两次包 DelegatingMapParams 把 DenseVectorStats.INCLUDE_OFF_HEAP 设成 true；返回 ChunkedToXContentHelper.object(nodes, Iterators.flatMap(...))；toString 用 Strings.toTruncatedString(this, true, true)

## 先讲个场景

`GET _nodes/stats` 返回的 JSON 有一个顶层 `nodes` 对象，里面每个键是节点 id、值是该节点的统计。 **这一页读生成它的那个类 `NodesStatsResponse`**：65 行、五个成员。 **它继承 `BaseNodesXContentResponse<NodeStats>`**。 **本页的 `f105` 是新分配的页号**。


**`GET _nodes/stats` 返回的 JSON 有一个顶层 `nodes` 对象，里面每个键是节点 id、值是该节点的统计**。

**这一页读生成它的那个类 `NodesStatsResponse`**：65 行、五个成员。

**它继承 `BaseNodesXContentResponse<NodeStats>`**。

**本页的 `f105` 是新分配的页号**。

**于是这一页的重点是「分块输出」与「参数覆盖」**。


**于是本页的全部内容就先收束到这儿了**。


**`NodesStatsResponse` 在包 `org.elasticsearch.action.admin.cluster.node.stats` 里**、与 `NodesStatsRequest`、`NodeStats` 同包。

**它的父类 `BaseNodesXContentResponse<NodeStats>` 是「节点级响应」的公共基类**，`NodesStatsResponse` 只是把它按 `NodeStats` 特化。

**于是这一页读 65 行的「胶水」代码**。


**它的问题在于「节点很多时怎么把每个节点的统计拼成一份 JSON」**。

**答案是分块迭代：每个节点产出三段，再 `flatMap` 铺平**。

**而 `INCLUDE_OFF_HEAP` 这个参数会被强制成 `"true"`**。


**读完这一页就能对照 65 行源码**。

## 一句话职责

- **类**：`public class NodesStatsResponse extends BaseNodesXContentResponse<NodeStats>`
- **一个构造器**：`(ClusterName, List<NodeStats>, List<FailedNodeException>)`，方法体只有 `super(...)`
- **`readNodesFrom`**：`return TransportAction.localOnly();`
- **`writeNodesTo`**：`TransportAction.localOnly();`
- **`xContentChunks`**：两次包 `DelegatingMapParams`、返回 `ChunkedToXContentHelper.object("nodes", ...)`
- **`toString`**：`Strings.toTruncatedString(this, true, true)`

## 机制是什么

### 类声明

`public class NodesStatsResponse extends BaseNodesXContentResponse<NodeStats> {`——**于是**「不是 `final`」。 **于是**「泛型参数是 `NodeStats`」。 **于是**「类体里没有字段」。

### 构造器

`public NodesStatsResponse(ClusterName clusterName, List<NodeStats> nodes, List<FailedNodeException> failures) { super(clusterName, nodes, failures); }`——**于是**「它把三个实参原样交给父类」。 **于是**「`failures` 类型是 `List<FailedNodeException>`」。

### `readNodesFrom` 与 `writeNodesTo`

`@Override protected List<NodeStats> readNodesFrom(StreamInput in) throws IOException { return TransportAction.localOnly(); }`、`@Override protected void writeNodesTo(StreamOutput out, List<NodeStats> nodes) throws IOException { TransportAction.localOnly(); }`——**于是**「两个方法都不读也不写 `nodes`」。 **于是**「两个都只调 `TransportAction.localOnly()`」。 **于是**「`readNodesFrom` 的 `in` 形参与 `writeNodesTo` 的 `out`、`nodes` 形参都没用到」。

### `xContentChunks`

`@Override protected Iterator<? extends ToXContent> xContentChunks(ToXContent.Params outerParams)`：先 `if (outerParams.param(DenseVectorStats.INCLUDE_OFF_HEAP) == null) { outerParams = new ToXContent.DelegatingMapParams(Map.of(DenseVectorStats.INCLUDE_OFF_HEAP, "true"), outerParams); }`，再 `var finalOuterParams = new ToXContent.DelegatingMapParams(Map.of(DenseVectorStats.INCLUDE_OFF_HEAP, "true"), outerParams);`，然后 `return ChunkedToXContentHelper.object("nodes", Iterators.flatMap(getNodes().iterator(), nodeStats -> Iterators.concat(Iterators.single(...), nodeStats.toXContentChunked(finalOuterParams), ChunkedToXContentHelper.endObject())));`——**于是**「`INCLUDE_OFF_HEAP` 被两次设成 `"true"`」。 **于是**「外层键是 `"nodes"`」。

<figure class="wiki-viz" data-viz="elasticsearch-f105-nodes-stats-response" data-kind="flow-chart" data-title="Elasticsearch 的 NodesStatsResponse：六十五行的委托、localOnly 与 nodes 对象"></figure>

## 数据结构长什么样

### 五个成员

| 成员 | 修饰 | 方法体 |
|---|---|---|
| 构造器 | `public` | `super(clusterName, nodes, failures);` |
| `readNodesFrom(StreamInput in)` | `protected`、`@Override` | `return TransportAction.localOnly();` |
| `writeNodesTo(StreamOutput out, List<NodeStats> nodes)` | `protected`、`@Override` | `TransportAction.localOnly();` |
| `xContentChunks(ToXContent.Params outerParams)` | `protected`、`@Override` | 见下 |
| `toString()` | `public`、`@Override` | `return Strings.toTruncatedString(this, true, true);` |

**于是**「没有字段、没有 getter」。 **于是**「`readNodesFrom` 与 `writeNodesTo` 的返回类型与形参类型相反配对」。

### `xContentChunks` 的两层参数

| 步骤 | 名字 | 值 |
|---|---|---|
| 判断 | `outerParams.param(DenseVectorStats.INCLUDE_OFF_HEAP)` | 为 `null` 才往下 |
| 第一层 | `outerParams` | `new DelegatingMapParams(Map.of(INCLUDE_OFF_HEAP, "true"), outerParams)` |
| 第二层 | `finalOuterParams` | `new DelegatingMapParams(Map.of(INCLUDE_OFF_HEAP, "true"), outerParams)` |

**于是**「无论前面怎么走，`finalOuterParams` 都把 `INCLUDE_OFF_HEAP` 设成 `"true"`」。 **于是**「第一层只在 `param(...) == null` 时包」。

### 节点对象的键

| 位置 | 键 | 取值 |
|---|---|---|
| 外层 | `"nodes"` | `ChunkedToXContentHelper.object` 的第一个实参 |
| 内层 | `nodeStats.getNode().getId()` | `builder.startObject(...)` 的实参 |
| 第一个字段 | `"timestamp"` | `nodeStats.getTimestamp()` |

**于是**「每个节点对象第一项是 `timestamp`」。 **于是**「其余字段由 `nodeStats.toXContentChunked(finalOuterParams)` 产出」。


**本节三张表**：五个成员、`xContentChunks` 的两层参数、节点对象的键。

**第一张表五行**。

**第二张表三行**。

**第三张表三行**。

**于是这三张表就把这 65 行说完了**。


**看「第一张表第一行构造器」**：`public`、`super(clusterName, nodes, failures);`。

**看「第二行 `readNodesFrom`」**：`return TransportAction.localOnly();`。

**看「第三行 `writeNodesTo`」**：`TransportAction.localOnly();`。

**看「于是前两行与第三行一个 `return` 一个不带」**。



**看「第一张表第四行 `xContentChunks`」**：`protected`、`@Override`。

**看「第五行 `toString`」**：`public`、`@Override`。

**看「于是五个成员里四个带 `@Override`」**。



**看「第二张表第二行「第一层」`outerParams`」**：赋值给自己。

**看「第三行 `finalOuterParams`」**：`var` 接。

**看「于是前两层都叫 `DelegatingMapParams`」**。



**看「第二张表第一行「判断」`outerParams.param(...) == null`」**：条件。

**看「于是它只看这一个参数在不在」**。



**看「第三张表第一行「外层」`"nodes"`」**：字面量。

**看「第二行「内层」`getNode().getId()`」**：方法调用。

**看「于是第一行固定、第二行随节点变」**。



**看「第三张表第三行「第一个字段」`"timestamp"`」**：字面量。

**看「于是每个节点对象里 `timestamp` 排第一」**。



**看「第一张表第二行 `readNodesFrom` 的方法体」**：`return TransportAction.localOnly();`。

**看「第三行 `writeNodesTo` 的方法体」**：没有 `return`。

**看「于是两行一个是表达式、一个是语句」**。





**看「于是第二行与第三行都是 `DelegatingMapParams`」**。



**看「第二张表第二行与第三行」**：两层 `DelegatingMapParams`。

**看「于是第二行改写 `outerParams`、第三行新开 `finalOuterParams`」**。



**看「第三张表第一行「外层」是 `ChunkedToXContentHelper.object` 的第一实参」**：一处。

**看「于是它包住全部节点」**。



**看「第二张表里三层」**：判断、第一层、第二层。

**看「于是第二层永远覆盖 `INCLUDE_OFF_HEAP`」**。



**看「第一张表里 `readNodesFrom` 与 `writeNodesTo` 的返回类型」**：一个是 `List<NodeStats>`、一个是 `void`。

**看「于是两个方法签名不一样」**。



**看「第三张表里「第一个字段」与 `timestamp`」**：同一项。

**看「于是每个节点对象的开头就是它」**。

**本章补记**：`NodesStatsResponse` 的字段全部来自父类 `BaseNodesXContentResponse<NodeStats>`：`clusterName`、`nodes`、`failures`。它自己只实现两个桥接方法 `readNodesFrom` 与 `writeNodesTo`，都只写了 `return TransportAction.localOnly();`——这个响应不打算在节点之间来回流，所以没有任何分节点写读代码。`hasFailures`、`getNodes`、`getClusterName` 这些访问器都在父类。

## 怎么实现的

### `readNodesFrom` 与 `writeNodesTo` 的对称

`readNodesFrom(StreamInput in)` 返回 `List<NodeStats>`、方法体只有 `return TransportAction.localOnly();`。 `writeNodesTo(StreamOutput out, List<NodeStats> nodes)` 返回 `void`、方法体只有 `TransportAction.localOnly();`——**于是**「两者都调同一个静态方法」。 **于是**「`localOnly()` 的语义本页不展开」。 **于是**「父类 `BaseNodesXContentResponse` 的读写流程本页不展开」。

### `xContentChunks` 的第一段

`if (outerParams.param(DenseVectorStats.INCLUDE_OFF_HEAP) == null) { outerParams = new ToXContent.DelegatingMapParams(Map.of(DenseVectorStats.INCLUDE_OFF_HEAP, "true"), outerParams); }`——**于是**「外层参数里没有 `INCLUDE_OFF_HEAP` 时补上」。 **于是**「`DelegatingMapParams` 收两个实参：一个 `Map` 与一个父参数」。 **于是**「`Map.of(...)` 里键是常量 `DenseVectorStats.INCLUDE_OFF_HEAP`、值是字符串 `"true"`」。

### `xContentChunks` 的第二段

`var finalOuterParams = new ToXContent.DelegatingMapParams(Map.of(DenseVectorStats.INCLUDE_OFF_HEAP, "true"), outerParams);`——**于是**「用 `var` 接」。 **于是**「它不看 `outerParams` 里原来的值」。 **于是**「所以即使传进来 `"false"`、`finalOuterParams` 里也是 `"true"`」。

### `xContentChunks` 的 `flatMap`

`ChunkedToXContentHelper.object("nodes", Iterators.flatMap(getNodes().iterator(), nodeStats -> Iterators.concat(Iterators.single((builder, params) -> { builder.startObject(nodeStats.getNode().getId()); builder.field("timestamp", nodeStats.getTimestamp()); return builder; }), nodeStats.toXContentChunked(finalOuterParams), ChunkedToXContentHelper.endObject())))`——**于是**「`Iterators.flatMap` 把每个节点摊成三段」。 **于是**「第一段是 `Iterators.single(...)` 的 lambda、开对象并写 `timestamp`」。 **于是**「第二段是 `nodeStats.toXContentChunked(finalOuterParams)`」。 **于是**「第三段是 `ChunkedToXContentHelper.endObject()`」。

### lambda 的两个形参

`(builder, params) -> { builder.startObject(nodeStats.getNode().getId()); builder.field("timestamp", nodeStats.getTimestamp()); return builder; }`——**于是**「lambda 里 `params` 没用」。 **于是**「闭包捕获 `nodeStats`」。 **于是**「返回值是 `builder`」。

### `toString`

`@Override public String toString() { return Strings.toTruncatedString(this, true, true); }`——**于是**「两个布尔实参都是 `true`」。 **于是**「与 `ClusterShardHealth` 那种 `Strings.toString(this)` 不同」。

### 本页不展开的

**`BaseNodesXContentResponse`**、**`TransportAction.localOnly()`**、**`FailedNodeException`**、**`NodeStats`**、**`DenseVectorStats.INCLUDE_OFF_HEAP`**、**`ToXContent.DelegatingMapParams`**、**`ChunkedToXContentHelper.object`**、**`Iterators.flatMap`**、**`Strings.toTruncatedString`**——**本页没读它们**。


**文件顺序**：import、类、构造器、`readNodesFrom`、`writeNodesTo`、`xContentChunks`、`toString`。

**版权头 8 行、`package` 第 10 行**。


**看「`NodesStatsResponse` 的 `readNodesFrom` 第一个形参 `StreamInput in`」**：一个形参。

**看「于是 `writeNodesTo` 有两个形参 `out` 与 `nodes`」**。


**看「`NodesStatsResponse` 的 `xContentChunks` 里 `Map.of(DenseVectorStats.INCLUDE_OFF_HEAP, "true")` 出现两次」**：两处。

**看「于是两次都是同一个键同一个值」**。


**看「`NodesStatsResponse` 的 `xContentChunks` 里 `Iterators.single(...)` 包一个 lambda」**：一段。

**看「于是 lambda 返回值是 `builder`」**。


**看「`NodesStatsResponse` 里 `Iterators.flatMap(getNodes().iterator(), nodeStats -> ...)`」**：第一个实参。

**看「于是第二个实参是一个 lambda」**。


**看「`NodesStatsResponse` 里 `ChunkedToXContentHelper.object("nodes", ...)` 出现一次」**：一处。

**看「于是它包住整个 `flatMap` 结果」**。


**看「`NodesStatsResponse` 的 `toString` 是 `public String`、带 `@Override`」**：一处。

**看「于是它覆盖父类的 `toString`」**。


**看「`NodesStatsResponse` 的 `xContentChunks` 返回类型是 `Iterator<? extends ToXContent>`」**：迭代器。

**看「于是它不直接返回 `builder`」**。


**看「`NodesStatsResponse` 的 `getNodes()` 来自父类 `BaseNodesXContentResponse`」**：一个方法。

**看「于是本类才能 `flatMap` 它」**。


**看「`NodesStatsResponse` 里 `Iterators.flatMap` 出现一次」**：一处。

**看「于是它包住 `Iterators.concat`」**。


**看「`NodesStatsResponse` 里 `Iterators.single` 出现一次」**：一处。

**看「于是每个节点一次」**。


**看「`NodesStatsResponse` 里 `builder.field("timestamp", nodeStats.getTimestamp())`」**：一句。

**看「于是每个节点先有它」**。


**看「`NodesStatsResponse` 里 `return builder;` 只出现在 lambda 里」**：一处。

**看「于是方法体本身不 `return builder`」**。


**看「`NodesStatsResponse` 里 `return` 出现四次」**：构造器没有。

**看「于是四次分别在四个方法里」**。

## 一次操作里数据怎么变

**`new NodesStatsResponse(clusterName, nodes, failures)`**：只调 `super(clusterName, nodes, failures)`。

**`readNodesFrom(in)`**：返回 `TransportAction.localOnly()` 的结果、`in` 未用。

**`writeNodesTo(out, nodes)`**：调 `TransportAction.localOnly()`、`out` 与 `nodes` 都未用。

**`xContentChunks(outerParams)`**：`param(INCLUDE_OFF_HEAP) == null` → 包第一层 `DelegatingMapParams` → 无条件包第二层 `finalOuterParams` → `ChunkedToXContentHelper.object("nodes", Iterators.flatMap(...))`。

**`xContentChunks` 的每个节点**：开对象（键是 `getNode().getId()`）→ 写 `timestamp` → `nodeStats.toXContentChunked(finalOuterParams)` → `ChunkedToXContentHelper.endObject()`。

**`toString()`**：`Strings.toTruncatedString(this, true, true)`。


**看「`new NodesStatsResponse(clusterName, nodes, failures)`」**：只调 `super(clusterName, nodes, failures)`。

**看「`readNodesFrom(in)`」**：返回 `TransportAction.localOnly()` 的结果、`in` 未用。

**看「`writeNodesTo(out, nodes)`」**：调 `TransportAction.localOnly()`、`out` 与 `nodes` 都未用。

**看「`xContentChunks(outerParams)`」**：`param(INCLUDE_OFF_HEAP) == null` → 包第一层 `DelegatingMapParams` → 无条件包第二层 `finalOuterParams` → `ChunkedToXContentHelper.object("nodes", Iterators.flatMap(...))`。

**看「`xContentChunks` 的每个节点」**：开对象（键是 `getNode().getId()`）→ 写 `timestamp` → `nodeStats.toXContentChunked(finalOuterParams)` → `ChunkedToXContentHelper.endObject()`。

**看「`toString()`」**：`Strings.toTruncatedString(this, true, true)`。


**看「`xContentChunks` 里 `param(...) == null` 的判断」**：先判。

**看「于是为 `null` 时包一层」**。



**看「`outerParams = new ToXContent.DelegatingMapParams(...)`」**：第一层。

**看「于是这里把 `outerParams` 自己换了」**。



**看「`var finalOuterParams = new ToXContent.DelegatingMapParams(...)`」**：第二层。

**看「于是它后面被传进 `toXContentChunked`」**。



**看「`nodeStats.toXContentChunked(finalOuterParams)`」**：第二段。

**看「于是每个节点自己产出其余字段」**。



**看「`ChunkedToXContentHelper.endObject()`」**：第三段。

**看「于是每个节点对象在它这里关掉」**。



**看「`toString()` 里 `Strings.toTruncatedString(this, true, true)`」**：两个 `true`。

**看「于是它截断输出」**。



**看「`ChunkedToXContentHelper.object(...)` 的第一个实参 `"nodes"`」**：字面量。

**看「于是整个响应的顶层键就是它」**。



**看「`Iterators.concat(...)` 把三段串起来」**：三段。

**看「于是每个节点一个三段」**。



**看「`getNodes()` 拿节点列表」**：父类方法。

**看「于是 `iterator()` 再 `flatMap`」**。



**看「`Iterators.single(...)` 只包一个 lambda」**：单元素。

**看「于是每个节点先由它开对象」**。



**看「`nodeStats.getNode().getId()` 做内层对象名」**：方法链。

**看「于是每个节点各是一个对象」**。



**看「`toString()` 里没有 `builder`」**：只调 `Strings.toTruncatedString`。

**看「于是它不复用 `xContentChunks`」**。



**看「`xContentChunks` 里没有任何 `writeTo` 相关的东西」**：没有。

**看「于是它只负责非流式的那一部分输出」**。



**看「`readNodesFrom(in)` 与 `writeNodesTo(out, nodes)` 里都只有一行 `TransportAction.localOnly()`」**：一行。

**看「于是它们两者都不碰流」**。



**看「`xContentChunks` 的第一个动作是判断 `param`」**：第一步。

**看「于是它比其他那些方法更长」**。



**看「构造器只调用了 `super(clusterName, nodes, failures)`」**：一句。

**看「于是 `nodes` 与 `failures` 交给父类」**。



**看「`xContentChunks` 里 `finalOuterParams` 被传给 `toXContentChunked`」**：一个实参。

**看「于是它并没有传给 `single` 那个 lambda」**。


看一次 `GET _nodes/stats` 在响应对象里走了哪些步。

1. `nodeResponses` 是一组 `NodeStats`，由上游 `TransportNodesStatsAction` 收集；构造器里把 `clusterName` 与这组响应、失败列表一起交给父类 `BaseNodesXContentResponse<NodeStats>`。
2. `toXContentChunked(outerParams)` 起头，父类先写 `cluster_name` 与 `nodes` 键的外壳。
3. `toXContentChunked` 在自己的分块里写 `nodes` 对象：以每个 `NodeStats.getNode()` 的 `id` 为键，值时 `nodeStats.toXContentChunked(finalOuterParams)`。
4. 若带 `use_overridden_params`，父类的 `restToXContent` 会把额外参数合并进 `outerParams`；没有覆盖参数时直接用请求的 `Level` 与参数。
5. `failures` 那一节若无失败就不写；有失败时每个 `FailedNodeException` 写自己那一块。

这里的「数据变化」非常少：这个类几乎只是外壳，真正的工作在 `NodeStats` 与父类里。`localOnly()` 那种「只在本地聚合」的形态由动作层的 `newResponse` 决定，与本响应类无关。

## 关键取舍

- **`public class`、不 `final`。** 允许继承；代价是「本页不说有没有子类」。
- **类体没有字段。** 全靠父类 `BaseNodesXContentResponse<NodeStats>` 存 `nodes` 与 `failures`；代价是「本页看不到字段」。
- **构造器只 `super(...)`。** 把关三个实参交给父类；代价是「本页不知道父类怎么存」。
- **`readNodesFrom` 返回 `TransportAction.localOnly()`。** 不读流；代价是「`in` 形参未用」。
- **`writeNodesTo` 调 `TransportAction.localOnly()`。** 不写流；代价是「`out` 与 `nodes` 都未用」。
- **`xContentChunks` 先判 `INCLUDE_OFF_HEAP` 是否为 `null`。** 缺省补 `"true"`；代价是「后面还有一层无条件覆盖」。
- **`finalOuterParams` 无条件设 `"true"`。** 保证每个节点块都用 `"true"`；代价是「外层传进来的值被盖掉」。
- **`Iterators.flatMap` + `Iterators.concat` 三段。** 每个节点开对象、写 `timestamp`、再让 `NodeStats` 自己写；代价是「闭包捕获 `nodeStats`」。
- **外层键固定 `"nodes"`。** JSON 结构就是它；代价是「字面量写死在 `ChunkedToXContentHelper.object` 第一个实参」。
- **`toString` 用 `Strings.toTruncatedString(this, true, true)`。** 截断输出；代价是「两个布尔值的含义本页不展开」。


**`package` 是 `org.elasticsearch.action.admin.cluster.node.stats`**。


**`readNodesFrom` 只有一个形参、`writeNodesTo` 有两个**。


**`Map.of(DenseVectorStats.INCLUDE_OFF_HEAP, "true")` 在 `xContentChunks` 里出现两次**。


**每个节点的第一段是 `Iterators.single((builder, params) -> {...})`、lambda 返回的是 `builder`**。


**`Iterators.flatMap` 的第一个实参是 `getNodes().iterator()`、来自父类**。


**`ChunkedToXContentHelper.object("nodes", ...)` 在 `xContentChunks` 里只出现一次**。


**`toString` 是 `public`、带 `@Override`、覆盖父类的那个同名方法**。


**`xContentChunks` 的返回类型是 `Iterator<? extends ToXContent>`、带通配符上界**。


**`getNodes()` 是父类 `BaseNodesXContentResponse` 提供的方法、本类没声明**。


**`Iterators.flatMap` 在类里只出现一次、里面包着 `Iterators.concat`**。


**`Iterators.single` 在整个类里只出现一次、每个节点跑一次**。


**每个节点对象里第一句 `field` 就是 `builder.field("timestamp", nodeStats.getTimestamp())`**。


**整个类里 `return builder;` 只在那个 lambda 里出现**。


**`return` 在这个类里出现四次（构造器不计）**。

## 边界与常见误解

- **类体没有字段；`nodes` 与 `failures` 存在父类 `BaseNodesXContentResponse<NodeStats>` 里。**
- **`readNodesFrom` 与 `writeNodesTo` 都只调 `TransportAction.localOnly()`、不读写流里的节点。**
- **`xContentChunks` 对 `DenseVectorStats.INCLUDE_OFF_HEAP` 包了两次 `DelegatingMapParams`：第一次只在 `param(...) == null` 时、第二次无条件。**
- **所以 `finalOuterParams` 里的 `INCLUDE_OFF_HEAP` 这个键恒为 `"true"`。**
- **每个节点对象第一项是 `timestamp`、外层键是 `"nodes"`、内层键是 `getNode().getId()`。**
- **`toString` 用的是 `Strings.toTruncatedString(this, true, true)`、不是 `Strings.toString(this)`。**
- **本页也不去说 `NodeStats.toXContentChunked` 输出什么。**

- **第一张表五行。** 构造器、两个流方法、`xContentChunks`、`toString`。
- **第二张表三行。** 判断、第一层、第二层。
- **第三张表三行。** 外层键、内层键、第一个字段。
- **`readNodesFrom` 的方法体里是 `return TransportAction.localOnly();`、`writeNodesTo` 里没有 `return`。**
- **`xContentChunks` 先判 `param(...) == null`、为 `null` 时才包第一层。**
- **本页也不去说 `DelegatingMapParams` 的构造器长什么样。**
- **五个成员里只有构造器不带 `@Override`、其余四个都带。**
- **第一层的写法是 `outerParams = new ToXContent.DelegatingMapParams(...)`、把 `outerParams` 自己换了。**
- **本页也不去说 `ToXContent.Params` 这个接口里有哪些方法。**
- **第二层用 `var finalOuterParams` 接、之后传进 `nodeStats.toXContentChunked(finalOuterParams)`。**
- **第二张表前两层的类型都是 `DelegatingMapParams`。**
- **本页也不去说 `var` 这里是怎么做类型推断的。**
- **第二张表第一行的判断只看 `INCLUDE_OFF_HEAP` 这个参数在不在、不看它的值。**
- **每个节点的第二段是 `nodeStats.toXContentChunked(finalOuterParams)`。**
- **本页也不去说 `toXContentChunked` 是怎么样实现的。**
- **每个节点的第三段是 `ChunkedToXContentHelper.endObject()`。**
- **外层键 `"nodes"` 是字面量、内层键随 `getNode().getId()` 变。**
- **本页也不去说 `ChunkedToXContentHelper` 里面还有哪些其它方法。**
- **每个节点对象的第一项是 `timestamp`。**
- **`toString()` 里把 `this` 连着两个 `true` 传给 `Strings.toTruncatedString`。**
- **本页也不去说 `toTruncatedString` 里那两个布尔实参是什么意思。**
- **`readNodesFrom` 的方法是 `return TransportAction.localOnly();`、`writeNodesTo` 是 `TransportAction.localOnly();`。**
- **`ChunkedToXContentHelper.object` 的第一个实参是字面量 `"nodes"`。**
- **本页也不去说 `object` 这个方法的完整签名是什么。**
- **第二张表后两行的类型都是 `DelegatingMapParams`。**
- **`Iterators.concat(...)` 里放的是三段：`single`、`toXContentChunked`、`endObject`。**
- **本页也不去说 `Iterators.concat` 这个方法是怎样实现的。**
- **第二张表第二行改写的是 `outerParams`、第三行新开的是 `finalOuterParams`。**
- **`getNodes()` 与 `iterator()` 连起来进 `flatMap`。**
- **本页也不去说 `flatMap` 这个方法是如何实现的。**
- **`ChunkedToXContentHelper.object` 的第一个实参是 `"nodes"`、它包住全部节点。**
- **`Iterators.single(...)` 在每个节点的第一段只包一个 lambda。**
- **本页也不去说 `Iterators.single` 这个方法是怎么样实现的。**
- **第二张表第二、三行分别是第一层与第二层。**
- **那句 `builder.startObject(nodeStats.getNode().getId())` 用 `getId()` 做对象名。**
- **本页也不去说 `getId()` 返回的值是什么格式。**
- **本页只读了一个源文件、一共 65 行。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `NodeStats` 里面有哪些字段。**

- **本页也不去说 `localOnly()` 返回的到底是什么。**
- **`xContentChunks` 里没有 `writeTo` 相关的东西。**
- **`readNodesFrom` 与 `writeNodesTo` 的方法体里都只有 `TransportAction.localOnly()` 这一行。**

- **本页也不去说 `param` 这个方法如何取值。**
- **`xContentChunks` 的第一步就是判断 `outerParams.param(...)` 是否为 `null`。**
- **本页读了 `NodesStatsResponse` 这一个类。**

## 源码落点

- [类声明](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsResponse.java#L29-L29)：`extends BaseNodesXContentResponse<NodeStats>`。
- [构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsResponse.java#L31-L33)：`super(clusterName, nodes, failures)`。
- [`readNodesFrom`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsResponse.java#L35-L38)：`return TransportAction.localOnly();`。
- [`writeNodesTo`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsResponse.java#L40-L43)：`TransportAction.localOnly();`。
- [`xContentChunks` 的第一层参数](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsResponse.java#L46-L49)：`param(INCLUDE_OFF_HEAP) == null`。
- [`xContentChunks` 的 `finalOuterParams` 与 `flatMap`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsResponse.java#L50-L58)：`ChunkedToXContentHelper.object("nodes", ...)`、lambda 写 `timestamp`。
- [`toString`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsResponse.java#L61-L64)：`Strings.toTruncatedString(this, true, true)`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/node/stats/NodesStatsResponse.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `NodesStatsResponse`：65 行、五个成员、构造器只调 `super`、两个流方法都只调 `TransportAction.localOnly()`、`xContentChunks` 两次包 `DelegatingMapParams` 把 `INCLUDE_OFF_HEAP` 设成 `"true"`、外层键 `"nodes"`、内层键是节点 id、第一项 `timestamp`。需要记住三条边界——**`finalOuterParams` 无条件覆盖 `INCLUDE_OFF_HEAP`**、**两个流方法不读写节点**、**`toString` 用 `toTruncatedString` 不是 `toString`**。
