---
project: postgres
feature: xid-commit-status
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/clog.c
    symbols: [TransactionIdSetTreeStatus, TransactionIdGetStatus]
---

# XID 提交状态（CLOG/pg_xact）

<figure class="wiki-viz" data-viz="postgres-b09-xid-commit-status" data-kind="flow-chart" data-title="XID 提交状态（CLOG/pg_xact）：两位状态、跨页提交与成组更新"></figure>

## 一句话职责


CLOG（`pg_xact`）为事务及其子事务记录最终提交/中止状态，并提供低层状态读取及异步提交持久化所需的 WAL 水位。

CLOG 的逻辑状态不是 XID 分配器：它只为已分配 XID 保存 `IN_PROGRESS`、`COMMITTED`、`ABORTED` 或中间 `SUB_COMMITTED` 状态；XID 分配与是否仍在 ProcArray 活跃由其他事务管理路径负责。`TransactionIdSetTreeStatus` 处理根事务和子事务状态，`TransactionIdGetStatus` 返回单个 XID 的提交状态及一个足以保证相关 commit WAL 已刷新的 LSN 提示。

## 先讲个场景


判断一条记录对你是否可见，第一步要问：写它的那个事务到底提交了没有？答案不在表里，而在一个按事务号直接寻址的位数组里 —— `pg_xact`（源码里仍叫 CLOG）。每个事务号占两个比特，编码「进行中、已提交、已回滚、子事务已提交」四种。全零就是初始状态。它的访问极其频繁：任何一次可见性检查、任何一次索引扫描都会查；所以它必须缓存在共享内存里，这就是一个 SLRU（见 b08）。
写它的难点在于**提交的是一个事务树**：根事务号与它的一串子事务号未必挨在一起，常常落在不同的页上。而每页只能各自原子地更新。如果先把根标成已提交、再标子事务，中间那一瞬间别的事务可能看到「根提交了，可我的快照里子事务的记录却查不到它的结果」；反过来先标子事务也有同样的问题。PostgreSQL 的答案是引入一个中间态：把不在根页的子事务先标成「子事务已提交（但父未定）」，然后原子地提交根页，最后再把其余子事务推进到终态。
这一页讲 `clog.c` 里的语义与算法：位怎么排、跨页提交的三步、同页多提交者的成组更新、与 WAL 的先后关系，以及页的扩展与截断。通用 SLRU 的缓存机制在 b08，子事务到父事务的映射在 b10。

## 数据结构长什么样


### 字节里的两位

常量：`CLOG_BITS_PER_XACT = 2`、`CLOG_XACTS_PER_BYTE = 4`、`CLOG_XACTS_PER_PAGE = BLCKSZ * CLOG_XACTS_PER_BYTE`（8KB 时 32768）、`CLOG_XACT_BITMASK = (1 << 2) - 1`。定位一个事务号的宏/函数：`TransactionIdToPage(xid) = xid / CLOG_XACTS_PER_PAGE`、`TransactionIdToPgIndex(xid) = xid % CLOG_XACTS_PER_PAGE`、`TransactionIdToByte(xid) = PgIndex / 4`、`TransactionIdToBIndex(xid) = xid % 4`。位偏移是 `bshift = TransactionIdToBIndex(xid) * CLOG_BITS_PER_XACT`。写入时用「清掉那两位再或上状态」的方式改一个字节。

四个状态值（`clog.h`）：`TRANSACTION_STATUS_IN_PROGRESS = 0x00`、`TRANSACTION_STATUS_COMMITTED = 0x01`、`TRANSACTION_STATUS_ABORTED = 0x02`、`TRANSACTION_STATUS_SUB_COMMITTED = 0x03`。注意全零恰好就是「进行中」，所以零页天然表示「这里的事务都还没结果」。

### LSN 组

`CLOG_XACTS_PER_LSN_GROUP = 32`（注释要求是 2 的幂），`CLOG_LSNS_PER_PAGE = CLOG_XACTS_PER_PAGE / CLOG_XACTS_PER_LSN_GROUP`，`GetLSNIndex(slotno, xid)` 把「槽号 + 事务号」映射到一个 `group_lsn[]` 的下标。`XactCtl` 作为 SLRU 实例被配置为 `nlsns = CLOG_LSNS_PER_PAGE`。每个组的 `group_lsn` 记录「这一组里最后写入状态的那个事务的提交记录 LSN」。这张表只在共享内存的 SLRU 槽里（不在磁盘），页被换出后信息就丢了 —— 因为页在磁盘上说明它已经被刷过，那时 LSN 已经没有意义。

### 提交树与三种终态

`TransactionIdSetTreeStatus(xid, nsubxids, subxids, status, lsn)` 的 `status` 只能是 `COMMITTED` 或 `ABORTED`。子事务数组是按 XID 升序给的（调用方保证），所以「与根同页的子事务」恰好是数组开头的一段前缀：函数用循环从头找，直到遇到第一个页号不同的就停。

`THRESHOLD_SUBTRANS_CLOG_OPT = 5`：只有子事务数不超过 5 的提交才允许走成组更新。这个阈值受一个静态断言约束 —— 它必须不大于 `PGPROC_MAX_CACHED_SUBXIDS`，因为成组更新时 leader 要靠 `PGPROC` 里的 `subxids` 缓存来拿子事务号。### 为什么是「两位」而不是「一位」

「提交了没有」看似一个布尔就够，但需要区分三种结果：提交、回滚、还没结果。再加一个「子事务已提交但父未定」的中间态，一共四种，恰好两位。如果只留一位，就没法表达回滚 —— 而回滚的事务必须能被看见并跳过，不能与「还没结束」混为一谈。如果留三位或更多，一页能放的事务数就会减半。两位是精确够用的最小值，一页 8KB 装下 32768 个事务。

### 为什么 `group_lsn` 不在磁盘上

LSN 组数组是共享内存里 `SlruSharedData` 的一部分，不是页里的内容。页被换出时它归零，页读进来时也清零（`SimpleLruZeroLSNs`）。这样做的理由是：这个 LSN 只对「还在缓存里、可能尚未写盘的修改」有意义。一旦页已经写到磁盘，说明它写之前已经刷过对应的 WAL，那个 LSN 就没用了；而且页本身在磁盘上没有地方放它（放了就会改页的格式）。所以「LSN 信息在内存里、状态在盘上」是有意的不对称。

### 截断用的元数据

`TruncateCLOG` 里有两个东西一起变：删掉旧段之前先把共享的 `oldestClogXid` 往前推进（在 `XidGenLock` 保护下），让并发的状态查询知道「这个 XID 以前的状态不要再去找了」；然后写一条 `xl_clog_truncate` 记录（含 `pageno`、`oldestXact`、`oldestXactDb`），让备库也能删掉同样的段。`CLOGPagePrecedes` 是给 SLRU 的页序比较函数，用环绕意义比较页号。

## 机制是什么



CLOG 的逻辑状态不是 XID 分配器：它只为已分配 XID 保存 `IN_PROGRESS`、`COMMITTED`、`ABORTED` 或中间 `SUB_COMMITTED` 状态；XID 分配与是否仍在 ProcArray 活跃由其他事务管理路径负责。`TransactionIdSetTreeStatus` 处理根事务和子事务状态，`TransactionIdGetStatus` 返回单个 XID 的提交状态及一个足以保证相关 commit WAL 已刷新的 LSN 提示。

本页关注事务树的提交/中止状态语义，不展开 b08 的通用 SLRU bank/page I/O 算法，也不负责 b10 的 subXID→parent XID 映射或 MultiXact 成员状态。CLOG 在两个事务落入不同页时分批更新，利用 `SUB_COMMITTED` 中间态使并发状态查询不会观察到根事务已提交而其子事务仍被错误当作独立未提交。

pg_xact 的语义可以概括成一句话：**两位表示一个事务的最终裁定**。难点不在读写，而在「裁定」并不是一次原子写 —— 一次提交要同时影响根与若干子事务，而它们分散在多个页里。`SUB_COMMITTED` 这个状态就是为此存在的：它表示「子事务已经决定提交，但还要等父事务的裁定」。有了它，提交可以拆成「远处的子事务先进入中间态 → 根页原子定案 → 其余推进到终态」三步，而任何观察者在中途看到的都是自洽的：要么父还没提交（中间态不会被当作终态），要么整体已经提交。

把这件事放在整个事务提交的流程里看会更清楚。提交一条事务大致要做：写一条提交的 WAL 记录（含已提交的子事务号、要删的文件、失效消息等）→ 让这条记录按同步或异步的约定落盘 → 在 pg_xact 里把根与子事务标成「已提交」→ 把该事务从进程数组里移除（它不再算运行）→ 释放锁。pg_xact 的写入是其中的第三步，它前后各有依赖：之前必须保证「即使现在崩溃，恢复也能从 WAL 重放出这个提交」；之后才能让别的事务把它当成已提交而清理旧版本。

也正因为这个位置，它的状态更新必须与 WAL 保持两条纪律。**同步提交**：调用方在写状态之前已经把提交记录刷到了磁盘，所以写入状态时不需要再记 LSN。**异步提交**：提交记录只是插进了 WAL 缓冲，还没刷盘；此时如果状态位先落盘，崩溃后就会看到「事务已提交、但提交记录没了」—— 恢复会把这个事务当成没发生过，可别的页可能已经按它已提交清理了旧数据。所以异步提交时要把提交记录的 LSN 一起带进来，记在页的 LSN 组里，并让写页的人先刷 WAL 再写。

## 怎么实现的



1. XID 通过 `TransactionIdToPage/Byte/BIndex` 定位 `pg_xact` 页、字节和字节内位域；`CLOG_BITS_PER_XACT` 为 2，因此一个字节编码多个 XID。`XactCtl` 配置为带 `group_lsn` 的 SLRU，但具体缓存读写交由 b08 负责。
2. `TransactionIdSetTreeStatus` 找出子事务中与根 XID 位于同一页的前缀。同页时一次持 bank lock 后写根和子事务；跨页提交时先把其他页子事务置为 `SUB_COMMITTED`，再原子更新根页及同页子事务为终态，最后将其余子事务从中间态推进到终态。
3. 每页更新由 `TransactionIdSetPageStatus` 取得对应 bank lock；若小型事务树满足条件且锁竞争，可经 `TransactionGroupUpdateXidStatus` 让同页多个提交者由 leader 一次更新，否则普通等待锁。`TransactionIdSetPageStatusInternal` 更新状态位及 dirty 标记。
4. 异步提交将 commit record LSN 传入状态写入，并在 SLRU `group_lsn` 中保留所属 XID 组里最高 LSN；写页前确保此 WAL 水位持久化。同步提交 caller 已在状态更新前刷 WAL，因此可传 invalid LSN；abort 状态不需按该路径先刷 commit WAL。
5. `TransactionIdGetStatus` 只读加载相应页并读取状态位及所在 LSN 组值，释放 bank lock 后返回。该 LSN 可能是同组较晚事务的 LSN，或历史已落盘页返回 invalid，不承诺等于精确的 commit record LSN。

1. XID 通过 `TransactionIdToPage/Byte/BIndex` 定位 `pg_xact` 页、字节和字节内位域；`CLOG_BITS_PER_XACT` 为 2，因此一个字节编码多个 XID。`XactCtl` 配置为带 `group_lsn` 的 SLRU，但具体缓存读写交由 b08 负责。
2. `TransactionIdSetTreeStatus` 找出子事务中与根 XID 位于同一页的前缀。同页时一次持 bank lock 后写根和子事务；跨页提交时先把其他页子事务置为 `SUB_COMMITTED`，再原子更新根页及同页子事务为终态，最后将其余子事务从中间态推进到终态。
3. 每页更新由 `TransactionIdSetPageStatus` 取得对应 bank lock；若小型事务树满足条件且锁竞争，可经 `TransactionGroupUpdateXidStatus` 让同页多个提交者由 leader 一次更新，否则普通等待锁。`TransactionIdSetPageStatusInternal` 更新状态位及 dirty 标记。
4. 异步提交将 commit record LSN 传入状态写入，并在 SLRU `group_lsn` 中保留所属 XID 组里最高 LSN；写页前确保此 WAL 水位持久化。同步提交 caller 已在状态更新前刷 WAL，因此可传 invalid LSN；abort 状态不需按该路径先刷 commit WAL。
5. `TransactionIdGetStatus` 只读加载相应页并读取状态位及所在 LSN 组值，释放 bank lock 后返回。该 LSN 可能是同组较晚事务的 LSN，或历史已落盘页返回 invalid，不承诺等于精确的 commit record LSN。

还有几处实现细节。其一，`TransactionIdSetStatusBit` 里有一条断言限制状态转换只能从零或从 `SUB_COMMITTED` 到别的状态，或者在恢复中重复写同一个状态；这是为了防止状态被来回改写。其二，`TransactionIdSetPageStatusInternal` 中，当 `status == COMMITTED` 时，同页的子事务先被标成 `SUB_COMMITTED`、根再被标成 `COMMITTED`、最后子事务再被标成 `COMMITTED` —— 即使它们在同一页，这个顺序也照走，因为注释说页在写出时可能只写走一半的位。其三，`ExtendCLOG` 只在「新 XID 是某页的第一个」时才动作（注意环绕之后第 0 页的第一个是 `FirstNormalTransactionId`），它 `SimpleLruZeroPage` 后写一条 `CLOG_ZEROPAGE` 记录；redo 侧据此把对应页零出来。

还有几个与外部协作的接口需要说明。`BootStrapCLOG` 在初始化数据库时把第 0 页零出来（引导时还没有 WAL）；`StartupCLOG` 在启动时把 SLRU 的 `latest_page_number` 设为当前 `nextXid` 所在的页；`TrimCLOG` 在恢复结束时把当前页里 `nextXid` 之后的部分清零，理由在注释里：子事务的提交只写 pg_xact 不写 WAL，所以恢复后的 `nextXid` 有可能小于上一次生命里实际写过的 XID，得把那些残留的位清掉。

`clog_redo` 处理两种记录：`CLOG_ZEROPAGE` 调 `SimpleLruZeroPage` 把这一页零出来；`CLOG_TRUNCATE` 调用 `SimpleLruTruncate` 删段并更新 `oldestClogXid`。注意后者：备库重放这条记录时也删掉同样的段，这样它不会因为主库已经删了而自己的目录一直膨胀。`clogsyncfiletag` 是给同步请求处理器用的，把一个 `FileTag` 转成 `pg_xact` 段文件的路径。

还有一个性能上的细节：`TransactionIdSetPageStatus` 的注释里强调，group update 只在「同一页、子事务不多、且要更新的 XID 正是本进程 `PGPROC` 里记着的那些」时启用。为什么限制这么严？因为 leader 代表别人写状态时，要从对方的 `PGPROC` 里读出 `subxidStatus` 与 `subxids` 缓存 —— 这些只有在对方确实是提交自己的事务、且没有溢出缓存时才是完整可信的。`StaticAssertDecl` 在编译期保证了阈值不超过缓存容量，这是一条用编译期断言维护的不变式。

## 一次操作里数据怎么变


### 一次提交的状态写入

`TransactionIdSetTreeStatus` 先算根所在页 `pageno`，扫子事务直到页不同为止得到 `nsubxids_on_first_page`。若所有子事务都在根页（`i == nsubxids`），就一次 `TransactionIdSetPageStatus(xid, nsubxids, subxids, status, lsn, pageno, true)` 完事。

否则（跨页）：如果这次是提交，先调 `set_status_by_pages(nsubxids - nsubxids_on_first_page, subxids + nsubxids_on_first_page, TRANSACTION_STATUS_SUB_COMMITTED, lsn)` —— 把**不在根页**的子事务按页分组，逐页标成 `SUB_COMMITTED`（根页上的那些先不动，免得同一页被写两次）。然后对根页调 `TransactionIdSetPageStatus(xid, nsubxids_on_first_page, subxids, status, lsn, pageno, false)` —— 这一步把根和同页子事务一起置成终态。最后再 `set_status_by_pages(剩余部分, status, lsn)` 把那些 `SUB_COMMITTED` 推进到 `COMMITTED`。若这次是回滚，就没有中间态这一步：因为「回滚」没有「父未定」的歧义。

`set_status_by_pages` 自己按页分组，每组一次 `TransactionIdSetPageStatus(InvalidTransactionId, num_on_page, subxids + offset, status, lsn, pageno, false)`。

`TransactionIdSetPageStatus` 是关键的一步：算 bank 锁；判断能否走成组路径（`all_xact_same_page` 为真、`xid == MyProc->xid`、子事务数不超过阈值且与本进程 `PGPROC` 里缓存的完全一致）；能走就先 `LWLockConditionalAcquire` 试一下 —— 立刻拿到就直接更新；拿不到则调 `TransactionGroupUpdateXidStatus` 试图让 leader 代劳；都不行就退到 `LWLockAcquire` 排他等锁，然后 `TransactionIdSetPageStatusInternal`。

`TransactionIdSetPageStatusInternal` 先 `SimpleLruReadPage(XactCtl, pageno, !XLogRecPtrIsValid(lsn), &xid)` 取槽（注意第三个参数：lsn 有效时不允许拿一个正在写的页，因为修改不能混进那次还没等 WAL 的写出）。若 `xid` 有效，先把同页的子事务（`COMMITTED` 时）标成 `SUB_COMMITTED`，再把根置为 `status`；然后对每个子事务调 `TransactionIdSetStatusBit`。最后把槽的 `page_dirty` 置真。

`TransactionIdSetStatusBit` 读旧值、断言这次转换合法（从零或 `SUB_COMMITTED` 到目标，或已经是目标 —— 恢复时允许重复），写入新值；若 `lsn` 有效且比该 LSN 组的现值大，就更新 `group_lsn`。

### 成组更新里数据怎么走

`TransactionGroupUpdateXidStatus(xid, status, lsn, pageno)`：先把自己的 `clogGroupMember*` 字段填好；循环地读 `ProcGlobal->clogGroupFirst`、检查链头成员的页是不是自己的页（不同就清标志退出，返回假）、把自己 `clogGroupNext` 指向链表、CAS 把 `clogGroupFirst` 设成自己的进程号。CAS 成功说明自己进了链：如果链原来是空的，自己就是 leader。if 链非空，自己是 follower：`PGSemaphoreLock(proc->sem)` 睡着，醒来后检查 `clogGroupMember` 为假就返回真；顺手把被吸收的多余信号量计数还回去（`PGSemaphoreUnlock`）。

leader 拿到原页的 bank 锁之后，`pg_atomic_exchange_u32(&ProcGlobal->clogGroupFirst, INVALID_PROC_NUMBER)` 一次性把整条链取下来（注释解释：一个一个弹出会有 ABA 问题）。然后沿链逐个调 `TransactionIdSetPageStatusInternal`；如果遇到另一个 bank 的页，先放旧锁再拿新锁（注释说这种情况很少）。放锁之后再逐个唤醒 follower —— 放锁之后再叫醒，是为了缩短临界区。

### 读一个事务的状态

`TransactionIdGetStatus(xid, &lsn)`：`SimpleLruReadPage_ReadOnly(XactCtl, pageno, &xid)` 拿槽（只读版本，自己管锁）；从页里取两位；同时把 `group_lsn[GetLSNIndex(slotno, xid)]` 写进 `*lsn`；放 bank 锁，返回状态。它的注释强调返回的 LSN 是保守上界：可能是同一组里更晚的事务的 LSN；若这个页早已落到磁盘，返回的是无效值。调用方（`transam.c` 的 `TransactionLogFetch`）据此知道：若状态是提交，刷 WAL 到该 LSN 或更晚，就能保证这条提交记录已在盘上。

## 边界与常见误解


- 以为「进行中」是因为 XID 被分配了还没用完：全零也是进行中，所以一个从未被写过的位置看起来就是进行中；要区分「还没结束」与「根本没有这个事务」得看 XID 是否已分配、是否在 ProcArray 里。
- 以为 CLOG 会为每次状态变化写一条 WAL：不会。提交/回滚本身由 `xact.c` 写 WAL 记录；pg_xact 里的两位只是它的结果，不是独立的日志事件。
- 以为跨页提交是「把两页一起改」：做不到。靠的是 `SUB_COMMITTED` 中间态加三步更新。
- 以为 `SUB_COMMITTED` 会出现在已提交的事务的最终状态里：它是中间态，最后都会被推进到 `COMMITTED`。
- 以为读到的 LSN 就是那条提交记录的位置：它是同一组里可能更晚的事务的 LSN，或者无效；只是保证「刷到它就够了」。
- 以为异步提交的状态更新会等这个大 LSN 刷完：不会，它只把 LSN 记进 `group_lsn`；真正刷盘发生在写这个 SLRU 页之前（`SlruPhysicalWritePage`）。
- 以为成组更新对任何提交都启用：只有同页、子事务数不超过 5、且与 `MyProc` 缓存一致的提交才走；否则退回普通加锁。
- 以为成组更新时 leader 可以更新任意页：成员必须与组长的页相同，不同页的进程会被拒绝加入并自己走普通路径。
- 以为 `TrimCLOG` 是截断：它是把当前页里 `nextXid` 之后的部分清零，不是删文件；删文件是 `TruncateCLOG`。
- 以为截断前不需要刷 WAL：先 `XLogFlush` 保证带冻结计划的事务状态已经落盘，再删段、写 `CLOG_TRUNCATE`。

## 关键取舍


- **跨页树提交采用中间状态与分阶段更新（源码事实）**：每页锁只能提供页内原子修改，故把其他页子事务先标成 `SUB_COMMITTED`，再提交根事务页，最后完成剩余页；避免持有多个 bank lock 的长锁序，但操作不是单一物理页写入。
- **按一组 XID 记录最大 WAL LSN（源码事实）**：`CLOG_XACTS_PER_LSN_GROUP` 是 32，`GetLSNIndex` 将一组映射到一个 group LSN；节省共享元数据空间，但查询返回的是保守上界而不是单事务精确提交 LSN。保留每个 XID 精确 LSN 会显著增加元数据需求。
- **同页小型提交可 group update（源码事实）**：竞争时同一 leader 汇总同页状态更新，减少 bank lock 反复交接；group 仅接受适合条件和相同页的成员，失败 caller 回退到普通独占锁路径。实际 caller `RecordTransactionCommit` 在 `xact.c` 完成提交状态写入；若让 group 接受跨页更新，就必须增加跨 bank 锁协调且可能制造死锁。
- **CLOG 状态更新记录与 WAL commit record 分工（源码事实）**：commit/abort 事务事件本身由 `xact.c` 生成 WAL，CLOG 不重复为每次状态位变化写一条 WAL；新页清零仍需要自己的 WAL 记录。若每个状态位都另写 WAL，会重复记录本已可重放的事务终态事件。

- **跨页树提交采用中间状态与分阶段更新（源码事实）**：每页锁只能提供页内原子修改，故把其他页子事务先标成 `SUB_COMMITTED`，再提交根事务页，最后完成剩余页；避免持有多个 bank lock 的长锁序，但操作不是单一物理页写入。
- **按一组 XID 记录最大 WAL LSN（源码事实）**：`CLOG_XACTS_PER_LSN_GROUP` 是 32，`GetLSNIndex` 将一组映射到一个 group LSN；节省共享元数据空间，但查询返回的是保守上界而不是单事务精确提交 LSN。保留每个 XID 精确 LSN 会显著增加元数据需求。
- **同页小型提交可 group update（源码事实）**：竞争时同一 leader 汇总同页状态更新，减少 bank lock 反复交接；group 仅接受适合条件和相同页的成员，失败 caller 回退到普通独占锁路径。实际 caller `RecordTransactionCommit` 在 `xact.c` 完成提交状态写入；若让 group 接受跨页更新，就必须增加跨 bank 锁协调且可能制造死锁。
- **CLOG 状态更新记录与 WAL commit record 分工（源码事实）**：commit/abort 事务事件本身由 `xact.c` 生成 WAL，CLOG 不重复为每次状态位变化写一条；只对「零页」与「截断」这两种结构变化写 WAL。
- **读到的 LSN 故意不精确**：它保证的是「刷到它或更晚，提交记录就一定在盘上」，而不是告诉你提交记录在哪。这让元数据表保持很小。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/transam/clog.c` | `TransactionIdSetTreeStatus` | 将根事务及子事务按页批次推进到提交或中止状态 |
| `src/backend/access/transam/clog.c` | `TransactionIdGetStatus` | 读取状态位并返回该 XID 所属组的 WAL 刷新水位 |

| `src/backend/access/transam/clog.c` | `TransactionIdSetTreeStatus` | 事务树的提交/回滚状态写入 |
| `src/backend/access/transam/clog.c` | `TransactionIdSetPageStatus` | 一页的状态写入，含成组更新判断 |
| `src/backend/access/transam/clog.c` | `TransactionGroupUpdateXidStatus` | 同页提交者由 leader 一次更新 |
| `src/backend/access/transam/clog.c` | `TransactionIdSetStatusBit` | 改两位并更新 group_lsn |
| `src/backend/access/transam/clog.c` | `TransactionIdGetStatus` | 读两位并返回保守的 LSN |
| `src/backend/access/transam/clog.c` | `ExtendCLOG` | 新页零页并写 CLOG_ZEROPAGE |
| `src/backend/access/transam/clog.c` | `TruncateCLOG` | 刷 WAL、写 CLOG_TRUNCATE、删旧段 |
| `src/include/access/clog.h` | `XidStatus` | 四种状态常量 |

## 与主核 / AI 的关系


暂无直接对应。提交状态表是历史事务结果查询，不等同于活跃事务集合、XID 分配器或主核自己的事务状态表示。

这里最值得学的是「用中间状态把一个不可原子化的操作拆成可原子化的小步」。`SUB_COMMITTED` 的语义完全是为并发观察者设计的：只要每个人在任何时刻读到的答案都落在「安全」的几种组合里，就不需要让整个操作一步完成。这与分布式事务里的「准备」状态、与数据库写入里的「预写」都是同一类思路。

## 参考


- [PostgreSQL 文档：事务 ID 与可见性](https://www.postgresql.org/docs/current/transaction-id.html) —— 支撑事务 ID 状态与可见性背景。
- [PostgreSQL 官方源码：clog.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/clog.c) —— 支撑事务树写状态、group LSN 与状态读取细节。
- [PostgreSQL 官方源码：xact.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xact.c) —— 支撑 commit WAL 与状态更新的实际调用关系。

- [PostgreSQL 官方文档：pg_xact 与事务状态](https://www.postgresql.org/docs/current/storage-file-layout.html)
- [PostgreSQL 官方文档：事务提交与异步提交](https://www.postgresql.org/docs/current/runtime-config-wal.html)
- [PostgreSQL 源码：clog.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/clog.c)
- [PostgreSQL 源码：clog.h](https://github.com/postgres/postgres/blob/master/src/include/access/clog.h)

