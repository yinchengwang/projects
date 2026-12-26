---
project: diskann
feature: async-tools-around-iter
title: "一个环形窗口迭代器 Around：以索引 i 为中心、跳过 i 本身、长度最多是 n−1；构造时把 i 与 len 都悄悄夹回界内、半窗向上取整让奇数长度偏向左；next 里抽一格、撞到 i 就再抽一格；size_hint 精确所以实现了 ExactSizeIterator"
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/utils/async_tools.rs
    symbols: [around, Around, new, inc, next, size_hint, ExactSizeIterator, div_ceil, get_unchecked, debug_assert, Item, max, min]
---

# 一个环形窗口迭代器 Around：以索引 i 为中心、跳过 i 本身、长度最多是 n−1；构造时把 i 与 len 都悄悄夹回界内、半窗向上取整让奇数长度偏向左；next 里抽一格、撞到 i 就再抽一格；size_hint 精确所以实现了 ExactSizeIterator

## 先讲个场景

用了 DiskANN 图里要做一件事：**处理一个顶点时，顺手牵连它「周围」的几个邻居——但不要它自己。** **位置落在开头或结尾时「周围」会越界。** **于是有一个迭代器：把切片当成一个环、从中心往两边取一窗、跳过中心。**


第二层麻烦是**「窗口长度与位置都可能给错」**：函数选择不 panic。**

用了 DiskANN 图里要做一件事：**处理一个顶点时，顺手牵连它「周围」的几个邻居——但不要它自己。** **位置落在开头或结尾时「周围」会越界。**

第二层麻烦是**「窗口长度与位置都可能给错」**：函数选择不 panic。**

以下先按源码把它构造时会做的事说一遍，再看 `next` 每次产出什么。

**位置落在开头或结尾时「周围」会越界**——**于是**才有「绕回」这一手。

这两个问题的难点在于「边界」：位置越界、长度过大、空切片。

**一句话：图搜索里要「看看周围」，但不能看自己，也不能越界。**
## 一句话职责

`around(slice, i, len)` 返回一个 `Around<'_, T>`：**长度 L = min(len, slice.len() − 1)**、以 `i` 为中心**但不产出 `i`**、越界自动绕回。 `Around` 实现了 `Iterator`（每次给 `&T`）与 `ExactSizeIterator`。 构造时：**空片特判**、**i 夹到 n−1**、**len 夹到 n−1**、**半窗 `half = len.div_ceil(2)`**、**起点 `i ≥ half` 时 `i − half`、否则从尾部绕**。

## 机制是什么

### 构造：三处夹取

```
fn new(slice: &'a [T], i: usize, len: usize) -> Self {
    let max = slice.len();
    if max == 0 { return Self { slice, skip: 0, position: 0, remaining: 0 }; }
    let len = len.min(max - 1);
    let half = len.div_ceil(2);
    let i = i.min(max - 1);
    let position = if i >= half { i - half } else { max - (half - i) };
    Self { slice, skip: i, position, remaining: len }
}
```

**空片**：**`max == 0` 直接返回一个 `remaining = 0` 的对象**——**于是** `next` 立刻给 `None`。

**非空**：**`len = len.min(max - 1)`**——**于是 L 永远不超过 `n−1`**（因为要跳过中心那一格，最多取 n−1 个）。 **注释也点明：`max >= 1`、所以这个减不会下溢。**

**`half = len.div_ceil(2)`**——**向上取整**——**注释说正是它让奇数长度「偏向左」**：**例如 L = 3 时 `half = 2`**——**起点是 `i−2`**——**于是**窗口是 `i−2, i−1, (跳过 i), i+1` 这前两个？本页只按「起点减 2、长度 3、跳过中心」说它的倾向，不展开逐元素推演。

**`i = i.min(max − 1)`**——**把中心夹到最后一个下标**——**于是 `i ≥ n` 不报错、按 n−1 处理**（注释说「silently truncated」）。

**起点**：**若 `i >= half` → `i − half`**（正常减）；**否则 → `max − (half − i)`**（从尾部绕）。 **于是**「窗口起点」总是落在 `[0, n)` 里。

### `next`：抽一格、跳过中心

```
fn next(&mut self) -> Option<Self::Item> {
    if self.remaining == 0 { None } else {
        self.remaining -= 1;
        let mut i = self.inc();
        if i == self.skip { i = self.inc(); }
        debug_assert!(i < self.slice.len());
        Some(unsafe { self.slice.get_unchecked(i) })
    }
}
```

**`remaining` 为零就返回 `None`。** **否则先减一**、然后 `inc()` 抽一格：**`inc` 返回「当前位置」并把 `position` 加一（到尾部就绕回 0）**。 **若抽到的正是 `skip`（那个中心 i）→ 再 `inc()` 一次，跳过它。** **然后用 `get_unchecked(i)` 返回 `&T`。**

**「`debug_assert!(i < len)`」**——**调试构建里的断言**。 **「`unsafe { get_unchecked(i) }`」**——**不检查的切片访问**——**注释说 `inc` 保证 i 严格小于长度。** **于是**这里的安全依赖「那个不变量」。

### 那个 `inc`

```
fn inc(&mut self) -> usize {
    let current = self.position;
    let next = current + 1;
    if next == self.slice.len() { self.position = 0 } else { self.position = next }
    current
}
```

**先记下「当前」、前进一格（到末尾绕回 0）、返回记下的那个**——**于是**它给的是「旧位置」、然后把游标往前。 **于是**每次调用给一格、环行。

### 那个 `size_hint` 与 `ExactSizeIterator`

```
fn size_hint(&self) -> (usize, Option<usize>) { (self.remaining, Some(self.remaining)) }
impl<T> ExactSizeIterator for Around<'_, T> {}
```

**上界与下界都给 `remaining`**——**于是**它是一个「精确大小」的迭代器。 **`ExactSizeIterator` 是一个空实现（marker 式）**——**于是** `len()` 直接可用、不必先消费。

<figure class="wiki-viz" data-viz="diskann-f101-around-iter" data-kind="flow-chart" data-title="Around：以 i 为中心取窗口、跳过 i 本身、越界自己绕回去"></figure>

<figure class="wiki-viz" data-viz="diskann-f101-dynamic-balancer" data-kind="matrix-grid" data-title="动态负载均衡：一个原子计数器 + 顺带回退"></figure>

### `around` 是个薄的壳

**`pub(crate) fn around<T>(slice, i, len) -> Around<'_, T> { Around::new(slice, i, len) }`**——**于是**外面调的是 `around`、不是直接调 `new`。 **而 `Around` 本身 `pub(crate)`。**

## 数据结构长什么样

### `Around` 的四个字段

**`slice: &'a [T]`**（借来的切片）、**`skip: usize`**（那个中心、要跳过）、**`position: usize`**（游标）、**`remaining: usize`**（还剩几格）。 **`#[derive(Debug, Clone)]`**——**于是**能打印、能复制。 **于是**它是一个「借切片 + 三个 usize」的迭代器。

### 那个 `'a` 生命周期

**`Around<'a, T>`**——**于是**迭代器活得不能比切片久。 **返回的是 `Iterator<Item = &'a T>`**——**于是**每次给的是引用。

### `around` 是 `pub(crate)`

**只在 crate 内可见**——**于是**它不外露。 **`Around` 同样 `pub(crate)`。**

### `size_hint` 的返回值

**`(self.remaining, Some(self.remaining))`**——**于是**上下界相等。 **「精确」是迭代器的承诺。**


### `Around` 的四个字段各自的角色

**`slice` 是被借的那片数据；`skip` 是「不想产出」的那个下标；`position` 是下一个要产出的位置；`remaining` 是还剩几个要产出。** **于是**四个字段里三个是计数、一个是引用。

### 为什么 `position` 初值不是 0

**它在构造时被算成了「窗口起点」**——**于是**第一次 `next` 的 `inc` 返回的正是那个起点。 **于是**「起点」与「游标」是同一个字段。

### 那个 `#[derive(Debug, Clone)]`

**于是** `Around` 可以打印、可以克隆**——**克隆一份就是「同一游标位置的两份」。**

**这一节先把四个字段各自负责什么说清楚，再看一次遍历里它们怎么变。**

**`Around` 是 `pub(crate)` 的结构体、`around` 是 `pub(crate)` 的函数**——**于是**外面拿不到。

**`Around` 的 `next` 每次给一个引用**——**于是**它的生命周期跟着切片。

**四个字段：一个借来的切片、一个要跳过的下标、一个游标、一个剩余计数。**

**这三个数都在 `new` 里定好**——**于是** `iterator` 本身不需要再持有「长度」或「起点」的副本。

**`Around` 的 `size_hint` 直接给 `remaining`**——**于是**「还差几个」是它的唯一凭据。

**它实现了 `Iterator` 与 `ExactSizeIterator` 两个 trait**——**于是**能当普通迭代器用、也能直接问长度。

**那个生命周期参数 `_` 在实现 `ExactSizeIterator` 时用的是下划线**——**于是**不关心它的具体名字。

**简单说，它是一个带三个计数器的切片视图**——**于是** `next` 的每一步只动其中两个。

**那个切片字段是一个共享借用**——**于是**不可能拿到「拥有」的数组、只能是借。

**`Around` 与 `around` 在同一条 `pub(crate)` 的公开线上**——**于是**同一个 crate 内随意用。

**这几样加起来就是全部状态**——**于是**没有堆分配，也没有别的锁。

**读完这一节再往下，只需记住「借来的切片、中心下标、游标、剩余数」这四样。**

**这几个计数都是 `usize`**——**于是** 32 位或 64 位平台上能装下的下标都能表示。

**这一节到此，下面看这几个数在一次遍历里怎么变。**
## 怎么实现的

### 为什么 `len` 要夹到 `max − 1`

**因为要跳过中心那一格**——**最多能给的格数是「总数减一」。** **于是**超过它就无效。

### 为什么 `div_ceil` 让奇数向左偏

**`half = ceil(L/2)`**——**例如 L = 3 → half = 2**——**起点 `i − 2`**。 **于是**窗口那几格更多在「中心左边」。 **注释里给了一个 n = 6、i = 3、len = 3 的例子（产出 1、2、4）。**

### 为什么要手写 `inc`

**因为要「取当前、再前进、还要绕回」**——**一句 `next = (position + 1) % n` 也行，但这里用 if 判断。** **于是**不涉及除法。

### 为什么用 `get_unchecked`

**它在一个热路径上**——**于是**省掉每次的边界检查。 **代价是**「不变量必须对」。 **`debug_assert` 只在调试构建里检查。**

### 本页不展开的

**谁调用 `around`**（在图搜索的哪一步）、**`async_tools.rs` 里的其他工具**（如动态均衡器）——**本页都没读。**


**这一节只读 `async_tools.rs` 的前 140 行**——**后面的均衡器与分块工具本页没展开。**

**先看 `around` 这个壳：它只调 `Around::new`。**

**再看 `new`：空片特判之后，一行夹 len、一行 `div_ceil`、一行夹 i、一行算起点。**

**为什么 `inc` 要返回「旧位置」而不是新位置**：**这样「取出当前这一格、然后把游标前进一格」就合成一次调用。**

**「跳过 `skip`」这一条只在 `next` 里做**——**于是** `inc` 自己并不知道 `skip`。**

**`unsafe` 只出现在返回元素那一句**——**于是**「取出元素」是唯一的非安全操作。

**第一个问题「为什么空切片要特判」**——**因为 `max − 1` 在 `max = 0` 时会下溢；Rust 的 usize 减法在调试构建会 panic。**

**第二个问题「为什么半窗要 `div_ceil`」**——**这决定了奇数的偏向**——**于是** `len = 3` 时 `half = 2`、窗口起点更靠左。**

**第三个问题「`debug_assert` 与 `get_unchecked` 各做什么」**——**前者只在调试构建查、后者不查。**
## 一次操作里数据怎么变

**`slice = [a,b,c,d,e,f]`、`i = 3`、`len = 3`**：构造——`max = 6`、`len = min(3, 5) = 3`、`half = 2`、`i = 3 ≥ 2` → 起点 `position = 1`、`skip = 3`、`remaining = 3`。

**第 1 次 `next`**：`remaining: 3→2`、`inc` 给 1（位置进到 2）→ 不是 skip → 给 `slice[1]`。
**第 2 次**：`remaining: 2→1`、`inc` 给 2（位置进到 3）→ 不是 skip → 给 `slice[2]`。
**第 3 次**：`remaining: 1→0`、`inc` 给 3（位置进到 4）→ 是 skip → 再 `inc` 给 4（位置进到 5）→ 给 `slice[4]`。
**第 4 次**：`remaining == 0` → `None`。

**空切片**：`max = 0` → `remaining = 0` → 第一次 `next` 就 `None`。
**`i = 99`（超界）、`len = 3`、n = 6**：`i` 夹到 5 → 起点 `5 − 2 = 3`、`skip = 5`。


**再看一个「完整走完」**：**`remaining` 从 3 一路减到 0、`position` 每次 `inc` 前进一格**——**于是**第 4 次 `next` 已经是 `None`。

**一个细节是那个 `skip` 与 `i` 的关系**：**构造时 `i = i.min(max − 1)`**——**然后 `skip` 存的就是夹取后的那个 `i`。**

**构造之后 `remaining` 已经是 `len`（夹取后），`position` 已经是「窗口起点」。**

**每调一次 `next`，`remaining` 减一、`position` 经 `inc` 前进一格。**

**碰巧抽到 `skip` 时会多 `inc` 一次**——**于是**那一次不产出元素。**

**先看一个 `n = 6、i = 3、len = 3` 的例子**，它的每个 `next` 给的是哪个下标下面再说。

**当 `i < half` 时起点会从尾部绕**——**例如 `i = 0、len = 3 → half = 2`**——**起点 `6 − (2 − 0) = 4`**——**于是**窗口是 `4、5、（跳过 0）、1`。

**那么「第 4 次 `next`」时 `remaining` 已经是零**——**于是**给出 `None`。

**空切片的情况**：`max = 0` 直接返回 `remaining = 0`——**于是**第一次 `next` 就 `None`。

**要记住「`next` 的首要动作是先把 `remaining` 减一」**——**于是**「还剩」比实际给过的元素数要早一步变。

**若某次抽到的是 `skip`，那一次会连续调两次 `inc`**——**于是**看起来「跳过了中心」。

**于是「先算起点」与「每次跳过中心」这两件事配合起来**，才是完整的环形窗口。

**这些例子都只是按代码字面推的**——**本页并没有真的编译运行过。**

**再看一种输入**：`len = 0` 时 `remaining = 0`——**于是**构造后立刻就是空迭代器。

**例如 `n = 6、i = 0、len = 1`**：`half = 1`、起点 `6 − 1 = 5`——**于是**只产出一个 `slice[5]`、不是 `slice[1]`。

**再看 `i = 0、len = 2`**：`half = 1`、起点 `5`——**于是**产出 `slice[5]`，下一次

**一个细节**：**`next` 里那个 `i` 是局部变量**——**于是**「跳过 `skip`」之后循环并不回头。

**它不按「离中心的距离」排序**——**本页只说「从起点开始沿环前进」**。

**于是「中心」这一格永远不会出现在产出里**——**不管 `i` 被夹到了哪里。**

**这个迭代器没有 `reset` 之类的方法**——**于是一次遍历完就没了。**

**每一次 `next` 都会把 `remaining` 往下减**——**于是**「还剩几格」这个数总是准确的。

**而 `position` 是「下一次要抽的」下标**——**于是**返回的元素是抽出的那个。
## 关键取舍

- **返回迭代器、不分配。** 只是「借切片 + 三个数」；代价是「生命周期 `'a` 绑在切片上」。
- **长度上限 n−1。** 保证一定能跳过中心；代价是「len 给大了也取不到全部」。
- **越界静默夹取。** 不 panic；代价是「给错 i 或 len 不报错」。
- **奇数偏左（div_ceil）。** 不对称但确定；代价是「要记住这个偏向」。
- **用 `get_unchecked`。** 热路径省检查；代价是「依赖不变量、调试外不查」。
- **手写 `inc` 而非取模。** 无除法；代价是「多两行」。
- **`size_hint` 精确。** 能直接 `len()`；代价是「每次都要对」。
- **空片特判。** 避免 `max − 1` 下溢；代价是「多一个分支」。
- **构造时一次算好起点。** `next` 里不再算；代价是「起点在构造时冻结」。


九条取舍的共同背景是**一个很小的迭代器**。**

**那个 `pub(crate)` 的可见性**：**于是**这个工具只在 crate 内用。**

**那个 `get_unchecked`**：**于是**调试构建会查 `debug_assert`、发布构建不查。**

**它没有用取模**——**于是**「绕回」是用一个 `if` 实现的。**

**它也没有把 `skip` 从长度里扣掉再算起点**——**而是在迭代时动态跳过**。**

**它返回的是引用而不是拷贝**——**于是** `T` 不必是 `Clone`。**
## 边界与常见误解

- **长度最多 `n−1`。** 不可能取到全部元素。
- **`i` 超界会被夹到 `n−1` 再当中心。** 不报错、就是「归到最后一个」。
- **奇数长度偏左。** `half = len.div_ceil(2)`。
- **空切片给空迭代器。** `remaining = 0`。
- **`get_unchecked` 不检查边界。** 只靠 `inc` 的不变量。

- **`skip` 是夹取后的 i。** 超界的 i 也被当成 n−1。**
- **走完后 `remaining` 为零。** 再多调也只给 None。**
- **`remaining` 先减再抽。** 跳过一次仍然只算一格。**
- **`inc` 到尾部绕回 0。** 没有除法。**
- **`i` 与 `len` 超界都被夹回。** 不报错。**
- **起点在构造时就算好。** `next` 里不再算。**
- **`Around` 的剩余计数就是 `len` 夹取后的值。** 比如 `len = 99、n = 6` → `remaining = 5`。**
- **不足一格的余数不用管。** 因为 `div_ceil` 只影响起点。**
- **`len = 0` 也是空迭代器。** `remaining = 0`。**
- **把 `i` 当成「会报错」是错的。** 它被夹到 n−1。**
- **`size_hint` 给的是剩余**、不是总长。**
- **`len = 1` 时只取中心左边一格。** 不是右边。**
- **产出顺序从窗口起点开始沿环走。** 不给「按距离排」。**
- **`next` 上界就是剩余数。** 到零后只给 None。**
- **中心 i 永远不会被产出。** 哪怕 i 是夹取后的值。**
- **用完不能重置。** 要再来一次得新建。**
- **走到 `remaining` 为零就停。** 不会再多给一个。**
- **对同一个 `Around` 可以反复调 `next`。** 它是个状态机。**
- **`Around` 是 `pub(crate)`。** 外面包看不见它的字段。**
- **不分配内存，只借切片。** 代价是生命周期有限。**
- **「空片特判」与「非空」是两条路径。** 前者直接返回、不进入后面的夹取。**
- **长度夹取之后才有 `half`。** 顺序在源码里是固定的，读的时候不要调换。**
## 源码落点

- [`around` 与 `Around` 的四个字段](/D:/opensource-repos/vector/diskann/diskann/src/utils/async_tools.rs#L43-L61)：`pub(crate) fn around<T>(slice: &[T], i: usize, len: usize) -> Around<'_, T>`、`slice: &'a [T]; skip: usize; position: usize; remaining: usize`。
- [`Around::new`：空片特判、len 夹到 max−1、div_ceil、i 夹取、起点绕回](/D:/opensource-repos/vector/diskann/diskann/src/utils/async_tools.rs#L64-L95)：`if max == 0 { return Self { … remaining: 0 }; }`、`let len = len.min(max - 1);`、`let half = len.div_ceil(2);`、`if i >= half { i - half } else { max - (half - i) }`。
- [`inc`：返回旧位置、前进一格、到尾部绕回 0](/D:/opensource-repos/vector/diskann/diskann/src/utils/async_tools.rs#L98-L107)：`if next == self.slice.len() { self.position = 0 } else { self.position = next }`。
- [`Iterator::next`：减 remaining、抽一格、撞到 skip 再抽一次](/D:/opensource-repos/vector/diskann/diskann/src/utils/async_tools.rs#L112-L132)：`if i == self.skip { i = self.inc(); }`、`debug_assert!(i < self.slice.len());`、`Some(unsafe { self.slice.get_unchecked(i) })`。
- [`size_hint` 精确与 `ExactSizeIterator` 的空实现](/D:/opensource-repos/vector/diskann/diskann/src/utils/async_tools.rs#L134-L140)：`(self.remaining, Some(self.remaining))`、`impl<T> ExactSizeIterator for Around<'_, T> {}`。

## 参考

- [DiskANN 源码仓库](https://github.com/microsoft/DiskANN)：`diskann/src/utils/async_tools.rs`，本页所有符号的出处。
- [`ExactSizeIterator` 文档](https://doc.rust-lang.org/std/iter/trait.ExactSizeIterator.html)：本页只用它确认「`size_hint` 的上界是精确值时就能实现这个 marker 式 trait」这条语义。

## 与主核 / AI 的关系

这一页是 DiskANN 里的一个环形窗口迭代器：以 `i` 为中心、跳过它自己、长度至多 `n−1`，越界的 `i` 与 `len` 都静默夹回。需要记住的三条边界是——空切片给空迭代器而不是下溢、`div_ceil(2)` 让奇数长度偏左、以及 `next` 用的是 `get_unchecked`（安全性只靠 `inc` 的不变量）。
