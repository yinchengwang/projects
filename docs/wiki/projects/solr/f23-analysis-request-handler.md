---
project: solr
feature: analysis-request-handler
title: 分析请求处理器：把分析链拆成可观测的阶段
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/handler/FieldAnalysisRequestHandler.java
    symbols: [FieldAnalysisRequestHandler, resolveAnalysisRequest, doAnalysis, handleAnalysisRequest, analyzeValues, getDescription, getPermissionName]
  - path: solr/core/src/java/org/apache/solr/handler/AnalysisRequestHandlerBase.java
    symbols: [AnalysisRequestHandlerBase, handleRequestBody, analyzeValue, analyzeTokenStream, convertTokensToNamedLists, ATTRIBUTE_MAPPING, AnalysisContext, TokenTrackingAttributeImpl, ListBasedTokenStream]
  - path: solr/solrj/src/java/org/apache/solr/client/solrj/request/FieldAnalysisRequest.java
    symbols: [FieldAnalysisRequest, setFieldNames, setFieldTypes, setQuery, setFieldValue, setShowMatch, addFieldName, getFieldNames, getFieldTypes]
  - path: solr/core/src/test/org/apache/solr/handler/FieldAnalysisRequestHandlerTest.java
    symbols: [FieldAnalysisRequestHandlerTest, testResolveAnalysisRequest, testHandleAnalysisRequest, testCharFilterAnalysis, testPositionHistoryWithWDGF, TokenInfo]
  - path: solr/core/src/test-files/solr/collection1/conf/schema11.xml
    symbols: [delimited_payloads_float, delimited_payloads_int, MockTokenizerFactory, encoder]
---

# 分析请求处理器：把分析链拆成可观测的阶段

## 先讲个场景

线上有一条查询突然查不到 `fox`，运维怀疑是字段类型里挂了 StopFilter 或 PorterStemFilter，但配置里同时有字符过滤、分词、小写、停用词、词干还原五层，光看 schema 的 XML 声明根本判断不出是哪一层把词吃掉了。于是他打开 Solr Admin 的 Analysis 页面，填一个字段名 `text`，在「Field Value」里粘贴原文 `the quick red fox jumped over the lazy brown dogs`，在「Query Value」里填 `fox brown`，再勾上高亮匹配——页面立刻把每一层的输出分层列出来：StandardTokenizer 出十个词，LowerCaseFilter 还是十个，StopFilter 只剩八个，PorterStemFilter 把 `jumped` 变成 `jump`、`lazy` 变成 `lazi`、`dogs` 变成 `dog`，而 `fox` 在每一层都被打上匹配标记。这一串结果不是日志拼出来的，而是分析请求处理器当场把线上同一条分析链跑了一遍，并把每个阶段的词元快照原样返回。它解决的是「配置看不出效果、查询异常无法定位」的问题：给出字段名和一段文本，就能复现索引侧和查询侧的完整分析过程。这一页讲清这个接口从参数解析到分阶段响应怎么走，以及响应里那些 `text`、`raw_bytes`、`position`、`positionHistory` 字段到底意味着什么。

<figure class="wiki-viz" data-viz="solr-analysis-request-seq" data-kind="sequence-diagram" data-title="分析请求从传入文本到返回分阶段词元的调用链"></figure>

## 一句话职责

`FieldAnalysisRequestHandler` 把「字段名或字段类型 + 待分析文本」解析成 `FieldAnalysisRequest`，交给 `AnalysisRequestHandlerBase.analyzeValue` 逐阶段跑分析链，再把每个 TokenStream 产出的词元连同位置、偏移、类型属性打包成 `NamedList` 返回，供开发者排查配置效果。

## 机制是什么

### 请求入口是一个普通的 RequestHandler

`FieldAnalysisRequestHandler` 继承 `AnalysisRequestHandlerBase`，后者继承 `RequestHandlerBase`。入口方法 `handleRequestBody` 只有一行实质逻辑：把 `doAnalysis(req)` 的结果以 key `analysis` 挂到 `SolrQueryResponse` 上。也就是说分析请求走的是和查询、更新同一套请求处理框架，只是它不访问索引数据，纯粹调用字段类型上的分析器。它的权限由 `getPermissionName` 声明为 `Name.READ_PERM`——只读分析，不改索引，所以归到读权限一类。这一点解释了为什么它能在任何核心上安全地反复调用：没有副作用，也不需要写锁。

### 请求对象是一个参数容器

`FieldAnalysisRequest` 位于 solrj 模块，是纯数据载体。它通过 `setFieldNames`、`setFieldTypes` 记录要分析哪些字段和类型，通过 `setFieldValue` 记录索引侧文本、`setQuery` 记录查询侧文本，通过 `setShowMatch` 控制是否给命中的词元打标。`setFieldNames` 和 `setFieldTypes` 接受列表，所以一次请求能同时看多个字段或多个类型——`testResolveAnalysisRequest` 就传了 `text,nametext` 两个字段名和 `whitetok,keywordtok` 两个字段类型，断言解析后各自得到两个条目。把参数收敛到一个对象，是让后面的分析逻辑不必再碰 `SolrParams` 的关键。

### 字段类型决定用哪套分析器

`resolveAnalysisRequest` 只负责读参数，真正选分析器的是 `handleAnalysisRequest`：它遍历请求里的 field type 名，用 `schema.getFieldTypes().get(name)` 取出 `FieldType`；遍历 field name 时则用 `schema.getFieldType(fieldName)`。两条路径最后都汇到 `analyzeValues(request, fieldType, fieldName)`。这个方法从 `FieldType` 上分别取 `getIndexAnalyzer()` 和 `getQueryAnalyzer()`——正是前面「索引与查询双分析路径」那页讲的两套分析器。存在索引侧文本就走索引分析器并把结果放进 `index` 分组，存在查询文本就走查询分析器放进 `query` 分组。所以一次请求能同时看到「写进去时被切成什么」和「查进来时被切成什么」，这正是排查两侧不对称的直接手段。

### 结果按阶段分层，而不是只给最终词元

`analyzeValue` 对 `TokenizerChain` 有一条特殊路径：它先取出 `getCharFilterFactories()`、`getTokenizerFactory()`、`getTokenFilterFactories()` 三段，把每个字符过滤器的输出、分词器的输出、每个 token filter 的输出分别以各自类名作 key 挂进同一个 `NamedList`。于是响应不是「最终十个词」，而是「字符过滤后文本 → 分词后词元 → 小写后词元 → 停用词后词元 → 词干后词元」的阶段快照序列。`testHandleAnalysisRequest` 正是按 `org.apache.lucene.analysis.standard.StandardTokenizer`、`LowerCaseFilter`、`StopFilter`、`PorterStemFilter` 四个 key 逐层断言的。这种分阶段输出让「哪一层吃掉了词」变成肉眼可见的事实，而不是靠猜。

## 数据结构长什么样

### FieldAnalysisRequest 的字段集合

`FieldAnalysisRequest` 持有 `fieldNames`、`fieldTypes`、`fieldValue`、`query`、`showMatch` 五个维度。字段名和字段类型是 `List<String>`，可以逗号分隔传入；`fieldValue` 与 `query` 是二选一或同时存在的两段文本；`showMatch` 是布尔开关。测试 `testResolveAnalysisRequest` 覆盖了这些组合：同时给 fieldname 和 fieldtype、用 `analysis.query` 覆盖 `q`、把 `showMatch` 从 false 改成 true、移除全部文本参数后断言解析抛 `SolrException`。这份对象就是一次分析请求的全部输入，后面不再读请求参数。

### 响应的两级分组

`handleAnalysisRequest` 返回的结构有两个顶层 key：`field_types` 和 `field_names`。前者按字段类型名索引，后者按字段名索引，各自的值又是一层 `NamedList`。每个字段或类型的结果里再有 `index` 和 `query` 两组。`testHandleAnalysisRequest` 的断言路径形如 `result.get("field_types").get("text").get("index")`，再往下以过滤器类名取词元列表。三层嵌套（维度 → 阶段 → 词元）让一份响应能同时承载多个字段、两侧分析和多个阶段，代价是调用方要按路径逐层取值。

### 单个词元的命名列表

`convertTokensToNamedLists` 为每个 token 造一个 `SimpleOrderedMap`，逐项填入：`text` 是经 `fieldType.indexedToReadable` 转换后的可读词形；`raw_text` 只在原始 `CharTermAttribute` 与可读文本不同时出现；`raw_bytes` 是 `BytesRef.toString()`；`match` 为 true 表示该词元落在查询词元集合里。`TokenInfo` 测试辅助类把这些信息固化成「词形、原始词形、类型、起止偏移、位置、位置历史、payload、是否匹配」的八元组，`testHandleAnalysisRequest` 里 `new TokenInfo("fox", null, "<ALPHANUM>", 14, 17, 4, new int[]{4}, null, true)` 就是一条完整记录。

### 属性映射表 ATTRIBUTE_MAPPING

Lucene 的属性以「类名#键名」反射出来，可读性差。`AnalysisRequestHandlerBase` 用静态 `ATTRIBUTE_MAPPING` 把几个标准属性映射成 Solr 1.4 沿用至今的短名：`OffsetAttribute#startOffset` → `start`、`endOffset` → `end`、`TypeAttribute#type` → `type`、`TokenTrackingAttribute#position` → `position`、`positionHistory` → `positionHistory`。反射时 `TermToBytesRefAttribute`、`CharTermAttribute`、`PositionIncrementAttribute` 三类被跳过——它们已经分别由 `raw_bytes`、`text/raw_text`、`position` 表达了。映射表是响应字段名的稳定契约，前端 Analysis 页面就是按这些短名渲染的。

### TokenTrackingAttributeImpl 的位置历史

`analyzeTokenStream` 每读一个词元就把位置增量累加进 `position`，调用 `trackerAtt.setActPosition(position)`，再 `cloneAttributes()` 存下快照。`TokenTrackingAttributeImpl` 在 `freezeStage` 时把当前 `getPositions()` 存成 `basePositions` 并把 `position` 归零；`getPositions()` 则把 base 数组末尾追加上当前位置。于是每过一层过滤器，`positionHistory` 数组就多一格：`testHandleAnalysisRequest` 里 `fox` 的历史从 StandardTokenizer 的 `{4}` 变成 LowerCaseFilter 的 `{4,4}`、StopFilter 的 `{4,4,4}`、PorterStemFilter 的 `{4,4,4,4}`。这个数组记录了词元穿过每一阶段的轨迹，是同义词、词组过滤器造成位置跳变时最直接的诊断依据。

### ListBasedTokenStream 让过滤器可逐层重放

分析链的每个 token filter 本来只能作用在流上，跑完就没了。为了让每一层的输出都能被记录，`AnalysisRequestHandlerBase` 定义了 `ListBasedTokenStream`：它持有一个 `List<AttributeSource>`，用迭代器逐个 `copyTo` 回放。上一层存下的词元快照先 freezeStage，再包成 `ListBasedTokenStream` 喂给下一个 `TokenFilterFactory.create`，新流跑出的结果再存成新列表。这样层层推进，每一层的输入都是上一层的输出快照，既不会丢失中间状态，也不会重复跑前面的过滤器。

### 字符过滤阶段的文本快照

字符过滤器不产出词元，而是改写 Reader。`analyzeValue` 对每个 `CharFilterFactory` 逐个 `create(reader)` 并调 `writeCharStream` 把改写后的字符流读成字符串，以过滤器类名作 key 挂进结果。`testCharFilterAnalysis` 断言 `charfilthtmlmap` 类型下 HTMLStripCharFilter 的输出是 `\n\nwhátëvêr\n\n`，MappingCharFilter 的输出是 `\n\nwhatever\n\n`，最终 `whatever` 的偏移为 12 到 20——偏移已经按改写后的字符流重新计算，不再对应原始 HTML 的下标。

## 怎么实现的

### 第一步：handleRequestBody 挂结果

`AnalysisRequestHandlerBase.handleRequestBody` 接收 `SolrQueryRequest` 与 `SolrQueryResponse`，调用抽象的 `doAnalysis(req)`，把返回值以 `analysis` 为 key 写进响应。基类不关心分析怎么发生，只负责统一包装。子类 `FieldAnalysisRequestHandler.doAnalysis` 做三件事：`resolveAnalysisRequest(req)` 解析参数、`req.getSchema()` 拿 schema、`handleAnalysisRequest(analysisRequest, indexSchema)` 产出结果。三层职责分得很干净：包装、解析、执行。

### 第二步：解析字段名与字段类型

`resolveAnalysisRequest` 从 `req.getParams()` 取 `SolrParams`。若 `AnalysisParams.FIELD_TYPE` 非空，按逗号切分后 `setFieldTypes`，并把 `useDefaultSearchField` 置 false；`AnalysisParams.FIELD_NAME` 同理走 `setFieldNames`。两个参数都没给时进入默认字段分支：有 `CommonParams.DF` 就 `addFieldName`，否则抛 `BAD_REQUEST`，消息要求三选一。这段逻辑保证分析对象里至少有一个字段维度可选——否则不知道该用哪套分析器。

### 第三步：解析文本与匹配开关

查询文本取 `solrParams.get(AnalysisParams.QUERY, solrParams.get(CommonParams.Q))`——`analysis.query` 优先于 `q`，测试里补加 `analysis.query` 后断言它覆盖了先前的 `q`。索引文本取 `AnalysisParams.FIELD_VALUE`。两者都为 null 时抛 `BAD_REQUEST`，要求三个文本参数至少给一个。若请求带 `ContentStream`，只取第一个流的内容覆盖 `value`。最后 `setShowMatch(solrParams.getBool(AnalysisParams.SHOW_MATCH, false))`，默认不打匹配标记。

### 第四步：按类型与字段名分派

`handleAnalysisRequest` 造两个空 `NamedList`。fieldTypes 分支用 `schema.getFieldTypes().get(fieldTypeName)` 查 `FieldType`，fieldNames 分支用 `schema.getFieldType(fieldName)` 查——前者按类型注册表查，后者按字段名查类型。每条都调 `analyzeValues(request, fieldType, fieldName)` 并把结果以传入的名字作 key 挂进对应分组。最后依次 `add("field_types", ...)` 和 `add("field_names", ...)`。字段名分支传的是真实字段名，索引分析器可用它区分字段；类型分支传 null。

### 第五步：准备查询词元集合

`analyzeValues` 先算 `termsToMatch`：只有当查询文本非空且 `showMatch` 为真时才调 `getQueryTokenSet(queryValue, getQueryAnalyzer(fieldType))`，否则用 `EMPTY_BYTES_SET`。`getQueryTokenSet` 用查询分析器跑一遍文本，把每个词元的 `TermToBytesRefAttribute.getBytesRef()` 做 `deepCopyOf` 收集进 `HashSet`。深拷贝是必须的——`BytesRef` 的缓冲区会被下一个词元复用，不拷贝就会全部指向同一片内存。这个集合只用于给索引侧词元打 `match` 标记，不参与分析本身。

### 第六步：分别构造索引与查询上下文

有 `fieldValue` 时构造 `AnalysisContext(fieldName, fieldType, getIndexAnalyzer(fieldType), termsToMatch)`，跑出结果挂到 `index`；有 `query` 时用 `getQueryAnalyzer(fieldType)` 构造上下文，结果挂到 `query`。`AnalysisContext` 只是把字段名、字段类型、分析器、匹配集合打成一个包，供 `analyzeValue` 使用。两侧各自独立跑，互不覆盖。这正是排查「查得到但高亮不出」或「写入词形与查询词形对不上」的入口：一次请求同时给出两列结果。

### 第七步：非 TokenizerChain 的退路径

`analyzeValue` 先判断分析器是不是 `TokenizerChain`。不是的话（例如 `DefaultAnalyzer` 或自定义 Analyzer），直接 `analyzer.tokenStream(fieldName, value)`，跑 `analyzeTokenStream`，再用 `convertTokensToNamedLists` 按 tokenStream 类名挂一层结果。测试 `testPointField` 分析 `pint` 类型的 "5"，结果挂在 `org.apache.solr.schema.FieldType$DefaultAnalyzer$1` 下，断言 `text` 是 "5"。这条退路径保证任何字段类型都能被分析接口覆盖，不限于配置出来的三段式链。

### 第八步：TokenizerChain 的字符过滤阶段

确认是 `TokenizerChain` 后，先取 `getCharFilterFactories()`。若数组非空，从原始 value 起对每个工厂 `create(new StringReader(source))`，再 `writeCharStream` 读成字符串挂进 `NamedList`，并把字符串作为下一个过滤器的输入。`writeCharStream` 用 1024 字符缓冲循环读取，以过滤器类名作 key。`testCharFilterAnalysis` 里这一步产出两个字符串快照，让读者看到 HTML 标签被剥掉、重音字符被映射成 ASCII 的先后顺序。

### 第九步：分词阶段

取 `getTokenizerFactory().create()` 得到 `TokenStream`，强转为 `Tokenizer` 后 `setReader(tokenizerChain.initReader(null, new StringReader(value)))`。注意这里用的是原始 value 而不是字符过滤后的字符串——因为 `TokenizerChain.initReader` 内部已经把字符过滤器接到了 Reader 上，前面那轮 `writeCharStream` 只是为了把中间文本展示出来。跑 `analyzeTokenStream` 得到词元列表，以分词器类名作 key 挂进结果。

### 第十步：逐过滤器推进并冻结阶段

对 `getTokenFilterFactories()` 里的每个工厂：先遍历当前 tokens 调 `freezeStage()` 冻结位置历史；再把当前列表包成 `ListBasedTokenStream` 交给 `tokenFilterFactory.create`；跑 `analyzeTokenStream` 得到新列表，以新 tokenStream 类名作 key 挂进结果；关闭旧流，再用新列表构造下一个 `ListBasedTokenStream`。循环结束时关闭最后一个流。`freezeStage` 与 `ListBasedTokenStream` 配合，使每一层的输出既是本层结果、又是下一层输入，阶段快照不会互相污染。

### 第十一步：属性反射与排序输出

`analyzeTokenStream` 用 `ArrayUtil.timSort` 按 `TokenTrackingAttribute.getPositions()` 排序词元——比较器逐位比较整数数组，短数组在前。排序是为了让同义词、词组过滤器产生的乱序词元按位置归位。`convertTokensToNamedLists` 再对每个 token 做反射：跳过三类已表达的属性，其余按 `ATTRIBUTE_MAPPING` 改名；`BytesRef` 值转成字符串；`positionHistory` 转成 `Integer[]` 以便响应写入器序列化。自定义属性也能透出——`testCustomAttribute` 断言 `FlagsAttribute#flags` 出现 901，证明扩展属性不会被丢弃。

### 第十二步：权限与测试固化

`getPermissionName` 返回读权限，分析请求不需要写权限。测试侧把这条链的行为钉成契约：`testResolveAnalysisRequest` 固化参数覆盖与缺参报错，`testHandleAnalysisRequest` 固化四层过滤器的词形与位置历史，`testCharFilterAnalysis` 固化两个字符过滤快照，`testPositionHistoryWithWDGF` 固化 WordDelimiterGraphFilter 把 `3456-12` 拆成 `3456` 与 `12` 并产生 `{2,3}` 的位置历史。这些断言让页面里写的每条事实都能追到源码里的具体用例。

<figure class="wiki-viz" data-viz="solr-analysis-request-resolve-flow" data-kind="flow-chart" data-title="resolveAnalysisRequest 的参数分派与缺参拒绝路径"></figure>

## 一次操作里数据怎么变

跟踪一次带匹配标记的分析请求，看文本如何变成分阶段响应。

| 阶段 | 数据形态 | 发生了什么 |
|---|---|---|
| HTTP 参数 | `analysis.fieldname=text`、`analysis.fieldvalue=...`、`analysis.query=fox brown`、`analysis.showmatch=true` | 请求带字段名、索引文本、查询文本和匹配开关 |
| 解析请求 | `FieldAnalysisRequest(fieldNames=[text], fieldValue=..., query=..., showMatch=true)` | `resolveAnalysisRequest` 读参数，没给 fieldtype 但有 fieldname，不报错 |
| 取分析器 | `schema.getFieldType("text")` → 索引分析器与查询分析器 | `analyzeValues` 两侧各构造一个 `AnalysisContext` |
| 匹配集合 | `termsToMatch = {fox, brown}` | `getQueryTokenSet` 跑查询分析器，`deepCopyOf` 收集词元 |
| 字符过滤 | 无字符过滤器时这一段为空 | 有则按类名挂改写后的文本快照 |
| 分词 | `StandardTokenizer` → 10 个词元，位置 1..10 | `analyzeTokenStream` 累加位置增量，`cloneAttributes` 存快照 |
| 小写与停用词 | `LowerCaseFilter` 10 个，`StopFilter` 8 个 | 每层先 `freezeStage` 再跑，位置历史从 `{4}` 长到 `{4,4,4}` |
| 词干 | `PorterStemFilter` 8 个，`jump`/`lazi`/`dog` | `fox` 的 `match=true`，`positionHistory={4,4,4,4}` |
| 打包响应 | `analysis.field_types.text.index.<类名> → 词元列表` | `convertTokensToNamedLists` 反射属性、按位置排序、写短名 |

九个观察点。**第一，字段名决定分析器**：请求里写 `analysis.fieldname=text`，`handleAnalysisRequest` 就用 `text` 字段类型的两套分析器，换一个字段名结果立刻变。**第二，索引与查询分两列**：`fieldValue` 和 `query` 各自跑一遍，同一份请求能对照两侧词形，这是排查双分析不对称的最快方式。**第三，匹配标记来自查询侧**：`showMatch=true` 时先把查询文本跑成集合，索引侧词元命中它就带 `match=true`；不打开开关时集合为空，所有词元都不带标记。**第四，阶段以类名作 key**：每一层的输出挂在 `StandardTokenizer`、`StopFilter` 这类类名下，读者按分析链顺序读下去就知道哪层改变了词形。**第五，位置历史逐层增长**：`fox` 的 `{4}` → `{4,4}` → `{4,4,4}` → `{4,4,4,4}` 记录了它穿过四层的轨迹，一旦某层用同义词扩展，数组就会出现分叉。**第六，字符过滤改变偏移**：`testCharFilterAnalysis` 里 `whatever` 的 12 到 20 是改写后文本的偏移，不再是原始 HTML 的下标。**第七，缺参即时拒绝**：既不给 fieldname/fieldtype/df，又不给任何文本参数，会在解析阶段就抛 `BAD_REQUEST`，不会跑出一个空响应让人误判。**第八，content stream 只取第一条**：POST 上送文本时只处理第一个流，多个流不会合并。**第九，只读无副作用**：整个过程不碰索引数据，只调用分析器和 schema，所以能安全地在生产核心上反复复现。

把这条链和前面几页串起来看：字符过滤（f21）改写文本、分词与过滤器（f15/f19/f20）逐层处理词元、复制字段（f22）按字段名分派分析器——分析请求处理器是把这些机制「当场跑一遍并展示中间态」的观测窗口。它不改变任何机制，只让机制变得可见。

## 关键取舍

**源码事实**：`handleRequestBody` 把 `doAnalysis` 结果挂到 `analysis`；`resolveAnalysisRequest` 要求字段维度与文本参数二选一齐备；`analyzeValues` 分别取索引与查询分析器；`analyzeValue` 对 `TokenizerChain` 逐阶段产出快照；`convertTokensToNamedLists` 按位置排序并反射属性短名；`getPermissionName` 归为读权限。

**架构推论**：把分析链拆成阶段快照而不是只回最终结果，换来的是可诊断性——「哪一层把词吃掉」从推测变成事实。代价是响应体膨胀：每个阶段都带完整词元列表及其全部反射属性，一次分析可能返回几十倍于最终结果的体积。这是典型的「观测成本换定位速度」，所以接口被划为只读、按需调用，而不是塞进每条查询的返回里。

**取舍点**：字段类型与字段名两种入口。`analysis.fieldtype` 直接按类型名查分析器，适合验证一个新建的字段类型；`analysis.fieldname` 按字段名查，适合复现具体字段的线上行为。两者可以同时在一次请求里给出，响应分别落在 `field_types` 和 `field_names` 两组——多一份灵活，也多一层嵌套。

**取舍点**：匹配标记用查询词元集合实现。`showMatch=true` 时先跑一遍查询分析再跑索引分析，等于把查询链执行两次；换来的是索引侧每个词元是否会被查询命中一目了然。默认关闭这个开关，正是为了避免每次分析都多跑一遍查询链。

**取舍点**：`deepCopyOf` 每个词元字节。`BytesRef` 缓冲区复用能省内存，但会把匹配集合里所有词元指向同一片内存；复制保证集合可信，代价是每个词元一次分配。这是正确性优先于微优化的取舍。

**架构推论**：`ListBasedTokenStream` 用「存快照再回放」替代「重跑前置阶段」，让逐阶段观测的成本从 O(n²) 降到 O(n)。agent 设计可观测流水线时同样该问：中间态是重算还是缓存？在阶段数不多但每阶段代价高的场景，把上一阶段的输出固化成下一阶段的输入，往往是最省事的诊断结构。

## 边界与常见误解

- **以为分析接口会改索引**：其实它只读 schema 与分析器，`getPermissionName` 返回读权限，整个链路不写任何文档；改动字段类型后要重新分析，得再发一次请求。
- **以为响应只有最终词元**：其实 `TokenizerChain` 路径下每个字符过滤器、分词器、token filter 都以类名作 key 单独挂一份快照；只有非链分析器才退回单层输出。
- **以为 `showMatch` 给查询侧词元打标**：其实它把查询文本跑成 `termsToMatch` 集合，标记的是索引侧落进集合的词元；查询侧结果本身不带 `match`。
- **以为 `analysis.query` 与 `q` 同时生效**：其实 `get(AnalysisParams.QUERY, get(CommonParams.Q))` 是二选一，前者优先；`testResolveAnalysisRequest` 明确断言补加 `analysis.query` 后覆盖了 `q`。
- **以为 POST 多个 content stream 会合并**：其实代码注释写明只处理第一个流，读完就 `break`。
- **以为 `positionHistory` 是位置增量**：其实它是每阶段 `setActPosition` 累加后、`freezeStage` 逐层追加的历史数组；位置增量本身由 `PositionIncrementAttribute` 提供，反射时被跳过。
- **以为字符过滤后的偏移等于原文偏移**：其实 `testCharFilterAnalysis` 里 `whatever` 的 12 到 20 是改写后文本的偏移；原文下标包含 HTML 标签，两者不一致。
- **以为没有字段名就一定报错**：其实给了 `analysis.fieldtype` 或默认 `df` 也能走通；只有三者全缺才抛要求「fieldtype、fieldname 或 df」的 `BAD_REQUEST`。
- **以为自定义属性会丢**：其实 `convertTokensToNamedLists` 反射时只跳过三类已表达的属性，其余以「类名#键名」或映射短名输出；`testCustomAttribute` 断言 `FlagsAttribute#flags` 为 901。

<figure class="wiki-viz" data-viz="solr-analysis-response-layout" data-kind="struct-layout" data-title="分析响应中词元的文本、偏移、位置与位置历史字段"></figure>

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/handler/FieldAnalysisRequestHandler.java` | `resolveAnalysisRequest` / `handleAnalysisRequest` / `analyzeValues` | 解析参数、按类型与字段名分派、构造索引与查询上下文 |
| `solr/core/src/java/org/apache/solr/handler/AnalysisRequestHandlerBase.java` | `analyzeValue` / `analyzeTokenStream` / `convertTokensToNamedLists` / `ATTRIBUTE_MAPPING` | 逐阶段跑链、累加位置、反射成响应字段 |
| `solr/solrj/src/java/org/apache/solr/client/solrj/request/FieldAnalysisRequest.java` | `setFieldNames` / `setFieldTypes` / `setShowMatch` | 承载一次分析请求的全部参数 |
| `solr/core/src/test/org/apache/solr/handler/FieldAnalysisRequestHandlerTest.java` | `testResolveAnalysisRequest` / `testHandleAnalysisRequest` / `testCharFilterAnalysis` | 固化参数覆盖、四阶段词形与字符过滤快照 |
| `solr/core/src/test-files/solr/collection1/conf/schema11.xml` | `delimited_payloads_float` / `encoder` | 带 payload 过滤器的字段类型声明样本 |

## 参考

- [Apache Solr 源码仓库](https://github.com/apache/solr)
- [Solr 参考指南：分析器、分词器与过滤器](https://solr.apache.org/guide/solr/latest/indexing-guide/analyzers.html)
- [Solr 参考指南：Analysis UI](https://solr.apache.org/guide/solr/latest/query-guide/analysis-page.html)
- [Lucene TokenStream API](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/analysis/TokenStream.html)

## 与主核 / AI 的关系

对照主核 `engine/db/`：主核的执行计划可以用 EXPLAIN 看，但文本分析这类「输入变成什么中间形态」的过程没有对应观测面；Solr 把分析链做成可调用的只读接口，让配置的每一行效果都能当场验证。

**其一，可观测性要内建在链路上，而不是外挂。** `analyzeValue` 之所以能逐阶段产出快照，是因为分词器与过滤器本来就是可枚举的 `TokenizerChain` 三段；如果分析链是黑盒调用，就只能在入口和出口打点。agent 设计多阶段流水线时，应让每一阶段都可单独枚举与回放，否则事后加观测会付出重写代价。

**其二，中间态比最终态更有诊断价值。** `positionHistory` 逐层增长、`raw_text` 与 `text` 的差异、字符过滤的两份文本快照，都指向「在哪一步变了」而非「结果是什么」。agent 调试检索或改写链路时，保留每步的输入输出快照，往往比只记录最终答案更能定位问题。

**其三，只读接口可以放心开放。** 分析请求归为读权限、不碰索引数据，因而能在生产核心上高频调用。agent 暴露诊断能力时，也应把「观测」与「变更」分开授权，让排查动作天然安全。

**其四，测试把行为钉成可引用的事实。** `FieldAnalysisRequestHandlerTest` 用具体词、具体偏移、具体位置历史做断言，使文档能写出「fox 的 positionHistory 是 {4,4,4,4}」这种可核对的句子。agent 写说明文档时，凡涉及具体行为，都应尽量指向一条真实断言，而不是凭印象描述。
