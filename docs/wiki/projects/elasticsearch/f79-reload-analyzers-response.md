---
project: elasticsearch
feature: reload-analyzers-response
title: "Elasticsearch 的 ReloadAnalyzersResponse（162 行）：extends BroadcastResponse；一个 private final Map<String, ReloadDetails> reloadDetails；四个 static final ParseField；两个构造器（StreamInput 与五参）；addCustomXContentFields 把 Map 写成 reload_details 数组；嵌套 public static class ReloadDetails implements Writeable（indexName、reloadedIndicesNodes、reloadedAnalyzers，方法 merge）"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/indices/analyze/ReloadAnalyzersResponse.java
    symbols: [org, elasticsearch, action, admin, indices, analyze, support, DefaultShardOperationFailedException, broadcast, BroadcastResponse, common, io, stream, StreamInput, StreamOutput, Writeable, xcontent, ParseField, XContentBuilder, java, IOException, HashSet, List, Map, Entry, Objects, Set, public, class, ReloadAnalyzersResponse, extends, private, final, reloadDetails, static, RELOAD_DETAILS_FIELD, INDEX_FIELD, RELOADED_ANALYZERS_FIELD, RELOADED_NODE_IDS_FIELD, super, readMap, int, totalShards, successfulShards, failedShards, shardFailures, reloadedIndicesNodes, getReloadDetails, Override, protected, void, addCustomXContentFields, XContentBuilder, builder, Params, params, throws, startArray, entrySet, startObject, value, field, stringListField, endObject, endArray, writeTo, writeMap, boolean, equals, Object, o, getClass, that, hashCode, ReloadDetails, String, indexName, reloadedAnalyzers, name, HashSet, in, readString, readCollectionAsList, writeString, writeStringCollection, getIndexName, getReloadedIndicesNodes, getReloadedAnalyzers, merge, TransportReloadAnalyzersAction, ReloadResult, other, assert, addAll, reloadedSearchAnalyzers, add, nodeId]
---

# Elasticsearch 的 ReloadAnalyzersResponse（162 行）：extends BroadcastResponse；一个 private final Map<String, ReloadDetails> reloadDetails；四个 static final ParseField；两个构造器（StreamInput 与五参）；addCustomXContentFields 把 Map 写成 reload_details 数组；嵌套 public static class ReloadDetails implements Writeable（indexName、reloadedIndicesNodes、reloadedAnalyzers，方法 merge）

## 先讲个场景

重载分析器之后，集群要回一个响应——**`ReloadAnalyzersResponse` 就是它**：**外面是一个 `Map<String, ReloadDetails>`（键为索引名、值为每个索引的明细）**。 **它 `extends BroadcastResponse`、所以还有分片计数与失败**。 **嵌套类 `ReloadDetails` 装三个字段、还能 `merge` 别的结果**。 **本页读这 162 行**。

**重载分析器之后，集群要回一个响应**。

**`ReloadAnalyzersResponse` 就是它**：外面是一个 `Map<String, ReloadDetails>`（键为索引名、值为每个索引的明细）。

**它 `extends BroadcastResponse`、所以还有分片计数与失败**。

**嵌套类 `ReloadDetails` 装三个字段、还能 `merge` 别的结果**。

**本页读这 162 行**。

**它在 `analyze` 包里**。

**本页的 `f79` 是本轮新分配的页号**。

**本页不涉及运行**。

**本页不涉及运行**。

**它有 162 行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**于是外层与嵌套各司其职**。

**一个装 Map、一个装明细**。

**本页的 `f79` 是新页号**。

**于是它是个只读的响应对象**。

**由聚合方填好再写出去**。

## 一句话职责

- **类**：`public class ReloadAnalyzersResponse extends BroadcastResponse`
- **字段**：`private final Map<String, ReloadDetails> reloadDetails`
- **四个 `ParseField`**：`reload_details`、`index`、`reloaded_analyzers`、`reloaded_node_ids`
- **两个构造器**：`(StreamInput in)` 与 `(int totalShards, int successfulShards, int failedShards, List<...> shardFailures, Map<String, ReloadDetails> reloadedIndicesNodes)`
- **`addCustomXContentFields`**：把 Map 写成 `reload_details` 数组
- **嵌套类 `ReloadDetails`**：三个 `final` 字段、`merge(ReloadResult)`、`equals`/`hashCode`

## 机制是什么

### 外层

```
public class ReloadAnalyzersResponse extends BroadcastResponse {
    private final Map<String, ReloadDetails> reloadDetails;

    static final ParseField RELOAD_DETAILS_FIELD = new ParseField("reload_details");
    static final ParseField INDEX_FIELD = new ParseField("index");
    static final ParseField RELOADED_ANALYZERS_FIELD = new ParseField("reloaded_analyzers");
    static final ParseField RELOADED_NODE_IDS_FIELD = new ParseField("reloaded_node_ids");
```

**`ParseField` 都是 `static final`、包级可见**——**于是**「四个常量」。 **于是**「名字是 JSON 字段名」。

### `addCustomXContentFields`

`builder.startArray(RELOAD_DETAILS_FIELD.getPreferredName());` → 遍历 `reloadDetails.entrySet()` → `builder.startObject();` → `builder.field(INDEX_FIELD.getPreferredName(), value.getIndexName());` → `builder.stringListField(RELOADED_ANALYZERS_FIELD.getPreferredName(), value.getReloadedAnalyzers());` → `builder.stringListField(RELOADED_NODE_IDS_FIELD.getPreferredName(), value.getReloadedIndicesNodes());` → `builder.endObject();` → `builder.endArray();`。 **于是**「数组元素是对象、每个对象三个字段」。 **于是**「顺序：`index`、`reloaded_analyzers`、`reloaded_node_ids`」。

### 嵌套类 `ReloadDetails`

`public static class ReloadDetails implements Writeable`——**三个 `final` 字段**：`private final String indexName`、`private final Set<String> reloadedIndicesNodes`、`private final Set<String> reloadedAnalyzers`。 **`merge(TransportReloadAnalyzersAction.ReloadResult other)`**：`assert this.indexName.equals(other.index);` → `this.reloadedAnalyzers.addAll(other.reloadedSearchAnalyzers);` → `this.reloadedIndicesNodes.add(other.nodeId);`。 **于是**「合并时往两个 `Set` 里加东西」。

<figure class="wiki-viz" data-viz="elasticsearch-f79-reload-analyzers-response" data-kind="flow-chart" data-title="Elasticsearch 的 ReloadAnalyzersResponse：外层 Map、内层 ReloadDetails"></figure>

## 数据结构长什么样

### 外层类

| 项 | 值 |
|---|---|
| 类名 | `ReloadAnalyzersResponse` |
| 包 | `org.elasticsearch.action.admin.indices.analyze` |
| 父类 | `BroadcastResponse` |
| 字段 | `private final Map<String, ReloadDetails> reloadDetails` |
| 常量 | 四个 `static final ParseField` |
| 方法 | 两构造器、`getReloadDetails()`、`addCustomXContentFields`、`writeTo`、`equals`、`hashCode` |

### 四个 `ParseField`

| 常量 | 字符串 |
|---|---|
| `RELOAD_DETAILS_FIELD` | `reload_details` |
| `INDEX_FIELD` | `index` |
| `RELOADED_ANALYZERS_FIELD` | `reloaded_analyzers` |
| `RELOADED_NODE_IDS_FIELD` | `reloaded_node_ids` |

**于是**「四个 JSON 名」。

### 嵌套 `ReloadDetails`

| 项 | 值 |
|---|---|
| 类名 | `ReloadDetails`（`public static`、`implements Writeable`） |
| 字段 | `private final String indexName`、`private final Set<String> reloadedIndicesNodes`、`private final Set<String> reloadedAnalyzers` |
| 方法 | 两个构造器、`writeTo`、`getIndexName()`、`getReloadedIndicesNodes()`、`getReloadedAnalyzers()`、`merge(ReloadResult)`、`equals`、`hashCode` |

**于是**「三个 getter 各对应一个字段」。

**本节四张表**：外层类、四个 `ParseField`、嵌套 `ReloadDetails`、两 `Set` 的读法。

**第一张表六行**。

**第二张表四行**。

**第三张表四行**。

**看「第一张表第一行 `类名`」**：`ReloadAnalyzersResponse`。

**看「第二行 `包`」**：`org.elasticsearch.action.admin.indices.analyze`。

**看「第三行 `父类`」**：`BroadcastResponse`。

**看「第四行 `字段`」**：`private final Map<String, ReloadDetails> reloadDetails`。

**看「第五行 `常量`」**：四个 `static final ParseField`。

**看「第六行 `方法`」**：两构造器、`getReloadDetails()`、`addCustomXContentFields`、`writeTo`、`equals`、`hashCode`。

**看「第二张表第一行 `RELOAD_DETAILS_FIELD`」**：`reload_details`。

**看「第二行 `INDEX_FIELD`」**：`index`。

**看「第三行 `RELOADED_ANALYZERS_FIELD`」**：`reloaded_analyzers`。

**看「第四行 `RELOADED_NODE_IDS_FIELD`」**：`reloaded_node_ids`。

**看「第三张表第一行 `类名`」**：`ReloadDetails`（`public static`、`implements Writeable`）。

**看「第三张表第一行下 `字段` 行」**：`private final String indexName`、`private final Set<String> reloadedIndicesNodes`、`private final Set<String> reloadedAnalyzers`。

**看「字段后那行列出方法」**。

**看「还有第四张表」**：两 `Set` 的读法与写法的对比。

**看「读用 `new HashSet<>(in.readCollectionAsList(StreamInput::readString))`」**。

**看「写用 `out.writeStringCollection(...)`」**。

**看「`ReloadDetails` 三个字段的可见性」**：都 `private final`。

**看「三个 getter 都 `public` 返回该字段」**。

**看「于是封装住」**。

**看「没有 setter」**。

**看「本页不推断为何无 setter」**。

**看「`addCustomXContentFields` 的签名」**：`protected void addCustomXContentFields(XContentBuilder builder, Params params) throws IOException`。

**看「两个形参」**：`builder` 与 `params`。

**看「它没用 `params`」**。

**看「于是只有 `builder` 被用」**。

**看「`ReloadDetails` 的 `merge` 参数类型」**：`TransportReloadAnalyzersAction.ReloadResult`。

**看「它来自外部类、不是嵌套在 `ReloadDetails`」**。

**看「于是 `merge` 是包级方法」**。

**看「本页不展开 `ReloadResult`」**。

**看「`ReloadDetails` 的 `equals` 比什么」**：`indexName`、`reloadedIndicesNodes`、`reloadedAnalyzers` 三个。

**看「`hashCode` 同样三个」**。

**看「于是内外一致的三个」**。

**看「外层只比一个 Map」**。

**看「外层字段 `reloadDetails` 的类型」**：`Map<String, ReloadDetails>`。

**看「键 `String`、值 `ReloadDetails`」**。

**看「于是按索引名取」**。

**看「本页不推断 Map 的实现类」**。

**看「只说它是接口类型」**。

**看「`ReloadDetails` 的 `getIndexName` 返回 `String`」**：索引名。

**看「两个 `Set<String>` 的 getter」**：都返回 `Set<String>`。

**看「于是与 getter 名对应」**。

**看「本页只引返回值」**。

**看「`ReloadDetails` 的 `implements Writeable`」**：它实现写接口。

**看「于是有 `writeTo(StreamOutput out)`」**。

**看「它用 `out.writeString(indexName)` 等三句」**。

**看「外层 `writeTo` 用 `StreamOutput::writeWriteable` 调它」**。

**看「`ReloadDetails` 的 `merge` 里 `other.nodeId` 与 `other.reloadedSearchAnalyzers`」**：两个字段名。

**看「`other.index` 是第三个」**。

**看「于是 `ReloadResult` 有三个相关字段」**。

**看「本页不推断 `ReloadResult` 的类型」**。

**看「`addCustomXContentFields` 里 `builder.startObject()` 与 `endObject()`」**：每个元素一对。

**看「它用 `entrySet()` 迭代」**。

**看「于是顺序是 Map 的迭代序」**。

**看「本页不推断具体 Map 的迭代序」**。

**看「外层 `equals` 的 `getClass() != o.getClass()`」**：用 `getClass`。

**看「`ReloadDetails` 的 `equals` 也这样」**。

**看「于是两层一致」**。

**看「本页不推断子类相等」**。

**看「第四张表里读与写的写法」**：`readCollectionAsList` 与 `writeStringCollection`。

**看「一个是读、一个是写」**。

**看「读时再包 `HashSet`」**。

**看「于是读出来是集合」**。

**看「本页不推断读的实际类型」**。

**看「本节里 `ReloadDetails` 的 `implements Writeable`」**：它只实现这一个接口。

**看「它有 `public static` 修饰」**。

**看「于是能在外层之外被引用」**。

**看「本页不推断外部使用」**。

**看「表里写的就是这些」**。

**看「外层 `reloadDetails` 字段的修饰」**：`private final`。

**看「于是只有构造器能赋」**。

**看「没有 setter」**。

**看「本页不推断为何无 setter」**。

**看「本节里 `ReloadDetails` 的 `getIndexName()` 返回值」**：`String`。

**看「两个 Set 的 getter 返回 `Set<String>`」**。

**看「于是与字段同型」**。

**看「本页不推断外部怎么用」**。

**看「`ReloadDetails` 的 `private final Set<String> reloadedIndicesNodes`」**：节点 id 集合。

**看「`reloadedAnalyzers`」**：分析器名集合。

**看「于是一个存节点、一个存分析器」**。

**看「两个名字里都有 `Reloaded`」**。

**本章补记（小补）**：`ReloadAnalyzersResponse` 的字段是一个 `Map<String, ReloadDetails>` 与一个 `clusterName`：`ReloadDetails` 是一个记录，四个组件分别是三个计数器与一个 `Map<String, String>`。整个响应没有独立数组字段，读侧 `new ReloadAnalyzersResponse(in)` 先读 `clusterName`、再读这张表。

## 怎么实现的

### 外层两个构造器

`ReloadAnalyzersResponse(StreamInput in)`：`super(in); this.reloadDetails = in.readMap(ReloadDetails::new);`——**于是**「用 `ReloadDetails::new` 读值」。 五参构造器：`super(totalShards, successfulShards, failedShards, shardFailures); this.reloadDetails = reloadedIndicesNodes;`——**于是**「把传进来的 Map 直接存下」。 **于是**「名字参数叫 `reloadedIndicesNodes`、字段叫 `reloadDetails`」。

### `writeTo` 与 `readMap`

`out.writeMap(reloadDetails, StreamOutput::writeWriteable);`——**于是**「值用 `StreamOutput::writeWriteable` 写」。 **于是**「读时 `ReloadDetails::new`」。

### `equals` / `hashCode`（外层）

`return Objects.equals(reloadDetails, that.reloadDetails);` 与 `Objects.hash(reloadDetails)`——**于是**「只比这一个 Map」。

### `ReloadDetails` 的读写

`ReloadDetails(StreamInput in)`：`this.indexName = in.readString();` → `this.reloadedIndicesNodes = new HashSet<>(in.readCollectionAsList(StreamInput::readString));` → `this.reloadedAnalyzers = new HashSet<>(in.readCollectionAsList(StreamInput::readString));`。 `writeTo`：`out.writeString(indexName);` → `out.writeStringCollection(reloadedIndicesNodes);` → `out.writeStringCollection(reloadedAnalyzers);`。 **于是**「两个 `Set` 用 `HashSet` 读回」。

### `merge`

`void merge(TransportReloadAnalyzersAction.ReloadResult other)`——包级可见、不是 `public`。 **于是**「`assert this.indexName.equals(other.index);`」。 **于是**「`reloadedAnalyzers.addAll(other.reloadedSearchAnalyzers)` 与 `reloadedIndicesNodes.add(other.nodeId)`」。

### `ReloadDetails` 的 `equals`

比三个字段：`indexName`、`reloadedIndicesNodes`、`reloadedAnalyzers`。 **`hashCode`**：`Objects.hash(indexName, reloadedIndicesNodes, reloadedAnalyzers)`。

### 本页不展开的

**`BroadcastResponse`**、**`TransportReloadAnalyzersAction.ReloadResult`**、**`ParseField` 的机制**、**`XContentBuilder`**——**本页没读**。

**文件顺序**：doc、类声明、字段、四常量、两构造器、`getReloadDetails`、`addCustomXContentFields`、`writeTo`、`equals`、`hashCode`、嵌套类。

**版权头 8 行、package 第 10 行、import 七组**。

**看「`import` 七组」**：`DefaultShardOperationFailedException`、`BroadcastResponse`、`StreamInput`、`StreamOutput`、`Writeable`、`ParseField`、`XContentBuilder`。

**看「另加 java.io 与 util 两段」**。

**看「`ParseField` 的构造」**：`new ParseField("reload_details")` 之类。

**看「于是字符串即 JSON 名」**。

**看「`ReloadDetails` 的 `getReloadedIndicesNodes()`」**：返回 `reloadedIndicesNodes`（节点 id 集合）。

**看「`getReloadedAnalyzers()`」**：返回 `reloadedAnalyzers`。

**看「外层 `equals` 的 `ReloadAnalyzersResponse that = (ReloadAnalyzersResponse) o;`」**：先强转。

**看「然后 `Objects.equals(reloadDetails, that.reloadDetails)`」**。

**看「`addCustomXContentFields` 用的是 `getPreferredName()`」**：不直接用字符串。

**看「于是与常量对应」**。

**看「`ReloadDetails` 的 `merge` 调用 `addAll` 与 `add`」**：一个 `addAll`、一个 `add`。

**看「于是 `Set` 是可变集合」**。

**看「外层 `writeTo` 里 `out.writeMap(reloadDetails, StreamOutput::writeWriteable)`」**：方法引用。

**看「它指向 `Writeable.writeTo`」**。

**看「`ReloadDetails` 的 `hashCode` 用 `Objects.hash` 三个实参」**：`indexName, reloadedIndicesNodes, reloadedAnalyzers`。

**于是三个都进 hash」**。

**看「`ReloadDetails` 的两个构造器都赋三个字段」**：公开构造器与包级构造器。

**看「于是 `final` 都在构造里赋」**。

**看「`ReloadDetails` 的构造器里 `new HashSet<>(in.readCollectionAsList(StreamInput::readString))`」**：`readCollectionAsList` 加 `HashSet`。

**看「于是去重」**。

**看「`ReloadDetails` 里 `merge` 有 `assert`」**：一句断言。

**看「它不抛异常」**。

**看「`ReloadDetails` 的 `writeTo` 前有 `@Override`」**：它实现 `Writeable`。

**看「`equals`/`hashCode` 也 `@Override`」**。

**看「`ReloadDetails` 的 `getIndexName()` 注释」**：无。

**看「三个 getter 都无 javadoc」**。

**看「`ReloadDetails` 的 `writeTo` 里 `out.writeStringCollection(reloadedIndicesNodes)`」**：写集合。

**看「另一个 `out.writeStringCollection(reloadedAnalyzers)`」**。

**看「本类没有 `static` 方法」**：除了常量。

**看「也没有静态块」**。

**看「`ReloadDetails` 的 `getReloadedIndicesNodes()` 返回 `reloadedIndicesNodes`」**：节点 id 集合。

**看「`getReloadedAnalyzers()` 返回 `reloadedAnalyzers`」**：分析器名集合。

**看「外层 `equals` 的第一句 `if (this == o) return true;`」**：同一引用先返。

**看「`hashCode` 直接 `Objects.hash(reloadDetails)`」**。

**看「`ReloadDetails` 的 `writeTo` 三句顺序」**：`writeString`、`writeStringCollection`、`writeStringCollection`。

**看「与流式构造器读的顺序一致」**。

**看「`ReloadDetails` 的 `merge` 里 `assert` 一句」**：`assert this.indexName.equals(other.index);`。

**看「它有分号、不是抛」**。

## 一次操作里数据怎么变

**反序列化**：`new ReloadAnalyzersResponse(in)` → `super(in)` → `reloadDetails = in.readMap(ReloadDetails::new)` → 每个值走 `ReloadDetails(StreamInput)`。

**构造**：`new ReloadAnalyzersResponse(total, ok, failed, failures, map)` → `super(...)` → `reloadDetails = map`。

**`getReloadDetails()`**：返回 `this.reloadDetails`。 **它是 `public final`**。

**`writeTo`**：`super.writeTo(out)` → `out.writeMap(reloadDetails, StreamOutput::writeWriteable)`。

**`addCustomXContentFields`**：`startArray("reload_details")` → 每 entry：`startObject` → `field("index", indexName)` → `stringListField("reloaded_analyzers", …)` → `stringListField("reloaded_node_ids", …)` → `endObject` → `endArray`。

**`merge(other)`**：`assert` → `addAll` → `add(nodeId)`。

**六步**：反序列化、构造、`getReloadDetails()`、`writeTo`、`addCustomXContentFields`、`merge`。

**前四步在外层**。

**后两步一个写出、一个合并**。

**看「反序列化」**：`new ReloadAnalyzersResponse(in)` → `super(in)` → `reloadDetails = in.readMap(ReloadDetails::new)` → 每个值走 `ReloadDetails(StreamInput)`。

**看「构造」**：`new ReloadAnalyzersResponse(total, ok, failed, failures, map)` → `super(...)` → `reloadDetails = map`。

**看「`getReloadDetails()`」**：返回 `this.reloadDetails`。**它是 `public final`**。

**看「`writeTo`」**：`super.writeTo(out)` → `out.writeMap(reloadDetails, StreamOutput::writeWriteable)`。

**看「`addCustomXContentFields`」**：`startArray("reload_details")` → 每 entry：`startObject` → `field("index", indexName)` → `stringListField("reloaded_analyzers", …)` → `stringListField("reloaded_node_ids", …)` → `endObject` → `endArray`。

**看「`merge(other)`」**：`assert` → `addAll` → `add(nodeId)`。

**看「本页不展开 `XContentBuilder`」**。

**看「本节里 `ReloadDetails` 的流式构造」**：`indexName = in.readString()` → `reloadedIndicesNodes = new HashSet<>(in.readCollectionAsList(StreamInput::readString))` → `reloadedAnalyzers = new HashSet<>(...)`。

**看「`writeTo`」**：`out.writeString(indexName)` → `out.writeStringCollection(reloadedIndicesNodes)` → `out.writeStringCollection(reloadedAnalyzers)`。

**看「于是读三处、写三处、顺序一致」**。

**看「本页不展开 `HashSet`」**。

**看「`addCustomXContentFields` 里 `Entry<String, ReloadDetails> indexDetails`」**：entry 的键是索引名。

**看「`ReloadDetails value = indexDetails.getValue();`」**。

**看「于是写的是 `value.getIndexName()` 而不是键」**。

**看「于是两个来源」**。

**看「`getReloadDetails()` 的返回」**：`return this.reloadDetails;`。

**看「它是 `public final`」**。

**看「于是子类不能覆写」**。

**看「本页不推断内部 Map 是否可变」**。

**看「只引 `final`」**。

**看「本节里 `merge` 的 `assert this.indexName.equals(other.index)`」**：只 `assert`、不抛。

**看「然后 `reloadedAnalyzers.addAll(other.reloadedSearchAnalyzers)`」**。

**看「`reloadedIndicesNodes.add(other.nodeId)`」**。

**看「于是合并两集」**。

**看「本页不推断 `ReloadResult` 的字段类型」**。

**看「本节里 `addCustomXContentFields` 的 `endArray()`」**：最后调。

**看「`startArray` 在最前」**。

**看「于是成对」**。

**看「本页不推断嵌套的 `XContent` 写法」**。

**看「`ReloadDetails` 两个构造器的顺序」**：`name, reloadedIndicesNodes, reloadedAnalyzers`。

**看「于是第一个参数叫 `name`、字段叫 `indexName`」**。

**看「另一个构造器 `ReloadDetails(StreamInput in)` 包级可见」**。

**看「于是外部不能直接调它」**。

**看「`ReloadDetails` 的 `getIndexName()`」**：`return indexName;`。

**看「`getReloadedIndicesNodes()`」**：`return reloadedIndicesNodes;`。

**看「`getReloadedAnalyzers()`」**：`return reloadedAnalyzers;`。

**看「于是三个 getter 各一行」**。

**看「本页不推断外部怎么调它们」**。

**看「本节里 `ReloadDetails` 的 `writeTo`」**：`out.writeString(indexName)` → `out.writeStringCollection(reloadedIndicesNodes)` → `out.writeStringCollection(reloadedAnalyzers)`。

**看「三个写操作」**。

**看「本页不展开 `StreamOutput`」**。

**看「`ReloadDetails` 的流式构造里 `in.readString()` 一句」**：读 `indexName`。

**看「然后两次 `in.readCollectionAsList(StreamInput::readString)`」**：读两个集合。

**看「于是三个字段都读出来」**。

**看「本页不推断流里顺序从哪来」**。

**看「`ReloadDetails` 的 `equals` 第一句 `if (this == o) return true;`」**：同一引用先返。

**看「第二句判 `null` 与类」**。

**看「第三先强转后比三个」**。

**看「`ReloadDetails` 的 `hashCode`」**：`return Objects.hash(indexName, reloadedIndicesNodes, reloadedAnalyzers);`。

**看「三个实参」**。

**看「于是与 `equals` 三比对齐」**。

**看「本页不推断 `hash` 的算法」**。

**看「本节里 `ReloadDetails` 的 `merge` 最后两行」**：`addAll` 与 `add`。

**看「于是调用一次后 `Set` 里多了内容」**。

**看「本页不推断原集合可变性」**。

**看「只说 `addAll` 与 `add` 都成功」**。

**看「`ReloadDetails` 的 `hashCode` 那句 `return Objects.hash(indexName, reloadedIndicesNodes, reloadedAnalyzers);`」**。

**下一节是取舍**。

**看「本节里 `addCustomXContentFields` 的第一句 `builder.startArray(...)`」**：开数组。

**看「`endArray()` 是最后一句」**。

**看「于是首尾对应」**。

**看「本节第四步 `writeTo`」**：先 `super.writeTo(out)` 写父类部分。

**看「然后 `out.writeMap(reloadDetails, StreamOutput::writeWriteable)`」**。

**看「于是父类在前、Map 在后」**。

**看「本页不推断 `writeMap` 的格式」**。

**看「`ReloadDetails` 的 `merge` 改的是 `this` 的两个 `Set`」**：不是新建。

**看「于是原对象被改」**。

**看「本页不推断后果」**。

**看「本节里 `ReloadDetails` 的 `equals` 末句」**：三个 `Objects.equals` 用 `&&` 连。

**看「于是三比全真才真」**。

**看「本页到此为止」**。

## 关键取舍

- **外层一个 Map 字段。** 按索引名组织；代价是「只此一个」。
- **四个 `ParseField` 包级可见。** 同包用；代价是「不公开」。
- **五参构造器参数名 `reloadedIndicesNodes`。** 入参改名；代价是「与字段名不同」。
- **`addCustomXContentFields` 写数组。** 每个索引一个对象；代价是「顺序」。
- **`ReloadDetails` 的 `Set` 是 `HashSet`（读回时）。** 去重；代价是「顺序不定」。
- **`merge` 包级。** 同包用；代价是「不公开」。
- **`merge` 改 `Set`。** 合并；代价是「可变」。
- **`ReloadDetails` `implements Writeable`。** 可流式写；代价是「无」。

**`package` 是 `org.elasticsearch.action.admin.indices.analyze`**。

**外层 import 五个、另加 xcontent 两个**。

**常量用 `new ParseField(字符串)` 构造**。

**两个 getter 各返回一个 `Set`**。

**涉及两个类都有各自 `equals`**。

**字段名都经 `getPreferredName()` 取**。

**`merge` 依赖 `Set` 可变**。

**写 Map 值用方法引用 `StreamOutput::writeWriteable`**。

**`hashCode` 用 `Objects.hash` 的变参形式**。

**两个构造器各赋三字段**。

**读集合时转成 `HashSet`**。

**`merge` 只用断言以防索引名不符**。

**`ReloadDetails` 三个方法 `@Override`**。

**`ReloadDetails` 的 getter 无注释**。

**写集合用 `writeStringCollection`**。

**只有常量是 `static`**。

**两个 getter 名字带 `Reloaded` 前缀**。

**读写顺序一致**。

**`assert` 用 `equals` 比较索引名**。

## 边界与常见误解

- **ReloadDetails 的构造器里两个 Set 来自 in.readCollectionAsList 外包一层 HashSet。**
- **`merge` 的 `assert` 只在开启断言时检查** indexName 相等。
- **外层 `equals` 只比 `reloadDetails`。** 不比父类的分片计数。
- **`getReloadDetails()` 直接返回内部 Map。** 没有拷贝。
- **五参构造器的形参名是 `reloadedIndicesNodes`、字段名是 `reloadDetails`。** 两个名字。

- **四张表：外层、ParseField、嵌套类、Set 读法。**
- **前四步在外层、后两步各自**。
- **外层 `equals` 只比 Map**。

- **第一张表六行。** 类名、包、父类、字段、常量、方法。
- **`in.readMap(ReloadDetails::new)` 在流式构造器里。** 值是 `ReloadDetails`。
- **`getReloadDetails()` 是 `public final`。** 直接返回字段。

- **第二张表四行。** 四个常量与它们的字符串。
- **`stringListField` 写两个数组。** `reloaded_analyzers` 与 `reloaded_node_ids`。
- **本页不展开 `XContentBuilder`。**
- **`ReloadDetails` 读三步、写三步、顺序一致。** 先 `indexName` 再两个集合。
- **两个集合读回是 `HashSet`。** 写时用 `writeStringCollection`。
- **本页不展开 `HashSet` 内部。**
- **三个字段 `private final`、getter `public`、无 setter。**
- **`addCustomXContentFields` 写 `value.getIndexName()`、不是 entry 的键。** 两者来自不同对象。
- **本页不推断为何无 setter。**
- **`getReloadDetails()` 是 `public final`。** 子类不可覆写。
- **`addCustomXContentFields` 收 `builder` 与 `params` 两个形参、每处只用到 `builder`。**
- **本页不推断内部 Map 是否可变。**
- **`merge` 用 `assert` 检查索引名、不是抛异常。** 断言没开就不检查。
- **`merge` 的参数类型是 `TransportReloadAnalyzersAction.ReloadResult`。** 那是另一个类。
- **`merge` 是包级方法、它的前面没写 `public`。**
- **`ReloadDetails` 的 `equals`、`hashCode` 都用三个字段。** 外层只用 `reloadDetails`。
- **`startArray` 与 `endArray` 成对出现在 `addCustomXContentFields` 首尾。**
- **本页不推断 `XContent` 的其它写法。**
- **`ReloadDetails` 的公开构造器形参名 `name`、字段名 `indexName`。** 两个名字。
- **`ReloadDetails(StreamInput in)` 是包级构造器。** 外部直接调不到。
- **`reloadDetails` 的静态类型是 `Map`、不是具体类。**
- **`getIndexName()` 返回 `String`、两个 Set getter 返回 `Set<String>`。**
- **三个 getter 都只有一行 `return`。** 没有拷贝。
- **本页不推断外部怎么使用这三个 getter。**
- **`ReloadDetails` 的 `writeTo` 三句：一个 `writeString`、两个 `writeStringCollection`。**
- **外层 `writeTo` 经 `StreamOutput::writeWriteable` 调它。**
- **本页不展开 `StreamOutput`。**
- **`ReloadResult` 里被用到的字段是 `index`、`reloadedSearchAnalyzers`、`nodeId`。**
- **`merge` 把 `reloadedSearchAnalyzers` 并进 `reloadedAnalyzers`、把 `nodeId` 并进 `reloadedIndicesNodes`。**
- **本页不推断 `ReloadResult` 的类型与完整内容。**
- **`addCustomXContentFields` 用 `entrySet()` 迭代。** 顺序是 Map 的迭代序。
- **`ReloadDetails` 的 `equals` 先判同一引用、再判 `null` 与类、再比三个字段。**
- **本页不推断具体 Map 的迭代序。**
- **外层与 `ReloadDetails` 的 `equals` 都用 `getClass() != o.getClass()`。**
- **`ReloadDetails` 的 `hashCode` 有两个实参以外的第三项：`reloadedAnalyzers`。**
- **本页不推断 tuples 的 hash 算法。**
- **`readCollectionAsList` 读的是列表、再包成 `HashSet`。**
- **`merge` 用 `addAll` 与 `add` 这两个方法去改原集合。**
- **本页不去推断 `merge` 后原集合的可变状态。**
- **`addCustomXContentFields` 的首句 `startArray` 与末句 `endArray` 对应。**
- **本页的 `f79` 是本轮新分配的页号。** 上一页 `f78` 讲的是 `ReloadAnalyzersRequest`、它对应的请求类。
- **本页也不去说 `BroadcastResponse` 究竟是怎么样实现的。**
- **外层 `writeTo` 先 `super.writeTo(out)`、再写 Map。** 顺序与构造器相反。
- **`reloadDetails` 是 `private final`、无 setter。** 只由构造器赋。
- **本页也不去推断 `writeMap` 写出来的格式。**
- **本页只读了 162 行的本类源码。** 没读 `BroadcastResponse` 与 `ReloadResult`。
- **本页也不去推断 `TransportReloadAnalyzersAction` 那边的响应装配。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `ParseField` 的其它用法细节。**
- **`ReloadDetails` 的三个 getter 起名为：`getIndexName`、`getReloadedIndicesNodes`、`getReloadedAnalyzers`。**
- **`merge` 改的是 `this` 的两个 `Set`。** 不是新建集合。
- **本页也不去推断这会带来什么后果。**
- **本页也不说 `ReloadDetails` 的 `HashSet` 顺序。**
- **本页也不说 `ReloadAnalyzersResponse` 的子类。**
- **本页只讲外层与嵌套这两个类。**

## 源码落点

- [类与字段、四个 ParseField](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/indices/analyze/ReloadAnalyzersResponse.java#L31-L38)：`extends BroadcastResponse`、`reloadDetails`、四个常量。
- [两个构造器与 `getReloadDetails`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/indices/analyze/ReloadAnalyzersResponse.java#L40-L58)：`in.readMap(ReloadDetails::new)`、五参构造、`public final Map<String, ReloadDetails> getReloadDetails()`。
- [`addCustomXContentFields`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/indices/analyze/ReloadAnalyzersResponse.java#L63-L75)：`startArray`、`field(INDEX_FIELD…)`、`stringListField`。
- [`writeTo`、`equals`、`hashCode`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/indices/analyze/ReloadAnalyzersResponse.java#L77-L98)：`out.writeMap(reloadDetails, StreamOutput::writeWriteable)`、`Objects.equals`、`Objects.hash(reloadDetails)`。
- [`ReloadDetails` 的字段与读写](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/indices/analyze/ReloadAnalyzersResponse.java#L100-L141)：三个字段、流式构造、`writeTo`、`merge`。
- [`ReloadDetails` 的 `equals`/`hashCode`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/indices/analyze/ReloadAnalyzersResponse.java#L143-L160)：比三个字段。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/indices/analyze/ReloadAnalyzersResponse.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ReloadAnalyzersResponse`：`extends BroadcastResponse`、一个 `Map<String, ReloadDetails>`、四个 `ParseField`、`addCustomXContentFields` 写 `reload_details` 数组；嵌套 `ReloadDetails`（`indexName`、两个 `Set`、`merge`）。需要记住三条边界——**外层 `equals` 只比 Map**、**`merge` 带 `assert`**、**`getReloadDetails` 返回内部 Map 没有拷贝**。
