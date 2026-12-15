---
project: solr
feature: stopword-filtering
title: 停用词过滤与托管词表的延迟生效
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/rest/schema/analysis/ManagedStopFilterFactory.java
    symbols: [ManagedStopFilterFactory, NAME, stopWords, getResourceId, onManagedResourceInitialized, create, StopFilter, CharArraySet]
  - path: solr/core/src/test/org/apache/solr/rest/schema/analysis/TestManagedStopFilterFactory.java
    symbols: [testManagedStopwords, endpoint, ignoreCase, managedList, reload, numFound]
  - path: solr/core/src/test-files/solr/collection1/conf/schema-analyzer-by-name.xml
    symbols: [stop, ignoreCase, words, synonymGraph, wordDelimiterGraph]
  - path: solr/core/src/java/org/apache/solr/rest/schema/analysis/BaseManagedTokenFilterFactory.java
    symbols: [BaseManagedTokenFilterFactory, handle, inform, registerManagedResource, getResourceId]
  - path: solr/core/src/test-files/solr/collection1/conf/stopwords.txt
    symbols: [stopworda, stopwordb, the, of, and]
---

# 停用词过滤与托管词表的延迟生效

## 先讲个场景

用户在一篇文档里写道「This is the one」，随后用 `the` 去查这篇文档。直觉上 `the` 明明就在原文里，应该命中；但在一段挂了停用词过滤的分析链里，这个查询返回零结果。原因不是文档丢失，而是 `the` 在分析阶段被当作「停用词」丢弃了——它既不进倒排索引，查询侧也不生成词项，两边都没它。停用词过滤要解决的是另一类问题：像 `the`、`of`、`and` 这样的高频虚词，几乎每篇英文文档都有，把它们存进索引会撑大倒排表、拖慢查询、还会干扰评分（文档评分里这些词几乎不携带区分度）。把它们在分析链里提前丢掉，索引更小、评分更干净。但这份收益有代价：一旦某个词真被用户当成查询词，它就查不到了。Solr 把停用词表做成可配置的，还做成了可通过 REST 动态管理的——而「动态管理」这件事，恰好藏着本页最值得讲清楚的一个坑：改了词表不等于立刻生效。

<figure class="wiki-viz" data-viz="solr-stopword-token-state" data-kind="collection-state" data-title="词元序列经停用词表过滤后的内容变化"></figure>

## 一句话职责

Solr 在分析链里挂停用词过滤器（按名的 `stop` 或按类的 `solr.ManagedStopFilterFactory`），把命中词表的词元从 TokenStream 里移除；托管版把词表交给 `ManagedWordSetResource` 经 REST 管理，但重建 `CharArraySet` 只发生在 core 初始化，运行时改词表必须 reload 才生效。

## 机制是什么

### 停用词过滤是分析链里的一段 TokenFilterFactory

停用词过滤不是一个全局开关，而是挂在分析链里的一段过滤器。在 `schema-analyzer-by-name.xml` 里，索引侧与查询侧都声明了 `<filter name="stop" ignoreCase="true" words="stopwords.txt"/>`，位置紧跟在 `synonymGraph` 之后、`wordDelimiterGraph` 之前。这个位置很关键：`stop` 在词元被拆得更碎之前先删掉整词，避免一个停用词被 `wordDelimiterGraph` 拆出子词后又残留下来。两侧都挂 `stop` 是配置作者的约定——Solr 不会自动保证索引侧与查询侧的停用词表一致，任何一侧漏挂或挂不同的词表，都会让本该命中的查询对不上。

### Solr 负责装配与词表管理，算法在 Lucene

必须说清归属：`ManagedStopFilterFactory.create` 的返回值是 `new StopFilter(input, stopWords)`，`StopFilter` 与承载词表的 `CharArraySet` 都来自 Lucene（`org.apache.lucene.analysis.core.StopFilter`、`org.apache.lucene.analysis.CharArraySet`）。Solr 仓里看不到 StopFilter 逐词元判定的算法实现，能看到的是三件事：怎么把工厂装配进链、怎么维护词表、怎么在 core 初始化时用词表构造过滤器。这与前一页词干还原的分工完全一样——Solr 是配置与装配层，真正的词元变换在 Lucene 依赖里。任何关于「停用词用什么数据结构匹配」的细节，若仓内看不到，就不该编。

### 过滤发生在分词之后，位置由过滤器维护

停用词过滤的对象是词元而不是原始字符：先由 tokenizer 切出词元流，再由 stop 过滤器逐个比对词表。它与下一页要讲的字符过滤是两件事——字符过滤在分词之前改写整段文本，停用词过滤在分词之后丢弃整个词元。这个先后顺序解释了为什么停用词表要按「词」配置而不是按「子串」配置：`stopwords.txt` 里的一行就是一个完整词元。命中词元被移除后，它的位置增量并不是凭空消失，而是累加到下一个保留词元上——这一点由分析接口的 `TokenInfo` 位置增量数组暴露，也是短语查询在删词后仍能正确判断词距的前提。配置时若把 stop 放在 `wordDelimiterGraph` 之后，一个停用词可能先被拆成子词而漏过滤；`schema-analyzer-by-name.xml` 把 stop 放在切词之前，正是为了避免这类残留。

### 静态词表与托管词表两条路

Solr 提供两条路。一条是静态词表：`schema-analyzer-by-name.xml` 的 `words="stopwords.txt"` 指向一个纯文本文件，词表随配置一起部署，改文件要重启或 reload。另一条是托管词表：`<filter class="solr.ManagedStopFilterFactory" managed="english"/>` 把词表交给 REST 端点管理，运维可以用 HTTP 请求增删词，不必改配置文件。`BaseManagedTokenFilterFactory` 是这个托管家族的基类，构造期用 `require(args, "managed")` 取出 handle，唯一合法的参数就是这个 `managed`——多传任何参数都会抛 `IllegalArgumentException("Unknown parameters: ")`。这条约束说明托管过滤器的身份完全由 handle 决定，词表内容不在 schema 里。

### handle 决定 REST 端点路径

`ManagedStopFilterFactory.getResourceId()` 返回 `"/schema/analysis/stopwords/" + handle`。也就是说 `managed="english"` 会把词表挂到 `/schema/analysis/stopwords/english`。测试里正是用这个端点做增删：`TestManagedStopFilterFactory.testManagedStopwords` 里 `endpoint = "/schema/analysis/stopwords/english"`，先 `assertJQ` 读到 `initArgs/ignoreCase==false`、`managedList==[]`，再用 `assertJPut` 写入 `["a","an","the"]`。一个 schema 里可以有多个字段类型引用同一个 handle，它们共享同一份 `ManagedWordSetResource`——基类注释明确说「we don't want 10 copies of the ManagedWordSetResource in the same core」，所以采用 listener/callback 而不是每个实例各存一份。

### ignoreCase 决定大小写敏感

`ignoreCase` 是这份机制里的一个开关，默认值是 `false`——测试开头 `assertJQ(endpoint, "/wordSet/initArgs/ignoreCase==false")` 就是证据。运维可以把 `initArgs/ignoreCase` 改成 `true`，测试随后 PUT 一份带大小写的 `managedList`，读回来时被归一成小写 `['a','an','of','the']`，并且查 `/schema/analysis/stopwords/english/The` 也能命中。这说明大小写归一化发生在词表侧（构造 `CharArraySet` 时传入 `ignoreCase`），而不是在查询侧临时处理。把大小写差异在装词表时消掉，是让过滤行为可预测的前提。

<figure class="wiki-viz" data-viz="solr-stopword-size-curve" data-kind="curve-plot" data-title="停用词表大小与索引体积、召回的变化"></figure>

## 数据结构长什么样

### 配置里的过滤器声明

`schema-analyzer-by-name.xml` 的 `text` 字段类型给出一条完整的分析链。索引侧依次是 `whitespace` 分词 → `stop` 停用词 → `wordDelimiterGraph` 切词边界 → `lowercase` → `keywordMarker` → `porterStem` → `removeDuplicates` → `flattenGraph`；查询侧同样前七段但开头多 `synonymGraph`、末尾少 `flattenGraph`。`stop` 的声明带三个参数：`name="stop"`（按名解析）、`ignoreCase="true"`、`words="stopwords.txt"`。这套声明是标准页前一页「TokenizerChain 三级管线」的一个具体实例——`stop` 是消费 tokenizer 输出的第一个词元过滤器。

### 词表文件 stopwords.txt

`stopwords.txt` 是一份纯文本词表，每行一个词，`#` 开头是注释。它包含两部分：测试专用的 `stopworda`、`stopwordb`（文件注释写「a couple of test stopwords to test that the words are really being configured from this file」），以及从 Lucene StopAnalyzer 抄来的标准英文停用词 `a`、`an`、`and`、`are`、`as`、`at`、`be`、`but`、`by`、`for`、`if`、`in`、`into`、`is`、`it`、`no`、`not`、`of`、`on`、`or`、`s`、`such`、`t`、`that`、`the`、`their`、`then`、`there`、`these`、`they`、`this`、`to`、`was`、`will`、`with`。这份文件的存在证明「词表是外部资源」这条设计——改词表不改 schema 结构，只要让过滤器重新读一遍。

### 托管词表的内存表示

`ManagedStopFilterFactory` 只有一个字段 `private CharArraySet stopWords`，注释写得很直白：「this only gets changed once during core initialization and not every time an update is made to the underlying managed word set」。也就是说这份 `CharArraySet` 在 core 初始化时由回调构造一次，之后就不再随 REST 更新而改。词表的真正在线表示是 `ManagedWordSetResource` 内部的 `Set<String>`，通过 `getWordSet()` 暴露给过滤器。两套表示的分离（在线的 `Set<String>` 与快照式的 `CharArraySet`）是理解「为什么更新不立即生效」的数据结构根源。

### 回调重建 CharArraySet 的过程

`onManagedResourceInitialized(NamedList<?> args, ManagedResource res)` 做三件事：从 `((ManagedWordSetResource) res).getWordSet()` 拿到词集合，用 `args.getBooleanArg("ignoreCase")` 读大小写开关，然后 `new CharArraySet(managedWords.size(), ignoreCase)` 并 `addAll`。回调参数的存在说明 `ManagedResource` 自身拿不到 `luceneMatchVersion` 之类的配置（源码注释写「ManagedResource's don't have access to the luceneMatchVersion」），所以必须由过滤器侧完成构造。每个复用同一 handle 的过滤器实例都会收到回调、各自建一份 CharArraySet，但源数据只有一份——这是「共享数据、分散快照」的典型结构。

### REST 响应里的词表视图

`TestManagedStopFilterFactory` 的断言展示了词表在 REST 侧的形态：一个 `wordSet` 对象，含 `initArgs`（如 `ignoreCase`）和 `managedList`（词数组）。GET 整个端点返回列表，GET `/english/the` 返回单个词 `the`（大小写不符返回 404），PUT 一个 JSON 数组批量加词，DELETE 一个词删掉。这份结构化视图让运维能像操作普通资源一样管理停用词——`assertJQ`、`assertJPut`、`assertJDelete` 三种调用对应读、增、删。需要注意 DELETE 的是词本身，带斜杠的词（SOLR-6853）也能删，测试里 `cheerful/joyful`、`sleepy/tired` 就是证据。

### 过滤器实例与 core 的关系

一个 `ManagedStopFilterFactory` 通过 `inform(ResourceLoader loader)` 把需求注册给 `RestManager`：`solrResourceLoader.getManagedResourceRegistry().registerManagedResource(getResourceId(), getManagedResourceImplClass(), this)`。这里注册的不是实例本身的数据，而是「我需要被这个端点管理」的意愿，`RestManager` 在资源就绪时再回调 `onManagedResourceInitialized`。这种延迟注册避免了 core 初始化时 REST 资源还没准备好的竞态——基类注释明确说 `inform` 可能在 RestManager 所需资源齐备前被调用。

## 怎么实现的

### 第一步：schema 里声明停用词过滤器

两种写法。按名：`schema-analyzer-by-name.xml` 里 `<filter name="stop" ignoreCase="true" words="stopwords.txt"/>`；按类：`schema-rest.xml` 里 `<filter class="solr.ManagedStopFilterFactory" managed="english"/>`。按名的写法由按名解析机制定位工厂，按类的写法直接给出实现类。两者最终都实例化成 `TokenFilterFactory`，挂进分析链。选择哪一种是配置决策：静态词表用前者，需要 REST 动态管理用后者。测试里两个字段 `text2` 与 `managed_en_field` 分别走这两条路，互不干扰。

### 第二步：BaseManagedTokenFilterFactory 解析 handle

构造期 `handle = require(args, "managed")` 把 `managed` 参数取出来，随后检查 `args` 是否为空，非空就抛异常。这一步把托管过滤器的身份钉死在 handle 上——没有 handle 就无法构造，`managed="english"` 之外的所有参数都不被接受。这种严格的入口校验让 REST 端点路径在构造期就确定下来，后续 `getResourceId()` 只是把 handle 拼进固定前缀。

### 第三步：inform 注册管理需求

`inform(ResourceLoader loader)` 把 loader 转成 `SolrResourceLoader`，从它拿 `ManagedResourceRegistry`，调用 `registerManagedResource(getResourceId(), getManagedResourceImplClass(), this)`。注意第三个参数是 `this`——过滤器作为观察者注册进去，等资源就绪时被回调。这一步本身不读词表、不建 `CharArraySet`，只是登记「我要被管理」。因为资源可能还没初始化完，注册动作必须允许先于数据可用。

### 第四步：onManagedResourceInitialized 重建词表快照

资源就绪后，`RestManager` 回调 `onManagedResourceInitialized`。过滤器从 `ManagedWordSetResource.getWordSet()` 拿到 `Set<String>`，读 `ignoreCase`，用 `new CharArraySet(size, ignoreCase)` + `addAll` 建出快照并赋给 `stopWords` 字段。这是整个机制里唯一一次给 `stopWords` 赋值的地方——源码注释把这个「只在 core 初始化时改一次」的性质写得很清楚。多个字段类型复用同一 handle 时，每个实例都走一遍这个回调，各自得到一份等价的 CharArraySet。

### 第五步：create 把快照交给 Lucene

`create(TokenStream input)` 先检查 `stopWords == null`，为空就抛 `IllegalStateException("Managed stopwords not initialized correctly!")`——这是防止回调没跑起来就用过滤器的护栏。检查通过后返回 `new StopFilter(input, stopWords)`。从这里开始，词元判定交给 Lucene：它读上游词元，命中 `CharArraySet` 的丢弃，未命中的放行。Solr 这一侧的工作到此为止——装配完成，算法在依赖里。这也解释了为什么仓内搜索 StopFilter 的实现类找不到。

### 第六步：索引路径与查询路径各跑一次

写入时，`DocumentBuilder` 把字段交给 Lucene 的 `IndexWriter`，分析器从 schema 取，`TokenizerChain` 跑字符过滤、分词、词元过滤三段，`stop` 在这一段丢掉命中词表的词元，剩下的写进倒排。查询时，`TextField.getFieldQuery` 调 `getQueryAnalyzer()` 分析查询文本，同一段 `stop` 把查询里的停用词也丢掉，生成不了对应词项。两侧都过滤是「谁也找不到停用词」的原因。任何一侧漏挂，都会让停用词在另一侧残留——这也是排查「为什么某个常见词查不到」时首先要看的地方。

### 第七步：REST 更新只改在线词表，不碰快照

运维 PUT 或 DELETE REST 端点时，改的是 `ManagedWordSetResource` 里的 `Set<String>`，已经建好的 `CharArraySet` 不受影响。测试把这一点钉得很死：DELETE `the` 之后立刻建 doc 并查询，`the` 仍然查不到（numFound=0），源码注释写「verify that removing 'the' is not yet in effect」。只有 `restTestHarness.reload()` 之后，core 重新初始化、回调重跑，新词表才进入 `CharArraySet`，`the` 才变得可查（numFound=1）。这条「更新—延迟—重载—生效」的链是本页最核心的实现事实。

### 第八步：ignoreCase 在装词表时生效

`onManagedResourceInitialized` 用 `args.getBooleanArg("ignoreCase")` 构造 `CharArraySet`，所以大小写开关只在重建快照时才被读。测试先把 `ignoreCase` 从 `false` 改成 `true` 并 PUT 带大小写的词表，读回来 `managedList` 被归一成小写，随后查 `/english/The` 也能命中。这说明大小写归一化发生在词表构造阶段而非查询阶段；如果只改 `initArgs` 不 reload，正在用的 CharArraySet 还是旧的大小写规则。

### 第九步：静态词表走文件，改动同样要 reload

`schema-analyzer-by-name.xml` 的 `words="stopwords.txt"` 走的是另一条工厂，它直接从文件读词表，不经过 REST。改这个文件同样不会让运行中的过滤器自动重载——必须触发 core reload 让 `FieldTypePluginLoader` 重新读配置。两份实现（`stop` 与 `managedStop`）在「词表快照只在初始化时建」这一点上是一致的，只是数据来源不同：一个来自文件，一个来自 REST 资源。

### 第十步：测试把行为固化成契约

`TestManagedStopFilterFactory.testManagedStopwords` 用一串断言固定了完整行为：初始词表为空、`ignoreCase=false`；PUT 加词后 `the` 查不到；DELETE `the` 后仍未生效；reload 后才能查到；`ignoreCase=true` 后大小写都归一。这些断言不是推测，是源码里写死的期望值。引用这些事实时要限定在测试覆盖的范围内（英文端点、那几个具体词），不外推到未测的过滤器组合。

<figure class="wiki-viz" data-viz="solr-stopword-rest-flow" data-kind="flow-chart" data-title="托管停用词从 REST 更新到 reload 生效的路径"></figure>

## 一次操作里数据怎么变

跟踪一次完整的「加词—删除—reload」序列，看词表与查询结果怎么变。

| 阶段 | REST 词表 Set | 内存 CharArraySet | 查询 `the` 结果 |
|---|---|---|---|
| 初始 | `[]` | 空集 | （词表空，`the` 可查） |
| PUT `["a","an","the"]` | `[a, an, the]` | 仍是空集（未重建） | 需 reload 后才过滤 |
| reload（core 重初始化） | `[a, an, the]` | 回调重建为 `[a, an, the]` | `the` 被过滤，numFound=0 |
| DELETE `the` | `[a, an]` | 仍是 `[a, an, the]` | 未生效，numFound=0 |
| 再次 reload | `[a, an]` | 回调重建为 `[a, an]` | `the` 可查，numFound=1 |

五个观察点。**第一，两条词表表示各自独立**：在线的 `Set<String>` 随 REST 请求立即变；内存里的 `CharArraySet` 只在 core 初始化时由回调重建。两者之间的时间差正是「延迟生效」的全部来源。**第二，增删方向是对称的**：加词要 reload 才过滤，删词也要 reload 才放行，测试对两个方向都做了断言。**第三，索引侧与查询侧同时受影响**：`the` 被过滤后，既进不了倒排，查询侧也生成不了词项，所以 numFound 变 0 而不是「文档还在但高亮变了」。**第四，大小写开关属于词表快照**：`ignoreCase` 在建 CharArraySet 时读取，改它同样要 reload 才反映到过滤行为。**第五，测试用 numFound 做可观测锚点**：每一次状态变化都通过 `/select` 的 `numFound` 断言，把看不见的内存状态翻译成可验证的查询事实。

把这张表与静态词表路线对照，差异只在数据来源：静态词表的数据来自 `stopwords.txt` 文件，托管词表来自 REST 资源；但「快照只在初始化时建、改动需 reload」这条性质对两者都成立。`schema-analyzer-by-name.xml` 索引侧与查询侧都挂 `stop`，确保文档侧与查询侧用同一份词表过滤——这正是前一页「双分析路径一致性」原则在停用词上的具体落实。

再看一次「文档侧写入」的对称过程。建索引时，`This is the one` 走的是索引分析器，`stop` 同样丢掉 `is` 与 `the`，倒排里只留下 `this`（位置 0）与 `one`（位置 3）。查询侧用 `{!raw f=managed_en_field}the` 这类原样查询时，`TextField.getFieldQuery` 取查询分析器，文本 `the` 经过同一过滤后任何词项都生成不出来——查询里没有可匹配的词项，结果自然是 numFound=0。测试里先加文档 id=6 再查 `This` 命中，正是因为它不在词表里；随后查 `the` 落空，则是因为它在词表里被两侧同时过滤。同一段文本、同一份词表，写入与查询两头各跑一次，结果一边进得去一边查不出——这两个看似矛盾的现象其实是同一次决策的两面。任何一侧漏挂 `stop`，这种对称性就会被打破：只在索引侧挂，查询里的停用词生成词项却找不到对应倒排；只在查询侧挂，索引里的停用词占着空间却永远等不到查询词项。配置作者必须自己维持两侧一致，Solr 不会替你校验两份分析链是否相同。

最后把位置属性放回这张表里看一眼。`one` 在输出里位置是 3 而不是 1，这个数字不是无关的装饰：短语查询 `{!raw f=...}"the one"` 即使 `the` 被过滤，剩余词元的间距仍如实反映原文里两个词隔着 `is` 与 `the` 的事实。如果删词时把位置简单压缩成连续，原本不相邻的词会被误判成相邻，短语匹配就会返回错误结果。所以 StopFilter 移除词元却不压缩位置，是一种「过滤内容、保留几何」的设计——这也解释了为什么分析接口的 `TokenInfo` 要把位置增量记成数组逐层展示：排查短语查询异常时，先看哪一层动了位置，比猜哪一层改了文本更直接。

## 关键取舍

**源码事实**：`ManagedStopFilterFactory.create` 返回 `new StopFilter(input, stopWords)`，词表是 `CharArraySet`；`getResourceId()` 是 `"/schema/analysis/stopwords/" + handle`；`onManagedResourceInitialized` 用 `getWordSet()` + `ignoreCase` 重建快照；`stopWords` 字段注释明确「only gets changed once during core initialization」；测试用 reload 前后 numFound 从 0 到 1 证明延迟生效；`schema-analyzer-by-name.xml` 两侧都挂 `stop`，位置在 `synonymGraph` 之后、`wordDelimiterGraph` 之前。

**架构推论**：把词表做成「在线可改、快照惰性重建」是一种读写分离的取舍——REST 写入路径轻（只改一个 Set），查询路径快（只读不可变的 CharArraySet，无需加锁）。代价是写与生效之间有一道需要人工触发的 reload 门槛，运维必须知道「改完要 reload」，否则会以为配置坏了。这与本 wiki 里反复出现的「不可变快照 + 指针替换」立场同属一类：读侧无锁的收益，用写侧的一次显式换代来换。

**取舍点**：托管词表 vs 静态词表。托管的优势是运维可通过 HTTP 增删词、无需改配置文件；代价是引入 REST 端点、资源注册与回调这套额外机制，且有延迟生效的坑。静态词表简单直接，但每次改词都要动配置文件并 reload。测试目录里两套并存，说明这是按场景选的选择，没有唯一正确答案。

**取舍点**：`ignoreCase` 默认 `false` 而非 `true`。默认大小写敏感意味着「The」与「the」是两条不同的停用词，词表要列全大小写变体；测试演示了改成 `true` 后词表被归一。这个默认值是全站行为的一部分——把它当契约来读，就不会奇怪为什么某些大小写变体没被过滤。

**架构推论**：多个字段类型共享一个 handle 时只有一份 `ManagedWordSetResource`，靠回调通知所有实例重建快照。这避免了重复数据，代价是任何一个实例的快照都可能落后于在线词表直到 reload。这种「一份真相源、多份惰性快照」的结构在分布式系统里很常见，理解它就能理解为什么 Solr 选择 reload 而不是实时推送——实时推送意味着在查询热路径上加锁或原子替换，与「读侧无锁」的总体立场冲突。

## 边界与常见误解

- **以为 REST 增删停用词立即生效**：其实只改了在线的 `Set<String>`，内存里的 `CharArraySet` 要等 core 重新初始化、回调重跑才重建；测试里 DELETE `the` 后立刻查仍是 numFound=0，reload 后才变 1。
- **以为停用词算法在 Solr 仓里**：其实 `StopFilter` 与 `CharArraySet` 来自 Lucene，`ManagedStopFilterFactory.create` 只是 `new StopFilter(input, stopWords)`；仓内看不到逐词元判定逻辑，不该编造。
- **以为 `ignoreCase` 默认是 true**：其实默认是 `false`，测试开头 `initArgs/ignoreCase==false` 是证据；改成 true 后词表被归一成小写，大小写都命中。
- **以为多个字段类型引用同一 handle 会各存一份词表**：其实共享一份 `ManagedWordSetResource`，基类注释写「we don't want 10 copies」；每个过滤器实例只是各自建一份 CharArraySet 快照。
- **以为只在索引侧挂 `stop` 就够了**：其实 `schema-analyzer-by-name.xml` 索引侧与查询侧都挂 `stop`；只挂一侧会让停用词在另一侧残留，两侧词项对不上。
- **以为 `stopwords.txt` 只有标准英文虚词**：其实文件顶部还有测试专用的 `stopworda`、`stopwordb`，用来验证词表确实从该文件加载；引用词表内容时要按文件实际条目，不要凭印象。
- **以为改了 `initArgs` 就能马上改变过滤规则**：其实 `ignoreCase` 在建 CharArraySet 时读取，运行中改开关不影响已建好的快照，必须 reload。
- **以为托管过滤器能接受任意参数**：其实 `BaseManagedTokenFilterFactory` 构造期只认 `managed`，多余参数会抛 `Unknown parameters`；端点路径完全由 handle 决定。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/rest/schema/analysis/ManagedStopFilterFactory.java` | `getResourceId` / `onManagedResourceInitialized` / `create` | 端点路径、快照重建、交棒 Lucene StopFilter |
| `solr/core/src/java/org/apache/solr/rest/schema/analysis/BaseManagedTokenFilterFactory.java` | `handle` / `inform` / `registerManagedResource` | 解析 handle、延迟注册管理需求 |
| `solr/core/src/test/org/apache/solr/rest/schema/analysis/TestManagedStopFilterFactory.java` | `testManagedStopwords` / `reload` / `numFound` | 用查询可达性固化增删与 reload 的时序 |
| `solr/core/src/test-files/solr/collection1/conf/schema-analyzer-by-name.xml` | `stop` / `ignoreCase` / `words` | 静态词表在两侧分析链里的声明位置 |
| `solr/core/src/test-files/solr/collection1/conf/stopwords.txt` | `stopworda` / `stopwordb` / `the` | 测试专用词与标准英文停用词的实际清单 |

## 参考

- [Apache Solr 源码仓库](https://github.com/apache/solr)
- [Solr 参考指南：分析器、分词器与过滤器](https://solr.apache.org/guide/solr/latest/indexing-guide/analyzers.html)
- [Lucene StopFilter 文档](https://lucene.apache.org/core/9_0_0/analysis/common/org/apache/lucene/analysis/core/StopFilter.html)
- [Solr 托管分析组件 REST 管理](https://solr.apache.org/guide/solr/latest/configuration-guide/schema-api.html)

## 与主核 / AI 的关系

对照主核 `engine/db/`：主核的精确匹配不做停用词过滤，任何词项都按字面参与比对；Solr 把「哪些词不参与检索」前移到分析链，用一份外部词表控制，换来索引与评分的干净。这是检索系统里「读路径与写路径对称」原则的又一次体现——文档侧丢掉的词，查询侧也必须丢掉。

**其一，区分在线状态与生效状态。** REST 词表是「想要的真相」，CharArraySet 是「正在生效的快照」，两者之间隔着一次 reload。agent 管理配置时同样要分清「已写入配置」与「已加载生效」，把两者混为一谈就会在改完配置的瞬间误判系统行为。

**其二，读侧无锁要付出换代成本。** Solr 选择不可变的词表快照，查询热路径不加锁；代价是每次变更都要显式换代（reload）。agent 的共享状态若追求读侧无锁，也要接受「变更不是立即可见」这一前提，并把换代时机做成显式、可观测的动作。

**其三，用可观测锚点验证看不见的状态。** 测试不直接断言 CharArraySet 的内容，而是用查询的 `numFound` 从外部验证。这种「不窥探内部、只看外部行为」的验证思路，对 agent 尤其重要——内部状态难以直接观察时，设计一组能从外部区分不同状态的探针，比猜测内部实现可靠得多。

**其四，默认值的诚实。** `ignoreCase=false` 是契约的一部分，不是随意的初始值。agent 读系统时要把默认值当行为读进去，而不是想当然地按常见习惯推断。
