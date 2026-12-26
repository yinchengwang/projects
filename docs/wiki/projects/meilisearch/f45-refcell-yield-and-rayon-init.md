---
project: meilisearch
feature: refcell-yield-and-rayon-init
title: "借用失败时礼让而不是等待：单线程借用标志只能让出，以及把「每线程初始化一次」折成一次错误收敛"
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/update/new/ref_cell_ext.rs
    symbols: [RefCellExt, try_borrow_mut_or_yield, borrow_mut_or_yield, track_caller, try_borrow_mut]
  - path: crates/milli/src/update/new/parallel_iterator_ext.rs
    symbols: [ParallelIteratorExt, try_arc_for_each_try_init, try_for_each_init, Arc, into_inner]
  - path: crates/meilisearch-types/src/compression.rs
    symbols: [to_tar_gz, from_tar_gz, GzEncoder, GzDecoder, Builder, Archive, safe_unpack]
  - path: crates/milli/src/heed_codec/beu32_str_codec.rs
    symbols: [BEU32StrCodec, bytes_decode, bytes_encode, split_at, from_be_bytes, from_utf8]
---

# 借用失败时礼让而不是等待：单线程借用标志只能让出，以及把「每线程初始化一次」折成一次错误收敛

## 先讲个场景

索引更新的并行阶段里，若干任务共享一个 `RefCell` 包着的可变状态。它们不是各自一个线程，而是**同一个线程上的多个任务**（由并行执行器调度），于是 `RefCell` 的借用冲突不是「线程竞争」，而是「同一线程上两个任务同时要可变借用」。

这种冲突不能用锁解决——**没有锁可等**：`RefCell` 的借用标志只有「借用中」与「空闲」，若当前任务阻塞等待，持有者（同线程的另一个任务）就永远没有机会运行。**阻塞即死锁。**

唯一出路是**让出（yield）**：把当前任务挂起、让同线程的其他任务继续跑，之后再回来重试借用。


第二层麻烦在**并行初始化的错误合并**。并行迭代器要给「每个线程初始化一次」的场合用——初始化的失败必须只报一次，而不能被每个线程各报一次。

第三层麻烦在**键值编码的边界**。键空间的每一项要被序列化成字节约，而读写两侧必须对同一格式达成一致——**一处在解码时少判一个长度，就会在最意外的输入上 panic。**
## 一句话职责

`RefCellExt::try_borrow_mut_or_yield` 在一个循环里调 `try_borrow_mut`：成功就返回 `RefMut`，失败就打一条警告并尝试 `rayon::yield_local()`；若让出被执行就重试，否则返回原错误。`borrow_mut_or_yield` 是它的 `unwrap` 版本，且带 `#[track_caller]`。

## 机制是什么

### 三个出口，不是两个

循环里有一处 `break Ok(borrow)`（借到了）、一处 `return Err(error)`（让不出去）、以及 `continue`（让出去了、重试）。**第三处是循环能推进的唯一来源。**

若把 `yield_local()` 的返回值处理写成「无论如何都重试」，会得到一个**可能永远空转的循环**：当执行器不在本地任务上下文里，`yield_local` 返回 `None` 或别的变体，从此再没有「让别人跑」这件事发生，而借用者仍持有引用——循环就会无限打警告。

因此 `match rayon::yield_local() { Some(rayon::Yield::Executed) => continue, _ => return Err(error) }` 这条**只认一个变体**的匹配是整段代码的安全关键。它把「礼让成功」与「其他一切」分开，**不猜测**。

<figure class="wiki-viz" data-viz="meili-f45-borrow-yield-loop" data-kind="flow-chart" data-title="循环直到借到或无法礼让"></figure>

### 警告打在循环里

`tracing::warn!` 位于失败分支内、`yield_local()` 之前。这意味着**每一次重试都会打一条**——若某个借用持续冲突，日志条数与重试次数同阶。

这条选择的理由大概是「冲突本身是反常事件，值得每次记录」。但代价是**日志可能被刷爆**：一个高频冲突的路径会产出成千上万条相同消息。**若改成「只打第一条」，会丢掉「冲突持续了多久」这条信息。** 这里选了后者的极端：每次都打。

### `borrow_mut_or_yield` 用 `#[track_caller]`

```
#[track_caller]
fn borrow_mut_or_yield(&self) -> RefMut<'_, T> {
    self.try_borrow_mut_or_yield().unwrap()
}
```

**`#[track_caller]` 让 panic 的定位指向调用方而不是这个 trait 方法内部。** 这对 `unwrap` 版本是必要的：它是给「确信不会冲突」的场合用的，**一旦真的冲突，错误信息应当指向那个自信的调用点**。

若没有这个属性，所有 panic 都会报告「这一行 `unwrap`」，而那一行在几十个调用点里是完全相同的位置——**等于丢失了全部定位信息**。


这两段代码的共同思路是**「把一次冲突/一次失败收敛成一个确定结果」**：借用冲突最后要么借到、要么返回原始错误；初始化失败最后折成一次裸错误。**两者都不把中间状态暴露给调用方。**
## 数据结构长什么样

### 一个 trait 加一个实现，覆盖 `RefCell<T>`

`RefCellExt<T: ?Sized>` 用 `?Sized` 约束，于是它也能作用在 `RefCell<dyn Trait>` 上。**这一条让 trait 的适用面比「只有定长类型」宽得多**，代价是实现里不能要求 `T: Sized`。

两个方法的返回类型分别是 `Result<RefMut<'_, T>, BorrowMutError>` 与 `RefMut<'_, T>`——**两者共享同一个生命周期 `'_`，来自 `&self`**。这条是 `RefCell` 借用规则的直接反映：借出来的引用不能活得比容器久。

### `ParallelIteratorExt` 把两个错误层折成一个

```
fn try_arc_for_each_try_init<F, INIT, T, E>(self, init: INIT, op: F) -> Result<(), E>
where
    E: Send + Sync,
    F: Fn(&mut T, Self::Item) -> Result<(), Arc<E>> + Sync + Send + Clone,
    INIT: Fn() -> Result<T, E> + Sync + Send + Clone,
```

这里有一个**刻意的类型不对称**：`INIT` 返回 `Result<T, E>`（裸错误），而 `F` 返回 `Result<(), Arc<E>>`（共享错误）。

**原因是错误的传播方向**：`init` 每个线程只调一次，它的错误可以直接返回给调用方；而 `op` 在每次迭代里调用，多个线程可能各自失败，**错误需要在 `rayon` 的归约里被共享传递**，因此必须是 `Arc`（可克隆）。

外层再把它折回来：

```
match result {
    Ok(()) => Ok(()),
    Err(err) => Err(Arc::into_inner(err).expect("the error must be only owned by us")),
}
```

`Arc::into_inner` 试图把 `Arc` 拆回裸值——**只在引用计数为 1 时成功**。那条 `expect("the error must be only owned by us")` 声明了前提：**循环结束后不应还有别的克隆在别处**。

这条前提**不总是成立**：若某个线程把错误 `clone` 到一个长生命周期的结构里，`into_inner` 会返回 `None` 并 panic。**这是一条依赖「错误不会被外部保存」的隐性契约**，代码用一条消息把它写出来，而不是用类型保证。

<figure class="wiki-viz" data-viz="meili-f45-arc-error-fold" data-kind="matrix-grid" data-title="两种错误的两种寿命"></figure>

### `BEU32StrCodec`：固定四字节前缀加变长尾巴

```
fn bytes_decode(bytes: &'a [u8]) -> Result<Self::DItem, BoxedError> {
    let (n_bytes, str_bytes) = bytes.split_at(4);
    let n = n_bytes.try_into().map(u32::from_be_bytes)?;
    let s = str::from_utf8(str_bytes)?;
    Ok((n, s))
}
```

编码是**大端四字节整数 + 字符串字节**，解码是 `split_at(4)` 之后再各自解析。

**`split_at(4)` 在 `bytes.len() < 4` 时会 panic**——不是返回错误。`try_into()` 那句在这里永远不会失败（slice 长度已被 `split_at` 保证为 4），于是**真正的失败只可能来自 `from_utf8`**。

这条结构说明：**解码函数对「输入至少四字节」有硬前提，而它没有被表达成错误**。若键空间里出现短于四字节的损坏数据，程序会 panic 而不是报错。

`bytes_encode` 用 `Vec::with_capacity(s.len() + 4)` 预分配，然后 `extend_from_slice` 两次，最后返回 `Cow::Owned`。**`Cow` 的 `Owned` 分支是必然的**——因为需要拼接，无法借用原数据。


### 两个扩展 trait 的约束都带 `Clone`

`F` 与 `INIT` 都要求 `Clone`——**这不是为了公平，而是 `rayon` 的 `try_for_each_init` 需要把闭包复制给每个线程**。`Sync + Send` 保证可跨线程共享，`Clone` 保证能各拿一份。

这条约束说明「每线程初始化一次」的实现方式：**闭包被克隆，每个克隆在各自线程上被调一次**。于是 `init` 里的状态不能是全局唯一的，必须能被复制——若某个初始化真的只能发生一次（比如打开一个独占的文件锁），这个辅助函数就不适用。

两个 trait 都用了「一个 blanket impl 覆盖全部实例」的写法：`impl<T: ?Sized> RefCellExt<T> for RefCell<T>` 与 `impl<T: ParallelIterator> ParallelIteratorExt for T`。**于是调用方只要 `use` 一下就能用方法语法，不需要把类型换成本仓的类型。**
## 怎么实现的

### 礼让的语义是「让同线程的其他任务跑」

`rayon::yield_local()` 返回 `Option<Yield>`。它的语义不是「让出 CPU」（那由操作系统决定），而是**主动通知本地执行器「我现在跑不下去了，去跑队列里的其他任务」**。若执行器发现队列为空或当前不在任务上下文里，就返回「没能执行」。

**因此这个循环的设计前提是「冲突的持有者就在同一个本地队列里」**——若持有者在另一个线程，礼让就永远不起作用，循环会落到 `return Err`。这条前提与 `RefCell` 本身的性质一致：**`RefCell` 不可跨线程共享**，所以冲突方必然同线程。

### 两个辅助 trait 的共同形态

`RefCellExt` 与 `ParallelIteratorExt` 都是**给标准库或第三方类型加一个方法的扩展 trait**，且都用了「一个 blanket impl 覆盖全部」的写法（`impl<T: ?Sized> RefCellExt<T> for RefCell<T>` 与 `impl<T: ParallelIterator> ParallelIteratorExt for T`）。

**这种形态的价值是「不改类型定义就加方法」**：`RefCell` 属于标准库，`rayon::ParallelIterator` 属于第三方，两者都改不了；扩展 trait 让本仓能为它们加上需要的行为，而调用方只需 `use` 一下 trait 就能用方法语法。

## 一次操作里数据怎么变

设线程 A 上的任务 T1 正在持有某 `RefCell` 的可变借用；任务 T2 也要借用。T2 调 `try_borrow_mut`，得到 `Err(BorrowMutError)`。打一条警告，调 `yield_local()`：执行器把 T2 挂起、调度队列里的 T1 继续跑。

T1 完成、释放借用。T2 恢复，再次 `try_borrow_mut`：这次成功，`break Ok(borrow)`。**整个过程没有阻塞、没有死锁、没有额外分配**，代价是一次重试与一条警告。

现在设同一个 T2 在**非任务上下文**里调用（比如从测试代码直接调）：`try_borrow_mut` 失败，`yield_local()` 返回「没能执行」，于是 `return Err(error)`。**调用方拿到的是原始的 `BorrowMutError`**，而不是一个「重试失败」的包装错误——这条让上游能区分「借用冲突」与「礼让失败」。

再看 `try_arc_for_each_try_init` 的一次失败：某线程的 `init` 返回 `Err(e)`，被包成 `Arc::new(e)`；这个 `Arc` 在归约里被其他线程 `clone` 传播；最终 `try_for_each_init` 返回 `Err(Arc<E>)`；外层 `Arc::into_inner` 拿到唯一的 `Arc`（因为归约结束后其他克隆都已丢弃），拆出 `E` 返回。**一次初始化失败被折成了调用方看到的一次错误。**

若某个 `op` 调用把错误 `clone` 保存在一个全局变量里，`into_inner` 就会返回 `None`，那条 `expect` 触发 panic。**这是「错误必须不逃逸」这条契约被违反时的唯一表现。**


第六个场景是「礼让与不礼让的差异被抹平」：若把 `_ => return Err(error)` 改成 `_ => continue`，在非任务上下文里的调用会进入**无限循环**——每次 `try_borrow_mut` 都失败、每次 `yield_local` 都返回「没能执行」、每次都 `continue`。**这条错误的写法不会立即暴露，只在特定上下文里挂死。**

这条反例说明为什么那行 `match` 值得被当作安全关键：**它把「无法推进」这类情形挡在了循环之外。**

第七个场景是「`init` 成功但 `op` 失败」：`init` 已经为每个线程建好了状态，某个线程的 `op` 返回错误，被包成 `Arc` 并传播。**其余线程的 `init` 结果会被丢弃**——它们的状态没有显式清理，靠 `Drop` 收尾。

这条「靠 `Drop` 收尾」的做法是 Rust 的常规手段，但它意味着**清理逻辑必须写在 `Drop` 里**，而不是 `init` 失败时的显式代码。若某个状态的清理需要在返回值里报告结果，这条路就走不通。
## 关键取舍

- **借用失败时礼让而非等待。** 避免同线程死锁；代价是需要执行器支持礼让，否则只能失败。
- **只认「已执行」一个变体。** 循环必然终止；代价是别的变体都被当成失败。
- **每次重试都打一条警告。** 冲突烈度可见；代价是高冲突时日志刷屏。
- **`borrow_mut_or_yield` 带 `#[track_caller]`。** panic 定位到调用点；代价是这个属性有轻微编译期成本。
- **`init` 用裸错误、`op` 用 `Arc` 错误。** 各自匹配传播方式；代价是类型不对称需要解释。
- **`Arc::into_inner` 加 `expect`。** 一次失败折成一个错误；代价是「错误逃逸」会 panic 而不是降级。
- **`BEU32StrCodec` 用 `split_at(4)` 而不是判长度。** 解码简单；代价是短输入会 panic。

## 边界与常见误解

- **礼让不是「让出 CPU」。** 它是通知本地执行器去跑别的任务。
- **`yield_local` 不在任务上下文里时不起作用。** 此时循环会落到返回原错误。
- **`RefCell` 的冲突方必然同线程。** 跨线程的持有者不受这把礼让影响。
- **`Arc::into_inner` 的 `expect` 依赖「错误未逃逸」。** 有外部克隆就会 panic。
- **`split_at(4)` 在输入不足四字节时 panic。** 不返回错误。
- **`try_into()` 在 `BEU32StrCodec` 里永不失败。** 长度已由 `split_at` 保证。

- **把「让不出去」也写成重试会无限循环。** 这类错误只在特定上下文暴露。
- **警告打在重试分支里，条数与重试次数同阶。** 高冲突路径会刷日志。
- **`F` 与 `INIT` 都必须 `Clone + Send + Sync`。** 闭包会被复制给每个线程。
- **`init` 的结果在 `op` 失败后靠 `Drop` 清理。** 没有显式收尾，无法回报清理结果。
- **两个扩展 trait 都靠 blanket impl 覆盖。** 调用方只需 `use`，不必更换类型。
- **`RefCellExt` 的 `?Sized` 让它能作用在 dyn trait 上。** 代价是实现内不能要求 `T: Sized`。
- **`to_tar_gz` 用 `append_dir_all("\.")`。** 归档内的路径全部相对化。
- **`from_tar_gz` 用 `safe_unpack` 而不是 `unpack`。** 它拒绝绝对路径与越出目标根目录的条目。
- **`borrow_mut_or_yield` 的 panic 定位在调用方。** 靠的是 `#[track_caller]`，不是运行时栈。
- **两段代码都不把中间状态暴露出来。** 调用方只看到「借到了」或「一个错误」。
## 源码落点

- [循环的三个出口](/D:/opensource-repos/search/meilisearch/crates/milli/src/update/new/ref_cell_ext.rs#L14-L30)：`try_borrow_mut` 成功、`yield_local` 返回 `Executed` 时 `continue`、其余 `return Err`。
- [每次重试那条警告](/D:/opensource-repos/search/meilisearch/crates/milli/src/update/new/ref_cell_ext.rs#L19-L21)：`tracing::warn!("dynamic borrow failed, yielding to local tasks")` 的位置。
- [`track_caller` 的 unwrap 版本](/D:/opensource-repos/search/meilisearch/crates/milli/src/update/new/ref_cell_ext.rs#L8-L11)：`#[track_caller]` 与 `borrow_mut_or_yield`。
- [两种错误的两种寿命](/D:/opensource-repos/search/meilisearch/crates/milli/src/update/new/parallel_iterator_ext.rs#L8-L16)：`INIT: Fn() -> Result<T, E>` 与 `F: Fn(...) -> Result<(), Arc<E>>` 的不对称。
- [把 Arc 拆回裸值](/D:/opensource-repos/search/meilisearch/crates/milli/src/update/new/parallel_iterator_ext.rs#L18-L31)：`Arc::into_inner` 与那句「the error must be only owned by us」。
- [四字节前缀的解码](/D:/opensource-repos/search/meilisearch/crates/milli/src/heed_codec/beu32_str_codec.rs#L10-L18)：`split_at(4)`、`try_into().map(u32::from_be_bytes)`、`from_utf8`。
- [预分配的编码](/D:/opensource-repos/search/meilisearch/crates/milli/src/heed_codec/beu32_str_codec.rs#L22-L27)：`Vec::with_capacity(s.len() + 4)` 与两次 `extend_from_slice`、`Cow::Owned`。
- [归档的两个方向](/D:/opensource-repos/search/meilisearch/crates/meilisearch-types/src/compression.rs#L12-L33)：`to_tar_gz` 的 `append_dir_all(".")` 与三次收尾、`from_tar_gz` 的 `safe_unpack`。

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/update/new/ref_cell_ext.rs`、`parallel_iterator_ext.rs`、`crates/milli/src/heed_codec/beu32_str_codec.rs`、`crates/meilisearch-types/src/compression.rs`，本页所有符号的出处。
- [Rayon 的 `yield_local`](https://docs.rs/rayon/latest/rayon/fn.yield_local.html)：本页只用它确认「返回 `Option<Yield>`、只在本地任务上下文里有效」这条语义。

## 与主核 / AI 的关系

这是「在单线程并发里用礼让替代等待」的一个具体做法：借用冲突时让出给同线程的其他任务、只认一个礼让成功的变体、失败就老老实实返回错误。需要记住的三条边界是——礼让只对同线程的持有者有效、`Arc::into_inner` 的 `expect` 依赖错误未逃逸、以及 `split_at(4)` 对短输入会 panic。把第一条当成「重试总会成功」，会在持有者位于另一个线程的场合得到一个空转循环。
