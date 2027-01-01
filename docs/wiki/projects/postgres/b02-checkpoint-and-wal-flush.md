---
project: postgres
feature: checkpoint-and-wal-flush
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/xlog.c
    symbols: [CreateCheckPoint, CheckPointGuts, XLogFlush]
---

# Checkpoint 与持久化屏障

<figure class="wiki-viz" data-viz="postgres-b02-checkpoint-and-wal-flush" data-kind="flow-chart" data-title="Checkpoint 与持久化屏障：REDO 点、刷盘与完成记录"></figure>

## 一句话职责


Checkpoint 将一组已确定 REDO 起点的事务与数据页状态推进到可安全重启的磁盘边界，并持久保存该边界。

Checkpoint 并非单纯的 WAL flush：它在检查点记录中保存恢复所需的事务分配、timeline、MultiXact、校验状态等摘要，并使共享内存中的脏数据页和 SLRU 页写出、同步后，再发布完成记录和控制文件指针。崩溃恢复从该 REDO 位置向前重放，避免从 WAL 起始处扫描。

用一句话说：它把「恰好在这个位置，磁盘上的一切都已经被刷新到某个已知状态」变成一句可验证的承诺，并在控制文件里留下凭据。

## 先讲个场景


数据库跑了几个小时，缓冲池里全是脏页。这时候断电，重启后要从哪里开始重放？如果从最早的一段 WAL 扫起，可能要重放几个小时；所以系统会周期性地做一次 **checkpoint**：把所有脏的数据页、事务状态页（CLOG、SUBTRANS、MultiXact 等）刷到磁盘并同步，然后在 WAL 里写下一条 checkpoint 记录，里面带着「从这个位置开始重放就够了」以及恢复时需要的那些全局计数器（下一个事务号、下一个多事务号、时间线、整页写入开关等）。同时把这条记录的位置和这份快照复制进控制文件。
难点在于：**在线 checkpoint 跑的时候，别的事务还在写 WAL**。如果一上来就把全局位置冻住、等几分钟刷完盘再放开，整个库就不用干活了。PostgreSQL 的办法是把 checkpoint 拆成两半：先写一条特殊的「REDO 记录」，把它的位置定为新的重放起点，然后**放开插入锁**去做长时间的 I/O；最后再写一条「完成记录」并刷新它。中间的这段时间里，数据页的写入照常进行，而 REDO 点之前的那部分历史已经可以被「这一轮刷盘」完全覆盖 —— 这正是恢复时能够放心从 REDO 点开始的前提。
这一页讲的是 checkpoint 的编排：它什么时候写什么记录、刷哪些东西、在哪两个地方必须停下来等别人、以及为什么等到最后才能动控制文件。记录怎么构造与插入在 b01 已经讲过，启动恢复怎么读这些记录在 b03。

## 数据结构长什么样


### `CheckPoint` 结构

`CheckPoint`（定义在 `pg_control.h`）是 checkpoint 记录的主体，也是控制文件里 `checkPointCopy` 的内容。字段可以分成四组：

- **重放起点与身份**：`XLogRecPtr redo`、`TimeLineID ThisTimeLineID`、`TimeLineID PrevTimeLineID`；
- **运行配置**：`bool fullPageWrites`、`int wal_level`、`bool logicalDecodingEnabled`、`dataChecksumState`；
- **全局计数器**：`FullTransactionId nextXid`、`Oid8 nextOid`、`MultiXactId nextMulti`、`MultiXactOffset nextMultiOffset`、`TransactionId oldestXid`、`Oid oldestXidDB`、`MultiXactId oldestMulti`、`Oid oldestMultiDB`、`TransactionId oldestCommitTsXid`、`TransactionId newestCommitTsXid`；
- **时间与热备**：`pg_time_t time`、`TransactionId oldestActiveXid`。

其中 `oldestXid` 是集群范围最小的冻结边界，`oldestMulti` 同理 —— 恢复时靠它们知道哪些事务号还可能需要查状态。`nextOid` 在在线 checkpoint 里还要加上当前的 `oidCount`（因为 OID 是按块预留的）。

### 控制文件里的两个位置

控制文件里存的是 `ControlFile->checkPoint`（checkpoint 记录**起点**的 LSN，也就是 `ProcLastRecPtr`）与 `ControlFile->checkPointCopy`（上面那份快照的副本）。恢复时启动进程读控制文件，从 `checkPointCopy.redo` 开始重放。注意「记录的位置」与「重放起点」是两个不同的 LSN：在线 checkpoint 的重放起点是那条 REDO 记录的起点，比完成记录早很多。

### 两个记录类型

`XLOG_CHECKPOINT_REDO` 只带一个 `xl_checkpoint_redo` 结构，里面是 `wal_level` 与 `data_checksum_version`。`XLOG_CHECKPOINT_ONLINE` / `XLOG_CHECKPOINT_SHUTDOWN` 带整个 `CheckPoint` 结构。`XLogInsertRecord` 对 `XLOG_CHECKPOINT_REDO` 有特殊处理：它属于「特殊插入类别」，要用全部插入锁，并且在预留位置之后把共享的 `Insert->RedoRecPtr` 直接设成这条记录的起点。

### 等待标记

每个后端进程的 `PGPROC` 里有一个 `int delayChkptFlags`。`DELAY_CHKPT_START` 表示「我正在做一件必须在 checkpoint 的 REDO 边界一侧完成的事」；`DELAY_CHKPT_COMPLETE` 表示同一件事在完成侧。`DELAY_CHKPT_IN_COMMIT` 是前者的变体，用在提交路径上。checkpoint 通过 `GetVirtualXIDsDelayingChkpt` 拿到所有带这些标记的虚拟事务号，再循环检查它们是否还在。

### 刷盘范围

`CheckPointGuts` 的清单就是「持久化屏障要覆盖的全部东西」：关系映射、复制源、CLOG、提交时间、SUBTRANS、MultiXact、谓词锁、共享缓冲池，加上排队中的 fsync 请求，以及复制槽、逻辑快照、逻辑重写映射、两阶段事务状态。凡是不在这张清单上的东西，恢复时必须能靠重放 WAL 重建出来。### 三种 checkpoint 记录的差别

`XLOG_CHECKPOINT_SHUTDOWN` 带完整的 `CheckPoint` 结构，它在数据库干净关闭时写下，恢复时读它就能直接判断「上次是正常关机」。`XLOG_CHECKPOINT_ONLINE` 同样带完整结构，是正常运行时周期写下的；它的 `redo` 字段指向更早的那条 REDO 记录。`XLOG_CHECKPOINT_REDO` 只带一个很小的 `xl_checkpoint_redo`，作用是「把 REDO 点钉在 WAL 里」—— 它本身没有刷新数据页的含义，只是让重放从它开始。

这三分有个直接后果：重放时读到一条 checkpoint 记录，可以先把它的 `redo` 位置设成「从这里继续」，但真正判断「这一轮 checkpoint 是否完成」要看的是完成记录是否落盘。控制文件里的 `checkPoint` 与 `checkPointCopy` 也是只有完成之后才更新，所以崩溃时读到的是**上一个**完成的 checkpoint，然后从它的 redo 重放 —— 多放一些，不会少放。

### 与 checkpoint 相关的全局变量

`XLogCtl` 里有一份 `RedoRecPtr`（`info_lck` 保护的副本）与 `Insert->RedoRecPtr`（插入锁保护的权威值），读取规则与 b01 里说的一致：读 RedoRecPtr 要持有插入锁。另有 `CheckPointSegments` 与 `CheckPointDistanceEstimate`（滑动估计的 checkpoint 间隔），它们决定「写到多少个段之后该提醒做一次 checkpoint」。`fullPageWrites` 也与此同时被写进 checkpoint 快照，保证恢复时知道当时的 `full_page_writes` 设置。

## 机制是什么



Checkpoint 并非单纯的 WAL flush：它在检查点记录中保存恢复所需的事务分配、timeline、MultiXact、校验状态等摘要，并使共享内存中的脏数据页和 SLRU 页写出、同步后，再发布完成记录和控制文件指针。崩溃恢复从该 REDO 位置向前重放，避免从 WAL 起始处扫描。

本页只负责 checkpoint 编排及持久化屏障，不重复讲 record 的构造与插入细节（见 b01），也不负责启动 redo 的记录读取和执行（见 b03）。在线 checkpoint 期间允许新的 WAL 插入，因此它通过先确定 REDO 起点、释放插入锁、刷数据、完成 checkpoint 的顺序建立一致性；关机 checkpoint 则可禁止并发 WAL 插入。

checkpoint 的编排可以概括成「两端短、中间长」：开头在临界区与全部插入锁下拍快照并定下 REDO 点（在线时写一条 REDO 记录），中间在临界区外做大量 I/O 刷脏页与状态页，结尾再进临界区写完成记录、刷它、更新控制文件。两处等待（`DELAY_CHKPT_START` 与 `DELAY_CHKPT_COMPLETE`）用来把「提交记录在 REDO 点之前、提交状态更新在刷盘之后」这种跨边界的危险窗口堵上。关机检查点没有并发写者，因而省掉 REDO 记录，直接以下一条记录的位置为起点。

持久化屏障这个词需要解释一下。checkpoint 的「完成记录」写进 WAL 并刷盘，只保证这一条记录本身在磁盘上；真正让恢复可以少重放的，是**在它之前**的那批数据页已经全部落盘。所以代码里的顺序是：先把 `CheckPointGuts` 刷的所有东西写完并同步，再写完成记录、刷它，最后才更新控制文件里的指针。三者缺一不可 —— 页没刷完就写完成记录，恢复会以为这些页已经是新状态而跳过重放；完成记录没刷就改控制文件，崩溃后控制文件可能指向一条不存在的记录。

另一件容易被忽视的事是 checkpoint 对「脏页什么时候可以丢」的影响。checkpoint 进行时，缓冲池里的一个页即使被写出去了也不能立刻标记为干净 —— 因为写出去的过程中它可能又被改脏。所以缓冲池用的是「记住这一轮 checkpoint 的进度」的做法：每个脏页记着它第一次被弄脏时的 LSN，只有这个 LSN 早于 checkpoint 的起点，写出去之后才可以放心地算干净。

## 怎么实现的




1. `CreateCheckPoint` 先运行 `SyncPreCheckpoint`，然后在关键区检查是否需要跳过空闲系统的重复 checkpoint；获取必要事务、时间线和 WAL 状态。`CheckPoint` 结构保存 redo、当前/前序 timeline、nextXid、nextMulti、oldestXid 等重启元数据。
2. 在线场景先锁住 WAL 插入状态，插入专用 `XLOG_CHECKPOINT_REDO` 记录以确定 redo LSN，再释放插入锁让正常事务继续；关机场景没有并发插入，redo 位置可直接对应将写入的 checkpoint 记录。线上双记录设计使长时间刷盘不必冻结所有 WAL 写者。
3. 准备好的状态离开关键区后，检查点等待处于提交关键阶段且可能造成记录与状态页跨 REDO 边界的事务退出；随后 `CheckPointGuts` 依序刷 relation map、replication origin、CLOG、commit timestamp、SUBTRANS、MultiXact、predicate 锁与共享 buffer，并执行排队的 sync 请求。后续再处理 replication slots、逻辑快照/重写及 2PC 状态。
4. 回到关键区插入在线完成记录或关机记录，`XLogFlush(recptr)` 确保该 WAL 记录落盘；然后在 `ControlFileLock` 下更新 `checkPoint`、`checkPointCopy`、校验状态和恢复点并更新控制文件。旧 WAL 清理、预分配和统计是在此后整理。

再补几处容易漏掉的分工细节。其一，`CheckPointGuts` 只负责「发起」刷写，真正把每个脏页写出去并同步的是缓冲池的那一层（`CheckPointBuffers`）：它先让所有在缓冲池里被修改过的页按 checkpoint 的进度逐个写出，再补一轮遍历，把因为本进程只标记而没写的页也处理掉。其二，`CreateRestartPoint` 在恢复期做的是同一套刷盘清单（它会调同一个 `CheckPointGuts`），但它不插入任何 WAL 记录，只是把已重放的进度「认领」为新的重启点、更新控制文件并回收旧段。其三，checkpoint 过程统计（写入了多少页、删了/回收了多少段、耗时）是累积后由 `LogCheckpointEnd` 一次输出的，`log_checkpoints` 开关只影响是否输出、不影响是否累计。

`CheckPointBuffers` 的写法也值得一提：它并不要求「一次把全部脏页写完」，而是分几轮做。第一轮把满足条件的页写出去；第二轮再扫一遍，因为第一轮期间有些页可能只是被别的进程标记过而没有真正写；直到某轮写出的页数为零才算完。每一轮之间如果超过 `checkpoint_completion_target` 允许的节奏，还会按比例睡一会儿，把写盘的负载摊到整个检查点间隔里 —— 这是为了不让一次 checkpoint 在末尾突然把磁盘打满。

控制文件的更新也有细节：写之前先在锁下把内存里的 `ControlFile` 结构改好，然后 `UpdateControlFile()` 把它写出去并同步。关机检查点时还要把状态改成 `DB_SHUTDOWNED`；恢复结束时则保留原来的状态字段，只是把 `minRecoveryPoint` 置为无效，让后续的崩溃恢复直接恢复到 WAL 末尾。

最后说清「谁在什么时候调用它」。checkpointer 进程是主要的调用者：它按时间间隔、按 WAL 生成量、或收到请求时决定做一次 checkpoint，做完之后向统计系统报告，并据此估算下一次的间隔。后台写者（bgwriter）与 WAL 写者（walwriter）不直接创建 checkpoint，但它们会在写满若干段之后发出请求。SQL 的 `CHECKPOINT` 命令走的是强制、等待的路径，所以它返回时那一轮确实已经完成。关机时由关停流程在最后一步调用，带 `CHECKPOINT_IS_SHUTDOWN`。而 `CreateRestartPoint` 由恢复中的 checkpointer 在判断「已重放的进度足够」时调用，条件不满足就跳过。

## 一次操作里数据怎么变


### 从进入临界区到释放插入锁

`CreateCheckPoint` 先调 `SyncPreCheckpoint()`（必须在临界区外、且在确定 REDO 点之前），然后 `START_CRIT_SECTION()`。若是关机检查点，先把控制文件状态改成 `DB_SHUTDOWNING` 并写一次。接着填 `checkPoint` 的时间、`oldestActiveXid`。取 `last_important_lsn = GetLastImportantRecPtr()`；对非关机、非强制检查点，如果它与 `ControlFile->checkPoint` 相等，说明系统空闲，直接结束并返回假。

然后 `WALInsertLockAcquireExclusive()` 拿全部插入锁，读 `Insert->fullPageWrites`、`wal_level`、`data_checksum_version`。若关机：从 `CurrBytePos` 换算下一条记录位置，必要时加上页头，作为 `checkPoint.redo`，并直接更新共享 `RedoRecPtr`。若是在线：先放锁，再在 `DataChecksumTransitionLock` 下拿一把插入锁采样校验状态，随后 `XLogBeginInsert()`、`XLogRegisterData`、`XLogInsert(RM_XLOG_ID, XLOG_CHECKPOINT_REDO)`；这条记录插入后 `RedoRecPtr` 已被更新，`checkPoint.redo = RedoRecPtr`。再在 `info_lck` 下同步 `XLogCtl->RedoRecPtr`。

### 中间的长 I/O 阶段

之后依次在各自的轻量锁下读 `nextXid`/`oldestXid`（`XidGenLock`）、`oldestCommitTsXid`/`newestCommitTsXid`（`CommitTsLock`）、`nextOid`（`OidGenLock`）、调 `MultiXactGetCheckptMulti` 拿多事务号。这些填完以后 **`END_CRIT_SECTION()`** —— 因为接下来的刷盘 I/O 可能失败，而失败的 checkpoint 不应该导致系统 PANIC。

然后等 `DELAY_CHKPT_START`：拿到虚拟事务号列表后循环，每轮先 `AbsorbSyncRequests()`（吸收同步请求，避免死锁），报告等待事件 `WAIT_EVENT_CHECKPOINT_DELAY_START`，`pg_usleep(10000)`，再查这些事务是否还有标记。全部退出后调 `CheckPointGuts(checkPoint.redo, flags)`。接着同样地等 `DELAY_CHKPT_COMPLETE`。若是热备且非关机，再调 `LogStandbySnapshot()` 把运行中事务的快照写进 WAL。

### 最后：写完成记录、刷盘、改控制文件

`START_CRIT_SECTION()`，`XLogBeginInsert()` + `XLogRegisterData(&checkPoint, sizeof(checkPoint))` + `XLogInsert(RM_XLOG_ID, shutdown ? XLOG_CHECKPOINT_SHUTDOWN : XLOG_CHECKPOINT_ONLINE)` 得到 `recptr`，立刻 `XLogFlush(recptr)`。关机时断言 `checkPoint.redo == ProcLastRecPtr`，否则 PANIC；并把 `LocalXLogInsertAllowed` 清零。然后在 `ControlFileLock` 下更新 `ControlFile->checkPoint = ProcLastRecPtr`、`checkPointCopy = checkPoint`，把 `minRecoveryPoint` 置为无效，按「水位未变」的条件写入校验状态与 `unloggedLSN`，调 `UpdateControlFile()`，放锁、结束临界区。

### 收尾的数据变化

`WakeupWalSummarizer()`；`SyncPostCheckpoint()` 让 smgr 清理旧文件；用 `RedoRecPtr - PriorRedoPtr` 更新 checkpoint 距离的滑动平均；由 `RedoRecPtr` 算出可删的段号，经 `KeepLogSeg` 考虑复制槽的保留位后 `RemoveOldXlogFiles` 删除（或回收）旧段；非关机时 `PreallocXlogFiles` 预分配；最后在非恢复状态下 `TruncateSUBTRANS` 截断早于最老运行事务的子事务日志。### 刷盘阶段内部的顺序为什么是这样

`CheckPointGuts` 里先刷关系映射与复制源，再刷 CLOG、提交时间、子事务、多事务号与谓词锁，然后才是共享缓冲池和同步请求。这一顺序不是随意的：页上可能引用着某个事务的提交状态，而谓词锁表、子事务日志又可能引用着事务号。把**状态类**的东西先落盘，再落**数据页**，可以保证任何读到的页所依赖的事务状态在磁盘上已经是最终值。

至于复制槽与两阶段，它们特意放在 `ProcessSyncRequests()` 之后。原因在源码注释里：删除 WAL 段时要参考复制槽的保留位，而槽位检查会用到一个更「新鲜」的 WAL 位置；先前刷页已经把这个位置推进了，所以放到后面能少留一些旧段。两阶段检查也被有意地尽量往后拖 —— 它涉及的东西最杂，早做只会让它依据的位置过期。

## 边界与常见误解


- 以为 checkpoint 只是「把脏页写出去」：它同时写一张恢复用的全局快照，并更新控制文件；只刷页而不写记录，崩溃后恢复仍然不知道从哪开始。
- 以为在线 checkpoint 会冻结整个写入过程：只冻结「取快照」与「发布结果」两个很短的临界区，中间的长 I/O 阶段是放开的。
- 以为 REDO 点就是 checkpoint 记录的位置：在线时 REDO 点是那条更早的 `XLOG_CHECKPOINT_REDO` 记录的起点，两者之间可能隔着几分钟的 WAL。
- 以为 checkpoint 中途失败必须 PANIC：刷盘 I/O 是故意放在临界区外的，失败只是这一轮 checkpoint 没做成。
- 以为刷盘失败后 `RedoRecPtr` 的提前推进会出问题：源码注释说这只导致以后插入多备份一些整页镜像，代价可接受。
- 以为关机 checkpoint 和在线 checkpoint 走同一套：关机没有并发写者，直接用下一条记录位置当 REDO 点，不写 REDO 记录。
- 以为控制文件是 checkpoint 一开始就改的：最后、在完成记录已经刷盘之后、持 `ControlFileLock` 时改，顺序反了就会指向一个尚未完成的重放起点。
- 以为等待 `DELAY_CHKPT_START` 是精确的：放锁之后等的范围会偏宽，可能等到本来不必等的事务；注释认为这比长期挡住插入更好。
- 以为恢复期的 restartpoint 与 checkpoint 一样写 WAL：`CreateRestartPoint` 不写 WAL，只把已经重放的进度变成新的重启点。

## 关键取舍


- **在线 checkpoint 用 redo 起点与完成记录分开表示（源码事实）**：先写 REDO 标记，允许 checkpoint 扫描/刷页期间继续写 WAL，最后写完成记录；代价是必须保证屏障两侧提交状态与相关页同步正确。若从开始到结束禁止插入，长时间刷盘会令写事务停顿。
- **将可能失败的 I/O 放在关键区外（源码事实）**：`CreateCheckPoint` 明确在刷共享页前结束关键区，I/O 失败可中止 checkpoint 而非无条件系统 PANIC；但完成记录和控制文件发布仍需遵守严格先后关系，未完成 checkpoint 不得被当作新重启点。
- **为跨页事务状态更新等待事务关键段（源码事实）**：`CreateCheckPoint` 调用 `GetVirtualXIDsDelayingChkpt` 等待 `DELAY_CHKPT_START/COMPLETE`，避免 commit WAL 已在 REDO 点之前、而其 CLOG 状态未包含在本轮刷盘中的窗口。真实相关 caller 包含 `RecordTransactionCommit`（`xact.c`），它保护 commit WAL 与状态更新阶段；漏等会导致恢复时丢失状态而数据页可能已引用该事务结果。

- **在线 checkpoint 用 redo 起点与完成记录分开表示（源码事实）**：先写 REDO 标记，允许 checkpoint 扫描/刷页期间继续写 WAL，最后写完成记录；代价是必须保证屏障两侧提交状态与相关页同步正确。若从开始到结束禁止插入，长时间刷盘会令写事务停顿。
- **将可能失败的 I/O 放在关键区外（源码事实）**：`CreateCheckPoint` 明确在刷共享页前结束关键区，I/O 失败可中止 checkpoint 而非无条件系统 PANIC；但完成记录和控制文件发布仍需遵守严格先后关系，未完成 checkpoint 不得被当作新重启点。
- **为跨页事务状态更新等待事务关键段（源码事实）**：`CreateCheckPoint` 调用 `GetVirtualXIDsDelayingChkpt` 等待 `DELAY_CHKPT_START/COMPLETE`，避免 commit WAL 已在 REDO 点之前、而其 CLOG 状态未包含在本轮刷盘中的窗口。真实相关 caller 包含 `RecordTransactionCommit`（`xact.c`），它保护 commit WAL 与状态更新阶段；漏等会导致恢复时丢失状态而数据页可能已引用该事务结果。
- **等得宽一点，也不冻住插入**：放锁之后等待集合只能按「此刻带标记的事务」取，可能多等；源码注释明确接受这个误差。
- **刷盘顺序：先页与 fsync，后槽位与两阶段**：注释说这样让 WAL 删除用上更新的保留位；两阶段状态则尽量往后放。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/transam/xlog.c` | `CreateCheckPoint` | 采样状态、选择 REDO 边界、调度刷页并发布 checkpoint 记录/控制文件 |
| `src/backend/access/transam/xlog.c` | `CheckPointGuts` | 写 SLRU 与 buffer 脏页并执行文件同步，再处理 checkpoint 相关辅助持久状态 |
| `src/backend/access/transam/xlog.c` | `XLogFlush` | 在发布完成记录前建立 WAL 持久化屏障；本页不展开其基本写出实现 |

| `src/backend/access/transam/xlog.c` | `CreateRestartPoint` | 恢复期建立 restartpoint，不写 WAL |
| `src/backend/storage/buffer/bufmgr.c` | `CheckPointBuffers` | 遍历共享缓冲池，写脏页并记录同步进度 |
| `src/include/catalog/pg_control.h` | `CheckPoint` | 写进记录与控制文件的恢复元数据 |
| `src/backend/storage/ipc/procarray.c` | `GetVirtualXIDsDelayingChkpt` | 取带 DELAY_CHKPT 标记的事务以便等待 |

## 与主核 / AI 的关系


暂无直接对应。将其理解为恢复边界推进可作类比，但不能从检查点概念推导主核采用同样的 WAL/control-file 协议。

checkpoint 是「先预约边界、再做慢活、最后发布」的又一个例子：边界一旦定下就不能再改，慢活必须在临界区外做，发布必须在慢活全部落盘之后。任何「需要一份全局一致快照，又不想停写」的系统都会遇到同样的问题，它给出的答案是：把快照拆成「起点」与「结果」两次短暂的临界区，中间允许并发。

## 参考


- [PostgreSQL 文档：WAL 配置](https://www.postgresql.org/docs/current/runtime-config-wal.html) —— 说明 checkpoint、WAL 与持久化相关配置语义。
- [PostgreSQL 官方源码：checkpoint 编排](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlog.c) —— 支撑在线与关机 checkpoint 的 REDO、刷页和发布顺序。

- [PostgreSQL 官方文档：预写式日志与检查点](https://www.postgresql.org/docs/current/wal-configuration.html)
- [PostgreSQL 官方文档：检查点相关参数](https://www.postgresql.org/docs/current/runtime-config-wal.html)
- [PostgreSQL 源码：xlog.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlog.c)
- [PostgreSQL 源码：pg_control.h](https://github.com/postgres/postgres/blob/master/src/include/catalog/pg_control.h)

