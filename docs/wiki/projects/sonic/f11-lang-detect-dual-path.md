---
project: sonic
feature: lang-detect-dual-path
title: 语言检测的快慢双路径：长度阈值、n-gram 与停用词投票
page_type: feature
schema_version: 2
refs:
  - path: core/src/lexer/token.rs
    symbols: [detect_lang, detect_lang_slow, detect_lang_fast, lang_detection, TEXT_LANG_TRUNCATE_OVER_CHARS, TEXT_LANG_DETECT_PROCEED_OVER_CHARS, TEXT_LANG_DETECT_NGRAM_UNDER_CHARS, floor_char_boundary, preprocess]
  - path: core/src/lexer/stopwords.rs
    symbols: [guess_lang, lang_stopwords, script_langs, is_stopword, make, STOPWORDS_ENG]
  - path: core/src/config.rs
    symbols: [StopwordsConfig]
  - path: core/src/executor/types.rs
    symbols: [QueryGenericLang, from_value]
---

# 语言检测的快慢双路径：长度阈值、n-gram 与停用词投票

## 先讲个场景

一个用户往 Sonic 里 `PUSH` 一段法文文本，希望引擎把 `le`、`la`、`de` 这类虚词当停用词剔掉；另一个用户查询中文短语，希望引擎按中文分词而不是按空格切。这两件事都要求引擎**先知道这段文本是什么语言**——但两段文本的长度可能天差地别：一条推文只有十几个字节，一篇论文摘要有好几百字节。

如果对任何长度都用同一套语言识别算法，就会遇到一个很实际的两难：统计语言模型（n-gram/trigram）识别得准，但源码注释直接承认它「almost 10x slower」；停用词计数法快得多，可短文本里根本没几个停用词，数不出来就只能瞎猜。Sonic 的做法是按文本长度把这两条路分开：短句走慢但准的 n-gram，长句走快但依赖停用词的路线，任一路失败再用另一路兜底。

更细的是，语言检测并不是「永远要算」——它在 `preprocess` 里只在特定条件下触发，用户显式传了语言码就直接用，没传且确实需要清理时才会探测。这一页就把这条从「要不要探测」到「走哪条路」再到「失败怎么回退」的完整决策链讲清楚，并把三个长度常量的真实语义、两条路各自怎么投票、置信度低时如何改判一一落到源码上。

## 一句话职责

`detect_lang` 按文本长度在 `detect_lang_slow`（n-gram 统计模型）与 `detect_lang_fast`（脚本判定 + 停用词投票）之间二选一，任一路失败或不可靠就用另一路回退，产出 `Option<Lang>` 供下游的停用词过滤与词干化选用。

<figure class="wiki-viz" data-viz="sonic-lang-detect-branch" data-kind="flow-chart" data-title="detect_lang 的选择分支：长度阈值决定先走 n-gram 还是停用词快路径"></figure>

## 机制是什么

### 三个长度常量把文本分档

`lang_detection` 模块顶部定义了三个常量：`TEXT_LANG_DETECT_PROCEED_OVER_CHARS = 20`、`TEXT_LANG_DETECT_NGRAM_UNDER_CHARS = 60`、`TEXT_LANG_TRUNCATE_OVER_CHARS = 200`。这三个数把输入切成四档。**先要注意一个反直觉的事实**：常量名叫 `..._CHARS`，但代码比较的是 `text.len()`——字节长度，不是 Unicode 字符数。对中文这类多字节文本，「200」实际只能装约 66 个汉字。这个命名与实现的不一致是全页最容易踩的坑，读源码时不能被名字带偏。

### 先判断「要不要探测」，再判断「走哪条路」

`detect_lang` 的第一道门是 `text.len() < TEXT_LANG_DETECT_PROCEED_OVER_CHARS` 就直接返回 `None`——不到 20 字节的文本连探测都不做，下游按「无语言」处理。过了这道门才进入路径选择：`safe_text.len() < TEXT_LANG_DETECT_NGRAM_UNDER_CHARS`（不足 60 字节）走 `detect_lang_slow`，否则走 `detect_lang_fast`。中间还有一步 UTF-8 安全截断：超过 200 字节时调用 `floor_char_boundary` 找到不切断字符的边界，只取前 200 字节的 `safe_text` 参与检测，避免把统计模型浪费在过长的文本上。

### 两条路互为回退

慢路径 `detect_lang_slow` 调 `whatlang::detect(safe_text)`，拿到一个带置信度信息的 `info`；若 `info.is_reliable()` 为 false，就用 `LexerStopWord::guess_lang` 按停用词改判。快路径 `detect_lang_fast` 反过来：先用 `whatlang::detect_script` 判文字系统，再用 `guess_lang` 在该文字候选语言里数停用词；数不出来就回退到 `whatlang::detect_lang`。也就是说两条路都同时具备「主方法 + 备用方法」，只是主备顺序相反——慢路径主 n-gram、备停用词，快路径主停用词、备 n-gram。这正是注释说的「hybrid method that maximizes both accuracy and performance」。

### 检测结果服务谁

`preprocess` 在三种情况下会让 `lang` 落地：调用方显式传了 `Some(hinted_lang)` 就直接用；没传但 `filter_stopwords` 为真则调 `detect_lang`；没传且没要求过滤，但编译期开启了 `stemming` 且 `stemming_enabled` 为真，也调 `detect_lang`。探测出的 `lang` 一路喂给 `is_stopword` 按语言挑选停用词表，另一路喂给 `snowball_algorithm` 挑词干算法。所以语言检测不是独立功能，而是停用词过滤与词干化这两个下游的**共同前置**。

## 数据结构长什么样

### 阈值常量：三个 usize

三个常量都是编译期 `usize`，无配置入口，改它们要重新编译。它们的职责分别是：`TEXT_LANG_DETECT_PROCEED_OVER_CHARS` 是「值不值得探测」的门槛（20），`TEXT_LANG_DETECT_NGRAM_UNDER_CHARS` 是快慢路径的分水岭（60），`TEXT_LANG_TRUNCATE_OVER_CHARS` 是参与检测的文本上限（200）。三者构成 20 / 60 / 200 的阶梯：`[0,20)` 放弃，`[20,60)` 走慢路，`[60,200]` 走快路，`(200,∞)` 先截到 200 再走快路。

这样分档的实际意图是让「探测成本」与「文本提供的证据量」成正比。20 字节以下的文本几乎不可能数出可靠的停用词或 n-gram 分布，探测只是白花钱；20 到 60 字节的文本有一点证据但不多，值得用重模型；60 字节以上证据渐趋充分，轻量投票就够用；200 字节以上则证据早已溢出，再多的字对判语言没有帮助，截断反而把统计成本钉死在上限。四档之间不是均匀切分，而是按「证据够不够」和「成本值不值」两条线划出来的。注意这三档的边界值都是编译期常量，不会随配置变化——运维想调整只能改源码重新构建二进制。

### `Lang` 与 `Script`：whatlang 的两个枚举

`Lang` 是语言枚举（`Lang::Eng`、`Lang::Fra`、`Lang::Cmn`、`Lang::Jpn` 等），`Script` 是文字系统枚举（`Script::Latin`、`Script::Mandarin`、`Script::Cyrillic`、`Script::Katakana` 等）。慢路径的 `info.lang()` 返回 `Lang`、`info.script()` 返回 `Script`、`info.confidence()` 返回 0..1 的置信度；快路径用 `detect_script` 只拿 `Script`，再把它映射成该文字下的候选 `Lang` 列表。Sonic 自己不维护语言模型，`Lang`/`Script` 与 n-gram 统计都来自 `whatlang` 依赖（`core/Cargo.toml` 里 `whatlang = "0.18"`）。

### `LexerStopWord`：停用语表的静态持有者

`LexerStopWord` 是一个零大小单元结构体，真正的表是模块顶部的 70 多个 `static ...: LazyLock<HashSet<String>>`——`STOPWORDS_ENG`、`STOPWORDS_CMN`、`STOPWORDS_JPN`、`STOPWORDS_RUS` 等，每个由 `make(eng::STOPWORDS_ENG)` 这样的调用从 `stopwords/<lang>.rs` 的静态字符串数组构造，`make` 内部对每项做 `nfkd()` 归一化后收进 `HashSet<String>`。`LazyLock` 保证首次访问才构造，避免启动时一次性加载全部语言表。

### 候选语言列表：`script_langs` 的静态切片

`script_langs(script)` 返回 `&'static [Lang]`：例如 `Script::Latin` 映射到三十多种拉丁字母语言，`Script::Cyrillic` 映射到俄语、乌克兰语等八种，`Script::Mandarin` 只映射到 `Lang::Cmn`，`Script::Katakana | Script::Hiragana` 只映射到 `Lang::Jpn`。这个切片决定快路径要在多少种语言里数停用词——拉丁文字候选最多，所以快路径在拉丁文本上要做的比较也最多。

### `StopwordsConfig`：用户白名单与黑名单

`StopwordsConfig` 只有两个字段：`allow` 与 `deny`，都是 `HashSet<String>`，由配置反序列化时经 `to_stopwords` 做 `nfkd()` 归一化。它影响的是 `is_stopword` 的最终判定（deny 命中直接判停用词、allow 命中直接判非停用词），**不影响语言检测本身**——`guess_lang` 只查语言静态表，不读这两个集合。把这条分清，才能理解为什么说「检测结果服务停用词过滤」而不是反过来。

<figure class="wiki-viz" data-viz="sonic-lang-stopword-count" data-kind="collection-state" data-title="guess_lang 里各语言停用词命中数的累加：取计数最高者作为候选语言"></figure>

## 怎么实现的

### 第一步：`detect_lang` 的入口门控

函数一进来先打一条 `tracing::debug!`，然后查 `text.len() < TEXT_LANG_DETECT_PROCEED_OVER_CHARS`。这里用的是原始 `text` 的字节长度，不是截断后的 `safe_text`——顺序很重要：**先判短、再截断**。若不足 20 字节直接 `return None`，后面所有统计都不做。这个门控是整套机制的性能底线：日常搜索查询往往很短，绝大多数查询根本不会触发语言检测，省掉了本页后面描述的全部开销。

### 第二步：UTF-8 安全截断

过了 20 字节门后，检查 `text.len() > TEXT_LANG_TRUNCATE_OVER_CHARS`（200）。若超了，调用 `text.floor_char_boundary(TEXT_LANG_TRUNCATE_OVER_CHARS)` 取得一个不超过 200 且落在字符边界的下标 `end_index`，再取 `&text[..end_index]` 作为 `safe_text`；不超则 `safe_text = text`。这一步是必须的：如果直接 `&text[..200]`，遇到第 200 字节正好落在某个多字节字符中间就会 panic。`floor_char_boundary` 把「向下取整到合法边界」这件事交给标准库语义处理，保证了含中文、emoji 的文本不会因截断而崩。注意截断只影响检测输入，原文仍完整保存在 `PreprocessorOutput` 的 `text_original` 字段里供后续 span 切原文使用。

### 第三步：按 60 字节分派快慢路径

拿到 `safe_text` 后做第二次长度判定：`safe_text.len() < TEXT_LANG_DETECT_NGRAM_UNDER_CHARS`（60）走 `detect_lang_slow`，否则走 `detect_lang_fast`。两条分支都打了 `tracing::debug!`，明确写出用的是 slow 还是 fast 方法。这里的语义是：短文本里停用词太少，数不出来，所以宁可付 10 倍成本也要用统计模型；长文本里停用词足够多，快路径的投票结果就够可靠。注释还有一句「if either of these methods fails ... it will try using the other method in fallback」，说明分派只是**优先顺序**，不是硬性隔离。

### 第四步：慢路径的 n-gram 主判定

`detect_lang_slow` 先记 `Instant::now()` 作 `ngram_start`，然后调 `whatlang::detect(safe_text)`。它返回 `Option`——命中时 `Some(info)`，`info.lang()` 取语言、`info.script()` 取文字系统、`info.confidence()` 取置信度，日志把这三个值连同 n-gram 耗时一起打出来。这里的耗时是可观测的：日志格式串里带了 `{}s + {}ms`，直接印证了注释里「10x slower」的说法不是空谈——每次慢路径都要把 trigram 统计跑一遍。未命中时打一条 `no locale could be detected` 的 info 日志并返回 `None`，此时**不再尝试停用词回退**（回退只发生在命中但不可靠的分支）。

### 第五步：置信度不可靠时的停用词改判

慢路径命中但 `!info.is_reliable()` 时进入回退：调 `LexerStopWord::guess_lang(safe_text, info.script())`，把 `info.script()` 传进去限定候选语言范围。若 `guess_lang` 返回 `Some(alternate_locale)`，就用它**覆盖** n-gram 给出的 `locale`，并打日志 `detected more accurate locale from stopwords`；若返回 `None`，保留原 `locale`。注意这里的方向是「n-gram 为主、停用词改判」，且改判只在 n-gram 自认不可靠时发生——注释明确说这个 fallback「should not be too reliable for short texts」，所以慢路径对应的恰恰是短文本，停用词在这里只是勉强补位，质量并不高。这一条是理解「为什么短文本识别贵还不一定准」的关键。

### 第六步：快路径的脚本判定与投票

`detect_lang_fast` 同样先记 `Instant::now()`（变量名 `stopwords_start`），但主判定是 `whatlang::detect_script(safe_text)`，只识别文字系统，比完整语言识别轻得多。拿到 `Some(script)` 后调 `LexerStopWord::guess_lang(safe_text, script)`：若返回 `Some(locale)`，打日志并返回它；若返回 `None`，走回退 `whatlang::detect_lang(safe_text)`——注意这里直接调 `whatlang` 的 `detect_lang`，名字和 Sonic 自己的 `detect_lang` 完全一样但分属不同模块，读代码时要靠限定路径区分。`detect_script` 返回 `None`（无法判定文字）时，快路径直接返回 `None`，不尝试任何回退。

### 第七步：`guess_lang` 的计数循环

`guess_lang` 是两条路共用的投票器。它先用 `script_langs(script)` 取候选语言切片，然后把 `text.split_whitespace().collect::<Vec<&str>>()` 收集成词列表——注释专门解释了这次分配是值得的：候选语言很多、必须把整个列表走完（`cannot break early by design`），实测在约 100 字符文本上收集迭代器带来 65% 性能提升，且元素是引用、无额外堆分配。接着双重循环：外层遍历每个候选语言，取 `lang_stopwords(*script_lang)` 这张静态表；内层对每个词做 `word.nfkd().to_string()` 后查表，命中就把 `lang_count` 加一。注释特意说这是「simple split，不考虑大小写和标点，以避免内存分配与其他重操作」，并称之为「best-effort last-resort check」——快路径的「准」是有限度的。

### 第八步：最大命中者胜出

`guess_lang` 维护一对 `(likely_count, likely_lang)`：只有当某语言的 `lang_count > likely_count` 时才更新，且 `lang_count > 0` 才参与比较。循环结束后返回 `likely_lang`。「严格大于」意味着**平票时先出现的语言胜出**——候选列表顺序来自 `script_langs` 的静态数组，所以拉丁文字下平票偏向数组靠前的语言（Afr、Aka、Aze……）。这是一个未被注释点明但由代码确定的行为：投票不是概率模型，而是「数到最多者，平票取先」。最终返回的 `Option<Lang>` 交回 `detect_lang`，顺着 `preprocess` 的调用链流到 `is_stopword` 与词干化。

### 第九步：结果如何落到停用词判定

`preprocess` 拿到 `lang` 后，在词元循环里对每个归一化词调 `is_stopword(normalized, lang, &stopwords_config)`。`is_stopword` 先把词 `nfkd()`，依次查 `config.deny`（命中返回 true）、`config.allow`（命中返回 false），最后才 `LexerStopWord::lang_stopwords(locale).contains(&word)`。也就是说语言检测只是让「查哪张表」有了依据，用户的 allow/deny 始终拥有更高优先级。`filter_stopwords` 为真时命中的词被 `text_normalized.truncate` 剔除并 `continue 'tokenization`；为假时只把 `token.kind` 改成 `TokenKind::Stopword` 保留下来。这条链路把本页的检测结果与上一页讲的词元产出接上了。

### 第十步：为什么慢路径「贵一个数量级」

把两条路的计算量摆在一起就能看出成本差。慢路径 `whatlang::detect` 要对 `safe_text` 做完整的多语言 trigram 统计，对每个候选语言算概率分布；快路径 `detect_script` 只判字符区间（看到拉丁字母就归 Latin、看到汉字就归 Mandarin），成本近似线性扫描，随后 `guess_lang` 的代价是「候选语言数 × 词数」次 HashSet 查询。在长文本上，后者的绝对操作数可能不小，但每项都是常数时间的哈希查找，且代码用 `collect` 与静态表把常数压到极低——这正是注释敢说快 10 倍的经验依据。源码把这条经验写进 `detect_lang` 的注释，而不是抽象成配置项：这是一个**编译期固定的策略选择**，用户无法调阈值。

### 第十一步：script_langs 的候选规模决定快路径成本

快路径的投票成本并不固定，它取决于 `script_langs(script)` 返回的候选语言数。从源码看，`Script::Latin` 映射了三十多种语言（Afr、Aka、Aze、Cat、Ces、Cym、Dan、Deu、Eng、Epo、Est、Fin、Fra、Hrv、Hun、Ind、Ita、Jav、Lat、Lav、Lit、Nld、Nob、Pol、Por、Ron、Slk、Slv、Sna、Spa、Swe、Tgl、Tuk、Tur、Uzb、Vie、Zul），`Script::Cyrillic` 映射八种（Aze、Bel、Bul、Mkd、Rus、Srp、Tuk、Ukr），而 `Script::Mandarin` 只映射 `Lang::Cmn` 一种，`Script::Katakana | Script::Hiragana` 只映射 `Lang::Jpn` 一种。这意味着同样是快路径，一段拉丁文字要在三十多张停用词表里逐一数命中，一段中文只数一张表——中文快路径反而比拉丁快路径轻得多。注释里「there may be a lot of script_langs to iterate over」说的正是拉丁文字这种候选爆炸的情况，也是它强调必须把整个列表走完、只能用 `collect` 优化而不能提前 break 的原因。

### 第十二步：nfkd 归一化在检测里的两处应用

语言检测链路上有两次 `nfkd()`，都发生在停用词相关处。第一处在 `make`：`lang_stopwords` 取静态表时，把 `STOPWORDS_<LANG>` 里的每个词做 `nfkd().to_string()` 收进 HashSet——构造期归一化。第二处在 `guess_lang` 的内层循环：对文本切出的每个词做 `word.nfkd().to_string()` 再查表——查询期归一化。两次用同一种形式，带重音的词形才能与表对齐。值得注意的是 `guess_lang` 用的是 `split_whitespace()` 这种简单切分，注释明说「不考虑大小写和标点，以避免内存分配与其他重操作」，并把它定性为「best-effort last-resort check」。也就是说，即便带重音的词做了 nfkd，首字母大写的词（`The`）仍不会命中表——这是投票器为性能主动放弃的精度，与慢路径「贵但准」形成对比。

### 第十三步：Instant 计时与可观测性

两条路径都用 `Instant::now()` 开头，但计时用途不同。慢路径的变量叫 `ngram_start`，命中时 `ngram_start.elapsed()` 得到 `ngram_took`，日志里把它拆成秒与毫秒两字段打印，与语言、文字系统、置信度一起输出——这是「n-gram 慢 10 倍」这条经验能从运行日志里被直接观测到的原因。快路径的变量叫 `stopwords_start`，命中时同样拆秒与毫秒。这些计时只在 `tracing::info!` 里出现，不在热路径上做任何聚合统计，开销接近零。对一个纯 Rust 的轻量搜索后端来说，把性能差异写进日志而不是指标系统，是符合其「无外部依赖」定位的取舍——运维想验证注释里的 10 倍说法，打开 info 日志跑一段文本就能看到两组耗时。

### 第十四步：两个门控的顺序为何不能颠倒

`detect_lang` 里有两个基于 20 与 200 的判断，顺序是「先判 `<20` 放弃、再判 `>200` 截断」。这个顺序不能换。若先截断再判短，一段 199 字节的文本不受影响，但逻辑上会把「原始长度」与「检测长度」混为一谈；更重要的是，`<20` 的短路让绝大多数查询根本走不到 `floor_char_boundary`——省掉一次字符边界扫描。反过来说，200 字节上限只在文本确实很长时才触发，用 `floor_char_boundary` 向下取整保证不切断多字节字符。两道门一道管「要不要做」，一道管「做多少」，各司其职。源码把 `safe_text` 单独命名而不是复用 `text`，也强化了这层区分：检测输入与索引原文是两份概念上独立的数据，前者是后者的有界、字符安全的前缀。

### 第十五步：从 Lang 到词干算法的传递

`preprocess` 把探测出的 `lang` 同时送向两个下游，除了前面讲的停用词，还有词干化。在 `#[cfg(feature = "stemming")]` 分支里，`stemming_algorithm` 是一个 `OnceCell<Option<Stemmer>>`，首次求值时按 `lang` 调 `snowball_algorithm(lang)`：有对应算法的语言（英、法、德等）返回 `Some` 并 `map(Stemmer::new)`，没有的（如中文）返回 `None`。这个 `Option` 被缓存，整个文本只挑一次算法。于是语言检测的结论不仅决定「过滤哪些词」，还决定「留下来的词怎么归约」——探测错语言会让词干算法也跟着错。这也解释了为什么 `preprocess` 在未显式传语言、且没要求过滤停用词时，只要 `stemming_enabled` 为真仍会触发检测：词干化同样需要语言作为前置输入，检测不是停用词过滤的专属步骤。

### 第十六步：一次检测结论被三处消费

把 `detect_lang` 的产出放到整条预处理链里看，一个 `Option<Lang>` 会在 `preprocess` 里被三个下游同时消费，这也是为什么它值得用快慢两条路径去认真算。第一处是 `is_stopword(normalized, lang, &config)`，语言决定查哪张静态停用词表；第二处是 `snowball_algorithm(lang)`，语言决定是否以及用哪套词干算法（上一小节已述）；第三处则藏在 `Lexer::lex(text, lang)` 里——切词器按语言分派，中文走 jieba、日文走 Lindera，其余走 Unicode 词边界。三处消费共享同一个 `lang`，意味着一次检测的正确性会被放大到「过滤 + 归约 + 切分」三个维度：语言判错，停用词表选错、词干算法选错、切词方式也跟着错。这正是 Sonic 愿意为短文本付出 n-gram 十倍成本的原因——检测的产出不是一个可有可无的提示，而是三下游共同依赖的前置输入。反过来看，用户显式传语言码（`QueryGenericLang::Enabled`）之所以能绕过整条检测链，也是因为它一次性喂饱了这三处消费，省掉探测成本的同时锁定了全部三个维度。

<figure class="wiki-viz" data-viz="sonic-lang-ngram-score" data-kind="step-machine" data-title="慢路径的每一步：从 detect 命中到置信度改判，可见 n-gram 与停用词回退的先后"></figure>

## 一次操作里数据怎么变

拿两段文本各走一遍完整决策，看长度这个变量怎么改变路径与结果。

| 输入 | 字节长度 | 门控 | 路径 | 主判定 | 回退 |
|---|---|---|---|---|---|
| `le chat` | 7 | `<20` | 不检测 | 直接返回 `None` | 无 |
| `le la de chat` | 13 | `<20` | 不检测 | 直接返回 `None` | 无 |
| `le la de la maison` | 19 | `<20` | 不检测 | 直接返回 `None` | 无 |
| `le la de la maison est belle` | 28 | `[20,60)` | 慢路径 | `whatlang::detect` → `Lang::Fra` | `is_reliable()` 假时 `guess_lang` 改判 |
| 一段 80 字节的法文 | 80 | `>=60` | 快路径 | `detect_script` → Latin → `guess_lang` → `Lang::Fra` | 数不出停用词则 `whatlang::detect_lang` |
| 一段 350 字节的法文 | 350 | `>200` | 先截断 | 取前 200 字节（UTF-8 安全边界）再走快路径 | 同上 |

值得注意的是第一、二、三行的共同点：**短于 20 字节直接放弃**。这不是 bug 而是有意设计——这么短的文本即使检测出来也不可靠，不如按无语言处理，让 `is_stopword` 走 `locale = None` 分支直接返回 false，即一个词都不当停用词过滤。用户若真要对短文本过滤停用词，必须显式通过 `QueryGenericLang::from_value("fra")` 传语言码，绕过检测。

第四行走慢路径：`whatlang::detect` 若返回 `Lang::Fra` 且 `is_reliable()` 为真，直接用；若为假，`guess_lang(safe_text, info.script())` 在 Latin 候选里数停用词，`le`、`la`、`de` 命中法语表，`Lang::Fra` 被改判确认。第五行走快路径：`detect_script` 识别为 Latin，`guess_lang` 在三十多种候选语言里逐一数停用词，法语因为命中多而胜出。第六行体现截断：350 字节只取前 200 字节参与检测，原文仍完整参与分词与索引——检测用的文本和索引用的文本是两份。

### 边界：空串、刚好等于阈值与 Unicode 组合字符

空串与不足 20 字节走同一条门控，返回 `None`。恰好 20 字节会**通过**门控（判定是 `< 20`），随后因 `< 60` 走慢路径；恰好 60 字节走快路径（判定是 `< 60`）；恰好 200 字节不触发截断（判定是 `> 200`）。这三处「恰好等于」的归属完全由比较符决定，读代码时不能凭「大约」猜。对含组合字符的文本，`floor_char_boundary` 保证截断点落在字符边界，但 `nfkd()` 会把 `é` 拆成 `e` + 组合重音，这发生在 `make` 构造停用词表和 `guess_lang` 查表时——两处都做 `nfkd()`，所以带重音的停用词能与表对齐。这正是 `STOPWORDS_*` 表在构造时就把词项归一化的原因：查表侧做同样的归一化，比较才有意义。

## 关键取舍

**准确性优先的短文本 vs 性能优先的长文本。** `detect_lang` 用 60 字节分水岭把 trigram 统计限制在短文本上，换来长文本上的低成本；代价是「长」完全由字节数定义，多字节文本的实际词数远少于同字节数的英文，可能出现「字节够长但停用词仍不够」的误判——快路径此时靠 `guess_lang` 返回 `None` 回退到 n-gram 兜底。

**两路互备 vs 单一算法。** 两条路都带 fallback，任一主方法失败都能切到另一方法，鲁棒性好；代价是逻辑分叉多，且两条路的改判方向相反（慢路径 n-gram→停用词，快路径停用词→n-gram），维护时容易记混。

**字节长度而非字符长度。** 用 `text.len()` 判定快、省一次字符计数，但常量名 `..._CHARS` 与实际语义不符，对中文文本阈值实际缩水约三倍——这是性能取向留下的语义债务。

**静态表 + `LazyLock` vs 动态加载。** 70 多张语言表编译进二进制、首次访问才构造，查询零 I/O；代价是二进制体积随语言数增长，且新增语言要重新编译——与「轻量索引」的总体定位一致，把运行时依赖砍到最低。

## 边界与常见误解

- **以为 `..._CHARS` 常量按字符计数。** 源码比较的是 `text.len()`（字节），中文一个字占三字节，200「字符」实际只约 66 个汉字。
- **以为短文本也会尽力检测。** 不足 20 字节直接返回 `None`，一个词都不按停用词过滤；想过滤必须显式传 `QueryGenericLang`。
- **以为快路径不做重活。** 它先 `detect_script` 再在候选语言里逐一数停用词；拉丁文字候选三十多种，循环量并不小，只是每项都是哈希查找。
- **以为慢路径是「n-gram 一锤定音」。** `info.is_reliable()` 为假时会被 `guess_lang` 改判，而且这个回退注释自称「对短文本不太可靠」。
- **以为两条路互斥。** 任一路主方法失败都会调另一路：慢路径回退停用词，快路径回退 `whatlang::detect_lang`。
- **以为截断会破坏原文。** 截断只作用于 `safe_text`（检测输入），原文在 `PreprocessorOutput` 的 `text_original` 字段中完整保留供 span 切片。
- **以为停在 200 字节处直接切片。** 实际用 `floor_char_boundary` 向下取整到合法字符边界，避免切在多字节字符中间。
- **以为 `guess_lang` 平票时会选更「合理」的语言。** 判定是严格 `>`，平票由 `script_langs` 的静态数组顺序决定，先出现者胜出。
- **以为 `StopwordsConfig` 影响语言检测。** 它只影响 `is_stopword` 的 allow/deny 优先判定；`guess_lang` 只查静态语言表，不读用户配置。
- **以为 `whatlang::detect_lang` 就是 Sonic 的 `detect_lang`。** 前者是第三方 crate 的函数（快路径回调用），后者是 Sonic 自己的分派入口，同名但不同模块。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/lexer/token.rs` | `lang_detection` / `detect_lang` | 三个阈值常量与快慢路径分派 |
| `core/src/lexer/token.rs` | `detect_lang_slow` / `detect_lang_fast` | n-gram 主判定、脚本判定与双向回退 |
| `core/src/lexer/token.rs` | `preprocess` | 决定何时触发检测，把 `lang` 交给停用词与词干化 |
| `core/src/lexer/stopwords.rs` | `guess_lang` / `script_langs` / `lang_stopwords` | 候选语言枚举与停用词计数投票 |
| `core/src/config.rs` | `StopwordsConfig` | allow / deny 用户词表 |
| `core/src/executor/types.rs` | `QueryGenericLang` / `from_value` | 显式语言码的解析入口 |

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：本页符号出处，主文件为 `core/src/lexer/token.rs` 的 `lang_detection` 模块与 `core/src/lexer/stopwords.rs`。
- [whatlang crate 文档](https://docs.rs/whatlang/0.18.0/whatlang/)：`detect`、`detect_script`、`detect_lang` 与 `is_reliable` 的语义来源。
- [Unicode 规范化形式 UAX #15](https://www.unicode.org/reports/tr15/)：`nfkd()` 归一化与组合字符拆分的规范依据。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文模态沿用的是闭式 BM25 打分，语言处理并不在内核里做前置探测——词 How 切分由上层写入方负责；Sonic 则把语言检测内建进 `preprocess`，让「按语言选停用词表」成为写路径的一部分。对 agent 工程有三条启示：其一，**性能策略要基于可测的经验数字并写进注释**，`detect_lang` 把「n-gram 慢 10 倍」直接写成理由，比抽象成配置项更可维护；其二，**回退方向相反的两条路径要在代码里结构上对称**，否则维护者会记混哪路以谁为主；其三，**阈值常量名必须与真实度量单位一致**，`..._CHARS` 却按 `len()` 计字节，这种语义债务在多字节文本场景下会悄悄改变行为。
