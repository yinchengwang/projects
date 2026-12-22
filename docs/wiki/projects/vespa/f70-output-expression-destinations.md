---
project: vespa
feature: output-expression-destinations
title: IndexExpression 与 AttributeExpression：三个输出算子在落点前的统一写入
page_type: feature
schema_version: 2
refs:
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/OutputExpression.java
    symbols: [OutputExpression, doExecute, isMutating, getFieldName, setInputType, setOutputType, toString, OutputFieldNameExtractor]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/IndexExpression.java
    symbols: [IndexExpression, IndexExpression, equals]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/AttributeExpression.java
    symbols: [AttributeExpression, AttributeExpression, equals]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/SummaryExpression.java
    symbols: [SummaryExpression, SummaryExpression, equals]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/FieldValues.java
    symbols: [FieldValues, setOutputValue, getInputValue, isComplete]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java
    symbols: [ExecutionContext, setFieldValue, getFieldValue, getCurrentValue, setCurrentValue]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/SimpleDocumentFieldValues.java
    symbols: [SimpleDocumentFieldValues, setOutputValue, getFieldType, getFullOutput]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/StatementExpression.java
    symbols: [StatementExpression, setInputType, setOutputType, resolveForwards, resolveBackwards]
  - path: config-model/src/main/java/com/yahoo/schema/derived/IndexingScript.java
    symbols: [IndexingScript, FieldScanVisitor, addContentInOrder]
  - path: docprocs/src/main/java/com/yahoo/docprocs/indexing/IndexingProcessor.java
    symbols: [IndexingProcessor, processDocument, processUpdate]
---

# IndexExpression 与 AttributeExpression：三个输出算子在落点前的统一写入

## 先讲个场景

设想一个组件的库存记录，输入字段 `raw_stock` 是文本，运维脚本会先解析成数字，再同时希望给多数值筛选和返回端使用，还要提供一份可搜索的产品名。常见的写法是分开的语句，比如 `input raw_stock | to_int | attribute stock | summary stock`，另有 `input title | lowercase | index title_search | summary title_search`。配置作者看到 `index`、`attribute`、`summary` 三个不同关键字，很容易以为是一个分支开关：`IndexExpression` 去建倒排，`AttributeExpression` 去建列，`SummaryExpression` 去写摘要。真正阅读 `indexinglanguage` 后会发现，三个类只差名字和相等性判定；在 Feed 脚本执行时，它们分别把当前值交给同一个 `ExecutionContext.setFieldValue`，**写到的都是什么名字字段、当前值的类型是什么，才是这三个类在那一刻真正携带的差异**。

本页研究它们共同的落点前写入路径，和名字怎样进入配置派生与运行时适配器。上一页已用 `attribute` 作为观察例，这里也把它补成共同对象的对照，以免读者以为索引落点的实时刷新或摘要表的缓存逻辑发生在这三个类里。具体倒排建立、列格式和摘要存储将在后续机制里继续展开。

## 一句话职责

`IndexExpression`、`AttributeExpression`、`SummaryExpression` 都是 `OutputExpression` 的 `public final` 子类。它们用 `super("index", fieldName)` 等方式设置输出关键字与目标字段名，自身的运行行为继承父类；父类校验目标字段类型，执行 `setFieldValue(fieldName, getCurrentValue(), this)`，再由具体 `FieldValues` 适配器把值送入输出文档。倒排、属性列或摘要的物理存储并不由这些叶子类直接分配。

## 机制是什么

### 一个公共动作、三个输出关键字

在校验后的表达式树中，`OutputExpression` 有一个 `protected void doExecute(ExecutionContext context)`，方法体只有写入当前字段的调用。`ExecutionContext` 把它转发给适配器的 `setOutputValue`，携带 `expression` 参数供适配器区分节点类型及判断用途。三个子类都不重写 `doExecute`，因此所谓三种「脚本输出的落点」可先概括成**一次写入尝试上的不同字段名**；真正能产生三份后端数据的条件在于下游是否安排了对应字段的索引、属性或摘要角色，而不只是脚本里输入了对应关键字。一个字段也不是在所有引擎和存储形态里都默认三份存储，脚本没有凭空创造物理结构的能力。

### 当前值是第二件东西

`doExecute` 只读 `context.getCurrentValue()`，不修改它。父类 `isMutating()` 返回 `false`，即这个节点成功记录字段不视为改掉流水线的产物。这样 `input title | lowercase | index title | summary title | attribute title` 三个节点读到的当前值仍为同一小写字符串；第一个写入是否被适配器采用、后面的节点能否继续，按`setFieldValue` 的语义执行，而非自动把流水线归零。每个节点从 `context.getFieldValue` 取值只是别的算子的能力；这里没有从属性列再回读上一步输出这一额外动作。如果输入缺值，较早的 `input` 节点和后面的输出选择没走同一路径，不能跳过类型检查直接假定可以写入 null。

### 输出类型由目标字段表约束

`setInputType` 先向 `TypeContext` 查 `getFieldType(fieldName, this)`，再把它传给父类的类型检查。`setOutputType` 则要求实际输出赋值给下一个节点，同时向类型上下文查到本字段返回。`getInputType` 同样回查目标字段。也就是说正常的正向解析里，输出节点像一个带类型约束的链接：当前值必须可赋给该字段类型，它右边后继的要求也必须由这个字段或父类的返回类型满足。

### 公共超类不是任意三端共用的一张表

`AttributeExpression` 可让 `SDField` 在它的输出名上创建属性声明；`IndexExpression` 可让 `SDField.doesIndexing` 为真；`SummaryExpression` 可让 `doesSummarying` 为真。但三个查询由各自派生的步骤消费，倒排、列、摘要不是任何一个方法里同时建的三棵数据结构。`IndexingScript` 还会在所有输出节点里按目标字段名收集 `touchedFields`，若一个 `docfield` 没有被这些输出触及，可能产生 `input field | passthrough field` 的合成语句。它的作用是补齐普通文档拷贝，不是重建所有可能的后端。

<figure class="wiki-viz" data-viz="vespa-output-common-flow" data-kind="flow-chart" data-title="先记字段落点，再由后端配置决定存三份中的哪一份"></figure>

## 数据结构长什么样

`OutputExpression` 不接受后端工厂、列配置或评分对象，只持有 `private final String image` 与 `private final String fieldName`，外加父类解析时记下的 `DataType inputType`、`outputType`。构造器把 `"index"`、`"attribute"`、`"summary"` 和输出的字段名保存起来。三个子类在各自源文件里没有实例字段；构造器只调用父类，比较时在父类基础上再加 `instanceof` 区别。父类的 `fieldName` 仍是最终写入与查类型时的输入；其 `toString()` 也只拼 `image` 与字段显示成。

**`ExecutionContext` 的值区与输出区。** `getCurrentValue` / `setCurrentValue` 读写 `FieldValue currentValue`，而 `getFieldValue` / `setFieldValue` 读写 `FieldValues` 适配器里的字段值。`setFieldValue` 没有把值存到另一个同名字段 Map，它把 `this.fieldValues.setOutputValue(fieldName, fieldValue, expression)` 直接交出去。变量 Map、detectedLanguage / assignedLanguage 和多种缓存也在上下文里，但不是输出落点的键；不能把变量与文档字段当成同一个名字空间。

**`FieldValues` 是接口。** 它继承 `FieldTypes`，声明按名和按路径取得输入 `getInputValue`，按名写出的 `setOutputValue`，以及声明 `isComplete()`。一个实现可以提供完整的输入输出集，也可以只提供批处理时可用的一部分。若是普通文档的 `SimpleDocumentFieldValues`，它保存 `private final Document input` 与 `private final Document output`，读输入走`getInputValue`，写出则由 `setOutputValue` 找到目标字段并写到 `output`。其他实现可能将输入输出映射到不同的后端钩子；本页确认调用合约，不能把一个测试用或简化标配的 `SimpleDocumentFieldValues` 实现扩张成全生产路径唯一实现。

**`OutputFieldNameExtractor` 是遍历工具。** 它实现 `ObjectOperation` 与 `ObjectPredicate`，`check` 判断对象是否 `OutputExpression`，`execute` 向自己的 `ArrayList<String> outputFieldNames` 加入 `getFieldName()`。遍历后拿 `getOutputFieldNames` 可以得到出现过的字段名列表，但它不保留索引或摘要哪个到达的目标，也未也不需要像脚本扫描那样检查同名出现次数。`FieldScanVisitor` 也收集 `OutputExpression` 的字段名，不过它属于配置衍生脚本的扫描，目的在于未触碰字段的检查与补语句。

**类名与实例的差别。** `image` 由构造器给定，`fieldName` 可能是显式名字或解析器补上的默认名，运行期不再通过现有文档查字段来补全它。语法层对默认字段名的补充和名字转义在解析阶段，类型与写入分别在下游。`isMutating` 在父类固定返回 `false`，它回答的是是否改写值流；实际变化由 `currentValue` 与适配器输出判断，不能拿这个布尔量证明任何一次记录一定成功。

**同一个输出接口还携带表达式的身份。** 执行上下文可在 `setFieldValue` 里看到发起者是 `this`；在 `SimpleDocumentFieldValues` 的签名为 `(String, FieldValue, Expression)`。若是该简化适配器，第三项 `exp` 没有用在查找或判断上：下一步仍是按字段名定位，再写出字段值。这足以反驳三个叶子类在运行期必须靠适配器分支取得不同跳转方法的推断。另一些适配器可能检查第三项或作特定路由，这一点应由适配器源码确定，不能从本实现外推。`OutputExpression` 的构造参数和字段表也都很小：保留的是名字与算子种类，不是它的物理列、每个摘要类的裁剪规则或倒排 analyzer。把这些政策全部归到下游，才说明了为什么一个只有十余行的类能当三种输出的共同基类。



## 怎么实现的

### 1. 读取语法名字并建立叶子

`IndexingParser.jj` 把 `index` 等属性放在表达式选择分支，相关 `indexExp`、`attributeExp`、`summaryExp` 使用当前字段的 `defaultFieldName` 作为初值，若显式提供 `fieldName()` 就换为目标名字，然后交给对应构造器。构造时父类仅保存 `image`、`fieldName`；不会在当前文档字段上立即写值，也不会根据名字自动加 `attribute` 或 `summary` 两个其他节点。

### 2. 识别自己的相等属性

三个类的 `equals` 都先调 `super.equals(obj)`。父类检查参数是否为 `OutputExpression` 并对象字段名相等，子类再检查相同的运行类。这样一来两个 `IndexExpression("title")` 相等，`IndexExpression("title")` 与 `SummaryExpression("title")` 不相等。子类没有独立哈希常数；哈希走继承的实现，即类哈希与字段名哈希。输出操作字面量和目标字段名应当分开看，尤其不要只比较 `toString` 中出现 `summary title` 的头衔和结尾。

### 3. 名字用于类型解析

对节点执行`setInputType(inputType, context)` 时，目标字段类型求自 `TypeContext.getFieldType(fieldName, this)`，它经 `Expression.setInputType` 检查可赋值性。类型上下文由具体适配器或字段定义服务提供，不同适配器可以查同一个字段名并返回字段类型；这里没有把文档中的现成文本长度当作列类型。若以后发现类型的来源不等于后端实际列，需定位具体类型上下文的实现，不能从 `OutputExpression` 单独补判。

### 4. 反向解析拿到字段的要求类型

`setOutputType` 调父类，把实际输出与后继对 `requiredOutput` 的要求交给 `Expression.setOutputType`，再把 `context.getFieldType(fieldName, this)` 返回作为能向上游回转的字段类型。`getInputType` 也显式返回目标类型。于是这个节点的类型约束可由正向的输出类型验证与反向解析共同使用，它不只是一个执行后才看值的 hook。

### 5. 执行时只提一个字段值

`doExecute` 读取 `context.getCurrentValue()` 与 `this.fieldName`，调用 `context.setFieldValue`。`ExecutionContext` 立即把对应 `expression` 传给 `FieldValues.setOutputValue`。`OutputExpression` 没有调用某个专门的 `writeSummary`、`writeAttribute` 或 `addIndex` API。接口签名里的 `FieldValue` 仍是文档层的标示，若要远端入列，则转换与封装在适配器的背后。

### 6. 适配器决定记录和错误处理

拿`schema`里已有的字段名与完整输出文档作例，`SimpleDocumentFieldValues.setOutputValue` 先 `output.getField(name)`，若查不到抛出按文档类型说明哪位字段不存在的 `IllegalArgumentException`；找到就调用 `output.setFieldValue(field, fieldValue)`。因此一个叶子类表达的是「写这个名字」的意图，适配器决定如何找到可写的输出、使用哪种文档表示，以及值是否进入更深的后端队列。执行它时当前值不会因写入动作本身被替换，输出文档的字段记录则已有改动。

### 7. 配置派生依赖类型而不是字面量

`SDField.doesIndexing()` / `doesAttributing()` / `doesSummarying()` 分别对相应表达式类调 `containsExpression`。`IndexingScript.addContentInOrder` 将脚本转为配置文本，`FieldScanVisitor` 找到输出节点并收集名字；没被触及的 `docFields` 可生成 `InputExpression` 加 `PassthroughExpression` 的语句。把 `index` 改名为`attribute`会改变此字段处在哪一类后端派生声明中；仅输出到拥有该角色的名字也不等于所有写入都必然让每类后端分片重建。

验证目录中的 `StatementExpression.setInputType` 先正向 `resolveForwards` 再 `resolveBackwards`；`setOutputType` 反过来走。前者遍历节点并逐次传 `setInputType(type, context)`，随后 `assignOutputType`；后者逆序遍历节点调用 `setOutputType` 并 `assignInputType`。这个语句层的循环决定两种验证方向从何处发起；每个输出节点读目标字段并约束值，不独立调度整个脚本。

### 8. Docproc 是批处理包装，不是输出算子另写一套

`DocumentScript.execute` 先清掉输入字段上的语言学 SpanTree，再用 `FieldValuesFactory` 交给脚本执行。`IndexingProcessor.processDocument` 最终 `out.add(new DocumentPut(input, output))`，处理更新也调用另一个执行入口并补检查条件，收到删除则原样放入输出。它把处理后的操作交给后续管线，**不是此时在 `OutputExpression` 里持久化倒排或属性页**。这也标明这些类是进程内文档操作处理的一部分；线上不同存储副本上的最终可见顺序超出本页证明。

### 9. `index` 与 `attribute` 的目标名字不能相互预设

`index` 节点可写一个字符串或集合类型的字段；具体是否建倒排、按哪个配置索引由该字段的派生信息决定。数字 field 的 `attribute` 不只是「记住数字」的占位符，它关系到排序与列存储角色。拿 `SummaryExpression` 写 `index` 更容易混同：摘要落点名字相同，但只有摘要派生消费 `doesSummarying`，倒排字段仍应以索引侧的配置解释。实际效果以所选的存储与字段定义为边界，三个关键字的公共写入方法不使它们互操作。

### 10. `isMutating` 与执行顺序的约束

`isMutating` 在 `OutputExpression` 重写为 `false`。它说的是写字段不是改变值流，而不是没有副作用。`StatementExpression` 内相邻节点的当前值按文本流水线推进；`attribute` 之后若再 `index` 仍读到同一当前值，可以有几个写入节点落实名；要给另一个名字，可以通过 `input` 再开始一支，或用后续算子的规则处理。`setFieldValue` 是否保留既有输出字段取决于具体适配器。若用 `setOutputValue` 的同名重写记录，不能凭父类没有覆盖就断言新文档输出会保留先前写入的同一个名字。

### 11. 阶段分开：收集名字不是验后端

`OutputFieldNameExtractor` 是遍历结构时的工具，直接把输出节点名加进 `ArrayList`；`FieldScanVisitor` 在脚本生成配置时用 `touchedFields` 精细跳过无需合成的字段语句。这两处都不决定某个名字是否具有属性存储、索引属性或摘要设置。若配置验证出错，应先看 `getFieldType` 的上下文与服务，再看对应派生看到的是哪个节点类型；即使都是 `OutputExpression`，不能用一个后端验证通过替代对另一个字段角色的查核。

<figure class="wiki-viz" data-viz="vespa-output-order-machine" data-kind="sequence-diagram" data-title="执行上下文、表达式和适配器之间的写入顺序"></figure>

## 一次操作里数据怎么变

取一个整数输入 `raw_stock`，当前值是 `IntegerFieldValue(42)`，目标字段 `stock` 为整数，脚本包含 `input raw_stock | attribute stock | index stock | summary stock`。这三段只示意脚本子树可以包含三类输出，在本文只追踪流程，不把它们作为经实际 schema 验证的查询方案。若验证通过，以下顺序对应源码的调用关系，而非将不同后端逐个落地的时间顺序承诺。

1. **输入留下当前值**：`input` 把`raw_stock`读成当前值的对象。三个输出节点按脚本次序到达，`OutputExpression.isMutating` 为假，不把 42 变成新数字或清空当前值。
2. **属性节点写出**：`AttributeExpression.doExecute` 用 `this` 及自己的字段名调用 `context.setFieldValue`。传参是 `fieldName = stock`、`fieldValue = IntegerFieldValue(42)`；`ExecutionContext` 把这次尝试交给适配器。
3. **索引节点不解释存储格式**：`IndexExpression.doExecute` 同样是写入调用。如果这次选择的适配器是 `SimpleDocumentFieldValues`，目标字段存在时写入 42；若缺字段立即抛异常，后面通信不会因这个子类具体不同而改变错误对象。批处理器如何继续或返回处理错误，由外层 `IndexingProcessor` 及具体运行代码决定。
4. **摘要节点仍读当前值**：`summary` 不会到倒排搜索 42 再重建摘要，它继承执行仍取这次 `currentValue`。目标字段确实带摘要角色时，后续送出的文档可含相应摘要数据；至于是否建某种存储、以何压缩形式落盘，不在这几个类的调用栈内立即发生。
5. **收集与真实写出不同**：若要在执行前知道此脚本输出涉及哪些名字，`OutputFieldNameExtractor` 遍历对象树累加名字。字段名工具既不按属性或摘要分数组，也不会改执行上下文里的值。运行后拿到 `getFullOutput` 才检查当前适配器承接的写入结果。

同一值被三个节点多次引用，由文档值与这些目的字段类型决定副本如何表达；`fieldName` 不变时比较判定还会保留类差异。试把 `index` 从脚本删去，当前值序列仍不因有这个节点才推进，也不必从摘要节点反推出 `doesIndexing` 为真。删 `summary` 只表示不安排这个写字段的输出，不能推出原本的倒排被现场擦除。

## 关键取舍

**先写当前值，再按角色派生。** 三个叶子只调用同一接口，避免了每个知识后端都要在脚本解析器里复制一套同类算子；修改或单测一个输出行为时，可验证适配器的边界而不是给三处分发分别写实现。这也使错误只在配置或 adapter 才能区分，调试时必须顺着字段角色追到后端。

**类型名和输出名都写在表达式对象上。** `fieldName` 让校验查目标字段类型，而不是从输入形状猜测；`setOutputType` 又能把约束往上游传播。它换来更容易解析的数据流，但在不同 schema 中复用表达式时，如 `getFieldType` 来自上下文，字段名最终解释仍要跟文档类型配套。

**错误不留到「好像写过」。** `SimpleDocumentFieldValues.setOutputValue` 识别不出字段会抛，当前值本身未修改。引擎不会因为输出节点是 `isMutating=false` 就把缺字段、类型不符或适配器异常报告成成功。对于运行时数据形状意外变化，不能假定父类的类型校验帮每个物理格式自动兜底。

**工具收集与真正后端落盘不要混淆。** `OutputFieldNameExtractor` 的泛化使报告「会触碰哪些字段」很快，但不能回答「都存下来了吗」。这样做不减配置派生对命名、摘要或属性的关注，只把索引存储的决定留在具体角色以及消费者一侧。

## 边界与常见误解

- **相同脚本写同一个值不保证三份相同物理数据。** 例如字段在 schema 中本来是 `string`，能否作为 `attribute` 与 `index` 取决于支持及属性选项；摘要表也不是每个 `OutputExpression` 都默认落掉。三种叶子只是共同写到一个字段名，后端是否采用该值由衍生产物和适配器决定。不要把本页矩阵里的典型用途直接当「任何类型都能随意组合」的承诺。
- **表达式的 `image` 不是名字唯一标识。** 通过 `OutputExpression` 的公共父类看相同写入动作，到了调 `SDField.doesIndexing` 等查询时仍看具体子类。以 `toString` 保持可读的 `summary [default]`、`attribute price` 来对照源码是便捷的，但不能假设三个实例 equals 能相互替换。
- **不存在在 `doExecute` 中同步刷新列缓存的行为。** 从本页代码可以证明执行上下文在写适配器之前没对属性或倒排做内部查找。若使用中看到更新延迟、后台 Flush 或复制副本不同步，应到 Proton 和存储层追后续发布，而不是从 `OutputExpression` 的字段名读出一个提交点。
- **`setFieldValue` 的 expression 参数不是写入值。** 这里的 `this` 是节点，用来标示谁发起输出；字段值始终是单独传进来的 `FieldValue`。将两者写反或给每个输出类找一台独立后端，会误读这段执行契约。

<figure class="wiki-viz" data-viz="vespa-output-destination-matrix" data-kind="matrix-grid" data-title="索引、属性、摘要的脚本与配置落点对照"></figure>

## 源码落点

- [IndexExpression](D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/IndexExpression.java#L7-L16)、[AttributeExpression](D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/AttributeExpression.java#L7-L16)、[SummaryExpression](D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/SummaryExpression.java#L7-L16)：三份叶子实现与构造参数。
- [OutputExpression](D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/OutputExpression.java#L25-L95)：缓存的两个字段、父类查类型、唯一写入语句、输出名收集器。
- [FieldValues](D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/FieldValues.java#L12-L20) 和 [ExecutionContext](D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java#L64-L84)：输出值转交的接口，当前诱惑值与输出值存储的区别。
- [SimpleDocumentFieldValues](D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/SimpleDocumentFieldValues.java#L30-L78)：简化项目适配器的实际目标字段校验和写入。
- [IndexingScript.FieldScanVisitor](D:/opensource-repos/vector/vespa/config-model/src/main/java/com/yahoo/schema/derived/IndexingScript.java#L138-L161)：脚本触及输出字段的推导用途。
- [IndexingProcessor](D:/opensource-repos/vector/vespa/docprocs/src/main/java/com/yahoo/docprocs/indexing/IndexingProcessor.java#L152-L186)：批处理入口与处理后的 DocumentPut、DocumentUpdate 交给后继。

## 参考

- [Vespa 官方文档：Java 索引语言](https://docs.vespa.ai/en/reference/advanced-indexing-language.html)：索引语言表达式与 `index`、`attribute`、`summary` 的配置入口；写入实现以本页源码为准。
- [Vespa 官方文档：schema 的 document definition](https://docs.vespa.ai/en/reference/schemas/document.html)：字段定义、索引与属性选项的背景。本页对照的是当前源码的公共写入和派生读取，不把文档中的每个选项都列为 `OutputExpression` 的字段。
- [Java 平台文档：Object 对象与引用](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/lang/Object.html)：辅助理解对象身份；实际输出表达式比较语义仍以源码中的三个 `equals` 为准。

## 与主核 / AI 的关系

把一份归一文本写入多个目的，是某类 AI 文档平台的常见安排：同一文本可成为倒排来源、作为原始返回字段、或进入某模型的输入向量计算。本页可移植的不是 `IndexExpression` 的具体类名，而是**公共输出动作与消费方角色解耦**。若主核或检索服务要仿照它，宜让写操作明确给出字段名、值和当前处理上下文，再让后续规划器根据字段角色派生。向量算子的浮点转换、后端分片、返回预览的截断都不由这台公共写入小函数直接完成。也不要根据搜索里可见摘要推断所有字段已入倒排或可过滤；要验证资源是否实际存在，必须看存储侧配置与产物。读者设计一个多层索引管线时，先看这四个问题：当前值是什么，写到哪个名字，该适配器如何接收，消费者随后是什么；它们比三个 `final` 关键字更能帮助定位缺陷。
