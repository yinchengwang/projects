---
project: milvus
feature: event-header-format
title: 事件格式：EventHeader 与事件类型编码
page_type: feature
schema_version: 2
refs:
  - path: internal/storage/event_header.go
    symbols: [baseEventHeader, descriptorEventHeader, readEventHeader, newEventHeader, GetMemoryUsageInBytes]
  - path: internal/storage/event_writer.go
    symbols: [EventTypeCode, DescriptorEventType, InsertEventType, DeleteEventType, EventTypeEnd, String]
  - path: internal/storage/event_data.go
    symbols: [eventData, insertEventData, deleteEventData, getEventFixPartSize, FinishExtra, newDescriptorEventData]
  - path: internal/storage/binlog_reader.go
    symbols: [readMagicNumber, ReadDescriptorEvent, NewBinlogReader, NextEventReader, MagicNumber]
  - path: internal/storage/event_reader.go
    symbols: [EventReader, readHeader, readData, newEventReader, PayloadReaderInterface]
  - path: internal/core/src/storage/Event.h
    symbols: [EventHeader, event_type_, next_position_, GetEventHeaderSize]
---

# 事件格式：EventHeader 与事件类型编码

## 先讲个场景

想象你是值班工程师，用户报告某个集合查询时偶尔报错，你从对象存储里捞回一个 binlog 文件，用十六进制工具打开：开头四个字节是 `bc fa ff 0f`（小端的 `MagicNumber`），后面跟着一串含义不明的整数，再往后才是一大片看着像向量浮点数的字节。你要回答四个问题：这个文件是自己写的吗？里面串了几种事件？真正的用户数据从哪个字节开始？如果它在上传到对象存储的路上被截掉了一截，读端到底会在哪一步发现？

这四个问题的答案都压在一个只有四个字段的结构体里——`event_header.go` 的 `baseEventHeader`。它把「时间戳、这是哪类事件、这段事件有多长、下一段从哪开始」四项元信息按固定宽度排在负载前面，读端每次都先读这 17 个字节，再决定怎么解释后面的字节。文件最外层还有一个魔数，描述事件自带一张按类型码索引固定长度的校验表。这套布局的意义在于：**读端不需要任何外部索引，仅凭文件自己的头就能判断格式对不对、该用哪个解码器、该跳过多少字节**。它是上一页讲的「按字段拆文件」能成立的地基——每个字段文件之所以能独立打开，正是因为它自带这一层自描述的头。

这一页就把这层格式拆开：四个头字段各自负责什么、八种事件类型码怎么编码、描述事件与数据事件的负载布局差在哪、读端在头校验和负载解析两处分叉时分别怎么处理，以及 Go 写 C++ 读这条跨语言链路靠什么约定对齐。

## 一句话职责

`baseEventHeader` 是每个 binlog 事件开头的 17 字节定长头，四个字段依次是 `Timestamp`（8 字节）、`TypeCode`（`EventTypeCode`，1 字节）、`EventLength`（4 字节）、`NextPosition`（4 字节）；写端用 `binary.Write` 按 `common.Endian`（小端）逐字段写出，`EventLength` 与 `NextPosition` 初值为 `-1`、到 `Finish` 才固化；读端 `readEventHeader` 按同序读回，`EventReader` 再按 `TypeCode` 把固定部分分派给 `readInsertEventDataFixPart` 等函数，用 `EventLength` 反推 payload 长度。

## 机制是什么

### 四字段头是负载的「信封」

一个 binlog 文件不是一大段同质字节，而是一串首尾相接的事件。每个事件分三段：头、事件固定部分、payload。`baseEventHeader` 就是第一段的信封。四个字段各管一件事：`Timestamp` 是 `ComposeTS` 合成的逻辑时间戳，标记事件的时间下界；`TypeCode` 决定第二段固定部分该按哪个结构解、payload 该交给哪个解码器；`EventLength` 是本事件（头 + 固定部分 + payload）的总字节数；`NextPosition` 是下一个事件相对文件开头的起点。

`GetMemoryUsageInBytes` 的实现只有一句 `int32(binary.Size(header))`——它直接拿 Go 结构体在二进制编码下的大小当头长度，不去手工累加常量。这一点很关键：`encoding/binary` 对结构体是逐字段写、不插对齐 padding 的，所以 8+1+4+4 恒等于 17。头宽度因此不是拍脑袋定的，而是由字段类型推定，写端读端共用同一份定义，不会各自算出不同结果。

### `TypeCode` 是 1 字节的闭集枚举

`EventTypeCode` 定义为 `int8`，用 `iota` 从 0 排到 `EventTypeEnd`：`DescriptorEventType`、`InsertEventType`、`DeleteEventType`、`CreateCollectionEventType`、`DropCollectionEventType`、`CreatePartitionEventType`、`DropPartitionEventType`、`IndexFileEventType`，最后 `EventTypeEnd` 是哨兵，本身不是合法事件。它是闭集——`String()` 方法用一张 map 把码转成名字，任何不在表里的码统一返回 `InvalidEventType`。这个"闭集"性质是读端能做穷举分派的前提：`EventReader.readData` 的 switch 覆盖全部八种合法码，`default` 分支直接报 "unknown header type code"，不会把未知类型当某种已知类型硬解。

C++ 侧在 `internal/core/src/storage/Types.h` 里有同构的 `enum class EventType : int8_t`，宽度与数值顺序必须和 Go 完全一致。这是一个隐式跨语言契约：Go 写、C++ 读，中间没有协商过程，任何一侧调整枚举顺序都会让另一侧把删除事件解成建集合事件。

### `-1` 哨兵把「还没写完」变成可检测状态

`newEventHeader(eventTypeCode)` 只把 `Timestamp` 和 `TypeCode` 填好，把 `EventLength` 和 `NextPosition` 显式置成 `-1`。这两个负值不是合法字节数，意思是"这个事件还没封口"。`baseEventWriter.Finish` 才把它们改成真值：`EventLength = GetMemoryUsageInBytes()`，`NextPosition = eventLength + offset`。`Finish` 幂等，`isFinish` 为真后重复调用不再改头。所以头字段本身就是一个小状态机：看到 `-1` 就知道这份 buffer 还没到可写出的时刻。

描述事件走的是另一条路：`descriptorEvent.Write` 在写之前先 `FinishExtra`，再算 `EventLength = 头大小 + data 大小`，`NextPosition = binary.Size(MagicNumber) + EventLength`。也就是说描述事件的 `NextPosition` 直接指向第一个数据事件的起点，把魔数那一跳也算进去了。

### 固定部分与 payload 的分工

第二段的"事件固定部分"目前所有数据事件都只是两个时间戳：`insertEventData`、`deleteEventData` 以及四类 DDL 事件的数据结构体都只有 `StartTimestamp` 和 `EndTimestamp` 两个字段。`WriteEventData` 会先检查两者非零，否则报 "hasn't set start time stamp" / "hasn't set end time stamp"。代码注释说得很直白：各类型目前都一样，但将来可能分化，所以每类各留一个结构体。真正拉开差别的是第三段 payload：插入事件装整列字段值，删除事件只装主键与时间戳的 JSON 字符串。`getEventFixPartSize(code)` 这张按类型码返固定长度的 switch，就是读端从这里分派的依据。

### 描述事件自带一张长度校验表

`newDescriptorEventData` 做了一件容易被忽略的事：它循环 `for i := DescriptorEventType; i < EventTypeEnd; i++`，把每个 `getEventFixPartSize(i)` 的结果依次 append 进 `PostHeaderLengths`（`[]uint8`）。这张表按类型码索引，记录了每种事件的固定部分长度，写进描述事件的 data 区。读端拿到它就能知道"类型码为 k 的事件，固定部分应当是多少字节"，不必为每种事件硬编码长度。`FinishExtra` 还会校验 extras 里 `original_size` 必须是能转成整数的字符串、`nullable` 必须是 bool、`edek` 必须是字符串、`encryption_zone` 必须是 int64，然后整体 JSON 序列化进 `ExtraBytes`——这是一层写在头里的格式自检。

### 它不解决什么

这个头不提供校验和或 CRC——字节被改成另一个合法值不会被发现，只有结构被破坏（长度越界、类型码未知、魔数不符）才会报错。它不保证事件之间的语义顺序，`Timestamp` 只是标记，不参与排序。它不压缩任何东西，`EventLength` 是明文的字节数。它也不做版本协商：`version` 作为 extra 的一个键存在，但读端没有按版本分派解码器。

<figure class="wiki-viz" data-viz="milvus-event-header-layout" data-kind="struct-layout" data-title="EventHeader 的 17 字节定长布局：时间戳、类型码、长度与下一位置"></figure>

## 数据结构长什么样

### 头字段逐字节排布

`baseEventHeader` 的四个字段按声明顺序被 `binary.Write` 写出，`common.Endian` 是 `binary.LittleEndian`。没有 padding，宽度由类型决定：

| 偏移 | 字段 | Go 类型 | 字节 | 初值 | 谁改它 |
|---|---|---|---|---|---|
| 0 | `Timestamp` | `typeutil.Timestamp`（`uint64`） | 8 | `ComposeTS(now,0)` | 构造时定 |
| 8 | `TypeCode` | `EventTypeCode`（`int8`） | 1 | 构造参数 | 不变 |
| 9 | `EventLength` | `int32` | 4 | `-1` | `Finish` |
| 13 | `NextPosition` | `int32` | 4 | `-1` | `Finish` |

合计 17 字节。`descriptorEventHeader` 是 `baseEventHeader` 的类型别名，不是新结构；`eventHeader` 则只是把 `baseEventHeader` 嵌进去的一层包装。读端有两个入口：`readEventHeader` 读普通事件头，`readDescriptorEventHeader` 读描述事件头，两者都是一句 `binary.Read(buffer, common.Endian, header)`，区别只在返回类型。

### 八种类型码与各自负载

`EventTypeCode` 的八个合法值各有专属的事件 writer 与 data 结构体：

| 码 | 类型 | 固定部分 | payload 形态 | 写端构造器 |
|---|---|---|---|---|
| 0 | `DescriptorEventType` | 52 字节（七字段） | extras JSON + 长度表 | `newDescriptorEvent` |
| 1 | `InsertEventType` | 16 字节（起止时间） | 字段列编码字节 | `newInsertEventWriter` |
| 2 | `DeleteEventType` | 16 字节 | `pk,ts` JSON 字符串 | `newDeleteEventWriter` |
| 3 | `CreateCollectionEventType` | 16 字节 | 字符串或 Int64 | `newCreateCollectionEventWriter` |
| 4 | `DropCollectionEventType` | 16 字节 | 字符串或 Int64 | `newDropCollectionEventWriter` |
| 5 | `CreatePartitionEventType` | 16 字节 | 字符串或 Int64 | `newCreatePartitionEventWriter` |
| 6 | `DropPartitionEventType` | 16 字节 | 字符串或 Int64 | `newDropPartitionEventWriter` |
| 7 | `IndexFileEventType` | 16 字节 | 索引二进制块 | `newIndexFileEventWriter` |
| 8 | `EventTypeEnd` | — | 哨兵，不是事件 | — |

注意四类 DDL 事件的 writer 在构造时会拒绝非 `String`/`Int64` 的数据类型，报 "incorrect data type"——这是类型码与 payload 类型之间的一条约束，不是头本身能保证的。

### 描述事件 data 区的固定部分

`DescriptorEventDataFixPart` 有七个字段：`CollectionID`、`PartitionID`、`SegmentID`、`FieldID` 四个 int64，两个 `Timestamp`，一个 `schemapb.DataType`。它后面还跟 `PostHeaderLengths`（长度表）、`ExtraLength`（int32）与 `ExtraBytes`（JSON）。`newDescriptorEventData` 把四个 ID 与 `PayloadDataType` 都初始化为 `-1`，作为"尚未填充"的哨兵。这段结构让一个字段文件能自报身份——`DeserializeInto` 就是靠 `binlogReader.CollectionID`、`.PartitionID`、`.SegmentID`、`.FieldID`、`.PayloadDataType` 决定把解出的列放进哪个槽。

### 删除事件为什么短得多

删除事件的 payload 由 `DeleteCodec.Serialize` 生成：它把每条删除写成 `NewDeleteLog(pk, ts)`，再 `json.Marshal` 成一个字符串，用 `AddOneStringToPayload` 追加。一行删除只有主键和时间戳，几十字节。插入事件的 payload 则是整列字段值——一个 768 维 FloatVector 列每行就是 3KB。两者固定部分都是 16 字节，差距全在第三段。所以"删除事件比插入事件短"不是头结构的差别，而是 payload 内容密度的差别。还要注意 `DeleteCodec.Serialize` 会先校验 `len(data.Pks)` 与 `len(data.Tss)` 相等，不等就报长度不一致；它把批次里所有时间戳的最小值与最大值扫出来当起止时间，写进 16 字节固定部分。这段逻辑说明固定部分虽然结构简单，却承担了整批事件的时间边界声明。

### C++ 侧的同构头

`Event.h` 的 `struct EventHeader` 有四个字段：`timestamp_`、`event_type_`、`event_length_`、`next_position_`，顺序与 Go 一致。它的构造函数 `EventHeader(BinlogReaderPtr reader)` 按 `timestamp_ → event_type_ → event_length_ → next_position_` 逐字段 `reader->Read`，每次 `assert(ast.ok())`；`Serialize()` 按同序用 `FastMemcpy` 拼回字节。`GetEventHeaderSize` 用 `sizeof` 逐字段相加，`GetEventFixPartSize` 的 switch 在 `default` 分支抛 `DataFormatBroken`。两套实现逐字段对齐，这是跨语言读取能成立的全部依据。

<figure class="wiki-viz" data-viz="milvus-event-type-matrix" data-kind="matrix-grid" data-title="八种事件类型码的编码格：固定部分长度、负载形态与读端分派"></figure>

## 怎么实现的

### 写端第一步：造头并置哨兵

`newEventHeader(eventTypeCode)` 把 `Timestamp` 设为 `tsoutil.ComposeTS(time.Now().UnixNano()/int64(time.Millisecond), 0)`，把 `TypeCode` 设为传入的码，`EventLength` 与 `NextPosition` 都置 `-1`。注意 `Timestamp` 用的是毫秒级物理时间加逻辑计数合成，不是墙钟毫秒本身。描述事件则走 `newDescriptorEventHeader`，它把 `TypeCode` 固定为 `DescriptorEventType`，同样用 `ComposeTS` 生成时间。两个入口分别服务描述事件与数据事件，但产出的是同一个 `baseEventHeader` 结构。

### 写端第二步：填固定部分

每个事件 writer 内嵌一个 data 结构体，`SetEventTimestamp(start, end)` 把批次起止时间写进去。`insertEventData.WriteEventData` 在落盘前检查 `StartTimestamp` 和 `EndTimestamp` 非零，任一为零就报 "hasn't set start time stamp" 或 "hasn't set end time stamp"。这一检查把"忘了设时间"挡在写盘之前——因为读端会把这个字段当有效值用。

### 写端第三步：Finish 固化长度

`baseEventWriter.Finish` 在 `isFinish` 为假时做四件事：置 `isFinish = true`；调 `FinishPayloadWriter` 封口 payload；调 `GetMemoryUsageInBytes()` 得到"固定部分 + 头 + payload"总长并写入 `EventLength`；用 `eventLength + offset` 写入 `NextPosition`。`offset` 由外层 `baseBinlogWriter.Finish` 通过 `SetOffset(offset)` 传入，是同文件内前一个事件的终点。这一步把 `-1` 哨兵全部换成真实数字，头从"草稿"变成"定稿"。

### 写端第四步：三段式写出

`baseEventWriter.Write(buffer)` 按固定顺序写三段：先 `eventHeader.Write(buffer)`，再 `writeEventData(buffer)` 写事件固定部分，最后用 `binary.Write(buffer, common.Endian, data)` 把 payload 字节写进去。这个顺序与读端严格对应——读端先读 17 字节头，再按类型码读固定部分，最后按 `EventLength` 反推 payload 长度。任何一端改动顺序，另一端就会把 payload 错当成固定部分。

### 描述事件的额外步骤

`descriptorEvent.Write` 先 `FinishExtra()`：校验 extras 各键的类型，把 map 序列化成 JSON 写进 `ExtraBytes`，设 `ExtraLength`。然后算 `EventLength`，算 `NextPosition = binary.Size(MagicNumber) + EventLength`。最后调 `descriptorEventHeader.Write` 和 `descriptorEventData.Write`。`descriptorEventData.Write` 依次写 `DescriptorEventDataFixPart`、`PostHeaderLengths`、`ExtraLength`、`ExtraBytes`——四段，顺序固定。

### 读端第一步：验魔数

`NewBinlogReader(data, opts...)` 先把字节包进 `bytes.Buffer`，调 `readMagicNumber`。后者 `binary.Read` 一个 int32，若不等于 `MagicNumber`（`0xfffabc`）就报 "parse magic number failed, expected: %d, actual: %d"。`NewBinlogReader` 把非 MilvusError 的底层读取失败统一包成 `WrapErrDataIntegrityMsg("parse binlog magic number failed")`，明确归类为"文件内容坏了"而不是"传输故障可重试"。这一层挡住的不是本库写的文件，以及头部被覆盖的损坏文件。

### 读端第二步：解描述事件

`ReadDescriptorEvent(buffer)` 依次调 `readDescriptorEventHeader` 和 `readDescriptorEventData`。后者读固定部分、长度表、`ExtraLength`，按长度分配 `ExtraBytes` 再读满，最后 `json.Unmarshal` 回 `Extras`；JSON 反序列化失败被包成 `ErrDataIntegrity`。描述事件解出来后，`NewBinlogReader` 把它整个嵌进 reader，字段身份从此确定，`WithReaderDecryptionContext` 这类选项才有地方取 `edek` 与 `encryption_zone`。

### 读端第三步：逐事件推进

`NextEventReader()` 先看 `isClose` 和 `buffer.Len()`（为 0 就返回 nil 表示读完）；若上一个 reader 还开着先 `Close()`；从描述事件取 `GetNullable()`；再调 `newEventReader(datatype, buffer, nullable)`。后者依次 `readHeader()`、`readData()`，然后算 `next := int(reader.EventLength - reader.GetMemoryUsageInBytes() - reader.GetEventDataFixPartSize())`，用 `buffer.Next(next)` 切出这一事件的 payload 窗口，交给 `NewPayloadReader`。

### 读端第四步：按类型码分派

`EventReader.readData()` 是一个覆盖八种合法码的 switch：`InsertEventType` 走 `readInsertEventDataFixPart`，`DeleteEventType` 走 `readDeleteEventDataFixPart`，四类 DDL 与 `IndexFileEventType` 各有对应函数。`default` 分支报 "unknown header type code: %d"。这就是闭集枚举的价值——未知码不会被猜着解，而是显式失败。payload 解码失败（非 MilvusError）在 `NextEventReader` 里被包成 `WrapErrDataIntegrityMsg("parse binlog event failed")`。

### 读端第五步：调用方如何处置错误

`InsertCodec.DeserializeInto` 的循环里，`NextEventReader()` 或 `GetDataFromPayload()` 一旦返回错误，就 `eventReader.Close()`、`binlogReader.Close()`，然后把这个错误上抛，不会"跳过坏事件继续读下一条"。所以准确的说法是：**头错让整个文件在打开阶段被拒绝；事件体错在单个事件边界被识别，但调用方选择中止整批读取**。之前已经解出的列数据虽然还在 `insertData` 里，但因为函数返回了错误，上层不会把这份半成品当作成功结果使用。这正是"坏尾不污染已读数据"的真实含义——靠的是错误上抛与整批作废，不是静默跳过。

<figure class="wiki-viz" data-viz="milvus-event-read-fork" data-kind="flow-chart" data-title="读事件时的两层分叉：头错拒整文件、体错在事件边界上抛"></figure>

## 一次操作里数据怎么变

看一个具体文件：一个 Int64 主键列的 binlog，里面串了两条 insert 事件。文件开头是 4 字节魔数，随后是描述事件，再后面是两条数据事件。

| 步骤 | 动作 | 头关键字段变化 | buffer 游标位置 |
|---|---|---|---|
| 0 | 写魔数 | — | 0 → 4 |
| 1 | 描述事件 Finish | `EventLength` 由 -1 变真实值，`NextPosition` = 4 + 描述长度 | — |
| 2 | 描述事件 Write | 头 17B + 固定部分 52B + extras JSON | 4 → 描述终点 |
| 3 | 事件一 Finish | `EventLength` = 17+16+payload₁，`NextPosition` = 描述终点 + 事件一长度 | — |
| 4 | 事件一 Write | `TypeCode` = 1，两个起止时间戳 + 主键字节 | 描述终点 → 事件二起点 |
| 5 | 事件二 Finish/Write | `NextPosition` = 事件二终点（文件末尾） | 事件二起点 → EOF |
| 6 | 读端验魔数 | 不符则整文件拒绝 | 0 → 4 |
| 7 | 读端解描述事件 | 得到 FieldID、PayloadDataType、nullable | 4 → 描述终点 |
| 8 | 读事件一 | `buffer.Next(next)` 切出 payload₁ | 描述终点 → 事件二起点 |
| 9 | 读事件二 | 同上，切出 payload₂ | 事件二起点 → EOF |

两个观察点。第一，`NextPosition` 串成的是一条单向链：描述事件的 `NextPosition` 指向事件一，事件一的指向事件二，事件二的指向文件末尾。读端并不需要主动跳——`buffer.Next(next)` 消费掉 payload 后，游标自然落在下一个事件的头上，`NextEventReader` 下次调用直接从那里读。第二，事件边界与行边界常常不对齐：一条事件可能装 600 行，另一条装 400 行，读端按 `EventLength` 切事件，按 payload 内部的列读拿到行数，两者靠 `AddInsertData` 的 row 偏移续接。头只负责事件级边界，行级边界是 payload 的事。对读端来说，这意味着它必须先信任头里的 `EventLength`，才能正确切出 payload；一旦长度字段损坏，后面的 payload 窗口就会错位，哪怕字节本身完好也会被解成乱码——这正是头校验必须先于负载解析的原因。

再看截断场景。如果文件在事件二的 payload 中间被截断，`readHeader` 仍能读到事件二的头（头在文件前半部），`readData` 也能读到固定部分，但 `buffer.Next(next)` 会发现剩余字节不足 payload 长度，`NewPayloadReader` 或后续列读失败，错误被包成 `ErrDataIntegrity` 上抛。坏尾不会悄悄变成半个事件混进结果——它要么在读端被显式拒绝，要么在写端因 `Finish` 从未调用而永远没有可交付的 buffer。

## 关键取舍

### 定长头 vs 自描述变长头

四个字段定长 17 字节，换来 O(1) 的头部解析：读端永远先读固定宽度，不需要先扫描分隔符。代价是任何新增字段都要改头结构并同步 Go/C++ 两侧，属于格式变更。Milvus 选择把扩展信息放进描述事件的 extras JSON（带 `version`、`original_size`、`nullable`、`edek` 等键），而不是塞进头里——头保持稳定，扩展走 JSON。

### 魔数单一校验 vs 校验和

只用一个 4 字节魔数判断"是不是本格式"，成本极低，足以挡住张冠李戴的文件。代价是检测不到内容级篡改或位翻转。选择不做 CRC，是因为对象存储层已有自己的完整性机制，binlog 这层只需保证"格式识别"而非"比特校验"。

### 闭集枚举 vs 开放扩展

`int8` 枚举 + `default` 报错，让未知类型码显式失败，避免把新类型当旧类型硬解。代价是新增事件类型必须同时改 Go 枚举、C++ 枚举、两个 switch 和长度表。这是一个有意的"紧"约束：格式演进宁可改代码，也不能静默错解。

### 头里存 NextPosition vs 读端自己累加

把下一事件起点写进头，换来读端可以从任意事件恢复遍历（只要拿到该事件的头）。代价是写端必须两遍走——先 `Finish` 算长度再 `Write`，`offset` 要串行推进。对于"文件被部分读取"的场景，显式指针比隐式累加更稳。

## 边界与常见误解

**误解一：以为 `EventLength` 只是 payload 长度。** 它是头 + 固定部分 + payload 的总长；读端要减去头大小和固定部分才是 payload 长度。

**误解二：以为 `NextPosition` 是全局文件偏移。** 它是相对文件开头的事件链指针，由同文件内前一个事件的 `offset + EventLength` 得到，不跨字段文件。

**误解三：以为 `-1` 是合法的长度值。** 它是 `newEventHeader` 设的未封口哨兵，`Finish` 之后才会被真值替换；看到 `-1` 说明事件还没写完。

**误解四：以为所有事件的固定部分各不相同。** 目前除描述事件外，七种事件的固定部分都是两个时间戳（16 字节）；差异在 payload，不在固定部分。代码为每类保留独立结构体，是为了将来可分化。

**误解五：以为头带 CRC。** 没有。魔数只验格式身份，`FinishExtra` 只验 extras 的类型与可解析性，都不校验负载字节是否被篡改。

**误解六：以为事件体坏掉读端会静默跳过继续。** 不会。`DeserializeInto` 遇到错误会关闭 reader 并上抛，整批作废。

**误解七：以为 C++ 侧按 `sizeof(EventHeader)` 整块读。** 不是。它按 `timestamp_`、`event_type_`、`event_length_`、`next_position_` 逐字段读，刻意避开结构体 padding 与 Go 无 padding 布局的差异。

**误解八：以为 `EventTypeEnd` 是某种兜底事件。** 它只是枚举哨兵，`String()` 表里没有它，读端 switch 的 `default` 会拒绝它。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/storage/event_header.go` | `baseEventHeader` | 四字段头、`-1` 哨兵、`binary.Write` 小端写出 |
| `internal/storage/event_writer.go` | `EventTypeCode` | 1 字节闭集枚举与 `String()` 映射 |
| `internal/storage/event_data.go` | `getEventFixPartSize` | 按类型码返固定部分长度，构造描述事件长度表 |
| `internal/storage/event_data.go` | `FinishExtra` | extras 类型校验与 JSON 序列化 |
| `internal/storage/binlog_reader.go` | `readMagicNumber` | 魔数校验，失败归类为数据完整性错误 |
| `internal/storage/event_reader.go` | `readData` | 按类型码分派固定部分解析，未知码报错 |
| `internal/core/src/storage/Event.h` | `EventHeader` | C++ 侧同构头与逐字段序列化 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：`event_header.go`、`event_writer.go`、`event_reader.go` 的出处。
- [Milvus 存储格式设计](https://milvus.io/docs/storage.md)：binlog 文件、事件链与对象存储的关系。
- [Go encoding/binary 文档](https://pkg.go.dev/encoding/binary)：`binary.Write` 对结构体逐字段编码、不插 padding 的行为依据。

## 与主核 / AI 的关系

主核的 WAL 是"长度 + 校验和 + 记录体"的整块帧，一帧保护一条提交；Milvus 把保护粒度下沉到每个事件，用 17 字节头加魔数加类型长度表，让一个字段文件里的多条事件各带各的元数据。对照这一页，五条工程启示：

1. **让文件自己说清楚格式。** 四字段头加描述事件，使读端零外部索引即可解析。给 agent 设计持久化格式时，把身份、类型、长度写进文件头，而不是靠文件名约定。

2. **用哨兵值表达"未完成"。** `-1` 让未封口的头一眼可辨，比额外布尔标志更省。让 agent 写序列化器时，把状态做进字段值本身。

3. **闭集枚举配 default 报错。** 未知类型码显式失败，胜过猜着解。给 agent 生成分派逻辑时，要求穷举加兜底，不要静默忽略陌生输入。

4. **错误分类要区分"可重试"与"内容坏"。** `WrapErrDataIntegrityMsg` 让读端不再无限重试一个天生损坏的文件。让 agent 写 IO 代码时，把错误类别写进接口。

5. **跨语言格式要有镜像契约测试。** Go 与 C++ 逐字段对齐的头结构，应当有自动化测试守住顺序与宽度，而不是靠文档约定。
