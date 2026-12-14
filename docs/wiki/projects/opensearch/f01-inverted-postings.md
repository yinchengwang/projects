---
project: opensearch
feature: inverted-postings
title: 倒排索引与 postings：从词项查找落到 Lucene 格式与 fuzzy 短路
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/query/TermQueryBuilder.java
    symbols: [TermQueryBuilder, doToQuery, doRewrite, MatchNoDocsQuery, termQueryCaseInsensitive]
  - path: server/src/main/java/org/opensearch/index/mapper/MappedFieldType.java
    symbols: [MappedFieldType, termQuery, termsQuery, termQueryCaseInsensitive]
  - path: server/src/main/java/org/opensearch/index/codec/CodecService.java
    symbols: [CodecService, DEFAULT_CODEC, BEST_COMPRESSION_CODEC, LUCENE_DEFAULT_CODEC, codec]
  - path: server/src/main/java/org/opensearch/index/codec/PerFieldMappingPostingFormatCodec.java
    symbols: [PerFieldMappingPostingFormatCodec, getPostingsFormatForField, getDocValuesFormatForField, docIdPostingsFormat, mapperService]
  - path: server/src/main/java/org/opensearch/index/codec/fuzzy/FuzzyFilterPostingsFormat.java
    symbols: [FuzzyFilterPostingsFormat, FUZZY_FILTER_CODEC_NAME, FUZZY_FILTER_FILE_EXTENSION, FuzzyFilteredFieldsProducer, FilterAppliedTermsEnum, seekExact]
  - path: server/src/main/java/org/opensearch/index/codec/fuzzy/FuzzySetFactory.java
    symbols: [FuzzySetFactory, deserializeFuzzySet, createFuzzySet, BLOOM_FILTER_V1]
  - path: server/src/main/java/org/opensearch/index/mapper/MapperService.java
    symbols: [MapperService, fieldType]
---

# 倒排索引与 postings：从词项查找落到 Lucene 格式与 fuzzy 短路

## 先讲个场景

你给一个日志索引建了 `message` 这个 `text` 字段，写进去几条英文文档后 refresh，然后发一个 `term` 查询：`{"term": {"message": "quick"}}`。原文明明有 "Quick"，却查不中；换成小写 "quick" 就中。这第一层困惑与分析器有关，但紧接着你会遇到更奇怪的现象：同一个查询用在 `_id` 上时，集群管理员告诉你 `_id` 的查询被一层内存里的模糊集合拦了一道，命不中的根本不会去读磁盘。你于是想知道三件事。

第一，`term` 查询从构建器走到倒排表，中间到底经过哪几层——它并不是拿字符串去扫文档，而是先问字段类型「你的 termQuery 是什么」，再问 codec「这个字段用哪种 postings 格式」，最后才落到 Lucene 写出的那组文件上。第二，OpenSearch 作为 Elasticsearch 7.10.2 的分支，在 postings 这一层保留了什么、又改掉了什么：它没有 ES 那套按索引创建版本分档的 `PerFieldFormatSupplier`，默认 codec 是 `PerFieldMappingPostingFormatCodec`，但多了一个 ES 没有的 `_id` fuzzy 短路。第三，这个短路为什么敢在「可能误判为有」的前提下仍然正确——答案藏在 `seekExact` 的返回条件里。

这三个问题的答案分散在查询构建器、字段类型、codec 注册表和 fuzzy 装饰器四个地方。这一页把它们串成一条链，并明确一条边界：OpenSearch 的通用倒排文件由 Lucene 提供，仓内真正属于 OpenSearch 的机制是「按字段挑格式」与「在词项查找前加一层内存判定」，不要把一个通用 BKD 或 PFOR 细节错记到 OpenSearch 头上。

## 一句话职责

倒排索引把「词项 → 文档号以及词频、位置、偏移、payload」写成一组按字段与段分开的文件；OpenSearch 在 Lucene 的 codec 框架上接管了「每个字段用哪种 postings 格式」的决定。`CodecService` 把 codec 名字映射到实例，`PerFieldMappingPostingFormatCodec` 按字段身份在 Completion 专用格式、`_id` 的 `FuzzyFilterPostingsFormat` 包装与 Lucene 默认格式之间分派；查询侧则由 `TermQueryBuilder` 把值交给 `MappedFieldType.termQuery`，由字段类型产出真正的 Lucene Query。

## 机制是什么

### 用户能用它做什么

词项级精确查询是所有结构化过滤的基础：`term`、`terms` 走的是同一套 `termQuery`，只是后者用 `SHOULD` 把多个词项并起来；短语查询与高亮则进一步要求位置与偏移。对用户而言，倒排表意味着「查一个词项的成本与文档总数无关，只与含该词的文档数与词项字典规模有关」。文档号在段内编号，合并会重写段并重排编号，所以任何跨段缓存绝对文档号的做法都不成立。

### 先问字段，再问格式

查询与存储是两条独立的分派链。`doToQuery` 从 `QueryShardContext.fieldMapper(fieldName)` 取 `MappedFieldType`，字段类型决定「这个词项怎么变成 Query」；写入段时，`PerFieldMappingPostingFormatCodec.getPostingsFormatForField(field)` 从 `MapperService.fieldType(field)` 取 `MappedFieldType`，决定「这个字段的倒排怎么写」。两次都问同一个「字段是什么」，但发生在完全不同的时机——一个在查询 rewrite，一个在段构造。

### OpenSearch 在 postings 这一层加了什么

通用倒排格式来自 Lucene：词项字典、文档号、位置、payload/偏移分文件存放。OpenSearch 自己维护的是三件事：一是 `CodecService` 的名字表，把 `default`、`lz4`、`best_compression`、`zlib` 映射到不同压缩模式的 codec；二是 `PerFieldMappingPostingFormatCodec` 的逐字段分派；三是 `FuzzyFilterPostingsFormat` 这个装饰器——它自己不编码词项，只在外层做一次内存判定。

### 它不解决什么

它不决定分词与小写化，那是分析器链的事；不决定 BM25 打分；不决定段是否可见（refresh 负责）；不提供跨段稳定的文档号。它也不替代 mapping：`_id` 是否启用 fuzzy 集合来自索引设置，映射里没有对应字段类型。把这几件事混进 postings 层，会导致把「查不中」误判成编码错误。

### 上下游是谁

上游是 `TermQueryBuilder.doToQuery` 与 `doRewrite`；下游是 Lucene 的 `PostingsEnum`，由它逐个返回文档号。邻居是 `FuzzySetFactory`：它按字段名找到 `FuzzySetParameters`，当前只支持 `BLOOM_FILTER_V1` 一种集合类型，并负责从 `.fzd` 反序列化。再往上是 `CodecServiceFactory` 与 composite index 的注册机制，但那属于 codec 注册，不是倒排编码本身。

<figure class="wiki-viz" data-viz="opensearch-inverted-postings-graph" data-kind="graph-relate" data-title="词项查询到 postings 文件的指向关系：字段类型、codec 注册表与 fuzzy 分支"></figure>

## 数据结构长什么样

### `MappedFieldType` 是一个只有抽象方法的契约

`termQuery(Object value, @Nullable QueryShardContext context)` 是抽象方法，注释明确列出四类失败：值转不成预期类型、字段因配置不可搜、字段无论如何不可搜、分片查询异常。`termQueryCaseInsensitive` 有默认实现，但直接抛 `QueryShardException`，提示该字段类型不支持大小写不敏感查询——需要支持的类型必须自己重写。`termsQuery` 则有真实现：对每个值调 `termQuery`，用 `Occur.SHOULD` 加进 `BooleanQuery.Builder`，最后包一层 `ConstantScoreQuery`。

### `CodecService` 的名字表

`CodecService` 在构造时把四个名字填进 `codecs`：`DEFAULT_CODEC` 与 `LZ4` 都映射到 `BEST_SPEED` 模式的 `PerFieldMappingPostingFormatCodec`，`BEST_COMPRESSION_CODEC` 与 `ZLIB` 映射到 `BEST_COMPRESSION` 模式。若 `mapperService == null`，四个名字全映射为裸 `Lucene104Codec`——这是没有 mapping 可问时的退化路径。此外还注册 `LUCENE_DEFAULT_CODEC` 为 `Codec.getDefault()`，并把所有 `Codec.availableCodecs()` 与额外注册的 codec 加进去；尝试覆盖 `LUCENE_DEFAULT_CODEC` 会直接抛 `IllegalStateException`，重名注册也会抛。

| 名字 | mapperService 存在 | mapperService 为空 |
|---|---|---|
| `default` / `lz4` | `PerFieldMappingPostingFormatCodec(BEST_SPEED)` | `Lucene104Codec` |
| `best_compression` / `zlib` | `PerFieldMappingPostingFormatCodec(BEST_COMPRESSION)` | `Lucene104Codec(BEST_COMPRESSION)` |
| `lucene_default` | `Codec.getDefault()` | `Codec.getDefault()` |

### `PerFieldMappingPostingFormatCodec` 的三个分支

这个类继承 `Lucene104Codec`，类注释说它就是 OpenSearch 默认的 `PostingsFormat`，利用 `MapperService` 逐字段查格式，让用户能通过 mapping API 实时改单个字段的低层格式。它持有一个 `dvFormat = new Lucene90DocValuesFormat()`，doc values 格式不逐字段分派；持有一个 `fuzzySetFactory`，构造时只用一张单条目的 map：`IdFieldMapper.NAME` 对应一个 `FuzzySetParameters`，其假阳率来自 `getDocIdFuzzySetFalsePositiveProbability()`。另一个字段 `docIdPostingsFormat` 初始为空，第一次用到时惰性构造并缓存。

### fuzzy 装饰器的文件与版本标记

`FuzzyFilterPostingsFormat` 的类名常量 `FUZZY_FILTER_CODEC_NAME` 是 `FuzzyFilterCodec99`，文件扩展名 `FUZZY_FILTER_FILE_EXTENSION` 是 `fzd`。源码注释明确警告：如果改了实现，必须同时改写进文件头的名字与版本，否则旧段读不出来；并且有 BWC 测试验证升级后格式仍可用。它持有一个 `delegatePostingsFormat` 与一个 `fuzzySetFactory`，构造时调用 `super(FUZZY_FILTER_CODEC_NAME)`；SPI 需要的无参构造函数把两者都置空，直接用于写入会抛 `UnsupportedOperationException`。

### `FuzzySetFactory` 只有一种实现

`createFuzzySet` 从 `Map<String, FuzzySetParameters>` 里按字段取参数，取不到就抛「No fuzzy set defined for field」；开关走 `params.getSetType()`，当前只有 `BLOOM_FILTER_V1` 一个分支，构造一个 `BloomFilter(maxDocs, falsePositiveProbability, iteratorProvider)`，其余类型抛「No Implementation for set type」。`deserializeFuzzySet` 先读字符串得到 `FuzzySet.SetType`，再调用该类型注册的反序列化器。所以这里的「模糊集合」就是布隆过滤器：允许假阳性，不允许假阴性。

### `.fzd` 里装了什么

`FuzzyFilteredFieldsProducer` 打开 `.fzd`，校验文件头后读出一个字符串——delegate postings 格式的名字——再用 `PostingsFormat.forName(...)` 让真正的格式去读段。接着读 `numFilters`，循环里每项包含一个 `fieldNum` 与一个反序列化出的 `FuzzySet`，通过 `state.fieldInfos.fieldInfo(fieldNum)` 找到字段名，填进 `fuzzySetsByFieldName`。最后做两次校验：`retrieveChecksum` 之后又 `checksumEntireFile`，注释里还留着一句「Can we disable it if we foresee performance issues?」——这说明整文件校验的成本是被意识到但保留下来的。

<figure class="wiki-viz" data-viz="opensearch-inverted-postings-layout" data-kind="struct-layout" data-title="Lucene 倒排五文件与 OpenSearch 特有的 .fzd 过滤器布局"></figure>

## 怎么实现的

### 第一步：`doRewrite` 先把不可能命中的查询消灭掉

`TermQueryBuilder.doRewrite` 先把上下文转成 `QueryShardContext`。若取不到，直接返回 `MatchNoneQueryBuilder`——字段根本没映射，没必要查。若字段类型是 `ConstantFieldType`，才进入短路：按 `caseInsensitive` 调 `termQueryCaseInsensitive` 或 `termQuery`，结果是 `MatchAllDocsQuery` 就改写为 `MatchAllQueryBuilder`，是 `MatchNoDocsQuery` 就改写为带说明的 `MatchNoneQueryBuilder`，其余情况用 `assert false` 兜底。注释解释了为什么只对常量字段做：所有字段类型上这个逻辑都成立，但只有常量字段能保证不碰 I/O——rewrite 可能跑在网络线程上。

### 第二步：`doToQuery` 才真正问字段类型

走到 `doToQuery` 时，代码从 `QueryShardContext` 取 `MappedFieldType`；取不到同样抛「Rewrite first」，说明解析工作必须在 rewrite 阶段完成。随后按 `caseInsensitive` 走 `mapper.termQueryCaseInsensitive(value, context)` 或 `mapper.termQuery(value, context)`。这一段与 ES 的同名类高度同构，差别只在上下文类型叫 `QueryShardContext` 而不是 `SearchExecutionContext`——这是分支后保留的旧命名，不要当成两套语义。

### 第三步：`MappedFieldType` 把值变成 Query，但不读文件

`termQuery` 是抽象方法，具体字段类型各自实现；`termQueryCaseInsensitive` 默认抛异常，需要支持的类型必须重写。`termsQuery` 的默认实现值得单独记：它用 `SHOULD` 组合多个 `termQuery`，再包 `ConstantScoreQuery`——所以一次 terms 查询在底层仍是若干次独立的词项查找，不会合并成一个特殊数据结构。这一层完全没有 codec 的概念，它只产出 Lucene 认识的 `Query` 对象。

### 第四步：codec 名字在段里记录，实例由 `CodecService` 决定

`CodecService.codec(name)` 从不可变 map 里取名，取不到抛「failed to find codec」。真正写入时用的是 `defaultCodec()`，它返回 `DEFAULT_CODEC` 对应的实例。注意 `default` 与 `best_compression` 的差别只在 stored fields 的压缩模式，两者的 postings 分派逻辑是同一个类——这意味着「换压缩设置不会改变倒排表格式」是设计决定的，不是巧合。

### 第五步：`PerFieldMappingPostingFormatCodec` 的逐字段分派

`getPostingsFormatForField(field)` 第一步取 `mapperService.fieldType(field)`。取不到时打一条 warn「no index mapper found for field」并返回 `super.getPostingsFormatForField(field)`；取到时先 `unwrap()`，若是 `CompletionFieldMapper.CompletionFieldType`，直接返回它的静态 `postingsFormat()`；否则判断字段名等于 `IdFieldMapper.NAME` 且 `isEnableFuzzySetForDocId()` 为真，第一次进入时惰性 new 一个 `FuzzyFilterPostingsFormat(super.getPostingsFormatForField(field), fuzzySetFactory)` 缓存进 `docIdPostingsFormat`；其余情况直接返回 `super.getPostingsFormatForField(field)`。三个分支覆盖全部情况，而且除了 fuzzy 那一支，格式都由 Lucene 决定。

### 第六步：`getDocValuesFormatForField` 不分派

与 postings 不同，doc values 恒定返回构造期就 new 好的 `dvFormat`（`Lucene90DocValuesFormat`）。类注释把这一点写得很清楚：只有 postings 这类逐字段格式才允许通过 mapping API 实时变更。读这一页时别把「逐字段」推广到所有格式——这个类只覆写了 postings 与 doc values 两个 `get*ForField` 入口，向量格式它根本没碰，而 doc values 那一条又被固定成单一实例。

### 第七步：fuzzy 写入端委托，不自己编码

`FuzzyFilterPostingsFormat.fieldsConsumer` 要求 `delegatePostingsFormat` 非空（无参 SPI 实例在这里会抛异常），然后调用 delegate 的 `fieldsConsumer`，把结果包进 `FuzzyFilteredFieldsConsumer`。也就是说词项字典、文档号、位置、payload 全部由 delegate 写；fuzzy 这一层只额外产出 `.fzd`。读取端 `fieldsProducer` 直接返回 `FuzzyFilteredFieldsProducer`，在构造函数里一次性读完全部过滤器。

### 第八步：`terms(field)` 按字段决定是否包装

`FuzzyFilteredFieldsProducer.terms(field)` 先从 `fuzzySetsByFieldName` 取过滤器；取不到说明这个字段没配 fuzzy，直接返回 delegate 的 `terms(field)`；取到了而且 delegate 返回非空，就包一层 `FuzzyFilteredTerms`。这个设计让普通字段完全不付出包装开销，只有 `_id` 走包装路径。

### 第九步：`seekExact` 是整套优化的落点

`FuzzyFilteredTerms.iterator()` 返回 `FilterAppliedTermsEnum`。它的 `delegate()` 方法刻意延迟到真正需要时才取 `delegateTerms.iterator()`，注释解释原因：某些 postings 格式的 iterator 很重，会 clone `IndexInput`。真正的加速在 `seekExact(BytesRef text)`：先问 `filter.contains(text)`，结果是 `FuzzySet.Result.NO` 就直接返回 `false`，连 `delegate().seekExact(text)` 都不调；其余情况才继续。源码注释把这句话称为「the magical fail-fast speed up that is the entire point of all of this code」——用一次内存判定省掉一次磁盘 seek，前提是允许假阳性但绝不允许假阴性。注意 `seekCeil` 没有这道短路，直接委托；`intersect` 也直接委托。

### 第十步：`intersect` 与统计方法全部透传

`FuzzyFilteredTerms` 的 `intersect`、`size`、`getSumTotalTermFreq`、`getSumDocFreq`、`getDocCount`、`hasFreqs`、`hasOffsets`、`hasPositions`、`hasPayloads`、`getMin`、`getMax` 全部转发给 delegate。这不是偷懒，而是正确性要求：fuzzy 只在「精确找某个词项」这一条路径上做优化；范围扫描与统计必须看到完整词项集合，否则会漏掉本应存在的候选。这一组透传方法定义了优化的边界。

### 第十一步：为什么假阳性可以接受

布隆过滤器说「有」时可能实际没有，于是 `seekExact` 会多跑一次磁盘查询，代价是性能；说「没有」时一定没有，于是跳过磁盘查询是安全的。这正是 `FuzzySetFactory` 注释里「Supports bloom filters for now」的语义基础。反过来，如果用一个会说假阴性的结构做同样的短路，就会漏文档——这是这个机制唯一不能退让的不变量。

### 第十二步：格式名写进文件头，升级必须换名

`FUZZY_FILTER_CODEC_NAME = "FuzzyFilterCodec99"` 与 `VERSION_START = VERSION_CURRENT = 0` 一起写进 `.fzd` 文件头。类注释说如果改实现就必须改名字与版本，否则老段读不出来；仓里有 BWC 测试守着这条。它和 `CodecService` 里「default 名字不能被替换」的规则是同一类约束：名字是持久化契约的一部分，不是给人看的标签。

### 第十三步：与 ES 的分岔要记牢

ES 在同一位置有 `PerFieldFormatSupplier`：按索引创建版本在 `Lucene104` 与自维护的 `ES812`（PFOR）之间选，还给 `IdFieldMapper` 准备了 Bloom filter 与合成 ID 两条专用分支。OpenSearch 没有这套版本分档，默认交给 Lucene，自己只加 fuzzy 这一层。所以看到「ES 有 ES812PostingsFormat，OS 有没有」这类问题时，答案是本仓没有对应实现，不要凭分支关系推断它一定也存在。

<figure class="wiki-viz" data-viz="opensearch-inverted-postings-flow" data-kind="flow-chart" data-title="词项查询到落地的分支：常量短路、codec 选择、逐字段分派与 fuzzy 短路"></figure>

## 一次操作里数据怎么变

拿一个映射了 `message`（text）和 `_id` 的索引，看一次 `term` 查询和一次 `_id` 查询分别经历什么。

1. **请求进来**：`TermQueryBuilder("message", "quick")` 带着未解析的字段名。`message` 不是常量字段，`doRewrite` 只做 `fieldMapper` 查表，不短路。若字段没有映射，`doRewrite` 直接返回 `MatchNoneQueryBuilder`，后面整条链都不会走。
2. **字段语义**：`doToQuery` 取到 `MappedFieldType`，调 `termQuery("quick", context)`。具体字段类型决定是走词项索引还是 doc values 回退；`MappedFieldType` 自己只有抽象方法，不做这个决定。
3. **写入期的格式选择**：段构造时 `PerFieldMappingPostingFormatCodec` 问 `MapperService.fieldType("message")`。返回的类型不是 Completion，字段名也不是 `_id`，于是落到 `super.getPostingsFormatForField(field)`——Lucene 104 的默认倒排格式。整个过程中没有 ES 那种「索引创建版本」判断。
4. **词项落盘**：Lucene 默认格式把词项字典、文档号、位置、payload 分别写进各自的段文件。fuzzy 装饰器对 `message` 完全不存在，`.fzd` 里没有它的过滤器条目。
5. **`_id` 的分叉**：同一个索引里查 `_id` 时，`getPostingsFormatForField("_id")` 命中第二分支。若 `isEnableFuzzySetForDocId()` 为假，仍走 Lucene 默认；为真时惰性构造 `FuzzyFilterPostingsFormat`，第一次写入时额外产出 `.fzd`，里面记着 delegate 格式名与 `_id` 字段的 FuzzySet。
6. **读回**：`FuzzyFilteredFieldsProducer` 先读 `.fzd`，从字符串还原 delegate 格式名，再反序列化 FuzzySet 填进 map。`terms("_id")` 返回包装后的 `FuzzyFilteredTerms`，`iterator()` 给出 `FilterAppliedTermsEnum`。
7. **短路发生**：`seekExact("some-id")` 先问内存里的布隆过滤器。回答 NO 时直接返回 false，磁盘上的词项字典与 `.doc` 都不碰；回答 MAYBE 时才调 delegate 的 `seekExact`，可能多花一次查找，但不会漏。
8. **结果返回**：走通的词项由 `PostingsEnum` 逐个吐出文档号，查询层再去做打分与收集。客户端看到的只是一个普通查询响应，不知道背后多了一层内存判定。

整条链的关键不是某个数据结构，而是**两次「你是谁」的询问发生在两个不同阶段**：查询期问字段类型，写入期问字段身份。把这两次合并成一次会立刻出问题——查询期还没有段，写入期还没有查询值。

还有一个容易看漏的细节：第 5 步的 `docIdPostingsFormat` 只惰性构造一次，之后同一个索引里的 `_id` 查询都复用同一个包装实例。它内部捕获的 `delegatePostingsFormat` 是构造那一刻由 `super.getPostingsFormatForField("_id")` 决定的，所以压缩模式换了、或者 mapping 被实时改动，都不会让这个已缓存的包装跟着变——这正是「格式在段构造时定死」的具体表现，也是为什么排障时要看段写入时的设置，而不是看当前设置。

## 关键取舍

**把通用格式留给 Lucene。** OpenSearch 默认 codec 继承 `Lucene104Codec`，通用倒排文件直接复用。好处是升级 Lucene 时跟着底座走，不必自己维护一份 PFOR 实现；代价是失去对编码细节的控制，也不能像 ES 那样给老索引冻结旧格式。

**逐字段分派只做三分支。** Completion、`_id` fuzzy、其余。代码量小、可读性强；代价是没有版本维度，无法为特定历史版本保留旧格式，只能在 Lucene 升级的整体节奏里走。

**fuzzy 用装饰器而不是新格式。** 词项编码仍由 delegate 完成，自己只加一层内存判定与一个 `.fzd` 文件。好处是改动局部、BWC 靠文件头名字管理；代价是同一个字段的读取比其他字段多一次文件打开与一次反序列化。

**允许假阳性换磁盘 seek。** 布隆过滤器的假阳性只带来性能损失，假阴性会造成漏数据，所以 `seekExact` 的短路条件只允许 `Result.NO`。这是一条不能交换方向的不变量。

**名字作为持久化契约。** `FuzzyFilterCodec99` 写进文件头，`LUCENE_DEFAULT_CODEC` 禁止被覆盖。用名字而非配置来判定读法，让段可以自描述，但要求每一次实现变更都同步改名字。

## 边界与常见误解

- **以为 OpenSearch 也有 `ES812PostingsFormat`。** 本仓没有对应实现。默认 postings 来自 Lucene 104，OpenSearch 自己的贡献是逐字段分派与 fuzzy 装饰器；不要因为它是 ES 分支就推断格式也一并搬过来。
- **以为 fuzzy 会改写词项编码。** 不会。`FuzzyFilterPostingsFormat.fieldsConsumer` 直接委托 delegate，只额外写 `.fzd`；读的时候也用 `PostingsFormat.forName(...)` 让 delegate 读原始段文件。
- **以为布隆过滤器说「没有」也可能错。** 恰恰相反：允许假阳性、不允许假阴性，所以 `seekExact` 只在 `Result.NO` 时短路。`seekCeil` 与 `intersect` 都没有这道短路，范围扫描必须看完整词项集合。
- **以为 `default` 和 `best_compression` 用不同 postings 格式。** 两者都构造 `PerFieldMappingPostingFormatCodec`，差别只在 stored fields 的压缩模式；postings 分派逻辑完全相同。
- **以为 doc values 也逐字段分派。** `getDocValuesFormatForField` 恒定返回 `Lucene90DocValuesFormat`，不做任何 fieldType 查询。逐字段在这里只针对 postings。
- **以为 `termQueryCaseInsensitive` 对所有字段可用。** 基类默认实现直接抛 `QueryShardException`，只有明确重写的字段类型才支持。见到大小写不敏感查询成功，说明该字段类型自己实现了它。
- **以为 `terms` 查询会被优化成一次批量词项查找。** `MappedFieldType.termsQuery` 的默认实现是把每个值做成一个 `termQuery`，用 `SHOULD` 组合成 `BooleanQuery`，再包 `ConstantScoreQuery`。它仍是若干次独立查找。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/opensearch/index/query/TermQueryBuilder.java` | `TermQueryBuilder` | 词项查询入口，rewrite 阶段短路常量字段 |
| `server/src/main/java/org/opensearch/index/query/TermQueryBuilder.java` | `doToQuery` | 取 `MappedFieldType` 并转调 `termQuery` |
| `server/src/main/java/org/opensearch/index/mapper/MappedFieldType.java` | `MappedFieldType` | 抽象的 `termQuery` 契约与 `termsQuery` 默认实现 |
| `server/src/main/java/org/opensearch/index/mapper/MapperService.java` | `MapperService` | `fieldType(fullName)`，逐字段分派的信息源 |
| `server/src/main/java/org/opensearch/index/codec/CodecService.java` | `CodecService` | codec 名字到实例的映射表 |
| `server/src/main/java/org/opensearch/index/codec/PerFieldMappingPostingFormatCodec.java` | `PerFieldMappingPostingFormatCodec` | postings 三分支与 doc values 固定格式 |
| `server/src/main/java/org/opensearch/index/codec/fuzzy/FuzzyFilterPostingsFormat.java` | `FuzzyFilterPostingsFormat` | 装饰器本体、`.fzd` 文件头与 `seekExact` 短路 |
| `server/src/main/java/org/opensearch/index/codec/fuzzy/FuzzySetFactory.java` | `FuzzySetFactory` | 按字段取参数、构造与反序列化布隆过滤器 |

## 参考

- [OpenSearch 官方仓库](https://github.com/opensearch-project/OpenSearch)：`index/codec` 与 `index/query` 子树，本页所有符号的出处。
- [Lucene 官方文档：PostingsFormat](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/codecs/PostingsFormat.html)：通用倒排文件格式、词项字典与 `PostingsEnum` 的契约。
- [OpenSearch 官方文档：映射与查询](https://docs.opensearch.org/latest/mappings/)：字段类型如何决定 `termQuery` 语义。

## 与主核 / AI 的关系

这一层给 AI 工程最直接的启示是「优化要放在能证明安全的地方，并且证明要写进代码注释」。

其一，**同一个概念在两个阶段问两次**。查询期问字段类型决定语义，写入期问字段身份决定格式。把它们合成一次会让系统既拿不到查询值、又拿不到段状态；分两次问，两个阶段的决策都能独立解释。

其二，**装饰器比新格式便宜**。`FuzzyFilterPostingsFormat` 只加一层内存判定与一个旁车文件，不碰底层编码。面对「给现有能力加一条快路径」的需求，先想装饰器，而不是复制整条编码链。

其三，**短路的正确性方向不能反。** 布隆过滤器允许误报不允许漏报，于是 `seekExact` 的短路条件只能是 `Result.NO`。任何基于概率结构的加速都要先写清「哪种错误可以忍受」，否则就是把正确性问题伪装成性能优化。

其四，**名字是持久化契约。** `FuzzyFilterCodec99` 写进文件头，改动实现就必须换名；`LUCENE_DEFAULT_CODEC` 禁止覆盖。让存储自描述，比让配置自描述可靠得多——配置会变，段文件不会。

其五，**透传方法定义了优化的边界。** `intersect`、`size`、`hasPositions` 全部转发，说明模糊过滤只针对「精确查一个词项」这一条路径。给 agent 写快路径时，把「哪些操作不走快路径」显式列出来，比只写「哪些走」更能防止误用。
