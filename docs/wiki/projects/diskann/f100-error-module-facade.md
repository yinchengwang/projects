---
project: diskann
feature: error-module-facade
title: "DiskANN 的 diskann/src/error/mod.rs（23 行）：pub(crate) mod ann_error 与 pub(crate) mod ranked，各自再导出（ann_error 出 ANNError、ANNResult、ErrorContext、IntoANNResult；ranked 出 ErrorExt、Infallible、NeverTransient、RankedError、ToRanked、TransientError）；pub trait StandardError: std::error::Error + Send + Sync + 'static + Into<ANNError> {}，泛型 blanket impl；#[cfg(any(test, feature = \"testing\"))] 下 macro_rules! message 转发到 ANNError::message 并 pub(crate) use message"
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/error/mod.rs
    symbols: [pub, crate, mod, ann_error, use, ANNError, ANNResult, ErrorContext, IntoANNResult, ranked, ErrorExt, Infallible, NeverTransient, RankedError, ToRanked, TransientError, trait, StandardError, std, error, Error, Send, Sync, static, ANNError, impl, T, where, cfg, any, test, feature, testing, macro_rules, message, args, tt, crate, ANNError, message, format, pub, crate]
---

# DiskANN 的 diskann/src/error/mod.rs（23 行）：pub(crate) mod ann_error 与 pub(crate) mod ranked，各自再导出（ann_error 出 ANNError、ANNResult、ErrorContext、IntoANNResult；ranked 出 ErrorExt、Infallible、NeverTransient、RankedError、ToRanked、TransientError）；pub trait StandardError: std::error::Error + Send + Sync + 'static + Into<ANNError> {}，泛型 blanket impl；#[cfg(any(test, feature = "testing"))] 下 macro_rules! message 转发到 ANNError::message 并 pub(crate) use message

## 先讲个场景

DiskANN 的错误类型分在几个子模块里（`ann_error`、`ranked`），但外部用的人只想 `use diskann::error::…`。 **于是** `diskann/src/error/mod.rs`（23 行）做了门面：**子模块 `pub(crate)`、名字用 `pub use` 再导出来**。 **它还定义一个 `StandardError` trait 与一个只在测试时开的 `message!` 宏**。 **本页读这 23 行全文**。


**DiskANN 的错误类型散在几个子模块**。

**外部调用方只想要一条干净的导入路径**。

**于是 `error/mod.rs` 做门面**。

**子模块设为 `pub(crate)`**。

**名字用 `pub use` 再导出**。

**再加一个约束别名 `StandardError`**。

**一个只在测试下存在的 `message!` 宏**。


**它只做门面、不做实现**。


**`StandardError` 没有 `dyn` 限制**。


**`ann_error` 子模块名带下划线**。


**版权头是每个文件都有的**。


**`rustc` 自带 `cfg(test)`**。


**本文件 23 行**。


**`diskann/src/error/mod.rs` 是 `diskann` crate 的错误模块**。


**`diskann` crate 的 `src/lib.rs` 里 `pub mod error;`**。


**本页讲的是一份只做转发的模块文件**。

**它自己不算任何数据**。

**用的都是别的文件里定义的名称**。

**于是读它时重点看：谁被再导出、约束如何写、宏什么条件下存在。**

**下面按这三件事展开。**


**本页所述全部来自这一个文件**。

## 一句话职责

- **两个 `pub(crate) mod`**：`ann_error`、`ranked`
- **两组 `pub use`**：`ann_error::{ANNError, ANNResult, ErrorContext, IntoANNResult}` 与 `ranked::{ErrorExt, Infallible, NeverTransient, RankedError, ToRanked, TransientError}`
- **`pub trait StandardError: std::error::Error + Send + Sync + 'static + Into<ANNError> {}`**，配一个泛型 blanket 实现
- **`#[cfg(any(test, feature = "testing"))]` 下的 `macro_rules! message`**，转 `$crate::ANNError::message(format!(…))`
- **`pub(crate) use message;`** 同样受 cfg 门控

## 机制是什么

### 门面：两个私子模块 + 两组再导出

```
pub(crate) mod ann_error;
pub use ann_error::{ANNError, ANNResult, ErrorContext, IntoANNResult};

pub(crate) mod ranked;
pub use ranked::{ErrorExt, Infallible, NeverTransient, RankedError, ToRanked, TransientError};
```

**`ann_error` 与 `ranked` 都是 `pub(crate)`**——**于是**「子模块只在 crate 内可达」。 **名字经 `pub use` 露出来**——**于是**「外部路径是 `diskann::error::ANNError` 而不是 `diskann::error::ann_error::ANNError`」。 **两组分别 4 个与 6 个名字**——**于是**「共 10 个再导出」。

### `StandardError`

```
pub trait StandardError: std::error::Error + Send + Sync + 'static + Into<ANNError> {}
impl<T> StandardError for T where T: std::error::Error + Send + Sync + 'static + Into<ANNError> {}
```

**trait 体是空的**——**于是**「纯标记」。 **五项约束**：`std::error::Error`、`Send`、`Sync`、`'static`、`Into<ANNError>`。 **泛型 `impl<T>` 用同样的约束**——**于是**「任何满足的 `T` 自动是 `StandardError`」。 **于是**「无需逐个手写」。

### `message!` 宏

```
#[cfg(any(test, feature = "testing"))]
macro_rules! message {
    ($($args:tt)*) => {
        $crate::ANNError::message(format!($($args)*))
    };
}
#[cfg(any(test, feature = "testing"))]
pub(crate) use message;
```

**`#[cfg(any(test, feature = "testing"))]`**——**于是**「只在 `cfg(test)` 或开了 `testing` feature 时编」。 **宏展开成 `$crate::ANNError::message(format!(…))`**——**于是**「先 `format!` 再交给 `ANNError::message`」。 **`pub(crate) use message;`**——**于是**「宏在本 crate 内可被 `use` 导入」。

<figure class="wiki-viz" data-viz="diskann-f100-error-module-facade" data-kind="flow-chart" data-title="DiskANN 的 error/mod.rs：错误模块的门面——再导出、StandardError、message! 宏"></figure>

## 数据结构长什么样

### 再导出一览

| 来源子模块 | 再导出名 |
|---|---|
| `ann_error` | `ANNError`、`ANNResult`、`ErrorContext`、`IntoANNResult` |
| `ranked` | `ErrorExt`、`Infallible`、`NeverTransient`、`RankedError`、`ToRanked`、`TransientError` |

**于是**「两组共十个名字」。 **于是**「子模块本身是 `pub(crate)`」。

### `StandardError` 的约束

| 约束 | 含义（按名字） |
|---|---|
| `std::error::Error` | 是标准错误 |
| `Send` | 可跨线程转移 |
| `Sync` | 可跨线程共享引用 |
| `'static` | 不带非 static 借用 |
| `Into<ANNError>` | 能转成 `ANNError` |

**于是**「五个约束写成 `+` 连接」。

### `message!` 宏

| 项 | 值 |
|---|---|
| 门控 | `#[cfg(any(test, feature = "testing"))]` |
| 匹配 | `($($args:tt)*)` |
| 展开 | `$crate::ANNError::message(format!($($args)*))` |
| 可见性 | `pub(crate) use message;`（同样受 cfg） |

**于是**「只在测试或 `testing` feature 下存在」。


**再导出表分组列出**：`ann_error` 四个、`ranked` 六个。

**`StandardError` 的约束表五项**。

**`message!` 宏的四项信息**：门控、匹配、展开、可见性。

**三张表**。

**共 23 行源码**。


**再看「再导出表第一行 `ann_error`」**：`ANNError`、`ANNResult`、`ErrorContext`、`IntoANNResult` 四个名字。

**第二行 `ranked`**：`ErrorExt`、`Infallible`、`NeverTransient`、`RankedError`、`ToRanked`、`TransientError` 六个。

**再看「`StandardError` 的五个约束」**：`std::error::Error`、`Send`、`Sync`、static 生命周期、`Into<ANNError>`。

**再看「表的说明：写成 `+` 连接」**。


**再看「`message!` 表里 `门控` 那行」**：`#[cfg(any(test, feature = "testing"))]`。

**再看「`匹配` 那行」**：`($($args:tt)*)`。

**再看「`展开` 那行」**：`$crate::ANNError::message(format!($($args)*))`。

**再看「`可见性` 那行」**：`pub(crate) use message;`。


**看「再导出表下面那句」**：两组共十个名字、子模块本身 `pub(crate)`。

**看「约束表下面那句」**：五个约束写成 `+` 连接。

**看「宏表下面那句」**：只在测试或 `testing` feature 下存在。

**三张表各有一句总结**。


**再看「约束表里 `std::error::Error` 那行」**：用全限定名写的。

**再看「`Send` 与 `Sync` 两行」**：自动 trait。

**再看「`Into<ANNError>` 那行」**：能转成错误类型。

**五行约束各一行表**。


**再看「`message!` 的 `展开` 列里 `$crate::` 的写法」**：用 `$crate` 而不是 `crate`。

**再看「`format!` 后面括号里 `$($args)*`」**：展开时填实参。

**再看「`macro_rules!` 是宏定义语法」**：`message` 是宏名。

**后面 `pub(crate) use message;` 是导入宏**。


**看「`StandardError` 是 `pub` 的」**：外部也能用它当约束。

**看「`ann_error`、`ranked` 是 `pub(crate)`」**：外部不能直接用它们。

**于是门面与约束一公开一私有**。


**看「再导出表里 `ANNResult` 这个名字」**：它来自 `ann_error`。

**看「`ErrorContext`」**：也来自 `ann_error`。

**看「`IntoANNResult`」**：同样来自 `ann_error`。

**三个加 `ANNError` 刚好四个**。


**再看「表下备注」**。

**约束表五个约束，一个一行。**

**宏表的门控、匹配、展开、可见性各占一行。**


**再看「本节开头点出的三张表」**：再导出表、约束表、宏表。

**没有第四张表**。

**因为本文件只有这些声明**。


**再看「三张表的格式」**：都用 Markdown 表。

**再导出表两列**：来源子模块、导出名。

**约束表两列**：约束、含义。

**宏表两列**：项、值。

**于是每一张表都只有两列**。


**再看「再导出表里 `IntoANNResult` 这个名字」**：带 `Into` 前缀。

**再看「`ToRanked` 这个名字」**：带 `To` 前缀。

**两个名字都是前缀加目标类型**。

**于是它们各自对着 `ANNResult` 与 `RankedError`**。


**再看「再导出表里 `NeverTransient` 这个名字」**：两个单词拼成。

**`Infallible` 这个名字**：它只由单独一个英文单词构成。

**于是名字风格不算严格统一**。

**但都是 `pub use` 列出来的**。

**本页不对命名风格作任何评价**。

## 怎么实现的

### 为什么子模块 `pub(crate)` 而名字 `pub use`

**子模块设为 `pub(crate)`**——**于是**「不让外部直接 `use error::ann_error`」。 **`pub use` 把名字提到 `error` 模块自身**——**于是**「外部只看 `error::ANNError`」。 **于是**「内部结构可改、对外路径稳定」。

### 为什么 `StandardError` 是空 trait

**trait 体 `{}`**——**于是**「没有方法要写」。 **它只是把五个约束打包成一个可写名字**。 **于是**「函数签名里可写 `impl StandardError`」。 **于是**「等价于手写那五项约束」。

### 为什么要有 blanket impl

**`impl<T> StandardError for T where T: …`**——**于是**「任何满足五项约束的 `T` 都自动实现」。 **于是**「不需要为每个错误类型手写 `impl StandardError`」。 **于是**「`StandardError` 成了约束的别名」。

### 为什么 `message!` 要 `format!` 再交 `ANNError::message`

**展开体 `$crate::ANNError::message(format!($($args)*))`**——**于是**「先把参数格式化成一个 `String`」。 **于是**「`ANNError::message` 接收这个字符串」。 **于是**「宏名小写 `message`、与关联函数同名但不是同一个东西」。

### 为什么 `message!` 受 `cfg` 门控

**`#[cfg(any(test, feature = "testing"))]`**——**于是**「测试里或开了 `testing` feature 才有」。 **于是**「生产构建里不存在这个宏」。 **于是**「`pub(crate) use message;` 也要同样门控」。

### 本页不展开的

**`ANNError`、`RankedError`、`ErrorContext` 等的定义**、**各再导出名的方法**、**谁用 `StandardError`**、**`testing` feature 的定义**——**本页没读**。


**文件开头版权头**：Microsoft Corporation、MIT。

**文件里没有模块级 doc 注释**。


**看「`pub(crate) mod ann_error;` 与 `pub use ann_error::{…}` 相邻两行」**：模块私有、名字再导出。

**看「`ranked` 也是同样的写法」**。


**看「`ranked` 的 `Infallible` 这个名」**：本页不读它的定义。

**看「`NeverTransient` 这个名」**：本页不读它的定义。


**看「`pub use` 写在一行里分两组」**：一组 `ann_error`、一组 `ranked`。

**看「`impl<T> … where T: …` 的写法」**：泛型参数用 `T`。


**看「`macro_rules! message` 的匹配器 `$($args:tt)*`」**：任意词法单元序列。

**看「展开体里也用 `$($args)*` 转发」**：原样传进 `format!`。


**看「`pub(crate) use ann_error` 没出现」**：用的是 `pub use`。

**看「两个 `pub(crate) mod` 各出现一次」**。


**看「一个 `impl<T> … where T: …` 行」**：用 `where` 子句而不是 `T: …` 直接写在 `impl` 后面。

**看「trait 的约束用 `+` 写在冒号后」**。


**看「`ann_error` 的 `ANNError` 和 `error` 模块同名的关系」**：是再导出。

**看「`ranked` 的 `RankedError`」**：也是再导出。


**再看「本文件没有函数定义」**。

**于是「实现」只是声明。**


**再看「本节每条都以『看』开头」**：都是逐行核对。

**没有一条凭推断**。


**再看「文件里有没有 `use std::…` 的导入语句」**：没有；约束里用的是全限定路径 `std::error::Error`。

**于是本文件没有一条 `use` 导进名字**。


**再看「`ranked` 的 `ErrorExt` 这个名字」**：带 `Ext` 后缀。

**于是本页只按名字登记、不展开语义**。

## 一次操作里数据怎么变

**外部写 `use diskann::error::ANNError;`**：`pub use` 使它在 `error` 下可见。

**外部写 `diskann::error::ann_error::ANNError`**：子模块是 `pub(crate)`——**于是**「外部路径不可用」。 **于是**「得走门面名」。

**写 `fn f<E: StandardError>(e: E)`**：任何 `std::error::Error + Send + Sync + 'static + Into<ANNError>` 的类型都能传。

**用 `message!("x={}", n)`**：只有在 `cfg(test)` 或 `testing` feature 下才有这个宏 → 展开成 `$crate::ANNError::message(format!("x={}", n))`。

**`pub(crate) use message;`**：让本 crate 别的模块可 `use crate::error::message;`。


**外部 `use diskann::error::ANNError`**：走门面名。

**`ann_error` 子模块路径外部不可用**。

**写 `fn f<E: StandardError>`**：任何满足五项约束的都能传。

**`message!` 只在测试或 `testing` feature 下展开**。

**于是生产构建里没有它**。


**看「`fn f<E: StandardError>(e: E)` 时哪些类型能传」**：满足五项约束的都行。

**看「`message!` 宏展开后的两步」**：先 `format!`、再 `ANNError::message`。

**看「展开体的 `$crate::` 前缀」**：指回本 crate 的根。

**于是宏在别处展开也能找到 `ANNError`**。


**看「本 crate 别的模块 `use crate::error::message;`」**：靠 `pub(crate) use` 让宏可导入。

**看「`ANNError` 的任何数据在这里变了吗」**：本文件不定义它、不构造它（除宏外）。

**于是本文件的职责只是路由**。


**看「`message!` 的 `$crate::ANNError::message(format!(…))` 两次调用」**：`format!` 是宏、`ANNError::message` 是关联函数。

**看「`ANNError::message` 收一个 `String`」**：本页只从展开式看。

**于是先格式化、再交错误类型**。


**看「外部能不能 `use diskann::error::ranked`」**：子模块是 `pub(crate)`，不行。

**看「外部能不能 `use diskann::error::RankedError`」**：`pub use` 让它可以。

**两者对比**：路径被收拢。


**看「`format!` 产生的 `String` 被谁接走」**：`ANNError::message`。

**看「这个函数返回什么」**：本页未读——只说它接收。

**看「宏调用处写什么」**：`message!("x={}", n)` 这种格式串加参数。

**于是与 `format!` 的写法一样**。


**看「传入 `E: StandardError` 后，调用方还能调它的方法吗」**：本页不展开。

**看「`StandardError` 有没有超方法」**：没有，trait 体空。

**于是它只是约束**。


**看「`ANNResult` 会不会是 `Result<_, ANNError>` 的别名」**：本页未读、不推断。

**看「`ErrorContext` 是不是一个结构体」**：本页未读。

**只说它们被再导出**。


**再看「数据这一节其实只做路由」**。

**于是本节列出四条路径。**

**门面、约束、宏、内部 use。**


**再看「本节开头列出的几条路径」**：外部 `use`、约束用法、宏调用、内部 `use`。

**它们互不干扰**。

**可以同时存在**。


**再看「路径一与路径二的区别」**：外部只认 `pub use` 的名字。

**再看「路径三与路径四」**：约束是公开的、宏是 crate 内用的。

**于是四条路径各有各的可见性**。

## 关键取舍

- **子模块 `pub(crate)`、名字 `pub use`。** 收拢路径；代价是「子模块路径不可达」。
- **两组再导出共十个名字。** 调用方一处 `use` 即可；代价是「门面要维护这份清单」。
- **`StandardError` 为空 trait 加 blanket impl。** 约束别名；代价是「不提供任何方法」。
- **五项约束写两遍（trait 与 impl）。** 显式；代价是「改一处要改两处」。
- **`message!` 只在测试/`testing` feature 下。** 不污染生产；代价是「生产不可用」。
- **宏先 `format!` 再调 `ANNError::message`。** 直接；代价是「多一次分配」——**推断**。
- **`pub(crate) use message;` 同样门控。** 内部可 `use`；代价是「要写两处 cfg」。
- **版权头 MIT、Microsoft。** 与仓库一致；代价是「无」。


**没有模块 doc**。


**两组都先 `pub(crate) mod` 再 `pub use`**。


**连 `Infallible`、`NeverTransient` 这种名也从 `ranked` 再导出**。


**泛型参数只用 `T`**。


**匹配器用 `tt` 而不是表达式列表**。


**子模块 `pub(crate)`、名字 `pub`**。


**impl 用 `where` 子句**。


**名字带前缀 `ANN`/`Ranked` 以便一眼分辨来源**。


**取舍都围绕「让门面保持薄」**。


**约束用全限定名 `std::error::Error`、不 `use`**。

## 边界与常见误解
- **本文件只 `pub use`、不新增同名类型。** 外部拿到的是原模块里定义的东西。
- **`ann_error` 与 `ranked` 两个子模块都不对外公开。** 外部只能看见再导出的名字。
- **`StandardError` 与 `message!` 是本文件里唯二自己定义的东西。** 一个公开、一个 cfg 门控。

- **`ann_error` 与 `ranked` 子模块是 `pub(crate)`、不是 `pub`。** 外部路径用 `pub use` 的名字。
- **`StandardError` 没有方法。** 只是把五项约束打包。
- **`StandardError` 有 blanket impl。** 满足约束的 `T` 自动实现。
- **`message!` 只在 test 或 `testing` feature 下存在。** 生产构建里没有。
- **宏名 `message` 与 `ANNError::message` 是不同东西。** 一个是宏、一个是关联函数。

- **三张表：再导出、约束、宏。** 都列全了。
- **子模块路径外部不可用。** 只能用 `pub use` 的名字。
- **`message!` 在生产构建里不存在。** 只在测试或 `testing` feature 下。

- **`$crate::` 前缀指回本 crate 的根。** 宏在别处展开也能找到 `ANNError`。
- **`StandardError` 的五项约束在 trait 与 impl 各写一遍。** 改一处要改两处。
- **`message!` 展开后先 `format!` 再 `ANNError::message`。** 两步。

- **本文件不定义 `ANNError`。** 只从 `ann_error` 再导出。
- **本文件不构造任何错误对象。** 只路由与转发。
- **`pub(crate) use message;` 让宏在本 crate 内可被 `use`。** 同样受 cfg 门控。

- **三张表各有一句总结。** 都能对上源码事实。
- **`message!` 展开里 `format!` 是格式化宏。** `ANNError::message` 是关联函数。
- **先格式化、再交给错误类型。** 本页只从展开式看。

- **约束表五行一一列出。** 不省略。
- **外部 `use diskann::error::RankedError` 可用。** 子模块路径 `ranked` 不可用。
- **外部能不能直接写 `error::ann_error` 本页看是不能。** 因为它是 `pub(crate)`。

- **`message!` 的调用写法与 `format!` 一样。** 格式串连同参数一起。
- **`ANNError::message` 返回什么本页未读。** 只说它接收 `String`。
- **`$crate` 不是 `crate`。** 宏里用前者指回定义处。

- **`StandardError` 是 `pub` 的。** 外部同样可以拿它用作约束。
- **`StandardError` 没有可以调用的超方法。** trait 体为空。
- **门面里两个子模块私有、十个名字公开。** 一公一私。

- **`ANNResult`、`ErrorContext`、`IntoANNResult` 都来自 `ann_error`。** 四个再导出。
- **这几个名字的具体定义本页未读、不推断。** 只说它们被再导出。
- **`Infallible`、`NeverTransient` 的具体定义本页未读。** 同样只说被再导出。

- **`StandardError` 只是一个空的 trait。** 任何满足五项约束的类型都自动实现它。
- **`error` 模块里有 `message!` 宏。** 但它只在测试或 `testing` feature 下存在。
- **子模块 `ann_error` 与 `ranked` 都是 `pub(crate)`。** 外部用不了子模块路径。
- **trait 与 impl 的约束写法一样。** 都是 `std::error::Error + Send + Sync + static 生命周期 + Into<ANNError>`。

- **三张表都只两列。** 它们是来源、名字、含义、项、值各一列。
- **四条路径各有各的可见性。** 公开的约束、crate 内的宏。
- **再导出不改变原名的定义。** 只是把它放进门面。

- **`IntoANNResult` 带 `Into` 前缀、`ToRanked` 带 `To` 前缀。** 名字对着目标类型。
- **这只是名字对照。** 本页没读它们的定义。

## 源码落点

- [两个私子模块与再导出](/D:/opensource-repos/vector/diskann/diskann/src/error/mod.rs#L6-L10)：`ann_error`、`ranked` 与两组 `pub use`。
- [`StandardError` 与 blanket impl](/D:/opensource-repos/vector/diskann/diskann/src/error/mod.rs#L12-L13)：空 trait 与泛型实现。
- [`message!` 宏与 `pub(crate) use`](/D:/opensource-repos/vector/diskann/diskann/src/error/mod.rs#L15-L23)：`#[cfg(any(test, feature = "testing"))]`、`macro_rules! message`、转发 `ANNError::message(format!(…))`。

## 参考

- [DiskANN 源码仓库](https://github.com/microsoft/DiskANN)：`rust/diskann/src/error/mod.rs`，本页所有符号的出处。
- [DiskANN 官方文档](https://github.com/microsoft/DiskANN#readme)：本页只用它说明 DiskANN 这个项目本身。

## 与主核 / AI 的关系

这一页是 DiskANN 的 `diskann/src/error/mod.rs`：两个 `pub(crate)` 子模块 `ann_error`/`ranked` 经 `pub use` 暴露 10 个名字；空 trait `StandardError` 把五项约束打包并有 blanket impl；`message!` 宏在 `cfg(any(test, feature = "testing"))` 下转发到 `ANNError::message(format!(…))`。需要记住三条边界——**子模块私有、名字经门面公开**、**`StandardError` 是约束别名无方法**、**`message!` 只在测试或 `testing` feature 下存在**。
