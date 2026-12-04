---
project: elasticsearch
feature: mapping-and-analyzer
title: 映射合并与分析器链
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/elasticsearch/index/mapper/MapperService.java
    symbols: [MapperService, updateMapping, isNoOpUpdate, mappingLookup, parseMapping]
  - path: server/src/main/java/org/elasticsearch/index/mapper/DocumentMapper.java
    symbols: [DocumentMapper, DocumentParser]
  - path: server/src/main/java/org/elasticsearch/index/analysis/AnalysisRegistry.java
    symbols: [AnalysisRegistry, buildCustomAnalyzer, buildAnalyzerFactories]
  - path: server/src/main/java/org/elasticsearch/index/analysis/IndexAnalyzers.java
    symbols: [IndexAnalyzers]
  - path: server/src/main/java/org/elasticsearch/index/mapper/TextFieldMapper.java
    symbols: [TextFieldMapper, positionIncrementGap, searchAnalyzer]
  - path: server/src/main/java/org/elasticsearch/cluster/metadata/MetadataMappingService.java
    symbols: [MetadataMappingService, putMapping]
---
## 一句话职责

用 `MapperService` 把一段 JSON mapping 解析成 Mapper 树并判断新版本是否真的变了，再由 `AnalysisRegistry` 把 tokenizer 与 filter 装配成每索引的 `IndexAnalyzers`。

## 机制是什么

Elasticsearch 的 mapping 不是一份被反复解析的 JSON 文档，而是一棵**已实例化、能直接产出查询**的 Mapper 树。`DocumentMapper` 只持有四样东西：类型名、压缩后的 `mappingSource`、一个 `MappingLookup`、一个 `DocumentParser`。查询期真正被用的是 `MappingLookup`——源码注释称它是「A (mostly) immutable snapshot of the current mapping of an index with access to everything we need for the search phase」，内部是 `fieldMappers`（全字段名到 Mapper）与 `objectMappers` 两张表，另加 `inferenceFields`。所以 mapping 有两副面孔：**可写的那副**（JSON 源，进集群状态、进磁盘）与**可读的那副**（`MappingLookup`，给查询与解析用），两者靠一次解析建立对应关系。

分析器这一侧是三个名字而不是一个。`AnalysisRegistry` 定义了 `DEFAULT_ANALYZER_NAME`（字面量 `default`）、`DEFAULT_SEARCH_ANALYZER_NAME`（`default_search`）、`DEFAULT_SEARCH_QUOTED_ANALYZER_NAME`（`default_search_quoted`）。`IndexAnalyzers` 是接口，用 `AnalyzerType` 区分 `ANALYZER`、`NORMALIZER`、`WHITESPACE` 三类；`getDefaultSearchAnalyzer()` 的实现写明「If not set, this will return the default analyzer」——**索引分析与搜索分析可以不同，但默认会回退**。这条回退是整条链的关键：写入用索引分析器切词、查询用搜索分析器切词，两者不一致时召回会静默变差，所以框架给「不配就跟随」的默认，而不是逼每个字段配两遍。

文字字段还有第三个开关：`position_increment_gap`。`TextFieldMapper` 在 `buildFieldType` 里检查，一旦配了它而 `indexOptions` 低于 `DOCS_AND_FREQS_AND_POSITIONS`，直接抛「Cannot set position_increment_gap on field [...] without positions enabled」。原因很直白：这个参数的作用是把同一字段里相邻数组元素之间的位置号人为拉开，让跨元素的短语匹配失败；没有位置号可拉，配了就是空转，所以源码选择报错而不是静默忽略。

## 怎么实现的

第一跳在集群层。`MetadataMappingService.putMapping` 先跑 `isWholeRequestNoop(request)`，只分两个结果：`PreflightResult.Noop()` 直接回 `AcknowledgedResponse.TRUE`（**根本不提交集群状态更新任务**），`PreflightResult.NeedsUpdate(cache)` 才 `taskQueue.submitTask("put-mapping ...", new PutMappingClusterStateUpdateTask(...), ...)`。源码留了一条 TODO，承认当前粒度是「整个请求要么全 no-op 要么全提交」，而不是逐个索引筛。

第二跳在分片层。`MapperService.updateMapping` 拿到新旧 `IndexMetadata` 后先比 `getMappingVersion()`，相同即 return——**版本号是第一道闸**。真正解析时用 `mappingParser.parseToBuilder(type, MergeReason.MAPPING_RECOVERY, incomingMappingSource)`，注释解释了为什么用 `MAPPING_RECOVERY` 这个理由：主节点已经校验过这份 mapping，这里跳过字段名长度、嵌套字段数上限这类字段限制，也跳过 cluster feature 检查（那需要读集群状态，而这段代码跑在 cluster applier 线程上）。随后在 `synchronized (this)` 里整体替换 `this.mapper`、`this.mappingVersion`——**替换是原子的，读侧永远看到一份完整的树**。

第三跳是「这次更新到底有没有变」。`isNoOpUpdate` 把 update 也解析成 builder，用 `MergeReason.MAPPING_AUTO_UPDATE_PREFLIGHT` 合并，最后拿 `merged.builder().toCompressedXContent().equals(existing.mappingSource())` 判定。比较对象是**序列化后的压缩字节**而不是对象本身：mapping 的字段顺序在 JSON 里可能不同，但序列化后规范一致，于是「语义相同」不会因为书写顺序被误判成变更。这一步是动态 mapping 不打爆集群状态的前提。

分析器装配是 `AnalysisRegistry.build`：先分别建 char filter、tokenizer、token filter、analyzer、normalizer 五组工厂表，再进重载 `build` 组装成 `IndexAnalyzers`。自定义分析器走 `buildCustomAnalyzer`——tokenizer 一个、charFilters 一个列表、tokenFilters 一个列表，每项既可以是已注册的名字也可以是内联定义（`NameOrDefinition`）；normalizer 模式下额外要求每个 filter 实现 `NormalizingTokenFilterFactory`，否则抛「Custom normalizer may not use filter [...]」，因为 normalizer 不允许切词，只允许改写单个词元。

## 关键取舍

**源码事实：** `MapperService.updateMapping` 的第一句有效逻辑是 `if (currentIndexMetadata != null && currentIndexMetadata.getMappingVersion() == newIndexMetadata.getMappingVersion()) return;`，解析时用 `MergeReason.MAPPING_RECOVERY` 并在注释里列出被跳过的两类检查。`isNoOpUpdate` 的返回语句是 `merged.builder().toCompressedXContent().equals(existing.mappingSource())`。`MetadataMappingService.putMapping` 的 `switch (preflightResult)` 只有 `Noop` 与 `NeedsUpdate` 两枝，并带 TODO 说可以按索引过滤。`AnalysisRegistry` 里 `DEFAULT_ANALYZER_NAME = "default"`、`DEFAULT_SEARCH_ANALYZER_NAME = "default_search"`、`ANONYMOUS_COMPONENT_PREFIX = "__anonymous__"`。`TextFieldMapper` 的 `positionIncrementGap` 校验在 `indexOptions` 不足时抛 `IllegalArgumentException`。

**架构推论：** 版本号短路把「谁都没改」的更新挡在最外层，动态 mapping 高频写入时省掉整棵树的解析——**便宜的判定要放在最前面**。

**架构推论：** 用序列化字节相等判 no-op，等于承认「语义相等」不可判，只能退到「规范形态相等」——**可判定的近似好过不可判定的精确**。

**架构推论：** 主节点校验、数据节点只解析不校验，是把校验成本集中到一处，代价是**两侧对同一份 mapping 的信任不对称**，靠集群状态作契约。

**架构推论：** 索引分析器/搜索分析器分离并给默认回退，是把「慢一点但可能漏召回」的风险显式暴露——**默认值即隐含语义**。

**而有一处主核明显更强：** 主核 `engine/db/src/catalog/` 有 `catalog_write.c`、`catalog_load.c`、`catalog_lock.c`，表结构定义落在系统表里、加锁可见、可被 SQL 直接查到；Elasticsearch 的 mapping 只是集群状态里的一段 `CompressedXContent`，要看它得调 `_mapping` API，**没有「用查询语言审自己的 schema」这条路**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/mapper/MapperService.java` | `MapperService` | 每索引的 mapping 持有者与合并入口 |
| `server/src/main/java/org/elasticsearch/index/mapper/MapperService.java` | `updateMapping` | 按 mappingVersion 短路后整体替换 Mapper 树 |
| `server/src/main/java/org/elasticsearch/index/mapper/MapperService.java` | `isNoOpUpdate` | 用压缩序列化字节判等来判 no-op |
| `server/src/main/java/org/elasticsearch/index/mapper/MapperService.java` | `parseMapping` / `mappingLookup` | 解析入口与查询期快照出口 |
| `server/src/main/java/org/elasticsearch/index/mapper/DocumentMapper.java` | `DocumentMapper` / `DocumentParser` | 文档解析与字段级产出 |
| `server/src/main/java/org/elasticsearch/index/analysis/AnalysisRegistry.java` | `AnalysisRegistry` / `buildAnalyzerFactories` | 五类分析组件的工厂注册表 |
| `server/src/main/java/org/elasticsearch/index/analysis/AnalysisRegistry.java` | `buildCustomAnalyzer` | tokenizer + char filter + token filter 组装 |
| `server/src/main/java/org/elasticsearch/index/analysis/IndexAnalyzers.java` | `IndexAnalyzers` | 索引级分析器命名空间接口 |
| `server/src/main/java/org/elasticsearch/index/mapper/TextFieldMapper.java` | `TextFieldMapper` / `positionIncrementGap` / `searchAnalyzer` | 全文字段的分析器与位置间隔 |
| `server/src/main/java/org/elasticsearch/cluster/metadata/MetadataMappingService.java` | `MetadataMappingService` / `putMapping` | 集群层的 put-mapping 预检与任务提交 |

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)
- [Mapping 官方参考](https://www.elastic.co/guide/en/elasticsearch/reference/current/mapping.html)
- [Text analysis 官方参考](https://www.elastic.co/guide/en/elasticsearch/reference/current/analysis.html)
- [Lucene Analyzer 文档](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/analysis/Analyzer.html)

## 与主核 / AI 的关系

对照主核 `engine/db/`：schema 在那边是 catalog 系统表（`src/catalog/catalog.c` + `catalog_write.c`），在这边是集群状态里一段压缩 JSON。两者的差别不在表达力，而在**谁能审它**。

**其一，判定要分档。** 主核 `catalog_write.c` 写元数据时按页写并带 `H_LSN`；Elasticsearch 先用 `mappingVersion` 整数比较、再用压缩字节比较、最后才解析。**agent 处理「配置有没有变」时也该走这条阶梯**：先比版本号，再比规范化后的字节，最后才做语义解析。

**其二，规范化序列化是判等的地基。** `toCompressedXContent()` 让「同一语义、不同书写」落到同一串字节。agent 的 prompt/工具定义/schema 都应有一份规范化形态，否则缓存永远命中不了。

**其三，默认值就是契约。** `getDefaultSearchAnalyzer()` 不配就回退到索引分析器，这条回退写在接口 default 方法里而不是散在调用点。**agent 的可选参数要把回退路径写进接口**，而不是让每个调用点自己补 if。

**其四，校验要有唯一责任方。** 主节点校验、数据节点跳过字段限制，注释明确写出「那需要读集群状态，而这里在 applier 线程」。**agent 的多阶段流水线也要标清哪一步是唯一校验点**，其余步骤只做形状检查。

**而有一处主核明显更强：** 主核的 catalog 可以用 SQL 自查（`SELECT * FROM 系统表`），`catalog_lock.c` 还让并发可见；Elasticsearch 的 mapping 只有 `_mapping` 这一种读法，**没有「用搜索引擎自己审自己的 schema」这条闭环**。agent 记忆系统应当把 schema 做成可查询的一等数据，而不是配置文件里的字符串。
