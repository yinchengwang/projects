---
project: vespa
feature: document-assembly
title: Document：文档实例的字段值装配
page_type: feature
schema_version: 2
refs:
  - path: document/src/main/java/com/yahoo/document/Document.java
    symbols: [Document, setNewType, internalSetId, SERIALIZED_VERSION, doSetFieldValue, getFieldValue, serialize]
  - path: document/src/main/java/com/yahoo/document/datatypes/StructuredFieldValue.java
    symbols: [StructuredFieldValue, setFieldValue, getFieldValue, doSetFieldValue, removeFieldValue, getField]
  - path: document/src/main/java/com/yahoo/document/datatypes/Struct.java
    symbols: [Struct, getInOrder, invalidateOrder, doSetFieldValue, getFieldValue, getField, FieldSet]
  - path: document/src/main/java/com/yahoo/document/datatypes/FieldValue.java
    symbols: [FieldValue, checkAssign, assign, getDataType]
  - path: document/src/main/java/com/yahoo/document/serialization/VespaDocumentSerializer6.java
    symbols: [VespaDocumentSerializer6, write]
  - path: document/src/main/java/com/yahoo/document/serialization/VespaDocumentDeserializer6.java
    symbols: [VespaDocumentDeserializer6, read]
---

# Document：文档实例的字段值装配

## 先讲个场景

你在写一段喂数据的 Java 代码：从 `DocumentTypeManager` 按名字取到 `music` 类型，构造 `new Document(musicType, "id:music:1")`，然后给 `title`、`year`、`embedding` 三个字段逐个赋值，最后把文档交给协议层发出去。跑起来遇到三种现象。

第一种：你把 ID 写成 `"id:movie:1"`，构造期立刻抛「Trying to set a document id (type movie) that doesn't match the document type (music)」——类型名这条线在构造那一刻就对账了。第二种：你给 `album` 赋值，先 `docType.getField("album")` 拿到 `null`，你以为下一步会报「字段不存在」，结果是 `null` 一路传到内部才炸，错误信息里连字段名都没有。第三种最有意思：你给整数字段 `year` 传了一个字符串 `"2020"`，它居然写进去了，取值时变成整数 2020；但你给同一个字段传一个字符串数组，当场抛「Class ... not applicable」，文档一个字段都没落成。

三种现象都落在同一个对象上：`Document`。它把一个已注册的类型、一个文档 ID、一个按字段 ID 索引的值容器绑在一起，装配在构造期和赋值期就完成全部校验。这一页讲字段值怎么装进文档、按什么顺序摆放、错配在哪一层被拦下，以及序列化字节流里字段为什么能不做逐名查找。

## 一句话职责

`Document` 在构造时用 `type.contentStruct().createFieldValue()` 造出 `Struct content`，把文档 ID、`DocumentType` 引用和这个结构体绑在一起；每个字段值经 `StructuredFieldValue.setFieldValue` 落到 `Struct` 按 `field.getId()` 索引的 `Hashlet` 里，类型不兼容时当场用 `DataType.createFieldValue()` + `assign` 归一化或抛错；最终由 `DocumentSerializer` 以 `SERIALIZED_VERSION` 写出，反序列化端按同一字段 ID 读回。

## 机制是什么

### 文档 = 类型引用 + ID + 一个结构体值容器

`Document` 自身只有三个实例字段：`docId`（`DocumentId`）、`content`（`Struct`）、`lastModified`（`Long`，瞬时字段不参与序列化）。它没有一张自己的字段表——字段定义住在 `DocumentType.contentStruct()` 里，字段值住在 `content` 这个 `Struct` 里。造文档时 `setNewType` 直接把内容结构体实例化成值容器：`content = type.contentStruct().createFieldValue()`。这一行把「类型定义」和「值容器」用同一份结构定义关联起来，所以字段的 ID、名字、数据类型三件套在两端完全一致，不需要额外维护一份映射。

### 字段值按字段 ID 分段摆放，不按名字查找

`Struct` 内部用 `Hashlet<Integer, FieldValue> values` 存值，键是 `field.getId()`（整数），不是字段名。取值 `getFieldValue(field)` 就是 `values.get(field.getId())`，一次整数哈希。遍历时 `getInOrder()` 把所有键排序成 `int[] order` 并缓存，字段值因此按字段 ID 升序排列——这就是「字段值跟在字段表对应位置、缺失字段留空位」的物理含义：序列化按字段 ID 顺序写，某个字段没赋值就在它在字段表里的那个位置留空，读取端按 ID 定位，不会因为中间缺了字段而错位。字段名只在人写代码的入口用，机器路径一律走整数 ID。

### 装配期就校验，不等落盘

赋值有两道关口。`StructuredFieldValue.setFieldValue` 先看值类型是否与字段声明兼容，不兼容就造一个目标类型的空值再 `assign` 转换；`Struct.doSetFieldValue` 再按字段 ID 复核三件事：字段指针非空、该 ID 在结构类型里真实存在、值与字段类型 `isValueCompatible`。任何一条不满足当场抛 `IllegalArgumentException`，文档停在出错的那个字段，不会产生「装了一半」的文档。校验发生在赋值这一刻，而不是序列化时——这正是错误能带出字段名的原因。

### 类型不匹配有「归一化」与「拒绝」两种结局

不是所有错配都拒绝。`FieldValue.assign(Object)` 是每种值类自己实现的转换入口：`IntegerFieldValue.assign` 接受 `Number`、`NumericFieldValue`、`String`（走 `Integer.parseInt`）；`StringFieldValue.assign` 接受 `String`、`StringFieldValue`、`NumericFieldValue`，其余类型抛错。所以字符串写进整数字段会成功（经 `assign` 转成整数），而字符串数组写进整数字段会在 `assign` 里抛。两种结局共用一条路径：`setFieldValue` 发现值类不对，就 `type.createFieldValue()` 造目标值、再让它 `assign` 源值——转换能力由目标值类的 `assign` 决定。

### 序列化格式把字段表钉成字节布局

`Document.serialize` 交给 `DocumentSerializerFactory.createHead` 产出的 `DocumentSerializer`。`VespaDocumentSerializer6.write` 先写 `SERIALIZED_VERSION`（当前 8），再写长度占位、文档 ID、`contents` 位标记（是否有 header）、文档类型，最后写结构化字段。反序列化端 `VespaDocumentDeserializer6` 按同样顺序读回，字段靠 ID 对齐。版本号与字段 ID 一起构成跨版本兼容的契约：字段改名不影响字节布局，字段 ID 一改就读不回历史数据。

<figure class="wiki-viz" data-viz="vespa-document-assembly-layout" data-kind="array-segments" data-title="Struct 内字段值按字段 ID 分段存放的布局：缺失字段留空位"></figure>

## 数据结构长什么样

### Document 的三个实例字段

| 字段 | 类型 | 序列化 | 作用 |
|---|---|---|---|
| `docId` | `DocumentId` | 是 | 文档标识，`internalSetId` 校验其中类型名 |
| `content` | `Struct` | 是 | 字段值容器，由 `contentStruct().createFieldValue()` 造出 |
| `lastModified` | `Long` | 否 | 存储层回填的修改时间，注释明说它「不属于 Document」 |

`SERIALIZED_VERSION` 是静态常量 `8`；`getApproxSize()` 固定返回 `4096`，注释写明它只是「中等文档」的定义，不是实测。`getSerializedSize()` 才是真序列化一遍再读缓冲区位置。

### Struct 的哈希槽位与有序缓存

`Struct` 用 `Hashlet<Integer, FieldValue> values` 存「字段 ID → 值」，`int[] order` 是惰性排序缓存。初始化时 `values = new Hashlet<>()`、`order = null`，构造还把 `version` 设成 `Document.SERIALIZED_VERSION`。取值 `getFieldValue(field)` 就是 `values.get(field.getId())`，一次整数哈希；`getField(fieldName)` 委托 `getDataType().getField(name)`。

`getInOrder()` 在 `order == null` 时把所有键填进 `int[]`、`Arrays.sort(order)` 升序后缓存；任何写入新键或 `removeFieldValue` 都调 `invalidateOrder()` 把缓存置空。`clone()` 先 `super.clone()`，再建一个新 `Hashlet`、`reserve(values.size())`，逐槽 `values.value(i).clone()` 深拷贝；`clear()` 直接换一个新 `Hashlet` 并作废 order。这套结构兼顾两点：按 ID 取值是 O(1)，按 ID 顺序遍历是稳定升序，序列化正好需要后者。

`FieldSetIterator` 用这份升序数组逐个造 `FieldEntry`，每个条目的 `getKey()` 是 `getDataType().getField(id)`、`getValue()` 是 `values.get(id)`。它还实现了 `remove()`，但直接抛「unmodifiable」——想删值必须走 `removeFieldValue`，不能在迭代时改集合。`getFieldCount()` 返回 `values.size()`，数的是已赋值字段，不是字段表总数。`toString()` 也按 `getInOrder()` 的升序拼字段，所以打印与序列化顺序一致。

### FieldValue 的基类契约

`FieldValue` 是抽象类，继承 `Identifiable` 并实现 `Comparable<FieldValue>`。它把四件事声明为抽象：`getDataType()`、`assign(Object)`、`serialize(Field, FieldWriter)`、`deserialize(Field, FieldReader)`，另有 `clear()`、`printXml()`。`checkAssign(Object)` 处理null——传 null 就 `clear()` 并返回 false；`getWrappedValue()` 让简单类型能被直接取成 Java 原生值；静态 `create(FieldReader, DataType)` 先让类型造空值再反序列化。每种具体值类（整数、字符串、张量、结构…）各自实现这套契约，容器层只按基类方法统一处理。

### 便捷重载把原生值包成 FieldValue

`StructuredFieldValue` 提供一组 `final` 重载：`setFieldValue(field, String)` 包成 `StringFieldValue`，`(field, Double/Integer/Long/Byte/Boolean)` 分别包成对应的值类；按字段名的版本 `setFieldValue(String, ...)` 先 `getField(name)`，查不到返回 null 并静默不写。这一组重载是「喂字符串、数字、布尔时不用手工 new 值类」的糖，但也埋了一个坑：字段名写错时 `setFieldValue(String, ...)` 返回 null 而不抛，错只在后续读取时暴露。

### 类型与值类的对应表

`DataType` 的每个内置实例都在构造时绑定了值类与工厂：`INT → IntegerFieldValue`、`FLOAT → FloatFieldValue`、`LONG → LongFieldValue`、`DOUBLE → DoubleFieldValue`、`FLOAT16 → Float16FieldValue`、`BYTE → ByteFieldValue`、`STRING → StringFieldValue`、`BOOL → BoolFieldValue`、`URI → UriFieldValue`、`RAW → Raw`、`PREDICATE → PredicateFieldValue`，张量与集合则按参数动态构造。`DataType.createFieldValue(Object)` 先按值类反射找构造函数（`constructorCache` 缓存 `Pair<值类, 参数类> → Constructor`），找不到就造空值再 `assign`。这张对应表就是 `setFieldValue` 判断「要不要归一化」的依据：`isValueCompatible` 最终落到 `getValueClass().isAssignableFrom(value.getClass())` 或类型自身的兼容规则。注意 `DataType.equals` 只比 `dataTypeId`——整数 0 的 INT 与同 ID 的另一个实例相等，但张量类型靠 `tensorType` 参与判等，所以两条张量字段的维度不同，类型就不等。

<figure class="wiki-viz" data-viz="vespa-document-assembly-machine" data-kind="step-machine" data-title="从空 Struct 到完整文档：逐字段赋值的推进过程"></figure>

## 怎么实现的

### 第一步：构造期造值容器并校验 ID

`Document(DocumentType, DocumentId)` 依次调 `super(docType)`、`setNewType(docType)`、`internalSetId(id, docType)`。`setNewType` 只有一行 `content = type.contentStruct().createFieldValue()`。`internalSetId` 的判据是四个条件的合取：`id != null`、`id.hasDocType()`、`docType != null`、`!id.getDocType().equals(docType.getName())`；只有前三者成立且类型名不等才抛。反序列化构造 `Document(DocumentReader)` 用 `super(null)`，此时还没有类型，所以校验被跳过。

### 第二步：按字段定义取值，不按名字存值

字段定义由 `Document.getField(String)` 提供：先 `content.getField(fieldName)`，即委托 `getDataType().getField(name)`；查不到再沿 `getDataType().getInheritedTypes()` 递归问父类型。`getFieldValue(Field)` 直接 `content.getFieldValue(field)`，落入 `values.get(field.getId())`。名字只在入口解析一次，此后所有读写都以 `Field` 对象及其整数 ID 为准。

### 第三步：setFieldValue 做类型归一化

`StructuredFieldValue.setFieldValue(Field, FieldValue)` 先判 null：null 等价于 `removeFieldValue`。否则取 `field.getDataType()`，若 `type.getValueClass().isAssignableFrom(value.getClass())` 为假，就 `tmp = type.createFieldValue()`、`tmp.assign(value)`、`value = tmp`。这一步把「字符串写进整数字段」这类调用归一化成正确的目标值类；转换失败则由目标值类的 `assign` 抛异常。

### 第四步：Struct 落槽的三道校验

`Struct.doSetFieldValue` 是真正的写入点。`field == null` 抛「Invalid null field pointer」；`getDataType().getField(field.getId()) == null` 抛「No such field in ...」；`!myField.getDataType().isValueCompatible(value)` 抛「Incompatible data types in field '...'. Got ..., expected ...」；还要求 `myField.getId() == field.getId()`，否则抛「Inconsistent field」。四道都过才 `values.put/getIndexOfKey` 写槽，新键写 `put` 并 `invalidateOrder()`，已存在的键 `setValue` 覆盖。

### 第五步：有序遍历与留空

`iterator()` 返回 `FieldSet`，其 `FieldSetIterator` 用 `getInOrder()` 的升序数组逐个造 `FieldEntry`，每个条目用 `getDataType().getField(id)` 取定义、`values.get(id)` 取值。序列化就走这条有序迭代：字段表里有定义但没赋值的 ID 不会出现在 `values` 里，遍历时自然跳过——读取端凭 ID 定位，不会因为跳过而错位。`getFieldCount()` 返回 `values.size()`，数的是已赋值字段，不是字段表总数。

### 第六步：序列化按版本与类型写出

`Document.serialize(OutputStream)` 用 `DocumentSerializerFactory.createHead` 造 `VespaDocumentSerializer6`，`write(this)` 后取缓冲区字节写出。`write` 先 `putShort(SERIALIZED_VERSION)`，记长度位置写 0 占位，序列化 `docId`，算 `contents` 位（有字段就置 `0x2`，`0x1` 表示总有文档类型），序列化文档类型，最后写 `StructuredFieldValue`。反序列化端 `read` 按对称顺序还原，张量字段由 `read(FieldBase, TensorFieldValue)` 读长度再 `assignSerializedTensor`。

### 第七步：错配在什么时刻停住

ID 与类型名不符在第一步构造期停；字段名不存在在 `getField(String)` 返回 null 后暴露；值类型不兼容在第三步 `assign` 或第四步 `isValueCompatible` 停。三者都发生在文档离开喂入端之前，所以协议层拿到的永远是一篇字段值全部合法的文档。这也是「装配中途失败不产生半篇文档」的由来：文档要么完整构造成功，要么在某一行赋值处抛异常，调用方拿不到一个部分填充的对象继续往下走。

<figure class="wiki-viz" data-viz="vespa-document-assembly-reject" data-kind="flow-chart" data-title="字段类型与值类型不匹配的拒绝分叉：归一化成功与当场抛错的两条路径"></figure>

## 一次操作里数据怎么变

一次构造 `music` 文档、赋三个字段、序列化发出，只看类型和值两侧的状态：

| 步 | 动作 | content（Hashlet） | order 缓存 | 结果 |
|---|---|---|---|---|
| 0 | `new Document(musicType, id)` | 空 | null | `content` 由 `contentStruct().createFieldValue()` 造出 |
| 1 | `internalSetId` 校验 | 空 | null | ID 类型名 `music` 与类型一致，放过 |
| 2 | `setFieldValue("title", "Hello")` | `{titleId → StringFieldValue}` | 失效→null | 名字解析成 `Field`，按 ID 落槽 |
| 3 | `setFieldValue("year", "2020")` | 上式 + `{yearId → IntegerFieldValue(2020)}` | null | 字符串经 `IntegerFieldValue.assign` 归一化 |
| 4 | `setFieldValue("embedding", tensor)` | 上式 + `{embId → TensorFieldValue}` | null | 张量值直接写入 |
| 5 | 遍历 / 序列化 | 三槽 | 按 ID 升序重建 | 缺字段留空，按 `SERIALIZED_VERSION` 写出 |

第 3 步值得单独看：`"2020"` 是字符串，但 `year` 字段声明为 INT，`setFieldValue` 发现 `StringFieldValue` 不能赋给整数字段，就造一个 `IntegerFieldValue` 再 `assign("2020")`，`Integer.parseInt` 把它变成 2020。第 4 步的张量值走另一条分支：`TensorFieldValue` 自带类型，写槽前由 `TensorDataType.isValueCompatible` 校验维度与元素类型，不兼容当场拒。

把五步压缩成三个不变式排障会快很多：**类型查得到**（注册表有名字）→ **字段定义查得到**（`contentStruct` 里有该 ID）→ **值写得进**（`isValueCompatible` 为真且 `assign` 成功）。第 2 步失败是 ID 名错，第 3、4 步失败分别是字段名错与值类型错，报错位置与文案都不同。

还有一个细节容易被忽略：`Struct` 的 `version` 字段在构造时取自 `Document.SERIALIZED_VERSION`，反序列化时由 `read(FieldBase, Struct)` 把 reader 的版本号通过 `s.setVersion(version)` 覆盖。也就是说，一篇老版本文档读进来后，它的 `Struct` 带着老版本号，内存里的字段布局仍是按字段 ID 解释的——版本差异主要影响的是 span tree / 注解这类附加结构的读写分支，而不是字段槽位本身。字段槽位靠整数 ID 对齐，这正是跨版本能稳定读回的根基。

从喂入端到协议层，类型名这条线只解析一次：构造 `Document` 时 `internalSetId` 对账一次，此后 ID 与类型引用一起随文档走；字段定义靠 `contentStruct` 的字段 ID 解释；序列化写的是类型名与字段 ID，不再写字段名。查询端拿回文档时按同样的类型名取 `DocumentType`、按字段 ID 还原各槽，中间没有第二次名字解析——这也是「文档实例能不做逐字段名查找」的完整含义。

## 关键取舍

**按字段 ID 存值，不按名字存。** 取值与序列化都走整数键，代价是字段名改名要同步所有 Java 调用方，收益是字节布局与名字解耦——改名不影响历史数据读取。

**值容器与类型定义共用一份 StructDataType。** `setNewType` 直接用 `contentStruct().createFieldValue()`，不需要两份字段清单。代价是「取字段定义」和「取字段值」是两个 API（`getField` / `getFieldValue`），新手容易混。

**错配优先归一化，归一化不了才拒绝。** `setFieldValue` 先尝试 `createFieldValue()` + `assign`，保留了字符串写整数字段这类便利。代价是静默类型转换——`"2020"` 变成 2020 不会有任何提示，非法输入要到 `assign` 抛错才知道。

**装配期校验，序列化期只写不查。** 所有兼容性判断都在 `setFieldValue` / `doSetFieldValue` 完成，`DocumentSerializer` 不重复校验。这让序列化路径很薄，但要求所有写入都必须经过 `setFieldValue`——绕过它直接改 `Struct` 内部会破坏不变式。

## 边界与常见误解

**误解一：以为 `Document` 自己持有一张字段表。** 没有。字段定义住在 `DocumentType.contentStruct()`（`StructDataType`），字段值住在 `Struct content`，`Document` 只持有后者并委托前者查定义。

**误解二：以为 `setFieldValue(String, ...)` 查不到字段会抛错。** 它返回 null 并静默不写。只有走 `setFieldValue(Field, ...)` 且 `Field` 为 null 时，才在 `Struct.doSetFieldValue` 里抛「Invalid null field pointer」。

**误解三：以为值类型不符一定被拒。** 不一定。`StructuredFieldValue.setFieldValue` 会造目标类型的值再 `assign`；字符串能写进整数字段、整数能写进字符串字段。只有目标值类的 `assign` 不支持源类型时才抛。

**误解四：以为 `getFieldCount()` 是字段表的字段总数。** 它是 `values.size()`，即已赋值的槽位数。字段表里定义了但没赋值的字段不计数，序列化遍历时也不会出现。

**误解五：以为 `lastModified` 会被序列化。** 不会。注释明说它是瞬时字段，不随 `Document` 序列化，反序列化后为 null，由存储层回填。

**误解六：以为 `getApproxSize()` 是实测字节数。** 它固定返回 4096，只是「中等文档」的定义常量。要真实大小得调 `getSerializedSize()`，后者真序列化一遍再读缓冲区位置。

**误解七：以为 `Struct` 的迭代顺序是插入顺序。** 不是。它按 `getInOrder()` 排出的字段 ID 升序迭代，与赋值先后无关；`order` 是惰性缓存，写入新键时失效，下次遍历重建。这让序列化顺序稳定，但别指望「先赋的字段先写出」。

**误解八：以为 `setFieldValue` 返回的旧值是被覆盖的新值。** 它返回的是 `getFieldValue(field)`，即写入前的旧值（可能 null）。想写后读新值要再调一次 `getFieldValue`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `document/src/main/java/com/yahoo/document/Document.java` | `Document` | 类型引用 + ID + 值容器的三元组 |
| `document/src/main/java/com/yahoo/document/Document.java` | `setNewType` | 用内容结构体造 `Struct content` |
| `document/src/main/java/com/yahoo/document/Document.java` | `internalSetId` | 构造期校验 ID 类型名 |
| `document/src/main/java/com/yahoo/document/Document.java` | `SERIALIZED_VERSION` | 序列化版本常量 8 |
| `document/src/main/java/com/yahoo/document/datatypes/StructuredFieldValue.java` | `setFieldValue` | 值类型归一化入口 |
| `document/src/main/java/com/yahoo/document/datatypes/Struct.java` | `doSetFieldValue` | 按字段 ID 落槽的四道校验 |
| `document/src/main/java/com/yahoo/document/datatypes/Struct.java` | `getInOrder` | 按字段 ID 升序的有序缓存 |
| `document/src/main/java/com/yahoo/document/datatypes/FieldValue.java` | `assign` | 每种值类自己的类型转换契约 |
| `document/src/main/java/com/yahoo/document/serialization/VespaDocumentSerializer6.java` | `write` | 按版本与类型写字段值 |
| `document/src/main/java/com/yahoo/document/serialization/VespaDocumentDeserializer6.java` | `read` | 按同一字段 ID 读回 |

## 参考

- [Vespa 官方文档：文档](https://docs.vespa.ai/en/documents.html)：文档 ID、字段赋值与序列化模型。
- [Vespa 源码仓库：document 模块](https://github.com/vespa-engine/vespa/tree/master/document)：`Document` / `Struct` / `FieldValue` 的原始实现。
- [Vespa 官方文档：文档 JSON](https://docs.vespa.ai/en/documents.html#json)：喂入端如何把字段值包成文档交给协议层。

## 与主核 / AI 的关系

主核把一行元组的值按列定义摆进槽位，Vespa 把一篇文档的字段值按字段 ID 摆进 `Struct` 的哈希槽，两者都让「定义」与「值」共用一套结构。三条工程启示：

1. **定义与值共用同一份结构描述。** `contentStruct().createFieldValue()` 让字段表直接长成值容器，避免两处维护字段清单。给 agent 设计数据模型时，让 schema 同时承担「造值」的职责，能消掉一整类字段漂移。
2. **机器路径用稳定整数键，人路径用名字。** 字段值按 ID 存、按 ID 序列化，名字只在入口解析一次。内外键分离是跨版本字节兼容的前提。
3. **校验放在能定位错误的那一层。** ID 名不符构造期抛、值类型不符赋值期抛，都比等到落盘或查询期才炸好排障；静默归一化（字符串转整数）则要把转换结果显式回显，避免 agent 误以为写入的是原值。
