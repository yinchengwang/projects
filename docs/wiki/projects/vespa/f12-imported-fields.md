---
project: vespa
feature: imported-fields
title: ImportedFields：跨文档导入字段引用
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/schema/document/ImportedField.java
    symbols: [ImportedField, fieldName, reference, targetField, asImmutableSDField]
  - path: config-model/src/main/java/com/yahoo/schema/document/ImportedComplexField.java
    symbols: [ImportedComplexField, nestedFields, addNestedField, getNestedField, getNestedFields]
  - path: config-model/src/main/java/com/yahoo/schema/document/ImportedSimpleField.java
    symbols: [ImportedSimpleField, asImmutableSDField, ImmutableImportedSDField]
  - path: config-model/src/main/java/com/yahoo/schema/processing/ImportedFieldsResolver.java
    symbols: [ImportedFieldsResolver, resolveImportedField, validateDocumentReference, getTargetField, validateTargetField, registerImportedField, fail]
  - path: config-model/src/main/java/com/yahoo/schema/derived/ImportedFields.java
    symbols: [ImportedFields, getConfig, considerField, considerComplexField, considerSimpleField, createAttributeBuilder]
  - path: config-model/src/main/java/com/yahoo/schema/derived/AttributeFields.java
    symbols: [AttributeFields, deriveImportedAttributes, importedAttributes, getConfig]
---

# ImportedFields：跨文档导入字段引用

## 先讲个场景

你有一份 `music` 文档，里面有一个 `reference` 字段指向另一份文档类型 `artist`，存的是艺术家文档的 ID。搜索结果卡片想同时显示歌曲名和艺术家名字，但歌曲文档里根本没有 `artist_name` 这个字段——它只存在于被指向的 `artist` 文档里。传统做法有两种：一是在喂数据的时候把艺术家名字复制进歌曲文档，代价是艺术家改名时要回填所有歌曲；二是应用侧查到歌曲后再发一批请求去取艺术家文档，代价是每次查询多一跳网络、还要自己处理批量与缺失。Vespa 提供了第三条路：在 schema 里声明 `import artist_name as artist_name via reference`，把目标文档类型的字段当作本 schema 的一个字段来用。

这条声明看着简单，背后其实有一串必须成立的约束。目标字段必须是属性字段（attribute），不能是索引字段，也不能是 predicate 类型；`reference` 字段必须在当前文档类型里真实声明过；目标文档类型必须在 schema 集合里能按名找到。任一条件不满足，部署期就会抛 `IllegalArgumentException`。导入字段在结果里和本地字段长得一模一样，但运行时它不占本地存储——查询命中歌曲文档后，还要沿着 reference 定位到艺术家文档，再从那里取值。这页就顺着 `ImportedFieldsResolver` 的解析、`ImportedField` 的三元组结构、`derived.ImportedFields` 的配置生成一路讲下去，最后回答那个最实际的问题：什么时候该忍痛把字段复制成本地属性。

## 一句话职责

`ImportedFields` 把「通过 reference 字段指向的另一文档类型里的属性字段」注册成本 schema 的一个别名字段：声明期用 `TemporaryImportedField` 记录三个字符串，解析期由 `ImportedFieldsResolver` 校验引用与目标字段并生成 `ImportedField` 对象，派生期由 `derived.ImportedFields` 生成 `imported-fields.cfg`、由 `AttributeFields` 生成带 `imported` 标记的属性配置，让搜索后端在查询时沿引用跨类型取数，而应用侧只看到一个普通字段名。

## 机制是什么

### 导入字段是一个三元组：别名 + 引用字段 + 目标字段

`ImportedField` 是抽象基类，只有三个 final 字段：`String fieldName`（本 schema 里的别名）、`DocumentReference reference`、`ImmutableSDField targetField`。`DocumentReference` 自身也是两元组——一个 `Field referenceField`（当前文档类型里的引用字段）和一个 `Schema targetSchema`（被引用的文档类型对应的 schema）。`asImmutableSDField()` 是抽象方法，简单字段返回 `ImmutableImportedSDField`，复杂字段返回 `ImmutableImportedComplexSDField`。这个结构说明了一件事：导入字段从头到尾只是一段「怎么找到值」的指令，它不持有任何文档值，也不占用当前文档的存储列。

### 解析期把三个字符串变成三段对象

文法解析出来的 `ParsedSchema.ImportedField` 只有三个字符串：`asFieldName`、`refFieldName`、`foreignFieldName`。`ConvertParsedSchemas.convertImportField` 先查 `temporaryImportedFields().hasField(asFieldName)` 去重，再 `add(new TemporaryImportedField(...))`。真正的解析在 `ImportedFieldsResolver.process`：它调 `validateDocumentReference` 从 `references.referenceMap()` 按名字拿到 `DocumentReference`，再用 `getTargetField` 从 `reference.targetSearch().getField(targetFieldName)` 拿到目标字段，然后按目标字段的形状分派到不同解析路径。这一步把「声明期的字符串」钉死成「配置期可验证的对象引用」。

### 目标字段的形态决定解析路径

`resolveImportedField` 有五条分支：`GeoPos.isAnyPos` 走位置字段（额外注册一条 Z 曲线导入字段，再注册一个复杂字段）、`isArrayOfSimpleStruct` 走结构体数组、`isMapOfSimpleStruct` 走结构体映射、`isMapOfPrimitiveType` 走原始类型映射，其余走普通字段。复杂形态会建 `ImportedComplexField`，把嵌套成员按 `字段名.子名` 的前缀规则收进 `nestedFields`，`getNestedField("a.b")` 会按点号逐级下钻。这样查询侧看到的是一个扁平的点号字段名，而配置侧知道它对应的是目标结构体里的哪一层。

### 校验只认属性字段，不认索引字段

`validateTargetField` 的三条拒绝条件很硬：`!doesAttributing()` 报「Is not an attribute field. Only attribute fields supported」；`doesIndexing()` 报「Is an index field. Not supported」；类型等于 `DataType.PREDICATE` 报「Is of type 'predicate'. Not supported」。嵌套字段也走同一口径：`resolveImportedNestedField` 只在目标成员有 `getAttribute()` 时才注册，否则在 validate 模式下报「Is not an attribute field」，结构体里一个属性成员都没有时报「Is not a struct containing an attribute field」。这些约束解释了为什么导入字段不能当全文检索字段用——它的值要从另一篇文档的属性列里取，没有本地倒排可走。

### 它不解决什么

它不复制数据、不做实时同步、不保证目标文档一定存在。目标文档缺失或引用字段填错 ID 时，导入字段在结果里表现为取不到值，而不是查询报错；这属于数据质量问题，不属 schema 校验范围。它也不让导入字段参与本地索引：derived 阶段 `IndexingScript` 遇到 `isImportedField()` 直接跳过，`SchemaInfo` 也跳过它们不生成索引信息。想在导入字段上做过滤或排序可以，因为它本质上是属性；想对它做全文匹配不行。

### 上下游是谁

- **上游**：`.sd` 的 `import ... as ... via ...` 声明经 `ParsedSchema.addImportedField` 变成 `TemporaryImportedField`；`DocumentReference` 的 `referenceMap` 来自文档类型里声明的 reference 字段。
- **下游**：`derived.ImportedFields.getConfig` 产出 `imported-fields.cfg`，每条 attribute 带 `name`、`referencefield`、`targetfield` 三项；`AttributeFields.getConfig` 在 `FieldSet.ALL` 时把 `importedAttributes` 追加进 `AttributesConfig`，并置 `imported(true)`；`AddDataTypeAndTransformToSummaryOfImportedFields` 给导入字段的摘要字段补上类型与转换。
- **邻居**：`RankProfileTypeSettingsProcessor` 在排序配置里处理导入字段的类型设置；`ValidateFieldTypes` 对非导入字段做类型校验；`AdjustPositionSummaryFields` 处理位置类导入字段的摘要。

<figure class="wiki-viz" data-viz="vespa-imported-fields-cross-type-graph" data-kind="graph-relate" data-title="导入字段到源文档类型的跨类型指向图：声明期一条引用，运行时按引用取数"></figure>

## 数据结构长什么样

导入字段的数据形状可以分三层看：最里层是不可变字段视图，中间层是三元组对象，最外层是生成的配置 builder。三层都不是文档值的容器——它们只描述「值从哪里来」。

### `ImportedField` 家族

| 类 | 关键成员 | 用途 |
|---|---|---|
| `ImportedField`（抽象） | `fieldName`、`reference`、`targetField` | 别名 + 指向 + 目标字段的三元组 |
| `ImportedSimpleField` | 继承基类，`asImmutableSDField()` 返回 `ImmutableImportedSDField` | 标量或数组等简单字段 |
| `ImportedComplexField` | `nestedFields: LinkedHashMap<String, ImportedField>` | 映射/结构体等有嵌套成员的字段 |

`ImportedComplexField.addNestedField` 用 `fieldName() + "."` 作为前缀，断言子字段确实带这个前缀，再把去掉前缀的余串作为 key 存入 `nestedFields`。`getNestedField(name)` 支持点号多级下钻：遇到点号就拆成 super 与 sub，若 super 还是 `ImportedComplexField` 就递归下去。这套命名让 map 的 `key`、`value` 与结构体的子字段都以 `别名.子名` 的形式暴露。导出阶段 `considerComplexField` 对 map 类型分别取 `getNestedField("key")` 与 `getNestedField("value")`，对结构体数组则遍历 `getNestedFields()` 逐条展开。这里的关键是别名前缀与子名拼接完全靠字符串操作完成，`addNestedField` 的断言只检查前缀，不验证子字段在目标 schema 里是否真的存在——后者由解析阶段的目标字段解析保证。

### `DocumentReference`：连接两篇文档的桥

导入字段之所以能跨类型取值，全靠 `DocumentReference` 这条桥。它把「当前文档里的哪一列存着目标 ID」和「目标 ID 指向哪份 schema」绑在一起，是解析期校验的第一站。

`DocumentReference` 只有 `referenceField` 与 `targetSchema` 两个字段。`referenceField` 是当前文档类型里的一个 `Field`，它的值就是目标文档的 ID；`targetSchema` 是被引用文档类型对应的 `Schema`，用 `targetSearch()` 暴露。`ImportedFieldsResolver.validateDocumentReference` 从 `references.referenceMap()` 里按 `referenceFieldName` 查它——查不到就报 `Reference field 'x' not found`。也就是说，导入字段的合法性依赖两处声明同时成立：本 schema 里有这个 reference 字段，应用包里有这个目标 schema。

### 三阶段的数据形态

同一个导入声明在流水线上换了三次形状，理解这三次转换就能看懂为什么字段值不在任何一层里落地。

声明期是三个字符串（`asFieldName` / `refFieldName` / `foreignFieldName`），存在 `TemporaryImportedField` 里；解析期变成 `ImportedField` 对象，收进 `LinkedHashMap<String, ImportedField>` 并由 `ImportedFields` 包成不可修改视图；派生期再被 `getConfig` 拆成 `ImportedFieldsConfig.Attribute.Builder`，每条只保留 `name`、`referencefield`、`targetfield` 三个字符串。注意最后一步又被压回字符串——配置的消费者（搜索后端）只按名字做事，不认识 config-model 的对象。

三层的不可变程度也不一样：`TemporaryImportedField` 的字段是 final 的字符串，解析出的 `ImportedField` 三元组同样是 final，而 `ImportedComplexField.nestedFields` 是可变 map，只在解析期填充、导出期只读遍历。`ImportedFields.fields()` 把外层 map 包成 `Collections.unmodifiableMap`，所以配置期之后没人能往里加字段——想加导入字段必须回到 schema 声明重新部署。

<figure class="wiki-viz" data-viz="vespa-imported-fields-source-diff" data-kind="state-diff" data-title="本地字段与导入字段的结果来源差异：结果看不出差别，差别在多跳一次取数"></figure>

## 怎么实现的

### 第一步：文法声明落到 `TemporaryImportedField`

`ParsedSchema.addImportedField(asFieldName, refFieldName, foregnFieldName)`（源码参数名就拼成了 `foregn`）把三元组塞进 `importedFields` 列表。`ConvertParsedSchemas.convertImportField` 先检查 `temporaryImportedFields().hasField(f.asFieldName)`，重复别名直接抛 `Field already imported`，然后 `add(new TemporaryImportedField(...))`。此时没有任何目标字段存在性检查。

### 第二步：`ImportedFieldsResolver` 校验引用并解析目标

`process` 遍历 `schema.temporaryImportedFields().get().fields()`，逐条调 `resolveImportedField`，最后 `schema.setImportedFields(new ImportedFields(importedFields))`。`validateDocumentReference` 查 `references.get().referenceMap()`；`getTargetField` 用 `reference.targetSearch().getField(targetFieldName)`；`validateTargetField` 检查 attribute/index/predicate 三条。所有失败都经 `fail` 抛出带 schema 名与别名的 `IllegalArgumentException`，嵌套字段失败时用另一个重载注明 `(nested to '...')`。

### 第三步：按目标字段形状展开复杂字段

位置字段会额外创建一条 `TemporaryImportedField`，名字来自 `PositionDataType.getZCurveFieldName(importedField.fieldName())`，目标名来自目标字段的 Z 曲线名；先按普通字段解析这条 Z 曲线，再注册外层的 `ImportedComplexField`。结构体数组和两种 map 各走自己的 resolve 方法，把嵌套成员逐个注册为 `ImportedSimpleField` 并挂到 owner 上。重复别名在 `registerImportedField` 里再次检查，防止两条声明注册出同名顶层字段。

### 第四步：`derived.ImportedFields` 产出 imported-fields.cfg

`DerivedConfiguration` 构造 `derived.ImportedFields(schema)`，其 `derive` 从 `schema.importedFields()` 取回对象集合。`getConfig` 遍历所有字段，`considerField` 按是否 `ImportedComplexField` 分派：复杂字段由 `considerComplexField` 按目标形状拆成 key/value 或嵌套成员，GeoPos 位置字段本身跳过（Z 曲线那条已经单独注册）；简单字段由 `considerSimpleField` 检查——普通名字要求 `targetField.doesAttributing()`，带点号的名字要求 `getAttribute() != null`——通过的才进列表。最后 `createAttributeBuilder` 写三条：`name(field.fieldName())`、`referencefield(field.reference().referenceField().getName())`、`targetfield(field.targetField().getName())`。

### 第五步：属性配置给导入列打标记

`AttributeFields.deriveImportedAttributes` 把导入字段的 `Attribute` 收进单独的 `importedAttributes` map。`getConfig` 在正常属性之后，只有 `fs == FieldSet.ALL` 时才追加这批属性，并 `getConfig(..., true)` 让 `aaB.imported(imported)` 置位。这个分支很重要：导入字段不是每个 field set 都出现，只有全字段集合才带它们；这也从侧面说明它不参与普通索引字段集合的检索路径。

### 第六步：摘要与排序侧补齐

`AddDataTypeAndTransformToSummaryOfImportedFields.process` 遍历 `schema.allImportedFields()`：复杂字段的摘要走 `setAttributeCombinerTransform`，其余走 `setAttributeTransform`，后者在摘要字段类型未解析时用导入字段的实际类型回填（位置类型从 LONG + GEOPOS 转换推得）。`RankProfileTypeSettingsProcessor` 则处理导入字段在 rank profile 里的类型设置。至此，查询侧拿到的导入字段在类型系统与摘要配置上和本地字段对齐。

<figure class="wiki-viz" data-viz="vespa-imported-fields-query-sequence" data-kind="sequence-diagram" data-title="带导入字段的查询跨类型取数时序：先定位源文档再把字段并进结果"></figure>

## 一次操作里数据怎么变

把生命周期拆成部署期与查询期两段，就能看清导入字段「声明时是字符串、运行时是多跳取值」的两副面孔。

部署期，一条 `import` 声明从 `.sd` 文本走到 `TemporaryImportedField`，再被 `ImportedFieldsResolver` 变成 `ImportedField` 对象，最后在 `derived.ImportedFields.getConfig` 里被压成 `imported-fields.cfg` 的三元组。同时 `AttributeFields` 把导入属性写进 attributes 配置并打上 imported 标记，`AddDataTypeAndTransformToSummaryOfImportedFields` 把摘要字段的类型与转换补齐。这三份配置一起下发到搜索节点。

查询期，客户端只看到结果里的 `artist_name`，和本地字段没有任何区别。但后端拿到一条命中后要做额外的工作：先从当前文档的 reference 属性列读出目标文档 ID，再按这个 ID 去目标文档类型里定位文档，最后从目标文档的 `artist_name` 属性列取值填进结果。这条链多了一次文档定位与取值，命中数越多、目标文档越分散，代价越明显。若目标文档不存在或引用字段为空，结果里这个字段就是空的——查询本身不报错，这正是前面说的「数据质量问题不出错」的实际表现。

还有一层值得点明：导入值并不参与打分。它出现在结果里是为了展示或过滤，排序表达式若引用它，读到的是跨文档取回的属性值；这条路径与本地属性读走的是同一套 rank profile 类型设置，但代价不会被 `EXPLAIN` 之类的视图显性展示。把这一点和前面「结果无差别」放在一起看，就明白为什么低命中率查询会悄悄变慢。

再走一遍「字段类型不对」的路径：如果 schema 把 `artist_name` 声明成了 `index` 而不是 `attribute`，`validateTargetField` 会在部署期抛 `Is an index field. Not supported`；如果目标字段是 predicate 类型，抛 `Is of type 'predicate'. Not supported`；如果引用字段名拼错，`validateDocumentReference` 抛 `Reference field 'x' not found`。三条都在上线前拦住，不会等到查询时才发现取不到值——这正是配置期把三元组逐段校验的价值。

## 关键取舍

**省去二次取数 vs 多跳查询代价。** 导入字段把「应用侧两次请求」变成「后端一次请求内的跨文档取值」，省掉了网络往返与客户端拼接逻辑；代价是每次查询都可能在后端多做一次文档定位。命中率高、目标文档集中在同分片时，这个代价摊得薄；命中率低、目标文档散落各处时，延迟会明显放大。

**部署期强校验 vs 运行期宽容。** schema 层把「目标必须是属性字段」「引用字段必须存在」「目标字段必须存在」全部在部署期查死；运行期则不检查目标文档是否真的有值。这个取舍让配置错误尽早暴露，同时避免热路径为每条结果做多余的存在性检查。

**扁平别名 vs 嵌套结构。** `ImportedComplexField` 用 `别名.子名` 把 map 与结构体的嵌套成员拍平成点号字段名，换取查询语法简单；代价是 `getNestedField` 要按点号逐级递归，而且目标结构体必须至少有一个属性成员，否则部署期报错。

## 边界与常见误解

- **误解一：导入字段占本地存储。** 不占。它只是「别名 + 引用字段 + 目标字段」的指令，值在目标文档的属性列里，运行时跨文档取。
- **误解二：导入字段能做全文检索。** 不能。`validateTargetField` 明确拒绝索引字段，只接受 attribute；derived 阶段 `IndexingScript` 也跳过导入字段。
- **误解三：目标字段改名后导入自动跟着改。** 不会。目标字段名写在 `TemporaryImportedField` 的字符串里，改名后部署期 `getTargetField` 就查不到，报 `Not found`，必须同步改 schema 声明。
- **误解四：导入字段在每个 field set 里都出现。** 不是。`AttributeFields.getConfig` 只在 `fs == FieldSet.ALL` 时追加 `importedAttributes`，普通字段集合看不到它们。
- **误解五：目标文档缺失会让查询失败。** 不会。结果里该字段为空，查询照常返回；这是数据质量问题，不是 schema 校验范围。
- **误解六：导入字段不占本地存储，所以取数免费。** 不占存储不等于没有代价。每次命中都要走一次文档定位，命中分散时延迟会明显放大；这也是为什么元数据稳定时很多团队选择把它复制成本地属性，用一次回填成本换掉每次查询的随机读。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `config-model/src/main/java/com/yahoo/schema/document/ImportedField.java` | `ImportedField`、`asImmutableSDField` | 三元组抽象基类 |
| `config-model/src/main/java/com/yahoo/schema/document/ImportedComplexField.java` | `nestedFields`、`addNestedField`、`getNestedField` | 复杂字段的嵌套成员 |
| `config-model/src/main/java/com/yahoo/schema/document/ImportedSimpleField.java` | `ImportedSimpleField`、`ImmutableImportedSDField` | 简单字段实现 |
| `config-model/src/main/java/com/yahoo/schema/processing/ImportedFieldsResolver.java` | `resolveImportedField`、`validateTargetField`、`registerImportedField` | 解析与校验 |
| `config-model/src/main/java/com/yahoo/schema/derived/ImportedFields.java` | `getConfig`、`considerField`、`createAttributeBuilder` | imported-fields.cfg 生成 |
| `config-model/src/main/java/com/yahoo/schema/derived/AttributeFields.java` | `deriveImportedAttributes`、`importedAttributes` | 属性配置的 imported 标记 |
| `config-model/src/main/java/com/yahoo/schema/processing/AddDataTypeAndTransformToSummaryOfImportedFields.java` | `setTransform`、`setAttributeTransform` | 摘要类型与转换补齐 |
| `config-model/src/main/java/com/yahoo/schema/DocumentReference.java` | `DocumentReference`、`referenceField`、`targetSearch` | 跨文档引用的两元组 |

## 参考

- [Vespa 官方文档：导入字段](https://docs.vespa.ai/en/reference/schema-reference.html#import)
- [Vespa 官方文档：document reference](https://docs.vespa.ai/en/reference/document-references.html)
- [Vespa 源码仓库：config-model 模块](https://github.com/vespa-engine/vespa/tree/master/config-model)

## 与主核 / AI 的关系

**与主核的关系**：导入字段相当于主核里的「外键视图 + 延迟连接」——逻辑上有这一列，物理上它属于另一张表。区别在主核通常靠 JOIN 在查询时显式表达，而 Vespa 把它压进 schema 声明，让每个查询都隐形地多一跳。主核的执行画像能显示这一跳的代价（`EXPLAIN ANALYZE`、等待事件），Vespa 的这条跨文档取值链在查询计划里并不显性——这是主核值得坚持的诊断优势。

**与 AI 工程的关系**：RAG 应用里常见「主文档 + 元数据文档」的拆分，导入字段让 agent 用一个字段名就能取到元数据，不必在工具调用里拼二次查询。但要记住它的隐含代价：元数据文档分散时每次命中都多一次定位。若元数据稳定且读多写少，把它复制成本地属性字段往往更快；只有元数据频繁变化、复制成本高时，导入字段的「单一来源」优势才压过那一次多跳。
