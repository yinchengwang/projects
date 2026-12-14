---
project: bleve
feature: stop-stem-synonym
title: 停用词、词干与同义词：词项过滤链的归一与查询期扩展
page_type: feature
schema_version: 2
refs:
  - path: analysis/token/stop/stop.go
    symbols: [Name, StopTokensFilter, Filter, StopTokensFilterConstructor]
  - path: analysis/token/porter/porter.go
    symbols: [Name, PorterStemmer, Filter, NewPorterStemmer]
  - path: analysis/lang/en/analyzer_en.go
    symbols: [AnalyzerName, AnalyzerConstructor]
  - path: analysis/lang/en/plural_stemmer.go
    symbols: [PluralStemmerName, EnglishPluralStemmerFilter, stem, isException]
  - path: document/field_synonym.go
    symbols: [SynonymField, Analyze, processSynonymData, analyzeSynonymTerm, IterateSynonyms]
  - path: search/query/query.go
    symbols: [ExtractSynonyms, BooleanQuery, MatchQuery]
  - path: search/util.go
    symbols: [FieldTermSynonymMap, MergeWith]
  - path: index.go
    symbols: [SynonymDefinition, Validate]
  - path: analysis/analyzer/custom/custom.go
    symbols: [AnalyzerConstructor, getTokenFilters]
---

# 停用词、词干与同义词：词项过滤链的归一与查询期扩展

## 先讲个场景

一个英文文档里写着 `"The dogs are running quickly"`，用户却输入 `"dog run fast"` 去搜。如果倒排索引里原样保存 `The`、`dogs`、`running`、`quickly`，这次查询几乎必然落空——词形对不上，高频虚词还把统计信号冲淡。传统全文检索的答案是三件事：把 `the`、`are` 这类虚词删掉（停用词），把 `dogs`/`dog`、`running`/`run` 收敛到同一词根（词干），再把 `quick`/`fast` 这类等价词关联起来（同义词）。

Bleve 对这三件事的处理并不在同一个层面，这是本页最需要读者建立的心智模型。**停用词和词干是索引期的 TokenFilter**，它们长在分析器的 `TokenFilters` 切片里，输入 token 流、输出变形后的 token 流，入库和查询都跑同一条链；**同义词不是 TokenFilter**，它没有出现在任何一个分析器的过滤器序列里，而是一套独立的机制：把同义词定义作为一种特殊的 `SynonymField` 写进索引，查询时由 `ExtractSynonyms` 遍历查询树、从词典读取器里取出词项的同义词，塞进 context 供各个 searcher 取用。

这个分层不是随意的。停用词和词干是对**单个词项**的确定性变换——同一个词无论在哪篇文章里都变成同一个结果，所以可以在索引期一次性算好；同义词是对**词项之间关系**的建模——关系是外部数据，会随业务词典增删，放在查询期扩展才能不改文档就调整词表。理解这一点，就理解了为什么改停用词表必须重建索引，而加一条同义词定义往往只需再索引一份同义词文档。

这一页把停用词的查表删除、两种词干器的规则、同义词的落库与查询扩展、以及两侧如何共用同一个分析器注册表逐层拆开。

## 一句话职责

`StopTokensFilter.Filter` 按 `TokenMap` 查表、就地压缩 token 流删掉停用词，`PorterStemmer.Filter` 与 `EnglishPluralStemmerFilter.Filter` 把词形归约到词根；同义词则由 `SynonymField` 落库、`ExtractSynonyms` 在查询树里扩展，两侧共用注册表里按名取出的分析器。

## 机制是什么

### 停用词：一张 TokenMap 加一次原地压缩

停用词过滤器的实现极其薄。`StopTokensFilter` 只有一个字段 `stopTokens analysis.TokenMap`，构造时由一个名字从 `registry.Cache` 里取出真正的词表——配置里写的是 `stop_token_map` 字符串，而不是词表本身。`Filter` 遍历输入流，用 `f.stopTokens[string(token.Term)]` 查表，命中的跳过，未命中的写到 `input[j]` 并递增 `j`，最后返回 `input[:j]`。注意它是**原地压缩**：不分配新的 token 切片，而是把保留项往前挪，靠切片截断表达结果。这意味着调用方拿到的底层数组与输入是同一块，任何对输入 token 的其他引用都要考虑这段复用。

### 词干：porter 与 plural 两条独立路径

Bleve 仓里有两种英文词干器，容易混淆。**`stemmer_porter`** 由 `analysis/token/porter/porter.go` 实现，调外部模块 `go-porterstemmer` 的 `StemWithoutLowerCasing`，对 `token.KeyWord` 为真的词跳过——这是保护机制，标记为关键字的词不做词干。**`stemmer_en_plural`** 由 `analysis/lang/en/plural_stemmer.go` 实现，是纯 Go 的复数词干器，把自己的 `stem` 函数作用在词上，处理 `ies→y`、`xes→x`、`oes`、`shes/sses`、`ches` 等后缀规则，并带 `oesExceptions` 与 `chesExceptions` 两张例外表（如 `shoes`、`canoes` 只去 `s`，`cliches`、`caches` 保留 `e`）。

关键在于 **默认 `en` 分析器用的是 porter，不是 plural stemmer**。`AnalyzerConstructor` 从 cache 里依次取 `unicode` tokenizer、`possessive_en`、`lowercase`、`en` 停用词、`stemmer_porter`，组成 `DefaultAnalyzer`。plural stemmer 虽然通过 `init()` 注册了，但不在 `en` 的默认序列里——想用它得在自定义分析器的 `token_filters` 里显式点名。这是一条容易被清单式描述带偏的事实：说「Bleve 用词干处理单复数」是对的，但要知道默认那条链走的是 Porter。

### 同义词：独立字段而非过滤器

同义词的实现绕开了 TokenFilter 抽象。`SynonymField` 实现索引字段接口，但 `AnalyzedTokenFrequencies()` 返回 `nil`、`Value()` 返回 `nil`、`EncodedFieldType()` 返回 `'y'`、`AnalyzedLength()` 返回 `0`——它不产生普通词项，只在 `Analyze()` 里把 `input` 与 `synonyms` 两组词分别过分析器，然后用 `processSynonymData` 生成 `map[string][]string`：给了 `input` 就是单向映射（每个 input 指向同一组 synonyms），没给 `input` 就是双向等价（每个词指向其余全部词）。`analyzeSynonymTerm` 有个严格约束——分析器必须把术语切成**恰好一个 token**，否则返回空串被丢弃，这是为了避免把多词短语拆散成不可控的映射。

<figure class="wiki-viz" data-viz="bleve-stop-stem-chain" data-kind="flow-chart" data-title="词项过滤链上停用词与词干的先后分支：先去虚词再归约词形才不会把 the 变成 the"></figure>

### 查询期扩展：从查询树到 context

查询侧的入口是 `ExtractSynonyms`。它接收 `mapping.SynonymMapping`、`index.ThesaurusReader`、查询树和一个 `FieldTermSynonymMap`，递归遍历 `BooleanQuery` 的四个子句、`ConjunctionQuery`、`DisjunctionQuery`，以及 `FuzzyQuery`、`MatchQuery`/`MatchPhraseQuery`、`TermQuery` 等叶子。对每个词项，先用 `SynonymSourceForPath(field)` 找到该字段绑定的同义词源，再用 `AnalyzerNameForPath(field)` 找到分析器（空名时用默认搜索字段），从词典读取器里取出同义词列表填进 map。结果通过 `search.FieldTermSynonymMapKey` 写进 context，`TermSearcher`、`PhraseSearcher` 等最终执行词项匹配的 searcher 在起手时从 context 取回扩展表，把词项展开成一组成员一起搜——前缀、模糊、正则查询最终都落到 `TermSearcher` 上消费这张表。

## 数据结构长什么样

### StopTokensFilter 与 TokenMap

```go
type StopTokensFilter struct {
    stopTokens analysis.TokenMap
}
```

`analysis.TokenMap` 是 `map[string]struct{}` 形态的集合，查表复杂度 O(1)。这个结构刻意做得极薄：过滤器本身不持有词表内容，只持有一个指向注册表的「名字解析结果」。构造发生在分析器定义阶段——配置里写 `stop_token_map: "en_stop"`，`StopTokensFilterConstructor` 用这个名字去 cache 里取真实的 `TokenMap`，取不到就报错。所以词表是共享的、不可变的，多个分析器可以指向同一张表而不用各存一份。

`Filter` 的写游标 `j` 从头到尾只增不减，遇到停用词就跳过不写。读游标是 `range input`，两个游标同向前进，写永远不快于读——这是原地压缩能成立的前提。被跳过的 token 留在数组尾部，靠最后的 `input[:j]` 截掉。对下游来说，返回的切片长度正确、顺序保持，但底层数组的后半段仍残留着旧元素；只要没有别的引用指向这段区域，就没有任何可见影响。这是 Bleve 分析链里「一次性消费 token 流」约定的具体体现：过滤器不去防御性地复制，而是把性能收益建立在调用契约上。

词表内容按语言分散在各处：`analysis/lang/en/stop_words_en.go` 定义 `EnglishStopWords`，其他语言各有自己的 `stop_words_*`。`en` 分析器的 `StopName` 过滤器通过 `cache.TokenMapNamed(StopName)` 拿到对应词表，是一种「注册名即配置」的风格——想知道 `en` 分析器删了哪些词，要去看这个词表注册了什么，而不是看分析器构造代码。

### 两种词干器的字段形态

`PorterStemmer` 和 `EnglishPluralStemmerFilter` 都是空结构体——它们无状态，靠方法内的局部变量工作，可以被多个分析器、多个 goroutine 并发调用而无需加锁。差别只在算法：`PorterStemmer.Filter` 走外部库并尊重 `token.KeyWord`；`EnglishPluralStemmerFilter.Filter` 逐 token 调 `stem`，不检查 `KeyWord`。后者是早期纯 Go 实现的遗留选择，用在需要避免外部依赖的场景。

### SynonymField 的关键字段

```go
type SynonymField struct {
    name              string
    analyzer          analysis.Analyzer
    options           index.FieldIndexingOptions
    input             []string
    synonyms          []string
    numPlainTextBytes uint64
    synonymMap        map[string][]string
}
```

`options` 默认取 `DefaultSynonymIndexingOptions`，值为 `index.IndexField`。`synonymMap` 在 `Analyze()` 里填充，之后由 `IterateSynonyms` 暴露给索引层遍历。它不进倒排 posting，也不进 stored，是一份纯粹的「词典关系」数据。

### FieldTermSynonymMap 的三层结构

`search/util.go` 里定义为 `map[string]map[string][]string`：第一层字段名，第二层词项，第三层同义词列表。`MergeWith` 把另一张表并进来——字段不存在就建，词项已有就 `append` 追加。这个结构服务于预搜索：多个索引各自跑一次 `ExtractSynonyms`，结果通过 `MergeWith` 汇总，再由 `synonymPreSearchResultProcessor` 写回 `SearchResult.SynonymResult`，供最终搜索阶段统一使用。

### en 分析器的固定序列

| 顺序 | 组件 | 注册名 | 作用 |
|---|---|---|---|
| 1 | tokenizer | `unicode` | 按 Unicode 词边界切 token |
| 2 | token filter | `possessive_en` | 去 `'s` 所有格，支持三种撇号 |
| 3 | token filter | `lowercase` | 转小写 |
| 4 | token filter | `en` 停用词 | 查 `en` 词表删除虚词 |
| 5 | token filter | `stemmer_porter` | Porter 词干归约 |

这个顺序有依赖：所有格与小写必须在停用词之前，否则 `The's` 或 `THE` 查不到词表；停用词必须在词干之前，否则虚词被词干变形后可能逃过查表。

### 同义词定义如何变成一条索引文档

索引侧对同义词的处理藏在一个很容易被忽略的细节里：`Batch.IndexSynonym` 并不往普通文档字段里写东西，而是造一份 `NewSynonymDocument(id)`——它与 `NewDocument` 的差别只是不初始化 `CompositeFields`，其余字段列表完全一样。真正特殊的是塞进去的字段类型：`NewSynonymField` 造出的 `SynonymField` 虽然满足索引字段接口，但 `Value()` 返回 `nil`、`AnalyzedTokenFrequencies()` 返回 `nil`、`AnalyzedLength()` 返回 `0`，只有 `EncodedFieldType()` 返回独特的 `'y'`。底层索引看到这个类型字节，就知道这不是一条要进倒排的 posting，而是一份要交给同义词读取器的词典关系。

这种设计把「词典」也变成了数据：同义词定义像普通文档一样有 id、有 collection、能批量写入、能随索引一起持久化。运维增删一条同义词，不必改代码、不必重建全部业务文档，只要 `IndexSynonym` 写一条新定义。collection 字段提供命名空间——同一个索引里可以有多个互不相干的同义词集合，字段通过 `SynonymSource` 的 `collection` 指向其中一个。这是把「关系数据」塞进「文档模型」的一个干净范例，代价是查询期必须多一次词典查找。

## 怎么实现的

### 第一步：en 分析器的装配

`en.AnalyzerConstructor` 依次调 `cache.TokenizerNamed(unicode.Name)`、`cache.TokenFilterNamed(PossessiveName)`、`cache.TokenFilterNamed(lowercase.Name)`、`cache.TokenFilterNamed(StopName)`、`cache.TokenFilterNamed(porter.Name)`。任何一个取不到都直接返回错误，最后组装成 `analysis.DefaultAnalyzer` 并把 `TokenFilters` 按上表顺序填好。`init()` 里用 `registry.RegisterAnalyzer(AnalyzerName, AnalyzerConstructor)` 注册，名字是常量 `"en"`。

### 第二步：停用词的原地压缩

`StopTokensFilter.Filter` 用 `j` 作写游标遍历 `input`：命中 `stopTokens` 就跳过，未命中就 `input[j] = token; j++`。返回 `input[:j]`。没有额外分配、没有新建切片，代价是输入数组被就地改写——如果调用方还持有原切片的另一份引用，会看到被打乱的顺序。

### 第三步：porter 词干与关键字保护

`PorterStemmer.Filter` 对每个 token 先判 `token.KeyWord`，为真则原样放过；否则把 `token.Term` 用 `bytes.Runes` 转成 rune 切片，调 `porterstemmer.StemWithoutLowerCasing` 归约，再用 `analysis.BuildTermFromRunes` 写回。名字里的 `StemWithoutLowerCasing` 说明它假设输入已小写——这正是 lowercase 过滤器排在它前面的原因。

### 第四步：plural 词干的后缀规则

`EnglishPluralStemmerFilter.Filter` 逐 token 调 `stem`。`stem` 先把词转成小写 rune 切片，长度小于 3 或末字不是 `s` 就原样返回；否则看倒数第二个字符：`u`/`s` 结尾不动，`e` 结尾走 `ies→y`、`xes`、`oes`、`shes/sses`、`ches` 等分支，命中例外表时只去 `s`，不命中则去 `es`；其余走 `default` 只去末尾 `s`。`isException` 从词尾往前逐字符比对例外表，属于保守规则——宁可少归约也不误改。

### 第五步：同义词定义的索引

`SynonymDefinition` 有两个字段：`Input` 与 `Synonyms`。`Validate` 只检查 `Synonyms` 非空。`Batch.IndexSynonym(id, collection, definition)` 先做类型断言确认 mapping 实现了 `SynonymMapping`，否则返回 `ErrorSynonymSearchNotSupported`；然后 `document.NewSynonymDocument(id)` 造文档，调 `MapSynonymDocument` 按 collection 找到 `SynonymSource`，取到它的 `AnalyzerName`，为名字造 `NewSynonymField` 并加入文档。`SynonymSourceConstructor` 在构造期用 `cache.AnalyzerNamed(analyzer)` 校验分析器存在，拼错名字当场报错。

### 第六步：查询树的递归扩展

`ExtractSynonyms` 对 `BooleanQuery` 递归处理 `Must`/`Should`/`MustNot`/`Filter` 四个子句，对合取与析取递归处理每个子节点。叶子节点先 `resolveFieldAndSource`（空字段回退到 `DefaultSearchField`）拿到字段与同义词源，`source` 为空就跳过；再用 `handleAnalyzer` 取分析器（空名回退到 `AnalyzerNameForPath`），分析查询词后把词项与同义词列表填进 `FieldTermSynonymMap`。

### 第七步：searcher 消费扩展表

`TermSearcher.Next`、`PhraseSearcher.Next` 等在起手时从 `ctx.Value(search.FieldTermSynonymMapKey)` 取出 `FieldTermSynonymMap`，若该字段该词项有同义词，就把它们一起纳入搜索。前缀、模糊与正则查询最终生成的 `TermSearcher` 也走同一条取表路径。这样查询扩展对上层查询类型透明——查询树不必改写，只在执行层多搜几个词。中间若有预搜索，`synonymPreSearchResultProcessor` 负责把各索引的 `SynonymResult` 通过 `MergeWith` 合并后写回，避免多索引各自扩展结果不一致。

<figure class="wiki-viz" data-viz="bleve-analyzer-registry-share" data-kind="graph-relate" data-title="查询侧与索引侧共用同一分析器注册：名字一换两边都查不到"></figure>

## 一次操作里数据怎么变

以 `en` 分析器处理 `"The dogs are running"` 为例，输入经 `unicode` tokenizer 切成四个 token，再依次过四个过滤器：

| 阶段 | The | dogs | are | running |
|---|---|---|---|---|
| tokenizer | The | dogs | are | running |
| possessive_en | The | dogs | are | running |
| lowercase | the | dogs | are | running |
| en 停用词 | （删除） | dogs | （删除） | running |
| stemmer_porter | — | dog | — | run |

四个 token 经过删除与归约，最终入库的是 `dog` 与 `run` 两个词项。`the` 与 `are` 在第三到第四步之间被原地压缩掉，数组长度从 4 变 2；`dogs` 与 `running` 在第五步改写 `Term` 字节，位置与偏移保持不变——词干只改词面，不改 token 的坐标，高亮仍能标回原文。

<figure class="wiki-viz" data-viz="bleve-stem-state-diff" data-kind="state-diff" data-title="同一词在加词干过滤器前后的词项：dogs 与 dog 收敛到同一 Posting"></figure>

### 同义词查询的一次展开

假设同义词源里定义了 `quick → [fast, speedy]`（单向），查询 `MatchQuery{Field: "body", Match: "quick"}`。`ExtractSynonyms` 走到 `MatchQuery` 分支，用 `AnalyzerNameForPath("body")` 找到分析器（比如 `en`），把 `quick` 分析成 `quick`（porter 不改它），查词典读取器得到 `[fast, speedy]`，填成 `{"body": {"quick": ["fast", "speedy"]}}`。`MatchQuery.Searcher` 自己也用同一个分析器把 `quick` 分析成 term，造出 `TermSearcher`；后者从 context 取回扩展表，额外搜 `fast` 与 `speedy`。三路结果按打分合并，用户不必在查询串里写 OR。

### 双向同义词的差别

若定义时没给 `Input` 只给 `Synonyms: [quick, fast, speedy]`，`processSynonymData` 会生成三对映射：`quick→[fast, speedy]`、`fast→[quick, speedy]`、`speedy→[quick, fast]`。此时搜任意一个词都能召回另两个。单向映射适合「技术术语→口语表达」这种有方向的关系，双向适合同义词典。

双向同义词一旦命中就会显著改变召回的结果集。假设一个文档写的是 `speedy`，用户查的是 `quick`：文档倒排里存的是 `speedy`，查询经分析器得到 `quick`。若没有同义词扩展，这条文档不会命中；有了双向映射，`ExtractSynonyms` 会把 `quick` 展开成 `[fast, speedy]`，`TermSearcher` 在 context 里取到这张表，把 `speedy` 的 posting 一起取回来。命中文档原有的 `Term` 仍是 `speedy`，但排序时按查询词 `quick` 打分——扩展发生在查询执行层，不改写文档，也不改写查询树，只是让叶子 searcher 多搜几个词再合并。

### 多词术语的丢弃

`analyzeSynonymTerm` 要求分析器输出恰好一个 token。像 `"New York"` 经过 `en` 分析器会变成 `new`、`york` 两个 token，于是被丢弃，不进同义词映射。想支持多词同义关系，必须换用 `keyword` 分析器让整段成为一个 token——这是配置层面的约束，不是代码的 bug。

## 关键取舍

### 取舍一：停用词原地压缩而非新建切片

`input[:j]` 省一次分配，代价是改写输入数组。分析链里 token 流通常是一次性消费的，这个前提让原地操作安全；但若某个自定义过滤器在下游还引用着上游切片的完整形态，就会读到被挪动的元素。Bleve 用「过滤器链式顺序消费」的约定换掉了这次分配。

### 取舍二：默认 porter 而非更精细的词典词干

Porter 算法规则简单、覆盖广、无需词典，适合通用英文文本；代价是过度归约（`relational` 与 `relation` 可能撞在一起）和例外词处理粗糙。plural stemmer 规则更保守但只管复数，且默认不在 `en` 链里——需要时得自己组自定义分析器。

### 取舍三：同义词放查询期而非索引期重写

索引期把同义词写进 posting 会让查询零成本，但每次改词典都要重建全部文档；查询期扩展让词典可独立增删，代价是每次查询多搜几个词、打分要合并。Bleve 选后者，把「词典是活数据」这个现实放在第一位。

### 取舍四：分析器名共用注册表

索引侧 `mapping/field.go` 的 `analyzerForField` 与查询侧 `MatchQuery.Searcher` 的 `AnalyzerNameForPath` 都通过 `cache.AnalyzerNamed` 按名取同一个实例。好处是两侧必然一致；代价是分析器配置成了索引契约的一部分——换名字或换过滤器组合，老索引的 posting 与新查询的 term 就对不上，必须重建。

## 边界与常见误解

**误解一：以为同义词是一种 TokenFilter。** 不是。它不在任何分析器的 `TokenFilters` 里，走的是 `SynonymField` + `ExtractSynonyms` 的独立路径。

**误解二：以为 `en` 分析器默认用 plural stemmer。** 默认用的是 `stemmer_porter`；`stemmer_en_plural` 虽已注册但不在默认序列。

**误解三：以为停用词过滤器会新建切片。** 它在 `input` 上原地压缩，返回 `input[:j]`。

**误解四：以为词干过滤器会改 token 的 Start/End。** 它只改 `Term` 字节，偏移与位置不变，高亮仍能标回原文。

**误解五：以为同义词可以做成多词短语。** `analyzeSynonymTerm` 要求分析器输出恰好一个 token，`"New York"` 会被丢弃；要多词得换 `keyword` 分析器。

**误解六：以为给了 `Input` 就能双向扩展。** 给了 `Input` 是单向映射；只有省略 `Input`、只给 `Synonyms` 才是双向等价。

**误解七：以为 `stemmer_porter` 会自己转小写。** 它调 `StemWithoutLowerCasing`，依赖 `lowercase` 过滤器排在前面。

**误解八：以为所有格过滤只在词尾是小写 s 时生效。** 它同时处理 `s` 与 `S`，并支持直撇号、右单引号、全角撇号三种字符。

**误解九：以为停用词表可以直接写在分析器配置里。** 配置里只写 `stop_token_map` 名字，词表要通过 `cache.TokenMapNamed` 单独注册。

**误解十：以为改同义词定义必须重建索引。** 同义词是独立文档，可以单独 `IndexSynonym` 增量写入；这与改停用词表必须重建是相反的操作。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `analysis/token/stop/stop.go` | `StopTokensFilter.Filter` | 按 TokenMap 原地压缩删除停用词 |
| `analysis/token/porter/porter.go` | `PorterStemmer.Filter` | 调外部 porter 算法、尊重 KeyWord |
| `analysis/lang/en/analyzer_en.go` | `AnalyzerConstructor` | en 分析器的五段固定序列 |
| `analysis/lang/en/plural_stemmer.go` | `stem` / `isException` | 复数后缀规则与例外表 |
| `analysis/analyzer/custom/custom.go` | `AnalyzerConstructor` | 从配置装配自定义过滤器链 |
| `document/field_synonym.go` | `SynonymField.Analyze` | 同义词术语分析与映射生成 |
| `search/query/query.go` | `ExtractSynonyms` | 递归遍历查询树扩展同义词 |
| `search/util.go` | `FieldTermSynonymMap` | 字段→词项→同义词的三层表 |
| `index.go` | `SynonymDefinition` | 单向/双向同义词定义与校验 |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`StopTokensFilter`、`PorterStemmer`、`SynonymField` 与 `ExtractSynonyms` 的符号出处。
- [Bleve 分析器文档](https://blevesearch.com/docs/Analyzers/)：`en` 分析器的过滤器组合与自定义分析器配置。
- [Bleve 同义词文档](https://github.com/blevesearch/bleve/blob/master/docs/synonyms.md)：同义词定义、collection 与查询扩展的配置说明。
- [Porter Stemming Algorithm](https://tartarus.org/martin/PorterStemmer/)：`stemmer_porter` 所依据的经典词干算法。
- [go-porterstemmer](https://github.com/blevesearch/go-porterstemmer)：`StemWithoutLowerCasing` 的 Go 实现来源。

## 与主核 / AI 的关系

主核（`engine/db/`）没有独立的分析链抽象，全文检索走的是简单分词；Bleve 把停用词、词干与同义词做成三个可插拔面。五条工程启示：

1. **确定性变换进索引期，关系型数据进查询期。** 停用词和词干对每个词是纯函数，索引期算一次即可；同义词是词间关系，放查询期才能独立增删。给 agent 设计检索时要按这个标准切分，而不是把所有「文本处理」塞进同一条流水线。
2. **原地压缩是约定依赖的优化。** `input[:j]` 省分配，但要求下游不持有上游切片的完整引用。这类优化在封闭管线里安全，在开放插件体系里要写明契约。
3. **注册名就是契约。** 两侧按同一个名字从 cache 取分析器，一致性靠名字保证；代价是配置变更必须重建索引。给 agent 持久化分析器配置时，要把分析器名当成 schema 的一部分版本化。
4. **默认组合与可用组件要分清。** `stemmer_en_plural` 已注册但不在 `en` 默认链里——清单式描述容易把「可用」说成「默认启用」。选型时要读实际构造代码，而不是看注册了哪些插件。
5. **同义词的方向性是显式设计。** `Input` 非空就是单向、为空就是双向，这个约定让一套结构覆盖两种语义。给 agent 做词表映射时，方向性应像这里一样由数据形态表达，而不是靠额外布尔开关。
