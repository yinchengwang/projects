---
project: greptimedb
feature: wal-memtable
title: 预写日志与写缓冲
page_type: feature
schema_version: 1
refs:
  - path: src/mito2/src/wal.rs
    symbols: [Wal, WalWriter, DurabilityBarrier]
  - path: src/mito2/src/memtable.rs
    symbols: [Memtable, MemtableRef, AllocTracker]
  - path: src/mito2/src/memtable/time_series.rs
    symbols: [TimeSeriesMemtable, Series]
  - path: src/mito2/src/wal/entry_distributor.rs
    symbols: [build_wal_entry_distributor_and_receivers]
---
## 一句话职责

`Wal` 与 `Memtable` 是 GreptimeDB 写入路径的两级缓冲：`Wal` 负责「先落一份可回放的日志，再让数据变得可见」，`Memtable` 负责「把已落日志的行按主键聚成可查询的内存结构」。两者的分工在 `Wal` 的文档注释里只有一句 `Write ahead log of the engine.`，在 `Memtable` 的注释里是 `In memory write buffer.`——一个管崩溃恢复，一个管读一致性。它们都不负责把内存刷成 SST（那是 `flush.rs` 与 `access_layer.rs`），也不负责挑选压缩文件（那是 `compaction/`）。

## 机制是什么

**`Wal<S>` 是「一个引擎共享一个 log store」的薄壳。** 它的字段只有两个：`store: Arc<S>`（底层 log store，`S: LogStore`）与 `flush_candidates: Arc<Mutex<FlushCandidates>>`。文档注释明确写着 `All regions in the engine shares the same WAL instance.` —— 即 WAL 不是 per-region 的资源，而是引擎级的。`flush_candidates` 的角色由注释给出：它是**一份共享的压力快照**，`subscribe_flush_candidates()` 返回 `watch::Receiver<Arc<[RegionId]>>`，注释强调「通知只是建议 worker 去检查自己 region 的当前状态，从不等待 flush」；`refresh_flush_candidates(now, interval)` 则「对所有 worker 每区间最多刷新并发布一次」候选集合，数据来自 `store.flush_candidates()`。

**`WalWriter<S>` 是批量写的累加器。** 字段是 `store`、`entries: Vec<Entry>`、`providers: HashMap<RegionId, Provider>`、`encoder: WalEntryEncoder`。`add_entry(region_id, entry_id, wal_entry, provider)` 做三件事：把 provider 记进 `providers`（`or_insert_with`，同 region 只记第一次）、用 `encoder.encode_to_vec(wal_entry)` 编码、调 `store.entry(data, entry_id, region_id, provider)` 造出 `Entry` 并 push。`write_to_wal()` 则 `mem::take` 走整批 entries 再 `store.append_batch(entries)` —— 即**一个 batch 一次 append**，而不是一条 entry 一次。

**`DurabilityBarrier` 是「等日志真持久」的显式闸门。** 它把一个 `Fn(EntryId) -> BoxFuture<Result<()>>` 包成带 `wait(entry_id)` 方法的结构。它的注释解释了两个必须等待的场景：flush 在把 entry id 记成「已 flush」写进 manifest 之前要等（否则「log store 在 entries 持久前就 ack」会给出一批崩溃后会丢的 entry id，而 manifest 记下这个水位就会跳过重启后被重新分配的 entries）；从远程 WAL catchup 在重放之前也要等（这样本节点已 ack 的 entries 在重放读 WAL 前就是持久的）。

**`Memtable` 是一个「只写、冻结、给 range」的 trait。** 必需方法包括 `id()`、`write(&KeyValues)`、`write_one(KeyValue)`、`write_bulk(BulkPart)`、`ranges(projection, options) -> MemtableRanges`、`is_empty()`、`freeze()`、`stats()`、`min_sequence()`、`fork(id, metadata)`，另有一个带默认空实现的 `compact(for_flush)`。`fork` 的文档约束很硬：「A region must freeze the memtable before invoking this method」。

**`TimeSeriesMemtable` 是默认实现。** 字段是 `region_metadata`、`row_codec: Arc<DensePrimaryKeyCodec>`、`series_set: SeriesSet`、`alloc_tracker: AllocTracker`、`max_timestamp` / `min_timestamp` / `max_sequence` / `min_sequence` 四个原子、`dedup: bool`、`merge_mode: MergeMode`、`num_rows: AtomicUsize`。类注释一句话点出结构：`Memtable implementation that groups rows by their primary key.` —— **按主键分组**，组就是 `Series`。

## 怎么实现的

**`AllocTracker` 是写缓冲的内存记账器。** 字段是 `write_buffer_manager: Option<WriteBufferManagerRef>`、`bytes_allocated: AtomicUsize`、`is_done_allocating: AtomicBool`，以及一个 `release: std::sync::Mutex<()>`。最后那个锁的注释写得极细：它「把 `done_allocating` 与计费、释放串行化，三者共同决定有多少已分配内存算作 write buffer 的可变内存」。`MemtableStats` 一侧还单独暴露 `num_rows()`、`num_ranges()`、`max_sequence()`、`series_count()` 四个读数。

**`MemtableRanges` 是 range 的容器，只有一条 range 时才能建迭代器。** `ranges: BTreeMap<usize, MemtableRange>`，`num_rows()` / `series_count()` 是逐 range 求和，`max_sequence()` 是逐 range 取 max 后 `unwrap_or(0)`。它的 `IterBuilder::build` 里有一句 `ensure!(self.ranges.len() == 1, ...)` —— 多于一条 range 直接报 `UnsupportedOperation`，错误信息是 `Building an iterator from MemtableRanges expects 1 range`。

**WAL 重放会被分发到多个 region 的接收端。** `build_wal_entry_distributor_and_receivers(provider, raw_wal_reader, region_ids, buffer_size)` 为每个 region 建一对 `mpsc::channel(buffer_size)` 与一个 `oneshot::channel`，返回 `WalEntryDistributor` 与一组 `WalEntryReceiver`。默认缓冲常量是 `DEFAULT_ENTRY_RECEIVER_BUFFER_SIZE = 2048`。这里有一段极重要的文档注释：**「确保同一线程里 `receiver.read` 在 `distributor.distribute` 之前被调用」**，因为 `read()` 才通过 `oneshot` 把 `start_id` 交给 distributor，顺序反了会死锁。distributor 侧分发时用 `entry_id >= *start_id` 过滤并 `send(entry)`，找不到订阅者就打一条 `Subscriber not found` 的 debug 日志。

**读流会丢弃不完整的 entry。** `WalEntryReceiver::read` 里 `if entry.is_complete() { yield decode_raw_entry(entry) } else { warn!("Ignoring incomplete entry") }` —— 半截 entry 不报错、只告警并跳过，这是「宁可少一帧也别让整个重放失败」的选择。

## 关键取舍

**源码事实：** `Wal` 只有 `store` 与 `flush_candidates` 两个字段，注释写明「所有 region 共享同一个 WAL 实例」；`WalWriter::add_entry` 用 `provider.or_insert_with(...)` 保证同 region 只记一次 provider，`write_to_wal` 用 `mem::take` 走整批；`DurabilityBarrier` 的注释把「flush 记水位前要等」与「catchup 重放前要等」两处写成了硬需求；`MemtableRanges::build` 用 `ensure!(ranges.len() == 1)` 直接拒绝多 range；`entry_distributor` 的文档注释专门警示「`read` 必须先于 `distribute`，否则死锁」。

**架构推论：**
- **WAL 做成引擎级共享，而不是 per-region。** 好处是所有 region 的写入能合成一次 `append_batch`，坏处是**必须处理「共享日志流里只挑自己要的条目」**——这正是 `WalEntryDistributor` 存在的全部理由：它按 `region_id` 把一条物理日志流拆成多条逻辑流，并用 `entry_id >= start_id` 做跳过。这是「写出高效、读回复杂」的典型权衡。
- **持久性是显式闸门，而不是隐式假设。** `DurabilityBarrier` 把「log store 是否真的持久」变成一个可以在调用点等待的对象，而不是假设 `append_batch` 返回就持久。这个设计承认了一件事：**不同 log store 后端的持久语义不一样**（Kafka 有 ack 语义差异、对象存储有最终一致），所以必须在用到水位的地方等一次。
- **内存记账与内存分配分开。** `AllocTracker` 的 `release: Mutex<()>` 把「完成分配」与「计费/释放」串行化，说明这里存在一个真实的三方竞态：memtable 还在写、flush 已经开始、write buffer manager 正在算账。用一把小锁把三者对齐，比让三者各自用原子量试探要正确得多。
- **`MemtableRanges` 只允许一条 range 建迭代器，是刻意的能力收窄。** 多 range 交给 `MemtableRanges` 的调用方（`TimePartitions`）自己合并，避免在 trait 层做「跨 range 归并排序」这种语义模糊的操作。
- **不完整的 WAL entry 只告警不失败。** 这会让重放结果「少一段」但整体可用，与「整批回放失败导致 region 打不开」相比是更保守的选择。

**而有一处主核明显更强：** 主核 `engine/db/` 的 WAL 是**显式 LSN + 显式 `db_wal_write`/`db_wal_replay` 成对接口**，日志记录格式、写盘时机（`fsync` 点）、以及 redo 的幂等边界都写在一个文件里，agent 改一处就能顺着往下推。mito2 的 WAL 语义分散在三个地方：`store-api/src/logstore.rs` 的 `LogStore` trait 定义能力边界、`common/wal/src/config/` 下三种后端（`object_store`、`raft_engine`、`kafka`）各自实现持久语义、`mito2/src/wal/` 里再做一层分发与水位记账。**「什么时候算持久」这个问题在 GreptimeDB 里没有单一答案**，取决于配了哪个 log store——这对 agent 是高风险点：读 `mito2` 的代码会以为 `append_batch` 返回即持久，而真正的保证在 `DurabilityBarrier` 的调用点上。主核的 MVCC 与 WAL 是同一套 xid 串起来的，不存在这种「持久性取决于后端」的分叉。

## 源码落点

- `src/mito2/src/wal.rs` —— `Wal` / `WalWriter` / `DurabilityBarrier` 三者定义、`release_entries` / `obsolete_all` 的清理路径、`add_entry` 的三步与 `write_to_wal` 的 `mem::take`。
- `src/mito2/src/wal/entry_distributor.rs` —— `build_wal_entry_distributor_and_receivers`、`DEFAULT_ENTRY_RECEIVER_BUFFER_SIZE = 2048`、`WalEntryReceiver::read` 的 oneshot 握手与 `is_complete` 过滤、死锁警示注释。
- `src/mito2/src/memtable.rs` —— `Memtable` trait 全部方法、`MemtableRanges` 与 `ensure!` 单 range 约束、`AllocTracker` 三字段与串行化注释、`MemtableStats`。
- `src/mito2/src/memtable/time_series.rs` —— `TimeSeriesMemtable` 字段、`SeriesSet` 与 `DensePrimaryKeyCodec`、`TimeSeriesMemtableBuilder::use_bulk_insert` 返回 false 的注释。

## 参考

- [GreptimeDB 官方文档：WAL 配置](https://docs.greptime.com/user-guide/operations/configuration)
- [RocksDB WriteBufferManager 头文件](https://github.com/facebook/rocksdb/blob/main/include/rocksdb/write_buffer_manager.h)
- [GreptimeDB 源码仓库](https://github.com/GreptimeTeam/greptimedb)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 WAL 与 buffer pool，这一页给出五条 agent 启示：

1. **「写出去」与「真持久」必须分成两个可等待的对象。** `DurabilityBarrier` 的价值在于把「假设」变成「调用点」。主核的 `db_wal_write` 若只返回写入字节数而不返回可等待的持久点，上层就无法在记水位前正确地等一次。
2. **共享日志流要有按 owner 拆分的显式组件。** `WalEntryDistributor` 用 `mpsc` + `oneshot` 做了一个「订阅-起点」协议。主核若把多个表的 redo 混在一条日志里，同样需要一个 `entry_id >= start_id` 的跳读器，而不是让每个表的恢复逻辑各自扫全量。
3. **重放路径的调用顺序要写成文档断言。** `entry_distributor` 用 ASCII 图 + `may deadlock` 明确写了「先 read 后 distribute」。这类顺序约束 agent 无法从类型系统推出，必须写成注释，否则下一个人（或下一个 agent）一定会写反。
4. **内存记账要有一把串行锁，不要只靠原子量。** `AllocTracker` 的 `release: Mutex<()>` 说明「分配完成标志着计费生效」这件事需要三方对齐。主核的 buffer pool 在「页正在被读、同时被淘汰、同时被回写」时也存在同样的三方竞态。
5. **能力收窄要用 `ensure!` 显式拒绝。** `MemtableRanges` 只接受单 range，多 range 直接抛错而不是猜一个语义。主核的公开 API 遇到不支持组合时，也应该返回 `DB_E_UNSUPPORTED` 而不是静默降级。
