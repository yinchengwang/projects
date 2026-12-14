---
project: vespa
feature: sd-document-type
title: SDDocumentType：schema 声明的文档类型
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/schema/document/SDDocumentType.java
    symbols: [SDDocumentType, VESPA_DOCUMENT, inheritedTypes, ownedTypes, annotationTypes, docType, structType, fieldSets, addType, inherit, addField, fieldSet, getField, setStruct, validateId, setFieldId]
  - path: config-model/src/main/java/com/yahoo/schema/document/SDField.java
    symbols: [SDField, structFields, actuallyMakeStructFields, getStructField, getStructFields, setId]
  - path: document/src/main/java/com/yahoo/document/DocumentType.java
    symbols: [DocumentType, contentStructType, inherits, fieldSets, addField, getField, register, fieldIteratorThisTypeOnly]
---

# SDDocumentType：schema 声明的文档类型

## 先讲个场景

你在 `music.sd` 里写 `schema music { document music { ... } }`，里面列了 `title`、`year`、`artist` 三个 `field`，又用 `struct address { ... }` 声明了一个地址结构，然后给某个字段写上 `indexing: summary | index`。部署时你以为自己声明的是「一个 JSON 模板」，字段想加就加、想改名就改名。真正跑起来才发现三件事。

第一件，你在另一个 `.sd` 里也写了个 `struct address`，部署直接报「Data type 'address' has already been used」——结构名在这个文档类型名下是唯一的，不是随便重名的标签。第二件，你给 `artist.name` 这种带点的子字段写查询，发现声明期字段表里根本没有一行叫 `artist.name` 的原始声明，它由结构字段展开得来；父字段 `artist` 自己也带索引脚本，但查的时候只有叶子路径能命中。第三件，你把 `year` 的索引从 `attribute` 改成 `index` 后重新发布，喂数据端拿到的类型对象里，`year` 仍然只有「字段名 + 数据类型」两件事，那些 `indexing`、`attribute` 注解一行都不跟着过去——它们早就在派生阶段被消费掉了。

三件事指向同一个对象：`.sd` 的 `document` 块被编译成 `SDDocumentType`，它是声明期持有字段列表、结构定义、继承关系与注解的**最小可引用单元**。这一页讲它装了什么、字段怎么进表、结构字段怎么展开，以及它和运行期 `DocumentType` 的那道分界线。

## 一句话职责

`SDDocumentType` 是配置模型里的声明期文档类型：它包装一个 `DocumentType` 用来记名字与字段，旁边再挂 `inheritedTypes`、`ownedTypes`、`annotationTypes`、`structType`、`fieldSets` 五份声明期资料；`addField` 把字段登记进去时会做继承一致性与大小写重复的检查，`getField` 遇到点号路径会下钻到结构子字段，最后经 `DocumentModelBuilder` 派生成运行期类型供喂数据与查询使用。

## 机制是什么

### 它不是运行期类型，而是运行期类型的声明期外壳

`SDDocumentType` 里有一个 `docType` 字段，类型是 `com.yahoo.document.DocumentType`。这说明两者的关系不是「两个各自独立的类」，而是**声明期对象持有一个运行期对象**：类型名与字段本体记在 `docType` 里，`SDDocumentType` 自己负责那些运行期类型不负责的东西——继承列表、名下拥有的结构类型、注解注册表、字段集、文档引用与导入字段。构造函数 `SDDocumentType(String name, Schema schema)` 第一件事就是 `docType = new DocumentType(name)`，然后做 ID 冲突校验，再 `inherit(VESPA_DOCUMENT)`。

这一步解释了为什么声明期能「随便写」而运行期不能：声明期对象是可变的，字段一条条加、继承关系一条条挂；等它被注册进管理器，`DocumentType.addField` 就会因为 `isRegistered()` 抛「You cannot add fields to a document type that is already registered」。声明期是编辑态，运行期是发布态。

### 一个文档类型默认继承根类型

构造函数末尾的 `inherit(VESPA_DOCUMENT)` 不是装饰。静态块里 `VESPA_DOCUMENT` 用 `VespaDocumentType.INSTANCE.getFullName().getName()` 建出来，还顺手 `addType(createSDDocumentType(PositionDataType.INSTANCE))`，把内置的位置结构挂在根类型名下。`inherit` 自己有三道规矩：传入 `null` 直接返回；继承自己抛「cannot inherit itself」；同一 `DataTypeName` 已经在 `inheritedTypes` 里就不重复放。

所以 `fieldSet()` 的结果永远比 `docType.fieldIteratorThisTypeOnly()` 多一层：它先把父类型的字段按名字铺进 `LinkedHashMap`，再用本类型自己的字段覆盖同名项，最后包成 `LinkedHashSet` 返回。父类型字段排在前面、子类型只覆盖值不改顺序——这条顺序约定在后面的派生与序列化里都会被用到。

### 字段与结构名字各占一张表

`ownedTypes` 用 `NewDocumentType.Name` 作键，装的是这个文档类型**名下声明的 struct**，不是并列的文档类型；`getType(name)` 先查 `ownedTypes`，查不到再递归问每个父类型。`addType` 挡住两种情况：同名结构已存在（「has already been used」）、结构名与定义它的文档同名（「cannot have same name as its defining document」）。`annotationTypes` 是另一张独立的表，由 `addAnnotation` 注册，与字段表没有重合。

这三种写法得到的有序快照，是后面倒排、摘要与喂数据端共同依赖的基线：谁先谁后不只是一份清单的观感，而是字段序号与默认遍历顺序的来源。把「字段本体」和「字段的声明期注解」分开，是理解后面 state-diff 的关键：派生阶段消费的是后者，运行期留下的是前者。上一节看到的是整只对象装了什么；再往下一层，要看清每个格子里具体放的是什么——尤其是字段本体那一格，它其实是一个会继续长大的结构体，而不是一个扁平数组。

<figure class="wiki-viz" data-viz="vespa-sd-document-type-layout" data-kind="struct-layout" data-title="SDDocumentType 的类型名、字段表与四张声明期附表的布局"></figure>

## 数据结构长什么样

### 声明期对象的字段清单

| 字段 | 类型 | 装的是什么 |
|---|---|---|
| `docType` | `DocumentType` | 类型名与字段本体，构造时新建 |
| `inheritedTypes` | `Map<DataTypeName, SDDocumentType>` | 显式继承的父文档类型 |
| `ownedTypes` | `Map<NewDocumentType.Name, SDDocumentType>` | 本类型名下声明的 struct |
| `annotationTypes` | `AnnotationTypeRegistry` | 注解类型注册表 |
| `structType` | `DataType` | 把文档类型当结构用时的结构体 |
| `fieldSets` | `FieldSets` | 处理阶段回填的字段集合 |
| `documentReferences` | `DocumentReferences` | 跨文档引用声明 |
| `temporaryImportedFields` | `TemporaryImportedFields` | 导入字段的临时清单 |

没有一列存文档 ID 或字段值。`fieldSets` 的注释写着它由处理阶段回填，目的是「先构建完整 Search 与 SDDocumentType，再设字段集」——这是一个**两阶段装配**的信号：对象先被造出来，再被处理器逐步补齐。

### 字段表是 LinkedHashMap，顺序就是声明顺序

`SDField` 自己是 `Field` 的子类，一个 `SDField` 有名字、数字 ID、数据类型。但声明期字段上还并排放着 `indexingScript`、`structFieldIndexingScript`、`indices`、`attributes`、`summaryFields`、`matching`、`ranking`、`stemming`、`normalizing`、`indexLinguisticsProfile` 等一整套开关。`SDDocumentType.addField` 把这样的对象交给 `docType.addField(field)`，运行期类型只按名字与数据类型认它。

`fieldSet()` 用 `LinkedHashSet` 保序，`allTypes()` 先递归铺父类型的 `ownedTypes` 再 `putAll(ownedTypes)`，`fieldsInherited()` 用 `LinkedHashMap` 按名字去重——三处都选了有顺序的实现，这不是风格问题：字段序号在序列化里要用，顺序漂移等于格式漂移。

### 运行期一侧只有结构体与继承链

`DocumentType` 继承 `StructuredDataType`，核心字段是 `contentStructType`（一个 `StructDataType`，构造时的名字是 `<documentName>.header`）、`inherits` 列表、`fieldSets` 映射、导入字段名集合与声明过的结构类型表。`getField(String)` 只做两件事：先在 `contentStructType.getField(name)` 查；没查到且类型**尚未注册**时，沿 `inherits` 递归问父类型。`getField(int)` 同构，把名字换成 ID。一旦注册完成，继承字段已经被 `register()` 复制进 `contentStructType`，递归分支就不再走。

`DocumentType.register()` 的过程很值得记：它克隆 `contentStructType`，清空字段，把 `getAllUniqueFields()` 的结果重新加进去，再 `assign` 回原对象；随后注册内容结构体，最后调 `manager.registerSingleType(this)`。也就是说注册动作**重写了字段表**，把继承来的字段实体化到本类型里。此后 `getField(String)` 的递归分支不再生效，所有字段都从同一张结构体表里取，这正是运行期能做到 O(1) 按名查的前提。

### 一份声明与一份运行时的对照

下面这张表把同一字段在两边的形态摆在一起，注意「注解」这一列在运行期完全消失：

| 侧 | 谁持有字段 | 字段可见内容 | 结构字段表达 |
|---|---|---|---|
| 声明期 | `SDDocumentType.docType` 里的 `SDField` | 名字、ID、数据类型 + `indexingScript`、`indices`、`attributes` 等 | `SDField.structFields`，点号路径展开 |
| 运行期 | `DocumentType.contentStructType` 里的 `Field` | 名字、ID、数据类型 | 独立的 `StructDataType`，靠 `getField(int)` 与字段集访问 |

<figure class="wiki-viz" data-viz="vespa-sd-document-type-decl-runtime" data-kind="state-diff" data-title="同一字段在声明期 SDField 与运行期 Field 中的差异"></figure>

## 怎么实现的

### 第一步：构造器把名字、ID 校验和根继承一次做完

`SDDocumentType(String name, Schema schema)` 的执行顺序是：`docType = new DocumentType(name)` → `validateId(schema)` → `inherit(VESPA_DOCUMENT)`。`validateId` 在 `schema` 为 `null` 或 `schema.getDocument(getName()) == null` 时直接返回；否则说明同一 ID 已被别的文档类型占用，抛「already uses ID」。注意它比较的是 `schema.getDocument(getName())`，也就是**按名字**找已有文档，而不是按数字 ID 算出来再比——做法比文案朴素。

`SDDocumentType` 还实现了 `Cloneable`。`clone()` 会克隆 `docType`、`putAll` 继承表、共享 `structType`，但源码自己留了一句 `TODO this isn't complete; should it be..?!`。所以克隆出来的是**浅拷贝的声明期对象**：附表是新的引用容器，里面的元素仍是同一批对象。依赖它做隔离会踩坑。

### 第二步：`addField` 的三道检查

`addField(Field field)` 先调 `verifyInheritance(field)`：遍历每个父类型的 `fieldSet()`，若有同名字段但数据类型不同，抛「Datatype cannot be different from that of same field in the supertype」。接着遍历 `docType.fieldIteratorThisTypeOnly()`，用 `equalsIgnoreCase` 查重，命中抛「Duplicate (case insensitively)」。最后才 `docType.addField(field)`。

顺序很重要：**继承一致性检查在前、同类型重复检查在后**。前者跨父类型、后者只看本类型；如果反过来，子类型里写一个与父类型同名的字段会先通过本类型检查，再在继承检查里炸——现在的顺序让错误信息先指向「继承冲突」而不是「重复」，排障时定位更快。另有重载 `addField(String, DataType)` 与带 `code` 的重载，都先 `new SDField(...)` 再走这条统一路径。

### 第三步：`setFieldId` 把数字 ID 写进字段

`setFieldId(SDField field, int id)` 只有一行：`field.setId(id, docType)`。`SDField.setId` 除了调用父类，还会把 `idOverride` 置 `true`；之后 `setDataType` 重算字段 ID 时看到 `idOverride` 为 `true` 就不再用 `calculateIdV7` 覆盖。这条链说明声明期的字段 ID 有两种来源：解析阶段显式指定（覆盖优先），或者由字段类型算出默认值（V7 算法）。一旦显式指定过，后面改类型不会改动它。

### 第四步：`getField` 处理点号路径与继承回退

`SDDocumentType.getField(String name)` 分两段。名字里含 `.` 时，按第一个点切成 `superFieldName` 与 `subFieldName`；先在 `docType.getField(superFieldName)` 找父字段，找到且它是 `SDField` 就转调 `superField.getStructField(subFieldName)`；找到但不是 `SDField` 则抛「Field X is not an SDField」。名字不含点或点路径没匹配时，再走 `docType.getField(name)`，查不到就遍历 `inheritedTypes.values()` 递归问父类型。

`SDField.getStructField(String name)` 自己也能吃点号：它同样按第一个点切分，在 `structFields` 里找到第一段后再递归下去。两边都支持点号不是重复实现，而是**两级查表**：`SDDocumentType` 负责在文档字段层面切第一刀，`SDField` 负责在结构字段层面继续切。

### 第五步：结构字段由 `actuallyMakeStructFields` 惰性展开

`SDField.getStructFields()` 与 `getStructField()` 都先调 `actuallyMakeStructFields()`。这个私有方法有一条 `doneStructFields` 短路，只在第一次真正展开：它用 `getFirstStructOrMapRecursive()` 剥掉 `CollectionDataType` 外壳，遇到 `MapDataType` 就补出 `key`、`value` 两个子字段，遇到 `StructDataType` 或带类型的结构则按字段逐个生成 `SDField`，子字段名字是 `父名 + "." + 子名`，还会把父字段的 `matching` 合并进去。

递归深度有硬闸：`structFieldDepth >= 10` 就停下，源码注释直说「too risky, infinite recursion」。如果展开过程中发现 `subType == null` 但 `structFields` 已经非空，抛「Cannot find matching (repo=...) for subfields in ...」。这解释了一件事：结构体字段不是声明时就在字段表里排队，而是**第一次访问时按类型定义展开**；展开失败会当场报错，不会等到喂数据。

### 第六步：结构索引脚本由处理阶段补上

`StructFieldIndexing.process` 遍历所有具体字段，对 `field.usesStructOrMap()` 且不是地理位置的字段，调 `structFieldIndexingScript` 生成一段脚本：开头 `InputExpression(字段名)`，中间对每个可索引的结构子字段插一条 `ForEachFieldExpression(局部路径, annotateExpression(...))`，结尾 `PassthroughExpression(字段名)`。子字段若是 `EXACT` 或 `WORD` 匹配就包 `ExactExpression`，否则包 `TokenizeExpression`。

这段脚本说明结构字段的索引是**就地标注**：复合字段整体透传，只有命中的字符串子字段被标上词元或精确匹配信息，后端据此建索引。所以查询必须用子字段名——父字段在索引里只是通道，不是可检索的词项来源。

<figure class="wiki-viz" data-viz="vespa-sd-document-type-struct-expand" data-kind="flow-chart" data-title="结构字段展开成子字段并生成索引脚本的分叉流程"></figure>

## 一次操作里数据怎么变

拿一段声明走一遍：`document music` 有 `title`（string）、`year`（int）、`artist`（struct，含 `name` 与 `country`），`title` 写 `indexing: summary | index`。

1. **解析**：`ConvertParsedSchemas` 建出 `SDDocumentType("music", schema)`，构造器内部造 `DocumentType("music")`，ID 校验通过后继承 `VESPA_DOCUMENT`。此刻 `inheritedTypes` 只有根类型一项，`docType` 字段表里还没有任何业务字段，`fieldSet()` 只返回从根类型继承来的内置字段。
2. **加字段**：三个字段依次经 `addField` 进入。每次先查父类型有没有同名同类型字段（只有根类型，没有），再查本类型已有字段的大小写重复，最后写入 `contentStructType`。`fieldSet()` 此刻返回根类型字段 + 本类型三个字段，父在前。
3. **补声明期注解**：`title` 的 `indexing` 脚本被解析成 `ScriptExpression`，`setIndexingScript` 遍历语句里的 `AttributeExpression` 建 `Attribute`；这里写的是 `index`，所以 `doesIndexing()` 为真、`doesAttributing()` 为假。`indices` 与 `attributes` 两张表按各自情况被填。
4. **访问结构子字段**：某处调用 `getField("artist.name")`，`SDDocumentType` 切出 `artist`，确认它是 `SDField` 后转 `getStructField("name")`；后者触发 `actuallyMakeStructFields`，从结构类型定义展开出 `artist.name` 与 `artist.country` 两个子字段并缓存进 `structFields`。第二次访问走 `doneStructFields` 短路，不再展开。
5. **派生与运行**：`DocumentModelBuilder` 把这份声明转成 `DocumentTypeRepo` 里注册的 `NewDocumentType` 与喂数据端登记过的 `DocumentType`。注册动作会把继承字段复制进内容结构体，运行期对象里 `title` 只剩名字、ID 与 string 类型，`indices`、`attributes`、`indexingScript` 都不在其中——它们已经变成倒排与属性配置。
6. **运行时取字段**：喂数据代码用 `DocumentType.getField("title")` 或 `getField(id)` 拿到字段再赋值；若此时字段没进 `contentStructType`，检查当场失败，不会等到文档落盘。

这条链里最容易被忽略的是第 4 步与第 5 步的顺序：结构展开发生在声明期访问时，展开结果会进入派生；一旦派生完成，运行期只认扁平的字段清单，不再认识「结构字段」这个概念。

把这条链压缩成一句：**类型先按名取出、字段再按表校验、结构路径在声明期就已经展开完毕**。任何一步的顺序调换，都会把本该在部署期暴露的错配推迟到喂数据甚至查询期，而这正是这一页反复对照声明期与运行期的原因。

## 关键取舍

**声明期可变、运行期冻结。** `SDDocumentType` 允许反复 `addField`、`inherit`、`addType`、`setStruct`；`DocumentType` 一旦 `isRegistered()` 就拒绝加字段、加继承、删字段。把可变性留在发布前、把冻结放在注册时，换来了「运行期字段表稳定」，代价是任何字段变更都必须重新发布应用包，不能在线改。

**字段本体与注解分家。** 运行期的 `Field` 只带名字、ID、类型，索引与属性开关留在声明期的 `SDField` 上，由派生阶段消费成单独的配置。这让运行期文档序列化不携带任何配置语义，代价是「看运行期类型猜不出这个字段怎么被索引」——排障必须回到 `.sd` 或派生配置。

**继承字段复制而非代理。** `DocumentType.register()` 把父字段物理复制进 `contentStructType`，`getField` 的递归分支只在未注册时生效。这让注册后的查字段只有一次结构体查表，代价是父类型字段表变化时必须重新注册子类型，否则快照不更新。

**递归展开设深度上限。** `actuallyMakeStructFields` 用 10 层封顶，宁可停下也不冒险无限递归。代价是超过十层的嵌套结构无法完整展开，好处是解析恶意深嵌套声明不会把线程栈打穿。

## 边界与常见误解

**误解一：以为 `ownedTypes` 装的是多个文档类型。** 它装的是本类型名下声明的 struct 类型，键是 `NewDocumentType.Name`。并列的文档类型住在 `Application.schemas` 或 `DocumentTypeManager` 里，不在 `SDDocumentType` 里。

**误解二：以为 `addField` 只查本类型重名。** 它先跑 `verifyInheritance`，跨所有父类型比同名字段的数据类型；类型不同直接抛错。同类型重名反而是允许的——父字段会被子字段覆盖，`fieldSet()` 里只保留一份。

**误解三：以为运行期 `DocumentType` 里能看到 `indexingScript` 或 `attributes`。** 看不到。那两样是 `SDField` 的声明期字段，派生阶段消费后不会挂到运行期 `Field` 上。

**误解四：以为带点的字段名在 `docType` 里是一行。** 不是。`getField("artist.name")` 在第一段切分后由 `SDField.getStructField` 从 `structFields` 里取；`structFields` 是惰性展开并缓存的，展开前字段表里没有这个路径。

**误解五：以为 `clone()` 会复制整棵继承树。** 源码注释自己标了 `TODO this isn't complete`。`clone()` 只克隆 `docType`、`putAll` 继承表、共享 `structType`，`ownedTypes`、`annotationTypes` 等附表走 `Object.clone` 的浅拷贝语义。

**误解六：以为 `getField` 递归查父类型是常态。** `DocumentType.getField` 的递归分支带 `!isRegistered()` 条件。注册之后父字段已经被复制进内容结构体，递归不再发生，所以「注册前后同一行代码的查找次数不同」。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `config-model/src/main/java/com/yahoo/schema/document/SDDocumentType.java` | `SDDocumentType` | 声明期文档类型，持有 docType 与四张附表 |
| `config-model/src/main/java/com/yahoo/schema/document/SDDocumentType.java` | `inherit` | 根类型继承、自继承拒绝与去重 |
| `config-model/src/main/java/com/yahoo/schema/document/SDDocumentType.java` | `addField` | 继承一致性检查、大小写查重后写入 docType |
| `config-model/src/main/java/com/yahoo/schema/document/SDDocumentType.java` | `getField` | 点号路径下钻与父类型递归回退 |
| `config-model/src/main/java/com/yahoo/schema/document/SDDocumentType.java` | `fieldSet` | 父字段铺底、本类型覆盖的有序快照 |
| `config-model/src/main/java/com/yahoo/schema/document/SDField.java` | `actuallyMakeStructFields` | 结构字段惰性展开，深度上限十层 |
| `config-model/src/main/java/com/yahoo/schema/document/SDField.java` | `getStructField` | 结构子字段的点号路径递归查找 |
| `config-model/src/main/java/com/yahoo/schema/processing/StructFieldIndexing.java` | `StructFieldIndexing` | 为结构字段生成 for_each_field 索引脚本 |
| `document/src/main/java/com/yahoo/document/DocumentType.java` | `DocumentType` | 运行期类型，持有 contentStructType 与 inherits |
| `document/src/main/java/com/yahoo/document/DocumentType.java` | `register` | 注册时把继承字段实体化进内容结构体 |

## 参考

- [Vespa 官方文档：schema 与 document](https://docs.vespa.ai/en/schemas.html)：`.sd` 里 `document` 块、字段与结构声明的写法与语义。
- [Vespa 源码仓库：config-model](https://github.com/vespa-engine/vespa/tree/master/config-model)：`SDDocumentType` / `SDField` / `StructFieldIndexing` 的原始实现。
- [Vespa 文档：文档类型与字段](https://docs.vespa.ai/en/documents.html)：声明期类型如何变成喂数据端按名取用的文档类型。

## 与主核 / AI 的关系

主核的 catalog 也把「表定义」和「运行期元组」分开，但把字段名、类型、约束留在同一个 catalog 对象里供执行器直接读。Vespa 的拆法更彻底：声明期 `SDDocumentType` 带着一整套注解，运行期 `DocumentType` 只留名字与类型，派生配置是两者之间唯一的桥。三条工程启示：

1. **编辑态与发布态应是两个类型。** 允许在声明期随便加字段、在注册后一律冻结，比在一个对象上用布尔开关控制可变性更难写错。
2. **注解一旦被消费就不要跟着数据走。** 索引与属性开关留在派生配置里，文档序列化只带值，能让存储格式与查询配置各自独立演进。
3. **结构字段的展开要在声明期完成并缓存。** 惰性展开加深度上限既避免了循环类型把解析器打穿，也让「查询用子字段名」成为可解释的规则而不是口头约定。
