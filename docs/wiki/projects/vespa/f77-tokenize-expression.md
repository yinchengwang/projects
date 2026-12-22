---
project: vespa
feature: tokenize-expression
title: TokenizeExpression：把语言分析写进标注，让原文继续可展示
page_type: feature
schema_version: 2
refs:
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/TokenizeExpression.java
    symbols: [TokenizeExpression, linguistics, config, doExecute, setInputType, setOutputType, toString, equals]
  - path: indexinglanguage/src/main/javacc/IndexingParser.jj
    symbols: [tokenizeExp, annotatorConfig]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/linguistics/AnnotatorConfig.java
    symbols: [AnnotatorConfig, asLinguisticsParameters, parameterString]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/linguistics/LinguisticsAnnotator.java
    symbols: [LinguisticsAnnotator, TermOccurrences, annotate, annotateSimple, addAnnotationSimple, checkLikelyBinaryData, addAllStemsAndOriginal, termAnnotation]
  - path: linguistics/src/main/java/com/yahoo/language/process/LinguisticsParameters.java
    symbols: [LinguisticsParameters, profile, language, stemMode, removeAccents, lowercase]
  - path: linguistics/src/main/java/com/yahoo/language/simple/SimpleTokenizer.java
    symbols: [SimpleTokenizer, tokenize, isAtTokenBoundary, processToken]
  - path: linguistics/src/main/java/com/yahoo/language/simple/SimpleTokenType.java
    symbols: [SimpleTokenType, valueOf]
  - path: document/src/main/java/com/yahoo/document/datatypes/StringFieldValue.java
    symbols: [StringFieldValue, clone, setSpanTree, getAnnotationMode]
  - path: docprocs/src/main/java/com/yahoo/docprocs/indexing/IndexingProcessor.java
    symbols: [IndexingProcessor, processDocument, process]
  - path: indexinglanguage/src/test/java/com/yahoo/vespa/indexinglanguage/expressions/TokenizeTestCase.java
    symbols: [TokenizeTestCase, requireThatValueIsAnnotated, requireThatCasingCanBePreserved, requireThatLongWordIsDropped, testLinguisticsProfile]
---

# TokenizeExpression：把语言分析写进标注，让原文继续可展示

## 先讲个场景

一个字段同时用于展示与全文检索。用户看到的 `mIXed` 不要被改成小写词项清单，而检索时更希望用规范后的词去命中；不同语言还需要不同的分词规则。增加一个布尔变量 `tokenize=true`，并把 `mIXed` 从字符串表里删掉，结果是界面无法再展示原文，而调用这个算子也不会根据布尔值决定走哪条语言。

这里 `tokenize` 是对当前字符串值做语言学标注的命令。我们关注它怎样组装参数、复制原值、调用分词器，以及什么标注最终会被送给索引路径。字段在 schema 中采用的语言设置怎样和脚本参数相遇，会在后文展开；两者并不由一条简单、笼统的“脚本总优先”规则覆盖所有配置。即使原文没有改动，同形的词项也可能因为大小写、词干和限额变为零个、一个或多个，所以验证时必须同时观察显示用文字与检索用的标注，而不能只比较原字符串是否一致。

## 一句话职责

`TokenizeExpression` 要求字符串输入并返回字符串值。它克隆当前值，将副本装入上下文，再委托 `LinguisticsAnnotator` 根据语言学依赖和 `AnnotatorConfig` 运行分词与标注。它本身不把字符串改成词数组，不把词项直接送进倒排表，也不在 `doExecute` 中读取一批文档或调用模型。

## 机制是什么

### 名字是分词，产物却是带结构的字符串

`Token` 的接口既提供原始形式和索引用词字符串，也有起始偏移、词类型与可能的词干。`SimpleTokenizer` 的 `processToken` 把规范化和变换处理后的值写回 `Token`，却为它保留原始片段长度。Vespa 需要显示的数据和检索用的词不必同形，正是这两个层面分开摆放。`TokenizeExpression` 把分析结果通过注解放到 `StringFieldValue` 上，而不是构造 `Array<StringFieldValue>`。下游拿到这个字段时，字面值仍可直接用于展示，索引路径则读取标注。更换分词设置时，不能只看原字符串决定实际命中，须跟踪这次执行产生的词项与位置。对简单存储而言，多个词项复用的区间并不需要各复制一段正文；完整树里的注解则可以同时指向同一区间。原文和索引词分离，说明多个检索候选并不等于多个可见字符串值。

### 字符串不变并不减少内容变化可能

算子拿到的是 `StringFieldValue`；先在上下文换入 clone，再对 clone 的标注做修改。`StringFieldValue.clone` 本身会按标注模式复制对象结构，简单标注逐项搬入，完整树逐树复制；执行上下文的 `setCurrentValue` 只是换引用。相对地，若只改原字符串的内容，底层 `StringFieldValue` 的赋值路径还会清空旧标注，因为它已不对应新文本。区分哪些动作改正文、哪些动作把词项保存在正文旁边，才不会把“字符串没有变化”误读为“对象或索引没变化”。

### 语言和配置在调用之前就已是输入

`TokenizeExpression` 的缺省实现不是“如果找不到语言就停”。它的 `context.resolveLanguage(linguistics)` 给出 `Language`，随后由 `Optional.ofNullable` 和 `ifPresent` 设置到参数副本。`ExecutionContext` 的解析先看显式赋值、再看已探测值，最后在可探测时缓存检测结果；它会回退到英语。该方法不会返回 null，因此源码中条件式判空并不表示在执行时缺少语言就跳过分词。语言名不代表所有语言学组件都会调用独立语言识别服务，真正实现取决于所提供 `Linguistics`。

## 数据结构长什么样

**表达式本身只有两个依赖槽。** `linguistics` 提供分词、归一化等语言能力，`config` 是处理参数的载体；没有逐文档的词项表，也没有另存一份最终文档。`getLinguistics` 与 `getConfig` 直接给出它们。`AnnotatorConfig` 保存 `profile`、`language`、`stemMode`、`removeAccents`、`lowercase` 和长度、词项次数及替换字符阈值。构造 `AnnotatorConfig()` 默认英语、`StemMode.NONE`、不移重音、执行小写化；真实脚本可以覆盖这些值。`TokenizeExpression.doExecute` 又制作了 `new AnnotatorConfig(config)`，因此随后对语言字段的覆盖不写回长期共享的配置载体。

| 片段 | 类型、取值或生成方式 | 对执行的意义 |
|---|---|---|
| 输入过滤参数 | `maxTokenizeLength` | 传给注解器前用于裁剪待分析文本；不是用于删掉已输出的长词 |
| 词项长度参数 | `maxTokenLength` | 对候选词项检查长度；与上一项在不同位置处理 |
| 同形词频参数 | `maxTermOccurrences`，`TermOccurrences` 为每次调用创建 | 每篇被处理的字符串单独累计；对普通模式限制同一索引词出现次数 |
| 模型与大小写选择 | `profile`、`language`、`stemMode`、`removeAccents`、`lowercase` | 经 `asLinguisticsParameters` 形成 `LinguisticsParameters` 记录 |
| 原始取值 | `StringFieldValue` 与可选的标注容器 | 最终保存原文、TERM 与可选类型等；不是直接保存 `Token` 列表 |
| 传给分词器的参数 | `LinguisticsParameters(profile, language, stemMode, removeAccents, lowercase)` | 原生 record，有五个明确字段；长短限制不由这一层校验 |

其中配置有两个不同用途：一部分由注解器在语言分析结果到达之后检查，一部分以五元组形式交给可替换的分词实现。因此同一个配置对象不是已经处理好的 token 列表，worker 执行的时间也不由对象初始化触发。`profile` 可以是空，表示使用相应语言学组件的默认档；`language` 在配置类上有默认英语，但 `doExecute` 充当最后传入者，令此次实际语言来自执行上下文。作为结果，不能直接用公开的 `getConfig().getLanguage()` 代替执行时传给分词器的语言。`stemMode`、大小写与去重音模式则随这两层配置传递。这个布局也解释了为什么更换字面值大小写与修改原始正文不在同一字段上发生。

**槽位不同，含义也不同。** `AnnotatorConfig.maxTokenizeLength` 与 `maxTokenLength` 有独立命名，后者在 `LinguisticsAnnotator` 按候选词判断；不能把 `max-length` 参数写成对被截后全串一概如此。重音消除、大小写与词干在语言学层面产生候选词项，而不是直接截断展示值的字符串。`lowercase` 是参数名，它可以通过多种语言学组件的实现影响词项。

**类相等判据不等于所有配置相同。** `TokenizeExpression.equals` 比较 `config.equals(other.config)`，没有像绑定 embedder 名字那样单独比较语言学引用；`hashCode` 同样使用 `config`。所以按源码，语言学实例相同但配置不同，不判等；而 `SimpleLinguistics` 与另一个语言学实现未必被这一 `equals` 区分。不用这个 `equals` 去证明更换语言学实现不会改变执行结果。两个配置被声明相等，也只说明其字段比较相等，真正的 `Linguistics` 仍可以在下一层决定允许哪些词干模式和例子怎样落地。

<figure class="wiki-viz" data-viz="vespa-tokenize-call" data-kind="step-machine" data-title="一次 tokenize 调用：参数构建、复制值、语言学分析、标注回填"></figure>

## 怎么实现的

### 从语法和默认配置到被选中的参数集合

`IndexingParser.jj` 的 `tokenizeExp` 用当前 `globalAnnotatorConfig` 作起点；语法里可以解析一个 `annotatorConfig()`，该规则先复制全局配置，再按写入的选项修改，结果交给 `TokenizeExpression`。现有语法分支包括 `STEM`、`PROFILE`、`MAX_LENGTH`、`MAX_OCCURRENCES`、`MAX_TOKEN_LENGTH`、`NORMALIZE` 与 `KEEP_CASE`，例如 `tokenize normalize profile:"p1" stem:"BEST"` 会建立带参数的文字表示；`TokenizeTestCase.testLinguisticsProfile` 用替身分词器记录收到的 `LinguisticsParameters.profile()`，确认该字段不是仅供打印。`toString` 调用配置的 `parameterString`，只在特定选项偏离默认时输出该选项；配置相等也不等于脚本文本逐字相同。

`ScriptManager` 从字段语言配置等建立全局注解参数。在它构造解析上下文时，会将配置里的最大词项次数、字段匹配最大长度、替换字符比率与数量放到 `parserContext.getAnnotatorConfig()`。`MAX_LENGTH` 的语法调用会设置 `maxTokenizeLength`；`maxTokenLength` 属于另一组入口与默认值，不应只看到语法中两个名字相近就认定它们改写同一个配置。`TokenizeExpression` 生成文本的 `parameterString` 对两类长度输出不同关键字，这也是可观测字段分离之处。

### 先截分析范围，再交分词器

`TokenizeExpression.doExecute` 把当前值克隆，换入上下文，复制 `AnnotatorConfig`；语言若由 `resolveLanguage` 返回就设置到副本。接下来构造 `new LinguisticsAnnotator(linguistics, contextualizedConfig)`，调用 `annotate(output, context.getDocumentId().orElse(null), context.isReindexingOperation())`。`.orElse(null)` 很重要：文档号可以为空，而这并不必然阻止分析，只影响特定提示与异常日志。新建的注解器不在这三行里公开决定是否应继续索引，也不直接决定文档按什么方式写到倒排。

`LinguisticsAnnotator.annotate` 才从 `factory.getTokenizer()` 取实现，先将超过 `maxTokenizeLength` 的 Java 字符串按码点压到前缀，再把语言学参数交给分词器。这是给输入设范围，而不是把输出全文截短。它接收分词器产生的 `Iterable<Token>` 后再分简单与完整标注路线；从接口看它可能是惰性的，不必先整体转 list。

### 按文本类别判边界，词项可另作规范化

在 `SimpleTokenizer` 的例子中，识别边界看相邻字符类型，而不是只以空格切开。`SimpleTokenType.valueOf` 把字母、组合标记等分成 `ALPHABETIC`，十进制数字等归 `NUMERIC`，若干符号是 `SYMBOL` 或 `INDEXABLE_SYMBOL`，分隔符归 `SPACE`，通常标点归 `PUNCTUATION`。`isAtTokenBoundary` 在索引符号参与时断界；其余情况则在任一侧不可索引时断界。因而字母串中的数字可能在边界转成自己的一份词元，不间断的一串字母持续延伸，不应硬说所有简单分词都会拆掉每段数字。多种实际语言的规则由注入的 `Tokenizer` 实现负责，替换语言学接口比绕过它更直接。

`processToken` 的顺序对理解“默认分词”和“脚本分词”的差别更有帮助。原字符边界切出 `original`，先做规范化；`parameters.lowercase()` 为真再做小写，`removeAccents()` 为真时按给定语言掉重音，`stemMode() != StemMode.NONE` 时让实现的词干器处理。得到的索引词填到 `tokenString`，原片段、结束位置和偏移没有因这段处理而改型。也就是说 `KEEP_CASE` 通常改变的是候选词项，非改回原文大小写；示例中原始 `mIXed` 即使标注词项为 `mixed`，展示的字符串仍可以留着小写与大写混排。

### 特征处理、新值回填与字段落点分开

`AnnotatorConfig.asLinguisticsParameters()` 只是打包配置；具体语言学后端处理会返回 token 原始形式、偏移、索引词甚至词干。`StemMode` 的枚举注释说明实现可以提供较小的等价模式集合，某组件把 `BEST` 归并成 `DEFAULT` 不等于它完全没处理。对少数会额外产生词干的组件，`LinguisticsAnnotator` 在后处理阶段选取普通词项、原形规范化或其他词干，要按 `lowercase`、`stemMode` 及逐项参数规则看；只在调用 `TokenizeExpression` 的 11 行中找形态变化只能看到调用规则，不能推出所有语言学词干算法。

<figure class="wiki-viz" data-viz="vespa-tokenize-options" data-kind="state-diff" data-title="同一原文、改变一种语言处理参数，只有标注中的候选词项随规则改变"></figure>

执行成功并不等于字段已被加入 Writer 或倒排已看到该值。这里更换的是 `ExecutionContext` 的当前值，输出字段名是语句层的独立事情；前端处理器规范多个操作并执行脚本，再把非空结果放入待写的操作列表。字段上如果参加摘要与索引，各自路径决定如何利用字符串与标注。相同词项也不保证每处都作为字段值被持久化，因为那要看该字段保存了什么以及所选索引是否读取这些分析结果。

这一步以标注为主，不应把分析文字视作整个文档的新正文。分派对象的语言识别结果、字段长度、词项重写及异常都可能改变局部结果。

<figure class="wiki-viz" data-viz="vespa-tokenize-errors" data-kind="flow-chart" data-title="语言学异常的边界：检测、跳过或抛错与后续 IndexingProcessor 回报分开"></figure>

## 一次操作里数据怎么变

取 `IndexingProcessor.processDocument` 输入一篇文章、脚本需要的字段值已经是 `StringFieldValue`，这里只追踪 `tokenize` 把词项放进该值的过程。假定词语是 `mIXed`，使用小写词项的简单标注路线；不把这个示例推广到特定语言软件真实词干结果。

1. **规则在表达式上先确定。** 语法产生 `AnnotatorConfig`，解析上下文还设有全局限制，`TokenizeExpression` 持有配置副本。`setStatementOutput` 是语句职责，不参与这个小类的分词调用。源值必须出现在实际文档字段或已设置的当前值中，仅有一个配置好的算子并不足以自称已处理完数据。
2. **克隆文字和已有标注。** `doExecute` 先取当前字符串，原值和克隆分开。按 `StringFieldValue.clone` 实现，简单词项、完整树在可存在时分别复制并保持模式互斥；不是只把原文复制而把结构和旧词项完全共享。随后 `setCurrentValue` 让语句的当前值指向副本。
3. **补齐本次语言参数。** `new AnnotatorConfig(config)` 解开与共享配置的引用绑定并清除先前可以带出的 `language`，`context.resolveLanguage` 取出的语言再赋回去；其余大小写、长度、词干选择等不能自作主张全部重置。此时按本次配置构造注解器，传入重新解析的语言、文本身及重排与截止上下文方法没有要求新的后端工作。
4. **语言学为文本产生候选词。** `annotate` 取分词器，把输入裁成规定范围，并检查替换字符。Tokenizer 按语言文字规则产生 token，随后注解器遍历词项，对词元和输入区间取舍。即使某些词项大小写变了，字串成员 `value` 未被这份循环更改；新结果可以同时含同一原文和不同词项。
5. **生成标注并送回上下文。** 普通单值简单路径在临时 `SimpleIndexingAnnotations` 中增加 `(from, length, termOverride)`；只有当仍有可用标项才装入按该类实现，完整路径则对树补充区间与注解。随后整个克隆值成为下一步下游的输入；继续 `index`、`attribute` 或 `summary` 才各走落点。若模型运行失败而分词方法已换入当前值，仍不能据这个局部变化认定持久层已做了相同操作。

## 关键取舍

### 保留原文，让语料规范与显示样式共存

直接的字符串变换会损失大小写与重音等用户可能想保存的形式；用 annotations 给同一原文加词项，是保存展示形式与建立检索形式之间的分层。额外成本是对象结构、序列化支持与访问者；读者需要取标注，幸好生产默认与回退路径已经分开。简单模式用扁平表示便于索引，完整模式保留更丰富的树结构；不要为了展示而强行把索引词当正文回写，也不要把原值全字段改写成规范化正文。

### 别名低负担，但限制条件不能抹平

字段语言配置可在语法层面提示要使用哪个语言学资源；脚本提供更细的按语句参数、profile 和限制。可以让同一篇文章对不同字段选择不同处理，但脚本覆盖不是“只要写了 `tokenize`，所有上层语言行为都无条件按它”。既有字段属性、后端词汇分析器与查询处理仍参与最终检索，其中有些共享语言模型，有些不采用全面的树形 TOKEN_TYPE 数据。调分词需要同时核验落点使用哪个分析器与查询模式，而不是仅看脚本打印出来的一行。

### 按步分析保留原位置，但词干不保证一对一

`tokenize` 处理的是一份 `StringFieldValue`；字段可多名值时会按实际的文档映射参与循环，但不会把脚本目标悄悄改成任意结构类型。为 token 设原始片段长度和偏移，可以在派生词上仍能把出现位置关联到原文。若一个词项有多种词干、原形和限定词映射，注解路径可能保存多个同区间或不同词项候选；只有语言学后端产生相应词干时才生成这些候选。若语言学阶段返回一个词项没有多条词干，后处理仍可以给出一个确定的索引词。某些模式还会触及同形词的次数限制。词条数不能直接把文本字符数做除法当答案。实现在规模分配、通用约束和语言专用规则之间有取舍，换组件会有可察觉差异。

**原字面值与词项是两套读法。** `StringFieldValue.getString` 给出供展示的原文字符串；查找用于索引的文本，需要读取或交出其词项及标注。`AnnotatorConfig` 里的 `lowercase` 等处理属于这种分析后的形式，不是改写展示字面值。若还要把计算值写进另一字段，应通过后续输出表达式安排，而不是单凭对这个对象调用分析就假定有两份普通字符串字段。保留下来的标注还可能以不同方式进入不同的存储消费者，具体读取时需确认下游确实消费了它们。这样读数据，才能理解“一个字符串”为何能同时对应多种检索观察。

## 边界与常见误解

- **“缺语言就静默回退，因此所有组件保持默认；或反过来，设了语言就杜绝任何回退。”** `resolveLanguage` 在缺少可用语言学对象时返回英语；存在对象时，检测结果为空或 `UNKNOWN` 也有英语回退。是特定对象的提示和返回决定行为，语言学实现可能根本不用检测器。不能把 `TokenizeExpression` 的一句 `ofNullable` 说成存在“没有语言分支就不分”的静默路径。
- **“tokenize 后面的后续算子读不到词，也无法决定字段格式。”** 后续算子仍拿字符串当前值，词元是注解。字段可以配摘要和倒排等不同角色；本文不把结果框定成只能写入索引。保存到属性并不自动把词元变成数值、张量或一个可独立的列表列。
- **“解码后的正文被改为规范化后的值，`KEEP_CASE` 直接取消所有处理。”** 原文 stanza 是原字串与标注并存；保留大小写主要控制候选索引词的改写。规范化、是否移除重音符、特定语言学组件的词干法等可能仍按配置工作。不能拿一个大小写样例替代所有分析结果的比较。
- **“参数相等则输出相同，无论哪种语言学实现。”** 表达式 `equals` 不比较语言依赖身份；`Tokenizer` 与词干模块都是注入接口，模式可被后端映射或扩展规则改变。真正的数据核对要看相应后端和实际标注，不能用表达式相等推断所有模型、语言或区域处理相同。
- **“任何异常都与分词无关，或者分词失败可以不加限制继续做。”** 注解器对疑似二进制替换符可按配置抛无效输入，重排时也可选择记录并跳过。`IndexingProcessor.process` 会把确知的输入、过载、超时异常转为相应进度；其他错误照路径处理。不同的形容词只负责配置，不保证是对完整文档的原子事务或能代替查询端一致性验证。

## 源码落点

| 源码 | 关键证据 | 作用 |
|---|---|---|
| [TokenizeExpression.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/TokenizeExpression.java#L16-L53>) | 两依赖字段、类型核验、克隆值、参数副本与语言传递 | 整个入口控制流 |
| [IndexingParser.jj](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/javacc/IndexingParser.jj#L902-L929>) | `tokenizeExp` 从全局配置起步，语法选项复制与改写 | 实际可用的脚本配置 |
| [AnnotatorConfig.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/linguistics/AnnotatorConfig.java#L16-L46>) | 默认参数、长度与词项限制 | 实际问题不是一张布尔开关 |
| [AnnotatorConfig.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/linguistics/AnnotatorConfig.java#L171-L188>) | 五字段 `asLinguisticsParameters`；打印与本类比较 | 哪项供分析、哪项只在表达式可能参与比较 |
| [LinguisticsAnnotator.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/linguistics/LinguisticsAnnotator.java#L100-L137>) | 截输入、可疑二进制、tokenize、两路回填 | 执行主链 |
| [LinguisticsAnnotator.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/linguistics/LinguisticsAnnotator.java#L140-L209>) | token 过滤、词干分支、覆盖词项和按次计数 | 语言学词项如何落成索引标注 |
| [SimpleTokenizer.java](</D:/opensource-repos/vector/vespa/linguistics/src/main/java/com/yahoo/language/simple/SimpleTokenizer.java#L67-L135>) | 字符类型边界、归一化→大小写→重音→词干 | 不是按空格或固定长度切的简单示例 |
| [LinguisticsParameters.java](</D:/opensource-repos/vector/vespa/linguistics/src/main/java/com/yahoo/language/process/LinguisticsParameters.java#L16-L28>) | profile、language、stemMode、两个布尔参数的记录 | 语言层可明确传递的参数 |
| [TokenizeTestCase.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/test/java/com/yahoo/vespa/indexinglanguage/expressions/TokenizeTestCase.java#L68-L138>) | 字串不变、大小写覆盖、长词被丢、profile 传递 | 可核对的边界与验证点 |
| [StringFieldValue.java](</D:/opensource-repos/vector/vespa/document/src/main/java/com/yahoo/document/datatypes/StringFieldValue.java#L171-L211>) | 按表示模式克隆注释和值 | 为何原值不必然跟着被改 |
| [ScriptManager.java](</D:/opensource-repos/vector/vespa/docprocs/src/main/java/com/yahoo/docprocs/indexing/ScriptManager.java#L84-L98>) | 全局注解参数从哪里设置 | 脚本参数不是没有上层约定 |

## 参考

- [Vespa：索引语言参考](https://docs.vespa.ai/en/reference/indexing-language-reference.html)：tokenize 表达式的语法与选项背景。
- [Vespa：语言处理](https://docs.vespa.ai/en/linguistics.html)：分词器、变换、词干与多语言分析的概念范围。
- [Vespa：全文检索](https://docs.vespa.ai/en/linguistics-in-detail.html)：词项及标注在检索中的使用背景，本文对脚本行为以具体源码为准。

## 与主核 / AI 的关系

分词在词法层面给文本附可索引词项，与推断语义向量是两条不同链。`TokenizeExpression` 不调用嵌入器，不分配张量列，也不建立近邻图；它的配置是对语言处理和词的约束，不是模型训练超参。向量召回、混合排序或生成回答可以另外使用这些字段与检索结果，但不会让这个类承担查询规划或同样应用脚本。保持字面值与词元分离，是让模型与检索系统既能读到原文表示，又能对同一篇文档按各自模式利用其内容的一条清晰边界。
