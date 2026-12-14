---
project: bleve
feature: analysis-pipeline
title: Analysis 的四段流水线：字符过滤、分词、词项过滤与位置计算
page_type: feature
schema_version: 2
refs:
  - path: analysis/type.go
    symbols: [Analyzer, DefaultAnalyzer, Analyze, Token, TokenStream, Tokenizer, TokenFilter, CharFilter, TokenType]
  - path: analysis/tokenizer/unicode/unicode.go
    symbols: [UnicodeTokenizer, Tokenize, convertType, NewWordSegmenterDirect, guessRemaining]
  - path: analysis/tokenizer/single/single.go
    symbols: [SingleTokenTokenizer, Tokenize]
  - path: analysis/analyzer/standard/standard.go
    symbols: [AnalyzerConstructor, Name, DefaultAnalyzer]
  - path: analysis/analyzer/keyword/keyword.go
    symbols: [AnalyzerConstructor, Name, DefaultAnalyzer]
  - path: analysis/freq.go
    symbols: [TokenFrequency, TokenLocation]
  - path: registry/analyzer.go
    symbols: [AnalyzerBuild, AnalyzerNamed, AnalyzerConstructor]
---

# Analysis 的四段流水线：字符过滤、分词、词项过滤与位置计算

## 先讲个场景

你给一个字段配了 `"analyzer": "en"`，写进去 `"The cats are running"`，查的时候又用同一个分析器查 `"running"`——命中了。你以为分析器只是「把文本变成小写」。但同一份文本如果换成 `"keyword"` 分析器，整句会变成一个不可拆的词项，查 `"running"` 就什么都查不到。再换 `"cjk"` 分析器，中文句子会被切成一串二元 gram，短语查询又能靠位置信息工作。

这四种行为差别都来自同一条流水线：`DefaultAnalyzer.Analyze` 依次做四件事——先用 `CharFilters` 逐段改写原始字节，再用 `Tokenizer.Tokenize` 切成 `TokenStream`，再用一串 `TokenFilter.Filter` 逐个变换词项，最后每个 token 携带的 `Start`/`End`/`Position` 被 `TokenFrequency` 收进 term vector。关键点是：Sonic 把词的位置丢掉，Bleve 不丢——`Token` 同时带字符偏移与 1-based 位置序号，短语查询和高亮因此可以共用同一份分析结果。

但这条流水线并不像「四个函数依次调用」那么简单。字符过滤在分词之前、词项过滤在分词之后，换一个过滤器的位置会改变最终 term；`Position` 在分词时赋值，后续过滤器如果不修改它，多个词项可能共享同一位置——这正是 shingle 与 ngram 过滤器要处理的问题。这一页把四段拆开，讲清楚每段改什么、不改什么，以及为什么查询和入库必须共用同一个分析器。

## 一句话职责

`DefaultAnalyzer.Analyze` 把字节流依次交给 `[]CharFilter`、`Tokenizer`、`[]TokenFilter` 三段处理，产出 `TokenStream`；每个 `Token` 携带 `Term`、`Start`/`End` 字节偏移、`Position` 位置序号、`Type` 与 `KeyWord`；`TokenFrequency` 再把这份 stream 转成带 `TokenLocation` 的词频，供倒排与 term vector 共用。

## 机制是什么

### 四段流水线的真实顺序

`analysis/type.go` 里 `DefaultAnalyzer.Analyze` 的全部逻辑不到十行：先遍历 `CharFilters`，把 `input` 依次替换成每个过滤器的输出；再调一次 `a.Tokenizer.Tokenize(input)` 得到 `tokens`；再遍历 `TokenFilters`，把 `tokens` 依次替换成每个过滤器的输出；最后返回 tokens。这里没有第五段——所谓「位置计算」并不在 Analyze 里单独做，而是分词器在造 token 时就把 `Position` 填好，后续由 `TokenFrequency` 收集。

<figure class="wiki-viz" data-viz="bleve-analysis-four-stages" data-kind="flow-chart" data-title="字符过滤到分词到词项过滤再到位置计算的顺序：文本按四个阶段逐级变形"></figure>

### Token 是整条流水线的数据契约

`Token` 有六个字段：`Start` 与 `End` 是词项在原始字段里的字节偏移，`Term` 是词项的字节切片，`Position` 是 1-based 位置序号，`Type` 是 `TokenType` 枚举（`AlphaNumeric`、`Ideographic`、`Numeric`、`DateTime`、`Shingle`、`Single`、`Double` 等），`KeyWord` 是布尔标记。四个阶段的每个组件都只操作这个结构：`CharFilter.Filter([]byte) []byte` 只动字节，`Tokenizer.Tokenize([]byte) TokenStream` 从字节造 token，`TokenFilter.Filter(TokenStream) TokenStream` 变换 token 流。接口收窄让每段职责单一。

### 字符过滤在分词前，词项过滤在分词后

这个顺序有实际后果。`CharFilter` 拿到的是整段原始字节，能跨越未来的词边界做替换（典型如 HTML 去标签）；`TokenFilter` 拿到的是已经切好的 token，只能对单个词项做增删改写。把小写化放在 `CharFilter` 与放在 `TokenFilter` 结果一样（都是逐字符变换），但把停用词移除放在 `CharFilter` 就做不到——它还不知道词的边界。Bleve 的标准分析器把 lowercase 放在 token filter 段，因为那是逐词项的自然位置。

### Tokenizer 决定位置序号

`UnicodeTokenizer.Tokenize` 用 `segment.NewWordSegmenterDirect(input)` 做 Unicode 分词，每个 seg 造一个 token，`Start` 累加 `len(segmentBytes)`、`End = start + len`、`Position = pos` 并让 pos 递增。注意 `segmenter.Type() == segment.None` 的段被跳过但 `start` 仍然推进——空白与标点不产生 token，却占据字节偏移。这保证了 token 的 `Start`/`End` 能对回原文，高亮时才能定位。中文按 `Ideographic` 类型被识别，日文假名 `Kana` 也映射到 `Ideographic`。

### 单例 tokenizer 只造一个 token

`SingleTokenTokenizer.Tokenize` 直接返回只含一个 token 的 stream：`Term = input`、`Position = 1`、`Start = 0`、`End = len(input)`、`Type = AlphaNumeric`。`keyword` 分析器就用它——整段文本不拆，作为一个整体词项。这是精确匹配字段（如 ID、邮箱、标签）的正确选择：用户输入完整才能命中。

### 词项过滤器的三种行为

`TokenFilter` 接口只是 `Filter(TokenStream) TokenStream`，具体实现可以：变换每个 token 的 `Term`（lowercase 把 `Term` 转小写）、删除 token（stopword filter 移除停用词）、增加 token（ngram/shingle/single filter 造出新词项）。删除与增加都会影响 `Position` 的连续性，这是短语查询位置计算的关键变量——`MatchPhraseQuery` 依赖 token 的 `Position` 差来判断相邻性。

### 位置信息供短语查询与高亮共用

`MatchPhraseQuery.Searcher` 调 `analyzer.Analyze([]byte(q.MatchPhrase))` 拿到查询 token，找出 `firstPosition` 与 `lastPosition`，再用 `pos := token.Position - firstPosition` 判断文档中对应词项的位置是否连续。`TokenFrequency` 在 `IncludeTermVectors` 为真时为每个词项记下 `TokenLocation{ArrayPositions, Start, End, Position}`，高亮器据此把命中位置映射回原文的字节区间。同一份 `Token` 字段同时服务两种用途——这正是 Bleve 不像 Sonic 那样丢位置的原因。

## 数据结构长什么样

### Token 的六个字段

```go
type Token struct {
    Start    int       `json:"start"`
    End      int       `json:"end"`
    Term     []byte    `json:"term"`
    Position int       `json:"position"`
    Type     TokenType `json:"type"`
    KeyWord  bool      `json:"keyword"`
}
```

| 字段 | 含义 | 谁填 |
|---|---|---|
| `Start` / `End` | 词项在原始字段里的字节偏移 | Tokenizer 切分时 |
| `Term` | 词项字节序列 | Tokenizer 切分，TokenFilter 可改写 |
| `Position` | 1-based 位置序号 | Tokenizer 赋值，TokenFilter 可改 |
| `Type` | 词项类型枚举 | Tokenizer 通过 convertType 映射 |
| `KeyWord` | 是否关键字 | 上游字段映射设置 |

`TokenType` 枚举有九个值：`AlphaNumeric`、`Ideographic`、`Numeric`、`DateTime`、`Shingle`、`Single`、`Double`、`Boolean`、`IP`。cjk bigram 过滤器用 `Single` 与 `Double` 区分 unigram 与 bigram token——这是分析链内部新增的类型，不来自 tokenizer。

### DefaultAnalyzer 的三段字段

```go
type DefaultAnalyzer struct {
    CharFilters  []CharFilter
    Tokenizer    Tokenizer
    TokenFilters []TokenFilter
}
```

三段都可以为 nil：`Analyze` 里每段都有 nil 检查。`keyword` 分析器只填 `Tokenizer`，两个切片都是 nil。`standard` 填 `Tokenizer` 与两个 `TokenFilter`（lowercase、英文停用词），没有 CharFilter。这套结构让「分析器 = tokenizer + 若干 filter 的组合」成为统一表示，语言包只需在构造函数里拼装。

### UnicodeTokenizer 的分块缓冲

`UnicodeTokenizer.Tokenize` 用了两级缓冲：`rv` 是当前 token 流，`rvx` 是装满后归档的流数组。`rv` 初始容量 1，满了就 append 到 rvx 并新建容量为原来两倍（上限 256）的 rv。`ta` 是预分配的 `[]analysis.Token` 缓冲，用 `guessRemaining(end)` 估算还需多少 token（按已切分的平均长度外推，限制在 1..1000），避免每个 token 都单独分配。这是一种「先估算、批量分配」的性能优化，让长文本分词的分配次数可控。

<figure class="wiki-viz" data-viz="bleve-analysis-token-layout" data-kind="struct-layout" data-title="Token 里 term 与 position 与 start/end offset 字段：为什么短语查询和高亮共用一份结果"></figure>

### 注册表与缓存的三层命名

`registry/analyzer.go` 提供 `RegisterAnalyzer(name, constructor)`（重名报错）、`AnalyzerBuild(name, config, cache)`（查注册表失败返回 `no analyzer with name or type ... registered`）、`AnalyzerCache.AnalyzerNamed(name, cache)`（带缓存的取用）。`AnalyzerTypesAndInstances` 用空配置试构造每个注册项，构造成功列为 instance、失败列为 type——这区分了「可直接用的预置分析器」与「需要参数才能构造的分析器类型」。语言包在 `init()` 里注册自己，`panic` 于重名。

注册表实际上不止分析器一种：`registry/registry.go` 的 `Cache` 同时持有 `Analyzers`、`CharFilters`、`Tokenizers`、`TokenFilters` 四张子缓存。`AnalyzerConstructor` 从 cache 里取 tokenizer 与 filter 时，走的是各自的 `Named` 方法——这意味着分析器的构造是「消费其他三类已注册组件」的过程。一个分析器构造函数里若引用了未注册的 filter（比如拼写错的停用词名），错误会在 `cache.TokenFilterNamed(...)` 处返回，进而让整个 `AnalyzerBuild` 失败。这就是为什么分析器名字拼错、或其依赖的 filter 没注册，都会在建索引阶段报出来——而不是在注册阶段，因为注册只登记构造函数，并不立即构造。

四段各自的构造函数签名并不统一：`CharFilterConstructor`、`TokenizerConstructor`、`TokenFilterConstructor`、`AnalyzerConstructor` 分别定义，但都遵循「吃 config map 与 cache，返回对应接口或 error」的同构形态。这种同构让 `DefineXxx` 系列方法能复用同一套 `DefineItem` 逻辑：用 typ 查注册表 constructor，用 config 构造，按 name 存入缓存。自定义分析器就是借这条路径插进来的——它不改变 `Analyze` 的入口，只改变入口背后那段流水线是怎么拼出来的。

## 怎么实现的

### 第一步：Analyze 的三段顺序

`DefaultAnalyzer.Analyze` 的实现是：`if a.CharFilters != nil { for _, cf := range a.CharFilters { input = cf.Filter(input) } }`，然后 `tokens := a.Tokenizer.Tokenize(input)`，然后 `if a.TokenFilters != nil { for _, tf := range a.TokenFilters { tokens = tf.Filter(tokens) } }`，最后 `return tokens`。三段严格串行，前一段的输出是后一段的输入。没有并行、没有条件分支——顺序完全由切片顺序决定。

### 第二步：字符过滤器改写原始字节

`CharFilter` 接口只有 `Filter([]byte) []byte`。它拿到的是未分词的完整字节，可以跨词边界操作。Analyze 里循环替换 input，所以多个 CharFilter 也是串联的。Bleve 内置的字符过滤器包括 html 字符处理、正则替换、zero-width 处理等。注意：CharFilter 改写字节后，token 的 `Start`/`End` 是相对改写后文本的——如果过滤器改变了文本长度，高亮时映射回原文会错位，这是使用字符过滤器时的隐含约束。

### 第三步：Unicode 分词器的段类型映射

`convertType(segmentWordType)` 把 segment 库的类型映射成 Bleve 的 `TokenType`：`segment.Ideo → analysis.Ideographic`、`segment.Kana → analysis.Ideographic`、`segment.Number → analysis.Numeric`，其余返回 `AlphaNumeric`。这个映射让下游过滤器能按类型区分处理——cjk bigram 过滤器只对 `Type == analysis.Ideographic` 的 token 做 bigram 展开，其他类型原样通过。

### 第四步：分词时的位置与偏移填充

循环里每个 token：`Term = segmentBytes`、`Start = start`、`End = end`、`Position = pos`、`Type = convertType(...)`，然后 `pos++`、`start = end`。`segment.None` 的段被跳过（不产生 token），但 `start` 已在循环末尾推进，所以空白占据字节偏移不占位置序号。结果是：位置序号连续（1,2,3…），字节偏移有间隙（词之间的空格）。短语查询用位置序号判相邻，高亮用字节偏移定位——两者从同一批 token 各取所需。

### 第五步：标准分析器的过滤器顺序

`standard.AnalyzerConstructor` 从 cache 取 `unicode.Name` tokenizer、`lowercase.Name`、`en.StopName` 两个 filter，组成 `DefaultAnalyzer{Tokenizer: tokenizer, TokenFilters: [toLowerFilter, stopEnFilter]}`。顺序是先小写化再移除英文停用词——这样停用词表只需存小写形式。`en.AnalyzerConstructor` 更复杂：加一个所有格过滤（`PossessiveName`，去掉 `'s`）、 lowercase、英文停用词、porter 词干化，四个 filter 依次排列。语言差异完全体现在 filter 组合上，Analyze 主流程不变。

### 第六步：keyword 分析器的最小化路径

`keyword.AnalyzerConstructor` 只取 `single.Name` tokenizer，构造 `DefaultAnalyzer{Tokenizer: keywordTokenizer}`，两个切片都留空。Analyze 跳过 CharFilter 与 TokenFilter 两段，直接返回分词器造出的单个 token。这条最短路径是精确匹配字段的基础：不做小写化、不去停用词、不词干化，输入是什么词项就是什么。

### 第七步：分析器通过注册表与缓存取用

字段映射在需要分析器时调 `cache.AnalyzerNamed(name, cache)`；后者经 `ItemNamed(name, cache, AnalyzerBuild)` 从缓存取或构建。构建时 `AnalyzerBuild` 查 `analyzers[name]`，未注册返回错误；找到则调 constructor 并包装错误。`DefineAnalyzer` 允许用户用自定义名字与类型注册实例。`AnalyzerTypesAndInstances` 遍历注册表，用空配置试构造，区分 type 与 instance——这是配置界面列出可用分析器的依据。

### 第八步：TokenFrequency 把 token 转成词频与位置

`TokenFrequency(tokens, arrayPositions, options)` 遍历 token stream，按 `string(token.Term)` 分组到 `map[string]*index.TokenFreq`。若 `options.IncludeTermVectors()` 为真，为每 token 造 `index.TokenLocation{ArrayPositions, Start, End, Position}` 追加到对应词项的 `Locations`；否则只累加频数。这段是分析链的下游：Analyze 产出的 `TokenStream` 在这里被收进索引结构，位置信息从此进入 term vector，供短语查询与高亮使用。

### 第九步：查询侧复用同一个分析器

`MatchQuery.Searcher` 与 `MatchPhraseQuery.Searcher` 都调 `analyzer.Analyze([]byte(query))`——查询文本走与入库完全相同的流水线。`MatchPhraseQuery` 更进一步：从查询 token 里取 `firstPosition` 与 `lastPosition`，用位置差构造 phrase 判定。这带来一条硬约束：入库与查询必须用同一分析器，否则查询词项的形态与库里不符。Bleve 通过字段映射把分析器绑定到字段，查询时按同一字段取分析器，从机制上保证一致性。

### 第十步：过滤器对位置的改写责任

TokenFilter 可以自由增删 token，但位置序号的正确性由过滤器自己维护。`shingle` 过滤器读 `token.Position - currentPosition` 计算跨度、造新 token 时写 `Position`；`ngram`、`edgengram`、`cjk bigram` 各自按自己的规则设 `Position`。`exception` tokenizer 甚至做 `token.Position += lastPos` 的偏移调整。这些细节说明：`Position` 不是 Analyze 主流程统一计算的，而是分散在各组件里维护的隐式契约。换一个过滤器若忘记处理位置，短语查询会静默出错。

<figure class="wiki-viz" data-viz="bleve-analysis-analyze-call" data-kind="sequence-diagram" data-title="Analyze 调用穿过 analyzer 与 tokenizer 的往返：入口只做一次调用、内部串起多个过滤器"></figure>

## 一次操作里数据怎么变

以 standard 分析器处理 `"The cats are running"` 为例，只看每段的输出：

| 段 | 输入 | 输出 | 变化 |
|---|---|---|---|
| CharFilter | `"The cats are running"` | 不变 | 无 CharFilter，跳过 |
| Tokenize | 同上 | `[The@0-3#1, cats@4-8#2, are@9-12#3, running@13-20#4]` | 切成 4 token，带偏移与位置 |
| lowercase | 上列 | `[the, cats, are, running]` | Term 转小写，位置不变 |
| stopword | 上列 | `[cats, running]` | 移除 the、are，位置仍 2、4 |
| TokenFrequency | 上列 | 两个词项各带 Location{Start,End,Position} | 收进词频与 term vector |

注意移除停用词后位置仍是 2 与 4（有间隙）——standard 分析器不做位置压缩。短语查询 `"cats running"` 的查询 token 位置是 1、2，文档里是 2、4，位置差都是 1，所以仍判为相邻短语。这是「位置差判相邻」而非「绝对位置相等」的设计：位置间隙不影响短语判定。

### standard 与 keyword 的词项序列对照

| 文本 | standard | keyword |
|---|---|---|
| `"Hello World"` | `[hello@1, world@2]` | `["Hello World"@1]` |
| `"user@example.com"` | `[user, example, com]`（按 segment 切） | `["user@example.com"@1]` |
| `"C++"` | `[c]`（标点跳过） | `["C++"@1]` |

<figure class="wiki-viz" data-viz="bleve-analysis-standard-vs-keyword" data-kind="state-diff" data-title="同一句话在 standard 与 keyword 分析器下的词项序列：精确匹配字段为什么选 keyword"></figure>

### 位置间隙的两种用途

短语查询 `MatchPhrase` 用 `token.Position` 的相对差判断相邻，因此移除停用词造成的间隙不影响结果；高亮用 `Start`/`End` 字节偏移定位原文，因此字符过滤器若改变文本长度会导致偏移错位。前者 tolerant、后者 strict——理解这种不对称，才能解释为什么 Bleve 允许停用词过滤制造位置间隙，却对 CharFilter 的长度改变格外小心。

### Analyze 在查询侧的镜像调用

入库时 `TextField.Analyze()` 调分析器把字段值变成 token，查询时 `MatchQuery.Searcher` 与 `MatchPhraseQuery.Searcher` 又各调一次 `analyzer.Analyze([]byte(query))`。两次调用走完全相同的三段流水线，这正是「读写共用规则」的落地方式。差别只在下游：入库的 token 交给 `TokenFrequency` 存进倒排与 term vector，查询的 token 只用来构造搜索条件（MatchPhrase 取首末位置、Match 取词项集合）。若某个 TokenFilter 有状态或依赖顺序，两次调用必须产生一致结果——分析器职责单一、无外部状态的设计保证了这一点。

### 一次典型查询的完整字段流

| 阶段 | 字段值来源 | token 形态 | 下游用途 |
|---|---|---|---|
| 入库 Analyze | `"cats are running"` | cats#2, running#4 | TokenFrequency → 倒排 + term vector |
| 查询 Analyze | `"cats running"` | cats#1, running#2 | MatchPhrase 判位置差为 1 → 短语命中 |
| 高亮 | 存储时的 Start/End | Start=0/10 | 定位原文字节区间 |

注意入库位置是 2、4 而查询位置是 1、2——绝对位置不同，但相对差都是 1，所以短语匹配成立。这再次印证「位置差判相邻」的设计：它让查询文本不必携带停用词也能匹配含有停用词的原文。

## 关键取舍

### 取舍一：三段接口各自收窄

`CharFilter` 只吃字节、`Tokenizer` 只吐 token、`TokenFilter` 只变换 token 流。好处是每段职责单一、可自由组合；代价是跨段信息难以传递——CharFilter 看不到词边界，TokenFilter 看不到原始字节（除了 token 里带的偏移）。Bleve 选择收窄，换来分析器的可组合性。

### 取舍二：位置由各组件分散维护

Analyze 主流程不统一计算 `Position`，而是由 tokenizer 与各 token filter 各自填写。好处是 ngram/shingle 这类会改变词项数量的过滤器能精确控制位置；代价是契约隐式——某个过滤器忘了维护位置，短语查询就静默出错。这是「灵活性换一致性保证」的典型取舍。

### 取舍三：注册 + 缓存的分析器获取

分析器通过全局注册表与并发缓存获取，构造按名字缓存。好处是同一分析器只构造一次、语言包可独立注册；代价是构造期错误（如引用未注册 filter）要到首次取用时才暴露，而不是编译期。

### 取舍四：standard 不词干化、en 才词干化

`standard` 只有 lowercase + 停用词，没有 porter；`en` 才加所有格 + 词干化。这使 standard 成为「通用但不激进」的默认，避免对非英文文本误用词干。代价是英文用户若不显式选 en 就失去词干归一。

### 取舍五：token 的 Term 用 []byte 而非 string

`Term []byte` 让过滤器能原地改写字节（lowercase 的 deferred copy 复用原数组），避免分配；代价是每次比较都要 `string(token.Term)` 转换。`TokenFrequency` 里正是这么做的——用 `string(token.Term)` 作 map 键。

## 边界与常见误解

**误解一：以为 Analyze 会统一计算 Position。** 它不会；`Position` 由 tokenizer 与各 token filter 分散填写，Analyze 只负责按序调用三段。

**误解二：以为移除停用词会让后续 token 的位置前移。** 不会；standard 的停用词过滤只删 token，不重排位置，所以 `[cats, running]` 保留位置 2 与 4，中间有间隙。

**误解三：以为 keyword 分析器会做小写化。** 它只用一个 single tokenizer，没有任何 TokenFilter；`"Hello"` 与 `"hello"` 是两个不同词项。

**误解四：以为 CharFilter 与 TokenFilter 可以互换位置。** 不能；CharFilter 吃整段字节、TokenFilter 吃已切好的 token，接口类型都不同。把停用词移除放 CharFilter 段在类型上就做不到。

**误解五：以为分析器注册失败会静默降级。** `AnalyzerBuild` 查不到名字返回 `no analyzer with name or type ... registered` 错误，`init()` 里重名注册直接 panic——都是 fail-fast。

**误解六：以为 token 的 Start/End 一定对回原始查询文本。** 只有 CharFilter 不改变文本长度时才成立；改变长度的过滤器会让偏移错位，这是使用 CharFilter 的隐含约束。

**误解七：以为 position 从 0 开始。** `UnicodeTokenizer` 与 `SingleTokenTokenizer` 都把首 token 的 `Position` 设为 1，是 1-based。

**误解八：以为 standard 分析器包含词干化。** 它只有 lowercase 与英文停用词；词干化在 `en` 分析器里，通过 porter filter 加入。

**误解九：以为注册分析器就会立即构造并校验依赖。** `RegisterAnalyzer` 只登记构造函数；依赖的 tokenizer/filter 缺失要等到 `AnalyzerBuild` 真正构造时才报错，因此拼写错的组件名在首次取用分析器时才暴露。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `analysis/type.go` | `DefaultAnalyzer` | 三段字段与 Analyze 主流程 |
| `analysis/type.go` | `Token` | 六字段数据契约 |
| `analysis/type.go` | `TokenType` | 九个词项类型枚举 |
| `analysis/tokenizer/unicode/unicode.go` | `Tokenize` | segment 分词、偏移与位置填充 |
| `analysis/tokenizer/unicode/unicode.go` | `convertType` | segment 类型到 TokenType 映射 |
| `analysis/tokenizer/single/single.go` | `Tokenize` | 整段成一个 token |
| `analysis/analyzer/standard/standard.go` | `AnalyzerConstructor` | lowercase + 停用词组合 |
| `analysis/analyzer/keyword/keyword.go` | `AnalyzerConstructor` | 只用 single tokenizer |
| `analysis/freq.go` | `TokenFrequency` | token 转词频与 TokenLocation |
| `registry/analyzer.go` | `AnalyzerBuild` | 按名查找与构造 |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`DefaultAnalyzer`、`Token`、各 tokenizer 与 analyzer 的出处。
- [Bleve 官方分析器文档](https://blevesearch.com/docs/Analyzers/)：内置分析器的组合方式与选择建议。
- [Unicode Text Segmentation (UAX #29)](https://www.unicode.org/reports/tr29/)：`segment` 库分词的 Unicode 标准依据。
- [Apache Lucene Analysis 文档](https://lucene.apache.org/core/guide/analyzers.html)：字符过滤/分词/词项过滤三段模型的对照。
- [Porter Stemming Algorithm](http://snowball.tartarus.org/algorithms/english/stemmer.html)：`en` 分析器词干化的算法出处。

## 与主核 / AI 的关系

主核（`engine/db/`）把全文模态的边界写成段头字段、词项与位置一起存；Bleve 把分析做成可组合的三段流水线、位置随 token 一路传递。五条工程启示：

1. **接口收窄换可组合性。** 三段各有窄接口，能像积木一样组合出数十种分析器；给 agent 设计流水线组件时，窄接口比大而全的接口更容易正确组合。
2. **位置是隐式契约，要显式测试。** Position 由各组件分散维护，一处忘了改就破坏短语查询；这类跨组件不变量必须有专门的回归测试。
3. **读写共用分析器是硬约束。** 入库与查询走同一分析器才保证词项形态一致；把分析器绑定到字段是从机制上保证这一点，而不是靠调用方自觉。
4. **偏移与位置的容错性不同。** 短语查询容忍位置间隙、高亮不容忍字节偏移错位；给 agent 设计带双坐标系的结果时，要分别说明两者的约束强度。
5. **注册 + 缓存把构造错误推迟到取用期。** 好处是灵活，代价是拼写错的分析器名要到建索引时才暴露；这类系统应配一个启动期的配置校验来提前发现问题。
