---
project: solr
feature: char-filter-mapping
title: 字符过滤与映射：分词前的文本改写
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/analysis/TokenizerChain.java
    symbols: [TokenizerChain, charFilters, initReader, initReaderForNormalization, createComponents, getCharFilterFactories]
  - path: solr/core/src/java/org/apache/solr/schema/FieldTypePluginLoader.java
    symbols: [readAnalyzer, charFilterNodes, CharFilterFactory, forName, newInstance, setExplicitLuceneMatchVersion]
  - path: solr/core/src/test/org/apache/solr/analysis/TestCharFilters.java
    symbols: [testQueryAnalysis, testIndexAnalysis, initCore, schema-charfilters.xml, content, content2]
  - path: solr/test-framework/src/java/org/apache/solr/analysis/MockCharFilterFactory.java
    symbols: [MockCharFilterFactory, NAME, remainder, requireInt, create, MockCharFilter]
  - path: solr/core/src/test-files/solr/collection1/conf/schema-analyzer-by-name.xml
    symbols: [charfilthtmlmap, htmlStrip, mapping, mapping-ISOLatin1Accent.txt, whitespace]
  - path: solr/core/src/test-files/solr/collection1/conf/schema-charfilters.xml
    symbols: [MockCharFilterFactory, remainder, content, content2]
---

# 字符过滤与映射：分词前的文本改写

## 先讲个场景

一批从不同来源汇入的文档里，同一段文字可能有好几种形态：有的直接从网页抓来，带着 `<b>` 标签；有的从法语或德语系统导出，重音字符写成 `À`、`é`；还有的来自老旧系统，把字母重复了一遍。如果直接把这些文本交给分词器，三种形态会切出三套完全不同的词项——`Wi-Fi` 与 `WiFi`、`café` 与 `cafe` 在倒排索引里是两个词，用户搜其中一个就漏掉另外两个。字符过滤与映射要解决的就是这一层问题：在分词器看到文本之前，先把原始字符流改写一遍，剥掉标签、把带重音的字符映射成 ASCII、把重复的字符规整回单次。它和前一页的停用词过滤处在分析链的不同位置——停用词在分词之后丢整个词元，字符过滤在分词之前改整段文本。这个先后顺序决定了字符过滤的影响面更大：一处改写会波及后续所有词元，所以它的位置、顺序与两侧一致性都必须在配置时想清楚。

<figure class="wiki-viz" data-viz="solr-charfilter-map-steps" data-kind="step-machine" data-title="原始字符经过映射表逐字符改写"></figure>

## 一句话职责

Solr 在分词之前用 `CharFilterFactory` 串起字符过滤链，`TokenizerChain.initReader` 逐个调用 `create` 包装 Reader，把 HTML 标签剥掉、把重音字符映射成 ASCII；测试用 `MockCharFilterFactory` 证明这段改写只在配置了它的那一侧生效，且复用时只应用一次。

## 机制是什么

### 字符过滤是三级管线的第一段

前一页讲过 `TokenizerChain` 的三级管线：字符过滤 → 分词 → 词元过滤。字符过滤是第一段，它操作的是 `Reader` 而不是 `TokenStream`。`TokenizerChain.initReader(String fieldName, Reader reader)` 的实现很直接：若 `charFilters` 数组非空，就 `for (CharFilterFactory charFilter : charFilters) cs = charFilter.create(cs);`，逐层把 Reader 包起来再交给分词器。数组的顺序就是包裹的顺序，没有自动重排——先剥标签再映射重音，与反过来做，结果可能不同。这段实现是 Solr 侧能看到的全部「驱动逻辑」：`CharFilterFactory` 的 `create` 具体怎么改字符，实现在 Lucene 依赖里，仓内看不到，不该臆测。

### create 与 normalize 两条调用路径

`TokenizerChain` 对字符过滤器有两个入口。常规分析走 `initReader`，逐个调用 `charFilter.create(cs)`；规范化路径走 `initReaderForNormalization`，逐个调用 `charFilter.normalize(reader)`。多词项分析器 `getMultiTermAnalyzer()` 里的匿名 Analyzer 也覆写了 `initReader`，但里面用的是 `charFilter.normalize(cs)` 而不是 `create`。这个区分很关键：通配符、范围这类多词项查询不走常规分词，而是用 KeywordTokenizer 加 `normalize`，所以字符过滤必须在两条路径上都声明自己该怎么改，否则查询词与索引词会在多词项场景里对不上。同一份过滤器数组、两个方法，是理解「为什么字符过滤既要 create 又要 normalize」的入口。

### 工厂按名或按类加载

`FieldTypePluginLoader.readAnalyzer` 负责把 schema 里的 `<charFilter>` 节点变成工厂实例。它先收集 `charFilterNodes`，再用一个 `AbstractPluginLoader<CharFilterFactory>` 遍历。创建逻辑分两支：给了 `name` 就调 `CharFilterFactory.forName(name, params)` 按 SPI 名找工厂；给了 `className` 就用 `loader.newInstance(className, CharFilterFactory.class, ...)` 按类实例化。两者都给会抛 `SolrException`（`ErrorCode.SERVER_ERROR`，日志写 "Both of name: {} and className: {} are specified for charFilter."），两者都不给也抛同样错误。最后 `factory.setExplicitLuceneMatchVersion(null != configuredVersion)` 把版本显式性记下来。这套校验把「一个 charFilter 节点必须有且只有一种定位方式」变成硬约束，配置写错在加载期就会失败，而不是等到查询时才发现规则没生效。

### 按名写法与按类写法在 schema 里并存

`schema-analyzer-by-name.xml` 的 `charfilthtmlmap` 字段类型用按名写法：`<charFilter name="htmlStrip"/>` 后跟 `<charFilter name="mapping" mapping="mapping-ISOLatin1Accent.txt"/>`，再跟 `<tokenizer name="whitespace"/>`。`schema.xml` 的同名字段类型用按类写法：`solr.HTMLStripCharFilterFactory` 与 `solr.MappingCharFilterFactory`，后面是 `solr.MockTokenizerFactory`。两种写法最终得到同一条链，这正是前一页词干还原里「按名解析与按类解析等价」的同一个机制（SOLR-13593）在字符过滤上的应用。配置作者可以任选一种，但同一份配置里不该混用导致歧义——加载期的双声明拒绝就是防这个的。

### 映射表是一份纯文本规则文件

`mapping-ISOLatin1Accent.txt` 有 246 行，语法写在文件头部注释里：`"source" => "target"`，source 长度必须大于 0，target 长度可以为 0（即删掉）。例子包括 `"À" => "A"`、`"\u00C0" => "\u0041"`、`"ß" => "ss"`、`"\t" => " "`、`"\n" => ""`。这说明映射既可以做单字符到单字符的归一化，也可以做一到多（`ß` 变 `ss`）、也可以做删除（换行变空串）。规则文件是外部资源，跟 schema 配置一起部署；改规则要让工厂重新读取才会生效，这与停用词表的「改动需 reload」是同一类约束。

### 算法在哪、Solr 在哪

必须诚实划清边界：`HTMLStripCharFilterFactory`、`MappingCharFilterFactory` 与测试用的 `MockCharFilterFactory` 在 Solr 仓里只能看到工厂类（`MockCharFilterFactory` 在 `solr/test-framework` 下），它们 `create` 出来的 `MockCharFilter` 完整类名是 `org.apache.lucene.tests.analysis.MockCharFilter`——来自 Lucene。因此本页能讲清的是「Solr 怎么把工厂装配进链、怎么按名/按类加载、两侧怎么声明、测试怎么验证行为」，而不是字符改写算法本身的规则细节。任何关于 HTML 标签怎么被解析、重音表怎么被匹配的细节，仓内看不到就不写。

<figure class="wiki-viz" data-viz="solr-charfilter-create-flow" data-kind="flow-chart" data-title="字符过滤器工厂的按名按类创建与双声明拒绝"></figure>

## 数据结构长什么样

### charFilters 数组在 TokenizerChain 里

`TokenizerChain` 持有 `private final CharFilterFactory[] charFilters`，构造时从 `customAnalyzer.getCharFilterFactories().toArray(new CharFilterFactory[0])` 得到，另有 `EMPTY_CHAR_FITLERS` 空数组常量。`getCharFilterFactories()` 把数组原样返回。数组里元素的顺序等于 schema 里 `<charFilter>` 节点的声明顺序，`initReader` 按这个顺序逐层包 Reader。结构上看，字符过滤器数组与词元过滤器数组是并列的两段：前者在 Reader 层工作，后者在 TokenStream 层工作，中间由 tokenizer 衔接。这是理解「三级管线」最直观的数据布局。

### schema-charfilters.xml 的两侧不对称

`TestCharFilters` 用的 `schema-charfilters.xml` 定义了两个字段类型。`text` 的索引分析器只有 `<tokenizer class="solr.MockTokenizerFactory"/>`，查询分析器多了 `<charFilter class="solr.MockCharFilterFactory" remainder="7"/>`——字符过滤只在查询侧。`text2` 反过来：索引侧有 charFilter，查询侧没有。对应字段 `content` 用 `text` 类型、`content2` 用 `text2` 类型。这份配置刻意造出两种不对称，用来验证字符过滤「只作用在声明它的那一侧」，而且测试注释写明 `Tests that charfilters are being applied properly (e.g. once and only once) with mockcharfilter`——重复运行测试还要确认复用不会让过滤叠加两次。

### MockCharFilterFactory 的入口校验

`MockCharFilterFactory` 继承 Lucene 的 `CharFilterFactory`，`NAME = "mock"`，字段 `final int remainder` 由构造期 `requireInt(args, "remainder")` 取出，随后检查 `args` 为空，非空抛 `Unknown parameters`。`create(Reader input)` 返回 `new MockCharFilter(input, remainder)`。这个工厂是测试框架里最小的字符过滤器样本，它把「参数怎么解析、工厂怎么造出真正的过滤器」暴露得很清楚：Solr 侧只有参数校验与转交，改写算法在 `MockCharFilter` 里。

### 映射表的行结构

`mapping-ISOLatin1Accent.txt` 的每一行是一条 `"source" => "target"` 规则，注释以 `#` 开头。前半段是 ISO Latin-1 的重音字母到 ASCII 的映射，比如 `"\u00C0" => "A"`、`"\u00C1" => "A"`、`"\u00C2" => "A"`；后半段还有特殊规则，如 `"ß" => "ss"` 与空白处理。文件头部明确写了 source 不能为空、target 可以为空——这解释了为什么映射既能做替换也能做删除。配置里用 `mapping="mapping-ISOLatin1Accent.txt"` 引用它，工厂按这个名字把资源读进来；和 `stopwords.txt` 一样，它属于随配置部署的外部资源。

### TestCharFilters 里的文档与查询

`TestCharFilters.beforeClass` 先 `initCore("solrconfig-basic.xml", "schema-charfilters.xml")`，然后写入四个文档：id=1 的 `content="aab"`、id=2 的 `content="aabaa"`、id=3 的 `content2="ab"`、id=4 的 `content2="aba"`，随后 commit。测试类注释解释了改写规则：查询时 `MockCharFilter` 把 `a` 翻倍，`ab` 变 `aab`，`aba` 变 `aabaa`。这组文档与查询是后面「一次操作里数据怎么变」的实测基础——四个 id、四个字符串、两次查询方向相反，构成一张完整的行为对照表。

### 分析链声明的顺序语义

`schema-analyzer-by-name.xml` 的 `charfilthtmlmap` 把 `htmlStrip` 放在 `mapping` 之前，最后才 `whitespace` 分词。顺序在这里是语义：`htmlStrip` 先去掉标签，标签里的属性文本就不会被 `mapping` 当成正文改写，也不会被 tokenizer 切成词项；反过来先 mapping 再剥标签，标签残留的字符仍可能被误切。配置没有自动排序，`FieldTypePluginLoader` 按节点顺序装进 `charFilters` 数组，`TokenizerChain.initReader` 按数组顺序包 Reader。这与前一页停用词 «stop 必须在 wordDelimiterGraph 之前» 是同一条「顺序即语义」的原则。

## 怎么实现的

### 第一步：schema 声明 charFilter 节点

按类写法是 `<charFilter class="solr.HTMLStripCharFilterFactory"/>`，按名写法是 `<charFilter name="htmlStrip"/>`；带参数的映射写法加上 `mapping="mapping-ISOLatin1Accent.txt"`，测试里的 mock 写法加上 `remainder="7"`。节点挂在 `<analyzer>` 下、`<tokenizer>` 之前。`schema-analyzer-by-name.xml` 与 `schema.xml` 各给出一份等价声明，说明这两种定位方式都被支持。节点的位置决定工厂在 `charFilters` 数组里的下标，也就是 Reader 被包裹的先后。

### 第二步：readAnalyzer 收集并加载节点

`FieldTypePluginLoader.readAnalyzer` 用 `node.getAll("charFilter")` 收集节点列表 `charFilterNodes`，然后交给 `AbstractPluginLoader<CharFilterFactory>`。`create` 回调里先把节点属性读进 `params`，把 `LUCENE_MATCH_VERSION_PARAM` 取出来用 `parseConfiguredVersion` 解析后再写回——版本参数被特殊处理，保证工厂拿到的版本字符串是规范化的。这一步是配置到对象的转换入口。

### 第三步：按名或按类二选一

`create` 回调里先看 `name` 是否非空：非空就 `CharFilterFactory.forName(name, params)` 走 SPI 按名找；同时若 `className` 也非空，记 error 日志并抛 `SolrException`，拒绝双声明。`name` 为空则看 `className`：非空就 `loader.newInstance(className, CharFilterFactory.class, getDefaultPackages(), new Class<?>[]{Map.class}, new Object[]{params})` 反射构造；两者都空也抛 `SolrException`，日志写 "Neither of name or className is specified for charFilter."。这段代码把配置的模糊地带全部收紧到加载期报错。

### 第四步：init 回调把工厂收进数组

`AbstractPluginLoader` 的 `init(CharFilterFactory plugin, ConfigNode node)` 把非 null 工厂 `charFilters.add(plugin)`；`register` 返回 null，因为这里不需要名字到实例的映射。`charFilterLoader.load(loader, charFilterNodes)` 跑完，一个字段类型的字符过滤链就按声明顺序装好了。`readAnalyzer` 最后把 `charFilters.toArray(new CharFilterFactory[0])` 连同 tokenizer 与 token filters 一起交给 `TokenizerChain` 的构造。

### 第五步：initReader 把工厂串成 Reader 链

写入或查询时，Lucene 的 `Analyzer` 在拿 TokenStream 前会调 `initReader(fieldName, reader)`。`TokenizerChain.initReader` 的实现是一个简单循环：`Reader cs = reader; for (CharFilterFactory charFilter : charFilters) cs = charFilter.create(cs);`。每个工厂把上一个 Reader 包成新的 Reader，最后一个包好的 Reader 成为 tokenizer 的输入。数组下标即包裹顺序，先声明的先包、离 tokenizer 更远——文本先经过第一个工厂，再经过第二个，最后进分词器。这就是「映射在分词之前发生」的实现证据。

### 第六步：normalize 路径服务多词项查询

`initReaderForNormalization` 用 `charFilter.normalize(reader)` 而不是 `create`，`getMultiTermAnalyzer()` 里的匿名 Analyzer 也用 `normalize`。多词项查询（通配符、范围、前缀）不走常规分词，而是 KeywordTokenizer 加 `normalize` 链。若某个字符过滤器只实现了 `create` 而没正确实现 `normalize`，常规查询与多词项查询看到的文本形态就会不同——这是排查「前缀查不到但精确词能查到」时要看的地方。Solr 侧把两条路径都挂在同一个工厂数组上，具体行为由 Lucene 过滤器实现。

### 第七步：两侧声明决定生效时机

`schema-charfilters.xml` 里 `text` 字段只在查询侧声明 charFilter，`text2` 只在索引侧声明。`TestCharFilters` 据此验证：查 `content:ab` 时，查询词 `ab` 被 MockCharFilter 翻倍成 `aab`，命中 id=1（`content="aab"`）；查 `content2:aab` 时，文档侧的 `ab` 在索引时被翻倍成 `aab`，命中 id=3。两个字段类型把「索引侧改」与「查询侧改」拆开，让读者看到字符过滤不是全局行为，而是跟分析器走。配置作者必须按场景决定哪一侧需要改写，Solr 不会自动补全另一侧。

### 第八步：测试用重复运行验证只应用一次

`testQueryAnalysis` 与 `testIndexAnalysis` 的方法注释都写 `We run the test twice to make sure reuse is working`——同一段查询跑两遍、同一个分析链被复用，若字符过滤被叠加两次，`ab` 会变成 `aaaab` 而不再命中 `aab`。测试通过说明工厂与分析链的复用不会重复施加改写。这条性质对运维很实用：一个字段类型被多个字段引用、一个分析器被多次取用，都不会让改写越叠越多。

### 第九步：映射资源的部署与重载

`mapping-ISOLatin1Accent.txt` 与 `stopwords.txt` 一样是随配置部署的外部文件。工厂加载时读入规则，运行中的过滤器持有读入后的状态；改了文件要 reload core 才会重新加载。这与第十九页、二十页反复出现的「不可变快照 + 换代」立场一致：读路径不每次重新读文件，变更通过显式的 reload 进入系统。把这条规律记住，就不会奇怪为什么改了映射表查询没变化。

### 第十步：回源码核标识符

本页出现的类名与方法名都能在仓内定位：`TokenizerChain.initReader`、`initReaderForNormalization`、`getCharFilterFactories` 在 `TokenizerChain.java`；`readAnalyzer`、`charFilterNodes`、`setExplicitLuceneMatchVersion` 在 `FieldTypePluginLoader.java`；`MockCharFilterFactory`、`remainder`、`requireInt` 在 test-framework 下的工厂类；`testQueryAnalysis`、`testIndexAnalysis`、`content2` 在 `TestCharFilters.java`。而 `MockCharFilter`、`HTMLStripCharFilter`、`MappingCharFilter` 的实现类在 Lucene 依赖里，仓内只有工厂与配置——这条边界在正文与源码落点里都标出来，避免把依赖里的机制写成 Solr 的。

<figure class="wiki-viz" data-viz="solr-charfilter-query-diff" data-kind="state-diff" data-title="映射前后同一段文本的切词结果"></figure>

## 一次操作里数据怎么变

跟踪 `TestCharFilters` 的四个文档与两次查询，看字符改写发生在哪一侧、查询词怎么被改写后才命中。

| 字段 | 文档写入时的文本 | 索引里实际的词元 | 查询输入 | 查询侧改写后 | 命中 |
|---|---|---|---|---|---|
| content（text 类型） | `aab` | `aab`（索引侧无 charFilter） | `ab` | `aab`（查询侧改写） | id=1 |
| content（text 类型） | `aabaa` | `aabaa`（未改写） | `aba` | `aabaa`（查询侧改写） | id=2 |
| content2（text2 类型） | `ab` | `aab`（索引侧改写） | `aab` | `aab`（查询侧无 charFilter） | id=3 |
| content2（text2 类型） | `aba` | `aabaa`（索引侧改写） | `aabaa` | `aabaa`（未改写） | id=4 |

四个观察点。**第一，改写方向是对称的**：`content` 字段把查询词翻倍，让用户输入 `ab` 时能查到文本里本来就写成 `aab` 的文档；`content2` 字段把文档文本翻倍，让用户输入 `aab` 时能查到原文写成 `ab` 的文档。两侧实现同一个目标——让「翻倍后相同」的两串文本相遇，但改的是不同的一侧。**第二，位置与偏移随改写调整**：字符过滤器在 Reader 层工作，改的是字符序列本身，分词器拿到的已经是改写后的文本，因此词元偏移对应改写后的串——这与词干过滤器「只改词元文本不改偏移」形成对照。**第三，只应用一次**：测试注释写得很清楚——查询跑两遍要确认复用不会把 `ab` 翻成 `aaaab`，否则 numFound 会归零。**第四，两侧不一致是刻意配置**：`schema-charfilters.xml` 故意让两个字段类型各只在单侧挂 charFilter，这在生产里通常是错误配置，但在测试里是精确控制变量的手段。

把这组事实与映射表的用法对照，会看到同一个模式的两种规模。`MockCharFilter` 用一条简单规则演示「改一个字符就能改变命中集合」；`mapping-ISOLatin1Accent.txt` 用 246 行规则做批量归一化，把 `À`、`Á`、`Â` 都变成 `A`，让不同来源的重音形态收敛到同一个词项。前者是测试可控的最小样本，后者是生产里的实际配置，两者都遵循「分词前改写、两侧要一致、改动需 reload」这三条规律。若只在索引侧挂映射、查询侧漏挂，用户输入带重音的词时查询词保持原样，而索引里已经是 ASCII，两边对不上——这正是 `text` 与 `text2` 两个字段类型在测试里反复演示的不一致代价。

## 关键取舍

**源码事实**：`TokenizerChain.initReader` 逐个 `charFilter.create(cs)` 包 Reader，`initReaderForNormalization` 逐个 `charFilter.normalize(reader)`；`FieldTypePluginLoader.readAnalyzer` 按 `name` 或 `className` 二选一创建 `CharFilterFactory`，双给或都不给都抛 `SolrException`；`schema-analyzer-by-name.xml` 的 `charfilthtmlmap` 按 `htmlStrip → mapping → whitespace` 顺序声明；`TestCharFilters` 用 `remainder=7` 的 mock 把 `a` 翻倍，验证 `ab↔aab`、`aba↔aabaa` 的双向命中与复用只应用一次。

**架构推论**：字符过滤放在 Reader 层，让它对后续所有词元统一生效——一次改写覆盖整段文本，不需要每个词元都判断一遍。代价是改写的粒度只能是字符级规则，做不到「只对某些词生效」；要做词级决策就得留到分词后的 token filter 层。这个取舍解释了为什么停用词、词干都是词元过滤器而字符过滤不是。

**取舍点**：按名写法 vs 按类写法。按名（`name="htmlStrip"`）简短、与 SPI 注册机制配合；按类（`class="solr.HTMLStripCharFilterFactory"`）显式、能看到具体实现类。两者在加载期分别走 `CharFilterFactory.forName` 与 `loader.newInstance`，双声明被拒绝。选哪种是风格问题，但同一份 schema 里保持一致更利于维护。

**取舍点**：在索引侧改还是在查询侧改。`TestCharFilters` 的两个字段类型给出两种答案：对写入方不可控的文本（如网页抓取的脏数据）在索引侧清洗最省事；对用户输入形态不可控的场景（如用户可能省略重音）在查询侧归一化更灵活。两侧都改当然最稳，但要多维护一份规则、多付一次改写成本。这与停用词两侧同链的取舍不同——那里两侧同链是硬要求，这里按哪侧改是策略选择。

**架构推论**：`create` 与 `normalize` 两条路径共用同一份工厂数组，是一种「一份配置、两种消费方式」的设计。它让常规查询与多词项查询看到一致的规则，代价是每个过滤器实现都要正确区分两种方法的语义。排查前缀/通配查询异常时，只看 `create` 链是不够的。

## 边界与常见误解

- **以为字符过滤在分词之后**：其实它在分词之前，`TokenizerChain.initReader` 把 Reader 逐层包好再给 tokenizer；它改的是整段字符流，与停用词/词干这些词元过滤器不是一层。
- **以为 `name` 和 `class` 可以同时写以保险**：其实 `FieldTypePluginLoader.readAnalyzer` 遇到两者都非空会记 error 并抛 `SolrException`，两者都空也抛；一个 charFilter 节点必须恰好有其中一种定位方式。
- **以为映射表只在查询侧生效**：其实它跟分析器走，`schema-charfilters.xml` 的 `text` 只在查询侧挂、`text2` 只在索引侧挂；漏挂一侧会让两侧文本形态对不上。
- **以为改了映射文件立即生效**：其实工厂在加载时读入规则，运行中的过滤器持有已读入的状态；要 reload core 才重新加载，这与停用词表的换代约束同类。
- **以为字符串按原样被改写算法处理**：其实仓内只有工厂与配置，`MockCharFilter`、`HTMLStripCharFilter`、`MappingCharFilter` 的实现来自 Lucene；`MockCharFilter` 的完整类名是 `org.apache.lucene.tests.analysis.MockCharFilter`，改写的算法细节不在 Solr 仓里。
- **以为复用分析链会叠加改写**：其实 `testQueryAnalysis` 与 `testIndexAnalysis` 都特意跑两遍验证「once and only once」，`ab` 翻倍一次得到 `aab`，再多翻一次就不命中了。
- **以为 `ß => ss` 这种一到多映射不合法**：其实文件头注释明确 target 长度可以为 0、也可以比 source 长，`"ß" => "ss"` 与 `"\n" => ""` 都是合法规则。
- **以为多词项查询走 `create` 路径**：其实 `getMultiTermAnalyzer()` 里的匿名 Analyzer 用 `charFilter.normalize(cs)`；只实现 `create` 的过滤器会让通配符/范围查询与实际索引文本不一致。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/analysis/TokenizerChain.java` | `initReader` / `initReaderForNormalization` / `getCharFilterFactories` | 在 Reader 层按数组顺序串联字符过滤器 |
| `solr/core/src/java/org/apache/solr/schema/FieldTypePluginLoader.java` | `readAnalyzer` / `forName` / `newInstance` | 按名或按类工厂化 charFilter，拒绝双声明 |
| `solr/core/src/test/org/apache/solr/analysis/TestCharFilters.java` | `testQueryAnalysis` / `testIndexAnalysis` / `content2` | 用翻倍规则验证两侧改写与复用只一次 |
| `solr/core/src/test-framework/src/java/org/apache/solr/analysis/MockCharFilterFactory.java` | `remainder` / `requireInt` / `create` | 最小字符过滤器工厂样本 |
| `solr/core/src/test-files/solr/collection1/conf/schema-analyzer-by-name.xml` | `charfilthtmlmap` / `htmlStrip` / `mapping` | 按名声明的剥标签与重音映射链 |
| `solr/core/src/test-files/solr/collection1/conf/schema-charfilters.xml` | `MockCharFilterFactory` / `remainder` / `text2` | 索引侧与查询侧单侧挂过滤器的对照配置 |

## 参考

- [Apache Solr 源码仓库](https://github.com/apache/solr)
- [Solr 参考指南：分析器、分词器与过滤器](https://solr.apache.org/guide/solr/latest/indexing-guide/analyzers.html)
- [Lucene CharFilterFactory API](https://lucene.apache.org/core/9_0_0/analysis/common/org/apache/lucene/analysis/CharFilterFactory.html)
- [Solr 按名解析分析组件（SOLR-13593）](https://issues.apache.org/jira/browse/SOLR-13593)

## 与主核 / AI 的关系

对照主核 `engine/db/`：主核的精确匹配不做文本归一化，存什么就查什么；Solr 在写入与查询两端各插一层字符改写，让不同来源的文本形态收敛到同一批词项。这是「读路径与写路径对称」原则在分析链最前端的体现。

**其一，清洗要放在合适的层。** 字符级、与词无关的清洗（去标签、去重音、空白归一）放在分词前的 Reader 层一次做完；词级决策（停用词、词干）留到分词后的过滤器层。agent 处理输入时同样该分清「整段预处理」与「逐项处理」，把前者塞进后者会重复劳动，把后者塞进前者会丢语义。

**其二，两侧对称性不一定是对等的改动。** `TestCharFilters` 演示了两种达成对称的方式：改查询侧或改索引侧。对不可控的外部输入，在索引侧清洗通常更省事；对不可控的用户输入，在查询侧归一化更灵活。agent 做记忆检索时也要选清楚：写入时归一化一次，还是每次查询时归一化——前者省查询成本，后者对历史数据更宽容。

**其三，外部资源是配置的一部分。** 映射表与停用词表都是随配置部署的文件，改动要换代才生效。agent 把词表、规则表放在配置里时，同样要显式管理「已更新」与「已加载」之间的窗口，并把这个窗口做成可观测的状态，而不是假设改完就生效。

**其四，诚实标注依赖边界。** `MockCharFilter` 来自 Lucene，Solr 仓内只有工厂。agent 读系统时把「自己实现的」与「依赖提供的」分清，能避免把不可见的内部机制编造成事实——本页所有能确信的行为，都来自仓内可见的装配代码与测试断言。
