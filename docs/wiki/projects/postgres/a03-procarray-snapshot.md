---
project: postgres
feature: procarray-snapshot
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/ipc/procarray.c
    symbols: [ProcArrayAdd, ProcArrayRemove, GetSnapshotData]
---

# 活跃事务集合与 MVCC 快照

<figure class="wiki-viz" data-viz="postgres-a03-procarray-snapshot" data-kind="flow-chart" data-title="ProcArray 与 MVCC 快照：活跃事务集合"></figure>

## 一句话职责

ProcArray 为并发事务提供活跃 XID 集合，使快照能够判断哪些事务在快照时仍未结束。

## 先讲个场景

两个事务同时跑：一个在 UPDATE 工资表，另一个开始 SELECT。它得知道「哪些事务在我开始之前还没结束」—— 否则可能看见不该看的中途状态。PostgreSQL 的答案是一份叫 MVCC snapshot 的名单：`xmin`（所有比它小的事务都算结束）、`xmax`（所有比它大的都算还在跑）、以及夹在中间的一份「正在运行」的 XID 清单 `xip`。
这份清单从哪来？就来自 ProcArray —— 共享内存里那份「当前活跃进程」的登记表。每个后端启动时把自己登记进去，事务拿到 XID 后把自己的 XID 也写上去，提交时擦掉。取快照的后端拿共享锁把这份登记表扫一遍，把「正在跑」的 XID 抄进自己的 `xip`。
有趣的地方在于这份名单的「稳定性」：一旦快照攥在手里，此后不管别人怎么提交，我看到的集合都不会变。这正是 MVCC 快照隔离的实现前提。而为了做到这点，登记表的修改（尤其是有 XID 的事务结束）必须和取快照互斥 —— 这就是 ProcArrayLock 与 XidGenLock 这对锁存在的理由。

## 数据结构长什么样

### `ProcArrayStruct`

`procArray` 指向共享内存里的一个 `ProcArrayStruct`。它的字段分三组：

- **计数**：`numProcs`（当前有效条目数）与 `maxProcs`（分配的上限）。`PROCARRAY_MAXPROCS` 定义为 `MaxBackends + max_prepared_xacts`，因为两阶段事务的 gxact 也要登记在这里。
- **KnownAssignedXids 的四个游标**：`maxKnownAssignedXids`、`numKnownAssignedXids`、`tailKnownAssignedXids`、`headKnownAssignedXids`，以及 `lastOverflowedXid` —— 热备机上的「从 WAL 里长出来的在跑事务名单」。
- **偏移量**：`replication_slot_xmin` / `replication_slot_catalog_xmin`（复制槽要求保留的最旧 XID），最后是变长数组 `pgprocnos[]`。

`pgprocnos[]` 里装的不是 PID，而是 `PGPROCNumber`，也就是该 `PGPROC` 在 `ProcGlobal->allProcs[]` 里的下标。数组按 PGPROC 指针大小**排序** —— 注释说这样做是为了遍历时的引用局部性：相邻的 `pgprocnos` 往往指向相邻的 `PGPROC`，一起读进来能省缓存未命中。

### 镜像数组：`ProcGlobal->xids[]` 等

真正被频繁扫描的内容不散落在各个 `PGPROC` 里，而是挤在 `ProcGlobal` 的三个平行数组上：`xids[]`（事务号）、`subxidStates[]`（子事务缓存计数的摘要）、`statusFlags[]`（`PROC_IN_LOGICAL_DECODING`、`PROC_IN_VACUUM` 等标志位）。每个 `PGPROC` 用一个 `pgxactoff` 字段记录自己在这些数组里的**下标**。

所以 `ProcArrayAdd` 不只是往 `pgprocnos[]` 里插一个数字：它要把三个镜像数组一起 `memmove` 一位，好让下标对齐；插完还得把后面所有 `PGPROC` 的 `pgxactoff` 逐个加一。`ProcArrayRemove` 是反向操作。

### `SnapshotData`（`xip` 的落点）

`GetSnapshotData` 的产物写在调用方给的 `SnapshotData` 里（`src/include/utils/snapshot.h`）：`snapshot_type`、`xmin`、`xmax`、`xip`（指向一个 `TransactionId` 数组）、`xcnt`、`subxip`、`subxcnt`、`suboverflowed`、`takenDuringRecovery`，还有 `curcid`（`CommandId`）、`active_count` / `regd_count` 两个引用计数，以及 `snapXactCompletionCount`。

`xip` 的注释说：普通 MVCC 快照里它装的是**正在运行**的 XID；历史快照里含义反过来（装已提交的）；恢复期快照里它是空的 —— 因为恢复期把 XID 全放进了 `subxip[]`。`xip` 数组的长度按 `GetMaxSnapshotXidCount()` 分配，比 `numProcs` 大，注释说这是故意的：分配时还没拿锁，读不了 `numProcs`。

### 为什么把状态挪到平行数组

如果扫描时直接从各个 `PGPROC` 里读 `xid` 和状态标志，每读一个就要一次可能落在不同缓存行的随机访问。把它们集中到 `xids[]` 这样的连续数组里，遍历就是顺序访问，「一口气把这批事务号读进来」这件事变成了纯内存扫描。`pgxactoff` 这个字段就是为了让「第 i 个条目对应的那个进程」还能被反查回来 —— 它是 PGPROC 与数组之间的换算。

### 两种叫法，别混

`PGPROC` 是「进程的共享状态记录」，`ProcArrayStruct` 是「活跃进程的有序名单」。前者按 PGPROCNumber 在 `allProcs[]` 里静态定位，后者是动态增长的。同一个进程在两个结构里各有一个「编号」：在 `allProcs[]` 里是 `pgprocno`，在镜像数组里是 `pgxactoff`。两者不是一回事，也不相等 —— 因为活跃名单是按大小排序的，而 `allProcs[]` 是按创建顺序编号的。

## 机制是什么


ProcArray 维护活动后端及其事务状态的共享视图。MVCC snapshot 通常以 `xmin`、`xmax` 和 `xip` 集合描述可见性边界：低于 xmin 的事务已不可能仍活动；达到或超过 xmax 的新事务不属于快照；夹在边界内且出现在 xip 的事务在取快照时仍运行。快照随后由 heap tuple 可见性规则结合元组 xmin/xmax 判定版本可见性。ProcArray 并不保存每条元组的版本，也不决定 SQL 隔离级别语义。

ProcArray 维护活动后端及其事务状态的共享视图。MVCC snapshot 通常以 `xmin`、`xmax` 和 `xip` 集合描述可见性边界：低于 xmin 的事务已不可能仍活动；达到或超过 xmax 的新事务不属于快照；夹在边界内且出现在 xip 的事务在取快照时仍运行。快照随后由 heap tuple 可见性规则结合元组 xmin/xmax 判定版本可见性。ProcArray 并不保存每条元组的版本，也不决定 SQL 隔离级别语义。

三句话把边界说清：xmin 以下一律算结束；xmax 及以上一律算还在跑；夹在中间的，名单里有的算还在跑、没有的算已结束。取快照这件事的代价就是「把中间那段在跑的抄过来」，所以名单越长，抄的东西越多。

## 怎么实现的


事务进入可见活动集合时由 `ProcArrayAdd` 发布其进程状态；结束时 `ProcArrayRemove` 从集合移除并协助维护最新已分配/已结束事务边界。`GetSnapshotData` 在共享同步保护下读取活跃事务信息，计算快照上下界并拷贝仍运行 XID 到快照的 `xip`，同时处理子事务相关状态及并发更新的一致性要求。读取时的共享锁保护集合快照，不等于整个事务持锁。

快照获取可能是高频路径，源码通过共享数组/辅助状态减少遍历代价，并在不同平台能力下采用相应同步策略。获取的 Snapshot 对象具有调用者管理的生命周期；语句级与事务级快照由上层选择和持有。事务提交状态最终还要结合提交状态存储和元组提示位等机制，不能只凭 ProcArray 判断历史 XID 的结果。

事务进入可见活动集合时由 `ProcArrayAdd` 发布其进程状态；结束时 `ProcArrayRemove` 从集合移除并协助维护最新已分配/已结束事务边界。`GetSnapshotData` 在共享同步保护下读取活跃事务信息，计算快照上下界并拷贝仍运行 XID 到快照的 `xip`，同时处理子事务相关状态及并发更新的一致性要求。读取时的共享锁保护集合快照，不等于整个事务持锁。

快照获取可能是高频路径，源码通过共享数组/辅助状态减少遍历代价，并在不同平台能力下采用相应同步策略。获取的 Snapshot 对象具有调用者管理的生命周期；语句级与事务级快照由上层选择和持有。事务提交状态最终还要结合提交状态存储和元组提示位等机制，不能只凭 ProcArray 判断历史 XID 的结果。

从锁的角度看：修改活跃集合需要排他锁（还要同时拿 XidGenLock），取快照只需共享锁，提交时清自己的 XID 也要排他锁 —— 所以高并发提交会让这把锁成为热点，源码为此专门做了组清除这条路。

## 一次操作里数据怎么变

### 一次 `ProcArrayAdd`

拿 `ProcArrayLock` 排他，再拿 `XidGenLock` 排他（注释指向 `ProcGlobal` 的说明：两者必须一起拿）。若 `numProcs >= maxProcs` 直接 `FATAL`，消息是熟悉的 `sorry, too many clients already` —— 在 ProcArray 这里，这个报错其实是「活跃进程槽满了」。

然后用一个 `for` 找到第一个 `pgprocnos[i] > pgprocno` 的位置（数组有序）。对这个位置往后的 `numProcs - index` 个元素做四次 `memmove`：`pgprocnos`、`xids`、`subxidStates`、`statusFlags` 一起后移一格。接着把这个新项写进四个数组，`numProcs++`，最后从插入点往后再扫一遍，把每个 `PGPROC` 的 `pgxactoff` 改成新下标。

释放时按逆序：先 `LWLockRelease(XidGenLock)` 再 `LWLockRelease(ProcArrayLock)`，注释说这样能减少「拿着 ProcArrayLock 等 XidGenLock」的等待。

### 一次 `GetSnapshotData`

1. 若 `snapshot->xip == NULL`，先 `malloc` 两块：`xip` 与 `subxip`（按最大值分配），注释说这是为了让分配发生在拿锁之前。
2. `LWLockAcquire(ProcArrayLock, LW_SHARED)`。
3. `GetSnapshotDataReuse(snapshot)` 为真则直接返回 —— 也算一次「没变的快照」省下的活。
4. 记下 `latest_completed`、`oldestxid`、`curXactCompletionCount`；`xmax = latest_completed + 1`；`xmin = xmax`。
5. 把自己的 XID 也纳入 `xmin`（自己的 xid 不进 `xip`，但 `xmin` 要算）。
6. 正常路径：遍历 `numProcs` 个条目，读 `other_xids[pgxactoff]`（`UINT32_ACCESS_ONCE` 一次读清），依次判断是否跳过、是否更低、是否进 `xip`；顺带把子事务 XID 拷进 `subxip`。
7. 恢复路径：调 `KnownAssignedXidsGetAndSetXmin(snapshot->subxip, &xmin, xmax)` 把名单装进 `subxip[]`，`xip` 留空；如果 `xmin` 落在 `lastOverflowedXid` 之前，就置 `suboverflowed`。
8. 若 `MyProc->xmin` 还无效就把它设成 `xmin`（同时设 `TransactionXmin`），然后放锁；此后更新 `GlobalVis*` 的边界。

### 一次 `ProcArrayRemove`

`myoff = proc->pgxactoff`，三个镜像数组都从 `myoff` 往后搬一格，末尾清 `-1` 供调试、`numProcs--`，再逐个修正后面 `PGPROC` 的 `pgxactoff`。若传入的 `latestXid` 有效（移回的是活着的 2PC gxact），要 `MaintainLatestCompletedXid(latestXid)` 并把 `xactCompletionCount` 加一 —— 这两件事只能在锁里做。

### 一次 `ProcArrayEndTransaction`

它不是"删掉记录"，而是**把自己标成不再运行**：拿到排他锁后（拿不到就走组清除），把 `ProcGlobal->xids[pgxactoff]` 与 `proc->xid` 清为无效，`vxid.lxid` 与 `xmin` 也清掉，再清子事务计数与状态标志，最后推进 `latestCompletedXid` 与 `xactCompletionCount`。条目留在数组里 —— 进程还在，下次它再开新事务复用这个槽位。

没有 XID 的事务（只读、或还没分配 XID 就结束了）完全不用拿这把锁：注释说「不影响别人算快照」，因为快照只关心有 XID 的条目。这时只把自己的 `vxid`、`xmin` 清掉，碰到 `PROC_VACUUM_STATE_MASK` 之类的标志才补一次排他锁。

### 一次组清除（抢不到锁时）

`LWLockConditionalAcquire` 失败就进 `ProcArrayGroupClearXid`。它先把自己的 PGPROC 号用 `compare_exchange` 压进 `ProcGlobal->procArrayGroupFirst` 这条单链表；谁成功把链表从空变非空，谁就是 leader —— 其余人只挂上去然后睡在自己 `sem` 上。leader 拿到排他锁后，用 `pg_atomic_exchange_u32` 把整条链表**一次性摘走**（注释说逐个摘会有 ABA 问题），然后逐个成员做 `ProcArrayEndTransactionInternal`。放锁后再去唤醒：先 `pg_write_barrier()` 再清成员的 `procArrayGroupMember`，最后 `PGSemaphoreUnlock`。

## 边界与常见误解

- 以为 `ProcArrayLock` 只保护 `pgprocnos[]`：它还保护 `ProcGlobal->xids[]`、`subxidStates[]`、`statusFlags[]` 这三个镜像数组和每个 `PGPROC` 的 `pgxactoff`，四者必须一步到位地搬。
- 以为 `xmax` 就是「最大 XID」：它是 `latestCompletedXid + 1`，表示所有比它大（或等于它）的 XID 都当「还在运行」—— 所以 `>= xmax` 的东西永远不出现在 `xip` 里。
- 以为取快照必须拿排他锁：`GetSnapshotData` 拿的是共享锁，注释说连写 `MyProc->xmin` 也只需要共享锁。
- 以为恢复期也把正在跑的 XID 塞进 `xip[]`：恢复期快照把 XID 全放 `subxip[]`，`xip[]` 留空，因为从 WAL 里分不清 top-level 与子事务。
- 以为子事务 XID 一定会进快照：`PGPROC` 里子事务缓存有上限，一旦 `subxidStates[..].overflowed` 为真，`suboverflowed` 被置位，之后判断要退回到 `pg_subtrans` 里查父事务。
- 以为快照复用是「缓存最近一份快照」：它的判据是 `xactCompletionCount` 没变 —— 没有带 XID 的事务结束，正在跑的集合就一定没变。
- 以为 ProcArray 里的条目删掉就完了：删掉之后后面所有 `PGPROC` 的 `pgxactoff` 都要跟着改，镜像数组与 `PGPROC` 之间的下标对应关系不能乱。
- 以为 `pgprocnos[]` 是有序的但不重要：顺序就是它存在的理由（局部性），而删除时用 `memmove` 维持有序正是这份代价的一部分。
- 以为组清除的 leader 是固定的：谁是第一个把链表从空变非空的人谁当 leader，随后到的都是 follower。

## 关键取舍


用活跃事务集合而非逐行维护可见性目录，使读取元组时可由版本 XID 与快照做局部判断。若每次取快照扫描完整事务历史，成本会随数据库运行时间增长；若每行读取都查询全局活跃状态，则热路径同步将不可接受。ProcArray 快照依然需复制/读取活动集合，其规模及并发协调是明确成本。

- 用活跃事务集合而非逐行维护可见性目录，使读取元组时可由版本 XID 与快照做局部判断。若每次取快照扫描完整事务历史，成本会随数据库运行时间增长；若每行读取都查询全局活跃状态，则热路径同步将不可接受。
- 活跃名单按 PGPROC 指针大小排序：换来遍历时的引用局部性，代价是插入/删除都要搬移与逐个修正下标。
- 把 xid 与状态标志镜像到 `ProcGlobal` 的平行数组：换来顺序扫描，代价是四个数组必须一起搬、下标必须永远对齐。
- 快照复用靠完成计数而不是比对整个名单：便宜，原理是「带 XID 的事务没结束，正在跑的集合就不会变」。
- 提交走组清除而不是逐个抢锁：把一次锁交接变成一串内存操作，代价是要维护一条原子链表与唤醒顺序。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/ipc/procarray.c` | `ProcArrayAdd` | 发布活动事务 |
| `src/backend/storage/ipc/procarray.c` | `ProcArrayRemove` | 移除已结束事务 |
| `src/backend/storage/ipc/procarray.c` | `GetSnapshotData` | 构造 MVCC snapshot |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/ipc/procarray.c` | `ProcArrayAdd` | 发布活动事务：插入并搬移四个数组 |
| `src/backend/storage/ipc/procarray.c` | `ProcArrayRemove` | 移除条目并修正 `pgxactoff` |
| `src/backend/storage/ipc/procarray.c` | `GetSnapshotData` | 构造 MVCC snapshot |
| `src/backend/storage/ipc/procarray.c` | `ProcArrayEndTransaction` | 提交/回滚时清理自己的 XID |
| `src/backend/storage/ipc/procarray.c` | `ProcArrayGroupClearXid` | 抢不到排他锁时的组清除 |
| `src/include/storage/procarray.h` | `ProcArrayStruct` | `numProcs`、`pgprocnos[]` 等共享字段 |
| `src/include/utils/snapshot.h` | `SnapshotData` | `xmin`/`xmax`/`xip`/`subxip`/完成计数 |

## 参考


- [PostgreSQL 文档：并发控制介绍](https://www.postgresql.org/docs/current/mvcc-intro.html)
- [PostgreSQL 文档：事务隔离](https://www.postgresql.org/docs/current/transaction-iso.html)

- [PostgreSQL 官方文档：并发控制介绍](https://www.postgresql.org/docs/current/mvcc-intro.html)
- [PostgreSQL 官方文档：事务隔离](https://www.postgresql.org/docs/current/transaction-iso.html)
- [PostgreSQL 源码：procarray.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/procarray.c)
- [PostgreSQL 源码：snapshot.h](https://github.com/postgres/postgres/blob/master/src/include/utils/snapshot.h)
- [PostgreSQL 源码：transam/README](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/README)

## 与主核 / AI 的关系


ProcArray 提供的是事务活动集合，不是 AI 缓存或通用事件日志；可作为理解 MVCC 快照边界的实现参照。

ProcArray 提供的是事务活动集合，不是 AI 缓存或通用事件日志；可作为理解 MVCC 快照边界的实现参照。它的两个可迁移套路值得记住：一是把热路径要扫的状态压进连续数组并配一张下标表，二是用「版本计数未变就复用」代替逐项比较 —— 后者在缓存与索引结构里同样常见。

