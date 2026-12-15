---
project: meilisearch
feature: synonyms-stopwords
title: 同义词与停用词：一组词如何共享表示，虚词又如何被索引与查询两侧同时忽略
page_type: feature
schema_version: 2
refs:
  - path: crates/meilisearch-types/src/settings.rs
    symbols: [synonyms, stop_words, Settings]
  - path: crates/milli/src/index.rs
    symbols: [AssociatedSynonyms, original_synonyms, synonyms, user_defined_synonyms, put_user_defined_synonyms, stop_words, put_stop_words, STOP_WORDS_KEY]
  - path: crates/milli/src/search/new/mod.rs
    symbols: [extract_tokens, SynonymCache, SearchContext]
  - path: crates/milli/src/search/new/query_term/parse_query.rs
    symbols: [located_query_terms_from_tokens, ExtractedTokens]
  - path: crates/milli/src/search/new/query_term/compute_derivations.rs
    symbols: [partially_initialized_term_from_word, ZeroTypoTerm, MAX_SYNONYM_PHRASE_COUNT]
  - path: crates/milli/src/search/new/query_term/mod.rs
    symbols: [all_computed_derivations, all_single_words_except_prefix_db, QueryTerm]
  - path: crates/milli/src/search/new/matches/matching_words.rs
    symbols: [MatchingWords, LocatedMatchingWords, MatchType, PartialMatch]
  - path: crates/milli/src/search/new/limits.rs
    symbols: [MAX_SYNONYM_PHRASE_COUNT, MAX_SYNONYM_WORD_COUNT, MAX_TOKEN_COUNT]
---

# 同义词与停用词：一组词如何共享表示，虚词又如何被索引与查询两侧同时忽略

## 先讲个场景

一个用户搜 `iphone`，文档里写的是 `iPhone 15`、`苹果手机`、`apple phone`；另一个用户搜 `the quick brown fox`，其中 `the` 是英文里最常见的虚词。这两件事看起来无关，但在 milli 的查询链里它们是邻居：前者靠用户配置的同义词表，把 `iphone` 的表示扩成一组可互相替换的词与短语，查询词的一个节点因此能同时命中多种写法；后者靠停用词表，在建索引时就不把 `the` 写进倒排，在查询时也不把 `the` 建成词项节点。同义词做的是「加法」——扩大一个词的等价集合；停用词做的是「减法」——从一个词流里剔除不携带区分度的 token。两者最后都落在同一个数据结构上：`QueryTerm` 的零容错派生集 `ZeroTypoTerm`，前者作为 `synonyms` 短语集合挂在里面，后者则在更早的分词阶段就让 token 不进入这个集合。理解这条链的关键，是看清它们分别发生在「设置落盘」「分词」「派生计算」「高亮匹配」四个不同阶段，而不是笼统地说「搜索时做了同义词替换」。

## 一句话职责

把用户配置的同义词表在词项派生阶段展开成短语集合挂到 `ZeroTypoTerm`，让一个查询节点能命中同义写法；同时把停用词表交给分词器，在建索引与查询两侧一致地剔除虚词 token，避免它们进入倒排与查询图。

## 机制是什么

### 两者都从 Settings 开始，但形态不同

`Settings` 里同义词是 `Setting<BTreeMap<String, Vec<String>>>`——键是一个词或短语，值是它的同义词列表；停用词是 `Setting<BTreeSet<String>>`——一个无重复的词集合。前者是映射，因为它要表达「谁等价于谁」；后者是集合，因为它只需表达「哪些词要忽略」。两者都可以 `Set` 或 `Reset`，更新都会变成后台任务，不会在请求线程里直接改索引。这个不对称从配置形态上就决定了后面的处理路径：同义词要被查表展开，停用词只需被集合判定。

### 落盘形态：一个 main 键与一张数据库

停用词存在一个 main 库键里：`STOP_WORDS_KEY = "stop-words"`，`stop_words()` 读出后是一个 `fst::Set`，`put_stop_words` 与 `delete_stop_words` 负责写与删。用 FST 存是因为判定时只需要极快的「这个词在不在集合里」查询，而且集合一旦建成就不再逐条修改。同义词则有两处：用户原始配置放在 `USER_DEFINED_SYNONYMS_KEY` 对应的 main 键下（`user_defined_synonyms` / `put_user_defined_synonyms`），展开后的词到同义词列表放在 `SYNONYMS` 数据库里，键由 `SynonymsKeyCodec` 编码，值是 `AssociatedSynonyms`。后者是 `Vec<String>` 的包装，`original_synonyms()` 返回原始写法，`synonyms(&Tokenizer)` 则用归一化函数把每个同义词拆成词序列、丢掉空结果，得到 `Vec<Vec<String>>`。也就是说，同义词在写入阶段就被归一化过一次，查询阶段拿来用的是已经拆好的短语列表。

### 查询上下文里的 SynonymCache

`SearchContext` 持有一个 `synonym_cache: SynonymCache`，内部是 `Option<HashMap<Vec<String>, Vec<Vec<String>>>>`。它缓存的是「某个词序列 → 同义短语列表」的映射，避免同一个词在多次派生计算里反复读 LMDB。这个缓存是每次搜索新建的（`synonym_cache: <_>::default()`），不是跨请求共享——所以它优化的是单次查询内的重复查表，不是全局热词缓存。把它放在 `SearchContext` 而不是 `Index` 上，也意味着缓存的生命周期与读事务一致，不会遇到事务结束后引用失效的问题。

<figure class="wiki-viz" data-viz="meilisearch-synonyms-stopwords-graph" data-kind="graph-relate" data-title="同义词组里多个词通过 ZeroTypoTerm 指向同一查询节点"></figure>

## 数据结构长什么样

### 两种配置如何走到同一个派生集合

同义词与停用词虽然一个做加法、一个做减法，最终都在词项派生这一步汇合：停用词让 token 在分词阶段就被丢掉，压根不产生词项；同义词则在词项产生后，作为额外短语挂进 `ZeroTypoTerm.synonyms`。两者一个作用于「词项是否存在」，一个作用于「词项还等价于什么」，因此不会互相覆盖。

### ZeroTypoTerm 的五格

词项派生的基础结构 `ZeroTypoTerm` 有五个字段：`phrase` 是这个词原本属于的短语（引号查询），`exact` 是字典里确实存在的同形词，`prefix_of` 是有相同前缀的词集合，`synonyms` 是用户定义的同义词短语集合（`BTreeSet<Interned<Phrase>>`），`use_prefix_db` 表示是否直接走前缀库。同义词占据其中一个独立格子，不与精确词或前缀词混在一起。这个分格很关键：`all_single_words_except_prefix_db` 在收集「单字词」时会显式忽略 `synonyms` 字段，因为同义词是短语，不该被当成可单独计分的词；而 `all_computed_derivations` 会把 `synonyms` 里的短语单独收进短语列表。同一个结构按用途选择性读取，避免了为每个派生类型建一份索引。

### Phrase 与 Interner：短语怎么表示

同义词值可以是多词短语（比如 `iphone` → `apple phone`）。`Phrase` 内部是 `Vec<Option<Interned<String>>>`，`None` 槽位表示一个停用词——这个设计让「短语里含虚词」也能被表达，而不是把虚词硬塞成一个必须精确匹配的词。`SearchContext` 的 `word_interner` 与 `phrase_interner`（都是 `DedupInterner`）把词与短语分别去重存储，同一篇文档里重复出现的词只存一份。`compute_derivations.rs` 在拿到同义词后，把每个词插进 `word_interner`，再把整组 `Vec<Option<Interned<String>>>` 插进 `phrase_interner`，得到一个 `Interned<Phrase>` 收进 `synonyms` 集合。

### LocatedMatchingWords 与高亮匹配

同义词不只影响召回，还影响高亮。`MatchingWords::new` 从每个 `LocatedQueryTerm` 调 `all_computed_derivations()`，把词与短语分开装进 `LocatedMatchingWords` 与 `LocatedMatchingPhrase`，两者都保留查询中的位置区间。高亮时 `match_unique_words` 逐词比较：文档 token 是停用词就直接跳过，是前缀则用 `starts_with`，否则精确相等。`PartialMatch` 处理多词短语：短语里的 `None` 槽位只要求文档 token 也是停用词，其余槽位要求词相等；连续匹配完整个短语才算 `Full`。这段逻辑让「同义词短语跨过虚词命中」成为可能，比如同义词 `apple phone` 可以匹配文档里的 `apple the phone`。

### 两个上限：防止同义词展开爆炸

同义词展开有硬上限。`limits.rs` 定义 `MAX_SYNONYM_PHRASE_COUNT = 50`（一个词最多派生 50 条同义短语）与 `MAX_SYNONYM_WORD_COUNT = 100`（所有同义短语里的词总数上限）。`compute_derivations.rs` 先 `.take(MAX_SYNONYM_PHRASE_COUNT)`，再在 `filter_map` 里累加 `synonym_word_count`，超过 100 就丢掉后续短语。这两个上限是防御性的：同义词表可以配置成完全图（每个词列出所有其他词），不设上限会让一个查询节点膨胀成上千个短语，拖垮派生与位图解析。

<figure class="wiki-viz" data-viz="meilisearch-synonyms-stopwords-flow" data-kind="flow-chart" data-title="停用词在分词后不进入词项节点的过滤分支"></figure>

## 怎么实现的

### 停用词在分词器构建阶段注入

`extract_tokens` 第一步不是分词，而是造分词器。它 `TokenizerBuilder::new()` 后立刻读 `ctx.index.stop_words(ctx.txn)?`，若存在就调 `tokbuilder.stop_words(stop_words)`，让分析器知道哪些词是停用词。随后它同样读入 `allowed_separators`、`dictionary`，以及 `locales`（请求显式给的，或从 `localized_attributes_rules` 与可搜索字段推断出的），都刷到 builder 上，最后 `tokbuilder.build()` 得到 `Tokenizer`，再 `tokenizer.tokenize(query)`。注释点明了原因：「让分析器知道停用词，这样查询构建器才能正确移除它们」。这一步把「哪些词是虚词」的决定权交给 charabia 分词器，milli 自己不再逐词判断。

### 查询侧的 StopWord 分叉

`located_query_terms_from_tokens` 遍历归一化后的 token 流。它先跳过 `lemma()` 为空的 token，再按 `token.kind` 分派：`Word | StopWord` 都会推进位置计数（硬分隔符额外加 7 的位置惩罚），但后续处理不同——如果处在短语缓冲区里，两者都 `phrase.push_word`；如果前面有 `-` 标记，词会被收进 `negative_words`；否则看是否还有下一个 token：有下一个时，只有 `TokenKind::Word` 会经 `partially_initialized_term_from_word` 建成 `LocatedQueryTerm` 压进 `query_terms`，`StopWord`、`Separator`、`Unknown` 三支什么也不做；没有下一个时（最后一个 token），词会被建成前缀词——此时不检查它是不是停用词，所以像 `the` 这样的词作为查询末尾时仍会被当前缀处理。这条「末尾词永不被忽略」的规则在 `tests/stop_words.rs` 的文件头注释里被明确列为一条属性。

### 索引侧与查询侧的一致性

停用词测试文件列出了七条属性：不进索引、不可被搜、大小写敏感、在短语中被忽略、全停用词查询退化为占位查询、前缀词即使在停用词表里也不忽略、全由停用词组成的短语被忽略。这几条其实来自同一处设计：`set_stop_words` 在建索引时让分词器不写这些词，查询时同一个分词器又不把它们建成词项。`parse_query.rs` 里 `peekable.peek().is_some()` 的那个判断正是「只有非末尾的停用词才被丢掉」——因为末尾词要保留前缀能力。两侧使用同一份 FST 集合，所以不会出现「索引里有但查询忽略」或反过来造成的不对称。

### 同义词的查表与展开

`partially_initialized_term_from_word` 在构造 `ZeroTypoTerm` 时读同义词。代码先用 `ctx.index.synonyms.remap_key_type::<SynonymsKeyCodec<&str>>().get(ctx.txn, &[word])` 以单词数组作键查库，拿不到就当空列表；拿到后调 `synonyms(tokenizer)` 把原始写法归一化拆词，再按两个上限截断，逐词插进 `word_interner`、整组短语插进 `phrase_interner`，收成 `BTreeSet<Interned<Phrase>>` 放进 `ZeroTypoTerm.synonyms`。注意查找键是 `&[word]`——单个词的数组，说明这个阶段展开的是「单词 → 同义短语」，多词短语作为查询词的展开由短语路径另行处理。

### 派生集合的两条读取路径

同一个 `ZeroTypoTerm.synonyms` 有两个消费者。`all_computed_derivations` 把 `synonyms` 里的短语收进返回的短语向量，供 `MatchingWords` 做高亮；`all_single_words_except_prefix_db` 则显式忽略它，只收集 `zero_typo` 与 `prefix_of` 里的单词。这个差别不是疏漏：同义词是等价写法，参与「这个 token 是否命中查询词」的匹配，但不能当作「用户写了几个词」的一部分去计算 words 规则的命中数。如果把同义词也算进查询词数，搜 `iphone` 会因为配置了 3 个同义词而被误判成「命中了 4 个词」，排序就错了。

### 查询图层的统一表达

`QueryGraph` 的文档注释用 `sunflower` 举例，列出一个词需要登记的全部东西：精确词、1 或 2 个拼写错误的词、所有同前缀词、相邻词组合 `sun flower`，以及「用户定义的所有同义词」。同义词与 typo、前缀、ngram 并列，都是同一个节点的派生材料。这正是查询图能统一多种查询语义的原因：节点承载派生集合，边承载位置连接关系，排名规则只看节点与边，不需要知道某个命中来自精确词还是同义词。同义词因此不需要单独的搜索分支，只是在节点里多挂了一组短语。

### 高亮侧的短语匹配

`MatchingWords::new` 把派生结果按词/短语拆开后，`words` 会按 `(is_prefix, Reverse(positions.len()))` 排序——前缀词排在后面，长位置区间排在前面，让精确匹配优先于前缀匹配。查询时 `match_token` 先尝试所有短语的 `PartialMatch`，都不行才回退到 `match_unique_words`。`PartialMatch::match_token` 里，短语中的 `None` 槽位要求文档 token `is_stopword()`，其余槽位要求 `lemma()` 相等；每匹配一个就移除首元素，全部匹配完才返回 `Full`。这让多词同义词在文档里跨过虚词也能被完整高亮，同时不会把虚词本身错误地标成命中。

<figure class="wiki-viz" data-viz="meilisearch-synonyms-stopwords-state-diff" data-kind="state-diff" data-title="配置同义词前后同一查询的命中集合与派生节点变化"></figure>

## 一次操作里数据怎么变

看一个索引上的两次搜索。索引 `products` 配了 `synonyms: {"iphone": ["apple phone", "苹果手机"]}`，`stop_words: {"the", "a"}`。

**先建索引。** `set_stop_words` 把 `the`、`a` 写进 `STOP_WORDS_KEY` 的 FST；`set_synonyms` 把映射写进 `USER_DEFINED_SYNONYMS_KEY`，同时为 `iphone` 在 `SYNONYMS` 库里存一条 `AssociatedSynonyms`，值里的 `apple phone` 与 `苹果手机` 已经按配置写入。`add_documents` 时分词器读到停用词表，标题 `The iPhone 15` 只把 `iphone`、`15` 写进倒排，`the` 不进；`Apple Phone Case` 里的 `apple`、`phone` 正常进倒排。

**请求一：没配同义词时搜 `iphone`。** `extract_tokens` 造分词器时注入停用词 FST，`tokenize("iphone")` 只产一个 `Word`。`located_query_terms_from_tokens` 把它建成唯一的 `LocatedQueryTerm`（作为末尾词，会带 `allow_prefix_search`），`QueryGraph::from_query` 造出 `Start → iphone → End` 的图。`partially_initialized_term_from_word` 查 `SYNONYMS` 库没命中，`synonyms` 集合为空。召回只靠 `iphone` 的精确词、typo 与前缀派生，命中 `The iPhone 15`，不命中 `Apple Phone Case`。

**请求二：配好同义词后搜同样的 `iphone`。** 同一个 token 走到派生函数，`SYNONYMS` 库查 `["iphone"]` 拿到两条原始同义词，`synonyms(tokenizer)` 把它们拆成 `["apple","phone"]` 与 `["苹果","手机"]`，两个短语分别插进 interner，收进 `ZeroTypoTerm.synonyms`。查询图仍然是 `Start → iphone → End`——节点数没变，只是节点里的派生集合多了两条短语。位图解析时，这个节点会额外解析 `apple phone` 与 `苹果手机` 两个短语的文档集合并进候选，于是 `Apple Phone Case` 也命中了。排序时 words 规则仍把这个文档算作「命中 1 个查询词」，因为 `all_single_words_except_prefix_db` 没把同义词当独立词。高亮阶段，`MatchingWords` 把这两条短语装进 `phrases`，`match_token` 在文档 token `apple` 上开启 `PartialMatch`，在 `phone` 上完成，两个词都被标成命中。

**请求三：搜 `the iphone`。** `the` 不是末尾 token，`TokenKind::StopWord` 分支什么都不做，位置计数推进但不建词项；`iphone` 是末尾词，正常建成前缀词。结果图与请求二完全一样，同义词照常展开。这就是「虚词在查询侧被忽略」的实际表现——用户写不写 `the` 不影响结果。

**请求四：搜 `the`。** 唯一的 token 是停用词，但它是末尾词，`parse_query.rs` 的 `else` 分支不检查 kind，照样把它建成前缀词。结果不会退化为占位查询——这正是测试里「前缀词即使在停用词表里也不忽略」那条属性。若写成 `the a`，`the` 不末尾被丢掉，`a` 末尾被保留成前缀词，仍不是占位查询。

**请求五：搜 `the and`。** 假设 `and` 也是停用词，且 `the` 被丢、`and` 作为末尾词被保留成前缀词。只有当所有 token 都在非末尾位置被丢掉、且最后一个也不是 Word 时，`query_terms` 才会空，进而走占位查询。这条边界说明「全停用词查询退化为占位查询」在代码里不是一条独立分支，而是 `query_terms.is_empty()` 的自然结果。

同义词的词数上限也会影响结果：如果 `iphone` 配了 60 条同义短语，`.take(50)` 只保留前 50 条；若前 50 条的总词数已超过 100，后面的会被 `filter_map` 丢掉。配置顺序因此会间接影响召回——这不是文档保证的行为，但在排障时值得知道。

## 关键取舍

### 用分词器统一索引侧与查询侧

把停用词交给 `TokenizerBuilder` 而不是在查询链里手写过滤，好处是两侧天然一致——同一份 FST、同一个 `is_stopword()` 判定。代价是「末尾词是停用词时仍被保留为前缀」这个例外必须由位置逻辑表达，读代码时容易漏掉。如果两侧各写一套过滤，很快就会出现索引写进去但查询忽略的不对称。

### 同义词进派生集合而不是查询图节点

同义词挂在 `ZeroTypoTerm.synonyms` 里，而不是在 `QueryGraph` 里为每个同义词建一个节点。好处是图的规模不受同义词表膨胀影响，排名规则看到的仍是「用户写了几个词」的真实拓扑；代价是高亮阶段要额外做短语匹配，把同义词命中还原到文档 token 上。这是一个明确的「召回扩大、拓扑不变」的选择。

### 两个硬上限 vs. 配置自由度

50 条短语与 100 个词的上限牺牲了极端配置下的完整性，换来派生阶段的可控开销。对普通同义词表（每个词三五条）完全无感；对「每个词都互相列成同义词」的配置则会静默截断。源码没有为截断发告警，这属于已知的观测盲区。

### SynonymCache 按查询生命周期

缓存放在 `SearchContext` 而非 `Index` 上，避免跨事务引用失效，也避免进程级内存无限增长。代价是每次搜索都要重新查一次库填缓存——但因为缓存的是「词序列到短语列表」且只在单次查询内复用，这个代价很小。

## 边界与常见误解

**误解一：以为停用词在任何位置都被忽略。** 不是。`parse_query.rs` 里只有「还有下一个 token」时 `StopWord` 才被跳过；最后一个 token 无论是不是停用词都会被建成前缀词。测试文件把这条单列为一个属性。

**误解二：以为同义词会在查询图里多出节点。** 不会。同义词挂在 `ZeroTypoTerm.synonyms` 的短语集合里，图节点仍是原来的词；只有高亮阶段才把这些短语拆开去匹配文档 token。

**误解三：以为同义词会抬高 words 规则的命中词数。** 不会。`all_single_words_except_prefix_db` 显式忽略 `synonyms` 字段；`all_computed_derivations` 才收集它，供高亮用。

**误解四：以为停用词大小写不敏感。** 测试明确写了 `case sensitive`——配置里写 `The` 与写 `the` 是两条不同的停用词，分词器按原样匹配。

**误解五：以为 `None` 槽位表示「任意词」。** 不是。`Phrase` 里的 `None` 表示「这里应该是一个停用词」，`PartialMatch::match_token` 要求文档 token `is_stopword()` 才继续，不是通配符。

**误解六：以为全停用词查询一定走占位查询。** 只有 `query_terms` 最终为空才走；末尾的停用词会被当前缀词保留，所以单搜 `the` 不会退化。

**误解七：以为同义词展开没有上限。** 有两条硬上限：50 条短语、100 个词，超过就静默丢弃，且截断与配置顺序有关。

**误解八：以为 `SynonymCache` 是全局热缓存。** 不是。它挂在 `SearchContext` 上，每次搜索重建，只省单次查询内的重复查表。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/meilisearch-types/src/settings.rs` | `synonyms` / `stop_words` | 两种配置的形态与 Set/Reset |
| `crates/milli/src/index.rs` | `AssociatedSynonyms` / `synonyms` / `stop_words` | 落盘形态、归一化拆分与 FST 集合 |
| `crates/milli/src/search/new/mod.rs` | `extract_tokens` / `SynonymCache` | 分词器装配与同义词缓存 |
| `crates/milli/src/search/new/query_term/parse_query.rs` | `located_query_terms_from_tokens` / `ExtractedTokens` | StopWord 分支与末尾词前缀规则 |
| `crates/milli/src/search/new/query_term/compute_derivations.rs` | `ZeroTypoTerm` / `partially_initialized_term_from_word` | 同义词查表展开与两条上限 |
| `crates/milli/src/search/new/query_term/mod.rs` | `all_computed_derivations` / `all_single_words_except_prefix_db` | 同义词的两种读取路径 |
| `crates/milli/src/search/new/matches/matching_words.rs` | `MatchingWords` / `PartialMatch` | 高亮阶段的多词同义词匹配 |
| `crates/milli/src/search/new/limits.rs` | `MAX_SYNONYM_PHRASE_COUNT` / `MAX_SYNONYM_WORD_COUNT` | 展开上限常量 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/search/new/query_term` 的派生计算与 `crates/milli/src/search/new/matches` 的高亮匹配。
- [Meilisearch 官方文档：同义词](https://www.meilisearch.com/docs/learn/relevancy/synonyms)：同义词配置的对外语义与多词短语写法。
- [Meilisearch 官方文档：停用词](https://www.meilisearch.com/docs/reference/api/settings#stop-words)：停用词设置与大小写规则。
- [charabia：多语言分词库](https://github.com/meilisearch/charabia)：`TokenKind::StopWord` 与 `is_stopword()` 的判定来源。

## 与主核 / AI 的关系

主核 `engine/db/` 的同义词与停用词如果做成显式同义词词典和停词表，meilisearch 的做法提供了三条可直接借用的经验。

1. **让配置同时驱动索引与查询两侧。** 停用词写进一份 FST，建索引与查询分词都读它，避免「写进去却搜不到」的不对称。agent 做文本预处理时，同样应让同一份配置同时作用于入库管线与检索管线，而不是各自维护一份停词列表。
2. **扩大召回时保持查询拓扑不变。** 同义词挂在节点的派生集合里，而不是给每个同义词建图节点，既扩大了命中面，又让「用户写了几个词」的语义不被扭曲。agent 做查询改写时，也应把同义扩展与查询结构分层——改写只影响候选集合，不影响后续的匹配策略与计数逻辑。
3. **给展开上限并把截断暴露出来。** 50 条短语、100 个词的上限防止配置爆炸，但静默截断是观测盲区。agent 系统里做同义扩展、多跳召回时，同样要设硬上限，并且最好把「因上限被丢弃的扩展」记进日志，让调用方知道结果是不完整的。
