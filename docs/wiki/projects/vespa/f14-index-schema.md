---
project: vespa
feature: index-schema
title: IndexSchema：文本倒排的派生结构
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/schema/derived/IndexSchema.java
    symbols: [IndexSchema, derive, deriveIndexFields, deriveStructFieldIndexes, flattenField, createIndexFieldConfig, getConfig, IndexField, getCollectionType, setIndexSettings, containsField]
  - path: config-model/src/main/java/com/yahoo/schema/derived/Index.java
    symbols: [Index, Type, convertType, TEXT, INT64, BOOLEANTREE]
  - path: config-model/src/main/java/com/yahoo/schema/derived/Derived.java
    symbols: [Derived, derive, getDerivedName, export]
  - path: config-model/src/main/java/com/yahoo/schema/derived/DerivedConfiguration.java
    symbols: [DerivedConfiguration, indexSchema, getIndexSchema, export]
  - path: config-model/src/main/java/com/yahoo/schema/document/ComplexIndexFieldUtils.java
    symbols: [ComplexIndexFieldUtils, supportedIndexedStructFields, Mode, unsupportedReason]
  - path: config-model/src/main/java/com/yahoo/schema/document/SDField.java
    symbols: [SDField, isIndexStructureField, doesIndexing, hasIndex, usesStructOrMap]
---

# IndexSchema：文本倒排的派生结构

## 先讲个场景

你在 `.sd` 里写下一行 `field body type string { indexing: index }`，部署后搜索 `body:"quick brown"` 能命中，`body` 字段的短语查询也能工作。但你从没在配置里写过「字典」「posting 表」「位置信息」这些词——你只说了「这个字段要建索引」。那么 C++ 核凭什么知道要为 `body` 建一张全文倒排、按什么分词、字典里放什么、posting 段里要不要带位置？答案就在 `IndexSchema` 这一步：它在部署期把你在 `.sd` 里那些「要不要索引」的声明，翻译成一份 `indexschema.cfg`，里面逐字段写清楚名字、数据类型、前缀开关、集合类型，以及是否带位置与交错特征。proton 拿到这份配置才动手建字典与 posting。

这份派生结构最容易被误解的一点是：它**不是倒排表本身**，而是倒排表的「建造说明书」。它甚至不负责建 posting，只负责说「这个字段该有一张 text 型倒排、collectiontype 是 ARRAY、prefix 打开」。真正把词项切成 token、把文档号串成 posting 链的是 C++ 侧的 searchlib 与 proton。理解这条分界，就能解释为什么一个纯属性字段（只写了 `attribute`）在 `IndexSchema` 里根本不会出现，也就自然查不到全文命中——不是查询端漏了它，而是派生阶段压根没为它生成倒排结构定义。这一页就把「声明 → 派生结构 → C++ 建 posting」这条三段链完整拆开，并说明复杂字段、张量字段、URI 字段分别在这张派生表里怎么落位。

<figure class="wiki-viz" data-viz="vespa-index-schema-three-stage" data-kind="arch-layers" data-title="字段声明到派生倒排再到 proton posting 的三段装配"></figure>

## 一句话职责

`IndexSchema extends Derived` 在部署期遍历 schema 的所有字段，为其中「做了索引且非张量」的字段派生一条 `IndexField` 结构定义，附上类型映射（`Index.convertType`）、前缀与交错特征开关、集合类型，并把展平后的复杂字段补成字段集合；最终经 `getConfig` 填出 `indexschema.cfg`，交给 C++ 核据此建字典与 posting。它只描述「要建什么索引结构」，既不建 posting，也不做运行期查询。

## 机制是什么

### 它在派生配置全家桶里的位置

`DerivedConfiguration` 是「一份 schema 的全部派生配置快照」的门面。构造时它一次性 new 出十来个派生物：`attributeFields`、`summaries`、`indexingScript`、`indexInfo`、`schemaInfo`、`indexSchema`、`importedFields` 等等，`indexSchema = new IndexSchema(schema)` 就在其中。关键前提是 `if (!schema.isDocumentsOnly())`——纯文档定义（没有搜索声明）的 schema 整个派生环节都被跳过，`indexSchema` 保持 null。也就是说 `IndexSchema` 只在「这是个可搜索的 schema」时才存在。导出时 `export` 依次写各份 cfg，`indexSchema.export(toDirectory)` 负责生成 `indexschema.cfg`。

它不是孤立工作的。`attributeFields` 与 `indexSchema` 是两条并行的派生线：同一个字段可以同时出现在两份配置里——既做属性又做索引，这在 Vespa 里是合法的；也可以只出现在一边。理解这一点，就不会把 `IndexSchema` 当成「所有字段的总清单」，它只是「文本索引字段的清单」。

### 遍历骨架来自父类 Derived

`IndexSchema` 自己不写遍历逻辑，而是继承 `Derived`。`Derived.derive(Schema)` 做了四件事：`setName(schema.getName())` 把派生物命名成 schema 名；`derive(schema.getDocument(), schema)` 遍历文档字段；`for (Index index : schema.getExplicitIndices())` 处理显式索引声明；`for (SDField field : schema.allExtraFields())` 处理额外字段；最后 `schema.allImportedFields().forEach(...)` 处理导入字段。`derive(SDDocumentType, Schema)` 再用 `document.fieldSet()` 逐字段调 `derive(sdField, schema)`，并跳过 `isExtraField()` 的字段。

`IndexSchema` 覆写的是 `derive(ImmutableSDField field, Schema schema)` 这个钩子：它先判 `field.usesStructOrMap()`，是则走 `deriveStructFieldIndexes`，否则走 `deriveIndexFields`。这个「父类管遍历、子类管单字段处理」的分工，是理解整个 derived 包的关键——`AttributeFields`、`IndexInfo`、`Summaries` 都是同一套骨架，只是钩子里的动作不同。构造器 `IndexSchema(Schema schema)` 先 `fieldSets.putAll(schema.fieldSets().userFieldSets())`，把用户自定义字段集合先收进来，再 `derive(schema)` 触发父类遍历。

### 它管的是「结构定义」不是「数据」

`IndexSchema` 产出的 `IndexField` 只有名字、类型、前缀、集合类型、交错特征这几项，没有任何词项、文档号或位置。这份结构定义经 `getConfig` 变成 `IndexschemaConfig.Builder`：每个字段一个 `Indexfield.Builder`，填 `name`、`datatype`、`prefix`、`phrases(false)`、`positions(true)`、`interleavedfeatures`；集合类型非 `SINGLE` 时才写 `collectiontype`；字段集合写成 `Fieldset.Builder`；URI 字段写成 `Urifield.Builder`，并置 `explicituris(true)`。注意 `positions(true)` 是硬写死的——这解释了为什么短语查询总能读位置：不是某个字段的特殊配置，而是派生阶段对所有文本索引字段统一打开的结构开关。

### 它不解决什么

`IndexSchema` 不决定分词器（那是索引语言脚本与 linguistics 组件的事），不建字典与 posting（那是 C++ 核的事），不算 BM25（那是 `bm25_feature` 的事），也不处理张量近邻（张量索引明确排除在这份配置之外）。它守的只是「哪些字段需要文本倒排结构、每个结构长什么样」这一条线。下表把三段职责分开：

| 段 | 谁负责 | 产出 |
|---|---|---|
| 声明 | `.sd` 的 `indexing: index` 与 `index` 块 | SDField 上的索引标记与 Index 设置 |
| 派生 | `IndexSchema` + `Index.convertType` | `indexschema.cfg` 里的 Indexfield 列表 |
| 建结构 | C++ proton / searchlib | 字典、posting 链、位置数据 |

<figure class="wiki-viz" data-viz="vespa-index-schema-posting-layout" data-kind="struct-layout" data-title="倒排结构里字典项与 posting 段的字段布局"></figure>

## 数据结构长什么样

### fields：核心的 IndexField 列表

`private final List<IndexField> fields` 是派生的主产物，每个元素是一条 `IndexField`。它持有 `name`（字段名）、`type`（`Index.Type`）、`sdFieldType`（原始 `DataType`）、`prefix`、`interleavedFeatures` 五个字段。`getType()` 把内部类型折成两个导出值：`INT64` 或 `STRING`——注意 `Index.Type` 明明有 `TEXT`、`INT64`、`BOOLEANTREE` 三种，但导出时只剩 text→`STRING`、int64→`INT64`，其余也走 `STRING`。`getCollectionType()` 看原始数据类型：`WeightedSetDataType` → `WEIGHTEDSET`，`ArrayDataType` → `ARRAY`，其余（含 null）→ `SINGLE`。这个「原始类型决定集合类型」的映射，是后面理解多值字段怎么落进倒排结构的钥匙。

`IndexField.setIndexSettings(com.yahoo.schema.Index definedIndex)` 只在 `type == Index.Type.TEXT` 时生效，从 `Index` 对象里取 `isPrefix()` 与 `useInterleavedFeatures()` 赋进来。也就是说前缀搜索与交错特征只对文本型索引有意义，整数型索引拿不到这两个开关。

### collections 与 fieldSets：复杂字段的展平落点

`collections` 是一个 `Map<String, FieldCollection>`，用 `getCollection(name)` 惰性创建、`addFieldToCollection(fieldName, name)` 追加成员。有意思的是 `FieldCollection` 标了 `@SuppressWarnings("UnusedDeclaration")`——它当前只被填充、没有被 `getConfig` 消费，是历史保留的物理视图概念。真正导出的是 `fieldSets`。

`fieldSets` 初始装入 `schema.fieldSets().userFieldSets()`（用户自定义集合），派生过程中当 `lst.size() > 1`（一个字段展平成多个子字段）时，再 `put` 一个以原字段名命名的 `FieldSet`，把每个展平子字段 `addFieldName`。这份集合最终经 `createFieldSetConfig` 导出成 `IndexschemaConfig.Fieldset`，让查询端能把「一组展平字段」当一个逻辑索引用。

### uriFields 与类型映射 Index

`uriFields` 是 `LinkedHashSet<String>`，`isUriField` 判定字段类型（必要时剥掉一层 `CollectionDataType` 取嵌套类型）是否等于 `DataType.URI`，是就把字段名收进去。导出时它们成为 `Urifield` 列表，配 `explicituris(true)`——这是 URI 字段能用 `exact` 匹配的前提。

类型映射由独立的 `derived/Index.java` 负责。`Index.Type` 有三个静态实例：`TEXT("text")`、`INT64("long")`、`BOOLEANTREE("booleantree")`。`convertType(DataType)` 用 `fieldType.createFieldValue()` 造一个值再判类型：`NumericDataType` → `INT64`；`StringFieldValue` → `TEXT`；`Raw` 或 `PredicateFieldValue` → `BOOLEANTREE`；`CollectionDataType` 递归取嵌套类型；其余抛 `IllegalArgumentException("Don't know which index type to convert ... to")`。这条递归让 `array<string>` 与 `weightedset<string>` 都折成 `TEXT`，与前面集合类型单独记录形成互补：类型说「建什么倒排」，集合类型说「一个文档里有几个值」。

### 派生配置的开关来源

`Index` 对象（注意与 `derived.Index` 不同，这里是 `com.yahoo.schema.Index`，声明期索引块）携带 `prefix` 与 interleaved 特征开关。`IndexSchema.deriveIndexFields(Field, com.yahoo.schema.Index)` 用 `schema.getIndex(flatField.getName())` 取到它，非空就 `setIndexSettings`。这意味着逐字段的 `index` 块可以直接影响导出的倒排结构：写 `{ index: body { prefix: true } }` 会把 `body` 的 `prefix` 打开。`setIndexSettings` 内部再判 `type.equals(Index.Type.TEXT)`，只有文本型字段才真正接受这两个开关，整数倒排即使写了 index 块也不会带前缀能力。这种「设置挂在字段上、是否生效看派生出的类型」的处理，让声明期配置保持简单：用户不必预先知道字段会被映射成哪种索引类型。

把这四类容器合起来看，`IndexSchema` 的状态其实很小：`fields` 是可导出成 cfg 的主产物，`fieldSets` 容纳用户集合与展平补出的集合，`uriFields` 单独记录 URI 字段，`collections` 只是保留字段到物理集合的默认归属。四者共用同一个 schema 输入、在同一次 `derive` 遍历里被填充，互不覆盖（除同名字段集合的 put 覆盖外）。导出时只有前三样进入 `IndexschemaConfig`，`collections` 不落盘——这一点从 `getConfig` 的代码就能直接确认，它只写 indexfield、fieldset、urifield 三组。理解哪些容器落盘、哪些只留在内存里，是读这份派生类时最容易忽略、却直接影响「为什么配置里看不到某样东西」的细节。

<figure class="wiki-viz" data-viz="vespa-index-schema-skip-branch" data-kind="flow-chart" data-title="未开索引与张量字段被跳过倒排派生的分叉"></figure>

## 怎么实现的

### 第一步：构造器先接管用户字段集合

`IndexSchema(Schema schema)` 只有两行有效动作：`fieldSets.putAll(schema.fieldSets().userFieldSets())` 与 `derive(schema)`。先装入用户集合这一步看似寻常，却决定了后面展平补出的集合与用户集合共存于一张 `LinkedHashMap`：用户集合先入、展平集合后入，同名的展平集合会覆盖用户集合的条目。理解这个顺序，才能在排查「为什么我的 fieldset 配置没生效」时想到去看是不是被子字段展平覆盖了。

### 第二步：父类 derive 决定遍历什么

`derive(schema)` 调的是父类 `Derived.derive`。它先 `setName(schema.getName())`，然后对 document 的 `fieldSet()` 里每个非 extra 字段调 `derive(sdField, schema)`。这里的 `derive` 是动态分派到 `IndexSchema` 覆写的版本，所以每个文档字段会进入 `IndexSchema` 自己的判定。之后父类还遍历 `schema.getExplicitIndices()`、`schema.allExtraFields()`、`schema.allImportedFields()`，但 `IndexSchema` 只覆写了 `derive(ImmutableSDField, Schema)`，没有覆写 `derive(Index, Schema)`——所以显式索引块本身不会单独产出 IndexField，它只是作为设置来源，在字段遍历时经 `schema.getIndex(name)` 被读取。

### 第三步：单字段入口先做复杂字段分流

`derive(ImmutableSDField field, Schema schema)` 第一行判 `field.usesStructOrMap()`。真则 `deriveStructFieldIndexes(field, schema); return;`，假则 `deriveIndexFields(field, schema)`。这条分叉把「普通字段」与「struct/map 复杂字段」送到两条完全不同的加工线，而且复杂字段线直接 return，不会再做普通派生。这是理解复杂字段为什么表现特殊的第一把钥匙：它压根不进普通派生函数。

`usesStructOrMap` 是 `SDField` 上的判定，基于字段的 DataType 是否为结构化或 map 类型。普通标量、数组、weightedset 都走普通线；struct 和 map 走复杂线。

### 第四步：普通字段的三重跳过条件

`deriveIndexFields(ImmutableSDField field, Schema schema)` 开头是一段带注释的跳过逻辑：`if ((!field.doesIndexing() && !field.isIndexStructureField()) || isTensorField(field)) return;`。注释写着「Indexes for tensor fields are NOT part of the index schema for text fields」。三个跳过条件要逐个看：`!field.doesIndexing()` 表示字段没开索引；`!field.isIndexStructureField()` 表示它也不是索引结构字段（后者由 `SDField.setIndexStructureField` 设置，服务于某些特殊结构字段）。两者同时为真才跳过——也就是说「开了索引」或「是索引结构字段」任一成立就会被处理。第三个条件 `isTensorField(field)` 判定 `field.getDataType() instanceof TensorDataType`，张量字段无条件跳过。

这里可以直接回答开头那个场景问题：一个只写了 `attribute` 的字段，`doesIndexing()` 为 false、`isIndexStructureField()` 为 false，被第一个条件拦下，永远不会进 `fields` 列表——所以它查不到全文命中，因为压根没为它派生倒排结构定义。

### 第五步：展平把复杂类型拆成标量字段

通过跳过条件后，`List<Field> lst = flattenField(field.asField())`，空则 return。`flattenField(Field field)` 是递归函数：primitive 类型直接 `List.of(field)`；`ArrayDataType` 造一个嵌套类型的新 Field 再递归，把结果每项的 DataType 再包一层 array；`StructuredDataType` 遍历每个 childField 递归，把结果字段名拼成 `fieldName + "." + flatField.getName()`；其余抛 `UnsupportedOperationException(fieldType.getName())`。

这段递归有两个关键效果。其一，`array<string>` 会变成一个名为原字段名、类型为 `array<string>` 的字段（因为 primitive 递归后重新包 array）；其二，`struct` 会按点号路径展开成多个子字段，`array<struct>` 会展开成 `field.sub1`、`field.sub2` 这样的数组子字段。这就是为什么短语查询能作用于 struct 内字段——它们在派生期就被展平成独立的索引字段了。

### 第六步：URI 归类与逐展平字段派生

展平后先 `if (isUriField(field)) uriFields.add(fieldName)`，把原字段（注意是原字段名，不是展平名）记入 URI 集合。然后 `for (Field flatField : lst) deriveIndexFields(flatField, schema.getIndex(flatField.getName()))`——对每个展平字段派生一条 IndexField，并传入它自己的索引设置（可能为 null）。最后 `if (lst.size() > 1)` 造一个以原字段命名的 `FieldSet`，把所有展平字段名加进去并 `put` 进 `fieldSets`。

这一串动作解释了三件事：URI 识别看的是原字段而非展平字段；每个展平字段独立带自己的 `index` 块设置；多子字段会自动生成一个字段集合，让查询端能一次覆盖所有展平子字段。

### 第七步：单条 IndexField 的构造

`deriveIndexFields(Field field, com.yahoo.schema.Index definedIndex)` 是真正产出结构定义的地方：`IndexField toAdd = new IndexField(field.getName(), Index.convertType(field.getDataType()), field.getDataType())`。类型由 `Index.convertType` 从 DataType 映射，`sdFieldType` 保留原始类型供 `getCollectionType` 判定。`if (definedIndex != null) toAdd.setIndexSettings(definedIndex)`，最后 `fields.add(toAdd)` 与 `addFieldToCollection(field.getName(), field.getName())`——每个字段默认进一个与自己同名的 collection。这条「隐式集合」是历史遗留，当前 `collections` 未被导出，但保留着字段到集合的默认归属关系。

### 第八步：类型映射的递归与失败路径

`Index.convertType` 先看 `fieldType.createFieldValue()`，再按值类型分派。`NumericDataType` 走 `INT64`，`StringFieldValue` 走 `TEXT`，`Raw` 与 `PredicateFieldValue` 走 `BOOLEANTREE`，`CollectionDataType` 递归剥嵌套层。这个顺序意味着 `array<int>` 先命中 `CollectionDataType` 递归，内层 `NumericDataType` 映射成 `INT64`；`weightedset<string>` 递归后映射成 `TEXT`。不支持的类型（如未被前面分支覆盖的复杂 DataType）会抛 `IllegalArgumentException`，消息里带着无法转换的 fieldType 全称。这是派生期失败，不是查询期失败——部署时会直接报出来。

### 第九步：复杂字段走 struct-field-index 支路

`deriveStructFieldIndexes(ImmutableSDField field, Schema schema)` 只在复杂字段线被调用。它遍历 `ComplexIndexFieldUtils.supportedIndexedStructFields(field, ComplexIndexFieldUtils.Mode.of(schema))`，对每个受支持的 struct 子字段造一个 `new Field(structField.getName(), DataType.getArray(DataType.STRING))`，再用 `structField.getIndex(structField.getName())` 的设置派生一条 IndexField。源码注释说明：每个受支持的 struct 字段索引都是一个 string 数组，数组每个元素对应复杂字段里的一个元素，索引设置（如 enable-bm25）来自 struct-field 块里的 index 声明。

`ComplexIndexFieldUtils` 的 `Mode` 有四个值：`IGNORE`（不支持、告警）、`DISALLOW`（不支持、部署失败）、`ALLOW_ALONE`（支持、但排除同时做属性的 struct 字段）、`ALLOW`（全支持）。`Mode.of(schema)` 从部署属性 `featureFlags().allowStructFieldIndex()` 读出模式，无部署属性时默认 `ALLOW_ALONE`。`unsupportedReason` 列出不支持的原因：模式未开启、复杂字段自身配了 `indexing: index`、struct 字段类型非 string、与 attribute 同时配置（非 ALLOW 模式）、gram 匹配、路径不在受支持形状内。这套严格约束保证只有能被表示成 string 数组的 struct 字段才进倒排派生。

### 第十步：显式索引块不单独产出字段

回到父类 `Derived.derive` 里的 `for (Index index : schema.getExplicitIndices()) derive(index, schema)`。`IndexSchema` 没有覆写 `derive(Index, Schema)`，父类实现是空方法。所以显式索引声明不会直接产出 IndexField；它们的作用是在字段派生时经 `schema.getIndex(flatField.getName())` 被查到，作为 `definedIndex` 传入 `deriveIndexFields`。这个设计把「字段是主体、索引是附属设置」的关系固定下来：倒排结构永远按字段产出，索引块只是修饰字段。

### 第十一步：导出把结构定义写成 cfg

`getConfig(IndexschemaConfig.Builder icB)` 是收口。它用三条 stream 替换式写法一次性写入：`icB.indexfield(fields.stream().map(IndexSchema::createIndexFieldConfig).toList())`、`icB.fieldset(...)`、`icB.urifield(...)`，再 `icB.explicituris(true)`。`createIndexFieldConfig(IndexField f)` 逐项填 Builder：`.name(f.getName())`、`.datatype(Enum.valueOf(f.getType()))`、`.prefix(f.hasPrefix())`、`.phrases(false)`、`.positions(true)`、`.interleavedfeatures(f.useInterleavedFeatures())`，集合类型非 SINGLE 才 `.collectiontype(...)`。这里 `phrases(false)` 与 `positions(true)` 是写死的常量——不启用短语特征但保留位置数据，正是 phrase 查询能工作而 phrase 打分特征不参与默认配置的原因。

`export(String toDirectory)` 造一个 `IndexschemaConfig.Builder`，`getConfig(builder)` 后 `export(toDirectory, builder.build())`，父类 `Derived.export` 把它序列化成 `indexschema.cfg`。至此派生的结构定义落到磁盘，供配置分发给内容节点。

### 第十二步：查询端如何使用这份结构

`IndexSchema` 本身到此为止，但理解它产出的 `positions(true)` 与 `collectiontype` 如何被消费，才能明白图里 posting 段的由来。C++ 核读 `indexschema.cfg`，为每个 Indexfield 建字典：词项 → posting 链。`positions(true)` 让 posting 里除文档号外还带词在字段内的位置序列——短语查询 `body:"quick brown"` 要先查两个词各自的 posting，再按位置相邻性过滤，没有位置就无法判断相邻。`collectiontype(ARRAY)` 告诉核一个文档可能有多个值，位置序列要按值分段。前缀开关让 `quick*` 能命中 `quickly`。这些运行期行为全部由派生阶段那几个布尔值触发，字段声明里一个 `indexing: index` 就统摄了这一整串结构决策。

回看这十二步，`IndexSchema` 的工作可以概括成一句话：把「哪些字段要文本倒排」这个声明级问题，翻译成「每个字段一条 Indexfield、带类型/集合/位置/前缀开关」的结构级清单，再交给 C++ 核去建真正的字典与 posting。它不碰数据、不碰分词、不碰打分，守的只是结构定义这一层。理解这条边界，前面那个「属性字段查不到全文命中」的问题就有了确定答案：派生阶段根本没为它生成结构定义。

## 一次操作里数据怎么变

拿一份具体 schema 走一遍。假设有 `schema music { document music { field title type string { indexing: index | summary } field tags type array<string> { indexing: index | attribute } } fieldset default { fields: title, tags } }`。部署时 `DerivedConfiguration` new 出 `IndexSchema`，构造器先把 `userFieldSets` 里的 `default` 收进 `fieldSets`；再 `derive(schema)` 触发 `Derived.derive`。

遍历 document 字段先到 `title`。`usesStructOrMap()` 为 false，走 `deriveIndexFields`。`doesIndexing()` 为真（脚本里有 `index`），`isTensorField` 为 false，不被跳过；`flattenField` 对 primitive string 返回单元素列表，`lst.size()` 为 1 不生成展平集合。`isUriField` 为 false。`Index.convertType(string)` → `TEXT`。`schema.getIndex("title")` 取到默认索引块，prefix 关、interleaved 关。产出一条 `IndexField{name=title, type=TEXT, sdFieldType=string, prefix=false, interleaved=false}`，`fields` 加一，`collections` 里建一个同名集合。

再到 `tags`。`array<string>` 不是 struct/map，仍走普通线。`doesIndexing()` 为真，`isTensorField` 为 false。`flattenField` 对 `ArrayDataType` 造嵌套 string 字段递归，primitive 分支返回后重新包 array，得到单元素 `array<string>` 列表，`lst.size()` 仍为 1。`Index.convertType(array<string>)` 递归剥嵌套 → `TEXT`；`getCollectionType()` 看原始类型是 `ArrayDataType` → `ARRAY`。`schema.getIndex("tags")` 取到设置。产出 `IndexField{name=tags, type=TEXT, sdFieldType=array<string>}` 一条，集合类型导出为 `ARRAY`。

导出阶段 `getConfig` 写出两条 Indexfield：`title`（datatype STRING、positions true、prefix false）与 `tags`（datatype STRING、collectiontype ARRAY、positions true）。C++ 核据此建两张字典：`title` 的 posting 每文档一段位置序列；`tags` 的 posting 带集合分段。查询 `title:"love"` 命中 title 字典；`tags:"rock"` 命中 tags 字典并按 ARRAY 分段读位置。这一步也解释了为什么两个字段虽然都在文档里，查询路径却完全不同：title 是纯文本倒排，tags 同时还是属性（可以做过滤与分组），但全文召回只看 `indexschema.cfg` 里那两条 Indexfield，属性那一份配置不参与全文匹配。同一字段的两份派生配置各司其职，互不替代。

现在把 `title` 改成只写 `attribute`：`doesIndexing()` 变 false，`isIndexStructureField()` 也是 false，第一个跳过条件成立，`deriveIndexFields` 直接 return。`title` 不会出现在 `fields` 里，`indexschema.cfg` 里没有它。查询 `title:"love"` 时，QRS 的索引列表里根本没有 title，全文路径不会去读它——字段还在文档里、能做属性过滤与排序，但不再有倒排结构，这就是「属性字段查不到全文命中」的实际数据流。

再换一种：把 `tags` 改成 `array<struct>`，内含 `value` 字段配 `indexing: index`。这时 `usesStructOrMap()` 为真，走 `deriveStructFieldIndexes`。`ComplexIndexFieldUtils.indexedStructFields` 递归找出配了索引的 `tags.value`，`unsupportedReason` 逐条排查：mode 默认 `ALLOW_ALONE` 允许、复杂字段自身未配 indexing: index、struct 字段是 string、未同时做属性、非 gram 匹配、路径直接位于数组元素下——全部通过。`deriveIndexFields(new Field("value", array<string>), ...)` 产出一条以 `value` 命名的 IndexField。这里字段名不再是 `tags.value` 而是 `value`，因为代码用 `structField.getName()` 而非完整路径——这是实现里的一个具体取值，排查 struct 字段索引时要按这个名字去找。

## 关键取舍

**张量字段无条件排除 vs 混进文本索引。** `isTensorField` 一票否决让张量字段绝不进 `indexschema.cfg`，代价是近邻索引需要另一条完全独立的配置路径（`attributes.cfg` 里的 tensor 属性 + `index` 块）。好处是文本倒排结构保持纯粹：字段类型只有 STRING/INT64 两态、集合类型三态，C++ 核不用处理张量这种高维值。把两类索引分开派生，是 Vespa 把向量当张量而非外挂索引类型的直接体现。

**复杂字段展平成点号路径 vs 原样建索引。** `flattenField` 把 struct 展开成 `field.sub` 多个字段，并为多子字段自动生成 FieldSet。好处是短语查询能直接作用于子字段、无需查询端理解 struct；代价是派生期要处理类型递归与命名拼接，且受 `ComplexIndexFieldUtils` 的一堆约束限制。对 map/array 结构不支持的形状，索引能力直接缺失。

**positions 硬写 true vs 按字段配置。** `createIndexFieldConfig` 把 `positions(true)` 与 `phrases(false)` 写死，所有文本索引字段一律带位置。好处是短语查询开箱可用；代价是每个文本字段都多存一份位置数据，即使没人用短语查询。这是一个「牺牲存储换查询能力」的统一决策，不给逐字段的细粒度开关。

## 边界与常见误解

- **误解一：`IndexSchema` 就是倒排表。** 不是。它只产出 `indexschema.cfg` 里的结构定义（名字、类型、集合、位置/前缀开关），字典与 posting 由 C++ proton/searchlib 在内容节点上建。
- **误解二：字段写 `indexing: index` 就一定进派生清单。** 不一定。`isTensorField` 会无条件跳过张量字段，复杂字段还要过 `ComplexIndexFieldUtils.supportedIndexedStructFields` 的约束。
- **误解三：纯属性字段也能做全文查询。** 不能。`doesIndexing()` 为 false 且非索引结构字段的字段在 `deriveIndexFields` 开头被 return，`indexschema.cfg` 里没有它，全文路径不会读它。
- **误解四：`Index.Type` 的 BOOLEANTREE 会导出成同名 datatype。** 不会。`getType()` 只返回 `INT64` 或 `STRING`，BOOLEANTREE 在导出时被折进 `STRING` 枚举值。
- **误解五：显式 `index` 块会单独产出一条索引字段。** 不会。`IndexSchema` 未覆写 `derive(Index, Schema)`，父类实现是空方法；索引块只在字段派生时经 `schema.getIndex(name)` 作为设置被读取。
- **误解六：struct 字段索引导出名带 `tags.` 前缀。** 当前实现里 `deriveStructFieldIndexes` 用 `structField.getName()`，导出的 IndexField 名是子字段名本身，不是完整点号路径。排查时要按子字段名找。
- **误解七：`createIndexFieldConfig` 里 `phrases(false)` 意味着短语查询不可用。** 不是。`phrases` 是短语打分特征开关，`positions(true)` 才是短语查询所需的位置数据；位置数据一律开启，所以短语查询可用。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `config-model/src/main/java/com/yahoo/schema/derived/IndexSchema.java` | `IndexSchema`、`derive`、`deriveIndexFields`、`flattenField` | 派生主逻辑、跳过判定与类型展平 |
| `config-model/src/main/java/com/yahoo/schema/derived/IndexSchema.java` | `IndexField`、`getCollectionType`、`setIndexSettings`、`createIndexFieldConfig`、`getConfig` | 结构定义与 cfg 导出 |
| `config-model/src/main/java/com/yahoo/schema/derived/Index.java` | `Index`、`Type`、`convertType`、`TEXT`、`INT64`、`BOOLEANTREE` | DataType 到索引类型的映射 |
| `config-model/src/main/java/com/yahoo/schema/derived/Derived.java` | `Derived`、`derive`、`getDerivedName`、`export` | 字段遍历骨架与 cfg 落盘 |
| `config-model/src/main/java/com/yahoo/schema/derived/DerivedConfiguration.java` | `DerivedConfiguration`、`indexSchema`、`getIndexSchema`、`export` | 全部派生配置的门面与装配 |
| `config-model/src/main/java/com/yahoo/schema/document/ComplexIndexFieldUtils.java` | `ComplexIndexFieldUtils`、`supportedIndexedStructFields`、`Mode`、`unsupportedReason` | struct 字段索引约束 |
| `config-model/src/main/java/com/yahoo/schema/document/SDField.java` | `SDField`、`isIndexStructureField`、`doesIndexing`、`hasIndex`、`usesStructOrMap` | 字段的索引标记与复杂类型判定 |

## 参考

- [Vespa 官方文档：索引与字段](https://docs.vespa.ai/en/reference/schema-reference.html#indexing)
- [Vespa 官方文档：Proton 引擎与倒排索引](https://docs.vespa.ai/en/proton.html)
- [Vespa 源码仓库：config-model derived 包](https://github.com/vespa-engine/vespa/tree/master/config-model/src/main/java/com/yahoo/schema/derived)

## 与主核 / AI 的关系

**与主核的关系**：`IndexSchema` 相当于主核里的索引定义编译阶段——把声明式「这个字段要索引」翻译成执行引擎能消费的物理结构清单。差别在主核把索引的 opclass、封送函数、存储参数做成 catalog 里可 `EXPLAIN`、可查询的对象，且列存/行存、倒排/BRIN 的选择有明确的 DDL 语法；Vespa 的这份派生结构只在部署期写成 cfg 文件，运行期不可查询，字段该长成什么样由 `convertType` 与几个布尔值隐式决定。主核值得坚持的是让索引定义成为一等、可查询的元数据，而不是只在部署那一刻算一次的派生快照。

**与 AI 工程的关系**：检索系统的「声明 → 物理结构」这一步，正是 agent 配置最容易出错又最难观测的地方。Vespa 的做法给出两条可借鉴的纪律：其一，把结构派生集中到一个明确阶段（`DerivedConfiguration` 快照），让声明与物理结构一一对应、可导出成文件审计；其二，把类型与形态的约束前移到派生期（`convertType` 抛异常、`ComplexIndexFieldUtils` 逐条列不支持原因），而不是留到查询时静默失败。给 LLM 生成的检索配置做校验时，同样应该在部署期就回答「这个字段到底有没有建索引、建的是什么结构、为什么」，而不是等到召回不对再回头猜。
