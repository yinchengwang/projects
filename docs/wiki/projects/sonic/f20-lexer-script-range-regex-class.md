---
project: sonic
feature: lexer-script-range-regex-class
title: "把「这段文本是什么文字」变成一串码位区间：二十六个分支、四段汉字区间，以及一次正则字符类的拼装"
page_type: feature
schema_version: 2
refs:
  - path: core/src/lexer/ranges.rs
    symbols: [LexerRange, LexerRegexRange, RANGE_LATIN, RANGE_CYRILLIC, RANGE_ARABIC, RANGE_ARMENIAN, RANGE_DEVANAGARI, RANGE_HIRAGANA, RANGE_KATAKANA, RANGE_ETHIOPIC, RANGE_HEBREW, RANGE_BENGALI, RANGE_GEORGIAN, RANGE_MANDARIN, RANGE_HANGUL, RANGE_GREEK, RANGE_KANNADA, RANGE_TAMIL, RANGE_THAI, RANGE_GUJARATI, RANGE_GURMUKHI, RANGE_TELUGU, RANGE_MALAYALAM, RANGE_ORIYA, RANGE_MYANMAR, RANGE_SINHALA, RANGE_KHMER, from, write_to]
  - path: core/src/executor/flushc.rs
    symbols: [flushc]
  - path: core/src/executor/list.rs
    symbols: [list]
---

# 把「这段文本是什么文字」变成一串码位区间：二十六个分支、四段汉字区间，以及一次正则字符类的拼装

## 先讲个场景

分词器要按「这段文本用的是哪种文字」决定切分规则。判定文字本身有成熟做法——交给一个语言检测库；但**判定结果不能直接用**：下游要的是一组「合法的码位范围」，用它们拼成一个正则表达式，去校验或匹配词。

难点在三处：判定库返回的是枚举值（二十多种文字），要把每个枚举值映到一张区间表；一种文字往往不止一段连续码位（汉字横跨四个区块）；而最终产物是一个**正则字符类字符串**，需要在运行时拼出来。


具体到实现，需要回答四个问题：判定结果是什么形状、每种文字对应的码位范围从哪里来、这些范围怎么变成一个可用的正则、以及判定失败时怎么办。这一段代码对四个问题各给了一个明确答案，而四个答案之间的衔接方式决定了它的边界。
## 一句话职责

`LexerRange::from(text)` 调外部库判定文字，把所有能判出的枚举值映射到一张 `&'static [(char, char)]` 常量表；`LexerRegexRange::from(text)` 把结果包成一个可格式化的新类型；它的 `write_to` 把区间表**拼成 `[...]` 形式的正则字符类**，每段写成两个十六进制码位的转义。`Default` 实现把「没给」规约到拉丁区间。

## 机制是什么

### 判定只做一次，结果是一张静态表的引用

`from` 的实现是 `detect_script(text).map(|script| match script { ... })`——**先判定，再在闭包里 match**。二十六个分支各自返回一个常量引用，没有一个分支是自己造表。

这条写法的收益是：**表在编译期就已经是静态数据，运行期只搬一个指针**。代价是全表都必须硬编码在源码里（下面会看到它们确实全是大写的 Unicode 区间常量）。

`detect_script` 返回 `Option<Script>`：判不出时是 `None`，于是 `map` 不执行，`from` 返回 `None`。**「判不出」不是一个错误，而是「没有区间」**——调用方必须自己决定接下来怎么办。

<figure class="wiki-viz" data-viz="sonic-f20-lexer-script-range-table" data-kind="layer-graph" data-title="判定、查表与写出正则的三步"></figure>

### 一种文字的区间可以有多段

看汉字的表：

```
const RANGE_MANDARIN: &[(char, char)] = &[
    ('\u{4E00}', '\u{9FFF}'),
    ('\u{3400}', '\u{4DBF}'),
    ('\u{20000}', '\u{2A6DF}'),
    ('\u{2A700}', '\u{2CEAF}'),
];
```

四段：基本区（4E00–9FFF）、扩展 A（3400–4DBF）、扩展 B（20000–2A6DF）、扩展 C（2A700–2CEAF）。**注意第四段的起点 2A700 与第三段的终点 2A6DF 之间有一段空隙**——那不是遗漏，而是这两个区块在 Unicode 里本来就不连续。

再看日文：平假名一段、片假名两段（`30A0–30FF` 与 `31F0–31FF`）。埃塞俄比亚文两段、阿拉伯文两段、格鲁吉亚文两段、谚文两段、希腊文两段、高棉文两段。**「一种文字多段」在这张表里是常态而不是例外。**

拉丁的表只有一段：`0000–024F`。这一段**从 0 开始**——于是它把 ASCII 控制字符也包含了进去。这条选择意味着「拉丁文字的正则字符类会接受所有 ASCII，包括不可打印的那些」。

<figure class="wiki-viz" data-viz="sonic-f20-lexer-range-multisegment" data-kind="matrix-grid" data-title="一张表可以有多段：汉字四段、拉丁一段从零起"></figure>


三个机制的关系是串联的：判定给出枚举值、映射把枚举值换成表的引用、写出把表换成正则文本。**任何一环「拿不到东西」都会以 `Option` 的形式向上传递**——判定失败、或写出时格式化失败。

值得注意的是判定库返回的是「文字」而不是「语言」：`Latin` 不等于英语，`Mandarin` 也不等于中文。**文字（script）是码位的属性，语言是使用者的属性**——这段代码依赖的正是前者，所以它对「同一段文字写不同语言」的文本给出同一张表。
## 数据结构长什么样

### 两个新类型、二十六张常量表

| 名称 | 形态 | 说明 |
|---|---|---|
| `LexerRange` | 空结构体，只有关联函数 | 命名空间式的容器 |
| `LexerRegexRange` | 元组结构体包 `&'static [(char, char)]`，派生 `PartialEq, Debug` | 可格式化 |
| `RANGE_*` | 26 个 `&'static [(char, char)]` | 每种文字一到四段 |
| `from(text)` | `Option<&'static [(char, char)]>` | 判定 + 查表 |
| `write_to(formatter)` | `Result<(), fmt::Error>` | 拼正则字符类 |

`LexerRegexRange` 是**元组结构体**（`pub struct LexerRegexRange(&'static [(char, char)])`），字段没有名字也没有 `pub`。于是外部只能通过 `from` 造它、通过 `write_to` 用它，**不能取出里面的表**。

`LexerRange` 本身是个**没有字段的空结构**，只提供 `pub(super) fn from`——`pub(super)` 而不是 `pub`，意味着它只对父模块可见。**这是「把命名空间伪装成类型」的常见手法：给一组自由函数加个类型前缀，控制可见性。**

`LexerRegexRange` 派生了 `PartialEq` 与 `Debug`，于是两张表可以用 `assert_eq!` 比对——测试里正是这么做的（`LexerRegexRange::from("fox") == LexerRegexRange(RANGE_LATIN)`）。

<figure class="wiki-viz" data-viz="sonic-f20-lexer-regex-write" data-kind="flow-chart" data-title="write_to 的三步：开方括号、逐段写转义、闭方括号"></figure>


### 为什么表是常量而不是函数

`RANGE_*` 全部是 `const` 而不是返回 `Vec` 的函数。这条选择让「一张表就是一个值」：需要时可以整表比对（`assert_eq!(LexerRange::from("fox"), Some(RANGE_LATIN))`），也可以把整表作为一个字段传给下游。

若写成函数，每次调用都会造一份新表，比对就得逐元素比而失去了「同一个引用」这条更强的性质。代价是表的内容在编译期固定，无法按文本裁剪。

### 区间用闭区间对而不是长度

每段写成 `(起点, 终点)` 两个字符，而不是「起点加长度」。闭区间对的读法与 Unicode 区块表的写法一致——区块表本身就写成「起–止」，抄过来不需要转换。

代价是求长度时要 `终点 as u32 - 起点 as u32 + 1`，这个 `+1` 是最容易漏的地方。收益是**源码里的数字可以直接与 Unicode 图表对照**，维护时少一次心算。

### 元组结构体的字段不可见

`LexerRegexRange` 的唯一字段既没有名字也没有 `pub`，于是「从外面看，这个类型只知道它内部有一张表」——但拿不到那张表。这条封闭让 `write_to` 成为唯一的使用方式，也让 `PartialEq` 的比较发生在内部引用上而不是内容上（两张表相等当且仅当是同一个静态引用）。

`LexerRange` 这个空结构体的存在理由很单纯：Rust 没有「命名空间」的语法，一组自由函数只能放在模块里，而模块名不能像类型名那样被用作路径前缀调用。**造一个空结构体当容器，是给这组函数加前缀的标准做法**，代价只是多一个零大小的类型。
## 怎么实现的

### `write_to` 用两次写字符加一个循环

```
formatter.write_char('[')?;
for range in self.0 {
    write!(formatter, "\\x{{{:X}}}-\\x{{{:X}}}", range.0 as u32, range.1 as u32)?;
}
formatter.write_char(']')?;
```

三步：开括号、逐段写、闭括号。每段的格式是 `\x{起}-\\x{止}`，两个码位都用 `{:X}`（大写十六进制）。

**为什么用 `\x{...}` 而不是 `\u{...}`？** `\x{...}` 是正则引擎的码位转义写法，`\u{...}` 是 Rust 字符串字面量的写法。这里产出的是正则表达式文本，所以用前者。

参数类型是 `&mut W where W: fmt::Write`——**泛型而不是 `String`**。于是它可以写进任何实现了 `Write` 的东西：`String`、格式化包装器、甚至一个「只计数不落盘」的探针。

三个 `?` 都是 `fmt::Error` 的传播——格式化错误的唯一来源通常是底层写失败，这里不特殊处理。

<figure class="wiki-viz" data-viz="sonic-f20-lexer-flush-lock-order" data-kind="state-diff" data-title="同目录另外两个执行器：写锁覆盖整段、读锁防止图被换掉"></figure>

### 同一个执行器目录里两条对照：写锁覆盖整段、读锁挡住替换

同一份代码里另有两个执行器文件，与区间表一起构成本页的「锁纪律」对照。

`flushc` 的注释明确写了顺序上的教训：「不要在那里取 store，否则即使内部函数把它 drop 了，调用方仍持有一个引用」。于是它**先拿 KV 与 FST 的写锁，再调两侧的 erase**，两个 `_guard` 绑定到下划线变量只为让生命周期覆盖到函数末尾。

```rust
let _kv_write_guard = self.kv_pool.lock_write_access();
let _fst_write_guard = self.fst_pool.lock_write_access();
```

两把锁的获取顺序是 KV 在前、FST 在后，`match` 的两臂也是同一顺序——**加锁顺序与解构顺序一致，避免「A 等 B 而 B 等 A」**。

配对结果里用的是 `(Ok(erase_count), Ok(_)) => Ok(erase_count)`，第二个 `Ok` 的值被丢弃（`_`），因为**计数只来自 KV 侧**。其余任意组合都返回 `Err(())`——这是一个「要么全成、要么全错」的粗粒度结果，不区分哪一侧失败。

`list` 的注释说：「取图访问读锁并在上下文中持有它，防止图在使用期间被擦除」。实现是 `let _fst_read_guard = self.fst_pool.lock_read_access();` 之后 `acquire`，成功就 `list_words(limit, offset)` 并直接 `return`，失败落 `Err(())`。

两个函数的对比很清晰：**写路径要挡住所有读者、读路径只挡住写者**。写路径拿到的是写守卫（独占），读路径拿到的是读守卫（可共享）——这与 `RwLock` 的语义一一对应。


三个函数的实现都极短：`from` 是一个 `map` 加一个 26 分支的 `match`；`LexerRegexRange::from` 是一行 `map`；`write_to` 是三行加一个循环。**短是因为所有判断都已经在数据里**——表就是答案，代码只是搬运。
## 一次操作里数据怎么变

设输入文本是 `"fox"`。`detect_script` 判出 `Latin`，match 落到 `Script::Latin => RANGE_LATIN`，于是 `LexerRange::from` 返回 `Some(&[('\u{0000}', '\u{024F}')])`。

用 `LexerRegexRange::from("fox")` 包一层，得到 `Some(LexerRegexRange(RANGE_LATIN))`——**与 `LexerRegexRange(RANGE_LATIN)` 直接构造的结果相等**，测试就靠这条 `PartialEq` 断言。

调 `write_to(&mut s)`：先写 `[`，循环一段写 `\x{0}-\x{24F}`，最后写 `]`。得到 `[\x{0}-\x{24F}]`。

再看汉字：判定为 `Mandarin`，表有四段，`write_to` 循环四次，得到 `[\x{4E00}-\x{9FFF}\x{3400}-\x{4DBF}\x{20000}-\x{2A6DF}\x{2A700}-\x{2CEAF}]`。**四段被直接拼在同一个方括号里，靠正则字符类的「并集」语义生效**。

再看一段判不出的文本（比如纯符号串）：`detect_script` 返回 `None`，`from` 返回 `None`，`LexerRegexRange::from` 也返回 `None`。**但 `Default` 会给出拉丁那段**——如果调用方用「无值时取默认」的方式，就退化成拉丁。

最后看 `flushc` 的一个失败路径：KV 侧 `erase` 返回 `Ok(n)` 而 FST 侧返回 `Err(())`，配对落到 `_ => Err(())`——`n` 被丢弃，调用方只知道「失败」，**不知道 KV 侧其实已经删掉了 n 条**。这是粗粒度结果的代价。


第五个场景是「相邻两段的空隙」：汉字扩展 B 段终于 `2A6DF`、扩展 C 段起于 `2A700`。中间这 33 个码位不属于任何一段，于是**任何一个落在这段空隙里的字符都不被汉字的字符类接受**。这不是漏洞，而是 Unicode 里确实存在的未分配区域。

同样的情况在片假名里也有一处：`30FF` 之后直接跳到 `31F0`。**多段表的段间空隙是真实存在的，写正则的人必须知道这一点。**

第六个场景是 `write_to` 写进一个会失败的写入器：泛型参数可以是任何 `Write`，包括那些在容量上限时会拒绝继续写的实现。此时第一个 `?` 就把 `fmt::Error` 抛回去，**已写出的部分留在缓冲区里、不再继续**。这条半完成状态由调用方负责处理，本函数不做回滚。

第七个场景是文本中混有多种文字：判定库给一个**主导**文字，不是每一段各自判定。于是「一段拉丁加一段汉字」的文本只会拿到其中一方的表，另一方被当作不属于该字符类。**判定是整段一次、不是分段进行**，这条限制来自判定库的接口形状，不是这份代码的选择。
## 关键取舍

- **判定交给外部库，映射留在这里。** 语言检测本身很复杂；代价是全表硬编码，随 Unicode 演进要手工维护。
- **表的类型是 `&'static` 引用。** 运行期零分配、只搬指针；代价是表不能按文本动态裁剪。
- **拉丁表从 `0000` 起。** 一行覆盖 ASCII 全部；代价是控制字符也进了字符类。
- **`write_to` 步进泛型写入器。** 可写进任何 `Write`；代价是每次 `write!` 都要走格式化。
- **`flushc` 的配对结果粗粒度。** 调用方拿到一个布尔式的成败；代价是不知道部分成功。


这五条取舍的共同点是把「不确定性」尽量推到调用方：判定失败返回空、可见性收到父模块、粗粒度结果不区分部分成功。每一处都让本地代码更简单，代价是调用方要知道自己拿到了什么。
## 边界与常见误解

- **判不出时 `from` 返回 `None`，不是默认表。** 默认只在 `Default` 实现里给出。
- **拉丁表包含控制字符。** 区间从 `0000` 起，ASCII 的所有不可打印字符都在里面。
- **一种文字可以有多段。** 段数在一到四之间，汉字是四段。
- **`LexerRange` 是空结构，可见性是 `pub(super)`。** 外部看不到它，只能通过 `LexerRegexRange`。
- **`flushc` 不区分哪一侧失败。** 配对只保留「全成则给计数，否则报错」。
- **写锁顺序在加锁与解构处一致。** KV 先、FST 后，两处都如此，避免死锁。

- **多段表的段间可能有空隙。** 汉字扩展 B 与扩展 C 之间、片假名两段之间都不连续，落在空隙的字符不被接受。
- **整表常量便于比对。** `const` 让两张表可以按值相等比较，而不是逐元素比。
- **区间是闭区间对，长度要自己加一。** 求长度必须写成终点减起点再加一。
- **`write_to` 中途失败会留下半成品。** 它把错误向上抛，已写出的部分不回滚。
- **`LexerRegexRange` 的相等是「同一个静态引用」。** 字段不可见且是引用，两个实例相等当且仅当指向同一张表。
- **判定是整段一次，不是分段进行。** 混排文本只得到主导文字的那张表。
- **空结构体只是命名容器。** 它没有字段，作用等同于给一组函数加前缀。
## 源码落点

- [二十六张区间表](/D:/opensource-repos/search/sonic/core/src/lexer/ranges.rs#L16-L49)：`RANGE_LATIN` 从 `\u{0000}` 起、汉字四段、片假名与埃塞俄比亚文各两段等。
- [判定与映射](/D:/opensource-repos/search/sonic/core/src/lexer/ranges.rs#L51-L83)：`detect_script(text).map(...)` 的 26 个分支、`Script::Mandarin => RANGE_MANDARIN`。
- [包一层与写出正则](/D:/opensource-repos/search/sonic/core/src/lexer/ranges.rs#L85-L105)：`LexerRegexRange::from` 的 `map(LexerRegexRange)`、`write_to` 的三步与 `\x{{{:X}}}` 的格式串。
- [`Default` 与测试](/D:/opensource-repos/search/sonic/core/src/lexer/ranges.rs#L107-L131)：默认取拉丁、三条 `LexerRange::from` 断言、一条 `LexerRegexRange` 相等断言。
- [`flushc` 的两把写锁与粗粒度配对](/D:/opensource-repos/search/sonic/core/src/executor/flushc.rs#L12-L29)：不取 store 的注释、先 KV 后 FST、`(Ok(n), Ok(_))` 只留计数。
- [`list` 的读锁与提前返回](/D:/opensource-repos/search/sonic/core/src/executor/list.rs#L12-L31)：`lock_read_access()` 的注释、`acquire` 成功即 `return list_words`、失败落 `Err(())`。

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`core/src/lexer/ranges.rs` 与 `core/src/executor/` 下的 `flushc.rs`、`list.rs`，本页所有符号的出处。
- [Unicode 字符区块表](https://www.unicode.org/charts/)：本页只用它确认「汉字基本区 4E00–9FFF、扩展 A 3400–4DBF、扩展 B 20000–2A6DF、扩展 C 2A700–2CEAF 这几个区块边界」这一事实。

## 与主核 / AI 的关系

这是「把分类问题外包、把映射留在本地」的一个具体做法：判定交给库、区间表硬编码、产物是运行期拼出的正则字符类。需要记住的三条边界是——判不出时返回空而不是默认、拉丁表含控制字符、以及一种文字可以有多段。把「判不出」当成「返回拉丁」会在符号串上做出错误的词法决策，而这个错误不会报错。
