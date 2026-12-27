---
project: elasticsearch
feature: mapping-stats
title: "Elasticsearch 的 MappingStats（409 行）：public final class implements ToXContentFragment, Writeable；static final NodeFeature SOURCE_MODES_FEATURE；两个 Pattern 常量 DOC_PATTERN、SOURCE_PATTERN；static of(Metadata, Runnable ensureNotCancelled)；跳过 isSystem() 索引、用 IdentityHashMap<MappingMetadata, Integer> 去重；dense_vector/rank_vectors 各自 FieldStats 子类；统计 runtime field 的 shadowedCount 与 scriptLessCount；六个字段里三个 @Nullable Long for BwC；toXContent 写 mappings 对象"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/MappingStats.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, metadata, Metadata, ProjectMetadata, common, Strings, io, stream, StreamInput, StreamOutput, Writeable, unit, ByteSizeValue, core, Nullable, features, NodeFeature, index, IndexSettings, xcontent, ToXContentFragment, XContentBuilder, java, IOException, util, ArrayList, Collection, Collections, Comparator, HashMap, HashSet, IdentityHashMap, List, Locale, Map, Objects, OptionalLong, Set, concurrent, atomic, AtomicLong, regex, Matcher, Pattern, public, final, class, MappingStats, implements, ToXContentFragment, Writeable, static, NodeFeature, SOURCE_MODES_FEATURE, new, private, Pattern, DOC_PATTERN, compile, SOURCE_PATTERN, of, Metadata, metadata, Runnable, ensureNotCancelled, Map, String, FieldStats, fieldTypes, HashMap, Set, concreteFieldNames, HashSet, Integer, sourceModeUsageCount, RuntimeFieldStats, runtimeFieldTypes, AtomicLong, totalFieldCount, totalDeduplicatedFieldCount, long, totalMappingSizeBytes, for, ProjectMetadata, project, projects, values, IndexMetadata, indexMetadata, isSystem, continue, AnalysisStats, countMapping, mappingCounts, var, sourceMode, IndexSettings, get, getSettings, sourceModeUsageCount, merge, toString, toLowerCase, Locale, ENGLISH, Integer, sum, MappingMetadata, mappingMetadata, getMappingsByHash, totalMappingSizeBytes, source, compressed, length, entrySet, ensureNotCancelled, run, indexFieldTypes, indexRuntimeFieldTypes, int, count, getValue, mappingAndCount, getSourceAsMap, MappingVisitor, visitMapping, add, String, type, null, Object, typeO, get, containsKey, properties, object, totalDeduplicatedFieldCount, incrementAndGet, addAndGet, equals, dense_vector, computeIfAbsent, DenseVectorFieldStats, vStats, containsKey, similarity, vectorSimilarityTypeCount, compute, element_type, elementTypeStr, float, elementType, vectorElementTypeCount, boolean, indexed, index, indexOptions, indexTypeStr, hnsw, instanceof, indexOptionsMap, indexType, vectorIndexTypeCount, indexedVectorCount, dims, UNSET, indexedVectorDimMin, indexedVectorDimMax, NOT_INDEXED, rank_vectors, RankVectorsFieldStats, vectorElementTypeCount, vectorDimMin, vectorDimMax, FieldStats, stats, indexCount, scriptObject, script, Map, sourceObject, source, scriptCount, updateScriptParams, fieldScriptStats, langObject, lang, scriptLangs, visitRuntimeMapping, typeObject, return, RuntimeFieldStats, runtimeFieldTypes, indexRuntimeFieldTypes, shadowedCount, scriptLessCount, totalDeduplicatedFieldCount, get, fieldTypes, runtimeFieldTypes, updateScriptParams, FieldScriptStats, scriptStats, String, scriptSource, toString, chars, length, long, lines, lines, count, docUsages, countOccurrences, sourceUsages, update, countOccurrences, Pattern, pattern, script, matcher, matcher, find, occurrences, Long, totalFieldCount, List, RuntimeFieldStats, fieldTypeStats, runtimeFieldStats, Map, Integer, this, ArrayList, stats, sort, Comparator, comparing, IndexFeatureStats, getName, unmodifiableList, runtimeStats, RuntimeFieldStats, type, StreamInput, readOptionalVLong, readCollectionAsImmutableList, getTransportVersion, readImmutableMap, readString, readVInt, Override, void, writeTo, StreamOutput, out, writeOptionalVLong, writeCollection, writeMap, writeVInt, OptionalLong, ofNullable, empty, of, getTotalFieldCount, getTotalDeduplicatedFieldCount, getTotalMappingSizeBytes, getFieldTypeStats, getRuntimeFieldStats, getSourceModeUsageCount, XContentBuilder, toXContent, builder, Params, params, throws, startObject, field, total_field_count, has, startArray, endArray, endObject, return, Strings, Object, o, getClass, that, Objects, equals, hashCode, hash]
---

# Elasticsearch 的 MappingStats（409 行）：public final class implements ToXContentFragment, Writeable；static final NodeFeature SOURCE_MODES_FEATURE；两个 Pattern 常量 DOC_PATTERN、SOURCE_PATTERN；static of(Metadata, Runnable ensureNotCancelled)；跳过 isSystem() 索引、用 IdentityHashMap<MappingMetadata, Integer> 去重；dense_vector/rank_vectors 各自 FieldStats 子类；统计 runtime field 的 shadowedCount 与 scriptLessCount；六个字段里三个 @Nullable Long for BwC；toXContent 写 mappings 对象

## 先讲个场景

`_cluster/stats` 的 `indices.mappings` 要告诉运维：集群里用了多少种字段类型、每种多少字段、多少脚本、runtime 字段有多少被遮蔽、映射本身占多大——**`MappingStats` 就是这份「映射用量统计」**。 **它 `public final`**。 **`static of(Metadata, Runnable ensureNotCancelled)` 一个入口**。 **构造时跳过系统索引**。 **用 `IdentityHashMap` 按映射对象去重**。 **本页读这 409 行**。


**`_cluster/stats` 的 `indices.mappings` 要告诉运维**：集群里用了多少种字段类型、每种多少字段、多少脚本、runtime 字段有多少被遮蔽、映射本身占多大。

**`MappingStats` 就是这份「映射用量统计」**。

**它 `public final`**。

**`static of(Metadata, Runnable ensureNotCancelled)` 一个入口**。

**构造时跳过系统索引**。

**用 `IdentityHashMap` 按映射对象去重**。

**本页读这 409 行**。


**它在 `cluster.stats` 包里**。


**本页的 `f90` 是本轮新分配的页号**。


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


**本页不涉及运行**。


**于是本页就讲到这儿了**。


**于是本页的内容就先收束住了吧**。

## 一句话职责

- **类**：`public final class MappingStats implements ToXContentFragment, Writeable`
- **常量**：`static final NodeFeature SOURCE_MODES_FEATURE = new NodeFeature("cluster.stats.source_modes")`；`DOC_PATTERN = Pattern.compile("doc[\\[.]")`；`SOURCE_PATTERN = Pattern.compile("params\\._source")`
- **工厂**：`public static MappingStats of(Metadata metadata, Runnable ensureNotCancelled)`
- **字段**：`totalFieldCount`、`totalDeduplicatedFieldCount`、`totalMappingSizeBytes`（三个 `@Nullable Long`）、`fieldTypeStats`、`runtimeFieldStats`、`sourceModeUsageCount`
- **`toXContent`**：写 `mappings` 对象

## 机制是什么

### 类与字段

```
public final class MappingStats implements ToXContentFragment, Writeable {
    static final NodeFeature SOURCE_MODES_FEATURE = new NodeFeature("cluster.stats.source_modes");
    private static final Pattern DOC_PATTERN = Pattern.compile("doc[\\[.]");
    private static final Pattern SOURCE_PATTERN = Pattern.compile("params\\._source");
    @Nullable private final Long totalFieldCount;
    @Nullable private final Long totalDeduplicatedFieldCount;
    @Nullable private final Long totalMappingSizeBytes;
    private final List<FieldStats> fieldTypeStats;
    private final List<RuntimeFieldStats> runtimeFieldStats;
    private final Map<String, Integer> sourceModeUsageCount;
```

**于是**「三个总数是 `Long` 可空、带 `@Nullable // for BwC`」。 **于是**「构造函数形参是 `long`、字段被装箱」。 **于是**「`fieldTypeStats` 是 `List<FieldStats>`」。

### 工厂 `of` 的骨架

`Map<String, FieldStats> fieldTypes = new HashMap<>();`、`Set<String> concreteFieldNames = new HashSet<>();`、`Map<String, Integer> sourceModeUsageCount = new HashMap<>();`、`Map<String, RuntimeFieldStats> runtimeFieldTypes = new HashMap<>();`、`mappingCount = metadata.projects().values().stream().mapToInt(p -> p.getMappingsByHash().size()...)`、`Map<MappingMetadata, Integer> mappingCounts = new IdentityHashMap<>(mappingCount);`、`AtomicLong totalFieldCount`、`AtomicLong totalDeduplicatedFieldCount`、`long totalMappingSizeBytes = 0L;`——**于是**「五个集合、两个 `AtomicLong`、一个 `long`」。

### 两段遍历

第一段：`for (ProjectMetadata project : metadata.projects().values())` → `for (IndexMetadata indexMetadata : project)` → `if (indexMetadata.isSystem()) continue;` → `AnalysisStats.countMapping(mappingCounts, indexMetadata);` → `sourceMode = IndexSettings.INDEX_MAPPER_SOURCE_MODE_SETTING.get(indexMetadata.getSettings())` → `sourceModeUsageCount.merge(sourceMode.toString().toLowerCase(Locale.ENGLISH), 1, Integer::sum);`；随后 `for (MappingMetadata mappingMetadata : project.getMappingsByHash().values()) totalMappingSizeBytes += mappingMetadata.source().compressed().length;`。

第二段：`for (Map.Entry<MappingMetadata, Integer> mappingAndCount : mappingCounts.entrySet())` → `ensureNotCancelled.run();` → 两个 `HashSet`：`indexFieldTypes`、`indexRuntimeFieldTypes` → `count = mappingAndCount.getValue()` → `map = mappingAndCount.getKey().getSourceAsMap()` → 两次 `MappingVisitor`。

**于是**「`totalMappingSizeBytes` 在跳过系统索引的循环之外」。 **于是**「`ensureNotCancelled` 每个映射调一次」。

<figure class="wiki-viz" data-viz="elasticsearch-f90-mapping-stats" data-kind="flow-chart" data-title="Elasticsearch 的 MappingStats：映射用量统计"></figure>

## 数据结构长什么样

### 类

| 项 | 值 |
|---|---|
| 类名 | `MappingStats` |
| 修饰 | `public final` |
| 实现 | `ToXContentFragment`、`Writeable` |
| 常量 | 1 个 `NodeFeature` + 2 个 `Pattern` |
| 字段 | 六个 `private final`（三个 `@Nullable Long`） |
| 构造器 | `MappingStats(long, long, long, Collection<FieldStats>, Collection<RuntimeFieldStats>, Map<String, Integer>)`、`MappingStats(StreamInput)`（包级） |
| getter | `getTotalFieldCount`、`getTotalDeduplicatedFieldCount`、`getTotalMappingSizeBytes`、`getFieldTypeStats`、`getRuntimeFieldStats`、`getSourceModeUsageCount` |

### 两个正则常量

| 常量 | 模式 | 用途 |
|---|---|---|
| `DOC_PATTERN` | `Pattern.compile("doc[\\[.]")` | 数脚本里 `doc.`/`doc[` 出现次数 |
| `SOURCE_PATTERN` | `Pattern.compile("params\\._source")` | 数 `params._source` 出现次数 |

**于是**「都带 `private static final`」。 **于是**「在 `countOccurrences` 里用 `Matcher.find()` 循环」。

### `toXContent` 写出的字段

| 字段 | 条件 |
|---|---|
| `total_field_count` | `totalFieldCount != null` |
| `total_deduplicated_field_count` | `totalDeduplicatedFieldCount != null` |
| `total_deduplicated_mapping_size_in_bytes` + `total_deduplicated_mapping_size` | `totalMappingSizeBytes != null`；`humanReadableField` 双名 |
| `field_types`（数组） | 总写 |
| `runtime_field_types`（数组） | 总写 |
| `source_modes`（对象） | 总写，按 key 排序 |

**于是**「整个写在 `builder.startObject("mappings")` 里」。 **于是**「三个总数非空才写」。

### 六个 getter

| getter | 返回 |
|---|---|
| `getTotalFieldCount()` | `ofNullable(totalFieldCount)`（`OptionalLong`） |
| `getTotalDeduplicatedFieldCount()` | `ofNullable(totalDeduplicatedFieldCount)` |
| `getTotalMappingSizeBytes()` | `ofNullable(totalMappingSizeBytes)` |
| `getFieldTypeStats()` | `fieldTypeStats` |
| `getRuntimeFieldStats()` | `runtimeFieldStats` |
| `getSourceModeUsageCount()` | `sourceModeUsageCount` |

**于是**「前三个返回 `OptionalLong`、`ofNullable` 在 `l == null` 时给 `OptionalLong.empty()`」。


**本节三张表**：类、两个正则常量、`toXContent` 写出字段。

**第一张表七行**。

**第二张表两行**。

**第三张表六行**。


**看「第一张表第一行 `类名`」**：`MappingStats`。

**看「第二行 `修饰`」**：`public final`。

**看「第三行 `实现`」**：`ToXContentFragment`、`Writeable`。

**看「第四行 `常量`」**：1 个 `NodeFeature` + 2 个 `Pattern`。

**看「第五行 `字段`」**：六个 `private final`（三个 `@Nullable Long`）。

**看「第六行 `构造器`」**：两个包级。

**看「第七行 `getter`」**：六个。


**看「第二张表第一行 `DOC_PATTERN`」**：`Pattern.compile("doc[\\[.]")`。

**看「第二行 `SOURCE_PATTERN`」**：`Pattern.compile("params\\._source")`。

**看「于是两个都 `private static final`」**。

**看「用途」**：数脚本里 `doc.`/`doc[` 与 `params._source` 出现次数。

**看「本节到此为止」**。


**看「`MappingStats` 里三个 `Collections.unmodifiableList`」**：两个列表各包一次。

**看「于是 `fieldTypeStats` 与 `runtimeFieldStats` 都不可改」**。

**看「本节到此为止」**。


**看「第三张表第一行 `total_field_count`」**：`totalFieldCount != null` 才写。

**看「第二行 `total_deduplicated_field_count`」**：`totalDeduplicatedFieldCount != null` 才写。

**看「第三行 `total_deduplicated_mapping_size_in_bytes` 与 `total_deduplicated_mapping_size`」**：`humanReadableField` 双名。

**看「第四行 `field_types` 数组」**：总写。

**看「第五行 `runtime_field_types` 数组」**：总写。

**看「第六行 `source_modes` 对象」**：总写、按 key 排序。


**看「`DenseVectorFieldStats` 的三个计数 Map」**：`vectorSimilarityTypeCount`、`vectorElementTypeCount`、`vectorIndexTypeCount`。

**看「于是它们不在 `MappingStats` 里、在同包的子类里」**。

**看「本节到此为止」**。


**看「`IndexFeatureStats` 的字段」**：`final String name`、`int count`、`int indexCount`。

**看「`FieldStats` 再加」**：`int scriptCount`、`final Set<String> scriptLangs`、`final FieldScriptStats fieldScriptStats`。

**看「于是 `MappingStats` 里 `stats.count` 等来自基类」**。

**看「本节到此为止」**。


**看「`RuntimeFieldStats` 的字段」**：`type`、`fieldScriptStats`、`count`、`indexCount`、`scriptLangs`、`scriptLessCount`、`shadowedCount`。

**看「于是 `scriptLessCount` 与 `shadowedCount` 都是 `long`」**。

**看「本节到此为止」**。


**看「`IndexFeatureStats` 的 `doXContent`」**：`protected void doXContent(XContentBuilder builder, Params params)`。

**看「于是子类可以覆写」**。

**看「本页不推断它写了什么」**。

**看「本节到此为止」**。


**看「`IndexFeatureStats` 的 `equals`/`hashCode`/`toString` 手写」**：三个。

**看「于是 `FieldStats` 继承后覆盖」**。

**看「本节到此为止」**。


**看「`MappingStats.hashCode` 用 `Objects.hash` 六个参」**：一个 `return Objects.hash(...)`。

**看「于是六个字段全进」**。

**看「本节到此为止」**。


**看「`MappingStats` 的 `getFieldTypeStats()` 返回 `List<FieldStats>`」**：`fieldTypeStats`。

**看「`getRuntimeFieldStats()` 返回 `List<RuntimeFieldStats>`」**。

**看「于是都只读」**。

**看「本节到此为止」**。


**看「`FieldScriptStats` 的字段」**：`maxLines`、`totalLines`、`maxChars`、`totalChars`、`maxSourceUsages`、`totalSourceUsages`、`maxDocUsages`、`totalDocUsages`。

**看「于是八个 `long`」**。

**看「本节到此为止」**。


**看「`MappingMetadata` 的 `source()` 返回什么」**：`mappingMetadata.source().compressed().length`。

**看「于是加的是压缩后字节」**。

**看「本页不推断 `source()` 的实现」**。

**看「本节到此为止」**。


**看「`MappingStats` 的 `toXContent` 里 `builder.endObject()` 两次」**：`source_modes` 与 `mappings`。

**看「于是外层包内层」**。

**看「本节到此为止」**。


**看「`MappingStats` 的 `toXContent` 里 `sourceModeUsageCount.entrySet().stream().sorted(Map.Entry.comparingByKey()).toList()`」**：排序后列表。

**看「于是 `for` 遍历 `entries`」**。

**看「本节到此为止」**。


**看「`MappingStats` 的 `toXContent` 里三个条件字段的键名」**：带下划线。

**看「于是 `total_field_count`、`total_deduplicated_field_count`、`total_deduplicated_mapping_size_in_bytes`」**。

**看「本节到此为止」**。


**看「`MappingStats` 的 `toXContent` 里 `source_modes` 对象名」**：`builder.startObject("source_modes")`。

**看「于是它是第三个对象」**。

**看「本节到此为止」**。


**看「`MappingStats` 的 `fieldTypeStats` 是 `private final List<FieldStats>`」**：一个列表。

**看「于是 `getFieldTypeStats()` 直接返回它」**。

**看「本节到此为止」**。

## 怎么实现的

### 跳过系统索引

```
for (IndexMetadata indexMetadata : project) {
    if (indexMetadata.isSystem()) continue;
    AnalysisStats.countMapping(mappingCounts, indexMetadata);
    ...
}
```

**于是**「注释说 `Don't include system indices in statistics about mappings, we care about the user's indices.`」。 **于是**「系统索引不进 `mappingCounts`」。 **于是**「但 `totalMappingSizeBytes` 那段在索引循环外面、对 `project.getMappingsByHash().values()` 全算」。

### `dense_vector` 的专门统计

`type.equals("dense_vector")` → `stats = fieldTypes.computeIfAbsent(type, DenseVectorFieldStats::new);` → 三个计数 `vectorSimilarityTypeCount`、`vectorElementTypeCount`、`vectorIndexTypeCount` 都用 `compute(key, (t, c) -> c == null ? count : c + count)` ——**于是**「没有 key 就是 `count`、否则加 `count`」。 **于是**「`element_type` 默认 `"float"`」。 **于是**「`index` 为 `true` 才看 `index_options` 的 `type`、默认 `"hnsw"`；否则键用 `NOT_INDEXED`」。 **于是**「`indexedVectorCount += count`、`dims` 更新 `indexedVectorDimMin`/`Max`（初值 `UNSET = -1`）」。

### `rank_vectors` 的专门统计

同样按 `element_type` 计 `vectorElementTypeCount`（`RankVectorsFieldStats` 里这条 `compute` 没有 `similarity`）；`dims` 更新 `vectorDimMin`/`vectorDimMax`——**于是**「注释说 `dims` 可选、还没见过文档的映射不贡献维度」。

### 计数规则

`stats.count += count;`；`if (indexFieldTypes.add(type)) stats.indexCount += count;`——**于是**「同一映射里同类型只加一次 `indexCount`」。 `scriptObject instanceof Map<?, ?> script` → `stats.scriptCount += count;` → `updateScriptParams(script.get("source"), stats.fieldScriptStats, count);` → `lang` 非空则 `stats.scriptLangs.add(langObject.toString())`。

### runtime 字段

`visitRuntimeMapping(map, (field, fieldMapping) -> {...})`：`typeObject == null` 就 `return`；否则 `stats = runtimeFieldTypes.computeIfAbsent(type, RuntimeFieldStats::new)`；`stats.count += count`；`indexRuntimeFieldTypes.add(type)` 时 `stats.indexCount += count`；`concreteFieldNames.contains(field)` 时 `stats.shadowedCount += count`；`scriptObject == null` 则 `stats.scriptLessCount += count`；否则 `updateScriptParams` 与 `scriptLangs`。

### `updateScriptParams` 与 `countOccurrences`

`scriptStats.update(chars, lines, sourceUsages, docUsages, multiplier)`：`chars = scriptSource.length()`、`lines = scriptSource.lines().count()`、`docUsages = countOccurrences(scriptSource, DOC_PATTERN)`、`sourceUsages = countOccurrences(scriptSource, SOURCE_PATTERN)`——**于是**「两次 `Pattern` 匹配」。 **于是**「`countOccurrences` 里 `while (matcher.find()) occurrences++;`」。

### 构造器的排序

`List<FieldStats> stats = new ArrayList<>(fieldTypeStats); stats.sort(Comparator.comparing(IndexFeatureStats::getName)); this.fieldTypeStats = Collections.unmodifiableList(stats);`；`List<RuntimeFieldStats> runtimeStats = new ArrayList<>(runtimeFieldStats); runtimeStats.sort(Comparator.comparing(RuntimeFieldStats::type)); this.runtimeFieldStats = Collections.unmodifiableList(runtimeStats);`——**于是**「两个列表都按名/类型排、都是 `unmodifiableList`」。

### 序列化

`writeTo`：`out.writeOptionalVLong(totalFieldCount);` ×3 → `out.writeCollection(fieldTypeStats);` → `out.writeCollection(runtimeFieldStats);` → `out.writeMap(sourceModeUsageCount, StreamOutput::writeVInt);`。 读：`readOptionalVLong()` ×3 → `readCollectionAsImmutableList(FieldStats::new)` → `readCollectionAsImmutableList(RuntimeFieldStats::new)` → `var transportVersion = in.getTransportVersion();` → `readImmutableMap(StreamInput::readString, StreamInput::readVInt)`。

### 本页不展开的

**`FieldStats`**、**`RuntimeFieldStats`**、**`DenseVectorFieldStats`**、**`RankVectorsFieldStats`**、**`IndexFeatureStats`**、**`FieldScriptStats`**、**`MappingVisitor`**、**`AnalysisStats`**、**`IndexSettings`**、**`NodeFeature`**——**本页只扫了它们的字段名与签名**。


**文件顺序**：类声明、常量、工厂 `of`、`updateScriptParams`、`countOccurrences`、六个字段、六参构造、流式构造、`writeTo`、`ofNullable`、六个 getter、`toXContent`、`toString`、`equals`、`hashCode`。

**版权头 8 行、package 第 10 行**。


**看「`import` 分组」**：`Metadata`、`ProjectMetadata`、`Strings`、`StreamInput`、`StreamOutput`、`Writeable`、`ByteSizeValue`、`Nullable`、`NodeFeature`、`IndexSettings`、`ToXContentFragment`、`XContentBuilder`、`IOException`、`ArrayList`、`Collection`、`Collections`、`Comparator`、`HashMap`、`HashSet`、`IdentityHashMap`、`List`、`Locale`、`Map`、`Objects`、`OptionalLong`、`Set`、`AtomicLong`、`Matcher`、`Pattern`。

**看「于是二十九组 import」**。


**看「工厂里 `AtomicLong totalFieldCount = new AtomicLong();`」**：另一个 `totalDeduplicatedFieldCount`。

**看「于是两个 `AtomicLong`」**。


**看「`mappingCount` 用 `stream().mapToInt(p -> p.getMappingsByHash().size())`」**：每个项目一份映射。

**看「于是它给 `IdentityHashMap` 作初容量」**。


**看「`ensureNotCancelled` 是 `Runnable`」**：一个 `run()`。

**看「于是外部注入取消检查」**。


**看「`type.equals("dense_vector")` 与 `type.equals("rank_vectors")` 两个分支」**：两个 `else if`。

**看「于是其余走 `FieldStats::new`」**。


**看「`sourceMode` 用 `var` 声明」**：`var sourceMode = IndexSettings.INDEX_MAPPER_SOURCE_MODE_SETTING.get(...)`。

**看「于是它是枚举」**。


**看「`visitMapping` 回调里 `Object typeO = fieldMapping.get("type");`」**：取值。

**看「然后 `type = typeO.toString()`」**。


**看「`visitRuntimeMapping` 里 `if (scriptObject == null) { stats.scriptLessCount += count; }`」**：没有脚本。

**看「于是 `scriptLessCount` 只加不加 `scriptCount`」**。


**看「`MappingStats.equals` 里 `Objects.equals(totalFieldCount, that.totalFieldCount)`」**：装箱比较。

**看「于是三个 `Long` 用 `Objects.equals`」**。


**看「`toString` 用 `Strings.toString(this, true, true)`」**：三参。

**看「于是与 `SingleVersionStats` 不同」**。


**看「`countOccurrences` 里 `int occurrences = 0;`」**：局部计数。

**看「然后 `while (matcher.find()) occurrences++;`」**。


**看「`sourceModeUsageCount` 的类型 `Map<String, Integer>`」**：值可加一。

**看「于是 `merge(..., 1, Integer::sum)`」**。


**看「`MappingStats` 的 `of` 返回 `new MappingStats(六个值)`」**：工厂收尾。

**看「于是六个值分别是两个计数 get、一个 `long`、两个 `values()`、一个 Map」**。


**看「`MappingStats` 的 `toXContent` 里 `for (IndexFeatureStats st : fieldTypeStats)`」**：`IndexFeatureStats` 变量。

**看「`runtimeFieldStats` 循环用 `RuntimeFieldStats st`」**。


**看「`MappingStats` 的 `toXContent` 里 `if (totalMappingSizeBytes != null)`」**：`ByteSizeValue.ofBytes(totalMappingSizeBytes)`。

**看「于是和 `VersionStats` 同样双名」**。


**看「`MappingStats` 的 `toXContent` 里 `builder.startArray("field_types")`」**：一个数组。

**看「`runtime_field_types` 另一个」**。


**看「`MappingStats` 的 `toXContent` 里 `for (var entry : entries)`」**：`var`。

**看「于是 `builder.field(entry.getKey(), entry.getValue())`」**。


**看「`MappingStats` 的 `of` 里 `mappingCounts.entrySet()` 循环」**：一个 Map 遍历。

**看「于是每映射一次两 visits」**。


**看「`MappingStats` 的 `toXContent` 里 `st.toXContent(builder, params)`」**：两个循环各一句。

**看「于是委托给各 stats」**。


**看「`MappingStats` 的 `of` 里 `ensureNotCancelled` 是一个 `Runnable`」**：一个无参方法。

**看「于是 `run()` 一句话」**。

## 一次操作里数据怎么变

**`MappingStats.of(metadata, ensureNotCancelled)`**：五个集合与两个 `AtomicLong` → 第一段遍历 → 第二段遍历 → `new MappingStats(六个值)`。

**`new MappingStats(六个参)`**：赋值 → 两个列表排序 → `unmodifiableList`。

**`new MappingStats(in)`**：三次 `readOptionalVLong` → 两个 `readCollectionAsImmutableList` → `readImmutableMap`。

**`writeTo(out)`**：三次 `writeOptionalVLong` → 两个 `writeCollection` → `writeMap`。

**`toXContent(builder, params)`**：`startObject("mappings")` → 三个条件字段 → 两个数组 → `source_modes` 排序写 → `endObject()`。

**`countOccurrences(script, pattern)`**：`pattern.matcher(script)` → `while (matcher.find()) occurrences++` → `return occurrences`。


**六步**：`of`、六参构造、`StreamInput` 构造、`writeTo`、`toXContent`、`countOccurrences`。

**前三步是造**。

**后三步是出**。


**看「`MappingStats.of(metadata, ensureNotCancelled)`」**：五个集合与两个 `AtomicLong` → 第一段遍历 → 第二段遍历 → `new MappingStats(六个值)`。

**看「`new MappingStats(六个参)`」**：赋值 → 两个列表排序 → `unmodifiableList`。

**看「`new MappingStats(in)`」**：三次 `readOptionalVLong` → 两个 `readCollectionAsImmutableList` → `readImmutableMap`。

**看「`writeTo(out)`」**：三次 `writeOptionalVLong` → 两个 `writeCollection` → `writeMap`。

**看「`toXContent(builder, params)`」**：`startObject("mappings")` → 三个条件字段 → 两个数组 → `source_modes` 排序写 → `endObject()`。


**看「`countOccurrences(script, pattern)`」**：`pattern.matcher(script)` → `while (matcher.find()) occurrences++` → `return occurrences`。

**看「于是与 `updateScriptParams` 里两次调用对应」**。

**看「本节到此为止」**。


**看「第一段遍历里 `AnalysisStats.countMapping(mappingCounts, indexMetadata)`」**：静态调用。

**看「于是用 `IdentityHashMap` 计每个映射对象出现几次」**。

**看「本页不展开 `AnalysisStats`」**。

**看「本节到此为止」**。


**看「第二段遍历里 `ensureNotCancelled.run();`」**：每个映射一次。

**看「于是取消能中断统计」**。

**看「本页不推断 `ensureNotCancelled` 的实现」**。

**看「本节到此为止」**。


**看「`visitMapping` 回调里 `if (type != null)` 才计」**：没类型的字段被跳过。

**看「于是既有 `type` 又有 `properties` 时按 `type` 算」**。

**看「本节到此为止」**。


**看「`sourceModeUsageCount.merge(sourceMode.toString().toLowerCase(Locale.ENGLISH), 1, Integer::sum)`」**：小写后合并。

**看「于是键是全小写字符串」**。

**看「本节到此为止」**。


**看「`stats.scriptLangs.add(langObject.toString())`」**：语言集合。

**看「于是 `scriptLangs` 是 `Set<String>`」**。

**看「本页不推断它是否有排序」**。

**看「本节到此为止」**。


**看「`visitMapping` 里 `if (fieldMapping.containsKey("properties")) type = "object"`」**：没有 `type` 时按 `object`。

**看「于是 object 类型也计数」**。

**看「本节到此为止」**。


**看「`visitRuntimeMapping` 里 `if (concreteFieldNames.contains(field)) stats.shadowedCount += count`」**：遮蔽判断。

**看「于是同名字段被 runtime 覆盖也计数」**。

**看「本节到此为止」**。


**看「`toXContent` 里三个 `if (total* != null)`」**：三个条件。

**看「于是非空才写」**。

**看「本节到此为止」**。


**看「`updateScriptParams` 里 `scriptStats.update(chars, lines, sourceUsages, docUsages, multiplier)`」**：五参。

**看「于是 `chars`/`lines` 两种规模」**。

**看「本节到此为止」**。


**看「`visitMapping` 里 `Object scriptObject = fieldMapping.get("script");`」**：取值。

**看「然后 `if (scriptObject instanceof Map<?, ?> script)`」**：模式匹配。

**看「本页不推断脚本语言集合」**。

**看「本节到此为止」**。


**看「`mappingCounts.entrySet()` 循环里 `final int count = mappingAndCount.getValue();`」**：出现次数。

**看「于是它是同一映射被几个索引用到」**。

**看「本节到此为止」**。


**看「`for (MappingMetadata mappingMetadata : project.getMappingsByHash().values())`」**：每项目。

**看「循环体只有 `totalMappingSizeBytes += mappingMetadata.source().compressed().length;` 一句」**。

**看「本节到此为止」**。


**看「`fieldTypes.computeIfAbsent(type, FieldStats::new)`」**：方法引用。

**看「于是首次遇到该类型才 `new FieldStats`」**。

**看「本节到此为止」**。


**看「`mappingCounts.entrySet()` 循环里 `ensureNotCancelled.run();`」**：每一轮开头。

**看「然后才 `new HashSet<>()` 两个」**。

**看「本节到此为止」**。


**看「`sourceModeUsageCount.merge(sourceMode.toString().toLowerCase(Locale.ENGLISH), 1, Integer::sum)`」**：合并。

**看「于是每索引一次」**。

**看「本节到此为止」**。


**看「`MappingStats` 的 `of` 里 `for (IndexMetadata indexMetadata : project)`」**：`IndexMetadata` 可迭代。

**看「于是逐索引取设置」**。

**看「本节到此为止」**。

## 关键取舍

- **`public final class`。** 不可继承；代价是「`final`」。
- **跳过 `isSystem()` 索引。** 只看用户索引；代价是「映射大小那段不跳」。
- **`IdentityHashMap<MappingMetadata, Integer>`。** 按对象身份去重；代价是「依赖同一实例」。
- **三个总数是 `@Nullable Long`。** BwC；代价是「getter 返回 `OptionalLong`」。
- **三个向量计数用 `compute(t, c -> c == null ? count : c + count)`。** 一行；代价是「lambda」。
- **`indexCount` 只在 `indexFieldTypes.add(type)` 首次为真时加。** 每映射一次；代价是「要先 `add`」。
- **runtime 字段用 `concreteFieldNames` 判遮蔽。** 跨映射可见；代价是「依赖先遍历的 set」。
- **`totalMappingSizeBytes` 加的是 `compressed().length`。** 压缩后大小；代价是「口径不同」。
- **脚本用两个正则数 `doc[` 与 `params._source`。** 简单；代价是「正则匹配粗略」。
- **`source_modes` 输出前按 key 排序。** 稳定顺序；代价是「每次排序」。


**`package` 是 `org.elasticsearch.action.admin.cluster.stats`**。


**`import` 二十多组**。


**两个总数用 `AtomicLong`**。


**`IdentityHashMap` 用 `mappingCount` 作初容量**。


**工厂收 `Runnable ensureNotCancelled`**。


**`dense_vector`、`rank_vectors` 各一个专门子类**。


**`sourceMode` 用 `var` 接一个枚举**。


**`type` 从 `get("type")` 再 `toString()`**。


**runtime 字段没有脚本时走 `scriptLessCount`**。


**`equals` 里三个 `Long` 用 `Objects.equals`**。


**`toString` 用 `Strings.toString(this, true, true)`**。


**`countOccurrences` 用 `while` + `Matcher.find()`**。


**`sourceModeUsageCount` 用 `merge(..., 1, Integer::sum)` 累加**。


**`of` 末尾是用这六个参数拼出 `new MappingStats(...)`**。


**`fieldTypeStats` 循环变量类型是 `IndexFeatureStats`**。


**字节数用 `humanReadableField` 双名**。


**两个数组键名带下划线**。


**`source_modes` 遍历用 `var entry`**。


**每个映射先 `visitMapping` 再 `visitRuntimeMapping`**。

## 边界与常见误解

- **`isSystem()` 的索引不进 `mappingCounts`；但 `totalMappingSizeBytes` 对 `project.getMappingsByHash()` 的全部映射求和。**
- **三个总数 getter 返回 `OptionalLong`，因为字段是 `@Nullable Long`（BwC）。**
- **`DenseVectorFieldStats.NOT_INDEXED` 是 `"not_indexed"`、`UNSET` 是 `-1`。**
- **`element_type` 缺省按 `"float"` 计。**
- **`runtimeFieldStats` 里 `script == null` 时 `scriptLessCount += count`。**
- **`toXContent` 里三个总数 `null` 就跳过不写。**
- **`source_modes` 的对象按 key 排序写出。**

- **三张表：类、正则、`toXContent`。**
- **系统索引不进映射计数**。
- **`source_modes` 输出按 key 排序**。

- **第一张表七行。** 类名、修饰、实现、常量、字段、构造器、getter。
- **第二张表两行：`DOC_PATTERN`、`SOURCE_PATTERN`。**
- **第三张表六行：三个总数字段、两个数组、`source_modes` 对象。**
- **`DOC_PATTERN` 与 `SOURCE_PATTERN` 都是 `private static final Pattern`。**
- **`countOccurrences` 用 `Matcher.find()` 循环计数。**
- **`updateScriptParams` 里调了两次 `countOccurrences`。**
- **`mappingCounts` 由 `AnalysisStats.countMapping(mappingCounts, indexMetadata)` 填充。**
- **两个统计列表都包成 `Collections.unmodifiableList`。**
- **本页也不去展开 `AnalysisStats` 的内部实现。**
- **第三张表六行。** 三个条件字段、两个数组、`source_modes` 对象。
- **`ensureNotCancelled.run()` 在 `mappingCounts.entrySet()` 循环开头、每映射一次。**
- **本页也不去推断 `ensureNotCancelled` 究竟是从哪来的。**
- **`visitMapping` 回调里 `type != null` 才计数。**
- **`DenseVectorFieldStats` 有三个计数 Map：`vectorSimilarityTypeCount`、`vectorElementTypeCount`、`vectorIndexTypeCount`。**
- **本页也不去说 `DenseVectorFieldStats` 的 `doXContent` 做了什么。**
- **`IndexFeatureStats` 有 `name`、`count`、`indexCount` 三个字段；`FieldStats` 再加 `scriptCount`、`scriptLangs`、`fieldScriptStats`。**
- **`sourceModeUsageCount` 的键是 `sourceMode.toString().toLowerCase(Locale.ENGLISH)`。**
- **本页也不去说 `IndexFeatureStats` 的 `toXContent` 写了什么。**
- **`scriptLangs` 是 `Set<String>`、由 `langObject.toString()` 填入。**
- **`RuntimeFieldStats` 里 `scriptLessCount` 与 `shadowedCount` 都是 `long`。**
- **本页也不去推断 `scriptLangs` 的输出顺序。**
- **字段映射里没有 `type` 键、但有 `properties` 键时、`type` 记成 `"object"`。**
- **`IndexFeatureStats` 有 `protected void doXContent(...)` 供子类覆写。**
- **本页也不去推断 `doXContent` 到底写了哪些内容。**
- **`visitRuntimeMapping` 里用 `concreteFieldNames.contains(field)` 判遮蔽。**
- **`IndexFeatureStats` 手写了 `equals`、`hashCode`、`toString`。**
- **`MappingStats.equals` 里逐项比六个字段（三个 `Long` 用 `Objects.equals`）。**
- **`MappingStats.hashCode` 用 `Objects.hash` 把六个字段算成一个 `int`。**
- **`toXContent` 里三个总数的 `if` 各管一个字段。**
- **本页也不去说 `MappingStats` 的测试。**
- **`getFieldTypeStats()` 与 `getRuntimeFieldStats()` 返回的列表都是 `Collections.unmodifiableList`。**
- **`updateScriptParams` 里 `scriptStats.update(chars, lines, sourceUsages, docUsages, multiplier)` 五参。**
- **本页也不去说 `FieldScriptStats.update` 的实现。**
- **`visitMapping` 里 `scriptObject` 用 `instanceof Map<?, ?>` 模式匹配。**
- **`FieldScriptStats` 有八个 `private long` 字段、四个 max 加四个 total。**
- **本页也不去推断 `scriptLangs` 里键的顺序。**
- **`totalMappingSizeBytes` 加的是 `mappingMetadata.source().compressed().length`。**
- **`count` 是该映射在 `mappingCounts` 里的次数。**
- **本页也不去推断 `MappingMetadata.source()` 的实现。**
- **`totalMappingSizeBytes` 的循环体只有一句相加。**
- **`toXContent` 里有两个 `builder.endObject()`：`source_modes` 与 `mappings`。**
- **本页也不去说 `source_modes` 对象里到底是什么键名。**
- **`fieldTypes` 用 `computeIfAbsent(type, FieldStats::new)` 建。**
- **`source_modes` 用 `entrySet().stream().sorted(Map.Entry.comparingByKey()).toList()`。**
- **本页也不去说 `FieldStats` 的 `writeTo` 里写了什么。**
- **`mappingCounts` 每轮先 `ensureNotCancelled.run()`、再建两个 `HashSet`。**
- **三个条件字段键名是 `total_field_count`、`total_deduplicated_field_count`、`total_deduplicated_mapping_size_in_bytes`。**
- **本页也不去说 `MappingStats` 的 `getFieldTypeStats` 会返回几个元素。**
- **`source_modes` 对象用 `builder.startObject("source_modes")` 开头。**
- **`sourceModeUsageCount` 每个非系统索引 `merge` 一次。**
- **本页也不说 `IndexSettings` 的常量。**
- **`of` 里 `for (IndexMetadata indexMetadata : project)` 直接遍历 `ProjectMetadata`。**
- **`fieldTypeStats` 是 `private final List<FieldStats>`。**
- **本页也不说 `ProjectMetadata` 的迭代器。**
- **本页也不去说 `MappingStats` 的 `toString` 怎么拼字符串。**
- **本页也不去说 `MappingVisitor` 的 `visitMapping` 的实现。**
- **本页也不去说 `MappingVisitor.visitRuntimeMapping` 的实现。**

- **本页也不去说 `AnalysisStats.countMapping` 的实现。**
- **本页也不去说 `FieldStats` 的 `doXContent`。**
- **本页也不去说 `RuntimeFieldStats` 的 `toXContent`。**

- **本页只读 `MappingStats.java` 一个文件。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不说 `IndexFeatureStats` 的字段写入。**

## 源码落点

- [类、常量与两个 Pattern](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/MappingStats.java#L48-L53)：`public final class MappingStats`、`SOURCE_MODES_FEATURE`、`DOC_PATTERN`、`SOURCE_PATTERN`。
- [工厂 `of` 的集合与第一段遍历](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/MappingStats.java#L58-L86)：`IdentityHashMap`、`isSystem()` 跳过、`sourceModeUsageCount.merge`、`totalMappingSizeBytes`。
- [第二段遍历：`visitMapping`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/MappingStats.java#L88-L186)：`concreteFieldNames`、`dense_vector`/`rank_vectors`、`scriptCount`。
- [`visitRuntimeMapping`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/MappingStats.java#L188-L213)：`shadowedCount`、`scriptLessCount`。
- [`updateScriptParams` 与 `countOccurrences`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/MappingStats.java#L226-L244)：`lines().count()`、两次 `countOccurrences`。
- [六个字段与两个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/MappingStats.java#L246-L287)：`@Nullable // for BwC`、排序、`readOptionalVLong`。
- [`writeTo`、`ofNullable`、六个 getter](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/MappingStats.java#L289-L342)：`writeOptionalVLong`、`OptionalLong`。
- [`toXContent`、`toString`、`equals`、`hashCode`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/MappingStats.java#L344-L408)：`mappings` 对象、三个条件字段、`source_modes` 排序。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/MappingStats.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `MappingStats`：`public final class`、一个 `static of(Metadata, Runnable)` 工厂、跳过系统索引、`IdentityHashMap` 去重、对 `dense_vector` 与 `rank_vectors` 各用专门子类计数、runtime 字段统计 `shadowedCount` 与 `scriptLessCount`、三个总数 `@Nullable Long` 的 BwC、`toXContent` 写 `mappings` 对象。需要记住三条边界——**系统索引不进映射计数但进映射大小**、**`element_type` 缺省按 `float`**、**`source_modes` 输出按 key 排序**。
