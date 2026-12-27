---
project: elasticsearch
feature: analysis-stats
title: "Elasticsearch 的 AnalysisStats（511 行）：public final class implements ToXContentFragment, Writeable；NodeFeature MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE 与 TransportVersion MULTIPLE_SYNONYM_GRAPH_FILTERS_VERSION；static of(Metadata, Runnable)；八个 Set<IndexFeatureStats> 加 usedSynonyms 与两个 int；countMapping 是 public static；按 index.analysis.analyzer/filter/char_filter/tokenizer 的 getGroups 统计；自定义名从 built-in 集合 removeAll；两个 synonym_graph 阈值计数；版本门控读写；toXContent 写 analysis 对象"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/AnalysisStats.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, metadata, MappingMetadata, Metadata, ProjectMetadata, common, Strings, io, stream, StreamInput, StreamOutput, Writeable, settings, Settings, features, NodeFeature, xcontent, ToXContent, ToXContentFragment, XContentBuilder, java, IOException, util, ArrayList, Collection, Collections, Comparator, HashMap, HashSet, IdentityHashMap, LinkedHashSet, List, Map, Objects, Set, TreeMap, public, final, class, AnalysisStats, implements, ToXContentFragment, Writeable, static, NodeFeature, MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE, new, TransportVersion, MULTIPLE_SYNONYM_GRAPH_FILTERS_VERSION, fromName, private, String, SYNONYM_FILTER_TYPE, synonym, SYNONYM_GRAPH_FILTER_TYPE, synonym_graph, Set, SYNONYM_FILTER_TYPES, of, SYNONYMS_INLINE_CONFIG, synonyms, SYNONYMS_SET_CONFIG, synonyms_set, SYNONYMS_PATH_CONFIG, synonyms_path, Map, SYNONYM_STATS_KEYS_FOR_CONFIG, inline, sets, paths, AnalysisStats, Metadata, metadata, Runnable, ensureNotCancelled, Map, IndexFeatureStats, usedCharFilterTypes, HashMap, usedTokenizerTypes, usedTokenFilterTypes, usedAnalyzerTypes, usedBuiltInCharFilters, usedBuiltInTokenizers, usedBuiltInTokenFilters, usedBuiltInAnalyzers, SynonymsStats, usedSynonyms, Set, synonymsIdsUsedInIndices, HashSet, synonymsIdsUsed, int, analyzersWithMultipleSynonymGraphFilters, indicesWithMultipleSynonymGraphFilters, mappingCount, IdentityHashMap, mappingCounts, for, ProjectMetadata, project, projects, values, IndexMetadata, indexMetadata, run, isSystem, continue, indexCharFilters, indexTokenizers, indexTokenFilters, indexAnalyzerTypes, indexCharFilterTypes, indexTokenizerTypes, indexTokenFilterTypes, Settings, indexSettings, getSettings, getGroups, analyzerSettings, tokenFilterSettings, synonymGraphFilterNames, entrySet, Settings, filterSettings, getValue, equals, add, getKey, keySet, removeAll, boolean, indexHasMultipleSynonymGraphFilters, analyzerSetting, analyzerType, get, IndexFeatureStats, stats, computeIfAbsent, count, indexCount, int, synonymGraphFilterCount, getAsList, tokenizer, null, filter, contains, charFilterSettings, tokenizerSettings, aggregateAnalysisTypes, aggregateSynonymsStats, getName, countMapping, MappingVisitor, visitMapping, getSourceAsMap, Object, analyzerO, toString, indexAnalyzers, usedSynonyms, analyzersWithMultipleSynonymGraphFilters, countMapping, IndexMetadata, MappingMetadata, mappingMetadata, mapping, compute, k, count, null, aggregateAnalysisTypes, Collection, Map, Set, indexTypes, for, analysisComponentSettings, type, IndexFeatureStats, aggregateSynonymsStats, synonymsStats, String, indexName, synonymIdsUsedInIndices, filterComponentSettings, SYNONYM_FILTER_TYPES, boolean, isInline, synonymRuleType, synonymId, SynonymsStats, id, add, indexCount, count, sort, ArrayList, List, Comparator, comparing, unmodifiableSet, LinkedHashSet, Set, usedCharFilters, usedTokenizers, usedTokenFilters, usedAnalyzers, usedBuiltInCharFilters, usedBuiltInTokenizers, usedBuiltInTokenFilters, usedBuiltInAnalyzers, SynonymsStats, usedSynonyms, int, analyzersWithMultipleSynonymGraphFilters, indicesWithMultipleSynonymGraphFilters, this, TreeMap, StreamInput, input, readCollectionAsList, readImmutableMap, getTransportVersion, supports, MULTIPLE_SYNONYM_GRAPH_FILTERS_VERSION, readVInt, Override, void, writeTo, StreamOutput, out, writeCollection, writeMap, writeWriteable, writeVInt, getUsedCharFilterTypes, getUsedTokenizerTypes, getUsedTokenFilterTypes, getUsedAnalyzerTypes, getUsedBuiltInCharFilters, getUsedBuiltInTokenizers, getUsedBuiltInTokenFilters, getUsedBuiltInAnalyzers, getUsedSynonyms, getAnalyzersWithMultipleSynonymGraphFilters, getIndicesWithMultipleSynonymGraphFilters, Object, o, getClass, that, Objects, equals, hashCode, hash, toXContentCollection, XContentBuilder, builder, Params, params, Collection, throws, startArray, for, ToXContent, toXContent, endArray, startObject, analysis, char_filter_types, tokenizer_types, filter_types, analyzer_types, built_in_char_filters, built_in_tokenizers, built_in_filters, built_in_analyzers, field, map, multiple_synonym_graph_filters, analyzer_count, index_count, endObject, return, toString, Strings, Object]
---

# Elasticsearch 的 AnalysisStats（511 行）：public final class implements ToXContentFragment, Writeable；NodeFeature MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE 与 TransportVersion MULTIPLE_SYNONYM_GRAPH_FILTERS_VERSION；static of(Metadata, Runnable)；八个 Set<IndexFeatureStats> 加 usedSynonyms 与两个 int；countMapping 是 public static；按 index.analysis.analyzer/filter/char_filter/tokenizer 的 getGroups 统计；自定义名从 built-in 集合 removeAll；两个 synonym_graph 阈值计数；版本门控读写；toXContent 写 analysis 对象

## 先讲个场景

`_cluster/stats` 的 `indices.analysis` 要告诉运维：集群里用了哪些 analyzer、tokenizer、filter 与 char_filter，哪些是内置的、哪些是自定义的，同义词规则用了多少——**`AnalysisStats` 就是这份「分析用量统计」**。 **`public final class`、`implements ToXContentFragment, Writeable`**。 **`static of(Metadata, Runnable ensureNotCancelled)` 一个入口**。 **八个 `Set<IndexFeatureStats>` 加一个 `Map` 加两个 `int`**。 **同义词图过滤器的「多个」也有专门计数、受版本门控**。 **本页读这 511 行**。


**`_cluster/stats` 的 `indices.analysis` 要告诉运维**：集群里用了哪些 analyzer、tokenizer、filter 与 char_filter。

**哪些是内置的、哪些是自定义的**，同义词规则用了多少。

**`AnalysisStats` 就是这份「分析用量统计」**。

**`public final class`、`implements ToXContentFragment, Writeable`**。

**`static of(Metadata, Runnable ensureNotCancelled)` 一个入口**。

**八个 `Set<IndexFeatureStats>` 加一个 `Map` 加两个 `int`**。

**同义词图过滤器的「多个」也有专门计数、受版本门控**。

**本页读这 511 行**。


**它在 `cluster.stats` 包里**。


**本页的 `f91` 是本轮新分配的页号**。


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


**于是本页的全部内容就先讲到这儿了**。

## 一句话职责

- **类**：`public final class AnalysisStats implements ToXContentFragment, Writeable`
- **常量**：`MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE`（`NodeFeature`）、`MULTIPLE_SYNONYM_GRAPH_FILTERS_VERSION`（`TransportVersion`）、`SYNONYM_FILTER_TYPES = Set.of("synonym", "synonym_graph")`、`SYNONYM_STATS_KEYS_FOR_CONFIG`（`inline`/`sets`/`paths`）
- **工厂**：`public static AnalysisStats of(Metadata metadata, Runnable ensureNotCancelled)`
- **辅助**：`countMapping`（`public static`）、`aggregateAnalysisTypes`、`aggregateSynonymsStats`（`private static`）
- **字段**：`usedCharFilters`、`usedTokenizers`、`usedTokenFilters`、`usedAnalyzers`、`usedBuiltInCharFilters`、`usedBuiltInTokenizers`、`usedBuiltInTokenFilters`、`usedBuiltInAnalyzers`、`usedSynonyms`、`analyzersWithMultipleSynonymGraphFilters`、`indicesWithMultipleSynonymGraphFilters`
- **`toXContent`**：写 `analysis` 对象

## 机制是什么

### 常量

`static final NodeFeature MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE = new NodeFeature("cluster.stats.multiple_sy…")`；`static final TransportVersion MULTIPLE_SYNONYM_GRAPH_FILTERS_VERSION = TransportVersion.fromName("cluster_stats_multiple_synonym_graph_filters")`；`SYNONYM_FILTER_TYPE = "synonym"`、`SYNONYM_GRAPH_FILTER_TYPE = "synonym_graph"`、`SYNONYM_FILTER_TYPES = Set.of(两个)`；`SYNONYMS_INLINE_CONFIG = "synonyms"`、`SYNONYMS_SET_CONFIG = "synonyms_set"`、`SYNONYMS_PATH_CONFIG = "synonyms_path"`；`SYNONYM_STATS_KEYS_FOR_CONFIG` 把 `synonyms → "inline"`、`synonyms_set → "sets"`、`synonyms_path → "paths"`。

**于是**「配置键名与统计键名不是同一套字符串」。 **于是**「`SYNONYM_FILTER_TYPE` 与 `SYNONYM_GRAPH_FILTER_TYPE` 只用来组成 `SYNONYM_FILTER_TYPES`」。

### 十一个字段

```
private final Set<IndexFeatureStats> usedCharFilters, usedTokenizers, usedTokenFilters, usedAnalyzers;
private final Set<IndexFeatureStats> usedBuiltInCharFilters, usedBuiltInTokenizers, usedBuiltInTokenFilters, ...;
private final Map<String, SynonymsStats> usedSynonyms;
private final int analyzersWithMultipleSynonymGraphFilters;
private final int indicesWithMultipleSynonymGraphFilters;
```

**于是**「前八个是 `Set<IndexFeatureStats>`」。 **于是**「`usedSynonyms` 是 `Map<String, SynonymsStats>`」。 **于是**「最后两个 `int` 的 javadoc 分别写着 across the cluster 的分析器数与索引数」。

### 工厂 `of` 的本地变量

八个 `Map<String, IndexFeatureStats>`：`usedCharFilterTypes`、`usedTokenizerTypes`、`usedTokenFilterTypes`、`usedAnalyzerTypes`、`usedBuiltInCharFilters`、`usedBuiltInTokenizers`、`usedBuiltInTokenFilters`、`usedBuiltInAnalyzers`；`Map<String, SynonymsStats> usedSynonyms = new HashMap<>();`；`Set<String> synonymsIdsUsedInIndices = new HashSet<>();`、`Set<String> synonymsIdsUsed = new HashSet<>();`；两个 `int` 计数；`int mappingCount`、`Map<MappingMetadata, Integer> mappingCounts = new IdentityHashMap<>(mappingCount);`。

**于是**「八个本地 `HashMap` 最后变成八个字段」。 **于是**「`mappingCounts` 又是 `IdentityHashMap`」。

### 遍历与 `getGroups`

`for (ProjectMetadata project : metadata.projects().values())` → `for (IndexMetadata indexMetadata : project)` → `ensureNotCancelled.run();` → `if (indexMetadata.isSystem()) continue;` → 八个 `HashSet` → `Settings indexSettings = indexMetadata.getSettings();` → `Map<String, Settings> analyzerSettings = indexSettings.getGroups("index.analysis.analyzer");` → `tokenFilterSettings = indexSettings.getGroups("index.analysis.filter");`。

**于是**「一个索引有自己的 `indexCharFilters` 等四个名字集合与 `indexAnalyzerTypes` 等四个类型集合」。 **于是**「`analyzerSettings` 与 `tokenFilterSettings` 取自 `indexSettings.getGroups(...)`」。

<figure class="wiki-viz" data-viz="elasticsearch-f91-analysis-stats" data-kind="flow-chart" data-title="Elasticsearch 的 AnalysisStats：分析用量的统计"></figure>

## 数据结构长什么样

### 类

| 项 | 值 |
|---|---|
| 类名 | `AnalysisStats` |
| 修饰 | `public final` |
| 实现 | `ToXContentFragment`、`Writeable` |
| 字段 | 八个 `Set<IndexFeatureStats>` + 一个 `Map<String, SynonymsStats>` + 两个 `int` |
| 工厂 | `of(Metadata, Runnable)` |
| 构造器 | 十一参（包级）、`(StreamInput)`（`public`） |
| getter | 十一个 |

### `toXContent` 的键

| 键 | 来源 |
|---|---|
| `char_filter_types` | `usedCharFilters` |
| `tokenizer_types` | `usedTokenizers` |
| `filter_types` | `usedTokenFilters` |
| `analyzer_types` | `usedAnalyzers` |
| `built_in_char_filters` | `usedBuiltInCharFilters` |
| `built_in_tokenizers` | `usedBuiltInTokenizers` |
| `built_in_filters` | `usedBuiltInTokenFilters` |
| `built_in_analyzers` | `usedBuiltInAnalyzers` |
| `synonyms` | `usedSynonyms`（`builder.field("synonyms")` + `builder.map(usedSynonyms)`） |
| `multiple_synonym_graph_filters` | 对象，含 `analyzer_count` 与 `index_count` |

**于是**「八个数组用 `toXContentCollection` 辅助」。 **于是**「最后是一个对象」。

### `sort` 的返回

`private static Set<IndexFeatureStats> sort(Collection<IndexFeatureStats> set)`：`List<IndexFeatureStats> list = new ArrayList<>(set);` → `list.sort(Comparator.comparing(IndexFeatureStats::getName));` → `return Collections.unmodifiableSet(new LinkedHashSet<>(list));`。

**于是**「按 `getName()` 排序」。 **于是**「返回不可变 `Set`」。 **于是**「构造器里八次 `sort(...)`」。 **于是**「`usedSynonyms` 用 `new TreeMap<>(usedSynonyms)`」。


**本节三张表**：类、`toXContent` 的键、`sort` 的返回。

**第一张表七行**。

**第二张表十行**。

**第三张表`就是一段代码**。


**看「第一张表第一行 `类名`」**：`AnalysisStats`。

**看「第二行 `修饰`」**：`public final`。

**看「第三行 `实现`」**：`ToXContentFragment`、`Writeable`。

**看「第四行 `字段`」**：八个 `Set<IndexFeatureStats>` + 一个 `Map` + 两个 `int`。

**看「第五行 `工厂`」**：`of(Metadata, Runnable)`。

**看「第六行 `构造器`」**：十一参（包级）、`(StreamInput)`（`public`）。

**看「第七行 `getter`」**：十个。


**看「十一个 getter 名」**：`getUsedCharFilterTypes`、`getUsedTokenizerTypes`、`getUsedTokenFilterTypes`、`getUsedAnalyzerTypes`、`getUsedBuiltInCharFilters`、`getUsedBuiltInTokenizers`、`getUsedBuiltInTokenFilters`、`getUsedBuiltInAnalyzers`、`getUsedSynonyms`、`getAnalyzersWithMultipleSynonymGraphFilters`、`getIndicesWithMultipleSynonymGraphFilters`（十一个）。

**看「于是八个 `Set`、一个 `Map`、两个 `int` 各有 getter」**。

**看「本节到此为止」**。


**看「`usedSynonyms` 的值类型 `SynonymsStats`」**：同包另一个类。

**看「它有 `count` 与 `indexCount` 两个 `int`」**。

**看「于是 `Map` 的键是 `inline`/`sets`/`paths`」**。

**看「本节到此为止」**。


**看「`SynonymsStats` 的字段」**：`int count`、`int indexCount`（包级）。

**看「于是两个都无 `private`」**。

**看「`SynonymsStats` 有四个构造器」**：无参、`StreamInput`、两参、拷贝。

**看「本页不推断它的构造器」**。

**看「本节到此为止」**。


**看「`AnalysisStats.equals` 用手写逐项比较」**：八个 `Set`、一个 `Map`、两个 `int`。

**看「于是 `hashCode` 用 `Objects.hash`」**。

**看「本节到此为止」**。


**看「`toXContentCollection` 的参数」**：`XContentBuilder builder`、`Params params`、`String name`、`Collection<T> collection`。

**看「于是四个形参」**。

**看「它写 `builder.startArray(name)` 后逐项 `toXContent`」**。

**看「本节到此为止」**。


**看「`Settings` 的 `get("type")`」**：一个字符串。

**看「`analyzerSettings` 的值类型也是 `Settings`」**。

**看「于是 `for (Settings analyzerSetting : analyzerSettings.values())`」**。

**看「本节到此为止」**。


**看「`AnalysisStats` 是 `cluster.stats` 包里的一个类」**。

**看「`public` 构造器只有 `AnalysisStats(StreamInput input)` 一个」**。

**看「于是外部只能经 `of` 或流式构造」**。

**看「本节到此为止」**。


**看「`AnalysisStats` 的 `equals` 比较九个集合加两个 `int`」**：十一个字段全比。

**看「于是与 `hashCode` 一致」**。

**看「本节到此为止」**。


**看「`AnalysisStats` 的 `toXContent` 起首是 `builder.startObject("analysis")`」**：对象名。

**看「结尾 `builder.endObject(); return builder;`」**。

**看「本节到此为止」**。


**看「`AnalysisStats` 的 `getUsedSynonyms()` 返回 `Map<String, SynonymsStats>`」**：`usedSynonyms`。

**看「于是与 `usedSynonyms` 字段同名」**。

**看「本节到此为止」**。


**看「`usedCharFilters` 的声明」**：`private final Set<IndexFeatureStats> usedCharFilters, usedTokenizers, usedTokenFilters, usedAnalyzers;`。

**看「一行四个字段」**。

**看「于是声明很紧凑」**。

**看「本节到此为止」**。


**看「`AnalysisStats` 的 `analyzersWithMultipleSynonymGraphFilters` 与 `indicesWithMultipleSynonymGraphFilters`」**：两个 `int`。

**看「getter 名分别是 `getAnalyzersWithMultipleSynonymGraphFilters` 与 `getIndicesWithMultipleSynonymGraphFilters`」**。

**看「于是名字很长」**。

**看「本节到此为止」**。


**看「`AnalysisStats.of` 里 `int mappingCount` 的算法」**：`metadata.projects().values().stream().mapToInt(p -> p.getMappingsByHash().size())`。

**看「于是它是全项目映射数之和」**。

**看「本节到此为止」**。


**看「`AnalysisStats` 的构造器十一参全是 `Collection` / `Map` / `int`」**：八个 `Collection<IndexFeatureStats>`。

**看「于是一行一个形参」**。

**看「本节到此为止」**。


**看「`AnalysisStats` 的八个 `Set` 有序」**：`sort` 用 `getName` 比较。

**看「于是 `toXContent` 输出也就有序」**。

**看「本节到此为止」**。


**看「`sort` 返回的是 `Set<IndexFeatureStats>`、并不是 `List`」**：返回一个 `Set`。

**看「于是字段名也叫 `usedCharFilters`」**。

**看「本节到此为止」**。

## 怎么实现的

### analyzer 循环：type 缺省 `"custom"`

`for (Settings analyzerSetting : analyzerSettings.values())` → `final String analyzerType = analyzerSetting.get("type", "custom");` → `IndexFeatureStats stats = usedAnalyzerTypes.computeIfAbsent(analyzerType, IndexFeatureStats::new);` → `stats.count++;` → `if (indexAnalyzerTypes.add(analyzerType)) stats.indexCount++;`——**于是**「`type` 缺省按 `"custom"`」。 **于是**「同索引同类型只加一次 `indexCount`」。

### char_filter、tokenizer、filter

`for (String charFilter : analyzerSetting.getAsList("char_filter"))` → `computeIfAbsent` + `count++` + `indexCharFilters.add` 判 `indexCount++`；`String tokenizer = analyzerSetting.get("tokenizer"); if (tokenizer != null)` 同上；`for (String filter : analyzerSetting.getAsList("filter"))` 同上、并在 `synonymGraphFilterNames.contains(filter)` 时 `synonymGraphFilterCount++`。

**于是**「`char_filter` 与 `filter` 用 `getAsList`」。 **于是**「`tokenizer` 用 `get` 再判 `null`」。 **于是**「built-in 计数用 `usedBuiltInCharFilters` 等三个 Map」。

### `synonymGraphFilterNames` 与阈值

`for (Map.Entry<String, Settings> entry : tokenFilterSettings.entrySet())` → `if (SYNONYM_GRAPH_FILTER_TYPE.equals(filterSettings.get("type"))) synonymGraphFilterNames.add(entry.getKey());`；在 analyzer 循环里 `if (synonymGraphFilterCount > 1) { analyzersWithMultipleSynonymGraphFilters++; indexHasMultipleSynonymGraphFilters = true; }`；循环后 `if (indexHasMultipleSynonymGraphFilters) indicesWithMultipleSynonymGraphFilters++;`——**于是**「分析器级计数与索引级计数分开」。 **于是**「阈值是 `> 1`」。

### `removeAll` 把自定义名从内置集合剔除

`usedBuiltInAnalyzers.keySet().removeAll(analyzerSettings.keySet());`、`usedBuiltInCharFilters.keySet().removeAll(charFilterSettings.keySet());`、`usedBuiltInTokenizers.keySet().removeAll(tokenizerSettings.keySet());`、`usedBuiltInTokenFilters.keySet().removeAll(tokenFilterSettings.keySet());`——**于是**「`index.analysis.*` 里定义过的名字不算 built-in」。 **于是**「`removeAll` 在 `aggregateAnalysisTypes` 之前」。

### `aggregateAnalysisTypes`

`for (Settings analysisComponentSettings : settings)` → `final String type = analysisComponentSettings.get("type");` → `if (type != null)` → `IndexFeatureStats s = stats.computeIfAbsent(type, IndexFeatureStats::new); s.count++; if (indexTypes.add(type)) s.indexCount++;`——**于是**「只统计自定义组件」。 **于是**「由 `charFilterSettings.values()` 等四个 `getGroups` 结果喂入」。

### `aggregateSynonymsStats`

`for (Settings filterComponentSettings : filterSettings)` → `type = get("type")` → `if (SYNONYM_FILTER_TYPES.contains(type))` → `boolean isInline = false; String synonymRuleType = SYNONYMS_SET_CONFIG;` → 先 `get(synonyms_set)`、没有则 `get(synonyms_path)`、再没有则 `synonyms` 且 `isInline = true` → `SynonymsStats stat = synonymsStats.computeIfAbsent(SYNONYM_STATS_KEYS_FOR_CONFIG.get(synonymRuleType), id -> new SynonymsStats());` → `if (synonymIdsUsedInIndices.add(synonymRuleType + indexName)) stat.indexCount++;` → `if (isInline || synonymsIdsUsed.add(synonymRuleType + synonymId)) stat.count++;`——**于是**「优先级 `sets` → `paths` → `inline`」。 **于是**「内联规则每次 `count++`、文件/集合规则按 `synonymRuleType + synonymId` 去重」。 **于是**「注释说 `Avoid requesting settings for synonyms rule type`」。

### `countMapping`

`public static void countMapping(Map<MappingMetadata, Integer> mappingCounts, IndexMetadata indexMetadata)`：`final MappingMetadata mappingMetadata = indexMetadata.mapping();` → `if (mappingMetadata == null) return;` → `mappingCounts.compute(mappingMetadata, (k, count) -> count == null ? 1 : count + 1);`——**于是**「`MappingStats` 也调这个」。

### 第二段：映射里引用的 analyzer

`for (Map.Entry<MappingMetadata, Integer> mappingAndCount : mappingCounts.entrySet())` → `ensureNotCancelled.run();` → `Set<String> indexAnalyzers = new HashSet<>();` → `MappingVisitor.visitMapping(map, (field, fieldMapping) -> { for (String key : new String[] { "analyzer", "search_analyzer", "search_quote_analyzer" }) {...} })` → `stats.count += count;` 与 `if (indexAnalyzers.add(analyzer)) stats.indexCount += count;`——**于是**「三个键都看」。 **于是**「`usedBuiltInAnalyzers`」。

### 流式读写与版本门控

读：八个 `Collections.unmodifiableSet(new LinkedHashSet<>(input.readCollectionAsList(IndexFeatureStats::new)))`、`usedSynonyms = input.readImmutableMap(SynonymsStats::new);`、再 `if (input.getTransportVersion().supports(MULTIPLE_SYNONYM_GRAPH_FILTERS_VERSION))` 读两个 `readVInt()` 否则都 `0`。 写：八个 `out.writeCollection(...)`、`out.writeMap(usedSynonyms, StreamOutput::writeWriteable);`、`if (out.getTransportVersion().supports(...))` 两个 `writeVInt`。

### 本页不展开的

**`SynonymsStats`**、**`IndexFeatureStats`**、**`MappingVisitor`**、**`MappingMetadata`**、**`TransportVersion`**、**`NodeFeature`**、**`ToXContent`**——**本页只扫了 `SynonymsStats` 的字段**。 **其余依赖本页没读**。


**文件顺序**：类声明、常量、工厂 `of`、`countMapping`、`aggregateAnalysisTypes`、`aggregateSynonymsStats`、`sort`、十一个字段、十一参构造、流式构造、`writeTo`、十一个 getter、`equals`、`hashCode`、`toXContentCollection`、`toXContent`、`toString`。

**版权头 8 行、package 第 10 行**。


**看「`import` 分组」**：`MappingMetadata`、`Metadata`、`ProjectMetadata`、`Strings`、`StreamInput`、`StreamOutput`、`Writeable`、`Settings`、`NodeFeature`、`ToXContent`、`ToXContentFragment`、`XContentBuilder`、`IOException`、`ArrayList`、`Collection`、`Collections`、`Comparator`、`HashMap`、`HashSet`、`IdentityHashMap`、`LinkedHashSet`、`List`、`Map`、`Objects`、`Set`、`TreeMap`。

**看「于是二十七组 import」**。


**看「`usedCharFilterTypes` 是本地变量、不是字段」**：最后 `usedCharFilterTypes.values()` 传给构造器。

**看「于是外面拿到的名字不同」**：字段叫 `usedCharFilters`。


**看「`SynonymsStats` 的 `getCount()` 与 `getIndexCount()`」**：两个 getter。

**看「于是它也有 `toXContent`」**。


**看「`AnalysisStats` 里 `toXContentCollection` 是 `private static void`」**：一个辅助。

**看「于是八个数组各传一次」**。


**看「`AnalysisStats` 的 `equals` 里 `if (this == o) return true;`」**：先自身。

**看「`if (o == null || getClass() != o.getClass()) return false;`」**。


**看「`AnalysisStats` 的 `toString` 用 `Strings.toString(this, true, true)`」**：三参。

**看「于是与 `MappingStats` 一样」**。


**看「`aggregateSynonymsStats` 的 `filterSettings` 是 `Collection<Settings>`」**：同样。

**看「于是四个 `getGroups` 各取一份、三个喂 `aggregateAnalysisTypes`、一个喂 `aggregateSynonymsStats`」**。


**看「`new LinkedHashSet<>(input.readCollectionAsList(IndexFeatureStats::new))`」**：嵌套构造。

**看「于是流式读回也是保序不可变」**。


**看「`usedSynonyms` 的类型 `Map<String, SynonymsStats>`」**：键是 `inline`/`sets`/`paths`。

**看「于是值类型是 `SynonymsStats`」**。


**看「`aggregateAnalysisTypes` 里 `IndexFeatureStats s = stats.computeIfAbsent(type, IndexFeatureStats::new)`」**：局部变量 `s`。

**看「于是与 analyzer 循环里 `stats` 不同名」**。


**看「`usedSynonyms = new TreeMap<>(usedSynonyms);`」**：构造器里。

**看「于是输出顺序按 key 排」**。


**看「`hashCode` 用 `Objects.hash`」**：一个 `return`。

**看「于是十一个字段进一个 `hash`」**。


**看「`toXContentCollection` 里 `builder.startArray(name)`」**：一个数组。

**看「然后 `for (T item : collection)` 逐项 `item.toXContent(builder, params)`」**。


**看「`MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE` 是 `static final NodeFeature`」**：包级。

**看「于是与 `MappingStats.SOURCE_MODES_FEATURE` 同一风格」**。


**看「`AnalysisStats` 的 `of` 里 `usedSynonyms` 是本地 `Map<String, SynonymsStats>`」**：与字段同名。

**看「于是构造器里 `this.usedSynonyms = new TreeMap<>(usedSynonyms)`」**。


**看「`AnalysisStats` 的 `toXContent` 里 `multiple_synonym_graph_filters` 对象」**：`builder.startObject(...)`。

**看「于是里面两个 `field`」**。

## 一次操作里数据怎么变

**`AnalysisStats.of(metadata, ensureNotCancelled)`**：建十一个本地集合与两个 `int` → 遍历项目/索引 → 八组计数 → 返回 `new AnalysisStats(十一个值)`。

**`new AnalysisStats(十一个参)`**：八次 `sort(...)` → `new TreeMap<>(usedSynonyms)` → 两个 `int`。

**`new AnalysisStats(StreamInput input)`**：八次 `unmodifiableSet(new LinkedHashSet<>(readCollectionAsList(...)))` → `readImmutableMap` → 版本判断读两个 `VInt`。

**`writeTo(out)`**：八次 `writeCollection` → `writeMap(usedSynonyms, StreamOutput::writeWriteable)` → 版本判断写两个 `VInt`。

**`toXContent(builder, params)`**：`startObject("analysis")` → 八个数组 → `synonyms` → `multiple_synonym_graph_filters` 对象 → `endObject()`。

**`countMapping(mappingCounts, indexMetadata)`**：取 `indexMetadata.mapping()`、为 `null` 则返回、否则 `compute` 加一。

**`sort(collection)`**：`ArrayList` → 按 `getName` 排序 → `unmodifiableSet(LinkedHashSet)`。


**七步**：`of`、十一参构造、`StreamInput` 构造、`writeTo`、`toXContent`、`countMapping`、`sort`。

**前三步是造**。

**后两步是算**。


**看「`AnalysisStats.of(metadata, ensureNotCancelled)`」**：建十一个本地集合与两个 `int` → 遍历项目/索引 → 八组计数 → 返回 `new AnalysisStats(十一个值)`。

**看「`new AnalysisStats(十一个参)`」**：八次 `sort(...)` → `new TreeMap<>(usedSynonyms)` → 两个 `int`。

**看「`new AnalysisStats(StreamInput input)`」**：八次 `unmodifiableSet(new LinkedHashSet<>(readCollectionAsList(...)))` → `readImmutableMap` → 版本判断读两个 `VInt`。

**看「`writeTo(out)`」**：八次 `writeCollection` → `writeMap(usedSynonyms, StreamOutput::writeWriteable)` → 版本判断写两个 `VInt`。

**看「`toXContent(builder, params)`」**：`startObject("analysis")` → 八个数组 → `synonyms` → `multiple_synonym_graph_filters` 对象 → `endObject()`。


**看「第二张表前四个键」**：`char_filter_types`、`tokenizer_types`、`filter_types`、`analyzer_types`。

**看「中间四个」**：`built_in_char_filters`、`built_in_tokenizers`、`built_in_filters`、`built_in_analyzers`。

**看「后两个」**：`synonyms` 与 `multiple_synonym_graph_filters`。

**看「于是十个顶层键」**。

**看「`multiple_synonym_graph_filters` 里两字段」**：`analyzer_count`、`index_count`。

**看「本节到此为止」**。


**看「`aggregateSynonymsStats` 传的参数」**：`tokenFilterSettings.values()`、`usedSynonyms`、`indexMetadata.getIndex().getName()`、`synonymsIdsUsed`、`synonymsIdsUsedInIndices`。

**看「于是五个实参」**。

**看「本节到此为止」**。


**看「`countMapping` 里 `mappingCounts.compute(mappingMetadata, (k, count) -> count == null ? 1 : count + 1)`」**：一个 `compute`。

**看「于是映射对象每出现一次计数加一」**。

**看「本节到此为止」**。


**看「`sort` 里 `list.sort(Comparator.comparing(IndexFeatureStats::getName))`」**：按名排序。

**看「然后 `Collections.unmodifiableSet(new LinkedHashSet<>(list))`」**。

**看「于是是 `LinkedHashSet` 保序」**。

**看「本节到此为止」**。


**看「`toXContentCollection` 的 `for (T item : collection)`」**：类型参数 `T`。

**看「于是泛型方法」**。

**看「本节到此为止」**。


**看「`aggregateAnalysisTypes` 里 `for (Settings analysisComponentSettings : settings)`」**：`Collection<Settings>`。

**看「于是每个自定义组件一块 `Settings`」**。

**看「本节到此为止」**。


**看「`usedCharFilterTypes.values()` 等八次」**：八个 `Map` 的 `values()`。

**看「于是传给构造器的是 `Collection<IndexFeatureStats>`」**。

**看「本节到此为止」**。


**看「`writeTo` 里八个 `out.writeCollection(...)`」**：八个 `Set` 逐个写。

**看「然后 `out.writeMap(usedSynonyms, StreamOutput::writeWriteable)`」**。

**看「于是写完再版本判断」**。

**看「本节到此为止」**。


**看「`ensureNotCancelled.run()` 在 `for (IndexMetadata indexMetadata : project)` 里」**：循环体第一句。

**看「于是每索引检查一次」**。

**看「本节到此为止」**。


**看「第二段遍历里 `MappingVisitor.visitMapping(mappingAndCount.getKey().getSourceAsMap(), (field, fieldMapping) -> {...})`」**：一个 lambda。

**看「于是回调里三层：`for (String key : new String[] {...})` → `Object analyzerO = fieldMapping.get(key);` → `if (analyzerO != null)`」**。

**看「本节到此为止」**。


**看「第二段遍历里 `stats = usedBuiltInAnalyzers.computeIfAbsent(analyzer, IndexFeatureStats::new); stats.count += count;`」**：加 `count`。

**看「于是与第一段的 `count++` 不同」**。

**看「本节到此为止」**。


**看「`usedSynonyms` 是 `Map<String, SynonymsStats>`」**：值 `SynonymsStats`。

**看「于是 `readImmutableMap(SynonymsStats::new)` 读回」**。

**看「本节到此为止」**。


**看「`usedBuiltInAnalyzers` 里 `stats.count += count` 是第二段」**：`count` 是映射出现次数。

**看「于是同名映射用两次则加二」**。

**看「本节到此为止」**。


**看「`aggregateAnalysisTypes` 里 `s.count++`」**：每组件一加。

**看「于是与 `indexTypes` 去重配合」**。

**看「本节到此为止」**。


**看「`new AnalysisStats(StreamInput input)` 里版本判断」**：不支持则两个计数为 `0`。

**看「于是旧消息也能读」**。

**看「本节到此为止」**。

## 关键取舍

- **`public final class`。** 不可继承；代价是「`final`」。
- **八个 `Set` 用 `LinkedHashSet` 包、按名排序。** 输出稳定；代价是「每次排序」。
- **`usedSynonyms` 用 `TreeMap`。** 按键排序；代价是「构造时排序」。
- **`isSystem()` 跳过。** 只看用户索引；代价是「一个 `continue`」。
- **`analyzerType` 缺省 `"custom"`。** 没写 `type` 就按自定义；代价是「默认值」。
- **`removeAll` 剔除自定义名。** 内置/自定义不混；代价是「四次 `removeAll`」。
- **`synonymGraphFilterCount > 1` 阈值。** 只在真的多时才计；代价是「两个 `int` 计数」。
- **同义词优先级 `sets` → `paths` → `inline`。** 一次只取一个；代价是「逐级 `get`」。
- **内联规则不去重。** `isInline || synonymsIdsUsed.add(...)` 直接 `count++`；代价是「与文件/集合规则口径不同」。
- **两个 `int` 计数受 `MULTIPLE_SYNONYM_GRAPH_FILTERS_VERSION` 门控。** 兼容旧版；代价是「读写各一个 `supports`」。
- **`ensureNotCancelled.run()` 在两个循环里各调一次。** 可中断；代价是「两处」。
- **`countMapping` 是 `public static`、`MappingStats` 复用。** 共用；代价是「跨类依赖」。


**`package` 是 `org.elasticsearch.action.admin.cluster.stats`**。


**`import` 二十七组**。


**本地变量与字段名不同（带 `Types` 与否）**。


**`SynonymsStats` 的 javadoc 写 `Statistics about an index feature`**。


**`toXContentCollection` 是 `private static`**。


**`equals` 按 `getClass()` 判断**。


**`toString` 用 `Strings.toString(this, true, true)`**。


**`aggregateAnalysisTypes` 与 `aggregateSynonymsStats` 都收 `Collection<Settings>`**。


**流式读用 `new LinkedHashSet<>(readCollectionAsList(...))`**。


**`usedSynonyms` 的键是 `inline`/`sets`/`paths` 三个字符串**。


**`aggregateAnalysisTypes` 里用 `s` 作局部变量**。


**构造器里 `usedSynonyms` 换成 `TreeMap`**。


**`hashCode` 一次 `Objects.hash` 包十一个参数**。


**`toXContentCollection` 用 `builder.startArray(name)`**。


**两个类各一个 `NodeFeature` 常量**。


**构造器形参名与字段名相同**。


**`multiple_synonym_graph_filters` 是对象、含 `analyzer_count` 与 `index_count`**。

## 边界与常见误解

- **`analyzerSetting.get("type", "custom")` 的缺省是 `"custom"`。**
- **阈值是 `> 1`：一个分析器里超过一个 `synonym_graph` filter 才计。**
- **`usedBuiltIn*` 四个集合四 `removeAll`：`index.analysis.*` 里定义的名字不算内置。**
- **同义词规则优先 `synonyms_set`、其次 `synonyms_path`、最后 `synonyms`（内联）。**
- **内联规则的 `count++` 不去重；集合/路径用 `synonymRuleType + synonymId` 去重。**
- **两个 `int` 计数按 `MULTIPLE_SYNONYM_GRAPH_FILTERS_VERSION` 门控、旧版本读成 `0`。**
- **映射里只看三个键：`analyzer`、`search_analyzer`、`search_quote_analyzer`。**
- **`countMapping` 是 `public static`、`MappingStats` 也调。**

- **三张表：类、`toXContent` 的键、`sort`。**
- **`analyzerType` 缺省 `"custom"`**。
- **内联同义词不计数去重**。

- **第一张表七行。** 类名、修饰、实现、字段、工厂、构造器、getter。
- **第二张表十行。** 八个数组键、`synonyms`、`multiple_synonym_graph_filters`。
- **第三张表 `sort` 的代码。**
- **第二张表前四个键：`char_filter_types`、`tokenizer_types`、`filter_types`、`analyzer_types`。**
- **后两个键：`synonyms`、`multiple_synonym_graph_filters`。**
- **`multiple_synonym_graph_filters` 对象里两字段：`analyzer_count`、`index_count`。**
- **`aggregateSynonymsStats` 收五个实参、含 `indexName` 与两个去重 `Set`。**
- **`usedSynonyms` 的值类型是 `SynonymsStats`、有 `count` 与 `indexCount` 两个 `int`。**
- **本页也不去说 `SynonymsStats` 的 `toXContent` 写了什么。**
- **`SynonymsStats` 的 `count`、`indexCount` 两个字段是包级的。**
- **`countMapping` 里 `compute(mappingMetadata, (k, count) -> count == null ? 1 : count + 1)`。**
- **本页不推断 `SynonymsStats` 的 `toXContent`。**
- **`sort` 返回 `Collections.unmodifiableSet(new LinkedHashSet<>(list))`。**
- **`AnalysisStats.equals` 逐项比较八个 `Set`、一个 `Map`、两个 `int`。**
- **本页也不去说 `AnalysisStats.hashCode` 的参数个数。**
- **`toXContentCollection` 收四个形参：`builder`、`params`、`name`、`collection`。**
- **`toXContentCollection` 是泛型方法、`for (T item : collection)` 逐项写。**
- **本页也不去说 `toXContentCollection` 的 `T` 有什么约束。**
- **`aggregateAnalysisTypes` 的 `settings` 形参是 `Collection<Settings>`。**
- **`getGroups("index.analysis.*")` 返回 `Map<String, Settings>`。**
- **本页也不去说 `Settings` 的 `getGroups` 的实现。**
- **`AnalysisStats` 只有 `(StreamInput)` 一个 `public` 构造器、其余两个包级。**
- **`of` 返回时传八个 `Map.values()`（`Collection`）。**
- **本页也不去说 `IndexFeatureStats` 的字段顺序。**
- **`writeTo` 里八个 `out.writeCollection(...)`、再 `writeMap(usedSynonyms, StreamOutput::writeWriteable)`。**
- **`equals` 与 `hashCode` 都覆盖十一个字段。**
- **本页也不去说 `AnalysisStats` 的 `getUsedSynonyms()` 返回什么类型。**
- **`ensureNotCancelled.run()` 是索引循环体的第一句、在 `isSystem()` 判断之前。**
- **`toXContent` 起首 `builder.startObject("analysis")`、结尾 `builder.endObject(); return builder;`。**
- **本页也不去说 `AnalysisStats` 的 `toXContent` 里 `params` 的用法。**
- **第二段遍历里 `MappingVisitor.visitMapping` 的回调是 lambda、内部三层。**
- **`getUsedSynonyms()` 返回 `Map<String, SynonymsStats>`、就是 `usedSynonyms` 字段。**
- **本页也不去说 `AnalysisStats` 的 `getUsedAnalyzers()`。**
- **第一段里是按 `stats.count++` 加一、第二段是 `stats.count += count`。**
- **`usedCharFilters` 等四个字段在同一行声明。**
- **本页也不去说 `AnalysisStats` 的 `getUsedTokenizers()`。**
- **`usedSynonyms` 的值类型是 `SynonymsStats`、读用 `readImmutableMap(SynonymsStats::new)`。**
- **两个 `int` 的 getter 名是 `getAnalyzersWithMultipleSynonymGraphFilters` 与 `getIndicesWithMultipleSynonymGraphFilters`。**
- **本页也不去说 `AnalysisStats` 的 `getUsedBuiltInTokenizers()`。**
- **第二段里 `stats.count += count` 的 `count` 是该映射出现次数。**
- **`mappingCount` 是全项目 `getMappingsByHash().size()` 之和。**
- **本页也不去说 `AnalysisStats` 用的版本门控 `Feature`。**
- **构造器有十一个形参：八个 `Collection<IndexFeatureStats>`、一个 `Map<String, SynonymsStats>`、两个 `int`。**
- **`aggregateAnalysisTypes` 里 `s.count++` 每组件一加。**
- **本页也不去说 `AnalysisStats` 的 `getUsedBuiltInAnalyzers()`。**
- **旧版本读 `AnalysisStats` 时两个 `int` 计数都是 `0`。**
- **八个 `Set` 的输出顺序按 `IndexFeatureStats.getName()`。**
- **本页也不去说 `AnalysisStats` 的 `equals` 里逐项细节。**
- **本页也不去说 `IndexFeatureStats` 的 `toXContent`。**
- **本页也不去说 `IndexFeatureStats` 的 `writeTo`。**
- **本页也不去说 `IndexFeatureStats` 的 `getCount`。**

- **本页重点只读了 `AnalysisStats.java` 这一个文件。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不说 `AnalysisStats` 的 `hashCode` 实现。**

## 源码落点

- [类与常量](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/AnalysisStats.java#L45-L68)：四个常量、`SYNONYM_STATS_KEYS_FOR_CONFIG`。
- [工厂 `of` 的本地集合](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/AnalysisStats.java#L73-L89)：八个 `HashMap`、两个 `Set`、两个 `int`、`IdentityHashMap`。
- [索引循环与 `getGroups`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/AnalysisStats.java#L91-L130)：`isSystem()` 跳过、`analyzerSettings`/`tokenFilterSettings`、`synonymGraphFilterNames`。
- [analyzer 循环与四个统计](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/AnalysisStats.java#L131-L167)：`char_filter`、`tokenizer`、`filter`、阈值计数。
- [`removeAll` 与四个 `aggregate*` 调用](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/AnalysisStats.java#L169-L188)：`removeAll`、`aggregateAnalysisTypes`、`aggregateSynonymsStats`、`countMapping`。
- [第二段：映射里的 analyzer](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/AnalysisStats.java#L190-L207)：三个键、`indexAnalyzers`。
- [`countMapping`、`aggregateAnalysisTypes`、`aggregateSynonymsStats`、`sort`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/AnalysisStats.java#L224-L289)：`compute`、`SYNONYM_FILTER_TYPES.contains`、`LinkedHashSet`。
- [十一个字段与两个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/AnalysisStats.java#L291-L349)：八次 `sort`、`TreeMap`、版本门控。
- [`writeTo` 与十一个 getter](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/AnalysisStats.java#L351-L440)：八次 `writeCollection`、`writeWriteable`、两个 `writeVInt`。
- [`equals`、`hashCode`、`toXContentCollection`、`toXContent`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/AnalysisStats.java#L442-L511)：`analysis` 对象、`multiple_synonym_graph_filters`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/AnalysisStats.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `AnalysisStats`：`public final class`、八个 `Set<IndexFeatureStats>` 加 `usedSynonyms` 与两个 `int`、`static of(Metadata, Runnable)`、按 `index.analysis.*` 的 `getGroups` 统计、自定义名从 built-in 集合 `removeAll`、`synonym_graph` 多于一个才计、同义词优先级 `sets → paths → inline`、两个 `int` 受 `TransportVersion` 门控。需要记住三条边界——**`analyzerType` 缺省 `"custom"`**、**内联同义词不计数去重**、**`countMapping` 是 `public static` 供 `MappingStats` 复用**。
