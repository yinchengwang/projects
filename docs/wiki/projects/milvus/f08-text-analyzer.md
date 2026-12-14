---
project: milvus
feature: text-analyzer
title: 文本字段与分析器：分词、短语与全文检索地基
page_type: feature
schema_version: 2
refs:
  - path: internal/rootcoord/create_collection_task.go
    symbols: [validateAnalyzer, collectAnalyzerInfos, validateMultiAnalyzerParams]
  - path: pkg/util/typeutil/field_schema.go
    symbols: [IsTextMatchEnabled, EnableAnalyzer, GetMultiAnalyzerParams, HasAnalyzerParams, CreateFieldSchemaHelper]
  - path: internal/util/analyzer/analyzer.go
    symbols: [NewAnalyzer, ValidateAnalyzer, BuildExtraResourceInfo]
  - path: internal/util/analyzer/run.go
    symbols: [Run, RunWithAnalyzer]
  - path: internal/core/src/common/FieldMeta.cpp
    symbols: [ParseTokenizerParams, enable_match, enable_analyzer]
  - path: internal/core/src/index/scalar/text/TextIndexBuilder.cpp
    symbols: [ParseBuildParams, TextIndexBuilder, AddBatch, Finish]
  - path: internal/core/src/index/scalar/text/TextIndexReader.cpp
    symbols: [MatchQuery, PhraseMatchQuery]
---

# 文本字段与分析器：分词、短语与全文检索地基

## 先讲个场景

你给一批文章建了一个集合，字段有标题、正文和一个语义向量。现在产品提出两个需求：一是用户搜「分布式数据库」时，正文里出现过这个词的文章都要命中，哪怕没有语义向量；二是用户搜一个完整短语「向量检索系统」时，只有三个词紧挨着按这个顺序出现的文章才算命中，散落在全文各处的三个词不算。

你会发现这件事不能靠向量解决。向量把一段文本压成一个稠密点，它回答的是「语义像不像」，而这里要回答的是「词在不在、按顺序在不在」。Milvus 的做法是让你在字符串字段上挂一个分析器：建集时给字段设置 `enable_analyzer`、`enable_match` 和 `analyzer_params`，写入时这段文字会被切成一串词项，交给一个文本索引维护「词项到文档」的倒排结构；查询时 `text_match` 走匹配打分，`phrase_match` 走位置校验加 slop 约束。

真正让人困惑的是这套机制的"契约感"。分析器的参数并不写在索引创建的那一刻，而是**写死在字段的类型参数里**——`enable_analyzer` 决定字段要不要走这条路，`analyzer_params` 决定怎么切词，`enable_match` 决定能不能对外提供匹配查询。RootCoord 在建集时就检查这三者的组合是否自洽，C++ 侧在建文本索引时再从同一份类型参数里把 `analyzer_params` 读出来注册给 Tantivy。也就是说：**同一份字段声明，被 Go 侧的校验、运行时的分词服务和 C++ 侧的索引构建三方共享**。改了分析器参数，等于换了切词规则，旧索引里的词项就不对了——这就是为什么换分析器必须重建索引，而不是改个配置就能生效。

这一页沿"字段声明 → 建集校验 → 分词服务 → 索引构建 → 查询分派"把这条链走完，并在每一步指出"哪些参数真正决定了行为，哪些只是默认值"。

## 一句话职责

文本字段与分析器把字符串列变成可被全文检索的列：字段类型参数里的 `enable_analyzer` 打开分析路径、`analyzer_params` 指定切词规则、`enable_match` 或 BM25 函数输入身份把它激活；RootCoord 的 `validateAnalyzer` 在建集时校验这些组合；运行时由 `NewAnalyzer` / `RunWithAnalyzer` 把文本切成带位置与哈希的词项；C++ 侧 `TextIndexBuilder` 按同一份分析器参数把每行的词项写进 Tantivy，读者侧再由 `MatchQuery` 与 `PhraseMatchQuery` 分别走匹配与短语位置校验。

## 机制是什么

### 它解决什么

**第一，把字符串从"精确比较的对象"扩展成"可切词的文档"。** 普通 `VarChar` 字段只能做等值、前缀、正则这类比较；一旦字段带上 `enable_analyzer=true`，它就有了第二重身份——一段待分析的文本。Go 侧的 `FieldSchemaHelper.EnableAnalyzer` 要求字段是字符串类型且类型参数里 `enable_analyzer` 能解析成 true；C++ 侧的 `FieldMeta::enable_analyzer` 从 `string_info_` 里读同一个开关。两个判断条件刻意保持一致：**不是字符串就不读，没打开就不读**。

**第二，把分析器的合法性提前到建集。** `validateAnalyzer` 在建集时就把三种非法组合挡掉：字段开了 `enable_match` 或作为 BM25 函数输入，却没开 `enable_analyzer`；多分析器参数与 `enable_match` 同时出现；多分析器参数与单分析器参数同时出现。这些组合如果留到写入时才发现，意味着已经切错了一大批文本。把闸门放在建集，是这套机制最核心的工程选择。

**第三，让单分析器和多分析器共存。** 大多数字段一个 `analyzer_params` 就够；但同一列里混着多语言文本时，用户可能希望按某个字段的值选不同分析器。多分析器的参数是 `multi_analyzer_params`，`validateMultiAnalyzerParams` 会把它解析成一个按名字索引的分析器表，并强制要求其中有一个叫 `default` 的分析器兜底那些"值没匹配上任何名字"的行。

### 它不解决什么

- **不生成词向量。** 分析器输出的是词项，不是稠密嵌入；语义向量仍由独立的向量字段承载。
- **不替你训练词表或下载词典。** 分析器参数里的 tokenizer 配置和额外资源由调用方给；`BuildExtraResourceInfo` 只负责把文件资源信息拼成 CGo 能用的字符串。
- **不做查询改写。** `text_match` 的 `minimum_should_match` 和 `phrase_match` 的 slop 由表达式层传下来，分析器只负责把查询串切成词项。
- **不保证跨分析器兼容。** 换分析器参数后，旧索引里的词项是按旧规则切的，必须重建。
- **不处理 null 行的文本分析。** C++ 的 `AddBatch` 对 validity 为假的行写入空数组并记下 `null_offsets_`，不调用正常的分词路径。

### 上下游是谁

- **上游**：客户端在 `FieldSchema.type_params` 里写 `enable_analyzer` / `enable_match` / `analyzer_params` / `multi_analyzer_params`；表达式层产出 `text_match` 与 `phrase_match` 语法树。
- **下游**：`RunAnalyzer` / `ValidateAnalyzer` RPC 把文本交给分析器服务；`TextIndexBuilder` 把分词结果写进文本索引；`TextIndexReader` 对外提供匹配与短语查询。
- **邻居**：BM25 函数字段——`validateAnalyzer` 里 `IsBm25FunctionInputField` 的判断说明，作为 BM25 输入的字符串字段同样必须打开分析器。

<figure class="wiki-viz" data-viz="milvus-analyzer-text-terms" data-kind="graph-relate" data-title="文本列到分析器到词项集合的指向关系"></figure>

## 数据结构长什么样

### 字段类型参数里的三把钥匙

`pkg/util/typeutil/field_schema.go` 的 `FieldSchemaHelper` 把 `type_params` 包装成键值对助手，四个方法各看一把钥匙：

| 方法 | 读取的键 | 判定 |
|---|---|---|
| `EnableAnalyzer` | `enable_analyzer` | 字符串类型且值能按 bool 解析为真 |
| `IsTextMatchEnabled` | `enable_match` | 字符串类型，重复键取最后一个，解析为真才成立 |
| `GetMultiAnalyzerParams` | `multi_analyzer_params` | 仅在 `EnableAnalyzer` 为真时才返回，否则空串 |
| `HasAnalyzerParams` | `analyzer_params` | 只判键存在，不解析内容 |

`IsTextMatchEnabled` 有一个容易看漏的细节：它**从后往前**遍历 `type_params`，遇到 `enable_match` 就立即返回解析结果。源码注释写明理由是"重复键按参数映射的语义取最后一个值"。这与"重复键一定非法"的直觉不同——建集校验里另有 `CheckDupKvPairs` 负责去重，但这个函数本身选择的是"最后一个生效"。

### 分析器结果的形状

`internal/util/analyzer/run.go` 的 `RunWithAnalyzer` 对每段文本建一个 `TokenStream`，用 `Advance()` 推进，每次取一个 `AnalyzerToken`。`withDetail` 为真时取 `stream.DetailedToken()`——带偏移量等细节；为假时只取 `stream.Token()` 的字符串。`withHash` 为真时再调 `typeutil.HashString2LessUint32` 给词项算一个 uint32 哈希。结果按输入文本的下标一一对应地放进 `[]*milvuspb.AnalyzerResult`，每个 result 的 `Tokens` 数组保持词项在原文中的顺序。

**顺序是被保留的**，这一点对短语查询至关重要：`phrase_match` 要判断的不只是"几个词都出现"，而是"按什么顺序、隔了多远出现"。如果分析器只输出一个无序词集合，位置校验就无从谈起。

### C++ 侧的构建参数

`TextIndexBuildParams`（`internal/core/src/index/scalar/text/TextIndexBuilder.h`）里与文本语义直接相关的字段是：`analyzer_name` 默认 `"milvus_tokenizer"`，`analyzer_params` 默认 `"{}"`，`analyzer_extra_info` 默认为空。`ParseBuildParams` 用 `ReadStringParam` 从构建参数里取这些值，取不到就用默认。`NormalizeAndValidate` 要求 `analyzer_name` 非空——这是构建期唯一的硬校验。

C++ 侧读字段类型参数的入口在 `FieldMeta.cpp`：`ParseTokenizerParams` 在 `analyzer_params` 缺失时返回 `"{}"`，与 C++ 构建参数的默认值一致。**两处默认值都是空 JSON 对象**，意思是"用分析器内置的标准切词规则"。

### 文本索引的数据形态

`TextIndexBuilder::AddBatch` 每处理一行就调用一次 Tantivy writer 的 `add_data`，参数是这段文本和一个行偏移；null 行改走 `add_array_data` 传空数组，并把偏移记进 `null_offsets_`。`Finish` 先断言累计行数与声明一致，再调 `finish()` 提交、`reload()` 打开读视图，随后 `register_tokenizer` 把分析器名字与参数注册给读者——**这一步保证查询时用同一套规则切词**。最后产出 `TextIndexArtifact`，里面带着目录、engine、null 偏移、行数与负载字节数。

读者侧 `TextIndexReader` 继承 `ITextMatchReader`，对外暴露三个方法：`MatchQuery(query, min_should_match)`、`PhraseMatchQuery(query, slop)`、`FuzzyMatchQuery(query, max_edit_distance)`。三者都先按索引行数构造一个 `TargetBitmap`，再让 engine 把命中写进去。

<figure class="wiki-viz" data-viz="milvus-analyzer-add-token" data-kind="step-machine" data-title="写入时逐行切词并推进词项写入的四个步骤"></figure>

## 怎么实现的

### 第一步：字段声明的入口与默认值

用户在字符串字段上打开文本能力，落地的是 `FieldSchema.type_params` 里的三组键值对：`enable_analyzer` 决定是否走分析路径，`analyzer_params` 是一个 JSON 字符串描述切词器，`enable_match` 决定字段能否对外提供 `text_match` 查询。此外还有可选的 `multi_analyzer_params` 和给 BM25 函数字段用的函数声明。

Go 侧不解析 `analyzer_params` 的内容——它把 JSON 原样当作字符串保存。`FieldSchemaHelper` 只检查键在不在、`enable_analyzer` 能不能按 bool 解析。**内容合法性交给下游的分析器组件**：`NewAnalyzer` 在真正创建分词器时才会因为参数不合法而报错。这个分工让建集校验保持轻量，也让分析器可以独立演进，代价是"参数写错"要等到 `RunAnalyzer` 或建索引时才暴露。

`client/entity/field.go` 的 `WithEnableAnalyzer` / `WithAnalyzerParams` / `WithEnableMatch` 是 SDK 侧写这些类型参数的便捷方法。可以看到 `analyzer_params` 在 SDK 里被 JSON 序列化成字符串，这解释了为什么服务端读到的是一个字符串而不是结构化对象。

### 第二步：建集时 validateAnalyzer 的三道判定

RootCoord 的 `collectAnalyzerInfos` 遍历集合的所有字段，逐个调用 `validateAnalyzer`，把合法的分析器信息收进一个 `[]*querypb.AnalyzerInfo`。对每个字段，函数按下面的顺序判定：

先算 `active`。`IsTextMatchEnabled(fieldSchema)` 为真，或者这个字段是某个 BM25 函数的输入字段（`IsBm25FunctionInputField`），都算 active。**BM25 与 text_match 共用同一条分析路径**——这是理解这段代码的钥匙：BM25 需要从文本里算词频，自然也要求先把文本切开。

第一道判定：`active` 为真但 `EnableAnalyzer()` 为假，直接返回错误，提示"字段打开了 enable_match 或是 BM25 函数输入，就必须同时打开 enable_analyzer"。这条把"想用文本能力却忘了打开分析器"的用户错误挡在最便宜的地方。

第二道判定：`EnableAnalyzer()` 为假，直接返回 nil——没开分析器的字段连后面的参数检查都不用做，参数被忽略。源码注释写得很清楚："Analyzer params are ignored while analyzer is disabled."

第三道判定：`GetMultiAnalyzerParams()` 返回了值，说明这是多分析器字段。此时若 `matchEnabled` 为真就报错，因为多分析器当前只支持 BM25；若同时存在单分析器参数（`HasAnalyzerParams()` 为真）也报错，因为两套规则不能并存。通过后转给 `validateMultiAnalyzerParams`。

### 第三步：多分析器表的解析与 default 兜底

`validateMultiAnalyzerParams` 先检查参数里有没有 `analyzers`，没有就报"multi analyzer params must set analyzers"。接着把 `analyzers` 这段 JSON 反序列化成一个名字到参数对象的 map，遍历每个名字，往 `analyzerInfos` 里追加一条 `querypb.AnalyzerInfo{Name, Field, Params}`——名字、字段名和该分析器的参数字符串。

最后一步是强制检查存在名为 `default` 的分析器，否则报"multi analyzer must set default analyzer for all unknown value"。这个约束来自多分析器的运行语义：写入时每行先按某个字段的值去匹配分析器名字，匹配不上的行必须有一条兜底规则，否则那部分文本就无法处理。把 `default` 的存在性放在建集校验，等于提前保证"每一行都能找到分析器"。

注意这里产出的是 `AnalyzerInfo` 列表而不是直接创建分词器。建集阶段只做**参数合法性与组合自洽性**的检查，真正的分析器实例要到查询或建索引时才创建。

### 第四步：运行时创建分析器并把资源信息拼进去

`internal/util/analyzer/analyzer.go` 是一层很薄的转发：类型别名 `Analyzer` 与 `TokenStream` 指向 `interfaces` 包，`NewAnalyzer(param, extraInfo)`、`ValidateAnalyzer`、`UpdateGlobalResourceInfo`、`BuildExtraResourceInfo`、`InitOptions` 各自转发到 `canalyzer` 包。真正的分词实现在 CGo 绑定的原生库里，Go 侧只维护接口。

`extraInfo` 参数是理解自定义词典的关键。分析器可能需要额外的文件资源（同义词表、自定义词典），`BuildExtraResourceInfo(storage, resources)` 把这些资源信息拼成一个字符串，作为 `extraInfo` 传给 `NewAnalyzer`。查询节点的 `RunAnalyzer` 处理调用时传的是空串（本地没有额外资源），流式节点则传 `resources.ExtraInfo()`——**同一份分析器参数在不同节点上可能搭配不同的资源信息**，这就是资源信息需要单独作为参数的原因。

### 第五步：Run 与 RunWithAnalyzer 的职责切分

`Run` 是一个"请求局部"的便利函数：它先检查 context 是否已取消，再调 `NewAnalyzer` 创建分词器，`defer tokenizer.Destroy()` 保证请求结束释放原生资源，最后调 `RunWithAnalyzer` 并返回结果。

`RunWithAnalyzer` 则是给"调用方自己持有分析器、连续处理多批文本"的场景用的。它遍历文本数组，每段文本建一个 token stream，循环 `Advance()` 取词项，处理完 `stream.Destroy()`。循环开头也检查 `ctx.Err()`——**一批文本处理到一半被取消时会立刻返回**，不会把剩余文本跑完。

`withDetail` 与 `withHash` 两个布尔量控制输出详细程度：前者决定是否取带位置的详细 token，后者决定是否给每个 token 算哈希。短语查询需要位置信息，所以相关的调用会打开 `withDetail`；词项哈希则用于快速比较词项是否相同，避免反复做字符串比较。

### 第六步：分析器结果如何进入文本索引

`TextIndexBuilder` 的构造函数把分析器名字、参数和额外资源一起传给 Tantivy writer 的构造，同时设定线程数与内存预算。源码注释解释了一个反直觉的选择：构建模式的内存预算故意设得很大，因为每次内存预算触发的 flush 都会多出一个 Tantivy segment，且构建模式关掉了后台合并，预算太小会让索引由一堆小 segment 组成。

`AddBatch` 是真正把文本喂给索引的地方。它遍历一批字符串值，逐行检查 validity：valid 的行把字符串拷进 scratch，调 `add_data(&scratch, 1, offset)`；invalid 的行调 `add_array_data(&empty, 0, offset)` 并把偏移记入 `null_offsets_`。每处理一行 `count_` 加一。这里**没有显式的"分词"调用**——切词发生在 writer 内部，由构造时注册的分析器完成。这也是为什么换分析器参数必须重建索引：词项是写索引那一刻按当时的分析器切出来的。

`Build` 把所有批次喂完再调 `Finish`；`Finish` 先断言行数一致，然后 `finish()` 提交、`reload()` 打开读视图、`set_analyzer_extra_info` 与 `register_tokenizer` 把分析器配置注册给读者，最后核对 Tantivy 暴露的行数与累计行数一致，产出 `TextIndexArtifact`。`register_tokenizer` 放在 `reload` 之后，说明读者打开索引之后才补上分析器注册——**查询路径与写入路径用的是同一个分析器名字和参数**，这是短语位置校验能成立的前提。

### 第七步：查询分派——RequiredReader 与能力表

表达式层把 `text_match` 与 `phrase_match` 解析成 `OpType::TextMatch` 与 `OpType::PhraseMatch`。`internal/core/src/common/Types.h` 里的 `OpTypeName` 把这两个枚举值映射成字符串名字。`IndexPathSelection.h` 定义了 `RequiredReader` 枚举，其中 `TextMatch` 对应 `ITextMatchReader`；`IndexCapability` 判定函数对 `RequiredReader::TextMatch` 返回 `caps.text_match`——**只有具备文本匹配能力的索引才会被选中**。这一步是索引路径选择的分叉点：选上了文本索引就走倒排，选不上就只能回退到标量扫描。

### 第八步：MatchQuery 走词项匹配

`TextIndexReader::MatchQuery(query, min_should_match)` 按索引行数构造 `TargetBitmap`，调用 engine 的 `match_query`，把查询串、`minimum_should_match` 参数和 bitmap 一起传进去。engine 内部用注册的分析器把查询串切成词项，找出满足"至少匹配这么多个词项"的文档。**这里的判定单位是词项集合**，词序不参与——"分布式 数据库"和"数据库 分布式"在这个路径下命中同样的文档。

`minimum_should_match` 参数是查询表达式给出的，不是分析器的一部分。分析器的职责到"把查询串切成词项"为止，匹配阈值由查询语义决定。

### 第九步：PhraseMatchQuery 走位置校验

`TextIndexReader::PhraseMatchQuery(query, slop)` 同样构造 bitmap，但调用的是 engine 的 `phrase_match_query`，传入 `slop`。短语匹配不仅要求所有词项都出现，还要求它们按查询里的顺序出现、相邻词之间的距离不超过 slop。`phrase_match` 的第三参数就是 slop；表达式层有专门的校验，slop 取值不合法会报错"Slop ... is invalid in phrase match query"。

**位置信息从哪来？** 从分析器输出的详细 token 里来——`RunWithAnalyzer` 在 `withDetail` 为真时取 `DetailedToken()`，那里面带偏移量。写索引时这些位置与词项一起被 Tantivy 记录，查询时才能做"第 i 个词在第 j 个位置附近"的判断。如果分析器只输出词项字符串而不输出位置，短语查询就退化成普通的集合匹配。

### 第十步：ComputePhraseMatchSlop 的独立路径

`segcore/phrase_match_c.cpp` 暴露了一个 CGo 入口 `compute_phrase_match_slop_c(params, query, data, slop)`，它转发到 Tantivy 绑定的 `compute_phrase_match_slop`。Proxy 的 `ComputePhraseMatchSlop` RPC 用它回答"给定查询串和一段文本，最小需要多少 slop 才能匹配"——这给用户调参提供了依据，而不是靠猜。

这条路径不经过索引 reader，是直接对一段文本算的。它与 `phrase_match` 查询共用同一个分析器参数，因此结果与实际查询一致。

### 第十一步：BM25 函数字段的联动

`validateAnalyzer` 把"作为 BM25 函数输入字段"当作与 `enable_match` 等价的 active 条件。BM25 是一种基于词频的稀疏打分：`milvusclient` 的 `NewAddFieldOption` 里明确要求 BM25 函数的输出字段必须是 `SparseFloatVector`。于是同一段文本有两条产出：经分析器切成词项后，一条进文本索引供 `text_match` / `phrase_match` 用，另一条按 BM25 规则算成稀疏向量供向量检索用。**两者共享同一次分析**，这也是为什么 BM25 输入字段必须开 `enable_analyzer`。

### 第十二步：为什么改分析器必须重建索引

把前面几步串起来看，结论就很清楚了：分析器参数在建集时写进字段类型参数，写入时由 Tantivy writer 按这些参数切词并建立词项到文档的映射，查询时再用同一份参数把查询串切成词项。索引文件里存的是**词项本身**，不是"以后用某个分析器重新切一遍原文"的指令。一旦改了 `analyzer_params`，新查询切出来的词项集合就与旧索引里的对不上，命中会错。

所以这套机制没有"原地改分析器"的接口。要换切词规则，只能新建集合、重新写入、重建索引。这是把分析器放在字段声明里而不是索引参数里的直接后果——**字段声明是建集时定死的契约，索引是这份契约的产物**。

把上面十二步连起来看，分析器的稳定性其实由三处一致共同支撑：建集时 `validateAnalyzer` 确认开关组合自洽，写入时 Tantivy writer 按这份参数切词，查询时读者又用同一份参数切查询串。任何一处用了不同的参数，词项就无法对齐。这也是为什么 `TextIndexBuilder::Finish` 要在 `reload` 之后再次 `register_tokenizer`——它确保读者拿到的分析器与写者用的是同一份配置。三处一致缺一不可，而它们都指向同一份字段类型参数，这正是"把分析器写进 schema"这个设计选择带来的强约束。

## 一次操作里数据怎么变

走一次完整链路：用户建一个带文本字段的集合，写入两行，再分别做单字查询和短语查询。

1. **建集声明**：字段 `body` 是 `VarChar`，`type_params` 里有 `enable_analyzer=true`、`enable_match=true`、`analyzer_params={"tokenizer":"standard"}`。
2. **RootCoord 校验**：`collectAnalyzerInfos` 遍历到 `body`，`validateAnalyzer` 算 `active=true`，`EnableAnalyzer()` 为真，第一道过；没有多分析器参数，第三道过；把 `analyzer_params` 字符串包成一条 `AnalyzerInfo{Field:"body", Params:...}`，收进列表。
3. **C++ 侧解析**：`FieldMeta::ParseTokenizerParams` 从类型参数里读出 `{"tokenizer":"standard"}`；建索引时 `ParseBuildParams` 把同样的字符串放进 `TextIndexBuildParams.analyzer_params`。
4. **写入第一行**：`AddBatch` 检查 validity 为真，把 `"向量检索系统"` 拷进 scratch，调 `add_data(&scratch, 1, 0)`，Tantivy writer 用注册好的分析器把它切成词项，连同位置写进索引，`count_` 变 1。
5. **写入第二行**：`"分布式数据库的向量检索"` 走同样路径，落在偏移 1，`count_` 变 2。词项"向量"与"检索"在两行里都出现——**这是词项集合随写入单调增长的具体表现**。
6. **Finish**：断言 `count_ == 2`，`finish()` 提交，`reload()` 打开读视图，注册 tokenizer，产出 `TextIndexArtifact`。
7. **单字查询**：`text_match(body, "向量", minimum_should_match=1)` 解析为 `OpType::TextMatch`，选中具备 `text_match` 能力的文本索引，`MatchQuery` 调 `match_query`，两行都命中。
8. **短语查询**：`phrase_match(body, "向量检索系统", 0)` 解析为 `OpType::PhraseMatch`，`PhraseMatchQuery` 调 `phrase_match_query` 并传 slop=0；只有第一行三个词紧邻且顺序一致才命中，第二行虽有"向量"与"检索"但没有"系统"、顺序也不满足，不命中。

这里有一个值得停下来的观察点：**第 7 步和第 8 步用的是同一个索引、同一份分析器参数，差别只在 reader 方法**。单字路径比词项集合，短语路径比词项加位置。所以"短语命中比单字更严"不是一句口号，而是两条不同的 engine 调用。

另一个观察点是 count_ 与 null_offsets_ 的配合。假如第二行是 null，`AddBatch` 会调 `add_array_data` 传空串并记下偏移 1，而不是喂一段空文本给分析器。这样 null 行在索引里仍占一个行坐标（bitmap 长度与索引行数一致），但不含任何词项，查询自然不会命中它。换句话说，**词项表只随有效文本增长，行数却随每一行增长**，两者通过偏移坐标对齐，而不是通过数组下标一一对应。

把这两条观察合起来看，就能回答开头那个产品需求为什么必须走分析器：单字查询要的是"词在不在"，所以只比词项集合；短语查询要的是"词按什么顺序、隔多远在"，所以必须比位置。两者都建立在"写入时已经按固定分析器把文本切成带位置词项"这个前提上，而这份分析器参数由建集时的字段声明锁定。任何试图跳过分析器、直接对原文做字符串包含判断的做法，都拿不到位置信息，也就无法支持短语语义。

<figure class="wiki-viz" data-viz="milvus-analyzer-phrase-fork" data-kind="flow-chart" data-title="text_match 与 phrase_match 在 reader 层的路径分叉"></figure>

## 关键取舍

**分析器参数放字段声明而不是索引参数。** 好处是所有节点从同一份 schema 就能知道该用什么规则切词，无需在每次建索引时重复传参；代价是参数一旦写死就改不了，换切词规则必须重建集合。这是"契约前置"的典型交换。

**建集只校验组合、不解析参数内容。** `validateAnalyzer` 检查开关组合与互斥关系，但把 JSON 内容交给下游分析器解析。好处是建集路径轻、分析器可独立演进；代价是参数写错要到 `RunAnalyzer` 或建索引时才报错。

**匹配与短语共用索引、分两条 reader 路径。** 一份文本索引同时支持词项匹配与位置校验，省掉两套索引；代价是索引必须保留位置信息，且查询时要根据语义选对 reader 方法。

**多分析器只允许 BM25、且必须有 default。** 限制住了复杂度，让"按字段值选分析器"只有一个明确用途；代价是 text_match 字段不能用多分析器，灵活性受限。

**extraInfo 独立成参数。** 分析器参数与文件资源信息分开传，让同一段参数能在不同节点搭配不同资源；代价是调用方必须记得把资源信息带上，否则自定义词典不生效。

## 边界与常见误解

**误解一：以为开了 `enable_analyzer` 就能做 `text_match`。** 还要开 `enable_match`（或者是 BM25 函数输入字段）。`validateAnalyzer` 里 `active` 为真却没开分析器会报错，反过来"开了分析器但没开 match"则字段只是被分析，不对外提供匹配查询。

**误解二：以为 `analyzer_params` 在建集时就被校验内容。** 没有。`FieldSchemaHelper` 只检查键的存在与开关的 bool 解析，JSON 内容由运行时 `NewAnalyzer` 解析。建集时参数写错，错误会推迟到查询或建索引时出现。

**误解三：以为多分析器可以随便搭配。** 两个硬约束：多分析器与 `enable_match` 互斥，且必须有一个名为 `default` 的分析器兜底未匹配的行。

**误解四：以为 `text_match` 和 `phrase_match` 是同一套判定。** 不是。前者调 `match_query` 比词项集合与阈值，后者调 `phrase_match_query` 比词项顺序与位置距离（slop）。短语严格依赖分析器输出的详细 token 里的位置信息。

**误解五：以为 null 行会被当成空文本分析。** `AddBatch` 对 validity 为假的行走 `add_array_data` 传空数组，并记入 `null_offsets_`，不进入正常分词路径。

**误解六：以为改分析器参数能原地生效。** 索引里存的是按旧规则切出的词项，不是原文加"以后怎么切"的指令。换参数必须重建索引。

**误解七：以为 BM25 与文本检索是两套独立分析。** 它们共用一次分析：`validateAnalyzer` 把 BM25 输入字段等同于 `enable_match` 字段处理，两者都要求开 `enable_analyzer`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/rootcoord/create_collection_task.go` | `validateAnalyzer` / `collectAnalyzerInfos` | 建集时校验分析器开关组合并收集 AnalyzerInfo |
| `internal/rootcoord/create_collection_task.go` | `validateMultiAnalyzerParams` | 解析多分析器表并检查 default 兜底 |
| `pkg/util/typeutil/field_schema.go` | `EnableAnalyzer` / `IsTextMatchEnabled` | 从类型参数读分析器与匹配开关 |
| `pkg/util/typeutil/field_schema.go` | `GetMultiAnalyzerParams` / `HasAnalyzerParams` | 多分析器与单分析器的互斥判定 |
| `internal/util/analyzer/analyzer.go` | `NewAnalyzer` / `BuildExtraResourceInfo` | 创建分词器与拼接额外资源信息 |
| `internal/util/analyzer/run.go` | `Run` / `RunWithAnalyzer` | 请求局部与调用方持有两种分词执行路径 |
| `internal/core/src/common/FieldMeta.cpp` | `ParseTokenizerParams` / `enable_analyzer` | C++ 侧读字段分析器参数 |
| `internal/core/src/index/scalar/text/TextIndexBuilder.cpp` | `ParseBuildParams` / `AddBatch` / `Finish` | 写入时切词建索引与提交 |
| `internal/core/src/index/scalar/text/TextIndexReader.cpp` | `MatchQuery` / `PhraseMatchQuery` | 词项匹配与短语位置校验两条 reader 路径 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：分析器校验、运行时分词与文本索引的全部符号出处。
- [Milvus 全文检索文档](https://milvus.io/docs/full_text_search.md)：`text_match` / `phrase_match` 的用户侧语义与参数说明。
- [Milvus Analyzer 文档](https://milvus.io/docs/analyzer.md)：`analyzer_params` 的切词器配置与自定义词典用法。

## 与主核 / AI 的关系

主核 `engine/db/` 的文本能力以 SQL 谓词与倒排索引为主，分析器通常是索引级的配置；Milvus 把分析器写进字段类型参数，让"这一段文本怎么切"成为 schema 的一部分。两种设计各有取舍：索引级配置更灵活，schema 级配置更一致。

五条工程启示：其一，**把影响数据解释的参数前置到建集契约**，让所有节点从同一处读取，代价是变更必须重建；其二，**校验组合而不是内容**，把 JSON 解析交给真正使用它的组件，让建集路径保持轻量；其三，**位置信息要在写入时保留**，否则短语查询无法退化出正确的严格语义；其四，**互斥关系要在最便宜的地方判死**，多分析器与 enable_match 的冲突留到运行时才发现，代价是已经写错一批数据；其五，**同一份分析产出可以喂给多条检索路径**（倒排与 BM25 稀疏向量），避免重复分析带来的成本与不一致。
