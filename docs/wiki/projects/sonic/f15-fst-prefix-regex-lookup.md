---
project: sonic
feature: fst-prefix-regex-lookup
title: lookup_begins_ 的受限正则前缀查询：按语种生成字符类，在 FST 上沿自动机扫后缀
page_type: feature
schema_version: 2
refs:
  - path: core/src/store/fst/mod.rs
    symbols: [lookup_begins_, lookup_begins, suggest_words, lookup_typos, FstStoreActionConfig, FstStreamIterator]
  - path: core/src/lexer/ranges.rs
    symbols: [LexerRegexRange, LexerRange, RANGE_LATIN, RANGE_MANDARIN, RANGE_CYRILLIC, RANGE_HIRAGANA, write_to, from]
---

# lookup_begins_ 的受限正则前缀查询：按语种生成字符类，在 FST 上沿自动机扫后缀

## 先讲个场景

自动补全框里用户敲了 `fox` 三个字母，引擎要列出词表里所有以 `fox` 开头的词——`fox`、`foxes`、`foxtrot` 都要。最直接的写法是把 FST 当普通集合，写一个 `fox.*` 的正则去搜。但 FST 不是哈希表，它把整个词表按字典序压成一张共享前缀的状态图；用「任意字符重复」这种宽泛自动机去走，状态转移会在大量不匹配的分支上试探，词表一大就慢。

Sonic 的 `lookup_begins_` 换了个思路：它不写 `.*`，而是先判断这个前缀属于哪种文字，再拼出一个**收窄的 Unicode 字符类**——拉丁词只允许拉丁扩展区的字符继续，中文只允许 CJK 区，西里尔只允许西里尔区。正则变成 `fox([\x{0}-\x{24F}]*)` 而不是 `fox(.*)`。源码注释给了一个实测数字：这个改动把一次搜索查询的开销**减半**，而且编译与执行这个受限正则几乎零成本。这一页讲清三件事：正则字符串是怎么拼出来的、字符类为什么按语种取、以及 FST 的 `search(regex)` 为什么只访问匹配分支而不是全表扫描。

<figure class="wiki-viz" data-viz="sonic-prefix-regex-flow" data-kind="flow-chart" data-title="regex_escape 加 LexerRegexRange 的拼装"></figure>

## 一句话职责

`lookup_begins_(word)` 把 `word` 先用 `regex_escape` 转义，再拼上 `(` + `LexerRegexRange::from(word)` 写出的字符类 + `*)`，用 `fst_regex::Regex::new` 编成自动机，交给 `self.graph.search(regex).into_stream()` 返回只包含「以 word 开头」的词流；`lookup_begins` 在外层检查 `word.len() <= 40` 与 `prefix_matching_enabled`，并把流包装成带长度差评分的迭代器。它不负责纠错（那是 `lookup_typos_` 的 Levenshtein 自动机），也不修改 FST。

## 机制是什么

### 它解决什么

**第一，解决前缀补全的查询效率。** FST 的 `search(automaton)` 会按自动机在状态图上做深度优先遍历，只沿满足转移条件的边前进。前缀本身是确定的字节序列（`regex_escape` 后直接匹配），只有「后面跟什么」是不确定的；用字符类把「后面」限制在该语种的 Unicode 范围内，自动机在遇到其它语种的字节时就能立刻剪枝，不必进入那些分支。

**第二，解决「任意字符」正则过慢的问题。** 源码注释原话是 `.*`（match any）在规模下极慢，换成受限语法后一次搜索查询的开销除以 2。原因在于 FST 状态图上的正则匹配每多一个可走的分支就多一次状态转移试探；`.*` 让每个后续字节都可接受，等于把整棵后缀子树都走一遍，而字符类把范围收窄到实际会出现的字符区间。

**第三，解决多语种词表混存时的前缀匹配。** 同一个桶里可能同时有拉丁词与中文词。`whatlang::detect_script` 根据输入前缀判断文字，`LexerRegexRange::from(word)` 返回对应的区间表；如果识别不出（返回 `None`），`unwrap_or_default()` 回退到 `RANGE_LATIN`。这样 `fox` 不会去匹配以中文开头的后缀，`快狐` 也会用 CJK 区间而不是拉丁区间。

### 它不解决什么

**其一，不做模糊匹配。** `lookup_begins_` 只认「严格以 word 开头」的词，拼写错误由 `lookup_typos_` 的 `fst_levenshtein::Levenshtein` 自动机处理；`suggest_words` 先跑前缀，不够 limit 再用逐级增大的 typo_factor 跑纠错。

**其二，不处理超长词。** `lookup_begins` 外层先判 `Self::word_over_limit(word)`（>40 字节直接返回 `None`），因为 FST 对超长词表现差；`lookup_begins_` 本身没有这个检查，直接调它需要调用方自己保证。

**其三，不按语种过滤词表。** 字符类只限制「前缀之后的字符范围」，前缀本身必须逐字节精确匹配；它不会因为词表里混有别的语种就报错，只是匹配不到而已。

**其四，不返回分数。** `lookup_begins_` 返回的是 `fst::set::Stream<'_, fst_regex::Regex>`，只吐字节；分数由外层 `lookup_begins` 用 `original_word_len.abs_diff(word.len())` 算出来并夹到 `u16`。

### 上下游是谁

上游是 `FstStore::suggest_words(from_word, original_word_len, limit, max_typo_factor)`：它先看 `action_config.prefix_matching_enabled`，若开启就调 `lookup_begins` 把结果放进 `IndexMap<String, u16>`（去重且保序），达到 limit 就停；不够再用 `lookup_typos` 从 typo_factor=1 往上补。`lookup_begins` 再调 `lookup_begins_` 拿到原始流，用 `FstStreamIterator` 把字节转成 `String` 并算分。下游是 FST 的 `fst::Set::search`：它接收 `fst_regex::Regex` 自动机，返回匹配词流。

## 数据结构长什么样

### LexerRegexRange 的表示

`LexerRegexRange` 是一个元组结构体 `LexerRegexRange(&'static [(char, char)])`：内部只持一个指向静态区间切片的引用。所有语种的区间都定义成 `const` 静态数组，例如 `RANGE_LATIN` 是 `[('\u{0000}', '\u{024F}')]` 一段、`RANGE_MANDARIN` 是四段（`4E00–9FFF`、`3400–4DBF`、`20000–2A6DF`、`2A700–2CEAF`）、`RANGE_CYRILLIC` 是 `0400–052F`、`RANGE_HIRAGANA` 是 `3040–309F`、`RANGE_KATAKANA` 是两段（`30A0–30FF` 与 `31F0–31FF`）。因为借用的是 `'static` 切片，构造 `LexerRegexRange` 不分配内存，只是把区间表的引用包起来。

### 区间表的语种覆盖

`LexerRange::from(text)` 调 `whatlang::detect_script(text)` 得到 `Script` 枚举，再 `match` 到 25 张区间表：Latin、Cyrillic、Arabic、Armenian、Devanagari、Hiragana、Katakana、Ethiopic、Hebrew、Bengali、Georgian、Mandarin、Hangul、Greek、Kannada、Tamil、Thai、Gujarati、Gurmukhi、Telugu、Malayalam、Oriya、Myanmar、Sinhala、Khmer。识别不出文字时 `detect_script` 返回 `None`，`LexerRegexRange::from` 也返回 `None`，调用方 `unwrap_or_default()` 取 `RANGE_LATIN`。单元测试覆盖三个例子：`"fox"` → `RANGE_LATIN`、`"快狐跨懒狗"` → `RANGE_MANDARIN`、`"Доброе утро."` → `RANGE_CYRILLIC`。

### write_to 的转义格式

`write_to` 往 formatter 写 `[`，对切片里每个 `(start, end)` 写 `\x{START}-\x{END}`（十六进制大写，来自 `range.0 as u32` 与 `range.1 as u32`），最后写 `]`。多段区间直接相邻拼接，例如 `RANGE_KATAKANA` 输出 `[\x{30A0}-\x{30FF}\x{31F0}-\x{31FF}]`。返回 `fmt::Result`，写入失败时 `lookup_begins_` 记日志并返回 `Err(())`（注释说这不该发生）。

### 返回的流与 FstStreamIterator

`lookup_begins_` 返回 `Result<fst::set::Stream<'_, fst_regex::Regex>, ()>`：`Stream` 借用 `self.graph`，按自动机匹配顺序逐个产出匹配到的字节切片。外层 `FstStreamIterator<'a, A: fst::Automaton>` 是 `#[repr(transparent)]` 的包装，`Iterator::next` 对每个字节切片做 `str::from_utf8`，成功转 `String` 返回，失败返回 `None` 结束迭代（源码选择静默终止而不是跳过）。

### 区间表为什么只有 1 到 4 段

`ranges.rs` 里每张 `RANGE_*` 都是 `&[(char, char)]` 静态切片，段数取决于该文字的 Unicode 码位分布：拉丁只有 `0000–024F` 一段，因为基本拉丁与拉丁扩展 A/B 连续；西里尔 `0400–052F` 一段；平假名 `3040–309F` 一段；片假名要两段（`30A0–30FF` 与 `31F0–31FF`，中间 3100–31EF 是注音等其它符号）；阿拉伯语两段（`0600–06FF` 与 `0750–077F`）；汉字要四段，因为基本区 `4E00–9FFF`、扩展 A `3400–4DBF`、扩展 B `20000–2A6DF`、扩展 C 及以后 `2A700–2CEAF` 在码位上并不连续。把不连续的段直接并列写在字符类里，中间的空档自然不被接受——这正是「收窄」的来源，而不是把整个 `\u{0000}-\u{10FFFF}` 都放进去。

### 几个共享的辅助类型

`FstStoreActionConfig` 只有两个布尔字段：`prefix_matching_enabled` 与 `fuzzy_matching_enabled`，默认都为 `true`；它们由 `FstStorePool` 在构造每个 `FstStore` 时从配置克隆进来，所以同一池里所有桶共享同一组开关。`LexerRegexRange` 实现了 `PartialEq` 与 `Debug`，方便单元测试断言 `LexerRegexRange::from("fox") == Some(LexerRegexRange(RANGE_LATIN))`；`Default` 返回拉丁区间，是 `unwrap_or_default()` 的回退值。`FstStreamIterator` 用 `#[repr(transparent)]` 包住 `fst::set::Stream`，保证与底层流的内存布局一致，不引入额外字段。`regex_escape` 来自 `regex_syntax` crate，把前缀里的正则元字符全部转成字面量，使 `regex_str` 的拼接不受用户输入干扰。区间表全部声明在 `core/src/lexer/ranges.rs` 顶部，共 25 个 `RANGE_*` 常量，新增语种只需加一张表和一条 `match` 分支，不改 `lookup_begins_` 的拼装逻辑。区间内容与 `whatlang` 的脚本划分一一对应，测试用例覆盖拉丁、汉字、西里尔三种典型输入。

<figure class="wiki-viz" data-viz="sonic-prefix-range-layout" data-kind="struct-layout" data-title="LexerRegexRange 按首字符生成的字符类"></figure>

## 怎么实现的

### 第一步：lookup_begins 的两道前置检查

`FstStore::lookup_begins(word, original_word_len)` 先判 `Self::word_over_limit(word)`：`word.len() > WORD_LIMIT_LENGTH`（40 字节）返回 `None`。再判 `self.action_config.prefix_matching_enabled`：为 false 直接返回 `None`——这是配置项真正生效的地方，关掉前缀匹配后 `suggest_words` 只能靠纠错分支。通过后调 `self.lookup_begins_(word)`，出错（正则编译失败等）返回 `None`。

### 第二步：lookup_begins_ 拼正则串

`lookup_begins_` 先 `let mut regex_str = regex_escape(word)`——把前缀里的正则元字符转义，保证 `fox+`、`a.b` 这类词按字面匹配。然后 `regex_str.push('(')`，调 `LexerRegexRange::from(word).unwrap_or_default().write_to(&mut regex_str)` 写入字符类，再 `push_str("*)")`。最终形态是 `fox([\x{0}-\x{24F}]*)`：括号把「后缀」分组，`*` 表示零或多个字符类内的字符。

### 第三步：LexerRegexRange::from 按语种选区间

`LexerRegexRange::from(word)` 调 `LexerRange::from(word)`，后者用 `whatlang::detect_script(text)` 检测文字：返回 `Some(Script::Latin)` 就选 `RANGE_LATIN`，`Script::Mandarin` 选 `RANGE_MANDARIN`，依此类推；返回 `None` 则 `from` 返回 `None`，在 `lookup_begins_` 里被 `unwrap_or_default()` 兜底成 `RANGE_LATIN`。注意检测的是**整个 word 前缀**，不是单个字符——`detect_script` 对多字符字符串投票决定脚本。

### 第四步：编译自动机并在 FST 上搜索

`fst_regex::Regex::new(&regex_str)` 把正则编译成自动机，失败返回 `Err(())`（调用方 `lookup_begins` 映射成 `None`）。成功则 `self.graph.search(regex).into_stream()`：`fst::Set::search` 以自动机为向导，从 FST 根节点出发沿转移边做深度优先遍历，只进入自动机允许的字节分支，产出所有被自动机接受的词。`into_stream()` 把搜索结果转成惰性迭代器，调用方不消费就不推进。

### 第五步：lookup_begins 包装流并算分

外层拿到 `Ok(stream)` 后，用 `FstStreamIterator(stream).map(move |word| { let distance = original_word_len.abs_diff(word.len()); let score = u16::try_from(distance).unwrap_or(u16::MAX); (word, score) })` 包装。分数是「原始词长与候选词长的绝对差」——前缀越短、补全越长差越大；`original_word_len` 是 stemming 之前的长度，源码注释提醒与 stemming 组合时这个分数可能偏怪。

### 第六步：suggest_words 的去重与限额

`suggest_words` 建一个 `IndexMap<String, u16>`（有序去重表）。先若 `prefix_matching_enabled` 且 `lookup_begins` 有结果，遍历流：`found_words.contains_key(&word)` 为真跳过，否则插入并检查 `found_words.len() >= limit`，达到就 break。随后若 `fuzzy_matching_enabled && found_words.len() < limit`，从 `typo_factor = 1` 递增到 `max_typo_factor`，每轮调 `lookup_typos` 把新词补进同一个 IndexMap，仍按 limit 截断；同一词被前缀分支收过就不会重复插入。

### 第七步：为什么字符类能剪枝

FST 是一张按字节组织的确定性自动机：每个状态按输入字节转移到下一个状态。正则自动机在 FST 上做的是「两自动机的乘积遍历」——只有当前 FST 边的字节同时被正则自动机接受，才会沿这条边继续。`fox([\x{0}-\x{24F}]*)` 里，前缀 `fox` 的每个字节都是确定转移，之后每个字节必须落在 `\x{0}-\x{24F}` 内；如果某个分支下一个字节是 CJK 字符（三字节 UTF-8 首字节 `\xE4` 以上），不在范围内，这条分支立即被剪掉，不再深入它的整棵子树。`.*` 没有这个约束，任何字节都被接受，于是所有后缀分支都要走一遍——这就是注释里「除以 2」的性能差异来源。

### 第八步：关掉前缀匹配后的行为

`action_config.prefix_matching_enabled` 为 false 时，`lookup_begins` 直接返回 `None`；`suggest_words` 跳过前缀分支，只走 `lookup_typos` 循环（若 `fuzzy_matching_enabled` 也关了则返回 `None`）。所以该配置项作用在 `lookup_begins` 这一层，不是 FST 或正则层；它让部署方可以按场景关掉补全、只保留纠错或全部关掉。

<figure class="wiki-viz" data-viz="sonic-prefix-trace-path" data-kind="trace-path" data-title="从 FST 根节点沿正则自动机走到命中的叶子"></figure>

## 一次操作里数据怎么变

设 FST 里有 `{fox, foxes, foxtrot, fog, cat, 快狐}`，用户输入 `"fox"`，`original_word_len = 3`，`limit = 10`。

| 步 | 动作 | 数据变化 |
|---|---|---|
| 1 | `word_over_limit("fox")` | 3 ≤ 40，通过 |
| 2 | `prefix_matching_enabled` | true，继续 |
| 3 | `regex_escape("fox")` | `"fox"`（无元字符） |
| 4 | `LexerRegexRange::from("fox")` | `detect_script` → Latin → `RANGE_LATIN` |
| 5 | `write_to` | 追加 `[\x{0}-\x{24F}]` |
| 6 | 拼完整正则 | `fox([\x{0}-\x{24F}]*)` |
| 7 | `fst_regex::Regex::new` | 编译成功，得到自动机 |
| 8 | `graph.search(regex).into_stream()` | 流依次产出 `fox`、`foxes`、`foxtrot`（按字典序） |
| 9 | 包装打分 | `fox`→(fox,0)、`foxes`→(foxes,2)、`foxtrot`→(foxtrot,4) |

把输入换成 `"快狐"`：`detect_script` 返回 Mandarin，`LexerRegexRange` 取 `RANGE_MANDARIN`，正则变成 `快狐([\x{4E00}-\x{9FFF}\x{3400}-\x{4DBF}\x{20000}-\x{2A6DF}\x{2A700}-\x{2CEAF}]*)`，流只产出 `快狐`。如果 `detect_script` 对某个混合字符串返回 `None`，`unwrap_or_default()` 退回 `RANGE_LATIN`，仍能匹配纯拉丁后缀，但不会匹配 CJK 后缀。

再看 `prefix_matching_enabled=false`：第 2 步直接返回 `None`，`suggest_words` 不进前缀分支；若 `fuzzy_matching_enabled=true` 且 `max_typo_factor>=1`，则 `lookup_typos("fox", 1)` 产出编辑距离 1 的词（如 `fog` 距离 1、`foxes` 距离 2 不在 typo=1 内），候选集从「前缀补全 {fox, foxes, foxtrot}」变成「纠错 {fox, fog}」——两者语义不同，配置项决定了哪一条路可用。

再看 `regex_escape` 的必要性：词表里有 `c++`，用户输入 `"c++"` 若不转义，`+` 会被正则解释成量词导致编译失败或匹配错误；`regex_escape` 把它变成 `c\+\+`，再拼上 `([\x{0}-\x{24F}]*)`，才能正确匹配 `c++` 及其后缀。

把 `fox([\x{0}-\x{24F}]*)` 与 `fox(.*)` 的开销对比一下：设词表里 `fox` 前缀下有 100 个后缀分支，其中 80 个是纯拉丁词、20 个是带中文后缀的混合词。`.*` 自动机接受任意字节，因此这 100 条分支的状态转移都要走一遍才能确定全部匹配；受限字符类在遇到 CJK 字节（首字节 `0xE4` 以上，超出 `024F`）时立即剪掉那 20 条分支，只走 80 条。源码注释给出的整体实测是「一次搜索查询的开销除以 2」，原因是真实词表里跨语种混排的分支占比不小，而且 `.*` 的自动机状态在 FST 上更容易反复回溯。这里的收益不是渐近复杂度变好（最坏仍是 O(匹配分支大小)），而是常数与分支数的实际下降。

再看错误路径：`LexerRegexRange::from(word)` 返回 `None`（`detect_script` 识别不出）时 `unwrap_or_default()` 用 `RANGE_LATIN`，不会失败；`write_to` 返回 `Err(fmt::Error)` 时记日志并 `Err(())`（实际上写 `String` 不会失败）；`fst_regex::Regex::new` 失败时 `map_err(|_| ())` 转成 `Err(())`。`lookup_begins` 收到 `Err(())` 统一映射成 `None`，于是 `suggest_words` 认为「前缀路径没结果」继续走纠错分支——错误被降级成空结果而不是向上抛出，这是流式 API 的容错选择。

<figure class="wiki-viz" data-viz="sonic-prefix-toggle-diff" data-kind="state-diff" data-title="prefix_matching_enabled 开关前后的候选词集合"></figure>

## 关键取舍

### 取舍一：受限字符类 vs `.*`，换查询速度与语种覆盖

用 `[\x{0}-\x{24F}]` 之类的语种区间代替 `.*`，换来自动机在 FST 上能大量剪枝（注释实测查询开销减半）；代价是如果前缀之后的字符超出该语种区间（例如拉丁前缀后面紧跟中文），这些词不会被补全出来。用 `.*` 覆盖更全但慢一倍；用「所有 Unicode」的字符类则回到慢的老路。

### 取舍二：按输入前缀检测语种，换实现简单与边界处理

`detect_script(word)` 只看前缀，不查词表里实际有哪些语种，实现简单且每次调用只多一次轻量检测；代价是混合语种或检测失败时只能回退 `RANGE_LATIN`，可能漏掉某些后缀。若要精确，需要按词表里每个分支的实际字节判断，但那要在 FST 遍历里逐节点做检测，复杂度与成本都高得多。

### 取舍三：前缀与纠错分两条自动机，换语义清晰

`lookup_begins_` 用正则自动机、`lookup_typos_` 用 Levenshtein 自动机，两者各自优化：前缀零编辑、纠错允许 k 次编辑；`suggest_words` 先前缀后纠错、用同一个 IndexMap 去重。代价是两类结果混在一个列表里、分数口径不同（前缀用长度差、纠错用 typo_factor），调用方只能看到 `(word, score)` 无法区分来源。若合成一个自动机，语义更统一但自动机更复杂、剪枝更难。

### 取舍四：流式惰性返回，换内存与提前停止

`lookup_begins_` 返回 `Stream` 而不是 `Vec<String>`，`suggest_words` 消费到 limit 就 break；好处是候选很多时不必全量物化，代价是流借用 `self.graph`、生命周期受限于 `&self`，且调用方必须自己处理 `from_utf8` 失败（`FstStreamIterator` 选择直接结束迭代）。

## 边界与常见误解

**误解一：以为 `lookup_begins_` 用的是 `.*`。** 源码明确拼的是 `{escaped}([{unicode_range}]*)`；注释说 `.*` 在规模下极慢，换成受限语法后查询开销除以 2。

**误解二：以为字符类覆盖所有 Unicode。** 每个语种只有 1 到 4 段区间（如 `RANGE_LATIN` 仅 `0000–024F`）；超出区间的后缀字符不会被该自动机接受。检测失败时回退 `RANGE_LATIN`，不是「全部匹配」。

**误解三：以为 `lookup_begins` 接受任意长度词。** 外层先判 `word.len() > 40` 返回 `None`；`lookup_begins_` 本身不判，直接调它需要调用方自己保证。

**误解四：以为 `prefix_matching_enabled=false` 会报错。** 它只是让 `lookup_begins` 返回 `None`，`suggest_words` 跳过前缀分支；若纠错也关了，`suggest_words` 返回 `None`（空结果），不是错误。

**误解五：以为返回的分数是匹配度。** `lookup_begins` 的分数是 `original_word_len.abs_diff(word.len())`，即长度差的绝对值，不是编辑距离也不是 BM25；`lookup_typos` 的分数是 `typo_factor`（同一轮所有词同分），源码注释说明因为不重复插入，逐轮增大 typo_factor 才能区分。

**误解六：以为 FST 的 `search` 会全表扫描。** `fst::Set::search(automaton)` 在状态图上按自动机做乘积遍历，只沿被接受的字节分支前进；`into_stream()` 是惰性的，不消费不推进。

**误解七：以为 `regex_escape` 可以省略。** 前缀里的 `+`、`*`、`.`、`(` 等会被正则解释成元字符；不转义会导致编译失败或语义错误，例如 `c++` 必须转成 `c\+\+`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `core/src/store/fst/mod.rs` | `lookup_begins_` | 拼受限正则、编译自动机、返回 FST 流 |
| `core/src/store/fst/mod.rs` | `lookup_begins` | 词长与开关检查、包装流并算长度差分数 |
| `core/src/store/fst/mod.rs` | `suggest_words` | 前缀与纠错两路合并、IndexMap 去重与 limit |
| `core/src/store/fst/mod.rs` | `FstStreamIterator` / `FstStoreActionConfig` | 字节流转 String 与 prefix/fuzzy 开关 |
| `core/src/lexer/ranges.rs` | `LexerRegexRange` / `LexerRange` / `write_to` | 语种区间选择与正则字符类写出 |
| `core/src/lexer/ranges.rs` | `RANGE_LATIN` / `RANGE_MANDARIN` / `RANGE_CYRILLIC` / `RANGE_HIRAGANA` | 各语种 Unicode 区间常量 |

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`core/src/store/fst/mod.rs` 与 `core/src/lexer/ranges.rs`。
- [fst crate 的 Automaton 与 Regex 搜索](https://docs.rs/fst/latest/fst/automaton/index.html)：`fst::Automaton`、`fst::Set::search` 与 `Stream` 的语义。
- [fst-regex crate](https://docs.rs/fst-regex/latest/fst_regex/)：`Regex` 自动机的构造与匹配。
- [whatlang crate](https://docs.rs/whatlang/latest/whatlang/)：`detect_script` 的脚本检测接口。

## 与主核 / AI 的关系

主核（`engine/db/`）的全文索引若要做前缀补全，同样面对「不可变字典 + 前缀查询」的问题：B-tree 可以按区间扫描，FST 则靠自动机在压缩状态图上剪枝。Sonic 的做法给出一个通用经验：**把「任意后缀」从通配符收窄成有界字符类**，让自动机在遍历时尽早剪枝；这在任何基于自动机的索引（FST、trie、DFA）上都成立，前提是能低成本估计后续字符的合理范围。

对 AI 工程有三条启示。其一，**补全与纠错是两种不同自动机**，不要用一个模糊匹配参数同时模拟两者；`suggest_words` 先前缀后纠错、共享去重表与 limit，是清晰的组合方式。其二，**配置开关要落在能短路整条路径的位置**：`prefix_matching_enabled` 在 `lookup_begins` 入口直接返回 `None`，而不是在 FST 遍历里逐节点判断。其三，**返回惰性流而不是全量列表**，调用方按 limit 提前停止，候选集再大也不会先物化再截断；配合显式长度上限（40 字节）避免病态输入。
