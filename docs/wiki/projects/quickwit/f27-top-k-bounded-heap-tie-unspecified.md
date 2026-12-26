---
project: quickwit
feature: top-k-bounded-heap-tie-unspecified
title: "把「最好的 k 个」装进一个容量 k 的反向堆：偷看头部改一格的 `peek_mut`，以及并列时被明说不保证的顺序"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-common/src/binary_heap.rs
    symbols: [IntoIterSorted, new, next, size_hint, top_k, OrderItemPair, cmp, partial_cmp, eq, SortKeyMapper, get_sort_key, TopK, at_capacity, max_len, add_entries, add_entry, peek_worst, finalize]
---

# 把「最好的 k 个」装进一个容量 k 的反向堆：偷看头部改一格的 `peek_mut`，以及并列时被明说不保证的顺序

## 先讲个场景

一次搜索请求要返回得分最高的 10 条结果，但候选可能有上百万个。全排序是 `O(n log n)`，流式取前 k 个是 `O(n log k)`——差别在 k 与 n 的量级差。实现这件事只需要一个**容量正好是 k 的堆**：装满之后，每来一个新候选就与堆顶（当前最差的那个）比较，更好就替换。

难点在两个细节上：堆顶怎么「就地替换」（而不是先弹出再压入），以及**并列时谁留下**——这是任何 top-k 结构都必须回答的问题。


更麻烦的是「流式」这个词：候选不是一次给全的，可能来自多个分片的响应，先到一批、后到一批。于是「一次性算完」不够用，还得能**分多次喂数据**并且在中间就能回答「现在最差的是哪个」。`TopK` 与 `top_k` 两个入口正是这两个需求的分身。

这类结构在搜索里出现得很频繁：一次请求要 k 条结果、要 k 个最慢的分片、要 k 个最大的中间聚合。它们共用同一个答案——**容量受限的堆**。
## 一句话职责

`binary_heap.rs` 提供三样东西：一个一次性完成 top-k 的函数 `top_k`、一个可以分多次喂数据的 `TopK` 结构、以及一个把 `BinaryHeap` 转成有序迭代器的 `IntoIterSorted`（注释说明它是等标准库 `BinaryHeap::into_iter_sorted` 稳定前的替身）。三者共用同一个内部元素类型 `OrderItemPair`。

## 机制是什么

### 反向包装 + 容量 k：堆顶就是「当前最差的」

`top_k` 建的是 `BinaryHeap<Reverse<OrderItemPair<O, T>>>`，容量 `k`。`Reverse` 把比较方向倒过来，于是这个最大堆的堆顶是**排序键最小**的那个——也就是当前保留的 k 个里最差的。有了这一层，后续逻辑就只有一句话：新元素比堆顶好就替换堆顶。

`OrderItemPair` 只按 `order` 比较：`cmp` 是 `self.order.cmp(&other.order)`，`PartialOrd` 直接转调 `cmp`，`PartialEq` 是 `self.order.cmp(&other.order) == Ordering::Equal`。**装元素本身的 `T` 完全不参与比较**——它可以是任何类型，不需要实现 `Ord`。

这条设计让 `top_k` 的签名只需要 `SortKeyFn: Fn(&T) -> O` 与 `O: Ord`：调用方自己决定「按什么排序」，而 `T` 只负责携带载荷。

<figure class="wiki-viz" data-viz="quickwit-f27-topk-reverse-heap" data-kind="layer-graph" data-title="两层包装：元素对只按排序键比较，外层反向把堆顶变成最差项"></figure>

### 并列时谁留下：源码明说「不保证」

`top_k` 的文档注释有一句直白的话：「Behavior under the presence of ties is unspecified.」

这条不是推卸责任，而是这套实现的必然结果：`OrderItemPair` 的 `PartialEq` **只比排序键**，于是两个键相同的元素互相「相等」。而堆的替换条件是 `head.0.order < order`——严格小于。于是**键相同的新元素永远不会替换堆顶**：先到的留下，后到的丢弃。

测试里有一条正好展示了这一点：`top_k(vec![1u32, 2, 2].into_iter(), 4, |n| *n)` 得到 `[2, 2, 1]`——两个 2 都留下了（因为 k=4 大于元素数）。若 k=1 而输入是两个 2，则留下的是先到的那个。顺序在「相同键」内部取决于输入顺序与堆的内部布局，源码选择不把它写成承诺。


于是整个结构可以概括成「一个容量受限、方向反转、只看键的堆，加一个把它喂满/替换的驱动循环」。三处设计各自回答一个具体问题：容量限制回答「内存」，方向反转回答「堆顶是谁」，只看键回答「谁参与比较」。

三个机制中任何一条被改掉，语义都会跟着变：换成正向堆，堆顶就成了最好的那个，替换判据要反过来；改成按键与载荷都参与比较，并列时就有了确定的次序；去掉容量限制，就不再是 top-k 而成了全排序。
## 数据结构长什么样

### 三个结构、一个 trait

| 名称 | 字段/方法 | 作用 |
|---|---|---|
| `IntoIterSorted<T>` | `inner: BinaryHeap<T>` | 用 `pop` 实现 `next`，`size_hint` 返回精确长度 |
| `top_k(...)` | 局部栈上堆 | 一次性完成 |
| `OrderItemPair<O, T>` | `order: O`、`item: T` | 只按 `order` 比较 |
| `SortKeyMapper<Value>` | `type Key`、`get_sort_key` | 把一个值映射成键 |
| `TopK<T, O, S>` | `heap`、`sort_key_mapper: S`、`k: usize` | 可增量喂入 |

`SortKeyMapper` 与 `top_k` 的 `SortKeyFn` 是同一件事的两种形态：前者是「一个可被结构持有的映射器」（`TopK` 需要它在多次 `add_entries` 之间存活），后者是「一次性调用里传进去的闭包」。`TopK::sort_key_mapper` 字段是 `pub` 的，于是持有者可以直接读它而不必经过方法。

`IntoIterSorted` 的三个 trait 实现都很薄：`ExactSizeIterator` 是空实现（因为 `size_hint` 已经返回精确值），`FusedIterator` 也是空实现（因为 `BinaryHeap::pop` 在空堆上恒返回 `None`）。`size_hint` 写成 `let exact = self.inner.len(); (exact, Some(exact))`——**先用一个局部变量再返回**，避免在元组里调两次 `len`。

<figure class="wiki-viz" data-viz="quickwit-f27-topk-structures" data-kind="matrix-grid" data-title="三个结构与一个 trait 的分工"></figure>


`SortKeyMapper` 用关联类型 `type Key` 而不是把键类型写成泛型参数，是为了让「映射器」的实现者只说一次键是什么，而使用侧只写 `S: SortKeyMapper<T, Key = O>`。这在 `TopK<T, O, S>` 这样三个参数的结构里省掉一次显式指定。

`TopK::new` 里 `BinaryHeap::with_capacity(k)` 把容量一次定足——因为最多只装 k 个，不会增长。这条容量预分配让后续 `push` 不必扩容，代价是 k 很大时会一次性占住那份内存（不过既然要取 k 个，这份内存迟早要付）。

`IntoIterSorted::new` 是 `pub` 的，而 `inner` 字段是私有的。于是外部只能「用一堆造一个有序迭代器」，不能反过来从中取回堆。这条单向封装让「排序」这件事成为 `IntoIterSorted` 唯一对外承诺的能力。

`OrderItemPair` 的四个比较实现里，`PartialOrd` 与 `PartialEq` 都是**转调 `cmp`** 而不是各自实现一遍。于是「部分序」与「全序」在这份代码里完全一致——因为 `O: Ord` 本来就是全序。这条写法避免了「两处比较逻辑漂移」这种典型 bug。

三个结构加起来只有几十行有效代码，但它们把「容量」「方向」「比较依据」三件事各自交给一个机制：容量交给堆的 `with_capacity(k)` 与替换判据，方向交给 `Reverse`，比较依据交给 `OrderItemPair` 只比 `order`。

这也是为什么 `TopK` 的 `sort_key_mapper` 是 `pub` 字段而不是 getter——它不参与任何不变式，暴露出去不会破坏结构。

`TopK` 的 `Clone` 派生值得注意：它克隆的是整份堆与映射器，于是「同一个 TopK 的两份副本」各自独立演化。对搜索场景来说这不算常用，但它说明结构里没有共享状态——**没有内部可变性、没有锁、没有引用计数**。
## 怎么实现的

### 装满阶段与替换阶段是两段不同的循环

`top_k` 先处理 `k == 0` 的短路（直接返回空 `Vec`），然后用一个 `for _ in 0..k` 循环从迭代器里取前 k 个压入堆——遇到迭代器先耗尽就 `break`。

之后是 `if heap.len() == k` 的判断：**只有装满才进入替换阶段**。这个判断不是多余的：如果输入不足 k 个，后面的替换循环没有意义，跳过它省掉一次空遍历。

`TopK::add_entries` 用的是 `while !self.at_capacity()` 而不是固定 k 次：它在多次调用之间保持「还没装满」的状态，于是第一次 `add_entries` 可能填了 3 个、第二次又填 1 个，直到装满。装满之后进入与 `top_k` 相同的替换循环。

### `peek_mut` 让替换不必先弹出

替换的写法是 `let mut head = self.heap.peek_mut().unwrap(); ... *head = Reverse(OrderItemPair { order, item });`。

`peek_mut` 返回一个守卫，它保证在守卫存活期间堆顶不会被别的操作改动；对守卫解引用赋值就**就地替换了堆顶元素**。若改用「`pop` 再 `push`」，会触发一次 `sift_down`（弹出后修复）加一次 `sift_up`（压入后修复），而 `peek_mut` 的赋值只触发末端那一次下沉。这条差别在「每来一个候选就判一次」的热路径上很可观。

代价是必须用 `if head.0.order < order` 而不是「总是替换」：因为 `head` 是守卫，即便不替换也要让它正常析构。这条 `if` 正是「并列不替换」这条规则的落点。

<figure class="wiki-viz" data-viz="quickwit-f27-topk-two-phases" data-kind="flow-chart" data-title="装满阶段与替换阶段的两次判据"></figure>

### 结果是怎么变成有序的

两个入口都用 `into_sorted_vec()` 收尾：它消费堆并返回按顺序排列的 `Vec`，然后 `.map(|order_item| order_item.0.item)` 剥掉包装，只留载荷。

`into_sorted_vec` 的方向是什么，取决于堆本身的比较方向：`BinaryHeap` 的 `into_sorted_vec` 返回**升序**（按 `Ord` 从小到大）。因为这里装的是 `Reverse<OrderItemPair>`，所以升序排列的是「反转后的键」——也就是原键从大到小。**测试 `test_top_k` 的第一条断言 `&[3, 2]` 正是这个方向的验证。**

## 一次操作里数据怎么变

设 `k = 2`、输入 `[1, 2, 3]`、按键自身排序（`Mapper(false)`）。

第一步填前两个：压入 `Reverse(1)` 与 `Reverse(2)`。堆是一个最大堆，按 `Reverse` 的逆序比较，堆顶是 `Reverse(1)`——即原键最小的那个，也就是当前最差的。

第二步看第三个元素 3：`peek_mut` 拿到堆顶（键 1），`order = 3`，`head.0.order(1) < 3` 成立，就地替换成 `Reverse(3)`，触发一次下沉修复。现在堆里是 `{2, 3}`，堆顶是 2。

第三步 `finalize`：`into_sorted_vec` 得到 `[Reverse(3), Reverse(2)]` 对应的原键序列 `[3, 2]`——有序降序，与测试断言一致。

再看 `k = 2`、输入 `[2, 2]`（并列）：先压入两个 2，堆已满；没有更多输入，替换阶段不执行。最终两个 2 都留下。

再看 `k = 1`、输入 `[2, 2]`：压入第一个 2，堆满；第二个 2 进来时 `head.0.order(2) < 2` 为**假**，不替换。留下的是先到的那个 2。**这就是「并列不保证」的具体形态：不是随机选择，而是「严格更好才替换」这条规则的结果。**

再看 `k = 0`：`top_k` 直接返回空 `Vec`；而 `TopK::new(0, ...)` 的 `add_entries` 在开头有 `if self.k == 0 { return; }`，`peek_worst` 返回 `None`、`finalize` 返回空。测试里专门覆盖了这条：`TopK::new(0, Mapper(false))` 喂三个元素后 `at_capacity()` 为真、`peek_worst()` 为 `None`——**`at_capacity` 的判据是 `heap.len() >= k`，而 `0 >= 0` 为真**，于是「容量为 0 的 TopK 恒处于满仓状态」。

最后看 `Reverse` 键的用法：测试里 `Mapper(true)` 返回 `u32::MAX - value`，等价于把方向反过来。于是「取最小的 k 个」与「取最大的 k 个」用同一个结构，只换映射器。


第五个场景是增量喂入的一个中间态：`TopK::new(2)` 先 `add_entries([1])`，此时 `at_capacity()` 为假、`peek_worst()` 返回 `Some(&1)`——还没有 k 个，但已经能回答「当前最差」。再 `add_entries([3])`，装满，`peek_worst()` 仍是 `Some(&1)`（因为 1 是最差的）。再 `add_entries([2])`，2 比 1 好，替换，`peek_worst()` 变成 `Some(&2)`。三次调用之间结构一直可用，这正是 `top_k` 一次性版本做不到的。

第六个场景是「换方向」的对称性：`Mapper(true)` 返回 `u32::MAX - value`，于是同一份输入 `[1, 2, 3]` 在 `k = 2` 下得到 `[1, 2]` 而不是 `[3, 2]`。测试里成对覆盖了这两条（`Mapper(false)` 与 `Mapper(true)` 各一组）。**方向不由结构决定，由映射器决定**——这是这套设计最省的一处：不需要两套堆。

第七个场景与内存有关：`k` 很大（比如要求返回 100 万条）时，堆会一次占住 100 万个元素的容量，而每个元素还有一个 `O` 键加一个载荷 `T` 的副本。**容量预分配在 k 大时是实打实的内存成本**，而它换来的只是「不扩容」。
## 关键取舍

- **反向包装 + 容量 k。** 堆顶就是最差项，替换判据只有一条比较；代价是每个元素要包一层 `Reverse` 与一层 `OrderItemPair`。
- **只看排序键、不看载荷。** `T` 不必实现 `Ord`；代价是两个键相同的元素在结构里被视作「相等」，因而无法按载荷做二次定序。
- **`peek_mut` 就地替换。** 省一次上浮修复；代价是必须持有守卫并在不替换时也让它析构。
- **严格小于才替换。** 实现最简单、行为可预测；代价是并列时「先到者胜」，而这条顺序未被写成保证。
- **`into_sorted_vec` 收尾。** 结果天然有序；代价是最终这一步要多做一次整理，而不是直接倒出。


把这几条排在一起看，`TopK` 的全部复杂度都压在「一条比较」上：`head.0.order < order`。装配、填充、收尾都是机械动作，唯一需要判断的是这一条——它同时决定了性能（大部分候选只付一次比较）与语义（并列时谁留下）。
## 边界与常见误解

- **并列顺序不保证。** 文档原话是「Behavior under the presence of ties is unspecified」；实际行为是「严格更好才替换」，即先到者胜。
- **`TopK::at_capacity` 在 `k == 0` 时恒为真。** 判据是 `heap.len() >= k`，`0 >= 0` 成立。
- **`k == 0` 的两条路径处理方式不同。** `top_k` 直接返回空；`TopK` 靠 `add_entries` 开头的短路返回，但 `at_capacity` 仍为真。
- **装进堆的元素不需要实现 `Ord`。** 比较全部发生在 `OrderItemPair` 的 `order` 字段上。
- **`into_sorted_vec` 给出的是「反转后的升序」。** 因为装的是 `Reverse`，所以原键是降序。

- **`peek_worst` 在未装满时也有值。** 它返回当前堆顶（还没装满时就是已有元素里最差的），不是 `None`。
- **`TopK::new(k)` 的容量预分配不会增长。** 最多 k 个元素，堆容量一次定足。
- **方向由映射器决定，结构与两个都不变。** 「取最小 k 个」与「取最大 k 个」共用同一份代码。
- **`PartialOrd` 与 `PartialEq` 都是转调 `cmp`。** 因为键类型已经是全序，不存在部分比较的分支。
- **堆里持有元素的副本（移动），不是引用。** 装进 `OrderItemPair` 的 `item: T` 是按值存放的，所以 `T` 会被移动进堆。
- **`k` 很大时容量预分配是真实成本。** 100 万条结果会一次占住 100 万份元素的内存。
- **`TopK` 可克隆且克隆后互不影响。** 它不持有共享状态，堆与映射器都被复制一份。
- **`IntoIterSorted` 只对外提供排序能力，不能取回原堆。** 字段私有，构造后只能当迭代器用。
## 源码落点

- [`IntoIterSorted` 的三个 trait 实现](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/binary_heap.rs#L17-L48)：`next` 走 `pop`、`size_hint` 用局部变量避免二次 `len`、`ExactSizeIterator` 与 `FusedIterator` 的空实现。
- [`top_k` 的两段循环](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/binary_heap.rs#L50-L86)：`k == 0` 短路、`for _ in 0..k` 填充、`if heap.len() == k` 才替换、「并列不保证」的注释。
- [`OrderItemPair` 的三件比较](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/binary_heap.rs#L88-L114)：只比 `order` 的 `cmp`/`partial_cmp`/`eq`。
- [`SortKeyMapper` 与 `TopK` 的字段](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/binary_heap.rs#L116-L142)：trait 的 `type Key`、`sort_key_mapper` 是 `pub`、`k` 与 `heap` 的容量关系。
- [`add_entries` 的两段](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/binary_heap.rs#L148-L180)：`k == 0` 短路、`while !at_capacity` 的增量填充、`peek_mut` 的 `if head.0.order < order` 替换。
- [收尾与测试](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/binary_heap.rs#L182-L196)：`peek_worst` 的 `map(|entry| &entry.0.item)` 与 `finalize` 的 `into_sorted_vec`。

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit/quickwit-common/src/binary_heap.rs`，本页所有符号的出处。
- [Rust 标准库 `BinaryHeap::peek_mut`](https://doc.rust-lang.org/std/collections/struct.BinaryHeap.html)：本页只用它确认「守卫存活期间堆顶不可被其他操作改动、对守卫赋值即就地替换」这一语义。

## 与主核 / AI 的关系

这是「流式取前 k 个」的最小完整实现：反向包装让堆顶成为最差项、`peek_mut` 让替换只付一次下沉、`into_sorted_vec` 收尾给出有序结果。需要记住的三条边界是——并列时是「先到者胜」而不是随机、容量为 0 的实例恒处于满仓状态、以及元素本身不需要可比较。把「并列不保证」误读为「随机」会让人以为重跑能得到不同结果；把 `k == 0` 的 `at_capacity` 为真当成异常，则会在判空逻辑上写出多余分支。
