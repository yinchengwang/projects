---
project: milvus
feature: binlog-reader-replay
title: BinlogReader：按事件顺序重放字段数据
page_type: feature
schema_version: 2
refs:
  - path: internal/storage/binlog_reader.go
    symbols: [BinlogReader, NextEventReader, NewBinlogReader, readMagicNumber, ReadDescriptorEvent]
  - path: internal/storage/event_reader.go
    symbols: [EventReader, readHeader, readData, newEventReader, PayloadReaderInterface]
  - path: internal/storage/data_codec.go
    symbols: [DeserializeInto, AddInsertData, InsertCodec, Blob, Deserialize, GetDataFromPayload]
  - path: internal/storage/insert_data.go
    symbols: [InsertData, FieldData, BlobInfo, NewInsertDataBuilder]
  - path: internal/storage/event_header.go
    symbols: [baseEventHeader, EventLength, NextPosition, readEventHeader]
  - path: internal/storage/field_data.go
    symbols: [FieldData, Int64FieldData, StringFieldData, RowNum]
---

# BinlogReader：按事件顺序重放字段数据

## 先讲个场景

你在查询节点加载一个封存段。段清单告诉你要打开四个字段文件：主键、标题、价格、向量。你本以为读文件就是把整块字节反序列化成一张表，但实际发生的是一件更细碎的事：每个文件先被验魔数、解描述头，然后被一条一条事件地读；每条事件先读 17 字节头，再按类型码读固定部分，再用头里的长度切出 payload，最后才把 payload 解成这个字段的一段列值。四份文件各自这么走一遍，每份解出自己的一列，再按行号下标拼回整行。

更微妙的是，一批 1000 行在写入时可能被切成两个 block，于是同一字段文件里就有两条 insert 事件——第一条装 600 行，第二条装 400 行。事件边界与行边界不对齐，读端必须记住"这个字段已经拼到哪一行了"，才能把第二条事件接到第一条后面。如果某条事件的头坏了解不出长度，读端不会跳过它继续，而是关掉 reader 把错误上抛，整批作废。

这一页讲的就是这个"打开—逐事件推进—分段拼接"的完整链路：读端的状态都放在哪、`NextEventReader` 怎么推进游标、事件边界如何靠偏移续接成连续列，以及为什么按需加载可以只开热点列。

## 一句话职责

`BinlogReader` 持有一个字段 binlog 的字节 buffer 与解出的描述事件；每次 `NextEventReader()` 先关掉上一个 `EventReader`，再 `newEventReader` 读一条事件的头、固定部分与 payload 并返回一个可迭代的 reader；上层 `InsertCodec.DeserializeInto` 循环调用它，把每条事件解出的列片段用 `AddInsertData` 按 `FieldID` 追加进 `InsertData.Data`，直到 `buffer.Len()` 归零，时间顺序即行顺序。

## 机制是什么

### 读端是一台逐事件推进的游标机

`BinlogReader` 的字段不多：`magicNumber`、`descriptorEvent`（内嵌）、`buffer *bytes.Buffer`、`eventReader *EventReader`、`isClose bool`。`buffer` 是唯一不断被消费的资源——每读一条事件，`buffer.Next(next)` 就把这段 payload 切走，游标向前移动。`eventReader` 指向"当前正在读的那条事件"，下一条来之前必须先 `Close()`。这个结构决定了读是流式的：不会把整个文件一次性反序列化，而是一段一段往前推。

### 描述事件是读端的"身份证"

`NewBinlogReader` 在验完魔数后立刻 `ReadDescriptorEvent`，把字段身份解出来并内嵌进 reader。后面所有事件都共享这份描述：`PayloadDataType` 决定 payload 用哪个解码器，`FieldID` 决定解出的列放进 `InsertData.Data` 的哪个槽，`GetNullable()` 决定列里有没有 validity 位图，`GetEzID()`/`GetEdek()` 供解密选项使用。换句话说，读端只读一次描述事件，却在整个回放过程中反复用它。

### 三层游标：文件、事件、列

一次回放涉及三层位置。最外层是 `BinlogReader.buffer`，指向"下一条事件头在哪"。中间层是 `EventReader`，它把当前事件的 payload 切成一个独立 buffer 交给 `PayloadReaderInterface`。最内层是 payload reader 内部的列游标，每次 `GetXXXFromPayload` 推进一段。三层的生命周期都不一样：`BinlogReader` 覆盖整个文件，`EventReader` 只活一条事件，`PayloadReader` 随事件创建和关闭。理解这三层，才能理解"列读是分段拼接而非整文件载入"。

### 时间顺序即行顺序

`InsertCodec.Serialize` 的注释明说它会按时间戳排序插入数据。写入时每个 block 的字段值按行顺序进 payload；读取时 `AddInsertData` 把每条事件解出的列片段 `append` 到 `FieldData` 已有数组后面。没有显式的行号索引写进 binlog——行与行的对应关系靠"同一批、同一写入顺序、读出时按同序追加"这个隐式契约。这也是为什么标题里说"时间顺序即行顺序"：顺序本身就是行身份。

### 它不解决什么

不跨字段拼整行——`BinlogReader` 只读一个字段文件，拼行是 `RecordMaterializer` 的事。不做随机行访问——只能从头到尾顺序重放，要第 500 行就得把前 500 行也读出来。不缓存——`Close()` 之后 reader 不能再读，`isClose` 一旦为真，`NextEventReader` 直接报 "bin log reader is closed"。不重试坏数据——错误被归类为数据完整性错误后上抛，让调用方决定整批怎么处理。

### 上下游是谁

上游是对象存储上的 binlog 字节与描述事件；`Blob` 把字节、键、行数、内存大小打包交给 codec。下游是 `InsertData.Data`（`map[FieldID]FieldData`），它把每列收集起来供上层做段加载或删除应用。邻居有 `DeleteCodec`（读删除日志）、`IndexDataCodec`（读索引事件）、以及处理 V3 packed 格式的 `RecordReader`——它们共用同一套事件头，但 payload 解码路径不同。

<figure class="wiki-viz" data-viz="milvus-binlog-reader-steps" data-kind="step-machine" data-title="BinlogReader 逐事件推进游标的六个步骤"></figure>

## 数据结构长什么样

### BinlogReader 的五个字段

| 字段 | 类型 | 作用 | 生命周期 |
|---|---|---|---|
| `magicNumber` | `int32` | 验过的魔数，留作身份记录 | 构造时定 |
| `descriptorEvent` | 内嵌结构 | 字段身份、类型、nullable、extras | 构造时解一次 |
| `buffer` | `*bytes.Buffer` | 剩余未读字节，游标在此推进 | 整个回放期 |
| `eventReader` | `*EventReader` | 当前事件的可读视图 | 一条事件 |
| `isClose` | `bool` | 关闭标记 | 构造 false，Close 后 true |

`NextEventReader` 开头三个判断构成推进前置条件：`isClose` 为真报错；`buffer.Len() <= 0` 返回 `(nil, nil)` 表示读完；`eventReader != nil` 先关掉上一个。这三行代码把"流式读"的边界条件一次说清。

### EventReader 的四段状态

`EventReader` 内嵌 `eventHeader`（四字段头）、`eventData`（当前事件的固定部分）、`PayloadReaderInterface`（payload 解码器）、`buffer`（当前 payload 窗口）与 `isClosed`。`readHeader()` 用 `readEventHeader` 填头；`readData()` 按 `TypeCode` 把固定部分分派给 `readInsertEventDataFixPart` 等函数；`newEventReader` 再用 `EventLength` 反推 payload 长度并构造 payload reader。四个部分按"头—固定部分—payload"的顺序依次就绪，缺一不可。

### InsertData 是按字段索引的列集合

`InsertData` 只有两个字段：`Data map[FieldID]FieldData` 与 `Infos []BlobInfo`。注释给出了系统字段约定：0 是 row id，1 是 timestamp，100 起是用户字段。`AddInsertData` 按 `DataType` 把解出的 `[]int64`、`[]string`、`[]float32` 等断言成具体类型，若 `insertData.Data[fieldID]` 还不存在就建一个 `Int64FieldData`/`StringFieldData` 等容器（预分配 `rowNum` 容量），然后 `append` 进去。若干条事件走完，同一个 `fieldID` 的容器里就是一条完整的列。

### payload reader 的类型分派

`PayloadReaderInterface` 暴露一组 `GetXXXFromPayload`：布尔、字节、各宽度整数、浮点、字符串、数组、JSON、几何、各类向量。`GetDataFromPayload()` 是统一入口，返回 `(any, []bool, int, error)`——分别是值、validity 位图、维度、错误。`EventReader` 在 `readData` 之后并不知道 payload 是什么类型，类型信息来自描述事件的 `PayloadDataType`，由 `NewPayloadReader(datatype, payloadBuffer, nullable)` 在构造时选定具体 reader。

### 一条列如何分段填满

假设字段 A 有两条事件：事件一 payload 解出 `[]int64{10,20,30}`，事件二解出 `[]int64{40,50}`。`AddInsertData` 第一次建 `Int64FieldData{Data: make([]int64,0,rowNum)}`，append 三个值；第二次拿到同一个容器，再 append 两个值。最终 `Data = [10,20,30,40,50]`，`ValidData` 同样 append 两次。没有"覆盖"或"定位写入"，只有顺序追加——这正是"时间顺序即行顺序"的代码级含义。几种常见类型的容器形态也一致：`BoolFieldData.Data` 是 `[]bool`、`StringFieldData.Data` 是 `[]string`、`FloatVectorFieldData.Data` 是把每行向量首尾相接的 `[]float32`，配合 `Dim` 字段切成每行。validity 位图 `ValidData []bool` 与值数组一一对应，nullable 字段靠它区分"值为 0"与"值为空"。

### 空列与预分配

`AddInsertData` 每次先看 `insertData.Data[fieldID]` 是否已经存在。不存在才建容器并用 `rowNum` 作容量提示；存在就直接类型断言成对应指针。这个模式让多条事件共享一个容器，同时把"第一条事件决定容器类型"隐式固定下来——如果同一字段在不同事件里解出的类型不一致，`data.([]int64)` 这类断言会直接 panic，而不是悄悄转换。这侧面说明了写入端类型稳定的重要性。

<figure class="wiki-viz" data-viz="milvus-binlog-read-trace" data-kind="trace-path" data-title="同一批行跨两条事件的读取轨迹与偏移续接"></figure>

## 怎么实现的

### 第一步：打开字节并验魔数

`NewBinlogReader(data, opts...)` 把字节包进 `bytes.Buffer`，调 `readMagicNumber`。后者读一个 int32 与 `MagicNumber` 比较，不符报 "parse magic number failed"。非 MilvusError 的底层读取失败被包成 `WrapErrDataIntegrityMsg("parse binlog magic number failed")`，明确告诉上层这是内容损坏。

### 第二步：解描述事件并内嵌

`ReadDescriptorEvent(buffer)` 读描述头与 data（固定部分、长度表、`ExtraLength`、`ExtraBytes`、JSON extras）。解出的 `descriptorEvent` 整个嵌进 `BinlogReader`。这一步之后 reader 已经知道自己读的是哪个 collection/partition/segment/field、什么类型、是否 nullable。随后 `for _, opt := range opts` 应用选项，例如 `WithReaderDecryptionContext` 会从 extras 取 `edek` 建解密器把整个 buffer 换成明文。

### 第三步：循环询问下一条事件

`DeserializeInto` 对每个字段 blob 建 reader，然后 `for { eventReader, err := binlogReader.NextEventReader(); ... }`。`NextEventReader` 的三道前置判断决定这次返回什么：读到末尾返回 nil 跳出循环；上一个 reader 开着就先关；否则构造新的事件 reader。

### 第四步：构造事件 reader

`newEventReader(datatype, buffer, nullable)` 三步就绪：`readHeader()` 读 17 字节头填 `eventHeader`；`readData()` 按 `TypeCode` 读固定部分；算 `next = int(EventLength - GetMemoryUsageInBytes() - GetEventDataFixPartSize())`，`buffer.Next(next)` 切出 payload 窗口。任何一步失败都返回错误，`NextEventReader` 把非 MilvusError 包成 `ErrDataIntegrity`。

### 第五步：按类型码分派固定部分

`readData()` 的 switch 覆盖八种合法码，每种调对应的 `readXXXEventDataFixPart`。这个分派与写端 `getEventFixPartSize` 的长度表一一对应——读端不需要查表也能按类型读对结构，因为每个 `readXXX` 函数自己知道自己读几个字段。未知码走 `default` 报 "unknown header type code"。

### 第六步：解 payload 成列片段

调用方拿到 `EventReader` 后调 `GetDataFromPayload()`，它转发给具体的 payload reader，返回解出的值与 validity 位图。插入事件解出的是一整列的片段；删除事件解出的是主键—时间戳字符串列表。dim 字段只在向量类型时有效，传给 `AddInsertData` 用于向量列的正确切分。

### 第七步：追加到 InsertData

`AddInsertData(dataType, data, insertData, fieldID, rowNum, eventReader, dim, validData)` 按类型断言并 append。第一次遇到某 `fieldID` 时建容器并预分配 `rowNum` 容量；后续事件复用同一容器。`totalLength += length` 累加本字段读到的行数；如果调用时 `rowNum <= 0`，第一轮读完后把 `totalLength` 回填成 `rowNum`。

### 第八步：维护时间字段的特殊信息

`DeserializeInto` 在读完一个字段后检查 `fieldID == common.TimeStampField`，若为时间戳字段，就往 `insertData.Infos` 追加一个 `BlobInfo{Length: totalLength}`。这段信息供上层判断批次行数与时间戳列长度是否一致，属于"顺手记一笔"，不改变列数据本身。

### 第九步：关闭与错误清理

正常读完一个字段后 `binlogReader.Close()`；中途任何错误都会先 `eventReader.Close()`（若有）再 `binlogReader.Close()`，然后返回。`Close` 释放 payload reader 资源并置 `isClose`，重复调用幂等。这条清理路径保证一只 reader 不会把资源泄漏到下一只。

### 第十步：四字段各自解出后拼行

`InsertCodec.Deserialize` 先 `sort.Sort(blobList)` 把字段 blob 按 key（字段 id 的字符串）排序，再 `DeserializeInto` 遍历每个 blob。四个字段文件各自解出完整一列后，`InsertData.Data` 里就有四个槽。上层按行号下标把同位置的值拼成记录——这个拼行动作不在 BinlogReader 里，但它是"各字段独立读"这条设计链的终点。

<figure class="wiki-viz" data-viz="milvus-binlog-read-state" data-kind="collection-state" data-title="读完一个字段后 InsertData 各列的填充状态"></figure>

## 一次操作里数据怎么变

看一个具体例子：一个 segment 有两个字段——主键 Int64、向量 FloatVector×4；写入时切成两个 block，block1 有 3 行、block2 有 2 行。读端按字段 blob 顺序回放。

| 步骤 | 动作 | buffer 剩余 | InsertData.Data 状态 |
|---|---|---|---|
| 0 | 打开主键 blob | 描述+2 事件 | 空 map |
| 1 | 验魔数、解描述 | 2 事件 | 知道 FieldID=0、类型 Int64 |
| 2 | 读事件一头 | 事件一 payload + 事件二 | Data[0] 尚未建 |
| 3 | `GetDataFromPayload` → `[10,20,30]` | 事件二 | `Data[0]=[10,20,30]`，容量 5 |
| 4 | 读事件二头 | 事件二 payload | — |
| 5 | `GetDataFromPayload` → `[40,50]` | 空 | `Data[0]=[10,20,30,40,50]` |
| 6 | `NextEventReader` → nil | 空 | 主键列满，关 reader |
| 7 | 打开向量 blob | 描述+2 事件 | `Data[0]` 已完整 |
| 8 | 读向量事件一 | 事件二 | `Data[102]=[(1,2,3,4),...]` 三行 |
| 9 | 读向量事件二 | 空 | `Data[102]` 补满五行 |

两个观察点。第一，每个字段的 `totalLength` 都是 5，但来自不同事件数——主键 2 条、向量 2 条，行数一致是因为写入时按同一批 block 切分。第二，`Data[0]` 在第 3 步建容器时预分配了 `rowNum=5`，所以后续 append 不扩容；这不是必需优化，但说明读端能提前知道最终行数——来自时间戳字段的 `RowNum()`。即使 `DeserializeInto` 调用时传入的 `rowNum` 是 0，第一轮读完也会用 `totalLength` 回填，让后续容器预分配生效；这是"行数未知也能读"的兜底。

再看按需加载。如果查询只需要向量列与主键列，读端根本不会打开标题、价格两个字段的 blob。`DeserializeInto` 的入参 `fieldBinlogs` 是调用方筛选过的字段集合——选择性读取的收益就在这个入口处兑现，而不是在 reader 内部。一个只读向量的查询，连标题文件的魔数都不会去验。这一点把上一页讲的"按字段拆文件"的物理收益落到了读端成本上：省下的不只是解码时间，连文件打开、魔数校验、描述事件解析、payload 解码这一整条链都一并跳过。

还要注意 `sort.Sort(blobList)` 这一步。`Deserialize` 在读之前先把 blob 按 key 排序，而写入时 blob 的 key 是字段 id 的字符串形式。这意味着读端遍历字段的顺序与 schema 声明顺序未必一致，但因为 `AddInsertData` 用 `fieldID` 做 map 键，顺序不影响最终哪一列归到哪里。顺序敏感的地方只在同一个字段内部——多条事件的追加顺序必须保持，而这由事件链在文件里的物理顺序保证。

## 关键取舍

### 流式逐事件 vs 整文件反序列化

逐事件推进让读端内存峰值只跟单条事件大小相关，坏事件也能在边界处精确定位。代价是调用方必须写循环、维护追加状态、处理每条事件的关闭。对段级 binlog 这是划算的——文件可能几十 MB，整块载入会放大内存峰值。

### 顺序追加 vs 显式行偏移

靠 append 拼列省掉了 binlog 里的行号索引，写入更紧凑。代价是只能顺序读，不能跳行；且正确性依赖"写入顺序 = 读取顺序"这个隐式契约。Milvus 用时间戳排序把顺序固定下来，读端按同序回放即可。

### 每层各自关闭 vs 统一释放

`EventReader.Close()` 关 payload reader，`BinlogReader.Close()` 关当前事件 reader，层级与所有权一致。代价是错误路径上要记得两层都关——代码里每条错误分支确实都写了 `eventReader.Close()` 与 `binlogReader.Close()`。

### 字段独立读 vs 一次打开整批

每字段一个 reader 让选择性读取免费：只读两列就开两个 blob。代价是拼行要上移到调用方，且跨字段一致性没有文件内保证——靠段 manifest 把一批 blob 登记到同一批。

## 边界与常见误解

**误解一：以为 `BinlogReader` 会把整文件解成一张表。** 不会。它只读一份字段文件，逐事件解出一条列，拼行是上层的事。

**误解二：以为 `NextEventReader` 返回 nil 表示出错。** 不是。`buffer.Len() <= 0` 时返回 `(nil, nil)`，是正常读完的信号，调用方跳出循环。

**误解三：以为事件坏掉可以跳过继续读下一条。** 不可以。`DeserializeInto` 遇到错误会关闭 reader 并上抛，整批作废，不静默跳过。

**误解四：以为 payload reader 由事件头决定。** 头只给 `TypeCode` 和长度；payload 解码器由描述事件里的 `PayloadDataType` 经 `NewPayloadReader` 选定。

**误解五：以为 `InsertData.Data` 用行号做键。** 它用 `FieldID` 做键，值是整列 `FieldData`；行身份是列内下标，不在 map 键里。

**误解六：以为 `Close()` 之后还能再读。** 不能。`isClose` 为真后 `NextEventReader` 报 "bin log reader is closed"。

**误解七：以为 `totalLength` 等于事件的 payload 字节数。** 它是逻辑行数，由 `GetPayloadLengthFromWriter` 累加得到，跟字节数无关。

**误解八：以为时间戳字段的列与其他字段一样处理。** 特殊：读完它还会往 `InsertData.Infos` 追加 `BlobInfo{Length: totalLength}`。

**误解九：以为读端会在类型不匹配时自动转换。** 不会。`AddInsertData` 用 `data.([]int64)` 这类硬断言，类型不符直接 panic；它依赖写入端类型稳定。

**误解十：以为字段 blob 的读取顺序与 schema 声明顺序一致。** 不一定。`Deserialize` 先按 blob 的 key（字段 id 字符串）排序，列归属靠 `fieldID` map 键而非遍历顺序。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/storage/binlog_reader.go` | `BinlogReader` | 持有 buffer、描述事件与当前事件 reader |
| `internal/storage/binlog_reader.go` | `NextEventReader` | 关闭上一个 reader、构造下一个事件 reader |
| `internal/storage/event_reader.go` | `newEventReader` | 读头、读固定部分、切 payload 窗口 |
| `internal/storage/event_reader.go` | `readData` | 按 TypeCode 分派固定部分解析 |
| `internal/storage/data_codec.go` | `DeserializeInto` | 循环读事件、按 FieldID 累加列 |
| `internal/storage/data_codec.go` | `AddInsertData` | 按类型断言并 append 列片段 |
| `internal/storage/insert_data.go` | `InsertData` | `map[FieldID]FieldData` 列集合 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：`binlog_reader.go`、`event_reader.go`、`data_codec.go` 的出处。
- [Milvus 存储架构文档](https://milvus.io/docs/storage.md)：段加载时如何按字段选择 binlog。
- [Apache Arrow Go 文档](https://pkg.go.dev/github.com/apache/arrow/go/v17/parquet)：payload 层列式编码的底层依赖。

## 与主核 / AI 的关系

主核读 WAL 是顺序回放整条记录，一条提交一次应用；Milvus 把回放粒度切到"一个字段文件的一条事件"，上层按列收集再拼行。对照这一页，五条工程启示：

1. **流式游标让坏数据定位到边界。** 逐事件推进配合错误上抛，坏事件不会被静默吞掉。给 agent 写读取器时，把"边界在哪"做成可观测的状态。

2. **顺序即身份时要把顺序固定下来。** `Serialize` 按时间戳排序，读端按同序 append；让 agent 设计无显式索引的格式时，先把顺序契约写清楚。

3. **多层生命周期要显式关闭。** 文件级、事件级、payload 级三层各自 Close，错误路径上逐层清理。让 agent 写资源管理时，把所有权层级写进 API。

4. **选择性读取要在入口兑现。** `fieldBinlogs` 由调用方筛选，reader 内部不猜哪些列需要。让 agent 设计数据加载时，把字段选择权交给调用方，而不是在内部分支。

5. **隐式契约要有测试守住。** 写入顺序等于读取顺序、事件数对上层透明——这些假设应当有往返测试，而不是靠口头约定。
