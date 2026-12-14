---
project: weaviate
feature: tokenizer-modes
title: 分词器：word、whitespace 与 field 的切分边界
page_type: feature
schema_version: 2
refs:
  - path: entities/tokenizer/tokenizer.go
    symbols: [Tokenizations, resolveTokenizer, tokenizeWord, tokenizeWhitespace, tokenizeField, tokenizeLowercase, tokenizetrigram, Tokenize, TokenizeForClass, TokenizeWithWildcardsForClass, TokenizeAndCountDuplicatesForClass, appendFieldsFunc, isNotAlphanumeric]
  - path: entities/models/property.go
    symbols: [Tokenization, PropertyTokenizationWord, PropertyTokenizationLowercase, PropertyTokenizationWhitespace, PropertyTokenizationField, PropertyTokenizationTrigram]
  - path: entities/tokenizer/analyze.go
    symbols: [Analyze, AnalyzeResult, PreparedAnalyzer, NewPreparedAnalyzer, AnalyzeBatch, AnalyzeAndCountDuplicates, filterStopwords]
  - path: adapters/repos/db/inverted/analyzer.go
    symbols: [Analyzer, Text, TextArray, preparedFor, DedupItems, Countable]
---

# 分词器：word、whitespace 与 field 的切分边界

## 先讲个场景

你给一个 `text` 属性写进 `"Hello, World!"`，然后按 `"hello"` 去过滤，结果查不到。第一反应是"分词器坏了"，但真正发生的是：写入时这个值被切成两个词元 `hello` 与 `world` 写进倒排桶，查询时却因为选了大小写敏感的模式被切成 `Hello,` 与 `World!`（带标点、带大写），两个集合完全没有交集。分词不是可选项——它同时作用于写入与查询两端，一端选错，索引与查询就鸡同鸭讲。

Weaviate 在属性上用一个 `Tokenization` 字段决定切法。这里要先纠正选题简报里的一个说法：源码里并不存在名为 `standard` 的模式，也没有"`word` 按空格切"这回事。真实的枚举是 `word`（按任意非字母数字字符切、并转小写）、`lowercase`（按空白切、转小写）、`whitespace`（按空白切、保留大小写）、`field`（去掉首尾空白、整段作一个词元）、`trigram`（ rolling 三元组），加上需要环境变量开启的 `gse` / `gse_ch` / `kagome_ja` / `kagome_kr`。简报里的"standard"最接近 `word`，"按空格切"对应的是 `whitespace`。这一页按源码实际枚举讲，不按简报的名字讲。

更微妙的是：同一个字符串在不同模式下不只是"切得不一样"，而是**切出来的词元集合根本不重叠**。`word` 会把大小写和标点抹掉，`whitespace` 只认空白、连逗号都留在词元里，`field` 则完全不切。选模式的本质不是"想不想分词"，而是"未来查询会用什么样的字符串来匹配索引里的词元"。

## 一句话职责

`Tokenization` 是写在属性模式上的一个字符串枚举，`resolveTokenizer` 把它分派到对应的切分函数；`tokenizeWord` 按非字母数字切并小写化，`tokenizeWhitespace` 只按空白切且保留大小写，`tokenizeField` 去首尾空白后整段成一个词元——写入与查询共用同一套切分规则，所以模式选择直接决定哪些查询能命中。

## 机制是什么

### 五种基础模式各自解决什么

`word` 是默认模式，它调用 `appendFieldsFunc` 以 `isNotAlphanumeric` 为分隔判定——任何不是字母或数字的字符（标点、空格、符号）都是切口，切完再把每段转成小写。`"Hello, World!"` 得到 `hello`、`world`。它适合自然语言全文检索：用户不会记得标点，也常忽略大小写。

`lowercase` 也走空白切分，但切完转小写；`whitespace` 同样只按 `unicode.IsSpace` 切，**不**改大小写。两者对 `"Hello, World!"` 分别给出 `hello,` / `world!` 和 `Hello,` / `World!`——逗号和感叹号都还粘在词元里。它们适合值本身带标点且查询会原样带的场景，比如标识符、代码片段。

`field` 先把整段输入用 `strings.TrimFunc(in, unicode.IsSpace)` 去掉首尾空白，然后作为唯一一个词元返回。它不做任何内部分割，所以只适合整串等值匹配：UUID、精确名称、枚举值。

`trigram` 先把所有非字母数字字符去掉、整段转小写、拼接起来，再按字符窗口切成连续三元组。它适合做子串式的模糊匹配，代价是词元数量随文本长度线性增长。

<figure class="wiki-viz" data-viz="weaviate-tokenizer-modes-step" data-kind="step-machine" data-title="一句文本被 tokenizeWord 逐个切口推进的切分过程"></figure>

### 分派是单点函数，不是散落的 switch

所有切分入口都收拢在 `resolveTokenizer` 里：它接收 tokenization 字符串与 class 名，返回 `fn func(string, []string) []string` 与一个 `throttled bool`。未知 tokenization 或尚未启用对应的可选分词器时返回 `fn == nil`，调用方 `tokenizeWithClass` 遇到 nil 直接返回空切片，而不是报错。这个"未知模式静默产出空词元"的行为很重要：它意味着拼错一个 tokenization 名字不会在写入时报错，只会让这个属性永远查不到——这是排查"索引里空空如也"时最先要查的地方。

可选分词器有各自的开关：`gse` / `gse_ch` 要 `USE_GSE` 或 `ENABLE_TOKENIZER_GSE` / `ENABLE_TOKENIZER_GSE_CH` 环境变量，`kagome_ja` / `kagome_kr` 要 `ENABLE_TOKENIZER_KAGOME_JA` / `ENABLE_TOKENIZER_KAGOME_KR`。它们消耗内存较多，所以 `resolveTokenizer` 会同时返回 `throttled = true`，调用方必须在调用期间持有 `ApacTokenizerThrottle` 的一个槽位。`throttleCapacity` 从 `TOKENIZER_CONCURRENCY_COUNT` 读容量，非法值回落到 `GOMAXPROCS`。

### 切分函数是 append 风格，为批量复用缓冲区

所有 `tokenize*` 函数共用签名 `func(string, []string) []string`：词元追加到 `dst` 再返回增长后的切片。单值调用 `Tokenize` 会传一个空的非 nil 切片，保证结果永不为 nil；批量调用 `AnalyzeBatch` 则复用同一个 `scratch` 切片，在每个值之前 `scratch[:0]` 清零。`appendFieldsFunc` 甚至先用栈上的 `spanBuf [32]span` 记录切口的起止索引，再一次 `slices.Grow` 批量追加——源码注释解释这是为了避免逐词元分配。这一切都是为了把分词从"每次切分都分配"变成"一批值共用一块缓冲"。

### 分析管线不止分词一步

`Analyze` 的完整顺序是：ASCII 折叠（可选）→ 分词 → 停用词过滤（仅查询侧）。`PreparedAnalyzer` 缓存折叠配置与忽略集合，`Analyze` 用 `prepared.foldText(text)` 先处理再交给 `TokenizeForClass`。返回值 `AnalyzeResult` 有两个字段：`Indexed` 是全部词元（索引侧写入所有词元，包括停用词），`Query` 是过滤掉停用词之后的查询词元。**同一段文本在索引侧和查询侧的词元集合可以不同**——这是"写了停用词却搜不到停用词"的根因，而不是分词器的 bug。

写入侧走 `inverted.Analyzer.TextArray`：它把每个值分析后对 `Indexed` 计数，产出带 `TermFrequency` 的 `Countable`。查询侧则由搜索器调用带停用词检测器的 `Analyze`。两侧共用同一个 `tokenization` 字符串与同一个 class 名，这是命中匹配的唯一保证。

### 它解决什么、不解决什么

解决的是"一段文本变成哪些词元"，并把这件事集中在 `resolveTokenizer` 一处。不解决的是：拼写错误、同义词、词形还原——`word` 只是小写化，不会把 `running` 变成 `run`；也不做语言特定的词素切分，中文/日文/韩文要靠可选分词器加字典。它不验证模式是否合法（未知模式静默返回空），也不阻止用户在写入和查询时用不同的模式——那会直接导致零命中。

### 上下游是谁

上游是属性模式的 `Tokenization` 字段（`entities/models/property.go` 的枚举常量）与 schema 校验（`entities/schema/tokenization.go` 列出允许的五种基础值）。下游是 `analyzer.Text` / `TextArray` 产出 `Countable`，再写进 searchable 倒排桶；查询侧 `Analyze`、`AnalyzeAndCountDuplicates` 产出查询词元用于 BM25 打分。可选分词器还连着 `monitoring.GetMetrics()` 里的初始化与调用指标。

### 可选分词器的启用开关

`Tokenizations` 是一个全局切片，初始化时装入五个基础模式；`InitOptionalTokenizers` 按环境变量把额外模式追加进去：gse 看 `USE_GSE` 或 `ENABLE_TOKENIZER_GSE`，中文 gse 看 `ENABLE_TOKENIZER_GSE_CH`，韩语 kagome 看 `ENABLE_TOKENIZER_KAGOME_KR`，日语 kagome 看 `ENABLE_TOKENIZER_KAGOME_JA`。`resolveTokenizer` 里对这几个模式的分支先查对应全局变量是否非 nil，没启用就返回 `fn == nil`。所以在模式字符串合法、但对应分词器没启用的情况下，写入同样静默产出空词元——这和拼错模式名的表现完全一样，排障时必须同时核对环境变量与模式名两件事。

### 批量分析与单值分析的分工

`Analyze` 每次调用都新建一个结果，适合单值写入路径；`AnalyzeBatch` 把一批值的词元压进 `flat` 与 `ends` 两条数组，适合批量查询。后者只记录每个值的结束偏移，用三索引切片 `flat[start:end:end]` 返回视图，既避免复制也防止 append 污染相邻值。偏移类型是 `uint32`，一旦整批词元数超过 `math.MaxUint32` 就直接报错——这是批量分析里唯一会显式失败的地方。

<figure class="wiki-viz" data-viz="weaviate-tokenizer-modes-matrix" data-kind="matrix-grid" data-title="五种模式对同一句文本切出的词元矩阵"></figure>

## 数据结构长什么样

### Tokenization 枚举与允许集合

`models.Property.Tokenization` 是字符串字段，枚举常量定义在 `entities/models/property.go`。五个基础模式分别是 `word`（非字母数字切分并小写化）、`lowercase`（空白切分并小写化）、`whitespace`（空白切分、大小写不变）、`field`（去首尾空白后整段成词）、`trigram`（滚动三元组）；四个可选值是 `PropertyTokenizationGse`、`PropertyTokenizationGseCh`、`PropertyTokenizationKagomeJa`、`PropertyTokenizationKagomeKr`。`entities/schema/tokenization.go` 的允许列表只包含前五个，可选值通过环境变量激活后才追加进全局 `Tokenizations` 切片。字段的注释明确写了每种模式的行为，这是判断"选哪个模式"最权威的文档。把模式做成字符串而不是强类型枚举，好处是 schema 序列化简单、扩展新模式只要追加常量，坏处是拼错模式名无法通过类型系统发现——它会一路走到 `resolveTokenizer` 才变成空词元。

`Property` 上还有一个 `IndexFilterable`、`IndexSearchable`、`IndexRangeFilters` 的三组布尔开关，它们决定切出来的词元写进哪个倒排桶，与 `Tokenization` 是正交的两个维度。同一个 `word` 模式既可以用于 searchable 桶（带词频，供 BM25），也可以用于 filterable 桶（只有 docID，供精确过滤）。理解这一点很重要：改 tokenization 改变的是"词元集合"，改索引开关改变的是"这些词元写到哪里"，两者组合起来才决定一个属性的检索行为。

### resolveTokenizer 的返回契约

```go
fn, throttled := resolveTokenizer(tokenization, class)
// fn == nil 表示未知或不可用；throttled 表示调用前要占 ApacTokenizerThrottle 槽位
```

第二个返回值 `throttled` 不是性能提示，而是资源约束：日语/中文的 gse 与韩语/日语的 kagome 分词器会加载大字典，源码注释说它们单次可能花 0.1–1 毫秒，所以必须限制并发。`AnalyzeBatch` 还进一步把受节流的批次切成每 16 个值一段（`throttledBatchChunk`），每 acquire 一次槽位只处理一段，避免一批长文本长期霸占槽位、饿死单值查询。

### AnalyzeResult 的双列表

`AnalyzeResult{Indexed []string, Query []string}` 的两个列表是"同一个分析过程的两个视图"：索引侧要保留全部词元（停用词也被写进去，只是 BM25 打分时权重低），查询侧要过滤掉停用词以免噪声。`filterStopwords` 只接受实现了 `IsStopword(word string) bool` 的检测器，nil 检测器保留全部词元。注意 `Analyze` 的注释明确说 `PreparedAnalyzer` 可以为 nil——那表示没开 ASCII 折叠，不是错误。

### AnalyzedBatch 的扁平数组与偏移

批量分析的结果 `AnalyzedBatch` 用两条扁平数组表示：`flat []string` 存所有值的词元，`ends []uint32` 存每个值的结束偏移。`Tokens(i)` 用 `flat[ends[i-1]:ends[i]:ends[i]]` 三索引切片返回第 i 个值的视图，既零拷贝又防止调用方 append 污染下一个值的词元。偏移是 `uint32`，超过 `math.MaxUint32` 个词元会直接报错。这个结构让一批文本的分析结果只占两块连续内存，是批量导入能高效分词的基础。

## 怎么实现的

### 第一步：从属性模式拿到 tokenization

写入时 `analyzeValue` 按 `DataTypeText` 分支调 `a.Text(tokenization, asString, propName, textAnalyzer)`，tokenization 来自 schema 里的属性定义。`Analyzer.Text` 只是 `TextArray(tokenization, []string{in}, ...)` 的薄包装，真正的工作在 `TextArray` 里：先 `preparedFor` 拿到缓存的折叠配置，然后对每个输入值调 `Analyze`。

### 第二步：折叠、分词、过滤构成一条管线

`Analyze` 先 `prepared.foldText(text)`。折叠只在 `TextAnalyzerConfig.ASCIIFold` 打开时生效，忽略表由 `ASCIIFoldIgnore` 预构建成 `IgnoreSet`，缓存在 `PreparedAnalyzer` 里——schema 变更后应新建 `PreparedAnalyzer`。折叠后的文本交给 `TokenizeForClass`，结果按 `Indexed` 与 `Query` 两条路径返回。

### 第三步：resolveTokenizer 一次分派

`tokenizeWithClass` 调一次 `resolveTokenizer`，拿不到 `fn` 就返回空切片；拿到且 `throttled` 为真时先 `defer acquireThrottleSlot()()`，再调用 `timed(tokenization, in, []string{}, fn)`。`timed` 在调用前后计时，把时长、词元数、每请求词元数记到 Prometheus 指标里——指标按 tokenization 字符串分标签，缓存的 `boundTokenizerMetrics` 避免每次调用都查 registry。

### 第四步：三个核心切分函数

`tokenizeField` 最简单：`append(dst, strings.TrimFunc(in, unicode.IsSpace))`，整段只产一个词元（哪怕输入是空串也产一个空词元，这点在 `SingleTokenBytes` 的校验里会暴露）。

`tokenizeWhitespace` 调 `appendFieldsFunc(dst, in, unicode.IsSpace)`：只把空白当分隔，不做大小写转换。`tokenizeLowercase` 在它基础上对新增的那段调 `lowercase()` 转小写。

`tokenizeWord` 调 `appendFieldsFunc(dst, in, isNotAlphanumeric)`：`isNotAlphanumeric` 对字母和数字返回 false、其余字符返回 true，所以标点与空格都成为切口；随后同样对新增段调 `lowercase()`。因为 `appendFieldsFunc` 用的是 `strings.FieldsFunc` 风格的 span 扫描，连续的多个分隔符不会产生空词元——`"a,,b"` 得到 `a`、`b`，中间的空段被跳过。

### 第五步：批量路径复用缓冲

`AnalyzeBatch` 用一个 `scratch` 切片在值之间复用：`scratch = fn(prepared.foldText(values[i]), scratch[:0])` 清空长度但保留容量，再把结果经 `filterStopwords` 追加进 `flat`。它记录的是每个值的 `ends[i]`，不暴露 `Indexed`——源码注释明确说需要 `Indexed` 的调用方应该自己用 `Analyze`。这解释了为什么写入路径（`TextArray`）用 `Analyze` 而批量查询路径用 `AnalyzeBatch`：前者要词频，后者只要查询词元。

### 第六步：查询侧的通配变体

`TokenizeWithWildcardsForClass` 对 `word` 与 `trigram` 有专门变体：`tokenizeWordWithWildcards` 在 `isNotAlphanumeric` 的判定里额外保留 `?` 与 `*`，让通配符不被当成分隔符吃掉；其他模式回落到普通 `TokenizeForClass`。这是"查询里带通配符时切分规则要微调"的一处具体体现——索引侧没有这个变体，因为索引里不会出现通配符。

### 第七步：词频聚合

`TokenizeAndCountDuplicatesForClass` 在分词后用 `map[string]int` 统计重复词元，返回去重后的词元列表与 boost 计数，供 BM25 打分使用。它与写入侧的 `TextArray` 不同：后者对每个值独立计数并把 `TermFrequency` 写进倒排桶，前者是查询时把整串词的重复次数转成打分 boost。两条路径都用同一个 `TokenizeForClass`，所以切分结果一致，不一致的只会是停用词过滤与计数口径。

<figure class="wiki-viz" data-viz="weaviate-tokenizer-modes-diff" data-kind="state-diff" data-title="field 整段成词与 word 切词在倒排桶里的命中差异"></figure>

## 一次操作里数据怎么变

拿 `"Hello, World!"` 走一遍两种模式，看词元集合怎么分叉。

1. **选 `word`**：`isNotAlphanumeric` 在逗号、空格、感叹号处判定为分隔，`appendFieldsFunc` 记录三段 span，但首尾空段被丢弃，得到 `Hello` 与 `World`；`lowercase()` 把它们变成 `hello`、`world`。写入侧 `TextArray` 计数后产出两条 `Countable`，查询 `"hello"` 同样切成 `hello`，命中。
2. **选 `whitespace`**：只有空格是切口，得到 `Hello,` 与 `World!`，大小写与标点都保留。查询 `"hello"` 切成 `hello`，与索引词元无交集，零命中；查询 `"Hello,"` 才能命中。
3. **选 `field`**：`strings.TrimFunc` 只去掉首尾空白（这里没有），整段 `"Hello, World!"` 成为一个词元。查询必须用完全相同的字符串（含大小写与标点）才能命中，查询 `"hello"` 或 `"Hello, World"` 都不行。
4. **加 ASCII 折叠**：`word` 模式下 `"Café"` 经 `FoldASCII` 变成 `"Cafe"` 再分词，查询 `"cafe"` 也折叠成 `"cafe"`，两边命中；忽略表里若列了某些字符则跳过折叠。`whitespace` 模式同样会先折叠，所以 `"CAFÉ,"` 变成 `"CAFE,"`——大小写仍保留，只有重音符号被抹掉。
5. **查询侧过滤停用词**：`word` 模式下写入 `"the world"` 得到 `the`、`world` 两个索引词元；查询 `"the world"` 时 `filterStopwords` 可能把 `the` 过滤掉，只留下 `world`。索引里有 `the` 但查询不再用它——这是设计意图，不是数据丢失。

再看一次批量路径的内存账：假设一批有一千个值、每个值平均切出五个词元，`AnalyzedBatch.flat` 就是五千个字符串的连续切片，`ends` 是一千个 `uint32`。`AnalyzeBatch` 在整批开始时创建这两个数组，中间的 `scratch` 切片反复 `[:0]` 复用，所以每次值分析不产生新的词元切片分配。对一批一千条对象的导入来说，这意味着分词阶段只分配两块大内存，而不是五千块小内存。这个收益正是 append 风格签名带来的——它让调用方有权决定缓冲区归属。

需要 `Indexed` 的写入路径 `TextArray` 没有走这个批量结构，而是对每个值调一次 `Analyze` 并对 `Indexed` 做词频累加。两条路径的分工从注释里能看出来：`AnalyzeBatch` 明确"不暴露 per-value Indexed，需要的话用 Analyze"，而写入侧恰好需要它来构造 `Countable.TermFrequency`。同一切分函数支撑两种缓冲策略，这是这个接口设计最实用的地方。

整条链路里，决定命中与否的只有一件事：写入和查询是否用了同一个 tokenization、同一个折叠配置、同一个 class 名（对 kagome 自定义字典生效）。任何一处不同，词元集合就可能不相交。

## 关键取舍

**通用切分 vs 精确等值。** `word` 抹掉大小写与标点，换来对自然语言查询的宽容；`field` 完全不切，换来整串等值匹配的精确。选 `word` 就别指望用 `"Hello, World!"` 整串过滤命中，选 `field` 就别指望 `"hello"` 能查出 `"Hello"`。这个取舍在模式选定时就锁死，后续改模式需要重建索引。

**小写化 vs 保留原貌。** `word` 与 `lowercase` 会把词元转成小写，`whitespace` 不会。前者查询不区分大小写，后者区分。对 UUID、大小写敏感的标识符，`whitespace` 或 `field` 才是对的；对人名、标题、正文，`word` 更省事。

**词元数量 vs 匹配能力。** `trigram` 把文本切成大量三元组，支持子串式匹配，但索引体积与写入成本都涨；`field` 只产一个词元，最省空间但只能整串匹配。模式选择本质上是在"索引膨胀"和"查询灵活度"之间取点。

**静默空结果 vs 显式报错。** 未知 tokenization 让 `resolveTokenizer` 返回 nil，`tokenizeWithClass` 静默产出空切片。好处是拼错模式不会让写入失败，坏处是错误会延迟到"查询永远查不到"时才被发现。源码选择了可用性一侧，代价是可观测性——这也呼应了整库在状态可见性上的普遍短板。

## 边界与常见误解

**误解一：以为存在名为 `standard` 的模式。** 源码枚举里没有 `standard`，默认且最接近的是 `word`。简报里的"standard 按词形切"是把别的库的概念套了过来。

**误解二：以为 `word` 是按空格切。** 真按空格切的是 `whitespace`；`word` 用 `isNotAlphanumeric` 把任意非字母数字字符当分隔，逗号、句号、连字符都会切开。

**误解三：以为选了 `field` 就能用子串查询。** `field` 把整段（去首尾空白后）作为一个词元，只有完全相同的字符串能命中，"子串"不会切成独立词元。

**误解四：以为停用词不会被写进索引。** `Analyze` 的 `Indexed` 包含全部词元，只有 `Query` 经过 `filterStopwords`；停用词在索引里，只是查询时不再用它。

**误解五：以为未知模式会在写入时报错。** `resolveTokenizer` 返回 `fn == nil`，`tokenizeWithClass` 直接给空切片，没有任何日志或错误。排查空索引要先核对模式名与可选分词器的环境变量。

**误解六：以为 `lowercase` 与 `whitespace` 只是大小写不同。** 它们都用空白切分，保留标点是共同点；差别仅在切完是否转小写。`word` 则同时改变分隔符集合与大小写，是两种变化的叠加。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `entities/tokenizer/tokenizer.go` | `resolveTokenizer` | 模式字符串到切分函数的单点分派 |
| `entities/tokenizer/tokenizer.go` | `tokenizeWord` / `tokenizeWhitespace` / `tokenizeField` | 三个核心切分函数 |
| `entities/tokenizer/tokenizer.go` | `appendFieldsFunc` / `isNotAlphanumeric` | span 扫描与非字母数字判定 |
| `entities/tokenizer/tokenizer.go` | `TokenizeForClass` / `TokenizeWithWildcardsForClass` | 单值入口与通配变体 |
| `entities/models/property.go` | `Tokenization` / `PropertyTokenization*` | 模式枚举与字段注释 |
| `entities/tokenizer/analyze.go` | `Analyze` / `AnalyzeResult` | 折叠→分词→停用词过滤管线 |
| `entities/tokenizer/analyze.go` | `AnalyzeBatch` / `AnalyzedBatch` | 批量复用的扁平数组表示 |
| `adapters/repos/db/inverted/analyzer.go` | `TextArray` / `Countable` | 写入侧词频聚合 |

## 参考

- [Weaviate 文档：Tokenization 配置参考](https://docs.weaviate.io/weaviate/config-refs/collections#tokenization)：各模式的官方语义与示例。
- [Weaviate 官方仓库](https://github.com/weaviate/weaviate)：`entities/tokenizer/` 下的切分与分析管线源码。
- [Go unicode 包文档](https://pkg.go.dev/unicode)：`unicode.IsSpace` 与 `unicode.IsLetter` / `IsNumber` 的判定范围。

## 与主核 / AI 的关系

分词器是"同一份文本在索引侧和查询侧必须经过同一变换"的典型例子。对 AI 工程有三条启示。

其一，**变换必须成对且可追溯**。写入时用 `word` 小写化、查询时用 `whitespace` 保留大小写，结果必然零命中。agent 的记忆写入与检索如果各自做了一个归一化步骤，就要把这一步的配置跟数据一起存下来——否则换配置后旧记忆全部失联。

其二，**静默降级比报错更危险**。`resolveTokenizer` 对未知模式返回空词元，不抛错；类似地，agent 工具链里一个拼错的参数如果只导致"结果为空"，调用方很难发现是配置问题而不是"真的没有数据"。给 agent 设计这类入口时，宁可让未知模式显式失败。

其三，**索引侧与查询侧的不对称要有名字**。`Indexed` 与 `Query` 两个字段把"存进去的词"和"拿去查的词"分开表达，停用词过滤只作用于后者。这种显式区分让"为什么搜不到停用词"有确定答案，比把它藏在某个内部开关里清楚得多。
