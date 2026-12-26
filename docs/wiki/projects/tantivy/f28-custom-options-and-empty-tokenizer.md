---
project: tantivy
feature: custom-options-and-empty-tokenizer
title: "两个「空」的设计：一个不切词的默认分词器为什么还得备着一个词元，以及自定义字段选项里那个不许为 null 的 params"
page_type: feature
schema_version: 2
refs:
  - path: src/tokenizer/empty_tokenizer.rs
    symbols: [EmptyTokenizer, EmptyTokenStream, Tokenizer, TokenStream, token_stream, advance, token, token_mut, Token, Default]
  - path: src/schema/custom_options.rs
    symbols: [CustomOptions, type_name, params, new, type_name, params, Serialize, Deserialize, serde_json]
---

# 两个「空」的设计：一个不切词的默认分词器为什么还得备着一个词元，以及自定义字段选项里那个不许为 null 的 params

## 先讲个场景

文本分析器由「分词器 + 一串过滤器」组成。`TextAnalyzer::default()` 用的是 `EmptyTokenizer`——**一个不产任何词元的分词器**。

问题：分词器接口有两个方法，一个推进、一个取当前词元。**「不产词元」意味着「推进」永远返回 `false`**——那「取当前词元」返回什么？它返回引用、不是 `Option`，所以必须有个东西可以借。

答案是：结构里存一个 `Token` 字段、给它 `Default`——**虽然永远取不到**。

另有一份 `CustomOptions`，是给插件自定义字段类型用的：`type_name: String` 加 `params: serde_json::Value`。**`params` 带 `#[serde(default, skip_serializing_if = "serde_json::Value::is_null")]`**——这两条注解各管一个方向。


第二层麻烦在**「给插件用的字段类型怎么描述」**。内置类型（文本、数值、日期）各有自己的选项对象；而插件自定义的类型，tantivy 不认识它的选项结构。

第三层是**「`params` 为空时怎么写」**：若它是个 `Null`，写出一个 `"params": null` 会与「根本没有传参数」在 JSON 里长得不一样。

另有一处值得留意：**空流之所以要有那个 `Token` 字段，是因为「取当前词元」这个方法返回的是引用而不是一个可选的引用。**
## 一句话职责

`EmptyTokenizer` 实现 `Tokenizer`，`token_stream` 恒返回 `EmptyTokenStream::default()`；`EmptyTokenStream` 的 `advance` 恒 `false`、`token`/`token_mut` 返回内部那个 `Token` 字段。`CustomOptions` 是一个 `type_name` 加一个任意 JSON 值的结构，析构一个 `new` 与两个访问器。

## 机制是什么

### 一个不产词元的分词器为什么不是空结构

```
#[derive(Default)]
pub struct EmptyTokenStream {
    token: Token,
}

impl TokenStream for EmptyTokenStream {
    fn advance(&mut self) -> bool { false }
    fn token(&self) -> &super::Token { &self.token }
    fn token_mut(&mut self) -> &mut super::Token { &mut self.token }
}
```

**`advance` 恒 `false`** 是空流的全部逻辑——任何按「`while stream.advance() { ... }`」这个惯例写的消费方都一次也进不了循环体。

**而 `token` / `token_mut` 不能也「空」**：它们的签名是 `&Token` 与 `&mut Token`，**不能返回 `None`**。于是结构里得存一个 `Token` 给它借。

**这个字段是被接口逼出来的，不是真的需要**——注释里若说「这个值永远取不到」，读代码的人也就不必去找它在哪里被填。

**它还带 `#[serde(default)]` 无关、只有 `#[derive(Default)]`**——`Token` 的默认值是空文本、位置 0。

<figure class="wiki-viz" data-viz="tantivy-f28-empty-tokenizer-flow" data-kind="flow-chart" data-title="一个不吐词的分词器与它的空流"></figure>

### 「没配置」与「配错了」可区分

`TextAnalyzer::default()` 用 `EmptyTokenizer`——**这条让「未配置」有一个明确语义：不切词**。

而另一方面，从分词器管理器按名字取是 `get(name) -> Option<TextAnalyzer>`，取不到就 `None`——**「名字写错」会变成一个显式错误**。

**两条放在一起读**：默认值是「空流」（没有配置），管理器按名取不到是错误（配错了）。**于是这两件事在类型层面被分开了**——若默认值也去报错，两者就不可区分。

### `CustomOptions` 的 `params` 有两个注解

```
pub struct CustomOptions {
    type_name: String,
    #[serde(default, skip_serializing_if = "serde_json::Value::is_null")]
    params: serde_json::Value,
}
```

**`#[serde(default)]` 管「读入时」**：若 JSON 里没有 `params` 这个键，就用 `serde_json::Value::default()`（即 `Value::Null`）填上——**于是旧数据缺这个字段时不会被判为格式错**。

**`#[serde(skip_serializing_if = "serde_json::Value::is_null")]` 管「写出时」**：若 `params` 是 `Null` 就不写这个键——**于是「没有参数」写出来就是「没有这个键」，不是「`params: null`」。**

**两条注解合起来是「null 与缺省等价」**：读入时缺省变 null、写出时 null 变缺省。**于是 round-trip 不改变语义。**

<figure class="wiki-viz" data-viz="tantivy-f28-custom-options-roundtrip" data-kind="matrix-grid" data-title="两条注解各管一个方向"></figure>

### 类型文档把「谁用这些值」说得很清楚

类文档那句：「Custom field types are opaque to tantivy's built-in components: they are never indexed, stored, or turned into fast fields by the built-ins.」

**「opaque to the built-in components」——内置组件不认识这类字段**。它们不会被建立倒排、不会被存进行存、也不会变成 fast 字段。

**谁来用这些值？文档接着说**：一个 `SegmentPlugin` 通过在 schema 里匹配 `type_name` 来认领这个字段、并写自己的段文件。

**于是这条设计把「自定义字段类型」的边界划得很清**：tantivy 只负责把它存进 schema 的元数据里；**建索引与查它的责任全在插件**。


把这两件事放在一起看，这一页的主题是**「把不确定的东西推给该负责的一方」**：不切词的分词器由调用方显式选、自定义字段的值由插件自己建索引。

`TextAnalyzer::default()` 这条默认值还有一个含义：**若某处忘了给分析器配分词器，它不会切词**——这种情形下「没配」与「配了个不切词的」在效果上一样。
## 数据结构长什么样

### 三个「小类型」的形态对照

| 类型 | 字段 | 职责 |
|---|---|---|
| `EmptyTokenizer` | 无字段（零大小） | 实现 `Tokenizer`，`token_stream` 恒返回空流 |
| `EmptyTokenStream` | 一个 `Token`（`Default`） | `advance` 恒 `false`，`token` 返回那个字段 |
| `CustomOptions` | `type_name: String` + `params: Value` | 插件自定义字段类型的配置载体 |

**第一个是零大小的（`#[derive(Clone)] pub(crate) struct EmptyTokenizer;`），第二个不能零大小**——因为它要提供一个可借用的 `Token`。

**这条对比是这一页的要点**：两个类型一个「真的什么都没有」、一个「什么也没有但得备一个位置给返回值」。

### `params` 是任意 JSON 值

`params` 的类型是 `serde_json::Value`——**一个能装 JSON 里任何东西的类型**（null、bool、number、string、array、object）。

**这条让 `CustomOptions` 能承载任意插件的配置**——tantivy 不认识那些配置的结构，只负责把它原样存进 schema 元数据。**而 `type_name` 是那个「插件据以认领」的唯一线索**。

`new<T: Into<String>>(type_name, params)` 里的 `Into<String>` 约束让调用方可以传 `&str` 或 `String`——这是 Rust 里接受字符串参数的标准写法。


### 两个 `Empty*` 类型是同一套接口的两个层次

`EmptyTokenizer` 与 `EmptyTokenStream` 是 `Tokenizer` 与 `TokenStream` 两个 trait 的最小实现——**前者「不造词」、后者「被试问时答否」**。

两条 trait 的关系是：**分词器有个方法返回一个流**。于是「空分词器」的实现就是把那个返回值写死成一个默认流。

**`EmptyTokenizer` 是 `Clone` 的**——它必须可克隆，因为 `TextAnalyzer` 里的分词器往往要 `Clone`。**而零大小的结构克隆不花代价。**

### `params` 的类型是一个「万能」值

`serde_json::Value` 能装 JSON 里任何一种值。选它而不是「一个字符串」或「一个具体结构」，是为了让不同的插件用同一个字段承载各自不同的配置。

**这条「万能」带来的代价是 tantivy 无从校验**：它不知道某个 `type_name` 对应的 `params` 应该长什么样——**那件事只有消费的插件知道**。

`EmptyTokenStream` 是 `pub` 的（不是 `pub(crate)`），而 `EmptyTokenizer` 是 `pub(crate)`——**于是外部可以构造一个空流但不能直接构造空分词器**。

`CustomOptions` 的派生列表是 `Clone, Debug, PartialEq, Serialize, Deserialize, Default`——**有 `Default`**，于是「一个空的自定义选项」也可构造。

`Token` 的默认值是什么？本页没有展开它的源码——但 `#[derive(Default)]` 能成立，说明 `Token` 实现了 `Default`。

`CustomOptions` 是 `pub` 的、`EmptyTokenizer` 是 `pub(crate)` 的——**可见性不同，说明前者是对外的 schema 元数据、后者只是本 crate 内部的实现细节**。

`EmptyTokenizer` 没有字段——那个 `Token` 字段属于它返回的流、不属于分词器自身。

两个 `Empty*` 类型都只在 crate 内部有意义，而 `CustomOptions` 是对外公开的 schema 元数据。

两个 `Empty*` 都不派生 `PartialEq`——于是拿两个空流去比是不允许的。
## 怎么实现的

### `advance` 恒 `false` 与 `token_mut` 的可写

`EmptyTokenStream` 同时提供 `token(&self)` 与 `token_mut(&mut self)`——**两者的区别是可变性**。

**`token_mut` 在这条空流上毫无意义**（没有任何词元会被消费），但 trait 要求它存在。**它的实现就是返回 `&mut self.token`**——那个默认词元的可变借用。

**这条「实现存在但没有意义」也说明了为什么得存那个字段**：`token_mut` 也要返回 `&mut Token`。

### 测试只断言了一件事

文件末尾的测试：

```
let mut tokenizer = super::EmptyTokenizer;
let mut empty = tokenizer.token_stream("whatever string");
assert!(!empty.advance());
```

**只断言「`advance` 返回 `false`」**——没有断言 `token()` 返回什么。**因为那个值没有语义**（只是一个占位）。

**「测试只测有意义的东西」这条在这处很典型**：若把 `token` 的返回值也写进断言，就等于给一个不该有契约的东西定了契约。


这条文件里两个类型都带 `Serialize`/`Deserialize` 派生（`CustomOptions` 的派生列表里有）——**于是它可以直接作为 schema 元数据的一部分写进 JSON**。

`CustomOptions::new` 是个纯构造器——**没有任何校验**：不查 `type_name` 是否为空、不查 `params` 是否该有某个字段。**这些事都推给了消费插件。**

两个 `Empty*` 类型的 `Debug`/`PartialEq` 这些派生都没有——**它们只实现了必须实现的那两个 trait**。
## 一次操作里数据怎么变

设一个消费方按惯例遍历一个 `EmptyTokenStream`：

```
while stream.advance() { ... stream.token() ... }
```

`advance()` 一上来就返回 `false`，**循环体一次也不进**。于是消费方看到零个词元——**与「文本为空」的结果相同**。

再看 `CustomOptions` 的一次往返。构造 `CustomOptions::new("my_type", json!({"k": 1}))`：`type_name` 是 `"my_type"`、`params` 是那个对象。**序列化时 `params` 不是 `Null`，于是那个键照常被写出**。

若某处构造 `CustomOptions::new("my_type", Value::Null)`：序列化时 `skip_serializing_if` 命中、**`params` 这个键不出现**。反序列化那一份少了 `params` 的 JSON 时，`#[serde(default)]` 把它填成 `Value::Null`——**回到同一个值**。

**这就是「null 与缺省等价」的往返成立**：`Null` → 不写 → 读回 `Null`。

若有人手工写一份 `{"type_name": "my_type", "params": null}` 交给反序列化：它读出来也是 `Value::Null`。**这条也能被读入**。


第六个场景是「`token_mut` 被调用」：某处拿到 `&mut self.token` 改了一次。**这改动不产生任何效果**——因为 `advance` 仍返回 `false`，消费方不会去读它。

第七条是「`EmptyTokenizer` 被克隆」：它零大小、`Clone` 的实现只是复制一个空结构。

第八个场景是「文档里有一个自定义字段、但没装插件」：tantivy 的内置组件不认识这个类型，于是它不会被建倒排、不会被存。**读出来的文档里这个字段可能就没了**——直到某个装了插件的段去读它。

第九个场景是「`type_name` 写错」：插件按名匹配不到、就不会认领那些值。**tantivy 不会报错**（它只存名字、不校验），于是这是静默的。

第十个场景是「`CustomOptions` 被放进一个 schema 再读出来」：`type_name` 与 `params` 都原样往返——**`params` 是 `Value`、`type_name` 是 `String`，两者都可序列化。**

第十一个场景是「用空分词器走一遍分析」：分词器返回空流、后续的过滤器（若有）拿到零个词元、整条分析链产出零个词元。**这与「分析器不存在」的不同在于：这条不报错、只是什么都不产出。**

第十二个场景是「`params` 被设为 `Value::Null`」：序列化不写 `params` 键、反序列化回填成 `Value::Null`——**往返不变**。

第十三个场景是「同一个空流被反复 `advance`」：每次都返回 `false`、没有内部状态变化。
## 关键取舍

- **空分词器的 `advance` 恒 `false`。** 消费方循环不进；代价是「拿什么文本都没产出」这个结果要看代码才知道。
- **空流里存一个 `Token` 字段。** `token`/`token_mut` 两个方法能返回引用；代价是冗余字段。
- **`CustomOptions` 的 `params` 是任意 JSON。** 插件可放任意配置；代价是 tantivy 无法校验它。
- **`params` 带 `serde(default)`。** 旧数据缺字段不报错；代价是「缺省」与「显式 null」在内存里不可区分。
- **`params` 带 `skip_serializing_if is_null`。** 没有参数就不写键；代价是写出物里「没有这个键」代表「没有参数」。
- **`type_name` 是插件认领的唯一线索。** 匹配靠它；代价是「两个插件都用同一个名字」会冲突。
- **`new` 用 `Into<String>`。** 调用方传 `&str` 或 `String` 都行；代价是函数体里要做一次 `.into()`。
- **测试只断言 `advance`。** 不给无意义的返回值定契约；代价是少了一条「token 是默认值」的断言（那属实现细节）。


八条取舍的共同背景是**这两个类型都是「留白」**：一个不产出、一个不解释。它们存在是为了让接口完整，而不是为了做工作。

回过头看，这一页最有意思的一条是「为空流的输出定了一个类型但不定契约」——`token` 返回引用、但那个引用没有语义。
## 边界与常见误解

- **`EmptyTokenStream::advance` 恒 `false`。** 按惯例写的循环一次也进不了。
- **空流里那个 `Token` 字段永远取不到。** 它只是给 `token`/`token_mut` 一个可借用的东西。
- **`CustomOptions` 的字段不会被内置组件索引。** 内置组件视它为 opaque。
- **`params` 的「缺省」与「null」等价。** 两条注解让往返不变。
- **写出物里没有 `params` 键代表「没有参数」。** 不是漏写。
- **`type_name` 是插件认领的唯一线索。** 重名会冲突。
- **`TextAnalyzer::default()` 是空分词器。** 它与「名字取不到报错」是两条不同语义。

- **改 `token_mut` 返回的那个词元没有任何效果。** 因为没有词元会被消费。
- **`EmptyTokenizer` 零大小且可克隆。** 克隆不花代价。
- **没装插件时自定义字段的值不会被建索引。** 内置组件视它为 opaque。
- **`type_name` 写错是静默的。** tantivy 只存不校验。
- **`EmptyTokenizer` 是 `pub(crate)`、`EmptyTokenStream` 是 `pub`。** 外部能造空流、不能造空分词器。
- **`CustomOptions::new` 不做任何校验。** 校验推给消费插件。
- **走空分词器不报错、只是零产出。** 与「分析器不存在」是两回事。
- **`Value::Null` 与「没有 params 键」在往返后是同一个值。**
- **空流反复 `advance` 结果不变。** 没有内部状态可改。
- **空分词器不带 `Token` 字段。** 那个字段属于它返回的流。
- **同一个空流被反复推进结果不变。** 每次都是否。
- **`CustomOptions` 带 `Default` 派生。** 一个全空的选项也可构造。
## 源码落点

- [`EmptyTokenizer` 与 `token_stream`](/D:/opensource-repos/search/tantivy/src/tokenizer/empty_tokenizer.rs#L4-L11)：`#[derive(Clone)] pub(crate) struct EmptyTokenizer;`、`token_stream` 恒返回 `EmptyTokenStream::default()`、下划线开头的文本参数。
- [`EmptyTokenStream` 的两个方法与那个字段](/D:/opensource-repos/search/tantivy/src/tokenizer/empty_tokenizer.rs#L13-L32)：`#[derive(Default)]`、`advance` 恒 `false`、`token` 与 `token_mut` 各返回引用。
- [只断言 `advance` 的测试](/D:/opensource-repos/search/tantivy/src/tokenizer/empty_tokenizer.rs#L34-L45)：`assert!(!empty.advance())` 是唯一一条断言。
- [`CustomOptions` 的两个字段](/D:/opensource-repos/search/tantivy/src/schema/custom_options.rs#L10-L18)：`type_name: String`、`params: serde_json::Value`、以及那两条 `serde` 注解。
- [「opaque to」那段文档](/D:/opensource-repos/search/tantivy/src/schema/custom_options.rs#L3-L9)：`SegmentPlugin` 匹配 `type_name`、「never indexed, stored, or turned into fast fields」、`params` 由消费插件解释。
- [`new` 与两个访问器](/D:/opensource-repos/search/tantivy/src/schema/custom_options.rs#L20-L32)：`new<T: Into<String>>`、`type_name()` 与 `params()`。

## 参考

- [Tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`src/tokenizer/empty_tokenizer.rs` 与 `src/schema/custom_options.rs`，本页所有符号的出处。
- [Serde 的 `skip_serializing_if`](https://serde.rs/field-attrs.html)：本页只用它确认「该属性在序列化时按条件跳过字段」这条行为。

## 与主核 / AI 的关系

这是「把『空』表达成一种明确语义」的一组做法：一个恒 `false` 的推进方法、一个被接口逼出来的占位字段、以及两条让「null」与「缺省」等价的注解。需要记住的三条边界是——空流里那个 `Token` 字段没有语义、`params` 的缺键与 null 在内存里不可区分、以及 `type_name` 是插件认领的唯一线索。把第二条当成「能分辨有没有传参数」，会在两个本该等价的值上看到同一个东西。
