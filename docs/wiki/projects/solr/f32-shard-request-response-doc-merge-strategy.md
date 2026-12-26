---
project: solr
feature: shard-request-response-doc-merge-strategy
title: "分布式搜索的四个小类型：分片请求的十六个用途位掩码、回传的响应对象为什么不能实现 equals、一个按 id 判等的分片文档、以及按代价排序的可插拔合并策略"
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/handler/component/ShardRequest.java
    symbols: [ShardRequest, ALL_SHARDS, PURPOSE_PRIVATE, PURPOSE_GET_TERM_DFS, PURPOSE_GET_TOP_IDS, PURPOSE_REFINE_TOP_IDS, PURPOSE_GET_FACETS, PURPOSE_REFINE_FACETS, PURPOSE_GET_FIELDS, PURPOSE_GET_HIGHLIGHTS, PURPOSE_GET_DEBUG, PURPOSE_GET_STATS, PURPOSE_GET_TERMS, PURPOSE_GET_TOP_GROUPS, PURPOSE_GET_MLT_RESULTS, PURPOSE_REFINE_PIVOT_FACETS, PURPOSE_SET_TERM_STATS, PURPOSE_GET_TERM_STATS, purpose, shards, params, responses, actualShards, nodeName, coreNodeName, coreName, headers, toString, toHexString]
  - path: solr/core/src/java/org/apache/solr/handler/component/ShardResponse.java
    symbols: [ShardResponse, req, shard, nodeName, shardAddress, rspCode, exception, rsp, getException, getShardRequest, getSolrResponse, getShard, getNodeName, setShardRequest, setSolrResponse, setShard, setException, setResponseCode, setNodeName, getShardAddress, setShardAddress, toString]
  - path: solr/core/src/java/org/apache/solr/handler/component/ShardDoc.java
    symbols: [ShardDoc, shard, shardAddress, orderInShard, id, sortFieldValues, positionInResponse, scoreDependentFields, consumeScoreDependentFields, equals, hashCode, toString, FieldDoc]
  - path: solr/core/src/java/org/apache/solr/handler/component/MergeStrategy.java
    symbols: [MergeStrategy, merge, mergesIds, handlesMergeFields, handleMergeFields, getCost, MERGE_COMP]
---

# 分布式搜索的四个小类型：分片请求的十六个用途位掩码、回传的响应对象为什么不能实现 equals、一个按 id 判等的分片文档、以及按代价排序的可插拔合并策略

## 先讲个场景

一次分布式查询要发很多分片请求。每个请求要说清「我要你干哪几样活」——**取 top id、取字段、取高亮、取 facet**……它们能被捆在同一个请求里。

**于是「用途」不是枚举，是一个整数位掩码。**

而分片回来的东西、以及合并时的文档与策略，各是一种小类型。


第二层麻烦在**「回来的东西边收边被填」**：一个 `ShardResponse` 从构造到填完之间**会被当键放进地图**——**于是它不能在填的过程中「变身份」。**

第三层是**「合并不了怎么办」**：需要一个可插拔的合并策略。

第四条更细：**「同一个文档在不同分片里各有一条记录，合并时要认出它们是同一篇」**——这要靠 `id`。

这四个小类型各据一个角落。

它们都是**请求与响应路径上的小对象**。

每个都短，每个都被别处用到。

下面逐个看它们的特点。
## 一句话职责

`ShardRequest` 持 `purpose`（一个 `int` 位掩码）、`shards`、`params`、`responses` 等字段；`ShardResponse` 是一个 `final` 类、七字段带 `volatile` 的若干个、**注释明确禁止给它实现 `equals`/`hashCode`**；`ShardDoc` 继承 `FieldDoc`、按 `id` 判等；`MergeStrategy` 是一个接口、带 `getCost` 与一个按它排序的比较器。

## 机制是什么

### 十六个用途，各占一位

```
PURPOSE_PRIVATE = 0x01;
PURPOSE_GET_TERM_DFS = 0x02;
PURPOSE_GET_TOP_IDS = 0x04;
PURPOSE_REFINE_TOP_IDS = 0x08;
PURPOSE_GET_FACETS = 0x10;
PURPOSE_REFINE_FACETS = 0x20;
PURPOSE_GET_FIELDS = 0x40;
PURPOSE_GET_HIGHLIGHTS = 0x80;
PURPOSE_GET_DEBUG = 0x100;
PURPOSE_GET_STATS = 0x200;
PURPOSE_GET_TERMS = 0x400;
PURPOSE_GET_TOP_GROUPS = 0x800;
PURPOSE_GET_MLT_RESULTS = 0x1000;
PURPOSE_REFINE_PIVOT_FACETS = 0x2000;
PURPOSE_SET_TERM_STATS = 0x4000;
PURPOSE_GET_TERM_STATS = 0x8000;
```

**十六个常量，从 `0x01` 一路左移到 `0x8000`（2 的 15 次方）。** 于是 `purpose` 这个 `int` 的**低 16 位**每一位对应一项目标。

**三条「成对」读起来最清楚**：

| 取 | 精修 |
|---|---|
| `PURPOSE_GET_TOP_IDS` | `PURPOSE_REFINE_TOP_IDS` |
| `PURPOSE_GET_FACETS` | `PURPOSE_REFINE_FACETS`（另有 `PURPOSE_REFINE_PIVOT_FACETS`） |
| `PURPOSE_GET_TERMS` | `PURPOSE_GET_TOP_GROUPS` 等 |

**「取」与「精修」各占一位**——于是「第一轮只取候选、第二轮精修」可以用两个不同的掩码表示。

**而 `PURPOSE_PRIVATE` 是第一位**——它标的是一个「私有请求」（不广播给别的组件改）。

**`ALL_SHARDS` 是 `null`**（`public static final String[] ALL_SHARDS = null;`）——**「所有分片」用一个空引用表示**，与 `shards` 字段的注释「null for all」呼应。

<figure class="wiki-viz" data-viz="solr-f32-shard-request-purpose-mask" data-kind="flow-chart" data-title="一个分片请求的位掩码：一趟里带哪几种活"></figure>

### `ShardResponse` 为什么不能实现 `equals`

```
public final class ShardResponse {
    // WARNING: this class is used as a key in a map and is modified during that period.
    // Do not implement equals() or hashCode() without considering impact on
    // HttpShardHandler.responseFutureMap
```

**那段警告说得很直**：它被当作地图的键、**而且在那期间会被修改**。**若实现了 `equals`/`hashCode`、键的哈希就会在放进地图之后变化**——于是那个地图再也找不到它。

**七个字段里有四个带 `volatile`**：`shardAddress`、`rspCode`、`exception` 与……**在跨线程写它**（这正好与「边放边改」那条警告对应）。

**而 `ShardResponse` 没有 `equals`/`hashCode`**——**于是它按对象身份判等**，一条响应在「被回填」的过程中身份不变。**这条是该类设计上最要紧的一处。**

### `ShardDoc` 按 `id` 判等

```
@Override public boolean equals(Object o) {
    if (this == o) return true;
    if (!(o instanceof ShardDoc shardDoc)) return false;
    return Objects.equals(id, shardDoc.id);
}
@Override public int hashCode() { return id != null ? id.hashCode() : 0; }
```

**它与 `ShardResponse` 正好相反**：**有 `equals`/`hashCode`**、判据是那个 `id`（那个 `uniqueKey` 字段）。**于是同一篇文档在多个分片里各有一条 `ShardDoc`，按 `id` 会被视为同一个。**

**`Statement Pattern` 用的 `instanceof` 模式匹配**（`instanceof ShardDoc shardDoc`）——是较新的 Java 语法。

**而 `FieldDoc` 是 Lucene 的类、它自己也有 `equals`**——这里**覆写了它**，改判据为 `id`。**于是 Lucene 那边按 doc 判等的语义在这个子类里不再成立。**

<figure class="wiki-viz" data-viz="solr-f32-shard-doc-identity" data-kind="matrix-grid" data-title="两种判等：按对象身份、按 id"></figure>

### `MergeStrategy`：一个带代价的接口

```
int getCost();
Comparator<MergeStrategy> MERGE_COMP = Comparator.comparingInt(MergeStrategy::getCost);
```

**接口里有一个静态的 `Comparator` 字段**（`MERGE_COMP`）——**定义一个「按 `getCost` 排序」的比较器，供调用方直接用**。

**注释说「Lower costs are applied first」**——**代价越低的先应用**。

**四个方法各回答一个问题**：

| 方法 | 回答什么 |
|---|---|
| `merge(rb, sreq)` | 本次分布式结果怎么合 |
| `mergesIds()` | 你是不是「合并 id」的那类 |
| `handlesMergeFields()` | 你是否要自定义处理合并字段 |
| `handleMergeFields(rb, searcher)` | 自定义处理合并字段怎么做（可抛 `IOException`） |

**`mergesIds` 返回的是布尔**——**它让框架知道「这个策略有没有自己管 id 的合并」**，从而决定是否还要跑默认的合并。**这是一条「自描述」的做法**：策略自己说「我管哪些」。


把这两层放在一起看，这一页的主题是**「分布式搜索里四个在边界上的小对象」**：请求带掩码、响应靠身份、文档靠 id、策略靠代价。

`ShardDoc` 的 `shardAddress` 与 `ShardResponse` 的 `shardAddress` 是同一个概念——**「这个响应/文档来自哪个分片地址」**。

`ShardDoc` 的 `equals` 只比 `id`——**不看 `shard`**。**于是同一篇文档在两个分片上各一条、它们被当作相等。**

`ShardRequest` 里那个 `responses` 是 `List<ShardResponse>` 的 `ArrayList`——**每条请求攒它自己的响应**。
## 数据结构长什么样

### `ShardRequest` 的字段：哪些可能为 null

| 字段 | 可能为 null？ |
|---|---|
| `purpose` | 不是（`int`） |
| `shards` | 是，null 表示所有分片 |
| `params` | — |
| `responses` | 不是（初始为空列表） |
| `actualShards` | 由框架填 |
| `nodeName` / `coreNodeName` / `coreName` | 注释写「may be null」 |
| `headers` | 注释写「may be null」 |

**六个字段不保证非空**——**它们要么由调用方给、要么由框架后填**。**而 `responses` 的初始值是 `new ArrayList<>()`**（不是 null）。

**`actualShards` 的注释是「actual shards to send the request to, filled out by framework」**——**它与 `shards` 是两回事**：一个是「想发给谁」、一个是「实际发给谁」（后者是框架解析后填的）。

### `ShardDoc` 的三层位置字段

| 字段 | 含义 |
|---|---|
| `orderInShard` | 这篇文档在本分片结果里的位置 |
| `positionInResponse` | 它在合并后响应列表里的位置 |
| `sortFieldValues` | 那个分片所有文档的排序值；这一篇的在 `orderInShard` 位 |

**三个位置各有各的参照系**——分片内的、合并后的、以及「排序值的下标」。**`orderInShard` 的注释说它还能「short-circuit comparisons if the shard is equal」**——**同一个分片的两篇文档，直接比这个位置就行。**

### `ShardDoc` 的 `scoreDependentFields` 默认是空映射

```
public Map<String, Object> scoreDependentFields = Map.of();
```

**字段带初值 `Map.of()`（空映射）**——于是「没有与分数相关的字段」不需要特判。**`consumeScoreDependentFields`** 在这个函数里：若 `returnRawScore` 为真，consumer 接受 `SolrReturnFields.SCORE` 与 `score`；再把 `scoreDependentFields` 里每项喂给 consumer。


### 三个文档侧字段与它们的来源

`ShardDoc` 的 `sortFieldValues` 是 `NamedList<List<Object>>`——**一个「名字到值列表」的结构**。**注释说它是「那个分片里所有文档的排序值」、这一篇的值在 `orderInShard` 位上。**

**这条「整个分片的排序值都带回来」让合并时不用再问一次分片**——代价是单条 `ShardDoc` 挂着整个分片的排序数据。

### `ShardDoc` 还有 `shardAddress`（带 TODO）

`shardAddress` 那个字段后面写着 `// TODO`——**它的用途还没定**。与 `shard`（分片名）分开存。

### `ShardDoc` 的字段全是 `public`

**它们没有访问器、也没有 `private`**——与 `ShardRequest` 一样是「未定型」的状态。**于是子类或另一个类能直接读写。**

`ShardRequest` 没有构造器（用默认那个）——**所有字段靠赋值得来**。

`MergeStrategy` 是一个接口、不是类——**于是任何对象都能实现它**。它的方法都是 `public`（接口里写不写都一样）。

### 两类对象的「可变」程度

`ShardRequest` 的字段全部 `public`、可直接改；`ShardResponse` 的字段 `private`、靠 getter/setter；`ShardDoc` 的字段 `public`。**三者的封装程度不同**——这是它们在演化里的不同阶段。

**`ShardDoc` 分成三层位置：分片内、合并后、排序值下标。**

`ShardRequest` 还有 `coreNodeName`、`coreName` 两个名字字段——**它们是「哪个核」的标识**。

**`headers` 是一个 `Map<String, String>`、可能为 null**。

`headers` 也可能为 null。

**`actualShards` 与 `shards` 是两份名单。**

**这份名单在框架解析之后才定下来**。

两者不是同一份。

**它是框架填写的实际名单。**
## 怎么实现的

### `ShardRequest.toString` 用十六进制打用途

```
return "ShardRequest:{params=" + params + ", purpose=" + Integer.toHexString(purpose) + ", nResponses =" + responses.size() + "}";
```

**`purpose` 用 `Integer.toHexString` 打**——于是它显示成十六进制**（比如 `0x40004` 这种）。**因为它是位掩码，十六进制更好读**：每一位对应什么一眼能看出。

**但 toString 只打总数、不打「哪几位被置了」**——要看它就得自己把它转成二进制再对照那十六个常量。

**而 `ShardRequest` 的注释第一行是「// todo... when finalized make accessors」**——**字段全是 `public`、还没有访问器**。这是一个「还没定型」的类。

### `ShardDoc` 的 `toString` 打六个字段

**`id`、`score`、`shard`、`orderInShard`、`positionInResponse`、`sortFieldValues`**——**不打 `shardAddress` 与 `scoreDependentFields`**。

### `ShardDoc` 的构造：`super(-1, score, fields)`

```
public ShardDoc(float score, Object[] fields, Object uniqueId, String shard) {
    super(-1, score, fields);
    ...
}
```

**`FieldDoc` 的构造器第一个参数是 `doc`（文档号）**——这里写 `-1`。**那是一个「没有本地 doc 号」的占位**——`ShardDoc` 是合并期的对象、本就没有 Lucene 的内部 doc 号。

**另一个构造器 `ShardDoc()` 调 `super(-1, Float.NaN)`**——**分数是 `NaN`**，作为「还没算出来」的占位。**那条 `NaN` 不会参与任何排序**（比较时总是假、于是落在两边）。


`MergeStrategy` 的文档第一句就是「defines custom merge logic for distributed searches」——**一个可插拔的合并策略**。

`ShardDoc` 的 `scoreDependentFields` 会在 `consumeScoreDependentFields` 里被 `forEach`——**`BiConsumer` 两个参数正好是「键与值」**。

`ShardRequest` 第 22 行那个 `ALL_SHARDS` 是 `String[]` 而 `null`——**它存在的用途是「给一个名字可引用」——语义上它就是「所有」。**
## 一次操作里数据怎么变

设 `QueryComponent` 造一个主请求：`sreq.purpose = ShardRequest.PURPOSE_GET_TOP_IDS`（即 `0x04`）。若「一趟走完」这个开关为真，它会追加 `PURPOSE_GET_FIELDS`（`0x40`）——**于是 `purpose` 变成 `0x44`。**

**注意 `0x44` 是两个位都被置上**：一个说「取 top id」、一个说「取字段」。**这不是相加、是「或」**——而那个数的十六进制显示是 `44`。

分片回来：`ShardResponse` 被填好（`setSolrResponse`、`setShardAddress` 等）——**它自始至终是那一个对象、身份不变**。响应加进 `rsp.getShardRequest().responses` 这个列表。

合并时：每篇文档变成一条 `ShardDoc`（`id` 是那个 uniqueKey）。**两条 `ShardDoc` 若 `id` 相同，`equals` 为真**——于是那个把「重复文档」当同一件事的逻辑（比如去重、去找它）就成立。

若配置了两个 `MergeStrategy`：`MERGE_COMP`（按 `getCost` 升序）把它们排序——**代价低的先跑。** 一个返回 `mergesIds() == true` 的策略会自己把 id 合了、框架就不再重复合。


第六条是「一条 `ShardDoc` 的 `id` 为 0（假值）但另一条也是 0」：`Objects.equals(0, 0)` → 真——**判等仍成立**（`id` 是 `Object`、装在 `Integer` 里）。

第七条是「`hashCode` 遇到 `id` 为 null」：返回 0——**这条空值分支是显式写的**。

第八条是「`consumeScoreDependentFields` 的 `returnRawScore` 为假」：**不喂 score**；只剩 `scoreDependentFields` 里那些。**若映射也空，consumer 一个也不被调。**

第九条是「同一个 `purpose` 里同时有 `PURPOSE_PRIVATE` 与别的一起」：**它占 `0x01` 这一位、与别的位可以并存**——只是 `addRequest` 对它另眼相待（不广播）。

第十条是「`ShardResponse` 的 `setShardRequest` 被调用」：它把 `req` 设成那个请求——**`ShardResponse` 与它属于哪个请求的关系因此是双向的**（请求里那个 `responses` 列表也指回它）。

第十一条是「`MergeStrategy` 的 `getCost` 返回相同值的两个策略」：比较器把它们视为相等、顺序取决于排序的稳定性——**这条是「代价相同者次序不定」**。

第十二条是「一个策略的 `handlesMergeFields()` 返回假、但 `merge()` 里仍去动字段」：**框架不会拦它**——这三个方法之间的一致性靠实现者自己保证。

第十三条是「`ShardDoc` 的 `scoreDependentFields` 为空」：`consumer` 只可能被喂 `score`（若那个开关为真）。**那条 `isEmpty()` 的检查就是为避免对空映射 `forEach`。**

第十四条是「`ShardDoc` 的 `positionInResponse` 被设」：**框架在合并后填那一个值。**

第十五条是「`ShardDoc` 从某个分片回来、又被放进合并列表」：位置由分片内变到合并后。

第十六条是「`ShardRequest` 的 `params` 被改」：**它是 `ModifiableSolrParams`——可改的**，限额之类的逻辑会改它。
## 关键取舍

- **用途用位掩码。** 一个请求能带多种用途；代价是「哪些组合合法」没有类型保证。
- **`ALL_SHARDS` 是 `null`。** 与字段的「null 表示所有」一致；代价是「所有分片」与「没设」不可区分。
- **`ShardRequest` 字段 `public`、还没访问器。** 直接易用；代价是注释里那句 todo 都还没做。
- **`ShardResponse` 不实现 `equals`。** 以对象身份做地图键、可被回填；代价是它按身份比较（两份同内容的响应不相等）。
- **其四个字段带 `volatile`。** 跨线程可见；代价是「不可变」无从谈起。
- **`ShardDoc` 覆写 `FieldDoc` 的 `equals`。** 按 `id` 判等；代价是 Lucene 那边按 doc 判等的语义丢了。
- **`ShardDoc` 的「没有分数」用 `NaN`。** 占位；代价是使用它的比较必须能处理 `NaN`。
- **`MergeStrategy` 带静态比较器。** 调用方直接用；代价是「代价」这一概念只由那个 `getCost` 整数承载。


八条取舍的共同背景是**这是一段分布式搜索的协议代码**：它要横跨网络、被序列化、被多线程填。于是「掩码」「身份判等」「`volatile`」都是在这种约束下选出来的。

另有一条：`ShardResponse` 的多个字段带 `volatile`，**于是它们不是那种「构造完就定」的对象**——这与它「边收边填」的用法一致。
## 边界与常见误解

- **`ALL_SHARDS` 是 `null`。** 不是空数组。
- **`ShardResponse` 没有 `equals`。** 按对象身份比较（这是有意为之）。
- **`ShardDoc` 按 `id` 判等。** 覆写了 `FieldDoc` 的 `equals`。
- **`ShardDoc` 的 `super(-1, ...)` 是「没有本地 doc 号」的占位。** 不是真的文档号。
- **`ShardDoc()` 的分数是 `NaN`。** 占位。
- **`MERGE_COMP` 是按 `getCost` 升序。** 代价低的先应用。
- **`purpose` 的 `toString` 是十六进制。** 不是名字列表。

- **`id` 为 null 的 `ShardDoc` 的 `hashCode` 是 0。** 显式分支。
- **`returnRawScore` 为假就不喂 score。** 只有 `scoreDependentFields` 可能被喂。
- **`PURPOSE_PRIVATE` 能与别的位并存。** 它只占 `0x01` 一位。
- **`ShardResponse` 与它的请求互相引用。** `req` 字段与 `responses` 列表。
- **`ShardRequest` 的 `toString` 只打一个总数。** 不是被置位的清单。
- **`getCost` 相同的策略次序不稳定。** 比较器只看那一个整数。
- **`handlesMergeFields` 与 `merge` 的一致性靠实现者。** 没有任何检查。
- **`id` 相同但分片不同的两条 `ShardDoc` 相等。** `equals` 不看 `shard`。
- **`scoreDependentFields` 空时就不 `forEach`。** 那条 `isEmpty()` 检查。
- **`ShardRequest` 与 `ShardDoc` 的字段是 `public`、`ShardResponse` 是 `private`。** 封装程度不同。
- **`responses` 是一个普通的 `ArrayList`。** 每条请求攒自己的响应。
- **`params` 是可改的 `ModifiableSolrParams`。** 不是只读。
- **`ShardDoc` 的三种位置各有参照系。** 分片内、合并后、排序值下标。
- **`coreNodeName`/`coreName` 可能为 null。** 注释写明。
- **`ShardRequest` 的纪元是「未定型」。** 它的注释里还没有访问器。
- **一个 `ShardResponse` 的 `exception` 可以为 null。** `toString` 里专门判断了。
- **`ShardDoc` 的 `id` 是从 `uniqueId` 复制来的。** 构造器里 `this.id = uniqueId`。
- **`MergeStrategy` 的 `merge` 返回 void。** 结果写在 `rb` 上。
- **`ShardRequest` 的字段几乎全是 `public`。** 没有 getter。
## 源码落点

- [十六个用途常量与六个字段](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/ShardRequest.java#L22-L70)：`PURPOSE_PRIVATE = 0x01` 到 `PURPOSE_GET_TERM_STATS = 0x8000`、`ALL_SHARDS = null`、`shards`/`params`/`responses`/`actualShards`/`nodeName` 等字段的注释。
- [`toString` 的十六进制用途](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/ShardRequest.java#L72-L84)：`Integer.toHexString(purpose)`、那段「todo when finalized make accessors」。
- [`ShardResponse` 的警告与 `volatile` 字段](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/ShardResponse.java#L21-L32)：WARNING 三行注释、`volatile String shardAddress`、`volatile int rspCode`、`volatile Throwable exception`。
- [`ShardResponse` 的访问器成对](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/ShardResponse.java#L54-L88)：`get*` 与 `set*`、`setShard` 等包可见的私有设置器。
- [`ShardDoc` 的位置字段与 `scoreDependentFields`](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/ShardDoc.java#L27-L57)：`orderInShard` 注释、`positionInResponse`、`Map.of()` 空映射。
- [`ShardDoc` 的两个构造器与 `consumeScoreDependentFields`](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/ShardDoc.java#L59-L75)：`super(-1, score, fields)`、`super(-1, Float.NaN)`、`scoreDependentFields.forEach(consumer)`。
- [`equals`/`hashCode` 按 `id`](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/ShardDoc.java#L77-L86)：`instanceof ShardDoc shardDoc`、`Objects.equals(id, shardDoc.id)`。
- [`MergeStrategy` 的五个方法与比较器](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/MergeStrategy.java#L34-L51)：`merge`、`mergesIds`、`handlesMergeFields`、`handleMergeFields`、`getCost` 与 `Comparator.comparingInt(MergeStrategy::getCost)`。

## 参考

- [Apache Solr 源码仓库](https://github.com/apache/solr)：`solr/core/src/java/org/apache/solr/handler/component/` 下的 `ShardRequest.java`、`ShardResponse.java`、`ShardDoc.java`、`MergeStrategy.java`，本页所有符号的出处。
- [Java `Object.hashCode` 文档](https://docs.oracle.com/en/java/javase/17/docs/api/java.base/java/lang/Object.html)：本页只用它确认「对象在用作哈希键期间其哈希不应变化」这条契约。

## 与主核 / AI 的关系

这是分布式搜索里四个协作的小类型：一个带位掩码的请求、一个故意不实现 `equals` 的响应、一个按 id 判等的文档、一个按代价排序的策略接口。需要记住的三条边界是——`ShardResponse` 不实现 `equals` 是为了「它能当地图键又会被回填」、`ShardDoc` 覆写了 `FieldDoc` 的判等使其按 `id` 走、以及 `ALL_SHARDS` 是 `null` 而不是空数组。把第二条当成「还是按 doc 判等」，会在同一 `id` 的重复文档上得到一个「不相等」的结果。
