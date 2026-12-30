---
project: rocksdb
page_type: overview
display_name: RocksDB
repo: https://github.com/facebook/rocksdb
license: GPL-2.0
language: C++
stars: 32305
stars_as_of: 2026-11-23
refs:
  - path: db/write_batch.cc
    symbols: [WriteBatch, InsertInto]
  - path: db/memtable.h
    symbols: [MemTable, MemTableList]
  - path: db/compaction/compaction_picker.h
    symbols: [CompactionPicker, PickCompaction]
  - path: table/block_based/block_builder.cc
    symbols: [BlockBuilder]
  - path: cache/lru_cache.cc
    symbols: [LRUCache]
---

## 一句话职责

Meta 维护的嵌入式 LSM-tree key-value 存储引擎：把随机写转成顺序写，用分层压缩与缓存把写放大与读放大控制在可调范围。

## 机制是什么

**RocksDB 是 LevelDB 的工业级后继**，以库形式链入调用方进程，广泛应用于 MyRocks、TiKV、CockroachDB、Kafka Streams 等系统。它不是服务，**没有 SQL、没有网络协议**，只提供 `DB` 接口与高级组件（事务、备份、checkpoint）。

**核心是一条四段式写入流水线**：

1. `WriteBatch` 把一组操作打包并分配连续 sequence；
2. 先写 WAL（`Writer::AddRecord` 分片 + CRC），保证崩溃可恢复；
3. 再插入 active `MemTable`（底层 `InlineSkipList`，写需锁、读无锁）；
4. memtable 满后转为 immutable，由 `FlushJob` 刷成 L0 SST。

**第二个独有面是分层压缩（LSM 的全部复杂度所在）**：`CompactionPicker` 按 size amplification 选层与输入文件，`CompactionIterator` 在归并时按快照 stripe 与 full-history timestamp 裁剪版本、执行 merge operator、清理 range tombstone，`CompactionJob` 落盘新 SST 并经 `VersionSet::LogAndApply` 更新 MANIFEST。**写放大、读放大、空间放大三者的平衡就在这里**。

**第三个独有面是「用块与过滤器把读放大压下去」**：block-based table 用前缀压缩 + restart point 编码数据块，footer 中的 `BlockHandle` 两级定位；Bloom/Ribbon filter 在 `KeyMayMatch` 里整文件级剪枝；分片 block cache（`LRUCache` / `ClockCache`）缓存索引块与数据块。**三层叠加让「查一个 key 看多少文件」从线性降到常数级。

**第四个独有面是插件式事务**：`utilities/transactions/` 在核心 KV 之上实现悲观/乐观事务，用「私有 WriteBatch + 锁跟踪器 + 快照校验」模拟隔离性。**核心引擎甚至不知道事务存在**。

**第五个独有面是「可插拔的压缩风格与存储形态」**：除 leveled compaction 之外，还有 universal（tiered）与 FIFO 两种风格，用 `CompactionPicker` 的不同子类表达；SST 除 block-based table 外还有 plain table 与 cuckoo table（`table/plain/`、`table/cuckoo/`）；value 除内联外还有 blob file（`db/blob/`）。**「同一引擎支持多种形态」是 RocksDB 与 LevelDB 最大的分野**。

**第六个独有面是「列族（ColumnFamily）作为多棵 LSM 树的容器」**：一个 DB 内可以有多个 CF，各自独立的 memtable、SST 集合与压缩配置，但共享一个 WAL 与 MANIFEST。**「多树共享日志」让多租户隔离与原子跨 CF 写入成为可能**。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 写入与内存（2 篇）**、**B WAL 与恢复（2 篇）**、**C LSM 压缩（2 篇）**、**D SSTable 与读放大（2 篇）**、**E 缓存与事务（2 篇）**。

**A 组讲「写进内存」。** 写批处理那一篇讲 **`WriteBatch::rep_` 三段布局**（*sequence fixed64 + count fixed32 + record 数组*）、*批级序号保证快照原子性*、*visitor 模式让 WAL/memtable/classifier 消费同一批字节*、*`kMaxWriteBatchKeySize` 被 BlockBuilder 的 uint32 假设反向约束*。MemTable 那一篇讲 **active / immutable 双层生命周期**、*SkipList「节点永不删除、只增不改」的无锁读*、*内键内嵌 sequence 让 MVCC 成为排序的副产品*、*range tombstone 专用第二个跳表*。

**B 组讲「落盘与恢复」。** WAL 格式那一篇讲 **32 KB 块 + 7 字节头（CRC4+len2+type1）**、*Full/First/Middle/Last 四分法*、*`kRecordTypeSafeIgnoreMask` 让新类型能被老 reader 跳过*、*`Crc32cCombine` 合并 header 与 payload 校验*。WAL 恢复那一篇讲 **`ReadRecord` 的分片重组状态机**、*`WALRecoveryMode` 参数化严格度*、*`ReportCorruption` 作为策略注入点*、*物理 CRC + XXH3 逻辑 checksum 双层校验*。

**C 组讲「压缩」。** 选层那一篇讲 **`CompactionPicker` 与 `CompactionIterator` 的职责分离**、*快照列表作为参数传入选层器*、*`NextFromInput` 按 user key 分组裁剪*、*损坏 internal key 立即失败*。执行那一篇讲 **subcompaction 按 key range 并行**、*`ShouldStopBefore` + target file size 双滚动条件*、*先写文件后写 MANIFEST 的两阶段提交*、*flush 与 compaction 共用 TableBuilder*。

**D 组讲「SST 与读放大」。** 块格式那一篇讲 **前缀压缩 + 每 K 个 key 一个 restart point**、*`UniformDataTracker` 用 Welford 算法自适应选索引*、*footer 在文件尾一次读定位全文件*、*format_version ≥ 4 省略 value_length*。过滤器那一篇讲 **`FilterPolicy::CompatibilityName` 的兼容家族**、*`BloomFilterPolicy::GetBuilderWithContext` 按上下文选 FastLocalBloom / Ribbon*、*`KeyMayMatch` 在读取失败时 return true（失败即放行）*。

**E 组讲「缓存与事务」。** 缓存那一篇讲 **按字节 charge + 分片 + 引用计数**、*`Lookup` 加引用 / `Release` 减引用*、*析构放锁外*、*HyperClockCache 用固定容量换完全无锁*。事务那一篇讲 **`TransactionBaseImpl` 与 `PessimisticTransaction` 两层**、*私有 batch + 私有索引的未提交读*、*`TryLock` 的「加锁 → 校验快照 → 失败回滚」三步顺序*、*范围锁用对象地址当事务 ID*。

**盘点范围**：排除 `third-party/`、`java/`、`tools/`、`microbench/`、`db_stress_tool/`、`fuzz/` 后，`*.cc` / `*.h` / `*.cpp` / `*.c` 共 **1242 个文件、约 82.6 万行**。分区为 `db/`（332 文件、39.9 万行）、`utilities/`（256 文件、13.2 万行）、`table/`（142 文件、7.85 万行）、`util/`（133 文件、5.29 万行）、`include/`（127 文件、5.14 万行）、`cache/`（33 文件、1.93 万行）、`memtable/`（17 文件、1.05 万行）。

## 关键取舍

**RocksDB 最重要的取舍是「用写放大换写入吞吐」。** LSM 把随机写变成顺序追加 + 后台批量重写，**代价是同一个 key 被反复重写多次**（典型 10–30 倍写放大）。它选择用 `max_write_buffer_number`、`level0_file_num_compaction_trigger`、`target_file_size_base`、`level_compaction_dynamic_level_bytes` 等参数把这个放大可调化，而不是像 B+ 树那样原地更新。

**第二个取舍是「概率结构做读优化」。** bloom filter 允许假阳性、禁止假阴性，且「任何读取失败都退化为可能存在」。**优化器可以失效，但绝不能变成数据丢失**——这条纪律写进了 `MayMatch` 的 `return true`。

**第三个取舍是「批量原子性用序号表达」。** 快照原子性不靠提交标记，而靠「批级连续 sequence + 内键排序规则」。**这让原子性成为排序规则的副产品，几乎零成本**。

**第四个取舍是「事务是可插件的」。** 核心引擎只懂 KV，事务在 `utilities/` 里用私有 batch 与锁跟踪模拟。**灵活但语义受限**：没有真正的事务级系统视图。

**与主核（多模态数据库内核 `engine/db/`）的关系**：两者在「**准备-提交两阶段**」「**引用计数保护缓存**」「**不可变产物支撑缓存共享**」「**版本内嵌排序键**」「**后台整理与主路径分离**」五个问题上同构，但实现哲学几乎相反——**LSM 顺序重写 vs B+ 树原地更新，跳表无锁读 vs latch 严格配对，插件式事务 vs 内核内 MVCC**。主核的优势在 **可观测性**（锁等待、页状态、`EXPLAIN` 风格执行路径），RocksDB 的优势在 **写入吞吐与参数可调性**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `db/write_batch.cc` | `WriteBatch` | 批量写表示与序号分配 |
| `db/memtable.h` | `MemTable` / `MemTableList` | active/immutable 内存表 |
| `memtable/skiplist.h` | `SkipList` | 无锁读的有序索引 |
| `db/log_format.h` | `RecordType` / `kBlockSize` | WAL 记录格式 |
| `db/log_writer.cc` | `Writer::AddRecord` | WAL 分片写入 |
| `db/log_reader.cc` | `Reader::ReadRecord` | WAL 重放与恢复模式 |
| `db/compaction/compaction_picker.h` | `CompactionPicker` | 压缩选层策略 |
| `db/compaction/compaction_iterator.cc` | `CompactionIterator` | MVCC 语义归并 |
| `db/compaction/compaction_job.cc` | `CompactionJob` | 压缩执行与输出 |
| `db/flush_job.cc` | `FlushJob` | immutable memtable 刷盘 |
| `table/block_based/block_builder.cc` | `BlockBuilder` | 数据块前缀压缩编码 |
| `table/block_based/filter_policy.cc` | `BloomFilterPolicy` | 过滤器策略与构造器 |
| `table/block_based/full_filter_block.cc` | `KeyMayMatch` | 块级剪枝 |
| `cache/lru_cache.cc` | `LRUCache` | 分片 LRU 缓存 |
| `cache/clock_cache.h` | `ClockCache` | 无锁 CLOCK 缓存 |
| `utilities/transactions/pessimistic_transaction.cc` | `PessimisticTransaction` | 悲观事务与锁 |

## 参考

- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [RocksDB Wiki](https://github.com/facebook/rocksdb/wiki)
- [RocksDB 官方文档：Basic Operations](https://github.com/facebook/rocksdb/wiki/Basic-Operations)
- [LSM-tree 原始论文（O'Neil et al.）](https://www.cs.umb.edu/~poneil/lsmtree.pdf)
- [LevelDB 设计文档](https://github.com/google/leveldb/blob/main/doc/index.md)

## 与主核 / AI 的关系

RocksDB 与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）是两种存储哲学的教科书对照：**LSM-tree 顺序重写 vs B+ 树原地更新**。

**其一，存储结构。** RocksDB 的 memtable 是 `InlineSkipList`（`memtable/skiplist.h`，节点永不删除、只增不改，写需外部锁、读完全无锁），SST 是不可变块文件；主核的 `index/btree.c` 是可原地修改的 B+ 树，`storage/pager.c` 用统一 buffer pool 管理所有页。**「追加写 + 后台重写」vs「随机更新 + 页内整理」是根本分野**。

**其二，空间回收。** RocksDB 用 `CompactionPicker` + `CompactionIterator` 在归并时按快照 stripe 裁剪版本；主核用 `txn/vacuum.c` + `storage/heap_compact.c` 清理死元组并配合 `freelist.c` 回收页。**Compaction 是「整文件重写」，VACUUM 是「页内整理」**——前者的写放大更高但 I/O 更顺序，后者更节省带宽但产生随机 I/O。

**其三，持久性。** RocksDB 的 WAL 是 32 KB 块 + 7 字节头 + Full/First/Middle/Last 分片（`db/log_format.h`、`db/log_writer.cc`），恢复时按 `WALRecoveryMode` 决定严格度；主核的 `wal/wal.c` + `wal/wal_hdr.c` 有显式头结构，`wal/wal_group.c` 做组提交，`wal/recovery.c` 按 checkpoint + LSN 重放。**主核的 WAL 结构更可读、组提交更可观测**。

**其四，缓存。** RocksDB 的 `cache/lru_cache.cc` 按字节 charge、分片加锁、`Lookup` 加引用 `Release` 减引用、析构放锁外；主核的 buffer pool 按页 pin/unpin，配合 `common/latch.c` 的强制成对锁与 `common/lockstat.c` 的等待统计。**RocksDB 的缓存更可插拔（LRU/CLOCK 可切换），主核的缓存更可观测**。

**其五，隔离性。** RocksDB 的事务在 `utilities/transactions/` 里，靠「私有 WriteBatch + 锁跟踪器 + 快照校验」模拟，可见性判断发生在 `TryLock` 之后；主核的 MVCC（`txn/mvcc.c`）是内核一等公民，用 `xmin/xmax` 与版本链在读取时判断可见性。**显式 xid（主核纪律「xid 必须显式传参，不得藏进共享对象」）比「对象地址当事务 ID」更利于日志、恢复与跨进程分析**。

**而有一处主核明显更强：「状态、来源与路径都可查询」。** 主核能回答类似 `pg_settings.source`（配置来源）、`pg_stat_activity.wait_event_type`（在等什么）、`EXPLAIN ANALYZE`（跑了哪些步骤花了多久）、`pg_locks`（锁谁持有谁等待）、`pg_index.indisvalid`（索引是否有效）的问题；RocksDB 的对应信息散落在 `Statistics`、`CompactionJobStats`、`PERF_COUNTER` 与内部 properties 里，**缺少统一的系统视图**——这正是 agent 运行时最需要的形态。

**对 agent 工程，这套机制给出 5 条直接启示：**

1. **「批级原子序号」**——agent 的多步工具调用要绑一个逻辑版本，而不是每步各自编号；否则快照与回滚无法定义。
2. **「失败退化为正确路径」**——缓存、索引、加速器等一切优化结构出错时必须回落到慢但正确的主路径；RocksDB 的 `KeyMayMatch` 在读取失败时 `return true` 是这条纪律的范本。
3. **「不可变产物支撑共享」**——block cache 之所以能无锁共享，是因为块写完后永不修改；agent 的缓存条目也应尽量不可变。
4. **「策略与执行分离」**——`CompactionPicker` 只选资源、`CompactionJob` 只做动作；agent 的调度器与执行器也应拆开，调度不做 I/O。
5. **「优化必须带指标与可查询状态」**——bloom 命中/未命中计数、缓存占用与 pin 量都要可见；agent 的每一步加速都要能回答「有没有效、为什么」。
- **v2 新增**：[`f01-write-batch-v2.md`](f01-write-batch-v2.md) —— RocksDB WriteBatch 的 12 字节头与变长 Op 记录
