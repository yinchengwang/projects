---
project: solr
feature: token-payload
title: 词元载荷 payload：随词项写入的自定义字节与评分读取
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/util/PayloadUtils.java
    symbols: [PayloadUtils, getPayloadEncoder, getPayloadDecoder, getPayloadFunction, createSpanQuery]
  - path: solr/core/src/java/org/apache/solr/search/PayloadScoreQParserPlugin.java
    symbols: [PayloadScoreQParserPlugin, NAME, DEFAULT_OPERATOR, createParser, includeSpanScore]
  - path: solr/core/src/java/org/apache/solr/search/FloatPayloadValueSource.java
    symbols: [FloatPayloadValueSource, floatVal, decoder, payloadFunction, defaultValueSource]
  - path: solr/core/src/java/org/apache/solr/schema/IndexSchema.java
    symbols: [getPayloadDecoder, decoders, computeIfAbsent]
  - path: solr/core/src/test-files/solr/collection1/conf/schema11.xml
    symbols: [delimited_payloads_float, delimited_payloads_int, delimited_payloads_string, DelimitedPayloadTokenFilterFactory, encoder]
  - path: solr/core/src/test/org/apache/solr/search/TestPayloadScoreQParserPlugin.java
    symbols: [TestPayloadScoreQParserPlugin, vals_dpf, payload_score]
  - path: solr/core/src/test/org/apache/solr/search/function/TestFunctionQuery.java
    symbols: [TestFunctionQuery, payload, vals_dpf]
  - path: solr/core/src/test-files/solr/collection1/conf/schema.xml
    symbols: [payloadDelimited, TokenOffsetPayloadTokenFilterFactory]
---

# 词元载荷 payload：随词项写入的自定义字节与评分读取

## 先讲个场景

有一批商品文档，编辑为每篇文档手工打了「权重分」，希望用户搜某个词时，权重高的文档排前面，但这个词本身在文本里只出现一次——靠词频打分区分不出来。传统做法是把权重另存成一个数值字段，查询时把它当成 boost 因子乘进排序；但这要求权重字段与词项一一对应，维护起来笨重。Lucene 提供了更贴身的办法：在分词阶段给每个词元附加一段自定义字节，这段字节随词项一起写进倒排，查询时评分函数再把它读出来。Solr 把这条链路包装成两个入口——`payload_score` 查询解析器与 `payload()` 函数——开发者只需在字段类型上挂一个 `DelimitedPayloadTokenFilterFactory`，就能用 `A|1.0 B|2.0` 这样的写法把数字权重跟着词写进去。测试里 `vals_dpf` 字段写入 `A|1.0 B|2.0 C|3.0 mult|50 mult|100`，查 `{!payload_score f=vals_dpf v=B func=min}` 得 2.0，查 `mult` 的 `min`/`max`/`average` 分别得 50/100/75。这一页讲清这段字节怎么附着、怎么编码、评分阶段怎么读出来，以及为什么它只改变得分、不改变命中集合。

<figure class="wiki-viz" data-viz="solr-payload-posting-layout" data-kind="struct-layout" data-title="payload 字节数组附着在词项后的倒排布局"></figure>

## 一句话职责

分词器经 `DelimitedPayloadTokenFilterFactory` 给词元设置 `PayloadAttribute`，`PayloadUtils.getPayloadEncoder` 从分析链反推编码器、`getPayloadDecoder` 造出解码器；查询时 `PayloadScoreQParserPlugin` 与 `FloatPayloadValueSource` 在评分阶段读出字节并转成数值参与打分，不参与匹配。

## 机制是什么

### payload 是词元上的一段字节属性

Lucene 的 `PayloadAttribute` 是每个词元可携带的属性，值是 `BytesRef`——一段字节数组。分词链里的 `DelimitedPayloadTokenFilterFactory` 识别词文本里 `|` 后的部分，把它按指定 encoder 编成字节，设为该词元的 payload。测试 schema11.xml 里 `delimited_payloads_float`、`delimited_payloads_int`、`delimited_payloads_string` 三种字段类型分别挂 `encoder="float"`、`encoder="integer"`、`encoder="identity"`，说明 payload 可以是编码后的数值，也可以是原始字符串字节。写入 `A|1.0` 时，`A` 是词项，`1.0` 按 float 编码后的字节成为它的载荷。

### 载荷随词项写进倒排

索引写入时，词元的位置属性与 payload 一并写进倒排——payload 附着在词项的每个位置上。所以倒排条目不只是「词项 → 文档 → 位置」，而是「词项 → 文档 → (位置, payload)」的组合。`FloatPayloadValueSource.floatVal` 的执行逻辑印证了这点：它 `termsEnum.seekExact(indexedBytes)` 找到词项，用 `termsEnum.postings(null, PostingsEnum.ALL)` 取倒排，再对每个位置 `docs.nextPosition()` 后 `docs.getPayload()` 读载荷。若 payload 不随词项写入，`getPayload()` 就无从谈起。

### 编码器由分析链反推，不用额外配置

Solr 没有让用户在查询时再声明 payload 的编码方式，而是从字段类型的索引分析链里反推。`PayloadUtils.getPayloadEncoder(FieldType)` 取 `fieldType.getIndexAnalyzer()`，若它是 `TokenizerChain`，就遍历 `getTokenFilterFactories()`，遇到 `DelimitedPayloadTokenFilterFactory` 就取 `getOriginalArgs().get(DelimitedPayloadTokenFilterFactory.ENCODER_ATTR)` 作为编码器名；遇到 `NumericPayloadTokenFilterFactory` 则直接认定为 `"float"`。这段代码把「写入时怎么编码」与「查询时怎么解码」绑定在同一份 schema 上，避免两处配置不一致。源码里的 TODO 也坦白：自定义编码器目前支持不了——`getPayloadDecoder` 只认 `"integer"` 与 `"float"` 两种。

### 解码器把字节还原成数值

`PayloadUtils.getPayloadDecoder(FieldType)` 调 `getPayloadEncoder` 拿到编码器名，然后造一个 `PayloadDecoder` lambda：编码 `"integer"` 时 `PayloadHelper.decodeInt(payload.bytes, payload.offset)`，编码 `"float"` 时 `PayloadHelper.decodeFloat(...)`，payload 为 null 时返回默认值 1。`identity` 编码器不产生数值解码器，`getPayloadDecoder` 返回 null——这正是查询侧要求「有 decoder」的原因。解码器是函数式接口，`computePayloadFactor(payload)` 把字节转成一个 float 因子，供评分函数聚合。

### PayloadFunction 聚合多个载荷

一个词项在文档里可能出现多次，每次都有 payload，需要用 `PayloadFunction` 把它们合成一个分数。`PayloadUtils.getPayloadFunction(String func)` 按名字返回 `MinPayloadFunction`、`MaxPayloadFunction`、`AveragePayloadFunction`、`SumPayloadFunction` 四种之一，未知名字返回 null。`FloatPayloadValueSource.floatVal` 里对每个 payload 调 `payloadFunction.currentScore(...)` 累加，最后 `payloadFunction.docScore(...)` 收尾。`payloadFunction == null` 被约定为特殊的 `"first"`——只看第一个载荷，直接返回它的值。

### scores 与匹配集合分离

`payload_score` 解析器与 `payload()` 函数都只影响分数，不影响哪些文档被命中。它们先像普通查询一样用 `SpanQuery` 或词项定位文档，然后在评分阶段读出 payload 转成因子。`payload_score` 的 `includeSpanScore` 参数决定是否把 span 查询本身的相似度分数乘进结果——默认 false，也就是完全用 payload 聚合值当分数。这套分离让 payload 成为「排序信号」而非「过滤条件」：文档要么先被基础查询命中，要么根本不进入评分。

## 数据结构长什么样

### schema11.xml 的三种 payload 字段类型

`delimited_payloads_float`、`delimited_payloads_int`、`delimited_payloads_string` 三个字段类型都以 `solr.MockTokenizerFactory` 分词，再挂 `DelimitedPayloadTokenFilterFactory`，encoder 分别是 float/integer/identity，且都声明 `positionIncrementGap="100"`。动态字段 `*_dpf`、`*_dpi`、`*_dps` 把这三种类型绑定到字段名后缀——测试里用的 `vals_dpf` 就匹配 `*_dpf`，因此是 float 编码。schema.xml 里另有 `payloadDelimited` 字段类型，索引链用 WhitespaceTokenizer + `encoder="integer"` 的 `DelimitedPayloadTokenFilterFactory`，查询链只有 tokenizer 没有 payload 过滤器——这说明编码只发生在索引侧，查询侧只需给出词项。

### 写入值的形态：词|载荷

`TestPayloadScoreQParserPlugin.createIndex` 写入 `vals_dpf = "A|1.0 B|2.0 C|3.0 mult|50 mult|100 x|22 x|37 x|19"`。每个词元由 `|` 分成两部分：`A` 是词项，`1.0` 是载荷。`mult` 出现两次，载荷 50 与 100；`x` 出现三次，载荷 22、37、19。这份具体数据是本页所有数值断言的基础——`min(mult)=50`、`max(mult)=100`、`average(mult)=75`、`min(x)=19`、`max(x)=37`、`average(x)=26`。引用时必须限定在这几个值上，不外推。

### PayloadScoreQParserPlugin 的参数

解析器常量 `NAME = "payload_score"`、`DEFAULT_OPERATOR = "phrase"`。局部参数包括：`f` 必填的字段名；`v` 或查询串本身作为待分析文本；`func` 必填的 payload 函数（min/max/average/sum，`first` 不支持）；`operator` 取 `phrase`（默认，构造 `SpanNearQuery`）或 `or`（构造 `SpanOrQuery`）；`includeSpanScore` 布尔，默认 false。`createParser` 里对 operator 做白名单校验，只接受 phrase 与 or，否则抛 `BAD_REQUEST`；`f` 与查询值为空也分别抛错。参数少而明确，把「怎么匹配」与「怎么打分」分开表达。

### payload() 函数的参数

`ValueSourceParser` 注册的 `payload` 函数签名是 `payload(field, value[, default, ['min|max|average|first']])`，默认函数 `"average"`、默认值 0.0。`defaultValueSource` 支持常量、字段、甚至另一个函数——测试里 `payload(vals_dpf,E,default_f)` 用字段 `default_f` 的值 42.0 作默认，`payload(vals_dpf,E,mul(2,default_f))` 用函数算出 84.0。与 `payload_score` 不同，这里 `first` 是合法的（对应 `payloadFunction == null`），而 sum 不在支持列表——`getPayloadFunction("sum")` 其实返回 `SumPayloadFunction`，但 `payload()` 的注释只列了 min/max/average/first。

### FloatPayloadValueSource 的字段集合

`FloatPayloadValueSource` 持有 `field`、`val`、`indexedField`、`indexedBytes`、`decoder`、`payloadFunction`、`defaultValueSource` 七个字段。`indexedBytes` 是待查词项编码后的字节，用来在 `termsEnum.seekExact` 里定位倒排；`decoder` 把载荷字节转成 float；`payloadFunction` 聚合多个载荷；`defaultValueSource` 在词项不匹配或没有载荷时提供回退值。这七个字段把「查哪个词、在哪个字段、怎么解码、怎么聚合、没命中给多少」一次说清。

### SpanQuery 的三种形态

`PayloadUtils.createSpanQuery(field, value, analyzer, operator)` 用查询分析器切开文本，为每个词元造 `SpanTermQuery`。零个词元返回 null；一个词元直接返回 `SpanTermQuery`；`operator="or"` 时用 `SpanOrQuery` 包起来；否则用 `SpanNearQuery(clauses, 0, true)`——零 slop、严格有序。`payload_score` 把这条 `SpanQuery` 交给 `PayloadScoreQuery`，后者在评分时读 payload。`SpanNearQuery` 的零 slop 与前一页短语查询的严格相邻是一致的语义。

### 测试把数值行为固化成契约

`TestPayloadScoreQParserPlugin` 用 `vals_dpf` 的六组断言钉住 `payload_score` 的四种函数：`min` 取最小、`max` 取最大、`average` 取平均、`sum` 取总和；`operator=or` 时 `A C` 用 sum 得 4.0；`includeSpanScore=true` 改变带 span 分的路径。`TestFunctionQuery` 则覆盖 `payload()` 的默认值、字段默认值、函数默认值与四种聚合。这些断言让「payload 只改分数不改匹配」有了可核对的证据——所有查询的文档集合一致，只有 `@name='score'` 不同。

## 怎么实现的

### 第一步：索引侧过滤器给词元设载荷

字段类型挂上 `DelimitedPayloadTokenFilterFactory` 并指定 encoder 后，索引分析链在处理文本时把 `词|载荷` 拆开：词项留在 `CharTermAttribute`，载荷部分按 encoder 编成字节写进 `PayloadAttribute`。这一步发生在分词之后、写索引之前，属于分析链的一段 TokenFilter。schema11.xml 的 `delimited_payloads_float` 用 `encoder="float"`，所以 `A|1.0` 的载荷是 float 1.0 的编码字节；`delimited_payloads_int` 用 integer，`delimited_payloads_string` 用 identity，保留原始字节。

### 第二步：写入时载荷随位置进倒排

`DocumentBuilder` 用字段类型的索引分析器处理文本，产出的词元带着位置与 payload，索引写入器把载荷附着在词项的位置上。字段的 `positionIncrementGap="100"` 保证多值之间位置隔开，载荷也跟着各自的位置走。schema.xml 的 `payloadDelimited` 查询链没有 payload 过滤器，印证了「只有索引侧需要编码」——查询侧给出词项即可，不需要再把 `|1.0` 写进查询串。

### 第三步：查询侧从分析链反推编码器

`PayloadScoreQParserPlugin.parse` 或 `payload()` 函数要解码载荷时，先调 `schema.getPayloadDecoder(field)`。`IndexSchema.getPayloadDecoder` 用 `decoders.computeIfAbsent(ft, f -> PayloadUtils.getPayloadDecoder(ft))` 按 `FieldType` 缓存解码器，避免每次查询都重建。`PayloadUtils.getPayloadDecoder` 调 `getPayloadEncoder` 从索引分析链里找 `DelimitedPayloadTokenFilterFactory` 的 `ENCODER_ATTR`（或 `NumericPayloadTokenFilterFactory` 认定为 float），据此选 decodeInt 或 decodeFloat。这条反推路径让 schema 成为单一事实源。

### 第四步：payload_score 解析局部参数

`PayloadScoreQParserPlugin.createParser` 返回一个匿名 `QParser`，`parse()` 里读 `f`、`v`、`func`、`operator`、`includeSpanScore`。`f` 为空抛「'f' not specified」，`v` 为空抛「query string missing」，operator 不在 phrase/or 白名单里抛「Supported operators are : or , phrase」。随后 `req.getSchema().getFieldType(field)` 取字段类型，`ft.getQueryAnalyzer()` 取查询分析器。参数校验都在构造查询之前完成，错误当场暴露。

### 第五步：用查询分析器造 SpanQuery

`PayloadUtils.createSpanQuery(field, value, analyzer, operator)` 用查询分析器切词，逐个造 `SpanTermQuery`。零词元返回 null 会让解析器抛「SpanQuery is null」；一词元直接返回 `SpanTermQuery`；多词元按 operator 走 `SpanOrQuery` 或零 slop 的 `SpanNearQuery`。这条路径决定了「哪些文档先被命中」——比如 `{!payload_score f=vals_dpf func=min}B C` 用短语语义要求 B、C 相邻，而 `operator=or` 时 `A C` 只要任一出现即可。这些是匹配集合的语义，与 payload 分数无关。

### 第六步：取解码器并构造 PayloadScoreQuery

`parse()` 里 `PayloadUtils.getPayloadFunction(func)` 拿聚合函数，拿不到就抛 `SyntaxError("Unknown payload function: ...")`；`req.getSchema().getPayloadDecoder(field)` 拿解码器；最后 `new PayloadScoreQuery(query, payloadFunction, payloadDecoder, includeSpanScore)` 把三者包起来。`includeSpanScore` 决定是否把 span 查询的相似度分数乘进结果——默认 false 意味着分数完全来自 payload 聚合。这一行把所有部件接成一条评分链。

### 第七步：payload() 函数走 ValueSource 路径

`ValueSourceParser` 注册的 `payload` 解析器先 `parseTerm(fp)` 拿到 `TInfo`（字段、词项、字节），再读可选的默认值源与函数名。`func` 默认 `"average"`，`getPayloadFunction(func)` 拿函数；若为 null 且 func 不是 `"first"`，抛「Invalid payload function」。随后 `schema.getPayloadDecoder(tinfo.field)`，拿不到就抛「No payload decoder found for field」。最后构造 `FloatPayloadValueSource(field, val, indexedField, indexedBytes, decoder, payloadFunction, defaultValueSource)`。这条路径把 payload 变成一个可参与函数查询的数值源。

### 第八步：评分时在倒排里逐位置读载荷

`FloatPayloadValueSource.getValues` 为每个段构造一个 `FloatDocValues`。`floatVal(doc)` 里：先处理乱序访问（doc 小于上次请求就 reset，等于就返回缓存分）；`docs.advance(doc)` 定位文档；不匹配则用 `defaultValues.floatVal(doc)`；匹配则遍历 `docs.freq()` 次，每次 `docs.nextPosition()`、`docs.getPayload()`，payload 非空就 `decoder.computePayloadFactor(payload)` 转成 float，再 `payloadFunction.currentScore(...)` 聚合。`payloadFunction == null`（first）时直接返回第一个载荷值，不再遍历。最后 `payloadFunction.docScore(...)` 收尾，没有载荷则用默认值。这段逐位置读取是「评分阶段才解析载荷」的实现含义。

### 第九步：为什么不改变匹配集合

整条链路里，`SpanQuery` 或 `TermsEnum.seekExact` 决定哪些文档与位置被访问；`decoder`、`payloadFunction`、`FloatPayloadValueSource` 只在已命中的位置计算分数。`getPayload()` 返回 null 时最多影响分数回退，不会把文档从结果里剔除。`payload_score` 的 `includeSpanScore=false` 进一步说明分数与匹配彻底解耦。测试里所有 payload 查询的 `numFound` 与命中 id 一致、只有 score 不同，正是这条分离的证据。

### 第十步：边界与支持的编码器

源码有两处明确限制：`PayloadUtils.getPayloadEncoder` 的 TODO 说「support custom payload encoding fields too somehow - maybe someone has a custom component that encodes payloads as floats」——自定义编码器不支持；`getPayloadDecoder` 的 TODO 说「support pluggable payload decoders?」——解码器不可插拔。`identity` 编码器不产生数值解码器，`payload()` 会抛「No payload decoder found」。写页时只能基于 float 与 integer 两种编码器陈述事实，不外推自定义能力。

<figure class="wiki-viz" data-viz="solr-payload-score-read-flow" data-kind="flow-chart" data-title="评分阶段读取并解码 payload 的路径"></figure>

## 一次操作里数据怎么变

跟踪一次写入与一次 `payload_score` 查询。

| 阶段 | 数据形态 | 发生了什么 |
|---|---|---|
| 写入值 | `vals_dpf = "A|1.0 B|2.0 C|3.0 mult|50 mult|100"` | 词与载荷用 `|` 分隔 |
| 索引分析 | `A`(payload=float 1.0)、`mult`(50)、`mult`(100) | DelimitedPayloadTokenFilterFactory 按 encoder=float 编码载荷 |
| 写倒排 | `mult → [(doc1, [(pos4,50),(pos5,100)])]` | 载荷附着在词项位置上 |
| 查询解析 | `{!payload_score f=vals_dpf func=average}B C` | `f`/`func` 读入，operator 默认 phrase |
| 反推解码器 | encoder=float → `PayloadHelper.decodeFloat` | `getPayloadEncoder` 从索引分析链读出 encoder |
| 造 SpanQuery | `SpanNearQuery([B,C], 0, true)` | 查询分析器切词，零 slop 严格有序 |
| 评分 | `getPayload()` → 2.0、3.0 → average = 2.5 | 逐位置读载荷、解码、聚合 |
| 返回结果 | 命中 id=1，score=2.5 | 匹配集合由 SpanQuery 定，分数由 payload 定 |

八个观察点。**第一，编码只在索引侧**：`|` 后的数字在写入时被编成字节，查询串里不再带载荷。**第二，载荷按位置存**：`mult` 两次出现各自带 50 与 100，倒排位置列表里一一对应。**第三，解码器从 schema 反推**：查询不重新声明 encoder，`getPayloadEncoder` 读索引分析链里的工厂参数。**第四，解码器按字段类型缓存**：`decoders.computeIfAbsent` 让同一字段类型的查询共享解码器。**第五，匹配与打分分离**：`SpanQuery` 定命中集合，`getPayload()` 只改分数。**第六，函数决定聚合方式**：min/max/average/sum 对同一组载荷给出不同结果，`first` 只看第一个。**第七，默认值兜底**：词项不匹配或无载荷时用 `defaultValueSource`，测试里可以是常量、字段或函数。**第八，includeSpanScore 决定要不要乘相似度分**：默认 false 时分数完全来自 payload。

把这条链和前面几页串起来：f15 的 TokenizerChain 提供过滤器挂载点，`DelimitedPayloadTokenFilterFactory` 就是挂在索引链上的一段；f24 的位置信息是 payload 附着的位置基础——没有位置，载荷也无处附着。分析请求（f23）能看到 `payload` 属性，但 `convertTokensToNamedLists` 反射时并不单独输出载荷，载荷的可见性主要靠查询侧的分数。

再看一组对照：同一段 `vals_dpf` 文本用 `payload()` 函数查询时，走的是完全不同的入口。`{!func}payload(vals_dpf,A)` 得 1.0、`payload(vals_dpf,B)` 得 2.0——这里没有 SpanQuery，也没有 `includeSpanScore`，`ValueSourceParser` 直接把词项 `A`/`B` 编码成 `indexedBytes`，交给 `FloatPayloadValueSource`。后者在 `floatVal` 里 `termsEnum.seekExact(indexedBytes)` 定位词项，逐位置读载荷。两条入口共享同一套解码器与聚合函数，却服务于不同查询语法：`payload_score` 是查询解析器，返回命中文档并按载荷打分；`payload()` 是值源函数，可以嵌进 `fl` 或函数查询里当数值用。这个对照说明「读载荷」这个动作被 Solr 抽成了可复用能力——`PayloadUtils` 提供解码与聚合、`FloatPayloadValueSource` 提供逐位置读取，两个入口各自组装。

默认值路径也值得单独看。`payload(vals_dpf,D,37.0)` 查一个不存在的词 `D`，词项定位失败，走 `defaultValues.floatVal(doc)` 返回 37.0；`payload(vals_dpf,E,default_f)` 把字段 `default_f` 的值 42.0 当默认；`payload(vals_dpf,E,mul(2,default_f))` 更把默认值交给另一个函数算出 84.0。默认值是个 `ValueSource` 而不是常量——这让「查不到时给多少」可以随文档变化，也解释了为什么 `FloatPayloadValueSource` 要把 `defaultValueSource` 存成字段而不是一个 float。这一设计把回退策略从「静态数字」提升成「可计算的表达式」，是函数查询体系里很自然的一步。

## 关键取舍

**源码事实**：`getPayloadEncoder` 从 `TokenizerChain` 的过滤器里反推 encoder；`getPayloadDecoder` 只认 integer/float；`PayloadScoreQParserPlugin` 造 `SpanQuery` 再包 `PayloadScoreQuery`；`FloatPayloadValueSource.floatVal` 逐位置 `getPayload()`、`computePayloadFactor`、`payloadFunction.currentScore`；`payloadFunction == null` 表示 first。

**架构推论**：把载荷放在词项位置而不是独立字段，换来的是「评分信号与词项同生共死」——词出现几次就有几个载荷，不需要额外的连接键。代价是载荷必须与索引一起重建：改了权重要重写文档，不能像外部字段那样单独更新。这是「数据局部性换更新灵活性」的取舍。

**取舍点**：从分析链反推编码器 vs 查询时显式声明。反推让 schema 成为单一事实源、调用方少配一个参数，代价是自定义编码器无法支持——源码两处 TODO 都承认这点。显式声明更灵活，但两处配置一旦不一致，解码出的数值就是错的。Solr 选了「少配置、少出错」的一侧。

**取舍点**：`includeSpanScore` 默认 false。完全用 payload 聚合值当分数，语义清晰、可预测；打开后把相似度分乘进来，能兼顾文本相关性，但分数变成两个量纲的乘积，解释性下降。默认关闭是「先保证可解释」的选择。

**取舍点**：`first` 用 `payloadFunction == null` 表示。这是一个隐晦的哨兵值——同一个字段既表示「没有聚合函数」又表示「取第一个」。代码注释明确写了这层约定，但阅读者需要知道 null 在这里不是缺陷而是语义。agent 设计 API 时，用 null 当哨兵要格外小心，最好像这里一样就地注释清楚。

**架构推论**：`decoders.computeIfAbsent` 按 `FieldType` 缓存解码器，把「反推编码器」的成本从每次查询摊薄到每个字段类型一次。agent 处理「从配置推导运行时组件」这类场景时，也应缓存推导结果——配置很少变，推导却可能每次都遍历分析链，缓存是低成本的提速。

## 边界与常见误解

- **以为 payload 是查询时传入的**：其实它在索引阶段由 `DelimitedPayloadTokenFilterFactory` 编码并随词项写入倒排；查询串里只给词项，不再带 `|数字`。
- **以为 payload 会影响哪些文档命中**：其实匹配集合由 `SpanQuery` 或 `TermsEnum.seekExact` 决定，payload 只在评分阶段用 `getPayload()` 读出，`getPayload()` 返回 null 最多让分数走默认值，不会剔除文档。
- **以为自定义编码器能用**：其实 `getPayloadEncoder` 只识别 `DelimitedPayloadTokenFilterFactory` 的 encoder 参数与 `NumericPayloadTokenFilterFactory`，自定义编码器仍是被标注的 TODO，不支持。
- **以为 identity 编码器也能算分**：其实 `getPayloadDecoder` 只认 integer/float，identity 返回的 decoder 为 null，`payload()` 会抛「No payload decoder found for field: ...」。
- **以为 `payload_score` 支持 `first`**：其实 `parse()` 的注释明确说该解析器不支持 func=first，`first` 是 `payload()` 值源专用的；传 first 会抛「Unknown payload function」。
- **以为 `includeSpanScore` 默认会把文本分算进去**：其实默认是 false，分数完全来自 payload 聚合；只有显式设 true 才乘 span 相似度分。
- **以为 `payload()` 的默认值只能是常量**：其实 `defaultValueSource` 可以是字段或另一个函数，测试里 `payload(vals_dpf,E,mul(2,default_f))` 用函数算出 84.0 作默认。
- **以为每次查询都重新解析编码器**：其实 `IndexSchema.getPayloadDecoder` 用 `decoders.computeIfAbsent` 按 `FieldType` 缓存解码器，同一类型只推导一次。
- **以为 `operator=or` 还要求词序相邻**：其实 `SpanOrQuery` 只要求任一词元出现；只有默认 `phrase` 才用零 slop 的 `SpanNearQuery` 要求严格有序相邻。

<figure class="wiki-viz" data-viz="solr-payload-encode-decode-map" data-kind="flow-chart" data-title="编码器参数到解码器的反推与缓存路径"></figure>

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/util/PayloadUtils.java` | `getPayloadEncoder` / `getPayloadDecoder` / `getPayloadFunction` / `createSpanQuery` | 反推编码器、造解码器与聚合函数、构造 SpanQuery |
| `solr/core/src/java/org/apache/solr/search/PayloadScoreQParserPlugin.java` | `NAME` / `DEFAULT_OPERATOR` / `createParser` / `includeSpanScore` | payload_score 解析与 PayloadScoreQuery 构造 |
| `solr/core/src/java/org/apache/solr/search/FloatPayloadValueSource.java` | `floatVal` / `decoder` / `payloadFunction` / `defaultValueSource` | 评分时逐位置读载荷、解码、聚合 |
| `solr/core/src/java/org/apache/solr/schema/IndexSchema.java` | `getPayloadDecoder` / `decoders` / `computeIfAbsent` | 按字段类型缓存解码器 |
| `solr/core/src/test-files/solr/collection1/conf/schema11.xml` | `delimited_payloads_float` / `DelimitedPayloadTokenFilterFactory` / `encoder` | 三种 payload 字段类型与编码器声明 |
| `solr/core/src/test/org/apache/solr/search/TestPayloadScoreQParserPlugin.java` | `TestPayloadScoreQParserPlugin` / `vals_dpf` / `payload_score` | 固化四种聚合函数的分数断言 |
| `solr/core/src/test/org/apache/solr/search/function/TestFunctionQuery.java` | `TestFunctionQuery` / `payload` / `vals_dpf` | 固化 payload() 默认值与聚合行为 |
| `solr/core/src/test-files/solr/collection1/conf/schema.xml` | `payloadDelimited` / `TokenOffsetPayloadTokenFilterFactory` | 索引侧编码、查询侧不编码的字段样本 |

## 参考

- [Apache Solr 源码仓库](https://github.com/apache/solr)
- [Solr 参考指南：分析器、分词器与过滤器](https://solr.apache.org/guide/solr/latest/indexing-guide/analyzers.html)
- [Lucene Payload 与 PayloadScoreQuery 文档](https://lucene.apache.org/core/9_0_0/queries/org/apache/lucene/queries/payloads/PayloadScoreQuery.html)
- [Lucene DelimitedPayloadTokenFilterFactory 文档](https://lucene.apache.org/core/9_0_0/analysis-common/org/apache/lucene/analysis/payloads/DelimitedPayloadTokenFilterFactory.html)

## 与主核 / AI 的关系

对照主核 `engine/db/`：主核的存储层没有「词元级附加字节」的概念，排序信号一般放在独立列里；Solr 把 payload 绑在词项位置上，让评分信号与词项共存于倒排，省掉连接键，代价是更新要重写索引。

**其一，把元数据放在最贴近它的地方。** payload 跟着词项位置走，读分数时不需要跨结构连接。agent 设计记忆或检索系统时，也应问「这段附加信息与哪个原子单元最紧密」——放在那个单元上，比放在旁边的一张表里更容易保持一致性。

**其二，配置推导要缓存。** `getPayloadEncoder` 每次都要遍历分析链，`IndexSchema` 用 `computeIfAbsent` 按字段类型缓存结果。agent 从配置推导运行时对象时，若配置稳定而推导有成本，缓存是几乎无副作用的优化。

**其三，匹配与打分解耦让语义清晰。** `payload_score` 用 SpanQuery 定集合、payload 定分数，`includeSpanScore` 默认 false 让两件事彻底分开。agent 设计排序逻辑时，把「选哪些」和「排多高」拆成两个正交阶段，比把它们揉在一个分数公式里更容易解释和调试。

**其四，哨兵值要就地注释。** `payloadFunction == null` 表示 first，这个约定不在类型里而在注释里。agent 写接口时若用 null 传达特殊语义，必须在调用点写清含义，否则后来者会把它当成遗漏的默认值处理。
