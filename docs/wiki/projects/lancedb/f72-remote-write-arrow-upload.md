---
project: lancedb
feature: remote-write-arrow-upload
title: 远端写入执行计划与 Arrow IPC 上传
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/remote/table/insert.rs
    symbols: [WriteOp, WriteResult, RemoteWriteExec, stream_as_http_body, send_multipart_chunked, send_one_part, send_part_request, build_part_request, retryable_part_error, WriteFreshness, with_freshness, add_result, merge_result, new_multipart, reset_state, test_multipart_chunked_splits_into_parts]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [add, add_single_partition, add_multipart, execute_multipart_inserts, create_multipart_write, complete_multipart_write, abort_multipart_write, is_retryable_write_error, UnknownWriteOutcome, check_table_response]
  - path: rust/lancedb/src/remote/util.rs
    symbols: [split_batch, IPC_BATCH_BYTES, compact_batch_dictionaries]
  - path: rust/lancedb/src/table/write_progress.rs
    symbols: [WriteProgress, WriteProgressTracker, use_acknowledged_parts, record_acknowledged_part, record_bytes, record_batch, finish]
  - path: rust/lancedb/src/table/add_data.rs
    symbols: [into_plan, PreprocessingOutput]
  - path: rust/lancedb/src/remote.rs
    symbols: [ARROW_STREAM_CONTENT_TYPE]
  - path: rust/lancedb/src/remote/client.rs
    symbols: [DEFAULT_MAX_BYTES_PER_REQUEST, resolve_max_bytes_per_request, resolve_max_request_duration, with_retries]
---

# 远端写入执行计划与 Arrow IPC 上传

## 先讲个场景

向远端表写入一千万行向量，客户端不可能先把整份数据拼成一个 JSON 或一个巨型字节数组再 POST：内存撑不住，首字节延迟也长。LanceDB 的做法是把写入做成一个 DataFusion 物理执行计划 `RemoteWriteExec`：上游算子逐批产出 `RecordBatch`，这个算子的 `execute` 把输入流重排成 Arrow IPC 流（`application/vnd.apache.arrow.stream`），每编码出一块就通过 `reqwest::Body::wrap_stream` 交给 HTTP 层发送，内存中只保留当前编码缓冲。

需要区分两种上传模式：不使用 `upload_id` 的单请求流式插入，与使用 `upload_id` 的暂存分片上传。两者共享同一套 IPC 流与错误旁路，但重试语义截然不同——前者对结果不明的失败绝不重放，后者因为每片都有固定事务标识而可以安全重发。这个区别来自上一页讲的通用重试规则：普通 REST 请求的重试预算由连接层管理，而写入是否可重放属于业务语义，所以上传路径自己判断。

<figure class="wiki-viz" data-viz="lancedb-write-ipc-sequence" data-kind="sequence-diagram" data-title="客户端边编码边发送与服务端收流的时序"></figure>

## 一句话职责

`RemoteWriteExec` 是一个叶子之上的 `ExecutionPlan`：读取输入流，将其编码为 LZ4 压缩的 Arrow IPC 流并发往 `/v1/table/{id}/insert/`（或 `merge_insert/`）；完成后把服务器的 `AddResult` 或 `MergeResult` 存入共享槽，向下游只交付一个零计数批。失败的处理、重试与提交顺序由上层 `RemoteTable::add` 根据单请求或多分片路径决定。

## 机制是什么

### 两种写操作共用一个计划

`WriteOp` 只有两个变体：`Insert { overwrite }` 与 `MergeInsert { query, timeout }`。`execute` 根据变体选择端点与查询参数：插入发往 `/insert/`，覆盖时附加 `mode=overwrite`；合并插入发往 `/merge_insert/`，把 `MergeInsertRequest` 的字段编进查询串，并可用 `REQUEST_TIMEOUT_HEADER` 传递超时。分支、可选的分支名都作为 `branch` 查询参数。分片模式只支持插入——`upload_id` 与 `MergeInsert` 同时出现是编程错误，`execute` 直接返回 `DataFusionError::Internal`。

### 流式布局由编码器决定

单请求模式下，`stream_as_http_body` 把上游流再包一层：每个批次先按 `IPC_BATCH_BYTES` 切成更小的片，再喂给 `arrow_ipc::writer::StreamWriter`。`IPC_BATCH_BYTES` 是 `8 * 1024 * 1024`；批次切片后重新设置的是第一个、也是最大的一个上限，因此一个巨大的输入批不会整块进编码器。选项是 `IpcWriteOptions::default().try_with_compression(Some(CompressionType::LZ4_FRAME))`，即每条 IPC 消息体用 LZ4 帧压缩。编码器内部持有一个 `Vec<u8>`，每次写完一个批次后 `std::mem::take(writer.get_mut())` 把缓冲取走交给 HTTP 层。

### 分片是另一条缓冲路径

当 `upload_id` 存在时，`send_multipart_chunked` 不把编码器直接接到 HTTP：它先由 `send_one_part` 把一段数据编码成一个完整的 IPC 流到内存 `Bytes`，然后反复发送同一份字节。为什么能这样？因为分片带固定 `part_id`，服务端按 `(upload_id, part_id)` 去重，重发只替换同一暂存片而不追加新片。把载荷编码成字节后重放，才让"重试同一片"在网络上真的发送同一份内容。

分片大小由两个配置共同决定：`max_bytes`（来自 `max_bytes_per_request`，默认 `DEFAULT_MAX_BYTES_PER_REQUEST = 64 MiB`）与 `max_duration`（`max_request_duration`，默认是读超时的二分之一）。达到任一条件就在下一次写完批次后结束当前片。一个单行批次连同 schema 也不能切分，所以它会超出预算。

### 错误旁路

输入流自身出错（例如 NaN 被拒）时，错误发生在 HTTP 上传过程中，Hyper 在 HTTP/2 下可能把 body 流错误吞成笼统连接错误。代码用一个 `tokio::sync::oneshot` 通道 `error_tx` / `error_rx` 来传递原始错误：编码流 `Some(Err(e))` 时先 `error_tx.send(e)` 再返回占位 I/O 错误；`execute` 在拿到 HTTP 结果后 `error_rx.try_recv()`，若收到就返回那个原始 `DataFusionError`，而不是 HTTP 错误。就连 `send` 成功但输入在收尾失败的情况也按此处理。

### 进度与结果

单请求时每个编码块调用 `tracker.record_bytes(buffer.len())`，最终解析服务器返回的 JSON 存进 `result_slot`。分片时每暂存成功一片，`send_one_part` 调用 `tracker.record_acknowledged_part(part_rows, body.len())`。`RemoteWriteExec` 向下游产出的那个 `COUNT_SCHEMA` 批中计数恒为 `0`，真正的行数、版本号由上层从 `AddResult` 取得。

## 数据结构长什么样

### 计划、操作与结果的层级

从外到内，一次远端 `add` 涉及四层对象。最外层是 `PreprocessingOutput`，由 `add_data.rs` 的 `into_plan` 返回：含预处理后的 `plan`、`overwrite` 标记、`rescannable`、写选项、`tracker: Option<Arc<WriteProgressTracker>>` 与 `retries: Option<u8>`。中间层是写入编排函数（`add_multipart` 或 `add_single_partition`），它决定把 `RemoteWriteExec` 包成单个执行计划还是再加一层 `RepartitionExec`。计划层是 `RemoteWriteExec`，输出只有一个计数列；它的子节点是带 `ScannableExec`、可选 `Cast` 与 `RejectNanVectors` 的预处理计划。最内层是实际的上传字节：单请求时是一个流式请求体，分片时是一份或多份完整的 IPC 字节与对应的查询串。

### 计划字段

`RemoteWriteExec<S: HttpSend = Sender>`：`table_name` 用于报错，`identifier` 是 URL 中的表标识；`client` 持有带可能覆写重试次数的客户端；`freshness` 是 `WriteFreshness`，含共享的 `FreshnessState` 与间隔，支持写入前后的一致性头；`input: Arc<dyn ExecutionPlan>`；`op: WriteOp`；`properties: Arc<PlanProperties>`；`result: Arc<Mutex<Option<WriteResult>>>`；`metrics: ExecutionPlanMetricsSet`；`upload_id: Option<String>`；`tracker: Option<Arc<WriteProgressTracker>>`；`branch: Option<String>`；`max_bytes_per_request: Option<u64>`；`max_request_duration: Option<Duration>`。

`PlanProperties` 声明输出分区：分片模式等于输入分区数（可并行），单请求模式恒为 1。`COUNT_SCHEMA` 只有一列计数字段，`UInt64Array::from(vec![0u64])`。`new_inner` 中 `result` 初始为 `None`。`new` 与 `new_multipart` 都转到 `new_inner`，后者多了 `upload_id`、分片两个上限。

### 操作与结果枚举

`WriteOp::Insert { overwrite: bool }`；`WriteOp::MergeInsert { query: MergeInsertRequest, timeout: Option<Duration> }`。`WriteResult::Add(AddResult)` 与 `WriteResult::Merge(MergeResult)`。`add_result()` / `merge_result()` 各返回对应变体，类型不匹配返回 `None`。`DisplayAs` 的实现让 `EXPLAIN` 能看到 `RemoteWriteExec: table=..., op=insert, overwrite=...` 这样的描述。

### 分片上下文

`PartRequestCtx<'a, S>` 打包一片请求中不变的元素：`client`、`freshness`、`identifier`、`table_name`、`upload_id`、`branch`、`overwrite`。每片变化的只有 `part_id` 与 `body`。`send_one_part` 内部只用一个 `VecDeque<RecordBatch>` 队列（`queued`）与可选的 `pending` 来放置"写超了预算、要留到下一片"的批次。

### `FreshnessState` 在写入侧的投影

`WriteFreshness` 的两个字段是 `state: Option<Arc<Mutex<FreshnessState>>>` 与 `read_consistency_interval: Option<Duration>`。`prepare` 在有状态时调 `freshness_headers_snapshot` 得到 `FreshnessHeaders`，再把它应用到请求；返回 `(builder, Option<FreshnessHeaders>)`，`None` 表示本次不跟踪新鲜度。`observe` 在响应回来时把响应头交给快照的 `observe_headers` 更新共享状态。对写入的影响在于：分片路径每个片的请求都会带新鲜度头并各自 observe，单请求路径只在一次发送前后各做一次；而最终写版本的推进由编排层通过 `track_write_version` 完成。

### 上传的目标结构

分片暂存请求：`POST /v1/table/{identifier}/insert/?upload_id=…&upload_part_id=…[&mode=overwrite][&branch=…]`，Content-Type 为 `ARROW_STREAM_CONTENT_TYPE`；其字节是独立完整的 IPC 流（含自己的 schema 消息与结束标记），不是把一条大流切成随意字节段的片段。创建会话 `POST .../multipart_write/create` 返回 `upload_id`；完成后 `POST .../multipart_write/complete?upload_id=…` 返回 `version`；清理 `POST .../multipart_write/abort?upload_id=…`。

### 跟踪器字段

`WriteProgressTracker`：`rows_and_bytes: Mutex<(usize, usize)>`、`wire_bytes: AtomicUsize`、`acknowledged_parts: AtomicBool`、`active_tasks` / `total_tasks`、`start: Instant`、`total_rows: Option<usize>`、`callback: ProgressCallback`。输出的 `WriteProgress` 有 `elapsed`、`output_rows`、`output_bytes`、`total_rows`、`active_tasks`、`total_tasks`、`done`。`output_bytes` 优先取 `wire_bytes`。回调只在取得 `callback` 互斥锁后更新并读取状态，因此状态更新与回调调用在同一个串行区里完成，不会重入；即使某次更新把回调函数 panic 了，之后的调用也会从中毒的锁里恢复继续。`record_batch` 在 `acknowledged_parts` 未置位时才累加行数，置位后只发快照；`record_bytes` 无论模式都累加 `wire_bytes`。`finish` 产生的最后一个快照 `done` 为真，`total_rows` 用已知总数或已记行数填充。

## 怎么实现的

### 1. 计划如何被上下文引用

`RemoteWriteExec::execute(partition, context)` 首先拒绝无 `upload_id` 时的非零分区（单请求只支持单分区执行）和分片模式下的 `MergeInsert`。随后 `self.input.execute(partition, context)` 取得输入流，再用 `InstrumentedRecordBatchStreamAdapter::new(input_schema, input_stream, partition, &self.metrics)` 把输入侧指标纳入 `self.metrics` 这组执行指标。其后把 `client`、`freshness`、`identifier`、`op`、`result_slot` 等逐项克隆进闭包，因为返回的流是 `'static` 的。

### 2. 克隆体与重新规划

`children()` 返回 `[&self.input]`；`maintains_input_order()` 是 false；`benefits_from_input_partitioning()` 是 false。`required_input_distribution` 分叉：分片时任何分布，否则单分区。`with_new_children` 不是修改自身，而是用新子节点重新 `new_inner` 建一个全新的 exec，并把 `freshness` 复制过去；其注释点明这能让外层重试循环中的 `reset_state()` 清空旧的 `result`。`DisplayAs`、`metrics()` 照常暴露。`apply_expressions` 是空操作，因为计划内没有表达式。

### 3. 单请求路径的请求构造

`execute` 走单请求分支时先构建 `RequestBuilder`：插入为 `client.post(format!("/v1/table/{}/insert/", identifier)).header(CONTENT_TYPE, ARROW_STREAM_CONTENT_TYPE)`，覆盖时 `.query(&[("mode", "overwrite")])`；合并插入则 `.query(&query.on_query_params()).query(query)`。分支名若设则追加 `branch` 查询。`upload_id` 在这里恒为 None（分片分支已先返回）。然后创建 `oneshot::channel()`，调用 `stream_as_http_body(input_stream, error_tx, tracker)`，再 `freshness.prepare(request.body(body))` 拿到可能附加了新鲜度头的请求，并同时得到一份 `FreshnessHeaders` 快照，等响应回来时用它的 `observe` 更新状态。

### 4. `stream_as_http_body` 的展开过程

该函数把输入流经 `flat_map` 改成"成功批次切成片、错误原样传递"的流，再以 LZ4 帧压缩选项初始化 `StreamWriter`。接下来 `futures::stream::try_unfold` 维护四元组 `(data, writer, Some(error_tx), finished)`：已 finished 则返回 `Ok(None)`；拿到 `Ok(batch)` 就 `writer.write(&batch)`，`std::mem::take` 取走缓冲，若长度非零再交给 tracker 记字节，并返回这一块作为 body 的一个数据片；拿到 `Err(e)` 先通过 `error_tx.send(e)` 把原错了发出去，再返回一个描述性的 `io::Error`；拿到 `None` 调 `writer.finish()` 取出剩余字节，非空则作为最后一块并标记 finished，空则直接结束。最后返回 `reqwest::Body::wrap_stream(stream)`。HTTP 层拉取这块流时编码器才逐步前进。

### 5. 单请求的响应处理

发送后依次：`handle_table_not_found(table_name, response, &request_id)` 把表不存在错误还原为上下文相关的错误；`check_response(&request_id, response)` 要求 2xx；`freshness.observe(...)` 记下新鲜度头。若 `error_rx.try_recv()` 收到输入流错误，就算 HTTP 层已报错也优先返回原始错误。非分片时读取 `response.text().await`：空体对插入视为 `AddResult { version: 0 }`，对合并插入用 `MergeResult::default()`；非空则反序列化，失败包成带 `request_id` 的 `Error::Http`。写入 `result_slot` 后，产出只有一个元素（0）的计数批。分片时同样读掉响应体但不用其内容。

### 6. 分片编码：`send_one_part` 如何切

`send_one_part` 为每片新建一个带 LZ4 压缩的 `StreamWriter`，并记录 `started = Instant::now()`。`send_multipart_chunked` 先把输入按 `max_batch_bytes = clamp(1, max_bytes, IPC_BATCH_BYTES)` 切片，外层 deque `pending` 处理"第一块属于上一片溢出"的情况——外层取到一个 `first` 后把它交给 `send_one_part`；`send_one_part` 返回 `input_ended`，若为真外层退出。片内循环取批次：写前记 `before = writer.get_ref().len()`，`writer.write(&batch)` 后检查"长度加 8 字节结束标记"是否超过 `max_bytes`。超了且当前片已有批次，就 `truncate(before)` 回滚、把该批放回队首并结束本片；超了但当前批是第一块且行数大于 1，就按 `num_rows()/2` 切成两半（`compact_batch_dictionaries` 重排字典），把后半放回队首、前半作为新的 `pending`，重建一个全新 writer 再试；单行且加 schema 都超预算的只能放行。每写入一批后若 `writer.get_ref().len() >= max_bytes` 或已用时长达到 `max_duration`，也结束本片。最后 `writer.finish()` 与 `into_inner` 得到 `Bytes`。

### 7. 分片发送与片内重试

编码成 `Bytes` 后生成 `part_id = Uuid::new_v4()`，并构造 `RetryCounter::new(&client.retry_config, part_id.clone())`——注意计数器的 `request_id` 用的就是片标识，日志里对得上。之后进入重试循环：`build_part_request(&part_id, body.clone().into())` 每次以同一个片标识与同一份字节重建请求；`send_part_request` 用不带重试的 `client.send` 发送，然后 `check_table_response` 与 `handle_table_not_found` 校验表存在，`freshness.observe` 更新新鲜度，最后把响应 `bytes()` 读完。成功时 `tracker.record_acknowledged_part(part_rows, body.len())` 记账并返回 `input_ended`。失败时 `retryable_part_error(&err, statuses)` 判定：带状态码的错误看状态码是否在 `retry_config.statuses` 中；无状态码的 reqwest 错误看连接、超时、读体、解码、请求五类；其余为不可重试。可重试则 `retries.increment_from_error(err)`，失败说明超限，成功则休眠后重发；不可重试立即 `DataFusionError::External`。

### 8. `add` 之前的选择逻辑

`RemoteTable::add` 先 `check_mutable` 与 `ensure_remote_add_supports_write_params`，拒绝外置 blob 用作写入位置等不允许的参数，再取 `table_schema` 与 `table_def`。服务端支持多段写时会 `PeekedScannable::new(add.data)` 窥视第一批并继续交给后面的计划：若根本没有批次，走单请求（空输入发一个只有 schema 的请求），否则按首块字节密度估算总字节数；估算超过 `64 * 1024 * 1024` 或长度未知都会置 `use_multipart = true`。分区数依 `write_parallelism` 或 `estimate_write_partitions` 得出，但即便只有一个分区，只要 `use_multipart` 为真也走分片，因为单个请求会超长。无窥视批次时什么都不写。之后 `into_plan` 建预处理计划：非覆盖时 `validate_schema` 与 `cast_to_table_schema`，可选按 `on_nan_vectors` 插入 `reject_nan_vectors`，并用 `progress_callback` 建 `WriteProgressTracker`。`num_partitions > 1` 同样落入分片。真实选择条件是 `use_multipart || num_partitions > 1`。

### 9. 多段会话的编排

`add_multipart(output, num_partitions)`：先 `tracker.use_acknowledged_parts()`，再 `create_multipart_write(output.retries)` 发 `POST /multipart_write/create`，从响应 JSON 取 `upload_id`。接着 `execute_multipart_inserts`：把计划外包 `RepartitionExec::try_new(plan, RoundRobinBatch(num_partitions))`，然后建 `RemoteWriteExec::new_multipart(..., overwrite, upload_id, tracker, branch, max_bytes, max_duration).with_freshness(...)`，执行收集；出错时 `abort_multipart_write`（尽力而为，失败只记警告），再返回原始错误。全部暂存成功后 `complete_multipart_write(&self, upload_id)`，它 `send(request, false)`：完成请求不自动重试。成功拿 `version`，若覆盖则 `invalidate_schema_cache()`，再 `track_write_version` 把版本与新鲜度头登记。`execute` 内部的分片路径完成后不返回真实计数（计数为 0），上层以 `complete` 返回的 `AddResult` 为准。

### 10. 单请求的外层重写循环

`add_single_partition` 用 `client.with_retries(output.retries)` 克隆客户端，并记住 `freshness_request`。循环里每次 `execute_plan(insert.clone(), Default::default())` 再 `try_collect`。成功就 `downcast_ref::<RemoteWriteExec<S>>()` 取 `add_result()`，必要时清 schema 缓存并 `track_write_version`。失败时只有 `output.rescannable && self.is_retryable_write_error(&err)` 才重来：该判定对带状态的错误只接受配置里启用且为 409 或 429 的状态，对传输错误只接受 `is_connect()` 的连接失败；通过后 `retry_counter.increment_from_error(err)`、休眠、`insert = insert.reset_state()?` 继续。网关 5xx 或读超时无论输入能否重扫都不重放。`RemoteWriteExec::add_result` 只在执行成功后才有值。

### 11. `UnknownWriteOutcome` 的包装

完成请求失败时按状态分类：409 或 429 → 尽力 abort 并返回原错（可清理）；其他非 5xx 状态 → 不清理直接返回；其余（含 `status_code` 为 `None` 与所有 5xx）→ 记一条 warning，说明提交结果可能未知，重试前应先查表，然后返回 `Error::Http` 并把它原先的错误包进 `UnknownWriteOutcome { upload_id, source }` 作为 `source`。这样调用方看到的错误类型仍是 `Error::Http`，但 `source` 字符串能提示结果不明。`create_multipart_write` 与 `abort_multipart_write` 这两个接口照常可以用 `send_with_retry`；只有 complete 走 `send(request, false)`，从不重复。

### 12. 字典列的编码细节

`compact_batch_dictionaries` 在切分和回填时会重排字典值，保证一段切片使用的字典值自洽。测试 `test_multipart_nested_dictionary_values_and_retries` 用嵌套字典列验证重试后同一份编码字节能被服务端正确解码，并检查重发时 body 与前一次完全相同；`test_multipart_list_view_dictionary_ranges` 进一步覆盖了 ListView 这类带偏移的数组。单请求路径中 `split_batch` 对字典与视图数组也要按偏移安全切片，`IPC_BATCH_BYTES` 切片同样走这条工具。

## 一次操作里数据怎么变

先看最小的一次：一条只有一行记录的插入。`add` 窥视到第一批，估算字节不过 64 MiB，分区数为 1，于是走 `add_single_partition`。`RemoteWriteExec::execute` 把输入批次经 `split_batch` 保持一片，交给 `StreamWriter` 编码——先写出 schema 消息，再写出记录批次，最后 `finish` 写入结束标记，这些字节通过流式请求体送到 `/v1/table/{id}/insert/`。响应回来若是空体，结果记为 `AddResult { version: 0 }`；若有 JSON 则反序列化出版本号。整个过程只有一次 HTTP 请求，没有暂存也没有完成阶段。若这次请求读超时，内层 `client.send` 不重试，外层也不把超时视为可重写错误，调用方拿到的就是失败结果。

以一次 200 MB、单分区、默认配置的远端 `add` 为例。`add` 窥视第一批后估算超过 64 MiB，走 `add_multipart`。第一步 `create_multipart_write` 返回 `upload_id`。第二步 `execute_multipart_inserts` 让 `RemoteWriteExec` 从头分区出发：`send_one_part` 创建压缩流编码器，按 64 MiB 的字节预算或半个读超时的时长预算切出第一片——在 `writer.write` 之后若发现超出预算就 `truncate` 回滚并把该批留在队首；若第一块单批就超预算则二等分后重新编码。第三步 `writer.finish()` 得完整 IPC 字节 `Bytes`，`body.clone().into()` 生成请求体，`part_id` 生成、计数器清零。第四步 `client.send` 发出请求，服务端暂存，返回 200；`check_table_response` 校验后 `freshness.observe` 处理响应头，`record_acknowledged_part` 把该片行数与字节记入 tracker。第五步继续下一片直到输入 `None`，返回 `input_ended=true`。第六步所有片成功后 `complete_multipart_write` 以 `retry_5xx=false` 发一次提交，拿到 `version` 后刷新 schema 缓存与新鲜度。此时读方才能看到整个版本，而调用方拿到 `AddResult { version }`。

<figure class="wiki-viz" data-viz="lancedb-write-overwrite-diff" data-kind="state-diff" data-title="追加与覆盖写在上传请求里的差异"></figure>

看覆盖写：同样的流程只是每个暂存请求的查询串多了一个 `mode=overwrite`，服务端把它记在 `upload_id` 这次会话上，在 `complete` 时统一生效一次——不是每一片都把表覆盖掉一遍。数据层还有一个副作用：覆盖时 `into_plan` 跳过 `validate_schema` 与 `cast_to_table_schema`，输入的 schema 取代表 schema；`add_multipart` 提交成功后调用 `invalidate_schema_cache()`。

<figure class="wiki-viz" data-viz="lancedb-write-progress-state" data-kind="collection-state" data-title="写入进度跟踪器此刻的计数状态"></figure>

<figure class="wiki-viz" data-viz="lancedb-write-failure-fork" data-kind="flow-chart" data-title="上传中断与结果不明时的处理分叉"></figure>

再看失败。若某一片的暂存请求收到 503，它满足 `retryable_part_error`，计数器加一、退避、以同 `part_id` 同字节重发，成功后只结算一次行字节。若收到 400 这类不在清单的状态，立即失败，上层 abort 尽力清理会话。若所有片都成功而 `complete` 的响应丢失，错误里已经没有可重放的提交凭据，代码返回被 `UnknownWriteOutcome` 包裹的错误并提示先查表——既可能已提交，也可能没提交。单请求路径遇到读超时同样不重放，只有输入可重扫，且失败限于是连接被拒或处于已启用 409/429 范围这两种时可重写时，外层才 `reset_state` 重新执行计划。

## 关键取舍

- **结果不明时不盲目重放**：显式结果可安全分类，丢失的响应不能。单请求路径用"仅连接错误与冲突/限流可重写"收缩重试面；分片路径靠固定片标识把重发放到可去重的暂存层，但完成请求永远只发一次。
- **单请求内存上界来自编码缓冲而非整批**：吞吐受上游拉取速度与网络背压共同决定；分片路径为了重发而按片缓冲，峰值内存随片大小与并行写任务数增长。
- **字节预算与时长预算并存**：慢节流的上传即使字节没到上限，也会在时长到点时切下一片，避免单请求被读超时打断。
- **字典与视图需要专门切分**：切批失误会让字典索引越界，`compact_batch_dictionaries` 与相关测试约束了切片正确性。
- **完成的幂等性交给运维**：完成请求不自动重试，提交结果不明时由调用方查表确认，而不是靠盲目重试。

## 边界与常见误解

- **"分片就是 HTTP 分块传输"不对**：分片指的是每一次暂存请求都携带一个完整的 Arrow IPC 流（有独立 schema 与结束标记）和一个 `upload_part_id`；HTTP 层如何分帧与这个服务端术语无关。分片切的是输入批次与编码流，不是任意字节窗口。
- **"客户端从不缓冲整批"有前提**：单请求路径确实以编码缓冲流转，但受上游计划、批次切片与传输背压影响，不能说严格常数内存；分片路径会在内存持有当前片上界大小的编码字节以便重发；`execute` 的返回批里计数为 0 也不表示没有数据被执行。
- **"分片写也能合并插入"不对**：`upload_id` 与 `MergeInsert` 是错误组合；合并插入只走单请求流式路径。
- **"分片请求本身会自动重试"不准确**：`send_one_part` 用不重试的 `client.send`，重发逻辑是自己写的循环加 `retryable_part_error`，与普通 REST 重试循环不是同一份代码。并且 `retry_5xx=false` 只用在 complete 与 abort；暂存请求可重试 5xx 与配置的状态码，因为同片重发按事务去重。
- **"覆盖写每片覆盖一次"不对**：`mode=overwrite` 每片都带，但服务端记录在共享上传 ID 上，只在 complete 时应用一次。单请求覆盖才是在那次请求里立即生效。
- **"进度百分比就是已入表行数"不对**：分片路径的 `output_rows` 是已确认暂存片行数；提交完成前表对读方不可见，最终行数由 complete 返回。

## 源码落点

- [insert.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table/insert.rs)：`WriteOp`、`WriteResult`、`RemoteWriteExec`、`stream_as_http_body`、`send_multipart_chunked`、`send_one_part`、`build_part_request`、`retryable_part_error` 及全部测试。
- [remote/table.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table.rs)：`add`、`add_multipart`、`add_single_partition`、`execute_multipart_inserts`、`create_multipart_write`、`complete_multipart_write`、`abort_multipart_write`、`is_retryable_write_error`、`UnknownWriteOutcome`。
- [remote/util.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/util.rs)：`split_batch`、`compact_batch_dictionaries`、`IPC_BATCH_BYTES`。
- [write_progress.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/write_progress.rs)：`WriteProgressTracker` 及 `record_acknowledged_part`、`record_bytes`、`use_acknowledged_parts`。
- [add_data.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/add_data.rs)：`into_plan`、`PreprocessingOutput`。

## 参考

- [Apache Arrow IPC 流格式规范](https://arrow.apache.org/docs/format/Columnar.html#ipc-streaming-format)：schema 消息、记录批次消息与结束标记的结构。
- [DataFusion ExecutionPlan](https://docs.rs/datafusion/latest/datafusion/physical_plan/trait.ExecutionPlan.html)：物理计划 `execute` 与 `PlanProperties` 的契约。

## 与主核 / AI 的关系

大规模向量写入（把嵌入结果、文档批次或批量标注结果灌入远端表）几乎都走这条路径。相比逐行插入，`add` 的流式计划把编码、网络发送与上游产出重叠起来；分片机制又把"长上传失败后必须重传全部"变成"重发同一片并去重"。这些选择直接影响数据导入的吞吐与可恢复性。写入完成产生的 `AddResult.version` 又成为后续索引构建与一致性读的起点；至于后续是否重放单个请求、单请求与多段如何选择，本页与 REST 重试篇、连接与一致性篇互相衔接。