---
project: sonic
feature: language-stopwords-detection
title: 语种探测与停用词过滤
page_type: feature
schema_version: 1
refs:
  - path: core/src/lexer/stopwords.rs
    symbols: [is_stopword, LexerStopWord, guess_lang, lang_stopwords, STOPWORDS_ENG]
  - path: core/src/lexer/token.rs
    symbols: [detect_lang, detect_lang_fast, detect_lang_slow, TEXT_LANG_TRUNCATE_OVER_CHARS, TEXT_LANG_DETECT_PROCEED_OVER_CHARS, TEXT_LANG_DETECT_NGRAM_UNDER_CHARS]
  - path: core/src/config.rs
    symbols: [StopwordsConfig]
---
## 一句话职责

`detect_lang` 按文本长度在「停用词计数」与「n-gram 统计」两条路径间择一判定语种，`is_stopword` 再据语种与 allow/deny 配置决定一个归一化词是否该被丢弃。

## 机制是什么

语种判定是一个**带长度分档的双路探测**，三个常量定义了分档边界：

- `TEXT_LANG_DETECT_PROCEED_OVER_CHARS = 20`：短于 20 字符直接判 `None`，不做探测（太短不可信）。
- `TEXT_LANG_TRUNCATE_OVER_CHARS = 200`：长于 200 字符先做 UTF-8 安全截断（`floor_char_boundary`），因为「再多词也不提升可靠性」。
- `TEXT_LANG_DETECT_NGRAM_UNDER_CHARS = 60`：短于 60 走慢路径（n-gram），长于等于 60 走快路径（停用词计数）。

两条路径互为兜底：

- `detect_lang_slow` 调 `whatlang::detect`，拿到 `Lang` 与 `is_reliable()`；若不可靠，再用 `LexerStopWord::guess_lang` 按停用词覆盖结果。
- `detect_lang_fast` 先 `whatlang::detect_script` 判文字系统，再 `guess_lang` 在该文字系统对应的语言集里数停用词；一个都没有时退回 `whatlang::detect_lang`。

注释给的理由是性能对比：n-gram「几乎慢 10 倍」，但短文本上更准；长文本停用词出现次数足够多，结论可靠。

`guess_lang` 的实现是纯计数：先 `script_langs(script)` 拿到该文字系统下的候选语言列表（例如 `Script::Latin` 对应 40 多种语言，`Script::Cyrillic` 对应 8 种），再把文本 `split_whitespace` 收集成 `Vec`（注释记录了实测「收集后性能提升 65%」），对每个候选语言统计「文本里有多少词命中该语言的停用词集合」，取计数最高者。注释明确写这是「best-effort last-resort check」，不处理大小写与标点。

停用词本身是 71 个模块的静态表：`core/src/stopwords/` 下每个语种一个文件（`eng.rs` 1303 行、`cmn.rs` 1105 行、`fin.rs` 854 行…），`stopwords.rs` 用 `LazyLock<HashSet<String>>` 为每个语言惰性构造一次，构造时 `make(words)` 对每词做 `nfkd()` 归一。`lang_stopwords(Lang)` 是一个 68 分支的 `match`，把语言枚举映射到对应的静态集合。

## 怎么实现的

`is_stopword` 的判定顺序是有讲究的四步：

1. 把输入词 `nfkd()` 归一（与静态表构造时的归一保持一致，否则永远匹配不上）；
2. `config.deny` 命中 → 直接 `true`（用户显式加的停用词），**在语种为 `None` 时也生效**；
3. 语种为 `None` → 返回 `false`（没有语种就没有语言停用词可言）；
4. `config.allow` 命中 → 返回 `false`（用户显式豁免），否则查 `lang_stopwords(locale).contains(&word)`。

注意第 2 步与第 4 步的优先级：`deny` 压过 `allow`。也就是说同时放进两个集合时按停用词处理。

`StopwordsConfig` 的反序列化自带归一：`to_stopwords` 把配置里的字符串数组逐条 `nfkd()` 再收进 `HashSet`，注释没有解释，但这是为了让「配置里的 `café`」与「文本归一化后的 `cafe´`」能对上。

配置生效点在 `Preprocessor::preprocess`：`detect_stopwords` 与 `filter_stopwords` 是两个独立布尔。都为真时，命中的词从归一化文本里 `truncate` 掉、`continue` 跳过，于是**既不进 KV 也不进 FST**；`detect_stopwords` 真而 `filter_stopwords` 假时，词被留下但标成 `TokenKind::Stopword`，供上层决定（例如查询侧保留但降权）。

调用侧的分工在 `command.rs`：`PUSH` 与 `QUERY` 用 `TokenLexerMode::from_query_lang(...).should_cleanup()` 决定两个布尔；`POP` / `SUGGEST` 显式传 `(false, false)`——删除与建议不做停用词过滤，否则「删不掉停用词」会留下悬挂 posting。

`should_cleanup` 的语义封在 `TokenLexerMode` 两个变体上：`NormalizeAndCleanup` 为真、`NormalizeOnly` 为假。`from_query_lang` 把三种输入映射成两个变体——`QueryGenericLang::Enabled(lang)`（用户给了 `LANG(fra)` 这类提示）与 `None`（没给提示，走自动探测）都落 `NormalizeAndCleanup`，只有 `QueryGenericLang::Disabled`（用户显式写 `LANG(none)`）落 `NormalizeOnly`。也就是说 **`LANG(none)` 不是「不指定语言」，而是「别做语言相关的处理」**：既不探语种、也不滤停用词，只做归一化。这个语义差别只看命令文档看不出来，必须读 `token.rs` 里 `to_rework` 模块那三个 `match` 分支。

同一条链路上还有一个容易被忽略的联动：语种提示不只影响停用词，还影响**词干化**。`preprocess` 里语种的选择逻辑有四个分支，其中「`None` 且要求过滤停用词」与「`None`、不过滤停用词但开了词干化」两条都会调用 `detect_lang`，其余两条直接用提示或干脆不探。于是 `LANG(none)` 会同时关掉「按语种选 Snowball 算法」这条路——词干化开着也不会生效，因为拿不到语种就选不出算法（`stemming::snowball_algorithm(lang)` 只接受具体语种）。三个开关（停用词、词干化、语种提示）之间是**非正交的**：改一个会牵动另外两个的实际行为，而这层耦合没有被任何类型或断言表达出来。

## 关键取舍

**源码事实：** 三个长度常量（20 / 60 / 200）钉在 `lang_detection` 模块顶部；`detect_lang_fast` 与 `detect_lang_slow` 各自带一条兜底路径；`guess_lang` 的注释自称「best-effort last-resort check」并记录了「收集成 `Vec` 后 65% 性能提升」；`is_stopword` 里 `deny` 先于 `allow`、且 `deny` 在无语种时仍生效；停用词表在构造与查询两侧都做 `nfkd()`。

**架构推论：** 「按长度选算法」把「准确率 vs 性能」这条曲线用两个常量切成三段，是**用阈值替代自适应**的典型做法：不需要置信度反馈、不需要跑两遍比对，代价是 60 字符附近会有跳变（同一段文本增删一个词可能换算法、换结果）。

**架构推论：** 停用词表编译进二进制（71 个模块、2.2 万行），让运行时零 IO、零外部依赖，也意味着**换停用词表要重新编译**；`StopwordsConfig` 的 `allow` / `deny` 是唯一的运行期接口，且只作用于单个词而不是整表替换。

**架构推论：** `detect_stopwords` 与 `filter_stopwords` 拆成两个布尔，让「识别但不丢弃」成为可能——`POP` / `SUGGEST` 传 `(false, false)` 是这条设计的直接受益者：删除路径必须与写入路径用完全相同的词集合，否则 `POP` 会漏删。这是**同一份 tokenizer 服务三种语义**的边界处理。

**架构推论：** `guess_lang` 的投票是「命中停用词最多的语言胜出」，没有任何置信度门限与最小样本量。三个含义直接的后果：其一，一段全是 `the the the` 的短文本会被判成英语，因为英语停用词命中 3 次而其他语言 0 次；其二，两种语言共享大量停用词时（罗曼语族之间）结果取决于遍历顺序，`script_langs` 返回的数组顺序因此成了隐式优先级；其三，注释说「不处理大小写与标点」是刻意的性能取舍，但这让 `The` 与 `the` 的命中率不同，进一步放大前两条的不确定性。

**架构推论：** 停用词判定发生在归一化之后（`is_stopword` 拿的是 `normalized` 切片），而标记为 `TokenKind::Stopword` 的路径只在 `filter_stopwords == false` 时出现。也就是说同一个词在不同调用点可能有三种命运：被彻底丢弃、被保留并标记、被保留且不标记（`detect_stopwords == false`）。三种命运共用同一个 `Token` 类型与同一份 `TokenSpan` 布局，**类型系统对此一无所知**——判断「这一路上停用词是不是被处理过」只能回溯调用链。

**而有一处主核明显更强：** 主核 `engine/db/` 的全文模态把停用词与分词规则一起钉进索引格式，写入与查询共用同一套规约；Sonic 的语种判定是启发式的（`whatlang` + 停用词计数 + 长度阈值），**完全相同的文本在不同长度档位下可能被判成不同语种**，而索引里没有记录「这份数据写入时判成了哪个语种」——于是查询侧换了判法就查不到，且没有任何字段可以诊断。

**而有一处主核明显更强：** 主核 `engine/db/` 的全文模态把停用词与分词规则一起钉进索引格式，写入与查询共用同一套规约；Sonic 的语种判定是启发式的（`whatlang` + 停用词计数 + 长度阈值），**完全相同的文本在不同长度档位下可能被判成不同语种**，而索引里没有记录「这份数据写入时判成了哪个语种」——于是查询侧换了判法就查不到，且没有任何字段可以诊断。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/lexer/token.rs` | `detect_lang` | 长度分档 + 截断的总入口 |
| `core/src/lexer/token.rs` | `detect_lang_fast` | 长文本：detect_script → 停用词计数 → n-gram 兜底 |
| `core/src/lexer/token.rs` | `detect_lang_slow` | 短文本：n-gram 判定 → 停用词覆盖不可靠结果 |
| `core/src/lexer/token.rs` | `TEXT_LANG_DETECT_PROCEED_OVER_CHARS` | 20 字符以下不探测 |
| `core/src/lexer/token.rs` | `TEXT_LANG_DETECT_NGRAM_UNDER_CHARS` | 60 字符以下走慢路径 |
| `core/src/lexer/token.rs` | `TEXT_LANG_TRUNCATE_OVER_CHARS` | 200 字符以上先 UTF-8 安全截断 |
| `core/src/lexer/stopwords.rs` | `is_stopword` | deny → 无语种 → allow → 语言表 的四步判定 |
| `core/src/lexer/stopwords.rs` | `LexerStopWord` / `guess_lang` | 按文字系统数停用词投票 |
| `core/src/lexer/stopwords.rs` | `lang_stopwords` | 语言枚举到静态集合的 68 分支映射 |
| `core/src/lexer/stopwords.rs` | `STOPWORDS_ENG` | 惰性构造的单语种停用词集合（共 71 个模块） |
| `core/src/config.rs` | `StopwordsConfig` | allow / deny 两组运行期覆盖 |

## 参考

- [whatlang：Rust 语种与文字系统探测库](https://github.com/greyblake/whatlang-rs)
- [停用词维基百科条目](https://en.wikipedia.org/wiki/Stop_word)
- [Sonic 停用词表目录](https://github.com/valeriansaliou/sonic/tree/master/core/src/stopwords)
- [Sonic 内部实现说明 INNER_WORKINGS.md](https://github.com/valeriansaliou/sonic/blob/master/INNER_WORKINGS.md)

## 与主核 / AI 的关系

主核（`engine/db/`）把停用词当成索引格式的一部分；Sonic 把它做成编译期表 + 运行期覆盖 + 启发式语种判定三层。

**「长度分档选算法」对应主核的固定规划。** 主核的查询规划是确定性的：同样的查询走同样的路径、代价可估；Sonic 的 60 字符阈值让同一段文本在不同长度下走不同算法，结果可能不同。**确定性**是主核的隐性承诺，Sonic 明确放弃它换取短文本准确率。

**「停用词编译进二进制」对应主核的规约常量。** 主核把规则钉成宏并在注释里说明「不做成可配置」；Sonic 的 71 个语种表同样编译进去（2.2 万行），但额外开放 `allow` / `deny` 两个运行期集合。前者保证行为唯一，后者允许调优但**无法整表替换**。

**「deny 压过 allow」对应主核的错误优先级。** 主核把错误码按层映射，优先级显式；Sonic 用「检查顺序」表达优先级且没有注释说明为何 deny 优先。这类**隐式优先级**在维护时极易被改错。

**「POP/SUGGEST 传 (false, false)」对应主核的路径一致性。** 主核保证写入与查询用同一套规则；Sonic 必须手动保证删除路径与写入路径的词集合一致，靠 `command.rs` 里三处显式的 `Preprocessor::new(..., false, false)`。一致性由调用点维持而非由接口强制，是**最容易漏改的一类设计**。

对 agent 工程最直接的五条启示：其一，**启发式要记录判定结果**，把「这段数据按哪个语种切的」写进元数据，否则查询侧换判法就永久失配；其二，**阈值分档要在边界上测试**，59 与 60 字符必须都被覆盖；其三，**归一化必须两侧一致**，停用词表构造与查询都做 `nfkd()` 是正确做法，任何一侧漏了就是永远匹配不上；其四，**路径一致性应由接口强制**，`Preprocessor` 应该提供「写入模式 / 删除模式」两个构造函数而不是让调用方传两个布尔；其五，**隐式优先级要写成注释**，`deny` 在 `allow` 之前这件事必须留下理由。
