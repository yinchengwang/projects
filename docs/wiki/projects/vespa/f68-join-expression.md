---
project: vespa
feature: join-expression
title: JoinExpression：遍历数组并以分隔符拼成一个字符串
page_type: feature
schema_version: 2
refs:
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/JoinExpression.java
    symbols: [JoinExpression, delimiter, getDelimiter, setInputType, setOutputType, doExecute, fieldValueIterator, append, toString, equals]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/Expression.java
    symbols: [Expression, execute, requiresInput, doExecute, setInputType, setOutputType, leastGeneralNonNullOf]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ToStringExpression.java
    symbols: [ToStringExpression, doExecute, StringFieldValue]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/OutputExpression.java
    symbols: [OutputExpression, doExecute, setInputType]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/FieldValues.java
    symbols: [FieldValues, setOutputValue, getInputValue]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java
    symbols: [ExecutionContext, getCurrentValue, setCurrentValue]
  - path: docprocs/src/main/java/com/yahoo/docprocs/indexing/DocumentScript.java
    symbols: [DocumentScript, execute, removeAnyLinguisticsSpanTree]
  - path: document/src/main/java/com/yahoo/document/ArrayDataType.java
    symbols: [ArrayDataType, getNestedType]
  - path: document/src/main/java/com/yahoo/document/datatypes/Array.java
    symbols: [Array, values, fieldValueIterator, getDataType, clone]
  - path: document/src/main/java/com/yahoo/document/datatypes/StringFieldValue.java
    symbols: [StringFieldValue, toString, value]
  - path: vespajlib/src/main/java/com/yahoo/tensor/Tensor.java
    symbols: [Tensor, toString, toStandardString]
  - path: document/src/main/java/com/yahoo/document/Field.java
    symbols: [Field, getName]
---

# JoinExpression：遍历数组并以分隔符拼成一个字符串

## 先讲个场景

一篇文章有多个标签，客户端把它上传成字符串数组；搜索功能希望把这些标签当成一段文本，用空格或其他约定的字符隔开。模式里可以给原数组一个字段，给拼接文本一个字段。索引脚本在文本字段上读标签数组，写成 `join "分隔符"`，把它存入一个字符串值。原文数组里的标签没有被删掉，仍然可以按数组方式在文档中出现；只有这次表达式当前值变成了拼接结果，再由后面的输出节点交给所声明的字段。

这页的重点不是常规编程语言里把一个字符串数组直接连接起来，而是 **Vespa 字段值对象怎样进入这一操作**。类型检查只保证输入属于数组、输出是字符串，实际循环依赖元素对象的 `toString()`，分隔符会在有后继元素时插到两者之间。模式中的数组元素类型、文本的编码与分隔符本身的特殊字符，各自影响最终字符串。接下来用值流转、类型两向推断和可重现的小例子把范围划清。

## 一句话职责

`JoinExpression` 持有一条分隔符，依赖公共 `Expression` 入口：检查当前值是数组后，用 `fieldValueIterator` 顺序取出元素，将元素的字符串形式以分隔符串接，写回 `StringFieldValue`。它的 `setInputType` 拒绝不是 `ArrayDataType` 的输入并承诺输出 `DataType.STRING`，但集合里装的是什么，留给其他约束和值自身决定。

## 机制是什么

### 一条数组，新的字符串：原始位置不被写回

[`JoinExpression.doExecute`](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/JoinExpression.java#L42-L55)由三个对象推进：传入的 `input`、新建的 `StringBuilder output`、循环的 `Iterator<FieldValue> it`。get current 值先做运行时类型检查，非 `Array` 直接抛 `IllegalArgumentException`。每个 `it.next()` 被传入 `output.append(...)`；分隔符不在循环外统一追加，而是每次取出元素之后，看 `it.hasNext()`，有后继才 `append(delimiter)`。每次迭代先写元素、再看后继，末尾的最后一个元素不会因为进入循环就多得到一条尾巴。

最后调用 `context.setCurrentValue(new StringFieldValue(output.toString()))`。返回给调用者的不是原来的 `Array` 对象，而是一个字符串字段值。这个方法没有修改数组的 `values` 列表，没有写入原字段，也没有在这里调用分词、倒排或持久化。假如脚本后面只有另一个输出字段，它能读到当前值并写到目标；要保留的数组原文，仍然由输入侧原来的字段值持有。一个字段可以既作输入又被另一输出写回，那是否会改变原数组取决于管道中的写字段动作与适配器，而非 `join` 自己。

注意两个 `toString()` 的含义：`StringBuilder.toString()` 是关于已经拼好的输出缓冲；元素传给 `append` 时调用的是字段值对象自己的 `toString`。字符串元素的 [`StringFieldValue.toString()`](/D:/opensource-repos/vector/vespa/document/src/main/java/com/yahoo/document/datatypes/StringFieldValue.java#L420-L423)直接返回内部 `value`，不会因为来源带别的对象格式就替它多加引号。数值元素如 [`DoubleFieldValue`](/D:/opensource-repos/vector/vespa/document/src/main/java/com/yahoo/document/datatypes/DoubleFieldValue.java#L96-L99) 用字符串拼接形成十进制显示；它不是先强制投成 `StringFieldValue`。元素如 [`DoubleFieldValue`](/D:/opensource-repos/vector/vespa/document/src/main/java/com/yahoo/document/datatypes/DoubleFieldValue.java#L96-L99) 以该类的 `toString()` 显示存储值；它不是先被强制投成 `StringFieldValue`。容器或其他字段值也可能用类自身的 `toString()` 加括号、字段标记或省略号；这都不属于 `JoinExpression` 统一添加的格式，也不能仅从 Java 类型推断最终字符。

### 分隔符是配置，不参与对数组的切分

`delimiter` 是构造时传入的 `final String`，`getDelimiter()` 暴露出来。表达式本身是一个小对象，运行时使用同一个分隔符，不会根据输入内容自动挑逗号、空格或换行。`toString()` 将词项写为 `join` 加带引号的参数，并对引号等按 `StringUtilities.escape` 转义；`equals` 和 `hashCode` 也只关心分隔符，因此两个仅分隔符不同的串接规则不会相等。配置中的转义写法是表达式表示层的责任，实际 `delimiter` 值才决定运行时附加的字符；不能把文本反斜线也当成已经驻留在参数中的附加值。

分隔符可以是多个字符，也可以是空字符串。在代码路径上，`append(delimiter)` 并不因 delimiter 为空就跳过，但内核的调用仍可能发生，只不过没有新字符加入，逻辑结果可能直接连结元素字符串。同理，逗号值会不会成为额外可搜索分隔标记，要由下游怎样索引整个结果决定；本类只把字符加到字符串里。若用户写成 JSON 字符串样式，数组原来的元素先后顺序会保留在结果文本中，可是原先的数组层级、元素类型和字段值身份不会自动一起保留下来。

### 外侧类型管到数组边界，元素在运行时才被字符串化

`setInputType` 先把 `inputType` 交给 `super` 登记。`inputType == null` 时直接返回 null，不在此时要求一定是某套完整输入；获得非空类型后若不是 `ArrayDataType`，抛 `VerificationException`，消息亲自包含 `getName()`，否则返回 `DataType.STRING`。因此，集合最外层是数组是发布注释所表达的条件；一个普通字符串、数字或集合之间不同种类的数据对象，不等于数组的入口。不能把集合数组与另一个标量直接放进来便一律接受。

实际循环接受的是 `input instanceof Array`。一个对象可以声明 `ArrayDataType` 而运行时表现为不同 Java 对象，也可以在当前值经过转换之后变成对象类型不匹配。这种报错由 `doExecute` 的 `IllegalArgumentException` 发出；发布时已经报出的 `VerificationException` 是另一层。如果输入是参数没有解析实体的未知项或为空，公共 `Expression.execute` 会先处理这个问题，不一定走到本类运行时的判错分支。这是表达式与类型系统共同工作的结果，不能把所有错值归为一个固定异常。

元素是 `FieldValue` 才能由适配器正常的数组字段携带；收集器的 `Array` 有自己的 `fieldValueIterator()`。本类没有对 `ArrayDataType.getNestedType()` 做本地二次分派，所以数值、字符串或其他字段值只要形成了一个数组，都落在同样的追加循环。结果被当作不分元素的纯 `String` 类型；具体文本会不会成为单独词项，是后面的索引处理。这样实现的复用面较大，但源字段是不是带有某种类型而不能直接拼接，需要从值和索引策略看。

### 输出类型从 `setOutputType` 倒推，不猜具体输入

[`JoinExpression.setOutputType`](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/JoinExpression.java#L35-L39)调用基类的受保护重载：以 `DataType.STRING` 作为表达式产出，用传入的 `outputType` 作为下游所需，最后返回 `getInputType(context)`。注释明确说明，接受任何数组类型就无法据此倒推出具体是哪一种输入；这个方法也不去解析字符串中的数字或构造一个假的 `ArrayDataType`。前向方法能从数组得到字符串，后向方法在未知数组中停留。如果下游声明实际不是 String，基类检查在两侧实际值已知时能报告不匹配；对于未确定的输出，就留下空约束继续交给其他层计算。

这里的向后关系不表示字符串可以无损拆回数组。即使分隔符在某些数据中不出现，也不能因此从连接结果还原元素对象类型或起初有多少个元素；空字符串分隔时更没有通用分隔标志。源类型的兼容与返回 `getInputType` 是声明层工作，重复执行也不会在对象上保存一份反向结果。当外观看起来像 `join` 的枚举或折叠时，需要记得它不返回被保留的列表，它返回一个字符串值，上下文后来能拿到列表来源是模式里仍然有对应字段。


<figure class="wiki-viz" data-viz="vespa-join-array-loop" data-kind="step-machine" data-title="按顺序追加元素，只在仍有后继时追加分隔符"></figure>

## 数据结构长什么样

### 从字段数组到输出字符串，三份内容并存

模型用一个普通文档例子说明：标签字段为 [`Array`](/D:/opensource-repos/vector/vespa/document/src/main/java/com/yahoo/document/datatypes/Array.java#L28-L39) 的值，其中 `values` 是 `List<T>`；公开 `fieldValueIterator()` 返回该列表的迭代器。类本身实现了 `List<T>`，还有索引读取、克隆和强制清空等。`JoinExpression` 只通过字段值迭代器前进，不在循环里按索引调 `get`，因此不依赖具体实现提供的数值下标。在数据对象中，元素是 `FieldValue` 类型；它既可以由正常 String 类型承载，也可以在其显示逻辑或包装层上带来其他内容。数组中保留的是元素本身而非已经字符串串接的一份文字。

这些值在这条管道可关注的多个位置各有身份：`input` 是原集合引用，`output` 是局部 StringBuilder，迭代器只负责在这次枚举中前进。执行时，`builder` 将它内部的字符缓冲逐步延长，结束时只读取一次字符串给新的 `StringFieldValue` 构造参数。那个对象的 `value` 持有结果；`ExecutionContext.setCurrentValue` 只设置上下文引用。若输入的文档和输出来自两套适配器，原字段值可以被另一个输出表达式或另一个路径单独读取；若使用的是同文档适配器，某个映射输出名字相同也可能被重写，但本 `join` 自身不执行这种写入。

输入数组可以为空：迭代器直接 `hasNext()==false`，循环体一次也不执行，`output.toString()` 是空串，随后仍构造一个新的 `StringFieldValue` 并返回。这与根本没有输入值不同——`Expression.execute` 取决于 `requiresInput`，默认需要输入，当前值 null 时直接返回，不会进入 `doExecute` 产出空串字段。上下文里分别有“不能调用”和“调用了但循环没写任何字符”的情况。这说明源码用一个独立值对象来传达结果，而不是仅用按元素数判断的结果标记来暗示元素是否缺省。

### 三种关系：数组数据、元素值类型、外部约束

| 对象或条件 | 源码中观察的位置 | 读者要确认的区别 |
|---|---|---|
| 输入 `ArrayDataType` | 前向 `setInputType` | 外层数组；不是任意集合或者字符串 |
| 数组的嵌套类型 | `ArrayDataType.getNestedType()`；本类不再次分支 | 数字、String 或其他元素都沿一个循环 |
| 元素字符串 | 隐式调用 `toString()` | 不是把对象原始内存或数值二进制直接附加进去 |
| 输出 `String` | `setOutputType` 与 `new StringFieldValue(...)` | 结果类型固定，外部字段声明仍可能不匹配 |
| `delimiter` | 构造保持、运行追加 | 元素之间分开；空输入不会因此变成分隔符，末元素后不会多留 |
| 逐格后处理 | 另一个输出节点的 `setFieldValue` | 拼完结果出在哪、原文在哪由管道控制 |

`super.setInputType` 对类型做最具体的非空交叠，而 `JoinExpression` 额外在非空输入上要求 `ArrayDataType`，并且给定为数组时直接返回 `DataType.STRING`。如果数组元素类型为 Tensor，`TensorFieldValue.toString()` 可能包含类型前缀和格子字面形式；`Tensor` 本身也定义了标准字符串化的规则，RANK 零的空张量可以表示为 `{}`。这些是元素字段值按自身接口显示的文本，不是 `join` 会先转张量、计算、抽出某一格或裁掉类型。若希望更可控的文本，可选先 `to_string` 等表达式，但 `ToStringExpression` 使用的是 `String.valueOf(currentValue)`，调用的是对象的字符串接口，并不等于另行设计格式或执行识别器。该结果与构造 `StringFieldValue` 的转换是相连但不同的动作。

### 容器类型是入口约束，不是对字符串格式的要求

`ArrayDataType` 检查成功并不排除字符串中的括号、引号或已有分隔符。如果拼接的是由别的 `FieldValue` 提供的文本，那些文本的显示可能是原本 JSON 风格或数值格式。例如底层表示一个寄存器地址，转文本不代表字典词条自动稳定。模式里让文本字段进入倒排，真正会再经过分词与语言学配置；如果所有词元都以同一种保留，做的更多是对结果的格式验收。对做查询的开发者来说，看三种对象更容易辨别：原始元素的对象与其顺序，管道当前的新字符串，以及最终写在结果字段的那个字符串对象。第一个保持本次输入的值，后两个之间可以有后续转换与输出操作。

<figure class="wiki-viz" data-viz="vespa-join-value-diff" data-kind="state-diff" data-title="逐元素追加后的字符串与源数组分开持有"></figure>

## 怎么实现的

### 在解析器的语法位置形成一个具体表达式

[`IndexingParser.jj`](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/javacc/IndexingParser.jj#L747-L754)的 `joinExp()` 先读 `JOIN` 记号，再取一个 `string()`，调用 `new JoinExpression(val)`。因此，这个方言中的 `join` 参数本身是字符串规则提供的值，不是任意字段表达式。解析只决定表达式拥有什么分隔符，不读取运行文档。对象类的 `toString()` 又把词项格式化和转义，作用于另一个方向时同样是在编写表达式表示，不是把文档里的分隔符原样写出。

在脚本里，`input tags | join " " | lowercase` 这种形式的成员可各自发生值变换。`StatementExpression.doExecute` 会依次执行成员，前一步的字符串能接给后面的规范化类；`OutputExpression` 在链的最后才写输出字段。若把 `join` 放进 `ChoiceExpression` 的候选，一次输入首先从候选原值开始，前一个候选如果已有非空结果就可能不再试后面的，具体试哪些由 `ChoiceExpression` 控制。正文用户也可能把 `join` 与张量表达式里用于两张量运算的 `join` 混淆；虽然词名相同，前者属于索引语言类 `JoinExpression`，本页只讨论字段数组的拼接。

管线里某个已声明为数组的字段成为当前值后，`JoinExpression` 不向参数索要字段名。默认它的输入来自语句中 `InputExpression` 或上游数据；若某输入位置不带名，解析上下文可置默认字段名。它 `requiresInput()` 沿用 `Expression` 默认值，没有像独立算术节点那样改成 `false`。这一点解释了公共执行器的早退：先得确认本次要处理一个有输入的值，之后才查看当前对象确实是数组。字符串长度、有无空格、元素显示并非能省去入口情况的特殊路径，哪怕结果最终为空也一样。

### 类型验证与运行时对象检查各有证据

`JoinExpression.setInputType` 先调用 `super`，这是 `Expression` 的 `setInputType`。其中参数类型用来登记当前输入，按可赋值性结合已经求得的类型；如果输入非空但不兼容，会把冲突体现在类型层。`JoinExpression` 再检查 `ArrayDataType` 并要求在无输入信息时不拒绝；这是因为仅仅有对象声明约束、还不能确定它来自哪条语句，验证方法需要让其他源继续确定。结果是 `DataType.STRING`，并把它带给管道下一步。

`setOutputType` 的受保护重载在其基类里将实际产出与下游要求对比。输出可能是 `STRING` 本身，或类型足够相容；若下游约束与非空产出不相容，它会在验证路径上抛错。对于 `OutputExpression` 所在的目标字段，字段类型也会作为管道输出约束，在声明没有可赋值关系时显形。但本类从后端不猜输入的具体类型，所以对一个输入还没确定的数组，后向返回的可能是 `null` 或无更具体约束；不能借此当作它不屑于检查源。

直到真正执行，`doExecute` 才对值调 `getDataType().getName()` 并检查它是不是 `Array`。这一步不是重复前向的类型判断，因为方法也接受所有 `ArrayDataType` 的元素声明，且运行时可能是由不同文档适配器送来的对象。如果当前值为非数组对象，在没有匹配的静态信息时，仍可到此处报 `IllegalArgumentException`。早前 `Expression.execute` 对待输入的值为空则直接返回；它不是对非法对象的替代处理。错误发生在数组入口处，后面的迭代和输出构造尚未进行，因此不会留下一个半截的新字符串赋到上下文。

### 只有循环本身改变字符序列

`doExecute` 里的输出 `StringBuilder` 构造时不预置分隔符、内容或数组字面量开头。`getCurrentValue()` 先校验为 Array 后，`fieldValueIterator()` 提供一次遍历。迭代时每一步取一个元素，以 `append(Object)` 形式转向它的 `String` 结果。跟一般 Java 的 `String.join(delimiter, ...)` 不同，源码并不先获得全部字符串阵列，也不把 null 元素变成 `"null"` 的显式保护；它直接接受 `FieldValue` 迭代器的输出，并按 `Object` 的重载添加，哪类型返回什么文字由那个对象决定。

只有 `it.hasNext()` 为真才再追加 `delimiter`，这个 `hasNext` 用的是已取出当前元素的同一个 Iterator，并未重新数数组长度。于是零项时不添加，末项后不添加，中间每个间隙恰好一次。`append(delimiter)` 是空串也可以调用，并没有在输出上标记“不做”，只是没有字符变化。若 delimiter 自身包含“42”等内容，最终只看文本，存在与某一条原本的数值元素相同的字节序列不代表它是后来存的一个元素；反过来，元素自身含逗号也由元素字符串化决定，不会把该逗号重新识别为结构分隔符。两处都发生在普通字符串拼接，没有转义或转义撤销过程。

循环结束构造 `StringFieldValue`。这个新对象有自己的字段值，而非对 `StringBuilder` 的视图；即使 builder 局部销毁，最终字符串已取出。`context.setCurrentValue(...)` 让后续看到它。`JoinExpression` 因而不生成数组索引引用，不计算 hashCode 来指派桶，也不调用文件写接口；下一步如果是一个 `OutputExpression`，才由适配器写到目标字段或更新操作。若管道上下游发生值转换或输出字段类型错误，那是在这个值已经出现之后的其他逻辑，不是本类额外存了一份部分结果。

### 原数组与生成文本一起进入真实文档

用 `SimpleDocumentFieldValues` 看普通文档输入时，它可保存不同的 `input` 和 `output`，分别供 `getInputValue` 与 `setOutputValue` 使用。执行开始时上下文没有以数组外套直接替代整份文档。输入 `InputExpression` 返回数组到 `currentValue`，`join` 造一个独立符号值；`OutputExpression` 调 `setOutputValue(fieldName, currentValue, this)`。因此写入目标是否叫 tags 或由另一个名字承载，判断由字段输出那一环执行。若同目标有声明为其他类型，可能在验证或在现成适配器的字段写入中出现不匹配。本类只是规定产出的数据类型，不掌握所有字段存储的真实模式。

`DocumentScript.execute` 在实际调脚本前会对输入的字符串递归去掉 `SpanTrees.LINGUISTICS`，包括在数组中的字符串。这意味着，同一次输入的值被先去掉旧的注释，再由 `join` 提取显示文本；不把注释当附加到新结果上的新词元。若原字段里留有语言学信息，其数组元素还在原数组位置上，但它们在这一次执行上已按文档脚本的规则清理。输出字符串本来没有把元素的对象身份和 span 偏移搬过去，只保留转出的字符。是否后面再生成语言学注释取决于管道中实际配置的注释和分词节点，不靠 `join` 自动把每个源元素换成相应词元清单。


### 更新、空值和多余分隔符的不同来源

从 `FieldValuesFactory` 局部更新时，适配器在到达索引语言树前就决定了本次部分值；对普通更新可能产生一个临时文档输入或只含触达字段的局部量。`StatementExpression` 和 `ScriptExpression` 的输入可用性决定某些语句有无执行机会，所以一次不是完整更新的处理，并不保证每条 `join` 都看到了全部元素。若选中的语句确实拿到了一个空数组，`doExecute` 会生成空 `StringFieldValue` 并传播；只有在表达式公共入口没有输入值才是直接早退。这两种结果在你看到的后续里会分别变成空文本或没有新值，不能用同一判断把它们等同。

多个元素全为空字符串而分隔符是逗号时，两个元素之间仍然产生一个逗号；三个时是两个逗号。元素字符串自身已经首尾带空白，不会自动被 `join` 去掉，因为负责只是把显示文字插在一起。目标索引栏若正常分词，一个元素全空并不等于整个已连接串无逗号字符。假如用户逐条数组数据都自带分隔尾，依赖本类自动修掉会与实际不符；同样，分隔符只在相邻元素间，人家若期望每个元素后缀都必须出现，就需要另一个预处理而不是加长分隔符后仍然循环。

### 一次查询前值的派生，不是查询算子

这一表达式通常接在写入文档字段的路径上，索引一个能够被检索的字符串。查询侧若要把多个用户词合成搜索表达式，有查询构造、连接或相应搜索器的方式，不由 `JoinExpression` 直接接收 imported query 参数来决定。本页所讲数组来自文档字段值，结果给随后的索引或存储阶段使用。它们出现在仓库的同一个大索引语言模块下，不代表每种表达式都直接构造倒排词元、属性列或其他索引结构，不是每个 `joins` 的出现都意味着建索引；复合表达式和语法碰撞需要按类和方法归属区分。

为什么选择在文本字段上而不是直接修改数组元素，是因为索引通常取某种字段值进行派生。若把旧值留在原字段、把连接值做成字符串，则原数组还能按结构存取；某条读取会使用文本词元，另一条仍能看原子值。从工程角度，可把这两个字段当作不同物：元素值和文本从同一组数据派生，却都在文档里各有归属。其代价是多了字符串字段及可能的重复字符，若只用文本，部署就没有必要再给全部原数组配属性索引。

## 一次操作里数据怎么变

### 从一篇文档的标签到写出的一个字符串

1. **脚本装配固定分隔符。** 模式索引语句里的 `join` 在解析时得到这个字符串参数，并形成 `JoinExpression`；它既不依赖运行时标签数量，也不持有每次的数组或 builder。
2. **输入类型被验证。** 前向检查可知它是 `ArrayDataType`，因此把节点输出承诺为 String；真实的目标字段仍可把输出约束带回来。输入类型为空时，前向不借此报失败，后向没有多猜具体元素或数组元素类型。
3. **运行时取得当前值。** 输入路径给 `ExecutionContext` 一个可能来自完整文档或更新的值。公共执行先处理空值是否让需要输入的操作直接返回，有值则本次到达 `doExecute`；它不是 Array 时在入口抛异常，之后没有字符串被构造。
4. **逐个追加。** 迭代器按 `Array` 的 `fieldValueIterator` 顺序给出元素；每取一个就追加其显示形式，取完当前元素后，查同一个迭代器是否有下一个，有则再追加 delimiter。结果没有开头或末端填充，空数组不会触发循环。
5. **写回上下文并送到输出。** `setCurrentValue(new StringFieldValue(output.toString()))` 替代当前值，原数组是之前的引用。管道的后继读取字符串，输出节点才按配置写字段；若原文还给其他字段或摘要使用，这两类值各有适配后的位置。


对示意用两枚文字标签，第一初值 `values=[A,B]`、分隔符 `·`。迭代器第一轮读 A，因为还有 B 就追加 `·`；第二轮读 B，`hasNext()` 为假，之后循环结束，`currentValue` 变为字符串值 `A·B`。若没有元素，下一次结果为空文字；若初值为无值，公共入口根本未执行。文档里原来的数组仍由输入字段保留；实际输出是否另写原字段，取决于管道的输出名与底层对同一字段的写入。这个例子只解释已有值的文本关系，不猜测元素种类之外有隐含格式化。

<figure class="wiki-viz" data-viz="vespa-join-null-flow" data-kind="flow-chart" data-title="空输入、空数组与普通值走的边界"></figure>


### 单个值的局部更新与连接后输出

假设局部更新仅带目标字符串字段的赋值，临时输入的字段集合可能包含它、也可能不包含旧数组，要看更新适配器与 `[all]` 或子脚本如何选中。若条目实际执行却取得一个真正的 `StringFieldValue` 而非 Array，`doExecute` 就在入口守卫报错，这与类型声明是互补证据：输出侧是 String 并不使一个值为字符串就能作为数组拼接的源。如果取得的是数组，循环就按常规进行。上游另一个表达式已在 `currentValue` 里做了数组转换时，循环消费变换后的值；如果只是影响了别的变量或输出字段，直到被赋给当前值之前，本次输入并不自动变。

在写入端，`OutputExpression.doExecute` 只是调用字段适配器的写入；同样是 String 类型，放在普通输出、属性输出、摘要输出的完整数据路径并不由 `JoinExpression` 自己决定哪些列会生成。最终能查到哪类行为，是字段声明和源处理器、索引管理先后实现。这也界定为何本页展示数组变串：它没有“把结果追加到旧 target 字符串”的逻辑。若管道有两次 join 或两个分支并写，每次创建自己的字符串，底层验证如何对待同目标多次写入看 `IndexingValidation` 的规则，不由 `JoinExpression` 擅自定义合并时用什么分隔符。

## 关键取舍

### 用字段值显示协议连接，简单但并非专为 JSON 构造

遍历所有 `FieldValue`，不限制为某一种值类型，于是数字、字符串和某些对象都能复用相同拼接的代码。它依赖元素自身的字符串形式，这一点比提前全部强转字符串更少条件限制，却把括号、精确格式、类型标记交还给对象实现。使用者若需要稳定的输出协议，可以先用能明确转换的节点控制格式，再交给本类。这里没有通用的类型过滤器能纠正错误类型，也没有为每个元素加分别的 JSON 引号；这个取舍避免把一种自定义文本编码写死在整个引擎里。

### 用对象缓冲构造，不拆开原值也不移动元素

新 `StringBuilder` 与新的 `StringFieldValue` 让结果和源数组并存，而未借用数组内部列表或就地替换每个值。`JoinExpression` 不修改源数组，消耗的是逐个读取和一次结果组合。这样数组的后续存取、字段值身份和其他输出分支所需信息都保存得更清楚。代价是长元素和很多项会在新缓冲及结果对象中再占文字空间；调用的元素字符串显示也可能比原始字节值多形式标记。由使用者决定是否保留原始列表、是否需要那一份重复内容，没有把所有数组都裁成串。

### 不替空数组或空值决定业务占位

实际循环对空数组仍然造一个空串；缺值仍可被上层公共执行器直接跳过。两者没有用统一哨兵塞成 `"null"` 或一个特殊分隔符，这样调用者能分辨是否真的执行过。它不负责检查字段是不是必填，也不会为缺失值补零。若业务有一次联合必须把没有标签解释为空文本还是错误，可在模式设计或上层数据协议中约定；本类提供的是数组存在时的连接语义。重复分隔符有没有意义也不由它自行蚕食，从空元素和原字符串自带格式可以推出，而不是调用 `trim`、`replace` 来猜客户原意。

## 边界与常见误解

- **“`join` 只接受字符串数组。”** `setInputType` 只验 `ArrayDataType`，元素是 Tensor 或数字也满足外层分支，`doExecute` 接收所有 `Array`。是否会有合理文字由每个元素的 `toString()` 决定；不能将某种元素的字面误当作固定业务格式。
- **“分隔符会出现在开头结尾或空数组也含它。”** 源码先追加当前元素，再只在 `hasNext()` 为真时附加。只有相邻元素之间会多一个字符串 `delimiter`，零元素结果是空白字符串；空 delimiter 仍是一个合法参数。
- **“输入空数组等于输入没有值。”** 前者数组对象存在、迭代器没有项，`doExecute` 仍把空 `StringFieldValue` 当当前值。后者由公共入口返回，不执行 `doExecute`。再往上被跳过的语句也会影响有没有这种执行机会，但不能据此说空数组宕机。
- **“输出字符串意味着模式里任何目标字段都可用。”** `JoinExpression` 的输出承诺固定 String，管道到字段声明可能发现不匹配；那个验证不是拼后才检查。原始数组没被改动，输出字符串和数组是两个有各自 Java 类型与字段位置的值。
- **“元素已经按分词切好，连接后不会再分词。”** 这里只构造字符串，并无 `TokenizeExpression` 的动作；元素里的语言学 span 注释也不是输出的字符串元素。后续索引是否分词，由对应字段与表达式决定。
- **“保留数组或记录索引仅需几个句点。”** 字段别名、`attribute` 落点、SQL 的查询字段、纯文本字段的倒排与属性列是不同链路；本节点的目标是明确的一个字段值变化，不是多副本存储本身。

## 源码落点

| 源码 | 关键证据 | 作用 |
|---|---|---|
| [JoinExpression.java](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/JoinExpression.java#L18-L39) | `delimiter`、`setInputType`、`setOutputType` | 参数存储和类型约束 |
| [JoinExpression.java](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/JoinExpression.java#L42-L56) | `doExecute`、`append`、`hasNext`、`setCurrentValue` | 循环、插入分隔符和上下文输出 |
| [IndexingParser.jj](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/javacc/IndexingParser.jj#L747-L754) | `joinExp()`、`string()` | 字符串参数进入构造器 |
| [Expression.java](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/Expression.java#L250-L257) | `execute(ExecutionContext)` | 缺值入口、调用 `doExecute` |
| [OutputExpression.java](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/OutputExpression.java#L46-L49) | `doExecute` 写字段 | 当前字符串如何落点 |
| [Array.java](/D:/opensource-repos/vector/vespa/document/src/main/java/com/yahoo/document/datatypes/Array.java#L56-L59) | `fieldValueIterator` | 保持数组次序的枚举 |
| [StringFieldValue.java](/D:/opensource-repos/vector/vespa/document/src/main/java/com/yahoo/document/datatypes/StringFieldValue.java#L420-L423) | `toString()` 返回 `value` | 字符串显示无额外引号 |
| [DocumentScript.java](/D:/opensource-repos/vector/vespa/docprocs/src/main/java/com/yahoo/docprocs/indexing/DocumentScript.java#L61-L68) | 去注释后执行 | 执行前的输入整理 |

## 参考

- [Vespa 官方文档：索引语言](https://docs.vespa.ai/en/reference/advanced-indexing-language.html)：字段节中索引脚本、变换与输出语句的用法入口。
- [Vespa 官方文档：数组字段类型](https://docs.vespa.ai/en/reference/schemas/types.html)：数组字段与元素声明的类型语境；本页机制依据源码。
- [Java 平台文档：StringBuilder 与 Iterator](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/lang/StringBuilder.html)：追加对象的语义对照；Vespa 的 `Array.fieldValueIterator` 提供的是字段值迭代接口。

## 与主核 / AI 的关系

在检索文档进入存储前，这个节点把结构化数组转换成便于文本处理的字符串，比如把标签组合、把短文本聚合或给检索器提供一段可分析的文本。它不训练嵌入器，不计算语义相关性，也不生成最终模型回答。用多个标题、关键词或摘要素材串起来以后，其所生成文本还必须按照所属字段的索引规则建立词元通道、向量或摘要；连接本身把元素关系变成普通文字，若需要完整保留语义上对象的边界，应该单独设计分隔符和源字段。模型相关环节可以在这个已拼接字段之后发生，而非本表达式内置知识。对数据库内核做类比，这相当于在发射到属性或倒排之前做的一个确定的序列到字符串转换；可验证的边界在值和类型间，而不是搜索质量或模型输出质量。