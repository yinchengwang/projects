---
project: qdrant
feature: wal-write-order-and-record-format
title: WAL 写前日志：先记账、后应用，一条记录怎样成为可重做的凭据
page_type: feature
schema_version: 2
refs:
  - path: lib/wal/src/lib.rs
    symbols: [Wal, WalOptions, OpenSegment, ClosedSegment]
  - path: lib/wal/src/segment.rs
    symbols: [Segment, Entry, append]
  - path: lib/wal/src/mmap_view_sync.rs
    symbols: [MmapViewSync, flush]
  - path: lib/collection/src/wal_delta.rs
    symbols: [RecoverableWal, lock_and_write]
  - path: lib/collection/src/shards/local_shard/shard_ops.rs
    symbols: [append_and_dispatch]
  - path: lib/collection/src/update_workers/update_worker.rs
    symbols: [update_worker_internal]
  - path: lib/collection/src/update_workers/flush_workers.rs
    symbols: [flush_worker_internal, wal_ack_version]
  - path: lib/collection/src/collection_manager/collection_updater.rs
    symbols: [CollectionUpdater, replay, apply]
  - path: lib/shard/src/update/points/upsert.rs
    symbols: [upsert_points_impl]
  - path: lib/segment/src/segment/segment_ops.rs
    symbols: [handle_point_version, handle_segment_version]
---

# WAL 写前日志：先记账、后应用，一条记录怎样成为可重做的凭据

## 先讲个场景

凌晨两点，一个批量更新已经返回成功，服务在几秒钟后掉电。重启后的进程里没有那个让更新生效的哈希表，点目录指向的也不是“上一次刚写完”的快照；硬盘上却可能同时睡着两个版本的集合：一个是较早的、还能读的向量段，一个是记录了“做过哪些变更”的日志文件。恢复程序必须知道：哪些变化已经体现在段里，哪些只存在于日志中，凭什么相信日志的最后一段字节不是写到一半的垃圾。答案落在 qdrant 的 WAL 写前日志上。

先沿一条 Upsert 走。调用方把一个操作变成要持久化的记录，写进入口把它排进更新队列；后台 worker 随后才把它转成段内的点、向量和 payload。日志先出现，段内结果后出现，**同一件事的两份证据不是同时写的**。这份日志本身还要再分两层：记录先进进程可写的文件映射，再在需要确认时把脏区刷出去。本篇看的正是这条从提交、排队、刷盘到取得回收资格的顺序；底层记录的字节布局、坏尾怎样辨认，是理解顺序之后必须补上的另一面。

## 一句话职责

`Wal` 保存按递增序号可达的有序日志记录，负责可选的安全切段、条目定位、前缀与尾部截断和写回；应用层把每条日志与**相同序号 `op_num` 的段更新**配起来。日志给变更留下可重放的历史，段给出当前可以查询的状态。

## 机制是什么

**先有账，才有物化结果。** 本地写入入口在把 `UpdateSignal::Operation` 送进更新通道前，已经取得一条 WAL 日志；这条记录包含操作本体等必要信息。worker 接到信号后，使用日志中的版本序号应用变更，并可在应用之前等待 WAL 的写回。不能把这个顺序理解成“所有配置下 WAL 和段都一起落盘”：段内应用与段刷盘由不同的路径负责，日志到段之间的崩溃恢复窗口正是 WAL 存在的理由。

**日志的写、刷、删是三件事。** `Wal::append` 有容量检查、可能切段、调用 `Segment::append`，返回日志序号；它不调用 flush。`Segment::flush` 才把新增映射区域同步，`Wal::flush_open_segment` 是活跃段的同步入口。`SerdeWal::ack` 回收消息的“确认”不是应用读到用户消息；它调用前缀截断，把已不必再保留的日志交给 `Wal::prefix_truncate`。因此日志长短不只由写入速率决定，还受刷段、pin 和内存段状态影响。

**日志不是独立于序列化格式的一组业务快照。** `SerdeWal<R>` 包住通用 WAL；本地 shard 的类型参数是 `OperationWithClockTag`，`WalRawRecord::new` 用 `serde_cbor::to_vec` 编码，读回来由 `deserialize` 复原。外层字节切段与记录内部是否带时钟标签互不替代：截断边界、CRC 记录边界和与段交互的版本是三个不同层次。

**恢复靠重复执行的结果不变，不靠“谁知道它有没有执行过”。** 恢复读日志，可能读到已被刷段反映的记录；更新路径对低版本早返，对可写入的版本施加同一变更。版本与点 ID 的配合让重放具有幂等边界。单是 WAL 文件不承担去重，段也不能用一份未持久化的读视图代替日志。

## 数据结构长什么样

首先看 `Segment`。它不是记录数组的堆拷贝，而是一个固定映射和运行期索引，外加 CRC 与刷盘水位两本账。`mmap: MmapViewSync` 指向文件分配范围，`path: PathBuf` 供创建、改名和删除；`index: Vec<(usize, usize)>` 每项为一条记录的数据起始偏移和原始长度；`crc: u32` 是最近被接纳条目的链式 CRC，供下一条继续计算；`flush_offset: usize` 单独追踪上次刷到哪条边界。日志的文件名、目录项与索引也是不同的保管对象：`index` 是运行时方便定位的派生结构，开文件时会重新扫描出来；`flush` 更新刷盘水位，却不会偷偷改变已接纳记录的边界或编号。

文件头占八字节：三个字节 `SEGMENT_MAGIC`（`b"wal"`）、一个版本字节（`SEGMENT_VERSION` 为 0）、四个字节小端随机 CRC 种子。每条记录的小端头为八个字节的长度 `len`，后面紧跟 `len` 字节数据，再跟零至七个字节 `padding(len)`，合计为八的倍数；帧最末尾还有 4 字节 CRC32C。这里说“负载”是记录内层序列化的字节串，不是说它一定能被当作无源码的 JSON 直接读。`entry_size_disk` 把长度与补齐合并，运行索引不另外保存一次即可算出的 padding 与 CRC。长度按帧内实际数据量填，尾部补齐归到下一个八字节边界。

`size()` 若没有索引为八，否则取最后数据起点加长度、padding 与四字节校验；`capacity()` 是映射的总长度。`sufficient_capacity` 先扣头尾，再核对 `len + padding(len)`。以 len 为 3 的记录作例：八字节长度头加三字节正文、五字节补齐、四字节 CRC，共占二十字节；加八字节段头后整段需要二十八字节，初始容量须至少三十二字节（按八对齐）。后续记录必须重新检查余量，不能把前一笔示例容量当作真实配置。默认 `WalOptions` 的 `segment_capacity` 为 32 MiB，`segment_queue_len` 为 0，`retain_closed` 为 1；分配区里尚未用于记录的空间不计入 `size()`。加载旧段时据现有记录恢复水位，后续定位不会把空白当成一条零长度记录。

再看 `Wal` 持有：`open_segment: OpenSegment` 是当前可追加头，带 id 与 Segment；`closed_segments: Vec<ClosedSegment>` 中每项带 `start_index` 与 Segment；`creator: SegmentCreatorV2` 预造新段；`dir: File` 是目录文件或 Windows 锁代理；`flush: Option<JoinHandle<Result<()>>>` 保留切旧段时发起的写回任务；`retain_closed` 限制前缀截断至少要保留多少个关闭段。`open_segment_start_index` 把最后关闭段的起点加它的条数作为活跃段首条，所以序号先由同一对象的稳定顺序关联起来，文件内的 offset 只作段内寻址。

接着是 shard 的可写路径。`LockedWal` 是 `Arc<tokio::sync::Mutex<SerdeWal<OperationWithClockTag>>>`；`RecoverableWal` 将它和 `newest_clocks`、`oldest_clocks` 的互斥映射放在一起。`WalRawRecord<R>` 是 CBOR 的 `record: Vec<u8>` 加标记类型。更新队列里的 `OperationData` 有 `op_num`、可选的 `operation`（盒子保存时省内存）、回调 `sender`，以及等待修饰；繁重积压时可不把操作本体塞进每个队列消息，由日志序号再取。这样队列积压与 WAL 仍使用同一操作号，异步调度没有另生成一套业务身份。

## 怎么实现的

### 第一步：确认日志本身可打开

`Wal::open` 采用 `WalOptions::default()`，`Wal::with_options` 真正建对象。它在选定的目录打开并尝试独占文件锁：Unix 打开目录文件用于锁，Windows 创建代理 `.wal` 文件，不然无法像普通文件那样锁住目录。接着读取目录项。`open_dir_entry` 按连字符前缀解释文件：`tmp-` 是创建时的临时文件，会移除；`open-<id>` 以 id 排序；`closed-<start>` 把起点序号直接编进名字；其他名字被忽略，异常文件项返回错误。目录没有变成全量业务状态，它只放 WAL 的外观与回收状态。

### 第二步：验证旧段连续性，搭起读写骨架

`with_options` 先按 `start_index` 排关闭段，再验证无重叠且有连续覆盖：段过小则 `InvalidData`；中间缺东西则指出遗失了哪段条目；每通过一个段，`next_start_index` 增加它的 `len()`。扫描每个 `open` 文件的顺序是按 id，不假定目录返回顺序。非空的活跃候选要进行排序分派：如果遇到下一条已经写过内容的 open，前一个会被 `close_segment`，因为目录的持久化顺序可能落后于已经发生的改名；没有写入、又没有被选为当前活跃的其他空段交给 creator。这里 `closed_segments` 在设计上只保留已封存的前缀，而不是“尚未删除的就是关闭段”。

### 第三步：写入先用容量与范围作决定

`Wal::append` 的要求是该对象有独占可变借用，因此即使其他路径读段，也不能靠同一个未同步对象偷偷并发写入；外层 `Mutex` 则在异步调用间串行化写、读和 truncate。若当前足够容量，调用 `Segment::append`。`Segment::append` 先检查 `sufficient_capacity`，取当前 `size()` 作为新数据偏移，写小端长度，把字节抄到偏移后的映射并填尾，再以上一 `crc` 为初态计算这一帧的 CRC。索引附加数据地址，返回新条目的段内序号。`Wal` 再加当前段的绝对起始号；排队消息拿到的是绝对号而不是文件相对偏移。若记录大小使得非空段容不下，先 `retire_open_segment` 再针对空段执行 `ensure_capacity`，然后才真正进 append。

### 第四步：操作的提交与时钟解锁

`RecoverableWal::lock_and_write` 在取锁前编码 `WalRawRecord`。此后顺序取得 `newest_clocks` 的锁和对象的所有者 WAL guard；没有 `clock_tag` 就写；有时钟标签就先 `advance_clock_and_correct_tag`，如果调用被拒绝就返回 `ClockRejected` 而不写。写失败则恢复时钟状态，避免把没记账的更新当作远端已需要的版本。`lock_and_write` 的返回值是序号外加 `OwnedMutexGuard`，下发时 guard 保持到队列信号发出，以便两条操作不会在“已记账”与“已经可见给 worker”的缝隙中换序。这不是通用无锁日志，而是给 WAL delta 等读者留的一致交接。

### 第五步：worker 在应用前等什么、拒绝什么

`update_worker_internal` 接到 `Operation` 时：若调用者仍要等待反馈（`wait = sender.is_some()`），先 `wal.blocking_lock().flush()`，失败将作为服务错误送给反馈。这里实际是 `SerdeWal::flush`，再转 `Wal::flush_open_segment`；它不是重刷整个段集合。随后 `CollectionUpdater::update` 走 `apply` 的 `replay = false` 分支。`update_operation_lock` 和 `segments.acquire_updates_lock` 让同一时刻只有一个更新过程，并在段持有器内执行点操作、向量操作、payload 操作或命名向量/索引等。如果收到的是不携带正文本体的 `OperationData`，worker 通过 `read_raw_record(op_num)` 与 CBOR 解码再补回操作。

### 第六步：同一个号如何写进段

版本暂时不通过的两个守卫很关键。`Segment::handle_segment_version` 在段级版本 `self.version` 已大于 `op_num` 时先返回 `Ok(false)`，不执行闭包；`handle_point_version` 在定位到现存点、且 `internal_version` 大于此操作号时先返回未执行。点操作由 upsert 的每批流程找到已有写入位置，未命中的按 `upsert_points_impl` 的流程写入最小可追加段。执行成功后 `bump_segment_version(op_num)`，有点则还 `set_internal_version(..., op_num)`。这两个守卫允许段整体与个别点分别记录自己的进度：重放旧前缀时，已做过的结果不会仅因日志还在就被再写一遍，而版本更晚的更新也不会被旧记录覆盖。

### 第七步：什么时候能说“日志已安全少留一点”

`flush_worker_internal` 由定时循环触发。先从 `LockedWal` 取得 `SerdeWal::flush_async`，等待它返回；WAL 错误会 `report_optimizer_error` 后返回，不马上 ack。然后读 `applied_op_num`，用该上界描述这轮已经完成的段内应用，避免半个操作被冲管时把未落定的版本宣布为可回收。`flush_segments` 调用 `flush_all_up_to` 得到 `confirmed_version`，有 `failed_operation` 时还要取它与版本的最小值。时钟图在 ack 前尝试 `store_if_changed`，快照/传输若握有 pin，则由 `wal_ack_version` 把 ack 限制在第一个仍被需要版本之前。

### 第八步：WAL 自身的写回也是范围状态

`Segment::flush` 看 `flush_offset` 与 `size()`。相等时无事可做；小于时 `mmap.clone()` 后 `restrict(start, end - start)`，再 `view.flush`；若截断使旧水位大于当前尾部，走全量 `self.mmap.flush`。`flush_async` 先记录新水位再起线程来刷先前范围，`Wal::retire_open_segment` 中新旧交换之后，旧后台句柄 `join` 后才再发旧段 `flush_async`。这样切段不会因为两代写回同时压在同一旧映射上而丢失顺序。同步、后台和切段都不是“把 CRUD 请求从内存写到段里”的别名。

### 第九步：WAL 记录的几何布局不是排他分区

`Segment::create` 将传入容量以 `capacity & !7` 向下取整，少于八字节直接拒绝；文件在 `tmp-<文件名>` 建好，Unix 以 `ftruncate`、Windows 分配加 `set_len` 得到逻辑范围，映射并写魔数、版本及种子，先 `mmap.flush`，再原子改名。Windows 还针对该文件 `sync_all`。非 Windows 的 `create_segments` 对父目录执行 `sync_all`。`Segment::open` 不重新分配，读取文件长度并映射到同样对齐容量。日志程序说明目录同步交给调用者；不能把单个 `flush` 函数误读成一个全平台、跨目录元数据的完整耐久事务。

### 第十步：无意义的“再次读到”由 CRC 阻止

恢复读段时沿偏移向前判断头后范围与容量，把长度、正文、padding 交给 CRC32C，校验值还保存于尾。失败就停止建 `index`，后面的记录不会越过这一条去认领。该行为让删除尾部时的残留旧帧很难被当作新记录；随机种子限制重用的映射把更早文件的数据带回来。`Wal::prefix_truncate` 和删除整个文件的回收另有一套关系：它决定物理删除到哪段，不靠逐条比对新记录；正在刷的段、仍被使用的日志清单由 pin 以及 segment flush 确认来协调。

## 一次操作里数据怎么变

取磁盘上已经持久化到版本 10 的点 p，内存里的段最新操作号是 11，WAL 则已经记到 12。此时新来一个改 p 的请求，提交日志读到序号 13；更新队列中的 `op_num` 是 13，而不是“点 p 自带的版本”。在等待反馈的配置下一步是刷到 13 的 WAL 前缀，再让后台应用点变更：p 的旧值没被删掉重建，具备可替换写位置的段将它按新版本写入。若它与历史版本落到不同物理段，读侧会按版本归并；读的是当前值。号 12 可能属于仍在队列里的操作，未完成应用时 worker 不抢号 14 的活，避免在版本上把中间变更盖住。

磁盘一侧却更复杂：`confirmed_version` 是“段刷盘已确认”的号，不是“这条 WAL 已有”的号。段 11 以内已 durable，日志里却还可存在已经 durable 的 10；某个点自身版本更老也不能用来把 WAL 的 13 直接删掉。这时 `flush_segments` 会给出能确认的最大段进度，`WalAckPins` 再把上限压到任何使用者（如需要重读日志的快照或队列代理）尚未跨过的版本以下。于是这次写可先在日志成为持久行，再进入内存段，最终按后台段刷出的确认缩小 WAL 保留前缀；若在任意中间时刻进程挂掉，常见结果不是“状态丢了”，而是“恢复多做几次已被版本守卫拒绝的工作”。

确认窗口里先由日志留下意图，再让点值和向量结果可见；后台整理段时还要确认段内容已经报入持久存储，最后才允许删除。因此一次请求完成、磁盘上的段版本有一个数、日志里有一个更大的数，这三者不必同时发生。读不到刚确认的变更只能说明观察所在的阶段，不能单凭点值倒推日志已被清空。

这就是日志里“多出来的前缀”的存在价值：可以重复读，但不能假设删掉。它有 `flush_worker`、`retire_open_segment` 的异步回写，以及在通用 `Wal` 层由调用者显式触发的写入与刷回，三层的时间点不同；读者要从快照与段刷的顺序判断它的可回收性，而不是看进程当前读视图。若把每个成功点检查当成某项检查已经写盘，恢复路径便可能跳过需要的重做；若把一次成功重放当成又生成了一个版本，服务又可能覆盖后续更新。按两个边界区分，才能既解释掉电后状态从哪来，又解释重复那截日志为何没有产生新的数据。

## 关键取舍

**写前日志先记账换来了可恢复性，也换来重复工作。** 日志条目比应用状态多活一段时间，恢复必须重做未整合的操作；应用层的版本守卫把重复带来的代价放在可接受的范围。若没有幂等性，崩溃窗口里的“执行过又未刷盘”会产生重复插入或错误计数。

**有序分片胜过一个越来越大的文件。** `SegmentCreatorV2` 可创建多段，回收则可直接删除整段；这让空间复用有实际对象，但也要求名字与序号不会乱：`closed-<start_index>` 在打开时验证连续。每段元数据有容量，记录满时触发轮换，不靠人工按条数裁散日志。

**固定大小 mmap 写账对顺序追加有利。** 映射里长度、数据、padding、CRC 构成定长搭配，字段随位置寻址，不需要每读一条再做变长解析树。代价是对映射寿命、容量变更和后台 flush 的同步更敏感；`ensure_capacity` 必须先把旧映射刷回，再替换文件长度与映射，不能直接在原映射末端写入。

**确认靠边界而不是保险式整段重刷。** `flush_offset` 让常规同步只覆盖新的脏范围，不必重写每个已 durable 记录的页；截断等改变几何的情形仍要保守地走全范围。它优化的是 IO 范围，不是跳过必要顺序。

**隔离靠边界的两类破坏区分。** 打开段头非法是明确失败；尾部坏是停止接纳。两者在恢复上的取舍不同。取错了就更难把一份本来可读的前缀送进服务；把尾部失败也当致命又会让损坏局限在最后一小截时误伤可靠前缀。同时，接纳前缀不意味着把映射里不可信的字节擦掉，后续追加和回收自会改变实际字节。

## 边界与常见误解

- **“WAL 写入返回了，所以已经落盘。”** 不对。`SerdeWal::write` 只 `Wal::append`；同步持久性由 `flush` 或后台持久化路径提供。用户的等待条件、例行的 WAL 刷盘与段刷盘是不同的保证点。
- **“每条点操作各写 WAL 一条。”** `PointOperations::UpsertPoints` 在清除细节后的序列化里是一份整批操作；单次 append 是一条记录，批内许多点共享它。分离的一条 delete 是另一份操作，版本次序仍由同对象统一生成。
- **“轴上的版本就是每点版本。”** 日志号是更新操作的绝对号，点、内部编号、段整体跑在同一个相位的版本空间，但不是三种相等概念。段拒绝只说明它认为不必重复执行，并不代表日志记录本身失败。
- **“凡是数据进入 mmap 都 durable。”** mmap 提供写入路径；flush 才要求回写。没有写入、没有 flush 错误、关闭文件这些现象均不能替代显式 durable 语义。
- **“后台回收完全按 WAL 自身是否读到末尾。”** 不能。回收还要看段的持久版本以及 `WalAckPins` 有没有人仍借阅旧日志。对同一格式文件的其他工具不能取代 shard 的恢复协调。
- **“wal_capacity_mb 让段实际总是不超过该值。”** 配置乘 1024×1024 到 `WalOptions::segment_capacity`，常规装不下会切；但空段加一条过大的记录时，`ensure_capacity` 可单独增长。大记录通常占新段，不是一个普通记录可以跨过段续写。
- **“随机时标在每个操作里天然替代版本去重。”** 恢复使用 `op_num`；CBOR 内含的 clock tag 还有其他竞态和重放职责。重放顺序、段版本和时钟图不可被随意互换。

## 源码落点

| 想弄清的事 | 入口 | 读的路径 |
|---|---|---|
| 打开、校验关闭段、切段与选 open | `Wal::with_options`、`open_dir_entry`、`close_segment` | `lib/wal/src/lib.rs` |
| 写帧、校验与容量算式 | `Segment::append`、`size`、`sufficient_capacity`、`open` | `lib/wal/src/segment.rs` |
| 范围写回、映射查看、命名和删除 | `Segment::flush`、`MmapViewSync::flush` | `lib/wal/src/segment.rs`、`lib/wal/src/mmap_view_sync.rs` |
| 类型化日志、ack、时钟罐写入 | `SerdeWal`、`RecoverableWal::lock_and_write` | `lib/shard/src/wal.rs`、`lib/collection/src/wal_delta.rs` |
| 接入应用、反馈前 fanout 和段版本守卫 | `append_and_dispatch`、`update_worker_internal` | `lib/collection/src/shards/local_shard/shard_ops.rs`、`lib/collection/src/update_workers/update_worker.rs` |
| 刷 WAL 后刷段、再 ack | `flush_worker_internal`、`wal_ack_version` | `lib/collection/src/update_workers/flush_workers.rs` |
| 配置字段如何传到选项 | `WalConfig`、`WalOptions`、`Wal::append` | `lib/collection/src/config.rs`、`lib/wal/src/lib.rs` |

## 参考

- [通用 WAL 的打开、追加、截断、回收入口](D:/opensource-repos/vector/qdrant/lib/wal/src/lib.rs#L123-L292) 与 [磁盘布局说明](D:/opensource-repos/vector/qdrant/lib/wal/src/segment.rs#L50-L115)。
- [可恢复 WAL 的锁内写入与时钟回滚](D:/opensource-repos/vector/qdrant/lib/collection/src/wal_delta.rs#L47-L85)；[本地提交](D:/opensource-repos/vector/qdrant/lib/collection/src/shards/local_shard/shard_ops.rs#L100-L151)。
- [更新等待及段内版本检查](D:/opensource-repos/vector/qdrant/lib/collection/src/update_workers/update_worker.rs#L346-L385)、[段守卫](D:/opensource-repos/vector/qdrant/lib/segment/src/segment/segment_ops.rs#L590-L645)。
- [Qdrant 官方：将更新持久化到磁盘的配置](https://qdrant.tech/documentation/guides/configuration/)：从用户配置视角查看 WAL 与段刷写相关参数。
- [Qdrant 官方：源代码仓库](https://github.com/qdrant/qdrant)：结合本篇的源码位置与版本理解写入、段状态和恢复的边界。

## 与主核 / AI 的关系

对主核来说这条线给出一个很具体的持久性模板：**先留一条可重算的意图，再构造可变的派生状态，回收要等消费者已越过它**。日志去重不是靠“每条只跑一次”的幻想，而是让重算本身有可验证的版本规则。外部可观测状态若只暴露最新点值，就很难分辨 WAL、内存段、后台段刷与回收阶段；设计可观测接口时应该能看见至少这些不同证据边界。

<figure class="wiki-viz" data-viz="qdrant-wal-durable-order" data-kind="sequence-diagram" data-title="先记日志后应用：WAL 写入、刷盘与回收的时序"></figure>
<figure class="wiki-viz" data-viz="qdrant-wal-record-layout" data-kind="array-segments" data-title="单条 WAL 记录的 8 字节对齐布局与切段位置"></figure>
<figure class="wiki-viz" data-viz="qdrant-wal-crc-tail-cutoff" data-kind="flow-chart" data-title="CRC 不合、范围不够：为什么恢复只接纳连续前缀"></figure>
<figure class="wiki-viz" data-viz="qdrant-wal-page-cache" data-kind="cache-hierarchy" data-title="WAL 的写入层级：映射脏区、页缓存与持久介质"></figure>
<script>window.pageTabs = [[1, 0], [2, 0], [3, 0], [4, 0]];</script>

可视化阅读：[写入顺序、记录布局、CRC 截断与页缓存层级](_viz/qdrant-wal-durable-order.html)。

对 AI 工程，可以把它当作检索知识库的恢复约束：模型从向量库读出的结论只是某个时点的视图，后台整理索引、迁移节点或写入回执不意味着所有副本已同步到那个版本。若把这些版本显式传播到召回结果、工具调用结果或引用快照，agent 才能区分“内存里查到”“已经提交”和“可跨重启确认”。把这三层合并成一个布尔值，既会放大 AI 读到的陈旧性，也会在恢复时重复执行不可重试的外部动作。
