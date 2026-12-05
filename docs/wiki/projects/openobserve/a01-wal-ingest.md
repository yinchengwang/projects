---
project: openobserve
feature: wal-ingest
title: 列式写入、WAL 与 memtable 轮转
page_type: feature
schema_version: 1
refs:
  - path: src/ingester/src/writer.rs
    symbols: [Writer, WriterKey, WRITERS, should_rotate, freeze_memtable]
  - path: src/wal/src/writer.rs
    symbols: [Writer, HasherWrapper]
  - path: src/wal/src/lib.rs
    symbols: [FILE_TYPE_IDENTIFIER, ENTRY_HEADER_LEN, build_file_path]
  - path: src/ingester/src/memtable.rs
    symbols: [MemTable, MEMTABLE_ID_COUNTER]
  - path: src/ingester/src/entry.rs
    symbols: [Entry, RecordBatchEntry, ENTRY_ARROW_FORMAT_MARKER]
  - path: src/ingester/src/immutable.rs
    symbols: [Immutable, IMMUTABLES]
  - path: src/core/src/ingestion/columnar.rs
    symbols: [ColumnarBuckets, ColumnKind, ColumnBuilder, BUILDER_START_ROWS]
---
## 一句话职责

这条机制负责把一次 HTTP/gRPC 写入请求变成**两份东西**：一份追加进本地 WAL 文件的字节流（崩溃后能重放），一份驻留在内存 memtable 里的 Arrow 列数据（查询能立刻读到）。它到「冻结成 `Immutable`」为止，不负责把 `Immutable` 写成 Parquet（那是 `a02-parquet-persist`），也不负责合并文件与保留期清理（那是 B 组）。它要回答的问题是：**这个 org 的这个 stream 的这批行，应该进哪个 writer、以什么字节形态进 WAL、什么时候必须换一个新 memtable。**

## 机制是什么

`ingester` crate 的结构是三层：`WRITERS` → `Writer` → `MemTable` → `Stream` → `Partition`。

`WRITERS` 是一个 `Vec<RwMap<WriterKey, Arc<Writer>>>`，长度等于 `cfg.memory.memtable.bucket_num + MEM_TABLE_INDIVIDUAL_STREAMS.len()`。前一段是普通的哈希桶，后一段是给少数「必须独占 memtable」的 stream 预留的固定槽位。`get_table_idx` 决定一个 stream 落进哪个桶：如果 `feature_shared_memtable_enabled` 打开，就用 `format!("{org_id}_{stream_name}")` 做 `key_sum64` 再对桶数取模（同一个 stream 在所有 HTTP worker 线程上共享一个 memtable）；否则用 `format!("{thread_id}_{stream_name}")` 取模（每个线程各写各的）。`WriterKey` 只有 `org_id` 与 `stream_type` 两个字段，而且在共享 memtable 模式下 `org_id` 会被替换成 `shared_org_{bucket_idx}`——**桶号本身就是身份**，所以一个 `Writer` 可能同时承载多个租户的行，行里自带的 `org_id` 才是真身份。

`Writer` 本体是五个字段：`idx`（桶号）、`key`、`wal: Arc<RwLock<WalWriter>>`、`memtable: Arc<RwLock<MemTable>>`、`next_seq`（用来生成 WAL 文件名）、`created_at`（用来判超龄轮转）、`write_queue`（`mpsc::Sender<(WriterSignal, ProcessedBatch, bool)>`）。构造 `Writer::new` 时就立刻开一个 `.wal` 文件、建一个空 `MemTable`、起一个 `consume_loop` 消费任务；消费任务挂在 `infra::runtime::WAL_RUNTIME` 上（若配置了）而不是默认 tokio runtime。

`MemTable` 用 `MEMTABLE_ID_COUNTER`（以 `now_micros` 为初值的 `AtomicU64`）取全局唯一 id，内部是 `HashMap<Arc<str>, Stream>`，键是 `orgId/streamName`。`Stream` 再往下是 `BTreeMap<Arc<str>, Partition>`，键是 `schema_key`（`Schema::hash_key()`），并额外维护 `min_ts`/`max_ts`。`time_range()` 在 `min_ts == 0` 时返回 `None`——源码注释写得很清楚：`0 until a batch with a timestamp is written`，即「没有带时间戳的批之前，这个 stream 没有时间范围」。

WAL 侧是一个独立 crate（`wal`），只认字节不认语义。文件格式常量：`FILE_TYPE_IDENTIFIER` 是 13 字节的 `OPENOBSERVEV2`（无头版本），`OPENOBSERVEV3` 同长但表示后面跟一个 4 字节头长度 + 头内容；`ENTRY_HEADER_LEN = 8` 是每条 entry 的定长头（4 字节 crc32 + 4 字节压缩后长度）；`build_file_path` 把路径拼成 `root/org_id/stream_type/id.wal`。`Entry` 是写进 WAL 的最小单位，`into_bytes_arrow` 会在 Arrow IPC 字节前打一个 `ENTRY_ARROW_FORMAT_MARKER`（`0xFFFF`）来与老的 JSON 形态区分——**同一个 WAL 文件里可以共存两种编码**，读侧靠这个标记分派。

## 怎么实现的

**写入路径被切成「预处理」与「纯 IO」两段。** `Writer::write_batch` 先调 `preprocess_batch`，后者做四件事：对每个 entry 跑 `normalize_data_size()`（源码注释：`data_size == 0 is treated as an empty entry downstream`）；用 `entry.into_batch(...)` 批量转成 `RecordBatch`；用 `entry.into_bytes_arrow(&batch.data)` 把同一个 batch 序列化成 Arrow IPC 字节（注释明确说这样比序列化回 JSON 省一次转换）；最后把 `entry.data` 与 `entry.batch` 用 `std::mem::take` 清空，避免 JSON 与 Arrow 两份数据同时驻留。算出的 `entries_wal_size` 与 `entries_arrow_size` 分别对应 WAL 增长量与 memtable 增长量——**两个阈值用两个计量单位**，因为压缩后的 WAL 字节和 Arrow 内存占用根本不是一回事。

**队列有两条语义。** 默认 `write_queue.send(...)` 是背压等待；`wal_write_queue_full_reject` 打开时改成 `try_send`，满了直接返回 `Error::WalError { source: wal::Error::WriteQueueFull }`。还有一条旁路：`write_batch_synced` 完全跳过队列直接 `consume_processed(batch, true)`，这样调用方拿到 ack 时 WAL 已经 flush（`fsync` 打开时还 sync 过）。源码注释写明这是给「调用方要把 ack 当作抗进程被杀」的场景用的，即**同步写与异步写是两条不同的耐久承诺**，不是同一个函数的参数。

**轮转判定是双阈值 + 一次重查。** `should_rotate` 等于 `check_wal_threshold(...) || check_mem_threshold(...)`。前者看三件事：压缩后大小、未压缩大小是否超过 `limit.max_file_size_on_disk`，以及 `created_at + limit.max_file_retention_time` 是否已过期（就算文件很小，太老也要换）；条件是 `compressed_size > FILE_TYPE_IDENTIFIER_LEN`，即空文件不轮转。后者看 `limit.max_file_size_in_memory`，条件同样是 `json_size > 0`。`rotate()` 的流程是先拿读锁看一眼、再拿写锁复查一次——源码注释解释了为什么复查必须用同一套阈值：**否则 memtable 触发的轮转会被二次检查丢掉**。

**冻结顺序是有意为之的。** `rotate_locked` 先建新 `.wal`、`sync` 旧 WAL、`mem::replace` 换掉写句柄、drop 掉 WAL 锁，然后 `freeze_memtable(old_wal.path())`：拿 memtable 写锁、`mem::replace` 出新 `MemTable`、包成 `Arc<Immutable>`，然后**在仍持有 memtable 锁的情况下**插入 `IMMUTABLES`。源码注释直接写了理由：`the memtable lock is held across the insert so no reader sees the rows in neither place`。也就是说，读侧要么在旧 memtable 里看到这些行，要么在 `IMMUTABLES` 里看到，不存在两头都看不到的窗口。`writer.rs` 的测试 `test_rotate_publishes_immutable_before_new_memtable` 就是专门锁这条不变量的：它在轮转过程中反复 `try_read` memtable，一旦读到新 memtable 而旧 WAL 还不在 `IMMUTABLES` 里就 panic。

**WAL 的字节格式是「crc + 快照压缩帧」。** `wal::Writer::write` 先把 8 字节头位置写成 0 占位，再 `snap::write::FrameEncoder::new(HasherWrapper::new(&mut self.buffer))`——`HasherWrapper` 是个 `Write` 装饰器，边写边算 crc32；写完回填 `checksum`（u32 大端）与 `compressed_len`（u32 大端）。缓冲区复用：每次 write 先 `clear()` 再 `shrink_to(SOFT_MAX_BUFFER_LEN)`（128KB），源码注释说这样偶发的大 batch 把 buffer 撑大之后会被收回来。`sync()` 在 `synced` 为真时直接返回，否则 `flush` + `sync_data`（`common.wal_fsync_disabled` 打开时跳过 `sync_data`）——**fsync 是一次显式决策，不是一个默认动作**。

**列式构建走 Arrow builder，不做中间 JSON。** `core::ingestion::columnar` 的 `ColumnarBuckets` 把一次请求的行直接追加进 `ColumnBuilder`（`Utf8`/`LargeUtf8`/`Boolean`/`Int64`/`UInt64`/`Float64` 六种，`ColumnKind::of` 把 Arrow `DataType` 映射过来）。`BUILDER_START_ROWS = 16` 是初始容量下限；`ColumnBuilder::new` 里字符串 builder 用 `with_capacity(rows, rows * 16)` 预留值区。关键细节：`ColumnarBucket` 的 `builders` 是 `Vec<Option<Box<ColumnBuilder>>>`，**稀疏列只在真的出现值时才创建 builder**，`filled[col]` 记录该列已填到第几行，`column()` 时用 `append_nulls(rows - filled[col])` 把空缺补成 null；`finish_column` 对从未创建过的列直接 `new_null_array(data_type, rows)`。源码注释解释了 `Box` 的理由：`a block freed on the writing thread keeps mimalloc reusing pages the memtable frees`——这是把分配器行为写进类型选择的一处痕迹。

## 关键取舍

**源码事实：** `WRITERS` 的桶数由 `bucket_num + MEM_TABLE_INDIVIDUAL_STREAMS.len()` 决定，共享 memtable 模式下 `WriterKey` 的 `org_id` 会被改写成 `shared_org_{bucket_idx}`；`preprocess_batch` 在转完 Arrow 之后用 `std::mem::take` 清掉 `entry.data` 与 `entry.batch`；`should_rotate` 在 `rotate()` 里被调用两次且两次必须同阈值；`freeze_memtable` 在持有 memtable 写锁时插入 `IMMUTABLES`，注释是 `no reader sees the rows in neither place`；WAL 每条 entry 固定 8 字节头（`ENTRY_HEADER_LEN`），压缩用 snappy 帧、crc32 覆盖头与载荷；`Entry` 用 `ENTRY_ARROW_FORMAT_MARKER = 0xFFFF` 标记 Arrow IPC；`BUILDER_START_ROWS = 16`，字符串值区按 `rows * 16` 预留；WAL buffer 软上限 `SOFT_MAX_BUFFER_LEN = 128KB`。

**架构推论：**
- **WAL 是「按 org + stream_type 分文件」而不是「按 stream 分文件」。** 一个 `.wal` 里混着同一 org 下同类型的所有 stream，这换来了文件数可控（否则百万级 stream 就是百万个文件），代价是重放时必须把整份文件读进来再按行分流。`WriterKey` 只有 `org_id` 与 `stream_type` 正是这个取舍的签名。
- **memtable 的身份是桶号，不是租户。** 共享模式下多个租户的行挤在同一个 `MemTable` 的同一个 `HashMap` 里，只为省内存分配与 WAL 文件数。这让「一个租户的写入把内存撑爆」会波及同桶的其它租户——隔离性在这里被显式让给了密度。
- **Arrow IPC 作为 WAL 载荷，是把「编码一次」当成第一优先级。** 如果 WAL 存 JSON、memtable 存 Arrow，同一批数据要经历两次转换；现在 WAL 与 memtable 共用同一个 `RecordBatch`，只多一次序列化。代价是 WAL 文件不再可读（要读必须走 `wal-reader` 工具），排查问题只能靠专门工具而不是 `grep`。
- **轮转的「超龄」条件让写入量小的租户也能落盘。** 只看大小的话，一个每天写 100 行的 stream 的 memtable 可能永远不轮转、永远不落盘、永远占着内存；`max_file_retention_time` 把时间也变成阈值，代价是产生大量小文件（这正是 B 组 compaction 存在的理由）。
- **同步写是一条独立路径而不是一个开关。** `write_batch_synced` 绕队列直接写，意味着它不享受批量合并的好处；但正因如此它才能承诺「返回即可抗进程被杀」。把两种耐久承诺做成两条路径，比在一个函数里塞 `fsync: bool` 参数更难写错。

**而有一处主核明显更强：** 主核 `engine/db/` 的 WAL 是**语义完整的事务日志**：`wal.h` 里定义了 28 字节记录头（`lsn` / `prev_lsn` / `xid` / `type` / `page_id` / `slot` / `blen` / `alen` / `slot_off`）+ before/after 双镜像 + 覆盖头与载荷的 crc32，记录类型覆盖 `WAL_BEGIN` / `WAL_COMMIT` / `WAL_ABORT` / `WAL_INSERT` / `WAL_UPDATE` / `WAL_PAGEINIT` / `WAL_CHECKPOINT` / `WAL_ABORT_DONE`，恢复阶段能靠 `prev_lsn` 走 undo 链把未提交事务精确回滚，还能靠 `WAL_ABORT_DONE` 判定「哪些前像可以跟着日志一起扔」。OpenObserve 的 WAL entry 只有 crc + 长度 + 载荷，没有事务边界、没有 undo、没有页槽定位——它保证的是「这批行没丢」，不保证「这批行要么全在要么全不在」。对日志类数据这够用（丢几行日志远不如丢一笔转账严重），但**主核这条路径能在一次崩溃后算出「哪条记录属于未提交事务、该撤到哪个 slot」**，OpenObserve 做不到，也不打算做。

## 源码落点

- `src/ingester/src/writer.rs` —— `WRITERS` 桶数组与 `get_table_idx`/`stream_bucket_indices` 的桶映射、`Writer` 的五个字段与 `Writer::new` 的建文件+起消费任务、`preprocess_batch` 的双尺寸计算与 `mem::take`、`write_batch`/`write_batch_synced` 的两条耐久路径、`should_rotate` 的双阈值、`rotate_locked` 与 `freeze_memtable` 的锁顺序、`check_memtable_size` 与 `check_disk_circuit_breaker`、`WriterKey` 的共享改写与 `new_replay`。
- `src/wal/src/writer.rs` —— `Writer` 的 `path`/`f`/`bytes_written`/`uncompressed_bytes_written`/`buffer`/`synced` 六字段、`new` 的文件头写入与 `set_len` 预分配、`write` 的 snappy 帧 + crc32 回填、`sync` 的 `wal_fsync_disabled` 分支、`serialize_header` 的 key/value 长度前缀格式、`HasherWrapper` 的边写边算 crc。
- `src/wal/src/reader.rs` —— `Reader::from_path` 的标识符校验与头部跳过、`ReadFrom::{Beginning, End, Checkpoint}` 三种起点、`_read_entry` 的 `expected_checksum == 0` 结束判定、`CrcReader` 的读侧校验。
- `src/wal/src/lib.rs` —— `FILE_TYPE_IDENTIFIER`（`OPENOBSERVEV2`）与 `FILE_TYPE_IDENTIFIER_WITH_HEADER`（`OPENOBSERVEV3`）、`ENTRY_HEADER_LEN`、`SOFT_MAX_BUFFER_LEN`、`WAL_FILE_HEADER_LEN`、`build_file_path`。
- `src/ingester/src/memtable.rs` —— `MemTable` 的 id/streams/双字节计数、`MEMTABLE_ID_COUNTER`、`Size` 的两个返回值、`MemorySize` 实现。
- `src/ingester/src/stream.rs` —— `Stream` 的 `partitions`（按 `schema_key`）与 `min_ts`/`max_ts`、`time_range()` 的 `min_ts > 0` 条件、`write` 里 schema 大小只在新分区计一次。
- `src/ingester/src/entry.rs` —— `Entry` 与 `RecordBatchEntry`、`ENTRY_ARROW_FORMAT_MARKER`、`into_bytes_arrow`、`into_batch`、`PersistStat`。
- `src/ingester/src/immutable.rs` —— `Immutable` 的 id/key/memtable 三字段、`IMMUTABLES` 全局表、`persist` 与 `check_persist_done`。
- `src/core/src/ingestion/columnar.rs` —— `ColumnarBuckets` 的桶哈希与 `into_entries`、`ColumnarBucket` 的懒创建 builder 与 `filled` 补 null、`ColumnKind`/`ColumnBuilder` 的六种类型、`BUILDER_START_ROWS`。

未建页但相关：`src/core/src/logs/ingest.rs`（`prepare_record` 的 flatten + timestamp 求解，写入前的唯一拒绝点）、`src/ingester/src/memory_breaker.rs`（`check_memory_circuit_breaker`）。

## 参考

- [OpenObserve 官方文档：架构与数据流](https://openobserve.ai/docs/)
- [OpenObserve GitHub 仓库](https://github.com/openobserve/openobserve)
- [Apache Arrow IPC 格式规范](https://arrow.apache.org/docs/format/Columnar.html)
- [Snappy 压缩格式](https://github.com/google/snappy)

## 与主核 / AI 的关系

主核 `engine/db/` 的写入是「一个函数里从 `latch_lock()` 到 `wal_append` 再到返回」，OpenObserve 的写入是「HTTP handler → `ColumnarBuckets` → `write_queue` → `consume_loop` → WAL 锁 → memtable 锁」。两条路径的对照给 agent 五条工程启示：

1. **耐久承诺必须是显式的两条路径，不能是一个布尔参数。** `write_batch` 与 `write_batch_synced` 的差别是「过不过队列、等不等 fsync」，两者对调用方的语义完全不同。主核的 `db_insert` 若将来要加「异步提交」，正确做法是新增 `db_insert_async`，而不是给 `db_insert` 加一个 `bool wait`——因为调用方会忘记这个参数的存在，而忘记耐久承诺是致命的。
2. **阈值判定函数必须能被打两次而结果一致。** `should_rotate` 的注释专门警告：两次调用若查不同阈值，memtable 触发的轮转会被复查丢掉。主核的 `heap_compact` 与 `freelist` 若也有「先看后锁再看」的模式，判定函数必须是纯的、只依赖入参与当前状态。
3. **冻结时的可见性要用锁顺序表达，不能靠注释约定。** `freeze_memtable` 在持 memtable 写锁时插 `IMMUTABLES`，把「读侧不会两头都看不到」变成结构性保证，并配了一个反复 `try_read` 的测试。主核的 xid 显式传参与 `latch_lock()/latch_unlock()` 成对是同一类纪律：**关键不变量要有可执行的检查，不能只有一句注释**。
4. **编码一次、复用两次。** `preprocess_batch` 让 WAL 与 memtable 共用同一个 `RecordBatch`，再用 `mem::take` 把原 JSON 立刻释放。这个模式值得抄进主核的「值编码」路径：`value_record.c` 若同时要写 page 与写 WAL，就应该先拿到一份规范化编码再分发，而不是各写一遍。
5. **稀疏列要用「懒创建 + 补 null」，不要预分配全列。** `ColumnarBucket` 的 `Vec<Option<Box<ColumnBuilder>>>` + `filled` 让宽表（几百列、每行只填几列）不至于每行都创建几百个 builder。主核的 JSON 溢出路径（`db_json_ovf.c`）在列数不定的场景下会遇到同类问题：**别为可能不存在的字段准备容器。**
