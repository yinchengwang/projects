---
project: vespa
feature: attribute-expression
title: AttributeExpression：脚本的输出落点与属性列写入
page_type: feature
schema_version: 2
refs:
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/AttributeExpression.java
    symbols: [AttributeExpression, AttributeExpression, equals]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/OutputExpression.java
    symbols: [OutputExpression, isMutating, getFieldName, setInputType, setOutputType, doExecute, getInputType, toString, fieldNameImage, OutputFieldNameExtractor, getOutputFieldNames]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/IndexExpression.java
    symbols: [IndexExpression, IndexExpression]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/SummaryExpression.java
    symbols: [SummaryExpression, SummaryExpression]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java
    symbols: [setFieldValue, getCurrentValue, getFieldValue, setOutputValue]
  - path: config-model/src/main/java/com/yahoo/schema/document/SDField.java
    symbols: [SDField, setIndexingScript, doesAttributing, getAttributes, addAttribute, wasConfiguredToDoAttributing]
---

# AttributeExpression：脚本的输出落点与属性列写入

## 先讲个场景

在 schema 里写 `field price type int { indexing: attribute }` 或者更长的一句 `input raw_price | to_int | attribute price`，含义是脚本的最后一步把算出的当前值**写进属性列**，目标字段叫 `price`。前面几页讲过的 `ExecutionContext` 只有 `currentValue` 在算子之间流动，`OutputExpression` 的子类才是把当前值落盘的那一步。`AttributeExpression` 本身只有十来行：构造器 `super("attribute", fieldName)`，其余全部来自父类 `OutputExpression`。可它在整个链路里有四个作用点：语法层是 `attribute [field]` 关键字、配置层让 `SDField.doesAttributing()` 为真并据此在 `attributes` 里生成一条 `Attribute` 声明、编译层把脚本里出现的目标字段名收集成输出字段表、喂入层执行 `context.setFieldValue(fieldName, context.getCurrentValue(), this)` 把值交给输出适配器。本页讲的就是这一条「从脚本算子到属性列」的链：算子只负责**写值**，列的形态由 schema 字段类型与 `Attribute` 派生决定，脚本改不了。

为什么要把这样一行转发单独拿出来讲？因为它把三层责任串在一起：语法层认关键字并读出目标字段名；配置层由「脚本里有没有这个算子」决定要不要为一个字段生成属性声明；运行层把当前值交给输出适配器。任何一层理解错，都会出现「脚本写了 attribute 却没建列」或者「建了列但喂入时值没进去」这类问题。下面按机制、结构、实现、执行、取舍的顺序，把这行转发的上下游摊开。

## 一句话职责

`AttributeExpression` 是 `OutputExpression` 的 `attribute` 子类：把管道当前值写到指定（或由默认字段名补齐的）字段的输出位置；在派生阶段它被 `SDField` 识别为「该字段要做属性化」并生成一条 `Attribute` 声明；运行期它只调用 `ExecutionContext.setFieldValue` 把值交给 `FieldValues` 适配器，真正写入列存储发生在适配器与下游。

## 机制是什么

### 子类全部语法都在构造器里

对比三个输出算子：`AttributeExpression(String fieldName)` 传 `super("attribute", fieldName)`；`IndexExpression` 传 `super("index", fieldName)`；`SummaryExpression` 传 `super("summary", fieldName)`。三个类对父类唯一的改造是自己那一半的 `equals` 检查（`super.equals(obj) && obj instanceof AttributeExpression`）。因此**行为全在 `OutputExpression`**：`isMutating()` 一律返回 `false`（写字段不算改流里的值），`getFieldName()` 返回目标字段名，`getInputType(context)` 返回 `context.getFieldType(fieldName, this)`——输出算子要求「进入它的值」的类型就是目标字段的类型。

### 类型解析：输入必须可赋给目标列的类型

`OutputExpression.setInputType(inputType, context)` 把 `context.getFieldType(fieldName, this)` 作为 `requiredType` 传给 `super.setInputType`：若 `inputType` 与 `requiredType` 任一为空或 `!inputType.isAssignableTo(requiredType)`，`Expression.setInputType` 抛 `VerificationException`，消息形如「Expected integer input, got string」。`setOutputType(outputType, context)` 同样以字段类型校验输出，并返回该字段类型。所以在验证阶段就能发现「脚本算出来的是 string，却要 `attribute` 到 int 字段」这种错，不必等到喂第一篇文档。这里的类型来自 schema 字段声明，也就是「列由字段定义定形状」在代码里的落点。

### 运行期：唯一的一行转发

`OutputExpression.doExecute(ExecutionContext context)` 只有一句：`context.setFieldValue(fieldName, context.getCurrentValue(), this);`。`ExecutionContext.setFieldValue` 转发给 `fieldValues.setOutputValue(fieldName, fieldValue, expression)`；第三个参数 `this` 是「是谁写的」，让适配器区分写入者与来源。**它不改 `currentValue`**：写字段之后当前值仍是进入输出算子的那个值，管道还能继续（例如 `input title | lowercase | attribute title | index` 里 `attribute` 把值写进属性列、`index` 紧接着把同一个值写给倒排索引）。

### 字段名从哪来：默认名与显式名

语法里 `attributeExp()` 读的是 `defaultFieldName` 的可选覆盖：`String val = defaultFieldName; ( <ATTRIBUTE> [ val = fieldName() ] ) { return new AttributeExpression(val); }`。对写 `indexing: attribute` 的这个 `title` 字段，默认字段名是 `title`，得到 `AttributeExpression("title")`；写成 `attribute other_field` 就覆盖成显式的目标字段名。`OutputExpression.toString()` 输出 `image` 加（若非空）一个 ` " " + fieldNameImage(fieldName)`，其中 `fieldNameImage` 对「点号连接的标识符」原样输出、否则给字段名加引号并转义——所以 `attribute price` 与 `attribute "price"` 打印一致。`equals`/`hashCode` 只比 `fieldName` 与类。

### 从脚本到 `Attribute` 声明：`SDField.doesAttributing()`

`SDField.doesAttributing()` 是 `return containsExpression(AttributeExpression.class);`——脚本里只要出现一个 `AttributeExpression`，这个字段就被视为「做属性化」。`setIndexingScript` 在脚本非空时先记录 `wasConfiguredToDoAttributing = doesAttributing()`、`wasConfiguredToDoIndexing = doesIndexing()`。随后（`!usesStructOrMap()` 的字段）用 `ExpressionVisitor` 遍历脚本树，遇到每个 `AttributeExpression`：取 `getFieldName()`，为 null 则用字段自己的 `getName()`，在 `attributes`（一个 `TreeMap<>`）里查这个名字，没有就 `addAttribute(new Attribute(schemaName, fieldName, fieldName, getDataType()))`。`getAttributes()` 把那张表暴露给下游派生步骤。

### 输出算子共用的字段名收集

`OutputExpression` 里还有一个 `OutputFieldNameExtractor implements ObjectOperation, ObjectPredicate`：`check(obj)` 判断 `obj instanceof OutputExpression`，`execute(obj)` 把 `((OutputExpression) obj).getFieldName()` 记进 `outputFieldNames`（`ArrayList`，初值容量 1）。通过 `Expression.selectMembers` 与 `ScriptExpression.asList()` 一类的遍历，可以从一棵脚本树取出全部输出算子写往的字段名。这是工具用途，用于知道这份脚本会写到哪些字段。

### 与 `IndexExpression` 的分工

三者都是 `OutputExpression`，机制完全相同（一行 `setFieldValue`），差别只在 image 字符串与它们被谁认出：`SDField.doesAttributing()` 认 `AttributeExpression`、`doesIndexing()` 认 `IndexExpression`、`doesSummarying` 认 `SummaryExpression`；下游的 `AttributeFields` 派生看 `doesAttributing()` 与 `getAttributes()`，倒排与摘要各有各的派生入口。所以「同字段双通道」只是同一脚本里两个输出算子各写一次；本页拆开讲 `attribute` 这条路。

## 数据结构长什么样

### `OutputExpression` 的两个字段

| 字段 | 类型 | 含义 |
|---|---|---|
| `image` | `private final String` | 语法里的算子名：`attribute` / `index` / `summary`，仅用于 `toString` 与身份 |
| `fieldName` | `private final String` | 写入的目标字段名；可由语法显式给出或由默认字段名补齐 |

`identifierFieldName` 是 `private static final Pattern`：`[a-zA-Z_][a-zA-Z0-9_-]*(\.[a-zA-Z_][a-zA-Z0-9_-]*)*`，判断能否不加引号地打印字段名。`getFieldName()` 是唯一读取 `fieldName` 的公开访问器。`equals` 比较刷新：先 `super.equals(obj)`（同是 `OutputExpression` 的子类实现决定的类判定），再比字段名；`hashCode` 是类哈希加字段名哈希。

### `AttributeExpression` 的全部代码结构

`public final class AttributeExpression extends OutputExpression`，一个构造器、一个 `equals`，没有实例字段、没有重写运行期方法。它传入的 `image` 是字符串字面量 `"attribute"`。继承让类型解析、字段名、执行全由父类提供。

### 字段名与类型的三种来源

写 `attribute` 时目标字段名可能由三种途径确定：语法里显式写的名字（`attribute price`）；没写时由 `defaultFieldName` 补上的外层字段名；在 `SDField` 的 Visitor 中若 `getFieldName()` 仍为 null 才用 `getName()` 兜底。这三种最终都落到 `OutputExpression.fieldName` 这一个字段上，后续类型检查与执行都只读它。类型方面则相反：`AttributeExpression` 不携带任何类型信息，`getInputType` 每次都向 `TypeContext` 查目标字段的类型，所以同一个 `AttributeExpression` 对象放在不同文档类型甚至不同类型字段的上下文里验证，得到的约束可以不同。名字在表达式对象里，类型在上下文里，这个分工决定了算子对象可以脱离字段类型单独存在。

### `Attribute` 声明在字段表里的形态

`SDField.attributes` 是 `TreeMap<String, Attribute>`，键是属性名（对扁平字段通常就是字段名），值是 `Attribute` 对象。`Attribute` 的构造参数在 Visitor 里写作 `new Attribute(schemaName, fieldName, fieldName, getDataType())`：模式名、属性名与字段名、字段的数据类型。也就是说一条 `attribute` 脚本能立刻带来的信息只有「这个字段名有一份属性，类型等于字段类型」这么多；`paged`/`fast-access`、排序、量化等更细的列形态不在这一步，而在别的配置路径。`wasConfiguredToDoAttributing` 则是字段级布尔记录：`setIndexingScript` 时若此前未被标记、且新脚本确实含有 `AttributeExpression`，就把它置真，让后续配置排布知道这个字段原本就要属性化。

### `OutputFieldNameExtractor`

两个重写：`check(Object obj)` 返回 `obj instanceof OutputExpression`；`execute(Object obj)` 把 `((OutputExpression) obj).getFieldName()` 加进一个 `ArrayList<String>`。`getOutputFieldNames()` 返回该列表。配合 `ScriptExpression.asList()`、`StatementExpression` 的表达式列表遍历，可以对整棵脚本收集输出字段名。

### `SDField` 里与 `AttributeExpression` 有关的状态

- `private final Map<String, Attribute> attributes = new TreeMap<>()`——字段名到 `Attribute` 声明。
- `private boolean wasConfiguredToDoAttributing = false`——记录「配置排布前是否已把字段配成要属性化」，由 `setIndexingScript` 在第一次看到非空脚本时 `doesAttributing()` 填写，供后续流程判断是否需要重排。
- `getAttributes()` 返回该 `TreeMap`；`addAttribute(Attribute)` 往表里加条目；`wasConfiguredToDoAttributing()` 暴露布尔量。
- `doesAttributing()` 每次都对当前脚本做 `containsExpression(AttributeExpression.class)`，而 `doesIndexing()` / `doesSummarying()` 用同样的 `containsExpression` 查自己的类。

<figure class="wiki-viz" data-viz="vespa-attr-expr-relate" data-kind="graph-relate" data-title="脚本输出到属性列的写入关系"></figure>

## 怎么实现的

### 第一步：语法把 `attribute` 变成对象

`IndexingParser.jj` 的 `value()` 分支调 `attributeExp()`：`String val = defaultFieldName;` 若紧跟 `fieldName()` 就换成显式名，`return new AttributeExpression(val)`。同式还支持 `attribute` 不跟参数——使用 `ScriptParser` 注入的默认字段名（即该字段自身的名字）。

### 第二步：字符串表示与相等

`OutputExpression.toString()` 拼 `image` 与字段名像：`attribute price`，没有字段名时只是 `attribute`。`fieldNameImage` 用 `identifierFieldName` 匹配，命中原样打印，未命中加引号转义，让 `toString` 的结果总能被解析器重新读回。`equals` 只比名字，不比 `image`——不同输出算子的相等性由各自的 `equals` 里 `instanceof` 区分。

### 第三步：`setInputType` 查字段类型

`OutputExpression.setInputType(inputType, context)` 调 `super.setInputType(inputType, context.getFieldType(fieldName, this), context)`。`Expression.setInputType(inputType, requiredType, context)` 的检查：`requiredType != null && inputType == null` 抛「no input is provided」；`!inputType.isAssignableTo(requiredType)` 抛「Expected … input, got …」；通过则 `assignInputType(inputType)`，返回输出。所以「脚本输出类型与属性类型不符」在 `resolve` 阶段以 `VerificationException` 被拒，不会写半列。

### 第四步：`setOutputType` 反向约束

`setOutputType(outputType, context)` 调 `super.setOutputType(outputType, context)` 后返回 `context.getFieldType(fieldName, this)`。`StatementExpression.resolveBackwards` 用这个返回值从最右向左推，让上游算子知道它的输出必须能赋给属性列类型。

### 第五步：`getInputType` 暴露目标类型

`getInputType(context)` 直接返回 `context.getFieldType(fieldName, this)`，与 `setInputType` 互为镜面：验证框架从任一方向都能确定输出算子的输入类型就是字段类型。

### 第六步：执行时一行写入

`doExecute(context)`：`context.setFieldValue(fieldName, context.getCurrentValue(), this)`。`setFieldValue` 在 `ExecutionContext` 里转发给 `fieldValues.setOutputValue(fieldName, fieldValue, expression)`。适配器实现（`FieldValues` 接口的各实现）据此把 `FieldValue` 记到输出字段，或用它做后续转换。`AttributeExpression` 不碰列存储——它只提供目标字段名与当前值。

### 第七步：是否改流的判定

`isMutating()` 返回 `false`。它参与 `ExpressionList.isMutating` 一类的组合判断，表明「写到一个输出字段」不改变管道的值。这样 `input a | attribute a | lowerCase` 中 `lowerCase` 仍拿到未变的值。

### 第八步：`SDField` 认出 `attribute`

`SDField.doesAttributing()` 对 `indexingScript` 调 `containsExpression(AttributeExpression.class)`，遍历脚本树找 `instanceof AttributeExpression`。`setIndexingScript` 在脚本非空时用它设置 `wasConfiguredToDoAttributing`；在 `!usesStructOrMap()` 的字段里，再用 `ExpressionVisitor` 对每个 `AttributeExpression` 取 `getFieldName()`（null 时回退 `getName()`），到 `attributes` 表里查，没有就 `new Attribute(schemaName, fieldName, fieldName, getDataType())` 并 `addAttribute`。

### 第九步：同名判定与结构字段

`setIndexStructureField(boolean indexStructureField)` 设的是 `indexStructureField` 标记。`SDField` 的结构化字段走 `usesStruct()` 分支，不在上述扁平字段的 `AttributeExpression` 遍历里；对 Map 或 struct，输出算子与结构字段的对应由别处推导。代码中 `if (!usesStructOrMap())` 就是这个分界。

### 第十步：下游看到什么

`AttributeFields` 派生遍历每个字段的 `getAttributes()`，为本字段声明的属性注册 `Attribute` 配置；`doesAttributing()` 为真表明这个字段「有属性列要建」。属性列的存储模式（`paged` 还是 `fast-access`）、`sorting`、量化等由 `Attribute` 对象与文件配置决定；`AttributeExpression` 不携带这些信息，因此脚本**改不了列结构**。

## 一次操作里数据怎么变

设 `price` 字段是 `int`，脚本 `input raw | to_int | attribute price`，文档的 `raw` 字符串为 `"42"`。

1. **派生阶段**：`SDField` 解析脚本，`doesAttributing()` 为真；`ExpressionVisitor` 找到 `AttributeExpression("price")`，到 `attributes` 表查 `price`；若没有就 `addAttribute(new Attribute(schemaName, "price", "price", getDataType()))`。`wasConfiguredToDoAttributing` 变成 true。
2. **验证阶段**：`TypeContext` 给 `raw` 字段类型为 string；`InputExpression("raw")` 输出 string；`to_int` 接受 string 输出 int；`AttributeExpression("price").setInputType(int, context)` 调 `getFieldType("price")` 得 int，`int.isAssignableTo(int)` 为真，保存 `inputType=int`。若脚本漏了 `to_int` 直接 `input raw | attribute price`，这一步抛 `VerificationException`（string 不可赋给 int）。
3. **喂入阶段**：`ExecutionContext` 新建，`ScriptExpression.doExecute` 检查第一条语句 `inputFields`（`raw`）有值后执行。`InputExpression` 把 `"42"` 设为 `currentValue`（`StringFieldValue`）；`to_int` 产出 `IntegerFieldValue(42)` 设为 `currentValue`；`AttributeExpression.doExecute` 调 `ctx.setFieldValue("price", IntegerFieldValue(42), this)`。
4. **适配器**：`fieldValues.setOutputValue("price", value, this)` 把 42 记为输出字段 `price` 的值。`currentValue` 仍是 42，脚本结束，`Expression.execute` 取 `adapter.getFullOutput()` 得写入后的文档，随后转给下游存储写入。
5. **对照 `index`**：若同一脚本末尾加 `| index price`，`IndexExpression.doExecute` 把同一个 `IntegerFieldValue(42)` 写到倒排的输出字段 `price`；两个输出算子写的是同一值，去向不同。
6. **若字段名缺省**：写 `attribute`（不带名字）时，`attributeExp` 用 `defaultFieldName`（即定义该脚本的字段名），于是 `getFieldName()` 就是该字段名，`OutputExpression.toString` 输出 `attribute price`。

7. **同字段双通道的一次执行**：脚本写成 `input title | lowercase | attribute title | index title`。`lowercase` 把小写后的 `StringFieldValue` 设为当前值；`AttributeExpression.doExecute` 调 `ctx.setFieldValue("title", 当前值, this)`；紧接着的 `IndexExpression.doExecute` 用**同一个**当前值调用同样的 `setFieldValue`。两个输出算子在 `ExecutionContext` 上各写各的字段落点，适配器分别记录；脚本结束时 `currentValue` 仍是小写字符串，与进入两个输出算子之前完全一样。
8. **写成跨字段输出**：`input raw_price | to_int | attribute price` 中 `defaultFieldName` 是定义脚本的字段名（比如 `raw_price`），但语法显式写了 `price`，于是 `OutputExpression.fieldName` 为 `price`；验证时 `getFieldType("price")` 返回 int；`SDField` 的 Visitor 也在 `attributes` 表里找 `price`。如果目标字段在 schema 里不存在，`getFieldType` 拿不到类型，验证就会失败——脚本不能凭空发明一个字段。
9. **缺省名字的等价两种写法**：在字段 `price` 上写 `indexing: to_int | attribute` 与 `indexing: to_int | attribute price`，前者由 `defaultFieldName` 给出 `price`，两者得到的 `AttributeExpression` 字段名相同、彼此 `equals`；`toString()` 都打印成 `attribute price`。
10. **收集输出字段名的工具用法**：`OutputFieldNameExtractor` 遍历脚本树时会把 `attribute` 与 `index`、`summary` 的目标字段名一并收集进同一个列表，按出现顺序排列。由此可以在喂入前回答「这份脚本会写到哪些字段」，但列表并不区分是属性落点还是索引落点——要看是哪种输出算子，得保留节点本身。

<figure class="wiki-viz" data-viz="vespa-attr-expr-flow" data-kind="flow-chart" data-title="脚本输出类型与属性类型不符时的拒绝分叉"></figure>


<figure class="wiki-viz" data-viz="vespa-attr-expr-state" data-kind="state-diff" data-title="属性落点与索引落点在查询期的分工对比"></figure>

## 关键取舍

**输出算子只写值，不决定列结构。** `AttributeExpression` 把当前 `FieldValue` 交给适配器；`Attribute` 对象（类型、集合、排序、存储模式）在派生阶段由字段类型与配置生成。代价是脚本不能细调列；收益是列格式统一、喂入写入前类型已由 schema 校验。

**`isMutating() == false` 让输出算子可插入管道中间。** 写字段不改 `currentValue`，所以一条语句可以 `| attribute price | index price` 把同一值写两个落点；理解这一点才能理解「同字段双通道」其实是一值两写。

**字段名缺省走 `defaultFieldName`。** 写 `attribute` 等价于用外层字段名。省字但不省理解成本：跨字段写法必须显式 `attribute target`，否则目标名默认取自身。

**验证期用字段类型硬约束输入输出。** `setInputType` 以 `getFieldType` 为 `requiredType`，类型不像数值可以隐式转换，错了就是 `VerificationException`；这让「属性列类型是硬约束」落在编译期。

## 边界与常见误解

- **以为 `AttributeExpression` 自己会创建属性列**：它只调用 `setFieldValue` 写值；`Attribute` 条目由 `SDField` 在派生阶段生成，落盘配置由后续步骤产出。
- **以为 `attribute` 时没写字段名会写到「当前字段」以外的字段**：不带名字时用 `defaultFieldName`，就是定义该脚本的字段自身名字；要写别的字段必须显式给名。
- **以为脚本能改列结构**：`AttributeExpression` 只有 `image` 与 `fieldName` 两个字段，不携带存储模式；列配置来自 `Attribute` 与派生。
- **以为 `attribute` 之后值就变了**：`doExecute` 不改 `currentValue`；`isMutating()` 为假，后续算子拿到的还是进入前的值。
- **以为类型不符到喂入时才报错**：`setInputType` / `setOutputType` 在 `resolve` 阶段就以 `VerificationException` 拒绝。
- **以为 `doesAttributing()` 看字段上的 `Attribute` 对象**：它看脚本里是否有 `AttributeExpression`；`getAttributes()` 是配置期已建的声明表。
- **以为 struct/map 字段的 `attribute` 也走上述同名遍历**：代码里那里的遍历条件有 `!usesStructOrMap()` 守卫，结构字段另走分支。
- **以为 `attribute "price"` 与 `attribute price` 不是同一个东西**：`fieldNameImage` 让带引号名字在 `toString` 时还原成规范写法，两者 `fieldName` 相同、`equals` 相等。

- **以为 `attribute` 可以不带字段名而随意继承别的字段**：缺省取定义该脚本的字段名（`defaultFieldName`），不会继承相邻语句里的字段。
- **以为 `getAttributes()` 里的条目来自字段里的 `attribute` 关键字文本**：条目由 `setIndexingScript` 遍历解析后的树生成，判据是 `instanceof AttributeExpression`。
- **以为在喂入期才追加一条 `AttributeExpression` 会立刻建列**：列声明在配置派生期由当时的脚本生成，运行期只有写值；要改列必须改 schema 并重新派发。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/AttributeExpression.java` | `AttributeExpression`、`equals` | `attribute` 算子，构造 `super("attribute", fieldName)` |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/OutputExpression.java` | `doExecute`、`setInputType`、`setOutputType`、`getInputType`、`toString`、`fieldNameImage` | 写字段、类型校验、规范打印 |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/OutputExpression.java` | `OutputFieldNameExtractor` | 收集脚本里的输出字段名 |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/IndexExpression.java` | `IndexExpression` | 同父类的 `index` 分支对照 |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java` | `setFieldValue` | `doExecute` 的转发目标 |
| `config-model/src/main/java/com/yahoo/schema/document/SDField.java` | `doesAttributing`、`setIndexingScript`、`getAttributes`、`addAttribute` | 由脚本推导 `Attribute` 声明 |

## 参考

- [Vespa 文档：Indexing language](https://docs.vespa.ai/en/indexing-language.html)：`attribute`、`index`、`summary` 输出算子的含义。
- [Vespa 文档：Attributes](https://docs.vespa.ai/en/attributes.html)：属性字段在查询期的过滤、排序与取值能力。
- [Vespa 源码：OutputExpression.java](https://github.com/vespa-engine/vespa/blob/master/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/OutputExpression.java)。

## 与主核 / AI 的关系

**其一，声明与取值分离。** 列形状由字段类型声明决定，脚本算子只交出当前值与目标名；这类「schema 定结构、脚本只写值」的分层让存储可优化而脚本可读。

**其二，验证前置。** 输入输出类型以目标列类型为约束、在解析/验证期检查，避免坏类型在写入时才炸；这与 schema 全量校验的哲学一致。

**其三，输出算子无副作用于流。** `isMutating() == false` 让「写到某处」与「改变管道值」解耦，一个值能进多个落点。做数据处理 DSL 时，把 sink 与 transform 分开是常见且值得保留的设计。
