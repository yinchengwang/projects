---
project: bleve
feature: analysis-chain
title: 分析器与分词链
page_type: feature
schema_version: 2
refs:
  - path: analysis/type.go
    symbols: [Analyzer, DefaultAnalyzer, Tokenizer, TokenFilter, TokenStream, Token, Analyze]
  - path: analysis/tokenizer/unicode/unicode.go
    symbols: [UnicodeTokenizer, Tokenize, UnicodeTokenizerConstructor]
  - path: analysis/analyzer/standard/standard.go
    symbols: [AnalyzerConstructor, Name]
  - path: analysis/analyzer/custom/custom.go
    symbols: [AnalyzerConstructor, getCharFilters, getTokenFilters]
  - path: analysis/token/lowercase/lowercase.go
    symbols: [LowerCaseFilter, Filter, toLowerDeferredCopy]
---

<figure class="wiki-viz" data-viz="bleve-d02-analysis-chain" data-kind="flow-chart" data-title="Bleve 分析器与分词链：字符过滤、分词、token 过滤三段流水线"></figure>

## 一句话职责
把一段原始字节变成带位置、偏移与类型的 token 序列，并把「字符过滤 → 分词 → token 过滤」三段流水线的每个环节都做成可用名字从注册表取出的可插拔组件。

场景一：standard 分析器分析 Hello World → 两个 token（hello、world）。

场景二：自定义分析器带 stop 过滤器 —— 停用词被丢弃。

场景三：html 字符过滤器 —— 先还原实体再分词。

这一页讲三件事：三段流水线（机制）、Token 与流（实现）、以及分析器与倒排的边界（取舍）。

## 先讲个场景
### 为什么分析链要可插拔

同一个字段，不同的业务需要不同的分词方式（中文分词、HTML 要还原实体、要小写化）。把分析器做成「串联的组件链」，每一环都可以按名字替换 —— 于是自定义分析器就是给一份组件清单。

### 一次 Analyze 的入口

Analyzer.Analyze(input []byte) 返回 TokenStream —— 调用方（upsidedown 的 indexField）逐个 Next() 取出 token。

### 场景四：同义词扩展

同义词过滤器把一个词扩展成多个（原词 + 同义词）→ 倒排里多几个词项，查任一就能命中该文档。

### 场景五：查询词也要分析

用户搜 hello 时查询端也要走分析器 → 得到词项 hello，才能与倒排中的词项对上。

### 场景六：中文分词

中文不能按空格切 —— 用词边界的规则来分词。UnicodeTokenizer 按 Unicode 规则处理。

### 场景七：停用词过滤

stop 过滤器：token 命中停用词表则丢弃 —— 让 the、a 这类词不进倒排。

### 场景八：字段显式指定分析器

title 字段用 english 分析器、body 字段用 standard —— 字段映射里给 Analyzer 名字即可。

## 数据结构长什么样
三段流水线：CharFilter（字符过滤，改写原始字节）→ Tokenizer（分词，切成 token 流）→ TokenFilter（token 过滤，逐个改写）。

analysis/type.go 定义：Analyzer、Tokenizer、TokenFilter、TokenStream、Token、Analyze、DefaultAnalyzer。每个组件有 Constructor（按名字注册）。

unicode 分词器：UnicodeTokenizer / Tokenize / UnicodeTokenizerConstructor —— 按词边界切。

### Token 的字段

Token：Term（词项字节）、Start/End（在原始文本里的字节偏移）、Type（词项类型：word/number 等）、Position（位置序号）—— 这些是倒排与高亮的基础。

### TokenStream 是流不是数组

TokenStream 只要一个 Next() Token；过滤器包一层对每个 token 改写后透传 —— 这就是链式处理的内存友好性：不必把全部 token 物化。

### 组件注册表

每个组件（Tokenizer/TokenFilter/CharFilter）都有 Constructor 并注册到全局注册表；按名字取。UnicodeTokenizerConstructor、AnalyzerConstructor（standard/custom）是其中几种。

### CustomAnalysis 的五类配置

CharacterFilters、Tokenizers、TokenFilters、Analyzers、DateTimeParsers（另有 SynonymSources）—— 映射里给的原始配置；Validate 时按名字实例化。

### analysis/type.go 的接口清单

Analyzer{Analyze([]byte) TokenStream}、Tokenizer{Tokenize([]byte) TokenStream}、TokenFilter{Filter(Token) Token}、CharFilter{Filter([]byte) []byte}、TokenStream{Next() Token}、Token{Term,Start,End,Type,Position,TermFrequency}。

### 注册表：analysis 包里的全局 map

组件按名字到 Constructor 注册进 analysis 的注册表；组件构造函数的签名是 New(name string, config map[string]interface{}) —— 从映射里求值。

### 词项类型（Token.Type）

word / number / ideographic 等类型 —— 影响是否可被作为数字字段的数值解析。

### Term 的字节与字符串

Term 是 []byte —— 避免字符串分配的约定；比较/正则都用它。

### Analyzer 类型的实现

AnalyzerFunc 是一个函数类型（func(input []byte) (TokenStream, error)）—— 实现 Analyzer 接口；Analyzer 的常见实现就是构造一个 TokenStream 返回。

### 位置与偏移的关系

Position 是 token 在序列中的序号；Start/End 是字节偏移 —— 两者不同：位置决定短语匹配，偏移决定高亮。

### 组件的名字（注册名）

unicode 分词器注册名 unicode；lowercase 过滤器注册名 lowercase；html 过滤器注册名 html。名字就是配置里写的那些字符串。

### Analyzer 的构造入口

analysis.NewAnalyzerFunc / NewAnalyzer 之类把组件串起来；标准分析器的名字 standard。

### TokenStream 的产物：词项与位置列表

一个字段分析完，得到的是「词项 → 若干位置」的列表 —— 倒排写入时把它变成 TermFrequencyRow（含 termVector）。

### CharFilter 的输入端

CharFilter 收的是原始字段字节（可能非 UTF-8）—— 所以字符过滤器也能做编码转换。

### Tokenizer 的选择

分词器决定词的边界：unicode（按空格/标点）、cangjie、word、letter 等都有注册。

### TokenFilter 列表的顺序

过滤器按配置里的顺序串（如 [lowercase, stop] 与 [stop, lowercase] 效果可能不同）—— 顺序有意义。

### TokenStream 的接口

TokenStream 只有 Next() Token / Close()；空的流 Next 返回 nil。

### Analyzer 的返回值

Analyze 返回 (TokenStream, error) —— 错误来自无效 UTF-8 或组件内部。

### Analyzer 的名字

标准分析器注册名 standard；default analyzer 取的是 standard。字段映射里 Analyzer 字段写的是名字。

### Tokenize 的输入

Tokenizer.Tokenize 的输入是一段字节 —— 输出是流；分词器不做字符过滤。

### CharFilter 的顺序

字符过滤器也按列表顺序串 —— 多个过滤器的效果顺序敏感（先还原实体再删标签）。

### Token 的 Term 与 Type

Term 是切片、Type 是枚举值（word/number/date/…)—— 查询端要一致。

## 一次操作里数据怎么变
Token：Term（词项字节）、Start/End（原始字节偏移）、Type（词性）、Position（位置）。TokenStream 是流，Next() 取下一个。

LowerCaseFilter：Filter 逐 token 做小写化（toLowerDeferredCopy）。standard.go 的 AnalyzerConstructor 把 unicode 分词 + lowercase 过滤器组装成默认分析器。

custom.go 的 AnalyzerConstructor 用 getCharFilters / getTokenFilters 从配置里取组件 —— 名字在注册表里查。

### 一次 unicode 分词

UnicodeTokenizer.Tokenize(input) 按 Unicode 词边界把文本切成 token —— 每个 token 带 Start/End 偏移。

### 一次 LowerCaseFilter

LowerCaseFilter.Filter(token) → 把 Term 转小写（toLowerDeferredCopy 避免重复分配），返回修改版 token。

### 一次标准分析器的组装

standard 的 AnalyzerConstructor：newUnicodeTokenizer + LowerCaseFilter —— 传给 analysis.AnalyzerFunc。

### 一次自定义分析器的组装

custom.AnalyzerConstructor(name, config)：按配置里的 tokenizer 名字与 token_filter 列表，从注册表取组件、串起来。

### 一次字符过滤的改写

CharFilter.Filter(input []byte) 返回改写后的字节 —— 输出长度可能变化（实体还原）。

### 一次 token 过滤的丢弃

stop 过滤器返回 nil（或 Token{Term:nil}）表示丢弃该 token —— 链上后面的组件就不再看到它。

### 一次 Analyze 的完整数据流

input bytes → 每个 CharFilter.Filter → Tokenizer.Tokenize → 每个 TokenFilter.Filter(token) → TokenStream。

### 一次 token 的位置注入

过滤器可以改 Position（比如去停用词后重新编号）—— 让位置连续。

### 一次错误传播

分词/过滤失败（非法 UTF-8）返回 error —— 调用方决定是跳过还是整体失败。

### 一次同义词过滤

同义词过滤器（synonym）把一个 token 扩展成多个（原词 + 同义词）—— 倒排里就多几个词项。

### 一次多字段分析

每个 Field 用自己的 Analyzer（FieldMapping.Analyzer 或默认）分析 —— 所以同一文档里 title 与 body 可以有不同的分词方式。

### 一次 token 为空的处理

分析器返回空 token（Term 为空）时 —— 过滤掉，不写倒排。

### 一次分析失败的字段

一个字段分析失败（如 html 解析错误）→ 该字段被跳过（或整体报错，取决于调用方）。

### 一次「分数字段」的分析

number 字段的分词器是 keyword（整个值作为一个 token）—— 不需要切词。

### 一次带位置的 TermFrequencyRow

词项行里装 termVector（多个 (Position, Offset)）；位置来自 token.Position。

### 一次自定义停用词

stop 过滤器带一份停用词表 —— token 表里命中就丢弃。

### 一次数字的归一化

numeric 字段的解析器把值归一化成浮点 —— 词项是归一化后的字符串。

## 边界与常见误解
分析器不建倒排、不存词频 —— 它只产出 token 流；写入是 upsidedown / scorch 的事。

自定义分析器要在 CustomAnalysis 里声明并注册；名字写错在 mapping.Validate 时就报错。

html 等字符过滤器影响的是「原始字节 → 文本」这一步 —— 它在分词之前。

- 分析器不建倒排

它只产出 token 流 —— upsidedown（行）或 scorch（段）才是把 token 写成倒排的地方。

- 分析器决定同一个词

大小写、停用词、词干都会改变 token —— 改写分析器后旧文档不会自动重分析（需重建索引）。

- html 字符过滤器影响的是原始字节

它在分词之前改写输入，所以实体会先还原再切词。

- 组件注册在包 init 时完成 —— 名字冲突会覆盖（后注册者胜）。
- 分析器是纯函数：同一输入两次 Analyze 结果相同。

- 分析器同样用于查询端：查询词也要过同一个分析器才能与倒排词项匹配。
- 分析链的输出与后端无关：换 KV/索引实现不改变分词。

- id 字段用 analyzer=keyword（不分词），查询要精确匹配。

- 重建索引：改分析器后旧文档的倒排是按旧词项建的 —— 要重新写入才能用新分析。
- 过滤器可能改 Position/Start/End —— 高亮依赖它们的准确性。
- 查询端分析器必须与写入端一致（同一个字段映射）。

## 机制是什么
整条链只有四个接口，全在 `analysis/type.go`：`CharFilter.Filter([]byte) []byte`（字节进字节出，用于剥 HTML 标签、做 ASCII 折叠）、`Tokenizer.Tokenize([]byte) TokenStream`（字节进 token 流）、`TokenFilter.Filter(TokenStream) TokenStream`（token 流进 token 流）、`Analyzer.Analyze([]byte) TokenStream`（对外唯一入口）。

`Token` 是一个很小的结构：`Start`/`End`（在原始字段里的字节偏移）、`Term`（词项字节）、`Position`（1 起的词序，注释特别强调是「出现序」）、`Type`（`TokenType` 枚举）、`KeyWord` 标志。`TokenType` 有九个值：`AlphaNumeric`、`Ideographic`、`Numeric`、`DateTime`、`Shingle`、`Single`、`Double`、`Boolean`、`IP`。`TokenStream` 就是 `[]*Token`——**注意是切片而不是迭代器**，所以过滤器可以自由增删改元素。

`DefaultAnalyzer` 是标准的三段式实现，字段只有三个：`CharFilters []CharFilter`、`Tokenizer Tokenizer`、`TokenFilters []TokenFilter`。它的 `Analyze` 就是字面意义的顺序执行：字符过滤器按顺序串（前一个的输出是后一个的输入）、分词器一次、token 过滤器按顺序串。没有任何短路、没有并行、没有条件分支——**这条链的全部复杂度都在插件里，骨架刻意做到最简**。

`standard` 分析器由注册表构造函数 `AnalyzerConstructor` 装配：从 `registry.Cache` 取 `unicode` 分词器、`to_lower` 过滤器、`en` 的停用词过滤器，组成 `DefaultAnalyzer{Tokenizer: unicode, TokenFilters: [to_lower, stop_en]}`。注意它**没有字符过滤器**，所以 HTML 标签不会被自动剥掉。

`custom` 分析器则是完全由配置驱动的：配置里给 `tokenizer`（必填，名字）、`char_filters`（可选，名字列表）、`token_filters`（可选，名字列表），构造函数逐个从 cache 取实例再拼成 `DefaultAnalyzer`。

`Token` 上那两个不起眼的字段其实决定了检索能力。`Position` 让短语查询能判断「这两个词是否相邻且有序」；`Start`/`End` 是高亮的唯一依据——`search/highlight` 就是用它们把词项位置映射回原文字节区间；`KeyWord` 标志则是给「整段当关键词」的场景留的口子（`analysis/token/keyword` 过滤器会置位）。换句话说，**分析链产出的不只是词项，还有位置、偏移与类型这三类元数据，缺任何一类都会砍掉一种查询能力**。

## 怎么实现的
三段式的装配在 `DefaultAnalyzer.Analyze` 里，代码只有十行左右：三段各自判 nil、循环/调用。这种「无状态骨架 + 插件数组」的设计意味着**同一个分析器实例可以并发使用**（只要插件本身无状态），这也是字段能自带分析器、被 `analysisQueue` 并行调用的前提。

`unicode` 分词器展示了 Bleve 对 CJK 与多语言的取舍。它直接包了外部库 `blevesearch/segment`（UAX #29 词边界分割），核心循环是 `segmenter.Segment()` 逐段推进，`segmenter.Type() != segment.None` 才产出 token。构造 token 时做两件工程优化：其一，`ta`（token 数组）按 `guessRemaining(end)` 预估剩余段数预先分配一块，上限 1000——预估公式是「已处理字节 / 已产出 token 数」当平均段长，用剩余字节除以它；其二，`rv`（结果流）容量满了就切一块新的（容量翻倍但上限 256），最后把所有碎片拼起来。这两处都是为了在大输入上把分配次数压到常数级。

`convertType` 把 `segment` 库的类型映射到 `analysis.TokenType`：`Ideo` 与 `Kana` → `Ideographic`，`Number` → `Numeric`，其余 → `AlphaNumeric`。

`lowercase` 的 `toLowerDeferredCopy` 是这一层最值得读的函数。目标是「像 `bytes.ToLower` 一样正确，但尽量复用原数组」。它逐个 rune 解码、`unicode.ToLower` 求小写，若不变就跳过（只推进读写两个下标）；变了则算 `utf8.RuneLen(l)`，若新宽度大于原宽度就**放弃整体复用、把剩余部分交给 `bytes.ToLower` 然后拼一次新数组**（注释列出了仅有的两个已知案例：Ⱥ(570)→ⱥ(11365) 与 Ⱦ(574)→ⱦ(11366)，宽度 2→3）；否则 `utf8.EncodeRune(s[j:], l)` 就地写回，读写下标一起前进。末尾返回 `s[:j]`——一个缩短过的原切片，没有分配。另有一处希腊字母特判：若小写结果是 `σ` 且它是**最后一个**字符（`i+2 == len(s)`），改成词尾形式 `ς`。

`custom` 的 `AnalyzerConstructor` 展示了配置容错的一种写法：`char_filters` 与 `token_filters` 都接受 `[]string` 与 `[]interface{}` 两种类型（后者来自 JSON 反序列化），分别走 `getCharFilters`/`getTokenFilters`，并在类型不符时给出具体错误；`tokenizer` 缺失直接报「must specify tokenizer」。`getCharFilters`/`getTokenFilters` 只是「按名字逐个 `cache.CharFilterNamed`/`TokenFilterNamed`」的循环，任意一个取不到就整体失败——**这是「要么全装、要么不装」的严格语义**。

注册表是这一切的黏合剂：每个组件文件末尾都有一个 `init()` 调 `registry.RegisterTokenizer`/`RegisterTokenFilter`/`RegisterAnalyzer`，失败就 `panic`。所以「导入包」这个动作本身就完成了注册。

## 关键取舍
**源码事实：** `TokenStream` 是 `[]*Token` 切片，不是迭代器，因此 token 过滤器可以增删元素与修改 `Position`。**源码事实：** `DefaultAnalyzer` 只有三个字段，`Analyze` 是纯顺序执行，没有任何短路。**源码事实：** `standard` 分析器的 `TokenFilters` 是 `[to_lower, stop_en]` 两个，没有字符过滤器。**源码事实：** `toLowerDeferredCopy` 注释明确列出「小写后 UTF-8 变宽」的两个已知字符（570 与 574），并说明此时回退到 `bytes.ToLower`。**源码事实：** 该函数还有一条希腊字母 `σ` → `ς` 的词尾特判。**源码事实：** `unicode` 分词器的 token 数组与结果切片都做了容量预估与上限（1000 / 256）。**源码事实：** 所有组件都在 `init()` 里注册，注册失败 `panic`。

**架构推论：** 「切片而非迭代器」让过滤器的组合性最大化，代价是无法流式处理超长文本——整条链必须能放下全部 token。

**架构推论：** 「每个组件各自 init 注册 + 构造函数从 cache 按名取」形成了隐式的依赖入口：**忘记 import 某个分析器包，运行时就是「unknown analyzer」而不是编译错误**，这是 Go 插件体系的固有风险。

**架构推论：** `standard` 不带停用词之外的任何清洗，意味着「索引期与查询期必须用同一个分析器名」是一条硬约束；analyzer 名写错会导致倒排表查不到。

**架构推论：** 就地小写这个优化只对「宽度不变或变窄」成立，一旦遇到变宽就整体回退，这是「快路径 + 慢路径」的经典写法：绝大部分输入走零分配快路径，罕见输入走正确但更慢的路径。

**而有一处主核明显更强：分词元数据的持久化。** 主核 `engine/db/` 的文本模态把 token 的位置、偏移与其派生数据一起入库，可以在检索后精确定位回原文；Bleve 的 `Token.Start`/`End` 默认只用于高亮，一旦段格式不存词向量，这些位置信息就永久丢失，只能靠重新分析。

## 源码落点
| 路径 | 符号 | 作用 |
|---|---|---|
| `analysis/type.go` | `Analyzer` | 对外唯一入口：字节 → token 流 |
| `analysis/type.go` | `DefaultAnalyzer` | 三段式骨架：字符过滤 → 分词 → token 过滤 |
| `analysis/type.go` | `Tokenizer` | 分词器契约 |
| `analysis/type.go` | `TokenFilter` | token 过滤器契约 |
| `analysis/type.go` | `TokenStream` | `[]*Token`，可增删改的切片 |
| `analysis/type.go` | `Token` | 偏移 + 词项 + 词序 + 类型 + 关键字标志 |
| `analysis/type.go` | `Analyze` | 三段顺序执行的实现（无短路） |
| `analysis/tokenizer/unicode/unicode.go` | `UnicodeTokenizer` | 基于 UAX #29 词边界分割的分词器 |
| `analysis/tokenizer/unicode/unicode.go` | `Tokenize` | 逐段推进 + 两处容量预估 |
| `analysis/tokenizer/unicode/unicode.go` | `UnicodeTokenizerConstructor` | 注册表构造函数（无配置） |
| `analysis/analyzer/standard/standard.go` | `AnalyzerConstructor` | 装配 unicode + to_lower + en 停用词 |
| `analysis/analyzer/standard/standard.go` | `Name` | 注册名 `standard` |
| `analysis/analyzer/custom/custom.go` | `AnalyzerConstructor` | 按配置装配三段，tokenizer 必填 |
| `analysis/analyzer/custom/custom.go` | `getCharFilters` | 按名取字符过滤器，任一失败即整体失败 |
| `analysis/analyzer/custom/custom.go` | `getTokenFilters` | 按名取 token 过滤器，同上 |
| `analysis/token/lowercase/lowercase.go` | `LowerCaseFilter` | 无状态小写过滤器 |
| `analysis/token/lowercase/lowercase.go` | `Filter` | 逐 token 就地/半就地改写 Term |
| `analysis/token/lowercase/lowercase.go` | `toLowerDeferredCopy` | 快路径复用原数组，变宽时回退 `bytes.ToLower` |

## 参考
- [Bleve 源码仓库](https://github.com/blevesearch/bleve)
- [Bleve 文档：文本分析](https://blevesearch.com/docs/Analyzers/)
- [Unicode UAX #29 文本分段](https://www.unicode.org/reports/tr29/)
- [Go 标准库 unicode/utf8](https://pkg.go.dev/unicode/utf8)

## 与主核 / AI 的关系
主核 `engine/db/` 的文本模态与 Bleve 的分析链都在回答「怎么把一段文本变成可检索的词项」，但主核把 token 的所有派生信息都写进存储，Bleve 只保留能被倒排与高亮用到的部分。

**其一，骨架要最简、插件要最专。** `DefaultAnalyzer.Analyze` 只有十行，复杂度全在插件里。**agent 的处理流水线也该这样：编排层只写顺序与判空，每一步的能力各自封装。**

**其二，切片优于迭代器，除非有流式硬需求。** `TokenStream` 用切片让过滤器能自由增删改；代价是不能处理超长输入。**先按「一次装得下」设计，等真遇到超大输入再加流式路径。**

**其三，注册表 + init 是隐式依赖。** 每个组件自己 `init()` 注册，编译期看不出依赖，运行时报「unknown analyzer」。**agent 的工具/插件系统若采用同样模式，必须提供一个「列出所有已注册项」的诊断入口**，否则排障只能靠猜 import。

**其四，快路径 + 慢路径要显式标注边界。** `toLowerDeferredCopy` 把「哪些字符会变宽」写在注释里，于是慢路径的触发条件是可知的。**任何就地优化都必须写下它成立的前提，以及不成立时回退到哪里。**

**其五，索引期与查询期必须同链路。** 同一个字段用 `standard` 建索引、用 `keyword` 查询，结果永远是空。**把「分析器名」当作 schema 的一部分持久化**（Bleve 正是写进映射），而不是每次调用临时传。
