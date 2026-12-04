---
project: tantivy
feature: index-writer-opstamp
title: IndexWriter 的多线程队列与 Opstamp 定序
page_type: feature
schema_version: 1
refs:
  - path: src/indexer/index_writer.rs
    symbols: [IndexWriter, IndexWriterOptions, prepare_commit, delete_term, advance_deletes, MEMORY_BUDGET_NUM_BYTES_MIN, MAX_NUM_THREAD]
  - path: src/indexer/stamper.rs
    symbols: [Stamper, stamp, stamps, revert]
  - path: src/indexer/delete_queue.rs
    symbols: [DeleteQueue, DeleteCursor, push, skip_to]
---
## 一句话职责

用「单调递增的 opstamp + 有界队列 + 每线程一个段写入器」把并发的增删操作定序，让提交变成一次屏障。

## 机制是什么

**写入端不是一把锁，而是一条流水线。** `IndexWriter` 的结构体注释：「It manages a small number of indexing thread, as well as a shared indexing queue. Each indexing thread builds its own independent [`Segment`], via a `SegmentWriter` object.」队列容量写死为 `PIPELINE_MAX_SIZE_IN_DOCS = 10_000`，注释「Add document will block if the number of docs waiting in the queue to be indexed reaches `PIPELINE_MAX_SIZE_IN_DOCS`」——背压靠 `crossbeam_channel::bounded` 自然形成。

**三个构造参数都有硬边界。** `IndexWriterOptions` 的字段是 `memory_budget_per_thread`（默认 `MEMORY_BUDGET_NUM_BYTES_MIN`）、`num_worker_threads`（默认 1）、`num_merge_threads`（默认 4）。内存下限的推导写在常量旁：「We impose the memory per thread to be at least 15 MB, as the baseline consumption is 12MB.」即 `MARGIN_IN_BYTES * 15`，而 `MARGIN_IN_BYTES = 1_000_000`——`MARGIN_IN_BYTES` 的含义是「段内存剩余低于这个余量就关闭该段」。上限是 `u32::MAX - MARGIN_IN_BYTES`，注释另有一条 `MAX_NUM_THREAD: usize = 8` 的注释「We impose the number of index writer threads to be at most this.」

**opstamp 是「操作身份证」，不是日志序号。** `Stamper` 内部只有一个 `Arc<AtomicU64>`，注释：「Stamper provides Opstamps, which is just an auto-increment id to label an operation. Cloning does not 'fork' the stamp generation. The stamper actually wraps an `Arc`.」`stamp()` 是 `fetch_add(1, SeqCst)`，`stamps(n)` 一次取连续 n 个返回 `Range`。

**opstamp 承担三件事：文档与删除的因果序、删除的可见边界、`delete_all_documents` 的回滚点。** `add_document` 先 `stamper.stamp()` 再入队，所以「拿到 opstamp 时该操作已被定序但不保证已落盘」。`rollback` 与 `delete_all_documents` 都用 `stamper.revert(self.committed_opstamp)` 把计数器拨回上次提交点，`revert` 是 `store` 而不是减。

**删除不是「删文档」，而是「入队一个查询」。** `DeleteOperation { opstamp, target: weight }`，`target` 是 `Box<dyn Weight>`，即编译好的查询。`delete_term` 的做法是 `TermQuery::new(term, IndexRecordOption::Basic)` 再 `delete_query`；且注释说明「For backward compatibility, if Term is invalid for the index, do nothing but return an Opstamp」——所以 `delete_term` 永不失败，词不合法也返回一个 opstamp。

**删除队列是多消费者单生产者的链式广播。** `DeleteQueue` 的文档注释：「similar in conceptually to a multiple consumer single producer broadcast channel. All consumer will receive all messages.」写入是往 `writer: Vec<DeleteOperation>` 追加，`flush()` 时 `std::mem::take` 出整批做成只读 `Block` 挂到链表上；旧块在没有消费者持有时被回收。

## 怎么实现的

**提交是「关队列 → join 所有 worker → 打 commit opstamp」。** `prepare_commit` 里先 `recreate_document_channel()`（丢掉旧通道、建新通道），再 `std::mem::take(&mut self.workers_join_handle)` 逐个 `join`，每 join 成功一个就 `add_indexing_worker()` 补一个新 worker；最后 `let commit_opstamp = self.stamper.stamp()` 造 `PreparedCommit`。注释把前提写得很清楚：「add_document can only happen on this thread」——`add_document` 取的是 `&self` 但提交取 `&mut self`，用借用检查器保证「提交期间不允许加文档」。

**`commit()` 的两段语义要分开看。** 注释：「After it returns, all of the document that were added since the last commit are published and persisted.」但紧接着提醒：「Note that 'published' here only means committed to the [`Directory`]. Any already-open `IndexReader` only picks up the change according to its `ReloadPolicy`」——默认 `OnCommitWithDelay` 是异步 reload，`commit()` 返回后立刻搜索仍可能看不到新文档。

**worker 循环是「peek 一下再决定要不要开段」。** `add_indexing_worker` 里 spawn 出的线程体：先 `document_receiver.clone().into_iter().filter(|b| !b.is_empty()).peekable()`，然后 `if let Some(batch) = document_iterator.peek()`：有文档就 `delete_cursor.skip_to(batch[0].opstamp)` 再 `index_documents(...)`；没有就 `index_writer_bomb.defuse()` 然后 return。注释解释 peek 的作用：「The peeking here is to avoid creating a new segment's files if no document are available.」——不开空段是硬要求，否则每次提交都产一个 0 文档的段。

**每个 worker 复用 `delete_cursor`，按 opstamp 跳过更早的删除。** `skip_to` 让游标跳到「opstamp ≥ 目标」的位置，因为 worker 只关心比它这批文档更晚的删除。

**`index_documents` 是段的完整生命周期。** 它 `SegmentWriter::for_segment(memory_budget, segment)` 开写，逐批 `add_document`，每批后检查 `segment_writer.mem_usage() >= memory_budget - MARGIN_IN_BYTES`，超了就 `break` 出循环（注释 `debug!("Buffer limit reached, flushing segment with maxdoc={}.", ...)`）。接着判断 `segment_updater.is_alive()`，取 `max_doc`（`assert!(max_doc > 0)`，注释「this is ensured by the call to peek before starting the worker thread」），`finalize()` 拿回 `doc_opstamps`，`apply_deletes` 算出 alive bitset，`meta.untrack_temp_docstore()` 后交给 `segment_updater.schedule_add_segment(...).wait()?`。

**`apply_deletes` 有一处早退很关键。** 开头 `if delete_cursor.get().is_none() { return Ok(None) }`，注释：「if there are no delete operation in the queue, no need to even open the segment.」——没有删除时连 `SegmentReader::open` 都省了。

**「删除只影响它之前插入的文档」靠 `DocToOpstampMapping` 落地。** `compute_deleted_bitset` 里对每个 `delete_op`：先 `if delete_op.opstamp > target_opstamp { break }`，再对匹配到的文档检查 `doc_opstamps.is_deleted(doc, delete_op.opstamp)`。`DocToOpstampMapping` 有 `None` 与 `WithMap` 两态——新建段时能直接给出每个文档的 opstamp，合并段时则只有「全部小于」这种粗判断。

**`advance_deletes` 把「段已是最新」做成两个快速出口。** 第一：`if segment_entry.meta().delete_opstamp() == Some(target_opstamp) { return Ok(()) }`（已经推进过）；第二：`if alive_bitset.is_none() && delete_cursor.get().is_none() { return Ok(()) }`（段建立后没有任何删除）。函数文档还诚实说明：「Note that there are no guarantees that the resulting `segment_entry` delete_opstamp is `==` target_opstamp.」

**worker 崩溃由「炸弹」传导。** `IndexWriterStatus` 持 `is_alive: AtomicBool` 与 `RwLock<Option<AddBatchReceiver>>`；`create_bomb()` 返回 `IndexWriterBomb`，`Drop` 时调 `inner.kill()`（置 false 并 `take()` 掉接收端），只有 `defuse()` 能阻止。于是「worker 因 IO 错误提前返回」会让所有后续 `send_add_documents_batch` 立刻失败，错误文案是「An index writer was killed.」

**`rollback` 是「换一个新 writer」。** 它先 `segment_updater.kill()`，取出 `DirectoryLock`，`IndexWriter::new(...)` 造新实例并 `*self = new_index_writer`（旧实例当场 drop，队列被丢弃），再排空遗留 receiver，返回 `committed_opstamp`。

## 关键取舍

**源码事实：** `src/indexer/index_writer.rs` 的 `PIPELINE_MAX_SIZE_IN_DOCS = 10_000`、`MARGIN_IN_BYTES = 1_000_000`、`MEMORY_BUDGET_NUM_BYTES_MIN = MARGIN_IN_BYTES * 15`、`MAX_NUM_THREAD = 8`；`prepare_commit` 的注释「add_document can only happen on this thread」；`commit` 注释里对 `ReloadPolicy::OnCommitWithDelay` 的异步性警告；`add_indexing_worker` 里 peek 的理由；`apply_deletes` 在无删除时连段都不开；`src/indexer/stamper.rs` 的 `revert` 用 `store` 而非减；`src/indexer/delete_queue.rs` 的 `flush` 用 `std::mem::take` 生成不可变块。

**架构推论：** 「每线程一个段」而不是「多线程写一个段」把段内数据结构的并发问题整体消除，代价是一次提交可能产出多个小段，必须靠合并消化。

**架构推论：** opstamp 用 `SeqCst` 的 `fetch_add`，成本不高但语义强：所有线程看到同一个全序，删除的因果判断才有唯一答案。

**架构推论：** 把删除编译成 `Weight` 入队，而不是解析成具体文档 ID，使删除可以「延迟到段写完后按当时的数据执行」，天然支持「先删后插」与「先插后删」的同一批操作。

**架构推论：** 炸弹式崩溃传播把「线程池里有 worker 挂了」变成可观测状态，而不是让后续调用静默失败。

**而有一处主核明显更强：写入失败的原子性与恢复。** 主核 `engine/db/` 有 WAL：任何写入失败都能靠重放日志恢复到一致状态，崩溃后不需要人工干预；tantivy 的 `IndexWriter` 崩溃后只能 rollback 到上次提交点，未提交的段文件留在目录里等垃圾回收，而回收本身又要一次成功的 writer 才能跑——「谁来回收上次崩溃的残留」没有自愈路径。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/indexer/index_writer.rs` | `IndexWriter` | 写入端入口，持队列、worker、delete 队列、stamper |
| `src/indexer/index_writer.rs` | `IndexWriterOptions` | 每线程内存预算 / worker 数 / 合并线程数 |
| `src/indexer/index_writer.rs` | `prepare_commit` | 关队列、join worker、打 commit opstamp |
| `src/indexer/index_writer.rs` | `delete_term` | 词删除（永不失败，非法词只返回 opstamp） |
| `src/indexer/index_writer.rs` | `advance_deletes` | 把某段的删除推进到目标 opstamp |
| `src/indexer/index_writer.rs` | `MEMORY_BUDGET_NUM_BYTES_MIN` | 每线程内存下限（15 × 1MB 余量） |
| `src/indexer/index_writer.rs` | `MAX_NUM_THREAD` | worker 线程数上限 8 |
| `src/indexer/stamper.rs` | `Stamper` | `Arc<AtomicU64>` 的 opstamp 发生器 |
| `src/indexer/stamper.rs` | `stamp` | 取一个 opstamp（fetch_add SeqCst） |
| `src/indexer/stamper.rs` | `stamps` | 一次取连续 n 个 opstamp 区间 |
| `src/indexer/stamper.rs` | `revert` | 回拨计数器（rollback / 清库用） |
| `src/indexer/delete_queue.rs` | `DeleteQueue` | 单生产者多消费者的删除广播链 |
| `src/indexer/delete_queue.rs` | `DeleteCursor` | 每消费者的读位置 |
| `src/indexer/delete_queue.rs` | `push` | 追加待应用删除 |
| `src/indexer/delete_queue.rs` | `skip_to` | 跳过 opstamp 更早的删除 |

## 参考

- [tantivy 源码：src/indexer/index_writer.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/indexer/index_writer.rs)
- [tantivy 源码：src/indexer/delete_queue.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/indexer/delete_queue.rs)
- [tantivy 关于索引写入的架构说明](https://github.com/quickwit-oss/tantivy/blob/main/ARCHITECTURE.md)
- [tantivy 作者关于索引流水线的博客](https://fulmicoton.com/posts/behold-tantivy-part2/)
- [PostgreSQL WAL 与提交协议文档](https://www.postgresql.org/docs/current/wal-intro.html)

## 与主核 / AI 的关系

tantivy 的 `IndexWriter` 与主核 `engine/db/` 的写入路径都在解决「多线程并发写 + 崩溃后一致性」，但一个靠「定序 + 不可变段」，一个靠「WAL + MVCC」。

**其一，opstamp vs LSN。** 两者都是单调计数器，但 opstamp 只标识「操作顺序」，不参与物理位置计算；LSN 直接对应日志字节偏移，可做精确恢复点。

**其二，有界队列背压 vs buffer pool 的淘汰压力。** tantivy 用 `bounded(10_000)` 把压力顶回调用方（`add_document` 阻塞）；主核用页淘汰与脏页刷盘消化，调用方通常不感知。

**其三，删除队列 vs 删除标记 + vacuum。** `DeleteOperation` 携带编译好的 `Weight`，在段写完或合并时统一执行；主核写一条删除版本，由 vacuum 异步清理。

**其四，炸弹式崩溃传播 vs 后台进程崩溃检测。** `IndexWriterBomb` 把 worker 死亡变成一个可查询的 `is_alive`；主核依靠后台进程与 postmaster 的信号机制做同类事情，但粒度更粗。

**其五，`rollback` 重建 writer vs `ROLLBACK` 语句。** tantivy 的 rollback 只能回到上次提交点（丢掉整个未提交批次）；主核可以回滚单个事务，其余事务不受影响。

对 agent 工程的 5 条启示：其一，**并发写要定序而不是抢锁**，一个原子计数器往往比一把粗锁更好推理；其二，**删除要延迟执行**，把删除表达成查询、等数据稳定后再算，能同时简化增删交错的语义；其三，**别开空段**，`peek` 一下的代价远小于一次落盘；其四，**把「组件已死」做成显式状态位**，否则后续调用会得到难以归因的失败；其五，**提交的可见性要写进文档**，`commit()` 返回不等于读者能看到，这个坑值得在 API 文档里反复强调。
