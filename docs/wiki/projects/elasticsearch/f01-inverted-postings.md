---
project: elasticsearch
feature: inverted-postings
title: 倒排索引与 postings：从词项查找落到 ES812 的打包块
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/codec/PerFieldFormatSupplier.java
    symbols: [PerFieldFormatSupplier, DEFAULT_POSTINGS_FORMAT, es812PostingsFormat, getPostingsFormatForField, internalGetPostingsFormatForField, useBloomFilter, useTSDBSyntheticId]
  - path: server/src/main/java/org/elasticsearch/index/codec/postings/ES812PostingsFormat.java
    symbols: [ES812PostingsFormat, BLOCK_SIZE, DOC_EXTENSION, POS_EXTENSION, PAY_EXTENSION, IntBlockTermState, singletonDocID]
  - path: server/src/main/java/org/elasticsearch/index/codec/postings/ES812PostingsWriter.java
    symbols: [ES812PostingsWriter, docDeltaBuffer, freqBuffer, pforUtil, startDoc, addPosition, finishTerm, encodeTerm]
  - path: server/src/main/java/org/elasticsearch/index/codec/postings/ES812PostingsReader.java
    symbols: [ES812PostingsReader, postings, docStartFP, skipOffset]
  - path: server/src/main/java/org/elasticsearch/index/codec/PerFieldMapperCodec.java
    symbols: [PerFieldMapperCodec, getPostingsFormatForField, formatSupplier]
  - path: server/src/main/java/org/elasticsearch/index/query/TermQueryBuilder.java
    symbols: [TermQueryBuilder, doToQuery, termQuery, MatchNoDocsQuery]
  - path: server/src/main/java/org/elasticsearch/index/mapper/TextFieldMapper.java
    symbols: [TextFieldMapper, TextFieldType, termQuery]
---

# 倒排索引与 postings：从词项查找落到 ES812 的打包块

## 先讲个场景

你给日志索引建了一个 `text` 字段 `message`，又给一份文档 ID 建了 `_id`。写入三条文档后 refresh，然后发一个 `term` 查询：`{"term": {"message": "quick"}}`。你知道原文本里明明有 "Quick"，却没命中；你换成小写再查，命中了。接着你查 `_id`，速度极快，但运维同学说这个字段在集群大合并时曾经把某个合并线程的 JVM 堆吃满过。你于是想搞清楚三件事，而且每一件都不能靠猜——它们分别落在查询改写、格式选择和文件编码三个不同的源码子树里。

第一，`term` 查询到底绕了哪些层才走到磁盘上的倒排表——它并不是拿字符串去线性扫文档，而是先问 mapping「这个字段的 termQuery 长什么样」，再问 codec「这个字段用哪种 postings 格式」，最后才落到一组文件上。第二，磁盘上那份「词项 → 文档号列表」到底长什么样：为什么 259 篇文档的词项会被切成两个打包块加一个 VInt 尾巴，而不是一条连续的整数流。第三，为什么 `_id` 这个看起来最普通的字段会被单独挑出来，先走 Bloom filter，又在某些索引版本里换回另一种 postings 格式。

这三个问题的答案不在同一个文件里。查询改写与字段语义在 `TermQueryBuilder` 和 `TextFieldMapper`，逐字段格式选择在 `PerFieldMapperCodec` 与 `PerFieldFormatSupplier`，真正的字节布局与读写在 `ES812PostingsFormat`、`ES812PostingsWriter`、`ES812PostingsReader`。这一页把这四层串成一条链，并特别解释 Elasticsearch 自己维护的 `ES812PostingsFormat` 为什么存在——它用的不是 Lucene 当前默认的 FOR，而是被保留下来的 PFOR 打包块。

读完之后你应该能回答四个具体问题：`term` 查询在什么情况下根本不碰倒排表；一个 259 篇文档的词项在 `.doc` 里为什么是两块加一截尾巴；一个只出现一次的词项为什么在 `.doc` 里一个字节都不占；以及同一个 `_id` 字段为什么在不同索引里会被 Bloom filter、合成 ID 格式或 ES812 各自接管。这四个答案分别落在 rewrite 短路、`finishTerm` 的块判定、`singletonDocID` 内联和 `PerFieldFormatSupplier` 的三道短路里。

## 一句话职责

倒排索引把「词项 → 文档号（以及词频、位置、偏移、payload）」写成一组按字段与段分开的文件；Elasticsearch 在 Lucene 的 codec 框架上接管了其中三项逐字段格式的选择：postings、doc values、knn vectors。对 postings 来说，`PerFieldMapperCodec` 把决策委托给 `PerFieldFormatSupplier`，后者按字段类型与索引创建版本在 Lucene 默认格式、`ES812PostingsFormat`、Completion 专用格式、Bloom filter 包装格式与时序合成 ID 格式之间选一个；选中的格式负责把词项字典写进 `.tim`/`.tip`，把文档号与词频写进 `.doc`，把位置写进 `.pos`，把 payload 与偏移写进 `.pay`。

## 机制是什么

### 用户能用它做什么

对用户来说，倒排表支撑的是「词项级精确查找」和它的组合：`term`、`terms`、`match_phrase` 的底层位置判定、以及高亮要用的偏移。`term` 不分析查询词，它把值原样交给字段类型；`text` 字段在写入时已经被分析器切成词项并小写化，所以查 "Quick" 不中、查 "quick" 中，是分析链的行为，不是 postings 的缺陷。文档号在段内是局部的、单调递增的，postings 里存的是相邻文档号的差值，而不是绝对编号。

### 它不是一份格式，而是一张按字段分派的表

`ElasticsearchCodec` 的类注释把这件事讲得很直白：一个 codec 提供十一种格式，其中只有 postings、doc values、knn vectors 这三者是 `NamedSPI` 并且逐字段记录到段里；其余八种格式由 codec 的名字选定。所以「这个字段的倒排表怎么编码」是写进段的字段元数据的，而「stored fields 怎么压」由 codec 名字决定。代码上体现为三个 `PerField*` 包装：它们把 `getPostingsFormatForField` 等回调转回 `ElasticsearchCodec.this`，于是每个字段在写入时都能拿到自己的格式。

### 五个文件各管一段

词项字典在 `.tim`，词典的索引在 `.tip`，文档号与词频在 `.doc`，位置在 `.pos`，payload 与偏移在 `.pay`。这种拆分不是洁癖：只做文档级查询时完全不必打开 `.pos` 和 `.pay`，做短语查询时才需要位置，而需要高亮时才读偏移。写入端也会刻意把打包块里的 payload 和偏移挪到 `.pay`，只在末尾的 VInt 尾巴里和位置交错存放——这样「只要位置」的查询在带 payload 和偏移的完整索引上跑，能少一大截磁盘预取。

### 它不解决什么

它不决定分词结果，那是 `AnalysisRegistry` 与分析器链的事；不决定相关性分数，那是 BM25 与 norm 编码的事；不决定哪些段还可见，那是 refresh 与提交点的事。它也不保证跨段合并后文档号稳定——合并会重写整段，文档号随之重排。它只回答一个问题：给定段内某个字段的某个词项，怎样用尽量少的字节与尽量少的跳转，把文档号序列取出来。

### 上下游是谁

上游是 `TermQueryBuilder.doToQuery`：它从 `SearchExecutionContext` 取 `MappedFieldType`，调 `termQuery(value, context)`；字段类型为空时直接抛「Rewrite first」，因为字段解析本该在 rewrite 阶段完成。下游是 Lucene 的 `PostingsEnum`：`ES812PostingsReader.postings` 根据标志返回文档枚举、全量枚举或带 impacts 的阻塞枚举，查询执行器再逐个 `nextDoc()`。邻居是 `ES87BloomFilterPostingsFormat` 与 `TSDBSyntheticIdPostingsFormat`，它们包在同一条逐字段分派链上，只在特定字段与特定设置下生效。

<figure class="wiki-viz" data-viz="elasticsearch-inverted-postings-graph" data-kind="graph-relate" data-title="从 TermQueryBuilder 到 .tim/.tip/.doc/.pos/.pay 的逐字段指向关系"></figure>

## 数据结构长什么样

### `IntBlockTermState` 是词项的五个指针加三个状态位

`ES812PostingsFormat` 里的 `IntBlockTermState` 继承 `BlockTermState`，新增六个字段：`docStartFP`、`posStartFP`、`payStartFP` 是三个文件的起始偏移；`skipOffset` 是跳表相对 `docStartFP` 的偏移；`lastPosBlockOffset` 是最后一个打包块里最后一个位置的文件内偏移；`singletonDocID` 是词项只出现在一篇文档时直接内联的文档号，其余情况是 `-1`。构造函数把后三者初始化为 `-1`。

`lastPosBlockOffset` 的存在理由是源码注释里专门写过的反直觉点：不能靠 `totalTermFreq` 边解块边倒数来判断「最后一块是不是装满了」，因为跳块时跳表只告诉你新块的起点与要跳过多少个位置，不告诉你已经跳过了多少个位置。所以它必须在写入时算好、随词项元数据存下来。

| 字段 | 含义 | 缺省 | 谁读它 |
|---|---|---|---|
| `docStartFP` | 该词项在 `.doc` 里的起点 | `0` | 所有 `PostingsEnum.reset` |
| `posStartFP` | 该词项在 `.pos` 里的起点 | `0` | 需要位置的枚举 |
| `payStartFP` | 该词项在 `.pay` 里的起点 | `0` | 需要 payload / 偏移的枚举 |
| `skipOffset` | 跳表起点，相对 `docStartFP` | `-1` | 带 impacts 的阻塞枚举 |
| `lastPosBlockOffset` | 末块最后一个位置的偏移 | `-1` | 解位置尾巴时判断是否打包 |
| `singletonDocID` | 只出现一次时的文档号 | `-1` | 读词项元数据时直接构造单文档枚举 |

### `.tim` 的词项元数据是一串差值

`.tim` 里每个词项除了词本身与统计信息，还带一组指向其他四个文件的指针：`DocFPDelta` 或 `SingletonDocID`、`PosFPDelta`、`PosVIntBlockFPDelta`、`PayFPDelta`、`SkipFPDelta`。它们全部用 VLong 写成「与上一个词项的差」——第一个词项相对零。所以词项字典不只是「词 → 统计」，它同时是整段倒排数据的索引根节点。

其中 `PosVIntBlockFPDelta` 尤其关键：它指向 `.pos` 里最后一个位置打包块的 VInt 尾巴起点。读取器每载入一个新位置块，就用这个值判断当前块是打包块还是 VInt 尾巴；前者从 `.pay` 取 payload 与偏移，后者从 `.pos` 取。`totalTermFreq` 不超过块大小时这个字段直接省略。

### `.doc` 的文档号是 d-gap，词频塞在低位

`PackedDocDeltaBlock` 不是绝对文档号，而是相邻文档号的差：第一篇用绝对值，之后每篇用与上一篇的差。词频单独成一个 `PackedFreqBlock`，不做差分。写不满一块的尾巴用 VInt：如果词频为一，写 `(docDelta << 1) | 1`，词频隐含在低位；如果词频大于一，写 `docDelta << 1`  followed by 一个独立的 VInt 频率。源码给的例子是：某词项在文档七出现一次、在文档十一出现三次，且记录词频时，VInt 序列是 `15, 8, 3`（`15 = 7<<1|1`，`8 = 4<<1`，`3` 是频率）；若省略词频，序列变成 `7, 4`。

### 块大小是不能随便改的 128

`ES812PostingsFormat.BLOCK_SIZE` 直接取自 `ForUtil.BLOCK_SIZE`，后者定义为 `1 << BLOCK_SIZE_SHIFT`，而 `BLOCK_SIZE_SHIFT` 是 7——即 128 个整数一块。类注释解释了取舍：块里所有整数用同一个位宽编码，块越小位宽方差越小、索引越省空间，块越大批量 I/O 越高效；128 是折中，而且必须是 64 的倍数。这个块大小同时就是跳表的间隔：跳表项指向每个块的开头，第一个块不写跳表项。

### payload 与偏移为什么要搬出 `.pos`

打包块模式下，位置写进 `.pos` 的 `PackedPosDeltaBlock`，payload 长度与偏移增量、偏移长度写进 `.pay` 的 `PackedPayLengthBlock`、`PackedOffsetStartDeltaBlock`、`PackedOffsetLengthBlock`，payload 内容跟在 `.pay` 的 `SumPayLength` 之后。只有末尾那截 VInt 尾巴会把位置、payload 长度、payload 数据、偏移增量交错写在 `.pos` 里。于是一个只要求位置的查询，绝大多数情况下只读 `.pos`，不会为了取 payload 去预取 `.pay` 的页。

### 跳表里还藏着 impacts

每个 `SkipDatum` 除了 `DocSkip`、`DocFPSkip`、`PosFPSkip`、`PosBlockOffset`、`PayLength`、`PayFPSkip`，还有 `ImpactLength` 和一组 `CompetitiveFreqDelta`、`CompetitiveNormDelta`。写入端用 `CompetitiveImpactAccumulator` 在块内累积「词频与 norm」的竞争力上界，读取端据此在计算分数前安全地跳过不可能进入 Top-k 的文档。跳表本身是多层结构，`MAX_SKIP_LEVELS` 为 10，间隔等于块大小。

<figure class="wiki-viz" data-viz="elasticsearch-inverted-postings-layout" data-kind="struct-layout" data-title="IntBlockTermState 的字段排布与 .tim/.tip/.doc/.pos/.pay 五文件布局"></figure>

## 怎么实现的

### 第一步：词项查询在 rewrite 阶段就被字段类型接管

`TermQueryBuilder` 的 `doToQuery` 只有几行有效代码：先从 `SearchExecutionContext.getFieldType(fieldName)` 取 `MappedFieldType`，取不到就抛 `IllegalStateException("Rewrite first")`；再根据 `caseInsensitive` 调 `termQueryCaseInsensitive` 或 `termQuery`。也就是说，查询构建器本身不认识 postings，它只负责把值和字段名交给字段类型。真正决定「这个词项怎么变成 Lucene Query」的是 `TextFieldMapper.TextFieldType.termQuery` 一类实现。

### 第二步：常量字段可能在更早的阶段被短路

同一份 `TermQueryBuilder` 的 rewrite 逻辑里，若字段是常量字段，`internalTermQuery` / `internalTermQueryCaseInsensitive` 只会返回 `MatchAllDocsQuery` 或 `MatchNoDocsQuery`；前者改写成 `MatchAllQueryBuilder`，后者改写成带说明文案的 `MatchNoneQueryBuilder`。这一步完全不碰倒排表——常量字段的取值在 mapping 里就定死了，没必要去段里查。其余情况才走 `doToQuery`，并且对结果有一次 `assert false` 兜底，说明常量字段必须产生这两种查询之一。

### 第三步：`TextFieldType.termQuery` 决定要不要真的读倒排表

`TextFieldMapper` 里的 `TextFieldType.termQuery` 先看 `indexType().hasTerms()`：为真就直接 `super.termQuery(value, context)`，落到标准的词项查询路径；为假说明这个字段没有词项索引，于是依次尝试 `termQueryFromValues`（忽略值与多字段回退）、`usesBinaryDocValues` 分支的 `binaryQueries().term(...)`、以及 `XSortedSetDocValuesRangeQuery.newSlowExactQuery(...)`；都走不通才由 `failIfNotIndexedNorDocValuesFallback` 报错。这一层解释了为什么「同一个 term 查询」在不同 mapping 下可能走完全不同的物理结构。

### 第四步：codec 在段一级只记录三个逐字段格式

`ElasticsearchCodec` 的构造函数把 delegate 的 postings/doc values/knn vectors 三个 `PerField*` 格式取出来存成 `delegatePostingsFormat` 等字段，同时暴露三个匿名包装把 `getPostingsFormatForField` 回调转回自身。类注释明确说十个其他格式由 codec 名字选定：名字变了，即使名字选定的格式不同，也必须取新名字，否则旧段会按错误的格式读。这段设计让「新增一种 postings 格式」只需要改逐字段回调，不必复制整个 codec。

### 第五步：`PerFieldMapperCodec` 把决策外包给 supplier

`PerFieldMapperCodec` 继承 `Elasticsearch96Codec`，构造函数用 `mapperService`、`bigArrays`、`threadPool` 造出一个 `PerFieldFormatSupplier`，三个 `get*ForField` 方法全部一行转发。它还带一条断言：`Codec.forName(Lucene.LATEST_CODEC).getClass() == delegate.getClass()`，注释写明失败时意味着 Lucene 发了新版本，必须复制当前 codec 再让 `PerFieldMapperCodec` 继承它。这条断言把「升级 Lucene 时忘记换底座」变成启动期失败，而不是读旧段时才炸。

### 第六步：默认 postings 格式按索引创建版本分档

`PerFieldFormatSupplier.getDefaultPostingsFormat` 是理解 ES812 存在意义的关键。若索引创建版本在 `UPGRADE_TO_LUCENE_10_3_0` 之后，再看 `USE_ES_812_POSTINGS_FORMAT` 设置：开就用 `es812PostingsFormat`，关就用 `DEFAULT_POSTINGS_FORMAT`（一个 `Lucene104PostingsFormat`）；版本更早则一律用 `es812PostingsFormat`。注释写得很清楚：Lucene 在 9.9 把打包整数格式切回了 FOR，ES 自己留着基于 9.0 的 PFOR 实现，是为了保留空间效率；logsdb 与 tsdb 索引默认也走它。换句话说，新索引默认用 Lucene 的当前格式，老索引和时序类索引默认用 ES 维护的 PFOR 格式。

### 第七步：字段级分派是三道短路

`getPostingsFormatForField` 依次判断：字段是 `_id` 且 `useTimeSeriesSyntheticId()` 为真，返回 `syntheticIdPostingsFormat`；`useBloomFilter(field)` 为真，返回 `bloomFilterPostingsFormat`；否则进 `internalGetPostingsFormatForField`。后者再查 mapping：`CompletionFieldMapper` 用 `Completion104`；`IdFieldMapper` 且创建版本落在 `ID_FIELD_USE_ES812_POSTINGS_FORMAT` 与 `ID_FIELD_USE_DEFAULT_POSTINGS_FORMAT` 之间，或 `createdInStateful95`，返回 ES812——注释解释原因是默认格式处理随机生成 ID 时，合并阶段单个线程会在 `Lucene103BlockTreeTermsWriter.TermsWriter` 上吃掉不成比例的堆；其余字段返回构造期算好的 `defaultPostingsFormat`。注意合并时 codec 不能直接依赖字段格式名属性，必须把同一个分派函数再问一遍，这也是 `getPostingsFormatForField` 被合并路径调用的原因。

### 第八步：Bloom filter 是包在外面的装饰器

`bloomFilterPostingsFormat` 在构造 supplier 时就new出来，并把 `this::internalGetPostingsFormatForField` 作为回调传进去——它自己不编码词项，只在真正读取前挡一层。`useBloomFilter` 只在 `_id` 字段上生效，并受 `BLOOM_FILTER_ID_FIELD_ENABLED_SETTING` 控制；若索引开了 data stream timestamp 字段，还要求索引模式是 tsdb 或节点级设置打开。时序场景下 `_id` 由维度字段与时间戳合成而非随机生成，查重时需要频繁查版本与序号，Bloom filter 能显著加速。这也是为什么同一个 `_id` 字段在不同索引里可能落到三种完全不同的格式上。

### 第九步：写入从 `startDoc` 开始攒块

`ES812PostingsWriter.startDoc` 先算 `docDelta = docID - lastDocID`，并检查 `docID < 0` 或文档号非递增，非法就直接抛 `CorruptIndexException("docs out of order ...")`。然后把差值写入 `docDeltaBuffer[docBufferUpto]`，有词频时再写 `freqBuffer`。当 `docBufferUpto == BLOCK_SIZE` 时，调 `pforUtil.encode` 分别把 docDelta 与 freq 编码进 `.doc`。这里刻意不把计数器清零——`finishDoc` 需要看到块刚被填满这个事实，才能保存跳表所需的末块状态。

### 第十步：位置与 payload 在 `addPosition` 里分道扬镳

`addPosition` 先校验位置不在 `IndexWriter.MAX_POSITION` 之外、不为负，再写 `posDeltaBuffer`；有 payload 时把长度写进 `payloadLengthBuffer`、字节拷进 `payloadBytes`，有偏移时写 `offsetStartDeltaBuffer` 与 `offsetLengthBuffer`。位置缓冲满 128 时，`pforUtil.encode(posDeltaBuffer, posOut)` 写 `.pos`，payload 长度、偏移增量与偏移长度写 `.pay`，payload 字节以 `SumPayLength` + 数据跟在后面，然后 `posBufferUpto` 归零。这就是上一节说的「大体分开、尾巴交错」的物理来源。

### 第十一步：`finishTerm` 决定词项是内联还是落盘

收尾时若 `docFreq == 1`，写入端把 `docDeltaBuffer[0]` 直接作为 `singletonDocID` 塞进词项字典，频率隐含为 `totalTermFreq`，`.doc` 里不为这个词项写任何数据；否则把剩余 docDelta 与 freq 按低位约定写成 VInt 尾巴。`totalTermFreq > BLOCK_SIZE` 时记下 `lastPosBlockOffset`，`docCount > BLOCK_SIZE` 时让 `skipWriter.writeSkip(docOut)` 生成跳表并把偏移记为相对 `docStartFP` 的 `skipOffset`。这一整套分支就是「一个词项写入倒排表」的完整细节：一篇文档的词项几乎不占 `.doc`，长词项才走打包块，跳表只在超过一块时才出现。

### 第十二步：`encodeTerm` 把五个指针压成差值

`encodeTerm` 处理词项字典里的元数据。常规情况下写 `(docStartFP - lastState.docStartFP) << 1`，再按需写其余四个差值；特殊优化是「连续两个单文档词项且 `docStartFP` 没变」——随机 ID 或自增 ID 场景下这不是罕见情况——此时改为写 `singletonDocID` 之间的差，用 `BitUtil.zigZagEncode(delta)` 后左移一位并置最低位为 1，以区别于普通指针差值。注释还提到 Flake ID 这类单调递增 ID 也能受益。这是整条链上最贴着数据分布做的一次压缩。

### 第十三步：读取端按标志挑枚举，靠 `docStartFP` 落地

`ES812PostingsReader.postings` 根据 `flags` 返回三类枚举：只要文档号走 docs 枚举，需要位置走 everything 枚举，需要 impacts 走 `BlockImpactsDocsEnum` / `BlockImpactsPostingsEnum` / `BlockImpactsEverythingEnum`。所有枚举的 `reset` 都以 `termState.docStartFP` 为起点；带 impacts 的枚举还会 seek 到 `docStartFP + skipOffset` 载入跳表。`decodeTerm` 端把 VLong 右移一位还原 `docStartFP` 差值，并把最低位为 1 的情况解析成 singleton delta。写入与读取在这一点上严格对称。

<figure class="wiki-viz" data-viz="elasticsearch-inverted-postings-flow" data-kind="flow-chart" data-title="一个词项写入倒排表的分支：单文档内联、打包块、VInt 尾巴与跳表"></figure>

## 一次操作里数据怎么变

拿一个 8.12 之前创建的索引、字段 `message` 是 `text`、词项 "quick" 出现在若干文档里，看一份数据从查询条件走到文件指针的形态变化。

1. **请求**：`TermQueryBuilder("message", "quick")` 带着未解析的字段名进来。此时还不知道字段类型，也不知道 codec。
2. **rewrite**：从 `SearchExecutionContext` 取到 `TextFieldType`；因为字段不是常量字段，不触发 `MatchAllDocsQuery` / `MatchNoDocsQuery` 短路，进入 `doToQuery`，调 `termQuery("quick", context)`。
3. **字段决策**：`indexType().hasTerms()` 为真，走 `super.termQuery`，产出一个针对词项的 Lucene Query。若这个字段其实没建词项索引，则会落到 doc values 的精确查询分支，整条 postings 链都不会走。
4. **格式决策**：段写入时 `PerFieldMapperCodec.getPostingsFormatForField("message")` 转给 supplier；`message` 不是 `_id`，`useBloomFilter` 与 `useTSDBSyntheticId` 都为假；mapping 里它也不是 Completion 字段，于是返回构造期算好的 `defaultPostingsFormat`。因为索引创建版本早于 10.3 升级点，这个默认值就是 ES812。
5. **词项元数据**：写入 "quick" 时，若它只出现在一篇文档里，`finishTerm` 把那篇文档的编号写进 `.tim` 的 `SingletonDocID`，`.doc` 不写数据；若出现很多篇，`docStartFP` 指向 `.doc` 的某处，`skipOffset` 在超过 128 篇时才写入。
6. **文档号序列**：源码注释给的例子里，某词项有 259 篇文档。前 256 篇按每 128 篇一块编码成两个 packed block，剩下 3 篇作为一个 VInt 尾巴；文档号以 d-gap 形式进入 `PackedDocDeltaBlock`，词频单独进 `PackedFreqBlock`。
7. **位置与偏移**：如果字段记录了位置与偏移，前 256 个位置同样按块编码，payload 长度与偏移写进 `.pay`；尾巴里的位置、payload 与偏移交错写在 `.pos`。
8. **读回**：查询执行器拿到 `IntBlockTermState`，`postings()` 按标志造出枚举，枚举 seek 到 `docStartFP`，必要时 seek 到 `docStartFP + skipOffset` 载入跳表，用 impacts 提前跳过不竞争的文档，然后逐个返回文档号。

整个过程里最值得记住的是**三次「按字段分派」**：字段类型决定查询语义，索引版本与设置决定默认 postings 格式，字段身份（`_id`、Completion、普通文本）决定最终包装。同一个 `term` 查询在不同索引上落到的物理文件家族可能完全不同，但上层看到的接口始终是 `MappedFieldType.termQuery`。

还有一点容易忽略：上面八步里没有任何一步依赖「这段属于哪个分片」或「现在是不是 primary」。倒排表是段级结构，postings 的编码与读写只看 `SegmentWriteState` / `SegmentReadState` 和字段元数据。分片的角色、副本的同步、refresh 是否让段可见，都在这一层之上；把它们混进倒排表这一层，会让你误以为改 refresh 间隔能改变词项编码，实际上它只改变读者能看到哪些段。

## 关键取舍

**PFOR 还是 FOR。** Lucene 9.9 把打包整数切回 FOR，ES 为保住 PFOR 的空间效率留下 `ES812PostingsFormat`，代价是多维护一份基于 Lucene 9.0 的 codec 代码，升级时得跟着走——`PerFieldMapperCodec` 的断言就是这道成本的提醒。换来的是老索引与时序索引在词项密集场景下更小的倒排体积。

**单文档词项内联。** `singletonDocID` 让「只出现一次的词项」完全不占 `.doc`，连一个文件指针都不写。代价是词项字典的元数据多一个分支，`encodeTerm` 还要为连续 singleton 写 zigzag 差值。对高基数字段（ID、设备号）这笔交易非常划算，因为绝大多数词项都只出现一次。

**payload/offset 拆到 `.pay`。** 打包块里三者分开写、尾巴里三者交错写，规则不统一但能显著减少「只要位置」查询的磁盘预取。代价是调试文件格式时要同时看两个文件，并且 `PosVIntBlockFPDelta` 必须存在才能判断当前块该去哪个文件取数。

**逐字段记录 vs 名字选定。** 只有三项格式逐字段记录，其余八项由 codec 名字决定。这让 postings 可以随 mapping 变化而变，而 stored fields 这类全段统一的格式不必写进每个字段；代价是「名字与格式必须一一对应」成为不变量，新增格式必须取新名字，否则旧段会被按新语义解读。

**装饰器式的 Bloom / 合成 ID。** `useBloomFilter` 与 `useTSDBSyntheticId` 都在最外层短路，底层仍是同一个 `internalGetPostingsFormatForField`。好处是特殊字段只需加一层，不污染主编码；坏处是同一个 `_id` 字段的格式随设置与版本漂移，排障时必须同时看 mapping、索引版本和节点设置。

## 边界与常见误解

- **以为 `term` 查询会把查询词再分析一遍。** 不会。`TermQueryBuilder` 把值原样交给 `MappedFieldType.termQuery`；字段里能不能查到 "Quick"，取决于写入时分析器有没有把它切成 "quick"。大小写不匹配是分析链的结果，不是倒排表的问题。
- **以为 ES 只有一种 postings 格式。** 至少有五种落点：Lucene 默认（`Lucene104PostingsFormat`）、`ES812PostingsFormat`、`Completion104`、Bloom filter 包装、时序合成 ID 包装。选哪种由 `PerFieldFormatSupplier` 的三道短路决定，并且与索引创建版本相关。
- **以为 ES812 是 Lucene 当前格式的简单复制。** 它的注释明说是基于 Lucene 9.0 的实现，为的是在 Lucene 9.9 切回 FOR 之后保留 PFOR；`ForUtil.BLOCK_SIZE` 为 128，是 64 的倍数，改动它会影响跳表间隔与所有偏移语义。
- **以为 `.doc` 里存的是绝对文档号。** 存的是 d-gap，第一篇用绝对值。词频也不总是单独写：频率为 1 时塞在 `DocDelta` 的最低位，读取端靠 `(docDelta << 1) | 1` 这种编码区分。
- **以为 payload 和偏移永远跟着位置走。** 打包块里它们在 `.pay`，只有 VInt 尾巴里才和位置交错在 `.pos`。`PosVIntBlockFPDelta` 就是读取端判断「去哪个文件取」的开关。
- **以为跳表第一个块也有条目。** 源码注释明确说首块的 skip data 省略；`SkipDatum` 只在超过一个块时出现，`skipOffset` 为 `-1` 表示没有跳表。
- **以为 `_id` 字段在所有索引上用同一格式。** 它会随 `useTimeSeriesSyntheticId`、`BLOOM_FILTER_ID_FIELD_ENABLED_SETTING` 和索引创建版本变化；`IdFieldMapper` 那段专用分支甚至只在 `ID_FIELD_USE_ES812_POSTINGS_FORMAT` 与 `ID_FIELD_USE_DEFAULT_POSTINGS_FORMAT` 之间或 `createdInStateful95` 时生效。排障时要把这三项一起看。
- **以为 `singletonDocID` 是性能优化的小分支。** 对高基数字段它是主路径：一篇文档一个词项时，`.doc` 完全不写，`encodeTerm` 还会把连续 singleton 的 ID 差用 zigzag 编码。漏掉这条分支会误判文件偏移的计算方式。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/query/TermQueryBuilder.java` | `TermQueryBuilder` | 词项查询入口，rewrite 阶段短路常量字段 |
| `server/src/main/java/org/elasticsearch/index/query/TermQueryBuilder.java` | `doToQuery` | 取 `MappedFieldType` 并转调 `termQuery` |
| `server/src/main/java/org/elasticsearch/index/mapper/TextFieldMapper.java` | `TextFieldType` | `hasTerms()` 分叉与 doc values 回退 |
| `server/src/main/java/org/elasticsearch/index/codec/ElasticsearchCodec.java` | `ElasticsearchCodec` | 三个逐字段 `PerField*` 包装与十一种格式的分界 |
| `server/src/main/java/org/elasticsearch/index/codec/PerFieldMapperCodec.java` | `PerFieldMapperCodec` | 把三个 `get*ForField` 委托给 supplier |
| `server/src/main/java/org/elasticsearch/index/codec/PerFieldFormatSupplier.java` | `PerFieldFormatSupplier` | 按字段、版本、设置选 postings 格式 |
| `server/src/main/java/org/elasticsearch/index/codec/PerFieldFormatSupplier.java` | `DEFAULT_POSTINGS_FORMAT` | Lucene104 默认格式，与 `es812PostingsFormat` 二选一 |
| `server/src/main/java/org/elasticsearch/index/codec/postings/ES812PostingsFormat.java` | `ES812PostingsFormat` | 五文件布局、`BLOCK_SIZE` 与 `IntBlockTermState` |
| `server/src/main/java/org/elasticsearch/index/codec/postings/ES812PostingsWriter.java` | `ES812PostingsWriter` | d-gap 攒块、payload 分流、singleton 与跳表 |
| `server/src/main/java/org/elasticsearch/index/codec/postings/ES812PostingsReader.java` | `ES812PostingsReader` | 按标志造枚举，靠 `docStartFP` / `skipOffset` 读回 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`index/codec` 与 `index/query` 子树，本页所有符号的出处。
- [Lucene 10 PostingsFormat 文档](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/codecs/PostingsFormat.html)：块式 postings、词项字典与跳表的通用契约。
- [Elasticsearch 索引模块 codec 设置](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules.html)：`index.codec` 与逐字段格式选择的入口。

## 与主核 / AI 的关系

倒排表这一层给 AI 工程的启示集中在「分派要显式、编码要贴着数据分布、格式要能自证」。

其一，**同一个外部动作要在不同层各问一次「你是谁」**。一次 `term` 查询依次问字段类型、问索引版本、问字段身份，最终才落到格式；把这三问压缩成一个大 `if` 会让排障失去抓手。

其二，**默认值要带版本维度**。`getDefaultPostingsFormat` 不只问「开没开设置」，还问「索引创建于哪个版本」——旧索引必须继续按旧格式读，哪怕当前默认值已经变了。给 agent 设计存储格式时，版本要与数据一起落盘。

其三，**高基数场景要为「只出现一次」开专线**。`singletonDocID` 不是边角优化而是主路径，zigzag 差值又贴住了自增 ID 的分布。通用编码器永远打不过针对分布设计的专用分支。

其四，**能拆开的文件就别混在一起**。位置、payload、偏移分文件后，只读位置的查询少一次预取；这比在单一文件里加索引更省事。

其五，**升级底座要有硬断言**。`PerFieldMapperCodec` 用一条 assert 把「Lucene 换版本但 codec 没跟上」变成启动期失败。对 agent 生成的兼容层来说，这种「不变量当场证伪」比运行时悄悄读错数据可靠得多。
