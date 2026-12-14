---
project: milvus
feature: binlog-field-split
title: BinlogWriter：按字段拆分写事件日志
page_type: feature
schema_version: 2
refs:
  - path: internal/storage/binlog_writer.go
    symbols: [BinlogType, baseBinlogWriter, InsertBinlogWriter, NewInsertBinlogWriter, NextInsertEventWriter, Finish, GetBuffer]
  - path: internal/storage/data_codec.go
    symbols: [Serialize, InsertCodec, AddFieldDataToPayload]
  - path: internal/storage/event_writer.go
    symbols: [baseEventWriter, descriptorEvent, EventWriter, InsertEventType]
  - path: internal/storage/event_header.go
    symbols: [baseEventHeader, EventTypeCode, DescriptorEventType]
  - path: internal/storage/binlog_reader.go
    symbols: [MagicNumber, NewBinlogReader]
  - path: internal/core/src/storage/Event.h
    symbols: [EventHeader, EventTypeCode]
---

# BinlogWriter：按字段拆分写事件日志

## 先讲个场景

你在 Milvus 里插入一批数据：每条记录有主键、标题、价格和一个 768 维向量。你以为这些记录会被打包成一个文件顺序写下去，像传统数据库的行式 WAL 那样。但段落盘后你打开对象存储，看到的却是四个独立的 binlog 文件：一个装主键、一个装标题、一个装价格、一个装向量。每个文件里都有一份几乎相同的描述头，写着 collection、partition、segment 和 field id，只是 field id 各不相同。更奇怪的是，每个文件里还可能串着多个"事件"——它们首尾相接，靠头里的 `NextPosition` 串成一条链。

这就是 Milvus 的持久化基本形态：**一批插入按字段拆开，每个字段写一份事件日志**。这个决定带来的直接好处是查询时可以只打开需要的字段文件——做向量检索只读向量列，做标量过滤只读对应标量列，不必扫整行。代价是一个"读整行"的操作要跨多个文件拼回记录。这一页讲的就是这套按字段拆分写入的机制：谁决定拆、每个文件长什么样、一批数据怎么推进到落盘、崩溃时批次的可见性如何界定，以及按字段写的主要收益到底在哪。

## 一句话职责

`InsertCodec.Serialize` 按 schema 的字段列表逐个创建 `InsertBinlogWriter`，每个字段一份 binlog；每份 binlog 用一个 `descriptorEvent` 开头（含 `MagicNumber`），后续每个 `insertEventWriter` 写一条事件，事件由 `baseEventHeader`（`Timestamp`、`TypeCode`、`EventLength`、`NextPosition`）加 payload 组成；`baseBinlogWriter.Finish` 串行计算 offset、写头、写事件并可整体加密，`GetBuffer` 只在完成后返回字节。读端按字段打开对应文件、验头、按 `NextPosition` 串事件、把 payload 解回列，再按行号拼回整行。

## 机制是什么

### 它解决什么

**第一，把行式记录变成列式文件。** `InsertCodec.Serialize` 遍历 `insertCodec.Schema.Fields`，对每个字段单独调 `NewInsertBinlogWriter`，再 `NextInsertEventWriter`，把该字段在每批 block 里的 `FieldData` 通过 `AddFieldDataToPayload` 写进事件。于是一个字段的所有值连续存放，类型一致，可以针对类型选编码器（`WithDim`、`WithElementType`、`WithNullable` 这些 payload 选项）。这正是列存压缩与选择性读取的前提。

**第二，让每个文件自描述。** `baseBinlogWriter` 内嵌一个 `descriptorEvent`，它携带 collection/partition/segment/field 等元数据。文件头先写 `MagicNumber`，再写描述事件，之后才是数据事件。读端 `NewBinlogReader` 先验魔数（`if magicNumber != MagicNumber` 报错），再读描述事件，凭元数据就知道这份 binlog 属于哪个字段、什么类型——不需要外部索引或文件名约定。

**第三，用事件链支持追加与回放。** 每个事件头含 `Timestamp`、`TypeCode`、`EventLength`、`NextPosition`。`baseEventWriter.Finish` 把 `EventLength` 设为该事件内存占用，`NextPosition = eventLength + offset`；写入时 `SetOffset(offset)` 把链上前一个事件的终点传进来。`NextPosition` 因此是"下一个事件从哪里开始"，读端可以顺着它遍历一个文件里的多条事件，而不是假设一文件一事件。

### 它不解决什么

- **不保存行边界。** 每个字段文件只有该字段的值序列，行与行的对应关系靠"同一批次、同一顺序"这个隐式契约；读回时要按行号下标拼，没有显式的行 id 索引在 binlog 里。
- **不跨字段原子。** 拆分写入意味着四个文件分别落盘；系统层面靠段 manifest 把一批 binlog 的路径登记到一起，才能把"这一批"当成一个整体。单个 binlog 文件自身只保证自己完整。
- **不做压缩决策。** `AddFieldDataToPayload` 按字段类型选 payload writer，但压缩算法与编码细节在 payload 层，不在 BinlogWriter。
- **不逐事件加密。** 加密是把所有事件写进临时 buffer 后整体 `Encrypt` 一次，描述头保持明文。
- **不在写入期拼行。** 拼行是读端 `RecordMaterializer` 的职责（属于另一个特性），BinlogWriter 只管拆开写。

### 上下游是谁

- **上游**：`InsertCodec.Serialize` 拿到 `InsertData`（按字段 id 索引的 `FieldData`），决定拆几份、每份的字段类型与元数据。
- **下游**：对象存储上的 binlog 文件；读端 `BinlogReader` / `InsertCodec.Deserialize` 按字段解回 `FieldData`；段 manifest 记录一批文件的集合。
- **邻居**：`DeleteCodec` 用同样骨架写删除事件；V3 路径的 `BinlogRecordWriter` 用 packed 格式把多字段写进一个 record 文件，与这里的"一字段一文件"是并存的两种布局。

<figure class="wiki-viz" data-viz="milvus-binlog-field-channels" data-kind="struct-layout" data-title="BinlogWriter 的事件文件与字段通道排布：每字段一条通道，头标记类型与长度"></figure>

## 数据结构长什么样

### 三种binlog类型与事件类型

`BinlogType` 用 `iota` 区分 `InsertBinlog`、`DeleteBinlog`、`DDLBinlog`、`IndexFileBinlog`、`StatsBinlog`、`BM25Binlog`。事件类型则是 `EventTypeCode`：`DescriptorEventType`、`InsertEventType`、`DeleteEventType`、`CreateCollectionEventType`、`DropCollectionEventType`、`CreatePartitionEventType`、`DropPartitionEventType`、`IndexFileEventType`、`EventTypeEnd`，定义在 `event_writer.go` 里。前者标"这个文件装什么类数据"，后者标"文件里这一段事件是什么类型"。两套枚举各司其职：写端按 `BinlogType` 决定 writer 类型，按 `EventTypeCode` 给每个事件头打标，读端先凭文件类型选 reader，再凭事件类型选 payload 解码器。把它们混成一谈，就会以为"insert binlog 文件里只能有 insert 事件"——实际上描述事件始终是 `DescriptorEventType`，与文件类型无关。

### baseBinlogWriter 的状态

`baseBinlogWriter` 持有 `descriptorEvent`、`magicNumber`、`binlogType`、`eventWriters`、`buffer`、`length`、`encryptor`。两个关键不变量：`buffer == nil` 表示尚未完成（`isClosed()` 的实现就是 `return writer.buffer != nil`）；`length` 在完成时缓存总行数，`GetRowNums` 未完成时才逐事件算。`GetBuffer` 明确写着未完成返回 `please close binlog before get buffer`，防止读到半成品。

### 事件头四字段

`baseEventHeader` 只有四个字段：`Timestamp`（由 `ComposeTS` 合成）、`TypeCode`、`EventLength`、`NextPosition`。`newEventHeader` 把 `EventLength` 与 `NextPosition` 初始化为 -1，作为"尚未 Finish"的哨兵；`Finish` 时才把真实值填入。`descriptorEventHeader` 是它的类型别名，描述事件用自己的固定部分加 `descriptorEventData`（collection、partition、segment、field、数据类型、起止时间等）。`descriptorEvent.Write` 在写之前先算 `EventLength = header + data`，再把 `NextPosition` 设成 `MagicNumber` 的字节数加 `EventLength`——也就是第一个数据事件的起点。

| 头字段 | 类型 | 初值 | 谁写 | 语义 |
|---|---|---|---|---|
| `Timestamp` | `typeutil.Timestamp` | `ComposeTS(now,0)` | 构造/SetEventTimestamp | 事件时间 |
| `TypeCode` | `EventTypeCode` | 构造参数 | 不变 | 事件类型 |
| `EventLength` | `int32` | `-1` | `Finish` | 本事件总字节数 |
| `NextPosition` | `int32` | `-1` | `Finish` | 下一事件起点（相对文件开头） |

### 事件写入器的两段缓冲

`baseEventWriter` 嵌一个 `eventHeader` 和一个 `PayloadWriterInterface`，另有 `isClosed`、`isFinish`、`offset`、`getEventDataSize`、`writeEventData`。`Write` 分三步：先 `eventHeader.Write(buffer)`，再 `writeEventData(buffer)` 写事件固定部分，最后 `GetPayloadBufferFromWriter` 取 payload 字节写进去。`GetMemoryUsageInBytes` 把 `getEventDataSize()`、头大小和 payload 长度相加——这是 `Finish` 算 `EventLength` 的依据，也是外层 `baseBinlogWriter.Finish` 推进 offset 的依据。

### 一条通道里的多个事件

`NextInsertEventWriter` 每次调用先查 `isClosed`，再新建事件追加到 `eventWriters`。所以一个字段 binlog 里可以有多个同类事件——对应 `Serialize` 收到的多个 block。每个事件的 payload 独立，头部独立，靠 `NextPosition` 串联。这也解释了为什么 offset 要由外层累加：第一个事件的偏移从描述事件终点开始，其后每个事件的起点是前一个的 `offset + EventLength`。

### buffer 与 length 的双状态

`baseBinlogWriter.isClosed()` 就是 `return writer.buffer != nil`，一个字段判断同时承担了"是否完成"与"是否已经关闭"两个语义。`GetRowNums` 则反过来：完成时直接返回缓存的 `length`（`Finish` 里由 `GetPayloadLengthFromWriter` 累加得到），未完成时逐事件调用 `GetPayloadLengthFromWriter` 现算，不强制提前分配最终 buffer。两个字段一个用"有 buffer 代表完成"，一个用"缓存行数避免重复计算"，共同保证写的过程轻量、读的过程稳定——这也是 f01 里已经出现过的兼容细节，这里不再展开。

### 为什么字段通道之间不共享 offset

每个 `NewInsertBinlogWriter` 都维护自己的 `descriptorEvent`、`eventWriters` 与 `offset`；四个 writer 之间没有任何共享状态。`Serialize` 只是顺序地调用它们的 `Finish`，但一个文件的 `NextPosition` 只指向同文件的下一个事件，绝不会跳到另一个字段文件。这个隔离让每个文件可以被独立上传、独立读取、独立校验——代价是四个文件各写一份描述头，元数据有重复。正是这种隔离，才让"只读向量列"在物理上成为可能：一个查询要打开哪个文件，完全由它要读哪个字段决定，不需要先读一个全局目录。

<figure class="wiki-viz" data-viz="milvus-binlog-write-steps" data-kind="step-machine" data-title="一批写入逐字段落盘的推进步骤：先写事件头再写数据段，段满切新事件"></figure>

## 怎么实现的

### 第一步：按字段拆分

`InsertCodec.Serialize` 的核心是一个 `for _, field := range insertCodec.Schema.Fields` 循环。它先检查该字段在所有 block 里是否都存在：若某个 block 缺字段且字段非 nullable，报 "field missing and field not nullable"；若部分 block 有、部分没有，报 "segment must not be heterogeneous"；全都没有且 nullable 时跳过（schema 变更场景）。字段存在才继续。

### 第二步：为字段建通道并注入选项

对每个字段调 `NewInsertBinlogWriter(field.DataType, collectionID, partitionID, segmentID, field.FieldID, field.GetNullable(), ...)`，把字段身份写进描述事件。然后按类型拼 `PayloadWriterOptions`：`WithNullable(field.GetNullable())` 保留可空性；稠密向量用 `WithDim(int(dim))` 把维度交给 payload writer；`ArrayOfVector` 再加 `WithElementType`。这些选项只影响 payload 的编码方式，不改变事件骨架——骨架对所有类型一致。

### 第三步：创建事件并设时间戳

`writer.NextInsertEventWriter(payloadWriterOpts...)` 返回一个 `insertEventWriter`。紧接着 `eventWriter.SetEventTimestamp(startTs, endTs)` 把批次时间写进事件头，`eventWriter.Reserve(int(rowNum))` 预留容量。然后遍历 block，用 `AddFieldDataToPayload(eventWriter, field.DataType, singleData)` 把该字段的 `FieldData` 追加进 payload。一批里每个 block 对应一个事件，所以这一步可能调用多次 `NextInsertEventWriter`。

### 第四步：记录原始大小

每次写完 block，`writer.AddExtra(originalSizeKey, ...)` 把 `blockMemorySize` 记进描述事件的 extra，`writer.SetEventTimeStamp(startTs, endTs)` 更新描述事件的时间范围。这些额外元数据供读端估算解码开销与字段大小分布，不参与事件内容本身。

### 第五步：Finish 串行推进

`baseBinlogWriter.Finish` 是整个写入的提交点。它先保证 `StartTimestamp`、`EndTimestamp` 非零，否则报 "invalid start/end timestamp"，因为描述事件需要有效时间范围。然后分配 `bytes.Buffer`，用 `binary.Write(..., common.Endian, MagicNumber)` 写魔数，调描述事件 `Write`。`offset` 从魔数与描述事件占用字节之后开始。循环每个 `EventWriter`：先 `SetOffset(offset)`，调事件自己的 `Finish` 与 `Write`，再用 `GetMemoryUsageInBytes` 增加 offset，用 `GetPayloadLengthFromWriter` 累加总行数。整个过程串行——offset 是前缀和，必须按顺序算。

### 第六步：事件的 Finish 做两件事

`baseEventWriter.Finish` 只在 `isFinish` 为假时执行：置 `isFinish = true`，调 `FinishPayloadWriter` 封口 payload，算 `GetMemoryUsageInBytes` 填 `EventLength`，再算 `NextPosition = eventLength + offset`。`Finish` 幂等——重复调用不再改头。`GetMemoryUsageInBytes` 会触发 `GetPayloadBufferFromWriter`，这也意味着 Finish 之后 payload 已经固化，不能再追加。

### 第七步：事件的 Write 三段式

`baseEventWriter.Write` 按固定顺序写三段：头、事件数据固定部分、payload buffer。头里的 `EventLength` 与 `NextPosition` 已在 Finish 阶段算好，写的时候只是序列化。这个顺序与读端 `event_reader.go` 的解析顺序严格对应——读端先 `readEventHeader`，再用 `EventLength - 头大小 - 固定部分` 算 payload 长度。任何一端改了顺序，另一端就会把 payload 错当成头。

### 第八步：加密是整体一次

当 `encryptor != nil`，`baseBinlogWriter.Finish` 把事件写到临时 `eventBuffer`，所有事件完成后调 `Encrypt(eventBuffer.Bytes())`，再把密文整体写回主 buffer。描述头保持明文，事件区作为一个连续明文块加密。这样只有一个密码学调用，代价是明文事件要在内存里暂存一份，峰值内存随 binlog 增大。重复 `Finish` 因为 `buffer != nil` 直接返回 nil，提供幂等关闭语义。

### 第九步：崩溃时的可见性

`GetBuffer` 只在 `Finish` 完成之后返回字节——未完成返回错误。这意味着**一个 binlog 文件要么完整可见、要么不可见**，不存在"半个文件被读出来"的状态：因为 buffer 只在最后一次性构造，写的过程中没有任何外部可取的半成品。跨字段的原子性由更高层的 manifest 负责——一批四个字段的 binlog 全部完成后，把它们的路径一起登记进段 manifest；manifest 提交前，这些文件即使已经存在也不会被当作一批来读。

### 第十步：读端按字段拼回

读端 `NewBinlogReader` 先验 `MagicNumber`，再读描述事件得到字段身份；随后按 `NextPosition` 逐个读事件，把每个事件的 payload 解成该字段的 `FieldData`。四个字段文件各自解出自己的列后，按行号下标把同批次的列拼回记录。选择性读取正是从这里省下 IO：一次只读向量的查询根本不会打开主键、标题、价格三个文件。

### 第十一步：C++ 侧的同构结构

`internal/core/src/storage/Event.h` 里也定义了 `EventHeader` 与 `EventTypeCode`，`DataCodec.cpp` 用它读 Go 写出的事件。两侧的头结构必须逐字段对齐——类型宽度、字节序（`common.Endian`）、枚举数值三者任何一个不一致，C++ 侧就会把事件解错。这是一条隐式跨语言契约：Go 写、C++ 读，中间没有 schema 协商。

<figure class="wiki-viz" data-viz="milvus-binlog-space-scale" data-kind="space-scale" data-title="同批数据按字段拆开后的总占用构成：字段头占比小、向量数据占大头"></figure>

## 一次操作里数据怎么变

一批 1000 行、四个字段（主键 Int64、标题 VarChar、价格 Double、向量 FloatVector×768）走一次 `Serialize`，只看字节与事件数：

| 步 | 动作 | 事件数 | 累计 offset | 字段文件 |
|---|---|---|---|---|
| 0 | 构造四个 writer | 0 | 0 | 各有描述事件待写 |
| 1 | 主键字段 Serialize | 1 | 描述头 + 8KB | pk.binlog |
| 2 | 标题字段 Serialize | 1 | 描述头 + 变长 | title.binlog |
| 3 | 价格字段 Serialize | 1 | 描述头 + 8KB | price.binlog |
| 4 | 向量字段 Serialize | 1 | 描述头 + 3MB | vec.binlog |
| 5 | 各 writer Finish | — | 每文件独立 | buffer 一次性生成 |
| 6 | manifest 登记四路径 | — | — | 批提交 |

三个观察点。第一，向量文件占绝对大头（约 3MB），三个标量加起来不到 30KB——按字段拆分的主要收益不是省总空间，而是让只读标量的查询完全不碰那 3MB。第二，每个文件都有独立的描述头与魔数，四个头加起来是纯开销，但换来每个文件可独立校验与解析。第三，offset 是**每个文件内部**的累加，不是跨文件共享——四个 writer 各自从自己的描述事件终点开始算，不存在全局字节流。

还要注意这批数据的"可见单位"不是单个文件，而是段 manifest 里的一组路径。四个文件各自 Finish 完成后，它们的路径会被一起写进 manifest；读端先读 manifest 拿到这批字段文件的集合，再按字段需要选择性打开。如果进程在某个文件 Finish 之后、manifest 提交之前崩溃，那个文件可能已经存在于对象存储，但因为没有进入任何 manifest，永远不会被当作一批有效数据读到——这正是 f01 里已经讲过的"写文件与登记清单分离"的原子提交策略在这里的落点。

再看一个字段内部的多事件场景：如果 1000 行被切成两个 block，同一字段 binlog 里就有两条 insert 事件。第一条 `NextPosition` 指向第二条起点，第二条 `NextPosition` 指向文件末尾。`Finish` 时 `length` 累加两个事件的 payload 行数得到 1000。读端顺着链走两遍，解出两条列再拼接——这与"一批一事件"的读法完全一样，事件数对上层透明。

## 关键取舍

### 取舍一：按字段拆文件 vs 行式单文件

四个字段四个文件，换来选择性读取与按类型编码；代价是读整行要跨文件拼、manifest 要登记更多路径。Milvus 选列式，因为向量检索的典型负载是"读向量 + 少量标量过滤"，行式文件会让每次查询都背上无用列的 IO。

### 取舍二：Finish 一次性构造 buffer vs 流式写出

`GetBuffer` 只在完成后返回，换来"文件要么完整要么不可见"的清晰语义；代价是整份 binlog 要驻留内存，大字段的峰值内存随向量规模增长。对段级 binlog（通常几十 MB）这是可接受的，对超大批量则要靠分批 block 控制单文件大小。

### 取舍三：整体加密 vs 逐事件加密

一次 `Encrypt` 调用省去多次密码学开销，代价是明文事件要在临时 buffer 里攒齐。描述头不加密，让读端不必解密就能先验格式与元数据——这是"元数据可读、数据加密"的折中。

## 边界与常见误解

**误解一：以为一批插入写成一个文件。** 实际按 schema 字段拆成多个文件，每个字段一份 binlog。

**误解二：以为 binlog 类型与事件类型是同一套枚举。** `BinlogType`（文件类数据）与 `EventTypeCode`（事件类型）是两套独立枚举，前者决定 writer 类型，后者写进每个事件头。

**误解三：以为 `GetBuffer` 可以在写完部分事件后调用。** 不可以，未完成返回 `please close binlog before get buffer`；这是刻意设计的可见性边界。

**误解四：以为加密覆盖整个文件。** 描述头保持明文，只有事件区作为一个连续块被加密。

**误解五：以为 `NextPosition` 是全局文件偏移的下一位置。** 它是相对当前文件开头的事件链指针，`SetOffset` 传的是同文件内前一个事件的终点。

**误解六：以为 `Finish` 可以调用多次产生多份 buffer。** 它是幂等的，`buffer != nil` 后直接返回，不会重写。

**误解七：以为 C++ 侧不需要知道 Go 的头格式。** `Event.h` 里有同构的 `EventHeader`，两侧必须逐字段对齐才能跨语言读取。

**误解八：以为字段拆分让写入天然跨字段原子。** 不是。单文件靠 Finish 保证完整，跨文件靠段 manifest 把一批路径一起登记才形成原子批次。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/storage/data_codec.go` | `InsertCodec.Serialize` | 按 schema 字段循环拆分，每字段建一个 writer |
| `internal/storage/binlog_writer.go` | `baseBinlogWriter` | 维护描述事件、事件列表、buffer 与加密器 |
| `internal/storage/binlog_writer.go` | `InsertBinlogWriter` | 创建 insert 事件 writer |
| `internal/storage/binlog_writer.go` | `Finish` | 验时间戳、写魔数、串行推进 offset、整体加密 |
| `internal/storage/event_writer.go` | `baseEventWriter` | 事件的 Finish/Write 三段式 |
| `internal/storage/event_header.go` | `baseEventHeader` | 事件头四字段与 `-1` 哨兵 |
| `internal/storage/binlog_reader.go` | `MagicNumber` | 文件头魔数校验 |
| `internal/core/src/storage/Event.h` | `EventHeader` | C++ 侧同构头 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：`binlog_writer.go`、`data_codec.go`、`event_writer.go` 的出处。
- [Milvus 存储架构文档](https://milvus.io/docs/storage.md)：segment、binlog 与对象存储的关系。
- [Milvus 源码：Binlog 读写](https://github.com/milvus-io/milvus/tree/master/internal/storage)：事件格式与 codec 的完整实现。

## 与主核 / AI 的关系

主核的 WAL 是行式顺序记录，一条提交写一个连续的日志；Milvus 把一批记录按字段拆成多个列式日志，两者是"写放大与读放大"的不同取舍。对照这一页，五条工程启示：

1. **列式拆分让选择性读取变得免费。** 只读向量的查询不必碰标量文件；给 agent 设计存储布局时，先想清楚典型查询只读哪几列，再决定拆不拆。

2. **自描述文件降低跨组件耦合。** 每个 binlog 自带魔数、描述头与事件链，读端不需要外部索引。让 agent 生成持久化格式时，优先让文件自己说清楚自己是什么。

3. **可见性边界要显式。** `GetBuffer` 只在 Finish 后返回，把"半成品不可见"变成接口契约。给 agent 写写入器时，把"什么时候可读"做进 API，而不是靠调用方自觉。

4. **跨语言格式要有共享契约测试。** Go 写 C++ 读的头结构必须逐字段对齐；这类契约应当有自动化测试守住，而不是靠文档约定。

5. **拆分写入的原子性要上移到清单层。** 单文件完整不等于一批完整；让 agent 设计多文件提交时，把"这批有哪些文件"作为一个原子清单来登记，而不是假设文件系统会帮你在多个文件间做事务。
