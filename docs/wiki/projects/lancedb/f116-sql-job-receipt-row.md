---
project: lancedb
feature: sql-job-receipt-row
title: "一条 SQL 任务提交的回执行：一个包着 RecordBatch 的类型、一个「读完整个流再数恰好一行」的静态读法、一个按列名取的助手、以及 job_id 的五种情形（缺列、空串、被置空、带空白、正常）"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/remote/sql/receipt.rs
    symbols: [ReceiptRow, read, column, job_id, RecordBatch, Array, ArrayRef, Query, StringArray, TryStreamExt, Error, Result, reader, try_next, num_rows, saturating_add, column_by_name, as_any, downcast_ref, is_null, value, trim]
---

# 一条 SQL 任务提交的回执行：一个包着 RecordBatch 的类型、一个「读完整个流再数恰好一行」的静态读法、一个按列名取的助手、以及 job_id 的五种情形（缺列、空串、被置空、带空白、正常）

## 先讲个场景

往服务端提交一个 SQL 任务——**它可能回一个「回执」**：里面填着那个任务的 `job_id`。**于是本地要能从那堆返回的行里认出「这确实是一张回执」。**

**而「不是恰好一行」这件事要小心**——**空批、零行、多行都不能当成一张回执。**


第二层麻烦是**「回来的行里有没有那个 id」**：缺列、空串、被置空、带空白，四种都不是「有」。

**一句话：读一批、认一行。**

**下面分两段来看。**

**一句结束：一个批就是一个回执，也只有恰好一行才算数。**


提交一个 SQL 任务之后，服务端可能回一条回执，里面填着它的任务编号。


这一节只看一件事：怎么认出那一行。


于是本地要有一个助手，能从返回的这些行里面认出一张回执，而且只认那一行。这一个就是本页要讲的类型。

**下面分三节来看：先看字段，再看读法，再看那几种空。**
## 一句话职责

`ReceiptRow(RecordBatch)` 是 `pub(in crate::remote)` 的一个元组结构体，包着**一个**批次。三个方法：`read(&Query)`（异步静态方法、把流读完、只留「恰好一行」的那批）、`column(&str)`（按列名取那个 `ArrayRef`）、`job_id()`（从那一行里把 `job_id` 当字符串取出来、分五种情形）。**它只在 `crate::remote` 里可见。**

## 机制是什么

### `read`：先把流读完、再按「恰好一行」决定

```
pub(in crate::remote) async fn read(query: &Query) -> Result<Option<Self>> {
    let mut reader = query.reader().await?;
    let mut receipt = None;
    let mut rows = 0usize;
    while let Some(batch) = reader.try_next().await? {
        rows = rows.saturating_add(batch.num_rows());
        if rows == 1 && batch.num_rows() == 1 {
            receipt = Some(Self(batch));
        }
    }
    Ok(receipt.filter(|_| rows == 1))
}
```

**三样状态**：**`reader`（那个流）、`receipt`（候选）、`rows`（累计行数）。**

**每读来一批**：**先把「这批的行数」加到累计上（用 `saturating_add`）**；**然后若「累计恰好是 1」且「这一批也是一行」**——**把这一批记成候选。**

**读完整个 `while let Some(batch)`**——**于是不会「读到一批就返回」**：**它要扫到流结束。**

**最后 `receipt.filter(|_| rows == 1)`**——**只有「总行数恰为一」才留下那个候选。**

**于是「恰好一行」这个结论是三层保证的**：**候选只在 `rows == 1 && batch.num_rows() == 1` 时被设**；**若之后又来了非空的一批、`rows` 变大、`receipt.filter` 会让它变 `None`**；**而 `saturating_add` 让「行数很大」也不会溢出回绕。** **于是「零行、空批、多行」都不给回执。**

**「`saturating_add`」那条要紧**：**若用普通加法、一个极大行数可能回绕成 1、被误当成「恰好一行」。**

### 一个「为什么在批里就记候选」

**因为一个批可能含多行、也可能恰好一行**——**若 `batch.num_rows() == 1` 且累计正好 1、那一批就是那唯一一行**——**于是可以直接留着那个批、不用再拼。** **而若后来还有别的行、最终 `filter` 会把它丢掉。**

### `column`：按列名取

```
pub(in crate::remote) fn column(&self, name: &str) -> Option<&ArrayRef> {
    self.0.column_by_name(name)
}
```

**一个薄包装**——**`RecordBatch::column_by_name` 找不到就给 `None`**——**于是「没这一列」由 `Option` 表示、不抛异常。**

### `job_id`：五种情形

```
let Some(column) = self.column("job_id") else { return Ok(None); };
let ids = column.as_any().downcast_ref::<StringArray>().ok_or_else(|| ...)?;
if ids.is_null(0) { return Err(...); }
let id = ids.value(0);
if id.is_empty() { Ok(None) } else if id.trim().is_empty() { Err(...) } else { Ok(Some(id)) }
```

**按顺序**：

| 情形 | 结果 |
|---|---|
| 没有那一列 | `Ok(None)` |
| 有列、但不是字符串类型 | `Err`（「is not UTF-8」） |
| 那一格是空值 | `Err`（「contains a null job_id」） |
| 那个串是空串 | `Ok(None)` |
| 那个串全是空白 | `Err`（「contains a blank job_id」） |
| 正常 | `Ok(Some(id))` |

**「没有这一列」与「空串」都给 `Ok(None)`**——**注释说：「缺失的列或空串可以代表一次完成了的空操作」**——**而「由每个命令自己决定它的回执允不允许这种结果」。**

**「被置空」与「带空白」都是错误**——**于是「没有 id」能逃掉、而「坏的 id」不能。** **那条注释也明说：**「An absent column or an empty string can represent a completed no-op.」

**那个「不是字符串」那条**——**`downcast_ref::<StringArray>()` 失败就是那个错误**——**错误信息写「job_id is not UTF-8」**。 **于是类型不对与编码不对被同一句说。**

<figure class="wiki-viz" data-viz="lancedb-f116-receipt-read-single-row" data-kind="flow-chart" data-title="读一批 SQL 返回的行：恰好一行才算回执"></figure>

<figure class="wiki-viz" data-viz="lancedb-f116-receipt-job-id-cases" data-kind="matrix-grid" data-title="job_id 的五种情形：两种空、三种错"></figure>

### 那个 `saturating_add` 的意义

**它把「累计 + 一批的行数」限制在 `usize::MAX`。** **于是「极大」不会变回 0 或 1。** **这条对那些「返回了很多行」的查询、对「被误认成单行」是必要的保护。**

### 「读满整个流」与「不读满」

**为什么不在一开始就返回？**——**因为「后面还有没有行」决定这是不是「恰好一行」。** **于是必须把流耗尽。**


把这两层放在一起看，这一页的主题是**「从一批行里认出一张回执」**。

**那个 `column` 收的是 `&str`**——**于是「按列名」。**

**那个 `ok_or_else` 收的是个闭包**——**于是错误信息在那时才拼。**

**那个 `job_id` 的返回值里 `&str` 的生命周期跟着 `&self`**——**于是它指着那个批。**

**那个 `Error::Runtime` 里 `message` 是个 `String`**——**于是用 `.into()` 把字面量变串。**

**那个 `read` 读的过程中不改那个批**——**于是它是一份只读视图。**

**那个 `job_id` 的第一条是 `let Some(column) = ... else`**——**于是使用了 let-else 的写法。**

**那个 `ArrayRef` 是 `Arc<dyn Array>` 一类的引用**——**于是取列时拿的是一个共享引用。**

**那个 `Read` 是一个关联函数（静态方法）**——**于是调用要带类型名。**
## 数据结构长什么样

### `ReceiptRow` 只是一个 `RecordBatch`

```
pub(in crate::remote) struct ReceiptRow(RecordBatch);
```

**一个元组结构体、字段是私有的。** **于是「回执行」就是「那一批」。** **而「只有一行」这件事不是类型保证、是 `read` 的约定。**

### 那个 `RecordBatch` 是什么

**它是 `arrow_array` 里的「一批列式数据」**——**于是 `ReceiptRow` 就是一个「恰好一行」的批。** **想取一列：`self.0.column_by_name`；想取那一格：`ids.value(0)`。**

### 三个方法的可见性

**都是 `pub(in crate::remote)`**——**于是这个类型只在 `remote` 模块里被用。** **而它不是公开 API。**

### 那个 `job_id` 返回 `Option<&str>`

**一个借出来的 `&str`**——**于是它指着那个批里的那一格。** **而 `ids` 是那个列的一个 `StringArray` 视图。**


### 一个批恰好一行

**回执行那个 `RecordBatch` 只有一行**——**于是「取第一行」就是「取唯一那一行」。** **于是那个 `ids.value(0)` 的下标零是有意义的。**

### 那个 `RecordBatch` 的来历

**它来自 `arrow_array`**——**于是它是列式的、可以按列名查。** **于是「回执」就是「一个有一行的列式批」。**

### 三个方法都 `pub(in crate::remote)`

**于是它们在这个 crate 的 `remote` 里能被调和。** **外面（别的 crate）看不到它。**

**一个包着批的结构、一个借出切片的方法。**

**一个批、一个借列的方法。**

**一个批、一个借出的字符串视图。**

**一个只有一行的批。**

**一个回执、三种方法。**

**三方法里两个带 `Option`。**

**一个批，三种读法。**

**回执就一个批，没有别的字段。**


回执的形状很简单，一个包住一批列式数据的元组，加上三个从它取东西的方法，仅此而已。


那时没有别的字段，只有一个批。


这节只说三件事：一个批、一个借列法、一个借串法。


三个方法都不长，一个读、一个取列、一个取号。


先说结论：回执不过就是那一批列式数据，取号也只会看其中的字符串数组。


那个读法收一个查询、返回一个「多少行」的结论，用的是两样：累计与候选。


三个方法都不长，分别读一个流、取一列、取一个号，各干各的、互不牵扯。


而那个批里的每一列都有类型，取号只看其中的字符串数组。


再补一点：那个类型是可调试打印的，它的三方法都只在 crate 内而不是公开。


那个批一旦离开 read 就再没有别的东西，它带着那一行、也带着那几列，除此之外什么也没有。

**一个批、三个助手。**
## 怎么实现的

### 为什么返回 `Result<Option<Self>>`

**两种「没有」与「错误」是分开的**：**`Ok(None)` 是「读了、但不是恰好一行」；`Err` 是「读流本身出错」。** **于是调用方能区分「没回执」与「读失败」。**

### 为什么 `job_id` 用 `ok_or_else`

**`downcast_ref` 返回 `Option`**——**`ok_or_else` 把 `None` 变成那个 `Error::Runtime` 错误。** **于是「类型不对」不是 `None`、是错。**

### 那个 `trim()` 判

**`id.is_empty()` 与 `id.trim().is_empty()` 是两条**——**先判「全空」、再判「全空白」。** **于是「全是空格的那种串」被抓成错、而「空串」放行。**

### 那个错误信息里的几种字

**三种 `Error::Runtime`**：**「not UTF-8」**（类型）、**「contains a null job_id」**（空值）、**「contains a blank job_id」**（空白）。 **于是「外面看错误消息」能知道是哪一种。**

### 本页不展开的

**`Query::reader()` 返回什么类型的流、以及 `Error` 的定义**——**本页没读。** **也没读 `read` 的调用方（谁在读这张回执）。**


**整个文件就一个类型、三个方法**——**于是篇幅很短。**

**那个 `job_id` 的错误都用 `Error::Runtime`**——**于是是同一类错误。**

**那条 `saturating_add` 在加之前看的是「这一批有多少行」**——**于是「一行也不加」的批不改计数。**

**那个 `downcast_ref` 要的是 `StringArray`**——**于是那一列必须是字符串数组。**

**那个 `saturating_add` 的输入是 `batch.num_rows()`**——**于是「这一批有多少行」就是那个输入。**

**那个 `read` 的错误经 `?` 传上去**——**于是调用方能接。**

**那个 `column` 返回的是 `Option<&ArrayRef>`**——**于是是借用、不是拷贝。**

**那个 `column` 与 `job_id` 都收 `&self`**——**于是只读。**
## 一次操作里数据怎么变

**服务端回两批、第一批 0 行、第二批 1 行**：`rows` 先 0（`saturating_add(0)`）→ 再 1；第二批 `rows == 1 && num_rows == 1` → 记候选。**读完 → `filter` 留下它 → `Ok(Some(ReceiptRow(batch2)))`。**

**服务端回两批、各 1 行**：第一批候选设上、`rows = 1`；第二批 `rows = 2`、`num_rows = 1`、不记；**结束 → `rows == 2` → `filter` 给 `None`。** **于是「多行」不给回执。**

**服务端回一批 0 行**：`rows` 0、不记候选 → 结束 `None`。

**回一批 3 行**：`rows = 3` → 不记 → `None`。

**`job_id()` 在一个没有 `job_id` 列的回执上**：`column` 给 `None` → `Ok(None)`。**有一列为空串** → `Ok(None)`。**有一列全是空格** → `Err("… blank job_id")`。**那一格为空值** → `Err("… null job_id")`。**那一列不是字符串** → `Err("… is not UTF-8")`。


**再看一个「流读着读着出错」**：**`reader.try_next().await?` 把错误传出去**——**于是整个 `read` 返 `Err`、没有回执。** **这与「读完了、但不是恰好一行」的 `Ok(None)` 不同。**

**一个细节：那个 `while let Some(batch)`**——**`None` 表示流结束**——**于是读完即可。**

**再看「一个空列名」**：**`column("")` 会去查一个空名字的列**——**本页不推断结果。**

**一个细节是那个 `rows` 是 `usize`**——**它用 `saturating_add`、于是不会溢出。**

**再看「一个流只回一批、里面恰好一行」**：**这一种会成功**——**`rows` 为 1、候选就是这批**。

**而「一批恰好一行、后头还来一批 0 行」**：**候选仍在、但 `rows` 仍为 1——**于是仍算「恰好一行」。**

**再看「一列 `job_id` 有值、但那个值带前后空白」**：**`trim().is_empty()` 为假**——**于是 `Ok(Some(id))`**——**空白只在「全是空白」时才判错。**

**一个细节是 `trim` 只判「是不是全空白」**——**它不把那个串裁了。**

**再看「那一格是个空值」**：**`is_null(0)` 为真 → `Err`**——**于是它没落到「空串」那条。**

**一个细节是 `is_null` 那个检查在 `value` 之前**——**于是先拦空值、再取值。**

**再看「那个列是数字类型」**：**`downcast_ref::<StringArray>()` 得 `None`** → `Err`——**于是「有 `job_id`、但它不是串」会被抓到。**

**一个细节是前一个 `column_by_name`**——**它是按名字找、不管类型。**

**再看「那个 `reader` 是空的流」**：**`try_next` 直接给 `None`** → `rows` 0 → 返回 `Ok(None)`——**于是「一条都没回」也是空。**

**一个细节是那个 `while let Some`**——**它是「成功且有批」；`Err` 会经 `?` 出去。**

**再看「一个 `ReceiptRow` 被 `column("job_id")` 再取一次」**：**它直接查那个批**——**于是「读一列」与「读 id」不互相影响。**

**一个细节是 `job_id` 总是查那个名「job_id」**——**名字写死在方法里。**

**再看「`column("job_id")` 返回一个有 3 行的列」**：**本页只按「回执恰好一行」说**——**于是那个下标零总是那一行。**
## 关键取舍

- **回执是「一个批」而不是「一个 `String`」**。还能取别的列；代价是「恰好一行」靠约定不靠类型。
- **`read` 读完整个流。** 才敢说「恰好一行」；代价是「要等流结束」。
- **`saturating_add` 计数。** 不会回绕成 1；代价是「极大时停在一个大数」。
- **先记候选、最后 `filter`。** 不拼行；代价是「候选可能被丢弃」。
- **零行、多行都变 `None`。** 调用方分不出是哪一种；代价是「诊断信息少了」。
- **缺列与空串都是 `None`。** 允许「没事可做」这种回执；代价是「两种没有」也分不开。
- **被置空与带空白是错。** 坏 id 不放过；代价是「空白串不是「没有」。
- **`column` 与 `job_id` 都不是公开 API。** 只在 `remote` 里用；代价是「别处想要得另写」。
- **`job_id` 借出 `&str`。** 不拷贝；代价是「指向那个批」。


九条取舍的共同背景是**一个「只认恰好一行」的回执解析**。

**那个 `read` 是 `async` 的**——**于是它要 await。**

**那个 `Result<Option<Self>>` 的两层**——**一层是「流读错没有」、一层是「有没有恰好一行」的。**

**整个类型只有一个字段**——**于是它真的很薄。**
## 边界与常见误解

- **零行与多行都是 `Ok(None)`。** 分不出。
- **缺列与空串都是 `Ok(None)`。** 「没事可做」。
- **被置空与「全是空白」是 `Err`。** 不是「没有」。
- **那一列不是字符串类型也是 `Err`。** 消息写「not UTF-8」。
- **计数用 `saturating_add`。** 不会回绕成 1。
- **`read` 要读完流。** 不是读一批就返回。
- **类型只在 `remote` 里可见。** `pub(in crate::remote)`。

- **读流出错给 `Err`。** 不是 `Ok(None)`。
- **`value(0)` 那次取下标零。** 因为恰好一行。
- **那个行数是 `usize`。** 用饱和加。
- **空列名本页不推断。** 只看名字查列。
- **最后跟一个空批、仍算恰好一行。** 空批没行。
- **「一批恰好一行」会成功。** 是那种标准情形。
- **带前后空白的 id 仍是 `Some`。** `trim` 只判全空白。
- **`trim` 不裁串。** 返回的是原样。
- **空值在取值前被拦。** `is_null` 先。
- **被置空也算错、不当「空串」。** 两条分开。
- **数字类型的 `job_id` 会报错。** 只认字符串数组。
- **`column_by_name` 不管类型。** 只按名字找。
- **空流给 `Ok(None)`。** 一条都没回。
- **`Err` 会经 `?` 出去。** 不进 `while` 的循环体。
- **`job_id` 总查那个名。** 名字写死。
- **读列与读 id 互不干扰。** 各自查。
- **`value(0)` 依赖「恰好一行」。** 不是随便一个批。

- **`read` 是异步的。** 调用它要 await 一下。


- **读列与读 id 各查各的。** 互不干扰。

- **`job_id` 的名写死。** 固定查那一列。
## 源码落点

- [`ReceiptRow` 的声明（`pub(in crate::remote)` 的元组结构体）](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/sql/receipt.rs#L11-L12)：`pub(in crate::remote) struct ReceiptRow(RecordBatch);`。
- [`read` 的三个状态与 `while let Some(batch)`](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/sql/receipt.rs#L15-L28)：`let mut reader = query.reader().await?;`、`let mut receipt = None; let mut rows = 0usize;`、`while let Some(batch) = reader.try_next().await?`。
- [`saturating_add` 与「恰好一行才记候选」](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/sql/receipt.rs#L19-L24)：`rows = rows.saturating_add(batch.num_rows()); if rows == 1 && batch.num_rows() == 1 { receipt = Some(Self(batch)); }`。
- [最后的 `filter`（不是恰好一行就是 `None`）](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/sql/receipt.rs#L25-L28)：`Ok(receipt.filter(|_| rows == 1))`。
- [`column` 是 `column_by_name` 的薄包装](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/sql/receipt.rs#L30-L32)：`pub(in crate::remote) fn column(&self, name: &str) -> Option<&ArrayRef> { self.0.column_by_name(name) }`。
- [`job_id` 的缺列分支与前一句注释](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/sql/receipt.rs#L34-L39)：`let Some(column) = self.column("job_id") else { return Ok(None); };`、`An absent column or an empty string can represent a completed no-op`。
- [`downcast_ref` 失败给「is not UTF-8」](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/sql/receipt.rs#L39-L46)：`column.as_any().downcast_ref::<StringArray>().ok_or_else(...)`、`"SQL job receipt job_id is not UTF-8"`。
- [`is_null(0)` 给「contains a null job_id」](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/sql/receipt.rs#L47-L51)：`if ids.is_null(0) { return Err(Error::Runtime { message: "SQL job receipt contains a null job_id".into() }); }`。
- [`空串给 `None`、空白给错、否则 `Some`](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/sql/receipt.rs#L52-L60)：`if id.is_empty() { Ok(None) } else if id.trim().is_empty() { Err(... contains a blank job_id ...) } else { Ok(Some(id)) }`。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/remote/sql/receipt.rs`，本页所有符号的出处。
- [`TryStreamExt` 文档](https://docs.rs/futures/latest/futures/stream/trait.TryStreamExt.html)：本页用它确认「`try_next` 把「下一项或结束或错误」压成 `Result<Option<…>>`」这条语义。

## 与主核 / AI 的关系

这一页是一个「SQL 任务回执」的小类型：`read` 把流读完、只承认恰好一行；`job_id` 从那一行里按列名取出一个字符串。需要记住的三条边界是——零行与多行都给 `Ok(None)`（分不出）、缺列与空串也给 `Ok(None)` 而「空值」「空白」「类型不对」都是 `Err`、以及计数用 `saturating_add` 防止回绕成 1。把「被置空」与「空串」当成一回事，会在一个带空值的回执上以为「没事可做」。
