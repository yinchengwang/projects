---
project: sonic
feature: lexer-script-stopword-language-guess
title: "分词的语种判定：按文字系统选字符范围、按停用词命中数猜语言，异常一律落到拉丁或不分词"
page_type: feature
schema_version: 2
refs:
  - path: core/src/lexer/ranges.rs
    symbols: [LexerRange, LexerRegexRange, RANGE_LATIN, RANGE_CYRILLIC, RANGE_ARABIC, RANGE_MANDARIN, RANGE_HANGUL, RANGE_HIRAGANA, RANGE_KATAKANA, RANGE_GREEK, LexerRegexRange, from, write_to]
  - path: core/src/lexer/stemming.rs
    symbols: [snowball_algorithm]
  - path: core/src/lexer/stopwords.rs
    symbols: [make, is_stopword, LexerStopWord, lang_stopwords, script_langs, guess_lang, script_langs, STOPWORDS_ENG, STOPWORDS_CMN]
---

# 分词的语种判定：按文字系统选字符范围、按停用词命中数猜语言，异常一律落到拉丁或不分词

## 先讲个场景

Sonic 没有 schema，也就没有「这个字段是什么语言」的声明。它只能在运行时从文本本身推断：先判**文字系统**（拉丁、西里尔、汉字、谚文……），再在系统内部用**停用词命中数**猜具体语言，最后按猜到的语言决定要不要做词干还原。\n\n三件事串在一条链上，前一步的产物是后一步的输入：文系决定候选语种列表，候选语种决定停用词表，猜到的语言决定词干算法。任何一步失败都不抛出，只是退到更保守的处理。这条「失败即退」的约定贯穿全文，也是理解后面每一处 `Option` 与 `None` 分支的前提：它们不是错误通道，而是正常的降级路径。

这条链路有三处「猜不准就退」的设计：探测不到文字系统就当拉丁；猜不到具体语言就不做词干；停用词按语种分成一张张表，按需惰性构建。

## 一句话职责

`LexerRange::from(text)` 用 `whatlang::detect_script` 判文字系统，再映射到一组 `(char, char)` 区间常量；`LexerRegexRange` 把这组区间格式化成十六进制正则区间。`snowball_algorithm(locale)` 把 `whatlang::Lang` 映射到 `snowball::Algorithm`，不支持的语种返回 `None`。`is_stopword(word, locale, config)` 先看配置的 deny/allow，再落到语种表；`LexerStopWord::guess_lang(text, script)` 用「该文系的候选语种里，哪个语种的停用词命中最多」来定语言。

## 机制是什么

### 字符范围是「文系到区间」的静态映射

`LexerRange::from` 只有一句话：`detect_script(text).map(|script| match script { ... })`。匹配臂覆盖 `whatlang::Script` 的全部枚举值——拉丁、西里尔、阿拉伯、亚美尼亚、天城文、平假名、片假名、埃塞俄比亚、希伯来、孟加拉、格鲁吉亚、汉字、谚文、希腊、卡纳达、泰米尔、泰、古吉拉特、古木基、泰卢固、马拉雅拉姆、奥里亚、缅甸、僧伽罗、高棉。

每个臂返回一个 `&'static [(char, char)]`。多数是一个区间，少数两到四个：

| 文系 | 区间数 | 为什么不止一个 |
|---|---|---|
| 拉丁 | 1 | `U+0000`–`U+024F`，含基本拉丁与扩展 |
| 阿拉伯 | 2 | 主区 + 补充区 `U+0750` |
| 片假名 | 2 | 主区 + 语音扩展 `U+31F0` |
| 汉字 | 4 | 基本区 + 扩展 A + 扩展 B + 扩展 C 段 |
| 谚文 | 2 | 字母区 + 兼容字母区 |

汉字的四个区间是理解这份表的关键：`U+4E00–U+9FFF` 只覆盖基本区，生僻字在 `U+3400`（扩展 A）与 `U+20000` 之后（扩展 B/C）。若只登记一个区间，用生僻汉字写的文本会被判成「无法识别文系」而落到拉丁默认值。

`detect_script` 返回 `Option`：探测不出来时 `map` 不执行，`from` 返回 `None`。这条 `None` 由调用方决定怎么处理——默认值是拉丁。

<figure class="wiki-viz" data-viz="sonic-f19-lexer-script-ranges" data-kind="matrix-grid" data-title="文系到字符区间的映射：单区间与多区间的差别"></figure>

### 停用词是「每语种一张惰性表」

`stopwords.rs` 里为六十余个语种各声明一个 `static STOPWORDS_XXX: LazyLock<HashSet<String>>`，内容由 `make(words)` 构造：把该语种的 `&[&str]` 逐个做 `nfkd()` 再 `to_string()` 收进 `HashSet`。

三个后果：其一，表在首次使用时才构建，进程启动不为六十张表付代价；其二，**表里的词与查表的词都经过 NFKD 归一**，因此全角、兼容字符与基本字符会被折到同一个键；其三，`HashSet<String>` 持有拥有所有权的字符串，表一旦建成就常驻。

`is_stopword` 的判定顺序是：先对入参做 `nfkd()`；再查 `config.deny`——**命中即返回真**，连 locale 都不看；然后若 `locale` 为 `None` 就返回假；再查 `config.allow`——命中返回假；最后才落进 `lang_stopwords(locale)`。

这个顺序给出明确的优先级：**配置的 deny 高于一切，配置的 allow 高于语种表，语种表高于「无语言信息就放行」**。注意 `deny` 在 `locale == None` 之前检查，因此即使没有语言信息，用户手工加进 deny 的词仍会被当作停用词。\n\n四处判断全部落在同一个 `nfkd()` 归一后的字符串上：入参归一一次之后，deny、allow、语种表三处查的都是同一个键。这省掉了重复归一，也意味着调用方传入的词形与实际比较的词形可能不同——全角字母与半角字母在这里被视为同一个词。

### 猜语言是「候选语种里比命中数」

`guess_lang(text, script)` 先取该文系的候选语种列表 `script_langs(script)`，再用 `text.split_whitespace().collect::<Vec<&str>>()` 切词——注释解释为什么要 collect：「候选语种可能很多，而且设计上不能提前中断，必须耗尽整个列表；在约 100 字符的文本上实测收集成 Vec 有 65% 的性能提升，因为字符串是引用、不产生堆分配」。

然后对每个候选语种：取它的停用词表，逐词用 `lang_stopwords.contains(&word.nfkd().to_string())` 数命中；命中数大于当前最优才替换 `likely_lang`。**平手不替换**——`lang_count > likely_count` 用的是严格大于，因此先遍历到的语种在平手时保留。\n\n`script_langs(script)` 的返回顺序因此是可见的语义：同一个文系下，若两种语言命中同样多的停用词，排在前面那一种拿到 `likely_lang`。这段代码没有对候选做任何排序或加权，顺序由该函数内部的表决定。\n\n`guess_lang` 还有一条容易被忽略的性质：它只数「整词命中」，不做子串匹配。因此像 `aux` 这样单独出现的法语停用词能被数到（测试里专门断言了这条），而它作为更长单词的一部分出现则不会被计入。

注释还说明了为什么这一步故意粗糙：「这是 best-effort 的最后手段，不做大小写折叠与标点剥离，以免分配内存与其他重操作」。

<figure class="wiki-viz" data-viz="sonic-f19-lexer-guess-lang" data-kind="flow-chart" data-title="从文本到语言：文系探测、候选语种、逐语种计数与严格大者胜"></figure>

## 数据结构长什么样

### 三个类型与一张表

| 对象 | 形态 | 说明 |
|---|---|---|
| `LexerRange` | 零字段占位结构 + 关联函数 | 只提供 `from(text) -> Option<&'static [(char,char)]>` |
| `LexerRegexRange` | 单字段 `&'static [(char, char)]` | 派生 `PartialEq, Debug`，可格式化成正则区间 |
| `snowball::Algorithm` | 第三方枚举 | 由 `snowball_algorithm(locale)` 从 `Lang` 映射 |

`LexerRegexRange` 的 `Default` 实现直接给 `RANGE_LATIN`——这就是「探测失败当拉丁」那条兜底的落点。它没有任何运行时状态，只是把静态区间包一层。

`write_to` 的输出形状是 `[\x{起始}-\x{结束}...]`：左方括号、每个区间写一对 `\x{XXXX}-\x{XXXX}`（十六进制大写）、右方括号。多个区间连写在同一对方括号内，所以汉字那四条区间会变成四个并列的字符区间。\n\n`LexerRegexRange` 的 `Debug` 与 `PartialEq` 派生让它能被测试直接比较：测试里 `LexerRegexRange::from("fox")` 与 `LexerRegexRange(RANGE_LATIN)` 相等——这条断言的实质是「探测结果落在拉丁那一组」。\n\n三个类型里只有 `LexerRegexRange` 真的持有数据，而它持有的仍是静态引用；`LexerRange` 则完全是个空壳，只提供关联函数。这种拆分让「查表」与「把表格式化成正则」分开：前者返回 `Option<&'static [(char,char)]>`，后者包一层以便携带 `Default` 与格式化能力。

### 语种映射分「支持」与「不支持」两大臂

停用词表规模随语种差异很大：英语与中文表都在千行上下，而小的语种只有几十条。这不是实现差异，而是各语种常用虚词数量的真实差异——表越大，`guess_lang` 在该语种上的判定越容易命中。\n\n`snowball_algorithm` 的 `match` 把 `Lang` 分成两半：二十八种语种映射到具体算法（阿拉伯、加泰罗尼亚、丹麦、德语、希腊、英语、世界语、爱沙尼亚、芬兰、法语、印地、匈牙利、亚美尼亚、印尼、意语、立陶宛、尼泊尔、荷兰、挪威、葡语、罗马尼亚、俄语、西语、塞尔维亚、瑞典、泰米尔、土耳其、意第绪），其余近四十种**全部**落在 `None` 臂。

那个 `None` 臂的枚举值是一个超长的竖线列表——中文、日文、韩文、泰文、越南文、波兰文、土耳其文之外的多数语言都在里面。这不是遗漏，而是「这些语言没有 snowball 算法或不需要还原」。

文件开头还有一个只在 debug 构建编译的 `match`：对 `Algorithm::English` 做一次穷举匹配，把全部变体列出来。注释写明用途是「这样就能注意到 `snowball` 新增了算法」——一个编译期的提醒装置，不产生运行时代码。

## 怎么实现的

### 正则区间只用大写十六进制

`write_to` 用 `write!(formatter, "\\x{{{:X}}}-\\x{{{:X}}}", range.0 as u32, range.1 as u32)`：把 `char` 强转成 `u32` 码位，再用 `{:X}` 输出大写十六进制。这里没有转义字符本身的处理，因为输出是给正则引擎用的区间表达，而不是给人读的字面量。

由于区间端点是 `char`，码位上限受 Unicode 标量值约束；汉字扩展 B 段起点 `U+20000` 已经超出基本平面，但仍是合法 `char`，因此 `\x{20000}` 这样的五位十六进制能被正确写出。

### 配置的 deny/allow 与语种表是三层叠加

`is_stopword` 的四个判断形成一条瀑布：deny 命中直接真、locale 缺失直接假、allow 命中直接假、否则查语种表。这条顺序本身就是一个设计决定——它把「用户显式配置」排在「语言推断」之上，又把「显式加入停用词」排在「没有语言信息」之上。

`StopwordsConfig` 从 `crate::config` 引入，说明 deny/allow 是配置项而非运行时状态：一旦配置确定，这条瀑布在每次判定时都按同一顺序走。\n\n`LexerStopWord` 本身是零字段的占位结构，`is_stopword` 是自由函数而非方法：配置与语言都从参数进来，不挂在任何实例上。这使得停用词判定不持有状态，也就不需要为每个请求构造对象。

<figure class="wiki-viz" data-viz="sonic-f19-lexer-stopword-waterfall" data-kind="state-diff" data-title="四层瀑布：deny 命中、locale 缺失、allow 命中、查语种表"></figure>

## 一次操作里数据怎么变

设文本是 `"The quick brown fox"`。`detect_script` 判为拉丁，`LexerRange::from` 返回 `RANGE_LATIN`（单区间 `U+0000–U+024F`）。`LexerRegexRange::from` 包一层，`write_to` 输出 `[\x{0}-\x{24F}]`。

`guess_lang` 拿到 `Script::Latin`，取拉丁文系候选语种列表（英、法、德、西、意、葡、荷、丹麦、瑞典、挪威、芬兰、匈牙利、加泰、世界语、爱沙尼亚、立陶宛、罗马尼亚、土耳其、印尼……）。切词得到四个词。逐语种数命中：英语表里 `the` 命中一次、其余候选多为零，于是 `likely_lang = Some(Lang::Eng)`、`likely_count = 1`。后面若有语种也命中一次，因严格大于不成立而不会替换。

`snowball_algorithm(Lang::Eng)` 返回 `Algorithm::English`，文本进入英语词干还原。

再看中文：文本若全在基本区，`detect_script` 判汉字，`LexerRange::from` 返回四条区间，正则写成四段并列。`guess_lang` 的候选里只有 `Lang::Cmn` 一个（汉字文系只对应中文），中文停用词表命中若干虚词就定为中文；但 `snowball_algorithm(Lang::Cmn)` 落在 `None` 臂——中文没有词干还原，这一步直接跳过。

再补一个中文猜语言的细节：`guess_lang` 对汉字文系只有一个候选（中文），因此命中数只要大于 0 就会定为中文；若中文表里一个虚词都没命中（例如纯专有名词组成的短句），`likely_lang` 保持 `None`——于是 `snowball_algorithm(None)` 这条路径根本不会被调用，因为调用方只有在拿到 `Some(lang)` 时才去映射算法。\n\n设文本是 `"aux"` 单个词。拉丁文系候选遍历中，法语表命中一次 → `likely_lang = Fra`、`likely_count = 1`；后续若德语表、英语表都命中 0，不替换。这条正是测试里断言的那一例，说明「一个词也能猜出语言」依赖的是该词恰好在候选语种的停用词表里。\n\n最后看一种失败的输入：纯符号串。`detect_script` 探测不出，`LexerRange::from` 返回 `None`；若调用方用的是 `LexerRegexRange::default()` 就会得到拉丁区间，而 `is_stopword` 里 `locale` 为 `None` 时直接返回假——两条「不知道就当拉丁/不当停用词」的兜底合在一起，让无法识别的文本仍能被分词，只是不做语种相关处理。这两条兜底的共同点是都不报错：`detect_script` 返回 `None` 与 `guess_lang` 返回 `None` 在类型上都是正常值，调用方用「有无」决定后续是否继续，而不是用它们判断失败。

## 关键取舍

- **按文系而不是按语言选字符范围。** 文系判定比语言判定可靠得多；代价是在拉文系里无法区分英法德，字符范围只能取并集。
- **停用词表惰性构建并按需常驻。** 启动便宜；代价是首次用到某语种时要付一次构建代价，且构建后一直占内存。
- **NFKD 归一放在表侧与查询侧。** 让全角与兼容字符能匹配；代价是每次查表都要 `to_string()` 一次分配。
- **猜语言只数命中、不做归一化。** 实现简单、无额外分配；代价是长短文本的可信度不同，且注释自己承认这是 best-effort。
- **不支持的语种返回 `None` 而不是兜底算法。** 避免用错误的词干规则污染索引；代价是这些语种的召回依赖原词匹配。

## 边界与常见误解

- **`detect_script` 失败时不会「猜成别的」而是返回 `None`。** 只有调用方（例如 `LexerRegexRange::default()`）才把它变成拉丁。
- **`deny` 的优先级高于 `locale` 缺失。** 即使没有任何语言信息，配置里 deny 的词仍被判为停用词。
- **`guess_lang` 平手不替换。** 用严格大于比较，因此候选列表的顺序会影响结果；「命中最多的语种」在并列时并不唯一。
- **停用词表里存的是 NFKD 之后的字符串。** 用原始词形直接查表会漏；`is_stopword` 与 `guess_lang` 都在查询前做归一。
- **平假名与片假名是两个文系。** 日文文本可能被判为其中之一，而两者在 `snowball_algorithm` 里都没有对应算法。\n- **停用词表的构建是逐语种惰性的。** 只有真正被 `lang_stopwords` 取到过的语种才会付出构建代价；未用到的语种表始终没有实体。\n- **`config.allow` 只在 `locale` 存在时才生效。** 它排在 `locale == None` 的早退之后，因此没有语言信息时配置里的 allow 不会起作用——那条路径已经被「不是停用词」的默认答案覆盖。\n- **`RANGE_LATIN` 的下界是 `U+0000` 而不是可打印字符。** 因此控制字符也在拉丁区间内；把它当「合法拉丁字母」的判据会放过非文本字节，真正的过滤要靠分词器而不是这份区间表。\n- **猜语言与词干还原是两步，不能互相替代。** `guess_lang` 只给 `Lang`，算法映射在 `snowball_algorithm` 里独立发生；某一语种能被猜到但与算法表里缺席，是常见组合（例如中文）。

## 源码落点

- [文系到区间的静态表](/D:/opensource-repos/search/sonic/core/src/lexer/ranges.rs#L9-L60)：二十五个文系的区间常量与多区间项（阿拉伯、片假名、汉字、谚文）。
- [探测与映射](/D:/opensource-repos/search/sonic/core/src/lexer/ranges.rs#L62-L86)：`LexerRange::from` 的 `detect_script(...).map(...)` 与全枚举匹配。
- [正则格式化与默认值](/D:/opensource-repos/search/sonic/core/src/lexer/ranges.rs#L92-L124)：`write_to` 的 `\x{..}` 输出与 `Default` 回到拉丁。
- [语种到词干算法](/D:/opensource-repos/search/sonic/core/src/lexer/stemming.rs#L1-L117)：二十八种支持语种、`None` 长臂与 debug 下的穷举提醒。
- [停用词表的构造](/D:/opensource-repos/search/sonic/core/src/lexer/stopwords.rs#L10-L90)：六十余个 `LazyLock` 表与 `make` 的 NFKD 归一。
- [四层瀑布与猜语言](/D:/opensource-repos/search/sonic/core/src/lexer/stopwords.rs#L90-L175)：`is_stopword` 的判定顺序、`guess_lang` 的 collect 理由注释与严格大于替换。

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`core/src/lexer/` 下的 `ranges.rs`、`stemming.rs`、`stopwords.rs`，本页所有符号的出处。
- [Unicode 的 NFKD 归一化形式说明](https://www.unicode.org/reports/tr15/)：本页只用来确认「兼容分解会把全角与兼容字符折到基本字符」这一事实。

## 与主核 / AI 的关系

语种判定决定了「同一个词在不同语言下会不会被还原到同一个词干」，进而决定倒排表里到底有哪些键。这条链路里三处兜底都会改变结果：探测失败当拉丁、无语言信息不当停用词、不支持的语言不做还原。对需要跨语种召回的可复现流程而言，还需知道停用词命中数是「严格大者胜」，因此候选语种的排列顺序会影响并列时的判定。
