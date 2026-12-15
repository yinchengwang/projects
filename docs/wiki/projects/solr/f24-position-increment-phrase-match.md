---
project: solr
feature: position-increment-phrase-match
title: 位置增量与短语匹配：倒排位置如何验证词序
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/parser/SolrQueryParserBase.java
    symbols: [assertPhrasesSupported, PhraseNotSupportedException, analyzePhrase, analyzeMultiPhrase, analyzeGraphPhrase, getFieldQuery, setSlop, omitPositions, omitTermFreqAndPositions]
  - path: solr/core/src/java/org/apache/solr/analysis/SolrAnalyzer.java
    symbols: [SolrAnalyzer, setPositionIncrementGap, getPositionIncrementGap, posIncGap]
  - path: solr/core/src/java/org/apache/solr/schema/FieldType.java
    symbols: [FieldType, POSITION_INCREMENT_GAP, setArgs, getIndexAnalyzer, getQueryAnalyzer]
  - path: solr/core/src/java/org/apache/solr/schema/TextField.java
    symbols: [TextField, createPhraseQuery, parseFieldQuery, getAutoGeneratePhraseQueries, getEnableGraphQueries]
  - path: solr/core/src/java/org/apache/solr/handler/AnalysisRequestHandlerBase.java
    symbols: [TokenTrackingAttributeImpl, setActPosition, freezeStage, positionHistory, getPositions]
  - path: solr/core/src/test/org/apache/solr/analysis/CommonGramsPhraseQueryTest.java
    symbols: [CommonGramsPhraseQueryTest, testCommonGrams, testCommonGramsStop, x_commongrams, x_commongrams_stop]
  - path: solr/core/src/test-files/solr/collection1/conf/schema.xml
    symbols: [commongrams, commongrams_stop, positionIncrementGap, subword]
---

# 位置增量与短语匹配：倒排位置如何验证词序

## 先讲个场景

用户在搜索框里输入带引号的 `"the dead man"`，期望只匹配这三个词按这个顺序紧挨着出现的文档。如果把倒排索引看成「词项 → 文档编号」的清单，那 `the`、`dead`、`man` 三个清单的交集只能告诉你「这篇文档三个词都出现过」，无法判断它们是按顺序相邻，还是散布在文档的不同角落——`man is dead, the` 这种乱序文本也会命中。Solr 的做法是在写索引时为每个词项额外记录它在文档里的位置编号，短语查询据此逐个比对：先找第一个词的位置，再看后续词是不是落在紧接着的位置上。开发者排查这类问题时，用分析请求看每个词元的 `position` 与 `positionHistory`，就能看到停用词过滤删除词元后留下的位置空洞、同义词扩展造成的多个词元挤在同一位置——这些位置形态直接决定了短语查不查得到。这一页讲清位置是怎么写进倒排、短语查询怎么用它验证顺序，以及位置跳变为什么会让短语失配。

<figure class="wiki-viz" data-viz="solr-position-postings-layout" data-kind="array-segments" data-title="词项与位置数组在倒排索引里的排布"></figure>

## 一句话职责

分词时每个词元带一个位置增量，索引把累加后的位置随词项一起写进倒排；短语查询用 `SolrQueryParserBase.analyzePhrase` 生成 `PhraseQuery`，逐个位置比对词项是否按序相邻，缺位置的字段由 `assertPhrasesSupported` 直接拒绝。

## 机制是什么

### 位置增量是词元的一项属性

Lucene 的 `PositionIncrementAttribute` 是每个词元携带的属性，表示「相对上一个词元的位置增量」。默认每个词元的增量是 1，所以一段文本切出的词元位置依次是 1、2、3……停机。这个增量不是位置本身：位置是把增量逐词累加得到的。Solr 自己的分析请求处理器在 `AnalysisRequestHandlerBase.analyzeTokenStream` 里正是这么算的——`position += posIncrAtt.getPositionIncrement()`，然后 `trackerAtt.setActPosition(position)`，把累加结果记进 `TokenTrackingAttributeImpl`。这段来自诊断路径的代码，恰好把索引侧的位置语义说清楚了：位置是累加增量，不是词元在原文本里的字符偏移。

### 停用词删除词元但留下位置空洞

StopFilter 把一个词元从流里删掉，但下一个词元的位置增量会大于 1，把被删词元的位置空出来。`FieldAnalysisRequestHandlerTest.testHandleAnalysisRequest` 里，`the quick red fox jumped over the lazy brown dogs` 经 StandardTokenizer 是十个位置连续词元；StopFilter 去掉两个 `the` 后，`quick` 仍在位置 2、`fox` 仍在位置 4、`brown` 仍在位置 9。位置没有重排，只是中间多了两个空洞。这个设计让短语查询仍能还原原始语序——`"quick red fox"` 依旧能命中，因为三个词的位置还是 2、3、4 连续；如果删词后把位置压紧，`"the quick"`, 这种带停用词的短语就会错误地匹配上原文里相邻的几个词。

### 同义词把多个词元压在同一位置

与删除相反，同义词扩展会让一个原始位置产出多个词元，它们的增量是 0，于是位置数组里出现重复值。`FieldAnalysisRequestHandlerTest.testPositionHistoryWithWDGF` 里 `3456-12` 经 WordDelimiterGraphFilter 拆成 `345612`、`3456`、`12`，其中 `12` 的 `positionHistory` 是 `{2,3}`——它在某些路径上占位置 3，与原始切分的位置分叉。`testCommonGrams` 里 CommonGramsFilter 在原词之外额外产出 `the_quick`、`quick_and` 这类组合词元，组合词元的位置历史 `{2,1}` 表示它同时占据两个相邻位置。这些「多词元同位置」的形态正是 `MultiPhraseQuery` 要处理的情况：一个位置上有多个候选词。

### 位置 gap 把多值字段隔开

同一个字段有多个值时，第二个值的词元不能接着第一个值的位置往下排，否则跨值的词元会被误判为相邻。`FieldType.setArgs` 读取 `POSITION_INCREMENT_GAP`（常量值 `"positionIncrementGap"`），若存在就把整数值分别设给索引分析器与查询分析器的 `SolrAnalyzer.setPositionIncrementGap`，分析器再经 `getPositionIncrementGap` 把它交给 Lucene；自定义分析器不是 `SolrAnalyzer` 会直接抛异常。测试 schema 里 `subword` 字段类型声明 `multiValued="true" positionIncrementGap="100"`，意味着每个新值的位置从上一值末尾往后跳 100，短语查询不会跨越字段值边界误命中。

### 短语查询的构造路径

带引号的短语在 `SolrQueryParserBase` 里走 `analyzePhrase(field, stream, slop)`：它先调 `assertPhrasesSupported(field)`，再从分析器产出的词元流构造 `PhraseQuery`。多词元同位置时走 `analyzeMultiPhrase` 生成 `MultiPhraseQuery`，图查询走 `analyzeGraphPhrase`。无引号的多词文本是否自动变成短语，取决于 `TextField.getAutoGeneratePhraseQueries()` 与字段的 `autoGeneratePhraseQueries` 开关——`QueryParser` 里 `setAutoGenerateMultiTermSynonymsPhraseQuery(fieldAutoGenPhraseQueries || getAutoGeneratePhraseQueries())` 把两者合并。这一层决定「用户输入要不要按短语处理」，下一层才验证位置。

### 缺位置的字段在解析期就被拒绝

`assertPhrasesSupported` 用 `schema.getFieldOrNull(field)` 找到字段，若 `sf.omitPositions()` 或 `sf.omitTermFreqAndPositions()` 为真，就抛 `PhraseNotSupportedException`，消息明确说这个字段「indexed without positions; phrase queries are not supported」。这个检查发生在 `analyzePhrase`、`analyzeMultiPhrase`、`analyzeGraphPhrase` 三个入口，所以无论短语走哪条构造路径，缺位置的字段都在解析期失败，而不是静默返回 0 命中让人误判「没数据」。

### slop 允许有限的乱序与间隔

`SolrQueryParserBase.getFieldQuery(field, queryText, slop)` 拿到解析出的 `PhraseQuery` 后，如果它是本解析器产出的（`subQParser == null`），就取出 `getTerms()` 与 `getPositions()` 逐项重建 `PhraseQuery.Builder`，再 `builder.setSlop(slop)`。`slop` 是允许的「位置编辑距离」：词序颠倒或中间插词会消耗 slop，超出就失配。`MultiPhraseQuery` 同样可以 `setSlop`。默认 slop 为 0，要求严格按序相邻；调大 slop 是对「同义词造成位置跳变、短语失配」的一种缓解，但代价是放宽了顺序约束。

## 数据结构长什么样

### 倒排里的「词项 → (文档, 位置列表)」

带位置的倒排索引把每个词项映射到一组「文档编号 + 该文档内位置数组」。例如文档 1 的 `x_commongrams` 字段文本 `the quick and the dead man` 被切成词项后，`dead` 的条目大致是 `dead → [(1, [5]), (2, [...]), (3, [3])]`，`man → [(1, [6]), (2, [...]), (3, [4])]`。短语查询把两个词项的位置数组按文档对齐，找 `dead` 的位置 p 与 `man` 的位置是否在 p+1。图中数组段的画法正是这个结构：每个词项后面跟一组位置，位置按文档分组。短语能验证顺序，靠的就是这份随词项存下来的位置列表——只有文档编号的倒排做不到。

### TokenTrackingAttributeImpl 的位置历史数组

分析诊断路径里，`TokenTrackingAttributeImpl` 用 `basePositions` 与 `position` 两个字段维护历史：`freezeStage()` 把当前 `getPositions()` 存成 base 并把 position 归零，`getPositions()` 返回一个把当前 position 追加到 base 末尾的新数组。于是每穿过一层过滤器，词元的历史数组就多一格。`reflectWith` 把 `getPositions()` 转成 `Integer[]` 输出为 `positionHistory`。`testHandleAnalysisRequest` 里 `fox` 的历史从 `{4}` 长到 `{4,4}`、`{4,4,4}`、`{4,4,4,4}`。这个数组是排查「同义词造成位置跳变」的直接证据：同层多出的不同数字就代表位置分叉。

### positionIncrementGap 与多值边界

`SolrAnalyzer.posIncGap` 默认 0，可被 `setPositionIncrementGap(int)` 改写。字段类型声明 `positionIncrementGap="100"` 后，索引分析器与查询分析器都拿到 gap=100。多值字段的第二个值开始时，分析器在第一个词元上叠加 gap，位置从上一值的末尾跳 100。测试 schema 的 `subword`、`numericsubword`、`protectedsubword`、`textgap` 都是 `multiValued="true" positionIncrementGap="100"`——这些字段的短语查询不会把跨值的边界词误判为相邻。gap 是一个整数契约：太小会跨值误命中，太大会浪费位置空间。

### commongrams 字段的索引/查询不对称

测试 schema 里 `commongrams` 字段类型的索引链挂 `CommonGramsFilterFactory`，查询链挂 `CommonGramsQueryFilterFactory`；`commongrams_stop` 变体还带 StopFilter。索引侧为每个相邻词对额外产出组合词元（如 `the_quick`、`quick_and`），查询侧把用户短语改写成组合词元查询。`CommonGramsPhraseQueryTest` 写入 `the quick and the dead man` 后，断言 `"the quick"`, `"and the dead"`, `"the dead man"` 等短语都命中文档 1 与 2；`testCommonGramsStop` 断言单个停用词 `the`/`and`/`not`/`a` 在 stop 变体里 0 命中。这组测试说明：停用词被移除后，短语仍能靠组合词元与位置信息保持语义。

### PhraseQuery 的 terms 与 positions

`PhraseQuery` 内部是并行的 `Term[]` 与 `int[] positions` 两个数组。`SolrQueryParserBase.getFieldQuery(field, text, slop)` 重建时逐项 `builder.add(terms[i], positions[i])`，保持词项与位置一一对应。`SolrPluginUtilsTest` 里 `assertTrue(... out instanceof PhraseQuery)` 与 `((PhraseQuery) out).getTerms()[0].field()` 断言短语查询的构造结果。这份「词项数组 + 位置数组」是短语匹配的最小数据结构——比对逻辑就是在文档的位置列表里找一组位置，使各词项按对应偏移出现。

### omitPositions 对应的无位置倒排

不是所有字段都带位置。`SchemaField.omitPositions()` 或 `omitTermFreqAndPositions()` 为真时，索引不存位置信息，`assertPhrasesSupported` 会在解析期拦下短语查询。LukeRequestHandler 与 GetSegmentData 会把 schema 的 omitNorms 与段的 omitsNorms 对照检查，说明位置与词频这类「是否写入」的开关是字段级契约。想让字段支持短语，必须在 schema 里保证位置和词频没有被省略——这是建字段时就要定的取舍，事后再开要重建索引。

## 怎么实现的

### 第一步：分词器给词元累加位置

分析链跑起来时，`PositionIncrementAttribute` 随每个词元产生。`AnalysisRequestHandlerBase.analyzeTokenStream` 从 0 起累加每个词元的 `getPositionIncrement()`，把结果通过 `TokenTrackingAttribute.setActPosition` 写进词元，再 `cloneAttributes()` 存快照。这一步把「增量」变成「绝对位置」——诊断路径这样算，索引写入路径也一样。默认增量 1，于是位置连续；StopFilter 删词后下一个词元增量变大，留下空洞；同义词扩展时新词元增量 0，与前一个词元同位置。

### 第二步：位置随词项写进倒排

写索引时，字段类型用索引分析器处理文本，分析器产出的词元带着位置属性，索引写入器把「词项 → 位置」随文档编号一起写进倒排。schema 上 `positionIncrementGap` 由 `FieldType.setArgs` 解析并设进索引与查询分析器，多值字段的新值位置因此被隔开。字段若声明 `omitPositions="true"`，倒排里没有位置数组——这正是后面 `assertPhrasesSupported` 要拒绝的情况。

### 第三步：解析带引号的短语

查询解析时，带引号的多词文本被识别为短语，`SolrQueryParserBase` 调 `analyzePhrase(field, stream, slop)`。`TextField` 侧还有一条 `parseFieldQuery`，它用 `new QueryBuilder(analyzer).createPhraseQuery(field, queryText)` 直接构造短语——源码注释也承认这个方法「不知道引号」，主要供不需解析引号的场景使用。两条路径最终都落到 Lucene 的短语查询构造，都需要倒排里有位置。

### 第四步：解析期先查字段有没有位置

`analyzePhrase`、`analyzeMultiPhrase`、`analyzeGraphPhrase` 三个入口第一件事都是 `assertPhrasesSupported(field)`。它 `schema.getFieldOrNull(field)` 拿到 `SchemaField`，检查 `omitPositions()` 或 `omitTermFreqAndPositions()`，为真就抛 `PhraseNotSupportedException`。这个异常继承 `SolrException`，错误码 `BAD_REQUEST`，消息里明确字段没索引位置、不支持短语。把检查放在三个入口，避免了某条构造路径绕过校验后返回空结果。

### 第五步：多词元同位置走 MultiPhraseQuery

分析器在某个位置产出多个词元时（同义词、CommonGrams 组合词），`analyzeMultiPhrase` 生成 `MultiPhraseQuery`——它在每个位置上持有一组候选词，而不是单一词。`FieldType` 的 `getEnableGraphQueries()` 与 `QueryParser.setAutoGenerateMultiTermSynonymsPhraseQuery` 决定图查询与同义词短语的生成开关。`ExtendedDismaxQParser` 在对短语加 slop 时同样区分 `PhraseQuery` 与 `MultiPhraseQuery`，两条分支分别 `setSlop`。

### 第六步：逐个位置比对词序

查询执行阶段，`PhraseQuery` 拿每个词项在倒排里的位置列表，在目标文档里寻找一组位置：第一个词项的位置 p、第二个词项的位置 p+1、第三个 p+2……只有全部满足才算命中。这就是「按序相邻」的判定——`"\the dead man"` 要求 `dead`、`man` 的位置连续且顺序正确。slop 放宽了约束：相邻位置差超过 1 或顺序颠倒会消耗 slop 预算，预算内仍算命中。位置里那些被停用词留下的空洞不会被忽略——`"the quick"` 在原文本里位置 1、2 连续就命中；如果 `the` 被删但位置空着，`"quick red"` 仍是 2、3，不会被错误压紧。

### 第七步：位置历史解释失配

当短语莫名失配时，用分析请求看词元的 `position` 与 `positionHistory`。`TokenTrackingAttributeImpl.freezeStage()` 在每层过滤器前冻结历史，`getPositions()` 追加当前位置，于是每个词元穿过整条链的历史都被记下。`testPositionHistoryWithWDGF` 里 `12` 的历史 `{2,3}` 说明它在 WordDelimiterGraphFilter 里占了两个位置；`testCommonGrams` 里组合词 `the_quick` 的历史 `{2,1}` 说明它同时属于两个位置。这些分叉直接解释了为什么某些短语在同义词或组合词场景下匹配行为变化。

### 第八步：测试把位置行为钉成契约

`CommonGramsPhraseQueryTest` 写入三篇文档，断言 `"the quick and the dead"`、`"the quick"`、`"and the dead"` 等短语在普通变体里命中两篇、单个停用词 `the`/`and` 也命中；在 stop 变体里单个停用词 0 命中但短语仍命中。`FieldAnalysisRequestHandlerTest` 的 `TokenInfo` 断言把每个阶段的词形、起止偏移、位置、位置历史逐项固化。这些断言让「位置连续才命中、停用词留洞、同义词分叉」成为可核对的事实，而不是口头解释。

<figure class="wiki-viz" data-viz="solr-position-phrase-check-flow" data-kind="flow-chart" data-title="短语查询逐位置比对相邻词项的判定"></figure>

## 一次操作里数据怎么变

跟踪一次短语查询，从文本切词到判定命中。

| 阶段 | 数据形态 | 发生了什么 |
|---|---|---|
| 原文 | `the quick and the dead man` | 用户输入带引号短语 `"the dead man"` |
| 分词 | `the(1) quick(2) and(3) the(4) dead(5) man(6)` | 位置增量默认 1，位置逐词累加 |
| 索引侧过滤 | StopFilter 删 `the`，位置 1、4 留洞 | 剩余词元位置不变：`dead(5) man(6)` 仍连续 |
| 写倒排 | `dead → [(doc1,[5])]`、`man → [(doc1,[6])]` | 词项带位置写进倒排 |
| 解析短语 | `analyzePhrase` → `assertPhrasesSupported` | 字段有位置，通过；无位置则抛 PhraseNotSupportedException |
| 构造查询 | `PhraseQuery(terms=[dead,man], positions=[5,6])` | `builder.add(term, pos)` 逐项重建，`setSlop(0)` |
| 位置比对 | 文档 1 里 dead 在 5、man 在 6 → 连续且顺序正确 | 命中；若 man 在 4 或 7，slop=0 时失配 |
| 诊断视图 | `positionHistory` 如 `{5,5,5,5}` | 分析请求能看到每个词元穿过各层的位置轨迹 |

八个观察点。**第一，位置是累加增量**：默认每词增量 1，累加得到连续位置；增量 0 表示与前一个词同位置，增量大于 1 表示中间有空洞。**第二，删词不压紧位置**：StopFilter 删掉 `the` 后 `dead`、`man` 仍是 5、6，`"the dead man"` 里的 `dead man` 仍能按连续位置命中。**第三，位置决定顺序**：短语查询要求词项位置严格递增且相邻，乱序文本 `man is dead` 的位置顺序不对，不会命中 `"dead man"`。**第四，缺位置字段直接拒绝**：`assertPhrasesSupported` 在解析期抛异常，而不是返回 0 命中让人误判。**第五，多值字段靠 gap 隔离**：`positionIncrementGap="100"` 让第二个值的位置从上一值末尾跳开，短语不会跨越值边界。**第六，同义词与组合词造成位置分叉**：多个词元同位置走 `MultiPhraseQuery`，位置历史里出现重复或分叉值。**第七，slop 是放宽手段**：词序颠倒或中间插词消耗 slop 预算，调大 slop 能缓解位置跳变导致的失配，但牺牲了严格顺序。**第八，诊断路径与索引路径同构**：`AnalysisRequestHandlerBase` 算位置的方式与写索引时一致，所以分析请求的 `position` 就是查询要用的位置。

把这条链和前面几页串起来：f15 的 TokenizerChain 三级管线产出词元，f20 的停用词过滤删词留洞——这些机制产出的 `PositionIncrementAttribute` 就是本页短语查询消费的输入。分析请求（f23）则是把这条位置链当场展示出来的观测窗口。

## 关键取舍

**源码事实**：`PositionIncrementAttribute` 的增量累加成位置；`FieldType.setArgs` 把 `positionIncrementGap` 设进索引与查询分析器；`SolrQueryParserBase.analyzePhrase` 先 `assertPhrasesSupported` 再构造短语；`getFieldQuery(field,text,slop)` 重建 `PhraseQuery` 并 `setSlop`；`TokenTrackingAttributeImpl` 用 `basePositions` 与 `position` 记录位置历史。

**架构推论**：把位置随词项存进倒排，换来的是短语、邻近、高亮这类「依赖词序」的能力。代价是索引体积与写入成本上升——每个词项都要存一份位置数组。对纯关键词检索的字段，`omitPositions="true"` 可以省下这份开销，但也就永久放弃了短语查询。这是「查询能力换存储」的取舍。

**取舍点**：删除词元时保留位置空洞 vs 压紧位置。保留空洞让带停用词的短语仍能按原始语序匹配（StopFilter 的行为），代价是位置数组里出现间隙；压紧位置省空间，但 `"the quick"` 会错误匹配原文里相邻的任意两词。Solr 选择保留空洞，把语义正确性放在前面。

**取舍点**：slop 的默认 0 vs 调大。默认严格相邻，召回低但精度高；调大 slop 能容忍同义词与组合词造成的位置跳变，提升召回，但会引入乱序匹配。slop 是精度与召回之间的旋钮，不是「修 bug」的开关。

**取舍点**：`MultiPhraseQuery` 的多候选位置。同义词扩展让一个位置有多个词元，用一组候选词替代单一词项，保住了「每个位置选一个词按顺序比对」的框架，代价是查询构造更复杂、执行时要遍历候选组合。

**架构推论**：`assertPhrasesSupported` 把约束校验放在解析入口而不是执行期，是「早失败」原则的体现。agent 设计查询能力时，若某字段缺少支撑某类查询的数据结构，应在解析期就明确拒绝并说明原因，而不是返回空结果让调用方以为是「没数据」。

## 边界与常见误解

- **以为位置就是字符偏移**：其实位置是 `PositionIncrementAttribute` 的累加结果；字符偏移来自 `OffsetAttribute`，分析请求里分别输出为 `position` 与 `start`/`end`，两者不是一回事。
- **以为停用词被删后位置会压紧**：其实 StopFilter 删词元但留下位置空洞，`quick` 仍是位置 2、`fox` 仍是 4；压紧会破坏带停用词短语的语序。
- **以为同义词扩展后位置连续**：其实同义词词元增量常为 0，与前一个词元同位置；`positionHistory` 里会出现重复值或 `{2,3}` 这样的分叉。
- **以为短语查不到一定是没数据**：其实字段若 `omitPositions="true"` 或 `omitTermFreqAndPositions()="true"`，`assertPhrasesSupported` 会在解析期抛 `PhraseNotSupportedException`，根本没到执行阶段。
- **以为多值字段的词元位置会从 1 重来**：其实 `positionIncrementGap="100"` 让新值的位置跳到上一值末尾之后，短语不会跨值边界误命中；gap=0 的多值字段才有跨值风险。
- **以为 slop 能修复所有失配**：其实 slop 只是允许有限的乱序与间隔，超预算仍失配；同义词造成的大幅位置跳变要靠 `MultiPhraseQuery` 或调整分析链，而不是无限调大 slop。
- **以为 `parseFieldQuery` 会识别引号**：其实源码注释明确它「不知道引号」，只是用 `QueryBuilder.createPhraseQuery` 直接构造；带引号短语的解析走 `SolrQueryParserBase` 的 `analyzePhrase` 路径。
- **以为位置历史是索引里存的位置**：其实 `positionHistory` 是分析诊断路径 `TokenTrackingAttributeImpl` 记录的逐层轨迹，每穿过一层过滤器多一格；索引里存的是最终位置数组，不是这份逐层历史。

<figure class="wiki-viz" data-viz="solr-position-gap-boundary" data-kind="array-segments" data-title="多值字段 positionIncrementGap 造成的位置跳变"></figure>

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/parser/SolrQueryParserBase.java` | `assertPhrasesSupported` / `analyzePhrase` / `getFieldQuery` / `setSlop` | 校验位置、构造短语、设置 slop |
| `solr/core/src/java/org/apache/solr/analysis/SolrAnalyzer.java` | `setPositionIncrementGap` / `getPositionIncrementGap` / `posIncGap` | 承载多值字段的位置间隔 |
| `solr/core/src/java/org/apache/solr/schema/FieldType.java` | `POSITION_INCREMENT_GAP` / `setArgs` | 把 gap 设进索引与查询分析器 |
| `solr/core/src/java/org/apache/solr/schema/TextField.java` | `createPhraseQuery` / `getAutoGeneratePhraseQueries` | 短语构造与自动短语开关 |
| `solr/core/src/java/org/apache/solr/handler/AnalysisRequestHandlerBase.java` | `TokenTrackingAttributeImpl` / `setActPosition` / `freezeStage` | 诊断路径的位置累加与位置历史 |
| `solr/core/src/test/org/apache/solr/analysis/CommonGramsPhraseQueryTest.java` | `testCommonGrams` / `testCommonGramsStop` | 固化组合词与停用词下的短语行为 |
| `solr/core/src/test-files/solr/collection1/conf/schema.xml` | `commongrams` / `positionIncrementGap` / `subword` | 位置间隔与组合词字段声明样本 |

## 参考

- [Apache Solr 源码仓库](https://github.com/apache/solr)
- [Solr 参考指南：分析器、分词器与过滤器](https://solr.apache.org/guide/solr/latest/indexing-guide/analyzers.html)
- [Lucene PhraseQuery 文档](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/search/PhraseQuery.html)
- [Lucene PositionIncrementAttribute 文档](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/analysis/tokenattributes/PositionIncrementAttribute.html)

## 与主核 / AI 的关系

对照主核 `engine/db/`：主核的全文检索若只存词项不存位置，就只能做布尔匹配，无法验证词序；Solr 在倒排里多存一份位置数组，换来短语、邻近、高亮这类顺序敏感的能力。

**其一，位置是一种「为查询能力预付费」的索引结构。** 写索引时多存位置数组，查询时才能验证顺序；字段若不需要短语，`omitPositions` 可以省下这份成本。agent 设计索引时，也应按「将来要做哪些查询」决定写入时存哪些附加结构，而不是查询时再补算。

**其二，删除比插入更需要小心。** StopFilter 删词留洞而不是压紧位置，保证了语序语义；压紧虽然省空间，却会制造错误的相邻关系。agent 做数据裁剪、去重、压缩时，同样要问「删掉这一段后，剩下的相对关系还成立吗？」——很多时候留一个空洞比重排更安全。

**其三，约束校验要在入口做。** `assertPhrasesSupported` 在解析期就拒绝无位置字段的短语查询，给出明确原因，而不是返回空结果。agent 的工具与接口也应在入口校验「当前数据是否支撑这个操作」，让失败可解释。

**其四，可观测性验证机制。** `positionHistory` 把词元穿过每层过滤器的位置轨迹记下来，让「同义词造成位置跳变」从猜测变成可核对的事实。agent 处理多阶段变换时，保留每一步的中间态，是定位诡异行为最有效的手段——尤其是当变换会改变元素相对位置时。
