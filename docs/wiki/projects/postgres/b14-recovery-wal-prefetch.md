---
project: postgres
feature: recovery-wal-prefetch
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/xlogprefetcher.c
    symbols: [XLogPrefetcherAllocate, XLogPrefetcherReadRecord, XLogPrefetchReconfigure]
---

# Redo WAL 预取

<figure class="wiki-viz" data-viz="postgres-b14-recovery-wal-prefetch" data-kind="flow-chart" data-title="Redo WAL 预取：按 LSN 记账的在途队列与过滤器"></figure>

## 一句话职责


`XLogPrefetcher` 在恢复进程应用一条 WAL record 的同时向前扫描后续 record 的块引用，并提前请求主 fork 数据页 I/O，尽可能把磁盘等待藏到 redo 计算后面。

redo 已经按 WAL 顺序执行，但每条 record 可能触及一个或多个数据页；若应用 record 时才逐页读盘，恢复进程会把 I/O 延迟串在单线程回放路径上。预取器包装 `XLogReaderState`：它通过 `XLogReadAhead` 解码未来 WAL，遍历 `DecodedXLogRecord.blocks[]`，对未来将读入的页面调用 `PrefetchSharedBuffer`，并把请求按目标 record LSN 放进 `LsnReadQueue`。等 redo 走到对应 LSN，队列把更早的 I/O 视为已完成并补充新请求。源码文件头很谨慎：main fork 才考虑预取，而且只有 `PrefetchBuffer()` 能有效发出 read-ahead advice 的平台上可能有收益。

## 先讲个场景


崩溃恢复是把 WAL 一条条重放：启动进程读一条记录，找出它引用的数据页，把页读进缓冲池，然后按资源管理器的逻辑改它。问题在于，这整个过程是单线程的：如果每读到一条记录才去读它引用的页，那么每一次磁盘读的延迟都串在回放的路径上，回放的速度就被磁盘的随机读速度卡住了。
有一种不需要多线程的办法可以掩盖这个延迟：**提前把将要读的页的读取请求发出去**。恢复要处理的 WAL 是已经在磁盘上的（或者已经收到的），所以完全可以先把后面的记录解码出来，看看它们会引用哪些页，现在就向操作系统或存储发出读请求。等到真正回放到那条记录时，页可能已经在缓存里了，或者至少 I/O 已经在途。这就是 `xlogprefetcher.c` 做的事。
这一页讲这个预取器：它怎么包在 WAL 读取器外面、那个按 LSN 记账的在途队列、它在扫描未来记录时怎么决定「哪些块要预取」、以及那张防止读到「还没被创建的东西」的过滤表。WAL 读取器本身在 b04，恢复主循环在 b03。它不是通用的异步 I/O 机制 —— 那是另一套（a 组的 `aio` 相关页面）。

## 数据结构长什么样


### `XLogPrefetcher`

源码里 `struct XLogPrefetcher` 的字段分五组：**读取状态** `XLogReaderState *reader`、`DecodedXLogRecord *record`（当前正在扫描的未来记录）、`int next_block_id`（下一块）；**统计** `XLogRecPtr next_stats_shm_lsn`；**过滤** `HTAB *filter_table` 与 `dlist_head filter_queue`；**去重** `recent_rlocator[XLOGPREFETCHER_SEQ_WINDOW_SIZE]`、`recent_block[...]`、`int recent_idx`（窗口为 4）；**暂停** `XLogRecPtr no_readahead_until`；**深度管理** `LsnReadQueue *streaming_read`；以及 `XLogRecPtr begin_ptr` 与 `int reconfigure_count`。

### `XLogPrefetcherFilter`

`RelFileLocator rlocator`（键）、`XLogRecPtr filter_until_replayed`（在它被重放之前不可预取）、`BlockNumber filter_from_block`（从这一块起不可预取）、`dlist_node link`（按加入顺序排的链）。

### `LsnReadQueue`

字段：`LsnReadQueueNextFun next`（回调，返回 `LsnReadQueueNextStatus`）、`uintptr_t lrq_private`、`uint32 max_inflight`、`uint32 inflight`、`uint32 completed`、`uint32 head`、`uint32 tail`、`uint32 size`，以及柔性数组 `queue[]`，元素为 `{ bool io; XLogRecPtr lsn; }`。`size = max_distance + 1`：环里留一个空格来区分满与空。`next` 是一个函数指针，源码注释说这是为将来更通用的 I/O 控制机制预留的间接层（目前只有 `XLogPrefetcherNextBlock` 一个实现）。

### 统计：`XLogPrefetchStats`

共享内存里的原子计数器：`reset_time`、`prefetch`（发起的预取）、`hit`（页已在缓存）、`skip_init`（要零初始化的块）、`skip_new`（不存在/被过滤的块）、`skip_fpw`（带整页镜像的块）、`skip_rep`（重复访问）；以及动态值 `wal_distance`、`block_distance`、`io_depth`。它们由 `pg_stat_recovery_prefetch` 视图读出。三个常量：`XLOGPREFETCHER_STATS_DISTANCE = BLCKSZ`（每处理这么多 WAL 更新一次统计）、`XLOGPREFETCHER_SEQ_WINDOW_SIZE = 4`、`XLOGPREFETCHER_DISTANCE_MULTIPLIER = 4`。

### 开关与平台宏

GUC `recovery_prefetch` 取值 `OFF`、`TRY`、`ON`（默认 TRY）。`RecoveryPrefetchEnabled()` 宏：在 `USE_PREFETCH` 编译下为「GUC 不是 OFF 且 `maintenance_io_concurrency > 0`」，否则恒为假。GUC 的检查函数在 `USE_PREFETCH` 缺失时拒绝 `ON`。### 为什么用「环形队列」而不是链表或信号量

在途的预取请求需要三个操作：加入一个（按 LSN 递增）、在 LSN 被越过时批量移除、查询当前有多少个。这三件事在一个以 LSN 递增顺序填充的定长环上都极简单：加入就在尾后写、移除就从头弹出、计数分别是两个整数。`max_inflight` 是真正的限制（允许多少个 I/O 同时进行），`max_distance` 是容量上限（允许多远的超前量），两者分开是因为「超前距离」通常要比「同时在途的 I/O 数」大，有些请求返回的是 `NO_IO`（命中或跳过）而不占在途名额，但它们也要占环里的一个位置。

### 为什么每个元素带 `io` 布尔

因为队列里既有真正发起了 I/O 的项（计入 `inflight`），也有「处理过但没发 I/O」的项（计入 `completed`）。两者都要占环位，出队时归还的计数却不同。用同一个环、两个计数器来表达，比维护两个队列简单 —— 而且这两类项的顺序是混在一起的（按 LSN 排），分开反而不好做「某个 LSN 之前的都出队」。

### 三个计数量的含义

`inflight` 是「已发出、按 LSN 尚未被越过」的 I/O 数；`completed` 是「已处理、无需等」的项数；`size - 1` 是环的最大占用。`lrq_prefetch` 的条件 `inflight < max_inflight && inflight + completed < size - 1` 同时约束了并发度与总超前量。源码里还有 `Assert(((lrq->head + 1) % lrq->size) != lrq->tail)` 来校验环没有溢出。

### `no_readahead_until` 为什么是一个位置而不是一个布尔

暂停是一个「到某个 LSN 为止」的时间区间，而不是开关：因为暂停的起因总是某条未来的记录（可能是时间线切换，或一次非阻塞读没取到数据）。把 `no_readahead_until` 设为那条记录的 LSN，意思是「在重放到它之前，别再超前读」。一旦恢复推进过了它，条件 `replaying_lsn <= no_readahead_until` 不再成立，超前读自动恢复。

## 机制是什么



redo 已经按 WAL 顺序执行，但每条 record 可能触及一个或多个数据页；若应用 record 时才逐页读盘，恢复进程会把 I/O 延迟串在单线程回放路径上。预取器包装 `XLogReaderState`：它通过 `XLogReadAhead` 解码未来 WAL，遍历 `DecodedXLogRecord.blocks[]`，对未来将读入的页面调用 `PrefetchSharedBuffer`，并把请求按目标 record LSN 放进 `LsnReadQueue`。等 redo 走到对应 LSN，队列把更早的 I/O 视为已完成并补充新请求。源码文件头很谨慎：main fork 才考虑预取，而且只有 `PrefetchBuffer()` 能有效发出 read-ahead advice 的平台上可能有收益。

它不重排 redo，也不负责执行 rmgr 的 redo 函数；记录次序仍由恢复流程决定，预取只改变「页面读何时开始」。它也不是 A 组通用 read-stream：`XLogPrefetcher` 只存在于恢复 WAL 读路径，输入是解码后的 WAL block refs，行为受 recovery prefetch GUC 和 `maintenance_io_concurrency` 控制；一般关系扫描的 read-stream 是另一套消费 buffer/block sequence 的机制。预取器还必须防止在 replay 之前读取尚未创建、刚被截断或将被重用的文件号段，因此它不只是无脑扫 block refs，而带有按关系/数据库生效、按 LSN 解除的 filter。

预取要回答三个问题：**往哪里看**（未来的 WAL 记录里引用了哪些页）、**什么时候看**（保持多远的超前量、允许多少 I/O 在途）、**什么不能看**（文件还不存在、块号超出、时间线可能变化之类）。第一个问题靠解码器的 `XLogReadAhead` 与 `DecodedXLogRecord.blocks[]`；第二个靠一个按 LSN 记账的环形队列；第三个靠一张按 LSN 过期的过滤器表。它不改变 redo 的顺序，也不参与页修改 —— 只把「读页」这一动作从「用到时才做」前移成「看到就做」。

它的收益完全取决于「预取的那一页在被用到之前能否读完」。若 I/O 比回放同一条记录的其他工作还慢，那等待照样发生 —— 只是等待的起点从「应用记录时」提前到了「I/O 发起时」，中间还夹着若干条记录的解码与回放，等于把延迟摊薄了。若恢复在到达那条记录之前就结束了（比如到达恢复目标），这些预取请求就成了白做的额外读。源码的统计（`prefetch`、`hit`）正是为了让用户判断这个取舍对自己是否划算：`skip_fpw`、`skip_init`、`skip_new`、`skip_rep` 则告诉你有多少块是预取器主动放弃的。

## 怎么实现的



1. **恢复入口创建 wrapper。** `xlogrecovery.c` 创建 `XLogReaderState` 后把它交给 `XLogPrefetcherAllocate`。分配器设置 `reader`，建 `filter_table`（键是 `RelFileLocator`，值是 `XLogPrefetcherFilter`），初始化 filter 队列，清共享统计值；`streaming_read` 延后到首次读取时按 GUC 创建。释放时先释放队列，再销毁哈希表。
2. **按需创建有界环队列。** `LsnReadQueue` 保存回调、私有上下文、`max_inflight`、`inflight`、`completed`、`head`/`tail` 与柔性数组元素 `{io, lsn}`。环形数组留一个空格区分满/空；`lrq_prefetch` 只在 `inflight < max_inflight` 且尚有队列容量时调用 `XLogPrefetcherNextBlock`。该回调给出 `LRQ_NEXT_IO` 就计入在途 I/O，`LRQ_NEXT_NO_IO` 计为已完成（即不需要等 I/O），没更多 WAL 则 `LRQ_NEXT_AGAIN` 停止补充。
3. **超前读并跨越 record 边界。** `XLogPrefetcherNextBlock` 保留 `prefetcher->record` 与 `next_block_id` 作为游标。若无待处理 record，基于 reader 队列状态决定 `XLogReadAhead` 是否 nonblocking：已有可回放 record/error 时不阻塞；若没有东西可做，恢复进程可以阻塞等 WAL。无数据或错误时返回 AGAIN，并记录 `no_readahead_until`，避免反复对同一空缺位置发请求。预取被关掉时仍可能让 reader 解码一条记录，但明确不发数据页 I/O。
4. **处理结构变化导致的潜在误读。** 预读到 shutdown checkpoint 或 end-of-recovery record 时，暂停 readahead 直到 replay 过该记录，防 timeline 改变时 read TLI/replay TLI 不一致。database file-copy create、SMGR create 与 truncate 会建立 filter，直到对应 LSN 被 replay 才清；这可避免看到旧文件、重用 relfilenumber 或文件复制还未落盘时预取出错。即使没有相应 WAL 过滤，读物理文件前也会查 relation 是否存在、`smgrnblocks` 是否足够；不满足就把范围记入 filter，而不是产生 ENOENT 或越界读取。
5. **逐块执行过滤与去重。** 对每个 `DecodedBkpBlock`，跳过非 main fork、带 full-page image（redo 可直接用镜像）、`BKPBLOCK_WILL_INIT`（页面将零初始化）、filter 命中，以及最近 `XLOGPREFETCHER_SEQ_WINDOW_SIZE` 个相同 relation/block（常量当前为 4）窗口里的重复引用。之后 `smgropen`、检查 relation 存在和块数，再调用 `PrefetchSharedBuffer`。buffer 已命中就把 `recent_buffer` 附在 decoded block 上供后续 redo 复用；miss 且发起了 I/O 则由 LSN 队列登记为在途。
6. **replay 推进队列并重配。** `XLogPrefetcherReadRecord` 先检查全局 `XLogPrefetchReconfigureCount` 是否变化；GUC change 只递增这个版本计数，reader 在下一次调用时重建队列。启用时 `max_inflight = maintenance_io_concurrency`，`max_distance = max_inflight * XLOGPREFETCHER_DISTANCE_MULTIPLIER`（源码常量为 4）；禁用时两者都设为 1，让 reader 仍能按包装接口读取但不会执行预取。随后 `XLogReleasePreviousRecord` 得到已 replay 到哪，`XLogPrefetcherCompleteFilters` 删除已过期 filter，`lrq_complete_lsn` 将更早 LSN 对应的 I/O 从 in-flight 计数中回收并继续填队列，最后 `XLogNextRecord` 交付下一条 record。

并发语义上，队列、过滤器和当前记录游标属于 startup/recovery backend 的本地对象；共享统计通过 `pg_atomic_uint64` 计数器与普通瞬时字段写入，`pg_stat_recovery_prefetch` 读取。它不需要跨进程锁协调每个预取请求；共享面只用于统计，而不是任务队列。

1. **恢复入口创建 wrapper。** `xlogrecovery.c` 创建 `XLogReaderState` 后把它交给 `XLogPrefetcherAllocate`。分配器设置 `reader`，建 `filter_table`（键是 `RelFileLocator`，值是 `XLogPrefetcherFilter`），初始化 filter 队列，清共享统计值；`streaming_read` 延后到首次读取时按 GUC 创建。释放时先释放队列，再销毁哈希表。
2. **按需创建有界环队列。** `LsnReadQueue` 保存回调、私有上下文、`max_inflight`、`inflight`、`completed`、`head`/`tail` 与柔性数组元素 `{io, lsn}`。环形数组留一个空格区分满/空；`lrq_prefetch` 只在 `inflight < max_inflight` 且尚有队列容量时调用 `XLogPrefetcherNextBlock`。该回调给出 `LRQ_NEXT_IO` 就计入在途 I/O，`LRQ_NEXT_NO_IO` 计为已完成（即不需要等 I/O），没更多 WAL 则 `LRQ_NEXT_AGAIN` 停止补充。
3. **超前读并跨越 record 边界。** `XLogPrefetcherNextBlock` 保留 `prefetcher->record` 与 `next_block_id` 作为游标。若无待处理 record，基于 reader 队列状态决定 `XLogReadAhead` 是否 nonblocking：已有可回放 record/error 时不阻塞；若没有东西可做，恢复进程可以阻塞等 WAL。无数据或错误时返回 AGAIN，并记录 `no_readahead_until`，避免反复对同一空缺位置发请求。预取被关掉时仍可能让 reader 解码一条记录，但明确不发数据页 I/O。
4. **处理结构变化导致的潜在误读。** 预读到 shutdown checkpoint 或 end-of-recovery record 时，暂停 readahead 直到 replay 过该记录，防 timeline 改变时 read TLI/replay TLI 不一致。database file-copy create、SMGR create 与 truncate 会建立 filter，直到对应 LSN 被 replay 才清；这可避免看到旧文件、重用 relfilenumber 或文件复制还未落盘时预取出错。即使没有相应 WAL 过滤，读物理文件前也会查 relation 是否存在、`smgrnblocks` 是否足够；不满足就把范围记入 filter，而不是产生 ENOENT 或越界读取。
5. **逐块执行过滤与去重。** 对每个 `DecodedBkpBlock`，跳过非 main fork、带 full-page image（redo 可直接用镜像）、`BKPBLOCK_WILL_INIT`（页面将零初始化）、filter 命中，以及最近 `XLOGPREFETCHER_SEQ_WINDOW_SIZE` 个相同 relation/block（常量当前为 4）窗口里的重复引用。之后 `smgropen`、检查 relation 存在和块数，再调用 `PrefetchSharedBuffer`。buffer 已命中就把 `recent_buffer` 附在 decoded block 上供后续 redo 复用；miss 且发起了 I/O 则由 LSN 队列登记为在途。
6. **replay 推进队列并重配。** `XLogPrefetcherReadRecord` 先检查全局 `XLogPrefetchReconfigureCount` 是否变化；GUC change 只递增这个版本计数，reader 在下一次调用时重建队列。启用时 `max_inflight = maintenance_io_concurrency`，`max_distance = max_inflight * XLOGPREFETCHER_DISTANCE_MULTIPLIER`（源码常量为 4）；禁用时两者都设为 1，让 reader 仍能按包装接口读取但不会执行预取。随后 `XLogReleasePreviousRecord` 得到已 replay 到哪，`XLogPrefetcherCompleteFilters` 删除已过期 filter，`lrq_complete_lsn` 将更早 LSN 对应的 I/O 从 in-flight 计数中回收并继续填队列，最后 `XLogNextRecord` 交付下一条 record。

并发语义上，队列、过滤器和当前记录游标属于 startup/recovery backend 的本地对象；共享统计通过 `pg_atomic_uint64` 计数器与普通瞬时字段写入，`pg_stat_recovery_prefetch` 读取。它不需要跨进程锁协调每个预取请求；共享面只用于统计，而不是任务队列。

再补一处实现上的保护。源码在 `XLogPrefetcherNextBlock` 的末尾有一个判断：如果读取器队列的尾部恰好就是 `begin_ptr`（刚 `XLogPrefetcherBeginRead` 之后解出的那第一条），就返回 `AGAIN` 而不继续超前读。理由写在注释里：`PerformWalRecovery` 读 checkpoint 之后第一条记录时错误级别是 PANIC，`FinishWalRecovery` 判断从哪里开始写 WAL 时也依赖读取器内部缓冲里只读了这一条 —— 所以「读完第一条之前绝不预取」。

在恢复主循环里，预取器的位置是这样的：`PerformWalRecovery` 不直接调 `XLogReadRecord`，而是调 `XLogPrefetcherReadRecord`；后者内部既做 `XLogReadAhead`（往未来看）又做 `XLogNextRecord`（把当前要回放的那条交给调用方）。也就是说，**预取与读取是同一个调用**：每取一条记录，就顺带把未来若干条记录引用的块读请求发出去。这一点在源码注释里也被强调 —— 读记录与预取不能分成两个独立的循环，否则主循环会为了预取而停下来等。

还有一点是关于 `PrefetchSharedBuffer` 的语义：它可能返回「这个缓冲页已经在池里」（`recent_buffer` 有效），此时把该缓冲直接挂到已解码的块上，后续的 redo 取页可以跳过查找；也可能返回「发起了 I/O」（`initiated_io`），此时块上挂的是无效缓冲，只是把在途数量记了一笔；在直接 I/O（`IO_DIRECT_DATA`）模式下可能出现既不命中也不发起的情况，普通模式下代码会把它当作错误。

## 一次操作里数据怎么变


### 恢复读一条记录时发生了什么

恢复主循环调 `XLogPrefetcherReadRecord(prefetcher, &errmsg)`。它先看 `XLogPrefetchReconfigureCount` 是否变了（GUC 改变时递增）：变了就释放旧队列并按当前配置重建 —— 启用时 `max_inflight = maintenance_io_concurrency`、`max_distance = max_inflight * 4`；否则两者都是 1。然后 `replayed_up_to = XLogReleasePreviousRecord(reader)`（这返回上一条记录的末端，即已经回放到哪），据此 `XLogPrefetcherCompleteFilters(prefetcher, replayed_up_to)` 删掉过期的过滤器，`lrq_complete_lsn(streaming_read, replayed_up_to)` 把更早 LSN 的在途项出队并补进新的。若读取器里还没有已排队的记录（`!XLogReaderHasQueuedRecordOrError`），就直接 `lrq_prefetch` 触发至少解出一条。最后 `record = XLogNextRecord(reader, errmsg)` 交付下一条。若这条记录就是预取器之前正在扫描的那条（`record == prefetcher->record`），就把预取器的游标清空；若它的 LSN 已到 `next_stats_shm_lsn`，计算并发布一次统计。

### 往队列里填：lrq_prefetch

只要 `inflight < max_inflight` 且 `inflight + completed < size - 1`，就调用 `next(lrq_private, &queue[head].lsn)`。返回 `LRQ_NEXT_AGAIN` 立刻停止；`LRQ_NEXT_IO` 把该项标为 io 并 `inflight++`；`LRQ_NEXT_NO_IO` 标为非 io 并 `completed++`；然后 `head` 前进（环形回绕）。

### 回调：XLogPrefetcherNextBlock

它维护 `prefetcher->record` 与 `next_block_id` 两个游标。没有当前记录时：`nonblocking = XLogReaderHasQueuedRecordOrError(reader)`（队列里还有可回放的记录就不阻塞）；若 `nonblocking` 且 `replaying_lsn <= no_readahead_until` 则返回 `AGAIN`；调用 `XLogReadAhead(reader, nonblocking)`，若为 NULL：在非阻塞且 `decode_queue_tail` 有值的情况下把 `no_readahead_until` 设为队列尾的 LSN，返回 `AGAIN`。若预取被禁用，返回 `NO_IO`（已经把一条记录解出来了）。否则把新记录设为当前、`next_block_id = 0`。

拿到记录后，若 `replaying_lsn < record->lsn`（这是尚未被重放的未来记录），检查它是不是需要特别处理的结构变化：`XLOG_CHECKPOINT_SHUTDOWN` 或 `XLOG_END_OF_RECOVERY` → `no_readahead_until = record->lsn`（可能换时间线）；`XLOG_DBASE_CREATE_FILE_COPY` → 为整个库加过滤器；`XLOG_SMGR_CREATE` → 为那个关系加过滤器（块从 0 起）；`XLOG_SMGR_TRUNCATE` → 为它加过滤器（块从截断到的位置起）。然后对 `next_block_id..max_block_id` 逐个块处理（跑下一节那五道过滤），并更新 `next_block_id`。

对通过过滤的块：`smgropen(block->rlocator, INVALID_PROC_NUMBER)` 打开关系；`!smgrexists(reln, MAIN_FORKNUM)` 说明文件此刻还不存在 → 给这个关系加一个「从块 0 起、到这个 LSN」的过滤器并设 `skip_new`；`block->blkno >= smgrnblocks(reln, block->forknum)` 说明块号超出当前大小 → 加一个「从这一块起」的过滤器并设 `skip_new`。都通过了就 `PrefetchSharedBuffer(reln, block->forknum, block->blkno)`：若返回 `recent_buffer` 有效，说明已在缓存里 —— `hit++`、把 `block->prefetch_buffer` 设成它（后续 redo 可复用），返回 `NO_IO`；若 `initiated_io`，`prefetch++`、`block->prefetch_buffer = InvalidBuffer`，返回 `IO`（队列记 inflight）。

一条记录的所有块处理完、且不是刚 `BeginRead` 之后的第一条时，`prefetcher->record = NULL` 前进到下一条。`*lsn = record->lsn` 在进入块循环之前就设好了，因此队列里每个元素都带着它属于哪条记录。

### 过滤器与恢复进度的关系

`XLogPrefetcherAddFilter(prefetcher, rlocator, blockno, lsn)` 填一个 `XLogPrefetcherFilter`：`filter_until_replayed = lsn`、`filter_from_block = blockno`，插进哈希表（键 `RelFileLocator`）与链表。`XLogPrefetcherIsFiltered` 查表：找到了且 `block->blkno >= filter_from_block` 且当前扫描的记录 LSN 不晚于 `filter_until_replayed` 就算被过滤。`XLogPrefetcherCompleteFilters(replaying_lsn)` 从链表尾部往头看：只要最老的那个过滤器的 `filter_until_replayed < replaying_lsn` 就把它从哈希表与链表里删掉（链是按加入时间排序的，所以可以从尾部删）。

## 边界与常见误解


- 以为预取会把 redo 并行化：不会。回放仍是单线程、按序；预取只是把页的读取请求提前发出去。
- 以为预取器负责执行 redo：不，它只负责发起页读取；真正的修改由资源管理器的重做函数在 `XLogReadBufferForRedo` 里取页时做。
- 以为每个块都会预取：只对 main fork、无整页镜像、不是 `WILL_INIT`、未被过滤、不在最近 4 个窗口里的块；带镜像的块 redo 直接用镜像，读页是浪费。
- 以为预取的 I/O 一发出就一定会被用上：不一定。若到真正需要时还没完成，`XLogReadBufferForRedo` 仍会等；若那条记录根本没被应用（比如恢复提前结束），这次读就白做了。
- 以为队列里的元素在 I/O 完成后会被立刻移除：只有在 `lrq_complete_lsn` 看到「这个 LSN 已经被重放」时才出队 —— 它不下判断「I/O 好了没有」，只按恢复进度记账。
- 以为 `max_inflight` 是缓冲区数量：它限制的是「已发出但对应 LSN 尚未重放」的预取请求数。
- 以为过滤器只是优化：它是正确性的一环。没有它，预取可能对着一个尚未被创建或刚被截断的文件读，读到 ENOENT 或陈旧的页。
- 以为 `recovery_prefetch = off` 时预取器完全不工作：它仍会解码记录（因为恢复要用 `XLogPrefetcherReadRecord` 取记录），只是不发页 I/O。
- 以为过滤器会一直留着：它们按 LSN 过期；`CompleteFilters` 在每次取记录时清掉已重放的那些。
- 以为超前的距离是无限的：`max_distance = max_inflight × 4`，环的容量就是这个值加一。

## 关键取舍


**只预取 main fork，不覆盖所有 fork。** 源码文件头明确标为「Currently, only the main fork is considered」。放弃的是 FSM/VM 等 fork 的潜在缓存命中；换来的是块引用类型处理更简单，并避免对没有 redo 数据读需求的 fork 发出多余 read-ahead。扩展到所有 fork 会要求仔细验证各 fork 的 redo 访问时点与结构操作过滤，不是仅把 fork 条件删掉即可。

**异步预取而非恢复线程同步等待每个页。** `PrefetchSharedBuffer` 的 miss 路径只发起 I/O，redo 后续真正 `XLogReadBufferForRedo` 才需要页面；若到时 I/O 尚未完成，等待仍会发生。放弃的是「完全消除读延迟」的保证，换来可在处理中间 WAL 时并行推进磁盘读取。退化路径在 `XLogPrefetcherNextBlock` 可见：buffer 已命中、full-page image、初始化页、过滤页、重复页或平台不支持预取时都返回 `LRQ_NEXT_NO_IO`，不会等待。真实 caller 是 `xlogrecovery.c` 的 `ReadRecord` 包装：它只在下一次取 WAL record 时推进队列，redo 顺序并未改写。

**用 LSN filter 保守跳过可能暂时不存在的页，而非提前同步创建/查明数据文件代际。** 比如 `XLOG_SMGR_CREATE` 到 replay 前，relation 物理文件可能不存在；预取到旧 relfilenumber 的请求也可能指向另一个代际。源码用 `XLogPrefetcherAddFilter` 记录 `filter_until_replayed` 与 `filter_from_block`，只要 `filter_until_replayed >= replaying_lsn` 就继续过滤。放弃的是这段时间的潜在并行 I/O，避免把 redo 尚未执行的文件系统变化错误地当作当前状态。替代方案是让预取器复制 redo 的文件操作并维护代际版本，复杂度更高，也容易与真正的 redo 顺序脱节。

**超前距离不是无限扩大。** `max_distance` 由 `maintenance_io_concurrency * XLOGPREFETCHER_DISTANCE_MULTIPLIER`（乘数宏定义为 4）界定，`max_inflight` 直接受该 GUC 限制。放弃的是在高吞吐存储上尽量多地提前读盘的可能，换来有界内存队列与可配置 I/O 压力；不设上限会把恢复所需缓存页大量挤占 shared buffers，并在大量随机块引用时制造过多并发 I/O。

- **按需异步，而不是同步读每一个页**：`PrefetchSharedBuffer` 未命中时只发起 I/O，不等它完成；真正的 `XLogReadBufferForRedo` 在需要页时才等。放弃的是「完全消除读延迟」的保证，换来可提前并行推进磁盘读取。
- **只预取 main fork（源码事实）**：源码文件头明确说目前只考虑 main fork。放弃 FSM/VM 等 fork 的潜在命中，换来块引用处理更简单，避免对没有 redo 读取需求的 fork 发多余请求。
- **用 LSN 而不是「I/O 完成事件」来回收在途项**：只需要一个位置比较；它依赖一个前提 —— 恢复按序重放、LSN 更小的 I/O 在它被重放时一定已经结束（因为应用那条记录就要读那个页）。
- **过滤器按 LSN 过期**：新增一个哈希项与一个链表节点，过期时从尾部删；代价是每个被过滤的关系都要一次哈希查找，但只在预取路径上。
- **GUC 改动只递增一个版本计数，由读者下次调用时重建队列**：不需要把 GUC 变更通知恢复进程的锁；代价是重建之后原有的在途记账丢失（新队列从零开始）。
- **预取深度受 `maintenance_io_concurrency` 控制**：复用已有的 I/O 并发度 GUC，而不是另加一个参数。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/transam/xlogprefetcher.c` | `XLogPrefetcherAllocate` | 把既有 `XLogReaderState` 包成恢复期预取器，创建关系 filter 哈希与队列状态，但把 I/O 队列推迟到首次取 record 时按配置初始化 |
| `src/backend/access/transam/xlogprefetcher.c` | `XLogPrefetcherReadRecord` | 对外保持 `XLogReadRecord` 式读取接口；回收已 replay 的 LSN 队列项、处理结构过滤、按 GUC 重建受限队列，再交付下一条 WAL record |
| `src/backend/access/transam/xlogprefetcher.c` | `XLogPrefetchReconfigure` | GUC assign hook 调用时只增加变更代数；真正销毁/重建队列发生在下一次 `XLogPrefetcherReadRecord`，避免配置写入点直接改正在使用的队列 |

| `src/backend/access/transam/xlogprefetcher.c` | `XLogPrefetcherAllocate` | 分配预取器、过滤器表与统计 |
| `src/backend/access/transam/xlogprefetcher.c` | `XLogPrefetcherNextBlock` | 取下一个预取目标并执行过滤 |
| `src/backend/access/transam/xlogprefetcher.c` | `XLogPrefetcherReadRecord` | 恢复读记录的包装，推进队列 |
| `src/backend/access/transam/xlogprefetcher.c` | `lrq_prefetch` / `lrq_complete_lsn` | 环形队列的填充与按 LSN 回收 |
| `src/backend/access/transam/xlogprefetcher.c` | `XLogPrefetcherAddFilter` | 把不可预取的范围加入过滤表 |
| `src/backend/access/transam/xlogprefetcher.c` | `XLogPrefetcherCompleteFilters` | 重放越过 LSN 后删除过滤器 |
| `src/backend/access/transam/xlogprefetcher.c` | `pg_stat_get_recovery_prefetch` | 暴露预取统计的 SQL 函数 |
| `src/include/access/xlogprefetcher.h` | `XLogPrefetcher` | 预取器的公开接口 |

## 参考


- [PostgreSQL 文档：恢复配置 `recovery_prefetch`](https://www.postgresql.org/docs/current/runtime-config-wal.html) —— 预取开关与 `maintenance_io_concurrency` 配置关系
- [PostgreSQL 文档：恢复期间统计视图](https://www.postgresql.org/docs/current/monitoring-stats.html) —— `pg_stat_recovery_prefetch` 的观测字段
- [PostgreSQL 官方源码：xlogprefetcher.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlogprefetcher.c) —— 预读窗口、过滤与队列实现

- [PostgreSQL 官方文档：recovery_prefetch 与 pg_stat_recovery_prefetch](https://www.postgresql.org/docs/current/runtime-config-wal.html)
- [PostgreSQL 官方文档：监控统计视图](https://www.postgresql.org/docs/current/monitoring-stats.html)
- [PostgreSQL 源码：xlogprefetcher.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlogprefetcher.c)
- [PostgreSQL 源码：xlogprefetcher.h](https://github.com/postgres/postgres/blob/master/src/include/access/xlogprefetcher.h)

## 与主核 / AI 的关系


暂无直接对应。

预取器是「用前瞻换延迟」的典型：不增加并发度（回放仍单线程），而是把顺序执行中的等待提前发出。它给出的三条设计原则是通用的：超前量必须有界；在途的数量必须有界；对未来的猜测必须能安全放弃 —— 这里就是过滤器与「预取不到就跳过」的处理。

