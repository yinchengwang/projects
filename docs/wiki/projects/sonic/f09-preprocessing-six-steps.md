---
project: sonic
feature: preprocessing-six-steps
title: 预处理流水线的六步变换：从原文到可索引词元
page_type: feature
schema_version: 2
refs:
  - path: core/src/lexer/token.rs
    symbols: [Preprocessor, preprocess, PreprocessorOutput, TokenSpan, TokensIter, Token, TokenKind, SpecialTokenKind, Lexer, LexerTokens, Tokenizer, Normalizer, Stemmer, SPECIAL_PATTERNS, UniqueBy]
  - path: core/src/config.rs
    symbols: [NormalizationConfig, TokenizationConfig, UnicodeNormalization, StopwordsConfig, to_stopwords]
  - path: core/src/lexer/stemming.rs
    symbols: [snowball_algorithm]
  - path: core/src/lexer/stopwords.rs
    symbols: [is_stopword, guess_lang]
  - path: core/src/executor/push.rs
    symbols: [push, UniqueBy]
---

# 预处理流水线的六步变换：从原文到可索引词元

## 先讲个场景

你在 Sonic 里 `PUSH` 一段法文：`J'ai déjà visité Paris`，随后用 `QUERY` 查 `deja visite paris`。如果没有预处理，索引里存的是 `déjà`、`visité` 这些带重音的原形，查询词却是 ASCII，两边字节完全不同，一个也命不中。再看一个英文例子：文档里是 `running`，查询是 `run`；如果词干化没开，同样查不到。同一段文本还会遇到邮箱、URL 这类不该被拆散的特殊串，以及 `the`、`a` 这种不该占倒排槽位的停用词。

调用方丢进来的就是一段原文，引擎要把它变成一串可索引词元，同时还得记住每个词元在原文里的位置——高亮、短语查询都要靠位置把结果映射回调用方自己的文档。这听起来像一串简单的字符串操作，但源码里是一条有严格顺序的六步流水线：先探测语种，再切词与识别特殊模式，接着大小写折叠，再做 Unicode 归一与重音折叠，然后判停用词，最后词干化。**关掉任何一步都会改变召回**，而且改变的方式各不相同：关掉重音折叠会丢跨口音命中，关掉停用词过滤只会多占槽位，关掉词干化则让 `running` 与 `run` 彻底分家。

更微妙的是，这条流水线的输出不是一串 token，而是一个 `PreprocessorOutput`：它同时持有原文、归一化文本和一张 span 表。为什么存两份文本？为什么不直接存 `Vec<Token>`？这两个问题把「性能」与「位置可回溯」两件事绑在了一起。这一页就沿着 `Preprocessor::preprocess` 把这六步拆开，再看输出结构怎么支撑高亮与短语位置。

## 一句话职责

`Preprocessor::preprocess` 接收原文与可选语种提示，依次完成语种探测、`Lexer` 切词与特殊模式切分、`Normalizer` 的大小写折叠与 Unicode 归一/重音折叠、停用词判定与过滤、`Stemmer` 词干化，产出 `PreprocessorOutput { text_original, text_normalized, spans }`；调用方通过 `tokens()` 拿 `TokensIter` 惰性遍历，每次只借出一个 `Token`。

## 机制是什么

### 第一步：语种探测——只为需要的步骤付钱

`preprocess` 先看调用方有没有传 `lang`。传了就直接用；没传但 `filter_stopwords` 为真，就调 `detect_lang(text)`；没传但开了 `stemming_enabled`（feature-gated），也调一次；否则不探测，保持 `None`。这个分支结构很关键：**语种探测不是无条件跑的**，它只在停用词过滤或词干化真正需要时才发生。源码注释把「不探测」记成明确的一支，而不是默认探测。`detect_lang` 内部再按文本长度走快/慢两条路径，短文本用 n-gram、长文本用停用词投票——那是另一页的内容，这里只需知道它给后面两步提供 `Lang`。

### 第二步：切词与特殊模式——一条正则划出七个命名组

`Lexer::new(tokenization_config)` 拿配置，`lex(text, lang)` 里用 `LazyLock<Regex>` 编译 `SPECIAL_PATTERNS`。这条正则有七个命名组，按先后顺序为 `email`、`username`、`url`、`ipv4`、`phone`、`domain`、`id`。顺序即优先级：一个字符串先匹配到 email 就不会再被拆成 domain。`captures_iter(text).peekable()` 先找出所有特殊块，迭代器在两块之间用 `Tokenizer::tokenize` 切普通词，在特殊块上要么产出 `LexerToken::special`（`compat_split_special_patterns = false`，整块一个 token），要么用 `compat_split_special_patterns = true` 把块再切成若干 `CompatSubtoken`。默认配置是 `true`，为的是兼容 v1 索引——单测 `test_preprocessor_pattern_detection_optional` 明确对比了三种设置的输出。

### 第三步：大小写折叠——caseless 先于一切归一

`Normalizer::normalize` 的第一行对普通词与停用词调用 `caseless::Caseless::default_case_fold(token.raw.chars())`。它做 Unicode 大小写折叠，比简单的 `to_lowercase` 更彻底。折叠后的字符流再进入后面的归一分支。特殊词不走这条路：电话号码只保留数字与 `+`，其他特殊块整块 `push_str(token.raw)`。所以特殊模式的归一化策略与普通词**完全不同**——这是特殊 token 要单独标记的原因之一。

### 第四步：Unicode 归一与重音折叠——四个分支的组合

`(unicode_normalization, diacritic_folding_enabled)` 组成四个分支：`(None, false)` 直接收字符；`(Some(Nfc/Nfkc), false)` 套 `nfc()` 或 `nfkc()`；`(None, true)` 先 `nfd()` 再过滤掉 `is_combining_mark`，把 `é` 变成 `e`；`(Some, true)` 先做 NFD 去掉组合记号，再做用户选的 NFC/NFKC，源码注释解释顺序时说「先做折叠，因为它会把文本变成可能不是用户想要的形式」。默认两者都关：`unicode_normalization: None`、`diacritic_folding_enabled: false`。单测 `test_preprocessor_can_fold_diacritics` 给出直接证据：`I had a déjà-vu.` 默认归一化成 `i had a déjà vu`，打开重音折叠后变成 `i had a deja vu`。

<figure class="wiki-viz" data-viz="sonic-preprocess-six-steps" data-kind="step-machine" data-title="Preprocessor::preprocess 的六步：探测、切词、大小写折叠、归一、停用词、词干化"></figure>

### 第五步：停用词判定与过滤——删了还要留个 index

归一化后，`is_stopword(normalized, lang, &self.stopwords_config)` 判定。`detect_stopwords` 为假时根本不查；为真且命中时若 `filter_stopwords` 为真，就把 `text_normalized.truncate(start_normalized)` 撤回刚写入的词，然后 `continue 'tokenization` 跳过；若 `filter_stopwords` 为假，则把 `token.kind` 改成 `TokenKind::Stopword` 保留下来，让搜索知道它是停用词但不删。那个 `index` 来自最初的 `enumerate()`，即使词被删掉，后续词的 `index_in_tokenized_text` 仍带着它的原始序号——注释写得很明确：`Index takes stopwords into account, even if skipped`。这是位置语义的一处关键约定。

### 第六步：词干化——一次选定算法，逐词原地替换

词干化在 `#[cfg(feature = "stemming")]` 下生效。`stemming_algorithm` 是一个 `OnceCell<Option<Stemmer>>`，第一次用到时才按 `lang` 调 `snowball_algorithm(lang)` 生成 `Stemmer::new`，之后复用。`Stemmer::stem` 对归一化文本切片做词干化，返回 `Cow::Borrowed` 就什么都不做，`Cow::Owned(new_word)` 就把文本在 `start_normalized` 处截断、写入新词、更新 `span.end_normalized`。`snowball_algorithm` 是一张语种到算法的映射（英语→`English`、法语→`French`、西语→`Spanish` 等），未映射的语种返回 `None`。**原地替换意味着 span 的归一化区间会变短，但原文区间不受影响**——这正是两份文本要并存的原因。

## 数据结构长什么样

### `PreprocessorOutput`：两份文本加一张 span 表

```rust
pub struct PreprocessorOutput<'s> {
    text_original: &'s str,
    text_normalized: String,
    spans: Vec<TokenSpan>,
}
```

`text_original` 借用输入，零拷贝；`text_normalized` 是新建的 `String`，用 `String::with_capacity(text.len() + 1)` 预分配——注释解释 NFKC 归一化不会让长度超过原文，多出的 1 字节是为了避免末尾空格触发重分配。`spans` 用 `Vec::with_capacity(text.len() / 8)` 起步，注释说初始化低容量比 `Vec::new` 好，反正会填满。结构上没有 `Vec<Token>`：token 是遍历时现造的。

### `TokenSpan`：位置、种类与哈希缓存

每个 span 存 `start_original`、`end_original`、`start_normalized`、`end_normalized`、`kind`、`index`、`hash`。原文区间来自切词器的字节偏移，归一化区间来自 `Normalizer::normalize` 返回的起止；`index` 是 `enumerate()` 的原始序号；`hash` 是 `Rc<OnceCell<StoreTermHash>>`，惰性计算。用 `Rc` 是因为 `TokensIter::next` 每次产出的 `Token` 要共享同一个哈希缓存，多次 `tokens()` 遍历不必重算 xxHash。

<figure class="wiki-viz" data-viz="sonic-preprocess-dual-text" data-kind="struct-layout" data-title="PreprocessorOutput 的双文本与 span：原文区间与归一化区间并存"></figure>

### `TokensIter`：借出 token 的惰性迭代器

`TokensIter { text_original, text_normalized, spans: std::slice::Iter<TokenSpan> }` 只有三个字段。`next()` 从 `spans.next()` 取一个 span，用它的四个区间分别切原文与归一化文本，造出一个 `Token`。`size_hint` 与 `ExactSizeIterator::len` 都直接转发给底层 slice 迭代器，所以调用方可以先知道 token 数量再决定预分配。`Token::hash()` 在 `Rc<OnceCell>` 上 `get_or_init`，第一次调用才算 `StoreTermHash::from(normalized)`。

### `Token` 与 `TokenKind`：三种种类

`Token` 存 `original`、`normalized`、`kind`、`start`、`end`、`index_in_tokenized_text` 与共享哈希。`TokenKind` 是三值枚举：`Normal`、`Special(SpecialTokenKind)`、`Stopword`。`SpecialTokenKind` 列出 `EmailAddress`、`Username`、`Url`、`Ipv4`、`PhoneNumber`、`Domain`、`Id`、`CompatSubtoken` 八种。`is_special()` 用 `matches!(kind, TokenKind::Special(_))`，搜索侧据此关闭模糊匹配——特殊 token 不该被纠错。

### 三个配置分组

`NormalizationConfig` 有 `unicode_normalization: Option<UnicodeNormalization>`、`diacritic_folding_enabled: bool`、feature-gated 的 `stemming_enabled`。`UnicodeNormalization` 只有 `Nfc` 与 `Nfkc` 两个变体，serde 用 `snake_case`。`TokenizationConfig` 有 `detect_special_patterns` 与 `compat_split_special_patterns`（serde alias 为 `split_special_patterns`）。`StopwordsConfig` 的 `allow` / `deny` 两个 `HashSet<String>` 经 `to_stopwords` 反序列化，逐个做 `nfkd()` 归一——**配置里的停用词也被归一化**，否则带重音的配置词永远匹配不到归一化后的文本。

### 四个结构的分工一览

把四个核心类型排在一起，可以更清楚看到「谁拥有数据、谁只是视图、谁在什么时候算哈希」：

| 类型 | 拥有什么 | 生命周期 | 何时计算哈希 |
|---|---|---|---|
| `PreprocessorOutput` | 原文借用 + 归一化 `String` + `Vec<TokenSpan>` | 绑定输入 `&'t str` | 不计算 |
| `TokenSpan` | 四类区间 + `kind` + `index` + `Rc<OnceCell>` | 随 `spans` 存活 | 不计算，只存缓存槽 |
| `TokensIter` | 对 span 的 slice 迭代器 + 两段文本引用 | 绑定 `&'s PreprocessorOutput` | 不计算 |
| `Token` | 四个借用字段 + 种类位置副本 + 共享哈希单元 | 每次 `next()` 现造 | 首次 `hash()` 惰性算 |

`Rc<OnceCell<StoreTermHash>>` 是这条链上唯一的共享可变状态：它让多次 `tokens()` 遍历、多处 `Token::hash()` 调用共享同一个计算结果。代价是这套结构不是 `Sync`——`Rc` 不能跨线程，所以 `PreprocessorOutput` 设计成单次请求内构造、消费、丢弃，不跨线程共享。这正好符合 Sonic 的执行模型：一个连接线程处理一条命令，预处理结果只在本次 `push` 或 `search` 里用。

### span 里的 index 为什么不能省

`TokenSpan::index` 来自切词循环的 `enumerate()`，即使一个词因为停用词被 `continue` 掉，后续词的序号仍按切词器的原始输出递增。这个设计让「第 N 个词」在过滤前后含义稳定。源码注释特意写明 `Index takes stopwords into account, even if skipped`——如果改成过滤后重编号，短语查询里「相邻词」的判断就会把被删的停用词忽略掉，语义从「原文相邻」漂移到「索引相邻」。对调用方而言，`Token::index_in_tokenized_text` 暴露的就是这个原始序号；想要「不算停用词的序号」，文档建议自己用 `Iterator::enumerate`。

## 怎么实现的

### 语种判定先于一切

`preprocess` 的开头是一段 `match lang`，三种情况下会调用 `detect_lang`：显式提示为 `None` 且过滤停用词、显式提示为 `None` 且开了词干化。提示为 `Some` 时尊重调用方。这个顺序保证后面的 `is_stopword` 与 `snowball_algorithm` 都拿到同一个 `Lang`，不会出现「停用词按英语、词干按法语」的错配。

### 切词器的双缓冲推进

`LexerTokens::next` 里维护 `regex_cursor` 与 `tokens: Option<(iterator, end)>`。每次先看看是否还在吐普通词，吐完把游标推到特殊块末尾；再 `peek()` 下一个特殊块，先把它之前的 gap 用 `Tokenizer::tokenize` 切成普通词，返回第一个并把剩余迭代器存起来；然后按 `compat_split_special_patterns` 决定整块产出还是切成 `CompatSubtoken`。最后没有更多特殊块时，把剩余文本一次性切完。这是一台典型的状态机，靠两个缓冲避免反复扫描同一段文本。

### 归一化的四分支与原地写入

`Normalizer::normalize` 返回 `(usize, usize)`，即写入 `text_normalized` 的起止偏移。它先把 `start_normalized` 记成当前长度，再按 token 种类分道：普通词与停用词走大小写折叠加四个归一分支；电话号码只留数字与 `+`；其他特殊词原样写入。返回时 `text_normalized.len()` 就是终点。这个「返回区间」的设计让调用方不需要二次查找词在归一化文本里的位置。

### 过滤时为什么要 truncate

`filter_stopwords` 命中时，`text_normalized.truncate(start_normalized)` 把刚追加的归一化词撤回。这一步不能省：归一化文本是连续拼出来的，如果停用词留在里面，后面 `TokensIter` 用 span 的归一化区间切片就会切到错误内容。`filter_stopwords = false` 时不撤回，而是把 `token.kind` 改成 `Stopword` 保留，这样 span 仍然对齐。

### 词干化的原地替换

`Stemmer::stem` 拿到 `Cow::Owned(new_word)` 时，对 `text_normalized` 做 `truncate(start_normalized)` 再 `push_str(new_word)`，并更新 `span.end_normalized`。因为替换后的词可能比原来短或长，span 必须跟着变；而 `start_original` / `end_original` 一个字节都不动。这就是「高亮还能对上原文」的机制：原文区间始终来自未修改的输入。

### 收尾：空格与 span 的落盘

循环末尾给 `text_normalized.push(' ')`，循环结束后 `_ = text_normalized.pop()` 去掉最后一个空格。注释解释空格只是为了打印时可读，不是必需的；`+1` 的预分配正是为了这一步不触发重分配。最终 `PreprocessorOutput` 把原文、归一化文本、span 表一起交出去。调用方 `tokens()` 得到 `TokensIter`，其中 `Token::hash()` 把归一化的词交给 `StoreTermHash::from` 算 u32，供后续 `UniqueBy` 去重与 KV 键生成使用。

## 一次操作里数据怎么变

拿 `J'ai déjà visité Paris`，语种提示 `Some(Lang::Fra)`，`filter_stopwords = true`，`diacritic_folding_enabled = true`，`stemming_enabled = false` 走一遍。

| 步 | 动作 | 归一化文本 | span 数 |
|---|---|---|---|
| 0 | 输入 | `J'ai déjà visité Paris` | 0 |
| 1 | 探测/采用语种 | 不变，`lang = Fra` | 0 |
| 2 | 切词（含特殊模式） | 暂未写入 | 5（含 `J'ai` 拆出的词） |
| 3 | 大小写折叠 | `j'...` 逐步累积 | 5 |
| 4 | 重音折叠 | `j'ai deja visite paris`（末尾空格前） | 5 |
| 5 | 停用词过滤 | `j'ai deja visite paris`（`ai` 视配置保留或删） | 4 或 5 |
| 6 | 词干化关闭 | 不变 | 同上 |
| 7 | pop 尾空格 | `j'ai deja visite paris` | 同上 |

再看英文的 `running` 场景：打开 `stemming_enabled` 且语种为 `Eng` 时，第 6 步会把归一化词 `running` 换成 `run`，`end_normalized` 相应缩短 3 字节，`end_original` 仍指向原文 `running` 的末尾。查询侧只要用同一份配置做预处理，`QUERY run` 与索引里的 `run` 就能对上；配置不一致则是经典故障——索引时开了词干、查询时没开，两边词形不同，召回悄悄归零。反过来也一样：索引时没收重音、查询时开了折叠，查询词被折叠成 ASCII 而索引里还是带重音的原形，同样查不到。这两类故障都不会报错，只表现为「明明有数据却搜不到」，排障时最容易误判成数据没写进去。

把第 2 步的特殊模式也放进同一句话看：`J'ai` 里的撇号不会被当词内字符，切词器把它拆开；但 `support@example.org` 会先被七命名组正则整块命中，再按 `compat_split_special_patterns` 决定切成 `support` + `example.org` 两个 `CompatSubtoken` 还是保留成一个 `EmailAddress`。同一个句子里既有普通词、又有特殊串时，两条路径在同一趟 `LexerTokens::next` 里交替推进：先吐 gap 里的普通词，再吐特殊块，最后吐剩余普通词，游标单调向右，任何一段文本只扫一遍。电话号码又是另一条支路——归一化时只保留数字与 `+`，所以 `+44 20 7946` 这类串在索引侧会变成一个紧凑的、由数字加号组成的词，查询侧必须用同一套规则才能命中。

还有一处容易低估的细节：配置里的停用词在 `to_stopwords` 里逐个做 `nfkd()`，而文本侧默认不做 Unicode 归一，只在不开启时保留原字节。这意味着一个带组合记号的停用词若只配置了 NFD 形式、文本里却是 NFC 形式，两边仍可能对不上——除非调用方显式打开 `unicode_normalization`。这类「配置与运行期归一不一致」的坑，与词干化开关不一致属于同一类：预处理流水线每一步都是双向契约，索引侧与查询侧必须使用完全相同的配置。

<figure class="wiki-viz" data-viz="sonic-preprocess-diacritics" data-kind="state-diff" data-title="同一句话开关 diacritics folding：重音字符折叠到 ASCII 前后"></figure>

## 关键取舍

**缓存优化 vs 结构直观。** `PreprocessorOutput` 存两份文本加 span 表，而不是 `Vec<Token>`，换来更少的分配与更好的缓存局部性（源码直接贴了一段性能演讲链接）。代价是调用方必须理解「位置是区间、token 是借出视图」这套间接层，不能直接拿一个拥有所有权的 token 列表改。

**原地截断 vs 另建字符串。** 停用词过滤用 `truncate` 撤回、词干化用 `truncate + push_str` 替换，避免为每一步建中间字符串。代价是 span 的归一化区间必须在每次原地修改后同步更新，漏一处就会导致切片错位。

**默认关重音与词干 vs 开箱即用的召回。** `NormalizationConfig::default` 把 `diacritic_folding_enabled` 与 `stemming_enabled` 都设为 false，只有大小写折叠无条件执行。好处是行为可预测、不 surprise；代价是法文/西文用户必须自己打开配置，否则跨口音查询查不到。

**兼容 v1 的整块切分 vs 完整的特殊 token。** `compat_split_special_patterns` 默认 true，把邮箱切成 `CompatSubtoken` 片段，让新旧索引的 posting 兼容；代价是 `EmailAddress` 这种语义被抹平，只能靠「仍是 Special」保留一半语义。

## 边界与常见误解

- **以为 `PreprocessorOutput` 里存着 `Vec<Token>`。** 它只存原文、归一化文本与 `Vec<TokenSpan>`；token 是 `tokens()` 遍历时按 span 现造的借用视图。
- **以为 `impl_transparent_wrapper_utils` 是 repr(transparent)。** 它是宏名，与布局无关；这一页的输出结构也不是零拷贝——归一化文本一定是新建的 `String`。
- **以为停用词过滤后位置会重排。** 不会。`index` 来自切词时的 `enumerate()`，被删的停用词仍占位，注释写明 `Index takes stopwords into account, even if skipped`。
- **以为特殊模式与普通词走同一套归一化。** 电话号码只保留数字与 `+`，其他特殊块原样写入（`TokenKind::Special(_)` 分支），不做大小写折叠与重音折叠。
- **以为词干化会改动原文。** 只改归一化字符串与 span 的归一化区间；原文区间始终指向未修改的输入，所以高亮仍能对上。
- **以为语种探测总在跑。** 只在调用方没给 `Lang` 且开了停用词过滤或词干化时才跑；其余情况 `lang` 保持 `None`。
- **以为 `Rc<OnceCell<StoreTermHash>>` 能跨线程共享。** `Rc` 不是 `Send`/`Sync`，`PreprocessorOutput` 只能在单条命令内用；多次遍历共享哈希缓存靠的是同一个 `Rc`，不是并发。
- **以为 `text_normalized` 里的空格是词。** 循环里每吐一个词追加一个空格，纯粹为了打印可读；结尾再 `pop()` 掉。它不进 span，也不参与任何词的区间。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/lexer/token.rs` | `Preprocessor` / `preprocess` | 六步流水线的编排者 |
| `core/src/lexer/token.rs` | `PreprocessorOutput` / `TokenSpan` / `TokensIter` | 双文本 + span 表与惰性 token 视图 |
| `core/src/lexer/token.rs` | `Lexer` / `LexerTokens` / `SPECIAL_PATTERNS` | 七命名组正则与双缓冲切词 |
| `core/src/lexer/token.rs` | `Normalizer` / `Stemmer` / `OnceCell` | 四分支归一化与惰性选算法 |
| `core/src/config.rs` | `NormalizationConfig` / `to_stopwords` | 开关与配置停用词的 NFKD 归一 |
| `core/src/lexer/stemming.rs` | `snowball_algorithm` | 语种到 Snowball 算法的映射 |

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：本页符号出处，主文件为 `core/src/lexer/token.rs`。
- [Sonic 配置说明 CONFIGURATION.md](https://github.com/valeriansaliou/sonic/blob/master/CONFIGURATION.md)：归一化、分词、停用词三组开关的用户侧说明。
- [Unicode 规范化形式 NFC/NFD/NFKC/NFKD](https://unicode.org/reports/tr15/)：重音折叠依赖的 NFD 分解与组合记号定义。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文模态把词元位置直接写进段内的位置表，查询时能回查原文；Sonic 把位置留在内存态 span 表里，落盘后只剩词到 id 的映射。对 agent 工程有三条启示：其一，**惰性视图 + 双文本是缓存友好但认知负担高的结构**，文档必须把「token 是借出的切片」写清楚；其二，**默认关闭语义增强（重音/词干）会把召回责任推给配置**，索引与查询配置必须成对管理，否则静默查不到；其三，**原地截断要求所有派生区间同步更新**，这类不变式最好封进一个函数，别散落在六个步骤里。
