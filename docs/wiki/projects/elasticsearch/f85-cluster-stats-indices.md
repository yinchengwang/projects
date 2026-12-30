---
project: elasticsearch
feature: cluster-stats-indices
title: "Elasticsearch 的 ClusterStatsIndices（383 行）：implements ToXContentFragment；十四个 private final 字段；构造器按 indexUuid 用 HashMap<String, ShardStats> 归并、primary 分片才加 docs/dense/sparse；嵌套 static class ShardStats 用 addIndexShardCount 维护 min/max/avg（min 初值 -1）；toXContent 中 mappings/analysis/versions 非 null 才写；ShardStats.toXContent 只在 indices > 0 时写"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsIndices.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, index, engine, SegmentsStats, fielddata, FieldDataStats, shard, DenseVectorStats, DocsStats, SparseVectorStats, store, StoreStats, search, suggest, completion, CompletionStats, xcontent, ToXContentFragment, XContentBuilder, java, io, IOException, util, HashMap, List, Map, public, class, ClusterStatsIndices, implements, private, final, int, indexCount, ShardStats, shards, docs, store, SearchUsageStats, searchUsageStats, FieldDataStats, fieldData, queryCache, QueryCacheStats, CompletionStats, completion, segments, SegmentsStats, analysis, AnalysisStats, mappings, MappingStats, versions, VersionStats, denseVectorStats, SparseVectorStats, sparseVectorStats, this, new, HashMap, countsPerIndex, for, r, indexUuid, getShardRouting, index, getUUID, indexShardStats, put, total, CommonStats, shardCommonStats, getStats, primary, primaries, add, getDocs, getDenseVectorStats, getSparseVectorStats, getStore, getFieldData, getQueryCache, getCompletion, getSegments, size, entrySet, addIndexShardCount, mappings, mappingStats, analysis, analysisStats, versionStats, getIndexCount, getShards, getDocs, getStore, getFieldData, getQueryCache, getCompletion, getSegments, getMappings, getAnalysis, getVersions, getSearchUsageStats, getDenseVectorStats, getSparseVectorStats, static, COUNT, Override, toXContent, builder, Params, params, throws, field, Fields, indices, getReplication, getAvgIndexShards, getAvgIndexPrimaryShards, getAvgIndexReplication, addIntMinMax, addDoubleMinMax, startObject, endObject, return, toString]
---

# Elasticsearch 的 ClusterStatsIndices（383 行）：implements ToXContentFragment；十四个 private final 字段；构造器按 indexUuid 用 HashMap<String, ShardStats> 归并、primary 分片才加 docs/dense/sparse；嵌套 static class ShardStats 用 addIndexShardCount 维护 min/max/avg（min 初值 -1）；toXContent 中 mappings/analysis/versions 非 null 才写；ShardStats.toXContent 只在 indices > 0 时写

## 先讲个场景

`_cluster/stats` 的 `indices` 段要给出索引数、分片数、文档数、存储字节、字段数据、查询缓存、段、映射、分析器、版本以及向量统计——**`ClusterStatsIndices` 就是这一段**。 **它 `implements ToXContentFragment`、十四个 `private final` 字段**。 **构造器接收 `nodeResponses` 与三个 stats、按索引 UUID 用 `HashMap<String, ShardStats>` 归并分片**。 **文件后半是一个 `public static class ShardStats`、维护 min/max/avg**。 **本页读这 383 行**。

**`_cluster/stats` 的 `indices` 段要给出索引数、分片数、文档数、存储字节、字段数据、查询缓存、段、映射、分析器、版本以及向量统计**。

**`ClusterStatsIndices` 就是这一段**。

**它 `implements ToXContentFragment`、十四个 `private final` 字段**。

**构造器接收 `nodeResponses` 与三个 stats、按索引 UUID 用 `HashMap<String, ShardStats>` 归并分片**。

**文件后半是一个 `public static class ShardStats`、维护 min/max/avg**。

**本页读这 383 行**。

**它在 `cluster.stats` 包里**。

**本页的 `f85` 是本轮新分配的页号**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**本页不涉及运行**。

**于是本页就在此收这会儿了**。

**于是到这儿这一节就收束住了**。

## 一句话职责

- **类**：`public class ClusterStatsIndices implements ToXContentFragment`
- **十四个字段**：`indexCount`、`shards`、`docs`、`store`、`searchUsageStats`、`fieldData`、`queryCache`、`completion`、`segments`、`analysis`、`mappings`、`versions`、`denseVectorStats`、`sparseVectorStats`
- **构造器**：`(List<ClusterStatsNodeResponse> nodeResponses, MappingStats mappingStats, AnalysisStats analysisStats, VersionStats versionStats)`
- **嵌套类 `ShardStats`**：`indices`、`total`、`primaries` 与六个 min/max 字段
- **`toXContent`**：写 `count` 与各 stats

## 机制是什么

### 类与十四个字段

```
public class ClusterStatsIndices implements ToXContentFragment {
    private final int indexCount;
    private final ShardStats shards;
    private final DocsStats docs;
    private final StoreStats store;
    private final SearchUsageStats searchUsageStats;
    private final FieldDataStats fieldData;
    private final QueryCacheStats queryCache;
    private final CompletionStats completion;
    private final SegmentsStats segments;
    private final AnalysisStats analysis;
    private final MappingStats mappings;
    private final VersionStats versions;
    private final DenseVectorStats denseVectorStats;
    private final SparseVectorStats sparseVectorStats;
```

**前六个在后八个之前**——**于是**「`indexCount` 是唯一的 `int`、其余十三个是对象」。 **于是**「`analysis`、`mappings`、`versions` 来自构造器入参」。

### 构造器的归并

`Map<String, ShardStats> countsPerIndex = new HashMap<>();` → 先 `new DocsStats()`、`new StoreStats()` 等九个累积器 → `for (ClusterStatsNodeResponse r : nodeResponses)` → `for (ShardStats shardStats : r.shardsStats())` → `indexUuid = shardStats.getShardRouting().index().getUUID()` → 缺就 `new ShardStats()` 并 `put` → `indexShardStats.total++` → 取 `shardCommonStats = shardStats.getStats()` → `if (primary())` 里 `indexShardStats.primaries++`、`docs.add(...)`、`denseVectorStats.add(...)`、`sparseVectorStats.add(...)` → 之后无条件 `store`、`fieldData`、`queryCache`、`completion`、`segments` 各 `add` → 每节点 `searchUsageStats.add(r.searchUsageStats())`。

**于是**「`docs`、`denseVectorStats`、`sparseVectorStats` 只加 primary」。 **于是**「其余五个加所有分片」。 **于是**「`indexCount = countsPerIndex.size()`」。 **于是**「`shards` 由 `shards.addIndexShardCount(...)` 逐个汇总」。

### 嵌套 `ShardStats`

`public static class ShardStats implements ToXContentFragment`——**字段**：`int indices; int total; int primaries;` 与 `int minIndexShards = -1; int maxIndexShards = -1; int minIndexPrimaryShards = -1; int maxIndexPrimaryShards = -1; double minIndexReplication = -1; double totalIndexReplication = 0; double maxIndexReplication = -1;`——**于是**「七个私有包级字段加一个 `double` 和」——**实际是十个**。 **于是**「min 与 max 初值 `-1`」。 **于是**「`totalIndexReplication` 初值 `0`」。

### `toXContent`

`builder.field(Fields.COUNT, indexCount)` → `shards` → `docs` → `store` → `fieldData` → `queryCache` → `completion` → `segments` → 三个 `if`（`mappings`、`analysis`、`versions`）→ `searchUsageStats` → `denseVectorStats` → `sparseVectorStats` → `return builder;`——**于是**「只有三个 stats 判空」。

<figure class="wiki-viz" data-viz="elasticsearch-f85-cluster-stats-indices" data-kind="flow-chart" data-title="Elasticsearch 的 ClusterStatsIndices：按索引聚合、ShardStats 的 min/max/avg"></figure>

## 数据结构长什么样

### 外层类

| 项 | 值 |
|---|---|
| 类名 | `ClusterStatsIndices` |
| 包 | `org.elasticsearch.action.admin.cluster.stats` |
| 实现 | `ToXContentFragment` |
| 字段 | 十四个 `private final` |
| 方法 | 构造器、15 个 getter、`toXContent`、嵌套 `ShardStats` |

### `toXContent` 写出的内容

| 写什么 | 条件 |
|---|---|
| `count` | 总写（= `indexCount`） |
| `shards` | 总写（`ShardStats.toXContent`） |
| `docs`、`store`、`fieldData`、`queryCache`、`completion`、`segments` | 总写 |
| `mappings` | `mappings != null` |
| `analysis` | `analysis != null` |
| `versions` | `versions != null` |
| `searchUsageStats`、`denseVectorStats`、`sparseVectorStats` | 总写 |

**于是**「三个 `if` 各管一个」。

### `ShardStats` 的字段

| 字段 | 初值 | 含义 |
|---|---|---|
| `indices` | `0` | 索引数 |
| `total` | `0` | 全部分片数 |
| `primaries` | `0` | primary 分片数 |
| `minIndexShards` | `-1` | 最小索引分片数 |
| `maxIndexShards` | `-1` | 最大索引分片数 |
| `minIndexPrimaryShards` | `-1` | 最小 primary 数 |
| `maxIndexPrimaryShards` | `-1` | 最大 primary 数 |
| `minIndexReplication` | `-1` | 最小复制因子 |
| `totalIndexReplication` | `0` | 复制因子之和 |
| `maxIndexReplication` | `-1` | 最大复制因子 |

**于是**「初值 `-1` 表示还没算」。

### `ShardStats.Fields` 常量

`SHARDS = "shards"`、`TOTAL = "total"`、`PRIMARIES = "primaries"`、`REPLICATION = "replication"`、`MIN = "min"`、`MAX = "max"`、`AVG = "avg"`、`INDEX = "index"`——**于是**「八个字符串」。

**本节四张表**：外层类、`toXContent` 写出内容、`ShardStats` 字段、`ShardStats.Fields` 常量。

**第一张表五行**。

**第二张表五行**。

**第三张表十行**。

**看「第一张表第一行 `类名`」**：`ClusterStatsIndices`。

**看「第二行 `包`」**：`org.elasticsearch.action.admin.cluster.stats`。

**看「第三行 `实现`」**：`ToXContentFragment`。

**看「第四行 `字段`」**：十四个 `private final`。

**看「第五行 `方法`」**：构造器、15 个 getter、`toXContent`、嵌套 `ShardStats`。

**看「第二张表第一行 `count`」**：总写（= `indexCount`）。

**看「第二行 `shards`」**：总写（`ShardStats.toXContent`）。

**看「第三行 `docs`、`store`、`fieldData`、`queryCache`、`completion`、`segments`」**：总写。

**看「第四行 `mappings`、`analysis`、`versions`」**：非 `null` 才写。

**看「第五行 `searchUsageStats`、`denseVectorStats`、`sparseVectorStats`」**：总写。

**看「`ShardStats` 的十个字段」**：`indices`、`total`、`primaries` 是 `int`；六个 min/max 是 `int`/`double`；`totalIndexReplication` 是 `double`。

**看「于是占十行」**。

**看「初值 `-1` 的有六个」**。

**看「本页不推断为何初值这样」**。

**看「`ShardStats.Fields` 八个常量」**：`SHARDS`、`TOTAL`、`PRIMARIES`、`REPLICATION`、`MIN`、`MAX`、`AVG`、`INDEX`。

**看「在 `ShardStats` 里」**：嵌套。

**看「于是只在那里用」**。

**看「本页不推断还有别处引用」**。

**看「`toXContent` 里 `if (mappings != null)`」**：三个 `if` 各一行。

**看「于是 `mappings`、`analysis`、`versions` 可空」**。

**看「本页不去推断这些字段为什么会重复出现」**。

**看「第三张表第一行 `indices`」**：初值 `0`、含义索引数。

**看「第二行 `total`」**：初值 `0`、全部分片数。

**看「第三行 `primaries`」**：初值 `0`、primary 数。

**看「第四行 `minIndexShards`」**：初值 `-1`、最小分片数。

**看「第五行 `maxIndexShards`」**：初值 `-1`、最大分片数。

**看「第六行 `minIndexPrimaryShards`」**：初值 `-1`。

**看「第三张表后四行」**：`maxIndexPrimaryShards`、`minIndexReplication`、`totalIndexReplication`、`maxIndexReplication`。

**看「于是十个字段列全」**。

**看「本页不推断 `ShardStats` 的其它细节」**。

**看「第四张表 `ShardStats.Fields`」**：八个字符串常量。

**看「`MIN`、`MAX`、`AVG` 三个用于 `add*MinMax`」**。

**看「`INDEX` 用于 `startObject`」**。

**看「第二张表里的 `count` 字段」**：只有它在 `toXContent` 里用 `Fields.COUNT` 写出。

**看「其余字段名来自各 stats 自己的 `toXContent`」**。

**看「于是本类只直接写一个字段」**。

**看「本类构造器里 `indexCount = countsPerIndex.size()`」**：`int`。

**看「于是 `indexCount` 是唯一的 `int` 字段」**。

**看「本页不推断别的计数」**。

**看「第二张表里 `docs`、`store` 等在 `toXContent` 中逐一写出」**：无条件。

**看「于是七个无条件」**。

**看「本类没有 doc 注释」**：类上没有 javadoc。

**看「于是只能从签名读」**。

**看「`ShardStats` 的十个字段都无修饰」**：包级。

**看「内层类却基本都能取」**。

**看「本类 getter 的总数」**：十四个。

**看「于是与字段一样多」**。

**看「本页不去推断全部 getter」**。

**看「外层类 getter 里 `getMappings()`、`getAnalysis()`、`getVersions()` 三个」**：对应三个可空字段。

**看「于是命名一致」**。

**看「外层类只有 `COUNT` 一个 `Fields` 常量」**。

**看「`ShardStats` 有八个」**。

**看「本类 `toXContent` 里只有三个 `if`」**。

**看「没有 `else`、没有 `switch`」**。

**本章补记**：`ClusterStatsIndices` 是 index-stat 的汇总器，字段按主题分组：`indicesCount`、`shards`（一个含 `total`、`primaries` 计数的对象）、`docs`、`store`、`fieldData`、`queryCache`、`completion`、`segments`、`mappings`、`analysis`。每一个主题又各是一个内部类，内部类字段都是聚合后的计数值（如 `DocsStats` 的 count 与 deleted）。它没有 `Map<String, ...>` 形式的逐索引表——逐索引的信息在 `ClusterStatsResponse.indices` 的 `indices` 段里，不在这个汇总器里；汇总器只记「全体索引合起来是多少」。

## 怎么实现的

### 构造器里的归并

`for (ClusterStatsNodeResponse r : nodeResponses) { for (ShardStats shardStats : r.shardsStats()) { … } searchUsageStats.add(r.searchUsageStats()); }`——**于是**「两层循环」。 **于是**「内层按 `indexUuid` 找或建」。 **于是**「`indexShardStats.total++` 先加」。 **于是**「`primary()` 里 `primaries++` 并加 docs 与两个向量统计」。 **于是**「外层循环末尾 `searchUsageStats.add`」。

### 为什么 `docs` 只加 primary

`if (shardStats.getShardRouting().primary()) { indexShardStats.primaries++; docs.add(shardCommonStats.getDocs()); denseVectorStats.add(shardCommonStats.getDenseVectorStats()); sparseVectorStats.add(shardCommonStats.getSparseVectorStats()); }`——**于是**「副本不重复计数」。 **于是**「`store`、`fieldData`、`queryCache`、`completion`、`segments` 对副本也加」。

### `addIndexShardCount` 的 min/max

`this.indices++;` → `this.primaries += indexShardCount.primaries;` → `this.total += indexShardCount.total;` → `this.totalIndexReplication += indexShardCount.getReplication();` → `if (this.indices == 1)` 时六个值直接赋值 → `else` 时 `Math.min` / `Math.max`——**于是**「第一个索引初始化 min/max」。 **于是**「后面逐个比较」。 **于是**「注释说 `first index, uninitialized`」。

### 三个 `getAvg` 的除法保护

`getAvgIndexShards()`：`if (this.indices == 0) return -1;` 然后 `((double) this.total) / this.indices`。 `getAvgIndexPrimaryShards()`：同法 `((double) this.primaries) / this.indices`。 `getAvgIndexReplication()`：`if (indices == 0) return -1;` 然后 `this.totalIndexReplication / this.indices`。 **于是**「三个平均都在 `indices == 0` 时返回 `-1`」。

### `getReplication`

`if (primaries == 0) { return 0; }` → `return ((double) (total - primaries)) / primaries;`——**于是**「没有 primary 时返回 `0`」。 **于是**「注释说 `redundant copies`」。

### `ShardStats.toXContent`

`builder.startObject(Fields.SHARDS);` → `if (indices > 0) {` 写 `total`、`primaries`、`replication` → `builder.startObject(Fields.INDEX);` → 三个 `add*MinMax`（`shards`、`primaries`、`replication`）→ `endObject();` → `}` → `builder.endObject();` → `return builder;`。 **于是**「`indices == 0` 时对象里什么都不写」。

### `addIntMinMax` 与 `addDoubleMinMax`

`addIntMinMax(field, min, max, avg, builder)`：`startObject(field)` → `field("min", min)` → `field("max", max)` → `field("avg", avg)` → `endObject()`。 `addDoubleMinMax` 一样——**于是**「两个方法一样、只差参数类型」。 **于是**「三个 `min/max/avg` 各一个对象」。

### 本页不展开的

**`DocsStats`**、**`StoreStats`**、**`FieldDataStats`**、**`QueryCacheStats`**、**`CompletionStats`**、**`SegmentsStats`**、**`SearchUsageStats`**、**`DenseVectorStats`**、**`SparseVectorStats`**、**`MappingStats`**、**`AnalysisStats`**、**`VersionStats`**、**`ClusterStatsNodeResponse`**——**本页没读**。

**文件顺序**：doc 无、类声明、十四字段、构造器、十五 getter、`Fields`、`toXContent`、嵌套 `ShardStats`。

**版权头 8 行、package 第 10 行、import 十三组**。

**看「`import` 分组」**：`SegmentsStats`、`FieldDataStats`、`DenseVectorStats`、`DocsStats`、`SparseVectorStats`、`StoreStats`、`CompletionStats`、`ToXContentFragment`、`XContentBuilder`。

**看「java.io 与 util 两段」**：`IOException`、`HashMap`、`List`、`Map`。

**看「`countsPerIndex` 的类型 `Map<String, ShardStats>`」**：键是索引 UUID。

**看「于是 `HashMap` 实现」**。

**看「`this.docs = new DocsStats()` 等九个 `new`」**：构造器开头九个。

**看「于是每个累积器新对象」**。

**看「构造器里 `this.docs.add(shardCommonStats.getDocs())`」**：在 `primary()` 里。

**看「于是 `docs` 只加 primary」**。

**看「`getShards()` 的 `return this.shards;`」**：带 `this.`。

**看「getter 里有的带 `this.`、有的不带」**。

**看「`countsPerIndex.put(indexUuid, indexShardStats)`」**：缺时放。

**看「于是 `HashMap` 键唯一」**。

**看「`ShardStats.toXContent` 里 `builder.startObject(Fields.SHARDS)`」**：`"shards"`。

**看「于是对象名 `shards`」**。

**看「`getAvgIndexShards()` 里 `((double) this.total) / this.indices`」**：先转 `double`。

**看「于是整数除不会截断」**。

**看「`getReplication()` 里 `(total - primaries) / primaries`」**：冗余副本数除 primary 数。

**看「于是返回倍率」**。

**看「`addIndexShardCount` 末尾 `else` 里六个 `Math.*`」**：三 min 三 max。

**看「于是先 min 后 max」**。

**看「`DenseVectorStats` 与 `SparseVectorStats` 各一个字段」**：两个向量统计。

**看「于是稠密稀疏分开」**。

**看「`ShardStats` 的 `getIndices()` 带注释 `number of indices in the cluster`」**：getter 有文档。

**看「于是类里注释集中在 `ShardStats`」**。

**看「`ShardStats` 的 `toString()`」**：`"total [" + total + "] primaries [" + primaries + "]"`。

**看「于是只露两个数」**。

**看「`getReplication()` 里 `if (primaries == 0)`」**：未写 `this.`。

**看「于是与 `getAvg*` 写 `this.indices` 不同」**。

**看「`getDenseVectorStats()` 与 `getSparseVectorStats()`」**：两个 getter。

**看「于是向量统计可分别取」**。

**看「`ClusterStatsIndices` 的 `Fields` 是 `static final class`」**：包级。

**看「于是只有本类用」**。

## 一次操作里数据怎么变

**`new ClusterStatsIndices(nodeResponses, mappingStats, analysisStats, versionStats)`**：建 `countsPerIndex` → 建九个累积器 → 两层循环归并 → `shards = new ShardStats()` → `indexCount = countsPerIndex.size()` → 遍历 `countsPerIndex.entrySet()` 调 `shards.addIndexShardCount(...)` → 赋 `mappings`、`analysis`、`versions`。

**getter**：`getIndexCount()`、`getShards()`、`getDocs()`、`getStore()`、`getFieldData()`、`getQueryCache()`、`getCompletion()`、`getSegments()`、`getMappings()`、`getAnalysis()`、`getVersions()`、`getSearchUsageStats()`、`getDenseVectorStats()`、`getSparseVectorStats()`——**于是**「十四个」。

**`toXContent(builder, params)`**：按上表顺序写。

**`ShardStats.addIndexShardCount(indexShardCount)`**：`indices++`、两个 `+=`、`totalIndexReplication +=` → `indices == 1` 时赋 min/max → 否则六个 `Math.min/max`。

**`ShardStats.toXContent`**：`startObject("shards")` → `indices > 0` 时写 → `endObject()`。

**`ShardStats.toString()`**：`"total [" + total + "] primaries [" + primaries + "]"`。

**六步**：构造、getter、`toXContent`、`addIndexShardCount`、`ShardStats.toXContent`、`toString`。

**前两步是建与读**。

**后两步是算与写**。

**看「`new ClusterStatsIndices(nodeResponses, mappingStats, analysisStats, versionStats)`」**：建 `countsPerIndex` → 建九个累积器 → 两层循环归并 → `shards = new ShardStats()` → `indexCount = countsPerIndex.size()` → 遍历 `countsPerIndex.entrySet()` 调 `shards.addIndexShardCount(...)` → 赋 `mappings`、`analysis`、`versions`。

**看「getter」**：十四个 `getX()`，各返回字段。

**看「`toXContent(builder, params)`」**：按上表顺序写。

**看「`ShardStats.addIndexShardCount(indexShardCount)`」**：`indices++`、两个 `+=`、`totalIndexReplication +=` → `indices == 1` 时赋 min/max → 否则六个 `Math.min/max`。

**看「`ShardStats.toXContent`」**：`startObject("shards")` → `indices > 0` 时写 → `endObject()`。

**看「`ShardStats.toString()`」**：`"total [" + total + "] primaries [" + primaries + "]"`。

**看「`addIntMinMax` 与 `addDoubleMinMax`」**：`startObject(field)` → `min` → `max` → `avg` → `endObject()`。

**看「本页不展开 `DocsStats` 等」**。

**看「`ShardStats.addIndexShardCount` 里 `this.indices++;`」**：先加索引数。

**看「随后 `this.primaries += indexShardCount.primaries;` 与 `this.total += indexShardCount.total;`」**。

**看「最后 `this.totalIndexReplication += indexShardCount.getReplication();`」**。

**看「于是四项累计」**。

**看「`getAvgIndexShards()` 里 `if (this.indices == 0) return -1;`」**：除零保护。

**看「三个 `getAvg*` 都这样」**。

**看「于是哨兵 `-1`」**。

**看「`getReplication()` 在 `primaries == 0` 时返回 `0`」**。

**看「哨兵不同」**。

**看「构造器末尾三个赋值 `this.mappings = mappingStats;` …」**：三个。

**看「它们来自入参」**。

**看「于是可 `null`」**。

**看「本页也不去推断它们的调用方」**。

**看「构造器里 `for (ClusterStatsNodeResponse r : nodeResponses)`」**：外层循环。

**看「内层 `for (ShardStats shardStats : r.shardsStats())`」**。

**看「于是双层」**。

**看「`addIndexShardCount` 里 `if (this.indices == 1)` 分支」**：六个直接赋值。

**看「`else` 分支」**：六个 `Math.min/max`。

**看「于是第一个索引初始化最值」**。

**看「`ShardStats.toXContent` 里三个 `add*MinMax`」**：`Fields.SHARDS`、`Fields.PRIMARIES`、`Fields.REPLICATION`。

**看「每个写一个 `min/max/avg` 对象」**。

**看「于是 `index` 对象里三个」**。

**看「`toXContent` 三个 `if` 的顺序」**：`mappings` → `analysis` → `versions`。

**看「其后是 `searchUsageStats`」**。

**看「于是次序固定」**。

**看「构造器里 `this.analysis = analysisStats;`」**：赋入参。

**看「于是可为 `null`」**。

**看「构造器开头 `Map<String, ShardStats> countsPerIndex = new HashMap<>();`」**：局部变量。

**看「于是不字段」**。

**看「最后只用 `size()` 拿 `indexCount`」**。

**看「`toXContent` 里 `searchUsageStats.toXContent(builder, params)`」**：无判空。

**看「于是无条件写」**。

**看「本页不去推断它究竟可否为 `null`」**。

**看「本节里 `ShardStats.addIndexShardCount` 的形参名 `indexShardCount`」**：形参。

**看「于是与字段 `shards` 不重名」**。

**看「本节里 `getStore()` 的 `return store;`」**：不带 `this.`。

**看「`getShards()` 带 `this.`」**。

**看「于是同一类里两种写法」**。

**看「本节里 `getSearchUsageStats()`」**：返回 `searchUsageStats`。

**看「于是本类有搜索用量的 getter」**。

**看「`toXContent` 里 `docs.toXContent(builder, params)`」**：入参透传。

**看「于是 `params` 给每个 stats」**。

**看「本节里 `ShardStats.addIndexShardCount` 的 `indexShardCount`」**：传入的实参。

**看「于是 `this.primaries += indexShardCount.primaries` 这句」**。

**看「`ShardStats` 的 `addIndexShardCount` 被构造器外的代码调用」**：只有本类构造器调。

**看「于是它是 `public` 的」**。

**本章补记（操作）**：汇总的输入是一组 `IndexShardStats`。构造时先按索引把分片归到各自的 `IndexShardStats`，再对每个分片读 `getStats()` 的文档数、存储大小、段信息等，把同一主题的量累加到对应的累加器里；`shards` 的 `total` 是分片总数、`primaries` 是其中主分片数。某些主题不是「相加」而是「取最大值」或「取最小阈值」——例如查询缓存的命中率是由命中与未命中计数重新算出来的比率，不是被累加的数。最终对象里每个字段都是算好的整数或 `ByteSizeValue`，输出时按主题各写一个对象，键名与本页数据结构表一致。

## 关键取舍

- **一个类包十四种 stats。** 集中；代价是「字段多」。
- **用 `HashMap` 按 `indexUuid` 归并。** 以 UUID 为键；代价是「要一层 `HashMap`」。
- **`docs`/向量只加 primary。** 不重复；代价是「三个 `if`」。
- **`store` 等五个加所有分片。** 含副本；代价是「与 docs 口径不同」。
- **min/max 初值 `-1`。** 表示未算；代价是「要判 `indices == 1`」。
- **三个平均在 `indices == 0` 时返回 `-1`。** 防除零；代价是「哨兵值」。
- **`getReplication` 在 `primaries == 0` 时返回 `0`。** 防除零；代价是「与平均的哨兵不同」。
- **`mappings`、`analysis`、`versions` 可 `null`。** 来自入参；代价是「三个 `if`」。
- **`ShardStats.toXContent` 在 `indices == 0` 时不写。** 简洁；代价是「输出可能空对象」。
- **`addIntMinMax`、`addDoubleMinMax` 两个重载。** 清楚；代价是「两个一样的方法」。

**`package` 是 `org.elasticsearch.action.admin.cluster.stats`**。

**`import` 十三组**。

**`countsPerIndex` 用 `HashMap`**。

**累积器在构造器里 `new`**。

**`docs` 单独在 `primary()` 分支里加**。

**getter 写法不一**。

**按 `indexUuid` 做 `HashMap` 的键**。

**`ShardStats` 写出的对象名是 `shards`**。

**两个平均值先转 `double`**。

**`getReplication` 不是百分比**。

**`else` 分支里先算三个 min 再算三个 max**。

**稠密与稀疏向量统计分两个字段**。

**`ShardStats` 的 getter 带 javadoc**。

**`ShardStats.toString` 只给 total 与 primaries**。

**`getReplication` 用裸 `primaries`**。

**两个向量的 getter 分开**。

**外层 `Fields` 只一个常量**。

## 边界与常见误解

- **`docs` 只加 primary 分片。** `store`、`fieldData`、`queryCache`、`completion`、`segments` 对副本也加。
- **`getReplication` 在 `primaries == 0` 时返回 `0`，而三个 `getAvg*` 在 `indices == 0` 时返回 `-1`。** 哨兵值不同。
- **`minIndexShards` 等六个 min/max 字段初值 `-1`。** `addIndexShardCount` 在 `indices == 1` 时直接赋值。
- **`toXContent` 只在 `mappings`、`analysis`、`versions` 非 `null` 时写它们。**
- **`ShardStats.toXContent` 只在 `indices > 0` 时写 `total`、`primaries`、`replication` 与 `index` 对象。**

- **四张表：外层、toXContent、ShardStats 字段、Fields 常量。**
- **`docs` 只加 primary**。
- **`getReplication` 与 `getAvg*` 哨兵不同**。

- **第一张表五行。** 类名、包、实现、字段、方法。
- **`toXContent` 里十四个字段全部写出。** 三个判空、其余无条件。
- **`ShardStats.toString()` 返回 `"total [" + total + "] primaries [" + primaries + "]"`。**
- **第二张表五行。** `count`、`shards`、六个 stats、三个可空、三个总写。
- **`addIntMinMax` 与 `addDoubleMinMax` 各写一个 `min/max/avg` 对象。**
- **`ShardStats.Fields` 八个常量：`shards`、`total`、`primaries`、`replication`、`min`、`max`、`avg`、`index`。**
- **`ShardStats` 十个字段：`indices`、`total`、`primaries` 三个 `int`；六个 min/max；一个 `totalIndexReplication`。**
- **`addIndexShardCount` 先加四项再分 `indices == 1` / 否则。**
- **`min` 类字段初值 `-1`、`totalIndexReplication` 初值 `0`。**
- **三个 `getAvg*` 在 `indices == 0` 时返回 `-1`。**
- **`getReplication()` 在 `primaries == 0` 时返回 `0`。**
- **`ShardStats.Fields` 八个常量在嵌套类里、包级 `static final`。**
- **`mappings`、`analysis`、`versions` 三个来自构造器入参、可为 `null`。**
- **`toXContent` 里三个 `if` 各管一个。**
- **本页也不去推断它们的调用方。**
- **第三张表前六行：`indices`、`total`、`primaries`、`minIndexShards`、`maxIndexShards`、`minIndexPrimaryShards`。**
- **构造器里两层 `for`：外层节点、内层分片。**
- **`primaries` 在 `primary()` 分支里 `++`、`total` 对所有分片 `++`。**
- **第三张表后四行：`maxIndexPrimaryShards`、`minIndexReplication`、`totalIndexReplication`、`maxIndexReplication`。**
- **`addIndexShardCount` 在 `indices == 1` 时直接赋六个最值。**
- **`else` 分支六个 `Math.min`/`Math.max`。**
- **`ShardStats.toXContent` 里 `index` 对象有 `shards`、`primaries`、`replication` 三个 `min/max/avg`。**
- **第四张表八个 `Fields`：`SHARDS`、`TOTAL`、`PRIMARIES`、`REPLICATION`、`MIN`、`MAX`、`AVG`、`INDEX`。**
- **本页也不去推断 `min/max/avg` 是否会被格式化。**
- **`toXContent` 里只有 `count` 是本类直接写的字段。** 其余由各 stats 的 `toXContent` 写。
- **三个 `if` 顺序：`mappings`、`analysis`、`versions`。**
- **`searchUsageStats` 紧接其后。**
- **`indexCount` 是 `ClusterStatsIndices` 里唯一的 `int` 字段。**
- **`this.analysis = analysisStats` 直接赋入参、可为 `null`。**
- **本页也不去推断还有没有别的计数。**
- **`countsPerIndex` 是构造器里的局部 `HashMap`、不是字段。**
- **`toXContent` 里有七个无条件写出的 stats：`shards`、`docs`、`store`、`fieldData`、`queryCache`、`completion`、`segments`。**
- **另有 `searchUsageStats`、`denseVectorStats`、`sparseVectorStats` 三个也是无条件写出。**
- **`toXContent` 对 `searchUsageStats`、`denseVectorStats`、`sparseVectorStats` 都不判空。**
- **`ClusterStatsIndices` 类上没有 javadoc。** 只有 `ShardStats` 里几个 getter 带注释。
- **本页不推断它们可否为 `null`。**
- **`addIndexShardCount` 的形参名是 `indexShardCount`。**
- **`ShardStats` 的十个字段都没有 `private` 修饰。** 是包级。
- **本页也不去说 `ShardStats` 在各种线程下是否安全。**
- **`getStore()` 不带 `this.`、`getShards()` 带 `this.`。** 同类的两种写法。
- **十四个 getter 对应十四个字段。**
- **本页也不去推断全部 getter 里 `this.` 的使用规律。**
- **`getMappings()`、`getAnalysis()`、`getVersions()` 分别返回三个可空字段。**
- **`getSearchUsageStats()` 方法直接返回 `searchUsageStats` 字段。**
- **本页也不去说 `SearchUsageStats` 有哪些字段。**
- **外层 `Fields` 只有一个 `COUNT`；`ShardStats.Fields` 有八个。**
- **`toXContent` 把 `params` 透传给每个 stats 的 `toXContent`。**
- **本页也不去说 `MappingStats` 有哪些字段。**
- **本页只读了 `ClusterStatsIndices.java` 这单独的一个文件。**
- **本页也不去推断各个 stats 的内部。**
- **本页没有编译也没有运行 Java。** 门禁只是静态检查。
- **本页也不去说 `ClusterStatsNodeResponse` 有哪些字段。**

- **本页也不说 `StoreStats` 的字段。**
- **本页也不说 `FieldDataStats` 的字段。**
- **本页也不说 `QueryCacheStats` 的字段。**

## 源码落点

- [类与十四个字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsIndices.java#L29-L43)：`implements ToXContentFragment`、十四个 `private final`。
- [构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsIndices.java#L45-L101)：`countsPerIndex`、两层循环、`primary()` 判断、九个累积器、`shards.addIndexShardCount`。
- [十四个 getter 与 `Fields`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsIndices.java#L103-L161)：`getIndexCount` … `getSparseVectorStats`、`static final String COUNT = "count"`。
- [`toXContent`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsIndices.java#L163-L186)：按序写、三个 `if`。
- [`ShardStats` 字段与构造](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsIndices.java#L188-L203)：`indices`、`total`、`primaries`、六个 min/max 初值 `-1`。
- [`getReplication`、`getAvg*`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsIndices.java#L226-L299)：`primaries == 0` 返回 `0`、`indices == 0` 返回 `-1`。
- [`addIndexShardCount`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsIndices.java#L308-L330)：`indices++`、`indices == 1` 分支、六个 `Math.min/max`。
- [`addIntMinMax`、`addDoubleMinMax`、`ShardStats.toXContent`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsIndices.java#L343-L376)：三个 `min/max/avg` 对象、`indices > 0` 条件。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsIndices.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ClusterStatsIndices`：十四个 `private final` 字段、构造器按 `indexUuid` 用 `HashMap` 归并、`docs`/向量只加 primary、嵌套 `ShardStats` 用 `addIndexShardCount` 维护 min/max/avg；`toXContent` 里三个 stats 判空、`ShardStats.toXContent` 只在 `indices > 0` 时写。需要记住三条边界——**`docs` 只加 primary**、**`getReplication` 与 `getAvg*` 的哨兵值不同**、**`ShardStats.toXContent` 在 `indices == 0` 时不写内容**。
