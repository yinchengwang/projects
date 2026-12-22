---
project: vespa
feature: text-case-normalization
title: LowerCase 与 Normalize：索引和查询为何要用同一套字符串变换
page_type: feature
schema_version: 2
refs:
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/LowerCaseExpression.java
    symbols: [LowerCaseExpression, setInputType, setOutputType, doExecute, toString]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/NormalizeExpression.java
    symbols: [NormalizeExpression, doExecute, accentDrop, escape, equals]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/Expression.java
    symbols: [Expression, setInputType, setOutputType, isMutating]
  - path: linguistics/src/main/java/com/yahoo/language/LinguisticsCase.java
    symbols: [LinguisticsCase, toLowerCase]
  - path: vespajlib/src/main/java/com/yahoo/text/Lowercase.java
    symbols: [Lowercase, toLowerCase]
  - path: linguistics/src/main/java/com/yahoo/language/simple/SimpleTransformer.java
    symbols: [SimpleTransformer, accentDrop]
  - path: linguistics/src/main/java/com/yahoo/language/simple/SimpleNormalizer.java
    symbols: [SimpleNormalizer, normalize]
  - path: linguistics/src/test/java/com/yahoo/language/process/NormalizationTestCase.java
    symbols: [NormalizationTestCase, testDoubleWidthAscii, testLigature]
  - path: indexinglanguage/src/main/javacc/IndexingParser.jj
    symbols: [lowerCaseExp, normalizeExp, annotatorConfig]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java
    symbols: [ExecutionContext, getCurrentValue, setCurrentValue, resolveLanguage]
---

# LowerCase 与 Normalize：索引和查询为何要用同一套字符串变换

## 先讲个场景

一位编辑把标题录成 `ÉCOLE`，另一位用户键入 `école`。在阅读的人眼里，两串字子的含义相同；在倒排索引里，它们是两组不同的字符。即使把大小写都压小，带重音的 `é` 和普通的 `e` 在直接比较时仍不相等。Vespa 允许用 `field title type string { indexing: summary | index | lowercase | normalize }` 这样的语句，先经 `summary` 留一份原文，再把规范化的值供后续 `index` 使用。关键在于，查询构建也要走到同一个规则；只改写入，搜索端还是拿另一种拼写去哈希同一张倒排表。

本页讲 `LowerCaseExpression` 与 `NormalizeExpression` 各自做的变换、它们在语言学和配置中的接入点，以及为什么这些算子是明文索引脚本的显式步骤，而不是所有搜索引擎自动共享的一段预处理。图示用 `é`、`É` 和大写 `E` 配合小例子演示，不把 Java 全 Unicode 规则缩减成几条 ASCII 案例。

### 查询侧是约定的对称场景，不是被强制的联动

考虑检索一个标号平台上的文档，编辑端把 `Café` 录成标题，前端用户只输入 `cafe`。`lowercase` 之后的备选拼写是小写 `café`，与 `cafe` 还有重音之差。此时把值交给 `NormalizeExpression`，再用 `index` 指向倒排字段，才有本页举例的两步下最后一种拼写。假设查询端沿对应的规则，输入 `cafe` 仍先经同入口的小写，再按已选语言学实现做 `accentDrop`，得到与索引端一样的词；这一步之所以重要，是因为各端执行的是路径而非共享同一个内存对象。若只在写端删了重音，而查端仍把带重音的 `café` 送给倒排，索引里的键 `cafe` 就不会简单地等同于它，结果可以漏掉本来应命中的记录。

这种例子有边界：实际查询还有专有分析器、匹配运算符、查询别名或不同的源字段，不能把示意图中的成功路径扩展成每一类查询都会整词匹配。源码专门把一个语言学大小写方法放在公共位置，注释称索引和查端应使用同样的实现，以便进行语言无关的大小写归一。那是设计约束和可复用入口；配置查营的调用人仍须真正遵循这个配方。若索引已经用旧规则建成，把某一步后来补进脚本也不会自动让存量的所有索引态立刻等同于新过滤的结果，需另行做受影响字段的索引维护。

### 输入值不会因为计算一个字符串而变得少字段

一套脚本往往从 `raw` 读到文本，也可以再把值和标识一起写入输出。当管道中的表达式调用 `getCurrentValue`，它取的是上一节点留下的一个 `FieldValue`。构造新的 `StringFieldValue` 后，新对象的文本由规范化的步骤产生，但原 `Document` 中的字段值不会因 `String.valueOf` 或正则替换自动被改写。道路的末端才由 `OutputExpression` 把当前值交给 `setFieldValue`；外部喂入的文档、另一字段的有效值和之前已经写入的输出字段，各自仍可存在。对行为排查最有用的观察是同时看**处理节点当前值**与**适配器已写输出**，而非只打印最后那个经过补充的输入。



## 一句话职责

`LowerCaseExpression` 将当前字段值转成不依赖默认语言环境的字符串，再换入执行上下文；`NormalizeExpression` 调用语言学模块的 `accentDrop`，去掉该模块能够折叠的重音，并明确保留空字符串、回退处理错误。二者都要求字符串输入、输出字符串，都不是文本落点；规范化值和原值是否都保留由输出算子与对应存储决定。

### 方法名相同，实际方法属于各自的模块

索引语言里的 `normalize` 解析成 `NormalizeExpression`，它的 `toString()` 恰好打印 `normalize`，`equals` 校验演员是规范类且语言学类相同。语言学包另有 `SimpleNormalizer` 的 `normalize(String)`，底层 `java.text.Normalizer.Form.NFKC`；`NormalizationTestCase` 引用的也是后一接口。两者名字接近而设计目标不同，读配置、读测试或跟断点时，需记录是哪个包、哪个类提供的行为。脚本引擎里没有用这个测试期待去代替 `accentDrop`；反过来，算法教材常讲 Unicode 归一化，不能据此推断算子会把连字拆回 ASCII。图中分开展示 NFD 去重音和 NFKC 测试例，不是在暗示同一次执行把两者全做一遍。

`SimpleTransformer` 的 `Pattern` 是静态成员，`replaceAll("")` 在每次调用时用该模式删掉 NFD 产生的组合变音符号。它没有做通用的大小写折叠；这些是可以在漏词对照中单独检验的维度。`NormalizeExpression` 明写允许注入不同 `Linguistics`，简单实现是理解缓存、文本、构造新对象等局部机制的落脚点；涉及加载其他语言模块时，应继续查其 Transformer 实现。本页关于 `lowercase` 的具体 locale 的事实也有对应证据层级：脚本类本身不含规则，实际静态调用进入 `LinguisticsCase`，再到 `vespajlib` 的 `Lowercase`，需要取实实现而不是凭类名推断。

### `SDField` 的脚本扫描与两项 Lua 式命名的别混

`SDField.doesLowerCasing()` 用 `containsExpression(LowerCaseExpression.class)`，表示字段脚本里确实出现这个节点；这给索引配置的派生步骤一个能用的布尔量，不是执行上下文已将被分析的文本变小写。`doesSummarying()` 查看 `SummaryExpression`，`doesIndexing()` 查看蓝色节点 `IndexExpression`；这些查询识别算子类别，不执行或其文本。可见「某个 schema 字段声明了大小写算子」「一次喂入产生一个新值」「存储端是否真的为这个值落盘」分别是配置、执行和下游三个层面。出错排查需保留这些区别，免得看到 `doesLowerCasing` 为真相当然地报请求里的搜索词已经过转换。

### 一个值需要给不同消费者用时的做法

典型的资料库会把可读标题放入摘要，而倒排仅持有处理后的词典项。要让读者仍看到 `"ÉCOLE"`，就把 `summary` 的输出放在变换之前，或者用独立字段持有原稿再经 `input` 拉入；并非 `index` 这一步自动生成一份「保留原始大小写」的备用副本。脚本若只含 `lowercase | normalize` 而没有任何输出节点，执行只改变当前值没给出新落点；需要把结果带到指定字段，再减词管道中的写法不能代替实际输出算子检查。此处理解落点能帮助设计调试样本：原字段、摘要字段与索引词出现差异时，不应简单假定归一化是原地改坏了原数据，而先确认哪个值在哪一步离开了当前上下文。



## 机制是什么

**先明确两种变换。** `LowerCaseExpression.doExecute` 调 `com.yahoo.language.LinguisticsCase.toLowerCase`，后者是 `com.yahoo.text.Lowercase.toLowerCase` 的封装。后者使用 `Locale.ENGLISH`，并先处理 `U+0130`（带点的拉丁大写 I），这句特例属于实现中的一个分支，不能用来承诺所有语言的大小写折叠完全一致。两表达式都赋新的 `StringFieldValue`，不会就地修改 `currentValue` 指向的旧对象。它们实现 `Expression` 的 `isMutating()` 默认真值；`OutputExpression` 返回真或假说的是下游输出节点，不是本页的变换节点。

**重音去除不是 Unicode 规范化指令。** 在简单语言学实现中，`SimpleTransformer.accentDrop` 先 `Normalizer.normalize(input, Normalizer.Form.NFD)`，再用 `\\p{InCombiningDiacriticalMarks}+` 正则删除组合变音符号。因而 `É` 可以分解为 `E` 加组合标记，再去掉标记；这个函数没有在此处把 `E` 转成 `e`。`SimpleNormalizer.normalize` 则用 `NFKC`，同一语言学包里另有这个正规化用途，`NormalizationTestCase` 以全宽 `ａ`…`ｉ` 和 `ﬁnance` 示例证明拆/合后对齐的测试期待。不要把 `normalize` 脚本算子、`Normalizer.normalize` 辅助方法和 `tokenize normalize` 选项混为一体。

**解析器供入语言学实例。** `IndexingParser.jj` 中，无参 `lowercase` 返回新的 `LowerCaseExpression`，`normalize` 返回携带解析时 linguistics 的 `NormalizeExpression`。归一算子因此持有执行依赖，而不只是名字字符串。相等判断除父类条件外也要求相同 `linguistics` 实现类；哈希只使用类本身。变换的结果是否相同，不会由 `equals` 比较两个语言学实例的内部状态来判断。

**把两个步骤接到索引语言。** 管道从输入字段得到 `FieldValue`，算子依次更新当前值，输出节点再写到对应字段。例如 `input raw | lowercase | normalize | index title | attribute title | summary title`，转换返回的是新当前值，三个输出可保存各自目的需要的值；若先 `summary` 再把结果写到同一个字段名，实际摘要会收到的是那个时间点的值。若把 `summary` 放到最后，摘要也会拿到处理后的值。故「保留原稿」的断言必须绑定脚本实际顺序和最终落点，而不是看到同名就假定。

<figure class="wiki-viz" data-viz="vespa-case-normalize-steps" data-kind="step-machine" data-title="大小写变换与重音去除逐段推进"></figure>

## 数据结构长什么样

`LowerCaseExpression` 没有实例字段；它是 `public final class`，只持有继承来的输入输出类型记录和 `Expression` 的共同状态。`NormalizeExpression` 的额外字段只有 `private final Linguistics linguistics`，类注释称最终类，但当前源码实际写的是 `public final class NormalizeExpression`，构造器注入后不提供替换这个字段的方法。`getLinguistics()` 暴露查询，`doExecute` 调用 `getTransformer()` 取得 `Transformer`；简单实现的固定成员能直接支撑图中的 NFD 与去重音路径。

`ExecutionContext` 承载的是 `FieldValue currentValue`，执行 `lowercase` 时由 `String.valueOf(context.getCurrentValue())` 提取文本；结果构造 `new StringFieldValue(...)` 交给 `setCurrentValue`。`NormalizeExpression` 同理，先用 `orig` 保存字符串，调用 `transformer.accentDrop(orig, lang)` 后才写回。空串分支在请求变换之前就返回，因此不引入语言检测结果或新字符串值。`resolveLanguage` 顺序为显式 assigned、已检测 saved detected、再交给检测器；传入 null 的语言学实现时返回 `Language.ENGLISH`，检测器返回 null 或 `UNKNOWN` 也会落到英语兜底。检测缓存键按当前文本构造，`clear` 会清除本语句的变量、当前值与已检测语言，但不是保存 `assignedLanguage` 的清理开关。

`NormalizeExpression.escape` 为控制字符写 `U+%04X` 形式，其他可打印字符保留；它只用于失败诊断日志中的 originals 和 transformed，不改变原始或返回的值。旧文本字符串与已回写的 `StringFieldValue` 在被替换后仍可能由输出文档的字段值持有，因此「上下文换上另一个对象」并不代表整个批次原地擦除旧值。`SimpleTransformer` 持静态编译的 `Pattern`，每次 `accentDrop` 生成 NFD 后的字符串并替换匹配项。这是简单实现的结构；语言学接口允许不同实现，不能在接口层把任何具体引擎的字体折叠规则当成统一保证。

<figure class="wiki-viz" data-viz="vespa-case-normalize-diff" data-kind="state-diff" data-title="变换前后拼写、重音与索引词是否一致"></figure>

### 从文档类型到上下文的类型对象

**既有类型声明，又有当前值对象。** `SDField` 的阶段面向前置脚本与字段定义；解析器绑定的 `Linguistics` 是共享服务引用。管道开始执行时，`ExecutionContext` 持有 `FieldValue` 而不是另存 schema 字段对象。它负责把一次语句的计算结果给到后继节点；`SimpleDocumentFieldValues` 才在读写时持有一对 `Document`，`input` 供 `getInputValue` 按名和路径取得旧值，`output` 是写入后的文档。若构造器只传入原文档，`SimpleDocumentFieldValues` 会建立一个与输入数据类型、ID 相同的新空文档；这条具体适配器路径不等于说生产中所有适配器都拷贝文档，也不代表这个写回会顺带把索引存储重建成新内容。变换类只调上下文的 `getCurrentValue` 与 `setCurrentValue`，所以纸面上的「上下文换值」和输出适配器的「文档收到字段值」是可分开观察的两件事。

**字符串化不是深拷贝。** `String.valueOf(context.getCurrentValue())` 取当前值对象的文本表现，`lowercase` 把结果交给一个新 `StringFieldValue` 构造器，`normalize` 也是在 `accentDrop` 后才会构造新对象。旧对象的字段内容既没有被这两个表达式直接写入，也不因上下文变成新值就从原文档消失。若在执行中需要定位失败，可区分「局部函数实参中的字符串」「上下文里换入的字段值」「文档输出里已穿的字段值」三处，它们的名字很相似、对象生命周期分别受局部变量、上下文和适配器持有。后一个输出算子拿到的是当前上下文，不保证再次回到输入文档取值，这解释了为何脚本顺序会改摘要内容。转换值不是旁路的浅拷贝；重音、大小写若同时需要，两种规则分别施加在各自所改的那层文本，缺一不可。



## 怎么实现的

### 1. 解析是普通表达式，不是独立的改写后处理

`IndexingParser.jj` 的 `lowerCaseExp` 匹配 `<LOWER_CASE>`，`normalizeExp` 匹配 `<NORMALIZE>`，它们在值表达式分支被选取。前者没有额外选项，后者从解析器作用域取得 linguistics 并传给构造器。因而 `normalize` 是管道中可见的一步，Java 代码里那种无用户选择的 `NFKC` 工具并不能由脚本名字自动调用。

### 2. 类型拒绝前置到验证

两者 `setInputType` 调父类 `setInputType(inputType, DataType.STRING, context)`，`setOutputType` 调父类 `setOutputType(DataType.STRING, outputType, null, context)`。`Expression.setInputType` 对缺失输入和不可赋给 `string` 的类型抛 `VerificationException`；`setOutputType` 检查实际字符串能否赋给下游要求的类型。`to_int` 之类数字转换得放到文本管道之后，不能把数值当普通字符串随便插入这两个算子中间。

### 3. 大小写不读取文档语言

`LowerCaseExpression` 的实现从静态导入 `toLowerCase` 进入 `LinguisticsCase`，再到 `Lowercase.toLowerCase`。`LowerCaseExpression` 不调用 `context.resolveLanguage(linguistics)`，也没有语言学构造参数。反过来，`toLowerCase` 的 javadoc 特别讲语言无关的大小写统一，是查询与索引使用相同变换的入口，不表示 Vespa 在这里导入每一门语言的复杂折叠规则。

### 4. 带点大写 I 与默认 locale 的区别

`Lowercase.toLowerCase` 先检查 `in.indexOf(upperIwithDot) != -1`。存在 `U+0130` 时，用 `replace(upperIwithDot, 'I')` 将之替换，再 `toLowerCase(Locale.ENGLISH)`；其他输入直接 `toLowerCase(Locale.ENGLISH)`。所以 `İ` 先变成 ASCII I，再变小写，与仅依赖服务器当前 locale 的方法不等价。调用方不必传语言参数，但也不是与地区完全无关的完整语义大小写处理器。

### 5. 重音折叠用简单实现的 NFD 路径

`SimpleTransformer` 先让输入的字符进入 NFD，组合重音字符从基字符分出来，然后对整个结果用 `replaceAll("")` 去掉正则命中的标记。其文件头注释明确说先转成 base 与 combining diacritics，再去掉后者。因此图示 `É` 变基字母 `E`，并不在这里变 `e`；先跑小写的组合把两者合起来。重音不齐由重音步骤，字母不齐由大小写步骤，二者互相替代不了。

### 6. 空字符串不走规范化工厂

`NormalizeExpression.doExecute` 中 `var orig = String.valueOf(context.getCurrentValue())`，源为空便 `return;`。此时 `getTransformer()` 虽已赋值到局部，下面的语言解析与 `accentDrop` 没有调用，图上的 `ctx` 仍是指向原值的逻辑状态。不要把“目标文本等于空串”当成服务器必然执行了一次同样的重音处理并改了对象，源码明写此分支供所有语言学实现都当 no-op。

### 7. 不是先计算强类型变换结果再校验

`orig` 使用 `String.valueOf(...)` 从上下文取得文本，语言查询 `context.resolveLanguage(linguistics)` 后再调用 `transformer.accentDrop(orig, lang)`。`lang` 是 `NormalizeExpression` 这里唯一显式下传的上下文依赖；`SimpleTransformer` 的签名接收它，而当前简单实现正文没有按语言划分另一张表。别的 `Transformer` 可有不同逻辑，不能从这段实现推断所有处理都绝对忽视语言。

### 8. 合法性检查在写回时发生

`new StringFieldValue(transformed)` 和 `setCurrentValue` 位于 `try` 中；捕获 `IllegalArgumentException` 后写一条 `Level.SEVERE` 日志，记录原文和变换文的 `escape` 展示。随后对 `String.valueOf(context.getCurrentValue())` 再调用 `accentDrop` 并 `resolveLanguage`，结果重新构造成字符串。对照可见，若第一次写入遭拒，上下文可能仍是旧值，回退的源就不一定是同一个 `orig`；这不能被解释成所有重音去标错误都能恢复，也不是遇到任何 RuntimeException 都兜底。

### 9. 同名字串在不同路径上是不同承诺

`SimpleNormalizer.normalize` 实现的是 `NFKC`，`SimpleTransformer.accentDrop` 是 `NFD` 后剥掉组合峰号，`NormalizeExpression` 选择后者。前者可以改变兼容字形、全宽字母及连字；测试中的 `ﬁnance` 和全宽小写字母是 Normalizer 的例子。它们说明代码里确有两种规范化，不能说脚本的 `normalize` 自动等价于 NFKC，更不能说它能任意修正全角与半角混排。

### 10. `tokenize normalize` 属于另一组配置

在同一个 `annotatorConfig` 规则里，`<NORMALIZE>` 调 `config.setRemoveAccents(true)`，`<KEEP_CASE>` 则 `config.setLowercase(false)`。这些是 `TokenizeExpression` 的标注器配置；它们不会给独立的 `LowerCaseExpression` 或 `NormalizeExpression` 自动加参数。同样，`lowercase` 什么都不带由无参属性 `lowerCaseExp` 造成，别把把 `normalize` 当布尔开关，把两者拼成一个非原生语法。

<figure class="wiki-viz" data-viz="vespa-case-normalize-query" data-kind="flow-chart" data-title="仅一侧做字符串变换导致词项对不上的分支"></figure>

## 一次操作里数据怎么变

设输入是三个值的文本管道。第一条只做大小写的小例子是 `"ÉCOLE"`，大小写算子以 `String.valueOf` 取得文本，调用静态 `toLowerCase`，得到 `"école"` 并 `setCurrentValue(new StringFieldValue("école"))`；旧字符串仍留在老对象上，操作并未修改那份输入。第二条若在末端追加 `normalize`，先由已赋定的语言学取 `Transformer`，取当前 `école`，检测到该路径的已选语言，`accentDrop` 后得到 `école` 的最后一个重音消失形式 `ecole`，再换入上下文。第三步如果安排 `index`，输出节点取得当时 `ecole`，如果安排的是 `summary` 则取了那个时刻的 `ecole`；要保留 `ÉCOLE`，应在首个变换之前，或另外的字段/脚本安排原文本落点。

1. **进入 `LowerCaseExpression`**：`context.getCurrentValue()` 是 `StringFieldValue`，`doExecute` 读取其字符表示。变换不是你手工改传入的 `FieldValue`，而是返回一个新的 `StringFieldValue`。
2. **换值是上下文写操作**：设置的是当前值，`getFieldValue`/`setFieldValue` 的输出适配器没有被 `doExecute` 直接调用。管道前面的输入仍可被类型或后续步骤读取；不是一执行就重写 schema 原字段。
3. **`NormalizeExpression` 有前置短路**：空串时当前值保持；非空时先解析语言并让 transformer 处理，等得到字符串后才在 `try` 中换上下文。语言检测的缓存留在本次 `ExecutionContext`，反复处理同一文本不必每次都重新调用检测器。
4. **落点发生在之后**：`OutputExpression.doExecute` 调 `context.setFieldValue(fieldName, context.getCurrentValue(), this)`，字段名和落点由之后的节点决定；换值本身不承诺摘要、倒排、属性都保存了什么。
5. **一份文档是另一份的例子**：`"ﬁnance"` 若经这里 `normalize` 的简单实现，NFD 后可重排但不把该连字变 `fi`；经同语料包的 `SimpleNormalizer` 则 NFKC 能变成两个字符。这一步示范为什么不得把两种方法的效果合并进图里的 NFD 演示。

- **补一个空串的输入**：`""` 不会推入 `accentDrop`，当前值语义上仍指向原上下文值。任务路径不会因此要求一个非空串输出或抛空指针，图中的终止节点就是此处。
- **写回失败有分支**：若 `setCurrentValue(new StringFieldValue(transformed))` 抛 `IllegalArgumentException`，日志写入后可再次处理上下文当时持有的文本。这并不意味着回退之前成功写入过新值；成功路径已 `return`，不继续走那条恢复语句。
- **查端重复步骤**：两端各自取 `toLowerCase` 不保证两段内容天然相同：规范化顺序、空值和源字段可能不同。它们是同一个明确入口，不是关联两个系统的魔法同步；下文比较成功对齐的条件是把同一规则放在两端且源词相同。

## 关键取舍

- **显式管线取代隐式常识。** 写入端 `lowercase`、字段查端匹配也走相同逻辑，才能把 `"ÉCOLE"` 与输入 `"école"` 对齐；前后同时使用 `normalize` 才把可分解重音再拉平。仅在一个入口补步骤，意味着改写的是哪一边、索引还需重建与否都成了必须考虑的问题。
- **无 locale 默认值取代解释器环境差异。** `Lowercase.toLowerCase` 的英文 locale 和 `U+0130` 特例使处理后结果尽量不依赖服务器默认设置。它是可用约定，但不是土耳其语义语音的完整本地化实现。
- **轻量重音处理依赖的语言学实现。** 默认简单做法复用 Java 的规范化加正则；真实语言学模块可以通过接口自己的 transformer 改变处理。Vespa 不把字段值归一化绑死在 `Normalizer.normalize(..., NFKC)`；选择 `accentDrop` 是此算子所做的事。
- **类型与诊断保持边界。** 两个节点只接受字符串并返回字符串，避免把整数或集合误当可随意正则处理的文本。空串跳过，返回写失败时回退并记严重日志，体现对轻量字符串运算的明确路径，不意味着吞没了任意输入或语料库损坏。

## 边界与常见误解

**不是所有非等价 Unicode 都能折叠。** 同一实现里 NFD 去组合重音与 NFKC 拆连字不同。`SimpleNormalizer` 有全宽字母和 `ﬁ` 测试，不能把这些期待移植给 `NormalizeExpression`。此外重音处理后未必是小写：先做 norm 再想得到无重音小写是图里的习惯顺序，实际管道若要统一，需让 `lowercase` 出现在恰当位置。

**大小写也不等于全部词形。** `"ÉCOLE"` 在换算后仍与 `"ECOLES"` 等词不同，复数、词干、分词属于其他语言学算子。大 U、多码位字符是否能逐 code point 照搬 ASCII 类比，应以具体 `Lowercase` 与 `accentDrop` 实现为准；图仅举 `é` 的可分解关系，不用案例反推所有 Unicode 字符。

**落点与变换的先后是脚本顺序。** `summary` 放在变换前就可保存原稿，之后写同一个名字则覆盖该输出名；`attribute`、`index` 都在 `OutputExpression` 中调用同一个 `setFieldValue`，适配器才负责区分去向。看懂了未改的 `currentValue`，也就知道后续节点还在处理这个值。

**查询匹配要应用同一语义。** 此页只以源码证明计算入口与算子，不给出任意查询语言配置都自动对称的结论。词干器、查询分析与索引时的 `indexing:` 配方分处不同阶段；实际检索出现漏项，先核验两端是否选择了同名变换算子，还是只有一端附加了统一步骤。

## 源码落点

| 层次 | 证据 |
|---|---|
| 变换节点 | [LowerCaseExpression](D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/LowerCaseExpression.java#L12-L30)、[NormalizeExpression](D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/NormalizeExpression.java#L16-L57) |
| 大小写实际入口 | [LinguisticsCase](D:/opensource-repos/vector/vespa/linguistics/src/main/java/com/yahoo/language/LinguisticsCase.java#L26-L30)、[Lowercase](D:/opensource-repos/vector/vespa/vespajlib/src/main/java/com/yahoo/text/Lowercase.java#L15-L30) |
| 简单重音与另一正规化 | [SimpleTransformer](D:/opensource-repos/vector/vespa/linguistics/src/main/java/com/yahoo/language/simple/SimpleTransformer.java#L20-L23)、[SimpleNormalizer](D:/opensource-repos/vector/vespa/linguistics/src/main/java/com/yahoo/language/simple/SimpleNormalizer.java#L11-L14)、[测试](D:/opensource-repos/vector/vespa/linguistics/src/test/java/com/yahoo/language/process/NormalizationTestCase.java#L21-L29) |
| 解析与类型 | [lowerCaseExp](D:/opensource-repos/vector/vespa/indexinglanguage/src/main/javacc/IndexingParser.jj#L756-L775)、[annotatorConfig](D:/opensource-repos/vector/vespa/indexinglanguage/src/main/javacc/IndexingParser.jj#L926-L927) |

## 参考

- [Vespa 官方文档：Java 索引语言](https://docs.vespa.ai/en/reference/advanced-indexing-language.html)：`lowercase`、`normalize` 和输出步骤在字段脚本中的使用语境；具体实现按本页源码定位。
- [Java 平台文档：Normalizer](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/text/Normalizer.html)：NFD 与 NFKC 的名称和类 API 的背景；不能用该文档替代 Vespa 某个 Transformer 的实际实现。
- [Vespa 官方文档：schema 中 field 与 indexing](https://docs.vespa.ai/en/reference/schemas/document.html)：字段类型和脚本定义的配置语境，本页执行事实来自 Java 源码及规范测试。

## 与主核 / AI 的关系

对 AI 的嵌入预处理，最容易错的是客户端先小写、索引端另归一，或训练端保留重音而在检索时删掉。本页可移植的概念是「共享归一函数、明确变换顺序、在落点前保留原文」，不要直接复刻某个 Java 工具的正则到任意模型分词器。对主核的字符串索引，密钥是同一个 token-id 计算路径必须解释两端的操作配方；Full Text Search、词项提取后的倒排与向量侧可能接受不同文本，不能用一句大小写不敏感代替语义一致。用简短样本同时跑索引与查端预处理，比较两侧最终词项，是本页能够支持的最小验收方式；这比看源码觉得两边都调了 `lowercase` 更直接。
