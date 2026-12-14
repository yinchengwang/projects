---
project: opensearch
feature: norms-field-length
title: Norms 与字段长度：评分里的归一化因子
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/mapper/TextParams.java
    symbols: [TextParams, norms, buildFieldType, toIndexOptions, setTermVectorParams]
  - path: server/src/main/java/org/opensearch/index/mapper/TextFieldMapper.java
    symbols: [TextFieldMapper, norms, buildFieldType]
  - path: server/src/main/java/org/opensearch/index/mapper/KeywordFieldMapper.java
    symbols: [KeywordFieldMapper, hasNorms]
  - path: server/src/main/java/org/opensearch/index/mapper/TextSearchInfo.java
    symbols: [TextSearchInfo, hasNorms, hasPositions, hasOffsets, isTokenized]
  - path: server/src/main/java/org/opensearch/index/mapper/MappedFieldType.java
    symbols: [MappedFieldType, getTextSearchInfo, hasDocValues]
  - path: server/src/main/java/org/opensearch/index/similarity/SimilarityService.java
    symbols: [SimilarityService, similarity, PerFieldSimilarity, get, validateSimilarity]
  - path: server/src/main/java/org/opensearch/index/mapper/FieldMapper.java
    symbols: [FieldMapper, omitNorms, omitNormsSet, Builder]
---

# Norms 与字段长度：评分里的归一化因子

## 先讲个场景

两篇文档都含关键词 "opensearch"：一篇是 200 字的短文，另一篇是 2 万字的长文。如果只看词频，长文会被判为更相关——但用户通常更想要那篇精炼的短文。Norms 就是每个文档每个字段的长度归一化因子：写入时按字段长度算出来、编码成一个字节，存在 Lucene 的 `.nvd` 文件里；查询时由相似度函数的 `SimScorer` 读出，让短文档里的一次命中权重高于长文档里的一次命中。

OpenSearch 这一侧没有自己重写 norms 的编码——它直接用 Lucene 的相似度框架。真正值得看的是三层配置如何接起来：`TextParams.buildFieldType` 把 `norms` 布尔翻译成 Lucene `FieldType` 的 `omitNorms`；`TextParams.norms` 参数还带一条合并校验，允许从 true 改到 false、不允许反方向；`SimilarityService.PerFieldSimilarity` 按字段名分派相似度。理解"norms 是一个开关 + 一个按 doc id 排列的字节列 + 一个逐字段分派的相似度"，才能解释评分差异与 mapping 变更的限制。

还有一个容易忽略的细节：norms 是否可用会改变 exists 查询的实现路径。有 norms 的字段可以直接从索引结构判断文档有没有这个值，不必回读 `_source`；关掉 norms 后，exists 查询要多走一条更贵的路径。所以 norms 这个开关的影响范围超出"评分"本身——它在写入、评分、字段存在判断三处都有存在感，任何一处出问题都要回到同一个 `omitNorms` 位上查。

## 一句话职责

Norms 为每文档每字段保存一个长度归一化字节；OpenSearch 用 `TextParams.norms` 声明开关、`buildFieldType` 把它写进 Lucene 的 `omitNorms`，由 `SimilarityService.PerFieldSimilarity` 按字段分派相似度读出并参与评分。

## 机制是什么

### norms 与倒排、行存是三种不同的数据

倒排记"词项 → 文档列表"，行存记"文档号 → 原文"，norms 记"文档号 → 长度因子"。三者都在写入时生成、查询时各司其职：倒排决定命中，norms 折算长度权重，行存取回原文。norms 是每文档每字段一个字节，由 Lucene 编码（4 位指数 + 3 位尾数），OpenSearch 这一层只看到 `computeNorm` 返回的 long 与 `SimScorer` 消费的 long。

### buildFieldType 把开关翻成 omitNorms

`TextParams.buildFieldType(indexed, stored, indexOptions, norms, termVectors)` 依次做五件事：`ft.setStored(stored.get())`、`ft.setTokenized(true)`、`ft.setIndexOptions(toIndexOptions(...))`、`ft.setOmitNorms(norms.get() == false)`、`setTermVectorParams(termVectors.get(), ft)`。关键在第四行——`norms` 为 true 时 `omitNorms=false`，也就是**存** norms。`TextSearchInfo.hasNorms()` 反向读同一份冻结的字段类型：`return luceneFieldType.omitNorms() == false`。

### text 默认开、keyword 默认关

`TextFieldMapper.Builder` 里 `final Parameter<Boolean> norms = TextParams.norms(true, m -> toType(m).fieldType.omitNorms() == false)`，默认 true；`KeywordFieldMapper` 里 `private final Parameter<Boolean> hasNorms = TextParams.norms(false, m -> toType(m).fieldType.omitNorms() == false)`，默认 false。keyword 用于精确匹配与聚合，不做相关性评分，默认关 norms 省空间。两处的 initializer 都从现有字段类型的 `omitNorms()==false` 反推当前值——这让 mapping 更新时能保留既有值。

### norms 参数只允许单向变更

`TextParams.norms(defaultValue, initializer)` 返回 `Parameter.boolParam("norms", true, initializer, defaultValue)`，紧接着 `.setMergeValidator((o, n) -> o == n || (o && n == false))`。源码注释被格式化成逐行，但意思清楚：norms 可以从 true 更新到 false，不能从 false 更新到 true。原因在索引结构——关掉 norms 后段里没有对应字节， reopen 时不可能凭空补出历史文档的长度因子。这是一条由存储结构决定的 mapping 演进边界。

### FieldMapper.Builder 也直接操作 omitNorms

`FieldMapper.Builder.omitNorms(boolean)` 直接 `this.fieldType.setOmitNorms(omitNorms)` 并置 `omitNormsSet=true`。这和 `TextParams.buildFieldType` 是两条不同的入口：前者用于构造字段映射时直接设置，后者用于 text 类字段从参数组装 FieldType。`omitNormsSet` 标志让序列化层知道用户是否显式设置过——和 Solr 的 `isExplicitAnalyzer` 类似，"是不是显式配置的"被记成一等状态。

### 相似度按字段分派

`SimilarityService.similarity(MapperService mapperService)` 在 mapperService 非空时返回 `PerFieldSimilarity`，否则返回默认相似度。`PerFieldSimilarity.get(name)` 先 `mapperService.fieldType(name)`，若该字段有自定义相似度就取 `getTextSearchInfo().getSimilarity().get()`，否则用默认。这一层不做零 norms 钳制——与 Elastic 不同，OpenSearch 的 `SimilarityService` 里没有 `NonZeroNormSimilarity`，自定义相似度由注册时的 `NonNegativeScoresSimilarity` 包装保证分数非负。

### 注册相似度时的三项校验

`SimilarityService.validateSimilarity` 同样跑三条探针检查：得分非负、得分不随词频下降、得分不随 norm 增大而上升。第三条用 length 1..10 构造 `FieldInvertState`，断言分数单调下降——因为 norms 编码值随字段长度增长，评分应反向。自定义相似度若违反任一条件，在索引创建阶段就被拒，而不是等到查询时给出反直觉的排序。

<figure class="wiki-viz" data-viz="os-norms-byte-layout" data-kind="struct-layout" data-title="norms 按文档号排列的字节布局与 nvd/nvm 文件"></figure>

## 数据结构长什么样

### 每文档一个字节的编码列

Lucene 把 `computeNorm` 的 long 编码进一个字节，按 doc id 顺序写进 `.nvd`，元信息进 `.nvm`。OpenSearch 这一层不直接写这些文件——`TextParams.buildFieldType` 只决定"要不要写"（`omitNorms`），相似度决定"写什么值"（`computeNorm`）。`SimilarityService.PerFieldSimilarity` 让每个字段可以用不同实现，比如脚本相似度。`TextSearchInfo.hasNorms()` 是读取侧对"这个字段有没有 norms"的唯一判据。

### 三个字段类型属性同源

`TextSearchInfo` 的三个方法从同一份 `luceneFieldType` 派生：`hasPositions()` 看 indexOptions 是否 >= `DOCS_AND_FREQS_AND_POSITIONS`，`hasOffsets()` 看是否到 `...AND_OFFSETS`，`hasNorms()` 看 `omitNorms() == false`。三者不是各存各的布尔，而是同一份字段类型的不同视角——这正是"冻结字段类型"设计的好处：一个地方改，三个能力同步。

### norms 在字段存在判断里的作用

`MappedFieldType.existsQuery(context)` 的分支是：有 docValues 时用 `new FieldExistsQuery(name())`；否则若 `getTextSearchInfo().hasNorms()` 也为 true，同样用 `FieldExistsQuery`；两者都没有时退回 `new TermQuery(new Term(FieldNamesFieldMapper.NAME, name()))`——也就是去查字段名集合。所以 norms 不只是评分因子——它让 exists 查询走 `FieldExistsQuery` 这条直接路径，省掉对 `_field_names` 倒排词的查找。关掉 norms 又没有 docValues 的字段，exists 要多走一条路径。

### 参数的三要素

`TextParams.norms` 的调用形态是 `(defaultValue, initializer)`。defaultValue 决定新字段的默认值（text=true、keyword=false）；initializer 是 `Function<FieldMapper, Boolean>`，从已有 mapper 的 `fieldType.omitNorms()==false` 反推当前值，供映射更新时保留；mergeValidator 限制变更方向。三者合起来让 norms 既是可配置参数，又是有演进约束的索引结构开关。

### Lucene FieldType 是共享的

`FieldMapper.Builder` 里的 `fieldType` 是一个可变的 Lucene `FieldType` 对象，构造期间各 setter 依次写入；`TextParams.buildFieldType` 则 new 一个新的 FieldType 再填。两种路径最终都得到一个定型的 FieldType，字段对象持有它。`omitNormsSet` 这个布尔位只是给序列化层看的，运行时判据仍是 `omitNorms()`。

### 索引与查询两侧的同源判据

`buildFieldType` 在写入侧定下 `omitNorms`，`TextSearchInfo.hasNorms()` 在查询侧把它读回来。两者中间隔着 Lucene 的段文件与相似度框架，但判据是同一份 FieldType 的同一位。这意味着"这个字段有没有 norms"不是一个需要在两处对齐的配置，而是同一事实的两个视角——写入时决定写不写字节，查询时决定能不能拿来用。若某段是在 norms 关闭时写的，新字段即使开了 norms，旧段也没有对应字节可拿——这正是单向合并约束存在的原因。

### norms 与 index_options 的联动

`buildFieldType` 里 `setIndexOptions(toIndexOptions(indexed, indexOptions))` 与 `setOmitNorms(...)` 紧挨着执行。`index_options` 决定存 docs、freqs、positions 还是 offsets，norms 决定存不存长度因子——两者一起构成 Lucene 字段的索引形态。短语查询需要 positions，高亮需要 offsets，相关性排序需要 norms；三者缺一，对应能力就不可用。这也解释了为什么 `TextSearchInfo` 把 hasPositions、hasOffsets、hasNorms 三个方法放在一起——它们本就是同一份索引形态的不同投影。

<figure class="wiki-viz" data-viz="os-norms-curve" data-kind="curve-plot" data-title="字段长度与 BM25 归一化权重的关系"></figure>

## 怎么实现的

### 第一步：mapping 解析 norms 参数

`TextFieldMapper.Builder` 构造时 `norms = TextParams.norms(true, m -> toType(m).fieldType.omitNorms() == false)`。`Parameter.boolParam` 接受 true/false，未配置时用 default true。`KeywordFieldMapper.Builder` 用 default false。若 mapping 更新，`setMergeValidator` 拦下 false→true 的方向。

### 第二步：buildFieldType 写进 Lucene FieldType

`TextParams.buildFieldType(index, store, indexOptions, norms, termVectors)` 把 norms 布尔翻成 `setOmitNorms(norms.get()==false)`。`toIndexOptions` 把 `docs/freqs/positions/offsets` 映射到 Lucene 四档 IndexOptions。`setTermVectorParams` 处理 term_vector 的七种取值。字段最终拿到的 FieldType 同时编码了索引形态、是否存原文、是否切词、是否存 norms、词向量配置。

### 第三步：写入时由相似度算 norms

Lucene 建索引时为每个有词的字段调 `Similarity.computeNorm(FieldInvertState)`。OpenSearch 的 `SimilarityService.similarity(mapperService)` 返回 `PerFieldSimilarity`，`get(name)` 按字段选自定义或默认相似度。自定义相似度在注册时被 `NonNegativeScoresSimilarity` 包装，确保分数非负；三项 validate 保证单调性。

### 第四步： norms 字节写入 .nvd

Lucene 把 long 编码成字节，按 doc id 写进 `.nvd`，元信息进 `.nvm`。字段若 `omitNorms=true`，段里没有该字段的 nvd 列。OpenSearch 不直接参与写文件，只通过 FieldType 与相似度间接决定内容与是否写入。

### 第五步：查询时按字段分派相似度

查询路径再次调 `SimilarityService.similarity(mapperService)` 得到逐字段分派器，`PerFieldSimilarity.get(name)` 查 `mapperService.fieldType(name)`。字段可用自定义相似度——例如脚本相似度——它实现自己的 `computeNorm` 与 `scorer`。读 norms 的工作由 Lucene 的 `SimScorer` 完成。

### 第六步：TextSearchInfo 派生能力判据

`hasNorms()` 返回 `luceneFieldType.omitNorms() == false`，`hasPositions()`/`hasOffsets()` 类似。查询解析时这些判据决定某类查询是否可用：没有 positions 就不能做短语查询，没有 norms 就不能做长度归一化评分。`MappedFieldType` 的 exists 判断也用 `hasNorms()` 决定是否回 `_source`。

### 第七步：mapping 变更的单向约束

`setMergeValidator((o, n) -> o == n || (o && n == false))` 让 norms 只能从 true 改到 false。原因在存储结构：旧段里没有 norms 字节时，改为 true 后新段有、旧段没有，评分在不同段之间不一致，且无法回填历史文档。允许关不许开，保证索引里要么全有（早期段）要么逐步变少，不会出现"要求有但拿不到"的状态。

### 第八步：omitNormsSet 记录显式配置

`FieldMapper.Builder.omitNorms(boolean)` 在 set 的同时置 `omitNormsSet=true`。序列化 mapping 时，这个标志决定要不要把 `omit_norms` 写出来——未显式设置的值不写，保持 mapping 简洁；显式设置过的值保留，避免升级时默认值变化改变行为。这与 norms 参数的 initializer 互补：一个管序列化，一个管更新时反推当前值。

### 反向路径：从 FieldType 反推参数值

`TextFieldMapper.Builder` 的 norms initializer 是 `m -> toType(m).fieldType.omitNorms() == false`——不是记住构造时的布尔，而是从现有 mapper 的 Lucene FieldType 反推。这意味着即使字段是早期版本创建的、默认值与现在不同，更新 mapping 时也能拿到真实生效值。initializer 与 mergeValidator 配合：前者保证"读到的是当前事实"，后者保证"改的方向合法"。这是"配置参数与索引物理状态对齐"的一处具体实践。

### norms 字节与评分精度的取舍

一个字节的 norms 编码是 4 位指数加 3 位尾数，只有 8 位有效精度——BM25 把字段长度折算成这个有限集合里的一个值。这意味着长度相近的文档可能拿到相同的 norm，评分无法区分细微的长度差异。这是有意的取舍：每文档每字段一个字节，随段紧密排列、可整体缓存进页缓存；换来的是有限精度。若改用浮点或长整型，空间与缓存成本都会上升很多。理解 norms 是"有损但便宜"的长度摘要，就能接受为什么长文档与短文档的评分区分是粗粒度的，而不是精确的。

### 脚本相似度与 norms

`TextSearchInfo.getSimilarity()` 返回字段级 `SimilarityProvider`，注册时自定义相似度会被 `NonNegativeScoresSimilarity` 包装并经过三项 validate。脚本相似度可以自己实现 `computeNorm`——比如让 norms 随字段长度线性变化而不是 BM25 的近似。但无论公式怎么变，写出去的仍是一个字节编码的 long，读回来仍是同一个 long。相似度的自由度在"怎么把长度折算成 long"与"怎么用这个 long 算分"两端，中间的字节编码与按 doc id 排列不变——这正是 Lucene 相似度 SPI 能让不同公式共用一套存储的原因。

<figure class="wiki-viz" data-viz="os-norms-read-flow" data-kind="flow-chart" data-title="评分阶段读取 norms 的路径"></figure>

## 一次操作里数据怎么变

跟踪字段 "message" 在三种配置下从写入到评分的变化，看四个量：omitNorms、norms 文件、相似度、评分表现。

| 步 | 配置 | omitNorms | .nvd | 相似度返回 | 评分表现 |
|---|---|---|---|---|---|
| 0 | 普通 text 默认 | false | 有 | BM25 长度因子 | 短文档命中权重更高 |
| 1 | text 显式 norms:false | true | 无 | 不调用 | 所有文档长度权重相同 |
| 2 | keyword 默认 | true | 无 | 通常不做相关性评分 | 精确匹配为主 |

### 第 0 步：text 默认有 norms

`TextParams.norms(true, ...)` 给出 default true，`buildFieldType` 把 `omitNorms` 设为 false。Lucene 写入时调 `computeNorm` 得到长度因子，编码进 `.nvd`。`PerFieldSimilarity.get("message")` 返回默认 BM25 相似度，查询时读到长度因子，短文档得分更高。

### 第 1 步：显式关闭 norms

用户配 `norms: false` 后，`norms.get()` 为 false，`setOmitNorms(true)`。段里不再写这个字段的 nvd 数据，查询时 Lucene 拿不到 norms，长度权重退化为默认。评分不再区分字段长度——省空间与 computeNorm 调用，代价是相关性质量下降。注意 mapping 更新只能做这个方向：从关到开会触发 mergeValidator 拒绝。

### 第 2 步：keyword 字段默认无 norms

`KeywordFieldMapper` 的 `hasNorms = TextParams.norms(false, ...)` 默认关。keyword 字段的查询通常是 term 或 range，不做 BM25 评分，norms 没有价值。若用户显式开 norms，可以参与某些脚本评分，但代价是多一个字节。注意 `TextParams.norms` 的 initializer 是 `m -> toType(m).fieldType.omitNorms() == false`——更新 mapping 时从现有字段类型反推当前值，而不是用默认值覆盖，这保证了老索引的显式配置不会被升级悄悄改掉。

### 不同字段类型的 norms 全景

除了 text 与 keyword，许多字段类型在源码里直接 `setOmitNorms(true)`：`BooleanFieldMapper`、`CompletionFieldMapper`、`IdFieldMapper`、`FieldNamesFieldMapper`、`IgnoredFieldMapper`、几何字段等。它们的值要么本身就是精确集合、要么没有相关性排序需求，存 norms 纯属浪费。换句话说，"要不要 norms"不是 text/keyword 两分，而是一张按字段用途铺开的谱系：需要相关性评分的文本字段默认开，其余类型默认关。`TextSearchInfo.hasNorms()` 为查询侧提供统一判据，让评分与 exists 查询不必各自记住哪些类型有 norms。

### 写入关闭再开启为什么危险

`mergeValidator` 拦下 false→true，不只是为了"省事"。设想一个索引先关闭 norms 写了 100 个段，再改成开启：新段有 norms 字节、旧段没有。同一个查询在不同段上拿到的 norm 不同——有些段能归一化、有些段用默认值——排序结果会随段合并进度漂移，且无法从查询侧察觉。禁止反向变更把索引锁定在"要么全有、要么逐步变少"的状态，避免这种隐性不一致。要重新启用只能重建索引，让所有段在同一配置下写入。

### 字节编码在 Lucene 侧

回看三步，OpenSearch 层始终处理布尔与 long：`norms` 布尔决定要不要写，`computeNorm` 的 long 决定写什么，`hasNorms()` 告诉查询侧有没有。把 long 压成字节、按 doc id 排列写进 `.nvd` 的是 Lucene codec。把职责分清楚，排查问题才知道该看 mapping 参数、相似度实现还是 Lucene 编码。

## 关键取舍

### 取舍一：存 norms vs. 不存

存 norms 让相关性排序考虑字段长度，代价是每文档每字段一个字节加 computeNorm 调用；关掉省空间与 CPU，代价是所有文档长度权重相同。text 默认开、keyword 默认关，正是对两类字段用途差异的编码。

### 取舍二：单向变更 vs. 任意切换

norms 只能 true→false，不能反过来。好处是避免"新段有 norms、旧段没有"导致的跨段评分不一致；代价是用户发现需要评分时必须重建索引。这是存储结构决定的限制，不是任意的产品决策。

### 取舍三：逐字段相似度 vs. 全局相似度

`PerFieldSimilarity` 让每个字段有自己的相关性实现，代价是每次打分多一次字段名查表。收益是 keyword、text、脚本字段可以用各自合适的模型——`TextSearchInfo.similarity()` 正是这条逐字段配置的入口。

### 取舍四：validate 探针 vs. 运行时兜底

三项 validate 在索引创建时用固定语料探针对相似度做静态检查，把坏实现挡在写入之前。代价是某些"深奥"相似度可能被误判；收益是查询时不必为反直觉分数做兜底解释。

## 边界与常见误解

**误解一：以为 norms 是浮点数。** OpenSearch 层看到的是 long，Lucene 编码成一个字节。

**误解二：以为 text 与 keyword 默认一样。** text 默认开 norms，keyword 默认关，用途不同。

**误解三：以为 norms 能从 false 改到 true。** `setMergeValidator` 明确拦下这个方向，只能从 true 关到 false。

**误解四：以为 norms 只影响评分。** 它还让 exists 查询走 `FieldExistsQuery`，没有 norms 又没有 docValues 时才退回查 `_field_names`。

**误解五：以为 norms 编码在 OpenSearch 层完成。** 它只传布尔与 long，字节编码在 Lucene codec。

**误解六：以为 hasPositions/hasOffsets/hasNorms 各存各的。** 三者都从同一份冻结的 `luceneFieldType` 派生。

**误解七：以为 omitNormsSet 影响运行时判据。** 它只服务于 mapping 序列化；运行时看的是 FieldType 的 `omitNorms()`。

**误解八：以为 OpenSearch 有 NonZeroNormSimilarity。** 没有；自定义相似度靠 `NonNegativeScoresSimilarity` 包装与三项 validate。

**误解九：以为关闭 norms 的字段 exists 查询要回读 `_source`。** 其实退回查 `_field_names` 字段名的 TermQuery，不是读 source。

**误解十：以为 norms 参数值在构造时记死。** initializer 从现有 FieldType 的 `omitNorms()` 反推，更新 mapping 时读的是当前生效值。

**误解十一：以为 norms 是精确长度。** 一个字节的编码只有有限精度，长度相近的文档可能拿到相同 norm——这是有意的存储取舍。

**误解十二：以为只有 text 与 keyword 有 norms 设置。** 还有一长串字段类型在源码里直接 setOmitNorms(true)，默认关 norms。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/opensearch/index/mapper/TextParams.java` | `buildFieldType` | 把 norms 布尔写进 `omitNorms` |
| `server/src/main/java/org/opensearch/index/mapper/TextParams.java` | `norms` | 参数默认值、initializer 与单向合并校验 |
| `server/src/main/java/org/opensearch/index/mapper/TextFieldMapper.java` | `norms` | text 字段默认 true |
| `server/src/main/java/org/opensearch/index/mapper/KeywordFieldMapper.java` | `hasNorms` | keyword 字段默认 false |
| `server/src/main/java/org/opensearch/index/similarity/SimilarityService.java` | `PerFieldSimilarity` | 按字段名分派相似度 |
| `server/src/main/java/org/opensearch/index/mapper/TextSearchInfo.java` | `hasNorms` | 从冻结字段类型派生 norms 可用性 |

## 参考

- [OpenSearch 官方仓库](https://github.com/opensearch-project/OpenSearch)：`TextParams`、`TextFieldMapper`、`SimilarityService` 的源码出处。
- [Lucene BM25Similarity 文档](https://lucene.apache.org/core/9_12_0/core/org/apache/lucene/search/similarities/BM25Similarity.html)：norms 在 BM25 中的作用。
- [OpenSearch 相似度文档](https://opensearch.org/docs/latest/field-types/supported-field-types/text/)：text 字段的 norms 与相似度配置。

## 与主核 / AI 的关系

主核把排序键显式存成列，OpenSearch 把长度因子压成一个字节按 doc id 排列。五条工程启示：

1. **归一化落在数据旁边。** 每文档一个字节，随段写入、随段缓存，查询时不必现算长度。
2. **默认值跟随字段用途。** text 默认开、keyword 默认关——同一参数在不同场景给不同默认，比全局一刀切更贴近实际。
3. **结构决定的约束要显式表达。** norms 单向变更由 `setMergeValidator` 编码，把存储事实变成 mapping 层的硬规则。
4. **能力从同一份冻结类型派生。** hasPositions/hasOffsets/hasNorms 共用一个 FieldType，避免多处各算各的。
5. **静态校验挡在写入前。** 相似度注册时的三项探针把坏实现拦在索引创建阶段，而不是查询时才发现。
