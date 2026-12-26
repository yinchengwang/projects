---
project: diskann
feature: async-bound-bundles-empty-traits
title: "四个给编译器看的名字：把三条界折成一个、把输出类型也绑进去、用一个空壳方法补证明、以及把常数搬进类型域"
page_type: feature
schema_version: 2
refs:
  - path: diskann-utils/src/future.rs
    symbols: [SendFuture, AsyncFriendly, AssertSend, send]
  - path: diskann-utils/src/internal.rs
    symbols: [slice_to_nonnull, mut_slice_to_nonnull, box_to_nonnull, nonnull_to_box]
  - path: diskann-wide/src/constant.rs
    symbols: [Const, Constant, value, SupportedLaneCount, BitMaskType]
  - path: diskann-label-filter/src/document.rs
    symbols: [Document, new, vector, attributes]
  - path: diskann-label-filter/src/query.rs
    symbols: [FilteredQuery, new, query, filter_expr]
---

# 四个给编译器看的名字：把三条界折成一个、把输出类型也绑进去、用一个空壳方法补证明、以及把常数搬进类型域

## 先讲个场景

泛型代码写多了就会遇到同一类麻烦：**约束太长**。`T: Send + Sync + 'static` 要重复写几十遍；`impl Future<Output = T> + Send` 也要重复写；编译器在处理巨大的复合「未来值」时会丢掉内层已经成立的 `Send` 证明，于是最外层的 `Future` 被认为不满足 `Send`。

这些都不是逻辑问题，而是**表达问题**。`diskann-utils/src/future.rs` 里的四个名字就是四种表达手段：两个空 trait 负责打包约束、一个别名式 trait 负责把输出类型也折进去、一个空壳方法负责给编译器补一条证明。

同一目录还有两处更「结构性」的小工具：`internal.rs` 用 `NonNull` 承载切片、`constant.rs` 把常数搬到类型域以换取编译期的类型选择。


第三类麻烦更微妙：**常数与类型的选择要发生在编译期**。SIMD 代码里「四个 lane 的掩码用什么整数类型」这个问题，答案随 lane 数变化，而 lane 数本来就是一个常量泛型参数。直接写成运行期条件是不行的——类型不能在运行期选。于是需要一条把常数搬进类型域的通路。

这四件事有一个共同点：**它们都不改变运行时的任何值**。四个名字的全部意义都在编译期。
## 一句话职责

`AsyncFriendly` 是空 trait，等同于 `Send + Sync + 'static` 三条界合一；`SendFuture<T>` 是空 trait，等同于「是 `Future<Output = T>` 且 `Send`」；`AssertSend::send()` 是一个不收不放、只标注 `Send` 的空壳方法。`Const<N>` 是一个无字段的类型，只用来在类型层面承载整数 `N`，由 `Constant` 与 `SupportedLaneCount` 两个 trait 把它映射成具体值或具体类型。

## 机制是什么

### 空 trait + 全域实现 = 约束的别名

```
pub trait AsyncFriendly: Send + Sync + 'static {}
impl<T> AsyncFriendly for T where T: Send + Sync + 'static {}
```

两行就把「三条界」变成了「一个名字」。写法上有两个要点：**trait 体是空的**（不声明任何方法），**并且有一个覆盖全部类型的实现**（`impl<T> ... for T where ...`）。

第一条让这个 trait 不带来任何行为；第二条让它成为**纯粹的条件式别名**——任何满足那三条界的类型自动获得它，不需要手写 `impl`。

代价在语义上：`AsyncFriendly` 这个名字**没有描述任何性质**，它只描述了「三条界的组合」。所以读代码的人必须回到定义处才知道它到底要求什么。文档注释把这一点写在最前面（「The bounds Send + Sync + 'static are often required by type parameters to make Futures Send + Sync + 'static. This trait bundles these into a single super-trait for convenience.」）。

`SendFuture<T>` 同理，但它**把输出类型作为泛型参数带上了**：

```
pub trait SendFuture<T>: core::future::Future<Output = T> + Send {}
impl<T, U> SendFuture<T> for U where U: core::future::Future<Output = T> + Send {}
```

于是签名里写 `F: SendFuture<T>` 就同时表达了「是个未来值」「输出是 `T`」「可发送」三件事。**这比写 `F: Future<Output = T> + Send` 更短，代价是失去了「能直接对它调 `Future` 的方法」这一便利**——因为 `SendFuture` 只是 super-trait 的转发，方法仍要通过 `Future` 才能调。

<figure class="wiki-viz" data-viz="diskann-f97-async-bound-bundles" data-kind="layer-graph" data-title="四个约束工具各自的用途"></figure>

### `AssertSend::send()`：一个不做事的方法，只为把界写实

```
pub trait AssertSend: core::future::Future {
    fn send(self) -> impl core::future::Future<Output = Self::Output> + Send
    where Self: Sized + Send,
    { self }
}
impl<T: core::future::Future> AssertSend for T {}
```

`send()` 的实现体是 `self`——**它不改变任何东西**。它的全部作用是：**在返回值类型上写上 `+ Send`**。

文档注释解释了为什么需要它：async 函数依赖类型推断自动推导返回的未来值的 `Send`/`Sync` 界，但**对于像本仓里那样的巨大未来值，`rustc` 会丢掉相当多信息**，导致「内层未来值的界被忘记」，最终大未来值无法被证明为 `Send`。`send()` 让调用方**显式地把这条证明写出来**：返回值声明为 `impl Future + Send`，于是编译器必须接受这一点。

注意 `where Self: Sized + Send` 这个条件——**`send()` 只对本身已是 `Send` 的未来值可用**。也就是说它不能凭空把不可发送的东西变成可发送，只能**把已经成立的证明暴露出来**。这是一条重要的边界：它是辅助，不是能力。

`impl<T: core::future::Future> AssertSend for T {}` 让任何未来值都能调 `send()`。


把这四个名字与同目录那两个包装结构并排看，会发现这一族的共同特征是**极薄的类型**：四个约束工具没有运行时数据，两个包装结构只有字段与访问器。**逻辑全在用到它们的地方**，这些类型只负责让那些地方的代码能写出来、能编过。

还值得记一条：`AssertSend::send()` 是**在 trait 里定义默认方法**而不是在自由函数里。这样任何未来值都能直接 `.send()`，不需要 import 一个辅助函数——**「方法调用语法」比「函数调用」更贴近使用点的直觉**。
## 数据结构长什么样

### `Const<N>` 是一个零字段类型

```
pub struct Const<const N: usize> {}
```

它没有字段，只在类型参数里带一个常数 `N`。配套的两个 trait 把它映射出去：`Constant` 给出**值**（`fn value() -> usize` 返回 `N`），`SupportedLaneCount` 给出**类型**（关联类型 `BitMaskType`）。

`SupportedLaneCount` 的实现是一串按 `N` 分支的：

```
impl SupportedLaneCount for Const<1> { type BitMaskType = u8; }
impl SupportedLaneCount for Const<2> { type BitMaskType = u8; }
impl SupportedLaneCount for Const<4> { type BitMaskType = u8; }
impl SupportedLaneCount for Const<8> { type BitMaskType = u8; }
impl SupportedLaneCount for Const<16> { ... }
```

**从 1 到 8 都用 `u8` 当掩码类型**——因为 8 个 lane 恰好塞进一个字节。再往上就换更宽的类型。于是「给定 lane 数，掩码用什么整数类型」这条判断**发生在编译期**，不需要运行期的 `if` 或查表。

注释也说明了为什么要绕这一圈：「把 const 泛型搬进类型域，以绕开与 const 泛型参数相关的使用与编译期计算问题」。`Const<N>` 就是一个桥梁：**让常数可以先被当作类型，再由 trait 实现变成值或另一个类型。**

<figure class="wiki-viz" data-viz="diskann-f97-const-to-type-domain" data-kind="matrix-grid" data-title="从常数到类型的两次映射"></figure>


### 为什么这些 trait 都不声明方法

空 trait 的价值在于「可以被当作约束用」。若 `AsyncFriendly` 声明了任何方法，所有实现方都要提供它——而它本来只是一组界的合称，没有任何行为要表达。

同理 `SendFuture<T>` 也不声明方法：它要表达的正是 `Future` 已有的东西。**声明方法反而会让它变成既有界又有新行为的混合体**，签名的读者就分不清哪些是必须实现的。

### 关联类型与关联函数的分工

`Constant` 只有关联函数 `value()`，返回一个值；`SupportedLaneCount` 只有关联类型 `BitMaskType`，给出一个类型。**同一份 `Const<N>` 上挂着两条不同的映射，一条通向值域、一条通向类型域。**

这条分工正好对应它们的用途：需要「具体多少 lane」时取前者，需要「用哪种整数装掩码」时取后者。两者都不需要实例——它们都是路径调用，没有 `self`。

三个约束 trai 的另一个共同点是**都没有关联类型**（`Constant` 与 `SupportedLaneCount` 除外，它们各有一个）。一个不带关联类型的空 trait 是纯粹的「条件式别名」；一旦带上关联类型，它就变成「要给出某样东西」的契约。**这一条差别决定了它能不能被覆盖全域实现**——`Constant` 与 `SupportedLaneCount` 都只能针对具体 `N` 逐个实现，不能写 `impl<T>`。

`Document` 与 `FilteredQuery` 的字段都是私有的，访问器是 `pub(crate)`。**这条可见性让「造一个」与「读字段」分成两种权限**：外部 crate 可以构造并交出去，但只有本 crate 的代码能取出内部的两部分。

这两个包装结构各自只多一个字段：`Document` 的向量是借用、`FilteredQuery` 的向量是持有。**借用与持有之别来自「写入一次」与「查询复用」两种使用频率**。
## 怎么实现的

### `document.rs` 与 `query.rs`：两个只做包装的结构体

`Document<'a, V>` 持一个 `&'a V` 与一个 `Vec<Attribute>`；`FilteredQuery<V>` 持一个 `V` 与一个 `ASTExpr`。两者各有 `new` 与两个 `pub(crate)` 访问器。

**访问器是 `pub(crate)` 而不是 `pub`**：外部能造它们、能用它们，但**取不出内部字段**。这保证了「只有本 crate 的实现能拆开这两个包装」——一条按需收敛的可见性。

`FilteredQuery` 派生 `Clone`（`Document` 没有）——因为查询要被多处使用，而文档只在一次写入里出现一次。**派生什么由使用方式决定**，不是惯例。

### `internal.rs`：`NonNull` 与一次 `unsafe` 的配对

`slice_to_nonnull`、`mut_slice_to_nonnull` 与 `box_to_nonnull` 都用 `NonNull::new_unchecked`，注释写明理由：**切片的基址指针保证非空**（即使长度为零，`as_ptr()` 也返回一个非空的对齐地址）。

反向的 `nonnull_to_box` 是 `unsafe fn`，且注释要求两条前提：`p` 必须来自一次 `box_to_nonnull` 且当时切片长度恰好是 `len`，并且**必须与那次调用唯一配对**以避免双重释放。

**这组函数的价值是把「切片/盒子一定非空」这条事实写进类型**，于是下游不必反复判空。代价是所有反向转换都必须带着那段 Safety 契约，且由调用方保证配对。


这几个文件加起来不到一百五十行，其中一半是文档注释。**注释比代码重要**——`send()` 与 `SupportedLaneCount` 的注释都在解释「为什么要这么绕」，因为绕的原因本身不属于代码能表达的信息。
## 一次操作里数据怎么变

设某处写 `async fn f() -> R`。它返回的未来值类型由编译器推断。若这个未来值很大、内含多层嵌套，推断过程中「内层可发送」这条事实可能丢失，于是把 `f()` 的结果放进要求 `Send` 的位置时编译失败。

修法是在需要的地方写 `.send()`：返回值被声明为 `impl Future<Output = R> + Send`，编译器据此接受。**运行时什么都没发生**——`send()` 只是把 `self` 原样返回。

再看 `AsyncFriendly` 的使用：某结构体的泛型参数写 `IT: VectorId + IntoUsize + AsyncFriendly`。这条约束在编译期展开为「`IT` 是向量 id、可转成 usize、可发送、可同步、且不是借用的」。**三合一的名字让这行签名短了，也让「日后要加第四条界」只需要改一处。**

看 `Const` 的一条路径：某泛型代码用 `Const<N>` 与 `SupportedLaneCount` 约束掩码类型，于是 `N = 4` 时 `BitMaskType` 是 `u8`、`N = 16` 时是别的。**这两个具体类型在编译期被选中**，生成代码里没有 `N` 的比较。

最后看 `nonnull_to_box` 的一次调用：从某个 `NonNull<T>` 与长度 `len` 造回 `Box<[T]>`。若 `len` 与当初盒子的长度不同，或者这个指针已经被还原过一次，就会**越界访问或双重释放**——这正是那条 Safety 注释要防的两种情形。


第六个场景是「包装结构被多次使用」：`FilteredQuery` 派生 `Clone`，于是同一个查询可以同时交给内层处理与外层过滤两处，各持一份。而 `Document` 只持一个传入的向量引用与一个属性列表——它被设计成「一次写入」的载体，不需要复制，于是不派生 `Clone`。

这两条差异不是风格，而是**使用次数的直接体现**。

第七个场景是「`N` 不在映射表里」：若某处用 `Const<3>`，而没有为它写 `SupportedLaneCount` 实现，则代码**编译失败**——不是运行期报错。这正是把判断搬到类型域的目的：**非法 lane 数在建索引之前就被拒绝**。

第八个场景是「同一份未来值被两处要求 `Send`」：第一处已经调过 `.send()`、第二处直接接受那个结果。**因为 `send()` 的返回类型里写了 `+ Send`，第二处不必再调一次**。这条收益来自「返回值类型携带了界」这件事。
## 关键取舍

- **空 trait + 全域实现代替长约束串。** 签名短、改一处即生效；代价是名字不描述性质。
- **`SendFuture<T>` 把输出折进名字。** 签名更短；代价是不能直接调 `Future` 的方法。
- **`AssertSend::send()` 不做事。** 只补证明、零运行时成本；代价是它是**辅助而非能力**，不能把不可发送变可发送。
- **`Const<N>` 把常数搬进类型域。** 编译期选类型；代价是多一层 trait 映射。
- **包装结构的访问器 `pub(crate)`。** 只能内部拆包；代价是外部要新增用法得改 crate 内部。
- **`NonNull` 承载切片/盒子。** 下游零判空；代价是所有反向转换都带 Safety 契约。


六条取舍围绕同一条主线：**把表达成本从使用点搬到定义点**。约束串搬到空 trait、输出类型搬到名字里、证明搬到一个空壳方法、常数搬到类型参数。每搬一次，使用点就短一点，定义点就多一层抽象。
## 边界与常见误解

- **`AsyncFriendly` 不描述任何性质。** 它只是三条界的合称。
- **`send()` 只对已是 `Send` 的未来值可用。** 它暴露证明，不创造证明。
- **`AssertSend` 的存在是为了绕开编译器的推断丢失。** 它不是运行期机制。
- **`Const<N>` 没有字段。** 它的全部信息在类型参数里。
- **`SupportedLaneCount` 的映射在编译期发生。** 生成代码里没有 lane 数的比较。
- **`nonnull_to_box` 必须与 `box_to_nonnull` 唯一配对。** 否则双重释放或越界。
- **`Document` 没有派生 `Clone` 而 `FilteredQuery` 有。** 由使用方式决定，不是惯例。

- **这些 trait 都不声明方法。** 声明方法会迫使实现方提供无意义的行为。
- **`FilteredQuery` 可克隆而 `Document` 不可。** 由「要被用几次」决定。
- **`Const<N>` 的两个映射都是路径调用，没有实例。** 不存在「创建一个 `Const<4>` 对象」这回事。
- **未实现映射的 lane 数会在编译期被拒。** 不是运行期报错。
- **带关联类型的空 trait 不能覆盖全域实现。** 必须针对具体的 `N` 逐个写。
- **`send()` 的返回值已带 `Send` 界。** 下游不必再调一次。
- **两个包装结构的字段私有、访问器 `pub(crate)`。** 外部只能造不能拆。
- **`Document` 借用向量而 `FilteredQuery` 持有。** 对应「写入一次」与「查询复用」两种频率。
## 源码落点

- [三条界合成一个名字](/D:/opensource-repos/vector/diskann/diskann-utils/src/future.rs#L22-L32)：`AsyncFriendly` 的空 trait 体、`Send + Sync + 'static` 的 super-trait 与覆盖全域的实现。
- [输出类型也折进名字](/D:/opensource-repos/vector/diskann/diskann-utils/src/future.rs#L8-L11)：`SendFuture<T>` 与它的全域实现。
- [补证明的空壳方法](/D:/opensource-repos/vector/diskann/diskann-utils/src/future.rs#L38-L60)：`send()` 返回 `impl Future + Send`、`where Self: Sized + Send`、实现体是 `self`、以及注释里「`rustc` 会丢掉信息」那段理由。
- [常数搬进类型域](/D:/opensource-repos/vector/diskann/diskann-wide/src/constant.rs#L4-L20)：`pub struct Const<const N: usize> {}`、`Constant` 的 `value()` 返回 `N`。
- [按 lane 数映射掩码类型](/D:/opensource-repos/vector/diskann/diskann-wide/src/constant.rs#L22-L50)：`SupportedLaneCount` 的关联类型、`Const<1..8>` 全映射到 `u8`、以及注释里「没有好办法直接把无符号整数写出来」。
- [`NonNull` 的三个正向转换](/D:/opensource-repos/vector/diskann/diskann-utils/src/internal.rs#L5-L19)：`new_unchecked` 与「切片基址保证非空」的 SAFETY 注释。
- [反向转换的两条前提](/D:/opensource-repos/vector/diskann/diskann-utils/src/internal.rs#L21-L35)：`nonnull_to_box` 的 `unsafe fn`、长度必须匹配、必须唯一配对。
- [两个只做包装的结构体](/D:/opensource-repos/vector/diskann/diskann-label-filter/src/document.rs#L5-L21)：`Document<'a, V>` 的字段与 `pub(crate)` 访问器。
- [查询包装的 `Clone`](/D:/opensource-repos/vector/diskann/diskann-label-filter/src/query.rs#L5-L22)：`FilteredQuery<V>` 派生 `Clone`、两个 `pub(crate)` 访问器。

## 参考

- [DiskANN 源码仓库](https://github.com/microsoft/DiskANN)：`diskann-utils/src/future.rs`、`diskann-utils/src/internal.rs`、`diskann-wide/src/constant.rs`、`diskann-label-filter/src/`，本页所有符号的出处。
- [Rust 参考：trait 与 super-trait](https://doc.rust-lang.org/reference/items/traits.html)：本页只用它确认「空 trait 可以存在、可以有覆盖全域的实现、super-trait 约束会向下传递」这几条语法事实。

## 与主核 / AI 的关系

这是「把约束与证明做成可复用的名字」的一组手段：三条界折成一个空 trait、输出类型折进另一个、以及用一个不做事的方法把编译器的证明写实。需要记住的三条边界是——`AsyncFriendly` 这样的名字不描述性质因此必须回查定义、`send()` 只能暴露已成立的 `Send` 而不能创造它、以及 `Const<N>` 的信息全在类型参数里。把第二条当成「一个转换函数」，会在一个本来不可发送的未来值上尝试，然后困惑于编译错误为什么没有消失。
