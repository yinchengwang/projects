---
project: janusgraph
feature: index-selection-mixed
title: 复合索引与混合索引的选择和写入
page_type: feature
schema_version: 1
refs:
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/query/index/ThresholdBasedIndexSelectionStrategy.java
    symbols: [ThresholdBasedIndexSelectionStrategy, INDEX_SELECT_BRUTE_FORCE_THRESHOLD, BruteForceIndexSelectionStrategy, ApproximateIndexSelectionStrategy]
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/database/IndexSerializer.java
    symbols: [IndexSerializer, getCompositeIndexUpdate, getMixedIndexUpdate]
  - path: janusgraph-es/src/main/java/org/janusgraph/diskstorage/es/ElasticSearchIndex.java
    symbols: [ElasticSearchIndex, ELASTICSEARCH_NS, STRING_MAPPING_SUFFIX]
  - path: janusgraph-lucene/src/main/java/org/janusgraph/diskstorage/lucene/LuceneIndex.java
    symbols: [LuceneIndex, IndexWriter, IndexSearcher]
---
## 一句话职责

在候选索引中选出覆盖查询条件的最优组合，把图变更编码成索引更新，并分发给 Elasticsearch/Lucene 等外部索引后端。

## 机制是什么

JanusGraph 有两类索引。**复合索引（composite index）**存在图自己的 `graphindex` 存储里，key 是属性值的编码，value 是顶点 ID——本质是「属性到顶点的倒排表」，适合精确匹配且不需要外部服务。**混合索引（mixed index）**存在外部索引后端（ES/Lucene/Solr），支持全文、范围、地理等丰富条件，但写入是异步/分布式的。

**选择索引是一个集合覆盖问题。** `ThresholdBasedIndexSelectionStrategy` 的类注释与 `ConfigOption` 描述直说：「Selecting optimal indexes for a query is a NP-complete set cover problem.」所以它做了双策略：候选数 ≤ 阈值（默认 10，`INDEX_SELECT_BRUTE_FORCE_THRESHOLD`）时用 `BruteForceIndexSelectionStrategy`，否则用 `ApproximateIndexSelectionStrategy`。`BruteForceIndexSelectionStrategy.selectIndices` 用 `new PowerSet<>(indexCandidates)` 枚举所有非空子集，对每个 `IndexCandidateGroup` 比较，选覆盖最多条件、分数最高的组合——指数复杂度但结果最优。**这是「小问题求精确解、大问题求近似解」的教科书式实现。**

## 怎么实现的

**候选评分与排序感知。** `BruteForceIndexSelectionStrategy` 先 `createIndexCandidate` 验证并 `calculateIndexCandidateScore`，最后按 score 降序排出 `bestIndexes`；`isSorted` 取决于第一个索引是否 mixed 且 `IndexSelectionUtil.indexCoversOrder(...)` 成立——**只有第一个子查询的排序能被利用**，这与 `QueryProcessor` 的归并器只认有序输入相吻合。

**写入侧把一条图变更拆成两类索引更新。** `IndexSerializer.getCompositeIndexUpdate` 与 `getMixedIndexUpdate` 分别构造复合索引的行Mutation和混合索引的 `IndexEntry`。它会检查 `indexAppliesTo` / `indexMatch` / `indexMatches` 等条件，只有元素满足索引定义（如 `SchemaStatus.ENABLED`、属性存在）才生成更新。复合索引走 `graphindex` 存储，跟图事务一起提交；混合索引走 `IndexTransaction`，由 `BackendTransaction.commitIndexes()` 分散提交。

**Elasticsearch 实现是一整套映射系统。** `ElasticSearchIndex` 实现了 `IndexProvider`，`ELASTICSEARCH_NS` 是配置命名空间，`STRING_MAPPING_SUFFIX = "__STRING"` 解决「同一字段既做精确匹配又做全文」的映射冲突——ES 的 text 字段无法精确排序，所以额外生成一个 `.keyword` 风格的字符串字段。它支持 ES 6/7/8/9 的 compat 层（`AbstractESCompat`、`ES6Compat`…）、REST 客户端、bulk 写入、point-in-time 分页（`ElasticSearchPagingMode` / `ElasticSearchPointInTime`）。

**Lucene 是本地索引。** `LuceneIndex` 用 `FSDirectory` + `IndexWriter` + `IndexSearcher`，支持 `IntPoint`/`LongPoint`/`DoublePoint` 的数值范围、`PrefixTreeStrategy` 的地理查询、`TextField`/`StringField` 的文本区分。`IndexFeatures` 决定哪些条件能下推给哪个后端。

## 关键取舍

**源码事实：** `INDEX_SELECT_BRUTE_FORCE_THRESHOLD` 注释写「NP-complete set cover problem」、默认阈值 10；`BruteForceIndexSelectionStrategy` 用 `new PowerSet<>(indexCandidates)` 枚举、`isSorted` 只取第一个索引；`IndexSerializer` 有 `getCompositeIndexUpdate` / `getMixedIndexUpdate`；`ElasticSearchIndex` 实现 `IndexProvider`、`STRING_MAPPING_SUFFIX = "__STRING"`、配置在 `ELASTICSEARCH_NS`；`LuceneIndex` 用 `IndexWriter` / `IndexSearcher`。

**架构推论：** **索引选择是 NP 难，所以「阈值切换」比「单一算法」更实用。** 小候选集精确、大候选集近似，避免指数爆炸。

**架构推论：** **只有第一个子查询的排序可利用**，这把「排序感知」限制成了线性顺序问题，和归并器实现一致。

**架构推论：** **复合索引与混合索引的提交路径不同**，前者随图事务原子提交，后者分散提交——必然需要事后修复作业。

**架构推论：** **映射后缀 `__STRING` 是对外部索引能力不足的补偿**，说明「后端数据模型与图语义不完全匹配」时需要显式适配层。

**而有一处主核明显更强：** 主核 `engine/db/` 的 `index/btree.c` 是**单一、自持的 B-tree**，索引与 heap 在同一事务/WAL 下原子更新，不存在「索引与数据不一致」的窗口；JanusGraph 的混合索引由 ES/Lucene 独立提交，源码里有 `IndexRepairJob`、`MixedIndexStaleEntryRemover` 等专门作业修复失配。**主核用单一索引实现换来了原子性，JanusGraph 用外部索引换来了全文/地理能力，代价是最终一致。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/query/index/ThresholdBasedIndexSelectionStrategy.java` | `ThresholdBasedIndexSelectionStrategy` | 双策略索引选择器 |
| 同上 | `INDEX_SELECT_BRUTE_FORCE_THRESHOLD` | 精确/近似算法切换阈值 |
| 同上 | `BruteForceIndexSelectionStrategy` / `ApproximateIndexSelectionStrategy` | 两种选索引算法 |
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/database/IndexSerializer.java` | `IndexSerializer` | 图变更到索引更新的编码 |
| 同上 | `getCompositeIndexUpdate` / `getMixedIndexUpdate` | 两类索引更新 |
| `janusgraph-es/src/main/java/org/janusgraph/diskstorage/es/ElasticSearchIndex.java` | `ElasticSearchIndex` | ES 混合索引实现 |
| `janusgraph-lucene/src/main/java/org/janusgraph/diskstorage/lucene/LuceneIndex.java` | `LuceneIndex` | 本地 Lucene 混合索引 |

## 参考

- [JanusGraph 索引文档](https://docs.janusgraph.org/schema/index-management/index-performance/)
- [ElasticSearch 官网](https://www.elastic.co/elasticsearch/)
- [Apache Lucene 官网](https://lucene.apache.org/)

## 与主核 / AI 的关系

**其一，NP 难问题用阈值切换 vs 单一成本模型。** 主核 `query/planner.c` 用成本估算选路径；JanusGraph 用集合覆盖 + 阈值切换。

**其二，混合索引异步 vs B-tree 原子。** 主核 `index/btree.c` 与 heap 同事务；JanusGraph 的 ES/Lucene 独立提交。

**其三，映射补偿 vs 统一元组。** `__STRING` 后缀解决 text 字段不能精确排序；主核用统一 `DbValue` 无需适配。

**其四，修复作业 vs WAL 回放。** JanusGraph 用 `IndexRepairJob` 事后修复；主核靠 WAL 重放保持一致。

对 agent 工程有五条启示：

**一，NP 难的选择问题设阈值切换**，小问题精确、大问题近似。

**二，外部索引与源数据分离要配修复任务**，不要假设永远一致。

**三，后端映射缺口要显式补偿**，如 `__STRING` 后缀。

**四，排序能力要参与选择**，不只是覆盖率。

**五，索引定义要带状态（ENABLED 等）**，便于灰度与重建。
