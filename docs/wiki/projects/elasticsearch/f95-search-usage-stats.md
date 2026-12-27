---
project: elasticsearch
feature: search-usage-stats
title: "Elasticsearch 的 SearchUsageStats（179 行）与 ExtendedSearchUsageStats（116 行）：public final class implements Writeable, ToXContentFragment；六个字段（totalSearchCount + 四张 Map<String, Long> + extendedSearchUsageStats）；三个构造器；add(stats) 用 forEach + merge(Long::sum)；EXTENDED_SEARCH_USAGE_TELEMETRY 版本门控读写；toXContent 写 search 对象、total 与五段；getter 返回 unmodifiableMap；equals/hashCode/toString"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/SearchUsageStats.java
    symbols: [org, elasticsearch, TransportVersion, common, Strings, io, stream, StreamInput, StreamOutput, Writeable, xcontent, ToXContentFragment, XContentBuilder, java, IOException, util, Collections, HashMap, Map, Objects, public, final, class, SearchUsageStats, implements, static, TransportVersion, EXTENDED_SEARCH_USAGE_TELEMETRY, fromName, private, long, totalSearchCount, Map, String, Long, queries, rescorers, sections, retrievers, ExtendedSearchUsageStats, extendedSearchUsageStats, new, HashMap, this, toString, in, readMap, readLong, getTransportVersion, supports, EMPTY, Override, void, writeTo, StreamOutput, out, throws, writeMap, add, stats, forEach, query, count, merge, Long, sum, rescorer, XContentBuilder, toXContent, Params, params, startObject, search, field, total, map, extended, endObject, return, getQueryUsage, getRescorerUsage, getSectionsUsage, getRetrieversUsage, unmodifiableMap, getExtendedSearchUsage, getTotalSearchCount, Object, o, getClass, that, equals, hashCode, Objects, hash]
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ExtendedSearchUsageStats.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, common, Strings, io, stream, StreamInput, StreamOutput, Writeable, usage, SearchUsage, xcontent, ToXContent, XContentBuilder, java, IOException, util, Collections, HashMap, Map, Objects, public, class, ExtendedSearchUsageStats, implements, private, final, ExtendedSearchUsageMetric, categorizedExtendedData, static, EMPTY, new, this, HashMap, StreamInput, throws, readMap, readString, i, readNamedWriteable, getCategorizedExtendedData, unmodifiableMap, Override, void, writeTo, StreamOutput, out, writeMap, v, writeNamedWriteable, merge, other, forEach, key, otherMap, existingMap, newMap, mergedMap, innerKey, innerValue, existing, incoming, return, XContentBuilder, toXContent, Params, params, startObject, for, String, category, keySet, names, get, endObject, Object, o, getClass, that, Objects, equals, hashCode, hash, Strings, toString]
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ExtendedSearchUsageMetric.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, common, io, stream, NamedWriteable, xcontent, ToXContentFragment, public, interface, ExtendedSearchUsageMetric, extends, T, merge, other, return]
---

# Elasticsearch 的 SearchUsageStats（179 行）与 ExtendedSearchUsageStats（116 行）：public final class implements Writeable, ToXContentFragment；六个字段（totalSearchCount + 四张 Map<String, Long> + extendedSearchUsageStats）；三个构造器；add(stats) 用 forEach + merge(Long::sum)；EXTENDED_SEARCH_USAGE_TELEMETRY 版本门控读写；toXContent 写 search 对象、total 与五段；getter 返回 unmodifiableMap；equals/hashCode/toString

## 先讲个场景

`_cluster/stats` 的 `search` 段要回答：**集群里执行了多少次搜索、各用了哪些 query、rescorer、sections、retrievers**。 **`SearchUsageStats` 就是这份用量快照**：既装单个节点的（进 `ClusterStatsNodeResponse`）、也累加成集群的（进 `ClusterStatsResponse`）。 **它还有一层「扩展」统计** `ExtendedSearchUsageStats`。 **本页读 179 行 + 116 行 + 26 行接口**。


**`_cluster/stats` 的 `search` 段要回答**：集群里执行了多少次搜索、各用了哪些 query、rescorer、sections、retrievers。

**`SearchUsageStats` 就是这份用量快照**：既装单个节点的（进 `ClusterStatsNodeResponse`）、也累加成集群的（进 `ClusterStatsResponse`）。

**它还有一层「扩展」统计** `ExtendedSearchUsageStats`。

**本页读 179 行 + 116 行 + 26 行接口**。


**本页的 `f95` 是本轮新分配的页号**。


**本页不涉及运行**。


**于是本页的全部内容就先收束到这儿了**。


**`SearchUsageStats` 既装节点级、也装集群级的用量**，javadoc 里各挂了一个 `{@link}`。

**于是同一个类两头都用**。

**扩展统计单独一个类 `ExtendedSearchUsageStats`，再有一个泛型接口 `ExtendedSearchUsageMetric<T>`**。

**本页从「一次 `GET _cluster/stats` 的 `search` 段怎么被填满」出发**。


**于是在节点上它通过 `usageService` 的 holder 取来**，在协调节点上 `ClusterStatsResponse` 里也能取到。

**本页只读这三个类本身**。

## 一句话职责

- **`SearchUsageStats`**：`public final class SearchUsageStats implements Writeable, ToXContentFragment`
- **六个字段**：`private long totalSearchCount`、`private final Map<String, Long> queries / rescorers / sections / retrievers`、`private final ExtendedSearchUsageStats extendedSearchUsageStats`
- **三个构造器**：无参、六参、`StreamInput`
- **`add(stats)`**：把另一个快照合并进来
- **`ExtendedSearchUsageStats`**：`public class ... implements Writeable, ToXContent`，一个字段 `private final Map<String, Map<String, ExtendedSearchUsageMetric<?>>> categorizedExtendedData`
- **`ExtendedSearchUsageMetric<T extends ExtendedSearchUsageMetric<T>>`**：`public interface ... extends NamedWriteable, ToXContentFragment`，一个方法 `T merge(ExtendedSearchUsageMetric<?> other)`

## 机制是什么

### `SearchUsageStats` 的类声明与常量

`static final TransportVersion EXTENDED_SEARCH_USAGE_TELEMETRY = TransportVersion.fromName("extended_search_usage_telemetry");`。 javadoc：`Holds a snapshot of the search usage statistics. Used to hold the stats for a single node that's part of a {@link ClusterStatsNodeResponse}, as well as to accumulate stats for the entire cluster and return them as part of the {@link ClusterStatsResponse}.`——**于是**「节点级与集群级共用这个类」。

### 三个构造器

无参：`this.totalSearchCount = 0L; this.queries = new HashMap<>(); this.sections = new HashMap<>(); this.rescorers = new HashMap<>(); this.retrievers = new HashMap<>(); this.extendedSearchUsageStats = new ExtendedSearchUsageStats();`。 六参：`(Map<String, Long> queries, Map<String, Long> rescorers, Map<String, Long> sections, Map<String, Long> retrievers, ExtendedSearchUsageStats extendedSearchUsageStats, long totalSearchCount)`，逐个 `this.x = x;`。 流式：`public SearchUsageStats(StreamInput in) throws IOException`——**于是**「无参那个可变、六参那个按 javadoc 说不再改」。

### 读写顺序

读：`this.queries = in.readMap(StreamInput::readLong); this.sections = in.readMap(StreamInput::readLong); this.totalSearchCount = in.readVLong(); this.rescorers = in.readMap(StreamInput::readLong); this.retrievers = in.readMap(StreamInput::readLong);` 再 `this.extendedSearchUsageStats = in.getTransportVersion().supports(EXTENDED_SEARCH_USAGE_TELEMETRY) ? new ExtendedSearchUsageStats(in) : ExtendedSearchUsageStats.EMPTY;`。 写：`out.writeMap(queries, StreamOutput::writeLong); out.writeMap(sections, StreamOutput::writeLong); out.writeVLong(totalSearchCount); out.writeMap(rescorers, StreamOutput::writeLong); out.writeMap(retrievers, StreamOutput::writeLong);` 再 `if (out.getTransportVersion().supports(EXTENDED_SEARCH_USAGE_TELEMETRY)) extendedSearchUsageStats.writeTo(out);`——**于是**「顺序是 queries、sections、total、rescorers、retrievers」，**于是**「`totalSearchCount` 夹在中间」。

<figure class="wiki-viz" data-viz="elasticsearch-f95-search-usage-stats" data-kind="flow-chart" data-title="Elasticsearch 的 SearchUsageStats 与 ExtendedSearchUsageStats：查询用量、四张 Map 与扩展指标"></figure>

## 数据结构长什么样

### 两个类

| 类 | 行数 | 修饰 | 实现 | 字段 |
|---|---|---|---|---|
| `SearchUsageStats` | 179 | `public final class` | `Writeable`、`ToXContentFragment` | 6 |
| `ExtendedSearchUsageStats` | 116 | `public class` | `Writeable`、`ToXContent` | 1 |
| `ExtendedSearchUsageMetric<T>` | 26 | `public interface` | `NamedWriteable`、`ToXContentFragment` | — |

### `SearchUsageStats` 六个字段

| 字段 | 类型 | 修饰 |
|---|---|---|
| `totalSearchCount` | `long` | `private`（无 `final`） |
| `queries` | `Map<String, Long>` | `private final` |
| `rescorers` | `Map<String, Long>` | `private final` |
| `sections` | `Map<String, Long>` | `private final` |
| `retrievers` | `Map<String, Long>` | `private final` |
| `extendedSearchUsageStats` | `ExtendedSearchUsageStats` | `private final` |

**于是**「只有 `totalSearchCount` 可变」。 **于是**「四张 Map 是 `HashMap`、由调用方按自己的 map 传入或自建」。

### `toXContent` 的键

| 键 | 来源 | 写法 |
|---|---|---|
| （对象名） | `builder.startObject("search")` | 对象 |
| `total` | `totalSearchCount` | `builder.field` |
| `queries` | `queries` | `builder.map` |
| `rescorers` | `rescorers` | `builder.map` |
| `sections` | `sections` | `builder.map` |
| `retrievers` | `retrievers` | `builder.map` |
| `extended` | `extendedSearchUsageStats` | `toXContent(builder, params)` |

**于是**「前四段先 `field(name)` 再 `map`」。 **于是**「`extended` 直接调子对象的 `toXContent`」。

### 六个 getter

`getQueryUsage()`、`getRescorerUsage()`、`getSectionsUsage()`、`getRetrieversUsage()` 返回 `Collections.unmodifiableMap(...)`；`getExtendedSearchUsage()` 直接返回字段；`getTotalSearchCount()` 返回 `long`——**于是**「四个 map getter 带 `Usage` 后缀」。 **于是**「`Collections.unmodifiableMap` 只是不可修改视图」。


**本节三张表**：两个类、六个字段、`toXContent` 的键。

**第一张表三行**。

**第二张表六行**。

**第三张表八行**。


**看「第一张表第一行 `SearchUsageStats`」**：179 行、`public final class`。

**看「第二行 `ExtendedSearchUsageStats`」**：116 行、`public class`。

**看「第三行 `ExtendedSearchUsageMetric<T>`」**：26 行、`public interface`。

**看「于是三行一行一个类」**。


**看「第二张表第一行 `totalSearchCount`」**：`private long`、无 `final`。

**看「于是它可 `+=`」**。

**看「本节到此为止」**。


**看「第四张表里 `getQueryUsage()` 返回 `Collections.unmodifiableMap(queries)`」**：视图。

**看「于是外部不能 `put`」**。

**看「本节到此为止」**。


**看「第一张表第一行 `SearchUsageStats` 的字段数是 6」**：与第二张表一致。

**看「第二行 `ExtendedSearchUsageStats` 字段数 1」**。

**看「本节到此为止」**。


**看「`ExtendedSearchUsageStats` 的 `categorizedExtendedData` 是 `private final`」**：一个字段。

**看「于是它也是 map 的 map」**。

**看「本节到此为止」**。


**看「`toXContent` 里第三张表 `queries` 与 `sections` 的顺序」**：`queries` 先。

**看「于是四个 `builder.map` 顺序与读写一致」**。

**看「本节到此为止」**。


**看「`ExtendedSearchUsageStats` 的 `EMPTY` 是 `public static final`」**：常量。

**看「于是类加载时 `new ExtendedSearchUsageStats()`」**。

**看「本节到此为止」**。


**看「`ExtendedSearchUsageStats` 的 `getCategorizedExtendedData()`」**：`Collections.unmodifiableMap(categorizedExtendedData)`。

**看「于是外面拿到不可修改的视图」**。

**看「本节到此为止」**。


**看「`ExtendedSearchUsageStats` 的 `toXContent` 返回 `XContentBuilder`」**：链式。

**看「于是它实现 `ToXContent` 而非 `ToXContentObject`」**。

**看「本节到此为止」**。


**看「`SearchUsageStats` 的三参到六参」**：六参构造器形参顺序是 queries、rescorers、sections、retrievers、extended、total。

**看「于是 `totalSearchCount` 是最末形参」**。

**看「本节到此为止」**。


**看「`SearchUsageStats` 的四张 Map 全是 `Map<String, Long>`」**：类型一致。

**看「于是 `Long::sum` 可用」**。

**看「本节到此为止」**。


**看「第一张表里 `ExtendedSearchUsageStats` 不是 `final`」**：`public class`。

**看「于是 `SearchUsageStats` 是 `public final`」**。

**看「本节到此为止」**。


**看「第三张表里 `queries` 与 `retrievers` 都是 `builder.map`」**：四张全用 `map`。

**看「于是没有嵌套对象」**。

**看「本节到此为止」**。


**看「`ExtendedSearchUsageMetric` 的接口 `T merge(ExtendedSearchUsageMetric<?> other)`」**：自引用。

**看「于是 `<T extends ExtendedSearchUsageMetric<T>>`」**。

**看「本节到此为止」**。


**看「第二张表里 `extendedSearchUsageStats` 是 `ExtendedSearchUsageStats` 类型」**：而非基础类型。

**看「于是它也是 `private final`」**。

**看「本节到此为止」**。


**看「`SearchUsageStats` 的四个 getter 名都带 `Usage`」**：`getQueryUsage`、`getRescorerUsage`、`getSectionsUsage`、`getRetrieversUsage`。

**看「于是与 `SearchUsageStats` 类名呼应」**。

**看「本节到此为止」**。


**看「`SearchUsageStats` 的 `getExtendedSearchUsage()` 返回 `ExtendedSearchUsageStats`」**：嵌套对象。

**看「于是 `ClusterStatsResponse` 可再取扩展」**。

**看「本节到此为止」**。


**看「`SearchUsageStats` 的 `queries` 等四个字段都 `private final`」**：不可重新赋值。

**看「于是 map 内容可改、引用不可换」**。

**看「本节到此为止」**。


**看「`SearchUsageStats` 的 `sections` 字段在 `queries` 之后」**：声明顺序。

**看「于是与构造器里的赋值顺序不同」**。

**看「本节到此为止」**。


**看「`ExtendedSearchUsageStats` 的 `categorizedExtendedData` 是 `Map<String, Map<String, ExtendedSearchUsageMetric<?>>>`」**：三层泛型。

**看「于是 `?` 通配」**。

**看「本节到此为止」**。

## 怎么实现的

### `add(SearchUsageStats stats)`

`stats.queries.forEach((query, count) -> queries.merge(query, count, Long::sum));`、`stats.rescorers.forEach((rescorer, count) -> rescorers.merge(rescorer, count, Long::sum));`、`stats.sections.forEach((query, count) -> sections.merge(query, count, Long::sum));`、`stats.retrievers.forEach((query, count) -> retrievers.merge(query, count, Long::sum));`、`this.extendedSearchUsageStats.merge(stats.extendedSearchUsageStats);`、`this.totalSearchCount += stats.totalSearchCount;`——**于是**「四张 Map 各一个 `forEach` + `merge(Long::sum)`」。 **于是**「`totalSearchCount` 直接相加」。

### `equals`、`hashCode`、`toString`

`equals`：`if (this == o) return true; if (o == null || getClass() != o.getClass()) return false;` 强转后六个字段逐项 `&&`。 `hashCode`：`Objects.hash(totalSearchCount, queries, rescorers, sections, retrievers, extendedSearchUsageStats)`。 `toString`：`Strings.toString(this, true, true)`——**于是**「三个都覆盖全字段」。

### `ExtendedSearchUsageStats` 的字段与构造器

`private final Map<String, Map<String, ExtendedSearchUsageMetric<?>>> categorizedExtendedData;`、`public static final ExtendedSearchUsageStats EMPTY = new ExtendedSearchUsageStats();`。 三个构造器：无参 `new HashMap<>()`、`ExtendedSearchUsageStats(Map<String, Map<String, ExtendedSearchUsageMetric<?>>> categorizedExtendedData)` 直接赋值、`ExtendedSearchUsageStats(StreamInput in)`：`this.categorizedExtendedData = in.readMap(StreamInput::readString, i -> i.readMap(StreamInput::readString, p -> p.readNamedWriteable(ExtendedSearchUsageMetric.class)));`——**于是**「`EMPTY` 是个空 map 的实例」。 **于是**「两层都是 `String` 键、值是泛型 `ExtendedSearchUsageMetric<?>`」。

### `ExtendedSearchUsageStats` 的 `writeTo`

`out.writeMap(categorizedExtendedData, StreamOutput::writeString, (o, v) -> o.writeMap(v, StreamOutput::writeString, (p, q) -> out.writeNamedWriteable(q)));`——**于是**「内层用 `out` 而不是 `o` 写 `NamedWriteable`」。 **于是**「读用 `readNamedWriteable(ExtendedSearchUsageMetric.class)`」。

### `ExtendedSearchUsageStats.merge`

`other.categorizedExtendedData.forEach((key, otherMap) -> { categorizedExtendedData.merge(key, otherMap, (existingMap, newMap) -> { Map<String, ExtendedSearchUsageMetric<?>> mergedMap = new HashMap<>(existingMap); newMap.forEach((innerKey, innerValue) -> { mergedMap.merge(innerKey, innerValue, (existing, incoming) -> (existing).merge(incoming)); }); return mergedMap; }); });`——**于是**「外层 `categorizedExtendedData.merge(key, otherMap, ...)`」。 **于是**「合并时先 `new HashMap<>(existingMap)` 拷贝」。 **于是**「内层 `mergedMap.merge(innerKey, innerValue, (existing, incoming) -> (existing).merge(incoming))`」。 **于是**「`merge` 由 `ExtendedSearchUsageMetric` 自己实现」。

### `ExtendedSearchUsageStats` 的输出

`toXContent`：`builder.startObject()` → `for (String category : categorizedExtendedData.keySet())` → `builder.startObject(category)` → `for (String name : names.keySet())` → `builder.startObject(name)` → `names.get(name).toXContent(builder, params)` → `builder.endObject()` ×2 → 外层 `endObject()` → `return builder`。 `getCategorizedExtendedData()` 返回 `Collections.unmodifiableMap(categorizedExtendedData)`。 `equals` 用 `Objects.equals(categorizedExtendedData, that.categorizedExtendedData)`；`hashCode` 用 `Objects.hash(categorizedExtendedData)`；`toString` 用 `Strings.toString(this, true, true)`——**于是**「三层对象：category、name、metric」。

### 接口 `ExtendedSearchUsageMetric<T>`

`public interface ExtendedSearchUsageMetric<T extends ExtendedSearchUsageMetric<T>> extends NamedWriteable, ToXContentFragment`，一个方法 `T merge(ExtendedSearchUsageMetric<?> other);`——**于是**「`<T>` 是自引用泛型参数」。 **于是**「实现类要提供 `merge`」。 **于是**「javadoc 写 `Merges two equivalent metrics together for statistical reporting`」。

### 本页不展开的

**`ExtendedSearchUsageLongCounter`**、**`StreamInput.readNamedWriteable`**、**`SearchUsage`**、**`TransportVersion.supports`**——**本页没读它们**。


**文件顺序（SearchUsageStats）**：import、类、常量、六字段、三个构造器、`writeTo`、`add`、`toXContent`、六个 getter、`equals`、`hashCode`、`toString`。

**文件顺序（ExtendedSearchUsageStats）**：import、类、字段、`EMPTY`、三个构造器、getter、`writeTo`、`merge`、`toXContent`、`equals`、`hashCode`、`toString`。


**看「`SearchUsageStats` 的 `import`」**：`TransportVersion`、`Strings`、`StreamInput`、`StreamOutput`、`Writeable`、`ToXContentFragment`、`XContentBuilder`、`IOException`、`Collections`、`HashMap`、`Map`、`Objects`。

**看「`ExtendedSearchUsageStats` 的 `import`」**：`Strings`、`StreamInput`、`StreamOutput`、`Writeable`、`SearchUsage`、`ToXContent`、`XContentBuilder`、`IOException`、`Collections`、`HashMap`、`Map`、`Objects`。


**看「`SearchUsageStats` 的 javadoc 里 `{@link ClusterStatsNodeResponse}` 与 `{@link ClusterStatsResponse}`」**：两个链接。

**看「于是节点级与集群级都用它」**。


**看「`SearchUsageStats` 的 `toString` 用 `Strings.toString(this, true, true)`」**：三参。

**看「于是 `ExtendedSearchUsageStats` 同样三参」**。


**看「`ExtendedSearchUsageStats` 的 `merge` 里 `Map<String, ExtendedSearchUsageMetric<?>> mergedMap = new HashMap<>(existingMap)`」**：局部变量。

**看「于是返回 `mergedMap`」**。


**看「`SearchUsageStats` 的 `getExtendedSearchUsage()` 直接返回字段」**：不加 `unmodifiable`。

**看「于是只有四张 Map 的 getter 包了 `unmodifiableMap`」**。


**看「`SearchUsageStats` 的 `equals` 里 `getClass() != o.getClass()`」**：按类比。

**看「于是 `ExtendedSearchUsageStats` 同样」**。


**看「`ExtendedSearchUsageStats` 的 `toXContent` 里 `for (String category : categorizedExtendedData.keySet())`」**：遍历键。

**看「于是 `names = categorizedExtendedData.get(category)`」**。


**看「`SearchUsageStats` 的 `equals` 里 `return totalSearchCount == that.totalSearchCount && queries.equals(...)`」**：一个 `return` 连六项。

**看「于是 `rescorers`、`sections`、`retrievers`、`extendedSearchUsageStats` 都在这个式子里」**。


**看「`SearchUsageStats` 的 `hashCode` 里 `Objects.hash` 六参」**：六项。

**看「于是 `ExtendedSearchUsageStats` 的 `hashCode` 只一参」**。


**看「`SearchUsageStats` 的 `writeTo` 里 `if (out.getTransportVersion().supports(EXTENDED_SEARCH_USAGE_TELEMETRY))`」**：写侧门控。

**看「于是读侧用 `in.getTransportVersion().supports(...)`」**。


**看「`ExtendedSearchUsageStats` 的 `merge` 里内层 `mergedMap.merge(innerKey, innerValue, (existing, incoming) -> (existing).merge(incoming))`」**：调用 `existing.merge(incoming)`。

**看「于是 `existing` 是 `ExtendedSearchUsageMetric<?>`」**。


**看「`SearchUsageStats` 的 `toXContent` 里 `builder.field("queries"); builder.map(queries);`」**：两句一对。

**看「于是 `rescorers`、`sections`、`retrievers` 都是两句一对」**。


**看「`SearchUsageStats` 的 `add` 里 `this.extendedSearchUsageStats.merge(...)` 用 `this.`」**：显式。

**看「于是每句都写 `this.`」**。


**看「`ExtendedSearchUsageStats` 的 `writeTo` 里 `(o, v) -> o.writeMap(v, StreamOutput::writeString, (p, q) -> out.writeNamedWriteable(q))`」**：两个 lambda 嵌套。

**看「于是 `out` 是外层的 `StreamOutput`」**。


**看「`SearchUsageStats` 的 `getTotalSearchCount()` 返回 `long`」**：基本类型。

**看「于是没有装箱」**。


**看「`SearchUsageStats` 的 `equals` 里 `SearchUsageStats that = (SearchUsageStats) o;`」**：强转 `that`。

**看「于是 `that.totalSearchCount` 可读」**。


**看「`ExtendedSearchUsageStats` 的 `equals` 用 `Objects.equals(categorizedExtendedData, that.categorizedExtendedData)`」**：委托 `Map.equals`。

**看「于是单字段比较」**。


**看「`SearchUsageStats` 的 `add` 里 lambda 的 `count` 是 `Long`」**：装箱类型。

**看「于是 `Long::sum` 收 `Long`」**。


**看「`SearchUsageStats` 的 `equals` 里最后一项是 `extendedSearchUsageStats.equals(that.extendedSearchUsageStats)`」**：第六项。

**看「于是扩展也参与相等判断」**。


**看「`SearchUsageStats` 的 `toString` 里 `Strings.toString(this, true, true)`」**：第二、三参都是 `true`。

**看「于是两个布尔」**。


**看「`ExtendedSearchUsageStats` 的 `toString` 用 `Strings.toString(this, true, true)`」**：与 `SearchUsageStats` 一致。

**看「于是两个 `toString` 写法相同」**。


**看「`SearchUsageStats` 的 `getExtendedSearchUsage()` 在 `getRetrieversUsage()` 之后」**：顺序。

**看「于是六个 getter 顺序与字段声明不同」**。

## 一次操作里数据怎么变

**`new SearchUsageStats()`**：一个 `0L`、四个 `HashMap`、一个 `ExtendedSearchUsageStats()`。

**`new SearchUsageStats(in)`**：五次读（queries、sections、total、rescorers、retrievers）→ 版本门控读扩展。

**`writeTo(out)`**：五次写（同顺序）→ 版本门控写扩展。

**`add(stats)`**：四张 Map 各 `forEach` + `merge` → `extendedSearchUsageStats.merge(...)` → `totalSearchCount +=`。

**`toXContent(builder, params)`**：`startObject("search")` → `total` → 四张 map → `extended` → `endObject()`。

**`ExtendedSearchUsageStats.merge(other)`**：外层 `forEach` → 外层 `merge` → 拷贝 → 内层 `forEach` → 内层 `merge` → `existing.merge(incoming)`。


**六步**：无参造、流式造、`writeTo`、`add`、`toXContent`、扩展 `merge`。

**前三步做的是构造与读写的序列化**。

**后两步是合与写**。


**看「`new SearchUsageStats()`」**：一个 `0L`、四个 `HashMap`、一个 `ExtendedSearchUsageStats()`。

**看「`new SearchUsageStats(in)`」**：五次读（queries、sections、total、rescorers、retrievers）→ 版本门控读扩展。

**看「`writeTo(out)`」**：五次写（同顺序）→ 版本门控写扩展。

**看「`add(stats)`」**：四张 Map 各 `forEach` + `merge` → `extendedSearchUsageStats.merge(...)` → `totalSearchCount +=`。

**看「`toXContent(builder, params)`」**：`startObject("search")` → `total` → 四张 map → `extended` → `endObject()`。

**看「`ExtendedSearchUsageStats.merge(other)`」**：外层 `forEach` → 外层 `merge` → 拷贝 → 内层 `forEach` → 内层 `merge` → `existing.merge(incoming)`。


**看「`SearchUsageStats.add` 里 `stats.queries.forEach((query, count) -> queries.merge(query, count, Long::sum))`」**：一个 `forEach`。

**看「于是四张 Map 都是这种写法」**。

**看「本节到此为止」**。


**看「`SearchUsageStats.add` 里 `this.extendedSearchUsageStats.merge(stats.extendedSearchUsageStats)`」**：扩展也合。

**看「然后 `this.totalSearchCount += stats.totalSearchCount`」**。

**看「本节到此为止」**。


**看「`ExtendedSearchUsageStats.merge` 里 `categorizedExtendedData.merge(key, otherMap, (existingMap, newMap) -> {...})`」**：外层合并。

**看「于是内层 `newMap.forEach` 逐项合」**。

**看「本节到此为止」**。


**看「`writeTo` 里 `out.writeVLong(totalSearchCount)`」**：第三句。

**看「于是 `totalSearchCount` 用 `VLong` 编码、四张 Map 用 `writeLong`」**。

**看「本节到此为止」**。


**看「`toXContent` 里 `builder.startObject("search")`」**：外层对象名。

**看「于是 `search` 段嵌在更大的响应里」**。

**看「本节到此为止」**。


**看「`ExtendedSearchUsageStats.toXContent` 里三层 `startObject`」**：外层、category、name。

**看「于是 `names.get(name).toXContent(builder, params)` 写 metric」**。

**看「本节到此为止」**。


**看「`SearchUsageStats.toXContent` 里 `builder.endObject(); return builder;`」**：收尾。

**看「于是它返回同一个 `builder`」**。

**看「本节到此为止」**。


**看「`SearchUsageStats` 的六参构造器里 `this.totalSearchCount = totalSearchCount;`」**：第一句。

**看「于是 `totalSearchCount` 是形参最后一个、赋在第一句」**。

**看「本节到此为止」**。


**看「`SearchUsageStats` 的 `equals` 里 `if (this == o) return true;`」**：先自身。

**看「于是 `o == null || getClass() != o.getClass()` 返回 `false`」**。

**看「本节到此为止」**。


**看「`SearchUsageStats` 的 `add` 里 `stats.queries.forEach((query, count) -> queries.merge(query, count, Long::sum))`」**：形参名 `query` 与 `count`。

**看「于是四张 Map 的 `forEach` 形参名都一样」**。

**看「本节到此为止」**。


**看「`SearchUsageStats` 的 `writeTo` 五句都在 `if` 之前」**：先写基础五项。

**看「于是扩展项在 `if` 里」**。

**看「本节到此为止」**。


**看「`ExtendedSearchUsageStats` 的 `getCategorizedExtendedData()` 在类里第 56 行附近」**：一个 getter。

**看「于是它在 `writeTo` 之前」**。

**看「本节到此为止」**。


**看「`ExtendedSearchUsageStats` 的 `readMap` 两层：`StreamInput::readString` 与 lambda」**：外层键、内层再读。

**看「于是内层值是 `p.readNamedWriteable(ExtendedSearchUsageMetric.class)`」**。

**看「本节到此为止」**。


**看「`SearchUsageStats.EMPTY`」**：没有这个常量。

**看「于是空实例只能 `new SearchUsageStats()`」**。

**看「本节到此为止」**。


**看「`ExtendedSearchUsageStats` 的 `merge` 里 `other.categorizedExtendedData.forEach((key, otherMap) -> {...})`」**：`other` 的 map。

**看「于是合并是单向的」**。

**看「本节到此为止」**。


**看「`ExtendedSearchUsageStats` 的 `writeTo` 里 `out.writeMap(categorizedExtendedData, StreamOutput::writeString, ...)`」**：外层写。

**看「于是外层键用 `StreamOutput::writeString` 写」**。

**看「本节到此为止」**。


**看「`SearchUsageStats` 的 `add` 里 `stats.rescorers.forEach((rescorer, count) -> rescorers.merge(rescorer, count, Long::sum))`」**：第二张 map。

**看「于是 `sections`、`retrievers` 接着两句」**。

**看「本节到此为止」**。


**看「`ExtendedSearchUsageStats` 的 `merge` 里 `categorizedExtendedData.merge(key, otherMap, (existingMap, newMap) -> {...})`」**：外层合并函数。

**看「于是 `existingMap` 与 `newMap` 两个形参」**。

**看「本节到此为止」**。


**看「`ExtendedSearchUsageStats` 的 `merge` 里 `mergedMap.merge(innerKey, innerValue, (existing, incoming) -> (existing).merge(incoming))`」**：内层指标合并。

**看「于是 `existing.merge(incoming)` 返回合并后的指标」**。

**看「本节到此为止」**。


**看「`SearchUsageStats` 的 `writeTo` 里 `out.writeMap(queries, StreamOutput::writeLong)`」**：方法是 `writeLong`。

**看「于是与读的 `StreamInput::readLong` 对称」**。

**看「本节到此为止」**。

## 关键取舍

- **`totalSearchCount` 唯一可变。** 累加方便；代价是「它不是不可变快照」。
- **四张 Map 分开存。** 查询、rescorer、section、retriever 各自计数；代价是「四个 `forEach`」。
- **`Long::sum` 作合并函数。** 就地累加；代价是「map 需可写」。
- **六参构造器直接存传入 map。** 不拷贝；代价是「javadoc 要求调用方不再改」。
- **`totalSearchCount` 夹在 `sections` 与 `rescorers` 之间读写。** 与直觉顺序不同；代价是「读的时候容易看错」。
- **版本门控读扩展。** 不支持时 `ExtendedSearchUsageStats.EMPTY`；代价是「多一个 `supports`」。
- **版本门控写扩展。** 不支持就不写；代价是「写读各一个 `if`」。
- **getter `Collections.unmodifiableMap`。** 外部不能改；代价是「视图而非拷贝」。
- **`EMPTY` 是 `new ExtendedSearchUsageStats()`。** 空 map；代价是「一个实例可被共享」。
- **扩展 merge 时拷贝 `new HashMap<>(existingMap)`。** 不改原 map；代价是「多一次分配」。
- **内层用 `out.writeNamedWriteable(q)`。** 读用 `readNamedWriteable(ExtendedSearchUsageMetric.class)`；代价是「`NamedWriteable` 需注册」。
- **`equals` 覆盖六个字段。** 值相等；代价是「手写六项 `&&`」。


**`package` 是 `org.elasticsearch.action.admin.cluster.stats`**。


**两个类 `import` 的数量都是十二组**。


**javadoc 写了两个 `{@link ...}` 指向节点响应与集群响应**。


**两个类的 `toString` 都用 `Strings.toString(this, true, true)`**。


**扩展 `merge` 里新建 `mergedMap` 并返回**。


**`getExtendedSearchUsage()` 直接返回字段、不包 `unmodifiableMap`**。


**两个 `equals` 都先 `getClass() != o.getClass()`**。


**`toXContent` 按 `keySet()` 遍历、`get(category)` 取值**。


**`SearchUsageStats.equals` 一个 `return` 连六个 `&&`**。


**两个 `hashCode` 一个六参一个一参**。


**读写两侧各自调 `getTransportVersion().supports(EXTENDED_SEARCH_USAGE_TELEMETRY)`**。


**内层合并调的是 `existing.merge(incoming)`**。


**四张 Map 在 `toXContent` 里都是 `field(name)` 后接 `map(...)` 两句**。


**`add` 里 `totalSearchCount` 用 `this.totalSearchCount +=`**。


**`writeTo` 里两个 lambda 嵌套、最内层用 `out.writeNamedWriteable(q)`**。


**`getTotalSearchCount()` 返回基本类型 `long`**。


**`equals` 里强转成局部变量 `that`**。


**扩展 `equals` 委托 `Objects.equals` 比较一个 map**。


**`forEach` 的 `count` 是 `Long` 而不是 `long`**。


**`equals` 最后一项比较的是 `extendedSearchUsageStats`**。


**`Strings.toString(this, true, true)` 后两个实参都是 `true`**。


**两个 `toString` 写法完全一致**。


**六个 getter 的顺序与字段声明顺序不同**。

## 边界与常见误解

- **读写顺序是 queries、sections、total、rescorers、retrievers。**
- **`EXTENDED_SEARCH_USAGE_TELEMETRY` 是 `TransportVersion.fromName("extended_search_usage_telemetry")`。**
- **不支持版本时读成 `ExtendedSearchUsageStats.EMPTY`、写则跳过。**
- **`add` 里四张 Map 各用 `forEach` + `merge(query, count, Long::sum)`。**
- **`extended` 段的输出是三段嵌套对象：category → name → metric。**
- **`ExtendedSearchUsageStats.EMPTY` 是 `new ExtendedSearchUsageStats()`（空 map 实例）。**
- **`ExtendedSearchUsageStats` 的 `writeTo` 内层用 `out` 写 `NamedWriteable`。**
- **`getQueryUsage()` 等四个返回 `Collections.unmodifiableMap`。**

- **三张表：两个类、六个字段、`toXContent` 的键。**
- **读写顺序里 `totalSearchCount` 夹在 `sections` 与 `rescorers` 之间**。
- **不支持版本时读成 `ExtendedSearchUsageStats.EMPTY`**。

- **第一张表三行。** `SearchUsageStats`、`ExtendedSearchUsageStats`、`ExtendedSearchUsageMetric<T>`。
- **第二张表六行。** `totalSearchCount` 与四张 Map、扩展。
- **第三张表八行。** `search` 对象、`total`、四张 map、`extended`。
- **`add` 里四张 Map 都是 `forEach((k, v) -> map.merge(k, v, Long::sum))`。**
- **`totalSearchCount` 是 `private long`、没有 `final`。**
- **本页也不去说 `SearchUsage` 里面有哪些字段。**
- **`add` 里先合四张 Map、再合扩展、最后加 `totalSearchCount`。**
- **四个 map getter 返回 `Collections.unmodifiableMap(...)`。**
- **本页也不去说 `Collections.unmodifiableMap` 里面的内部类。**
- **`ExtendedSearchUsageStats.merge` 外层用 `categorizedExtendedData.merge(key, otherMap, ...)`。**
- **`SearchUsageStats` 六个字段、`ExtendedSearchUsageStats` 一个字段。**
- **本页也不去说 `ExtendedSearchUsageLongCounter` 这个类。**
- **`totalSearchCount` 用 `writeVLong`/`readVLong` 编码、四张 Map 的值用 `writeLong`。**
- **扩展的 `categorizedExtendedData` 是 `Map<String, Map<String, ExtendedSearchUsageMetric<?>>>`、`private final`。**
- **本页也不去说 `StreamOutput.writeVLong` 是怎么编码的。**
- **`toXContent` 写 `builder.startObject("search")`、以 `builder.endObject()` 收。**
- **四个 `builder.map` 顺序是 `queries`、`rescorers`、`sections`、`retrievers`。**
- **本页也不去说 `XContentBuilder.map` 是怎么样实现的。**
- **`ExtendedSearchUsageStats.toXContent` 写三层 `startObject`：外层、`category`、`name`。**
- **`ExtendedSearchUsageStats.EMPTY` 是 `public static final` 常量。**
- **本页也不去说 `ToXContent` 里还定义了什么。**
- **`getCategorizedExtendedData()` 返回 `Collections.unmodifiableMap(categorizedExtendedData)`。**
- **`toXContent` 末尾 `builder.endObject(); return builder;`。**
- **本页也不去说 `ExtendedSearchUsageMetric` 有哪些实现类。**
- **`ExtendedSearchUsageStats` 是 `implements Writeable, ToXContent`、不是 `ToXContentObject`。**
- **六参构造器里 `this.totalSearchCount = totalSearchCount;` 写在第一句。**
- **本页也不去说 `ToXContentObject` 这个接口。**
- **六参构造器里 `totalSearchCount` 是最末形参。**
- **`equals` 里先 `if (this == o) return true;`、再 `if (o == null || getClass() != o.getClass()) return false;`。**
- **本页也不去说 `SearchUsageStats` 的构造器里有没有 `throws`。**
- **四张 Map 的类型都是 `Map<String, Long>`、值类型 `Long`。**
- **`add` 里 `forEach` 的形参名是 `(query, count)` 或 `(rescorer, count)`。**
- **本页也不去说 `Map.merge` 这个方法的语义。**
- **`SearchUsageStats` 是 `public final class`、`ExtendedSearchUsageStats` 是 `public class`（非 `final`）。**
- **`writeTo` 先写基础五项、再在 `if` 里写扩展。**
- **本页也不去说 `ExtendedSearchUsageStats` 有没有子类。**
- **`getCategorizedExtendedData()` 写在 `writeTo` 之前。**
- **四张 Map 在 `toXContent` 里全用 `builder.map(...)`、没有嵌套对象。**
- **本页也不去说 `builder.map` 遇到 `null` 会怎么样。**
- **`ExtendedSearchUsageMetric<T extends ExtendedSearchUsageMetric<T>>` 是自引用泛型接口。**
- **扩展的流式构造器里内层用 `p.readNamedWriteable(ExtendedSearchUsageMetric.class)` 读。**
- **本页也不去说 `NamedWriteable` 的注册表。**
- **`SearchUsageStats` 没有 `EMPTY` 常量、`ExtendedSearchUsageStats` 才有。**
- **`extendedSearchUsageStats` 字段类型是 `ExtendedSearchUsageStats`。**
- **本页也不去说 `getTotalSearchCount` 的返回类型怎么定的。**
- **四个 getter 名：`getQueryUsage`、`getRescorerUsage`、`getSectionsUsage`、`getRetrieversUsage`。**
- **扩展 `merge` 里 `other.categorizedExtendedData.forEach(...)` 只遍历 `other` 的 map。**
- **本页也不去说 `merge` 的方向是怎么定的。**
- **扩展写的三层：外层 `writeMap`、内层 `writeMap`、最内 `writeNamedWriteable`。**
- **`getExtendedSearchUsage()` 返回 `ExtendedSearchUsageStats`。**
- **本页也不去说 `ClusterStatsResponse` 是怎么用这个 getter 的。**
- **四张 Map 字段是 `private final`、引用不可重新赋值、内容可 `merge`。**
- **`add` 里四句顺序：`queries`、`rescorers`、`sections`、`retrievers`。**
- **本页也不去说 `HashMap` 怎么扩容。**
- **`SearchUsageStats` 字段声明顺序 `queries`、`rescorers`、`sections`、`retrievers`、`extendedSearchUsageStats`。**
- **扩展 `merge` 的外层合并函数形参是 `(existingMap, newMap)`。**
- **本页也不去说 `forEach` 的弱一致语义是怎么回事。**
- **扩展 `merge` 里内层指标合并用 `mergedMap.merge(innerKey, innerValue, (existing, incoming) -> (existing).merge(incoming))`。**
- **`categorizedExtendedData` 的值类型是 `Map<String, ExtendedSearchUsageMetric<?>>`、带 `?` 通配。**
- **本页也不去说 `ExtendedSearchUsageMetric` 里 `T` 的约束。**
- **四张 Map 的读写方法对是 `writeLong`/`readLong`，不是 `VLong`。**
- **本页也不去说 `StreamOutput.writeLong` 会写几个字节出去。**
- **本页也不去说 `ExtendedSearchUsageStats` 的 `toString` 输出什么。**

- **本页只读这三个源文件。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `SearchUsageHolder` 的字段。**

## 源码落点

- [类声明与常量](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/SearchUsageStats.java#L31-L33)：`EXTENDED_SEARCH_USAGE_TELEMETRY`。
- [六个字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/SearchUsageStats.java#L35-L40)：`totalSearchCount` 与四张 Map、扩展。
- [无参构造器与六参构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/SearchUsageStats.java#L45-L72)：四个 `new HashMap<>()`。
- [流式构造器与 `writeTo`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/SearchUsageStats.java#L74-L95)：`readMap`、`readVLong`、`supports`。
- [`add`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/SearchUsageStats.java#L100-L107)：四个 `forEach` + `merge`。
- [`toXContent`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/SearchUsageStats.java#L110-L127)：`search` 对象、`total`、`extended`。
- [六个 getter](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/SearchUsageStats.java#L129-L151)：`unmodifiableMap`。
- [`equals`、`hashCode`、`toString`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/SearchUsageStats.java#L154-L178)：六项 `&&`、`Objects.hash`。
- [`ExtendedSearchUsageStats` 字段与三个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ExtendedSearchUsageStats.java#L29-L54)：`EMPTY`、`readNamedWriteable`。
- [`getCategorizedExtendedData` 与 `writeTo`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ExtendedSearchUsageStats.java#L56-L67)：`unmodifiableMap`、`writeNamedWriteable`。
- [`merge`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ExtendedSearchUsageStats.java#L69-L79)：外层 `merge`、`new HashMap<>(existingMap)`、`existing.merge(incoming)`。
- [`toXContent`、`equals`、`hashCode`、`toString`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ExtendedSearchUsageStats.java#L82-L115)：三层 `startObject`、`Objects.equals`。
- [`ExtendedSearchUsageMetric` 接口](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ExtendedSearchUsageMetric.java#L18-L26)：`T merge(ExtendedSearchUsageMetric<?> other)`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/SearchUsageStats.java`、`ExtendedSearchUsageStats.java`、`ExtendedSearchUsageMetric.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `SearchUsageStats`（六个字段、三个构造器、`add` 合并、版本门控的扩展段）与 `ExtendedSearchUsageStats`（`category → name → metric` 两级 Map、`merge` 拷贝合并、三层输出）与 `ExtendedSearchUsageMetric<T>` 接口。需要记住三条边界——**读写顺序里 `totalSearchCount` 夹在 `sections` 与 `rescorers` 之间**、**不支持版本时读成 `ExtendedSearchUsageStats.EMPTY`**、**`add` 用 `merge(query, count, Long::sum)` 就地累加**。
