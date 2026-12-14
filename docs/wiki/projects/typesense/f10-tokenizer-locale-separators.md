---
project: typesense
feature: tokenizer-locale-separators
title: 多 locale 分词与分隔符策略：字符流三态、ICU 断词与位置下标
page_type: feature
schema_version: 2
refs:
  - path: include/tokenizer.h
    symbols: [Tokenizer, get_stream_mode, INDEX, SEPARATE, SKIP, index_symbols, separator_symbols, is_cyrillic, is_ascii_char, nfkd, transliterator]
  - path: src/tokenizer.cpp
    symbols: [Tokenizer, init, next, tokenize, is_cyrillic, iconv]
  - path: include/japanese_localizer.h
    symbols: [JapaneseLocalizer, get_instance, normalize]
  - path: src/japanese_localizer.cpp
    symbols: [normalize, init, kakasi_do]
  - path: test/tokenizer_test.cpp
    symbols: [ShouldTokenizeNormalizeDifferentStrings, ShouldTokenizeTextWithCustomSpecialChars, ShouldTokenizeChineseText, ShouldTokenizeLocaleText]
---

# 多 locale 分词与分隔符策略：字符流三态、ICU 断词与位置下标

## 先讲个场景

同一个搜索框，用户可能输入英文 `Michael Jordan`、中文 `愛並不會因時間而`、日文 `退屈`、俄文或韩文。英文靠空格切词就行；中文没有空格，需要按词切分，繁体还要先转简体；日文汉字和假名混排，要先按读音转成假名才能切；西里尔文要转写成拉丁字母才能和用户输入对齐。更麻烦的是业务字段：邮箱 `foo@example.com`、连字符货号 `ABC-123`、URL——哪些符号算词内字符、哪些算分隔符，取决于字段配置，不能写死。

Typesense 把这些问题收进一个 `Tokenizer` 类：构造时接收 `locale`、`symbols_to_index`、`token_separators`、`normalize`、`no_op` 五个开关；`next()` 按 locale 走两条截然不同的路径——非 ICU 路径（locale 为空或 en）用字符流三态机逐字节切词，ICU 路径（zh/ja/ko/西里尔等）先做 locale 特定的归一化，再用 ICU `BreakIterator` 按词断。每条路径都同时产出 token 文本与它在原文里的 `start_index`/`end_index`，供高亮和邻近度打分使用。

这一页把分词器从构造期的字符表、`get_stream_mode` 的三态判定、各 locale 的归一化分支、到位置下标的产出逐层拆开，回答三个问题：为什么三态机把 `INDEX` 判在 `SEPARATE` 之前、locale 参数到底改变了什么、以及位置信息为什么必须和 token 一起产出。

## 一句话职责

`Tokenizer` 把一段输入文本切成有序 token 序列：非 ICU locale 走 `get_stream_mode` 的 INDEX/SEPARATE/SKIP 三态字符流，ICU locale 走「归一化文本 + `BreakIterator` 断词 + 丢弃标点」；同时用 `symbols_to_index`/`token_separators` 两张 256 项字符表决定哪些符号保留在词内、哪些当边界，并随 token 返回原文位置下标。

## 机制是什么

### 两条路径的分水岭

`next()` 首先看 `no_op`：为真时把整段文本当一个 token 返回，不做任何切分。然后判断 `!locale.empty() && locale != "en"`——成立就走 ICU 路径，否则走字节路径。所以 `-` 这类符号配置只影响字节路径；ICU 路径里标点由一段显式判断（`token == " "`/`,`/`.`/`!`/`?` 等）丢弃，不走字符表。理解这条分水岭，才知道为什么中文场景下配 `token_separators` 不会有预期效果。

### 字节路径的三态机

`get_stream_mode(char c)` 返回三态：`INDEX`——`std::isalnum(c)` 或 `index_symbols[c] == 1`，字符属于当前词；`SEPARATE`——空格、换行或 `separator_symbols[c] == 1`，当前词到此结束；`SKIP`——其余字符直接跳过。判定顺序很关键：`INDEX` 先判，所以一个字符若同时出现在两张表里，会被当词内字符而非分隔符。构造时把 `symbols_to_index` 逐字符写进 `index_symbols[256]=1`、`separators` 写进 `separator_symbols[256]=1`，两张表覆盖全部 256 个字节值。

### INDEX 态的归一化累积

字节路径逐字节读：三态为 INDEX 时，若累积缓冲 `out` 为空就记下 `start_index = i`，然后把字符（经 `std::tolower` 小写化，若 `normalize` 为真）追加到 `out`；SEPARATE 时若 `out` 非空就吐出 token、`end_index = i-1`、清空缓冲；SKIP 时直接 `i++`。非 ASCII 字节走另一段：把连续的多字节序列收进 `inbuf`，用 `iconv("ASCII//TRANSLIT", "UTF-8")` 尝试转写——成功时只保留字母数字（并小写化），失败（`EILSEQ`）就保留原始字节。这段让 `à`→`a`、`½¥`→`12yen`，同时让中文汉字这类无法转写的字符原样保留。

### ICU 路径的归一化前置

`init()` 在构造期按 locale 准备归一化器：`zh` 用 ICU `Transliterator("Traditional-Simplified")` 做繁转简；`ja` 调用 `JapaneseLocalizer::get_instance().normalize(input)`，它内部用 kakasi 把汉字/片假名转成平假名；西里尔 locale（el/ru/sr/uk/be）建 `Transliterator("Any-Latin; Latin-ASCII")`；`ko` 不预处理原文，但在 `next()` 里对每个 token 用 `nfkd`（NFKD 归一化器）处理。随后凡 `locale` 非空且非 en，都用 `icu::BreakIterator::createWordInstance(icu_locale)` 建断词器，对归一化后的 `unicode_text` 断词。`BreakIterator` 只创建一次，`init()` 可被安全重复调用而不泄漏。

### 位置下标随 token 一起产出

ICU 路径下每个被接受的 token 都带 `start_index = utf8_start_index`、`end_index = utf8_start_index + token.size() - 1`，然后 `utf8_start_index = end_index + 1`。字节路径下 INDEX 首字符记 `start_index`，SEPARATE 时记 `end_index`。这些下标是**归一化后文本**里的字节偏移，不是原始输入——繁转简、假名化后会变。下标供上层高亮命中片段、以及邻近度打分算两个词的距离使用；没有它，高亮只能整字段标色。

### 两条路径的生命周期与资源归属

`Tokenizer` 的资源分三处：字节路径的 `iconv_t cd` 在构造时 `iconv_open("ASCII//TRANSLIT", "UTF-8")`，析构 `iconv_close`；ICU 路径的 `bi`、`transliterator` 析构时 delete，但 `nfkd` 是 `getNFKDInstance` 返回的共享单例，不可删；`normalized_text` 由 `init()` 每次 malloc、开头先 free 旧值，析构再 free 一次。两条路径的游标也互不干扰：字节路径用单个 `i` 递增，ICU 路径用 `start_pos`/`end_pos`（UTF-16 下标）配合 `utf8_start_index`（UTF-8 字节下标）双计数——因为 `BreakIterator` 给的是 UTF-16 边界，而上层高亮要的是 UTF-8 字节偏移，两者必须分别记账。

### 上层谁把配置喂进来

`Tokenizer` 自己不决定配置，它由 `Collection`/`Index` 从 schema 取值传入：`Collection` 构造时把 `symbols_to_index`、`token_separators` 从 `std::vector<std::string>` 转成 `std::vector<char>` 存为成员，`collection_manager.cpp` 从集合元数据的 `COLLECTION_SYMBOLS_TO_INDEX`/`COLLECTION_SEPARATORS` 键读回。查询侧 `src/collection.cpp` 的 `tokenize_string_field`、facet 查询、filter 值切词都各自建 `Tokenizer(text, normalise, !field.is_string(), field.locale, symbols_to_index, token_separators)`——注意第三个参数 `no_op = !field.is_string()`：非字符串字段压根不切词，整段当一个 token 走 no_op 路径。这解释了为什么 numeric/bool 字段不需要分词，而字符串字段才享受 locale 与符号策略。

## 数据结构长什么样

### Tokenizer 的字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `text` | `std::string_view` | 当前输入（可能被归一化后指向 `normalized_text`） |
| `i` | `size_t` | 字节路径的当前读取位置 |
| `normalize` / `no_op` | `bool` | 是否转写小写 / 是否整段原样返回 |
| `INDEX`/`SEPARATE`/`SKIP` | `static size_t` | 三个流状态常量 0/1/2 |
| `index_symbols[256]` / `separator_symbols[256]` | `uint8_t` | 词内符号表 / 分隔符表 |
| `out` | `std::string` | 字节路径的当前 token 累积缓冲 |
| `locale` | `std::string` | 决定走哪条路径与哪种归一化 |
| `bi` | `icu::BreakIterator*` | ICU 断词器，按 locale 建一次 |
| `unicode_text` | `icu::UnicodeString` | 归一化后的 UTF-16 文本，供 `bi` 断词 |
| `nfkd` / `transliterator` | ICU 对象指针 | NFKD 归一化（ko）/ locale 转写（zh/西里尔） |
| `start_pos`/`end_pos`/`utf8_start_index` | `int32_t` | ICU 断词游标与 UTF-8 位置换算 |
| `normalized_text` | `char*` | 归一化后的文本缓冲，析构时 free |

字段分两组：字节路径用 `i`/`out`/两张字符表；ICU 路径用 `bi`/`unicode_text`/`nfkd`/`transliterator`。`locale` 决定哪组生效。两套游标（`i` 与 `start_pos`/`end_pos`）不会同时推进，因此不会互相干扰。`token_counter` 是唯一跨两条路径共享的计数器——每吐出一个有效 token 就自增，既是 `token_index` 的来源，也是 ICU 路径里跳过无效 token 时的推进依据。构造期的 `i(0)` 只初始化字节游标；ICU 游标由 `init()` 里 `bi->first()`/`bi->next()` 重置。

### 两张 256 项字符表

`index_symbols` 和 `separator_symbols` 都是 `uint8_t[256]`，构造时用 `uint8_t(c)` 做下标，覆盖所有可能字节值。默认值全 0，只有配置里列出的字符置 1。`get_stream_mode` 用 `index_symbols[uint8_t(c)] == 1` 判词内——注意必须转 `uint8_t`，否则负 `char` 会数组越界。表的语义是「逐字节」而非「逐 Unicode 字符」，所以多字节 UTF-8 字符不会被这两张表命中，而是走 iconv 分支。三态的判定顺序写在 `get_stream_mode` 里：`(isalnum(c) || index_symbols[c]==1)` 先判 INDEX，落空才判 `(c==' '||c=='\n'||separator_symbols[c]==1)` 的 SEPARATE，都不满足才是 SKIP。这种「词内优先、分隔符次之、其余丢弃」的顺序，让一个字符既是字母又有分隔符配置时按词内处理，配置冲突有确定结果。

### JapaneseLocalizer 的单例

`JapaneseLocalizer::get_instance()` 返回一个函数内静态实例，构造时调用 `init()`：`write_data_file` 把内嵌 base64 的 `kanwa_dict`、`itaji_dict` 解码写到 `/tmp/kanwa.data`、`/tmp/itaji.data`，设环境变量 `KANWADICTPATH`/`ITAIJIDICTPATH`，再用 `kakasi_getopt_argv({"./kakasi", "-JH", "-KH", "-s", "-iutf8", "-outf8"})` 初始化 kakasi。`normalize(text)` 直接调 `kakasi_do`。单例让字典只加载一次——每个文档都建一个 kakasi 实例会把初始化成本摊到每次分词上，完全不可接受。`-JH`/`-KH` 分别是汉字→平假名、片假名→平假名的开关，`-s` 让每个字符分开输出，这正是测试里 `退屈` 能被切成单个假名的前提。值得注意的是字典写到固定的 `/tmp` 路径且靠环境变量定位，这意味着同一进程里多实例会共享同一份字典文件——单例设计顺带避免了写冲突。

### 两张表与两条路径的分工边界

把字段表和路径选择放在一起看，配置的作用域就清楚了：`symbols_to_index` 与 `token_separators` 只在字节路径生效，决定 `get_stream_mode` 的三态；`locale` 决定走哪条路径以及用哪种 ICU 归一化；`normalize` 在字节路径控制小写与 iconv 转写、在 ICU 路径控制西里尔 transliterator 是否启用、对 ja 的假名化毫无影响。四个参数各管一层，互不越界。上层 `Collection` 把这张配置表从 schema 一路传到每次 `Tokenizer` 构造，查询与索引两端用同一份配置，才能保证「写入时切出的 token」和「查询时切出的 token」落在同一个词表上——这是分词配置最重要的不变量：两端配置不一致，召回就会静默丢失。

<figure class="wiki-viz" data-viz="typesense-tokenizer-symbol-tables" data-kind="struct-layout" data-title="symbols_to_index 与 token_separators 两张字符表：哪些符号保留在词内、哪些当边界"></figure>

## 怎么实现的

### 第一步：构造期填表并建归一化器

构造函数初始化 `i(0)`、`normalize`、`no_op`、`locale`，然后遍历 `symbols_to_index` 把每个字符对应的 `index_symbols[uint8_t(c)]` 置 1，遍历 `separators` 把 `separator_symbols[uint8_t(c)]` 置 1；接着取 ICU NFKD 单例、打开 `iconv_t cd`，最后调 `init(input)`。`NFKD` 是 `Normalizer2::getNFKDInstance` 返回的不可删单例，析构时不释放。

### 第二步：init 的 locale 预处理

`zh` 分支懒建 `Transliterator("Traditional-Simplified")`，失败就退回原文；成功就把 `UnicodeString` 转写后用 `toUTF8String` 写进 `malloc` 的 `normalized_text`，让 `text` 指向它。`ja` 分支调 `JapaneseLocalizer::normalize(input)`（kakasi 转平假名）。西里尔分支建 `Transliterator("Any-Latin; Latin-ASCII")` 但只保留原文，`next()` 里才对每个 token 转写。`init()` 开头会先 `free(normalized_text)` 并置空，保证重复调用不泄漏。

### 第三步：no_op 的短路

`next()` 第一件事：`if(no_op)` 时若 `i == text.size()` 返回 false，否则把整段 `text` 赋给 token、`start_index = 0`、`end_index = text.size()-1`、`i = text.size()`，一次返回后结束。这给「整字段精确匹配」场景用——不切词、不转写、位置覆盖全文。

### 第四步：ICU 路径的断词循环

`while (end_pos != BreakIterator::DONE)`：先取 `unicode_text.tempSubStringBetween(start_pos, end_pos)` 转成 UTF-8 token。按 locale 分支处理：`ko` 用 `nfkd->normalize`；西里尔且 `normalize` 为真用 transliterator 转写；其余直接取子串。然后过滤：标点（`" "`/`,`/`.`/`!`/`?`）丢弃；ASCII 起始符号（`!isalnum(token[0]) && is_ascii_char(token[0])`）丢弃；`ko` 的 `·`、`zh` 的 `，`/`─`/`。` 也丢弃。保留时若首字符是 ASCII 字母数字就整体 `std::tolower`，赋 `token_index = token_counter++`，写四个下标，然后推进 `start_pos = end_pos`、`end_pos = bi->next()`，找到 token 才返回 true。

### 第五步：字节路径的 INDEX 累积

非 ICU 时 `while(i < text.size())`：`is_ascii_char(c)` 为真就调 `get_stream_mode`。SKIP 直接 `i++`；SEPARATE 时若 `out` 非空则吐 token、`end_index = i-1`、`i++`、返回 true，若 `out` 空则只 `i++`（连续分隔符被合并）；INDEX 时若 `out` 空记 `start_index = i`，按 `normalize` 决定是否小写追加，`i++`。注意 SEPARATE 分支吐 token 后不清 `start_index`——它只在下一次 INDEX 首字符时重设。

### 第六步：非 ASCII 字节的 iconv 转写

`is_ascii_char` 为假时，把从 `text[i]` 开始的最多 4 个后续字节（`(text[i] & 0xC0) == 0x80` 表示续字节）收进 `inbuf`，`normalize` 为假就直接 `out += inbuf` 继续；为真则 `iconv(cd, ...)` 转写。若 `errno == EILSEQ`（无法表示为 ASCII），保留原始 `inbuf`；否则遍历 5 字节 `outbuf`，只保留 `!is_ascii_char(outbuf[j]) || std::isalnum(outbuf[j])` 的字符，ASCII 字母数字再小写化。这就解释了测试里 `Special ½¥ and ...` → `special`,`12yen`,`and` 的结果。

### 第七步：tokenize 的批量包装

`tokenize(vector<string>&)` 反复调两参数 `next(token, token_index)` 直到 false，把 token 收进数组。`tokenize(string& token)` 先 `init(token)` 再调一次 `next`。两参数 `next` 只是把 `start_index`/`end_index` 填成局部默认值后转调四参数版本——调用方若不关心位置，就不用碰那两个参数。`is_cyrillic(locale)` 用 `locale == "el" || "ru" || "sr" || "uk" || "be"` 判断，是 `init()` 和 `next()` 共用的谓词。

## 一次操作里数据怎么变

以默认 locale、`normalize=true`、无自定义字符表，输入 `Michael Jordan:\nWelcome, everybody. Welcome!` 为例。

| 步骤 | 读取字符 | 流状态 | `out` 变化 | 动作 |
|---|---|---|---|---|
| 1 | `M` | INDEX | 空→记 `start_index=0`，`out="m"` | 继续 |
| 2 | `ichael` | INDEX | `out="michael"` | 继续 |
| 3 | 空格 | SEPARATE | 吐 token | 返回 `michael`，`end_index=5` |
| 4 | `Jordan` | INDEX | `out="jordan"` | 继续 |
| 5 | `:` | SKIP | 不变 | `i++`，冒号被丢 |
| 6 | 空格 | SEPARATE | 吐 token | 返回 `jordan`，`end_index=11` |
| 7 | `\n` | SEPARATE | `out` 为空 | 只 `i++`，空 token 不产生 |
| 8 | `Welcome` | INDEX | `out="welcome"` | 继续 |
| 9 | `,` | SKIP | 不变 | 逗号被丢 |
| 10 | 空格 | SEPARATE | 吐 token | 返回 `welcome` |

最终得到 `[michael, jordan, welcome, everybody, welcome]`，与 `ShouldTokenizeNormalizeDifferentStrings` 断言一致。注意冒号、逗号被 SKIP 而句号/感叹号在输入末尾只是恰好没有后续字符——它们同样会被 SKIP，不会单独成词。测试还断言第二个 `welcome` 的 `token_index` 是 4，尽管它在原文里出现在第 5 个词的位置——索引号只对「被接受的 token」计数，被丢弃的标点不占位。另一个用例 `Michael Jordan:\n\nWelcome...` 里，连续两个换行都触发 SEPARATE，但第二个因 `out` 已空不吐 token，所以结果仍是五个词而非六个——连续分隔符被合并，不会产生空 token。

### 小写与归一化开关

`normalize=true` 时，ASCII 字母通过 `std::tolower` 变成小写，非 ASCII 字节经 iconv 转写后也只对字母数字保留并小写化；这就是 `Mise` → `mise`、`à` → `a` 的来源。`normalize=false` 时字节路径既不小写也不转写，输入 `Mise  à,  jour.` 得到 `[Mise, à, jour]`（`ShouldTokenizeNormalizeUnicodeStrings` 断言）——注意 `à` 此时作为非 ASCII 字节序列原样进 `out`，逗号被 SKIP。两个开关组合起来提供四档行为：切词+归一（默认）、切词+原样（normalize=false）、不切+原样（no_op=true）、以及 ICU locale 下各自独立的归一化策略。

### 自定义符号如何改变三态

输入 `and -some -more`，不配字符表时 `-` 是 SKIP，结果是 `[and, some, more]`；构造时传 `symbols_to_index={'-'}` 后 `index_symbols['-']=1`，`-` 变成 INDEX，结果是 `[and, -some, -more]`（`ShouldTokenizeTextWithCustomSpecialChars` 断言）。原因是 `get_stream_mode` 先判 INDEX：空格触发 SEPARATE 吐出 `and`，随后 `-` 因 INDEX 成为新词首字符，`some` 继续累积，下一个空格吐出 `-some`。若把同一字符同时配进 `symbols_to_index` 和 `separators`，INDEX 优先——这是三态顺序的直接后果。

### ja locale 的分词差异

同一句 `退屈`：

| locale | 归一化 | 断词方式 | 结果 |
|---|---|---|---|
| 默认（空） | 无（iconv 转写失败保留原字节） | 字节路径：非 ASCII 字节流入 `out` | `[退屈]` 整段一个 token |
| `ja` | kakasi 转成平假名 `たいくつ` | ICU `BreakIterator("ja")` | `[た, いくつ]` |

测试 `ShouldTokenizeLocaleText` 断言 `退屈` 在 ja 下切成 `た`/`いくつ`。差异来自两处：kakasi 先把汉字按读音转成假名，ICU 再按日文词边界切；默认 locale 下整段汉字被当一个非 ASCII 连续字节流收进 `out`，直到输入结束才一次性吐出。这就是 locale 参数影响召回的实证——同一句原文，配 ja 能命中 `た`/`いくつ` 的文档，不配则只能命中整段 `退屈`。

<figure class="wiki-viz" data-viz="typesense-tokenizer-locale-state-diff" data-kind="state-diff" data-title="开启/关闭 ja locale 后同一句日文的分词：假名化与 ICU 断词如何改变召回"></figure>

### 位置下标在字节路径的三步

仍以 `a:bc de` 为例，把 `next()` 的游标推进拆开看：读 `a`（INDEX，`start_index=0`，`out="a"`）→读 `:`（SKIP，`i++`）→读 `bc`（INDEX，`out="abc"`）→读空格（SEPARATE，吐出 `abc`，`end_index=3`，`token_index=0`，`out` 清空）→读 `de`（INDEX，`start_index=5`，循环结束由循环外吐出 `de`，`end_index=6`，`token_index=1`）。两个 token 的位置分别是 `[0,3]` 与 `[5,6]`，冒号与空格都不在任何 token 内。若同一位置有连续多个空格，第一个触发吐词、后续因 `out` 为空只 `i++`，不会产生空 token。

<figure class="wiki-viz" data-viz="typesense-tokenize-position-steps" data-kind="step-machine" data-title="一次 tokenize 返回 token 与 start/end 下标：位置信息随 token 一起产出"></figure>

## 关键取舍

### 取舍一：字节三态机 vs 全 Unicode 表

字节路径用 256 项表 + iconv，跑得快且不依赖 ICU 字典；代价是对中文、日文这类无空格语言切词质量差，需要 locale 兜底。`locale` 为空或 en 时才走它，是对「英文为主」场景的优化。

### 取舍二：ICU 断词 vs 自写切分

`BreakIterator` 按词典断词，质量高、支持多语言；代价是初始化成本和 `UnicodeString` 转换开销。`bi` 只建一次、`init()` 可重复调用，把成本摊到实例生命周期。

### 取舍三：INDEX 优先于 SEPARATE

同一字符配进两张表时按词内处理，配置冲突时偏向「不切」；这让邮箱、货号这类含符号的标识能保住完整性，代价是用户若真想用该符号切词，就别把它加进 `symbols_to_index`。

### 取舍四：位置基于归一化文本

用归一化后文本的字节偏移而非原文偏移，让高亮和打分直接对应被索引的 token；代价是原文含繁体字或假名时，调用方拿到的下标不能直接切原始字符串——要做反归一化映射才能定位原文片段。

## 边界与常见误解

**误解一：以为 `token_separators` 对所有 locale 都生效。** 它只填 `separator_symbols[256]`，只被字节路径的 `get_stream_mode` 读取；ICU 路径里标点由 `next()` 里的显式字符串判断丢弃，不走字符表。

**误解二：以为 `no_op=true` 还会小写化和切词。** 它直接把整段原文当唯一 token 返回，位置覆盖 `[0, size-1]`，不做任何归一化，也不产生第二个 token。

**误解三：以为 `normalize` 参数控制日文假名化。** 日文假名化由 `init()` 里 `locale == "ja"` 的 `JapaneseLocalizer::normalize`（kakasi）完成，与 `normalize` 无关；`normalize` 只控制字节路径的小写/iconv 转写和西里尔文的 transliterator 是否启用。

**误解四：以为位置下标能直接切原文。** 下标是归一化后文本的 UTF-8 字节偏移；zh 繁转简、ja 假名化后长度会变，用这些下标切原始输入会错位。

**误解五：以为 ICU 路径也逐字节走 `get_stream_mode`。** 两条路径互斥：ICU 路径由 `BreakIterator` 给边界，`get_stream_mode` 完全不参与；三态机只服务 locale 为空或 en 的字节路径。

**误解六：以为每个文档都会重新加载 kakasi 字典。** `JapaneseLocalizer` 是函数内静态单例，构造期加载一次字典、初始化一次 kakasi，`normalize()` 被所有 ja 分词复用。字典写到固定 `/tmp` 路径并靠环境变量定位，进程内共享一份。

**误解七：以为 `token_index` 等于 token 在原文里的序号。** `token_index = token_counter++` 只数「被接受的 token」，被 SKIP 或 ICU 过滤掉的标点不计入；位置下标 `start_index`/`end_index` 才是原文偏移。两者用途不同：前者是 token 数组的逻辑序号，后者用于高亮定位。

**误解八：以为西里尔 locale 在 init() 里就把文本转成拉丁。** 西里尔分支只建 transliterator 并保留原文，真正的转写发生在 `next()` 里、且只在 `normalize` 为真时对每个断出的 token 执行。若 `normalize=false`，西里尔 token 保持原文形态。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/tokenizer.h` | `Tokenizer`、`get_stream_mode` | 字段布局与 INDEX/SEPARATE/SKIP 判定 |
| `include/tokenizer.h` | `index_symbols`、`separator_symbols` | 两张 256 项字符表 |
| `include/tokenizer.h` | `is_cyrillic`、`is_ascii_char` | locale 判定与 ASCII 续字节识别 |
| `src/tokenizer.cpp` | `Tokenizer`、`init` | 填表与 locale 归一化器准备 |
| `src/tokenizer.cpp` | `next`、`tokenize` | 两条切词路径与位置产出 |
| `include/japanese_localizer.h` | `JapaneseLocalizer`、`get_instance` | kakasi 单例门面 |
| `src/japanese_localizer.cpp` | `normalize`、`init`、`kakasi_do` | 日文假名化实现 |
| `test/tokenizer_test.cpp` | `ShouldTokenizeNormalizeDifferentStrings` 等 | 三态、自定义符号、中文与 locale 行为断言 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`Tokenizer`、`JapaneseLocalizer` 全部符号出处。
- [ICU BreakIterator](https://unicode-org.github.io/icu/userguide/boundaryanalysis/)：按 locale 做词边界分析的官方指南。
- [Unicode 归一化形式 NFKD](https://unicode.org/reports/tr15/)：韩文 `nfkd` 归一化对应的标准。
- [Kakasi 日文转写工具](https://github.com/nkf72/kakasi)：日文汉字/假名转平假名，对应 `JapaneseLocalizer`。
- [Typesense 文档：token_separators 与 symbols_to_index](https://typesense.org/docs/guide/search-precisionsCustomizations.html)：字符表配置的用户侧语义。

## 与主核 / AI 的关系

主核（`engine/db/`）的文本索引多按空白或固定分隔符切词；Typesense 把 locale 与符号策略做成构造期参数，让同一套分词器服务多语言与异构字段。五条工程启示：

1. **分词策略要可注入。** `locale` 与两张字符表从构造参数进入，调用方（Collection/Index）按 schema 配置，不写死在分词器里；给 agent 设计文本处理组件时同样要把语言与标点策略外置。
2. **快慢路径按场景分流。** 英文走轻量字节三态机，CJK/西里尔走 ICU；多数查询快，特殊语言准。别用一套最重的方案覆盖所有输入。
3. **昂贵资源做单例。** kakasi 字典与 ICU 断词器都只初始化一次，否则每次分词都要付加载成本。
4. **配置冲突要有确定优先级。** INDEX 先于 SEPARATE，让「同一字符既算词内又算分隔符」有稳定结果，而不是依赖遍历顺序。
5. **位置信息跟 token 一起产出。** 高亮与邻近度都依赖下标，若事后反推就得重新扫描文本；在切词时顺手记下 `start_index`/`end_index` 是更省的架构。
