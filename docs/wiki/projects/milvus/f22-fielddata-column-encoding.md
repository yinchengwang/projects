---
project: milvus
feature: fielddata-column-encoding
title: 字段数据序列化 FieldData 的列编码细节
page_type: feature
schema_version: 2
refs:
  - path: internal/storage/field_data.go
    symbols: [FieldData, FieldDataBuilder, Build, WithCapacity, WithMemoryTracking, StringFieldData, BoolFieldData, RowNum, GetRowSize, GetMemorySize, trackAppendedSize]
  - path: internal/storage/data_codec.go
    symbols: [InsertCodec, Serialize, AddFieldDataToPayload, Blob]
  - path: internal/storage/payload_writer.go
    symbols: [NativePayloadWriter, NewPayloadWriter, WithDim, WithNullable, WithElementType, AddBoolToPayload, AddOneStringToPayload, AddFloatVectorToPayload, validateNullableVectorValidData, MilvusDataTypeToArrowType, FinishPayloadWriter, Reserve, GetPayloadBufferFromWriter]
  - path: internal/storage/event_writer.go
    symbols: [insertEventWriter, PayloadWriterInterface]
  - path: internal/storage/payload.go
    symbols: [PayloadWriterInterface, AddBoolToPayload, FinishPayloadWriter, GetPayloadBufferFromWriter]
  - path: internal/storage/utils.go
    symbols: [NullableInt]
---

# 字段数据序列化 FieldData 的列编码细节

## 先讲个场景

一个集合有五列：Bool 标记、Int64 主键、Float 分数、VarChar 标题和 128 维 FloatVector。proxy 把用户的一批行按列拆好交给 DataNode，DataNode 要把每一列写成一段独立的字节，再封进 binlog 事件。问题来了：这几列的物理形态完全不同——Bool 一位或一字节、Int64 八字节、标题长短不一、向量则是 128 个 float 连成一块。读端拿到一段字节时，怎么知道该按哪种方式解读？

Milvus 的答案不在字节里塞一个"类型码前缀"，而在两处：**schema 里的 `DataType`** 与 **payload 里的 Arrow 类型**。`FieldData` 是内存中的列容器，`FieldDataBuilder.Build()` 按 `DataType` 造出对应的具体类型；落盘时 `AddFieldDataToPayload` 按同一个 `DataType` 分派到 `NativePayloadWriter` 的专门方法，写出带类型的 Arrow 数组，最后由 `FinishPayloadWriter` 写成 Parquet。读端从 schema 或 Parquet 的 Arrow schema 拿到类型，就知道选哪个解码器。所谓"类型码决定解释方式、数据段紧随其后"，在真实代码里表现为"类型在元数据里，数据段是同构的 Arrow/Parquet 列"。

这一页就按这个真实路径讲：`FieldData` 的内存布局、`AddFieldDataToPayload` 的类型分派、定长数值如何用 Arrow builder 紧排、变长文本如何靠偏移量定位、向量如何按维展开成连续字节，以及 nullable 向量为什么走另一条二进制路径。读懂这条链，就能解释为什么"列宽预测必须先知道类型"，以及为什么随机读一行文本需要两次定位。

## 一句话职责

把一列 `FieldData` 按 `DataType` 交给对应的 `Add*ToPayload` 编码器：定长按宽度紧排、变长带偏移、向量按维展开成连续定宽字节，最终写成带 Arrow 类型的 Parquet payload，让读端凭类型选解码器。

## 机制是什么

### 类型在元数据里，不在每行字节前

`AddFieldDataToPayload(eventWriter, dataType, singleData)` 是一个大的 `switch dataType`。Bool 分支取 `singleData.(*BoolFieldData).Data` 调 `AddBoolToPayload`；Int8/16/32/64、Float、Double、Timestamptz 各自取对应具体 FieldData 调专门方法；String/VarChar/Text 合并成一个分支，逐行调 `AddOneStringToPayload`；FloatVector 调 `AddFloatVectorToPayload` 并额外传 `Dim` 与 `ValidData`。类型既不重复写进每行，也不靠猜——schema 里的 `DataType` 是唯一分派依据，payload 里的 Arrow 类型则是它落到文件格式上的投影。

### 定长数值走 Arrow builder 的 AppendValues

`AddBoolToPayload`、`AddInt8ToPayload`、`AddInt64ToPayload`、`AddFloatToPayload` 等方法结构几乎一致：先检查 `finished`、数据非空、nullable 时 `len(data) == len(validData)`，再把 builder 断言成对应的具体类型（如 `*array.Int64Builder`、`*array.Float32Builder`），最后 `builder.AppendValues(data, validData)`。合法性和类型断言都在写之前完成，错误统一走 `merr.WrapErrParameterInvalidMsg`。这些列在 Arrow 里是定宽数组，写进 Parquet 后天然紧排，不需要额外的长度信息。

### 变长文本逐行 Append，偏移由 Arrow 维护

`AddOneStringToPayload` 一次追加一个字符串：builder 是 `*array.StringBuilder`，有效就 `builder.Append(data)`，无效就 `builder.AppendNull()`。字符串本身不预先写长度前缀——Arrow 的 StringBuilder 内部维护 offsets 缓冲区，Parquet 写端把它编码成偏移与数据段。对应地，`StringFieldData.GetRowSize(i)` 返回 `len(data.Data[i]) + 16`，其中 16 是每行的固定开销估计。`FieldData` 接口同时提供 `GetRowSize(i)` 与 `GetMemorySize()`，让上层在不解析 payload 的情况下估算列宽。

### 向量按维展开成连续定宽块

`AddFloatVectorToPayload(data []float32, dim int, validData []bool)` 先把非 nullable 的行数算成 `len(data)/dim`，再取 `byteLength := dim * 4`。它用 `*array.FixedSizeBinaryBuilder`，逐行把 `data[i*dim:(i+1)*dim]` 里的每个 float 经 `math.Float32bits` 转成 4 字节，用 `common.Endian.PutUint32` 写进 `bytesData`，然后 `builder.Append(bytesData)`。整个向量是一块连续定宽字节，行与行之间没有分隔标记——读端靠 `dim*4` 这个固定宽度切分。`MilvusDataTypeToArrowType` 把 FloatVector 映成 `arrow.FixedSizeBinaryType{ByteWidth: dim * 4}`，BinaryVector 映成 `dim/8`，Float16/BFloat16 映成 `dim*2`，Int8Vector 映成 `dim`。

### nullable 向量走二进制路径而非定宽路径

`NewPayloadWriter` 在 `w.nullable && IsSupportedNullableVectorType(colType) && !IsSparseFloatVectorType(colType)` 时把类型改成 `arrow.BinaryType{}`、builder 换成 `*array.BinaryBuilder`，不再用定宽 builder。对应地，`AddFloatVectorToPayload` 的 nullable 分支先 `validateNullableVectorValidData(validData)` 数出有效行数，要求 `len(data) == validCount*dim`，然后只对有效行写字节、对空行 `AppendNull()`。`FinishPayloadWriter` 为这种列在 Arrow 元数据里写 `dim`，读端因此仍能按维展开——只是行位置要靠 validData 位图还原。这正是 f19 里 `CheckAligned` 按有效行数算向量字节的编码侧对应物。

<figure class="wiki-viz" data-viz="milvus-fielddata-type-layout" data-kind="struct-layout" data-title="DataType 决定的列编码布局：类型在元数据、同构数据段紧随其后"></figure>

## 数据结构长什么样

### FieldData 接口：一列数据的统一视图

`FieldData` 接口定义了一列的全部操作：`RowNum()`、`GetRowSize(i)`、`GetMemorySize()`、`GetRow(i)`、`GetDataRows()`、`GetDataType()`、`GetNullable()`、`GetValidData()`，以及 `AppendRow`、`AppendRows`、`AppendDataRows`、`AppendValidDataRows`、`CopyFrom`。注释强调内存追踪默认关闭，`WithMemoryTracking` 开启后只有 `Append*` 与 `CopyFrom` 能改数据，且会增量更新大小缓存；定宽标量与扁平稠密向量的大小是常数时间算出，变长字段才需要扫描或未追踪时的估算。这个接口把"列"抽象成可追加、可复制、可计量的对象，写路径只依赖接口而非具体结构。

### FieldDataBuilder 按类型造具体列

`NewFieldDataBuilder(dataType, schema)` 返回 builder，`WithCapacity(capacity)` 设预分配提示，`WithMemoryTracking()` 开追踪，`Build()` 按 `DataType` switch 到 `newBoolFieldData`、`newInt64FieldData`、`newStringFieldData`、`newFloatVectorFieldData` 等具体构造。`WithCapacity` 的注释说明预留容量不计入 `GetMemorySize`，非 nullable 扁平稠密向量按维度放大 payload 容量，nullable 向量只预留提示的元素数。也就是说"这一列占多少内存"与"这一列预留了多少槽位"是两个概念，计量只算实际内容。

### BoolFieldData：定宽一列的样子

`BoolFieldData` 只有三个字段：`Data []bool`、`ValidData []bool`、`Nullable bool`。`RowNum()` 返回 `len(Data)`，`GetRowSize(i)` 恒返回 1，`GetMemorySize()` 用 `binary.Size` 累加 Data、ValidData 与 Nullable。nullable 时 `AppendRow(nil)` 会往 Data 追加 false、往 ValidData 追加 false——数据槽与有效性槽一一对应。这是定宽列最简的形态：数据数组加一条可选的位图，没有任何偏移或长度结构。

### StringFieldData：变长一列的样子

`StringFieldData` 有 `Data []string`、`DataType`、`ValidData []bool`、`Nullable`，外加 `trackMemory` 与 `memorySize`。`GetRowSize(i)` 是 `len(Data[i]) + 16`；`AppendRow(nil)` 在 nullable 时追加空串与 false，`AppendRow(string)` 追加值与 true。`trackMemory` 开启时，`memorySize` 从 1（nullable 标志）起算，`Append*` 经 `trackAppendedSize` 增量更新——注释特别指出，即使追加过程中出错，已经生效的改动也会反映进缓存。变长列的内存成本因此不是固定宽度乘以行数，而是逐行内容长度之和加固定开销。

### NativePayloadWriter：类型到 builder 的转换器

`NativePayloadWriter` 持有 `dataType`、`elementType`、`arrowType`、`builder array.Builder`、`finished`、`flushedRows`、`output *bytes.Buffer`、`dim *NullableInt`、`nullable` 与 `writerProps`。`NewPayloadWriter` 先按类型补齐选项：非稀疏向量必须有 `dim`，否则报 `incorrect input numbers`；稀疏向量不需要 dim，其余类型把 dim 设成 1；`ArrayOfVector` 必须有 `elementType`。默认 writerProps 用 Zstd、压缩级别 3。`NullableInt` 是"有无值"与"值"分开的结构，让 dim 既能表示"未提供"也能表示 0 以外的合法值。

### insertEventWriter 与 Blob

`insertEventWriter` 把一个 payload writer 包进 binlog 事件：`Reserve(rowNum)` 预留行数，`SetEventTimestamp` 记录时间区间，`Finish()` 调底层 `FinishPayloadWriter`，`GetBuffer()` 取字节。`AddFieldDataToPayload` 被 `InsertCodec.Serialize` 对每列调用一次，结果连同 `MemorySize`、`RowNum` 装进一个 `Blob{Key: fieldID, Value: buffer}`。一列一个 Blob 是 binlog V1 的组织方式；V3 的列组则把多列合成一个 Parquet 文件，但列内编码仍走同一套 Arrow builder。

### 具体 FieldData 的共性

无论 Bool、Int64 还是 FloatVector，每个具体 FieldData 都实现同一组方法：`RowNum()` 返回 `len(Data)`，`GetRow(i)` 先看 nullable 且无效则返 nil、否则返回 `Data[i]`，`GetDataRows()` 直接暴露底层切片，`GetDataType()` 返回固定的类型枚举，`GetValidData()` 返回位图。nullable 时 `AppendRow(nil)` 统一往数据切片追加零值、往 ValidData 追加 false——数据槽与有效性槽始终等长。这个共性让 `AddFieldDataToPayload` 可以先用类型 switch 确定具体结构，再安全地取 `Data` 与 `ValidData` 两个切片交给编码器。

### 向量列的维度字段

`FloatVectorFieldData` 除了 `Data []float32`、`ValidData`、`Nullable` 还多一个 `Dim int`。`GetMemorySize` 对扁平稠密向量是常数时间——因为它等于 `len(Data)*4 + len(ValidData)` 一类简单计算，不必逐元素扫。这个 `Dim` 在 `serializeField` 里被取出变成 `WithDim(int(dim))`，再传到 `NativePayloadWriter`，最终既决定 `FixedSizeBinaryType.ByteWidth`，也写进 Arrow 元数据。少了它，读端即使知道"这是向量列"也算不出每行的字节宽度。

<figure class="wiki-viz" data-viz="milvus-fielddata-width-grid" data-kind="matrix-grid" data-title="各字段类型的编码宽度对照格：布尔一字节、浮点四字节、向量按维展开"></figure>

## 怎么实现的

### 第一步：按类型造出内存列

`InsertData` 收到一批行后，对每个字段调 `NewFieldData(dataType, fieldSchema)`（内部就是 `NewFieldDataBuilder(...).Build()`），得到具体 FieldData。Bool 造 `BoolFieldData`，Int64 造 `Int64FieldData`，VarChar 造 `StringFieldData`，FloatVector 造 `FloatVectorFieldData`。随后 `AppendRow` 或 `AppendDataRows` 把数据填进去；nullable 字段同时填 `ValidData`。此时数据仍是 Go 切片，没有任何字节序列化发生。

### 第二步：为每列准备 payload writer

`InsertCodec.Serialize` 的 `serializeField` 闭包按字段类型组装 `payloadWriterOpts`：向量字段用 `WithDim(int(dim))` 把 schema 维度传进去，`ArrayOfVector` 再加 `WithElementType(field.GetElementType())`，nullable 字段加 `WithNullable`。接着 `writer.NextInsertEventWriter(payloadWriterOpts...)` 创建 `insertEventWriter`，`SetEventTimestamp(startTs, endTs)`、`Reserve(int(rowNum))`。`Reserve` 最终调到 `NativePayloadWriter.builder.Reserve(size)`，提前给 Arrow builder 分配空间，避免逐行扩容。

### 第三步：分派到类型专属编码器

对每个数据块，`singleData := block.Data[field.FieldID]`，先 `singleData.GetMemorySize()` 累加进 `memorySize`，再 `AddFieldDataToPayload(eventWriter, field.DataType, singleData)`。这个函数按 `DataType` switch：Bool/Int8/16/32/64/Float/Double/Timestamptz 各调对应的 `Add*ToPayload`；String/VarChar/Text 走 `AddOneStringToPayload` 循环；Array/JSON/Geometry 先把值 proto.Marshal 或原样写入 `BinaryBuilder`；FloatVector/BinaryVector/Float16/BFloat16/Int8Vector 各调自己的向量编码器；SparseFloatVector 调 `AddSparseFloatVectorToPayload`；`ArrayOfVector` 调 `AddVectorArrayFieldDataToPayload`。任一步出错就关掉 eventWriter 与 writer 并返回。

### 第四步：定宽列的紧排过程

以 Int64 为例，`AddInt64ToPayload` 把 builder 断言成 `*array.Int64Builder`，调 `builder.AppendValues(data, validData)`。Arrow 的 `AppendValues` 一次写入整个切片，值区连续、有效位图单独存放；nullable 时无效位置的值槽仍占位，但被位图标记为 null。Bool 用 `*array.BooleanBuilder`，Int8 用 `*array.Int8Builder`，Float 用 `*array.Float32Builder`，Double 用 `*array.Float64Builder`。整个过程中没有"每行前面写长度"的动作——列宽由 Arrow 类型固定，读端按类型就能定位第 i 行。

### 第五步：变长文本的偏移与内容

`AddOneStringToPayload` 一次处理一个字符串：`!isValid` 且 `!nullable` 直接报错；否则 `builder.AppendNull()` 或 `builder.Append(data)`。`StringBuilder` 内部维护 offsets 数组，每追加一个值就在偏移表尾部记下当前内容长度。读端要取第 i 行文本时，先读 offsets[i] 与 offsets[i+1] 得到起止位置，再回内容段截取——这就是"随机取一行文本要两次定位"：第一次定位偏移表，第二次按偏移定位内容。与定宽列一次算出 `i*width` 相比，变长列多了一次间接寻址，换来的是不需要为最长字符串预留空间。

### 第六步：向量按维展开成定宽块

`AddFloatVectorToPayload` 的非 nullable 分支用 `*array.FixedSizeBinaryBuilder`。它先算 `byteLength = dim*4`，分配一个复用的 `bytesData []byte`；逐行取 `vec := data[i*dim:(i+1)*dim]`，对每个 float 做 `math.Float32bits` 再 `common.Endian.PutUint32(bytesData[j*4:], bytes)`，最后 `builder.Append(bytesData)`。注意 `bytesData` 在循环外分配、循环内复用——Arrow 的 Append 会拷贝内容，所以这样做既避免每行分配又不会串数据。BinaryVector 的 byteLength 是 `dim/8`，直接按字节切片追加；Float16/BFloat16 是 `dim*2`；Int8Vector 是 `dim`，经 `arrow.Int8Traits.CastToBytes` 转成字节。

### 第七步：nullable 向量的有效行紧凑布局

nullable 分支先 `validateNullableVectorValidData(validData)`，它要求 validData 非空并返回 `funcutil.CountValidRows(validData)`。编码器据此检查 `len(data) == validCount*dim`（或 `validCount*byteLength`），不一致就报出期望长度。随后 builder 换成 `*array.BinaryBuilder`，逐行判断 validData：无效就 `AppendNull()`，有效才从 `data` 里按 `dataIdx` 取下一个向量写字节，`dataIdx` 只在有效行递增。这样 payload 里只存有效行的向量字节，空行由位图占位——`FinishPayloadWriter` 又在 Arrow 元数据里写入 `dim`，读端两样信息都有，才能把紧凑字节放回逻辑行槽。

### 第八步：收口成带类型的 Parquet

`FinishPayloadWriter` 先置 `finished = true`（之后任何 Add 都会被拒），按类型准备元数据：`ArrayOfVector` 写 `elementType` 与 `dim`，nullable 向量写 `dim`。然后构造一个只有一列、列名叫 `val` 的 Arrow schema，`field.Type = w.arrowType`、`field.Nullable = w.nullable`、`field.Metadata = metadata`；把 builder 产出的数组包成 `arrow.Column` 与 `arrow.Table`，用 `pqarrow.WriteTable` 写进 `output` buffer。对于 `ArrayOfVector` 与 nullable 向量，writerProps 额外开 `WithStoreSchema()`，确保元数据随文件保存。`GetPayloadBufferFromWriter` 取 `output.Bytes()`，空 buffer 报 `empty buffer`——C++ 侧把空 buffer 当错误，Go 侧提前对齐。

### 第九步：类型映射决定读端解码器

`MilvusDataTypeToArrowType` 是"类型码决定解释方式"的落点：Bool→`BooleanType`、Int8/16/32/64→对应 `Int*Type`、Int64 与 Timestamptz 都→`Int64Type`、VarChar/String/Text→`StringType`、Array/JSON/Geometry→`BinaryType`、各稠密向量→`FixedSizeBinaryType{ByteWidth: ...}`、SparseFloatVector→`BinaryType`。读端从 Parquet 的 Arrow schema 读到这个类型，就知道该用哪种解码器、每行多宽、是否要读偏移表。`ArrayOfVector` 走 `VectorArrayToArrowType` 单独处理，并在元数据里记 elementType 与 dim——因为单看 `ListType` 无法知道元素向量的维度。

### 第十步：内存计量与写入解耦

`GetMemorySize` 与 `GetRowSize` 服务于写入期的估算，不参与字节编码。变长字段开 `WithMemoryTracking` 后，`AppendDataRows` / `AppendValidDataRows` 各自 `defer trackAppendedSize(len(Data), len(ValidData))`，只更新受影响的那一半缓存；`GetMemorySize` 直接返回缓存值，不再扫描。未开追踪时回退到扫描式 `getMemorySize`。这套机制让 `serializeField` 里的 `blockMemorySize := singleData.GetMemorySize()` 是便宜的——写入期需要它来填 Blob 的 `MemorySize`，但不想为计量再遍历一遍所有字符串。

<figure class="wiki-viz" data-viz="milvus-fielddata-varlen-segments" data-kind="array-segments" data-title="变长文本列的长度偏移段与内容段：取一行要先查偏移再跳内容"></figure>

## 一次操作里数据怎么变

看一个最小实例：集合有 VarChar 标题与 4 维 FloatVector 两列，用户写入 3 行。标题分别是 "a"、"hello"、"世界"，向量是三组 4 个 float。

| 步 | 动作 | 数据形态 | 说明 |
|---|---|---|---|
| 0 | `NewFieldData` | Go 切片 | 造出 `StringFieldData` 与 `FloatVectorFieldData` |
| 1 | `AppendRow` | Data/ValidData 填入 | nullable 时同步填有效性位图 |
| 2 | `serializeField` 准备 | payloadWriterOpts | 向量带 `WithDim(4)` |
| 3 | `Reserve(3)` | Arrow builder 预分配 | 避免逐行扩容 |
| 4 | 标题列分派 | `AddOneStringToPayload` ×3 | StringBuilder 追加 3 个值，内部记 3 个偏移 |
| 5 | 向量列分派 | `AddFloatVectorToPayload` | 每行 4 个 float→16 字节，定宽块连排 |
| 6 | `FinishPayloadWriter` | Arrow Table | 两列各一个 `val` 列，类型写在 schema |
| 7 | `pqarrow.WriteTable` | Parquet buffer | Zstd 压缩，可变列带偏移、定宽列紧排 |
| 8 | `GetBuffer` → `Blob` | 每个 FieldID 一个 Blob | 记录 MemorySize 与 RowNum |

两个观察点。第一，第 4 步和第 5 步的数据形态完全不同：标题列在 Arrow 里是 `StringType`，读第 2 行要先取 offsets[1]、offsets[2] 再去内容段切；向量列是 `FixedSizeBinaryType{ByteWidth: 16}`，第 2 行的字节起点就是 `16*2 = 32`，一次算术就能定位。第二，第 6 步把类型写进 schema 而不是每行——读端打开 Parquet 时先读 schema，看到 `StringType` 就走偏移解码，看到 `FixedSizeBinaryType(16)` 就按 16 字节切块。这就是为什么"列宽预测必须先知道类型"：不知道类型，连"一行有多宽"这个问题都无法回答。

这也解释了为什么 blobs 里的 `MemorySize` 取自 `singleData.GetMemorySize()` 而不是 payload buffer 的长度：前者是写入期就能拿到的内存估算，后者要等 `FinishPayloadWriter` 与 Zstd 压缩之后才知道，而且会被压缩率改变。上层用 `MemorySize` 做的是资源计量与内存压力判断，用 `LogSize`（压缩后字节）做的是存储计费——两个数字服务不同目的，所以一列里同时记着。对应的还有 `writer.AddExtra(originalSizeKey, ...)`，把单块的内存大小写进事件附加信息，供读端在解码时预留缓冲区。

再看 nullable 向量的边界。若上面的向量列是 nullable，validData 为 `[true,false,true]`，则 payload 里只会有第 1、3 行的向量字节（各 16 字节，共 32 字节），第 2 行标记为 null。`AddFloatVectorToPayload` 要求传入的 `data` 长度恰好是 `validCount*dim = 2*4 = 8` 个 float，而不是 12 个——多传或少传都会在 `validateNullableVectorValidData` 之后的长度检查里报错。读端靠 validData 位图知道哪两行有值，靠元数据里的 `dim=4` 知道每块 16 字节。写端、读端与 f19 的 `CheckAligned` 三方共用"有效行数 × 每行宽度"这一个口径，任何一方改了口径都会立刻在长度检查处暴露。

## 关键取舍

### 类型放元数据 vs 每行带类型码

把类型放在 schema 与 Arrow schema 里，省掉每行一个类型字节，代价是 payload 不能脱离 schema 独立解读。Milvus 的 binlog Blob 与 V3 列组都和 schema 一起登记，所以这个前提成立；若要做自描述的单行导出，就需要另带类型头。

### StringBuilder 的偏移间接寻址 vs 定长预留

变长列靠偏移表定位，读一行多一次间接寻址，但不用为最长字符串浪费空间。定长向量列用 `FixedSizeBinaryType`，一次算术定位，但要求每行严格同宽——nullable 时还要靠位图与紧凑存储补回"空行不占字节"的语义。

### 逐行 Append vs 批量 AppendValues

定宽类型走 `AppendValues(data, validData)` 一次成批写入，变长字符串只能逐行 `Append`，因为每行长度不同。这不是实现偷懒，而是数据形态决定的：批量接口只适用于元素等宽的数组。

## 边界与常见误解

**误解一：以为每行字节前有一个类型码。** 类型在 schema 与 Arrow schema 里，不在行内。

**误解二：以为 StringFieldData 存的是带长度前缀的字节。** 内存里是 `[]string`，写盘时由 Arrow StringBuilder 维护偏移。

**误解三：以为 `GetRowSize(i)` 对定宽列也逐行算。** Bool 恒返回 1，定宽列是常数时间。

**误解四：以为向量按 float 逐个写散字节。** 它先转成定宽字节块再整块 Append，行内连续、行间等宽。

**误解五：以为 nullable 向量仍按总行数存字节。** 只存有效行的字节，空行由 validData 位图标记。

**误解六：以为 `dim` 对稀疏向量也是必需选项。** `NewPayloadWriter` 明确跳过稀疏向量的 dim 检查。

**误解七：以为 Timestamptz 有独立的 Arrow 类型。** 它和 Int64 一样映成 `Int64Type`。

**误解八：以为 `GetMemorySize()` 总是扫描全部数据。** 开启 `WithMemoryTracking` 后返回增量维护的缓存。

**误解九：以为 `ArrayOfVector` 只看 Arrow 类型就够了。** 还需要元数据里的 `elementType` 与 `dim` 才能解码。

**误解十：以为 `FinishPayloadWriter` 之后还能追加数据。** 它置 `finished = true`，后续 Add 全部报错。

**误解十一：以为 Blob 的 `MemorySize` 是压缩后的字节数。** 它来自 `GetMemorySize()`，是内存估算；压缩后大小是另一个字段。

**误解十二：以为 `NullableInt` 只是 int 的别名。** 它把"是否有值"与"值"分开，才能区分未提供 dim 与合法 dim。

**误解十三：以为 `ArrayOfVector` 的元数据只有 dim。** 还有 `elementType`，两者合起来才能确定元素向量的类型与宽度。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/storage/field_data.go` | `FieldDataBuilder.Build` / `StringFieldData` | 按 DataType 造列、变长列的内存布局与计量 |
| `internal/storage/data_codec.go` | `AddFieldDataToPayload` / `Serialize` | 按类型分派编码器、每列封成 Blob |
| `internal/storage/payload_writer.go` | `AddBoolToPayload` / `AddOneStringToPayload` / `AddFloatVectorToPayload` | 定长紧排、变长偏移、向量定宽展开 |
| `internal/storage/payload_writer.go` | `MilvusDataTypeToArrowType` / `FinishPayloadWriter` | 类型到 Arrow 类型的映射与 Parquet 收口 |
| `internal/storage/event_writer.go` | `insertEventWriter` / `PayloadWriterInterface` | 把一个 payload writer 包进 binlog 事件 |
| `internal/storage/utils.go` | `NullableInt` | dim 的"有/无值"二元表示 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：`field_data.go`、`payload_writer.go`、`data_codec.go` 的出处。
- [Apache Arrow 列存格式](https://arrow.apache.org/docs/format/Columnar.html)：定宽数组、String 偏移与 FixedSizeBinary 的内存布局。
- [Apache Parquet 文档](https://parquet.apache.org/docs/)：列存文件的 schema、压缩与列块组织。

## 与主核 / AI 的关系

主核 `engine/db/` 把 tuple 按列写进页槽并对齐，Milvus 把同一职责做成"DataType 决定 Arrow 类型、Arrow 类型决定物理布局"。对照这一页，六条工程启示：

1. **类型决定解码方式，别把类型藏进数据。** 让 agent 设计序列化时，把类型放进 schema 而非每行前缀，读写两端只认一份元数据。

2. **定宽与变长要分开走两条编码路径。** `AppendValues` 与逐行 `Append` 的差别来自数据形态；让 agent 选批处理接口时先看元素是否等宽。

3. **空值不要占满额字节。** nullable 向量只存有效行、位图占位；让 agent 设计可空列时，统一"有效行数 × 每行宽度"这一个口径。

4. **可复用缓冲区要配合会拷贝的 Append。** `bytesData` 在循环外分配、循环内复用，因为 Arrow Append 会拷贝；让 agent 做内存优化时先确认目标 API 的拷贝语义。

5. **计量与编码解耦。** `GetMemorySize` 只服务估算、不参与字节编码；让 agent 设计可观测性时，避免让统计路径反过来污染数据路径。

6. **终态要加锁。** `FinishPayloadWriter` 置 `finished` 后拒绝所有追加；让 agent 实现"一次性写出"组件时，把终结状态写成显式不变量。
