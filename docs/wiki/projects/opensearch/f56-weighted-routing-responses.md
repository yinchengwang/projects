---
project: opensearch
feature: weighted-routing-responses
title: "加权路由的三个响应：ClusterPutWeightedRoutingResponse 与 ClusterDeleteWeightedRoutingResponse 都 extends AcknowledgedResponse（只有 acknowledged 布尔）；ClusterGetWeightedRoutingResponse extends ActionResponse 并实现 ToXContentObject——带 weightedRouting、version 与 discoveredClusterManager 三个字段，writeTo 与 toXContent 都按「weightedRouting 非空才写」分支"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/put/ClusterPutWeightedRoutingResponse.java
    symbols: [ClusterPutWeightedRoutingResponse, AcknowledgedResponse, PublicApi, StreamInput, IOException, boolean, acknowledged]
  - path: server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/delete/ClusterDeleteWeightedRoutingResponse.java
    symbols: [ClusterDeleteWeightedRoutingResponse, AcknowledgedResponse, PublicApi, StreamInput, StreamOutput, IOException, boolean, acknowledged, writeTo]
  - path: server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/get/ClusterGetWeightedRoutingResponse.java
    symbols: [ClusterGetWeightedRoutingResponse, ActionResponse, ToXContentObject, PublicApi, WEIGHTS, DISCOVERED_CLUSTER_MANAGER, weightedRouting, version, discoveredClusterManager, getWeightedRouting, getVersion, getDiscoveredClusterManager, weights, writeTo, toXContent, fromXContent, XContentBuilder, XContentParser, StreamInput, StreamOutput, WeightedRoutingMetadata, Double, Map, HashMap, Boolean]
---

# 加权路由的三个响应：ClusterPutWeightedRoutingResponse 与 ClusterDeleteWeightedRoutingResponse 都 extends AcknowledgedResponse（只有 acknowledged 布尔）；ClusterGetWeightedRoutingResponse extends ActionResponse 并实现 ToXContentObject——带 weightedRouting、version 与 discoveredClusterManager 三个字段，writeTo 与 toXContent 都按「weightedRouting 非空才写」分支

## 先讲个场景

OpenSearch 的**加权路由**（weighted round-robin）有三个动作：**改权重（put）、删权重（delete）、读权重（get）**。 **每个动作都有一个响应类**。 **前两个只回「确认了没」**、**第三个要把权重数据带回来**。 **这一页看这三个响应类的最小形状。**


OpenSearch 的加权路由（weighted round-robin）有三个动作：改权重（put）、删权重（delete）、读权重（get）。

**每个动作都有一个响应类。**

**前两个只回「确认了没」**、**第三个要把权重数据带回来**。

**这一页看这三个响应类的最小形状。**

**「weighted routing」**——**于是**它与「按权重路由」有关，**具体怎么加权本页不展开。**

**这些类都标了 `@PublicApi(since = "2.4.0")`**——**于是**它们是 2.4.0 起的公开 API。

**于是**客户端能依赖它们。

**再补一句**：**这三个响应类都在 `weighted` 目录的 put/get/delete 三个子目录下**。

**下面进入正文。**

**一句话**：**三个响应的类，两个只确认、一个带数据回来。**

**下面逐节看。**

**再补一点**：**get 响应那个 163 行的文件**——**大部分篇幅是序列化与解析那一堆代码，很长**。

**再加一句**：**这三个响应类都带着 `@PublicApi` 注解**——**于是**它们是能被外部使用的公开类型。

**下面进正文。**
## 一句话职责

- **`ClusterPutWeightedRoutingResponse extends AcknowledgedResponse`**——**两个构造器**（`boolean acknowledged` 与 `StreamInput`）。 **只有 `acknowledged`**。
- **`ClusterDeleteWeightedRoutingResponse extends AcknowledgedResponse`**——同形，**但 `StreamInput` 构造器不带 `public`**、**并覆写了 `writeTo`（只调 `super`）**。
- **`ClusterGetWeightedRoutingResponse extends ActionResponse implements ToXContentObject`**——**三个字段** `weightedRouting`、`version`、`discoveredClusterManager`；**`writeTo`、`toXContent`、`fromXContent` 都有**。

## 机制是什么

### 两个确认响应

```
public class ClusterPutWeightedRoutingResponse extends AcknowledgedResponse {
    public ClusterPutWeightedRoutingResponse(boolean acknowledged) { super(acknowledged); }
    public ClusterPutWeightedRoutingResponse(StreamInput in) throws IOException { super(in); }
}
```

**一个布尔 `acknowledged`**——**于是**「改权重的响应只说『我确认了』」。 **`@PublicApi(since = "2.4.0")`**——**于是**这是公开 API。 **读响应的构造器收 `StreamInput`**——**于是**能从字节流恢复。

```
public class ClusterDeleteWeightedRoutingResponse extends AcknowledgedResponse {
    ClusterDeleteWeightedRoutingResponse(StreamInput in) throws IOException { super(in); }
    public ClusterDeleteWeightedRoutingResponse(boolean acknowledged) { super(acknowledged); }

    @Override
    public void writeTo(StreamOutput out) throws IOException {
        super.writeTo(out);
    }
}
```

**同是 `AcknowledgedResponse` 的子类**——**于是**也只有一个布尔。 **两个差别**：**`StreamInput` 构造器是包内可见**（没有 `public`），**且它覆写了 `writeTo`——里面只调 `super.writeTo(out)`**。

### 那个带数据的响应

```
public class ClusterGetWeightedRoutingResponse extends ActionResponse implements ToXContentObject {
    private static final String WEIGHTS = "weights";
    private long version;
    private final Boolean discoveredClusterManager;
    private static final String DISCOVERED_CLUSTER_MANAGER = "discovered_cluster_manager";
    private final WeightedRouting weightedRouting;
    ...
}
```

**五个成员**：**两个字符串常量（`weights`、`discovered_cluster_manager`）、一个 `long version`、一个 `Boolean discoveredClusterManager`、一个 `WeightedRouting weightedRouting`**。 **「`discoveredClusterManager` 是 `Boolean` 而不是 `boolean`」**——**于是**它可以为 `null`、**所以 `writeTo` 里用 `writeOptionalBoolean`**。

**三个取值方法**：**`getWeightedRouting()`、`getVersion()`、`getDiscoveredClusterManager()`**，**外加 `weights()`**——**于是**外部能读这几样。

### `writeTo` 的分支

```
@Override
public void writeTo(StreamOutput out) throws IOException {
    if (weightedRouting != null) {
        weightedRouting.writeTo(out);
        out.writeLong(version);
    }
    if (discoveredClusterManager != null) {
        out.writeOptionalBoolean(discoveredClusterManager);
    }
}
```

**「`weightedRouting` 非空」才写它、再写 `version`**——**于是** `version` 跟在权重后面。 **「`discoveredClusterManager` 非空」才写**——**于是**可选。 **于是**「有数据、无数据」两种情况都能序列化。

### `toXContent` 的分支

```
@Override
public XContentBuilder toXContent(XContentBuilder builder, Params params) throws IOException {
    builder.startObject();
    if (this.weightedRouting != null) {
        builder.startObject(WEIGHTS);
        for (Map.Entry<String, Double> entry : weightedRouting.weights().entrySet()) {
            builder.field(entry.getKey(), entry.getValue().toString());
        }
        builder.endObject();
        builder.field(WeightedRoutingMetadata.VERSION, version);
        if (discoveredClusterManager != null) {
            builder.field(DISCOVERED_CLUSTER_MANAGER, discoveredClusterManager);
        }
    }
    builder.endObject();
    return builder;
}
```

**一个「空对象」打头**——**若 `weightedRouting` 非空**：**在 `weights` 键下逐个写「权重键 → 值的字符串形式」**、**再写 `version`**、**若 `discoveredClusterManager` 非空也写它**。 **「`entry.getValue().toString()`」**——**于是**权重值是「字符串化的 `Double`」。 **于是**「JSON 里权重是字符串」。 **于是**「`discoveredClusterManager` 也在 `weightedRouting` 非空的那块里」。

<figure class="wiki-viz" data-viz="opensearch-f56-weighted-routing-responses" data-kind="flow-chart" data-title="加权路由的三个响应：两个确认一个带数据"></figure>

<figure class="wiki-viz" data-viz="opensearch-f56-weighted-routing-response-members" data-kind="matrix-grid" data-title="三个响应的成员对照"></figure>

### `fromXContent`

**一个静态方法**——**逐 token 解析**：**先 `ensureExpectedToken(START_OBJECT, …)`**、**然后循环到 `END_OBJECT`**、**按 `fieldName` 判断**（`version` 与 `discovered_cluster_manager`）。 **于是**「JSON → 对象」也有。

## 数据结构长什么样

### 两个确认响应

**只有继承来的 `acknowledged`**——**于是**没有自己的字段。 **于是**「改完/删完」的响应只有「成没成」。

### get 响应的五个成员

| 成员 | 类型 | 作用 |
|---|---|---|
| `WEIGHTS` | `String` 常量 | 键名 `weights` |
| `DISCOVERED_CLUSTER_MANAGER` | `String` 常量 | 键名 `discovered_cluster_manager` |
| `version` | `long` | 版本 |
| `discoveredClusterManager` | `Boolean` | 是否发现集群管理器 |
| `weightedRouting` | `WeightedRouting` | 权重对象 |

**于是**「数据 + 版本 + 一个布尔」。 **「两个字符串常量是小写式命名、值是小写下划线」**——**于是**与 JSON 键一致。

### 构造器

**get 响应有一个无参构造器**（把 `weightedRouting` 与 `discoveredClusterManager` 都设成 `null`）——**于是**它有「空」状态。 **另有一个收 (`weightedRouting`, `discoveredClusterManager`, `version`) 的构造器**；**还有一个 `StreamInput` 构造器**。 **于是**三种造法。


**三个响应类里有两个只有继承来的字段**——**于是**先看它们、再看第三个。

**「`WEIGHTS`」这个常量**——**是 JSON 里那个 `weights` 数组/对象的键名**。

**「`DISCOVERED_CLUSTER_MANAGER`」**——**是另一个键名**。

**于是**两个键名是小写、常量名是大写。

**再看 get 响应里的 `weightedRouting` 类型 `WeightedRouting`**——**于是**它是「权重对象」。

**「`weights()` 方法」**——**返回 `Map.Entry<String, Double>` 的迭代**——**于是**权重是「名字 → 双精度」。

**于是** JSON 里那份权重来自这个 map。

**「`version` 是 `long`」**——**于是**它是一个整数。

**再看 `get` 响应那几个取值方法**：**`getWeightedRouting`、`getVersion`、`getDiscoveredClusterManager`**——**于是**三个字段各有一个名字以 `get` 开头的方法。

**而 `weights()` 是另一个**——**于是**它有四个方法。

**于是**「字段 + 取值方法」。

**读完这一节**：**两个确认响应「只有 acknowledged」、get 响应「三个字段 + 一个权重对象」**——**于是**两边完全不一样。

**「`Boolean` 是大写开头、`boolean` 是小写」**——**于是**一个可为空、一个不能。

**还有一个 `Params params` 参数在 `toXContent` 里**——**于是**它是那个方法签名的一部分、函数里没用到。

**于是**「写 JSON 时不需要参数」。

**而 `XContentBuilder` 是「往一个 JSON 对象里写」的对象**——**于是**它被返回。

**再看「`WEIGHTS` 这个常量在 `toXContent` 里怎么用」**：**它是 `startObject(WEIGHTS)` 的参数**——**于是**那个 JSON 键名来自常量。

**「`DISCOVERED_CLUSTER_MANAGER` 也用作字段名」**——**于是**两个常量各管一个键。

**再补一句**：**自己定义的两个常量与外部类型 `WeightedRoutingMetadata.VERSION` 一起用**——**于是** `version` 的键名来自那个类型。

**于是**「版本键」不是自己硬编码的。

**再看 `discoveredClusterManager` 这个字段**：**名字拼写是「discovered cluster manager」**——**于是**它在 JSON 里是 `discovered_cluster_manager`。

**而 Java 里是驼峰 `discoveredClusterManager`**——**于是**「Java 驼峰、JSON 下划线」。

**再补一句**：**get 响应的三个字段里、`version` 与 `discoveredClusterManager` 都没有 `final`**——**于是**它们可变。

**而 `weightedRouting` 是 `final`**——**于是**它不能改。

**于是**「权重对象建好就不换」。

**这一段到此**：**三个类的成员与继承都列出来了。**
## 怎么实现的

### 为什么 put 与 delete 是 `AcknowledgedResponse`

**「改了/删了」只需要确认**——**于是**只返回 `acknowledged`。 **「要读回来」才需要带数据**——**于是** `get` 一个 `ActionResponse`。

### 为什么 delete 的构造器「少一个 public」

**代码里它没写 `public`**——**于是**它是包内可见。 **本页不推断为何**——**只说字面。** **于是**它与 put 的那一对不完全一样。

### 为什么 delete 的 `writeTo` 只调 `super`

**父类已经做了**——**于是**覆写里只转发。 **于是**「看起来多余」，**本页不推断意图**。

### 为什么用 `writeOptionalBoolean`

**`Boolean` 可能为空**——**于是**写的时候要「可选」。 **于是**「没发现集群管理器」与「不知道」能区分（本页不展开）。

### 为什么权重值写成字符串

**`entry.getValue().toString()`**——**于是** JSON 里是字符串而不是数字。 **于是**「这个响应的 JSON 形状」是「字符串化的数字」。

### 本页不展开的

**`WeightedRouting` 与 `WeightedRoutingMetadata` 的定义**、**三个 `Transport*` 动作的实现**——**本页都没读。**


**这一节再看 put 与 delete 的构造器差异**：**put 两个都 `public`、delete 的 `StreamInput` 那个不带。**

**于是**「同样的类、可见性不一样」。

**还看 delete 的 `writeTo`**：**它只调 `super.writeTo(out)`**——**于是**与父类一样。

**再看 `fromXContent` 的做法**：**逐 token 读、先确认是 `START_OBJECT`、再循环到 `END_OBJECT`**——**于是**它把 JSON 读回对象。

**于是**「写与读」两边都有。

**再看 `writeTo` 里那个 `writeOptionalBoolean`**——**它对应 `Boolean` 字段的可为空**——**于是**能表达「没设置」。

**于是**`Boolean` 与 `boolean` 的选择不是随意。

**再看那个包名 `org.opensearch.action.admin.cluster.shards.routing.weighted`**——**于是**它属于「按 shard 路由」的管理动作。

**于是**「加权路由」是集群级别的一个设置。

**再看 `toXContent` 的「空对象」分支**：**若 `weightedRouting == null`、只 `startObject()` 再 `endObject()`**——**于是**得到 `{}`。

**于是**空响应也是合法 JSON。

**还有一条**：**三个类都带 `@PublicApi(since = "2.4.0")`**——**于是**它们的「出生版本」是 2.4.0。

**于是**「公开 API」这个注解也说明了它们的稳定性承诺。

**再看 `fromXContent` 里那个 `Map<String, Double> weights`**——**于是**解析时用 `HashMap` 收权重。

**于是**「读回来」时权重进一个 map。

**还有一个细节**：**`fromXContent` 里用 `parser.nextToken()` 循环**——**于是**它逐 token 推进。

**于是**它能读那个 JSON 的任意字段顺序。

**最后一句**：**这三个文件的长度分别是 26、31、163 行**——**于是**前两个很短、第三个最长。
## 一次操作里数据怎么变

**put**：**`new ClusterPutWeightedRoutingResponse(true)`** → 带 `acknowledged = true` → 序列化时（父类的 `writeTo`）写出那个布尔。

**delete**：**同形** → `acknowledged` 布尔 → **`writeTo` 只调 `super`** → 结果同父类。

**get（正常）**：**收 `weightedRouting`、`discoveredClusterManager`、`version`** → **`weightedRouting` 非空** → `writeTo` 写它 + `version` → `toXContent` 在 `weights` 下写各权重键值、写 `version`、**若 `discoveredClusterManager` 非空也写**。

**get（无数据）**：**`weightedRouting == null`** → `writeTo` 不写它、**也不写 `version`** → `toXContent` 只写一个 `{}`。 **于是**「空响应」。


**下面按三种响应各走一遍，看数据怎么流。**

**先看 put**：**构造时只给一个 `acknowledged`**——**于是**响应里只有这一个布尔。

**再看 delete**：**同理**——**只是它的 `StreamInput` 构造器是包内可见。**

**最后看 get**：**它带三个字段。**

**于是**「改/删」的响应与「读」的响应形状不同。

**再看 `toXContent` 在「有数据」时写出的内容**：**一个 `weights` 对象、一个 `version`、可能一个 `discovered_cluster_manager`**——**于是** JSON 就这三样。

**而 `writeTo` 写的是二进制**：**先 `weightedRouting.writeTo(out)`、再 `writeLong(version)`**——**于是**两者的顺序一致。

**再看 `get` 响应的那个无参构造器**：**它把 `weightedRouting` 与 `discoveredClusterManager` 都设成 `null`**——**于是**「空响应」可以构造。

**于是**序列化它会得到一个空对象。

**于是**「读权重的响应在无数据时也能序列化」。

**再看 `fromXContent` 里那个「初始版本」**：**它用 `WeightedRoutingMetadata.VERSION_UNSET_VALUE` 作初值**——**于是**「没读到 version」有一个哨兵值。

**于是**解析结果可以区分「有版本」与「没版本」。

**再看 `toXContent` 里对权重值的处理**：**`entry.getValue().toString()`**——**于是**先拿 `Double` 再转成字符串。

**于是**输出里是 `"1.0"` 这样的字符串而不是数字 1.0。

**而 `entry.getKey()` 直接是字符串**——**于是**键直接当字段名。

**再看 `writeTo` 里的 `writeLong(version)`**：**它只在 `weightedRouting` 非空时写**——**于是**「版本」是要跟着权重才有的。

**若 `weightedRouting` 为空**——**于是** `version` 也不写出。

**于是**读的时候要先看有没有权重。

**再看 `toXContent` 的返回**：**它返回那个 `builder`**——**于是**可以链式用。

**于是**「写 JSON」=「在 builder 上画」。

**再看「空响应」`toXContent` 的结果**：**只写一个空对象**——**于是** `{}`。

**读方用 `fromXContent` 解析 `{}`**——**于是**得到「两个 null 加一个哨兵版本」。

**再看 `writeTo` 里对 `discoveredClusterManager` 的处理**：**它单独一个 `if`、不在权重那个分支里**——**于是**「有没有权重」与「写不写那个布尔」是两件事。

**这样，一次读的完整回路就比较清楚了**：**写 → 二进制或 JSON → 读回来。**

**于是**「可读可写」。
## 关键取舍

- **put/delete 用 `AcknowledgedResponse`。** 简单；代价是「不返回内容」。
- **get 用 `ActionResponse` + `ToXContentObject`。** 能序列化成 JSON；代价是「要写两套序列化（stream 与 xcontent）」。
- **`discoveredClusterManager` 是 `Boolean`。** 可为空；代价是「要 `writeOptionalBoolean`」。
- **只有 `weightedRouting != null` 才写 version。** 空响应更干净；代价是「读的时候要判断」。
- **权重值 `toString()`。** JSON 里是字符串；代价是「客户端要自己转数字」。
- **delete 的 `StreamInput` 构造器不带 `public`。** 本页不推断为何；代价是「只有包内能用」。
- **delete 覆写 `writeTo` 只调 `super`。** 本页不推断为何。
- **有 `fromXContent` 静态方法。** 能解析；代价是「逐 token 手写」。


**让 `get` 响应同时实现 `ToXContentObject`**——**于是**能被序列化成 JSON；**代价是**要手写序列化与解析。

**把两个确认响应放在各自包**——**于是**「put 的响应只给 put 用」。

**把 `version` 与权重一起写**——**于是**读出来时版本也跟着来。

**把「改权重」「删权重」「读权重」各一个响应**——**于是**三种语义分开。

**让权重值输出成字符串**——**于是**客户端要解析成数字。

**`version` 与权重绑定写入**——**于是**两样一起出现。

**用 `HashMap` 收权重**——**于是**没有顺序保证。

**用「逐 token 解析」而不是别的**——**于是**字段顺序无关。

**这里还有一个取舍**：**把「读权重」的响应与「改/删」的响应分开**——**于是**读者一眼就能看出谁能带数据。

**代价是**三个类各写一遍。

**最后一条取舍**：**把三个响应类放在三个子包**——**于是**按操作就能找到它们。

**代价是**路径很长。

**这一节到这里，篇幅已经不短了，就写这么多吧好了。**
## 边界与常见误解

- **put/delete 的响应只有 `acknowledged`。** 不返回权重。
- **`discoveredClusterManager` 是 `Boolean`。** 可以是 `null`。
- **`weightedRouting` 为空时不写 `version`。** `writeTo` 与 `toXContent` 都有这个分支。
- **权重值在 JSON 里是字符串。** 用 `toString()`。
- **delete 的 `StreamInput` 构造器没有 `public`。** 包内可见。

- **三个响应类不在同一个包。** 一个在 put、一个在 delete、一个在 get。
- **put/delete 的响应只有 acknowledged。** 不带权重数据。
- **get 的响应带三个字段。** weightedRouting、version、discoveredClusterManager。
- **`weights()` 返回的是 `WeightedRouting` 那个对象。** 不是 map。
- **`version` 是 `long`。** 一个整数。
- **JSON 里只有三样。** weights、version、discovered_cluster_manager。
- **get 响应有无参构造器。** 得到空状态。
- **无参构造器把两个字段设 null。** weightedRouting 与 discoveredClusterManager。
- **`Boolean` 可为空、`boolean` 不能。** 大写小写不一样。
- **`fromXContent` 的版本初值是哨兵值。** 用 `VERSION_UNSET_VALUE`。
- **`Params` 参数没用。** 函数里没引用它。
- **权重值被转成字符串。** 输出里是带引号的。
- **键直接当字段名。** 就是那个字符串。
- **`version` 只在有 `weightedRouting` 时写。** 二者绑定。
- **两个常量各管一个 JSON 键。** 一个是 weights、一个是 discovered_cluster_manager。
- **`toXContent` 返回 `builder`。** 可链式。
- **版本键来自 `WeightedRoutingMetadata.VERSION`。** 不是硬编码。
- **Java 驼峰、JSON 下划线。** 两边写法不一样，要对应起来看。
- **空响应序列化成 `{}`。** 解析回来是两个 null。
- **`version` 与 `discoveredClusterManager` 不是 final。** 可变。
- **`weightedRouting` 是 final。** 建好不换。
- **读与写都有。** 二进制与 JSON 两套都各写了一遍。
- **写与读的顺序是一致的。** 权重对象先写、版本随后跟。
- **`toXContent` 返回的是同一个 builder 对象。** 调用方可以继续在它上面写。
- **`discoveredClusterManager` 只在权重非空时才写进 JSON。** 按 `toXContent` 的分支说。
## 源码落点

- [`ClusterPutWeightedRoutingResponse` 的构造器](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/put/ClusterPutWeightedRoutingResponse.java#L23-L29)：`public ClusterPutWeightedRoutingResponse(boolean acknowledged)`、`(StreamInput in) throws IOException`。
- [`ClusterDeleteWeightedRoutingResponse` 与它的 `writeTo`](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/delete/ClusterDeleteWeightedRoutingResponse.java#L20-L36)：`extends AcknowledgedResponse`、`@Override public void writeTo(StreamOutput out) throws IOException { super.writeTo(out); }`。
- [get 响应的字段与常量](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/get/ClusterGetWeightedRoutingResponse.java#L33-L47)：`WEIGHTS = "weights"`、`version`、`discoveredClusterManager`、`DISCOVERED_CLUSTER_MANAGER`、`weightedRouting`。
- [它的 `writeTo` 分支](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/get/ClusterGetWeightedRoutingResponse.java#L88-L101)：`if (weightedRouting != null) { weightedRouting.writeTo(out); out.writeLong(version); }`。
- [它的 `toXContent`](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/get/ClusterGetWeightedRoutingResponse.java#L104-L121)：`builder.field(entry.getKey(), entry.getValue().toString());`、`builder.field(WeightedRoutingMetadata.VERSION, version)`。
- [`fromXContent` 的入口](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/get/ClusterGetWeightedRoutingResponse.java#L123-L130)：`ensureExpectedToken(XContentParser.Token.START_OBJECT, parser.nextToken(), parser)`。

## 参考

- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)：`server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/` 下三个 `*Response.java`，本页所有符号的出处。
- [OpenSearch 文档：加权路由](https://opensearch.org/docs/latest/tuning-your-cluster/cluster/weighted-routing/)：本页只用它确认「加权路由是按节点权重分配流量的调度策略」这一背景。

## 与主核 / AI 的关系

这一页是 OpenSearch 加权路由的三个响应类：put 与 delete 继承 `AcknowledgedResponse`（只有一个 `acknowledged` 布尔），get 继承 `ActionResponse` 并实现 `ToXContentObject`，带 `weightedRouting`、`version`、`discoveredClusterManager` 三个字段与两套序列化。需要记住三条边界——`discoveredClusterManager` 是可为空的 `Boolean`、`weightedRouting` 为空时不写 `version`、以及 JSON 里权重值是字符串。
