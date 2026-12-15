---
project: qdrant
feature: full-text-tokenizer-stopwords
title: 全文索引：文本 Tokenizer 与停用词
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/index/field_index/full_text_index/tokenizers/mod.rs
    symbols: [Tokenizer, TokenizerTextKind, TokenizerType, WhiteSpaceTokenizer, WordTokenizer, PrefixTokenizer, tokenize_doc, tokenize_query]
  - path: lib/segment/src/index/field_index/full_text_index/tokenizers/tokens_processor.rs
    symbols: [TokensProcessor, MAX_TOKEN_CHARS, truncate_to_max_token_chars, process_token_cow, is_stopword]
  - path: lib/segment/src/index/field_index/full_text_index/stop_words/mod.rs
    symbols: [StopwordsFilter, shared, add_language_stopwords, is_stopword]
  - path: lib/segment/src/data_types/index.rs
    symbols: [TextIndexParams, TokenizerType, Language, StopwordsSet, StopwordsInterface]
  - path: lib/segment/src/index/field_index/full_text_index/inverted_index/mod.rs
    symbols: [InvertedIndex, register_token, TokenId, TokenSet, Document, ParsedQuery, ARRAY_BOUNDARY_SENTINEL]
  - path: lib/segment/src/index/field_index/full_text_index/read_ops.rs
    symbols: [filter, estimate_cardinality, parse_condition_query]
---

# 全文索引：文本 Tokenizer 与停用词

## 先讲个场景

一个文档集合里每条点存着标题和正文，用户敲进 `"quick brown fox"` 想找出含这些词的文档，或者用 `"the quick"` 做短语查询。如果数据库把整段文本当字符串做等值比较，查询必须一字不差；如果逐点把文本取出来做子串匹配，一百万个点就要扫一百万次。全文索引的解法是先把文本切成词项，再把词项映射到倒排桶——每个词项一个桶，桶里装着含有该词的点。查询时把查询文本用同一套规则切成词项，直接开对应词项的桶取点，跟"词项在文档里的位置"无关。

这里有一个容易被忽略但决定成败的前提：写入和查询必须用**同一套分词规则**。如果入库时把 "The Quick" 切成 `the`、`quick`，查询时却切成 `The`、`Quick`（大小写不同），两个词项对不上，倒排桶就白建了。qdrant 把这套规则封装进 `Tokenizer`：它读 `TextIndexParams` 里的 tokenizer 类型、是否小写、是否 ASCII 折叠、停用词表、词干器、最小最大词长，生成一串处理后的词项。停用词表是其中重要的一环——把 `the`、`a`、`的` 这类High频但低区分度的词直接丢掉，既省倒排空间，又避免常用词桶变成几乎全集。理解这一页，要抓住"文本 → 切词 → 逐词处理 → 词项 ID → 倒排桶"这条链，以及每一步的可选开关。

<figure class="wiki-viz" data-viz="qdrant-full-text-tokenize-to-posting" data-kind="step-machine" data-title="一段文本经分词去停用词进倒排的推进过程"></figure>

## 一句话职责

文本字段建全文索引后由 `Tokenizer` 按配置的 tokenizer 类型切词，每个词经 `TokensProcessor` 做截断、ASCII 折叠、小写、停用词过滤、词干化与长度过滤，再由 `InvertedIndex::register_token` 映射成 `TokenId` 写进倒排；查询用同一套规则把文本变成词项集合，按词项精确命中倒排小桶。

## 机制是什么

### 它解决什么

**第一，把文本变成可索引的词项流。** `Tokenizer::tokenize` 按 `TokenizerTextKind`（Document/Query/RankingQuery/Phrase）分流，最终在 `tokenize_unfiltered` 里按 `TokenizerType` 选具体切词器：`Whitespace` 按空白切、`Word` 按非字母数字字符切（默认）、`Multilingual` 用 charabia 检测语言并分词（日语另走 vaporetto）、`Prefix` 生成前缀 ngram、`Code` 按代码标识符切分。切出来的每个词交给回调，由调用方决定怎么存。

**第二，对每个词应用统一的处理流水线。** `TokensProcessor::process_token_cow` 是串行的几步：先截断到 `MAX_TOKEN_CHARS = 1024`（防止长 URL 拖慢词干化），再按开关做 ASCII 折叠（重音字母归一）、小写化、停用词过滤、词干化，最后按 `min_token_len`/`max_token_len` 判长度。任一步把词丢掉，该词就不进索引。这条流水线对写入和查询是同一份——所以两边词项必然对齐。

**第三，用停用词表把高频虚词挡在索引之外。** `StopwordsFilter` 从 `StopwordsInterface` 构建：可以是单一 `Language`，也可以是 `StopwordsSet`（多语言集合加自定义词）。`Language` 枚举有阿拉伯语、汉语、英语、法语、德语、日语等二十多种。构建时按 `lowercase` 决定词表是否也转小写——`Tokenizer::new_from_text_index_params` 把 lowercase 传进 `StopwordsFilter::shared`，保证"查询时小写化的词"能命中"同样小写化的停用词表"。`shared` 用 `LazyLock<[RwLock<Shared>;2]>` 按 lowercase 分两张表缓存，条目存 `Weak` 引用，同一配置的多个 tokenizer 共享一份过滤表——查询每请求都建 tokenizer，省掉反复填表成本。

**第四，词项进倒排是"字符串到整数 ID"的映射。** `InvertedIndex::register_token` 在 `vocab: HashMap<String, TokenId>` 里查字符串：见过就返回原 ID，没见过就分配 `vocab.len()` 作为新 ID（TokenId 是 u32）。文档的词项集合存成 `TokenSet`——其内部 `Vec<TokenId>` 在 `FromIterator` 时排序去重，因此能 `binary_search`，`has_subset`/`has_any` 都是对每个子集词做查找。保留词序的 `Document` 则用于短语匹配，`has_phrase` 用 `windows(phrase.len())` 找连续子序列。

### 它不解决什么

- **不做模糊匹配或编辑距离纠错。** 命中就是词项精确相等；拼错的词变成一个独立词项，只有含同样拼写的文档才命中。`Prefix` tokenizer 提供的是前缀扩展，不是纠错。
- **不保留原始文本。** 索引里只有词项 ID 与倒排桶，原文仍在 payload；要回显得去 payload 取。
- **不对所有语言一视同仁。** 停用词表按语言给，`Word` tokenizer 只是按字母数字切分，不会做语言特定的词干化；要用词干或多语切词得显式配 `stemmer` 或 `Multilingual`。
- **不让查询跨数组元素做短语匹配。** 数组相邻元素间插一个 `ARRAY_BOUNDARY_SENTINEL = "\x00"`，查询词里永远不含这个哨兵，所以短语不会跨元素连起来。
- **不把停用词从原文里删掉。** 只是不把它们放进索引词项流；payload 里的文本原样保留。

### 上下游是谁

- **参数层**：`data_types/index.rs` 定义 `TextIndexParams`（tokenizer、min/max_token_len、lowercase、ascii_folding、stopwords、stemmer、memory 等）、`TokenizerType` 五型、`Language` 枚举与 `StopwordsSet`。
- **分词层**：`tokenizers/mod.rs` 的 `Tokenizer` 与四种具体切词器；`tokens_processor.rs` 的 `TokensProcessor` 处理流水线与 `MAX_TOKEN_CHARS`。
- **停用词层**：`stop_words/mod.rs` 的 `StopwordsFilter` 与各语言词表常量（如 `ENGLISH_STOPWORDS`、`CHINESE_STOPWORDS`）。
- **倒排层**：`inverted_index/mod.rs` 的 `InvertedIndex`、`register_token`、`TokenId`、`TokenSet`、`Document` 与 `ParsedQuery`。
- **查询层**：`read_ops.rs` 的 `filter`、`estimate_cardinality`、`parse_condition_query`，把 `Match::Text`/`Match::Phrase`/`Match::TextAny` 变成 `ParsedQuery` 再交给索引。

<figure class="wiki-viz" data-viz="qdrant-full-text-tokenizer-language-matrix" data-kind="matrix-grid" data-title="各语言分词器与停用词表适用对照矩阵"></figure>

## 数据结构长什么样

### TextIndexParams：分词行为的配置入口

`TextIndexParams` 的字段包括：`r#type: TextIndexType`（目前只有 `Text`）、`tokenizer: TokenizerType`、`min_token_len`/`max_token_len: Option<usize>`、`lowercase: Option<bool>`（默认 true）、`ascii_folding: Option<bool>`（默认 false）、`phrase_matching`、`stopwords: Option<StopwordsInterface>`、`memory`、`stemmer`、`scoring`、`nested` 等；`on_disk` 已废弃，由 `memory` 覆盖。`TokenizerType` 五型：`Prefix`、`Whitespace`、`Word`（默认）、`Multilingual`、`Code`。`StopwordsInterface` 要么是单一 `Language`，要么是 `StopwordsSet { languages: Option<BTreeSet<Language>>, custom: Option<BTreeSet<String>> }`——多语言词表与自定义词可合并。

### Tokenizer 与 TokenizerTextKind

`Tokenizer` 只有两个字段：`tokenizer_type` 与 `tokens_processor`，前者决定"怎么切"，后者决定"切完怎么处理"，两者正交。构造有两条路：`new(tokenizer_type, tokens_processor)` 直接给已备好的处理器；`new_from_text_index_params(params)` 从声明式参数一步步拼出处理器——取 lowercase 默认 true、ascii_folding 默认 false，`StopwordsFilter::shared(stopwords, lowercase)` 拿共享过滤表，`Stemmer::from_algorithm(stemmer)` 拿可选词干器，连同 min/max 长度交给 `TokensProcessor::new`。把参数解析集中在一处的意义是：写入侧与查询侧只要都用 `new_from_text_index_params` 或同一份处理器，词项空间就必然一致。

`TokenizerTextKind` 四型：`Query`（过滤查询，每个词都必须在文档里）、`RankingQuery`（打分查询，允许文档缺词）、`Document`（入库文本）、`Phrase`（短语查询，要求顺序一致）。kind 不只是标记，它真的改变切词行为：`Prefix` 对 Document 生成所有前缀、对 Query 只取最大前缀；`Code` 对 Document 与 RankingQuery 产出拼接标识符、对 Query 与 Phrase 只用子词。`tokenize` 对 Document 直接走 `tokenize_unfiltered`；对 Query/RankingQuery/Phrase 则在回调前过滤掉 `ARRAY_BOUNDARY_SENTINEL`，让查询永远不跨数组元素。`tokenize_doc`/`tokenize_query`/`tokenize_ranking_query` 是常用入口，分别传对应 kind；`tokenize_doc_detached` 还额外报告词是否"脱离"文档词序（只有 Code 的拼接标识符是），供短语匹配排除它们。

### TokensProcessor：一条可开关的处理流水线

`TokensProcessor` 的字段是 `lowercase`、`ascii_folding`、`stopwords_filter: Arc<StopwordsFilter>`、`stemmer: Option<Stemmer>`、`min_token_len`、`max_token_len`。`process_token_cow` 的顺序是：空词直接 `None` → 截断到 `MAX_TOKEN_CHARS`（=1024，只截字符不丢词，长 URL 仍能按开头搜到）→ ASCII 折叠 → 小写 → 停用词判断（是则 `None`）→ 词干化 → 长度判断（低于 min 或超过 max 则 `None`，用 `chars().count()` 按字符数算）→ 返回处理后的 `Cow<str>`。注意 `is_ascii_lowercase_only()` 的快速路径判断：没有停用词、没词干、没长度限制时，ASCII 词除了可选小写什么都不用做——这是给高频简单文本留的优化。整条流水线全用 `Cow<str>`：不需要改写时借用原串，需要小写/折叠/词干时才分配新串，省掉大量拷贝。

### StopwordsFilter 的共享缓存

`StopwordsFilter` 内部是 `AHashSet<String>`。`shared(option, lowercase)` 用静态 `LazyLock<[RwLock<Shared>;2]>`：索引 0 存 `lowercase=false` 建的过滤表，索引 1 存 `lowercase=true` 的表，按 lowercase 分表是为了让查找时能借用配置，只有插入时克隆。条目是 `Weak<StopwordsFilter>`，过滤表的生命周期跟着用它的文本索引走，弱引用失效时顺手清理。`new` 对 `StopwordsInterface::Language(lang)` 调 `add_language_stopwords`，对 `Set` 则遍历 `languages` 加各语言词表、再把 `custom` 里的自定义词加进去——所有词都按 lowercase 参数归一化后存。

### TokenId、TokenSet 与倒排桶

`TokenId = u32` 是词项的内部编号。`TokenSet(Vec<TokenId>)` 在构造时排序去重，所以 `contains` 是二分查找，`has_subset` 要求子集每个词都在，`has_any` 要求至少一个在——空子集都返回 false。`Document(Vec<TokenId>)` 保留顺序与重复，`has_phrase` 用滑动窗口比对。`ParsedQuery` 三型：`AllTokens`（全部词都要在，子集判定）、`AnyTokens`（任一词在）、`Phrase`（顺序短语）。`ARRAY_BOUNDARY_SENTINEL = "\x00"` 作为普通词注册进词表，占据文档里的一个位置，阻止短语跨数组元素匹配——没有任何 tokenizer 会产生这个词，用户查询里也不会有。

<figure class="wiki-viz" data-viz="qdrant-full-text-posting-bucket-state" data-kind="collection-state" data-title="某词项倒排桶此刻装的点集合状态"></figure>

## 怎么实现的

### 第一步：从参数构造 Tokenizer

`Tokenizer::new_from_text_index_params` 把参数拆开：`lowercase` 默认 true，`ascii_folding` 默认 false，然后 `StopwordsFilter::shared(stopwords, lowercase)` 拿到共享过滤表，`Stemmer::from_algorithm(stemmer)` 拿可选词干器，连同 min/max 长度交给 `TokensProcessor::new`，最后 `Self::new(tokenizer_type, tokens_processor)`。这一步把声明式配置变成一条可执行的切词流水线。

### 第二步：按 kind 与类型切词

`tokenize_unfiltered` 按 `TokenizerType` 分派。`Whitespace` 用 `split_whitespace`；`Word` 用 `split(|c| !char::is_alphanumeric(c))`；`Multilingual` 交给 `MultilingualTokenizer::tokenize`——它先用 charabia 检测文字系统，拉丁文字直接分词、日语用 vaporetto 切词、其余走 charabia 的 lemma 归一化；`Prefix` 对文档生成从 `min_ngram` 到 `max_ngram` 的所有前缀，对查询只取最大前缀且不过停用词（源码注释解释：边打字边搜时 partial 词也要能命中）；`Code` 对文档和排序查询产出"子词 + 拼接标识符"，对过滤查询和短语只用子词，让精确标识符在排序时排前。

### 第三步：逐词跑处理流水线

每个切出来的词经 `process_token(token, true)`（Prefix 的文档路径传 false 以保留前缀处理差异）。流水线按上一节的顺序跑：截断、折叠、小写、停用词、词干、长度。停用词在这里被直接丢弃——例如英文文本里的 `the`、`and` 在配了英文停用词表后不会进倒排，中文的 `的`、`了` 同理。这是"停用词省倒排空间"的实际发生点：它们在进入词表之前就被挡掉。

### 第四步：注册词项并写倒排

`InvertedIndex::register_token` 把处理后的字符串词映射到 `TokenId`： vocab 里查到就用旧 ID，查不到就分配新 ID。文档的 TokenId 序列要么存成排序去重的 `TokenSet`（用于包含判定），要么存成保序的 `Document`（用于短语判定）。`MutableInvertedIndexBuilder::add_point` 对每个入库点 `register_tokens` 后写进该点的倒排记录；点最终归入各词项的倒排桶——同一个词项出现在多个点时，这些点共享一个桶，`collection-state` 图展示的就是某个桶此刻的点集。

### 第五步：查询侧用同一套规则解析

`read_ops::filter` 先 `parse_condition_query`：`Match::Text` 走 `parse_text_query` 得 `AllTokens`（所有词都要在），`Match::TextAny` 得 `AnyTokens`，`Match::Phrase` 得 `Phrase`。解析时用同一个 `Tokenizer` 的 `tokenize_query`，所以查询词经过一样的小写/折叠/停用词/词干处理，与入库词项对齐。若查询全是停用词（解析后词项集为空），`parse_text_query` 返回 `None`，`filter` 返回空迭代器；`estimate_cardinality` 则返回 `CardinalityEstimation::exact(0)` 并保留 primary clause，避免退化成全库逐点校验。

### 第六步：按词项开桶命中

`filter_query` 拿解析后的词项集开倒排：`AllTokens` 取所有词项倒排桶的交集、`AnyTokens` 取并集、`Phrase` 用保序 Document 的 `windows` 判定。命中点集直接来自倒排桶——罕见词的桶小，交集运算很快；常用词的桶大，交并集成本随之上升。这就是"全文查为什么罕见词快、常用词慢"的根源：查询代价正比于打开的词项桶大小之和，而停用词表把最大的一批桶直接移除了。

### 第七步：共享过滤表与生命周期

查询每请求都新建一个 tokenizer，若每次都填停用词表，成本远高于查询本身。`StopwordsFilter::shared` 用按 lowercase 分表的弱引用缓存解决：第一个使用者建表并存入 `Arc`，后续同配置的使用者从缓存拿 `Arc`；表只被 `Weak` 引用，当所有使用者释放后条目自动失效，下次新建。这把"填表"从每次查询摊销到"每个配置一次"。

## 一次操作里数据怎么变

### 一条全文查询从输入到结果的完整链路

把分词放进端到端流程看更清楚。建索引阶段：用户给字段声明 `TextIndexParams`，段构造期建 `FullTextIndex`（可变/不可变/磁盘三型之一），内部持一个按配置造好的 `Tokenizer` 与 `MutableInvertedIndex`。写入阶段：一条带文本的 point 进来，抽取文本字段值 → `tokenize_doc` 切成词项流 → 每个词经 `process_token_cow` 截断、折叠、小写、停用词过滤、词干、长度过滤 → 活下来的词经 `register_token` 拿 `TokenId` → 该点的 `TokenSet` 与 `Document` 写进倒排，`vocab` 若新增词就增长。查询阶段：请求带 `Match::Text { text }` 进来 → `parse_condition_query` 用**同一个** tokenizer 的 `tokenize_query` 把文本切成词项 → 全是停用词则解析为空、返回空结果或 exact(0) 估计 → 否则得到 `ParsedQuery::AllTokens` → `filter_query` 打开各词项倒排桶做交集 → 命中点集交给打分。刷盘阶段：可变倒排、词表、文档长度一起 flush，只读形态打开时从持久化记录重建索引。下面按具体动作拆开。

### 写入一段带停用词的文本

用户写入 `"The quick brown fox"` 且配了英文停用词表 → `tokenize_doc` 按 `Word` 切出 `The`、`quick`、`brown`、`fox` → `process_token_cow` 把 `The` 小写化成 `the`，停用词判断命中 → 丢弃 → 其余三个词干化（若配了）与长度检查后留下 → `register_token` 分别分配或复用 TokenId → 点的 TokenSet 与 Document 只含这三个词。`the` 从未进词表，也就不占任何倒排桶。

### 查一个罕见词

请求 `Match::Text { text: "sesquipedalian" }` → 查询侧小写化后得词项 `sesquipedalian` → 在 vocab 里查到对应 TokenId → 打开它的倒排桶 → 桶里只有少数几个点 → 交集只有一个词项，直接返回这几个点。桶越小，开桶与合并的成本越低——这是全文检索"罕见词快"的直观来源。

### 查一个全是停用词的文本

请求 `Match::Text { text: "the and" }` → 查询侧两个词都被停用词表滤掉，词项集为空 → `parse_text_query` 返回 `None` → `filter` 返回空迭代器，`estimate_cardinality` 返回 exact(0) 并保留 primary clause。这一步很关键：如果让空查询退化成全扫，常用虚词查询会拖垮整个集合。

### 做一次短语查询

请求 `Match::Phrase { phrase: "quick brown" }` → 解析成 `ParsedQuery::Phrase(Document[quick,brown])` → 对每个候选点取它的保序 `Document`，用 `windows(2)` 找是否有连续两个词正好是 quick、brown。若文本是数组 `["quick","brown fox"]`，数组边界哨兵会插在元素之间，短语不会跨元素连成 `quick brown`。

### 换一种分词器

同一段文本在 `Word` 下切成按字母数字分的词，在 `Whitespace` 下按空白分（标点会粘在词上），在 `Multilingual` 下按 charabia 的 lemma 归一（重音、词形变化可能被合并），在 `Prefix` 下生成一串前缀。所以改 `tokenizer` 参数会让词项空间整体变化——已有倒排是按旧规则建的，切换后必须重建索引，否则查询词项与旧桶对不上。

## 关键取舍

**切词粒度 vs 召回。** `Word` 切得细、词项干净，但标点里的信息丢了；`Whitespace` 保留标点粘连，短语匹配更接近原文；`Prefix` 生成多前缀、召回高但倒排膨胀；`Multilingual` 靠 lemma 归一跨词形召回，代价是CPU 与语言检测。默认 `Word` 是通用折中。

**停用词省空间 vs 召回限制。** 丢掉 `the` 这类词省下最大的几个倒排桶，查询也避开全集桶；代价是这些词本身不可搜——查 "to be or not to be" 这样的纯虚词短语会得到空结果。对大多数检索场景这个代价可接受。

**共享弱引用表 vs 每次重建。** `StopwordsFilter::shared` 按配置缓存并只存 `Weak`，省掉每请求填表，又不让缓存无限延长过滤表生命周期。用一点锁开销换稳定的查询延迟。

**排序去重词项集 vs 保序文档。** `TokenSet` 排序去重后用二分查找，适合"词在不在"的包含判定；`Document` 保序保留重复，支持短语窗口匹配。同一份文本存两种形态，用空间换两类查询能力。

## 边界与常见误解

- **以为全文查询是子串匹配。** 不是。查询文本用同一套 tokenizer 切成词项，按词项精确命中倒排桶；拼错的词不会模糊命中正确词。
- **以为停用词从原文里删掉了。** 没有。只是在建索引时不进词项流，payload 里的文本原样保留；回显仍能拿到完整文本。
- **以为 `min_token_len`/`max_token_len` 按字节算。** 按字符数算——`process_token_cow` 用 `chars().count()` 判断长度。
- **以为查询和入库可以用不同 tokenizer。** 不能。两边必须用同一份配置，否则词项空间不一致，倒排桶对不上；改 tokenizer 要重建索引。
- **以为短语会跨数组元素匹配。** 不会。相邻元素间插 `ARRAY_BOUNDARY_SENTINEL`，查询词永远不含这个哨兵，短语窗口被它隔断。
- **以为 `Prefix` 查询也过停用词。** 不过。`PrefixTokenizer::tokenize_query` 明确不应用停用词过滤——边打字边搜时，以停用词开头的部分词也要能搜到。
- **以为停用词表只能选一种语言。** 不是。`StopwordsSet` 的 `languages` 可以合并多语言词表，`custom` 还能追加自定义词。
- **以为全是停用词的查询会退化成全扫。** 不会。解析为空时返回空迭代器，估计返回 exact(0) 并保留 primary clause，明确从索引读空而非逐点校验。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/index/field_index/full_text_index/tokenizers/mod.rs` | `Tokenizer` / `TokenizerTextKind` / `tokenize_unfiltered` | 按 kind 与类型分派切词 |
| `lib/segment/src/index/field_index/full_text_index/tokenizers/tokens_processor.rs` | `TokensProcessor` / `process_token_cow` / `MAX_TOKEN_CHARS` | 逐词处理流水线与长度截断 |
| `lib/segment/src/index/field_index/full_text_index/stop_words/mod.rs` | `StopwordsFilter` / `shared` | 停用词表构建与按配置共享 |
| `lib/segment/src/data_types/index.rs` | `TextIndexParams` / `TokenizerType` / `Language` / `StopwordsSet` | 声明式配置与语言枚举 |
| `lib/segment/src/index/field_index/full_text_index/inverted_index/mod.rs` | `InvertedIndex` / `register_token` / `TokenSet` / `Document` / `ARRAY_BOUNDARY_SENTINEL` | 词项 ID、倒排结构与短语哨兵 |
| `lib/segment/src/index/field_index/full_text_index/read_ops.rs` | `filter` / `estimate_cardinality` / `parse_condition_query` | 查询解析与倒排命中 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`full_text_index/tokenizers/`、`stop_words/` 与 `inverted_index/mod.rs` 的直接出处。
- [Qdrant 全文索引文档](https://qdrant.tech/documentation/concepts/filtering/#full-text-match)：Tokenizer 与停用词的用户侧配置项说明。
- [倒排索引原理](https://en.wikipedia.org/wiki/Inverted_index)：词项到文档桶映射的背景。

## 与主核 / AI 的关系

主核（`engine/db/`）若要给 agent 的文档检索加全文能力，这一页给出四条可迁移经验。

1. **写入与查询共用一套分词器。** 词项空间必须两边一致，改分词配置要重建索引——把 tokenizer 配置当成索引的一部分，而不是查询时的临时开关。
2. **停用词是最便宜的空间优化。** 丢掉最高频的虚词直接省掉最大的倒排桶，也避开全集式查询；代价是这些词不可搜，要在需求层确认可接受。
3. **查询代价正比于打开的桶大小。** 罕见词桶小所以快，常用词桶大所以慢——索引设计的目标之一就是不让高频虚词占据大桶。
4. **包含判定与短语匹配用两种词项形态。** 排序去重集做二分查找、保序文档做窗口匹配，同一份文本存两份形态换来两类查询能力，边界哨兵防止跨元素误匹配。
