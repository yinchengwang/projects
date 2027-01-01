---
project: postgres
feature: two-phase-commit
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/twophase.c
    symbols: [MarkAsPreparing, EndPrepare, FinishPreparedTransaction]
---

# 两阶段提交

<figure class="wiki-viz" data-viz="postgres-b07-two-phase-commit" data-kind="flow-chart" data-title="两阶段提交：GXACT、dummy PGPROC 与状态文件"></figure>

## 一句话职责


两阶段提交把仍需外部协调的事务从普通 backend 生命周期中分离出来，持久保存其待完成动作，供后续 COMMIT PREPARED 或 ROLLBACK PREPARED 安全收尾。

普通事务在一次提交中完成 WAL、状态更新与资源释放；两阶段事务先 PREPARE，把 GID、事务 ID、子事务及 commit/abort 所需资源操作记录下来，并保留其锁与“仍在运行”语义；之后由新的会话完成提交或回滚。共享 `GlobalTransactionData`（GXACT）记录 owner、GID、full xid、prepare WAL LSN、dummy PGPROC、是否有效/在盘等状态，受 `TwoPhaseStateLock` 保护。

## 先讲个场景



两阶段提交（2PC）用于「一个动作要在多个地方同时成立」的场合：一个事务改动了若干资源，需要在所有参与方都确认「我准备好了、随时可以提交」之后，再统一决定提交还是回滚。PostgreSQL 里这一步就是 `PREPARE TRANSACTION 'gid'`：它把当前事务的所有修改都做完了，但既没提交也没回滚 —— 事务号仍然算在运行，锁还握着，别人看到的结果与「一个长事务还没结束」一模一样。
不同之处在于：原来的会话可以断开了，之后由别的会话执行 `COMMIT PREPARED 'gid'` 或 `ROLLBACK PREPARED 'gid'`。这就要求 PostgreSQL 把「这个事务已经准备到哪一步」变成一份**持久的、可被任意后端取用的状态**：它包含事务号、子事务、准备时要删的文件、要发的缓存失效消息、统计项……而且这份状态要能挺过崩溃 —— 崩溃恢复之后，prepared 事务仍然必须能被提交或回滚。
这一页讲的就是这套状态怎么组织、怎么存：共享内存里的 `GlobalTransactionData`、那个「假进程」`PGPROC`、`pg_twophase` 状态文件的格式、PREPARE 与完成的路径，以及 checkpoint 如何在 WAL 与状态文件之间搬运它。一般事务的提交状态在 b09，WAL 插入在 b01。

## 数据结构长什么样



### `GlobalTransactionData`

字段：`GlobalTransaction next`（空闲链）、`int pgprocno`（dummy `PGPROC` 编号）、`TimestampTz prepared_at`、`XLogRecPtr prepare_start_lsn`、`XLogRecPtr prepare_end_lsn`、`FullTransactionId fxid`、`Oid owner`、`ProcNumber locking_backend`、`bool valid`、`bool ondisk`、`bool inredo`、`char gid[GIDSIZE]`。

其中两个 LSN 各有用途：`prepare_start_lsn` 是「回到 WAL 里读这份状态」的地址；`prepare_end_lsn` 是同步复制时要等的地址，也是 checkpoint 判断「这份状态是否已落到重放范围之外」的依据。

### `TwoPhaseStateData`

共享内存里的容器：`GlobalTransaction freeGXacts`（空闲链头）、`int numPrepXacts`、`GlobalTransaction prepXacts[]`（柔性数组，长度 `max_prepared_xacts`）。它由 `TwoPhaseStateLock` 保护。`TwoPhaseShmemRequest` 在启动时按 `max_prepared_xacts` 算出结构大小：先是指针数组，然后是全部 `GlobalTransactionData` 本体，一次性分配好。

### `TwoPhaseFileHeader`

状态文件的开头：`uint32 magic`（`TWOPHASE_MAGIC`）、`uint32 total_len`、`TransactionId xid`、`Oid database`、`TimestampTz prepared_at`、`Oid owner`、`int nsubxacts`、`int ncommitrels`、`int nabortrels`、`int ncommitstats`、`int nabortstats`、`int ninvalmsgs`、`int gidlen`、`bool initfileinval`、`XLogRecPtr origin_lsn`、`TimestampTz origin_timestamp`。之后按 `MAXALIGN` 逐块排：GID 字符串、子事务号数组、commit 时要删的 `RelFileLocator` 数组、abort 时要删的、两组 `xl_xact_stats_item`、`SharedInvalidationMessage` 数组。

### 块格式与结尾

每个可变块写成一条 `TwoPhaseRecordOnDisk`：`uint8 rmid`、`uint16 info`、`uint32 len`，紧跟数据。类型包括 `TWOPHASE_RM_END_ID`、`TWOPHASE_RM_PGSTAT_ID`、`TWOPHASE_RM_PREDICATELOCK_ID`、`TWOPHASE_RM_LOCK_ID` 等。最后一个记录是 `TWOPHASE_RM_END_ID` 的哨兵（长度为 0），`ProcessRecords` 用它判断结束。整个文件最后一个字段是 `pg_crc32c`。### 为什么需要一个「假进程」

PostgreSQL 判断「一个事务号是不是还在运行」靠的是进程数组：凡在数组里登记的 `PGPROC`，它的 xid 都算活跃。prepared 事务已经没有后端进程了，可它必须仍被算作活跃 —— 否则别的会话的快照会以为它已经结束，从而看见它尚未提交的修改；锁管理器也不会再把它当作等待对象。所以每个 GXACT 配一个 dummy `PGPROC`：它占据进程表里专门留给预备事务的那些槽位，字段初始化得像一个刚开了事务的后端（`xid` 填该事务号、`databaseId`、`roleId`），只是 `pid` 为 0、没有真正的进程在背后。

这里的细节值得记一笔：`MarkAsPreparingGuts` 把 dummy `PGPROC` 的 `vxid` 设成「准备者的 procNumber 与 localTransactionId」，是为了让按虚拟事务号查找的函数（`TwoPhaseGetXidByVirtualXID`）能从这个 vxid 反查出 prepared 事务的 xid；若是恢复时加进来的（没有真实会话），就退而把 `lxid` 设成 xid、procNumber 设成无效。`pid` 为 0 这一条还被别处利用：`GetConflictingVirtualXIDs` 遍历时正是靠它跳过预备事务的。

### 状态里的两份「待删文件」

`ncommitrels` 与 `nabortrels` 是两组文件：事务提交时该删的（例如建表后撤销的临时文件）与回滚时该删的（新建但未提交的关系文件）。准备的时刻，这些文件都还不能删 —— 结果未定；所以两组列表都要存下来，等最终决定之后按对应的那一组删。同理，统计项也分成提交与回滚两组；失效消息只有提交时才会发。

还有一点：头部里的 `initfileinval` 是一个布尔，它表示这次提交是否要使关系缓存的初始化文件失效；这个标志要单独存，因为它在发失效消息的前后各要做一次不同的处理，不能只靠消息数组推出来。

## 机制是什么



普通事务在一次提交中完成 WAL、状态更新与资源释放；两阶段事务先 PREPARE，把 GID、事务 ID、子事务及 commit/abort 所需资源操作记录下来，并保留其锁与“仍在运行”语义；之后由新的会话完成提交或回滚。共享 `GlobalTransactionData`（GXACT）记录 owner、GID、full xid、prepare WAL LSN、dummy PGPROC、是否有效/在盘等状态，受 `TwoPhaseStateLock` 保护。

PREPARE 状态可来自 WAL，也可能在 checkpoint 时迁移到 `pg_twophase` 状态文件；启动恢复能够重建 prepared transaction。该页聚焦 PREPARE 状态保存及完成流程，不重讲一般事务的 XID 分配/提交状态存储（b09）、SLRU 存储细节（b08）或 WAL 通用插入（b01）。

2PC 的全部难点都落在「准备之后、完成之前」这段时间：事务明明已经做完了所有工作，可结果尚未决定，而且这段时间可能很长（跨重启、跨会话）。PostgreSQL 的处理办法是把它当成一个**仍然在运行的事务**来对待 —— 用 dummy `PGPROC` 让它继续出现在进程数组里，锁继续持有，XID 继续被视为活跃；同时把「完成它所需要的全部信息」序列化成一条 WAL 记录，并在 checkpoint 时把这份内容另存为文件。这样，会话可以走、数据库可以重启，而它随时都能被任何人提交或回滚。

这个机制的要害在于「状态放在哪里」会随时间变化。刚准备完时，状态的唯一持久副本是 WAL 里的那条准备记录 —— 因为它刚被刷新过，肯定在盘上。随着时间推移、checkpoint 不断推进，这条记录可能落在下一次崩溃恢复不会再重放的范围里；那时 WAL 段可能被回收，只靠 WAL 就读不回来了。于是 checkpoint 会把这类「将被甩出重放范围」的准备状态抄写成 `pg_twophase` 目录下的文件。完成时按 `ondisk` 标志决定从哪儿读 —— 两处内容相同，只是位置不同。

此外，GXACT 的 `valid` 与 `ondisk` 是两个独立的状态位，它们的组合含义不同：`valid` 说「这个条目可以被人找到并提交」，`ondisk` 说「状态在文件里」。准备中的条目 `valid` 为假；重放恢复来的条目 `inredo` 为真。这三者（加上 `locking_backend`）共同描述了一个 GXACT 此刻处于哪个阶段。

## 怎么实现的



1. `MarkAsPreparing` 检查 GID 长度、功能开关和唯一性，在 `TwoPhaseStateLock` 下从 free list 取得 GXACT，建立 dummy PGPROC 并记录事务/所有者/GID；此时条目尚未 valid，失败退出钩子可回收它。
2. `StartPrepare` 开始构造状态数据：`TwoPhaseFileHeader` 保存 xid、database、prepared_at、owner、GID 长度和子事务、待删文件、统计与 invalidation 数量；可变记录按 MAXALIGN 分块并附加结束 sentinel。子事务摘要也装入 dummy PGPROC 的有限 subxid cache。
3. `EndPrepare` 填好总长度和 replication origin 元数据，将准备数据作为 `XLOG_XACT_PREPARE` 写入 WAL 并 flush；同时保存 prepare start/end LSN。然后先把 GXACT 标 valid 并加入 ProcArray，再清除 checkpoint 延迟标志，使其他事务不会看到 XID 短暂消失；要求同步复制时还要等待 prepare LSN。
4. `FinishPreparedTransaction` 通过 GID 查找并锁定 GXACT，防止同一 prepared transaction 被并发完成；状态若仍在 WAL 则从 `prepare_start_lsn` 读出，否则读取并校验 `pg_twophase` 文件。解析头部后先写 commit/abort WAL，再更新普通事务状态，随后从 ProcArray 移除 dummy PGPROC，执行文件删除、invalidation 与相应 two-phase callbacks，最后清理共享状态和文件。
5. 文件读取校验 magic、长度边界、对齐及 CRC；失败时不把损坏状态当作有效 prepared transaction。WAL 可重建状态文件，故磁盘文件存在与否不等于 prepared transaction 生命周期是否有效。

1. `MarkAsPreparing` 检查 GID 长度、功能开关和唯一性，在 `TwoPhaseStateLock` 下从 free list 取得 GXACT，建立 dummy PGPROC 并记录事务/所有者/GID；此时条目尚未 valid，失败退出钩子可回收它。
2. `StartPrepare` 开始构造状态数据：`TwoPhaseFileHeader` 保存 xid、database、prepared_at、owner、GID 长度和子事务、待删文件、统计与 invalidation 数量；可变记录按 MAXALIGN 分块并附加结束 sentinel。子事务摘要也装入 dummy PGPROC 的有限 subxid cache。
3. `EndPrepare` 填好总长度和 replication origin 元数据，将准备数据作为 `XLOG_XACT_PREPARE` 写入 WAL 并 flush；同时保存 prepare start/end LSN。然后先把 GXACT 标 valid 并加入 ProcArray，再清除 checkpoint 延迟标志，使其他事务不会看到 XID 短暂消失；要求同步复制时还要等待 prepare LSN。
4. `FinishPreparedTransaction` 通过 GID 查找并锁定 GXACT，防止同一 prepared transaction 被并发完成；状态若仍在 WAL 则从 `prepare_start_lsn` 读出，否则读取并校验 `pg_twophase` 文件。解析头部后先写 commit/abort WAL，再更新普通事务状态，随后从 ProcArray 移除 dummy PGPROC，执行文件删除、invalidation 与相应 two-phase callbacks，最后清理共享状态和文件。
5. 文件读取校验 magic、长度边界、对齐及 CRC；失败时不把损坏状态当作有效 prepared transaction。WAL 可重建状态文件，故磁盘文件存在与否不等于 prepared transaction 生命周期是否有效。

还有几个实现上的要点。`LockGXact` 除了按 GID 找，还要核对 `owner` 是否就是当前用户（`FinishPreparedTransaction` 用 `GetUserId()`），并把 `locking_backend` 置成自己 —— 这就是「同一时刻只有一个会话在操作它」的实现方式。`GXactLoadSubxactData` 把子事务号塞进 dummy `PGPROC` 的 `subxids` 缓存，超过 `PGPROC_MAX_CACHED_SUBXIDS` 就只置 `overflowed` 标志，让可见性判断退到更慢的路径去查。`ProcessRecords` 沿状态文件里的记录链遍历，按 `rmid` 查一张回调表：提交用 `twophase_postcommit_callbacks`，回滚用 `twophase_postabort_callbacks`，各自负责释放锁、删文件、处理谓词锁等。`RemoveGXact` 把条目从 `prepXacts` 数组里摘掉、放回空闲链，并确保它不再 `valid`。

最后提一下几个容易忽略的辅助路径。`MarkAsPreparing` 之前，`xact.c` 在 `PrepareTransaction` 里已经做了大量准备：写好自己的状态、把事务标成准备中、并在失败时通过 `AtAbort_Twophase` 回收条目。`PostPrepare_Twophase` 在准备成功之后把当前后端从两阶段状态里摘出去，让它不再认为自己是那个事务。`AtProcExit_Twophase` 是退出钩子：如果后端在准备过程中异常退出，它负责释放仍被锁住的 GXACT，否则这个 GID 会被永久占住。还有 `RecreateTwoPhaseFile` 写文件时先写临时文件再改名，保证文件要么完整要么不存在。

## 一次操作里数据怎么变



### PREPARE 时数据怎么长出来

`MarkAsPreparing(fxid, gid, prepared_at, owner, databaseid)`：先检查 GID 长度（要小于 `GIDSIZE`）、`max_prepared_xacts` 是否为 0（为 0 报「prepared transactions are disabled」），第一次调用时注册退出钩子 `AtProcExit_Twophase`。拿 `TwoPhaseStateLock` 排他锁，遍历 `prepXacts` 查有没有同名的 GID（有就报「already in use」），从空闲链取一个 GXACT（没有就报「maximum number of prepared transactions reached」），调 `MarkAsPreparingGuts` 填好它和它的 dummy PGPROC，设 `ondisk = false`，把它放进 `prepXacts` 末尾。此时 `valid` 还是假。

`StartPrepare` 开始拼状态数据：建链表头 `records`，填 `TwoPhaseFileHeader` 的各字段（`xid`、`database`、`prepared_at`、`owner`，以及 `xactGetCommittedChildren`、`smgrGetPendingDeletes(true/false)`、`pgstat_get_transactional_drops(true/false)`、`xactGetCommittedInvalidationMessages` 拿来的计数与数据），然后逐块 `save_state_data`：头部、GID、子事务（顺手 `GXactLoadSubxactData` 把子事务填进 dummy PGPROC 的缓存）、各组数组。

`EndPrepare` 注册结尾哨兵，填 `total_len = records.total_len + sizeof(pg_crc32c)`，若有复制源信息则填 `origin_lsn`、`origin_timestamp`。若 `total_len > MaxAllocSize` 立刻报错（因为提交时读不回来）。然后 `XLogEnsureRecordSpace`、`START_CRIT_SECTION()`、置 `DELAY_CHKPT_START`、`XLogBeginInsert()`、把每个块 `XLogRegisterData`、`XLogSetRecordFlags(XLOG_INCLUDE_ORIGIN)`、`XLogInsert(RM_XACT_ID, XLOG_XACT_PREPARE)` 得 `prepare_end_lsn`、`XLogFlush`。记下 `prepare_start_lsn = ProcLastRecPtr`。再 `MarkAsPrepared(gxact, false)` —— 先把 `valid` 置真，再 `ProcArrayAdd(dummy PGPROC)`。清掉延迟标记，`END_CRIT_SECTION()`，最后 `SyncRepWaitForLSN(prepare_end_lsn, false)`。

### 完成时数据怎么变回去

`FinishPreparedTransaction(gid, isCommit)`：`LockGXact(gid, GetUserId())` 找到并锁定 GXACT（校验 GID 与所有者）；`gxact->ondisk` 为真就 `ReadTwoPhaseFile(fxid, false)` 读文件（校验 magic、大小上下界、CRC），否则用 `XlogReadTwoPhaseData(prepare_start_lsn)` 从 WAL 读回。然后按头部里的各计数依次算出各数组的起始指针，`latestXid = TransactionIdLatest(xid, nsubxacts, children)`。

`HOLD_INTERRUPTS()` 之后，次序严格：若提交，`RecordTransactionCommitPrepared` 写 commit 的 WAL、更新 pg_xact、处理删除与失效；否则 `RecordTransactionAbortPrepared`。然后 `ProcArrayRemove(proc, latestXid)`（XID 从此不再算运行），`gxact->valid = false`，`DropRelationFiles` 删该删的文件，执行统计项，发失效消息；拿 `TwoPhaseStateLock`，按提交/回滚调 `ProcessRecords` 跑对应回调（释放锁、更新谓词锁等），`PredicateLockTwoPhaseFinish`，记下 `ondisk`，`RemoveGXact(gxact)`，放锁。最后 `AtEOXact_PgStat`、必要时 `RemoveTwoPhaseFile`、清 `MyLockedGxact`、`RESUME_INTERRUPTS()`。

### checkpoint 时的搬家

`CheckPointTwoPhase(redo_horizon)`：若 `max_prepared_xacts <= 0` 直接返回。拿 `TwoPhaseStateLock` 共享锁，遍历所有 `prepXacts`：条件是 `(valid || inredo) && !ondisk && prepare_end_lsn <= redo_horizon`。满足则 `XlogReadTwoPhaseData(prepare_start_lsn)` 从 WAL 读出状态，`RecreateTwoPhaseFile` 写到 `pg_twophase` 下以完整事务号命名的文件，设 `ondisk = true` 并把两个 LSN 置无效。写完放锁，`fsync_fname(TWOPHASE_DIR, true)` 把目录也同步，并记一条日志说明写了几个状态文件。

### 崩溃恢复时怎么重建

重放到 `XLOG_XACT_PREPARE` 时，重做逻辑调用 `PrepareRedoAdd` 把这条记录的内容读进来、建一个 `inredo = true` 的 GXACT（其 `valid` 也为真，只是不在真正的进程数组里参与运行判断）。随后 `restoreTwoPhaseData` 扫描 `pg_twophase` 目录：文件名是 16 位十六进制、对应一个完整事务号；对每个这样的文件调 `ProcessTwoPhaseBuffer` 校验并读出，再 `PrepareRedoAdd`。两处都有的会去重，不在有效范围内的会被删除。`PrescanPreparedTransactions` 在读完 WAL 之后再看一遍共享内存里的项：主 XID 超出 `nextXid` 的（比如做了时间点恢复）直接丢掉，但有效的 prepared 事务的子事务号会让 `nextXid` 往前推。### 一条 PREPARE 之后，别的会话看到什么

在 `EndPrepare` 里，`MarkAsPrepared` 被调用之后、原事务清掉自己 `PGPROC` 上的 xid 之前，有一个很短的窗口：同一个 xid 在进程数组里出现两次 —— 一次是准备者自己的条目，一次是 dummy 条目。源码注释说这种重复是可以接受的，而反过来（先清自己再添加 dummy）则会留下一个「XID 不在了」的瞬间，别人可能以为事务已经崩溃结束，那才是错误。这是一个典型的「宁可重复一下，不能短暂缺失」的一致性考虑。

对 `pg_prepared_xacts` 视图来说，它读的就是共享内存里的 `TwoPhaseState`（以及 `pg_twophase` 的文件内容）：一个 GXACT 是否 `valid`、是否 `ondisk`、准备时间、所有者、数据库、GID，都能从 `GlobalTransactionData` 与头部里查出来。管理员看到有长命的 prepared 事务时，要做的要么是提交/回滚它，要么是查清它的协调者怎么了 —— 因为它会一直挡着清理。

## 边界与常见误解



- 以为 `PREPARE TRANSACTION` 之后事务就结束了：没有。XID 仍在运行（dummy PGPROC 在 ProcArray 里），锁也还握着；只是原会话不再负责它。
- 以为 `max_prepared_transactions` 默认开着：默认是 0，此时 `MarkAsPreparing` 直接报错。
- 以为 GID 是随便起的：重复的 GID 会被拒绝（「already in use」）；完成时由 `LockGXact` 保证同一时刻只有一个会话在处理它。
- 以为状态一定在磁盘文件里：刚准备完时只在 WAL 里（`ondisk` 为假）；到 checkpoint 时且准备记录已落在重放范围之外，才写成文件。
- 以为状态文件与 WAL 内容不同：是同一份数据，只是存放位置不同；文件多一个 magic 与 CRC。
- 以为可以把 WAL 段直接删掉：如果还有没搬到文件里的 prepared 事务，`CheckPointTwoPhase` 会先把它们写出来，否则删段后就再也读不回这份状态。
- 以为完成时先释放锁再写 WAL：顺序恰好相反 —— 先写终态 WAL、改事务状态、移出 ProcArray，然后才删文件、发失效消息、跑回调释放锁。
- 以为准备着的 XID 会让快照看见未提交的数据：它仍在运行，所以快照按「未提交」对待；只是它可以持续很久，会挡住 vacuum 的清理。
- 以为 ready 的 prepared 事务只是「停在那里」：它会占住 `max_prepared_transactions` 的额度，也会阻止 WAL 回收与旧段清理。

## 关键取舍


- **PREPARE 数据先由 WAL 持久记录（源码事实）**：`EndPrepare` 在将 GXACT 标有效前插入并 flush prepare WAL，崩溃后能够据此恢复；代价是 WAL record 可能较大且需持有用于恢复的状态。直接只写状态文件会使崩溃恢复边界与日志顺序难以协调。
- **GXACT 在 TwoPhaseStateLock 下以 valid 状态转换（源码事实）**：准备中项可预留 GID 但不让查找者当作完整 prepared transaction；完成入口将 locking backend 标记防止并发 COMMIT/ROLLBACK。若先公开未完成状态，其他会话可能尝试消费不完整文件/记录。
- **状态文件延后于 WAL 使用（源码事实）**：完成时优先由 prepare start LSN 读 WAL 数据，若 checkpoint 已迁移则从磁盘状态文件读；用 WAL 恢复状态可以避免每次 PREPARE 都额外依赖立即创建独立文件，但长时间保留的 prepared transaction 需要 checkpoint 迁移 WAL 状态以免阻止 WAL 回收。
- **完成顺序先写终态 WAL、更新事务状态、再移出 ProcArray（源码事实）**：`FinishPreparedTransaction` 按这个顺序提交/回滚，再执行清理回调；若先移除 ProcArray，旁观者可能误判仍未完成的事务已不在运行。

- **PREPARE 数据先由 WAL 持久记录（源码事实）**：`EndPrepare` 在将 GXACT 标有效前插入并 flush prepare WAL，崩溃后能够据此恢复；代价是 WAL record 可能较大且需持有用于恢复的状态。直接只写状态文件会使崩溃恢复边界与日志顺序难以协调。
- **GXACT 在 TwoPhaseStateLock 下以 valid 状态转换（源码事实）**：准备中项可预留 GID 但不让查找者当作完整 prepared transaction；完成入口将 locking backend 标记防止并发 COMMIT/ROLLBACK。若先公开未完成状态，其他会话可能尝试消费不完整文件/记录。
- **状态文件延后于 WAL 使用（源码事实）**：完成时优先由 prepare start LSN 读 WAL 数据，若 checkpoint 已迁移则从磁盘状态文件读；用 WAL 恢复状态可以避免每次 PREPARE 都额外依赖立即创建独立文件，但长时间保留的 prepared transaction 需要 checkpoint 迁移 WAL 状态以免阻止 WAL 回收。
- **完成顺序先写终态 WAL、更新事务状态、再移出 ProcArray（源码事实）**：`FinishPreparedTransaction` 按这个顺序提交/回滚，再执行释放锁与删除文件的回调。若先移出 ProcArray，崩溃后会留下一个看起来已完成而实际上没有 WAL 记录的事务。
- **准备与完成都靠 DELAY_CHKPT_START 挡住 checkpoint**：保证「WAL 已写、状态已改」之间不会插入一次 checkpoint 而把其中一半刷出去。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/transam/twophase.c` | `MarkAsPreparing` | 在共享两阶段表中预留 GID 和 GXACT，建立 preparing 状态 |
| `src/backend/access/transam/twophase.c` | `EndPrepare` | 形成 PREPARE WAL、确保其持久化并公开有效 prepared transaction |
| `src/backend/access/transam/twophase.c` | `FinishPreparedTransaction` | 读取准备数据并完成终态记录、ProcArray 移除及资源回调 |

| `src/backend/access/transam/twophase.c` | `MarkAsPreparing` | 预留 GID、取 GXACT 并初始化 |
| `src/backend/access/transam/twophase.c` | `StartPrepare` / `EndPrepare` | 拼状态数据并写 WAL、标为有效 |
| `src/backend/access/transam/twophase.c` | `FinishPreparedTransaction` | 按 GID 完成提交或回滚 |
| `src/backend/access/transam/twophase.c` | `ReadTwoPhaseFile` | 读状态文件并校验 magic、长度与 CRC |
| `src/backend/access/transam/twophase.c` | `CheckPointTwoPhase` | 把将超出重放范围的准备状态写成文件 |
| `src/backend/access/transam/twophase.c` | `PrescanPreparedTransactions` | 启动时清理无效项、推进 nextXid |
| `src/backend/access/transam/twophase.c` | `ProcessRecords` | 遍历状态记录并调用 two-phase 回调 |

## 与主核 / AI 的关系


暂无直接对应。外部协调事务的“准备/最终决定”是常见协议概念，但不能据此声称主核已有相同 prepared transaction 状态机或恢复文件格式。

2PC 是「把一次决定拆成准备与执行两步」的经典模式：准备阶段把一切不可逆的事都做完、只留一个最终开关；执行阶段只需要一个决定。它换来的是原子性可以跨越多个独立参与者。代价也很明确：中间状态必须持久、必须能恢复、并且会长时间占着资源 —— 这正是 `max_prepared_transactions` 与 vacuum 被它挡住的原因。

## 参考


- [PostgreSQL 文档：两阶段事务](https://www.postgresql.org/docs/current/two-phase.html) —— 支撑 PREPARE TRANSACTION 与后续提交/回滚语义。
- [PostgreSQL 官方源码：twophase.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/twophase.c) —— 支撑 GXACT 生命周期、WAL 持久化与完成顺序。
- [PostgreSQL 文档：资源消耗参数](https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-MAX-PREPARED-TRANSACTIONS) —— 支撑 prepared transaction 数量配置约束。

- [PostgreSQL 官方文档：两阶段提交](https://www.postgresql.org/docs/current/two-phase.html)
- [PostgreSQL 官方文档：max_prepared_transactions](https://www.postgresql.org/docs/current/runtime-config-resource.html)
- [PostgreSQL 源码：twophase.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/twophase.c)
- [PostgreSQL 源码：twophase.h](https://github.com/postgres/postgres/blob/master/src/include/access/twophase.h)

