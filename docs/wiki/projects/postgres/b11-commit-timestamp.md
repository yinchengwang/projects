---
project: postgres
feature: commit-timestamp
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/commit_ts.c
    symbols: [TransactionTreeSetCommitTsData, TransactionIdGetCommitTsData]
---

# 提交时间戳存储

<figure class="wiki-viz" data-viz="postgres-b11-commit-timestamp" data-kind="flow-chart" data-title="提交时间戳存储：pg_commit_ts 的条目、区间与开关传播"></figure>

## 一句话职责


`commit_ts` 模块把每个事务（含其子事务）的提交时间与复制原点持久化到一条独立的 SLRU 里，并提供按 XID 反查该时间的能力。

`pg_xact` 只能回答「这个 XID 提交还是回滚」，回答不了「什么时候提交的」。`commit_ts` 是为后者新建的一条 SLRU：`CommitTimestampEntry` 只有两个字段，`TimestampTz time` 与 `ReplOriginId nodeid`（源码注释明确它按 8+2 字节计），页内条目数 `COMMIT_TS_XACTS_PER_PAGE` 由 `BLCKSZ` 除以该结构体大小推出，页号与页内槽位分别由 `TransactionIdToCTsPage`、`TransactionIdToCTsEntry` 从 XID 直接算出。因此它和 CLOG 一样是「XID 号段直接寻址」的定长数组，没有索引、没有 B-tree。

## 先讲个场景


`pg_xact` 告诉你一个事务是提交了还是回滚了，但不告诉你它是**什么时候**提交的。有些需求偏偏要这个时间：审计上「这一行是哪天改的」、逻辑复制与增量备份要按时间点对数据做划分、`pg_xact_commit_timestamp()` 这个函数就是来查它的。这些时间存在 `pg_commit_ts` 目录下，由 `commit_ts.c` 管理 —— 它和 `pg_xact` 长得很像：按 XID 直接寻址的定长数组，走 SLRU 缓存（见 b08），每页放若干项。
但有几个地方与 `pg_xact` 明显不同。第一，它是**可选的**：`track_commit_timestamp` 默认关闭，关闭时这个模块完全不工作，也没有任何数据；它甚至可以在运行期由主库开启或关闭，并通过 WAL 把开关状态传给备库。第二，它**不写「每次提交一条 WAL」**：事务提交本身在 `xact.c` 里已经写了一条提交记录，重放那条记录时会顺便把时间戳再写一遍；`commit_ts.c` 只对「把一页清零」和「删掉旧段」这两种没有别的记录能体现的动作写 WAL。第三，它存的不只是时间，还有**复制源编号** —— 这个时间是从哪个节点来的。
这一页讲 `commit_ts.c`：一项的结构与页布局、写入时按页分组、读取时的缓存与区间短路、激活与停用、以及两种 WAL 记录。SLRU 通用机制在 b08，提交状态在 b09。

## 数据结构长什么样


### 一项：`CommitTimestampEntry`

```c
typedef struct CommitTimestampEntry
{
    TimestampTz time;
    ReplOriginId nodeid;
} CommitTimestampEntry;
```

`SizeOfCommitTimestampEntry` 定义为 `offsetof(CommitTimestampEntry, nodeid) + sizeof(ReplOriginId)` —— 源码注释说这是「8+2 字节」，也就是不取结构体的对齐大小、只算实际用到的字节数。`COMMIT_TS_XACTS_PER_PAGE = BLCKSZ / SizeOfCommitTimestampEntry`（8KB 页时 744 项）。定位：`TransactionIdToCTsPage(xid) = xid / COMMIT_TS_XACTS_PER_PAGE`，`TransactionIdToCTsEntry(xid) = xid % COMMIT_TS_XACTS_PER_PAGE`。写一项就是 `memcpy` 到 `page_buffer[slotno] + SizeOfCommitTimestampEntry * entryno`。

注意源码里的一句提醒：这个结构一旦变大，`SlruScanDirectory` 允许的最长文件名可能就不够用了 —— 这是一个「常量之间隐式耦合」的例子。

### 共享状态：`CommitTimestampShared`

字段：`TransactionId xidLastCommit`、`CommitTimestampEntry dataLastCommit`、`bool commitTsActive`。受 `CommitTsLock` 保护；有些地方无锁读 `commitTsActive`，源码在每处都给了理由（比如 standby 上唯一改它的是恢复进程，而调用者也是恢复进程）。

### 有效区间

`TransamVariables` 里有两个字段 `oldestCommitTsXid` 与 `newestCommitTsXid`，由 `CommitTsLock` 保护。它们表示「这个范围内的事务才可能有时间戳」。查询落在这个范围外就返回「没有」。`SetCommitTsLimit` 与 `AdvanceOldestCommitTsXid` 负责调整它们，规则是只往「更保守」的方向走：oldest 只能前推、newest 只能后移（或在端点无效时一并设置）。

### 模块的 GUC 与开关

`track_commit_timestamp` 是 PGC_POSTMASTER 级别的参数（`ExtendCommitTs` 的注释明确说实现依赖这一点）。激活状态保存在共享内存里而不是只读 GUC，就是为了让备库能跟随主库的状态。### 为什么一项是「时间 + 节点号」而不是只有时间

逻辑复制的世界里，一个事务可能是在另一个节点上先提交的，然后它的效果被复制到本节点。这时本节点记下的「提交时间」如果只存时间，就分不清它是本地提交的还是从别处传来的。`nodeid`（复制源编号）补上了这一层：时间戳属于哪个源。没有启用逻辑复制或不需要区分来源时，它就是一个表示「本地」的特殊值。

### 为什么每页是 744 项

8KB 的页除以 10 字节得到 819 余 8 —— 余下的 8 字节不能用（一页里只能放整数个条目），所以每页 744 项。这个数不是 2 的幂，于是页号与槽号的换算是真正的除法与取余，不能用移位。源码注释特别提到：如果把结构体加大，`SlruScanDirectory` 认为合法的文件名长度可能不够 —— 因为 SLRU 的段文件名长度是按「每段多少页」推出来的，而每段页数又取决于每页项数。这类由常量推出来的常量之间的依赖，改动时容易漏。

### 共享结构的位置

`commitTsShared` 指向一块共享内存，由 `CommitTsShmemInit` 在启动时分配。`CommitTsShmemRequest` 向 SLRU 申请槽数：`CommitTsShmemBuffers` 按 `track_commit_timestamp` 是否开启决定要不要缓冲，关闭时不给。`CommitTsLock` 是保护这块共享结构的一把普通 LWLock（不是 SLRU 的 bank 锁）。两种锁各管一摊：`CommitTsLock` 管「全局的缓存值与开关、端点」，bank 锁管「某一页的缓冲槽」。

## 机制是什么


`pg_xact` 只能回答「这个 XID 提交还是回滚」，回答不了「什么时候提交的」。`commit_ts` 是为后者新建的一条 SLRU：`CommitTimestampEntry` 只有两个字段，`TimestampTz time` 与 `ReplOriginId nodeid`（源码注释明确它按 8+2 字节计），页内条目数 `COMMIT_TS_XACTS_PER_PAGE` 由 `BLCKSZ` 除以该结构体大小推出，页号与页内槽位分别由 `TransactionIdToCTsPage`、`TransactionIdToCTsEntry` 从 XID 直接算出。因此它和 CLOG 一样是「XID 号段直接寻址」的定长数组，没有索引、没有 B-tree。

它负责的是**时间戳本身的存取与有效区间**，不负责判定事务结局。谁提交、何时提交由 `xact.c` 的事务提交路径决定，本模块只是被调用者；XID 的分配与回卷由 `varsup.c` 驱动（`ExtendCommitTs` 由 `GetNewTransactionId` 调用），本模块只顺势扩张自己的页。它也不产出「每次提交一条 WAL」——文件头注释写清了原因：提交路径本身会写 XACT 记录，redo 重放那条记录时会再执行一次 `TransactionTreeSetCommitTsData`，所以这里只对**页初始化与截断**这两种不体现在别的记录里的动作写 WAL（`COMMIT_TS_ZEROPAGE`、`COMMIT_TS_TRUNCATE`）。

模块可开关，且开关状态是跨节点传播的。`ActivateCommitTs` / `DeactivateCommitTs` 存在的理由在源码注释里：它可能被运行期启用，主库的启用/停用要通过 redo 传播到 standby，别的 SLRU 没有这个性质。激活状态放在共享结构 `CommitTimestampShared`（`xidLastCommit`、`dataLastCommit`、`commitTsActive`）里，而不是只读 GUC，正是为了让 standby 能跟随主库。

commit_ts 与 pg_xact 在结构上是「同一类东西」：一条按 XID 直接寻址的定长表，每项一个固定大小的值。区别在值的含义与生命周期：pg_xact 是两位状态、必须永久保留（直到被 vacuum 截断）；commit_ts 是 10 字节的「时间加节点」，可以整个模块关掉、整段删掉，并且只在开启后的 XID 范围内有效。

它还有一个别的 SLRU 没有的性质：**开关状态要跨节点传播**。`track_commit_timestamp` 在主库上从关到开，会产生一条 `XLOG_PARAMETER_CHANGE` 记录，备库重放它时调用 `CommitTsParameterChange` 来激活自己的模块 —— 否则主库写的时间戳备库就重放不出来。这解释了为什么激活状态放在共享内存（`commitTsShared->commitTsActive`）而不是只在 GUC 里：备库的 GUC 可能与主库不同。

## 怎么实现的


写入走 `TransactionTreeSetCommitTsData(xid, nsubxids, subxids, timestamp, nodeid)`，四个要点：

1. 先做无锁读 `commitTsShared->commitTsActive` 的短路。注释说明这里可以不加锁：standby 上唯一会改这个标志的是恢复进程，而唯一调用本函数的也是恢复进程。
2. `newestXact` 取子事务数组末元素或父 XID，用于后面推进 `newestCommitTsXid`。
3. **按页分组**：以 `headxid = xid` 起，扫描 `subxids` 直到出现落入另一页的元素，把这一组交给 `SetXidCommitTsInPage` 一次性写；然后以跨界那个子事务为新 head 继续。这样一棵子事务树里每一页只取一次锁、只 `SimpleLruReadPage` 一次，而不是每个 XID 各来一遍。`SetXidCommitTsInPage` 持的是 `SimpleLruGetBankLock(CommitTsCtl, pageno)`——**每页一把**的 bank 锁，不是全 SLRU 一把大锁。
4. 更新共享缓存：持 `CommitTsLock` 排他写 `xidLastCommit` / `dataLastCommit`，并在 `TransactionIdPrecedes` 判定需要时把 `TransamVariables->newestCommitTsXid` 前推。这两个 XID 边界字段在 `TransamVariablesData` 里声明为受 `CommitTsLock` 保护。

读取走 `TransactionIdGetCommitTsData`，返回 `bool` 表示「有没有查到」：

1. `InvalidTransactionId` 直接报错；frozen / bootstrap 这类非普通 XID 直接返回 `*ts = 0` 与 `false`（注释：它们等于「很久以前就提交了」）。
2. 持 `CommitTsLock` 共享锁检查 `commitTsActive`，未启用则 `error_commit_ts_disabled` 抛错，hint 会区分主库与 standby 两种场景提示去设 `track_commit_timestamp`。
3. 命中 `xidLastCommit` 就直接返回内存里的缓存值——最近一次提交是最热的查询点，不必碰 SLRU。
4. 未命中则先拷出 `oldestCommitTsXid` / `newestCommitTsXid` 再放锁，用 `TransactionIdPrecedes` 做区间判断；落在区间外直接返回 `false`，**不去读 SLRU**，这样也避开了已被截断的段。
5. 区间内才 `SimpleLruReadPage_ReadOnly` 读页并 `memcpy` 出条目。注意这个函数是「返回时仍持 bank 锁」的约定，所以调用方补一次 `LWLockRelease(SimpleLruGetBankLock(...))`。

生命周期由几条路径配合：`ExtendCommitTs` 在 `GetNewTransactionId` 持 `XidGenLock` 期间被调用，只在「本页第一个 XID」时动作（并特判回卷后页 0 的首个 XID 是 `FirstNormalTransactionId`），零化该页并写 `COMMIT_TS_ZEROPAGE`；`TruncateCommitTs` 先 `SlruScanDirCbReportPresence` 判断有无可删文件，有才写 `COMMIT_TS_TRUNCATE` 再 `SimpleLruTruncate`；`CheckPointCommitTs` 只是 `SimpleLruWriteAll`。redo 侧 `commit_ts_redo` 只认这两个 opcode，其余 `elog(PANIC)`。

## 一次操作里数据怎么变


### 一次提交的时间戳写入

`TransactionTreeSetCommitTsData(xid, nsubxids, subxids, timestamp, nodeid)`：先看 `commitTsShared->commitTsActive`，假则直接返回。然后算 `newestXact`：有子事务取 `subxids[nsubxids - 1]`，否则取 `xid`。接着按页分组：`headxid = xid`、`i = 0`；循环里算 `pageno = TransactionIdToCTsPage(headxid)`，从 `i` 起扫 `subxids` 直到页号不同得到 `j`；调 `SetXidCommitTsInPage(headxid, j - i, subxids + i, timestamp, nodeid, pageno)` 写这一组（head 加 `subxids[i..j-1]`）。若 `j >= nsubxids` 说明写完了，跳出；否则 `headxid = subxids[j]`、`i = j + 1`，继续下一组。

`SetXidCommitTsInPage`：`SimpleLruGetBankLock(CommitTsCtl, pageno)` 拿排他锁，`SimpleLruReadPage(CommitTsCtl, pageno, true, &xid)` 取槽，对 head 与每个子事务调 `TransactionIdSetCommitTs`（把 `time` 与 `nodeid` 拷进对应位置），置 `page_dirty[slotno] = true`，放锁。

所有页写完之后：`LWLockAcquire(CommitTsLock, LW_EXCLUSIVE)`，把 `xidLastCommit = xid`、`dataLastCommit.time = timestamp`、`dataLastCommit.nodeid = nodeid`；若 `newestCommitTsXid` 早于 `newestXact` 就把它推进；放锁。

### 一次读取

`TransactionIdGetCommitTsData(xid, ts, nodeid)`：无效 xid 直接报错（「cannot retrieve commit timestamp for transaction %u」）；非普通 xid（冻结、引导）返回假并把时间置 0。然后拿 `CommitTsLock` 共享锁，若 `!commitTsActive` 报错（提示检查 `track_commit_timestamp`，在恢复中则提示去主库设置）。若 `xid == xidLastCommit`，直接用缓存返回。否则在锁下读 `oldestCommitTsXid` 与 `newestCommitTsXid`，放锁；若端点无效、或 `xid` 早于 oldest、或晚于 newest，返回假。否则 `SimpleLruReadPage_ReadOnly(CommitTsCtl, pageno, &xid)` 拿页，拷出那一项，放 bank 锁，返回值 `*ts != 0`。

### 激活与停用

`ActivateCommitTs`：引导模式跳过；拿 `CommitTsLock` 看是否已激活（是则返回）；取 `nextXid` 的页号写到 `latest_page_number`；再拿锁，若 `oldestCommitTsXid` 无效就把它与 `newestCommitTsXid` 都设为 `ReadNextTransactionId()`；若当前页文件不存在则 `SimpleLruZeroAndWritePage` 建出来；最后置 `commitTsActive = true`。`DeactivateCommitTs`：在排他锁下把 `commitTsActive` 置假、`xidLastCommit` 置无效、时间置负无穷（`TIMESTAMP_NOBEGIN`）、nodeid 置无效、两端点置无效，并 `SlruScanDirectory(..., SlruScanDirCbDeleteAll, NULL)` 删掉全部文件。

启动时 `CompleteCommitTsInitialization` 按 GUC 决定激活还是停用；重放 `XLOG_PARAMETER_CHANGE` 时 `CommitTsParameterChange(newvalue, oldvalue)` 按主库的状态激活或停用本地模块。

### 页的扩展、截断与重放

`ExtendCommitTs(newestXact)`：未激活返回；非页首 XID 返回（含 `FirstNormalTransactionId` 特例）；否则拿页锁、`SimpleLruZeroPage`、非恢复中则 `XLogSimpleInsertInt64(RM_COMMIT_TS_ID, COMMIT_TS_ZEROPAGE, pageno)`。`TruncateCommitTs(oldestXact)`：先扫目录看有没有可删的段（没有就返回，不写 WAL）；有则写一条 `COMMIT_TS_TRUNCATE`（`xl_commit_ts_truncate{pageno, oldestXid}`），再 `SimpleLruTruncate`。`commit_ts_redo`：`COMMIT_TS_ZEROPAGE` → `SimpleLruZeroAndWritePage(CommitTsCtl, pageno)`；`COMMIT_TS_TRUNCATE` → `AdvanceOldestCommitTsXid(trunc->oldestXid)`，把 `latest_page_number` 写成 `trunc->pageno`（重放时它还没建立，不设会触发截断的回绕保护），再 `SimpleLruTruncate`。### 为什么按页分组而不是每个 XID 写一次

一条提交可能要给根和几十个子事务写时间戳，它们的 XID 是连续分配的、但中间可能夹着别的分配，所以会落在几页上。如果对每个 XID 都单独「拿锁 → 读页 → 写 → 放锁」，那么同一页会被反复锁、反复查找槽位。按页分组之后，每一页只锁一次、只 `SimpleLruReadPage` 一次，然后在这一页里连续写若干个条目 —— 这与 b09 里 CLOG 跨页提交的处理是同一个思路：**页是锁与 I/O 的自然单位**。区别在于 commit_ts 不需要处理「跨页原子性」的问题：时间戳晚写一会儿、早写一会儿都不会让可见性判断出错，所以可以简单地按页分批写完。

## 边界与常见误解


- 以为开启 `track_commit_timestamp` 后所有历史事务都有时间：只有开启之后提交的事务才有；之前的 XID 落在 `oldestCommitTsXid` 之前，查询返回「没有」。
- 以为它是必开的：默认关闭；关闭时 `TransactionTreeSetCommitTsData` 直接返回，查询报错。
- 以为每次提交都为此写一条 WAL：不是。提交记录本身已带这件事，重放提交时重做时间戳；只有零页与截断写 WAL。
- 以为只记根事务的时间：根与每个子事务都写；原因在源码注释里 —— `pg_subtrans` 跨崩溃不保留，所以子事务的时间必须自己存。
- 以为时间戳是精确的提交瞬间：它由提交路径传入，是提交时取的当前时间；同一事务树的根与子事务得到同一个时间。
- 以为查询总能读到盘上的值：先看是不是 `xidLastCommit` 的缓存；再看不落在有效区间里；都没有才读 SLRU。
- 以为备库上改这个 GUC 就能独立开启：开关状态由主库经 WAL 传播（`CommitTsParameterChange`）；备库上的 GUC 决定不了主库写不写。
- 以为停用只是不写：`DeactivateCommitTs` 会删掉全部文件并清空缓存与端点，之后重新开启会从当时的 XID 重新开始。
- 以为重放 TRUNCATE 记录可以直接截断：重放时 `latest_page_number` 还没设置，必须先把它写成记录里的页号，否则会被 SLRU 的回绕保护拒绝。

## 关键取舍


**为每个子事务重复存一份时间戳，而不是只存顶层 XID。** 源码注释给了明确理由：`pg_subtrans`（子事务到父事务的映射）不是永久数据，崩溃后不可依赖，所以无法从顶层 XID 反推子事务的提交时间，只能在写入时就把同一时间戳刷到每个子 XID 的槽位上。放弃的是存储空间（一棵 N 个子事务的树要写 N+1 条记录），换来的是崩溃后仍能回答任意子 XID 的时间戳。如果将来 subtrans 变成永久结构，注释里也写明这条决策可以重议。

**区间外直接返回「无数据」而不是尝试读页。** `TransactionIdGetCommitTsData` 用 `oldestCommitTsXid` / `newestCommitTsXid` 先做闸门。这放弃的是「覆盖历史所有 XID」的可用性——`TruncateCommitTs` 之后老数据确实没了，`DeactivateCommitTs` 更是在持 `CommitTsLock` 排他锁期间用 `SlruScanDirCbDeleteAll` 把**所有**段文件删光（注释承认这种做法 very heavy-handed，理由是它只可能在 standby 上极罕见地发生）。换来的是查询侧永远不必处理「页不存在」这种 I/O 异常，把失效判定压缩成一次内存比较。相应地 `SetCommitTsLimit` / `AdvanceOldestCommitTsXid` 只能单向收紧边界：前者只在「已有值更靠前/更新值更靠后」时更新，后者只前推，都不会把区间放宽。

**默认关闭（`track_commit_timestamp` 是 PGC_POSTMASTER）。** 关闭时写入侧只有一次无锁布尔读（`TransactionTreeSetCommitTsData` 与 `ExtendCommitTs` 的入口短路），查询侧直接报错。放弃的是「随时可以回溯历史提交时间」，代价是启用必须重启，且启用前的历史无法补录。这个取舍的退化路径是真实存在的：`ExtendCommitTs` 的早退分支由 `src/backend/access/transam/varsup.c` 的 `GetNewTransactionId` 直接踩到，而 `pg_xact_commit_timestamp` 这条 SQL 入口在模块未激活时走 `error_commit_ts_disabled`。

- **不重复写提交 WAL，只对零页与截断写 WAL**：提交路径已经有 XACT 记录，重放时会再写一次时间戳；若这里再写一条，WAL 量会随每次提交翻倍。代价是时间戳的正确性依赖于「提交记录的重放一定会重做时间戳」这条约定。
- **只记根与子事务，不记「这个时间属于哪个顶层」**：每项只存时间与节点号，父关系靠 pg_subtrans；但 pg_subtrans 跨崩溃不保留，所以每个子事务都要单独写时间。
- **有效区间端点**：`oldestCommitTsXid` / `newestCommitTsXid` 让「没有值」的查询在前两步就返回，避免读不存在的页；代价是开启、关闭、截断都要正确维护这两个端点。
- **用 SLRU 页缓存而不是普通缓冲池**：每项只有 10 字节、按号寻址、不存元组；这与 b08 的取舍一致。
- **停用时删光文件**：注释说这是「很重的手段」，但只在备库上、很少发生，所以可接受；换来的是重新开启时不会有旧数据混进新区间。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/transam/commit_ts.c` | `TransactionTreeSetCommitTsData` | 写入入口：按 SLRU 页把父 XID 与子事务数组分组，逐页一次性写入同一时间戳，最后更新 `CommitTimestampShared` 缓存并把 `newestCommitTsXid` 前推 |
| `src/backend/access/transam/commit_ts.c` | `TransactionIdGetCommitTsData` | 查询入口：先查 `xidLastCommit` 内存缓存，再用 `oldestCommitTsXid`/`newestCommitTsXid` 做区间闸门，区间内才用 `SimpleLruReadPage_ReadOnly` 读页取条目 |

| `src/backend/access/transam/commit_ts.c` | `TransactionTreeSetCommitTsData` | 写入根与子事务的时间戳 |
| `src/backend/access/transam/commit_ts.c` | `TransactionIdGetCommitTsData` | 读取一个 XID 的时间与来源节点 |
| `src/backend/access/transam/commit_ts.c` | `ActivateCommitTs` / `DeactivateCommitTs` | 开关模块并维护有效区间 |
| `src/backend/access/transam/commit_ts.c` | `ExtendCommitTs` | 新页零页并写 COMMIT_TS_ZEROPAGE |
| `src/backend/access/transam/commit_ts.c` | `TruncateCommitTs` | 写 COMMIT_TS_TRUNCATE 并删旧段 |
| `src/backend/access/transam/commit_ts.c` | `commit_ts_redo` | 重放零页与截断两种记录 |
| `src/backend/access/transam/commit_ts.c` | `CommitTsParameterChange` | 按主库的开关状态激活或停用 |

## 参考


- [PostgreSQL 文档：`pg_xact_commit_timestamp` 等提交时间戳函数](https://www.postgresql.org/docs/current/functions-info.html) —— 本模块的 SQL 出口与返回语义
- [PostgreSQL 文档：`track_commit_timestamp` 配置项](https://www.postgresql.org/docs/current/runtime-config-replication.html) —— 说明该特性默认关闭、需重启生效
- [PostgreSQL 官方源码：commit_ts.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/commit_ts.c) —— 本文所读的实现

- [PostgreSQL 官方文档：track_commit_timestamp](https://www.postgresql.org/docs/current/runtime-config-replication.html)
- [PostgreSQL 官方文档：pg_xact_commit_timestamp](https://www.postgresql.org/docs/current/functions-info.html)
- [PostgreSQL 源码：commit_ts.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/commit_ts.c)
- [PostgreSQL 源码：commit_ts.h](https://github.com/postgres/postgres/blob/master/src/include/access/commit_ts.h)

## 与主核 / AI 的关系


暂无直接对应。

这个模块说明了「功能开关」在复制场景里的复杂度：一个只在主库上打开的记录，备库必须能跟着打开，否则重放会失败或丢信息。所以开关状态本身也要进 WAL、也要能被重放。任何在副本上重放日志的系统，都要考虑「生成日志的那一方有某个特性、消费方没有」时怎么办。

