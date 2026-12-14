---
project: vespa
feature: attribute-fields
title: AttributeFields：属性字段的派生清单
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/schema/derived/AttributeFields.java
    symbols: [AttributeFields, FieldSet, derive, deriveAttributes, deriveAttribute, deriveImportedAttributes, deriveArrayOfSimpleStruct, deriveMapOfSimpleStruct, unsupportedFieldType, getConfig, getAttribute, attributeIterator, attributes, isAttributeInFieldSet]
  - path: config-model/src/main/java/com/yahoo/schema/document/Attribute.java
    symbols: [Attribute, Type, CollectionType, getExportAttributeTypeName, getCollectionType, convertToArray, isFastSearch, isFastRank, isEnabledOnlyBitVector, tensorType, distanceMetric, hnswIndexParams, getSorting]
  - path: config-model/src/main/java/com/yahoo/schema/derived/Derived.java
    symbols: [Derived, derive, getDerivedName, export]
  - path: config-model/src/main/java/com/yahoo/schema/derived/DerivedConfiguration.java
    symbols: [DerivedConfiguration, attributeFields, getAttributeFields, getConfig, export]
  - path: config-model/src/main/java/com/yahoo/schema/document/ComplexAttributeFieldUtils.java
    symbols: [ComplexAttributeFieldUtils, isArrayOfSimpleStruct, isMapOfSimpleStruct, isMapOfPrimitiveType, isSupportedComplexField]
  - path: config-model/src/main/java/com/yahoo/schema/document/Ranking.java
    symbols: [Ranking, isFilter]
---

# AttributeFields：属性字段的派生清单

## 先讲个场景

你在 `.sd` 里声明了三个字段：`price` 是 int、`title` 是 string、`embedding` 是 tensor，每个都写了 `attribute`。部署之后你会发现，查询时 `price > 100` 能过滤、`title` 能按字典序排序、`embedding` 能做最近邻——但你在源码里找不到任何一处「为每个属性建一列」的代码。中间那个把声明翻译成建列清单的角色，就是 `AttributeFields`。它在部署期把所有开了属性的字段汇总成一份清单，每条记录带着列名、数据类型、集合类型、排序方向、字典与匹配方式、距离度量、HNSW 参数等，最终写成 `attributes.cfg`。C++ 核读这份清单，为每个属性建一列并选编码方式。

这份清单的价值在「汇总再下发」四个字上。属性散落在 schema 的各个字段里，还可能来自复杂字段的子字段、来自跨文档导入的字段。如果让 C++ 核自己去 schema 里翻找，每个消费端都要重复一遍遍历与判定逻辑。`AttributeFields` 把这些判定集中在派生期做一次，输出一张扁平的、按名索引的清单，核侧只管照单建列。理解这一点，就能解释为什么它用 `LinkedHashMap` 而不是简单列表：属性要按名查重、要去重合并，还要保持声明顺序以便导出稳定。

这一页把这三类属性（数值、字符串、张量）如何并进一份清单、复杂字段如何被拆成属性数组、以及导出时每种类型落到哪种列编码，完整地走一遍。同时会讲清楚两个常见误解：属性字段和索引字段不是互斥的，以及导入属性走的是清单里另一个独立的 map。

<figure class="wiki-viz" data-viz="vespa-attribute-fields-collection-state" data-kind="collection-state" data-title="数值字符串张量三类属性并入一份清单的状态"></figure>

## 一句话职责

`AttributeFields extends Derived` 在部署期把所有开了属性的字段——含普通属性、复杂字段拆出的属性数组、导入属性——汇总成两张 `LinkedHashMap`（`attributes` 与 `importedAttributes`），去重合并后经 `getConfig` 填出 `AttributesConfig`：每条带 datatype、collectiontype、排序/字典/匹配、距离度量与 HNSW 参数。它是 C++ 核为每个属性建列所依据的派生清单。

## 机制是什么

### 它在派生全家桶中的位置

`DerivedConfiguration` 构造时 `attributeFields = new AttributeFields(schema)`，和 `indexSchema`、`indexingScript`、`schemaInfo` 等一起被 new 出来，前提是 `!schema.isDocumentsOnly()`。导出时 `attributeFields.export(toDirectory)` 写出 `attributes.cfg`；查询配置入口 `getConfig(AttributesConfig.Builder)` 也委托给它。还有 `getAttributeFields()` 供其他派生物查询（比如 `RankProfileList` 构造时需要知道有哪些属性可用）。

注意 `AttributeFields.empty = new AttributeFields(null)` 这个静态实例：构造器 `AttributeFields(Schema schema)` 里 `if (schema != null) derive(schema)`，所以传 null 得到一个完全空的清单，用于没有 schema 的占位场景。这是一个小而明确的「空对象」设计。

### 遍历骨架仍来自 Derived

和 `IndexSchema` 一样，`AttributeFields` 继承 `Derived`，靠父类 `derive(Schema)` 完成遍历：setName、遍历文档字段、显式索引、额外字段、导入字段。`AttributeFields` 覆写的是 `derive(ImmutableSDField field, Schema schema)` 这个单字段钩子。父类负责「有哪些字段」，子类负责「这个字段怎么变成属性」。这种分工让所有派生物共享同一套字段遍历语义，不需要各自实现一遍。

差异在钩子内部。`AttributeFields.derive(ImmutableSDField, Schema)` 先看 `unsupportedFieldType(field)`，真则直接 return（注释写明：复杂 struct 与 map 字段对索引搜索不支持，只在 streaming search 下支持）；否则按字段形状三路分流：`isArrayOfSimpleStruct` → `deriveArrayOfSimpleStruct`、`isMapOfSimpleStruct` → `deriveMapOfSimpleStruct`、`isMapOfPrimitiveType` → `deriveMapOfPrimitiveType`，都不匹配才走 `deriveAttributes`。这三个判定来自静态导入的 `ComplexAttributeFieldUtils`。

### 清单是两张按名索引的 map

`private final Map<String, Attribute> attributes = new LinkedHashMap<>()` 是主清单，`importedAttributes` 是导入属性清单，两者都用 `LinkedHashMap`——既按名查重，又保持插入顺序。`hasPosition` 标记是否已存在位置属性集合。

`getAttribute(String name)` 直接 `attributes.get(name)`，`containsAttribute` 判非空。`attributeIterator()` 返回只读迭代器，`attributes()` 返回 `Collections.unmodifiableCollection(attributes.values())`——对外暴露的都是只读视图，防止消费端改坏清单。这两张 map 的分离很重要：普通属性与导入属性在导出时走两段循环，且导入属性只在 `FieldSet.ALL` 时才写入。

### 它不解决什么

`AttributeFields` 不建属性列（那是 C++ 的 `attributevector` / `multivalueattribute` 的事），不决定属性内存布局与编码细节，不算排序分数，也不处理向量距离计算。它只输出「每个属性该长成什么样」的声明清单。真正把 `datatype=INT32` 变成内存里一列紧凑整数的是 C++ 侧，派生期只负责把 `Attribute.Type.INTEGER` 的 `getExportAttributeTypeName()`（值是 `"INT32"`）写进 cfg。

<figure class="wiki-viz" data-viz="vespa-attribute-fields-type-array" data-kind="array-segments" data-title="属性清单按类型分段的导出布局"></figure>

## 数据结构长什么样

### Attribute 是清单里的元素

每条清单值是 `com.yahoo.schema.document.Attribute`，它是「一个搜索期文档属性」的声明。`Attribute.Type` 枚举有 BYTE/INT8、SHORT/INT16、INTEGER/INT32、LONG/INT64、FLOAT16、FLOAT、DOUBLE、STRING、BOOL、PREDICATE、TENSOR、REFERENCE、RAW 等值——每个枚举项带一个 `myName`（声明名）与 `exportAttributeTypeName`（导出名）。`CollectionType` 有 SINGLE、ARRAY、WEIGHTEDSET 三值。构造 `Attribute(String schemaName, String fieldName, String name, DataType fieldType)` 时用 `convertDataType`、`convertCollectionType`、`convertTensorType`、`convertTargetType` 四个静态转换把字段 DataType 拆成这几项。

`Attribute` 上还有一堆开关：`removeIfZero`、`createIfNonExistent`（来自 weighted set）、`enableOnlyBitVector`（过滤属性）、`fastSearch`/`fastRank`/`fastAccess`、`mutable`、`paged`、`labelPostings`、`sorting`、`dictionary`、`casing`，以及 `tensorType`、`distanceMetric`、`hnswIndexParams`、`quantizationParams`。这些就是导出时被逐个写进 cfg 的字段。

`Attribute` 还提供若干派生查询方法，把「声明形态」直接翻译成下游要用的判断。`isPrefetch()` 决定属性是否进首遍 summary 预取：缺省情况下单值属性预取、多值与张量属性不预取，除非显式 `setPrefetch`。`isCompatible(Attribute)` 逐一比较类型、集合类型、预取、removeIfZero、排序、字典、张量类型、距离度量、HNSW 参数等，用于判断两个同名属性是否描述同一实体——这正是 `deriveAttribute` 去重合并时能安全复用已有对象的基础。`getDataType()` 则反向上演：`toDataType(type)` 把枚举还原成 DataType，ARRAY 包一层数组、WEIGHTEDSET 包一层带权集合。这一组方法说明 `Attribute` 不只是导出数据的容器，也是声明期做类型判定与兼容性比较的活跃对象。

`Attribute` 的枚举与转换函数构成一张完整的类型映射网：`convertDataType` 按 `createFieldValue()` 的实际值类分派（REFERENCE 特殊处理、集合类型递归取嵌套、张量取 TensorType），`convertCollectionType` 判 Array/WeightedSet/SINGLE，`convertTensorType` 与 `convertTargetType` 分别抽取张量类型与引用目标。构造失败的分支抛 `IllegalArgumentException`，消息里带 schema 名与字段名，方便部署日志定位——这类错发生在派生期，不是运行期。

### 复杂字段如何变成属性

`ComplexAttributeFieldUtils` 提供 `isArrayOfSimpleStruct`、`isMapOfSimpleStruct`、`isMapOfPrimitiveType`、`isSupportedComplexField` 四个判定。`AttributeFields.derive` 用它们决定拆分方式：

- `deriveArrayOfSimpleStruct(field)`：对每个 struct 子字段调 `deriveAttributeAsArrayType`，后者取 `field.getAttributes().get(field.getName())`，非空就 `applyRanking` 再 `attributes.put(name, attribute.convertToArray())`。`convertToArray()` 克隆一份并把 `collectionType` 改成 ARRAY。
- `deriveMapOfSimpleStruct(field)`：对 `field.getStructField("key")` 调 `deriveAttributeAsArrayType`，再 `deriveMapValueField` 遍历 value struct 的字段。
- `deriveMapOfPrimitiveType(field)`：key 与 value 各调一次 `deriveAttributeAsArrayType`。

这三条路径的共同点是：复杂字段本身不直接成为一列，而是拆成 key/value/子字段的 ARRAY 型属性列。这就是「复杂字段在属性清单里长成扁平列」的机制。

### 导入属性走另一张 map

`deriveImportedAttributes(ImmutableSDField field)` 遍历 `field.getAttributes().values()`，以 `field.getName()` 为键 put 进 `importedAttributes`。注意键用的是字段名而非属性名——这是导入属性的命名空间：它们按源字段名索引，导出时再以该键作为 `attrName` 传给 `getConfig`。`deriveAttributes` 开头 `if (field.isImportedField()) { deriveImportedAttributes(field); return; }` 保证导入字段不会混进普通清单。

### 位置属性的唯一性约束

`deriveAttributes` 末尾检查 `field.containsExpression(ToPositionExpression.class)`：若含有位置表达式且 `hasPosition` 已为 true，抛 `IllegalArgumentException("Can not specify more than one set of position attributes per field: " + field.getName())`；否则置 `hasPosition = true`。这条约束保证一个 schema 里最多一组位置属性（经 `ToPositionExpression` 生成），防止位置字段名冲突。源码标记了 `TODO: Move this check to processing and remove this`——说明它是暂时放在派生层的检查。

<figure class="wiki-viz" data-viz="vespa-attribute-fields-encoding-matrix" data-kind="matrix-grid" data-title="属性类型与列编码方式的对应矩阵"></figure>

## 怎么实现的

### 第一步：构造器与空对象

`AttributeFields(Schema schema)` 只在 schema 非 null 时调 `derive(schema)`。静态 `empty` 用 null 构造，得到一张空清单。这个设计让「无 schema」场景不用造一个假 schema 来满足构造，直接复用一个不可变语义的空实例。虽然 `attributes` 字段本身不是 final 意义上的不可变，但 empty 实例从不 derive，也不会被外部修改（对外只暴露只读视图）。

### 第二步：父类遍历把字段送进钩子

`derive(schema)` 调父类实现，依次 setName、遍历 document 字段、显式索引、额外字段、导入字段，每个字段调 `derive(ImmutableSDField, Schema)`。父类对额外字段也调同一钩子，所以 `fieldOutsideDoc` 声明的字段同样能派生属性；导入字段也走同一钩子，但在钩子内部被 `isImportedField` 分流到独立 map。这一层只负责「把字段一个不漏地送进来」，不做任何属性判定。

### 第三步：不支持类型先被挡掉

`unsupportedFieldType(field)` 返回 `(field.usesStructOrMap() && !isSupportedComplexField(field) && !GeoPos.isAnyPos(field))`。意思是：结构化/map 字段若不是受支持的复杂形态、也不是地理位置字段，就跳过。注释写明这类字段对索引搜索不支持，只在 streaming search 里支持。这条前置过滤防止后面的三路拆分遇到无法处理的形状。

### 第四步：三路复杂字段拆分

`isArrayOfSimpleStruct` / `isMapOfSimpleStruct` / `isMapOfPrimitiveType` 三个判定把复杂字段送到各自的拆分函数，都不匹配才是普通属性。以 `deriveMapOfSimpleStruct` 为例：`field.getStructField("key")` 取 key 字段派生 ARRAY 属性，`deriveMapValueField(field.getStructField("value"))` 再遍历 value struct 的子字段各派生一条 ARRAY 属性。整套拆分的目标是把嵌套结构压平成 C++ 能直接建列的名字列表，列名保持 `key`、`value.<sub>` 这类路径形态。

### 第五步：普通属性的去重合并

`deriveAttributes(field)` 对 `field.getAttributes().values()` 每个 `fieldAttribute` 调 `deriveAttribute(field, fieldAttribute)`。后者先 `getAttribute(fieldAttribute.getName())`：若 attr 已存在（同名属性可能来自多个字段），直接用已有对象；否则 `attributes.put(name, fieldAttribute)` 再取回。随后 `applyRanking(field, attribute)`——若 `field.getRanking() != null && ranking.isFilter()`，就 `attribute.setEnableOnlyBitVector(true)`。

这段逻辑揭示了一个重要事实：清单按属性名去重，同名属性只保留第一次 put 的那个对象。如果多个字段声明了同名属性，后到的只会对已存在的对象再 apply 一次 ranking，不会替换。这也是为什么 `LinkedHashMap` 的插入顺序会影响导出结果——第一次出现的属性对象胜出。

### 第六步：applyRanking 把过滤属性标成位向量

`Ranking.isFilter()` 为真表示该属性只用于过滤、不参与打分。`applyRanking` 据此 `setEnableOnlyBitVector(true)`，导出时变成 cfg 里的 `enableonlybitvector(true)`。C++ 核看到这个标志，就知道为该属性建位向量而非完整打分列——这是「过滤属性用更省的编码」的派生期入口。

### 第七步：位置属性唯一性检查

`deriveAttributes` 末尾的 `ToPositionExpression` 检查（前面数据结构节已述）在派生期抛异常，属部署期失败。它约束位置属性集合最多一组，避免 C++ 侧出现多个位置字段无法决定用哪个。TODO 注释表明这层检查未来会移到 processing 阶段，当前仍在派生层。

### 第八步：导出入口 getConfig 的两个重载

公开的 `getConfig(AttributesConfig.Builder builder)` 调 `getConfig(builder, FieldSet.ALL, 77777)`——注意 `77777` 是硬编码的默认 `maxUnCommittedMemory`。真正的工作在 `getConfig(builder, fs, maxUnCommittedMemory)`：先遍历 `attributes.values()`，对 `isAttributeInFieldSet(attribute, fs)` 为真的每条调 `getConfig(name, attribute, false)`、设 `maxuncommittedmemory`、再 `builder.attribute(...)`；若 `fs == FieldSet.ALL`，再遍历 `importedAttributes.entrySet()` 调 `getConfig(key, value, true)`、同样设 maxuncommittedmemory、再写入。`FieldSet.FAST_ACCESS` 时导入属性完全不写，普通属性也只留 `isFastAccess()` 为真的。

这段双循环是理解「属性清单为什么分两张 map」的钥匙：普通属性在两种 FieldSet 下都要考虑，导入属性只在 ALL 下导出——因为快速访问子集是本地属性视图，跨文档导入属性不属于它。

### 第九步：isAttributeInFieldSet 的筛选

`isAttributeInFieldSet(attribute, fs)` 在 `fs == ALL` 时恒真，在 `FAST_ACCESS` 时要求 `attribute.isFastAccess()`。这给了内容节点一个「只取本地快速访问属性」的视图，用于 summary prefetch 等场景。`DerivedConfiguration.getConfig(builder, fs)` 把这个视图透传给 `AttributeFields.getConfig`，从而让调用方按需取一份属性子集。

### 第十步：单条属性的 cfg 构造

`getConfig(String attrName, Attribute attribute, boolean imported)` 是逐字段编码的核心。它先造 `AttributesConfig.Attribute.Builder`，填 `.name(attrName)`、`.datatype(Enum.valueOf(attribute.getType().getExportAttributeTypeName()))`、`.collectiontype(Enum.valueOf(attribute.getCollectionType().getName()))`——这两行把 Java 枚举直接映射成 cfg 枚举，`getExportAttributeTypeName` 让 `INTEGER` 导出成 `INT32`。随后一串条件写开关：`removeifzero`、`createifnonexistent`、`enableonlybitvector`、`fastsearch`（`isFastSearch() || isFastRank()` 共用一位，TODO 注释说未来要拆出独立 fastrank 标志）、`fastaccess`、`ismutable`、`paged`、`labelpostings`。

### 第十一步：排序、字典与匹配

紧接着 `getConfig` 处理排序：`getSorting().isDescending()` 为真写 `.sortascending(false)`；`getFunction() != UCA` 写 `.sortfunction(...)`；`getStrength() != PRIMARY` 写 `.sortstrength(...)`；locale 非空写 `.sortlocale(...)`。然后是数值边界 `arity()`、`lowerBound()`、`upperBound()`、`densePostingListThreshold()`。字典通过 `attribute.getDictionary()` 非空时写 `.dictionary.type(convert(type))` 与 `.dictionary.match(convert(match))`；`convert(Dictionary.Type)` 把 BTREE/HASH/BTREE_AND_HASH 三个 Java 枚举映射到 cfg 同名枚举，`convert(Case)` 与 `convertMatch(Case)` 把 CASED/UNCASED 映射过去。匹配方式 `.match(convertMatch(attribute.getCase()))` 单独写在最外层。

### 第十二步：张量与距离参数的编码

`attribute.tensorType().isPresent()` 时写 `.tensortype(attribute.tensorType().get().toString())`，让 C++ 侧知道张量的维度类型串。`dma = attribute.distanceMetric()` 无条件写 `.distancemetric(Enum.valueOf(dma.toString()))`——注意 `distanceMetric()` 缺省返回 `EUCLIDEAN`（`DEFAULT_DISTANCE_METRIC`），所以即使没显式声明距离也会写一条。`hnswIndexParams().isPresent()` 时造一个 `Attribute.Index.Builder`，写 `.hsw.enabled(true)` 及 maxLinksPerNode、neighborsToExploreAtInsert、multiThreadedIndexing 三项。`quantizationParams().isPresent()` 时写 `.quantization.bits(...)`。最后 `.imported(imported)` 标记这条是否来自导入属性。

### 第十三步：导出落盘

`export(String toDirectory)` 造 `AttributesConfig.Builder`，`getConfig(builder)` 后 `export(toDirectory, builder.build())`，父类 `Derived.export` 把它序列化成 `attributes.cfg`。至此派生清单落到磁盘，配置服务器把它分发给内容节点，C++ 核按每条 attribute 的 datatype 与 collectiontype 选列编码：INT32/INT64 落整数列、STRING 落字典列、TENSOR 落张量存储、ARRAY/WEIGHTEDSET 落多值列。这份清单的顺序与 `attributes` 这个 `LinkedHashMap` 的插入顺序一致，所以导出结果是稳定的。

回看这十三步，`AttributeFields` 的工作可以概括为：把散落在字段声明里的属性意图，按名去重合并、把复杂字段拆平、把导入属性分栏，最终输出一张扁平清单，让 C++ 核只需照单建列。不同的 `Attribute.Type` 通过 `getExportAttributeTypeName` 落到不同 cfg datatype，进而决定列编码——这正是「选错属性类型会给存储带来数量级差别」的由来。

## 一次操作里数据怎么变

拿一份具体 schema 走一遍。设 `schema music { document music { field price type int { indexing: attribute } field title type string { indexing: attribute | summary } field tags type weightedset<string> { indexing: attribute } field embedding type tensor<float>(d[3]) { indexing: attribute } } }`。部署时 `DerivedConfiguration` new 出 `AttributeFields(schema)`，构造器调 `derive(schema)` 触发父类遍历。

遍历到 `price`：`unsupportedFieldType` 为 false（int 不是 struct/map），三个复杂判定都为 false，走 `deriveAttributes`。`price` 的 `getAttributes()` 里有一条名为 `price` 的 Attribute，由构造时的 `convertDataType` 把 `int` 映射成 `Type.INTEGER`、导出名 INT32，`convertCollectionType` 判 primitive → SINGLE。`getAttribute("price")` 为 null，put 进 `attributes`。`price` 的 ranking 非 filter，`applyRanking` 不改位向量标志。

到 `title`：`string` → `Type.STRING`、SINGLE，`put` 进清单。到 `tags`：`weightedset<string>` → `Type.STRING`、CollectionType WEIGHTEDSET，`Attribute` 构造时还把 weighted set 的 `removeIfZero` / `createIfNonExistent` 读进来。到 `embedding`：`tensor<float>(d[3])` → `Type.TENSOR`、SINGLE，`convertTensorType` 把张量类型串存进 `tensorType`。此时 `attributes` 里按声明顺序排着四条：price、title、tags、embedding。

导出时 `getConfig(builder, ALL, 77777)` 写四条 attribute：`price` datatype=INT32/collectiontype=SINGLE；`title` datatype=STRING/SINGLE；`tags` datatype=STRING/WEIGHTEDSET/removeifzero；`embedding` datatype=TENSOR/tensortype="tensor<float>(d[3])"/distancemetric=EUCLIDEAN。C++ 核据此建四列：整数列、字符串字典列、多值列、张量存储列。若此时又遍历到一个同样叫 `title` 的属性（比如来自额外字段），`getAttribute("title")` 已非空，清单不会新增一条，只会对已有对象再 apply 一次 ranking——先到先得，插入顺序因此成为导出稳定的前提。这份清单与 `IndexSchema` 的倒排清单形成对照：同一份 schema 被扫两遍，前者按 `doesIndexing` 决定谁进倒排、后者按 `getAttributes` 收集谁建列，两遍共用 `Derived` 父类但钩子动作完全不同，既一致又互不干扰。

现在引入复杂字段：把 `tags` 换成 `map<string, string>` 且 key 与 value 都写 attribute。`unsupportedFieldType` 判定：`usesStructOrMap` 为真，但 `isSupportedComplexField` 也为真（map of primitive 是受支持形态），所以不跳过。`isMapOfPrimitiveType` 为真，走 `deriveMapOfPrimitiveType`：对 `getStructField("key")` 与 `getStructField("value")` 各调 `deriveAttributeAsArrayType`。后者取子字段的 Attribute，非空就 `convertToArray()`——克隆并把 collectionType 改成 ARRAY。最终清单里出现两条名为 `key` 与 `value` 的 ARRAY 属性，原 `tags` 不再单独成列。这就是「map 字段在属性清单里拆成 key/value 两条数组列」的实际变化。

再看导入属性。`import field other.title as foreign_title {}` 声明后，解析出的字段带 `isImportedField()` 为真。钩子入口 `deriveAttributes` 第一步就分流到 `deriveImportedAttributes`，以 `field.getName()` 为键 put 进 `importedAttributes`。导出时 `FieldSet.ALL` 的循环遍历它，`getConfig(key, attribute, true)` 在 cfg 里写 `.imported(true)`。若调用方请求 `FieldSet.FAST_ACCESS`，导入属性整段被跳过——跨文档属性不属于本地快速访问视图。值得注意的是 `applyRanking` 在这一整段里静默生效：`Ranking.isFilter()` 的实现是 `filter && !normal`，只有「纯过滤、不参与打分」的 ranking 才会把属性标成 `enableOnlyBitVector(true)`；若 ranking 同时带 normal 打分，属性仍是完整列。这让同一个属性在不同 ranking 配置下走不同编码，而清单本身不需要新增字段来表达这种差异。

## 关键取舍

**两张 map vs 一张统一清单。** `attributes` 与 `importedAttributes` 分开存，换来的是导出时能用 `FieldSet` 精确控制：快速访问视图只要本地属性，导入属性不必参与。代价是 `getConfig` 里出现两段循环，且导入属性在 FAST_ACCESS 下被整体排除。把两类属性混在一张表里就得为每条加「是否导入」标志再筛选，当前设计用结构分离换掉了逐条判断。

**按名去重、先到先得 vs 后到覆盖。** `deriveAttribute` 遇到同名属性直接用已有对象，只再 apply 一次 ranking。这让多字段声明同名属性的行为可预测（第一次胜出），也让 `LinkedHashMap` 的插入顺序成为语义的一部分。代价是顺序变了可能改变胜出者——导出稳定性依赖遍历顺序，而遍历顺序由 `Derived` 固定。

**过滤属性走位向量 vs 统一打分列。** `applyRanking` 把 `isFilter()` 属性标成 `enableOnlyBitVector(true)`，让纯过滤属性用更省的编码。这是一个「按用途选编码」的派生期决策：不参与打分的属性没必要存完整打分数据。代价是同一个属性若后来又被打分引用，需要重新派生出非位向量版本。

## 边界与常见误解

- **误解一：`AttributeFields` 就是属性列本身。** 不是。它只产出 `attributes.cfg` 里的声明清单，字典、列存、多值编码由 C++ `attributevector` / `multivalueattribute` 实现。
- **误解二：属性字段不能做全文索引。** 错。属性与索引是两条独立派生线，同一字段可同时出现在 `attributes.cfg` 与 `indexschema.cfg`；只有纯属性字段不会进倒排清单。
- **误解三：导入属性和普通属性在同一张表里。** 不是。`importedAttributes` 是独立 map，只在 `FieldSet.ALL` 时导出，且 cfg 里标 `imported(true)`。
- **误解四：复杂字段本身会成为一列属性。** 不会。array/map of struct 被拆成子字段或 key/value 的 ARRAY 属性列，原字段名不再单独成列。
- **误解五：没声明距离度量的张量属性没有 distanceMetric。** 有。`distanceMetric()` 缺省返回 `EUCLIDEAN`，导出时无条件写一条 distancemetric。
- **误解六：`fastsearch(true)` 一定来自 `fastSearch`。** 不一定。`isFastSearch() || isFastRank()` 都会写这一位，源码 TODO 说未来要拆成独立标志。
- **误解七：`FAST_ACCESS` 子集包含导入属性。** 不包含。`isAttributeInFieldSet` 只对普通属性做 `isFastAccess()` 判断，导入属性的整段循环在 `fs == ALL` 才执行。
- **误解八：位置属性可以声明多组。** 不行。`deriveAttributes` 末尾的 `ToPositionExpression` 检查在 `hasPosition` 已为真时抛 `IllegalArgumentException`，一个 schema 最多一组位置属性，源码已标注这是待迁往 processing 阶段的临时检查。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `config-model/src/main/java/com/yahoo/schema/derived/AttributeFields.java` | `AttributeFields`、`derive`、`unsupportedFieldType`、`deriveAttributes`、`deriveImportedAttributes` | 汇总入口、类型过滤与导入分流 |
| `config-model/src/main/java/com/yahoo/schema/derived/AttributeFields.java` | `deriveAttribute`、`applyRanking`、`deriveArrayOfSimpleStruct`、`deriveMapOfSimpleStruct` | 去重合并、过滤标记与复杂字段拆分 |
| `config-model/src/main/java/com/yahoo/schema/derived/AttributeFields.java` | `FieldSet`、`getConfig`、`isAttributeInFieldSet`、`getAttribute`、`attributes` | 导出视图与清单查询 |
| `config-model/src/main/java/com/yahoo/schema/document/Attribute.java` | `Attribute`、`Type`、`CollectionType`、`getExportAttributeTypeName`、`convertToArray` | 单条属性的类型与形态 |
| `config-model/src/main/java/com/yahoo/schema/document/Attribute.java` | `tensorType`、`distanceMetric`、`hnswIndexParams`、`getSorting`、`isFastRank` | 张量、距离、图参数与排序开关 |
| `config-model/src/main/java/com/yahoo/schema/derived/Derived.java` | `Derived`、`derive`、`getDerivedName`、`export` | 字段遍历骨架与 cfg 落盘 |
| `config-model/src/main/java/com/yahoo/schema/derived/DerivedConfiguration.java` | `DerivedConfiguration`、`attributeFields`、`getAttributeFields`、`getConfig`、`export` | 派生门面与装配 |
| `config-model/src/main/java/com/yahoo/schema/document/ComplexAttributeFieldUtils.java` | `ComplexAttributeFieldUtils`、`isArrayOfSimpleStruct`、`isMapOfSimpleStruct`、`isMapOfPrimitiveType`、`isSupportedComplexField` | 复杂字段形态判定 |
| `config-model/src/main/java/com/yahoo/schema/document/Ranking.java` | `Ranking`、`isFilter` | 过滤属性的判定来源 |

## 参考

- [Vespa 官方文档：属性字段](https://docs.vespa.ai/en/reference/schema-reference.html#attribute)
- [Vespa 官方文档：属性列与内存索引](https://docs.vespa.ai/en/attributes.html)
- [Vespa 源码仓库：AttributeFields.java](https://github.com/vespa-engine/vespa/blob/master/config-model/src/main/java/com/yahoo/schema/derived/AttributeFields.java)

## 与主核 / AI 的关系

**与主核的关系**：`AttributeFields` 相当于主核里把表字段编译成列存元数据的阶段——把声明期的类型、集合、排序、字典信息汇总成一份可下发清单，执行引擎据此选列编码。差别在主核把这些属性做成 catalog 里可 `EXPLAIN`、可查询的系统表，存储格式与统计信息对外可见；Vespa 的 `attributes.cfg` 是部署期快照，运行期不可查询，选哪种编码由 datatype 与 collectiontype 隐式决定。主核值得坚持的是让列元数据成为一等、可观测对象，而不是只在部署那一刻算一次的派生文件。

**与 AI 工程的关系**：检索系统里「字段声明 → 物理列」这一步，恰是 agent 检索配置最容易踩坑又最难观测的地方。Vespa 的做法给出两条可借鉴的纪律：其一，把派生集中在明确阶段（`DerivedConfiguration` 快照），输出一张按名索引、去重合并的扁平清单，可导出成文件审计；其二，把用途差异编码进清单（`enableOnlyBitVector` 区分过滤属性、两张 map 区分本地/导入），让下游按标记选编码而不是重新解释声明。给 LLM 生成的检索字段配置做校验时，同样应该在部署期就回答「这个字段最终会建成哪种列、按什么编码、为什么」，而不是等到存储成本失控再回头查。
