---
project: diskann
feature: graph-strategy-markers
title: "diskann/src/graph/strategy.rs 的两个单元结构体：FullPrecision（全程满精度，索引与搜索都用未压缩向量）与 Quantized（全程量化空间，若满精度可用只用于最后重排）；都 derive(Debug, Clone, Copy)、无字段无方法；被 diskann-bftree 与 diskann-providers 用作类型标签"
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/strategy.rs
    symbols: [Debug, Clone, Copy, FullPrecision, Quantized]
  - path: diskann/src/graph/mod.rs
    symbols: [pub mod strategy, pipnn, index, misc]
---

# diskann/src/graph/strategy.rs 的两个单元结构体：FullPrecision（全程满精度，索引与搜索都用未压缩向量）与 Quantized（全程量化空间，若满精度可用只用于最后重排）；都 derive(Debug, Clone, Copy)、无字段无方法；被 diskann-bftree 与 diskann-providers 用作类型标签

## 先讲个场景

DiskANN 的图索引要能**「只在满精度向量上操作」**，也要能**「在量化向量上操作」**。 **这两种策略在 `diskann/src/graph/strategy.rs` 里被写成两个「没有字段的结构体」**。 **这一页看这两个标记类型与它们的注释。**


DiskANN 的图索引要能「只在满精度向量上操作」，也要能「在量化向量上操作」。

**这两种策略在 `diskann/src/graph/strategy.rs` 里被写成两个「没有字段的结构体」。**

**这一页看这两个标记类型与它们的注释。**

**下面先说文件内容。**

**它在 `graph` 模块下**——**于是**路径 `diskann::graph::strategy`。

**下面进入正文。**

**再看「这个文件共 15 行」**——**于是**「很短」。

**于是**「一屏看完」。

**再看「它的 `Debug` 打印」**——**于是**「只会打出名字」。

**再看「注释里用词」**——**于是**「full precision、quantized space」。

**于是**「这一页把这两个名字的含义讲清楚、再指出它们在哪被引用」。

**于是**「读者下次看到这两个名字就知道它们是策略标记」。

**于是**「这一节也就到此为止了。」
## 一句话职责

`diskann/src/graph/strategy.rs`（15 行）定义两个 **unit struct**：**`pub struct FullPrecision;`** 与 **`pub struct Quantized;`**，都 `#[derive(Debug, Clone, Copy)]`。 **`FullPrecision` 的注释**：**「完全以满精度工作……索引与搜索的所有操作都用未压缩的满精度向量。」** **`Quantized` 的注释**：**「完全在量化空间里工作……索引与搜索的所有操作都用量化向量。若满精度向量可用，它们只用于最后的重排步骤。」** **它们没有字段、没有方法**——**于是**「纯标记、由使用它们的 provider 解释」。

## 机制是什么

### 文件内容

```
#[derive(Debug, Clone, Copy)]
pub struct FullPrecision;

#[derive(Debug, Clone, Copy)]
pub struct Quantized;
```

**各一个单元结构体、各一行一个 derive**——**于是**「文件极短」。 **于是**「整份文件里没有 `impl` 块」。 **于是**「不实现任何 trait（除派生那三个）」。

### 两份注释

**`FullPrecision`**：**「Operates entirely with full precision — All indexing and search operations use the uncompressed full-precision vectors.」**

**`Quantized`**：**「Operates entirely in the quantized space — All indexing and search operations use quantized vectors. If full-precision vectors are available, they are only used for the final reranking step.」**

**于是**「两份注释、两种语义」。 **于是**「注释就是全部行为说明」。

### 谁用它们

**`diskann-bftree/src/provider.rs`** 里：**`use diskann::{ graph::{ stuff..., strategy::{FullPrecision, Quantized}, ... } }`**——**于是**它从 `diskann::graph::strategy` 引入这两个名字。 **`diskann-providers/src/model/graph/provider/async_/common.rs`** 里：**`pub use diskann::graph::strategy::{FullPrecision, Quantized};`**——**于是**「再导出」。

**于是**「两个下游 crate 引用」。 **于是**「一个 import、一个 re-export」。

<figure class="wiki-viz" data-viz="diskann-f115-graph-strategy-markers" data-kind="flow-chart" data-title="graph::strategy：FullPrecision 与 Quantized 两个零大小标记"></figure>

## 数据结构长什么样

### 两个类型

| 类型 | 形式 | derive | 文档注释要点 |
|---|---|---|---|
| `FullPrecision` | `pub struct FullPrecision;`（无字段） | `Debug, Clone, Copy` | 全程满精度；索引与搜索都用未压缩向量 |
| `Quantized` | `pub struct Quantized;`（无字段） | `Debug, Clone, Copy` | 全程量化空间；满精度向量只在最后重排 |

**于是**「两个都是单元结构体」。 **于是**「都是零大小」。 **于是**「都只派生三个 trait」。

### 没有的

**没有字段**——**于是**不能带参数。 **没有方法**——**于是**不会自己做什么。 **没有 `impl` 块**——**于是**「纯标记」。 **于是**「由下游 provider 决定怎么解释」。

### 模块导出

**`graph/mod.rs` 里 `pub mod strategy;`**——**于是**`diskann::graph::strategy::{FullPrecision, Quantized}`。 **于是**「路径就是 `graph::strategy`」。


**读完这一节**：**两个类型一张表**——**于是**形状清楚。

**「两个都无字段」**——**于是**零大小。

**「都只派生三个 trait」**——**于是**没有比较。

**再看「那张表的三列」**——**于是**「类型、形式、derive 与要点」。

**于是**「一行一个类型」。

**再看「『没有的』一小段」**——**于是**「没有字段、没有方法、没有 `impl`」。

**于是**「三样都没有」。

**再看「表里那两行的 `derive` 列」**——**于是**都写 `Debug, Clone, Copy`。

**于是**「一字不差」。

**于是**「没有 `PartialEq`」。

**再看「`FullPrecision` 那一行」**——**于是**「要点：全程满精度」。

**再看「`Quantized` 那一行」**——**于是**「要点：全程量化、满精度只重排」。

**再看「『没有的』那三个词」**——**于是**「没有字段、没有方法、没有 `impl`」。

**于是**「这两个类型上没有任何可以调用的东西」。

**于是**「读这个文件的人只能靠注释理解」。

**再看「`graph/mod.rs` 的 `pub mod strategy;`」**——**于是**「模块公开」。

**于是**「路径 `diskann::graph::strategy`」。

**再看「这张表之外」**——**于是**「没有别的类型」。

**于是**「文件里就这两个 `struct`」。

**于是**「没有 `enum`」。

**于是**「没有 `trait`」。

**于是**「没有函数」。

**再看「表里的『derive』列」**——**于是**「三个 trait」。

**于是**「`Debug`、`Clone`、`Copy`」。

**于是**「一个打印、两个复制」。

**再看「表里的『文档注释要点』列」**——**于是**「两行各一句」。

**再看「表里没列出的」**——**于是**「模块路径没列」。

**于是**「`graph::strategy` 单独说了」。

**于是**「导出在一段里」。

**于是**「这一节完」。

**再看「为什么这张表写两组『derive』」**——**于是**「因为它们取自两个不同 `struct`」。

**于是**「各一行」。

**于是**「两行并列」。

**于是**「看表就知道一样」。

**再看「这一段里的『零大小』」**——**于是**「单元结构体不占字节」。

**于是**「泛型实例里它不增加内存」。

**于是**「这正是零大小标记类型的意义所在」。

**于是**「不需要额外的存储」。

**于是**「它们只存在于编译期、运行时没有实例可言」。

**于是**这一节就写到这里为止了。


**再看「表里那两行和它们的位置」**——**于是**「表里从 `FullPrecision` 到 `Quantized`」。

**于是**「共两行」。

**于是**「两行一样长」。


**再看「表里这两行各是什么」**——**于是**「一行一个策略」。

**于是**「都归 `graph::strategy` 模块」。
## 怎么实现的

### 为什么用单元结构体

**「策略是编译期类型参数」**——**于是**零大小类型。 **于是**「没有运行时开销」。 **于是**「由泛型实参选择哪一份实现」。 **本页不展开泛型在哪里被用**。

### 为什么派生 `Debug, Clone, Copy`

**`Debug`**：调试打印。 **`Clone` / `Copy`**：零大小、可复制。 **于是**「三个都轻」。 **于是**「不派生 `PartialEq` 等」。

### 为什么 `Quantized` 的注释有「若满精度可用」

**注释说**：**「If full-precision vectors are available, they are only used for the final reranking step.」**——**于是**「量化空间里搜、满精度只用来最后重排」。 **于是**「这对应『重排』这一步」。 **于是**「但本文件没有实现重排」。

### 为什么它的名字与 `diskann-bftree` 里的用法可能要小心

**`diskann-bftree` 的 `provider.rs` 文档**里对这两个名字另有描述：**`FullPrecision`「只从满精度部分取数据，不用量化向量……」**；**`Quantized`「……以球面距离在量化空间里做全部操作，后处理只把候选 ID 复制过去、不重排」**。 **于是**「同一对名字、两处注释的语气不同」——**本页只按字面记**。 **于是**「读的人要看是哪份注释」。

### 本页不展开的

**`glue::SearchStrategy` 等 trait**、**`BfTreeProvider` 的泛型参数怎么用这两个类型**、**`QuantVectorProvider`**——**本页都没读**。


**再看「为什么不给它加方法」**——**于是**「标记不需要方法」。

**于是**「由泛型实参选择哪一份实现」。

**于是**「运行时不能换」。

**再看「`Quantized` 的『最后重排』」**——**于是**它在 `diskann-bftree` 那边被说成「不重排」。

**再看「为什么是 `pub struct` 而不是 `pub enum`」**——**于是**「两个独立类型」。

**于是**「可各作泛型参数」。

**于是**「不互斥于一个枚举里」。

**再看「两段注释里的英文」**——**于是**「Operates entirely with full precision」与「Operates entirely in the quantized space」。

**于是**「几乎同构」。

**于是**「差别在第二句」。

**再看「这两个名字为什么不带 `Strategy` 后缀」**——**于是**「就叫 `FullPrecision`、`Quantized`」。

**于是**「读起来短、也够用」。

**再看「为什么在本文件里没有 `impl`」**——**于是**「策略由泛型 trait 约束下游实现」。

**于是**「本文件只给标签」。

**再看「`#[derive(...)]` 那一行」**——**于是**「三个名字用逗号隔开」。

**再看「两个结构体名与文件名」**——**于是**「文件叫 `strategy.rs`」。

**于是**「里面两个策略」。

**再看「本文件的版权头」**——**于是**「Microsoft MIT」。

**于是**「不是 Apache」。

**再看「为什么有两份不同的注释」**——**于是**「一份在 `diskann`、一份在 `diskann-bftree`」。

**于是**「两处注释各自的视角有所不同」。

**再看「有没有 `#[non_exhaustive]`」**——**于是**「没有」。

**于是**「外部也能构造出 `FullPrecision` 这类值、没有限制」。
## 一次操作里数据怎么变

**这里没有数据**：**两个类型都没有字段**——**于是**「没有数据可变」。 **它们的「变化」只发生在「选哪个类型参数」这一步**：

**选 `FullPrecision`**：**下游按注释在满精度向量上做索引与搜索**。

**选 `Quantized`**：**下游在量化空间里做索引与搜索**；**若满精度可用，只在最后重排**。

**引入**：**`use diskann::graph::strategy::{FullPrecision, Quantized};`**——**于是**名字可用。

**再导出**：**`pub use diskann::graph::strategy::{FullPrecision, Quantized};`**——**于是**「diskann-providers 的 `async_/common.rs` 也让别人用」。


**下面按「选类型 → 引入 → 再导出」说。**

**先看选类型**：**`FullPrecision` 或 `Quantized`** → 下游按注释办事。

**再看引入**：**`use diskann::graph::strategy::{FullPrecision, Quantized};`**。

**再看再导出**：**`pub use`** → `diskann-providers` 的 `async_/common.rs`。

**再看「其实没有数据」**——**于是**「这两个类型不存任何东西」。

**于是**「『变』只发生在选类型」。

**再看「`Quantized` 被选时」**——**于是**「下游在量化空间里搜」。

**再看「引入之后能干什么」**——**于是**「可以把它当泛型实参」。

**于是**「如 `BfTreeProvider<f32, NoStore, FullPrecision>` 之类」——**本页按字面推断类型参数位置、未核**。

**于是**「本页只说到引入这一步」。

**再看「`diskann-providers` 的再导出」**——**于是**「别的 crate 也能用这两个名字」。

**于是**「`pub use` 一行」。

**于是**「路径短了」。

**再看「注释说『只在最后重排』意味着什么」**——**于是**「中间过程不碰满精度」。

**于是**「只有最后一步才取满精度向量」。

**于是**「这就是『全部在量化空间操作』」。

**再看「`FullPrecision` 被选时」**——**于是**「索引与搜索都用未压缩向量」。

**于是**「不会去碰量化向量那一层」。

**于是**「与注释第一句一致」。

**再看「『若满精度可用』这个条件」**——**于是**「有时满精度并不存在」。

**于是**「那就没有重排」。

**于是**「只有量化」。

**再看「这三个步骤的先后」**——**于是**「选类型是设计期定的」。

**于是**「引入是写代码时的一行 `use`」。

**于是**「再导出是给别处用」。

**再看「`diskann-bftree` 的注释」**——**于是**「它还说 `FullPrecision` 时起点会被过滤掉」。

**于是**「『起点』是搜索的起始节点」。

**于是**「本页只按字面提这一句、不展开过滤怎么做的」。

**再看「三步其实是三个层次」**——**于是**「设计、写码、复用」。

**于是**「从上层到下层」。

**于是**「没有运行时步骤」。
## 关键取舍

- **用单元结构体当标记。** 零开销；代价是「无字段无行为」。
- **编译期类型参数。** 由泛型选择；代价是「运行时不能切换」。
- **只派生 `Debug, Clone, Copy`。** 轻；代价是「无比较」。
- **没有方法。** 纯标记；代价是「注释是唯一说明」。
- **两份注释、没有代码。** 文档驱动；代价是「容易与下游注释不一致」。
- **`FullPrecision` 说「未压缩」。** 直白；代价是「要读下游才知道怎么用」。
- **`Quantized` 说「最后重排」。** 语义；代价是「本文件没实现重排」。
- **在 `graph/mod.rs` 里 `pub mod strategy;`。** 公开模块；代价是「路径长」。
- **被 `diskann-bftree` 与 `diskann-providers` 引用。** 复用；代价是「跨 crate」。
- **不加 `#[non_exhaustive]` 之类。** 简单；代价是「可被外部构造」。


**选择编译期标记而不是运行时枚举**——**于是**零开销。

**代价是**「运行时不能切」。

**两个名字都很直白**——**于是**「读名知义」。

**注释写成两段**——**于是**「每个类型一份说明」。

**代价是**「得读注释才知道语义」。

**不带后缀**——**于是**「名字短」。

**只放标签**——**于是**「文件最小」。

**没有 `PartialEq`**——**于是**「不能比较两个 `FullPrecision`」。

**量化只用于重排前的那一步**——**于是**「精度换速度」。

**用 MIT 许可**——**于是**「宽松」。

**再看「两个类型都没实现 `Display`」**——**于是**「不能直接打印给人看」。

**于是**「只能借 `Debug` 的默认输出来看它」。
## 边界与常见误解

- **两个都是单元结构体、无字段。** 零大小。
- **没有方法、没有 `impl`。** 这一文件只是两个声明。
- **`FullPrecision` 的注释说「未压缩的满精度向量」。** 不是「压缩的」。
- **`Quantized` 的注释说「满精度只用于最后重排」。** 不是「不用满精度」。
- **不要与下游注释混淆。** `diskann-bftree` 的 `provider.rs` 里对这两个名字另有版本的说法。

- **两个类型都无字段。** 连数据都没有。
- **只派生三个 trait。** 没有 `PartialEq`。
- **没有 `impl` 块。** 纯声明。
- **没有字段。** 这两个类型本身不存储任何东西、也不带任何参数、没有数据。
- **「变」只发生在选类型参数。** 不是运行时切换。
- **两个类型的 derive 一字不差。** 三个都只有 `Debug, Clone, Copy`。
- **可以当泛型实参。** 引入之后。
- **模块公开。** `pub mod strategy;`。
- **可以再导出。** `diskann-providers` 一行 `pub use`。
- **文件里只有两个 `struct`。** 没有 `enum`、没有 `trait`、没有函数。
- **「全部在量化空间操作」=中间过程不碰满精度。** 只看注释。
- **`Debug`、`Clone`、`Copy` 三个 trait。** 一个打印、两个复制。
- **`FullPrecision` 时索引与搜索都用未压缩向量。** 注释第一句。
- **『若满精度可用』是个条件。** 不存在就没有重排。
- **没有重排时只有量化。** 按注释。
- **表里两组 derive 取自两个 `struct`。** 一行一个。
- **选类型是设计期、引入是写代码时、再导出是给别处用。** 三步。
## 源码落点

- [`FullPrecision` 的声明与注释](/D:/opensource-repos/vector/diskann/diskann/src/graph/strategy.rs#L5-L11)：`#[derive(Debug, Clone, Copy)] pub struct FullPrecision;`。
- [`Quantized` 的声明与注释](/D:/opensource-repos/vector/diskann/diskann/src/graph/strategy.rs#L13-L19)：`#[derive(Debug, Clone, Copy)] pub struct Quantized;`。
- [`graph/mod.rs` 里的 `pub mod strategy;`](/D:/opensource-repos/vector/diskann/diskann/src/graph/mod.rs#L29-L30)：导出路径。
- [`diskann-bftree` 的引入](/D:/opensource-repos/vector/diskann/diskann-bftree/src/provider.rs#L21-L36)：`strategy::{FullPrecision, Quantized},`。
- [`diskann-providers` 的再导出](/D:/opensource-repos/vector/diskann/diskann-providers/src/model/graph/provider/async_/common.rs#L19)：`pub use diskann::graph::strategy::{FullPrecision, Quantized};`。

## 参考

- [DiskANN 源码仓库](https://github.com/microsoft/DiskANN)：`diskann/src/graph/strategy.rs`，本页所有符号的出处。
- [Rust 单元结构体说明（cppreference 的 Rust 等价：Rust book 的 structs）](https://doc.rust-lang.org/book/ch05-01-defining-structs.html)：本页只用它确认「单元结构体是零大小、无字段」这一语义。

## 与主核 / AI 的关系

这一页是 DiskANN `graph::strategy` 的两个零大小标记：`FullPrecision`（全程满精度）与 `Quantized`（全程量化空间、满精度只用于最后重排）。需要记住三条边界——它们是纯标记、无字段无方法（只派生 `Debug, Clone, Copy`），由下游 provider 解释，并且 `diskann-bftree` 的 `provider.rs` 里对这两个名字另有一份说法，读数时看清是哪一份注释。
