---
project: tantivy
feature: flat-map-with-buffer-and-doc-opstamp
title: "一枚复用缓冲区的 flat_map：next 里「取一个、填进、倒转、弹出」四步，以及那条反转让顺序不反；另有一个「文档到 opstamp」的两变体映射，用来判断某篇文档是否在删除之前写入"
page_type: feature
schema_version: 2
refs:
  - path: src/indexer/flat_map_with_buffer.rs
    symbols: [FlatMapWithBuffer, buffer, fill_buffer, underlying_it, next, FlatMapWithBufferIter, flat_map_with_buffer]
  - path: src/indexer/doc_opstamp_mapping.rs
    symbols: [DocToOpstampMapping, WithMap, None, is_deleted, DocId, Opstamp]
---

# 一枚复用缓冲区的 flat_map：next 里「取一个、填进、倒转、弹出」四步，以及那条反转让顺序不反；另有一个「文档到 opstamp」的两变体映射，用来判断某篇文档是否在删除之前写入

## 先讲个场景

要「把一堆东西一个个展开成更多东西」。**标准库的 `flat_map` 可以**——**但它每展开一次都要新建一个迭代器。

**这个文件给了一个**复用同一个 `Vec`**的版本。** **与此同时，`next` 的写法里藏着一个「倒转」。

另一件事：**删除一个词时，要判断哪些文档是「在删除之前写的」**——**于是需要一份「文档号到写入时间戳」的对照。


第二层麻烦是**「删除一个词时怎么知道哪些文档该删」**：那批命中的文档集合不是当时就算的。

**一句话：两枚都没有什么逻辑——一个是循环与倒转、一个是查表与比较。**

**下面按两枚各讲一节。**

**还有那个 trait 是一枚扩展方法。**

**这一节结束。**

**两枚小工具、一个主场景各自。**

**下面看细节。**

**下面这样看。**

**这一页讲这两枚。**

**两者都在 `src/indexer` 这个目录里、各管一段：一个属于「批量展开」的路径、一个属于「删除判定」的路径。**
## 一句话职责

`FlatMapWithBuffer<T, F, Iter>` 三个字段（缓冲向量、填充回调、上游迭代器）；它的 `next` 四步：缓冲区空时取一个上游元素、调回调往缓冲区里推、**把缓冲区倒转**、从尾部弹一个。`DocToOpstampMapping<'a>` 两个变体：`WithMap(&'a [Opstamp])` 与 `None`；`is_deleted(doc_id, delete_opstamp)` 判断。

## 机制是什么

### `next` 的四步

```
fn next(&mut self) -> Option<Self::Item> {
    while self.buffer.is_empty() {
        let next_el = self.underlying_it.next()?;
        (self.fill_buffer)(next_el, &mut self.buffer);
        self.buffer.reverse();
    }
    self.buffer.pop()
}
```

**四步，每一步都能单独讲**：

| 步 | 代码 | 做什么 |
|---|---|---|
| 一 | `while self.buffer.is_empty()` | 缓冲区还有剩就不去上游要 |
| 二 | `let next_el = self.underlying_it.next()?` | 上游没了就结束（那个 `?`） |
| 三 | `(self.fill_buffer)(next_el, &mut self.buffer)` | 调回调、往里推 |
| 四 | `self.buffer.reverse()` | **倒转** |
| 五 | `self.buffer.pop()` | 从尾部弹一个 |

**第二步那个 `?` 很关键**：**上游返回 `None` 时整个 `next` 也返回 `None`**——**于是「上游光了」直接结束。** **而它用了 `?` 而不是 `match`、于是提前返回在这四步里只用一行。

**第三步那个调用 `(self.fill_buffer)(...)`**——**是「把字段里的函数当函数调」的写法（要加括号）。**

**第四步那个 `reverse()` 是这一页的重点**：**因为最后用的是 `pop()`（从尾部取）**——**若不倒转，弹出来的次序是反的。** **先把缓冲区反过来、再一个个从尾部弹、得到的次序就与「回调往里推的次序」一致。** **注释一句「我们下面要弹出元素、所以先把缓冲区倒过来」说的正是这件事。

**第五步的 `pop()` 返回 `Option<T>`**——**若缓冲区在第四步清空（回调没推任何东西），`pop` 返回 `None`**——**于是循环怎么退出？** **它在 `while` 里：`buffer.is_empty()` 为真 → 回到步一要下一个上游元素。** **所以「回调一个都没推」不会让迭代结束、只是接着取下一个。**

### 「回调推零个」那条测试

那个第三条测试**专门钉这一条**：**输入 `[2, 0, 0, 3]`、每个 `val` 推 `0..val`**——**中间两个 0 推零个**——**结果 `[0, 1, 0, 1, 2]`**——**即「0 不终止迭代」。** **这条正是上面那个 `while` 的作用。

### 那条「倒转」可以靠一条测试钉住

第二条测试**输入 `1..5`、每个 `val` 推 `0..val`**——**结果 `[0, 0, 1, 0, 1, 2, 0, 1, 2, 3]`**——**这正是「按上游次序展开」的结果。** **若把 `reverse()` 去掉，这条测试会失败。

<figure class="wiki-viz" data-viz="tantivy-f31-flatmap-buffer-next" data-kind="flow-chart" data-title="一个复用缓冲区的 flat_map"></figure>

<figure class="wiki-viz" data-viz="tantivy-f31-doc-opstamp-two-variants" data-kind="matrix-grid" data-title="文档到时间戳：一张表与一个「全是删」"></figure>

### `FlatMapWithBufferIter` 是一个扩展 trait

```
pub trait FlatMapWithBufferIter: Iterator {
    fn flat_map_with_buffer<F, T>(self, fill_buffer: F) -> FlatMapWithBuffer<T, F, Self>
    where F: Fn(Self::Item, &mut Vec<T>)
}
impl<T: ?Sized> FlatMapWithBufferIter for T where T: Iterator {}
```

**「给任意迭代器加一个方法」的那套写法**：**一个 trait 带方法、一个 blanket 实现。** **于是 `iter.flat_map_with_buffer(...)` 能直接调。**

**`Fill_buffer` 的类型是 `Fn(Self::Item, &mut Vec<T>)`**——**收上游那个元素、再加一个可写的缓冲区。** **它**不返回任何东西**——**往缓冲区里推的结果就是它全部的产物。

**那个 trait 上标了 `#[allow(dead_code)]`**——**于是它在没被用到时不告警。** **这条说明这个 trait 是「为将来」留的、或只在某处用到。

### `DocToOpstampMapping` 的两个变体

```
pub enum DocToOpstampMapping<'a> {
    WithMap(&'a [Opstamp]),
    None,
}
```

**一个带切片、一个不带。**

**`is_deleted(doc_id, delete_opstamp)`**：

```
match self {
    Self::WithMap(doc_opstamps) => { let doc_opstamp = doc_opstamps[doc_id as usize]; doc_opstamp < delete_opstamp }
    Self::None => true,
}
```

**「有映射」时：取那篇文档的 opstamp、比它是否**小于**删除的那个——**小了就是「在删除之前写的」→ 判为已删。**

**「没有映射」时：一律返回 `true`（已删）。** **这是这条函数里最反直觉的一处**：**`None` 不是「不知道」、而是「都删」。** **它的用途是「这段数据根本没有对应关系时、当作全部都可能被这条删除命中」。

**`doc_id as usize` 把文档号当数组下标**——**于是「文档号与数组位置一一对应」是前提。**

**那段文件开头的注释讲了为什么要有这份映射**：**「删一个词时，匹配那批文档的集合不是当时就算的」**——**于是要事后为每篇文档判断「它是在删除之前还是之后写的」。** **那个「前后」就是比较文档的写入时间戳。

**注释还专门说了一条**：**「这个映射不一定是递增的、因为可能按某个 fast field 排过文档」**——**于是不能假设「文档号越大、写入越晚」。


把这两层放在一起看，这一页的主题是**「索引器里的两枚小工具」**：一枚为省分配、一枚为判删除。

`DocToOpstampMapping` 的那个 `WithMap` 变体——**它借的是一个切片、不是一个 `Vec`。**

**`is_deleted` 的签名里「删除」用 `delete_opstamp` 这个名字**——**于是「哪个删除」是参数、不是状态。**
## 数据结构长什么样

### `FlatMapWithBuffer` 的三个字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `buffer` | `Vec<T>` | 复用的缓冲区 |
| `fill_buffer` | `F` | 回调：收上游元素、往缓冲区推 |
| `underlying_it` | `Iter` | 上游 |

**三个字段里只有第一个是「可变状态」**——**后两个是「固定的函数与上游」。** **于是这个结构的状态就是那个应用与一个向量。**

**`Iterator for FlatMapWithBuffer` 的约束**：`Iter: Iterator<Item = I>`、`F: Fn(I, &mut Vec<T>)`。

### `DocToOpstampMapping<'a>` 的一个生命周期

**`WithMap(&'a [Opstamp])`**——**一个借来的切片。** **于是这个枚举是「零拷贝」的：它不拥有那份数据、只借。**

**于是调用方必须让那份数组活得比这个枚举长。** **这条在「它通常是某个结构的一个字段」时是自然满足的（若两者来自同一处数据）。

### 两种「输入」的形状对照

| | `FlatMapWithBuffer` | `DocToOpstampMapping` |
|---|---|---|
| 形态 | 结构（含回调） | 枚举（两变体） |
| 字段/变体 | `buffer`、`fill_buffer`、`underlying_it` | `WithMap(&[Opstamp])`、`None` |
| 关键方法 | `next` | `is_deleted(doc_id, delete_opstamp)` |
| 可复用状态 | 有（缓冲区） | 无 |

**一者「有状态、靠回调展开」、一者「无状态、纯查表」。** **两样放一页、是因为它们都是「迭代与判定」里的小工具。


### 那个 `Iterator` 实现上的两个约束

`Iter: Iterator<Item = I>`、`F: Fn(I, &mut Vec<T>)`——**于是「上游是什么类型」由那个 `I` 决定、不写在结构上。** **这个结构本身只有一个 `T` 泛型参数（加上 `F` 与 `Iter`）——**于是「那个 `I` 只在 `impl` 里出现。**

### 「一个缓冲区、两份东西」

**这个结构把「状态」（缓冲）与「规则」（回调）与「来源」（上游）分在三个字段**——**于是换规则不用改状态、换来源不用改规则。**

### `FlatMapWithBufferIter` 为什么没写在结构上

**它是一个独立 trait、靠 blanket 实现挂到任何迭代器上**——**于是调用方写的是 `iter.flat_map_with_buffer(...)`、而不是 `FlatMapWithBuffer::new(iter, ...)`。**

**一个向量加一个回调加上游。**

**`DocToOpstampMapping` 只占一个借用加一个标签位。**

**一者结构、一者枚举。**

**两者的 `T` 与 `a` 生命周期各自独立**——**没有关系。**

### 那份切片的元素类型

那份切片里的 `Opstamp` 是一个整数类型——**于是那个数组就是一片整数。** **本页只按切片元素类型确认，不展开它的位宽。**

**两份结构都很小。**

**两枚各只有一处关键。**

**一结构、一枚举。**

### 一段对照：这个 `flat_map` 与标准库那个

**标准的那个每展开一次用一个新迭代器；这个每批展开只填进一个共享的向量。** **两者的结果一样、分配不一样。**

**于是「省多少」取决于每批推多远、以及批数有多多。**

### 两枚的另一处对照

**`FlatMapWithBuffer` 有三个字段、`DocToOpstampMapping` 有两个变体**。**一者「去做」、一者「去问」。**
## 怎么实现的

### `pop()` 与 `remove(0)` 的权衡

**从尾部弹是 O(1)、从头部取是 O(n)。** **于是选择了「倒转一次 O(n) + 每弹 O(1)」而不是「每取 O(n)」。**

**代价**：**每填一批都要倒转一次（O(该批长度)）。** **但「每次弹都 O(1)」换来了「回调填很多元素时更划算」。

### 那条 `while` 而不是 `if`

**用 `while` 是为了处理「回调一个都没推」的情形**——**若用 `if`、第一次推零个之后 `buffer` 仍空、`pop` 返回 `None`，整个迭代就此结束。** **`while` 让它继续向上游要。**

### `is_deleted` 那个严格小于

**`doc_opstamp < delete_opstamp`**——**严格的。** **于是「写入时间戳等于删除的那个」不算被删。** **那条测试里 `doc 1` 的 docstamp 是 1、`delete_opstamp` 是 2 → 删；若相等会怎样由这条 `<` 定。**

### `None` 变体为什么返回 `true`

**这一段只能从注释里推**：**「删一个词时、那个集合不是当时就算的」**——**于是若没有映射可查，这份数据里的一篇文档「不能排除在删除之外」——**于是保守地全部算删。** **这条是「宁可多删」的一种保守。


那个 `reverse()` 的一句注释是全页最短的一处解释——**它只说「下面要弹出元素、所以先反过来」**。

**`is_deleted` 里那个 `doc_id as usize`**——**把无符号整数当下标、于是没有符号转换的检查。**
## 一次操作里数据怎么变

**一条迭代** `(1..5).flat_map_with_buffer(|val, buf| buf.extend(0..val))`：

第一次 `next`：`buffer` 空 → 填 `0..1` → 反转 → `pop` 得 `0`（空后又是空）。再 `next`：缓冲空 → 取上游 `2` → 填 `0,1` → 反转成 `1,0` → `pop` 得 `0`。再 `next`：缓冲非空 → `pop` 得 `1`。**结果 `0, 0, 1, 0, 1, 2, ...`——与测试断言一致。

**一条「中间推零个」**：`[2, 0, 0, 3]` → 填 0 的那两个上游元素之后缓冲仍空 → `while` 继续 → 取到 `3` 才填进三样。**结果 `[0, 1, 0, 1, 2]`——与第三条测试一致。**

**一条判定**：`WithMap(&[5, 1, 0, 4, 3])`、`delete_opstamp = 2`：**doc 0 的 5 → 否；doc 1 的 1 → 删；doc 2 的 0 → 删；doc 3 的 4 → 否；doc 4 的 3 → 否。** **于是被删的是 doc 1 与 2。** **注意那串时间戳不是递增的（5,1,0,4,3）——印证了注释里「不一定是递增的」。**

**一条 `None` 的判定**：`DocToOpstampMapping::None.is_deleted(1, 0)` → `true`；`is_deleted(1, 2)` → `true`。**永远 `true`。**


第六条是「`buffer` 的容量在两次填之间保留」：**`pop` 只减长度、不缩容量**——**于是下一批填进去时若不超过已有容量、不会再分配。** `Vec` 的这条性质正是「复用」的由来。

第七条是「批比上批大」：**容量不够时会扩容**——**扩容是一次新分配加拷贝**——**本页只按 `Vec` 的语义说这一点。**

第八条是「回调借了那个缓冲区做什么都行」：**它能清空、能只推一样、能推很多**——**于是「展开」的规则完全由回调定。**

第九条是「回调里对缓冲区调 `resize` 之类」：**只是改了同一个向量**——**于是下次 `while` 的 `is_empty` 看的是最终长度。**

第十条是「连续两次取上游都返回 `None` 」：**第一次 `?` 就返回了**——**于是只一次结束。**

第十一条是「`DocToOpstampMapping` 被克隆」：**它派生了 `Clone`**——**于是那份借来的切片能被多个地方共用。**

第十二条是「`doc_id` 超出那份切片的长度」：**直接索引会越界**——**而这条函数没有检查。** **于是调用方要保证那个数组覆盖所有文档号。**

第十三条是「一份 `DocToOpstampMapping` 的两条分支各被调到」：**有映射那条取一次数组、没有那条不取**——**于是「没有映射」时没有下标越界的风险。**

第十四条是「`is_deleted` 对同一个 `doc_id` 传两个不同的 `delete_opstamp`」：**可能一个判真、一个判假**——**于是「删不删」不是文档的属性、是「哪个删除」决定的。**

第十五条是「同一个迭代器被 `.collect()`」：**它会反复调 `next` 直到 `None`**——**于是那四步被走多遍、每遍缓冲区复用。**

第十六条是「一条 `doc_id` 的 `is_deleted` 被调两次」：**纯函数、两次同答案**。

第十七条是「一份 `DocToOpstampMapping` 从 `WithMap` 被换成 `None`」：**变了变体、答案也变**——**于是两者「行为是否相同」取决于那串整数。**
## 关键取舍

- **复用缓冲区而不是每次新建迭代器。** 少分配；代价是要维护一个可变状态与倒转。
- **尾部弹出 O(1)。** 弹得快；代价是每批一次倒转。
- **回调 `Fn` 而不是 `FnMut`。** 简单；代价是回调不能改外部状态。
- **回调 `&mut Vec<T>`、不返回。** 一排就填；代价是「填什么」全靠回调写进那个向量。
- **`while` 而不是 `if`。** 回调推零个不终止；代价是多一层循环（同为空时）。
- **`is_deleted` 用严格小于。** 「等于删除时间戳」不算被删；代价是这个边界很容易记错。
- **`None` 变体一律返回 `true`。** 保守；代价是「没有映射」时每篇都被判删。
- **借来的切片。** 零拷贝；代价是要管生命周期。
- **`doc_id` 当下标。** 直接；代价是「数组长度必须覆盖所有文档号」。


九条取舍的共同背景是**它们都在「索引写入」的热路径上**：一次少分配、一次少比较都有意义。
## 边界与常见误解

- **`reverse()` 是必须的。** 少了它弹出的次序是反的。
- **回调推零个不会终止迭代。** `while` 让它继续。
- **`None` 变体返回 `true`。** 不是「未知」。
- **`is_deleted` 比的是严格小于。** `doc_opstamp == delete_opstamp` 不算被删。
- **那个映射不一定是递增的。** 文档可能被按 fast field 排过。
- **`flat_map_with_buffer` 是扩展 trait 提供的。** 有 `#[allow(dead_code)]`。
- **`doc_id` 当数组下标。** `as usize` 直接索引。

- **`pop` 只减长度、不缩容量。** 这是复用的由来。
- **批更大时会扩容。** 那次会重新分配。
- **回调能对缓冲区做任何事。** 展开规则由它定。
- **`while` 看的是最终长度。** 回调改完才算。
- **上游返回 `None` 就整体结束。** 那个 `?`。
- **枚举可克隆。** 那张借来的切片被多处共用。
- **`doc_id` 越界没有检查。** 调用方要保证。
- **`None` 那条不取数组。** 无越界风险。
- **`delete_opstamp` 是参数。** 不是状态。
- **切片的元素是整数。** 不展开位宽。
- **同一个文档对不同删除可能答案不同。** 取决于那个 opstamp。
- **`collect` 反复调 `next`。** 四步走多遍。
- **缓冲区每遍复用。** 不新建。
- **`is_deleted` 是纯函数。** 同输入同输出。
- **两份结构里只有一枚有可变状态。** 缓冲区。
- **换变体即换答案。** 取决于那串整数。
- **两枚各自只一处关键。** 倒转与严格小于。
- **两者结果一样、分配不一样。** 这是这个迭代器的意义。
- **一者「去做」一者「去问」。** 展开 vs 判定。
## 源码落点

- [`FlatMapWithBuffer` 的三个字段](/D:/opensource-repos/search/tantivy/src/indexer/flat_map_with_buffer.rs#L1-L5)：`buffer: Vec<T>`、`fill_buffer: F`、`underlying_it: Iter`。
- [`next` 的四步（含 `reverse()`）](/D:/opensource-repos/search/tantivy/src/indexer/flat_map_with_buffer.rs#L7-L20)：`while self.buffer.is_empty()`、`self.underlying_it.next()?`、`(self.fill_buffer)(...)`、`self.buffer.reverse()`、`self.buffer.pop()`、那句 `We will pop elements, so we reverse the buffer first.`。
- [`FlatMapWithBufferIter` 与 blanket 实现](/D:/opensource-repos/search/tantivy/src/indexer/flat_map_with_buffer.rs#L22-L40)：`#[allow(dead_code)]`、`Fn(Self::Item, &mut Vec<T>)`、`impl<T: ?Sized> FlatMapWithBufferIter for T where T: Iterator {}`。
- [三条测试各钉什么](/D:/opensource-repos/search/tantivy/src/indexer/flat_map_with_buffer.rs#L44-L70)：`test_flat_map_with_buffer_empty`、`test_flat_map_with_buffer_simple`（`1..5` → `[0, 0, 1, 0, 1, 2, 0, 1, 2, 3]`）、`test_flat_map_filling_no_elements_does_not_stop_iterator`（`[2, 0, 0, 3]` → `[0, 1, 0, 1, 2]`）。
- [`DocToOpstampMapping` 的两变体与注释](/D:/opensource-repos/search/tantivy/src/indexer/doc_opstamp_mapping.rs#L1-L28)：那段「这段对应关系不一定是递增的」、`WithMap(&'a [Opstamp])`、`None`。
- [`is_deleted` 的两条分支](/D:/opensource-repos/search/tantivy/src/indexer/doc_opstamp_mapping.rs#L29-L38)：`doc_opstamp < delete_opstamp`、`Self::None => true`。
- [两条测试各自钉什么](/D:/opensource-repos/search/tantivy/src/indexer/doc_opstamp_mapping.rs#L42-L62)：`None` 恒真那条、与 `&[5, 1, 0, 4, 3]` 对照 `delete_opstamp = 2` 那条。

## 参考

- [Tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`src/indexer/flat_map_with_buffer.rs` 与 `src/indexer/doc_opstamp_mapping.rs`，本页所有符号的出处。
- [`Iterator::flat_map` 文档](https://doc.rust-lang.org/std/iter/trait.Iterator.html#method.flat_map)：本页只用它对照「标准库的那个每展开一次建一个新迭代器」这个背景。

## 与主核 / AI 的关系

这是两个小工具：一个复用缓冲区、并靠一次倒转保住顺序的 `flat_map`；一个把「文档号」映到「写入时间戳」、用来判断「是否在删除之前写入」的映射。需要记住的三条边界是——`reverse()` 不能去掉（否则顺序反）、回调推零个不会终止迭代、以及 `None` 变体一律判「已删」。把第三条当成「不知道」，会在没有映射的那条路径上把本不该删的文档留下来。
