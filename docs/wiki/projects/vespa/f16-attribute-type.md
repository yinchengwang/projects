---
project: vespa
feature: attribute-type
title: Attribute：属性类型与存储模式声明
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/schema/document/Attribute.java
    symbols: [Attribute, Type, CollectionType, DistanceMetric, convertDataType, convertCollectionType, validateDataType, convertToArray, setFastRank, setLabelPostings, isPrefetch, isCompatible, getDataType, toDataType, DEFAULT_DISTANCE_METRIC]
  - path: config-model/src/main/java/com/yahoo/schema/document/SDField.java
    symbols: [SDField, getAttributes, addAttribute, doesAttributing, setIndexStructureField]
  - path: config-model/src/main/java/com/yahoo/schema/document/Sorting.java
    symbols: [Sorting, Function, Strength, isDescending, getFunction, getStrength]
  - path: config-model/src/main/java/com/yahoo/schema/derived/AttributeFields.java
    symbols: [AttributeFields, deriveAttribute, getConfig, FieldSet]
  - path: config-model/src/main/java/com/yahoo/schema/document/ImmutableSDField.java
    symbols: [ImmutableSDField, getAttributes, getName, getDataType]
---

# Attribute：属性类型与存储模式声明

## 先讲个场景

你在 `.sd` 里写下 `field tags type weightedset<string> { indexing: attribute }`，又写 `field embedding type tensor<float>(d[3]) { indexing: attribute }`。两行都是「做属性」，但部署后它们长成完全不同的东西：`tags` 是一列带权重的字符串集合，查询时可按权重阈值筛成员；`embedding` 是一份张量存储，查询时走 HNSW 图做最近邻。把这两个字段变成「不同列形态」的那份声明，就是 `Attribute` 对象。它把字段的 DataType 拆成类型（Type）、集合类型（CollectionType）、张量类型、距离度量、单值/多值开关、排序方向、字典与匹配方式等一组字段，派生阶段据此决定 C++ 侧建什么样的列。

`Attribute` 最容易低估的一点是：它不只是「导出配置的容器」，还是声明期做类型校验与兼容性比较的活跃对象。构造时 `convertDataType` 会把不支持的字段类型（如 map、array of struct）当场拒绝；`setFastRank` 与 `setLabelPostings` 会检查张量维度是否满足条件，不满足就抛异常。这些校验都发生在部署期，而不是查询时才失败。理解这个定位，就能解释为什么类型与多值开关的冲突在派生期就被挡下——不会建出「用不了的列」。这一页把 `Attribute` 的声明结构、类型映射、多值语义与校验分支完整走一遍。

<figure class="wiki-viz" data-viz="vespa-attribute-decl-layout" data-kind="struct-layout" data-title="Attribute 声明里类型多值开关与排序方向的布局"></figure>

## 一句话职责

`Attribute` 是「一个搜索期文档属性」的声明对象：由字段 DataType 经 `convertDataType` / `convertCollectionType` 拆出 Type 与 CollectionType，附上排序、字典、匹配、距离度量、HNSW 与量化参数等开关；它在构造与 setter 阶段拒绝不支持的类型与冲突配置，派生期由 `AttributeFields` 汇总成清单，导出时 `getExportAttributeTypeName` 把类型名翻成 cfg datatype，决定 C++ 侧建什么列。

## 机制是什么

### 它是 SDField 的一部分

`SDField` 的 `indexing: attribute` 声明会解析出一个或多个 `Attribute` 对象挂在字段上，通过 `getAttributes()` 暴露。`AttributeFields.deriveAttributes` 遍历 `field.getAttributes().values()` 取到它们，去重合并后写进清单。所以 `Attribute` 处于「字段声明」与「派生清单」之间：它属于字段，是字段级属性形态的权威描述；派生阶段只是把它收集起来、按名去重、翻译成 cfg。

这点与 `IndexSchema` 不同：倒排结构由 `IndexSchema` 自己从 DataType 映射出来（`Index.convertType`），而属性形态是 `Attribute` 这个独立对象在构造时就定死的。`Attribute` 先于派生存在，因此它能在构造期就做校验，而不必等到派生期。

### 它管声明，不管物理列

`Attribute` 决定的是「该长成什么形态」：类型枚举、集合类型、排序方向、字典类型、匹配方式、距离度量、HNSW 参数。它不负责在内存里真正建列——那是 C++ `attributevector` / `multivalueattribute` / tensor store 的事。它也不做值的序列化，那是 document 模块 `FieldValue` 家族的事。这份边界意味着：`Attribute` 里的 `getDataType()` 返回的是「按声明还原出的 DataType」，不是某个文档实例里的值。

### 它解决的核心问题

把用户在 `.sd` 里写的「字段 + indexing: attribute」翻译成一组互不重复的维度：标量类型（int/string/tensor/…）、集合形态（single/array/weightedset）、编码提示（fast-access、mutable、paged、bitvector）、排序与字典、近邻参数。C++ 核拿到这些维度才知道：该分配定长格还是变长格、要不要建字典、要不要带位置权重、要不要挂 HNSW 图。`Attribute` 就是把这些维度收拢成一份可校验、可比较、可导出的对象。

<figure class="wiki-viz" data-viz="vespa-attribute-single-vs-multi" data-kind="state-diff" data-title="单值属性与多值属性的存储形态对比"></figure>

## 数据结构长什么样

### Type 枚举与导出名

`Attribute.Type` 枚举有 BYTE、SHORT、INTEGER、LONG、FLOAT16、FLOAT、DOUBLE、STRING、BOOL、PREDICATE、TENSOR、REFERENCE、RAW 共 13 项。每项带两个字符串：`myName`（声明名，如 `"integer"`）与 `exportAttributeTypeName`（导出名，如 `"INT32"`）。`getName()` 返回前者，`getExportAttributeTypeName()` 返回后者。导出时 `AttributeFields.getConfig` 用后者填 cfg 的 datatype 枚举——这就是 `INTEGER` 在 `attributes.cfg` 里变成 `INT32` 的原因。

### CollectionType 三态

`CollectionType` 有 SINGLE、ARRAY、WEIGHTEDSET 三值，各带大写名字。`convertCollectionType(DataType)` 把字段类型映射到其中之一：`ArrayDataType` → ARRAY，`WeightedSetDataType` → WEIGHTEDSET，`TensorDataType` / `PrimitiveDataType` / `NewDocumentReferenceDataType` → SINGLE，其余抛 `IllegalArgumentException("Field ... not supported in convertCollectionType")`。这个映射决定了「一个文档在该属性列里有几个格子」：单值一列一格，数组一列多格，带权集合一格一值一权重。

### 标量开关与张量字段

`Attribute` 有一组布尔开关：`removeIfZero`、`createIfNonExistent`（来自 weighted set 配置）、`enableOnlyBitVector`（纯过滤属性，由 ranking 派生）、`fastRank`、`fastSearch`、`fastAccess`、`mutable`、`paged`、`labelPostings`。张量相关字段是 `Optional<TensorType> tensorType`、`Optional<DistanceMetric> distanceMetric`、`Optional<HnswIndexParams> hnswIndexParams`、`Optional<QuantizationParams> quantizationParams`。`distanceMetric()` 缺省返回 `DEFAULT_DISTANCE_METRIC = EUCLIDEAN`，所以未显式声明也会导出一条距离度量。

`DistanceMetric` 枚举有 EUCLIDEAN、ANGULAR、GEODEGREES、INNERPRODUCT、HAMMING、PRENORMALIZED_ANGULAR、DOTPRODUCT 七项。`Sorting` 是独立对象，含 `Function`（UCA/LOWERCASE 等）与 `Strength`（PRIMARY/SECONDARY 等）枚举，`isDescending()` 决定导出时 `sortascending(false)` 是否写入。

除了枚举与开关，`Attribute` 还持有一组控制「属性列怎么用」的布尔量：`removeIfZero` 让 weighted set 里权重归零的成员在写入时被丢弃，`createIfNonExistent` 让更新时缺失的成员自动创建，`enableOnlyBitVector` 把纯过滤属性压成位向量，`mutable` / `paged` 分别允许原地更新与分页存储。这些布尔量没有专门的枚举类，直接以字段形式存在，靠 getter 暴露给 `AttributeFields.getConfig` 逐条写进 cfg。它们的默认值大多是 false，只在用户显式声明或由 ranking 派生时才打开——这意味着「不开则省」是属性存储设计的基本取向。

`aliases` 是一个 `LinkedHashSet<String>`，记录属性的别名；`prefetch` 是可空的 `Boolean`，null 表示用默认决策。`isPosition` 标记该属性是否由位置表达式生成，与 `AttributeFields` 里 `hasPosition` 的唯一性检查呼应。`arity` / `lowerBound` / `upperBound` / `densePostingListThreshold` 四个数值服务于布尔索引（predicate/boolean 属性）的位布局与稠密 posting 阈值，默认值来自 `BooleanIndexDefinition` 的常量。这些字段合起来说明：`Attribute` 并非只描述「标量还是张量」，而是把属性列的编码、更新、过滤、位置与布尔索引所有维度都收在一份声明里。

### 构造即拆分

主构造器 `Attribute(String schemaName, String fieldName, String name, DataType fieldType)` 一行调用四个静态转换：`convertDataType`、`convertCollectionType`、`convertTensorType`、`convertTargetType`，然后 `setRemoveIfZero(fieldType instanceof WeightedSetDataType wsdt && wsdt.removeIfZero())` 与 `setCreateIfNonExistent(...)`。也就是说，DataType 在构造那一刻就被拆成类型、集合形态、张量类型与引用目标四份信息，后续不再回头查原始类型——除非 `getDataType()` 用 `toDataType` 把它们拼回去。

另有两个便捷构造器：`Attribute(String name, Type type, CollectionType collectionType)` 与 `Attribute(String name, Type type, CollectionType collectionType, Optional<TensorType> tensorType, Optional<StructuredDataType> referenceDocumentType)`，它们绕过 DataType 直接接收已拆好的维度，用于测试与需要手工构造属性的场景。`toString()` 返回 `attribute '<name>' (<tensorType 或 type>)`，把张量属性按张量类型串打印、其余按枚举打印——部署日志里看到的就是这个形态。这三个入口共同说明：`Attribute` 的规范状态就是那几组维度，DataType 只是最常见的输入形式。

<figure class="wiki-viz" data-viz="vespa-attribute-validation-fork" data-kind="flow-chart" data-title="类型与多值开关冲突在派生期被拒绝的分叉"></figure>

## 怎么实现的

### 第一步：validateDataType 先挡住不支持的形状

`convertDataType` 第一行 `validateDataType(schemaName, fieldName, fieldType)`。它检查两种非法情况：`MapDataType` 直接 `failDataType` 报「Field 'x' of type 'map<k,v>' cannot be an attribute. Instead specify the struct fields to be searchable as attribute」；`ArrayDataType` 且嵌套类型是 `StructDataType` 时报 `array<Struct>` 不可做属性。注意这里的拒绝粒度：map 与 array-of-struct 整类被拒，而不是逐个字段。错误信息明确告诉用户「去指定 struct 字段做属性」——引导用户改用 `ComplexAttributeFieldUtils` 支持的复杂字段拆分路径。

### 第二步：convertDataType 按值类型分派

校验通过后，`convertDataType` 先看 `fieldType instanceof NewDocumentReferenceDataType` → `Type.REFERENCE`；`CollectionDataType` 递归剥嵌套（所以 `array<string>` 与 `weightedset<int>` 都折成内层类型）；再 `fieldType.createFieldValue()` 造值并按值类分派：`StringFieldValue` → STRING，`IntegerFieldValue` → INTEGER，`LongFieldValue` → LONG，`FloatFieldValue` → FLOAT，`DoubleFieldValue` → DOUBLE，`BoolFieldValue` → BOOL，`Float16FieldValue` → FLOAT16，`ByteFieldValue` → BYTE，`Raw` → RAW，`PredicateFieldValue` → PREDICATE，`TensorFieldValue` → TENSOR；其余抛「Don't know which attribute type to convert ... to」。

这里有个值得注意的顺序：集合类型判定在值类型分派之前，所以 `weightedset<string>` 先剥成 string 再映射成 STRING，集合形态由 `convertCollectionType` 单独记录。两套判定各管一维，互不干扰——这正是「一个字段的属性形态由类型与多值开关共同定死」的实现方式。

### 第三步：convertCollectionType 决定单值还是多值

如前所述，Array → ARRAY、WeightedSet → WEIGHTEDSET、其余支持的形态 → SINGLE。这个函数是私有的，只在构造时被调用一次，结果存进 `collectionType` 字段，后续通过 `getCollectionType()` 读取。`convertToArray()` 提供「把单值属性改成数组属性」的能力：clone 自身再把 `collectionType = ARRAY`。它服务于复杂字段派生——`AttributeFields.deriveAttributeAsArrayType` 把 struct 子字段的属性转成 ARRAY，因为复杂字段每个文档有多个元素。

### 第四步：张量与引用目标单独抽取

`convertTensorType` 只在 `fieldType instanceof TensorDataType` 时返回 `Optional.of(((TensorDataType) fieldType).getTensorType())`，否则空。`convertTargetType` 对 `NewDocumentReferenceDataType` 取 `getTargetType()`，否则空。两者分别存进 `tensorType` 与 `referenceDocumentType`。`toDataType` 在还原时：`TENSOR` 用 `tensorType.orElseThrow(IllegalStateException::new)` 取类型再造 DataType；`REFERENCE` 走 `createReferenceDataType()`，若 `referenceDocumentType` 为空则抛 `IllegalStateException("Referenced document type is not set")`——这说明引用类型属性必须带目标类型，不能凭空构造。

### 第五步：isPrefetch 的默认决策

`isPrefetch()` 决定属性是否进首遍 summary 预取（用于 blending、uniquing 等）。逻辑是：若 `prefetch != null` 用显式值；否则 `tensorType.isPresent()` 返回 false、`CollectionType.SINGLE.equals(collectionType)` 返回 true、其余（即多值）返回 false。源码注释写明：单值属性缺省预取（若 summary 为真），多值不预取。这是一条「按形态默认」的决策：单值便宜所以默认取，多值与张量贵所以默认不取。`getPrefetchValue()` 返回可空显式值，`setPrefetch(Boolean)` 允许 null 表示「用默认」。

### 第六步：setFastRank 检查张量维度

`setFastRank(boolean value)` 不是简单赋值。它先造一个 `badGen` 供应商，消息是「does not support 'fast-rank'. Only supported for tensor types with at least one mapped dimension」；然后 `tensorType.orElseThrow(badGen)` 取张量类型，遍历 `tt.dimensions()`，若 `dim.isMapped()` 就赋 `this.fastRank = value` 并 return，否则走完循环抛 `badGen.get()`。也就是说 fast-rank 只对「至少一个 mapped 维度」的张量属性合法。想在密集张量（全是 indexed 维）上开 fast-rank 会在设置时就被拒。

### 第七步：setLabelPostings 的更严格约束

`setLabelPostings(boolean value)` 用同样的 `badGen` 模式，但条件是「只能用于恰好一个 mapped 维度且没有 indexed 维度的张量」：`tt.dimensions().size() != 1 || !tt.dimensions().get(0).isMapped()` 时抛异常。这比 fast-rank 严——后者只要「至少一个」mapped，前者要求「恰好一个且无 indexed」。原因是 label postings 把标签词建成 posting 列表，只有纯标签张量（单个 mapped 维）才语义清晰。这类约束在配置解析期触发，错在部署日志里直接报出。

### 第八步：isCompatible 的逐项比较

`isCompatible(Attribute other)` 比较两个属性是否描述同一实体：type、collectionType、isPrefetch、removeIfZero、createIfNonExistent、enableOnlyBitVector、fastSearch、mutable、paged、labelPostings、sorting、dictionary、tensorType、referenceDocumentType、distanceMetric、hnswIndexParams、quantizationParams 逐项相等才返回 true。注意它**不比较 name**——这正是 `AttributeFields.deriveAttribute` 能按名去重、复用已有对象的基础：同名但形态不同的属性会被认为不兼容，但仍共用第一次的对象（这是实现的取舍，去重只按名字）。`equals` 先比 `name` 再调 `isCompatible`。

### 第九步：hashCode 与可变性

`hashCode` 用 `Objects.hash(name, type, collectionType, sorting, dictionary, isPrefetch(), fastAccess, removeIfZero, createIfNonExistent, isPosition, mutable, paged, labelPostings, enableOnlyBitVector, tensorType, referenceDocumentType, distanceMetric, hnswIndexParams, quantizationParams)`。它与 `isCompatible` 的字段集并不完全一致（比如 fastAccess 进 hashCode 但不进 isCompatible，distanceMetric 进两者），源码注释提醒「Remember to change hashCode and equals when you add new fields」——新增字段时必须同步维护这三处，否则会出现「equals 相等但 hashCode 不同」的契约破坏。`Attribute implements Cloneable, Serializable`，`clone()` 用 `super.clone()` 浅拷贝，失败抛 `RuntimeException("Programming error")`。

### 第十步：导出时类型名如何落 cfg

回到 `AttributeFields.getConfig`：`.datatype(Enum.valueOf(attribute.getType().getExportAttributeTypeName()))` 用导出名，`Enum.valueOf(attribute.getCollectionType().getName())` 用集合名。张量、距离、HNSW、量化分别写 `.tensortype(...)`、`.distancemetric(...)`、`.hsw.enabled(true)` 等。这部分在 f15 已详述，这里只需记住：`Attribute` 自身的枚举与 getter 是导出的唯一数据源，派生阶段不再做二次类型判断。

回看这十步，`Attribute` 的机制可以概括为：构造期把 DataType 拆成类型、集合、张量、引用四维并校验，setter 期按张量维度约束 fast-rank/label-postings，运行期提供 prefetch 默认决策与兼容性比较，导出期由枚举 getter 把声明翻成 cfg。它把「属性该长成什么样」固化在一个可校验的对象里，让派生阶段只管收集与翻译。

## 一次操作里数据怎么变

拿两个字段走一遍。第一个 `field tags type weightedset<string> { indexing: attribute }`。解析期 `SDField` 造 `Attribute(schemaName, fieldName, "tags", WeightedSetDataType(string))`。`validateDataType` 检查：不是 map、不是 array-of-struct，通过。`convertDataType` 先判非引用、是 `CollectionDataType`，递归剥嵌套得到 string，造 StringFieldValue → `Type.STRING`。`convertCollectionType` 判 WeightedSetDataType → `CollectionType.WEIGHTEDSET`。`convertTensorType` 与 `convertTargetType` 都空。构造末尾从 wsdt 读 `removeIfZero` / `createIfNonExistent`。`getDataType()` 还原：`toDataType(STRING)` → `DataType.STRING`，WEIGHTEDSET 包一层 → `weightedset<string>`，与原始类型一致。

查询时若按权重阈值筛成员，靠的是这份 WEIGHTEDSET 声明：C++ 多值列按「值 + 权重」成对存储，过滤时逐成员比阈值，不必扫别的文档。这也是 f15 图里「多值属性贵」的来源——列里多出偏移与权重数组。导出侧还会把 `removeIfZero` / `createIfNonExistent` 两个开关写进 cfg，它们直接来自构造时对 weighted set 类型的读取，不需要用户在 index 块里再写一遍。换句话说，同一份 `weightedset<string>` 声明同时决定了「建成带权多值列」与「零权重成员如何处理」两件事。

第二个 `field embedding type tensor<float>(d[3]) { indexing: attribute }`。`validateDataType` 通过（TensorDataType 不是 map/array-of-struct）。`convertDataType` 造 TensorFieldValue → `Type.TENSOR`。`convertCollectionType` 判 TensorDataType → SINGLE。`convertTensorType` 抽出 `TensorType("tensor<float>(d[3])")` 存进 `tensorType`。此时若用户写了 `{ fast-rank }`，`setFastRank` 遍历维度发现 `d[3]` 是 indexed 维、没有 mapped 维，抛 `IllegalArgumentException`——配置在这里就被拒，不会建出无法 fast-rank 的列。若写 `{ label-postings }`，同样因「不是恰好一个 mapped 维」被拒。

若改成 `tensor<float>(label)`,`label` 是 mapped 维：`setFastRank(true)` 找到 mapped 维，赋值成功；`setLabelPostings(true)` 检查 size==1 且 mapped，成功。导出时 `getConfig` 写 `datatype=TENSOR`、`tensortype=tensor<float>(label)`、`distancemetric=EUCLIDEAN`（缺省）、`fastsearch(true)`（因 `isFastRank()` 为真，与 fastSearch 共用一位）、`labelpostings(true)`。C++ 核据此建张量存储并挂标签 posting——注意这与密集张量走的是两条完全不同的物理路径：前者把标签当稀疏键建 posting，后者把维度展开成定长格子。同一个 `Type.TENSOR` 枚举，因 `tensorType` 的维度形态不同，落到 C++ 侧就是两种存储。这说明「类型决定列形态」还要加上一句：张量属性的最终形态还由维度类型与附加开关共同决定。

最后看冲突组合：若用户给 `tags`（WEIGHTEDSET）写 `{ fast-rank }`，`tensorType` 为空，`setFastRank` 的 `orElseThrow(badGen)` 直接抛异常，消息指明只支持带 mapped 维的张量。这个失败发生在属性构造期、早于 `AttributeFields` 汇总，所以派生清单里根本不会出现这条非法属性——不会建出用不了的列。同样地，一个 `array<struct>` 字段在 `validateDataType` 就被拒，用户得到的提示是「改用 struct 子字段声明属性」，而不是等到查询时才发现该字段根本没建成功。把两类校验都收在构造期，正是「冲突在派生期就被挡下」这条承诺的落点。

## 关键取舍

**构造期校验 vs 导出期校验。** `Attribute` 把类型与张量维度校验放在构造与 setter 阶段，而不是等 `AttributeFields.getConfig` 导出时才查。好处是错误定位到字段声明本身、更早失败；代价是 `AttributeFields.derive` 里对复杂字段还有一套独立的 `ComplexAttributeFieldUtils` 判定，两处校验要实现语义一致，否则会出现「构造过了但派生被拒」的割裂。

**单值默认预取 vs 多值/张量默认不取。** `isPrefetch` 用形态做默认决策：单值低代价所以预取，多值与张量高代价所以不取。这是「按成本默认」的取舍，用户可用 `setPrefetch` 显式覆盖。代价是默认行为隐含在方法逻辑里，不看源码很难解释「为什么这个属性没进首遍 summary」。

**导出名与声明名分离。** `Type` 同时持有 `myName`（"integer"）与 `exportAttributeTypeName`（"INT32"），让声明语言用友好名字、cfg 用紧凑枚举名。代价是新增类型要同步维护两个字符串与三处比较/哈希，源码用大写注释提醒这件事。

## 边界与常见误解

- **误解一：`Attribute` 就是 C++ 属性列。** 不是。它是声明对象，`AttributeFields` 收集后写成 `attributes.cfg`，真正的列由 C++ `attributevector` / 多值存储建。
- **误解二：map 字段可以直接做属性。** 不行。`validateDataType` 对 `MapDataType` 直接抛异常，要求改用 struct 子字段声明属性；这由 `ComplexAttributeFieldUtils` 的拆分路径处理。
- **误解三：数组里装 struct 可以做属性。** 不行。`validateDataType` 对 `array<StructDataType>` 抛异常，理由同 map。
- **误解四：没声明距离度量的张量属性没有距离配置。** 有。`distanceMetric()` 缺省返回 `EUCLIDEAN`，导出时无条件写一条。
- **误解五：fast-rank 能开在任何张量上。** 不能。`setFastRank` 要求至少一个 mapped 维度，纯 indexed 维张量会抛异常。
- **误解六：label-postings 的条件和 fast-rank 一样。** 不一样。前者要求「恰好一个 mapped 维且无 indexed 维」，后者只要求「至少一个 mapped 维」。
- **误解七：多值属性默认进首遍 summary 预取。** 不进。`isPrefetch()` 对非 SINGLE 集合类型返回 false，除非显式 `setPrefetch(true)`。
- **误解八：引用类型属性可以缺目标类型。** 不行。`toDataType` 的 REFERENCE 分支走 `createReferenceDataType()`，`referenceDocumentType` 为空时抛 `IllegalStateException`。
- **误解九：`equals` 与 `isCompatible` 完全等价。** 不完全。`isCompatible` 不比较名字，而 `equals` 先比 `name` 再调 `isCompatible`；`hashCode` 的字段集又与前两者略有差异，源码注释专门提醒新增字段要同步维护三处。
- **误解十：所有 TENSOR 属性物理形态一样。** 不一样。带 mapped 维且开 label-postings 的张量走稀疏标签 posting，纯 indexed 维的密集张量走定长格子；`tensorType` 的维度形态与附加开关共同决定最终存储。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `config-model/src/main/java/com/yahoo/schema/document/Attribute.java` | `Attribute`、`Type`、`CollectionType`、`DistanceMetric`、`validateDataType`、`convertDataType`、`convertCollectionType` | 类型拆分、集合形态与构造期校验 |
| `config-model/src/main/java/com/yahoo/schema/document/Attribute.java` | `convertTensorType`、`convertTargetType`、`toDataType`、`getDataType`、`createReferenceDataType` | 张量/引用类型的抽取与还原 |
| `config-model/src/main/java/com/yahoo/schema/document/Attribute.java` | `setFastRank`、`setLabelPostings`、`isPrefetch`、`isCompatible`、`hashCode`、`convertToArray` | 维度约束、默认决策、兼容性比较与数组转换 |
| `config-model/src/main/java/com/yahoo/schema/document/SDField.java` | `SDField`、`getAttributes`、`addAttribute`、`doesAttributing`、`setIndexStructureField` | 属性声明的宿主字段 |
| `config-model/src/main/java/com/yahoo/schema/document/Sorting.java` | `Sorting`、`Function`、`Strength`、`isDescending`、`getFunction`、`getStrength` | 排序方向与函数/强度枚举 |
| `config-model/src/main/java/com/yahoo/schema/derived/AttributeFields.java` | `AttributeFields`、`deriveAttribute`、`getConfig`、`FieldSet` | 汇总去重与导出翻译 |
| `config-model/src/main/java/com/yahoo/schema/document/ImmutableSDField.java` | `ImmutableSDField`、`getAttributes`、`getName`、`getDataType` | 派生期读取字段属性的只读接口 |

## 参考

- [Vespa 官方文档：属性字段参考](https://docs.vespa.ai/en/reference/schema-reference.html#attribute)
- [Vespa 官方文档：张量与近邻搜索](https://docs.vespa.ai/en/tensor-user-guide.html)
- [Vespa 源码仓库：Attribute.java](https://github.com/vespa-engine/vespa/blob/master/config-model/src/main/java/com/yahoo/schema/document/Attribute.java)

## 与主核 / AI 的关系

**与主核的关系**：`Attribute` 相当于主核里列的存储属性声明——类型、是否数组、排序规则、索引/前缀等维度在 DDL 里一次定死，catalog 把它们做成可查询元数据，存储引擎照此选编码。Vespa 把这份声明固化在 Java 对象里、导出成 cfg 快照，且把「fast-rank 要 mapped 维」这类约束藏在 setter 逻辑中，运行期不可查询。主核值得坚持的是把这些约束显式化、可 `EXPLAIN`，而不是只在构造时抛一个消息。

**与 AI 工程的关系**：agent 的检索配置里，字段形态（单值/多值、标量/张量、是否过滤）一旦声明错，存储成本与查询能力会差一个量级。`Attribute` 给出两条可借鉴的纪律：其一，把形态拆成正交维度（类型、集合、编码提示、排序、近邻参数），让每个维度独立校验与比较；其二，把约束前移到声明构造期（validateDataType、维度检查），让错误在部署时就精确到字段，而不是等查询静默变慢或出错。给 LLM 生成检索 schema 做校验时，同样应该在配置落库前就回答「这个字段会建成哪种列、约束是否满足」，而不是等到线上召回异常再回头查。
