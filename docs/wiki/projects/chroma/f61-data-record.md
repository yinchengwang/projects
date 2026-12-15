---
project: chroma
feature: data-record
title: DataRecord 文档记录模型：一条记录的四字段与分段落盘
page_type: feature
schema_version: 2
refs:
  - path: rust/types/src/data_record.rs
    symbols: [DataRecord, get_size]
  - path: rust/segment/src/blockfile_record.rs
    symbols: [RecordSegmentWriterShard, RecordSegmentFlusherShard, RecordSegmentReaderShard, construct_and_set_data_record]
  - path: rust/blockstore/src/arrow/block/value/data_record_value.rs
    symbols: [DataRecordStorageEntry, ArrowWriteableValue, ValueBuilderWrapper]
  - path: rust/blockstore/src/arrow/block/delta/data_record.rs
    symbols: [DataRecordStorage, add, split_internal]
  - path: rust/blockstore/src/memory/storage.rs
    symbols: [Writeable, Readable, data_record_id_storage]
  - path: rust/segment/src/types.rs
    symbols: [HydratedMaterializedLogRecord, merged_embeddings_ref]
---

# DataRecord 文档记录模型：一条记录的四字段与分段落盘

## 先讲个场景

用户往集合里写入一条记录：id 是 `"doc-1"`，向量是 768 个 f32，文档正文是一段文本，元数据里有 `{"year": 2024, "title": "..."}`。在 chroma 里，这条记录的内存形态就是 `DataRecord`——四个字段：`id: &str`、`embedding: &[f32]`、`metadata: Option<Metadata>`、`document: Option<&str>`。它短得只有十几行代码，却是段落盘的基本单位：记录段把 offset_id 映射到 DataRecord，查询时按 offset_id 取回整条，把 id、向量、文档、元数据四部分重新拼成一条完整记录。

有意思的是"一条记录"落盘后并不是一个整体。`DataRecord` 的四个字段在 Arrow blockfile 里被拆成四个独立列：`id` 进 `StringBuilder`，`embedding` 进 `FixedSizeListBuilder<Float32>`，`metadata` 先转成 protobuf 字节再进 `BinaryBuilder`，`document` 进 `StringBuilder`。四列各自成段、各有偏移与有效性位图，读的时候再按同一个下标拼回 `DataRecord`。这就是"一条记录的各部分会落进不同的段"的字面含义。

这一页讲清楚四字段的生命周期：写入时怎么由物化日志合成一个 DataRecord、四种字段在 Arrow blockfile 里各占哪一列、内存 blockfile 为什么只存 id 与 embedding 两列、以及读取端怎么从三个 blockfile 的映射里还原整条记录。理解这条链之后，前面几页讲的记录段、块文件、物化日志就都有了一个共同的落点。

## 一句话职责

`DataRecord` 是记录段的基本数据单元，一条装下 id、向量、文档、元数据四个字段；写盘时四字段被拆成 Arrow struct 的四个列（或内存 blockfile 的两个列），读取时按下标重新组装回完整记录。四字段同进同出、按同一 index 对齐，是列式拆分不改变记录边界的关键。

## 机制是什么

### 四字段与借用语义

`rust/types/src/data_record.rs` 里 `DataRecord<'a>` 是带生命周期的借用结构：`id: &'a str`、`embedding: &'a [f32]`、`metadata: Option<Metadata>`、`document: Option<&'a str>`。id、embedding、document 都是借来的切片，不拥有内存；只有 metadata 是拥有的 `Metadata`（HashMap），因为它是从多处合并出来的结果，没有单一的借用来源。`#[derive(Debug, Clone)]` 让它可复制，但克隆时只有 metadata 会深拷贝，三个 borrowed 字段仍然指向原处。

`get_size()` 把四部分加起来：id 用 `id.len()`，embedding 用 `size_of_val(self.embedding)`（切片中每个 f32 4 字节），metadata 转成 `UpdateMetadata` protobuf 后 `encode_to_vec().len()`，document 用 `document.len()`。四个字段缺失时分别是 0——metadata 与 document 是可选字段，id 与 embedding 必有。这个估算被 `Value for DataRecord`  trait 用作 blockfile 的 value 大小，决定一个块能装多少条记录。

<figure class="wiki-viz" data-viz="chroma-datarecord-machine" data-kind="step-machine" data-title="DataRecord 的逐步状态变化"></figure>

### 从物化日志合成一条记录

`RecordSegmentWriterShard::construct_and_set_data_record` 不直接用日志里的原记录，而是先把变更合拢：`mat_record.merged_document_ref()` 给出最终文档（日志有更新就用日志的，否则回退段里的），`merged_embeddings_ref()` 给出最终向量，`merged_metadata()` 给出合并后的元数据。三步合成完才构造 `DataRecord { id: mat_record.get_user_id(), embedding: updated_embeddings, metadata: final_metadata_opt, document: updated_document }`，其中空元数据转成 `None`。随后 `id_to_data.set("", offset_id, &data_record)` 把整条写进记录段的 blockfile——键是 offset_id，值是 DataRecord。

`HydratedMaterializedLogRecord` 就是这个合拢过程的产物：它同时持有物化日志记录、可选的 `segment_data_record`（段里读出的旧 DataRecord）与 `logs: Chunk<LogRecord>`。`get_user_id()` 优先取日志里指向的 id，否则取段记录的 id；`document_ref_from_log()` / `document_ref_from_segment()` 分别给出两处来源的文档，`merged_document_ref()` 在两者间选。DataRecord 不是"一条日志"，而是"一份合拢后的最终状态"。

## 数据结构长什么样

### Arrow blockfile 里的四列

`data_record_value.rs` 里 `ArrowWriteableValue for &DataRecord` 把一条记录拆成 `DataRecordStorageEntry = (String, Vec<f32>, Option<Vec<u8>>, Option<String>)` 四元组。`get_arrow_builder` 准备四个 Arrow builder：`StringBuilder`（id）、`FixedSizeListBuilder<Float32Builder>`（embedding，元素数由 `embedding_dimension` 决定）、`BinaryBuilder`（metadata protobuf 字节）、`StringBuilder`（document）。`prepare` 做转换时，metadata 经 `UpdateMetadata::into` + `encode_to_vec` 变成字节。`finish` 把四列装进一个 `StructArray`，字段类型分别是 Utf8、FixedSizeList(Float32, dim)、Binary、Utf8，外层再包一个名为 `value` 的 struct 字段。

读取端 `ArrowReadableValue::get` 反向操作：把 `Arc<dyn Array>` downcast 成 `StructArray`，第 0 列取 StringArray 得 id，第 1 列取 FixedSizeListArray 再取 values 切片得 embedding（按 `index * embedding_len` 定位），第 2 列取 BinaryArray 解 protobuf 得 metadata（空字节当 None），第 3 列取 StringArray 得 document（null 当 None）。四部分拼回 `DataRecord`。

### 为什么固定维度是关键

embedding 列用 `FixedSizeList` 而非普通 List，意味着一个 blockfile 里所有记录的向量维度必须相同——这正是集合创建时声明 `dimension` 的落地点。`FixedSizeListBuilder` 的 capacity 由 `num_items * embedding_dimension` 算出、`value_length()` 由 tracker 的维度决定。如果一条记录的 embedding 长度与集合声明不符，Arrow 构建阶段就会对不上——固定维度让向量列可以按「条目数 × 维度」整块分配，省掉每条记录一个偏移。这是"一条记录的向量会落进定长列"的直接原因。

### 内存 blockfile 只存两列

`blockstore/src/memory/storage.rs` 里 `Writeable for &DataRecord` 只写两个字段：`data_record_id_storage` 存 `id.to_string()`，`data_record_embedding_storage` 存 `embedding.to_vec()`；metadata 与 document 根本不进内存 blockfile。`Readable` 实现读回时也只构造 `DataRecord { id, embedding, metadata: None, document: None }`。这不是遗漏——内存 blockfile 是测试与临时路径用的简化实现，Arrow blockfile 才是完整的四列形态。读这页时要清楚：看到 `DataRecord` 的 metadata/document 为 None，不一定是数据丢了，可能是走了内存 blockfile。

### DataRecordSizeTracker 的七个槽

`DataRecordSizeTracker` 比 DataRecord 本身多记了三样东西：`num_items`、`prefix_size`、`key_size`，加上与四字段一一对应的 `id_size`、`embedding_size`、`metadata_size`、`document_size`，以及一个 `embedding_dimension: Option<usize>`。八个字段一起构成块切分的输入。`add_value_size` 把四元组拆开累加：id 按字符串长度、embedding 按 `len() * 4`、metadata 与 document 按 Option 内的字节长度（None 记 0）；同时把 `embedding_dimension` 设成当前向量的长度——代码旁那句 `todo: return error if embedding size has changed` 坦承还没拦住维度变化，这一点值得记在心里：FixedSizeList 的约束靠调用方保证，tracker 只是记录最后一次见到的维度。

`Sub` trait 的实现让 tracker 可以整体相减：`subtract_value_size` 逐字段减回旧值，但 `embedding_dimension` 在减法结果里被原样保留（不参与相减）——因为维度是结构属性而非可累加的量。覆盖写时 `DataRecordStorage::add` 正是靠"先减旧 prepared 值、再加新 prepared 值"让 tracker 始终反映当前内容。

### get_size 的口径与块大小的区别

`DataRecord::get_size` 与 `DataRecordStorage::get_size` 算的不是一回事。前者是单条记录的逻辑大小（四字段直接相加）；后者是整个 delta 的块大小估算，把 prefix/key/id/embedding/metadata/document 各自按 64 字节对齐，再加上三类 offset 字节（每条目 4 字节、n+1 项）与两份 validity 位图（ceil(n/8) 再对齐、乘 2）。alignment 到 64 是 Arrow 缓冲区的要求——这不是精确字节数，而是保守上界，用在上界上的块切分决策永远不会低估。

### 记录段的三个 blockfile 映射

`RecordSegmentReaderShard` 持有三个 `BlockfileReader`：`user_id_to_id: (&str → u32)`、`id_to_user_id: (u32 → &str)`、`id_to_data: (u32 → DataRecord)`。第一个把用户 id 换成内部 offset_id，第二个反查，第三个才取到完整 DataRecord。`RecordSegmentFlusherShard::flush` 把四个 flusher（user_id_to_id、id_to_user_id、id_to_data、max_offset_id）刷盘，每个对应 `Segment.file_path` 里的一个逻辑键——数据真正落在多个 blockfile 文件里。

## 怎么实现的

### 写入：从合拢到四列

合拢后的 DataRecord 经 `id_to_data.set("", offset_id, &data_record)` 进入 Arrow blockfile delta。`DataRecordStorage::add` 先检查同 key 是否已有旧条目，有就先从 `DataRecordSizeTracker` 扣掉旧值大小、前缀、键大小并减计数——覆盖写不累积。然后 `prepare` 成四元组、`add_value_size` 等四步记账、插入 prepared 值。这份 delta 后续 commit 成 Arrow 块时，`get_arrow_builder` 按 tracker 统计的总量一次分配四个 builder 的容量，避免了逐条扩容。

### 块太大时按条目切分

`split_internal` 遍历 delta 里的条目，逐条把 prefix/key/value 的大小加进临时 tracker，并实时算出包含 offset 与 validity 字节在内的总大小；一旦超过 `split_size`，当前 key 成为切分点，前面的条目组成一个块、后面的组成另一个块。切分按条目边界而非字节边界——一条 DataRecord 的四列永远留在同一个块里，不会被切开。这是"一条记录各部分落进不同段"的精确含义：不同字段在不同列（段）里，但同一批记录在块边界上是对齐的。

<figure class="wiki-viz" data-viz="chroma-datarecord-gantt" data-kind="timeline-gantt" data-title="DataRecord 的时间重叠"></figure>

### 读取：三步还原一条记录

查询拿到 offset_id 后，先经 `user_id_to_id` 或直接用 offset_id，再从 `id_to_data` 读 DataRecord：`BlockfileReader::get::<u32, DataRecord>` 定位到 Arrow 块的对应下标，`ArrowReadableValue::get` 把四列的值按 index 拼回结构。blockfile 的学生端要先确认 block 文件已加载（`BlockfileProvider::read`），再在块的 Arrow 数组里按 key 找下标。整条链上，四列在同一下标处的值被当成一个逻辑记录——列式存储与行式语义靠这个下标对齐。

### 可选字段的 null 语义

metadata 与 document 都可能是 None，Arrow 里靠两种机制表达：metadata 转成 protobuf 字节后，空字节串 `len() == 0` 解成 None；document 用 Arrow 的 `is_null(index)` 判断，null 解成 None。有效性位图 `validity_size` 乘 2，因为文档与元数据两列都可能为 null。读回来时，document 的字符串内容与 id 一样是借用切片——`get` 返回的 `&str` 指向 Arrow 数组内部，生命周期跟着 `referred_data`，不需要额外拷贝。

<figure class="wiki-viz" data-viz="chroma-datarecord-matrix" data-kind="matrix-grid" data-title="DataRecord 的判定矩阵"></figure>

## 一次操作里数据怎么变

以"把一条新记录写入记录段再读回"为例：

1. **合拢**：`HydratedMaterializedLogRecord` 把日志与段里的旧记录合并，`merged_embeddings_ref()` 给出最终向量、`merged_document_ref()` 给出最终文档、`merged_metadata()` 给出最终元数据。
2. **构造**：`RecordSegmentWriterShard` 造出 `DataRecord { id, embedding, metadata, document }`——四字段齐备，其中 metadata 是拥有型 HashMap，其余三个是借用切片。
3. **写入 delta**：`id_to_data.set("", offset_id, &data_record)` 把记录交给 `DataRecordStorage::add`；若有同键旧值先减账，再 `prepare` 成四元组并 `add_value_size` 记账。
4. **刷盘成列**：commit 时 `get_arrow_builder` 按 tracker 总量分配四个 builder；`append` 把四个字段分别追加到 id/embedding/metadata/document 列，`finish` 装成 `StructArray`，切成 blockfile 文件。
5. **注册路径**：`RecordSegmentFlusherShard::flush` 把 `id_to_data` 等四个 blockfile 的刷盘结果写进 `Segment.file_path` 的「逻辑键 → 文件路径」映射——记录段的数据从此可见。
6. **读回**：`RecordSegmentReaderShard` 按 offset_id 从 `id_to_data` 读，`ArrowReadableValue::get` 把四列按 index 拼回 DataRecord；用户 id 可经 `id_to_user_id` 反查。

读取端还有几条并列入口，都建立在同一个 `id_to_data` blockfile 上。`get_data_for_offset_id(offset_id)` 直接取一条；`get_all_data()` 用 `get_range(""..="", ..)` 把所有「offset_id → DataRecord」按 offset_id 顺序返回，是记录段全量扫描的基础；`get_data_stream(offset_range)` 返回异步流，按 offset 范围逐条吐出——worker 的批量查询就走这条。`data_exists_for_user_id` 则先用 bloom filter 快速判空，再经 `user_id_to_id` 换成 offset_id 查存在性：这条路径刻意不加载完整 DataRecord，正是"bloom filter 避免无谓 IO"的落点。

四列拆分对查询的影响也值得点明。取一条完整记录要做一次结构化读取（拼四列）；但很多查询只需要 id 或 offset_id——比如 bloom 重建走 `id_to_user_id` 的 `get_range_stream`，不碰 id_to_data 里的向量与文档。这就是为什么记录段维护三个独立 blockfile 而不是一个大表：把"轻量查询"（只要 id）与"重量查询"（要整条 DataRecord）分到不同文件，前者不必读定长向量列与 protobuf 字节列。

每一步都围绕"四字段同进同出"：第 2 步构造时四字段齐备，第 4 步拆列但在同一个 StructArray 的同一下标，第 6 步拼回时四字段归属同一条记录。列式拆分没有改变记录边界——这正是 DataRecord 能作为段落盘基本单位的前提。

对比内存 blockfile 的路径会更清楚：第 3、4 步若走 `Writeable for &DataRecord`，只会写 id 与 embedding 两个 storage，读回时 metadata/document 固定为 None。这不是数据丢失，而是内存实现有意只支持两列——看到 None 时要先问"走的是哪个 blockfile provider"，别急着断言数据不完整。

## 关键取舍

**借用而非拥有。** id/embedding/document 用 `&str`/`&[f32]` 借用，避免每条记录拷贝向量与文档；metadata 用拥有的 HashMap，因为它由多处合并而来。代价是 DataRecord 不能脱离来源长期存活——它是"合拢视图"，不是持久化对象。

**四列拆分而非整条序列化。** Arrow 把一条记录拆成四个列，向量定长列能整块分配、元数据字节列能独立压缩。代价是读写都要按下标对齐四列——这正是 `ArrowReadableValue::get` 做的事。

**覆盖写先减账。** `DataRecordStorage::add` 遇到同 key 先扣旧值再记新值，保证 size tracker 始终反映当前内容。代价是每次覆盖多几次哈希查找，收益是块切分决策基于真实大小。

**内存实现只存两列。** 内存 blockfile 只支持 id 与 embedding，metadata/document 恒为 None。这让测试路径简单，但读代码时必须区分"内存形态"与"Arrow 完整形态"。

## 边界与常见误解

- **误解：DataRecord 是一条不可变的持久化记录。** 不。它是合拢后的借用视图，三个字段是切片，生命周期绑在日志/Arrow 数组上；真正持久化的是 Arrow 的四列与 blockfile 文件。
- **误解：一条记录落盘后还是一整块。** 不。它在 Arrow blockfile 里被拆成 id/embedding/metadata/document 四列，各有偏移与 validity；读时按下标拼回。
- **误解：metadata 与 document 为 None 一定是数据丢了。** 不。内存 blockfile 的 `Readable` 实现恒返回 None 这两个字段；只有 Arrow blockfile 才写全四列。
- **误解：embedding 列能存不同维度的向量。** 不。`FixedSizeListBuilder` 要求一个 blockfile 内所有记录同维度，这正是集合 `dimension` 的落地约束。
- **误解：切块会切断一条记录的某个字段。** 不。`split_internal` 按条目边界切分，一条记录的所有列值始终留在同一个块里。
- **误解：DataRecord::get_size 算的是磁盘字节数。** 不。它是逻辑估算（id 长度 + 切片字节 + protobuf 字节 + 文档长度），用于 blockfile 的容量规划，不等于实际 Arrow 编码后的物理字节；后者要用 `DataRecordStorage::get_size` 的对齐上界。
- **误解：tracker 会拦住维度不一致的 embedding。** 不。`add_value_size` 旁写着 `todo: return error if embedding size has changed`——它只记录最后一次见到的 `embedding_dimension`，真正的定长约束由 FixedSizeListBuilder 与调用方保证。
- **误解：bloom filter 判无就能省掉整条记录读取。** 基本对但有个细节：`data_exists_for_user_id` 靠 bloom 快速判否，命中后仍要走 `user_id_to_id` 查 offset_id、再查 `id_to_data.contains`，只是不把 DataRecord 的向量与文档字段解码出来。
- **误解：切块按字节切，一条记录的列可能被拆到两块。** 不。`split_internal` 按条目边界切分，遍历时逐条累加 tracker 并在超限处断，一条记录的四列始终同属一块——切的是"哪些记录进哪块"，不是"一条记录的哪个字段进哪块"。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/types/src/data_record.rs` | `DataRecord`、`get_size` | 四字段借用结构与逻辑大小估算 |
| `rust/segment/src/blockfile_record.rs` | `RecordSegmentWriterShard`、`RecordSegmentReaderShard` | 记录段的写入合拢与读取还原 |
| `rust/blockstore/src/arrow/block/value/data_record_value.rs` | `DataRecordStorageEntry`、`ArrowWriteableValue` | 四列 Arrow 编码与解码 |
| `rust/blockstore/src/arrow/block/delta/data_record.rs` | `DataRecordStorage`、`split_internal` | delta 记账与按条目切块 |
| `rust/blockstore/src/memory/storage.rs` | `Writeable for &DataRecord` | 内存实现只写 id/embedding 两列 |
| `rust/segment/src/types.rs` | `HydratedMaterializedLogRecord` | 日志与段记录的合拢视图 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)
- [Apache Arrow 列式格式文档](https://arrow.apache.org/docs/format/Columnar.html)

## 与主核 / AI 的关系

与主核的元组槽位类似：DataRecord 是"一条逻辑记录"的边界承诺，物理上可以把不同字段分列存储；区别在于 chroma 的向量字段是定长列，把"集合维度一致"这条 AI 语义直接压进了存储布局——维度不只是校验项，而是 Arrow 列宽的一部分。
