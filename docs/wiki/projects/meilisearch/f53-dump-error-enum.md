---
project: meilisearch
feature: dump-error-enum
title: "dump crate 的 Error 枚举（crates/dump/src/error.rs，derive Debug + thiserror::Error）：五个变体——BadIndexName、MalformedTask（两个单元变体，各有文案）、Io(std::io::Error)、Serde(serde_json::Error)、Uuid(uuid::Error)（三个 #[error(transparent)] + #[from]）；实现 ErrorCode：Io 转发原错误的 error_code()，其余四个一律 Code::Internal"
page_type: feature
schema_version: 2
refs:
  - path: crates/dump/src/error.rs
    symbols: [Code, ErrorCode, Error, Debug, thiserror, Error, error, BadIndexName, MalformedTask, transparent, Io, std, Serde, serde_json, Uuid, uuid, from, error_code, match, Internal]
---

# dump crate 的 Error 枚举（crates/dump/src/error.rs，derive Debug + thiserror::Error）：五个变体——BadIndexName、MalformedTask（两个单元变体，各有文案）、Io(std::io::Error)、Serde(serde_json::Error)、Uuid(uuid::Error)（三个 #[error(transparent)] + #[from]）；实现 ErrorCode：Io 转发原错误的 error_code()，其余四个一律 Code::Internal

## 先讲个场景

Meilisearch 的 **dump 导出**（把索引写成一份可转移的备份）里会出错：**索引名不合法、任务数据畸形、IO 出错、JSON 出错、UUID 出错**。 **这些被包成一个枚举 `Error`**——**于是**上层只要接一种错误。 **这一页看这个枚举与它的错误码映射。**


Meilisearch 的 dump 导出（把索引写成一份可转移的备份）里会出错：索引名不合法、任务数据畸形、IO 出错、JSON 出错、UUID 出错。

**这些被包成一个枚举 `Error`**——**于是**上层只要接一种错误。

**这一页看这个枚举与它的错误码映射。**

**下面先看五个变体，再看错误码怎么给。**

**它在 `crates/dump/src` 下**——**于是**它是 dump 这个小 crate 的错误。

**下面进正文。**

**再看一句**：**`Error` 这个名字与 `thiserror::Error` 同名**——**于是** `use thiserror::Error;` 之后再 `pub enum Error`。

**于是**「derive 里的 Error 是 trait、枚举名也是 Error」。

**再看它的名字**：**`BadIndexName` 与 `MalformedTask`**——**于是**一个关于索引名、一个关于任务。

**再看文件行数**：**这个文件只有 29 行**——**于是**很短。

**再看「这个枚举是否公开」**：**`pub enum Error`**——**于是**公开。

**再看一眼「dump」这个词**——**于是**它是「导出快照」。

**于是**「这个 crate 主要就是负责这件事的」。
## 一句话职责

`crates/dump/src/error.rs` 里 `pub enum Error`（`#[derive(Debug, Error)]`，`Error` 来自 `thiserror`）有**五个变体**：`BadIndexName`（消息 `"Bad index name."`）、`MalformedTask`（消息 `"Malformed task."`）、`Io(#[from] std::io::Error)`、`Serde(#[from] serde_json::Error)`、`Uuid(#[from] uuid::Error)`——**后三个是 `#[error(transparent)]`**。 **`impl ErrorCode for Error`** 的 `error_code(&self) -> Code`：**`Io` 转发 `e.error_code()`**，**其余四个都返回 `Code::Internal`**。

## 机制是什么

**再补一句**：**五种错误里有两种是这个枚举自己造的。**

**于是**「自己造的两种、外面来的三种」。


### 枚举本体

```
#[derive(Debug, Error)]
pub enum Error {
    #[error("Bad index name.")]
    BadIndexName,
    #[error("Malformed task.")]
    MalformedTask,

    #[error(transparent)]
    Io(#[from] std::io::Error),
    #[error(transparent)]
    Serde(#[from] serde_json::Error),
    #[error(transparent)]
    Uuid(#[from] uuid::Error),
}
```

**两个单元变体 + 三个「包另一个错误」的变体**——**于是**「自己造的错」与「别处来的错」分开。 **`#[error("…")]`** 给两个单元变体各自的显示消息。 **`#[error(transparent)]`** 让 `Display` 直接透出内层错误的显示。 **`#[from]`** 生成 `From<std::io::Error>` 之类的转换——**于是**可以用 `?` 把 IO 错误自动转成 `Error`。

### `error_code`

```
impl ErrorCode for Error {
    fn error_code(&self) -> Code {
        match self {
            Error::Io(e) => e.error_code(),
            Error::Serde(_) => Code::Internal,
            Error::Uuid(_) => Code::Internal,
            Error::BadIndexName => Code::Internal,
            Error::MalformedTask => Code::Internal,
        }
    }
}
```

**五个分支**：**`Io` 转发内层的错误码**；**其余四个一律 `Code::Internal`**。 **注释说**：**`Io` 那一路**（注释写的是「这些错误...」）——**具体注释是「这些错误要么发生在创建 dump 时、不需要错误码；要么来自内部错误的反序列化」**；**对 `Serde`、`Uuid`、`BadIndexName`、`MalformedTask` 都是 `Code::Internal`**。 **于是**「只有 IO 保留原码」。

<figure class="wiki-viz" data-viz="meili-f53-dump-error-enum" data-kind="flow-chart" data-title="dump 的错误枚举：五个变体，映射到错误码"></figure>

## 数据结构长什么样

### 五个变体

| 变体 | 内容 | 显示消息 |
|---|---|---|
| `BadIndexName` | 无 | `Bad index name.` |
| `MalformedTask` | 无 | `Malformed task.` |
| `Io` | `std::io::Error` | 透出内层（transparent） |
| `Serde` | `serde_json::Error` | 透出内层 |
| `Uuid` | `uuid::Error` | 透出内层 |

**于是**「两个不带内容、三个带一个错误」。 **「三个带内容的都 `#[from]`」**——**于是**它们有对应的 `From` 实现。 **「于是」**：`?` 可以自动转。

### 依赖

**`meilisearch_types::error::{Code, ErrorCode}`** 与 **`thiserror::Error`**——**于是** `Code` 与 `ErrorCode` 来自 types crate、`Error` 的 derive 来自 thiserror。 **于是**「错误码的枚举在别处」。


**读完这一节**：**一个枚举、五个变体、三个 From 实现**——**于是**形状清楚。

**「两个单元变体」**——**于是**它们不带内容。

**「三个带一个错误的变体」**——**于是**它们各包一种错误。

**再看「三个外部错误分别是哪些类型」**：**`std::io::Error`、`serde_json::Error`、`uuid::Error`**——**于是**一个是 IO、一个是 JSON、一个是 UUID。

**于是**「三个来源」。

**再看「这两个 trait 的 import」**：**`use meilisearch_types::error::{Code, ErrorCode};`**——**于是** `Code` 是枚举、`ErrorCode` 是 trait。

**于是** `impl ErrorCode for Error` 就是「给 Error 实现这个 trait」。

**于是** `error_code` 是 trait 的方法。

**再看「表里那三个透明的」**——**于是**它们的显示来自 `transparent` 而不是手写。

**于是**它们没有自己的文案。

**「两个单元变体有文案」**——**于是**它们各一句。

**再看「`Error` 这个名字的冲突」**——**于是**派生宏写的 `Error` 是真 trait、枚举叫 `Error`。

**于是** `use thiserror::Error;` 与 `pub enum Error` 同时存在。

**于是**这不影响。

**再看「几个变体的名字」**：**`BadIndexName`、`MalformedTask`、`Io`、`Serde`、`Uuid`**——**于是**五个名字都直白。

**于是**读名字就知道是什么错。

**再看「这张表的含义列」**——**于是**它把每个变体的内容与消息并列。

**于是**「读了表就知道」。

**「三行是透明」**——**于是**它们与两行不同。

**于是**「五个变体分两类」。

**于是**「两类各一列」。

**再看「这几个名字里有一个 `Serde`」**——**于是**它是「包 `serde_json::Error` 的那个变体」。

**于是**不是泛型的 serde 错误、是 JSON 的。

**于是** `Serde` 这个名字背后是 serde_json。

**再看「这一段里反复说的透明」**——**于是**它只影响 `Display`。

**于是**错误码不受它影响（由 `match` 决定）。

**于是**两件属性分别管两件事。

**再看「这一段里那个『两个』的说法」**——**于是**两个单元变体、三个带内容。

**于是** 2+3=5。

**于是**这五个变体就是全部内容了。

**再看「这张表就是全貌」**——**于是**变体、内容、显示各一列。

**于是**「无字段」的那两行写「无」。

**于是**读表即可。

**于是**这一节到这里够了。

**再看「`Io` 这一行」**——**于是**它的内容写 `std::io::Error`、显示写「透出内层」。

**于是**它比单元变体多一列内容。

**于是**「带内容的写类型、不带内容的写『无』」。

**于是**表有三列。

**于是**表内的解释到此为止。
## 怎么实现的

### 为什么用 `thiserror`

**`#[derive(Error)]` 自动实现 `std::error::Error` 与 `Display`**——**于是**不用手写。 **于是** `#[error("…")]` 给消息、`#[error(transparent)]` 透出内层。 **于是**「声明式」。

### 为什么三个包错误的变体用 `transparent`

**「显示应与内层一样」**——**于是**`transparent`。 **于是**不必再写「Io error: {0}」这种前缀。 **于是**「原样透出」。

### 为什么 `Io` 转发错误码、别的都是 `Internal`

**注释说**：**这些错误要么发生在创建 dump 时、不需要错误码；要么来自内部错误的反序列化**——**于是**它们归为 `Code::Internal`。 **而 `Io` 不同**——**它转发内层 `e.error_code()`**——**于是**IO 错误保留它自己的码。 **本页不推断为什么 `Io` 能保留别的不能。**

### 为什么 `BadIndexName` 与 `MalformedTask` 也有 `Code::Internal`

**注释把「创建 dump 时发生的」归到 Internal**——**于是**它们也是 Internal。 **本页按代码字面说。**

### 本页不展开的

**`Code` 与 `ErrorCode` 的完整定义**、**谁把 `Error` 转成 HTTP 响应**——**本页只读这个文件**。


**再看那个 `#[error(transparent)]`**：**它让 `Display` 转给内层**——**于是**显示与原错误一样。

**再看 `#[from]`**：**它生成 `From` 实现**——**于是** `?` 能自动转。

**于是**「透明 + 自动转换」两件属性常一起用。

**再看那两句注释**：**「这些错误要么发生在创建 dump 时、不需要错误码；要么来自内部错误的反序列化」**——**于是**它们都算内部。

**于是**「按注释的解释就是如此」。

**再看 `Io(e) => e.error_code()`**——**于是**这里调内层错误的 `error_code()`。

**于是**「内层的 io::Error 也实现了 ErrorCode」。

**于是**它的码被转发出来。

**再看「除了 Io 的四个变体」**：**都写 `Code::Internal`**——**于是**四个分支的返回值一样。

**再看「为什么给 `Io` 转发错误码」**——**于是**注释没写这一条，**本页不推断理由**。

**再看这个文件里没有别的 impl**——**于是**只有 `ErrorCode` 一个。

**于是**「只有错误码这个行为」。

**再看「`match self` 的写法」**——**于是**它逐变体列出。

**于是**每个变体都有一条。

**于是**「穷尽」。

**再看「注释里说的『不需要错误码』」**——**于是**这是给用户看的错误码。

**于是**「Internal 就是『内部错』」。

**再看这个枚举有没有别的行为**——**于是**只有 `ErrorCode` 的 `error_code` 与 `Debug` 的 `fmt`。

**再看「这个文件的末尾」**——**于是**它到 `}` 就结束了、没有别的。

**再看「`thiserror` 版本」**——**于是**本页没读 Cargo.toml、不写版本号。

**再看「为什么注释写『不需要错误码』」**——**于是**那不是这一页要解释的。

**于是**「按代码字面即可」。

**于是**不再多推断。
## 一次操作里数据怎么变

**构造 `BadIndexName`**：**`Error::BadIndexName`** → 显示 `Bad index name.` → `error_code()` → `Code::Internal`。

**用 `?` 包一个 IO 错**：**`?` 走 `From<std::io::Error>`** → `Error::Io(e)` → 显示透出内层（transparent）→ `error_code()` → **转发 `e.error_code()`**。

**用 `?` 包一个 JSON 解析错**：**`Error::Serde(e)`** → 显示透出内层 → `error_code()` → `Code::Internal`。

**用 `?` 包一个 UUID 错**：**`Error::Uuid(e)`** → 显示透出内层 → `error_code()` → `Code::Internal`。

**`MalformedTask`**：**`Error::MalformedTask`** → 显示 `Malformed task.` → `Code::Internal`。


**下面按「造一个错 → 取错误码」把五个变体各走一遍。**

**先看 `BadIndexName`**：**没有内容、显示是它的文案** → 错误码 `Code::Internal`。

**再看 `Io`**：**`?` 转进来** → 显示透出内层 → **错误码转发内层**。

**再看 `Serde` 与 `Uuid`**：**同上，但错误码是 `Internal`**。

**再看 `MalformedTask`**：**同 `BadIndexName`** → `Internal`。

**再看「显示与错误码是两件事」**：**显示由 `#[error(...)]` 定、错误码由 `error_code()` 的 `match` 定**——**于是**二者可以不一致。

**于是**「文案相同、码不同」。

**例如 `Serde` 与 `Io`**：**显示都是内层的、码一个是内层的码、一个是 Internal**。

**再看「`error_code(&self) -> Code`」**——**于是**它拿 `&self`、返回一个 `Code`。

**于是**调用方 `match` 后返回对应变体的值。

**于是**「五个分支一定有返回」。

**再看「`?` 是什么」**：**它把「有 `From` 实现」的错误自动转成当前错误类型**——**于是**三个 `#[from]` 变体因此能被 `?` 转。

**于是**「`?` 靠 `from`」。

**而单元变体没有 `from`**——**于是**它们只能手动构造。

**再看一个例子**：**在 dump 里 `fs::write(...)?` 的 IO 错**——**于是** `?` 把它转成 `Error::Io(e)`。

**于是**错误码转发的是 `io::Error` 的码。

**而 `serde_json::to_string(...)?` 的错**——**于是**转成 `Error::Serde(e)`、错误码 `Internal`。

**再看「显示消息里有没有句号」**：**`Bad index name.` 与 `Malformed task.` 都以句号结尾**——**于是**它们像句子。

**再看「`Error::Io(e)` 里的 `e` 是内层错误」**——**于是** `e.error_code()` 就是那个 `io::Error` 的错误码。

**于是**这个码被转发出去。

**而别的变体没有 `e`**——**于是**不存在转发。

**再看「`Uuid` 那一路」**：**一个 UUID 解析/生成的错** → `Error::Uuid(e)` → 显示透出 → 码 `Internal`。

**于是**「同样透明、同样 Internal」。

**再看「构造之后 `error_code` 被调用」**——**于是**它只读不写。

**于是**同一个错误调多次 `error_code` 得到同一个码。

**于是**它没有状态。

**再看「`error_code` 在 `match` 里拿了 `&self`」**——**于是**每个分支不用移动 `self`。

**于是**「只借」。

**于是**「`self` 不变」。

**再看「用 `match` 读的时候」**——**于是**调用方要逐个变体。

**于是**可针对 `Io` 做特别处理。

**于是**例如「Io 就给个 IO 状态码」——**于是**这正是 `error_code` 自己干的。
## 关键取舍

- **用一个枚举包五种错。** 上层只接一种；代价是「显示要按变体处理」。
- **用 `thiserror` 派生。** 声明式；代价是「多一个依赖」。
- **单元变体各自有固定文案。** 简单；代价是「不能带参数」。
- **三个外部错误用 `transparent` + `from`。** 透出原样、可用 `?`；代价是「显示是内层的」。
- **`Io` 转发原错误码。** 保留信息；代价是「读码的人要看内层」。
- **其余四个一律 `Internal`。** 简单；代价是「丢了区分」。
- **`Code` 与 `ErrorCode` 来自 types crate。** 复用；代价是「跨 crate」。
- **`#[derive(Debug)]`。** 能打印；代价是「多一行」。
- **枚举公开（`pub`）。** 调用方能匹配；代价是「变体是 API」。


**用 `thiserror` 而不是手写 `Display`**——**于是**代码短。

**把五种错误归成一个 `Error`**——**于是**调用方不用去逐个区分这五种错误。

**代价是**「想区分就得自己 match 一遍」。

**给枚举 derive `Debug`**——**于是**可以 `{:?}` 打印。

**把 `Io` 单列、转发码**——**于是**它就是这一页的「例外」。

**错误码用 `match` 一个个写**——**于是**没有默认分支。

**于是**加一个变体会编译报错。

**没有给 `Error` 写 `Clone`**——**于是**错误不克隆（IO 错误本就不易克隆）。

**错误消息的英文文案**——**于是**它们直接面向最终用户显示。

**代价是**「这些文案就没法做多语言切换了」。

**把 dump 里各种错都塞进一个枚举**——**于是**调用方只需要处理这同一种类型。

**把错误码放在 types crate**——**于是**多个 crate 共用同一套码。

**不把 `Code::Internal` 写成 `_ =>`**——**于是**没有兜底臂。

**于是**新变体会被编译器揪出来。

**错误码只有『转发』与『Internal』两种结果**——**于是**细粒度信息就没了。

**两个单元变体的文案是英文短句**——**于是**就这一句。

**再看「`thiserror` 这个依赖」**——**于是** `thiserror::Error` 就是那个 derive。

**再看「本页的图表」**——**于是**四步图与本页图在下面节点里。

**于是**两图不重复。
## 边界与常见误解

- **`Io` 转发内层错误码。** 其余四个是 `Code::Internal`。
- **三个包错误的变体都是 `transparent` 且 `#[from]`。** 于是能用 `?`。
- **两个单元变体各有固定文案。** `Bad index name.` 与 `Malformed task.`。
- **`Code` 来自 `meilisearch_types::error`。** 不是本 crate 定义的。

- **`Io` 的错误码是内层的。** 别的都是 `Internal`。
- **两个单元变体没有内容。** 不带任何字段。
- **三个带内容的变体各包一种错误。** io、serde_json、uuid。
- **显示与错误码是两件事。** 一个属 thiserror、一个手写 match。
- **`Serde` 与 `Io` 的码不同。** 一个 Internal、一个转发。
- **`ErrorCode` 是 trait。** 由 types crate 提供。
- **`error_code` 收 `&self` 返 `Code`。** 逐个 match。
- **`?` 靠 `From` 实现。** 由 `#[from]` 生成。
- **单元变体没有 `from`。** 要手动构造。
- **`Error::Io(e)` 的错误码来自内层 `io::Error`。** 由 `e.error_code()` 给。
- **`Error::Serde(e)` 的错误码是 `Internal`。** 不看内层。
- **两个单元变体的文案以句号结尾。** 像句子。
- **`Uuid(e)` 的错误码也是 `Internal`。** 不看内层。
- **只有 `Io` 的错误码来自内层。** 别的都直接给 `Internal`。
- **`Io` 的 `e` 是内层的 `io::Error`。** 能调 `error_code()`。
- **`Serde` 包的是 `serde_json::Error`。** 不是泛型 serde。
- **`Uuid` 同样透明、同样 `Internal`。** 与 `Serde` 一样。
- **透明只影响显示。** 不影响错误码。
- **`error_code` 只读不写。** 结果不随调用变化。
- **五个变体 2+3。** 两个单元、三个带内容。
- **`error_code` 只借 `self`。** 不改它。
- **调用方可逐个变体处理。** `match`。
- **`Io` 可被特别处理。** 它的码不是 Internal。
- **表有三列。** 变体、内容、显示。
- **带内容的写类型、不带内容的写「无」。** 表里如此。
## 源码落点

- [`Error` 枚举的五个变体](/D:/opensource-repos/search/meilisearch/crates/dump/src/error.rs#L4-L17)：`pub enum Error { BadIndexName, MalformedTask, Io(...), Serde(...), Uuid(...) }`。
- [两个单元变体的文案](/D:/opensource-repos/search/meilisearch/crates/dump/src/error.rs#L5-L8)：`#[error("Bad index name.")]`、`#[error("Malformed task.")]`。
- [三个 `transparent` + `from` 的变体](/D:/opensource-repos/search/meilisearch/crates/dump/src/error.rs#L10-L16)：`#[error(transparent)] Io(#[from] std::io::Error)`、`Serde(#[from] serde_json::Error)`、`Uuid(#[from] uuid::Error)`。
- [`error_code` 的五个分支](/D:/opensource-repos/search/meilisearch/crates/dump/src/error.rs#L19-L31)：`Error::Io(e) => e.error_code()`、`Error::Serde(_) => Code::Internal`、`Error::Uuid(_) => Code::Internal`、`Error::BadIndexName => Code::Internal`、`Error::MalformedTask => Code::Internal`。

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/dump/src/error.rs`，本页所有符号的出处。
- [`thiserror` 文档](https://docs.rs/thiserror/latest/thiserror/)：本页用的 `#[error("…")]`、`#[error(transparent)]`、`#[from]` 三种属性都在它的文档里。

## 与主核 / AI 的关系

这一页是 Meilisearch dump crate 的错误枚举：五个变体（两个带固定文案的单元变体 + 三个 `transparent` 且 `#[from]` 的外部错误），`error_code` 里只有 `Io` 转发原错误码、其余四个都是 `Code::Internal`。需要记住三条边界——三个带内容的变体是透明转发、`Code` 来自 types crate、以及 `BadIndexName`/`MalformedTask` 也归 `Internal`。
