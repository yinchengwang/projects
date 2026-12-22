---
project: vespa
feature: script-parser
title: ScriptParser：索引语言的解析入口与表达式树执行
page_type: feature
schema_version: 2
refs:
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/ScriptParser.java
    symbols: [ScriptParser, parseExpression, parseScript, parseStatement, FastCharStream, formatException, setDefaultFieldName]
  - path: indexinglanguage/src/main/javacc/IndexingParser.jj
    symbols: [script, statement, expression, nonChoiceExpression, math, new ScriptExpression, new StatementExpression, new ChoiceExpression, new CatExpression]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ScriptExpression.java
    symbols: [ScriptExpression, doExecute, doResolve, setInputType, isComplete, containsAtLeastOneInputFrom, newInstance]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/StatementExpression.java
    symbols: [StatementExpression, resolveForwards, resolveBackwards, doExecute, getInputFields, InputFieldNameExtractor]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/Expression.java
    symbols: [Expression, execute, resolve, doExecute, requiresInput, VerificationException, leastGeneralOf]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExpressionList.java
    symbols: [ExpressionList, expressions, get, iterator]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java
    symbols: [ExecutionContext, clear, setCurrentValue, setVariable, setFieldValue, isComplete, putCachedValue]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/OutputExpression.java
    symbols: [OutputExpression, doExecute, getFieldName, setInputType, OutputFieldNameExtractor]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/ScriptParserContext.java
    symbols: [ScriptParserContext, getInputStream, getLinguistcs, getAnnotatorConfig, getEmbedders, getDefaultFieldName]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ChoiceExpression.java
    symbols: [ChoiceExpression, doExecute, mostGeneralOf]
  - path: docprocs/src/main/java/com/yahoo/docprocs/indexing/IndexingProcessor.java
    symbols: [IndexingProcessor, processDocument, processUpdate, processRemove, FieldValuesFactory]
  - path: docprocs/src/main/java/com/yahoo/docprocs/indexing/ScriptManager.java
    symbols: [ScriptManager, createScriptsMap, parse, StatementExpression.newInstance, FULL]
  - path: docprocs/src/main/java/com/yahoo/docprocs/indexing/DocumentScript.java
    symbols: [DocumentScript, execute, resolve, InvalidInputException]
  - path: config-model/src/main/java/com/yahoo/schema/processing/IndexingValidation.java
    symbols: [IndexingValidation, MyConverter, shouldConvert, VerificationException]
---

# ScriptParser：索引语言的解析入口与表达式树执行

## 先讲个场景

一篇记录只有标题、正文与时间。应用希望正文可以搜索、标题也可被筛选，并且从正文的规范化结果派生出摘要；这些字段之间谁给谁供数，不能靠每个业务客户端各写一份数据清洗代码。应用把转换关系放进模式字段的索引语句。发布时，系统检查这句话是不是合法语法，字段存在不存在，管道里的值类型是否接得上；真正喂入文档时，再在一份文档上执行它。

读这页时，抓住一个区分：索引语言源码是文本，喂入的是文档。两者不是在同一个时刻被处理的。解析的输出是可复用的 Java 对象，里面有语句的列表、每句里的表达式列表，以及嵌套的分支和块。运行同一棵树不必重新认一遍字；执行也不是把几个字段全部算一遍，若只拿到一个字段的局部更新值，与这个字段无关的语句可以被跳过。下面沿源码走通这两个阶段，并分开看语法错误、类型错误和单篇文档的输入错误。

## 一句话职责

`ScriptParser` 把输入字符流交给生成的 `IndexingParser`，按入口返回 `Expression`、`StatementExpression` 或 `ScriptExpression`；它负责构造和解析这一层，不负责执行文档或保存索引结果。后面的三阶段分别是连接类型信息、在上下文中求值、检查并消费生成的文档操作。

## 机制是什么

### 一个类、一个共享的解析过程、三个入口

[`ScriptParser` 源码](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/ScriptParser.java)只有三个短公共入口。`parseExpression` 调 `parser.root()`，`parseScript` 调 `parser.script()`，`parseStatement` 调 `parser.statement()`。三者共用 `parse`：取 `context.getInputStream()`，构造 `IndexingParser`，将默认字段、语言学、注释配置、切块器、嵌入器、生成器和度量接收器注入 parser，再通过 `ParserMethod` 调用指定入口。返回类型的不同不是靠事后转换，而是由开始符号决定。

这份输入不是在解析时顺手调用外部模型。字符流只提供记号，初始化器把的是可调用的组件对象。一个未写输入字段名的 `index` 可借默认字段名补上下文；`embed` 收到的也是已经创建的嵌入组件引用。解析与执行之间因此存在一个稳定的对象边界：物化在树上的引用和参数，不会在每次喂入时根据别处的可变注册表重新解释这个词。

这里有两个外观相近但不相等的结果。`root()` 接受一句，结尾可有分号，再反复剥去只有一个子项的 `ExpressionList`；`statement()` 总是返回 `StatementExpression`，即使管道里只有一项；`script()` 返回装着多个 `StatementExpression` 的 `ScriptExpression`，块由外层花括号定界。空块能产生，但它不等同于一个任意字段入口都可接受的空转换。

### 脚本不是一个过程，不是一串副作用命令

[`IndexingParser.jj` 语法](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/javacc/IndexingParser.jj)的 `script()` 先读花括号，每读完 `statement()` 就 `lst.add(exp)`，各句之间用分号分开。`statement()` 则读一个表达式，`|` 后接下一个表达式，全部加入 `lst`，最后返回 `new StatementExpression(lst)`。也就是说，**花括号和分号切出语句，竖线切出语句内部的管道；一级列表与二级列表不可混看。**

`expression()` 用 `||` 组合多个 `nonChoiceExpression`，多于一个时才造 `ChoiceExpression`；`nonChoiceExpression()` 用点号串起 `math()`，多于一个时造 `CatExpression`；`math()` 先放一个操作数，再由加减乘除和取模的记号推进，最后让 `MathResolver` 处理算符优先关系。`math()` 和 `nonChoiceExpression()` 都只在需要时建节点，避免把简单的单子链包一层多余的对象。由此，改变树形的依据既是词法记号，也是生产规则中的组合位置，不能只看操作符像不像普通文本里的运算符。

`StatementExpression` 的转换后节点仍是一条值流。`CompositeExpression.toScriptBlock` 在展示条件、分支或遍历时应显示块的位置，把单独的表达式包进单语句的脚本、再加花括号；`ScriptExpression.toString()` 句后带分号，`StatementExpression.toString()` 成员以 ` | ` 相连。这是序列化文本的规则，不是又一个求值入口。调用测试便捷入口 `ScriptExpression.fromString` 也不代表生产喂入不用组件，它文档注明使用简单语言学以及会在使用时抛错的嵌入器映射，适合不涉及这些外部能力的表达式。

### 对象树先是一份结构，类型通常不在字面上

`ExpressionList<T>` 在构造时把传入的 `Iterable` 中每项加入 `expressions`。例如，`StatementExpression(List<Expression>)` 先用 `filterList` 剔空并拆开嵌套的普通语句，再用 `InputExpression.InputFieldNameExtractor` 搜集 `inputFields`，保存为只读列表；`ScriptExpression` 的父类参数是 `StatementExpression`，`StatementExpression` 的父类参数又是 `Expression`。这两个层次既决定怎样遍历，也决定输出出来的语法。

执行遵循“表达式都产出值仅表示接口约定”。`Expression.execute(ExecutionContext)` 先看 `requiresInput()`，若为真则拿 `currentValue`，值为空就直接返回，不调 `doExecute`；随后 `doExecute` 修改上下文，返回值也是 `currentValue`。所以某些语法上成立的链可以在空值上短路，不能把它推算成必然抛错。`ScriptExpression.doExecute` 在执行每句前把最初的 `input` 设为当前值，全部结束后也恢复它；与只在句首重设不同，`StatementExpression.doExecute` 直接顺序执行管道成员，后一项见的是前一项留下的当前值。

输出语法不是另一个执行框架，`OutputExpression.doExecute` 已经能代表它：把当前值赋给构造中给定的字段名。它不因 `isMutating()` 是 `false` 就没有写字段的副作用；这个标记讨论的是输出值是否与原值不同，供类型和转换使用。输出名决定目标，执行由 `ScriptExpression` 持有，真正写出时由适配器更新输出侧文档或形成更新，而不是直接覆盖输入文档的同一对象。

### 值从直觉一路接到具体位置

`ExecutionContext` 构造时接收 `FieldValues` 适配器，另有 `variables`、`cache`、`currentValue`，以及指定和检测到的 language。`execute(Expression)` 只检查非空后调用 `expression.execute(this)`。`setCurrentValue` 改流上的值；`setFieldValue` 改输出字段；`setVariable` 改本次上下文变量；`putCachedValue` 改缓存。这些状态通过同一上下文传下去，因此一个管道里的变换既可以是 `FieldValue` 的直接产出，也可以先在命名状态里留下一步所需的结果。

`clear()` 清空变量、检测语言和当前值，但**不清**缓存、显式指定语言、重索引标记、文档 id 与期限。源码注释把这个作用范围称作当前语句边界：检测语言在下一句可以重新发生，缓存却可复用，显式语言可以继续影响接下来的语句。上下文并非每次都靠解析生成；运行适配器负责 `getInputValue`、`setOutputValue` 与 `isComplete`，这正是完整文档与会跳过语句的部分更新行为不同的一层接口。

## 数据结构长什么样

### 从字符串到有型的树：两层复合列表

| 节点 | 存什么 | 怎样形成 | 怎样被使用 |
|---|---|---|---|
| `ScriptExpression` | `ExpressionList` 中的 `StatementExpression` 序列 | `script()` 累积语句并构造 | 逐句控制当前值，决定整篇结果 |
| `StatementExpression` | 成员 `Expression` 序列，另存 `inputFields` | `statement()` 累积管道成员并构造 | 顺序执行，做双向类型推导 |
| `ChoiceExpression` | `ExpressionList` 中的候选表达式 | `expression()` 在 `\|\|` 多于一项时构造 | 从原输入重新试候选，遇非空值就停 |
| `CatExpression` | 点号连接的表达式列表 | `nonChoiceExpression()` 在多于一项时构造 | 组合式表达式，不把点号当成算术加 |
| `OutputExpression` 子类 | `image`、`fieldName` | 各输出表达式识别来源与目标名 | 将当前值写向这个字段 |
| `Context` | 当前值、字段适配器、变量、缓存、语言、id 与时限 | 执行入口构造，或在适配器中传递 | 解析树通过它读取或更新状态 |

用一个占位字串说明形状；`body`、`title`、`meta` 是例子里的字段名，并非源码常量：

```text
input body | lowercase || input title | index title | attribute title
```

外层是一条语句，顶层是以 `||` 形成的选择节点；花括号另包一层脚本，无需为了编译或者执行给它们手工改类型。源码的 `InputExpression.FieldPathOptimizer` 还会对语句里可优化的字段路径做工作，`DocumentScript` 中每个脚本构造时 `expression.resolve(documentType)`；这一步是在已经拿到 `DocumentType` 的处理器里发生的。

### 类型是求出来的，不是存在记号里的

`Expression` 的 `inputType` 与 `outputType` 初始为空，一般在验证期间确定。`resolve(TypeContext)` 调 `doResolve`，`TypeContext` 持有字段类型表与 `variableTypes` 映射。`ScriptExpression.doResolve` 对每条语句调用 `context.resolve(exp)`。`StatementExpression.doResolve` 先向前推，再将输出赋回节点，再往回推，最后让类型上下文解析每条管道成员。`resolveForward` 让当前类型经过 `setInputType`、`assignOutputType`；`resolveBackwards` 则从已知输出倒过来调用 `setOutputType`、`assignInputType`，使能由下游确定上游输入的表达式获得类型。

赋值不是直接覆盖已经求出的类型：`assignInputType`/`assignOutputType` 调 `leastGeneralNonNullOf`，都非空时最终落到 `leastGeneralOf`。`mostGeneralOf` 与 `leastGeneralOf` 各自判断两种类型是否能互赋，若不能反而抛 `VerificationException`。所以写 `A | B` 不等于在运行时“先试 A 抛错再退到 B”：管道中 A 与 B 之间有真实的值传递和类型约束；`ChoiceExpression` 才保存一组带原输入的候选。`DocumentFieldTypes.getFieldType` 缺字段就抛验证错误，而运行期 `SimpleDocumentFieldValues.getInputValue` 捕住“路径未找到”并返回 `null`，两条路径是不同诊断机制。

### 复合列表把结构限制放进类型

`ScriptExpression` 的父类参数本来就是 `StatementExpression`，不能把一个裸的管道成员直接加到这种列表上。构造时收集到的管道成员在 `StatementExpression` 里，才有逐项执行和推导输入输出的实现。`ScriptExpression.setInputType` 调用每条语句并取最后一个非空返回值，类型不统一时再借 `getOutputType(context)` 返回约束；`setOutputType` 从最后一个语句倒推。这两种方法并未把所有成员机械压成普通表达式，而是沿着列表层级保存句子边界。真正跨句重置运行初值是 `doExecute` 的循环，而真正让一条管道里的步骤接续的是下一层。后续更新脚本在由字段值重建命令时，也保留了这套层次，所以在完整文档、局部字段和管道返回值之间能辨明各自承载的结构。

<figure class="wiki-viz" data-viz="vespa-parser-script-tree-machine" data-kind="step-machine" data-title="脚本由记号组装成嵌套表达式树"></figure>

## 怎么实现的

### 从公开发布到执行实例：解析树怎样进入处理器

[`IndexingOperation.fromStream`](/D:/opensource-repos/vector/vespa/config-model/src/main/java/com/yahoo/schema/fieldoperation/IndexingOperation.java#L42-L62)先把输入流装进 `ScriptParserContext`，多行入口用 `ScriptExpression.newInstance(config)`，单行入口用 `StatementExpression.newInstance(config)` 后再包成 `ScriptExpression`。它捕获的是索引语言自己的 `parser.ParseException`，转换成模式解析的异常并保留原因，最终 `apply` 交给 `SDField.setIndexingFromSchema`。因此第一道解析错误具有字段上下文，而不是把一整篇模式中的用户输入静默当成普通字符串。

运行侧由 [`IndexingProcessor`](/D:/opensource-repos/vector/vespa/docprocs/src/main/java/com/yahoo/docprocs/indexing/IndexingProcessor.java#L72-L97)持有 `ScriptManager`，经理从 `IlscriptsConfig` 构造 `documentFieldScripts`。`createScriptsMap` 每次读 `ilscript.content()` 一份语句文本，拿同一个 `parserContext` 设置新流，调用 `StatementExpression.newInstance`；捕获 `ParseException` 后抛 `IllegalArgumentException`，消息包含类型。同一个脚本会用于记录输入来自哪个字段、要求哪些字段、输出给哪个字段，并放入一个只输入到该字段的子脚本；同时把全部语句装为 `[all]` 全量脚本。二份视图共享已解析的语句对象还是重建整个文档树，源码各有区别：确立 `[all]` 入口用全列表，局部入口可以是 `new ScriptExpression(statement)`，也可把已有子脚本和当前语句加在一起再构造。

`DocumentScript` 在构造时把脚本与输入字段集合一起保存，并调用 `expression.resolve(documentType)`。对于每篇 `DocumentPut`，处理器用传入文档类型找脚本，有具体文档子类时将其按普通 `Document` 序列化再解析回来，再调 `script.execute(fieldValuesFactory, inputDocument, isReindexingOperation(input), deadline)`。没有脚本则返回原操作；有脚本且 `output == null` 则不出新操作；否则入队 `new DocumentPut(input, output)`。全量执行里 `FieldValuesFactory.newDocumentAdapter` 在没有更新标志时使用同一对象作输入和输出，因而写入可能反映在返回文档上；局部适配器则要另行观察。下面两层相扣，树的读取和文档的生成并不是同一个动作。

<figure class="wiki-viz" data-viz="vespa-parser-parse-feed-sequence" data-kind="sequence-diagram" data-title="解析一次，处理文档时复用同一脚本"></figure>

### 语法之后还有发布期语义验证

[`IndexingValidation.process`](/D:/opensource-repos/vector/vespa/config-model/src/main/java/com/yahoo/schema/processing/IndexingValidation.java#L33-L46)在 `schema.allConcreteFields()` 上取 `field.getIndexingScript()`，用 `TypeContext(new SchemaFieldTypes(schema))` 执行 `script.resolve(context)`，再遍历语句的转换器检查输出冲突。源码的 `MyConverter` 为 `OutputExpression` 记下目标字段名：同名已出现、当前这段赋值轨迹尚未见到同名写入，就抛出 “Attempting to assign conflicting values to field”。一旦扫描到 `isMutating` 为真，`prevNames.clear()`；后面的输出可以覆盖此次变换出的同名值，但不能在无变换的同一轨迹里承担两种来源。分支使用 `branch()` 复制当前集合，避免把另一分支中的输出错当作本分支里已经写入的值。

`VerificationException` 的捕获位置在字段处理层，经 `fail(schema, field, …)` 报错。这里需要区分几个实际阶段：字符流/parser 的 `ParseException` 说明文字没有形成合法表达式；`TypeContext` 与 `DocumentFieldTypes` 的 `VerificationException` 说明不能基于声明组成一致的值流；运行上下文里输入字段为空可以先返回 `null`；`SimpleDocumentFieldValues.setOutputValue` 找不到输出字段时抛 `IllegalArgumentException`；脚本读到坏值则进一步可由 `InvalidInputException` 或具体表达式抛错。发布期解析错是三者的第一道，但不是“所有运行输入错都被发布期预知”；输入只到了某个字段也不等于所有表达式都必须对其可见。

`StatementExpression.setInputType` 用当前已知输入正向算输出，再做反向计算；`setOutputType` 反过来开始。输出表达式把自身目标名的声明类型作为约束，而 `SimpleDocumentFieldValues.getFieldType` 按输入文档类型的字段路径返回类型，缺路径时转成验证异常。处理文档前的类型表检查与真收到字段值时的类型值问题，调用的是不同接口。因而一页说明“喂入期类型错”时得标明是哪一类：检查阶段或运行阶段、节点类型约束或具体输入的值适配，不把它们说成没有分别的一道报错。

<figure class="wiki-viz" data-viz="vespa-parser-error-branches" data-kind="flow-chart" data-title="解析、校验和喂入分别在哪个边界失败"></figure>

### 执行入口是策略，推进的还有时间和文档身份

[`Expression.execute`](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/Expression.java#L195-L257)的几个重载并不是每一个都新造同一套状态。给定 `Document`、`FieldValuesFactory`、是否重索引及期限时，取 `factory.asFieldValues(doc)` 创建适配器，再构造 `ExecutionContext(adapter)`，设置 `doc.getId()`；两种标志分别转给 `setReindexingOperation` 与 `setDeadline`。`DocumentFieldValues` 的默认 `isComplete` 是 `true`，因此这类完整输入不进入空字段跳句的逻辑。`execute(FieldValue)` 则只把原始值放入当前值，没有字段适配器，输出表达式若能工作仍需由所用结构和方法路径提供相应上下文，不能把简写入口当成可任意写文档的入口。

`DocumentScript.execute` 先检字段归它管的范围，再扫普通字段、数组、加权集、映射中的 `StringFieldValue`，去掉 `SpanTrees.LINGUISTICS`。这发生在执行转换前，防止喂入端带来的语言学注释直接当作新索引内容。更新同时走 `FieldValuesFactory.asFieldValues(DocumentUpdate)`：完整字段值更新先应用到临时完整文档，纯局部值更新取相关 `UpdateFieldValues`，最终还有整合这些更新的完整条目。局部更新构造了 `PartialBuilder` 并把原本的 `ValueUpdate` 保存起来，不只是一份任意残缺的 `Document`。执行后经 `FieldUpdateFieldValues.getOutput` 根据改过的字段构建更新的 `ValueUpdate`，没有更新可交就返回 `null`。同一处理器送入树的并非只有全量填充。

`IndexingProcessor.process` 对整批操作先算 `deadline`，普通 `DocumentPut`/`DocumentUpdate` 分流，`DocumentRemove` 原样留下。捕获 `InvalidInputException`、`OverloadException`、`TimeoutException` 后分别返回带原因的 `Progress.INVALID_INPUT`、`Progress.OVERLOAD`、`Progress.TIMEOUT`，此时未走到清空并替换原列表那一步。若处理完，才把 `out` 交给 `proc`。更新后还会把条件复制回输出，条件不属于改写掉的字段值。这里的失败处理解释为什么不能把执行器描述成“输入缺失时直接丢文档”；缺失值与拒绝处理、超限未形成输出分别由不同层次决定。

### 为什么脚本能看部分字段，以及跳的是什么

`ScriptExpression.doExecute` 的循环第一个条件就是 `context.isComplete()`。完整上下文全执行；局部时，看 `statement.getInputFields()` 是否为空，或者经 `containsAtLeastOneInputFrom` 发现上下文中至少一个语句涉及字段实际非空，才重新设回初值并执行。语句构造期间抽取的字段名别于运行时取值；更新字段本身这个局部适配器可能设计为检查写入触发的语句。用来说明这一设计时可以想象“标题改了但正文没带”，正则化正文、写入正文派生摘要的语句无需为这张更新执行；可为来源标题触发的语句则因该来源可用而参与。具体执行由适配器、语句的字段集合和值共同决定，字符串相似不是判据。

有些语句不依赖输入也能执行，有些需要输入但当前没有值，`Expression` 的公共 `execute` 对后者直接返回而不调 `doExecute`。但 `requiresInput` 不代表一定负责取数，一个会查字段的表达式可以自行声明输入要求。另一个容易忽略的细节是 `ScriptExpression.isMutating` 只看最后一条语句的标记，并非“脚本中任意成员是变换”。`StatementExpression.isMutating` 却对成员用 `anyMatch`。这是源码的不同检索口径，不能把它们混成一个全树递归谓词后拿来复核验证规则。

### 解析错误为什么能带原始位置

`ScriptParser.parse` 在 `FastCharStream` 上调用 parser。`ParseException` 抛出时若流是 `FastCharStream`，会执行 `((FastCharStream)input).formatException(e.getMessage())`，即用快速流的能力重新排版错误消息；再次以索引语言的 `ParseException` 抛出。这条分支只看流是不是 `FastCharStream`，不是根据错误字符串里有没有某个字段名来判断。`finally` 检查 `parser.token` 及其下一个记号，有下一个就把 `token.next.image.length()` 回退到输入流。解析失败不能当成成功地把输入全读完；回退和 `backup` 是流的契约，源码也没有同时跟踪输入的绝对字节偏移。

默认字段名、词表与操作员记号、解析语义彼此有分工。词法固定识别 `lowercase`、`embed`、`to_tensor` 等词，是否可用涉及可注册的组件；某些符号只在一个上下文有意义，类型和字段声明仍由验证结合文档模型处理。例如 `embed_short` 若作为未支持的组件标识出现，其字母构成看起来像标识符不意味着有一个内置函数实现。可以把这张生成器生成的树看成编译型解释器的数据结构；它没有为每条索引语言语句生成机器码，却将词法、优先级分析和声明期检查放在喂入之前。执行仍有条件、空值、动态输入以及外部能力，故这些缓存或预解析的对象不是结果缓存，也不会自动使已经索引的文档换成另一份脚本生成的索引。

### 一个局部更新从旧文档到新命令

假设原来有标题与正文，局部更新只带标题。`FieldValuesFactory` 先按更新类型生成相关适配器：普通字段的赋值若属于完整值赋值，则进入临时完整文档；纯局部操作另保留 `PartialBuilder`，还需要脚本的入口类型。处理器的 `input` 仍然是命令对象上的 id 与类型，临时状态在适配器里，并不表示网络收到了一整篇替代文档。`DocumentScript` 验证此次触及的字段属于自己的声明、校检更新形态并移除旧语言学 span 树，再调用脚本执行；局部适配器中可用于判定输入值的字段不一定包含所有全文背景。完整写入的路径不会跳过语句，输入输出还能是同一 `Document` 对象；最终观察的结果是适配器返回的文档或从改写字段构建的 `DocumentUpdate`。

若该脚本还声明了从正文算出的摘要，这次没有正文可选触发时，不能为了凑出查询预期的摘要而对就地的临时文档伪造正文。若脚本有脱落字段的假设，却在转发中漂移到不该被更新的字段集合，发布期字段检查和运行期声明校验提供的是互补的保护。若命令构造阶段就遇到非法更新形态，异常可能在执行脚本成员前发生，因而不存在“全脚本先执行再校验”的次序。时间同样深入这一链路：局部适配器保留文档 id 与操作 deadline，脚本和外部组件见到它们，一条消息的时间预算不会因为把数据搬到另一层就重置。超时、非法输入与过载因此在批处理返回时有分开的进度位，而不只是检查结果是不是空。

### 基于一个场景：先验证，再把脚本用于真实值

对一个需要 `body` 作为输入、可能写入摘要的应用，最早应先让字段声明与 `resolve` 走的类型表对得上，后由文档散文里的 `||` 和 `;` 把真正的分支与独立语句写清楚。在用 `fromString` 做不涉及嵌入器的单元检查时，它用静态测试组件；生产装配改由 `ScriptManager` 从发布配置拿脚本、把每条的输入输出归属与文档类型交给 `DocumentScript`，再将更新实际收到的字段值放在上下文里。若发布时看见的是解析异常，就查定界符、操作符与当前语言词表；若解析通过却失败在字段约束，就检查模式字段和目标名以及整个管道的输入输出求值；若已经进入喂入却失败，再看值是否存在、是不是这一脚本声明的输入、更新类型和时限。这三条线索来自三个不同的检查点，比把所有问题都归到一次“脚本解析”更能解释实际行为。

## 一次操作里数据怎么变

### 从文本和组件到下一次文档改写

1. **组装解析上下文。** 调用方给 `ScriptParserContext` 放入 `CharStream`；若作为模式操作，`IndexingOperation` 先放模式解析器传来的流，若作为运行配置，经理在同一个上下文上换入下一条语句的 `IndexingInput`。嵌入器、语言学、注释上限及度量接收器在这一步已经不是待解析的文本。
2. **按入口归约。** 生成器在读字符时形成词元，遇到 `|` 产出管道成员，`;` 把上一条语句加入脚本，外层 `{}` 收整块。操作符所在位置决定组合成 `CatExpression`、算术或 `ChoiceExpression`，决定列表长度是否值得建节点；最后返回三类 Java 表达式之一。解析失败要经过位置格式化和输入回退，发布途径可把异常包成带字段的 `IllegalArgumentException`。
3. **建立字段和类型约束。** `StatementExpression` 从构造时留下的 `inputFields` 等结构配合 `DocumentType` 等信息进行解析；`DocumentScript` 对运行用到的脚本调 `resolve(documentType)`；`IndexingValidation` 用模式实际字段表检查。`Expression` 的类型字段随传值方向求最具体的兼容类型，`TypeContext` 的变量类型也被引用。不能兼容或输出名冲突在交给真实文档前就被指出。
4. **选择完整或局部入口。** `IndexingProcessor` 见 `DocumentPut` 创建适配器并设文档 id；见 `DocumentUpdate` 则用 `asFieldValues` 拆分并保留对应的更新构造方式。在 `DocumentScript` 检查字段、脚手架约束、去注释之前，许可证式放行已有脚本的检查并未让任意更新在此阶段任意写全部输入字段。
5. **沿树推进当前值。** `ScriptExpression` 将初值设入上下文，逐语句推进；局部路径可据涉及的字段是否存在跳过。单条管道把值交给后一成员；`OutputExpression` 把当时的值交到适配器的字段写入。选择节点每次以原始输入试候选，第一个非空产出就停止；嵌套的脚本可重新设定自己的初值。这改变了当前值、输出字段和变量，输入与输出不当然互为同一对象。
6. **收拢命令并处理异常。** 完整执行返回输入适配器的输出文档；局部更新整理为输出更新，条件再附回去。`IndexingProcessor` 在结构转换和批处理阶段捕获专有异常，将结果作为整批状态交回；完成则清空输入操作表并装入产物。一个成功执行不等于原请求已被某个外部存储确认，这一步只是文档处理链的一个环节。

<figure class="wiki-viz" data-viz="vespa-parser-execution-state" data-kind="state-diff" data-title="从一条局部变更到指定输出适配器"></figure>

用上文的占位规则观察一个不依赖嵌入器的小例子：完整喂入带 `body="A"` 与 `title="T"`，先在一个脚本里由输入选出一个清单值；后面的索引或无变换输出把清单值写到模式声明的目标，而某条读取标题的语句按该字段的可用范围进入。只更新 `title` 时，没有正文的局部上下文不必给 `body` 虚构值；`inputFields` 为空或多个`InputExpression` 在场时，仍需看对应适配器有没有被触发。若最终没有字段产出更新，处理器的 `processUpdate` 不入队输出；若从 `body` 执行到 `embed` 遇到无效输入、超载或超出时间，返回的是对应进度，不当作插件已写出半份结果。

## 关键取舍

### 先解析并校验成可共享的树，而不是每批重新解释

三个静态入口共享构造语法器、预载组件参数、错误格式化与流回退。每个对象拥有自己的列表，解析后成为独立于输入的中间表示；`ScriptManager` 也能按语句的输入、输出字段派生只含相关语句的脚本。这减少了喂入时重新识别字面量和字段归属的工作。代价是对象和组件引用的生命周期与配置绑定，公开的 `fromString` 能用于测试但不能代替运行时注入。重置上下文也不清缓存，说明“无状态解释器”不贴切。

### 双向求类型，而非顺着管道一次推断

顺着管道只能从已写出的值推出后面，而表达式和输出字段的声明常允许反过来确定前面的输入。`StatementExpression` 确实正向、逆向都尝试，并用明确的兼容关系收束。代价是实现验证时，错误优先指到哪一个节点取决于已知信息沿哪条方向走到；调用方若不理解最一般/最具体类型的区别，就会把一个看似缺少类型的中间节点判成没被检查。

### 单脚本足够描述数据流，但可跳过不是只靠字段名

当语句从多个来源输入、输出虽有固定名字却不能消除数据流里各来源的差别，`ScriptExpression` 用一次完整初值与逐句重设保护上下文。它既有独立句又有可能相互产生的值，因此局部更新适合按声明的输入字段筛句。代价是不能仅凭字符串里出现某个字段名，就推导整个批次的运行次数或每篇文档的代价；外部组件、时限、值本身与适配器都会影响。此处 Code 中的 `containsAtLeastOneInputFrom` 检查的是输入字段是否有值，未采用“按恰好一个输入确定执行路径”的简化。

### 出错留在正确边界

发布期要尽快拦住读不懂的文本或不能接的价值流；运行期还要接受可变输入、外部调用成本与取消。处理器对不同失败给不同进度、脚本对无值采用返回空和节点条件，更新还需保留条件在最终提交上。这些区分比笼统的异常处理更利于诊断，但并不意味着每次坏输入都能在最早的解析阶段证明，也不意味着空返回等同删除。边界正确比声称所有错误只有一种发生时间更重要。

## 边界与常见误解

- **“解析成功代表脚本类型和字段都正确。”** 不成立。`IndexingParser` 认语言并构树；字段与赋值的验证是独立的 `resolve`/`TypeContext` 检查，在 `DocumentScript` 和 `IndexingValidation` 中可见，实际运行值还可出现问题。
- **“`;`、`|` 与 `||` 都只是分隔符。”** 前者区分 `ScriptExpression` 的语句，中者造一条 `StatementExpression` 的管道，后者在同一个运算位置形成按原输入依次试验的 `ChoiceExpression`。点号位置又形成另一种节点。不能只根据分号换不换行来理解求值。
- **“有脚本就重新跑全部字段。”** 只有 `isComplete()` 为真或当前语句涉及的空/非空字段条件合适才执行，源码在 `ScriptExpression.doExecute` 明确写出了跳过分支。未经局部更新适配器与完整喂入的上下文，不能互相套结论。
- **“空块/空值表示删除文档或写零。”** 解析器可构造空 `ScriptExpression`，运行中输出为空可表示未产生新操作，`processUpdate` 有空返回就不入队；它没有把空值转换成删除命令的语句。零张量、数值零又与空值不同。
- **“`fromString` 和机器可用的脚本完全等价。”** 测试工厂使用 `SimpleLinguistics` 与 `Embedder.throwsOnUse` 等默认物，生产路径有配置与注册的嵌入器、语言学等资源，应选对应构造入口；不接受外部组件的测试方式不是生产降级。
- **“脚本是命令序列，只是生成表达式对象作为别名。”** 返回的是可求值的 `Expression` 树，包括选择、嵌套块与算术组合；解析之后的偏移、表达式树与一次运行的上下文各自不同。改一个文档不表示脚本会跟着改，改应用脚本也不会自动重算现有全部索引。

## 源码落点

| 源码 | 具体证据 | 对应机制 |
|---|---|---|
| [ScriptParser.java](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/ScriptParser.java) #L18-L66 | `parseExpression`、`parseScript`、`parseStatement`、`formatException`、`backup` | 三个公开入口与错误处理 |
| [IndexingParser.jj](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/javacc/IndexingParser.jj) #L343-L395 | `script()`、`statement()`、`expression()`、`nonChoiceExpression()` | 语法、组合层次和节点创建 |
| [ScriptExpression.java](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ScriptExpression.java) #L85-L103 | `doExecute`、`isComplete`、`containsAtLeastOneInputFrom` | 语句流、当前值保护与局部跳句 |
| [StatementExpression.java](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/StatementExpression.java) #L80-L132 | `resolveForwards`、`resolveBackwards`、`doExecute` | 管道求值及类型双向解析 |
| [ExecutionContext.java](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java) #L143-L158 | `clear()` 的逐项清除 | 字段、变量、语言、缓存和期限的边界 |
| [IndexingProcessor.java](/D:/opensource-repos/vector/vespa/docprocs/src/main/java/com/yahoo/docprocs/indexing/IndexingProcessor.java) #L99-L190 | `process`、`processDocument`、`processUpdate`、`processRemove` | 运行的命令类型、进度和输出 |
| [ScriptManager.java](/D:/opensource-repos/vector/vespa/docprocs/src/main/java/com/yahoo/docprocs/indexing/ScriptManager.java) #L84-L155 | `createScriptsMap`、`parse` 与全量、子脚本构造 | 从发下去的脚本文本转成可执行对象 |
| [DocumentScript.java](/D:/opensource-repos/vector/vespa/docprocs/src/main/java/com/yahoo/docprocs/indexing/DocumentScript.java) #L50-L93 | 构造 `resolve`、普通执行、更新前置检查 | 文档范围及更新转换 |

## 参考

- [Vespa 官方文档：索引语言](https://docs.vespa.ai/en/reference/advanced-indexing-language.html)：语言运营者视角的函数、语句与表达规则；本页行为以所读源码实现为准。
- [Vespa 官方文档：文档字段](https://docs.vespa.ai/en/reference/schemas/document.html)：索引意外操作的发布与这些字段间关系，可结合本页模式验证部分阅读。
- 源码索引语言模块自述为解释器，实际组成包括独立的中置语法、表达式树和文档适配器。回头看本页任意一个标识符，可沿上表定位到完整的入口、声明与调用链。

## 与主核 / AI 的关系

这是查库之前的一次文档内容处理，位于 `docprocs` 的 `IndexingProcessor` 与共享的索引语言库之间。它消费客户端提交的字段值，可能调用部署的嵌入器，产出携带派生字段的文档或更新，随后才由其他处理器、存储和索引层消费。`ScriptParser` 本身不改汉明图、不计算查询相关性，也不调用大模型决定查询结果；它把人工智能组件产生或处理的数据与其他字段的派生规则连接起来。对做检索增强的工程，如果向量用 `embed` 写入、原来的文本用 `tokenize` 写入，两个路径可以共享解析与上下文，却也不为了一个字段变化而盲目运行另一个字段的昂贵变换。