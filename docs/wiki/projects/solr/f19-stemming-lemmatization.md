---
project: solr
feature: stemming-lemmatization
title: 词干还原与词形归并
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/test-files/solr/collection1/conf/schema-analyzer-by-name.xml
    symbols: [porterStem, keywordMarker, removeDuplicates, flattenGraph, synonymGraph, wordDelimiterGraph, lowercase, stop]
  - path: solr/core/src/test/org/apache/solr/handler/FieldAnalysisRequestHandlerTest.java
    symbols: [testHandleAnalysisRequest, PorterStemFilter, jumped, jump, lazi, dog, TokenInfo]
  - path: solr/core/src/test/org/apache/solr/schema/ResolveAnalyzerByNameTest.java
    symbols: [testSchemaLoadingComplexAnalyzer, checkTokenFilterNames, porterStem, keywordMarker]
  - path: solr/core/src/test-files/solr/collection1/conf/schema-rest.xml
    symbols: [PorterStemFilterFactory, EnglishMinimalStemFilterFactory, KeywordMarkerFilterFactory, SynonymGraphFilterFactory]
  - path: solr/core/src/java/org/apache/solr/analysis/TokenizerChain.java
    symbols: [TokenizerChain, createComponents, getTokenFilterFactories]
---

# 词干还原与词形归并

## 先讲个场景

一篇文档写的是「dogs were jumping over the lazy dogs」，用户搜索 `dog jump`。如果索引里存的词项就是原文词形 `dogs`、`jumping`、`lazy`，查询词是 `dog`、`jump`，两边字符串对不上，这篇明明相关的文档会被漏掉。词干还原要做的事，就是在索引和查询两侧都把词形归一到同一个词干：`dogs` 削成 `dog`、`jumping` 削成 `jump`、`lazy` 削成 `lazi`，于是用户的 `dog jump` 就能命中。Solr 里这件事由分析链里的词干过滤器完成，最典型的是 `PorterStemFilterFactory`，还有 `SnowballPorterFilterFactory`、`EnglishMinimalStemFilterFactory` 等选择。这里必须先讲清一个边界：**这些词干算法的实现并不在 Solr 仓里，而在 Lucene 依赖中**——`FieldAnalysisRequestHandlerTest` 断言里出现的类名 `org.apache.lucene.analysis.en.PorterStemFilter` 就说明了归属。Solr 这一侧能看见、也真正负责的，是如何通过 schema 配置装配这些过滤器、如何用 `KeywordMarkerFilterFactory` 保护特定词、如何在两侧保持一致、以及用分析接口把每一步词形变化展示出来。这一页沿着这些可见的机制讲，不去臆测仓里看不到的 Porter 规则细节。

<figure class="wiki-viz" data-viz="solr-stem-chain-flow" data-kind="flow-chart" data-title="词干过滤器在分析链中的位置与两侧路径"></figure>

## 一句话职责

Solr 在字段类型的索引与查询分析链里装配词干过滤器（如 `porterStem`），把不同词形归一到同一词干以扩大召回；`keywordMarker` 负责保护例外词不被削，`removeDuplicates` 与 `flattenGraph` 负责收尾同位置重复词。

## 机制是什么

### 词干过滤器是分析链里的一段 TokenFilterFactory

在 Solr 的分析模型里，词干还原不是一个独立功能开关，而是挂在 `TokenizerChain` 词元过滤器数组里的一段。`schema-analyzer-by-name.xml` 用名字声明了一段典型的英文文本字段：`whitespace` 分词后依次是 `stop`、`wordDelimiterGraph`、`lowercase`、`keywordMarker`、`porterStem`、`removeDuplicates`，索引侧末尾还多一个 `flattenGraph`。`schema-rest.xml` 的 `text_en` 用的是类声明形式 `solr.PorterStemFilterFactory`。两种写法由 SOLR-13593 支持，测试 `ResolveAnalyzerByNameTest.testSchemaLoadingComplexAnalyzer` 用 `checkTokenFilterNames` 逐个断言过滤器名字序列，证明按名解析与按类解析最终得到同一条链。**词干过滤器的位置在 `keywordMarker` 之后、`removeDuplicates` 之前**——这不是随意排的，后面会讲这两个邻居为什么关键。

### Solr 负责装配，Lucene 负责算法

一个必须说清的事实：仓内搜索 `PorterStem`、`SnowballPorter`、`KStem` 等类定义，在 `solr/core/src/java` 下找不到——它们来自 Lucene 的 analysis 模块。Solr 仓里能看到的是配置与装配层：schema 里的 `<filter>` 声明、`FieldTypePluginLoader` 把声明实例化成工厂、`TokenizerChain` 把工厂串成流、分析接口把每层结果回显。测试断言里 `PorterStemFilter` 的完整类名 `org.apache.lucene.analysis.en.PorterStemFilter` 正是这条归属关系的证据。所以本页讲"词干还原怎么在 Solr 里工作"，指的是这条装配与验证链，而不是 Porter 算法本身的规则（那些规则在依赖 jar 里，仓内无从核对，也不该编）。

### 词干还原与词形归并的差别

"词干还原"（stemming）和"词形归并"（lemmatization）常被混为一谈，但手段不同。词干还原是启发式地削掉词缀：`dogs`→`dog`、`jumping`→`jump`、`lazy`→`lazi`（测试里 `lazi` 就是 Porter 对 `lazy` 的输出），它可能产生并非真实单词的词干（`lazi` 就不是英文词）。词形归并则借助词典把词形映射到规范词元（lemma），输出一定是真词，例如 `was`→`be`。Solr 仓里 `PorterStemFilterFactory`、`SnowballPorterFilterFactory` 属于前者，`schema.xml` 里两者都出现；而需要词典的词形归并靠外部资源，`schema-rest.xml` 注释里提到的 `EnglishMinimalStemFilterFactory` 是比 Porter 更温和的折中——削得更少，误伤更小。选择哪一种，本质是召回与精度的权衡：削得越狠，跨词形命中越多，但把不同含义的词并到一起的风险也越高。

### keywordMarker 保护例外词

词干化会误伤：某些词削掉后缀后失去原义，或与另一个词撞车。`KeywordMarkerFilterFactory protected="protwords.txt"` 的用途就是读一份保护词表，给命中的词元打上 keyword 标记，让后面的词干过滤器跳过它们。它在链上必须先于 `porterStem`——若放反了，词已经被削过，保护就无从谈起。`schema-analyzer-by-name.xml` 里 `keywordMarker` 紧跟 `lowercase`、在 `porterStem` 之前，正是这个顺序。这是理解"为什么某些词没被词干化"的第一排查点：先看它是不是在保护词表里。

### 两侧必须挂同一套词干链

词干还原要生效，索引侧与查询侧必须用同一套过滤规则。索引时 `dogs` 被削成 `dog` 存进倒排，查询时 `dog` 也必须走同一削法（对 `dog` 而言是恒等变换）才能命中。若只在索引侧挂 `porterStem`、查询侧漏挂，用户搜 `dogs` 时查询词保持 `dogs`，而索引里是 `dog`，反而漏检。`schema-analyzer-by-name.xml` 的索引与查询两侧都挂了 `porterStem`，`schema-rest.xml` 的 `text_en` 也是两侧都挂——这是配置作者必须自己维持的一致性，Solr 不会自动校验两侧词干器是否相同。

### 位置与同位置重复词

词干化本身不改变词元位置，但它会和同义词、分词组合产生同位置重复词：`synonymGraph` 在位置 0 注入同义词，词干化后两个词可能削成同一个词干，于是位置 0 出现两个相同词项。`schema-analyzer-by-name.xml` 的注释明确写了这点——"Duplicate tokens at the same position (which may result from Stemmed Synonyms or WordDelim parts) are removed"，并在查询侧 `porterStem` 之后挂 `removeDuplicates` 去重。索引侧末尾还有 `flattenGraph` 把词元图压平。这两个收尾步骤说明词干还原不是孤立的一段，它会与链上其他组件相互作用，位置属性与去重是配套的收尾工作。

<figure class="wiki-viz" data-viz="solr-stem-forms-steps" data-kind="step-machine" data-title="多个词形被归到同一词干的过程"></figure>

## 数据结构长什么样

### 测试里的过滤器顺序链

`schema-analyzer-by-name.xml` 的 `text` 字段类型给出了一条完整的顺序链。索引侧：`whitespace` 分词 → `stop` 停用词 → `wordDelimiterGraph` 词边界切分 → `lowercase` 小写 → `keywordMarker` 保护 → `porterStem` 词干 → `removeDuplicates` 去重 → `flattenGraph` 压平。查询侧同样的前七段，但末尾没有 `flattenGraph`，开头多了 `synonymGraph`。`ResolveAnalyzerByNameTest.testSchemaLoadingComplexAnalyzer` 用 `checkTokenFilterNames` 断言索引侧是 `{stop, wordDelimiterGraph, lowercase, keywordMarker, porterStem, removeDuplicates, flattenGraph}`、查询侧是 `{synonymGraph, stop, wordDelimiterGraph, lowercase, keywordMarker, porterStem, removeDuplicates}`。这份断言把"顺序即语义"落成了可执行的契约：任何一段顺序调整都会让测试变红。

### TokenInfo 揭示的词元属性

`FieldAnalysisRequestHandlerTest.testHandleAnalysisRequest` 用 `TokenInfo` 断言每个词元，字段包括词文本、类型、起始偏移、结束偏移、位置增量数组。`jumped` 在 `PorterStemFilter` 之前是文本 `jumped`、偏移 18–24、类型 `<ALPHANUM>`、位置增量 `[5]`；经过词干过滤器之后文本变成 `jump`，偏移仍是 18–24、类型仍是 `<ALPHANUM>`，但位置增量数组变成 `[5, 5, 5, 5]`。这个数组每经过一层过滤器就多一个元素——它记录词元穿过各层的痕迹，是分析接口逐层展示的基础。词干化只改文本，不改偏移与类型，这点从断言里看得清清楚楚：字符偏移保留原文位置，高亮才能定位回原文本。

### 实测的词形到词干映射

同一测试里能读出一组真实变换：`jumped`→`jump`、`lazy`→`lazi`、`dogs`→`dog`，而 `quick`、`red`、`fox`、`over`、`brown` 保持不变。这组例子很有代表性：规则动词过去式、形容词变体、名词复数都被归一，常用词形态保持。查询侧 `fox brown` 两个词经过 `LowerCaseFilter`→`StopFilter`→`PorterStemFilter`，位置增量从 `[1]` 逐层增长到 `[1,1,1,1]`，而文本 `fox`、`brown` 不变——说明词干过滤器对这些已是词干的词做的是恒等变换，但依然在链上留下了位置痕迹。

### 保护词表与外部资源

`keywordMarker` 读的 `protwords.txt` 是一份纯文本保护词表，`schema.xml` 与 `schema-rest.xml` 都引用它。仓里还有 `stemdict.txt`、`compoundDictionary.txt`、`hunspell-test.aff`/`.dic` 等文件，属于需要外部词典的分析组件（如 Hunspell 词干、复合词切分）。这些资源文件与 `porterStem` 这种"无需词典、靠规则"的过滤器形成对照：前者靠规则，零外部数据；后者靠词典，需要随配置一起部署。`FieldTypePluginLoader.readAnalyzer` 通过 `ResourceLoaderAware` 把这些资源注入过滤器工厂——这是资源型词干器能工作的前提。

### 分析接口的逐层 breakdown

`FieldAnalysisRequestHandler` 把文本分析的全过程按层拆开返回：每一层是一个 key（如 `org.apache.lucene.analysis.en.PorterStemFilter`），value 是该层输出的全部词元列表。测试正是据此逐层断言。`testHandleAnalysisRequest` 先取 `indexPart`，断言 `PorterStemFilter` 这一层的 8 个词元，再取 `queryPart` 断言查询文本的分析 breakdown。这种结构让"这个词在哪一层被削了"变成可直接观察的事实，而不是靠猜——排查词干问题时，对比相邻两层的词元文本就能定位是哪一段改写了它。

## 怎么实现的

### 第一步：schema 里声明词干过滤器

配置有两种写法。按类：`schema-rest.xml` 里 `<filter class="solr.PorterStemFilterFactory"/>`；按名（SOLR-13593）：`schema-analyzer-by-name.xml` 里 `<filter name="porterStem"/>`。`ResolveAnalyzerByNameTest.testSchemaLoadingBogus` 断言写错名字会抛 `SolrException`，说明名字解析有严格校验；`testSchemaLoadingClassAndNameTokenizer` 等断言同时写 name 与 class 也会报错。配置的语义是"在这段分析链的这个位置插入一个词干过滤器"，名字或类只是定位工厂的方式。

### 第二步：FieldTypePluginLoader 实例化工厂

`FieldTypePluginLoader.readAnalyzer` 读取 analyzer 节点，把词元过滤器节点交给 `AbstractPluginLoader` 加载。每个工厂实例化时带上 `luceneMatchVersion`（低版本会打弃用警告），按 name 或 className 找到对应的工厂类。`PorterStemFilterFactory` 这类工厂本身不实现算法，它的 `create(TokenStream)` 返回一个 Lucene 的 `PorterStemFilter` 包住输入流——算法在 Lucene 里，工厂只是配置入口。这个分工解释了为什么仓内找不到算法实现：`PorterStemFilterFactory` 在 Solr 侧只是薄薄一层适配。

### 第三步：TokenizerChain 把过滤器串成流

`TokenizerChain.createComponents` 里 `for (TokenFilterFactory filter : filters) ts = filter.create(ts);`，把工厂数组按声明顺序逐层包裹，最后 `new TokenStreamComponents(tk, ts)`。`getTokenFilterFactories()` 把数组原样返回，`ResolveAnalyzerByNameTest` 的 `checkTokenFilterNames` 正是用它回显名字来断言顺序。**过滤器的执行顺序就是数组下标顺序**，没有自动重排：把 `porterStem` 移到 `keywordMarker` 前面，保护就失效了。这一段是 Solr 侧装配的核心，也是本页能讲清的"实现"。

### 第四步：keywordMarker 在词干前打保护标记

`KeywordMarkerFilterFactory` 读 `protwords.txt`，给命中的词元设置 keyword 属性。词干过滤器读到这个属性就跳过该词元，不做削改。链上它必须在 `porterStem` 之前（schema 配置里正是如此）：若词已经被削，标记无从施加。这解释了"为什么保护词没生效"的一大类问题——检查顺序比检查词表更靠前。

### 第五步：词干过滤器改写 CharTermAttribute

Lucene 的词干过滤器从上游读词元，读 `CharTermAttribute` 拿到文本，按各自规则改写后写回，位置增量与偏移保持不变。测试断言 `jumped`→`jump`、偏移 18–24 不变、类型 `<ALPHANUM>` 不变，正是这条行为的实证。因为文本变了而偏移没变，高亮能用偏移定位回原文——用户看到的高亮仍是 `jumped`，但检索用的词项是 `jump`。文本与偏移的分离是理解"为什么高亮显示原文而搜索命中词干"的关键。

### 第六步：索引路径经 initReader 与 createComponents

写入时，`DocumentBuilder.addField` 把字段交给 Lucene 的 `IndexWriter`，后者按字段名从 `IndexSchema.SolrIndexAnalyzer` 取分析器。`TokenizerChain` 先 `initReader` 跑字符过滤，再 `createComponents` 建分词器与过滤器链，词干过滤器在这一步把 `dogs` 削成 `dog` 写进倒排项。这条路径上 Solr 不直接调词干器——它把分析器交给 Lucene，由 Lucene 驱动流，这点与前一页"双分析路径"一致。

### 第七步：查询路径经 TextField.getFieldQuery

查询时，`TextField.getFieldQuery` 调 `getQueryAnalyzer()` 把查询文本切成词项，词干过滤器同样在链上生效。`schema-analyzer-by-name.xml` 查询侧的过滤器序列里 `porterStem` 在 `removeDuplicates` 之前，说明查询词也会先词干化再去重。两侧都跑同一链，词项才能相遇。若一侧漏挂，匹配链就断了——这是分析不一致类问题的典型表现。

### 第八步：removeDuplicates 与 flattenGraph 收尾

词干化会制造同位置重复词：同义词注入的词与本词削成同一词干。`removeDuplicates` 在词干之后去掉这些重复，`flattenGraph` 把词元图压平成线性流（仅索引侧）。`schema-analyzer-by-name.xml` 的注释把这两步的动机写得很直白。少了 `removeDuplicates`，短语查询可能因重复词而位置错乱；少了索引侧的 `flattenGraph`，写入的词元图可能带查询侧不需要的分叉结构。这两个邻居是词干过滤器正确工作的配套条件。

### 第九步：分析接口把每层结果展示出来

`FieldAnalysisRequestHandler` 提供逐层 breakdown：每个过滤器类名一层，列出该层输出的全部 `TokenInfo`。`testHandleAnalysisRequest` 的断言展示了完整用法——先断言 `PorterStemFilter` 层的 8 个词元文本与偏移，再断言查询层的词元。排查时把相邻两层对比，就能看出词干过滤器具体改了哪些词。这是"不读源码也能验证配置"的入口：运维传一段样例文本，看每层词元，定位是哪一段把词削错了。

### 第十步：测试固化顺序与变换契约

`ResolveAnalyzerByNameTest` 把过滤器顺序固化成断言，`FieldAnalysisRequestHandlerTest` 把词形变换固化成断言。两者合起来构成一个契约：顺序不能乱、变换结果不能变。这也是本页能确信 `jumped→jump`、`dogs→dog`、`lazy→lazi` 的原因——它们是测试里写死的期望值，不是推测。对这些事实的引用要限定在测试覆盖的词上，不擅自外推到其他词的 Porter 输出。

## 一次操作里数据怎么变

跟踪文本 `The quick brown foxes jumped over the lazy dogs` 穿过索引分析链，看词元文本、位置、偏移三个量的变化。

| 阶段 | 输入 | 输出 | 改了什么 |
|---|---|---|---|
| 分词后 | 原始文本 | `[the, quick, brown, foxes, jumped, over, the, lazy, dogs]` | 产生词元与字符偏移 |
| 小写后 | 上面词元 | `[the, quick, brown, foxes, jumped, over, the, lazy, dogs]` | 文本小写化（本例已小写） |
| keywordMarker 后 | 上面词元 | 未命中保护表的词保持原样 | 给保护词打 keyword 标记 |
| porterStem 后 | 上面词元 | `[the, quick, brown, fox, jump, over, the, lazi, dog]` | 词形归一，偏移不变 |
| removeDuplicates 后 | 上面词元 | 同位置重复词被去掉 | 去重，位置序列收紧 |

五个观察点。**第一，词干化只改文本不改偏移**：`jumped`（偏移 18–24）变成 `jump` 后偏移仍是 18–24，高亮才能标回原文的 `jumped`。**第二，位置属性逐层累积痕迹**：测试里位置增量数组从 `[5]` 变成 `[5,5,5,5]`，每过一层多一个元素，这是分析接口逐层展示的数据结构。**第三，恒等变换也留痕**：`fox`、`brown` 已是词干，词干器没改文本，但位置数组照样增长。**第四，保护词是例外**：若 `protwords.txt` 里列了某个词，它会跳过削改，这是"某些词没被归并"的首要排查点。**第五，去重是配套收尾**：词干化与同义词叠加会产生同位置重复词，`removeDuplicates` 负责清理，否则短语查询的位置计算会乱。

把这张表与查询侧对照，就能解释跨词形命中：文档侧 `dogs`→`dog` 存进倒排，查询侧用户输入 `dog` 经同一链仍是 `dog`，两边词项相遇；用户输入 `dogs` 时查询侧也削成 `dog`，照样命中。召回变宽的根源就在两侧都做了同一变换。副作用也在这里：`lazy`→`lazi` 这种非真词若恰好与另一个词的词干撞车，精度会下降——这就是词干还原必须按字段谨慎开启的原因。

再看位置增量数组在这张表里的角色。`FieldAnalysisRequestHandlerTest` 的 `TokenInfo` 把位置增量记成数组而不是单值，正是为了让分析接口能一层层展示：`jumped` 进入词干层前位置是 `[5]`，经过 `porterStem` 后变成 `[5,5,5,5]`，多出来的元素对应它穿过的每一层过滤器。这个数组不参与检索匹配，但它是排查"短语查询为什么不命中"的关键线索——短语查询要求位置连续，若某个词因保护或去重被跳过，数组里的跳变会暴露这一点。词干化本身不改变位置，但同义词注入、停用词删除、去重都会动位置；把词干层放在这些操作之间，位置序列的演化就记录了整条链的语义。测试用如此细的 `TokenInfo` 断言，就是为了把这层演化固定下来。

<figure class="wiki-viz" data-viz="solr-stem-on-off-state" data-kind="state-diff" data-title="开启与关闭词干还原时的查询结果"></figure>

## 关键取舍

**源码事实**：仓内没有词干算法实现（在 Lucene 依赖里），Solr 负责配置与装配；`schema-analyzer-by-name.xml` 索引侧 8 段、查询侧 8 段且都含 `porterStem`；`keywordMarker` 在 `porterStem` 之前；`removeDuplicates` 与索引侧 `flattenGraph` 做收尾；测试固化了 `jumped→jump`、`lazy→lazi`、`dogs→dog` 三组变换。

**架构推论**：把词干算法放在依赖里、Solr 只做装配，换来的是与分析链解耦——换一种词干器只是换一个过滤器工厂，链上其他段不动。`schema.xml` 里 `PorterStemFilterFactory` 与 `SnowballPorterFilterFactory` 并存正是这种可替换性的体现。代价是 Solr 仓里看不到算法细节，排查削词问题时得查 Lucene 文档或靠分析接口实测。

**取舍点**：Porter 这类规则词干器零外部数据、削得狠、召回高但可能产出非真词（`lazi`）；Hunspell 这类词典词干器需要 `.aff`/`.dic` 资源、输出规范词元但部署更重。仓里两类资源都在，选择取决于语料语言与精度要求。`EnglishMinimalStemFilterFactory` 作为"less aggressive"的折中，说明这个取舍没有标准答案。

**取舍点**：`keywordMarker` + 保护词表是用"维护一份例外清单"换"避免误伤专有名词"。清单要人工维护，但能精确兜住 Porter 削错的高频词，是精度兜底的实用手段。

**架构推论**：两侧挂同一链是配置作者的责任而非框架强制。这保留了对索引侧/查询侧分别优化的灵活性（如索引侧 `flattenGraph`、查询侧 `synonymGraph`），代价是一致性靠约定与测试维持，`ResolveAnalyzerByNameTest` 的顺序断言正是这种约定的体现。

## 边界与常见误解

- **以为词干算法在 Solr 仓里**：其实 `PorterStemFilter`、`SnowballPorter` 的实现在 Lucene 依赖中，Solr 仓只有配置与装配层；测试断言里的完整类名 `org.apache.lucene.analysis.en.PorterStemFilter` 就是证据。
- **以为 `keywordMarker` 放哪都行**：其实它必须在 `porterStem` 之前，先给保护词打标记，词干器才会跳过；放反了词已被削，保护失效。
- **以为词干化会改字符偏移**：其实它只改词元文本，偏移与类型保持不变；测试里 `jumped`→`jump` 的偏移始终是 18–24，这正是高亮能标回原文的原因。
- **以为只在索引侧挂词干器就够了**：其实查询侧也必须挂同一套，否则用户搜 `dogs` 时查询词保持原样，与索引里的 `dog` 对不上，反而漏检。
- **以为词干化后词元就干净了**：其实它可能与同义词叠加产生同位置重复词，需要 `removeDuplicates` 去重、索引侧 `flattenGraph` 压平，否则短语查询位置会乱。
- **以为词形归并就是削后缀**：其实削后缀（stemming）可能产出非真词（`lazi`），而基于词典的归并（lemmatization）输出规范词元；两者手段与代价不同。
- **以为测试里的变换能外推到任意词**：其实 `jumped→jump`、`lazy→lazi`、`dogs→dog` 是测试覆盖的具体词，其他词的 Porter 输出要实测，不该凭直觉推断。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/test-files/solr/collection1/conf/schema-analyzer-by-name.xml` | `porterStem` / `keywordMarker` / `removeDuplicates` / `flattenGraph` | 按名声明的完整词干分析链 |
| `solr/core/src/test/org/apache/solr/handler/FieldAnalysisRequestHandlerTest.java` | `testHandleAnalysisRequest` / `PorterStemFilter` | 逐层断言词形变换与词元属性 |
| `solr/core/src/test/org/apache/solr/schema/ResolveAnalyzerByNameTest.java` | `testSchemaLoadingComplexAnalyzer` / `checkTokenFilterNames` | 固化过滤器顺序契约 |
| `solr/core/src/test-files/solr/collection1/conf/schema-rest.xml` | `PorterStemFilterFactory` / `EnglishMinimalStemFilterFactory` | 按类声明与温和词干器对照 |
| `solr/core/src/java/org/apache/solr/analysis/TokenizerChain.java` | `createComponents` / `getTokenFilterFactories` | 把词干工厂串成分析流 |

## 参考

- [Apache Solr 源码仓库](https://github.com/apache/solr)
- [Solr 参考指南：分析器、分词器与过滤器](https://solr.apache.org/guide/solr/latest/indexing-guide/analyzers.html)
- [Lucene PorterStemFilter 文档](https://lucene.apache.org/core/9_0_0/analysis/common/org/apache/lucene/analysis/en/PorterStemFilter.html)
- [Solr 按名解析分析组件（SOLR-13593）](https://issues.apache.org/jira/browse/SOLR-13593)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的精确匹配：主核按词项精确比对，不做词形归一，用户必须输入与存储完全一致的词。Solr 的分析链把归一化前移到写入与查询两端，用"两侧同变换"换跨词形召回。这是检索系统里典型的"读路径与写路径对称"设计。

**其一，归一化要对称。** `dogs→dog` 在索引侧做，查询侧就得对 `dogs` 做同样变换。agent 的记忆检索同理：写入记忆时若做了小写、去标点、词形归一，检索时也必须走同一套，否则两边词形对不上，等于自己制造漏检。

**其二，算法归属要诚实。** Porter 算法在 Lucene 里，Solr 仓内看不到，本页只讲可见的装配与验证链，不外推算法细节。agent 分析系统时也该分清"哪些是自己实现的、哪些来自依赖"，把不可见的部分标出来，而不是编造细节——测试里固化的 `jumped→jump` 这类实测值，才是能放心引用的事实。
