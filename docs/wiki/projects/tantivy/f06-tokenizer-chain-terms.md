---
project: tantivy
feature: tokenizer-chain-terms
title: tokenizer 链把文本切成 term：切分、过滤与注册的三段式
page_type: feature
schema_version: 2
refs:
  - path: src/tokenizer/tokenizer.rs
    symbols: [TextAnalyzer, TextAnalyzerBuilder, BoxableTokenizer, filter, dynamic, build]
  - path: src/tokenizer/tokenizer_manager.rs
    symbols: [TokenizerManager, register, get, DEFAULT_TOKENIZER_NAME]
  - path: src/tokenizer/simple_tokenizer.rs
    symbols: [SimpleTokenizer, SimpleTokenStream, search_token_end]
  - path: src/tokenizer/raw_tokenizer.rs
    symbols: [RawTokenizer, RawTokenStream]
  - path: src/tokenizer/lower_caser.rs
    symbols: [LowerCaser, LowerCaserFilter, LowerCaserTokenStream]
  - path: src/tokenizer/stop_word_filter/mod.rs
    symbols: [StopWordFilter, StopWordFilterStream, predicate]
  - path: tokenizer-api/src/lib.rs
    symbols: [Token, Tokenizer, TokenStream, BoxTokenStream]
---

# tokenizer 链把文本切成 term：切分、过滤与注册的三段式

## 先讲个场景

你给一篇文档建索引，字段 `title` 声明成 text；查询时用户输入 `Hello`。你以为「文本字段就是存原字符串」，结果发现 `Hello, happy tax payer!` 在倒排索引里变成了四个词：`hello`、`happy`、`tax`、`payer`，全部小写且标点消失。而另一个字段 `status` 你只想精确匹配 `Active`，它却必须选 `raw` 分词器——否则 `Active` 会被小写成 `active`，用户写 `Active` 反而查不到。

更棘手的是两侧一致性：schema 里字段只存了一个 tokenizer 名字字符串，比如 `default` 或 `raw`。索引时按这个名字取出一条分析链把文本切成 term；查询时又按同一个名字取出分析链把查询词切成 term。**两侧只要名字对不上，或者注册的名字对应的链被改过，查询就会静默地查不到东西**——没有报错，只有空结果。

还有一个反直觉的点：分析链不是「把文本洗干净」，而是「把文本翻译成检索表示」。小写、去停用词、词干化都在改写这份表示，而高亮、片段生成、引用回原文却依赖另一份信息——token 的字节偏移。源码因此立下一条硬规矩：token filter 可以改文本、可以丢 token、可以调位置长度，但绝不能改 offset。理解这条分工，才不会以为「归一化后 term 和原文长得一样」。

这一页讲的是 tantivy 的 tokenizer 链怎么工作：`Tokenizer` 先切出 `Token` 流，`TokenFilter` 按顺序逐个改写这些 token，最终每条 token 的 `text` 成为倒排索引的 term。读完你会明白为什么 `TextAnalyzerBuilder::filter` 的类型会随每次调用变化，为什么 `LowerCaser` 改 `text` 却不能改 offset，以及为什么自定义分析器必须在建索引前就注册进 `TokenizerManager`。

## 一句话职责

`TokenizerManager` 把名字映射到 `TextAnalyzer`；`TextAnalyzer` 内部包着一条「一个 `Tokenizer` + 零到多个 `TokenFilter`」的链，`Tokenizer::token_stream` 产生 `TokenStream`，每个 filter 用 `transform` 把前一级包装成新的 `Tokenizer`；流里每条 `Token` 的 `text` 字段就是写进倒排的 term，`position` 与 `offset_from`/`offset_to` 供短语查询与高亮使用。

## 机制是什么

### 三段式：切分 → 过滤 → 落 term

tantivy 把文本到 term 的过程拆成两个角色。`Tokenizer` 负责**切**：它拿到 `&str`，产出一个 `TokenStream`，流里的每条 token 记录一段文本、位置与字节偏移。`TokenFilter` 负责**改**：它拿到上游的 `Tokenizer`，用 `transform` 返回一个新的 `Tokenizer` 类型，新类型的 `TokenStream` 在 `advance()` 时对上游 token 做改写、丢弃或透传。

一个 `TextAnalyzer` 就是这条链的终点：`TextAnalyzerBuilder::builder(SimpleTokenizer).filter(RemoveLongFilter).filter(LowerCaser).build()`。调用 `token_stream(text)` 时，流从最内层 SimpleTokenizer 出发，逐层被 filter 包装，最终顶层流吐出的 token 就是索引实际写入的 term。链条顺序就是调用 `.filter()` 的顺序——**换顺序会改变结果**，例如先小写再去停用词，和先去停用词再小写，面对大写停用词时结果不同。

### 为什么 filter 的返回类型会变

`TextAnalyzerBuilder<T>` 里的泛型参数 `T` 是「当前链条最外层的 Tokenizer 类型」。`filter<F>(self, f: F) -> TextAnalyzerBuilder<F::Tokenizer<T>>` 每调用一次就把 `T` 换成 filter 定义的包装类型：`LowerCaser` 的 `Tokenizer<T>` 是 `LowerCaserFilter<T>`，`StopWordFilter` 的是 `StopWordFilterWrapper<T>`。编译期就把链条形状定死，运行时没有虚调用——这是 tantivy 分析器链的性能基础。代价是链不能运行时拼装；真要动态拼（例如从配置读 filter 列表），得先 `dynamic()` 把当前 tokenizer 装箱成 `Box<dyn BoxableTokenizer>`，再用 `filter_dynamic()` 逐个加——源码注释明确警告这条路径「less performant」。

### schema 只存名字，不存链

`TextFieldIndexing` 里存的是 tokenizer 名字字符串（`set_tokenizer`），缺省是 `DEFAULT_TOKENIZER_NAME = "default"`。索引文档时，写入器从 `TokenizerManager` 按名字取 `TextAnalyzer`；查询解析时也要按字段的 tokenizer 名字取同一个分析器。**链本身不序列化进 schema，也不进 meta.json**——这就是为什么自定义 tokenizer 必须在建索引前注册，而且换机器打开索引时必须重新注册同名组件，否则查询与索引两侧的分析不一致。

<figure class="wiki-viz" data-viz="tantivy-tokenizer-chain-flow" data-kind="flow-chart" data-title="Tokenizer 切分后逐个过 TokenFilter 的链"></figure>

### Token 的三组信息各服务一条查询路径

`Token` 定义在 `tokenizer-api` crate（独立 crate，便于第三方实现 tokenizer 不必跟随 tantivy 版本升级）。字段有：`text`（term 本体）、`position`（按 token 计数）、`offset_from`/`offset_to`（字节偏移）、`position_length`（长度，默认 1）。`text` 决定倒排键；`position` 决定短语查询能否按顺序匹配；offset 决定高亮时怎么从命中 term 回到原文——源码注释写死「Offsets shall not be modified by token filters」。也就是说 filter 可以改 `text`、可以丢 token，但不能动 offset，否则高亮会错位。

### 四个默认分析器

`TokenizerManager::default()` 注册四个名字：`raw`（`RawTokenizer`，整段文本一条 token、不切不改）、`default`（`SimpleTokenizer` + `RemoveLongFilter(40)` + `LowerCaser`）、`en_stem`（在 default 基础上加 `Stemmer`，feature 开关控制）、`whitespace`（按空白切）。注意 `en_stem` 的那行注释：`// The stemmer does not lowercase`——它显式先 `LowerCaser` 再 `Stemmer`，因为 stemmer 自己不小写。`raw` 之所以适合精确匹配字段，就是因为它整段成一项，连标点都不拆。

### 它不解决什么

- **不做语言识别。** 选哪个 tokenizer 由 schema 决定，tantivy 不会根据文本自动判断语言。
- **不持久化自定义链。** 注册只存在于进程内的 `Arc<RwLock<HashMap<String, TextAnalyzer>>>`，重启后要重新注册。
- **不改 offset。** filter 只能改 `text`/`position`/`position_length`，offset 归 tokenizer 生成、filter 不得修改。
- **不做同义词扩展。** `StopWordFilter` 只丢词，不造新词；同义词要在更上层用查询改写实现。

### 上下游是谁

- **上游**：`TextFieldIndexing::set_tokenizer` 指定名字；`Schema` 把它序列化进 meta.json。
- **核心**：`TokenizerManager::get(name)` 返回克隆的 `TextAnalyzer`；`TextAnalyzer::token_stream` 驱动整条链。
- **下游**：倒排写入器取 `token.text` 作为 term、`token.position` 作为位置、`token.offset_*` 写入高亮用的位置信息。

## 数据结构长什么样

### Token 的字段与约束

```rust
pub struct Token {
    pub offset_from: usize,
    pub offset_to: usize,
    pub position: usize,
    pub text: String,
    pub position_length: usize,
}
```

`Token::default()` 把 `position` 设为 `usize::MAX`、`position_length` 设为 1；tokenizer 在 `token_stream` 里 `reset()` 后自己写 position。`RawTokenizer` 写 `position = 0`、`offset_from = 0`、`offset_to = text.len()`、`text` 等于整段输入；`SimpleTokenizer` 的 `advance()` 每次把 `position` 加一（用 `wrapping_add`），然后用 `char_indices()` 找字母数字边界，`search_token_end()` 扫到第一个非字母数字字符的偏移作为 `offset_to`。

| 字段 | 谁生成 | 谁可以改 | 服务什么 |
|---|---|---|---|
| `text` | tokenizer | filter 可改（小写、词干化） | 倒排 term、查询词 |
| `position` | tokenizer（默认从 0 递增） | filter 理论上可改 | 短语查询的位置对齐 |
| `offset_from/to` | tokenizer 按字符索引算 | **filter 不得改** | 高亮还原原文大小写 |
| `position_length` | tokenizer（默认 1） | filter 可改（如合成词） | 多词 token 的位置跨度 |

### 两个核心 trait

`Tokenizer` 定义 `type TokenStream<'a>` 与 `token_stream(&mut self, text: &str) -> Self::TokenStream<'a>`；`TokenStream` 定义 `advance() -> bool`、`token() -> &Token`、`token_mut() -> &mut Token`。`BoxTokenStream` 是 `Box<dyn TokenStream>` 的包装，用来把不同流类型擦除成同一个类型。filter 自己也是通过实现 `TokenFilter::transform` 返回一个新的 `Tokenizer`——它不直接操作流，而是「包一层 tokenizer，这层 tokenizer 的流再包住上游流」。

### LowerCaserFilter 的改写路径

`LowerCaser::transform` 返回 `LowerCaserFilter<T>`，里面持有上游 tokenizer 与一个复用的 `String` buffer。`token_stream` 先清空 buffer，创建 `LowerCaserTokenStream { tail, buffer }`。`advance()` 先让 tail 前进；若 `text.is_ascii()` 就 `make_ascii_lowercase()` 原地小写，否则调 `to_lowercase_unicode` 写到 buffer 再 `mem::swap` 换回 token。源码注释说它有意不处理希腊字母 sigma 的特殊情况——对搜索来说这是可接受的归一化效果。无论哪条路径都只碰 `text`，offset 原样保留。

### StopWordFilterStream 的丢弃路径

`StopWordFilter` 持有一个 `Arc<FxHashSet<String>>`。`StopWordFilterStream::advance()` 用 `while self.tail.advance()` 循环，遇到 `predicate`（`!words.contains(&token.text)`）为真才返回 true，否则继续推进上游流。于是停用词被跳过，但后续 token 的 position 不回退——过滤词留下的位置空洞是有意的，短语查询要求的是「原文字面上的相邻」，去掉停用词后相邻词之间可能隔着被删的词。这个细节决定了一个事实：**分析链去停用词后，短语查询的语义也跟着改变**。

### TokenizerManager 的结构

```rust
pub struct TokenizerManager {
    tokenizers: Arc<RwLock<HashMap<String, TextAnalyzer>>>,
}
```

`register(name, tokenizer)` 拿写锁、`TextAnalyzer::from(tokenizer)` 装箱后插入；`get(name)` 拿读锁、克隆出 `TextAnalyzer`（内部是 `Box<dyn BoxableTokenizer>`，克隆走 `box_clone` 调具体类型克隆）。用 `Arc<RwLock<_>>` 是因为 manager 会被多处共享，而注册通常是启动期一次性动作、读取是每次索引/查询都发生的动作。

### 默认链与精确链的产出差异

用 `Get` 一个字段的 tokenizer 名字，能推出的不只是「切不切词」，还有一条完整的语义约定。`default` 产出小写词项、丢超长 token、保留所有位置；`en_stem` 在 default 上追加词干还原，让 `running` 与 `run` 归到同一 term；`whitespace` 只按空白切、保留大小写与标点；`raw` 整段成一项。选哪个不是审美问题：`status`、`tag`、`id` 这类离散值字段必须 `raw`，否则大小写与标点会破坏精确匹配；正文全文检索用 `default` 或 `en_stem`。

| 分析器 | 组成 | 一句 `Hello, happy tax payer!` 的产出 |
|---|---|---|
| `raw` | 无切分 | 1 条：`Hello, happy tax payer!` |
| `whitespace` | 按空白切 | 3 条：`Hello,` `happy` `tax` `payer!`（含标点） |
| `default` | Simple + RemoveLong(40) + LowerCaser | 4 条：`hello` `happy` `tax` `payer` |
| `en_stem` | default + Stemmer | 4 条词干，具体形态取决于语言规则 |

<figure class="wiki-viz" data-viz="tantivy-tokenizer-chain-token" data-kind="struct-layout" data-title="Token 里的 text、position、offset 三段及其服务路径"></figure>

## 怎么实现的

### 第一步：从名字到分析器

字段的 `TextFieldIndexing` 携带名字字符串；写入器与查询解析器都通过 `manager.get(name)` 拿 `Option<TextAnalyzer>`。名字不存在时返回 None，上层必须自己决定报错还是回退——tantivy 不会静默替换成 default。四个内建名字在 `TokenizerManager::default()` 里注册；自定义名字由应用在打开索引后、建 writer 前调 `register()` 注册。

### 第二步：SimpleTokenizer 切分

`token_stream(text)` 先 `token.reset()`，把 `chars` 设为 `text.char_indices()`。每次 `advance()` 清空 `token.text`、`position` 加一，然后循环找第一个 `is_alphanumeric()` 的字符作为起点，调 `search_token_end()` 找下一个非字母数字字符的字节偏移作为终点，把 `text[offset_from..offset_to]` 写进 `text`。`Hello, happy tax payer!` 按这个规则产出四个 token，offset 分别是 (0,5)、(7,12)、(13,16)、(17,22)——逗号后的空格被跳过，偏移保留原文位置。

### 第三步：filter 链逐层包装

`TextAnalyzerBuilder::filter` 返回新类型的 builder，内部 `tokenizer = token_filter.transform(self.tokenizer)`。四个默认链里，`default` 是 `Simple → RemoveLong(40) → LowerCaser`；`en_stem` 再加 `Stemmer`；`raw` 没有 filter。remove-long 按字节长度丢掉过长 token，lower-caser 小写文本，stemmer 做词干还原。链条顺序就是 `.filter()` 的调用顺序，源码示例中的 `en_stem` 特地把 `LowerCaser` 放在 `Stemmer` 前面并注明原因。

### 第四步：流式推进，不是批量转换

`TextAnalyzer::token_stream` 只返回一条 `BoxTokenStream`，不预先把所有 token 算出来。调用方反复 `advance()`，每次拿到当前 token 的引用。filter 的 `advance()` 先推进上游、再改写或丢弃——`StopWordFilterStream` 可能连续推进多次上游才返回 true。这种流式设计让长文档不需要在内存里保存完整 token 列表，代价是 `token_mut()` 返回的引用只在当前 `advance()` 周期内有效。

### 第五步：term 落到倒排

倒排写入器从流里取 `token.text` 作为 term，取 `position` 作为位置、offset 供高亮使用。因此查询侧必须用同一条链把查询词切成同样的 term——用户输入 `Hello` 经 `default` 变成 `hello`，才能命中索引时的 `hello`。`raw` 字段不小写、不拆标点，所以查询词也必须原样包括标点才能命中。

### 第六步：换 tokenizer 必须重建索引

旧段的 term 是按旧链切出来的。改了 tokenizer 名字或自定义链的实现后，旧段不会自动重切——查询侧按新链切词，与旧段 term 对不上，结果是旧文档查不到。这就是 schema 变更需要重建索引的一条具体原因，也是 `TokenizerManager` 不持久化的直接后果。

### 索引侧与查询侧的名字约定

两侧的调用路径几乎对称：写入器从 `schema` 取字段的索引选项，拿到 tokenizer 名字，调 `manager.get(name)`；查询解析器对文本查询词做同样的事。唯一的差别是「查询点」（query-time）可能允许调用方临时指定分析器——但只要字段本身没有绑定同一个名字，结果就会偏。源码没有提供「按名字自动校验两侧一致」的机制，这个一致性完全靠调用方遵守约定。所以对 agent 来说，把 tokenizer 名字当作 API 契约的一部分、在启动期一次性注册并冻结，是比「运行时临时换分析器」更安全的选择。

<figure class="wiki-viz" data-viz="tantivy-tokenizer-chain-manager" data-kind="graph-relate" data-title="TokenizerManager 按名字查分析器，索引侧与查询侧共用同一注册"></figure>

## 一次操作里数据怎么变

以 `default`（Simple → RemoveLong(40) → LowerCaser）处理 `Hello, happy tax payer!` 为例：

| 步 | 组件 | token.text | position | offset |
|---|---|---|---|---|
| 0 | SimpleTokenizer advance 1 | `Hello` | 0 | (0,5) |
| 1 | RemoveLongFilter | `Hello`（长度 5，保留） | 0 | (0,5) |
| 2 | LowerCaser | `hello` | 0 | (0,5) |
| 3 | SimpleTokenizer advance 2 | `happy` | 1 | (7,12) |
| 4 | LowerCaser | `happy`（已是小写） | 1 | (7,12) |
| 5 | SimpleTokenizer advance 3/4 | `tax` / `payer` | 2 / 3 | (13,16)/(17,22) |

最终写进倒排的四个 term 全小写，offset 仍指向原文的大小写位置——高亮时用 `&text[offset_from..offset_to]` 取回 `Hello` 再包标签，不会变成 `hello`。`raw` 分析器对同一句只产出一条 token：`text` 是整句、`position=0`、`offset_to=23`，term 里保留所有标点与大写。

把这条流水线再看细一点，能定位每一步「谁动了什么」。`SimpleTokenizer` 是唯一读取原文并计算字节偏移的组件：它用字符索引遍历，遇到字母数字就记下起点，扫到下一个非字母数字字符作为终点，把这段切片写进 token 的文本字段。从这一刻起，token 的偏移就固定了，后面所有 filter 都只是在改写文本字段而已。`RemoveLongFilter` 按字节长度判断，超过上限的 token 被整条丢弃——注意它既不合并也不截断，只是不再向下游放行。`LowerCaser` 拿到上游 token 后，ASCII 文本原地小写，非 ASCII 文本走 Unicode 小写转换并借一个复用的字符串缓冲做交换，避免每条 token 都重新分配内存。

这三个组件串起来之后，调用方拿到的已经不是「原文」而是「检索表示」：四个小写 term，各自带一个从零开始的递增位置，以及一段指向原文的子串范围。倒排写入器只认 term 与位置，高亮组件只认偏移——同一份 token 流被两条下游路径各取所需，谁也不需要重新分词。这正是「短语查询与高亮共用同一份分词结果」的由来：它们读的是同一条流的两个不同字段。若改了任一级 filter，term 变了，位置可能变了，唯独偏移不变，于是高亮仍能正确回到原文，而查询结果可能已经不同。

### 一个容易忽略的 position 空洞

若链里加了 `StopWordFilter::remove(["the"])`，句子 `the fox is crafty` 的 token 序列变成 `fox`(position 0)、`crafty`(position 2)——`is` 没被这个停用词表删，占着 position 1；被删的 `the` 也留下过 position 0 的空缺，但后续 token 的 position 由 tokenizer 递增，不因过滤回退。于是「过滤后的相邻」不等于「原文的相邻」，短语查询必须按实际 position 差值判断，这正是设计使然。

## 关键取舍

**编译期链 vs 运行时动态。** `filter` 的返回类型随每一层变化，彻底消掉虚调用；代价是不能按配置拼链。需要动态时用 `dynamic()` 装箱，换来灵活性、付出每次调用的虚分派成本。tantivy 的默认链全部走编译期路径。

**名字引用 vs 直接传对象。** schema 只存名字，让配置可读、可序列化，也让索引侧与查询侧天然共享同一份定义；代价是注册必须两侧都做，且改链要重建索引。

**filter 不改 offset。** 高亮、片段生成都依赖偏移回到原文；限制 filter 只能改 `text` 保住了这条路径，代价是词干化等改写后的 term 与原文不再一一对应——这由高亮时用 offset 取原文来解决，而不是让 term 长得像原文。

## 边界与常见误解

**误解一：以为 `default` 会去停用词。** 不会。四个默认分析器里只有显式加 `StopWordFilter` 的链才会去词；English 停用词表要 feature 开关并手动构造。

**误解二：以为 `LowerCaser` 用 Rust 标准库的 `to_lowercase`。** ASCII 走 `make_ascii_lowercase()` 快路径；非 ASCII 走自己写的 `to_lowercase_unicode`，且有意不处理 sigma 特例，源码注释说这对搜索是可接受的归一化。

**误解三：以为 `raw` 是「不做任何处理的 default」。** 它整段文本只产出一条 token，连标点都不拆。default 是切词 + 去长词 + 小写。两者产出 term 数完全不同。

**误解四：以为改了自定义 tokenizer 的实现，旧段会跟着更新。** 不会。term 在写段时已经固化，旧段不重切；必须重建索引。

**误解五：以为 filter 可以改 offset 来让高亮对齐新 term。** 源码注释明确禁止——offset 是原文字符索引，filter 改 term 后高亮靠 offset 取原文，二者本就不必一致。

**误解六：以为去停用词后短语查询还是「原文相邻」。** `StopWordFilterStream` 丢词时下游 token 的 position 不回退，于是过滤后的相邻词之间可能隔着被删的词。短语查询按实际 position 差值判断，语义已经改变——这是分析链影响查询语义的一个具体例子。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/tokenizer/tokenizer.rs` | `TextAnalyzerBuilder` | 泛型链；`filter` 每次换类型 |
| `src/tokenizer/tokenizer.rs` | `BoxableTokenizer` | 类型擦除；`dynamic()` 的落点 |
| `src/tokenizer/tokenizer_manager.rs` | `TokenizerManager` | 名字到分析器的注册表 |
| `src/tokenizer/simple_tokenizer.rs` | `SimpleTokenizer` | 按字母数字边界切词 |
| `src/tokenizer/raw_tokenizer.rs` | `RawTokenizer` | 整段成一条 token |
| `src/tokenizer/lower_caser.rs` | `LowerCaserFilter` | ASCII 快路径 + Unicode 小写 |
| `src/tokenizer/stop_word_filter/mod.rs` | `StopWordFilterStream` | 上游推进、丢停用词 |
| `tokenizer-api/src/lib.rs` | `Token` | term、position、offset 的载体 |

## 参考

- [tantivy tokenizer 模块文档](https://docs.rs/tantivy/latest/tantivy/tokenizer/index.html)：`TextAnalyzerBuilder`、`TokenizerManager` 的 API 说明。
- [tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`src/tokenizer` 与独立的 `tokenizer-api` crate。
- [tantivy ARCHITECTURE.md](https://github.com/quickwit-oss/tantivy/blob/main/ARCHITECTURE.md)：倒排索引中 term 的来源与分析器职责。

## 与主核 / AI 的关系

主核的文本索引同样要先归一化再建倒排，但常把分词配置放进可查询的 catalog；tantivy 把链压成编译期类型、只把名字写进 schema。三条启示：

1. **配置与实现分离要付出注册纪律的代价。** 名字驱动让两侧共享定义，但任何一侧忘记注册都会静默失败；给 agent 设计插件系统时，应让「缺失注册」显式报错而不是返回空结果。
2. **流式管线比批量转换更省内存。** filter 一个个推进 token，长文档不需要完整 token 列表；适合 AI 管道里的大文本切分。
3. **保留到原文的偏移是刚需。** 高亮、溯源、引用定位都依赖 offset；归一化改的是检索表示，不应破坏回指原文的能力。
