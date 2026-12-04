---
project: tantivy
feature: analyzer-chain
title: 分析器链与 TokenizerManager 注册表
page_type: feature
schema_version: 1
refs:
  - path: src/tokenizer/tokenizer.rs
    symbols: [TextAnalyzer, TextAnalyzerBuilder, filter, BoxableTokenizer]
  - path: src/tokenizer/tokenizer_manager.rs
    symbols: [TokenizerManager, register, get]
  - path: src/tokenizer/simple_tokenizer.rs
    symbols: [SimpleTokenizer, search_token_end]
  - path: src/tokenizer/lower_caser.rs
    symbols: [LowerCaser, LowerCaserFilter]
  - path: src/tokenizer/remove_long.rs
    symbols: [RemoveLongFilter, limit]
  - path: src/tokenizer/stemmer.rs
    symbols: [Stemmer, Language]
---
## 一句话职责

把「切词器 + 一串过滤器」用 builder 静态拼成一条分析器，再用一张名字表把分析器交给 schema 按名引用。

## 机制是什么

**分析器是「静态组合」，不是「运行时拼装」。** `TextAnalyzerBuilder::filter` 的签名是 `fn filter<F: TokenFilter>(self, token_filter: F) -> TextAnalyzerBuilder<F::Tokenizer<T>>`——每加一层过滤器，返回类型的泛型参数就变一次，整个链条在编译期定型。如果确实需要运行期决定顺序，才走 `dynamic()`：注释「Boxes the internal tokenizer. This is useful for adding dynamic filters. Note: this will be less performant than the non boxed version.」

**两个 trait 分工明确：切分器与过滤器。** 实现细节落在外部 crate `tokenizer-api`（`Token` / `Tokenizer` / `TokenStream` / `TokenFilter` 都定义在那里），tantivy 侧只做「擦除与装箱」。`BoxableTokenizer` 的定义自带解释：「A boxable `Tokenizer`, with its `TokenStream` type erased.」它有 `box_token_stream` 与 `box_clone` 两个方法，后者让 `Box<dyn BoxableTokenizer>` 可以 `Clone`。

**不做装箱 = 不付虚调用成本，做装箱 = 换来动态组合。** `build()` 的实现只有一句 `TextAnalyzer { tokenizer: Box::new(self.tokenizer) }`，即最终一定要装箱（因为 `TextAnalyzer` 要能按名存取、要能 `Clone`）。但链条内部的 `SimpleTokenizer → RemoveLongFilter → LowerCaser → Stemmer` 依次嵌套成泛型结构，中间层全是静态分发。`filter_dynamic` 是「加一层 + 立刻装箱」的语法糖，注释再次提醒「Prefer using `TextAnalyzer::builder(tokenizer).filter(token_filter).build()` if possible as it will be more performant and create less boxes.」

**注册表是「名字 → 分析器」的 RwLock 哈希表。** `TokenizerManager { tokenizers: Arc<RwLock<HashMap<String, TextAnalyzer>>> }`。`Arc` 让 manager 可被多个 `Index` / `QueryParser` 共享（`for_index` 里就是 `index.tokenizers().clone()`），`RwLock` 让 `register` 与 `get` 并存。

**默认自带四个分析器，且说明写在结构体上方。** 注释列出：`raw`（不处理也不切分）、`default`（按空白与标点切分、去掉过长 token、小写化）、`en_stem`（同 default 再叠加 stemming，注释「Stemming can improve the recall of your search engine.」）、`whitespace`（只按空白切）。`Default` 实现里逐个 `register`，其中 `en_stem` 只在 `feature = "stemmer"` 下注册。

**`default` 与 `en_stem` 的差异只有一层，且顺序有讲究。** `default` 是 `SimpleTokenizer` + `RemoveLongFilter::limit(40)` + `LowerCaser`；`en_stem` 再多一层 `Stemmer::new(Language::English)`，并且那行代码旁带注释「// The stemmer does not lowercase」——即「小写必须在 stem 之前」，否则大写词根不会被正确提取。

**`SimpleTokenizer` 的规则简单到可以一句话说完。** 文档「Tokenize the text by splitting on whitespaces and punctuation.」实现靠 `char_indices` 逐字符走：`if c.is_alphanumeric()` 就把 `offset_from` 记下，再调 `search_token_end` 找第一个非字母数字字符的位置作为 `offset_to`。

## 怎么实现的

**过滤器是「包装型 Tokenizer」，不是「回调」。** 以 `LowerCaser` 为例：`LowerCaser` 本身是空结构体，实现 `TokenFilter` 时 `transform` 返回 `LowerCaserFilter { tokenizer, buffer: String::new() }`；`LowerCaserFilter` 再实现 `Tokenizer`，`token_stream` 返回包着下层流的 `LowerCaserTokenStream`。于是「加一层过滤器」= 「多包一层类型」，`advance()` 逐层向下委托，最上层回调时拿到的是 `&mut Token`。

**buffer 复用是内脏细节，但确实存在。** `LowerCaserFilter` 带 `buffer: String`，`token_stream` 里 `self.buffer.clear()` 后把 `&mut self.buffer` 交给 token stream。这样每次 `advance` 不需要新建 `String`，小写化直接写进复用缓冲。

**`RemoveLongFilter` 按 UTF-8 字节数过滤，且是「小于」不是「小于等于」。** 文档：「`RemoveLongFilter` removes tokens that are longer than a given number of bytes (in UTF-8 representation).」构造是 `RemoveLongFilter::limit(length_limit)`，谓词实现为 `token.text.len() < self.token_length_limit`——所以 `limit(5)` 会留下 4 字节以内的 token。文档还给了适用场景：「It is especially useful when indexing unconstrained content. e.g. Mail containing base-64 encoded pictures etc.」

**`Stemmer` 每次 `token_stream` 都新建一个算法实例。** `StemmerFilter::token_stream` 里 `let stemmer = frostem::Stemmer::new(self.stemmer_algorithm);`，然后把 `stemmer` 与 `buffer` 一起塞进 `StemmerTokenStream`。`Language` 枚举列出 18 种语言（Arabic/Danish/Dutch/English/.../Turkish），`Language::algorithm()` 一对一映射到 `frostem::Algorithm`。文档明确约束：「Tokens are expected to be lowercased beforehand.」

**`SimpleTokenizer::search_token_end` 用一个 iterator 表达「向后找边界」。** 实现是 `(&mut self.chars).filter(|(_, c)| !c.is_alphanumeric()).map(|(offset, _)| offset).next().unwrap_or(self.text.len())`——找不到非字母数字就一直走到文本末尾。`advance` 每轮先 `self.token.text.clear()` 再 `self.token.position = self.token.position.wrapping_add(1)`，用 `wrapping_add` 而不是普通加法，避免极端长度下的溢出 panic。

**token 的位置是「按 token 计数，不按字符」。** 位置在 `tokenizer-api` 的 `Token` 里定义为 `pub position: usize` 并注明「Position, expressed in number of tokens.」，默认值是 `usize::MAX`（`Token::default()` 与 `reset()` 都设成它）——所以「位置没被设置过」可以与「位置是 0」区分开。另有 `position_length` 字段表示「这个 token 由几个原始 token 合成」，给同义词/切分复合词这类过滤器用。

**注册后按名取用，取不到就报错而不是兜底。** `TokenizerManager::get(name)` 返回 `Option<TextAnalyzer>`（`get` 内部 `.cloned()`，所以拿到的是一份独立分析器）。使用方必须显式处理 `None`：`fastfield/writer.rs` 的 `resolve_fast_field_tokenizer` 就是 `ok_or_else(|| TantivyError::InvalidArgument(format!("Tokenizer \`{tokenizer_name}\` not found")))`。`TextAnalyzer::default()` 是 `EmptyTokenizer`——一个不产任何 token 的分析器，作为「显式空白」而不是「悄悄用 default」。

**`TextAnalyzer` 的 `TokenStream` 生命周期绑在 `&mut self` 上。** `token_stream<'a>(&'a mut self, text: &'a str) -> BoxTokenStream<'a>`——分析器与文本必须活一样久，因为 token stream 里持有对两者的引用。这也是为什么索引写入时每文档都要重新 `token_stream` 一次，而不能复用同一份流。

## 关键取舍

**源码事实：** `src/tokenizer/tokenizer.rs` 的 `filter` 返回 `TextAnalyzerBuilder<F::Tokenizer<T>>`（编译期定型）、`dynamic()` 与 `filter_dynamic` 的性能警告、`build()` 恒装箱、`Default` 用 `EmptyTokenizer`；`src/tokenizer/tokenizer_manager.rs` 的 `Arc<RwLock<HashMap<..>>>` 与四个默认分析器注释、`en_stem` 里「The stemmer does not lowercase」的注释与 `#[cfg(feature = "stemmer")]`；`src/tokenizer/simple_tokenizer.rs` 的 `is_alphanumeric` 判据与 `position.wrapping_add(1)`；`src/tokenizer/remove_long.rs` 的 `token.text.len() < self.token_length_limit`（严格小于、按字节）；`src/tokenizer/stemmer.rs` 的 `frostem::Stemmer::new` 每次新建与「Tokens are expected to be lowercased beforehand」；`src/tokenizer/lower_caser.rs` 的 `buffer` 复用。

**架构推论：** 「链在类型里」让编译器把过滤器顺序固化成调用栈，代价是「顺序一旦要配置就得装箱」；tantivy 用 `dynamic()` 明确标价，把选择权交给调用方。

**架构推论：** 分析器只在索引期与查询期各跑一次文本，而索引期要跑全量文档，所以「每层过滤器少一次分配」在亿级文档下是实打实的收益，`buffer` 复用与静态分发都是为了这个。

**架构推论：** 注册表用名字而非类型引用，是为了让 schema 可序列化：`TextFieldIndexing` 里存的是 tokenizer 名字字符串，重建索引时按名字查表就能复现同一条分析链——这也是「分析器必须可确定」的根本原因。

**架构推论：** `get` 返回 `Option` 而非默认值，把「名字写错」变成显式错误；默认分析器的缺失（`EmptyTokenizer`）也让「我没有配」与「我配了个不切词的」可区分。

**而有一处主核明显更强：分析链的可查询与可版本化。** 主核 `engine/db/` 的 catalog 里，文本处理配置是目录项的一部分，能查询「这张表用的是哪个分词器/词典」，且词典变更走 DDL 有版本；tantivy 的 tokenizer 名字只是一个字符串，注册表在进程内存里，**打开一个索引时如果没注册同名 tokenizer，索引就不可用**，而 `meta.json` 里也没有记录「这个索引用了哪些 tokenizer」的清单——恢复语义要靠使用者自己保证。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/tokenizer/tokenizer.rs` | `TextAnalyzer` | 装箱后的分析器，按名存取的单位 |
| `src/tokenizer/tokenizer.rs` | `TextAnalyzerBuilder` | 泛型链式构建器 |
| `src/tokenizer/tokenizer.rs` | `filter` | 静态追加一层过滤器（类型随之变化） |
| `src/tokenizer/tokenizer.rs` | `BoxableTokenizer` | 擦除 `TokenStream` 类型的可装箱 trait |
| `src/tokenizer/tokenizer_manager.rs` | `TokenizerManager` | `Arc<RwLock<HashMap>>` 名字注册表 |
| `src/tokenizer/tokenizer_manager.rs` | `register` | 按名注册（内部转 `TextAnalyzer`） |
| `src/tokenizer/tokenizer_manager.rs` | `get` | 按名取（`Option`，不做兜底） |
| `src/tokenizer/simple_tokenizer.rs` | `SimpleTokenizer` | 按空白与标点切分 |
| `src/tokenizer/simple_tokenizer.rs` | `search_token_end` | 找当前 token 的结束字节偏移 |
| `src/tokenizer/lower_caser.rs` | `LowerCaser` | 小写化过滤器（零参） |
| `src/tokenizer/lower_caser.rs` | `LowerCaserFilter` | 包装层 + 复用 buffer |
| `src/tokenizer/remove_long.rs` | `RemoveLongFilter` | 丢弃超长 token（按 UTF-8 字节） |
| `src/tokenizer/remove_long.rs` | `limit` | 构造并设定长度上限 |
| `src/tokenizer/stemmer.rs` | `Stemmer` | 词干提取过滤器 |
| `src/tokenizer/stemmer.rs` | `Language` | 18 种语言到 `frostem::Algorithm` 的映射 |

## 参考

- [tantivy 源码：src/tokenizer/tokenizer.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/tokenizer/tokenizer.rs)
- [tantivy 源码：src/tokenizer/tokenizer_manager.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/tokenizer/tokenizer_manager.rs)
- [tantivy 的 tokenizer-api crate](https://github.com/quickwit-oss/tantivy/tree/main/tokenizer-api)
- [frostem：Rust 词干提取实现](https://github.com/quickwit-oss/frostem)
- [Snowball 词干提取算法](https://snowballstem.org/algorithms/)
- [Elasticsearch 的 analyzer 与 token filter 概念](https://www.elastic.co/guide/en/elasticsearch/reference/current/analysis.html)

## 与主核 / AI 的关系

tantivy 的分析器链与主核 `engine/db/` 的文本处理（`modalities/` 里的分析组件）是同一个位置——「入库前把文本变成可索引的项」——但一个把链条写进类型、把配置写成一个名字，一个把配置写进目录。

**其一，泛型链 vs 可配置组件流水。** tantivy 的过滤器顺序在编译期固定，运行期只切换「用哪个注册名字」；主核/ES 风格允许按表声明任意过滤器序列。前者不可配但零虚调用，后者可配但每 token 一次动态分发。

**其二，名字注册表 vs 目录里的分析器定义。** `TokenizerManager` 是进程内存里的 `HashMap`；主核把分析器作为 catalog 对象，可查询、可版本、可依赖检查。

**其三，`Token.position` 语义 vs 位置存储。** tantivy 的位置按 token 计且由过滤器维护，`position_length` 支持「一词多 token」；主核的位置通常由具体模态各自定义。前者把位置契约放在公共 `Token` 结构上，所有过滤器必须遵守。

**其四，`get` 返回 Option vs 解析期的名字校验。** tantivy 在「用的时候」才发现 tokenizer 不存在；主核在 DDL 阶段就能拒绝「引用了不存在的分析器」。

**其五，`EmptyTokenizer` 作为默认 vs 「未配置即报错」。** tantivy 让 `TextAnalyzer::default()` 产出空流，语义是「明确不切词」；这在「只在 fast field 上按原样存值」的场景下是对的，但对「以为会切词」的人是陷阱。

对 agent 工程的 5 条启示：其一，**编译期组合与运行期组合要各留一条路**，并给动态路径标明性能代价；其二，**过滤器顺序要写进注释**，「stemmer 不小写化」这种约束不写下来一定被踩；其三，**注册表按名引用时，要把「索引依赖哪些名字」持久化**，否则重建时无法自证可复现；其四，**取不到配置就报错**，别用默认值掩盖拼写错误；其五，**给「空实现」一个明确的名字**，比让它当无名默认值更安全。
