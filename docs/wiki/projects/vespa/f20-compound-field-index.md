---
project: vespa
feature: compound-field-index
title: 复合字段展开：数组与结构体字段的索引化
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/schema/derived/IndexSchema.java
    symbols: [IndexSchema, derive, deriveIndexFields, deriveStructFieldIndexes, flattenField, getConfig, createIndexFieldConfig, createFieldSetConfig, IndexField, FieldCollection]
  - path: config-model/src/main/java/com/yahoo/schema/document/ComplexIndexFieldUtils.java
    symbols: [ComplexIndexFieldUtils, Mode, indexedStructFields, addIndexedStructFields, supportedIndexedStructFields, unsupportedIndexedStructFields, unsupportedReason, isSupportedIndexedStructField, doesIndexing]
  - path: config-model/src/main/java/com/yahoo/schema/processing/StructFieldIndexing.java
    symbols: [StructFieldIndexing, process, structFieldIndexingScript, annotateExpression]
  - path: config-model/src/main/java/com/yahoo/schema/derived/IndexingScript.java
    symbols: [IndexingScript, addExpression, getStructFieldIndexingScript]
  - path: config-model/src/main/java/com/yahoo/schema/document/SDField.java
    symbols: [SDField, usesStructOrMap, wasConfiguredToDoIndexing, setStructFieldIndexingScript, getStructFieldIndexingScript, getStructFields]
  - path: config-model/src/main/java/com/yahoo/schema/document/ComplexAttributeFieldUtils.java
    symbols: [ComplexAttributeFieldUtils, localStructFieldName, isPrimitiveType]
  - path: config-model/src/main/java/com/yahoo/schema/derived/Index.java
    symbols: [Index, Type, convertType, TEXT, INT64]
---

# 复合字段展开：数组与结构体字段的索引化

## 先讲个场景

你在 `.sd` 里声明了一个 `array<string>` 字段 `tags`，又声明了一个 `struct` 字段 `person`，里面嵌套 `name`、`city` 两个子字段。你对它们写下 `indexing: index`，期望像普通 `string` 字段那样全文搜索。部署之后你会发现：查询 `tags` 这个父字段本身命不中任何词项，真正能被搜到的是展开后的每个子字段——数组的 `tags` 保持字段名、类型被规约成元素类型；结构体的 `person` 则变成 `person.name`、`person.city` 两条独立索引。更微妙的是，结构体的子字段并不是随便什么类型都能开索引：只有 `string` 类型、且不在 `gram` 匹配模式下的子字段才被支持，一个 `int` 子字段或 `gram` 子字段会在派生期就被拒绝，整个应用包起不来。

这里最值得追问的是：你从头到尾没写过 `person.name` 这个索引名，也没写过「数组展开成一个维度、结构体展开成另一个维度」的规则，是谁在部署期把一棵复合字段的声明树拆成一堆叶子索引字段的？答案在 `IndexSchema.flattenField` 与 `ComplexIndexFieldUtils` 这条派生链上：前者负责把数据类型递归拆到叶子，后者负责判断哪些结构体子字段有资格成为索引。理解这条链，才能回答三个高频困惑——为什么父字段名查不到、为什么每个子字段是独立一段倒排、为什么一个不支持的子字段会让整个派生失败。这一页就沿着「声明 → 展平 → 派生 → 分发」四步走完这条链，并说明数组维度与结构体维度各自的展开规则。

<figure class="wiki-viz" data-viz="vespa-compfield-expand-tree" data-kind="tree-ops" data-title="复合字段按数组与结构体两个维度展开成叶子"></figure>

## 一句话职责

复合字段索引化指的是：部署期由 `IndexSchema` 调 `flattenField` 把 `ArrayDataType` 与 `StructuredDataType` 递归拆到叶子，为每个叶子生成一条独立 `IndexField` 并汇总成同名 `FieldSet`；结构体子字段由 `ComplexIndexFieldUtils` 用 `Mode` 与 `unsupportedReason` 过滤，不满足条件的在派生期报错，从而保证进索引的只有支持的叶子、不会建出半套索引。

## 机制是什么

### 展平发生在派生期，不在查询期

`IndexSchema` 是「文本索引字段的建造说明书」这一类派生物，它在部署期构造时就完成全部展开：`IndexSchema(Schema schema)` 先把用户字段集合收进 `fieldSets`，再调 `derive(schema)`。父类 `Derived.derive` 遍历文档字段与额外字段，对每个字段回调子类覆写的 `derive(ImmutableSDField, Schema)`。这个钩子先看 `field.usesStructOrMap()`：为真走 `deriveStructFieldIndexes`，否则走 `deriveIndexFields`。也就是说，判断「这是不是一个需要展开的复合字段」用的是 `usesStructOrMap()`，而不是看字段类型字符串——它递归检查字段底层是否含 struct 或 map。展开的产物在构造期就固定下来，写进 cfg；运行期查询不再做任何拆树动作。

### 两个展开维度：数组下标维度与结构体键名维度

`flattenField(Field field)` 是递归核心，按类型分三种情况。其一，若 `fieldType.getPrimitiveType() != null`，说明已经到叶子，直接返回 `List.of(field)`——这是递归终点。其二，若是 `ArrayDataType`，取 `getNestedType()` 造一个同名的内层 `Field`，递归展平它，然后把每个结果的字段名保持不变、类型包成 `DataType.getArray(...)` 返回。这里的关键在于：数组展开**不改变字段名**，只把类型从「数组的数组」逐层剥到元素类型再重新包一层数组——换句话说，数组维度不生产新名字，它只决定叶子字段的 collectiontype 是 `ARRAY`。其三，若是 `StructuredDataType`，遍历 `getFields()` 的每个子字段，递归展平后把子字段名用 `fieldName + "." + flatField.getName()` 拼出来——结构体维度才真正生产新名字，点号就是层级路径。任何既不是原始类型、又不是数组、结构体的类型都会走到 `throw new UnsupportedOperationException(fieldType.getName())`，这是「叶子类型不支持就拒绝」的第一道闸。

### 结构体子字段另有一套资格判定

`flattenField` 是通用展平，但结构体子字段要进索引还要过 `ComplexIndexFieldUtils` 这一关。`indexedStructFields(field)` 递归遍历 `field.getStructFields()`，只收集 `wasConfiguredToDoIndexing()` 为真的子字段——即用户确实在子字段上写过 `indexing: index` 的那些。`supportedIndexedStructFields(field, mode)` 再按 `isSupportedIndexedStructField` 过滤：首先 `Mode` 必须 `allowsIndexing()`（即 `ALLOW_ALONE` 或 `ALLOW`），否则理由为「struct field indexes are not enabled」；其次父字段自身不能 `wasConfiguredToDoIndexing()`（否则「the complex field itself has 'indexing: index'」）；再次子字段类型必须 `equals(DataType.STRING)`；再看模式非 `ALLOW` 时不能同时 `wasConfiguredToDoAttributing()`；最后 `getMatching().getType()` 不能是 `MatchType.GRAM`。这套判定把「哪些叶子能进倒排」收窄到 string 子字段的一个子集。

### 每个叶子一条 IndexField，同名字段汇成一个 FieldSet

`deriveIndexFields(ImmutableSDField, Schema)` 走完展平后，对每个 `flatField` 调 `deriveIndexFields(flatField, schema.getIndex(flatField.getName()))`：造一个 `IndexField(field.getName(), Index.convertType(field.getDataType()), field.getDataType())`，若 `definedIndex` 非空就 `setIndexSettings(definedIndex)`，然后 `fields.add(toAdd)`，并 `addFieldToCollection(field.getName(), field.getName())` 建一个隐式集合。若展平结果 `lst.size() > 1`，还会 `new FieldSet(fieldName)` 把每个 `flatField.getName()` 加进去，`fieldSets.put(fieldName, fieldSet)`。这就是「父字段名查得到」的实现真相：父名不是一个真实索引字段，而是一个字段集合的名字，查询引擎把集合展开成子字段集合。注意结构体路径走的是 `deriveStructFieldIndexes`：它只取 `supportedIndexedStructFields` 的子字段，固定以 `DataType.getArray(DataType.STRING)` 构造字段，再用 `structField.getIndex(structField.getName())` 取索引设置——文档注释明确「每个受支持的结构体子字段索引都是一个 string 数组，复合字段里每个元素对应一个元素」。

<figure class="wiki-viz" data-viz="vespa-compfield-posting-segments" data-kind="array-segments" data-title="展开后的叶子字段在倒排配置里各占一段"></figure>

## 数据结构长什么样

### flattenField 的三种输入三种输出

用三个例子把递归摊开。输入 `tags: array<string>`，类型 `ArrayDataType` 包着 `string`：先剥成同名内层 `string`，递归到叶子返回，再包回 `array<string>`，结果是一条字段 `tags`、collectiontype 为 `ARRAY`。输入 `scores: array<int>`，同理得到一条 `scores`、类型 `INT64`（`Index.convertType` 对 `NumericDataType` 返回 `Type.INT64`），collectiontype 仍是 `ARRAY`。输入 `person: struct{name:string, city:string}`，类型是 `StructuredDataType`：对每个子字段递归到叶子，拼出 `person.name`、`person.city` 两条字段，二者都是 `SINGLE`。输入 `rows: array<struct{f:string, n:int}>`：先剥数组，得到 struct 的展平结果 `rows.f`、`rows.n`，再包回数组，两条字段的 collectiontype 都是 `ARRAY`——这就是「数组维度 × 结构体键名维度」的组合，数组只改变 collectiontype、结构体才分裂名字。

### IndexField 承载的结构定义

展平后每条叶子变成一个 `IndexField`，字段有 `name`、`type`、`sdFieldType` 三个构造入参，外加 `prefix`、`interleavedFeatures` 两个开关。`setIndexSettings(Index index)` 只在 `type.equals(Index.Type.TEXT)` 时生效，写入 `index.isPrefix()` 与 `index.useInterleavedFeatures()`。`getType()` 把 `Index.Type.INT64` 映射成字符串 `INT64`、其余映射成 `STRING`；`getCollectionType()` 按 `sdFieldType` 判定：`WeightedSetDataType` 得 `WEIGHTEDSET`、`ArrayDataType` 得 `ARRAY`、其余 `SINGLE`。注意 `Index.Type` 只有 `TEXT`、`INT64`、`BOOLEANTREE` 三个常量，来自 `derived/Index.java` 的 `convertType`——它对 `StringFieldValue` 返回 `TEXT`、对 `Raw`/`PredicateFieldValue` 返回 `BOOLEANTREE`、对集合类型递归取 `getNestedType()`。这份结构定义里没有任何词项、文档号或位置，它只是说明书。`createIndexFieldConfig` 还把 `phrases(false)` 与 `positions(true)` 硬写进 cfg：前者说这个字段结构不单独声明短语索引开关，后者说每条 posting 都带位置信息——这正是短语查询在任何文本索引字段上都能工作的原因，不是某个字段被特殊优待。对复合字段而言，位置信息的粒度落在叶子上：`person.name` 的位置序列只记录 name 子字段里词元的偏移，与 `person.city` 的坐标互不相干，查询端按子字段取位置时不会串到别的叶子。

集合类型字段还有一处细节值得说清。`getCollectionType()` 对 `WeightedSetDataType` 返回 `WEIGHTEDSET`、对 `ArrayDataType` 返回 `ARRAY`、其余返回 `SINGLE`。结构体子字段路径固定传 `DataType.getArray(DataType.STRING)`，所以哪怕声明里 `person` 只出现一次，它派生的 `person.name` 在 cfg 里也是 `ARRAY`——因为一个 struct 子字段在一份文档里可能随父结构重复出现多次，Vespa 统一按 string 数组来承载它的取值序列。数组维度与结构体维度在这里合流：前者决定「这个叶子是不是多值容器」，后者决定「这个叶子叫什么名字」，两者互不干扰。

### FieldSet 与字段到集合的映射

`fields` 是 `List<IndexField>`，每个叶子一条；`collections` 是 `Map<String, FieldCollection>`，`addFieldToCollection(name, name)` 为每个叶子建一个与它同名的集合，集合里只有它自己；`fieldSets` 是 `Map<String, FieldSet>`，展平结果多于一条时，把「父字段名 → 所有子字段名」登记进去。`getConfig(IndexschemaConfig.Builder)` 把三者分别写成 `indexfield`、`fieldset`、`urifield` 三类配置块，并置 `explicituris(true)`。所以一份 `indexschema.cfg` 里同时有「叶子索引字段清单」与「父名到叶子名的展开表」两套信息：前者供 proton 为每个叶子建独立字典与 posting，后者供查询端把父名检索展开成多字段检索。

### 索引脚本里的 for_each_field 表达式

结构体子字段的「按路径取值」由 `StructFieldIndexing` 生成脚本。它在 `process` 里对每个 `usesStructOrMap()` 且非 `GeoPos.isAnyPos` 的字段调 `structFieldIndexingScript`：先 `new InputExpression(field.getName())`，再对每个受支持子字段加一个 `ForEachFieldExpression(ComplexAttributeFieldUtils.localStructFieldName(field, structField), annotateExpression(structField))`，最后 `new PassthroughExpression(field.getName())`，包成 `ScriptExpression`。`annotateExpression` 按子字段的 `MatchType` 选 `ExactExpression`（`EXACT`/`WORD`）或 `TokenizeExpression`（其余），并带上对应 annotator 配置。`localStructFieldName` 把内部全名 `parent.child` 去掉 `parent.` 前缀，还原成用户声明时的局部名——脚本里的路径是局部名，配置里的索引名是全路径，两者故意不同。这段脚本由 `IndexingScript.derive` 在 `usesStructOrMap()` 分支里通过 `getStructFieldIndexingScript()` 取出并 `addExpression`，且只在非 streaming 模式下生效。

## 怎么实现的

### 第一步：解析期把索引意图记在字段上

`.sd` 解析阶段，`ConvertParsedFields.convertStructField` 用 `field.getStructField(parsed.name())` 找到子字段，找不到就抛「Struct field ... has not been defined」。`convertCommonFieldSettings` 处理通用设置后，`structFieldIndexSettings(parsed)` 取出该子字段的 index 块设置：若设置非空而子字段没有 `wasConfiguredToDoIndexing()`，就抛错要求「the struct field to be indexed」；否则 `setStructFieldIndexSettings(indexSettings)`。源码注释点明「Whether this is a supported struct field index is validated later, as it depends on the search cluster」——解析期只记录意图，是否真的支持留到派生期按集群模式判定。这一步保证「用户写了索引但写错位置」能在最早阶段被发现，同时把「支持性」问题推迟到能拿到部署属性的阶段。

### 第二步：处理期生成结构体索引脚本

`Processing` 的处理器链里有 `StructFieldIndexing::new`。它在 `process(validate, documentsOnly)` 里先取 `ComplexIndexFieldUtils.Mode.of(schema)`：`Mode.of` 在 `schema.getDeployProperties()` 为空时返回 `ALLOW_ALONE`，否则从 `featureFlags().allowStructFieldIndex()` 取值并 `fromFlagValue` 解析成四态之一。随后遍历 `schema.allConcreteFields()`，对复合且非位置字段调 `structFieldIndexingScript`。这个函数内部再次用 `supportedIndexedStructFields(field, mode)` 取受支持子集——如果子集为空就直接返回空 `ScriptExpression`，不为这个字段生成任何 for_each_field 表达式。于是「不支持的子字段」在这一步被静默排除在脚本之外；注意这里用 `supported` 而非 `unsupported` 做过滤，脚本只覆盖合法叶子。

### 第三步：派生期按类型展平并生成叶子索引

`IndexSchema` 构造时触发 `derive(schema)`。钩子 `derive(field, schema)` 判 `usesStructOrMap()`：复合字段走 `deriveStructFieldIndexes`——只取 `ComplexIndexFieldUtils.supportedIndexedStructFields(field, Mode.of(schema))`，用 `DataType.getArray(DataType.STRING)` 造字段并补索引设置；非复合字段走 `deriveIndexFields`，其中先排除「既不 `doesIndexing()` 也不是 `isIndexStructureField()`」以及 `TensorDataType` 的字段，再 `flattenField(field.asField())`，为空就返回，否则逐叶子生成 `IndexField` 并登记 FieldSet。两条路径最终都落到 `fields.add(toAdd)` 与 `addFieldToCollection`——区别只在「结构体子字段固定按 string 数组走，普通字段按自身类型展平」。这一步是「展开成子字段分别索引」的落点：每个叶子在 `fields` 列表里占独立一项。

### 第四步：不支持的叶子在 unsupportedReason 处被判死

`ComplexIndexFieldUtils.unsupportedReason(field, structField, mode)` 是拒绝逻辑的单一出口：模式不允许、父字段自身开了索引、子字段类型不是 string、子字段同时开了 attribute（非 ALLOW 模式）、gram 匹配、路径不在数组元素或 map 值的直接子层、map 键类型非原始类型——任一命中就返回非空的 `Optional<String>` 理由，`isSupportedIndexedStructField` 用 `unsupportedReason(...).isEmpty()` 判真假。`doesIndexing(field, schema)` 则处理继承场景：子字段名含点号且顶层字段不在时返回真，顶层字段开了索引或脚本为空也返回真，否则要求「子字段显式配了索引且是受支持的结构体索引」。这套判定的意义在于：展开时每个候选叶子都过一遍同一把尺子，不支持的不会悄悄降级成别的索引形态，而是根本不进 `fields`——不会建出半套索引。

### 第五步：导出成 indexschema.cfg

`getConfig` 把 `fields` 映射成 `createIndexFieldConfig`：每条 `Indexfield.Builder` 填 `name`、`datatype`（`Datatype.Enum.valueOf(f.getType())`）、`prefix`、`phrases(false)`、`positions(true)`、`interleavedfeatures`；仅当 `collectiontype != SINGLE` 才写 `collectiontype`。`createFieldSetConfig` 把每个 FieldSet 的名字与子字段写进 `Fieldset.Builder`。`export` 构造 `IndexschemaConfig.Builder`、`getConfig` 后 `export(toDirectory, builder.build())`，父类 `Derived.export` 以 `getDerivedName()`（这里是 `indexschema`）拼出 `indexschema.cfg`。这份 cfg 随应用包分发，proton 据此为每条叶子建独立字典与 posting，查询端据此把父名展开成子字段集合。至此，用户在 `.sd` 里的一行复合字段声明走完了从解析、处理、派生到分发配置的完整旅程。

回看五步：解析期记录意图、处理期生成脚本、派生期展平并生成叶子、unsupportedReason 统一拒绝、导出成 cfg。复合字段索引化的本质是「在部署期把一棵声明树拆成一组彼此独立的叶子索引字段」，数组维度只改变 collectiontype、结构体维度生产点号路径名，而资格判定集中在 `ComplexIndexFieldUtils` 一处——这正是它不会建出半套索引的原因。

## 一次操作里数据怎么变

拿 `tags: array<string>`、`person: struct{name:string, city:string}`、`rows: array<struct{f:string, n:int}>` 三个字段各走一遍。

`tags`：`usesStructOrMap()` 为假，走 `deriveIndexFields`。`flattenField(field.asField())` 遇到 `ArrayDataType`，剥成同名 `string` 叶子再包回数组，得一条 `tags`（`array<string>`）。生成 `IndexField("tags", TEXT, array<string>)`，`getCollectionType()` 返回 `ARRAY`，`lst.size()==1` 不建 FieldSet。cfg 里一条 indexfield：`name=tags`、`datatype=STRING`、`collectiontype=ARRAY`。查询 `tags:"foo"` 直接扫这一条 posting。

`person`：`usesStructOrMap()` 为真，走 `deriveStructFieldIndexes`。`supportedIndexedStructFields` 收集显式配了索引且类型 string 的子字段，假设 `name`、`city` 都合格。对每条生成 `IndexField("person.name", TEXT, array<string>)` 与 `IndexField("person.city", TEXT, array<string>)`——注意这里固定用 `DataType.getArray(DataType.STRING)`，所以两条的 collectiontype 都是 `ARRAY`，因为一个 struct 字段在文档里可能出现多次取值，被当作 string 数组索引。由于这条路径直接调 `deriveIndexFields(Field, Index)`，不经过 `flattenField` 的 FieldSet 登记分支，`person` 这个名字本身不会自动成为 FieldSet——结构体路径的父名展开依赖调用方显式使用子字段路径。

`rows`：`usesStructOrMap()` 为真，同样走 `deriveStructFieldIndexes`，只有 `rows.f`（string 子字段）合格，`rows.n`（int）被 `unsupportedReason` 以「type ... is not string」拒绝。生成一条 `IndexField("rows.f", TEXT, array<string>)`。若 `rows.n` 也写了 `indexing: index`，它不会进 `fields`，也不会生成脚本表达式——它是「不支持的叶子」，被整条排除。三项放在一起看数组维度与结构体维度如何各司其职：数组维度把 collectiontype 变成 ARRAY，但字段名仍是 `tags`/`rows.f` 一个；结构体维度把名字拆成点号路径 `person.name`/`rows.f`，但 collectiontype 取决于有没有外层数组。资格判定则横切两个维度——`rows.n` 因为类型不是 string 被拒，它不会进 `fields`，不会生成脚本表达式，也不会在任何 cfg 块里留下残影。换句话说，被拒的叶子和从未声明过的叶子在产物上完全一样，这就是为什么不会建出半套索引。

若再来一个字段 `grades: array<int>`，它不含 struct 或 map，`usesStructOrMap()` 为假，走 `deriveIndexFields`；`flattenField` 剥数组后到 `int` 叶子，`Index.convertType` 把 `NumericDataType` 映射成 `INT64`，cfg 里得到一条 `name=grades`、`datatype=INT64`、`collectiontype=ARRAY` 的索引字段。注意它和 `rows.n` 的差别：`grades.n` 之所以能建索引，是因为整条字段走的是普通（非结构体子字段）派生路径；`rows.n` 被拒是因为结构体路径的子字段被限定为 string。同一类型 `int`，落在不同路径上命运不同——这正是「子字段资格判定」与「普通字段类型映射」两条规则的边界，排查时不能只看叶子类型，还要看它从哪条派生路径进来。

## 关键取舍

**递归展平 vs 声明期固定名字。** Vespa 选择部署期递归展平而不是让用户手写每个子字段索引名，好处是字段类型改动只需改一处声明，坏处是展开规则藏在 `flattenField` 的类型分支里，排查「某字段为什么没建索引」必须读源码。这也是为什么父名有时是 FieldSet（普通复合展平）、有时不是（结构体路径）——两种路径的汇总行为并不统一。

**统一资格判定 vs 分散校验。** 所有结构体子字段的支持性判定集中在 `unsupportedReason` 一处，`supported` 与 `unsupported` 两个列表都从它派生，脚本生成与索引派生共用同一把尺子。代价是这个函数条件分支多、与 `Mode` 四态强耦合，任何新增匹配类型都要回来改这里；好处是不会出现「脚本认了但索引不认」的半套状态。

**只索引 string 子字段 vs 通用类型。** 结构体子字段索引被限定为 `DataType.STRING` 且固定按 string 数组索引，放弃了对 int、tensor 等类型的子字段索引能力。这让 posting 结构与查询路径保持简单，代价是用户想对结构体里的数值字段做全文索引时无路可走——那些字段该走属性通道而不是倒排通道。

## 边界与常见误解

- **误解一：数组字段会按下标拆成 `tags[0]`、`tags[1]` 等多个索引字段。** 不会。`flattenField` 的 `ArrayDataType` 分支保持字段名不变，只把 collectiontype 设为 `ARRAY`；下标维度不生产新名字。
- **误解二：结构体子字段可以是任意类型。** 不可以。`unsupportedReason` 要求子字段 `equals(DataType.STRING)`，int 子字段、gram 匹配、map 键非原始类型都会被拒绝。
- **误解三：父字段名一定能查到。** 分情况。普通复合字段展平多于一条时会建同名 FieldSet，父名可展开查询；结构体路径走 `deriveStructFieldIndexes`，不进那个 FieldSet 分支，要按子字段全路径查。
- **误解四：一个不支持的子字段只会让那一个子字段建不出索引。** 不会。结构化索引的资格判定在派生期统一执行，`doesIndexing` 与 `supportedIndexedStructFields` 共用判定，不匹配的子字段被整体排除，不会退化成别的索引形态。
- **误解五：`flattenField` 会为张量字段生成索引定义。** 不会。`deriveIndexFields` 开头就用 `isTensorField(field)` 把张量字段排除，张量近邻走另一套配置；`flattenField` 遇到未知类型还会抛 `UnsupportedOperationException`。
- **误解六：`allow-struct-field-index` 关闭时还能建结构体子字段索引。** 不能。`Mode.of` 把 feature flag 解析成四态，`IGNORE`/`DISALLOW` 下 `allowsIndexing()` 为假，`unsupportedReason` 直接给出「struct field indexes are not enabled」。
- **误解七：脚本里的路径和配置里的索引名一样。** 不一样。脚本用 `localStructFieldName` 去掉父名前缀的局部名（如 `f`），cfg 里的索引名是点号全路径（如 `rows.f`）。
- **误解八：`indexschema.cfg` 里存着倒排 posting。** 不存。它只有 `Indexfield` 结构定义与 `Fieldset` 展开表，词项与 posting 由 proton 拿到 cfg 后自建。

<figure class="wiki-viz" data-viz="vespa-compfield-reject-fork" data-kind="flow-chart" data-title="叶子类型不支持时整条排除的判定分叉"></figure>

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `config-model/src/main/java/com/yahoo/schema/derived/IndexSchema.java` | `IndexSchema`、`flattenField`、`deriveStructFieldIndexes`、`deriveIndexFields`、`getConfig` | 展平、生成叶子索引与 FieldSet、导出 cfg |
| `config-model/src/main/java/com/yahoo/schema/document/ComplexIndexFieldUtils.java` | `ComplexIndexFieldUtils`、`Mode`、`supportedIndexedStructFields`、`unsupportedReason`、`doesIndexing` | 结构体子字段资格判定 |
| `config-model/src/main/java/com/yahoo/schema/processing/StructFieldIndexing.java` | `StructFieldIndexing`、`structFieldIndexingScript`、`annotateExpression` | 生成 for_each_field 索引脚本 |
| `config-model/src/main/java/com/yahoo/schema/derived/IndexingScript.java` | `IndexingScript`、`addExpression`、`getStructFieldIndexingScript` | 把结构体脚本接进索引脚本配置 |
| `config-model/src/main/java/com/yahoo/schema/document/SDField.java` | `SDField`、`usesStructOrMap`、`wasConfiguredToDoIndexing`、`setStructFieldIndexingScript` | 字段上的声明标记与脚本宿主 |
| `config-model/src/main/java/com/yahoo/schema/document/ComplexAttributeFieldUtils.java` | `ComplexAttributeFieldUtils`、`localStructFieldName`、`isPrimitiveType` | 路径局部名还原与 map 键类型判定 |
| `config-model/src/main/java/com/yahoo/schema/derived/Index.java` | `Index`、`convertType`、`Type`、`TEXT`、`INT64` | 数据类型到索引类型的映射 |

## 参考

- [Vespa 官方文档：Schema 字段与索引](https://docs.vespa.ai/en/reference/schema-reference.html#field)
- [Vespa 源码仓库：IndexSchema.java](https://github.com/vespa-engine/vespa/blob/master/config-model/src/main/java/com/yahoo/schema/derived/IndexSchema.java)
- [Vespa 官方文档：Struct field 索引](https://docs.vespa.ai/en/indices.html)

## 与主核 / AI 的关系

**与主核的关系**：复合字段展开对应主核里「复合类型列拍平成多个可索引列」的问题。主核值得借鉴的是把 `flattenField` 的展开规则与 `unsupportedReason` 的资格判定做成可查询元数据（哪条路径被展开、哪条被拒、为什么），而不是只把结果固化进 cfg——Vespa 这里要回答「为什么 `rows.n` 查不到」只能回读源码里的类型判定。

**与 AI 工程的关系**：给 agent 生成检索 schema 时，复合字段是最容易误配的一类：数组不会拆出下标名、结构体只索引 string 子字段、父名是否可查取决于走了哪条派生路径、`allow-struct-field-index` 开关还会改变行为。`flattenField` + `ComplexIndexFieldUtils` 给出三条可迁移纪律：其一，把展开规则收敛到一处递归函数，让新增类型只需改一个分支；其二，把「支持性判定」做成单一出口（`unsupportedReason`），生成与校验共用；其三，在派生期一次性拒绝不支持的叶子，绝不建半套索引。给 LLM 生成配置时，同样应该在落库前回答「这个复合字段会展开成哪些索引字段、哪些子字段被拒、父名怎么展开」，而不是等部署失败才回头猜。
