---
project: diskann
feature: allocator-forwarding-alignment
title: "分配器契约只有两个方法：一份刻意不带上下文的错误类型，以及转发表头时「把布局原样还回去」这条规矩"
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/alloc/traits.rs
    symbols: [AllocatorError, AllocatorCore, Allocator, allocate, deallocate]
  - path: diskann-quantization/src/alloc/aligned.rs
    symbols: [AlignedAllocator, alignment, NotPowerOfTwo, allocate, A4, A8, A16, A64, A4096, raw]
  - path: diskann-garnet/src/alloc.rs
    symbols: [AlignToEight, allocate, deallocate, AllocatorCore, GlobalAllocator, align_to]
  - path: diskann-quantization/src/alloc/mod.rs
    symbols: [GlobalAllocator, AllocatorCore, AllocatorError]
---

# 分配器契约只有两个方法：一份刻意不带上下文的错误类型，以及转发表头时「把布局原样还回去」这条规矩

## 先讲个场景

查询引擎里有些内存必须**按指定边界对齐**：SIMD 加载要求、量化码本的分块布局、以及 FFI 边界上从外部递进来的字节切片。这些需求各不相同但同构——**都是「在系统分配器前加一层，把对齐抬高」**。

抬高对齐本身不难，难在**释放时要还原**：底层分配器要求「释放时传的布局必须与分配时完全相同」，而包装层在分配时改过布局。若释放时忘了改回去，底层要么算错块大小、要么直接崩溃。

这段代码（`diskann-quantization/src/alloc`）给了这个问题的完整答案：一个只有两个方法的 trait、一份刻意不许携带上下文的错误类型、以及两个演示「改上去再改回来」的包装实现。


第二层麻烦在**错误路径不能再分配**。分配失败的报错若想带上下文（「要了多大、为何失败」），就需要在报错时再分配一块内存——**而正是因为分配不可用，才走到这条路径上**。
## 一句话职责

`AllocatorCore` 声明 `allocate(layout) -> Result<NonNull<[u8]>, AllocatorError>` 与 `unsafe deallocate(ptr, layout)`；`Allocator` 只是「`AllocatorCore + Clone`」的别名，由覆盖全域的实现补齐。`AlignedAllocator` 与 `AlignToEight` 各是一个抬高对齐的包装，两者的 `deallocate` 都必须把布局重新抬到同一对齐再转发。

## 机制是什么

### 只有两个方法，但两个都带布局

```
fn allocate(&self, layout: std::alloc::Layout) -> Result<NonNull<[u8]>, AllocatorError>;
unsafe fn deallocate(&self, ptr: NonNull<[u8]>, layout: std::alloc::Layout);
```

**释放也要求布局**——这是这份契约的核心。对比 `std::alloc::dealloc` 只要求「指针与布局」，看似一样，但这里的 `deallocate` 多了一条明确文档：

> 「`layout` is the same layout that was passed to [`Self::allocate`] for this pointer.」

**这条要求是转发正确性的全部基础。** 若一个包装层在 `allocate` 里把 `align` 从 4 抬到 8、而在 `deallocate` 里传的是调用方给的原始布局（align 4），底层就会用一个比实际分配更小的对齐去计算块头——**在多数实现里这会导致错误的偏移计算或断言失败**。

### 安全契约写在 trait 上，而不是写在实现上

trait 的文档注释里有两条 `# Safety` 段落，一条约束**实现者**、一条约束**调用方**：

对实现者：

> 「if `allocate` succeeds, the returned slice has a length of at least `layout.size()` bytes and an alignment of at least `layout.align()`. If this cannot be satisfied, then an error **must** be returned.」

注意两个措辞细节：**「at least」**（可以更大，不可以更小）与**「must」**（不能靠「尽力而为」蒙混）。于是「返回一块比要求更大的内存」是合法的——这给实现者留了向上取整的空间。

对调用方，三条按序：

1. `ptr` 是「currently allocated」——并给出标准库的定义链接；
2. `ptr` 与 `allocate` 返回的**切片指针具有相同的基址**；
3. `layout` 与当初传给 `allocate` 的**完全相同**。

**第 2 条「相同基址」这句话值得注意**：`NonNull<[u8]>` 是「胖指针」（数据指针 + 长度），而 `deallocate` 拿到的也是同一个胖指针。要求基址相同意味着**不能把返回的切片切成一条子切片再拿去释放**。这条约束把「释放必须用原样的指针」这件事说清楚了。

<figure class="wiki-viz" data-viz="diskann-f98-allocator-forwarding" data-kind="layer-graph" data-title="两个分配器，一个转发的规矩"></figure>

### 错误类型刻意不带任何上下文

```
#[derive(Debug, Clone, Copy, PartialEq, Eq, Error)]
#[error("unknown allocation error")]
pub struct AllocatorError;
```

**它是一个单元结构（unit struct），没有字段。** 文档注释把理由写在最前面：

> 「This type is limited in what it can contain because additional context inevitably requires more memory allocation, which is what we're trying to avoid.」

**这句话是整份代码里最值得记住的一条自我约束。** 一般的 Rust 库会在这里放一个带 `String` 或 `Box<str>` 的错误（比如「尝试分配 12345 字节但失败了」），但那需要在**分配失败的路径上再做一次分配**——而这条路之所以被执行，正是因为分配不可用。

于是「错误消息不能提要求」这条设计原则在这里被推到极致：**连一个 `usize` 都不带**。代价是诊断信息为零，收益是这条路径永远可执行。


把这四条放在一起看，这个模块的设计是**「把契约压到最小、把不变式写进注释」**：两个方法、一个零字段错误、两个单字段包装、以及三条散落在注释里的不变式（`PowerOfTwo` 非零、布局必须原样、指针基址必须相同）。
## 数据结构长什么样

### `AlignedAllocator` 用 u8 存指数，而不是存值

```
pub struct AlignedAllocator {
    /// This represents a power of 2.
    alignment: u8,
}
```

**字段存的是「对齐值的二进制对数」，不是对齐值本身。** 构造时 `alignment.raw().trailing_zeros() as u8` 把「2 的幂」压成指数；读取时 `1usize << (self.alignment as usize)` 还原。

这条压缩让结构只有**一个字节**（加上可能的填充总共也很小），于是它可以是 `Copy`、可以随建随丢。**而 `Layout` 里本来就只存指数的低位**，所以这条表示与底层一致。

那条 `// CAST:` 注释解释了为什么转换无损：

> 「`trailing_zeros` returns as most 63 (because we've removed 0), so the conversion is always lossless.」

**「we've removed 0」指的是 `PowerOfTwo` 类型保证非零**——于是 `trailing_zeros` 的上界是 63 而不是 64，`as u8` 永远不丢信息。**这是一条把类型不变量转成注释的例子**：`PowerOfTwo::raw()` 的返回值保证非零这件事，在这个文件里只能靠注释传达。

<figure class="wiki-viz" data-viz="diskann-f98-aligned-power-two" data-kind="matrix-grid" data-title="十一个常量指数与两次转换"></figure>

### `NotPowerOfTwo` 是一个从不被构造的错误

```
#[derive(Debug, Clone, Copy, Error)]
#[error("alignment {0} must be a power of two")]
pub struct NotPowerOfTwo(usize);
```

它带一个 `usize` 字段并在消息里显示它——**与 `AllocatorError` 的零字段形成对比**。

这条对比很说明问题：`NotPowerOfTwo` 只在**构造期**（由调用方给出非法对齐）出现，那时分配还没失败、内存还可用；而 `AllocatorError` 只在实际分配失败时出现。**同一个模块里两个错误类型的信息量不同，因为它们的发生时机不同。**


### 两个包装都只持一个字段

`AlignedAllocator` 只有一个 `alignment: u8`，`AlignToEight` 更极端——**它一个字段都没有，是个零大小的类型**。

零大小意味着 `AlignToEight` 的实例不占任何内存，于是任何持有它的结构体都不会因此变大。**这是「行为全在方法里、状态全无」的类型能达到的最优形状。**

代价是它只能表达「固定对齐到 8」这一条策略——若需要「对齐到可配值」就得像 `AlignedAllocator` 那样带一个字段。**两者并存正好覆盖了「固定」与「可配」两种用法。**

### `Poly` 是这条链的容器

`Poly` 这个名字在几个文件里反复出现——它是「持有一个分配器」的容器。**`Allocator` 要求 `Clone` 正是为了让 `Poly` 能被复制**：每个副本各持一份分配器（对零大小的 `AlignToEight` 来说这一步开销极小）。

于是「容器可复制」与「分配器可复制」是绑定的：**若某个分配器不可克隆，它就无法放进 `Poly`**。这条绑定是 `Allocator` 这个别名存在的全部理由。

两个包装的派生列表都是 `#[derive(Debug, Clone, Copy)]`——**`Copy` 让它们可以按值传递而不必借用**，这对一个「只承载一条策略」的类型是合适的。
## 怎么实现的

### 两个包装的 `deallocate` 都在「改回去」

`AlignToEight` 的实现是：

```
fn allocate(&self, layout: Layout) -> Result<NonNull<[u8]>, AllocatorError> {
    let layout = layout.align_to(8).map_err(|_| AllocatorError)?;
    GlobalAllocator.allocate(layout)
}

unsafe fn deallocate(&self, ptr: NonNull<[u8]>, layout: Layout) {
    let layout = layout.align_to(8).expect("invalid layout provided");
    unsafe { GlobalAllocator.deallocate(ptr, layout) }
}
```

**两处都调 `align_to(8)`**——这是转发正确性的具体做法。而两者的错误处理**不同**：`allocate` 里失败映射成 `AllocatorError`，`deallocate` 里失败用 `expect` 直接 panic。

差异的理由写在注释里：

> 「Lint: The given `layout` **should** be the same as that passed to `allocate`, which must have succeeded for the pointer to be valid in the first place.」

**「既然分配成功过、那么同一个布局再抬一次也必然成功」**——这个推理成立的前提正是调用方遵守「传同一个布局」那条契约。于是这里把「契约违反」处理成 panic 而不是错误返回：**在 `unsafe` 函数的释放路径上，一旦契约被违反就已经是未定义行为了，返回错误也无济于事。**

`#[expect(clippy::expect_used)]` 这个属性说明**本仓的 lint 禁止 `expect`**，这里是显式豁免。豁免的理由就写在下面那两行注释里。

### 全局分配器是转发的终点

两个包装最终都转发到 `GlobalAllocator`。它的名字暗示了实现：**用系统全局分配器**。于是这条链路是「包装 → 包装 → … → 系统分配器」，每一层只做一次布局变换。

**这条链可以任意加长**，因为每层都遵守同一条规矩（分配时改、释放时改回去）。而 `Allocator: Clone` 这条额外要求存在的理由也在这里：**链上的每一层都持有一份包装的副本**，`Poly` 之类的容器可以有多个持有者。


这段代码里没有一处 `unsafe` 以外的检查——**`unsafe` 只出现在两处**：trait 声明（`unsafe trait` 与 `unsafe fn deallocate`）与 `AlignToEight::deallocate` 里那一次转发调用。**其余全是安全代码。**
## 一次操作里数据怎么变

设调用方请求「128 字节、对齐 4」。`AlignToEight::allocate` 先把布局抬成「128 字节、对齐 8」（`align_to` 不改 size），转发给系统分配器，返回一个对齐 8 的 128 字节块。

**注意返回值满足契约**：长度 ≥ 128、对齐 ≥ 8 ≥ 4。于是「比要求更严格」是允许的。

释放时：调用方传回**原始布局**（对齐 4）。`AlignToEight::deallocate` 再 `align_to(8)` 得到对齐 8，转发给系统分配器——**这次系统分配器看到的布局与分配时完全相同**，于是能正确算出块大小。

若省略这次 `align_to`，系统分配器会看到「对齐 4」而被要求释放一个「对齐 8」的块——在大多数实现里这会触发断言或算错偏移。

再看 `AlignedAllocator::A4096` 的一次分配：请求「1000 字节、对齐 64」，包装把它抬到「1000 字节、对齐 4096」，系统分配器返回一个 4096 对齐的块。**这条「把大对象对齐到页边界」的做法在分配量化码本时有用**，代价是可能浪费最多 4095 字节的块头。

最后看一条失败路径：某次分配真的失败（内存不足）。`AllocatorError` 是一个零字段结构被返回。**错误里没有任何信息表明「要了多大」**——这是那条自我约束的直接后果。调用方若要诊断，只能靠自己的上下文（它知道自己刚才要了什么）。


第六个场景是「两层包装串联」：先过一个「对齐 8」再过一个「对齐 64」。分配时第一层抬到 8、第二层抬到 64，系统分配器看到 64；释放时反过来（其实顺序无关）各自再抬一次，最终也是 64。

**这条串联的正确性依赖每一层都改回去**。若中间某层忘了，系统分配器看到的布局就与分配时不同——**而错误的来源在那一层，症状却出现在系统分配器里**。这是这类包装最难排查的一类缺陷。

第七个场景是「`AlignedAllocator::alignment()` 被反复调用」：每次调用都做一次 `1usize << exponent`。**这条移位成本可以忽略**，而它换来的好处是「存一个字节」——对齐值最大到 4096 只需 13 位指数，用 `usize` 存值反而占 8 倍空间。
## 关键取舍

- **只有两个方法。** 契约最小、实现最快；代价是无法表达「重新分配」「零初始化」这类便利操作。
- **`deallocate` 要求布局。** 转发正确；代价是调用方必须保存原始布局。
- **`AllocatorError` 零字段。** 失败路径永不再分配；代价是诊断信息为零。
- **`NotPowerOfTwo` 带一个 `usize`。** 构造期信息完整；代价是它与前者不一致（但发生时机不同）。
- **`AlignedAllocator` 用指数存对齐。** 一个字节、可 `Copy`；代价是每次读要算一次移位。
- **`deallocate` 里用 `expect` 而非返回错误。** 契约违反已是未定义行为；代价是崩溃而不是上报。
- **`Allocator` 要求 `Clone`。** 链上每层可各持一份；代价是所有实现都必须可克隆。

## 边界与常见误解

- **返回的内存可以比要求更大。** 契约是「至少」，不是「恰好」。
- **释放必须用原始布局。** 包装层改过布局，就要在释放时改回去。
- **释放必须用原来的胖指针。** 切成子切片再释放违反「相同基址」这条。
- **`AllocatorError` 不带任何信息。** 诊断要靠调用方自己的上下文。
- **`deallocate` 里的 `expect` 是刻意的。** 契约被违反时已是未定义行为。
- **`alignment` 字段是指数不是值。** 读它要用 `1usize << n`。
- **`Allocator` 只是 `AllocatorCore + Clone` 的别名。** 实现者只需管两个方法。

- **零大小的分配器类型是合法的。** `AlignToEight` 不占内存，行为全在方法里。
- **多层包装串联时每层都要改回去。** 少一层，错误症状会出现在系统分配器里。
- **`Allocator` 的 `Clone` 要求是为 `Poly` 容器服务的。** 不可克隆的分配器放不进去。
- **`alignment()` 每次调用都移位。** 成本可忽略，换来一个字节的存储。
- **两个包装都是 `Copy`。** 于是可以按值传给需要分配器的容器。
- **全部 `unsafe` 只有两处。** trait 声明与 `AlignToEight` 的一次转发。
- **`deallocate` 是 `unsafe fn`，调用方要自己写 `unsafe` 块。** 哪怕实现是安全的包装。
- **`GlobalAllocator` 是转发的终点。** 包装链的末端是系统全局分配器。
## 源码落点

- [刻意不带上下文的错误](/D:/opensource-repos/vector/diskann/diskann-quantization/src/alloc/traits.rs#L9-L17)：`AllocatorError` 的单元结构与那句「additional context inevitably requires more memory allocation」。
- [两个方法与两条安全契约](/D:/opensource-repos/vector/diskann/diskann-quantization/src/alloc/traits.rs#L19-L43)：`AllocatorCore` 的 `# Safety` 段落、「at least」与「must」两个措辞、以及调用方三条前提里的「same base pointer」。
- [`Allocator` 的别名与全域实现](/D:/opensource-repos/vector/diskann/diskann-quantization/src/alloc/traits.rs#L45-L51)：`Allocator: AllocatorCore + Clone` 与 `impl<T> Allocator for T where T: AllocatorCore + Clone {}`。
- [用指数存对齐](/D:/opensource-repos/vector/diskann/diskann-quantization/src/alloc/aligned.rs#L14-L38)：`alignment: u8` 的注释、`trailing_zeros() as u8` 与那条「we've removed 0」的 CAST 注释、`1usize << (self.alignment as usize)`。
- [十一个对齐常量](/D:/opensource-repos/vector/diskann/diskann-quantization/src/alloc/aligned.rs#L17-L33)：`A4` 到 `A4096` 的十一行。
- [带一个字段的构造期错误](/D:/opensource-repos/vector/diskann/diskann-quantization/src/alloc/aligned.rs#L40-L43)：`NotPowerOfTwo(usize)` 与 `alignment {0} must be a power of two`。
- [两个包装的「改上去再改回来」](/D:/opensource-repos/vector/diskann/diskann-garnet/src/alloc.rs#L11-L28)：`AlignToEight` 的 `align_to(8)` 两次、`allocate` 映射成错误而 `deallocate` 用 `expect`、以及 `#[expect(clippy::expect_used)]` 与那两行理由。

## 参考

- [DiskANN 源码仓库](https://github.com/microsoft/DiskANN)：`diskann-quantization/src/alloc/` 与 `diskann-garnet/src/alloc.rs`，本页所有符号的出处。
- [Rust 标准库 `Layout::align_to`](https://doc.rust-lang.org/std/alloc/struct.Layout.html#method.align_to)：本页只用它确认「`align_to` 抬高对齐而不改 size、可能失败」这条语义。

## 与主核 / AI 的关系

这是「给系统分配器加一层对齐包装」的一组最小做法：两个方法的契约、一份不许携带上下文的错误、以及转发时「分配改上去、释放改回来」这条规矩。需要记住的三条边界是——释放必须传原始布局与原始胖指针、错误类型不带信息是刻意的、以及 `deallocate` 里的 `expect` 是契约违反的合理收场。把第一条忽略，会在某个对齐包装上得到「偶尔崩溃、换个分配量就不崩」这种极难归因的缺陷。
