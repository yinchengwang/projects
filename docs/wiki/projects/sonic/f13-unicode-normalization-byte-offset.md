---
project: sonic
feature: unicode-normalization-byte-offset
title: Unicode 归一化与字节偏移：双文本、span 表与查询端 NFC/NFD 补齐
page_type: feature
schema_version: 2
refs:
  - path: core/src/lexer/token.rs
    symbols: [Preprocessor, preprocess, PreprocessorOutput, TokenSpan, TokensIter, Token, Normalizer, normalize, start_normalized, end_normalized, start_original, end_original, floor_char_boundary]
  - path: core/src/config.rs
    symbols: [NormalizationConfig, UnicodeNormalization, Nfc, Nfkc, diacritic_folding_enabled]
  - path: core/src/executor/search.rs
    symbols: [search, is_special, nfc, nfd, get_term_to_iids, StoreTermHash]
  - path: core/src/lexer/token.rs
    symbols: [Tokenizer, tokenize, is_combining_mark, is_char_boundary]
---

# Unicode 归一化与字节偏移：双文本、span 表与查询端 NFC/NFD 补齐

## 先讲个场景

用户索引一段带重音的法文 `café`，又用不带重音的 `cafe` 去搜；或者索引全角字符，查询时输入半角。这两件事都涉及 Unicode 归一化：同一个「字」在 UTF-8 里可能有多种字节表示（`é` 是一个码点，`e` + 组合重音是两个码点），若不归一化，词哈希就对不上，搜不到。Sonic 的处理方式是**写的时候按配置做归一化，读的时候在必要时补做几种归一化形式**——两条路必须对齐，否则索引与查询\"各说各话\"。

但归一化有个麻烦：它会改变文本的字节长度。`café` 四个字符，`cafe` 加组合重音可能占了五个码点；全角转半角长度直接变一半。如果引擎只保存归一化后的文本，词的位置就只能指向归一化文本的下标，高亮时无法回到原文。Sonic 的解法是**双文本加 span 表**：`PreprocessorOutput` 同时持有原文与归一化文本，每个 token 用四个区间记录它在两份文本里的位置——原文用字节偏移，归一化文本用归一化后的偏移。词哈希只算归一化形式，位置永远锚在原文上。这一页就讲清楚这三种归一化模式、双文本怎么存、span 怎么切、以及查询端为什么要补做 NFC/NFD。

## 一句话职责

`Normalizer` 的 `normalize` 按 `UnicodeNormalization`（`Nfc` / `Nfkc`，或未配置）+ `diacritic_folding_enabled` 把 token 归一化进第二份文本并返回归一化区间；`TokenSpan` 同时记原文与归一化文本的两对字节区间，`TokensIter` 据此零拷贝切出 `Token`；查询端 `search` 在引擎未归一化时对每个词补查 `nfc()` 与 `nfd()` 两种形式并合并 IID。

## 机制是什么

### 三种配置的真实语义

先澄清一个容易误解的点：`UnicodeNormalization` 枚举只有两个变体——`Nfc` 与 `Nfkc`（对应 Unicode 标准化形式 C 与 KC），「不归一化」用 `Option` 的 `None` 表示，不是第三个变体。配置里 `unicode_normalization = "none"` 经 serde 的 `none_string_as_none` 转成 `None`。所以本节说的「三种模式」是 `None` / `Nfc` / `Nfkc` 三种配置值，而不是枚举有三个成员。此外还有独立的 `diacritic_folding_enabled` 开关（去重音），它与归一化组合出四种实际行为——这是理解 `Normalizer` 的 `normalize` 方法里那个二元 match 的关键。

### 归一化发生在写路径的第二步

`preprocess` 的流程是：先按 `lang` 切词得到一串 `LexerToken`，对每个 token 调 `normalizer.normalize(&token, &mut text_normalized)`，拿到 `(start_normalized, end_normalized)` 后切出归一化词 `&text_normalized[start..end]`，再做停用词判定、词干化。归一化是六步流水线里紧接切词之后的一步——先有词再归一化，而不是先归一化整段文本再切。这个顺序让特殊 token（邮箱、URL、电话号码）能按各自规则处理，不被重音规则改写。

### 双文本：原文与归一化文本并存

`PreprocessorOutput` 有三个字段：`text_original: &str`（借原文，不拥有）、`text_normalized: String`（新建）、`spans: Vec<TokenSpan>`。归一化文本用 `String::with_capacity(text.len() + 1)` 预分配——注释说经 NFKC 后通常不会超过原文长度（不存空格与停用词），`+1` 是因为词间插入空格便于打印，最后 `pop()` 掉尾部空格。原文与归一化文本分工明确：**原文用于定位（span 的字节区间指向它），归一化文本用于匹配（词哈希与查找基于它）**。这就是「双文本设计」的全部含义。

### 四个区间：两份文本各一对

`TokenSpan` 有 `start_original` / `end_original` / `start_normalized` / `end_normalized` 四个 `usize`，外加 `kind`、`index`、`hash`。原文区间是 `token.start` 到 `token.start + token.raw.len()`（半开区间，字节单位）；归一化区间是 `normalize` 返回的 `start_normalized`（调用前 `text_normalized.len()`）到调用后的 `text_normalized.len()`（半开区间）。两对区间分别服务两个用途：原文区间给高亮与定位，归一化区间给词哈希与词干替换。注意 `Token::range()` 返回的是 `start..=end` 闭区间，这与 span 里存的半开区间不是一回事。

### 查询端的补齐：为什么搜索要补做 NFC/NFD

若索引时 `unicode_normalization` 是 `None`，写入的词保留原始字节形式，此时用户查询 `café` 可能用组合形式、也可能用预组合形式。查询端 `search` 有一段补偿逻辑：对每个非特殊 token，若 `unicode_normalization.is_none()`，就额外查 `StoreTermHash::from(term.nfc().to_string())` 与 `term.nfd().to_string()` 对应的 posting，把命中的 IID 追加进候选。这相当于读时把三种形式都试一遍，弥补写时未归一化的空缺。**特殊 token 被这段逻辑跳过**——邮箱、URL 这类词不该被重音规则改写。这是"关掉归一化后搜索要补做 NFC/NFD"的源码依据，也是双文本设计在查询端的延伸。

<figure class="wiki-viz" data-viz="sonic-unicode-struct-dual-text" data-kind="struct-layout" data-title="UnicodeNormalization 的 none/nfc/nfkc 三种模式与双文本 span 结构"></figure>

## 数据结构长什么样

### `UnicodeNormalization` 枚举：两值加一个 Option

`config.rs` 里 `pub enum UnicodeNormalization { Nfc, Nfkc }`，`#[serde(rename_all = "snake_case")]` 让配置写成 `"nfc"` / `"nfkc"`。`NormalizationConfig.unicode_normalization: Option<UnicodeNormalization>`，配 `"none"` 时经自定义 deserializer `none_string_as_none` 转成 `None`。这个枚举只有两个变体，Nfd 不在其中——NFD 只在去重音折叠与查询补齐里以方法调用形式出现（`char.nfd()`、`term.nfd()`），不是一个可配置的模式。把这条分清，就不会在文档里编出一个不存在的 `Nfd` 配置项。

### `Normalizer` 与四种组合

`Normalizer` 只有一个字段 `normalization_config: NormalizationConfig`。`normalize(&self, token, text_normalized) -> (usize, usize)` 的开头记 `start_normalized = text_normalized.len()`，然后按 `token.kind` 分：普通词与停用词进入归一化逻辑，电话号码只保留 ASCII 数字与 `+`，其他特殊 token 原样 `push_str(token.raw)`。普通词的归一化逻辑是二元 match：`(unicode_normalization, diacritic_folding_enabled)` 的四种组合——`(None,false)` 只 case-fold 后逐字符 push；`(Some(norm),false)` 在 case-fold 后套 `nfc()` 或 `nfkc()`；`(None,true)` 先 `nfd()` 再过滤掉 `is_combining_mark` 字符；`(Some(norm),true)` 先 nfd 去组合标记再套 `nfc()`/`nfkc()`。最后返回 `(start_normalized, text_normalized.len())`。

### `caseless` 的 default_case_fold

所有普通词归一化前都先过 `caseless::Caseless::default_case_fold(token.raw.chars())`——这是大小写折叠，比简单的 lowercase 更彻底（比如德语 ß 折叠成 ss）。case-fold 的结果是一个字符迭代器，后面四种组合都基于它。注意顺序：**先 case-fold，再 Unicode 归一化**；在 `(Some,true)` 组合里注释特别说明「先做 nfd 去重音，因为这样得到的标准形式可能不是用户想要的」——去重音会改变文本的标准形式，所以放在归一化之前做。

### `TokenSpan` 的字节区间

四个区间字段都是 `usize` 字节下标。`start_original` 是切词器给出的 `token.start`，对中文来自 jieba 的字节偏移（见 f12 的偏移陷阱）；`end_original = token.start + token.raw.len()`。归一化区间来自 `normalize` 的返回值，`span.start_normalized` 与 `span.end_normalized` 是 `pub` 的（词干化 `Stemmer` 的 `stem` 会改写 `end_normalized`），原文区间是私有的。`index` 字段记录 token 在分词结果里的序号，**即使停用词被跳过也保留这个序号**（注释：index takes stopwords into account, even if skipped），这让位置语义与原文字序一致。`hash: Rc<OnceCell<StoreTermHash>>` 是共享的惰性哈希缓存。

### `TokensIter` 的零拷贝切片

`TokensIter` 的 `next` 用 span 的四个区间切两份文本：`original = &text_original[start_original..end_original]`，`normalized = &text_normalized[start_normalized..end_normalized]`，两者都是 `&str` 借用，零分配。这里有两个不变量必须成立：原文区间必须落在字符边界上（否则切片 panic），归一化区间必须在 `text_normalized.len()` 之内（否则越界）。jieba 中文偏移测试 `test_preprocessor_cmn_tokens_have_valid_ranges` 逐个断言 `text.is_char_boundary(token.start)` 与 `&text[start..end] == token.as_original()`——这组断言把偏移契约钉死在测试里。

### 为什么双文本必须分开持有

把原文与归一化文本合二为一看似省内存，实际上做不到：归一化会改变字节长度。`é`（预组合，2 字节）经 NFD 变成 `e` + 组合重音（3 字节），NFKC 又把全角字符压成半角（长度减半）。若只存归一化结果，token 的下标就只能指向归一化文本的字节位置，高亮时拿这个位置去切原文就会错位甚至越界。双文本让两份下标各指各的缓冲区：归一化下标切归一化文本做哈希，原文下标切原文做高亮。`PreprocessorOutput` 用 `text_original: &'s str` 借原文（零拷贝、`'s` 生命周期绑定调用方），`text_normalized: String` 拥有归一化副本——一个借、一个拥有，职责分明。这也是为什么 `TokensIter` 同时持有两段 `&str`：`next` 每次能同时切出 token 的两个视图，调用方拿到 `Token` 后既能 `as_normalized()` 做查询，也能 `as_original()` 做展示。

<figure class="wiki-viz" data-viz="sonic-unicode-byte-trace" data-kind="trace-path" data-title="一个中文词元从字节偏移到 Token 位置的轨迹"></figure>

## 怎么实现的

### 第一步：配置装载决定归一化模式

`NormalizationConfig` 从配置文件的 `[normalization]` 段反序列化而来：`unicode_normalization = "none"` → `None`，`"nfc"` → `Some(Nfc)`，`"nfkc"` → `Some(Nfkc)`。`diacritic_folding_enabled` 是独立布尔。默认值（测试用 `defaults_toml`）是 `unicode_normalization = "none"`、`diacritic_folding_enabled = true`，意味着默认不套 NFC/NFKC，但会去重音。用户改配置只影响后续预处理，不会改写已落盘的索引——所以「索引时用什么归一化、查询时就用什么」是一条必须靠运维纪律保证的契约，引擎自己不记录写时的配置。

### 第二步：切词器给出原文字节偏移

`Lexer` 的 `lex` 用 `Tokenizer` 切词，产出 `(byte_offset, &str)` 对。中文走 jieba（偏移语义由测试固定为字节），日文走 Lindera，其余走 `unicode_word_indices()`——这个函数返回的也是字节下标。切词器不碰文本内容，只给出「从哪里到哪里是一个词」。`token.start` 与 `token.raw.len()` 合起来确定原文区间；此时还没有归一化文本，span 的归一化区间尚未产生。

### 第三步：normalize 把词写进归一化文本

对每个 `LexerToken`，`normalize` 先记下 `start_normalized`（当前归一化文本长度），再按 kind 处理。普通词走 case-fold + 四种归一化组合，逐字符 push 到 `text_normalized`；电话号码只 push ASCII 数字与 `+`；其他特殊 token 原样 push。处理完返回 `(start_normalized, text_normalized.len())`，这就是该词在归一化文本里的半开区间。词间还会额外 push 一个空格便于打印，这个空格不计入任何 span 的归一化区间——它只是让 `normalized_text()` 可读，不参与哈希。

### 第四步：停用词判定与 span 构造

拿到归一化词后，`preprocess` 调 `is_stopword(normalized, lang, config)`。若判定为停用词且 `filter_stopwords` 为真，执行 `text_normalized.truncate(start_normalized)` 把刚写进去的词回退掉，然后 `continue 'tokenization`——这个词的归一化内容被撤销，span 也不生成。若为假但词是停用词，只把 `token.kind` 改成 `TokenKind::Stopword` 保留。放行时构造 `TokenSpan`，填入原文区间、归一化区间、kind、index 与空的 `Rc<OnceCell>` 哈希槽。

### 第五步：词干化改写归一化区间

若编译期开了 `stemming` 且配置开启，`Stemmer` 的 `stem` 对归一化词做 snowball 归约。若返回 `Cow::Owned(new_word)`（词形变了），代码 `text_normalized.truncate(span.start_normalized)`、push 新词、更新 `span.end_normalized = text_normalized.len()`。注意这一步只改归一化侧的区间与内容，原文侧完全不动——原文位置始终锚在 `text_original` 上。这就是双文本设计的价值：词形怎么变，定位都不会漂移。

### 第六步：TokensIter 用四区间借出 Token

`PreprocessorOutput::tokens()` 返回一个 `TokensIter`，`next()` 从 span 切片里取一条，按四区间切两份文本造出 `Token`。整个过程零分配：token 是栈上的值类型，`original`/`normalized` 是借用切片，`kind`/`start`/`end`/`index` 是副本，`hash` 是 `Rc::clone`。`Token::hash()` 对归一化形式做 `StoreTermHash::from(normalized)`，`get_or_init` 把结果缓存在 `Rc<OnceCell>` 里——写 KV 键时直接用这个哈希。**哈希基于归一化文本，位置基于原文**，两条线在 token 这里汇合。

### 第七步：查询端补做 NFC/NFD

`search` 的精确匹配循环里，对每个非特殊 token 先按 `term_hash` 查 posting；接着判断 `!token.is_special() && unicode_normalization.is_none()`——若成立，额外查 `term.nfc()` 与 `term.nfd()` 两种形式的 posting 并追加 IID。这段补齐让「索引时未归一化」不会彻底失配：组合形式与预组合形式的词都能查到。但它是**查询时的额外两次哈希与两次 KV 读**，成本随词数线性增长；而且只补 NFC 与 NFD，不补 NFKC/NFKD——这是有意的范围限制（NFKC 会做兼容分解，改写字符语义，不适合查询兜底）。特殊 token 被 `!token.is_special()` 条件排除，避免邮箱、URL 被重音规则改写。

### 第八步：特殊 token 为什么不被归一化改写

`Normalizer` 的 `normalize` 对 `TokenKind::Special` 的处理分两种：电话号码只保留数字与 `+`（清理格式但保留语义），其他特殊 token（邮箱、URL、UUID 等）原样 push。特殊模式由 `SPECIAL_PATTERNS` 正则在切词阶段识别——一旦命中，这个词就不进入普通词的 case-fold 与归一化分支。查询端也呼应这个设计：`search` 的模糊匹配阶段 `if token.is_special() { continue }` 跳过特殊词的纠错；精确阶段也跳过 NFC/NFD 补齐。两边一致地保护特殊词不被改写，否则一个邮箱地址被 NFC 转换后字母组合变了，就再也匹配不上原文。

<figure class="wiki-viz" data-viz="sonic-unicode-normalization-diff" data-kind="state-diff" data-title="原文与 NFC 归一化文本的字节长度差异：区间仍指向原文"></figure>

## 一次操作里数据怎么变

以中文 `我来到北京清华大学`（默认配置 `unicode_normalization = none`、`diacritic_folding_enabled = true`）走一遍写路径，看两个文本怎么长出来。

| 步 | 动作 | text_original | text_normalized | 新增 span |
|---|---|---|---|---|
| 1 | 切词器给出 4 个词与字节偏移 0/3/9/15 | 原文不变 | 空 | 无 |
| 2 | normalize「我」：case-fold + nfd 去重音（无重音，原样） | 原文不变 | `我 ` | 原 0..3 / 归一 0..1 |
| 3 | normalize「来到」 | 原文不变 | `我 来到 ` | 原 3..9 / 归一 2..4 |
| 4 | normalize「北京」 | 原文不变 | `我 来到 北京 ` | 原 9..15 / 归一 5..7 |
| 5 | normalize「清华大学」 | 原文不变 | `我 来到 北京 清华大学 ` | 原 15..27 / 归一 8..12 |
| 6 | pop 尾部空格 | 原文不变 | `我 来到 北京 清华大学` | 不变 |

原文区间是 UTF-8 字节：`我` 占 3 字节（0..3），`来到` 占 6 字节（3..9），`北京` 6 字节（9..15），`清华大学` 12 字节（15..27）。归一化文本里中文没变，只是词间加了空格（最后被 pop）。`TokensIter` 用原区间切原文得到 `&text[0..3] = "我"`，用归一区间切归一化文本得到 `normalized`——两者内容相同但来源不同。哈希 `StoreTermHash::from(normalized)` 基于归一化形式，写进 KV 键；高亮时按原区间 `0..3` 回到原文，不会越界。

### 带重音的对照

若把文本换成 `café`（`é` 预组合为一个码点），配置改成 `unicode_normalization = "nfc"`、`diacritic_folding_enabled = false`：normalize 先 case-fold 得到 `café`，再套 `nfc()` 仍是 `café`，原文区间 0..5（`é` 占两字节），归一化区间 0..5，内容一致。若用户查询输入 `cafe` + 组合重音（5 个码点、6 字节），查询端 `nfc()` 会把它折叠回预组合形式 `café`（5 字节），哈希与索引一致，命中。若配置是 `none`，写时两个形式各自存一条词，查询端补查 `nfc()`/`nfd()` 把两种形式都覆盖——这就是三种归一化配置在读写两端的完整闭环。

### 边界：空文本、全停用词与越界守护

空文本时 `text_normalized` 是空 String，`pop()` 无副作用，`spans` 为空，`tokens()` 返回空迭代器。全停用词时每个归一化词都被 `truncate` 撤销，`text_normalized` 最终为空，但 OID→IID 的双向映射仍会写——一个只有停用词的文档也会分配 IID 并落盘两条映射。越界守护来自两处：切词器偏移必须落在字符边界（jieba 测试断言），归一化区间由 `normalize` 的 `text_normalized.len()` 前后差值算出，天然在范围内。若词干化改写 `end_normalized`，它用的是 `text_normalized.len()` 的新值，仍在范围内。

## 关键取舍

**双文本 vs 单文本重建。** 存原文与归一化文本两份，定位与匹配各用一份，零拷贝切 token、高亮不漂移；代价是归一化文本多占一份内存（`String::with_capacity(text.len()+1)`），且 span 表要维护四个区间而非两个。对「一次命令内用完就丢」的执行模型，这份内存是短暂的，代价可接受。

**写时归一化 vs 读时补齐。** 写时统一归一化让哈希与 posting 唯一，查询快；但关掉归一化时靠查询端补做 NFC/NFD 兜底，代价是每次查询多两次哈希与 KV 读。Sonic 把选择权交给配置，代价是运维必须保证索引与查询配置一致——引擎不记录写时配置。

**NFC/NFKC 可配，NFD 只做内部。** 枚举只暴露 C 与 KC，NFD 只在去重音与查询补齐里以方法形式出现；避免用户配一个会把字符拆成组合标记的归一化模式，破坏词哈希的稳定性。

**特殊词豁免归一化。** 邮箱、URL 原样保留，电话号码只清格式；换来语义保真，代价是这些词不享受重音折叠与纠错——注释与代码在切词、归一化、查询三处一致地执行这条豁免。

## 边界与常见误解

- **以为 `UnicodeNormalization` 有 `Nfd` 变体。** 枚举只有 `Nfc` 与 `Nfkc`；「不归一化」是 `Option` 的 `None`，NFD 只在去重音与查询补齐里以方法调用出现。
- **以为归一化先于切词。** 实际先切词得到 `LexerToken`，再对每个词归一化；特殊 token 因此能按各自规则处理。
- **以为 span 区间是字符下标。** 四个区间全是 UTF-8 字节下标；中文一个字占三字节，`我来到北京清华大学` 的偏移是 0/3/9/15。
- **以为 `Token::range()` 与 span 区间一致。** span 存半开区间 `[start,end)`，`range()` 返回闭区间 `start..=end`，两者端点语义不同。
- **以为归一化文本里的空格属于词。** 词间空格只为 `normalized_text()` 可读，不计入任何 span 的归一化区间，尾部空格还会被 `pop()`。
- **以为词干化会移动原文位置。** 它只改归一化侧的内容与 `end_normalized`，原文区间与 `text_original` 完全不动。
- **以为关掉归一化后搜索会漏掉变体。** 查询端对非特殊词补查 `nfc()` 与 `nfd()` 两种形式并合并 IID，覆盖常见变体。
- **以为查询补齐会处理 NFKC。** 只补 NFC/NFD；NFKC 会做兼容分解、改写字符语义，被有意排除在兜底之外。
- **以为邮箱会被重音规则改写。** 特殊 token 在 `Normalizer` 里原样 push，在查询纠错与 NFC/NFD 补齐里都被跳过。
- **以为停用词被过滤后 index 会断号。** `TokenSpan` 的 `index` 字段把停用词计入序号（`even if skipped`），保留 token 位置语义。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/config.rs` | `UnicodeNormalization` / `Nfc` / `Nfkc` | 归一化模式的两值枚举与 Option 语义 |
| `core/src/lexer/token.rs` | `Normalizer` / `normalize` | 四种归一化组合与特殊词处理 |
| `core/src/lexer/token.rs` | `PreprocessorOutput` / `TokenSpan` / `TokensIter` | 双文本、四区间与零拷贝切词 |
| `core/src/executor/search.rs` | `search` / `nfc` / `nfd` | 查询端补查两种归一化形式 |
| `core/src/lexer/token.rs` | `Tokenizer` / `is_char_boundary` | 字节偏移契约与越界测试 |

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：本页符号出处，主文件为 `core/src/lexer/token.rs` 的 `normalization` 模块与 `core/src/executor/search.rs`。
- [Unicode 标准化形式 UAX #15](https://www.unicode.org/reports/tr15/)：NFC / NFD / NFKC / NFKD 的规范定义。
- [Rust str 字节切片与 UTF-8 边界](https://doc.rust-lang.org/std/primitive.str.html#method.is_char_boundary)：字节偏移切片为何必须落在字符边界。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文模态把归一化的位置信息留在段的字典区与倒排区里，边界可校验、可回收；Sonic 的双文本加 span 表把位置信息留在内存态，落盘后只保留词到 IID 的映射，高亮完全依赖调用方回原文。对 agent 工程有三条启示：其一，**「匹配用的表示」与「定位用的表示」要分开存**——归一化改字节长度，若只存一份文本，位置必然漂移；其二，**写时归一化的选择必须在查询端有对称的兜底**，否则配置一改历史索引就失效；其三，**跨库偏移语义要用测试钉死**（jieba 的字符偏移当字节用），这类契约写在注释里会被忽略，写进断言才不会退化。
