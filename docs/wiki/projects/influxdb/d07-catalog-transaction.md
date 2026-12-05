---
project: influxdb
feature: catalog-transaction
title: 目录的乐观并发提交与二进制日志帧
page_type: feature
schema_version: 1
refs:
  - path: influxdb3_catalog/src/catalog/versions/v3/catalog.rs
    symbols: [Catalog, commit_transaction, CheckpointPolicy, Committed, shard_count]
  - path: influxdb3_catalog/src/catalog/versions/v3/transaction.rs
    symbols: [CatalogTransaction, Prompt, sequence_number]
  - path: influxdb3_catalog/src/catalog/versions/v3/events.rs
    symbols: [CatalogEvent, CatalogUpdate, CatalogSubscriptions]
  - path: influxdb3_catalog/src/format/header.rs
    symbols: [Header, is_snapshot, file_flags, SNAPSHOT]
  - path: influxdb3_catalog/src/format/record.rs
    symbols: [Record, RECORD_HEADER_SIZE, RecordFlags]
---
## 一句话职责

把数据库、表、列、token、缓存这些元数据变成一个「可重放的二进制日志 + 周期快照」，并用序列号比对做乐观并发控制——它是 InfluxDB 3 里唯一有事务语义的地方。

## 机制是什么

`influxdb3_catalog` 的 crate 文档开门见山：「The catalog is the metadata management system for InfluxDB 3. It maintains information about databases, tables, columns, nodes, tokens, and caching configurations.」持久化只用两种文件，文档把它们列得很清楚：

- **日志文件**记录增量：「Log files record incremental changes to the catalog state as operations are performed.」命名是 `{prefix}/catalogs/{sequence:020}.catalog`，结构是「Each log file contains an `OrderedCatalogBatch` with one or more operations」。
- **快照文件**记录全量：「Snapshots contain the complete catalog state at a specific sequence number, used for faster startup.」位置是 `{prefix}/_catalog_checkpoint`，注释说「Checkpoint Interval: Created every N log files (configurable)」。

版本管理用的是**10 字节版本标识**而不是文件内的版本号字段：文档写明「Each file type uses a 10-byte version identifier to enable backward-compatible migrations」，日志是 `idb3.001.l` / `idb3.002.l` / `idb3.003.l`，快照是 `idb3.001.s` 等。这套标识让 `serialize.rs` 的 `VersionedFileType` 能用 `VERSION_ID` 常量在「读进来先看头 10 字节」时分派到具体版本的转换链：`v1 file → deserialize → v1 types → convert to v2 → convert to v3 → in-memory catalog`。文档还给了加新版本的完整步骤（建版本模块、写 `impl From<v3::X> for v4::X`、改 `serialize.rs` 的 `match *version_id`），**版本演进被写成一份可执行的规程**。

二进制帧格式在 `format/` 下，`mod.rs` 的文档给了文件结构图：日志文件是「64 字节 Header + 若干 Record（16 字节头 + 变长数据）」，快照文件「Same payload shape as a log file — the header `SNAPSHOT` flag is the only difference」，记录按应用顺序排列。

`Header` 正好 64 字节，字段偏移在 `header.rs` 顶部表格里逐项列出：`0x00` 4 字节魔术串（`MAGIC = *b"IDB3"`）、`0x04` 4 字节 `format_version`（当前 `CURRENT_VERSION = 1`）、`0x08` 4 字节 `header_crc`（覆盖 `0x0C`–`0x3F`，常量 `CRC_START = 0x0C`）、`0x0C` 2 字节 `flags`、`0x0E` 2 字节保留、`0x10` 16 字节 `catalog_uuid`、`0x20` 8 字节 `sequence_number`、`0x28` 4 字节 `record_count`、`0x2C` 4 字节 `group_count`、`0x30` 8 字节 `payload_len`、`0x38` 4 字节 `payload_crc`、`0x3C` 4 字节保留。`file_flags` 模块只有两个常量：`NONE = 0`（「plain log file」）与 `SNAPSHOT = 1 << 0`（「File is a snapshot. If unset, file is a log.」），由 `is_snapshot()` 判定。

`group_count` 的注释藏着一段兼容史：「Snapshots prefix their record payload with a group index of `group_count` fixed-size entries — one per group in files written before influxdb_pro#4026, a single backward-compatibility entry in snapshots written since. The records that follow are in application order, so the reader skips the index. Logs set this to `0`.」**新快照仍然写一条兼容项**，只是读取端已经不需要它了——这是「读端宽松、写端保守」的典型做法。

`Record` 的头是 16 字节，`RECORD_HEADER_SIZE = 16` 还配了编译期断言 `const _: () = assert!(RECORD_HEADER_SIZE == 16);`。字段按 `record.rs` 的表格：`0x00` 2 字节 `id: RecordId`、`0x02` 2 字节 `flags: RecordFlags`、`0x04` 8 字节 `sequence`（「Catalog sequence when record was written」）、`0x0C` 4 字节 `length`。`RecordFlags` 的注释解释了默认值语义：「`NONE`：No flags set. Record is feature-gated (default).」——**默认是被 feature gate 拦住的**，要显式打标记才能跳过 gate。

事务的模型在 `transaction.rs` 的模块注释里说完了：「Multi-record catalog transactions committed atomically under optimistic concurrency. Callers `begin()` a transaction, push records into it, then `commit()`.」返回类型 `Prompt<T>` 只有 `Success(T)` 与 `Retry(())` 两态，注释强调「On `Prompt::Retry`, the caller rebuilds the transaction against the refreshed catalog state — records accumulated in a transaction may no longer be valid after another writer has advanced the catalog.」

## 怎么实现的

**提交路径。** `Catalog::commit(txn)` 只是 `commit_transaction(txn.finalize())` 的薄壳。`commit_transaction` 拆开 `CatalogTransaction { sequence_at_begin, records }`，空 records 直接 `Ok(Prompt::Success(sequence_at_begin))`——**空事务不产生日志文件**。否则进 `let mut permit = self.write_permit.lock().await`，立刻比对 `if *permit != sequence_at_begin { return Ok(Prompt::Retry(())) }`。这条判断是乐观并发的全部：不和就重来，不做自旋、不做排队。

通过后 `next_seq = permit.next()`，然后做一次 feature level 校验：`check_batch_against_committed(records, committed)` 失败时先 `catch_up_from(next_seq)` 追平日志，若追平后 `self.sequence_number() != before` 说明有人抢先了，把 permit 同步到最新并返回 `Retry`；序列号没变说明是本事务自身不合法，返回错误。注释称这与 `update` 路径的「catch-up-then-recheck」一致，差别只在「signal `Prompt::Retry` instead of looping」。

校验通过就 `serialize_log_file(catalog_uuid, next_seq.get(), records)` 并 `self.store.persist_log(next_seq, bytes)`。结果只有两种：`Success` 时在 `inner.write()` 里 `apply_records(...)` 把记录应用到内存状态，然后 `*permit = next_seq`；`AlreadyExists` 时 `catch_up_from(next_seq)` 再返回 `Retry`。**先持久化再改内存**的顺序在这里是硬约束，`Success` 分支里有一段 TODO 承认了它的脆弱：「a failure here leaves the catalog wedged — the log file is durable at `next_seq`, in-memory state is not, and every subsequent write hits AlreadyExists then re-fails the same apply during catch-up.」作者给出的方向是「Should poison/halt the catalog rather than surface as a per-call Internal error」，并附了 issue 链接。

提交成功后 `broadcast(events, "broadcast during transaction commit")` 把事件推给订阅者，再 `maybe_background_checkpoint(next_seq)`。

**checkpoint 的两条路。** `maybe_background_checkpoint` 是「节流」路径：先 `try_acquire_owned()` 抢 `checkpoint_slot`（拿不到说明已有 checkpoint 在跑，直接 `None`），再看 `seq_delta = persisted_seq - last.sequence` 与 `last.elapsed()`，两者**都**没超阈值就返回 `None`；再用 `inner.ordered_records.is_empty()` 排除空目录；最后 `tokio::spawn` 一个任务跑 `force_checkpoint(Some(permit))`，失败只 `warn!`（注释：「callers in production ignore the handle — the task warns internally on failure」）。

`force_checkpoint` 是「不节流」路径，doc comment 写得很长，核心是三条约束：一，它跳过节流（slot 获取与阈值检查），「meant for the rare cases (currently: just after a restore) where the caller has a correctness reason to force a snapshot」；二，**header 序列号与 record 体必须在同一把锁里一起读**（`let (catalog_uuid, snapshot_seq, records) = { let inner = self.inner.read(); (inner.catalog_uuid, inner.sequence_number(), inner.ordered_records.clone()) };`），doc comment 解释了原因：「stamping the snapshot with the older sequence while serializing the newer `ordered_records` would produce a checkpoint whose header undercounts its body. A cold-starting node would then replay the log at `header + 1` whose record is already present in the snapshot, failing the duplicate apply.」；三，**必须在持有 checkpoint slot 的情况下做读+写**，理由是「a background snapshot task spawned just before a restore — capturing an older sequence and pre-restore records — cannot land its `put` after this forced write and clobber the post-restore snapshot with a stale image」。

`CheckpointPolicy` 的默认值是 `log_interval: 100` 与 `time_interval: Duration::from_secs(3600)`，「EITHER threshold has elapsed」——**两个阈值取或**，任一满足就触发。

**追平路径。** `catch_up_from(from_seq)` 从给定序号开始循环 `self.store.load_log(seq).await?`，每读到一个文件就 `apply_catalog_file_with_preloading` 并 `broadcast(events, "broadcast during catch-up")`。若事件里出现 `CatalogEvent::CatalogFullyRestored`，立刻 `force_checkpoint(None)`，注释解释：「Force a fresh checkpoint so this node's snapshot reflects the restored state — peers cold-starting later can load the snapshot directly instead of replaying the restore log against backup paths that may have moved.」

注释还点明了这条循环的第二个职责：「Each applied file's events are broadcast to subscribers — the caches, processing engine, and deleter rely on this loop for updates that arrive via background poll, not via the local write path.」也就是说**订阅者看到的事件既有本地写入也有远端追平**，两条路共用同一个广播出口。

**订阅机制。** `events.rs` 里 `CatalogEvent` 是一个大枚举，覆盖 feature level 推进、库的创建/软删/硬删/保留期变更、表的创建/更新/软删/硬删等。`CATALOG_SUBSCRIPTION_BUFFER_SIZE = 1` 的注释解释了为什么队列深度只给 1：「invoke it serially per catalog file — at most one message is ever queued per subscriber. A depth of 1 matches that contract; if the apply path is parallelized, this can be increased to allow for orthogonal events to be queued for broadcast simultaneously.」

## 关键取舍

**源码事实：** crate 文档的「Log files record incremental changes」与「Snapshots contain the complete catalog state at a specific sequence number, used for faster startup」以及 v1→v3 转换链；`Header` 的 64 字节偏移表、`MAGIC = *b"IDB3"`、`CRC_START = 0x0C`；`file_flags::SNAPSHOT = 1 << 0` 与 `is_snapshot`；`group_count` 关于 influxdb_pro#4026 的兼容注释与「the reader skips the index」；`RECORD_HEADER_SIZE = 16` 的编译期断言；`RecordFlags::NONE` 的「Record is feature-gated (default)」；`commit_transaction` 的 `if *permit != sequence_at_begin` 与 `PersistCatalogResult::AlreadyExists => Retry`；那段承认「leaves the catalog wedged」的 TODO；`maybe_background_checkpoint` 的 `try_acquire_owned` 与「both thresholds not met → None」；`force_checkpoint` doc comment 里「header undercounts its body」与「cannot land its `put` after this forced write」；`CheckpointPolicy::default` 的 100 / 3600 秒；`catch_up_from` 的 `CatalogFullyRestored` 强制 checkpoint；`CATALOG_SUBSCRIPTION_BUFFER_SIZE = 1`。

**架构推论：**

- **乐观并发把「锁」缩到一次比对**：`write_permit` 是 `Mutex<CatalogSequenceNumber>`，只在提交瞬间持有，不与解析、序列化重叠。代价是冲突要重做整个事务。
- **「先持久化再改内存」是不可交换的顺序**：反过来会让读者看到还没落盘的状态，崩溃后回滚不掉。这段 TODO 承认了「落盘成功、应用失败」这个窗口没有正确处置——**承认未解决比假装已解决更有价值**。
- **checkpoint 的两条路是「节流的后台」与「不节制的强制」**：后者只在 correctness 必要时（restore 之后）使用，且必须与前者共享同一个 slot，否则会出现「旧快照覆盖新快照」。
- **版本标识在文件头 10 字节而不是头内字段**，让「读 10 字节就知道怎么解」成立，也让老文件永远可读——迁移成本被压到读端。

**而有一处主核明显更强：** 主核 `engine/db/src/catalog/catalog.c` 与 `catalog_write.c` 的目录变更走**带 latch 的两阶段写 + 系统表 MVCC 可见性**：目录项本身是系统表里的行，读者按 xid 判断可见性，因此「旧事务继续看老 schema、新事务看新 schema」是免费的。InfluxDB 3 的目录只有**单一当前视图**：`InnerCatalog` 在 `RwLock` 后面，`apply_records` 一执行，所有新读者立刻看到新 schema，没有「按事务隔离」的概念。好处是状态机简单、事件广播直接；坏处是长事务（比如一个正在跑的查询）必须自己持有 `Arc<DatabaseSchema>` 快照，否则中途 schema 变了会露馅——这也是 `QueryTable` 为什么把 `db_schema` 与 `table_def` 都存成 `Arc`。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `influxdb3_catalog/src/catalog/versions/v3/catalog.rs` | `Catalog` | 内存状态 + 写许可 + 对象存储后端 + 订阅者的组合根 |
| `influxdb3_catalog/src/catalog/versions/v3/catalog.rs` | `commit_transaction` | 序列号比对、持久化日志、应用记录、广播事件 |
| `influxdb3_catalog/src/catalog/versions/v3/catalog.rs` | `CheckpointPolicy` | 100 条日志或 3600 秒，任一满足即 checkpoint |
| `influxdb3_catalog/src/catalog/versions/v3/catalog.rs` | `Committed` | 提交结果：输出值 + 序列号 + 应用时间 |
| `influxdb3_catalog/src/catalog/versions/v3/catalog.rs` | `shard_count` | 每窗口的目标 compaction 分片数 |
| `influxdb3_catalog/src/catalog/versions/v3/transaction.rs` | `CatalogTransaction` | 起始序列号 + 待提交记录列表 |
| `influxdb3_catalog/src/catalog/versions/v3/transaction.rs` | `Prompt` | `Success(sequence)` / `Retry` 两态提交结果 |
| `influxdb3_catalog/src/catalog/versions/v3/transaction.rs` | `sequence_number` | 事务起草时看到的目录序列号 |
| `influxdb3_catalog/src/catalog/versions/v3/events.rs` | `CatalogEvent` | 覆盖库、表、token、缓存等变更的领域事件 |
| `influxdb3_catalog/src/catalog/versions/v3/events.rs` | `CatalogUpdate` | 一次提交产生的事件集合与序列号 |
| `influxdb3_catalog/src/catalog/versions/v3/events.rs` | `CatalogSubscriptions` | 订阅表，队列深度 1 |
| `influxdb3_catalog/src/format/header.rs` | `Header` | 64 字节文件头，含魔术串、CRC、UUID、序号、记录数 |
| `influxdb3_catalog/src/format/header.rs` | `file_flags` | `NONE` 与 `SNAPSHOT = 1 << 0` 两个标志位 |
| `influxdb3_catalog/src/format/header.rs` | `is_snapshot` | 由标志位判定日志还是快照 |
| `influxdb3_catalog/src/format/record.rs` | `Record` | 16 字节记录头 + 变长载荷 |
| `influxdb3_catalog/src/format/record.rs` | `RECORD_HEADER_SIZE` | 16，并配编译期断言 |
| `influxdb3_catalog/src/format/record.rs` | `RecordFlags` | 默认 feature-gated，需显式打标记才绕过 |

## 参考

- [InfluxDB 3 Core 源码仓库](https://github.com/influxdata/influxdb)
- [InfluxDB 3 Core 的 catalog 与内部原理文档](https://docs.influxdata.com/influxdb3/core/reference/internals/)
- [CRC32 校验的 IEEE 802.3 标准说明](https://reveng.sourceforge.io/crc-catalogue/17plus.htm)
- [Rust std 的 RwLock 文档](https://doc.rust-lang.org/std/sync/struct.RwLock.html)
- [InfluxDB 3 Core 的 token 与权限管理文档](https://docs.influxdata.com/influxdb3/core/admin/tokens/)

## 与主核 / AI 的关系

主核 `engine/db/src/catalog/` 的目录是**系统表里的一张 B 树**，InfluxDB 3 的目录是**对象存储上的一串二进制帧**。这个差别决定了事务、可见性与恢复三件事的不同做法。

**其一，目录是数据还是元数据。** 主核里目录行与用户行共用同一套页、同一套 MVCC、同一套 WAL；InfluxDB 3 里目录有自己的日志格式（`idb3.00x.l`）、自己的快照格式（`idb3.00x.s`）、自己的 checkpoint 策略。前者省掉一套机制但耦合更紧，后者可以独立演进格式与版本。

**其二，事务的隔离强度。** 主核的读者按 xid 判定可见性，因此「长事务看老 schema」是自然的；InfluxDB 3 只有一份 `InnerCatalog`，`apply_records` 之后所有新读者立刻看到新状态。这意味着**InfluxDB 3 的查询必须在开始时就把 `Arc<DatabaseSchema>` 与 `Arc<TableDefinition>` 抓在手里**，否则中途 schema 变更会导致计划与数据不匹配。

**其三，冲突处置。** 主核用锁与回滚；InfluxDB 3 用序列号比对 + 让调用方重做。前者的代价是等待，后者的代价是重算。对「小事务、低频冲突」的元数据写入来说，后者更划算。

**其四，checkpoint 的可见性。** 主核的检查点与 WAL LSN 绑定，回滚点明确；InfluxDB 3 的 `force_checkpoint` 要在「读 header 序列号」与「写快照」之间独占一个 slot，否则旧快照会覆盖新快照。这是因为对象存储的 PUT 没有「版本比较」语义——同一路径后写者胜。这一条在自研内核里由页锁天然保证，在对象存储上必须显式建模。

对 agent 工程的启示：**一，把「先持久化再改内存」写成不可交换的纪律**，并诚实标注它在哪一步会卡住（那段 TODO 就是范本）。**二，乐观并发的判定条件要只有一条**，`if *permit != sequence_at_begin` 一行代码比任何锁协议都好审查。**三，快照的 header 与 body 必须在同一把锁里取**，这类「元数据与内容必须同时快照」的约束在任何存储系统里都会出现。**四，节流与强制要共享同一个并发闸门**，否则「后台慢任务覆盖前台强制任务」就是必然。**五，留下兼容写路径**，`group_count` 写一条兼容项而读端直接跳过的做法，让格式可以只前进不回头。
