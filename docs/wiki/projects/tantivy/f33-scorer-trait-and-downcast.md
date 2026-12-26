---
project: tantivy
feature: scorer-trait-and-downcast
title: "打分器 trait Scorer：自身要求 Downcast + DocSet + 'static（能向下转、能逐文档走、不带借用），唯一的方法是 &mut self 的 score()->Score 且注明不缓存；impl_downcast! 给每个实现补上向下转的方法；另给 Box<dyn Scorer> 写了一条转发实现"
page_type: feature
schema_version: 2
refs:
  - path: src/query/scorer.rs
    symbols: [Scorer, DocSet, Score, Downcast, score, impl_downcast, DerefMut, deref_mut, Score]
  - path: src/fastfield/error.rs
    symbols: [FastFieldNotAvailableError, field_name, new, FieldEntry, name, Result, Error]
  - path: src/schema/named_field_document.rs
    symbols: [NamedFieldDocument, BTreeMap, OwnedValue, Serialize, Deserialize]
---

# 打分器 trait Scorer：自身要求 Downcast + DocSet + 'static（能向下转、能逐文档走、不带借用），唯一的方法是 &mut self 的 score()->Score 且注明不缓存；impl_downcast! 给每个实现补上向下转的方法；另给 Box<dyn Scorer> 写了一条转发实现

## 先讲个场景

查询在**一个段内**匹配了一批文档。**要逐个给它打分**——**而且不同查询（词项、短语、布尔…）各有各的打分方式。** **于是有一个 trait：能走文档、能给分、还能问「你是不是具体某个类型」（为优化）。**


查询在一个段里匹配了一批文档，需要逐个打分；不同查询（词项、短语、布尔）各有各的算法。

**于是这个 trait 把「打分」抽出来**：它自己不实现打分，但规定「一个能打分的对象」要长什么样。

**注意本题里的三个东西**：trait 本身、展开向下转的宏、以及给 `Box<dyn Scorer>` 的转发实现。

**下面先把这三个按次序说一遍，再看同目录附近那两个小类型。**

**这三个小文件彼此独立**——**一个是打分器 trait、一个是 fast field 错误、一个是文档的序列化形态。**

**一句话结束**：**打分器是「能走、能打分、能问类型」三合一的 trait。**

**这个文件很短**，**但它在查询路径上被到处用、被很多类型实现。**
## 一句话职责

`Scorer` 是一个 trait：**父约束三个**（`downcast_rs::Downcast`、`DocSet`、`'static`），**方法一个**（`fn score(&mut self) -> Score`）。`impl_downcast!(Scorer);` 为所有实现补上向下转方法。另有一条 `impl Scorer for Box<dyn Scorer>`——**转发** `deref_mut().score()`。

## 机制是什么

### trait 的声明

```
pub trait Scorer: downcast_rs::Downcast + DocSet + 'static {
    fn score(&mut self) -> Score;
}
```

**三项父约束**：

- **`Downcast`**——**于是**能向下转（`downcast_ref` 等）。
- **`DocSet`**——**于是**能 `advance()` / `doc()` 逐个走。
- **`'static`**——**于是**实现不能借用短生命周期的东西。

**唯一的方法**：**`fn score(&mut self) -> Score`**——**`&mut self`（要可变）、返回 `Score`。**

**注释说**：**「This method will perform a bit of computation and is not cached.」**——**于是**每次调都现算、调用方别指望缓存。 **于是**「打分」与「读文档号」是两回事：文章里那个 `doc()` 来自 `DocSet`、通常不贵；`score()` 单独说明要算。

### 那个宏

```
impl_downcast!(Scorer);
```

**来自 `downcast_rs`**——**于是**给每个实现 `Scorer` 的类型补上「转回具体类型」的方法。 **于是**「我有这个对象、想知道它是不是某个具体打分器」可以做到。

### `Box<dyn Scorer>` 的那条实现

```
impl Scorer for Box<dyn Scorer> {
    #[inline]
    fn score(&mut self) -> Score { self.deref_mut().score() }
}
```

**让 `Box<dyn Scorer>` 本身也实现 `Scorer`**——**于是**传参时可以直接给 `Box<dyn Scorer>`、不用先 `*` 拆一层。 **方法体只有 `self.deref_mut().score()`**——**一次解引用再调。** **`#[inline]`**——**于是**提示内联。

**「下面只有一条 `impl`」**——**本页只按文件里那一块说**（`DocSet` 的转发若在别处、本页不展开）。

<figure class="wiki-viz" data-viz="tantivy-f33-scorer-trait" data-kind="flow-chart" data-title="一个 trait 加一条转发实现：Scorer"></figure>

<figure class="wiki-viz" data-viz="tantivy-f33-fastfield-error-and-document" data-kind="matrix-grid" data-title="两个小类型：一个错误装字段名，一个文档是有序映射"></figure>

### 同目录附近的两个小东西

**`fastfield/error.rs`**：`FastFieldNotAvailableError { pub(crate) field_name: String }`，`#[error("Fast field not available: '{field_name:?}'")]`，`pub fn new(field_entry: &FieldEntry)` 取 `field_entry.name()`。 **于是**「请求一个没被定义成 fast field 的字段」时给这个错、错误消息里带字段名。

**`schema/named_field_document.rs`**：`pub struct NamedFieldDocument(pub BTreeMap<String, Vec<OwnedValue>>);`——**一个元组结构体包着一个有序映射**。 **于是**文档的「字段名 → 值列表」是一个有序表。 **`#[derive(Debug, Deserialize, Serialize)]`**——**于是**能序列化成 JSON 之类、也能反序列化。

## 数据结构长什么样

### `Scorer` 没有字段

**trait 只有方法。** **于是**实现它的是具体类型。 **`'static`** 约束让它不能持有生命周期参数。

### `FastFieldNotAvailableError` 一个字段

**`field_name: String`**、**`pub(crate)`**——**于是**外部不能直接读这个字段、但能看 `Display` 输出。 **`#[derive(Debug, Error)]`**——**于是**它实现了标准错误 trait。

### `NamedFieldDocument` 的元组字段

**`pub BTreeMap<String, Vec<OwnedValue>>`**——**`pub` 的元组字段**——**于是**可以直接 `.0` 访问。 **`OwnedValue`**——**于是**每个值都是拥有所有权的。 **`BTreeMap` 有序**——**于是**字段名按字典序输出。

### 那个 `Result` 别名

**`pub type Result<R> = result::Result<R, FastFieldNotAvailableError>;`**——**于是**这一模块内写 `Result<T>` 就带固定的错误类型。


**`Scorer` 是一个 trait、没有字段**——**于是**它不占内存、只是「约定」。

**`FastFieldNotAvailableError` 里那个 `field_name`**——**于是**错误消息里显示的就是这个字段名。

**`NamedFieldDocument` 这个名字**：**一个「用字段名作键的文档」**——**于是**它其实是「`BTreeMap` 的包装」。

**那个 `OwnedValue` 是值的拥有类型**——**于是**它不借用文档缓冲。

**这一节的四样：一个 trait、一个错误结构体、一个元组文档、一个有序映射。**

**它们不在同一文件里**——**于是**读的时候要分清哪个是 `query/` 的、哪个是 `fastfield/` 的、哪个是 `schema/` 的。

**那 `Result` 类型别名是一个泛型**——**于是**可以把成功类型填进 `R`。

**读完这一节，脑子里应该有三样东西**：一个 trait、一个错误类型、一个文档表示。

**都只有几个字、但各自的约束不同。**

**那个 `Score` 是什么类型**——**本页不展开**，**只说它是 `score()` 的返回类型。**

**`DocSet` 是父 trait**——**于是**它有「当前文档号」等方法；**本页不读它。**

**`downcast_rs::Downcast` 是一个 trait**——**于是**可以往下转类型。**

**`BTreeMap` 是标准库的**——**于是**有序映射是 Rust 自带的。

**这一段还有一点**：**`Result<R>` 的那个别名让「FastField 错误」在 `fastfield` 模块内各处统一。**

**于是**用 `?` 时不用每处写全名。

**读完那四样**：**一个 trait 规定「打分器」的约定；一个错误装「字段名」；一个文档表示把字段名映射到值列表；一个别名固定错误类型。**

**`Scorer` 的三项父约束决定它的实现必须能向下转、能走文档、不借短命数据。**

**那个 `NamedFieldDocument` 的元组字段是公开的**——**于是**调用方能直接拿它当 map。**

**这些都是「型」的层面，下面再看「值」的层面。**

**还有一处**：**那个错误类型只存「字段名」、不存「条目」**——**于是**它被克隆、传递的成本很低。

**而 `NamedFieldDocument` 整个是借 standard 的容器**——**于是**序列化走的是 serde 自己的规则。
## 怎么实现的

### 为什么 `Scorer` 要 `DocSet` 作父约束

**打分器必须先能定位文档**——**于是**「下一篇在哪」与「这一篇多少分」是两步、但同一个对象。 **于是**收集器拿到一个 `Scorer` 就能「前进 → 取分」循环。

### 为什么 `score` 是 `&mut self`

**有些打分器要维护内部状态**——**于是**可能改自己。 **于是**签名给可变借用。

### 为什么要有 `Box<dyn Scorer>` 自己的实现

**Rust 里 `Box<T>` 不会自动实现 `T` 的 trait**——**于是**手写一条转发、让 `Box<dyn Scorer>` 自身也能当 `Scorer` 传。 **于是**调用方能少拆一层。

### 为什么 `#[inline]`

**转发函数体只有一句**——**于是**内联后调用方直接看到那一句。 **于是**小开销。

### 本页不展开的

**`DocSet` 的定义**、**谁实现 `Scorer`**（词项打分器、短语打分器等）——**本页都没读。**


**先说「为什么 `Scorer` 要 `DocSet` 作父约束」**，再说「为什么 `score` 是 `&mut self`」。

**`impl_downcast!` 宏展开出来的东西**本页不逐行列——**只说它让向下转能用。**

**那条 `impl Scorer for Box<dyn Scorer>` 只写了 `score`**——**于是**可能 `DocSet` 的转发在别处。

**那个 `#[error(...)]` 是 `thiserror` 的写法**——**于是**它的 `Display` 由那句格式串生成。

**`#[derive(Debug, Error)]` 两个 derive**——**于是**它既可打印也是错误类型。

**那个 `NamedFieldDocument` 的 derive**——**于是**它能序列化成 JSON 也能从 JSON 反序列化。

**这一段讲三个小文件各自的写法**，不深入它们的调用者。

**第一个要说的就是那个 trait 的三个父约束各自先做了什么。**

**第二个要说的是 `impl_downcast!` 这个宏**——**于是**不需要每个类型手写向下转。

**先说那个「宏放在 trait 之后」**——**于是**它知道 `Scorer` 有几个实现者在编译期被展开。

**再说为什么那条 `Box<dyn Scorer>` 的实现 `#[inline]`**——**于是**编译器能把它内联掉。

**为什么 `NamedFieldDocument` 要 derive 两个 serde trait**——**于是**它既能写出也能读入。

**为什么 `FastFieldNotAvailableError` 要 derive `Error`**——**于是**能用 `?` 与错误转换。
## 一次操作里数据怎么变

**一个收集器拿到 `Scorer`**：`score()` → 返回一个 `Score`（一个浮点）。 **再调一次**：注释明说**不缓存**、于是重新计算。

**`Box<dyn Scorer>` 调 `score()`**：经 `deref_mut()` 拿到里面那个具体的 `Scorer` → 调它的 `score()`。

**`FastFieldNotAvailableError::new(field_entry)`**：读 `field_entry.name()` → 存成一个 `String`。 **`Display`** → `Fast field not available: "..."`（`field_name` 用 `{:?}`）。

**`NamedFieldDocument`** → 序列化成 JSON 时字段按 `BTreeMap` 的字典序出现。


**下面把几种「调 `score()`」的情形与 `FastFieldNotAvailableError` 的构造各走一遍。**

**再看一遍那个 `NamedFieldDocument` 的序列化：**它输出成一个对象、每个键下是一个数组**——**于是**一个字段可以有多个值。

**例如一个「标题」字段有两个词**：**在 `NamedFieldDocument` 里它是一个数组的两个元素。**

**再看一个「`FastFieldNotAvailableError` 被 `?` 抛出」**：**它会靠 `#[from]`/`#[error]` 的 derive 转成错误。**

**而 `new` 只接受一个 `FieldEntry`**——**于是**调用方先有那个字段条目、再把名字取出来。

**再看那个 `NamedFieldDocument` 的 `.0`**：**一个 `BTreeMap` 可以 `len()`、可以迭代。**

**下面再补一句**：**这些例子的数值都是按源码字面推出来的**，**本页并没有编译运行验证。**

**于是本节只讲「给什么进、什么出」**，**其它行为留给别的页。**

**先看一个「收集器拿一个打分器循环」**：**先 `DocSet::doc()` 拿文档号、再 `score()` 拿分、然后 `advance()` 去下一篇。**

**再调一次 `score()`**：**注释说不缓存、于是又算一遍。**

**再看「这个打分器是不是某个具体类型」**：**调用向下转、是就给 `Some` 否则 `None`。**

**再补一个「`field_entry` 没有名字」**——**本页不展开**，**只说 `new` 直接用 `name()`。**

**那段「收集器循环」**：**是典型的 `while` 遍历**——**于是**每次取一个文档号、一个分数。

**再说一遍**：**`score()` 不缓存**——**所以**「同一篇文档被打分两次」会算两遍。

**再看一个「字段名里带空格」**——**本页只说 `Display` 里它会被原文显示、外面包着引号。**

**再看一个「同一字段多个值」**——**于是** `NamedFieldDocument` 里那个 `Vec` 就派上用场了。**

**下面把「一篇文档被打分」这件事缩短成一句话**：**拿当前文档号、算分、推进。**

**三样来自两个 trait**：**文档号与推进来自 `DocSet`、分数来自 `Scorer`，同一对象。**

**于是「走文档」与「打分」是两步**——**二者不互相调用。**

**这一段到这里，下面讲取舍与选择的理由。**
## 关键取舍

- **`Scorer` 只加一个方法。** 实现容易；代价是「打分与导航靠父 trait 分层」。
- **`score` 是 `&mut self` 且不缓存。** 实现自由；代价是「每次调用都要算」。
- **要求 `Downcast` 并用宏展开。** 能向下转；代价是「`'static` 约束」。
- **要求 `'static`。** 向下转与 trait 对象可行；代价是「不能借用短命数据」。
- **给 `Box<dyn Scorer>` 写转发实现。** 少一层拆箱；代价是「多一份样板」。
- **`#[inline]` 转发。** 小开销；代价是「靠编译器决定」。
- **错误类型只带字段名。** 展示即可；代价是「字段是 `pub(crate)`」。
- **`NamedFieldDocument` 用 `BTreeMap`。** 有序、稳定；代价是「插入比哈希慢一点」。


**把向下转做进来**——**于是**收集器可以「看看这个打分器是不是某个具体类型」来做优化。

**代价是要求那个静态生命周期**：**于是**打分器不能借用短命数据。

**为什么 `NamedFieldDocument` 用元组结构体而不是具名字段**：**于是**能直接当个 map 用。

**为什么那个错误里字段是 `pub(crate)`**：**于是**本 crate 内能读、外面只能看消息。

**那个「给 `Box<dyn Scorer>` 也写一份实现」的代价**——**于是**多了一小段样板。

**为什么把「向下转」的宏放在 trait 定义之后紧接着**——**于是**读的人一眼知道这个 trait 支持向下转。

**为什么给 `Box<dyn Scorer>` 单独写而不是用 blanket impl**——**于是**只对它这一个类型。

**把这些加起来**：**一个很薄的 trait、一条转发、一个错误、一个文档表示**。

**它们各自的取舍上面都写过了。**

**那个 `Scorer` 没有提供 `Default` 之类的父约束**——**于是**它只要求那三样。

**那个 `Score` 没规定精度**——**本页不推断它是 `f32` 还是别的。**
## 边界与常见误解

- **`score()` 不缓存。** 注释明说。
- **`Scorer` 自带 `'static`。** 不是 `for<'a>`。
- **`Box<dyn Scorer>` 也实现了 `Scorer`。** 靠那条手写转发。
- **`FastFieldNotAvailableError.field_name` 是 `pub(crate)`。** 外部读不到字段。
- **`NamedFieldDocument` 的字段是 `pub`。** 能直接 `.0`。

- **`Scorer` 自己不实现打分。** 只是 trait。
- **`NamedFieldDocument` 的排序按字典序。** 因为用 `BTreeMap`。
- **错误消息里字段名用调试格式输出。** 带引号。
- **`FastFieldNotAvailableError::new` 收的是字段条目。** 不是字符串。
- **`NamedFieldDocument` 能直接 `.0`。** 元组字段是 `pub`。
- **`Result<R>` 别名固定了错误类型。** 就是那个错误。
- **本节为静态推断。** 未编译未运行。
- **只看一次调用的出入。** 其它留给别页。
- **`score()` 每次重算。** 不缓存。
- **向下转给的是 `Option`。** 不是那个具体类型。
- **收集器要自己推进。** 打分器不会。
- **`FastFieldNotAvailableError` 只装名字。** 不带字段条目本身。
- **`new` 直接调用 `name()`。** 假设它有名字。
- **同一篇文档再次打分也重算。** 不缓存。
- **`XmlName` 之类本页未答。** 只说字面。
- **字段名带空格也会原样显示。** 只是包在引号里。
- **同一字段可有多个值。** `Vec<OwnedValue>`。
- **文档号与推进来自 `DocSet`。** 分数来自 `Scorer`。
- **两者是同一个对象。** 只是来自不同 trait，调用时看不出差别。
- **它不是 `Iterator`。** 走文档靠父 trait `DocSet` 的方法完成。
- **`score` 是 `&mut self`、不是 `&self`。** 可能改内部状态。
- **`score` 每次调用都重新计算。** 同篇文档两次也一样，不存结果。
- **`NamedFieldDocument` 的值列表可能为空。** 它是一个 `Vec`，长度可以是零，不保证非空。
## 源码落点

- [`Scorer` 的父约束与方法](/D:/opensource-repos/search/tantivy/src/query/scorer.rs#L12-L19)：`pub trait Scorer: downcast_rs::Downcast + DocSet + 'static { fn score(&mut self) -> Score; }`、注释 `This method will perform a bit of computation and is not cached.`。
- [`impl_downcast!(Scorer)`](/D:/opensource-repos/search/tantivy/src/query/scorer.rs#L21)：`impl_downcast!(Scorer);`。
- [`Box<dyn Scorer>` 的转发实现](/D:/opensource-repos/search/tantivy/src/query/scorer.rs#L23-L28)：`impl Scorer for Box<dyn Scorer> { #[inline] fn score(&mut self) -> Score { self.deref_mut().score() } }`。
- [`FastFieldNotAvailableError` 的类型、消息与 `new`](/D:/opensource-repos/search/tantivy/src/fastfield/error.rs#L8-L24)：`#[error("Fast field not available: '{field_name:?}'")] pub struct FastFieldNotAvailableError { pub(crate) field_name: String }`、`pub fn new(field_entry: &FieldEntry)`。
- [`Result` 别名](/D:/opensource-repos/search/tantivy/src/fastfield/error.rs#L27)：`pub type Result<R> = result::Result<R, FastFieldNotAvailableError>;`。
- [`NamedFieldDocument` 的元组结构体](/D:/opensource-repos/search/tantivy/src/schema/named_field_document.rs#L13-L14)：`#[derive(Debug, Deserialize, Serialize)] pub struct NamedFieldDocument(pub BTreeMap<String, Vec<OwnedValue>>);`。

## 参考

- [Tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`src/query/scorer.rs`、`src/fastfield/error.rs`、`src/schema/named_field_document.rs`，本页所有符号的出处。
- [`downcast-rs` 文档](https://docs.rs/downcast-rs/latest/downcast_rs/)：本页只用它确认「`impl_downcast!` 为 trait 的所有实现补上向下转的方法」这条语义。

## 与主核 / AI 的关系

这一页是 Tantivy 的 `Scorer` trait：三个父约束（`Downcast`、`DocSet`、`'static`）、一个 `score(&mut self)` 方法（不缓存）、一个把向下转方法展开出来的宏、以及给 `Box<dyn Scorer>` 的转发实现；顺带看了 `FastFieldNotAvailableError` 与 `NamedFieldDocument` 两个小类型。需要记住三条边界——`score` 不缓存、`Scorer` 要求 `'static`、以及 `FastFieldNotAvailableError` 的字段是 `pub(crate)`。
