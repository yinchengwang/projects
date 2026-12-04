---
project: elasticsearch
feature: lucene-codec-integration
title: 按字段分派的编解码格式
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/elasticsearch/index/codec/CodecService.java
    symbols: [CodecService, DEFAULT_CODEC, BEST_COMPRESSION_CODEC, createESDefaultCodec]
  - path: server/src/main/java/org/elasticsearch/index/codec/ElasticsearchCodec.java
    symbols: [ElasticsearchCodec, fieldInfosFormat, storedFieldsFormat, pointsFormat, perField]
  - path: server/src/main/java/org/elasticsearch/index/codec/PerFieldMapperCodec.java
    symbols: [PerFieldMapperCodec, getPostingsFormatForField, getDocValuesFormatForField, getKnnVectorsFormatForField]
  - path: server/src/main/java/org/elasticsearch/index/codec/PerFieldFormatSupplier.java
    symbols: [PerFieldFormatSupplier, internalGetPostingsFormatForField, DEFAULT_POSTINGS_FORMAT, useTSDBSyntheticId, ES812PostingsFormat]
  - path: server/src/main/java/org/elasticsearch/index/IndexModule.java
    symbols: [IndexModule, newIndexService]
---
## 一句话职责

`CodecService` 把 `index.codec` 的名字解析成一个 Lucene `Codec`，其中 `PerFieldMapperCodec` 再按字段名把 postings、doc values、knn vectors 三种格式分派到不同实现。

## 机制是什么

Lucene 的 codec 有十一个格式槽位（postings、doc values、stored fields、field infos、points、knn vectors、term vectors、live docs、compound、norms、segment info）。`ElasticsearchCodec` 的类注释把 Elasticsearch 的做法讲得很清楚：「Postings, doc values and knn vectors are chosen per field, falling back to whatever the Lucene codec would choose for that field. Field infos are shared across a shard's segments and validate synthetic ids, stored fields select their implementation per segment, and points size their BKD leaves from the data. The remaining formats come from the Lucene codec unchanged.」

所以这里的分层是**三档**：**逐字段**可变的只有三样（postings / doc values / knn vectors）；**逐段**可变的是 stored fields；**逐分片共享**的是 field infos；其余八个格式完全由 codec 名字决定、逐位不变。

名字为什么重要也写在注释里：「of the eleven formats a codec supplies only postings, doc values and knn vectors are `NamedSPI` and recorded per field. The name selects the other eight, so a codec whose name-selected formats differ from an existing one needs a name of its own.」——**名字是那八个不可分派格式的唯一标识**，所以新 codec 不能共用旧名字。

`CodecService` 维护一张名字到实例的表，五个内建名字：`DEFAULT_CODEC`（`default`）、`LEGACY_DEFAULT_CODEC`（`legacy_default`，注释标 `escape hatch`）、`BEST_COMPRESSION_CODEC`（`best_compression`）、`LEGACY_BEST_COMPRESSION_CODEC`（`legacy_best_compression`）、`LUCENE_DEFAULT_CODEC`（`lucene_default`，注释写「the raw unfiltered lucene default. useful for testing」）。`default` 与 `legacy_default` 指向**同一个实例**，注释只有一句「We can't remove this now」——这是纯粹的向后兼容债，被显式记录而不是悄悄留着。

## 怎么实现的

构造期先造三个变体。`createESDefaultCodec` 返回 `new PerFieldMapperCodec(Lucene104Codec.Mode.BEST_SPEED, ElasticsearchStoredFieldsFormat.Mode.LUCENE, ElasticsearchStoredFieldsFormat.Mode.LUCENE, mapperService, bigArrays, threadPool)`；`best_compression` 换 `Mode.ZSTD_BEST_COMPRESSION`；`legacy_best_compression` 把 Lucene 侧换成 `Mode.BEST_COMPRESSION`。三个参数里第一个管 Lucene 的压缩档、第二第三个分别管「新段用什么 stored fields」和「老段（无 mode 记录）按什么读」。注释解释第三个参数的必要性：「Segments named Elasticsearch96 that record no mode were written with Lucene stored fields.」

最后一步是给不含字段信息共享的 codec 套一层：`e.getValue().fieldInfosFormat() instanceof ElasticsearchFieldInfosFormat ? e.getValue() : new SharedFieldInfosCodec(e.getValue())`。理由是「A codec that does not share field infos gets a wrapper that does, under the codec's own name. Freshly written segments are read back through the instance that wrote them, so this reaches those reads.」——**共享是靠写它的那个实例传下去的**，所以包装必须发生在注册期而不是读取期。

`PerFieldMapperCodec` 自己只有三个重写方法，全部转发给 `PerFieldFormatSupplier`。这个类的构造函数里有一句断言值得单列：`assert Codec.forName(Lucene.LATEST_CODEC).getClass() == delegate.getClass()`，注释写「If the below assertion fails, it is a sign that Lucene released a new codec. You must create a copy of the current Elasticsearch codec that delegates to this new Lucene codec, and make PerFieldMapperCodec extend this new Elasticsearch codec.」——**Lucene 升级被做成一条会在测试期炸出来的断言**，而不是等到线上读到未知格式。

格式选择的实际逻辑在 `PerFieldFormatSupplier`。`getPostingsFormatForField` 的顺序是：TSD 合成 id 字段用 `syntheticIdPostingsFormat`，bloom filter 字段用 `bloomFilterPostingsFormat`，其余走 `internalGetPostingsFormatForField`——那里先看 mapper 是不是 `CompletionFieldMapper`（用 `Completion104`），再看是不是 `IdFieldMapper` 且索引创建版本落在 `ID_FIELD_USE_ES812_POSTINGS_FORMAT` 到 `ID_FIELD_USE_DEFAULT_POSTINGS_FORMAT` 之间，是就用 `ES812PostingsFormat`，否则用 `defaultPostingsFormat`。注释解释这个特例：默认 postings 格式在 merge 时对随机生成的 id 表现不好，出现过单个 merge 线程吃掉不成比例堆内存的报告。

`defaultPostingsFormat` 由 `getDefaultPostingsFormat` 决定：`IndexVersions.UPGRADE_TO_LUCENE_10_3_0` 之后的索引默认 `DEFAULT_POSTINGS_FORMAT`（即 `Lucene104PostingsFormat`），可用 `USE_ES_812_POSTINGS_FORMAT` 切回；更老的索引一律 `ES812PostingsFormat`——那条注释写着「our own posting format using PFOR, used for logsdb and tsdb indices by default」。

`getDocValuesFormatForField` 是四档瀑布：TSD 合成 id → `idBloomFilterDocValuesFormat`；列存字段（`columnarFields.stores(field)` 为真）→ `columnarDocValuesFormat`；TSD doc values 字段 → id 字段走 `idRandomAccessDocValuesFormat` 否则走 `tsdbDocValuesFormat`；其余 `Lucene90DocValuesFormat`。`getKnnVectorsFormatForField` 只问一件事：这个字段的 mapper 是不是 `DenseVectorFieldMapper`，是就交给它按自己的参数挑，否则用索引级默认。

## 关键取舍

**源码事实：** `CodecService` 里 `DEFAULT_CODEC`、`LEGACY_DEFAULT_CODEC`、`BEST_COMPRESSION_CODEC`、`LEGACY_BEST_COMPRESSION_CODEC`、`LUCENE_DEFAULT_CODEC` 五个常量，`legacy_default` 与 `default` 放进同一个实例并注「We can't remove this now」。`ElasticsearchCodec` 里只有 `postingsFormat`、`docValuesFormat`、`knnVectorsFormat` 三个 `PerField*Format` 匿名子类，`pointsFormat()` 直接返回 `Elasticsearch900AdaptivePointsFormat.INSTANCE`。`PerFieldFormatSupplier` 的 `DEFAULT_POSTINGS_FORMAT` 是 `new Lucene104PostingsFormat()`，`internalGetPostingsFormatForField` 里对 `IdFieldMapper` 的版本区间判断带一段关于 merge 期堆内存的注释。`EngineConfig.INDEX_CODEC_SETTING` 的校验器只放行上述五个名字与 `Codec.availableCodecs()` 里的名字。

**架构推论：** 只有三种格式逐字段分派，是**刻意收窄**——分派要按字段名查 mapper，字段数上百时这是每条写路径上的开销；其余八个格式逐位同构，才能让「同一个 codec 名字 = 同一个可读格式」。

**架构推论：** 名字即契约。`EngineConfig` 的校验器先比对五个白名单、再问 `Codec.availableCodecs()`，等于承认「允许第三方 codec 但不保证其分派语义」——**开放的边界要写在校验器里**。

**架构推论：** `legacy_default` 与 `default` 共用一个实例、注释只留一句不能删，这是把技术债显式化。它同时保证了老段的读取路径永远存在——**读兼容不是功能，是负债，但必须挂账**。

**架构推论：** 对 `IdFieldMapper` 按索引创建版本给不同 postings 格式，说明格式选择有**历史维度**：不是「现在最优」，而是「这个索引创建时最优」。

**而有一处主核明显更强：** 主核 `engine/db/src/spi/index_am.h` 把加速结构做成带 `caps` 位的能力协商（`IX_CAP_SEARCH` / `IX_CAP_RANGE` / `IX_CAP_KNN` / `IX_CAP_UNIQUE`），能力不足返回 `E_NOTSUP` 让优化器退回全表扫描，且注释明说「能力协商靠返回值，不靠类型判断」。Elasticsearch 这边 `getPostingsFormatForField` 靠 `instanceof` 逐类型判，新增一个特殊字段就要改这个瀑布——**主核那套是可扩展的，这边是闭集**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/codec/CodecService.java` | `CodecService` | 名字到 codec 实例的注册表 |
| `server/src/main/java/org/elasticsearch/index/codec/CodecService.java` | `DEFAULT_CODEC` / `BEST_COMPRESSION_CODEC` | 内建 codec 名字常量 |
| `server/src/main/java/org/elasticsearch/index/codec/CodecService.java` | `createESDefaultCodec` | 默认 codec 的工厂方法 |
| `server/src/main/java/org/elasticsearch/index/codec/ElasticsearchCodec.java` | `ElasticsearchCodec` | 十一个格式槽位的覆写骨架 |
| `server/src/main/java/org/elasticsearch/index/codec/ElasticsearchCodec.java` | `fieldInfosFormat` / `storedFieldsFormat` / `pointsFormat` | 逐分片 / 逐段 / 自适应三档 |
| `server/src/main/java/org/elasticsearch/index/codec/ElasticsearchCodec.java` | `perField` | 委托 codec 必须支持逐字段分派的断言 |
| `server/src/main/java/org/elasticsearch/index/codec/PerFieldMapperCodec.java` | `PerFieldMapperCodec` | Elasticsearch 写入用的 codec |
| `server/src/main/java/org/elasticsearch/index/codec/PerFieldMapperCodec.java` | `getPostingsFormatForField` / `getDocValuesFormatForField` / `getKnnVectorsFormatForField` | 三条分派入口 |
| `server/src/main/java/org/elasticsearch/index/codec/PerFieldFormatSupplier.java` | `PerFieldFormatSupplier` / `internalGetPostingsFormatForField` | 默认格式与特例格式的选择 |
| `server/src/main/java/org/elasticsearch/index/codec/PerFieldFormatSupplier.java` | `DEFAULT_POSTINGS_FORMAT` / `ES812PostingsFormat` / `useTSDBSyntheticId` | 默认 postings、旧格式与 TSD 特例 |
| `server/src/main/java/org/elasticsearch/index/IndexModule.java` | `IndexModule` / `newIndexService` | 索引级装配入口 |

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)
- [index.codec 索引设置](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules.html)
- [Lucene Codec API](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/codecs/Codec.html)
- [Lucene PerFieldPostingsFormat](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/codecs/perfield/PerFieldPostingsFormat.html)

## 与主核 / AI 的关系

主核 `engine/db/` 的加速结构是 SPI 插件（`src/spi/index_am.h` + `src/spi/registry.c`），Elasticsearch 的格式分派是 codec 名字 + mapper 类型。两者都在回答「同一个逻辑字段，物理格式怎么定」，但答法相反。

**其一，能力协商优于类型判断。** 主核靠 `caps` 位与 `E_NOTSUP` 返回值让优化器退化；Elasticsearch 靠 `instanceof CompletionFieldMapper` / `instanceof IdFieldMapper` 逐类型判。**agent 的工具选择也该走能力位**：先问「这个工具能不能做 X」，而不是「它是不是那个类」。

**其二，名字要能承载格式契约。** `ElasticsearchCodec` 的注释明确说八个格式由名字选定，所以格式变了必须换名字。**agent 的缓存键、模型版本、索引名都该带「格式世代」**，否则新旧数据混读必错。

**其三，历史维度是真实存在的维度。** `internalGetPostingsFormatForField` 按索引创建版本给不同格式，`getDefaultPostingsFormat` 也按 `UPGRADE_TO_LUCENE_10_3_0` 分流。**agent 处理存量数据要按「当初创建时」的参数处理**，不能一律按最新默认。

**其四，把升级失败前移成断言。** `PerFieldMapperCodec` 构造期就断言委托 codec 是最新 Lucene codec，注释直接给出修法。**agent 的插件/工具加载也该有「契约版本断言」**，早炸比晚炸便宜。

**而有一处主核明显更强：** 主核 `src/spi/registry.c` 让新模态注册即插即用，优化器不需要认识它；Elasticsearch 新增一种特殊字段必须在 `PerFieldFormatSupplier` 里加一个分支。**agent 的可扩展性应当落在注册表，而不是落在 if 链**。
