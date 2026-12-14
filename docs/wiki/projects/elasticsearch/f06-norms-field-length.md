---
project: elasticsearch
feature: norms-field-length
title: Norms 与字段长度：评分里的归一化因子
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/mapper/TextParams.java
    symbols: [TextParams, buildFieldType, toIndexOptions, setOmitNorms, setTermVectorParams]
  - path: server/src/main/java/org/elasticsearch/index/mapper/TextFieldMapper.java
    symbols: [TextFieldMapper, normsParam, DISABLE_NORMS_BY_DEFAULT_FOR_LOGSDB_AND_TSDB, isColumnar, isSearchOptimizedColumnar]
  - path: server/src/main/java/org/elasticsearch/index/mapper/TextSearchInfo.java
    symbols: [TextSearchInfo, hasNorms, hasPositions, hasOffsets, luceneFieldType]
  - path: server/src/main/java/org/elasticsearch/index/mapper/KeywordFieldMapper.java
    symbols: [KeywordFieldMapper, hasNorms, setOmitNorms]
  - path: server/src/main/java/org/elasticsearch/index/similarity/SimilarityService.java
    symbols: [SimilarityService, similarity, PerFieldSimilarity, get, NonZeroNormSimilarity, defaultSimilarity]
  - path: server/src/main/java/org/elasticsearch/index/similarity/NonZeroNormSimilarity.java
    symbols: [NonZeroNormSimilarity, computeNorm, WARN_INTERVAL_NANOS, shouldWarn, getDelegate]
  - path: server/src/main/java/org/elasticsearch/index/store/LuceneFilesExtensions.java
    symbols: [LuceneFilesExtensions, NVD, NVM]
  - path: server/src/main/java/org/elasticsearch/index/mapper/ReanalyzingTextQuery.java
    symbols: [ReanalyzingTextQuery, getNormValues, getNormValue, ReanalyzingScorer]
---

# Norms 与字段长度：评分里的归一化因子

## 先讲个场景

两篇文档都含关键词 "elasticsearch"：一篇是 200 字的短文，标题里出现一次；另一篇是 2 万字的长文，正文里出现十次。如果只看词频，长文会被判为更相关——但用户多半想要那篇短文。Norms 就是为每个字段的每篇文档保存一个"长度归一化因子"，让评分在同一字段的文档长度之间做折算：短文档里的一次命中，权重高于长文档里的一次命中。它在写入时按字段长度算出来、编码成一个字节（Lucene 的 norms 编码）存进 `.nvd`，查询时由相似度函数读出来参与打分。

ES 里的 Norms 不是简单的开关。`TextFieldMapper` 在 LogsDB/TSDB 这类列式索引里默认关闭 norms，在普通索引里默认开启；`KeywordFieldMapper` 默认不开；相似度函数若对非空字段算出 0，`NonZeroNormSimilarity` 会把它钳到 1 以免段损坏。理解"norms 是一个按 doc id 排列的字节数组 + 一个逐字段的开关 + 一层相似度包装"，是诊断评分异常的第一步。

## 一句话职责

Norms 为每个文档的每个字段保存一个长度归一化字节，写入时由 `Similarity.computeNorm` 算出并存进 `.nvd`，查询时由相似度函数的 `SimScorer` 读出参与打分；`TextParams.buildFieldType` 用 `setOmitNorms(!hasNorms)` 把它接入 Lucene，列式索引默认关闭它。

## 机制是什么

### Norms 与 DocValues 都是按文档号排列，但内容不同

`LuceneFilesExtensions.NVD("nvd", "Norms", false, true)` 是 norms 数据文件，`NVM("nvm", "Norms Metadata", true, false)` 是元数据。注意 `NVD` 的 mmap 标志是 `true`，注释写明 norms "typically performance-sensitive and hot in the page cache"，所以用内存映射加速。与 `.dvd`（DocValues 数据）一样，norms 按 doc id 顺序排列；区别是 norms 每文档每字段只有一个字节的编码值，DocValues 可以是数值、排序集合或二进制 payload。

### 字段类型的 norms 开关落在 omitNorms

Lucene 的 `FieldType` 用 `omitNorms` 表示"不存 norms"。ES 的 `TextParams.buildFieldType` 里只有一行相关代码：`ft.setOmitNorms(norms.get() == false)`——传进来的 `norms` 布尔为真时，`omitNorms` 设为 false，也就是**存** norms。同时 `ft.setTokenized(true)` 与 `ft.setIndexOptions(toIndexOptions(...))` 一起定下字段的索引形态。`TextSearchInfo.hasNorms()` 反过来读：`return luceneFieldType.omitNorms() == false`。这一对方法把"用户配置的 norms 开关"与"Lucene 字段属性"接起来。

### text 字段在列式索引里默认关闭

`TextFieldMapper.Builder` 里 `norms` 是 `Parameter.normsParam(...)` 带一个默认值 Supplier。当索引版本不低于 `DISABLE_NORMS_BY_DEFAULT_FOR_LOGSDB_AND_TSDB` 时，默认值由索引模式决定：`indexMode == null || indexMode.isColumnar() == false || indexMode.isSearchOptimizedColumnar()` 为真才返回 true。也就是说 LogsDB/TSDB 这类列式模式默认关 norms，除非它是"搜索优化"的列式模式；注释说明这是为了兼容——老索引历史上无论什么模式都默认开。普通索引走 `return true`，与历史一致。

### keyword 字段默认不开 norms

`KeywordFieldMapper` 里有两处 `ft.setOmitNorms(true)`，以及 `private final Parameter<Boolean> hasNorms = Parameter.normsParam(false)`。keyword 用于精确匹配与聚合，不做相关性评分，所以 norms 没有意义；`hasNorms` 参数让用户显式开启，但默认值 false。这与 text 字段形成对照：前者默认关、可显式开，后者在普通索引里默认开、在列式索引里默认关。

### 相似度函数决定字节怎么算、怎么读

写入时 Lucene 调 `Similarity.computeNorm(FieldInvertState)`，它拿到字段长度、boost、重叠 token 数等，返回一个 long（BM25 会把长度折算成一个字节编码）。查询时 `Similarity.scorer(...)` 返回的 `SimScorer` 接收 norms 值参与打分。`SimilarityService.similarity(fieldTypeLookup)` 返回 `PerFieldSimilarity`——一个 `PerFieldSimilarityWrapper`，`get(name)` 先按字段名找 `MappedFieldType` 的自定义相似度，找不到用默认，再统一包一层 `NonZeroNormSimilarity`。

### 零 norms 会让段损坏

`NonZeroNormSimilarity` 的类注释详细描述了一个真实故障：Lucene 保留 norm `0` 表示"字段不存在"，相似度若对非空字段返回 0，`IndexingChain.PerField.finish` 会抛 `IllegalStateException`；这个异常在 `processDocument` 的 finally 之前逃逸，导致 `StoredFieldsConsumer.finishDocument` 没跑，行存帧保持打开，writer 的文档计数失同步，最后 flush 报 "Wrote N docs, finish called with numDocs=M"，分片损坏。包装器把 0 钳到 1——最小合法编码，等效于最短字段长度——并做每分钟一次的限流告警。

<figure class="wiki-viz" data-viz="es-norms-byte-layout" data-kind="struct-layout" data-title="norms 按文档号排列的字节布局与 nvd/nvm 文件"></figure>

## 数据结构长什么样

### 每文档一个字节的编码数组

Lucene 的 norms 把浮点长度因子编码进一个字节：4 位指数、3 位尾数，加上符号位。ES 不直接操作这些位，而是通过 `Similarity.computeNorm` 把 `FieldInvertState` 折算成 long，再由 Lucene 编码。`NonZeroNormSimilarity.computeNorm` 先看 delegate 的返回值，为 0 时钳到 1，否则原样返回。这意味着 ES 层能看到的是"归一化之前的 long"，真正的单字节编码在 Lucene 里完成。

### 文件与标志

| 文件 | 扩展名 | 内容 | mmap |
|---|---|---|---|
| Norms | `.nvd` | 按 doc id 排列的编码字节 | 是 |
| Norms Metadata | `.nvm` | 段内有哪些字段的 norms、偏移 | 否 |

`NVD` 的 `mmap=true` 注释与 `DVD` 一样：性能敏感、页缓存热点。这与 Stored Fields 的 `FDT=false` 形成对照——行存随机读不走 mmap，norms 打分时按 doc id 高频随机读，走 mmap。

### fieldType 上的三个相关属性

`TextSearchInfo` 里有三个派生查询能力的方法：`hasPositions()` 看 `indexOptions >= DOCS_AND_FREQS_AND_POSITIONS`，`hasOffsets()` 看是否到 `..._AND_OFFSETS`，`hasNorms()` 看 `omitNorms() == false`。三者都从同一个冻结的 `luceneFieldType` 读——构造时 `Mapper.freezeAndDeduplicateFieldType(luceneFieldType)` 把它冻结去重。所以 norms 是否可用、位置查询是否可用、高亮偏移是否可用，都是同一份字段类型的派生属性，不会各算各的。

### 逐字段相似度的包装层次

`SimilarityService.similarity` 在有两层结构：外层 `PerFieldSimilarity`（继承 `PerFieldSimilarityWrapper`）负责按字段名分派，`get(name)` 内部再 `new NonZeroNormSimilarity(sim)`。注释解释为什么包装放在内层而非外层：Lucene 的 explain API 用 `getClass().getSimpleName()`，包在外层会让类名从 `PerFieldSimilarity` 变成 `NonZeroNormSimilarity`，破坏既有行为。这是一个"功能正确之外还要保住可观测性"的细节。

### 读取端的 norms 获取

评分路径里，`ReanalyzingTextQuery` 的 `scorerSupplier` 调 `context.reader().getNormValues(field)` 得到 `NumericDocValues norms`，传给 `ReanalyzingScorer`。`getNormValue(norms, doc)` 先 `norms.advanceExact(doc)`，成功返回 `norms.longValue()`，norms 为 null 时返回 `1L` 作为默认。也就是说读取端把 norms 当作一个按 doc id 随机访问的数值列——与写入端的字节编码相呼应，中间由 Lucene 的 codec 负责解码。

### 相似度注册时的三项校验

`SimilarityService.validateSimilarity` 在把自定义相似度装进索引前跑三条检查，每条都用构造出的 `FieldInvertState` 与 `TermStatistics` 做探针。`validateScoresArePositive` 断言 freq 从 1 到 10 的得分都非负；`validateScoresDoNotDecreaseWithFreq` 断言得分随词频单调不减；`validateScoresDoNotIncreaseWithNorm` 用长度 1 到 10 生成 norms，断言得分不随 norm 增大而增大——因为 norm 编码值越大代表字段越长，评分应该越低。第三条里若遇到 `Long.compareUnsigned(previousNorm, norm) > 0`（norm 编码非单调），就 break 跳过这条"深奥相似度"的检查。这些校验在索引创建阶段拦下会给出反直觉评分行为的相似度，与 norms 的语义强绑定。

### 探针的固定参数

三个校验都用同一组 `CollectionStatistics("some_field", 1200, 1100, 3000, 2000)` 与 `TermStatistics("some_value", 100, 130)`，boost 固定 2f。前两条用 `length=20, no overlap` 的 `FieldInvertState` 算一个 norm，再扫 freq；第三条逐长度重建 state。固定参数让校验可复现——同一个相似度在任何机器上得到同样的判定，而不是依赖真实语料分布。这也是 norms 语义的一部分：长度因子是相对量，校验只看单调性与符号，不看绝对分数。

<figure class="wiki-viz" data-viz="es-norms-length-curve" data-kind="curve-plot" data-title="字段长度与 BM25 归一化权重的关系"></figure>

## 怎么实现的

### 第一步：mapping 解析出 norms 参数

`TextFieldMapper.Builder` 构造时，`norms = Parameter.normsParam(() -> {...})`。默认值 Supplier 先看索引版本是否 >= `DISABLE_NORMS_BY_DEFAULT_FOR_LOGSDB_AND_TSDB`，再看索引模式：非列式、或搜索优化列式模式才返回 true，否则 false。老索引版本无需判断模式，直接 true。`KeywordFieldMapper.Builder` 则 `Parameter.normsParam(false)`，默认关。

### 第二步：buildFieldType 把开关写进 FieldType

`TextParams.buildFieldType(indexed, stored, hasDocValues, indexOptions, norms, termVectors)` 依次 `setStored`、`setTokenized(true)`、`setIndexOptions(toIndexOptions(...))`、`setOmitNorms(norms.get() == false)`，再设 termVectors。`toIndexOptions` 把 `docs/freqs/positions/offsets` 映射到 Lucene 的 `IndexOptions` 四档，非法值抛 `MapperParsingException`。`norms` 为 true 时 `omitNorms=false`，字段会存 norms。

### 第三步：写入时 computeNorm 算出因子

Lucene 建索引时为每个有词的字段调相似度。`SimilarityService.similarity(fieldTypeLookup)` 返回的 `PerFieldSimilarity.get(name)` 按字段名找自定义相似度或默认，再包 `NonZeroNormSimilarity`。`computeNorm(FieldInvertState state)` 调 delegate 的实现，结果为 0 时走限流告警并钳到 1。`shouldWarn()` 用一个 `AtomicLong lastWarnNanos` 做 CAS，每分钟最多一个线程打日志，其余静默通过。

### 第四步：编码值写进 .nvd

Lucene 把 `computeNorm` 返回的 long 编码成字节，按 doc id 顺序写进 `.nvd`，元信息写进 `.nvm`。ES 这一层不直接写文件——`LuceneFilesExtensions.NVD` 只是告诉目录工厂这个文件应该 mmap。字段没存 norms（omitNorms=true）时，段里没有该字段的 nvd 数据，读取端 `getNormValues` 返回 null。

### 第五步：查询时按字段名取相似度

`SimilarityService.similarity` 在索引层与查询层都被调用。查询时 `PerFieldSimilarity.get(name)` 再次按字段名分派——字段可用自定义相似度，比如脚本相似度 `ScriptedSimilarity`，它自己实现 `computeNorm` 与 `computeWeight`。不管哪种实现，都被 `NonZeroNormSimilarity` 包住，避免它返回 0 破坏段。

### 第六步：打分时读取 norms

普通查询由 Lucene 的 `SimScorer` 内部读 norms；`ReanalyzingTextQuery` 这类需要重新分析字段值的查询则显式读：`getNormValues(field)` 拿 `NumericDocValues`，`getNormValue(norms, doc)` 取当前 doc 的值，null 时返回 1。`ReanalyzingScorer` 持有这个 `norms` 引用，打分时用 `scorer.score(freq(), getNormValue(norms, doc))` 把频率与长度因子合起来。

### 第七步：explain 也能拿到 norms

`ReanalyzingTextQuery.explain` 同样先 `getNormValues(field)`，再 `simScorer.explain(freqExplanation, getNormValue(norms, doc))`，把长度因子放进解释树。这样用户能看到"这个词在这个文档上得多少分、norms 贡献了什么"。`NonZeroNormSimilarity` 把包装放在内层，正是为了让 explain 里的相似度类名仍是外层的 `PerFieldSimilarity`。

### 第八步：norms 与 exists 查询的关系

`MappedFieldType` 判断字段是否存在时，如果有 docValues 或（有词项且 `getTextSearchInfo().hasNorms()`），就能直接用索引结构判断；否则要回 `_source`。`TextFieldMapper` 的注释也提到，norms 不可用时 exists 查询要回退到 `_source`。这是 norms 的一个"副作用"：它除了参与评分，还让 exists 查询不必读原文。

### 第九步：列式模式默认关闭的后果

LogsDB/TSDB 默认关 norms，意味着这些索引里的 text 字段没有长度因子，BM25 评分退化成不考虑字段长度。对日志与指标场景这通常可接受——用户更关心过滤与聚合，而非相关性排序。若确实需要评分，可以显式配 `norms: true`，代价是每个文档多一个字节与一次 computeNorm 调用。`isSearchOptimizedColumnar()` 为真时默认值仍是 true，说明设计者把"搜索优化"列式模式当作需要相关性的场景。

<figure class="wiki-viz" data-viz="es-norms-read-flow" data-kind="flow-chart" data-title="评分阶段读取 norms 的路径与零值钳制"></figure>

## 一次操作里数据怎么变

跟踪字段 "message" 在三种配置下从写入到评分的变化，看四个量：omitNorms、norms 文件、相似度返回、评分表现。把每一步连起来看，norms 其实是一条从 mapping 到段文件再到打分器的完整数据流：mapping 决定要不要写、相似度决定写什么值、Lucene 把它编码进 `.nvd`、查询端的 `SimScorer` 再把它折算成得分。中间任何一环的配置不同，最终排序就可能不同。

| 步 | 配置 | omitNorms | .nvd | computeNorm 结果 | 评分表现 |
|---|---|---|---|---|---|
| 0 | 普通 text 默认 | false | 有 | BM25 长度因子 | 短文档命中权重更高 |
| 1 | text 显式 norms:false | true | 无 | 不调用 | 所有文档长度权重相同 |
| 2 | 自定义相似度返回 0 | false | 钳到 1 的编码 | 0 → 1 | 避免段损坏，按最短长度处理 |

### 第 0 步：普通索引默认有 norms

`TextFieldMapper.Builder` 的 norms 默认 Supplier 在非列式索引里返回 true。`buildFieldType` 把 `omitNorms` 设为 false，Lucene 写入时调 `computeNorm` 得到长度因子，编码进 `.nvd`。BM25 的 `SimScorer` 读出来后，短文档命中得分高于长文档。这是用户最熟悉的默认行为。

### 第 1 步：关闭 norms

用户配 `norms: false` 后，`norms.get()` 为 false，`setOmitNorms(true)`。段里不再写这个字段的 nvd 数据，查询时 `getNormValues` 返回 null，`getNormValue` 返回默认的 1L。评分不再区分字段长度——所有文档用同一长度权重。好处是省空间与 computeNorm 调用，代价是相关性排序质量下降。

### 第 2 步：零 norms 被钳制

若自定义相似度（例如脚本相似度）对非空字段返回 0，正常情况下会触发 Lucene 的 `IllegalStateException` 并最终损坏分片。`NonZeroNormSimilarity.computeNorm` 截住这个 0，打一条限流告警，返回 1。1 是最小合法编码，等效最短字段长度——所以受影响的文档会被当作"极短字段"参与评分，而不是让整个段写坏。这条保护在 `SimilarityService.PerFieldSimilarity.get` 与无字段查找时的直接包装两处都生效。

### 字节编码在 Lucene 侧

回看三步，ES 层始终处理的是 long 值：写入端 `computeNorm` 返回 long，读取端 `getNormValue` 返回 long。把这个 long 压进一个字节、再按 doc id 排列写进 `.nvd` 的是 Lucene codec。ES 只决定"要不要写"（omitNorms）、"算出的 long 是多少"（相似度）与"读出来怎么用"（SimScorer / getNormValue）。把职责分清楚，排查问题才知道该看 ES 的 mapping 还是 Lucene 的编码。

## 关键取舍

### 取舍一：存 norms vs. 不存

存 norms 让相关性排序考虑字段长度，代价是每文档每字段一个字节加写入时 computeNorm。关掉 norms 省空间与 CPU，代价是所有文档长度权重相同。列式索引默认关，正是对"日志场景不靠相关性排序"这个判断的落地。

### 取舍二：默认按索引模式 vs. 固定默认

text 字段的 norms 默认值依赖索引版本与模式，而非一个常量。好处是给 LogsDB/TSDB 一个合理的省空间默认；代价是同一份 mapping 在不同索引模式下行为不同，迁移时要显式检查。`isSearchOptimizedColumnar()` 的真值分支把"搜索优化"列式模式拉回开启，说明设计者在模式内部又做了一次细分。

### 取舍三：钳制零值 vs. 抛出让配置者发现

`NonZeroNormSimilarity` 选择钳到 1 并告警，而不是让异常暴露。好处是坏相似度不会损坏分片；代价是问题被"软化"成一条每分钟最多一次的日志，可能没人注意。选择限流告警正是为了避免日志洪泛，同时保留可观测线索。

### 取舍四：包装在逐字段层 vs. 包外层

放在 `PerFieldSimilarity.get` 内部保住了 explain API 看到的类名，代价是每个字段的相似度都要 new 一个包装对象。`unwrap` 静态方法给测试提供脱包能力，弥补透明包装带来的内省困难。

## 边界与常见误解

**误解一：以为 norms 是浮点数。** ES 层处理的是 long，Lucene 编码成一个字节，4 位指数加 3 位尾数。

**误解二：以为 text 字段默认都有 norms。** 普通索引默认有，LogsDB/TSDB 这类列式索引默认没有，除非搜索优化列式模式。

**误解三：以为 keyword 字段也有 norms。** `KeywordFieldMapper` 默认 `Parameter.normsParam(false)`，两处 `setOmitNorms(true)`。

**误解四：以为 norms 只影响评分。** 它还让 exists 查询不必回 `_source`——有词项且有 norms 就能判断字段存在。

**误解五：以为相似度返回 0 只是分数为 0。** 会让 Lucene 抛异常并可能损坏分片，`NonZeroNormSimilarity` 把它钳到 1。

**误解六：以为包装器包在最外层。** 它包在 `PerFieldSimilarity.get(name)` 内部，为了让 explain 看到的类名仍是 `PerFieldSimilarity`。

**误解七：以为 `.nvd` 用普通文件 IO。** mmap 标志是 true，norms 是页缓存热点；与 Stored Fields 的 `FDT=false` 相反。

**误解八：以为读取 norms 只能用 SimScorer。** `ReanalyzingTextQuery` 用 `getNormValues` + `getNormValue` 显式读，norms 为 null 时默认 1L。

**误解九：以为自定义相似度装上就能用。** `validateSimilarity` 会先验证得分非负、不随词频下降、不随 norm 增大而上升，违反者被拒。

**误解十：以为 norms 只在查询时算。** 它在写入时由 `computeNorm` 算好并编码进 `.nvd`，查询时只读不算。

**误解十一：以为 norms 编码值越大分数越高。** 编码值随字段长度增大，BM25 得分反而下降；`validateScoresDoNotIncreaseWithNorm` 把这条单调性写成校验。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/mapper/TextParams.java` | `buildFieldType` | 把 norms 开关写进 `omitNorms` |
| `server/src/main/java/org/elasticsearch/index/mapper/TextFieldMapper.java` | `normsParam` | 按索引版本与模式定默认值 |
| `server/src/main/java/org/elasticsearch/index/mapper/TextSearchInfo.java` | `hasNorms` | 从冻结字段类型派生 norms 可用性 |
| `server/src/main/java/org/elasticsearch/index/similarity/SimilarityService.java` | `PerFieldSimilarity` | 逐字段分派并包零值保护 |
| `server/src/main/java/org/elasticsearch/index/similarity/NonZeroNormSimilarity.java` | `computeNorm` | 零值钳到 1 并限流告警 |
| `server/src/main/java/org/elasticsearch/index/mapper/ReanalyzingTextQuery.java` | `getNormValue` | 读取 norms，缺失时用默认 1L |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`TextParams`、`TextFieldMapper`、`NonZeroNormSimilarity` 等符号的出处。
- [Lucene BM25Similarity 文档](https://lucene.apache.org/core/9_12_0/core/org/apache/lucene/search/similarities/BM25Similarity.html)：norms 在 BM25 中的作用。
- [Elasticsearch 相似度文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/similarity.html)：相似度配置与字段级覆盖。

## 与主核 / AI 的关系

主核用显式列存排序键，ES 把长度因子压成一个字节按 doc id 排列。五条工程启示：

1. **归一化要落在数据旁边。** 每文档一个字节，随段一起写、一起缓存，查询时不必现算字段长度。
2. **默认值要跟场景走。** 列式索引默认关 norms 是对"日志不靠评分"的直接编码，而不是全局一刀切。
3. **保护性钳制配限流告警。** 坏值不让系统崩，但留一条可观测线索；限流防止噪声淹没日志。
4. **包装层次要顾及可观测性。** 把零值保护放在逐字段层，保住 explain API 的类名——功能之外的接口契约同样重要。
5. **把派生能力收在一处。** `TextSearchInfo` 从同一份冻结字段类型派生 hasPositions/hasOffsets/hasNorms，避免多处各算各的。
