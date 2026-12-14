---
project: vespa
feature: sdfield
title: SDField：字段的索引、属性与校验声明
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/schema/document/SDField.java
    symbols: [SDField, indexingScript, structFieldIndexingScript, indices, attributes, summaryFields, matching, stemming, normalizing, doesIndexing, doesAttributing, doesSummarying, setIndexingScript, populate, parseIndexingScript]
  - path: config-model/src/main/java/com/yahoo/schema/document/Attribute.java
    symbols: [Attribute, Type, DistanceMetric, CollectionType, fastSearch, mutable, paged, tensorType, distanceMetric, hnswIndexParams, quantizationParams]
  - path: config-model/src/main/java/com/yahoo/schema/Index.java
    symbols: [Index, prefix, rankType, stemming, boolIndex, hnswIndexParams, interleavedFeatures]
  - path: config-model/src/main/java/com/yahoo/schema/processing/IndexingValidation.java
    symbols: [IndexingValidation, resolve, VerificationException, SchemaFieldTypes]
  - path: config-model/src/main/java/com/yahoo/schema/processing/IntegerIndex2Attribute.java
    symbols: [IntegerIndex2Attribute, NumericDataType, MyVisitor, MyConverter]
  - path: config-model/src/main/java/com/yahoo/schema/processing/AttributeProperties.java
    symbols: [AttributeProperties, attributeCreated, doesAttributing]
  - path: config-model/src/main/java/com/yahoo/schema/processing/IndexingInputs.java
    symbols: [IndexingInputs, VerifyInputExpression, hasFullIndexingDocprocRights]
  - path: config-model/src/main/java/com/yahoo/schema/processing/IndexingOutputs.java
    symbols: [IndexingOutputs, findSummaryTo, MyConverter]
---

# SDField：字段的索引、属性与校验声明

## 先讲个场景

你在 `music.sd` 里给 `title` 写 `indexing: summary | index`，给 `year` 写 `indexing: attribute | summary` 再补一行 `attribute: fast-search`，给向量字段 `embedding` 写 `type tensor<float>(x[768])` 加 `indexing: attribute` 再配 `attribute` 的距离度量。三行声明看着差不多，部署时却走出三条完全不同的路。

第一件怪事：你把 `year` 的 `indexing` 写成 `index`（全文索引模式），部署居然没报错，但日志里多了一条警告「Changed to attribute because numerical indexes ... is not currently supported」——原来数值字段的 `index` 会被处理器改写成 `attribute`，你写的动词根本没生效。第二件怪事：你在没有 `indexing: attribute` 的字段上写 `attribute: fast-search`，部署直接抛「Attribute '...' in field '...' is not created by the indexing statement」——参数是给属性的，可你没说要建属性。第三件怪事：给 `title` 写了 `rank` 或 `match` 设置，但它的 `indexing` 里既没有 `index` 也没有 `attribute`，部署报「Fields which are not creating an index or attribute cannot contain rank settings」——没有产出结构的字段不许带排序与匹配参数。

三件事都发生在同一个对象上：`SDField`。它是 `.sd` 里一个 `field` 块的内存表示，把字段名、数据类型、`indexing` 脚本、索引设置、属性设置、语言与匹配规则全塞在一个类里。这一页讲这些开关怎么摆在一起、派生期怎么校验它们、以及为什么「写错类型」在部署时就炸而不是喂数据时才炸。

## 一句话职责

`SDField` 是声明期字段：它在 `Field`（名字、ID、数据类型）之上挂 `indexingScript`、`indices`、`attributes`、`summaryFields`、`matching`、`stemming`、`normalizing` 等一组开关，用 `doesIndexing()` / `doesAttributing()` 报告脚本里有没有 `index` / `attribute` 输出动词；这些开关在派生期被 `IndexingValidation`、`IntegerIndex2Attribute`、`AttributeProperties` 等处理器逐个校验与改写，最后消费成倒排与属性配置，运行期字段表不带它们。

## 机制是什么

### 一个字段声明同时喂两条通道

`indexing:` 语句是一串 `|` 连接的表达式，解析后落到 `indexingScript`（一个 `ScriptExpression`）。真正产出结构的只有三个输出动词：`index`（`IndexExpression`）建文本倒排、`attribute`（`AttributeExpression`）建每文档一行的属性列、`summary`（`SummaryExpression`）建返回给查询端的摘要字段。三者共用同一个输入字段。

`doesIndexing()` 与 `doesAttributing()` 用 `ExpressionSearcher` 在脚本里搜 `IndexExpression` / `AttributeExpression`，查到就返回真。`hasIndex()` 则是 `getIndexingScript() != null && doesIndexing()`。这几个布尔是后面所有处理器的判据——它们不读某个配置位，而是**现场搜脚本**，所以脚本一改判据就跟着变。

### 索引设置与属性设置是两张独立的表

`indices` 是 `Map<String, Index>`，`attributes` 是 `Map<String, Attribute>`，都按名字索引。`Index` 有 `prefix`、`rankType`、`stemming`、`boolIndex`、`hnswIndexParams`、`interleavedFeatures`；`Attribute` 有 `type`、`collectionType`、`fastSearch`、`fastAccess`、`mutable`、`paged`、`tensorType`、`distanceMetric`、`hnswIndexParams`、`quantizationParams`、`sorting`。两张表唯一的关系是同名——`indexing:` 语句里没写名字时，`IndexingOutputs` 处理器会把当前字段名补进去。

### 校验在派生期，不在喂数据期

字段声明的合法性由一组处理器在部署期检查：`IndexingValidation` 让脚本 `resolve` 做类型检查、`IntegerIndex2Attribute` 把数值字段的 `index` 改写成 `attribute`、`AttributeProperties` 确认属性参数对应的属性真的被创建、`ValidateFieldWithIndexSettingsCreatesIndex` 确认带 rank/match 设置的字段真的产出索引或属性。任何一处失败，部署就停——写错类型不会等到喂数据时才炸。

<figure class="wiki-viz" data-viz="vespa-sdfield-switch-layout" data-kind="struct-layout" data-title="SDField 的字段名、类型与索引/属性/校验开关集合布局"></figure>

## 数据结构长什么样

### 声明期字段的字段清单

`SDField` 继承 `Field`，`Field` 带 `name`、`id`、`dataType`。在此之上 `SDField` 自己挂着下面这些：

| 字段 | 类型 | 装的是什么 |
|---|---|---|
| `indexingScript` | `ScriptExpression` | `indexing:` 语句解析出的表达式序列 |
| `structFieldIndexingScript` | `ScriptExpression` | 结构子字段的就地标注脚本 |
| `indices` | `Map<String, Index>` | 显式索引设置 |
| `attributes` | `Map<String, Attribute>` | 属性设置 |
| `summaryFields` | `Map<String, SummaryField>` | 摘要字段定义 |
| `matching` | `Matching` | 匹配类型与大小写规则 |
| `ranking` / `rankType` | `Ranking` / `RankType` | 排序相关设置 |
| `stemming` | `Stemming` | 词干化设置，null 表示用 schema 默认 |
| `normalizing` | `NormalizeLevel` | 重音与大小写归一化 |
| `indexLinguisticsProfile` 等 | `String` / `TokensMode` | 索引与查询期的语言档案与词元模式 |
| `literalBoost` / `weight` | `int` | 字面量加权与字段权重 |
| `structFields` | `Map<String, SDField>` | 结构子字段，惰性展开 |
| `aliasToName` | `Map<String, String>` | 索引或属性的别名 |

注意 `wasConfiguredToDoAttributing` 与 `wasConfiguredToDoIndexing` 两个布尔：它们记录「脚本被设置那一刻」是否做过属性/索引输出，之后脚本再改不会回退这两个标志。这是一个**历史状态快照**，与 `doesAttributing()` 的实时结果可能不一致。

### 构造期就做的类型校验：`populate`

`populate(name, dataType)` 在构造时按数据类型分三路：张量类型走 `TensorDataType`，检查每个 indexed 维度必须有 size，否则抛「Dense tensor dimensions must have a size」，再加一条 `type <type>` 查询命令；带权集合走 `WeightedSetDataType`，加「type WeightedSet&lt;nested&gt;」查询命令；其它类型加「type <name>」查询命令。所以张量字段的「稠密维度必须有明确长度」在**字段对象构造时**就被挡住，不是等派生或喂数据。

### Attribute 的开关集合

`Attribute` 的类型枚举 `Type` 有 BYTE/SHORT/INTEGER/LONG/FLOAT16/FLOAT/DOUBLE/STRING/BOOL/PREDICATE/TENSOR/REFERENCE/RAW 十三项；集合类型 `CollectionType` 描述单值/数组/加权集合等形态；`DistanceMetric` 七项（EUCLIDEAN、ANGULAR、GEODEGREES、INNERPRODUCT、HAMMING、PRENORMALIZED_ANGULAR、DOTPRODUCT）。布尔开关有 `fastSearch`、`fastAccess`、`mutable`、`paged`、`removeIfZero`、`createIfNonExistent` 等；张量字段额外带 `tensorType`、`distanceMetric`、`hnswIndexParams`、`quantizationParams`。这些开关决定了 C++ 侧建出什么列、用什么编码、能不能做近邻搜索。注意 `Attribute` 类注释自称「search-time document attribute (per-document in-memory value)」——它属于定义它的那个字段，一份属性就是每文档一个值的列存形态，这些布尔开关列只是在描述这列怎么建、怎么访问，本身不等于列已经建好。

`Index` 与 `Attribute` 都实现了 `Cloneable` 与 `Serializable`，且注释都提醒「加新字段要同步改 hashCode 与 equals」——这是因为派生配置会比较两份声明是否相等来决定要不要重建结构，漏改判等字段会导致「声明变了却没重建」这类静默 bug。

### Index 的开关集合

`Index` 相对简单：名字、`rankType`、`prefix`（是否支持前缀搜索）、`stemming`、`boolIndex`、`hnswIndexParams`、`interleavedFeatures`（posting 里是否交错存词频与字段长度），以及 `type`（枚举只有 `VESPA` 一项）。索引的别名存在 `aliases` 集合里，但 `equals` 特意排除别名——两个索引只有设置相同才算相等，别名不算。

### 三种声明组合的差别

把「只开索引」「只做属性」「双开」三种组合摆在一起，字段在检索通道上的可用性完全不同：

| 组合 | indexing 动词 | 全文检索 | 精确过滤/排序特征 | 存储成本 |
|---|---|---|---|---|
| 只开索引 | `index` | 可 | 不可（无属性列） | 一份倒排 |
| 只做属性 | `attribute` | 不可（无倒排） | 可 | 一份属性列 |
| 双开 | `index | attribute` | 可 | 可 | 倒排 + 属性两份 |

<figure class="wiki-viz" data-viz="vespa-sdfield-three-modes" data-kind="state-diff" data-title="只开索引、只做属性与双开三种声明的差异对比"></figure>

## 怎么实现的

### 第一步：`parseIndexingScript` 把文本变成脚本

`parseIndexingScript(schemaName, script)` 用 `ScriptParserContext`（带 linguistics、chunkers、embedders、generators）包住 `IndexingInput(script)`，调 `ScriptExpression.newInstance(config)` 产出脚本；解析失败把 `ParseException` 包成 `IllegalArgumentException("Failed to parse script '" + script + "'")`。这个重载默认用 `SimpleLinguistics` 与 `throwsOnUse` 的 chunker/embedder/generator——供测试用；真实部署会传入完整配置。脚本是后续一切判据的源头：字段有没有索引、有没有属性，不看开关位，看脚本里有没有对应表达式。

### 第二步：`setIndexingScript` 一边存脚本、一边建属性对象

`setIndexingScript` 先接受 null（转成空 `ScriptExpression`），把脚本存进 `indexingScript`，脚本为空就直接返回。非空时做三件事：若 `wasConfiguredToDoAttributing` 还没设过，就用 `doesAttributing()` 给它赋值；同样给 `wasConfiguredToDoIndexing` 赋值；然后用 `ExpressionVisitor` 遍历脚本，遇到 `AttributeExpression` 就取它的 `getFieldName()`（为 null 时用当前字段名），若 `attributes` 里没有同名属性，就 `addAttribute(new Attribute(schemaName, fieldName, fieldName, getDataType()))`。

这条链的关键含义是：**属性对象由脚本里的 `attribute` 动词自动创建**，不需要用户显式写 `attribute:` 块。用户写 `attribute: fast-search` 只是给已经存在的属性加参数。这也解释了场景里第二条怪事：没有 `indexing: attribute` 就写 `attribute: fast-search`，属性对象不存在，参数落不到任何结构上，派生期就会报「not created by the indexing statement」。

### 第三步：复合字段的索引脚本继承与追加

`setIndexingFromSchema` 在设置本字段脚本后调 `addIndexingScriptToStructFields`，把脚本递归追加到所有结构子字段。注释写得很清楚：结构子字段继承父字段的索引语句。而 `addIndexingFromSchema` 用于「针对某个结构子字段单独写的 indexing 语句」——它要把父语句先设好，再追加子字段自己的语句，所以有顺序要求。空脚本不继承，子字段保留自己的语句。这套「父语句铺底、子语句追加」的机制让复合字段的每个叶子都能带正确的索引行为。

### 第四步：`IndexingValidation` 做类型检查与冲突检测

`IndexingValidation.process` 用 `SchemaFieldTypes` 造一个 `TypeContext`，对每个字段的脚本调 `script.resolve(context)`，再用 `MyConverter` 遍历每条语句。`resolve` 会做类型推导：表达式链上的每一步都要类型兼容，不兼容就抛 `VerificationException`，`fail` 把它转成部署错误。`MyConverter.shouldConvert` 里还有一道冲突检测：若同一个 `OutputExpression` 的目标字段名已经出现在 `outputs` 且不在 `prevNames` 里，抛「Attempting to assign conflicting values to field '<name>'」——同一字段被写两次且中间没有 mutating 表达式清状态视为冲突。脚本一改，`prevNames` 就清空，允许后续重新赋值。

### 第五步：`IntegerIndex2Attribute` 把数值索引改写成属性

这是场景里第一条怪事的答案。处理器的判据是 `field.doesIndexing() && field.getDataType().getPrimitiveType() instanceof NumericDataType`：字段有 `index` 动词且数据类型是数值型。还要排除显式 `Index.Type.VESPA` 的情况——用户显式声明了 vespa 索引类型就不改写。满足条件的字段走 `MyVisitor` 收集已有 `AttributeExpression` 的字段名，再用 `MyConverter` 把所有 `IndexExpression` 转成 `AttributeExpression`；若某个索引名已经有同名属性，转换器返回 null（删掉这条重复的索引语句）。收尾打一条警告「Changed to attribute because numerical indexes ... is not currently supported」。

这个改写发生在派生期，所以用户写的 `index` 从未变成真正的倒排——运行期看到的是属性列。**「写了 index 却没有全文检索能力」是这种字段的真实下场**，而且只有警告没有报错。

### 第六步：`IndexingOutputs` 补全输出名并校验目标

`IndexingOutputs` 遍历每个字段脚本，`findSummaryTo` 先找出摘要字段目标，再用 `MyConverter` 转换脚本。它的职责在类注释里写得明白：把输出表达式的默认目标补成所属字段名、阻止任何输出写到非所属字段、把 `SummaryExpression` 展开成写所有合适的摘要字段。这一步把用户简写的 `indexing: index`（没写输出名）规范成「写到本字段名」的完整脚本，同时挡住写到别名字段的越权声明。`findSummaryToFromSummaryField` 还会在动态摘要变换且输入字段超过两个时跳过——那种复杂摘要交给搜索核的 summary rewriter 处理。

### 第七步：`AttributeProperties` 确认参数有归属

处理器的循环是：对 `schema.allConcreteFields()` 里的每个字段，遍历它的 `attributes` 里每个 `Attribute`，调 `attributeCreated(field, attribute.getName())`；`attributeCreated` 先看 `field.doesAttributing()`，再在该字段的属性表里找同名属性。若本字段没创建，再扫其它字段看是不是别处创建的（某些属性名确实由别的字段产出）；都找不到且 `validate` 为真时抛「Attribute '<name>' in field '<name>' is not created by the indexing statement」。这正是场景里第二条怪事的代码路径。

注意 `validate` 参数：部署校验开启时才抛错，否则只当警告。参数表本身与脚本的产出必须对齐，这是「参数是给结构的，不是结构本身」这条纪律的执行点。

### 第八步：`ValidateFieldWithIndexSettingsCreatesIndex` 拦住空声明

处理器先看 `validate`，为真才继续。默认造一份空的 `Matching` 与 `Ranking`，遍历每个字段：若 `doesIndexing()` 或 `doesAttributing()` 为真就跳过；否则比较字段的 `ranking` 与默认是否相等，不等抛「Fields which are not creating an index or attribute cannot contain rank settings」；`matching` 同理报 match settings。这是场景里第三条怪事的来源：**没有产出结构的字段不许带排序与匹配参数**，因为那些参数没有可作用的结构。

### 第九步：语言、匹配、归一化开关如何随脚本生效

`matching` 决定匹配类型（WORD 默认，另有 PREFIX/SUBSTRING/SUFFIX、EXACT 等）与大小写规则；`setMatchingType` / `setMatchingCase` / `setMatchingAlgorithm` 会把设置递归套到所有结构子字段，保证复合字段的每个叶子用同一套匹配语义。`stemming` 为 null 时 `getStemming(schema)` 回落到 `schema.getStemming()`；`URI` 类型在 `setDataType` 里有特殊默认：自动推断小写化、词干化设为 `NONE`。`normalizing` 用 `NormalizeLevel` 控制重音与大小写折叠。索引期与查询期各有独立的语言档案字段 `indexLinguisticsProfile` / `searchLinguisticsProfile` 与词元模式——两者分开是为了支持「索引用一套、查询用另一套」的场景，但设错会导致切词不一致的静默漏检。

### 第十步：三种组合在派生里的分流

双开字段的 `indexing: index | attribute` 解析出两条输出语句；派生阶段 `indices` 与 `attributes` 两张表都被填，分别进 `indexschema` 与 `attributes` 配置。只开索引的字段 `attributes` 表为空，只做属性的字段 `indices` 表为空。`doesAttributing()` 与 `doesIndexing()` 是这两个表是否参与派生的门控——但表本身可以被处理器（如 `AttributeProperties`）填充到「有参数但没产出」的状态，这时校验就会拦下。三种组合的最终结果：双开字段既进倒排又进属性列，付两份存储；只开一条通道的字段只在对应结构里出现，另一条通道的查询查不到它。

### 第十一步：张量字段的特殊路径

张量字段在 `populate` 阶段就检查稠密维度必须有 size，加 `type <tensorSpec>` 查询命令；`Attribute` 的 `tensorType` 装完整张量类型，`distanceMetric` 与 `hnswIndexParams` 决定近邻搜索用的距离度量与图参数。这意味着向量字段本质上是「带张量类型的属性字段」——它走属性通道，不走倒排；近似搜索由图参数与距离度量驱动，而不是文本索引。给张量字段配 `index` 动词会在 `IntegerIndex2Attribute` 之外的地方被类型检查拦下——因为张量不是数值基本类型，也不支持文本分词，脚本的 `resolve` 阶段会报类型不匹配。

### 第十二步：输入字段也要校验，不只校验输出

`IndexingInputs` 处理器负责两件事：把需要输入的表达式前面补上 `InputExpression(field.getName())`（`doConvert` 里 `exp.requiresInput()` 为真时套一层 `StatementExpression`），再用 `VerifyInputExpression` 遍历所有 `InputExpression`。后者的判据是 `schema.getField(referencedFieldName)` 非空且 `hasFullIndexingDocprocRights()` 为真，否则 `fail` 抛「Indexing script refers to field '<name>' which is neither a field in <document> nor a mutable attribute」。也就是说，脚本里引用了不存在的字段、或引用了一个不可变属性，部署同样会停。这条校验与输出侧的 `IndexingOutputs` 对称：**输入与输出两端都按字段名对齐到 schema 才知道的实体**，任何一端指向不存在的名字都会在部署期暴露。`SDField.hasFullIndexingDocprocRights()` 的判据是「非额外字段，或属性表里同名属性是 mutable 的」——额外字段只有做成可变属性才允许被别的字段脚本引用。

### 第十三步：显式设置与隐式产出是两回事，查法也不同

`SDField` 对索引与属性的查询刻意区分了「显式设置」与「隐式产出」。`getIndex(name)` 只查 `indices` 这张显式表，注释明确写着：即使返回 null，索引也可能由某条 indexing 语句隐式定义。`existsIndex(name)` 才把两者合并——先查 `indices`，再判 `name.equals(getName()) && doesIndexing()`，即「索引名就是本字段名且脚本里有 index 动词」也算存在。属性侧同理：`getAttribute()` 取 `attributes.get(getName())`，`getAttributes()` 返回整张表；`hasSingleAttribute()` 要求表里恰好一项且键就是本字段名。

这组 API 的存在说明一件容易被忽略的事：**用户在 `index` / `attribute` 块里写的设置，与 `indexing:` 语句产出的结构，是两条独立的信息来源**。处理器要改的是脚本（隐式产出），参数挂在显式表里；`AttributeProperties` 之所以必须校验两者对齐，正是因为机制本身允许它们不对齐。摘要字段还多一层惰性：`getSummaryField(name, create)` 在 `create` 为真且表里没有时现场 `new SummaryField(name, getDataType(), this)` 并写入，`addSummaryFieldSources` 对结构字段递归合并各子字段的目标，把整个结构包成摘要里的一个字段。

### 第十四步：为什么这些开关不能塞进运行期字段

从 `DocumentType` 那一侧看，`SDField` 的所有这些开关在派生后都不进运行期 `Field`——运行期只认名字、ID 与数据类型。这不是遗漏，而是刻意的边界：索引、属性、语言、匹配的规则在部署期就被派生进程消费成 `indexschema.cfg`、`attributes.cfg`、`summaries.cfg` 等配置，分发的只有这些配置，不分发 `SDField` 本身。于是同一个字段的「怎么存」与「怎么查」被彻底解耦：存储格式只认类型，查询行为只认派生配置。代价就是这一页反复强调的那条纪律——想理解一个字段的检索行为，必须回到 `.sd` 声明与派生配置，光看运行期类型一无所获。

把这一整节串起来看，派生期其实在做一件事：**把「一个字段的意图」翻译成「几条互不相同的物理结构」**。脚本是意图的载体，处理器是翻译规则，显式表是想保留的微调，校验器是翻译前后的对账。任何一处对账失败，翻译就不落地——这正是「写错不会拖到喂数据」的结构性原因：喂数据端拿到的已经是翻译完成的结果，根本没有再解释意图的机会。

<figure class="wiki-viz" data-viz="vespa-sdfield-validation-flow" data-kind="flow-chart" data-title="字段类型与索引模式不合时的派生校验分叉"></figure>

## 一次操作里数据怎么变

拿 `year` 字段的三种写法看声明在派生中的状态迁移：

1. **写法 A：`indexing: attribute | summary` + `attribute: fast-search`**。构造时 `populate` 加「type int」查询命令；`parseIndexingScript` 产出含 `AttributeExpression` 与 `SummaryExpression` 的脚本；`setIndexingScript` 遍历到 `AttributeExpression`，自动建 `Attribute`（type INTEGER），随后 `attribute: fast-search` 把 `fastSearch` 置真。`doesAttributing()` 真、`doesIndexing()` 假。`AttributeProperties` 检查通过，`attributes` 表进派生配置，C++ 侧建一列 fast-search 属性。注意这类整值属性列是每文档一行的形态，查询时按文档 ID 直接取值，因此既能做等值过滤，也能作为排序特征被第二相位读取。
2. **写法 B：`indexing: index`（数值字段）**。构造时同样加「type int」；脚本含 `IndexExpression`。`setIndexingScript` 不会自动建属性（没有 `AttributeExpression`）。`IntegerIndex2Attribute` 看到数值类型 + `doesIndexing()`，把 `IndexExpression` 转成 `AttributeExpression`，打警告。`IndexingValidation` 之后脚本已是属性输出，类型检查通过。最终只有属性列，没有倒排——用户写的 `index` 被静默改写。这条路径也说明处理器顺序有实际意义：改写必须在类型检查之前跑，否则残留的 `IndexExpression` 会在数值类型上触发类型不匹配而直接失败，而不是降级成属性。
3. **写法 C：`indexing: summary` 但写了 `rank: ...`**。脚本只有 `SummaryExpression`，`doesIndexing()` 与 `doesAttributing()` 都假。`ValidateFieldWithIndexSettingsCreatesIndex` 看到 ranking 不等于默认值，抛「cannot contain rank settings」，部署停在这里。
4. **写法 D：张量字段 `type tensor<float>(x[768])`，稠密维度没写 size**。构造时 `populate` 检查到 indexed 维度 size 为空，立刻抛「Dense tensor dimensions must have a size」，连脚本都没解析。

四种写法的失败点分布在构造期（D）、脚本解析期、派生校验期（B、C）与成功路径（A）。这就是「写错类型不会等到喂数据才炸」的具体含义：**几乎全部错误都在部署期被处理器拦住**。

更进一步看，四条路径的「观察者」各不相同：D 由字段构造器自己发现，B 由改写型处理器发现，C 由校验型处理器发现，A 则一路绿灯到配置产出。部署日志因此是排障的第一现场——每一种失败都对应一个具体的处理器类名与错误文案，而不是笼统的「字段声明有误」。把这张对照记在心里，下次看到部署失败就能先按文案反推是哪一类声明问题，而不必从喂数据端倒查。

## 关键取舍

**脚本即事实来源，布尔是派生值。** `doesIndexing()` / `doesAttributing()` 每次现场搜脚本，而不是读一个配置位。好处是脚本改了判据自动跟着变，不会出现「标志与脚本不一致」；代价是每次判断都要遍历表达式树，处理器反复调用时有一点开销。

**数值索引改写而不是报错。** 用户写 `index` 在数值字段上是历史遗留能力，处理器选择改写成 `attribute` 加警告，而不是拒绝部署。这让老应用包能继续跑，代价是「写了 index 却没有全文检索」这种静默语义变化，只有警告日志能提醒。

**属性参数与属性产出分离。** `attribute: fast-search` 只是参数，属性本体由 `attribute` 动词产出；`AttributeProperties` 强制两者对齐。这让参数与结构可以分块声明，代价是多了一道「参数找不到归属」的部署失败模式。

**索引与属性两张表各自独立。** 同名但不同类型，分别进倒排与属性配置。这让双开字段能同时支撑全文检索与精确过滤，代价是两份存储与两份一致性维护——改字段时要同时想清楚两条通道。

## 边界与常见误解

**误解一：以为 `attribute: fast-search` 会创建属性。** 不会。属性由 `indexing:` 脚本里的 `attribute` 动词自动创建；`attribute:` 块只给已有属性加参数。没有 `indexing: attribute` 就写参数会触发「not created by the indexing statement」。

**误解二：以为数值字段写 `indexing: index` 会得到全文索引。** 不会。`IntegerIndex2Attribute` 把数值字段的 `index` 改写成 `attribute`，只留一条警告。除非显式声明 `Index.Type.VESPA`，否则改写总会发生。

**误解三：以为 `doesIndexing()` 读的是一个配置布尔。** 它用 `ExpressionSearcher` 在 `indexingScript` 里搜 `IndexExpression`，是实时结果。相对地，`wasConfiguredToDoIndexing` 是脚本设置那一刻的历史快照，两者可能不一致。

**误解四：以为 `attributes` 与 `indices` 是同一张表按不同名字看。** 是两个独立的 `Map`，装 `Attribute` 与 `Index` 两个不相干的类。唯一关系是同名，而 `IndexingOutputs` 负责把缺省的输出名补成字段名。

**误解五：以为 `stemming: null` 表示不词干化。** null 表示「跟随 schema 默认」，`getStemming(schema)` 会回落到 `schema.getStemming()`。真要不词干化得显式写 `Stemming.NONE`（`URI` 类型在 `setDataType` 里就是这么自动设的）。

**误解六：以为张量字段也能开 `index` 全文索引。** 不能。张量是属性通道的类型，`populate` 只校验稠密维度 size、加类型查询命令；给张量配文本索引会在 `IndexingValidation` 的类型推导阶段被拦下。向量近邻走 `hnswIndexParams` 与 `distanceMetric`，不走倒排。

**误解七：以为结构子字段的 `indexing` 要逐个手写。** 父字段的脚本会通过 `setIndexingFromSchema` 递归追加到所有结构子字段；单独给某个子字段写的语句通过 `addIndexingFromSchema` 追加在父语句之后。空脚本不继承。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `config-model/src/main/java/com/yahoo/schema/document/SDField.java` | `SDField` | 声明期字段，索引/属性/语言开关的容器 |
| `config-model/src/main/java/com/yahoo/schema/document/SDField.java` | `populate` | 构造期按类型校验张量维度、加类型查询命令 |
| `config-model/src/main/java/com/yahoo/schema/document/SDField.java` | `setIndexingScript` | 存脚本并据 attribute 动词自动建属性对象 |
| `config-model/src/main/java/com/yahoo/schema/document/SDField.java` | `doesIndexing` / `doesAttributing` | 现场搜脚本判定索引/属性输出 |
| `config-model/src/main/java/com/yahoo/schema/document/Attribute.java` | `Attribute` | 属性类型、集合形态与存储开关 |
| `config-model/src/main/java/com/yahoo/schema/Index.java` | `Index` | 索引的 prefix、rankType、hnsw 等开关 |
| `config-model/src/main/java/com/yahoo/schema/processing/IndexingValidation.java` | `IndexingValidation` | 脚本类型解析与冲突输出检测 |
| `config-model/src/main/java/com/yahoo/schema/processing/IntegerIndex2Attribute.java` | `IntegerIndex2Attribute` | 数值字段 index 改写成 attribute |
| `config-model/src/main/java/com/yahoo/schema/processing/AttributeProperties.java` | `AttributeProperties` | 属性参数必须有产出归属 |
| `config-model/src/main/java/com/yahoo/schema/processing/IndexingInputs.java` | `IndexingInputs` | 补输入表达式、校验引用的字段可读 |
| `config-model/src/main/java/com/yahoo/schema/processing/IndexingOutputs.java` | `IndexingOutputs` | 补全输出名、校验输出目标、展开摘要字段 |

## 参考

- [Vespa 官方文档：字段与 indexing 语言](https://docs.vespa.ai/en/indexing.html)：`indexing:` 语句里 index、attribute、summary 三个动词的写法与语义。
- [Vespa 源码仓库：SDField 与派生处理器](https://github.com/vespa-engine/vespa/tree/master/config-model)：`SDField` / `Attribute` / `IndexingValidation` 等类的原始实现。
- [Vespa 官方文档：属性字段](https://docs.vespa.ai/en/attributes.html)：属性列的类型、fast-search、距离度量等开关的作用。

## 与主核 / AI 的关系

主核把索引与约束写在 catalog 的同一份定义里，Vespa 把一个字段的索引、属性、语言、匹配开关全压进 `SDField`，再由一组派生处理器逐项校验与改写。三条工程启示：

1. **让声明对象携带全部开关，让派生阶段成为唯一消费点。** `SDField` 不直接建索引，只声明意图；真正的结构由派生配置生成。这样一份声明能同时服务倒排、属性、摘要三端，而运行期不用背配置语义。
2. **校验要覆盖「参数 vs 产出」的一致性。** `AttributeProperties` 拦住「有参数没产出」，`ValidateFieldWithIndexSettingsCreatesIndex` 拦住「有设置没结构」。只校验语法不够，还要校验声明之间的语义依赖。
3. **静默改写要有日志。** `IntegerIndex2Attribute` 改写了用户的 `index` 却只留一条警告——这类「声明与实际行为不一致」的场景，正是给 agent 生成配置时最需要显式提示的地方：能报错就别静默改，非改不可就把改后结果回显给用户。
