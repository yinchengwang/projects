---
project: postgres
feature: wal-insertion-and-write
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/xloginsert.c
    symbols: [XLogBeginInsert, XLogRegisterBuffer, XLogInsert]
  - path: src/backend/access/transam/xlog.c
    symbols: [XLogInsertRecord, XLogWrite, XLogFlush]
---

# WAL 记录插入与写出

<figure class="wiki-viz" data-viz="postgres-b01-wal-insertion-and-write" data-kind="flow-chart" data-title="WAL 记录插入与写出：预留、复制与 flush"></figure>

## 一句话职责


该机制把资源管理器描述的页变更和附带数据编码为可校验、可重放的 WAL record，并将其插入共享 WAL 缓冲区，按需写到持久存储。

构造层与共享插入层分工：`xloginsert.c` 接收主数据、buffer 引用及块附属数据，组装 record header、块描述、必要的 full-page image（FPI）和 CRC；`xlog.c` 为完整链表分配 WAL 逻辑空间、并发复制到共享 WAL buffer，并提供写出与 flush 路径。`XLogInsert` 返回 record 末端 LSN，可用于更新受影响数据页 LSN，遵守 WAL-before-data。

## 先讲个场景


一次 `UPDATE` 改了堆页上的一个元组。写这个页之前，PostgreSQL 必须先把它做了什么记到 WAL 里 —— 这是预写式日志的第一条规矩（WAL-before-data）：**没写进日志的页变化不能落盘**。
记录本身先被一条条拼起来：一个头（总长、事务号、上一条记录的地址、资源管理器编号与信息位、CRC）、若干个「我改了哪个文件的哪个块、改前是什么样」的块引用、再加一点该资源管理器自己定义的主数据。拼好之后，`XLogInsert` 要做的事是把它塞进共享内存里那圈 WAL 缓冲：
先向后端拿一把「插入锁」，从全局位置里**预留**出这条记录要的长度；然后按页把记录复制进缓冲区（一条记录可以跨很多页，每页开头有页头）；最后把这条记录的末端地址返回给调用方，它拿这个地址写进页的 LSN 里。
等事务提交时，`XLogFlush` 再把「到某个位置为止的 WAL」真正刷到磁盘上。因为很多后端在同时写，它需要先确认「在这之前的记录都已经复制完了」，然后拿一把写锁、把写与刷合并做、把同批等着提交的事务一起带过去。这一页讲的就是这条从「拼记录」到「刷盘」的路径。

## 数据结构长什么样


### `XLogRecord` 与它的布局

`XLogRecord` 的字段：`uint32 xl_tot_len`、`TransactionId xl_xid`、`XLogRecPtr xl_prev`、`uint8 xl_info`、`RmgrId xl_rmid`、两个填充字节（要填零）、`pg_crc32c xl_crc`。`SizeOfXLogRecord` 是 `offsetof(XLogRecord, xl_crc) + sizeof(pg_crc32c)`。头之后紧跟 `XLogRecordBlockHeader`（零个或多个）、`XLogRecordDataHeader[Short|Long]`、块数据、主数据；每个块头与数据头都以一个 1 字节的 `id` 开头，用来在两种结构间区分。

`xl_tot_len` 是整个记录的长度；文件位置注释说「`XLogRecord` 总是从 MAXALIGN 边界开始，但之后的字段不对齐」。记录总长上限是 `XLogRecordMaxSize = 1020 * 1024 * 1024`（给 XLogReader 留余量）。

### `XLogCtlInsert`：全局位置与重做点

字段：`slock_t insertpos_lck`、`uint64 CurrBytePos`、`uint64 PrevBytePos`、`char pad[PG_CACHE_LINE_SIZE]`、`XLogRecPtr RedoRecPtr`、`bool fullPageWrites`、`int runningBackups`、`XLogRecPtr lastBackupStart`、`WALInsertLockPadded *WALInsertLocks`。

`insertpos_lck` 只保护 `CurrBytePos` 与 `PrevBytePos` —— 注释说这两个字段是「极度竞争」的，所以专门用一段 `pad` 把它们与 `RedoRecPtr` 等隔到不同缓存行，免得读 `RedoRecPtr` 时把这条缓存行带脏。`RedoRecPtr`、`fullPageWrites` 的读写规则是：读要持有某一把插入锁，改要持有**全部**插入锁。

### 插入锁与进度槽

`NUM_XLOGINSERT_LOCKS` 是 8（源码注释：更多锁能并行更多插入，但 flush 要遍历所有锁，会多一点 CPU）。每把锁由一个 `LWLock` 加一个「已经插到哪」的 `insertingAt` 组成 —— flush 正是靠读这个值知道「能不能把这一页刷出去」。

### `XLogwrtRqst` / `XLogwrtResult`

`XLogwrtRqst{ XLogRecPtr Write; XLogRecPtr Flush; }` 是「请求刷到哪」，`XLogwrtResult{ Write; Flush; }` 是「实际到哪」。二者都以「最后字节 + 1」表示。全局还有原子量 `logInsertResult`、`logWriteResult`、`logFlushResult` 记录三个水位。### 两种坐标为什么不能合成一种

WAL 缓冲是一圈固定大小的页，每页开头还要放页头（段首的页头更长，因为要带系统标识、段大小、页大小三个字段）。如果直接用 LSN 当全局游标，那么每预留一条记录都要先知道「这个位置离页尾还有多少、够不够放页头、要不要跳过」，换算必须在锁里做，临界区就变长了。源码的做法是另设一套「可用字节位置」：它把页头占的空间全部刨掉，只数真正能放记录字节的部分。于是预留就退化成一次加法，换算成真正的 LSN 放到锁外去做。

反方向的换算也需要：读的一方拿着一个 LSN，要能算出它对应的可用字节位置。两个方向的函数互为逆运算，源码在断言里反复校核它们的一致性 —— 这类坐标换算一旦有偏差，症状会出现在很远的地方（比如一条记录被写到另一页上），所以宁可多花断言。

### 记录内部的三种「段」

一条记录在字节上由三类东西串起来：头（固定大小）、块引用（每块一个头，可能还跟一个镜像头）、数据（块数据与主数据）。头里有一个总长字段，所以读的一方先读头就知道整条有多长，不用逐段猜；块头里又各自带长度，所以能一段段跳过去。这种「每层自带长度」的格式让解析器可以从任意一条记录的起点独立地把它切开，不必依赖前后的上下文 —— 恢复时正是这样一条条往前走的。

### 页头里的两个标志

`XLP_FIRST_IS_CONTRECORD` 表示这一页的第一个字节不是新记录的开头，而是上一条记录的续页；配合 `xlp_rem_len`（上一条还剩多少字节）就能把接续关系恢复出来。`XLP_LONG_HEADER` 表示这是某个段的首页，后面还跟着长页头。`XLP_FIRST_IS_OVERWRITE_CONTRECORD` 是另一个标志，用于「上一页的续页被新的一页覆盖」的情形。页头里还有 `xlp_pageaddr`（这一页自身的地址）与 `xlp_tli`（时间线），恢复时用它们做自检。

## 机制是什么



构造层与共享插入层分工：`xloginsert.c` 接收主数据、buffer 引用及块附属数据，组装 record header、块描述、必要的 full-page image（FPI）和 CRC；`xlog.c` 为完整链表分配 WAL 逻辑空间、并发复制到共享 WAL buffer，并提供写出与 flush 路径。`XLogInsert` 返回 record 末端 LSN，可用于更新受影响数据页 LSN，遵守 WAL-before-data。

这页只解释 record 组装、插入、WAL buffer 及基础写出/flush，不负责 checkpoint 如何选择 REDO 点、刷脏页和更新控制文件（见 b02），也不负责启动恢复中的 record reader、redo 执行或归档取回。调用方持有并锁定修改中的数据页；WAL 层记录其身份和变化，不替代 buffer 内容锁或事务提交状态语义。

这页只解释 record 组装、插入、WAL buffer 及基础写出/flush，不负责 checkpoint 如何选择 REDO 点、刷脏页和更新控制文件（见 b02），也不负责启动恢复中的 record reader、redo 执行或归档取回。调用方持有并锁定修改中的数据页；WAL 层记录其身份和变化，不替代 buffer 内容锁或事务提交状态语义。

把插入过程拆开看就是三步：**预留**（在自旋锁下把全局字节位置往后推，得到这条记录的 LSN 区间）、**复制**（按页把字节链拷进缓冲区，跨页时写续页标记）、**发布**（更新 flush 能看到的进度）。前一步是串行的，后两步可以并行 —— 这是整个 WAL 插入设计里最要紧的一句话。

flush 是另一条路径：它要确认「目标之前的复制都做完了」，再拿写锁把写与刷一次做完。因为很多后端同时提交，它还会把同批的请求合并进去 —— 也就是 group commit。

一句话把三层的分工记住：`xloginsert.c` 管「记什么」（把调用方注册的块与数据编成字节链、决定要不要整页镜像、算校验和），`xlog.c` 的插入路径管「记在哪」（预留、复制、发布进度），`xlog.c` 的写出路径管「什么时候算数」（等到目标之前的复制完成，再把缓冲写到磁盘并同步）。三者之间只通过位置（LSN 与字节位置）和进度（每把插入锁的已复制位置）打交道，这也是它们能分别并发、分别验证的原因。

## 怎么实现的


1. 调用方以 `XLogBeginInsert` 开始一次后端私有构造，随后用 `XLogRegisterBuffer` 登记页块身份、页内容和 flags，并以注册 data 接口提供主数据/块数据。`registered_buffer` 保存 `RelFileLocator`、fork、block、page、flags 及块数据链；一般需在关键区外预留额外数组空间。
2. `XLogInsert` 的 `XLogRecordAssemble` 把注册内容转换为 `XLogRecData` 链。它依据 REDO 点及 full-page-write 状态判断是否需要 FPI；标准页在页头空间边界有效时可省略零填充空洞，且可按配置尝试压缩。块头记录 FPI 是否需应用、块载荷长度及 relation/block 身份；记录长度受 `XLogRecordMaxSize` 限制，数据 CRC 在插入层填好前序链后补齐。
3. `XLogInsertRecord` 在关键区先取得一把 WAL insertion LWLock。该共享锁组允许其他后端并行复制各自记录；短暂持有的 `insertpos_lck` 仅保护 `CurrBytePos` / `PrevBytePos`，将已对齐的记录长度从可用 WAL byte 位置预留出来，再换算成包含页头跳过规则的 LSN。
4. 预留后，`CopyXLogRecordToWAL` 根据记录流跨越 WAL 页时切片复制，并在续页写入 continuation 标记与剩余长度。首次初始化或回收 WAL buffer slot 由 `AdvanceXLInsertBuffer` / `GetXLogBuffer` 协作；必要的页映射变更受 `WALBufMappingLock` 保护。写入者通过每把 insertion lock 的 `insertingAt` 发布进度，避免 flush 把未完整复制的数据当作可写数据。
5. `XLogFlush` 对目标 LSN 做快速已刷检查；否则在拿 `WALWriteLock` 前调用 `WaitXLogInsertionsToFinish` 等待目标之前的在途插入完成。写出请求可以合并后来追加的数据，只有持有写锁的写者调用 `XLogWrite` 将 WAL buffer 写入段文件并按同步方法执行 fsync；写出失败在关键区转为 PANIC。flush 完成后推进共享写/刷结果并唤醒等待者。恢复期间不执行普通 WAL flush，而更新最小恢复点。

1. 调用方以 `XLogBeginInsert` 开始一次后端私有构造，随后用 `XLogRegisterBuffer` 登记页块身份、页内容和 flags，并以注册 data 接口提供主数据/块数据。`registered_buffer` 保存 `RelFileLocator`、fork、block、page、flags 及块数据链；一般需在关键区外预留额外数组空间。
2. `XLogInsert` 的 `XLogRecordAssemble` 把注册内容转换为 `XLogRecData` 链。它依据 REDO 点及 full-page-write 状态判断是否需要 FPI；标准页在页头空间边界有效时可省略零填充空洞，且可按配置尝试压缩。块头记录 FPI 是否需应用、块载荷长度及 relation/block 身份；记录长度受 `XLogRecordMaxSize` 限制，数据 CRC 在插入层填好前序链后补齐。
3. `XLogInsertRecord` 在关键区先取得一把 WAL insertion LWLock。该共享锁组允许其他后端并行复制各自记录；短暂持有的 `insertpos_lck` 仅保护 `CurrBytePos` / `PrevBytePos`，将已对齐的记录长度从可用 WAL byte 位置预留出来，再换算成包含页头跳过规则的 LSN。
4. 预留后，`CopyXLogRecordToWAL` 根据记录流跨越 WAL 页时切片复制，并在续页写入 continuation 标记与剩余长度。首次初始化或回收 WAL buffer slot 由 `AdvanceXLInsertBuffer` / `GetXLogBuffer` 协作；必要的页映射变更受 `WALBufMappingLock` 保护。写入者通过每把 insertion lock 的 `insertingAt` 发布进度，避免 flush 把未完整复制的数据当作可写数据。
5. `XLogFlush` 对目标 LSN 做快速已刷检查；否则在拿 `WALWriteLock` 前调用 `WaitXLogInsertionsToFinish` 等待目标之前的在途插入完成。写出请求可以合并后来追加的数据，只有持有写锁的写者调用 `XLogWrite` 将 WAL buffer 写入段文件并按同步方法执行 fsync；写出失败在关键区转为 PANIC。flush 完成后推进共享写/刷结果并唤醒等待者。恢复期间不执行普通 WAL flush，而更新最小恢复点。

## 一次操作里数据怎么变


### 一次 `XLogInsertRecord`

先做特殊判定：若 `xl_rmid == RM_XLOG_ID` 且 `info == XLOG_SWITCH` 或 `XLOG_CHECKPOINT_REDO`，走特殊的插入类别（这两个要拿全部插入锁）。然后 `START_CRIT_SECTION()`。普通记录：`WALInsertLockAcquire()` 拿一把插入锁；若 `RedoRecPtr != Insert->RedoRecPtr` 更新本地值；重算 `doPageWrites = Insert->fullPageWrites || Insert->runningBackups > 0`；若发现某个页现在需要整页镜像而调用方之前没做，就放锁、结束临界区、返回 `InvalidXLogRecPtr` 让上层**重新组装**。否则 `ReserveXLogInsertLocation(rechdr->xl_tot_len, &StartPos, &EndPos, &rechdr->xl_prev)` 预留并填 `xl_prev`。

预留完 `xl_prev` 有了，才能算头部的 CRC：`COMP_CRC32C` 覆盖到 `xl_crc` 之前的所有字节。然后 `CopyXLogRecordToWAL(rechdr->xl_tot_len, isSwitch, rdata, StartPos, EndPos, insertTLI)` 把记录拷进缓冲。完了 `WALInsertLockRelease()`、`END_CRIT_SECTION()`；若跨了页（`StartPos / XLOG_BLCKSZ != EndPos / XLOG_BLCKSZ`），在 `info_lck` 下把全局 `LogwrtRqst.Write` 推到 `EndPos`。

### 一次 `CopyXLogRecordToWAL` 的跨页

`currpos = GetXLogBuffer(CurrPos, tli)`，`freespace = INSERT_FREESPACE(CurrPos)`。对每段 `rdata`：若 `rdata_len > freespace`，`memcpy` 填满本页，`CurrPos += freespace`，`GetXLogBuffer` 取下一页的指针，然后 `pagehdr = (XLogPageHeader) currpos`、`pagehdr->xlp_rem_len = write_len - written`、`pagehdr->xlp_info |= XLP_FIRST_IS_CONTRECORD`，跳过页头（段首用 `SizeOfXLogLongPHD`，否则 `SizeOfXLogShortPHD`），重算 `freespace`，继续。最后断言 `written == write_len`。

### 一次 `XLogFlush`

`!XLogInsertAllowed()` 时只调 `UpdateMinRecoveryPoint(record, false)` 并返回。否则若 `record <= LogwrtResult.Flush` 立即返回。`START_CRIT_SECTION()` 后进入循环：`RefreshXLogWriteResult`；若已满足就退出；把 `WriteRqstPtr` 与 `LogwrtRqst.Write` 取大；`insertpos = WaitXLogInsertionsToFinish(WriteRqstPtr)`；`LWLockAcquireOrWait(WALWriteLock, LW_EXCLUSIVE)` 失败就 `continue`（别人可能已经替我们刷了）；拿到锁再查一次是否已满足；若 `CommitDelay > 0 && enableFsync && MinimumActiveBackends(CommitSiblings)` 就 `pg_usleep(CommitDelay)`；然后 `insertpos = WaitXLogInsertionsToFinish(insertpos)`（只推进，不等）；`WriteRqst.Write = WriteRqst.Flush = insertpos`；`XLogWrite(...)`；放锁、退出。

最后唤醒 `WalSndWakeupProcessRequests` 与 `WaitLSNWakeup`，若 `LogwrtResult.Flush < record` 就 `elog(ERROR, "xlog flush request ... is not satisfied")`。### 等待函数到底在等谁

`WaitXLogInsertionsToFinish` 的入参是一个目标位置。它先读全局的「已插入到哪」这个原子量，若目标已经在它之前，直接返回 —— 说明目标之前的记录都完整复制好了。否则它读当前预留到的位置，把「要等的上界」定在那里（因为还没被预留的位置上不可能有记录）。然后它遍历那八把插入锁，对每一把读对方的进度：如果某个持有者正插在目标之前，就等它把进度推过去。等完再以单调递增的方式把全局的「已插入到哪」往前推。

这里有一个重要的次序约束：等待必须在拿到写锁**之前**做。原因在源码注释里写得很清楚 —— 一个正在插入的进程可能在取 WAL 缓冲页时发现这一页已经被回收，于是需要回收者去拿写锁把旧页刷出去；如果写者拿着写锁去等插入者，就成了死锁。所以「先等插入、再拿写锁」不是风格问题，而是避免环形等待的必要条件。

拿到写锁之后那次再调用则不同：那时只是想让位置再往前一点、顺带把新来的记录也刷上，并不真的等谁 —— 因为此前已经确认过，在那一刻之前没有在途插入。

### 预留与复制之间的空档

从预留成功到复制完成，中间是有一段时间的。这段时间里，全局的「已预留到哪」已经前进了，但缓冲区里对应的字节可能还是上一轮的旧内容。如果此时有人按「已预留」的位置去刷盘，就会把垃圾写出去。所以进度分成两层：一层是预留位置（自旋锁下更新的那个数），一层是每把插入锁的「已复制到哪」。刷盘只看后者，而前者只用来决定「最多可能刷到哪」。这正好解释了为什么需要那八把锁各自维护一个进度，而不是共用一个全局进度 —— 每个插入者只知道自己的那段复制完了。

## 边界与常见误解


- 以为记录插进去就落盘了：插入只是复制进共享的 WAL 缓冲；落盘要等 `XLogFlush`（或在后台写进程的定时写出）。
- 以为整条插入过程要一把全局锁：只有预留位置那一小段是自旋锁；复制是并行的，每把插入锁只保护自己的进度。
- 以为 `NUM_XLOGINSERT_LOCKS` 越多越好：源码注释明说 flush 要遍历全部锁，多加会拖慢那条路径。
- 以为 flush 要等所有在进行的插入：只等比目标 LSN 更早的那些（`insertingAt < upto`），之后的不管。
- 以为 flush 期间不允许新的插入：可以，而且 `XLogFlush` 拿到写锁后还会再「向前推进一次」把新来的也带上。
- 以为 `XLogFlush` 在恢复期也刷 WAL：不会。它改去更新最小恢复点（因为恢复期不写新 WAL）。
- 以为 `doPageWrites` 变了只会影响以后的记录：`XLogInsertRecord` 会要求调用方重来一次，这正是它返回 `InvalidXLogRecPtr` 的原因。
- 以为 `CurrBytePos` 就是 LSN：它是「可用字节位置」，不含页头；两者之间的换算由 `XLogBytePosToRecPtr` 与 `XLogRecPtrToBytePos` 完成。
- 以为记录可以随意跨页：跨页时必须写续页头（剩余长度 + `XLP_FIRST_IS_CONTRECORD`），读的一方靠它把记录接起来。
- 以为 `xl_prev` 是调用方填的：是插入层在预留位置时填的（`PrevPtr`）。
- 以为 CRC 在组好记录后就算：得等 `xl_prev` 填上再算，所以它是在插入锁下算的。

## 关键取舍


- **预留串行、复制并行（源码事实）**：`ReserveXLogInsertLocation` 在短自旋锁区内更新全局 byte 指针，避免将整条 record 复制序列化；代价是仍要协调位置和按页空间映射。若整个插入全程使用单一全局互斥锁，竞争热点会覆盖大块内存复制。
- **有限多把 insertion locks（源码事实）**：`NUM_XLOGINSERT_LOCKS` 在 `xlog.c` 定义为 8；它分散并发插入竞争，但 flush 前需遍历进度槽等待。取更多槽可提高并行空间，却增加 flush 检查开销；这是源码注释陈述的权衡。
- **等待指定 LSN 前的插入，不是等待所有写者（源码事实）**：`WaitXLogInsertionsToFinish` 读取每锁 `insertingAt`，并在持有 `WALWriteLock` 前等待，以避免插入者因淘汰旧 WAL buffer 反过来需要该写锁而死锁。非目标尾部插入可继续，不必把所有后续记录都纳入等待。
- **一次 flush 尝试可顺带刷更多 WAL（源码事实）**：`XLogFlush` 允许在拿到写锁后推进请求边界，并在提交路径可配置延迟以凑 group commit；减少 fsync 次数的代价是个别事务确认延迟增加。`RecordTransactionCommit` 在 `xact.c` 是提交持久化请求的实际调用路径；不要把“record 已插入”说成“事务已持久提交”。

- **预留串行、复制并行（源码事实）**：`ReserveXLogInsertLocation` 在短自旋锁区内更新全局 byte 指针，避免将整条 record 复制序列化；代价是仍要协调位置和按页空间映射。若整个插入全程使用单一全局互斥锁，竞争热点会覆盖大块内存复制。
- **有限多把 insertion locks（源码事实）**：`NUM_XLOGINSERT_LOCKS` 在 `xlog.c` 定义为 8；它分散并发插入竞争，但 flush 前需遍历进度槽等待。取更多槽可提高并行空间，却增加 flush 检查开销；这是源码注释陈述的权衡。
- **等待指定 LSN 前的插入，不是等待所有写者（源码事实）**：`WaitXLogInsertionsToFinish` 读取每锁 `insertingAt`，并在持有 `WALWriteLock` 前等待，以避免插入者因淘汰旧 WAL buffer 反过来需要该写锁而死锁。非目标尾部插入可继续，不必把所有后续记录都纳入等待。
- **一次 flush 尝试可顺带刷更多 WAL（源码事实）**：`XLogFlush` 允许在拿到写锁后推进请求边界，并在提交路径可配置延迟以凑 group commit；减少 fsync 次数的代价是个别事务确认延迟增加。
- **可用字节位置与 LSN 两种坐标**：锁下只做加法，换算（含页头）在锁外；代价是要有两套换算函数并互相校核。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/transam/xloginsert.c` | `XLogBeginInsert` | 校验当前不在恢复且本次构造未重复开始，建立私有构造状态 |
| `src/backend/access/transam/xloginsert.c` | `XLogRegisterBuffer` | 把已修改页的逻辑块身份、页指针与 image/data flags 登记为块引用 |
| `src/backend/access/transam/xloginsert.c` | `XLogInsert` | 汇总注册数据、生成 record 并调用低层插入；返回记录末端 LSN |
| `src/backend/access/transam/xlog.c` | `XLogInsertRecord` | 校验 full-page-write 竞态，预留 WAL 位置并协调并行复制 |
| `src/backend/access/transam/xlog.c` | `XLogWrite` | 在 `WALWriteLock` 下将共享 WAL buffer 写入 WAL 段并处理同步请求 |
| `src/backend/access/transam/xlog.c` | `XLogFlush` | 等待目标区域插入完成并保证目标 LSN 已刷到持久存储 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/access/transam/xloginsert.c` | `XLogBeginInsert` | 开始构造一条记录 |
| `src/backend/access/transam/xloginsert.c` | `XLogRegisterBuffer` | 登记被修改的页与 flags |
| `src/backend/access/transam/xloginsert.c` | `XLogInsert` | 组装、校验并交给插入层 |
| `src/backend/access/transam/xlog.c` | `XLogInsertRecord` | 拿插入锁、预留、复制、发布 |
| `src/backend/access/transam/xlog.c` | `ReserveXLogInsertLocation` | 自旋锁下推进 CurrBytePos/PrevBytePos |
| `src/backend/access/transam/xlog.c` | `CopyXLogRecordToWAL` | 按页切片复制并写续页头 |
| `src/backend/access/transam/xlog.c` | `WaitXLogInsertionsToFinish` | 逐插入锁等待目标之前的复制完成 |
| `src/backend/access/transam/xlog.c` | `XLogFlush` / `XLogWrite` | 刷到指定 LSN，一次写与同步 |

## 与主核 / AI 的关系


暂无直接对应。阅读主核日志路径时，可借鉴“先建稳定记录、再发布位置、最后建立持久化屏障”的区分，但不能把主核自身的 WAL、buffer 或事务语义等同 PostgreSQL 实现。

WAL 插入是一个「先预约后施工」的经典模型：预约必须串行、施工可以并行、验收（flush）要等施工完成。这个模型对任何「有序追加 + 多方并发写 + 消费方按序读」的系统都适用。它关于「WAL 先行于数据页」的约束，是一切崩溃后能恢复的前提。

## 参考


- [PostgreSQL 文档：WAL 简介](https://www.postgresql.org/docs/current/wal-intro.html) —— 说明 WAL 先行写入与数据文件恢复的基本约束。
- [PostgreSQL 官方源码：xloginsert.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xloginsert.c) —— 支撑 record 组装、块引用及 full-page image 的实现事实。
- [PostgreSQL 官方源码：xlog.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlog.c) —— 支撑插入位置预留、并发复制与 flush 顺序。

- [PostgreSQL 官方文档：预写式日志（WAL）](https://www.postgresql.org/docs/current/wal.html)
- [PostgreSQL 官方文档：WAL 配置参数](https://www.postgresql.org/docs/current/runtime-config-wal.html)
- [PostgreSQL 源码：xlog.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlog.c)
- [PostgreSQL 源码：xloginsert.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xloginsert.c)

