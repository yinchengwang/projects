---
project: lancedb
feature: ipc-dictionary-compaction-cut-rules
title: "上传前把字典压实：先丢未被引用的字典值、再按切片大小量尺、最后按行对半切——三步顺序不能颠倒"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/remote/util.rs
    symbols: [has_dictionary, has_list_view, take_dictionary_rows, compact_list_view, compact_dictionary_data, compact_batch_dictionaries, split_batch, IPC_BATCH_BYTES, MAX_CREATE_BYTES, create_body, stream_as_ipc, parse_server_version]
---

# 上传前把字典压实：先丢未被引用的字典值、再按切片大小量尺、最后按行对半切——三步顺序不能颠倒

## 先讲个场景

把一批 `RecordBatch` 编码成 Arrow IPC 流上传时，有两件事同时要管：**字节数不能超过单次请求的预算**，以及**编码出来的字节不能携带大量无用的字典值**。

第二件事的成因很具体。Arrow 的字典数组是一对「泛化索引 + 字典值表」，游程切片（row slice）与 `take` 只改索引、**字典值表原样保留**。于是「从一张有一万个不同取值的字典里切出十行」之后，那十行仍然**指向整张一万项的字典值表**，而 IPC 序列化会把整张表写出去。

更麻烦的是：结构体（`Struct`）与定长列表的**有效性位图不遮蔽子槽**——只看祖先的空值标记，会误判某些子槽「没被引用」，而它们其实还需要。

这段代码就是处理这两件事的地方：**先压实，再量尺，再切**。


还有第三件事：**上传请求的原子性**。一次 create 请求若发到一半才发现超预算，回头截断是不可靠的——读端会把截断的 IPC 流当成正常结束。于是「先攒够再发」成为唯一能保证「要么全成、要么全败」的做法。
## 一句话职责

`compact_batch_dictionaries(batch)` 把每一列里嵌套的字典压实（丢掉未被引用的字典值）而不改 schema；`split_batch(batch, max_bytes)` 返回一个惰性迭代器：每取一个批次就先压实、再量「切片占用内存」、超过预算且行数大于一就按行对半切、把两半压回队列继续。`stream_as_ipc(data)` 把它们接进 IPC 写入器的流出管道。

## 机制是什么

### 字典压实用的是「先选子行、再递归」

普通做法是直接 `garbage_collect_any_dictionary`——但它只处理顶层的字典。这段代码先做一步更基础的事：**把「选中哪些子行」这件事用代理数组做出来**。

`take_dictionary_rows(array, indices)` 的思路是：

1. 若整棵树里没有 `ListView`，直接 `take`（普通的 take 已经足够）；
2. 否则**造一个「代理数组」**——它的类型与原子数组同构，但把每个子槽的类型换成 `UInt64`，并把子槽的内容填成 `0..child.len()` 的序号；
3. 对这个代理做一次 `take`，就得到「每个保留的子槽该取哪一行」的序号；
4. 再拿这些序号**递归地**对真实子数组做同样的处理。

**代理数组这一步是本段最巧的地方。** 它把一个「结构上的选择问题」变成一个「已经存在的算子问题」——`take` 本来就会处理嵌套，于是不必手写「按偏移遍历所有分支」的代码。

而 `compact_list_view` 处理的是 `ListView` 的特殊情况：`ListView` 的每个元素是 `(offset, size)` 而**不是连续递增的偏移**，所以它不能像普通 `List` 那样只靠一层 `take` 归约。实现分三步：

1. 收集所有非空且 `size != 0` 行的 `(start, start+size)` 区间，**排序**；
2. 把它们**合并成不相交的并集**——`if let Some(last) = union.last_mut().filter(|last| start <= last.1)` 这个条件判「与上一段相交或相邻」，相交时把终点抬高、并记下这段的**新增长度**；
3. 按行重算 `offsets`/`sizes`，用 `union.partition_point(|r| r.0 <= start) - 1` 找到该行所属的并集段，算出新的偏移 `range.2 + start - range.0`。

注释里有两句关键说明：**「Removing gaps cannot increase a valid original offset」**（删掉空隙不会让合法偏移变大，于是类型转换 `O::from_usize(...).unwrap()` 必然成功），以及**「Each child position is selected once, even for unsorted, overlapping views」**（合并成并集之后每个子位置只被选一次，所以即使原始视图乱序、重叠也不会有重复选取）。

<figure class="wiki-viz" data-viz="lancedb-f100-split-batch-three-steps" data-kind="flow-chart" data-title="压实、量尺、对半切三步"></figure>

### 三步顺序不能颠倒

`split_batch` 的注释把顺序的理由写成了三句：

- **「Compact each dictionary before measuring or splitting it so descendants never repeatedly scan or encode the full source dictionary.」** ——先压实再量，否则每次量到的都是「带着整张原字典」的大小，于是**一个本来能过的批次会因为虚高的尺码被切**，而且每一层的后代都会重复扫一遍整张字典；
- **「Yield slices on demand so compacted dictionary copies are not all retained.」** ——按需产出，否则压实后的副本会全部留在内存里，等于把「省内存」换成了「多占内存」；
- 以及那句关于顺序的直接陈述：「Compact each dictionary before measuring or splitting it」。

第二条用 `std::iter::from_fn` 配一个 `pending: Vec<RecordBatch>` 实现：每次调用弹一个批次，压实、量尺；超了就**把后半与前一半依次压回**（先压后半、再压前半）——于是栈顶是前半，**前半先被处理**，输出顺序得以保持。

**输出顺序保持**这一条不在注释里但很重要：IPC 流是有序的，切分若打乱行序，下游就拿到错的行。

看错误路径：压实失败时 `pending.clear()` 再返回那个错误——**清空队列意味着后续不再尝试**，这条选择让「一个坏批次之后不会继续产出好批次」。


三个机制合起来是「让字节数成为一个可信的量」：压实让它变小、量尺让它可测、对半切让它有界。**任何一步缺失，后一步的前提就不成立。**
## 数据结构长什么样

### 三个常量定义预算阶梯

| 常量 | 值 | 用在哪 |
|---|---|---|
| `IPC_BATCH_BYTES` | 8 MiB | 单个 IPC 批次的上限，`split_batch` 与多片上传都用它 |
| `MAX_CREATE_BYTES` | 256 MiB | 单次 create 请求的整包预算 |
| `WRITE_BUF_SIZE` | 4096 | IPC 写入器的初始缓冲容量（局部常量） |

**8 MiB 与 256 MiB 的关系是 32:1**——一个 create 请求最多容纳 32 个满额批次。这条阶梯让「批次切分」与「整包预算」两件事用同一个单位表达，不必各自维护一套阈值。

`MAX_CREATE_BYTES` 的用途在 `create_body` 里：它**先把整个流落到一个临时文件、边写边累计字节**，一旦超过 256 MiB 就返回 `InvalidInput` 并给出一条可操作的指引（「先用 schema 建表，再用 add 上传」）。

为什么必须「先落盘再发」而不是流式直发？注释解释得很清楚：**「A truncated IPC stream can be accepted as EOF by Arrow readers, so failing a live request body after exceeding the budget cannot guarantee atomic failure.」** ——一段被截断的 IPC 流会被读端当成正常结束，于是「发到一半发现超预算就掐断」这条做法**不能保证失败**，反而可能让服务端收到半截数据当成完整的。落盘先算总账，才谈得上「要么全发、要么全不发」。

<figure class="wiki-viz" data-viz="lancedb-f100-compact-leaf-cases" data-kind="matrix-grid" data-title="四种容器类型各自的压实路径"></figure>


### 为什么压实要不改 schema

`compact_batch_dictionaries` 用 `try_new_with_options` 重建批次，**schema 原样传回**，并且显式设置 `with_row_count(Some(batch.num_rows()))`。

这条显式行数是必要的：`try_new` 默认会从列长度推断行数，但对**零列**或全空列的批次推断可能失败。既然压实不改变行数，就把它直接写出来，避免重建时因为推断规则而报错。

而「不改 schema」这条约束本身来自「压实是内部优化」这个定位：调用方拿到的列名、类型、可空性都不变，**唯一的差别是内部的缓冲更小**。若压实顺手改了 schema（比如把 `Utf8` 换成 `Utf8View` 之类），整条链路的下游都要跟着改。

`ServerVersion` 是这段代码里唯一与「服务端」有关的数据：`parse_server_version` 从响应头 `phalanx-version` 读出它，头缺失时返回默认版本，解析失败则转换成一个带请求 id 与状态码的 HTTP 错误。**「版本未知」被当成一个合法的默认值处理**，而不是错误——因为它只影响可选行为的分支。

批次本身不是一个结构体，而是 `RecordBatch`——一组 `ArrayRef` 加一个 `SchemaRef` 再加行数。这段代码的输入输出都是它，**压实与切分都不引入新的中间类型**，于是调用方看到的始终是同一个形状。

压实要处理的「引用」关系藏在 `ArrayData` 里：一个数组的 `child_data()` 给出它的子数组，而 `data_type()` 说明自己是什么容器。**这两条读法就是全部的结构知识**，两个检测函数与四种分派都建立在它们之上。
## 怎么实现的

### 压实只认四种容器，其余原样

`compact_dictionary_data` 按类型分派：

- `Dictionary` → `garbage_collect_any_dictionary`；
- `ListView` → `compact_list_view::<i32>`；
- `LargeListView` → `compact_list_view::<i64>`；
- `Utf8View` / `BinaryView` → 各自的 `.gc()`；
- 其他 → 原样返回。

注释说明了 `Utf8View` 与 `BinaryView` 为什么也要处理：**「Selecting dictionary values retains view backing buffers, which IPC otherwise serializes in full even when most views are unreferenced.」**——字符串视图与二进制视图背后是一块共享的大缓冲，选中少数值并不缩小这块缓冲，而 IPC 会把整块序列化出去。`.gc()` 把它压实。

**这四种类型是「引用式布局」的全部形态**：字典、两种视图列表、两种字符串/二进制视图。其余类型（整数、定长列表、结构体等）是「值内联」或「按子数组组合」，没有可压实的共享缓冲。

### `has_dictionary` 与 `has_list_view` 是两棵树的递归检测

```
fn has_dictionary(data: &ArrayData) -> bool {
    matches!(data.data_type(), DataType::Dictionary(_, _))
        || data.child_data().iter().any(has_dictionary)
}
```

两个函数形状一样：**自己是不是 + 任一子数据是不是**。于是「这列有没有可能藏着字典」只需一次递归判定，不必先试着压实再发现没有。

`compact_batch_dictionaries` 用它做短路：没有字典的列直接 `array.clone()`——**不复制数据，只克隆引用计数**。这条短路让「大部分列没有字典」的常见情形零成本。

### `stream_as_ipc` 把两个函数接进流出管道

`stream_as_ipc` 做了三件事：建一个带 LZ4 压缩的 `StreamWriter`、用 `flat_map` 把每个输入批次展开成「`split_batch` 的若干输出」、再用 `try_unfold` 把写入器的缓冲**每写一批就取走一次**（`std::mem::take(writer.get_mut())`）。

**每批取走一次缓冲，是这段的关键**：`StreamWriter` 的缓冲会累积，若一直不取，内存会随总量增长；`take` 把它换成一个空 `Vec`，于是流出的 `Bytes` 是「到目前为止写出的一切」而缓冲重新开始。

结束标记在最后一批之后 `writer.finish()` 才写——`try_unfold` 的状态里有一个 `finished` 布尔，保证 `finish` 只发生一次，之后返回 `None` 结束流。

## 一次操作里数据怎么变

设一个批次有 1000 行、其中一列是字典数组、字典值表有 5000 项，但这一千行只用到其中 200 项。批次原始大小约 40 MiB（大部分是字典值表）。

`split_batch(batch, 8 MiB)` 第一次取：弹批次 → `compact_batch_dictionaries` → 字典被压实成 200 项，批次变成约 3 MiB → 量尺 3 MiB ≤ 8 MiB → 直接返回整批。

**若没有压实这一步**，量到的是 40 MiB，于是会按行对半切成两个 20 MiB 的批次、每个仍超 8 MiB，再各自继续对半……最终切出几十个「小行数但大字典」的批次。**每一片都带着同一张 5000 项的字典值表**，总量反而更大。

现在设压实后仍有 20 MiB：切一刀，`middle = 500`，把 `[500..1000)` 与 `[0..500)` 依次压回队列。栈顶是 `[0..500)`，所以**先处理前半**——输出顺序是 `[0..500)`、`[500..1000)`，与原序一致。每个半边再各自压实（此时各自的字典可能更小）、再量、必要时再切。

再看 `ListView` 的压实：某列是 `ListView`，1000 行总计引用子数组的 20000 个位置，但合并后只有 3000 个不同位置。`compact_list_view` 收集 1000 个区间、排序、合并成若干个并集段，然后按行重算偏移，最后只 `take` 那 3000 个位置。**子数组从 20000 缩到 3000**，而每行的 `size` 不变。

若原始视图是乱序且重叠的（第 3 行引用 `[100..200)`、第 7 行引用 `[150..250)`），合并时两条会并进同一段 `[100..250)`，最终每行都落在这段里，**每个子位置只被选一次**。这条性质让「重叠视图」不会产生重复的 `take` 索引。

最后看 `create_body`：一个 300 MiB 的流被逐块写入临时文件，累计到 256 MiB 的那一刻返回 `InvalidInput`，**文件被丢弃、请求从未发出**。若改成流式直发，此时服务端已经收到了 256 MiB 的半截 IPC 流，而 Arrow 读端会把「半截」当成完整的 EOF。**「要么全发、要么全不发」这条原子性只靠落盘先算总账才能保证。**


第六个场景是「压实后仍超预算且只有一行」：`batch.num_rows() > 1` 为假，于是不切，整批返回。**这意味着单行批次可能远大于 `max_bytes`**——它会被直接送进 IPC 写入器。这条选择避免了「一行永远切不开」的死循环，代价是预算对大行不成立。

而 `create_body` 那一层的 256 MiB 总预算仍然有效，于是超大单行最终会在整包这一级被拒，而不是被无限切分。**两级预算分工明确**：`split_batch` 的 8 MiB 管「片的大小」，`create_body` 的 256 MiB 管「包的总量」。
## 关键取舍

- **先压实再量尺。** 量到的尺是真实大小；代价是每批多一次压实遍历。
- **压实只处理四种引用式类型，其余原样。** 覆盖全部共享缓冲；代价是新增类型时要记得加分支。
- **按需产出而非一次切完。** 压实副本不全部驻留；代价是迭代器的状态管理更复杂。
- **单行批次即使超限也不切。** 避免无限切分；代价是可能发出一个超预算的批次。
- **`create_body` 先落盘再发。** 保证原子失败；代价是整包要先写磁盘（额外 I/O）。
- **错误时清空队列。** 不让后续继续产出；代价是「一个坏批次带走整批后续」。

## 边界与常见误解

- **游程切片不缩小字典值表。** 切出十行仍指向整张字典，必须显式压实。
- **`Utf8View` / `BinaryView` 背后是共享大缓冲。** 选中少数值不缩小它，IPC 仍会整块写出。
- **`Struct` 与定长列表的有效性位图不遮蔽子槽。** 只看祖先空值会误判。
- **`ListView` 的压实必须合并区间。** 否则重叠视图会产生重复选取。
- **单行批次超预算也会被直接发出。** 切分有终点。
- **流式直发无法保证「超预算即失败」。** 截断的 IPC 流会被读端当成正常 EOF。
- **`split_batch` 保持输出顺序。** 后半先入队，前半先出队。

- **`try_new_with_options` 必须显式给行数。** 零列或全空列时推断会失败。
- **单行批次可能远大于 `max_bytes`。** 切分有终点，超限由整包预算兜底。
- **`ServerVersion` 缺失时返回默认值而非错误。** 它只影响可选分支，解析失败才报错。
- **`WRITE_BUF_SIZE` 只是初始容量。** 写入器会按需扩容，它不是上限。
- **压实与切分都不引入中间类型。** 输入输出都是 `RecordBatch`，调用方看到的形状不变。
- **全部结构知识只有两条读法。** `data_type()` 说明容器种类、`child_data()` 给出子数组。
- **压实的四条分支覆盖全部共享缓冲。** 字典、两种视图列表、两种字符串视图之外没有别的共享缓冲。
## 源码落点

- [两棵递归检测](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/util.rs#L20-L31)：`has_dictionary` 与 `has_list_view` 的「自己是不是 + 任一子数据是不是」。
- [代理数组与递归选行](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/util.rs#L33-L85)：`take_dictionary_rows` 的 `ListView` 短路、`proxy_type` 四种容器的对应、`0..child.len()` 填子槽、递归调用。
- [区间合并与偏移重算](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/util.rs#L87-L140)：`compact_list_view` 的 `sort_unstable`、`filter(|last| start <= last.1)` 的相交判定、`partition_point` 定位、以及「删空隙不会让偏移变大」的注释。
- [四种引用式类型的分派](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/util.rs#L142-L160)：`compact_dictionary_data` 的五个分支与 `Utf8View` / `BinaryView` 的 `.gc()`。
- [列级短路与批次遍历](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/util.rs#L166-L195)：`compact_batch_dictionaries` 的 `!has_dictionary` 短路与 `with_row_count`。
- [三步顺序与惰性产出](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/util.rs#L197-L232)：`split_batch` 的三句注释、`from_fn` + `pending` 栈、`get_slice_memory_size().unwrap_or_else(...)` 的保守量法、`middle = num_rows() / 2`、后半先压回。
- [两个预算常量](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/util.rs#L234-L236)：`IPC_BATCH_BYTES = 8 MiB` 与 `MAX_CREATE_BYTES = 256 MiB`。
- [先落盘再发的原子性](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/util.rs#L238-L275)：`create_body` 的三句注释（截断流被当成 EOF）、`tempfile::tempfile()`、累计到 256 MiB 返回可操作错误、`rewind` 后 `wrap_stream`。
- [IPC 流出管道](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/util.rs#L277-L320)：`stream_as_ipc` 的 LZ4 选项、`flat_map` 接 `split_batch`、`mem::take` 每批取走缓冲、`finished` 保证 `finish` 只一次。
- [服务端版本解析](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/util.rs#L322-L328)：`parse_server_version` 读 `phalanx-version` 头、缺失时 `unwrap_or_default()`。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/remote/util.rs`，本页所有符号的出处。
- [Arrow 列式格式规范：字典编码](https://arrow.apache.org/docs/format/Columnar.html#dictionary-encoded-layout)：本页只用它确认「字典数组是索引 + 字典值表两层、切片只改索引」这条布局事实。

## 与主核 / AI 的关系

这是「先减少数据再决定怎么切」的一个具体做法：切分前把引用式布局压实，量到的尺才是真的，切分才不会因为虚高的体积做无用功。需要记住的三条边界是——游程切片不缩小字典值表、`ListView` 压实必须合并区间、以及单行批次超预算也会被发出。把第一条忽略，会得到一个「切得很碎但总量更大」的上传路径，而且它不会报错。
