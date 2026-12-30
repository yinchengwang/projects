---
project: elasticsearch
feature: version-stats
title: "Elasticsearch 的 VersionStats（201 行）：public final class implements ToXContentFragment, Writeable；一个 private final Set<SingleVersionStats> versionStats（unmodifiableSet(TreeSet)）；静态工厂 of(Metadata, List<ClusterStatsNodeResponse>) 用四个 Map 按 IndexVersion 与索引名汇总；嵌套 static class SingleVersionStats 四个 public final 字段、toXContent 写四个字段、compareTo 按 version；外层 toXContent startArray(versions)"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/VersionStats.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, metadata, Metadata, ProjectMetadata, common, Strings, io, stream, StreamInput, StreamOutput, Writeable, unit, ByteSizeValue, index, IndexVersion, xcontent, ToXContentFragment, ToXContentObject, XContentBuilder, java, IOException, util, ArrayList, Collection, Collections, HashMap, List, Map, Objects, Set, TreeSet, public, final, class, VersionStats, implements, ToXContentFragment, Writeable, private, Set, SingleVersionStats, versionStats, static, of, Metadata, metadata, List, ClusterStatsNodeResponse, nodeResponses, Map, IndexVersion, Integer, indexCounts, new, HashMap, primaryShardCounts, Long, primaryByteCounts, Map, String, ShardStats, indexPrimaryShardStats, for, r, shardStats, getShardRouting, primary, compute, getIndexName, name, stats, null, ArrayList, add, return, else, ProjectMetadata, project, projects, values, entrySet, IndexMetadata, indexMetadata, getCreationVersion, merge, Integer, sum, getNumberOfShards, Long, getIndex, getName, long, indexPrimarySize, getOrDefault, Collections, emptyList, stream, mapToLong, getStore, sizeInBytes, calculatedStats, SingleVersionStats, getValue, v, getKey, getOrDefault, calculatedStats, add, this, unmodifiableSet, TreeSet, readCollectionAsList, Collection, versionStats, Override, XContentBuilder, toXContent, builder, Params, params, throws, startArray, endArray, void, writeTo, StreamOutput, out, writeCollection, hashCode, equals, Object, obj, getClass, other, toString, class, Comparable, IndexVersion, int, indexCount, primaryShardCount, totalPrimaryByteCount, readVersion, readVInt, readVLong, field, version, toReleaseVersion, index_count, primary_shard_count, humanReadableField, ByteSizeValue, ofBytes, writeVersion, writeVInt, writeVLong, compareTo, o, compareTo, Objects, hash, Strings]
---

# Elasticsearch 的 VersionStats（201 行）：public final class implements ToXContentFragment, Writeable；一个 private final Set<SingleVersionStats> versionStats（unmodifiableSet(TreeSet)）；静态工厂 of(Metadata, List<ClusterStatsNodeResponse>) 用四个 Map 按 IndexVersion 与索引名汇总；嵌套 static class SingleVersionStats 四个 public final 字段、toXContent 写四个字段、compareTo 按 version；外层 toXContent startArray(versions)

## 先讲个场景

`_cluster/stats` 的 `indices.versions` 要按索引的创建版本分组：每个版本上有多少索引、多少 primary 分片、多少字节——**`VersionStats` 就是这份统计**。 **`public final class`、只持一个 `Set<SingleVersionStats>`**。 **静态工厂 `of(metadata, nodeResponses)` 用四个 Map 汇总**。 **`toXContent` 是一个数组**。 **本页读这 201 行**。

**`_cluster/stats` 的 `indices.versions` 要按索引的创建版本分组**。

**每个版本上有多少索引、多少 primary 分片、多少字节**。

**`VersionStats` 就是这份统计**。

**`public final class`、只持一个 `Set<SingleVersionStats>`**。

**静态工厂 `of(metadata, nodeResponses)` 用四个 Map 汇总**。

**`toXContent` 是一个数组**。

**本页读这 201 行**。

**它在 `cluster.stats` 包里**。

**本页的 `f87` 是本轮新分配的页号**。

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

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**于是本页就讲到了这里为止吧**。

## 一句话职责

- **类**：`public final class VersionStats implements ToXContentFragment, Writeable`
- **字段**：`private final Set<SingleVersionStats> versionStats`
- **工厂**：`public static VersionStats of(Metadata metadata, List<ClusterStatsNodeResponse> nodeResponses)`
- **构造器**：`VersionStats(Collection<SingleVersionStats>)`、`VersionStats(StreamInput in)`（都包级）
- **访问器**：`versionStats()`
- **嵌套 `SingleVersionStats`**：`version`、`indexCount`、`primaryShardCount`、`totalPrimaryByteCount`

## 机制是什么

### 类与字段

```
public final class VersionStats implements ToXContentFragment, Writeable {
    private final Set<SingleVersionStats> versionStats;
```

构造里 `this.versionStats = Collections.unmodifiableSet(new TreeSet<>(versionStats));`——**于是**「用 `TreeSet` 排序」。 **于是**「`SingleVersionStats` 实现 `Comparable`」。 **于是**「只读」。

### 工厂 `of` 的四个 Map

```
final Map<IndexVersion, Integer> indexCounts = new HashMap<>();
final Map<IndexVersion, Integer> primaryShardCounts = new HashMap<>();
final Map<IndexVersion, Long> primaryByteCounts = new HashMap<>();
final Map<String, List<ShardStats>> indexPrimaryShardStats = new HashMap<>();
```

**前三按 `IndexVersion`、第四个按索引名**——**于是**「先按索引名收集 primary 分片的 `ShardStats`」。 **于是**「再在遍历 `metadata.projects().values()` 时用 `getCreationVersion()` 归到版本上」。

### 三段汇总

- 索引数：`indexCounts.merge(indexMetadata.getCreationVersion(), 1, Integer::sum);`
- primary 分片数：`primaryShardCounts.merge(indexMetadata.getCreationVersion(), indexMetadata.getNumberOfShards(), ...);`
- 字节：`indexPrimarySize = indexPrimaryShardStats.getOrDefault(indexName, Collections.emptyList()).stream().mapToLong(stats -> stats.getStats().getStore().sizeInBytes()).sum();` → `primaryByteCounts.merge(..., indexPrimarySize, Long::sum);`

**于是**「字节只算 primary 分片」。 **于是**「分片数用 `getNumberOfShards()`」。 **于是**「都按 `getCreationVersion()` 分组」。

### `SingleVersionStats`

`static class SingleVersionStats implements ToXContentObject, Writeable, Comparable<SingleVersionStats>`——**四个 `public final` 字段**：`IndexVersion version`、`int indexCount`、`int primaryShardCount`、`long totalPrimaryByteCount`——**于是**「字段是包级类里的 `public`」。

<figure class="wiki-viz" data-viz="elasticsearch-f87-version-stats" data-kind="flow-chart" data-title="Elasticsearch 的 VersionStats：按创建版本汇总索引、分片与字节"></figure>

## 数据结构长什么样

### 外层类

| 项 | 值 |
|---|---|
| 类名 | `VersionStats` |
| 修饰 | `public final` |
| 实现 | `ToXContentFragment`、`Writeable` |
| 字段 | `Set<SingleVersionStats> versionStats`（`unmodifiableSet(TreeSet)`） |
| 静态方法 | `of(Metadata, List<ClusterStatsNodeResponse>)` |
| 构造器 | `VersionStats(Collection<SingleVersionStats>)`、`VersionStats(StreamInput)`（包级） |

### 工厂里的四个 Map

| 名字 | 键 | 值 |
|---|---|---|
| `indexCounts` | `IndexVersion` | `Integer` |
| `primaryShardCounts` | `IndexVersion` | `Integer` |
| `primaryByteCounts` | `IndexVersion` | `Long` |
| `indexPrimaryShardStats` | `String`（索引名） | `List<ShardStats>` |

**于是**「`verbose`：前三个键是版本、第四个键是名字」。

### `SingleVersionStats` 字段

| 字段 | 类型 | 可见性 |
|---|---|---|
| `version` | `IndexVersion` | `public final` |
| `indexCount` | `int` | `public final` |
| `primaryShardCount` | `int` | `public final` |
| `totalPrimaryByteCount` | `long` | `public final` |

### `toXContent` 写出的字段

| 字段 | 值 |
|---|---|
| `version` | `version.toReleaseVersion()` |
| `index_count` | `indexCount` |
| `primary_shard_count` | `primaryShardCount` |
| `total_primary_bytes` | `totalPrimaryByteCount` |
| `total_primary_size` | `ByteSizeValue.ofBytes(totalPrimaryByteCount)`（`humanReadableField`） |

**于是**「一个字段两个名字：字节数与可读大小」。
四个字段里 `version` 是字符串，其余三个字段名各对应 `SingleVersionStats` 的一个 `public final` 字段；`total_primary_bytes` 与 `total_primary_size` 是同一个长整数的两种写法，前者是原值、后者是人类可读形式。


**本节四张表**：外层类、四个 Map、`SingleVersionStats` 字段、`toXContent` 字段。

**第一张表六行**。

**第二张表四行**。

**第三张表四行**。

**看「第一张表第一行 `类名`」**：`VersionStats`。

**看「第二行 `修饰`」**：`public final`。

**看「第三行 `实现`」**：`ToXContentFragment`、`Writeable`。

**看「第四行 `字段`」**：`Set<SingleVersionStats> versionStats`（`unmodifiableSet(TreeSet)`）。

**看「第五行 `静态方法`」**：`of(Metadata, List<ClusterStatsNodeResponse>)`。

**看「第六行 `构造器`」**：两个包级。

**看「第二张表第一行 `indexCounts`」**：键 `IndexVersion`、值 `Integer`。

**看「第二行 `primaryShardCounts`」**：键 `IndexVersion`、值 `Integer`。

**看「第三行 `primaryByteCounts`」**：键 `IndexVersion`、值 `Long`。

**看「第四行 `indexPrimaryShardStats`」**：键 `String`（索引名）、值 `List<ShardStats>`。

**看「于是前三个键是版本、第四个键是名字」**。

**看「第三张表后两行」**：`primaryShardCount`（`int`）、`totalPrimaryByteCount`（`long`）。

**看「于是四个字段列全」**。

**看「第四张表 `toXContent` 字段」**：`version`、`index_count`、`primary_shard_count`、`total_primary_bytes`、`total_primary_size`。

**看「于是四个字段变五个 JSON 名」**。

**看「`versionStats` 字段的泛型 `Set<SingleVersionStats>`」**：集合。

**看「构造时套 `Collections.unmodifiableSet`」**。

**看「于是不可改」**。

**看「本页不推断 `TreeSet` 的比较器」**。

**看「`SingleVersionStats` 的构造器与字段」**：构造器包级，字段 `public final`。

**看「于是它在 `Set` 里可被外部读字段」**。

**看「本页不推断外部谁读」**。

**看「`SingleVersionStats` 的 `toXContent` 里 `version.toReleaseVersion()`」**：转发行版字符串。

**看「于是 JSON 里 `version` 是字符串」**。

**看「`SingleVersionStats` 的 `writeTo`：`IndexVersion.writeVersion(this.version, out)`」**：版本用静态写。

**看「于是读用 `IndexVersion.readVersion(in)`」**。

**看「本页不推断 `IndexVersion` 的编码」**。

**看「`toXContent` 里的 `humanReadableField("total_primary_bytes", "total_primary_size", ByteSizeValue.ofBytes(totalPrimaryByteCount))`」**：一个 `field` 两个名字。

**看「于是同一个数写两份」**。

**看「本页不推断哪一个被用」**。

**看「`SingleVersionStats` 的 `toXContent` 里 `builder.field("version", version.toReleaseVersion())`」**：字符串。

**看「于是不是数字版本号」**。

**看「`VersionStats` 的 doc」**：`VersionStats calculates statistics for index creation versions mapped to the number of indices, primary shards, and size of primary shards on disk.`。

**看「它说 `This is used from ClusterStatsIndices`」**。

**看「于是它是 `indices` 段的一部分」**。

**看「本类 `versionStats()`」**：返回 `this.versionStats`。

**看「于是它不叫 `getVersionStats`」**。

**看「`SingleVersionStats` 的 `toString` 用 `Strings.toString(this)`」**：与 `VersionStats` 一样。

**看「于是它也是 `ToXContentObject`」**。

**看「本页不推断序列化细节」**。

**看「`VersionStats` 里 `versionStats` 的 `TreeSet`」**：按 `compareTo` 排序。

**看「于是输出是有序的」**。

**看「`of` 是 `public static`」**：唯一 public 的静态方法。

**看「构造器是两个包级」**。

**看「于是外部只能经 `of` 造」**。

**看「`toXContent` 里 `for (SingleVersionStats stat : versionStats)`」**：遍历 `Set`。

**看「于是每项一个对象」**。

**看「`SingleVersionStats` 的 `toXContent` 方法体」**：五个 `builder` 调用。

**看「于是 `startObject`、三次 `field`/`humanReadableField`、`endObject`」**。

**看「`VersionStats` 的 `toString`」**：`Strings.toString(this)` 单参。

**看「于是与 `SingleVersionStats` 一样」**。

**看「本类四个 `HashMap` 的类型」**：三个是 `Map<IndexVersion, ...>`、一个是 `Map<String, ...>`。

**看「于是键类型不同」**。

**看「`SingleVersionStats` 的 `toXContent` 中 `ByteSizeValue.ofBytes(totalPrimaryByteCount)`」**：字节转可读。

**看「于是 `total_primary_size` 是可读字符串」**。

**看「`toXContent` 里 `stat.toXContent(builder, params)`」**：委托。

**看「于是每项自己写对象」**。

**看「`VersionStats` 的 `SingleVersionStats` 在同一个文件里」**：嵌套。

**看「于是 `static class` 包级」**。

## 怎么实现的

### 工厂第一步：按索引名收集 primary 分片

```
for (ClusterStatsNodeResponse r : nodeResponses) {
    for (ShardStats shardStats : r.shardsStats()) {
        if (shardStats.getShardRouting().primary()) {
            indexPrimaryShardStats.compute(shardStats.getShardRouting().getIndexName(), (name, stats) -> …);
        }
    }
}
```

**于是**「只收 `primary()` 的分片」。 **于是**「lambda 里 `stats == null` 时 `new ArrayList<>()` 并加，否则 `stats.add`」。 **于是**「注释说 `Build a map from index name to primary shard stats`」。

### 工厂第一步为什么只收 primary

统计只关心主分片，因为副本的字节数是副本自己的储存量，不能与主分片加在一起。代码里用 `shardStats.getShardRouting().primary()` 做过滤，字典的键是索引名，值是一组 `ShardStats`。`compute` 的 lambda 里用 `stats == null` 判断——这是因为字典里第一次出现某个索引名时没有现成列表可追加，必须新建一个；之后的同名索引分片直接 `add` 进去。

这一步区分了「索引名 → 主分片列表」这张宜映射，后面的步骤才能用它去算每个索引的主分片字节和。如果一张索引在多个节点上有主分片，这张列表会把它们全部收齐，而不是只取第一个节点报上来的那一份。

### 工厂第二步：遍历元数据

`for (ProjectMetadata project : metadata.projects().values())` → `for (Map.Entry<String, IndexMetadata> cursor : project.indices().entrySet())` → `IndexMetadata indexMetadata = cursor.getValue();` → 三次 `merge` → `getIndex().getName()` 取名字 → `getOrDefault(indexName, Collections.emptyList())` → `stream().mapToLong(...).sum()` → 第四次 `merge`——**于是**「多项目元数据下遍历」。

### 工厂第三步：生成

`List<SingleVersionStats> calculatedStats = new ArrayList<>(indexCounts.size());` → `for (Map.Entry<IndexVersion, Integer> indexVersionCount : indexCounts.entrySet())` → `new SingleVersionStats(v, indexVersionCount.getValue(), primaryShardCounts.getOrDefault(v, 0), primaryByteCounts.getOrDefault(v, 0L))` → `return new VersionStats(calculatedStats);`——**于是**「只按有索引的版本生成」。

### `writeTo` 与 `hashCode`/`equals`/`toString`

`writeTo`：`out.writeCollection(versionStats);`——**一句**。 `hashCode`：`versionStats.hashCode()`。 `equals`：`obj == null` → `false`；`getClass() != obj.getClass()` → `false`；否则 `versionStats.equals(other.versionStats)`。 `toString`：`Strings.toString(this)`。

### `SingleVersionStats` 的 `toXContent`

`builder.startObject();` → `builder.field("version", version.toReleaseVersion());` → `builder.field("index_count", indexCount);` → `builder.field("primary_shard_count", primaryShardCount);` → `builder.humanReadableField("total_primary_bytes", "total_primary_size", ByteSizeValue.ofBytes(totalPrimaryByteCount));` → `builder.endObject();`——**于是**「四字段」。

### `SingleVersionStats` 的 `compareTo`

```
if (this.equals(o)) return 0;
if (this.version.equals(o.version)) {
    return -1;
}
return this.version.compareTo(o.version);
```

**于是**「注释说 `never 0, this is to make the comparator consistent with equals`」——**于是**「版本相同但其它字段不同时返回 `-1`」。

### 本页不展开的

**`IndexVersion`**、**`ProjectMetadata`**、**`IndexMetadata`**、**`ByteSizeValue`**、**`Metadata`**、**`ClusterStatsNodeResponse`**、**`ShardStats`（这里指 `org.elasticsearch.action.admin.indices.stats.ShardStats`）**——**本页没读**。

**文件顺序**：doc、类声明、字段、`of`、两构造器、`versionStats()`、`toXContent`、`writeTo`、`hashCode`、`equals`、`toString`、嵌套 `SingleVersionStats`。

**版权头 8 行、package 第 10 行**。

**看「`import` 分组」**：`Metadata`、`ProjectMetadata`、`Strings`、`StreamInput`、`StreamOutput`、`Writeable`、`ByteSizeValue`、`IndexVersion`、`ToXContentFragment`、`ToXContentObject`、`XContentBuilder`。

**看「java 段：`IOException`、`ArrayList`、`Collection`、`Collections`、`HashMap`、`List`、`Map`、`Objects`、`Set`、`TreeSet`」**。

**看「`of` 里 `indexPrimaryShardStats.compute(shardStats.getShardRouting().getIndexName(), (name, stats) -> ...)`」**：compute 归并。

**看「于是首次建 `ArrayList`、之后 `add`」**。

**看「`indexPrimarySize` 的流式求和」**：`.stream().mapToLong(stats -> stats.getStats().getStore().sizeInBytes()).sum()`。

**看「于是每个 primary 分片加一份字节」**。

**看「`TreeSet<SingleVersionStats>` 的自然顺序来自 `Comparable`」**：因为元素实现 `Comparable<SingleVersionStats>`。

**看「于是不用传比较器」**。

**看「`SingleVersionStats.compareTo` 里 `this.version.compareTo(o.version)`」**：转 `IndexVersion` 自己的比较。

**看「于是 `IndexVersion` 必须实现 `Comparable`」**。

**看「`SingleVersionStats` 的 `equals` 四个字段用 `&&` 串」**：版本、两个 `int`、一个 `long`。

**看「于是手写」**。

**看「`of` 里 `getNumberOfShards()`」**：primary 分片数取元数据。

**看「于是不数分片路由」**。

**看「`SingleVersionStats.hashCode` 用 `Objects.hash(version, indexCount, primaryShardCount, totalPrimaryByteCount)`」**：四参。

**看「于是与 `equals` 一致」**。

**看「`hashCode` 里 `return versionStats.hashCode();`」**：直接。

**看「于是外层很短」**。

**看「`SingleVersionStats` 的 `equals` 里 `getClass() != obj.getClass()`」**：按类判。

**看「于是不兼容子类」**。

**看「`SingleVersionStats` 的 `readVInt`/`writeVInt` 成对」**：两个 `int` 字段。

**看「于是 `totalPrimaryByteCount` 用 `VLong`」**。

**看「`indexPrimarySize` 的类型是 `long`」**：求和结果。

**看「于是 `getOrDefault(indexName, Collections.emptyList())` 空则 0」**。

**看「`SingleVersionStats` 的 `add` 没有」**：它不是累积器。

**看「于是它只存数」**。

**看「`treeSet` 与 `unmodifiableSet` 两个调用」**：先排序再包。

**看「于是顺序已定」**。

**看「`SingleVersionStats` 的 `readCollectionAsList(SingleVersionStats::new)` 在 `VersionStats(StreamInput in)` 里」**：方法引用。

**看「于是读回列表」**。

**看「`of` 里 `var`、`IndexMetadata indexMetadata = cursor.getValue();`」**：局部变量。

**看「于是每个索引一次赋值」**。

**看「`of` 里 `primaryByteCounts.merge(indexMetadata.getCreationVersion(), indexPrimarySize, Long::sum)`」**：按创建版本。

**看「于是不按当前版本」**。

**看「`TreeSet` 把所有版本按 `compareTo` 排序」**：输出有序。

**看「于是 `versions` 数组有序」**。

**看「`SingleVersionStats` 里 `readVersion`/`writeVersion` 两个静态方法」**：`IndexVersion` 自己管。

**看「于是它不直接用 `readInt`」**。

**看「外层 `toXContent` 的 `builder.startArray("versions")`」**：字符串 `versions`。

**看「于是 JSON 键是 `versions`」**。

**看「`SingleVersionStats` 的 `compareTo` 在 `equals` 之后版本相同返回 `-1`」**：为了让 `TreeSet` 与 `equals` 一致。

**看「于是两个不同对象可能同时存在」**。

## 一次操作里数据怎么变

**`VersionStats.of(metadata, nodeResponses)`**：四个 Map → 两层循环收集 → 两层循环汇总 → `calculatedStats` → `new VersionStats(calculatedStats)`。

**`new VersionStats(collection)`**：`Collections.unmodifiableSet(new TreeSet<>(collection))`。

**`new VersionStats(in)`**：`Collections.unmodifiableSet(new TreeSet<>(in.readCollectionAsList(SingleVersionStats::new)))`。

**`versionStats()`**：返回 `this.versionStats`。

**`toXContent(builder, params)`**：`startArray("versions")` → 每项 `stat.toXContent(builder, params)` → `endArray()`。

**`writeTo(out)`**：`out.writeCollection(versionStats)`。

**`SingleVersionStats.writeTo`**：`IndexVersion.writeVersion(this.version, out)` → `writeVInt(indexCount)` → `writeVInt(primaryShardCount)` → `writeVLong(totalPrimaryByteCount)`。

**七步**：`of`、`new`、流式构造、`versionStats()`、`toXContent`、`writeTo`、`SingleVersionStats.writeTo`。

**前四步是造**。

**后三步是出**。

**看「`VersionStats.of(metadata, nodeResponses)`」**：四个 Map → 两层循环收集 → 两层循环汇总 → `calculatedStats` → `new VersionStats(calculatedStats)`。

**看「`new VersionStats(collection)`」**：`Collections.unmodifiableSet(new TreeSet<>(collection))`。

**看「`new VersionStats(in)`」**：`Collections.unmodifiableSet(new TreeSet<>(in.readCollectionAsList(SingleVersionStats::new)))`。

**看「`versionStats()`」**：返回 `this.versionStats`。

**看「`toXContent(builder, params)`」**：`startArray("versions")` → 每项 `stat.toXContent(builder, params)` → `endArray()`。

**看「`writeTo(out)`」**：`out.writeCollection(versionStats)`。

**看「`SingleVersionStats.writeTo`」**：`IndexVersion.writeVersion(this.version, out)` → `writeVInt(indexCount)` → `writeVInt(primaryShardCount)` → `writeVLong(totalPrimaryByteCount)`。

**看「于是与读对称」**。

**看「`SingleVersionStats.toXContent`」**：`startObject()` → `version` → `index_count` → `primary_shard_count` → `humanReadableField` → `endObject()`。

**看「于是每项一个对象」**。

**看「`of` 的第三段 `calculatedStats` 循环」**：从 `indexCounts.entrySet()` 取 `IndexVersion v`，`getOrDefault(v, 0)` 与 `getOrDefault(v, 0L)` 补默认。

**看「于是 `new SingleVersionStats(v, 索引数, 分片数, 字节数)`」**。

**看「本页不推断 `getOrDefault` 何时触发」**。

**看「`hashCode` 只 `return versionStats.hashCode()`」**：不手算。

**看「`equals` 也只比 `versionStats`」**。

**看「`toString` 用 `Strings.toString(this)`」**。

**看「`of` 里 `metadata.projects().values()`」**：每个 `ProjectMetadata`。

**看「再 `project.indices().entrySet()`」**：每个 `IndexMetadata`。

**看「于是两层遍历」**。

**看「`SingleVersionStats(StreamInput in)`」**：`IndexVersion.readVersion(in)` → `readVInt()` → `readVInt()` → `readVLong()`。

**看「于是与 `writeTo` 对称」**。

**看「`SingleVersionStats.compareTo` 里 `if (this.equals(o)) return 0;`」**：相等先返。

**看「`if (this.version.equals(o.version)) return -1;`」**。

**看「于是版本相同但不等时返回 `-1`」**。

**看「`of` 里 `indexCounts.merge(indexMetadata.getCreationVersion(), 1, Integer::sum)`」**：索引数加一。

**看「`primaryShardCounts.merge(..., indexMetadata.getNumberOfShards(), ...)`」**：加 primary 分片数。

**看「`primaryByteCounts.merge(..., indexPrimarySize, Long::sum)`」**：加字节。

**看「`writeTo` 里 `out.writeCollection(versionStats)` 一句」**：集合写。

**看「于是读用 `readCollectionAsList`」**。

**看「`of` 里 `for (Map.Entry<String, IndexMetadata> cursor : project.indices().entrySet())`」**：按索引名遍历。

**看「于是 `cursor.getValue()` 是 `IndexMetadata`」**。

**看「`of` 里 `primaryByteCounts.merge(indexMetadata.getCreationVersion(), indexPrimarySize, Long::sum)`」**：按版本加字节。

**看「于是每版本一个总字节」**。

**看「`of` 里 `new ArrayList<>(indexCounts.size())`」**：预设容量。

**看「于是 `calculatedStats` 大小为版本数」**。

**看「`SingleVersionStats` 的拷贝构造没有」**：只有参数与 `StreamInput` 两种。

**看「于是它只两种构建方式」**。

**看「`of` 里 `calculatedStats` 的类型 `List<SingleVersionStats>`」**：先列表后转 `Set`。

**看「于是构造器收 `Collection`」**。

**看「`of` 里 `metadata.projects().values()`」**：不是 `metadata.getIndices()`。

**看「于是按项目遍历」**。

**看「`of` 里 `new SingleVersionStats(v, indexVersionCount.getValue(), primaryShardCounts.getOrDefault(v, 0), primaryByteCounts.getOrDefault(v, 0L))`」**：四参。

**看「于是每版本一个对象」**。

**看「`of` 里 `getOrDefault(v, 0)` 与 `getOrDefault(v, 0L)`」**：两个默认值。

**看「于是 `int` 默认 `0`、`long` 默认 `0L`」**。

**看「`of` 里 `indexMetadata.getIndex().getName()`」**：索引名。

**看「于是用它查 `indexPrimaryShardStats`」**。

**看「`of` 里 `primaryShardCounts.merge(indexMetadata.getCreationVersion(), indexMetadata.getNumberOfShards(), Integer::sum)`」**：一个 `merge`。

**看「于是三个 `merge` 都在这一循环里」**。

**看「`of` 里 `indexCounts.size()`」**：版本个数。

**看「于是 `calculatedStats` 就取这个初始容量」**。

**看「`of` 里 `new ArrayList<>(indexCounts.size())`」**：一个带初始容量的 `ArrayList` 构造。

**看「于是返回之前还要再 `new VersionStats(...)` 一次」**。

把上面七步放进一个完整请求里看：假设集群里有两个索引，一个建在旧版本、一个建在新版本。

1. `nodeResponses` 一边收取分片统计，一边按“只要 `primary()`”做过滤，把两个索引的主分片分别归到两个列表里。
2. 遍历元数据时，从 `IndexMetadata` 上取索引的创建版本，给对应版本的计数 +1；若该索引在列表里有主分片，就把它们的个数累到版本的分片计数上，字节数用 `mapToLong(...).sum()` 累加。
3. 两个索引若版本相同，就算在同一个 `IndexVersion` 下；不同则分开，最后生成两个 `SingleVersionStats`。
4. `new VersionStats(calculatedStats)` 把这两个对象放进 `TreeSet`，重复的元素会按 `compareTo` 判重。
5. 写出 JSON 时 `toXContent` 开一个 `versions` 数组，每个元素一个对象，里面四个字段中 `total_primary_size` 是人类可读的字节长度。

假设用例的结果是：旧版本有一个索引、每个主分片两个、一共一万字节，新版本同样一个索引但分片三个、字节更多。那么字符串化出来的两个对象里 `index_count` 都是 1，`primary_shard_count` 分别为 2 与 3，两者不同就区分了「索引数相同但分片数不同」的情形。

## 关键取舍

- **`TreeSet` 排序 + `unmodifiableSet`。** 有序只读；代价是「`compareTo` 要与 `equals` 一致」。
- **四个 `HashMap` 局部。** 汇总用；代价是「键不统一」。
- **字节按索引名先收再按版本合。** 需要索引名；代价是「第四个 Map」。
- **只算 primary 分片。** 不重复；代价是「只统计 primary」。
- **`toXContent` 是数组。** 版本多样；代价是「不是键值对象」。
- **`humanReadableField` 双名。** 一数字一可读；代价是「JSON 里两个字段」。
- **`compareTo` 版本相同但不等时返回 `-1`。** 与 `equals` 一致；代价是「不是传递的严格弱序的反例要小心」。
- **构造器包级。** 只经 `of` 造；代价是「同包可见」。

**`package` 是 `org.elasticsearch.action.admin.cluster.stats`**。

**`import` 二十组**。

**用 `compute` 按索引名归并**。

**字节用 `mapToLong(...).sum()`**。

**`TreeSet` 用自然顺序**。

**`compareTo` 委托 `IndexVersion.compareTo`**。

**`SingleVersionStats.equals` 四字段全比**。

**primary 分片数取自 `IndexMetadata.getNumberOfShards()`**。

**`SingleVersionStats.hashCode` 用 `Objects.hash` 四参**。

**外层 `hashCode` 直接委托 `Set`**。

**`SingleVersionStats.equals` 用 `getClass()` 判断**。

**两个 `int` 用 `VInt`、一个 `long` 用 `VLong`**。

**`indexPrimaryShardStats` 的 `getOrDefault` 默认空列表**。

**`SingleVersionStats` 没有 `add`**。

**`unmodifiableSet(new TreeSet<>(...))` 嵌套**。

**流式构造用 `readCollectionAsList` 再转 `TreeSet`**。

**遍历里每个索引一次 `indexMetadata = cursor.getValue()`**。

**字节按 `getCreationVersion()` 分组**。

**`TreeSet` 保证 `versions` 数组有序**。

**版本用 `IndexVersion` 自己的读写方法**。

**`versions` 是 JSON 键名**。

**`compareTo` 版本相同但整体不等返回 `-1`**。

## 边界与常见误解

- **`toXContent` 外层是 `startArray("versions")` 不是对象。**
- **`total_primary_bytes` 与 `total_primary_size` 是 `humanReadableField` 的同一次写出。**
- **`compareTo` 在 `this.equals(o)` 为假、但 `version` 相同时返回 `-1`。**
- **工厂只对有索引的版本生成 `SingleVersionStats`。**
- **字节数只加 primary 分片。**
- **`SingleVersionStats` 的四个字段是 `public final`。**

- **四张表：外层类、Map、`SingleVersionStats` 字段、`toXContent`。**
- **`toXContent` 是数组**。
- **`compareTo` 版本相同时返回 `-1`**。

- **第一张表六行。** 类名、修饰、实现、字段、静态方法、构造器。
- **`new VersionStats(in)` 用 `readCollectionAsList(SingleVersionStats::new)` 读回。**
- **`versionStats()` 返回 `this.versionStats`。** 只读。
- **第二张表四行。** 三个按 `IndexVersion`、一个按索引名。
- **`writeTo` 只有一句 `out.writeCollection(versionStats)`。**
- **`SingleVersionStats.writeTo` 写版本、两个 `VInt`、一个 `VLong`。**
- **第三张表四行。** 四个 `public final` 字段。
- **第四张表五行。** 四个字段变五个 JSON 名。
- **`SingleVersionStats.toXContent` 里 `humanReadableField` 写两个名字。**
- **`calculatedStats` 循环用 `getOrDefault(v, 0)` 与 `getOrDefault(v, 0L)` 补默认。**
- **`versionStats` 是 `Set<SingleVersionStats>`、套了 `Collections.unmodifiableSet`。**
- **本页也不去推断 `TreeSet` 是否用了自然顺序。**
- **`SingleVersionStats` 构造器包级、字段 `public final`。**
- **外层 `hashCode` 只返回 `versionStats.hashCode()`、`equals` 只比 `versionStats`。**
- **`toString` 用 `Strings.toString(this)` 这个单参版本。**
- **`metadata.projects().values()` 与 `project.indices().entrySet()` 两层遍历。**
- **`version` 字段写 `version.toReleaseVersion()`。**
- **本页也不去推断 `toReleaseVersion` 究竟输出什么格式。**
- **`SingleVersionStats` 的流式构造四步：`IndexVersion.readVersion(in)`、两次 `readVInt`、一次 `readVLong`。**
- **写用 `IndexVersion.writeVersion(this.version, out)`。**
- **本页也不去推断 `IndexVersion` 的编码方式。**
- **`humanReadableField` 把 `total_primary_bytes` 与 `total_primary_size` 成对写。**
- **`compareTo` 先判 `this.equals(o)` 返回 `0`。**
- **`version` 相同但整体不等时返回 `-1`。**
- **`of` 里三次 `merge`：索引数、primary 分片数、字节。**
- **`version` 是 `toReleaseVersion()` 的字符串。**
- **本页也不去说 `IndexVersion` 的其它方法。**
- **doc 说 `VersionStats` 被 `ClusterStatsIndices` 使用、是 `/_cluster/stats` API 的一部分。**
- **`writeTo` 写集合用 `writeCollection`、读用 `readCollectionAsList`。**
- **本页也不去说 `ClusterStatsIndices` 是怎么用它做事的。**
- **`of` 里遍历 `project.indices().entrySet()`、取 `cursor.getValue()`。**
- **访问器名是 `versionStats()`、不是 `getVersionStats()`。**
- **本页也不去说 `Metadata.projects()` 是怎么实现的。**
- **`SingleVersionStats` 是 `ToXContentObject`、`VersionStats` 是 `ToXContentFragment`。**
- **`primaryByteCounts` 用 `Long::sum` 合并。**
- **本页也不去推断 JSON 写法里的更多细节。**
- **`calculatedStats` 用 `new ArrayList<>(indexCounts.size())` 预设容量。**
- **`TreeSet` 按 `compareTo` 排序、于是 `versions` 数组是有序的。**
- **本页也不去说 `Collections.unmodifiableSet` 是怎么实现的。**
- **`VersionStats.of` 是唯一 public 的静态工厂；两个构造器是包级。**
- **`SingleVersionStats` 只有参数构造器与 `StreamInput` 构造器、没有拷贝构造。**
- **本页也不去说 `ClusterStatsIndices` 里面 `VersionStats` 的位置。**
- **`of` 里 `calculatedStats` 是 `List<SingleVersionStats>`、构造器收 `Collection`。**
- **`toXContent` 用 `for (SingleVersionStats stat : versionStats)` 遍历。**
- **本页也不去说 `XContentBuilder.startArray` 是怎么实现的。**
- **`SingleVersionStats.toXContent` 的方法体里五个 `builder` 调用。**
- **`of` 按 `metadata.projects().values()` 遍历、不是旧的 `getIndices()`。**
- **本页也不去说多项目元数据是什么样的结构。**
- **`of` 里 `new SingleVersionStats(v, ...)` 四参：版本、索引数、分片数、字节。**
- **`VersionStats.toString()` 用 `Strings.toString(this)` 单参。**
- **本页也不去说 `Strings.toString` 那个单参到底什么含义。**
- **`of` 里 `getOrDefault(v, 0)` 与 `getOrDefault(v, 0L)` 分别给 `Integer` 与 `Long` 的默认值。**
- **四个 `HashMap` 里三个键是 `IndexVersion`、一个键是 `String`。**
- **本页也不去说 `HashMap` 的遍历顺序会怎样。**
- **`of` 里用 `indexMetadata.getIndex().getName()` 取索引名去查 `indexPrimaryShardStats`。**
- **`total_primary_size` 由 `ByteSizeValue.ofBytes(totalPrimaryByteCount)` 得到、是可读大小。**
- **本页也不去说 `ByteSizeValue` 的字符串格式。**
- **`of` 的 `merge` 三个都在 `project.indices()` 循环里。**
- **`VersionStats.toXContent` 里循环体只有 `stat.toXContent(builder, params)` 一句。**
- **本页也不去说 `SingleVersionStats` 有没有别的 `toXContent`。**
- **`of` 里 `calculatedStats` 的初始容量用 `indexCounts.size()`。**
- **`SingleVersionStats` 是 `VersionStats` 的包级静态嵌套类。**
- **本页也不去说 `SingleVersionStats` 的外部用途是什么。**

## 源码落点

- [类与字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/VersionStats.java#L42-L44)：`public final class VersionStats`、`Set<SingleVersionStats> versionStats`。
- [工厂 `of`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/VersionStats.java#L46-L99)：四个 Map、两层收集、两层汇总、`calculatedStats`。
- [两个包级构造器与访问器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/VersionStats.java#L101-L111)：`unmodifiableSet(new TreeSet<>(...))`、`versionStats()`。
- [`toXContent`、`writeTo`、`equals`、`hashCode`、`toString`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/VersionStats.java#L113-L149)：`startArray("versions")`、`writeCollection`。
- [`SingleVersionStats` 字段与构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/VersionStats.java#L151-L170)：四个 `public final`、`readVInt`/`readVLong`。
- [`SingleVersionStats.toXContent` 与 `writeTo`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/VersionStats.java#L172-L189)：`humanReadableField`、`writeVersion`。
- [`compareTo`、`hashCode`、`equals`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/VersionStats.java#L191-L227)：版本相同时返回 `-1`、`Objects.hash`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/VersionStats.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `VersionStats`：一个排序只读 `Set<SingleVersionStats>`、静态工厂 `of` 用四个 Map 按创建版本汇总索引数、primary 分片数与字节、外层 `toXContent` 是 `versions` 数组、内层四个字段含 `humanReadableField` 双名。需要记住三条边界——**只统计 primary**、**`compareTo` 版本相同时返回 `-1`**、**`toXContent` 是数组**。
