---
project: milvus
feature: binlog-writer
title: binlog 写入器
page_type: feature
schema_version: 2
refs:
  - path: ./internal/storage/binlog_writer.go
    symbols: [BinlogType, baseBinlogWriter, InsertBinlogWriter, DeleteBinlogWriter, IndexFileBinlogWriter, BinlogWriterOptions]
---

<figure class="wiki-viz" data-viz="milvus-a01-binlog-writer" data-kind="flow-chart" data-title="Milvus binlog 写入器：描述事件、魔数与事件目录的写入状态机"></figure>

## 一句话职责

`binlog_writer.go` 把一类字段事件组织成可持久化的 binlog：先写描述事件和 `MagicNumber`，再顺序写 insert、delete 或 index 事件；关闭前拒绝取缓冲区，并可在事件段落完成后整体加密。

## 机制是什么

Milvus 的 binlog 不是“把一列序列化后直接上传”的薄封装，而是一个带自描述头和事件目录的写入状态机。`BinlogType` 用 `iota` 区分 `InsertBinlog`、`DeleteBinlog`、`DDLBinlog`、`IndexFileBinlog`、`StatsBinlog` 与 `BM25Binlog`，`String` 为日志和调试提供稳定名称。文件头先写固定的 `MagicNumber`（`0xfffabc`），随后是描述事件；描述事件携带 collection、partition、segment、field、数据类型和起止时间，后续每个事件通过 offset 串起来。

`baseBinlogWriter` 持有 `descriptorEvent`、`magicNumber`、`binlogType`、`eventWriters`、`buffer`、累计 `length` 和可选 `encryptor`。这里 `buffer == nil` 表示尚未完成，而 `isClosed` 的实现正是 `return writer.buffer != nil`。`GetBuffer` 明确写着“Return nil if binlog is not finished yet”，实际未完成时返回 `please close binlog before get buffer`，避免读取半成品。

三种公开写入器只暴露各自的事件工厂：`InsertBinlogWriter.NextInsertEventWriter`、`DeleteBinlogWriter.NextDeleteEventWriter`、`IndexFileBinlogWriter.NextIndexFileEventWriter`。每次创建都先检查 `isClosed`，然后把事件追加到 `eventWriters`；因此一个 binlog 可以包含多个同类事件，但关闭后不会再接受新事件。`BinlogWriterOptions` 是函数选项，`WithWriterEncryptionContext` 把 edek、加密区域 ID 放入描述事件 extra，并保存 encryptor。

### 为什么需要事件目录

多个批次可以顺序追加并回放，每个事件用 offset 找到自己 —— reader 不必从头解析所有事件。

### 为什么整体加密

避免重复的密码学调用（每个事件一次）—— 代价是明文事件暂存在临时 buffer。

### 为什么用魔数

四个字节就能说清「这是一份 binlog」—— reader 校验格式错了马上知道。

### 为什么 isClosed 用 buffer 判断

没有单独的 closed 标志：写完才有 buffer，很自然 —— 少一个变量要同步。

### 为什么目录在描述事件里

描述事件是文件头的一部分：目录信息放在那里 —— reader 先读描述，再按 offset 跳事件。

## 怎么实现的

`Finish` 是核心提交过程。它先保证 `StartTimestamp`、`EndTimestamp` 非零，否则报 `invalid start/end timestamp`；接着分配 `bytes.Buffer`，用 `binary.Write(..., common.Endian, MagicNumber)` 写魔数，再调用描述事件 `Write`。`offset` 从魔数和描述事件占用字节数之后开始。循环处理每个 `EventWriter`：先 `SetOffset(offset)`，再调用事件自己的 `Finish` 与 `Write`，随后用 `GetMemoryUsageInBytes` 增加 offset，并以 `GetPayloadLengthFromWriter` 累加总行数。

加密分支很具体：当 `encryptor != nil` 时，事件先写到临时 `eventBuffer`，所有事件完成后调用 `Encrypt(eventBuffer.Bytes())`，再把密文整体写回主 buffer；调试日志记录 writer type、plain size 和 cipher size。也就是说描述头保持明文，事件区域作为一个连续明文块加密，不是逐事件加密。若重复调用 `Finish`，因为 `buffer != nil` 会直接返回 nil，提供幂等关闭语义。

构造器把元数据写入 `descriptorEvent`。`NewInsertBinlogWriter` 设置 `PayloadDataType`、collection/partition/segment/FieldID，并用 `AddExtra(nullableKey, nullable)` 保留兼容信息；创建 `baseBinlogWriter` 时 `binlogType: InsertBinlog`、空事件切片和 nil buffer，然后顺序应用 `opts`。`NewDeleteBinlogWriter` 类似，但源码当前也将 `binlogType` 初始化为 `InsertBinlog`，这是兼容行为中值得审计的事实，不应在文档里替它“修正”。

`Close` 只遍历事件调用 `EventWriter.Close`，资源释放与 Finish 的序列化职责分离。`GetRowNums` 在已完成时返回缓存的 `length`，未完成时逐事件调用 `GetPayloadLengthFromWriter` 计算；因此查询行数不会强制提前分配最终 buffer。

### 为什么用函数选项

加密上下文不是必选项：用 BinlogWriterOptions 注入 —— 旧调用点的 NewInsertBinlogWriter 签名不用改。

### 为什么 Finish 串行

offset 依赖前一个事件的写入长度 —— 必须顺序累加，不能并行算。

### 为什么加密不在事件里

每个事件自己加密会让描述头与事件目录也要处理加密 —— 整体加密，描述头明文。

### 为什么 Close 单独一个方法

Finish 写序列化、Close 关资源 —— 两个阶段分开，可以 Finish 完不 Close 就上传？不行，GetBuffer 要关闭。

## 关键取舍

**源码事实：** `internal/storage/binlog_writer.go`（313 行）定义 `BinlogType` 与 `MagicNumber int32 = 0xfffabc`；`baseBinlogWriter.Finish` 原文包含 `please close binlog before get buffer`、`invalid start/end timestamp`，循环中逐事件 `SetOffset`/`Finish`/`Write`；`WithWriterEncryptionContext` 写入 `edek` 与 `encryption_zone`。`InsertBinlogWriter`、`DeleteBinlogWriter`、`IndexFileBinlogWriter` 都在创建事件前检查 `writer.isClosed()`。

**架构推论：**

- 描述事件 + 魔数让 reader 能先校验格式和定位元数据，代价是每个文件都有固定头部开销。
- 事件数组和 offset 使多个批次可顺序追加并回放，代价是 Finish 必须串行计算每个事件的内存占用。
- 整体加密避免重复密码学调用，但明文事件需暂存临时 buffer，峰值内存随 binlog 变大。
- 通过函数选项注入加密上下文而不是改构造器参数，保持旧调用点兼容，同时把安全元数据绑定在描述事件。

而有一处主核明显更强：`engine/db/` 的 WAL/页校验链路能把 LSN、页校验和等待事件纳入统一可观测视图；该 writer 只在日志中打印明文/密文大小，没有 `EXPLAIN ANALYZE` 式的逐事件耗时和失败位置。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/storage/binlog_writer.go` | `BinlogType` | 区分 insert/delete/DDL/index/stats 文件 |
| `internal/storage/binlog_writer.go` | `baseBinlogWriter` | 维护描述事件、事件列表、buffer 与加密器 |
| `internal/storage/binlog_writer.go` | `InsertBinlogWriter` / `DeleteBinlogWriter` / `IndexFileBinlogWriter` | 创建对应事件 writer |
| `internal/storage/binlog_writer.go` | `BinlogWriterOptions` | 注入加密等可选上下文 |

## 参考

- [Milvus binlog writer 源码](https://github.com/milvus-io/milvus/blob/master/internal/storage/binlog_writer.go)
- [Milvus event writer 源码](https://github.com/milvus-io/milvus/blob/master/internal/storage/event_writer.go)
- [Milvus 存储文档](https://milvus.io/docs/storage.md)

## 与主核 / AI 的关系

binlog writer 与 `engine/db/` 的 WAL/页写入是同一类“先写可验证头、再提交变长数据”的问题：`MagicNumber` 类似页头 magic，事件 offset 类似 WAL record LSN，`Finish` 的一次性 buffer 类似组提交。区别在于主核 buffer pool 会把脏页、WAL 刷盘顺序和 `pg_stat_activity.wait_event_type` 暴露出来，而 binlog writer 只提供内存 buffer 与错误返回。

它也对应主核的 segment/page：Milvus 按 segment/field 生成 binlog，主核按 relation/block 组织页；`GetRowNums` 的缓存长度类似页目录统计。加密临时 buffer 则像 TOAST/WAL 压缩前的 staging 区，都会以峰值内存换吞吐。

给 agent 的启示：

1. 用魔数、版本和描述头拒绝半成品，恢复流程先校验结构再读数据。
2. 把 append 状态与 committed 状态分开，`GetBuffer` 不应暴露未完成内容。
3. 以 offset 建立可重放目录，避免 agent 只持有不可解释的整块 blob。
4. 将加密上下文作为显式元数据随记录传播，不能只依赖外部隐式配置。
5. 记录每阶段的大小、耗时和失败事件，补上主核 `EXPLAIN`/等待视图式可观测性。

## 先讲个场景

### 场景一：binlog 不是薄封装

它带自描述的头部与事件目录 —— 写入是一台状态机：先描述事件，再事件段落，最后 Finish 提交。

### 场景二：魔数先来

文件头先写 MagicNumber（0xfffabc），随后是描述事件 —— reader 先校验格式再定元数据。

### 场景三：关闭前不读缓冲区

GetBuffer 未完成时返回 please close binlog before get buffer —— 半成品不许读。

### 场景四：整体加密

有 encryptor 时事件先写临时 buffer，全部写完再整体加密 —— 描述头保持明文。

### 场景五：一个文件放多个事件

一个 binlog 可以包含多个同类事件（eventWriters 数组）—— 关闭后不再接受新事件。

### 场景六：Finish 与 Close 各管一头

Finish 做序列化、Close 只遍历事件释放资源 —— 两者职责分离。

### 场景七：描述事件先写

Finish 里先写魔数再调描述事件 Write —— 顺序固定：魔数、描述、事件。

### 场景八：读端靠魔数确认

读端拿到的文件以 MagicNumber 开头，后面才是描述事件 —— 顺序不对就不是 binlog。

## 数据结构长什么样

### BinlogType

iota 区分 InsertBinlog、DeleteBinlog、DDLBinlog、IndexFileBinlog、StatsBinlog 与 BM25Binlog —— String 给日志和调试稳定名称。

### baseBinlogWriter 的字段

descriptorEvent、magicNumber（0xfffabc int32）、binlogType、eventWriters（事件列表）、buffer（bytes.Buffer）、length（累计行数）、encryptor。

### 描述事件的字段

collection、partition、segment、field、数据类型与起止时间 —— 后续每个事件通过 offset 串起来。

### 三个公开写入器

InsertBinlogWriter.NextInsertEventWriter、DeleteBinlogWriter.NextDeleteEventWriter、IndexFileBinlogWriter.NextIndexFileEventWriter —— 各暴露一个事件工厂。

### isClosed 的实现

buffer == nil 表示尚未完成，所以 isClosed 就是 return writer.buffer != nil —— 没有额外的布尔标志。

### BinlogWriterOptions

函数选项类型；WithWriterEncryptionContext 把 edek 与加密区域 ID 放进描述事件 extra，并保存 encryptor。

### 一个 binlog 的多个事件

eventWriters 是一个数组：同类事件可多个；但关闭后不会再接受新事件 —— 每次创建都先检查 isClosed。

### length 的用途

length 是累计行数 —— GetRowNums 在已完成时直接返回它，不必再逐事件算。

### encryptor 的类型

encryptor 是一个能 Encrypt 的接口 —— 为 nil 表示不加密；加密细节由 storage 的加密包实现。

### extra 里的 nullable

构造时 AddExtra(nullableKey, nullable) 保留兼容信息 —— 描述事件的 extra 还能放加密上下文。

### PayloadDataType 字段

NewInsertBinlogWriter 按传入的 payload type 设置 —— 决定这个 binlog 装什么类型的数据。

### 字段与段标识

collection/partition/segment/FieldID 都写进描述事件 —— 描述事件把这份 binlog 定位到具体段的某个字段。

### 描述事件的结构

DescriptorEvent 带长度字段与 payload —— 至少包含 collection 到 field 的定位信息。

### 事件 writer 的接口

每个事件 writer 有 SetOffset、Finish、Write、Close 与 GetMemoryUsageInBytes —— 事件目录就靠它。

### 三个具体写入器的类型

InsertBinlogWriter、DeleteBinlogWriter、IndexFileBinlogWriter —— 各自嵌 baseBinlogWriter。

### 缓冲区只有一份

buffer 是 bytes.Buffer，长于一旦 —— Finish 后它非 nil，isClosed 随之变真。

### 写入器与 binlogType 的对应

插入类用 InsertBinlog、删除类用 DeleteBinlog、索引类用 IndexFileBinlog —— 删除写入器当前初始化为 InsertBinlog 的兼容点要留意。

### 选项的传递时机

构造器创建 baseBinlogWriter 后顺序应用 opts —— 加密上下文此时写进描述事件 extra。

### 事件数组的类型

[]EventWriter —— 每次 Next*EventWriter 返回一个事件 writer 并追加。

### encryptor 的绑定

encryptor 由选项设置：nil 表示明文写入（不经过临时 buffer）。

### 描述事件里的数据类型

DescriptorEvent 里有 PayloadDataType —— 读取方按它决定怎么解析 payload。

### binlog 里的字段级定位

collection、partition、segment、field 四个层级都在描述事件里 —— 一份 binlog 属于哪个段哪个字段一看便知。

### 加密区 ID

encryption_zone 是 extra 的一个键 —— 加密区决定用哪把数据加密密钥。

### 整数与字符串

MagicNumber 是 int32 常量 0xfffabc —— 与 common.Endian 一起决定字节序。


### 为什么用 iota

BinlogType 用 iota 从 0 开始编号：插、删、DDL、索引、索引统计、BM25 —— 顺序稳定，便于持久化判别。

### 三个写入器的区别

插、删、索引三类文件的内容不同，但共享 baseBinlogWriter 的 Finish 与加密路径。

## 一次操作里数据怎么变

### 一次 Finish

先保证 StartTimestamp、EndTimestamp 非零，否则报 invalid start/end timestamp；分配 bytes.Buffer，binary.Write 写 MagicNumber（common.Endian），再调描述事件 Write；offset 从魔数与描述事件占用字节数之后开始。

### 一次事件循环

对每个 EventWriter：SetOffset(offset) → 调事件自己的 Finish 与 Write → GetMemoryUsageInBytes 增加 offset → GetPayloadLengthFromWriter 累加总行数。

### 一次加密分支

encryptor 非空时：事件先写临时 eventBuffer，所有事件完成后调 Encrypt(eventBuffer.Bytes())，再把密文整体写回主 buffer；调试日志记 writer type、plain size 与 cipher size。

### 一次重复 Finish

buffer != nil 时直接返回 nil —— 幂等关闭语义。

### 一次 GetRowNums

已完成时返回缓存的 length；未完成时逐事件调用 GetPayloadLengthFromWriter 计算 —— 查行数不强制提前分配最终 buffer。

### 一次 Close

只遍历事件调 EventWriter.Close —— 资源释放与 Finish 的序列化职责分离。

### 一次 NextInsertEventWriter 的检查

先检查 isClosed，再把新事件追加到 eventWriters —— 每次创建都这样。

### 一次 offset 的推进

offset 初值在魔数与描述事件之后；每个事件按它自己的内存占用往后推 —— 事件目录由此形成。

### 一次加密后的回写

Encrypt 的输出写回主 buffer —— 原来的明文事件 buffer 可以被丢掉。

### 一次时间戳校验

StartTimestamp 与 EndTimestamp 必须非零 —— 段的起止时间是描述事件的一部分。

### 一次 GetBuffer 的错误

未完成时返回 please close binlog before get buffer —— 调用方要先 Finish 再 Get。

### 一次 binary.Write

binary.Write 写 MagicNumber（int32）—— common.Endian 决定字节序。

### 一次长度累加

GetPayloadLengthFromWriter 累加 payload 行数到 length —— 以真实行数为准。

### 一次加密大小日志

调试日志记 writer type、plain size 与 cipher size —— 排查加密问题时看它。

### 一次描述事件的 Write

描述事件在魔数之后写 —— 它自己也要写长度与内容。

### 一次 SetOffset

每个事件在写之前先设 offset —— 据此可以从目录跳转到事件。

### 一次 GetMemoryUsageInBytes

事件的内存占用决定下一个 offset —— 不是简单的固定长度。

### 一次 Finish 之后

buffer 非 nil，isClosed 为真，GetBuffer 返回最终字节 —— 可以上传了。

### 一次写入的字节序

binary.Write 用 common.Endian —— 跨平台一致。

### 一次缓冲区分配

Finish 第一步分配 bytes.Buffer —— 之后魔数、描述、事件都往它写。

### 一次长度字段

length 在 Finish 循环里按 GetPayloadLengthFromWriter 累加 —— 不是事件数。


### 一次 SetOffset 的时机

只有事件写之前才设 offset —— 因为它的值要等前一个事件写完才知道。

## 边界与常见误解

- 校验和：这个 writer 只写魔数与描述，不写逐事件校验和 —— 完整性靠存储层。
- 「binlog 只是把列序列化上传」：它有自描述头与事件目录，是一台写入状态机。
- 「未完成时也能取 buffer」：GetBuffer 未完成返回 please close binlog before get buffer —— 必须先进 Finish。
- 「重复 Finish 会报错」：buffer != nil 时直接返回 nil —— 幂等关闭。
- 「加密是逐事件的」：不是，事件区作为一个连续明文块整体加密；描述头保持明文。
- 「DeleteBinlogWriter 的 binlogType 是 DeleteBinlog」：当前源码也初始化为 InsertBinlog —— 这是值得审计的事实，不应替它修正。
- 「时间戳可以不填」：StartTimestamp、EndTimestamp 为零会报 invalid start/end timestamp。
- 「Finish 之后还能加事件」：事件工厂每次创建都先检查 isClosed —— 关闭后拒绝。
- 「加密上下文要改构造器」：用函数选项 WithWriterEncryptionContext 注入 —— 旧调用点不受影响。
- 「加密不占额外内存」：事件先写临时 eventBuffer —— 峰值内存随 binlog 变大。
- 「描述事件也加密」：描述头保持明文，事件区才整体加密 —— 读者要先能读头。

- 加密后的读者：描述头是明文，reader 得先读头再决定怎么解密事件区 —— 解密要按整体块处理。
- GetBuffer 的接口语义：注释 Return nil if binlog is not finished yet —— 实际返回 error，调用方要判 error。

- 多个事件的内存占用：Finish 串行逐事件算内存占用 —— 事件多时这一步是热点。
- BinlogType 的 String：稳定名称用于日志与调试 —— 别拿来当持久化编码。
