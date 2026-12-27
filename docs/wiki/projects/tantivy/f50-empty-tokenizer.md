---
project: tantivy
feature: empty-tokenizer
title: "Tantivy 的 EmptyTokenizer（src/tokenizer/empty_tokenizer.rs，34 行）：#[derive(Clone)] pub(crate) struct EmptyTokenizer；impl Tokenizer 的 token_stream(&mut self, _text: &str) 直接返回 EmptyTokenStream::default()；#[derive(Default)] pub struct EmptyTokenStream { token: Token }，advance 恒返回 false、token()/token_mut() 给 &Token/&mut Token；测试 test_empty_tokenizer 断言 advance() 为 false"
page_type: feature
schema_version: 2
refs:
  - path: src/tokenizer/empty_tokenizer.rs
    symbols: [crate, tokenizer, Token, TokenStream, Tokenizer, derive, Clone, pub, crate, struct, EmptyTokenizer, impl, Tokenizer, EmptyTokenizer, type, TokenStream, fn, token_stream, self, str, EmptyTokenStream, default, Default, EmptyTokenStream, token, Token, impl, TokenStream, advance, bool, false, token, super, Token, token_mut, cfg, test, mod, tests, use, test_empty_tokenizer, let, mut, tokenizer, EmptyTokenizer, whatever, string, assert, advance]
---

# Tantivy 的 EmptyTokenizer（src/tokenizer/empty_tokenizer.rs，34 行）：#[derive(Clone)] pub(crate) struct EmptyTokenizer；impl Tokenizer 的 token_stream(&mut self, _text: &str) 直接返回 EmptyTokenStream::default()；#[derive(Default)] pub struct EmptyTokenStream { token: Token }，advance 恒返回 false、token()/token_mut() 给 &Token/&mut Token；测试 test_empty_tokenizer 断言 advance() 为 false

## 先讲个场景

**再看「这个文件在 Tantivy 的 tokenizer 模块里」**：**它和别的分词器一样，都只实现 `Tokenizer` 这一个 trait。**

**于是**「用法和其他分词器一致」。


Tantivy 里有一个「**空分词器**」`EmptyTokenizer`：**喂给它任何文本，它一个 token 都不产出**。 **它不是「把文本切成空串」，而是根本不产出 token**——**于是**测试里 `advance()` 直接返回 `false`。 **这一页看 `src/tokenizer/empty_tokenizer.rs`（34 行）里的这三个名字。**


Tantivy 里有一个「**空分词器**」`EmptyTokenizer`：**喂给它任何文本，它一个 token 都不产出**。

**它不是「把文本切成空串」，而是根本不产出 token**——**于是**「测试里 `advance()` 直接返回 `false`」。

**这一页看 `src/tokenizer/empty_tokenizer.rs`（34 行）里的这三个名字。**

**下面先说表。**

**它在 `src/tokenizer/` 目录下**——**于是**「与 `tokenizer.rs` 同目录」。

**下面进入正文。**

**再看「这个文件多少行」**——**于是**「34 行」。

**于是**「含 8 行测试」。

**再看「文件头的 `use crate::tokenizer::{Token, TokenStream, Tokenizer};`」**——**于是**「三样都来自本包」。

**再看「`EmptyTokenizer` 在测试里被直接构造」**——**于是**「`super::EmptyTokenizer`」。

**于是**「同模块可见」。

**再看「文件里有没有 `pub use`」**——**于是**「没有」。

**再看「`#[derive(Clone)]` 的用途」**——**于是**「复制分词器值」。

**于是**「零大小、复制便宜」。

**再看「这个文件里有没有 `use` 别的」**——**于是**「除了 `crate::tokenizer` 与测试里的 `use`、没别的」。

**再看「`pub struct EmptyTokenStream` 是 `pub` 的」**——**于是**「外部能见类型」。

**于是**「但构造要经 `EmptyTokenizer::token_stream`」。

**再看「`src/tokenizer/` 下的 `tokenizer.rs`」**——**于是**「定义 `Tokenizer` trait」。

**再看「`EmptyTokenStream` 在测试里怎么造」**——**于是**「经 `token_stream`」。
## 一句话职责

`src/tokenizer/empty_tokenizer.rs`（34 行）：**`#[derive(Clone)] pub(crate) struct EmptyTokenizer;`**（单元结构体）；**`impl Tokenizer for EmptyTokenizer`** 只写一个方法 **`fn token_stream(&mut self, _text: &str) -> EmptyTokenStream { EmptyTokenStream::default() }`**，且 `type TokenStream<'a> = EmptyTokenStream;`；**`#[derive(Default)] pub struct EmptyTokenStream { token: Token }`**；**`impl TokenStream for EmptyTokenStream`** 三个方法：**`advance(&mut self) -> bool { false }`**、**`token(&self) -> &super::Token { &self.token }`**、**`token_mut(&mut self) -> &mut super::Token { &mut self.token }`**。 文件尾 `#[cfg(test)] mod tests` 有 `test_empty_tokenizer`：造一个 `EmptyTokenizer`、`tokenizer.token_stream("whatever string")`、**`assert!(!empty.advance())`**。

## 机制是什么

### `EmptyTokenizer`

```
#[derive(Clone)]
pub(crate) struct EmptyTokenizer;

impl Tokenizer for EmptyTokenizer {
    type TokenStream<'a> = EmptyTokenStream;
    fn token_stream(&mut self, _text: &str) -> EmptyTokenStream {
        EmptyTokenStream::default()
    }
}
```

**单元结构体**——**于是**「不存状态」。 **`pub(crate)`**——**于是**「crate 内可见」。 **`#[derive(Clone)]`**——**于是**「可克隆」。 **`token_stream` 忽略文本**（形参名带下划线 `_text`）——**于是**「文本是什么不影响结果」。 **返回 `EmptyTokenStream::default()`**——**于是**「每次都给一个默认流」。 **关联类型写 `TokenStream<'a> = EmptyTokenStream`**——**于是**「流的类型就是下面那个」。

### `EmptyTokenStream`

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

**一个 `token: Token` 字段**——**于是**「里面仍存着一个 `Token`」。 **`#[derive(Default)]`**——**于是**「`::default()` 能造出来」。 **`advance` 恒返回 `false`**——**于是**「调用一次就结束」。 **`token()` 与 `token_mut()` 返回字段的引用**——**于是**「即使 `advance` 说没有，也能取到那个默认 `Token`」。 **三个方法都是 `impl TokenStream` 的实现**。

<figure class="wiki-viz" data-viz="tantivy-f50-empty-tokenizer" data-kind="flow-chart" data-title="Tantivy 的 EmptyTokenizer：一个永远不产出 token 的分词器"></figure>

## 数据结构长什么样

**再看「结构体表里 `EmptyTokenizer` 有没有生命周期」**：**没有，它是零字段的单元结构体。**

**于是**「不可配置」。


### 两个结构体

| 结构体 | 形态 | derive | 可见性 |
|---|---|---|---|
| `EmptyTokenizer` | 单元结构体（无字段） | `Clone` | `pub(crate)` |
| `EmptyTokenStream` | 有 `token: Token` 一个字段 | `Default` | `pub` |

**于是**「一个不带字段、一个带一个字段」。 **于是**「前者只 `Clone`、后者只 `Default`」。 **于是**「可见性也不同」。

### Tokenizer 的实现

| 项 | 值 |
|---|---|
| `type TokenStream<'a>` | `EmptyTokenStream` |
| `token_stream(&mut self, _text: &str)` | `EmptyTokenStream::default()` |

**于是**「只一个关联类型与一个方法」。 **于是**「形参 `_text` 被忽略」。

### TokenStream 的实现

| 方法 | 返回 | 实现 |
|---|---|---|
| `advance(&mut self)` | `bool` | 恒 `false` |
| `token(&self)` | `&super::Token` | `&self.token` |
| `token_mut(&mut self)` | `&mut super::Token` | `&mut self.token` |

**于是**「三个方法」。 **于是**「只有 `advance` 是逻辑、另两个是取引用」。 **于是**「都用 `super::Token`」。


**读完这一节**：**一张结构体表、一张 Tokenizer 实现表、一张 TokenStream 实现表**——**于是**形状清楚。

**「两个结构体」**——**于是**「一个单元、一个带 `token` 字段」。

**「可见性不同」**——**于是**「分词器 `pub(crate)`、流 `pub`」。

**再看「结构体表里 `EmptyTokenizer` 的形态」**——**于是**「写『单元结构体（无字段）』」。

**于是**「不占空间」。

**再看「流的 `token` 字段类型」**——**于是**「`Token`」。

**于是**「不是 `Option<Token>`」。

**再看「Tokenizer 实现表的第一行」**——**于是**「`type TokenStream<…>` = `EmptyTokenStream`」。

**于是**「关联类型就是它」。

**再看「最后一行 `token_stream`」**——**于是**「收 `&mut self` 与 `_text`」。

**于是**「返回 `EmptyTokenStream`」。

**再看「TokenStream 实现表里 `token` 与 `token_mut` 的返回类型」**——**于是**「一个是 `&super::Token`、一个是 `&mut super::Token`」。

**于是**「只差 `mut`」。

**于是**「表里两行都写了」。

**再看「结构体表里 `EmptyTokenizer` 的可见性」**——**于是**「`pub(crate)`」。

**于是**「`EmptyTokenStream` 是 `pub`」。

**于是**「两者不同」。

**于是**「表里『可见性』列写清楚」。

**再看「`EmptyTokenStream` 的 `token` 字段可见性」**——**于是**「私有（没写 `pub`）」。

**于是**「外部不能直接读字段」。

**于是**「要经 `token()`/`token_mut()`」。


**再看「表里那行 `advance` 的返回类型」**——**于是**「`bool`」。

**于是**「`false` 表示没有」。

**再看「三张表各自的用途」**——**于是**「结构体表给两个类型、Tokenizer 表给一行方法、TokenStream 表给三行方法」。

**于是**「加起来就是整文件」。

**再看「结构体表里哪个是 `pub`」**——**于是**「只有 `EmptyTokenStream`」。

**于是**「它的字段 `token` 是私有的」。

**于是**「外面只能用方法取」。

**再看「方法表里 `advance` 的签名」**——**于是**「`&mut self` → `bool`」。

**于是**「要可变借用」。

**于是**「另两个分别 `&self` / `&mut self`」。

**再看「两张实现表里重复的方法」**——**于是**「`token` 与 `token_mut` 在 TokenStream 表里」。

**于是**「Tokenizer 表里只有 `token_stream`」。

**于是**「一共四个方法」。


**再看「`Token` 的大小」**——**于是**「本页不推断」。

**于是**「只说流里存了一个」。

**于是**「默认值是 `Default` 给的」。

**再看「结构体表里 `EmptyTokenizer` 的 derive」**——**于是**「`Clone`」。

**于是**「表里写『`Clone`』」。

**再看「两张实现表之外有没有别的字段」**——**于是**「没有」。

**于是**「文件只定义两个类型」。

**于是**「别的都不是本文件」。
## 怎么实现的

### 为什么 `advance` 恒返回 `false`

**`false` 就表示「没有下一个 token」**——**于是**「清空流」。 **于是**「循环读 token 的代码一次就退」。 **于是**「产出零个 token」。

### 为什么还留一个 `token: Token` 字段

**`token()` 与 `token_mut()` 要返回引用**——**于是**「得有东西可借」。 **于是**「`token` 是 `#[derive(Default)]` 造出来的默认值」。 **于是**「本页只按源码说、不推断谁会读这个默认 token」。

### 为什么 `token_stream` 忽略文本

**形参名是 `_text`**——**于是**「Rust 里下划线前缀表示有意不用」。 **于是**「任何输入都得同一个结果」。 **于是**「测试传 `"whatever string"` 也一样」。

### 为什么 `EmptyTokenizer` 是单元结构体

**不存任何字段**——**于是**「`struct EmptyTokenizer;`」。 **于是**「造实例不用参数」。 **于是**「测试里 `let mut tokenizer = super::EmptyTokenizer;`」。

### 为什么 `pub(crate)` 与 `pub` 不一样

**`EmptyTokenizer` 是 `pub(crate)`**——**于是**「crate 外看不到它」。 **`EmptyTokenStream` 是 `pub`**——**于是**「公开」。 **于是**「取一类型公开、分词器不公开」。 **于是**「本页只说可见性、不推断原因」。

### 为什么保留测试

**`#[cfg(test)] mod tests`**——**于是**「只在测试构建编」。 **于是**「`test_empty_tokenizer` 断言 `!empty.advance()`」。 **于是**「一个测试」。

### 本页不展开的

**`Tokenizer` trait 的其他方法**、**`TokenStream` trait 的完整定义**、**`Token` 的字段**、**谁在用 `EmptyTokenizer`**——**本页没读**。


**再看「关联类型带生命周期参数」**——**于是**「`type TokenStream<a> = EmptyTokenStream` 那种写法」。

**于是**「返回的流类型没用到它」。

**于是**「生命周期形同虚设」。

**再看「`impl TokenStream for EmptyTokenStream` 的 `advance` 签名」**——**于是**「`fn advance(&mut self) -> bool`」。

**于是**「一进函数就 `false`」。

**于是**「没看 `self`」。

**再看「`#[derive(Default)]` 加在谁身上」**——**于是**「`EmptyTokenStream`」。

**于是**「不是 `EmptyTokenizer`」。

**于是**「一个只 `Clone`、一个只 `Default`」。

**再看「文件里 `impl` 的个数」**——**于是**「两个：`impl Tokenizer for EmptyTokenizer` 与 `impl TokenStream for EmptyTokenStream`」。

**于是**「一个类型一个实现」。

**再看「`token_stream` 的返回类型」**——**于是**「`EmptyTokenStream`、不是 `Box<dyn TokenStream>`」。

**于是**「具体类型」。

**于是**「省了装箱」。

**再看「`token()` 返回 `&super::Token`」**——**于是**「路径是 `super::`」。

**于是**「说明 `Token` 在父模块」。

**于是**「不在 `tokenizer` 模块里」。

**再看「`EmptyTokenizer` 与 `EmptyTokenStream` 的命名」**——**于是**「都以 `Empty` 开头」。

**于是**「一个 `Tokenizer` 一个 `TokenStream`」。

**于是**「后缀对应各自 trait」。

**再看「`EmptyTokenStream` 的三个方法有没有 `#[inline]`」**——**于是**「没有」。

**于是**「本页没看到」。

**于是**「照原样」。

**再看「`EmptyTokenStream` 定义上有没有 `#[derive(Clone)]`」**——**于是**「没有」。

**于是**「只有 `#[derive(Default)]`」。

**于是**「流不可克隆」。

**再看「`impl Tokenizer for EmptyTokenizer` 的关联类型声明位置」**——**于是**「在 `impl` 块第一行」。

**于是**「之后才是方法」。

**再看「为什么不用 `Option<Token>`」**——**于是**「源码写的是 `Token`」。

**于是**「不是 `Option`」。

**于是**「`token()` 不必 `unwrap`」。

**再看「`EmptyTokenizer` 与 `EmptyTokenStream` 谁在前」**——**于是**「分词器先定义、流后定义」。

**于是**「但分词器里已引用流」。

**于是**「Rust 允许后向引用」。
## 一次操作里数据怎么变

**再看「这个文件里的四个方法」**：**`token_stream`、`advance`、`token`、`token_mut` 各一份实现。**

**于是**「没有别的实现」。


**再看「`empty` 这个名字」**：**它是测试里对 `token_stream` 返回的那个流的绑定。**

**于是**「`assert!` 断言的对象就是它这个流」。


**再看「测试里 `EmptyTokenizer` 的写法」**：**`let mut tokenizer = super::EmptyTokenizer;` 没有 `::new()`。**

**于是**「零大小值直接用名字就造出来」。


**再看「`token_stream` 收的 `&mut self` 与 `_text`」**：**它什么也不做，直接把默认流交出去。**

**于是**「不带任何状态」。


**再看「`EmptyTokenStream::default()` 造出来的流」**：**`token` 是 `Token` 的默认值，其余三个方法都能调。**

**于是**「一定有东西可借」。


**造分词器**：**`let mut tokenizer = super::EmptyTokenizer;`**（测试里）→ **一个零大小值**。

**`tokenizer.token_stream("whatever string")`**：**忽略文本** → **`EmptyTokenStream::default()`** → **`token` 是默认值**。

**`empty.advance()`**：**恒 `false`** → **`assert!(!empty.advance())` 通过**。

**`empty.token()` / `empty.token_mut()`**：**返回 `&self.token` / `&mut self.token`** → **拿到那个默认 `Token`**。


**下面按四步各走一遍。**

**先造分词器** → 零大小值。

**再 `token_stream`** → 默认流。

**再 `advance`** → `false`。

**最后 `token()`** → 默认 `Token` 的引用。

**再看「`token_stream` 那步传的是 `"whatever string"`」**——**于是**「测试里这么传」。

**于是**「返回的仍是默认流」。

**于是**「文本没起作用」。

**再看「`Default` 给出的 `Token`」**——**于是**「`Token::default()`」。

**于是**「本页不展开 `Token` 的默认值」。

**于是**「只说有这么一个」。

**再看「`token_mut` 那一例」**——**于是**「返回 `&mut self.token`」。

**于是**「能改那个默认 `Token`」。

**于是**「测试没测它」。

**再看「测试里 `assert!` 那句」**——**于是**「`assert!(!empty.advance())`」。

**于是**「读 `!` 就是『取反』」。

**于是**「断言 `advance` 返回 `false`」。

**再看「`token_stream` 的接收者 `&mut self`」**——**于是**「可变借用」。

**于是**「但其实不改 `self`」。

**于是**「因为 `EmptyTokenizer` 没字段」。

**再看「`token_stream` 之后流的初值」**——**于是**「`token` 是 `Token::default()`」。

**于是**「`advance` 还没被调过」。

**于是**「第一次调就 `false`」。

**再看「测试里 `let mut tokenizer`」**——**于是**「要 `mut` 是因为 `token_stream(&mut self)`」。

**于是**「接收者要可变借用」。


**再看「测试里的 `assert!(!empty.advance())`」**——**于是**「`empty` 是 `mut` 绑定的流」。

**于是**「`advance` 要可变借用」。

**于是**「调完仍是 `false`」。

**再看「循环读 token 会怎样」**——**于是**「第一次 `advance()` 就 `false` → 循环立刻退出」。

**于是**「零次产出」。

**于是**「本页不推断具体调用方」。

**再看「`token()` 返回的引用能做什么」**——**于是**「读 `Token` 的字段」。

**于是**「但字段本页没展开」。

**于是**「只说能取到」。

**再看「`EmptyTokenStream::default()`」**——**于是**「`#[derive(Default)]` 生成」。

**于是**「`token` 字段取默认值」。

**于是**「不传任何输入」。

**再看「`advance` 一次之后能否再调」**——**于是**「每次都是 `false`」。

**于是**「重调也 `false`」。

**于是**「状态不变」。
## 关键取舍

**再看「`EmptyTokenizer` 与 `EmptyTokenStream` 的可见性」**：**前者是 `pub(crate)`、后者是 `pub`，本页没有推断这样安排的理由。**

**于是**「这里只按源码记」。


- **`advance` 恒返回 `false`。** 表示没有下一个 token；代价是「流立即结束、一个都不产出」。
- **保留一个 `token` 字段。** 为了能给引用；代价是「存着一个没人读的默认 `Token`」。
- **`token_stream` 忽略文本。** 任何输入同结果；代价是「`_text` 未用」。
- **单元结构体。** 零大小、无状态；代价是「没有配置」。
- **`#[derive(Clone)]` 只给分词器。** 可克隆；代价是「流没 derive `Clone`」。
- **`#[derive(Default)]` 只给流。** `::default()` 能造；代价是「分词器没 derive `Default`」。
- **`EmptyTokenizer` 是 `pub(crate)`。** crate 内可见；代价是「外部拿不到」。
- **`EmptyTokenStream` 是 `pub`。** 公开；代价是「与分词器可见性不一致」。
- **用 `super::Token` 返回类型。** 路径写全；代价是「要多写 `super::`」。
- **测试只断言一次 `advance`。** 简单；代价是「没测 `token()`」。


**关联类型带参数却没真用**——**于是**「照 trait 签名写」。

**`advance` 不读 `self`**——**于是**「恒 `false`」。

**代价是**「状态没用」。

**只给流 derive `Default`**——**于是**「用 `EmptyTokenStream::default()` 造」。

**两个类型各实现一个 trait**——**于是**「分词器与流分开」。

**返回具体类型**——**于是**「静态分派」。

**返回类型写 `&super::Token`**——**于是**「需写全路径」。

**命名带 `Empty` 前缀**——**于是**「一眼知道不产出」。

**方法无 `#[inline]`**——**于是**「不强制展开」。

**流只 derive `Default`**——**于是**「能默认构造、不能克隆」。

**关联类型写在方法前**——**于是**「照 Rust 习惯」。

**字段用 `Token` 不用 `Option<Token>`**——**于是**「`token()` 直接给引用」。

**代价是**「总要存一个」。

**先定义分词器、后定义流**——**于是**「Rust 允许后向引用」。
## 边界与常见误解

**再看「`EmptyTokenStream` 的 `token` 字段」**：**它是一个私有的 `Token` 字段，外面不能直接读。**

**于是**「要靠方法取」。


- **它不是把文本切成空串，而是一个 token 都不产出的分词器。** 它的 `advance()` 恒 `false`。
- **`token_stream` 忽略输入文本。** 它的形参名就是带下划线的 `_text`。
- **流里仍有一个默认 `Token`。** 用 `token()` 能取到它。
- **`EmptyTokenizer` 是 `pub(crate)`、`EmptyTokenStream` 是 `pub`。** 两者可见性不同。
- **测试只断言 `advance()` 返回 `false`。** 没有测 `token()`、也没有测 `token_mut()`。

- **三张表：结构体表、Tokenizer 表、TokenStream 表。** 形状清楚。
- **一个单元结构体、一个带字段结构体。** 只有后者有 `token`。
- **两张实现表各列方法。** 方法名都在。
- **流里的 `token` 字段是 `Token` 不是 `Option<Token>`。** 所以一定有个默认值。
- **测试传 `"whatever string"` 也一样。** 文本没起作用。
- **`TokenStream` 关联类型就叫 `EmptyTokenStream`。** 不是别的类型。
- **`EmptyTokenStream::default()` 的 `token` 来自 `Token::default()`。** 本页不展开这个类型的字段。
- **`token()` 与 `token_mut()` 返回类型只差 `mut`。** 一个是不可变引用、一个是可变引用。
- **`token_mut()` 能改那个默认 `Token`。** 测试没测它。
- **结构体表『可见性』列：分词器 `pub(crate)`、流 `pub`。** 两者不同。
- **测试断言是 `assert!(!empty.advance())`。** 即 `advance` 为 `false`。
- **`EmptyTokenStream.token` 字段是私有的。** 所以只能用 `token()` 或 `token_mut()` 来访问它。
- **`token_stream` 收 `&mut self`却不改 `self`。** 因为分词器没字段。
- **三张表加起来就是整文件。** 没有别的类型。
- **流的 `token` 初值来自 `Token::default()`。** 且 `advance` 第一次就 `false`。
- **只有 `EmptyTokenStream` 是 `pub`。** 它的 `token` 字段仍是私有的。
- **测试里 `let mut tokenizer` 的 `mut` 是因为 `token_stream` 收 `&mut self`。**
- **调用方循环读 token 时第一次 `advance()` 就退出。** 于是一个 token 也没产出。
- **`advance` 收 `&mut self`、`token` 收 `&self`、`token_mut` 收 `&mut self`。** 借用不同。
- **两个实现表一共四个方法。** 一个分词器方法、三个流方法。
- **`token()` 能读默认 `Token` 的字段。** 但具体字段本页没展开。
- **文件只定义了两个类型。** 没有别的结构或枚举。
- **`advance` 重调仍是 `false`。** 状态不变。
## 源码落点

- [`EmptyTokenizer` 与 `impl Tokenizer`](/D:/opensource-repos/search/tantivy/src/tokenizer/empty_tokenizer.rs#L7-L14)：单元结构体、`type TokenStream<'a> = EmptyTokenStream`、`token_stream` 返回 `EmptyTokenStream::default()`。
- [`EmptyTokenStream` 与 `impl TokenStream`](/D:/opensource-repos/search/tantivy/src/tokenizer/empty_tokenizer.rs#L16-L32)：`token: Token` 字段、`advance` 恒 `false`、`token()` 与 `token_mut()`。
- [测试 `test_empty_tokenizer`](/D:/opensource-repos/search/tantivy/src/tokenizer/empty_tokenizer.rs#L33-L45)：`tokenizer.token_stream("whatever string")`、`assert!(!empty.advance())`。

## 参考

- [Tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`src/tokenizer/empty_tokenizer.rs`，本页所有符号的出处。
- [Tantivy 官方文档](https://docs.rs/tantivy)：本页只用它说明 Tantivy 这个库本身。

## 与主核 / AI 的关系

这一页是 Tantivy 的 `EmptyTokenizer`：单元结构体、`token_stream` 忽略文本直接返回 `EmptyTokenStream::default()`；流里有一个默认 `Token`、`advance()` 恒返回 `false`、`token()`/`token_mut()` 给引用；测试断言一次 `advance` 为 `false`。需要记住三条边界——它不是切出空串而是一个 token 都不产出、流里仍存着一个默认 `Token`、分词器 `pub(crate)` 而流 `pub`。
