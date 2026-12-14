---
project: vespa
feature: field-value-family
title: 字段值家族：标量、字符串与集合值
page_type: feature
schema_version: 2
refs:
  - path: document/src/main/java/com/yahoo/document/datatypes/FieldValue.java
    symbols: [FieldValue, checkAssign, assign, getWrappedValue, getRecursiveValue]
  - path: document/src/main/java/com/yahoo/document/PrimitiveDataType.java
    symbols: [PrimitiveDataType, Factory, createFieldValue, isValueCompatible]
  - path: document/src/main/java/com/yahoo/document/datatypes/NumericFieldValue.java
    symbols: [NumericFieldValue, getNumber]
  - path: document/src/main/java/com/yahoo/document/datatypes/StringFieldValue.java
    symbols: [StringFieldValue, AnnotationMode, getAnnotationMode, setSpanTree, wantSimpleAnnotations, assign]
  - path: document/src/main/java/com/yahoo/document/datatypes/CollectionFieldValue.java
    symbols: [CollectionFieldValue, createFieldValue, verifyElementCompatibility, fieldValueIterator]
  - path: document/src/main/java/com/yahoo/document/datatypes/CompositeFieldValue.java
    symbols: [CompositeFieldValue, getDataType, setDataType]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/SetLanguageExpression.java
    symbols: [SetLanguageExpression, doExecute]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/TokenizeExpression.java
    symbols: [TokenizeExpression, doExecute, getLinguistics]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java
    symbols: [ExecutionContext, resolveLanguage, setLanguage, getLanguage]
---

# 字段值家族：标量、字符串与集合值

## 先讲个场景

你在喂数据代码里写了三行赋值：`doc.setFieldValue("title", "Hello")`、`doc.setFieldValue("year", 2020)`、`doc.setFieldValue("tags", List.of("rock", "jazz"))`。三行看着一样，内部却走了三条完全不同的路径：第一行包成 `StringFieldValue`，第二行包成 `IntegerFieldValue`，第三行要造一个数组值容器再往里塞两个字符串元素。你于是以为容器层得写三套代码分支——翻开源码才发现，`Document.setFieldValue` 对三者一视同仁，差异全在各个 `FieldValue` 子类自己的 `assign` 与 `getDataType` 里。

更让你意外的是 `title`：它不光是个字符串，值对象里还挂着 `SpanTree` 与 `SimpleIndexingAnnotations` 两套注解存储，而且不允许两者同时存在。你在 `.sd` 里写 `set_language` + `tokenize`，派生出的索引脚本在执行时会往这个字符串值上贴词元注解——语言线索不是从字符串里现猜的，而是先把语言写进执行上下文，再由分词表达式决定用哪套分析器。

把三件事合起来看，这一页讲的是 Vespa 的字段值家族：`FieldValue` 基类只留类型与序列化契约，标量/字符串/集合/结构各占一层子类；容器层按基类契约统一处理，错配交给目标值的 `assign` 决定；字符串值自己带着语言与注解线索，喂进去时就能决定后续切分方式。

## 一句话职责

`FieldValue` 是所有字段值的抽象根，声明 `getDataType()`、`assign(Object)`、`clear()`、`serialize`/`deserialize` 与 `Comparable`；标量值（`IntegerFieldValue` 等 `NumericFieldValue`）、字符串值（`StringFieldValue`）、集合值（`CollectionFieldValue` 子类）、结构值（`Struct`/`Document`）各按基类契约实现自己的承载方式，`DataType` 用 `createFieldValue()` 把字段类型映射到值类，容器层只按基类方法统一处理。

## 机制是什么

### 一条基类契约，四类值对象

`FieldValue` 继承 `Identifiable`，实现 `Comparable<FieldValue>`。它把六件事交给子类：`getDataType()`、`printXml()`、`clear()`、`assign(Object)`、`serialize(Field, FieldWriter)`、`deserialize(Field, FieldReader)`。基类自己只提供通用能力：`create(FieldReader, DataType)` 让类型造空值再反序列化、`checkAssign(Object)` 处理 null、`getWrappedValue()` 让简单值能直接取成 Java 原生值、`getRecursiveValue(FieldPath)` 沿字段路径取嵌套值、`onSerialize`/`onDeserialize` 适配不同序列化后端。

四类值对象各占一层：标量是 `NumericFieldValue` 的子类（`IntegerFieldValue`/`LongFieldValue`/`FloatFieldValue`/`DoubleFieldValue`/`Float16FieldValue`/`ByteFieldValue`），另有 `BoolFieldValue` 直接继承 `FieldValue`；字符串是 `StringFieldValue`；集合是 `CollectionFieldValue` 的子类（`Array`/`WeightedSet`/`MapFieldValue`）；结构是 `CompositeFieldValue` 的子类（`Struct`/`Document`）。这一层分层就是图规划里「字符串、数字、布尔各占一层、基类只留契约」的骨架。

### 类型到值类的映射由 DataType 承担

`DataType` 每个内置实例在构造时绑定值类与工厂：`INT → IntegerFieldValue`、`FLOAT → FloatFieldValue`、`STRING → StringFieldValue`、`BOOL → BoolFieldValue`、`LONG → LongFieldValue`、`DOUBLE → DoubleFieldValue`、`FLOAT16 → Float16FieldValue`、`BYTE → ByteFieldValue`、`URI → UriFieldValue`、`RAW → Raw`、`PREDICATE → PredicateFieldValue`；张量类型 `TensorDataType` 按 `TensorType` 参数动态构造 `TensorFieldValue`。`PrimitiveDataType.Factory` 提供 `create()` 与 `create(String)` 两个工厂方法，`PrimitiveDataType.Factory` 的 `createFieldValue` 先按值类反射找构造函数（缓存 `Pair<值类,参数类> → Constructor`），找不到再造空值 `assign`。

### 错配交给目标值的 assign 决定

`StructuredFieldValue.setFieldValue` 发现值类与字段类型不兼容时，不直接拒绝，而是 `tmp = type.createFieldValue()` 造目标值、再 `tmp.assign(value)`。所以「字符串写进整数字段」会成功——`IntegerFieldValue.assign` 接受 `Number`、`NumericFieldValue`、`String`（`Integer.parseInt`）；「字符串数组写进整数字段」会失败——同样的 `assign` 不认 `Collection`。归一化能力是哪个值类的 `assign` 决定的，容器层不写任何 `if (value instanceof ...)`。

### 字符串值自带注解存储与语言线索

`StringFieldValue` 不只是一个 `String value`。它还有 `spanTrees`（`Map<String, SpanTree>`）与 `simpleAnnotations`（`SimpleIndexingAnnotations`）两套注解存储，并用私有枚举 `AnnotationMode`（`NONE`/`SIMPLE`/`FULL`）保证同一时刻至多一种生效。`getAnnotationMode()` 在两者都存在时抛「Invariant violation」，这是类内自洽检查。`wantSimpleAnnotations()` 决定分词时走简单注解还是完整 `SpanTree`。语言线索不在字符串值里直接存一个 `Language`，而在索引执行上下文里：`set_language` 表达式把语言写进 `ExecutionContext`，`tokenize` 表达式再读出来决定分析方式——字符串值通过挂在它上面的注解接收分词结果。

<figure class="wiki-viz" data-viz="vespa-field-value-layers" data-kind="layer-graph" data-title="FieldValue 基类到标量、字符串、集合与结构子类的继承分层"></figure>

## 数据结构长什么样

### 值类继承树

| 层 | 类 | 承载的数据 | 基类 |
|---|---|---|---|
| 根 | `FieldValue` | 类型契约 + 序列化契约 + `Comparable` | `Identifiable` |
| 标量 | `NumericFieldValue` → 六个数值类 | `int`/`long`/`float`/`double`/`float16`/`byte` | `FieldValue` |
| 布尔 | `BoolFieldValue` | `boolean` | `FieldValue` |
| 字符串 | `StringFieldValue` | `String` + 注解存储 | `FieldValue` |
| 集合 | `CollectionFieldValue` → `Array`/`WeightedSet`/`MapFieldValue` | 元素序列/带权集合/映射 | `CompositeFieldValue` |
| 结构 | `CompositeFieldValue` → `Struct`/`Document` | 字段 ID → 值 | `FieldValue` |

`CompositeFieldValue` 比 `FieldValue` 多一个 `dataType` 字段与 `setDataType`，`equals`/`hashCode` 把 `dataType` 纳入判等。`NumericFieldValue` 只有 8 行，声明一个 `getNumber()`——所有数值类共用「取成 Java `Number`」这条协议。

### StringFieldValue 的三态注解

`StringFieldValue` 的字段：`value`（字符串本体）、`spanTrees`（按名字索引的完整注解树）、`simpleAnnotations`（轻量注解）。`AnnotationMode` 三态由 `getAnnotationMode()` 判定：两者都在抛异常、只有简单注解返回 `SIMPLE`、只有完整树返回 `FULL`、都没有返回 `NONE`。`convertAnySimpleAnnotations()` 在需要完整树时把简单注解转成一棵挂在 `SpanTrees.LINGUISTICS` 名下的 `SpanTree`；`clone()` 按当前模式深拷贝注解，`assign()` 时先 `clearAnnotations()` 再从源值复制同模式的注解。

注解模式之间还有一条降噪逻辑：`shouldLogSimpleToFull()` 用 `AtomicInteger simpleToFullCounter` 计数，前 100 次每次都打 warning，之后按 100/1000/10000 量级抽样打。这是为「简单注解意外升到完整树」这条低效路径留的可观测性，同时又不会在高 QPS 下刷爆日志。`validateTextString` 则用 `Text.isValidTextString` 检查码点，非法时按系统属性 `vespa.replace_invalid_unicode` 决定剥离还是抛「illegal code point 0x...」——字符串值的类型校验因此不只是 Java 类匹配，还包含文本合法性。

### 各标量值类的一行差异

六个数值类都只有几十行，差别集中在 `getNumber()` 的返回类型与 `assign` 接受的源类型。`IntegerFieldValue` 内部是 `int value`，`assign` 接受 `Number`/`NumericFieldValue`/`String`，字符串走 `Integer.parseInt`；`LongFieldValue`、`FloatFieldValue`、`DoubleFieldValue`、`ByteFieldValue`、`Float16FieldValue` 同构，分别用 `longValue()`/`floatValue()`/`parseLong` 等对应转换。`BoolFieldValue` 直接继承 `FieldValue`，内部是 `boolean`，不实现 `getNumber()`。这些类都各自带 `classId = registerClass(Ids.document + N, ...)`——每个值类都有一个跨 C++/Java 共享的整数类 ID，序列化时靠它把字节流还原成正确的类。

### 集合值的嵌套类型契约

`Array`、`WeightedSet`、`MapFieldValue` 都继承 `CollectionFieldValue`，构造时传入 `CollectionDataType`（它持有 `nestedType`）。`createFieldValue(Object)` 对元素做两件事：元素已是 `FieldValue` 就校验它是否与 `getNestedType()` 兼容，否则造嵌套类型的空值再 `assign`。`verifyElementCompatibility(T)` 给子类留了显式校验入口。`array<int>` 塞字符串会在元素进入容器时被拒，而不是等整个数组序列化时才炸——这是集合层与标量层共享的「写入即校验」纪律。

### CollectionFieldValue 的元素兼容校验

`CollectionFieldValue<T extends FieldValue>` 继承 `CompositeFieldValue`，持有 `CollectionDataType`。它提供两个关键方法：`createFieldValue(Object)` 把 Java 原生值包成嵌套类型的 `FieldValue`（不兼容时抛「Incompatible data types」），`verifyElementCompatibility(T)` 校验元素值是否与 `getDataType().getNestedType()` 兼容。子类要实现 `fieldValueIterator()`、`add`、`contains`、`isEmpty`、`removeValue`、`size`。所以集合的「类型安全」在元素进入容器时由 `getNestedType().isValueCompatible` 逐项校验，不是靠 Java 泛型——泛型只在编译期帮一层，运行期靠嵌套类型判据。

### 简单值类的 assign 协议

`IntegerFieldValue.assign` 是最直白的样板：`obj instanceof Number` 取 `intValue()`，`instanceof NumericFieldValue` 取 `getNumber().intValue()`，`instanceof String/StringFieldValue` 走 `Integer.parseInt`，其余抛「Class ... not applicable」。每个值类自己决定接受哪些输入类型——这是「新增一种值类型要动哪几处」的答案：加一个 `FieldValue` 子类、在 `DataType` 里注册类型与工厂、实现 `assign`/`serialize`/`deserialize`，容器层与 `setFieldValue` 一行不用改。

<figure class="wiki-viz" data-viz="vespa-field-value-matrix" data-kind="matrix-grid" data-title="字段值类型与可写字段类型的匹配矩阵：归一化成功与当场拒绝"></figure>

## 怎么实现的

### 第一步：便捷重载把原生值包成 FieldValue

`StructuredFieldValue.setFieldValue(Field, String/Double/Integer/Long/Byte/Boolean)` 把 Java 原生值分别包成 `StringFieldValue`/`DoubleFieldValue`/`IntegerFieldValue`/`LongFieldValue`/`ByteFieldValue`/`BoolFieldValue`，再委托 `setFieldValue(Field, FieldValue)`。开发者写 `doc.setFieldValue("year", 2020)` 时不必手工 new 值类；容器层看到的永远是 `FieldValue` 基类引用。

### 第二步：类型分派在 DataType 的工厂里

`DataType.createFieldValue(Object arg)` 先 `createByReflection(arg)`：用 `Pair<值类, 参数类>` 查 `constructorCache`，命中就反射调用 `valClass.getConstructor(argClass).newInstance(arg)`；没对应构造函数就在缓存里放 null，随后走 `createFieldValue()` 造空值再 `assign(arg)`。`PrimitiveDataType.Factory` 的匿名子类在 `DataType` 的静态字段里各自 `create()`/`create(String)`——`INT` 用 `IntegerFieldValue.getFactory()`，`STRING` 用 `StringFieldValue.getFactory()`。这张工厂表就是「字段类型 → 值类」的唯一映射点。

### 第三步：字符串写入的校验与注解处理

`StringFieldValue` 构造时 `setValue(value)` 走 `validateTextString`：用 `Text.isValidTextString` 检查码点，非法时按系统属性 `vespa.replace_invalid_unicode` 决定剥离还是抛「illegal code point 0x...」。`assign(Object)` 先 `clearAnnotations()`，再接受 `String`、`StringFieldValue`、`NumericFieldValue`（`toString()`），其余抛错；赋值后 `assertInvariant()` 复核注解模式自洽。所以字符串字段的「类型校验」不只是 Java 类匹配，还包括 Unicode 文本合法性。

### 第四步：数值写入的归一化

`IntegerFieldValue.assign` 接受 `Number` 与 `NumericFieldValue`（转 `intValue()`）以及 `String`/`StringFieldValue`（`Integer.parseInt`）。`String → int` 的归一化由目标值类的 `assign` 完成，容器层只负责触发。`getWrappedValue()` 返回包装的 `int`，让调用方跳过值对象直接拿原生值。其余数值类同构：`DoubleFieldValue`、`LongFieldValue`、`FloatFieldValue`、`Float16FieldValue`、`ByteFieldValue` 各自实现 `getNumber()` 与 `assign`。

### 第五步：集合逐元素校验

`Array.add(T)` 之前会经 `createFieldValue(Object)` 把原生值包成嵌套类型的值，若 `!getDataType().getNestedType().isValueCompatible(fv)` 就抛「Incompatible data types. Got ..., expected ...」。所以往 `array<int>` 里塞字符串会在这一刻被拒，而不是等序列化。`WeightedSet` 与 `MapFieldValue` 同理，分别校验元素与键/值类型。`verifyElementCompatibility(T)` 给子类提供统一的显式校验入口。

### 第六步：语言线索从执行上下文流向字符串值

索引脚本执行时，`SetLanguageExpression.doExecute` 取当前值（字符串），为空就设 `Language.UNKNOWN`，否则 `Language.fromLanguageTag(String.valueOf(currentValue))` 把 `"en"`/`"fr"` 之类标签转成 `Language`，写进 `ExecutionContext.setLanguage`。随后 `TokenizeExpression.doExecute` 把当前 `StringFieldValue` 克隆一份，调 `context.resolveLanguage(linguistics)`：先看显式设置的 `assignedLanguage`，再看检测出的 `detectedLanguage`，都没有就用检测器从文本猜（结果缓存），还猜不出就回落 `Language.ENGLISH`。语言被塞进 `AnnotatorConfig`，`LinguisticsAnnotator` 据此把词元注解贴到克隆出的字符串值上。

这条链解释了图规划里「StringFieldValue 到语言与词元设置的指向关系」：值对象本身不存语言字段，但它的注解存储承接分词结果；语言在 `ExecutionContext` 里流过，`tokenize` 是消费点。`clear()` 在每条索引语句间不清 `assignedLanguage`——注释明说 `set_language` 要影响后续语句，这正是「按值上的语言决定切分方式」的语义来源。

### 第七步：新增一种值类型要动哪几处

把前六步合并：「新增一种值类型」要动三处——写 `FieldValue` 子类（实现 `assign`/`getDataType`/`clear`/`serialize`/`deserialize`）、在 `DataType` 里加静态类型实例与工厂、在 `PrimitiveDataType.Factory` 里实现 `create()`/`create(String)`。容器层、`StructuredFieldValue.setFieldValue`、`Document` 都不用改——它们只认基类契约。这是「基类只留类型与序列化契约」这条设计的直接收益。

### 第八步：类型与值类不匹配的拒绝时机

错配有三层拦截：字段层 `type.isValueCompatible(value)`（由 `DataType` 子类实现，如 `TensorDataType.isValueCompatible` 校验张量类型）、值类层 `assign(Object)`（不接受的类型抛「Class ... not applicable」）、集合层 `getNestedType().isValueCompatible`（逐元素校验）。三层都在赋值期，不在序列化期。这保证了字段值容器里每个槽位的类型都与字段声明一致——序列化器可以按值类分派 `write`，不必在写字节流时再判类型。

<figure class="wiki-viz" data-viz="vespa-field-value-language" data-kind="graph-relate" data-title="StringFieldValue 到语言、注解与词元设置的指向关系"></figure>

## 一次操作里数据怎么变

一次喂入 `title="Hello"`、`year=2020`、`tags=["rock","jazz"]` 三个字段，容器侧状态演变：

| 步 | 动作 | 值对象形态 | 校验点 |
|---|---|---|---|
| 0 | 便捷重载 | `StringFieldValue("Hello")`、`IntegerFieldValue(2020)`、`Array<StringFieldValue>` | 无 |
| 1 | `setFieldValue("title", ...)` | 类型 `STRING` 的值类匹配，直接写入 | `isAssignableFrom` 通过 |
| 2 | `setFieldValue("year", "2020")`（若传字符串） | 造 `IntegerFieldValue`，`assign("2020")` → 2020 | `Integer.parseInt` |
| 3 | `setFieldValue("tags", List.of(...))` | 逐元素 `createFieldValue("rock")` → `StringFieldValue` | `getNestedType().isValueCompatible` |
| 4 | 索引脚本执行 | `title` 值被克隆，`tokenize` 贴词元注解 | `resolveLanguage` 取到语言 |
| 5 | 序列化 | `FieldWriter.write` 按值类分派 | 写入前类型已一致 |

第 4 步发生在喂入之后的索引期：`title` 的值对象被 `TokenizeExpression` 克隆，语言从 `ExecutionContext` 取出，`LinguisticsAnnotator` 把词元写进注解存储。原值不变，克隆值带注解继续流向索引通道。`year` 与 `tags` 不参与文本分词，各自走属性/倒排通道。取值路径也不对称：`getWrappedValue()` 让 `IntegerFieldValue` 直接吐出 Java `int`，`StringFieldValue` 吐出 `String`，而集合与结构值返回自身——需要嵌套取值时得走 `getRecursiveValue(FieldPath)`，它沿字段路径逐层 `iterateNested`，单值直接返回、多值自动包成 `Array<FieldValue>`。

第 2 步与第 3 步展示了同一个不变式：**写入容器前，每个值都已归一成字段声明的类型**。第 2 步靠目标值类的 `assign`，第 3 步靠集合的逐元素校验。容器层自始至终只调用基类方法，不关心具体值类——这是字段值家族最核心的工程价值。

值类家族还支撑着比较与排序：`FieldValue.compareTo` 先比 `getDataType()`（按 `dataTypeId` 整数排序），类型相同再由各子类补自己的比较——`StringFieldValue` 比字符串本体再比注解模式，`IntegerFieldValue` 比整数值，`Struct` 按字段 ID 顺序逐槽比较。这意味着字段值不仅能写、能序列化，还能在索引排序与去重里直接当可比较对象用，不必先拆成 Java 原生值。

再看 `title` 在索引期的完整形态变化，这是最容易被「值就是个字符串」直觉骗过去的一段。构造时它是 `StringFieldValue("Hello")`，注解模式 `NONE`；喂入后 `set_language` 表达式取它的字符串内容识别语言，写进 `ExecutionContext.assignedLanguage`，此时值本体没变；随后 `tokenize` 表达式把它 `clone()` 一份，克隆值进入 `SIMPLE` 或 `FULL` 注解模式，`LinguisticsAnnotator` 按语言把词元 span 贴上去。原值留在 `Document` 的字段槽里不带注解，克隆值带着注解流向倒排通道。所以同一个 `title` 字段在「存储形态」与「索引形态」上是两个不同的 `StringFieldValue` 实例——前者给摘要与取值用，后者给检索用。如果 `set_language` 在 `tokenize` 之后才执行，语言线索就来不及生效，分词会用检测或默认英语，这是一类静默漏检的来源。

## 关键取舍

**基类只留契约，差异下沉子类。** `FieldValue` 把 `assign`/`serialize` 留给子类，容器层只认基类。收益是新增值类型不动容器代码；代价是每种值类都要重复实现一套 `assign`/`clear`/`serialize`，无法在基类统一约束可接受的输入类型。

**归一化优于一刀切拒绝。** `setFieldValue` 发现类型不符先试 `createFieldValue()` + `assign`。收益是 `"2020"` 能写进整数字段这类便利；代价是静默转换——写进去的和读出来的 Java 类型不同，agent 生成喂数据代码时容易误判。

**注解存储两种模式互斥。** `StringFieldValue` 用 `AnnotationMode` 保证简单注解与完整 `SpanTree` 不同时在位。收益是内存开销可控（简单场景用轻量注解）；代价是每次访问都要跑一次 `getAnnotationMode()` 判定，转换时还有日志降噪逻辑（`simpleToFullCounter` 按量级抽样打 warning）。

**语言线索放在上下文，不放值对象。** `set_language` 写 `ExecutionContext`，`tokenize` 读出来。收益是语言设置能影响后续多条语句；代价是值对象本身不携带语言标签，脱离执行上下文单独看一个字符串值，无法知道它当时按什么语言切分。

## 边界与常见误解

**误解一：以为 `FieldValue` 基类会做类型校验。** 不会。它只声明 `assign` 为抽象，具体接受哪些类型由每个子类的 `assign` 决定；`checkAssign(Object)` 只处理 null。

**误解二：以为 `StringFieldValue` 里存了一个 `Language` 字段。** 没有。语言在 `ExecutionContext.assignedLanguage`/`detectedLanguage` 里，字符串值只通过注解存储承接分词结果。

**误解三：以为 `BoolFieldValue` 属于 `NumericFieldValue`。** 不属于。它直接继承 `FieldValue`，只有 `Integer/Long/Float/Double/Float16/Byte` 六个数值类继承 `NumericFieldValue`。

**误解四：以为集合的类型靠 Java 泛型 `CollectionFieldValue<T>` 在运行期保证。** 泛型只在编译期生效；运行期靠 `getNestedType().isValueCompatible` 逐项校验，不兼容当场抛错。

**误解五：以为 `setFieldValue` 遇到类型不符一定拒绝。** 不一定。它先造目标类型的值再 `assign`；只有目标值类的 `assign` 不认源类型才抛。字符串写进整数字段会成功。

**误解六：以为 `StringFieldValue` 的注解可以同时是简单模式和完整模式。** 不行。`getAnnotationMode()` 发现两者都在就抛「Invariant violation」；`convertAnySimpleAnnotations()` 会把简单注解转成完整 `SpanTree`。

**误解七：以为 `set_language` 只影响当前一条索引语句。** 不是。`ExecutionContext.clear()` 刻意不清 `assignedLanguage`，注释明说 `set_language` 要影响后续语句；被清掉的只有 `detectedLanguage` 与 `currentValue`。

**误解八：以为每个值类只有 `id` 没有类型绑定。** 不是。`DataType` 的静态实例在构造时就把值类与工厂绑在一起，`PrimitiveDataType` 还持有 `valueClass` 与 `factory` 两个字段；`isValueCompatible` 判据就是 `valueClass.isAssignableFrom(value.getClass())`。要新增值类，工厂与类型映射必须同步改。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `document/src/main/java/com/yahoo/document/datatypes/FieldValue.java` | `FieldValue` | 值类抽象根，类型与序列化契约 |
| `document/src/main/java/com/yahoo/document/PrimitiveDataType.java` | `PrimitiveDataType` | 标量类型与值类工厂 |
| `document/src/main/java/com/yahoo/document/datatypes/NumericFieldValue.java` | `NumericFieldValue` | 六个数值类的共同基类，`getNumber()` |
| `document/src/main/java/com/yahoo/document/datatypes/StringFieldValue.java` | `StringFieldValue` | 字符串值与三态注解存储 |
| `document/src/main/java/com/yahoo/document/datatypes/StringFieldValue.java` | `AnnotationMode` | 简单/完整注解互斥判定 |
| `document/src/main/java/com/yahoo/document/datatypes/CollectionFieldValue.java` | `CollectionFieldValue` | 集合值与逐元素类型校验 |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/SetLanguageExpression.java` | `SetLanguageExpression` | 把语言标签写进执行上下文 |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/TokenizeExpression.java` | `TokenizeExpression` | 读语言线索，给字符串值贴词元注解 |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java` | `ExecutionContext` | 语言状态的持有与解析 |

## 参考

- [Vespa 官方文档：字段类型](https://docs.vespa.ai/en/reference/schema-reference.html#field)：标量、字符串与集合字段的声明方式。
- [Vespa 源码仓库：document 模块](https://github.com/vespa-engine/vespa/tree/master/document)：`FieldValue` 家族与 `DataType` 工厂的原始实现。
- [Vespa 官方文档：indexing 语言](https://docs.vespa.ai/en/indexing.html)：`set_language` 与 `tokenize` 表达式的语义。

## 与主核 / AI 的关系

主核把标量、数组、复合类型绑在一套值表示上，Vespa 把每类字段值做成独立 `FieldValue` 子类、用基类契约统一容器层。三条工程启示：

1. **抽象根只放契约，差异下沉到值类。** 新增一种值类型不用改容器层，这是给 agent 扩展类型系统时最该保住的边界——让类型自己负责「怎么赋值、怎么序列化」，而不是在容器里堆 `instanceof`。
2. **归一化要显式。** `"2020"` 写进整数字段会静默变成 2020，这类便利对 agent 是双刃剑：最好把归一化后的值回显给调用方，避免它以为写入的是原类型。
3. **语言线索要跟着值走或跟着上下文走，别两边都不在。** Vespa 把语言放执行上下文、把分词结果放值的注解；脱离上下文就无法知道一个字符串当时用什么语言切分。给 agent 设计多语言文本处理时，语言信息必须能追溯到具体值。
