---
project: milvus
feature: datacodec-columnar-serde
title: 批量插入的列式拼批：DataCodec 编解码
page_type: feature
schema_version: 2
refs:
  - path: internal/storage/data_codec.go
    symbols: [InsertCodec, Serialize, AddFieldDataToPayload, DeserializeInto, AddInsertData, Blob]
  - path: internal/storage/payload_writer.go
    symbols: [NewPayloadWriter, NativePayloadWriter, PayloadWriterOptions, WithNullable, WithDim, MilvusDataTypeToArrowType, FinishPayloadWriter]
  - path: internal/storage/payload.go
    symbols: [PayloadWriterInterface, PayloadReaderInterface, GetDataFromPayload, Reserve]
  - path: internal/storage/insert_data.go
    symbols: [InsertData, FieldData, NewInsertDataBuilder, RowNum]
  - path: internal/storage/binlog_writer.go
    symbols: [InsertBinlogWriter, NewInsertBinlogWriter, NextInsertEventWriter, GetBuffer]
  - path: internal/storage/event_writer.go
    symbols: [insertEventWriter, baseEventWriter, newInsertEventWriter, writeEventData]
---

# 批量插入的列式拼批：DataCodec 编解码

## 先讲个场景

你调用 SDK 一次插入 1000 条记录，每条有主键、标题、价格和向量四个字段。从你的视角看，这是一批"行"——第 1 行到第 1000 行，每行四个值。但引擎拿到这批数据后做的第一件事，是把这张"行表"转置成四张"列"：把 1000 个主键排在一起、1000 个标题排在一起、1000 个向量排在一起，各自独立编码成一份 binlog。查询时反过来：只读向量的查询只打开向量那一份，解出 1000 个向量，根本不碰标题和价格。

这个转置过程就发生在 `InsertCodec.Serialize` 里。它不是简单的值拷贝——不同字段走完全不同的编码路径：Int64 主键按定长整数列写，VarChar 标题走 Arrow 的变长字符串构建器并带长度偏移，FloatVector 向量按二维数组整块拷入并标死每行宽度。三种路径混在同一批数据里，却由同一个 `AddFieldDataToPayload` 分派函数按数据类型路由。读端 `DeserializeInto` 再按类型反向解回，用 `AddInsertData` 把每段列片段追加到 `InsertData.Data`，行顺序靠追加顺序恢复。

这一页讲的就是这次"行转列、列再转回行"的完整编解码链路：一批数据怎么被转置成列、每类字段用什么 payload 编码、标量/向量/变长文本三条路径差在哪、读端如何按列恢复行顺序，以及列式布局相对行式到底省在哪。

## 一句话职责

`InsertCodec.Serialize` 按 schema 字段循环，为每个字段建一个 `InsertBinlogWriter`，把该字段在所有 block 里的 `FieldData` 通过 `AddFieldDataToPayload` 转交给 `NativePayloadWriter` 按 Arrow 类型编码（定长标量用定长 builder、变长文本用带偏移的 builder、向量用 `FixedSizeBinaryType`），最终每字段产出一份 `Blob`；`DeserializeInto` 反向按事件读回列片段，用 `AddInsertData` 按 `FieldID` 追加进 `InsertData.Data`，靠追加顺序恢复行序。

## 机制是什么

### 一批"行"如何变成四份"列"

`Serialize` 拿到的是 `...*InsertData`——一组 block，每个 block 的 `Data` 是 `map[FieldID]FieldData`。注意这里已经是按字段索引的了：写入上游早就完成了从行到列的第一次转置，`InsertData` 本身就是列式的。Serialize 做的是第二次整理：它遍历 schema 字段，对每个字段把所有 block 里同字段的 `FieldData` 收集起来，写进同一个字段 writer 的连续 payload。于是"主键列"在物理上就是一段连续的主键值，后面紧跟的下一个 block 的主键值，直到这一批所有行的主键都在里面。

### 为什么按 schema 字段循环而不是按行

循环的单位是字段（`for _, field := range insertCodec.Schema.Schema.Fields`），不是行。这决定了三件事：第一，每个字段有独立的编码配置（`WithDim`、`WithNullable`、`WithElementType`）；第二，字段类型信息只在描述事件里写一次，不必每行重复；第三，选择性读取可以只打开部分字段文件。代价是"拼回一整行"要跨四份文件按下标对齐——这正是列存的典型取舍。

### 定长、定宽、变长三条编码路径

`AddFieldDataToPayload` 是一个大的类型 switch，把字段分成三类路径：

- **定长标量**（Bool/Int8/Int16/Int32/Int64/Float/Double/Timestamptz）：直接调 `AddInt64ToPayload` 之类，把整片 `[]int64` 交给 Arrow 的定长 builder（`array.Int64Builder`）。一次 `AppendValues` 拷一整段，没有逐元素循环。
- **向量**（FloatVector/BinaryVector/Float16/BFloat16/Int8Vector）：走 `AddFloatVectorToPayload` 等，把每行向量转成定宽字节（`dim*4`、`dim/8`、`dim*2`），用 `array.FixedSizeBinaryBuilder` 追加。宽度由 `WithDim` 注入，写死在 Arrow 类型 `FixedSizeBinaryType.ByteWidth` 里。
- **变长文本/复合**（String/VarChar/Text/Array/JSON/Geometry）：逐元素循环，调 `AddOneStringToPayload` 之类，用 `array.StringBuilder` 或 `array.BinaryBuilder` 追加。变长值靠 Arrow builder 内部的 offset 数组记录每行起点——这就是"多一层长度表"的真实来源，它由 Arrow/Parquet 维护，而不是 Milvus 手写。

### 一次 Finish 把 Arrow 表写成 Parquet 字节

`NativePayloadWriter.FinishPayloadWriter` 是所有路径的汇聚点：它构造一个名为 `val` 的 `arrow.Field`，用 `arrow.NewSchema` 包成单列 schema，把 builder 里的值 `NewArray()` 成列，`array.NewTable` 成表，最后 `pqarrow.WriteTable` 写进 `output` buffer。写表时用默认 writer properties（构造 writer 时设了 Zstd 压缩、level 3）。向量与 nullable 向量的 schema 会额外带 `dim`（和 `elementType`）metadata，并用 `WithStoreSchema()` 让读端能把它读回来。这一步把内存里的 Arrow 列变成可落盘的 Parquet 字节。

### 时间顺序即行顺序

`Serialize` 的注释写明"会按时间戳排序插入数据"。它先从每个 block 的时间戳字段扫出整批的 `startTs`/`endTs`，之后每条事件都带上这个时间范围。行与行之间没有显式行号写进 payload；读端靠"写入按行顺序 append、读取按事件顺序 append"这个对称契约恢复行序。这是列存最核心的隐式约定：顺序本身就是行身份。

### 它不解决什么

不在写入期拼行——那是读端加 segcore 层的事。不建索引——`DataCodec` 只做序列化，向量索引由 knowhere 单独建。不做跨字段原子——每字段一份 blob，一致性靠 manifest 把一批路径登记到一起。不逐字段压缩决策——压缩算法统一由 writer properties 的 Zstd 指定，不按类型分别选。不处理 V3 packed 格式——那是 `BinlogRecordWriter` 的路径，与这里的"一字段一文件"并存。

### 上下游是谁

上游是 `InsertData`（由 proxy/datanode 组装）；`Serialize` 产出 `[]*Blob`，每个 blob 带 `Key`（字段 id 字符串）、`Value`（binlog 字节）、`RowNum`、`MemorySize`。下游是对象存储上的 binlog 文件，以及读端 `DeserializeInto`/`Deserialize` 还原出的 `InsertData`。邻居：`DeleteCodec` 用同骨架写删除事件，`IndexCodec` 写索引事件，payload 层共享 `NativePayloadWriter`。

<figure class="wiki-viz" data-viz="milvus-datacodec-column-segments" data-kind="array-segments" data-title="一批行转置后各列的连续段布局：同类型值紧排、偏移索引每列起点"></figure>

## 数据结构长什么样

### InsertData：列式容器

`InsertData` 只有两个字段：`Data map[FieldID]FieldData`（字段 id 到列容器）和 `Infos []BlobInfo`。系统字段约定写在注释里：0 是 row id，1 是 timestamp，100 起是用户字段。`NewInsertDataBuilder` 提供带容量与内存追踪的构造。每个 `FieldData` 实现——`Int64FieldData`、`StringFieldData`、`FloatVectorFieldData` 等——内部是 `Data`（具体类型的切片）、`ValidData`（nullable 位图）、`Dim`（向量维度）等。一批 4 字段、1000 行的 `InsertData`，`Data` map 就有 4 个键，每个值是 1000 项的列。

### NativePayloadWriter：一列的状态机

`NativePayloadWriter` 持有 `dataType`、`elementType`、`arrowType`（`arrow.DataType`）、`builder`（`array.Builder`）、`finished`、`flushedRows`、`output`（`*bytes.Buffer`）、`dim`（`*NullableInt`）、`nullable`、`writerProps`。关键不变量：`finished` 为真后任何 Add 都会报 "can't append data to finished xxx payload"；`builder` 的具体类型由 `arrowType` 决定；`output` 在 `FinishPayloadWriter` 之前是空的，`GetPayloadBufferFromWriter` 对空 buffer 报 "empty buffer"。

### 类型到 Arrow 类型的映射

`MilvusDataTypeToArrowType` 是编码路径的总表：Bool→`BooleanType`，各宽度整数→对应的 Arrow 整数类型（如 `Int64Type`），Float/Double→`Float32Type`/`Float64Type`，String/VarChar/Text→`StringType`，Array/JSON/Geometry→`BinaryType`，SparseFloatVector→`BinaryType`，各稠密向量→`FixedSizeBinaryType{ByteWidth: ...}`。`ArrayOfVector` 单独走 `VectorArrayToArrowType`（需要 elementType），否则 panic。这张表决定了 builder 的类型，也就决定了编码走定长还是变长路径。

### 三个选项如何注入配置

`PayloadWriterOptions` 是 `func(*NativePayloadWriter)` 类型。`WithNullable` 设 nullable；`WithDim` 把维度装进 `NullableInt`；`WithElementType` 设向量数组元素类型；`WithWriterProps` 替换 Parquet writer properties。`Serialize` 在为每个字段建 writer 后按需组合这些选项：向量字段加 `WithDim`，ArrayOfVector 再加 `WithElementType`，所有字段都带 `WithNullable(field.GetNullable())` 和 `WithWriterProps(...)`。选项层让同一套 writer 支持所有类型。

### Blob：一份字段列的交付单元

每个字段 `Finish` 后，`Serialize` 调 `GetBuffer()` 拿到字节，组装成 `Blob{Key: "<fieldID>", Value: buffer, RowNum: rowNum, MemorySize: memorySize}`。`Key` 是字段 id 的字符串形式，`MemorySize` 是累加的 `singleData.GetMemorySize()`（原始内存大小，写进描述事件 extras 供读端估算）。一批 4 字段产出 4 个 Blob，它们被一起交给上层登记 manifest——这是"一批"的物理形态。

### validData 与 nullable 如何进入结构

每个 `FieldData` 除了 `Data` 切片还带 `ValidData []bool`（nullable 位图）与 `Nullable` 标志。`AddInt64ToPayload` 在 nullable 时要求 `len(data)==len(validData)`，非 nullable 时要求 validData 为空；向量列则按有效行数计算期望数据长度。这个位图跟着值一起进 Arrow builder：有效值调 `AppendValues(data, validData)`，空值位置由 builder 记成 null。读端 `GetDataFromPayload` 把 validity 位图与值一起返回，`AddInsertData` 再把它 append 进 `FieldData.ValidData`。所以 nullable 不是额外一个大结构，而是与每列等长的一位标志数组。

### Reserve 与预分配

`insertEventWriter` 通过内嵌的 `PayloadWriterInterface` 暴露 `Reserve(size)`。`Serialize` 在写入前调 `eventWriter.Reserve(int(rowNum))`，底层 `NativePayloadWriter.Reserve` 直接转发给 `w.builder.Reserve(size)`。这让 Arrow builder 一次性预留整批容量，避免逐行追加时的多次扩容拷贝。注意它只是性能提示——即使不调，Append 也能正常工作；但它把"这批有多少行"从时间戳扫描结果直接传导到内存分配，是列式写入的一个隐性优化。

### 一个字段的完整容器形状

把几种 FieldData 放一起看，能看清"列"到底是什么：`Int64FieldData{Data: []int64, ValidData: []bool, Nullable: bool}` 是最简单的定长列；`StringFieldData{Data: []string, ValidData: []bool, DataType: DataType}` 多了一个 DataType 字段，因为 String/VarChar/Text 共用同一个容器；`FloatVectorFieldData{Data: []float32, Dim: int, ValidData: []bool}` 把整列向量首尾相接放在一个扁平切片里，靠 Dim 把下标切成每行。三者共同点是都有一个与值等长的 ValidData——列式布局把"这一行有没有值"也按列存，而不是像行式那样放在每行记录头里。

<figure class="wiki-viz" data-viz="milvus-datacodec-serialize-steps" data-kind="step-machine" data-title="Serialize 逐字段编码的推进步骤：建 writer、设选项、分类型写 payload、Finish 收口"></figure>

## 怎么实现的

### 第一步：确定整批的时间范围与行数

`Serialize` 先遍历所有 block，从每个 block 的 `Data[common.TimeStampField]`（`Int64FieldData`）取时间戳切片，扫出最大值 `endTs` 与最小值 `startTs`（初值分别是 0 与 `math.MaxUint64`），并把每个 block 的 `RowNum()` 累加成 `rowNum`。缺时间戳字段直接报 "data doesn't contains timestamp field"。这两个值后面会写进每条事件的固定部分，是整批共享的时间边界。

### 第二步：准备加密选项

若 `hookutil.IsClusterEncryptionEnabled()` 且集合属性里能取到加密区（`GetEzByCollProperties`），`Serialize` 会建 encryptor 并 append `WithWriterEncryptionContext(...)` 到 `binlogWriterOpts`。这一步只影响 binlog writer 的 `Finish`（整体加密事件区），不改变 payload 的 Arrow/Parquet 编码。换句话说，加密在 codec 之外的一层完成。

### 第三步：按字段循环并校验存在性

`serializeField` 闭包对每个字段先做存在性检查：遍历所有 block，用 `allExists`（全有）与 `allMissing`（全无）两个布尔标记。若非 nullable 字段有 block 缺失，报 "field missing and field not nullable"；若 nullable 字段部分 block 有、部分没有，报 "segment must not be heterogeneous"；若全无且 nullable，记录一条 info 日志后跳过（schema 变更场景）。这个检查保证同一字段在所有 block 里的形态一致，避免半填的列。

### 第四步：为字段建 binlog writer

通过检查后调 `NewInsertBinlogWriter(field.DataType, collectionID, partitionID, segmentID, field.FieldID, field.GetNullable(), binlogWriterOpts...)`，把字段身份与类型写进描述事件。这一步把"这一份 binlog 属于哪个字段、什么类型、是否可空"固化在文件头里，读端不必靠文件名猜测。每个字段一个 writer，彼此不共享状态。

### 第五步：装配 payload 选项

构造 `payloadWriterOpts`，基础两项是 `WithNullable(field.GetNullable())` 和 `WithWriterProps(getFieldWriterProps(field))`。若 `typeutil.IsVectorType(field.DataType)` 且不是稀疏向量，`typeutil.GetDim(field)` 取出维度后 append `WithDim(int(dim))`。若是 `ArrayOfVector`，再 append `WithElementType(field.GetElementType())`。这些选项在 `NewPayloadWriter` 里逐一 `o(w)` 应用到 writer，决定 builder 类型与 schema metadata。

### 第六步：创建事件 writer 并预留容量

`writer.NextInsertEventWriter(payloadWriterOpts...)` 返回一个 `insertEventWriter`——它内嵌 `baseEventWriter`（头）与 `insertEventData`（起止时间），并把 payload writer 作为 `PayloadWriterInterface` 挂上去。`eventWriter.SetEventTimestamp(startTs, endTs)` 把批次时间写进固定部分，`eventWriter.Reserve(int(rowNum))` 让底层 Arrow builder 预分配容量，避免逐行扩容。这是"一批一事件"的常规路径；多 block 时仍共用一个事件 writer（每个 block 的字段数据追加进同一 payload）。

### 第七步：按 block 逐段写 payload

遍历 block 取 `singleData := block.Data[field.FieldID]`，先 `singleData.GetMemorySize()` 累加原始内存大小，再 `AddFieldDataToPayload(eventWriter, field.DataType, singleData)`。后者按类型 switch：定长标量一次 `AppendValues` 拷整段，向量逐行转定宽字节，变长文本逐元素 `AddOneStringToPayload`。写完后 `writer.AddExtra(originalSizeKey, ...)` 把该 block 的原始大小记进描述事件 extras，`writer.SetEventTimeStamp(startTs, endTs)` 更新描述事件时间范围。

### 第八步：定长标量路径的内部

以 `AddInt64ToPayload` 为例：先查 `w.finished`，非空报错；`len(data)==0` 报 "can't add empty msgs"；若 `!w.nullable && len(validData)!=0` 报 "length of validData must be 0 when not nullable"；若 `w.nullable && len(data)!=len(validData)` 报两者长度必须相等。校验通过后把 builder 断言成 `*array.Int64Builder`，一次 `builder.AppendValues(data, validData)` 拷入整段。定长路径没有逐元素循环，这是标量列写得快的原因。

### 第九步：向量路径的定宽字节拷贝

`AddFloatVectorToPayload` 处理向量：非 nullable 时 `numRows = len(data)/dim`，`byteLength = dim*4`；nullable 时按 `validData` 的有效行数算 `expectedDataLen = validCount*dim` 并校验。builder 是 `*array.FixedSizeBinaryBuilder`（nullable 向量改用 `BinaryBuilder` 并逐行 AppendNull）。拷贝时对每个向量 `vec := data[i*dim:(i+1)*dim]`，用 `math.Float32bits` 加 `common.Endian.PutUint32` 把每个 float 写成 4 字节小端，装进 `bytesData` 后 `builder.Append`。整行向量作为一段定宽二进制落盘，维度信息不体现在每行里，只在 Arrow schema metadata 的 `dim` 里。

### 第十步：变长文本的偏移如何产生

`AddOneStringToPayload` 逐条处理字符串：先查 finished、查 nullable 与 isValid 的一致性，然后把 builder 断言成 `*array.StringBuilder`，有效值 `builder.Append(data)`、空值 `builder.AppendNull()`。Milvus 没有手写长度表——变长值的每行边界由 Arrow `StringBuilder` 内部的 offsets 数组维护，`FinishPayloadWriter` 写 Parquet 时把 offset 持久化。这就是"变长列多一层长度表"的真相：它是 Arrow/Parquet 编码的固有结构，定长向量用 `FixedSizeBinaryType` 就不需要它。

### 第十一步：FinishPayloadWriter 把列写成表

所有 block 写完后，`FinishPayloadWriter` 先查 `w.finished`（重复调报 "can't reuse a finished writer"），置 `finished=true`。接着构造 `arrow.Field{Name:"val", Type:w.arrowType, Nullable:w.nullable, Metadata:metadata}`，`arrow.NewSchema` 包成单列 schema。然后把 builder `NewArray()` 成列、`array.NewTable` 成表，`pqarrow.WriteTable(table, w.output, ...)` 写进 buffer。ArrayOfVector 与 nullable 向量会把 metadata 存进 writer properties（`WithStoreSchema()`），保证读端能还原维度与元素类型。这一步是"列式布局"的真正落地点：一张单列 Arrow 表，写成 Parquet 字节。

### 第十二步：外层 Finish 把事件封口

字段 writer 的 `Finish()` 先写魔数与描述事件，再对每个事件 `SetOffset(offset)`、`Finish()`（算 `EventLength`/`NextPosition`）、`Write()`（头+固定部分+payload）。payload 字节就是 `GetPayloadBufferFromWriter()` 从 `output` 取出的 Parquet 字节。整个 binlog 事件的骨架——魔数、描述头、事件链——与 payload 内容正交：骨架对任何字段类型都一样，类型差异全在 payload 里。

### 第十三步：GetBuffer 交付 Blob

`writer.GetBuffer()` 只在 Finish 完成后返回字节（否则报 "please close binlog before get buffer"）。`Serialize` 把字节连同 key、行数、内存大小组装成 `Blob` 追加进结果切片。这一刻一份字段列正式可交付；未被提交的字段（nullable 且全缺）不会产生 Blob。4 字段一批的最终产物是 4 个 Blob，每个自描述、可独立上传。

### 第十四步：读端反向解码

`DeserializeInto` 对每个 blob 建 reader，循环 `NextEventReader()` 取事件，`eventReader.GetDataFromPayload()` 解出列片段（值、validity、dim），再 `AddInsertData(dataType, data, insertData, fieldID, rowNum, eventReader, dim, validData)`。后者按类型把 `data.([]int64)` 之类硬断言，第一次遇到 `fieldID` 建容器并预分配 `rowNum`，后续 append。事件边界与行边界错位靠追加偏移续接——这正是编码期"按行顺序 append"的对称面。

### 第十五步：类型一致性由两侧契约保证

编码时 `AddFieldDataToPayload` 按 `DataType` 选 writer，解码时 `AddInsertData` 按同一 `DataType` 断言具体切片类型。两侧必须对同一个字段得出同一个类型，否则 `data.([]int64)` 会 panic 或 `AddInt64ToPayload` 的 builder 断言失败。这个一致性没有运行时协商，靠 schema 与事件头的 `PayloadDataType` 双向对齐——又是一条跨层隐式契约。

### 第十六步：稀疏向量走完全独立的路径

`DataType_SparseFloatVector` 不进 `FixedSizeBinaryType` 那条路。`AddSparseFloatVectorToPayload` 接收的是 `*SparseFloatVectorFieldData`，它的值不是扁平浮点数组，而是 `Contents`（每行一个序列化的稀疏结构）。非 nullable 时行数是 `len(data.Contents)`，nullable 时按 `validateNullableVectorValidData(data.ValidData)` 算有效行数，并要求 `len(data.Contents)` 等于有效数，否则报长度不一致。它用 `*array.BinaryBuilder` 而非定宽 builder，逐行 `builder.Append(data.Contents[dataIdx])`，空值位置 `AppendNull`。`NewPayloadWriter` 还特意跳过稀疏向量的维度校验——代码注释写着 "writer for sparse float vector doesn't require dim"，因为稀疏向量每行长度本就不同，没有统一宽度可标。这是"变长"路径在向量家族里的另一个实例。

### 第十七步：各向量类型的宽度对照

`MilvusDataTypeToArrowType` 把向量家族分成两支。定长稠密向量全部映射到 `FixedSizeBinaryType`，宽度各按元素大小算：FloatVector 是 `dim*4`（float32），BinaryVector 是 `dim/8`（位打包），Float16/BFloat16Vector 是 `dim*2`，Int8Vector 是 `dim`。SparseFloatVector 落到 `BinaryType`，因为每行长度不同。ArrayOfVector 不走这张表，而是由 `VectorArrayToArrowType(*elementType, dim)` 算出元素类型后用 `arrow.ListOf(elemType)` 包装成列表类型，builder 也换成 `array.NewListBuilder`。这组映射说明"向量"在 payload 层不是一个类型，而是五种宽度与两种布局；用同一套编码会既浪费空间又解不开。

### 第十八步：行数从 builder 里数出来

`GetPayloadLengthFromWriter` 只有一句 `return w.flushedRows + w.builder.Len(), nil`。`flushedRows` 在 `FinishPayloadWriter` 里被加上 `builder.Len()`，所以多次 flush 的行数会累加，未 flush 的部分直接取 builder 当前长度。这个值就是 `AddInsertData` 拿到的 `length`，`DeserializeInto` 用它累加 `totalLength`，在调用方传入 `rowNum <= 0` 时回填成最终行数。注意它数的是逻辑行数，不是字节数：`AppendValues` 一批 int64 与逐条 Append 字符串，只要追加了 N 行，返回值都是 N。这把"行数"与"字节数"彻底解耦，让上层不必理解 Arrow 内部的 offsets 与 validity 就能知道这一列有多少行。

### 第十九步：资源释放用 once 守住

`NativePayloadWriter` 有一个 `releaseOnce sync.Once` 字段。`ReleasePayloadWriter` 用 `w.releaseOnce.Do(func(){ w.builder.Release() })` 释放底层 Arrow builder，`Close()` 直接转发给它。Arrow 的 builder 持有原生内存，重复 Release 会出问题，而 `Close()` 在读写两侧的错误路径上都可能被调用多次——`sync.Once` 把"释放一次"变成结构体自己的不变式，调用方不必记。这一点与事件 reader 的 `isClosed` 布尔异曲同工：都是把幂等性下沉到被管理的对象，而不是靠调用方自律。

### 第二十步：压缩与 schema 存储由 writer properties 决定

`NewPayloadWriter` 默认用 `parquet.NewWriterProperties(parquet.WithCompression(compress.Codecs.Zstd), parquet.WithCompressionLevel(3))`。构造期注册的自定义 zstd codec（通过 `internal/storage/compress` 包的副作用导入）负责实际控制内存占用。`WithWriterProps` 可以让字段覆盖这套默认配置——`Serialize` 里传的 `getFieldWriterProps(field)` 就是按字段定制的入口。写表时还有一层开关：ArrayOfVector 与 nullable 稠密向量会用 `pqarrow.NewArrowWriterProperties(pqarrow.WithStoreSchema())`，把带 `dim`/`elementType` 的 schema 一起写进 Parquet 文件；其他类型用 `pqarrow.DefaultWriterProps()`。这样读端解向量时不必猜维度——它从文件自己的 schema 里读回来，而不是靠调用方记得传对参数。

### 第二十一步：二值向量按字节宽度切行

`AddBinaryVectorToPayload` 与浮点向量走的是两条不同的字节路径。它先算 `byteLength := dim/8`——二值向量把每个分量压成一位，所以每行宽度是维度除以八，而不是浮点数那样乘四。非 nullable 时 `numRows = len(data)/byteLength`，nullable 时按有效行数算 `expectedDataLen = validCount*byteLength` 并校验数据长度。builder 仍是 `*array.FixedSizeBinaryBuilder`，逐行 `builder.Append(data[i*byteLength:(i+1)*byteLength])`——直接切字节片段，不需要像浮点向量那样用 `math.Float32bits` 逐个转换。这解释了为什么 `MilvusDataTypeToArrowType` 里 BinaryVector 的 `ByteWidth` 是 `dim/8`：它是位打包布局，跟 FloatVector 的 `dim*4` 是两种量纲。

### 第二十二步：半精度与有符号向量直接拷字节

`AddFloat16VectorToPayload` 与 `AddBFloat16VectorToPayload` 接收的 `data` 本身就是 `[]byte`——上游已经把半精度值编码成两字节，所以这里 `byteLength = dim*2`，逐行切 `(i*byteLength, (i+1)*byteLength)` 直接 Append，不做任何数值转换。对照第九步的 FloatVector：它拿到的是 `[]float32`，必须逐元素转成 4 字节小端。两类路径的差别不在 Arrow 层（都用 `FixedSizeBinaryBuilder`），而在进入 payload 前数据是否已是字节形态。`AddInt8VectorToPayload` 同理，`byteLength = dim`，每个分量一个字节。三者共用同一个定宽 builder，只在切行宽度与是否需要数值转换上分叉。

### 第二十三步：变长复合类型的 protobuf 序列化

`AddOneArrayToPayload` 与 JSON/Geometry 路径处理的是"值本身就该当一段字节"的类型。Array 路径先用 `proto.Marshal(data)` 把 `*schemapb.ScalarField` 序列化成字节，再 `builder.Append(bytes)`；JSON 与 Geometry 直接 `Append([]byte)`。它们都用 `*array.BinaryBuilder`（变长二进制），走的是与字符串相同的 offsets 机制。这段说明 `MilvusDataTypeToArrowType` 为什么把 Array/JSON/Geometry/SparseFloatVector 都映射到 `BinaryType`：这四类在 payload 层是同一形态——一段长度不定的字节，只靠 Arrow 的变长偏移区分每行。于是三条编码路径可以进一步归约为两类：定长值（定长标量 + 定宽向量）走定长 builder，变长值（文本 + 二进制块）走变长 builder；类型分派的多数分支只是决定每个值进 builder 前如何变成字节。

### 第二十四步：向量数组的列表编码

`DataType_ArrayOfVector` 是唯一在 `NewPayloadWriter` 里另起炉灶的类型：它不走 `MilvusDataTypeToArrowType`，而是用 `VectorArrayToArrowType(*elementType, dim)` 算出元素类型，再 `arrow.ListOf(elemType)` 包成列表，`array.NewListBuilder` 建 builder。写的时候 `AddVectorArrayFieldDataToPayload` 先把 builder 断言成 `*array.ListBuilder`，按 `data.ElementType` 二次分派到 `addFloatVectorArrayToPayload` 等五个内部函数。每行先 `builder.Append(true)` 起一个列表槽，再用 `builder.ValueBuilder().(*array.FixedSizeBinaryBuilder)` 往里追加该行的若干个向量。V1 格式在这里有两道 Explicit 拒绝：`element nullable` 与 `nullable` 的 ArrayOfVector 都会报 "not supported in V1 storage format"。这说明列表编码不是"变长二进制"的一种，而是独立的嵌套布局——偏移量之外还有一层"每行含几个元素"的列表边界。

### 第二十三步：变长复合类型的 protobuf 序列化

`AddOneArrayToPayload` 与 JSON/Geometry 路径处理的是"值本身就该当一段字节"的类型。Array 路径先用 `proto.Marshal(data)` 把 `*schemapb.ScalarField` 序列化成字节，再 `builder.Append(bytes)`；JSON 与 Geometry 直接 `Append([]byte)`。它们都用 `*array.BinaryBuilder`（变长二进制），走的是与字符串相同的 offsets 机制。这段说明 `MilvusDataTypeToArrowType` 为什么把 Array/JSON/Geometry/SparseFloatVector 都映射到 `BinaryType`：这四类在 payload 层是同一形态——一段长度不定的字节，只靠 Arrow 的变长偏移区分每行。于是三条编码路径可以进一步归约为两类：定长值（定长标量 + 定宽向量）走定长 builder，变长值（文本 + 二进制块）走变长 builder；类型分派的多数分支只是决定每个值进 builder 前如何变成字节。

<figure class="wiki-viz" data-viz="milvus-datacodec-state-diff" data-kind="state-diff" data-title="编码前后同批数据的字节差异：列式去掉每行重复的类型与字段名标记"></figure>

## 一次操作里数据怎么变

看一个最小实例：3 行、2 字段（主键 Int64、标题 VarChar），一次 `Serialize` 再 `DeserializeInto`。

| 步 | 动作 | 主键 payload | 标题 payload | 产物 |
|---|---|---|---|---|
| 0 | 组装 InsertData | `Data[0]=[1,2,3]` | `Data[100]=["a","bb","ccc"]` | 列式输入 |
| 1 | 扫时间戳 | — | — | startTs/endTs 定 |
| 2 | 主键建 writer | WithNullable(false) | — | 主键 binlog writer |
| 3 | 主键写 payload | `AppendValues([1,2,3])` | — | Arrow Int64 列 |
| 4 | 标题写 payload | — | `Append("a"),Append("bb"),Append("ccc")` | Arrow String 列 + offsets |
| 5 | 各 Finish | Zstd 写表 | Zstd 写表 | 2 个 Blob |
| 6 | 读主键 | `GetDataFromPayload→[1,2,3]` | — | `Data[0]=[1,2,3]` |
| 7 | 读标题 | — | →`["a","bb","ccc"]` | `Data[100]=[...]` |
| 8 | 按行下标拼 | 行1=(1,"a") | 行2=(2,"bb") | 3 行恢复 |

三个观察点。第一，主键列是定长的 `Int64Builder`，3 个值连续 24 字节；标题列是变长的 `StringBuilder`，值连续存放但每行起点靠 offsets 索引——这就是"长度表"。第二，字段名与类型只在描述事件里各写一次，不是每行重复；列式省下的正是这部分行头开销。第三，恢复行序不靠行号，靠两列各自 append 的下标对齐：主键第 2 个值与标题第 2 个值组成第 2 行。这一步完全对称于写入期的按行顺序 append——编码时按行序把值放进各列，解码时按列读回再按同序放到行槽，任何一侧改变顺序都会让行错位。

再看类型差异的代价。若把标题换成 768 维 FloatVector，payload 变成 `FixedSizeBinaryType{ByteWidth:3072}`，每行向量一段 3072 字节、没有 offsets，但列整体更大。这解释了为什么向量列的编码路径与文本列分开：一个是定宽大块拷贝，一个是变长偏移管理。列式布局让查询只读向量列时不必解码标题的 offsets，也不必读标题的字节。

考虑多 block 的场景。若这 1000 行被上游切成两个 block（600+400），`Serialize` 仍为每个字段只建一个事件 writer：第一个 block 的 600 个主键值先 `AppendValues` 进 Int64 builder，第二个 block 的 400 个再追加一次。最终一条 insert 事件的 payload 里是连续的 1000 个值，block 边界在编码后消失——描述事件 extras 里那两个 `original_size` 记录的是两个 block 的原始内存大小，但 payload 本身不标 block 边界。换句话说，block 只是上游的组装单位，不影响 binlog 的物理事件数。这与 f14 里"一个字段可串多条事件"并不矛盾：那说的是多次 `Serialize` 调用各写一条事件，而一次 `Serialize` 内部的多 block 合并进一条事件。

再看编码收缩的实际量级。Int64 列 1000 行原始内存 8000 字节，写成 Parquet 后仍是定长列加 Zstd 压缩，重复或递增的主键值压缩率很高；VarChar 列原始内存里每个 string 有 Go 对象头开销，写进 Arrow 后只剩值字节加 offsets，省掉的是 Go 运行时的对象成本。这正是"列式省在每行不再重复字段名与类型标记"之外的第二层收益：同类值相邻让压缩更有效，定长布局让对象头消失。

## 关键取舍

### 按字段拆列 vs 行式单文件

四字段一份文件换来选择性读取与按类型编码；代价是拼行跨文件、manifest 要登记更多路径。`Serialize` 坚决按字段循环，因为向量检索的典型负载是"读向量 + 少量标量"，行式会让每次查询背上无用列的 IO。

### Arrow/Parquet vs 手写字节布局

payload 交由 Arrow builder 与 Parquet writer，省去手 maintain offset/validity 的复杂度，还白得 Zstd 压缩与跨语言 schema。代价是引入 Apache Arrow Go 依赖与一层类型转换（`MilvusDataTypeToArrowType`）。对需要 C++ 读的同构格式，Arrow 的标准化比私有布局更稳。

### 一次 AppendValues vs 逐元素追加

定长标量走 `AppendValues` 整段拷贝，快；变长文本只能逐元素 `Append`，因为每行长度不同。这是数据形态决定的，不是实现偷懒——定长列天然可批量，变长列天然要逐项记偏移。

### 统一 Zstd vs 按类型选压缩

writer properties 统一 Zstd level 3，简单可预测；代价是文本与向量用同一压缩级别，不能针对向量调低压缩换取速度。对段级 binlog 这是可接受的默认。

## 边界与常见误解

**误解一：以为 `InsertData` 是先按行存再在 Serialize 里转置。** 不是。`InsertData.Data` 本身就是 `map[FieldID]FieldData`，输入已是列式；Serialize 做的是把多 block 的同字段列合并成一份 payload。

**误解二：以为向量 payload 每行带长度前缀。** 不带。稠密向量走 `FixedSizeBinaryType`，宽度写死在 Arrow schema 的 `ByteWidth`（`dim*4` 等），每行等长，没有逐行长度。

**误解三：以为"变长列的长度表"是 Milvus 手写的结构。** 不是。它由 Arrow `StringBuilder`/`BinaryBuilder` 的 offsets 维护，写 Parquet 时持久化；Milvus 不自己拼偏移数组。

**误解四：以为 `AddFieldDataToPayload` 逐字段建一个 payload writer。** 它只做类型分派与追加，writer 由 `NextInsertEventWriter` 在循环外建一次，所有 block 共用。

**误解五：以为 nullable 字段的 validData 可以随意长度。** 不行。`AddInt64ToPayload` 等严格校验：非 nullable 时 validData 必须为空，nullable 时长度必须等于数据长度。

**误解六：以为 `FinishPayloadWriter` 可重复调用。** 不行。它在开头检查 `finished`，重复调报 "can't reuse a finished writer"。

**误解七：以为列名写进每段 payload。** 不是。每张 Arrow 表只有一列，字段名固定叫 `val`；真正的字段名与 FieldID 在描述事件里，payload 不重复。

**误解八：以为 Encode 与 Decode 的类型可以各自推断。** 不行。两侧都按 `DataType` 硬断言具体切片类型，不一致会 panic，靠 schema 对齐保证。

**误解九：以为 Reserve 是正确性所必需的。** 不是。它是给 Arrow builder 的容量提示，只影响扩容次数与峰值内存，不调也能正确写入。

**误解十：以为 nullable 位图是独立的大结构。** 它只是与值等长的 `[]bool`，跟着值一起进 Arrow builder、写进列、读回后再 append 进 `FieldData.ValidData`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/storage/data_codec.go` | `InsertCodec.Serialize` | 按字段循环转置、装配选项、产出 Blob |
| `internal/storage/data_codec.go` | `AddFieldDataToPayload` | 按 DataType 分派定长/向量/变长三条编码路径 |
| `internal/storage/data_codec.go` | `DeserializeInto` / `AddInsertData` | 反向按列读回并追加恢复行序 |
| `internal/storage/payload_writer.go` | `NewPayloadWriter` | 按类型与选项构造 Arrow builder |
| `internal/storage/payload_writer.go` | `MilvusDataTypeToArrowType` | Milvus 类型到 Arrow 类型的映射总表 |
| `internal/storage/payload_writer.go` | `FinishPayloadWriter` | 把 Arrow 列写成 Parquet 字节 |
| `internal/storage/insert_data.go` | `InsertData` | 字段 id 到列容器的 map |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：`data_codec.go`、`payload_writer.go`、`payload.go` 的出处。
- [Apache Arrow Go 文档](https://pkg.go.dev/github.com/apache/arrow/go/v17/arrow)：`StringBuilder`、`FixedSizeBinaryBuilder` 与 offsets 的实现依据。
- [Parquet 列式存储格式](https://parquet.apache.org/docs/)：列式编码与按列读取的原理背景。

## 与主核 / AI 的关系

主核写入是行式记录顺序追加，一条提交写一段连续日志；Milvus 把一批记录转置成列再编码，查询按列读。对照这一页，六条工程启示：

1. **输入形态决定编码路径。** 定长列可整段拷贝，变长列必须逐项记偏移。让 agent 设计序列化时，先按数据形态分流，不要一套逻辑套所有类型。

2. **类型信息只写一次。** schema 与字段名放描述头、payload 只存值，省掉每行重复标记。让 agent 设计格式时，把元数据与数据分离。

3. **借成熟格式而非自研。** Arrow/Parquet 提供了 offsets、validity、压缩与跨语言 schema，省去手写字节布局的坑。让 agent 选存储格式时，优先复用标准库。

4. **选项层解耦配置与逻辑。** `PayloadWriterOptions` 让同一 writer 支持所有类型。让 agent 写编码器时，把类型差异收敛到配置注入，而不是散落 if-else。

5. **隐式契约要测试守住。** 编解码两侧按同一 DataType 硬断言，不一致会 panic。让 agent 写对称的 encode/decode 时，必须有往返测试覆盖每种类型。

6. **顺序即行身份时要写清楚。** 写入按行 append、读取按事件 append，行序靠对称恢复。让 agent 设计无显式主键索引的列存时，把顺序契约写进文档与测试。
