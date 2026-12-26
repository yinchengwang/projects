---
project: lancedb
feature: job-receipt-accept-and-index-wait
title: "远程任务回执要过四道关卡才建句柄：提交成功不等于拿到编号，而轮询索引时「零未索引行」可能永远不稳"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/remote/table/receipt.rs
    symbols: [JobReceipt, Compact, Prewarm, Cleanup, invalid, accept, ReceiptRow, read, RemoteJob]
  - path: rust/lancedb/src/ipc.rs
    symbols: [ipc_file_to_batches, batches_to_ipc_file, schema_to_ipc_file, ipc_file_to_schema, FileReader, FileWriter, RecordBatchReader, Schema]
  - path: rust/lancedb/src/index/waiter.rs
    symbols: [wait_for_index, DEFAULT_SLEEP_MS, MAX_WAIT, BaseTable, list_indices, index_stats, num_unindexed_rows, num_indexed_rows]
---

# 远程任务回执要过四道关卡才建句柄：提交成功不等于拿到编号，而轮询索引时「零未索引行」可能永远不稳

## 先讲个场景

对一个远程服务发一条「优化表」或「预热」的 SQL 请求，服务端会**异步**建一个任务并返回一个编号。客户端拿着编号去轮询任务状态。

问题在于：**「请求发出去了」与「任务确实建起来了」之间有一个窗口**。若客户端在读到编号之前就认为成功，或者读到了编号但没读完整条响应，后续轮询就可能指向一个不存在的任务——**而那个真实的提交可能已经生效**。于是「重试一次」会提交两次、建出两个任务。

`JobReceipt::accept` 就是处理这个窗口的地方：它把「读回执」当成**四个依次收紧的关卡**，全部通过之后才构造任务句柄。另一处（`index/waiter.rs`）是这条链的另一端：**轮询本地索引直到「未索引行数为零」**，而那里有一个承认「可能永不收敛」的注释。


第三层麻烦在**等待的判据本身**。索引建完之后未索引行数为零，但持续写入会让它立刻变回非零——于是「等到零」不是一个稳定终态，而是一个瞬时观测。
## 一句话职责

`accept` 先映射请求错误、再读一行回执、再取非空 `job_id`、再（预热特有）校验 `table_version` 列存在且非空——四关全过才 `Job::new_typed(RemoteJob::new(client, job_id))`。`wait_for_index` 每 `DEFAULT_SLEEP_MS` 轮询一次 `list_indices` 与 `index_stats`，直到所有给定索引的 `num_unindexed_rows` 都为零或超时。

## 机制是什么

### 四道关卡，每道都有自己的失败语义

| 关卡 | 检查 | 失败时的错误 |
|---|---|---|
| 1 | 提交请求本身 | 按操作类型映射（三个不同函数） |
| 2 | `ReceiptRow::read` 返回 `Some` | `invalid()` |
| 3 | `row.job_id()` 是 `Ok(Some(non-empty))` | `invalid()` |
| 4 | 预热时 `table_version` 列存在且第 0 行非空 | `invalid()` |

**第 2 关的 `ReceiptRow::read` 不只是「读一行」**——注释写得明白：**「Only construct the handle after reading one valid row and the end of the stream.」** 也就是说 `read` 内部要求**读到流末尾**才算成立。若服务端在写出第一行后还有更多行或提前中断，这一步就不成立。

这条要求把「读到一行」升级成「读完整条响应且恰好一行」——**于是第 2 关实际承担了「响应完整性」的校验。**

第 3 关的写法值得注意：

```
let Ok(Some(job_id)) = row.job_id() else {
    return Err(self.invalid());
};
```

**它用一个 `let ... else` 把「解析失败」与「解析成空」两种情形合并成同一个错误**。于是「服务端给了个空编号」与「服务端给的不是字符串」得到同样的消息——在这条语境下两者都意味着「回执不可用」。

### 一条错误消息解释为什么不能立刻重试

`invalid()` 的文案是三段拼接，每段都指出是哪个操作、缺了什么：

```
"OPTIMIZE did not return a single nonempty job_id receipt"
"PREWARM did not return a single (job_id, table_version) receipt"
"VACUUM did not return a single nonempty job_id receipt"
```

然后统一追加一句：

```
"; inspect jobs before retrying because work may already have been submitted"
```

**这半句是本段的全部价值所在**：它显式承认「回执丢了但任务可能已建」。若没有这句话，调用方看到 `Runtime` 错误的第一反应就是重试——**而重试会提交第二份工作**。

`Error::Runtime` 这个变体的选择也合理：它不是 `InvalidInput`（输入没错）、不是 `NotSupported`（功能支持），而是「这件事在运行中失败了」。

<figure class="wiki-viz" data-viz="lancedb-f101-receipt-four-gates" data-kind="flow-chart" data-title="四道关卡依次收紧"></figure>

### 守卫放在最前面，而不是在等待循环里

`wait_for_index` 的第一段是：

```
if timeout > MAX_WAIT {
    return Err(Error::InvalidInput {
        message: format!("timeout must be less than {:?}", MAX_WAIT),
    });
}
```

`MAX_WAIT` 是**两小时**。所以「超时参数大于两小时」直接被拒，而不是「等两小时后再报超时」。

**这条守卫的位置决定了失败的成本**：若把检查放循环里，一个传了 24 小时的调用方要真的等两小时才发现参数非法；放在最前面，它立刻失败。

注意错误消息说的是「must be less than」而条件是 `>`——**于是 `timeout == MAX_WAIT` 被允许**。消息与条件的措辞不一致，是这类手写检查里常见的小瑕疵。


这两处代码的共同主题是**「确认」与「等待」都需要明确的判据与明确的失败语义**：回执要过四关才算确认、等待要每隔一秒观测一次并承认判据的局限。**两者都不把「大概成功」当成成功。**
## 数据结构长什么样

### `JobReceipt` 是一个只有三个取值的枚举

```
#[derive(Clone, Copy)]
pub(super) enum JobReceipt {
    Compact,
    Prewarm,
    Cleanup,
}
```

`Clone + Copy` 让它可以随取随用而无需借用。**三个取值对应三种远程任务**：优化、预热、清理。它们的差异体现在两处——错误映射函数不同、预热多一道 `table_version` 校验。

`pub(super)` 说明这个枚举只在 `remote::table` 这一层可见：**它不是公开 API，而是三个模块之间的共享小协议**。

### `IPC` 那四个函数的形状

| 函数 | 输入 | 输出 |
|---|---|---|
| `ipc_file_to_batches` | `Vec<u8>` | `Box<dyn RecordBatchReader + Send>` |
| `batches_to_ipc_file` | `&[RecordBatch]` | `Vec<u8>` |
| `schema_to_ipc_file` | `&Schema` | `Vec<u8>` |
| `ipc_file_to_schema` | `Vec<u8>` | `Arc<Schema>` |

**四个函数都是「把一个内存对象与一段字节互相转换」**，全部用 `Cursor<Vec<u8>>` 承载内存里的「文件」。于是 IPC 文件格式被当作**进程内的序列化容器**使用，而不只是落盘格式。

`batches_to_ipc_file` 有一处明确的拒绝：

```
if batches.is_empty() {
    return Err(Error::Other { message: "No batches to write".to_string(), source: None });
}
```

**为什么空批次要报错而不是写一个只有 schema 的文件？** 因为那个需求已经有专门的入口——`schema_to_ipc_file`。**两个函数分开了「有数据」与「只有结构」两种意图**，于是 `batches_to_ipc_file(&[])` 不是「写得不好」，而是「调错了函数」。

`batches_to_ipc_file` 取 `batches[0].schema()` 作为整个文件的 schema——**后续批次若 schema 不同，写入器会在 `write` 时报错**。这条校验交给 Arrow 完成，这个函数不做额外检查。

<figure class="wiki-viz" data-viz="lancedb-f101-index-wait-state" data-kind="state-diff" data-title="轮询的三个状态与两个出口"></figure>


### 三个类型的可见性各不同

`JobReceipt` 是 `pub(super)`，只在 `remote::table` 这一层可见；`ReceiptRow` 来自 `remote::sql::receipt`，是这条链的中间载体；`RemoteJob` 是最终句柄的内部实现。

**三层可见性对应三次职责分离**：枚举是三种操作的共享协议、`ReceiptRow` 是一行响应的解析结果、`RemoteJob` 是轮询的执行者。若把三者合并成一个类型，就会出现「一个结构既知道自己是哪种操作、又装着一行响应的原始列、还能轮询」。

而 `Job<T>` 是公开类型，`T` 是任务结果的类型参数——**返回值的泛型让调用方决定这个任务的输出是什么类型**，而 `RemoteJob` 只负责取状态、不负责解释它。

### 三个常量的分工

`DEFAULT_SLEEP_MS` 是一秒、`MAX_WAIT` 是两小时、而实际超时由调用方传入。**三条值的分工是「间隔固定、上限固定、实际值可配」**——于是调用方只能在零到两小时之间选，不能选「每秒查十次」或「等三天」。

这条限制的理由大概与代价有关：查得太频繁会压垮服务端，等得太久会拖住调用方的资源。**把这两条边界写死，是把运维经验固化进代码**。代价是某些测试场景（比如本机内存表、毫秒级建索引）也要走一秒的轮询间隔。
## 怎么实现的

### `wait_for_index` 的循环把「已完成」从待办里摘掉

```
let mut remaining = index_names.to_vec();
while start.elapsed() < timeout {
    let mut completed = vec![];
    let indices = table.list_indices().await?;
    for &idx in &remaining { ... }
    remaining.retain(|idx| !completed.contains(idx));
    if remaining.is_empty() { return Ok(()); }
    sleep(Duration::from_millis(DEFAULT_SLEEP_MS)).await;
}
```

三层结构清楚：**外层每轮先列一次索引、内层对每个待办索引查一次统计、再把已完成的从待办里去掉**。

`remaining.retain(|idx| !completed.contains(idx))` 用的是 `Vec` 的线性查找——**在索引数量很小的时候完全够用**，而索引数量确实很小（通常个位数）。

**每一轮都重新调 `list_indices()`** 而不是只查一次。这条选择的代价是每轮多一次列表请求；收益是「索引在等待期间被新建出来」这种情形也能被发现——内层的 `if !indices.iter().any(...)` 正是处理它。

### 那个「可能永不收敛」的注释

```
if s.num_unindexed_rows == 0 {
    // note: this may never stabilize under constant writes.
    // we should later replace this with a status/job model
    completed.push(idx);
```

**这条注释是整份代码里最诚实的一处。** 它承认：在持续写入的情况下，「未索引行数为零」这个条件可能**永远达不到稳态**——因为每轮查到零之后、下一轮又有新行进来。而当前的实现是「一旦看到零就认为完成」，于是它**在某一瞬间的观测上做了判定**。

注释还给出了方向：「we should later replace this with a status/job model」——**用任务状态而不是行数统计来判定完成**。这条待办把当前实现的局限写得很清楚。

### 超时之后先诊断再报错

循环退出后（即超时），代码**先对每个剩余索引再查一次统计并打日志**，然后才返回错误：

```
for &r in &remaining {
    let stats = table.index_stats(r.as_ref()).await?;
    match stats {
        Some(s) => debug!("index '{}' not fully indexed after {:?}. stats: {:?}", r, timeout, s),
        None => debug!("index '{}' not found after {:?}", r, timeout),
    }
}
```

**「先诊断、后报错」这个顺序是有用的**：错误返回之后调用方可能立刻吞掉它，而日志已经在超时那一刻留下了每个索引的具体状态。

注意 `match` 的两个分支区分了「有统计但没完成」与「根本没有这个索引」——**这是两种完全不同的原因**（前者是慢，后者是名字写错或没建）。

## 一次操作里数据怎么变

设发一条 `OPTIMIZE`。`submission: Result<Query>` 来自请求发送——若网络失败，`map_error` 把传输错误转成 `optmize` 对应的错误，`accept` 在这里就返回，**没有构造任何句柄**。

请求成功，进入第 2 关：`ReceiptRow::read(&query)` 内部读完整个响应流，确认「恰好一行」后返回 `Some(row)`；若响应为空或有多行，返回 `None` 或错误，两种情况都落到 `invalid()`。

第 3 关：`row.job_id()` 若是 `Ok(Some("abc123"))` 则通过；若是 `Ok(None)`（列里是空串）或 `Err`，都落到 `invalid()`。

第 4 关：`Compact` 不是 `Prewarm`，于是**整个 `if matches!(self, Self::Prewarm)` 块被跳过**。

四关全过，`Job::new_typed(Box::new(RemoteJob::new(client.clone(), "abc123")))` 返回。**这个句柄是后续所有轮询的唯一凭据。**

再看 `wait_for_index` 的一次调用：`index_names` 是 `["idx_a"]`、`timeout` 是 30 秒。第一轮：`list_indices` 返回两个索引，`idx_a` 在列；查它的统计，`num_unindexed_rows = 500`，不完成，打一条 debug；`remaining` 仍是 `["idx_a"]`；睡 1 秒。若干轮之后某次 `num_unindexed_rows == 0`，`completed` 里有它，`remaining` 变空，返回 `Ok(())`。

若同时有持续写入：**下一次写入会立刻让 `num_unindexed_rows` 变回非零**，但那已经不在这次等待的视野里——`wait_for_index` 已经返回成功。**「已完成」是这一刻的观测结论。**


第六个场景是「预热缺版本列」：`row.column("table_version")` 返回 `None` 或列类型不是 `UInt64Array`，`.and_then(...)` 得 `None`，`.filter(...)` 也不成立，于是 `ok_or_else(|| self.invalid())?` 报错。

**这条链的四步各挡一类问题**：`column` 挡「没有这一列」、`downcast_ref` 挡「类型不对」、`filter` 挡「第零行是空」、`ok_or_else` 把前三种统一成一个错误。**用一条 `.and_then(...).filter(...).ok_or_else(...)` 串起多种检查**，比多层 `if` 更紧凑，代价是四种原因在错误里被合并了。

第七个场景是「索引名写错」：`list_indices` 里永远不出现那个名字，内层每次都打「still waiting for new index」，直到超时。**此时行为与「索引正在建但很慢」完全一致**——都是等满超时。

两者的区别只在超时之后的诊断日志里：`index_stats` 返回 `None` 说明「根本没有这个索引」，返回 `Some` 说明「有但没完成」。**这条区分只在事后可见，等待期间无法分辨**。

第八个场景是「多个索引同时等待」：`remaining` 初始有三项，第一轮只有一项完成，于是 `retain` 之后剩两项，继续轮询。**已完成的项不会再被查统计**——每轮的内层只遍历 `remaining`。
## 关键取舍

- **回执要过四关才建句柄。** 不会凭半个响应就轮询；代价是失败时没有句柄可用于「查一下再决定」。
- **错误消息明说「先查再重试」。** 避免重复提交；代价是调用方必须自己实现那条查。
- **`let Ok(Some(job_id))` 合并两种失败。** 一条消息覆盖两种情形；代价是诊断信息变粗。
- **预热的 `table_version` 校验是独占的。** 只对该操作生效；代价是三个操作共用一个 `accept` 却行为不同。
- **`MAX_WAIT` 守卫放在最前。** 非法参数立即失败；代价是「两小时」这条上限写死不可配。
- **每轮重新列索引。** 能发现等待期间新建的索引；代价是每轮多一次请求。
- **「零未索引行」即刻判成功。** 简单；代价是持续写入下可能永不稳态（注释已承认）。
- **超时先诊断后报错。** 日志里有每个索引的具体状态；代价是超时路径多一次统计请求。

## 边界与常见误解

- **提交成功不等于拿到编号。** 两件事之间有窗口，四关就是关闭这个窗口。
- **错误消息要求先查再重试。** 直接重试会提交第二份工作。
- **`timeout == MAX_WAIT` 是允许的。** 消息说「less than」但条件是 `>`。
- **`batches_to_ipc_file(&[])` 报错。** 只有 schema 的需求应走 `schema_to_ipc_file`。
- **`wait_for_index` 的「完成」只是当刻观测。** 持续写入下可能立刻不成立。
- **剩余索引的诊断区分「慢」与「不存在」。** 两种完全不同的原因。
- **IPC 的四个函数都用 `Cursor` 承载内存字节。** IPC 被当作进程内容器，不只是落盘格式。

- **预热版本检查的四步各挡一类问题。** 但错误消息合并了四种原因。
- **三个类型的可见性不同。** 枚举 `pub(super)`、行解析与句柄各自分层。
- **索引名写错与索引很慢在等待期间无法区分。** 只有超时后的诊断能分开。
- **轮询间隔与上限都是写死的。** 调用方只能在零到两小时之间选实际超时。
- **已完成的索引在后续轮次不再被查。** 内层只遍历剩余项。
- **`wait_for_index` 每轮都重列索引。** 于是等待期间新建的索引也能被发现。
- **`README` 里没有提到的第四个操作。** 只有优化、预热、清理三种回执。
## 源码落点

- [三个取值与三种错误文案](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table/receipt.rs#L14-L33)：`JobReceipt` 的 `Clone + Copy`、`invalid()` 里三段 `match` 与「inspect jobs before retrying」这半句。
- [四道关卡的顺序](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table/receipt.rs#L35-L62)：`map_error` 的三种映射、`ReceiptRow::read(&query).await.map_err(map_error)?.ok_or_else(...)`、`let Ok(Some(job_id)) = row.job_id()`。
- [只有预热才查的一列](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table/receipt.rs#L56-L61)：`matches!(self, Self::Prewarm)`、`downcast_ref::<UInt64Array>()`、`filter(|versions| !versions.is_null(0))`。
- [四关全过才建句柄](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table/receipt.rs#L62-L66)：`Job::new_typed(Box::new(RemoteJob::new(client.clone(), job_id.to_owned())))`。
- [空批次为什么报错](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/ipc.rs#L18-L30)：`No batches to write` 与「只有 schema 走另一个函数」这条分工。
- [只有结构的 IPC 文件](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/ipc.rs#L32-L36)：`schema_to_ipc_file` 建写入器后直接 `finish`。
- [两小时上限与守卫位置](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/index/waiter.rs#L8-L25)：`DEFAULT_SLEEP_MS = 1000`、`MAX_WAIT = 2 * 60 * 60` 秒、`if timeout > MAX_WAIT` 与那句措辞不一致的消息。
- [轮询的三层结构](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/index/waiter.rs#L27-L60)：每轮重新 `list_indices`、内层 `index_stats`、`completed` 与 `remaining.retain(...)`。
- [承认永不收敛的注释](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/index/waiter.rs#L46-L52)：`num_unindexed_rows == 0` 之后那两句「may never stabilize under constant writes」与「status/job model」。
- [超时先诊断](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/index/waiter.rs#L62-L76)：对剩余索引再查一次、区分 `Some` 与 `None` 两条消息、最后返回 `Error::Timeout`。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/remote/table/receipt.rs`、`rust/lancedb/src/ipc.rs`、`rust/lancedb/src/index/waiter.rs`，本页所有符号的出处。
- [Arrow IPC 文件格式](https://arrow.apache.org/docs/format/Columnar.html#ipc-file-format)：本页只用它确认「IPC 文件自带 schema 与结束标记、可以被 `FileReader` 完整校验」这条格式事实。

## 与主核 / AI 的关系

这是「把异步提交的回执当作一次严格确认、把轮询的完成判据写清局限」的一组做法：四道关卡依次收紧、错误消息明说「先查再重试」、以及那条承认「可能永不收敛」的注释。需要记住的三条边界是——提交成功不等于拿到编号、`wait_for_index` 的「完成」只是当刻观测、以及 `batches_to_ipc_file` 对空输入报错而不是写空文件。把第一条忽略而直接重试，会在网络抖动下提交出两份相同的工作。
