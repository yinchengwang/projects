---
project: sonic
feature: multilingual-stopwords-stemming
title: 多语言停用词表与词干化：静态表、语言码与切词模式
page_type: feature
schema_version: 2
refs:
  - path: core/src/lexer/stopwords.rs
    symbols: [stopwords, STOPWORDS_CMN, STOPWORDS_ENG, STOPWORDS_JPN, make, is_stopword, LexerStopWord, lang_stopwords, guess_lang]
  - path: core/src/lexer/token.rs
    symbols: [Tokenizer, tokenize, TOKENIZER_JIEBA, TOKENIZER_LINDERA, unicode_word_indices, lang, Preprocessor, preprocess, TokenKind]
  - path: core/src/lexer/stemming.rs
    symbols: [snowball_algorithm, Algorithm]
  - path: core/src/config.rs
    symbols: [UnicodeNormalization, NormalizationConfig, StopwordsConfig, to_stopwords]
  - path: core/src/executor/types.rs
    symbols: [QueryGenericLang, from_value, into_lang_opt]
  - path: core/src/lexer/token.rs
    symbols: [TokenLexerMode, from_query_lang, should_cleanup]
---

# 多语言停用词表与词干化：静态表、语言码与切词模式

## 先讲个场景

索引一篇中文文章时，用户希望引擎按词而不是按单字切分——`清华大学` 应该是一个词元，不是三个汉字；索引一篇法文时，用户希望 `le`、`la`、`de` 这类虚词被剔除，而 `bonjour` 保留。这两件事都由「语言」驱动：语言决定用哪张停用词表、用哪套词干算法、以及用哪种切词器。Sonic 把这些能力做成「编译进二进制的静态表 + 可选的编译 feature」：默认构建带中文分词（jieba）与英文等语言的 snowball 词干，日文分词要显式打开 feature；每张语言的停用词表是独立的 `.rs` 文件，第一次用到时才懒加载成 HashSet。

这个设计带来一个很实际的部署问题：调用方怎么把语言告诉引擎？答案是查询/写入命令的元参数里带一个语言码（ISO 639-3，如 `cmn`、`eng`、`jpn`），服务端把它解析成 `QueryGenericLang`，再映射成 `TokenLexerMode`——决定这次是「只归一化」还是「归一化加清理」。如果语言码写成 `none`，引擎会跳过停用词和词干清理，只做归一化。这一页就沿着「静态表怎么编译进来 → 语言码怎么解析 → 切词模式怎么选 → 词干怎么挑」这条链讲清楚多语言支持的全貌。

为什么这件事值得单独一页？因为语言在这里不是一个孤立开关，而是同时牵动三条下游流水线：切词器决定一段文本被切成哪些词元，停用词表决定哪些词元被丢弃，词干算法决定留下来的词元被归约到什么形式。三者各按不同的粒度分派——切词按语系（只有中日特殊）、停用词与词干按具体语言（71 张表、几十种 snowball 算法）。如果调用方只把语言当成「选一张停用词表」，就会在中文查询上踩坑：不传语言码，中文会退回按空格切，整个句子可能变成一个长词元，搜什么都不会命中。把这条链从命令一路追到词元产出，才能理解「语言码为什么必须传、传了之后到底改变了什么」。

## 一句话职责

`LexerStopWord` 用 71 张按 ISO 639-3 命名的静态停用词表（编译期 `LazyLock<HashSet<String>>`）按语言过滤虚词；`Tokenizer` 按 `Lang` 选择 jieba / Lindera / Unicode 词边界三种切词方式；`snowball_algorithm` 按 `Lang` 挑词干算法；`QueryGenericLang` 与 `TokenLexerMode` 则把命令里的语言码翻译成这一整套选择。

## 机制是什么

### 停用词表是 71 个静态 `.rs` 文件

`core/src/stopwords/` 下有 71 个语言文件，文件名就是 ISO 639-3 语言码：`cmn.rs`（中文）、`eng.rs`（英语）、`jpn.rs`（日语）、`rus.rs`（俄语）、`fra.rs`（法语）……每个文件导出一个 `pub const STOPWORDS_<LANG>: &[&str]`，内容是该语言的虚词列表。`stopwords.rs` 顶部为每张表声明一个 `static STOPWORDS_<LANG>: LazyLock<HashSet<String>> = LazyLock::new(|| make(<lang>::STOPWORDS_<LANG>))`，把静态字符串数组转成归一化后的 HashSet。`make` 对每项做 `nfkd()`，使带重音的词形（如 `adéu`）与查询侧 `is_stopword` 里的 `word.nfkd()` 对齐。

### `LazyLock`：首次访问才构造

71 张表如果启动时全部构造，光哈希集合的内存就相当可观。`LazyLock` 让每张表在第一次被 `lang_stopwords(lang)` 取用时才构造：中文查询只触发 `STOPWORDS_CMN`，不会碰英语或俄语表。代价是第一次访问某语言要付一次构造成本（遍历数组 + nfkd + 建 HashSet），之后是常数时间查询。对「单进程多租户、语言分布长尾」的部署形态，这个取舍很合适——常驻内存只装实际用到的语言。

### `lang_stopwords` 是一张大 match

`LexerStopWord::lang_stopwords(lang: Lang)` 用 `match lang` 把 whatlang 的 `Lang` 枚举映射到对应的静态表引用：`Lang::Cmn => &*STOPWORDS_CMN`、`Lang::Eng => &*STOPWORDS_ENG`、`Lang::Jpn => &*STOPWORDS_JPN` 等，覆盖 71 种语言。这个 match 是穷尽的——新增 whatlang 语言时必须补一条分支，否则编译不过。`is_stopword` 的最终一步就是 `LexerStopWord::lang_stopwords(locale).contains(&word)`：语言决定查哪张表，词决定这张表里有没有。

### `is_stopword` 的四级判定

`is_stopword(word, locale, config)` 的顺序是：先把词 `nfkd()`；`config.deny` 命中直接返回 true（用户黑名单优先）；`locale` 为 `None` 直接返回 false（没语言就一个词都不当停用词）；`config.allow` 命中返回 false（用户白名单优先于语言表）；最后才查语言表。这条优先级链说明：用户配置始终压过自动检测——即使语言检测判错了，用户也能用 allow/deny 纠正。前面一页讲的快慢双路径只是给 `locale` 提供候选值，不替代用户配置。

### 切词方式由语言决定

`Tokenizer::tokenize` 是一个按 `self.lang` 分派的 `match`：中文（且编译期开了 `tokenizer-chinese` feature）用 `TOKENIZER_JIEBA.cut(text, false)`，返回 `(token.byte_start, token.word)`；日文（且开了 `tokenizer-japanese`）用 `TOKENIZER_LINDERA.tokenize(text)`，返回 `(token.byte_start, token.text)`；其他情况一律用 `text.unicode_word_indices()` 按 Unicode 词边界切。三个 `TOKENIZER_*` 都是 `LazyLock` 静态实例——jieba 词典、Lindera UniDic 词典只初始化一次。注意 `core/Cargo.toml` 的 `default = ["stemming", "tokenizer-chinese"]`：默认构建带中文分词和词干，日文分词要显式打开。

### 两种切词器的字节偏移约定

中文测试 `test_tokenizer_cmn_yields_byte_offsets` 揭示了一个关键陷阱：jieba 的 `token.byte_start` 其实是字符偏移，但词法层期待字节偏移——混用会在多字节文本上触发 `not a char boundary` panic。测试断言 `tokenize("我来到北京清华大学")` 返回 `[(0,"我"),(3,"来到"),(9,"北京"),(15,"清华大学")]`，这些数字是 UTF-8 字节下标。紧接着的 `test_preprocessor_cmn_tokens_have_valid_ranges` 断言每个 token 的 `start`/`end` 都是字符边界且切片原文相等。这组测试是「偏移语义」的活文档：所有语言类型的 token 位置统一用字节下标，这是 span 表能零拷贝切片原文的前提。

### 词干化是可选 feature

`stemming.rs` 只有一个函数 `snowball_algorithm(lang: Lang)`，把 whatlang 的 `Lang` 映射到 `waken_snowball` 的 `Algorithm` 枚举（如 `Lang::Eng → Algorithm::English`、`Lang::Fra → Algorithm::French`、`Lang::Cmn → None`）。它在 `preprocess` 里只在 `#[cfg(feature = "stemming")]` 且 `stemming_enabled` 为真时才被调用，结果存进 `OnceCell<Option<Stemmer>>`——一次文本只挑一次算法。中文没有 snowball 词干算法，返回 `None`，于是中文走不到词干分支。这与中文用 jieba 切词形成对照：不同语言在「切词」与「词干」两条线上各有各的处理方式。

### 语言码从命令到模式

`QueryGenericLang::from_value(value)` 解析命令里的语言码：`"none"` → `QueryGenericLang::Disabled`，其他字符串尝试 `Lang::from_code(value)` 成功则 `QueryGenericLang::Enabled(lang)`，失败返回 `None`（命令层据此报错）。`TokenLexerMode::from_query_lang` 再把它映射成两值：`Enabled(_)` 或 `None`（未指定）→ `NormalizeAndCleanup`（归一化 + 清理），`Disabled` → `NormalizeOnly`（只归一化）。`should_cleanup()` 返回布尔，服务端据此决定 `Preprocessor` 的 `detect_stopwords` / `filter_stopwords` 与是否传语言码给 `preprocess`。这条链把用户的语言码翻译成预处理行为，是「查询时也要传 lang」的直接原因。

<figure class="wiki-viz" data-viz="sonic-multilang-stopword-layers" data-kind="arch-layers" data-title="stopwords/<lang>.rs 静态表、词干 feature 与切词器的加载分层"></figure>

## 数据结构长什么样

### `STOPWORDS_<LANG>` 静态表：字符串数组的量级差异

71 个语言文件里，表的规模差异很大：`cmn.rs` 约 1105 行、`eng.rs` 约 1303 行、`jpn.rs` 约 141 行、`rus.rs` 约 566 行。中文和英语表远大于日文表——这不是随意的：中文的虚词（的、了、在、是……）与英语的功能词（the、of、and……）数量多且组合复杂，日文的助词虽然语法丰富但用字集中，表反而短小。每张表是一个 `&[&str]`，编译期静态嵌入二进制，运行期经 `make` 转成 `HashSet<String>`。二进制体积因此随语言数线性增长——这是「编译期静态表」换来的查询性能代价。

### `LazyLock<HashSet>`：71 个静态槽位

`stopwords.rs` 顶部连着 71 行 `static STOPWORDS_XXX: LazyLock<HashSet<String>>`。`LazyLock` 的内部状态是「未初始化 / 初始化中 / 已初始化」，第一次解引用时执行 `LazyLock::new` 闭包。每个槽位独立，互不阻塞。这些静态变量与 `LexerStopWord::lang_stopwords` 的 `match` 一一对应——71 个 static、71 条 match 分支、71 个 `.rs` 文件，三者数量一致，是一种编译期约定的三处同步。

槽位之所以用 `HashSet<String>` 而不是排序数组或 `&[&str]` 直接线性查，是因为停用词判定在预处理循环里对每个词都要做一次：一篇长文本有几百个词，每个词查一张几百到上千项的表，线性扫描的复杂度会乘以词数。`HashSet` 把单次查询压到平均常数时间，构造成本只在首次访问时付一次。这种「一次构造、多次查询」的形态在搜索服务里很典型——查询是热路径，初始化是冷路径，把成本挪到冷路径总是对的。代价是那 71 张表的构造代码要在编译期就生成好，运行期不能动态添加新词——用户自定义的 allow/deny 走 `StopwordsConfig` 另存一份 HashSet，不改动这些静态表。

### `Tokenizer`：持有 `Option<Lang>` 的分派器

`Tokenizer` 只有一个字段 `lang: Option<Lang>`。`tokenize` 返回的不是具体类型，而是 `Box<dyn Iterator<Item = (usize, &str)>>`——三种切词方式产出不同迭代器，用 trait object 抹平差异。`Lang::Cmn` 分支返回 jieba 切词结果的迭代器，`Lang::Jpn` 分支返回 Lindera 的，其余返回 `unicode_word_indices()`。动态分发有一点开销，但换来的是「一个类型容纳多种语言切词器」的简洁——Java 切词与中文切词在同一接口下共存。

### `snowball_algorithm` 的返回类型

`snowball_algorithm(lang)` 返回 `Option`，其中 `Algorithm` 是 `waken_snowball` crate 的算法枚举。有对应算法的语言（英、法、德、西、俄等）返回 `Some(Algorithm::<Lang>)`，没有的（如中文）返回 `None`。`preprocess` 里 `stemming_algorithm.get_or_init(|| match lang { Some(lang) => stemming::snowball_algorithm(lang).map(Stemmer::new), None => None })` 把这个 Option 包进 `OnceCell`：有算法就造 Stemmer，没算法就缓存一个 None，保证每次预处理最多查一次。

### `QueryGenericLang`：两值枚举加解析器

`QueryGenericLang` 是两值枚举：`Enabled(Lang)` 表示用户指定语言，`Disabled` 表示用户显式说「不要清理语言相关内容」（即 `none`）。`from_value` 是它的解析器，`into_lang_opt` 把它转成 `Option<Lang>` 供 `preprocess` 使用。这个枚举抓住了「没传语言码」与「传了 none」的区别：前者在 `TokenLexerMode::from_query_lang` 里落到 `None` 分支，仍是 `NormalizeAndCleanup`（默认自动检测）；后者才是 `NormalizeOnly`。这个区分是「查询时也要传 lang」的关键——如果只靠默认不传，引擎会自动检测；要强制关闭语言清理，必须显式传 `none`。

<figure class="wiki-viz" data-viz="sonic-multilang-table-scale" data-kind="graph-relate" data-title="cmn / eng / jpn 三份停用词表的规模差异与语言码映射"></figure>

## 怎么实现的

### 第一步：编译期把静态表嵌进二进制

`core/src/stopwords/` 下 71 个 `.rs` 文件在 `stopwords/mod.rs` 里用 `pub mod cmn; pub mod eng; ...` 逐个声明，编译后每个文件的 `STOPWORDS_<LANG>` 常量成为二进制里的一段静态字符串数据。`stopwords.rs` 通过 `use crate::stopwords::*` 导入这些模块。这一步决定了 Sonic 的多语言能力是**编译期确定**的：想加一种语言要新增 `.rs` 文件、加 mod 声明、加 static、加 match 分支，四处改动，然后重新编译。没有运行时语言包下载，也没有热更新——这与「轻量、无外部依赖」的定位一致。

### 第二步：首次用到时懒加载成 HashSet

`static STOPWORDS_CMN: LazyLock<HashSet<String>> = LazyLock::new(|| make(cmn::STOPWORDS_CMN))`。第一次 `&*STOPWORDS_CMN` 发生解引用时，`LazyLock` 执行闭包：`make` 遍历字符串数组，对每项 `nfkd().to_string()`，收进 `HashSet<String>`。`nfkd()` 在这里是必须的——`is_stopword` 查表前也对词做 `nfkd()`，两边归一化方式一致才能匹配。若不做，带重音的 `adéu` 与分解后的 `adeu + 组合重音` 就会查不到。这个细节把上一页讲的 Unicode 归一化与本页的停用词表接了起来。

### 第三步：`is_stopword` 的判定顺序

预处理循环里每个归一化词调 `is_stopword(normalized, lang, &stopwords_config)`。函数先把词 `nfkd()`，再依次走 `deny` → `locale=None` → `allow` → 语言表。如果 `locale` 是 `None`（比如没传语言码且文本太短没检测出语言），直接返回 false——一个词都不当停用词。这意味着短文本即使含有 `the`、`de` 也不会被过滤，除非调用方显式传语言码。这正是「查询时也要传 lang」的原因：语言码是短文本得到正确停用词过滤的唯一途径。

### 第四步：按语言选切词器

`Lexer` 的 `lex` 内部用 `Tokenizer { lang }` 切词。`tokenize` 按 lang 分派：中文走 jieba、日文走 Lindera、其他走 `unicode_word_indices()`。jieba 分支的 `.cut(text, false)` 第二参数表示不开「搜索模式」（更细粒度），得到的是词级别切分；Lindera 用 UniDic 词典做形态分析，返回 `token.text`。所有分支都返回 `(byte_offset, word)` 对——jieba 与 Lindera 的原始偏移在这里被统一成字节下标，词法层后续按这个下标切原文 span。若日文 Lindera 初始化失败，代码打 warn 并回退到 `unicode_word_indices()`，保证不会因为词典问题让整条查询挂掉。

### 第五步：词干算法的挑选与惰性缓存

`preprocess` 里有一段 `#[cfg(feature = "stemming")]` 代码：先造 `OnceCell<Option<Stemmer>>`，对每个 token，`stemming_algorithm.get_or_init` 在第一次调用时按 `lang` 调 `snowball_algorithm(lang)` 并 `map(Stemmer::new)`。挑出的 Stemmer 对整个文本只挑一次，存在 cell 里；后续 token 复用同一个算法实例。`Stemmer` 的 `stem` 对归一化词的 `Cow` 结果做处理：若返回 `Borrowed`（没变化）什么都不做；若返回 `Owned(new_word)`，把 `text_normalized` 截断到 `span.start_normalized`、追加新词、更新 `span.end_normalized`。这一步会改变归一化文本的长度，但 span 的原文区间不变——原文位置始终 anchored 在 `text_original` 上。

### 第六步：语言码的解析与模式映射

命令层解析元参数时调 `QueryGenericLang::from_value(meta_value)`：`"none"` 得到 `Disabled`，合法 ISO 639-3 码得到 `Enabled(lang)`，非法码返回 `None` 让命令层报错。`TokenLexerMode::from_query_lang` 把 `Enabled` 与 `None`（未指定）都映射成 `NormalizeAndCleanup`，只有 `Disabled` 映射成 `NormalizeOnly`。`should_cleanup()` 返回 true/false，服务端据此设置预处理器的清理行为。这条映射有个值得注意的默认值：不传语言码时仍走清理路径（引擎自动检测），所以「查询时也要传 lang」主要针对的是「短文本检测不出语言」和「强制关闭清理」两种场景——不是每次都必须传。

### 第七步：中文偏移的字节/字符陷阱

jieba 的 `Token::byte_start` 名字叫 byte，实际返回的是字符偏移；词法层期待的是字节偏移。若不转换，含多字节字符的中文文本上 `&text[start..end]` 会 panic。源码没有在 jieba 分支做转换，而是在测试 `test_tokenizer_cmn_yields_byte_offsets` 里把这个语义固定下来：断言返回的偏移是 3、9、15 这样的字节值。这意味着实际运行依赖 jieba-rs 0.11 的行为与测试一致——测试既是回归保护也是契约说明。紧接着的 `test_preprocessor_cmn_tokens_have_valid_ranges` 从 `PreprocessorOutput` 侧验证每个 token 的区间能安全切片原文。两道测试合起来覆盖了「切词器 → span → token 切片」的整条偏移链。

### 第八步：三语言路径的协作与成本

把三条语言路径的成本摆在一起：中文用 jieba 切词 + 中文停用词表 + 无词干（snowball 无中文算法）；英文用 Unicode 词边界 + 英语停用词表 + English snowball 词干；日文用 Lindera（UniDic 词典）+ 日文停用词表 + Japanese snowball 词干（若启用）。词干化与停用词过滤都依赖语言，但切词只在中文/日文上特殊——拉丁语言统一走 Unicode 词边界，不按语言区别。这种「切词按语系分、词干与停用词按语言分」的划分，让拉丁语言共享同一套切词逻辑，而把特殊处理集中在 CJK 上。

<figure class="wiki-viz" data-viz="sonic-multilang-lang-to-mode" data-kind="flow-chart" data-title="QueryGenericLang 到 TokenLexerMode 的映射：语言码决定切词与清理方式"></figure>

## 一次操作里数据怎么变

拿两段文本走完整链路，看语言码怎么改变切词、停用词与词干的最终结果。

| 步骤 | 中文文本「我来到北京清华大学」+ `cmn` | 英文文本 `The fox is tested` + `eng` |
|---|---|---|
| 命令解析 | `from_value("cmn")` → `Enabled(Lang::Cmn)` | `from_value("eng")` → `Enabled(Lang::Eng)` |
| 模式映射 | `NormalizeAndCleanup`，`should_cleanup()=true` | `NormalizeAndCleanup`，`should_cleanup()=true` |
| 切词 | jieba → `[(0,"我"),(3,"来到"),(9,"北京"),(15,"清华大学")]` | `unicode_word_indices()` → `The/fox/is/tested` |
| 归一化 | 每个词 case-fold，无重音折叠（默认） | `The` → `the`，`fox` → `fox` |
| 停用词 | 查 `STOPWORDS_CMN`（约 1105 行表） | 查 `STOPWORDS_ENG`（约 1303 行表），`the`/`is` 命中 |
| 词干 | `snowball_algorithm(Cmn)` → `None`，不词干化 | `Algorithm::English`，`tested` → `test` |
| 最终词元 | 我 / 来到 / 北京 / 清华大学 | fox / test（the、is 被过滤） |

若语言码改成 `none`，模式变成 `NormalizeOnly`：中文文本会退回 `unicode_word_indices()` 按空格/标点切（整句可能因无空格变成一个长词元），英文文本仍切出四个词但不再过滤停用词、不做词干化——`The` 经 case-fold 变成 `the` 保留，`tested` 也保留原样。这正是「有无语言码产出不同词元」的核心差异：**语言码同时影响切词、停用词、词干三件事**，不只是选一张表。

再看一次状态变化的细节。中英文两列在「模式映射」这一步就分道扬镳了吗？没有——两者都是 `NormalizeAndCleanup`，差别从「切词」才真正开始。中文这一列在 jieba 分支拿到四个 `(偏移, 词)` 对，偏移是 0、3、9、15 这样的字节下标；英文这一列走 `unicode_word_indices()`，按空格位置切出四个词。到了「停用词」这一步，两者都查语言表，但中文表里这些词都不是虚词，四个词全部保留；英文表里 `the` 和 `is` 命中，被 `filter_stopwords` 从归一化文本中 `truncate` 掉。最后一步「词干」上，中文这一列因 `snowball_algorithm(Cmn)` 返回 `None` 而跳过，英文这一列把 `tested` 归约成 `test`，并更新 span 的 `end_normalized`。所以两列最终都产出四个词元，但一个是「切出来的词」，一个是「过滤加归约后的词」，来源和加工轨迹完全不同。

真实的写路径还会把这些词元送进 `push`：每个唯一 token 的归一化形式经 `StoreTermHash` 哈希后写进 KV 倒排与 FST 词表。也就是说，语言码造成的词元差异会直接落盘——传 `cmn` 时盘上是「我/来到/北京/清华大学」四个词，不传时可能只留下整句一个词。索引一旦写成，查询时若用了不同的语言码，两个词元集合对不上，搜索就会漏召回。这不是抽象的「行为不同」，而是磁盘上真实的两组词条——这就是「查询时也要传 lang」在存储层的后果。

### 边界：未指定语言、日文回退与无词干语言

未指定语言码时 `QueryGenericLang` 为 `None`，`TokenLexerMode` 仍取 `NormalizeAndCleanup`，引擎走自动检测（上一页的快慢路径）——短文本可能检测不出语言，`locale=None`，停用词与词干都不生效，但切词仍按 Unicode 词边界。日文 Lindera 初始化失败时打 warn 并回退 Unicode 切词，但语言仍是 `Lang::Jpn`，所以停用词表与词干算法仍按日文走——切词降级不连带停用词降级。中文与日文等无 snowball 算法的语言，`snowball_algorithm` 返回 `None`，`OnceCell` 缓存这个 None，每次词干分支都被跳过——这是 feature 开启但算法缺失时的安全降级。

还有一个容易忽略的边界：`stemming` 与 `tokenizer-chinese` 是编译期 feature，不是运行时开关。若构建时关掉 `stemming`，即便传了 `eng` 语言码，`stemming_enabled` 配置字段都存在不了，词干分支整段被 `cfg` 剔除；若关掉 `tokenizer-chinese`，即便传 `cmn`，中文也会退回 `unicode_word_indices()`。换句话说，「语言码能改变什么」的上限由编译期 feature 决定，运行期语言码只是在这个上限内选择。部署一个裁剪过的 Sonic 二进制时，必须先确认它编进了哪些 feature，再决定传什么语言码。这个边界把本页与配置页讲的 feature 体系连在了一起：语言支持不是纯粹的运行时能力，而是「编译期能力 × 运行期语言码」两层的乘积。

## 关键取舍

**编译期静态表 vs 运行时语言包。** 71 张表编译进二进制、首次访问懒加载，查询零 I/O、无外部依赖；代价是加语言要重新编译、二进制体积随语言数增长。对「轻量搜索后端」这是明确的选择。

**jieba/Lindera 特殊切词 vs 统一 Unicode 词边界。** CJK 用专门分词器，切词质量高；代价是引入可选依赖与 `LazyLock` 初始化成本，还有 jieba 偏移语义的陷阱（靠测试守护）。拉丁语言统一走词边界，省掉按语言分派的复杂。

**语言码三值语义 vs 布尔开关。** `Enabled(Lang)` / `Disabled` / 未指定三态，区分了「指定语言」「强制关闭语言处理」「自动检测」；代价是调用方必须理解 `none` 与「不传」的差别——前者关闭清理，后者走自动检测。

**词干作为可选 feature vs 默认开启。** `stemming` 与 `tokenizer-chinese` 在默认 feature 里，`tokenizer-japanese` 要显式开；让二进制体积与依赖可按场景裁剪，代价是默认构建就已经包含两套分词器与 snowball 词典。

## 边界与常见误解

- **以为停用词表是运行时下载的。** 它们是编译进二进制的静态 `.rs` 文件，加语言要重新编译，不能热更新。
- **以为 71 张表启动时全加载。** `LazyLock` 让每张表首次用到才构造，只访问实际查询的语言。
- **以为 `lang_stopwords` 有缺省分支。** 它是穷尽 `match`，新增 whatlang 语言必须补分支，否则编译失败。
- **以为 `none` 与「不传语言码」等价。** `none` → `Disabled` → `NormalizeOnly`；不传 → `None` → `NormalizeAndCleanup`（自动检测）。
- **以为切词方式按语言一一对应。** 只有中文与日文特殊处理，其余所有语言共用 `unicode_word_indices()`。
- **以为 jieba 返回的偏移直接是字节。** 测试揭示它是字符偏移但被当作字节用，靠 `test_tokenizer_cmn_yields_byte_offsets` 固定契约。
- **以为中文有 snowball 词干。** `snowball_algorithm(Cmn)` 返回 `None`，中文跳过词干化，只做切词与停用词。
- **以为用户配置压不过自动检测。** `is_stopword` 里 `deny`/`allow` 先于语言表判定，用户配置始终优先。
- **以为日文切词失败会连带停用词失效。** Lindera 失败只回退切词，`lang` 仍是 `Lang::Jpn`，停用词与词干照常按日文走。
- **以为三份表规模差不多。** `cmn.rs` 约 1105 行、`eng.rs` 约 1303 行、`jpn.rs` 约 141 行，日文表远小于中英表。这个差异来自语言本身的虚词数量，而非维护者投入的多少。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/stopwords/` | `cmn.rs` / `eng.rs` / `jpn.rs` | 71 个语言的静态停用词表 |
| `core/src/lexer/stopwords.rs` | `LexerStopWord` / `lang_stopwords` / `is_stopword` | 静态表懒加载与四级停用词判定 |
| `core/src/lexer/token.rs` | `Tokenizer` / `tokenize` / `TOKENIZER_JIEBA` | 按语言分派切词器 |
| `core/src/lexer/stemming.rs` | `snowball_algorithm` | 按语言挑词干算法 |
| `core/src/config.rs` | `UnicodeNormalization` / `StopwordsConfig` | 归一化枚举与 allow/deny 用户词表 |
| `core/src/executor/types.rs` | `QueryGenericLang` / `from_value` | 语言码解析与三值语义 |

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：本页符号出处，主文件为 `core/src/lexer/stopwords.rs` 与 `core/src/lexer/token.rs`。
- [ISO 639-3 语言码标准](https://www.loc.gov/standards/iso639-2/php/code_list.php)：`cmn`、`eng`、`jpn` 等三字母语言码的来源。
- [Snowball 词干算法](https://snowballstem.org/)：Sonic 通过 `waken_snowball` 使用的词干算法家族。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文模态把分词与语言处理留给写入方，内核只消费 token 流；Sonic 把多语言能力内建进 `preprocess`，让语言码成为命令协议的一等参数。对 agent 工程有三条启示：其一，**静态表 + 懒加载适合语言分布长尾的场景**——常驻内存只装实际用到的语言，避免启动即全量加载；其二，**同一能力在切词/词干/停用词三条线上按不同粒度分派**（切词按语系、词干与停用词按语言），比强行统一更贴合语言特性；其三，**偏移语义要写进测试而不是注释**，jieba 的「字符偏移当字节用」靠两道断言固定，这类跨库契约用测试守护比文字说明可靠得多。
