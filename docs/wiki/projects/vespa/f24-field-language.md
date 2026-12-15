---
project: vespa
feature: field-language
title: 字段语言设置：分词与语言相关处理
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/schema/document/SDField.java
    symbols: [SDField, setIndexLinguisticsProfile, getIndexLinguisticsProfile, setSearchLinguisticsProfile, getSearchLinguisticsProfile, setNormalizing, getNormalizing]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/SetLanguageExpression.java
    symbols: [SetLanguageExpression, doExecute, setLanguage, toString]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/TokenizeExpression.java
    symbols: [TokenizeExpression, doExecute, AnnotatorConfig, LinguisticsAnnotator, resolveLanguage]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/LowerCaseExpression.java
    symbols: [LowerCaseExpression, doExecute, toLowerCase]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java
    symbols: [ExecutionContext, resolveLanguage, getLanguage, setLanguage, detectLanguage, clear]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/linguistics/AnnotatorConfig.java
    symbols: [AnnotatorConfig, DEFAULT_MAX_TERM_OCCURRENCES, getLowercase, getStemMode, asLinguisticsParameters, setLanguage]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/linguistics/LinguisticsAnnotator.java
    symbols: [LinguisticsAnnotator, annotate, tokenize, getTokenizer, TermOccurrences]
---

# 字段语言设置：分词与语言相关处理

## 先讲个场景

你给一个 `title` 字段开了全文索引，喂进去一段德语文本 `"Straßenbahn"`。查询端用户输入 `strassenbahn`，满心期待命中，结果一条也没有。反过来，你同样的字段喂 `"running"`，查询 `"run"`，却因为词干化差异时好时坏。问题不在倒排，而在**切词规则**：德语 `ß` 的折叠、英语 `-ing` 的词干化、中文没有空格时的切分边界，都是语言相关的。Vespa 的做法是把语言当成执行上下文里的一等状态：索引脚本先 `set_language "de"` 把语言写进上下文，随后的 `tokenize` 从上下文取语言，把该语言的分词器、词干器与大小写折叠规则套到文本上，产出一串词元；查询端用同一套脚本处理查询词，两边词元对上才能命中。

这里有个特别隐蔽的失败模式：语言设错不会报错。字段被当成另一种语言切词，倒排里存的是那套规则下的词元，查询词按查询侧规则切出的词元对不上，于是**静默漏结果**——日志干净、服务正常、只是召回变少。更麻烦的是「没设语言」的路径：它并不像直觉那样走某个通用切分器，而是进入上下文的自动检测，探测不到才回落到一个确定值。本章沿 `SDField` 的语言声明 → `SetLanguageExpression` → `ExecutionContext` → `TokenizeExpression` → `LinguisticsAnnotator` 这条链，把「语言从哪来、怎么影响切词、为什么设错是静默的」讲清楚。

## 一句话职责

字段的语言通过 `SDField` 的 index/search linguistics profile 与索引脚本里的 `set_language` 声明；`ExecutionContext` 保存显式或探测出的 `Language`，`TokenizeExpression` 把它注入 `AnnotatorConfig` 交给 `LinguisticsAnnotator` 调对应语言的 `Tokenizer` 切词，大小写折叠与词干化同走这套规则，喂数据与查询复用同一脚本。

## 机制是什么

### 语言是上下文状态，不是字段的一个静态标签

`SDField` 上确实有语言相关的声明字段：`indexLinguisticsProfile` / `searchLinguisticsProfile`（喂与查各自的语言 profile）、`indexLinguisticsTokens` / `searchLinguisticsTokens`（tokens 模式），以及 `stemming`、`normalizing` 等语言相关开关，各有 getter/setter。但这些只是**声明**：真正决定这一次切词用哪种语言的是运行期的 `ExecutionContext`。它持有 `assignedLanguage`（显式设置）与 `detectedLanguage`（探测得到）两份状态，`getLanguage()` 优先返回前者、否则后者；`resolveLanguage(linguistics)` 则按「显式 → 探测 → 探测一次并缓存 → 回落」的顺序取值。

`SetLanguageExpression` 是把声明写进上下文的那一步。它的 `doExecute` 很直接：当前值为 null 就 `setLanguage(Language.UNKNOWN)`，否则 `setLanguage(Language.fromLanguageTag(String.valueOf(context.getCurrentValue())))`，把像 `"de"`、`"zh-CN"` 这样的语言标签解析成 `Language` 枚举。`toString()` 返回 `set_language`，这就是索引脚本里那一条语句的名字。`isMutating()` 为 false——它改的是上下文的语言状态，不改当前文本值。

### 切词把上下文语言注入注解器

`TokenizeExpression.doExecute` 先把当前 `StringFieldValue` 克隆一份设为新当前值，然后 `new AnnotatorConfig(config)` 复制一份配置，用 `Optional.ofNullable(context.resolveLanguage(linguistics)).ifPresent(contextualizedConfig::setLanguage)` 把上下文语言写进这份配置，最后造 `LinguisticsAnnotator` 调 `annotate(output, docId, isReindexingOperation)`。注意它用的是**拷贝出来的 contextualizedConfig**，不改动原配置——同一段脚本处理多篇不同语言的文档时，每篇各自解析语言、各自注解，互不污染。

`LinguisticsAnnotator.annotate` 先从 `factory.getTokenizer()` 取分词器，把输入按 `config.getMaxTokenizeLength()` 截断（过长文本只切前一段），`checkLikelyBinaryData` 挡掉疑似二进制内容，再 `tokenizer.tokenize(input, config.asLinguisticsParameters())` 得到 `Iterable<Token>`；随后建 `TermOccurrences` 限制同一词元出现次数，走简单注解路径或完整的 SpanTree 路径。大小写折叠与词干化在这两条路径里都按 `config.getLowercase()` 与 `config.getStemMode()` 执行——所以「语言相关处理」不只是切边界，`ß` 怎么折、`-ing` 怎么削，都随这份配置走。

<figure class="wiki-viz" data-viz="vespa-lang-token-machine" data-kind="step-machine" data-title="按语言规则把文本切成词元的推进过程"></figure>

### 喂与查共用一套规则

索引期与查询期都跑同一份索引语言脚本：查询词进 `ExecutionContext`，同样执行 `set_language`、`tokenize`、`lowercase`，产出查询侧词元，再去倒排里找 posting。只有两侧切出同一个词元才会命中。这正是语言设错静默漏结果的原因：喂时按 A 语言切、查时按 B 语言切，两边各自都能成功跑完、各自都产出合法词元，只是集合不重叠——没有任何一层会报「你的语言不匹配」。

### 它不解决什么

这套链不保证跨语言等价：`"Straßenbahn"` 与 `"strassenbahn"` 是否同词，取决于该语言分词器与大小写折叠怎么做，脚本层不替你做语言间归一。它也不探测查询词的语言可靠性——短查询词的自动检测可能判错，除非显式 `set_language`。它更不管排序表达式里的字符串比较：那是 `LowerCaseExpression` 之类的脚本表达式按 `LinguisticsCase.toLowerCase` 做的折叠，与分词器不是同一条路径。

## 数据结构长什么样

### SDField 上的语言声明位

`SDField` 有四个语言相关字段：`indexLinguisticsProfile`、`searchLinguisticsProfile`（String，指向语言 profile 名），`indexLinguisticsTokens`、`searchLinguisticsTokens`（`TokensMode`），分别有 `setIndexLinguisticsProfile`/`getIndexLinguisticsProfile` 等读写方法；另有 `Stemming stemming`（词干模式，null 表示用 schema 默认）与 `NormalizeLevel normalizing`（口音归一化等）。这几项在派生期被读进 cfg，决定默认的语言处理策略；如果索引脚本里写了 `set_language`，则以运行期上下文的显式语言为准。

### ExecutionContext 的两份语言状态

`ExecutionContext` 持有 `assignedLanguage` 与 `detectedLanguage` 两个 `Language`。`setLanguage(Language)` 写前者并要求非空；`getLanguage()` 返回「显式优先、否则探测」；`resolveLanguage(Linguistics)` 依次试显式、探测、 linguistics 为 null 时返回 `Language.ENGLISH`、否则调 `detectLanguage` 探测。`detectLanguage` 用 `linguistics.getDetector().detect(text, null)`，探测为 null 或 `UNKNOWN` 时回落到 `ENGLISH`，并把结果按文本缓存——源码注释写明语言探测开销大，缓存是必要的。`clear()` 每条索引语句后清掉变量与 `detectedLanguage`，但**不清 `assignedLanguage`**：注释明确「set_language should affect the following statements」。

### AnnotatorConfig 的语言与处理开关

`AnnotatorConfig` 的默认构造把 `language` 设为 `Language.ENGLISH`、`stemMode` 设为 `StemMode.NONE`、`removeAccents=false`、`lowercase=true`，其余 `maxTermOccurrences`、`maxTokenLength`、`maxTokenizeLength`、`maxReplacementCharactersRatio`、`maxReplacementCharacters` 从 `IlscriptsConfig` 默认值读取。这几个上限不是随手写的常数：静态初始化块用 `new IlscriptsConfig(new Builder())` 取默认值，意味着长度与重复数限制跟随全局配置，而非每个字段单独配。`setLanguage(Language)` 覆盖语言，`asLinguisticsParameters()` 把这份配置转成分词器参数，其中 lowercase、stemMode、removeAccents 会一并带进去。拷贝构造 `AnnotatorConfig(other)` 复制全部字段，正是 `TokenizeExpression` 每次切词前用的那一版——它先复制再改语言，保证原配置不被单次切词污染。

### 词元注解的落点

`LinguisticsAnnotator` 给 `StringFieldValue` 挂注解：简单路径 `annotateSimple` 造 `SimpleIndexingAnnotations` 扁平数组，逐 token 调 `addAnnotationSimple`；完整路径 `annotateFull` 建 SpanTree、逐 token 调 `addAnnotationSpan`。两条路径都读 token 的 `getOrig()`、偏移与词元，按 `config.getLowercase()` 决定是否 `toLowerCase`。所以「词元长什么样」在语言设置之外还受 lowercase、stemMode、maxTermOccurrences 三者共同约束。

把这几份数据结构按「谁持有、谁写、谁读」排一遍更容易看清责任边界。`SDField` 的语言声明是部署期写入、由派生阶段读走，运行期不再回读；`ExecutionContext` 的两份语言状态是每条索引语句运行期写入、由 `resolveLanguage` / `getLanguage` 读走，并且在语句之间部分保留；`AnnotatorConfig` 是 `TokenizeExpression` 每次执行时临时拷贝、当场注入语言、交给注解器读走后即弃；`StringFieldValue` 上的注解则是切词产物，由索引输出表达式读走写进倒排。四者生命周期各不相同：声明是静态的、上下文是请求/文档级的、配置是单次 tokenize 级的、注解是单个字段值级的。把它们混成「语言配置」一件事想，就会误判「为什么明明设了语言，某条查询却没生效」——很可能是那份状态不在同一层、已经随 `clear()` 或表达式边界失效了。

<figure class="wiki-viz" data-viz="vespa-lang-split-diff" data-kind="state-diff" data-title="同一文本在两种语言规则下切分结果的对比"></figure>

## 怎么实现的

### 第一步：声明落到字段

`.sd` 里的语言 profile 通过 `setIndexLinguisticsProfile` / `setSearchLinguisticsProfile` 落到 `SDField`；若在索引脚本里写 `set_language "de"`，则由解析器生成 `SetLanguageExpression` 挂进脚本。两者分工：profile 是派生期配置，脚本语句是运行期动作。派生阶段 `IndexingScript.derive(schema)` 还会先 `fieldsSettingLanguage(schema)` 找出含 `SetLanguageExpression` 的字段——若恰好只有一个，就把它的脚本当成全局脚本先加进去，并在逐字段派生时跳过它，注释写的是「Assume this language should be used for all fields」。

### 第二步：set_language 写上下文

`SetLanguageExpression.doExecute` 把当前值当语言标签解析：null → `Language.UNKNOWN`，否则 `Language.fromLanguageTag(...)`。`Language.fromLanguageTag` 对 null 或未知标签返回 `UNKNOWN`。写入的是 `ExecutionContext.assignedLanguage`，因此后续同一次索引语句里的所有切词都用它。

### 第三步：tokenize 解析语言

`TokenizeExpression.doExecute` 克隆当前值、复制 `AnnotatorConfig`、用 `context.resolveLanguage(linguistics)` 取语言并 `setLanguage` 进副本。这一步是「语言从上下文流进分词器」的唯一入口：若上下文已显式设语言，取显式值；否则用探测值；都没有时探测一次并缓存。

### 第四步：注解器切词并折叠

`LinguisticsAnnotator.annotate` 取 `Tokenizer`，截断超长输入，`tokenize(input, config.asLinguisticsParameters())` 得到 token 序列，按简单或完整路径给 `StringFieldValue` 挂注解。大小写折叠在两条路径里都按 `config.getLowercase()` 做；词干化按 `config.getStemMode()` 做。产出的词元随后被索引脚本的输出表达式写进倒排目标。

### 第五步：未设语言的回落路径

`resolveLanguage` 的顺序决定了「没设语言」的真实行为： linguistics 为 null 时直接返回 `Language.ENGLISH`；否则探测文本，探测失败也回落到 `ENGLISH`。所以**默认不是某种通用切分器，而是英语**——这是源码事实，与「默认通用切分」的直觉不同。显式 `set_language` 的优先级最高，会跳过探测。

<figure class="wiki-viz" data-viz="vespa-lang-default-fork" data-kind="flow-chart" data-title="未设语言字段走默认规则的分叉图"></figure>

## 一次操作里数据怎么变

拿一个 `title` 字段、索引脚本 `set_language "de" | tokenize | index`，喂入 `"Straßenbahn fährt"`：

1. **入口**：`"Straßenbahn fährt"` 作为当前值进 `ExecutionContext`。此时 `assignedLanguage` 未设、`detectedLanguage` 未设，缓存里也没有这条文本的语言探测结果。
2. **set_language**：`Language.fromLanguageTag("de")` 解析出 `GERMAN`，`setLanguage(GERMAN)` 写入 `assignedLanguage`。当前文本不变，但上下文已经带着语言往下走。
3. **tokenize**：克隆当前值；复制 `AnnotatorConfig`；`resolveLanguage` 见 `assignedLanguage=GERMAN` 直接返回，跳过探测——这也是为什么显式语言零探测开销。
4. **注解**：`LinguisticsAnnotator` 用德语 `Tokenizer` 切出 token（如 `straßenbahn`、`fährt`），按默认 `lowercase=true` 折叠，挂到 `StringFieldValue` 的注解上。索引输出把词元写进倒排。
5. **查询**：用户输入 `strassenbahn`，查询侧跑同一脚本，`resolveLanguage` 取德语规则切词；若德语分词器不把 `ß` 与 `ss` 归一，查询词元与倒排词元不同，命中失败——服务无报错，结果为空。这就是语言设错/折叠差异导致静默漏结果的具体形态。

整条链里没有一步会校验「喂入语言与查询语言是否一致」：两侧各自成功执行、各自产出合法词元，匹配与否完全取决于词元是否相同。这是理解语言相关 bug 的关键。

再看一个对照场景能更清楚地看到 `clear()` 的作用。假设脚本是 `set_language "en" | tokenize | ... | tokenize`，一条索引语句里处理了两段文本。第一段执行前 `assignedLanguage=ENGLISH` 被写下，两段 `tokenize` 都取到它；中间的 `clear()` 只清掉 `detectedLanguage` 与变量，刻意保留 `assignedLanguage`，所以第二段仍按英语切词。若改成不写 `set_language`、让两段各自自动探测，那么第一段探测结果会在 `clear()` 时被清掉，第二段重新探测——同一字段里两段语言不同的文本各按各的探测结果切词，这在同一篇多语文档里是特性而不是 bug。理解了「显式语言跨语句保留、探测语言每条语句重算」，就能解释为什么同样的脚本在两种写法下行为不同。

还有一处值得单独记：缓存是按文本键缓存探测结果，既不区分字段也不区分查询与喂入。同一段文本若既出现在文档里又出现在查询里，两边探测到同一语言是巧合还是必然，取决于探测器的确定性；但显式 `set_language` 完全绕开缓存，所以要求严格一致的场景应当显式声明语言，而不是依赖两段文本恰好探测出同一结果。这个判断对短查询尤其重要——短文本的语言探测最不可靠，也最容易在缓存里留下一个与长文档不同的语言值。

## 关键取舍

**显式语言换确定性，自动探测换零配置。** 写 `set_language "de"` 保证每次都用德语规则，代价是用户必须知道字段语言；不写则走探测，省了配置，但短文本或混合语言可能判错，且探测结果按文本缓存——同一段文本探测一次后就固定下来。

**上下文状态换脚本简洁。** 语言放在 `ExecutionContext` 里，`tokenize` 不用带语言参数，链式脚本读起来干净；代价是 `clear()` 必须小心区分「每条语句清理」与「set_language 跨语句保留」——源码明确不清理 `assignedLanguage`，否则后面的切词就丢了语言。

**配置拷贝换并发安全。** `TokenizeExpression` 每次 `new AnnotatorConfig(config)` 再改语言，不改共享原配置；代价是每个 token 表达式多一次对象复制，但换来同一脚本处理多语言文档时互不干扰。

**回落英语换可预测性。** `resolveLanguage` 探测失败回落 `ENGLISH` 而不是抛错，保证切词总能完成；代价是「没设语言的字段默认按英语处理」这件事容易被误解成通用切分，在中文等无空格语言上就会静默切错。

## 边界与常见误解

- **以为不设语言走通用切分器，其实回落到英语**：`AnnotatorConfig()` 默认 `language=ENGLISH`，`ExecutionContext.resolveLanguage` 在 linguistics 为 null 或探测失败时都返回 `Language.ENGLISH`。中文等语言必须显式设置或用 profile。
- **以为语言设错会报错，其实完全静默**：喂与查各自按规则切词、各自成功，只有词元集合不重叠导致漏结果，没有任何一层报「语言不匹配」。
- **以为 `set_language` 改的是当前文本，其实改的是上下文状态**：`doExecute` 只调 `context.setLanguage(...)`，`isMutating()` 为 false，当前值留给后续 `tokenize` 用。
- **以为 `clear()` 会清掉语言，其实刻意不清 `assignedLanguage`**：源码注释写明 set_language 要影响后续语句；只清 `detectedLanguage` 与变量，缓存保留。
- **以为 tokenize 直接改原配置的语言，其实用的是拷贝**：`new AnnotatorConfig(config)` 后 `setLanguage`，共享的原配置不变，多文档并发处理互不污染。
- **以为大小写折叠是独立的 lowercase 表达式在做且不受语言影响，其实分词器路径也按配置做**：`LinguisticsAnnotator` 的注解路径按 `config.getLowercase()` 折叠 token；脚本里的 `LowerCaseExpression` 另走 `LinguisticsCase.toLowerCase`，两者是不同路径。

再补两个常与 profile 混淆的点。其一，`indexLinguisticsProfile` 与 `searchLinguisticsProfile` 是部署期写进 cfg 的语言配置名，虽然与脚本里的 `set_language` 都影响语言处理，但前者由派生阶段消费、后者由运行期上下文消费；把它们当成同一个开关，就会在「改了 profile 却没生效」时找不到原因——可能脚本里的显式 `set_language` 已经覆盖了 profile 的默认值。其二，`AnnotatorConfig` 的 defaults 来自 `IlscriptsConfig`（`maxtermoccurrences`、`maxtokenlength` 等），在静态初始化块里读取，因此这些长度与重复数上限是全局默认、不是每个字段单独配的；字段级差异只能通过 `set_language` 与 stemming/normalizing 等声明表达。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `config-model/src/main/java/com/yahoo/schema/document/SDField.java` | `SDField` | index/search 语言 profile 与词干、归一化声明位 |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/SetLanguageExpression.java` | `SetLanguageExpression` | 把语言标签写进 `ExecutionContext` |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java` | `resolveLanguage` / `detectLanguage` / `clear` | 显式/探测/回落英语的取值顺序与跨语句保留 |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/TokenizeExpression.java` | `TokenizeExpression` | 拷贝配置、注入语言、调注解器 |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/linguistics/AnnotatorConfig.java` | `AnnotatorConfig` | 语言、大小写、词干与长度上限的默认配置 |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/linguistics/LinguisticsAnnotator.java` | `LinguisticsAnnotator` | 取分词器、切词、挂词元注解 |

## 参考

- [Vespa 源码：SetLanguageExpression.java](https://github.com/vespa-engine/vespa/blob/master/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/SetLanguageExpression.java)：语言写入上下文的原始实现。
- [Vespa 文档：语言处理](https://docs.vespa.ai/en/linguistics.html)：语言、分词、词干与大小写折叠的配置方式。
- [Vespa 文档：索引语言](https://docs.vespa.ai/en/reference/indexing-language.html)：`set_language`、`tokenize` 等表达式的语法与顺序。

## 与主核 / AI 的关系

主核里文本分析器通常绑定在列或索引上，查询与写入共用同一个分析器定义；Vespa 把语言放进执行上下文，让同一条脚本按文档语言动态切词，灵活但把「一致性责任」交给了上下文状态的正确传播。对 AI 应用而言，这一页给出一个直接可执行的排查顺序：召回异常时先确认喂入与查询是否用了同一语言规则、显式 `set_language` 是否落在 `tokenize` 之前、以及没有显式语言时回落到英语是否符合预期。给 agent 生成检索 schema 时，默认语言这件事尤其要挑明——不写语言不等于"通用切分"，而是英语，中文或多语言字段必须显式声明，否则会静默漏召回。
