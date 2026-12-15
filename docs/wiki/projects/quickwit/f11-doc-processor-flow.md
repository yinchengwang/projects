---
project: quickwit
feature: doc-processor-flow
title: DocProcessor 的文档流：从原始字节到可索引文档的分发口
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-indexing/src/actors/doc_processor.rs
    symbols: [DocProcessor, DocProcessorCounters, process_raw_doc, process_json_doc, parse_raw_doc, JsonDocIterator]
  - path: quickwit/quickwit-indexing/src/models/processed_doc.rs
    symbols: [ProcessedDoc, ProcessedDocBatch, IN_FLIGHT_INDEXER_MAILBOX]
  - path: quickwit/quickwit-indexing/src/models/raw_doc_batch.rs
    symbols: [RawDocBatch, IN_FLIGHT_DOC_PROCESSOR_MAILBOX, for_test]
  - path: quickwit/quickwit-doc-mapper/src/doc_mapper/doc_mapper_impl.rs
    symbols: [DocMapper, doc_from_json_obj, timestamp_field_name]
---

# DocProcessor 的文档流：从原始字节到可索引文档的分发口

## 先讲个场景

一个 Kafka source 拉回一批日志，四条原始消息里藏着两处坏数据：一条根本不是合法 JSON，另一条 JSON 能解析、但少了索引配置里声明为必需的 `timestamp` 字段。如果处理逻辑是「一条坏、整批退」，那么下游索引器永远看不到这批消息里的两条好文档，checkpoint 也会卡在批首反复重试——坏文档把好文档一起拖死。

Quickwit 的做法是把转换做成一道有出口分叉的流水线：`DocProcessor` 收到 `RawDocBatch` 后逐条解析，好文档变成 `ProcessedDoc` 进入下游批次，坏文档只被记进计数器并打一条限流告警，随后被丢弃；整批的 `checkpoint_delta` 原封不动随批次下传。于是「坏文档不阻断整批摄入」不是一句运维口号，而是这段代码里一个明确的 `match processed_doc_result`：成功分支 `push`，失败分支 `record_error`，两条路都不 `return Err`。这一页就是把这条文档流拆开：原始字节怎么变成 tantivy 文档、分区键在哪一步算出来、指纹与时间戳为什么必须在这一层抽出来、以及失败计数为什么按「整个 raw doc 的字节数」而不是「坏文档自己的字节数」统计。

## 一句话职责

`DocProcessor` 是 source 与 `Indexer` 之间的转换 actor：它对每个 `RawDocBatch` 逐条调用 `parse_raw_doc` 与 `process_json_doc`，把 JSON / OTLP / 纯文本等输入统一变成携带 `doc`、`partition`、`timestamp_opt`、`fingerprint_opt`、`num_bytes` 的 `ProcessedDoc`，把成功文档装进 `ProcessedDocBatch`（原样携带 checkpoint delta 与 `force_commit`）发给 `Indexer`，把失败文档按错误类别计入 `DocProcessorCounters` 并跳过。

## 机制是什么

### 它在八段流水线里的确切位置

在 `IndexingPipeline` 派生的 actor 链里，数据方向是 `SourceActor → DocProcessor → Indexer → IndexSerializer → Packager → Uploader → Sequencer → Publisher`。`DocProcessor` 是第二段，夹在拉取与写入之间。它的构造参数里攥着一个 `Mailbox<Indexer>`，这就是唯一出口：处理完的批次不会回传给 source，也不会直接落盘，只会 `send_message` 给索引器。

它的几个运行参数都写在 `Actor` 实现里：邮箱容量是 `QueueCapacity::Bounded(10)`，运行时是 `RuntimeType::Blocking`，`yield_after_each_message()` 返回 `false`。这三条合起来的意思是：上游最多能往它的邮箱里堆十个批次，处理是同步阻塞式的 CPU 工作，而且 actor 不会在每条消息之后主动让出调度权——转换被当成一件「做完一整批再让位」的事。

### 一条原始消息的三次形态变化

`RawDocBatch` 里的每个元素都是 `Bytes`，也就是一段未经解释的原始字节。它先经 `parse_raw_doc` 变成 `JsonDocIterator`，迭代出的每一项是 `Result<JsonDoc, DocProcessorError>`；`JsonDoc` 里装着 `JsonObject` 与 `num_bytes`。随后 `process_json_doc` 把它包成 `JsonValue::Object`，交给 `DocMapper::doc_from_json_obj` 编译成 tantivy 文档并同时算出分区键，再补上时间戳与指纹，最终成为 `ProcessedDoc`。

这里有一处容易忽略的细节：`parse_raw_doc` 返回的不是单个结果，而是一个迭代器。对普通 JSON 与纯文本，`JsonDocIterator::One` 里只有一个 `Option<Result<…>>`；对 OTLP 日志与追踪，它分别是 `Logs(JsonLogIterator)` 与 `Spans(JsonSpanIterator)`，一条原始 protobuf 消息可以展开成很多条 `JsonDoc`。所以「一批里的文档数」在源与目的两侧并不相等——一个 raw doc 可能贡献零条、一条或多条 `ProcessedDoc`，但 checkpoint delta 是按原始批次的位点区间记的。

<figure class="wiki-viz" data-viz="quickwit-docprocessor-parse-branch" data-kind="flow-chart" data-title="DocProcessor 的解析与转换分叉：成功进入下游批次，失败只记计数"></figure>

### 失败被分类，而不是混成一个「坏文档」

`DocProcessorError` 有五个变体：`DocMapperParsing`（`doc_from_json_obj` 拒收）、`JsonParsing`（JSON / UTF-8 解析失败）、`OltpLogsParsing`、`OltpTracesParsing`，以及只在 `vrl` feature 下存在的 `Transform`。五个变体各自对应 `DocProcessorCounters` 里的一个独立计数器：`valid`、`doc_mapper_errors`、`json_parse_errors`、`otlp_parse_errors`、`transform_errors`，外加一个覆盖好坏全部字节的 `num_bytes_total`。

`record_error` 用一次 `match error` 把变体映射到对应计数器；`record_valid` 则累加 `num_bytes_total` 并递增 `valid`。源码注释说这些文档被「partitioned into 5 categories」，但下面逐行列了六项（把 valid 写了两遍）——这是注释与代码的小漂移，真正以字段为准：`num_invalid_docs()` 把四类错误相加，`num_processed_docs()` 把五类全加。运维看板若按「类别数」做假设，会在这里多算一个。

### 为什么坏文档不阻断整批

关键在于 `Handler<RawDocBatch>` 的循环体。它先检查 `publish_lock.is_dead()`，锁死了就直接返回 `Ok(())`——这是一次无声丢弃，连计数都不记。循环里对每个 raw doc 取一次 `ctx.protect_zone()`，调 `process_raw_doc`，再 `ctx.record_progress()`。注意：无论这批里多少条失败，`handle` 的返回值都是 `Ok(())`；失败早已在 `process_raw_doc` 内部被消化成计数。循环结束后，它用收集到的（可能为空的）`processed_docs`、原始的 `checkpoint_delta` 与原始的 `force_commit` 构造 `ProcessedDocBatch`，发给索引器。

这意味着 checkpoint 推进的是**读取位点**，不是「成功入库数」。即使一批四条里三条坏、一条好，下游收到的批次仍带完整位点区间；后续发布时 checkpoint 会越过那三条坏文档，它们不会被反复重读。真正的「空批」兜底在索引器侧：若分区缓冲为空但 checkpoint delta 非空，索引器会发一个 `EmptySplit`，源码注释写明目的是「avoid reprocessing the same faulty documents」。把这条链路连起来看，才能理解「丢文档但不卡管道」是有意设计，不是遗漏。

### 分区键在解析阶段就被固定下来

`process_json_doc` 调用 `doc_from_json_obj(json_obj, num_bytes as u64)`，一次拿到 `(partition, doc)` 二元组。分区键来自 `DocMapper` 内部的 `partition_key.eval_hash(&json_obj)`，与 tantivy 文档在同一遍里构造出来。这个顺序很重要：`ProcessedDoc` 已经带着 `partition: u64`，下游 `Indexer` 只需按这个整数把文档投到对应的 `IndexedSplitBuilder`，不必重新解析 JSON、也不必重新计算路由表达式。路由逻辑因此只存在于 doc-mapper 一处，写路与读路共用同一份编译后的映射对象。

### 时间戳与指纹都是「顺手」抽出来的

`DocProcessor::try_new` 在构造期就调 `extract_timestamp_field(&doc_mapper)`：若映射没声明 timestamp 字段，得到 `None`，后续 `extract_timestamp` 直接返回 `Ok(None)`；若声明了，就在 schema 里 `get_field`，找不到就报「failed to find timestamp field in schema」。声明存在但文档里缺失时，`get_first(...).and_then(as_datetime)` 得不到值，转成 `DocParsingError::RequiredField("timestamp field is required")`，这条文档归入 `doc_mapper_errors`。

指纹同理：`fingerprinter_opt` 在 `process_json_doc` 里对 `JsonValue::Object` 求一次 `fingerprint`，结果塞进 `fingerprint_opt`。它不参与索引写入决策，而是给下游 `DocIdClusterer` 做文档聚类用。两个字段都放在 `ProcessedDoc` 里随文档一起走，是为了让后面几段 actor 不再碰原始 JSON。

<figure class="wiki-viz" data-viz="quickwit-docprocessor-processed-layout" data-kind="struct-layout" data-title="ProcessedDoc 的五个字段：文档体、时间戳、指纹、分区键与字节数"></figure>

## 数据结构长什么样

### DocProcessor 自己只有八个字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `doc_mapper` | `Arc<DocMapper>` | 编译后的字段映射与路由表达式，负责 JSON 到 tantivy 文档的转换 |
| `indexer_mailbox` | `Mailbox<Indexer>` | 唯一出口，发送 `ProcessedDocBatch` |
| `timestamp_field_opt` | `Option<Field>` | 构造期从 schema 解析出的时间戳字段号 |
| `fingerprinter_opt` | `Option<Fingerprinter>` | 可选指纹器，给文档聚类用 |
| `counters` | `Arc<DocProcessorCounters>` | 可观测状态，逐类别计数 |
| `publish_lock` | `PublishLock` | 发布锁；死了就跳过整批 |
| `transform_opt` | `Option<VrlProgram>` | 仅 `vrl` feature 下存在，做 VRL 变换 |
| `input_format` | `SourceInputFormat` | 决定走 JSON / OTLP / 纯文本哪条解析分支 |

八个字段里没有一个可变缓存、没有一批「待处理」文档、也没有重试队列。`DocProcessor` 是无状态转换器：每个批次进来，处理完立刻发出去；唯一的跨批状态是计数器与发布锁。

### RawDocBatch 与 ProcessedDocBatch 是一对镜像

两个批次结构形状几乎一样：都有一个 `Vec`（分别是 `Vec<Bytes>` 与 `Vec<ProcessedDoc>`）、一个 `SourceCheckpointDelta`、一个 `force_commit: bool`，以及一个 `_gauge_guard`。两者都在注释里写着「Do not directly append documents to this vector; otherwise, in-flight metrics will be incorrect」——批次构造时按文档字节数之和创建 `GaugeGuard`，用来维护在途字节量指标；直接往向量里塞文档会让指标与实际脱节。

`RawDocBatch::new` 用 `IN_FLIGHT_DOC_PROCESSOR_MAILBOX` 建 guard，`ProcessedDocBatch::new` 用 `IN_FLIGHT_INDEXER_MAILBOX` 建 guard。两个 gauge 名字不同，分别挂在两段邮箱上，于是在途字节从上游邮箱转到下游邮箱的过程是可观测的。`ProcessedDocBatch` 的求和用的是每个 `ProcessedDoc.num_bytes`，而 `RawDocBatch` 用的是每段 `Bytes.len()`——对 OTLP 这种「一条 raw doc 展开成多条」的输入，两侧的总字节数口径并不完全一致。

### JsonDoc：解析后的中间形态

`JsonDoc` 是私有结构，只有 `json_obj: JsonObject` 与 `num_bytes: usize` 两个字段。它可以从 `JsonValue` 构造，但只接受 `JsonValue::Object`，其他形态报「document is not an object」；在 `vrl` feature 下还能从 `VrlDoc` 构造：把 `vrl_value` 序列化成 `JsonValue` 再走同一道检查。这道「必须是对象」的约束是 `doc_from_json_obj` 的前置条件——映射树按字段名取值的逻辑无法作用于数组或标量。

### ProcessedDoc：下游真正消费的单元

`ProcessedDoc` 的五个字段各司其职：`doc` 是已经按 schema 编好的 `TantivyDocument`，下游只会调 `add_document`；`partition` 是路由整数；`timestamp_opt` 供索引器更新 `SplitAttrs.time_range`；`fingerprint_opt` 供 `DocIdClusterer` 聚类；`num_bytes` 既进 `SplitAttrs.uncompressed_docs_size_in_bytes`，又作为批次 gauge 的增量来源。有意思的是它手写的 `Debug` 实现刻意不打印 `doc`，只打印时间戳、指纹、分区与字节数——调试日志里看不到原文，避免把用户数据打进日志。

### 五类计数器的口径

`DocProcessorCounters` 里 `num_bytes_total` 统计「经过处理器的全部字节」，包括好文档与坏文档；`valid` 及四类错误各自统计文档条数与对应字节数。每个计数器都同时挂了两个 Prometheus 指标：`PROCESSED_DOCS_TOTAL` 与 `PROCESSED_BYTES`，标签里有 `index` 与 `docs_processed_status`。`index_label` 会对索引名做处理，避免高基数标签直接爆炸。

<figure class="wiki-viz" data-viz="quickwit-docprocessor-batch-steps" data-kind="step-machine" data-title="一次 RawDocBatch 在 DocProcessor 里的五步推进"></figure>

## 怎么实现的

### 第一步：构造期锁定时间戳字段并编译 VRL 程序

`try_new` 先取 `extract_timestamp_field(&doc_mapper)`。若映射没配 timestamp，后续所有文档的 `timestamp_opt` 都是 `None`，索引器侧的时间范围也就永远为 `None`；若配了但 schema 里找不到字段，构造直接失败。紧接着是一句 feature 闸门：未编译 `vrl` 却传了 `TransformConfig`，就 `bail!("VRL is not enabled: please recompile with the vrl feature")`——变换不是可选降级，而是必须重编译。

### 第二步：按输入格式分派解析器

`try_into_json_docs` 是一个 `match input_format`：`Json` 用 `serde_json::from_slice::<JsonObject>`，一次解析一段；`OtlpLogsJson` / `OtlpLogsProtobuf` / `OtlpTracesJson` / `OtlpTracesProtobuf` 分别进 `parse_otlp_logs_json` 等四个解析器；`PlainText` 先 `String::from_utf8`，再包成只有 `plain_text` 一个键的 JSON 对象。UTF-8 失败会转成 `JsonParsing`，所以纯文本输入里的非法字节也会变成一条被跳过的坏文档。

### 第三步：VRL 变换插在解析与映射之间

开了 `vrl` feature 时，`parse_raw_doc` 不再直接走 `try_into_json_docs`，而是先 `try_into_vrl_doc`：JSON 解析成 `VrlValue`，纯文本包成 `{plain_text: bytes}`；OTLP 四种格式在这里直接 `panic!("OTP logs or traces do not support VRL transforms")`——注意源码里的 `OTP` 拼写。得到 `VrlDoc` 后调 `vrl_program.transform_doc`，再把结果 `try_from_vrl_doc` 转回 `JsonDoc`。所以变换发生在「原始形态 → JSON 对象」之后、`doc_from_json_obj` 之前：字段映射看到的永远是变换后的对象。

### 第四步：一条文档的成功与失败

`process_raw_doc` 的核心是一个 `for` 加一个 `match`。`json_doc_result.and_then(|json_doc| self.process_json_doc(json_doc))` 把「解析」与「映射」串成一条 Result 链：解析失败就不再映射，映射失败就带着 `DocMapperParsing` 出来。`Ok(processed_doc)` 分支记 `record_valid(processed_doc.num_bytes as u64)` 并 push；`Err(error)` 分支打 `rate_limited_warn!(limit_per_min = 10, ...)`，再 `record_error(error, num_bytes as u64)`。

这里的 `num_bytes` 是外层 raw doc 的长度，不是这条 `JsonDoc` 自己的长度。对一条 raw doc 展开成多条 OTLP 日志的场景，其中一条坏记录会让 otlp 错误计数加上**整条原始消息**的字节数，而成功记录各自按自己的 `num_bytes` 计入 valid。这是计数口径上的一个真实不对称，读监控时要记牢。

### 第五步：批次发出与成功收尾

循环结束后，`ProcessedDocBatch::new` 按成功文档重算 gauge，再 `ctx.send_message(&self.indexer_mailbox, processed_doc_batch).await?`。这里的 `?` 是整批唯一可能失败的地方：若下游邮箱已关闭，actor 以 `ActorExitStatus::DownstreamClosed` 退出，而不是部分发送。正常退出时，`finalize` 只在 `Quit` 或 `Success` 两个状态下给索引器补一条 `send_exit_with_success`；被杀、失败或 panic 时不补，让下游靠 kill switch 或监管层一起收尾。

### 第六步：发布锁的两次转发

`NewPublishLock` 消息会同时更新自己的 `publish_lock` 并转发给索引器。锁死有两种后果：`Handler<RawDocBatch>` 里直接跳过整批；`Handler<NewPublishLock>` 里仍然转发，让下游也把当前 workbench 清掉。锁不是错误信号，而是「这一代管道已经被新的一代取代」的标记——旧批次继续处理没有意义，所以选择静默丢弃。

## 一次操作里数据怎么变

拿前面那批四条消息举例：两条好 JSON、一条非法 JSON、一条缺 timestamp 的 JSON，checkpoint 区间是 `0..4`。先看输入侧：`RawDocBatch` 里装的是四段未解释的 `Bytes`，只有长度和位点区间是确定的——单看这四条字节，谁也不知道哪条会解析失败、哪条缺字段。处理器不会预先扫描一遍再决定策略，而是一边遍历一边分流：每取一条就进一次 `protect_zone`，解析、映射、计数、push 或跳过，随后记一次进度，再取下一条。所以「好/坏」的判定是逐条发生的，批次的最终形态要等循环走完才揭晓。

| 步 | 输入 | 结果 | 计数变化 | 批次内容 |
|---|---|---|---|---|
| 0 | 收到 `RawDocBatch(0..4)` | 检查 `publish_lock` 未死 | — | 尚未构造 |
| 1 | 第 1 条合法 JSON | `doc_from_json_obj` 出 `(partition, doc)`，取到时间戳 | `valid +1` | 1 个 `ProcessedDoc` |
| 2 | 第 2 条合法 JSON | 同上，若配了指纹器再算 `fingerprint_opt` | `valid +1` | 2 个 |
| 3 | 第 3 条是 `{` | `serde_json` 报 `JsonParsing` | `json_parse_errors +1`，`num_bytes_total` 加该 raw doc 长度 | 仍 2 个 |
| 4 | 第 4 条缺 timestamp | `extract_timestamp` 报 `RequiredField` | `doc_mapper_errors +1` | 仍 2 个 |
| 5 | 批次收尾 | `ProcessedDocBatch::new(2 docs, 0..4, force_commit)` | gauge 按两个好文档字节数设置 | 发给 `Indexer` |

第 5 步之后，下游索引器把两条文档按 `partition` 投进各自的 `IndexedSplitBuilder`，但 checkpoint delta 覆盖的是 `0..4`。等这批 split 发布时，位点直接推进到 4；那两条坏文档不会再被读一次。这是「坏文档不会阻断整批，也不会无限重试」的完整闭环。

再看一个 OTLP 的例子：一条 protobuf 消息里有三条日志，其中一条缺字段。`JsonDocIterator::Logs` 会迭代出三个 `JsonDoc`，前两个的 `num_bytes` 是各自解析出的字节数；第三个失败时 `record_error` 记的是整条 protobuf 消息的长度。于是 `otlp_parse_errors` 的字节数可能大于三条好文档字节数之和——这不影响正确性，只影响监控读数。

### 三处「原样透传」

`checkpoint_delta` 与 `force_commit` 完全不改；`publish_lock` 的更新靠独立消息而不是夹带在批次里；`input_format` 在构造期定死，运行期不随消息变化。这三处透传让 `DocProcessor` 保持成一个纯函数式的转换器：它只决定「哪些文档进下游」，不决定「位点走到哪」「何时提交」「下一个锁是什么」。

## 关键取舍

### 取舍一：逐文档丢弃，而不是整批失败

把错误压在单文档层，换来的是坏数据不会卡住管道；代价是错误只在计数器与限流日志里留下痕迹，调用方收不到任何 `Err`。想追查某条文档为什么消失，只能靠 `docs_processed_status` 标签下的计数与源端原始数据对照。这是一个「可用性优先于可追责性」的选择。

### 取舍二：checkpoint 按读取位点推进，不按成功数

如果 checkpoint 只覆盖成功文档，一条永久坏数据会让位点永远卡住；现在的做法是覆盖整个拉取区间，代价是坏文档被永久跳过。源码在索引器的 `EmptySplit` 路径上明确写了理由，说明这不是疏忽，而是为了「avoid reprocessing the same faulty documents」。

### 取舍三：转换放在独立 actor，而不是塞进 source

`SourceActor` 只管拉取与位点，`DocProcessor` 只管转换，`Indexer` 只管写入。拆开的收益是三段可以用不同运行时、不同邮箱容量独立调参（`DocProcessor` 是 `Bounded(10)` + Blocking，`Indexer` 也是 `Bounded(10)` + Blocking，但职责完全不同）；代价是多一次邮箱转发与一次 `ProcessedDocBatch` 的构造开销。

### 取舍四：VRL 失败即 panic，而不是跳过

OTLP 输入配 VRL 变换时源码直接 `panic!`，没有降级路径。这与逐文档丢弃的宽容态度相反：配置层面的不兼容被视为编程错误，必须在测试期暴露，而不是运行期悄悄丢数据。

## 边界与常见误解

**误解一：以为一条坏文档会让整批失败。** 不会。`process_raw_doc` 内部用 `match` 消化错误，`Handler<RawDocBatch>` 无论有多少坏文档都返回 `Ok(())`；只有下游邮箱关闭才会通过 `?` 让 actor 退出。

**误解二：以为 checkpoint 只推进成功文档数。** 它原样携带 `RawDocBatch.checkpoint_delta`，覆盖整个读取区间。坏文档被跳过而不是重试，靠的是这个位点语义。

**误解三：以为 `ProcessedDoc.num_bytes` 就是原始消息长度。** 对普通 JSON 是；对 OTLP 展开出的多条记录，每条有自己的 `num_bytes`，而错误路径记的是整条 raw doc 的长度。两个口径在监控里会不一致。

**误解四：以为 `publish_lock` 死了会报错。** 不会。`Handler<RawDocBatch>` 检查到 `is_dead()` 直接 `Ok(())` 返回，既不下发也不计数——这是静默丢弃。

**误解五：以为时间戳缺失一定在 `DocProcessor` 被拒。** 只有当映射显式声明了 timestamp 字段时才会；`timestamp_field_opt` 为 `None` 时，`extract_timestamp` 直接返回 `Ok(None)`，文档照常进入下游，只是 split 的 `time_range` 不会被更新。

**误解六：以为 `DocProcessor` 会自己决定何时提交 split。** 它只透传 `force_commit`，真正触发提交的是 `Indexer` 的 `CommitTrigger`（内存阈值、文档数、超时等），见 f12。

**误解七：以为 `ProcessedDoc` 里还留着原始 JSON。** 没有。文档已经被 `doc_from_json_obj` 编成 `TantivyDocument`，路由、时间戳、指纹都在同一次转换里算好；下游 actor 只消费这些派生字段，不再解析 JSON。这也是 `ProcessedDoc` 的手写 `Debug` 敢不打印文档体的原因——它手里已经没有可打印的原文对象了。

**误解八：以为邮箱里的十个字符是「十批必然被处理」。** `QueueCapacity::Bounded(10)` 只是背压上限；真正决定何时推进的是 actor 的调度与 `yield_after_each_message() == false`。一批消息进来后，actor 会把整批处理完再让出，所以邮箱里的积压量与 CPU 占用之间没有线性关系。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-indexing/src/actors/doc_processor.rs` | `DocProcessor` | 转换 actor 本体，八个字段与 `Actor` 实现 |
| `quickwit/quickwit-indexing/src/actors/doc_processor.rs` | `process_raw_doc` | 逐 raw doc 解析、成功 push / 失败记数 |
| `quickwit/quickwit-indexing/src/actors/doc_processor.rs` | `process_json_doc` | 调 `doc_from_json_obj`，组装 `ProcessedDoc` |
| `quickwit/quickwit-indexing/src/actors/doc_processor.rs` | `parse_raw_doc` | 六种输入格式与 VRL 变换的分派 |
| `quickwit/quickwit-indexing/src/actors/doc_processor.rs` | `JsonDocIterator` | 一条 raw doc 展开成零条或多条 JSON 文档 |
| `quickwit/quickwit-indexing/src/actors/doc_processor.rs` | `DocProcessorCounters` | 五类文档计数与字节统计 |
| `quickwit/quickwit-indexing/src/models/processed_doc.rs` | `ProcessedDoc` | 下游消费的五个字段与手写 `Debug` |
| `quickwit/quickwit-indexing/src/models/processed_doc.rs` | `ProcessedDocBatch` | 文档、checkpoint、force_commit 与 gauge guard |
| `quickwit/quickwit-indexing/src/models/raw_doc_batch.rs` | `RawDocBatch` | 上游原始批次与 `IN_FLIGHT_DOC_PROCESSOR_MAILBOX` |
| `quickwit/quickwit-doc-mapper/src/doc_mapper/doc_mapper_impl.rs` | `doc_from_json_obj` | 同遍产出分区键与 tantivy 文档 |
| `quickwit/quickwit-doc-mapper/src/doc_mapper/doc_mapper_impl.rs` | `timestamp_field_name` | 构造期解析时间戳字段 |

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit-indexing/src/actors/doc_processor.rs` 与 `models/processed_doc.rs` 是本文所有符号的出处。
- [Quickwit 索引配置文档](https://quickwit.io/docs/configuration/index-config)：`timestamp_field`、`mode`、`dynamic` 与分区表达式如何声明。
- [tantivy 文档与 Schema](https://github.com/quickwit-oss/tantivy)：`TantivyDocument`、`Field`、`Schema` 的定义与用法。
- [Quickwit 的 VRL 变换文档](https://quickwit.io/docs/configuration/indexing-rules)：`TransformConfig` 与 `VrlProgram` 的使用边界。

## 与主核 / AI 的关系

主核（`engine/db/`）的写入路径没有「解析失败就跳过」这一层：SQL 层把类型错误直接抛给客户端，事务要么整体提交要么整体回滚。Quickwit 的 `DocProcessor` 选了另一条路——日志摄取场景下，坏数据是常态，宁可丢几条也不能让管道停摆。五条工程启示：

1. **把错误分类做成字段，而不是日志字符串。** 五个 `DocProcessorError` 变体各自对应一个计数器与一个 Prometheus 标签，运维能直接画出「哪类坏数据变多」的曲线；只打日志等于放弃可观测性。
2. **位点语义要和业务语义分开。** checkpoint 记的是「读到哪」而不是「成功多少」，这样跳过坏文档后位点仍能前进。把两者混成一件事，就会在坏数据上无限重试。
3. **中间结构要把下游要用的东西全带上。** `ProcessedDoc` 提前算好分区键、时间戳、指纹，后面五段 actor 都不必再碰原始 JSON；这是用一点构造期成本换整条链路的简化。
4. **静默丢弃要有明确标记。** `publish_lock` 死了就跳过，不报错也不计数——这类路径必须在文档里写清，否则排障时会把它误判成「数据丢了但没统计」。
5. **配置级不兼容应当硬失败。** OTLP + VRL 直接 panic，而文档级错误只丢一条：两者的严重性不同，处理方式也应当不同。把这两种错误混用同一种策略，要么让配置错悄悄生效，要么让一条坏日志打断整条管道。
