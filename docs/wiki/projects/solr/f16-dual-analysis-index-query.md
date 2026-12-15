---
project: solr
feature: dual-analysis-index-query
title: 索引与查询的双分析路径
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/schema/FieldType.java
    symbols: [FieldType, indexAnalyzer, queryAnalyzer, getIndexAnalyzer, getQueryAnalyzer, supportsAnalyzers, setIndexAnalyzer, setQueryAnalyzer, createField]
  - path: solr/core/src/java/org/apache/solr/schema/TextField.java
    symbols: [TextField, getFieldQuery, parseFieldQuery, getSpecializedRangeQuery, analyzeMultiTerm, getMultiTermAnalyzer, supportsAnalyzers]
  - path: solr/core/src/java/org/apache/solr/schema/FieldTypePluginLoader.java
    symbols: [FieldTypePluginLoader, readAnalyzer, setIsExplicitAnalyzer, setIsExplicitQueryAnalyzer]
  - path: solr/core/src/java/org/apache/solr/schema/IndexSchema.java
    symbols: [IndexSchema, refreshAnalyzers, SolrIndexAnalyzer, SolrQueryAnalyzer, getIndexAnalyzer, getQueryAnalyzer, analyzerCache]
  - path: solr/core/src/java/org/apache/solr/update/DocumentBuilder.java
    symbols: [DocumentBuilder, addField, createFields]
  - path: solr/core/src/java/org/apache/solr/parser/SolrQueryParserBase.java
    symbols: [SolrQueryParserBase, getFieldQuery, QueryBuilder]
---

# 索引与查询的双分析路径

## 先讲个场景

一篇文档里写着 `iPhone 15 Pro`，用户搜索 `iphone`。文档能被搜到，是因为写入时 `iPhone 15 Pro` 被切成 `iphone`、`15`、`pro` 三个小写词项存进倒排索引；查询时 `iphone` 也被同样切成一个小写词项，两边词项相同才匹配得上。如果有人把查询侧的分析器换成不做小写化的版本，查询词变成 `iphone`（本来就是小写，看似没问题），但换成 `IPHONE` 就会变成大写词项 `IPHONE`，与索引里的小写 `iphone` 对不上，命中率骤降甚至全丢。**同一份文本在索引侧与查询侧各被分析一遍，只有两侧规则一致，词项才能相遇**。这听起来是理所当然的，但 Solr 的实现里"两侧"真的是两份独立对象：`FieldType` 同时持有 `indexAnalyzer` 与 `queryAnalyzer`，`IndexSchema` 同时维护 `SolrIndexAnalyzer` 与 `SolrQueryAnalyzer` 两张按字段名索引的缓存，此外还有第三份 `multiTermAnalyzer` 专门服务通配与范围查询。这一页讲清两条路径分别从哪里取分析器、在什么时机跑、以及分析不一致为什么直接毁掉召回。

<figure class="wiki-viz" data-viz="solr-dual-analysis-seq" data-kind="sequence-diagram" data-title="索引文本与查询文本各自走分析器的时序"></figure>

## 一句话职责

`FieldType` 用 `indexAnalyzer` 与 `queryAnalyzer` 两份分析器分别服务写入与查询，`IndexSchema` 用两张按字段名索引的缓存加速取用，`TextField.getFieldQuery` 在查询侧调 `getQueryAnalyzer` 把查询文本切成词项，使两侧词项能匹配。

## 机制是什么

### 两份分析器字段，默认指向同一个对象

`FieldType` 里有 `private Analyzer indexAnalyzer = new DefaultAnalyzer(256);` 与 `private Analyzer queryAnalyzer = indexAnalyzer;`。注意第二个字段的初始化：它直接把 `indexAnalyzer` 的引用赋给 `queryAnalyzer`，所以默认情况下两侧是**同一个对象**。只有 `TextField` 这种覆写 `supportsAnalyzers()` 返回 true 的类型，才允许 `setIndexAnalyzer` 与 `setQueryAnalyzer` 分别替换。`FieldTypePluginLoader.readAnalyzer` 在加载 schema 时按 type 属性读三份 analyzer：无 type 或 `type="index"` 的读成 index，`type="query"` 的读成 query，`type="multiterm"` 的读成 multi。只配一份时它会被回退给两侧，并置 `isExplicitAnalyzer=false` / `isExplicitQueryAnalyzer=false`；两者都配时两个显式标志都为 true。所以"两侧一致"不是类强制的，而是默认配置的结果——**一旦显式配了 query 分析器，一致性就变成配置作者的责任**。

### 索引侧：DocumentBuilder 生成字段时不直接分析

写入路径上，`DocumentBuilder.addField` 遍历 `field.getType().createFields(field, val)` 返回的 `IndexableField` 列表并逐个 `doc.add(f)`。`FieldType.createField` 先 `toInternal(value.toString())` 做外部值到内部值的转换，再用字段名与内部值造 `IndexableField`，把 `SchemaField` 本身当作 `IndexableFieldType` 传进去（它的 `indexed()` 与 `tokenized()` 决定 Lucene 怎么处理）。**这里没有调用 analyzer**——analyzer 是在 Lucene 的 `IndexWriter` 消费 Document 时，通过 `Analyzer` 参数按字段名拿到的，也就是 `IndexSchema.SolrIndexAnalyzer`。索引分析器是写入链条里一个"间接参与者"：Solr 把它交给 Lucene，Lucene 在建倒排项时调用它。查询分析器则被 Solr 自己直接调用——这个不对称是理解两条路径的关键。

### 查询侧：TextField.getFieldQuery 直接调 getQueryAnalyzer

查询路径上，`TextField.getFieldQuery(QParser parser, SchemaField field, String externalVal)` 的实现只有一行：`return parseFieldQuery(parser, getQueryAnalyzer(), field.getName(), externalVal);`。`parseFieldQuery` 再调 `new QueryBuilder(analyzer).createPhraseQuery(field, queryText)`，让 Lucene 的 `QueryBuilder` 用这个分析器把查询文本切成词项并构造短语查询。`SolrQueryParserBase` 在解析 `field:value` 语法时把字段与值交给 FieldType 的 `getFieldQuery`——**所以查询侧分析是同步发生在查询解析阶段的，发生在 searcher 拿到查询对象之前**。这也解释了为什么查询侧换分析器"立刻"影响命中率：每次查询都会重新跑一遍。

### 第三份分析器：多词项查询专用

`TextField` 还持有 `protected Analyzer multiTermAnalyzer`。类注释明确说它用于 "wildcard, prefix, regex and other multiterm queries"，并会"组装一份由 charfilter 与小写化过滤器构成的 tokenizer + filters"。`getSpecializedRangeQuery` 对范围查询的两端分别调 `analyzeMultiTerm(field.getName(), part1/part2, multiAnalyzer)`，再构造 `SolrRangeQuery`。`analyzeMultiTerm` 有个硬约束：期望输入恰好产生一个词元；零个词元返回 null（注释说可能是被 StopFilter 过滤掉了），超过一个就抛 `SolrException(BAD_REQUEST, "analyzer returned too many terms for multiTerm term: ...")`。**这份分析器既不等于 indexAnalyzer 也不等于 queryAnalyzer**，它是第三条路径，专门处理"整段输入当成一个词项"的查询语义。

### 两张按字段名索引的缓存

`IndexSchema.refreshAnalyzers()` 重建两个内部类 `SolrIndexAnalyzer` 与 `SolrQueryAnalyzer`。两个类各自维护 `HashMap<String, Analyzer> analyzers`，`analyzerCache()` 遍历所有字段，用 `f.getType().getIndexAnalyzer()` 或 `getQueryAnalyzer()` 按字段名填充缓存；`getAnalyzer(fieldName)` 先查缓存，没命中就退回 `getDynamicFieldType(fieldName).getIndexAnalyzer()/getQueryAnalyzer()`。`ManagedIndexSchema.addFields` 在造新 schema 后立即调 `newSchema.refreshAnalyzers()`——**所以运行时新增字段不会让查询侧拿到旧分析器映射**。两张缓存分开存在这件事本身就是"双路径"的证据：Lucene 写入时按字段名问 `SolrIndexAnalyzer`，Solr 解析查询时按字段名问 `SolrQueryAnalyzer`。

<figure class="wiki-viz" data-viz="solr-dual-analysis-tokens" data-kind="state-diff" data-title="同一短语在索引侧与查询侧切出词项的对比"></figure>

## 数据结构长什么样

### FieldType 里的三个 Analyzer 引用

`FieldType` 的三个分析器引用是 `indexAnalyzer`（默认 `new DefaultAnalyzer(256)`）、`queryAnalyzer`（默认等于 indexAnalyzer）、以及子类 `TextField` 里的 `multiTermAnalyzer`（默认 null）。`DefaultAnalyzer` 是 FieldType 内部的兜底实现，处理不需要复杂分析的字段类型。`supportsAnalyzers()` 默认返回 false，`TextField` 覆写为 true——这是"哪些字段类型允许配置分析器"的开关。三个显式标志 `isExplicitAnalyzer`、`isExplicitQueryAnalyzer`、`isExplicitMultiTermAnalyzer` 记录用户是否显式配置，决定 `/schema` 回显时用 `analyzer` 还是 `indexAnalyzer`/`queryAnalyzer` 字段名。

### 两张缓存的键与查表顺序

`SolrIndexAnalyzer` 与 `SolrQueryAnalyzer` 的 `analyzers` 是 `HashMap<String, Analyzer>`，键是字段名，值是该字段类型的分析器。`analyzerCache()` 遍历 `fields` 时对每个字段 `put(f.getName(), analyzer)`，因此同名字段只保留最后一次放入的值——正常情况下字段名唯一，不会冲突。`getAnalyzer(fieldName)` 的查表顺序是"先精确字段名，未命中则按动态字段模式取类型分析器"。这解释了为什么动态字段（`*_txt`）也能被正确分析：缓存里没有 `price_txt` 这个键，但 `getDynamicFieldType("price_txt")` 能返回匹配的类型，进而拿到分析器。

### 查询侧的 QueryBuilder 与 SolrQueryParserBase

`parseFieldQuery` 用 `new QueryBuilder(analyzer).createPhraseQuery(field, queryText)` 构造短语查询。`QueryBuilder` 是 Lucene 的分析式查询构造器，它用传入的 analyzer 切词，并按位置信息决定构造 TermQuery、PhraseQuery 还是 MultiPhraseQuery。`SolrQueryParserBase` 负责把 `field:value` 这类查询语法拆成字段名与外部值，再交给 `FieldType.getFieldQuery`——**字段名决定去哪张缓存取分析器，外部值决定分析器切出什么词项**。两者的组合才决定最终查询形状。

### 多词项分析器的输入契约

`analyzeMultiTerm` 用 try-with-resources 打开 `analyzerIn.tokenStream(field, part)`，先 `source.reset()`，取 `TermToBytesRefAttribute`，再 `incrementToken()`。第一次返回 false 时返回 null；第一次 true 时 `BytesRef.deepCopyOf(termAtt.getBytesRef())` 复制词项字节；紧接着第二次 `incrementToken()` 若仍为 true 就抛 BAD_REQUEST。这个"必须恰好一个词元"的契约把多词项查询与普通的短语查询彻底分开——普通短语查询可以有很多词项，而范围端点、前缀、通配只能是一个。零词元返回 null 也意味着端点被停用词过滤掉时范围查询会退化，这是配置停用词过滤器时必须注意的边界。`source.end()` 在返回前被调用，确保流被正常收尾。

### 两份缓存的重建与字段类型关系

`refreshAnalyzers()` 在 `IndexSchema` 构造末尾与每次 schema 换代时都被调用，两个缓存类 `SolrIndexAnalyzer` / `SolrQueryAnalyzer` 是 `IndexSchema` 的内部类，各自持有创建它的 schema 引用。`analyzerCache()` 里缓存的 Analyzer 直接来自 `f.getType().getIndexAnalyzer()`——也就是字段类型对象上的那份引用，而不是重新构造。**这意味着缓存与 FieldType 里的两份分析器引用是同一批对象**：`setLatestSchema` 换新 schema 后必须重建缓存，否则缓存里会留着旧 FieldType 的分析器。两个缓存类都覆写 `getAnalyzer(String fieldName)`，精确查表未命中时走动态字段回退——这保证了 `*_txt` 这类没有显式声明的字段也能从匹配到的动态字段类型拿到正确的分析器。

### 显式标志如何决定 schema 回显

`FieldType.getNamedPropertyValues` 在回显时先看 `isExplicitQueryAnalyzer()`：为真就把查询分析器挂在 `queryAnalyzer` 字段下，否则看 `isExplicitAnalyzer()` 决定索引分析器挂在 `analyzer` 还是 `indexAnalyzer` 字段下。`getAnalyzerProperties(analyzer)` 对 `TokenizerChain` 展开三段工厂配置，对普通 analyzer 只回显 className。这三个标志加两份分析器引用合起来解释了 `/schema` 接口输出的一个常见疑惑：**回显里只有一个 analyzer 字段不等于只有一份分析器**，它只说明用户只显式配了一份，另一份是同一个对象的回退引用。排查分析不一致时，第一步就该从这里确认两侧到底是不是同一份配置。

## 怎么实现的

### 第一步：加载 schema 时装配三份分析器

`FieldTypePluginLoader.readAnalyzer` 按 type 属性分别读 query、multiterm、index 三类 analyzer 节点。非 `HasImplicitIndexAnalyzer` 分支里：只配 query 时 `queryAnalyzer` 保持、`analyzer` 回退到 queryAnalyzer 且 `setIsExplicitAnalyzer(false)`；只配 index 时 `queryAnalyzer = analyzer` 且 `setIsExplicitQueryAnalyzer(false)`；两者都配时两个显式标志为 true。对 `TextField`，若没显式配 multiterm 就调 `constructMultiTermAnalyzer(queryAnalyzer)`，否则 `setIsExplicitMultiTermAnalyzer(true)`。装配完成后 `ft.setIndexAnalyzer(analyzer)` 与 `ft.setQueryAnalyzer(queryAnalyzer)` 把两份对象装进 FieldType。

### 第二步：构建索引时把索引分析器交给 Lucene

`IndexSchema.refreshAnalyzers()` 填充 `SolrIndexAnalyzer` 缓存，Lucene 写入时通过它按字段名拿到索引分析器。`DocumentBuilder.addField` 只负责生成 `IndexableField`——它把 `SchemaField` 作为 `IndexableFieldType` 传入 `createField(field.getName(), val, field)`，其中 `indexed()` 与 `tokenized()` 告诉 Lucene 这个字段需要被分词建索引。真正的分析发生在 Lucene 内部：`IndexWriter` 拿到 Document 后，对每个 tokenized 字段调用索引分析器的 `tokenStream(fieldName, value)`。**Solr 在这一步不直接调用 analyzer**，这也是为什么在 `DocumentBuilder` 里看不到分析调用。

### 第三步：setLatestSchema 后重建两张缓存

运行时 schema 变更（见 f14）会造新的 `ManagedIndexSchema` 并调 `refreshAnalyzers()`。两个缓存被重建，`SolrIndexAnalyzer` 与 `SolrQueryAnalyzer` 各自从新 schema 的字段类型取分析器。**索引分析与查询分析共享同一个"何时更新"的时点**——都在 schema 换代时重建，不会出现一侧新一侧旧的中间态（但 searcher 换代仍晚于 schema 换代，查询侧能否看见新字段取决于 searcher 是否已重开）。

### 第四步：解析查询时按字段名取查询分析器

用户输入 `title:iphone` 时，`SolrQueryParserBase` 把字段名 `title` 与外部值 `iphone` 分离，调 `FieldType.getFieldQuery(parser, field, externalVal)`。`TextField.getFieldQuery` 直接 `parseFieldQuery(parser, getQueryAnalyzer(), field.getName(), externalVal)`，把查询分析器交给 `QueryBuilder`。`getQueryAnalyzer()` 返回 `FieldType.queryAnalyzer`——如果在 schema 里显式配了 `queryAnalyzer`，这里拿到的就是那份独立对象；否则与 `indexAnalyzer` 是同一个引用。

### 第五步：QueryBuilder 用查询分析器切词并构造查询

`QueryBuilder.createPhraseQuery(field, queryText)` 用传入的分析器把外部值切成词项，读位置增量决定查询形状：一个词项生成 TermQuery，多个连续词项生成 PhraseQuery，位置重叠（同义词或反转词元）时可能生成 MultiPhraseQuery。**这一步是"两侧规则必须一致"的落地点**——如果查询分析器把 `iphone` 切成 `iphone`，而索引侧把它切成 `i` `phone`（不同分词器），两个词项集合没有交集，查询必然落空。

### 第六步：范围与通配查询走第三条路径

对 `field:[a TO z]` 或 `field:foo*`，`TextField.getSpecializedRangeQuery` 取 `getMultiTermAnalyzer()`，对下界与上界各调一次 `analyzeMultiTerm`。`analyzeMultiTerm` 用多词项分析器切词，要求恰好一个词元，返回它的 `BytesRef`；零个返回 null，多个抛 BAD_REQUEST。最后用两个端点构造 `SolrRangeQuery`。前缀/通配查询不走 `getFieldQuery`，所以**查询侧配的 queryAnalyzer 对它们没有影响**——这也是"分析一致性"讨论里常被漏掉的一层。

### 第七步：分析不一致的三种典型形态

第一种是显式配错：只给 query 分析器配了与 index 不同的过滤器链，导致同义词在索引侧展开、查询侧不展开（或反过来）。第二种是版本演进：索引阶段用旧分析器写了词项，后来改了 schema 里 indexAnalyzer 但没重建索引，新查询分析器的词项与旧索引词项对不上。`FieldType.getAnalyzerProperties` 把两侧配置回显到 `/schema`，是排查这类问题的第一个入口。第三种是动态字段回退：`getAnalyzer(fieldName)` 在精确匹配失败时退回动态类型分析器，若动态类型的规则与显式字段不同，同类字段的查询行为会不一致。

### 第八步：定位分析不一致的方法

用 Solr 的分析接口（Analysis UI / `/analysis/field`）分别以索引模式与查询模式提交同一段文本，对比两侧词项序列：词项文本、位置增量、payload 任何一处不同都会导致匹配失败。若两侧一致但仍不命中，就要怀疑索引是在旧分析器下写的（第二种形态），需要重建索引。若只有通配/范围查询不命中，则去看第三份 `multiTermAnalyzer` 的回显配置——许多"主查询命中、通配不命中"的问题都出在这里。把三条路径的词项序列并排列出，是排查分析类问题的标准做法。

## 一次操作里数据怎么变

跟踪一个字段 `title` 从写入到查询的完整过程，看两次分析产生的词项。

| 阶段 | 输入 | 分析器来源 | 输出词项 |
|---|---|---|---|
| 写入 | `iPhone 15 Pro` | IndexSchema.SolrIndexAnalyzer 按 title 取 | `[iphone, 15, pro]` |
| 建索引 | 上面的词项 | Lucene IndexWriter 写倒排 | 倒排项 iphone/15/pro → doc 1 |
| 查询解析 | `title:iphone` | FieldType.getQueryAnalyzer | `[iphone]` |
| 构造查询 | 上面的词项 | QueryBuilder.createPhraseQuery | TermQuery(title:iphone) |
| 匹配 | 查询词项 vs 倒排项 | 两侧词项相等 | 命中 doc 1 |

三个观察点：**第一，两侧分析发生在不同组件里**——写入经 Lucene `IndexWriter`，查询经 Solr 的 `QueryBuilder`，所以"两侧一致"必须靠配置保证而不是代码保证。**第二，两侧取分析器都按字段名查表**——索引侧查 `SolrIndexAnalyzer`，查询侧经 FieldType 拿到 queryAnalyzer，字段名错配会导致两侧取到不同类型的分析器。**第三，词项相等是匹配的唯一判据**——位置增量影响短语查询的形状，但词项文本不相同就一定不命中。把查询侧分析器换成大写不折叠版本后，`IPHONE` 产生的词项 `IPHONE` 与索引里的 `iphone` 不等，命中率立刻骤降，这正是"分析一致性是检索前提"的直接含义。

换一个角度读这张表：它其实把"文本变成词项"这件事拆成了两个独立的时间点——写入时刻与查询时刻。写入时刻的分析结果被固化进倒排索引，此后不会自动改变；查询时刻的分析每次请求都重新跑。这种不对称解释了两条排障经验：**改查询分析器能立刻改变命中行为，但改索引分析器必须重建索引才生效**。也解释了为什么 `refreshAnalyzers()` 必须在 schema 换代时同时重建两张缓存——如果只重建索引缓存，查询侧仍会用旧 FieldType 的分析器，两侧的"当前规则"就会出现时间差。对调用方而言，最稳妥的做法是把索引配置与查询配置放进同一份 schema 定义、一起版本化，避免任何一侧单独漂移。

<figure class="wiki-viz" data-viz="solr-dual-analysis-multiterm" data-kind="flow-chart" data-title="多词项分析器对词元数量的分支与拒绝"></figure>

## 关键取舍

**源码事实：** `FieldType.queryAnalyzer` 默认直接引用 `indexAnalyzer`；只有 `supportsAnalyzers()` 为 true 的类型允许分别替换；`TextField.getFieldQuery` 直接调 `getQueryAnalyzer()`；`analyzeMultiTerm` 对多于一个词元抛 BAD_REQUEST；`IndexSchema` 维护两张独立分析器缓存。

**架构推论：** 用"默认同一引用、可配置分离"而不是"永远强制一致"，把灵活性留给用户，但把一致性责任也交给用户。代价是配置错误不会在加载期报错——两份分析器都能正常实例化，只有词项不匹配时才会暴露。

**架构推论：** 索引分析交给 Lucene、查询分析由 Solr 自己做，造成两条路径的实现不对称。好处是查询侧能精细控制查询形状（Term/Phrase/MultiPhrase），代价是排查时必须同时理解两套调用栈，不能假设"同一段分析代码跑两遍"。

**架构推论：** 多词项查询另配第三份分析器并要求恰好一个词元，是用"语义专一"换"通用性"：通配与范围查询的语义与分词天然冲突，只能单独处理。代价是配置者要维护三份而不是一份分析器。

**取舍点：** `analyzeMultiTerm` 零词元返回 null、多词元抛异常，把"端点被停用词吃掉"设计成软退化（范围端点缺失），把"配置产生多词元"设计成硬错误——前者可能是有意的，后者几乎一定是配置错。

## 边界与常见误解

- **以为 Solr 在 DocumentBuilder 里直接调用分析器分词**：其实 `DocumentBuilder.addField` 只生成 `IndexableField`，索引分析由 Lucene 的 `IndexWriter` 按 `SolrIndexAnalyzer` 间接完成；在 DocumentBuilder 里找不到分析调用是正常的。
- **以为 `indexAnalyzer` 与 `queryAnalyzer` 字段一定指向两个对象**：其实 `FieldType` 初始化时 `queryAnalyzer = indexAnalyzer`，只配一份 analyzer 时两者是同一个引用；显式分别配置才会分离。
- **以为改了 schema 里 queryAnalyzer 就能立刻修好已有数据**：其实查询分析只影响新查询，已写入的倒排项仍由旧的索引分析器产生；若两侧规则本就不一致，必须重建索引才能让词项重新对齐。
- **以为通配/范围查询也走 queryAnalyzer**：其实它们走第三份 `multiTermAnalyzer`，由 `getSpecializedRangeQuery` + `analyzeMultiTerm` 处理；queryAnalyzer 配得再对，通配比不命中时问题在多词项分析器。
- **以为 `analyzeMultiTerm` 返回 null 是错误**：其实零词元（例如端点被停用词过滤）返回 null 是设计内的软退化，只有"多于一个词元"才抛 `SolrException(BAD_REQUEST, ...)`。
- **以为动态字段的查询一定按显式字段的分析器走**：其实 `getAnalyzer(fieldName)` 精确匹配失败时退回 `getDynamicFieldType(fieldName)` 的分析器，动态字段类型配置不同会导致同类字段行为不一致。
- **以为回显里只有一个 analyzer 字段就说明两侧只配了一份规则**：其实 `FieldType.queryAnalyzer` 默认直接引用 `indexAnalyzer`，只显式配一份时另一侧是同一对象的回退引用；两个显式标志才记录"用户是否真的分别配过"。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/schema/FieldType.java` | `indexAnalyzer` / `queryAnalyzer` | 两份分析器引用，默认同对象 |
| `solr/core/src/java/org/apache/solr/schema/TextField.java` | `getFieldQuery` / `parseFieldQuery` | 查询侧用 queryAnalyzer 构造短语查询 |
| `solr/core/src/java/org/apache/solr/schema/TextField.java` | `getSpecializedRangeQuery` / `analyzeMultiTerm` | 多词项查询的第三份分析路径 |
| `solr/core/src/java/org/apache/solr/schema/FieldTypePluginLoader.java` | `readAnalyzer` | 装配三份分析器与显式标志 |
| `solr/core/src/java/org/apache/solr/schema/IndexSchema.java` | `SolrIndexAnalyzer` / `SolrQueryAnalyzer` | 两张按字段名索引的分析器缓存 |
| `solr/core/src/java/org/apache/solr/update/DocumentBuilder.java` | `addField` | 写入侧生成 IndexableField，分析交给 Lucene |

## 参考

- [Apache Solr 源码仓库](https://github.com/apache/solr)
- [Solr 官方参考指南：分析器、分词器与过滤器](https://solr.apache.org/guide/solr/latest/indexing-guide/analyzers.html)
- [Solr 官方参考指南：字段类型定义与分析器配置](https://solr.apache.org/guide/solr/latest/indexing-guide/field-types.html)
- [Lucene QueryBuilder 与查询分析](https://lucene.apache.org/core/9_0_0/queryparser/)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的查询执行器：主核对同一份数据用同一套解析规则，Solr 把"文本转成词项"这件事在写入与查询两侧各做一遍，并要求两侧规则一致。两者都把"输入转换"当成独立的一层，但 Solr 的双路径多了一致性责任。

**其一，写入与读取的转换必须成对且一致。** 索引分析与查询分析是同一转换的两个方向，任何一方单独改动都会破坏匹配。agent 系统里若对同一内容做"入库时规范化 + 查询时规范化"，也要把这两份规范化当成一份契约来版本管理。

**其二，默认共享、显式分离是降低配置负担的有效手段。** `queryAnalyzer = indexAnalyzer` 让绝大多数用户只需配一份；需要分离时再显式配第二份。agent 的工具链默认参数也应优先共享同一份定义，只在确有差异处覆写。

**其三，语义冲突的输入要另开专路而不是硬塞通用流程。** 通配/范围查询与分词语义冲突，Solr 用第三份 `multiTermAnalyzer` 解决。agent 遇到某类输入与通用流程不匹配时，应显式分流，而不是在通用流程里加特例分支。

**其四，软退化与硬错误要分开。** `analyzeMultiTerm` 零词元返回 null、多词元抛异常，把"可能是有意的"与"几乎一定是错的"区别对待。agent 的容错设计同样应区分可接受的空结果与必须立刻报错的非法状态。
