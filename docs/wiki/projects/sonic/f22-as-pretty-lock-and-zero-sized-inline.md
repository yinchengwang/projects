---
project: sonic
feature: as-pretty-lock-and-zero-sized-inline
title: "把一把锁的调试打印做成「试读一次、三种可读状态」：不阻塞调试输出，还把「无状态」的数据打成一行"
page_type: feature
schema_version: 2
refs:
  - path: core/src/util/fmt.rs
    symbols: [PrettyLock, Locked, Unlocked, Poisoned, AsPrettyRwLock, AsPrettyMutex, Debug, fmt, try_read, try_lock, TryLockError, WouldBlock, Poisoned, into_inner, size_of]
---

# 把一把锁的调试打印做成「试读一次、三种可读状态」：不阻塞调试输出，还把「无状态」的数据打成一行

## 先讲个场景

一个结构里塞着 `RwLock<T>` 或 `Mutex<T>`，而它要能 `Debug` 打印。最直接的做法是 `#[derive(Debug)]`——**但那会打印出锁的原始字段，而且 `RwLock` 的 `Debug` 是「忽略锁、直接印里面的数据」**，看不出「此刻有没有被持有」。

更麻烦的是**打印期间不该阻塞**：若调试打印路径去 `lock()` 而别的线程正持有它，调试输出就会一直等——**而调试输出通常是「要查明谁卡住了」的手段**。

这段代码（`core/src/util/fmt.rs`）的做法是：**用 `try_read()` / `try_lock()` 试一次，把三种可能（拿到/被占/有毒）分别变成一个枚举值再打印**。


第二层麻烦在**「无状态的数据不值得多行打印」**。一个带 `Debug` 的结构体可能塞着十几个锁字段，每个字段若是零大小标记（如 `()` 或空结构体），多行打印会让调试输出膨胀到几十行、看不出重点。

第三层是**「打印要不要带数据」**。拿到锁时带数据、被占时不带——这条差别让输出有「此刻可读」与「此刻不可读」两种形态。
## 一句话职责

`PrettyLock<T>` 是一个三值枚举：`Locked`、`Unlocked { data, poisoned }`、`Poisoned { data }`。`AsPrettyRwLock<'this, T>(&'this RwLock<T>)` 与 `AsPrettyMutex` 两个透明包装各自实现 `Debug`：试锁一次、按结果构造枚举值、再按数据大小决定分开印还是合一行印。

## 机制是什么

### 三值枚举把「锁的状态」变成「值的样子」

```
enum PrettyLock<T: fmt::Debug> {
    Locked,
    Unlocked { data: T, poisoned: bool },
    Poisoned { data: T },
}
```

**三个变体对应 `try_read` 的三种返回**：

| `try_read()` 结果 | 构造的变体 |
|---|---|
| `Ok(guard)` | `Unlocked { data: guard, poisoned: false }` |
| `Err(TryLockError::Poisoned(err))` | `Poisoned { data: err.into_inner() }` |
| `Err(TryLockError::WouldBlock)` | `Locked` |

**注意「有毒」那条走的是 `err.into_inner()`**：`TryLockError::Poisoned` 里带着那个中毒的锁，`into_inner()` 把守卫取出来——**于是数据还能被读、被打印**。这条选择让「曾经 panic 的那个线程留下了不一致的数据」这件事在调试输出里**可见**（它标成了 `Poisoned`）而不是不可见。

<figure class="wiki-viz" data-viz="sonic-f22-lock-debug-state" data-kind="flow-chart" data-title="一把锁的三种可读状态"></figure>

<figure class="wiki-viz" data-viz="sonic-f22-size-threshold" data-kind="matrix-grid" data-title="按数据大小分开的形状"></figure>

### 为什么要「试一次」而不是「等它」

`try_read` 与 `read` 的区别在于：前者拿不到就立刻返回 `WouldBlock`。于是打印函数的耗时有一个上界——**它不会因为别的线程一直不放手而卡住**。

而 `RwLock` 自带 `Debug` 的实现（在标准库里）恰恰是直接读内部数据、可能阻塞的。**所以这条包装的价值在于「不阻塞的调试打印」**。

代价是**打印结果可能不带内容**（`Locked` 那一支没有 `data`）——以一个状态名字替代一堆字段。

### 零大小数据打一行

```
#[allow(unused_qualifications)]
if std::mem::size_of::<T>() > 1 {
    fmt::Debug::fmt(&val, f)
} else {
    // Print inline if data holds no meaningful state.
    write!(f, "{val:?}")
}
```

**按 `size_of::<T>()` 分流**：**大小大于 1 字节**就按正常的「多行结构化」输出（走标准 `Debug`）；**否则写一行**（`write!(f, "{val:?}")`）。

那句注释给了理由：「Print inline if data holds no meaningful state.」——**零大小类型（unit struct）或不含数据的标记类型，多行打印只是在浪费屏幕。**

而 `size_of::<T>() > 1` 这个阈值**把「一个字节能表示的状态」（如 `bool`）也算进「无意义数据」**——它们会被打在一行里。这条阈值的选择是作者的判断：小于等于一字节的东西「不太可能值得多行」。

那条 `#[allow(unused_qualifications)]` 与 `std::mem::size_of` 一起出现，说明这个文件里用了**全限定路径**来避免与本地名字冲突。


把这两层放在一起看，这个文件只做一件事：**让调试输出反映锁的「此刻状态」且不阻塞**——试一次锁、把结果变成可读的枚举、按大小选打印形式。

`use std::fmt;` 这一行让文件里能直接写 `fmt::Debug` 与 `fmt::Result`——**而这个文件的名字本身就叫 fmt**，于是这两件事在名字上撞了。好在 Rust 里模块名与导入名不冲突（一个是文件名、一个是导入），但读代码时需要分清 `fmt::Debug` 指的是标准库那个。

那两个包装类型只在本 crate 内可见——于是只有本 crate 能用它们。**而 `T: fmt::Debug` 这个约束让包装只能在数据本身可打印时使用。**
## 数据结构长什么样

### 两个包装都是 `#[repr(transparent)]` 的元组结构

```
pub(crate) struct AsPrettyRwLock<'this, T>(pub &'this std::sync::RwLock<T>);
pub(crate) struct AsPrettyMutex<'this, T>(pub &'this std::sync::Mutex<T>);
```

**`#[repr(transparent)]` 说明它们的布局与那个引用完全相同**——于是「包一层只为换 `Debug` 实现」这件事零运行时成本。

**两个类型结构完全同构，只差底层是 `RwLock` 还是 `Mutex`**。之所以要两个而不是一个泛型包装：`RwLock` 的试锁方法叫 `try_read`、`Mutex` 的叫 `try_lock`——**方法名不同、且它们不是同一个 trait**。于是只能各写一份。

### `'this` 生命周期参数名

两个包装的生命周期参数叫 `'this` 而不是 `'a`——**这个命名与它们各自包住一个引用的语义一致**（「装着一个 this 的引用」）。这是命名上的小事，但读代码时一眼能看出「它只是借用了原来那个锁」。


### 三值枚举里的 `data: T` 出现了两次

`Unlocked { data: T, poisoned: bool }` 与 `Poisoned { data: T }` 是**两个不同的变体、各持一份 `T`**。于是同一个 `T` 在类型里出现了两次——**这是 `enum` 各变体独立带数据的自然结果**。

这条重复带来一个隐含结论：**`PrettyLock<T>` 的大小取决于最大的那个变体**。若 `T` 很大（比如一个 64 字节的结构体），`Locked` 那个不带数据的变体也要占同样大小。**这是枚举的内存代价**，而这条 `Debug` 路径本来也不该大到在意这点。

另一个细节：`Unlocked` 里的 `poisoned` 字段在构造时**恒为 `false`**——因为「拿到了守卫」就意味着这一支是 `Ok(guard)`。**它为什么还带这个布尔？** 逻辑上「未锁但中毒」这个状态是存在的（中毒的锁若被 `into_inner` 解开就变成可用）。**这条冗余字段让枚举的三种情形与会话的语义对齐，代价是 `Unlocked` 里那个恒假的布尔。**

两个包装的字段都是 `pub`——**它们是 `pub(crate)` 的类型、字段公开**，于是 crate 内任意处都能直接取 `.0` 拿到那个引用。这条公开字段省掉了一个访问器。

两处 `Debug` 实现都带生命周期参数——**这是 Rust 里常见的写法：实现一个带借用的类型的 trait 时，生命周期与类型一起写**。

`#[allow(dead_code)]` 出现在 `PrettyLock` 上——**这条豁免说明它可能是「被生成但不被直接读」的**（例如只在 `Debug` 实现里被构造）。

两个包装都把引用标成 `pub`——**于是 crate 内可以写 `AsPrettyMutex(&lock).0` 取回原引用**。这条「公开字段」对这样的薄包装是常见写法。

两个包装自己不带任何数据——**它们只有一个引用字段**。
## 怎么实现的

### `Debug::fmt` 的三段

两处 `Debug` 实现都是同一形状：

1. **试锁一次**，按结果构造 `PrettyLock` 值；
2. **按 `size_of::<T>()` 选打印形式**；
3. `fmt::Debug::fmt(&val, f)` 或 `write!(f, "{val:?}")`。

**第一段是「用一次 `try_read` 替代 `read`」**——这是整个文件的动机。第二段是「小值打一行」的优化。

那条 `Err(TryLockError::Poisoned(err)) => PrettyLock::Poisoned { data: err.into_inner() }` 值得再强调一次：**它没有把中毒当成错误吞掉，而是把它当成一种有名字的状态**——于是打印里能看到 `Poisoned { ... }`。

### 两个实现之间唯一的差别

`AsPrettyRwLock` 用 `self.0.try_read()`、`AsPrettyMutex` 用 `self.0.try_lock()`。**除此之外两段代码逐字相同**——三段结构完全一致。

**这条重复是有意的**（两个类型各自完整），但若有人把某个类型的行为改了一处、改了另一处没改，就会出现「`RwLock` 的包装打印格式与 `Mutex` 的不同」这种不一致。**它们之间没有共享的辅助函数。**


这段代码没有 `unsafe`、没有循环、没有错误返回——**它的全部是「一次试锁 + 一次分支 + 一次打印」**。与前面几页的复杂机制相比，它展示的是「小工具函数」的形态：**做一件事、做得正确、不做多。**

`AsPrettyRwLock` 的 `Debug` 实现里那三个匹配分支是**穷尽的**——`TryLockError` 只有 `Poisoned` 与 `WouldBlock` 两个变体（`Ok` 是另一支），于是匹配不需要通配符兜底。**这条「无通配符」让编译器在枚举新增变体时报错提醒。**
## 一次操作里数据怎么变

设某结构体的 `Debug` 里，一个字段是 `AsPrettyMutex(&self.flushed_atomic)`，其中 `T` 是一个 `bool`（一字节）。

打印时：`try_lock()` 拿到守卫 → `size_of::<T>()` 是 1、不大于 1 → 走「一行」分支，输出类似 `Unlocked { data: false, poisoned: false }` 的一行。

若那处锁正被别的线程持有：`try_lock()` 返回 `WouldBlock` → 构造 `Locked` → `size_of` 不适用（`Locked` 这个变体没有 `T`？——**注意：`PrettyLock<T>` 的 `size_of` 是对 `T` 求的、不是对 `PrettyLock`**）→ 照样走「一行」分支，打印 `Locked`。**这次打印不阻塞、结果里没有数据。**

再设一个 `T` 是一个含多个字段的结构体（`size_of` 大于 1）：走正常多行输出，**`Unlocked { data: ..., poisoned: false }` 会被展开成带缩进的多行**。

最后是中毒情形：某线程在持锁时 panic，锁被标记为中毒。之后打印时 `try_lock()` 返回 `Poisoned(err)` → `err.into_inner()` 拿到数据 → 构造 `Poisoned { data: ... }` → 打印出「这让调试输出能看出锁曾经中毒」。**这个状态也没有被特判成错误或跳过。**


第六个场景是「`T` 是有多字段的结构体且锁被持有」：走 `Locked` 变体、`size_of::<T>() > 1`（因为 `T` 大）走多行分支，但 `Locked` 这个变体本身不携带 `T` 的值——**于是多行分支只会打印 `Locked` 这一个词**（在标准 `Debug` 下它展开成一行或两行）。

这条「`size_of` 是针对 `T`、而打印的内容取决于变体」说明分流阈值与变体内容是正交的两件事。

第七个场景是「`T` 是 `()`（零大小）」：`size_of::<T>()` 为 0、不大于 1，于是走一行分支。**这是这个阈值最有代表性的一支**——它把「一个什么都不装的锁」打成一个词。

第八个场景是「打印一个正被持有的锁时另一线程刚好释放」：`try_read()` 可能在「拿不到」与「拿到」之间二选一——**它的结果取决于那一刻的状态，所以打印不是确定性的**。

第九个场景是「`T` 是一个字节的 `bool`」：阈值判断 `size_of::<T>() > 1` 为假，于是同样走一行分支。**`bool` 与 `()` 在这个判断里被同等对待**——而它们的语义（一个有状态、一个完全没有）其实不同。

第十个场景是「同一结构体在两个线程里同时打印」：两者各自 `try_read`，都可能成功、也都可能得到 `Locked`。**结果不影响彼此**，因为试锁本身不改任何状态。
## 关键取舍

- **用 `try_read` / `try_lock` 而不是 `read` / `lock`。** 调试打印不阻塞；代价是结果里可能没有数据。
- **把中毒当成一种能被打印的状态。** 调试时看得见；代价是这个枚举多了一个变体。
- **按 `size_of::<T>()` 分流打印形式。** 小值不打多行；代价是「<= 1 字节」的阈值是主观判断。
- **两个包装各写一份 `Debug`。** 各自完整；代价是两份代码几乎逐字相同、没有共享。
- **`#[repr(transparent)]` 包装引用。** 零成本；代价是只借用、生命周期绑在 `&self` 上。
- **生命周期名用 `'this`。** 读起来指向明确；代价是没有额外信息。
- **`#[allow(unused_qualifications)]` 保留全限定路径。** 写法明确；代价是要加一条 lint 豁免。


七条取舍的共同背景是**这条路径只在 `Debug` 打印时被走**。于是它的约束与热路径不同：可以接受「可能拿不到数据」，但不能接受「阻塞」。
## 边界与常见误解

- **`try_read` / `try_lock` 不等待。** 拿不到时打印的状态是 `Locked`，没有数据。
- **`Locked` 这个变体是 `WouldBlock` 才产生的。** 不是所有「读不到」都归它。
- **中毒状态会被打印出来。** 用 `into_inner()` 拿到数据并标 `Poisoned`。
- **`size_of::<T>() <= 1` 时打成一行。** 阈值针对的是 `T`，不是 `PrettyLock<T>`。
- **两个包装的 `Debug` 实现几乎逐字相同。** 没有共享辅助函数。
- **包装是 `repr(transparent)` 的引用。** 它只是借了一个锁。
- **`#[allow(dead_code)]` 说明 `PrettyLock` 本身可能不被直接引用。** 它只在两个 `Debug` 实现里构造。

- **`size_of::<T>()` 是对 `T` 求的、不是对枚举求的。** 它只是分流阈值。
- **`Locked` 变体不携带数据。** 无论 `T` 多大，这一支只有一个状态名。
- **`Unlocked` 的 `poisoned` 字段构造时恒为 `false`。** 是冗余但让三种情形对齐的字段。
- **`try_read` 的结果取决于打印那一刻的状态。** 同一结构体连续两次打印可能不同。
- **`()` 之类的零大小 `T` 走一行分支。** 阈值以 1 字节为界。
- **`bool` 与 `()` 都被当作「小值」。** 阈值判断只看大小。
- **两个线程同时打印互不影响。** 试锁不改状态。
- **`try_read` 不是 `read`。** 它返回三值而不是一个守卫。
- **两个包装的引用字段是 `pub`。** crate 内可直接取回原引用。
- **`PrettyLock` 带 `allow(dead_code)`。** 它只在两个 `Debug` 实现里被构造。
## 源码落点

- [三值枚举与两种状态](/D:/opensource-repos/search/sonic/core/src/util/fmt.rs#L14-L20)：`PrettyLock<T>` 的 `Locked`、`Unlocked { data, poisoned }`、`Poisoned { data }` 与 `#[allow(dead_code)]`。
- [`RwLock` 包装的三段](/D:/opensource-repos/search/sonic/core/src/util/fmt.rs#L20-L29)：`#[repr(transparent)]`、`try_read()` 的 `Ok`/`Poisoned`/`WouldBlock` 三分支、`err.into_inner()`。
- [按大小分流](/D:/opensource-repos/search/sonic/core/src/util/fmt.rs#L31-L40)：`std::mem::size_of::<T>() > 1` 的分支、`fmt::Debug::fmt(&val, f)` 与 `write!(f, "{val:?}")`、那句「Print inline if data holds no meaningful state.」。
- [`Mutex` 包装的同形实现](/D:/opensource-repos/search/sonic/core/src/util/fmt.rs#L42-L61)：`AsPrettyMutex(&'this Mutex<T>)` 与 `try_lock()` 的对应三段。

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`core/src/util/fmt.rs`，本页所有符号的出处。
- [Rust 标准库 `TryLockError`](https://doc.rust-lang.org/std/sync/enum.TryLockError.html)：本页只用它确认「`try_lock` 返回 `Ok`/`Poisoned`/`WouldBlock` 三种」这条事实。

## 与主核 / AI 的关系

这是「让态调试输出不阻塞」的做法：试锁一次、把三种结果都变成可读状态、按数据大小选打印形式。需要记住的三条边界是——`Locked` 状态不带数据、中毒会被显式打印、以及「<= 1 字节」这个阈值只针对 `T`。把第一条当成「打印总能拿到数据」，会在调试一个正被持有的锁时得到一个空内容。
