---
project: lancedb
feature: ipc-stream-incremental-decode
title: IPC 流增量解码与帧切分
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/remote/table/ipc_stream.rs
    symbols: [read_ipc_stream, IpcStreamBody, read_end_of_stream, next_batch]
  - path: rust/lancedb/src/remote/table/ipc_stream/framing.rs
    symbols: [IpcFraming, FramingError, next_buffer, read_exact, fill_chunk]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [read_arrow_response, resolve_arrow_ipc_framing]
---

# IPC 流增量解码与帧切分

## 先讲个场景

一个近邻查询只要先看到前一百行就可以开始处理，结果总数可能很大。远端服务返回的不一定是已经成型的客户端列表，而是 Arrow IPC 流：模式说明、若干记录批次、结束标记依次沿着 HTTP 响应体到达。网络、代理和序列化都不会保证“一次写出的批次”刚好等于“一次收到的字节块”。

调用者拿到的却是一个普通的 `SendableRecordBatchStream`。它调用一次 `next()`，得到一批；剩下的字节和未完成的帧不会因此丢掉。本章沿着这条边界看两个职责：外层 `IpcFraming` 判断读到的是长度头、元数据还是数据体；内层 `IpcStreamBody` 把字节交给 Arrow 解码器，到结束标记才报告正常终止。只先读取首批并不代表接受半截响应：结束标记缺失时，已经交给下游的批次仍算已读，后面的调用却会得到明确的错误。

## 一句话职责

把 HTTP 分块响应按 Arrow IPC 消息切成完整帧，逐步解码为记录批次，并在结束标记缺失时拒绝把提前结束当成短结果。

## 机制是什么

远端查询的 `read_arrow_response` 先读响应头，再选择流式或文件式读取。这里讨论 `ArrowIpcFraming::Stream`：响应体作为 `response.bytes_stream()` 交给 `read_ipc_stream`。**帧层**按 IPC 的外层规则把连续字节切成元数据段与数据体，**解码层**才理解 Schema、字典、压缩数据和 RecordBatch。这种分工的动机在帧模块开头写得很直接：避免依赖一个随输入累积增长的解码临时缓冲区。

帧层的状态是 `Frame::Header`、`Metadata(usize)`、`Body(usize)`、`End`。初始是读取四字节头。四字节是全小端的 `u32`：普通非零值为后面元数据的字节数；`u32::MAX` 表示续接前缀，帧层重置长度头但保留 `continuation` 标志后再读四字节；零值表示结束。元数据必须解析成 Arrow Message，取得 `bodyLength`；为零就马上回到读下一帧的头部，不为空则单独读完数据体。Arrow 规范里的对齐填充属于消息布局，不能把它们想成一个 HTTP 块；HTTP/1.1 chunk 的 hex 长度已经由传输层去掉，帧层数的是解码后的响应体字节。

还有一条重要路径：帧层不必等整个元数据和数据体齐了才给解码层任何输入。读头时如果只收到前缀，就先把这些前缀字节原样交出；元数据阶段先交元数据，数据体阶段再在 `read_exact` 里收齐。解码器可能在还没有首个数据体字节时，就需要利用已知长度交付前一个零数据体批次。**完整消息是交付给 Arrow 解码器的单位，记录批次却是另一个单位。** 两者重合时可以一起看，不能默认一一对应。需要区分 IPCF 的流式响应与旧服务返回的 IPC 文件流：文件有页脚，`File` 分支会先等到整份响应体，不能套用这里的内存增长说明。

## 数据结构长什么样

`IpcStreamBody` 的核心不是结果数组，而是四类可以同时存在的东西。最外层还关联表状态所属对象，如 `Arc<Mutex<FreshnessState>>`、`expected_query_snapshot`，它们不参与单个批次的切帧。这里看到的结构体的关系如下，名称不是 C 布局或字段偏移表。

- `IpcFraming`：持有 `chunks: BoxStream<'static, Result<Bytes, BoxError>>`、自己的 `chunk: Buffer`、当前 `frame: Frame`。`filling_chunk` 在 chunk 为空时拉取下一段。这里的箭头只表示“当前正在等下一段”；一个正常批次返回之后，下一次由流消费者 poll，而不是后台线程自己清空结果。
- `IpcStreamBody`：持有 `framing`、尚待解码的 `chunk: Buffer`、Arrow 的 `StreamDecoder`，以及 `finished: bool`、`request_id: String`、`table_version: Option<u64>`、`batches: u64`、`rows: u64`。最后两个数是截至目前交付的批次和行数，不是即将读完才发现的总数。中断错误借它们说明已读多少。
- `Frame::Header { bytes: [u8; 4], read: usize, continuation: bool }`：既存四个头字节也存前缀的读取进度。`Metadata(usize)` 和 `Body(usize)` 只存待读长度。枚举本身对整数无约束，负值之类坏输入在 read metadata 中解读 Arrow `bodyLength` 时才检查，不等于 usize 可能为负。
- `FramingError::Interrupted(BoxError)` 与 `FramingError::Arrow(ArrowError)`：分别描述读不到承诺字节的提前结束、元数据或长度等格式问题。`read_ipc_stream` 的 `Result<SendableRecordBatchStream>` 把首批期间的错误直接返回给打开查询的调用者；成功之后，后续批次和错误由流负责交付。

表左边是网络一侧，中间是组帧状态，右边是 Arrow 解码状态。一个批次解码出来并不销毁这一整个对象：`finished` 只有确认 EOS 才置位，`batches`、`rows` 只增不减。而已经交给调用者的 RecordBatch 与缓冲内的其余字节分属不同所有者，前者不会自动被后续追加字节覆盖。

长度状态和已存内容需要分开读。`Frame::Header.read` 是已进入那四个临时字节的个数，`Frame::Metadata(length)`、`Frame::Body(length)` 是这一轮还等多少；只有 `Metadata` 阶段读满，才由一个不可信的线格式字节串快速得到 `bodyLength` 这个新状态数值。`read_exact` 需要的长块若装不下现有 Buffer，就临时积累到 Vec，再转回 Buffer。小扁块的切片共享原字节后备存储，无需再分配一个完整副本；尚未全读到的一条消息却可以同时占着保留的块与已复制的部分，这是峰值与批次平均持有量的区别。解码器内部是 Arrow 所有，这里只依赖它提供的 `schema`、`decode`、`finish`，不能把它的内部暂存描述为这里另起的一套字段。

最后一个维度是生命周期。请求对象构造出帧器、所有者和解码器以后，直到首批被 await 成功才把句柄对外发布；远端返回的流随调用者和 DataFusion 计划存活。若连接提前失效，它不会令一个 `finished` 布尔值从真变假；若只是没有请求下一批，`finished` 也保持假而并非故障。两个批次计数与总行数用于错误携带已交付规模，不是内存字节统计，也不是排序后的唯一主键数。

## 怎么实现的

### 一是把 bytes_stream 交给有自己缓冲的帧层

`read_ipc_stream` 接收 `chunks`，把每个错误 `Into::into()` 成 `BoxError` 后 `boxed()`，构造 `IpcFraming::new`。`fill_chunk` 每次只在 `self.chunk.is_empty()` 时调用 `chunks.next()`。空流或取块报错都变成 `FramingError::Interrupted`，原错误留在 `source` 中。帧层没有把源流盲读成 Vec，也没有把每个网络块误当完整消息。

`next_buffer` 的命中路径先 `fill_chunk().await`，因此即便当前只能拿到不足四字节的前缀，也先把 `chunk.len().min(4 - read)` 切片交出去；调用 `advance(take)` 后写入 `bytes[read..read + take]`。返回的 Buffer 与更新后的状态不是同一份承诺：小块原始字节已经可以用于前面的批次，而帧层还保留继续拼完整四字节头的进度。

### 二是用四个字节协调续接与 EOS

四字节凑齐后用 `u32::from_le_bytes(bytes)` 判定。遇到 `u32::MAX if !continuation`，说明有续接标记，重新读一个四字节头并设 `continuation: true`；下一次读到零或任意长度都不再重复当作首轮前缀。普通非零值是 `Frame::Metadata(length as usize)`，零是 `Frame::End`。这样 `0` 的结束含义不会被当成一条零字节元数据消息。这里只照源码描述这个分支，不承诺对重复续接前缀做任意次循环或恢复某种畸形尾部。

### 三是元数据的读完与解析分两步

`Frame::Metadata(length)` 调 `read_exact(length).await?`。长度完全属于消息元数据时才调用 `arrow_ipc::root_as_message(&metadata)`，不合法直接包装成 `FramingError::Arrow`，文本前缀是 `Invalid IPC message`。拿到消息后，用 `usize::try_from(message.bodyLength())` 检查数据体长度；负值或超出地址空间被拒绝。零长直接 `Frame::default()`；否则进入 `Frame::Body(length)`。这层检查并不等于已经保证一个合法 Schema 或每个分区都能解码；那些交给 Arrow，不能从本模块推出“所有畸形输入都会提前在组帧时被拒绝”。

### 四是不必为整个元数据或数据体攒一份新副本

`read_exact` 先填一次 chunk。如果该 Buffer 当前一段已经覆盖所请求长度，就用 `slice_with_length(0, length)` 和 `advance(length)`，零拷贝切出所读消息。如果不够，才建 `Vec::new()`，用 `try_reserve_exact(length)` 申请。`try_reserve_exact` 是可返回错误的 API，原始注释正基于声明长度不可信：Arrow 的不可失败对齐分配器可能在布局错误时 panic，OOM 时也可能 abort；这里选择让分配失败可传播为 `ArrowError::IpcError`。之后 `while buffer.len() < length` 才逐块 `extend_from_slice`，直到完整，再 `Buffer::from_vec`。小到现有缓冲足够的消息不制造这个 Vec。

### 五是一种 forward-then-segment 的协议循环

`schema(message)` 是第一条普通消息；不要先假定 dataframe 的批次已经存在。外层把收到的字节切片交回 decoder，在 `read_arrow_response` 中 `decode` 委托 Arrow。`Frame::End` 再加一道防线：如果自己的 chunk 还没转交完，就先全部返回给 decoder；空了就继续向源流拉，把后续数据也交给它，让 decoder 自己拒绝 EOS 之后的数据。这里不是读到结束标记后只关 socket 当成功；EOS 后的非空尾字节和错误当下不再伪装成结束。空块是否出现由传输实现决定，不要根据测试用的“一个 chunk 一批”推断生产实际批次边界。

### 六是解码输出与缓冲余量是两本账

`next_batch` 的条件是 `while !self.finished`。如果 chunk 非空，就调 `self.decoder.decode(&mut self.chunk)`。返回 `Some(batch)`，则 `batches += 1`、`rows += batch.num_rows() as u64` 后立即交出。Zip 全集中解释是“一次交一批”，不意味着解码器必须一次吃掉全部输入。Arrow decoder 自行推进 chunk 中已消费的前缀，未消费字节可再调一次 decode；因此同一个网络块可能生成几个批次，不能因“这是一批”而丢弃余量。若 decode 返回 None，循环再试，空的才调用 `next_buffer`。后面的首批或后续批都进这套循环；流被调用者停止消费时，后段不会由这里抢先读完。

### 七是把“正常结束”和“提前结束”分开

`framing.next_buffer()` 返回 `Ok(None)` 或 `Err(FramingError::Interrupted(error))`。前者表示帧层没有更多可以读取的字节。不能把 Ok(None) 一律当成功：模块注释说明 `StreamDecoder::finish()` 也接受停在消息之间的输入，因为 Arrow 格式允许写者通过关闭流结束。客户端这里要求 EOS。因此用 `read_end_of_stream(&mut self.decoder)`：既调 `finish()`，又要求再喂一个零字节会报错。最后这一行为 `gone()/stop okay` 的一个组合条件，是一次探测，不是修改 `finished` 标记的开关。只有两个条件都为真才 `self.finished = true`，继续 while 并返回 `Ok(None)`。否则调用 `self.interrupted(...)`，若源层已报一次 interrupted 则传 `FramingError::Interrupted(error)`，保证原传输错误仍可追溯。

### 八是请求失败前移，结果流失败留在批间

`read_ipc_stream` 构造 body 后先 `let first = body.next_batch().await?`。如果首批之前发生校验错误、断流或缺少 EOS，调用者拿不到一个可以掩盖失败的已建流。如果调用者得到成功，随后用持有返回流；它拿到首批后，源码取 `body.decoder.schema()` 来构造 `RecordBatchStreamAdapter`，若读取结果没有 schema（只含 EOS 的空体并非如此，源码注释说 schema 是第一条消息）返回 `Error::Http`。首批通过 `futures::stream::iter(first.map(Ok))` 串联余下 `try_unfold` 部分，对外统一映射成 `DataFusionError::External`。所以被 DataFusion 计划包装的向量查询也要检查此 `ResponseInterrupted`，不是所有任务都是 Want 失败。

### 九是上下文归属于错误，不是自动重试指令

`IpcStreamBody::interrupted` 拼 `Error::ResponseInterrupted`，字段接 `request_id: self.request_id.clone()`、已读 `batches`、`rows`、`table_version` 和 `source.into()`。对网络错误、帧层读不足、没有 EOS、以及尾部发现异常，每条各自保原来的错误类型；把这一组信息合并成“解析失败”会失去有用的区分。内置集成测试模拟代理把服务端中止转换成正常 chunked 结束，此时即使传输看起来正常，缺了标记的也是 `ResponseInterrupted`。另一条测试在第一帧发送完成阻断后，明确断言服务端只收到一次查询，不把已经开始交付结果的失败当成可以透明重新跑一遍的请求。请求头之前的 503 才由更早的发送重试层处理，不能混为一谈。

### 十是边界由界定职责的地方保住

`StreamDecoder` 由 `arrow_ipc` 提供，本模块不重建它内部的字典或压缩布局。此处自研的是外层组帧和客户端解码循环：检查不可信长度、转交 EOS 之后的残留、防止一个响应流积压整份结果。`support_multi_vector` 等分支或服务器能力协商不在本页展开。头字段读取与普通 HTTP 状态检查由调用方 `read_arrow_response` 承担，`resolve_arrow_ipc_framing` 挑流或 file。结果流中的 `DataFusionError::External` 是外部层包装；看根因时沿其下钻，不应把解包异常解释成新的 EOF。对外调用者不要用批次已到就“足以结束”来抵消无 EOS 的终态。

## 一次操作里数据怎么变

假设服务端发来一个带 schema、两个小批次的流，分成多个发送块，其中有一块刚好装着“第一批的尾”与“下一批的头”。这只是走查的示例，实际切点由服务器和传输决定。

1. 首个块未含全四字节时，`Frame::Header.read` 增加；已经收到的前缀经 `next_buffer` 给 decoder。循环读下去；schema 对应的消息可以零数据体，所以先读它不代表 query 已经返回了一批数据。
2. 下一批的数据体还在传输。`chunk` 收到尾段并被 decode 消费，返回第一个 RecordBatch。`IpcStreamBody.chunk` 仍有后面批次的字节；一次交付后 `batches` 从零变一，`rows` 加实际行数，finished 仍为假。
3. 调用者再次 poll。`next_batch` 不因 `self.chunk` 非空而向网络 await，而是直接 decode，可能立刻拿第二个 RecordBatch。第二个批次超过当前块的尾部则由帧层填足，再继续解码。
4. 随后出现全零头，状态到 End。多余尾字节或后来到源流的数据继续给 decoder；EOS 后任意输入的错误仍应向上传播。若正常识别出 EOS，结束时返回 `Ok(None)`，不会把已交付批次改写成空。
5. 如果在第二个批次完整到达前连接出问题，前一批已经交付，后一次尝试返回 `ResponseInterrupted`。它包含此前交付的数，不是失败批已经不需要补完的暗示；整份查询结果没有被宣布完整。一个原流错误例子是：服务端给出首批后断开，调用者先得到可消费的行，下一次 `next()` 的错误里仍能带原始连接重置原因，`batches=1`、`rows=2` 与表版本保持关联。测试还展示服务端调用方把中止写成一个正常 HTTP End；上层仍因缺 IPC EOS 判为中断。相反，若首批前已经失败，构造调用就返回错误，不会留一个成功对象再靠“空结果”解释。这个区别让客户端能把“成功但只有零行”和“响应在结果没说完时断了”分开处理。

## 关键取舍

| 选择 | 收益 | 代价或边界 |
|---|---|---|
| 独立 `IpcFraming` | 不累积全长临时缓冲；可复用既有 chunk | 必须维护 Header、Metadata、Body 的进度和长度核对 |
| 短前缀立即转交 | 让零数据体批次不被迟到信息挡住 | 交给解码器的字节不等于完整独立消息 |
| 直接切 Buffer，或者在不足时复制 | 足够大的块借用切片；小项避免无谓拷贝 | 仍有一个待解码 chunk、所收前缀和 decoder 自己的状态 |
| 以 EOS 和再次探测共同确认结束 | 拒绝把提前关闭读成成功但较短的查询 | 依赖 decoder 的特定 API 行为，需测试锁定 |
| 首批前 await，后续扩展成流 | 首个请求状态明确，后续批次仍可边收边处理 | 首个批次的等待仍可能长；停止消费后的行为由调用方驱动 |

## 边界与常见误解

- **“流增量”不等于省掉所有等待。** `read_ipc_stream` 本身先 await 首批，所以建流可能仍在等完整的第一批。拿到返回流后不会自动跑完全部结果；未返回的批次和余量还在流中。
- **“每批只留当前批次”是内存上界动机，不是精确到一字节的承诺。** 源码限制的是持有当前 chunk 和解码器状态，Arrow 缓冲区、未消费 chunk 与前缀都存在。当前 RecordBatch 被用户自行收集到 Vec 则内存又转由消费者控制。
- **EOS 与 HTTP chunk 的 0 长度不同层。** HTTP 正常的 chunked 终止只说明响应体结束；上面层还要验证 Arrow 的零长度消息。转发过200字节但仍缺少 IPC 标记，依然可能被拒绝。
- **成功读到一批，并不证明整个结果会成功。** 中断错误保留已读计数；更早的请求重试并不追认中途重跑可恢复状态。面向用户的“只收第一批”应配取消或显式停下来，不能误当服务器完整结果。
- **不把文件式和流式混写。** 服务端不认识流式 Accept 时可以回 Arrow file，此时客户端整份接收，再由 `FileReader` 给出批次；这条路径的尾信息不在开头，所以不能要求它在文件尾到达前也增量解码。反之，流式后备也可能把同一网络块拆成几批，或把一批跨多个块拼起来。
- **两个媒体类型只是请求偏好。** `QUERY_ACCEPT` 给流式较高偏好，并非以扩展名判断。`read_arrow_response` 读 Content-Type 后在分派处出错时，还没有进入 `read_ipc_stream` 的分块逻辑。设计测试和观测时应把这一层与 EOS 检查分开记录，才能定位错误归属。

## 源码落点

- `rust/lancedb/src/remote/table/ipc_stream/framing.rs`：`IpcFraming`、`Frame`、`FramingError` 与长度切帧测试。
- `rust/lancedb/src/remote/table/ipc_stream.rs`：`read_ipc_stream`、`IpcStreamBody`、`next_batch`、`read_end_of_stream`，以及任意分块、缺 EOS、尾随字节和查询集成测试。
- `rust/lancedb/src/remote/table.rs`：`read_arrow_response`、`QUERY_ACCEPT`、响应头读取与流式/文件分派。

<figure class="wiki-viz" data-viz="lancedb-ipc-frame-layout" data-kind="array-segments" data-title="长度头、元数据与消息体：帧切分的四个状态"></figure>
<figure class="wiki-viz" data-viz="lancedb-ipc-decode-steps" data-kind="step-machine" data-title="从字节块到记录批次：chunk 与解码器的推进"></figure>
<figure class="wiki-viz" data-viz="lancedb-ipc-end-branches" data-kind="flow-chart" data-title="流式与文件式分路，以及流式尾部的拒绝分支"></figure>

## 参考

- [Arrow IPC stream framing](https://arrow.apache.org/docs/format/Columnar.html#encapsulated-message-format)：长度头、对齐与结束标记的线格式背景。
- [Arrow IPC 读解码](https://arrow.apache.org/rust/arrow_ipc/reader/struct.StreamDecoder.html)：套件负责解码压缩和消息到批次，不决定 HTTP 读取策略。
- 远端传输与结果流的调用位置见上面的源码落点。

## 与主核 / AI 的关系

此机制在 Rust 客户端的远端层，而非 Lance 数据集内核或 AI 生成代码。内核的存储和计算由服务端承担；客户端负责让已返回的 Arrow 批次尽早交给 DataFusion 或上层查询消费。对 RAG 服务，这允许边收、边加工或边评测更早到达的结果；如果应用要求“全数成功才可用”，就必须读完并确认流正常收尾。涉及远端快照和跨读版本约束属于相邻缓存一致性机制，不能把客户端一次 `next()` 当作整个查询已经固定在同一快照的证明。
