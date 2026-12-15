---
project: solr
feature: field-storage-index-switches
title: 字段的存储与索引开关
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/schema/FieldProperties.java
    symbols: [FieldProperties, INDEXED, STORED, DOC_VALUES, MULTIVALUED, UNINVERTIBLE, USE_DOCVALUES_AS_STORED, propertyNames, propertyMap, parseProperties]
  - path: solr/core/src/java/org/apache/solr/schema/SchemaField.java
    symbols: [SchemaField, calcProps, indexed, stored, hasDocValues, useDocValuesAsStored, multiValued, checkSortability, checkFieldCacheSource, getNamedPropertyValues]
  - path: solr/core/src/java/org/apache/solr/schema/FieldType.java
    symbols: [FieldType, setArgs, createFields, checkSchemaField, enableDocValuesByDefault, DOC_VALUES]
  - path: solr/core/src/java/org/apache/solr/schema/StrField.java
    symbols: [StrField, createFields, SortedDocValuesField, SortedSetDocValuesField, getValueSource, getUninversionType]
  - path: solr/core/src/java/org/apache/solr/update/DocumentBuilder.java
    symbols: [DocumentBuilder, addField, createFields]
---

# 字段的存储与索引开关

## 先讲个场景

你给一篇文档定义了三个字段：`title` 要能被搜索又要能原样展示，`body_hash` 只是校验用、不需要查也不展示，`price` 要能排序和分面但原文可以从别处取。Solr 让你在 schema 里逐个字段写 `indexed`、`stored`、`docValues` 三个布尔开关，每个开关都对应一份独立的物理表示——建索引的倒排项、存原文的 stored 字段、按文档号排列的列式 DocValues。`indexed="false"` 省掉倒排项但字段不能再被查询，`stored="false"` 省掉原文但取回时只能靠 DocValues 或别的字段，`docValues="false"` 省掉列式存储但排序与分面要退回反反转。真正容易出错的不是"这三个开关分别是什么"，而是**它们会互相牵连**：把 `indexed` 关掉会连带关掉词向量和 uninvertible，把 `stored` 关掉会连带关掉 binary 与 large。而且默认值还随 schema 版本变化——1.7 之前 DocValues 默认不开启，之后则默认开启。这一页讲清这三份表示、开关如何被计算、以及不同组合下字段到底能做什么，并给出从配置到写入再到查询的完整链路。

<figure class="wiki-viz" data-viz="solr-field-switches-matrix" data-kind="matrix-grid" data-title="stored、indexed、docValues 三种开关组合与可用操作矩阵"></figure>

## 一句话职责

`SchemaField` 用 `FieldProperties` 里的三个属性位记录 `stored`、`indexed`、`docValues`，`calcProps` 从字段类型默认值与用户显式覆盖算出最终属性位，`createFields` 按这些位决定生成几份 `IndexableField`，`checkSortability` / `checkFieldCacheSource` 在查询侧检查字段是否具备相应能力。

## 机制是什么

### 三个开关是属性位，不是三个 boolean 字段

`FieldProperties` 的注释说得很直白："use a bitfield instead of many different boolean variables since many of the variables are independent or semi-independent"。`INDEXED = 0b1`、`STORED = 0b100`、`DOC_VALUES = 0b1000000000000000`，三个开关是同一个 int `properties` 里的不同位。`SchemaField.indexed()` / `stored()` / `hasDocValues()` 的实现都只有一行——`(properties & XXX) != 0`。这个设计让"关一个位连带关一串位"变成一次位运算，也是 `calcProps` 那串依赖规则的物理基础。属性位一共 20 个，对应的名字表 `propertyNames` 与映射表 `propertyMap` 在 `FieldProperties` 静态块里建立，`propertyNameToInt` 用 `1 << i` 把名字转成位。

### 默认值来自字段类型，且随 schema 版本变化

`FieldType.setArgs` 先把 `properties` 设成 `STORED | INDEXED`——这是所有字段类型的共同起点。然后按 schema 版本追加：`schemaVersion < 1.1` 加 `MULTIVALUED`，`> 1.1` 加 `OMIT_TF_POSITIONS`，`>= 1.6` 加 `USE_DOCVALUES_AS_STORED`，`>= 1.7` 且 `enableDocValuesByDefault()` 为真才加 `DOC_VALUES`，`< 1.7` 加 `UNINVERTIBLE`。**所以 docValues 默认是开还是关，取决于 schema 版本和字段类型是否覆写 `enableDocValuesByDefault()`**。之后 `setArgs` 把用户在 fieldType 上写的显式属性（`trueProperties` / `falseProperties`）或上或下地叠加到 `properties`，清掉属性名再调 `init`。

### 字段级覆盖在 calcProps 里算出最终属性

`SchemaField.create(name, ft, props)` 调 `calcProps(name, ft, props)` 得到最终 int。`calcProps` 先解析字段声明里的显式 true/false 位，再从 `ft.properties` 出发，依次处理依赖：显式 `stored=false` 时，若 `STORED | BINARY | LARGE_FIELD` 里还有显式 true 就抛 "conflicting stored field options"，否则把这三位一起清掉；显式 `indexed=false` 时，把 `INDEXED` 加四个词向量位再加 `UNINVERTIBLE` 一起清，若其中有显式 true 抛 "conflicting 'true' field options for non-indexed field"；`UNINVERTIBLE` 与 `DOC_VALUES` 都显式关时，连带清 `SORT_MISSING_FIRST/LAST`。最后 `p &= ~falseProps; p |= trueProps`。**这段是整页最值得逐行读的代码**：开关之间的依赖不是文档约定，而是这里的位运算。

### 三份物理表示各走各的路

`indexed` 决定有没有倒排项：文本字段经分析器切成词项进入倒排索引，供查询命中。`stored` 决定有没有原文：`DocumentBuilder.addField` 把 `createFields` 返回的所有 `IndexableField` 加进 Lucene Document，其中 stored 字段保存原值供取回展示。`docValues` 决定有没有列式存储：`StrField.createFields` 在 `field.hasDocValues()` 时按 `multiValued()` 选 `SortedDocValuesField` 或 `SortedSetDocValuesField`，加到同一个返回列表里。三者彼此独立——一个字段可以只有 DocValues（非 stored 非 indexed），也可以三份全有。

### createFields 是三开关的汇合点

`FieldType.createFields` 的默认实现先调 `createField`，再检查 `field.hasDocValues() && f.fieldType().docValuesType() == null`——若字段声明了 DocValues 但类型没造出来，抛 `UnsupportedOperationException("This field type does not support doc values")`。`StrField` 覆写了 `createFields`，先 `createField` 拿索引字段，再按 DocValues 开关加列式字段，两个字段都进返回列表。`DocumentBuilder.addField` 遍历这个列表逐个 `doc.add(f)`——它不判断开关，开关的判断全在 `createFields` 内部。这就是三份表示从配置到落盘的完整路径。

<figure class="wiki-viz" data-viz="solr-field-switches-calcprops-flow" data-kind="flow-chart" data-title="calcProps 从类型默认与显式覆盖算出最终属性位的分叉"></figure>

## 数据结构长什么样

### 一个 int 装下二十个开关

`FieldProperties` 里 `properties` 是 int，20 个属性位从 `INDEXED` 的最低位一路排到 `UNINVERTIBLE` 的第 20 位。字段级还有 `trueProperties` 与 `falseProperties` 两个 int，记录用户显式写的 true 与 false——`calcProps` 正是靠它们区分"用户明确关掉"与"默认就是关"。`SchemaField` 只是把算好的 int 存进 `final int properties` 字段，之后所有查询都是位测试。

### SchemaField 的构造与校验时机

`SchemaField(name, type, properties, defaultValue)` 构造器把 properties 存下来，设置 `required` 位，然后立刻调 `type.checkSchemaField(this)`。这意味着字段类型的校验发生在 `SchemaField` 对象诞生的瞬间——配置错了在 schema 加载期就抛，不会等到写入或查询。`StrFloatLateInteractionVectorField` 就是在这里检查 `indexed` / `multiValued` / `hasDocValues` 的（见 f12），`DenseVectorField` 也是在这里拒绝 docValues（见 f10）。

### 三个查询能力检查函数

`SchemaField` 提供两个检查函数，把"这个字段能不能做某操作"变成源码可查的判据。`checkSortability()`：多值字段若类型没有多值选择器和默认值就抛 BAD_REQUEST；没有 DocValues 时，必须 `indexed && isUninvertible() && getUninversionType(this) != null` 才允许排序，否则抛 "can not sort on a field w/o docValues..."。`checkFieldCacheSource()` 对函数查询做同样的检查。`StrField.getValueSource` 第一步就调 `field.checkFieldCacheSource()`——**所以一个既无 DocValues 又关了 uninvertible 的字段，连函数取值都会被拒**。

### useDocValuesAsStored 是第四个相关开关

`USE_DOCVALUES_AS_STORED`（schemaVersion >= 1.6 默认开）让 DocValues 可以充当 stored 的替身：字段 `stored="false"` 但 `docValues="true"` 时，取回阶段仍可能从 DocValues 读出值。`useDocValuesAsStored()` 读这个位。它与三个主开关正交，但在"stored 关掉后还能不能展示原文"这个问题上起决定作用——这正是"关掉 stored 不等于值彻底不可见"的源码依据。

### 属性位如何变成 lucene 字段类型

`SchemaField` 同时实现 Lucene 的 `IndexableFieldType`，所以 `indexed()`、`stored()`、`omitNorms()` 这些方法既是 Solr 的配置读数，也是 Lucene 建字段时直接读的接口。`createField` 把 `SchemaField` 传给 Lucene 字段构造器时，Lucene 通过这些方法判断要不要建倒排项、要不要存原文。DocValues 是例外——Lucene 的 `IndexableFieldType.docValuesType()` 由具体字段类（`SortedDocValuesField` 等）自己声明，`FieldType.createFields` 的检查 `f.fieldType().docValuesType() == null` 就是在验证"Solr 的 docValues 开关与 Lucene 字段实际携带的 DocValues 类型是否一致"。这层转换说明三个开关最终都要落到 Lucene 字段对象上才算生效。

### 显式 true 与显式 false 各存一份

`FieldProperties` 里除了最终 `properties`，字段类型还持有 `trueProperties` 与 `falseProperties` 两个 int。它们来自 `FieldType.setArgs` 对用户配置的解析：`parseProperties(initArgs, true, false)` 与 `parseProperties(initArgs, false, false)`。这两个 int 让 `calcProps` 能区分"用户明确写了 stored=false"与"默认就没这个位"——只有前者才触发连带关闭规则。`SchemaField.calcProps` 里所有 `on(falseProps, X)` 判断都依赖这份区分。理解这一点，才能解释为什么用户显式 `indexed="false"` 会连带关 Uninvertible，而仅仅类型默认没有 indexed 时不会。

<figure class="wiki-viz" data-viz="solr-field-switches-state" data-kind="state-diff" data-title="同一字段在两种开关组合下的可用操作对比"></figure>

## 怎么实现的

### 第一步：从字段类型拿到默认属性

`FieldType.setArgs` 设置 `properties = STORED | INDEXED`，再按 schema 版本叠加。一个 1.7 版 schema 里的 `StrField` 默认拥有 `STORED | INDEXED | OMIT_TF_POSITIONS | USE_DOCVALUES_AS_STORED | DOC_VALUES`——注意 `UNINVERTIBLE` 在 1.7 以后默认关，因为 DocValues 已经能承担反反转的职责。字段类型可以覆写 `enableDocValuesByDefault()` 改变这一点：`DenseVectorField` 返回 false，所以向量字段默认没有 DocValues；`StrFloatLateInteractionVectorField` 返回 true，所以后期交互字段默认有。

### 第二步：解析字段级显式覆盖

`SchemaField.create` 把字段声明的 props 交给 `calcProps`。`parseProperties(props, true, true)` 与 `parseProperties(props, false, true)` 分别解析写成 true 与写成 false 的属性名，通过 `propertyMap` 查位。未声明的属性不出现在两个 int 里，因此不会覆盖类型默认值——**这就是"继承默认 + 显式覆盖"的实现方式**。

### 第三步：处理 stored=false 的连带关闭

`calcProps` 里 `if (on(falseProps, STORED))`：先算 `pp = STORED | BINARY | LARGE_FIELD`，若 `on(pp, trueProps)` 为真（用户又显式把 binary 或 large 打开）抛 "conflicting stored field options"，否则 `p &= ~pp`。逻辑是"stored 关了，binary 和 large 就失去意义"——binary 与 large 都是 stored 值的编码属性，没有 stored 字段就无从谈起。这一步把三个位一起清，避免配置出"不存储但标记二进制"的怪状态。

### 第四步：处理 indexed=false 的连带关闭

`if (on(falseProps, INDEXED))` 里的 `pp` 更大：`INDEXED | STORE_TERMVECTORS | STORE_TERMPOSITIONS | STORE_TERMOFFSETS | STORE_TERMPAYLOADS | UNINVERTIBLE`。词向量与词位置都依附倒排项，indexed 关了它们全部无意义；uninvertible 也从倒排反推取值，一并关掉。若这些位里有显式 true，抛 "conflicting 'true' field options for non-indexed field"。第二个 `if (on(falseProps, INDEXED))` 还处理 `OMIT_NORMS | OMIT_TF_POSITIONS | OMIT_POSITIONS`——这些"省略项"在非索引字段上没有意义，若显式写成 false（即"不省略"）也抛冲突。

### 第五步：处理排序标志与最终合并

`if (on(trueProps, SORT_MISSING_FIRST)) p &= ~SORT_MISSING_LAST`（反之亦然）——两个排序标志互斥，用户显式开一个就关另一个。最后 `p &= ~falseProps; p |= trueProps` 完成合并：先清掉所有显式 false 位，再打开所有显式 true 位。这个顺序保证显式覆盖优先于继承值。`calcProps` 返回的 int 被存进 `SchemaField.properties`，此后只读。

### 第六步：写入时生成三份表示

`DocumentBuilder.addField` 调 `field.getType().createFields(field, val)`，遍历返回的 `IndexableField` 列表逐个 `doc.add(f)`。以 `StrField` 为例：`createField` 先按 indexed 造一个索引字段（若不 indexed 返回 null），`hasDocValues()` 为真时再造 `SortedDocValuesField` 或 `SortedSetDocValuesField`，stored 由 `createField` 内部的 `FieldType` 设置——三份表示在同一方法里被决定，一次性返回。`FieldType.createFields` 的默认实现还会检查"声明了 DocValues 却没造出来"的情况并抛异常，防止配置与实现脱节。

### 第七步：查询侧的可用性检查

查询时能力由两个检查函数守门。`checkSortability()` 先看 multiValued，再看 DocValues；`checkFieldCacheSource()` 同理。`StrField.getValueSource` 调 `field.checkFieldCacheSource()` 后才 `new StrFieldSource(field.getName())`。`StrField.getUninversionType` 返回 `Type.SORTED`（单值）或 `Type.SORTED_SET_BINARY`（多值），这是 `checkSortability` 里 `getUninversionType(this) != null` 的依据——**字段类型必须自己声明支持反反转，否则无 DocValues 字段就不能排序或做函数查询**。

### 第八步：取回时 stored 与 DocValues 的优先级

`useDocValuesAsStored` 为 true 时，取回阶段可以用 DocValues 补上 stored 的缺失。字段响应里 `getNamedPropertyValues(true)` 会把 `indexed`、`stored`、`docValues`、`useDocValuesAsStored` 等全部列出——这是运维从 `/schema` 接口核对字段开关的直接入口，也是排查"值取不出来"问题时最先该看的表。

## 一次操作里数据怎么变

跟踪一个 1.7 版 schema 里的 `StrField` 字段，把 `stored="true" indexed="true"` 改成 `stored="false" indexed="false" docValues="true"`，看五个量：类型默认、显式覆盖、最终属性位、写入产物、可用操作。

| 步 | 阶段 | 关键对象 | 发生的事 | 结果 |
|---|---|---|---|---|
| 0 | 类型默认 | `FieldType.setArgs` | 得到 STORED+INDEXED+DOC_VALUES 等默认位 | 起点属性 |
| 1 | 显式覆盖 | `calcProps` | 清 STORED/BINARY/LARGE 与 INDEXED/词向量/UNINVERTIBLE | 只剩 DOC_VALUES |
| 2 | 构造 | `SchemaField` 构造器 | 存 properties 并调 `checkSchemaField` | 字段定型 |
| 3 | 写入 | `createFields` | 只造 `SortedDocValuesField` | 一份列式表示 |
| 4 | 查询 | `checkSortability` | 有 DocValues，排序通过 | 可排序不可查询 |

### 第 0 步：先看清默认值

`schemaVersion=1.7` 时 `StrField` 的默认属性位是 `STORED | INDEXED | OMIT_TF_POSITIONS | USE_DOCVALUES_AS_STORED | DOC_VALUES`。此时字段三份表示全有：可查、可展示、可排序。

### 第 1 步：显式关 stored 与 indexed

字段声明 `stored="false" indexed="false"`。`calcProps` 先清 `STORED | BINARY | LARGE_FIELD`，再清 `INDEXED` 与四个词向量位及 `UNINVERTIBLE`。`docValues` 未显式关，保留默认开启。最终 `properties` 里与三开关相关的只剩 `DOC_VALUES`。

### 第 2 步：构造期校验

`SchemaField` 构造器存下最终属性位，调 `StrField.checkSchemaField`（继承 `FieldType` 的默认实现，通常放行）。若换成一个禁止 indexed 的类型（如后期交互字段），这一步会抛错——配置错误在 schema 加载期就暴露。

### 第 3 步：写入只造一份字段

`StrField.createFields` 调 `createField`：indexed 关了，`createField` 返回 null。`hasDocValues()` 为真，造 `SortedDocValuesField`（单值）。返回列表里只有这一个字段，`DocumentBuilder` 把它加进 Document。倒排项与 stored 原文都没生成——空间省下来了。

### 第 4 步：三种操作的可用性

查询：`indexed=false` 意味着没有倒排项，`q=field:value` 命中不了。展示：`stored=false` 但 `docValues=true` 且 `useDocValuesAsStored=true`，取回时可从 DocValues 拿值。排序：`checkSortability` 看到 `hasDocValues()` 为真直接通过。这就是"省空间的代价"——查询能力没了，但展示与排序还在。

### 反事实：如果把 docValues 也关掉

假设字段声明改成 `stored="false" indexed="false" docValues="false"`，`calcProps` 里 `UNINVERTIBLE` 与 `DOC_VALUES` 都显式关，`SORT_MISSING_FIRST/LAST` 被连带清掉。写入时 `StrField.createFields` 的 `hasDocValues()` 为假，不再造 `SortedDocValuesField`，`createField` 又因 indexed 关而返回 null——返回列表是空的，这一列在索引里彻底消失。此时 `checkSortability` 走到 `!hasDocValues()` 分支，要求 `indexed && uninvertible && getUninversionType != null`，三者全不满足，抛出 "can not sort on a field w/o docValues"。同一个字段从"可排序可展示"变成"完全不可用"，差别只在三个布尔值——这是理解三开关代价最直观的一组对照。

### 第 5 步：从 schema 接口读回实际开关

配置写完后，怎么确认最终生效的属性位？`getNamedPropertyValues(true)` 会列出 `indexed`、`stored`、`docValues`、`useDocValuesAsStored`、`multiValued` 等全部值（showDefaults=true 时连继承的默认值一起给）。运维在 `/schema` 接口看到的就是这张表。排障时的第一步应该是读这张表，而不是盯着字段声明推导——因为默认值随 schema 版本变化，且 `calcProps` 可能已连带关掉了一些位。

## 关键取舍

### 取舍一：位运算 vs. 多个 boolean

用一个 int 存 20 个开关让依赖规则变成一次位与/位或，代价是可读性下降——读代码必须知道 `0b1000000000000000` 是 DocValues。`propertyNames` 表与 `getPropertyName` 用 `numberOfTrailingZeros` 反解名字，缓解了这个问题。

### 取舍二：继承默认 vs. 全部显式

字段类型给默认、字段只写覆盖，让常见配置很简短；代价是默认值随 schema 版本变化（`1.7` 前后 DocValues 默认不同），同一份 schema 在不同版本下行为可能不同。排障时先看 `getNamedPropertyValues(true)` 的实际值，而不是只看字段声明。

### 取舍三：关 indexed 连带关词向量与反反转

`calcProps` 把依附关系硬编码成依赖规则，避免"不索引但要词向量"的怪配置；代价是用户若真的需要词向量就必须保持 indexed，无法单开。

### 取舍四：DocValues vs. 反反转

有 DocValues 时排序分面走列式；没有时，`checkSortability` 允许走 `indexed + uninvertible + getUninversionType != null` 的回退路径。两条路径并存让老 schema 仍能工作，代价是"为什么这个字段能排序"需要查两处判据。

### 取舍五：stored 关掉但值仍可见

`useDocValuesAsStored` 让 DocValues 充当 stored 替身，避免用户一关 stored 就丢展示能力；代价是"stored=false 就一定取不到原文"这个直觉不成立，排查时要同时看这个第四个开关。

## 边界与常见误解

**误解一：以为三个开关是三个独立 boolean。** 它们是同一个 int `properties` 里的属性位，关一个会连带关一串。

**误解二：以为 docValues 默认是关的。** schemaVersion >= 1.7 且类型 `enableDocValuesByDefault()` 为真时默认开；`DenseVectorField` 覆写成 false 是例外。

**误解三：以为 stored=false 字段的值彻底取不出来。** `useDocValuesAsStored=true` 时 DocValues 可充当 stored 替身，`toExternal` 也能解码二进制。

**误解四：以为关掉 indexed 只影响查询。** `calcProps` 会连带关掉四个词向量位和 UNINVERTIBLE，字段也不能再排序（除非有 DocValues）。

**误解五：以为字段声明的值就是最终值。** 最终属性位是类型默认与显式覆盖经 `calcProps` 计算的结果，要从 `getNamedPropertyValues(true)` 读实际值。

**误解六：以为 createFields 由 DocumentBuilder 判断开关。** `DocumentBuilder.addField` 只遍历并 `doc.add`，三开关的判断全在 `createFields` 里。

**误解七：以为无 DocValues 字段一定不能排序。** 若 `indexed && uninvertible && getUninversionType(this) != null`，`checkSortability` 允许走反反转路径。

**误解八：以为 multiValued 与多向量字段是一回事。** multiValued 是 Solr 字段值个数；多向量（后期交互）把多个向量打包进一个字段值，必须 `multiValued=false`。

**误解九：以为把三个开关全关掉字段还留有某种表示。** `StrField.createFields` 在 indexed 关、docValues 关时返回空列表，这一列在索引里彻底消失，`checkSortability` 与 `checkFieldCacheSource` 都会拒绝。

**误解十：以为默认值一成不变。** schemaVersion >= 1.7 才默认开 DocValues，>= 1.6 才默认开 `useDocValuesAsStored`；同一份配置跨版本升级时开关可能悄悄变化。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/schema/FieldProperties.java` | `INDEXED` / `STORED` / `DOC_VALUES` | 三个开关对应的属性位 |
| `solr/core/src/java/org/apache/solr/schema/SchemaField.java` | `calcProps` | 从类型默认与显式覆盖算出最终属性位 |
| `solr/core/src/java/org/apache/solr/schema/FieldType.java` | `setArgs` / `createFields` | 类型默认属性与 DocValues 支持检查 |
| `solr/core/src/java/org/apache/solr/schema/StrField.java` | `createFields` | 按 DocValues 开关造列式字段 |
| `solr/core/src/java/org/apache/solr/schema/SchemaField.java` | `checkSortability` / `checkFieldCacheSource` | 查询侧能力检查 |

## 参考

- [Apache Solr 官方仓库](https://github.com/apache/solr)：`FieldProperties`、`SchemaField`、`FieldType` 的源码出处。
- [Solr Schema 字段属性文档](https://solr.apache.org/guide/solr/latest/indexing-guide/fields.html)： indexed、stored、docValues 的官方说明。
- [Lucene DocValues 文档](https://lucene.apache.org/core/9_1_0/core/org/apache/lucene/index/DocValuesType.html)：列式字段类型的底层定义。

## 与主核 / AI 的关系

主核用定长页与列式存储分别承载行与索引，Solr 把这种"一份数据多种表示"的选择权交给每个字段的三个开关。三条工程启示：

1. **互斥与依赖要编码进配置层。** 关掉 indexed 连带关掉词向量，这种依赖写在 `calcProps` 里而不是文档里，配置错误在加载期就暴露——agent 系统的参数依赖也应落在校验代码而非提示词。

2. **默认值要能被运行时查询。** schema 版本改变默认值时，`getNamedPropertyValues(true)` 给出实际生效值——复杂系统的默认配置应提供"读回生效值"的接口，而不是让人推导。

3. **一份数据的多种表示要显式列全。** stored、indexed、DocValues 三份表示各有代价与收益，取回优先级还要看 `useDocValuesAsStored`——把"存了几份、各供什么用"写清楚，能避免大量"关了这个为什么还能用"的困惑。
