---
project: vespa
feature: document-type
title: DocumentType：运行期文档类型与字段表
page_type: feature
schema_version: 2
refs:
  - path: document/src/main/java/com/yahoo/document/DocumentTypeManager.java
    symbols: [DocumentTypeManager, documentTypes, dataTypes, register, registerSingleType, getDocumentType, hasDocumentType, registerDocumentType]
  - path: document/src/main/java/com/yahoo/document/DocumentType.java
    symbols: [DocumentType, contentStructType, inherits, fieldSets, addField, inherit, register, getField, hasField, fieldSet, fieldSetAll, fieldIteratorThisTypeOnly, isRegistered, isA]
  - path: document/src/main/java/com/yahoo/document/StructDataType.java
    symbols: [StructDataType, getField, addField, getFields, getFieldsThisTypeOnly]
  - path: document/src/main/java/com/yahoo/document/Document.java
    symbols: [Document, setNewType, internalSetId, getField, setFieldValue]
  - path: config-model/src/main/java/com/yahoo/documentmodel/DocumentTypeRepo.java
    symbols: [DocumentTypeRepo, typeById, typeByName, add, getDocumentType]
---

# DocumentType：运行期文档类型与字段表

## 先讲个场景

你写了一段喂数据的 Java 代码：先从 `DocumentTypeManager` 按名字取类型，再给 `title`、`year` 两个字段赋值，最后包成 `Document` 发出去。跑起来报了两种错。第一种是构造 `Document` 时抛「Trying to set a document id ... that doesn't match the document type」——你给 ID 里写的类型名和实际 `DocumentType` 的名字对不上。第二种更隐蔽：你在代码里直接 `docType.getField("album")`，返回 `null`，你以为字段不存在会在赋值时报错，结果是 `null` 一路传到 `StructDataType.setFieldValue` 才炸，错误信息里根本没有字段名。

还有一件让你困惑的事：同一段取值代码，在本地手动 `new DocumentType("music")` 再 `addField` 的对象上能跑，在从配置加载进来的类型对象上也能跑，但你试着给后者 `addField("newField", ...)` 时直接抛「You cannot add fields to a document type that is already registered」。前者能加，后者不能加——差别只在「注册过没有」。

三种现象都指向运行期文档类型 `DocumentType`：它是一份**注册后冻结的字段表**，按名字与按序号两条查找路径共存，字段本体存在内容结构体 `contentStructType` 里，实例化文档时靠它创建字段值容器。这一页讲这张表怎么被注册、怎么被查、怎么被用来装配文档。

## 一句话职责

`DocumentType` 是运行期的文档类型：它用 `StructDataType contentStructType` 装字段本体、用 `inherits` 表达继承、用 `fieldSets` 装字段集合；构造后经 `DocumentTypeManager.registerSingleType` 注册，注册时把继承字段实体化进内容结构体并置 `isRegistered()`，此后字段表冻结；喂数据代码按名字或 ID 从表里取字段，再用 `Document` 构造字段值容器赋值。

## 机制是什么

### 注册前是编辑态，注册后是冻结态

`DocumentType` 有三个 `addField` / `removeField` / `inherit` 入口，开头都有一行 `if (isRegistered()) throw new IllegalStateException(...)`。这说明类型对象有两个生命周期阶段：**注册前可以增删字段、挂继承；注册后一律拒绝**。注册动作由 `DocumentTypeManager.registerSingleType` 完成，它把类型写进 `dataTypes`（按 ID）与 `documentTypes`（按 `DataTypeName`），最后 `type.setRegistered()`。

为什么要冻结？因为类型注册后，喂数据端、序列化端与查询端会同时按它解释字节流。此时再加字段等于改了字段序号与结构布局，旧数据就再也读不出来了。冻结不是限制灵活性，而是保护序列化格式稳定。

### 字段本体在内容结构体里，不在 DocumentType 自己身上

`DocumentType` 没有 `Map<String, Field> fields`。字段住在 `contentStructType`（一个 `StructDataType`，构造时名字是 `<文档名>.header`）里。`getField(String)` 委托 `contentStructType.getField(name)`，`getField(int)` 委托 `contentStructType.getField(id)`，`getFieldCount()` 也是直接转发。内容结构体自己再按名字或 ID 在一个字段集合里查，查不到且自己有 `superType` 时才递归问父结构体。

把字段存进结构体而不是扁平表，好处是序列化与字段值容器可以共用同一份结构定义：`Document.setNewType` 直接 `content = type.contentStruct().createFieldValue()`，一个文档实例的字段值容器就是结构体定义的实例。

### 两条取字段路径：按名 vs 按序号

`DocumentType` 同时暴露 `getField(String)` 与 `getField(int)`。前者查名字，后者查数字 ID。两者都先查 `contentStructType`，未注册时才沿 `inherits` 递归；一旦注册，继承字段已被复制进内容结构体，递归分支不再走。

两条路径的关键差别在**稳定性**：字段名可以改，但序列化后的字段 ID 必须与旧版本一致才能读回历史数据。按名查适合喂数据的 Java 代码，按序号查适合反序列化与紧凑存储。继承时字段 ID 由 `Field` 自己带着，父字段被复制进子类型时 ID 不变，所以两条路径在继承后仍指向同一字段——这正是图规划里「字段序号在类型继承时会不会错位」要回答的问题。

### 注册 = 把继承字段实体化

`DocumentType.register()` 是整条链里最有信息量的一段：先克隆 `contentStructType`，清空字段，把 `getAllUniqueFields()` 的结果重新加进去，再 `assign` 回原对象；随后注册内容结构体，最后让管理器登记本类型。`getAllUniqueFields()` 按字段名去重，遍历 `getFields()`——后者先递归收集所有 `inherits` 的字段，再追加本结构体的字段，所以**父字段排在前面、子字段同名时覆盖值但不改位置**。

结果是一张扁平、稳定、有序的字段表：注册后 `getField(String)` 不再递归，`fieldIteratorThisTypeOnly()` 直接遍历这张表，顺序就是「父字段在前、本类型字段在后」。

<figure class="wiki-viz" data-viz="vespa-document-type-repo" data-kind="collection-state" data-title="DocumentTypeManager 里类型名到 DocumentType 的映射与注册覆盖规则"></figure>

## 数据结构长什么样

### 管理器同时维护两张映射

`DocumentTypeManager` 有 `Map<Integer, DataType> dataTypes`（按类型 ID）与 `Map<DataTypeName, DocumentType> documentTypes`（按类型名），还有注解注册表与 `ignoreUndefinedFields` 开关。构造时先把根类型 `DataType.DOCUMENT` 放进去，再反射遍历 `DataType` 的所有 `static final` 字段逐个 `register`，最后注册内置注解类型。

`registerSingleType` 的细节：张量类型直接跳过（内置动态类型，按需创建）；ID 冲突时若新旧类型相等就放过，否则抛「already uses id」；文档类型若 `inherits` 为空，自动继承根 `document` 类型；然后写进两张映射并 `setRegistered()`。所以「按名查」与「按 ID 查」是同一份对象的两个入口，不是两份拷贝。

### DocumentType 的字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `contentStructType` | `StructDataType` | 字段本体，构造时创建 `<name>.header` |
| `inherits` | `List<DocumentType>` | 显式继承链 |
| `fieldSets` | `Map<String, Set<Field>>` | 字段集合，`fieldSet()` 取 `[document]` |
| `importedFieldNames` | `Set<String>` | 导入字段名 |
| `declaredStructTypes` | `Map<String, StructDataType>` | 本类型声明的结构类型 |

有两个值得注意的默认值：不显式继承任何类型时，`registerSingleType` 会自动让它继承 `document` 根类型；`addFieldSets` 若没提供 `[document]` 集合，会补上 `getAllUniqueFields()` 作为默认集合。

### 类型注册表 vs 配置期注册表

`DocumentTypeManager` 是**运行期**注册表（喂数据端按名取类型）；`config-model` 里的 `DocumentTypeRepo` 是**配置期**注册表（建模阶段按名/按 ID 索引 `NewDocumentType`）。后者只有 41 行：`typeByName` 与 `typeById` 两张 `LinkedHashMap`，`add` 时同名或同 ID 都抛「already registered」，查询时按名或按 ID 取。两者职责同名但分属不同模块，别混用——这一页讲的是前者，后者只在派生链里出现。

### 文档实例怎样用字段表

`Document` 构造时 `super(docType)` 设类型，再 `setNewType(docType)` 用 `type.contentStruct().createFieldValue()` 造出字段值容器 `content`，最后 `internalSetId` 校验 ID 里的类型名与 `docType.getName()` 一致。`internalSetId` 只在 ID 带类型名且类型名不等时抛错；ID 不带类型名时放过。

赋值走 `content.setFieldValue(field, value)`，`getField(String)` 先查 `content.getField(fieldName)`，查不到且继承链上有父类型就递归问父类型。注意 `Document.getField` 返回的是 `Field` 定义，不是字段值——拿它去 `setFieldValue` 还需要值对象。真正读值要走值容器自己的取值接口，这一点在写喂数据代码时很容易混：一边是类型层的静态定义，另一边是实例层的动态值，两者通过同一个 `Field` 对象关联，但不是同一个东西。

还有一处容易忽略：`DocumentType.getField(String)` 与 `Document.getField(String)` 是两个不同类上的同名方法。前者从类型定义里取 `Field`，后者先从实例的 `content` 结构里取定义、再沿文档的父类型找。对一篇刚构造好、字段还没赋值的文档，前者能取到定义、后者也返回定义（值是空的），但两者服务的调用场景不同——前者用于构造与序列化，后者用于按实例解释已有内容。把这两个方法当成同一个会在排障时走错方向。

<figure class="wiki-viz" data-viz="vespa-document-type-feed-sequence" data-kind="sequence-diagram" data-title="喂入端按名取类型、逐字段赋值造文档的时序"></figure>

## 怎么实现的

### 第一步：按名取类型，取不到就当场失败

喂数据代码的第一句通常是 `DocumentTypeManager.getDocumentType(String name)`，内部 `documentTypes.get(new DataTypeName(name))`。没注册过这个名字就返回 `null`。`hasDocumentType` 只是 `getDocumentType(name) != null` 的便捷封装。这一步失败意味着后面整条构造链都起不来——没有类型就没有字段表，没有字段表就无法校验字段名。

`DocumentTypeManager` 的 `registerDocumentType` 是显式注册入口，内部调 `register(docType)`，后者再调 `docType.register(this)`（调用类型自己的 `register` 方法，触发继承字段实体化），最后 `registerSingleType` 写映射。配置加载路径则走 `DocumentTypeManagerConfigurer.configureNewManager`，从 `DocumentmanagerConfig` 批量注册。

### 第二步：构造 Document 时校验 ID 的类型名

`Document(DocumentType docType, DocumentId id)` 先 `setNewType(docType)` 造出内容容器，再 `internalSetId(id, docType)`。`internalSetId` 的判据是：`id != null && id.hasDocType() && docType != null && !id.getDocType().equals(docType.getName())`。四个条件缺一不可——ID 没带类型名时不校验，docType 为 null 时不校验（反序列化路径会先 `super(null)`，那时还没类型）。这条校验发生在构造期，不是落盘期，所以错误能立刻定位到「ID 与类型不匹配」。

### 第三步：按名字取字段，命中内容结构体

`DocumentType.getField(String name)` 只有几行：`contentStructType.getField(name)`；若 `null` 且 `!isRegistered()`，遍历 `inherits` 递归；否则返回。`StructDataType.getField(String)` 先 `super.getField(fieldName)`（在自身字段集合里查），`null` 且 `superType != null` 时再问父结构体。`hasField` 是 `getField(name) != null`。

这里有一处容易误读：**未注册时的递归与注册后的扁平表是两条不同的查找路径**。本地构造的临时类型对象走前者，从配置加载的已注册类型走后者。两条路径最终结果一致，但中间次数不同：前者可能递归多层，后者一次结构体查表就够。

### 第四步：按序号取字段，走内容结构体的 ID 索引

`DocumentType.getField(int id)` 与按名版同构：`contentStructType.getField(id)`，未注册时沿 `inherits` 递归。`StructDataType.getField(int)` 同样先查自己再查 `superType`。字段 ID 在 `Field` 对象里由 `setId` 写入；`SDField.setId` 会置 `idOverride`，之后改数据类型不会重算 ID，这正是序列化兼容的保证。

继承时 ID 会不会错位？不会。因为 `DocumentType.register()` 把父字段对象**原样**复制进子类型的内容结构体，ID 跟着字段对象走，不重新编号。去重按字段名，同名字段保留子类型版本（因为 `getAllUniqueFields()` 遍历 `getFields()` 时父在前、子在后，`LinkedHashMap.put` 后者覆盖前者），但顺序位置仍留在父字段那一格。

### 第五步：字段集合与继承判定

`fieldSet()` 返回 `fieldSets.get(DOCUMENT)`（常量 `"[document]"`），`fieldSetAll()` 取 `[all]` 集合（额外含隐藏合成字段），`fieldSet(String name)` 按名取。集合由 `addFieldSets(Map<String, Collection<String>>)` 填充：遍历每个父类型的同名集合、再按 `getAllUniqueFields()` 的顺序筛出本类型的字段；没有 `[document]` 集合时补默认值。

`isA(String docTypeName)` 判断当前类型是否等于或继承某个名字：`getName().equalsIgnoreCase(name)` 为真直接返回，否则递归问每个父类型。`inherits(DocumentType)` 类似但按对象相等判定。这两个方法是运行期做「这个文档是不是某种类型」判定的入口，与字段查找无关，但共用同一条继承链。

### 第六步：赋值时字段值容器按类型校验

`Document.setFieldValue` 最终调用 `content.setFieldValue(field, value)`，值容器由 `contentStruct().createFieldValue()` 创建，里面每个字段槽位按 `Field.dataType` 约束。传入与字段类型不兼容的值时，校验发生在赋值这一刻，不是序列化时。`Document.getField(fieldName)` 返回 `Field` 定义；若字段不在类型表里，这一步返回 `null`，后续 `setFieldValue(null, ...)` 才报错——这就是场景里「字段名不在表里当场报错」的确切含义：错在赋值路径上暴露，但不是 `getField` 主动抛。

<figure class="wiki-viz" data-viz="vespa-document-type-field-lookup" data-kind="matrix-grid" data-title="按名查与按序号查两条取字段路径的对照矩阵"></figure>

## 一次操作里数据怎么变

一次完整的喂数据操作，只看类型表和文档实例的状态：

1. **启动加载**：`DocumentTypeManagerConfigurer` 从配置批量注册类型。`music` 类型经 `register()` 把继承的 `document` 根字段复制进 `contentStructType`，`registerSingleType` 把它写进 `documentTypes`（键 `music`）与 `dataTypes`（键类型 ID），`setRegistered()` 置位。此后 `addField` / `removeField` / `inherit` 全部冻结。
2. **按名取类型**：喂数据代码调 `getDocumentType("music")`，一次 `LinkedHashMap.get` 拿到类型对象；传错名字返回 `null`，没有「模糊匹配」兜底。
3. **构造文档**：`new Document(musicType, new DocumentId("id:music:1"))`。`setNewType` 用 `contentStruct().createFieldValue()` 造出字段值容器；`internalSetId` 检查 ID 里的 `music` 与类型名一致，通过。
4. **逐字段赋值**：`getField("title")` → `contentStructType.getField("title")` 返回 `Field`；`content.setFieldValue(field, new StringFieldValue("..."))` 写入对应槽位。若查 `"album"` 返回 `null`，`setFieldValue` 在值容器层报错，错误信息里没有字段名——排障要靠调用栈。也不要把这里的 `DocumentType.getField` 与实例上的 `Document.getField` 混为一谈：前者只从类型定义取字段，后者先查实例的内容结构再沿文档父类型找，两者返回的是 `Field` 定义而不是字段值。

5. **按序号读回**：反序列化路径按字段 ID 调 `getField(int)`，从同一张扁平表里定位字段；因为注册时父字段 ID 原样复制、子类型不重编号，新旧数据的字段序号对齐。`getField(int)` 与 `getField(String)` 在注册后指向同一张表，差别只在查找键是整数还是字符串——这种「两条入口、一份真相」的设计让喂数据端与反序列化端不必约定额外的映射表。
6. **发出**：文档带着类型引用与字段值容器进入协议层，查询端按同一名字取类型解释字段。至此，类型名这条线从注册表一路贯穿到协议层，中途没有第二次类型名解析。

把这六步压缩成三个不变式，排障时按段定位会快很多：**类型查得到**（注册表有名字）→ **字段查得到**（字段表里有名字或 ID）→ **值写得进**（值容器按类型约束接收）。第 2 步失败是类型名错，第 4 步失败是字段名错，第 5 步失败是值类型错；三者报错的位置与文案都不同，混在一起看就容易误判成「同一个字段不存在」。

## 关键取舍

**按名查与按序号查并存。** 名字适合人写代码，序号适合紧凑序列化与跨版本稳定。两条路径共用同一张内容结构体表，代价是字段名改名必须同步所有 Java 调用方，而字段 ID 一旦发布就不能再改。

**注册时复制继承字段，而不是保留代理。** 未注册时 `getField` 递归查父类型，注册后父字段被物理复制进内容结构体。这让运行期查字段只有一次哈希/数组查找，代价是父类型字段表变化后必须重新注册子类型，否则子类型快照不更新。

**按内容结构体建文档值容器。** `Document.setNewType` 直接 `type.contentStruct().createFieldValue()`，字段表与值容器共用一份结构定义，避免两处维护字段列表。代价是「取字段定义」和「取字段值」是两个不同 API（`getField` vs `getFieldValue`），新手容易混。

**ID 与类型名一致性在构造期校验。** `internalSetId` 只在 ID 显式带类型名且不等时抛错，晚一步就会把错配写进序列化字节流，排障难度陡增。代价是构造期多一次字符串比较。

## 边界与常见误解

**误解一：以为 `DocumentType` 自己有个 `Map<String, Field>`。** 没有。字段本体在 `contentStructType`（`StructDataType`）里，`DocumentType` 只是委托它查字段。

**误解二：以为 `getField(String)` 永远递归查继承链。** 只有 `!isRegistered()` 时才递归。注册后继承字段已被复制进内容结构体，递归分支不执行。本地临时构造与配置加载的类型对象走的是不同路径。

**误解三：以为继承会让字段 ID 重排。** 不会。`register()` 把父字段对象原样复制进子类型，`Field.id` 跟着对象走；`getAllUniqueFields()` 按名字去重、父在前子在后，同名字段保留子版本但位置不变。

**误解四：以为 `DocumentTypeManager` 与 `DocumentTypeRepo` 是同一张注册表。** 不是。前者在 `document` 模块，是运行期喂数据端按名取类型的表；后者在 `config-model`，是配置期索引 `NewDocumentType` 的表，只有 41 行。两者同名不同模块。

**误解五：以为 `fieldSet()` 和 `fieldIteratorThisTypeOnly()` 返回同一批字段。** 前者取 `[document]` 字段集合（可能含继承字段），后者只遍历本类型内容结构体里的字段。注册后两者内容接近，但语义不同。

**误解六：以为 `removeField` 能删掉继承来的字段。** 它先查 `contentStructType.removeField(name)`，没找到才沿 `inherits` 递归；但类型已注册时第一行就抛异常。想删继承字段只能重新建模并重新注册。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `document/src/main/java/com/yahoo/document/DocumentTypeManager.java` | `DocumentTypeManager` | 运行期注册表，按名/按 ID 两路查类型 |
| `document/src/main/java/com/yahoo/document/DocumentTypeManager.java` | `registerSingleType` | 写两张映射、补根继承、置 registered |
| `document/src/main/java/com/yahoo/document/DocumentType.java` | `DocumentType` | 运行期类型，持有内容结构体与继承链 |
| `document/src/main/java/com/yahoo/document/DocumentType.java` | `register` | 注册时把继承字段实体化进内容结构体 |
| `document/src/main/java/com/yahoo/document/DocumentType.java` | `getField` | 按名/按 ID 两条查找路径 |
| `document/src/main/java/com/yahoo/document/DocumentType.java` | `fieldSet` | 字段集合按名取值 |
| `document/src/main/java/com/yahoo/document/StructDataType.java` | `StructDataType` | 字段本体所在的内容结构体 |
| `document/src/main/java/com/yahoo/document/Document.java` | `Document` | 用类型造文档实例、校验 ID 类型名 |
| `config-model/src/main/java/com/yahoo/documentmodel/DocumentTypeRepo.java` | `DocumentTypeRepo` | 配置期的同名异模块注册表 |

## 参考

- [Vespa 官方文档：文档与文档类型](https://docs.vespa.ai/en/documents.html)：喂数据端如何用文档类型构造文档、字段如何赋值。
- [Vespa 源码仓库：document 模块](https://github.com/vespa-engine/vespa/tree/master/document)：`DocumentType` / `DocumentTypeManager` / `Document` 的原始实现。
- [Vespa 官方文档：schema 与 document 块](https://docs.vespa.ai/en/schemas.html)：声明期类型如何变成运行期按名可取的类型。

## 与主核 / AI 的关系

主核的 catalog 把表定义常驻内存供执行器直接读，Vespa 把「字段定义」与「字段值容器」分到 `DocumentType` 与 `Document` 两侧，并用「注册后冻结」把序列化格式钉死。三条工程启示：

1. **注册表要区分编辑态与发布态。** 注册前允许增删字段，注册后一律冻结——比在运行时靠布尔开关控制可变性更难写错，也保护了跨版本的字节兼容。
2. **按名与按序号两条路径要共用同一份字段表。** 人写代码用名字、机器存数据用序号，两者指向同一字段对象才不会在继承时错位。
3. **校验要放在能定位错误的那一层。** ID 与类型名不一致在构造期抛，字段名不存在的错在赋值路径上暴露——虽然两者都不是最理想的「字段名精确报错」，但都比等到落盘或查询期再炸要好得多。
