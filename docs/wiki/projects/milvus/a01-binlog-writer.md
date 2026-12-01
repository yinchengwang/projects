---
project: milvus
feature: binlog-writer
title: binlog 写入器
page_type: feature
schema_version: 1
refs:
  - path: ./internal/storage/binlog_writer.go
    symbols: [BinlogType, baseBinlogWriter, InsertBinlogWriter, DeleteBinlogWriter, IndexFileBinlogWriter, BinlogWriterOptions]
---
## 一句话职责

`binlog_writer.go` 把一类字段事件组织成可持久化的 binlog：先写描述事件和 `MagicNumber`，再顺序写 insert、delete 或 index 事件；关闭前拒绝取缓冲区，并可在事件段落完成后整体加密。

## 机制是什么

Milvus 的 binlog 不是“把一列序列化后直接上传”的薄封装，而是一个带自描述头和事件目录的写入状态机。`BinlogType` 用 `iota` 区分 `InsertBinlog`、`DeleteBinlog`、`DDLBinlog`、`IndexFileBinlog`、`StatsBinlog` 与 `BM25Binlog`，`String` 为日志和调试提供稳定名称。文件头先写固定的 `MagicNumber`（`0xfffabc`），随后是描述事件；描述事件携带 collection、partition、segment、field、数据类型和起止时间，后续每个事件通过 offset 串起来。

`baseBinlogWriter` 持有 `descriptorEvent`、`magicNumber`、`binlogType`、`eventWriters`、`buffer`、累计 `length` 和可选 `encryptor`。这里 `buffer == nil` 表示尚未完成，而 `isClosed` 的实现正是 `return writer.buffer != nil`。`GetBuffer` 明确写着“Return nil if binlog is not finished yet”，实际未完成时返回 `please close binlog before get buffer`，避免读取半成品。

三种公开写入器只暴露各自的事件工厂：`InsertBinlogWriter.NextInsertEventWriter`、`DeleteBinlogWriter.NextDeleteEventWriter`、`IndexFileBinlogWriter.NextIndexFileEventWriter`。每次创建都先检查 `isClosed`，然后把事件追加到 `eventWriters`；因此一个 binlog 可以包含多个同类事件，但关闭后不会再接受新事件。`BinlogWriterOptions` 是函数选项，`WithWriterEncryptionContext` 把 edek、加密区域 ID 放入描述事件 extra，并保存 encryptor。

## 怎么实现的

`Finish` 是核心提交过程。它先保证 `StartTimestamp`、`EndTimestamp` 非零，否则报 `invalid start/end timestamp`；接着分配 `bytes.Buffer`，用 `binary.Write(..., common.Endian, MagicNumber)` 写魔数，再调用描述事件 `Write`。`offset` 从魔数和描述事件占用字节数之后开始。循环处理每个 `EventWriter`：先 `SetOffset(offset)`，再调用事件自己的 `Finish` 与 `Write`，随后用 `GetMemoryUsageInBytes` 增加 offset，并以 `GetPayloadLengthFromWriter` 累加总行数。

加密分支很具体：当 `encryptor != nil` 时，事件先写到临时 `eventBuffer`，所有事件完成后调用 `Encrypt(eventBuffer.Bytes())`，再把密文整体写回主 buffer；调试日志记录 writer type、plain size 和 cipher size。也就是说描述头保持明文，事件区域作为一个连续明文块加密，不是逐事件加密。若重复调用 `Finish`，因为 `buffer != nil` 会直接返回 nil，提供幂等关闭语义。

构造器把元数据写入 `descriptorEvent`。`NewInsertBinlogWriter` 设置 `PayloadDataType`、collection/partition/segment/FieldID，并用 `AddExtra(nullableKey, nullable)` 保留兼容信息；创建 `baseBinlogWriter` 时 `binlogType: InsertBinlog`、空事件切片和 nil buffer，然后顺序应用 `opts`。`NewDeleteBinlogWriter` 类似，但源码当前也将 `binlogType` 初始化为 `InsertBinlog`，这是兼容行为中值得审计的事实，不应在文档里替它“修正”。

`Close` 只遍历事件调用 `EventWriter.Close`，资源释放与 Finish 的序列化职责分离。`GetRowNums` 在已完成时返回缓存的 `length`，未完成时逐事件调用 `GetPayloadLengthFromWriter` 计算；因此查询行数不会强制提前分配最终 buffer。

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
