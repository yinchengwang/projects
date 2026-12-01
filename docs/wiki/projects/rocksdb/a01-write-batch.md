---
project: rocksdb
feature: write-batch
title: 写批处理与原子序号分配
page_type: feature
schema_version: 1
refs:
  - path: db/write_batch.cc
    symbols: [WriteBatch, Iterate, InsertInto, Put, Delete, SetSequence]
---

## 一句话职责

把一组 Put/Delete/Merge 操作打包成一段连续的字节缓冲区，用单一序列号区间保证「整批要么全可见、要么全不可见」。

## 机制是什么

**RocksDB 的所有写入都先构造一个 `WriteBatch`，再走统一的写路径**。无论是用户直接调用 `DB::Put`，还是事务层、恢复回放、批量导入，最终都落到 `WriteBatch` 上。**它是「写操作的中间表示」**。

**核心数据结构极其紧凑**：`WriteBatch::rep_` 的布局在 `db/write_batch.cc` 文件头以注释形式写得很清楚——`sequence: fixed64`、`count: fixed32`、`data: record[count]`。每条 record 以一个类型字节开头，后面跟 varstring（varint32 长度 + 字节）。类型包括 `kTypeValue`、`kTypeDeletion`、`kTypeSingleDeletion`、`kTypeRangeDeletion`、`kTypeMerge`、带 ColumnFamily 前缀的变体，以及事务用的 `kTypeBeginPrepareXID` / `kTypeEndPrepareXID` / `kTypeCommitXID` / `kTypeRollbackXID` 等。**「一个字节的类型标签 + 变长字符串」让批处理既紧凑又可扩展**。

**原子性来自序列号的分配方式**：`WriteBatchInternal::SetSequence(b, seq)` 把起始序号写进 `rep_` 的前 8 字节，批次内第 i 条记录的内键序号是 `seq + i`。`MemTable::Add` 用 `PackSequenceAndType(s, type)` 把序号和值类型打进内键尾部 8 字节，Comparator 按「user key 升序、sequence 降序」排序。**同一批次的所有记录在逻辑上拥有连续且单调递增的序号**，因此快照在任一序号边界上看到的一定是「整批之前」或「整批之后」，不会看到半批。

**批次的头部两个字段各有用处**：`count` 让 `Iterate` 不必先扫描就能预知记录条数；`sequence` 让重放无需额外分配——恢复时把 WAL 里记录的起始序号写回 `rep_` 头部，批次内每条记录就能还原成崩溃前的原始版本。**「序号可持久化」是恢复能保持 MVCC 语义的前提**：如果序号在重放时重新分配，快照读到的版本关系会全部错位。

**`ContentFlags` 位掩码是第三个设计点**：文件内部用 `ContentFlags` 枚举把批次内容压成单个 `uint32_t`——`DEFERRED`、`HAS_PUT`、`HAS_DELETE`、`HAS_SINGLE_DELETE`、`HAS_MERGE`、`HAS_BEGIN_PREPARE`、`HAS_END_PREPARE`、`HAS_COMMIT`、`HAS_ROLLBACK`、`HAS_DELETE_RANGE`、`HAS_BLOB_INDEX`、`HAS_BEGIN_UNPREPARE`、`HAS_PUT_ENTITY`、`HAS_TIMED_PUT`。`BatchContentClassifier` 实现 `WriteBatch::Handler` 的全部回调，每个回调只做 `content_flags |= …` 并返回 `OK`。**「这批写里有什么」可以在不构造中间对象的前提下被问出来**，上层据此选择写路径与前置校验策略。

**全局序号与批内序号的关系是第四个设计点**：批次只携带起始序号，批内偏移即记录索引，因此一个批次在序号空间里是一段连续区间——**快照只要记住一个数字就能表达一个一致点**。代价是批次不能嵌套、也不能跨批次复用序号；事务的 prepare/commit 之所以需要专门的记录类型，正是因为它们要突破「一个批次一个区间」这个模型。

## 怎么实现的

**`WriteBatch::Put` / `Delete` 只是往 `rep_` 追加记录**。以 `Put` 为例（`db/write_batch.cc`（第 954 行））：它先检查 column family 与 key/value 大小（受 `kMaxWriteBatchKeySize` 约束，保证加上 8 字节内键后仍不超过 `uint32_t`，这是 BlockBuilder 的假设），然后 `rep_.append` 类型字节与两个 varstring。没有内存中的对象树——**整个批次就是一坨字节**，这正是它能高效跨线程传递、直接写进 WAL 的原因。

**`WriteBatch::Iterate(Handler*)` 是消费者接口**（`db/write_batch.cc`（第 532 行））。它解析 `rep_`，对每条记录按类型调用 handler 的对应方法：`PutCF` / `DeleteCF` / `SingleDeleteCF` / `DeleteRangeCF` / `MergeCF` / `MarkBeginPrepare` / `MarkCommit` 等。文件内部定义了 `BatchContentClassifier : public WriteBatch::Handler`，用 `content_flags |= ContentFlags::HAS_PUT` 这样的位标记统计批次含哪些操作类型——**这是 visitor 模式的一个真实用例**：同一个批次，WAL writer 遍历它写日志，memtable inserter 遍历它插数据，classifier 遍历它做预检查。

**`WriteBatchInternal::InsertInto`（`db/write_batch.cc`（第 3296 行） 起）是把批次灌进 memtable 的入口**。它构造 `MemTableInserter` handler，在 `Iterate` 的回调里对每个 key 调用 `MemTable::Add(s, type, key, value, ...)`，其中 `s` 就是批次起始序号加条目索引。写线程并发插入时走 `InsertKeyConcurrently`，并把计数累积到 `MemTablePostProcessInfo` 里批量合并，避免每条记录都做原子加法——**这是在热路径上「把原子操作从每条降到每批」的经典优化**。

**`SetSequence` 与 `Sequence` 是一对内部 accessor**，直接读写 `rep_` 头部的 fixed64。写路径在拿到 WriteThread 分配的序号后调用 `SetSequence`；恢复路径在重放 WAL 时也要恢复每个记录的原始序号。**「序号是批级的，不是记录级的」让原子性几乎免费**。

**类型与数据的编码顺序**：每条 record 先写类型字节，再按类型写入 varstring。`kTypeValue` 是「类型 + key + value」，`kTypeDeletion` 是「类型 + key」，带 CF 的变体在类型字节后先跟 `varint32` 的 column family id；`varstring` 是 `varint32 length + data`。**「变长长度 + 紧随数据」让解析不需要额外索引，顺序扫过即可**，也让 `Iterate` 能对任意前缀做部分回放。

**`Iterate` 与 `InsertInto` 的分工**：前者只负责解析与分发，不碰存储；后者提供 `MemTableInserter` 作为回调实现，把每条记录翻译成 `MemTable::Add`。**「解析」与「落库」分离，让同一批次可以被不同 handler 消费**：WAL writer 用它写日志、memtable inserter 用它写内存、classifier 用它做分类、事务层用它做冲突检查。这是 visitor 模式在存储引擎里最有价值的地方——**一个中间表示，多个后端，零重复解析**。

## 关键取舍

**源码事实：** `db/write_batch.cc`（约 3584 行）文件头注释了 `WriteBatch::rep_` 布局：`sequence: fixed64 / count: fixed32 / data: record[count]`，record 类型覆盖 `kTypeValue` / `kTypeDeletion` / `kTypeSingleDeletion` / `kTypeRangeDeletion` / `kTypeMerge` 及 ColumnFamily、事务 Prepare/Commit/Rollback 变体（第 10–37 行）。`kMaxWriteBatchKeySize = uint32_max - kNumInternalBytes`（第 100–101 行）带注释「so ensure the result still fits in uint32_t (a BlockBuilder assumption)」。`WriteBatch::Iterate` 在第 532 行，`WriteBatchInternal::SetSequence` 在第 812 行，`WriteBatch::Put` 在第 954 行，`WriteBatchInternal::InsertInto` 在第 3296 行。`BatchContentClassifier` 用 `content_flags |= ContentFlags::HAS_PUT` 等位标记分类（第 103 行起）。

**架构推论：** 「字节缓冲区而非对象树」让批次可以零拷贝地跨越 WAL、memtable、事务三层——**表示统一是低开销的前提**。

**架构推论：** 「批级序号 + 内键编码」让快照原子性成为数据结构的内生性质，不需要额外提交标记——**用排序规则表达时间语义**。

**架构推论：** 「varstring + 类型字节」是可演进的格式：新增操作类型只需新标签，旧 reader 可按规则跳过——**格式扩展性来自标签化**。

**架构推论：** 「key 大小受 BlockBuilder 约束」说明上层写入格式被下层存储格式反向约束——**分层不是单向的，底层格式会向上冒泡成 API 限制**。

**而有一处主核明显更强：「批次内的类型安全与约束校验」。** RocksDB 的 `WriteBatch` 是一个类型字节 + 裸字节的缓冲区，合法性主要在运行时由 `Iterate` 的 handler 判断；主核的 `storage/batch.c` 在批处理结构里保留明确的操作类型与字段，配合 catalog 的类型定义在写入前就能校验。对 agent 工程而言，**「批处理的表示要与校验点对齐」比「表示越紧凑越好」更值得警惕**。

对 agent 工程最直接的价值有五条。其一，**「批级原子序号」**：agent 的多步工具调用要绑一个逻辑版本，而不是每步各自编号。其二，**「中间表示统一」**：LLM 工具调用、缓存、回放共用一种紧凑格式。其三，**「visitor 模式消费同一批次」**：不同后端（日志/索引/校验）遍历同一结构。其四，**「格式标签化」**：新增动作类型不改主体布局。其五，**「底层格式会反向约束 API」**：设计 agent 消息格式时要考虑下游存储上限。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `db/write_batch.cc` | `WriteBatch` | 字节缓冲区形式的批量写表示 |
| `db/write_batch.cc` | `Iterate` | visitor 遍历，分发到各操作 handler |
| `db/write_batch.cc` | `InsertInto` | 把批次灌入 memtable |
| `db/write_batch.cc` | `SetSequence` | 写批级起始序号 |
| `db/write_batch.cc` | `Put` / `Delete` | 追加记录 |

## 参考

- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [WriteBatch 源码：db/write_batch.cc](https://github.com/facebook/rocksdb/blob/main/db/write_batch.cc)
- [RocksDB Wiki: Write Batch](https://github.com/facebook/rocksdb/wiki/Write-Batch)
- [LevelDB 实现解析：WriteBatch](https://github.com/google/leveldb/blob/main/db/write_batch.cc)

## 与主核 / AI 的关系

RocksDB 的 `WriteBatch` 与主核（多模态数据库内核 `engine/db/`）的 `storage/batch.c` 在「**如何把一组操作打包成一次原子提交**」这个问题上同构，但两者对「批次是什么」的理解完全不同。

**「批级序号保证原子性」在主核里有精确对应：WAL 组和事务提交。** 主核 `wal/wal.c` 用组提交把一批记录的 LSN 绑在一起，`txn/txn.c` 用 xid 显式标识事务边界——**「原子性的载体是事务 ID 与 WAL 组」**。RocksDB 则把它压缩成一个 fixed64 起始序号——**更紧凑，但也更依赖序号空间的全局单调性**。

**「字节缓冲区而非对象树」在主核里有对照：主核的 `storage/batch.c` 保留操作的结构化表示。** 这让 `query/exec_write.c` 能在执行前检查类型与约束，而不必先遍历字节流——**「表示越结构化，前置校验越容易」**。

**「visitor 模式消费同一批次」在主核里有对应：SPI 层的 `storage_am.h` 与 `index_am.h`。** 同一个元组既走 heap AM 又走 index AM，靠的是统一回调接口——**「一个结构、多种消费者」是存储引擎的通用纪律**。

**「格式标签化」在主核里有对应：`wal_hdr.h` 的记录类型字段与 `catalog` 的 OID 类型标记。** **新操作类型通过新标签加入，旧 reader 按规则处理**。

**「底层格式反向约束 API」在主核里有教科书级对应：`pager.c` 的页大小决定 `heap.c` 的元组上限，进而决定 `record.c` 的变长字段策略。** **RocksDB 的 `kMaxWriteBatchKeySize` 被 BlockBuilder 的 uint32 假设反向约束，是同一现象**。

**对 agent 的启示**：agent 的「批量工具调用」应绑定一个逻辑版本（对应 RocksDB 序号 / 主核 xid），而不是每个工具各自编号；**否则快照与回滚无法定义**。
