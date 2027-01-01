---
project: postgres
feature: xid-allocation
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/varsup.c
    symbols: [GetNewTransactionId, ReadNextFullTransactionId, AdvanceNextFullTransactionIdPastXid]
---

# XID 分配与防回卷

<figure class="wiki-viz" data-viz="postgres-b12-xid-allocation" data-kind="flow-chart" data-title="XID 分配与防回卷：nextXid、四个阈值与 FullTransactionId"></figure>

## 一句话职责

`varsup.c` 维护集群唯一的 `nextXid` 计数器，负责在事务真正改数据时发号，并在号段逼近 32 位边界时用警告、强制 autovacuum、拒绝执行三道闸门拖住回卷。

## 先讲个场景


每一个要修改数据的 PostgreSQL 事务，在第一次真正动手之前都要先拿一个号 —— 事务号（XID）。这个号是一个 32 位的整数，从共享内存里的一个全局计数器 `nextXid` 里取：加锁、抄下当前值、加一、放锁。看似简单，可它有两处不简单的地方。
第一处是**回卷**。32 位只有 40 多亿个号，用完了要绕回来。如果有一个很老的事务号还在被某个表页引用，而号源已经绕了整整一圈、发到了同一个号，那就分不清「这是那个老事务」还是「这是新发的号」了。PostgreSQL 的防线是：只要最老的未被冻结的 XID 还没被清理掉，号源走到「与它相距一半」的位置就会停止发号（`xidStopLimit`），此前还有告警与催促自动清理的阈值。第二处是**顺序**：发号的同时必须保证这个号在状态表里有位置可记（CLOG 的页要零出来、subtrans 与 commit_ts 的页要存在），而且这些必须在推进计数器之前做好 —— 否则一个拿到更靠后号码的事务可能先提交，把还没零化的页弄脏。
这一页讲发号：`GetNewTransactionId` 的完整流程、四个回卷阈值怎么算、子事务号怎么登记、恢复时怎么把号源推着走。查状态那一侧（`transam.c`）也一并讲，因为它紧挨着号源。pg_xact 的存储细节在 b09，子事务父映射在 b10。

## 数据结构长什么样


### XID 的取值域与 `FullTransactionId`

`transam.h` 里的常量：`InvalidTransactionId = 0`、`BootstrapTransactionId = 1`、`FrozenTransactionId = 2`、`FirstNormalTransactionId = 3`、`MaxTransactionId = 0xFFFFFFFF`。为绕开回卷比较的歧义，内部用 `FullTransactionId`（一个包着 `uint64 value` 的结构体，刻意不用裸整数以免隐式转换）：高 32 位是 epoch，低 32 位是 XID。`FullTransactionIdFromEpochAndXid` 拼装，`EpochFromFullTransactionId` 与 `XidFromFullTransactionId` 拆分，`FullTransactionIdAdvance` 加一，`FullTransactionIdFromU64` / `U64FromFullTransactionId` 做转换。

### 号源与四个阈值

号源是共享结构里的 `TransamVariables->nextXid`（`FullTransactionId`）。同一结构里还有：`oldestXid`（最老的未冻结 XID）、`oldestXidDB`、`xidVacLimit`、`xidWarnLimit`、`xidStopLimit`、`xidWrapLimit`，以及 `oldestClogXid`、`oldestCommitTsXid`、`newestCommitTsXid`、`latestCompletedXid`、`nextOid` 等。`XidGenLock` 保护号源与这些阈值；`oldestClogXid` 另有 `XactTruncationLock`，commit_ts 的端点由 `CommitTsLock` 保护。

四个阈值的算法（`SetTransactionIdLimit(oldest_datfrozenxid, oldest_datoid)`）：`xidWrapLimit = oldest_datfrozenxid + (MaxTransactionId >> 1)`；`xidStopLimit = xidWrapLimit - 3000000`；`xidWarnLimit = xidWrapLimit - 100000000`；`xidVacLimit = oldest_datfrozenxid + autovacuum_freeze_max_age`。各自有一个「小于 `FirstNormalTransactionId` 就调整」的校正。

### 子事务缓存与溢出标志

`PGPROC` 里有 `xid`（顶层事务号）、`subxidStatus.count` 与 `overflowed`、`subxids.xids[]`（最多 `PGPROC_MAX_CACHED_SUBXIDS` 个）。共享的 `ProcGlobal` 里另有一份 `xids[]` 与 `subxidStates[]`，按 `pgxactoff` 索引。这两个标志（count 与 overflowed）是并发读写的：读的人靠「先读 count、读屏障、再读数组」的次序保证不看到半截。### 为什么 `FullTransactionId` 是一个结构体而不是 `uint64`

如果直接用 `uint64`，那么 `uint32` 的 XID 与它混用时编译器不会报错，于是「把 XID 当成全事务号」这种错误会悄悄通过。用一个只含一个 `uint64 value` 的结构体，就迫使所有转换显式写出：`XidFromFullTransactionId`、`EpochFromFullTransactionId`、`FullTransactionIdFromEpochAndXid`。这不会带来运行时开销（结构体只有一个成员，按值传递与整数一样），却能让「32 位还是 64 位」这件事在代码里一眼可辨。源码注释说得很直白：这是为了避免隐式转换带来的歧义。

### 为什么回卷要用「一半」这个界限

`xidWrapLimit = oldest_datfrozenxid + (MaxTransactionId >> 1)`：把最老的未冻结 XID 加上半个号空间。这样做的理由是「同时存活的事务号跨度不可能超过半个号空间」—— 只要号源还没走到这个界限，就能用环绕比较（`TransactionIdPrecedes` 之类的宏）准确判断两个 XID 的先后。一旦走到，新旧号之间的环绕比较就会失效，所以必须在此之前停下。这是把「无法区分的两圈」变成一个「禁区」的做法。

### 共享状态里的其他字段

`TransamVariables` 除了号源与四个阈值，还有：`latestCompletedXid`（最近一个已完成事务的 XID，快照与 `OldestXmin` 的计算要用）、`oldestXid` 与 `oldestXidDB`（最老的未冻结 XID 及其所在库）、`oldestClogXid`（最老的 CLOG 有效项，由截断前推）、`oldestCommitTsXid` 与 `newestCommitTsXid`（commit_ts 的有效区间）、`nextOid` 与 `oidCount`（对象号）。这些字段归不同的锁保护：号源与阈值是 `XidGenLock`，`oldestClogXid` 是 `XactTruncationLock`，commit_ts 的两个端点是 `CommitTsLock`。

### `PGPROC` 里的三样东西

`xid`（顶层事务号，无效表示还没有）、`subxidStatus`（`count` 与 `overflowed`）、`subxids.xids[]`（子事务号数组）。共享的 `ProcGlobal` 里按 `pgxactoff` 另有一份 `xids[]` 与 `subxidStates[]`：快照与 `OldestXmin` 的扫描只读共享那一份，不逐个访问 `PGPROC`。两处都要写，而且写的时候有先后（先数组后计数）。

## 机制是什么



XID 是 32 位、会回卷的整数。`.cache` 里的 `transam.h` 把几个边界值定死：`InvalidTransactionId` 是 0、`BootstrapTransactionId` 是 1、`FrozenTransactionId` 是 2、`FirstNormalTransactionId` 是 3，而 `MaxTransactionId` 是 `0xFFFFFFFF`。为绕开回卷语义上的歧义，集群内部用 `FullTransactionId`（一个包着 `uint64 value` 的 struct，避免隐式转换）表示号源：高 32 位是 epoch，低 32 位是 XID，由 `FullTransactionIdFromEpochAndXid` 拼装、`EpochFromFullTransactionId` / `XidFromFullTransactionId` 拆分。**号源只有一个**，存在共享内存的 `TransamVariables->nextXid`，受 `XidGenLock` 保护。

本页只管**发号**：何时取号、取号时顺手扩张哪些 SLRU、号源推进到哪里、逼近边界时怎么反应。它**不管**「这个 XID 后来提交了还是回滚了」——那是 CLOG 与 `transam.c` 的查状态路径；也**不管** snapshot 里怎么判断可见性，那读的是 `ProcArray` 与 `TransamVariables->latestCompletedXid`。取号后把新 XID 写进 `MyProc->xid` / `ProcGlobal->xids[]` 这一步确实发生在这里，但它的用意是让 `OldestXmin` 的计算能看到活跃事务，不是给查询者提供状态。

号是**惰性**发的：`xact.c` 的 `AssignTransactionId` 才调 `GetNewTransactionId`，注释写明「XIDs are now not allocated until the transaction does something」。因此一个只读事务根本不消耗 XID，这也是 `GetNewTransactionId` 里那句「we are actually already inside a valid transaction」能成立的前提。

把 XID 分配理解成一个**带安全阀的计数器**就够了：取号是「读、加一、写回」，安全阀是四个相对最老未冻结 XID 的阈值。真正的复杂度全在两处：一是发号之后要保证三张状态表里都有位置（`ExtendCLOG` 等）；二是回卷时怎么避免「老号与新号混淆」——靠的是「不允许发号走到一半」这一条硬规则，而不是靠比较技巧。

发号这一侧还有一个容易被忽略的职责：它把新号**登记为活跃**。取到号之后，顶层事务的号要写进 `MyProc->xid` 与共享的 `ProcGlobal->xids[]`，子事务的号要写进本进程的子事务缓存。这一步不是给「查提交状态」用的（那在 pg_xact 里），而是给 `OldestXmin` 与快照计算用的：它们要能看见「还有这么一个活跃事务」，才不会把它的记录当成可清理的旧版本。源码注释特别说明这个写入必须在放 `XidGenLock` 之前完成，否则会出现「号已经发出去、但活跃列表里还没有它」的空档，`OldestXmin` 就可能算得过于靠前。

## 怎么实现的


`GetNewTransactionId(bool isSubXact)` 全程持 `XidGenLock` 排他锁（除中间刻意放锁的一段），顺序是：

1. **前置拒绝**。并行模式下调它直接 `elog(ERROR)`（并行 worker 在每个并行操作开始时同步事务状态，之后不能再产生新 XID）；bootstrap 模式返回固定的 `BootstrapTransactionId` 并写进 `MyProc->xid`；`RecoveryInProgress()` 时报错，因为恢复期不能发号。
2. **抄号**。`full_xid = TransamVariables->nextXid`，`xid = XidFromFullTransactionId(full_xid)`。注意抄号时**尚未推进**计数器。
3. **回卷闸门**。若 `TransactionIdFollowsOrEquals(xid, xidVacLimit)` 成立，先把 `xidWarnLimit` / `xidStopLimit` / `xidWrapLimit` / `oldestXidDB` 拷到局部变量，**主动释放 `XidGenLock`**，再做可能阻塞的动作：每 65536 个 XID 发一次 `PMSIGNAL_START_AUTOVAC_LAUNCHER`；越过 `xidStopLimit` 时 `ereport(ERROR)` 拒绝发号（错误信息点名是哪个库的 `datfrozenxid` 最老）；越过 `xidWarnLimit` 时发 `WARNING` 并算出剩余百分比。做完重新拿锁、重新抄号——期间别的后端可能已经推进过。
4. **扩张 SLRU**，仍在持锁状态：依次 `ExtendCLOG(xid)`、`ExtendCommitTs(xid)`、`ExtendSUBTRANS(xid)`。源码注释解释了为什么必须在锁内：否则另一个事务可能拿到更靠后的 XID 并提交，而 CLOG 页还未零化。注释也点明了这些扩张的稀疏性——一页 CLOG 能装 32K 以上事务。
5. **推进号源**。`FullTransactionIdAdvance(&TransamVariables->nextXid)`。顺序被注释特意强调：必须等 `ExtendCLOG` 成功之后才推进，失败就让下一个事务重试，"We cannot assign more XIDs until there is CLOG space for them"。
6. **登记到 ProcArray**，仍持锁：顶层事务把 XID 写进 `MyProc->xid` 与 `ProcGlobal->xids[MyProc->pgxactoff]`；子事务则进 `MyProc->subxids.xids[]` 缓存，满了 `PGPROC_MAX_CACHED_SUBXIDS`（`proc.h` 里定义为 64）就置 `subxidStatus.overflowed`，逼读者改走 `pg_subtrans` 查父链。这里用 `pg_write_barrier()` 与释放锁的内存屏障配对，保证别的进程不会读到「计数已加但数组项还没写」的中间态。
7. 释放 `XidGenLock` 并返回 `full_xid`（含 epoch）。

`ReadNextFullTransactionId` 只是持 `XidGenLock` **共享锁**读一下 `nextXid` 就返回，不发号——名字里的 "Read" 就是这个意思。`transam.h` 的 `ReadNextTransactionId` 是它的 32 位薄包装。

`AdvanceNextFullTransactionIdPastXid(TransactionId xid)` 是**恢复期与启动期专用**的号源校正：把 `nextXid` 推到「给定 xid 的下一个」。它先做一个无锁快退（若 `xid` 不大于当前 32 位 nextxid 就直接返回），然后 `TransactionIdAdvance(xid)` 前移一位，再解决 epoch：取现有 epoch，若发现 `xid < next_xid`（说明跨过了 2^32 边界）就 `++epoch`，最后 `FullTransactionIdFromEpochAndXid` 拼回去并持 `XidGenLock` 排他写回。注释解释了为什么可以推断 epoch：WAL 记录与 2PC 状态里只有 32 位 xid，靠的是「任意时刻活跃 XID 跨度不超过一个 epoch」这一不变量。调用者遍布恢复路径：`xlogrecovery.c` 在重放每条记录前用它保证 `nextXid` 超过 `record->xl_xid`，`xact.c` 的 commit/abort redo 用 `TransactionIdLatest` 取最大 xid 后再推进，`procarray.c` 在 standby 的 known-assigned-xids 路径上用它。

边界值本身由 `SetTransactionIdLimit(oldest_datfrozenxid, oldest_datoid)` 算出，公式都在源码里：`xidWrapLimit = oldest_datfrozenxid + (MaxTransactionId >> 1)`，`xidStopLimit = xidWrapLimit - 3000000`，`xidWarnLimit = xidWrapLimit - 100000000`，`xidVacLimit = oldest_datfrozenxid + autovacuum_freeze_max_age`。注释解释了 3M 这个数字的两重理由：给 DBA 留出在 standalone backend 里修问题的余量，并在默认 `BLCKSZ` 下留两个完全空闲的段，让页/段算术的边界 bug 在单用户模式外不可达。

还有两处值得补充。第一，`SetTransactionIdLimit` 与 `ForceTransactionIdLimitUpdate` 的调用者是 vacuum 与启动流程：每当最老的 `datfrozenxid` 被推进，四个阈值都要重算；`ForceTransactionIdLimitUpdate` 则处理「最老的库被删了」「字段被重置成零」之类的异常情形，返回真要求重算。第二，`AdvanceNextFullTransactionIdPastXid` 的注释解释了「为什么可以只靠 32 位的 xid 推出 epoch」：WAL 记录与两阶段状态里只存 32 位，但任一时刻活跃事务的跨度不超过一圈，所以遇到一个「比当前 nextXid 晚」的 xid，只可能是同一圈里更晚的，遇到「比它早」的，就说明跨过了一圈。这是一条由系统约束保证的推断，不是通用做法。

另外，`GetNewTransactionId` 的返回值是 `FullTransactionId`（带 epoch），而写入 `MyProc->xid` 与 WAL 记录里的是它的低 32 位。这个差别在大多数代码里被宏掩盖，但比较两个 XID 时如果混用，环绕处就会出错 —— 这也是为什么所有比较都必须用 `TransactionIdPrecedes` 一类的宏，而不能用 `<`。

## 一次操作里数据怎么变


### 发一个号

`GetNewTransactionId(bool isSubXact)`：并行模式下 `elog(ERROR, "cannot assign TransactionIds during a parallel operation")`；bootstrap 模式下把 `MyProc->xid` 与 `ProcGlobal->xids[MyProc->pgxactoff]` 都设成 `BootstrapTransactionId`，返回 `FullTransactionIdFromEpochAndXid(0, BootstrapTransactionId)`；`RecoveryInProgress()` 则报错。

然后 `LWLockAcquire(XidGenLock, LW_EXCLUSIVE)`，抄 `full_xid = TransamVariables->nextXid` 与 `xid`。若 `TransactionIdFollowsOrEquals(xid, TransamVariables->xidVacLimit)`：把 `xidWarnLimit`、`xidStopLimit`、`xidWrapLimit`、`oldestXidDB` 拷到局部变量，`LWLockRelease(XidGenLock)`；若在 postmaster 之下且 `(xid % 65536) == 0`，发 `PMSIGNAL_START_AUTOVAC_LAUNCHER`；若 `xid >= xidStopLimit`，查最老的库名并 `ereport(ERROR, ...)`；否则若 `xid >= xidWarnLimit`，`ereport(WARNING, ...)` 并报告还剩多少。做完 `LWLockAcquire` 重新拿锁、重新抄号。

仍在锁内：`ExtendCLOG(xid)`、`ExtendCommitTs(xid)`、`ExtendSUBTRANS(xid)`。然后 `FullTransactionIdAdvance(&TransamVariables->nextXid)`。再登记：顶层事务写 `MyProc->xid = xid` 与 `ProcGlobal->xids[MyProc->pgxactoff] = xid`（前面的断言要求此时本进程没有子事务）；子事务则看 `nxids < PGPROC_MAX_CACHED_SUBXIDS`，是则 `MyProc->subxids.xids[nxids] = xid`、`pg_write_barrier()`、再把 `MyProc->subxidStatus.count` 与 `substat->count` 都设为 `nxids + 1`；否则把 `MyProc->subxidStatus.overflowed` 与 `substat->overflowed` 置真。最后放锁，返回 `full_xid`（注意返回的是**推进前**抄下的那个）。

### 号源被别处推进

`ReadNextFullTransactionId` 在共享锁下读一下。`AdvanceNextFullTransactionIdPastXid(xid)` 只在启动进程或单进程模式里调用（断言）：先无锁读当前 `next_xid`，若 `xid` 不晚于它就直接返回；否则 `TransactionIdAdvance(xid)` 算出这个 xid 的下一个值，取当前 epoch，若新 xid 小于原 `next_xid` 说明跨过了一圈就 `++epoch`，拼成新的 `FullTransactionId`；最后拿排他锁写回。注释解释了为什么这样推是安全的：WAL 记录与 2PC 状态里只有 32 位的 xid，而在任一时刻活跃事务的跨度不会超过一圈。

`AdvanceOldestClogXid(oldest_datfrozenxid)` 在 `XactTruncationLock` 下前推 `oldestClogXid`，只在它确实更早时才改。`SetTransactionIdLimit` 在 `XidGenLock` 下写 `oldestXid` 与四个阈值及 `oldestXidDB`，然后视情况发自动清理信号或立即告警。

### 读一个事务的状态

`transam.c` 的 `TransactionLogFetch(xid)`：先看单条目缓存（`cachedFetchXid`）；非普通 XID 中 `BootstrapTransactionId` 与 `FrozenTransactionId` 返回 `TRANSACTION_STATUS_COMMITTED`，其余返回 `ABORTED`；否则 `TransactionIdGetStatus(xid, &xidlsn)` 读 `pg_xact`，并且**只缓存** `COMMITTED` 或 `ABORTED` 这两个终态（`IN_PROGRESS` 与 `SUB_COMMITTED` 还会变）。

`TransactionIdDidCommit(xid)`：拿到 `COMMITTED` 返回真；`SUB_COMMITTED` 时若 `xid` 早于 `TransactionXmin` 返回假，否则 `SubTransGetParent` 找父，父无效则记一条 WARNING 并返回假，否则递归判断父；其他返回假。`TransactionIdDidAbort` 对称，只是 `SUB_COMMITTED` 时递归判断父是否已回滚、且「父早于 TransactionXmin」时返回真。`TransactionIdCommitTree` 用无效 LSN 调 `TransactionIdSetTreeStatus`；`TransactionIdAsyncCommitTree` 把提交记录的 LSN 传进去；`TransactionIdAbortTree` 写 `ABORTED`。### 为什么「推进」必须排在「扩展」之后

`FullTransactionIdAdvance` 在 `ExtendCLOG`、`ExtendCommitTs`、`ExtendSUBTRANS` 之后才执行。注释说得很清楚：如果扩展失败（比如内存不足、I/O 错），希望下一个事务再试一次 —— 号源还没动，同一个 XID 会被再次分配；如果先推进再扩展，那么扩展失败时这个号已经「发出去了」，却没有地方记录它的状态，下一个事务拿到的号可能就跳过了它，而某个页上却可能已经引用了它。因此顺序必须是「先保证有地方写，再宣告这个号被占用」。

### 一次发号失败的情形

回卷闸门越过 `xidStopLimit` 时抛出的 ERROR 会让当前语句失败。它只在 `IsUnderPostmaster` 为真时触发 —— 也就是说，单用户模式（`postgres --single`）下这个检查被跳过，留作 DBA 修复的逃生口。同样地，自动清理信号也只在 postmaster 之下发。这些条件判断让单用户模式成为一个「可以绕过安全阀」的环境，但也因此要求 DBA 自己清楚在做什么。

## 边界与常见误解


- 以为事务一开始就会拿到 XID：不会。只有真正需要时才分配；只读事务通常没有 XID。
- 以为并行 worker 可以自己拿 XID：不能，`GetNewTransactionId` 在并行模式下直接报错；worker 在并行操作开始时同步事务状态。
- 以为恢复时也可以发号：不能，`RecoveryInProgress()` 时报错；恢复时号源是被 WAL 里看到的 XID 推着走的（`AdvanceNextFullTransactionIdPastXid`）。
- 以为 `GetNewTransactionId` 返回的是推进后的值：它返回的是推进前抄下的那个 `full_xid`，计数器随后才加一。
- 以为发号全程都持着 `XidGenLock`：回卷路径会主动放锁去发信号、打日志、查库名，然后重新拿锁重抄。
- 以为 `ExtendCLOG` 每次都做事：只在 XID 是新页第一个时才零页；一页能放 32768 个，很少发生。
- 以为号源可以一直发下去：到 `xidStopLimit` 就拒绝（单用户模式除外），再往前一步是数据丢失。
- 以为四个阈值是固定的数：它们相对 `oldest_datfrozenxid` 算，由 vacuum 推进时重新设定。
- 以为 `overflowed` 表示「子事务太多出错」：不是，它只是说缓存装不下，读的人得去 `pg_subtrans` 查父。
- 以为查状态会缓存「进行中」：不会，只缓存已提交/已回滚两个终态。
- 以为 `SUB_COMMITTED` 一定意味着提交：父可能后来回滚；所以 `TransactionIdDidCommit` 要递归查父。

## 关键取舍


**取号在锁内做 SLRU 扩张，而不是延迟到第一次写状态时。** 放弃的是「取号极快且无 I/O」这个理想性质——`GetNewTransactionId` 的注释明确承认「even when it's not so fast, no actual I/O need happen unless we're forced to write out a dirty CommitTs or xlog page」。换来的是一个简单的不变量：拿到 XID 的事务一定已经有 CLOG/commit_ts/subtrans 的槽位可用，提交路径不必再处理「页不够」的失败分支。如果把扩张挪到提交侧，提交路径就要能容忍扩张失败并回滚，复杂度会明显上升。真实退化点是 `ExtendCLOG` 失败时的行为：`nextXid` 不推进，下一个事务重试同一个号。

**逼近回卷时先放锁再报警/拒绝，而不是持锁做完。** 源码注释说得很直白：不是为了并发，而是避免在 `get_database_name()` 期间死锁。放弃的是「闸门判定与后续动作的原子性」——放锁后别的后端可能已经推进了 `nextXid`，所以必须重新抄号重来（代码里确实重抄了一遍）。代价是一次重入，收益是不在持锁时做可能触发 catalog 访问的操作。

**`AdvanceNextFullTransactionIdPastXid` 用 epoch 推断而不是显式传入。** 32 位 XID 无法自证属于哪个 epoch，函数靠「现有 epoch + 是否跨界」猜。注释承认这在 WAL/2PC 场景安全，因为活跃跨度不超过一个 epoch。放弃的是「对任意历史 XID 都精确」的能力：一个远早于当前 epoch 的 XID 传进来，函数只会把它当作相邻 epoch 处理（不过由于它开头有「不大于当前 nextxid 就返回」的快退，实际不会造成回退）。真实 caller 是 `src/backend/access/transam/xlogrecovery.c` 的 redo 主循环与 `src/backend/access/transam/xact.c` 的 `xact_redo_commit` / `xact_redo_abort`。

**`AdvanceNextFullTransactionIdPastXid` 在快退判定时无锁读 `nextXid`。** 它只在 `AmStartupProcess() || !IsUnderPostmaster` 时被调用（源码用 `Assert` 把这个前提写死），所以「没有别的进程能改它」是成立的，注释也直接这么写。放弃的是「函数可以被任意进程调用」的通用性；作为交换，恢复期最热的每条记录重放都省掉一次锁获取。如果真有多进程并发调用，这里的无锁快退与后面持锁写回之间会出现「读完发现不需要推进」的错误判断。

- **号源是一把全局锁下的一个计数器**：简单、单调；代价是每次取号都要过同一把锁。靠惰性分配（只读事务不取号）与每次只做加法把临界区压到最短。
- **回卷靠阈值拒绝，而不是靠清理兜底**：到 `xidStopLimit` 直接拒绝发号（单用户模式例外）；宁可停服也不让两个事务共用一个号。
- **回卷路径放锁**：发信号、查库名、打日志都在锁外做，然后重抄号源。代价是要处理「重抄后值变了」；收益是避免在热锁里做可能阻塞的事。
- **`FullTransactionId` 用结构体包起来**：避免 32 位与 64 位之间的隐式转换 —— 这是用类型系统防错的例子。
- **子事务号缓存有上限并带溢出标志**：绝大多数事务子事务很少，缓存命中即可判断活跃；超过上限就退到 `pg_subtrans`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/transam/varsup.c` | `GetNewTransactionId` | 唯一的发号点：持 `XidGenLock` 抄 `nextXid`、做回卷三道闸门、按顺序扩张 CLOG/commit_ts/subtrans、`FullTransactionIdAdvance` 推进号源、把新 XID 登记进 `MyProc->xid` 或子事务缓存，返回带 epoch 的 `FullTransactionId` |
| `src/backend/access/transam/varsup.c` | `ReadNextFullTransactionId` | 持 `XidGenLock` 共享锁只读 `nextXid`，不发号不扩张；`transam.h` 的 `ReadNextTransactionId` 薄包装、`xid8funcs.c` 与 `walsender.c` 两个同名 `TransactionIdInRecentPast`（判断给定 64 位 xid 是否「在近期过去」、可查 CLOG）、`nbtpage.c` 取 safe xid 都靠它观察号源位置 |
| `src/backend/access/transam/varsup.c` | `AdvanceNextFullTransactionIdPastXid` | 恢复期/启动期专用的号源校正：把 `nextXid` 推到给定 32 位 xid 之后一位，靠 `xid < next_xid` 判定跨 epoch 并 `++epoch`，先无锁快退再持排他锁写回 |

## 参考


- [PostgreSQL 文档：事务 ID 回卷与 `autovacuum_freeze_max_age`](https://www.postgresql.org/docs/current/routine-vacuuming.html) —— 回卷闸门三个阈值要防的具体故障
- [PostgreSQL 文档：`pg_control` 与 `nextXid` 的控制文件字段](https://www.postgresql.org/docs/current/app-pgcontroldata.html) —— epoch 与 XID 分开存储的观测点
- [PostgreSQL 官方源码：varsup.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/varsup.c) —— 本文所读的实现

- [PostgreSQL 官方文档：事务 ID 回卷](https://www.postgresql.org/docs/current/routine-vacuuming.html)
- [PostgreSQL 官方文档：事务 ID 的数据类型](https://www.postgresql.org/docs/current/datatype-oid.html)
- [PostgreSQL 源码：varsup.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/varsup.c)
- [PostgreSQL 源码：transam.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/transam.c)

## 与主核 / AI 的关系


暂无直接对应。

XID 回卷是「有限的编号空间 + 永不删除的引用」这一组合的经典后果。它的解法值得记住：不试图让编号永远不重复，而是给「最老的还在被引用的编号」设一个安全的半圈界限，在碰到它之前就让写入停下。任何用递增编号做标识的系统（消息序号、事务号、文件句柄的代数）都会遇到同一问题。

