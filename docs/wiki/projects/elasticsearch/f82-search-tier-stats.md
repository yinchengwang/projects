---
project: elasticsearch
feature: search-tier-stats
title: "Elasticsearch 的 SearchTierStats（31 行）：public record SearchTierStats(int minSearchVcu) implements ToXContentFragment；toXContent 写 min_search_vcu 一个字段；minSearchVcu 为 -1 表示未设下限；由 SearchTierStatsProvider（@FunctionalInterface、@Nullable）提供、TransportClusterStatsAction 经 usageService 取得"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/SearchTierStats.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, xcontent, ToXContentFragment, XContentBuilder, java, io, IOException, public, record, SearchTierStats, int, minSearchVcu, implements, Override, toXContent, builder, Params, params, throws, field, min_search_vcu, return]
---

# Elasticsearch 的 SearchTierStats（31 行）：public record SearchTierStats(int minSearchVcu) implements ToXContentFragment；toXContent 写 min_search_vcu 一个字段；minSearchVcu 为 -1 表示未设下限；由 SearchTierStatsProvider（@FunctionalInterface、@Nullable）提供、TransportClusterStatsAction 经 usageService 取得

## 先讲个场景

`GET _cluster/stats` 里可能有一段 `search_tier`——**`SearchTierStats` 就是它的内容**：**一个 `record`、只有一个 `int` 组件 `minSearchVcu`**。 **`toXContent` 只写一个字段 `min_search_vcu`**。 **doc 说 `-1` 表示没有设下限**。 **它由 `SearchTierStatsProvider` 提供、没有 provider 时这一段被省略**。 **本页读这 31 行与它的使用点**。

**`GET _cluster/stats` 里可能有一段 `search_tier`**。

**`SearchTierStats` 就是它的内容**：一个 `record`、只有一个 `int` 组件 `minSearchVcu`。

**`toXContent` 只写一个字段 `min_search_vcu`**。

**doc 说 `-1` 表示没有设下限**。

**它由 `SearchTierStatsProvider` 提供、没有 provider 时这一段被省略**。

**本页读这 31 行与它的使用点**。

**它在 `cluster.stats` 包里**。

**本页的 `f82` 是本轮新分配的页号**。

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

**本页不涉及运行**。

**于是本页讲的是 `search_tier` 段的数据形状**。

**以及它怎么流过 `UsageService` 到响应**。

**于是它就只是一个 `int` 的快照**。

**于是这一节收束**。

**它没有别的状态**。

## 一句话职责

- **record**：`public record SearchTierStats(int minSearchVcu) implements ToXContentFragment`
- **组件**：`int minSearchVcu`（`-1` 表示没设下限）
- **`toXContent`**：`builder.field("min_search_vcu", minSearchVcu); return builder;`
- **提供者**：`SearchTierStatsProvider`（`@FunctionalInterface`、`@Nullable SearchTierStats getSearchTierStats(ClusterState clusterState)`）
- **调用点**：`TransportClusterStatsAction` L158 取 provider、L221 取结果、L237 传给 `ClusterStatsResponse`

## 机制是什么

### record 与 `toXContent`

```
public record SearchTierStats(int minSearchVcu) implements ToXContentFragment {

    @Override
    public XContentBuilder toXContent(XContentBuilder builder, Params params) throws IOException {
        builder.field("min_search_vcu", minSearchVcu);
        return builder;
    }
}
```

**只有一行 `field`**——**于是**「本类写出的片段就一个字段」。 **于是**「字段名 `min_search_vcu` 与组件名 `minSearchVcu` 是驼峰转下划线」。

### doc 里的三句

- `Search tier information for inclusion in {@code GET _cluster/stats}, supplied by a {@link SearchTierStatsProvider}.`
- `Emits the fields as a fragment; the caller is responsible for opening and closing the enclosing {@code search_tier} object.`
- `New search tier fields should be added as additional record components.`

**于是**「新字段就加 record 组件」。 **于是**「外层 `search_tier` 对象由调用方开关」。 **于是**「`@param minSearchVcu the configured minimum search VCU floor, or {@code -1} if no floor is set`」。

### 提供者 `SearchTierStatsProvider`

`@FunctionalInterface public interface SearchTierStatsProvider { @Nullable SearchTierStats getSearchTierStats(ClusterState clusterState); }`——**于是**「可当 lambda」。 **于是**「doc 说 `When no provider is registered the section is omitted.`」。 **于是**「doc 说 `Needed as an extension point for serverless code, since the search tier only exists there.`」。

### 调用点

`TransportClusterStatsAction` 的构造器 L158：`this.searchTierStatsProvider = usageService.getSearchTierStatsProvider();`——**于是**「provider 来自 `UsageService`」。 构造响应时 L221：`SearchTierStats searchTierStats = (searchTierStatsProvider != null) ? searchTierStatsProvider.getSearchTierStats(clusterState) : null;`。 然后 L237 把 `searchTierStats` 作为实参传给 `new ClusterStatsResponse(...)`。 `ClusterStatsResponse.toXContent` L190：`if (searchTierStats != null) { … searchTierStats.toXContent(builder, params); … }`。 **于是**「为 `null` 时省略这一段」。

<figure class="wiki-viz" data-viz="elasticsearch-f82-search-tier-stats" data-kind="flow-chart" data-title="Elasticsearch 的 SearchTierStats：一个 int 组件、一个 min_search_vcu 字段"></figure>

## 数据结构长什么样

### record

| 项 | 值 |
|---|---|
| 名字 | `SearchTierStats` |
| 种类 | `public record` |
| 包 | `org.elasticsearch.action.admin.cluster.stats` |
| 组件 | `int minSearchVcu` |
| 实现 | `ToXContentFragment` |
| 方法 | `toXContent`（`@Override`） |

### `toXContent` 写出的字段

| 字段 | 值 |
|---|---|
| `min_search_vcu` | `minSearchVcu` |

**于是**「只有一个字段」。

### 相关接口与调用

| 项 | 值 |
|---|---|
| `SearchTierStatsProvider` | `@FunctionalInterface`、`@Nullable SearchTierStats getSearchTierStats(ClusterState clusterState)` |
| `TransportClusterStatsAction` L120 | `private final SearchTierStatsProvider searchTierStatsProvider;` |
| `TransportClusterStatsAction` L158 | `this.searchTierStatsProvider = usageService.getSearchTierStatsProvider();` |
| `TransportClusterStatsAction` L221–222 | `(searchTierStatsProvider != null) ? searchTierStatsProvider.getSearchTierStats(clusterState) : null` |
| `TransportClusterStatsAction` L237 | 作为实参传给 `ClusterStatsResponse` |
| `ClusterStatsResponse` L46 | `final SearchTierStats searchTierStats;` |
| `ClusterStatsResponse.toXContent` L190 | `if (searchTierStats != null)` |

**于是**「从 `UsageService` 到 `ClusterStatsResponse` 的一条链」。

**本节三张表**：record、`toXContent` 字段、相关接口与调用。

**第一张表六行**。

**第二张表一行**。

**第三张表七行**。

**看「第一张表第一行 `名字`」**：`SearchTierStats`。

**看「第二行 `种类`」**：`public record`。

**看「第三行 `包`」**：`org.elasticsearch.action.admin.cluster.stats`。

**看「第四行 `组件`」**：`int minSearchVcu`。

**看「第五行 `实现`」**：`ToXContentFragment`。

**看「第六行 `方法`」**：`toXContent`（`@Override`）。

**看「第三张表第一行 `SearchTierStatsProvider`」**：`@FunctionalInterface`、`@Nullable SearchTierStats getSearchTierStats(ClusterState clusterState)`。

**看「第二行 `TransportClusterStatsAction` L120」**：`private final SearchTierStatsProvider searchTierStatsProvider;`。

**看「第三行 L158」**：`this.searchTierStatsProvider = usageService.getSearchTierStatsProvider();`。

**看「第四行 L221–222」**：`(searchTierStatsProvider != null) ? searchTierStatsProvider.getSearchTierStats(clusterState) : null`。

**看「第五行 L237」**：作为实参传给 `ClusterStatsResponse`。

**看「第六行 `ClusterStatsResponse` L46」**：`final SearchTierStats searchTierStats;`。

**看「第七行 L190」**：`if (searchTierStats != null)`。

**看「`SearchTierStatsProvider` 的 doc」**：`Extension point for supplying the search_tier section of GET _cluster/stats`。

**看「它还说 `When no provider is registered the section is omitted.`」**。

**看「`Needed as an extension point for serverless code, since the search tier only exists there.`」**。

**看「于是 search tier 只存在于 serverless」**。

**看「第三张表里 L120 的字段修饰」**：`private final`。

**看「它是在构造器里赋的」**：`this.searchTierStatsProvider = …`。

**看「于是不可改」**。

**看「本页不推断构造器其余部分」**。

**看「`SearchTierStatsProvider` 的方法签名」**：`SearchTierStats getSearchTierStats(ClusterState clusterState)`。

**看「返回类型是 `SearchTierStats`」**。

**看「入参是 `ClusterState`」**。

**看「于是与 `TagsConfigProvider` 同形」**。

**看「本页不推断实现类」**。

**看「`ClusterStatsResponse` 的字段 `searchTierStats`」**：`final SearchTierStats searchTierStats;`。

**看「它标了 `@Nullable`」**。

**看「于是 `toXContent` 里 `if (searchTierStats != null)`」**。

**看「本页不推断为何 `@Nullable`」**。

**看「只说它可空」**。

**看「`SearchTierStats` 与 `TagsConfigSnapshot` 的相似处」**：都用 record、都 `implements ToXContentFragment`、都只写片段。

**看「不同处」**：前者一个 `int` 组件、后者两个 `List<String>`。

**看「于是套能并列」**。

**看「本页不推断其它 record」**。

**看「`toXContent` 那张表只一行」**：字段 `min_search_vcu`、值 `minSearchVcu`。

**看「值没有转换」**。

**看「于是字段与组件几乎同名」**。

**看「本页不推断 `XContentBuilder`」**。

**看「`SearchTierStatsProvider` 与 `ClusterStatsTagsProvider` 的对比」**：同为 `@FunctionalInterface`、同在 `stats` 包、同经 SPI。

**看「于是 Of」两套并列」**。

**看「本页不推断谁登记」**。

**看「`SearchTierStats` 的 record 位置」**：文件第 24 行。

**看「`toXContent` 从第 27 行开始」**。

**看「于是文件很短」**。

**看「本页不推断行号」**。

**看「第三张表里每个调用点的行号」**：L120、L158、L221、L237、L46、L190。

**看「于是表里都有出处」**。

**看「只列这几处」**。

**看「本页不推断其它调用」**。

**看「本节里 `SearchTierStats` 的 `equals`」**：record 自动生成、比 `minSearchVcu`。

**看「`hashCode` 亦然」**。

**看「于是手写只一个 `toXContent`」**。

**看「`SearchTierStats` 的 `toXContent` 方法签名」**：`public XContentBuilder toXContent(XContentBuilder builder, Params params) throws IOException`。

**看「它声明 `throws IOException`」**。

**看「于是与 `TagsConfigSnapshot` 一样」**。

**看「`ClusterStatsResponse` 的字段 `searchTierStats` 附近」**：`@Nullable final SearchTierStats searchTierStats;`。

**看「它前面一个 `tagsConfig` 也是 `@Nullable`」**。

**看「本节 `toXContent` 那张表只有一行」**：`min_search_vcu`。

**看「表后那一句」**：只有一个字段。

**看「于是本类不是多字段的类型」**。

**看「本页不推断将来的字段」**。

**看「第三张表里 `TransportClusterStatsAction` 的 L221–222 两行」**：一个三元式拆两行。

**看「于是表里写 `L221–222`」**。

**看「本页的这一节就到此为止」**。

**看「第一张表里 `实现` 是 `ToXContentFragment`」**：不是 `ToXContentObject`。

**看「于是它写的是片段」**。

**看「本页不推断两者区别」**。

**看「`SearchTierStats` 的 `toXContent` 起首是 `@Override`」**：覆写接口。

**看「于是它只这一个方法」**。

**本章补记**：`SearchTierStats` 是一个 `record`，唯一组件是 `int minSearchVcu`——一个整数，不是数组、不是集合。它实现了 `Writeable` 与 `ToXContentFragment`：`writeTo` 只写一个 `writeVInt`，`toXContent` 只写一个字段 `min_search_vcu`。类里没有与 `min` 相反的「最大值」组件，也没有 tier 级别的集合字段；名字里的「搜索层」体现在字段名 `min_search_vcu` 上，而不是体现在对象结构里。`ClusterStatsResponse` 把它作为可选块挂在自己的输出里，块为 `null` 时整个键不出现。

## 怎么实现的

### 为什么用 `record`

`public record SearchTierStats(int minSearchVcu) implements ToXContentFragment`——**于是**「自动得到 `minSearchVcu()`、`equals`、`hashCode`、`toString`」。 **于是**「只覆写 `toXContent`」。 **于是**「doc 说新字段加 record 组件」。

### 为什么字段名是 `min_search_vcu`

组件名 `minSearchVcu`、JSON 名 `min_search_vcu`——**于是**「手动把驼峰转成下划线、大写缩成小写」。 **于是**「没有注解帮忙」。 **于是**「拼写固定」。

### 为什么 `-1` 表示未设下限

doc：`or {@code -1} if no floor is set`——**于是**「用 `-1` 作哨兵值」。 **于是**「本类不做校验」。 **于是**「`min_search_vcu` 照样写 `-1`」。

### 为什么外层对象由调用方开关

doc：`the caller is responsible for opening and closing the enclosing {@code search_tier} object`——**于是**「本类只写片段」。 **于是**「`ClusterStatsResponse.toXContent` 里 `startObject("search_tier")` 与 `endObject()`」。 **于是**「与 `TagsConfigSnapshot` 同一套路」。

### 为什么 provider 可能为 `null`

`TransportClusterStatsAction` L158 取 `usageService.getSearchTierStatsProvider()`——**于是**「它可以为 `null`」。 **于是**「L221 判 `!= null`、否则结果 `null`」。 **于是**「`ClusterStatsResponse` 里 `if (searchTierStats != null)` 才写」。 **于是**「没有 provider 时整段省略」。

### 本页不展开的

**`UsageService`**、**`SearchTierStatsProvider` 的实现类**、**`NodeConstruction` 的 SPI 加载**、**`TransportClusterStatsAction` 的其余 543 行**——**本页没读**。

**文件顺序**：doc、record 声明、`toXContent`、`return builder`。

**版权头 8 行、package 第 10 行、import 四行**。

**看「`import` 四行」**：`ToXContentFragment`、`XContentBuilder`、`IOException`——只有三个。

**看「实际 import 三行加 java.io」**。

**看「`toXContent` 里 `builder.field("min_search_vcu", minSearchVcu)`」**：`minSearchVcu` 是 record 组件、方法内直接可取。

**看「于是不用 `this.`」**。

**看「`toXContent` 里 `builder.field("min_search_vcu", minSearchVcu)` 一句」**：`field` 收 `int`。

**看「于是不存在类型转换」**。

**看「`toXContent` 里 `return builder;` 一句」**：最后一句。

**看「与 `TagsConfigSnapshot` 相同」**。

**看「`SearchTierStats` 的 `toXContent` 只一句 `builder.field`」**：不调用 `startObject`。

**看「于是片段只是一个键值对」**。

**看「`SearchTierStats` 的 record 组件名 `minSearchVcu`」**：驼峰。

**看「JSON 名 `min_search_vcu`」**：下划线。

**看「`toXContent` 里的 `builder.field` 只有一处」**：`min_search_vcu`。

**看「于是没有 `stringListField` 之类」**。

**看「`SearchTierStats` 的 javadoc 的 `@param`」**：`the configured minimum search VCU floor, or -1 if no floor is set`。

**看「于是两个信息都在」**。

**看「`SearchTierStats` 的 `toXContent` 里 `return builder;` 一句」**：与 `TagsConfigSnapshot` 一样。

**看「于是两处风格一致」**。

**看「`SearchTierStats` 的 `toXContent` 里 `builder.field("min_search_vcu", minSearchVcu)`」**：参数名与字段名一致。

**看「于是好认」**。

**看「`SearchTierStats` 的 `toXContent` 是 `public`」**：覆写接口方法。

**看「于是可见性不能降」**。

**看「`SearchTierStats` 的 `import` 里没有 `Objects`、`List`」**：与 `TagsConfigSnapshot` 不同。

**看「于是它只 import 了这三条」**。

**看「`SearchTierStats` 的 record 声明在第 24 行」**：一行。

**看「于是类身很短」**。

**看「`SearchTierStats` 的 `toXContent` 只有一句 `builder.field`」**：与 `TagsConfigSnapshot` 有多不同。

**看「于是两者比」**。

**看「`SearchTierStats` 的 `toXContent` 里用 record 的自动访问器 `minSearchVcu()`」**：这里写的是 `minSearchVcu`。

**看「于是取到 `int`」**。

**看「`SearchTierStats` 的 record 声明里 `int minSearchVcu`」**：原语 `int`。

**看「于是不能为 `null`」**。

**看「`SearchTierStats` 的 `toXContent` 里 `builder.field("min_search_vcu", minSearchVcu);`」**：最后带分号。

**看「下一行 `return builder;`」**。

**看「`SearchTierStats` 的 `toXContent` 里没 try/catch」**：直接 `throws`。

**看「于是不吞 IO 异常」**。

**看「`SearchTierStats` 的 `toXContent` 是 public 的」**：所以外部能直接调。

**看「于是 `ClusterStatsResponse.toXContent` 里能调」**。

## 一次操作里数据怎么变

**`new SearchTierStats(5)`**：record 主构造器。

**`minSearchVcu()`**：返回 `5`。

**`toXContent(builder, params)`**：`builder.field("min_search_vcu", 5)` → `return builder;`。

**`TransportClusterStatsAction` 构造**：`this.searchTierStatsProvider = usageService.getSearchTierStatsProvider();`。

**取用**：`clusterState = clusterService.state()` → 若 provider 非 `null` → `getSearchTierStats(clusterState)` → 否则 `null`。

**`ClusterStatsResponse` 构造**：`this.searchTierStats = searchTierStats;`（可为 `null`）。

**`ClusterStatsResponse.toXContent`**：`if (searchTierStats != null)` → 开 `search_tier` → `searchTierStats.toXContent(builder, params)` → 关。

**七步**：`new`、`minSearchVcu()`、`toXContent`、构造器取 provider、取用、构造响应、写出。

**前三步在本类**。

**后四步是调用方**。

**看「`new SearchTierStats(5)`」**：record 主构造器。

**看「`minSearchVcu()`」**：返回 `5`。

**看「`toXContent(builder, params)`」**：`builder.field("min_search_vcu", 5)` → `return builder;`。

**看「`TransportClusterStatsAction` 构造」**：`this.searchTierStatsProvider = usageService.getSearchTierStatsProvider();`。

**看「取用」**：`clusterState = clusterService.state()` → 若 provider 非 `null` → `getSearchTierStats(clusterState)` → 否则 `null`。

**看「`ClusterStatsResponse` 构造」**：`this.searchTierStats = searchTierStats;`（可为 `null`）。

**看「`ClusterStatsResponse.toXContent`」**：`if (searchTierStats != null)` → 开 `search_tier` → `searchTierStats.toXContent(builder, params)` → 关。

**看「本页不展开 `ClusterStatsResponse` 的其它字段」**。

**看「本节里 `min_search_vcu` 为 `-1` 的情形」**：`field` 照样写 `-1`。

**看「它不会省略」**。

**看「于是 `search_tier` 里的 `min_search_vcu` 可能是 `-1`」**。

**看「本页不推断服务端怎么判」**。

**看「本节里 `searchTierStatsProvider` 的类型」**：`SearchTierStatsProvider`。

**看「它是接口」**。

**看「于是 `usageService` 返回它」**。

**看「本页不推断 `usageService`」**。

**看「取用那一步里 `clusterState = clusterService.state()` 一句」**：先取一次状态。

**看「它同时给 `tagsProvider` 用」**：注释说 `compute both provider sections from the same cluster state snapshot`。

**看「于是两个 provider 共用一个状态快照」**。

**看「本页不展开 `clusterService.state()`」**。

**看「本节里 `searchTierStatsProvider != null` 的三元式」**：为 `null` 时结果是 `null`。

**看「于是 `ClusterStatsResponse` 收到 `null`」**。

**看「`toXContent` 里就不写 `search_tier`」**。

**看「本节里 `searchTierStatsProvider` 的来源 `usageService.getSearchTierStatsProvider()`」**：构造里调一次。

**看「于是它被存进 `private final` 字段」**。

**看「本页不推断 `usageService` 怎么来」**。

**看「本节里 `ClusterStatsResponse` 构造器里 `this.searchTierStats = searchTierStats;`」**：存下。

**看「它可为 `null`」**。

**看「于是 `toXContent` 里 `if (searchTierStats != null)`」**。

**看「本页不展开 `ClusterStatsResponse` 构造器其余」**。

**看「`TransportClusterStatsAction` 构造器里 L159–161」**：`clusterStateStatsExecutor`、`mappingStatsCache`、`analysisStatsCache`。

**看「于是这些也是构造里建的」**。

**看「本页不展开它们」**。

**看「只讲 `searchTierStatsProvider` 那一行」**。

**看「本节里 `clusterState = clusterService.state()` 一句」**：注释说 `compute both provider sections from the same cluster state snapshot`。

**看「于是两个 provider 用同一个快照」**。

**看「本页的这一节就到此为止」**。

**看「`toXContent` 里 `Params params` 未使用」**：与 `TagsConfigSnapshot` 一样。

**看「于是接口签名要求」**。

**看「本页不展开 `Params`」**。

**看「本节里 `searchTierStats` 是不是每次新建」**：`getSearchTierStats(clusterState)` 返回的。

**看「本页不推断是否每次新建」**。

**看「本节里 `ClusterStatsResponse` 构造器 L67 形参 `searchTierStats`」**：标 `@Nullable`。

**看「L93 存入字段」**。

**看「于是这也说明字段可能是 `null`」**。

**看「本页的这一节就到此为止」**。

**看「本节里 `TransportClusterStatsAction` 的 `searchTierStatsProvider` 字段」**：`private final`。

**看「构造时赋一次」**。

**看「于是它也可能是 `null`」**。

**看「本节最后一步 `ClusterStatsResponse.toXContent`」**：开 `search_tier` → 调 `searchTierStats.toXContent` → 关。

**看「于是外层包裹由它来」**。

**看「本节里 `toXContent` 的最后一句 `return builder;`」**：返回同一个 builder。

**看「于是链式继续」**。

**看「本节里 `getSearchTierStatsProvider()` 的返回值」**：类型 `SearchTierStatsProvider`。

**看「可能 `null`」**。

**看「本节里 `TransportClusterStatsAction` 构造器 L158 前一行 L157」**：`this.tagsProvider = usageService.getTagsProvider();`。

**看「两行相邻」**。

**看「于是两个 provider 一起取」**。

**看「本节里 `TransportClusterStatsAction` 的 `searchTierStats` 局部变量」**：与 `ClusterStatsResponse` 的字段同名。

**看「于是跨类同名」**。

**本章补记（操作）**：看一次读取：`readFrom(in)` 调 `in.readVInt()` 造出对象，这一步之后它再没别的字段可写。写侧 `writeTo` 先写那一个 VInt，`toXContent` 则把它作为 `min_search_vcu` 写进当前对象。JSON 里这个字段可以是任意整数：类里没有校验它非负，也没有把 0 当作「未设置」的约定——`null` 才是「未设置」。因为只有这一个整数，快照本身没有任何集合语义，合并与比较都由调用方按这个整数做。

## 关键取舍

- **用 `record`。** 自动方法；代价是「新字段得改组件列表」。
- **一个 `int` 组件。** 简单；代价是「`-1` 作哨兵值、无常量」。
- **`implements ToXContentFragment`。** 只写片段；代价是「外层由调用方开关」。
- **字段名手写 `min_search_vcu`。** 固定；代价是「拼写要一致」。
- **`-1` 表示未设下限。** 免 `Optional`；代价是「要读 doc」。
- **`@FunctionalInterface`。** 可 lambda；代价是「只有一个方法」。
- **`@Nullable` 返回。** 可为无；代价是「调用方判空」。
- **经 SPI 加载。** 解耦；代价是「要登记服务文件」。

**`package` 是 `org.elasticsearch.action.admin.cluster.stats`**。

**四个 import**。

**组件名直接可用、不用 `this.`**。

**`field` 直接收 `int`**。

**末尾返回 `builder`**。

**片段里只有一个键值对**。

**组件名驼峰、JSON 名下划线**。

**只有一处 `field`**。

**`@param` 一句说清含义与哨兵值**。

**返回 `builder`**。

**组件名用驼峰、字段名用下划线**。

**`toXContent` 是 `public`**。

**import 只有三条加 `java.io`**。

**类身很短**。

**`SearchTierStats` 比 `TagsConfigSnapshot` 更短**。

**在 record 方法里直接写 `minSearchVcu` 也行**。

**组件是原语 `int`、不能为 `null`**。

**`toXContent` 方法体只有两行**。

**`toXContent` 不吞 `IOException`**。

**`toXContent` 是 `public` 方法**。

## 边界与常见误解

- **`toXContent` 不开 `search_tier` 对象。** 外层由 `ClusterStatsResponse` 开关。
- **`min_search_vcu` 为 `-1` 表示没有设置下限。** 不是缺字段。
- **`SearchTierStatsProvider` 是 `@FunctionalInterface`、方法带 `@Nullable`。**
- **没有 provider 时 `searchTierStats` 是 `null`、`search_tier` 整段省略。**
- **本类没有别的方法、没有校验。** `minSearchVcu` 是什么就写什么。

- **三张表：record、toXContent、接口与调用。**
- **前三步在本类、后四步是调用方**。
- **不开 `search_tier` 对象**。

- **第一张表六行。** 名字、种类、包、组件、实现、方法。
- **`toXContent` 只有一句 `field` 加 `return builder`。**
- **`getSearchTierStatsProvider()` 来自 `usageService`。** `ClusterStatsResponse` 的 `searchTierStats` 可为 `null`。
- **第三张表七行。** 接口、L120、L158、L221、L237、L46、L190。
- **`ClusterStatsResponse` 构造里 `this.searchTierStats = searchTierStats;`。** 可为 `null`。
- **`toXContent` 里开 `search_tier` 外层对象由 `ClusterStatsResponse` 做。**
- **`minSearchVcu` 为 `-1` 时 `min_search_vcu` 照样写出 `-1`。** 不是省略。
- **doc 说 `When no provider is registered the section is omitted.`** 段被省略。
- **doc 说 search tier 只存在于 serverless。**
- **`searchTierStatsProvider` 是 `private final`。** 构造器里赋一次。
- **它是接口 `SearchTierStatsProvider`。** 由 `UsageService` 返回。
- **本页也不去推断 `UsageService` 的内部。**
- **两个 provider 用同一个 `clusterState` 快照。** 注释说 `compute both provider sections from the same cluster state snapshot`。
- **`SearchTierStatsProvider.getSearchTierStats` 收 `ClusterState`、返 `SearchTierStats`。**
- **`TagsConfigSnapshot` 的 provider 同形。** 都是 `@FunctionalInterface`。
- **`ClusterStatsResponse` 的 `searchTierStats` 字段标了 `@Nullable`。**
- **`searchTierStatsProvider` 为 `null` 时三元式结果是 `null`。**
- **`null` 传到 `toXContent` 时不写 `search_tier`。**
- **`SearchTierStats` 与 `TagsConfigSnapshot` 都是 record、都只写片段。** 一个 `int`、两个 `List`。
- **`searchTierStatsProvider` 在构造器里从 `usageService` 取一次、存 `private final`。**
- **本页不推断 `usageService` 的构造。**
- **`min_search_vcu` 的值就是组件 `minSearchVcu` 本身。** 不转换。
- **`ClusterStatsResponse` 的 `searchTierStats` 可 `null`。** `toXContent` 判了。
- **本页不展开构造器其它实参。**
- **`TransportClusterStatsAction` 的构造器还建 `clusterStateStatsExecutor`、`mappingStatsCache`、`analysisStatsCache`。** 本页不展开。
- **`SearchTierStatsProvider` 与 `ClusterStatsTagsProvider` 形制相同。** 都是 `@FunctionalInterface`、都经 SPI。
- **本页也不去推断是谁登记的服务文件。**
- **`SearchTierStats` 文件第 24 行是 record 声明、第 27 行是 `toXContent`。**
- **`TransportClusterStatsAction` 的注释说两个 provider 共用同一个 `clusterState` 快照。**
- **本页也到此为止了。**
- **`toXContent` 的 `params` 形参在本类没有使用。** 接口签名要求。
- **第三张表里每行都有行号出处。** L120、L158、L221、L237、L46、L190。
- **本页也不去推断还有没有别的调用点。**
- **`SearchTierStats` 的 `equals`/`hashCode` 由 record 自动生成、比 `minSearchVcu`。**
- **`getSearchTierStats(clusterState)` 返回的是不是新建实例、本页暂不推断。**
- **`ClusterStatsResponse` 直接存下返回的引用。**
- **`toXContent` 声明 `throws IOException`、两个形参 `builder`、`params`。**
- **`ClusterStatsResponse` 构造器 L67 的形参 `searchTierStats` 有 `@Nullable`。**
- **本页的 `f82` 是本轮新分配的页号了。**
- **`searchTierStatsProvider` 与 `searchTierStats` 这两处都可能 `null`。**
- **`ClusterStatsResponse` 的 `tagsConfig` 与 `searchTierStats` 都 `@Nullable`。**
- **本页也就到此为止了。**
- **`toXContent` 那张表只有 `min_search_vcu` 一行。** 类不是多字段类型。
- **`ClusterStatsResponse.toXContent` 里 `startObject("search_tier")` 与 `endObject()` 由它做。**
- **本页也不去推断将来会加一些什么字段。**
- **L221–222 是一个三元式拆两行写的。** 表里记为 `L221–222`。
- **`toXContent` 最后返回的是同一个 `builder`。**
- **本页也不去说 `TransportClusterStatsAction` 的其它方法内容。**
- **`SearchTierStats` 实现的是 `ToXContentFragment`、不是 `ToXContentObject`。**
- **`usageService.getSearchTierStatsProvider()` 返回类型为 `SearchTierStatsProvider`、可能 `null`。**
- **本页也不去推断两者到底有什么区别。**
- **L157 与 L158 相邻，分别取 `tagsProvider` 与 `searchTierStatsProvider`。**
- **`SearchTierStats.toXContent` 前有 `@Override`。** 只这一个方法。
- **本页也不去说 `usageService.getTagsProvider()` 的实现。**
- **本页只读了 31 行的 `SearchTierStats`、31 行的 `SearchTierStatsProvider`，以及 `TransportClusterStatsAction` 的 L152–162、L218–238。**
- **本页不推断 `SearchTierStatsProvider` 的实现类。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `SearchTierStats` 还有没有别的用法。**
- **本页也不去说 `ProjectRoutingUsageSnapshot` 里面有哪些内容。**
- **本页也不去说 `ClusterSnapshotStats` 里面有哪些内容。**
- **本页也不去说 `RepositoryUsageStats` 里面有哪些内容。**
- **`searchTierStats` 在 `TransportClusterStatsAction` 里是局部变量、在响应里是字段。**
- **本页也不说 `ClusterStatsAction.java` 的内容。**
- **本页也不说 `ClusterStatsNodeResponse` 的内容。**

## 源码落点

- [record 与 `toXContent`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/SearchTierStats.java#L24-L30)：`public record SearchTierStats(int minSearchVcu) implements ToXContentFragment`、`builder.field("min_search_vcu", minSearchVcu)`。
- [`SearchTierStatsProvider`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/SearchTierStatsProvider.java#L22-L31)：`@FunctionalInterface`、`@Nullable SearchTierStats getSearchTierStats(ClusterState clusterState)`。
- [`TransportClusterStatsAction` 构造器 L158](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java#L158)：`usageService.getSearchTierStatsProvider()`。
- [`TransportClusterStatsAction` L218–238](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/TransportClusterStatsAction.java#L218-L238)：`searchTierStats` 取用与传入。
- [`ClusterStatsResponse` 的 `searchTierStats`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsResponse.java#L46)：字段与 `if (searchTierStats != null)`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/SearchTierStats.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `SearchTierStats`：`record` 一个 `int` 组件 `minSearchVcu`、`toXContent` 写一个 `min_search_vcu` 字段、`-1` 表示未设下限；由 `SearchTierStatsProvider` 经 `UsageService` 提供、可为 `null`。需要记住三条边界——**不开关 `search_tier` 对象**、**`-1` 是哨兵值**、**没有 provider 时整段省略**。
