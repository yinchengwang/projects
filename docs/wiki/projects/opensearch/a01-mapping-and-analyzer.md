---
project: opensearch
feature: mapping-and-analyzer
title: 映射合并与分析器装配
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/opensearch/index/mapper/MapperService.java
    symbols: [MapperService, internalMerge, MergeReason, updateMapping, MAPPING_UPDATE_PREFLIGHT, SINGLE_MAPPING_NAME]
  - path: server/src/main/java/org/opensearch/index/mapper/Mapping.java
    symbols: [Mapping, mergedMetadataMappers, INDEX_TEMPLATE]
  - path: server/src/main/java/org/opensearch/index/mapper/DocumentMapper.java
    symbols: [DocumentMapper, validate, merge]
  - path: server/src/main/java/org/opensearch/index/analysis/AnalysisRegistry.java
    symbols: [AnalysisRegistry, buildCustomAnalyzer, DEFAULT_ANALYZER_NAME, build]
  - path: server/src/main/java/org/opensearch/index/analysis/IndexAnalyzers.java
    symbols: [IndexAnalyzers, getDefaultSearchAnalyzer]
  - path: server/src/main/java/org/opensearch/index/mapper/TextFieldMapper.java
    symbols: [TextFieldMapper, positionIncrementGap, searchAnalyzer]
  - path: server/src/main/java/org/opensearch/cluster/metadata/MetadataMappingService.java
    symbols: [MetadataMappingService, putMapping]
---
## 一句话职责

把一个分片上的 JSON mapping 变成一棵可校验的 `DocumentMapper` 树，并把 char_filter / tokenizer / token_filter / normalizer 装配成这个索引专属的分析器表。

## 机制是什么

**映射不是「覆盖」，是「合并」，而合并语义由 `MergeReason` 决定。** `MapperService.MergeReason` 只有四个值，注释写得极简：`MAPPING_UPDATE_PREFLIGHT`（发往 cluster-manager 前的预检）、`MAPPING_UPDATE`（建或改映射）、`INDEX_TEMPLATE`（来自可组合索引模板）、`MAPPING_RECOVERY`（重启 / 分片搬迁 / 运维后的恢复）。同一个 merge 入口，三种语义分叉：模板合并允许「新定义整块覆盖 + `_meta` 深合并」，普通更新只替换 `_meta`，恢复路径**跳过字段数上限校验**。

**索引只有一个 mapping 类型，名字硬编码为 `_doc`。** `SINGLE_MAPPING_NAME = "_doc"`，`validateTypeName` 拒绝空名、超过 255 字符、以 `_` 开头（除 `_doc`）、含 `#` / `,` / 以 `.` 开头的类型名。`internalMerge` 里一旦发现超过一个 entry 就抛 `Cannot put multiple mappings`。

**上限是一组动态 setting，不是常量。** `MapperService` 声明的默认值：nested_fields 50、nested_objects 10000、total_fields 1000、`dynamic_properties.lucene_field.limit` 10000（注释解释它管的是 **Lucene 字段**、与 mapping 字段分开计账，因为「Lucene fields are cheaper, but they are still not free」）、depth 20、field_name_length 50000。后两者还带验证器，要求值不超过 JVM 级 `XContentConstraints` 上限，否则解析阶段就会炸。

**分析器是「注册表 + 每索引装配」两层。** `AnalysisRegistry` 持有全局注册的 provider；`build(IndexSettings)` 一次产出五个工厂表（char_filter / tokenizer / token_filter / analyzer / normalizer），再合成 `IndexAnalyzers`。三个内置名字是常量：`default`、`default_search`、`default_search_quoted`，`IndexAnalyzers.getDefaultSearchAnalyzer()` 取第二个。

**写入口有两个方向。** 索引侧 `MapperService.updateMapping` 从集群状态（`IndexMetadata`）拉；集群侧 `MetadataMappingService.putMapping` 提交状态更新任务，中间用 mapping version 做幂等。

## 怎么实现的

`updateMapping` 的第一段就是幂等短路：`currentIndexMetadata.getMappingVersion() == newIndexMetadata.getMappingVersion()` 时只做断言校验然后 `return false`，不动本地 mapper。版本不同才走 `internalMerge(newIndexMetadata, MergeReason.MAPPING_RECOVERY)`，失败时打 warn 并原样抛出。

`internalMerge(DocumentMapper, MergeReason)` 是唯一真正改状态的方法，`synchronized`。顺序值得抄：先算新 mapper（`oldMapper.merge(mapper.mapping(), reason)`，没有旧的就直接用新的），再 `newMapper.root().fixRedundantIncludes()` 去掉祖先类型里重复 include 的字段，再 `newMapper.validate(indexSettings, reason != MergeReason.MAPPING_RECOVERY)` —— 第二个参数就是「要不要查上限」，恢复路径传 false，理由是数据已经在盘上，再拦也救不回来，只会让分片起不来。然后有一个关键分支：`reason == MAPPING_UPDATE_PREFLIGHT` 直接返回结果、**不写 `this.mapper`**，这样预检失败不会污染分片本地状态。最后才提交、断言可序列化、重建 composite 字段查找表。

`Mapping.merge` 把「哪些东西整块替换」写成了显式条件。metadata mapper 是 `_id` / `_routing` / `_source` 这类内建字段：`mergeInto == null || reason == INDEX_TEMPLATE` 时直接取新值，否则调 `mergeInto.merge(...)` 逐项合。`_meta` 更微妙——`mergeWith.meta == null` 保留旧值；`meta == null || reason != INDEX_TEMPLATE` 用新值完全替换；只有模板合并才 `XContentHelper.mergeDefaults` 做深合并。`DocumentMapper.merge` 本身只有两行：拿到合并后的 `Mapping`，返回 `new DocumentMapper(mapperService, merged, this.version + 1L)` —— 版本号自增就是「重写了一遍」。

分析器装配里有两条硬约束。其一，`buildCustomAnalyzer` 的 `normalizer` 分支会检查每个 filter 是否为 `NormalizingTokenFilterFactory`，不是就抛 `Custom normalizer may not use filter [...]` —— normalizer 不产生 token 流，只能用逐字符规整的 filter。其二，factory 要通过 `getChainAwareTokenFilterFactory` 拿到链上下文（前置 tokenizer、已建好的 char filter 与前序 filter），因为同义词、`condition` 之类的 filter 需要知道邻居。产物统一 `produceAnalyzer("__custom__", ...)`，scope 是 `GLOBAL`，名字是占位符。

`TextFieldMapper` 把分析器拆成三个而不是两个：`analyzers.indexAnalyzer`、`analyzers.searchAnalyzer`、`analyzers.searchQuoteAnalyzer`（短语/引号查询用第三套）。`buildFieldType` 里若 `position_increment_gap` 设了值，三个都会被包成 `new NamedAnalyzer(analyzer, positionIncrementGap.get())`；这个间隔让多值字段的各值不会在位置空间里连成一片，短语查询因此不会跨值误配。`TextSearchInfo` 只带走后两个（search / searchQuote），检索期拿不到 index 分析器——**「写入用 ngram、查询用 standard」之所以成立，靠的就是这个拆分**。

## 关键取舍

**源码事实：** `MergeReason` 的四个枚举值各自带注释（预检、更新、模板、恢复）；`internalMerge` 的 `newMapper.validate(indexSettings, reason != MergeReason.MAPPING_RECOVERY)`；`Mapping.merge` 里 `mergeInto == null || reason == MergeReason.INDEX_TEMPLATE` 与 `XContentHelper.mergeDefaults` 的模板分支；`INDEX_MAPPING_DYNAMIC_PROPERTIES_LUCENE_FIELD_LIMIT_SETTING` 的注释「Unlike OpenSearch mapping fields, Lucene fields are cheaper, but they are still not free—especially when doc values are enabled」；`AnalysisRegistry.buildCustomAnalyzer` 的 `Custom normalizer may not use filter`；`INDEX_MAPPER_DYNAMIC_SETTING` 已被标记 `@Deprecated`。

**架构推论：** 「一份 mapping、四种合并语义」是把「谁在写」与「写什么」解耦的代价最小方案：不用为模板 / 恢复 / 更新各写一套合并器，但每个分支都要在注释里交代清楚，否则下一个人一定会踩「模板为什么把 `_meta` 深合并了」。

**架构推论：** 上限放在 setting 层而不是代码常量，意味着「同一份 mapping 在不同集群上可能一个能写一个不能写」；而验证器把上界锁到 JVM 级 XContent 限制，说明这些上限不能靠调大解决，必须改系统属性。

**架构推论：** 预检分支不提交状态，是典型的「两段式写」：先算结果给调用方看，再由调用方决定是否真提交。这让 cluster-manager 侧可以在不持有本地 mapper 的情况下判断「这次 mapping 更新会不会失败」。

**而有一处主核明显更强：** 主核 `engine/db/` 的 catalog 是可查询的系统目录（表、列类型、索引、依赖关系、统计都在里面，且能被 SQL 读到），而 OpenSearch 的 mapping 只能通过 `_mapping` API 按索引取一份 JSON，没有「跨索引的字段血缘视图」，也没有「这个字段被哪些模板 / 别名 / 复合字段引用」的反查。排查「为什么这个字段类型变了」时，OpenSearch 只能靠 `_field_caps` 与日志，主核可以直接 join 系统目录。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `index/mapper/MapperService.java` | `internalMerge` | 唯一改本地 mapper 的同步入口 |
| `index/mapper/MapperService.java` | `MergeReason` | 四种合并语义的枚举 |
| `index/mapper/Mapping.java` | `mergedMetadataMappers` | 内建字段的「替换 / 合并」分叉点 |
| `index/mapper/DocumentMapper.java` | `DocumentMapper.merge` | 合并后版本号自增 |
| `index/analysis/AnalysisRegistry.java` | `buildCustomAnalyzer` | 自定义分析器装配 + normalizer 约束 |
| `index/analysis/IndexAnalyzers.java` | `getDefaultSearchAnalyzer` | 每索引三套默认分析器 |
| `cluster/metadata/MetadataMappingService.java` | `putMapping` | 集群状态侧的写入口 |

## 参考

- [OpenSearch 官方文档：Mapping](https://docs.opensearch.org/latest/mappings/)
- [OpenSearch 官方文档：Analyzers](https://docs.opensearch.org/latest/analyzers/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)
- [Lucene 的 Analyzer 与 TokenStream 设计](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/analysis/package-summary.html)

## 与主核 / AI 的关系

对照主核 `engine/db/`：主核的表结构变更走 catalog 事务（`catalog_write.c` + `catalog_load.c`，变更是 WAL 里的一条记录，重放即可），OpenSearch 的 mapping 变更走集群状态（一次 publish 广播到所有节点，节点各自 `internalMerge` 重建）。主核的 `catalog` 有 `catalog_stats.c` 维护统计，OpenSearch 的 mapping 没有统计面，只有 `_field_caps` 现算。

对 agent 工程的启示：其一，**给「同一操作的不同触发源」显式建模**（`MergeReason` 这种枚举比一串布尔参数可靠得多，agent 读代码时能一眼看出分支意图）；其二，**预检路径必须与提交路径分离**，否则一次失败的 dry-run 会留下脏状态；其三，**上限要做成可查询的配置并带验证器**，让 agent 能自证「我这次写入不会因为 1000 字段上限失败」；其四，**把「内建字段」与「用户字段」的合并规则写进代码而非文档**（`Mapping.merge` 的 `mergeInto == null` 分支就是规则本身）；其五，**分析器这种「注册 + 装配」两层的结构**，让 agent 可以先查注册表再装配，避免「名字拼错只在运行时炸」。
