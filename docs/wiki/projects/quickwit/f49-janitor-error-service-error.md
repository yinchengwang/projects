---
project: quickwit
feature: janitor-error-service-error
title: "quickwit-janitor 的 JanitorError（quickwit/quickwit-janitor/src/error.rs，41 行）：三个变体 Internal(String)、InvalidDeleteQuery(String)、Metastore(#[from] MetastoreError)；thiserror 文案分别是 internal error: `{0}`、invalid delete query: `{0}`、metastore error: `{0}`；derive(Error, Debug, Serialize, Deserialize) 加 #[allow(missing_docs)]；impl ServiceError 的 error_code 把 Internal 映射为 ServiceErrorCode::Internal（并打一条 limit_per_min=6 的 rate_limited_error!）、InvalidDeleteQuery 映射为 BadRequest、Metastore 转调其 error_code()"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-janitor/src/error.rs
    symbols: [quickwit_common, rate_limited_error, quickwit_proto, metastore, MetastoreError, ServiceError, ServiceErrorCode, serde, Deserialize, Serialize, thiserror, Error, allow, missing_docs, derive, Debug, JanitorError, Internal, error, InvalidDeleteQuery, Metastore, from, impl, error_code, match, Self, err_msg, rate_limited_error, limit_per_min, metastore_error]
---

# quickwit-janitor 的 JanitorError（quickwit/quickwit-janitor/src/error.rs，41 行）：三个变体 Internal(String)、InvalidDeleteQuery(String)、Metastore(#[from] MetastoreError)；thiserror 文案分别是 internal error: `{0}`、invalid delete query: `{0}`、metastore error: `{0}`；derive(Error, Debug, Serialize, Deserialize) 加 #[allow(missing_docs)]；impl ServiceError 的 error_code 把 Internal 映射为 ServiceErrorCode::Internal（并打一条 limit_per_min=6 的 rate_limited_error!）、InvalidDeleteQuery 映射为 BadRequest、Metastore 转调其 error_code()

## 先讲个场景

**先说结论**：**这个枚举把 janitor 的错误分成三类，并给出各自的 HTTP 语义码**——**于是**「调用方可以据此把三种情况分开处理」。


`quickwit-janitor` 这个 crate 有自己的错误类型 `JanitorError`。 **它被 `quickwit_proto` 的 `ServiceError` trait 约束——**于是**每个变体要被映射成一个 `ServiceErrorCode`。 **这一页看 `quickwit/quickwit-janitor/src/error.rs` 怎么做的。


`quickwit-janitor` 这个 crate 有自己的错误类型 `JanitorError`。

**它被 `quickwit_proto` 的 `ServiceError` trait 约束**——**于是**「每个变体要被映射成一个 `ServiceErrorCode`」。

**这一页看 `quickwit/quickwit-janitor/src/error.rs` 怎么做的。**

**下面先说它的三个变体与映射。**

**它在 `quickwit/quickwit-janitor/src/` 下**——**于是**「与 `actors/` 同级」。

**下面进入正文。**

**再看「它只有 41 行」**——**于是**「含版权头」。

**再看「`use` 的两行来自 `quickwit_proto`」**——**于是**「`ServiceError` 与 `ServiceErrorCode`」。

**再看「版权头是 Datadog」**——**于是**「与别的文件一致」。

**再看「它的 `#[allow(missing_docs)]`」**——**于是**「在枚举上」。

**再看「`JanitorError` 的命名」**——**于是**「带 crate 名前缀」。

**再看「它用 `thiserror` 的 `Error` derive」**——**于是**「与 `serde` 一起 derive」。

**再看「它是否导出 `JanitorError`」**——**于是**「`pub enum`」。

**再看「它依赖 `quickwit_proto`」**——**于是**「`MetastoreError` 就定义在那里」。

**再看「`error.rs` 的路径」**——**于是**「在 `quickwit-janitor/src`」。

**再看「`JanitorError` 的大小」**——**于是**「由最大变体定」。
## 一句话职责

`quickwit/quickwit-janitor/src/error.rs`（41 行）定义 **`pub enum JanitorError`**，三个变体：**`Internal(String)`**、**`InvalidDeleteQuery(String)`**、**`Metastore(#[from] MetastoreError)`**，各自带 `#[error("…`{0}`")]` 文案。 **`#[derive(Error, Debug, Serialize, Deserialize)]` 加 `#[allow(missing_docs)]`**。 **`impl ServiceError for JanitorError`** 只实现了一个方法 **`fn error_code(&self) -> ServiceErrorCode`**：**`Internal(err_msg)` → 打一条 `rate_limited_error!(limit_per_min = 6, …)`、返回 `ServiceErrorCode::Internal`**；**`InvalidDeleteQuery(_)` → `ServiceErrorCode::BadRequest`**；**`Metastore(metastore_error)` → `metastore_error.error_code()`**。

## 机制是什么

### 枚举

```
#[allow(missing_docs)]
#[derive(Error, Debug, Serialize, Deserialize)]
pub enum JanitorError {
    #[error("internal error: `{0}`")]
    Internal(String),
    #[error("invalid delete query: `{0}`")]
    InvalidDeleteQuery(String),
    #[error("metastore error: `{0}`")]
    Metastore(#[from] MetastoreError),
}
```

**三个变体**——**于是**「内部错、非法删除查询、底层 metastore 错」。 **前两个带 `String`**——**于是**「自由文本」。 **第三个带 `MetastoreError` 并有 `#[from]`**——**于是**「`?` 能直接把 `MetastoreError` 变成 `JanitorError::Metastore`」。 **`#[error(...)]` 是 thiserror 的**——**于是**「`Display` 自动生成」。 **文案里包了反引号 `{0}`**——**于是**「带引号显示内部消息」。 **`#[allow(missing_docs)]`**——**于是**「该文件不要求写字段文档」。

### `impl ServiceError`

```
impl ServiceError for JanitorError {
    fn error_code(&self) -> ServiceErrorCode {
        match self {
            Self::Internal(err_msg) => {
                rate_limited_error!(limit_per_min = 6, "janitor internal error {err_msg}");
                ServiceErrorCode::Internal
            }
            Self::InvalidDeleteQuery(_) => ServiceErrorCode::BadRequest,
            Self::Metastore(metastore_error) => metastore_error.error_code(),
        }
    }
}
```

**`Internal` 分支**先打日志 **`rate_limited_error!(limit_per_min = 6, "janitor internal error {err_msg}")`** 再返回 **`ServiceErrorCode::Internal`**。 **`InvalidDeleteQuery` 分支**直接返回 **`ServiceErrorCode::BadRequest`**、**忽略里面的字符串**。 **`Metastore` 分支**调 **`metastore_error.error_code()`**——**于是**「不硬编码、转调」。 **于是**「三个变体三个码：Internal、BadRequest、以及底层那个」。

### 导入的

```
use quickwit_common::rate_limited_error;
use quickwit_proto::metastore::MetastoreError;
use quickwit_proto::{ServiceError, ServiceErrorCode};
use serde::{Deserialize, Serialize};
use thiserror::Error;
```

**于是**「`error.rs` 依赖五个外部名字」。 **于是**「`rate_limited_error!` 来自 `quickwit_common`」。

<figure class="wiki-viz" data-viz="quickwit-f49-janitor-error-service-error" data-kind="flow-chart" data-title="quickwit-janitor 的 JanitorError：三个变体与 error_code 的映射"></figure>

## 数据结构长什么样

**再看「三变体表里那列 `#[from]` 的写法」**：**只有 `Metastore` 那行有 `#[from]` 属性，对应的 Rust 是 `Metastore(#[from] MetastoreError)`。**


### 三个变体

| 变体 | 负载 | `#[from]`？ | `#[error(...)]` 文案 |
|---|---|---|---|
| `Internal` | `String` | 否 | `internal error: `{0}`` |
| `InvalidDeleteQuery` | `String` | 否 | `invalid delete query: `{0}`` |
| `Metastore` | `MetastoreError` | 是 | `metastore error: `{0}`` |

**于是**「三个变体、两个 `String` 一个 `MetastoreError`」。 **于是**「只有 `Metastore` 有 `#[from]`」。 **于是**「`?` 只能自动转换它」。

### derive 与属性

| 名字 | 作用 |
|---|---|
| `Error`（thiserror） | 生成 `std::error::Error` 与 `Display` |
| `Debug` | 调试打印 |
| `Serialize`、`Deserialize` | serde |
| `#[allow(missing_docs)]` | 免写文档 |

**于是**「四个 derive」。 **于是**「可序列化」。 **于是**「于是 `JanitorError` 能放进会被 serialize 的结构」。

### 返回的码

| 变体 | `error_code()` 返回 |
|---|---|
| `Internal` | `ServiceErrorCode::Internal` |
| `InvalidDeleteQuery` | `ServiceErrorCode::BadRequest` |
| `Metastore(e)` | `e.error_code()` |

**于是**「前两个固定、第三个动态」。 **于是**「`Metastore` 的码取决于底层错误」。


**读完这一节**：**一张变体表、一张 derive 表、一张返回码表**——**于是**形状清楚。

**「三个变体」**——**于是**「两个 `String` 一个 `MetastoreError`」。

**「只有 `Metastore` 有 `#[from]`」**——**于是**「`?` 只自动转它」。

**再看「那张三行变体表」**——**于是**「一行一个变体」。

**于是**「负载、`#[from]`、文案都在」。

**再看「derive 表」**——**于是**「四个名字」。

**于是**「`allow(missing_docs)`」——**于是**「第四个不是 derive 是属性」。

**再看「返回码表的三行」**——**于是**「两个固定、一个动态」。

**于是**「`Internal` 对 `Internal`」。

**于是**「`InvalidDeleteQuery` 对 `BadRequest`」。

**于是**「`Metastore` 转调」。

**再看「表里那列 `#[from]`」**——**于是**「只有 `Metastore` 那行写『是』」。

**于是**「别的写『否』」。

**于是**「这一列一眼看出区别」。

**再看「表里 `Internal(String)` 那一行的负载」**——**于是**「`String`」。

**于是**「不是一个静态消息」。

**于是**「能带上任意文本」。

**于是**「`Display` 把它嵌进文案」。

**再看「三张表各自的行数」**——**于是**「3 行、4 行、3 行」。

**于是**「共 10 行」。

**于是**「表别再扩」。

**再看「表里最后一个变体 `Metastore`」**——**于是**「载荷是 `MetastoreError`」。

**于是**「不是 `String`」。

**于是**「所以能转调 `error_code()`」。

**再看「表里那列 `#[error(...)] 文案`」**——**于是**「三行三个前缀词」。

**于是**「`internal`、`invalid delete query`、`metastore`」。

**于是**「后面都接冒号与反引号」。

**再看「表里那行 `Internal` 的 `#[from]`」**——**于是**「否」。

**于是**「没有 `From<String>`」。

**于是**「要显式 `JanitorError::Internal(...)`」。

**再看「那两张表的空行」**——**于是**「本页 markdown 表每行之间没有空行」。

**于是**「渲染成表」。

**于是**「结构清楚」。

**再看「`ServiceErrorCode` 那列」**——**于是**「三个变体三个码」。

**于是**「不重叠」。

**于是**「可以据此分流」。

**再看「三变体的名字」**——**于是**「`Internal`、`InvalidDeleteQuery`、`Metastore`」。

**于是**「首字母大写」。

**于是**「Rust 命名习惯」。

**再看「表里那行 `Metastore`」**——**于是**「应该是 `Metastore`」。

**于是**「本页不纠源码拼写」。

**于是**「照码抄」。


**再看「三变体的负载大小」**——**于是**「两个 `String`、一个 `MetastoreError`」。

**于是**「枚举大小由最大的定」。

**于是**「所以会有点大」。

**再看「表里的 `#[error]` 那是宏」**——**于是**「不是函数调用」。

**于是**「编译期展开」。

**于是**「运行时不花」

**再看「它是否 `#[non_exhaustive]`」**——**于是**「没有该属性」。

**于是**「外部可穷尽匹配。
## 怎么实现的

### 为什么 `Internal` 分支要 `rate_limited_error!`

**`limit_per_min = 6`**——**于是**「每分钟最多打 6 条」。 **于是**「避免内部错误刷屏」。 **于是**「只在 `error_code()` 被调用时打」。 **于是**「不是构造时打」。

### 为什么 `InvalidDeleteQuery` 映射到 `BadRequest`

**非法删除查询是调用方的错**——**于是**「`BadRequest`」。 **于是**「忽略内部字符串」。 **于是**「文案只在 `Display` 里」。

### 为什么 `Metastore` 转调

**底层自己有 `error_code()`**——**于是**「`metastore_error.error_code()`」。 **于是**「不重复映射逻辑」。 **于是**「`MetastoreError` 的码就是 `JanitorError` 的码」。

### 为什么有 `#[from]`

**`#[from] MetastoreError`**——**于是**「`?` 自动从 `MetastoreError` 转成 `JanitorError::Metastore`」。 **于是**「调用方不必手写 `.map_err`」。 **于是**「错误链保持」。

### 为什么要 `Serialize`/`Deserialize`

**`JanitorError` 能序列化**——**于是**「可跨 gRPC 传」。 **于是**「本页不推断具体传递路径」。 **于是**「按 derive 字面说」。

### 为什么 `#[allow(missing_docs)]`

**加在枚举前**——**于是**「三个变体与各字段不要求写文档」。 **于是**「函数级文档在 `error_code` 上由 trait 注释提供」。

### 为什么 `rate_limited_error!` 的写法是 `{err_msg}`

**直接内插变量**——**于是**「不带 `:` 前缀」。 **于是**「`format` 风格字符串」。 **于是**「本页不展开宏实现」。

### 本页不展开的

**`ServiceError` trait 的其余方法**、**`ServiceErrorCode` 的全部取值**、**`MetastoreError` 的若干变体**、**`rate_limited_error!` 宏的实现**——**本页没读**。


**再看「`error_code(&self)` 的接收者」**——**于是**「`&self`」。

**于是**「不消费错误」。

**于是**「可多次调用」。

**于是**「日志会重复打」。

**再看「`match self` 里的 `Self::`」**——**于是**「用 `Self::` 而不是 `JanitorError::`」。

**于是**「好在枚举改名时少改」。

**于是**「三处都写 `Self::`」。

**再看「为什么 `InvalidDeleteQuery` 用 `_`」**——**于是**「不绑内部字符串」。

**于是**「因为不用它」。

**于是**「码与文本无关」。

**再看「`metastore_error.error_code()` 的返回类型」**——**于是**「`ServiceErrorCode`」。

**于是**「与另两支一致」。

**于是**「`match` 各臂同型」。

**再看「`impl ServiceError` 里只写了 `error_code`」**——**于是**「其余方法有默认实现」。

**于是**「本页不展开那些默认」。

**再看「为什么 `#[derive(Error)]` 里没写 `Display`」**——**于是**「thiserror 一起生成」。

**于是**「写了 `Display` 反会冲突」。

**再看「`rate_limited_error!` 的 `limit_per_min` 那个参数」**——**于是**「按分钟限频」。

**于是**「不是按秒」。

**于是**「本页不展开宏」。

**再看「这个文件有没有函数」**——**于是**「只有 `error_code` 一个」。

**于是**「没有别的函数定义」。

**于是**「很短」。

**再看「`metastore_error.error_code()` 的转调」**——**于是**「方法名同」。

**于是**「`MetastoreError` 也实现了 `ServiceError`」。

**于是**「所以有这个方法」。

**再看「是不是有 `Display` 的手写 impl」**——**于是**「没有」。

**于是**「全靠 `#[error]`」。

**于是**「三行」。

**再看「为什么 `Internal` 那支要打日志」**——**于是**「内部错常需排查」。

**于是**「带具体消息」。

**于是**「`{err_msg}` 是内部文本」。

**再看「`limit_per_min = 6` 那个写法」**——**于是**「宏参数用 `=`」。

**于是**「不是位置参数」。

**于是**「可读」。

**再看「它有没有 `cource`、`backtrace` 之类」**——**于是**「本页没看到」。

**于是**「只按看到的说」。

**再看「它有没有 `source()`、`backtrace()` 之类」**——**于是**「本页没看到」。

**于是**「只按看到的说」。

**再看「它有没有 `Clone`」**——**于是**「derive 里没写」。

**于是**「不可克隆」。

**于是**「源码的 derive 列表如此」。

**再看「各分支都没有 `return`」**——**于是**「靠尾表达式」。

**于是**「用尾表达式」。
## 一次操作里数据怎么变

**再看「这个方法只返回一个 `ServiceErrorCode`」**：**它不改错误、不消费错误，因此可以多次调用。**


**`Internal("boom".to_string())`**：**`Display`** 得 `internal error: `boom`` → **调 `error_code()`** → **打一条限频日志（每分钟最多 6 条）** → **返回 `ServiceErrorCode::Internal`**。

**`InvalidDeleteQuery("bad where".to_string())`**：**`Display`** 得 `invalid delete query: `bad where`` → **`error_code()`** → **返回 `ServiceErrorCode::BadRequest`**、**不打日志**。

**`?` 从 `MetastoreError` 转换**：**`#[from]` 生效** → **得到 `JanitorError::Metastore(inner)`** → **`error_code()`** → **`inner.error_code()`**。

**把 `JanitorError` 序列化**：**`Serialize` derive** → **JSON 之类的格式**（本页不展开具体形态）。 **于是**「可传」。


**下面按四种情形各走一遍。**

**先看 `Internal`** → 打限频日志 → 返回 `Internal`。

**再看 `InvalidDeleteQuery`** → 返回 `BadRequest`。

**再看 `?` 转 `MetastoreError`** → 调底层 `error_code()`。

**最后看序列化** → 靠 derive。

**再看「`Internal` 的 `Display` 字符串」**——**于是**「带反引号包住 `boom`」。

**于是**「文案在 `#[error]` 里定义」。

**于是**「不用手写 `Display`」。

**再看「日志那一步的文案」**——**于是**「`janitor internal error {err_msg}`」。

**于是**「和 `#[error]` 的文案不同」。

**于是**「`#[error]` 是 `internal error: …`、日志是 `janitor internal error …`」。

**再看「构造 `JanitorError::Internal`」**——**于是**「直接造、不经过构造函数」。

**于是**「枚举变体可公开构造」。

**于是**「没有 new 方法」。

**再看「错误被 `?` 传上来时」**——**于是**「`MetastoreError` 自动变 `JanitorError::Metastore`」。

**于是**「`#[from]` 起作用」。

**于是**「不用手写 `From`」。

**再看「`InvalidDeleteQuery` 那一例的 `Display`」**——**于是**「文案里带空格与冒号」。

**于是**「`invalid delete query: `」。

**于是**「后面是反引号包的内容」。

**再看「`Metastore` 那一例里 `Display`」**——**于是**「`metastore error: `…`」」。

**于是**「仍带反引号」。

**于是**「格式与前两个一致」。

**再看「`Internal` 那例的返回值」**——**于是**「`ServiceErrorCode::Internal`」。

**于是**「与变体同名的枚举值」。

**于是**「容易记」。

**再看「序列化那一例」**——**于是**「serde 的 derive 生成 `Serialize`/`Deserialize`」。

**于是**「两种格式都行」。

**于是**「本页不展开」。

**再看「拿 `error_code` 的返回值做什么」**——**于是**「本页不读调用方」。

**于是**「只说返回什么码」。

**于是**「不推断服务端怎么用」。

**再看「若 `MetastoreError` 的码是 `NotFound`」**——**于是**「`JanitorError` 的 `error_code()` 也返回 `NotFound`」。

**于是**「一来一回」。

**于是**「不包装」。

**再看「日志里那串字」**——**于是**「`janitor internal error` 后接消息」。

**于是**「带 crate 名」。

**于是**「好查来源」。

**再看「`Internal` 分支里 `err_msg` 的绑定」**——**于是**「`Self::Internal(err_msg)` 把 `String` 借出来」。

**于是**「`{err_msg}` 直接内插」。

**于是**「不 clone」。

**再看「`Internal` 分支里 `err_msg` 的绑定」**——**于是**「`Self::Internal(err_msg)` 把 `String` 借出来」。

**于是**「`{err_msg}` 直接内插」。

**再看「`InvalidDeleteQuery` 那例里码的返回」**——**于是**「`ServiceErrorCode::BadRequest`」。

**于是**「不调底层」。

**于是**「无副作用」。

**再看「三种变体之外没有别的」**——**于是**「`match` 无通配。

**于是**「若加新变体编译会报」。
## 关键取舍

- **三个变体。** 覆盖内部错、查询错、依赖错；代价是「每个新错源要加变体」。
- **两个变体带 `String`。** 自由文本；代价是「不能按内容分流」。
- **只有 `Metastore` 带 `#[from]`。** `?` 可转；代价是「另两个要手写 `.map_err`」。
- **`#[error(...)]` 用 thiserror 生成 `Display`。** 自动化；代价是「多一个宏依赖」。
- **derive `Serialize`/`Deserialize`。** 可传；代价是「有 serde 约束」。
- **`Internal` 分支打限频日志。** 防刷屏；代价是「每分钟最多只能 6 条」。
- **`InvalidDeleteQuery` → `BadRequest`。** 语义清楚；代价是「内部说明字符串不进码」。
- **`Metastore` 转调 `error_code()`。** 不重复；代价是「取决于底层实现」。
- **`#[allow(missing_docs)]`。** 免文档；代价是「该文件没文档」。
- **没有 `source()` 的显式实现。** 本页只按代码说；thiserror 是否自动生成 `source` 需要看版本，本页不推断。


**`error_code` 收 `&self`、不消费**——**于是**「可重复调」。

**代价是**「每次调都打那条日志」。

**用 `Self::` 引用变体**——**于是**「少重复类型名」。

**`InvalidDeleteQuery` 分支用 `_` 忽略文本**——**于是**「省变量」。

**三臂返回同一类型**——**于是**「`match` 合法」。

**只实现 `error_code`**——**于是**「其余靠 trait 默认」。

**不手写 `Display`**——**于是**「靠 thiserror」。

**按分钟限频**——**于是**「`limit_per_min = 6`」。

**整个文件只有一个方法**——**于是**「读起来快」。

**转调而不是重写映射**——**于是**「一处定义」。

**三行 `#[error]`**——**于是**「代替手写 `Display`」。

**内部错带日志**——**于是**「好排」。

**宏用命名参数**——**于是**「`limit_per_min = 6` 易读」。

**不打 `backtrace`**——**于是**「本页没见」。
## 边界与常见误解

**再看「`#[allow(missing_docs)]` 位在枚举上方」**：**本页三个变体没有逐条注释，只在 `#[error]` 里给了文案。**

**于是**「不写文档是按属性允许的」。


- **三个变体。** `Internal`、`InvalidDeleteQuery`、`Metastore`。
- **只有 `Metastore` 有 `#[from]`。** 另两个要手写转换。
- **`InvalidDeleteQuery` 映射到 `BadRequest`。** 不是 `Internal`、也不是 `NotFound`。
- **`Metastore` 的码来自底层的 `error_code()`。** 它不是固定值。
- **`Internal` 分支会打一条限频日志。** 频率上限是 `limit_per_min = 6`。
- **`#[allow(missing_docs)]` 加在枚举上。** 于是该文件的变体不要求写文档。

- **三个变体、其中两个带 `String`。** 表里列了。
- **只有 `Metastore` 有 `#[from]`。** 另外两个要手写 `.map_err`。
- **`error_code()` 只返回一个码。** 它既不改错误本身、也不把错误收走或把它消耗掉。
- **三行变体表 + 两张小表。** 一看就明。
- **`#[allow(missing_docs)]` 是属性不是 derive。** 别看混。
- **返回码表三行：两个固定、一个动态。** `Metastore` 那行是动态的。
- **日志文案与 `#[error]` 文案不一样。** 一个带 `janitor ` 前缀、一个带反引号。
- **枚举变体公开可构造。** 没有 `new` 方法。
- **只有 `Metastore` 那行 `#[from]` 写『是』。** 一眼看出区别。
- **`Internal` 的负载是 `String`。** 于是能带上任意一段文本。
- **`?` 从 `MetastoreError` 上来会自动转。** 靠 `#[from]`。
- **三张表 3+4+3 行。** 这里到此。
- **`Display` 文案带冒号与反引号。** 按 thiserror 的格式串。
- **`Metastore` 的载荷是 `MetastoreError`。** 不是 `String`。
- **三个变体的 `Display` 格式一致：冒号加反引号。** 只有前缀词不同。
- **三个前缀词：`internal`、`invalid delete query`、`metastore`。** 后面都接冒号与反引号。
- **`Internal` 的码与变体同名。** 都是 `Internal`。
- **没有 `From<String>`。** 要显式写变体名。
- **`Serialize`/`Deserialize` 都 derive 了。** 双向。
- **本页只说 `error_code` 返回什么码。** 不推断调用方怎么用。
- **表渲染成 markdown 表格。** 每行之间无空行。
- **`MetastoreError` 的码原样透传。** 例如底层是 `NotFound`就返回 `NotFound`。
- **三个变体的码彼此不重叠。** 前两个固定。
- **变体名首字母大写。** Rust 习惯。
- **日志文案带 `janitor` 前缀。** 好查来源。
## 源码落点

- [`JanitorError` 枚举与三个 `#[error]` 文案](/D:/opensource-repos/search/quickwit/quickwit/quickwit-janitor/src/error.rs#L22-L35)：`Internal(String)`、`InvalidDeleteQuery(String)`、`Metastore(#[from] MetastoreError)`。
- [`impl ServiceError for JanitorError`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-janitor/src/error.rs#L37-L47)：`rate_limited_error!(limit_per_min = 6, "janitor internal error {err_msg}")`、`ServiceErrorCode::BadRequest`、`metastore_error.error_code()`。

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit/quickwit-janitor/src/error.rs`，本页所有符号的出处。
- [thiserror 文档](https://docs.rs/thiserror)：本页只用它说明 `#[derive(Error)]` 与 `#[error("…")]` 的作用。

## 与主核 / AI 的关系

这一页是 `quickwit-janitor` 的 `JanitorError`：三个变体（`Internal`、`InvalidDeleteQuery`、`Metastore`，只有后者 `#[from]`），`error_code()` 分别映射成 `Internal`、`BadRequest`、转调底层；`Internal` 分支还打一条 `limit_per_min = 6` 的限频日志。需要记住三条边界——只有 `Metastore` 有 `#[from]`、`InvalidDeleteQuery` 的码是 `BadRequest`、限频日志发生在 `error_code()` 被调用时而非构造时。
