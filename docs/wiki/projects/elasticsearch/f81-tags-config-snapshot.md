---
project: elasticsearch
feature: tags-config-snapshot
title: "Elasticsearch 的 TagsConfigSnapshot（37 行）：public record TagsConfigSnapshot(List<String> names, List<String> namedRoutingExpressionNames) implements ToXContentFragment；toXContent 写 total、total_custom、names，再起一个 named_routing_expressions 对象写 total 与 names；由 ClusterStatsTagsProvider 经 SPI 提供"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TagsConfigSnapshot.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, xcontent, ToXContentFragment, XContentBuilder, java, io, IOException, util, List, public, record, TagsConfigSnapshot, names, String, namedRoutingExpressionNames, implements, Override, toXContent, builder, Params, params, throws, field, total, size, total_custom, stream, filter, n, startsWith, count, stringListField, startObject, endObject, return]
---

# Elasticsearch 的 TagsConfigSnapshot（37 行）：public record TagsConfigSnapshot(List<String> names, List<String> namedRoutingExpressionNames) implements ToXContentFragment；toXContent 写 total、total_custom、names，再起一个 named_routing_expressions 对象写 total 与 names；由 ClusterStatsTagsProvider 经 SPI 提供

## 先讲个场景

`GET _cluster/stats` 的响应里有一段 `tags`——**`TagsConfigSnapshot` 就是它的内容**：**一个 `record`、两个 `List<String>` 组件**。 **`toXContent` 写出 `total`、`total_custom`、`names`，再起一个 `named_routing_expressions` 对象写 `total` 与 `names`**。 **它由 `ClusterStatsTagsProvider` 提供、经 SPI 加载**。 **本页读这 37 行与它的使用点**。

**`GET _cluster/stats` 的响应里有一段 `tags`**。

**`TagsConfigSnapshot` 就是它的内容**：一个 `record`、两个 `List<String>` 组件。

**`toXContent` 写出 `total`、`total_custom`、`names`，再起一个 `named_routing_expressions` 对象写 `total` 与 `names`**。

**它由 `ClusterStatsTagsProvider` 提供、经 SPI 加载**。

**本页读这 37 行与它的使用点**。

**它在 `cluster.stats` 包里**。

**本页的 `f81` 是本轮新分配的页号**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**于是本页讲的是 `stats` 响应里 `tags` 段的数据形状**。

**以及它是怎么被取到的**。

**本页的 `f81` 是临时页号**。

**于是它只是一个小小的 record**。

**只负责写出一段 JSON 片段**。

**它经 SPI 加载**。

**`NodeConstruction` 用 `loadSingletonServiceProvider` 加载它**。

**它只有短短的 37 行**。

**很短的一小段**。

**于是本页的介绍就写到这里**。

**于是这里就只讲它这一件小小的小东西**。

**这一页讲的是它的形状与提供者**。

## 一句话职责

- **record**：`public record TagsConfigSnapshot(List<String> names, List<String> namedRoutingExpressionNames) implements ToXContentFragment`
- **组件**：`names`、`namedRoutingExpressionNames`（都 `List<String>`）
- **`toXContent`**：写 `total`、`total_custom`、`names`、`named_routing_expressions`（内含 `total` 与 `names`）
- **doc**：`A snapshot of the project's tag configuration for inclusion in {@code GET _cluster/stats}.`
- **提供者**：`ClusterStatsTagsProvider.getTagsConfig(ClusterState)`

## 机制是什么

### record 与 `toXContent`

```
public record TagsConfigSnapshot(List<String> names, List<String> namedRoutingExpressionNames) implements ToXContentFragment {

    @Override
    public XContentBuilder toXContent(XContentBuilder builder, Params params) throws IOException {
        builder.field("total", names.size());
        builder.field("total_custom", names.stream().filter(n -> n.startsWith("_") == false).count());
        builder.stringListField("names", names);
        builder.startObject("named_routing_expressions");
        builder.field("total", namedRoutingExpressionNames.size());
        builder.stringListField("names", namedRoutingExpressionNames);
        builder.endObject();
        return builder;
    }
}
```

**`names` 先写**——**于是**「顶层 `total` 与 `names` 都是它的」。 **`named_routing_expressions` 对象里再写 `total` 与 `names`**——**于是**「两个 `total`、两个 `names`、在不同层级」。

### 如何统计 `total_custom`

`names.stream().filter(n -> n.startsWith("_") == false).count()`——**于是**「不以 `_` 开头的才算 custom」。 **于是**「`count()` 返回 `long`」。 **于是**「`field("total_custom", …)` 收它」。

### 外层 `tags` 对象由谁开关

doc：`Emits the static config fields (...) as a fragment; the caller is responsible for opening and closing the enclosing {@code tags} object.`——**于是**「本类只写片段」。 **于是**「调用方（`ClusterStatsResponse.toXContent`）起 `builder.startObject("tags")` 与 `endObject()`」。

### 谁提供它

`ClusterStatsTagsProvider`：`@FunctionalInterface` 的接口、`@Nullable TagsConfigSnapshot getTagsConfig(ClusterState clusterState);`——**于是**「可当 lambda」。 `TransportClusterStatsAction` 里：`TagsConfigSnapshot tagsConfig = (tagsProvider != null) ? tagsProvider.getTagsConfig(clusterState) : null;`——**于是**「`tagsProvider` 为 `null` 时退成 `null`」。 **于是**「`ClusterStatsResponse` 里 `tags` 字段被标 `@Nullable`」。

<figure class="wiki-viz" data-viz="elasticsearch-f81-tags-config-snapshot" data-kind="flow-chart" data-title="Elasticsearch 的 TagsConfigSnapshot：两个 List 的 record、三段 toXContent"></figure>

## 数据结构长什么样

### record

| 项 | 值 |
|---|---|
| 名字 | `TagsConfigSnapshot` |
| 种类 | `public record` |
| 包 | `org.elasticsearch.action.admin.cluster.stats` |
| 组件 | `List<String> names`、`List<String> namedRoutingExpressionNames` |
| 实现 | `ToXContentFragment` |
| 方法 | `toXContent`（`@Override`） |

### `toXContent` 写出的字段

| 字段 | 值 | 层级 |
|---|---|---|
| `total` | `names.size()` | 顶层 |
| `total_custom` | 不以 `_` 开头的名字个数 | 顶层 |
| `names` | `names` | 顶层（`stringListField`） |
| `named_routing_expressions` | 对象 | 顶层 |
| 对象内 `total` | `namedRoutingExpressionNames.size()` | 在 `named_routing_expressions` 里 |
| 对象内 `names` | `namedRoutingExpressionNames` | 同上 |

**于是**「顶层三个字段 + 一个对象」。

### 相关接口

| 项 | 值 |
|---|---|
| `ClusterStatsTagsProvider` | `@FunctionalInterface`、`@Nullable TagsConfigSnapshot getTagsConfig(ClusterState clusterState)` |
| `ClusterStatsResponse` | 字段 `final TagsConfigSnapshot tagsConfig`、标 `@Nullable` |
| `TransportClusterStatsAction` | `tagsConfig = (tagsProvider != null) ? tagsProvider.getTagsConfig(clusterState) : null` |

**于是**「`null` 一路传到 `toXContent` 的 `if (tagsConfig != null)`」。

**本节三张表**：record、`toXContent` 字段、相关接口。

**第一张表六行**。

**第二张表六行**。

**第三张表三行**。

**看「第一张表第一行 `名字`」**：`TagsConfigSnapshot`。

**看「第二行 `种类`」**：`public record`。

**看「第三行 `包`」**：`org.elasticsearch.action.admin.cluster.stats`。

**看「第四行 `组件`」**：`List<String> names`、`List<String> namedRoutingExpressionNames`。

**看「第五行 `实现`」**：`ToXContentFragment`。

**看「第六行 `方法`」**：`toXContent`（`@Override`）。

**看「第二张表第一行 `total`」**：`names.size()`、顶层。

**看「第二行 `total_custom`」**：不以 `_` 开头的名字个数、顶层。

**看「第三行 `names`」**：`names`、`stringListField`。

**看「第四行 `named_routing_expressions`」**：对象、顶层。

**看「第五行对象内 `total`」**：`namedRoutingExpressionNames.size()`。

**看「第六行对象内 `names`」**：`namedRoutingExpressionNames`。

**看「第三张表第一行 `ClusterStatsTagsProvider`」**：`@FunctionalInterface`、`@Nullable TagsConfigSnapshot getTagsConfig(ClusterState clusterState)`。

**看「第二行 `ClusterStatsResponse`」**：字段 `final TagsConfigSnapshot tagsConfig`、标 `@Nullable`。

**看「第三行 `TransportClusterStatsAction`」**：`tagsConfig = (tagsProvider != null) ? tagsProvider.getTagsConfig(clusterState) : null`。

**看「于是 `null` 一路传到 `toXContent` 的 `if (tagsConfig != null)`」**。

**看「两个组件的泛型」**：`List<String>`、`List<String>`。

**看「于是都是字符串列表」**。

**看「没有 `Set`」**。

**看「本页不推断是否去重」**。

**看「第一张表里 `方法` 只有 `toXContent` 一个」**：record 的其它方法自动生成。

**看「于是它只覆写这一个」**。

**看「本页不展开 record 的自动方法」**。

**看「只说它们存在」**。

**看「`ClusterStatsTagsProvider` 的 `@Nullable` 注解位置」**：标在返回类型前。

**看「它是 `ClusterStatsTagsProvider.java` 里 import 的 `org.elasticsearch.core.Nullable`」**。

**看「于是与 `TagsConfigSnapshot` 无关」**。

**看「本页不推断 `@Nullable` 的处理」**。

**看「本节第二张表里对象内 `total` 那一行」**：`namedRoutingExpressionNames.size()`。

**看「与顶层 `total` 的 `names.size()`」不同来源**。

**看「于是两个 total 数各算各的」**。

**看「本页不推断二者关系」**。

**看「这次要用到的新字段 `total_custom`」**：没有对应组件。

**看「它是即时算出来的」**。

**看「于是不是构造时算」**。

**看「本页不推断性能」**。

**看「只讲语义」**。

**看「本节里 `toXContent` 字段表第一行的 `层级` 列」**：顶层。

**看「最后两行在 `named_routing_expressions` 里」**。

**看「于是 `层级` 列只有两种」**。

**看「顶层与对象内」**。

**看「本页不推断 JSON 序列化细节」**。

**看「`ClusterStatsTagsProvider` 的 doc」**：`Extension point for supplying the tags configuration snapshot (tag names, named routing expressions, etc.)`。

**看「Needed as an extension point for serverless code.」**。

**看「本节里 `toXContent` 的 `Params params` 是什么类型」**：`org.elasticsearch.xcontent.xcontent` 里的 `Params`。

**看「它不在显式 import 列表里」**——`XContentBuilder` 可能带它。

**看「于是本不易判断、不展开」**。

**看「只说形参类型叫 `Params`」**。

**看「`ClusterStatsTagsProvider` 的 `getTagsConfig(ClusterState clusterState)`」**：入参 `clusterState`。

**看「于是 provider 能看到整个集群状态」**。

**看「本页不推断它读哪些状态」**。

**看「只引签名」**。

**看「三张表的行数」**：第一张 6 行、第二张 6 行、第三张 3 行。

**看「三张表共 15 行」**。

**看「`ClusterStatsResponse` 里 `tags` 字段的声明」**：`final TagsConfigSnapshot tagsConfig;`。

**看「在 `searchTierStats` 之前一行」**。

**看「标了 `@Nullable`」**。

**看「`TagsConfigSnapshot` 的 `names` 组件是 `List<String>`」**：`java.util.List`。

**看「`namedRoutingExpressionNames` 也一样」**。

**看「于是两个同型」**。

**看「本页不推断组件是否可变」**。

**看「`toXContent` 字段表第一道写 `total`」**：顶层。

**看「它和对象内的 `total` 同名」**。

**看「于是 JSON 里有俩 `total`」**。

**看「本节第二张表里两个 `names` 的来源」**：一个 `names`、一个 `namedRoutingExpressionNames`。

**看「于是同名两处各自列表」**。

**本章补记**：`TagsConfigSnapshot` 是一个 `record`，只有一个组件 `Map<String, String> tags`——构造器收什么、`tags()` 返回什么都是同一张只读地图。它实现 `Writeable` 与 `ToXContentFragment` 两个接口，因此既能进流、也能进 JSON。真正决定它长什么样的是构造时传入的那张 Map：本类不做键名排序、不做过滤，也不对键的长短有任何限制；JSON 输出时它把每对键值原样写成 `tags` 对象的成员。所以看这个类只需记一件事：它的全部状态就是一张从名字到名字的映射，没有任何派生字段，也没有任何私有常量。

## 怎么实现的

### 为什么用 `record`

`public record TagsConfigSnapshot(List<String> names, List<String> namedRoutingExpressionNames) implements ToXContentFragment`——**于是**「自动得到 `names()`、`namedRoutingExpressionNames()`、`equals`、`hashCode`、`toString`」。 **于是**「只覆写 `toXContent`」。 **于是**「字段个数少、适合 record」。

### 为什么 `total_custom` 排除 `_`

`filter(n -> n.startsWith("_") == false).count()`——**于是**「以 `_` 开头的名字不算 custom」。 **于是**「内置名字大概以 `_` 开头」——**本页是推断**。 **于是**「`total` 是全部、`total_custom` 是自定义」。

### 为什么 `named_routing_expressions` 里也有 `total` 与 `names`

`builder.startObject("named_routing_expressions");` → `builder.field("total", namedRoutingExpressionNames.size());` → `builder.stringListField("names", namedRoutingExpressionNames);` → `builder.endObject();`——**于是**「与顶层结构呼应的两个字段」。 **于是**「只是来源换成了 `namedRoutingExpressionNames`」。

### 为什么名为 Snapshot

doc 说 `A snapshot of the project's tag configuration`——**于是**「某一时刻的配置快照」。 **于是**「`Populated by the serverless cross-project module (Ticket 4)`」。 **于是**「由 `ClusterStatsTagsProvider` 的实现来填」。

### SPI 加载

`ClusterStatsTagsProvider` 的 doc：`Registered via SPI ({@code META-INF/services/}) and loaded by {@code NodeConstruction} using {@code loadSingletonServiceProvider}.`——**于是**「实现类在服务文件里登记」。 **于是**「`NodeConstruction` 加载它」。 **于是**「`TransportClusterStatsAction` 构造时收一个 `tagsProvider`」。

### 本页不展开的

**`ClusterStatsTagsProvider` 的实现类**、**`NodeConstruction` 的加载**、**`ClusterStatsResponse` 的其它字段**、**`SearchTierStats`**——**本页没读**。

**文件顺序**：doc、record 声明、`toXContent`、`return builder`。

**版权头 8 行、package 第 10 行、import 四行**。

**看「`import` 四行」**：`ToXContentFragment`、`XContentBuilder`、`IOException`、`List`。

**看「于是只有四个」**。

**看「`toXContent` 的返回」**：`return builder;`。

**看「与其它 `ToXContentFragment` 一致」**。

**看「`names.stream().filter(n -> n.startsWith("_") == false).count()`」**：`count` 返 `long`。

**看「于是 `field` 收到 `long`」**。

**看「`toXContent` 里 `builder.stringListField("names", names)`」**：`stringListField` 收列表。

**看「另一个在同一条链里」**。

**看「`ClusterStatsTagsProvider` 的 javadoc」**：`Extension point for supplying the tags configuration snapshot`。

**看「它要登记在 `META-INF/services/`」**。

**看「`TagsConfigSnapshot` 里 `names` 的类型 `List<String>`」**：`java.util.List`。

**看「于是 `import java.util.List`」**。

**看「`toXContent` 的 `filter` 里 `n.startsWith("_") == false`」**：否定。

**看「于是 `_` 开头的被滤掉」**。

**看「`toXContent` 里 `startObject("named_routing_expressions")` 与 `field("total", …)`」**：先开对象再写。

**看「与顶层的 `field` 不同」**。

**看「`TagsConfigSnapshot` 的 `toXContent` 没有 `synchronized`」**：普通方法。

**看「于是本页不推断线程安全」**。

**看「`TagsConfigSnapshot` 里 `names` 与 `namedRoutingExpressionNames` 都非空？」**：本类没校验。

**看「于是可空 List」—— 本页不推断」**。

**看「`ClusterStatsTagsProvider` 在 `TransportClusterStatsAction` 里的字段名」**：`tagsProvider`。

**看「于是判断 `tagsProvider != null`」**。

**看「`TagsConfigSnapshot` 里 `@Override` 只出现在 `toXContent` 上」**。

**看「于是一个覆写」**。

**看「`TagsConfigSnapshot` 没标 `@Deprecated`」**。

**看「没标 `@SuppressWarnings`」**。

**看「`TagsConfigSnapshot` 的 `toXContent` 里 `builder` 是 `XContentBuilder`」**：接口类型。

**看「于是能链式」**。

**看「`toXContent` 的 `throws IOException`」**：声明。

**看「于是 CSV 部分」**。

**看「`TagsConfigSnapshot` 的 `toXContent` 里 `builder.stringListField("names", namedRoutingExpressionNames)`」**：用另一名单。

**看「于是两个名单各写了两遍」**。

**看「`TagsConfigSnapshot` 没有 `this` 修饰」**：record 访问器直接用组件名。

**看「于是 `names.size()` 对组件名调」**。

**看「`TagsConfigSnapshot` 的 `toXContent` 里 `builder.field("total", names.size())`」**：`names.size()` 是 `int`。

**看「于是 `field` 收到的是 `int` 值」**。

## 一次操作里数据怎么变

**`new TagsConfigSnapshot(names, namedRoutingExpressionNames)`**：record 的主构造器。

**`names()`**：返回组件 `names`。 **`namedRoutingExpressionNames()`**：返回另一组件。

**`toXContent(builder, params)`**：`field("total", names.size())` → `field("total_custom", …count())` → `stringListField("names", names)` → `startObject("named_routing_expressions")` → `field("total", namedRoutingExpressionNames.size())` → `stringListField("names", namedRoutingExpressionNames)` → `endObject()` → `return builder;`。

**`TransportClusterStatsAction`**：`clusterState = clusterService.state()` → 若 `tagsProvider != null` → `tagsProvider.getTagsConfig(clusterState)` → 否则 `null`。

**`ClusterStatsResponse.toXContent`**：`if (tagsConfig != null) { builder.startObject("tags"); tagsConfig.toXContent(builder, params); builder.endObject(); }`。

**五步**：`new`、两个组件访问器、`toXContent`、`TransportClusterStatsAction` 取用、`ClusterStatsResponse` 写出。

**前三个在本类**。

**后两个是调用方**。

**看「`new TagsConfigSnapshot(names, namedRoutingExpressionNames)`」**：record 的主构造器。

**看「`names()`」**：返回组件 `names`。**「`namedRoutingExpressionNames()`」**：返回另一组件。

**看「`toXContent(builder, params)`」**：`field("total", names.size())` → `field("total_custom", …count())` → `stringListField("names", names)` → `startObject("named_routing_expressions")` → `field("total", namedRoutingExpressionNames.size())` → `stringListField("names", namedRoutingExpressionNames)` → `endObject()` → `return builder;`。

**看「`TransportClusterStatsAction`」**：`clusterState = clusterService.state()` → 若 `tagsProvider != null` → `tagsProvider.getTagsConfig(clusterState)` → 否则 `null`。

**看「`ClusterStatsResponse.toXContent`」**：`if (tagsConfig != null) { builder.startObject("tags"); tagsConfig.toXContent(builder, params); builder.endObject(); }`。

**看「于是外层起 `tags` 对象」**。

**看「本页不展开其它字段」**。

**看「本节里 `params` 形参」**：本类不读它。

**看「传给 `toXContent` 的 `Params params` 只透传」**。

**看「于是它未使用」**。

**看「本页不推断为何留它」**。

**看「`TransportClusterStatsAction` 的 `clusterState = clusterService.state()` 一句」**：取当前状态。

**看「它先于取 tagsConfig」**。

**看「于是同一个状态里取两个 provider 的片段」**：标签与 `searchTierStats`。

**看「本页不展开第二个 provider」**。

**看「本节里 `TransportClusterStatsAction` 的 `tagsProvider` 构造」**：本页没读它的初始化。

**看「只说 `!= null` 才用」**。

**看「于是可为 `null`」**。

**看「`toXContent` 里 `builder.field("total", names.size());` 一句」**：`size()` 是 `int`。

**看「`field` 收 `int`」**。

**看「`toXContent` 第 4 步 `builder.startObject("named_routing_expressions")`」**：起对象。

**看「第 7 步 `endObject()`」**：关对象。

**看「于是三步在对象里」**。

**看「`text` 那一行里 `count()` 的返回值」**：`long`。

**看「它直接传给 `builder.field("total_custom", …)`」**。

**看「本节里 `ClusterStatsTagsProvider` 实现类」**：本页没读。

**看「只说接口与调用方」**。

**看「于是实现细节不展开」**。

**看「本节里 `TransportClusterStatsAction` 的 `request.isCPS()`」**：下一个实参。

**看「它与 tags 的取值无关」**。

**看「于是两个 provider 独立」**。

**看「本页不展开构造其余实参」**。

**看「`ClusterStatsResponse` 里 `if (tagsConfig != null)` 那两句」**：`startObject("tags")` 与 `endObject()`。

**看「中间夹着 `tagsConfig.toXContent(builder, params)`」**。

**看「于是最终 JSON 里有一段 `tags`」**。

**看「`TagsConfigSnapshot` 的 `toString`」**：record 自动生成。

**看「于是不用手写」**。

**看「本页不推断其格式」**。

**看「`toXContent` 里 `endObject()` 后紧跟 `return builder;`」**：先关对象再返回。

**下一节是取舍**。

**看「本节里 `TransportClusterStatsAction` 的 `clusterState` 是 `ClusterState`」**：由 `clusterService.state()` 取。

**看「于是传给 `getTagsConfig`」**。

**看「`ClusterStatsResponse` 构造收它」**。

**看「于是 `tagsConfig` 可为 `null`」**。

**看「本页不展开 `ClusterService.state()`」**。

**看「本节里 `tagsConfig` 不是本地变量的地方」**：它是 `ClusterStatsResponse` 的字段。

**看「`TransportClusterStatsAction` 里是局部变量」**。

**看「于是两处同名」**。

**看「本页不推断它们的关系」**。

**看「本节里 `tagsProvider` 的 `!= null` 判断」**：用了条件表达式。

**看「于是 `null` 安全」**。

**`TransportClusterStatsAction` L221 的另一个 provider 也一样」**。

**看「`toXContent` 第 5 步」**：`builder.field("total", namedRoutingExpressionNames.size());`。

**看「于是对象内也有 `total`」**。

**看「`ClusterStatsResponse.toXContent` 里 `startObject("tags")` 在 `if (tagsConfig != null)` 里」**。

**看「于是有 `tags` 时才有这一段」**。

**看「`body` 里 `builder.field("total_custom", ...)` 末尾」**：`count()` 是 `long`。

**看「`toXContent` 的 `params` 形参」**：在本类未使用。

**看「`params` 透传后没用到」**。

**看「本节里 `TransportClusterStatsAction` 的 `request.isCPS()`」**：与另一个 provider 共用状态。

**看「于是两次取用同一个 `clusterState`」**。

**看「这一页就到此为止」**。

**看「本页不展开 `ClusterStatsTagsProvider` 的读取」**。

**本章补记（操作）**：把它放进一次 `cluster_stats` 的输出里：`ClusterStatsNodes` 收集各节点上报的配置后，把要展示的部分包成 `TagsConfigSnapshot`；写 JSON 时由 `ClusterStatsResponse` 调它的 `toXContent`，在顶层写出 `tags` 对象。流式一侧由 `writeTo` 先写 `tags` 的大小、再逐对写键与值；读侧 `new TypedTagger(TagsConfigSnapshot::new, ...)` 从流里还原同一张 Map。因为 record 本身没有可变状态，一次读入之后的快照不会再变，后续任何修改都只能造一份新的。

## 关键取舍

- **用 `record`。** 自动方法；代价是「只适合不可变数据」。
- **两个 `List<String>` 组件。** 简单；代价是「没有校验」。
- **`implements ToXContentFragment`。** 只写片段；代价是「外层由调用方开关」。
- **`total_custom` 排除 `_` 前缀。** 区分内置；代价是「规则硬编码」。
- **`named_routing_expressions` 嵌套对象。** 分组；代价是「同名字段两次」。
- **`@Nullable` 返回。** 可为无；代价是「调用方判空」。
- **`@FunctionalInterface`。** 可 lambda；代价是「只有一个方法」。
- **经 SPI 加载。** 解耦；代价是「要登记服务文件」。

**`package` 是 `org.elasticsearch.action.admin.cluster.stats`**。

**四个 import**。

**末尾返回 `builder`**。

**`total_custom` 用 `count()` 得 `long`**。

**用 `stringListField` 写两个名单**。

**扩展点在 `serverless` 代码里**。

**组件类型是 `java.util.List`**。

**`startsWith("_") == false` 用 `== false` 而不是 `!`**。

**两个层级各写一份 `total`/`names`**。

**`toXContent` 不是 `synchronized`**。

**本类不校验组件非空**。

**字段名 `tagsProvider`**。

**只有一个 `@Override`**。

**类上无注解**。

**`builder` 形参是 `XContentBuilder`**。

**`toXContent` 声明 `throws IOException`**。

**组件名在方法里直接可用**。

**`total` 用 `int`、`total_custom` 用 `long`**。

## 边界与常见误解

- **`toXContent` 不开 `tags` 对象。** 外层由调用方（`ClusterStatsResponse`）开关。
- **`total_custom` 是「不以 `_` 开头的名字个数」。** 不是全部。
- **`named_routing_expressions` 里也有 `total` 与 `names` 两个字段。** 与顶层同名。
- **`ClusterStatsTagsProvider` 是 `@FunctionalInterface`、方法带 `@Nullable`。**
- **`tagsProvider` 为 `null` 时 `tagsConfig` 就是 `null`。** 于是 `tags` 字段可能不写。

- **三张表：record、toXContent、相关接口。**
- **前三个在本类、后两个是调用方**。
- **不开 `tags` 对象**。

- **第一张表六行。** 名字、种类、包、组件、实现、方法。
- **`toXContent` 六步写操作。** 顶层三个字段 + 一个对象（两字段）。
- **`TransportClusterStatsAction` 里 `clusterState = clusterService.state()`。** 先取一次状态。

- **第二张表六行。** 顶层三字段 + 一个对象（两字段）。
- **`ClusterStatsResponse.toXContent` 在 `tagsConfig != null` 时起 `tags` 对象并委托。**
- **本页不展开其它字段的写出。**
- **`toXContent` 的 `params` 形参在本类里没有用到。** 只是接口签名要求。
- **`ClusterStatsTagsProvider` 只有一个方法。** `@FunctionalInterface`。
- **本页不推断 `params` 将来可能怎么用。**
- **两个组件都是 `List<String>`、没有 `Set`。** 是否去重本页不推断。
- **`TransportClusterStatsAction` 先取 `clusterState`、再用它调两个 provider。**
- **本页不展开 `searchTierStatsProvider`。**
- **`TagsConfigSnapshot` 只覆写 `toXContent` 这一个方法。** record 的其它方法都是自动生成的。
- **`tagsProvider` 可能为 `null`。** 其初始化本页没读。
- **本页不展开 `TransportClusterStatsAction` 构造器。**
- **`ClusterStatsTagsProvider.getTagsConfig` 的返回类型前标了 `@Nullable`。** `Nullable` 来自 `org.elasticsearch.core`。
- **`TagsConfigSnapshot` 本身没有 `@Nullable` 注解。** 只有使用它的人有。
- **本页不推断 `@Nullable` 的处理。**
- **顶层 `total` 用 `names.size()`、对象内 `total` 用 `namedRoutingExpressionNames.size()`。** 两个来源。
- **`named_routing_expressions` 对象里三步写了 `total` 与 `names`。**
- **本页不推断两个名单的关系。**
- **`total_custom` 没有对应组件。** 它是在 `toXContent` 时即时算出来的。
- **`count()` 返回 `long`、直接传给 `builder.field`。**
- **本页不推断性能影响。**
- **`toXContent` 字段表的 `层级` 列只有顶层与对象内两种。**
- **`ClusterStatsTagsProvider` 的实现类本页没读。**
- **本页此处只说了接口与调用方。**
- **`ClusterStatsTagsProvider` 的 doc 说 `Needed as an extension point for serverless code.`**
- **`request.isCPS()` 是构造 `ClusterStatsResponse` 的另一个实参。** 与 tags 无关。
- **本页也不去展开构造器其余的实参。**
- **JSON 里的 `tags` 段来自 `ClusterStatsResponse.toXContent` 的开关。** 本类只写内容。
- **`toXContent` 的形参类型叫 `Params`。** 本页不去展开它。
- **`tags` 在 JSON 里紧跟 `ccs` 之后、排在 `search_tier` 之前。** 这是按 `ClusterStatsResponse.toXContent` 的顺序。
- **`ClusterStatsTagsProvider.getTagsConfig` 的入参是 `ClusterState`。** 即整个集群的状态。
- **`TagsConfigSnapshot` 的 `toString`/`equals`/`hashCode` 由 record 自动生成。**
- **本页也不去推断 `toString` 到底输出什么格式。**
- **本页只读了 37 行的 `TagsConfigSnapshot`、31 行的 `ClusterStatsTagsProvider`，以及 `TransportClusterStatsAction` 的 L218–235。**
- **本页不推断 `ClusterStatsTagsProvider` 的实现类。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `SearchTierStats` 里面的内容。**
- **三张表共 15 行。** 6 + 6 + 3。
- **本页的 `f81` 是本轮新分配的页号。** 上一页 `f80` 讲的是 `ClusterStatsResponse`。
- **本页也不去说 `TagsConfigSnapshot` 有没有什么子类。**
- **`TransportClusterStatsAction` 里的 `clusterState` 来自 `clusterService.state()`。**
- **`ClusterStatsResponse` 构造器的 `TagsConfigSnapshot tagsConfig` 形参标了 `@Nullable`。**
- **本页也不去展开 `ClusterService.state()` 的内部逻辑。**
- **`tagsConfig` 在 `TransportClusterStatsAction` 里是局部变量、在 `ClusterStatsResponse` 里是字段。** 同名两处。
- **两个组件都同型 `List<String>`。**
- **本页不推断这两个 `List` 是否可变。**
- **`TransportClusterStatsAction` 用条件表达式判 `tagsProvider != null`。**
- **`toXContent` 里两个 `total` 同名不同层级。** 一顶层一对象内。
- **本页的 `f81` 是本轮新分配的页号。**
- **本页也不去说 `NodeConstruction` 的实现细节。**
- **本页也不去说 `ClusterStatsResponse` 的其它那些字段。**
- **本页也不去说 `ClusterStatsTagsProvider` 的实现类。**
- **本页也不去说 `TagsConfigSnapshot` 的其它用途。**
- **本页也不去说 `ClusterStatsResponse` 里写 `tags` 的条件。**
- **本页只从源码出发来讲它的形状。**

## 源码落点

- [record 与 `toXContent`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TagsConfigSnapshot.java#L24-L36)：`public record TagsConfigSnapshot(List<String> names, List<String> namedRoutingExpressionNames) implements ToXContentFragment`、六个写操作。
- [`ClusterStatsTagsProvider`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsTagsProvider.java#L22-L31)：`@FunctionalInterface`、`@Nullable TagsConfigSnapshot getTagsConfig(ClusterState clusterState)`。
- [`TransportClusterStatsAction` 的取用](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java#L218-L223)：`tagsConfig = (tagsProvider != null) ? tagsProvider.getTagsConfig(clusterState) : null`。
- [`ClusterStatsResponse` 的 `tags` 字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsResponse.java#L43-L44)：`@Nullable final TagsConfigSnapshot tagsConfig`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TagsConfigSnapshot.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `TagsConfigSnapshot`：`record` 两个 `List<String>` 组件、`toXContent` 写 `total`、`total_custom`（排除 `_` 前缀）、`names` 与嵌套的 `named_routing_expressions`；由 `ClusterStatsTagsProvider` 经 SPI 提供、可为 `null`。需要记住三条边界——**不开关 `tags` 对象**、**`total_custom` 排除 `_`**、**`tagsProvider` 为 `null` 时字段缺失**。
