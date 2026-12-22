---
project: vespa
feature: execution-context
title: ExecutionContext：脚本执行上下文与变量传递
page_type: feature
schema_version: 2
refs:
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java
    symbols: [ExecutionContext, variables, fieldValues, currentValue, cache, getVariable, setVariable, getCurrentValue, setCurrentValue, clear, getLanguage, resolveLanguage, getDeadline, isReindexingOperation, isComplete]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/SetVarExpression.java
    symbols: [SetVarExpression, doExecute, setInputType, setOutputType]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/GetVarExpression.java
    symbols: [GetVarExpression, doExecute, requiresInput, setInputType]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ClearStateExpression.java
    symbols: [ClearStateExpression, doExecute, requiresInput]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ScriptExpression.java
    symbols: [ScriptExpression, doExecute]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/StatementExpression.java
    symbols: [StatementExpression, doExecute]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/Expression.java
    symbols: [Expression, execute]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/FieldValuesFactory.java
    symbols: [FieldValuesFactory, asFieldValues]
---

# ExecutionContext：脚本执行上下文与变量传递

## 先讲个场景

一个索引脚本里，字段 `title` 先被算出几个值，后面的语句还要再拿来用；或者前一句把 `title` 存进变量 `t`，后一句用 `get_var t` 取回来做拼接。索引语言的写法是 `input title | set_var t` 与 `get_var t | echo` 这样的语句，而它们之间靠什么把值传下去？不是临时变量，也不是脚本自身——脚本的表达式树对所有文档是同一棵、从不改。真正逐文档变化的是 `ExecutionContext`：它由 `Expression.execute(...)` 在每篇文档处理时新建一个，往里放 `FieldValues` 适配器、当前值 `currentValue`、按名寻址的 `variables` 表、语言标记、缓存与截止时间；每个算子从 `context.getCurrentValue()` 拿输入、用 `context.setCurrentValue(...)` 留下输出，`SetVarExpression` 把当时的值 `context.setVariable(varName, value)` 存到表里，`GetVarExpression` 则反过来调用 `context.getVariable` 取出。这页讲的就是这个上下文里有什么、怎么在一条脚本的各语句之间传值、以及它为什么每文档一份。

索引语言里，一个字段的索引方式由一行语句声明，多个字段的声明放进同一段花括号脚本，按分号分隔。语句之间既可能是完全独立的字段各自建索引，也可能后一句要消费前一句算出的中间结果。比如把小写后的标题留在变量里、后一句再拿它拼摘要，或者先算出某个字段值再分别交给下游语句。要支持这种「先说一句、后面再用」的写法，求值器必须提供按名存取的临时存储与跨语句的当前值交接，这正是执行上下文存在的理由。另外，喂入的文档可能来自普通写入，也可能来自重启后重建索引的批次，上下文还要记下这次执行属于哪种情形、有没有时间上限。

## 一句话职责

`ExecutionContext` 是一次表达式执行的全部可变状态：文档输入输出适配器 `fieldValues`、流经各算子的 `currentValue`、命名变量表 `variables`、LazyMap 缓存、语言标记、文档号、是否重建索引与截止时间；它让只读的表达式树能在同一篇文档的多条语句间共享中间值，又不跨文档串味。上下文只在一次执行期间存在，执行完毕即丢弃，文档产物从适配器而不是从上下文读出；任何算子只需从上下文取当前值、把结果写回当前值，变量则按名读写。

## 机制是什么

### 它是每文档新建的一次性账本

看 `Expression.execute(FieldValuesFactory factory, Document doc, boolean isReindexing, Instant deadline)`：先 `var adapter = factory.asFieldValues(doc);`，再 `var ctx = new ExecutionContext(adapter).setDocumentId(doc.getId());`，若 `isReindexing` 就 `ctx.setReindexingOperation()`，若 `deadline != null` 就 `ctx.setDeadline(deadline)`，然后 `execute(ctx)`，最后 `return adapter.getFullOutput();`。可见每篇文档一个 `ctx`，用完即弃，文档产物是从适配器读出的而不是从上下文里拿的。另两个重载 `execute(DocumentFieldValues adapter, DocumentId docId)` 与 `execute(FieldValues adapter, DocumentId docId, Instant deadline)` 也都在方法内部 `new ExecutionContext(...)`。`Expression.execute(ExecutionContext context)` 才真正复用调用方的上下文：若表达式 `requiresInput()` 且 `context.getCurrentValue() == null`，直接返回 `null`；否则 `doExecute(context)`，返回执行后的 `getCurrentValue()`。

### 三个值槽：当前值、字段值、变量

`currentValue` 是 `FieldValue`，是「值在管道里流动」的载体：`InputExpression` 把输入字段的值设到 `currentValue`，`LowerCaseExpression` 读出小写后的 `StringFieldValue` 再设回去，`SetVarExpression.doExecute` 是 `context.setVariable(varName, context.getCurrentValue());`。`fieldValues` 是 `FieldValues` 接口实现，提供 `getInputValue`、`setOutputValue`、`isComplete`；`ExecutionContext.getFieldValue(name)` 转发到 `fieldValues.getInputValue(name)`，`setFieldValue` 转发到 `setOutputValue`。`variables` 是一个普通的 `HashMap<String, FieldValue>`，`getVariable` / `setVariable` 直接 `Map.get` / `put`。

### 变量表按名存取、按语句清理

`ExecutionContext.clear()` 的注释写得很明白：「Clears all state in this pertaining to the current indexing statement. Does not clear the cache. Note that assignedLanguage is not cleared; an indexing statement doing set_language should affect the following statements.」实现是 `variables.clear(); detectedLanguage = Language.UNKNOWN; currentValue = null;`，并特别注明不得重置每文档或全局的值（`isReindexingOperation`、`deadline`）。它由 `ClearStateExpression`（脚本里的 `clear_state`）调用。也就是说变量只在「同一语句内」或是被显式保留的范围内有意义；清空时的注释还留了一句设计者的顾虑——因为语句会被重排序，让变量跨语句存活比清掉更令人困惑。

### 语言：显式赋值优先于检测值

两个 `Language` 字段：`assignedLanguage`（`set_language` 设的）与 `detectedLanguage`（检测缓存填的）。`getLanguage()` 先看 `assignedLanguage != UNKNOWN`，否则返回 `detectedLanguage`。`resolveLanguage(Linguistics)` 才做真正的检测：若 `assignedLanguage` 非 UNKNOWN 直接返回；`detectedLanguage` 非 UNKNOWN 也直接返回；`linguistics == null` 返回 `Language.ENGLISH`；否则调 `detectLanguage`，用 `record DetectedLanguageCacheKey(String text)` 把 `String.valueOf(currentValue)` 作为键在 `cache` 里查，命中就返回缓存的 `Language`，未命中则 `linguistics.getDetector().detect(text, null)`，空结果或 `UNKNOWN` 都归一为 `Language.ENGLISH`，再写回 `cache`。`SetLanguageExpression.doExecute` 遇到 `currentValue == null` 先 `context.setLanguage(Language.UNKNOWN)`，再以 `Language.fromLanguageTag(String.valueOf(currentValue))` 设置；`GetLanguageExpression.doExecute` 是 `context.setCurrentValue(new StringFieldValue(context.getLanguage().languageCode()))`。

### 缓存、文档号、截止时间、重建标记

`cache` 是 `LazyMap.newHashMap()` 建的 `Map<Object, Object>`，对外提供 `getCachedValue(key)`、`putCachedValue(String key, Object value)` 与一个可变访问器 `getCache()`（返回 map 本身）。它唯一的内置用途是语言检测的结果缓存，用 record 当键。`documentId` 可有可无，注释写着「Document id is practical for logging and informative error messages」，`getDocumentId()` 返回 `Optional<DocumentId>`。`deadline` 是 `Instant`，`getDeadline()` 返回 `Optional<Instant>`，供执行中的算子判断是否该提前放弃。

## 数据结构长什么样

### 十个字段一张表

| 字段 | 类型 | 初始值 | 谁写、谁读 |
|---|---|---|---|
| `variables` | `final Map<String, FieldValue>` | 空 `HashMap` | `SetVarExpression` 写，`GetVarExpression` 读，`clear()` 清空 |
| `fieldValues` | `final FieldValues` | 构造器传入，可空 | `getFieldValue`/`setFieldValue` 转发，`isComplete` 问它 |
| `currentValue` | `FieldValue` | null | 几乎每个算子读改写；`clear()` 置 null |
| `assignedLanguage` | `Language` | `Language.UNKNOWN` | `setLanguage`；`clear()` 不清；`getLanguage` 优先返回 |
| `detectedLanguage` | `Language` | `Language.UNKNOWN` | `resolveLanguage` 检测后写；`clear()` 重置 |
| `cache` | `final Map<Object, Object>` | `LazyMap.newHashMap()` | 语言检测键值；`clear()` 不碰 |
| `documentId` | `DocumentId` | null | `setDocumentId`（`requireNonNull`），日志与错误消息 |
| `isReindexingOperation` | `boolean` | false | `setReindexingOperation` 置 true，`clear()` 不碰 |
| `deadline` | `Instant` | null | `setDeadline`，`clear()` 不碰 |

它们合起来就是一次执行的完整状态：文档数据经适配器进出，当前值在算子之间有进有出，变量表按名保存一份引用，语言、缓存与截止时间则服务于需要感知它们的算子。`documentId` 主要留给日志与错误消息，`isReindexingOperation` 与 `deadline` 让算子在重建索引等场景下感知所处执行的性质。

（表中所列九个字段里带 `final` 的由构造器定下，其余在每篇文档的上下文生命期内被读写。）

它们合起来就是一次执行的完整状态：文档数据经适配器进出，当前值在算子之间有进有出，变量表按名保存一份引用，语言、缓存与截止时间则服务于需要感知它们的算子。

### 链式 setter 的形态

`setCurrentValue(FieldValue)`、`setVariable(String, FieldValue)`、`setLanguage(Language)`、`setDocumentId(DocumentId)`、`setReindexingOperation()`、`setDeadline(Instant)`、`setFieldValue(...)` 全部返回 `this`（`ExecutionContext`），方便 `new ExecutionContext(adapter).setDocumentId(doc.getId())` 这样的串接。`setLanguage` 与 `setDocumentId` 对参数做 `Objects.requireNonNull`（`setDeadline` 允许 null）。`setVariable` 不做非空检查，`getVariable` 找不到时返回 `null`。

### `FieldValues` 适配器的接口

`FieldValues extends FieldTypes`，四个方法：`FieldValue getInputValue(String fieldName)`、`FieldValue getInputValue(FieldPath fieldPath)`、`FieldValues setOutputValue(String fieldName, FieldValue fieldValue, Expression expression)`、`boolean isComplete()`；注释说明 `isComplete()` 为真表示「对于所有可能存在的输入都有值」，为假则代表部分集合。上下文只把它当黑盒调用。`FieldValuesFactory.asFieldValues(Document)` 造 `DocumentFieldValues`；另有 `asFieldValues(DocumentUpdate)` 返回 `List<UpdateFieldValues>`。

### `SetVar` / `GetVar` 的最小数据模型

`SetVarExpression` 只持有一个 `String varName`，`isMutating()` 返回 `false`（它不改变流里的值，只把它复制进变量表）。`GetVarExpression` 持有 `String variableName`，`requiresInput()` 返回 `false`（它不依赖 `currentValue`，直接从表里取），`setInputType` 从 `context.getVariableType(variableName)` 取类型并赋值给输出，找不到变量则在类型解析期抛 `VerificationException("Variable 'x' not found")`。

### 两个「类型表」与一张「值表」的区分

执行期用到三样与名字相关的东西，容易混，这里并排写清楚。**变量值表**是 `ExecutionContext.variables`，`Map<String, FieldValue>`，运行时按名存当前值，由 `set_var` 写入、`get_var` 读出。**变量类型表**在 `TypeContext` 里，`setVariableType(name, DataType)` 与 `getVariableType(name)`，只在 `resolve` 验证阶段使用，`SetVarExpression.setInputType`/`setOutputType` 写它、`GetVarExpression.setInputType` 读它，运行期不访问。**字段表**是适配器 `FieldValues` 背后的文档字段，按字段名提供 `getInputValue`，与变量表是不同命名空间——`input title` 读的是字段 `title`，`get_var t` 读的是变量 `t`，即使同名也不会混淆。三者的生命周期也不同：类型表随 `TypeContext` 一次验证而存在，值表随每个 `ExecutionContext` 一篇文档而存在，字段表跟适配器即文档走。

### 上下文的构造种类与默认值

`ExecutionContext` 有两个构造函数：无参的 `ExecutionContext()` 把 `fieldValues` 传 `null`，`ExecutionContext(FieldValues fieldValue)` 接收一个适配器。字段 `fieldValues` 是 `final`，构造后不可更换；其余字段都有就地初始值：`variables` 是 `new HashMap<>()`，`assignedLanguage` 与 `detectedLanguage` 都是 `Language.UNKNOWN`，`cache` 是 `LazyMap.newHashMap()`，`currentValue`、`documentId`、`deadline` 都是 `null`，`isReindexingOperation` 是 `false`。`getFieldValue` 系列在 `fieldValues` 为 null 时会抛异常，所以无参构造只适合测试里 `execute(FieldValue)` 这种直接给当前值的场景。`isComplete()` 先判断 `fieldValues != null` 再调适配器的同名方法，对空适配器安全地返回 `false`。

### 链式 setter 的形态

<figure class="wiki-viz" data-viz="vespa-exec-context-collection" data-kind="collection-state" data-title="ExecutionContext 的变量表与状态字段"></figure>

## 怎么实现的

### 第一步：每文档新建上下文

`Expression.execute(FieldValuesFactory, Document, boolean, Instant)` 里 `factory.asFieldValues(doc)` 得适配器，`new ExecutionContext(adapter)` 得上下文，`setDocumentId(doc.getId())`。`isReindexing` 为真时调 `setReindexingOperation()`，`deadline` 非空时 `setDeadline(deadline)`。这个上下文不会被存到任何字段或静态变量里，传进 `execute(ctx)` 后随方法结束被回收。

### 第二步：`execute` 的默认检查

`Expression.execute(ExecutionContext context)` 做了两件事：若 `requiresInput()` 且 `context.getCurrentValue() == null` 就返回 null（`InputExpression` 这类需要输入值的算子遇到空输入就不执行，由外层决定怎么处理）；否则 `doExecute(context)`，再返回 `context.getCurrentValue()`。`GetVarExpression.requiresInput()` 为假所以即使当前值为空它也会执行，从变量表里取值写到当前值上。

### 第三步：`ScriptExpression` 在语句间交接

`ScriptExpression.doExecute`：`FieldValue input = context.getCurrentValue();`；循环每条 `StatementExpression`，若 `context.isComplete()` 或该语句没有输入字段或 `containsAtLeastOneInputFrom(statement.getInputFields(), context)` 返回真，就 `context.setCurrentValue(input)` 后 `context.execute(statement)`；全部结束后 `context.setCurrentValue(input)` 把上下文恢复成进入脚本时的值。这里 `input` 是每篇文档一开始的值（通常为 null），它对每条语句独立重置后进入。

### 第四步：`StatementExpression` 逐算子推进

`StatementExpression.doExecute` 对每条语句里的表达式 `for (Expression expression : this) context.execute(expression);`，外层捕获 `InvalidInputException` 与 `IllegalArgumentException`，抛出带语句文本与原因的新异常。`ExecutionValueExpression`（脚本里的 `_`）的 `doExecute` 是空操作——让当前值原样透传。

### 第五步：存变量

`SetVarExpression.doExecute`：`context.setVariable(varName, context.getCurrentValue());`，它不改 `currentValue`，所以 `set_var` 之后管道里的值仍是进入它时那个值。`variables.put(varName, value)` 用 HashMap 存 `FieldValue`；同一个名字再次 `put` 会覆盖原值。

### 第六步：取变量

`GetVarExpression.doExecute`：`context.setCurrentValue(context.getVariable(variableName));`。取出的值成了新的当前值，供管道后面算子使用。因为变量表里的 `FieldValue` 与当时的 `currentValue` 是同一对象引用，取值不复制。

### 第七步：`clear_state` 与变量的寿命

`ClearStateExpression` 的 `requiresInput()` 返回假、`doExecute` 调 `context.clear()`。`clear()` 清 `variables`、`detectedLanguage` 与 `currentValue`，但保留 `assignedLanguage`、`cache`、`isReindexingOperation`、`deadline`。注释里的无奈是最好的设计说明：「我们其实不想在这里清空变量，但索引语句会被重新排序，让它们存活会更令人困惑。」

### 第八步：语言走缓存

`resolveLanguage(Linguistics)` 对 `String.valueOf(currentValue)` 做检测，结果以 `DetectedLanguageCacheKey(text)` 为键写进 `cache`。`detectLanguage` 里 `linguistics == null` 直接返回英语；没有检测到或检测为 UNKNOWN 都回退英语。`clear()` 不碰 `cache`，同文本文档仍能复用检测结果；但 `detectedLanguage` 被清掉后下次读取会经 `resolveLanguage` 命中缓存再填回来。

### 第九步：类型解析阶段的变量

`SetVarExpression` 在 `setInputType` 里把 `inputType` 记进 `context.setVariableType(varName, inputType)`；在 `setOutputType` 里把 `leastGeneralNonNullOf(outputType, context.getVariableType(varName))` 合进变量类型。另有一个 `setVariableType` 私有方法处理同一变量被赋不同真实类型的情况：若两种类型互相不可赋值就抛 `VerificationException("Cannot set variable 'x' to type ...: It is already set to type ...")`。这意味着变量名在一条语句的类型上下文里只有一种类型。

### 第十步：运行期与上下文之外

`Expression.execute(FieldValues adapter, DocumentId docId, Instant deadline)` 也新建上下文并设 `documentId` 与 `deadline`，返回 `execute(ctx)` 的 `FieldValue`——测试里 `expr.execute(new StringFieldValue("x"))` 用的就是这条便捷重载（走 `execute(FieldValue val)` 包装 `ExecutionContext().setCurrentValue(val)`）。`isReindexingOperation` 与 `deadline` 供具体算子在执行中检查。

## 一次操作里数据怎么变

脚本 `{ input title | set_var t; get_var t | echo }`，文档 `title` 值为 `"Hello"`，输入适配器给出该字段。

先认识这个例子的三个角色各是什么。文档是这个脚本处理的唯一载体，输入适配器是它的读写口，把字段名映射成字段值，并且分得清「输入里的值」与「要写回输出的值」；上下文只是一个短命的容器，它不拥有文档，只是持有适配器并记录一条值流过的轨迹。理解这三者的分工以后，下面每一步里「值在哪里」就一目了然：字段值在适配器里，流动的当前值在上下文里，变量副本也在上下文里。

1. `execute(factory, doc)`：新建 `ctx = new ExecutionContext(adapter)`，若重建或带截止时间则设标记；`ctx.currentValue` 此时为 `null`，`variables` 为空，`detectedLanguage` 与 `assignedLanguage` 都是 `UNKNOWN`。
2. `ScriptExpression.doExecute`：`input = ctx.getCurrentValue()` 得 null（或调用方在 `execute(FieldValue)` 下给的值）。第一条语句 `input title | set_var t`：该语句 `inputFields` 非空，`containsAtLeastOneInputFrom` 检查到 `title` 有值，`ctx.setCurrentValue(null)` 后执行。
3. 语句内：`InputExpression` 读 `ctx.getFieldValue("title")` 得 `"Hello"` 并设 `currentValue`；`SetVarExpression.doExecute` 调 `ctx.setVariable("t", currentValue)`，于是 `variables = {t → "Hello"}`，`currentValue` 仍是 `"Hello"`。
4. 第二条语句 `get_var t | echo`：该语句的 `inputFields` 为空，所以 `ScriptExpression` 直接放行，`ctx.setCurrentValue(null)` 后执行。`GetVarExpression.requiresInput()` 为假，即使当前值为 null 也执行：`doExecute` 把 `variables.get("t")` 取出设给 `currentValue`。
5. `EchoExpression` 读当前值写入输出。语句结束，`ScriptExpression` 把所有语句跑完后 `ctx.setCurrentValue(input)` 还原。
6. `adapter.getFullOutput()` 返回写了输出字段的文档。`ctx` 此时连同 `variables` 一起被丢弃——下一篇文档用新的 `ctx`，`t` 不会残留到下一篇。
7. **若改为两条语句各写各的字段**：`{ input title | lowercase | attribute a; input body | tokenize | index }`。第一条语句输入字段表命中 `title`，执行并把结果写到输出字段 `a`；第二条语句检查自己的输入字段 `body`，在适配器里能取到值就执行。两条语句互不共享当前值：`ScriptExpression` 在每条语句开始前都 `setCurrentValue(input)` 重置。因此虽然它们共用同一个上下文，值流却是分开的两条。
8. **若某条语句的输入字段两处都没有**：适配器返回不了该字段值且 `isComplete()` 为假，`containsAtLeastOneInputFrom` 对所有输入字段名都查不到，语句整条跳过；它不会写任何输出，也不影响其他语句继续执行。这条规则让一份脚本可以覆盖多个可选字段而不会因为缺某字段就失败。
9. **数值流动的一个具体快照**：执行前 `variables={}`, `currentValue=null`；`input title` 后 `currentValue="Hello"`；`set_var t` 后 `variables={t→"Hello"}`, `currentValue` 仍为 `"Hello"`；`get_var t` 后 `currentValue` 重新是 `"Hello"`；`echo` 只写输出不改当前值。整个过程里适配器只读一次（读 `title`）写出一个值。
10. **带截止时间时**：`execute(factory, doc, true, deadline)` 在新建上下文后先 `setReindexingOperation()`、`setDeadline(deadline)`，这两项随上下文一路可读：算子可以查 `getDeadline()` 判断是否该中止，也可以查 `isReindexingOperation()` 区分重建索引与首次喂入；它们不随 `clear_state` 消失，因为不是语句级状态。

<figure class="wiki-viz" data-viz="vespa-exec-context-pass" data-kind="step-machine" data-title="语句之间经由上下文传值的推进过程"></figure>

### 中途 `clear_state` 之后再取

若脚本第二条语句改成 `clear_state | get_var t`：`clear_state` 执行后 `variables` 被清空，`get_var t` 的 `doExecute` 调 `getVariable("t")` 得 null 设给 `currentValue`，后续 `echo` 输出空值而不是旧值；语言检测值也被清掉，但显式设的 `assignedLanguage` 保留。类型解析期不会报「变量不存在」，因为类型上下文里的变量类型记录与运行期变量表是两套东西——前者在验证期看脚本结构，后者在运行期看实际执行顺序。

再做一个跨文档的对照：文档甲 `title` 为 `"A"`，文档乙 `title` 为 `"B"`，同一份脚本连续处理两篇。处理甲时上下文里 `variables` 记下 `t→"A"`；甲结束上下文丢弃。处理乙时是全新的上下文，`variables` 从空开始，`set_var t` 写入的是 `"B"`。如果两篇文档并行处理，各自的上下文互不可见，也无需加锁。语言检测同理是逐文档的：甲的检测值不会影响乙，即使两者都写了 `set_var`。真正跨文档共享的只有那个不可变的 `ScriptExpression` 树与它引用的语言学等组件，而那些组件本身被设计成可并发使用。

<figure class="wiki-viz" data-viz="vespa-exec-context-pipeline" data-kind="sequence-diagram" data-title="管线把文档递进上下文的时序图"></figure>

## 关键取舍

**每文档新建 vs 复用。** `Expression.execute` 每次都 `new ExecutionContext`，保证不串味、天然可并行；代价是每文档分配一个 HashMap、LazyMap 与几个字段。批处理可以并行正是因为没有共享可变状态。

**变量表暴露 `FieldValue` 引用而非拷贝。** `setVariable` 存的是 `currentValue` 那个对象，`getVariable` 取出原引用；省拷贝，但下游算子如果原地改 `FieldValue` 会影响变量里存的同一对象。

**`clear()` 的边界按「语句」而非「文档」。** `clear()` 清变量、检测语言与当前值，保留缓存、显式语言与文档级标记；这是为了在语句重排序下语义仍然可预测。

**类型上下文与运行期变量分离。** `TypeContext` 记变量类型、`ExecutionContext` 存变量值；类型错误在解析期由 `GetVarExpression.setInputType` 发现，而运行期变量是 null 还是值由执行顺序决定。

**显式 `assignedLanguage` 盖过检测。** `getLanguage` 与 `resolveLanguage` 都优先显式赋值，检测只在没设过时用当前文本判断并缓存。

## 边界与常见误解

- **以为变量跨文档保留**：每个 `Expression.execute(factory, doc)` 新建上下文，`variables` 是实例字段，文档之间不共享。
- **以为 `set_var` 会改变流中的当前值**：`SetVarExpression.doExecute` 只写变量表，`currentValue` 不变；`get_var` 才替换当前值。
- **以为 `clear_state` 会清空全部上下文**：`clear()` 只清 `variables`、`detectedLanguage`、`currentValue`；`cache`、`assignedLanguage`、`isReindexingOperation`、`deadline` 保留。
- **以为 `get_var` 缺变量会在运行期抛异常**：运行期 `getVariable` 返回 null 并设为当前值；类型解析期 `GetVarExpression.setInputType` 若在 `TypeContext` 里没有该变量才抛 `VerificationException`。
- **以为一个变量可以被赋成两种互不兼容类型**：`SetVarExpression.setVariableType` 在双向不可赋值时抛异常。
- **以为 `detectedLanguage` 被清后必须重新检测**：`detectLanguage` 先查 `cache`，缓存键由文本字符串构造，同文本命中缓存直接返回。
- **以为 `deadline` 或 `isReindexingOperation` 会被 `clear_state` 重置**：`ExecutionContext.clear()` 的注释明确说不得重置这些文档级或全局值。
- **以为 `currentValue` 为空时所有算子都不执行**：只有 `requiresInput()` 为真的算子会被 `Expression.execute` 跳过；`get_var`、`clear_state` 这类返回假的算子照常执行。
- **以为 `set_var` 存的是值的深拷贝**：它把 `currentValue` 这个 `FieldValue` 引用直接放进表，之后同一对象若被原地改写，变量里看到的也会变。
- **以为变量名与字段名共用一个命名空间**：变量在 `variables` 表里、字段在适配器里，两者互不覆盖；`get_var title` 取的是变量 `title`，不会被文档字段 `title` 抢先。
- **以为无参构造的上下文也能读字段**：`fieldValues` 为 null 时只有 `currentValue` 相关操作可用，`getFieldValue` 会因空适配器失败。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java` | `ExecutionContext`、`variables`、`currentValue`、`setVariable`、`clear`、`resolveLanguage` | 上下文全部状态与操作 |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/SetVarExpression.java` | `SetVarExpression`、`doExecute`、`setInputType` | 把当前值存入变量表并登记类型 |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/GetVarExpression.java` | `GetVarExpression`、`doExecute`、`requiresInput` | 从变量表取值放入当前值 |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ClearStateExpression.java` | `ClearStateExpression`、`doExecute` | 调用 `context.clear()` |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ScriptExpression.java` | `doExecute`、`isComplete`、`containsAtLeastOneInputFrom` | 语句间是否执行及当前值重置 |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/StatementExpression.java` | `doExecute` | 语句内逐算子执行与异常包裹 |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/Expression.java` | `execute` | 每文档新建上下文与 `requiresInput` 检查 |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/FieldValuesFactory.java` | `asFieldValues` | 把 `Document` 适配成 `FieldValues` |

## 参考

- [Vespa 文档：Indexing language](https://docs.vespa.ai/en/indexing-language.html)：`set_var` / `get_var` / `clear_state` 等算子与脚本语义。
- [Vespa 文档：Field updates](https://docs.vespa.ai/en/document-v1-api-guide.html)：喂入、更新与重建索引的文档处理背景。
- [Vespa 源码：ExecutionContext.java](https://github.com/vespa-engine/vespa/blob/master/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java)。

## 与主核 / AI 的关系

**其一，把「无状态的脚本」与「有状态的执行」分开。** 表达式树像纯函数，上下文像每次调用的栈帧；每文档新建一个上下文让同一棵树可并行跑在任意多文档上，这与向量检索里「查询对象只读、每文档状态局部」是同一思路。

**其二，变量传值与作用域设计要有显式清理规则。** `clear_state` 只清一部分字段、且保留缓存与显式语言，说明作用域边界是按语义逐项决定的，不是「清空一切」。

**其三，当前值流水线风格。** `currentValue` 让每个算子只关心一个输入一个输出、按序变形，和 Unix 管道或张量算子的流式组合同构；变量的存在让分支结果能跨语句复用。

**其四，类型与运行期状态分离。** `TypeContext` 在验证期给变量定类型、`ExecutionContext` 在运行期存值，两者分属不同阶段，错误在不同时间暴露。
