---
project: sonic
feature: tokenizer-preprocessor
title: 分词器、特殊模式与归一化器
page_type: feature
schema_version: 1
refs:
  - path: core/src/lexer/token.rs
    symbols: [Preprocessor, preprocess, PreprocessorOutput, TokenSpan, TokensIter, Token, TokenKind, SpecialTokenKind, Lexer, LexerTokens, LexerToken, Tokenizer, Normalizer, UniqueBy, SPECIAL_PATTERNS]
  - path: core/src/config.rs
    symbols: [TokenizationConfig, NormalizationConfig, UnicodeNormalization]
  - path: core/src/lexer/stemming.rs
    symbols: [snowball_algorithm]
---
## 一句话职责

`Preprocessor` 把一段原始文本变成「原文 + 一份归一化文本 + 一张 span 表」，`Token` 只是从这三者切出来的零拷贝视图；切词（`Lexer`）、归一（`Normalizer`）、去重（`UniqueBy`）三件事各自独立、按顺序串起来。

## 机制是什么

这条流水线有一个刻意的结构选择：**不产出 `Vec<Token>`，而产出 `PreprocessorOutput`**。后者只有三个字段——`text_original: &str`、`text_normalized: String`、`spans: Vec<TokenSpan>`。每个 `TokenSpan` 记四组位置（原文起止、归一化文本起止）、类型（`TokenKind`）、在分词文本里的序号，以及一个 `Rc<OnceCell<StoreTermHash>>` 用来懒算词哈希。`tokens()` 返回的 `TokensIter` 每次 `next()` 现切两个 `&str` 出来，因此**遍历一万个词也不产生一万个对象**。注释直接引了一个演讲链接说明「这比 `Vec<Token>` 快」。

切词分两层。外层 `Lexer::lex` 用一条静态正则 `SPECIAL_PATTERNS` 扫「特殊块」：

```
(?P<email>[\w.+-]+@[\w-]+\.[\w.-]+)
|(?P<username>@[^\s]*\w)
|(?P<url>\w{2,}://[^\s]*[^\s.])
|(?P<ipv4>\d{1,3}(?:\.\d{1,3}){3})(?:[^\.\d]|$)
|(?P<phone>\+?\d+(?:[\s\.-]?\d+){4,})
|(?P<domain>[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})
|(?P<id>[\w\d:_-]*[\d_][\w\d:-]*)
```

内层 `Tokenizer::tokenize` 按语种选切法：中日文走 `jieba_rs` / `lindera`（feature 门控），其余走 `unicode_segmentation` 的 `unicode_word_indices()`。`LexerTokens` 是一个「游标 + 待消费子迭代器」的状态机：正则命中之间的空隙交给 `Tokenizer` 正常切，命中块本身按 `compat_split_special_patterns` 决定是整体当一个特殊 token，还是再切一遍但标成 `SpecialTokenKind::CompatSubtoken`。

归一化 `Normalizer::normalize` 只做三件事的组合：`caseless::default_case_fold` 大小写折叠、可选 `unicode_normalization`（NFC/NFKC）、可选变音符号折叠（NFD 后滤掉 `is_combining_mark`）。四种组合分别对应四个分支。特殊 token 例外：电话号码只留 ASCII 数字与 `+`，其余特殊块原样保留。

`TokenKind` 三值（`Normal` / `Special(SpecialTokenKind)` / `Stopword`）是整条流水线的状态标记，`SpecialTokenKind` 七值则细化了特殊块的种类：`EmailAddress`、`Username`、`Url`、`Ipv4`、`PhoneNumber`、`Domain`、`Id`，外加 `CompatSubtoken`。后者的注释写得很直白——「由 `compat_split_special_patterns` 产生的特殊 token，仍应被视为特殊（例如禁用模糊匹配），但已不再有特殊含义」。这条标记直接决定了检索行为：`search.rs` 里 `token.is_special()` 为真的查询会**跳过纠错**并切换到隐式 AND。

## 怎么实现的

`preprocess` 是总控，几个细节决定了它的行为边界：

**语种提示优先级**：`lang: Option<Lang>` 参数优先；为 `None` 且要求过滤停用词时调 `detect_lang`；为 `None`、不过滤停用词但开了词干化时也要探测（因为词干化需要语种）；其余情况不探测。

**预分配**：`String::with_capacity(text.len() + 1)` 与 `Vec::with_capacity(text.len() / 8)`。注释解释了 `+ 1` 的来历——归一化文本里每词后面补一个空格方便人读，最后一个空格会被 pop 掉，所以正好多一个。

**停用词在归一化之后判定**：`is_stopword(normalized, lang, ...)` 用的是**归一化后**的词面。若要求过滤，`text_normalized.truncate(start_normalized)` 把刚写进去的词抹掉再 `continue`——这里没有「先回滚再写」，而是直接截断字符串长度，因为归一化文本是追加写的。

**span 记录的顺序**：先记 `start_original` / `end_original`（来自 `token.start` 与 `token.raw.len()`），再记归一化起止，然后 `hash: Rc::default()` 留空，最后可选 stemming 改写 `end_normalized`。

**词干化**：`stemming_algorithm` 是 `OnceCell<Option<Stemmer>>`，只在第一次需要时根据语种初始化一次（`stemming::snowball_algorithm(lang)`），之后复用。`Stemmer::stem` 只处理 `Cow::Owned` 分支——即「词干与原词不同」时才截断重写，相同就什么都不做。

`UniqueBy` 是一个通用去重迭代器：`next()` 里 `self.seen.insert((self.map)(&next))` 成功才返回，否则继续拉；`size_hint` 特意返回 `(min / 2, max)`，注释解释「预留一半是最优甜点，最多触发一次重分配」。它还有 `seen()` 访问器，`push` 里正是用 `tokens.seen()` 拿到去重后的词集合去写 `IID_TO_TERMS`。

`LexerToken::special` 用一串 `if let Some(m) = captures.name(...)` 把正则命名组翻译成 `SpecialTokenKind`，末尾 `else` 是 `unreachable!("One name always matches")`——这条不变量因为正则有七个命名组且必然命中一个而成立。

## 关键取舍

**源码事实：** `PreprocessorOutput` 存 span 不存 token（注释引演讲说明比 `Vec` 快）；`SPECIAL_PATTERNS` 是一条带七个命名组的静态正则，含 `CompatSubtoken` 这个「仍是特殊 token 但已无特殊含义」的类型；停用词判定发生在归一化之后并靠 `truncate` 回滚；`UniqueBy::size_hint` 返回 `min / 2`；`LexerToken::special` 的兜底分支是 `unreachable!`。仓根的 `config.cfg` 在 `[normalization]` 与 `[tokenization]` 两节上方各写了一段告警：「改动归一化/分词步骤后，必须重新灌入全部数据重建索引；为避免这种破坏性变更，新特性默认关闭（opt-in）」。

**架构推论：** 「span 表 + 双文本」让同一份输出既能给写入侧（要词哈希与词面）也能给读取侧（要原始位置做高亮），且遍历成本与词数线性、分配次数与词数无关。代价是 `Token` 是**借用的视图**，一旦 `PreprocessorOutput` 被 drop 就全部失效——所以 `push` / `search` 都必须把 output 活到循环结束。

**架构推论：** 「特殊模式正则 + 语种分词器」两级切分让邮箱、URL、UUID 这类不该被拆的串保持完整，从而能在检索侧对它们关掉模糊匹配。`CompatSubtoken` 这个类型是兼容旧索引的产物：默认 `compat_split_special_patterns = true` 时，特殊块仍会被内部再切一遍，但标成特殊类型以保留「别对它纠错」的语义。

**架构推论：** 归一化只做折叠与组合形式，不做词形还原（除可选词干化），因此 `Hackers` 与 `hacking` 在默认配置下是两个词。这是**用最小归一换确定性**：同一段文本在任何环境下切出的词表完全一致，代价是召回靠纠错而非词形归并。

**架构推论：** 仓根 `config.cfg` 那两段告警是这套设计**对自身风险的正式承认**：改归一化或分词就必须重灌数据。它把「索引格式含分词规则」这条事实写成了运维约束，但同时说明另一件事——**没有任何机制能阻止或检测这种不一致**。真正的防线只能是「默认全关、只在大版本才开」，也就是用发布纪律替代技术保障。

**而有一处主核明显更强：** 主核 `engine/db/` 把分词规则当成索引格式的一部分写进注释与常量（`FT_MAX_TOKEN_LEN` 等），并保证写入与查询用同一套规则；Sonic 的分词行为受四个配置开关（`detect_special_patterns`、`compat_split_special_patterns`、`diacritic_folding_enabled`、`unicode_normalization`）与 feature 编译门控（`tokenizer-chinese`、`tokenizer-japanese`、`stemming`）共同影响，**同一份数据在不同编译产物下切词结果不同**，而索引里没有任何标记记录这份数据是用哪套规则切的——升级开关等于让旧索引静默失效。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/lexer/token.rs` | `Preprocessor` / `preprocess` | 语种提示、归一化、停用词、词干化的总控 |
| `core/src/lexer/token.rs` | `PreprocessorOutput` | 原文 + 归一化文本 + span 表三件套 |
| `core/src/lexer/token.rs` | `TokenSpan` / `TokensIter` / `Token` | 零拷贝视图与懒哈希 |
| `core/src/lexer/token.rs` | `Lexer` / `LexerTokens` / `LexerToken` | 特殊模式正则 + 语种分词器的两级切分 |
| `core/src/lexer/token.rs` | `SPECIAL_PATTERNS` | 七个命名组的单条静态正则 |
| `core/src/lexer/token.rs` | `TokenKind` / `SpecialTokenKind` | Normal / Special / Stopword 与七类特殊块 |
| `core/src/lexer/token.rs` | `Tokenizer` | 中日文 jieba/lindera，其余 unicode 分词 |
| `core/src/lexer/token.rs` | `Normalizer` | 大小写折叠 + Unicode 形式 + 变音折叠四组合 |
| `core/src/lexer/token.rs` | `UniqueBy` | 按哈希去重的通用迭代器 |
| `core/src/config.rs` | `TokenizationConfig` / `NormalizationConfig` | 两个开关组的配置面 |
| `core/src/lexer/stemming.rs` | `snowball_algorithm` | 语种到 Snowball 词干算法的映射 |

## 参考

- [Unicode 文本分割规范 UAX 29](https://unicode.org/reports/tr29/)
- [caseless crate：Unicode 大小写折叠](https://docs.rs/caseless/latest/caseless/)
- [Snowball 词干算法项目](https://snowballstem.org/)
- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)

## 与主核 / AI 的关系

主核（`engine/db/`）与 Sonic 都承认「分词规则就是索引格式」，但一个把它钉死，一个把它变成配置面。

**「span 表 + 双文本」对应主核的段内词条结构。** 主核在段里存词条与位置，查询时按段内偏移定位；Sonic 把位置信息放在内存态的 span 表里、只把词哈希写进 KV，于是**原始位置在落盘后就丢了**——这也是为什么 Sonic 只能返回对象 id、不能返回高亮片段。差别在于持久化边界的划法：主核把位置当数据，Sonic 把位置当临时中间产物。

**「四个归一化开关」对应主核的固定规约。** 主核把分词规则写进注释并保持唯一实现，保证写入与查询用同一套；Sonic 允许 `diacritic_folding_enabled`、`unicode_normalization` 等运行期切换，且**索引里没有任何标记记录写入时用的哪套规则**。一旦切换，旧数据的词形与新查询的词形不一致，检索静默失配。

**「feature 门控的中日文分词」对应主核的模态注册。** 主核用分层门禁强制「模态之间禁互相 include」，能力边界是编译期可见的；Sonic 的 `tokenizer-chinese` / `tokenizer-japanese` / `stemming` 三个 feature 让同一份源码可以产出行为不同的二进制，而**数据格式没有任何版本位**能发现这种差异。

**「两级切分保留特殊块」对应主核的词条类型。** 主核把词条与位置分开存；Sonic 用 `SpecialTokenKind` 七值标注邮箱/URL/UUID 等，使检索侧能对它们关掉纠错。这是**把语义标注带进检索路径**的正面例子。

对 agent 工程最直接的五条启示：其一，**分词规则必须写进数据里**（一个版本字节就够），否则升级等于让旧索引静默失效；其二，**零拷贝视图要明确生命周期契约**，`Token` 借用 `PreprocessorOutput`，调用方一旦提前 drop 就全盘失效；其三，**归一化顺序决定正确性**，先折叠还是先组合形式会让结果不同，Sonic 的注释明确写了「先折叠」并说明理由；其四，**去重迭代器要暴露 `seen()`**，否则调用方还要再收一遍；其五，**`unreachable!` 要配不变量说明**，否则下一个改正则的人会踩空。
