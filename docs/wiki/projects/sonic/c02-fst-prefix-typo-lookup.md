---
project: sonic
feature: fst-prefix-typo-lookup
title: FST 前缀补全与 Levenshtein 纠错
page_type: feature
schema_version: 1
refs:
  - path: core/src/store/fst/mod.rs
    symbols: [FstStore, lookup_begins_, lookup_typos_, lookup_begins, lookup_typos, suggest_words, typo_factor, WORD_LIMIT_LENGTH, FstStreamIterator]
  - path: core/src/lexer/ranges.rs
    symbols: [LexerRegexRange, LexerRange, RANGE_LATIN, RANGE_MANDARIN, write_to]
  - path: core/src/executor/suggest.rs
    symbols: [suggest]
---
## 一句话职责

`FstStore` 用一张每桶一个的内存映射 FST 图提供两件事：把用户输入当前缀找出所有更长的词，以及按 Levenshtein 距离找出拼错的近似词；两者都通过 `fst` crate 的自动机在图上直接流式搜索，不做全表扫描。

## 机制是什么

FST（Finite-State Transducer）在 Sonic 里只承担一个角色：**词表**。它不存 posting、不存文档，只存「这个桶里出现过哪些词」。一个桶一个 `.fst` 文件，通过 `fst::Set::from_path` 内存映射打开，因此读它不消耗常驻内存、也不怕文件大。

`WORD_LIMIT_LENGTH = 40` 是一条硬上限：超过 40 字节的词既不进图、也不在图上被查（`word_over_limit` 同时守在 `push_word` / `pop_word` / `suggest_words` / `lookup_begins` 四处）。注释给的理由是「FST 在超长词上性能不佳」。

两条查询路径：

- **前缀补全** `lookup_begins_`：把输入词 `regex_escape` 之后拼成 `'{escaped}([<unicode_range>]*)'` 的正则，交给 `fst_regex::Regex` 自动机在图上游走。注释记录了实测结论：「`.*` 这种任意匹配极慢，换成受限的 unicode 区间后单次查询耗时降到约一半」。
- **纠错** `lookup_typos_`：直接构造 `fst_levenshtein::Levenshtein::new(word, typo_factor)`，让自动机在图上按编辑距离容差游走。

`typo_factor(word_len, typo_factor_word_lengths)` 是「词越长允许越多错」的纯函数：数一遍配置里有多少个阈值 `<= word_len`，得到的就是允许的编辑距离。默认 `[4, 7, 10]` 意味着 4 字母起允许 1 个错、7 字母起 2 个、10 字母起 3 个；空数组则表示完全不纠错。

`SuggestWords` 在 `suggest_words` 里被组合起来：先跑前缀，够 `limit` 就停；不够再按 `typo_factor` 从 1 递增到 `max_typo_factor` 反复跑纠错，每次把新词放进 `IndexMap<String, u16>` 并**跳过已存在的键**，于是同一个词只会带最便宜那次的距离分。

两条开关是运行期可关的：`FstStoreActionConfig` 的 `prefix_matching_enabled` 与 `fuzzy_matching_enabled` 默认都为 `true`，但 `lookup_begins` / `lookup_typos` 各自在入口检查一次，`suggest_words` 里还再检查一次以便「前缀关了就直接跳到纠错，纠错也关了就直接返回 `None`」。这个结构字段的注释坦白承认它「不该在这里，但在大重写之前不管了」——它实际来自池的 `fst_action_config`，在 `build` 时被复制进每个 `FstStore`，因此**改配置需要重开 store**。

图的边界还有一层：FST 文件按「集合目录 / 桶哈希 + 扩展名」组织，三种扩展名由 `FstStorePathMode` 区分——`Permanent` 是 `.fst`、`Temporary` 是 `.fst.tmp`、`Backup` 是 `.fst.bck`。合并时写 `.fst.tmp` 再 `rename` 成 `.fst`，备份时导成 `.fst.bck`，三者在同一目录下共存而不冲突。这条命名约定同时被 `count_collection_buckets` 使用：它数目录里以 `.fst` 结尾的条目作为桶数——**所以 `.fst.tmp` 与 `.fst.bck` 不会被误计**，这是后缀设计的直接收益。

## 怎么实现的

分数字段 `u16` 的语义在两条路径上不一样，这是个容易读漏的细节：

- `lookup_begins` 里 `score = u16::try_from(original_word_len.abs_diff(word.len()))`，也就是**补全后长度与原词长度之差的绝对值**；
- `lookup_typos` 里 `score = u16::try_from(typo_factor)`，也就是**当前这一档的编辑距离上限**，同一个词在所有结果里带同一个分。

后者的注释诚实承认这是近似：「返回同一个 score 只在『我们反复用递增 typo_factor 重跑且不重复插入』的前提下成立；真要拿到真实距离，得让 `fst_levenshtein` 把距离一起返回（TODO）」。

`FstStreamIterator` 是一个 `#[repr(transparent)]` 包装，把 `fst::set::Stream<'a, A>` 变成 `Iterator<Item = String>`，逐条 `str::from_utf8` 解码；遇到非 UTF-8 直接返回 `None`（静默截断）。

词表的上限有两道：单桶图上限由 `check_over_limits(tmp_fst_builder.bytes_written(), count, &config.graph)` 保证（`max_size` 单位是 KB，`max_words` 是词数，默认 2048 KB / 250000 词），pending 集合上限由 `pending.push.len() >= fst_store_config.graph.max_words` 单独守住。一旦超限，`push_word` 直接返回 `false` 词就不进图——**KV 里仍有这个词的 posting，但 FST 上没有它**，于是前缀与纠错查不到它、`LIST` 也列不出它。

`LexerRegexRange` 是前缀正则的区间来源：`LexerRange::from(text)` 用 `whatlang::detect_script` 判文字系统，再从一张 25 项的静态表里挑对应的 Unicode 区间（`RANGE_LATIN` 是 `U+0000`–`U+024F`，`RANGE_MANDARIN` 覆盖四个区段含扩展 B 与 C）。`write_to` 把区间写成 `[\x{0}-\x{24F}]` 形式；`Default` 兜底成 `RANGE_LATIN`。

`suggest` 执行器是这条机制的对外门面：它要求查询**恰好一个 token**（`if let (Some(token), None) = (tokens.next(), tokens.next())`），取原词长度、正常化词面、算 `max_typo_factor`，交给 `suggest_words`，最后 `.map(|(k, _)| k)` 丢掉分数只回词面。

## 关键取舍

**源码事实：** `WORD_LIMIT_LENGTH = 40` 是四条路径共享的硬上限；`lookup_begins_` 的注释记录了「受限 unicode 区间把单次查询耗时降到约一半」的实测；`lookup_typos` 的注释承认「所有词返回同一 score」是近似并留了 TODO；`typo_factor_word_lengths` 默认 `[4, 7, 10]`；超限时 `push_word` 返回 `false` 而 KV 侧照写。

**架构推论：** 「FST 只当词表、posting 留在 KV」让词表可以独立于文档集演进：重建 FST 不需要碰 KV，反过来删 KV 也不影响图的完整性（只是留下无人引用的词）。代价是**两侧可能不一致**——超限丢词、`pop_word` 只在 posting 列表空时才摘词，都会让 FST 与 KV 暂时偏离。

**架构推论：** 前缀搜索用受限 unicode 区间而不是 `.*`，把「正确的正则」换成「够用的正则」来换一半耗时；这条优化依赖 `whatlang` 对输入文字的判定正确，判错就会漏词（例如中英混排被判成拉丁，中文补全查不到）。

**架构推论：** 纠错用「递增上限 + 去重插入」代替「一次查询返回真实距离」，本质是**用多次图遍历换一次带返回值的遍历**。日志与注释都承认这点，也让 `typo_score` 只能拿到档位而非精确距离——分数的分辨率因此等于 `max_typo_factor` 的档数（默认最多 3 档）。

**架构推论：** 「打开」这一步本身被一把 `graph_acquire_lock`（`Mutex`）串行化，注释写明目的是「防止同一集合的两张图同时被打开」；而真正 `fst::Set::from_path` 被标成 `unsafe`，注释解释「加载的是内存映射文件，无法保证在我们持有读句柄时它不被改写，只能靠调用方的高层锁保证安全」。也就是说**内存映射的安全性不是由类型系统保证的，而是由池里的四把锁（acquire / rebuild / access / consolidate 登记表）共同维持的一条口头约定**。这条约定一旦被绕过（例如有人直接调 `open`），后果是读到正在被 rename 覆盖的映射，属于典型的未定义行为。

**架构推论：** 词表与 posting 的分工决定了两条查询路径的失败模式不同：`lookup_begins` 漏词会表现为「补全不出结果」，而 `get_term_to_iids` 漏键会表现为「补全出结果但搜不到对象」——后者更隐蔽，因为客户端只看到空结果集。Sonic 对两者都用同一句 `tracing::debug!` 记录，没有区分「图里有词但没有 posting」这种不一致状态。

**而有一处主核明显更强：** 主核 `engine/db/` 的全文模态把字典区与倒排区放在同一段（`FtSegment` 的 `dict_start` / `post_start`），词表与 posting 的边界由段头字段显式声明、页池按连续块发放，因此**不会出现「词在倒排里但不在字典里」**；Sonic 把词表（FST）与 posting（KV）拆成两种存储、各自独立超限，偏差只能靠日志 `warn` 与 `LIST` 命令间接发现，没有任何一致性校验。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/store/fst/mod.rs` | `FstStore` | 单桶 FST 图 + pending 集合 + 时间戳 |
| `core/src/store/fst/mod.rs` | `lookup_begins_` | 受限 unicode 区间正则的前缀自动机 |
| `core/src/store/fst/mod.rs` | `lookup_typos_` | Levenshtein 自动机，按 typo 因子游走 |
| `core/src/store/fst/mod.rs` | `lookup_begins` / `lookup_typos` | 两条查询的分数映射与开关判定 |
| `core/src/store/fst/mod.rs` | `suggest_words` | 前缀优先、纠错补足的合并 |
| `core/src/store/fst/mod.rs` | `typo_factor` | 按词长阈值数出允许的编辑距离 |
| `core/src/store/fst/mod.rs` | `WORD_LIMIT_LENGTH` | 40 字节词长硬上限 |
| `core/src/store/fst/mod.rs` | `FstStreamIterator` | 字节流到 String 的迭代器包装 |
| `core/src/lexer/ranges.rs` | `LexerRegexRange` / `write_to` | Unicode 区间表与正则区间渲染 |
| `core/src/lexer/ranges.rs` | `LexerRange` / `RANGE_LATIN` / `RANGE_MANDARIN` | 文字系统到区间表的映射 |
| `core/src/executor/suggest.rs` | `suggest` | 单 token 的前缀+纠错对外入口 |

## 参考

- [fst crate：Rust 有限状态转换器](https://docs.rs/fst/latest/fst/)
- [fst-levenshtein 自动机文档](https://docs.rs/fst-levenshtein/latest/fst_levenshtein/)
- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)
- [Lucene FST 与词典压缩实践](https://blog.mikemccandless.com/2010/12/using-finite-state-transducers-in.html)

## 与主核 / AI 的关系

主核（`engine/db/`）把词表与 posting 放在同一段的两个连续区间里；Sonic 把它们拆成 FST 文件与 RocksDB 两套存储——一个保证一致性，一个保证各自可独立重建。

**「FST 只当词表」对应主核的字典区。** 主核的 `FtSegment` 用 `dict_start` / `post_start` 显式声明两段边界，词表与倒排的对应关系由段头字段保证、可校验可回收；Sonic 的 FST 与 KV 各自有独立上限，`push_word` 超限返回 `false` 时 KV 照写，于是出现「词在倒排里但不在字典里」。差别在于**是否有跨结构的边界校验**。

**「受限 unicode 区间正则」对应主核的分词规则。** 主核把分词规则视为索引格式的一部分并写进注释；Sonic 用 `whatlang::detect_script` 判文字系统再选区间表，判错就漏词。前者是确定性规则，后者是启发式，且启发式的失败不可观测。

**「递增 typo 因子重跑」对应主核的查询规划。** 主核把查询拆成可规划的项并显式记录执行计划；Sonic 用「最多 3 次图遍历」换「自动机不返回真实距离」，属于**用已知代价规避未知接口**。

**「40 字节词长上限」对应主核的 `FT_MAX_TOKEN_LEN`。** 两者都把长度上限前移到写入阶段，但主核的注释明确说超长词「截断保留前段」，Sonic 是整词丢弃。前者损失信息但保持可检索，后者静默丢词。

对 agent 工程最直接的五条启示：其一，**两套存储描述同一事实就要有一致性校验**，`push_word` 返回 `false` 时应该记一条可观测的偏差指标；其二，**近似要有边界声明**，`lookup_typos` 返回同一 score 这件事必须在文档里写明，否则调用方会当精确距离用；其三，**超限丢弃比截断更危险**，因为检索侧的缺失无法从写入侧的错误码看出；其四，**启发式判定要能回退**，`detect_script` 判错时至少该再扫一次全区间；其五，**魔法上限配一句实测理由**，Sonic 对 `20` 与「降到一半」都留了注释，这是可维护性的最低标准。
