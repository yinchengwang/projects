---
project: rocksdb
feature: wal-format-writer
title: WAL 分块记录格式与写入
page_type: feature
schema_version: 1
refs:
  - path: db/log_writer.cc
    symbols: [Writer, AddRecord, EmitPhysicalRecord, kHeaderSize]
  - path: db/log_format.h
    symbols: [kHeaderSize, kBlockSize, RecordType]
---

## 一句话职责

把逻辑写记录切成固定大小块内的物理记录，附加 CRC 与类型标签后顺序写入 WAL 文件，作为崩溃恢复的重放源。

## 机制是什么

**WAL（Write-Ahead Log）是 RocksDB 持久性的第一道闸门**：写线程先把 `WriteBatch` 字节流追加到 WAL 并 flush，再插入 memtable。**顺序写日志保证即使进程崩溃，未刷盘的数据也能重放**。

**格式定义在 `db/log_format.h`**：文件以 `enum RecordType : uint8_t` 定义记录类型——`kZeroType=0`（预分配文件保留）、`kFullType=1`、`kFirstType=2`、`kMiddleType=3`、`kLastType=4`，以及 Recyclable 系列的 5–8、`kSetCompressionType=9`、用户自定义时间戳类型 10/11，甚至还有用于 WAL 校验的 `kPredecessorWALInfoType=130`。**注释特别说明「Unknown type of value with the 8-th bit set will be ignored」**——这是向前兼容的逃生阀：老版本 reader 遇到新类型记录可以跳过。常量 `kBlockSize = 32768`（32 KB），`kHeaderSize = 4+2+1 = 7` 字节（checksum 4 + length 2 + type 1），recyclable 头多 4 字节 log number。**「固定块 + 定长头」让 reader 能按顺序扫描并精确定位损坏点**。

**`RecordType` 的四分法（Full/First/Middle/Last）是分片机制的核心**：一条逻辑记录可能跨多个 32 KB 块，头部的类型字节告诉 reader 如何拼接。**这是 LevelDB 沿用下来的经典格式**，RocksDB 又叠加了 recyclable、压缩、WAL 校验等扩展。

**块尾不足一个头时填零**：`AddRecord` 里 `leftover < header_size_` 时先 `Append` `leftover` 个零字节再跨块。**注释「we never leave < header_size bytes in a block」既是断言也是格式约定**——reader 因此可以假定「块内剩余空间一定够读一个头」，不需要处理半头情况。

**recyclable 头的额外 4 字节是 log number 的低 32 位**：`EmitPhysicalRecord` 把 `log_number_` 编进 `buf + 7` 并纳入 CRC。注释解释了为什么只存低 32 位——「we will fail to detect an old record if we recycled a log from ~4 billion logs ago, but that is effectively impossible」。**「用概率论证换 4 字节」是格式设计里常见的取舍**。

**`kRecordTypeSafeIgnoreMask` 是第三个设计点**：类型值第 8 位置 1 表示「可安全忽略」。这让新版本能写入新类型记录（如 WAL 校验信息、用户自定义时间戳大小），而老版本 reader 按规则跳过而不报损坏。**「忽略位」把「格式演进」与「向后兼容」从冲突变成正交**。

## 怎么实现的

**`Writer::AddRecord`（`db/log_writer.cc`（第 87 行））接收一个 `Slice` 与序号**，用 `do { ... } while (s.ok() && (left > 0 || compress_remaining > 0))` 循环分片。每轮先算 `leftover = kBlockSize - block_offset_`；如果剩余空间小于 `header_size_`，就用 0 字节填满块尾（`dest_->Append(Slice("\x00...", leftover))`）并把 `block_offset_` 归零。**注释「Invariant: we never leave < header_size bytes in a block」说明了块的尾部永不足以放一个头**。

**每个分片的类型由 `begin` 与 `end` 两个布尔决定**（第 159–169 行）：`begin && end` → Full，`begin` → First，`end` → Last，否则 Middle；启用 log recycling 时换成对应的 `kRecyclable*Type`。然后调用 `EmitPhysicalRecord(write_options, type, ptr, fragment_length)`。若启用 WAL 压缩，`compress_->Compress` 会把整条记录流式压缩成多个分片，`compress_remaining` 驱动循环继续——**压缩与分片在同一层完成，避免两次拷贝**。

**`Writer::EmitPhysicalRecord`（第 308 行）是物理写入的核心**。它把长度写入 `buf[4]`/`buf[5]`（小端 16 位），类型写入 `buf[6]`；CRC 计算很有讲究：构造函数里预计算 `type_crc_[i] = crc32c::Value(&t, 1)`（对类型字节做 CRC），写记录时 `crc = crc32c::Extend(crc, buf+7, 4)`（recyclable 的 log number）、`payload_crc = crc32c::Value(ptr, n)`，再用 `crc32c::Crc32cCombine` 合并，最后 `crc32c::Mask(crc)` 适配存储。**「header 与 payload 分开算再合并」让 CRC 覆盖类型、log number 与数据，且能增量计算**。最后两次 `Append`：头 + payload，并递增 `block_offset_`。

**`Writer::AddCompressionTypeRecord`（第 190 行）**要求 `block_offset_ == 0`（必须是 WAL 第一条记录），用 `kSetCompressionType` 记录声明压缩算法，然后创建 `StreamingCompress`。**「格式协商记录放在文件头」让 reader 在重放前就知道如何解压**。

**三处辅助写入路径**：`WriteBuffer` 把缓冲刷到文件；`Close` 关闭并释放 `WritableFileWriter`；析构函数里主动调用 `WriteBuffer(WriteOptions())` 并把线程操作状态临时置为 `OP_UNKNOWN`。**「析构时兜底刷缓冲」是幂等关闭的体现**——即使调用方忘了 flush，数据也不至于丢在用户态缓冲里。

**`MaybeSwitchToNewBlock` 与 `MaybeAddPredecessorWALInfo`**：前者保证元数据记录从新块开头写（避免跨块）；后者在启用 `track_and_verify_wals_` 且前驱信息已初始化时写入一条 `kPredecessorWALInfoType` 记录，用于恢复时校验 WAL 链的顺序。**「链式校验信息」让多文件 WAL 的完整性可以被证明，而不只是逐文件 CRC 通过**。

**压缩声明有硬约束**：`AddCompressionTypeRecord` 第一行就是 `assert(block_offset_ == 0)`，注释「Should be the first record」。写入失败则退化为 `kNoCompression` 并继续。**「自描述格式」带来顺序约束，但用断言把它变成编译期可见的契约**。

## 关键取舍

**源码事实：** `db/log_format.h`（64 行）第 22–49 行定义 `enum RecordType : uint8_t`，含 `kFullType=1`、`kFirstType=2`、`kMiddleType=3`、`kLastType=4` 及 recyclable 变体，第 50–51 行注释「Unknown type of value with the 8-th bit set will be ignored」，第 54 行 `kBlockSize = 32768`，第 57 行 `kHeaderSize = 4+2+1`。`db/log_writer.cc`（399 行）第 38–41 行构造函数预计算 `type_crc_[i]`，第 87 行 `AddRecord` 按 `leftover < header_size_` 切块并填零尾，第 159–169 行用 `begin`/`end` 选类型，第 308 行 `EmitPhysicalRecord` 用 `Crc32cCombine` 合并 header 与 payload CRC，第 190 行要求压缩类型记录必须是首条（assert `block_offset_ == 0`）。

**架构推论：** 「固定块 + 类型字节」让恢复能精确定位不完整记录，代价是块尾最多浪费 7 字节——**用少量空间换可恢复性**。

**架构推论：** 「高位置 1 表示可忽略」是向前兼容的轻量设计：新类型记录能被老 reader 跳过——**格式升级不必同时升级所有 reader**。

**架构推论：** 「CRC 覆盖类型与 log number」防止分片被错误关联到别的 WAL——**校验范围要包含元数据而不只是数据**。

**架构推论：** 「压缩声明记录置于文件头」让格式自描述，但增加了一条必须首写的记录——**自描述性带来启动顺序约束**。

**而有一处主核明显更强：「WAL 记录的结构化查询与组提交可观测性」。** 主核 `wal/wal.c` 与 `wal/wal_hdr.c` 有明确头部结构与 `wal_group.c` 的组提交，锁与等待事件可通过 `common/lockstat.c` 观测；RocksDB 的 WAL 是字节流 + CRC，**缺少「按事务类型查询 WAL 记录」与「组提交组成」的系统视图**。对 agent 工程而言，**「日志格式自描述」与「日志内容可查询」是两个层次的需求**。

对 agent 工程最直接的价值有五条。其一，**「写前日志先落盘」**：agent 的状态变更要先记录再应用。其二，**「分片类型标记」**：长消息分段要标 First/Middle/Last。其三，**「向前兼容忽略位」**：新事件类型要让老消费者能跳过。其四，**「CRC 覆盖元数据」**：校验要包含类型与来源 ID。其五，**「格式自描述」**：在流开头声明版本/编码，避免消费者猜。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `db/log_format.h` | `kHeaderSize` | 7 字节物理头（CRC4+len2+type1） |
| `db/log_format.h` | `kBlockSize` | 32 KB 块大小 |
| `db/log_format.h` | `RecordType` | Full/First/Middle/Last 等类型枚举 |
| `db/log_writer.cc` | `Writer` | WAL 写入器 |
| `db/log_writer.cc` | `AddRecord` | 逻辑记录分片 |
| `db/log_writer.cc` | `EmitPhysicalRecord` | CRC 计算与物理追加 |

## 参考

- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [WAL 格式源码：db/log_format.h](https://github.com/facebook/rocksdb/blob/main/db/log_format.h)
- [RocksDB Wiki: Write Ahead Log](https://github.com/facebook/rocksdb/wiki/Write-Ahead-Log)
- [LevelDB log_format.txt](https://github.com/google/leveldb/blob/main/doc/log_format.txt)

## 与主核 / AI 的关系

RocksDB 的 WAL 写入与主核（多模态数据库内核 `engine/db/`）的 `wal/wal.c` 在「**如何把内存中的变更安全地落到磁盘**」这个问题上给出两种实现风格。

**「字节流 + CRC vs 结构化记录 + 头部」是第一种差异。** RocksDB 的 `EmitPhysicalRecord` 写的是 `crc(4) + len(2) + type(1) + payload`，类型只占一个字节；主核的 `wal_hdr.h` 定义明确的 WAL 头结构，记录类型、长度、xid、LSN 都有独立字段——**结构化记录更占空间，但可以直接按字段解析与查询**。

**「分片类型四分法 vs 整记录写入」是第二种差异。** RocksDB 用 Full/First/Middle/Last 处理跨块记录；主核的 `wal.c` 按页/记录边界写入，超长记录由上层拆分——**分片逻辑放在哪一层，决定了恢复逻辑放在哪一层**。

**「CRC 覆盖元数据 vs 头部校验」是第三种差异。** RocksDB 把类型字节和 recyclable log number 都纳入 CRC，防止分片串档；主核的 `common/crc.c` 也做校验，但更依赖头部字段的显式一致性检查——**前者更紧凑，后者更可读**。

**「recyclable WAL vs WAL 段复用」是第四种差异。** RocksDB 用 `kRecyclable*Type` + log number 低 32 位支持文件回收复用；主核的 WAL 段轮换由 `wal_group.c` 管理，切换点显式记录——**两者都在解决「减少文件创建开销」，但 RocksDB 更偏向格式层，主核更偏向管理层**。

**而有一处主核明显更强：「WAL 的组提交与锁等待可观测」。** 主核有 `wal_group.c` 的组提交与 `common/lockstat.c` 的等待事件统计，能回答「这次 WAL flush 等了谁」；RocksDB 的 WAL writer 是单线程顺序写，**没有对应的「组提交成员与等待链」查询视图**。

对 agent 工程最直接的价值有五条。其一，**「写前日志先落盘」**：状态变更要先记录再应用。其二，**「分片类型标记」**：长消息分段要标边界。其三，**「向前兼容忽略位」**：新事件类型要让老消费者跳过。其四，**「CRC 覆盖元数据」**：校验含类型与来源 ID。其五，**「格式自描述」**：流开头声明版本/编码。
