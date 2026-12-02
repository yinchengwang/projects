---
project: qdrant
feature: wal
title: 分片预写日志与分段格式
page_type: feature
schema_version: 1
refs:
  - path: lib/wal/src/lib.rs
    symbols: [Wal, WalOptions]
  - path: lib/wal/src/segment.rs
    symbols: [SEGMENT_MAGIC, CRC_LEN]
  - path: lib/shard/src/wal.rs
    symbols: [SerdeWal, INCREASED_RETENTION_FACTOR]
---
## 一句话职责

用固定容量分段 + CRC32C + 8 字节对齐的追加日志，给每个 shard 提供可重放、可裁剪、崩溃安全的更新记录。

## 机制是什么

`lib/wal/` 是通用 WAL crate，`lib/shard/src/wal.rs`（606 行）在它上面加一层类型化包装。

**底层 `Wal`**（`lib.rs`，1297 行）由三部分组成：`open_segment: OpenSegment`（当前追加段）、`closed_segments: Vec<ClosedSegment>`（已关闭段）、`creator: SegmentCreatorV2`（预创建后续段）。`WalOptions` 三个参数：`segment_capacity`（默认 32 MiB）、`segment_queue_len`（预创建段数，让 append 不用等新段创建）、`retain_closed`（保留多少已关闭段，默认 1）。

**段文件格式**（`segment.rs`，1023 行）在 docstring 里以表格写明：

- 段头 8 字节：3 字节 magic `"wal"` + 1 字节版本 `u8` + 4 字节随机 CRC seed。docstring 解释 seed 的作用「if a segment file is reused for a new segment, the old entries will be ignored (since the CRC will not match)」；
- 条目：8 字节长度（u64）+ data + 0~7 字节填充（对齐到 8 字节）+ 4 字节 CRC（CRC32-C）。`HEADER_LEN = 8`、`CRC_LEN = 4`。

**`SerdeWal<R>`**（`shard/wal.rs`）在 `Wal` 上加 CBOR 序列化：每条记录先 `serde_cbor::to_vec`，再作为字节追加。`first_index` 记录逻辑起点，从 `first-index` 文件读取，值钳制在 `[wal.first_index(), wal.last_index()]`。常量 `INCREASED_RETENTION_FACTOR = 10` 用于「extend recoverable history and allow WAL shard transfers」——转移时把保留期放大 10 倍。

## 怎么实现的

**`Wal::with_options` 的恢复校验**是全页最严谨的部分：读目录里的段文件，把 closed segments 按 `start_index` 排序后逐段检查——若 `start_index < next_start_index` 报「overlapping segments」，若 `>` 报「missing segment(s) containing wal entries X to Y」，相等才累加 `segment.len()`。这保证重启后日志是**无缝且不重叠**的。

**open segments 的处理**针对一个具体故障模式：段关闭时 rename 但目录未 sync，重启后可能同时存在两个已写入的 open 段。代码把较早的那个 close 掉并把它当作 closed segment 加入列表，注释明确「This may happen because when a segment is closed it is renamed, but the directory is not sync'd, so the operation is not guaranteed to be durable」。

**平台锁差异**：非 Windows 直接 `File::open(dir)` 锁目录；Windows 用临时 `.wal` 代理文件（注释：目录不能像文件一样打开/加锁）。统一改用 `fs4::FileExt::try_lock`（直接 `flock(LOCK_EX | LOCK_NB)`）而非 `dir.try_lock()`，因为后者在 Android 等平台返回 `Unsupported`。

**`retire_open_segment`** 用 `creator.next()` 预取新段，`mem::swap` 交换当前段；若上一个 flush 线程还在跑，先 `join`，再对新 retired 段启动 `flush_async()`——把 flush 与写入流水线化。`pop_if` 删除空的 closed 段，避免无意义保留。

**`Segment::create` 的安全写法**：先写 `tmp-{name}` 临时文件，写入 magic/version/seed 并 `mmap.flush()` 后再 rename 到位；注释引用 `man 2 close` 说明 close 不保证数据落盘，所以手动 flush 头。容量向下对齐到 8 字节（`capacity & !7`），小于 `HEADER_LEN` 直接报错。

## 关键取舍

**源码事实：** `lib/wal/src/segment.rs`（1023 行）的段头是 8 字节（3 字节 magic `b"wal"` + `u8` 版本 + `u32` 随机 CRC seed），条目头 `HEADER_LEN = 8`、CRC `CRC_LEN = 4`，注释解释「old entries will be ignored (since the CRC will not match)」。`lib/wal/src/lib.rs`（1297 行）的 `WalOptions::default()` 用 32 MiB 段容量、`retain_closed = 1`；`with_options` 对 closed segments 做「overlapping / missing」双重校验。`lib/shard/src/wal.rs`（606 行）的 `INCREASED_RETENTION_FACTOR = 10` 注释是「extend recoverable history and allow WAL shard transfers」。

**架构推论：** 「段格式极简 + CRC + 对齐」是**把恢复逻辑做成可证明的**：固定长度头、随机 seed、CRC 让部分写入与文件复用都能被检测。

**架构推论：** 「预创建段队列」把**段创建延迟从写入关键路径移除**：append 永不等待文件创建，代价是启动时多占磁盘。

**架构推论：** 「closed segments 连续且不重叠校验」把**日志当成一个连续序号空间**：任何缺口在打开时就失败，而不是等到重放时才发现。

**架构推论：** 「转移时 10 倍保留」是**为慢速副本留重放窗口**：shard transfer 期间目标是异步追赶的，WAL 必须保得比平时久。

**而有一处主核明显更强：「WAL 的持久化状态要能查询」。** PG 有 `pg_stat_replication.flush_lsn` / `replay_lsn`、`pg_current_wal_lsn()`，能实时看到写入/刷盘/回放水位；qdrant 的 `first_index` / `max_persisted` 是内部字段，没有对等的 SQL 视图——**「日志到哪了、谁确认了」在主核里可查，在 qdrant 里靠日志与内部状态。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/wal/src/lib.rs` | `Wal` / `WalOptions` | 分段 WAL 主体（1297 行） |
| `lib/wal/src/lib.rs` | `OpenSegment` / `ClosedSegment` | 打开/关闭段状态 |
| `lib/wal/src/segment.rs` | `SEGMENT_MAGIC` / `CRC_LEN` | 段头 magic 与 CRC |
| `lib/shard/src/wal.rs` | `SerdeWal` | CBOR 类型化包装（606 行） |
| `lib/shard/src/wal.rs` | `INCREASED_RETENTION_FACTOR` | 转移期 10 倍保留 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [PostgreSQL WAL 文档](https://www.postgresql.org/docs/current/wal-internals.html)
- [CRC32-C 说明（Wikipedia）](https://en.wikipedia.org/wiki/Cyclic_redundancy_check)

## 与主核 / AI 的关系

WAL 对应主核的**预写日志与复制流**。

**分段追加 + CRC** 对应 PG 的 WAL segment（16 MiB 默认）与 page checksum：都是**把持久化单位切段并自带完整性校验**。

**`first_index` / ack 水位**对应 PG 的 `pg_stat_replication.write_lsn` / `flush_lsn` / `replay_lsn`——**日志的消费水位要可追踪**。qdrant 内部有，但无对外查询接口。

**`retain_closed` 与 `INCREASED_RETENTION_FACTOR`** 对应 PG 的 `wal_keep_size` 与 replication slot：为慢消费者保留历史，避免过早回收。

**`close` 不保证落盘而手动 flush** 对应 PG 的 `wal_level` 与 `synchronous_commit`：持久化语义必须显式，不能假设 API 名字的语义。

**「水位不可观测」的差距**对应 PG 的 `pg_current_wal_lsn()` / `pg_locks`——**主核把内部状态暴露成可查询视图，qdrant 没有。**

对 agent 工程最直接的价值有五条。其一，**「日志分段 + CRC」**——agent 的事件日志要有完整性校验与可管理的文件大小。其二，**「启动时校验连续性」**——agent 的持久化队列要在加载时发现缺口，别运行时崩。其三，**「预创建降低尾延迟」**——agent 的高频写入要预先分配资源。其四，**「为慢消费者延长保留」**——agent 的异步任务日志要有可配置保留窗口。其五，**「水位要可查询」**——agent 的日志消费进度要暴露成状态接口。
